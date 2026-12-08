"""PDF chunking for the Gemini lane (docs/05 §7.2, ADR-0003). Runs in the sandbox:
it parses untrusted bytes (ADR-0007). Bytes in, plain picklable data out."""

from __future__ import annotations

import io
from typing import Any

from app.parsers.base import ParseFailure
from app.parsers.pypdf_parser import open_reader


def _write(reader: Any, first: int, last: int) -> bytes:
    """Pages first..last (1-based, inclusive) as a standalone PDF."""
    import pypdf

    writer = pypdf.PdfWriter()
    for index in range(first - 1, last):
        writer.add_page(reader.pages[index])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _fit(reader: Any, first: int, last: int, max_bytes: int) -> list[tuple[int, int, bytes]]:
    """One chunk if it fits in ``max_bytes``, otherwise halves, recursively."""
    data = _write(reader, first, last)
    if len(data) <= max_bytes:
        return [(first, last, data)]
    if first == last:
        raise ParseFailure(
            "page_too_large",
            f"page {first} is {len(data)} bytes as a standalone PDF; the limit is {max_bytes}",
        )
    middle = (first + last) // 2
    return _fit(reader, first, middle, max_bytes) + _fit(reader, middle + 1, last, max_bytes)


def plan_chunks(
    pdf: bytes, pages_per_chunk: int, max_inline_bytes: int, max_pages: int
) -> dict[str, Any]:
    """Split into chunks of ``pages_per_chunk`` pages, each a standalone PDF of at most
    ``max_inline_bytes`` (halved until it fits). Returns
    ``{"page_count": n, "chunks": [(first_page, last_page, pdf_bytes), ...]}``."""
    reader = open_reader(pdf, max_pages)
    page_count = len(reader.pages)
    chunks: list[tuple[int, int, bytes]] = []
    for first in range(1, page_count + 1, pages_per_chunk):
        last = min(first + pages_per_chunk - 1, page_count)
        chunks.extend(_fit(reader, first, last, max_inline_bytes))
    return {"page_count": page_count, "chunks": chunks}


def split_pdf(pdf: bytes, ranges: list[tuple[int, int]]) -> list[bytes]:
    """Sub-PDFs of an already planned chunk, for halving or one-page fallbacks.
    ``ranges`` are 1-based, inclusive, relative to ``pdf``."""
    reader = open_reader(pdf, max_pages=10**6)
    return [_write(reader, first, last) for first, last in ranges]
