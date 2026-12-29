"""Offline stand-in for the model.

It does real voice activity detection on the incoming audio, so turn taking and
barge-in behave as in production. The words are scripted: it does not recognise speech.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from itertools import count

from ..audio import rms
from ..audiosocket import FRAME_BYTES, FRAME_MS
from .base import (
    BrainEvent,
    SpeechStarted,
    SpeechStopped,
    TextDelta,
    TextDone,
    ToolCall,
    UserTranscript,
)


@dataclass(frozen=True)
class Turn:
    heard: str
    reply: str = ""
    search: str = ""  # look this up in the catalog and answer from the result
    end: bool = False  # hang up after the reply


DEMO_SCRIPT = (
    Turn(
        "What are your opening hours?",
        "We are open Monday to Saturday, from nine to six. Repairs usually take two working days. "
        "Delivery is free for orders over one hundred euros.",
    ),
    Turn("And how much is the gravel bike?", search="gravel bike"),
    Turn("Great, thanks and goodbye!", "Thank you for calling. Have a nice day!"),
)


class ScriptedBrain:
    SPEECH_RMS = 500
    START_MS = 60
    STOP_MS = 500

    def __init__(self, script: Sequence[Turn] = DEMO_SCRIPT, token_delay: float = 0.02) -> None:
        self._script = list(script)
        self._token_delay = token_delay
        self._events: asyncio.Queue[BrainEvent | None] = asyncio.Queue()
        self._ids = count(1)
        self._reply: asyncio.Task[None] | None = None
        self._pending = b""
        self._speaking = False
        self._loud_ms = self._quiet_ms = 0

    async def connect(self, instructions: str, greeting: str) -> None:
        pass

    async def send_audio(self, pcm_8k: bytes) -> None:
        self._pending += pcm_8k
        while len(self._pending) >= FRAME_BYTES:
            frame, self._pending = self._pending[:FRAME_BYTES], self._pending[FRAME_BYTES:]
            self._detect(rms(frame) > self.SPEECH_RMS)

    def _detect(self, loud: bool) -> None:
        self._loud_ms = self._loud_ms + FRAME_MS if loud else 0
        self._quiet_ms = 0 if loud else self._quiet_ms + FRAME_MS
        if not self._speaking and self._loud_ms >= self.START_MS:
            self._speaking = True
            if self._reply:
                self._reply.cancel()
            self._events.put_nowait(SpeechStarted())
        elif self._speaking and self._quiet_ms >= self.STOP_MS:
            self._speaking = False
            self._events.put_nowait(SpeechStopped())
            self._next_turn()

    def _next_turn(self) -> None:
        turn = self._script.pop(0) if self._script else Turn("...", "Could you say that again?")
        self._events.put_nowait(UserTranscript(turn.heard))
        if turn.search:
            arguments = json.dumps({"query": turn.search})
            self._events.put_nowait(
                ToolCall(f"tool-{next(self._ids)}", "search_catalog", arguments)
            )
        else:
            self._reply = asyncio.create_task(self._stream(turn.reply, turn.end))

    async def send_tool_result(self, call_id: str, output: str) -> None:
        results = json.loads(output).get("results")
        text = "Sorry, I could not find that."
        if results:
            item = results[0]
            text = f"The {item['name']} costs {item['price_eur']} euros. "
            text += "It is in stock." if item["stock"] else "It is not in stock right now."
        self._reply = asyncio.create_task(self._stream(text))

    async def _stream(self, text: str, end: bool = False) -> None:
        response_id = f"response-{next(self._ids)}"
        for word in text.split(" "):
            await asyncio.sleep(self._token_delay)
            self._events.put_nowait(TextDelta(response_id, word + " "))
        self._events.put_nowait(TextDone(response_id))
        if end:
            self._events.put_nowait(ToolCall(f"tool-{next(self._ids)}", "end_call", "{}"))

    async def events(self) -> AsyncIterator[BrainEvent]:
        while (event := await self._events.get()) is not None:
            yield event

    async def close(self) -> None:
        if self._reply:
            self._reply.cancel()
        self._events.put_nowait(None)
