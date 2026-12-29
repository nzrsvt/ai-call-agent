import asyncio
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from call_agent.config import Settings
from call_agent.migrate import migrate
from call_agent.models import Base
from call_agent.service import CallService
from call_agent.tts import ToneTTS

ROOT = Path(__file__).parent.parent
POSTGRES = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture(scope="session")
def migrated():
    """The real schema, made by the migrations."""
    migrate(POSTGRES)


@pytest.fixture
def database_url(request, tmp_path):
    """PostgreSQL if TEST_DATABASE_URL is set, otherwise a file."""
    if not POSTGRES:
        return f"sqlite:///{tmp_path / 'calls.db'}"
    request.getfixturevalue("migrated")
    engine = create_engine(POSTGRES)
    with engine.begin() as connection:
        tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
        connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    engine.dispose()
    return POSTGRES


class FakeAMI:
    """Just enough of Asterisk Manager to log in and accept calls."""

    def __init__(self) -> None:
        self.actions: list[dict[str, str]] = []
        self.fail_originate = False
        self.no_answer = False
        self.late_cause = ""

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"Asterisk Call Manager/9.0.0\r\n")
        try:
            while True:
                raw = (await reader.readuntil(b"\r\n\r\n")).decode()
                action = dict(line.split(": ", 1) for line in raw.strip().split("\r\n"))
                self.actions.append(action)
                refused = self.fail_originate and action["Action"] == "Originate"
                status = "Error" if refused else "Success"
                writer.write(
                    f"Response: {status}\r\nActionID: {action['ActionID']}\r\n\r\n".encode()
                )
                if self.late_cause and action["Action"] == "Originate":
                    # A real Asterisk sometimes sends these two in this order.
                    call_id = action["ActionID"]
                    writer.write(
                        "Event: OriginateResponse\r\nResponse: Failure\r\nReason: 0\r\n"
                        f"ActionID: {call_id}\r\n\r\n".encode()
                    )
                    await asyncio.sleep(0.05)
                    writer.write(
                        "Event: UserEvent\r\nUserEvent: CallFailed\r\n"
                        f"CallID: {call_id}\r\nCause: {self.late_cause}\r\n\r\n".encode()
                    )
                if self.no_answer and action["Action"] == "Originate":
                    writer.write(
                        "Event: OriginateResponse\r\nResponse: Failure\r\nReason: 3\r\n"
                        f"ActionID: {action['ActionID']}\r\n\r\n".encode()
                    )
        except asyncio.IncompleteReadError:
            writer.close()

    @property
    def originated(self) -> list[dict[str, str]]:
        return [a for a in self.actions if a["Action"] == "Originate"]


@pytest.fixture
async def ami():
    fake = FakeAMI()
    server = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
    fake.port = server.sockets[0].getsockname()[1]
    yield fake
    server.close()


@pytest.fixture
def settings(tmp_path, ami, database_url):
    return Settings(
        _env_file=None,
        api_key="test-key",
        audiosocket_port=0,
        ami_port=ami.port,
        ami_secret="test",
        allowed_prefixes="+380, 1000",
        max_concurrent_calls=3,
        catalog_path=ROOT / "data/catalog.json",
        database_url=database_url,
        recordings_dir=tmp_path / "recordings",
    )


@pytest.fixture
async def service(settings):
    service = CallService(settings, tts=ToneTTS())
    await service.db.create_tables()
    await service.start()
    yield service
    await service.stop()


@pytest.fixture
def ended(service):
    """Wait until a call is stored as finished and return it."""

    async def wait(call_id) -> dict:
        async with asyncio.timeout(10):
            while not ((call := await service.store.get(str(call_id))) and call["ended_at"]):
                await asyncio.sleep(0.02)
        return call

    return wait
