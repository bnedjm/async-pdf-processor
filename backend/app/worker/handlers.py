"""Lane handlers: what each lane does once it holds the document lease (docs/05 §2)."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Protocol

from app.domain.enums import Lane
from app.domain.models import DocumentRecord
from app.infra.storage.base import ObjectNotFoundError, Storage, StorageUnavailableError
from app.observability.tracing import span
from app.parsers.base import ParseFailure, Parser
from app.pipeline.errors import LeaseLostError, PermanentError, TransientError
from app.pipeline.jobs import JobMessage
from app.pipeline.store import LeaseToken, PipelineStore


class LaneHandler(Protocol):
    lane: Lane

    async def handle(self, job: JobMessage, doc: DocumentRecord, token: LeaseToken) -> None:
        """Do the work and commit. Raise PermanentError / TransientError / LeaseLostError."""
        ...


class ParseHandler:
    def __init__(
        self,
        lane: Lane,
        parser: Parser,
        store: PipelineStore,
        storage: Storage,
        max_result_bytes: int,
    ) -> None:
        self.lane = lane
        self.parser = parser
        self.store = store
        self.storage = storage
        self.max_result_bytes = max_result_bytes

    async def handle(self, job: JobMessage, doc: DocumentRecord, token: LeaseToken) -> None:
        try:
            with span("storage.get", size_bytes=doc.size_bytes):
                pdf = await self.storage.get(doc.object_key)
        except ObjectNotFoundError as exc:
            raise PermanentError("object_not_found", "the uploaded PDF is gone") from exc
        except StorageUnavailableError as exc:
            raise TransientError(str(exc)) from exc

        digest = await asyncio.to_thread(lambda: hashlib.sha256(pdf).hexdigest())
        if digest != doc.sha256:
            raise PermanentError("checksum_mismatch", "stored object does not match the upload")

        try:
            with span("parse", parser=self.parser.version):
                result = await self.parser.parse(pdf)
        except ParseFailure as exc:
            raise PermanentError(exc.code, exc.message) from exc

        result_bytes = sum(len(page.encode("utf-8")) for page in result.pages)
        if result_bytes > self.max_result_bytes:
            raise PermanentError(
                "result_too_large",
                f"parsed content is {result_bytes} bytes; the limit is {self.max_result_bytes}",
            )

        with span("commit_parse", pages=len(result.pages), result_bytes=result_bytes):
            committed = await self.store.commit_parse(
                job,
                token,
                pages=result.pages,
                warnings=result.warnings,
                parser_version=self.parser.version,
                result_bytes=result_bytes,
            )
        if not committed:
            raise LeaseLostError(job.doc_id)


class UnavailableSummarizer:
    """M3 stand-in until the Gemini summarizer (M5): completes the document with its
    pages and ``summary_error=summarizer_unavailable``."""

    lane = Lane.SUMMARIZE

    def __init__(self, store: PipelineStore) -> None:
        self.store = store

    async def handle(self, job: JobMessage, doc: DocumentRecord, token: LeaseToken) -> None:
        committed = await self.store.commit_summary(
            job,
            token,
            summary=None,
            summary_error="no_extractable_text"
            if doc.page_count == 0
            else "summarizer_unavailable",
            model=None,
            prompt_version=None,
        )
        if not committed:
            raise LeaseLostError(job.doc_id)
