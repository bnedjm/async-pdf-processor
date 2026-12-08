"""Leader-elected maintenance (docs/05 §6): reconciler, object sweeper, consumer cleanup.

Exactly one worker (the holder of ``leader:maintenance``) runs these at a time; the lease
expires if that worker dies, and another takes over within LEADER_TTL_MS.
"""

from __future__ import annotations

import logging
import time
from typing import Any, cast

from redis.asyncio import Redis

from app.config import Settings
from app.domain.enums import Lane
from app.infra.redis.keys import CONSUMER_GROUP
from app.infra.storage.base import Storage
from app.observability.metrics import (
    IS_LEADER,
    OBJECTS_SWEPT,
    RECONCILED,
    RETENTION_OVERDUE,
    STREAM_LAG,
    STREAM_LENGTH,
    STREAM_OLDEST_PENDING_AGE,
    STREAM_PENDING,
)
from app.pipeline.store import PipelineStore

logger = logging.getLogger(__name__)

QUEUE_SAMPLE_SECONDS = 15
QUEUE_GAUGES = (STREAM_LENGTH, STREAM_PENDING, STREAM_LAG, STREAM_OLDEST_PENDING_AGE)

RECONCILE_BATCH = 100
SWEEP_BATCH = 500
CLEANUP_INTERVAL_SECONDS = 3600


class Maintenance:
    def __init__(
        self,
        *,
        settings: Settings,
        store: PipelineStore,
        storage: Storage,
        consumer: str,
    ) -> None:
        self.settings = settings
        self.store = store
        self.redis: Redis = store.redis
        self.keys = store.keys
        self.storage = storage
        self.consumer = consumer
        self._next: dict[str, float] = {
            "reconcile": 0.0,
            "sweep": 0.0,
            "cleanup": 0.0,
            "sample": 0.0,
        }
        self._was_leader = False

    async def tick(self) -> bool:
        """Called every heartbeat. Returns True if this worker is the leader."""
        leader = await self.store.leader(self.consumer)
        IS_LEADER.set(1 if leader else 0)
        if not leader:
            if self._was_leader:  # stale gauges would double-count next to the new leader
                for gauge in QUEUE_GAUGES:
                    gauge.clear()
            self._was_leader = False
            return False
        self._was_leader = True
        now = time.monotonic()
        if now >= self._next["sample"]:
            self._next["sample"] = now + QUEUE_SAMPLE_SECONDS
            await self.sample_queues()
        if now >= self._next["reconcile"]:
            self._next["reconcile"] = now + self.settings.reconcile_interval_seconds
            await self.reconcile_once()
        if now >= self._next["sweep"]:
            self._next["sweep"] = now + self.settings.sweep_interval_seconds
            await self.sweep_once()
        if now >= self._next["cleanup"]:
            self._next["cleanup"] = now + CLEANUP_INTERVAL_SECONDS
            await self.cleanup_consumers()
        return True

    # --- queue gauges (docs/09 §1): one sampler fleet-wide instead of N pollers --------
    async def sample_queues(self) -> None:
        streams = [self.keys.stream(lane) for lane in Lane]
        for stream in streams:
            length = int(await self.redis.xlen(stream))
            STREAM_LENGTH.labels(stream=stream).set(length)
            groups: list[dict[str, Any]] = await self.redis.xinfo_groups(stream)
            group = next((g for g in groups if g.get("name") == CONSUMER_GROUP), None)
            pending = int(group["pending"]) if group else 0
            STREAM_PENDING.labels(stream=stream).set(pending)
            STREAM_LAG.labels(stream=stream).set(int(group.get("lag") or 0) if group else 0)
            oldest = 0.0
            if pending:
                rows: list[dict[str, Any]] = await self.redis.xpending_range(
                    stream, CONSUMER_GROUP, "-", "+", 1
                )
                if rows:
                    oldest = int(rows[0]["time_since_delivered"]) / 1000
            STREAM_OLDEST_PENDING_AGE.labels(stream=stream).set(oldest)
        STREAM_LENGTH.labels(stream=self.keys.dead).set(int(await self.redis.xlen(self.keys.dead)))

    async def _redis_ms(self) -> int:
        seconds, micros = await self.redis.time()
        return int(seconds) * 1000 + int(micros) // 1000

    # --- reconciler (docs/05 §6.2) ----------------------------------------------------
    async def reconcile_once(self) -> dict[str, int]:
        cutoff = await self._redis_ms() - self.settings.stuck_after_seconds * 1000
        stuck = cast(
            list[str],
            await self.redis.zrangebyscore(
                self.keys.inflight, "-inf", f"({cutoff}", start=0, num=RECONCILE_BATCH
            ),
        )
        outcomes: dict[str, int] = {}
        for doc_id in stuck:
            result = await self.store.reconcile(str(doc_id))
            outcomes[result] = outcomes.get(result, 0) + 1
            if result.startswith("requeued:"):
                RECONCILED.labels(lane=result.split(":", 1)[1]).inc()
                logger.warning(
                    "stuck document re-driven", extra={"doc_id": doc_id, "result": result}
                )
        if outcomes:
            logger.info("reconciler pass", extra={"outcomes": outcomes})
        return outcomes

    # --- object sweeper (docs/05 §6.1) ---------------------------------------------------
    async def sweep_once(self) -> int:
        now_ms = await self._redis_ms()
        due = cast(
            list[str],
            await self.redis.zrangebyscore(
                self.keys.objects, "-inf", now_ms, start=0, num=SWEEP_BATCH
            ),
        )
        swept = 0
        if due:
            try:
                deleted = await self.storage.delete_many([str(k) for k in due])
            except Exception:
                logger.warning("object sweep failed; will retry", exc_info=True)
                deleted = []
            if deleted:
                await self.redis.zrem(self.keys.objects, *deleted)
                swept = len(deleted)
                OBJECTS_SWEPT.inc(swept)
                logger.info("objects swept", extra={"count": swept})
        oldest = cast(
            list[tuple[str, float]],
            await self.redis.zrange(self.keys.objects, 0, 0, withscores=True),
        )
        overdue = (now_ms - oldest[0][1]) / 1000 if oldest and oldest[0][1] < now_ms else 0.0
        RETENTION_OVERDUE.set(max(0.0, overdue))
        return swept

    # --- dead consumers ----------------------------------------------------------------
    async def cleanup_consumers(self) -> int:
        """Remove consumers idle for a long time with nothing pending (each process start
        creates a new consumer name, so old ones would otherwise accumulate)."""
        removed = 0
        idle_ms = self.settings.consumer_cleanup_idle_seconds * 1000
        for lane in Lane:
            stream = self.keys.stream(lane)
            try:
                consumers: list[dict[str, Any]] = await self.redis.xinfo_consumers(
                    stream, CONSUMER_GROUP
                )
            except Exception:  # noqa: BLE001 - stream/group may not exist yet
                logger.debug("no consumers to inspect", extra={"stream": stream})
                continue
            for consumer in consumers:
                name = str(consumer["name"])
                if (
                    name != self.consumer
                    and int(consumer.get("pending", 0)) == 0
                    and int(consumer.get("idle", 0)) > idle_ms
                ):
                    await self.redis.xgroup_delconsumer(stream, CONSUMER_GROUP, name)
                    removed += 1
        if removed:
            logger.info("idle consumers removed", extra={"count": removed})
        return removed
