"""Tests for the --no-robot stand-in robot."""

import re
import time
import asyncio
from typing import Any
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

import reachy_mini_conversation_app.empty_robot as empty_robot_mod
from reachy_mini_conversation_app.moves import MovementManager
from reachy_mini_conversation_app.console import LocalStream
from reachy_mini_conversation_app.empty_robot import NO_AUDIO_SAMPLE_WAIT_S, EmptyRobot


SRC_ROOT = Path(__file__).parents[1] / "src" / "reachy_mini_conversation_app"
# Names the app uses for the robot object; extend this when a new alias appears.
ROBOT_RECEIVER = r"(?:self\._robot|self\.current_robot|(?:self\.)?deps\.reachy_mini|\brobot|\breachy_mini)"
ROBOT_CALL_PATH = re.compile(ROBOT_RECEIVER + r"\.((?:[a-z_]+\.)*[a-z_]+)(\()?")
# Reached through getattr() with a default, so the scan above cannot see them.
OPTIONAL_ROBOT_PATHS = {"media", "media.audio"}
SPIN_WINDOW_S = 0.3


def _scan_robot_call_paths() -> dict[str, bool]:
    """Map every robot attribute path used in src/ to whether it is called."""
    paths: dict[str, bool] = {}
    for source in SRC_ROOT.rglob("*.py"):
        for line in source.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith(("from ", "import ")):
                continue
            for match in ROBOT_CALL_PATH.finditer(line):
                path, called = match.group(1), match.group(2) is not None
                paths[path] = paths.get(path, False) or called
    return paths


def _missing_robot_paths(robot: object, paths: dict[str, bool]) -> list[str]:
    """Return the paths the robot lacks, or has but cannot call when the app calls them."""
    missing = []
    for path, called in sorted(paths.items()):
        target: Any = robot
        try:
            for name in path.split("."):
                target = getattr(target, name)
        except AttributeError:
            missing.append(path)
            continue
        if called and not callable(target):
            missing.append(path)
    return missing


def test_scan_finds_the_known_robot_call_paths() -> None:
    """The scan sees the per-frame audio calls, motion calls and daemon client calls."""
    paths = _scan_robot_call_paths()

    for expected in ("media.get_audio_sample", "media.push_audio_sample", "set_target", "client.disconnect"):
        assert paths.get(expected) is True, expected
    assert "client.host" in paths


def test_empty_robot_provides_every_robot_call_path() -> None:
    """R5: every robot attribute the app uses exists on the empty robot."""
    paths = _scan_robot_call_paths()
    paths.update(dict.fromkeys(OPTIONAL_ROBOT_PATHS, False))

    assert _missing_robot_paths(EmptyRobot(), paths) == []


def test_comparison_fails_when_empty_robot_loses_a_method() -> None:
    """The R5 comparison catches a removed method and a removed media attribute."""
    paths = _scan_robot_call_paths()

    class WithoutSetTarget(EmptyRobot):
        set_target = None

    assert _missing_robot_paths(WithoutSetTarget(), paths) == ["set_target"]

    robot = EmptyRobot()
    del robot.client
    assert "client.disconnect" in _missing_robot_paths(robot, paths)


def test_empty_robot_reports_a_neutral_body() -> None:
    """Pose and joint shapes match the SDK so the movement thread can use them."""
    robot = EmptyRobot()

    pose = robot.get_current_head_pose()
    assert pose.shape == (4, 4)
    assert pose.dtype == np.float64
    np.testing.assert_array_equal(pose, np.eye(4))
    head, antennas = robot.get_current_joint_positions()
    assert head == [0.0] * 7
    assert antennas == [0.0, 0.0]
    assert robot.get_tracked_face(wait=False).detected is False
    assert robot.client.get_status(wait=False).hardware_id is None


def test_empty_media_has_no_devices() -> None:
    """Media reports the 16 kHz contract rate, no camera frame, and discards playback."""
    media = EmptyRobot().media

    assert media.audio is None
    assert media.get_input_audio_samplerate() == 16000
    assert media.get_output_audio_samplerate() == 16000
    assert media.get_frame() is None
    assert media.get_frame_jpeg() is None
    media.push_audio_sample(np.zeros(320, dtype=np.float32))
    for lifecycle_call in (media.start_recording, media.start_playing, media.stop_recording, media.stop_playing):
        lifecycle_call()
    media.close()


def test_empty_media_waits_before_returning_no_sample() -> None:
    """get_audio_sample waits like the SDK's 20 ms pull instead of returning at once."""
    started = time.monotonic()

    assert EmptyRobot().media.get_audio_sample() is None

    assert time.monotonic() - started >= NO_AUDIO_SAMPLE_WAIT_S * 0.9


def _count_record_loop_polls(robot: EmptyRobot) -> int:
    """Run the real record_loop against the robot for SPIN_WINDOW_S and count mic polls."""
    polls = 0
    no_sample = robot.media.get_audio_sample

    def counting_get_audio_sample() -> None:
        nonlocal polls
        polls += 1
        no_sample()

    robot.media.get_audio_sample = counting_get_audio_sample  # type: ignore[method-assign]
    stream = LocalStream(MagicMock(), robot)  # type: ignore[arg-type]

    async def run_for_window() -> None:
        record_task = asyncio.create_task(stream.record_loop())
        await asyncio.sleep(SPIN_WINDOW_S)
        stream._stop_event.set()
        await asyncio.wait_for(record_task, timeout=1.0)

    asyncio.run(run_for_window())
    return polls


def test_record_loop_does_not_spin_on_empty_robot() -> None:
    """N5: with no microphone, record_loop polls at most about once per SDK wait."""
    polls = _count_record_loop_polls(EmptyRobot())

    assert 1 <= polls <= SPIN_WINDOW_S / NO_AUDIO_SAMPLE_WAIT_S + 2


def test_spin_check_detects_a_busy_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the wait the same loop polls far more often, so the check above is meaningful."""
    monkeypatch.setattr(empty_robot_mod, "NO_AUDIO_SAMPLE_WAIT_S", 0.0)

    polls = _count_record_loop_polls(EmptyRobot())

    assert polls > 10 * (SPIN_WINDOW_S / NO_AUDIO_SAMPLE_WAIT_S + 2)


def test_movement_manager_keeps_running_on_empty_robot() -> None:
    """The 60 Hz movement thread survives on the empty robot and keeps sending targets."""
    robot = EmptyRobot()
    targets = 0

    def counting_set_target(*args: object, **kwargs: object) -> None:
        nonlocal targets
        targets += 1

    robot.set_target = counting_set_target  # type: ignore[method-assign]
    manager = MovementManager(robot)
    manager.start()
    try:
        time.sleep(0.3)
        assert manager._thread is not None and manager._thread.is_alive()
    finally:
        manager.stop(reset_to_neutral=False)
    assert targets > 0
