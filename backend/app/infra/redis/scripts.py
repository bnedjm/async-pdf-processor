"""Lua script registry (docs/04-data-model.md §6).

Scripts live as ``*.lua`` files next to this module. They are loaded with
``SCRIPT LOAD`` at startup (readiness waits for that) and invoked by SHA; redis-py's
``Script`` object transparently reloads on ``NOSCRIPT`` (e.g. after a Redis restart
or failover), so callers never see that error.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from redis.asyncio import Redis
from redis.commands.core import AsyncScript

LUA_DIR = Path(__file__).parent / "lua"


class ScriptRegistry:
    def __init__(self, redis: Redis, directory: Path = LUA_DIR) -> None:
        self._redis = redis
        self._scripts: dict[str, AsyncScript] = {}
        self._sources: dict[str, str] = {}
        for path in sorted(directory.glob("*.lua")):
            source = path.read_text(encoding="utf-8")
            self._sources[path.stem] = source
            self._scripts[path.stem] = redis.register_script(source)
        self.loaded = False

    @property
    def names(self) -> list[str]:
        return list(self._scripts)

    async def load_all(self) -> None:
        for source in self._sources.values():
            await self._redis.script_load(source)
        self.loaded = True

    async def call(self, name: str, keys: list[str], args: list[Any]) -> Any:
        try:
            script = self._scripts[name]
        except KeyError as exc:
            raise KeyError(f"unknown Lua script {name!r}") from exc
        return await script(keys=keys, args=args)
