"""Remote body: a networked mic + speaker that connects to the WebSocket ``/body``.

Contract v1 (design doc 2.4-2.9). Audio is mono int16 PCM in 20 ms binary frames.
Mic audio (body -> app) is always 16 kHz, 640-byte frames. Answer audio (app -> body)
is sent at the rate the body names in ``hello`` as ``play_rate`` (16000, 24000 or
48000; 16000 when left out), so a frame is ``play_rate * 2 * 0.02`` bytes. Model audio
is resampled here, once, only when its rate differs from the body's. A body whose small
speaker distorts on bass may name its low cutoff in ``hello`` as ``play_highpass_hz``
(20 to 2000; 0 or left out means no filter), and answer audio is then high-passed at
that frequency, at the body's play rate, before it is sent. When each answer ends, its
level numbers (peak, RMS, samples near full scale, samples clipped here) are logged
at INFO; no audio is kept. Control messages
are JSON text frames with a ``type`` field and, where they carry one, a ``value`` field:

- body -> app: ``hello`` (``token``, ``name``, ``version``, optional ``play_rate`` and
  ``play_highpass_hz``), ``play_done``, ``listen`` (``on``/``off``),
  ``translation_toggle`` (``trigger``: ``triple_tap``; asks the app to flip translation mode)
- app -> body: ``play_start``, ``play_end``, ``state`` (``asleep``/``awake``),
  ``translation_caption`` (``text``, ``turn_id``, ``is_final``, ``seq``; SDD 3-1-2),
  ``translation_wait`` (``show``, ``reason``; SDD 3-1-3),
  ``translation_mode`` (``enabled``, ``trigger``, ``session_action``; SDD 3-1-4)

The WebSocket endpoint runs on the web server's event loop and the record/play
loops on LocalStream's, so every hand-over between them goes through
``call_soon_threadsafe``. All body and playback state lives on the web server loop.
"""

import hmac
import json
import math
import time
import asyncio
import logging
from collections.abc import Callable

import numpy as np
from fastapi import FastAPI, WebSocket
from numpy.typing import NDArray
from starlette.status import WS_1000_NORMAL_CLOSURE, WS_1008_POLICY_VIOLATION
from starlette.websockets import WebSocketDisconnect

from reachy_mini_conversation_app.config import REMOTE_BODY_TOKEN_ENV


logger = logging.getLogger(__name__)

BODY_PATH = "/body"
CONTRACT_VERSION = 1
SAMPLE_RATE_HZ = 16000  # mic rate, and the answer rate when hello names no play_rate
FRAME_MS = 20
FRAME_BYTES = 640  # 20 ms of 16 kHz mono int16: every mic frame, and answer frames at 16 kHz
SUPPORTED_PLAY_RATES_HZ = (16000, 24000, 48000)
HELLO_TIMEOUT_S = 2.0
PLAY_DONE_TIMEOUT_S = 2.0  # provisional; grace after expected playback end for the body's speaker->mic switch
HALF_DUPLEX_MARGIN_S = 0.3  # mic stays deaf this long after play_done; echo beats latency (design 3.2)
ANSWER_GAP_S = 0.5  # no answer audio for this long ends the answer (play_end)
MIC_QUEUE_MAX_FRAMES = 50  # 1 s; the oldest frame is dropped when the record loop falls behind
MIC_READ_TIMEOUT_S = 0.02  # matches the SDK's wait in get_audio_sample()
STATE_POLL_INTERVAL_S = 0.1
BODY_NAME_MAX_CHARS = 32
STATE_AWAKE = "awake"
STATE_ASLEEP = "asleep"
# Answer resampler (windowed-sinc polyphase FIR), used only when model and body rates differ.
RESAMPLER_ZERO_CROSSINGS = 32  # sinc lobes on each side of the filter centre, at the lower rate
RESAMPLER_CUTOFF = 0.9  # passband edge as a fraction of the lower rate's Nyquist frequency
RESAMPLER_KAISER_BETA = 8.6  # about 85 dB stopband
# Answer high-pass (Butterworth, cascaded biquads), used only when the body names play_highpass_hz.
# 4th order: 24 dB/octave, so a 250 Hz cutoff takes about 32 dB off 100 Hz and 18 dB off 150 Hz
# (where loud low vowels overdrive a small speaker) yet only 0.3 dB off 350 Hz. 2nd order gives
# 16, 9 and 1 dB. Must be even.
HIGHPASS_ORDER = 4
HIGHPASS_MIN_HZ = 20.0
HIGHPASS_MAX_HZ = 2000.0
# Answer level numbers, logged at play_end to tell whether loud vowels reach full scale.
FULL_SCALE = 32768.0  # 0 dBFS
NEAR_FULL_SCALE = 32000  # |sample| at or above this counts as touching full scale


def answer_frame_bytes(play_rate: int) -> int:
    """Return the bytes in one 20 ms answer frame at ``play_rate``."""
    return play_rate * 2 * FRAME_MS // 1000


def _round_to_int16(values: NDArray[np.float64]) -> tuple[NDArray[np.int16], int]:
    """Round to int16, clipping at full scale; also return how many samples the clip changed."""
    rounded = np.round(values)
    clipped = int(np.count_nonzero((rounded > 32767) | (rounded < -32768)))
    pcm: NDArray[np.int16] = np.clip(rounded, -32768, 32767).astype(np.int16)
    return pcm, clipped


def _dbfs(level: float) -> str:
    """Format a sample magnitude as dB relative to full scale."""
    return f"{20 * math.log10(level / FULL_SCALE):.1f}" if level > 0 else "-inf"


class _AnswerLevels:
    """Level numbers for one answer: the model audio as received, and the samples sent to the body.

    Only counts are kept, never audio. "Sent" is counted after resampling and high-pass,
    before framing, so the zero padding of the last frame is left out.
    """

    def __init__(self) -> None:
        self.model_samples = 0
        self.model_peak = 0
        self.model_near_full = 0
        self.sent_samples = 0
        self.sent_peak = 0
        self.sent_square_sum = 0.0
        self.sent_near_full = 0
        self.clipped = 0  # samples our own int16 clip steps changed
        self.cut = False  # barge-in: queued audio was dropped, so "sent" overcounts

    def add_model(self, audio: NDArray[np.int16]) -> None:
        if not audio.size:
            return
        magnitude = np.abs(audio.astype(np.int32))
        self.model_samples += audio.size
        self.model_peak = max(self.model_peak, int(magnitude.max()))
        self.model_near_full += int(np.count_nonzero(magnitude >= NEAR_FULL_SCALE))

    def add_sent(self, audio: NDArray[np.int16], clipped: int) -> None:
        self.clipped += clipped
        if not audio.size:
            return
        magnitude = np.abs(audio.astype(np.int32))
        as_float = audio.astype(np.float64)  # an int32 sum of squares would overflow within a second
        self.sent_samples += audio.size
        self.sent_peak = max(self.sent_peak, int(magnitude.max()))
        self.sent_square_sum += float(np.dot(as_float, as_float))
        self.sent_near_full += int(np.count_nonzero(magnitude >= NEAR_FULL_SCALE))

    def summary(self, play_rate: int) -> str:
        """Return the numbers as one log line."""
        rms = math.sqrt(self.sent_square_sum / self.sent_samples) if self.sent_samples else 0.0
        near_full_pct = 100 * self.sent_near_full / self.sent_samples if self.sent_samples else 0.0
        text = (
            f"{self.sent_samples / play_rate:.2f} s sent, peak {self.sent_peak} ({_dbfs(self.sent_peak)} dBFS), "
            f"RMS {_dbfs(rms)} dBFS, {self.sent_near_full} samples ({near_full_pct:.2f}%) at |x| >= "
            f"{NEAR_FULL_SCALE}, {self.clipped} clipped by our processing; model audio peak {self.model_peak} "
            f"({_dbfs(self.model_peak)} dBFS), {self.model_near_full} of {self.model_samples} samples at "
            f"|x| >= {NEAR_FULL_SCALE}"
        )
        if self.cut:
            text += " (answer cut short; sent counts include audio dropped before sending)"
        return text


class StreamingResampler:
    """Resample a mono int16 stream by a rational ratio, chunk by chunk, with no seams at chunk edges.

    A Kaiser-windowed sinc low-pass applied as a polyphase FIR. The last input samples
    are kept between calls, so feeding a signal in many chunks gives the same samples
    as feeding it at once. The filter delay is compensated: output sample ``n`` lines
    up with input time ``n / target_rate``. Call ``flush()`` at the end of a stream
    to get the samples still inside the filter.
    """

    def __init__(self, source_rate: int, target_rate: int) -> None:
        """Design the filter for ``source_rate`` -> ``target_rate``."""
        divisor = math.gcd(source_rate, target_rate)
        self.source_rate = source_rate
        self.target_rate = target_rate
        self._up = target_rate // divisor
        self._down = source_rate // divisor
        # Centre offset (in samples at source_rate * up) that cancels the filter delay.
        self._delay = RESAMPLER_ZERO_CROSSINGS * max(self._up, self._down)
        taps = 2 * self._delay + 1
        cutoff = RESAMPLER_CUTOFF / (2 * max(self._up, self._down))  # cycles per upsampled sample
        k = np.arange(taps, dtype=np.float64) - self._delay
        prototype = 2 * cutoff * np.sinc(2 * cutoff * k) * np.kaiser(taps, RESAMPLER_KAISER_BETA) * self._up
        self._phase_taps = math.ceil(taps / self._up)
        padded = np.zeros(self._phase_taps * self._up, dtype=np.float64)
        padded[:taps] = prototype
        # _phases[p, m] multiplies input sample (newest - m) for an output on phase p.
        self._phases = padded.reshape(self._phase_taps, self._up).T.copy()
        self.clipped_samples = 0  # outputs the int16 clip changed since the last take_clipped_samples()
        self.reset()

    def take_clipped_samples(self) -> int:
        """Return how many outputs the int16 clip changed since the last call, and start counting again."""
        count, self.clipped_samples = self.clipped_samples, 0
        return count

    def reset(self) -> None:
        """Forget all input; the next call starts a new stream."""
        self._history = np.zeros(self._phase_taps - 1, dtype=np.float64)
        self._inputs = 0  # input samples received
        self._outputs = 0  # output samples produced

    def process(self, audio: NDArray[np.int16]) -> NDArray[np.int16]:
        """Feed input samples and return every output sample they complete."""
        chunk_start = self._inputs
        self._inputs += audio.size
        # Output n needs input floor((n*down + delay) / up), which must already have arrived.
        ready = max(0, (self._inputs * self._up - 1 - self._delay) // self._down + 1)
        return self._run(audio.astype(np.float64), chunk_start, ready)

    def flush(self) -> NDArray[np.int16]:
        """Return the remaining output for the input so far, then reset."""
        total = -(-self._inputs * self._up // self._down)  # ceil: the stream's full output length
        pad = self._phase_taps + self._delay // self._up + 1  # zeros that push the last input through
        out = self._run(np.zeros(pad, dtype=np.float64), self._inputs, total)
        self.reset()
        return out

    def _run(self, chunk: NDArray[np.float64], chunk_start: int, end: int) -> NDArray[np.int16]:
        """Append ``chunk`` (input index ``chunk_start`` onwards) and compute outputs up to ``end``."""
        buffer = np.concatenate([self._history, chunk])
        buffer_start = chunk_start - self._history.size
        self._history = buffer[buffer.size - self._history.size :]
        if end <= self._outputs:
            return np.zeros(0, dtype=np.int16)
        position = np.arange(self._outputs, end, dtype=np.int64) * self._down + self._delay
        newest = position // self._up - buffer_start
        window = buffer[newest[:, None] - np.arange(self._phase_taps)[None, :]]
        out: NDArray[np.float64] = np.einsum("ij,ij->i", window, self._phases[position % self._up])
        self._outputs = end
        pcm, clipped = _round_to_int16(out)
        self.clipped_samples += clipped
        return pcm


class StreamingHighpass:
    """High-pass a mono int16 stream chunk by chunk, with no seams at chunk edges.

    A Butterworth high-pass of ``HIGHPASS_ORDER``, built as cascaded biquads from the
    bilinear transform (prewarped so the -3 dB point is exactly ``cutoff_hz``) and run in
    transposed direct form II. The filter state is kept between calls, so feeding a
    signal in many chunks gives the same samples as feeding it at once. The per-sample
    loop costs about 3 ms of CPU per second of 24 kHz audio.
    """

    def __init__(self, cutoff_hz: float, sample_rate: int) -> None:
        """Design the filter for ``cutoff_hz`` at ``sample_rate``."""
        w0 = 2 * math.pi * cutoff_hz / sample_rate
        cos_w0 = math.cos(w0)
        self._sections: list[tuple[float, float, float, float, float]] = []  # (b0, b1, b2, a1, a2), a0 = 1
        for k in range(HIGHPASS_ORDER // 2):
            q = 1 / (2 * math.cos((2 * k + 1) * math.pi / (2 * HIGHPASS_ORDER)))  # Butterworth pole pair
            alpha = math.sin(w0) / (2 * q)
            a0 = 1 + alpha
            b0 = (1 + cos_w0) / 2 / a0
            self._sections.append((b0, -2 * b0, b0, -2 * cos_w0 / a0, (1 - alpha) / a0))
        self.clipped_samples = 0  # outputs the int16 clip changed since the last take_clipped_samples()
        self.reset()

    def take_clipped_samples(self) -> int:
        """Return how many outputs the int16 clip changed since the last call, and start counting again."""
        count, self.clipped_samples = self.clipped_samples, 0
        return count

    def reset(self) -> None:
        """Forget all input; the next call starts a new stream."""
        self._state = [[0.0, 0.0] for _ in self._sections]

    def process(self, audio: NDArray[np.int16]) -> NDArray[np.int16]:
        """Filter ``audio`` and return as many samples, clipped to int16."""
        samples: list[float] = audio.astype(np.float64).tolist()
        for (b0, b1, b2, a1, a2), state in zip(self._sections, self._state):
            z1, z2 = state
            for i, x in enumerate(samples):
                y = b0 * x + z1
                z1 = b1 * x - a1 * y + z2
                z2 = b2 * x - a2 * y
                samples[i] = y
            state[0], state[1] = z1, z2
        # The filter can overshoot full scale slightly; clip so it never wraps around.
        pcm, clipped = _round_to_int16(np.asarray(samples, dtype=np.float64))
        self.clipped_samples += clipped
        return pcm


class _Body:
    """One accepted body connection and its playback state (web server loop only)."""

    def __init__(
        self, websocket: WebSocket, name: str, play_rate: int = SAMPLE_RATE_HZ, play_highpass_hz: float = 0
    ) -> None:
        self.websocket = websocket
        self.name = name
        self.play_rate = play_rate  # answer audio rate this body asked for in hello
        self.frame_bytes = answer_frame_bytes(play_rate)
        self.play_highpass_hz = play_highpass_hz  # 0: no filter
        # Applied at play_rate after any resampling; reset at play_start and on a barge-in cut.
        self.highpass = StreamingHighpass(play_highpass_hz, play_rate) if play_highpass_hz else None
        self.outbox: asyncio.Queue[bytes | str] = asyncio.Queue()
        self.listening: bool | None = None  # None until the body reports its switch; treated as on
        self.playing = False  # between play_start and play_end
        self.awaiting_done = False  # between play_end and play_done (or its timeout)
        self.translation_wait_shown = False  # muted-mic icon shown for this playback
        self.deaf_until = 0.0
        self.answer_started_at = 0.0  # monotonic time play_start was sent
        self.answer_bytes = 0  # answer PCM queued for the body since play_start
        self.pcm_tail = bytearray()
        self.resampler: StreamingResampler | None = None  # current answer's, when model and body rates differ
        self.levels = _AnswerLevels()  # current answer's level numbers, logged at play_end
        self.answer_end_timer: asyncio.TimerHandle | None = None
        self.play_done_timer: asyncio.TimerHandle | None = None

    def send_control(self, message_type: str, value: str | None = None) -> None:
        message: dict[str, str] = {"type": message_type}
        if value is not None:
            message["value"] = value
        self.outbox.put_nowait(json.dumps(message))

    def send_json(self, message: dict[str, object]) -> None:
        self.outbox.put_nowait(json.dumps(message, ensure_ascii=False))

    def is_deaf(self) -> bool:
        """Whether mic frames are dropped: switch off, or half-duplex around playback."""
        return self.listening is False or self.playing or self.awaiting_done or time.monotonic() < self.deaf_until

    def cancel_timers(self) -> None:
        for timer in (self.answer_end_timer, self.play_done_timer):
            if timer is not None:
                timer.cancel()
        self.answer_end_timer = None
        self.play_done_timer = None


class RemoteBodyAudioIO:
    """AudioIO whose microphone and speaker are the one body connected to ``/body``."""

    def __init__(self, token: str) -> None:
        """Keep the token that a body's hello must carry; an empty token keeps ``/body`` closed."""
        self._token = token
        self._is_awake: Callable[[], bool] = lambda: False
        self._body: _Body | None = None
        self._body_loop: asyncio.AbstractEventLoop | None = None
        self._mic_loop: asyncio.AbstractEventLoop | None = None
        self._mic_frames: asyncio.Queue[NDArray[np.int16]] | None = None
        self._last_answer_audio_at = 0.0
        self._answer_cut = False  # a body dropped mid-answer: discard the rest of that answer
        self._on_translation_toggle: Callable[[], None] | None = None
        self._translation_mode_provider: Callable[[], bool] | None = None

    # ------------------------------------------------------------------
    # AudioIO, called from LocalStream's loop
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Do nothing: audio starts when a body connects."""

    def stop(self) -> None:
        """Do nothing: the body connection closes with the web server."""

    def input_sample_rate(self) -> int:
        """Return the contract rate."""
        return SAMPLE_RATE_HZ

    async def read_frame(self) -> NDArray[np.int16] | None:
        """Return the next body mic frame, or None after a short wait."""
        if self._mic_frames is None:
            self._mic_loop = asyncio.get_running_loop()
            self._mic_frames = asyncio.Queue(MIC_QUEUE_MAX_FRAMES)
        try:
            return await asyncio.wait_for(self._mic_frames.get(), timeout=MIC_READ_TIMEOUT_S)
        except asyncio.TimeoutError:
            return None

    def play(self, frame: NDArray[np.float32], sample_rate: int = SAMPLE_RATE_HZ) -> None:
        """Hand one answer frame at ``sample_rate`` to the body; dropped while no body ever connected."""
        # Exact inverse of audio_to_float32, so a backend's int16 reaches the body unchanged.
        pcm = np.clip(np.round(frame.reshape(-1) * 32768.0), -32768, 32767).astype(np.int16)
        self._call_on_body_loop(self._on_answer_audio, pcm, sample_rate)

    def flush(self) -> None:
        """Stop sending the current answer and tell the body it has ended."""
        self._call_on_body_loop(self._cut_answer)

    def send_translation_caption(self, caption: dict[str, object]) -> None:
        """Queue one translation caption for the body; dropped with no body."""
        self._call_on_body_loop(self._on_translation_caption, caption)

    def _on_translation_caption(self, caption: dict[str, object]) -> None:
        body = self._body
        if body is None:
            return
        body.send_json(
            {
                "type": "translation_caption",
                "text": caption.get("text", ""),
                "turn_id": caption.get("turn_id", ""),
                "is_final": bool(caption.get("is_final")),
                "seq": caption.get("seq", 0),
            }
        )

    def send_translation_mode(self, mode: dict[str, object]) -> None:
        """Queue one translation_mode notice for the body; dropped with no body."""
        self._call_on_body_loop(self._on_translation_mode, mode)

    def _translation_mode_enabled(self) -> bool:
        if self._translation_mode_provider is None:
            return False
        try:
            return bool(self._translation_mode_provider())
        except Exception:
            logger.exception("Translation mode provider failed; treating mode as off.")
            return False

    def _send_translation_wait(self, body: _Body, show: bool) -> None:
        """Show or clear the muted-mic icon once per playback (SDD 3-1-3, D-08)."""
        if body.translation_wait_shown == show:
            return
        body.translation_wait_shown = show
        message: dict[str, object] = {"type": "translation_wait", "show": show}
        if show:
            message["reason"] = "speaking"
        body.send_json(message)

    def _on_translation_mode(self, mode: dict[str, object]) -> None:
        body = self._body
        if body is None:
            return
        if not mode.get("enabled"):
            self._send_translation_wait(body, False)
        message: dict[str, object] = {
            "type": "translation_mode",
            "enabled": bool(mode.get("enabled")),
            "trigger": str(mode.get("trigger", "voice")),
        }
        if mode.get("session_action"):
            message["session_action"] = str(mode["session_action"])
        body.send_json(message)

    def set_translation_toggle_handler(self, handler: Callable[[], None]) -> None:
        """Register the app callback for a body's triple-tap translation_toggle."""
        self._on_translation_toggle = handler

    def set_translation_mode_provider(self, provider: Callable[[], bool]) -> None:
        """Register how to read the current mode, sent to a body when it connects."""
        self._translation_mode_provider = provider

    def mount(self, app: FastAPI, is_awake: Callable[[], bool]) -> None:
        """Register ``/body`` when a token is set; ``is_awake`` drives the ``state`` messages."""
        if not self._token:
            logger.warning(
                "%s is empty; %s stays closed and no remote body can connect.", REMOTE_BODY_TOKEN_ENV, BODY_PATH
            )
            return
        self._is_awake = is_awake
        app.add_api_websocket_route(BODY_PATH, self._serve)
        logger.info("Remote body endpoint ready at %s.", BODY_PATH)

    def _call_on_body_loop(self, callback: Callable[..., None], *args: object) -> None:
        loop = self._body_loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(callback, *args)
        except RuntimeError as e:  # the web server loop has closed during shutdown
            logger.debug("Remote body loop unavailable: %s", e)

    def _enqueue_mic_frame(self, frame: NDArray[np.int16]) -> None:
        queue = self._mic_frames
        if queue is None:
            return
        if queue.full():
            queue.get_nowait()
        queue.put_nowait(frame)

    # ------------------------------------------------------------------
    # WebSocket endpoint, on the web server loop
    # ------------------------------------------------------------------

    async def _serve(self, websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            hello = await self._receive_hello(websocket)
            if hello is None:
                return
            body = _Body(websocket, *hello)
            await self._attach(body)
            try:
                await self._run(body)
            finally:
                self._detach(body)
        except Exception:
            # Body misbehaviour must never reach the server (design N3).
            logger.exception("Remote body connection failed")

    async def _receive_hello(self, websocket: WebSocket) -> tuple[str, int, float] | None:
        """Return name, play rate and high-pass cutoff from a valid hello, or close the connection and return None."""
        try:
            message = await asyncio.wait_for(websocket.receive(), timeout=HELLO_TIMEOUT_S)
        except asyncio.TimeoutError:
            await self._reject(websocket, f"no hello within {HELLO_TIMEOUT_S:g} s")
            return None
        if message["type"] == "websocket.disconnect":
            logger.warning("Remote body hello rejected: closed before hello")
            return None
        try:
            hello = json.loads(message.get("text") or "")
        except json.JSONDecodeError:
            hello = None
        if not isinstance(hello, dict) or hello.get("type") != "hello":
            await self._reject(websocket, "first message is not a hello")
            return None
        token = hello.get("token")
        if not isinstance(token, str) or not hmac.compare_digest(token.encode(), self._token.encode()):
            await self._reject(websocket, "wrong token")
            return None
        version = hello.get("version")
        if type(version) is not int or version != CONTRACT_VERSION:  # JSON true would equal 1
            await self._reject(
                websocket, f"unsupported contract version {str(version)[:16]}; this app speaks {CONTRACT_VERSION}"
            )
            return None
        play_rate = hello.get("play_rate")
        if play_rate is None:  # left out (or null): an older body, which plays 16 kHz
            play_rate = SAMPLE_RATE_HZ
        if type(play_rate) is not int or play_rate not in SUPPORTED_PLAY_RATES_HZ:  # rejects 24000.0 and true
            supported = ", ".join(str(rate) for rate in SUPPORTED_PLAY_RATES_HZ)
            await self._reject(websocket, f"unsupported play_rate {str(play_rate)[:16]}; use one of {supported}")
            return None
        highpass_hz = hello.get("play_highpass_hz")
        if highpass_hz is None:  # left out (or null): no filter, as before the field existed
            highpass_hz = 0
        # A cutoff is a frequency, not a rate from a fixed list, so any number in range is fine
        # (250.5 too, and 250.0 from firmware JSON libraries that write floats). bool is not a number
        # here, and the range check also refuses NaN and Infinity, which Python's json accepts.
        if type(highpass_hz) not in (int, float) or (
            highpass_hz != 0 and not HIGHPASS_MIN_HZ <= highpass_hz <= HIGHPASS_MAX_HZ
        ):
            await self._reject(
                websocket,
                f"unsupported play_highpass_hz {str(highpass_hz)[:16]}; "
                f"use 0 (no filter) or {HIGHPASS_MIN_HZ:g} to {HIGHPASS_MAX_HZ:g}",
            )
            return None
        return str(hello.get("name") or "unnamed")[:BODY_NAME_MAX_CHARS], play_rate, float(highpass_hz)

    async def _reject(self, websocket: WebSocket, reason: str) -> None:
        logger.warning("Remote body hello rejected: %s", reason)
        await _close_quietly(websocket, WS_1008_POLICY_VIOLATION, reason)

    async def _attach(self, body: _Body) -> None:
        self._body_loop = asyncio.get_running_loop()
        previous = self._body
        self._body = body
        if previous is not None:
            logger.info("Remote body %r replaced by a new connection from %r.", previous.name, body.name)
            previous.cancel_timers()
            self._answer_cut = previous.playing
            await _close_quietly(previous.websocket, WS_1000_NORMAL_CLOSURE, "replaced")
        logger.info("Remote body %r connected.", body.name)
        highpass = f"high-pass at {body.play_highpass_hz:g} Hz" if body.play_highpass_hz else "no high-pass"
        logger.info(
            "Remote body %r plays answer audio at %d Hz (%d-byte frames), %s.",
            body.name,
            body.play_rate,
            body.frame_bytes,
            highpass,
        )
        # A reconnecting body may have missed the toggle notice; sync the
        # current state before the state task starts sending (outbox order).
        if self._translation_mode_provider is not None:
            try:
                enabled = bool(self._translation_mode_provider())
            except Exception:
                logger.exception("Translation mode provider failed; not syncing body state.")
            else:
                body.send_json({"type": "translation_mode", "enabled": enabled, "trigger": "sync"})

    def _detach(self, body: _Body) -> None:
        body.cancel_timers()
        if self._body is body:
            self._body = None
            self._answer_cut = body.playing
        logger.info("Remote body %r disconnected.", body.name)

    async def _run(self, body: _Body) -> None:
        tasks = [
            asyncio.create_task(self._send_outbox(body), name="remote-body-send"),
            asyncio.create_task(self._send_state_changes(body), name="remote-body-state"),
        ]
        try:
            while True:
                message = await body.websocket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                pcm = message.get("bytes")
                text = message.get("text")
                if pcm is not None:
                    self._on_mic_bytes(body, pcm)
                elif text is not None:
                    self._on_control(body, text)
        except (WebSocketDisconnect, RuntimeError) as e:
            logger.debug("Remote body %r receive ended: %s", body.name, e)
        finally:
            for task in tasks:
                task.cancel()

    async def _send_outbox(self, body: _Body) -> None:
        try:
            while True:
                item = await body.outbox.get()
                if isinstance(item, bytes):
                    await body.websocket.send_bytes(item)
                else:
                    await body.websocket.send_text(item)
        except (WebSocketDisconnect, RuntimeError, OSError) as e:
            logger.debug("Remote body %r send ended: %s", body.name, e)

    async def _send_state_changes(self, body: _Body) -> None:
        """Send ``state`` right after hello and whenever the backend session opens or closes."""
        sent: str | None = None
        while True:
            state = STATE_AWAKE if self._is_awake() else STATE_ASLEEP
            if state != sent:
                body.send_control("state", state)
                sent = state
            await asyncio.sleep(STATE_POLL_INTERVAL_S)

    def _on_mic_bytes(self, body: _Body, pcm: bytes) -> None:
        if body is not self._body or body.is_deaf() or not pcm or len(pcm) % 2:
            return
        loop = self._mic_loop
        if loop is None:
            return
        frame = np.frombuffer(pcm, dtype=np.int16).copy()
        try:
            loop.call_soon_threadsafe(self._enqueue_mic_frame, frame)
        except RuntimeError as e:  # LocalStream's loop has closed during shutdown
            logger.debug("Dropping remote body mic frame: %s", e)

    def _on_control(self, body: _Body, text: str) -> None:
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("Remote body %r sent a malformed control message; ignored.", body.name)
            return
        message_type = message.get("type") if isinstance(message, dict) else None
        if message_type == "play_done":
            self._on_play_done(body)
        elif message_type == "listen":
            value = message.get("value")
            if value not in ("on", "off"):
                logger.warning("Remote body %r sent listen=%r; expected on or off.", body.name, str(value)[:16])
                return
            listening = value == "on"
            if body.listening != listening:
                body.listening = listening
                logger.info("Remote body %r listen switch %s.", body.name, value)
        elif message_type == "translation_toggle":
            trigger = message.get("trigger")
            if trigger not in (None, "triple_tap"):
                logger.warning(
                    "Remote body %r sent translation_toggle trigger=%r; expected triple_tap.",
                    body.name,
                    str(trigger)[:16],
                )
                return
            if self._on_translation_toggle is None:
                logger.warning("Remote body %r asked to toggle translation mode; no handler registered.", body.name)
                return
            logger.info("Remote body %r asked to toggle translation mode (triple tap).", body.name)
            try:
                self._on_translation_toggle()
            except Exception:
                logger.exception("Translation toggle handler failed.")
        else:
            logger.debug("Ignoring remote body message type %r.", str(message_type)[:32])

    # ------------------------------------------------------------------
    # Playback and half-duplex, on the web server loop
    # ------------------------------------------------------------------

    def _on_answer_audio(self, audio: NDArray[np.int16], sample_rate: int) -> None:
        now = time.monotonic()
        new_answer = now - self._last_answer_audio_at >= ANSWER_GAP_S
        self._last_answer_audio_at = now
        body = self._body
        if body is None:
            return
        if self._answer_cut:
            if not new_answer:
                return
            self._answer_cut = False
        if not body.playing:
            if body.play_done_timer is not None:
                body.play_done_timer.cancel()
                body.play_done_timer = None
            body.playing = True
            body.awaiting_done = False
            body.answer_started_at = now
            body.answer_bytes = 0
            body.resampler = None
            body.levels = _AnswerLevels()
            if body.highpass is not None:
                body.highpass.reset()
            body.send_control("play_start")
            if self._translation_mode_enabled():
                # Caption-turn audio never reaches here, so playback in
                # translation mode is the English speech turn (D-08).
                self._send_translation_wait(body, True)
        body.levels.add_model(audio)
        self._queue_answer_pcm(body, self._to_play_rate(body, audio, sample_rate))
        if body.answer_end_timer is not None:
            body.answer_end_timer.cancel()
        body.answer_end_timer = asyncio.get_running_loop().call_later(ANSWER_GAP_S, self._end_answer, body)

    def _to_play_rate(self, body: _Body, audio: NDArray[np.int16], sample_rate: int) -> NDArray[np.int16]:
        """Return ``audio`` at the body's play rate; untouched when the rates already match."""
        resampler = body.resampler
        if resampler is not None and resampler.source_rate != sample_rate:
            self._queue_answer_pcm(body, resampler.flush())  # the model rate changed mid-answer
            resampler = body.resampler = None
        if sample_rate == body.play_rate:
            return audio
        if resampler is None:
            resampler = body.resampler = StreamingResampler(sample_rate, body.play_rate)
            logger.debug("Resampling answer audio %d Hz -> %d Hz for %r.", sample_rate, body.play_rate, body.name)
        return resampler.process(audio)

    def _queue_answer_pcm(self, body: _Body, audio: NDArray[np.int16]) -> None:
        """High-pass (when the body asked for it) and frame audio already at the play rate."""
        clipped = body.resampler.take_clipped_samples() if body.resampler is not None else 0
        if body.highpass is not None:
            audio = body.highpass.process(audio)
            clipped += body.highpass.take_clipped_samples()
        body.levels.add_sent(audio, clipped)
        body.pcm_tail += audio.tobytes()
        frame_bytes = body.frame_bytes
        while len(body.pcm_tail) >= frame_bytes:
            body.outbox.put_nowait(bytes(body.pcm_tail[:frame_bytes]))
            body.answer_bytes += frame_bytes
            del body.pcm_tail[:frame_bytes]

    def _end_answer(self, body: _Body) -> None:
        if body is not self._body or not body.playing:
            return
        if body.resampler is not None:
            self._queue_answer_pcm(body, body.resampler.flush())
            body.resampler = None
        if body.pcm_tail:
            body.outbox.put_nowait(bytes(body.pcm_tail.ljust(body.frame_bytes, b"\x00")))
            body.answer_bytes += body.frame_bytes
            body.pcm_tail.clear()
        body.playing = False
        body.awaiting_done = True
        body.send_control("play_end")
        body.answer_end_timer = None
        logger.info("Remote body %r answer levels: %s.", body.name, body.levels.summary(body.play_rate))
        # Answer audio is sent unpaced, so play_end can reach the body long before it stops playing.
        # Count the timeout from when playback should end (never before play_end), not from play_end.
        now = time.monotonic()
        playback_s = body.answer_bytes / (body.play_rate * 2)
        expected_end = max(body.answer_started_at + playback_s, now)
        body.play_done_timer = asyncio.get_running_loop().call_later(
            expected_end - now + PLAY_DONE_TIMEOUT_S, self._on_play_done_timeout, body
        )

    def _cut_answer(self) -> None:
        body = self._body
        if body is None or not body.playing:
            return
        queued = []
        while not body.outbox.empty():
            queued.append(body.outbox.get_nowait())
        for item in queued:
            if isinstance(item, str):  # keep control messages, drop audio
                body.outbox.put_nowait(item)
            else:
                body.answer_bytes -= len(item)
        body.pcm_tail.clear()
        body.resampler = None  # drop what is still inside the filters too
        if body.highpass is not None:
            body.highpass.reset()
        body.levels.cut = True
        if body.answer_end_timer is not None:
            body.answer_end_timer.cancel()
        self._end_answer(body)

    def _on_play_done(self, body: _Body) -> None:
        if not body.awaiting_done:
            logger.debug("Remote body %r sent play_done outside playback; ignored.", body.name)
            return
        if body.play_done_timer is not None:
            body.play_done_timer.cancel()
            body.play_done_timer = None
        body.awaiting_done = False
        self._send_translation_wait(body, False)  # release only after play_done (D-30)
        body.deaf_until = time.monotonic() + HALF_DUPLEX_MARGIN_S

    def _on_play_done_timeout(self, body: _Body) -> None:
        body.play_done_timer = None
        if body is not self._body or not body.awaiting_done:
            return
        body.awaiting_done = False
        self._send_translation_wait(body, False)  # never leave the icon stuck on
        logger.warning(
            "Remote body %r sent no play_done within %.1f s of expected playback end; listening again.",
            body.name,
            PLAY_DONE_TIMEOUT_S,
        )


async def _close_quietly(websocket: WebSocket, code: int, reason: str) -> None:
    """Close a body WebSocket that may already be closed."""
    try:
        await websocket.close(code=code, reason=reason)
    except (WebSocketDisconnect, RuntimeError, OSError) as e:
        logger.debug("Remote body close skipped: %s", e)
