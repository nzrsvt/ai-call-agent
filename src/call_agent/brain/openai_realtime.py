"""OpenAI Realtime over WebSocket: audio in, text out."""

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from ..audio import Resampler
from ..audiosocket import SAMPLE_RATE
from .base import (
    BrainEvent,
    SpeechStarted,
    SpeechStopped,
    TextDelta,
    TextDone,
    ToolCall,
    UserTranscript,
)

log = logging.getLogger(__name__)
REALTIME_RATE = 24000


def parse_event(data: dict[str, Any]) -> BrainEvent | None:
    match data.get("type"):
        case "input_audio_buffer.speech_started":
            return SpeechStarted()
        case "input_audio_buffer.speech_stopped":
            return SpeechStopped()
        case "conversation.item.input_audio_transcription.completed":
            return UserTranscript(data.get("transcript", "").strip())
        case "conversation.item.input_audio_transcription.failed":
            return UserTranscript("")
        case "response.output_text.delta":
            return TextDelta(data["response_id"], data["delta"])
        case "response.output_text.done":
            return TextDone(data["response_id"])
        case "response.function_call_arguments.done":
            return ToolCall(data["call_id"], data["name"], data["arguments"])
        case "error":
            log.error("Realtime error: %s", data.get("error"))
    return None


class OpenAIRealtimeBrain:
    def __init__(
        self,
        api_key: str,
        model: str,
        tools: list[dict[str, Any]],
        url: str = "wss://api.openai.com/v1/realtime",
    ) -> None:
        self._url = f"{url}?model={model}"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._tools = tools
        self._ws: ClientConnection | None = None
        self._up = Resampler(SAMPLE_RATE, REALTIME_RATE)

    async def connect(self, instructions: str, greeting: str) -> None:
        self._ws = await connect(self._url, additional_headers=self._headers, open_timeout=10)
        try:
            await self._configure(instructions, greeting)
        except BaseException:
            await self.close()
            raise

    async def _configure(self, instructions: str, greeting: str) -> None:
        await self._send(
            type="session.update",
            session={
                "type": "realtime",
                "output_modalities": ["text"],
                "instructions": instructions,
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": REALTIME_RATE},
                        "transcription": {"model": "gpt-4o-mini-transcribe"},
                        "turn_detection": {
                            "type": "server_vad",
                            "threshold": 0.6,
                            "prefix_padding_ms": 300,
                            "silence_duration_ms": 500,
                            "create_response": True,
                            "interrupt_response": True,
                        },
                    }
                },
                "tools": self._tools,
                "tool_choice": "auto",
            },
        )
        assert self._ws is not None
        async with asyncio.timeout(10):
            while (data := json.loads(await self._ws.recv())).get("type") != "session.updated":
                if data.get("type") == "error":
                    raise RuntimeError(f"Realtime session rejected: {data.get('error')}")
        # The greeting is spoken by us, so tell the model it has already been said.
        await self._send(
            type="conversation.item.create",
            item={
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": greeting}],
            },
        )

    async def send_audio(self, pcm_8k: bytes) -> None:
        if pcm := self._up.feed(pcm_8k):
            await self._send(type="input_audio_buffer.append", audio=base64.b64encode(pcm).decode())

    async def send_tool_result(self, call_id: str, output: str) -> None:
        await self._send(
            type="conversation.item.create",
            item={"type": "function_call_output", "call_id": call_id, "output": output},
        )
        await self._send(type="response.create")

    async def events(self) -> AsyncIterator[BrainEvent]:
        assert self._ws is not None
        try:
            async for message in self._ws:
                if event := parse_event(json.loads(message)):
                    yield event
        except ConnectionClosed as error:
            log.warning("Realtime connection closed: %s", error)

    async def close(self) -> None:
        if self._ws is not None:
            await self._ws.close()

    async def _send(self, **event: Any) -> None:
        assert self._ws is not None
        await self._ws.send(json.dumps(event))
