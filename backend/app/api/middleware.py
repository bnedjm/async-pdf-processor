"""Pure-ASGI middleware (no BaseHTTPMiddleware: it buffers and breaks streaming/SSE).

RequestContextMiddleware:
  * accepts a well-formed ``X-Request-ID`` or generates one, binds it to the log context
    and returns it on every response;
  * records RED metrics using the *route template* (bounded label cardinality);
  * writes one structured access-log line per request;
  * adds baseline security/caching headers to API responses.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.domain.errors import AppError, InternalError, RequestTooLarge
from app.observability.audit import reset_client_ip, set_client_ip
from app.observability.context import request_id, scoped
from app.observability.metrics import HTTP_LATENCY, HTTP_REQUESTS

access_logger = logging.getLogger("app.access")
logger = logging.getLogger(__name__)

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
                status_holder["started"] = 1
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request_id
                headers.setdefault("X-Content-Type-Options", "nosniff")
                if is_api:
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        ip_token = set_client_ip(_client_ip(scope))
        with scoped(request_id=request_id):
            try:
                await self.app(scope, receive, send_wrapper)
            except Exception:
                # Rendered HERE (inside the request context) rather than by Starlette's
                # outermost ServerErrorMiddleware, so the 500 keeps its request id.
                logger.exception("unhandled error")
                if status_holder.get("started"):
                    raise  # headers already sent: nothing better to do than abort
                await send_problem(
                    scope, send_wrapper, InternalError("Unexpected error; quote the request_id.")
                )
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
                reset_client_ip(ip_token)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key == name:
            return str(value.decode("latin-1"))
    return None


def _client_ip(scope: Scope) -> str | None:
    client = scope.get("client")
    return str(client[0]) if client else None


class BodyLimitMiddleware:
    """Layer 2 of the upload limits (docs/03 "Upload limits").

    * ``Content-Length`` above the limit -> 413 immediately, the body is never read.
    * Otherwise (including chunked bodies) bytes are counted as they arrive and the
      request is aborted with 413 as soon as the limit is crossed, so oversized
      uploads are not spooled to disk in full.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return

        declared = _header(scope, b"content-length")
        if declared is not None:
            try:
                too_big = int(declared) > self.max_bytes
            except ValueError:
                too_big = False
            if too_big:
                await _send_problem(scope, send, self.max_bytes)
                return

        received = 0
        limit = self.max_bytes

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise RequestTooLarge(_too_large_detail(limit))
            return message

        await self.app(scope, limited_receive, send)


def _too_large_detail(limit: int) -> str:
    return f"Request body exceeds {limit // 1_048_576} MB."


async def _send_problem(scope: Scope, send: Send, limit: int) -> None:
    await send_problem(scope, send, RequestTooLarge(_too_large_detail(limit)))


async def send_problem(scope: Scope, send: Send, error: AppError) -> None:
    """Write a Problem Details response directly at the ASGI level."""
    body = json.dumps(
        {
            "type": error.problem_type(),
            "title": error.title,
            "status": error.status,
            "detail": error.detail,
            "instance": scope.get("path", ""),
            "code": error.code,
            "request_id": request_id(),
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": error.status,
            "headers": [
                (b"content-type", b"application/problem+json"),
                (b"content-length", str(len(body)).encode()),
                (b"connection", b"close"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
