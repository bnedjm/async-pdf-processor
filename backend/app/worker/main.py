"""Worker process (docs/05 §1): lane runners + heartbeat + graceful shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import signal
import socket

from prometheus_client import start_http_server

from app import __version__
from app.config import Settings, get_settings
from app.domain.enums import Lane
from app.infra.redis.client import create_redis, key
from app.infra.redis.scripts import ScriptRegistry
from app.infra.redis.streams import ensure_groups
from app.infra.storage.factory import create_storage
from app.llm.circuit import CircuitBreaker
from app.llm.client import GeminiClient, build_gemini_client
from app.llm.quota import LlmQuota
from app.observability.logging import configure_logging
from app.observability.metrics import WORKER_UP
from app.observability.tracing import configure_tracing, shutdown_tracing
from app.parsers.base import Parser
from app.parsers.gemini_parser import GeminiParser
from app.parsers.pypdf_parser import PyPdfParser
from app.parsers.sandbox import Sandbox
from app.pipeline.store import PipelineStore
from app.repository import Repository
from app.worker import liveness
from app.worker.handlers import LaneHandler, ParseHandler, UnavailableSummarizer
from app.worker.liveness import LIVENESS_TTL_SECONDS
from app.worker.maintenance import Maintenance
from app.worker.runner import LaneRunner
from app.worker.summarizer import GeminiSummarizer

logger = logging.getLogger(__name__)

STARTUP_RETRY_SECONDS = 2.0
LLM_LANES = frozenset({Lane.SUMMARIZE, Lane.PARSE_GEMINI})


def consumer_name() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(2)}"


class Worker:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.consumer = consumer_name()
        lanes = settings.worker_lanes
        concurrency = sum(self._concurrency(lane) for lane in lanes)
        # One blocking reader connection per lane + one per in-flight job + heartbeat.
        self.redis = create_redis(
            settings, name=f"worker:{self.consumer}", pool_size=len(lanes) + concurrency + 8
        )
        self.scripts = ScriptRegistry(self.redis)
        self.store = PipelineStore(self.redis, self.scripts, settings)
        self.repo = Repository(self.redis, self.scripts, settings)
        self.storage = create_storage(settings)
        self.sandbox: Sandbox | None = None
        self.runners: list[LaneRunner] = []
        self.maintenance = Maintenance(
            settings=settings, store=self.store, storage=self.storage, consumer=self.consumer
        )
        self._stop = asyncio.Event()
        self.ready = False
        self.circuit = CircuitBreaker(
            self.scripts,
            self.store.keys,
            failure_threshold=settings.cb_failure_threshold,
            open_seconds=settings.cb_open_seconds,
            probe_ttl_seconds=settings.gemini_timeout_seconds + 30,
            caller=self.consumer,
        )
        self.llm: GeminiClient | None = None
        if settings.llm_configured:
            quota = LlmQuota(
                self.scripts,
                self.store.keys,
                rpm=settings.gemini_rpm,
                tpm=settings.gemini_tpm,
                rpd=settings.gemini_rpd,
            )
            self.llm = build_gemini_client(settings, quota, self.circuit)
            if settings.llm_unpaid:
                logger.warning(
                    "Gemini unpaid tier: Google may use submitted content and human reviewers "
                    "may read it; process public, non-sensitive documents only (ADR-0010)"
                )

    def _concurrency(self, lane: Lane) -> int:
        return {
            Lane.PARSE_PYPDF: self.settings.lane_concurrency_parse_pypdf,
            Lane.PARSE_GEMINI: self.settings.lane_concurrency_parse_gemini,
            Lane.SUMMARIZE: self.settings.lane_concurrency_summarize,
        }[lane]

    def _deadline(self, lane: Lane) -> int:
        return {
            Lane.PARSE_PYPDF: self.settings.lane_deadline_parse_pypdf,
            Lane.PARSE_GEMINI: self.settings.lane_deadline_parse_gemini,
            Lane.SUMMARIZE: self.settings.lane_deadline_summarize,
        }[lane]

    def _sandbox(self) -> Sandbox:
        if self.sandbox is None:
            s = self.settings
            self.sandbox = Sandbox(
                workers=s.sandbox_workers,
                max_tasks=s.sandbox_max_tasks,
                timeout_seconds=s.sandbox_timeout_seconds,
                memory_mb=s.sandbox_memory_mb,
            )
        return self.sandbox

    def _handler(self, lane: Lane) -> LaneHandler | None:
        s = self.settings
        if lane is Lane.PARSE_PYPDF:
            parser: Parser = PyPdfParser(self._sandbox(), s.max_pages)
        elif lane is Lane.PARSE_GEMINI:
            if self.llm is None:
                return None  # no LLM: the API refuses parser=gemini, so nothing arrives
            parser = GeminiParser(self._sandbox(), self.llm, s)
        elif lane is Lane.SUMMARIZE:
            if self.llm is None:
                return UnavailableSummarizer(self.store)
            return GeminiSummarizer(self.store, self.repo, self.llm, s)
        else:  # pragma: no cover - exhaustive
            return None
        return ParseHandler(lane, parser, self.store, self.storage, s.max_result_bytes)

    def build_runners(self) -> None:
        for lane in self.settings.worker_lanes:
            handler = self._handler(lane)
            if handler is None:
                logger.warning("lane needs an LLM backend; not consuming", extra={"lane": lane})
                continue
            self.runners.append(
                LaneRunner(
                    lane=lane,
                    handler=handler,
                    store=self.store,
                    repo=self.repo,
                    redis=self.redis,
                    consumer=self.consumer,
                    concurrency=self._concurrency(lane),
                    deadline_seconds=self._deadline(lane),
                    sandbox_kills_before_fail=self.settings.sandbox_kills_before_fail,
                    max_deliveries=self.settings.max_deliveries,
                    claim_idle_ms=self.settings.claim_idle_ms,
                    pause=self._circuit_pause if lane in LLM_LANES and self.llm else None,
                )
            )

    async def _circuit_pause(self) -> float:
        """LLM lanes stop fetching while the circuit is open (docs/05 §8.3)."""
        check = await self.circuit.peek()
        return 0.0 if check.allowed else check.wait_seconds

    def request_stop(self) -> None:
        if not self._stop.is_set():
            logger.info("shutdown requested")
            self._stop.set()

    async def _prepare_redis(self) -> bool:
        """Retry until Redis is usable (or shutdown was requested)."""
        while not self._stop.is_set():
            try:
                await self.scripts.load_all()
                await ensure_groups(self.redis, self.store.keys)
            except Exception:
                logger.warning("redis not ready; retrying", exc_info=True)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), STARTUP_RETRY_SECONDS)
            else:
                return True
        return False

    async def heartbeat_once(self) -> None:
        await self.redis.set(
            key(self.settings, "worker", self.consumer, "alive"),
            __version__,
            ex=LIVENESS_TTL_SECONDS,
        )
        await asyncio.to_thread(liveness.HEARTBEAT_FILE.touch)

    async def _heartbeat_loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_reclaim = 0.0
        while not self._stop.is_set():
            try:
                await self.heartbeat_once()
                for runner in self.runners:
                    await runner.renew_all()
            except Exception:
                logger.exception("heartbeat failed")
            if self.ready:
                if loop.time() >= next_reclaim:
                    next_reclaim = loop.time() + self.settings.reclaim_interval_seconds
                    for runner in self.runners:
                        try:
                            await runner.reclaim_once()
                        except Exception:
                            logger.exception("reclaim failed", extra={"lane": runner.lane})
                try:
                    await self.maintenance.tick()
                except Exception:
                    logger.exception("maintenance failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self.settings.heartbeat_interval_seconds
                )

    async def run(self) -> None:
        WORKER_UP.set(1)
        self.build_runners()
        logger.info(
            "worker started",
            extra={
                "consumer": self.consumer,
                "lanes": [r.lane.value for r in self.runners],
                "version": __version__,
            },
        )
        heartbeat = asyncio.create_task(self._heartbeat_loop(), name="heartbeat")
        readers: list[asyncio.Task[None]] = []
        try:
            if await self._prepare_redis():
                self.ready = True
                readers = [
                    asyncio.create_task(r.run(self._stop), name=f"reader:{r.lane}")
                    for r in self.runners
                ]
            await self._stop.wait()
        finally:
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            grace = self.settings.shutdown_grace_seconds
            await asyncio.gather(*(r.drain(grace) for r in self.runners), return_exceptions=True)
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            await self._close()

    async def _close(self) -> None:
        WORKER_UP.set(0)
        with contextlib.suppress(Exception):
            await self.redis.delete(key(self.settings, "worker", self.consumer, "alive"))
        if self.sandbox is not None:
            await asyncio.to_thread(self.sandbox.close)
        await self.storage.close()
        if self.llm is not None:
            with contextlib.suppress(Exception):
                await self.llm.aclose()
        await self.redis.aclose()
        shutdown_tracing()
        logger.info("worker stopped", extra={"consumer": self.consumer})


async def _main() -> None:
    settings = get_settings()
    configure_logging(
        level=settings.log_level,
        fmt=settings.log_format,
        service=f"{settings.service_name}-worker",
        env=settings.app_env.value,
    )
    configure_tracing(settings, f"{settings.service_name}-worker")
    start_http_server(settings.metrics_port)
    worker = Worker(settings)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.request_stop)
    await worker.run()


def run() -> None:
    asyncio.run(_main())
