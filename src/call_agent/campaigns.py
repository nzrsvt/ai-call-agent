"""The rules of calling a list of people: who is next, what happens after each call.

Every function runs inside one transaction, so a call and the state of its contact always
change together. Nothing here talks to the network.
"""

import csv
import io
import re
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, exists, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from .models import (
    OPEN,
    Call,
    Campaign,
    CampaignStatus,
    Contact,
    ContactStatus,
    Delivery,
    DeliveryStatus,
    DoNotCall,
    now,
)
from .outcome import Outcome, Result

LEASE = timedelta(seconds=30)
JOB_LEASE = timedelta(minutes=2)  # a job that has not reported back by then is started again
ANALYSIS_ATTEMPTS = 5
DELIVERY_ATTEMPTS = 8
MAX_ROWS = 10_000


@dataclass(frozen=True)
class Retries:
    busy: timedelta = timedelta(minutes=10)
    no_answer: timedelta = timedelta(hours=1)


class NotAllowed(Exception):
    """The request makes no sense right now. The message is safe to show."""


# Contacts


@dataclass
class ImportReport:
    added: int = 0
    duplicates: int = 0
    do_not_call: int = 0
    rejected: list[dict[str, Any]] = field(default_factory=list)


def normalize_number(value: str) -> str | None:
    digits = re.sub(r"[\s().+-]", "", value)
    return digits if re.fullmatch(r"[0-9]{3,15}", digits) else None


def fill(template: str, contact: Contact) -> str:
    """Replaces {placeholders}. Not str.format, which would let a template reach attributes."""
    values = {"name": contact.name, **contact.fields}
    return re.sub(r"\{(\w+)\}", lambda match: str(values.get(match[1], match[0])), template)


def add_contacts(
    session: Session, campaign_id: int, table: str, allowed: Callable[[str], bool]
) -> ImportReport:
    campaign = _campaign(session, campaign_id, lock=True)
    if campaign.status in (CampaignStatus.STOPPED, CampaignStatus.FINISHED):
        raise NotAllowed("This campaign is over")
    header = table.partition("\n")[0]
    reader = csv.DictReader(
        io.StringIO(table.lstrip("\ufeff"), newline=""),
        delimiter=max(",;\t", key=header.count),
        restkey="",
        restval="",
    )
    columns = [(name or "").strip().lower() for name in reader.fieldnames or ()]
    if "number" not in columns or "name" not in columns:
        raise NotAllowed("The table needs the columns `number` and `name`")
    reader.fieldnames = columns

    known = set(session.scalars(select(Contact.number).where(Contact.campaign_id == campaign_id)))
    blocked = set(session.scalars(select(DoNotCall.number)))
    report = ImportReport()
    try:
        rows = list(reader)
    except csv.Error as error:
        raise NotAllowed(f"The table cannot be read: {error}") from error
    if len(rows) > MAX_ROWS:
        raise NotAllowed(f"At most {MAX_ROWS} rows at a time")
    for line, row in enumerate(rows, start=2):
        cells = {k: v.strip() for k, v in row.items() if k and isinstance(v, str)}
        number, name = normalize_number(cells.pop("number")), cells.pop("name")
        problem = (
            "not a phone number"
            if number is None
            else "not covered by ALLOWED_PREFIXES"
            if not allowed(number)
            else "no name"
            if not name
            else "too long"
            if len(name) > 100 or any(len(value) > 200 for value in cells.values())
            else ""
        )
        if problem or number is None:
            report.rejected.append({"line": line, "problem": problem})
        elif number in known:
            report.duplicates += 1
        else:
            known.add(number)
            contact = Contact(campaign_id=campaign_id, number=number, name=name, fields=cells)
            if number in blocked:
                contact.status, contact.note = ContactStatus.OPTED_OUT, "On the do-not-call list"
                report.do_not_call += 1
            else:
                report.added += 1
            session.add(contact)
    return report


# Campaigns


def _campaign(session: Session, campaign_id: int, lock: bool = False) -> Campaign:
    campaign = session.get(Campaign, campaign_id, with_for_update=lock)
    if campaign is None:
        raise LookupError("No such campaign")
    return campaign


def start(session: Session, campaign_id: int) -> None:
    campaign = _campaign(session, campaign_id, lock=True)
    if campaign.status not in (CampaignStatus.DRAFT, CampaignStatus.PAUSED):
        raise NotAllowed(f"This campaign is {campaign.status}")
    contacts = session.scalars(select(Contact).where(Contact.campaign_id == campaign_id)).all()
    if not contacts:
        raise NotAllowed("Add contacts first")
    for contact in contacts:
        for template in (campaign.opening, campaign.purpose):
            if missing := re.search(r"\{\w+\}", fill(template, contact)):
                raise NotAllowed(f"There is no column for {missing[0]}")
    campaign.status = CampaignStatus.RUNNING


def pause(session: Session, campaign_id: int) -> None:
    """Calls in progress go on, no new ones are made."""
    campaign = _campaign(session, campaign_id, lock=True)
    if campaign.status != CampaignStatus.RUNNING:
        raise NotAllowed(f"This campaign is {campaign.status}")
    campaign.status = CampaignStatus.PAUSED


def stop(session: Session, campaign_id: int) -> None:
    campaign = _campaign(session, campaign_id, lock=True)
    if campaign.status in (CampaignStatus.STOPPED, CampaignStatus.FINISHED):
        raise NotAllowed(f"This campaign is {campaign.status}")
    campaign.status = CampaignStatus.STOPPED


def is_open(campaign: Campaign, at: datetime) -> bool:
    local = at.astimezone(ZoneInfo(campaign.timezone)).time()
    return campaign.opens <= local < campaign.closes


def finish_campaigns(session: Session) -> None:
    unfinished = exists().where(Contact.campaign_id == Campaign.id, Contact.status.in_(OPEN))
    session.execute(
        update(Campaign)
        .where(Campaign.status == CampaignStatus.RUNNING, ~unfinished)
        .values(status=CampaignStatus.FINISHED)
    )


# Calls


@dataclass(frozen=True)
class NextCall:
    call_id: str
    number: str
    purpose: str
    opening: str


def claim_call(session: Session, at: datetime) -> NextCall | None:
    """Takes the next person to call, together with the record of the call.

    Several processes may do this at once. Each locks one campaign, and the others skip it
    instead of waiting, so the number of lines is never exceeded.
    """
    campaigns = session.scalars(
        select(Campaign)
        .where(Campaign.status == CampaignStatus.RUNNING)
        .order_by(Campaign.id)
        .with_for_update(skip_locked=True)
    )
    for campaign in campaigns:
        if not is_open(campaign, at) or _calling(session, campaign.id) >= campaign.lines:
            continue
        contact = session.scalar(
            select(Contact)
            .where(
                Contact.campaign_id == campaign.id,
                Contact.status == ContactStatus.WAITING,
                Contact.due_at <= at,
                ~_busy_elsewhere(),
                ~exists().where(DoNotCall.number == Contact.number),
            )
            .order_by(Contact.due_at, Contact.id)
            .limit(1)
            .with_for_update(skip_locked=True, of=Contact)
        )
        if contact is None:
            continue
        call_id = str(uuid.uuid4())
        try:
            with session.begin_nested():
                contact.status = ContactStatus.CALLING
                contact.attempts += 1
                contact.call_id = call_id
                contact.note = ""
        except IntegrityError:  # another campaign has just started calling the same number
            continue
        purpose = fill(campaign.purpose, contact)
        create_call(session, call_id, "outbound", contact.number, purpose, "preparing", contact.id)
        return NextCall(call_id, contact.number, purpose, fill(campaign.opening, contact))
    return None


def _calling(session: Session, campaign_id: int) -> int:
    query = select(func.count()).where(
        Contact.campaign_id == campaign_id, Contact.status == ContactStatus.CALLING
    )
    return session.scalar(query) or 0


def _busy_elsewhere() -> ColumnElement[bool]:
    other = aliased(Contact)
    return exists().where(other.number == Contact.number, other.status == ContactStatus.CALLING)


def create_call(
    session: Session,
    call_id: str,
    direction: str,
    number: str | None,
    purpose: str | None,
    status: str,
    contact_id: int | None = None,
) -> None:
    session.add(
        Call(
            id=call_id,
            direction=direction,
            number=number,
            purpose=purpose,
            status=status,
            contact_id=contact_id,
            lease_until=now() + LEASE,
        )
    )
    session.flush()


def set_call_status(session: Session, call_id: str, status: str) -> None:
    session.execute(update(Call).where(Call.id == call_id).values(status=status))


def renew_leases(session: Session, call_ids: list[str]) -> None:
    session.execute(
        update(Call)
        .where(Call.id.in_(call_ids), Call.ended_at.is_(None))
        .values(lease_until=now() + LEASE)
    )


def finish_call(
    session: Session,
    call_id: str,
    status: str,
    result: dict[str, Any] | None,
    retries: Retries,
) -> bool:
    """Stores how a call ended and moves its contact on. True if there is a talk to analyse."""
    call = session.get(Call, call_id, with_for_update=True)
    if call is None or (call.ended_at and call.status != "lost"):
        return False
    call.status, call.ended_at, call.result = status, now(), result
    if call.contact_id is None:
        return False
    contact = session.get(Contact, call.contact_id, with_for_update=True)
    # A call given up as lost may still report back. Unless somebody has dealt with it since.
    waiting_for_it = (ContactStatus.CALLING, ContactStatus.REVIEW)
    if contact is None or contact.call_id != call_id or contact.status not in waiting_for_it:
        return False

    spoke = any(line["role"] == "caller" for line in (result or {}).get("transcript", ()))
    if status == "completed" and spoke:
        contact.status = ContactStatus.ANALYSING
        contact.analysis_attempts = 0
        contact.due_at = now() + JOB_LEASE
        return True
    if status == "busy":
        _call_again(session, contact, retries.busy, "The line was busy")
    elif status == "completed":
        _call_again(session, contact, retries.no_answer, "Picked up, but said nothing")
    elif status == "not_placed":  # the phone never rang, so this does not count
        contact.attempts -= 1
        contact.status, contact.due_at = ContactStatus.WAITING, now() + timedelta(minutes=1)
        contact.note = "The call could not be placed"
    elif status in ("no_answer", "unreachable"):
        note = "No answer" if status == "no_answer" else "The number is unreachable"
        _call_again(session, contact, retries.no_answer, note)
    else:
        _review(contact, "The call broke off")
    return False


def _call_again(session: Session, contact: Contact, after: timedelta, note: str) -> None:
    campaign = _campaign(session, contact.campaign_id)
    contact.note = note
    if contact.attempts >= campaign.max_attempts:
        contact.status = ContactStatus.UNREACHED
        _tell_crm(session, contact)
    else:
        contact.status, contact.due_at = ContactStatus.WAITING, now() + after


def _review(contact: Contact, note: str) -> None:
    contact.status, contact.note = ContactStatus.REVIEW, note


def recover_lost_calls(session: Session) -> int:
    """Calls whose process died. If the phone may have rung, a person decides what is next:
    calling again blindly could bother somebody who has just been talking to us."""
    lost = session.scalars(
        select(Call)
        .where(Call.ended_at.is_(None), Call.lease_until < now())
        .with_for_update(skip_locked=True)
    ).all()
    for call in lost:
        if call.status == "preparing":
            finish_call(session, call.id, "not_placed", None, Retries())
            continue
        call.status, call.ended_at = "lost", now()
        contact = session.get(Contact, call.contact_id) if call.contact_id else None
        if contact and contact.call_id == call.id and contact.status == ContactStatus.CALLING:
            _review(contact, "The server stopped during this call")
    return len(lost)


# After the call


@dataclass(frozen=True)
class Talk:
    call_id: str
    purpose: str
    transcript: list[dict[str, Any]]
    at: datetime  # local time of the campaign


def load_talk(session: Session, call_id: str) -> Talk | None:
    """The talk to analyse, or None if that has already been done."""
    contact = _analysing(session, call_id)
    call = session.get(Call, call_id)
    if contact is None or call is None or call.result is None:
        return None
    contact.analysis_attempts += 1
    contact.due_at = now() + JOB_LEASE
    zone = ZoneInfo(_campaign(session, contact.campaign_id).timezone)
    at = call.created_at.astimezone(zone)
    return Talk(call_id, call.purpose or "", call.result["transcript"], at)


def _analysing(session: Session, call_id: str) -> Contact | None:
    return session.scalar(
        select(Contact)
        .where(Contact.call_id == call_id, Contact.status == ContactStatus.ANALYSING)
        .with_for_update()
    )


def analysis_failed(session: Session, call_id: str) -> None:
    contact = _analysing(session, call_id)
    if contact is None:
        return
    if contact.analysis_attempts >= ANALYSIS_ATTEMPTS:
        _review(contact, "The conversation could not be analysed")
        _tell_crm(session, contact)
    else:
        contact.due_at = now() + timedelta(seconds=10 * 3 ** (contact.analysis_attempts - 1))


def apply_outcome(session: Session, call_id: str, outcome: Outcome, retries: Retries) -> bool:
    """False if somebody else was faster."""
    contact = _analysing(session, call_id)
    if contact is None:
        return False
    contact.outcome = outcome.as_json()
    contact.note = outcome.summary[:300]
    if outcome.do_not_call:
        block_number(session, contact.number, "Asked during a call not to be called again")
        contact.status = ContactStatus.OPTED_OUT
    elif outcome.result == Result.VOICEMAIL:
        _call_again(session, contact, retries.no_answer, "Voicemail")
        return True  # nothing to report yet, or reported just now
    elif outcome.result == Result.CALLBACK and outcome.when:
        campaign = _campaign(session, contact.campaign_id)
        if contact.attempts >= campaign.max_attempts:
            _review(contact, "Asked for another call, but all attempts are used up")
        elif not is_open(campaign, outcome.when):
            _review(contact, "Asked for a call outside the hours of the campaign")
        else:
            contact.status, contact.due_at = ContactStatus.WAITING, outcome.when
            return True
    elif outcome.result in (Result.CONFIRMED, Result.DECLINED):
        contact.status = ContactStatus.DONE
    else:
        contact.status = ContactStatus.REVIEW
    _tell_crm(session, contact)
    return True


def resolve(session: Session, contact_id: int, call_again: bool, at: datetime) -> None:
    """What a person decided about a contact in review."""
    contact = session.get(Contact, contact_id, with_for_update=True)
    if contact is None:
        raise LookupError("No such contact")
    if contact.status != ContactStatus.REVIEW:
        raise NotAllowed("This contact does not need a decision any more")
    if not call_again:
        contact.status = ContactStatus.DONE
        return
    campaign = _campaign(session, contact.campaign_id, lock=True)
    if campaign.status == CampaignStatus.STOPPED:
        raise NotAllowed("This campaign is stopped")
    if campaign.status == CampaignStatus.FINISHED:
        campaign.status = CampaignStatus.RUNNING
    contact.status, contact.due_at = ContactStatus.WAITING, at
    # One more try, even if the attempts were used up.
    contact.attempts = min(contact.attempts, campaign.max_attempts - 1)


# Do not call


def block_number(session: Session, number: str, reason: str) -> None:
    if session.get(DoNotCall, number) is None:
        try:
            with session.begin_nested():
                session.add(DoNotCall(number=number, reason=reason))
        except IntegrityError:
            pass  # somebody else has just added it
    session.execute(
        update(Contact)
        .where(
            Contact.number == number,
            Contact.status.in_((ContactStatus.WAITING, ContactStatus.REVIEW)),
        )
        .values(status=ContactStatus.OPTED_OUT, note="On the do-not-call list")
    )


def is_blocked(session: Session, number: str) -> bool:
    return session.get(DoNotCall, number) is not None


# Messages to the CRM


def _tell_crm(session: Session, contact: Contact) -> None:
    outcome = contact.outcome or {}
    session.add(
        Delivery(
            id=str(uuid.uuid4()),
            contact_id=contact.id,
            body={
                "campaign_id": contact.campaign_id,
                "contact_id": contact.id,
                "call_id": contact.call_id,
                "number": contact.number,
                "name": contact.name,
                "fields": contact.fields,
                "status": contact.status,
                "note": contact.note,
                "outcome": outcome or None,
            },
        )
    )


@dataclass(frozen=True)
class Message:
    id: str
    body: dict[str, Any]


def take_delivery(session: Session, delivery_id: str) -> Message | None:
    delivery = session.get(Delivery, delivery_id, with_for_update=True)
    if delivery is None or delivery.status != DeliveryStatus.PENDING:
        return None
    delivery.attempts += 1
    delivery.due_at = now() + JOB_LEASE
    return Message(delivery.id, delivery.body)


def delivery_done(session: Session, delivery_id: str, error: str = "") -> None:
    delivery = session.get(Delivery, delivery_id, with_for_update=True)
    if delivery is None or delivery.status != DeliveryStatus.PENDING:
        return
    delivery.error = error[:300]
    if not error:
        delivery.status = DeliveryStatus.DELIVERED
    elif delivery.attempts >= DELIVERY_ATTEMPTS:
        delivery.status = DeliveryStatus.FAILED
    else:
        delivery.due_at = now() + timedelta(seconds=5 * 3 ** (delivery.attempts - 1))


def due_jobs(session: Session, deliver: bool) -> list[tuple[str, str]]:
    """Work for the background workers. The queue only carries ids: if Redis loses one, the
    lease runs out here and the job is handed out again."""
    jobs = []
    for contact in session.scalars(
        select(Contact)
        .where(Contact.status == ContactStatus.ANALYSING, Contact.due_at <= now())
        .limit(100)
        .with_for_update(skip_locked=True)
    ):
        contact.due_at = now() + JOB_LEASE
        jobs.append(("analyse", contact.call_id or ""))
    if deliver:
        for delivery in session.scalars(
            select(Delivery)
            .where(Delivery.status == DeliveryStatus.PENDING, Delivery.due_at <= now())
            .limit(100)
            .with_for_update(skip_locked=True)
        ):
            delivery.due_at = now() + JOB_LEASE
            jobs.append(("deliver", delivery.id))
    return jobs


# Reading


def as_dict(row: Any, *skip: str) -> dict[str, Any]:
    return {c.key: getattr(row, c.key) for c in row.__table__.columns if c.key not in skip}


def overview(session: Session) -> list[dict[str, Any]]:
    counts: dict[int, dict[str, int]] = {}
    grouped = select(Contact.campaign_id, Contact.status, func.count()).group_by(
        Contact.campaign_id, Contact.status
    )
    for campaign_id, status, count in session.execute(grouped):
        counts.setdefault(campaign_id, {})[status] = count
    campaigns = session.scalars(select(Campaign).order_by(Campaign.id.desc()))
    return [
        as_dict(c) | {"contacts": counts.get(c.id, {}), "open_now": is_open(c, now())}
        for c in campaigns
    ]


def list_contacts(
    session: Session, campaign_id: int, status: ContactStatus | None, limit: int, offset: int
) -> list[dict[str, Any]]:
    _campaign(session, campaign_id)
    query = select(Contact).where(Contact.campaign_id == campaign_id).order_by(Contact.id)
    if status:
        query = query.where(Contact.status == status)
    return [as_dict(c) for c in session.scalars(query.limit(limit).offset(offset))]


def contact_details(session: Session, contact_id: int) -> dict[str, Any]:
    contact = session.get(Contact, contact_id)
    if contact is None:
        raise LookupError("No such contact")
    calls = session.scalars(
        select(Call).where(Call.contact_id == contact_id).order_by(Call.created_at)
    )
    deliveries = session.scalars(select(Delivery).where(Delivery.contact_id == contact_id))
    return as_dict(contact) | {
        "calls": [as_dict(call, "lease_until") for call in calls],
        "deliveries": [as_dict(d, "body", "contact_id") for d in deliveries],
    }


def report(result: ImportReport) -> dict[str, Any]:
    return asdict(result)
