"""FastAPI application factory."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.api.auth import ApiKeyStore
from app.api.errors import install_error_handlers
from app.api.middleware import BodyLimitMiddleware, RequestContextMiddleware
from app.api.routes import admin, batches, documents, events, health, parsers
from app.api.state import Services
from app.config import Settings, get_settings
from app.infra.redis.client import create_redis
from app.infra.redis.scripts import ScriptRegistry
from app.infra.redis.streams import ensure_groups
from app.infra.storage.base import Storage
from app.infra.storage.factory import create_storage
from app.observability.logging import configure_logging
from app.observability.tracing import configure_tracing, shutdown_tracing

logger = logging.getLogger(__name__)

EXPOSED_HEADERS = [
    "X-Request-ID",
    "ETag",
    "Location",
    "Retry-After",
    "RateLimit-Limit",
    "RateLimit-Remaining",
    "RateLimit-Reset",
    "Idempotent-Replayed",
    "X-Document-Status",
]
ALLOWED_HEADERS = [
    "Authorization",
    "Content-Type",
    "Idempotency-Key",
    "If-None-Match",
    "Last-Event-ID",
    "X-Request-ID",
]


def _untraced(scope: Any) -> bool:
    path = str(scope.get("path", ""))
    return path.startswith("/health") or path == "/metrics"


def build_services(settings: Settings, *, storage: Storage | None = None) -> Services:
    redis = create_redis(settings, name="api")
    api_keys = (
        None
        if settings.auth_disabled
        else ApiKeyStore(settings.api_keys_file, reload_seconds=settings.api_keys_reload_seconds)
    )
    return Services(
        settings=settings,
        redis=redis,
        scripts=ScriptRegistry(redis),
        storage=storage or create_storage(settings),
        api_keys=api_keys,
    )


def create_app(settings: Settings | None = None, services: Services | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(
        level=settings.log_level,
        fmt=settings.log_format,
        service=f"{settings.service_name}-api",
        env=settings.app_env.value,
    )
    if settings.auth_disabled:
        logger.warning("AUTH_DISABLED=true: every request is treated as principal 'dev'")
    configure_tracing(settings, f"{settings.service_name}-api")
    services = services or build_services(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.services = services
        try:
            await services.scripts.load_all()
            await ensure_groups(services.redis, services.repo.keys)
        except Exception:  # noqa: BLE001 - readiness retries; the process stays up
            logger.warning("Redis setup incomplete at startup; readiness will retry")
        logger.info("api started", extra={"version": __version__})
        try:
            yield
        finally:
            await services.aclose()
            shutdown_tracing()
            logger.info("api stopped")

    app = FastAPI(
        # FastAPI's native OpenTelemetry: server spans (with incoming `traceparent`),
        # dependency/endpoint spans. Active only when a tracer provider is configured
        # (OTEL_EXPORTER_OTLP_ENDPOINT). Probes and scrapes are excluded; metrics and
        # logs stay with Prometheus and our structured logs.
        telemetry={
            "auto_configure": False,  # our provider (configure_tracing) is the only exporter
            "exclude": _untraced,
            "metrics": False,
            "logs": False,
        },
        title="async-pdf-processor",
        version=__version__,
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
    )
    app.state.services = services
    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(documents.router)
    app.include_router(batches.router)
    app.include_router(parsers.router)
    app.include_router(admin.router)
    app.include_router(events.router)
    # Middleware: last added = outermost. Order: RequestContext > CORS > BodyLimit > app,
    # so 413s still carry X-Request-ID and CORS headers.
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_request_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=ALLOWED_HEADERS,
        expose_headers=EXPOSED_HEADERS,
        max_age=600,
    )
    # Outermost: request id + metrics + access log wrap everything, including CORS.
    app.add_middleware(RequestContextMiddleware)
    return app
