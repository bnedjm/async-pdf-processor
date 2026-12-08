"""Audit records for uploads and deletions (docs/08 §2, Repudiation).

One JSON line per action on the ``app.audit`` logger, with ``"audit": true``: who
(``principal``, from the request's log context), what (``action`` and ids, with the
SHA-256 of each uploaded file), from where (``client_ip``) and which request
(``request_id``). Never document content or filenames.

The client IP is held in its own context variable, set by the request middleware, so it
appears in audit records (and the access log) but not on every other log line.
"""

from __future__ import annotations

import logging
from contextvars import ContextVar, Token
from typing import Any

audit_logger = logging.getLogger("app.audit")

_client_ip: ContextVar[str | None] = ContextVar("audit_client_ip", default=None)


def set_client_ip(ip: str | None) -> Token[str | None]:
    return _client_ip.set(ip)


def reset_client_ip(token: Token[str | None]) -> None:
    _client_ip.reset(token)


def audit(action: str, **fields: Any) -> None:
    audit_logger.info(
        action, extra={"audit": True, "action": action, "client_ip": _client_ip.get(), **fields}
    )
