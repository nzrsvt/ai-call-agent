import asyncio
import uuid
import wave

import numpy as np
import pytest

from call_agent.brain.base import SpeechStarted, TextDelta, TextDone, ToolCall, UserTranscript
from call_agent.brain.scripted import ScriptedBrain, Turn
from call_agent.demo import SimulatedCaller
from call_agent.service import CallRejected, CallService
from call_agent.session import CallSession
from call_agent.tts import ToneTTS


async def phrase(text: str = "some words from the caller") -> bytes:
    return b"".join([chunk async for chunk in ToneTTS().stream(text)])


def said_by(call: dict, role: str) -> list[str]:
    return [line["text"] for line in call["result"]["transcript"] if line["role"] == role]


async def test_inbound_call_from_greeting_to_transcript(service, ended):
    async with SimulatedCaller(service.audiosocket_port) as caller:
        await caller.wait_for_agent(talking=True)
        await caller.wait_for_agent(talking=False)
        await caller.say(await phrase())
        await caller.wait_for_agent(talking=True)
        await caller.wait_for_agent(talking=False)
    call = await ended(caller.call_id)
    assert (call["direction"], call["status"]) == ("inbound", "completed")
    assert said_by(call, "caller") == ["What are your opening hours?"]
    assert len(said_by(call, "agent")) == 4  # greeting and three sentences
    assert call["result"]["interruptions"] == 0
    assert len(call["result"]["response_ms"]) == 1
    assert service.active_calls == 0


async def test_end_of_phrase_is_noticed_when_asterisk_stops_sending_audio(service, ended):
    async with SimulatedCaller(service.audiosocket_port, sends_silence=False) as caller:
        await caller.wait_for_agent(talking=True)
        await caller.wait_for_agent(talking=False)
        await caller.say(await phrase())
        await caller.wait_for_agent(talking=True, timeout=3)
    assert said_by(await ended(caller.call_id), "caller") == ["What are your opening hours?"]


async def test_barge_in_silences_the_agent_and_drops_what_was_not_heard(service, ended):
    async with SimulatedCaller(service.audiosocket_port) as caller:
        await caller.wait_for_agent(talking=True)
        await asyncio.sleep(0.3)
        await caller.say(await phrase())
        await caller.wait_for_agent(talking=True)
        await asyncio.sleep(0.5)
        await caller.say(await phrase())
        await caller.wait_for_agent(talking=False, timeout=5)
        await caller.wait_for_agent(talking=True)
        await caller.wait_for_agent(talking=False)
    call = await ended(caller.call_id)
    agent = [line for line in call["result"]["transcript"] if line["role"] == "agent"]
    assert call["result"]["interruptions"] == 2
    assert [line.get("interrupted", False) for line in agent] == [True, True, False, False]
    assert "Delivery is free" not in " ".join(said_by(call, "agent"))
    assert agent[2]["text"] == "The Aurora Gravel Bike costs 1290 euros."


async def test_interruption_cancels_speech_that_is_still_being_generated(settings, ended):
    class SlowTTS(ToneTTS):
        cancelled = 0

        async def stream(self, text):
            if text == "Slow answer.":
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    SlowTTS.cancelled += 1
                    raise
            async for chunk in super().stream(text):
                yield chunk

    script = [Turn("one", "Slow answer."), Turn("two", "Fast answer.")]
    service = CallService(settings, lambda number: ScriptedBrain(script), SlowTTS())
    await service.db.create_tables()
    await service.start()
    try:
        async with SimulatedCaller(service.audiosocket_port) as caller:
            await caller.wait_for_agent(talking=True)
            await caller.wait_for_agent(talking=False)
            await caller.say(await phrase())
            await asyncio.sleep(0.8)
            await caller.say(await phrase())
            await caller.wait_for_agent(talking=True, timeout=3)
    finally:
        await service.stop()
    assert SlowTTS.cancelled == 1


async def test_parallel_outbound_calls_keep_their_own_context(service, ended):
    first = await service.place_call("1000", "purpose one", "Greeting one.")
    second = await service.place_call("1000", "purpose two", "Greeting two.")
    # The phones are answered in reverse order.
    for call_id in (second, first):
        async with SimulatedCaller(service.audiosocket_port, uuid.UUID(call_id)) as caller:
            await caller.wait_for_agent(talking=True)
    assert said_by(await ended(first), "agent") == ["Greeting one."]
    assert said_by(await ended(second), "agent") == ["Greeting two."]


async def test_originate_passes_the_call_id_to_asterisk(service, ami):
    call_id = await service.place_call("380441234567", "check something", None)
    [action] = ami.originated
    assert action["Variable"] == f"CALL_ID={call_id}"
    assert action["Channel"] == "Local/380441234567@outbound"


async def test_unanswered_call_is_released(service, ami, ended):
    ami.no_answer = True
    call = await ended(await service.place_call("1000", "check something", None))
    assert call["status"] == "no_answer"
    assert service.active_calls == 0


@pytest.mark.parametrize(
    ("cause", "status"),
    [("BUSY", "busy"), ("NOANSWER", "no_answer"), ("CHANUNAVAIL", "unreachable")],
)
async def test_the_reason_of_a_failed_call_may_come_late(service, ami, ended, cause, status):
    ami.late_cause = cause
    call = await ended(await service.place_call("1000", "check something", None))
    assert call["status"] == status


async def test_forgotten_call_expires(service, ended):
    service.settings.prepared_ttl = 0.05
    call = await ended(await service.place_call("1000", "check something", None))
    assert call["status"] == "no_answer"


async def test_refused_call_is_released(service, ami):
    ami.fail_originate = True
    with pytest.raises(CallRejected):
        await service.place_call("1000", "check something", None)
    assert service.active_calls == 0
    assert (await service.store.list(1, 0))[0]["status"] == "not_placed"


async def test_call_limit_holds_for_simultaneous_requests(service):
    results = await asyncio.gather(
        *(service.place_call("1000", "check something", None) for _ in range(6)),
        return_exceptions=True,
    )
    assert sum(isinstance(r, str) for r in results) == 3
    assert sum(isinstance(r, CallRejected) for r in results) == 3


async def test_a_call_id_cannot_be_used_twice(service, ended):
    async with SimulatedCaller(service.audiosocket_port) as caller:
        await caller.wait_for_agent(talking=True)
    await ended(caller.call_id)
    async with SimulatedCaller(service.audiosocket_port, caller.call_id) as again:
        await asyncio.wait_for(again.closed.wait(), 2)


async def test_recorded_tracks_stay_aligned_when_answering_takes_time(settings):
    class SlowGreeting(ToneTTS):
        async def stream(self, text):
            await asyncio.sleep(0.8)
            async for chunk in super().stream(text):
                yield chunk

    settings.record_calls = True
    service = CallService(settings, tts=SlowGreeting())
    await service.db.create_tables()
    await service.start()
    try:
        async with SimulatedCaller(service.audiosocket_port) as caller:
            await caller.wait_for_agent(talking=True)
            await caller.say(await phrase())
    finally:
        await service.stop()
    with wave.open(str(settings.recordings_dir / f"{caller.call_id}.wav")) as recording:
        frames = recording.readframes(recording.getnframes())
    left, right = np.frombuffer(frames, np.int16).reshape(-1, 2).T
    last_agent = np.flatnonzero(right).max() / 8000
    first_caller = np.flatnonzero(left).min() / 8000
    # The caller interrupts, so the agent goes quiet shortly after the caller starts.
    assert -0.1 < last_agent - first_caller < 0.4


async def test_recording_has_both_sides(service, settings, ended):
    settings.record_calls = True
    async with SimulatedCaller(service.audiosocket_port) as caller:
        await caller.wait_for_agent(talking=True)
        await caller.say(await phrase())
    await ended(caller.call_id)
    with wave.open(str(settings.recordings_dir / f"{caller.call_id}.wav")) as recording:
        assert recording.getnchannels() == 2
        assert recording.getnframes() > 8000


async def last_words(settings, brain) -> list[str]:
    service = CallService(settings, lambda number: brain, ToneTTS())
    await service.db.create_tables()
    await service.start()
    try:
        async with SimulatedCaller(service.audiosocket_port) as caller:
            await caller.wait_for_agent(talking=True)
            await caller.wait_for_agent(talking=False)
            await caller.say(await phrase())
            await asyncio.wait_for(caller.closed.wait(), 10)
        async with asyncio.timeout(5):
            while service.active_calls:
                await asyncio.sleep(0.02)
        call = await service.store.get(str(caller.call_id))
    finally:
        await service.stop()
    return said_by(call, "agent")[1:]


async def test_the_agent_says_goodbye_and_hangs_up(settings):
    brain = ScriptedBrain([Turn("Yes, tomorrow.", "See you then. Goodbye!", end=True)])
    assert await last_words(settings, brain) == ["See you then.", "Goodbye!"]


@pytest.mark.parametrize(
    ("arguments", "words"),
    [
        ('{"goodbye": "See you tomorrow, bye!"}', "See you tomorrow, bye!"),
        ("{}", "Goodbye!"),
        ("not json", "Goodbye!"),
    ],
)
async def test_it_never_hangs_up_without_a_word(settings, arguments, words):
    """The real model sometimes only asks to hang up and says nothing."""

    class Silent(ScriptedBrain):
        async def _stream(self, text, end=False):
            self._events.put_nowait(ToolCall("tool", "end_call", arguments))

    assert await last_words(settings, Silent([Turn("Yes, tomorrow.")])) == [words]


async def test_late_transcripts_keep_their_place():
    """The real model transcribes the caller when the answer has already begun."""

    class Late(ScriptedBrain):
        async def events(self):
            yield SpeechStarted()
            await asyncio.sleep(0.05)
            yield SpeechStarted()  # a second phrase before the first one is transcribed
            yield TextDelta("answer", "Sure.")
            yield TextDone("answer")
            await asyncio.sleep(0.3)
            yield UserTranscript("One.")
            yield UserTranscript("Two?")
            yield ToolCall("tool", "end_call", "{}")
            await asyncio.sleep(10)

    async def answer(reader, writer):
        session = CallSession(reader, writer, Late(), ToneTTS(), lambda *_: "", "Hi.", b"")
        result.set_result(await session.run(5))
        writer.close()

    result = asyncio.get_running_loop().create_future()
    async with await asyncio.start_server(answer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with SimulatedCaller(port):
            transcript = (await asyncio.wait_for(result, 8)).transcript
    assert [line["text"] for line in transcript] == ["One.", "Two?", "Sure."]


async def test_last_words_count_even_if_the_caller_hangs_up_at_once(service, ended):
    async with SimulatedCaller(service.audiosocket_port) as caller:
        await caller.wait_for_agent(talking=True)
        await caller.wait_for_agent(talking=False)
        await caller.say(await phrase())
        # gone before the end of the phrase has been detected
    assert said_by(await ended(caller.call_id), "caller") == ["What are your opening hours?"]


async def test_endless_calls_are_cut(service, ended):
    service.settings.max_call_seconds = 0.5
    async with SimulatedCaller(service.audiosocket_port) as caller:
        await asyncio.wait_for(caller.closed.wait(), 5)
    assert (await ended(caller.call_id))["status"] == "completed"
