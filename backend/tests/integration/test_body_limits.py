"""Oversized or unauthenticated uploads are rejected BEFORE the body is read in full.

These drive the ASGI app directly with a receive() that counts how much of the body
the server actually pulled (an HTTP client would hide that).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from redis.asyncio import Redis

from app.api.main import build_services, create_app
from app.config import Settings

pytestmark = pytest.mark.redis

CHUNK = 64 * 1024


PREFIX = (
    b'--xyz\r\nContent-Disposition: form-data; name="parser"\r\n\r\npypdf\r\n'
    b'--xyz\r\nContent-Disposition: form-data; name="files"; filename="big.pdf"\r\n'
    b"Content-Type: application/pdf\r\n\r\n%PDF-1.7\n"
)


class SlowBody:
    """A well-formed multipart upload whose single file part keeps streaming, delivered
    in CHUNK pieces; records how much of it the server pulled."""

    def __init__(self, total: int) -> None:
        self.total = total
        self.sent = 0
        self.pulls = 0

    async def receive(self) -> dict[str, Any]:
        self.pulls += 1
        size = min(CHUNK, self.total - self.sent)
        chunk = PREFIX if self.sent == 0 else b""
        chunk += b"x" * (size - len(chunk))
        self.sent += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": self.sent < self.total}


async def _call(app: Any, headers: list[tuple[bytes, bytes]], body: SlowBody) -> tuple[int, bytes]:
    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/documents",
        "raw_path": b"/api/v1/documents",
        "query_string": b"",
        "headers": [(b"host", b"test"), *headers],
        "client": ("127.0.0.1", 1234),
        "server": ("test", 80),
        "app": app,
    }
    await app(scope, body.receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return start["status"], payload


MULTIPART = (b"content-type", b"multipart/form-data; boundary=xyz")


async def test_declared_length_over_limit_is_rejected_without_reading(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    settings = make_settings(max_request_mb=1, max_file_size_mb=1)
    app = create_app(settings, build_services(settings))
    body = SlowBody(5 * 1024 * 1024)
    async with app.router.lifespan_context(app):
        status, payload = await _call(
            app, [MULTIPART, (b"content-length", str(body.total).encode())], body
        )
    assert status == 413
    assert json.loads(payload)["code"] == "request_too_large"
    assert body.pulls == 0


async def test_streamed_body_is_cut_off_at_the_limit(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    settings = make_settings(max_request_mb=1, max_file_size_mb=1)
    app = create_app(settings, build_services(settings))
    body = SlowBody(8 * 1024 * 1024)  # chunked: no content-length header
    async with app.router.lifespan_context(app):
        status, payload = await _call(app, [MULTIPART], body)
    assert status == 413
    assert json.loads(payload)["code"] == "request_too_large"
    # Stopped right after crossing 1 MiB, not after reading 8 MiB.
    assert body.sent <= 1024 * 1024 + CHUNK


async def test_unauthenticated_upload_is_rejected_before_reading(
    redis_client: Redis,
    make_settings: Callable[..., Settings],
    api_keys: dict[str, str],
) -> None:
    settings = make_settings(auth_disabled=False)
    app = create_app(settings, build_services(settings))
    body = SlowBody(2 * 1024 * 1024)
    async with app.router.lifespan_context(app):
        status, payload = await _call(
            app, [MULTIPART, (b"content-length", str(body.total).encode())], body
        )
    assert status == 401
    assert json.loads(payload)["code"] == "unauthenticated"
    assert body.pulls == 0
