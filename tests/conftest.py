import asyncio
from pathlib import Path

import pytest

from voice_agent.config import Settings
from voice_agent.service import CallService
from voice_agent.tts import ToneTTS

ROOT = Path(__file__).parent.parent


class FakeAMI:
    """Just enough of Asterisk Manager to log in and accept calls."""

    def __init__(self) -> None:
        self.actions: list[dict[str, str]] = []
        self.fail_originate = False
        self.no_answer = False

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
def settings(tmp_path, ami):
    return Settings(
        _env_file=None,
        api_key="test-key",
        audiosocket_port=0,
        ami_port=ami.port,
        ami_secret="test",
        allowed_prefixes="+380, 1000",
        max_concurrent_calls=3,
        catalog_path=ROOT / "data/catalog.json",
        database_path=tmp_path / "calls.db",
        recordings_dir=tmp_path / "recordings",
    )


@pytest.fixture
async def service(settings):
    service = CallService(settings, tts=ToneTTS())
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
