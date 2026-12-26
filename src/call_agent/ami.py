"""Minimal Asterisk Manager client: log in, originate, notice failed calls."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from itertools import count

log = logging.getLogger(__name__)
OnFailure = Callable[[str, str], Awaitable[None]]


class AMIError(Exception):
    pass


def encode_action(fields: dict[str, str]) -> bytes:
    for key, value in fields.items():
        # A line break would let a value smuggle in a second action.
        if "\r" in value or "\n" in value:
            raise ValueError(f"line break in AMI field {key}")
    return ("".join(f"{k}: {v}\r\n" for k, v in fields.items()) + "\r\n").encode()


def decode_message(raw: bytes) -> dict[str, str]:
    lines = (line.partition(":") for line in raw.decode(errors="replace").splitlines())
    return {key.strip(): value.strip() for key, separator, value in lines if separator}


class AMIClient:
    def __init__(
        self, host: str, port: int, username: str, secret: str, on_failure: OnFailure
    ) -> None:
        self._address = (host, port)
        self._credentials = {"Username": username, "Secret": secret}
        self._on_failure = on_failure
        self._ids = count(1)
        self._replies: dict[str, asyncio.Future[dict[str, str]]] = {}
        self._writer: asyncio.StreamWriter | None = None
        self._pump: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    async def originate(self, call_id: str, channel: str) -> None:
        async with self._lock:  # concurrent calls must share one login
            if self._pump is None or self._pump.done():
                await self._connect()
        await self._request(
            {
                "Action": "Originate",
                "Channel": channel,
                "Context": "agent",
                "Exten": "s",
                "Priority": "1",
                "Timeout": "45000",
                "Async": "true",
                "Variable": f"CALL_ID={call_id}",
            },
            action_id=call_id,
        )

    async def close(self) -> None:
        if self._pump:
            self._pump.cancel()
        if self._writer:
            self._writer.close()

    async def _connect(self) -> None:
        await self.close()
        try:
            async with asyncio.timeout(5):
                reader, self._writer = await asyncio.open_connection(*self._address)
                await reader.readline()  # banner
        except (OSError, TimeoutError) as error:
            raise AMIError(f"cannot reach Asterisk: {error}") from error
        self._pump = asyncio.create_task(self._read(reader))
        await self._request({"Action": "Login", **self._credentials, "Events": "call"})

    async def _request(self, fields: dict[str, str], action_id: str | None = None) -> None:
        assert self._writer is not None
        action_id = action_id or f"request-{next(self._ids)}"
        payload = encode_action({**fields, "ActionID": action_id})
        reply = self._replies[action_id] = asyncio.get_running_loop().create_future()
        try:
            self._writer.write(payload)
            async with asyncio.timeout(5):
                await self._writer.drain()
                message = await reply
        except (OSError, TimeoutError) as error:
            raise AMIError(f"no answer from Asterisk to {fields['Action']}") from error
        finally:
            self._replies.pop(action_id, None)
        if message.get("Response") != "Success":
            raise AMIError(f"{fields['Action']} refused: {message.get('Message')}")

    async def _read(self, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                message = decode_message(await reader.readuntil(b"\r\n\r\n"))
                action_id = message.get("ActionID", "")
                if "Response" in message and "Event" not in message:
                    reply = self._replies.get(action_id)
                    if reply and not reply.done():
                        reply.set_result(message)
                elif (
                    message.get("Event") == "OriginateResponse"
                    and message.get("Response") == "Failure"
                ):
                    await self._on_failure(action_id, message.get("Reason", ""))
        except (asyncio.IncompleteReadError, ConnectionError):
            log.warning("AMI connection lost, will reconnect on the next call")
        finally:
            for reply in self._replies.values():
                if not reply.done():
                    reply.set_exception(ConnectionError("AMI connection lost"))
