"""UUIDv7 identifiers (RFC 9562): time-ordered, so listings and logs sort naturally.

Python 3.12 has no ``uuid.uuid7``; this is the RFC layout: 48-bit Unix ms timestamp,
version 7, 12 random bits, variant 0b10, 62 random bits.
"""

from __future__ import annotations

import secrets
import time
import uuid


def uuid7(ms: int | None = None) -> uuid.UUID:
    timestamp = time.time_ns() // 1_000_000 if ms is None else ms
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    value = (timestamp & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76
    value |= rand_a << 64
    value |= 0b10 << 62
    value |= rand_b
    return uuid.UUID(int=value)


def new_id() -> str:
    return str(uuid7())


def is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return False
    return True
