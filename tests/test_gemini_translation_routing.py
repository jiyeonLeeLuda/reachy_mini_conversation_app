"""Tests for translation routing: output-language direction + audio buffering.

SDD 3-1-2 / 4-1-2. Caption turns drop the generated audio and send
progressive ``translation_caption`` updates; speech turns flush the held
audio first and also send English captions (D-36). No utterance text is
emitted as transcript content (D-24).
"""

from __future__ import annotations
import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest

from reachy_mini_conversation_app.streaming import AdditionalOutputs
from reachy_mini_conversation_app.gemini_realtime import GeminiRealtimeHandler
from reachy_mini_conversation_app.tools.core_tools import ToolDependencies


def _make_handler() -> GeminiRealtimeHandler:
    deps = ToolDependencies(reachy_mini=MagicMock(), movement_manager=MagicMock())
    handler = GeminiRealtimeHandler(deps)
    handler.set_translation_mode(True)
    return handler


class _FakeTranscription:
    def __init__(self, text: str) -> None:
        self.text = text
        self.finished = None
        self.language_code = None


class _FakeServerContent:
    def __init__(
        self,
        input_transcription: _FakeTranscription | None = None,
        output_transcription: _FakeTranscription | None = None,
        interrupted: bool | None = None,
        turn_complete: bool | None = None,
    ) -> None:
        self.input_transcription = input_transcription
        self.output_transcription = output_transcription
        self.interrupted = interrupted
        self.turn_complete = turn_complete


class _FakeMessage:
    def __init__(
        self,
        data: bytes | None = None,
        server_content: _FakeServerContent | None = None,
    ) -> None:
        self.data = data
        self.server_content = server_content
        self.tool_call = None


def _drain(handler: GeminiRealtimeHandler) -> list[Any]:
    items = []
    while not handler.output_queue.empty():
        items.append(handler.output_queue.get_nowait())
    return items


def _captions(items: list[Any]) -> list[dict[str, Any]]:
    return [
        item.args[0]["content"]
        for item in items
        if isinstance(item, AdditionalOutputs) and item.args[0].get("role") == "translation_caption"
    ]


def _audio(items: list[Any]) -> list[Any]:
    return [item for item in items if isinstance(item, tuple)]


@pytest.mark.asyncio
async def test_caption_turn_drops_audio_and_sends_progressive_captions() -> None:
    handler = _make_handler()
    await handler._process_message(_FakeMessage(data=b"\x01\x00" * 100))
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("여기 근처에 ")))
    )
    await handler._process_message(_FakeMessage(data=b"\x02\x00" * 100))
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("괜찮은 식당")))
    )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))

    items = _drain(handler)
    assert _audio(items) == []
    captions = _captions(items)
    assert [c["seq"] for c in captions] == [0, 1, 2]
    assert captions[0]["text"] == "여기 근처에"
    assert captions[-1]["text"] == "여기 근처에 괜찮은 식당"
    assert captions[-1]["is_final"] is True
    assert len({c["turn_id"] for c in captions}) == 1


@pytest.mark.asyncio
async def test_speech_turn_flushes_buffered_audio_first_and_sends_captions() -> None:
    # D-36: speech turns show the English caption while the audio plays.
    handler = _make_handler()
    await handler._process_message(_FakeMessage(data=b"\x01\x00" * 100))
    assert handler.output_queue.empty()  # held until classification
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("Could you ")))
    )
    await handler._process_message(_FakeMessage(data=b"\x02\x00" * 50))
    await handler._process_message(
        _FakeMessage(
            server_content=_FakeServerContent(
                output_transcription=_FakeTranscription("recommend a restaurant?")
            )
        )
    )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))

    items = _drain(handler)
    audio = _audio(items)
    assert [frame.size for _rate, frame in audio] == [100, 50]
    captions = _captions(items)
    assert [c["seq"] for c in captions] == [0, 1, 2]
    assert captions[0]["text"] == "Could you"
    assert captions[-1]["text"] == "Could you recommend a restaurant?"
    assert captions[-1]["is_final"] is True
    assert len({c["turn_id"] for c in captions}) == 1


@pytest.mark.asyncio
async def test_short_utterance_without_input_transcription_routes_by_output() -> None:
    handler = _make_handler()
    await handler._process_message(_FakeMessage(data=b"\x01\x00" * 10))
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("Yes.")))
    )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))
    items = _drain(handler)
    assert len(_audio(items)) == 1
    assert _captions(items)[-1]["text"] == "Yes."  # D-36 caption on speech turn


@pytest.mark.asyncio
async def test_ambiguous_output_keeps_previous_direction() -> None:
    handler = _make_handler()
    # First turn: caption.
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("안녕하세요")))
    )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))
    _drain(handler)
    # Second turn: digits only, never classifiable -> previous direction.
    await handler._process_message(_FakeMessage(data=b"\x01\x00" * 10))
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("123")))
    )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))
    items = _drain(handler)
    assert _audio(items) == []
    assert _captions(items)[-1]["text"] == "123"


@pytest.mark.asyncio
async def test_no_transcript_content_emitted_in_translation_mode() -> None:
    handler = _make_handler()
    observed: list[tuple[str, str, bool]] = []
    handler.set_transcript_observer(lambda role, text, final: observed.append((role, text, final)))
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(input_transcription=_FakeTranscription("Hello there")))
    )
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("안녕하세요")))
    )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))
    assert observed == []
    roles = [
        item.args[0].get("role") for item in _drain(handler) if isinstance(item, AdditionalOutputs)
    ]
    assert roles == ["translation_caption", "translation_caption"]


@pytest.mark.asyncio
async def test_silence_marker_turn_plays_nothing_and_shows_nothing() -> None:
    handler = _make_handler()
    await handler._process_message(_FakeMessage(data=b"\x01\x00" * 10))
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("<no speech>")))
    )
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("{pause}")))
    )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))
    assert _drain(handler) == []


@pytest.mark.asyncio
async def test_split_silence_marker_before_korean_caption_drops_audio() -> None:
    # Real-device regression (2026-12-18): the marker arrives split as
    # "<no" first; classifying that chunk routed the turn to speech,
    # played the Korean audio, and showed a caption starting with "<no".
    handler = _make_handler()
    await handler._process_message(_FakeMessage(data=b"\x01\x00" * 100))
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("<no")))
    )
    assert handler.output_queue.empty()  # partial marker: not classified yet
    await handler._process_message(
        _FakeMessage(
            server_content=_FakeServerContent(
                output_transcription=_FakeTranscription(" speech>안녕하세요")
            )
        )
    )
    await handler._process_message(_FakeMessage(data=b"\x02\x00" * 100))
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))

    items = _drain(handler)
    assert _audio(items) == []
    captions = _captions(items)
    assert [c["text"] for c in captions] == ["안녕하세요", "안녕하세요"]
    assert captions[-1]["is_final"] is True


@pytest.mark.asyncio
async def test_split_silence_marker_only_turn_plays_nothing() -> None:
    handler = _make_handler()
    await handler._process_message(_FakeMessage(data=b"\x01\x00" * 100))
    for chunk in ("<no", " speech>", "{pause}"):
        await handler._process_message(
            _FakeMessage(
                server_content=_FakeServerContent(output_transcription=_FakeTranscription(chunk))
            )
        )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))
    assert _drain(handler) == []


@pytest.mark.asyncio
async def test_turn_state_resets_between_turns() -> None:
    handler = _make_handler()
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("안녕하세요")))
    )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))
    first = _captions(_drain(handler))
    await handler._process_message(_FakeMessage(data=b"\x01\x00" * 10))
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("Hello")))
    )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))
    items = _drain(handler)
    assert len(_audio(items)) == 1
    assert first[0]["seq"] == 0
    second = _captions(items)  # D-36: speech turn captions restart seq at 0
    assert [c["seq"] for c in second] == [0, 1]
    assert second[-1]["text"] == "Hello"
    assert second[0]["turn_id"] != first[0]["turn_id"]


def test_translation_mode_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRANSLATION_MODE", raising=False)
    deps = ToolDependencies(reachy_mini=MagicMock(), movement_manager=MagicMock())
    handler = GeminiRealtimeHandler(deps)
    assert handler._translation_mode_enabled() is False
    handler.set_translation_mode(True)
    assert handler._translation_mode_enabled() is True
    # Keep the event loop import referenced for async tests above.
    assert asyncio is not None


def test_translation_command_fixed_phrases_only() -> None:
    from reachy_mini_conversation_app.gemini_realtime import translation_command

    assert translation_command("번역 모드 켜줘") is True
    assert translation_command("번역모드 꺼줘.") is False
    assert translation_command("번역 모드 켜줘요") is None
    assert translation_command("turn on translation mode") is None


@pytest.mark.asyncio
async def test_toggle_translation_mode_switches_profile_and_notifies(monkeypatch: pytest.MonkeyPatch) -> None:
    from reachy_mini_conversation_app import gemini_realtime
    from reachy_mini_conversation_app.config import config

    monkeypatch.delenv("TRANSLATION_MODE", raising=False)
    monkeypatch.setattr(config, "REACHY_MINI_CUSTOM_PROFILE", "deskmate_ko_voice", raising=False)
    deps = ToolDependencies(reachy_mini=MagicMock(), movement_manager=MagicMock())
    handler = GeminiRealtimeHandler(deps)
    restarted: list[bool] = []

    async def fake_restart() -> None:
        restarted.append(True)

    handler._client = MagicMock()  # type: ignore[assignment]
    handler._restart_session = fake_restart  # type: ignore[method-assign]
    # set_custom_profile writes through to config; keep the test hermetic.
    profiles: list[str | None] = []
    monkeypatch.setattr(gemini_realtime, "set_custom_profile", profiles.append)

    assert await handler.toggle_translation_mode(True) is True
    assert handler.translation_mode_enabled() is True
    assert profiles == ["translation"]
    items = _drain(handler)
    assert items[0].args[0] == {
        "role": "translation_mode",
        "content": {"enabled": True, "trigger": "voice"},
    }
    assert await handler.toggle_translation_mode(True) is False  # already on

    assert await handler.toggle_translation_mode(False) is True
    assert handler.translation_mode_enabled() is False
    assert profiles == ["translation", "deskmate_ko_voice"]
    items = _drain(handler)
    assert items[0].args[0]["content"] == {
        "enabled": False,
        "trigger": "voice",
        "session_action": "close",
    }
    assert restarted == [True, True]  # session closed/reconnected each toggle


@pytest.mark.asyncio
async def test_off_phrase_turn_is_suppressed_and_schedules_toggle() -> None:
    handler = _make_handler()
    scheduled: list[bool] = []
    handler._schedule_translation_toggle = scheduled.append  # type: ignore[method-assign]
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(input_transcription=_FakeTranscription("번역 모드 꺼줘")))
    )
    await handler._process_message(_FakeMessage(data=b"\x01\x00" * 10))
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(output_transcription=_FakeTranscription("Turn off translation mode")))
    )
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))
    assert _drain(handler) == []  # no audio, no caption for the command itself
    assert scheduled == [False]


@pytest.mark.asyncio
async def test_on_phrase_turn_is_suppressed_when_mode_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRANSLATION_MODE", raising=False)
    deps = ToolDependencies(reachy_mini=MagicMock(), movement_manager=MagicMock())
    handler = GeminiRealtimeHandler(deps)
    scheduled: list[bool] = []
    handler._schedule_translation_toggle = scheduled.append  # type: ignore[method-assign]
    await handler._process_message(
        _FakeMessage(server_content=_FakeServerContent(input_transcription=_FakeTranscription("번역 모드 켜줘")))
    )
    await handler._process_message(_FakeMessage(data=b"\x01\x00" * 10))
    await handler._process_message(_FakeMessage(server_content=_FakeServerContent(turn_complete=True)))
    assert _drain(handler) == []
    assert scheduled == [True]


@pytest.mark.asyncio
async def test_toggle_tool_schedules_toggle_without_blocking() -> None:
    # General-profile model tool: deps callback schedules, returns at once.
    from reachy_mini_conversation_app.tools.toggle_translation_mode import ToggleTranslationMode

    handler = _make_handler()
    handler.set_translation_mode(False)
    scheduled: list[tuple[bool, str]] = []
    handler._schedule_translation_toggle = (  # type: ignore[method-assign]
        lambda enabled, *, trigger="voice": scheduled.append((enabled, trigger))
    )
    result = await ToggleTranslationMode()(handler.deps, enabled=True)
    assert result == {"status": "translation_mode_on"}
    assert scheduled == [(True, "tool")]

    result = await ToggleTranslationMode()(handler.deps, enabled="yes")  # type: ignore[arg-type]
    assert "error" in result
