"""Asterisk AudioSocket framing: 1 byte type, 2 bytes big-endian length, payload."""

import asyncio
import struct
from enum import IntEnum
from typing import NamedTuple

SAMPLE_RATE = 8000
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2  # 16-bit mono
SILENCE = bytes(FRAME_BYTES)


class Kind(IntEnum):
    HANGUP = 0x00
    UUID = 0x01
    DTMF = 0x03
    AUDIO = 0x10
    ERROR = 0xFF


class Frame(NamedTuple):
    kind: int
    payload: bytes = b""


def encode(kind: int, payload: bytes = b"") -> bytes:
    return struct.pack(">BH", kind, len(payload)) + payload


async def read_frame(reader: asyncio.StreamReader) -> Frame | None:
    """Return the next frame, or None once the peer has gone away."""
    try:
        kind, length = struct.unpack(">BH", await reader.readexactly(3))
        return Frame(kind, await reader.readexactly(length) if length else b"")
    except (asyncio.IncompleteReadError, ConnectionError):
        return None
