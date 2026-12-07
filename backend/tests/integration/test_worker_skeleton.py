from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest
from redis.asyncio import Redis

from app.config import Settings
from app.worker import liveness
from app.worker import main as worker_main

pytestmark = pytest.mark.redis


async def test_heartbeat_and_graceful_stop(
    redis_client: Redis,
    make_settings: Callable[..., Settings],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    heartbeat = tmp_path / "hb"
    monkeypatch.setattr(liveness, "HEARTBEAT_FILE", heartbeat)
    settings = make_settings(heartbeat_interval_seconds=1, lease_ttl_ms=5_000)
    worker = worker_main.Worker(settings)
    alive_key = f"{settings.key_prefix}worker:{worker.consumer}:alive"

    task = asyncio.create_task(worker.run())
    for _ in range(50):
        if await redis_client.exists(alive_key):
            break
        await asyncio.sleep(0.05)
    assert await redis_client.exists(alive_key)
    ttl = await redis_client.ttl(alive_key)
    assert 0 < ttl <= liveness.LIVENESS_TTL_SECONDS
    assert heartbeat.exists()

    worker.request_stop()
    await asyncio.wait_for(task, timeout=5)
    assert not await redis_client.exists(alive_key)


def test_healthcheck_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from app.__main__ import main

    heartbeat = tmp_path / "hb"
    monkeypatch.setattr(liveness, "HEARTBEAT_FILE", heartbeat)
    assert main(["healthcheck", "worker"]) == 1
    heartbeat.touch()
    assert main(["healthcheck", "worker"]) == 0
    assert main(["bogus"]) == 2
