from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from redis.asyncio import Redis

from app.api.auth import generate_api_key, new_record
from app.config import Settings
from app.domain.models import Scope

REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/15")


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Tests never pick up the developer's real environment."""
    for name in list(os.environ):
        if name.endswith("_FILE") or name.startswith(("S3_", "GEMINI_", "REDIS_", "APP_")):
            monkeypatch.delenv(name, raising=False)
    return


@pytest.fixture
def key_prefix() -> str:
    return f"test:{uuid.uuid4().hex[:8]}:"


@pytest.fixture
def make_settings(tmp_path: Path, key_prefix: str) -> Callable[..., Settings]:
    def _make(**overrides: Any) -> Settings:
        base: dict[str, Any] = {
            "app_env": "test",
            "log_format": "console",
            "redis_url": REDIS_URL,
            "key_prefix": key_prefix,
            "storage_backend": "local",
            "local_storage_dir": tmp_path / "objects",
            "api_keys_file": tmp_path / "api_keys.json",
            "auth_disabled": True,
        }
        base.update(overrides)
        return Settings(**base)

    return _make


@pytest.fixture
def api_keys(tmp_path: Path) -> dict[str, str]:
    """Write a key file with a user and an admin key; returns {'user': key, 'admin': key}."""
    user, admin = generate_api_key(), generate_api_key()
    records = [
        new_record("alice", user, {Scope.USER}).model_dump(mode="json"),
        new_record("ops", admin, {Scope.USER, Scope.ADMIN}).model_dump(mode="json"),
    ]
    (tmp_path / "api_keys.json").write_text(json.dumps(records))
    return {"user": user, "admin": admin}


async def _redis_available() -> bool:
    client = Redis.from_url(REDIS_URL)
    try:
        return bool(await client.ping())
    except Exception:
        return False
    finally:
        await client.aclose()


@pytest.fixture
async def redis_client(key_prefix: str) -> AsyncIterator[Redis]:
    if not await _redis_available():
        pytest.skip(f"Redis not reachable at {REDIS_URL}")
    client = Redis.from_url(REDIS_URL, decode_responses=True)
    try:
        yield client
    finally:
        async for name in client.scan_iter(match=f"{key_prefix}*"):
            await client.delete(name)
        await client.aclose()
