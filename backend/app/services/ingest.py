"""Upload ingestion (docs/02-architecture.md §3, docs/03-api-spec.md POST /documents).

Order of operations:
  validate every file -> fingerprint -> idempotency -> admission (rate, backlog)
  -> store objects (claim check) -> ONE MULTI (records + jobs + events) -> respond.
Nothing is stored or queued unless every file is valid.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, BinaryIO

from app.config import Settings
from app.domain.clock import utcnow
from app.domain.enums import DocumentStatus, ParserType
from app.domain.errors import (
    AppError,
    EmptyFile,
    FileTooLarge,
    Overloaded,
    ParserUnavailable,
    RateLimited,
    ServiceUnavailable,
    TooManyFiles,
    UnsupportedMediaType,
    ValidationFailed,
)
from app.domain.ids import new_id
from app.domain.models import BatchRecord, DocumentRecord, UploadDocumentOut, UploadResponse
from app.infra.redis.streams import lane_backlog
from app.infra.storage.base import Storage, StorageUnavailableError, digest_stream
from app.observability.audit import audit
from app.observability.metrics import (
    IDEMPOTENT_REPLAYS,
    RATE_LIMITED,
    UPLOAD_BYTES,
    UPLOAD_FILES,
)
from app.observability.tracing import current_traceparent
from app.repository import Repository
from app.services.idempotency import IdempotencyStore
from app.services.ratelimit import RateDecision, UploadRateLimiter

logger = logging.getLogger(__name__)

PDF_MAGIC = b"%PDF-"
MAGIC_WINDOW = 1024
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


@dataclass
class IncomingFile:
    filename: str | None
    stream: BinaryIO
    size: int | None


@dataclass(frozen=True, slots=True)
class ValidatedFile:
    filename: str
    stream: BinaryIO
    size: int
    sha256: str


@dataclass(frozen=True, slots=True)
class IngestResult:
    response: UploadResponse
    rate: RateDecision | None
    replayed: bool


def sanitize_filename(raw: str | None) -> str:
    """Display-only name: no path, no control characters, NFC, at most 255 UTF-8 bytes."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = unicodedata.normalize("NFC", _CONTROL.sub("", name)).strip().strip(".")
    encoded = name.encode("utf-8")[:255]
    name = encoded.decode("utf-8", errors="ignore").strip()
    return name or "document.pdf"


def object_key(owner: str, created: datetime, doc_id: str) -> str:
    return f"uploads/{owner}/{created:%Y/%m/%d}/{doc_id}.pdf"


def fingerprint(parser: ParserType, files: list[ValidatedFile]) -> str:
    hasher = hashlib.sha256(parser.value.encode())
    for f in files:
        hasher.update(f"\0{f.filename}\0{f.size}\0{f.sha256}".encode())
    return hasher.hexdigest()


class IngestService:
    def __init__(
        self,
        settings: Settings,
        repo: Repository,
        storage: Storage,
        rate_limiter: UploadRateLimiter,
        idempotency: IdempotencyStore,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self.storage = storage
        self.rate_limiter = rate_limiter
        self.idempotency = idempotency

    # --- validation --------------------------------------------------------------------
    def check_parser(self, parser: ParserType) -> None:
        if parser is ParserType.GEMINI and not self.settings.gemini_parser_available:
            reason = (
                "the Gemini parse lane is disabled"
                if self.settings.llm_configured
                else "no LLM backend is configured"
            )
            raise ParserUnavailable(f"The Gemini parser is not available: {reason}.")

    async def validate(self, files: list[IncomingFile]) -> list[ValidatedFile]:
        if not files:
            raise ValidationFailed(
                "At least one file is required.",
                errors=[{"loc": ["body", "files"], "msg": "field required"}],
            )
        limit = self.settings.max_files_per_request
        if len(files) > limit:
            raise TooManyFiles(f"{len(files)} files sent; the limit is {limit} per request.")
        return [await self._validate_one(f) for f in files]

    async def _validate_one(self, incoming: IncomingFile) -> ValidatedFile:
        name = sanitize_filename(incoming.filename)
        size, sha256, head = await asyncio.to_thread(_inspect, incoming.stream)
        max_bytes = self.settings.max_file_size_bytes
        if size == 0:
            raise EmptyFile(f"{name} is empty.", errors=[{"file": name}])
        if size > max_bytes:
            raise FileTooLarge(
                f"{name} is {size / 1_048_576:.1f} MB; the per-file limit is "
                f"{self.settings.max_file_size_mb} MB.",
                errors=[{"file": name, "limit_mb": self.settings.max_file_size_mb}],
            )
        if PDF_MAGIC not in head:
            raise UnsupportedMediaType(
                f"{name} is not a PDF (no %PDF- header).", errors=[{"file": name}]
            )
        return ValidatedFile(filename=name, stream=incoming.stream, size=size, sha256=sha256)

    # --- admission ---------------------------------------------------------------------
    async def take_rate(self, principal: str) -> RateDecision:
        """Called BEFORE the body is read, so floods are rejected without spooling."""
        decision = await self.rate_limiter.take(principal)
        if not decision.allowed:
            RATE_LIMITED.labels(kind="principal").inc()
            error = RateLimited(
                decision.retry_after_seconds,
                f"Upload rate limit of {decision.limit}/min reached; retry later.",
            )
            error.headers.update(decision.headers())
            raise error
        return decision

    async def check_backlog(self, parser: ParserType) -> None:
        backlog = await lane_backlog(self.repo.redis, self.repo.keys, parser.lane)
        if backlog >= self.settings.max_lane_backlog:
            RATE_LIMITED.labels(kind="backlog").inc()
            logger.warning(
                "upload shed: lane backlog", extra={"lane": parser.lane.value, "backlog": backlog}
            )
            raise Overloaded(30, f"The {parser.value} queue is full; retry later.")

    # --- main flow ---------------------------------------------------------------------
    async def ingest(
        self,
        *,
        owner: str,
        parser: ParserType,
        files: list[IncomingFile],
        idempotency_key: str | None,
        rate: RateDecision | None = None,
    ) -> IngestResult:
        self.check_parser(parser)
        try:
            validated = await self.validate(files)
        except AppError:
            UPLOAD_FILES.labels(parser=parser.value, outcome="rejected").inc(len(files))
            raise
        fp = fingerprint(parser, validated)

        if idempotency_key:
            replay = await self.idempotency.begin(owner, idempotency_key, fp)
            if replay is not None:
                IDEMPOTENT_REPLAYS.inc()
                response = UploadResponse.model_validate(replay.response)
                return IngestResult(response=response, rate=rate, replayed=True)

        try:
            await self.check_backlog(parser)
            response = await self._store_and_enqueue(owner, parser, validated)
        except BaseException:
            if idempotency_key:
                await self.idempotency.abandon(owner, idempotency_key)
            raise

        UPLOAD_FILES.labels(parser=parser.value, outcome="accepted").inc(len(validated))
        UPLOAD_BYTES.inc(sum(f.size for f in validated))
        if idempotency_key:
            await self.idempotency.complete(
                owner, idempotency_key, fp, response.model_dump(mode="json")
            )
        return IngestResult(response=response, rate=rate, replayed=False)

    async def _store_and_enqueue(
        self, owner: str, parser: ParserType, files: list[ValidatedFile]
    ) -> UploadResponse:
        now = utcnow()
        expires = now + timedelta(seconds=self.settings.result_ttl_seconds)
        batch_id = new_id()
        trace_parent = current_traceparent()
        docs: list[DocumentRecord] = []
        for f in files:
            doc_id = new_id()
            docs.append(
                DocumentRecord(
                    id=doc_id,
                    batch_id=batch_id,
                    owner=owner,
                    filename=f.filename,
                    parser=parser,
                    status=DocumentStatus.QUEUED,
                    object_key=object_key(owner, now, doc_id),
                    size_bytes=f.size,
                    sha256=f.sha256,
                    content_format=parser.content_format,
                    created_at=now,
                    updated_at=now,
                    expires_at=expires,
                    trace_parent=trace_parent,
                )
            )

        # Claim check: objects first, then the records/jobs that point at them (ADR-0001).
        stored: list[str] = []

        async def put(doc: DocumentRecord, f: ValidatedFile) -> None:
            obj = await self.storage.put(
                doc.object_key,
                f.stream,
                content_type="application/pdf",
                metadata={"doc-id": doc.id, "batch-id": batch_id},
            )
            stored.append(doc.object_key)
            if obj.sha256 != f.sha256:  # the spooled file changed under us: refuse
                raise ServiceUnavailable("Upload integrity check failed; please retry.")

        try:
            await asyncio.gather(*(put(d, f) for d, f in zip(docs, files, strict=True)))
            batch = BatchRecord(
                batch_id=batch_id,
                owner=owner,
                parser=parser,
                created_at=now,
                document_count=len(docs),
                expires_at=expires,
            )
            await self.repo.create_batch(batch, docs)
        except StorageUnavailableError as exc:
            await self._cleanup(stored)
            raise ServiceUnavailable("Object storage is unavailable; please retry.") from exc
        except Exception:
            await self._cleanup(stored)
            raise

        audit(
            "upload",
            batch_id=batch_id,
            parser=parser.value,
            documents=[{"id": d.id, "sha256": d.sha256, "size_bytes": d.size_bytes} for d in docs],
        )
        return UploadResponse(
            batch_id=batch_id,
            parser=parser,
            created_at=now,
            documents=[
                UploadDocumentOut(
                    id=d.id,
                    filename=d.filename,
                    size_bytes=d.size_bytes,
                    sha256=d.sha256,
                    status=d.status,
                    links={"self": f"/api/v1/documents/{d.id}"},
                )
                for d in docs
            ],
            links={
                "self": f"/api/v1/batches/{batch_id}",
                "events": f"/api/v1/batches/{batch_id}/events",
            },
        )

    async def _cleanup(self, keys: list[str]) -> None:
        """Best effort: objects of a rejected upload are not indexed, so delete them now
        (the bucket TTL backstop removes anything this misses)."""
        if not keys:
            return
        try:
            await self.storage.delete_many(keys)
        except Exception:  # noqa: BLE001 - cleanup must not mask the original error
            logger.warning("orphan cleanup failed", extra={"objects": len(keys)})


def _inspect(stream: BinaryIO) -> tuple[int, str, bytes]:
    stream.seek(0)
    head = stream.read(MAGIC_WINDOW)
    size, sha256 = digest_stream(stream)
    return size, sha256, head


def response_headers(result: IngestResult) -> dict[str, Any]:
    headers: dict[str, Any] = {"Location": result.response.links["self"]}
    if result.rate is not None:
        headers.update(result.rate.headers())
    if result.replayed:
        headers["Idempotent-Replayed"] = "true"
    return headers
