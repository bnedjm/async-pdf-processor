"""Pure-ASGI middleware (no BaseHTTPMiddleware: it buffers and breaks streaming/SSE).

RequestContextMiddleware:
  * accepts a well-formed ``X-Request-ID`` or generates one, binds it to the log context
    and returns it on every response;
  * records RED metrics using the *route template* (bounded label cardinality);
  * writes one structured access-log line per request;
  * adds baseline security/caching headers to API responses.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.observability.context import scoped
from app.observability.metrics import HTTP_LATENCY, HTTP_REQUESTS

access_logger = logging.getLogger("app.access")

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_UNMATCHED = "__unmatched__"


def _route_template(scope: Scope) -> str:
    route: Any = scope.get("route")
    path = getattr(route, "path", None)
    return str(path) if path else _UNMATCHED


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = _header(scope, b"x-request-id")
        request_id = (
            incoming if incoming and _REQUEST_ID_RE.fullmatch(incoming) else uuid.uuid4().hex
        )
        method: str = scope["method"]
        path: str = scope["path"]
        is_api = path.startswith("/api/")
        status_holder = {"status": 500}
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
                headers.setdefault("X-Content-Type-Options", "nosniff")
                if is_api:
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        with scoped(request_id=request_id):
            try:
                await self.app(scope, receive, send_wrapper)
            finally:
                elapsed = time.perf_counter() - start
                route = _route_template(scope)
                status = status_holder["status"]
                if route != "/metrics":
                    HTTP_REQUESTS.labels(route=route, method=method, status=str(status)).inc()
                    HTTP_LATENCY.labels(route=route, method=method).observe(elapsed)
                if not path.startswith("/health") and route != "/metrics":
                    access_logger.info(
                        "request",
                        extra={
                            "method": method,
                            "path": path,
                            "route": route,
                            "status": status,
                            "duration_ms": round(elapsed * 1000, 2),
                            "client_ip": _client_ip(scope),
                        },
                    )


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key == name:
            return str(value.decode("latin-1"))
    return None


def _client_ip(scope: Scope) -> str | None:
    client = scope.get("client")
    return str(client[0]) if client else None
