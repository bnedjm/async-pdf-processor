"""API-key authentication (ADR-0009).

Keys look like ``app_<base62>`` and are never stored: the key file holds
``{id, sha256, scopes}`` records. The file is re-read when its mtime changes (checked
at most every ``api_keys_reload_seconds``); a broken file keeps the previous keys.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import secrets
import string
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.domain.models import Principal, Scope
from app.observability.metrics import AUTH_FAILURES

logger = logging.getLogger(__name__)

KEY_PREFIX = "app_"
_ALPHABET = string.ascii_letters + string.digits
_KEY_RE = re.compile(r"^app_[A-Za-z0-9]{40,64}$")


class ApiKeyRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    scopes: frozenset[Scope] = frozenset({Scope.USER})
    created_at: datetime | None = None


_RECORDS = TypeAdapter(list[ApiKeyRecord])


class ApiKeyFileError(Exception):
    pass


def generate_api_key() -> str:
    """32+ bytes of entropy encoded as 43 base62 characters with a scannable prefix."""
    return KEY_PREFIX + "".join(secrets.choice(_ALPHABET) for _ in range(43))


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def new_record(key_id: str, key: str, scopes: set[Scope]) -> ApiKeyRecord:
    return ApiKeyRecord(
        id=key_id,
        sha256=hash_api_key(key),
        scopes=frozenset(scopes),
        created_at=datetime.now(UTC),
    )


def load_records(path: Path) -> list[ApiKeyRecord]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        records = _RECORDS.validate_python(raw)
    except FileNotFoundError as exc:
        raise ApiKeyFileError(f"API key file not found: {path}") from exc
    except (OSError, json.JSONDecodeError, ValidationError) as exc:
        raise ApiKeyFileError(f"API key file {path} is invalid: {exc}") from exc
    ids = [r.id for r in records]
    if len(ids) != len(set(ids)):
        raise ApiKeyFileError(f"API key file {path} has duplicate ids")
    return records


@dataclass
class _Snapshot:
    records: list[ApiKeyRecord]
    mtime_ns: int


class ApiKeyStore:
    def __init__(
        self,
        path: Path,
        *,
        reload_seconds: int = 30,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._path = path
        self._reload_seconds = reload_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._snapshot = _Snapshot(load_records(path), path.stat().st_mtime_ns)
        self._next_check = clock() + reload_seconds
        logger.info("api keys loaded", extra={"count": len(self._snapshot.records)})

    @property
    def count(self) -> int:
        return len(self._snapshot.records)

    def _maybe_reload(self) -> None:
        now = self._clock()
        if now < self._next_check:
            return
        with self._lock:
            if now < self._next_check:
                return
            self._next_check = now + self._reload_seconds
            try:
                mtime = self._path.stat().st_mtime_ns
                if mtime == self._snapshot.mtime_ns:
                    return
                self._snapshot = _Snapshot(load_records(self._path), mtime)
                logger.info("api keys reloaded", extra={"count": len(self._snapshot.records)})
            except (OSError, ApiKeyFileError):
                logger.exception("api key reload failed; keeping previous keys")

    def authenticate(self, token: str) -> Principal | None:
        self._maybe_reload()
        if not _KEY_RE.fullmatch(token):
            AUTH_FAILURES.labels(reason="malformed").inc()
            return None
        presented = hash_api_key(token)
        match: ApiKeyRecord | None = None
        # Compare against every record in constant time per comparison.
        for record in self._snapshot.records:
            if hmac.compare_digest(record.sha256, presented):
                match = record
        if match is None:
            AUTH_FAILURES.labels(reason="unknown_key").inc()
            return None
        return Principal(id=match.id, scopes=match.scopes)
