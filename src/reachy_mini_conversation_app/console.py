"""Bidirectional local audio stream with optional web settings UI.

If the selected backend is missing its required API key, a settings page is
served via the Reachy Mini Apps settings server so users can configure it.
"""

import os
import time
import asyncio
import logging
from typing import Any, List, Optional
from pathlib import Path
from collections.abc import Callable, AsyncIterator

import numpy as np
from dotenv import find_dotenv

from reachy_mini import ReachyMini
from reachy_mini.io.jsonrpc import JsonRpcError
from reachy_mini.apps.jsonrpc_server import JsonRpcServer
from reachy_mini.media.media_manager import MediaBackend
from reachy_mini_conversation_app.config import (
    HF_BACKEND,
    GEMINI_BACKEND,
    LOCKED_PROFILE,
    HF_REALTIME_WS_URL_ENV,
    CONVERSATION_BACKEND_ENV,
    HF_LOCAL_CONNECTION_MODE,
    HF_DEPLOYED_CONNECTION_MODE,
    HF_REALTIME_CONNECTION_MODE_ENV,
    config,
    get_default_voice,
    get_hf_session_url,
    set_custom_profile,
    get_available_voices,
    get_hf_direct_ws_url,
    build_hf_direct_ws_url,
    has_hf_realtime_target,
    parse_hf_direct_target,
    get_conversation_backend,
    get_hf_connection_selection,
    refresh_runtime_config_from_env,
)
from reachy_mini_conversation_app.prompts import get_session_voice, get_session_instructions
from reachy_mini_conversation_app.streaming import AdditionalOutputs, audio_to_int16, audio_to_float32
from reachy_mini_conversation_app.audio_service import AudioDeviceService
from reachy_mini_conversation_app.audio.audio_io import AudioIO, MicFrame, RobotAudioIO
from reachy_mini_conversation_app.camera_service import CameraService
from reachy_mini_conversation_app.startup_settings import read_startup_settings, write_startup_settings
from reachy_mini_conversation_app.tools.core_tools import initialize_tools
from reachy_mini_conversation_app.tool_space_routes import register_tool_space_methods
from reachy_mini_conversation_app.personality_routes import (
    build_personality_ops,
    register_personality_methods,
)
from reachy_mini_conversation_app.profile_tool_routes import register_profile_tool_methods
from reachy_mini_conversation_app.audio.startup_config import apply_audio_startup_config
from reachy_mini_conversation_app.conversation_handler import ConversationHandler
from reachy_mini_conversation_app.bookmark_insight_routes import (
    build_bookmark_insight_ops,
    register_bookmark_insight_methods,
)


try:
    # FastAPI is provided by the Reachy Mini Apps runtime
    from fastapi import FastAPI, Request, Response
    from pydantic import BaseModel
    from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
    from starlette.staticfiles import StaticFiles
except Exception:  # pragma: no cover - only loaded when settings_app is used
    FastAPI = object  # type: ignore
    Request = object  # type: ignore
    Response = object  # type: ignore
    FileResponse = object  # type: ignore
    HTMLResponse = object  # type: ignore
    StreamingResponse = object  # type: ignore
    StaticFiles = object  # type: ignore
    BaseModel = object  # type: ignore

logger = logging.getLogger(__name__)


def _detach_framework_root_routes(app: "FastAPI") -> None:
    """Strip framework routes that would shadow the settings UI."""
    routes = getattr(app, "router", None)
    routes = getattr(routes, "routes", None) if routes else getattr(app, "routes", None)
    if routes is None:
        return
    survivors = []
    for route in routes:
        path = getattr(route, "path", None)
        is_catch_all = isinstance(path, str) and path.startswith("/{") and path.endswith(":path}")
        if path in ("/", "/static") or is_catch_all:
            logger.debug("detaching framework-provided route %r (%s)", path, type(route).__name__)
            continue
        survivors.append(route)
    routes[:] = survivors


LOCAL_PLAYER_BACKEND = (
    getattr(MediaBackend, "LOCAL", None)
    or getattr(MediaBackend, "GSTREAMER", None)
    or getattr(MediaBackend, "DEFAULT", None)
)

HandlerFactory = Callable[[Optional[str]], ConversationHandler]

LEGACY_STARTUP_ENV_NAMES = (
    "REACHY_MINI_CUSTOM_PROFILE",
    "REACHY_MINI_VOICE_OVERRIDE",
)
BACKEND_RETRY_DELAY_SECONDS = 5.0


class LocalStream:
    """LocalStream using Reachy Mini's recorder/player."""

    def __init__(
        self,
        handler: ConversationHandler,
        robot: ReachyMini,
        *,
        settings_app: Optional[FastAPI] = None,
        instance_path: Optional[str] = None,
        handler_factory: HandlerFactory | None = None,
        startup_voice: Optional[str] = None,
        audio_io: AudioIO | None = None,
    ):
        """Initialize the stream with a realtime handler and pipelines.

        - ``settings_app``: the Reachy Mini Apps FastAPI to attach settings endpoints.
        - ``instance_path``: directory where per-instance ``.env`` should be stored.
        - ``handler_factory``: builds a fresh handler for the currently selected backend.
        - ``audio_io``: the mic/speaker for the whole run; defaults to the robot's own.
        """
        self._robot = robot
        self._audio_io: AudioIO = audio_io or RobotAudioIO(robot)
        self._stop_event = asyncio.Event()
        self._restart_requested = asyncio.Event()
        self._tasks: List[asyncio.Task[None]] = []
        self._handler_factory = handler_factory
        self._voice_override = startup_voice
        self._settings_app: Optional[FastAPI] = settings_app
        self._instance_path: Optional[str] = instance_path
        self._settings_initialized = False
        self._asyncio_loop = None
        self._mic_muted = False  # mic starts live; the UI toggles it via the settings API
        self._backend_connection_state = "not_started"
        self._backend_error: str | None = None
        self._backend_retry_delay = BACKEND_RETRY_DELAY_SECONDS
        # JSON-RPC control surface (mounted at /rpc in _init_settings_ui_if_needed).
        # Notifications (conversation.turn/phase/transcript/activity) are pushed
        # here from activity + transcripts. Survives handler rebuilds (mounted once).
        self._rpc: Optional[JsonRpcServer] = None
        self._last_turn_state: Optional[str] = None
        # Per-role throttle timestamps for conversation.level (orb audio meter).
        self._last_level_emit: dict[str, float] = {}
        self._audio_service = AudioDeviceService.get_instance()
        # Local acoustic wake-word listener.  None when disabled or engine fails to load.
        # The listener's asyncio loop is wired in run() after the event loop starts.
        self._wake_listener: Any = self._try_create_wake_listener()
        # App-side activity observers (Bookmark Insight heartbeat etc.). Kept here, not on the
        # handler, so they survive handler rebuilds.
        self._extra_activity_observers: list[Callable[[str], None]] = []
        # Same for transcript observers (Bookmark Insight conversation log): the handler has a
        # single slot, so LocalStream fans (role, text, final) out from it.
        self._extra_transcript_observers: list[Callable[[str, str, bool], None]] = []
        self._install_handler(handler)
        # Remote body triple tap -> translation mode toggle. The callbacks read
        # self.handler at call time, so handler rebuilds keep working.
        set_toggle = getattr(self._audio_io, "set_translation_toggle_handler", None)
        if callable(set_toggle):
            set_toggle(self._on_body_translation_toggle)
        set_provider = getattr(self._audio_io, "set_translation_mode_provider", None)
        if callable(set_provider):
            set_provider(self._translation_mode_enabled)

    def _install_handler(self, handler: ConversationHandler) -> None:
        """Set the active handler and wire LocalStream-owned helpers into it."""
        self.handler = handler
        self.handler._clear_queue = self.clear_audio_queue
        self._attach_observers_to_handler()

    def _attach_observers_to_handler(self) -> None:
        """Wire the handler's activity + transcript observers to JSON-RPC pushes."""
        setter = getattr(self.handler, "set_activity_observer", None)
        if callable(setter):
            setter(self._dispatch_activity)
        transcript_setter = getattr(self.handler, "set_transcript_observer", None)
        if callable(transcript_setter):
            transcript_setter(self._dispatch_transcript)

    def add_transcript_observer(self, observer: Callable[[str, str, bool], None]) -> None:
        """Register an app-side transcript observer, called (role, text, final) after the RPC push."""
        self._extra_transcript_observers.append(observer)

    def _dispatch_transcript(self, role: str, text: str, final: bool) -> None:
        """Fan one transcript chunk out to JSON-RPC clients and app-side observers."""
        if self._rpc is not None:
            self._rpc.broadcast_threadsafe(
                "conversation.transcript",
                {"role": role, "text": text, "final": final},
            )
        for observer in list(self._extra_transcript_observers):
            try:
                observer(role, text, final)
            except Exception:
                logger.debug("transcript observer raised (ignored)", exc_info=True)

    # ------------------------------------------------------------------
    # Remote body translation toggle (triple tap)
    # ------------------------------------------------------------------

    def _translation_mode_enabled(self) -> bool:
        checker = getattr(self.handler, "translation_mode_enabled", None)
        return bool(checker()) if callable(checker) else False

    def _on_body_translation_toggle(self) -> None:
        """Body asked (triple tap) to flip translation mode; runs on the web loop."""
        loop = self._asyncio_loop
        if loop is None or not loop.is_running():
            logger.warning("Translation toggle from body ignored: conversation loop is not running yet.")
            return
        future = asyncio.run_coroutine_threadsafe(self._toggle_translation_mode_from_body(), loop)

        def _log_failure(done: Any) -> None:
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                logger.error(
                    "Translation toggle from body failed.",
                    exc_info=(type(error), error, error.__traceback__),
                )

        future.add_done_callback(_log_failure)

    async def _toggle_translation_mode_from_body(self) -> None:
        handler = self.handler
        flip = getattr(handler, "flip_translation_mode", None)
        if callable(flip):
            await flip(trigger="triple_tap")
            return
        toggle = getattr(handler, "toggle_translation_mode", None)
        checker = getattr(handler, "translation_mode_enabled", None)
        if not callable(toggle) or not callable(checker):
            logger.warning("Translation toggle from body ignored: backend has no translation mode.")
            return
        await toggle(not checker(), trigger="triple_tap")

    # ------------------------------------------------------------------
    # Wake-word listener helpers
    # ------------------------------------------------------------------

    def _try_create_wake_listener(self) -> Any:
        """Create and return a WakeWordListener if wake-word is enabled, else None."""
        if not config.REACHY_MINI_WAKE_WORD_ENABLED:
            return None
        try:
            from reachy_mini_conversation_app.audio.wake_word import WakeWordListener  # noqa: PLC0415
            from reachy_mini_conversation_app.audio.wake_engines import create_wake_engine  # noqa: PLC0415
        except ImportError:
            logger.warning("Wake-word modules not importable; local wake disabled.")
            return None

        # Lazy engine: defer the onnxruntime model load to the first sleep.  Loading
        # it eagerly here raced GStreamer/MuJoCo native init at startup and caused
        # intermittent segfaults near the first audio playback.
        engine_name = config.REACHY_MINI_WAKE_ENGINE

        def _build_engine() -> Any:
            engine = create_wake_engine(engine_name)
            if engine is None:
                logger.warning("Wake engine %r failed to load; wake-word detection disabled.", engine_name)
            return engine

        # loop is None here; wired to the asyncio event loop in run() before recording starts.
        listener = WakeWordListener(on_wake=self._on_wake_detected, engine_factory=_build_engine)
        logger.info("WakeWordListener created (engine=%r, lazy load).", engine_name)
        return listener

    def _on_wake_detected(self, phrase: str) -> None:
        """Handle a detected wake phrase.

        Dispatched via asyncio event loop (call_soon_threadsafe when listener has
        a loop, or directly from the worker thread otherwise).  Stops the listener,
        runs the wake-up motion, then exits local standby on the handler.
        """
        # D-19: wake words are ignored while translation mode is on; only
        # "번역 모드 꺼줘" and triple tap turn it off.
        checker = getattr(self.handler, "translation_mode_enabled", None)
        if callable(checker) and checker():
            logger.info("Wake phrase %r ignored: translation mode is on.", phrase)
            return
        logger.info("Wake phrase %r detected — starting wake-up sequence.", phrase)
        if self._wake_listener is not None:
            self._wake_listener.stop()

        async def _do_wakeup() -> None:
            try:
                # Restart the movement manager first — go_to_sleep stopped it, so
                # without this the wake-up motion is driven into a dead manager
                # and the robot stays frozen in the sleep pose while still talking.
                deps = getattr(self.handler, "deps", None)
                mm = getattr(deps, "movement_manager", None) if deps is not None else None
                if mm is not None:
                    mm.start()
                await asyncio.to_thread(self._robot.enable_motors)
                await asyncio.to_thread(self._robot.wake_up)
                # Re-enable the audio-reactive head wobbler disabled at sleep.
                try:
                    await asyncio.to_thread(self._robot.enable_wobbling)
                except Exception as exc:
                    logger.debug("Error re-enabling wobbling on wake: %s", exc)
            except Exception as exc:
                logger.warning("Wake-up motion failed (continuing): %s", exc)
            active_handler = getattr(self, "handler", None)
            if active_handler is not None and hasattr(active_handler, "exit_local_standby"):
                result = await active_handler.exit_local_standby()
                logger.info("exit_local_standby result: %s", result)
            else:
                logger.warning("_on_wake_detected: handler has no exit_local_standby; standby persists.")

        loop = self._asyncio_loop
        if loop is not None and loop.is_running():
            asyncio.create_task(_do_wakeup(), name="wake-up-sequence")
        else:
            logger.warning("_on_wake_detected called but no running event loop; skipping wakeup.")

    # Audio level meter for the client orb. RMS is scaled into a visible 0..1
    # range and capped to ~15 Hz so it stays light on the DataChannel.
    _LEVEL_INTERVAL_S = 1.0 / 15.0
    _LEVEL_GAIN = 6.0

    def _emit_level(self, role: str, frame: Any, is_gated: bool = False) -> None:
        """Emit a throttled conversation.level (RMS) for ``role`` (user/assistant)."""
        if self._rpc is None:
            return
        now = time.monotonic()
        if now - self._last_level_emit.get(role, 0.0) < self._LEVEL_INTERVAL_S:
            return
        self._last_level_emit[role] = now
        try:
            samples = audio_to_float32(frame)
            rms = float(np.sqrt(np.mean(np.square(samples)))) if samples.size else 0.0
        except Exception:
            return
        level = max(0.0, min(1.0, rms * self._LEVEL_GAIN))
        payload: dict[str, object] = {"role": role, "rms": round(level, 3)}
        if role == "user":
            payload["gated"] = is_gated
        self._rpc.broadcast_threadsafe("conversation.level", payload)

    # Map backend activity reasons to the orb's turn states (mirrors the old
    # browser orb's mapActivityToState so the orb reliably reaches listening/
    # thinking/speaking across the reasons the HF handler actually emits).
    # Transcript text is delivered separately via the transcript observer.
    _REASON_TO_TURN = {
        "user_speech_started": "listening",
        "user_transcription_delta": "listening",
        "user_speech_stopped": "thinking",
        "user_transcription_completed": "thinking",
        "response_created": "thinking",
        "tool_call_received": "thinking",
        "tool_result_ready": "thinking",
        "assistant_audio_delta": "speaking",
        "assistant_transcript_done": "ready",
    }

    def add_activity_observer(self, observer: Callable[[str], None]) -> None:
        """Register an app-side activity observer, called with the reason after the RPC fan-out."""
        self._extra_activity_observers.append(observer)

    def _dispatch_activity(self, reason: str) -> None:
        """Fan one activity reason out to JSON-RPC clients and app-side observers."""
        if self._rpc is not None:
            # Raw reason (the browser orb maps it exactly like the old SSE feed)...
            self._rpc.broadcast_threadsafe("conversation.activity", {"reason": reason})
            # ...plus a semantic turn state for clients without that mapping (mobile).
            state = self._REASON_TO_TURN.get(reason)
            if state and state != self._last_turn_state:
                self._last_turn_state = state
                self._rpc.broadcast_threadsafe("conversation.turn", {"state": state})
        for observer in list(self._extra_activity_observers):
            try:
                observer(reason)
            except Exception:
                logger.debug("activity observer raised (ignored)", exc_info=True)

    def _emit_phase(self, phase: str, reason: Optional[str] = None) -> None:
        """Push a conversation.phase notification to JSON-RPC clients."""
        if self._rpc is not None:
            self._rpc.broadcast_threadsafe("conversation.phase", {"phase": phase, "reason": reason})

    def seconds_since_activity(self) -> float:
        """Seconds since the live handler last saw conversation activity."""
        return time.monotonic() - self.handler.last_activity_time

    def _read_env_lines(self, env_path: Path) -> list[str]:
        """Load env file contents or a template as a list of lines."""
        inst = env_path.parent
        try:
            if env_path.exists():
                try:
                    return env_path.read_text(encoding="utf-8").splitlines()
                except Exception:
                    return []
            template_text = None
            ex = inst / ".env.example"
            if ex.exists():
                try:
                    template_text = ex.read_text(encoding="utf-8")
                except Exception:
                    template_text = None
            if template_text is None:
                try:
                    cwd_example = Path.cwd() / ".env.example"
                    if cwd_example.exists():
                        template_text = cwd_example.read_text(encoding="utf-8")
                except Exception:
                    template_text = None
            if template_text is None:
                packaged = Path(__file__).parent / ".env.example"
                if packaged.exists():
                    try:
                        template_text = packaged.read_text(encoding="utf-8")
                    except Exception:
                        template_text = None
            return template_text.splitlines() if template_text else []
        except Exception:
            return []

    def _backend_connected(self) -> bool:
        """Return whether the active handler currently has a realtime connection."""
        try:
            handler_state = vars(self.handler)
        except TypeError:
            handler_state = {}
        return handler_state.get("connection") is not None

    def _can_rebuild_handler(self) -> bool:
        """Return whether LocalStream can construct handlers for backend changes."""
        return self._handler_factory is not None

    def _build_handler_for_current_backend(self) -> ConversationHandler:
        """Create and install a fresh handler for the current runtime backend config."""
        if self._handler_factory is None:
            return self.handler
        handler = self._handler_factory(self._voice_override)
        self._install_handler(handler)
        return handler

    async def _shutdown_active_handler(self) -> None:
        """Best-effort shutdown for the currently active handler."""
        try:
            await self.handler.shutdown()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("Active handler shutdown ignored during restart: %s", e)

    def _mark_restart_requested(self, reason: str) -> None:
        """Request a backend restart from a synchronous route handler."""
        logger.info("Backend restart requested: %s", reason)
        self._set_backend_connection_state("connecting")
        loop = self._asyncio_loop
        if loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(self.request_backend_restart(reason), loop)
            return
        self._restart_requested.set()

    async def request_backend_restart(self, reason: str) -> None:
        """Ask the startup loop to rebuild the backend and stop the current handler."""
        self._set_backend_connection_state("connecting")
        self._restart_requested.set()
        await self._shutdown_active_handler()

    async def _sleep_or_restart_requested(self, delay: float) -> None:
        """Sleep for a retry interval, waking early if a restart is requested."""
        if self._restart_requested.is_set():
            return
        try:
            await asyncio.wait_for(self._restart_requested.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass

    @staticmethod
    def _format_backend_error(error: BaseException | str) -> str:
        """Return a compact user-facing backend error string."""
        if isinstance(error, str):
            return error
        message = str(error).strip()
        if message:
            return f"{type(error).__name__}: {message}"
        return type(error).__name__

    def _set_backend_connection_state(self, state: str, error: BaseException | str | None = None) -> None:
        """Update backend connection status exposed through the settings UI."""
        self._backend_connection_state = state
        if error is not None:
            self._backend_error = self._format_backend_error(error)
        elif state != "disconnected":
            self._backend_error = None

    def _backend_ready(self) -> bool:
        """Whether the backend session is open for conversation (not closed for wake-word standby)."""
        return self.handler._is_connected() and not getattr(self.handler, "_local_standby", False)

    def _backend_connection_status(self) -> dict[str, object]:
        """Return the backend connection state exposed in the settings API."""
        connected = self._backend_connected()
        state = "connected" if connected else self._backend_connection_state
        return {
            "backend_connected": connected,
            "backend_connection_state": state,
            "backend_error": None if connected else self._backend_error,
        }

    def _env_file_path(self) -> Path | None:
        """Return the `.env` the settings UI persists to: the instance's, else the one loaded from the cwd."""
        if self._instance_path:
            return Path(self._instance_path) / ".env"
        if os.environ.get("REACHY_MINI_SKIP_DOTENV"):
            return None
        return Path(find_dotenv(usecwd=True) or Path.cwd() / ".env")

    def _persist_env_values(self, updates: dict[str, str]) -> None:
        """Persist non-empty environment values in memory and in the `.env` from `_env_file_path`."""
        normalized_updates = {name: (value or "").strip() for name, value in updates.items()}
        normalized_updates = {name: value for name, value in normalized_updates.items() if value}
        if not normalized_updates:
            return

        for env_name, value in normalized_updates.items():
            try:
                os.environ[env_name] = value
            except Exception:
                pass
        refresh_runtime_config_from_env()

        env_path = self._env_file_path()
        if env_path is None:
            return
        try:
            lines = self._read_env_lines(env_path)
            for env_name, value in normalized_updates.items():
                replaced = False
                for i, ln in enumerate(lines):
                    if ln.strip().startswith(f"{env_name}="):
                        lines[i] = f"{env_name}={value}"
                        replaced = True
                        break
                if not replaced:
                    lines.append(f"{env_name}={value}")
            final_text = "\n".join(lines) + "\n"
            env_path.write_text(final_text, encoding="utf-8")
            logger.info("Persisted %s to %s", ", ".join(sorted(normalized_updates)), env_path)

            try:
                from dotenv import load_dotenv

                load_dotenv(dotenv_path=str(env_path))
            except Exception:
                pass
            refresh_runtime_config_from_env()
        except Exception as e:
            logger.warning("Failed to persist %s: %s", ", ".join(sorted(normalized_updates)), e)

    def _remove_persisted_env_values(self, env_names: tuple[str, ...]) -> None:
        """Remove keys from the `.env` from `_env_file_path` without mutating the current runtime."""
        normalized_names = tuple(sorted({name.strip() for name in env_names if name and name.strip()}))
        if not normalized_names:
            return

        env_path = self._env_file_path()
        if env_path is None or not env_path.exists():
            return

        try:
            lines = env_path.read_text(encoding="utf-8").splitlines()
            filtered_lines = [
                line
                for line in lines
                if not any(line.strip().startswith(f"{env_name}=") for env_name in normalized_names)
            ]
            if filtered_lines == lines:
                return

            final_text = "\n".join(filtered_lines)
            if final_text:
                final_text += "\n"
            env_path.write_text(final_text, encoding="utf-8")
            logger.info("Removed %s from %s", ", ".join(normalized_names), env_path)
        except Exception as e:
            logger.warning("Failed to remove %s: %s", ", ".join(normalized_names), e)

    def _persist_hf_direct_connection(self, host: str, port: int) -> None:
        """Persist a direct Hugging Face websocket target."""
        self._persist_env_values(
            {
                HF_REALTIME_CONNECTION_MODE_ENV: HF_LOCAL_CONNECTION_MODE,
                HF_REALTIME_WS_URL_ENV: build_hf_direct_ws_url(host, port),
            }
        )

    def _persist_hf_allocator_connection(self) -> None:
        """Persist the deployed Hugging Face allocator mode."""
        self._persist_env_values({HF_REALTIME_CONNECTION_MODE_ENV: HF_DEPLOYED_CONNECTION_MODE})
        self._remove_persisted_env_values(("HF_REALTIME_SESSION_URL",))

    def _persist_personality(self, profile: Optional[str], voice_override: Optional[str] = None) -> None:
        """Persist startup profile and voice in instance-local UI settings."""
        if LOCKED_PROFILE is not None:
            return
        selection = (profile or "").strip() or None
        normalized_voice_override = (voice_override or "").strip() or None
        set_custom_profile(selection)

        if not self._instance_path:
            return
        try:
            write_startup_settings(
                self._instance_path,
                profile=selection,
                voice=normalized_voice_override,
            )
            self._remove_persisted_env_values(LEGACY_STARTUP_ENV_NAMES)
            logger.info("Persisted startup personality settings to %s", Path(self._instance_path))
        except Exception as e:
            logger.warning("Failed to persist startup personality settings: %s", e)

    def _read_persisted_personality(self) -> Optional[str]:
        """Read the saved startup personality from instance-local UI settings."""
        return read_startup_settings(self._instance_path).profile

    async def apply_personality(self, profile: Optional[str]) -> str:
        """Apply a personality by updating config and restarting the active backend."""
        previous_profile = config.REACHY_MINI_CUSTOM_PROFILE
        set_custom_profile(profile)
        try:
            get_session_instructions()
            get_session_voice(default=get_default_voice())
            initialize_tools(force=True)
        except Exception:
            set_custom_profile(previous_profile)
            raise

        await self.request_backend_restart("personality_changed")
        return "Applied personality and restarting backend."

    async def get_available_voices(self) -> list[str]:
        """Return the voices available for the active backend handler."""
        try:
            return await self.handler.get_available_voices()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Failed to read voices from the active handler: %s", exc)
            return get_available_voices()

    def get_current_voice(self) -> str:
        """Return the voice currently selected by the active backend handler."""
        try:
            return self.handler.get_current_voice()
        except Exception as exc:
            logger.warning("Failed to read the current voice from the active handler: %s", exc)

        if self._voice_override:
            return self._voice_override
        try:
            return get_session_voice(default=get_default_voice())
        except Exception as exc:
            logger.warning("Failed to resolve the current profile voice: %s", exc)
            return get_default_voice()

    async def change_voice(self, voice: str) -> str:
        """Change the voice through the active handler without rebuilding the backend."""
        try:
            status = await self.handler.change_voice(voice)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Error changing voice to %r: %s", voice, e)
            return f"Failed to change voice: {e}"

        try:
            current_voice = self.handler.get_current_voice()
            if isinstance(current_voice, str) and current_voice.strip():
                self._voice_override = current_voice
        except Exception as e:
            logger.debug("Could not sync LocalStream voice override after voice change: %s", e)
        if self._voice_override:
            self._persist_voice_override(self._voice_override)
        return status

    def _persist_voice_override(self, voice: str) -> None:
        """Persist the chosen voice as the startup voice, keeping the startup profile."""
        if not self._instance_path:
            return
        try:
            existing = read_startup_settings(self._instance_path)
            write_startup_settings(self._instance_path, profile=existing.profile, voice=voice)
        except Exception as e:
            logger.warning("Failed to persist startup voice: %s", e)

    def _init_settings_ui_if_needed(self) -> None:
        """Attach minimal settings UI to the settings app.

        Always mounts the UI when a settings_app is provided so that users
        see a confirmation message even if the API key is already configured.
        """
        if self._settings_initialized:
            return
        if self._settings_app is None:
            return
        settings_app = self._settings_app

        static_dir = Path(__file__).parent / "static"
        index_file = static_dir / "index.html"
        logger.info("Serving settings UI from %s", static_dir)

        # Framework pre-registers GET / and /static; strip them so our routes aren't shadowed.
        _detach_framework_root_routes(settings_app)

        if hasattr(settings_app, "mount"):
            try:
                settings_app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
            except Exception:
                logger.exception("Failed to mount settings UI static assets")
                raise

        def _status_payload() -> dict[str, object]:
            hf_session_url = get_hf_session_url()
            hf_ws_url = get_hf_direct_ws_url()
            hf_direct_host, hf_direct_port = parse_hf_direct_target(hf_ws_url)
            hf_connection_selection = get_hf_connection_selection()
            is_openai = config.CONVERSATION_BACKEND == "openai"
            is_gemini = config.CONVERSATION_BACKEND == GEMINI_BACKEND
            has_openai_key = bool((config.OPENAI_API_KEY or "").strip())
            has_gemini_key = bool((getattr(config, "GEMINI_API_KEY", None) or "").strip())
            has_hf_connection = hf_connection_selection.has_target
            backend_connection = self._backend_connection_status()
            if is_openai:
                can_proceed = has_openai_key
                has_key = has_openai_key
            elif is_gemini:
                can_proceed = has_gemini_key
                has_key = has_gemini_key
            else:
                can_proceed = has_hf_connection
                has_key = has_hf_connection
            return {
                "backend": config.CONVERSATION_BACKEND,
                "has_key": has_key,
                "has_hf_session_url": bool(hf_session_url),
                "has_hf_ws_url": bool(hf_ws_url),
                "has_hf_connection": has_hf_connection,
                "hf_connection_mode": hf_connection_selection.mode,
                "hf_direct_host": hf_direct_host,
                "hf_direct_port": hf_direct_port,
                "can_proceed": can_proceed,
                "can_proceed_with_hf": has_hf_connection,
                "requires_restart": not self._can_rebuild_handler(),
                **backend_connection,
            }

        # GET / -> index.html
        @settings_app.get("/")
        def _root() -> FileResponse:
            return FileResponse(str(index_file))

        # GET /favicon.ico -> optional, avoid noisy 404s on some browsers
        @settings_app.get("/favicon.ico")
        def _favicon() -> Response:
            return Response(status_code=204)

        camera_service = CameraService.get_instance()
        camera_service.set_deps_provider(lambda: self.handler.deps if self.handler else None)
        audio_service = self._audio_service

        @settings_app.get("/api/audio/devices")
        def _audio_devices() -> dict[str, object]:
            """List available microphone devices and the currently active device ID."""
            return {
                "devices": audio_service.list_devices(),
                "active": audio_service.get_active_device_id(),
            }

        @settings_app.post("/api/audio/select")
        def _audio_select(device: str = "auto") -> dict[str, object]:
            """Select active microphone device source."""
            ok = audio_service.select_device(device)
            return {"ok": ok, "active": audio_service.get_active_device_id()}

        @settings_app.get("/api/audio/noise_gate")
        def _get_noise_gate() -> dict[str, object]:
            """Return the current noise gate threshold."""
            return {"threshold": audio_service.get_noise_gate_threshold()}

        @settings_app.post("/api/audio/noise_gate")
        def _set_noise_gate(threshold: float = 0.0) -> dict[str, object]:
            """Set active noise gate threshold (0.0 to 1.0)."""
            val = audio_service.set_noise_gate_threshold(threshold)
            return {"ok": True, "threshold": val}

        @settings_app.get("/api/camera/devices")
        def _camera_devices() -> dict[str, object]:
            """List available camera devices and the currently active device ID."""
            return {
                "devices": camera_service.list_devices(),
                "active": camera_service.get_active_device_id(),
            }

        @settings_app.post("/api/camera/select")
        def _camera_select(device: str = "auto") -> dict[str, object]:
            """Select active camera device source."""
            ok = camera_service.select_device(device)
            return {"ok": ok, "active": camera_service.get_active_device_id()}

        @settings_app.get("/api/camera/frame")
        def _camera_frame() -> Response:
            """Return the latest camera frame as a single JPEG image."""
            frame_bytes = camera_service.get_frame_jpeg()
            if frame_bytes:
                return Response(content=frame_bytes, media_type="image/jpeg")
            return Response(status_code=204)

        @settings_app.get("/api/camera/stream")
        async def _camera_stream() -> Any:
            """Stream live camera frames via multipart/x-mixed-replace MJPEG."""

            async def _stream_frames() -> AsyncIterator[bytes]:
                while True:
                    try:
                        frame_bytes = camera_service.get_frame_jpeg()
                        if frame_bytes:
                            yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame_bytes + b"\r\n")
                        await asyncio.sleep(0.06)  # ~15 FPS
                    except asyncio.CancelledError:
                        break
                    except Exception:
                        await asyncio.sleep(0.2)

            return StreamingResponse(_stream_frames(), media_type="multipart/x-mixed-replace; boundary=frame")

        from reachy_mini_conversation_app.vision_config import VisionConfig

        vision_config = VisionConfig.get_instance()

        @settings_app.get("/api/vision/settings")
        def _get_vision_settings() -> dict[str, Any]:
            """Return current vision & face recognition settings."""
            from dataclasses import asdict

            return {
                **asdict(vision_config),
                "active_camera": camera_service.get_active_device_id(),
                "available_cameras": camera_service.list_devices(),
            }

        @settings_app.post("/api/vision/settings")
        def _save_vision_settings(payload: dict[str, Any]) -> dict[str, Any]:
            """Update vision & face recognition settings."""
            vision_config.update(payload)
            if "active_camera" in payload:
                camera_service.select_device(str(payload["active_camera"]))
            return {"ok": True, "settings": _get_vision_settings()}

        @settings_app.post("/api/vision/test-face")
        def _test_face_detection() -> dict[str, Any]:
            """Test real-time 3D face recognition on the active camera frame."""
            frame = camera_service.get_frame_bgr()
            if frame is None:
                return {
                    "detected": False,
                    "message": "카메라 영상을 가져올 수 없습니다. 카메라가 연결되어 있는지 확인해 주세요.",
                }
            try:
                from reachy_mini_conversation_app.vision.face_detector_3d import Face3DDetector

                detector = Face3DDetector()
                faces = detector.detect(frame)
                if not faces:
                    return {"detected": False, "message": "카메라 시야에서 얼굴이 감지되지 않았습니다."}
                face = faces[0]
                person_name = vision_config.registered_person_name or "사용자"
                person_tag = f" ({person_name}님으로 식별됨)" if person_name else ""
                return {
                    "detected": True,
                    "distance": round(face.distance, 2),
                    "person_name": person_name,
                    "coordinates_3d": {
                        "x": round(face.x, 3),
                        "y": round(face.y, 3),
                        "z": round(face.z, 3),
                    },
                    "message": f"얼굴 인식 성공{person_tag}! (거리: {face.x:.2f}m, 좌우: {face.y:+.2f}m, 높이: {face.z:+.2f}m)",
                }
            except Exception as e:
                logger.error("Face test failed: %s", e)
                return {"detected": False, "error": str(e), "message": f"얼굴 인식 테스트 오류: {e}"}

        from reachy_mini_conversation_app.calendar_service import GoogleCalendarService

        calendar_service = GoogleCalendarService.get_instance()

        @settings_app.get("/api/calendar/status")
        def _get_calendar_status() -> dict[str, Any]:
            """Return Google Calendar OAuth connection status."""
            return {
                "authenticated": calendar_service.is_authenticated(),
                "has_credentials": calendar_service.has_credentials(),
            }

        @settings_app.post("/api/calendar/set-token")
        def _set_calendar_token(payload: dict[str, Any]) -> dict[str, Any]:
            """Save Google OAuth access token directly from frontend popup."""
            token = str(payload.get("token") or "").strip()
            if not token:
                return {"ok": False, "error": "토큰 값이 비어있습니다."}
            expires_in = int(payload.get("expires_in") or 3600)
            calendar_service.set_access_token(token, expires_in=expires_in)
            return {"ok": True, "status": _get_calendar_status()}

        @settings_app.post("/api/calendar/logout")
        def _logout_calendar() -> dict[str, Any]:
            """Log out and clear saved Google Calendar tokens."""
            calendar_service.logout()
            return {"ok": True, "status": _get_calendar_status()}

        @settings_app.get("/api/calendar/auth-url")
        def _get_calendar_auth_url(request: Request) -> dict[str, Any]:
            """Generate OAuth 2.0 authorization URL to open in browser."""
            redirect_uri = f"{request.base_url}api/calendar/oauth2callback"
            url, err = calendar_service.get_auth_url(redirect_uri=redirect_uri)
            return {"auth_url": url, "error": err}

        @settings_app.get("/api/calendar/oauth2callback")
        def _calendar_oauth_callback(
            code: Optional[str] = None,
            state: Optional[str] = None,
            error: Optional[str] = None,
        ) -> HTMLResponse:
            """Handle OAuth redirect callback from Google."""
            if error or not code or not state:
                return HTMLResponse(
                    f"<html><body style='background:#09090b;color:#f87171;font-family:sans-serif;text-align:center;padding-top:50px;'>"
                    f"<h2>❌ Google 인증 실패</h2><p>{error or '인증 코드가 전달되지 않았습니다.'}</p>"
                    f"<button onclick='window.close()' style='padding:8px 16px;cursor:pointer;'>창 닫기</button></body></html>"
                )
            success = calendar_service.exchange_code(code, state)
            if success:
                return HTMLResponse(
                    """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Google Calendar 연동 완료</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #09090b; color: #f4f4f5; display: grid; place-items: center; height: 100vh; margin: 0; }
    .card { text-align: center; padding: 36px 40px; background: #18181b; border-radius: 16px; border: 1px solid rgba(255,255,255,0.12); box-shadow: 0 12px 32px rgba(0,0,0,0.5); max-width: 420px; }
    h2 { color: #4ade80; margin: 0 0 12px 0; font-size: 1.4rem; }
    p { color: #a1a1aa; font-size: 0.95rem; line-height: 1.5; margin-bottom: 24px; }
    button { background: #6366f1; color: #ffffff; border: none; padding: 10px 24px; border-radius: 8px; font-weight: 600; cursor: pointer; font-size: 0.95rem; }
    button:hover { background: #4f46e5; }
  </style>
</head>
<body>
  <div class="card">
    <h2>✅ Google Calendar 연동 완료!</h2>
    <p>Reachy Mini와 Google 계정이 성공적으로 연결되었습니다.<br>이 창을 닫고 설정 화면으로 돌아가세요.</p>
    <button onclick="window.close()">창 닫기</button>
  </div>
  <script>
    if (window.opener) {
      window.opener.postMessage({ type: "GOOGLE_OAUTH_SUCCESS" }, "*");
    }
    setTimeout(() => window.close(), 2500);
  </script>
</body>
</html>"""
                )
            return HTMLResponse(
                "<html><body style='background:#09090b;color:#f87171;font-family:sans-serif;text-align:center;padding-top:50px;'>"
                "<h2>❌ 토큰 발급 실패</h2><p>OAuth 토큰을 교환하지 못했습니다. 서버의 Google OAuth 설정을 확인해 주세요.</p>"
                "<button onclick='window.close()' style='padding:8px 16px;cursor:pointer;'>창 닫기</button></body></html>"
            )

        @settings_app.get("/api/calendar/events")
        def _get_calendar_events() -> dict[str, Any]:
            """Return today's calendar events."""
            return calendar_service.get_events(target_date="today")

        # ── JSON-RPC control surface (/rpc) ──────────────────────────────
        # The single wire format both the local browser UI and remote WebRTC
        # clients use (the daemon relays it over the DataChannel). Notifications
        # (conversation.turn/phase/transcript/activity) are pushed from activity.
        rpc = JsonRpcServer()

        # SDK isn't marked py.typed, so mypy sees rpc.method as untyped; safe here.
        @rpc.method("conversation.status")  # type: ignore[untyped-decorator]
        def _rpc_status(_params: dict[str, object]) -> dict[str, object]:
            return _status_payload()

        @rpc.method("conversation.say")  # type: ignore[untyped-decorator]
        async def _rpc_say(params: dict[str, object]) -> dict[str, object]:
            text = str(params.get("text", "")).strip()
            if not text:
                raise JsonRpcError("say requires 'text'", reason="invalid_params", code=-32602)
            if not self.handler._is_connected():
                raise JsonRpcError("no active session", reason="not_running")
            self.clear_audio_queue()  # barge in if mid-utterance
            await self.handler.say(text)
            return {"ok": True}

        @rpc.method("conversation.interrupt")  # type: ignore[untyped-decorator]
        def _rpc_interrupt(_params: dict[str, object]) -> dict[str, object]:
            if not self.handler._is_connected():
                raise JsonRpcError("no active session", reason="not_running")
            self.clear_audio_queue()
            self._last_turn_state = "listening"
            rpc.broadcast_threadsafe("conversation.turn", {"state": "listening", "reason": "interrupted"})
            return {"ok": True}

        @rpc.method("conversation.mic")  # type: ignore[untyped-decorator]
        def _rpc_mic(params: dict[str, object]) -> dict[str, object]:
            if "muted" in params:
                self._mic_muted = bool(params["muted"])
                logger.info("Microphone %s via /rpc", "muted" if self._mic_muted else "unmuted")
            return {"muted": self._mic_muted}

        @rpc.method("backend.config")  # type: ignore[untyped-decorator]
        def _rpc_backend_config(params: dict[str, object]) -> dict[str, object]:
            config.CONVERSATION_BACKEND = "huggingface"
            self._persist_env_values({CONVERSATION_BACKEND_ENV: "hf"})
            hf_selection = get_hf_connection_selection()
            hf_mode = str(params.get("hf_mode") or hf_selection.mode).strip().lower()
            if hf_mode == HF_LOCAL_CONNECTION_MODE:
                existing_host, existing_port = parse_hf_direct_target(hf_selection.direct_ws_url)
                host = str(params.get("hf_host") or "").strip() or existing_host or ""
                if not host:
                    raise JsonRpcError("Hugging Face host required", reason="empty_hf_host", code=-32602)
                if "://" in host or "/" in host or "?" in host or "#" in host:
                    raise JsonRpcError("invalid Hugging Face host", reason="invalid_hf_host", code=-32602)
                raw_port = params.get("hf_port")
                port = int(raw_port) if isinstance(raw_port, (int, float, str)) else (existing_port or 8765)
                if port < 1 or port > 65535:
                    raise JsonRpcError("invalid Hugging Face port", reason="invalid_hf_port", code=-32602)
                self._persist_hf_direct_connection(host, port)
            elif hf_mode == HF_DEPLOYED_CONNECTION_MODE:
                if not bool(get_hf_session_url()):
                    raise JsonRpcError(
                        "missing Hugging Face session url", reason="missing_hf_session_url", code=-32602
                    )
                self._persist_hf_allocator_connection()
            else:
                raise JsonRpcError("invalid Hugging Face mode", reason="invalid_hf_mode", code=-32602)

            if self._can_rebuild_handler():
                self._mark_restart_requested("backend_config_changed")
                message = "Connection saved. Reconnecting backend."
            else:
                message = "Connection saved. Restart Reachy Mini Conversation from the desktop app to apply it."
            return {"ok": True, "message": message, **_status_payload()}

        rpc.mount(settings_app)
        self._rpc = rpc
        self._audio_io.mount(settings_app, self._backend_ready)

        try:
            personality_ops = build_personality_ops(
                self.handler,
                lambda: self._asyncio_loop,
                persist_personality=self._persist_personality,
                get_persisted_personality=self._read_persisted_personality,
                apply_personality=self.apply_personality,
                get_voices=self.get_available_voices,
                get_current_voice=self.get_current_voice,
                change_voice=self.change_voice,
            )
            # personalities.* / voices.* over JSON-RPC — the local UI and remote
            # clients drive personalities the same way, one control surface.
            register_personality_methods(rpc, personality_ops)
        except Exception:
            logger.exception("Failed to register personality methods; the personality UI will be unavailable")

        try:
            register_tool_space_methods(
                rpc,
                lambda: self._asyncio_loop,
                self.request_backend_restart,
                instance_path=self._instance_path,
            )
        except Exception:
            logger.exception("Failed to register Tool Space methods; remote tool settings will be unavailable")

        try:
            register_profile_tool_methods(
                rpc,
                lambda: self._asyncio_loop,
                self.request_backend_restart,
                instance_path=self._instance_path,
            )
        except Exception:
            logger.exception("Failed to register profile tool methods; personality tool settings will be unavailable")

        try:
            # bookmark_insight.* — first-time Bookmark Insight setup from the settings UI (M10); .env writes reuse _persist_env_values.
            register_bookmark_insight_methods(rpc, build_bookmark_insight_ops(persist_env=self._persist_env_values))
        except Exception:
            logger.exception(
                "Failed to register Bookmark Insight methods; the Bookmark Insight setup panel will be unavailable"
            )

        self._settings_initialized = True

    async def _run_handler_startup_loop(self) -> None:
        """Start the realtime handler and keep settings UI alive after backend failures."""
        while not self._stop_event.is_set():
            if self._restart_requested.is_set():
                await self._shutdown_active_handler()
                if not self._can_rebuild_handler():
                    self._restart_requested.clear()
                    self._set_backend_connection_state("restart_required")
                    await self._sleep_or_restart_requested(0.5)
                    continue
                self._restart_requested.clear()
                try:
                    self._build_handler_for_current_backend()
                except Exception as e:
                    self._set_backend_connection_state("disconnected", e)
                    logger.warning(
                        "Backend handler failed to initialize: %s. Retrying in %.1f seconds.",
                        e,
                        self._backend_retry_delay,
                        exc_info=logger.isEnabledFor(logging.DEBUG),
                    )
                    await self._sleep_or_restart_requested(self._backend_retry_delay)
                    continue

            if get_conversation_backend() == HF_BACKEND and not has_hf_realtime_target():
                self._set_backend_connection_state(
                    "waiting_for_config", f"{HF_REALTIME_WS_URL_ENV} is not configured."
                )
                await self._sleep_or_restart_requested(0.5)
                continue

            self._set_backend_connection_state("connecting")
            try:
                await self.handler.start_up()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._set_backend_connection_state("disconnected", e)
                logger.warning(
                    "Backend failed to start: %s. Settings UI remains available; retrying in %.1f seconds.",
                    e,
                    self._backend_retry_delay,
                    exc_info=logger.isEnabledFor(logging.DEBUG),
                )
            else:
                if self._stop_event.is_set():
                    return
                self._set_backend_connection_state("disconnected")
                if self._restart_requested.is_set():
                    logger.info("Backend stopped for requested restart.")
                    continue
                # Local wake-word standby: the session was intentionally closed to
                # wait for a wake phrase.  Do NOT auto-reconnect — poll until the
                # wake-up sequence clears the flag, then loop back to start_up()
                # immediately (skipping the retry sleep) for a prompt wake.
                if getattr(self.handler, "_local_standby", False):
                    logger.info("Backend in local standby; awaiting wake phrase (no auto-reconnect).")
                    while getattr(self.handler, "_local_standby", False) and not self._stop_event.is_set():
                        await asyncio.sleep(0.2)
                    continue
                logger.info(
                    "Backend session ended. Settings UI remains available; retrying in %.1f seconds.",
                    self._backend_retry_delay,
                )

            await self._sleep_or_restart_requested(self._backend_retry_delay)

    def launch(self) -> None:
        """Start the recorder/player and run the async processing loops.

        If the selected backend is missing its required key, expose a tiny
        settings UI via the Reachy Mini settings server to collect it before
        starting streams.
        """
        self._stop_event.clear()

        # Try to load an existing instance .env first (covers subsequent runs)
        if self._instance_path:
            try:
                from dotenv import load_dotenv

                env_path = Path(self._instance_path) / ".env"
                if env_path.exists():
                    load_dotenv(dotenv_path=str(env_path), override=True)
                    refresh_runtime_config_from_env()
            except Exception:
                pass  # Instance .env loading is optional; continue with defaults

        # Always expose settings UI if a settings app is available
        # (do this AFTER loading the instance .env so status endpoint sees the right value)
        self._init_settings_ui_if_needed()

        # If the Hugging Face target is still missing -> wait until provided via the settings UI
        if config.CONVERSATION_BACKEND == HF_BACKEND and not has_hf_realtime_target():
            self._set_backend_connection_state("waiting_for_config", f"{HF_REALTIME_WS_URL_ENV} is not configured.")
            if self._settings_app is None:
                logger.error(
                    "%s not found. Set it in the app .env before starting the Hugging Face backend.",
                    HF_REALTIME_WS_URL_ENV,
                )
                return
            logger.warning("%s not found. Open the app settings page to configure it.", HF_REALTIME_WS_URL_ENV)
            # Poll until a target becomes available (set via the settings UI)
            try:
                while not self._stop_event.is_set() and not has_hf_realtime_target():
                    time.sleep(0.2)
            except KeyboardInterrupt:
                logger.info("Interrupted while waiting for Hugging Face configuration.")
                return
            if self._stop_event.is_set():
                return
            self._set_backend_connection_state("not_started")

        # Start media after key is set/available
        self._audio_io.start()

        async def runner() -> None:
            # Capture loop for cross-thread personality actions and wake-word dispatch.
            loop = asyncio.get_running_loop()
            self._asyncio_loop = loop  # type: ignore[assignment]
            # Wire the wake listener to this loop before record_loop starts so that
            # on_wake is dispatched via call_soon_threadsafe (thread-safe path).
            if self._wake_listener is not None:
                self._wake_listener._loop = loop
            # Connect the backend first so it overlaps the warmup and audio config below.
            handler_task = asyncio.create_task(self._run_handler_startup_loop(), name="realtime-handler")
            self._tasks = [handler_task]
            await asyncio.gather(
                asyncio.sleep(1),  # give the pipelines time to start
                asyncio.to_thread(apply_audio_startup_config, self._robot, logger=logger),
            )
            self._tasks += [
                asyncio.create_task(self.record_loop(), name="stream-record-loop"),
                asyncio.create_task(self.play_loop(), name="stream-play-loop"),
            ]
            try:
                await asyncio.gather(*self._tasks)
            except asyncio.CancelledError:
                logger.info("Tasks cancelled during shutdown")
            finally:
                # Ensure handler connection is closed
                await self.handler.shutdown()

        asyncio.run(runner())

    def close(self) -> None:
        """Stop the stream and underlying media pipelines.

        This method:
        - Stops audio recording and playback first
        - Sets the stop event to signal async loops to terminate
        - Cancels all pending async tasks (openai-handler, record-loop, play-loop)
        """
        logger.info("Stopping LocalStream...")

        # Stop media pipelines FIRST before cancelling async tasks
        # This ensures clean shutdown before PortAudio cleanup
        self._audio_io.stop()

        try:
            self._audio_service.close()
        except Exception as e:
            logger.debug("Error stopping audio service: %s", e)

        # close() runs on watcher threads, loop-owned state must change on the loop.
        loop = self._asyncio_loop
        if loop is None or not loop.is_running():
            self._stop_event.set()
            return
        loop.call_soon_threadsafe(self._stop_event.set)
        for task in self._tasks:
            if not task.done():
                loop.call_soon_threadsafe(task.cancel)

    def clear_audio_queue(self) -> None:
        """Flush queued playback audio immediately on user barge-in."""
        logger.info("User intervention: flushing player queue")
        self._audio_io.flush()
        # Drain the handler's pending output in place — do NOT replace the
        # queue object, since emit() may be awaiting it (wait_for_item).
        self._drain_output_queue()

    def _drain_output_queue(self) -> None:
        """Empty the handler's output queue in place without replacing it."""
        queue = getattr(self.handler, "output_queue", None)
        if queue is None:
            return
        while not queue.empty():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    async def record_loop(self) -> None:
        """Read mic frames from the recorder and forward them to the handler."""
        input_sample_rate = self._audio_io.input_sample_rate()
        logger.debug("Audio recording started at %d Hz", input_sample_rate)

        while not self._stop_event.is_set():
            audio_frame: MicFrame | None = self._audio_service.get_audio_sample()
            if audio_frame is None:
                audio_frame = await self._audio_io.read_frame()
            if audio_frame is not None:
                # Feed raw frames to the wake listener before noise gate / mute so
                # wake words are heard even while the robot is sleeping or muted.
                if self._wake_listener is not None:
                    self._wake_listener.feed(input_sample_rate, audio_to_int16(audio_frame))
                if not self._mic_muted:
                    processed_frame, is_gated = self._audio_service.process_noise_gate(audio_frame)
                    if not is_gated:
                        leveled_frame = self._audio_service.normalize_audio(processed_frame)
                        audio_int16 = audio_to_int16(leveled_frame)
                        await self.handler.receive((input_sample_rate, audio_int16))
                    self._emit_level("user", audio_frame, is_gated=is_gated)
            await asyncio.sleep(0)  # avoid busy loop

    async def play_loop(self) -> None:
        """Fetch outputs from the handler: log text and play audio frames."""
        while not self._stop_event.is_set():
            handler = self.handler
            try:
                handler_output = await asyncio.wait_for(handler.emit(), timeout=0.5)
            except asyncio.TimeoutError:
                continue

            if isinstance(handler_output, AdditionalOutputs):
                for msg in handler_output.args:
                    content = msg.get("content", "")
                    if msg.get("role") == "translation_caption" and isinstance(content, dict):
                        # Metadata only in the log; caption text goes to the body (D-24).
                        logger.info(
                            "[translation] caption turn_id=%s seq=%s is_final=%s chars=%d",
                            content.get("turn_id"),
                            content.get("seq"),
                            content.get("is_final"),
                            len(str(content.get("text", ""))),
                        )
                        self._audio_io.send_translation_caption(content)
                    elif msg.get("role") == "translation_mode" and isinstance(content, dict):
                        logger.info(
                            "[translation] mode enabled=%s trigger=%s",
                            content.get("enabled"),
                            content.get("trigger"),
                        )
                        self._audio_io.send_translation_mode(content)
                    elif isinstance(content, str):
                        logger.info(
                            "role=%s content=%s",
                            msg.get("role"),
                            content if len(content) < 500 else content[:500] + "…",
                        )

            elif isinstance(handler_output, tuple):
                sample_rate, audio_data = handler_output

                # Skip empty audio frames
                if audio_data.size == 0:
                    continue

                # Reshape if needed
                if audio_data.ndim == 2:
                    # channels-last convention
                    if audio_data.shape[1] > audio_data.shape[0]:
                        audio_data = audio_data.T
                    # Multiple channels -> Mono channel
                    if audio_data.shape[1] > 1:
                        audio_data = audio_data[:, 0]

                # Cast if needed
                audio_frame = audio_to_float32(audio_data)

                self._audio_io.play(audio_frame, int(sample_rate))
                self._emit_level("assistant", audio_frame)

            else:
                logger.debug("Ignoring output type=%s", type(handler_output).__name__)

            await asyncio.sleep(0)  # yield to event loop