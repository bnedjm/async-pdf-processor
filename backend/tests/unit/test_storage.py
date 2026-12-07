from __future__ import annotations

import hashlib
import io
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

from app.infra.storage.base import ObjectNotFoundError, Storage, StorageUnavailableError
from app.infra.storage.local import LocalStorage
from app.infra.storage.s3 import S3Storage

PAYLOAD = b"%PDF-1.7\n" + b"x" * (3 * 1024 * 1024 + 17)  # > 1 chunk, not chunk-aligned
KEY = "uploads/alice/2026/12/07/doc-1.pdf"


@pytest.fixture
def aws() -> Iterator[None]:
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="documents")
        yield


@pytest.fixture(params=["local", "s3"])
async def storage(
    request: pytest.FixtureRequest, tmp_path: Path, aws: None
) -> AsyncIterator[Storage]:
    backend: Storage
    if request.param == "local":
        backend = LocalStorage(tmp_path / "objects")
    else:
        backend = S3Storage(
            bucket="documents",
            endpoint_url=None,
            region="us-east-1",
            access_key="test",
            secret_key="test",
            threads=2,
        )
    yield backend
    await backend.close()


async def test_put_get_roundtrip_with_digest(storage: Storage) -> None:
    stored = await storage.put(KEY, io.BytesIO(PAYLOAD), content_type="application/pdf")
    assert stored.size_bytes == len(PAYLOAD)
    assert stored.sha256 == hashlib.sha256(PAYLOAD).hexdigest()
    assert await storage.get(KEY) == PAYLOAD


async def test_missing_object(storage: Storage) -> None:
    with pytest.raises(ObjectNotFoundError):
        await storage.get("uploads/none.pdf")


async def test_delete_is_idempotent(storage: Storage) -> None:
    await storage.put(KEY, io.BytesIO(b"%PDF-"), content_type="application/pdf")
    await storage.delete(KEY)
    await storage.delete(KEY)
    with pytest.raises(ObjectNotFoundError):
        await storage.get(KEY)
    assert set(await storage.delete_many([KEY, "uploads/other.pdf"])) == {
        KEY,
        "uploads/other.pdf",
    }


async def test_healthcheck_ok(storage: Storage) -> None:
    await storage.healthcheck()


@pytest.mark.parametrize("bad", ["", "/abs.pdf", "../escape.pdf", "a/../../b.pdf", "a\\b.pdf"])
async def test_rejects_unsafe_keys(storage: Storage, bad: str) -> None:
    with pytest.raises(ValueError, match="invalid object key"):
        await storage.put(bad, io.BytesIO(b"x"), content_type="application/pdf")


async def test_s3_sets_sha_metadata_and_sse(aws: None) -> None:
    storage = S3Storage(
        bucket="documents",
        endpoint_url=None,
        region="us-east-1",
        access_key="test",
        secret_key="test",
        sse="AES256",
    )
    await storage.put(KEY, io.BytesIO(PAYLOAD), content_type="application/pdf")
    head = boto3.client("s3", region_name="us-east-1").head_object(Bucket="documents", Key=KEY)
    assert head["Metadata"]["sha256"] == hashlib.sha256(PAYLOAD).hexdigest()
    assert head["ServerSideEncryption"] == "AES256"
    assert head["ContentType"] == "application/pdf"
    await storage.close()


async def test_s3_healthcheck_fails_for_missing_bucket(aws: None) -> None:
    storage = S3Storage(
        bucket="nope", endpoint_url=None, region="us-east-1", access_key="t", secret_key="t"
    )
    with pytest.raises(StorageUnavailableError):
        await storage.healthcheck()
    await storage.close()
