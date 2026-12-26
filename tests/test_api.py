import asyncio
import uuid

import httpx
import pytest

from voice_agent.api import create_app
from voice_agent.demo import SimulatedCaller

KEY = {"X-API-Key": "test-key"}


@pytest.fixture
async def client(service):
    transport = httpx.ASGITransport(create_app(service))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "wrong"}])
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/calls"),
        ("GET", "/calls"),
        ("GET", f"/calls/{uuid.uuid4()}"),
        ("DELETE", f"/calls/{uuid.uuid4()}"),
    ],
)
async def test_every_call_endpoint_needs_the_key(client, method, path, headers):
    assert (await client.request(method, path, headers=headers)).status_code == 401


async def test_health_is_open(client):
    assert (await client.get("/health")).json() == {"status": "ok"}


async def test_place_and_read_a_call(client, ami):
    body = {"number": "+380 (44) 123-45-67", "purpose": "Confirm a pickup"}
    response = await client.post("/calls", json=body, headers=KEY)
    assert response.status_code == 202
    call = (await client.get(f"/calls/{response.json()['id']}", headers=KEY)).json()
    assert (call["number"], call["status"]) == ("380441234567", "dialing")
    assert len((await client.get("/calls", headers=KEY)).json()) == 1


async def test_numbers_outside_the_allowlist_are_never_dialled(client, ami):
    body = {"number": "+1 900 123 4567", "purpose": "Expensive call"}
    assert (await client.post("/calls", json=body, headers=KEY)).status_code == 409
    assert ami.originated == []


@pytest.mark.parametrize("number", ["12", "1000@evil", "1000\r\nAction: x", "٣٨٠٤٤١٢٣٤"])
async def test_malformed_numbers_are_rejected(client, number):
    body = {"number": number, "purpose": "Confirm a pickup"}
    assert (await client.post("/calls", json=body, headers=KEY)).status_code == 422


async def test_hanging_up_a_live_call(client, service, ended):
    async with SimulatedCaller(service.audiosocket_port) as caller:
        await caller.wait_for_agent(talking=True)
        response = await client.delete(f"/calls/{caller.call_id}", headers=KEY)
        assert response.status_code == 204
        await asyncio.wait_for(caller.closed.wait(), 2)
    assert (await ended(caller.call_id))["status"] == "completed"
