"""LaneRunner behaviour with a controllable handler (docs/05 §2-§3)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from redis.asyncio import Redis

from app.config import Settings
from app.domain.enums import Lane
from app.domain.models import DocumentRecord
from app.infra.redis.keys import CONSUMER_GROUP
from app.infra.redis.scripts import ScriptRegistry
from app.infra.redis.streams import ensure_groups
from app.parsers.sandbox import SandboxError, SandboxReason
from app.pipeline.errors import TransientError
from app.pipeline.jobs import JobMessage
from app.pipeline.store import LeaseToken, PipelineStore
from app.repository import Repository
from app.worker.runner import LaneRunner

pytestmark = pytest.mark.redis


class ScriptedHandler:
    lane = Lane.PARSE_PYPDF

    def __init__(self, behaviour: Callable[[], Any]) -> None:
        self.behaviour = behaviour
        self.started = asyncio.Event()
        self.cancelled = False

    async def handle(self, job: JobMessage, doc: DocumentRecord, token: LeaseToken) -> None:
        self.started.set()
        try:
            await self.behaviour()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.fixture
async def env(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> tuple[PipelineStore, Repository]:
    settings = make_settings(lease_ttl_ms=5_000, heartbeat_interval_seconds=1)
    scripts = ScriptRegistry(redis_client)
    await scripts.load_all()
    store = PipelineStore(redis_client, scripts, settings)
    await ensure_groups(redis_client, store.keys)
    return store, Repository(redis_client, scripts, settings)


async def _seed(store: PipelineStore) -> None:
    from app.domain.clock import iso, utcnow

    now = iso(utcnow())
    await store.redis.hset(
        store.keys.doc("d1"),
        mapping={
            "id": "d1",
            "batch_id": "b1",
            "owner": "dev",
            "filename": "a.pdf",
            "parser": "pypdf",
            "status": "queued",
            "object_key": "uploads/x.pdf",
            "size_bytes": "1",
            "sha256": "0" * 64,
            "content_format": "text",
            "created_at": now,
            "updated_at": now,
            "expires_at": now,
        },
    )
    await store.redis.xadd(
        store.keys.stream(Lane.PARSE_PYPDF),
        {"schema_version": "1", "doc_id": "d1", "batch_id": "b1"},
    )


def _runner(
    store: PipelineStore, repo: Repository, handler: ScriptedHandler, **kw: Any
) -> LaneRunner:
    return LaneRunner(
        lane=Lane.PARSE_PYPDF,
        handler=handler,
        store=store,
        repo=repo,
        redis=store.redis,
        consumer="c1",
        concurrency=1,
        deadline_seconds=kw.get("deadline", 30),
        sandbox_kills_before_fail=kw.get("kills", 2),
    )


async def _run_until(runner: LaneRunner, condition: Callable[[], Any], timeout: float = 10) -> None:
    stop = asyncio.Event()
    reader = asyncio.create_task(runner.run(stop))
    try:
        async with asyncio.timeout(timeout):
            while not await condition():
                await asyncio.sleep(0.05)
    finally:
        stop.set()
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


async def _pending(store: PipelineStore) -> int:
    info: dict[str, Any] = await store.redis.xpending(
        store.keys.stream(Lane.PARSE_PYPDF), CONSUMER_GROUP
    )
    return int(info["pending"])


async def test_lost_lease_cancels_the_job_without_committing(
    env: tuple[PipelineStore, Repository],
) -> None:
    store, repo = env
    await _seed(store)
    handler = ScriptedHandler(lambda: asyncio.sleep(30))
    runner = _runner(store, repo, handler)

    async def started() -> bool:
        return handler.started.is_set()

    await _run_until(runner, started)
    await store.redis.set(store.keys.lease("d1"), "someone-else|9")  # taken over
    await runner.renew_all()
    for _ in range(50):
        if not runner.inflight:
            break
        await asyncio.sleep(0.05)
    assert handler.cancelled
    assert not runner.inflight
    assert await store.redis.get(store.keys.lease("d1")) == "someone-else|9"  # untouched
    assert await _pending(store) == 1  # not acked: the new owner finishes it


@pytest.mark.parametrize(
    "behaviour",
    [
        pytest.param(lambda: (_ for _ in ()).throw(TransientError("blip")), id="transient"),
        pytest.param(lambda: asyncio.sleep(5), id="deadline"),
        pytest.param(
            lambda: (_ for _ in ()).throw(SandboxError(SandboxReason.TIMEOUT)), id="sandbox-first"
        ),
        pytest.param(lambda: (_ for _ in ()).throw(RuntimeError("bug")), id="unexpected"),
    ],
)
async def test_retryable_failures_release_without_ack(
    env: tuple[PipelineStore, Repository], behaviour: Callable[[], Any]
) -> None:
    store, repo = env
    await _seed(store)

    async def call() -> None:
        result = behaviour()
        if asyncio.iscoroutine(result):
            await result
        else:
            next(result)

    runner = _runner(store, repo, ScriptedHandler(call), deadline=1)

    async def released() -> bool:
        return (
            await store.redis.hget(store.keys.doc("d1"), "status") == "parsing"
            and not await store.redis.exists(store.keys.lease("d1"))
            and not runner.inflight
        )

    await _run_until(runner, released)
    assert await _pending(store) == 1


async def test_repeated_sandbox_kills_fail_permanently(
    env: tuple[PipelineStore, Repository],
) -> None:
    store, repo = env
    await _seed(store)

    async def kill() -> None:
        raise SandboxError(SandboxReason.MEMORY)

    runner = _runner(store, repo, ScriptedHandler(kill), kills=1)  # first delivery >= 1

    async def failed() -> bool:
        return await store.redis.hget(store.keys.doc("d1"), "status") == "failed"

    await _run_until(runner, failed)
    assert await store.redis.hget(store.keys.doc("d1"), "error_code") == "unprocessable_pdf"
    assert await _pending(store) == 0


async def test_drain_releases_unfinished_jobs(env: tuple[PipelineStore, Repository]) -> None:
    store, repo = env
    await _seed(store)
    handler = ScriptedHandler(lambda: asyncio.sleep(30))
    runner = _runner(store, repo, handler)

    async def started() -> bool:
        return handler.started.is_set()

    await _run_until(runner, started)
    await runner.drain(grace_seconds=0.2)
    assert handler.cancelled
    assert not await store.redis.exists(store.keys.lease("d1"))  # released for others
    assert await _pending(store) == 1
