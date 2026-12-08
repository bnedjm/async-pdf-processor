"""Process-wide services wired at startup (no globals, no service locator)."""

from __future__ import annotations

from dataclasses import dataclass, field

from redis.asyncio import Redis

from app.api.auth import ApiKeyStore
from app.config import Settings
from app.infra.redis.client import create_redis
from app.infra.redis.scripts import ScriptRegistry
from app.infra.storage.base import Storage
from app.llm.circuit import CircuitBreaker
from app.repository import Repository
from app.services.deletion import DeletionService
from app.services.idempotency import IdempotencyStore
from app.services.ingest import IngestService
from app.services.ratelimit import UploadRateLimiter


@dataclass
class Services:
    settings: Settings
    redis: Redis
    scripts: ScriptRegistry
    storage: Storage
    api_keys: ApiKeyStore | None  # None only when AUTH_DISABLED (development)
    repo: Repository = field(init=False)
    ingest: IngestService = field(init=False)
    deletion: DeletionService = field(init=False)
    circuit: CircuitBreaker = field(init=False)
    sse_redis: Redis = field(init=False)
    sse_active: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        self.repo = Repository(self.redis, self.scripts, self.settings)
        self.ingest = IngestService(
            self.settings,
            self.repo,
            self.storage,
            UploadRateLimiter(self.scripts, self.repo.keys, self.settings.api_uploads_per_minute),
            IdempotencyStore(self.redis, self.repo.keys, self.settings.idempotency_ttl_seconds),
        )
        self.deletion = DeletionService(self.repo, self.storage)
        # SSE streams hold a connection while blocked in XREAD: a separate, bounded pool
        # keeps them from starving ordinary requests (ADR-0008).
        self.sse_redis = create_redis(
            self.settings, pool_size=self.settings.sse_max_connections + 4, name="api-sse"
        )
        self.circuit = CircuitBreaker(
            self.scripts,
            self.repo.keys,
            failure_threshold=self.settings.cb_failure_threshold,
            open_seconds=self.settings.cb_open_seconds,
            probe_ttl_seconds=self.settings.gemini_timeout_seconds + 30,
        )

    async def circuit_state(self) -> str:
        """For /parsers and /admin/queues: never takes the half-open probe."""
        return (await self.circuit.peek()).state.value

    async def aclose(self) -> None:
        await self.storage.close()
        await self.sse_redis.aclose()
        await self.redis.aclose()
