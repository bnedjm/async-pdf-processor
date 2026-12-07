"""Per-principal upload rate limit (token bucket in Redis, docs/03 Admission control)."""

from __future__ import annotations

import math
from dataclasses import dataclass

from app.infra.redis.keys import Keys
from app.infra.redis.scripts import ScriptRegistry


@dataclass(frozen=True, slots=True)
class RateDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int
    reset_seconds: int

    def headers(self) -> dict[str, str]:
        """IETF draft RateLimit header fields (delta-seconds)."""
        return {
            "RateLimit-Limit": str(self.limit),
            "RateLimit-Remaining": str(self.remaining),
            "RateLimit-Reset": str(self.reset_seconds),
        }


class UploadRateLimiter:
    def __init__(self, scripts: ScriptRegistry, keys: Keys, per_minute: int) -> None:
        self._scripts = scripts
        self._keys = keys
        self._capacity = per_minute
        self._refill_per_second = per_minute / 60.0

    async def take(self, principal: str, cost: int = 1) -> RateDecision:
        allowed, remaining, wait_ms = await self._scripts.call(
            "token_bucket_take",
            [self._keys.api_rate(principal)],
            [self._capacity, self._refill_per_second, cost, 120_000],
        )
        missing = self._capacity - int(remaining)
        reset = math.ceil(missing / self._refill_per_second) if missing > 0 else 0
        return RateDecision(
            allowed=bool(int(allowed)),
            limit=self._capacity,
            remaining=int(remaining),
            retry_after_seconds=max(1, math.ceil(int(wait_ms) / 1000)),
            reset_seconds=reset,
        )
