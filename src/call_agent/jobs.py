"""Slow work after a call: reading the transcript, telling the CRM.

A job is a name and an id. Everything else is in the database, so running a job twice, or
losing it, does no harm.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import time
from typing import Protocol

import httpx

from . import campaigns
from .analysis import Analyst, KeywordAnalyst, OpenAIAnalyst
from .campaigns import Message, Retries
from .config import Settings
from .db import Database
from .outcome import verified

log = logging.getLogger(__name__)


class CRM:
    """Posts JSON signed like this: hex(hmac_sha256(secret, "<timestamp>.<body>"))."""

    def __init__(self, url: str, secret: str, transport: httpx.BaseTransport | None = None) -> None:
        self._url, self._secret = url, secret.encode()
        self._client = httpx.Client(timeout=10, transport=transport)

    def send(self, message: Message) -> None:
        body = json.dumps(message.body, ensure_ascii=False).encode()
        timestamp = str(int(time.time()))
        signature = hmac.new(self._secret, f"{timestamp}.".encode() + body, hashlib.sha256)
        response = self._client.post(
            self._url,
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Webhook-Id": message.id,  # the same for every try, to recognise repeats
                "X-Webhook-Timestamp": timestamp,
                "X-Webhook-Signature": signature.hexdigest(),
            },
        )
        if not response.is_success:
            raise httpx.HTTPError(f"The CRM answered {response.status_code}")


class JobRunner:
    def __init__(self, db: Database, analyst: Analyst, crm: CRM | None, retries: Retries) -> None:
        self._db, self._analyst, self._crm, self._retries = db, analyst, crm, retries

    @classmethod
    def from_settings(cls, settings: Settings) -> "JobRunner":
        analyst: Analyst = KeywordAnalyst()
        if settings.brain == "openai":
            analyst = OpenAIAnalyst(settings.openai_api_key, settings.analysis_model)
        crm = CRM(settings.crm_url, settings.crm_secret) if settings.crm_url else None
        return cls(Database(settings.database_url), analyst, crm, settings.retries)

    def run(self, job: str, key: str) -> None:
        {"analyse": self.analyse, "deliver": self.deliver}[job](key)

    def analyse(self, call_id: str) -> None:
        # The transaction is not kept open while the model is thinking.
        talk = self._db.run(campaigns.load_talk, call_id)
        if talk is None:
            return
        try:
            outcome = verified(self._analyst.analyse(talk), talk.transcript, talk.at)
        except (httpx.HTTPError, LookupError, TypeError, ValueError):
            log.exception("Could not analyse call %s", call_id)
            self._db.run(campaigns.analysis_failed, call_id)
        else:
            self._db.run(campaigns.apply_outcome, call_id, outcome, self._retries)

    def deliver(self, delivery_id: str) -> None:
        if self._crm is None:
            return
        message = self._db.run(campaigns.take_delivery, delivery_id)
        if message is None:
            return
        error = ""
        try:
            self._crm.send(message)
        except httpx.HTTPError as problem:
            error = str(problem) or type(problem).__name__
            log.warning("Delivery %s failed: %s", delivery_id, error)
        self._db.run(campaigns.delivery_done, delivery_id, error)

    def close(self) -> None:
        self._db.close()


class Jobs(Protocol):
    async def add(self, job: str, key: str) -> None: ...

    async def close(self) -> None: ...


class LocalJobs:
    """Runs jobs in threads of this process. For the demo, which has no Redis."""

    def __init__(self, runner: JobRunner) -> None:
        self._runner = runner
        self._tasks: set[asyncio.Task[None]] = set()

    async def add(self, job: str, key: str) -> None:
        task = asyncio.create_task(asyncio.to_thread(self._runner.run, job, key))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def close(self) -> None:
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._runner.close()
