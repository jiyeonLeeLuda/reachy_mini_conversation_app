import logging
from typing import Any

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies


logger = logging.getLogger(__name__)


class ToggleTranslationMode(Tool):
    """Turn the real-time translation mode on or off."""

    name = "toggle_translation_mode"
    description = (
        "Use when the user asks to start or stop translation mode, in any natural phrasing "
        "(e.g. '번역 모드 켜줘', '이제 번역해줘', '통역 모드로 바꿔줘', '번역 그만해줘', "
        "'turn on translation mode'). You CAN turn translation mode on and off with this tool; "
        "never say you cannot. Call it immediately without a spoken preamble. "
        "enabled=true starts translation mode, enabled=false stops it."
    )
    # The session restarts on toggle, so no spoken follow-up in the old session.
    needs_response = False
    parameters_schema = {
        "type": "object",
        "properties": {
            "enabled": {
                "type": "boolean",
                "description": "true to start translation mode, false to stop it",
            },
        },
        "required": ["enabled"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        """Schedule the translation-mode toggle via the handler callback."""
        enabled = kwargs.get("enabled")
        if not isinstance(enabled, bool):
            return {"error": "enabled must be a boolean"}
        if deps.toggle_translation_mode is None:
            return {"error": "toggle_translation_mode is unavailable in this runtime"}

        logger.info("Tool call: toggle_translation_mode enabled=%s", enabled)
        try:
            return deps.toggle_translation_mode(enabled)
        except Exception as e:
            logger.error("toggle_translation_mode failed: %s", e)
            return {"error": f"toggle_translation_mode failed: {type(e).__name__}: {e}"}
