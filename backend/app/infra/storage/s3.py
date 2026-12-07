"""S3-compatible storage (SeaweedFS locally, managed S3/R2/GCS in production).

boto3 is synchronous, so every call runs on a bounded, dedicated thread pool to keep
the event loop free (docs/02-architecture.md §4).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, BinaryIO, TypeVar

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.infra.storage.base import (
    ObjectNotFoundError,
    StorageUnavailableError,
    StoredObject,
    digest_stream,
    validate_key,
)

if TYPE_CHECKING:
    from mypy_boto3_s3.client import S3Client

T = TypeVar("T")

_NOT_FOUND_CODES = frozenset({"NoSuchKey", "404", "NotFound"})


class S3Storage:
    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str | None,
        region: str,
        access_key: str,
        secret_key: str,
        sse: str | None = None,
        threads: int = 16,
        client: S3Client | None = None,
    ) -> None:
        self._bucket = bucket
        self._sse = sse or None
        self._executor = ThreadPoolExecutor(max_workers=threads, thread_name_prefix="s3")
        self._client: S3Client = client or boto3.client(
            "s3",
            endpoint_url=endpoint_url or None,
            region_name=region,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=5,
                read_timeout=30,
                max_pool_connections=threads,
            ),
        )

    async def _run(self, fn: Callable[[], T]) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn)

    async def put(
        self,
        key: str,
        data: BinaryIO,
        *,
        content_type: str,
        metadata: dict[str, str] | None = None,
    ) -> StoredObject:
        validate_key(key)

        def _put() -> StoredObject:
            size, sha256 = digest_stream(data)
            extra: dict[str, Any] = {
                "ContentType": content_type,
                "Metadata": {**(metadata or {}), "sha256": sha256},
            }
            if self._sse:
                extra["ServerSideEncryption"] = self._sse
            try:
                self._client.upload_fileobj(data, self._bucket, key, ExtraArgs=extra)
            except (BotoCoreError, ClientError) as exc:
                raise StorageUnavailableError(f"put {key}: {exc}") from exc
            return StoredObject(key=key, size_bytes=size, sha256=sha256)

        return await self._run(_put)

    async def get(self, key: str) -> bytes:
        validate_key(key)

        def _get() -> bytes:
            try:
                response = self._client.get_object(Bucket=self._bucket, Key=key)
                return response["Body"].read()
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in _NOT_FOUND_CODES:
                    raise ObjectNotFoundError(key) from exc
                raise StorageUnavailableError(f"get {key}: {exc}") from exc
            except BotoCoreError as exc:
                raise StorageUnavailableError(f"get {key}: {exc}") from exc

        return await self._run(_get)

    async def delete(self, key: str) -> None:
        await self.delete_many([key])

    async def delete_many(self, keys: list[str]) -> list[str]:
        for k in keys:
            validate_key(k)
        if not keys:
            return []

        def _delete() -> list[str]:
            done: list[str] = []
            # S3 DeleteObjects accepts at most 1000 keys per call.
            for start in range(0, len(keys), 1000):
                batch = keys[start : start + 1000]
                try:
                    response = self._client.delete_objects(
                        Bucket=self._bucket,
                        Delete={"Objects": [{"Key": k} for k in batch], "Quiet": False},
                    )
                except (BotoCoreError, ClientError) as exc:
                    raise StorageUnavailableError(f"delete: {exc}") from exc
                done.extend(item["Key"] for item in response.get("Deleted", []) if "Key" in item)
                for err in response.get("Errors", []):
                    if err.get("Code") in _NOT_FOUND_CODES and "Key" in err:
                        done.append(err["Key"])
            return done

        return await self._run(_delete)

    async def healthcheck(self) -> None:
        # ListObjectsV2 (1 key) rather than HeadBucket: least-privilege identities may have
        # List but not Read (SeaweedFS authorises HeadBucket as Read).
        def _probe() -> None:
            try:
                self._client.list_objects_v2(Bucket=self._bucket, MaxKeys=1)
            except (BotoCoreError, ClientError) as exc:
                raise StorageUnavailableError(f"list_objects {self._bucket}: {exc}") from exc

        await self._run(_probe)

    async def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
