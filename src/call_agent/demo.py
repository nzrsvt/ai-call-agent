"""A simulated caller. It speaks the same TCP protocol as Asterisk, so the whole
pipeline runs for real: only the phone line and the model are replaced."""

import asyncio
import json
import tempfile
import time
import uuid
from datetime import time as time_of_day
from pathlib import Path
from typing import Literal

import uvicorn
from sqlalchemy.orm import Session

from . import audiosocket as wire
from . import campaigns
from .api import create_app
from .audio import rms
from .audiosocket import FRAME_BYTES, FRAME_MS, SILENCE, Kind
from .config import Settings
from .jobs import JobRunner, LocalJobs
from .models import Campaign
from .service import CallService
from .simulation import SimulatedPhones
from .tts import create_tts


class SimulatedCaller:
    def __init__(
        self,
        port: int,
        call_id: uuid.UUID | None = None,
        sends_silence: bool = True,
        pause: float = 0.8,
    ) -> None:
        self.call_id = call_id or uuid.uuid4()
        self._port = port
        self._sends_silence = sends_silence
        self._speech = bytearray()
        self._last_heard = 0.0
        # A pause this long means the agent has finished, not just taken a breath.
        self._pause = pause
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
        self._last_heard = 0.0  # from here on, only the answer counts

    @property
    def agent_is_talking(self) -> bool:
        return time.monotonic() - self._last_heard < self._pause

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


async def run_demo(tts: Literal["tone", "espeak"], live: bool = False) -> None:
    """Offline by default. With live=True both the model and the voices are OpenAI's."""
    configured = Settings()
    if live and not configured.openai_api_key:
        raise SystemExit("Set OPENAI_API_KEY in .env or in the environment first.")
    with tempfile.TemporaryDirectory() as folder:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            brain="openai" if live else "scripted",
            tts="openai" if live else tts,
            openai_api_key=configured.openai_api_key,
            realtime_model=configured.realtime_model,
            tts_model=configured.tts_model,
            tts_voice=configured.tts_voice,
            audiosocket_port=0,
            database_url=f"sqlite:///{Path(folder) / 'calls.db'}",
            record_calls=True,
            catalog_path=configured.catalog_path,
        )
        service = CallService(settings)
        voice = create_tts(settings.model_copy(update={"tts_voice": "echo"}))

        async def speech(text: str) -> bytes:
            return b"".join([chunk async for chunk in voice.stream(text)])

        phrases = [
            await speech(text)
            for text in (
                "What are your opening hours?",
                "And how much is the gravel bike?",
                "Great, thanks and goodbye!",
            )
        ]
        await service.db.create_tables()
        await service.start()
        print("Calling the agent...\n")
        try:
            async with SimulatedCaller(
                service.audiosocket_port, pause=2.0 if live else 0.8
            ) as caller:
                await caller.wait_for_agent(talking=True)
                await caller.wait_for_agent(talking=False)
                await caller.say(phrases[0])
                await caller.wait_for_agent(talking=True)
                await asyncio.sleep(1.5)
                await caller.say(phrases[1])  # talks over the agent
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
            await voice.close()
        assert call and call["result"]
        for line in call["result"]["transcript"]:
            cut = "  [interrupted]" if line.get("interrupted") else ""
            print(f"{line['at']:5.1f}s {line['role']:>7}: {line['text']}{cut}")
        print(f"\nInterruptions: {call['result']['interruptions']}")
        print(f"Answered in, ms after end of speech detected: {call['result']['response_ms']}")
        print(f"Recording (caller left, agent right): recordings/{caller.call_id}.wav")


async def _crm(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """A CRM that is down for the first message, to show that nothing gets lost."""
    head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
    length = int(head.partition("content-length:")[2].partition("\r\n")[0])
    body = json.loads(await reader.readexactly(length))
    first = not _seen_by_crm
    _seen_by_crm.add(body["number"])
    status = "503 Service Unavailable" if first else "204 No Content"
    writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
    writer.close()
    print(f"CRM {'was down for' if first else 'received'} {body['name']}: {body['status']}")


_seen_by_crm: set[str] = set()


async def run_campaign_demo(tts: Literal["tone", "espeak"], live: bool = False) -> None:
    """A campaign with a simulated phone system. Needs no PostgreSQL, Redis or Asterisk."""
    configured = Settings()
    if live and not configured.openai_api_key:
        raise SystemExit("Set OPENAI_API_KEY in .env or in the environment first.")
    crm = await asyncio.start_server(_crm, "127.0.0.1", 0)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        settings = configured.model_copy(
            update={
                "api_key": "demo",
                "brain": "openai" if live else "scripted",
                "tts": "openai" if live else tts,
                "audiosocket_port": 0,
                "allowed_prefixes": "60,61,62",
                "max_concurrent_calls": 5,
                "database_url": f"sqlite:///{Path(folder) / 'calls.db'}",
                "retry_busy_minutes": 0.2,
                "retry_no_answer_minutes": 0.3,
                "crm_url": f"http://127.0.0.1:{crm.sockets[0].getsockname()[1]}/",
                "crm_secret": "demo",
            }
        )
        voice = create_tts(settings.model_copy(update={"tts_voice": "echo"}))

        async def speech(text: str) -> bytes:
            return b"".join([chunk async for chunk in voice.stream(text)])

        phones = SimulatedPhones(speech, listens=2.0 if live else 0.9)
        settings.ami_port, settings.ami_host = await phones.start(), "127.0.0.1"
        service = CallService(settings, jobs=LocalJobs(JobRunner.from_settings(settings)))
        await service.db.create_tables()
        await service.db.run(_sample_campaign, settings)

        app = create_app(service, on_start=lambda: phones.use(service.audiosocket_port))
        address = f"http://{settings.api_host}:{settings.api_port}"
        print(f"Open {address}/#demo and press Start. Ctrl+C to stop.\n")
        config = uvicorn.Config(
            app, host=settings.api_host, port=settings.api_port, log_level="warning"
        )
        try:
            await uvicorn.Server(config).serve()
        finally:
            await phones.stop()
            await voice.close()
            crm.close()


def _sample_campaign(session: Session, settings: Settings) -> None:
    campaign = Campaign(
        name="Bikes ready for pickup",
        purpose="Tell {name} that their {bike} is repaired and agree on a day and time of pickup",
        opening="{name}, your {bike} is ready. When would you like to pick it up?",
        lines=3,
        max_attempts=2,
        opens=time_of_day.min,
        closes=time_of_day.max,
        timezone="Europe/Kyiv",
    )
    session.add(campaign)
    session.flush()
    table = settings.catalog_path.with_name("customers.csv").read_text(encoding="utf-8")
    campaigns.add_contacts(session, campaign.id, table, settings.allows)
