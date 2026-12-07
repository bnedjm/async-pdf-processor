"""Command-line entrypoint: ``python -m app {api|worker|healthcheck <api|worker>}``.

Imports are deferred on purpose: prometheus_client decides between single- and
multi-process mode when it is first imported, so the environment must be prepared
before any ``app.observability.metrics`` import.
"""

from __future__ import annotations

import os
import shutil
import sys
import time
import urllib.request
from pathlib import Path

DEFAULT_MULTIPROC_DIR = "/tmp/prometheus"  # noqa: S108 - tmpfs in the container


def _prepare_api_metrics_dir() -> None:
    """The API runs several uvicorn processes: aggregate metrics via a shared dir,
    wiped on start so stale per-process files from a previous run are not counted."""
    path = Path(os.environ.setdefault("PROMETHEUS_MULTIPROC_DIR", DEFAULT_MULTIPROC_DIR))
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)


def _run_api() -> None:
    _prepare_api_metrics_dir()

    import uvicorn

    from app.config import get_settings
    from app.observability.logging import configure_logging

    settings = get_settings()  # validate config before forking workers
    configure_logging(
        level=settings.log_level,
        fmt=settings.log_format,
        service=f"{settings.service_name}-api",
        env=settings.app_env.value,
    )
    uvicorn.run(
        "app.api.main:create_app",
        factory=True,
        host="0.0.0.0",  # noqa: S104 - container port, reachable only via internal networks
        port=settings.api_port,
        workers=settings.api_workers,
        proxy_headers=True,  # trusted proxies come from FORWARDED_ALLOW_IPS
        server_header=False,
        timeout_graceful_shutdown=settings.shutdown_grace_seconds,
        timeout_keep_alive=5,
        log_config=None,
        access_log=False,
    )


def _healthcheck(target: str) -> int:
    if target == "api":
        from app.config import get_settings

        port = get_settings().api_port
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health/live", timeout=2) as resp:
                return 0 if resp.status == 200 else 1
        except OSError:
            return 1
    if target == "worker":
        from app.worker import liveness

        try:
            age = time.time() - liveness.HEARTBEAT_FILE.stat().st_mtime
        except OSError:
            return 1
        return 0 if age < liveness.LIVENESS_TTL_SECONDS else 1
    return 2


def main(argv: list[str]) -> int:
    match argv:
        case ["api"]:
            _run_api()
            return 0
        case ["worker"]:
            # Single process: never use multiprocess metrics, whatever the environment says.
            os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
            from app.worker.main import run

            run()
            return 0
        case ["healthcheck", target]:
            return _healthcheck(target)
        case _:
            print("usage: python -m app {api|worker|healthcheck <api|worker>}", file=sys.stderr)
            return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
