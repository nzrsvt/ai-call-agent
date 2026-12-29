"""Keeps campaigns going: calls the next person whenever a line is free, and cleans up."""

import asyncio
import logging
import time

from . import campaigns
from .campaigns import NextCall
from .models import now
from .service import CallRejected, CallService

log = logging.getLogger(__name__)
HEARTBEAT = 10.0  # well below campaigns.LEASE


class Dispatcher:
    def __init__(self, service: CallService, poll: float = 1.0, rest: float = 30.0) -> None:
        self._service, self._db = service, service.db
        self._poll = poll
        self._rest = rest  # after a failure on our side, other calls would fail as well
        self._resting_until = 0.0
        self._placing: set[asyncio.Task[None]] = set()
        self._loops: list[asyncio.Task[None]] = []

    def start(self) -> None:
        self._loops = [
            asyncio.create_task(self._repeat(self._call_people, self._poll)),
            asyncio.create_task(self._repeat(self._clean_up, self._poll)),
            asyncio.create_task(self._repeat(self._renew, HEARTBEAT)),
        ]

    async def stop(self) -> None:
        """First no new calls, then wait for those that are being placed."""
        for loop in self._loops:
            loop.cancel()
        await asyncio.gather(*self._loops, *self._placing, return_exceptions=True)

    async def _repeat(self, step, every: float) -> None:  # type: ignore[no-untyped-def]
        while True:
            try:
                await step()
            except Exception:  # the database may be away for a moment
                log.exception("%s failed, trying again", step.__name__)
            await asyncio.sleep(every)

    async def _call_people(self) -> None:
        limit = self._service.settings.max_concurrent_calls
        while self._service.active_calls < limit and time.monotonic() >= self._resting_until:
            call = await self._db.run(campaigns.claim_call, now())
            if call is None:
                return
            self._service.reserve(call.call_id)
            task = asyncio.create_task(self._place(call))
            self._placing.add(task)
            task.add_done_callback(self._placing.discard)

    async def _place(self, call: NextCall) -> None:
        greeting = f"Hello! {self._service.introduction} {call.opening}"
        try:
            await self._service.dial(call.call_id, call.number, call.purpose, greeting)
        except CallRejected as error:
            log.warning("Call %s was not placed: %s", call.call_id, error)
            self._resting_until = time.monotonic() + self._rest
        except Exception:
            log.exception("Placing call %s failed", call.call_id)

    async def _renew(self) -> None:
        if ids := self._service.call_ids:
            await self._db.run(campaigns.renew_leases, ids)

    async def _clean_up(self) -> None:
        if lost := await self._db.run(campaigns.recover_lost_calls):
            log.warning("%d calls were lost in a crash", lost)
        for job, key in await self._db.run(
            campaigns.due_jobs, bool(self._service.settings.crm_url)
        ):
            await self._service.add_job(job, key)
        await self._db.run(campaigns.finish_campaigns)
