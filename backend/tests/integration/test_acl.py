"""Run the API as the *real* restricted Redis user.

The ACL rules are read from infra/redis/entrypoint.sh (the file the container uses), so
any command the app or a Lua script needs but the ACL forbids fails here, not in
production. (M2 found exactly that: Lua scripts calling TIME, which is only in @fast.)
"""

from __future__ import annotations

import re
import secrets
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from redis.asyncio import Redis

from app.config import Settings
from tests.helpers import files_part, make_pdf, running_app

pytestmark = pytest.mark.redis

ENTRYPOINT = Path(__file__).resolve().parents[3] / "infra" / "redis" / "entrypoint.sh"


def acl_rules(user: str) -> list[str]:
    text = ENTRYPOINT.read_text()
    match = re.search(rf"^user {user} on >\$\{{\w+\}} (.+)$", text, re.MULTILINE)
    assert match, f"no ACL line for {user!r} in {ENTRYPOINT}"
    return match.group(1).split()


@pytest.fixture
async def acl_user(redis_client: Redis) -> AsyncIterator[tuple[str, str]]:
    name = f"test-api-{secrets.token_hex(4)}"
    password = secrets.token_hex(16)
    await redis_client.acl_setuser(name, enabled=True, reset=True)
    await redis_client.execute_command(
        "ACL", "SETUSER", name, "on", f">{password}", *acl_rules("api")
    )
    try:
        yield name, password
    finally:
        await redis_client.acl_deluser(name)


async def test_api_flow_as_restricted_redis_user(
    acl_user: tuple[str, str], make_settings: Callable[..., Settings], redis_client: Redis
) -> None:
    username, password = acl_user
    async with running_app(make_settings, redis_username=username, redis_password=password) as (
        _app,
        client,
    ):
        ready = await client.get("/health/ready")
        assert ready.json()["checks"]["scripts"] == "ok", ready.text

        up = await client.post(
            "/api/v1/documents",
            data={"parser": "pypdf"},
            files=files_part(("a.pdf", make_pdf("one")), ("b.pdf", make_pdf("two"))),
            headers={"Idempotency-Key": "acl-1"},
        )
        assert up.status_code == 202, up.text
        replay = await client.post(
            "/api/v1/documents",
            data={"parser": "pypdf"},
            files=files_part(("a.pdf", make_pdf("one")), ("b.pdf", make_pdf("two"))),
            headers={"Idempotency-Key": "acl-1"},
        )
        assert replay.headers.get("idempotent-replayed") == "true"

        batch_id = up.json()["batch_id"]
        doc_id = up.json()["documents"][0]["id"]
        for url in (
            f"/api/v1/batches/{batch_id}",
            "/api/v1/batches",
            f"/api/v1/documents/{doc_id}",
            f"/api/v1/documents/{doc_id}/pages",
            "/api/v1/parsers",
        ):
            assert (await client.get(url)).status_code == 200, url
        assert (await client.delete(f"/api/v1/documents/{doc_id}")).status_code == 204
        assert (await client.delete(f"/api/v1/batches/{batch_id}")).status_code == 204


async def test_restricted_user_cannot_run_dangerous_commands(
    acl_user: tuple[str, str],
) -> None:
    username, password = acl_user
    from tests.conftest import REDIS_URL

    client = Redis.from_url(REDIS_URL, username=username, password=password)
    try:
        for command in (
            ("FLUSHALL",),
            ("KEYS", "*"),
            ("CONFIG", "GET", "*"),
            ("DEBUG", "SLEEP", "0"),
        ):
            with pytest.raises(Exception, match=r"NOPERM|no permissions|not allowed"):
                await client.execute_command(*command)
    finally:
        await client.aclose()


@pytest.fixture
async def worker_acl_user(redis_client: Redis) -> AsyncIterator[tuple[str, str]]:
    name = f"test-worker-{secrets.token_hex(4)}"
    password = secrets.token_hex(16)
    await redis_client.execute_command(
        "ACL", "SETUSER", name, "on", f">{password}", *acl_rules("worker")
    )
    try:
        yield name, password
    finally:
        await redis_client.acl_deluser(name)


async def test_pipeline_as_restricted_redis_users(
    acl_user: tuple[str, str],
    worker_acl_user: tuple[str, str],
    make_settings: Callable[..., Settings],
    redis_client: Redis,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """API as `api`, worker as `worker`: every command and Lua script of the pipeline
    (lease, renew, commits, events, acks) must be allowed by the real ACL file."""
    import asyncio

    from app.worker import liveness
    from app.worker.main import Worker

    monkeypatch.setattr(liveness, "HEARTBEAT_FILE", tmp_path / "hb")
    objects = tmp_path / "objects"
    w_user, w_pass = worker_acl_user
    worker = Worker(
        make_settings(
            redis_username=w_user,
            redis_password=w_pass,
            local_storage_dir=objects,
            heartbeat_interval_seconds=1,
            lease_ttl_ms=5_000,
            sandbox_workers=1,
        )
    )
    task = asyncio.create_task(worker.run())
    a_user, a_pass = acl_user
    try:
        async with running_app(
            make_settings, redis_username=a_user, redis_password=a_pass, local_storage_dir=objects
        ) as (_app, client):
            up = await client.post(
                "/api/v1/documents",
                data={"parser": "pypdf"},
                files=files_part(("a.pdf", make_pdf("restricted users work"))),
            )
            assert up.status_code == 202, up.text
            doc_id = up.json()["documents"][0]["id"]
            for _ in range(120):
                doc = (await client.get(f"/api/v1/documents/{doc_id}")).json()
                if doc["status"] in {"completed", "failed"}:
                    break
                await asyncio.sleep(0.25)
            assert doc["status"] == "completed", doc
            pages = (await client.get(f"/api/v1/documents/{doc_id}/pages")).json()["pages"]
            assert pages[0]["content"].strip() == "restricted users work"
    finally:
        worker.request_stop()
        await asyncio.wait_for(task, timeout=30)
