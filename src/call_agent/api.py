import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Security
from fastapi.responses import FileResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, field_validator

from .campaign_api import campaign_routes
from .campaigns import normalize_number
from .dispatcher import Dispatcher
from .service import CallRejected, CallService


class CallRequest(BaseModel):
    number: str = Field(examples=["+380441234567"])
    purpose: str = Field(min_length=5, max_length=500, examples=["Confirm tomorrow's bike pickup"])
    greeting: str | None = Field(default=None, min_length=2, max_length=300)

    @field_validator("number")
    @classmethod
    def normalize(cls, value: str) -> str:
        if (number := normalize_number(value)) is None:
            raise ValueError("expected 3 to 15 digits")
        return number


def create_app(service: CallService, on_start: Callable[[], None] | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        dispatcher = Dispatcher(service)
        await service.start()
        if on_start:
            on_start()
        dispatcher.start()
        yield
        await dispatcher.stop()
        await service.stop()

    header = APIKeyHeader(name="X-API-Key", auto_error=False)

    def authorize(key: Annotated[str | None, Security(header)]) -> None:
        expected = service.settings.api_key
        if not expected or not secrets.compare_digest((key or "").encode(), expected.encode()):
            raise HTTPException(401, "Invalid or missing API key")

    app = FastAPI(title="AI call agent", lifespan=lifespan)
    protected = [Depends(authorize)]
    app.include_router(campaign_routes(service), dependencies=protected)

    @app.get("/", include_in_schema=False)
    async def panel() -> FileResponse:
        """Asks for the API key itself, the page alone holds nothing secret."""
        headers = {"X-Frame-Options": "DENY", "Cache-Control": "no-cache"}
        return FileResponse(Path(__file__).with_name("panel.html"), headers=headers)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/calls", status_code=202, dependencies=protected)
    async def place_call(request: CallRequest) -> dict[str, str]:
        try:
            call_id = await service.place_call(request.number, request.purpose, request.greeting)
        except CallRejected as error:
            raise HTTPException(409, str(error)) from error
        return {"id": call_id}

    @app.get("/calls", dependencies=protected)
    async def list_calls(
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[dict[str, Any]]:
        return await service.store.list(limit, offset)

    @app.get("/calls/{call_id}", dependencies=protected)
    async def get_call(call_id: UUID) -> dict[str, Any]:
        if call := await service.store.get(str(call_id)):
            return call
        raise HTTPException(404, "No such call")

    @app.delete("/calls/{call_id}", status_code=204, dependencies=protected)
    async def hang_up(call_id: UUID) -> None:
        if not service.hang_up(str(call_id)):
            raise HTTPException(404, "No such active call")

    return app
