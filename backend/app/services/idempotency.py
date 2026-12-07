"""Idempotency-Key handling for uploads (docs/03-api-spec.md#idempotency).

State per (principal, key) is a JSON string:
  {"state": "pending", "fingerprint": ...}            while the first request runs
  {"state": "done", "fingerprint": ..., "response": ...} after it succeeded
A pending entry expires quickly so a crashed request cannot block the key forever;
a failed request deletes its entry so the client can retry with the same key.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis

from app.domain.errors import IdempotencyInProgress, IdempotencyKeyMismatch, ValidationFailed
from app.infra.redis.keys import Keys

PENDING_TTL_SECONDS = 300
_KEY_RE = re.compile(r"^[\x21-\x7e]{1,255}$")


def validate_key(key: str) -> str:
    if not _KEY_RE.fullmatch(key):
        raise ValidationFailed(
            "Idempotency-Key must be 1-255 printable ASCII characters without spaces.",
            errors=[{"loc": ["header", "Idempotency-Key"], "msg": "invalid format"}],
        )
    return key


@dataclass(frozen=True, slots=True)
class Replay:
    response: dict[str, Any]


class IdempotencyStore:
    def __init__(self, redis: Redis, keys: Keys, ttl_seconds: int) -> None:
        self._redis = redis
        self._keys = keys
        self._ttl = ttl_seconds

    async def begin(self, principal: str, key: str, fingerprint: str) -> Replay | None:
        """Claim the key, or return the stored response for a completed identical request."""
        redis_key = self._keys.idempotency(principal, key)
        claimed = await self._redis.set(
            redis_key,
            json.dumps({"state": "pending", "fingerprint": fingerprint}),
            nx=True,
            ex=PENDING_TTL_SECONDS,
        )
        if claimed:
            return None
        raw = await self._redis.get(redis_key)
        if raw is None:  # expired between SET NX and GET: try once more
            return await self.begin(principal, key, fingerprint)
        entry = json.loads(raw)
        if entry.get("fingerprint") != fingerprint:
            raise IdempotencyKeyMismatch(
                "This Idempotency-Key was used for a different request (parser or files differ)."
            )
        if entry.get("state") == "done":
            return Replay(response=entry["response"])
        raise IdempotencyInProgress("A request with this Idempotency-Key is still in progress.")

    async def complete(
        self, principal: str, key: str, fingerprint: str, response: dict[str, Any]
    ) -> None:
        await self._redis.set(
            self._keys.idempotency(principal, key),
            json.dumps({"state": "done", "fingerprint": fingerprint, "response": response}),
            ex=self._ttl,
        )

    async def abandon(self, principal: str, key: str) -> None:
        await self._redis.delete(self._keys.idempotency(principal, key))
