"""M4 recovery, in-process against Redis 7: reclaimer, exhaustion, reconciler, sweeper,
leader election, consumer cleanup (docs/05 §4, §6)."""

from __future__ import annotations

import asyncio
import io
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from redis.asyncio import Redis

from app.config import Settings
from app.domain.clock import iso, utcnow
from app.domain.enums import Lane
from app.domain.models import DocumentRecord
from app.infra.redis.keys import CONSUMER_GROUP
from app.infra.redis.scripts import ScriptRegistry
from app.infra.redis.streams import ensure_groups
from app.infra.storage.local import LocalStorage
from app.pipeline.errors import LeaseLostError
from app.pipeline.jobs import JobMessage
from app.pipeline.store import LeaseToken, PipelineStore
from app.repository import Repository
from app.worker.maintenance import Maintenance
from app.worker.runner import LaneRunner

pytestmark = pytest.mark.redis

CLAIM_IDLE_MS = 300


class Completing:
    """Handler that commits like a real parse lane."""

    lane = Lane.PARSE_PYPDF

    def __init__(self, store: PipelineStore) -> None:
        self.store = store

    async def handle(self, job: JobMessage, doc: DocumentRecord, token: LeaseToken) -> None:
        await self.store.commit_parse(
            job, token, pages=["p"], warnings=[], parser_version="t", result_bytes=1
        )


@pytest.fixture
async def store(redis_client: Redis, make_settings: Callable[..., Settings]) -> PipelineStore:
    settings = make_settings(
        lease_ttl_ms=5_000,
        heartbeat_interval_seconds=1,
        claim_idle_ms=CLAIM_IDLE_MS + 5_000,
        stuck_after_seconds=1,
        consumer_cleanup_idle_seconds=1,
        leader_ttl_ms=2_500,
    )
    scripts = ScriptRegistry(redis_client)
    await scripts.load_all()
    pipeline = PipelineStore(redis_client, scripts, settings)
    await ensure_groups(redis_client, pipeline.keys)
    return pipeline


async def _doc(
    store: PipelineStore, doc_id: str = "d1", status: str = "queued", **extra: str
) -> None:
    now = iso(utcnow())
    await store.redis.hset(
        store.keys.doc(doc_id),
        mapping={
            "id": doc_id,
            "batch_id": "b1",
            "owner": "dev",
            "filename": "a.pdf",
            "parser": "pypdf",
            "status": status,
            "object_key": f"uploads/{doc_id}.pdf",
            "size_bytes": "1",
            "sha256": "0" * 64,
            "content_format": "text",
            "created_at": now,
            "updated_at": now,
            "expires_at": now,
            **extra,
        },
    )


async def _deliver(store: PipelineStore, lane: Lane, doc_id: str = "d1", times: int = 1) -> str:
    """Put a job in `lane` and deliver it `times` times to a consumer that 'died'."""
    stream = store.keys.stream(lane)
    message_id = str(
        await store.redis.xadd(stream, {"schema_version": "1", "doc_id": doc_id, "batch_id": "b1"})
    )
    await store.redis.xreadgroup(CONSUMER_GROUP, "dead-1", {stream: ">"}, count=1)
    for i in range(times - 1):
        await store.redis.xclaim(stream, CONSUMER_GROUP, f"dead-{i + 2}", 0, [message_id])
    return message_id


def _runner(store: PipelineStore, lane: Lane, handler: Any, consumer: str = "c2") -> LaneRunner:
    return LaneRunner(
        lane=lane,
        handler=handler,
        store=store,
        repo=Repository(store.redis, store.scripts, store.settings),
        redis=store.redis,
        consumer=consumer,
        concurrency=2,
        deadline_seconds=10,
        sandbox_kills_before_fail=2,
        max_deliveries=3,
        claim_idle_ms=CLAIM_IDLE_MS,
    )


async def _settle(runner: LaneRunner) -> None:
    for _ in range(100):
        if not runner._tasks:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("runner did not settle")


async def _pending(store: PipelineStore, lane: Lane) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = await store.redis.xpending_range(
        store.keys.stream(lane), CONSUMER_GROUP, min="-", max="+", count=10
    )
    return rows


async def test_reclaims_released_job_and_completes_it(store: PipelineStore) -> None:
    await _doc(store)
    await _deliver(store, Lane.PARSE_PYPDF)
    runner = _runner(store, Lane.PARSE_PYPDF, Completing(store))

    assert await runner.reclaim_once() == 0  # not idle long enough yet
    await asyncio.sleep(CLAIM_IDLE_MS / 1000 + 0.1)
    assert await runner.reclaim_once() == 1
    await _settle(runner)

    doc = await store.redis.hgetall(store.keys.doc("d1"))
    assert doc["status"] == "summarizing"
    assert doc["deliveries"] == "2"
    assert await _pending(store, Lane.PARSE_PYPDF) == []


async def test_does_not_reclaim_while_a_lease_exists(store: PipelineStore) -> None:
    await _doc(store)
    await _deliver(store, Lane.PARSE_PYPDF)
    await store.redis.set(store.keys.lease("d1"), "alive|1")
    await asyncio.sleep(CLAIM_IDLE_MS / 1000 + 0.1)
    runner = _runner(store, Lane.PARSE_PYPDF, Completing(store))
    assert await runner.reclaim_once() == 0
    assert (await _pending(store, Lane.PARSE_PYPDF))[0]["consumer"] == "dead-1"


async def test_parse_job_exhausted_fails_and_is_dead_lettered(store: PipelineStore) -> None:
    await _doc(store)
    message_id = await _deliver(store, Lane.PARSE_PYPDF, times=3)
    await asyncio.sleep(CLAIM_IDLE_MS / 1000 + 0.1)
    runner = _runner(store, Lane.PARSE_PYPDF, Completing(store))
    assert await runner.reclaim_once() == 1
    await _settle(runner)

    doc = await store.redis.hgetall(store.keys.doc("d1"))
    assert (doc["status"], doc["error_code"]) == ("failed", "max_deliveries_exceeded")
    dead = await store.redis.xrange(store.keys.dead)
    assert dead[-1][1]["error_code"] == "max_deliveries_exceeded"
    assert dead[-1][1]["deliveries"] == "4"
    assert dead[-1][1]["source_id"] == message_id
    assert await _pending(store, Lane.PARSE_PYPDF) == []


async def test_summary_exhausted_completes_with_pages_and_dead_letter_copy(
    store: PipelineStore,
) -> None:
    await _doc(store, status="summarizing", page_count="2")
    await _deliver(store, Lane.SUMMARIZE, times=3)
    await asyncio.sleep(CLAIM_IDLE_MS / 1000 + 0.1)
    runner = _runner(store, Lane.SUMMARIZE, Completing(store))
    assert await runner.reclaim_once() == 1
    await _settle(runner)

    doc = await store.redis.hgetall(store.keys.doc("d1"))
    assert doc["status"] == "completed"
    assert doc["summary_error"] == "llm_unavailable"
    dead = await store.redis.xrange(store.keys.dead)
    assert (dead[-1][1]["lane"], dead[-1][1]["error_code"]) == ("summarize", "llm_unavailable")


async def test_trimmed_message_is_acked(store: PipelineStore) -> None:
    await _doc(store)
    message_id = await _deliver(store, Lane.PARSE_PYPDF)
    await store.redis.xdel(store.keys.stream(Lane.PARSE_PYPDF), message_id)
    await asyncio.sleep(CLAIM_IDLE_MS / 1000 + 0.1)
    runner = _runner(store, Lane.PARSE_PYPDF, Completing(store))
    assert await runner.reclaim_once() == 0
    assert await _pending(store, Lane.PARSE_PYPDF) == []


async def test_reconciler_redrives_stuck_documents(store: PipelineStore, tmp_path: Path) -> None:
    k = store.keys
    await _doc(store, "stuck")
    await _doc(store, "summ", status="summarizing", page_count="1")
    await _doc(store, "done", status="completed")
    await _doc(store, "busy", status="parsing")
    await store.redis.set(k.lease("busy"), "w|1")
    await store.redis.zadd(k.inflight, {"stuck": 1, "summ": 1, "done": 1, "busy": 1, "gone": 1})
    maintenance = Maintenance(
        settings=store.settings, store=store, storage=LocalStorage(tmp_path), consumer="c1"
    )

    outcomes = await maintenance.reconcile_once()
    assert outcomes == {
        "requeued:parse_pypdf": 1,
        "requeued:summarize": 1,
        "terminal": 1,
        "leased": 1,
        "missing": 1,
    }
    jobs = await store.redis.xrange(k.stream(Lane.PARSE_PYPDF))
    assert jobs[-1][1]["doc_id"] == "stuck"
    assert jobs[-1][1]["reconciled"] == "1"
    assert (await store.redis.xrange(k.stream(Lane.SUMMARIZE)))[-1][1]["doc_id"] == "summ"
    remaining = set(await store.redis.zrange(k.inflight, 0, -1))
    assert remaining == {"stuck", "summ", "busy"}  # terminal and missing removed
    # Re-driven documents got a fresh score, so they are not re-driven again right away.
    assert await maintenance.reconcile_once() == {"leased": 1}


async def test_sweeper_deletes_due_objects_only(store: PipelineStore, tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path)
    for name in ("old", "new"):
        await storage.put(f"uploads/{name}.pdf", io.BytesIO(b"%PDF-"), content_type="x")
    now_ms = int(utcnow().timestamp() * 1000)
    await store.redis.zadd(
        store.keys.objects, {"uploads/old.pdf": now_ms - 10_000, "uploads/new.pdf": now_ms + 60_000}
    )
    maintenance = Maintenance(settings=store.settings, store=store, storage=storage, consumer="c1")

    assert await maintenance.sweep_once() == 1
    assert not (tmp_path / "uploads/old.pdf").exists()
    assert (tmp_path / "uploads/new.pdf").exists()
    assert await store.redis.zrange(store.keys.objects, 0, -1) == ["uploads/new.pdf"]


async def test_leader_election(store: PipelineStore) -> None:
    assert await store.leader("w1")
    assert not await store.leader("w2")
    assert await store.leader("w1")  # renew
    await asyncio.sleep(2.7)  # leader_ttl_ms=2500 expired
    assert await store.leader("w2")
    assert not await store.leader("w1")


async def test_idle_consumers_are_removed(store: PipelineStore, tmp_path: Path) -> None:
    stream = store.keys.stream(Lane.PARSE_PYPDF)
    await store.redis.xgroup_createconsumer(stream, CONSUMER_GROUP, "old-worker")
    await store.redis.xgroup_createconsumer(stream, CONSUMER_GROUP, "c1")
    await _doc(store)
    await _deliver(store, Lane.PARSE_PYPDF)  # "dead-1" has a pending message: kept
    await asyncio.sleep(1.1)
    maintenance = Maintenance(
        settings=store.settings, store=store, storage=LocalStorage(tmp_path), consumer="c1"
    )
    assert await maintenance.cleanup_consumers() == 1
    names = {c["name"] for c in await store.redis.xinfo_consumers(stream, CONSUMER_GROUP)}
    assert names == {"c1", "dead-1"}


class DeletedMidParse:
    """Handler during which the document is deleted (cancel_document drops the lease)."""

    lane = Lane.PARSE_PYPDF

    def __init__(self, store: PipelineStore) -> None:
        self.store = store

    async def handle(self, job: JobMessage, doc: DocumentRecord, token: LeaseToken) -> None:
        await self.store.redis.delete(
            self.store.keys.lease(job.doc_id), self.store.keys.doc(job.doc_id)
        )
        if not await self.store.commit_parse(
            job, token, pages=["p"], warnings=[], parser_version="t", result_bytes=1
        ):
            raise LeaseLostError(job.doc_id)


async def test_job_of_deleted_document_is_acked_immediately(store: PipelineStore) -> None:
    await _doc(store)
    stream = store.keys.stream(Lane.PARSE_PYPDF)
    message_id = str(
        await store.redis.xadd(stream, {"schema_version": "1", "doc_id": "d1", "batch_id": "b1"})
    )
    await store.redis.xreadgroup(CONSUMER_GROUP, "c2", {stream: ">"}, count=1)
    runner = _runner(store, Lane.PARSE_PYPDF, DeletedMidParse(store))
    runner._spawn(message_id, await store.message(Lane.PARSE_PYPDF, message_id) or {})
    await _settle(runner)
    assert await _pending(store, Lane.PARSE_PYPDF) == []
    assert await store.redis.xlen(store.keys.stream(Lane.SUMMARIZE)) == 0


async def test_leader_samples_queue_gauges_and_clears_them_when_demoted(
    store: PipelineStore, tmp_path: Path
) -> None:
    from prometheus_client import REGISTRY

    await _doc(store)
    await _deliver(store, Lane.PARSE_PYPDF)  # 1 pending
    await store.redis.xadd(store.keys.stream(Lane.PARSE_PYPDF), {"doc_id": "x"})  # 1 lag
    maintenance = Maintenance(
        settings=store.settings, store=store, storage=LocalStorage(tmp_path), consumer="c1"
    )
    assert await maintenance.tick()
    stream = store.keys.stream(Lane.PARSE_PYPDF)

    def sample(name: str) -> float | None:
        return REGISTRY.get_sample_value(name, {"stream": stream})

    assert sample("stream_length") == 2
    assert sample("stream_pending") == 1
    assert sample("stream_lag") == 1
    assert (sample("stream_oldest_pending_age_seconds") or 0) >= 0

    await store.redis.set(store.keys.leader("maintenance"), "someone-else", px=60_000)
    assert not await maintenance.tick()
    assert sample("stream_length") is None
