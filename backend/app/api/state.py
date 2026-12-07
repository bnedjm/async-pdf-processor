"""Process-wide services wired at startup (no globals, no service locator)."""

from __future__ import annotations

from dataclasses import dataclass

from redis.asyncio import Redis

from app.api.auth import ApiKeyStore
from app.config import Settings
from app.infra.redis.scripts import ScriptRegistry
from app.infra.storage.base import Storage


@dataclass
class Services:
    settings: Settings
    redis: Redis
    scripts: ScriptRegistry
    storage: Storage
    api_keys: ApiKeyStore | None  # None only when AUTH_DISABLED (development)

    async def aclose(self) -> None:
        await self.storage.close()
        await self.redis.aclose()
