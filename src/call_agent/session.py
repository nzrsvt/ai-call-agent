"""One phone call: caller audio in, agent audio out, and who may talk when.

Five tasks run side by side so that none can block another:

    listen   Asterisk frames  -> brain
    fill     missing frames   -> silence for the brain
    think    brain events     -> sentences, tools, interruptions
    speak    sentences        -> TTS -> playback buffer
    play     playback buffer  -> Asterisk, one frame every 20 ms
"""

import asyncio
import contextlib
import json
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import audiosocket as wire
from .audiosocket import FRAME_BYTES, FRAME_MS, SAMPLE_RATE, SILENCE, Kind
from .brain import Brain
from .brain.base import SpeechStarted, SpeechStopped, TextDelta, TextDone, ToolCall, UserTranscript
from .sentences import SentenceSplitter
from .tts import TTS

log = logging.getLogger(__name__)
GOODBYE_MS = 600  # silence after the agent's last words before it hangs up
LAST_WORDS = 3.0  # seconds to wait for the transcript of an unfinished phrase
MAX_GAP = 0.1  # seconds without caller audio before we treat it as silence


@dataclass
class CallResult:
    # Only what was really played counts as said by the agent.
    transcript: list[dict[str, Any]] = field(default_factory=list)
    interruptions: int = 0
    # From the detected end of the caller's phrase to the first frame of the answer.
    # Detection itself needs a short silence, which comes on top.
    response_ms: list[int] = field(default_factory=list)
    caller_audio: bytearray = field(default_factory=bytearray)
    agent_audio: bytearray = field(default_factory=bytearray)


class CallSession:
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        brain: Brain,
        tts: TTS,
        run_tool: Callable[[str, str], str],
        greeting: str,
        greeting_audio: bytes,
        record: bool = False,
    ) -> None:
        self._reader, self._writer = reader, writer
        self._brain, self._tts, self._run_tool = brain, tts, run_tool
        self._record = record
        self._playback = bytearray(greeting_audio)
        self._played = 0
        # (byte position, sentence): moves to the transcript once playback gets there
        self._marks = deque([(0, greeting)])
        self._sentences: asyncio.Queue[str] = asyncio.Queue()
        self._splitter = SentenceSplitter()
        self._synthesis: asyncio.Task[None] | None = None
        self._response_id = ""
        self._cancelled: set[str] = set()
        self._answer_due: float | None = None
        self._started = self._heard_at = time.monotonic()
        self._phrases: deque[float] = deque()  # when phrases began that are not transcribed yet
        self._answered = False  # has the agent said anything to the last phrase?
        self._ending = False
        self._all_heard = asyncio.Event()
        self._all_heard.set()
        self.result = CallResult()

    async def run(self, limit: float | None = None) -> CallResult:
        tasks = [
            asyncio.create_task(step(), name=step.__name__)
            for step in (self._listen, self._fill, self._think, self._speak, self._play)
        ]
        try:
            # The call is over as soon as either side is gone.
            done, _ = await asyncio.wait(tasks, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if error := task.exception():
                    log.error("Call task %s failed", task.get_name(), exc_info=error)
            # "Yes, tomorrow. Bye!" and they are gone: their last words are still on the way.
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(LAST_WORDS):
                    await self._all_heard.wait()
        finally:
            if self._synthesis:
                self._synthesis.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        # Transcripts of the caller arrive late, sometimes after the answer has begun.
        self.result.transcript.sort(key=lambda line: line["at"])
        return self.result

    async def _listen(self) -> None:
        while frame := await wire.read_frame(self._reader):
            if frame.kind == Kind.AUDIO:
                self._heard_at = time.monotonic()
                await self._hear(frame.payload)
            elif frame.kind in (Kind.HANGUP, Kind.ERROR):
                return

    async def _fill(self) -> None:
        """Asterisk may send nothing at all while the caller is silent. Voice detection
        needs to hear that silence, or it never notices that a phrase has ended."""
        while True:
            await asyncio.sleep(FRAME_MS / 1000)
            now = time.monotonic()
            if now - self._heard_at >= MAX_GAP:
                frames = int((now - self._heard_at) * 1000 / FRAME_MS)
                self._heard_at += frames * FRAME_MS / 1000
                await self._hear(SILENCE * frames)

    async def _hear(self, pcm: bytes) -> None:
        if self._record:
            self.result.caller_audio += pcm
            # Audio that queued up before we answered arrives in one burst. Without
            # trimming it, the caller's track would lag behind the agent's.
            expected = int(self._elapsed() * SAMPLE_RATE) * 2
            if (extra := len(self.result.caller_audio) - expected) > 3 * FRAME_BYTES:
                del self.result.caller_audio[:extra]
        await self._brain.send_audio(pcm)

    async def _think(self) -> None:
        async for event in self._brain.events():
            match event:
                case SpeechStarted():
                    self._all_heard.clear()
                    self._phrases.append(self._elapsed())
                    self._answered = False
                    self._interrupt()
                case SpeechStopped():
                    self._answer_due = time.monotonic()
                case UserTranscript(text):
                    at = self._phrases.popleft() if self._phrases else self._elapsed()
                    if not self._phrases:
                        self._all_heard.set()
                    if text:
                        self._log("caller", text, at)
                case TextDelta(response_id, text) if response_id not in self._cancelled:
                    self._response_id = response_id
                    self._say(self._splitter.feed(text))
                case TextDone(response_id) if response_id not in self._cancelled:
                    self._say(self._splitter.flush())
                case ToolCall(name="end_call", arguments=arguments):
                    if not self._answered:
                        self._say([_goodbye(arguments)])
                    self._ending = True
                case ToolCall(call_id, name, arguments):
                    output = self._run_tool(name, arguments)
                    await self._brain.send_tool_result(call_id, output)

    def _say(self, sentences: list[str]) -> None:
        for sentence in sentences:
            self._answered = True
            self._sentences.put_nowait(sentence)

    def _interrupt(self) -> None:
        """The caller talks over the agent: drop everything not yet heard."""
        talking = bool(self._playback or self._synthesis or not self._sentences.empty())
        self._answer_due = None
        self._ending = False  # they still have something to say
        # Deltas of the cancelled response may still be in flight.
        self._cancelled.add(self._response_id)
        self._splitter = SentenceSplitter()
        if self._playback:
            said = (x for x in reversed(self.result.transcript) if x["role"] == "agent")
            if last := next(said, None):
                last["interrupted"] = True
        self._playback.clear()
        self._marks.clear()
        while not self._sentences.empty():
            self._sentences.get_nowait()
        if self._synthesis:
            self._synthesis.cancel()
        if talking:
            self.result.interruptions += 1

    async def _speak(self) -> None:
        while True:
            sentence = await self._sentences.get()
            # Its own task, so that an interruption can cancel it mid-request.
            self._synthesis = asyncio.create_task(self._synthesize(sentence))
            await asyncio.wait([self._synthesis])
            if not self._synthesis.cancelled() and (error := self._synthesis.exception()):
                log.error("TTS failed for one sentence", exc_info=error)
            self._synthesis = None

    async def _synthesize(self, sentence: str) -> None:
        started = False
        async for pcm in self._tts.stream(sentence):
            if not started:
                started = True
                self._marks.append((self._played + len(self._playback), sentence))
            self._playback += pcm

    async def _play(self) -> None:
        # Sleeping until an absolute deadline keeps small delays from adding up.
        deadline = time.monotonic()
        quiet = 0
        while True:
            busy = self._playback or self._synthesis or not self._sentences.empty()
            quiet = 0 if busy or not self._ending else quiet + 1
            if quiet * FRAME_MS >= GOODBYE_MS:
                return
            frame = bytes(self._playback[:FRAME_BYTES])
            del self._playback[:FRAME_BYTES]
            self._played += len(frame)
            while self._marks and self._marks[0][0] < self._played:
                self._log("agent", self._marks.popleft()[1], self._elapsed())
            if frame and self._answer_due is not None:
                self.result.response_ms.append(int((time.monotonic() - self._answer_due) * 1000))
                self._answer_due = None
            frame = frame.ljust(FRAME_BYTES, b"\0") if frame else SILENCE
            try:
                self._writer.write(wire.encode(Kind.AUDIO, frame))
                await self._writer.drain()
            except ConnectionError:
                return
            if self._record:
                self.result.agent_audio += frame
            deadline = max(deadline + FRAME_MS / 1000, time.monotonic() - 0.1)
            await asyncio.sleep(deadline - time.monotonic())

    def _elapsed(self) -> float:
        return time.monotonic() - self._started

    def _log(self, role: str, text: str, at: float) -> None:
        self.result.transcript.append({"role": role, "text": text, "at": round(at, 2)})


def _goodbye(arguments: str) -> str:
    """Hanging up without a word is rude, whatever the model has sent."""
    try:
        words = json.loads(arguments).get("goodbye")
    except (ValueError, AttributeError):
        words = None
    return words.strip() if isinstance(words, str) and words.strip() else "Goodbye!"
