"""Worker process entrypoint.

M1 provides the process skeleton: settings, logging, Redis connectivity, liveness
heartbeat, metrics endpoint and graceful shutdown. Lane runners arrive in M3
(docs/05-processing-pipeline.md §1).
"""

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
from app.infra.redis.client import create_redis, key
from app.observability.logging import configure_logging
from app.observability.metrics import WORKER_UP
from app.worker import liveness
from app.worker.liveness import LIVENESS_TTL_SECONDS

logger = logging.getLogger(__name__)


def consumer_name() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(2)}"


class Worker:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.consumer = consumer_name()
        self.redis = create_redis(settings, name=f"worker:{self.consumer}")
        self._stop = asyncio.Event()

    def request_stop(self) -> None:
        if not self._stop.is_set():
            logger.info("shutdown requested")
            self._stop.set()

    async def heartbeat_once(self) -> None:
        await self.redis.set(
            key(self.settings, "worker", self.consumer, "alive"),
            __version__,
            ex=LIVENESS_TTL_SECONDS,
        )
        await asyncio.to_thread(liveness.HEARTBEAT_FILE.touch)

    async def run(self) -> None:
        WORKER_UP.set(1)
        logger.info(
            "worker started",
            extra={
                "consumer": self.consumer,
                "lanes": [lane.value for lane in self.settings.worker_lanes],
                "version": __version__,
            },
        )
        try:
            while not self._stop.is_set():
                try:
                    await self.heartbeat_once()
                except Exception:
                    logger.exception("heartbeat failed")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=self.settings.heartbeat_interval_seconds
                    )
        finally:
            WORKER_UP.set(0)
            with contextlib.suppress(Exception):
                await self.redis.delete(key(self.settings, "worker", self.consumer, "alive"))
            await self.redis.aclose()
            logger.info("worker stopped", extra={"consumer": self.consumer})


async def _main() -> None:
    settings = get_settings()
    configure_logging(
        level=settings.log_level,
        fmt=settings.log_format,
        service=f"{settings.service_name}-worker",
        env=settings.app_env.value,
    )
    start_http_server(settings.metrics_port)
    worker = Worker(settings)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.request_stop)
    await worker.run()


def run() -> None:
    asyncio.run(_main())
