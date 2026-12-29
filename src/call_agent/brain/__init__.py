from typing import Any

from ..catalog import TOOL
from ..config import Settings
from .base import Brain
from .openai_realtime import OpenAIRealtimeBrain
from .people import PEOPLE
from .scripted import DEMO_SCRIPT, ScriptedBrain

END_CALL: dict[str, Any] = {
    "type": "function",
    "name": "end_call",
    "description": "Say goodbye and hang up.",
    "parameters": {
        "type": "object",
        "properties": {
            "goodbye": {
                "type": "string",
                "description": "Your last words, for example what was agreed and a goodbye. "
                "They are spoken for you, so do not say them separately.",
            }
        },
        "required": ["goodbye"],
        "additionalProperties": False,
    },
}


def create_brain(settings: Settings, number: str | None = None) -> Brain:
    """`number` is who is being called. The offline model only uses it to pick a script."""
    if settings.brain == "openai":
        return OpenAIRealtimeBrain(
            settings.openai_api_key, settings.realtime_model, [TOOL, END_CALL]
        )
    person = PEOPLE.get(number or "")
    return ScriptedBrain(person.turns if person else DEMO_SCRIPT)


__all__ = ["Brain", "create_brain"]
