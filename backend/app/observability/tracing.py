"""Tracing with OpenTelemetry (docs/09 §1, "Traces").

* Exporting is optional: with ``OTEL_EXPORTER_OTLP_ENDPOINT`` set, spans go to that OTLP
  (HTTP) endpoint; without it the global provider stays the API's no-op one and every
  call below costs next to nothing.
* One trace per document: the upload request's span context is stored on the document
  (``trace_parent``, W3C ``traceparent`` format), so every lane job, including reclaims,
  reconciler re-drives and dead-letter replays, continues the same trace without
  carrying it through every message and Lua script.
* Log lines inside a span carry ``trace_id`` and ``span_id``.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, SpanKind

from app import __version__
from app.config import Settings

logger = logging.getLogger(__name__)

TRACER_NAME = "async-pdf-processor"
_provider: Any = None


def configure_tracing(settings: Settings, service: str) -> None:
    """Install an exporting provider once per process, if an endpoint is configured."""
    global _provider
    endpoint = settings.otel_exporter_otlp_endpoint
    if not endpoint or _provider is not None:
        return
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create(
        {
            "service.name": service,
            "service.version": __version__,
            "deployment.environment": settings.app_env.value,
        }
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces"))
    )
    trace.set_tracer_provider(provider)
    _provider = provider
    logger.info("tracing enabled", extra={"otlp_endpoint": endpoint})


def shutdown_tracing() -> None:
    if _provider is not None:
        _provider.shutdown()


def tracer() -> trace.Tracer:
    return trace.get_tracer(TRACER_NAME, __version__)


def current_traceparent() -> str | None:
    """The current span as a W3C ``traceparent`` (None when not recording)."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier.get("traceparent")


def context_from(traceparent: str | None) -> Context | None:
    return propagate.extract({"traceparent": traceparent}) if traceparent else None


def context_from_headers(headers: dict[str, str]) -> Context:
    return propagate.extract(headers)


@contextmanager
def span(
    name: str,
    *,
    kind: SpanKind = SpanKind.INTERNAL,
    context: Context | None = None,
    attributes: Mapping[str, Any] | None = None,
    **extra: Any,
) -> Iterator[Span]:
    """A span; ``attributes`` for names that aren't identifiers (``http.route``)."""
    attrs = {k: v for k, v in {**(attributes or {}), **extra}.items() if v is not None}
    with tracer().start_as_current_span(name, context=context, kind=kind, attributes=attrs) as s:
        yield s


def log_ids() -> dict[str, str]:
    """``trace_id`` / ``span_id`` of the current span, for log lines."""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return {}
    return {"trace_id": f"{ctx.trace_id:032x}", "span_id": f"{ctx.span_id:016x}"}
