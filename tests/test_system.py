"""Everything together, with simulated phones instead of Asterisk."""

import asyncio

from sqlalchemy import select

from call_agent import campaigns
from call_agent.analysis import KeywordAnalyst
from call_agent.db import Database
from call_agent.dispatcher import Dispatcher
from call_agent.jobs import JobRunner, LocalJobs
from call_agent.models import Call, Campaign
from call_agent.service import CallService
from call_agent.simulation import SimulatedPhones
from call_agent.tts import ToneTTS

from .test_campaigns import db, make  # noqa: F401


async def test_a_whole_campaign(settings, db, make):  # noqa: F811
    async def voice(text):
        return b"".join([chunk async for chunk in ToneTTS().stream(text)])

    settings.allowed_prefixes = "6"
    settings.retry_busy_minutes = settings.retry_no_answer_minutes = 0.01
    phones = SimulatedPhones(voice, rings=0.1)
    settings.ami_port = await phones.start()
    runner = JobRunner(Database(settings.database_url), KeywordAnalyst(), None, settings.retries)
    service = CallService(settings, tts=ToneTTS(), jobs=LocalJobs(runner))
    dispatcher = Dispatcher(service, poll=0.1)
    campaign = make("6001", "6004", "6006", "6101", "6201", lines=3)
    await service.start()
    phones.use(service.audiosocket_port)
    dispatcher.start()
    try:
        async with asyncio.timeout(40):
            while db.run(lambda s: s.get(Campaign, campaign).status) != "finished":
                await asyncio.sleep(0.1)
    finally:
        await dispatcher.stop()
        await service.stop()
        await phones.stop()
    people = db.run(campaigns.list_contacts, campaign, None, 10, 0)
    assert {p["number"]: (p["status"], p["attempts"]) for p in people} == {
        "6001": ("done", 1),
        "6004": ("review", 1),
        "6006": ("opted_out", 1),
        "6101": ("done", 2),
        "6201": ("unreached", 2),
    }
    assert len(db.run(lambda s: s.scalars(select(Call)).all())) == 7


async def test_when_the_phone_system_is_down_nobody_loses_an_attempt(settings, db, make):  # noqa: F811
    settings.ami_port = 1
    service = CallService(settings, tts=ToneTTS())
    dispatcher = Dispatcher(service, poll=0.05, rest=30)
    campaign = make(*(str(1000 + i) for i in range(20)))
    await service.start()
    dispatcher.start()
    try:
        await asyncio.sleep(1.5)
    finally:
        await dispatcher.stop()
        await service.stop()
    people = db.run(campaigns.list_contacts, campaign, None, 50, 0)
    assert {(p["status"], p["attempts"]) for p in people} == {("waiting", 0)}
    # After the first failures it rests instead of trying everybody.
    assert len(db.run(lambda s: s.scalars(select(Call)).all())) <= 3
