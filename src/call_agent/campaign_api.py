from datetime import time
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import campaigns
from .campaigns import NotAllowed, as_dict, normalize_number
from .db import P, T
from .db import Query as DatabaseQuery
from .models import Campaign, ContactStatus, DoNotCall, now
from .service import CallService

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class CampaignRequest(BaseModel):
    name: Text = Field(max_length=100, examples=["Bikes ready for pickup"])
    purpose: Text = Field(
        max_length=500,
        examples=["Tell {name} that their {bike} is repaired and agree on a pickup time"],
    )
    opening: Text = Field(
        max_length=300,
        description="Said right after the agent has introduced itself as an AI assistant",
        examples=["{name}, your {bike} is ready. When would you like to pick it up?"],
    )
    lines: int = Field(default=2, ge=1, le=50)
    max_attempts: int = Field(default=3, ge=1, le=5)
    opens: time = time(9)
    closes: time = time(18)
    timezone: str = "Europe/Kyiv"

    @field_validator("timezone")
    @classmethod
    def known(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (LookupError, ValueError, OSError) as error:
            raise ValueError("unknown time zone") from error
        return value

    @model_validator(mode="after")
    def hours_in_order(self) -> "CampaignRequest":
        if self.opens.tzinfo or self.closes.tzinfo or self.opens >= self.closes:
            raise ValueError("`opens` must be before `closes`, without an offset")
        return self


class Decision(BaseModel):
    call_again: bool


class BlockRequest(BaseModel):
    number: str
    reason: Text = Field(default="Added by hand", max_length=300)


def _create(session: Session, request: CampaignRequest) -> dict[str, Any]:
    campaign = Campaign(**request.model_dump())
    session.add(campaign)
    session.flush()
    return as_dict(campaign)


def _blocked(session: Session) -> list[dict[str, Any]]:
    rows = session.scalars(select(DoNotCall).order_by(DoNotCall.created_at.desc()))
    return [as_dict(row) for row in rows]


def _unblock(session: Session, number: str) -> None:
    if (row := session.get(DoNotCall, number)) is None:
        raise LookupError("This number is not on the list")
    session.delete(row)


def campaign_routes(service: CallService) -> APIRouter:
    router = APIRouter()

    async def run(query: DatabaseQuery[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        try:
            return await service.db.run(query, *args, **kwargs)
        except LookupError as error:
            raise HTTPException(404, str(error)) from error
        except NotAllowed as error:
            raise HTTPException(409, str(error)) from error

    @router.post("/campaigns", status_code=201)
    async def create(request: CampaignRequest) -> dict[str, Any]:
        return await run(_create, request)

    @router.get("/campaigns")
    async def overview() -> list[dict[str, Any]]:
        return await run(campaigns.overview)

    @router.post("/campaigns/{campaign_id}/contacts")
    async def add_contacts(
        campaign_id: int, table: Annotated[str, Body(media_type="text/csv", max_length=5_000_000)]
    ) -> dict[str, Any]:
        """A CSV table with the columns `number` and `name`. Other columns can be used as
        {placeholders} in the purpose and the opening."""
        allowed = service.settings.allows
        return campaigns.report(await run(campaigns.add_contacts, campaign_id, table, allowed))

    @router.get("/campaigns/{campaign_id}/contacts")
    async def contacts(
        campaign_id: int,
        status: ContactStatus | None = None,
        limit: Annotated[int, Query(ge=1, le=500)] = 100,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict[str, Any]]:
        return await run(campaigns.list_contacts, campaign_id, status, limit, offset)

    @router.post("/campaigns/{campaign_id}/start", status_code=204)
    async def start(campaign_id: int) -> None:
        await run(campaigns.start, campaign_id)

    @router.post("/campaigns/{campaign_id}/pause", status_code=204)
    async def pause(campaign_id: int) -> None:
        await run(campaigns.pause, campaign_id)

    @router.post("/campaigns/{campaign_id}/stop", status_code=204)
    async def stop(campaign_id: int) -> None:
        await run(campaigns.stop, campaign_id)

    @router.get("/contacts/{contact_id}")
    async def contact(contact_id: int) -> dict[str, Any]:
        """One person with all calls, transcripts and messages to the CRM."""
        return await run(campaigns.contact_details, contact_id)

    @router.post("/contacts/{contact_id}/decision", status_code=204)
    async def decide(contact_id: int, decision: Decision) -> None:
        await run(campaigns.resolve, contact_id, decision.call_again, now())

    @router.get("/do-not-call")
    async def blocked() -> list[dict[str, Any]]:
        return await run(_blocked)

    @router.post("/do-not-call", status_code=204)
    async def block(request: BlockRequest) -> None:
        number = normalize_number(request.number)
        if number is None:
            raise HTTPException(422, "expected 3 to 15 digits")
        await run(campaigns.block_number, number, request.reason)

    @router.delete("/do-not-call/{number}", status_code=204)
    async def unblock(number: str) -> None:
        await run(_unblock, number)

    return router
