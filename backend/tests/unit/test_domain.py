from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from app.api.routes.documents import etag_matches
from app.domain.enums import BatchStatus, DocumentStatus, ParserType, batch_status
from app.domain.ids import is_uuid, uuid7
from app.domain.models import DocumentRecord
from app.repository import InvalidCursorError, decode_cursor, encode_cursor
from app.services.ingest import object_key, sanitize_filename

S = DocumentStatus


def test_uuid7_layout_and_order() -> None:
    a, b = uuid7(1_700_000_000_000), uuid7(1_700_000_000_001)
    assert a.version == 7
    assert a.variant == uuid.RFC_4122
    assert str(a) < str(b)
    assert is_uuid(str(a))
    assert not is_uuid("nope")


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([], BatchStatus.QUEUED),
        ([S.QUEUED, S.QUEUED], BatchStatus.QUEUED),
        ([S.QUEUED, S.PARSING], BatchStatus.PROCESSING),
        ([S.COMPLETED, S.SUMMARIZING], BatchStatus.PROCESSING),
        ([S.COMPLETED, S.COMPLETED], BatchStatus.COMPLETED),
        ([S.FAILED, S.FAILED], BatchStatus.FAILED),
        ([S.CANCELLED], BatchStatus.CANCELLED),
        ([S.COMPLETED, S.FAILED], BatchStatus.PARTIALLY_FAILED),
        ([S.COMPLETED, S.CANCELLED], BatchStatus.PARTIALLY_FAILED),
    ],
)
def test_batch_status(statuses: list[DocumentStatus], expected: BatchStatus) -> None:
    assert batch_status(statuses) is expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\scan.pdf", "scan.pdf"),
        ("bad\x00name\x1f.pdf", "badname.pdf"),
        ("", "document.pdf"),
        (None, "document.pdf"),
        ("..", "document.pdf"),
        ("é" * 200 + ".pdf", "é" * 127),
    ],
)
def test_sanitize_filename(raw: str | None, expected: str) -> None:
    assert sanitize_filename(raw) == expected
    assert len(sanitize_filename(raw).encode()) <= 255


def test_object_key_has_no_user_input() -> None:
    key = object_key("alice", datetime(2026, 12, 7, tzinfo=UTC), "abc")
    assert key == "uploads/alice/2026/12/07/abc.pdf"


def test_cursor_roundtrip_and_rejects_garbage() -> None:
    assert decode_cursor(encode_cursor(123, "m-1")) == (123, "m-1")
    for bad in ("!!!", "e30", "bm90LWpzb24"):
        with pytest.raises(InvalidCursorError):
            decode_cursor(bad)


def test_document_record_hash_roundtrip() -> None:
    now = datetime(2026, 12, 7, 12, 0, 0, 123000, tzinfo=UTC)
    doc = DocumentRecord(
        id="d",
        batch_id="b",
        owner="alice",
        filename="a.pdf",
        parser=ParserType.GEMINI,
        status=S.QUEUED,
        object_key="uploads/a",
        size_bytes=10,
        sha256="0" * 64,
        content_format=ParserType.GEMINI.content_format,
        warnings=["pages_without_text:[2]"],
        created_at=now,
        updated_at=now,
        expires_at=now,
    )
    encoded = doc.to_hash()
    assert encoded["created_at"] == "2026-12-07T12:00:00.123Z"
    assert "page_count" not in encoded
    assert DocumentRecord.from_hash(encoded) == doc


def test_etag_matching() -> None:
    tag = 'W/"abc"'
    assert etag_matches('W/"abc"', tag)
    assert etag_matches('"abc"', tag)
    assert etag_matches('"x", W/"abc"', tag)
    assert etag_matches("*", tag)
    assert not etag_matches('"other"', tag)
    assert not etag_matches(None, tag)
