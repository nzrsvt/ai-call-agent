"""A simulated caller. It speaks the same TCP protocol as Asterisk, so the whole
pipeline runs for real: only the phone line and the model are replaced."""

import asyncio
import tempfile
import time
import uuid
from pathlib import Path

from . import audiosocket as wire
from .audio import rms
from .audiosocket import FRAME_BYTES, FRAME_MS, SILENCE, Kind
from .config import Settings
from .service import CallService
from .tts import create_tts


class SimulatedCaller:
    def __init__(
        self, port: int, call_id: uuid.UUID | None = None, sends_silence: bool = True
    ) -> None:
        self.call_id = call_id or uuid.uuid4()
        self._port = port
        self._sends_silence = sends_silence
        self._speech = bytearray()
        self._last_heard = 0.0
        self.closed = asyncio.Event()

    async def __aenter__(self) -> "SimulatedCaller":
        self._reader, self._writer = await asyncio.open_connection("127.0.0.1", self._port)
        self._writer.write(wire.encode(Kind.UUID, self.call_id.bytes))
        self._tasks = [asyncio.create_task(self._send()), asyncio.create_task(self._receive())]
        return self

    async def __aexit__(self, *_: object) -> None:
        for task in self._tasks:
            task.cancel()
        self._writer.close()

    async def say(self, pcm: bytes) -> None:
        self._speech += pcm
        while self._speech:
            await asyncio.sleep(0.01)

    @property
    def agent_is_talking(self) -> bool:
        return time.monotonic() - self._last_heard < 0.8

    async def wait_for_agent(self, talking: bool, timeout: float = 20) -> None:
        async with asyncio.timeout(timeout):
            while self.agent_is_talking != talking:
                await asyncio.sleep(0.01)

    async def _send(self) -> None:
        deadline = time.monotonic()
        try:
            while True:
                quiet = not self._speech
                frame = bytes(self._speech[:FRAME_BYTES]).ljust(FRAME_BYTES, b"\0") or SILENCE
                del self._speech[:FRAME_BYTES]
                if self._sends_silence or not quiet:
                    self._writer.write(wire.encode(Kind.AUDIO, frame))
                    await self._writer.drain()
                deadline += FRAME_MS / 1000
                await asyncio.sleep(max(0, deadline - time.monotonic()))
        except ConnectionError:
            pass

    async def _receive(self) -> None:
        while (frame := await wire.read_frame(self._reader)) and frame.kind == Kind.AUDIO:
            if rms(frame.payload) > 100:
                self._last_heard = time.monotonic()
        self.closed.set()


async def run_demo(tts: str) -> None:
    with tempfile.TemporaryDirectory() as folder:
        settings = Settings(
            _env_file=None,
            brain="scripted",
            tts=tts,
            audiosocket_port=0,
            database_path=Path(folder) / "calls.db",
            record_calls=True,
            catalog_path=Settings().catalog_path,
        )
        service = CallService(settings)
        voice = create_tts(settings)

        async def speech(text: str) -> bytes:
            return b"".join([chunk async for chunk in voice.stream(text)])

        phrases = [
            await speech(text)
            for text in (
                "What are your opening hours?",
                "Sorry, how much is the gravel bike?",
                "Great, thanks and goodbye!",
            )
        ]
        await service.start()
        print("Calling the agent...\n")
        try:
            async with SimulatedCaller(service.audiosocket_port) as caller:
                await caller.wait_for_agent(talking=True)
                await caller.wait_for_agent(talking=False)
                await caller.say(phrases[0])
                await caller.wait_for_agent(talking=True)
                await asyncio.sleep(1.5)
                await caller.say(phrases[1])  # talks over the agent
                await caller.wait_for_agent(talking=False)
                await caller.wait_for_agent(talking=True)
                await caller.wait_for_agent(talking=False)
                await caller.say(phrases[2])
                await caller.wait_for_agent(talking=True)
                await caller.wait_for_agent(talking=False)
            while service.active_calls:
                await asyncio.sleep(0.02)
            call = await service.store.get(str(caller.call_id))
        finally:
            await service.stop()
        assert call and call["result"]
        for line in call["result"]["transcript"]:
            cut = "  [interrupted]" if line.get("interrupted") else ""
            print(f"{line['role']:>7}: {line['text']}{cut}")
        print(f"\nInterruptions: {call['result']['interruptions']}")
        print(f"Response time after end of speech, ms: {call['result']['response_ms']}")
        print(f"Recording (caller left, agent right): recordings/{caller.call_id}.wav")
