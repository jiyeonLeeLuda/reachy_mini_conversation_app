"""Pin the current behaviour of LocalStream.record_loop and play_loop against fakes."""

import asyncio
from types import SimpleNamespace
from typing import Any
from collections.abc import Iterator

import numpy as np
import pytest
from numpy.typing import NDArray

from reachy_mini_conversation_app.console import LocalStream
from reachy_mini_conversation_app.streaming import AdditionalOutputs


LOOP_TIMEOUT_S = 2.0


class _FakeAudioService:
    """AudioDeviceService stand-in: optional custom-mic frames, pass-through gate and leveling."""

    def __init__(self, frames: list[NDArray[np.float32] | None] | None = None, gated: bool = False) -> None:
        self._frames: Iterator[NDArray[np.float32] | None] = iter(frames or [])
        self._gated = gated

    def get_audio_sample(self) -> NDArray[np.float32] | None:
        return next(self._frames, None)

    def process_noise_gate(self, audio: NDArray[np.float32]) -> tuple[NDArray[np.float32], bool]:
        if self._gated:
            return np.zeros_like(audio), True
        return audio, False

    def normalize_audio(self, audio: NDArray[np.float32]) -> NDArray[np.float32]:
        return audio

    def close(self) -> None:
        pass


class _FakeWakeListener:
    """Records every fed frame into a shared event log."""

    def __init__(self, events: list[tuple[str, Any]]) -> None:
        self._events = events

    def feed(self, sample_rate: int, audio: NDArray[np.int16]) -> None:
        self._events.append(("wake", (sample_rate, audio)))


class _FakeRecordMedia:
    """Robot media that yields scripted mic frames, then asks the stream to stop."""

    def __init__(self, frames: list[NDArray[np.float32] | None], sample_rate: int = 16000) -> None:
        self._frames = list(frames)
        self.sample_rate = sample_rate
        self.calls = 0
        self.stream: LocalStream | None = None

    def get_input_audio_samplerate(self) -> int:
        return self.sample_rate

    def get_audio_sample(self) -> NDArray[np.float32] | None:
        self.calls += 1
        if self._frames:
            return self._frames.pop(0)
        assert self.stream is not None
        self.stream._stop_event.set()
        return None


class _RecordingHandler:
    """Handler whose receive() and emit() are scripted for the loop tests."""

    def __init__(self, events: list[tuple[str, Any]], outputs: list[Any] | None = None) -> None:
        self._events = events
        self._outputs = list(outputs or [])
        self.stream: LocalStream | None = None

    async def receive(self, frame: tuple[int, NDArray[np.int16]]) -> None:
        self._events.append(("receive", frame))

    async def emit(self) -> Any:
        if self._outputs:
            return self._outputs.pop(0)
        assert self.stream is not None
        self.stream._stop_event.set()
        return None  # an unknown output type: play_loop logs and ignores it


def _stereo(value: float, samples: int = 4) -> NDArray[np.float32]:
    return np.full((samples, 2), value, dtype=np.float32)


def _make_record_stream(
    media: _FakeRecordMedia,
    events: list[tuple[str, Any]],
    *,
    audio_service: _FakeAudioService | None = None,
    with_wake_listener: bool = True,
) -> LocalStream:
    handler = _RecordingHandler(events)
    stream = LocalStream(handler, SimpleNamespace(media=media))  # type: ignore[arg-type]
    stream._audio_service = audio_service or _FakeAudioService()  # type: ignore[assignment]
    stream._wake_listener = _FakeWakeListener(events) if with_wake_listener else None
    media.stream = stream
    handler.stream = stream
    return stream


def _run(coro: Any) -> None:
    asyncio.run(asyncio.wait_for(coro, timeout=LOOP_TIMEOUT_S))


def test_record_loop_forwards_robot_frames_as_int16_with_input_rate() -> None:
    """Robot mic frames reach handler.receive as (input rate, int16) without channel mixing."""
    events: list[tuple[str, Any]] = []
    media = _FakeRecordMedia([_stereo(0.5)], sample_rate=44100)
    stream = _make_record_stream(media, events, with_wake_listener=False)

    _run(stream.record_loop())

    received = [payload for kind, payload in events if kind == "receive"]
    assert len(received) == 1
    rate, audio = received[0]
    assert rate == 44100
    assert audio.dtype == np.int16
    assert audio.shape == (4, 2)
    assert np.all(audio == int(0.5 * 32767))


def test_record_loop_feeds_wake_listener_before_handler() -> None:
    """The wake listener gets the raw int16 frame first, then the handler."""
    events: list[tuple[str, Any]] = []
    media = _FakeRecordMedia([_stereo(0.25)])
    stream = _make_record_stream(media, events)

    _run(stream.record_loop())

    assert [kind for kind, _ in events] == ["wake", "receive"]
    wake_rate, wake_audio = events[0][1]
    assert wake_rate == 16000
    assert wake_audio.dtype == np.int16
    assert wake_audio.shape == (4, 2)


def test_record_loop_muted_still_feeds_wake_listener() -> None:
    """A muted mic skips the handler but still feeds the wake listener."""
    events: list[tuple[str, Any]] = []
    media = _FakeRecordMedia([_stereo(0.25), _stereo(0.25)])
    stream = _make_record_stream(media, events)
    stream._mic_muted = True

    _run(stream.record_loop())

    assert [kind for kind, _ in events] == ["wake", "wake"]


def test_record_loop_gated_frame_skips_handler_but_feeds_wake_listener() -> None:
    """A noise-gated frame is not sent to the handler; the wake listener still hears it."""
    events: list[tuple[str, Any]] = []
    media = _FakeRecordMedia([_stereo(0.25)])
    stream = _make_record_stream(media, events, audio_service=_FakeAudioService(gated=True))

    _run(stream.record_loop())

    assert [kind for kind, _ in events] == ["wake"]


def test_record_loop_prefers_audio_service_sample_over_robot_media() -> None:
    """A custom-mic frame from AudioDeviceService is used and robot media is not polled that turn."""
    events: list[tuple[str, Any]] = []
    media = _FakeRecordMedia([_stereo(-0.5)])
    service = _FakeAudioService(frames=[_stereo(0.5)])
    stream = _make_record_stream(media, events, audio_service=service, with_wake_listener=False)

    _run(stream.record_loop())

    received = [payload[1] for kind, payload in events if kind == "receive"]
    assert [int(audio[0, 0]) for audio in received] == [int(0.5 * 32767), int(-0.5 * 32767)]
    # Turn 1 used the service frame, turn 2 the robot frame, turn 3 found nothing and stopped.
    assert media.calls == 2


def test_record_loop_skips_none_samples() -> None:
    """None samples feed neither the wake listener nor the handler."""
    events: list[tuple[str, Any]] = []
    media = _FakeRecordMedia([None, _stereo(0.25), None])
    stream = _make_record_stream(media, events)

    _run(stream.record_loop())

    assert [kind for kind, _ in events] == ["wake", "receive"]


class _FakePlayMedia:
    """Robot media that records every pushed playback frame."""

    def __init__(self) -> None:
        self.pushed: list[NDArray[np.float32]] = []

    def push_audio_sample(self, frame: NDArray[np.float32]) -> None:
        self.pushed.append(frame)


def _run_play_loop(outputs: list[Any]) -> list[NDArray[np.float32]]:
    media = _FakePlayMedia()
    handler = _RecordingHandler([], outputs)
    stream = LocalStream(handler, SimpleNamespace(media=media))  # type: ignore[arg-type]
    handler.stream = stream
    _run(stream.play_loop())
    return media.pushed


def test_play_loop_pushes_mono_float32_from_int16() -> None:
    """A 1-D int16 frame is pushed as float32 scaled by 1/32768."""
    pushed = _run_play_loop([(24000, np.array([16384, -16384, 0], dtype=np.int16))])

    assert len(pushed) == 1
    assert pushed[0].dtype == np.float32
    np.testing.assert_allclose(pushed[0], [0.5, -0.5, 0.0])


def test_play_loop_takes_channel_zero_of_channels_last_frame() -> None:
    """An (N, C) frame is reduced to its first channel."""
    frame = np.stack([np.full(5, 0.25), np.full(5, -0.25)], axis=1).astype(np.float32)  # (5, 2)

    pushed = _run_play_loop([(24000, frame)])

    assert pushed[0].shape == (5,)
    np.testing.assert_allclose(pushed[0], 0.25)


def test_play_loop_transposes_channels_first_frame() -> None:
    """A (C, N) frame with N > C is transposed, then reduced to its first channel."""
    frame = np.stack([np.full(5, 0.25), np.full(5, -0.25)], axis=0).astype(np.float32)  # (2, 5)

    pushed = _run_play_loop([(24000, frame)])

    assert pushed[0].shape == (5,)
    np.testing.assert_allclose(pushed[0], 0.25)


def test_play_loop_keeps_single_channel_frame_two_dimensional() -> None:
    """Current behaviour: a (1, N) frame becomes (N, 1) and is pushed without flattening."""
    pushed = _run_play_loop([(24000, np.full((1, 5), 0.25, dtype=np.float32))])

    assert pushed[0].shape == (5, 1)


def test_play_loop_skips_empty_audio_and_additional_outputs() -> None:
    """Empty frames and AdditionalOutputs are never pushed to the speaker."""
    outputs = [
        (24000, np.zeros(0, dtype=np.int16)),
        AdditionalOutputs({"role": "assistant", "content": "hello"}),
        (24000, np.array([1000], dtype=np.int16)),
    ]

    pushed = _run_play_loop(outputs)

    assert len(pushed) == 1
    assert pushed[0].shape == (1,)


@pytest.mark.parametrize("emitted_rate", [16000, 24000, 48000])
def test_play_loop_ignores_emitted_sample_rate(emitted_rate: int) -> None:
    """Current behaviour: play_loop does not resample; the emitted rate is dropped."""
    samples = np.linspace(-0.5, 0.5, 7, dtype=np.float32)

    pushed = _run_play_loop([(emitted_rate, samples)])

    np.testing.assert_array_equal(pushed[0], samples)
