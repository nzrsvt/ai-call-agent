"""One set of plain functions over a Session, usable from both worlds.

The phone service is asynchronous, Celery workers are not. Everything that touches the
database is a function taking a `Session`, and these two helpers run it in a transaction.
"""

from collections.abc import Callable
from typing import Concatenate, ParamSpec, TypeVar

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import ConnectionPoolEntry

from .models import Base

P = ParamSpec("P")
T = TypeVar("T")
Query = Callable[Concatenate[Session, P], T]


def _prepare_sqlite(engine: Engine) -> None:
    if engine.dialect.name != "sqlite":
        return

    @event.listens_for(engine, "connect")
    def configure(connection: DBAPIConnection, _: ConnectionPoolEntry) -> None:
        cursor = connection.cursor()
        for pragma in ("journal_mode=WAL", "busy_timeout=5000", "foreign_keys=ON"):
            cursor.execute(f"PRAGMA {pragma}")
        cursor.close()


class AsyncDatabase:
    def __init__(self, url: str) -> None:
        self._engine = create_async_engine(
            url.replace("sqlite://", "sqlite+aiosqlite://"), pool_pre_ping=True
        )
        _prepare_sqlite(self._engine.sync_engine)
        self._sessions = async_sessionmaker(self._engine, expire_on_commit=False)

    async def run(self, query: Query[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        async with self._sessions.begin() as session:
            return await session.run_sync(query, *args, **kwargs)

    async def create_tables(self) -> None:
        """For the demo. A server uses the migrations."""
        async with self._engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    async def close(self) -> None:
        await self._engine.dispose()


class Database:
    def __init__(self, url: str) -> None:
        self._engine = create_engine(url, pool_pre_ping=True)
        _prepare_sqlite(self._engine)
        self._sessions = sessionmaker(self._engine, expire_on_commit=False)

    def run(self, query: Query[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        with self._sessions.begin() as session:
            return query(session, *args, **kwargs)

    def close(self) -> None:
        self._engine.dispose()
