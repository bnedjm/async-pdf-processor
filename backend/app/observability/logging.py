"""Structured logging with redaction (docs/09-operations.md §1, docs/08 §3)."""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

from app import __version__
from app.observability.context import get_log_context

_SENSITIVE_KEY = re.compile(
    r"(authorization|api[_-]?key|secret|password|token|cookie|credential)", re.IGNORECASE
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_APP_KEY = re.compile(r"\bapp_[A-Za-z0-9]{20,}\b")
# Fields that may carry document content; never logged even if passed as extras.
_CONTENT_KEYS = frozenset({"content", "pages", "summary", "markdown", "text", "pdf", "body"})
REDACTED = "[REDACTED]"

# Attributes present on every LogRecord; anything else passed via `extra=` is a field.
_RESERVED = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {
    "message",
    "asctime",
    "taskName",
    "color_message",  # uvicorn duplicate of msg with ANSI escapes
}


def redact_text(text: str) -> str:
    return _APP_KEY.sub(REDACTED, _BEARER.sub(f"Bearer {REDACTED}", text))


def redact_value(key: str, value: Any) -> Any:
    if key.lower() in _CONTENT_KEYS:
        return "[OMITTED]"
    if _SENSITIVE_KEY.search(key):
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): redact_value(str(k), v) for k, v in value.items()}
    return value


def _record_fields(record: logging.LogRecord) -> dict[str, Any]:
    from app.observability.tracing import log_ids  # late: tracing imports config

    fields: dict[str, Any] = dict(log_ids())
    for key, value in get_log_context().items():
        fields[key] = redact_value(key, value)
    for key, value in record.__dict__.items():
        if key not in _RESERVED and not key.startswith("_"):
            fields[key] = redact_value(key, value)
    return fields


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, env: str) -> None:
        super().__init__()
        self._static = {"service": service, "env": env, "version": __version__}

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": redact_text(record.getMessage()),
            **self._static,
            **_record_fields(record),
        }
        if record.exc_info:
            payload["exc"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, default=str, ensure_ascii=False)


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, UTC).strftime("%H:%M:%S.%f")[:-3]
        fields = " ".join(f"{k}={v}" for k, v in _record_fields(record).items())
        line = f"{ts} {record.levelname:<7} {record.name}: {redact_text(record.getMessage())}"
        if fields:
            line = f"{line}  {fields}"
        if record.exc_info:
            line = f"{line}\n{redact_text(self.formatException(record.exc_info))}"
        return line


def configure_logging(*, level: str, fmt: str, service: str, env: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        JsonFormatter(service=service, env=env) if fmt == "json" else ConsoleFormatter()
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # Uvicorn installs its own handlers; route everything through ours instead.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers[:] = []
        lg.propagate = True
    # Access logging is done by our middleware with request ids and route templates.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    for noisy in ("botocore", "boto3", "urllib3", "s3transfer"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
