"""Every branch of the M2 Lua scripts against a real Redis 7 (docs/10 quality gates)."""

from __future__ import annotations

import asyncio

import pytest
from redis.asyncio import Redis

from app.infra.redis.scripts import ScriptRegistry

pytestmark = pytest.mark.redis


@pytest.fixture
async def scripts(redis_client: Redis) -> ScriptRegistry:
    registry = ScriptRegistry(redis_client)
    await registry.load_all()
    return registry


async def test_token_bucket_consumes_refills_and_reports_wait(
    redis_client: Redis, scripts: ScriptRegistry, key_prefix: str
) -> None:
    bucket = f"{key_prefix}rl:test"
    # capacity 3, refill 10 tokens/s
    results = [
        await scripts.call("token_bucket_take", [bucket], [3, 10, 1, 60_000]) for _ in range(4)
    ]
    assert [r[0] for r in results] == [1, 1, 1, 0]
    assert [r[1] for r in results[:3]] == [2, 1, 0]
    assert 1 <= results[3][2] <= 100  # needs ~100 ms for one token
    assert 0 < await redis_client.pttl(bucket) <= 60_000

    await asyncio.sleep(0.25)  # ~2.5 tokens refilled
    allowed, remaining, wait = await scripts.call("token_bucket_take", [bucket], [3, 10, 2, 60_000])
    assert (allowed, wait) == (1, 0)
    assert remaining == 0


async def test_token_bucket_cost_above_capacity_never_allowed(
    scripts: ScriptRegistry, key_prefix: str
) -> None:
    allowed, _remaining, wait = await scripts.call(
        "token_bucket_take", [f"{key_prefix}rl:big"], [2, 1, 5, 60_000]
    )
    assert allowed == 0
    assert wait > 0


async def test_cancel_document_branches(
    redis_client: Redis, scripts: ScriptRegistry, key_prefix: str
) -> None:
    p = key_prefix
    keys = [f"{p}doc:d1", f"{p}lease:d1", f"{p}idx:inflight", f"{p}events:batch:b1"]
    now = "2026-12-07T15:00:00.000Z"

    assert await scripts.call("cancel_document", keys, ["d1", now]) == 0  # missing

    await redis_client.hset(f"{p}doc:d1", mapping={"status": "parsing"})
    await redis_client.set(f"{p}lease:d1", "w|1")
    await redis_client.zadd(f"{p}idx:inflight", {"d1": 1})
    assert await scripts.call("cancel_document", keys, ["d1", now]) == 1
    assert await redis_client.hget(f"{p}doc:d1", "status") == "cancelled"
    assert await redis_client.hget(f"{p}doc:d1", "finished_at") == now
    assert not await redis_client.exists(f"{p}lease:d1")
    assert await redis_client.zscore(f"{p}idx:inflight", "d1") is None
    events = await redis_client.xrange(f"{p}events:batch:b1")
    assert events[-1][1] == {"doc_id": "d1", "status": "cancelled", "updated_at": now}

    # Terminal documents are not modified and emit no event.
    assert await scripts.call("cancel_document", keys, ["d1", now]) == 2
    await redis_client.hset(f"{p}doc:d1", "status", "completed")
    assert await scripts.call("cancel_document", keys, ["d1", now]) == 2
    assert await redis_client.hget(f"{p}doc:d1", "status") == "completed"
    assert await redis_client.xlen(f"{p}events:batch:b1") == 1
