"""Liveness, readiness and metrics endpoints (not under /api; not exposed by the edge)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse

from app.api.deps import ServicesDep
from app.infra.redis.streams import ensure_groups
from app.observability.metrics import render_latest

logger = logging.getLogger(__name__)
router = APIRouter(include_in_schema=False)

CHECK_TIMEOUT_SECONDS = 1.0


@router.get("/health/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
async def ready(services: ServicesDep) -> JSONResponse:
    checks: dict[str, str] = {}

    async def run(name: str, coro: Any) -> None:
        try:
            await asyncio.wait_for(coro, timeout=CHECK_TIMEOUT_SECONDS)
            checks[name] = "ok"
        except Exception as exc:  # noqa: BLE001 - health checks report every failure
            checks[name] = f"fail: {type(exc).__name__}"
            logger.warning("readiness check failed", extra={"check": name, "error": str(exc)})

    async def scripts() -> None:
        if not services.scripts.loaded:
            await services.scripts.load_all()
            await ensure_groups(services.redis, services.repo.keys)
        # EXECUTE a script (cost 0): a stale or wrong ACL (e.g. missing TIME) makes the
        # API unready instead of failing the first real upload.
        await services.scripts.call(
            "token_bucket_take", [services.repo.keys.api_rate("__readiness__")], [1, 1, 0, 10_000]
        )

    await run("redis", services.redis.ping())
    if checks["redis"] == "ok":
        await run("scripts", scripts())
    else:
        checks["scripts"] = "skipped"
    await run("storage", services.storage.healthcheck())

    healthy = all(value == "ok" for value in checks.values())
    return JSONResponse(
        {"status": "ok" if healthy else "fail", "checks": checks},
        status_code=200 if healthy else 503,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/metrics")
async def metrics() -> Response:
    payload, content_type = render_latest()
    return Response(payload, media_type=content_type)
