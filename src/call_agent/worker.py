"""Celery: `celery -A call_agent.worker worker`."""

import asyncio
from functools import cache

from celery import Celery

from .config import Settings
from .jobs import JobRunner

settings = Settings()
app = Celery("call_agent", broker=settings.redis_url)
app.conf.update(
    task_ignore_result=True,  # results are in the database
    task_acks_late=True,  # a job is only done when it is finished
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_time_limit=100,  # shorter than the lease on a job
    broker_connection_retry_on_startup=True,
    broker_transport_options={"socket_timeout": 3, "socket_connect_timeout": 3},
)


@cache
def runner() -> JobRunner:
    """One per worker process, made after the fork."""
    return JobRunner.from_settings(settings)


@app.task(name="run")  # type: ignore[untyped-decorator]
def run(job: str, key: str) -> None:
    runner().run(job, key)


class CeleryJobs:
    async def add(self, job: str, key: str) -> None:
        await asyncio.to_thread(run.apply_async, (job, key), retry=False)

    async def close(self) -> None:
        pass
