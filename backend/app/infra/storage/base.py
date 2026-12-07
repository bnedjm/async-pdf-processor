"""Object storage abstraction (ADR-0001, docs/04-data-model.md §4)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import BinaryIO, Protocol

_CHUNK = 1024 * 1024


@dataclass(frozen=True, slots=True)
class StoredObject:
    key: str
    size_bytes: int
    sha256: str


class ObjectNotFoundError(Exception):
    """The requested object key does not exist."""


class StorageUnavailableError(Exception):
    """The storage backend could not be reached or rejected the request."""


class Storage(Protocol):
    async def put(
        self,
        key: str,
        data: BinaryIO,
        *,
        content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> StoredObject:
        """Store a seekable binary stream; returns its size and SHA-256 (hex)."""
        ...

    async def get(self, key: str) -> bytes: ...

    async def delete(self, key: str) -> None:
        """Idempotent: deleting a missing key is not an error."""
        ...

    async def delete_many(self, keys: list[str]) -> list[str]:
        """Delete keys; returns the keys that were deleted (or already absent)."""
        ...

    async def healthcheck(self) -> None:
        """Raise StorageUnavailableError if the backend is not usable."""
        ...

    async def close(self) -> None: ...


def digest_stream(data: BinaryIO) -> tuple[int, str]:
    """Return (size, sha256 hex) of a seekable stream and rewind it."""
    data.seek(0)
    hasher = hashlib.sha256()
    size = 0
    while chunk := data.read(_CHUNK):
        hasher.update(chunk)
        size += len(chunk)
    data.seek(0)
    return size, hasher.hexdigest()


def validate_key(key: str) -> None:
    """Object keys are server-generated; reject anything that could escape a prefix."""
    if not key or key.startswith("/") or "\\" in key or ".." in key.split("/"):
        raise ValueError(f"invalid object key: {key!r}")
