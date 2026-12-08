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


# --- worker ---------------------------------------------------------------------------
LANE_JOBS = Counter("lane_jobs_total", "Lane jobs by outcome", ["lane", "outcome"])
LANE_JOB_DURATION = Histogram(
    "lane_job_duration_seconds",
    "Time from lease acquisition to commit/fail/release",
    ["lane"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 900),
)
LANE_QUEUE_WAIT = Histogram(
    "lane_queue_wait_seconds",
    "Time from enqueue to the start of processing",
    ["lane"],
    buckets=(0.01, 0.05, 0.1, 0.5, 1, 5, 10, 30, 60, 300, 900, 3600),
)
LANE_INFLIGHT = Gauge("lane_inflight", "Jobs in flight per lane", ["lane"])
LEASE_LOST = Counter("lease_lost_total", "Jobs abandoned because the lease was lost", ["lane"])
SANDBOX_KILLS = Counter("sandbox_kills_total", "Sandbox children killed or crashed", ["reason"])
RECLAIMED = Counter("reclaimed_total", "Jobs taken over from idle consumers", ["lane"])
DEAD_LETTERED = Counter("dead_letter_total", "Jobs dead-lettered", ["lane", "code"])
RECONCILED = Counter("reconciled_total", "Stuck documents re-driven by the reconciler", ["lane"])
OBJECTS_SWEPT = Counter("objects_swept_total", "Uploaded objects deleted by the retention sweeper")
RETENTION_OVERDUE = Gauge(
    "object_retention_overdue_seconds", "Age past retention of the oldest unswept object"
)
IS_LEADER = Gauge("maintenance_leader", "1 if this worker runs the maintenance jobs")
