"""Do-nothing stand-in for ReachyMini, used by ``--no-robot`` to run the app without a daemon."""

import time

import numpy as np
from numpy.typing import NDArray


# The SDK's get_audio_sample blocks up to 20 ms (GStreamer try_pull_sample); waiting the same
# keeps record_loop from spinning a CPU core while no microphone is attached.
NO_AUDIO_SAMPLE_WAIT_S = 0.02
# 16 kHz mono int16 is the remote-body PCM contract, so the backends produce audio at that rate.
AUDIO_SAMPLE_RATE_HZ = 16000
HEAD_JOINT_COUNT = 7
ANTENNA_JOINT_COUNT = 2
# Port 0 is never served, so a daemon stop request fails fast instead of reaching a real daemon.
DAEMON_HOST = "localhost"
DAEMON_PORT = 0


class EmptyFaceTarget:
    """Head-tracking result that never sees a face."""

    detected = False


class EmptyDaemonStatus:
    """Daemon status without hardware."""

    hardware_id: str | None = None


class EmptyClient:
    """Daemon client stand-in that is never connected."""

    host = DAEMON_HOST
    port = DAEMON_PORT

    def disconnect(self) -> None:
        """Do nothing: there is no connection."""

    def get_status(self, wait: bool = True, timeout: float = 5.0) -> EmptyDaemonStatus:
        """Return a status with no hardware id."""
        return EmptyDaemonStatus()


class EmptyMedia:
    """Media stand-in with no microphone, speaker or camera."""

    audio: None = None

    def start_recording(self) -> None:
        """Do nothing."""

    def start_playing(self) -> None:
        """Do nothing."""

    def stop_recording(self) -> None:
        """Do nothing."""

    def stop_playing(self) -> None:
        """Do nothing."""

    def close(self) -> None:
        """Do nothing."""

    def get_input_audio_samplerate(self) -> int:
        """Return the remote-body input rate."""
        return AUDIO_SAMPLE_RATE_HZ

    def get_output_audio_samplerate(self) -> int:
        """Return the remote-body output rate."""
        return AUDIO_SAMPLE_RATE_HZ

    def get_audio_sample(self) -> None:
        """Wait like the SDK does when no sample arrives, then return None."""
        time.sleep(NO_AUDIO_SAMPLE_WAIT_S)

    def push_audio_sample(self, frame: NDArray[np.float32]) -> None:
        """Discard playback audio."""

    def get_frame(self) -> None:
        """Return no camera frame."""
        return None

    def get_frame_jpeg(self) -> None:
        """Return no camera frame."""
        return None


class EmptyRobot:
    """ReachyMini stand-in whose motion commands do nothing and whose sensors report a neutral pose."""

    def __init__(self) -> None:
        """Create the empty media and client."""
        self.media = EmptyMedia()
        self.client = EmptyClient()

    def get_current_head_pose(self) -> NDArray[np.float64]:
        """Return the neutral 4x4 head pose."""
        return np.eye(4, dtype=np.float64)

    def get_current_joint_positions(self) -> tuple[list[float], list[float]]:
        """Return neutral head and antenna joint positions."""
        return [0.0] * HEAD_JOINT_COUNT, [0.0] * ANTENNA_JOINT_COUNT

    def set_target(self, *args: object, **kwargs: object) -> None:
        """Do nothing."""

    def goto_target(self, *args: object, **kwargs: object) -> None:
        """Do nothing."""

    def enable_motors(self, *args: object, **kwargs: object) -> None:
        """Do nothing."""

    def wake_up(self) -> None:
        """Do nothing."""

    def goto_sleep(self) -> None:
        """Do nothing."""

    def enable_wobbling(self) -> None:
        """Do nothing."""

    def disable_wobbling(self) -> None:
        """Do nothing."""

    def start_head_tracking(self, weight: float = 1.0) -> None:
        """Do nothing."""

    def stop_head_tracking(self) -> None:
        """Do nothing."""

    def get_tracked_face(self, wait: bool = True, timeout: float = 5.0) -> EmptyFaceTarget:
        """Return a face target that is never detected."""
        return EmptyFaceTarget()
