"""Tests for app-level runtime behavior."""

import logging
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import reachy_mini_conversation_app.main as main_mod


def test_inactivity_timeout_thread_goes_to_sleep() -> None:
    """The watchdog should use the shared sleep shutdown path once activity is too old."""
    stream_manager = SimpleNamespace(seconds_since_activity=lambda: 10.0, close=MagicMock())
    go_to_sleep = MagicMock(return_value={"status": "sleeping"})

    thread = main_mod._start_inactivity_timeout_thread(
        timeout_minutes=0.0001,
        stream_manager=stream_manager,
        logger=MagicMock(),
        app_stop_event=threading.Event(),
        go_to_sleep=go_to_sleep,
    )

    thread.join(timeout=1.0)
    assert not thread.is_alive()
    go_to_sleep.assert_called_once_with()
    stream_manager.close.assert_not_called()


def test_inactivity_timeout_thread_closes_stream_manager_without_sleep_callback() -> None:
    """The watchdog should still close the stream when no sleep callback is available."""
    stream_manager = SimpleNamespace(seconds_since_activity=lambda: 10.0, close=MagicMock())

    thread = main_mod._start_inactivity_timeout_thread(
        timeout_minutes=0.0001,
        stream_manager=stream_manager,
        logger=MagicMock(),
        app_stop_event=threading.Event(),
    )

    thread.join(timeout=1.0)
    assert not thread.is_alive()
    stream_manager.close.assert_called_once_with()


def test_run_exits_when_gemini_backend_missing_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """run() must exit with code 1 when CONVERSATION_BACKEND=gemini and GEMINI_API_KEY is unset."""
    from reachy_mini_conversation_app.config import GEMINI_BACKEND, config, refresh_runtime_config_from_env

    monkeypatch.setenv("CONVERSATION_BACKEND", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    refresh_runtime_config_from_env()

    exited: list[int] = []

    def fake_exit(code: int) -> None:
        exited.append(code)
        raise SystemExit(code)

    monkeypatch.setattr("sys.exit", fake_exit)

    args = SimpleNamespace(
        command=None,
        debug=False,
        profile=None,
        robot_name=None,
        no_camera=True,
        ui=False,
        no_robot=False,
    )
    fake_robot = MagicMock()
    fake_robot.media = MagicMock()

    with pytest.raises(SystemExit):
        main_mod.run(args, robot=fake_robot)

    assert exited == [1], "run() must call sys.exit(1) when GEMINI_API_KEY is missing"

    # Restore config to avoid polluting other tests
    monkeypatch.delenv("CONVERSATION_BACKEND", raising=False)
    refresh_runtime_config_from_env()
    assert config.CONVERSATION_BACKEND != GEMINI_BACKEND or True  # restore side-effect


def _no_daemon_args(*, no_robot: bool) -> SimpleNamespace:
    return SimpleNamespace(
        command=None,
        debug=False,
        profile=None,
        robot_name=None,
        no_camera=True,
        ui=False,
        no_robot=no_robot,
    )


@pytest.fixture
def isolated_runtime_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the config fields run() reads or overrides so each test restores them."""
    from reachy_mini_conversation_app.config import HF_BACKEND, ROBOT_AUDIO_PATH, config

    monkeypatch.setattr(config, "CONVERSATION_BACKEND", HF_BACKEND)
    monkeypatch.setattr(config, "REACHY_MINI_HOST", None)
    monkeypatch.setattr(config, "REACHY_MINI_DOA_LOOK", True)
    monkeypatch.setattr(config, "REACHY_MINI_WAKE_WORD_ENABLED", False)
    monkeypatch.setattr(config, "REACHY_MINI_AUDIO_PATH", ROBOT_AUDIO_PATH)
    monkeypatch.setenv("REACHY_MINI_APP_TIMEOUT_MINUTES", "0")


@pytest.mark.usefixtures("isolated_runtime_config")
def test_run_with_no_robot_starts_without_a_daemon(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """--no-robot uses the empty robot, serves the web UI without --ui, skips DoA and enables the wake word."""
    import uvicorn

    from reachy_mini_conversation_app.config import REMOTE_BODY_AUDIO_PATH, config
    from reachy_mini_conversation_app.console import LocalStream
    from reachy_mini_conversation_app.empty_robot import EmptyRobot
    from reachy_mini_conversation_app.audio.remote_body import RemoteBodyAudioIO

    daemon_robot = MagicMock()
    monkeypatch.setattr(main_mod, "ReachyMini", daemon_robot)
    # setup_logger reconfigures the root logger, which would drop caplog's handler.
    monkeypatch.setattr(main_mod, "setup_logger", lambda _debug: logging.getLogger(__name__))
    monkeypatch.setattr(main_mod, "install_bookmark_insight_hooks", MagicMock())
    monkeypatch.setattr("reachy_mini_conversation_app.huggingface_realtime.HuggingFaceRealtimeHandler", MagicMock())
    monkeypatch.setattr("reachy_mini_conversation_app.tools.core_tools.initialize_tools", MagicMock())
    sound_watcher = MagicMock()
    monkeypatch.setattr("reachy_mini_conversation_app.sound_direction.SoundDirectionWatcher", sound_watcher)
    ui_server = MagicMock()
    monkeypatch.setattr(uvicorn, "Server", ui_server)
    launched: list[LocalStream] = []
    monkeypatch.setattr(LocalStream, "launch", lambda self: launched.append(self))

    main_mod.run(_no_daemon_args(no_robot=True))

    daemon_robot.assert_not_called()
    assert len(launched) == 1
    assert isinstance(launched[0]._robot, EmptyRobot)
    assert launched[0]._wake_listener is not None
    ui_server.assert_called_once()
    assert ui_server.call_args.args[0].port == 7860
    sound_watcher.assert_not_called()
    assert config.REACHY_MINI_AUDIO_PATH == REMOTE_BODY_AUDIO_PATH
    assert isinstance(launched[0]._audio_io, RemoteBodyAudioIO)
    assert "going to sleep will exit the app" in caplog.text


@pytest.mark.usefixtures("isolated_runtime_config")
def test_run_without_no_robot_still_connects_to_the_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without --no-robot, run() connects to the daemon and leaves the DoA and wake-word settings alone."""
    from reachy_mini_conversation_app.config import ROBOT_AUDIO_PATH, config

    daemon_robot = MagicMock(side_effect=ConnectionError("no daemon"))
    monkeypatch.setattr(main_mod, "ReachyMini", daemon_robot)

    def fake_exit(code: int) -> None:
        raise SystemExit(code)

    monkeypatch.setattr("sys.exit", fake_exit)

    with pytest.raises(SystemExit) as exit_info:
        main_mod.run(_no_daemon_args(no_robot=False))

    assert exit_info.value.code == 1
    daemon_robot.assert_called_once()
    assert config.REACHY_MINI_DOA_LOOK is True
    assert config.REACHY_MINI_WAKE_WORD_ENABLED is False
    assert config.REACHY_MINI_AUDIO_PATH == ROBOT_AUDIO_PATH


@pytest.mark.usefixtures("isolated_runtime_config")
@pytest.mark.parametrize("audio_path", ["robot", "remote_body"])
def test_run_with_a_daemon_picks_the_audio_path_once(monkeypatch: pytest.MonkeyPatch, audio_path: str) -> None:
    """With a daemon, REACHY_MINI_AUDIO_PATH picks the stream's audio; remote_body also starts the web server."""
    import uvicorn

    from reachy_mini_conversation_app.config import config
    from reachy_mini_conversation_app.console import LocalStream
    from reachy_mini_conversation_app.audio.audio_io import RobotAudioIO
    from reachy_mini_conversation_app.audio.remote_body import RemoteBodyAudioIO

    monkeypatch.setattr(config, "REACHY_MINI_AUDIO_PATH", audio_path)
    monkeypatch.setattr(config, "REMOTE_BODY_TOKEN", "secret")
    monkeypatch.setattr(main_mod, "setup_logger", lambda _debug: logging.getLogger(__name__))
    monkeypatch.setattr(main_mod, "install_bookmark_insight_hooks", MagicMock())
    monkeypatch.setattr("reachy_mini_conversation_app.huggingface_realtime.HuggingFaceRealtimeHandler", MagicMock())
    monkeypatch.setattr("reachy_mini_conversation_app.tools.core_tools.initialize_tools", MagicMock())
    monkeypatch.setattr("reachy_mini_conversation_app.sound_direction.SoundDirectionWatcher", MagicMock())
    ui_server = MagicMock()
    monkeypatch.setattr(uvicorn, "Server", ui_server)
    launched: list[LocalStream] = []
    monkeypatch.setattr(LocalStream, "launch", lambda self: launched.append(self))

    main_mod.run(_no_daemon_args(no_robot=False), robot=MagicMock())

    expected = RemoteBodyAudioIO if audio_path == "remote_body" else RobotAudioIO
    assert isinstance(launched[0]._audio_io, expected)
    assert ui_server.called is (audio_path == "remote_body")
