import hashlib
import hmac
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select, update

from call_agent import campaigns
from call_agent.analysis import KeywordAnalyst, OpenAIAnalyst
from call_agent.campaigns import Talk
from call_agent.jobs import CRM, JobRunner
from call_agent.models import Contact, Delivery, now
from call_agent.outcome import Outcome, Result, verified

from .test_campaigns import RETRIES, claim, contact, db, finish, make  # noqa: F401

NOW = datetime(2026, 12, 29, 11, 0, tzinfo=ZoneInfo("Europe/Kyiv"))


def heard(*lines):
    return [{"role": "caller", "text": line} for line in lines]


def test_a_result_needs_the_persons_own_words():
    talk = [{"role": "agent", "text": "Is tomorrow fine?"}, *heard("Well, let me think.")]
    for quote in ("", "tomorrow", "yes, tomorrow", "let me think about"):
        assert verified(Outcome(Result.CONFIRMED, "ok", quote), talk, NOW).result == "unclear"
    fine = Outcome(Result.DECLINED, "ok", "Let me  THINK")
    assert verified(fine, talk, NOW) == fine


@pytest.mark.parametrize(
    "text",
    [
        "Please stop calling me",
        "Don't call me again!",
        "never call this number again",
        "Take me off your list",
        "Не дзвоніть мені більше",
        "Більше не телефонуйте",
    ],
)
def test_do_not_call_does_not_depend_on_the_model(text):
    result = verified(Outcome(Result.CONFIRMED, "ok", text), heard(text), NOW)
    assert result.do_not_call and result.result == "declined"


@pytest.mark.parametrize(
    "text", ["Don't call me before noon", "Call me again tomorrow", "Я не дзвонила вам"]
)
def test_other_requests_are_not_a_ban(text):
    assert not verified(Outcome(Result.UNCLEAR, ""), heard(text), NOW).do_not_call


def test_impossible_times_are_dropped():
    talk = heard("call me later")
    for when in (NOW - timedelta(hours=1), NOW + timedelta(days=90), None):
        result = verified(Outcome(Result.CALLBACK, "Later", "call me later", when), talk, NOW)
        assert result.result == "person" and result.when is None


def openai(answer, seen=None):
    def respond(request):
        if seen is not None:
            seen.append(json.loads(request.content))
        if isinstance(answer, int):
            return httpx.Response(answer)
        content = answer if isinstance(answer, str) else json.dumps(answer)
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    return OpenAIAnalyst("key", "model", httpx.MockTransport(respond))


ANSWER = {
    "result": "confirmed",
    "quote": "yes",
    "date": "2026-12-30",
    "time": "17:00",
    "do_not_call": False,
    "summary": "Comes tomorrow",
}


def test_reading_the_models_answer():
    seen = []
    talk = Talk("id", "Agree on a pickup", heard("yes"), NOW)
    outcome = openai(ANSWER, seen).analyse(talk)
    assert outcome.when == datetime(2026, 12, 30, 17, 0, tzinfo=NOW.tzinfo)
    question = seen[0]["messages"][1]["content"]
    assert "Tuesday 2026-12-29 11:00" in question and "Caller: yes" in question
    for date, time in (("2026-12-30", None), ("soon", "17:00"), (None, "25:00")):
        assert openai({**ANSWER, "date": date, "time": time}).analyse(talk).when is None


@pytest.fixture
def talked(db, make):  # noqa: F811
    make("1001")
    call = claim(db)
    finish(db, call)
    return call.call_id


@pytest.mark.parametrize("answer", [500, "not json", {"result": "nonsense"}])
def test_failed_analysis_is_tried_again_and_then_given_to_a_person(db, talked, answer):  # noqa: F811
    runner = JobRunner(db, openai(answer), None, RETRIES)
    for _ in range(campaigns.ANALYSIS_ATTEMPTS - 1):
        runner.run("analyse", talked)
        assert contact(db).status == "analysing"
        assert contact(db).due_at > now()
    runner.run("analyse", talked)
    assert contact(db).status == "review"


def test_from_talk_to_signed_message(db, talked):  # noqa: F811
    received = []

    def crm(request):
        received.append(request)
        return httpx.Response(503 if len(received) == 1 else 200)

    runner = JobRunner(
        db, KeywordAnalyst(), CRM("http://crm.test", "secret", httpx.MockTransport(crm)), RETRIES
    )
    runner.run("analyse", talked)
    delivery = db.run(lambda s: s.scalar(select(Delivery)))
    runner.run("deliver", delivery.id)
    waiting = db.run(lambda s: s.get(Delivery, delivery.id))
    assert (waiting.status, waiting.error) == ("pending", "The CRM answered 503")
    db.run(lambda s: s.execute(update(Delivery).values(due_at=now())))
    assert db.run(campaigns.due_jobs, True) == [("deliver", delivery.id)]
    runner.run("deliver", delivery.id)
    runner.run("deliver", delivery.id)  # already delivered
    assert len(received) == 2

    first, second = received
    assert first.headers["X-Webhook-Id"] == second.headers["X-Webhook-Id"]
    signed = second.headers["X-Webhook-Timestamp"].encode() + b"." + second.content
    expected = hmac.new(b"secret", signed, hashlib.sha256).hexdigest()
    assert second.headers["X-Webhook-Signature"] == expected
    body = json.loads(second.content)
    assert (body["number"], body["status"], body["outcome"]["quote"]) == (
        "1001",
        "done",
        "Yes, sure",
    )


def test_a_dead_crm_is_given_up_in_the_end(db, talked):  # noqa: F811
    crm = CRM("http://crm.test", "s", httpx.MockTransport(lambda _: httpx.Response(500)))
    runner = JobRunner(db, KeywordAnalyst(), crm, RETRIES)
    runner.run("analyse", talked)
    delivery = db.run(lambda s: s.scalar(select(Delivery)))
    for _ in range(campaigns.DELIVERY_ATTEMPTS + 2):
        runner.run("deliver", delivery.id)
    final = db.run(lambda s: s.get(Delivery, delivery.id))
    assert (final.status, final.attempts) == ("failed", campaigns.DELIVERY_ATTEMPTS)
    assert contact(db).status == "done"
    assert db.run(lambda s: s.get(Contact, 1)).outcome["result"] == "confirmed"
