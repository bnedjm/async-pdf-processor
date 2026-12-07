"""Redis connection factory (docs/06-configuration.md, docs/08 Redis ACLs)."""

from __future__ import annotations

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialWithJitterBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.config import Settings


def create_redis(settings: Settings, *, pool_size: int | None = None, name: str) -> Redis:
    """Create a client with bounded pool, retries on transient network errors and TLS
    support (``rediss://``). ``name`` is sent via CLIENT SETNAME for observability."""
    password = settings.redis_password.get_secret_value() if settings.redis_password else None
    return Redis.from_url(
        settings.redis_url,
        username=settings.redis_username,
        password=password,
        max_connections=pool_size or settings.redis_pool_size,
        decode_responses=True,
        socket_connect_timeout=5,
        # No socket_timeout: blocking reads (XREADGROUP/XREAD BLOCK) manage their own waits.
        health_check_interval=30,
        retry=Retry(ExponentialWithJitterBackoff(base=0.05, cap=1.0), retries=3),
        retry_on_error=[RedisConnectionError, RedisTimeoutError],
        client_name=name,
    )


def key(settings: Settings, *parts: str) -> str:
    """Build a namespaced key: ``key(settings, "doc", doc_id)`` -> ``<prefix>doc:<id>``."""
    return settings.key_prefix + ":".join(parts)
