"""Test helpers: minimal valid PDFs and app/client construction."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI

from app.api.main import build_services, create_app
from app.config import Settings
from tests.pdf_factory import make_pdf

__all__ = ["files_part", "make_pdf", "running_app"]


def files_part(*items: tuple[str, bytes]) -> list[tuple[str, tuple[str, bytes, str]]]:
    return [("files", (name, data, "application/pdf")) for name, data in items]


@asynccontextmanager
async def running_app(
    make_settings: Callable[..., Settings], **overrides: Any
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    settings = make_settings(**overrides)
    app = create_app(settings, build_services(settings))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        yield app, client


@asynccontextmanager
async def live_server(
    make_settings: Callable[..., Settings], **overrides: Any
) -> AsyncIterator[tuple[FastAPI, str]]:
    """The app under a real uvicorn server on a free local port. Needed for streaming
    responses (SSE): httpx's ASGI transport buffers the whole body."""
    import asyncio

    import uvicorn

    settings = make_settings(**overrides)
    app = create_app(settings, build_services(settings))
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(200):
            if server.started:
                break
            await asyncio.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield app, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        server.force_exit = True  # don't wait for open SSE streams
        await asyncio.wait_for(task, timeout=10)
