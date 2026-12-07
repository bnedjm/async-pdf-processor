"""Typed wrappers around the fenced pipeline Lua scripts (ADR-0006, docs/04 §6)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any

from redis.asyncio import Redis

from app.config import Settings
from app.domain.clock import iso, utcnow
from app.domain.enums import Lane
from app.infra.redis.keys import CONSUMER_GROUP, Keys
from app.infra.redis.scripts import ScriptRegistry
from app.pipeline.jobs import SCHEMA_VERSION, JobMessage


class AcquireStatus(StrEnum):
    OK = "OK"
    MISSING = "MISSING"
    ALREADY_LEASED = "ALREADY_LEASED"
    GUARD_REJECTED = "GUARD_REJECTED"


@dataclass(frozen=True, slots=True)
class LeaseToken:
    consumer: str
    fence: int

    @property
    def value(self) -> str:
        return f"{self.consumer}|{self.fence}"


@dataclass(frozen=True, slots=True)
class Acquired:
    status: AcquireStatus
    token: LeaseToken | None = None
    detail: str | None = None


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


class PipelineStore:
    def __init__(self, redis: Redis, scripts: ScriptRegistry, settings: Settings) -> None:
        self.redis = redis
        self.scripts = scripts
        self.settings = settings
        self.keys = Keys(settings.key_prefix)

    def _expiry(self) -> tuple[str, str, int]:
        now = utcnow()
        ttl = self.settings.result_ttl_seconds
        return iso(now), iso(now + timedelta(seconds=ttl)), ttl

    async def deliveries(self, lane: Lane, message_id: str) -> int:
        rows = await self.redis.xpending_range(
            self.keys.stream(lane), CONSUMER_GROUP, min=message_id, max=message_id, count=1
        )
        return int(rows[0]["times_delivered"]) if rows else 1

    async def acquire(self, job: JobMessage, consumer: str, deliveries: int) -> Acquired:
        k = self.keys
        result = await self.scripts.call(
            "lease_acquire",
            [k.doc(job.doc_id), k.lease(job.doc_id), k.inflight, k.events(job.batch_id)],
            [
                consumer,
                self.settings.lease_ttl_ms,
                job.lane.value,
                iso(utcnow()),
                deliveries,
                job.doc_id,
            ],
        )
        status = AcquireStatus(_text(result[0]))
        if status is AcquireStatus.OK:
            return Acquired(status, LeaseToken(consumer, int(result[1])))
        detail = _text(result[1]) if len(result) > 1 else None
        return Acquired(status, detail=detail)

    async def renew(self, job: JobMessage, token: LeaseToken) -> bool:
        renewed = await self.scripts.call(
            "lease_renew",
            [self.keys.lease(job.doc_id), self.keys.stream(job.lane)],
            [
                token.value,
                self.settings.lease_ttl_ms,
                CONSUMER_GROUP,
                token.consumer,
                job.message_id,
            ],
        )
        return bool(int(renewed))

    async def release(self, job: JobMessage, token: LeaseToken) -> bool:
        released = await self.scripts.call(
            "release_lease", [self.keys.lease(job.doc_id)], [token.value]
        )
        return bool(int(released))

    async def commit_parse(
        self,
        job: JobMessage,
        token: LeaseToken,
        *,
        pages: list[str],
        warnings: list[str],
        parser_version: str,
        result_bytes: int,
    ) -> bool:
        k = self.keys
        now, expires, ttl = self._expiry()
        committed = await self.scripts.call(
            "commit_parse",
            [
                k.doc(job.doc_id),
                k.lease(job.doc_id),
                k.doc_pages(job.doc_id),
                k.stream(Lane.SUMMARIZE),
                k.events(job.batch_id),
                k.stream(job.lane),
                k.inflight,
            ],
            [
                token.value,
                CONSUMER_GROUP,
                job.message_id,
                now,
                len(pages),
                result_bytes,
                json.dumps(warnings),
                parser_version,
                ttl,
                expires,
                job.doc_id,
                job.batch_id,
                self.settings.stream_maxlen,
                SCHEMA_VERSION,
                *pages,
            ],
        )
        return bool(int(committed))

    async def commit_summary(
        self,
        job: JobMessage,
        token: LeaseToken,
        *,
        summary: str | None,
        summary_error: str | None,
        model: str | None,
        prompt_version: str | None,
    ) -> bool:
        k = self.keys
        now, expires, ttl = self._expiry()
        committed = await self.scripts.call(
            "commit_summary",
            [
                k.doc(job.doc_id),
                k.lease(job.doc_id),
                k.doc_pages(job.doc_id),
                k.events(job.batch_id),
                k.stream(job.lane),
                k.inflight,
            ],
            [
                token.value,
                CONSUMER_GROUP,
                job.message_id,
                now,
                summary or "",
                summary_error or "",
                model or "",
                prompt_version or "",
                ttl,
                expires,
                job.doc_id,
            ],
        )
        return bool(int(committed))

    async def fail(
        self,
        job: JobMessage,
        token: LeaseToken,
        *,
        code: str,
        message: str,
        deliveries: int,
    ) -> bool:
        k = self.keys
        now, expires, ttl = self._expiry()
        failed = await self.scripts.call(
            "fail_document",
            [
                k.doc(job.doc_id),
                k.lease(job.doc_id),
                k.events(job.batch_id),
                k.stream(job.lane),
                k.inflight,
                k.dead,
            ],
            [
                token.value,
                CONSUMER_GROUP,
                job.message_id,
                now,
                code,
                message[:1000],
                job.doc_id,
                job.batch_id,
                job.lane.value,
                deliveries,
                k.stream(job.lane),
                ttl,
                expires,
            ],
        )
        return bool(int(failed))

    async def ack(self, lane: Lane, message_id: str) -> None:
        await self.redis.xack(self.keys.stream(lane), CONSUMER_GROUP, message_id)

    async def dead_letter_unparseable(
        self, lane: Lane, message_id: str, fields: dict[str, str], code: str, message: str
    ) -> None:
        """For messages we cannot even parse (unknown schema): no document to fence."""
        async with self.redis.pipeline(transaction=True) as tx:
            tx.xadd(
                self.keys.dead,
                {
                    **{f"orig_{k}": v for k, v in fields.items()},
                    "lane": lane.value,
                    "error_code": code,
                    "error_message": message[:1000],
                    "failed_at": iso(utcnow()),
                    "source_stream": self.keys.stream(lane),
                    "source_id": message_id,
                },
                maxlen=10_000,
                approximate=True,
            )
            tx.xack(self.keys.stream(lane), CONSUMER_GROUP, message_id)
            await tx.execute()
