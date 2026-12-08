"""Shared LLM quota across the fleet (docs/05 §8.2).

RPM and input-TPM token buckets plus the daily request counter (RPD, which resets at
midnight Pacific time) live in Redis and are taken atomically by ``llm_quota_take``.
Estimates are reconciled with the provider's reported usage by ``llm_tokens_adjust``.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.infra.redis.keys import Keys
from app.infra.redis.scripts import ScriptRegistry
from app.observability.metrics import LLM_QUOTA_WAIT

PACIFIC = ZoneInfo("America/Los_Angeles")
_BUCKET_TTL_MS = 10 * 60 * 1000
_RPD_TTL_MS = 2 * 24 * 3600 * 1000


def pacific_date(now: datetime | None = None) -> str:
    return (now or datetime.now(tz=PACIFIC)).astimezone(PACIFIC).date().isoformat()


def seconds_until_pacific_midnight(now: datetime | None = None) -> float:
    current = (now or datetime.now(tz=PACIFIC)).astimezone(PACIFIC)
    midnight = datetime.combine(current.date() + timedelta(days=1), datetime.min.time(), PACIFIC)
    return max(1.0, (midnight - current).total_seconds())


class DailyQuotaExhaustedError(Exception):
    """The daily request limit is used up until the next Pacific midnight."""


class LlmQuota:
    def __init__(
        self,
        scripts: ScriptRegistry,
        keys: Keys,
        *,
        provider: str = "gemini",
        rpm: int,
        tpm: int,
        rpd: int,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.scripts = scripts
        self.keys = keys
        self.provider = provider
        self.rpm = rpm
        self.tpm = tpm
        self.rpd = rpd
        self._sleep = sleep

    async def take(self, tokens: int) -> tuple[int, float]:
        """One attempt: (1 granted | 0 wait | 2 daily exhausted, wait seconds)."""
        k = self.keys
        raw = await self.scripts.call(
            "llm_quota_take",
            [
                k.llm_rpm(self.provider),
                k.llm_tpm(self.provider),
                k.llm_rpd(self.provider, pacific_date()),
            ],
            [self.rpm, self.tpm, max(0, tokens), self.rpd, _RPD_TTL_MS, _BUCKET_TTL_MS],
        )
        return int(raw[0]), int(raw[1]) / 1000

    async def acquire(self, tokens: int, *, max_wait: float) -> float:
        """Wait (with jitter) until the request may be sent. Returns the time waited.

        Raises ``DailyQuotaExhaustedError`` when RPD is used up, and ``TimeoutError``
        when the quota would not be available within ``max_wait`` seconds.
        """
        started = time.monotonic()
        while True:
            status, wait = await self.take(tokens)
            waited = time.monotonic() - started
            if status == 1:
                LLM_QUOTA_WAIT.labels(provider=self.provider).observe(waited)
                return waited
            if status == 2:
                raise DailyQuotaExhaustedError(f"{self.provider} daily request limit reached")
            if waited + wait > max_wait:
                raise TimeoutError(f"LLM quota not available within {max_wait:.0f}s")
            # Jitter spreads concurrent waiters so they don't all retry at the same instant.
            await self._sleep(wait + random.uniform(0, min(1.0, wait / 2 + 0.05)))  # noqa: S311

    async def reconcile(self, estimated: int, actual: int) -> None:
        if actual == estimated:
            return
        await self.scripts.call(
            "llm_tokens_adjust",
            [self.keys.llm_tpm(self.provider)],
            [self.tpm, actual - estimated, _BUCKET_TTL_MS],
        )
