"""Prometheus metrics (docs/09-operations.md §1).

The API runs several uvicorn worker processes, so when ``PROMETHEUS_MULTIPROC_DIR``
is set we aggregate across processes with ``MultiProcessCollector``. The worker is a
single process and uses the default registry.
"""

from __future__ import annotations

import os

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    multiprocess,
)

_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests handled", ["route", "method", "status"]
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency (server side)",
    ["route", "method"],
    buckets=_LATENCY_BUCKETS,
)
AUTH_FAILURES = Counter("auth_failures_total", "Rejected API authentications", ["reason"])
WORKER_UP = Gauge("worker_up", "1 while the worker process is running", multiprocess_mode="livesum")


def multiprocess_dir() -> str | None:
    return os.environ.get("PROMETHEUS_MULTIPROC_DIR") or None


def render_latest() -> tuple[bytes, str]:
    if multiprocess_dir():
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
        return generate_latest(registry), CONTENT_TYPE_LATEST
    return generate_latest(), CONTENT_TYPE_LATEST
