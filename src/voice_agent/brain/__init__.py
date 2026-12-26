from ..catalog import TOOL
from ..config import Settings
from .base import Brain
from .openai_realtime import OpenAIRealtimeBrain
from .scripted import ScriptedBrain


def create_brain(settings: Settings) -> Brain:
    if settings.brain == "openai":
        return OpenAIRealtimeBrain(settings.openai_api_key, settings.realtime_model, [TOOL])
    return ScriptedBrain()


__all__ = ["Brain", "create_brain"]
