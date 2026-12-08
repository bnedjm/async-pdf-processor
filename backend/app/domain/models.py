"""Domain records (stored in Redis hashes) and API response schemas.

Only ``app.repository`` converts records to and from Redis hashes
(docs/04-data-model.md §2); everything else works with these models.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field

from app.domain.clock import iso, parse_iso
from app.domain.enums import (
    BatchStatus,
    ContentFormat,
    DocumentStatus,
    ParserType,
    Scope,
)

__all__ = [
    "BatchListOut",
    "BatchOut",
    "BatchRecord",
    "BatchSummaryOut",
    "DocumentOut",
    "DocumentRecord",
    "ErrorInfo",
    "PageOut",
    "PagesOut",
    "ParserInfo",
    "ParsersOut",
    "Principal",
    "Scope",
    "UploadDocumentOut",
    "UploadResponse",
]


class Principal(BaseModel):
    """An authenticated caller (ADR-0009). ``id`` owns batches and documents."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    scopes: frozenset[Scope] = frozenset({Scope.USER})

    def has(self, scope: Scope) -> bool:
        return scope in self.scopes


# --- hash codec ---------------------------------------------------------------------
def _encode(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return iso(value)
    if isinstance(value, list):
        return json.dumps(value)
    if hasattr(value, "value"):  # enums
        return str(value.value)
    return str(value)


class _HashRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    def to_hash(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for name in type(self).model_fields:
            encoded = _encode(getattr(self, name))
            if encoded is not None:
                out[name] = encoded
        return out

    @classmethod
    def from_hash(cls, data: dict[str, str]) -> Self:
        values: dict[str, Any] = {}
        for name, field in cls.model_fields.items():
            raw = data.get(name)
            if raw is None or raw == "":
                continue
            annotation = str(field.annotation)
            if "list" in annotation:
                values[name] = json.loads(raw)
            elif "datetime" in annotation:
                values[name] = parse_iso(raw)
            else:
                values[name] = raw
        return cls.model_validate(values)


class DocumentRecord(_HashRecord):
    id: str
    batch_id: str
    owner: str
    filename: str
    parser: ParserType
    status: DocumentStatus
    object_key: str
    size_bytes: int
    sha256: str
    content_format: ContentFormat
    page_count: int | None = None
    result_bytes: int | None = None
    summary: str | None = None
    summary_error: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    warnings: list[str] = Field(default_factory=list)
    fence: int = 0
    deliveries: int = 0
    model: str | None = None
    prompt_version: str | None = None
    parser_version: str | None = None
    trace_parent: str | None = None
    created_at: datetime
    updated_at: datetime
    parse_started_at: datetime | None = None
    parse_finished_at: datetime | None = None
    summary_started_at: datetime | None = None
    finished_at: datetime | None = None
    expires_at: datetime


class BatchRecord(_HashRecord):
    batch_id: str
    owner: str
    parser: ParserType
    created_at: datetime
    document_count: int
    expires_at: datetime


# --- API schemas ----------------------------------------------------------------------
class ErrorInfo(BaseModel):
    code: str
    message: str | None = None


class ProcessingInfo(BaseModel):
    model: str | None = None
    prompt_version: str | None = None
    parser_version: str | None = None
    deliveries: int = 0


class Timings(BaseModel):
    created_at: datetime
    parse_started_at: datetime | None = None
    parse_finished_at: datetime | None = None
    summary_started_at: datetime | None = None
    finished_at: datetime | None = None


class DocumentOut(BaseModel):
    id: str
    batch_id: str
    filename: str
    parser: ParserType
    status: DocumentStatus
    content_format: ContentFormat
    size_bytes: int
    sha256: str
    page_count: int | None
    summary: str | None
    summary_error: str | None
    error: ErrorInfo | None
    warnings: list[str]
    processing: ProcessingInfo
    timings: Timings
    updated_at: datetime
    expires_at: datetime
    links: dict[str, str]

    @classmethod
    def from_record(cls, doc: DocumentRecord) -> DocumentOut:
        base = f"/api/v1/documents/{doc.id}"
        return cls(
            id=doc.id,
            batch_id=doc.batch_id,
            filename=doc.filename,
            parser=doc.parser,
            status=doc.status,
            content_format=doc.content_format,
            size_bytes=doc.size_bytes,
            sha256=doc.sha256,
            page_count=doc.page_count,
            summary=doc.summary if doc.status is DocumentStatus.COMPLETED else None,
            summary_error=doc.summary_error,
            error=(
                ErrorInfo(code=doc.error_code, message=doc.error_message)
                if doc.status is DocumentStatus.FAILED and doc.error_code
                else None
            ),
            warnings=doc.warnings,
            processing=ProcessingInfo(
                model=doc.model,
                prompt_version=doc.prompt_version,
                parser_version=doc.parser_version,
                deliveries=doc.deliveries,
            ),
            timings=Timings(
                created_at=doc.created_at,
                parse_started_at=doc.parse_started_at,
                parse_finished_at=doc.parse_finished_at,
                summary_started_at=doc.summary_started_at,
                finished_at=doc.finished_at,
            ),
            updated_at=doc.updated_at,
            expires_at=doc.expires_at,
            links={"self": base, "pages": f"{base}/pages", "content": f"{base}/content"},
        )


class UploadDocumentOut(BaseModel):
    id: str
    filename: str
    size_bytes: int
    sha256: str
    status: DocumentStatus
    links: dict[str, str]


class UploadResponse(BaseModel):
    batch_id: str
    parser: ParserType
    created_at: datetime
    documents: list[UploadDocumentOut]
    links: dict[str, str]


class BatchSummaryOut(BaseModel):
    batch_id: str
    parser: ParserType
    status: BatchStatus
    counts: dict[str, int]
    created_at: datetime
    document_count: int
    links: dict[str, str]


class BatchOut(BatchSummaryOut):
    last_event_id: str | None
    documents: list[DocumentOut]


class BatchListOut(BaseModel):
    items: list[BatchSummaryOut]
    next_cursor: str | None


class PageOut(BaseModel):
    page_number: int
    content: str


class PagesOut(BaseModel):
    document_id: str
    status: DocumentStatus
    content_format: ContentFormat
    page_count: int | None
    offset: int
    limit: int
    pages: list[PageOut]


class ParserInfo(BaseModel):
    id: ParserType
    label: str
    output: ContentFormat
    available: bool
    reason: str | None = None


class LlmInfo(BaseModel):
    backend: str
    model: str
    available: bool
    circuit: str
    data_notice: str


class UploadLimits(BaseModel):
    """What the server enforces on uploads, so clients can check before sending."""

    max_file_bytes: int
    max_files: int
    max_request_bytes: int
    max_pages: int


class ParsersOut(BaseModel):
    parsers: list[ParserInfo]
    llm: LlmInfo
    limits: UploadLimits
