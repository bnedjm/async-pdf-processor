"""Document and batch persistence in Redis (docs/04-data-model.md).

The only module (besides Lua scripts) that reads or writes document/batch keys.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast

from redis.asyncio import Redis

from app.config import Settings
from app.domain.clock import epoch_ms, iso, utcnow
from app.domain.enums import DocumentStatus
from app.domain.models import BatchRecord, DocumentRecord
from app.infra.redis.keys import Keys
from app.infra.redis.scripts import ScriptRegistry

JOB_SCHEMA_VERSION = "1"
EVENTS_MAXLEN = 1000


class InvalidCursorError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class BatchPage:
    batches: list[tuple[BatchRecord, list[DocumentRecord]]]
    next_cursor: str | None


def encode_cursor(score: int, member: str) -> str:
    raw = json.dumps({"s": score, "m": member}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[int, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()))
        return int(data["s"]), str(data["m"])
    except (ValueError, KeyError, TypeError, binascii.Error) as exc:
        raise InvalidCursorError("invalid cursor") from exc


class Repository:
    def __init__(self, redis: Redis, scripts: ScriptRegistry, settings: Settings) -> None:
        self.redis = redis
        self.scripts = scripts
        self.settings = settings
        self.keys = Keys(settings.key_prefix)

    @property
    def ttl(self) -> timedelta:
        return timedelta(seconds=self.settings.result_ttl_seconds)

    # --- create ------------------------------------------------------------------------
    async def create_batch(self, batch: BatchRecord, docs: list[DocumentRecord]) -> None:
        """Records, indexes, jobs and `queued` events in ONE MULTI/EXEC: either the whole
        upload is accepted and enqueued, or nothing is (review finding R6)."""
        k = self.keys
        ttl = self.settings.result_ttl_seconds
        created_ms = epoch_ms(batch.created_at)
        retention_ms = self.settings.upload_retention_seconds * 1000
        events = k.events(batch.batch_id)

        async with self.redis.pipeline(transaction=True) as tx:
            tx.hset(k.batch(batch.batch_id), mapping=cast(Any, batch.to_hash()))
            tx.expire(k.batch(batch.batch_id), ttl)
            tx.rpush(k.batch_docs(batch.batch_id), *[d.id for d in docs])
            tx.expire(k.batch_docs(batch.batch_id), ttl)
            tx.zadd(k.owner_batches(batch.owner), {batch.batch_id: created_ms})
            tx.expire(k.owner_batches(batch.owner), ttl)
            for doc in docs:
                tx.hset(k.doc(doc.id), mapping=cast(Any, doc.to_hash()))
                tx.expire(k.doc(doc.id), ttl)
                tx.zadd(k.inflight, {doc.id: created_ms})
                tx.zadd(k.objects, {doc.object_key: created_ms + retention_ms})
                tx.xadd(
                    k.stream(doc.parser.lane),
                    {
                        "schema_version": JOB_SCHEMA_VERSION,
                        "doc_id": doc.id,
                        "batch_id": batch.batch_id,
                        "lane": doc.parser.lane.value,
                        "object_key": doc.object_key,
                        "enqueued_at": iso(batch.created_at),
                    },
                    maxlen=self.settings.stream_maxlen,
                    approximate=True,
                )
                tx.xadd(
                    events,
                    {
                        "doc_id": doc.id,
                        "status": doc.status.value,
                        "updated_at": iso(doc.updated_at),
                    },
                    maxlen=EVENTS_MAXLEN,
                    approximate=True,
                )
            tx.expire(events, ttl)
            await tx.execute()

    # --- reads -------------------------------------------------------------------------
    async def get_document(self, doc_id: str) -> DocumentRecord | None:
        data = cast(dict[str, str], await self.redis.hgetall(self.keys.doc(doc_id)))
        return DocumentRecord.from_hash(data) if data else None

    async def get_documents(self, doc_ids: list[str]) -> list[DocumentRecord | None]:
        if not doc_ids:
            return []
        async with self.redis.pipeline(transaction=False) as pipe:
            for doc_id in doc_ids:
                pipe.hgetall(self.keys.doc(doc_id))
            rows = await pipe.execute()
        return [DocumentRecord.from_hash(row) if row else None for row in rows]

    async def get_batch(self, batch_id: str) -> tuple[BatchRecord, list[DocumentRecord]] | None:
        _, found = await self._read_batch(batch_id, with_event_id=False)
        return found

    async def batch_snapshot(
        self, batch_id: str
    ) -> tuple[str | None, tuple[BatchRecord, list[DocumentRecord]] | None]:
        """The batch's last event id, then the batch: in that order, so an event landing
        in between is replayed after the snapshot (harmless) rather than skipped by a
        client resuming from the id. One round trip fewer than reading them apart."""
        return await self._read_batch(batch_id, with_event_id=True)

    async def _read_batch(
        self, batch_id: str, *, with_event_id: bool
    ) -> tuple[str | None, tuple[BatchRecord, list[DocumentRecord]] | None]:
        async with self.redis.pipeline(transaction=False) as pipe:
            # A pipeline runs its commands in order: the event id is read first.
            if with_event_id:
                pipe.xrevrange(self.keys.events(batch_id), count=1)
            pipe.hgetall(self.keys.batch(batch_id))
            pipe.lrange(self.keys.batch_docs(batch_id), 0, -1)
            rows = await pipe.execute()
        entries = rows.pop(0) if with_event_id else None
        last_id = str(entries[0][0]) if entries else None
        data, doc_ids = rows
        if not data:
            return last_id, None
        docs = [d for d in await self.get_documents(doc_ids) if d is not None]
        return last_id, (BatchRecord.from_hash(data), docs)

    async def last_event_id(self, batch_id: str) -> str | None:
        entries = await self.redis.xrevrange(self.keys.events(batch_id), count=1)
        return str(entries[0][0]) if entries else None

    async def list_batches(self, owner: str, limit: int, cursor: str | None) -> BatchPage:
        """Newest first. Cursor = (score, member) of the last item returned; ties on the
        same millisecond are resolved by member order (ZREVRANGEBYSCORE is reverse-lex)."""
        index = self.keys.owner_batches(owner)
        max_score: str | int = "+inf"
        after: tuple[int, str] | None = None
        if cursor:
            after = decode_cursor(cursor)
            max_score = after[0]

        collected: list[tuple[str, int]] = []
        offset = 0
        page_size = limit + 20
        while len(collected) < limit + 1:
            rows = cast(
                list[tuple[str, float]],
                await self.redis.zrevrangebyscore(
                    index, max_score, "-inf", start=offset, num=page_size, withscores=True
                ),
            )
            if not rows:
                break
            offset += len(rows)
            for member, score in rows:
                score_i = int(score)
                if after and score_i == after[0] and member >= after[1]:
                    continue
                collected.append((str(member), score_i))

        page = collected[:limit]
        found = await self._load_batches([m for m, _ in page])
        stale = [m for (m, _), item in zip(page, found, strict=True) if item is None]
        if stale:
            await self.redis.zrem(index, *stale)  # lazily drop expired batches
        batches = [item for item in found if item is not None]
        next_cursor = encode_cursor(page[-1][1], page[-1][0]) if len(collected) > limit else None
        return BatchPage(batches=batches, next_cursor=next_cursor)

    async def _load_batches(
        self, batch_ids: list[str]
    ) -> list[tuple[BatchRecord, list[DocumentRecord]] | None]:
        return [await self.get_batch(batch_id) for batch_id in batch_ids]

    async def get_pages(
        self, doc_id: str, offset: int, limit: int, page_count: int
    ) -> list[tuple[int, str]]:
        numbers = list(range(offset + 1, min(offset + limit, page_count) + 1))
        if not numbers:
            return []
        values = cast(
            list[str | None],
            await self.redis.hmget(self.keys.doc_pages(doc_id), [str(n) for n in numbers]),
        )
        return [(n, v or "") for n, v in zip(numbers, values, strict=True)]

    # --- delete ------------------------------------------------------------------------
    async def cancel_document(self, doc: DocumentRecord) -> int:
        """0 missing, 1 cancelled (was in flight), 2 already terminal. Revokes the lease."""
        k = self.keys
        result = await self.scripts.call(
            "cancel_document",
            [k.doc(doc.id), k.lease(doc.id), k.inflight, k.events(doc.batch_id)],
            [doc.id, iso(utcnow())],
        )
        return int(result)

    async def erase_document(self, doc: DocumentRecord) -> None:
        """Remove a document's data. The object index entry stays until the object is
        deleted, so the sweeper retries if storage is down (docs/05 §6.1)."""
        k = self.keys
        now = utcnow()
        async with self.redis.pipeline(transaction=True) as tx:
            tx.delete(k.doc(doc.id), k.doc_pages(doc.id), k.lease(doc.id))
            tx.zrem(k.inflight, doc.id)
            tx.lrem(k.batch_docs(doc.batch_id), 0, doc.id)
            tx.hincrby(k.batch(doc.batch_id), "document_count", -1)
            tx.xadd(
                k.events(doc.batch_id),
                {"doc_id": doc.id, "status": "deleted", "updated_at": iso(now)},
                maxlen=EVENTS_MAXLEN,
                approximate=True,
            )
            await tx.execute()

    async def forget_object(self, object_key: str) -> None:
        await self.redis.zrem(self.keys.objects, object_key)

    async def erase_batch_if_empty(self, batch: BatchRecord) -> bool:
        k = self.keys
        if await self.redis.llen(k.batch_docs(batch.batch_id)) > 0:
            return False
        async with self.redis.pipeline(transaction=True) as tx:
            tx.delete(k.batch(batch.batch_id), k.batch_docs(batch.batch_id))
            tx.delete(k.events(batch.batch_id))
            tx.zrem(k.owner_batches(batch.owner), batch.batch_id)
            await tx.execute()
        return True


def counts_by_status(docs: list[DocumentRecord]) -> dict[str, int]:
    counts = {status.value: 0 for status in DocumentStatus}
    for doc in docs:
        counts[doc.status.value] += 1
    return counts
