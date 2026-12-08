"""Chaos tests with real worker processes (docs/10, M4 exit criteria).

Timings are compressed: lease 2.5 s, heartbeat 1 s, claim after 3 s idle, reclaim every
second. The test document is the 117-page sample twice (234 pages, a few seconds of
parsing), which gives a window to kill or freeze a worker mid-parse.
"""

from __future__ import annotations

import asyncio
import io
import os
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from redis.asyncio import Redis

from app.config import Settings
from tests.conftest import REDIS_URL
from tests.helpers import files_part, running_app

pytestmark = pytest.mark.redis

BACKEND = Path(__file__).resolve().parents[2]
SAMPLES = BACKEND.parent / "samples"


@pytest.fixture(scope="module")
def big_pdf() -> bytes:
    import pypdf

    writer = pypdf.PdfWriter()
    for _ in range(2):
        writer.append(str(SAMPLES / "geotopo-thesis-117-pages.pdf"))
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class Workers:
    def __init__(self, env: dict[str, str], tmp: Path) -> None:
        self.env = env
        self.tmp = tmp
        self.procs: list[subprocess.Popen[bytes]] = []

    def start(self) -> subprocess.Popen[bytes]:
        n = len(self.procs)
        env = {
            **self.env,
            "METRICS_PORT": str(19_300 + n + (os.getpid() % 300) * 3),
            "WORKER_HEARTBEAT_FILE": str(self.tmp / f"hb{n}"),
        }
        log = (self.tmp / f"worker{n}.log").open("wb")
        proc = subprocess.Popen(
            [sys.executable, "-m", "app", "worker"], cwd=BACKEND, env=env, stdout=log, stderr=log
        )
        self.procs.append(proc)
        return proc

    def log(self, n: int) -> str:
        return (self.tmp / f"worker{n}.log").read_text(errors="replace")

    def stop_all(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                os.kill(proc.pid, signal.SIGCONT)
                proc.terminate()
        for proc in self.procs:
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()


@pytest.fixture
def workers(tmp_path: Path, key_prefix: str) -> Iterator[Workers]:
    env = {
        **os.environ,
        "APP_ENV": "test",
        "LOG_FORMAT": "json",
        "REDIS_URL": REDIS_URL,
        "KEY_PREFIX": key_prefix,
        "STORAGE_BACKEND": "local",
        "LOCAL_STORAGE_DIR": str(tmp_path / "objects"),
        "HEARTBEAT_INTERVAL_SECONDS": "1",
        "LEASE_TTL_MS": "2500",
        "CLAIM_IDLE_MS": "3000",
        "RECLAIM_INTERVAL_SECONDS": "1",
        "SANDBOX_WORKERS": "1",
        "SANDBOX_TIMEOUT_SECONDS": "60",
    }
    group = Workers(env, tmp_path)
    yield group
    group.stop_all()


@pytest.fixture
async def api(
    make_settings: Callable[..., Settings], tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    async with running_app(
        make_settings, local_storage_dir=tmp_path / "objects", max_file_size_mb=20
    ) as (_a, client):
        yield client


async def _upload(api: httpx.AsyncClient, pdf: bytes) -> tuple[str, str]:
    up = await api.post(
        "/api/v1/documents", data={"parser": "pypdf"}, files=files_part(("big.pdf", pdf))
    )
    assert up.status_code == 202, up.text
    return up.json()["batch_id"], up.json()["documents"][0]["id"]


async def _wait_status(
    api: httpx.AsyncClient, doc_id: str, wanted: set[str], limit: float = 90
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + limit
    while True:
        resp = await api.get(f"/api/v1/documents/{doc_id}")
        if resp.status_code == 200 and resp.json()["status"] in wanted:
            body: dict[str, Any] = resp.json()
            return body
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail(f"document never reached {wanted}: {resp.text[:300]}")
        await asyncio.sleep(0.1)


async def _summarizing_events(redis: Redis, prefix: str, batch_id: str, doc_id: str) -> int:
    events = await redis.xrange(f"{prefix}events:batch:{batch_id}")
    return sum(1 for _id, f in events if f["doc_id"] == doc_id and f["status"] == "summarizing")


async def test_kill_9_mid_parse_is_reclaimed_and_completed_once(
    workers: Workers, api: httpx.AsyncClient, redis_client: Redis, key_prefix: str, big_pdf: bytes
) -> None:
    first = workers.start()
    batch_id, doc_id = await _upload(api, big_pdf)
    await _wait_status(api, doc_id, {"parsing"})
    first.kill()  # SIGKILL mid-parse: no cleanup, lease left to expire
    first.wait(timeout=10)

    workers.start()
    doc = await _wait_status(api, doc_id, {"completed", "failed"})
    assert doc["status"] == "completed", doc
    assert doc["page_count"] == 234
    assert await _summarizing_events(redis_client, key_prefix, batch_id, doc_id) == 1
    assert "job reclaimed" in workers.log(1)


async def test_frozen_worker_cannot_overwrite_after_losing_its_lease(
    workers: Workers, api: httpx.AsyncClient, redis_client: Redis, key_prefix: str, big_pdf: bytes
) -> None:
    frozen = workers.start()
    batch_id, doc_id = await _upload(api, big_pdf)
    await _wait_status(api, doc_id, {"parsing"})
    os.kill(frozen.pid, signal.SIGSTOP)  # e.g. a GC pause or a stalled VM

    workers.start()  # takes over after the lease expires and the job is idle
    doc = await _wait_status(api, doc_id, {"completed"})
    fence_after_takeover = int(await redis_client.hget(f"{key_prefix}doc:{doc_id}", "fence") or 0)

    os.kill(frozen.pid, signal.SIGCONT)  # the stale worker wakes up with a parse result
    await asyncio.sleep(4)

    final = (await api.get(f"/api/v1/documents/{doc_id}")).json()
    assert final["status"] == "completed"
    assert final["updated_at"] == doc["updated_at"]  # nothing was overwritten
    assert await _summarizing_events(redis_client, key_prefix, batch_id, doc_id) == 1
    assert int(await redis_client.hget(f"{key_prefix}doc:{doc_id}", "fence") or 0) == (
        fence_after_takeover
    )
    assert frozen.poll() is None  # the stale worker survived and simply gave up
    assert "lease lost" in workers.log(0)


async def test_delete_mid_parse_cancels_and_nothing_is_resurrected(
    workers: Workers, api: httpx.AsyncClient, redis_client: Redis, key_prefix: str, big_pdf: bytes
) -> None:
    workers.start()
    _batch_id, doc_id = await _upload(api, big_pdf)
    await _wait_status(api, doc_id, {"parsing"})
    assert (await api.delete(f"/api/v1/documents/{doc_id}")).status_code == 204

    await asyncio.sleep(8)  # parse finishes; commit must be refused; reclaim then acks
    p = key_prefix
    assert not await redis_client.exists(f"{p}doc:{doc_id}", f"{p}doc:{doc_id}:pages")
    assert (await api.get(f"/api/v1/documents/{doc_id}")).status_code == 404
    assert (await redis_client.xpending(f"{p}stream:parse:pypdf", "workers"))["pending"] == 0
    assert await redis_client.xlen(f"{p}stream:summarize") == 0
