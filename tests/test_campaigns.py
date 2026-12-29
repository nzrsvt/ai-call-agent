"""The rules, one transaction at a time."""

import threading
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from call_agent import campaigns
from call_agent.campaigns import NotAllowed, Retries
from call_agent.db import Database
from call_agent.models import Base, Call, Campaign, Contact, Delivery, DoNotCall, now
from call_agent.outcome import Outcome, Result

from .conftest import POSTGRES

RETRIES = Retries()
TALK = {"transcript": [{"role": "caller", "text": "Yes, sure", "at": 1.0}]}
KYIV = ZoneInfo("Europe/Kyiv")


@pytest.fixture
def db(database_url):
    db = Database(database_url)
    Base.metadata.create_all(db._engine)
    yield db
    db.close()


@pytest.fixture
def make(db):
    """A running campaign with the given numbers."""

    def make(*numbers, start=True, **changes) -> int:
        def create(session):
            defaults = {
                "name": "Test",
                "purpose": "Ask {name} about the {bike}",
                "opening": "Hello {name}",
                "lines": 2,
                "max_attempts": 2,
                "opens": time.min,
                "closes": time.max,
                "timezone": "Europe/Kyiv",
            }
            campaign = Campaign(**{**defaults, **changes})
            session.add(campaign)
            session.flush()
            return campaign.id

        campaign_id = db.run(create)
        table = "number,name,bike\n" + "".join(f"{n},Person {n},red bike\n" for n in numbers)
        db.run(campaigns.add_contacts, campaign_id, table, lambda number: True)
        if start:
            db.run(campaigns.start, campaign_id)
        return campaign_id

    return make


def claim(db, at=None):
    return db.run(campaigns.claim_call, at or now())


def finish(db, call, status="completed", result=TALK):
    return db.run(campaigns.finish_call, call.call_id, status, result, RETRIES)


def contact(db, number="1001") -> Contact:
    return db.run(lambda s: s.scalar(select(Contact).where(Contact.number == number)))


def deliveries(db) -> list[dict]:
    return db.run(lambda s: [d.body for d in s.scalars(select(Delivery))])


def test_import_explains_what_it_skips(db, make):
    campaign_id = make("1001", start=False)
    db.run(campaigns.block_number, "1005", "asked")
    table = (
        "\ufeffName;Number;Bike\nAnn;+10 (02);blue\nBob;1001;red\nEve;12;red\n"
        "Kim;900555;red\n;1004;red\nZoe;1005;red\nToo;1006;red;extra;cells\n"
    )
    report = db.run(campaigns.add_contacts, campaign_id, table, lambda n: n.startswith("100"))
    assert (report.added, report.duplicates, report.do_not_call) == (2, 1, 1)
    assert [(r["line"], r["problem"]) for r in report.rejected] == [
        (4, "not a phone number"),
        (5, "not covered by ALLOWED_PREFIXES"),
        (6, "no name"),
    ]
    assert contact(db, "1002").fields == {"bike": "blue"}


def test_a_template_without_its_column_stops_the_start(db, make):
    campaign_id = make("1001", start=False, opening="Your {car} is ready")
    with pytest.raises(NotAllowed, match=r"\{car\}"):
        db.run(campaigns.start, campaign_id)


def test_templates_cannot_reach_into_objects(db, make):
    person = Contact(name="Ann", fields={"bike": "{name.__class__}"})
    assert campaigns.fill("{bike} {name.__class__}", person) == "{name.__class__} {name.__class__}"


def test_lines_are_a_limit(db, make):
    make("1001", "1002", "1003")
    first, second = claim(db), claim(db)
    assert first and second and claim(db) is None
    assert first.purpose == "Ask Person 1001 about the red bike"
    finish(db, first)
    assert claim(db).number == "1003"


def test_calling_hours_follow_the_time_zone(db, make):
    make("1001", opens=time(9), closes=time(18))
    day = datetime.now(KYIV) + timedelta(days=2)
    assert claim(db, day.replace(hour=8, minute=59)) is None
    assert claim(db, day.replace(hour=18, minute=0)) is None
    assert claim(db, day.replace(hour=9, minute=0))


def test_pause_and_stop(db, make):
    campaign_id = make("1001", "1002")
    call = claim(db)
    db.run(campaigns.pause, campaign_id)
    assert claim(db) is None
    assert finish(db, call)  # a call in progress still counts
    db.run(campaigns.start, campaign_id)
    assert claim(db)
    db.run(campaigns.stop, campaign_id)
    with pytest.raises(NotAllowed):
        db.run(campaigns.start, campaign_id)


@pytest.mark.parametrize(
    ("status", "result", "wait"),
    [
        ("busy", None, RETRIES.busy),
        ("no_answer", None, RETRIES.no_answer),
        ("unreachable", None, RETRIES.no_answer),
        ("completed", {"transcript": []}, RETRIES.no_answer),
    ],
)
def test_nobody_reached_means_another_try_later(db, make, status, result, wait):
    make("1001")
    assert not finish(db, claim(db), status, result)
    assert claim(db) is None  # not at once
    assert abs(contact(db).due_at - now() - wait) < timedelta(seconds=5)
    finish(db, claim(db, now() + wait), status, result)
    assert contact(db).status == "unreached"
    assert claim(db, now() + 10 * wait) is None
    assert [body["status"] for body in deliveries(db)] == ["unreached"]


def test_a_call_that_never_rang_does_not_use_up_an_attempt(db, make):
    make("1001", max_attempts=1)
    finish(db, claim(db), "not_placed", None)
    assert (contact(db).status, contact(db).attempts) == ("waiting", 0)
    assert claim(db, now() + timedelta(minutes=2))


def expire_leases(db):
    db.run(lambda s: s.execute(update(Call).values(lease_until=now() - timedelta(seconds=1))))


def test_after_a_crash_nobody_is_called_blindly(db, make):
    make("1001", "1002")
    ringing, untouched = claim(db), claim(db)
    db.run(campaigns.set_call_status, ringing.call_id, "dialing")
    assert db.run(campaigns.recover_lost_calls) == 0  # leases still hold
    expire_leases(db)
    assert db.run(campaigns.recover_lost_calls) == 2
    assert contact(db, ringing.number).status == "review"
    assert contact(db, untouched.number).status == "waiting"  # the phone never rang


def test_a_process_that_was_only_slow_may_still_report(db, make):
    make("1001")
    call = claim(db)
    db.run(campaigns.set_call_status, call.call_id, "active")
    expire_leases(db)
    db.run(campaigns.recover_lost_calls)
    assert finish(db, call)
    assert contact(db).status == "analysing"
    assert not finish(db, call)  # but only once


def outcome(result, **more):
    return Outcome(result, "Summary", "Yes, sure", **more)


def analysed(db, make, result, **campaign):
    make("1001", **campaign)
    call = claim(db)
    finish(db, call)
    assert db.run(campaigns.apply_outcome, call.call_id, result, RETRIES)
    assert not db.run(campaigns.apply_outcome, call.call_id, result, RETRIES)  # done twice: no harm
    return contact(db)


@pytest.mark.parametrize(
    ("result", "status"),
    [("confirmed", "done"), ("declined", "done"), ("person", "review"), ("unclear", "review")],
)
def test_results_decide_what_is_next(db, make, result, status):
    assert analysed(db, make, outcome(Result(result))).status == status
    [body] = deliveries(db)
    assert (body["status"], body["outcome"]["result"]) == (status, result)


def test_calling_back_at_the_agreed_time(db, make):
    when = now() + timedelta(hours=5)
    person = analysed(db, make, outcome(Result.CALLBACK, when=when))
    assert (person.status, person.due_at) == ("waiting", when)
    assert claim(db, when - timedelta(minutes=1)) is None
    assert claim(db, when + timedelta(minutes=1))


def test_a_callback_outside_the_hours_is_for_a_person(db, make):
    when = now() + timedelta(hours=5)
    hours = {"opens": time(0), "closes": time(23, 59, 59), "timezone": "UTC"}
    closed = {**hours, "opens": (when + timedelta(minutes=1)).time()}
    if closed["opens"] < when.time():  # just before midnight
        closed = {**hours, "closes": time(1)}
    make("1001", **hours)
    call = claim(db)
    db.run(lambda s: s.execute(update(Campaign).values(**closed)))
    finish(db, call)
    db.run(campaigns.apply_outcome, call.call_id, outcome(Result.CALLBACK, when=when), RETRIES)
    assert contact(db).status == "review"
    assert "outside the hours" in contact(db).note


def test_no_more_callbacks_than_attempts(db, make):
    result = outcome(Result.CALLBACK, when=now() + timedelta(hours=5))
    assert analysed(db, make, result, max_attempts=1).status == "review"


def test_do_not_call_holds_in_every_campaign(db, make):
    other = make("1001", "1002", start=False)
    assert analysed(db, make, outcome(Result.DECLINED, do_not_call=True)).status == "opted_out"
    db.run(campaigns.start, other)
    assert claim(db).number == "1002"
    assert claim(db) is None
    make("1001")
    assert claim(db) is None


def test_a_number_is_never_on_two_calls_at_once(db, make):
    make("1001")
    make("1001")
    first = claim(db)
    assert first and claim(db) is None
    finish(db, first)
    assert claim(db)


def test_decisions(db, make):
    person = analysed(db, make, outcome(Result.PERSON), max_attempts=1)
    db.run(campaigns.finish_campaigns)
    db.run(campaigns.resolve, person.id, True, now())
    assert claim(db)  # one more try, and the finished campaign runs again
    with pytest.raises(NotAllowed):
        db.run(campaigns.resolve, person.id, False, now())


def test_a_campaign_finishes_by_itself(db, make):
    make("1001")
    call = claim(db)
    db.run(campaigns.finish_campaigns)
    assert db.run(campaigns.overview)[0]["status"] == "running"
    finish(db, call)
    db.run(campaigns.finish_campaigns)
    assert db.run(campaigns.overview)[0]["status"] == "running"  # still being analysed
    db.run(campaigns.apply_outcome, call.call_id, outcome(Result.CONFIRMED), RETRIES)
    db.run(campaigns.finish_campaigns)
    assert db.run(campaigns.overview)[0]["status"] == "finished"


def test_lost_jobs_are_handed_out_again(db, make):
    make("1001")
    call = claim(db)
    finish(db, call)
    assert db.run(campaigns.due_jobs, True) == []  # it has just been queued
    db.run(lambda s: s.execute(update(Contact).values(due_at=now())))
    assert db.run(campaigns.due_jobs, True) == [("analyse", call.call_id)]
    assert db.run(campaigns.due_jobs, True) == []


@pytest.mark.skipif(not POSTGRES, reason="needs PostgreSQL")
def test_many_processes_share_the_queue(db, make, database_url):
    """Eight processes, two campaigns with overlapping people."""
    numbers = [str(2000 + i) for i in range(60)]
    first, second = make(*numbers, lines=3), make(*numbers[:30], lines=2)
    taken, problems, lock = [], [], threading.Lock()

    def work():
        mine = Database(database_url)
        try:
            idle = 0
            while idle < 20:
                call = claim(mine)
                if call is None:
                    idle += 1
                    continue
                idle = 0
                rows = mine.run(
                    lambda s: s.execute(
                        select(Contact.campaign_id, Contact.number).where(
                            Contact.status == "calling"
                        )
                    ).all()
                )
                busy = [row.number for row in rows]
                lines = [row.campaign_id for row in rows]
                with lock:
                    taken.append((call.call_id, call.number))
                    if len(busy) != len(set(busy)):
                        problems.append(f"one number on two calls: {sorted(busy)}")
                    if lines.count(first) > 3 or lines.count(second) > 2:
                        problems.append(f"too many lines: {lines}")
                finish(mine, call)
        except Exception as error:
            problems.append(repr(error))
        finally:
            mine.close()

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert problems == []
    assert sorted(number for _, number in taken) == sorted(numbers + numbers[:30])


def test_the_list_is_checked_again_right_before_the_call(db, make):
    make("1001")
    db.run(lambda s: s.add(DoNotCall(number="1001", reason="added in the last moment")))
    assert claim(db) is None
