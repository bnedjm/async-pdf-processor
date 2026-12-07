from __future__ import annotations

from app.config import Settings, StorageBackend
from app.infra.storage.base import Storage
from app.infra.storage.local import LocalStorage
from app.infra.storage.s3 import S3Storage


def create_storage(settings: Settings) -> Storage:
    if settings.storage_backend is StorageBackend.LOCAL:
        return LocalStorage(settings.local_storage_dir)
    assert settings.s3_access_key is not None  # guaranteed by Settings validation
    assert settings.s3_secret_key is not None
    return S3Storage(
        bucket=settings.s3_bucket,
        endpoint_url=settings.s3_endpoint_url,
        region=settings.s3_region,
        access_key=settings.s3_access_key.get_secret_value(),
        secret_key=settings.s3_secret_key.get_secret_value(),
        sse=settings.s3_sse,
        threads=settings.storage_threadpool_size,
    )
