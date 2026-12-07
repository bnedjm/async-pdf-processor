from __future__ import annotations

import json
import logging

from app.observability.context import scoped
from app.observability.logging import REDACTED, JsonFormatter, redact_text, redact_value


def _record(msg: str, **extra: object) -> logging.LogRecord:
    record = logging.LogRecord("t", logging.INFO, __file__, 1, msg, None, None)
    for k, v in extra.items():
        setattr(record, k, v)
    return record


def test_redacts_bearer_tokens_and_keys_in_text() -> None:
    key = "app_" + "A" * 43
    text = f"auth Bearer abc.def-123 and key {key}"
    out = redact_text(text)
    assert "abc.def-123" not in out
    assert key not in out
    assert out.count(REDACTED) == 2


def test_redacts_sensitive_and_content_fields() -> None:
    assert redact_value("Authorization", "Bearer x") == REDACTED
    assert redact_value("gemini_api_key", "x") == REDACTED
    assert redact_value("content", "secret document text") == "[OMITTED]"
    assert redact_value("headers", {"cookie": "a", "accept": "b"}) == {
        "cookie": REDACTED,
        "accept": "b",
    }


def test_json_formatter_includes_context_and_extras() -> None:
    formatter = JsonFormatter(service="svc", env="test")
    with scoped(request_id="rid-1", doc_id="d1"):
        line = formatter.format(_record("hello", status=200, password="p"))
    payload = json.loads(line)
    assert payload["msg"] == "hello"
    assert payload["request_id"] == "rid-1"
    assert payload["doc_id"] == "d1"
    assert payload["status"] == 200
    assert payload["password"] == REDACTED
    assert payload["service"] == "svc"
    assert payload["level"] == "info"
