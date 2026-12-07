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
