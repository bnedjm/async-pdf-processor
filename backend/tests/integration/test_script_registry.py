from __future__ import annotations

from pathlib import Path

import pytest
from redis.asyncio import Redis

from app.infra.redis.scripts import LUA_DIR, ScriptRegistry

pytestmark = pytest.mark.redis


async def test_load_call_and_noscript_recovery(redis_client: Redis, tmp_path: Path) -> None:
    (tmp_path / "echo_incr.lua").write_text(
        "local v = redis.call('INCRBY', KEYS[1], ARGV[1]); return v"
    )
    registry = ScriptRegistry(redis_client, tmp_path)
    assert registry.names == ["echo_incr"]
    await registry.load_all()
    assert registry.loaded

    key = "test:registry:counter"
    try:
        assert await registry.call("echo_incr", [key], [2]) == 2
        # Simulate a Redis restart/failover that lost the script cache.
        await redis_client.script_flush()
        assert await registry.call("echo_incr", [key], [3]) == 5
    finally:
        await redis_client.delete(key)

    with pytest.raises(KeyError, match="unknown Lua script"):
        await registry.call("missing", [], [])


def test_packaged_lua_dir_exists() -> None:
    assert LUA_DIR.is_dir()
