"""Enumerations shared by config, API and worker (docs/04-data-model.md)."""

from __future__ import annotations

from enum import StrEnum


class Scope(StrEnum):
    USER = "user"
    ADMIN = "admin"


class Lane(StrEnum):
    PARSE_PYPDF = "parse_pypdf"
    PARSE_GEMINI = "parse_gemini"
    SUMMARIZE = "summarize"

    @property
    def stream_suffix(self) -> str:
        return {
            Lane.PARSE_PYPDF: "parse:pypdf",
            Lane.PARSE_GEMINI: "parse:gemini",
            Lane.SUMMARIZE: "summarize",
        }[self]


class ContentFormat(StrEnum):
    TEXT = "text"
    MARKDOWN = "markdown"


class ParserType(StrEnum):
    PYPDF = "pypdf"
    GEMINI = "gemini"

    @property
    def lane(self) -> Lane:
        return Lane.PARSE_PYPDF if self is ParserType.PYPDF else Lane.PARSE_GEMINI

    @property
    def content_format(self) -> ContentFormat:
        return ContentFormat.TEXT if self is ParserType.PYPDF else ContentFormat.MARKDOWN


class DocumentStatus(StrEnum):
    QUEUED = "queued"
    PARSING = "parsing"
    SUMMARIZING = "summarizing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in TERMINAL_STATUSES


TERMINAL_STATUSES = frozenset(
    {DocumentStatus.COMPLETED, DocumentStatus.FAILED, DocumentStatus.CANCELLED}
)


class BatchStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    PARTIALLY_FAILED = "partially_failed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def batch_status(statuses: list[DocumentStatus]) -> BatchStatus:
    """Derive a batch status from its documents (docs/03-api-spec.md)."""
    if not statuses or all(s is DocumentStatus.QUEUED for s in statuses):
        return BatchStatus.QUEUED
    if not all(s.terminal for s in statuses):
        return BatchStatus.PROCESSING
    if all(s is DocumentStatus.COMPLETED for s in statuses):
        return BatchStatus.COMPLETED
    if all(s is DocumentStatus.FAILED for s in statuses):
        return BatchStatus.FAILED
    if all(s is DocumentStatus.CANCELLED for s in statuses):
        return BatchStatus.CANCELLED
    return BatchStatus.PARTIALLY_FAILED
