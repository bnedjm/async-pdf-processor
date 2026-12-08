"""Run the API and the worker as the *real* restricted Redis users.

The ACL rules are read from docker-compose.yml (the redis service's REDIS_ACL_*_RULES,
which infra/redis/entrypoint.sh writes into the ACL file). Any command the app or a Lua
script needs but the ACL forbids fails here, not in production. (M2 found exactly that:
Lua scripts calling TIME, which is only in @fast.)
"""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
import yaml
from redis.asyncio import Redis

from app.config import Settings
from tests.helpers import files_part, make_pdf, running_app

pytestmark = pytest.mark.redis

REPO = Path(__file__).resolve().parents[3]
COMPOSE = REPO / "docker-compose.yml"
ENTRYPOINT = REPO / "infra" / "redis" / "entrypoint.sh"


def acl_rules(user: str) -> list[str]:
    compose = yaml.safe_load(COMPOSE.read_text())
    env = compose["services"]["redis"]["environment"]
    rules = env[f"REDIS_ACL_{user.upper()}_RULES"]
    assert isinstance(rules, str)
    return rules.split()


def test_entrypoint_uses_the_compose_rules() -> None:
    text = ENTRYPOINT.read_text()
    assert "user api on >${API_PW} ${REDIS_ACL_API_RULES}" in text
    assert "user worker on >${WORKER_PW} ${REDIS_ACL_WORKER_RULES}" in text
    assert "+time" in acl_rules("api")
    assert "+time" in acl_rules("worker")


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


async def test_readiness_fails_when_the_acl_is_stale(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    """Found in a local Docker run: an old ACL (without +time) passed readiness, and every
    upload then failed. Readiness now executes a script, so it reports the problem."""
    name = f"test-stale-{secrets.token_hex(4)}"
    password = secrets.token_hex(16)
    stale = [rule for rule in acl_rules("api") if rule != "+time"]
    await redis_client.execute_command("ACL", "SETUSER", name, "on", f">{password}", *stale)
    try:
        async with running_app(make_settings, redis_username=name, redis_password=password) as (
            _app,
            client,
        ):
            ready = await client.get("/health/ready")
        assert ready.status_code == 503
        assert ready.json()["checks"]["scripts"].startswith("fail")
    finally:
        await redis_client.acl_deluser(name)


async def test_recovery_and_admin_as_restricted_users(
    acl_user: tuple[str, str],
    worker_acl_user: tuple[str, str],
    make_settings: Callable[..., Settings],
    redis_client: Redis,
    key_prefix: str,
    tmp_path: Path,
) -> None:
    """M4 commands: XPENDING IDLE, XCLAIM, XINFO, XGROUP DELCONSUMER, XREVRANGE, XDEL and
    the leader/reconcile/replay scripts, as the restricted users."""
    import asyncio

    from app.domain.enums import Lane
    from app.infra.redis.client import create_redis
    from app.infra.redis.scripts import ScriptRegistry
    from app.infra.redis.streams import ensure_groups
    from app.infra.storage.local import LocalStorage
    from app.pipeline.store import PipelineStore
    from app.repository import Repository
    from app.worker.handlers import UnavailableSummarizer
    from app.worker.maintenance import Maintenance
    from app.worker.runner import LaneRunner

    w_user, w_pass = worker_acl_user
    settings = make_settings(
        redis_username=w_user,
        redis_password=w_pass,
        stuck_after_seconds=1,
        consumer_cleanup_idle_seconds=1,
    )
    redis = create_redis(settings, name="acl-test")
    scripts = ScriptRegistry(redis)
    await scripts.load_all()
    store = PipelineStore(redis, scripts, settings)
    await ensure_groups(redis, store.keys)
    p = key_prefix
    try:
        async with running_app(make_settings, local_storage_dir=tmp_path / "o") as (_a, admin):
            up = await admin.post(
                "/api/v1/documents",
                data={"parser": "pypdf"},
                files=files_part(("a.pdf", make_pdf())),
            )
            doc_id = up.json()["documents"][0]["id"]
        # A summarize job delivered to a dead consumer three times: exhausted on reclaim.
        await redis_client.hset(
            f"{p}doc:{doc_id}", mapping={"status": "summarizing", "page_count": "1"}
        )
        stream = f"{p}stream:summarize"
        mid = await redis_client.xadd(
            stream, {"schema_version": "1", "doc_id": doc_id, "batch_id": "b"}
        )
        await redis_client.xreadgroup("workers", "gone", {stream: ">"}, count=1)
        for _ in range(2):
            await redis_client.xclaim(stream, "workers", "gone", 0, [mid])
        await asyncio.sleep(1.1)

        runner = LaneRunner(
            lane=Lane.SUMMARIZE,
            handler=UnavailableSummarizer(store),
            store=store,
            repo=Repository(redis, scripts, settings),
            redis=redis,
            consumer="acl-worker",
            concurrency=1,
            deadline_seconds=10,
            sandbox_kills_before_fail=2,
            max_deliveries=3,
            claim_idle_ms=1_000,
        )
        assert await runner.reclaim_once() == 1
        await runner.drain(10)
        maintenance = Maintenance(
            settings=settings, store=store, storage=LocalStorage(tmp_path / "o"), consumer="x"
        )
        await redis_client.zadd(f"{p}idx:inflight", {doc_id: 1})
        assert await maintenance.tick()
        await maintenance.reconcile_once()
        await maintenance.sweep_once()
        await maintenance.cleanup_consumers()

        a_user, a_pass = acl_user
        async with running_app(make_settings, redis_username=a_user, redis_password=a_pass) as (
            _a,
            client,
        ):
            assert (await client.get("/api/v1/admin/queues")).status_code == 200
            dead = (await client.get("/api/v1/admin/dead-letters")).json()["items"]
            assert dead
            assert dead[0]["doc_id"] == doc_id
            replay = await client.post(f"/api/v1/admin/dead-letters/{dead[0]['id']}/replay")
            assert replay.status_code == 202, replay.text
    finally:
        await redis.aclose()


async def test_llm_platform_as_restricted_worker(
    worker_acl_user: tuple[str, str],
    acl_user: tuple[str, str],
    make_settings: Callable[..., Settings],
    redis_client: Redis,
    key_prefix: str,
) -> None:
    """M5 scripts (llm_quota_take, llm_tokens_adjust, circuit_breaker) and the summarize
    lane as the worker user; the circuit state as the api user."""
    from app.domain.enums import Lane
    from app.infra.redis.client import create_redis
    from app.infra.redis.scripts import ScriptRegistry
    from app.infra.redis.streams import ensure_groups
    from app.pipeline.store import PipelineStore
    from app.repository import Repository
    from app.worker.runner import LaneRunner
    from app.worker.summarizer import GeminiSummarizer
    from tests.llm_fakes import FakeModels, RecordingSleep, make_client, response

    w_user, w_pass = worker_acl_user
    settings = make_settings(
        redis_username=w_user, redis_password=w_pass, gemini_api_key="k", gemini_rpd=100
    )
    redis = create_redis(settings, name="acl-llm")
    try:
        scripts = ScriptRegistry(redis)
        await scripts.load_all()
        store = PipelineStore(redis, scripts, settings)
        await ensure_groups(redis, store.keys)
        p = key_prefix
        await redis_client.hset(
            f"{p}doc:d1",
            mapping={
                "id": "d1",
                "batch_id": "b1",
                "owner": "dev",
                "filename": "a.pdf",
                "parser": "pypdf",
                "status": "summarizing",
                "object_key": "uploads/d1.pdf",
                "size_bytes": "1",
                "sha256": "0" * 64,
                "content_format": "text",
                "created_at": "2026-12-08T00:00:00.000Z",
                "updated_at": "2026-12-08T00:00:00.000Z",
                "expires_at": "2026-12-09T00:00:00.000Z",
                "page_count": "1",
            },
        )
        await redis_client.hset(f"{p}doc:d1:pages", "1", "some text")
        mid = await redis_client.xadd(
            f"{p}stream:summarize", {"schema_version": "1", "doc_id": "d1", "batch_id": "b1"}
        )
        await redis_client.xreadgroup("workers", "w", {f"{p}stream:summarize": ">"}, count=1)

        models = FakeModels(default=response("ok", input_tokens=50))
        client = make_client(settings, scripts, models, sleep=RecordingSleep())
        repo = Repository(redis, scripts, settings)
        runner = LaneRunner(
            lane=Lane.SUMMARIZE,
            handler=GeminiSummarizer(store, repo, client, settings),
            store=store,
            repo=repo,
            redis=redis,
            consumer="w",
            concurrency=1,
            deadline_seconds=10,
            sandbox_kills_before_fail=2,
        )
        runner._spawn(str(mid), {"schema_version": "1", "doc_id": "d1", "batch_id": "b1"})
        await runner.drain(10)
        assert await redis_client.hget(f"{p}doc:d1", "summary") == "ok"
        await client.circuit.record_failure("x")
        await client.circuit.open_for(1, "x")
        assert (await client.circuit.check()).state.value == "open"

        a_user, a_pass = acl_user
        async with running_app(make_settings, redis_username=a_user, redis_password=a_pass) as (
            _a,
            api,
        ):
            queues = await api.get("/api/v1/admin/queues")
            assert queues.json()["circuit"] == "open"
    finally:
        await redis.aclose()
