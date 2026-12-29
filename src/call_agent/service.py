"""Ties calls together: preparing, answering, limiting and storing them."""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from . import campaigns
from .ami import AMIClient, AMIError
from .audio import write_stereo_wav
from .audiosocket import SAMPLE_RATE, Kind, encode, read_frame
from .brain import Brain, create_brain
from .catalog import Catalog
from .config import Settings
from .db import AsyncDatabase
from .jobs import Jobs
from .session import CallResult, CallSession
from .store import CallStore
from .tts import TTS, create_tts

log = logging.getLogger(__name__)

INSTRUCTIONS = """You are Olivia, the AI phone assistant of {company}.
About the company: {about}

Purpose of this call: {purpose}

- Answer in one or two short sentences. This is a phone call, so no lists or markup.
- A voice reads your words aloud. Write times and prices in words, the way people say them:
  "from nine to six" and "tomorrow at five", never "9:00" or "17:00".
- Reply in the language the caller speaks.
- For prices and stock always use search_catalog. Never guess them.
- If you do not know something, say so and offer to have a colleague call back.
- If asked, confirm that you are an AI assistant.
- If they do not want to be called any more, apologise and promise it.
- When everything is said, or on a voicemail, use end_call with a short goodbye."""


class CallRejected(Exception):
    """The call was not placed. The message is safe to show to the API client."""


class Unavailable(CallRejected):
    """The fault is on our side, so other calls would fail as well."""


@dataclass
class PreparedCall:
    brain: Brain
    greeting: str
    greeting_audio: bytes


class CallService:
    def __init__(
        self,
        settings: Settings,
        make_brain: Callable[[str | None], Brain] | None = None,
        tts: TTS | None = None,
        jobs: Jobs | None = None,
    ) -> None:
        self.settings = settings
        self.catalog = Catalog.load(settings.catalog_path)
        self.db = AsyncDatabase(settings.database_url)
        self.store = CallStore(self.db, settings.retries)
        self.jobs = jobs
        self._make_brain = make_brain or (lambda number: create_brain(settings, number))
        self._tts = tts or create_tts(settings)
        self._ami = AMIClient(
            settings.ami_host,
            settings.ami_port,
            settings.ami_username,
            settings.ami_secret,
            on_failure=self._discard,
        )
        # Keyed by call id, so parallel calls can never pick up each other's context.
        self._prepared: dict[str, PreparedCall] = {}
        self._live: dict[str, asyncio.StreamWriter] = {}
        self._reserved: set[str] = set()
        self._expiry: dict[str, asyncio.Task[None]] = {}
        self._greetings: dict[str, bytes] = {}
        self._server: asyncio.Server | None = None
        self._handlers: set[asyncio.Task[None]] = set()

    @property
    def audiosocket_port(self) -> int:
        assert self._server is not None
        return int(self._server.sockets[0].getsockname()[1])

    @property
    def active_calls(self) -> int:
        return len(self._live) + len(self._prepared) + len(self._reserved)

    @property
    def call_ids(self) -> list[str]:
        """Every call this process is responsible for."""
        return [*self._live, *self._prepared, *self._reserved]

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_connection, self.settings.audiosocket_host, self.settings.audiosocket_port
        )
        log.info("AudioSocket listening on port %d", self.audiosocket_port)

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        for call_id in list(self._live):
            self.hang_up(call_id)
        for call_id in list(self._prepared):
            await self._discard(call_id, "failed")
        if self._handlers:
            await asyncio.wait(self._handlers, timeout=5)
        await self._ami.close()
        await self._tts.close()
        if self.jobs:
            await self.jobs.close()
        await self.db.close()

    # Outbound

    async def place_call(self, number: str, purpose: str, greeting: str | None) -> str:
        if not self.settings.allows(number):
            raise CallRejected("This number is not covered by ALLOWED_PREFIXES")
        if self.active_calls >= self.settings.max_concurrent_calls:
            raise CallRejected("Too many calls in progress")
        call_id = str(uuid.uuid4())
        self.reserve(call_id)  # hold the slot while awaiting below
        try:
            if await self.db.run(campaigns.is_blocked, number):
                raise CallRejected("This number is on the do-not-call list")
            await self.store.create(call_id, "outbound", number, purpose, "preparing")
            await self.dial(call_id, number, purpose, greeting or f"Hello! {self.introduction}")
        finally:
            self._reserved.discard(call_id)
        return call_id

    @property
    def introduction(self) -> str:
        return f"This is Olivia, the AI assistant of {self.catalog.company}."

    def reserve(self, call_id: str) -> None:
        self._reserved.add(call_id)

    async def dial(self, call_id: str, number: str, purpose: str, greeting: str) -> None:
        """Places a call that is already stored and reserved."""
        # Do the slow work before the phone rings, so the agent talks at once.
        try:
            prepared = await self._prepare(purpose, greeting, number)
        except Exception as error:
            log.exception("Could not prepare call %s", call_id)
            self._reserved.discard(call_id)
            await self.store.finish(call_id, "not_placed")
            raise Unavailable("The call agent is unavailable") from error
        self._reserved.discard(call_id)
        self._prepared[call_id] = prepared
        self._expiry[call_id] = asyncio.create_task(self._expire(call_id))
        # Stored first: from here on the phone may ring, whatever happens to this process.
        await self.store.set_status(call_id, "dialing")
        try:
            await self._ami.originate(call_id, self.settings.dial_template.format(number=number))
        except AMIError as error:
            log.error("Originate failed: %s", error)
            await self._discard(call_id, "not_placed" if error.refused else "failed")
            raise Unavailable("The phone system did not accept the call") from error

    def hang_up(self, call_id: str) -> bool:
        writer = self._live.get(call_id)
        if writer is None:
            return False
        with contextlib.suppress(ConnectionError):
            writer.write(encode(Kind.HANGUP))
        writer.close()
        return True

    async def _expire(self, call_id: str) -> None:
        await asyncio.sleep(self.settings.prepared_ttl)
        self._expiry.pop(call_id, None)
        await self._discard(call_id, "no_answer")

    async def _discard(self, call_id: str, status: str) -> None:
        if prepared := self._take_prepared(call_id):
            await prepared.brain.close()
            await self._finish(call_id, status)

    async def _finish(self, call_id: str, status: str, result: CallResult | None = None) -> None:
        if await self.store.finish(call_id, status, result):
            await self.add_job("analyse", call_id)

    async def add_job(self, job: str, key: str) -> None:
        if self.jobs is None:
            return
        try:
            await self.jobs.add(job, key)
        except Exception:  # the job is in the database, so it will be handed out again
            log.warning("Could not queue %s %s", job, key, exc_info=True)

    def _take_prepared(self, call_id: str) -> PreparedCall | None:
        if expiry := self._expiry.pop(call_id, None):
            expiry.cancel()
        return self._prepared.pop(call_id, None)

    # Both directions

    async def _prepare(
        self, purpose: str, greeting: str, number: str | None = None
    ) -> PreparedCall:
        brain = self._make_brain(number)
        instructions = INSTRUCTIONS.format(
            company=self.catalog.company, about=self.catalog.about, purpose=purpose
        )
        connecting = asyncio.create_task(brain.connect(instructions, greeting))
        try:
            audio = await self._greeting_audio(greeting)
            await connecting
        except BaseException:
            connecting.cancel()
            await asyncio.gather(connecting, return_exceptions=True)
            await brain.close()
            raise
        return PreparedCall(brain, greeting, audio)

    async def _greeting_audio(self, text: str) -> bytes:
        if text not in self._greetings:
            audio = b"".join([chunk async for chunk in self._tts.stream(text)])
            if len(self._greetings) >= 50:
                self._greetings.pop(next(iter(self._greetings)))
            self._greetings[text] = audio
        return self._greetings[text]

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        task.add_done_callback(self._handlers.discard)
        try:
            async with asyncio.timeout(5):
                frame = await read_frame(reader)
            if frame is None or frame.kind != Kind.UUID or len(frame.payload) != 16:
                log.warning("Connection without a call id, closing")
                return
            await self._handle_call(str(uuid.UUID(bytes=frame.payload)), reader, writer)
        except TimeoutError:
            log.warning("No call id received, closing")
        except Exception:
            log.exception("Call failed")
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    async def _handle_call(
        self, call_id: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if call_id in self._live or await self._is_replay(call_id):
            log.warning("Call id %s was already used, closing", call_id)
            return
        prepared = self._take_prepared(call_id)
        if prepared is None and self.active_calls >= self.settings.max_concurrent_calls:
            log.warning("Call limit reached, rejecting inbound call")
            return
        self._live[call_id] = writer
        status, result = "failed", None
        try:
            if prepared is None:
                await self.store.create(call_id, "inbound", None, None, "active")
                greeting = (
                    f"Thank you for calling {self.catalog.company}. "
                    "I am Olivia, an AI assistant. How can I help?"
                )
                prepared = await self._prepare("Answer an incoming customer call.", greeting)
            else:
                await self.store.set_status(call_id, "active")
            session = CallSession(
                reader,
                writer,
                prepared.brain,
                self._tts,
                self.catalog.run_tool,
                prepared.greeting,
                prepared.greeting_audio,
                record=self.settings.record_calls,
            )
            result = await session.run(self.settings.max_call_seconds)
            if self.settings.record_calls:
                path = self.settings.recordings_dir / f"{call_id}.wav"
                await asyncio.to_thread(
                    write_stereo_wav,
                    path,
                    bytes(result.caller_audio),
                    bytes(result.agent_audio),
                    SAMPLE_RATE,
                )
            status = "completed"
        finally:
            if prepared:
                await prepared.brain.close()
            try:
                await self._finish(call_id, status, result)
            finally:
                del self._live[call_id]

    async def _is_replay(self, call_id: str) -> bool:
        return call_id not in self._prepared and await self.store.get(call_id) is not None
