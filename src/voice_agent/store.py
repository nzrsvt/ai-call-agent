import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from .session import CallResult

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    direction TEXT NOT NULL,
    number TEXT,
    purpose TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    ended_at TEXT,
    result TEXT
)
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class CallStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._db: aiosqlite.Connection

    async def open(self) -> None:
        self._db = await aiosqlite.connect(self._path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute(_SCHEMA)
        # Calls cannot survive a restart of this process.
        await self._db.execute(
            "UPDATE calls SET status = 'failed', ended_at = ? WHERE ended_at IS NULL", (_now(),)
        )
        await self._db.commit()

    async def close(self) -> None:
        await self._db.close()

    async def create(
        self, call_id: str, direction: str, number: str | None, purpose: str | None, status: str
    ) -> None:
        await self._db.execute(
            "INSERT INTO calls (id, direction, number, purpose, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (call_id, direction, number, purpose, status, _now()),
        )
        await self._db.commit()

    async def set_status(self, call_id: str, status: str) -> None:
        await self._db.execute("UPDATE calls SET status = ? WHERE id = ?", (status, call_id))
        await self._db.commit()

    async def finish(self, call_id: str, status: str, result: CallResult | None = None) -> None:
        summary = result and json.dumps(
            {
                "transcript": result.transcript,
                "interruptions": result.interruptions,
                "response_ms": result.response_ms,
            },
            ensure_ascii=False,
        )
        await self._db.execute(
            "UPDATE calls SET status = ?, ended_at = ?, result = ? WHERE id = ?",
            (status, _now(), summary, call_id),
        )
        await self._db.commit()

    async def get(self, call_id: str) -> dict[str, Any] | None:
        async with self._db.execute("SELECT * FROM calls WHERE id = ?", (call_id,)) as cursor:
            row = await cursor.fetchone()
        return self._decode(row) if row else None

    async def list(self, limit: int, offset: int) -> list[dict[str, Any]]:
        query = "SELECT * FROM calls ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?"
        async with self._db.execute(query, (limit, offset)) as cursor:
            return [self._decode(row) async for row in cursor]

    @staticmethod
    def _decode(row: aiosqlite.Row) -> dict[str, Any]:
        call = dict(row)
        call["result"] = json.loads(call["result"]) if call["result"] else None
        return call
