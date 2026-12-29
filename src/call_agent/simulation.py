"""A whole phone system in one process: Asterisk's control protocol, its audio protocol, and
the test people from `brain/people.py` who pick up, are busy or never answer."""

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable

from . import audiosocket as wire
from .audio import rms
from .audiosocket import FRAME_BYTES, FRAME_MS, SILENCE, Kind
from .brain.people import PEOPLE

Voice = Callable[[str], Awaitable[bytes]]


class SimulatedPhones:
    """Speaks just enough AMI to accept calls. The agent cannot tell it from Asterisk."""

    def __init__(self, voice: Voice, rings: float = 1.5, listens: float = 0.9) -> None:
        self._voice, self._rings, self._listens = voice, rings, listens
        self.agent_port = 0
        self._called: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._control, "127.0.0.1", 0)
        return int(self._server.sockets[0].getsockname()[1])

    def use(self, agent_port: int) -> None:
        """Where to connect once somebody picks up."""
        self.agent_port = agent_port

    async def stop(self) -> None:
        self._server.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _control(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"Asterisk Call Manager/9.0.0\r\n")
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                raw = (await reader.readuntil(b"\r\n\r\n")).decode()
                action = dict(line.split(": ", 1) for line in raw.strip().split("\r\n"))
                self._send(writer, Response="Success", ActionID=action["ActionID"])
                if action["Action"] == "Originate":
                    number = action["Channel"].removeprefix("Local/").partition("@")[0]
                    task = asyncio.create_task(self._ring(writer, action["ActionID"], number))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
        writer.close()

    @staticmethod
    def _send(writer: asyncio.StreamWriter, **fields: str) -> None:
        writer.write(("".join(f"{k}: {v}\r\n" for k, v in fields.items()) + "\r\n").encode())

    async def _ring(self, writer: asyncio.StreamWriter, call_id: str, number: str) -> None:
        await asyncio.sleep(self._rings)
        first, reason = number not in self._called, ""
        self._called.add(number)
        if number.startswith("61") and first:
            reason = "5"
        elif number not in PEOPLE:
            await asyncio.sleep(self._rings)
            reason = "3"
        if reason:
            self._send(
                writer,
                Event="OriginateResponse",
                Response="Failure",
                Reason=reason,
                ActionID=call_id,
            )
            return
        with contextlib.suppress(ConnectionError):
            await self._talk(call_id, PEOPLE[number].phrases)

    async def _talk(self, call_id: str, phrases: list[str]) -> None:
        speech = [await self._voice(phrase) for phrase in phrases]
        reader, writer = await asyncio.open_connection("127.0.0.1", self.agent_port)
        writer.write(wire.encode(Kind.UUID, uuid.UUID(call_id).bytes))
        clock = asyncio.get_running_loop().time
        heard_at, agent_spoke = clock(), False

        async def listen() -> None:
            nonlocal heard_at, agent_spoke
            while (frame := await wire.read_frame(reader)) and frame.kind == Kind.AUDIO:
                if rms(frame.payload) > 100:
                    heard_at, agent_spoke = clock(), True

        async def talk() -> None:
            nonlocal agent_spoke
            buffer, deadline = b"", clock()
            while True:
                # People speak when the agent has said something and then stopped.
                if not buffer and speech and agent_spoke and clock() - heard_at > self._listens:
                    buffer, agent_spoke = speech.pop(0), False
                frame, buffer = buffer[:FRAME_BYTES].ljust(FRAME_BYTES, b"\0"), buffer[FRAME_BYTES:]
                writer.write(wire.encode(Kind.AUDIO, frame or SILENCE))
                await writer.drain()
                deadline += FRAME_MS / 1000
                await asyncio.sleep(max(0, deadline - clock()))

        talking = asyncio.create_task(talk())
        try:
            async with asyncio.timeout(120):
                await listen()  # until the agent hangs up
        finally:
            talking.cancel()
            await asyncio.gather(talking, return_exceptions=True)
            writer.close()
