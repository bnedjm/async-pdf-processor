"""Killable, resource-limited processes for untrusted PDF work (ADR-0007, docs/05 §5).

* Each task runs in a pebble process pool child; on timeout the child is KILLED
  (a thread could not be stopped).
* Children are started with ``spawn`` (no inherited event loop, threads or sockets) and
  get RLIMIT_AS / RLIMIT_CPU / RLIMIT_NOFILE before running anything.
* Children are recycled after ``max_tasks`` tasks.
* Functions must be top-level and pure: bytes in, plain data out.
"""

from __future__ import annotations

import asyncio
import logging
import multiprocessing
import resource
from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeoutError
from concurrent.futures.process import BrokenProcessPool
from enum import StrEnum
from typing import Any, TypeVar

from pebble import ProcessExpired, ProcessPool

from app.observability.metrics import SANDBOX_KILLS
from app.observability.tracing import span

logger = logging.getLogger(__name__)

T = TypeVar("T")


class SandboxReason(StrEnum):
    TIMEOUT = "timeout"
    MEMORY = "memory"
    CRASH = "crash"


class SandboxError(Exception):
    """The child was killed or died. Transient at first; escalated by the caller."""

    def __init__(self, reason: SandboxReason, detail: str = "") -> None:
        super().__init__(f"sandbox {reason}: {detail}".strip())
        self.reason = reason


def _limit_child(memory_bytes: int, cpu_seconds: int, max_files: int) -> None:
    """Pool initializer: runs in every child before any task."""
    resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 5))
    resource.setrlimit(resource.RLIMIT_NOFILE, (max_files, max_files))


class Sandbox:
    def __init__(
        self,
        *,
        workers: int,
        max_tasks: int,
        timeout_seconds: int,
        memory_mb: int,
        max_files: int = 64,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._options: dict[str, Any] = {
            "max_workers": workers,
            "max_tasks": max_tasks,
            "initializer": _limit_child,
            "initargs": (memory_mb * 1024 * 1024, timeout_seconds + 10, max_files),
            "context": multiprocessing.get_context("spawn"),
        }
        self._pool = ProcessPool(**self._options)

    def _rebuild(self) -> None:
        logger.warning("sandbox pool broken; rebuilding")
        try:
            self._pool.stop()  # type: ignore[no-untyped-call]
        except Exception:
            logger.debug("stopping broken pool failed", exc_info=True)
        self._pool = ProcessPool(**self._options)

    async def run(self, fn: Callable[..., T], *args: Any, limit_seconds: float | None = None) -> T:
        with span("sandbox", function=getattr(fn, "__name__", "?")):
            return await self._run(fn, *args, limit_seconds=limit_seconds)

    async def _run(self, fn: Callable[..., T], *args: Any, limit_seconds: float | None) -> T:
        try:
            future = self._pool.schedule(
                fn, args=args, timeout=limit_seconds or self.timeout_seconds
            )
        except (BrokenProcessPool, RuntimeError) as exc:
            self._rebuild()
            SANDBOX_KILLS.labels(reason=SandboxReason.CRASH.value).inc()
            raise SandboxError(SandboxReason.CRASH, f"pool unavailable: {exc}") from exc
        try:
            return await asyncio.wrap_future(future)
        except FutureTimeoutError as exc:
            SANDBOX_KILLS.labels(reason=SandboxReason.TIMEOUT.value).inc()
            raise SandboxError(SandboxReason.TIMEOUT, f"exceeded {self.timeout_seconds}s") from exc
        except MemoryError as exc:
            SANDBOX_KILLS.labels(reason=SandboxReason.MEMORY.value).inc()
            raise SandboxError(SandboxReason.MEMORY, "memory limit reached") from exc
        except BrokenProcessPool as exc:
            self._rebuild()
            SANDBOX_KILLS.labels(reason=SandboxReason.CRASH.value).inc()
            raise SandboxError(SandboxReason.CRASH, "worker pool broke") from exc
        except ProcessExpired as exc:
            # Killed by a signal (e.g. SIGXCPU, SIGKILL from the OOM killer) or crashed.
            reason = SandboxReason.CRASH
            SANDBOX_KILLS.labels(reason=reason.value).inc()
            raise SandboxError(reason, f"exit code {exc.exitcode}") from exc
        except asyncio.CancelledError:
            future.cancel()  # type: ignore[no-untyped-call] # pebble terminates the child running a cancelled task
            raise

    def close(self) -> None:
        self._pool.stop()  # type: ignore[no-untyped-call]
        self._pool.join(timeout=5)
