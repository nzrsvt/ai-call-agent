"""The OpenAI adapter against a local WebSocket server that follows the same protocol."""

import base64
import json

import pytest
from websockets.asyncio.server import serve

from voice_agent.brain.base import SpeechStarted, TextDelta, TextDone, ToolCall
from voice_agent.brain.openai_realtime import OpenAIRealtimeBrain
from voice_agent.catalog import TOOL


async def start(handler):
    server = await serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, OpenAIRealtimeBrain("key", "model-x", [TOOL], url=f"ws://127.0.0.1:{port}")


async def test_conversation_round_trip():
    received = []

    async def handler(ws):
        assert ws.request.headers["Authorization"] == "Bearer key"
        assert ws.request.path.endswith("?model=model-x")
        await ws.send(json.dumps({"type": "session.created"}))
        received.append(json.loads(await ws.recv()))
        await ws.send(json.dumps({"type": "session.updated"}))
        for _ in range(2):  # greeting, audio
            received.append(json.loads(await ws.recv()))
        for event in (
            {"type": "input_audio_buffer.speech_started"},
            {"type": "rate_limits.updated"},
            {"type": "response.output_text.delta", "response_id": "r1", "delta": "Hi"},
            {"type": "response.output_text.done", "response_id": "r1", "text": "Hi"},
            {
                "type": "response.function_call_arguments.done",
                "call_id": "c1",
                "name": "search_catalog",
                "arguments": "{}",
            },
        ):
            await ws.send(json.dumps(event))
        for _ in range(2):  # tool result, request to answer
            received.append(json.loads(await ws.recv()))

    server, brain = await start(handler)
    async with server:
        await brain.connect("Be brief", "Hello!")
        await brain.send_audio(bytes(3200))
        events = []
        async for event in brain.events():
            events.append(event)
            if isinstance(event, ToolCall):
                await brain.send_tool_result(event.call_id, "{}")
        await brain.close()

    assert events == [
        SpeechStarted(),
        TextDelta("r1", "Hi"),
        TextDone("r1"),
        ToolCall("c1", "search_catalog", "{}"),
    ]
    config, greeting, audio, result, answer = received
    assert config["session"]["output_modalities"] == ["text"]
    assert config["session"]["tools"] == [TOOL]
    assert greeting["item"]["content"][0]["text"] == "Hello!"
    assert 0 < len(base64.b64decode(audio["audio"])) <= 9600  # 8 kHz became 24 kHz
    assert result["item"]["call_id"] == "c1"
    assert answer["type"] == "response.create"


async def test_rejected_session_is_an_error():
    async def handler(ws):
        await ws.recv()
        await ws.send(json.dumps({"type": "error", "error": {"message": "bad model"}}))

    server, brain = await start(handler)
    async with server:
        with pytest.raises(RuntimeError, match="bad model"):
            await brain.connect("", "")
