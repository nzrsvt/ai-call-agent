"""Ties calls together: preparing, answering, limiting and storing them."""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from .ami import AMIClient, AMIError
from .audio import write_stereo_wav
from .audiosocket import SAMPLE_RATE, Kind, encode, read_frame
from .brain import Brain, create_brain
from .catalog import Catalog
from .config import Settings
from .session import CallSession
from .store import CallStore
from .tts import TTS, create_tts

log = logging.getLogger(__name__)

INSTRUCTIONS = """You are Olivia, the AI phone assistant of {company}.
About the company: {about}

Purpose of this call: {purpose}

- Answer in one or two short sentences. This is a phone call, so no lists or markup.
- Reply in the language the caller speaks.
- For prices and stock always use search_catalog. Never guess them.
- If you do not know something, say so and offer to have a colleague call back.
- If asked, confirm that you are an AI assistant."""


class CallRejected(Exception):
    """The call was not placed. The message is safe to show to the API client."""


@dataclass
class PreparedCall:
    brain: Brain
    greeting: str
    greeting_audio: bytes


class CallService:
    def __init__(
        self,
        settings: Settings,
        make_brain: Callable[[], Brain] | None = None,
        tts: TTS | None = None,
    ) -> None:
        self.settings = settings
        self.catalog = Catalog.load(settings.catalog_path)
        self.store = CallStore(settings.database_path)
        self._make_brain = make_brain or (lambda: create_brain(settings))
        self._tts = tts or create_tts(settings)
        self._ami = AMIClient(
            settings.ami_host,
            settings.ami_port,
            settings.ami_username,
            settings.ami_secret,
            on_failure=lambda call_id, reason: self._discard(call_id, "no_answer"),
        )
        # Keyed by call id, so parallel calls can never pick up each other's context.
        self._prepared: dict[str, PreparedCall] = {}
        self._live: dict[str, asyncio.StreamWriter] = {}
        self._reserved = 0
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
        return len(self._live) + len(self._prepared) + self._reserved

    async def start(self) -> None:
        await self.store.open()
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
        await self.store.close()

    # Outbound

    async def place_call(self, number: str, purpose: str, greeting: str | None) -> str:
        if not number.startswith(self.settings.prefixes or ("\0",)):
            raise CallRejected("This number is not covered by ALLOWED_PREFIXES")
        if self.active_calls >= self.settings.max_concurrent_calls:
            raise CallRejected("Too many calls in progress")
        call_id = str(uuid.uuid4())
        self._reserved += 1  # hold the slot while awaiting below
        try:
            await self.store.create(call_id, "outbound", number, purpose, "preparing")
            # Do the slow work before the phone rings, so the agent talks at once.
            greeting = greeting or (
                f"Hello! This is Olivia, the AI assistant of {self.catalog.company}."
            )
            try:
                self._prepared[call_id] = await self._prepare(purpose, greeting)
            except Exception as error:
                log.exception("Could not prepare call %s", call_id)
                await self.store.finish(call_id, "failed")
                raise CallRejected("The voice agent is unavailable") from error
        finally:
            self._reserved -= 1
        self._expiry[call_id] = asyncio.create_task(self._expire(call_id))
        await self.store.set_status(call_id, "dialing")
        try:
            await self._ami.originate(call_id, self.settings.dial_template.format(number=number))
        except AMIError as error:
            log.error("Originate failed: %s", error)
            await self._discard(call_id, "failed")
            raise CallRejected("The phone system did not accept the call") from error
        return call_id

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
            await self.store.finish(call_id, status)

    def _take_prepared(self, call_id: str) -> PreparedCall | None:
        if expiry := self._expiry.pop(call_id, None):
            expiry.cancel()
        return self._prepared.pop(call_id, None)

    # Both directions

    async def _prepare(self, purpose: str, greeting: str) -> PreparedCall:
        brain = self._make_brain()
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
            result = await session.run()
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
            await self.store.finish(call_id, status, result)
            del self._live[call_id]

    async def _is_replay(self, call_id: str) -> bool:
        return call_id not in self._prepared and await self.store.get(call_id) is not None
