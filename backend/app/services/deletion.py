"""Erasure of documents and batches (docs/03 DELETE, docs/08 §4 Privacy).

Order: cancel (revokes the lease so a worker gives up) -> erase Redis data -> delete
the object. If storage is down the object stays in ``idx:objects`` and the sweeper
deletes it later; the API call still succeeds because the data is already gone.
"""

from __future__ import annotations

import logging

from app.domain.models import BatchRecord, DocumentRecord
from app.infra.storage.base import Storage
from app.observability.audit import audit
from app.repository import Repository

logger = logging.getLogger(__name__)


class DeletionService:
    def __init__(self, repo: Repository, storage: Storage) -> None:
        self.repo = repo
        self.storage = storage

    async def delete_document(self, doc: DocumentRecord) -> None:
        await self.repo.cancel_document(doc)
        await self.repo.erase_document(doc)
        await self._delete_object(doc.object_key)
        audit("delete", doc_id=doc.id, batch_id=doc.batch_id, sha256=doc.sha256)

    async def delete_batch(self, batch: BatchRecord, docs: list[DocumentRecord]) -> None:
        for doc in docs:
            await self.delete_document(doc)
        await self.repo.erase_batch_if_empty(batch)

    async def _delete_object(self, key: str) -> None:
        try:
            await self.storage.delete(key)
        except Exception:  # noqa: BLE001 - the sweeper retries via idx:objects
            logger.warning("object delete deferred to sweeper", extra={"object_key": key})
            return
        await self.repo.forget_object(key)
