"""Request/job-scoped logging context carried in contextvars."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_log_context: ContextVar[dict[str, Any] | None] = ContextVar("log_context", default=None)


def get_log_context() -> dict[str, Any]:
    return dict(_log_context.get() or {})


def bind(**fields: Any) -> None:
    """Add fields to the current context (e.g. request_id, doc_id)."""
    current = dict(_log_context.get() or {})
    current.update({k: v for k, v in fields.items() if v is not None})
    _log_context.set(current)


@contextmanager
def scoped(**fields: Any) -> Iterator[None]:
    """Bind fields for the duration of a block, restoring the previous context after."""
    current = dict(_log_context.get() or {})
    current.update({k: v for k, v in fields.items() if v is not None})
    token = _log_context.set(current)
    try:
        yield
    finally:
        _log_context.reset(token)


def request_id() -> str | None:
    value = (_log_context.get() or {}).get("request_id")
    return str(value) if value is not None else None
