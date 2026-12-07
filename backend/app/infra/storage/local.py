"""Filesystem storage for development and tests only (refused in production)."""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from typing import BinaryIO

from app.infra.storage.base import (
    ObjectNotFoundError,
    StorageUnavailableError,
    StoredObject,
    digest_stream,
    validate_key,
)

_CHUNK = 1024 * 1024


class LocalStorage:
    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    def _path(self, key: str) -> Path:
        validate_key(key)
        path = (self._root / key).resolve()
        if not path.is_relative_to(self._root):
            raise ValueError(f"invalid object key: {key!r}")
        return path

    async def put(
        self,
        key: str,
        data: BinaryIO,
        *,
        content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> StoredObject:
        path = self._path(key)

        def _put() -> StoredObject:
            size, sha256 = digest_stream(data)
            path.parent.mkdir(parents=True, exist_ok=True)
            # Write to a temp file in the same directory, then rename: readers never
            # observe a partially written object.
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".upload-")
            try:
                with os.fdopen(fd, "wb") as out:
                    while chunk := data.read(_CHUNK):
                        out.write(chunk)
                Path(tmp).replace(path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
            return StoredObject(key=key, size_bytes=size, sha256=sha256)

        return await asyncio.to_thread(_put)

    async def get(self, key: str) -> bytes:
        path = self._path(key)
        try:
            return await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError as exc:
            raise ObjectNotFoundError(key) from exc

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self._path(key).unlink, missing_ok=True)

    async def delete_many(self, keys: list[str]) -> list[str]:
        for k in keys:
            await self.delete(k)
        return list(keys)

    async def healthcheck(self) -> None:
        def _check() -> None:
            self._root.mkdir(parents=True, exist_ok=True)
            if not os.access(self._root, os.W_OK):
                raise StorageUnavailableError(f"{self._root} is not writable")

        await asyncio.to_thread(_check)

    async def close(self) -> None:
        return None
