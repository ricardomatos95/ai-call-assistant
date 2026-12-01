"""AudioSocket wire format (no Pipecat import, so scripts start fast).

One message: 1 byte kind | 2 bytes payload length (big-endian) | payload.
  0x00 hang up · 0x01 call UUID (16 bytes) · 0x03 DTMF digit (1 byte) · 0x10 audio: signed linear
  16-bit little-endian, 8 kHz mono (20 ms = 320 bytes) · 0xff error (1 byte code).
"""

from __future__ import annotations

import asyncio
import struct

KIND_HANGUP = 0x00
KIND_UUID = 0x01
KIND_DTMF = 0x03
KIND_AUDIO = 0x10
KIND_ERROR = 0xFF

PHONE_RATE = 8000
FRAME_BYTES = 320  # 20 ms at 8 kHz, 16-bit
FRAME_SECS = 0.02


def pack(kind: int, payload: bytes = b"") -> bytes:
    return struct.pack(">BH", kind, len(payload)) + payload


async def read_message(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    head = await reader.readexactly(3)
    kind, length = struct.unpack(">BH", head)
    payload = await reader.readexactly(length) if length else b""
    return kind, payload
