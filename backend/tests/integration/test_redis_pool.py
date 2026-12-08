"""The Redis pool blocks briefly when exhausted instead of failing at once (M9 load test)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.config import Settings
from app.infra.redis.client import create_redis

pytestmark = pytest.mark.redis


async def _hold(client: Redis, n: int, seconds: float) -> None:
    """Occupy one pooled connection for ``seconds``."""
    await client.blpop([f"t:nothing:{n}"], timeout=seconds)


async def test_exhausted_pool_waits_for_a_connection(
    redis_client: Any, make_settings: Callable[..., Settings]
) -> None:
    client = create_redis(make_settings(redis_pool_timeout_seconds=2.0), pool_size=2, name="t")
    try:
        # Two BLPOPs hold both connections for 0.3 s; the third command must wait for one
        # to come back rather than raise MaxConnectionsError.
        held = [asyncio.create_task(_hold(client, i, 0.3)) for i in (1, 2)]
        await asyncio.sleep(0.05)
        assert await client.ping()
        await asyncio.gather(*held)
    finally:
        await client.aclose()


async def test_pool_wait_is_bounded(
    redis_client: Any, make_settings: Callable[..., Settings]
) -> None:
    client = create_redis(make_settings(redis_pool_timeout_seconds=0.1), pool_size=2, name="t")
    try:
        held = [asyncio.create_task(_hold(client, i, 1)) for i in (1, 2)]
        await asyncio.sleep(0.05)
        with pytest.raises(RedisConnectionError):
            await client.ping()
        await asyncio.gather(*held)
    finally:
        await client.aclose()
