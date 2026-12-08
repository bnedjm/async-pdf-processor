"""API foundations against a real Redis 7: health, auth, problem details, middleware."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.api.deps import AdminDep, PrincipalDep
from app.api.main import build_services, create_app
from app.config import Settings
from app.domain.errors import Overloaded
from app.infra.storage.base import StorageUnavailableError
from app.observability.context import get_log_context

pytestmark = pytest.mark.redis

probe = APIRouter(prefix="/api/v1/_probe")


@probe.get("/whoami")
async def whoami(principal: PrincipalDep) -> dict[str, Any]:
    return {"id": principal.id, "scopes": sorted(principal.scopes)}


@probe.get("/admin")
async def admin_only(principal: AdminDep) -> dict[str, str]:
    return {"id": principal.id}


@probe.get("/overloaded")
async def overloaded() -> None:
    raise Overloaded(retry_after_seconds=7, detail="busy")


@probe.get("/boom")
async def boom() -> None:
    raise RuntimeError("secret internal detail")


@probe.get("/redis-down")
async def redis_down() -> None:
    raise RedisConnectionError("No connection available.")


@probe.get("/items/{item_id}")
async def item(item_id: int) -> dict[str, int]:
    return {"item_id": item_id}


@pytest.fixture
async def app_factory(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> AsyncIterator[Callable[..., FastAPI]]:
    created: list[FastAPI] = []

    def _factory(**overrides: Any) -> FastAPI:
        settings = make_settings(**overrides)
        app = create_app(settings, build_services(settings))
        app.include_router(probe)
        created.append(app)
        return app

    return _factory


async def _client(app: FastAPI) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_health_endpoints(app_factory: Callable[..., FastAPI]) -> None:
    app = app_factory()
    async with app.router.lifespan_context(app), await _client(app) as client:
        assert (await client.get("/health/live")).json() == {"status": "ok"}
        ready = await client.get("/health/ready")
        assert ready.status_code == 200, ready.text
        assert ready.json()["checks"] == {"redis": "ok", "scripts": "ok", "storage": "ok"}


async def test_readiness_reports_failing_dependency(
    app_factory: Callable[..., FastAPI], monkeypatch: pytest.MonkeyPatch
) -> None:
    app = app_factory()

    async def broken() -> None:
        raise StorageUnavailableError("down")

    async with app.router.lifespan_context(app), await _client(app) as client:
        monkeypatch.setattr(app.state.services.storage, "healthcheck", broken)
        ready = await client.get("/health/ready")
        assert ready.status_code == 503
        assert ready.json()["checks"]["storage"].startswith("fail")


async def test_auth_required_and_problem_details(
    app_factory: Callable[..., FastAPI], api_keys: dict[str, str]
) -> None:
    app = app_factory(auth_disabled=False)
    async with app.router.lifespan_context(app), await _client(app) as client:
        missing = await client.get("/api/v1/_probe/whoami")
        assert missing.status_code == 401
        assert missing.headers["content-type"].startswith("application/problem+json")
        assert missing.headers["www-authenticate"].startswith("Bearer")
        body = missing.json()
        assert body["code"] == "unauthenticated"
        assert body["type"] == "/problems/unauthenticated"
        assert body["request_id"] == missing.headers["x-request-id"]

        bad = await client.get(
            "/api/v1/_probe/whoami", headers={"Authorization": "Bearer app_" + "x" * 43}
        )
        assert bad.status_code == 401

        ok = await client.get(
            "/api/v1/_probe/whoami", headers={"Authorization": f"Bearer {api_keys['user']}"}
        )
        assert ok.status_code == 200
        assert ok.json() == {"id": "alice", "scopes": ["user"]}

        forbidden = await client.get(
            "/api/v1/_probe/admin", headers={"Authorization": f"Bearer {api_keys['user']}"}
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == "forbidden"

        admin = await client.get(
            "/api/v1/_probe/admin", headers={"Authorization": f"Bearer {api_keys['admin']}"}
        )
        assert admin.status_code == 200


async def test_auth_disabled_uses_dev_principal(app_factory: Callable[..., FastAPI]) -> None:
    app = app_factory(auth_disabled=True)
    async with app.router.lifespan_context(app), await _client(app) as client:
        response = await client.get("/api/v1/_probe/whoami")
        assert response.json() == {"id": "dev", "scopes": ["admin", "user"]}


async def test_error_mapping(app_factory: Callable[..., FastAPI]) -> None:
    app = app_factory()
    async with app.router.lifespan_context(app), await _client(app) as client:
        not_found = await client.get("/api/v1/nope")
        assert not_found.status_code == 404
        assert not_found.json()["code"] == "not_found"

        method = await client.post("/health/live")
        assert method.status_code == 405
        assert method.json()["code"] == "method_not_allowed"

        invalid = await client.get("/api/v1/_probe/items/not-an-int")
        assert invalid.status_code == 422
        body = invalid.json()
        assert body["code"] == "validation_error"
        assert body["errors"][0]["loc"] == ["path", "item_id"]
        assert "input" not in body["errors"][0]

        busy = await client.get("/api/v1/_probe/overloaded")
        assert busy.status_code == 503
        assert busy.headers["retry-after"] == "7"

        # Redis unreachable, or no pooled connection within the pool timeout: retryable.
        down = await client.get("/api/v1/_probe/redis-down")
        assert down.status_code == 503
        assert down.json()["code"] == "service_unavailable"
        assert down.headers["retry-after"] == "2"

        boom = await client.get("/api/v1/_probe/boom", headers={"X-Request-ID": "req-500"})
        assert boom.status_code == 500
        assert boom.headers["content-type"].startswith("application/problem+json")
        assert boom.json()["code"] == "internal_error"
        assert "secret internal detail" not in boom.text
        # The 500 keeps its request id (found in a local Docker run: it used to be null).
        assert boom.json()["request_id"] == "req-500"
        assert boom.headers["x-request-id"] == "req-500"


async def test_access_log_carries_the_principal(
    app_factory: Callable[..., FastAPI], api_keys: dict[str, str]
) -> None:
    # Regression (M9): the auth dependency was a plain `def`, so FastAPI ran it in a
    # worker thread, in a copy of the request context, and the principal it bound never
    # reached the request's log lines.
    seen: list[dict[str, Any]] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(get_log_context())

    handler = Capture()
    access = logging.getLogger("app.access")
    access.addHandler(handler)
    previous = access.level
    access.setLevel(logging.INFO)
    try:
        app = app_factory(auth_disabled=False)
        async with app.router.lifespan_context(app), await _client(app) as client:
            response = await client.get(
                "/api/v1/_probe/whoami", headers={"Authorization": f"Bearer {api_keys['user']}"}
            )
            assert response.status_code == 200
    finally:
        access.removeHandler(handler)
        access.setLevel(previous)
    assert seen
    assert seen[-1].get("principal") == "alice"


async def test_request_id_and_headers(app_factory: Callable[..., FastAPI]) -> None:
    app = app_factory()
    async with app.router.lifespan_context(app), await _client(app) as client:
        echoed = await client.get("/api/v1/_probe/whoami", headers={"X-Request-ID": "abc-123"})
        assert echoed.headers["x-request-id"] == "abc-123"
        assert echoed.headers["cache-control"] == "no-store"
        assert echoed.headers["x-content-type-options"] == "nosniff"

        hostile = await client.get(
            "/api/v1/_probe/whoami", headers={"X-Request-ID": "bad id\nwith newline"}
        )
        assert hostile.headers["x-request-id"] != "bad id\nwith newline"
        assert len(hostile.headers["x-request-id"]) == 32


async def test_metrics_use_route_templates(app_factory: Callable[..., FastAPI]) -> None:
    app = app_factory()
    async with app.router.lifespan_context(app), await _client(app) as client:
        await client.get("/api/v1/_probe/items/42")
        await client.get("/api/v1/random/path/123")
        text = (await client.get("/metrics")).text
        assert 'route="/api/v1/_probe/items/{item_id}"' in text
        assert 'route="__unmatched__"' in text
        assert "/api/v1/random/path/123" not in text


async def test_cors_preflight(app_factory: Callable[..., FastAPI]) -> None:
    app = app_factory(cors_origins="http://localhost:8080")
    async with app.router.lifespan_context(app), await _client(app) as client:
        response = await client.options(
            "/api/v1/_probe/whoami",
            headers={
                "Origin": "http://localhost:8080",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization, Idempotency-Key",
            },
        )
        assert response.status_code == 200
        assert response.headers["access-control-allow-origin"] == "http://localhost:8080"
        denied = await client.options(
            "/api/v1/_probe/whoami",
            headers={"Origin": "https://evil.test", "Access-Control-Request-Method": "GET"},
        )
        assert "access-control-allow-origin" not in denied.headers


async def test_missing_key_file_fails_fast(
    make_settings: Callable[..., Settings], tmp_path: Path
) -> None:
    from app.api.auth import ApiKeyFileError

    settings = make_settings(auth_disabled=False, api_keys_file=tmp_path / "missing.json")
    with pytest.raises(ApiKeyFileError):
        build_services(settings)
