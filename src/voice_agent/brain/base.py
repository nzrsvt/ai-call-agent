"""What a call needs from the thing that listens and decides what to say."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class SpeechStarted:
    """The caller began to talk."""


@dataclass(frozen=True)
class SpeechStopped:
    """The caller finished a phrase."""


@dataclass(frozen=True)
class UserTranscript:
    text: str


@dataclass(frozen=True)
class TextDelta:
    response_id: str
    text: str


@dataclass(frozen=True)
class TextDone:
    response_id: str


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: str


BrainEvent = SpeechStarted | SpeechStopped | UserTranscript | TextDelta | TextDone | ToolCall


class Brain(Protocol):
    async def connect(self, instructions: str, greeting: str) -> None: ...

    async def send_audio(self, pcm_8k: bytes) -> None: ...

    async def send_tool_result(self, call_id: str, output: str) -> None: ...

    def events(self) -> AsyncIterator[BrainEvent]: ...

    async def close(self) -> None: ...
