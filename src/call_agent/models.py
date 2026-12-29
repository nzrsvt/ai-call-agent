"""What is stored. The queue of calls is the `contacts` table itself."""

from datetime import UTC, datetime, time
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    DateTime,
    Dialect,
    ForeignKey,
    Index,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator[datetime]):
    """SQLite forgets time zones. PostgreSQL does not need the help."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value and value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value and (value if value.tzinfo else value.replace(tzinfo=UTC))


class CampaignStatus(StrEnum):
    DRAFT = "draft"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"  # for good
    FINISHED = "finished"


class ContactStatus(StrEnum):
    WAITING = "waiting"  # to be called at `due_at`
    CALLING = "calling"
    ANALYSING = "analysing"  # the call is over, its result is being worked out
    DONE = "done"
    REVIEW = "review"  # a person has to look at it
    UNREACHED = "unreached"  # all attempts are used up
    OPTED_OUT = "opted_out"


OPEN = (ContactStatus.WAITING, ContactStatus.CALLING, ContactStatus.ANALYSING)


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"


class Base(DeclarativeBase):
    type_annotation_map = {  # noqa: RUF012
        datetime: UTCDateTime,
        dict[str, Any]: JSON,
        CampaignStatus: String(20),
        ContactStatus: String(20),
        DeliveryStatus: String(20),
    }


class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    purpose: Mapped[str] = mapped_column(String(500))
    opening: Mapped[str] = mapped_column(String(300))  # said right after the agent's name
    status: Mapped[CampaignStatus] = mapped_column(default=CampaignStatus.DRAFT)
    lines: Mapped[int]  # simultaneous calls
    max_attempts: Mapped[int]
    opens: Mapped[time]
    closes: Mapped[time]
    timezone: Mapped[str] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(default=now)


class Contact(Base):
    __tablename__ = "contacts"
    __table_args__ = (
        UniqueConstraint("campaign_id", "number"),
        Index("ix_contacts_queue", "campaign_id", "status", "due_at"),
        # The last line of defence: no number is ever on two campaign calls at once.
        Index(
            "uq_contacts_number_calling",
            "number",
            unique=True,
            postgresql_where=text("status = 'calling'"),
            sqlite_where=text("status = 'calling'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("campaigns.id", ondelete="CASCADE"))
    number: Mapped[str] = mapped_column(String(15))
    name: Mapped[str] = mapped_column(String(100))
    fields: Mapped[dict[str, Any]]  # other CSV columns, usable as {placeholders}
    status: Mapped[ContactStatus] = mapped_column(default=ContactStatus.WAITING)
    # When to call next or, while analysing, when to try the analysis again.
    due_at: Mapped[datetime] = mapped_column(default=now)
    attempts: Mapped[int] = mapped_column(default=0)
    analysis_attempts: Mapped[int] = mapped_column(default=0)
    call_id: Mapped[str | None] = mapped_column(String(36))  # the latest call
    outcome: Mapped[dict[str, Any] | None]
    note: Mapped[str] = mapped_column(String(300), default="")  # why it is where it is


class Call(Base):
    __tablename__ = "calls"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    contact_id: Mapped[int | None] = mapped_column(
        ForeignKey("contacts.id", ondelete="SET NULL"), index=True
    )
    direction: Mapped[str] = mapped_column(String(10))
    number: Mapped[str | None] = mapped_column(String(15))
    purpose: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(default=now, index=True)
    ended_at: Mapped[datetime | None]
    # Renewed while the process that runs the call is alive. If it runs out, the process died.
    lease_until: Mapped[datetime]
    result: Mapped[dict[str, Any] | None]


class DoNotCall(Base):
    __tablename__ = "do_not_call"

    number: Mapped[str] = mapped_column(String(15), primary_key=True)
    reason: Mapped[str] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(default=now)


class Delivery(Base):
    """A message to the CRM, stored in the same transaction as the result it is about."""

    __tablename__ = "deliveries"
    __table_args__ = (Index("ix_deliveries_queue", "status", "due_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    contact_id: Mapped[int] = mapped_column(
        ForeignKey("contacts.id", ondelete="CASCADE"), index=True
    )
    body: Mapped[dict[str, Any]]
    status: Mapped[DeliveryStatus] = mapped_column(default=DeliveryStatus.PENDING)
    attempts: Mapped[int] = mapped_column(default=0)
    due_at: Mapped[datetime] = mapped_column(default=now)
    error: Mapped[str] = mapped_column(String(300), default="")
