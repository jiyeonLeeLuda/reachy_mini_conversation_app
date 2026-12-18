"""Gemini Live API realtime conversation backend."""

from __future__ import annotations
import os
import json
import time
import uuid
import random
import asyncio
import logging
from typing import TYPE_CHECKING, Any, Optional
from dataclasses import field, dataclass

import numpy as np
from google import genai
from google.genai import types, errors
from numpy.typing import NDArray

from reachy_mini_conversation_app.tools import core_tools
from reachy_mini_conversation_app.config import config, set_custom_profile
from reachy_mini_conversation_app.prompts import (
    get_session_instructions,
    get_session_greeting_prompt,
)
from reachy_mini_conversation_app.streaming import (
    AdditionalOutputs,
    audio_to_int16,
    normalize_audio_frame,
)
from reachy_mini_conversation_app.openai_realtime import resample_pcm
from reachy_mini_conversation_app.tools.core_tools import ToolSpec, ToolDependencies, get_tool_specs
from reachy_mini_conversation_app.conversation_handler import HandlerOutput, ConversationHandler
from reachy_mini_conversation_app.tools.background_tool_manager import (
    ToolCallRoutine,
    ToolNotification,
    BackgroundToolManager,
)


if TYPE_CHECKING:
    from google.genai.live import AsyncSession

logger = logging.getLogger(__name__)

# Translation spike logging: extra per-turn measurement lines, enabled only
# when TRANSLATION_SPIKE_LOG=1. No behavior change when disabled.
_SPIKE_LOG: bool = os.environ.get("TRANSLATION_SPIKE_LOG") == "1"

# ---------------------------------------------------------------------------
# Tuning constants (adjust at module top before modifying session internals)
# ---------------------------------------------------------------------------
GEMINI_INPUT_SAMPLE_RATE: int = 16000
GEMINI_OUTPUT_SAMPLE_RATE: int = 24000
RECONNECT_MAX_ATTEMPTS: int = 5
RECONNECT_BASE_DELAY_S: float = 1.0
_FALLBACK_OUTPUT_SAMPLE_RATE: int = 16000

# Translation mode (SDD ch.3-4): direction comes from the output text language.
# Enabled by TRANSLATION_MODE=1, a translation profile, or the stage-3
# voice toggle; set_translation_mode() overrides env/profile.
TRANSLATION_PROFILES: frozenset[str] = frozenset({"translation", "translation_spike"})
_TRANSLATION_SILENCE_MARKERS: frozenset[str] = frozenset({"<no speech>", "{pause}"})
TRANSLATION_ON_PHRASE = "번역 모드 켜줘"
TRANSLATION_OFF_PHRASE = "번역 모드 꺼줘"


def _normalize_translation_command(text: str) -> str:
    """Normalize spacing/punctuation for exact fixed-phrase matching (D-33/D-39)."""
    return "".join(ch for ch in text if ch.isalnum())


def translation_command(text: str) -> bool | None:
    """Return True/False for the fixed on/off phrases, else None."""
    normalized = _normalize_translation_command(text)
    if normalized == _normalize_translation_command(TRANSLATION_ON_PHRASE):
        return True
    if normalized == _normalize_translation_command(TRANSLATION_OFF_PHRASE):
        return False
    return None


def _classify_output_language(text: str) -> str | None:
    """Return "ko" or "en" by letter counts, or None when ambiguous/empty."""
    hangul = sum(1 for ch in text if "\uac00" <= ch <= "\ud7a3" or "\u3131" <= ch <= "\u3163")
    latin = sum(1 for ch in text if ch.isascii() and ch.isalpha())
    if hangul == latin:
        return None
    return "ko" if hangul > latin else "en"


def _strip_translation_silence_markers(text: str) -> str:
    """Remove silence markers the model may prefix to a translation.

    In an AUDIO session the model sometimes emits "<no speech>" (often
    split across transcription chunks, e.g. "<no" first) before the
    Korean caption text. The marker must not reach the caption or the
    language classifier: its Latin letters would route the turn to
    speech and play the audio that caption turns must drop.
    """
    cleaned = text
    for marker in _TRANSLATION_SILENCE_MARKERS:
        cleaned = cleaned.replace(marker, "")
    return cleaned.strip()


def _is_partial_silence_marker(text: str) -> bool:
    """True when text is only the beginning of a silence marker."""
    return bool(text) and any(
        marker.startswith(text) and text != marker
        for marker in _TRANSLATION_SILENCE_MARKERS
    )


# Gemini Live prebuilt voice catalog (validate via real calls per Task 5)
GEMINI_AVAILABLE_VOICES: list[str] = [
    "Puck",
    "Charon",
    "Kore",
    "Fenrir",
    "Aoede",
    "Leda",
    "Orus",
    "Zephyr",
]


@dataclass
class _ToolCallGroup:
    """Function calls that arrived in one LiveServerToolCall message.

    Gemini requires the FunctionResponses of one message to be sent together, but
    groups from *different* messages are independent: a long-running tool from an
    earlier turn must not hold back the responses of a later turn's calls.
    """

    pending: set[str] = field(default_factory=set)
    responses: list[types.FunctionResponse] = field(default_factory=list)


def _is_websocket_close(exc: BaseException) -> bool:
    """Return True if exc looks like a WebSocket close / connection-lost error."""
    type_name = type(exc).__name__
    module = getattr(type(exc), "__module__", "") or ""
    return "ConnectionClosed" in type_name or "websocket" in module.lower()


# ---------------------------------------------------------------------------
# Tool spec conversion helpers (Task 3)
# ---------------------------------------------------------------------------

_ALLOWED_SCHEMA_KEYS: frozenset[str] = frozenset({"type", "description", "enum", "properties", "required", "items"})

_JSON_TYPE_TO_GEMINI: dict[str, "types.Type"] = {
    "string": types.Type.STRING,
    "number": types.Type.NUMBER,
    "integer": types.Type.INTEGER,
    "boolean": types.Type.BOOLEAN,
    "array": types.Type.ARRAY,
    "object": types.Type.OBJECT,
}


def _filter_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Recursively strip JSON Schema keys not supported by Gemini FunctionDeclaration."""
    filtered: dict[str, Any] = {}
    for key, value in schema.items():
        if key not in _ALLOWED_SCHEMA_KEYS:
            continue
        if key == "properties" and isinstance(value, dict):
            filtered[key] = {k: _filter_schema(v) for k, v in value.items()}
        elif key == "items" and isinstance(value, dict):
            filtered[key] = _filter_schema(value)
        else:
            filtered[key] = value
    return filtered


def _build_schema(raw: dict[str, Any]) -> "types.Schema":
    """Convert a filtered JSON Schema dict to a types.Schema instance."""
    filtered = _filter_schema(raw)
    kwargs: dict[str, Any] = {}

    type_str = filtered.get("type")
    if isinstance(type_str, str):
        kwargs["type"] = _JSON_TYPE_TO_GEMINI.get(type_str.lower(), types.Type.OBJECT)

    if "description" in filtered:
        kwargs["description"] = filtered["description"]
    if "enum" in filtered:
        kwargs["enum"] = filtered["enum"]
    if "required" in filtered:
        kwargs["required"] = filtered["required"]
    if "properties" in filtered and isinstance(filtered["properties"], dict):
        kwargs["properties"] = {k: _build_schema(v) for k, v in filtered["properties"].items()}
    if "items" in filtered and isinstance(filtered["items"], dict):
        kwargs["items"] = _build_schema(filtered["items"])

    return types.Schema(**kwargs)


def tool_specs_to_gemini(tool_specs: list[ToolSpec]) -> list["types.Tool"]:
    """Convert OpenAI-format ToolSpec list to a single types.Tool with all declarations.

    JSON Schema keys not supported by Gemini are silently dropped (allowlist:
    type/description/enum/properties/required/items).

    Tools that opt out of a spoken follow-up (``needs_response = False``) are declared
    NON_BLOCKING so their result can later be sent with ``scheduling=SILENT``: a BLOCKING
    result always triggers a new generation, which made the model repeat the sentence it
    had just said whenever a turn mixed speech with e.g. play_emotion.
    """
    registered_tools = core_tools.get_tools()
    declarations: list[types.FunctionDeclaration] = []
    for spec in tool_specs:
        params_raw = spec.get("parameters", {})
        schema = _build_schema(params_raw)
        tool = registered_tools.get(spec["name"])
        declarations.append(
            types.FunctionDeclaration(
                name=spec["name"],
                description=spec.get("description", ""),
                parameters=schema,
                behavior=None if tool is None or tool.needs_response else types.Behavior.NON_BLOCKING,
            )
        )
    if not declarations:
        return []
    return [types.Tool(function_declarations=declarations)]


def _sanitize_for_model(tool_name: str, tool_result: dict[str, Any]) -> dict[str, Any]:
    """Remove bulky transport-only fields before sending tool output back to the model.

    Mirrors HuggingFaceRealtimeHandler._sanitize_tool_result_for_model semantics.
    """
    if tool_name == "camera" and "b64_im" in tool_result:
        sanitized = dict(tool_result)
        sanitized.pop("b64_im", None)
        sanitized["image_attached"] = True
        return sanitized
    return tool_result


class GeminiRealtimeHandler(ConversationHandler):
    """Realtime stream handler for the Gemini Live API.

    Implements ConversationHandler directly (not via HF/OpenAI chain) because
    the Gemini Live SDK protocol differs entirely from the OpenAI Realtime API.
    """

    # AsyncStreamHandler requires SAMPLE_RATE so the framework delivers audio
    # at this rate to receive().
    SAMPLE_RATE: int = GEMINI_INPUT_SAMPLE_RATE

    _output_sample_rate: Optional[int] = None

    def __init__(
        self,
        deps: ToolDependencies,
        instance_path: Optional[str] = None,
        startup_voice: Optional[str] = None,
    ) -> None:
        """Initialize the handler.

        Args:
            deps: Tool dependencies (reachy_mini, movement_manager, …).
            instance_path: Path used to resolve the persona profile.
            startup_voice: Optional voice name override for this session.

        """
        super().__init__()
        self.deps = deps
        self.instance_path = instance_path
        # Let the toggle_translation_mode tool reach this handler (general profiles).
        deps.toggle_translation_mode = self._request_translation_mode_toggle

        # Duck-typing contract: console.py _backend_connected() checks this.
        self.connection: "AsyncSession | None" = None

        from reachy_mini_conversation_app.conversation_handler import QueueItem

        self.output_queue: asyncio.Queue[QueueItem] = asyncio.Queue()
        self.tool_manager: BackgroundToolManager = BackgroundToolManager()

        self._connected_event: asyncio.Event = asyncio.Event()
        self._startup_greeting_sent: bool = False
        self._receive_task: Optional[asyncio.Task] = None  # type: ignore[type-arg]

        # Local standby state (wake-word path): True while the Gemini session is
        # intentionally closed awaiting a wake word.  _run_handler_startup_loop in
        # console.py checks this flag to suppress auto-reconnect during standby.
        self._local_standby: bool = False

        # Event loop captured at start_up() time; used by request_local_standby()
        # to schedule the coroutine from the synchronous go_to_sleep_action path.
        self._asyncio_loop: "asyncio.AbstractEventLoop | None" = None

        # Persist the voice so it survives reconnects.
        self._voice_override: Optional[str] = self._resolve_gemini_voice(startup_voice)

        # Stored after start_up() so _restart_session() can reuse it.
        self._client: Optional[genai.Client] = None

        # Task 2b: turn-level state for transcription and speaking signals.
        self._is_speaking_current_turn: bool = False
        self._input_transcript_buffer: str = ""
        self._output_transcript_buffer: str = ""

        # Translation routing state (SDD 4-1-2): per-turn direction, the model
        # audio held until the first output chunk classifies the turn, and the
        # previous turn's direction for ambiguous/empty output (D-06).
        self._translation_mode_override: bool | None = None
        self._translation_direction: str | None = None  # None, "caption", "speech"
        self._translation_previous_direction: str | None = None
        self._translation_audio_buffer: list[NDArray[np.int16]] = []
        self._translation_buffered_bytes: int = 0
        self._translation_dropped_bytes: int = 0
        self._translation_turn_counter: int = 0
        self._translation_turn_id: str | None = None
        self._translation_caption_seq: int = 0
        self._translation_command: bool | None = None  # fixed phrase seen this turn
        self._translation_previous_profile: str | None = None
        self._translation_toggle_task: asyncio.Task[None] | None = None
        self._translation_toggle_lock = asyncio.Lock()  # voice and triple tap must not restart together

        # Translation spike logging counters (only used when _SPIKE_LOG).
        self._spike_turn_started_at: Optional[float] = None
        self._spike_first_input_at: Optional[float] = None
        self._spike_first_output_at: Optional[float] = None
        self._spike_first_audio_at: Optional[float] = None
        self._spike_input_chunks: int = 0
        self._spike_interim_input_chunks: int = 0
        self._spike_output_chunks: int = 0
        self._spike_audio_chunks: int = 0
        self._spike_audio_bytes: int = 0

        # Task 3: parallel tool-call batching state.
        # call_ids of every function_call (across all groups) that has not yet returned.
        self._in_flight_tool_calls: set[str] = set()
        # Maps call_id → the group (one per LiveServerToolCall message) it belongs to.
        # Each group is flushed independently once all of *its* calls have returned,
        # so a long-running tool (pomodoro_timer, build_insight) never blocks the
        # responses of calls issued in later turns.
        self._tool_call_groups: dict[str, _ToolCallGroup] = {}
        # Maps call_id → tool name (FunctionResponse requires name in addition to id).
        self._call_id_to_name: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _resolve_gemini_voice(self, voice: Optional[str]) -> Optional[str]:
        """Normalize a voice name against the Gemini catalog.

        Returns the canonical (title-cased) name, or None if the input is
        absent or unsupported (logs a warning in the latter case).
        """
        if not voice:
            return None
        by_lower = {v.lower(): v for v in GEMINI_AVAILABLE_VOICES}
        normalized = by_lower.get(voice.strip().lower())
        if normalized is None:
            logger.warning(
                "Ignoring unsupported Gemini voice %r; expected one of %s",
                voice,
                GEMINI_AVAILABLE_VOICES,
            )
        return normalized

    def _active_voice(self) -> str:
        """Return the voice that will be used for the next session."""
        if self._voice_override:
            return self._voice_override
        return (getattr(config, "GEMINI_VOICE", None) or "Kore").strip() or "Kore"

    # ------------------------------------------------------------------
    # Translation routing (SDD 4-1-2)
    # ------------------------------------------------------------------

    def set_translation_mode(self, enabled: bool | None) -> None:
        """Force translation routing on/off, or None to follow env/profile."""
        self._translation_mode_override = enabled

    def _translation_mode_enabled(self) -> bool:
        if self._translation_mode_override is not None:
            return self._translation_mode_override
        if os.environ.get("TRANSLATION_MODE") == "1":
            return True
        profile = (getattr(config, "REACHY_MINI_CUSTOM_PROFILE", None) or "").strip()
        return profile in TRANSLATION_PROFILES

    def translation_mode_enabled(self) -> bool:
        """Public state for console wake-word suppression (D-19)."""
        return self._translation_mode_enabled()

    async def toggle_translation_mode(self, enabled: bool, *, trigger: str = "voice") -> bool:
        """Toggle translation mode, one restart at a time (voice or triple tap)."""
        async with self._translation_toggle_lock:
            return await self._toggle_translation_mode_locked(enabled, trigger=trigger)

    async def flip_translation_mode(self, *, trigger: str = "triple_tap") -> bool:
        """Flip translation mode; the current state is read under the toggle lock."""
        async with self._translation_toggle_lock:
            return await self._toggle_translation_mode_locked(not self._translation_mode_enabled(), trigger=trigger)

    async def _toggle_translation_mode_locked(self, enabled: bool, *, trigger: str = "voice") -> bool:
        """Switch profile/routing, notify the body, close and reconnect (D-41).

        Returns False when already in the requested state. The current
        session is closed by _restart_session() and a new one is opened
        with the translation profile (on) or the previous profile (off),
        so system instructions are restored by reconnect (D-17).
        """
        if self._translation_mode_enabled() == enabled:
            return False
        if enabled:
            current = (getattr(config, "REACHY_MINI_CUSTOM_PROFILE", None) or "").strip() or None
            if current not in TRANSLATION_PROFILES:
                self._translation_previous_profile = current
            set_custom_profile("translation")
            self.set_translation_mode(True)
            self._startup_greeting_sent = True  # translation profile stays silent
        else:
            set_custom_profile(self._translation_previous_profile)
            self._translation_previous_profile = None
            self.set_translation_mode(False)
            self._startup_greeting_sent = False
        core_tools.initialize_tools(force=True)
        self._reset_translation_turn(keep_direction=False)
        self._translation_previous_direction = None
        mode: dict[str, Any] = {"enabled": enabled, "trigger": trigger}
        if not enabled:
            mode["session_action"] = "close"
        await self.output_queue.put(AdditionalOutputs({"role": "translation_mode", "content": mode}))
        logger.info("[translation] mode enabled=%s trigger=%s", enabled, trigger)
        if self._client is not None:
            await self._restart_session()
        return True

    def _schedule_translation_toggle(self, enabled: bool, *, trigger: str = "voice") -> None:
        if self._translation_toggle_task is not None and not self._translation_toggle_task.done():
            return
        self._translation_toggle_task = asyncio.create_task(
            self.toggle_translation_mode(enabled, trigger=trigger),
            name="translation-mode-toggle",
        )

    def _request_translation_mode_toggle(self, enabled: bool) -> dict[str, Any]:
        """Tool entrypoint: schedule the toggle and return at once.

        Blocking would deadlock: toggling restarts the session, whose teardown
        shuts down the tool manager, which waits for this very tool to finish
        (same reason go_to_sleep is fire-and-forget).
        """
        self._schedule_translation_toggle(enabled, trigger="tool")
        return {"status": "translation_mode_on" if enabled else "translation_mode_off"}

    def _ensure_translation_turn(self) -> str:
        if self._translation_turn_id is None:
            self._translation_turn_counter += 1
            self._translation_turn_id = f"turn-{self._translation_turn_counter:06d}"
        return self._translation_turn_id

    def _reset_translation_turn(self, *, keep_direction: bool) -> None:
        if keep_direction and self._translation_direction is not None:
            self._translation_previous_direction = self._translation_direction
        self._translation_direction = None
        self._translation_audio_buffer = []
        self._translation_buffered_bytes = 0
        self._translation_dropped_bytes = 0
        self._translation_turn_id = None
        self._translation_caption_seq = 0

    async def _flush_translation_audio(self) -> None:
        """Queue the held model audio for playback, in arrival order."""
        buffered, self._translation_audio_buffer = self._translation_audio_buffer, []
        self._translation_buffered_bytes = 0
        for audio_array in buffered:
            await self.output_queue.put((GEMINI_OUTPUT_SAMPLE_RATE, audio_array))
        if buffered and not self._is_speaking_current_turn:
            self._is_speaking_current_turn = True
            self.deps.movement_manager.set_speaking(True)
            self._mark_activity("assistant_audio_delta")

    def _drop_translation_audio(self) -> None:
        self._translation_dropped_bytes += self._translation_buffered_bytes
        self._translation_audio_buffer = []
        self._translation_buffered_bytes = 0

    async def _queue_translation_caption(self, *, is_final: bool) -> None:
        """Send the accumulated output text as one caption update (SDD 3-1-2)."""
        text = _strip_translation_silence_markers(self._output_transcript_buffer.strip())
        if not text or _is_partial_silence_marker(text):
            return
        caption = {
            "text": text,
            "turn_id": self._ensure_translation_turn(),
            "is_final": is_final,
            "seq": self._translation_caption_seq,
        }
        self._translation_caption_seq += 1
        await self.output_queue.put(AdditionalOutputs({"role": "translation_caption", "content": caption}))
        # Metadata only: utterance text never reaches the log (D-24).
        logger.info(
            "[translation] caption turn_id=%s seq=%d is_final=%s chars=%d dropped_audio_bytes=%d",
            caption["turn_id"],
            caption["seq"],
            is_final,
            len(text),
            self._translation_dropped_bytes,
        )

    async def _classify_translation_turn(self, *, final: bool = False) -> None:
        """Classify an unclassified turn from the accumulated output text."""
        if self._translation_direction is not None:
            return
        text = _strip_translation_silence_markers(self._output_transcript_buffer.strip())
        if not text or _is_partial_silence_marker(text):
            # Silence-marker-only turn: drop the held audio, show nothing.
            # A partial marker ("<no") waits for the next chunk unless the
            # turn is ending, so its Latin letters never route to speech.
            if self._output_transcript_buffer.strip() and (
                final or not _is_partial_silence_marker(text)
            ):
                self._translation_direction = "caption"
                self._drop_translation_audio()
            return
        language = _classify_output_language(text)
        if language is None:
            return  # wait for a later chunk; turn end falls back to D-06
        self._translation_direction = "caption" if language == "ko" else "speech"
        logger.info(
            "[translation] classified turn_id=%s direction=%s buffered_audio_bytes=%d",
            self._ensure_translation_turn(),
            self._translation_direction,
            self._translation_buffered_bytes,
        )
        if self._translation_direction == "caption":
            self._drop_translation_audio()
        else:
            await self._flush_translation_audio()

    # ------------------------------------------------------------------
    # Translation spike logging (TRANSLATION_SPIKE_LOG=1 only)
    # ------------------------------------------------------------------

    def _spike_now(self) -> float:
        """Seconds since the first spike event of this turn."""
        now = time.monotonic()
        if self._spike_turn_started_at is None:
            self._spike_turn_started_at = now
        return now - self._spike_turn_started_at

    def _spike_log_transcription(
        self, kind: str, transcription: Any, buffer_chars: Optional[int] = None
    ) -> None:
        """Log one transcription object, including empty-text objects."""
        if not _SPIKE_LOG or transcription is None:
            return
        t = self._spike_now()
        if kind == "input":
            self._spike_input_chunks += 1
            if self._spike_first_input_at is None:
                self._spike_first_input_at = t
        elif kind == "interim_input":
            self._spike_interim_input_chunks += 1
        elif kind == "output":
            self._spike_output_chunks += 1
            if self._spike_first_output_at is None:
                self._spike_first_output_at = t
        logger.info(
            "[spike] transcription kind=%s t=%.3f chunk=%r buffer_chars=%s "
            "language_code=%r finished=%r start_offset=%r end_offset=%r",
            kind,
            t,
            None if self._translation_mode_enabled() else getattr(transcription, "text", None),
            buffer_chars,
            getattr(transcription, "language_code", None),
            getattr(transcription, "finished", None),
            getattr(transcription, "start_offset", None),
            getattr(transcription, "end_offset", None),
        )

    def _spike_log_audio(self, nbytes: int) -> None:
        """Count model audio; log the first chunk of the turn."""
        if not _SPIKE_LOG:
            return
        t = self._spike_now()
        self._spike_audio_chunks += 1
        self._spike_audio_bytes += nbytes
        if self._spike_first_audio_at is None:
            self._spike_first_audio_at = t
            logger.info("[spike] model_audio_first t=%.3f bytes=%d", t, nbytes)

    def _spike_log_turn_summary(self, reason: str, final_input: str, final_output: str) -> None:
        """Log per-turn totals (audio may be zero) and reset counters."""
        if not _SPIKE_LOG:
            return
        if self._translation_mode_enabled():  # D-24: metadata only
            final_input = final_output = ""

        def fmt(value: Optional[float]) -> str:
            return "None" if value is None else f"{value:.3f}"

        logger.info(
            "[spike] turn_summary reason=%s input_chunks=%d interim_input_chunks=%d "
            "output_chunks=%d model_audio_chunks=%d model_audio_bytes=%d "
            "model_audio_seconds=%.3f first_input_t=%s first_output_t=%s "
            "first_audio_t=%s final_input=%r final_output=%r",
            reason,
            self._spike_input_chunks,
            self._spike_interim_input_chunks,
            self._spike_output_chunks,
            self._spike_audio_chunks,
            self._spike_audio_bytes,
            self._spike_audio_bytes / 2 / GEMINI_OUTPUT_SAMPLE_RATE,
            fmt(self._spike_first_input_at),
            fmt(self._spike_first_output_at),
            fmt(self._spike_first_audio_at),
            final_input,
            final_output,
        )
        self._spike_turn_started_at = None
        self._spike_first_input_at = None
        self._spike_first_output_at = None
        self._spike_first_audio_at = None
        self._spike_input_chunks = 0
        self._spike_interim_input_chunks = 0
        self._spike_output_chunks = 0
        self._spike_audio_chunks = 0
        self._spike_audio_bytes = 0

    def _get_output_sample_rate(self) -> int:
        """Return (and cache) the playback device sample rate."""
        cached = self._output_sample_rate
        if cached is not None:
            return cached

        if getattr(self.deps, "answer_audio_at_model_rate", False) is True:
            # The remote body resamples to its own rate; the robot speaker's rate does not apply.
            self._output_sample_rate = GEMINI_OUTPUT_SAMPLE_RATE
            logger.info("Playback sample rate: model rate %d Hz (the audio path resamples)", GEMINI_OUTPUT_SAMPLE_RATE)
            return GEMINI_OUTPUT_SAMPLE_RATE

        rate = _FALLBACK_OUTPUT_SAMPLE_RATE
        try:
            reported = self.deps.reachy_mini.media.get_output_audio_samplerate()
        except Exception as e:
            logger.warning("Could not read output sample rate (%s); assuming %d Hz", e, rate)
        else:
            if isinstance(reported, int) and not isinstance(reported, bool) and reported > 0:
                rate = reported
            else:
                logger.warning("Ignoring invalid output sample rate %r; assuming %d Hz", reported, rate)

        self._output_sample_rate = rate
        logger.info(
            "Playback sample rate: %d Hz (model audio is %d Hz)",
            rate,
            GEMINI_OUTPUT_SAMPLE_RATE,
        )
        return rate

    # ------------------------------------------------------------------
    # ConversationHandler ABC — lifecycle
    # ------------------------------------------------------------------

    def _is_connected(self) -> bool:
        """Return whether the Gemini Live session is currently open."""
        return self.connection is not None

    async def start_up(self) -> None:
        """Connect to Gemini Live and run until shutdown, with exponential-backoff reconnects.

        Catches google.genai.errors.APIError and WebSocket close errors, which
        are expected during normal session-timeout reconnects. All other
        exceptions propagate immediately.
        """
        self._asyncio_loop = asyncio.get_running_loop()
        api_key = (getattr(config, "GEMINI_API_KEY", None) or "").strip()
        if not api_key:
            raise RuntimeError("CONVERSATION_BACKEND=gemini requires GEMINI_API_KEY to be set")

        client = genai.Client(api_key=api_key)
        self._client = client

        for attempt in range(1, RECONNECT_MAX_ATTEMPTS + 1):
            try:
                await self._run_live_session(client)
                return  # clean exit — don't retry
            except (errors.APIError, Exception) as exc:
                is_api_err = isinstance(exc, errors.APIError)
                is_ws_close = _is_websocket_close(exc)
                if not (is_api_err or is_ws_close):
                    raise

                # Local standby: session was intentionally closed by enter_local_standby().
                # exit_local_standby() will relaunch the session; do not reconnect here.
                if self._local_standby:
                    return

                logger.warning(
                    "Gemini Live session ended (attempt %d/%d): %s: %s",
                    attempt,
                    RECONNECT_MAX_ATTEMPTS,
                    type(exc).__name__,
                    exc,
                )
                if attempt >= RECONNECT_MAX_ATTEMPTS:
                    raise

                delay = RECONNECT_BASE_DELAY_S * (2 ** (attempt - 1)) + random.uniform(0.0, 0.5)
                logger.info("Reconnecting in %.1f s...", delay)
                await asyncio.sleep(delay)
            finally:
                self.connection = None
                self._connected_event.clear()

    async def _run_live_session(self, client: genai.Client) -> None:
        """Open a single Gemini Live session and run the receive loop until it ends."""
        model = (getattr(config, "GEMINI_LIVE_MODEL", None) or "gemini-3.8-live").strip()
        voice = self._active_voice()

        live_config = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            output_audio_transcription=types.AudioTranscriptionConfig(),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            system_instruction=get_session_instructions(self.instance_path),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))
            ),
            # sliding_window is the validated minimum — empty config causes 1007
            context_window_compression=types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow(),
            ),
            tools=tool_specs_to_gemini(get_tool_specs()),  # type: ignore[arg-type]
        )

        # Clear stale batch state from a previous session before starting.
        self._in_flight_tool_calls.clear()
        self._tool_call_groups.clear()
        self._call_id_to_name.clear()

        self.tool_manager.start_up(tool_callbacks=[self._handle_tool_result])
        try:
            async with client.aio.live.connect(model=model, config=live_config) as session:
                self.connection = session
                self._connected_event.set()
                logger.info("Gemini Live session established (voice=%s, model=%s)", voice, model)

                await self._send_startup_greeting_prompt()

                self._receive_task = asyncio.create_task(self._receive_loop(session), name="gemini-receive-loop")
                try:
                    await self._receive_task
                except asyncio.CancelledError:
                    pass  # shutdown() cancelled the loop
        finally:
            self.connection = None
            self._connected_event.clear()
            await self.tool_manager.shutdown()

    async def _receive_loop(self, session: "AsyncSession") -> None:
        """Consume messages from the Gemini Live session until it closes.

        The SDK's receive() generator ends at every turn boundary (observed:
        greeting turn ends → generator exhausted), not when the session
        closes, so a single async-for would tear the whole session down after
        one turn — the field symptom was "session ended" after every reply or
        tool call. Keep re-entering receive() until the connection itself
        fails (raises ConnectionClosed/APIError) or shutdown() cancels us.
        """
        while True:
            yielded = False
            async for message in session.receive():
                yielded = True
                await self._process_message(message)
            if not yielded:
                # A turn boundary always carries at least one message; an empty
                # iteration means the stream is drained (session closing).
                break

    async def _process_message(self, message: types.LiveServerMessage) -> None:
        """Dispatch a single server message to the appropriate handler."""
        translation = self._translation_mode_enabled()
        # Fixed on/off phrases are commands, not utterances to translate
        # (Q5/D-33/D-39). Peek at input transcription before audio handling
        # so the model's translation of the phrase itself is suppressed.
        sc_peek = message.server_content
        if sc_peek is not None and sc_peek.input_transcription is not None:
            peek_text = sc_peek.input_transcription.text or ""
            if peek_text:
                command = translation_command(self._input_transcript_buffer + peek_text)
                if command is not None:
                    self._translation_command = command
        command_turn = self._translation_command is not None

        # Raw audio output — put on queue for emit() to consume. In translation
        # mode the audio is held until the first output chunk classifies the
        # turn, then dropped (caption) or flushed first (speech) (SDD 4-1-2).
        if message.data:
            audio_bytes: bytes = message.data
            self._spike_log_audio(len(audio_bytes))
            audio_array = np.frombuffer(audio_bytes, dtype=np.int16).reshape(1, -1)
            if command_turn:
                pass  # drop the model's translation of the command phrase
            elif translation and self._translation_direction == "caption":
                self._translation_dropped_bytes += len(audio_bytes)
            elif translation and self._translation_direction is None:
                self._ensure_translation_turn()
                self._translation_audio_buffer.append(audio_array)
                self._translation_buffered_bytes += len(audio_bytes)
            else:
                await self.output_queue.put((GEMINI_OUTPUT_SAMPLE_RATE, audio_array))
                # First audio chunk of a turn: signal speaking start
                if not self._is_speaking_current_turn:
                    self._is_speaking_current_turn = True
                    self.deps.movement_manager.set_speaking(True)
                    self._mark_activity("assistant_audio_delta")

        sc = message.server_content
        if sc is not None:
            # User speech transcription: accumulate and emit partials; flush on turn_complete
            if sc.input_transcription is not None:
                if sc.input_transcription.text:
                    self._input_transcript_buffer += sc.input_transcription.text
                    if not translation and not command_turn:  # D-24 in translation mode
                        self._emit_transcript("user", self._input_transcript_buffer, final=False)
                        await self.output_queue.put(
                            AdditionalOutputs({"role": "user_partial", "content": self._input_transcript_buffer})
                        )
                    self.deps.movement_manager.set_listening(True)
                self._spike_log_transcription(
                    "input", sc.input_transcription, len(self._input_transcript_buffer)
                )

            # Interim input transcription (newer SDKs only): spike logging only
            interim_input = getattr(sc, "interim_input_transcription", None)
            if interim_input is not None:
                self._spike_log_transcription("interim_input", interim_input)

            # Assistant speech transcription: accumulate until turn_complete.
            # In translation mode each chunk also classifies the turn (first
            # classifiable chunk) and updates the caption progressively.
            # Speech turns send captions too (D-36): the Korean speaker sees
            # the English translation on screen while it plays.
            if sc.output_transcription is not None:
                if sc.output_transcription.text:
                    self._output_transcript_buffer += sc.output_transcription.text
                    if translation and not command_turn:
                        self._ensure_translation_turn()
                        await self._classify_translation_turn()
                        if self._translation_direction is not None:
                            await self._queue_translation_caption(is_final=False)
                self._spike_log_transcription(
                    "output", sc.output_transcription, len(self._output_transcript_buffer)
                )

            # Interruption: drain output queue + flush hardware player + stop speaking
            if sc.interrupted:
                while not self.output_queue.empty():
                    try:
                        self.output_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                if self._clear_queue is not None:
                    self._clear_queue()
                self.deps.movement_manager.set_speaking(False)
                self._is_speaking_current_turn = False
                self._spike_log_turn_summary(
                    "interrupted",
                    self._input_transcript_buffer,
                    self._output_transcript_buffer,
                )
                if translation:
                    self._reset_translation_turn(keep_direction=True)
                self._translation_command = None

            # Turn complete: finalize transcripts + stop speaking
            if sc.turn_complete:
                self.deps.movement_manager.set_speaking(False)
                self._is_speaking_current_turn = False
                spike_final_input = self._input_transcript_buffer
                spike_final_output = self._output_transcript_buffer

                if command_turn:
                    command = self._translation_command
                    self._translation_command = None
                    self._input_transcript_buffer = ""
                    self._output_transcript_buffer = ""
                    self._reset_translation_turn(keep_direction=False)
                    self.deps.movement_manager.set_listening(False)
                    if command is not None:
                        self._schedule_translation_toggle(command)
                elif translation:
                    await self._finish_translation_turn()
                else:
                    # Flush accumulated user transcript as final
                    if self._input_transcript_buffer:
                        user_text = self._input_transcript_buffer
                        self._input_transcript_buffer = ""
                        self._emit_transcript("user", user_text, final=True)
                        await self.output_queue.put(AdditionalOutputs({"role": "user", "content": user_text}))
                        self._mark_activity("user_transcription_completed")
                        self.deps.movement_manager.set_listening(False)

                    # Flush accumulated assistant transcript as final
                    if self._output_transcript_buffer:
                        assistant_text = self._output_transcript_buffer
                        self._output_transcript_buffer = ""
                        self._emit_transcript("assistant", assistant_text, final=True)
                        await self.output_queue.put(
                            AdditionalOutputs({"role": "assistant", "content": assistant_text})
                        )
                        self._mark_activity("assistant_transcript_done")

                self._spike_log_turn_summary("turn_complete", spike_final_input, spike_final_output)

        if message.tool_call:
            function_calls = list(message.tool_call.function_calls or [])
            # All calls of one server message form one response group. Register every
            # id before starting any tool so a fast tool cannot flush the group early.
            group = _ToolCallGroup()
            call_ids: list[str] = []
            for fc in function_calls:
                # Use the SDK-provided id (filled as "call_<number>"); synthesize if absent.
                call_id: str = (fc.id or "").strip() or f"synthetic_{uuid.uuid4().hex[:8]}"
                call_ids.append(call_id)
                group.pending.add(call_id)
                self._tool_call_groups[call_id] = group
                self._in_flight_tool_calls.add(call_id)
                self._call_id_to_name[call_id] = fc.name or ""
            for call_id, fc in zip(call_ids, function_calls):
                await self.tool_manager.start_tool(
                    call_id=call_id,
                    tool_call_routine=ToolCallRoutine(
                        tool_name=fc.name or "",
                        args_json_str=json.dumps(dict(fc.args) if fc.args else {}),
                        deps=self.deps,
                    ),
                    is_idle_tool_call=False,
                )
                await self.output_queue.put(AdditionalOutputs({"role": "tool_use", "content": f"Used tool {fc.name}"}))
            self._mark_activity("tool_call_received")

    async def _finish_translation_turn(self) -> None:
        """Close one translation turn at turn_complete (SDD 3-5-1, D-06)."""
        if self._input_transcript_buffer:
            self._input_transcript_buffer = ""
            self._mark_activity("user_transcription_completed")
            self.deps.movement_manager.set_listening(False)
        if self._translation_direction is None:
            await self._classify_translation_turn(final=True)
        if self._translation_direction is None:
            # Ambiguous or empty output: keep the previous turn's direction.
            # With no previous turn there is nothing to keep, so the held
            # audio is dropped rather than played unclassified.
            self._translation_direction = self._translation_previous_direction
            if self._translation_direction == "speech":
                await self._flush_translation_audio()
            else:
                self._drop_translation_audio()
        if self._translation_direction is not None:
            # Final caption for both directions (D-36 for speech turns).
            await self._queue_translation_caption(is_final=True)
        if self._output_transcript_buffer:
            self._output_transcript_buffer = ""
            self._mark_activity("assistant_transcript_done")
        logger.info(
            "[translation] turn_end turn_id=%s direction=%s dropped_audio_bytes=%d",
            self._translation_turn_id,
            self._translation_direction,
            self._translation_dropped_bytes,
        )
        self._reset_translation_turn(keep_direction=True)

    async def _send_startup_greeting_prompt(self) -> None:
        """Inject the session greeting prompt once, immediately after the session opens.

        Uses the same send_client_content path as say() (spike-validated).
        The _startup_greeting_sent flag is per-handler (not per-session) so
        reconnects do not repeat the greeting — matching HF handler semantics.
        """
        if self._startup_greeting_sent or not self.connection:
            return
        greeting_prompt = get_session_greeting_prompt().strip()
        if not greeting_prompt:
            self._startup_greeting_sent = True
            return
        try:
            await self.connection.send_client_content(
                turns={"role": "user", "parts": [{"text": greeting_prompt}]},
                turn_complete=True,
            )
            self._startup_greeting_sent = True
            self._mark_activity("startup_greeting_prompt")
            logger.info("Sent startup greeting prompt")
        except Exception as e:
            logger.warning("Failed to send startup greeting prompt: %s", e)

    async def _handle_tool_result(self, completed_tool: ToolNotification) -> None:
        """Handle a completed tool, batching results until its parallel group is ready.

        Parallel tool calls arrive in one LiveServerToolCall message and Gemini requires
        all FunctionResponses of that message to be sent together — partial sends leave
        the model silent. Results are accumulated per group (one per server message) and
        a group is flushed as soon as every call_id *in that group* has resolved. Groups
        from other messages — e.g. a 25-minute pomodoro_timer started a few turns ago —
        do not delay the flush.
        """
        call_id = completed_tool.id
        tool_name = self._call_id_to_name.get(call_id, completed_tool.tool_name)

        # Build the result dict (errors become {"error": …}, not exceptions).
        if completed_tool.error:
            result_dict: dict[str, Any] = {"error": completed_tool.error}
        elif completed_tool.result is None:
            result_dict = {"error": f"No result returned from tool '{tool_name}'"}
        else:
            result_dict = _sanitize_for_model(completed_tool.tool_name, completed_tool.result)

        logger.debug(
            "Tool '%s' (id=%s) completed: error=%s",
            tool_name,
            call_id,
            completed_tool.error,
        )

        # Resolve the group this call belongs to. An unknown id (e.g. registered by
        # a test or a path that bypassed _process_message) is its own single-call group.
        group = self._tool_call_groups.pop(call_id, None)
        if group is None:
            group = _ToolCallGroup(pending={call_id})
        group.pending.discard(call_id)
        self._in_flight_tool_calls.discard(call_id)

        # Idle tool calls do not get sent to the model; UI output only.
        if completed_tool.is_idle_tool_call:
            return

        # Mirrors the HF handler: errors are always surfaced, silent-opt-out tools only add
        # their result to the context. Without SILENT, Gemini treats a FunctionResponse
        # as a prompt to generate and repeats the reply it gave alongside the call.
        tool = core_tools.get_tools().get(tool_name)
        scheduling = (
            types.FunctionResponseScheduling.SILENT
            if tool is not None and not tool.needs_response and "error" not in result_dict
            else None
        )
        group.responses.append(
            types.FunctionResponse(id=call_id, name=tool_name, response=result_dict, scheduling=scheduling)
        )

        # Flush only once every call in *this* group has completed.
        if group.pending:
            return

        await self._send_tool_responses(group.responses)

    async def _send_tool_responses(self, responses: list[types.FunctionResponse]) -> None:
        """Send one completed group's FunctionResponses to the live session."""
        session = self.connection
        if session is None:
            logger.warning(
                "_handle_tool_result: session disconnected — dropping %d tool response(s)",
                len(responses),
            )
            return

        try:
            await session.send_tool_response(function_responses=responses)
            self._mark_activity("tool_result_ready")
        except Exception as exc:
            logger.warning("send_tool_response failed — dropping %d response(s): %s", len(responses), exc)

    async def shutdown(self) -> None:
        """Shut down: cancel receive loop → close session → manager shutdown → drain queue."""
        # 1. Cancel the receive-loop task
        if self._receive_task is not None and not self._receive_task.done():
            self._receive_task.cancel()
            try:
                await self._receive_task
            except (asyncio.CancelledError, Exception):
                pass
        self._receive_task = None

        # 2. Close the session
        if self.connection is not None:
            try:
                await self.connection.close()
            except Exception as e:
                logger.debug("session.close() during shutdown: %s", e)
            finally:
                self.connection = None

        # 3. Stop background tool manager
        await self.tool_manager.shutdown()

        # 4. Drain output queue so the audio path doesn't stall
        while not self.output_queue.empty():
            try:
                self.output_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def enter_local_standby(self) -> dict[str, Any]:
        """Close the Gemini session for local wake-word standby without stopping the app.

        Sets _local_standby=True so that _run_handler_startup_loop (console.py)
        suppresses auto-reconnect while the robot is sleeping.  The caller is
        responsible for starting the WakeWordListener *after* this returns.
        """
        self._local_standby = True
        # Cancel the receive task WITHOUT awaiting it.  Awaiting here deadlocks:
        # the receive task's cleanup (_run_live_session finally) calls
        # tool_manager.shutdown(), which waits for the go_to_sleep tool to finish
        # — but go_to_sleep is what triggered this standby and is waiting on us.
        # Cancel-and-move-on breaks that circular wait; the task tears down on
        # its own once this coroutine yields.
        if self._receive_task is not None and not self._receive_task.done():
            self._receive_task.cancel()
            self._receive_task = None
        # Close the session (triggers clean exit of _run_live_session).
        if self.connection is not None:
            try:
                await self.connection.close()
            except Exception as exc:
                logger.debug("enter_local_standby: session.close() raised: %s", exc)
            finally:
                self.connection = None
        self._connected_event.clear()
        logger.info("Gemini handler entered local standby; session closing, wake listener pending.")
        return {"status": "local_standby"}

    def request_local_standby(self) -> dict[str, Any]:
        """Schedule local standby from the synchronous go_to_sleep tool path.

        Fire-and-forget: the go_to_sleep tool must NOT block on standby completion,
        because standby's teardown (tool_manager.shutdown via _run_live_session's
        finally) waits for this very tool to finish — blocking here deadlocks the
        whole event loop.  We schedule enter_local_standby and return immediately;
        it runs on the loop once the tool returns and the tool manager releases it.
        """
        loop = self._asyncio_loop
        if loop is None or not loop.is_running():
            return {"error": "local_standby unavailable: no active event loop"}
        asyncio.run_coroutine_threadsafe(self.enter_local_standby(), loop)
        return {"status": "local_standby"}

    async def exit_local_standby(self) -> dict[str, Any]:
        """Lift local wake-word standby so the console startup loop reconnects.

        Only clears state — the session relaunch is owned by console.py's
        _run_handler_startup_loop, which is polling on this flag.  Resets the
        greeting flag so the reconnected session greets the user once on wakeup.
        """
        if not self._local_standby:
            return {"status": "not_in_standby"}
        self._startup_greeting_sent = False
        self._local_standby = False
        logger.info("Gemini handler exited local standby; console loop will reconnect.")
        return {"status": "awake"}

    async def _restart_session(self) -> None:
        """Force-close the current session and relaunch it in the background.

        Follows the same semantics as HuggingFaceRealtimeHandler._restart_session:
        close → None → clear event → background task → wait ≤5 s for reconnect.
        Requires start_up() to have run (self._client must be set).
        """
        if self._client is None:
            logger.warning("_restart_session: client not initialised yet; skipping restart.")
            return

        # 1. Close existing session
        if self.connection is not None:
            try:
                await self.connection.close()
            except Exception:
                pass
            finally:
                self.connection = None

        # 2. Clear connected event so waiter below can detect re-establishment
        self._connected_event.clear()

        # 3. Relaunch session as a fire-and-forget background task
        asyncio.create_task(self._run_live_session(self._client), name="gemini-session-restart")

        # 4. Wait briefly for the session to come back up
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=5.0)
            logger.info("Gemini Live session restarted and connected.")
        except asyncio.TimeoutError:
            logger.warning("Gemini Live session restart timed out; continuing in background.")

    # ------------------------------------------------------------------
    # ConversationHandler ABC — audio I/O
    # ------------------------------------------------------------------

    async def receive(self, frame: tuple[int, NDArray[np.int16]]) -> None:
        """Receive a microphone audio frame and forward it to the Gemini Live session.

        Mono-izes, normalizes, and resamples to 16 kHz before sending.
        Drops the frame silently when no session is active.
        """
        if not self.connection:
            logger.debug("receive: no active session — dropping frame")
            return

        source_rate, audio_frame = frame
        if audio_frame.size == 0:
            return

        # Mono-ize (channels-last convention, same as HF handler)
        if audio_frame.ndim == 2:
            if audio_frame.shape[1] > audio_frame.shape[0]:
                audio_frame = audio_frame.T
            if audio_frame.shape[1] > 1:
                audio_frame = audio_frame[:, 0]

        audio_frame = audio_to_int16(normalize_audio_frame(audio_frame))

        # Resample to Gemini's expected 16 kHz input rate
        if source_rate != GEMINI_INPUT_SAMPLE_RATE and audio_frame.size > 0:
            audio_frame = resample_pcm(audio_frame.reshape(-1), source_rate, GEMINI_INPUT_SAMPLE_RATE)

        try:
            await self.connection.send_realtime_input(
                audio=types.Blob(
                    data=audio_frame.tobytes(),
                    mime_type=f"audio/pcm;rate={GEMINI_INPUT_SAMPLE_RATE}",
                )
            )
        except Exception as e:
            logger.debug("Dropping audio frame: session not ready (%s)", e)

    async def emit(self) -> HandlerOutput:
        """Emit queued output, resampling 24 kHz model audio to the device rate.

        Resampling happens only here — never in the receive loop — to avoid
        double-resampling.
        """
        handler_output = await super().emit()
        if not isinstance(handler_output, tuple):
            return handler_output

        source_rate, audio = handler_output
        target_rate = self._get_output_sample_rate()
        if source_rate == target_rate or audio.size == 0:
            return handler_output

        flat = np.asarray(audio).reshape(-1)
        resampled = resample_pcm(flat, source_rate, target_rate)
        if audio.ndim == 2:
            resampled = resampled.reshape(1, -1)
        return (target_rate, resampled)

    # ------------------------------------------------------------------
    # ConversationHandler ABC — voice / persona / say
    # (Task 4 stubs — minimal behaviour so ABC is satisfied)
    # ------------------------------------------------------------------

    async def apply_personality(self, profile: str | None) -> str:
        """Apply a personality profile, restarting the session to pick up the new system prompt.

        Gemini Live sessions have no live-update path, so any profile change
        always requires a full session restart.
        """
        previous_profile = config.REACHY_MINI_CUSTOM_PROFILE
        set_custom_profile(profile)
        try:
            core_tools.initialize_tools(force=True)
        except Exception as exc:
            set_custom_profile(previous_profile)
            logger.error("Failed to resolve personality %r: %s", profile, exc)
            return f"Failed to apply personality: {exc}"

        if self.connection is not None:
            try:
                await self._restart_session()
                return "Applied personality and restarted realtime session."
            except Exception as exc:
                logger.warning("Failed to restart session after apply_personality: %s", exc)
                return "Applied personality. Will take effect on next connection."

        logger.info(
            "Applied personality recorded: %s (no live connection; will apply on next session)",
            profile or "default",
        )
        return "Applied personality. Will take effect on next connection."

    async def get_available_voices(self) -> list[str]:
        """Return the Gemini Live prebuilt voice catalog."""
        return list(GEMINI_AVAILABLE_VOICES)

    def get_current_voice(self) -> str:
        """Return the voice name for the current (or next) session."""
        return self._active_voice()

    async def change_voice(self, voice: str) -> str:
        """Change the voice for the active or next session.

        Normalizes the name against the catalog, stores it as the override, and
        restarts the session when one is active (Gemini Live locks the voice at
        connection time).  Returns a human-readable status string.
        """
        resolved = self._resolve_gemini_voice(voice)
        if resolved is None:
            # Unsupported voice — fall back to current default and inform caller
            fallback = self._active_voice()
            logger.warning(
                "Unsupported Gemini voice %r; keeping current voice %r",
                voice,
                fallback,
            )
            resolved = fallback

        self._voice_override = resolved

        if self.connection is not None:
            try:
                await self._restart_session()
                return f"Voice changed to {resolved}; reconnecting session."
            except Exception as exc:
                logger.warning("Failed to restart session for voice change: %s", exc)
                return "Voice change failed. Will take effect on next connection."

        return "Voice changed. Will take effect on next connection."

    async def say(self, text: str) -> None:
        """Inject text as a user turn and have the model voice it.

        Uses send_client_content (spike-validated path). Raises if no session
        is active or if text is empty.
        """
        text = (text or "").strip()
        if not text:
            raise ValueError("say: empty text")
        if not self.connection:
            raise RuntimeError("say: no active session")
        await self.connection.send_client_content(
            turns={"role": "user", "parts": [{"text": text}]},
            turn_complete=True,
        )
        self._mark_activity("say")