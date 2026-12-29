from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import campaigns
from .campaigns import Retries, as_dict
from .db import AsyncDatabase
from .models import Call
from .session import CallResult


def _get(session: Session, call_id: str) -> dict[str, Any] | None:
    call = session.get(Call, call_id)
    return as_dict(call, "lease_until") if call else None


def _list(session: Session, limit: int, offset: int) -> list[dict[str, Any]]:
    query = select(Call).order_by(Call.created_at.desc(), Call.id).limit(limit).offset(offset)
    return [as_dict(call, "lease_until") for call in session.scalars(query)]


class CallStore:
    def __init__(self, db: AsyncDatabase, retries: Retries) -> None:
        self._db, self._retries = db, retries

    async def create(
        self, call_id: str, direction: str, number: str | None, purpose: str | None, status: str
    ) -> None:
        await self._db.run(campaigns.create_call, call_id, direction, number, purpose, status)

    async def set_status(self, call_id: str, status: str) -> None:
        await self._db.run(campaigns.set_call_status, call_id, status)

    async def finish(self, call_id: str, status: str, result: CallResult | None = None) -> bool:
        """True if the conversation has to be analysed."""
        summary: dict[str, Any] | None = None
        if result:
            summary = {
                "transcript": result.transcript,
                "interruptions": result.interruptions,
                "response_ms": result.response_ms,
            }
        return await self._db.run(campaigns.finish_call, call_id, status, summary, self._retries)

    async def get(self, call_id: str) -> dict[str, Any] | None:
        return await self._db.run(_get, call_id)

    async def list(self, limit: int, offset: int) -> list[dict[str, Any]]:
        return await self._db.run(_list, limit, offset)
