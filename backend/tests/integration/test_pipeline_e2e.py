"""M3 exit criteria: API + two real worker processes on Redis 7, PyPDF end to end."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from redis.asyncio import Redis

from app.config import Settings
from app.infra.redis.keys import CONSUMER_GROUP
from tests.conftest import REDIS_URL
from tests.helpers import files_part, make_pdf, running_app

pytestmark = pytest.mark.redis

BACKEND = Path(__file__).resolve().parents[2]
SAMPLES = BACKEND.parent / "samples"
TERMINAL = {"completed", "failed", "cancelled"}


@pytest.fixture
def worker_env(tmp_path: Path, key_prefix: str) -> dict[str, str]:
    return {
        **os.environ,
        "APP_ENV": "test",
        "LOG_FORMAT": "json",
        "LOG_LEVEL": "INFO",
        "REDIS_URL": REDIS_URL,
        "KEY_PREFIX": key_prefix,
        "STORAGE_BACKEND": "local",
        "LOCAL_STORAGE_DIR": str(tmp_path / "objects"),
        "HEARTBEAT_INTERVAL_SECONDS": "1",
        "LEASE_TTL_MS": "5000",
        "SANDBOX_WORKERS": "1",
        "SANDBOX_TIMEOUT_SECONDS": "20",
    }


@pytest.fixture
def workers(worker_env: dict[str, str], tmp_path: Path) -> Iterator[list[subprocess.Popen[bytes]]]:
    procs = []
    for i in range(2):
        env = {
            **worker_env,
            "METRICS_PORT": str(19_100 + i + (os.getpid() % 500) * 2),
            "WORKER_HEARTBEAT_FILE": str(tmp_path / f"hb{i}"),
        }
        log = (tmp_path / f"worker{i}.log").open("wb")
        procs.append(
            subprocess.Popen(
                [sys.executable, "-m", "app", "worker"],
                cwd=BACKEND,
                env=env,
                stdout=log,
                stderr=log,
            )
        )
    yield procs
    for proc in procs:
        proc.terminate()
    for proc in procs:
        proc.wait(timeout=20)


@pytest.fixture
async def api(
    make_settings: Callable[..., Settings], tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    async with running_app(make_settings, local_storage_dir=tmp_path / "objects") as (_a, client):
        yield client


async def _wait_terminal(client: httpx.AsyncClient, batch_id: str, timeout: float = 60) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        batch = (await client.get(f"/api/v1/batches/{batch_id}")).json()
        if all(d["status"] in TERMINAL for d in batch["documents"]):
            return batch
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail(f"batch not finished: {[d['status'] for d in batch['documents']]}")
        await asyncio.sleep(0.25)


async def test_two_workers_process_a_batch_end_to_end(
    workers: list[subprocess.Popen[bytes]],
    api: httpx.AsyncClient,
    redis_client: Redis,
    key_prefix: str,
) -> None:
    files = [
        ("latex.pdf", (SAMPLES / "latex-4-pages.pdf").read_bytes()),
        ("office.pdf", (SAMPLES / "libreoffice-1-page.pdf").read_bytes()),
        ("generated.pdf", make_pdf("alpha page", "beta page", "gamma page")),
    ]
    up = await api.post("/api/v1/documents", data={"parser": "pypdf"}, files=files_part(*files))
    assert up.status_code == 202, up.text
    batch = await _wait_terminal(api, up.json()["batch_id"])

    assert batch["status"] == "completed", batch
    by_name = {d["filename"]: d for d in batch["documents"]}
    assert by_name["latex.pdf"]["page_count"] == 4
    assert by_name["office.pdf"]["page_count"] == 1
    for doc in batch["documents"]:
        assert doc["summary_error"] == "summarizer_unavailable"  # Gemini summaries: M5
        assert doc["processing"]["parser_version"].startswith("pypdf/")
        assert doc["timings"]["parse_finished_at"] is not None

    gen_id = by_name["generated.pdf"]["id"]
    pages = (await api.get(f"/api/v1/documents/{gen_id}/pages")).json()["pages"]
    assert [p["content"].strip() for p in pages] == ["alpha page", "beta page", "gamma page"]
    content = await api.get(f"/api/v1/documents/{by_name['latex.pdf']['id']}/content")
    assert content.text.startswith("Hello, here is some text")

    p = key_prefix
    for lane in ("parse:pypdf", "summarize"):
        assert (await redis_client.xpending(f"{p}stream:{lane}", CONSUMER_GROUP))["pending"] == 0
    assert await redis_client.zcard(f"{p}idx:inflight") == 0
    assert int(await redis_client.hget(f"{p}doc:{gen_id}", "fence") or 0) == 2  # parse+summary
    events = await redis_client.xrange(f"{p}events:batch:{up.json()['batch_id']}")
    statuses = [e[1]["status"] for e in events if e[1]["doc_id"] == gen_id]
    assert statuses == ["queued", "parsing", "summarizing", "completed"]


async def test_failures_are_classified_and_dead_lettered(
    workers: list[subprocess.Popen[bytes]],
    api: httpx.AsyncClient,
    redis_client: Redis,
    key_prefix: str,
) -> None:
    files = [
        ("locked.pdf", (SAMPLES / "password-protected.pdf").read_bytes()),
        ("broken.pdf", b"%PDF-1.7\n" + b"\x00garbage" * 50),
        ("scans.pdf", (SAMPLES / "images-only-6-pages.pdf").read_bytes()),
    ]
    up = await api.post("/api/v1/documents", data={"parser": "pypdf"}, files=files_part(*files))
    batch = await _wait_terminal(api, up.json()["batch_id"])
    by_name = {d["filename"]: d for d in batch["documents"]}

    assert by_name["locked.pdf"]["status"] == "failed"
    assert by_name["locked.pdf"]["error"]["code"] == "encrypted_pdf"
    assert by_name["broken.pdf"]["error"]["code"] == "invalid_pdf"
    scans = by_name["scans.pdf"]
    assert scans["status"] == "completed"
    assert any(w.startswith("pages_without_text:") for w in scans["warnings"])
    assert batch["status"] == "partially_failed"

    dead = await redis_client.xrange(f"{key_prefix}stream:dead")
    assert sorted(e[1]["error_code"] for e in dead) == ["encrypted_pdf", "invalid_pdf"]


async def test_duplicate_and_unsupported_jobs(
    workers: list[subprocess.Popen[bytes]],
    api: httpx.AsyncClient,
    redis_client: Redis,
    key_prefix: str,
) -> None:
    p = key_prefix
    up = await api.post(
        "/api/v1/documents", data={"parser": "pypdf"}, files=files_part(("a.pdf", make_pdf("x")))
    )
    batch_id = up.json()["batch_id"]
    doc_id = up.json()["documents"][0]["id"]
    await _wait_terminal(api, batch_id)
    before = await redis_client.hgetall(f"{p}doc:{doc_id}")

    # A duplicate delivery of an already-processed job is acked and changes nothing.
    await redis_client.xadd(
        f"{p}stream:parse:pypdf", {"schema_version": "1", "doc_id": doc_id, "batch_id": batch_id}
    )
    # A job from an unknown future schema is dead-lettered, never crashes a worker.
    await redis_client.xadd(f"{p}stream:parse:pypdf", {"schema_version": "99", "doc_id": "z"})

    for _ in range(80):
        pending = await redis_client.xpending(f"{p}stream:parse:pypdf", CONSUMER_GROUP)
        info = await redis_client.xinfo_groups(f"{p}stream:parse:pypdf")
        if pending["pending"] == 0 and info[0]["lag"] == 0:
            break
        await asyncio.sleep(0.25)
    assert await redis_client.hgetall(f"{p}doc:{doc_id}") == before
    dead = await redis_client.xrange(f"{p}stream:dead")
    assert dead[-1][1]["error_code"] == "unsupported_schema"
    assert all(w.poll() is None for w in workers)  # both workers still alive
