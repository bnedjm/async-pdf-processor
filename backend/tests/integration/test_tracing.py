"""One trace from the upload request to the worker's commit (docs/09 §1, M7)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from redis.asyncio import Redis

from app.config import Settings
from app.domain.enums import Lane
from app.infra.redis.scripts import ScriptRegistry
from app.infra.storage.local import LocalStorage
from app.observability.tracing import log_ids, span
from app.parsers.pypdf_parser import PyPdfParser
from app.parsers.sandbox import Sandbox
from app.pipeline.store import PipelineStore
from app.repository import Repository
from app.worker.handlers import ParseHandler
from app.worker.runner import LaneRunner
from tests.helpers import files_part, make_pdf, running_app

pytestmark = pytest.mark.redis

_EXPORTER = InMemorySpanExporter()


@pytest.fixture(scope="module", autouse=True)
def _provider() -> None:
    """A recording provider for this module (the global one can be set once per process;
    other tests don't care whether spans record)."""
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(_EXPORTER))
    trace.set_tracer_provider(provider)


@pytest.fixture(autouse=True)
def _clear() -> None:
    _EXPORTER.clear()


async def test_upload_and_worker_job_share_one_trace(
    redis_client: Redis,
    make_settings: Callable[..., Settings],
    key_prefix: str,
    tmp_path: Path,
) -> None:
    objects = tmp_path / "o"
    incoming = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    async with running_app(make_settings, local_storage_dir=objects) as (_app, client):
        resp = await client.post(
            "/api/v1/documents",
            data={"parser": "pypdf"},
            files=files_part(("a.pdf", make_pdf("hello"))),
            headers={"traceparent": incoming},
        )
        assert resp.status_code == 202
        doc_id = resp.json()["documents"][0]["id"]

    stored = await redis_client.hget(f"{key_prefix}doc:{doc_id}", "trace_parent")
    assert stored is not None
    assert stored.split("-")[1] == "4bf92f3577b34da6a3ce929d0e0e4736"  # the caller's trace

    settings = make_settings(local_storage_dir=objects)
    scripts = ScriptRegistry(redis_client)
    await scripts.load_all()
    store = PipelineStore(redis_client, scripts, settings)
    sandbox = Sandbox(workers=1, max_tasks=5, timeout_seconds=30, memory_mb=512)
    try:
        runner = LaneRunner(
            lane=Lane.PARSE_PYPDF,
            handler=ParseHandler(
                Lane.PARSE_PYPDF,
                PyPdfParser(sandbox, settings.max_pages),
                store,
                LocalStorage(objects),
                settings.max_result_bytes,
            ),
            store=store,
            repo=Repository(redis_client, scripts, settings),
            redis=redis_client,
            consumer="w1",
            concurrency=1,
            deadline_seconds=30,
            sandbox_kills_before_fail=2,
        )
        stream = store.keys.stream(Lane.PARSE_PYPDF)
        ((_s, messages),) = await redis_client.xreadgroup("workers", "w1", {stream: ">"}, count=1)
        runner._spawn(messages[0][0], messages[0][1])
        await runner.drain(30)
    finally:
        sandbox.close()

    spans = {s.name: s for s in _EXPORTER.get_finished_spans()}
    request = spans["POST /api/v1/documents"]  # FastAPI's native server span
    endpoint = spans["fastapi.endpoint"]
    job = spans["parse_pypdf job"]
    assert request.kind is SpanKind.SERVER
    assert job.kind is SpanKind.CONSUMER
    trace_id = request.context.trace_id
    assert f"{trace_id:032x}" == "4bf92f3577b34da6a3ce929d0e0e4736"  # continues the caller
    # The worker job hangs under the upload's endpoint span, in the same trace.
    assert endpoint.parent is not None
    assert endpoint.parent.span_id == request.context.span_id
    assert job.context.trace_id == trace_id
    assert job.parent is not None
    assert job.parent.span_id == endpoint.context.span_id
    for child in ("storage.get", "parse", "sandbox", "commit_parse"):
        assert spans[child].context.trace_id == trace_id, child
    assert spans["storage.get"].parent.span_id == job.context.span_id  # type: ignore[union-attr]
    assert spans["sandbox"].parent.span_id == spans["parse"].context.span_id  # type: ignore[union-attr]
    assert job.attributes is not None
    assert job.attributes["doc_id"] == doc_id


def test_log_lines_carry_trace_ids() -> None:
    assert log_ids() == {}
    with span("unit") as current:
        ids = log_ids()
    ctx = current.get_span_context()
    assert ids == {"trace_id": f"{ctx.trace_id:032x}", "span_id": f"{ctx.span_id:016x}"}


async def test_probes_are_not_traced(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with running_app(make_settings) as (_app, client):
        await client.get("/health/live")
        await client.get("/api/v1/parsers")
    finished = _EXPORTER.get_finished_spans()
    servers = [s.name for s in finished if s.kind is SpanKind.SERVER]
    assert servers == ["GET /api/v1/parsers"]
    assert all(
        (s.parent is None) == (s.kind is SpanKind.SERVER) for s in finished
    )  # no orphan spans from the excluded probe
