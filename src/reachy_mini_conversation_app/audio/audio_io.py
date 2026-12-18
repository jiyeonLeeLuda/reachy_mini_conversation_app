"""Where the conversation's audio comes from and goes to: the robot or a remote body."""

import logging
from typing import Any, Protocol
from collections.abc import Callable

import numpy as np
from fastapi import FastAPI
from numpy.typing import NDArray

from reachy_mini import ReachyMini
from reachy_mini_conversation_app.audio.playback_pipeline import pin_playback_mixer_caps


logger = logging.getLogger(__name__)

MicFrame = NDArray[np.float32] | NDArray[np.int16]


class AudioIO(Protocol):
    """Audio source and sink used by LocalStream's record and play loops."""

    def start(self) -> None:
        """Start capturing and playing."""
        ...

    def stop(self) -> None:
        """Stop capturing and playing."""
        ...

    def input_sample_rate(self) -> int:
        """Return the sample rate of the frames read_frame() returns."""
        ...

    async def read_frame(self) -> MicFrame | None:
        """Return the next mic frame, or None when none arrived in a short wait."""
        ...

    def play(self, frame: NDArray[np.float32], sample_rate: int) -> None:
        """Queue one frame of answer audio, recorded at ``sample_rate``, for playback."""
        ...

    def flush(self) -> None:
        """Drop the answer audio queued for playback (barge-in)."""
        ...

    def mount(self, app: FastAPI, is_awake: Callable[[], bool]) -> None:
        """Register any web routes this audio path needs on the settings app."""
        ...

    def send_translation_caption(self, caption: dict[str, Any]) -> None:
        """Show one translation caption; only a body with a screen can."""
        ...

    def send_translation_mode(self, mode: dict[str, Any]) -> None:
        """Tell the body translation mode turned on/off (SDD 3-1-4)."""
        ...

    def set_translation_toggle_handler(self, handler: Callable[[], None]) -> None:
        """Register the callback for a body's triple-tap translation_toggle."""
        ...

    def set_translation_mode_provider(self, provider: Callable[[], bool]) -> None:
        """Register how to read the current translation mode for body sync."""
        ...


class RobotAudioIO:
    """The robot's own microphone and speaker through the SDK media pipeline."""

    def __init__(self, robot: ReachyMini) -> None:
        """Wrap the robot whose media pipeline carries the audio."""
        self._robot = robot

    def start(self) -> None:
        """Pin the playback caps, then start the SDK recorder and player."""
        pin_playback_mixer_caps(self._robot, logger=logger)
        self._robot.media.start_recording()
        self._robot.media.start_playing()

    def stop(self) -> None:
        """Stop the SDK recorder and player; either may already be stopped."""
        try:
            self._robot.media.stop_recording()
        except Exception as e:
            logger.debug("Error stopping recording (may already be stopped): %s", e)
        try:
            self._robot.media.stop_playing()
        except Exception as e:
            logger.debug("Error stopping playback (may already be stopped): %s", e)

    def input_sample_rate(self) -> int:
        """Return the robot microphone rate reported by the SDK."""
        rate: int = self._robot.media.get_input_audio_samplerate()
        return rate

    async def read_frame(self) -> MicFrame | None:
        """Return the SDK's next mic sample (the SDK waits up to ~20 ms)."""
        frame: MicFrame | None = self._robot.media.get_audio_sample()
        return frame

    def play(self, frame: NDArray[np.float32], sample_rate: int) -> None:
        """Push the frame into the SDK player; the backend already matched the player's rate."""
        self._robot.media.push_audio_sample(frame)

    def flush(self) -> None:
        """Flush the SDK player, falling back to clear_output_buffer() on older SDKs."""
        audio = getattr(self._robot.media, "audio", None)
        if audio is not None:
            if hasattr(audio, "clear_player") and callable(audio.clear_player):
                audio.clear_player()
            elif hasattr(audio, "clear_output_buffer") and callable(audio.clear_output_buffer):
                audio.clear_output_buffer()

    def mount(self, app: FastAPI, is_awake: Callable[[], bool]) -> None:
        """Register nothing: the robot's audio needs no web route."""

    def send_translation_caption(self, caption: dict[str, Any]) -> None:
        """Drop the caption: the robot path has no caption screen."""
        logger.debug(
            "Dropping translation caption turn_id=%s seq=%s (no caption screen).",
            caption.get("turn_id"),
            caption.get("seq"),
        )


    def send_translation_mode(self, mode: dict[str, Any]) -> None:
        """Drop the mode notice: the robot path has no caption screen."""
        logger.debug("Dropping translation mode enabled=%s (no caption screen).", mode.get("enabled"))

    def set_translation_toggle_handler(self, handler: Callable[[], None]) -> None:
        """Ignore: the robot path has no body that can triple-tap."""

    def set_translation_mode_provider(self, provider: Callable[[], bool]) -> None:
        """Ignore: the robot path has no body to sync.""" 
