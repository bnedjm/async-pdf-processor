"""Fleet-wide circuit breaker (docs/05 §8.3), state in Redis (``circuit_breaker.lua``)."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Any

from app.infra.redis.keys import Keys
from app.infra.redis.scripts import ScriptRegistry
from app.observability.metrics import CIRCUIT_STATE


class CircuitState(enum.StrEnum):
    CLOSED = "closed"
    HALF_OPEN = "half_open"
    OPEN = "open"


_GAUGE = {CircuitState.CLOSED: 0, CircuitState.HALF_OPEN: 1, CircuitState.OPEN: 2}


@dataclass(frozen=True)
class CircuitCheck:
    allowed: bool
    wait_seconds: float
    state: CircuitState


class CircuitBreaker:
    def __init__(
        self,
        scripts: ScriptRegistry,
        keys: Keys,
        *,
        provider: str = "gemini",
        failure_threshold: int,
        open_seconds: float,
        probe_ttl_seconds: float,
        caller: str = "",
    ) -> None:
        self.scripts = scripts
        self.provider = provider
        self._keys = [keys.circuit(provider), keys.circuit_probe(provider)]
        self.failure_threshold = failure_threshold
        self.open_seconds = open_seconds
        self.probe_ttl_seconds = probe_ttl_seconds
        self.caller = caller

    async def _op(
        self, op: str, *, open_ms: float | None = None, reason: str = "", owner: str = ""
    ) -> Any:
        raw = await self.scripts.call(
            "circuit_breaker",
            self._keys,
            [
                op,
                self.failure_threshold,
                int(self.open_seconds * 1000 if open_ms is None else open_ms),
                int(self.probe_ttl_seconds * 1000),
                reason,
                owner or self.caller,
            ],
        )
        result = CircuitCheck(
            allowed=bool(int(raw[0])), wait_seconds=int(raw[1]) / 1000, state=CircuitState(raw[2])
        )
        CIRCUIT_STATE.labels(provider=self.provider).set(_GAUGE[result.state])
        return result

    async def check(self, request_id: str = "") -> CircuitCheck:
        """May this request be sent now? In half-open, takes the probe if it is free.

        The probe belongs to one *request* (``request_id``), not to a worker: several
        jobs in the same worker must not all count as the probe owner."""
        result: CircuitCheck = await self._op("check", owner=request_id)
        return result

    async def peek(self) -> CircuitCheck:
        """State only (for readers, /parsers, /admin): never takes the probe."""
        result: CircuitCheck = await self._op("peek")
        return result

    async def record_success(self) -> None:
        await self._op("success")

    async def record_failure(self, reason: str) -> CircuitCheck:
        result: CircuitCheck = await self._op("failure", reason=reason)
        return result

    async def open_for(self, seconds: float, reason: str) -> None:
        await self._op("open", open_ms=seconds * 1000, reason=reason)
