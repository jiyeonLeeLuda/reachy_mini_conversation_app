"""Contract tests for the remote body endpoint /body, driven by a fake body over a real WebSocket."""

import json
import time
import socket
import asyncio
import logging
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from collections.abc import Callable, Iterator

import numpy as np
import pytest
import uvicorn
from fastapi import FastAPI
from numpy.typing import NDArray
from websockets.exceptions import ConnectionClosed
from websockets.asyncio.client import ClientConnection, connect

import reachy_mini_conversation_app.audio.remote_body as remote_body_mod
from reachy_mini_conversation_app.console import LocalStream
from reachy_mini_conversation_app.empty_robot import EmptyRobot
from reachy_mini_conversation_app.audio.remote_body import (
    FRAME_BYTES,
    HIGHPASS_ORDER,
    RemoteBodyAudioIO,
    StreamingHighpass,
    StreamingResampler,
    _round_to_int16,
)


TOKEN = "test-token-7f3a"
RECEIVE_TIMEOUT_S = 2.0
# Short stand-ins for the contract timeouts so the suite does not sleep for seconds.
HELLO_TIMEOUT_S = 0.2
PLAY_DONE_TIMEOUT_S = 0.3
HALF_DUPLEX_MARGIN_S = 0.05
ANSWER_GAP_S = 0.1


class FakeBody:
    """A scripted remote body: hello, 20 ms mic frames, control messages, and what the app sends back."""

    def __init__(self, url: str) -> None:
        """Remember the app URL; nothing connects until the context is entered."""
        self._url = url
        self.ws: ClientConnection | None = None

    async def __aenter__(self) -> "FakeBody":
        """Open the WebSocket."""
        self.ws = await connect(self._url)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Close the WebSocket cleanly."""
        assert self.ws is not None
        await self.ws.close()

    async def hello(
        self,
        token: str = TOKEN,
        version: object = 1,
        name: str = "fake",
        play_rate: object = None,
        play_highpass_hz: object = None,
    ) -> None:
        """Send the hello message; ``play_rate`` and ``play_highpass_hz`` are left out when None."""
        message: dict[str, object] = {"type": "hello", "token": token, "name": name, "version": version}
        if play_rate is not None:
            message["play_rate"] = play_rate
        if play_highpass_hz is not None:
            message["play_highpass_hz"] = play_highpass_hz
        await self.send_json(message)

    async def send_json(self, message: dict[str, object]) -> None:
        """Send one control message."""
        assert self.ws is not None
        await self.ws.send(json.dumps(message))

    async def send_frame(self, value: int = 1000) -> None:
        """Send one 20 ms mic frame filled with ``value``."""
        assert self.ws is not None
        await self.ws.send(np.full(FRAME_BYTES // 2, value, dtype=np.int16).tobytes())

    async def receive(self) -> bytes | dict[str, Any]:
        """Return the next audio frame (bytes) or control message (dict)."""
        assert self.ws is not None
        message = await asyncio.wait_for(self.ws.recv(), timeout=RECEIVE_TIMEOUT_S)
        if isinstance(message, bytes):
            return message
        decoded: dict[str, Any] = json.loads(message)
        return decoded

    async def receive_answer(self) -> list[bytes]:
        """Read one answer from play_start to play_end and return its audio frames."""
        assert await self.receive_control("play_start") == {"type": "play_start"}
        frames: list[bytes] = []
        while True:
            message = await self.receive()
            if isinstance(message, dict):
                if message["type"] == "play_end":
                    return frames
                continue  # a state message may arrive mid-answer
            frames.append(message)

    async def receive_control(self, message_type: str) -> dict[str, Any]:
        """Skip messages until a control message of ``message_type`` arrives."""
        while True:
            message = await self.receive()
            if isinstance(message, dict) and message["type"] == message_type:
                return message

    async def wait_closed(self) -> tuple[int, str]:
        """Read until the app closes the connection and return its close code and reason."""
        assert self.ws is not None
        with pytest.raises(ConnectionClosed) as closed:
            while True:
                await asyncio.wait_for(self.ws.recv(), timeout=RECEIVE_TIMEOUT_S)
        assert closed.value.rcvd is not None
        return closed.value.rcvd.code, closed.value.rcvd.reason


class _PassThroughAudioService:
    """AudioDeviceService stand-in: no custom mic, no gate, no leveling."""

    def get_audio_sample(self) -> None:
        return None

    def process_noise_gate(self, audio: NDArray[np.int16]) -> tuple[NDArray[np.int16], bool]:
        return audio, False

    def normalize_audio(self, audio: NDArray[np.int16]) -> NDArray[np.int16]:
        return audio

    def close(self) -> None:
        pass


class _FakeHandler:
    """Handler with no backend: records received frames and emits scripted outputs."""

    def __init__(self, outputs: list[Any] | None = None) -> None:
        self.received: list[tuple[int, NDArray[np.int16]]] = []
        self.output_queue: asyncio.Queue[Any] = asyncio.Queue()
        for output in outputs or []:
            self.output_queue.put_nowait(output)
        self.connected = True
        self.translation_enabled = False
        self.translation_toggles: list[str] = []

    def translation_mode_enabled(self) -> bool:
        return self.translation_enabled

    async def flip_translation_mode(self, *, trigger: str = "triple_tap") -> bool:
        self.translation_enabled = not self.translation_enabled
        self.translation_toggles.append(trigger)
        return True

    def _is_connected(self) -> bool:
        return self.connected

    async def receive(self, frame: tuple[int, NDArray[np.int16]]) -> None:
        self.received.append(frame)

    async def emit(self) -> Any:
        return await self.output_queue.get()


class _BodyServer:
    """Runs a FastAPI app with /body on a real uvicorn server in its own thread and event loop."""

    def __init__(self, app: FastAPI) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="off")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}/body"

    def __enter__(self) -> "_BodyServer":
        self._thread.start()
        while not self._server.started:
            if not self._thread.is_alive():
                raise RuntimeError("uvicorn failed to start")
            threading.Event().wait(0.01)
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)


@pytest.fixture(autouse=True)
def short_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink the contract timeouts for every test."""
    monkeypatch.setattr(remote_body_mod, "HELLO_TIMEOUT_S", HELLO_TIMEOUT_S)
    monkeypatch.setattr(remote_body_mod, "PLAY_DONE_TIMEOUT_S", PLAY_DONE_TIMEOUT_S)
    monkeypatch.setattr(remote_body_mod, "HALF_DUPLEX_MARGIN_S", HALF_DUPLEX_MARGIN_S)
    monkeypatch.setattr(remote_body_mod, "ANSWER_GAP_S", ANSWER_GAP_S)
    monkeypatch.setattr(remote_body_mod, "STATE_POLL_INTERVAL_S", 0.02)


class _LocalApp:
    """LocalStream on the remote body path, its fake handler and a recording wake listener."""

    def __init__(self, handler: _FakeHandler, token: str = TOKEN) -> None:
        self.handler = handler
        self.audio_io = RemoteBodyAudioIO(token)
        self.app = FastAPI()
        self.stream = LocalStream(handler, EmptyRobot(), settings_app=self.app, audio_io=self.audio_io)  # type: ignore[arg-type]
        self.stream._audio_service = _PassThroughAudioService()  # type: ignore[assignment]
        self.wake_frames: list[tuple[int, NDArray[np.int16]]] = []
        self.stream._wake_listener = SimpleNamespace(feed=lambda rate, audio: self.wake_frames.append((rate, audio)))
        self.audio_io.mount(self.app, self.stream._backend_ready)


@pytest.fixture
def local_app() -> Iterator[_LocalApp]:
    """Build the app on the remote body path with a connected fake handler."""
    yield _LocalApp(_FakeHandler())


@pytest.fixture
def server(local_app: _LocalApp) -> Iterator[_BodyServer]:
    """Serve the app's /body on a real local port."""
    with _BodyServer(local_app.app) as running:
        yield running


async def _until(predicate: Callable[[], bool], timeout: float = RECEIVE_TIMEOUT_S) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(0.01)


async def _connect_ready(
    url: str, name: str = "fake", play_rate: object = None, play_highpass_hz: object = None
) -> FakeBody:
    body = await FakeBody(url).__aenter__()
    await body.hello(name=name, play_rate=play_rate, play_highpass_hz=play_highpass_hz)
    await body.receive_control("state")
    return body


def _answer_frame(samples: int, value: int = 1200) -> tuple[int, NDArray[np.int16]]:
    return 16000, np.full((1, samples), value, dtype=np.int16)


def _current_body(local_app: _LocalApp) -> Any:
    body = local_app.audio_io._body
    assert body is not None
    return body


@pytest.mark.asyncio
async def test_wrong_token_is_closed_and_never_logged(server: _BodyServer, caplog: pytest.LogCaptureFixture) -> None:
    """A hello with the wrong token closes the connection; neither token appears in the app's logs."""
    caplog.set_level(logging.DEBUG, logger="reachy_mini_conversation_app")
    async with FakeBody(server.url) as body:
        await body.hello(token="not-the-token")
        code, reason = await body.wait_closed()

    assert code == 1008
    assert reason == "wrong token"
    assert "hello rejected: wrong token" in caplog.text
    assert TOKEN not in caplog.text
    assert "not-the-token" not in caplog.text


@pytest.mark.asyncio
async def test_missing_hello_is_closed_after_the_timeout(server: _BodyServer) -> None:
    """A body that sends nothing is closed once the hello timeout passes."""
    async with FakeBody(server.url) as body:
        code, reason = await body.wait_closed()

    assert code == 1008
    assert reason.startswith("no hello")


@pytest.mark.asyncio
async def test_unsupported_contract_version_is_closed_with_a_reason(server: _BodyServer) -> None:
    """A hello for another contract version is refused with the version the app speaks."""
    async with FakeBody(server.url) as body:
        await body.hello(version=2)
        code, reason = await body.wait_closed()

    assert code == 1008
    assert reason == "unsupported contract version 2; this app speaks 1"


@pytest.mark.asyncio
async def test_valid_hello_gets_state_and_state_follows_the_session(local_app: _LocalApp, server: _BodyServer) -> None:
    """State is sent right after hello and again when the backend session closes and reopens."""
    async with FakeBody(server.url) as body:
        await body.hello()
        assert await body.receive_control("state") == {"type": "state", "value": "awake"}

        local_app.handler.connected = False
        assert await body.receive_control("state") == {"type": "state", "value": "asleep"}

        local_app.handler.connected = True
        assert await body.receive_control("state") == {"type": "state", "value": "awake"}


@pytest.mark.asyncio
async def test_local_standby_reports_asleep(local_app: _LocalApp, server: _BodyServer) -> None:
    """A handler in wake-word standby is asleep even if its connection object lingers."""
    local_app.handler._local_standby = True  # type: ignore[attr-defined]
    async with FakeBody(server.url) as body:
        await body.hello()
        assert await body.receive_control("state") == {"type": "state", "value": "asleep"}


@pytest.mark.asyncio
async def test_new_connection_replaces_the_old_one(server: _BodyServer, caplog: pytest.LogCaptureFixture) -> None:
    """A second body with a valid token takes over; the first is closed and connect/replace/disconnect are logged."""
    caplog.set_level(logging.DEBUG, logger="reachy_mini_conversation_app")
    first = await _connect_ready(server.url, name="first")
    async with FakeBody(server.url) as second:
        await second.hello(name="second")
        await second.receive_control("state")
        code, reason = await first.wait_closed()

    assert (code, reason) == (1000, "replaced")
    assert "Remote body 'first' replaced by a new connection from 'second'." in caplog.text
    assert "Remote body 'first' disconnected." in caplog.text
    assert "Remote body 'second' connected." in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_body_frames_reach_wake_listener_and_handler(local_app: _LocalApp, server: _BodyServer) -> None:
    """Body mic frames go through record_loop: wake listener and handler both get (16000, int16 mono)."""
    record_task = asyncio.create_task(local_app.stream.record_loop())
    try:
        body = await _connect_ready(server.url)
        await body.send_frame(1000)
        await body.send_frame(-2000)
        await _until(lambda: len(local_app.handler.received) == 2)
        await body.__aexit__()
    finally:
        local_app.stream._stop_event.set()
        await record_task

    for rate, audio in local_app.handler.received + local_app.wake_frames:
        assert rate == 16000
        assert audio.dtype == np.int16
        assert audio.shape == (FRAME_BYTES // 2,)
    assert [int(audio[0]) for _, audio in local_app.handler.received] == [1000, -2000]
    assert len(local_app.wake_frames) == 2


@pytest.mark.asyncio
async def test_handler_output_reaches_the_body_as_framed_answer(server: _BodyServer) -> None:
    """play_loop output becomes play_start, 640-byte frames (last one zero-padded), play_end."""
    app_handler = _FakeHandler([_answer_frame(500, 1200), _answer_frame(400, -700)])
    local = _LocalApp(app_handler)
    with _BodyServer(local.app) as answer_server:
        body = await _connect_ready(answer_server.url)
        play_task = asyncio.create_task(local.stream.play_loop())
        try:
            assert await body.receive() == {"type": "play_start"}
            frames: list[bytes] = []
            while True:
                message = await body.receive()
                if isinstance(message, dict):
                    assert message == {"type": "play_end"}
                    break
                frames.append(message)
        finally:
            local.stream._stop_event.set()
            await play_task
            await body.__aexit__()

    assert all(len(frame) == FRAME_BYTES for frame in frames)
    pcm = np.frombuffer(b"".join(frames), dtype=np.int16)
    expected = np.concatenate([np.full(500, 1200), np.full(400, -700)]).astype(np.int16)
    assert len(frames) == 3  # 900 samples -> two full frames and one padded
    np.testing.assert_array_equal(pcm[:900], expected)
    assert not pcm[900:].any()


@pytest.mark.asyncio
async def test_mic_is_dropped_from_play_start_until_play_done(local_app: _LocalApp, server: _BodyServer) -> None:
    """Half-duplex: frames sent during an answer are dropped; after play_done and the margin they flow again."""
    record_task = asyncio.create_task(local_app.stream.record_loop())
    try:
        body = await _connect_ready(server.url)
        local_app.audio_io.play(np.full(320, 0.1, dtype=np.float32))
        assert await body.receive() == {"type": "play_start"}
        await body.send_frame(111)
        await body.receive_control("play_end")
        await body.send_frame(222)  # after play_end, before play_done: still deaf
        await body.send_json({"type": "play_done"})
        await asyncio.sleep(HALF_DUPLEX_MARGIN_S * 3)
        await body.send_frame(333)
        await _until(lambda: len(local_app.handler.received) == 1)
        await asyncio.sleep(0.05)
        await body.__aexit__()
    finally:
        local_app.stream._stop_event.set()
        await record_task

    assert [int(audio[0]) for _, audio in local_app.handler.received] == [333]
    assert [int(audio[0]) for _, audio in local_app.wake_frames] == [333]


@pytest.mark.asyncio
async def test_missing_play_done_resumes_listening_after_the_timeout(
    local_app: _LocalApp, server: _BodyServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Without play_done the app listens again after the timeout and logs it."""
    caplog.set_level(logging.INFO)
    record_task = asyncio.create_task(local_app.stream.record_loop())
    try:
        body = await _connect_ready(server.url)
        local_app.audio_io.play(np.full(320, 0.1, dtype=np.float32))
        await body.receive_control("play_end")
        await body.send_frame(111)
        await asyncio.sleep(PLAY_DONE_TIMEOUT_S + 0.1)
        await body.send_frame(222)
        await _until(lambda: len(local_app.handler.received) == 1)
        await body.__aexit__()
    finally:
        local_app.stream._stop_event.set()
        await record_task

    assert [int(audio[0]) for _, audio in local_app.handler.received] == [222]
    assert "sent no play_done within" in caplog.text


@pytest.mark.asyncio
async def test_play_done_timeout_counts_from_expected_playback_end(
    local_app: _LocalApp, server: _BodyServer, caplog: pytest.LogCaptureFixture
) -> None:
    """A long answer sent all at once keeps the mic deaf until playback should end, then the timeout runs."""
    caplog.set_level(logging.INFO)
    answer_s = 1.0  # far longer than the patched play_done timeout
    record_task = asyncio.create_task(local_app.stream.record_loop())
    try:
        body = await _connect_ready(server.url)
        sent_at = time.monotonic()
        local_app.audio_io.play(np.full(int(answer_s * 16000), 0.1, dtype=np.float32))
        assert await body.receive() == {"type": "play_start"}
        started_by = time.monotonic()
        await body.receive_control("play_end")

        # The app sent play_start between sent_at and started_by, so its deadline
        # (expected playback end + timeout) lies between these two monotonic times.
        earliest_deadline = sent_at + answer_s + PLAY_DONE_TIMEOUT_S
        latest_deadline = started_by + answer_s + PLAY_DONE_TIMEOUT_S

        # Past play_end + timeout (the old, wrong deadline): still deaf, nothing logged.
        await asyncio.sleep(PLAY_DONE_TIMEOUT_S + 0.1)
        await body.send_frame(111)
        # Shortly before expected playback end + timeout: still deaf, nothing logged.
        await asyncio.sleep(earliest_deadline - 0.15 - time.monotonic())
        await body.send_frame(112)
        await asyncio.sleep(0.05)
        assert _current_body(local_app).awaiting_done
        assert "sent no play_done within" not in caplog.text

        # Past expected end + timeout with no play_done: listening again, timeout logged.
        await asyncio.sleep(latest_deadline + 0.1 - time.monotonic())
        assert not _current_body(local_app).awaiting_done
        await body.send_frame(222)
        await _until(lambda: len(local_app.handler.received) == 1)
        await body.__aexit__()
    finally:
        local_app.stream._stop_event.set()
        await record_task

    assert [int(audio[0]) for _, audio in local_app.handler.received] == [222]
    assert "sent no play_done within" in caplog.text


@pytest.mark.asyncio
async def test_listen_off_drops_frames_and_is_logged(
    local_app: _LocalApp, server: _BodyServer, caplog: pytest.LogCaptureFixture
) -> None:
    """Listen off drops mic frames even for the wake listener; each switch change is logged once."""
    caplog.set_level(logging.INFO)
    record_task = asyncio.create_task(local_app.stream.record_loop())
    try:
        body = await _connect_ready(server.url)
        await body.send_json({"type": "listen", "value": "off"})
        await body.send_json({"type": "listen", "value": "off"})
        await body.send_frame(111)
        await body.send_json({"type": "listen", "value": "on"})
        await body.send_frame(222)
        await _until(lambda: len(local_app.handler.received) == 1)
        await body.__aexit__()
    finally:
        local_app.stream._stop_event.set()
        await record_task

    assert [int(audio[0]) for _, audio in local_app.wake_frames] == [222]
    assert caplog.text.count("listen switch off") == 1
    assert caplog.text.count("listen switch on") == 1


@pytest.mark.asyncio
async def test_translation_toggle_triple_tap_flips_mode_and_syncs_on_connect(
    local_app: _LocalApp, server: _BodyServer
) -> None:
    """Connect syncs the current mode; each triple-tap request flips it in the handler."""
    local_app.stream._asyncio_loop = asyncio.get_running_loop()  # type: ignore[assignment]
    async with FakeBody(server.url) as body:
        await body.hello()
        assert await body.receive() == {"type": "translation_mode", "enabled": False, "trigger": "sync"}
        assert await body.receive_control("state") == {"type": "state", "value": "awake"}

        await body.send_json({"type": "translation_toggle", "trigger": "triple_tap"})
        await _until(lambda: local_app.handler.translation_enabled)
        await body.send_json({"type": "translation_toggle", "trigger": "triple_tap"})
        await _until(lambda: not local_app.handler.translation_enabled)

    assert local_app.handler.translation_toggles == ["triple_tap", "triple_tap"]


@pytest.mark.asyncio
async def test_translation_wait_shows_during_playback_and_clears_after_play_done(
    local_app: _LocalApp, server: _BodyServer
) -> None:
    """In translation mode, playback shows the muted-mic icon until play_done (D-08/D-30)."""
    local_app.handler.translation_enabled = True
    body = await _connect_ready(server.url)
    local_app.audio_io.play(np.full(320, 0.1, dtype=np.float32))
    assert await body.receive_control("translation_wait") == {
        "type": "translation_wait",
        "show": True,
        "reason": "speaking",
    }
    assert await body.receive_control("play_end") == {"type": "play_end"}
    await body.send_json({"type": "play_done"})
    assert await body.receive_control("translation_wait") == {"type": "translation_wait", "show": False}
    await body.__aexit__()


@pytest.mark.asyncio
async def test_barge_in_flush_ends_the_answer(local_app: _LocalApp, server: _BodyServer) -> None:
    """clear_audio_queue on the remote path sends play_end and no more audio of that answer."""
    body = await _connect_ready(server.url)
    local_app.audio_io.play(np.full(320, 0.1, dtype=np.float32))
    assert await body.receive() == {"type": "play_start"}
    local_app.stream.clear_audio_queue()
    messages = []
    while (message := await body.receive()) != {"type": "play_end"}:
        messages.append(message)
    await body.__aexit__()

    assert all(isinstance(message, bytes) for message in messages)


@pytest.mark.asyncio
async def test_disconnect_mid_answer_drops_the_rest_of_it(
    local_app: _LocalApp, server: _BodyServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a drop mid-answer, a reconnected body gets the next answer, not the tail of the old one."""
    answer_gap_s = 0.5  # long enough to reconnect inside one answer
    monkeypatch.setattr(remote_body_mod, "ANSWER_GAP_S", answer_gap_s)
    first = await _connect_ready(server.url)
    local_app.audio_io.play(np.full(320, 0.1, dtype=np.float32))
    assert await first.receive() == {"type": "play_start"}
    await first.__aexit__()

    second = await _connect_ready(server.url)
    local_app.audio_io.play(np.full(320, 0.2, dtype=np.float32))  # tail of the interrupted answer
    await asyncio.sleep(answer_gap_s * 2)
    local_app.audio_io.play(np.full(320, 0.3, dtype=np.float32))  # a new answer
    assert await second.receive() == {"type": "play_start"}
    frame = await second.receive()
    await second.__aexit__()

    assert isinstance(frame, bytes)
    assert np.frombuffer(frame, dtype=np.int16)[0] == round(0.3 * 32768)


@pytest.mark.asyncio
async def test_twenty_reconnects_leave_the_app_able_to_talk(
    local_app: _LocalApp, server: _BodyServer, caplog: pytest.LogCaptureFixture
) -> None:
    """N3: 20 connect/disconnect cycles (some mid-answer, some abrupt) and the next body still streams."""
    caplog.set_level(logging.INFO)
    record_task = asyncio.create_task(local_app.stream.record_loop())
    try:
        for cycle in range(20):
            body = await _connect_ready(server.url, name=f"cycle{cycle}")
            if cycle % 3 == 0:
                local_app.audio_io.play(np.full(320, 0.1, dtype=np.float32))
            if cycle % 2 == 0:
                await body.send_frame(cycle)
            assert body.ws is not None
            if cycle % 4 == 0:
                body.ws.transport.abort()  # abrupt drop, no close handshake
            else:
                await body.__aexit__()

        await asyncio.sleep(ANSWER_GAP_S * 2)
        local_app.handler.received.clear()
        last = await _connect_ready(server.url, name="last")
        await last.send_frame(4242)
        await _until(lambda: any(int(audio[0]) == 4242 for _, audio in local_app.handler.received))
        local_app.audio_io.play(np.full(320, 0.1, dtype=np.float32))
        assert await last.receive() == {"type": "play_start"}
        await last.__aexit__()
    finally:
        local_app.stream._stop_event.set()
        await record_task

    assert caplog.text.count("' connected.") == 21
    assert "Remote body connection failed" not in caplog.text


def test_body_route_needs_a_token() -> None:
    """/body is registered on the settings app only when REMOTE_BODY_TOKEN is set."""
    routes_by_token = {}
    for token in ("", TOKEN):
        app = FastAPI()
        stream = LocalStream(MagicMock(), EmptyRobot(), settings_app=app, audio_io=RemoteBodyAudioIO(token))  # type: ignore[arg-type]
        stream._init_settings_ui_if_needed()
        routes_by_token[token] = {getattr(route, "path", None) for route in app.routes}

    assert "/body" not in routes_by_token[""]
    assert "/body" in routes_by_token[TOKEN]
    assert "/rpc" in routes_by_token[""]


def test_robot_audio_path_registers_no_body_route() -> None:
    """The default robot audio path leaves /body closed."""
    app = FastAPI()
    stream = LocalStream(MagicMock(), EmptyRobot(), settings_app=app)  # type: ignore[arg-type]
    stream._init_settings_ui_if_needed()

    assert "/body" not in {getattr(route, "path", None) for route in app.routes}


# ----------------------------------------------------------------------
# play_rate: answer audio at the body's own rate
# ----------------------------------------------------------------------


def _sine(samples: int, rate: int, freq_hz: float = 440.0, amplitude: float = 10000.0) -> NDArray[np.int16]:
    return np.round(amplitude * np.sin(2 * np.pi * freq_hz * np.arange(samples) / rate)).astype(np.int16)


async def _play_answer(
    play_rate: object,
    outputs: list[tuple[int, NDArray[np.int16]]],
    play_highpass_hz: object = None,
) -> list[bytes]:
    """Connect a body with ``play_rate``, run play_loop over ``outputs`` and return the answer frames."""
    local = _LocalApp(_FakeHandler(outputs))
    with _BodyServer(local.app) as answer_server:
        body = await _connect_ready(answer_server.url, play_rate=play_rate, play_highpass_hz=play_highpass_hz)
        play_task = asyncio.create_task(local.stream.play_loop())
        try:
            return await body.receive_answer()
        finally:
            local.stream._stop_event.set()
            await play_task
            await body.__aexit__()


@pytest.mark.asyncio
async def test_play_rate_24000_gets_960_byte_frames_sample_exact() -> None:
    """A 24 kHz body gets 24 kHz model audio unresampled, in 960-byte (20 ms) frames."""
    rng = np.random.default_rng(7)
    chunks = [rng.integers(-20000, 20000, size, dtype=np.int16) for size in (1000, 37, 2400, 333)]
    frames = await _play_answer(24000, [(24000, chunk.reshape(1, -1)) for chunk in chunks])

    assert all(len(frame) == 960 for frame in frames)
    pcm = np.frombuffer(b"".join(frames), dtype=np.int16)
    expected = np.concatenate(chunks)
    assert len(frames) == -(-expected.size // 480)
    np.testing.assert_array_equal(pcm[: expected.size], expected)
    assert not pcm[expected.size :].any()


@pytest.mark.asyncio
async def test_hello_without_play_rate_keeps_16k_frames(caplog: pytest.LogCaptureFixture) -> None:
    """No play_rate (or null): 640-byte frames, 16 kHz audio unchanged, and the chosen rate is logged."""
    caplog.set_level(logging.INFO)
    audio = _sine(900, 16000)
    frames = await _play_answer(None, [(16000, audio.reshape(1, -1))])

    assert all(len(frame) == FRAME_BYTES for frame in frames)
    np.testing.assert_array_equal(np.frombuffer(b"".join(frames), dtype=np.int16)[:900], audio)
    assert "plays answer audio at 16000 Hz (640-byte frames)" in caplog.text


@pytest.mark.parametrize("play_rate", [16000, None])
@pytest.mark.asyncio
async def test_16k_body_gets_24k_model_audio_resampled(play_rate: object) -> None:
    """24 kHz model audio for a 16 kHz body is resampled once, seamlessly, to 2/3 of its length."""
    signal = _sine(24000, 24000, freq_hz=1000.0)
    chunks = np.split(signal, np.cumsum([480, 17, 1200, 960, 5, 3000, 2400])[:7])
    frames = await _play_answer(play_rate, [(24000, chunk.reshape(1, -1)) for chunk in chunks])

    assert all(len(frame) == FRAME_BYTES for frame in frames)
    pcm = np.frombuffer(b"".join(frames), dtype=np.int16)
    resampler = StreamingResampler(24000, 16000)
    whole = np.concatenate([resampler.process(signal), resampler.flush()])
    assert whole.size == 16000
    np.testing.assert_array_equal(pcm[:16000], whole)
    assert not pcm[16000:].any()


@pytest.mark.parametrize(("source_rate", "target_rate"), [(24000, 16000), (24000, 48000), (16000, 24000)])
def test_resampler_is_continuous_across_chunks(source_rate: int, target_rate: int) -> None:
    """A sine fed in many small chunks equals the one-shot result and stays on the ideal sine (no clicks)."""
    freq_hz = 1000.0
    signal = _sine(source_rate, source_rate, freq_hz=freq_hz)
    cuts = np.sort(np.random.default_rng(3).choice(np.arange(1, signal.size), 400, replace=False))

    resampler = StreamingResampler(source_rate, target_rate)
    whole = np.concatenate([resampler.process(signal), resampler.flush()])
    chunked = np.concatenate([resampler.process(chunk) for chunk in np.split(signal, cuts)] + [resampler.flush()])

    assert whole.size == chunked.size == target_rate  # one second in, one second out
    assert np.abs(whole.astype(np.int32) - chunked).max() <= 1
    ideal = 10000 * np.sin(2 * np.pi * freq_hz * np.arange(target_rate) / target_rate)
    middle = slice(200, target_rate - 200)  # away from the start and end of the stream
    assert np.abs(chunked[middle] - ideal[middle]).max() < 3.0


def test_resampler_removes_content_above_the_new_nyquist() -> None:
    """Downsampling to 16 kHz drops a 10 kHz tone instead of folding it back as a 6 kHz alias."""
    resampler = StreamingResampler(24000, 16000)
    out = np.concatenate([resampler.process(_sine(24000, 24000, freq_hz=10000.0)), resampler.flush()])

    assert np.sqrt(np.mean(out[200:-200].astype(np.float64) ** 2)) < 5.0


@pytest.mark.parametrize("play_rate", [44100, 24000.0, "24000", True, 0])
@pytest.mark.asyncio
async def test_unsupported_play_rate_is_closed_with_a_reason(server: _BodyServer, play_rate: object) -> None:
    """A play_rate that is not 16000, 24000 or 48000 (or not an integer) is refused with 1008."""
    async with FakeBody(server.url) as body:
        await body.send_json({"type": "hello", "token": TOKEN, "name": "fake", "version": 1, "play_rate": play_rate})
        code, reason = await body.wait_closed()

    assert code == 1008
    assert reason.startswith("unsupported play_rate")
    assert reason.endswith("use one of 16000, 24000, 48000")


@pytest.mark.asyncio
async def test_play_done_deadline_uses_the_body_play_rate(local_app: _LocalApp, server: _BodyServer) -> None:
    """1 s of 24 kHz audio is 1 s of playback for a 24 kHz body, not the 1.5 s the 16 kHz math would give."""
    answer_s = 1.0
    body = await _connect_ready(server.url, play_rate=24000)
    sent_at = time.monotonic()
    local_app.audio_io.play(np.full(int(answer_s * 24000), 0.1, dtype=np.float32), 24000)
    assert await body.receive() == {"type": "play_start"}
    started_by = time.monotonic()
    await body.receive_control("play_end")

    before_deadline = sent_at + answer_s + PLAY_DONE_TIMEOUT_S - 0.15
    await asyncio.sleep(before_deadline - time.monotonic())
    assert _current_body(local_app).awaiting_done
    await asyncio.sleep(started_by + answer_s + PLAY_DONE_TIMEOUT_S + 0.1 - time.monotonic())
    assert not _current_body(local_app).awaiting_done  # 16 kHz math would keep waiting another 0.5 s
    await body.__aexit__()


@pytest.mark.asyncio
async def test_replacing_body_gets_its_own_play_rate(local_app: _LocalApp, server: _BodyServer) -> None:
    """The rate is per connection: a 16 kHz body replacing a 24 kHz one gets 640-byte resampled frames."""
    first = await _connect_ready(server.url, name="first", play_rate=24000)
    local_app.audio_io.play(np.full(480, 0.1, dtype=np.float32), 24000)
    first_frames = await first.receive_answer()
    assert [len(frame) for frame in first_frames] == [960]

    second = await _connect_ready(server.url, name="second")
    await first.wait_closed()
    await asyncio.sleep(ANSWER_GAP_S * 2)
    local_app.audio_io.play(np.full(480, 0.1, dtype=np.float32), 24000)
    second_frames = await second.receive_answer()
    await second.__aexit__()

    assert [len(frame) for frame in second_frames] == [FRAME_BYTES]  # 480 samples at 24 kHz -> 320 at 16 kHz
    pcm = np.frombuffer(second_frames[0], dtype=np.int16)
    assert abs(int(pcm[160]) - round(0.1 * 32768)) <= 2  # steady level in the middle of the answer


@pytest.mark.asyncio
async def test_barge_in_drops_audio_still_inside_the_resampler(local_app: _LocalApp, server: _BodyServer) -> None:
    """A cut answer sends no flushed resampler tail after play_end."""
    body = await _connect_ready(server.url)
    local_app.audio_io.play(np.full(2400, 0.1, dtype=np.float32), 24000)
    assert await body.receive() == {"type": "play_start"}
    local_app.stream.clear_audio_queue()
    while await body.receive() != {"type": "play_end"}:
        pass
    await asyncio.sleep(ANSWER_GAP_S * 2)
    assert _current_body(local_app).resampler is None
    assert _current_body(local_app).outbox.empty()
    await body.__aexit__()


# ----------------------------------------------------------------------
# play_highpass_hz: keep bass the body's small speaker cannot play out of its answer audio
# ----------------------------------------------------------------------


def _level_db(audio: NDArray[np.int16], amplitude: float = 10000.0) -> float:
    """Return the RMS level of ``audio`` relative to a sine of ``amplitude``, in dB."""
    rms = np.sqrt(np.mean(audio.astype(np.float64) ** 2))
    return float(20 * np.log10(rms / (amplitude / np.sqrt(2))))


def _butterworth_highpass_db(freq_hz: float, cutoff_hz: float) -> float:
    """Return the ideal (analog) Butterworth high-pass gain of ``HIGHPASS_ORDER`` at ``freq_hz``."""
    ratio = (freq_hz / cutoff_hz) ** (2 * HIGHPASS_ORDER)
    return float(10 * np.log10(ratio / (1 + ratio)))


@pytest.mark.parametrize(
    ("freq_hz", "max_db", "min_db"), [(100.0, -10.0, -99.0), (250.0, -2.5, -3.5), (1000.0, 0.0, -0.5)]
)
def test_highpass_response_at_250_hz_and_24k(freq_hz: float, max_db: float, min_db: float) -> None:
    """At 250 Hz / 24 kHz: 100 Hz loses at least 10 dB, 250 Hz is the -3 dB point, 1 kHz passes within 0.5 dB."""
    highpass = StreamingHighpass(250.0, 24000)
    out = highpass.process(_sine(48000, 24000, freq_hz=freq_hz))
    level = _level_db(out[12000:])  # skip the first 0.5 s while the filter settles

    assert min_db <= level <= max_db
    assert abs(level - _butterworth_highpass_db(freq_hz, 250.0)) < 0.2  # 4th order: -31.8, -3.0, -0.0 dB


def test_highpass_is_continuous_across_chunks() -> None:
    """Random noise fed in random-size chunks gives exactly the samples of filtering it at once."""
    rng = np.random.default_rng(11)
    signal = rng.integers(-20000, 20000, 24000, dtype=np.int16)
    cuts = np.sort(rng.choice(np.arange(1, signal.size), 300, replace=False))

    whole = StreamingHighpass(250.0, 24000).process(signal)
    highpass = StreamingHighpass(250.0, 24000)
    chunked = np.concatenate([highpass.process(chunk) for chunk in np.split(signal, cuts)])

    np.testing.assert_array_equal(chunked, whole)


def test_highpass_clips_overshoot_instead_of_wrapping() -> None:
    """A full-scale square wave overshoots after filtering; the output saturates and keeps its sign."""
    square = np.where(np.sin(2 * np.pi * 50 * np.arange(4800) / 24000) >= 0, 32767, -32768).astype(np.int16)
    out = StreamingHighpass(250.0, 24000).process(square)

    assert out.max() == 32767 and out.min() == -32768
    rising = np.flatnonzero(np.diff(square.astype(np.int32)) > 0) + 1
    assert (out[rising] == 32767).all()  # a wrapped overshoot would land far negative


@pytest.mark.parametrize("play_highpass_hz", [None, 0])
@pytest.mark.asyncio
async def test_no_highpass_keeps_24k_answer_byte_identical(
    play_highpass_hz: object, caplog: pytest.LogCaptureFixture
) -> None:
    """Left out or 0: a 24 kHz body gets the model audio unchanged, sample for sample."""
    caplog.set_level(logging.INFO)
    rng = np.random.default_rng(5)
    chunks = [rng.integers(-32768, 32767, size, dtype=np.int16) for size in (1000, 37, 2400, 333)]
    frames = await _play_answer(24000, [(24000, chunk.reshape(1, -1)) for chunk in chunks], play_highpass_hz)

    pcm = np.frombuffer(b"".join(frames), dtype=np.int16)
    expected = np.concatenate(chunks)
    np.testing.assert_array_equal(pcm[: expected.size], expected)
    assert not pcm[expected.size :].any()
    assert "plays answer audio at 24000 Hz (960-byte frames), no high-pass." in caplog.text


@pytest.mark.parametrize("play_highpass_hz", [250, 250.0, 250.5])
@pytest.mark.asyncio
async def test_24k_body_gets_highpassed_answer(play_highpass_hz: float, caplog: pytest.LogCaptureFixture) -> None:
    """A 24 kHz body naming a cutoff gets the answer high-passed seamlessly across model chunks."""
    caplog.set_level(logging.INFO)
    signal = _sine(24000, 24000, freq_hz=100.0) + _sine(24000, 24000, freq_hz=1000.0, amplitude=5000.0)
    chunks = np.split(signal, np.cumsum([480, 17, 1200, 960, 5, 3000, 2400]))
    frames = await _play_answer(24000, [(24000, chunk.reshape(1, -1)) for chunk in chunks], play_highpass_hz)

    assert all(len(frame) == 960 for frame in frames)
    pcm = np.frombuffer(b"".join(frames), dtype=np.int16)
    expected = StreamingHighpass(play_highpass_hz, 24000).process(signal)
    np.testing.assert_array_equal(pcm[: signal.size], expected)
    assert not pcm[signal.size :].any()
    assert f"(960-byte frames), high-pass at {play_highpass_hz:g} Hz." in caplog.text


@pytest.mark.asyncio
async def test_16k_body_gets_24k_audio_resampled_then_highpassed() -> None:
    """Resampling and high-pass combine: 24 kHz model audio is resampled to 16 kHz, then filtered at 16 kHz."""
    signal = _sine(24000, 24000, freq_hz=100.0) + _sine(24000, 24000, freq_hz=1000.0, amplitude=5000.0)
    chunks = np.split(signal, np.cumsum([480, 17, 1200, 960, 5, 3000, 2400]))
    frames = await _play_answer(16000, [(24000, chunk.reshape(1, -1)) for chunk in chunks], 250)

    assert all(len(frame) == FRAME_BYTES for frame in frames)
    pcm = np.frombuffer(b"".join(frames), dtype=np.int16)
    resampler = StreamingResampler(24000, 16000)
    resampled = np.concatenate([resampler.process(signal), resampler.flush()])
    np.testing.assert_array_equal(pcm[:16000], StreamingHighpass(250.0, 16000).process(resampled))
    assert not pcm[16000:].any()
    # The 100 Hz part is gone: what is left is the 1 kHz tone (-6 dB re 10000) within half a dB.
    assert abs(_level_db(pcm[8000 : 16000 - 200]) - 20 * np.log10(0.5)) < 0.5


@pytest.mark.parametrize(
    "play_highpass_hz", ["250", True, -250, 10, 19.9, 2001, 1e9, float("nan"), float("inf"), [250]]
)
@pytest.mark.asyncio
async def test_unsupported_play_highpass_hz_is_closed_with_a_reason(
    server: _BodyServer, play_highpass_hz: object
) -> None:
    """A cutoff that is not a number, not 0 and not within 20..2000 Hz is refused with 1008."""
    async with FakeBody(server.url) as body:
        await body.hello(play_rate=24000, play_highpass_hz=play_highpass_hz)
        code, reason = await body.wait_closed()

    assert code == 1008
    assert reason.startswith("unsupported play_highpass_hz")
    assert reason.endswith("use 0 (no filter) or 20 to 2000")


@pytest.mark.asyncio
async def test_highpass_state_resets_at_each_play_start(local_app: _LocalApp, server: _BodyServer) -> None:
    """A second answer is filtered from a clean state, as if it were the first."""
    body = await _connect_ready(server.url, play_rate=24000, play_highpass_hz=250)
    answer = np.full(960, 0.3, dtype=np.float32)
    expected = StreamingHighpass(250.0, 24000).process(np.full(960, round(0.3 * 32768), dtype=np.int16))
    for _ in range(2):
        local_app.audio_io.play(answer, 24000)
        pcm = np.frombuffer(b"".join(await body.receive_answer()), dtype=np.int16)
        np.testing.assert_array_equal(pcm, expected)
        await asyncio.sleep(ANSWER_GAP_S * 2)
    await body.__aexit__()


@pytest.mark.asyncio
async def test_barge_in_drops_the_highpass_state(local_app: _LocalApp, server: _BodyServer) -> None:
    """A cut answer leaves nothing of itself inside the high-pass for the next answer."""
    body = await _connect_ready(server.url, play_rate=24000, play_highpass_hz=250)
    local_app.audio_io.play(np.full(2400, 0.3, dtype=np.float32), 24000)
    assert await body.receive() == {"type": "play_start"}
    local_app.stream.clear_audio_queue()
    while await body.receive() != {"type": "play_end"}:
        pass
    assert _current_body(local_app).highpass._state == [[0.0, 0.0]] * (HIGHPASS_ORDER // 2)
    await body.__aexit__()


@pytest.mark.asyncio
async def test_replacing_body_gets_its_own_highpass(local_app: _LocalApp, server: _BodyServer) -> None:
    """The cutoff is per connection: a body without one, replacing a filtered body, gets steady DC unfiltered."""
    level = round(0.1 * 32768)
    first = await _connect_ready(server.url, name="first", play_rate=24000, play_highpass_hz=250)
    local_app.audio_io.play(np.full(480, 0.1, dtype=np.float32), 24000)
    first_pcm = np.frombuffer((await first.receive_answer())[0], dtype=np.int16)
    assert abs(int(first_pcm[-1])) < level // 2  # the high-pass is draining the DC away

    second = await _connect_ready(server.url, name="second", play_rate=24000)
    await first.wait_closed()
    await asyncio.sleep(ANSWER_GAP_S * 2)
    local_app.audio_io.play(np.full(480, 0.1, dtype=np.float32), 24000)
    second_frames = await second.receive_answer()
    await second.__aexit__()

    assert _current_body(local_app).highpass is None
    np.testing.assert_array_equal(np.frombuffer(second_frames[0], dtype=np.int16), np.full(480, level))


# ----------------------------------------------------------------------
# Level diagnostics: per-answer level numbers and our own clip counts
# ----------------------------------------------------------------------


def _chunks_24k(seed: int) -> list[NDArray[np.int16]]:
    rng = np.random.default_rng(seed)
    return [rng.integers(-32768, 32767, size, dtype=np.int16, endpoint=True) for size in (1000, 37, 2400, 333)]


@pytest.mark.parametrize("play_highpass_hz", [None, 250])
@pytest.mark.asyncio
async def test_full_scale_answer_at_matching_rate_is_sent_byte_exact(play_highpass_hz: object) -> None:
    """Full-range audio at the body's rate is sent as is, or exactly as the high-pass outputs it."""
    chunks = _chunks_24k(21)
    signal = np.concatenate(chunks)
    frames = await _play_answer(24000, [(24000, chunk.reshape(1, -1)) for chunk in chunks], play_highpass_hz)

    expected = signal if play_highpass_hz is None else StreamingHighpass(250.0, 24000).process(signal)
    np.testing.assert_array_equal(np.frombuffer(b"".join(frames), dtype=np.int16)[: signal.size], expected)


def test_round_to_int16_counts_only_samples_the_clip_changed() -> None:
    """Values that round into range are not counted, even at full scale; values past it are."""
    values = np.array([0.0, 32767.0, 32767.4, 32767.6, 40000.0, -32768.0, -32768.4, -32768.6, -50000.0])
    pcm, clipped = _round_to_int16(values)

    assert clipped == 4
    assert pcm.tolist() == [0, 32767, 32767, 32767, 32767, -32768, -32768, -32768, -32768]


def test_filters_count_their_own_clipping() -> None:
    """A full-scale square wave overshoots in both filters; a quiet sine never clips."""
    square = np.where(np.sin(2 * np.pi * 50 * np.arange(4800) / 24000) >= 0, 32767, -32768).astype(np.int16)
    quiet = _sine(4800, 24000)
    for make in (lambda: StreamingHighpass(250.0, 24000), lambda: StreamingResampler(24000, 16000)):
        loud_filter, quiet_filter = make(), make()
        loud_filter.process(square)
        quiet_filter.process(quiet)
        assert loud_filter.take_clipped_samples() > 0
        assert loud_filter.take_clipped_samples() == 0  # taking the count starts it again
        assert quiet_filter.take_clipped_samples() == 0


def _levels_line(caplog: pytest.LogCaptureFixture) -> str:
    lines = [r.getMessage() for r in caplog.records if "answer levels:" in r.getMessage()]
    assert len(lines) == 1
    assert next(r for r in caplog.records if "answer levels:" in r.getMessage()).levelno == logging.INFO
    return lines[0]


@pytest.mark.asyncio
async def test_answer_levels_are_logged_with_known_full_scale_counts(caplog: pytest.LogCaptureFixture) -> None:
    """A synthetic answer with known full-scale samples logs exact peak, RMS and near-full-scale counts."""
    caplog.set_level(logging.INFO)
    answer = np.full(4000, 1000, dtype=np.int16)
    answer[100:110] = 32767
    answer[200:205] = -32768
    answer[300:303] = 32000  # counts: the threshold is |x| >= 32000
    answer[400:402] = -31999  # does not count
    frames = await _play_answer(24000, [(24000, answer[:1500].reshape(1, -1)), (24000, answer[1500:].reshape(1, -1))])

    np.testing.assert_array_equal(np.frombuffer(b"".join(frames), dtype=np.int16)[:4000], answer)
    rms = np.sqrt(np.mean(answer.astype(np.float64) ** 2))
    assert _levels_line(caplog) == (
        "Remote body 'fake' answer levels: 0.17 s sent, peak 32768 (0.0 dBFS), "
        f"RMS {20 * np.log10(rms / 32768):.1f} dBFS, 18 samples (0.45%) at |x| >= 32000, "
        "0 clipped by our processing; model audio peak 32768 (0.0 dBFS), 18 of 4000 samples at |x| >= 32000."
    )


@pytest.mark.asyncio
async def test_answer_levels_count_resampler_clipping(caplog: pytest.LogCaptureFixture) -> None:
    """Our own clipping is counted where it happens; the model numbers stay those of the audio as received."""
    caplog.set_level(logging.INFO)
    square = np.where(np.sin(2 * np.pi * 50 * np.arange(4800) / 24000) >= 0, 32767, -32768).astype(np.int16)
    await _play_answer(16000, [(24000, square.reshape(1, -1))])
    resampler = StreamingResampler(24000, 16000)
    resampler.process(square)
    resampler.flush()
    expected_clipped = resampler.take_clipped_samples()
    assert expected_clipped > 0
    line = _levels_line(caplog)
    assert f", {expected_clipped} clipped by our processing;" in line
    assert "model audio peak 32768 (0.0 dBFS), 4800 of 4800 samples at |x| >= 32000." in line
