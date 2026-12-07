"""Every branch of the lease/commit scripts against Redis 7 (ADR-0006, docs/04 §6)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest
from redis.asyncio import Redis

from app.config import Settings
from app.domain.enums import Lane
from app.infra.redis.keys import CONSUMER_GROUP
from app.infra.redis.scripts import ScriptRegistry
from app.infra.redis.streams import ensure_groups
from app.pipeline.jobs import JobMessage
from app.pipeline.store import AcquireStatus, LeaseToken, PipelineStore

pytestmark = pytest.mark.redis


@pytest.fixture
async def store(redis_client: Redis, make_settings: Callable[..., Settings]) -> PipelineStore:
    settings = make_settings(lease_ttl_ms=5_000, heartbeat_interval_seconds=1)
    scripts = ScriptRegistry(redis_client)
    await scripts.load_all()
    pipeline = PipelineStore(redis_client, scripts, settings)
    await ensure_groups(redis_client, pipeline.keys)
    return pipeline


async def _enqueue(store: PipelineStore, lane: Lane, status: str = "queued") -> JobMessage:
    """Create a document + a delivered (pending) job for `lane`, as the API would."""
    r, k = store.redis, store.keys
    await r.hset(
        k.doc("d1"),
        mapping={"id": "d1", "batch_id": "b1", "status": status, "fence": "0"},
    )
    await r.xadd(k.stream(lane), {"schema_version": "1", "doc_id": "d1", "batch_id": "b1"})
    rows: Any = await r.xreadgroup(CONSUMER_GROUP, "c1", {k.stream(lane): ">"}, count=1)
    message_id, fields = rows[0][1][0]
    return JobMessage.parse(message_id, lane, fields)


async def _pending(store: PipelineStore, lane: Lane) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = await store.redis.xpending_range(
        store.keys.stream(lane), CONSUMER_GROUP, min="-", max="+", count=10
    )
    return rows


async def test_acquire_branches(store: PipelineStore) -> None:
    job = await _enqueue(store, Lane.PARSE_PYPDF)
    missing = JobMessage(job.message_id, job.lane, "nope", "b1", None, None, "1")
    assert (await store.acquire(missing, "c1", 1)).status is AcquireStatus.MISSING

    first = await store.acquire(job, "c1", 1)
    assert first.status is AcquireStatus.OK
    assert first.token == LeaseToken("c1", 1)
    doc = await store.redis.hgetall(store.keys.doc("d1"))
    assert doc["status"] == "parsing"
    assert doc["deliveries"] == "1"
    assert await store.redis.get(store.keys.lease("d1")) == "c1|1"
    events = await store.redis.xrange(store.keys.events("b1"))
    assert events[-1][1]["status"] == "parsing"

    assert (await store.acquire(job, "c2", 2)).status is AcquireStatus.ALREADY_LEASED

    # Summarize lane only accepts documents in `summarizing`.
    await store.redis.delete(store.keys.lease("d1"))
    sjob = JobMessage(job.message_id, Lane.SUMMARIZE, "d1", "b1", None, None, "1")
    rejected = await store.acquire(sjob, "c1", 1)
    assert rejected.status is AcquireStatus.GUARD_REJECTED
    assert rejected.detail == "parsing"

    # Re-acquiring a document already in `parsing` (redelivery) bumps the fence.
    again = await store.acquire(job, "c3", 2)
    assert again.token == LeaseToken("c3", 2)
    events_after = await store.redis.xrange(store.keys.events("b1"))
    assert len(events_after) == len(events)  # no duplicate `parsing` event


async def test_renew_resets_idle_and_never_resteals(store: PipelineStore) -> None:
    job = await _enqueue(store, Lane.PARSE_PYPDF)
    acquired = await store.acquire(job, "c1", 1)
    assert acquired.token is not None
    await asyncio.sleep(0.3)
    assert await store.renew(job, acquired.token)
    pending = await _pending(store, Lane.PARSE_PYPDF)
    assert pending[0]["time_since_delivered"] < 200
    assert 0 < await store.redis.pttl(store.keys.lease("d1")) <= 5_000

    # Lease taken over (e.g. after expiry + reclaim by "c2"): the old holder must not
    # be able to renew, and must NOT claim the stream entry back.
    await store.redis.xclaim(store.keys.stream(job.lane), CONSUMER_GROUP, "c2", 0, [job.message_id])
    await store.redis.set(store.keys.lease("d1"), "c2|2")
    assert not await store.renew(job, acquired.token)
    pending = await _pending(store, Lane.PARSE_PYPDF)
    assert pending[0]["consumer"] == "c2"
    assert pending[0]["times_delivered"] == 2  # only the real reclaim counted


async def test_stale_fence_cannot_commit(store: PipelineStore) -> None:
    job = await _enqueue(store, Lane.PARSE_PYPDF)
    stale = await store.acquire(job, "c1", 1)
    await store.redis.delete(store.keys.lease("d1"))  # c1 paused; its lease expired
    fresh = await store.acquire(job, "c2", 2)
    assert stale.token is not None
    assert fresh.token is not None

    kwargs: dict[str, Any] = {"warnings": [], "parser_version": "t", "result_bytes": 3}
    assert not await store.commit_parse(job, stale.token, pages=["old"], **kwargs)
    assert not await store.fail(job, stale.token, code="x", message="y", deliveries=1)
    assert not await store.release(job, stale.token)
    assert await store.redis.hget(store.keys.doc("d1"), "status") == "parsing"
    assert not await store.redis.exists(store.keys.doc_pages("d1"))

    assert await store.commit_parse(job, fresh.token, pages=["new"], **kwargs)
    assert await store.redis.hget(store.keys.doc_pages("d1"), "1") == "new"


async def test_commit_parse_effects(store: PipelineStore) -> None:
    job = await _enqueue(store, Lane.PARSE_PYPDF)
    acquired = await store.acquire(job, "c1", 1)
    assert acquired.token is not None
    await store.redis.hset(store.keys.doc_pages("d1"), "9", "stale page from a crashed run")

    ok = await store.commit_parse(
        job,
        acquired.token,
        pages=["page one", "", "page three"],
        warnings=["pages_without_text:[2]"],
        parser_version="pypdf/7",
        result_bytes=18,
    )
    assert ok
    k = store.keys
    assert await store.redis.hgetall(k.doc_pages("d1")) == {
        "1": "page one",
        "2": "",
        "3": "page three",
    }
    doc = await store.redis.hgetall(k.doc("d1"))
    assert doc["status"] == "summarizing"
    assert doc["page_count"] == "3"
    assert json.loads(doc["warnings"]) == ["pages_without_text:[2]"]
    assert doc["parser_version"] == "pypdf/7"
    assert not await store.redis.exists(k.lease("d1"))
    assert await _pending(store, Lane.PARSE_PYPDF) == []  # acked
    jobs = await store.redis.xrange(k.stream(Lane.SUMMARIZE))
    assert jobs[-1][1]["doc_id"] == "d1"
    assert jobs[-1][1]["lane"] == "summarize"
    assert await store.redis.ttl(k.doc_pages("d1")) > 0
    events = await store.redis.xrange(k.events("b1"))
    assert events[-1][1]["status"] == "summarizing"


async def test_commit_summary_and_fail(store: PipelineStore) -> None:
    k = store.keys
    job = await _enqueue(store, Lane.SUMMARIZE, status="summarizing")
    acquired = await store.acquire(job, "c1", 1)
    assert acquired.token is not None
    await store.redis.zadd(k.inflight, {"d1": 1})
    ok = await store.commit_summary(
        job,
        acquired.token,
        summary=None,
        summary_error="summarizer_unavailable",
        model=None,
        prompt_version=None,
    )
    assert ok
    doc = await store.redis.hgetall(k.doc("d1"))
    assert doc["status"] == "completed"
    assert doc["summary_error"] == "summarizer_unavailable"
    assert "summary" not in doc
    assert await store.redis.zscore(k.inflight, "d1") is None
    assert (await store.redis.xrange(k.events("b1")))[-1][1]["summary_error"] == (
        "summarizer_unavailable"
    )

    job2 = await _enqueue(store, Lane.PARSE_PYPDF)
    acquired2 = await store.acquire(job2, "c1", 2)
    assert acquired2.token is not None
    assert await store.fail(
        job2, acquired2.token, code="invalid_pdf", message="broken", deliveries=2
    )
    doc = await store.redis.hgetall(k.doc("d1"))
    assert (doc["status"], doc["error_code"], doc["error_message"]) == (
        "failed",
        "invalid_pdf",
        "broken",
    )
    dead = await store.redis.xrange(k.dead)
    assert dead[-1][1]["error_code"] == "invalid_pdf"
    assert dead[-1][1]["deliveries"] == "2"
    assert dead[-1][1]["source_id"] == job2.message_id
    assert await _pending(store, Lane.PARSE_PYPDF) == []


async def test_release_keeps_the_job_pending(store: PipelineStore) -> None:
    job = await _enqueue(store, Lane.PARSE_PYPDF)
    acquired = await store.acquire(job, "c1", 1)
    assert acquired.token is not None
    assert await store.release(job, acquired.token)
    assert not await store.redis.exists(store.keys.lease("d1"))
    assert len(await _pending(store, Lane.PARSE_PYPDF)) == 1  # redelivered later (M4)
