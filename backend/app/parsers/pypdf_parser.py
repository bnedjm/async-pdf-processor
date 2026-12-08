"""PyPDF text extraction (docs/05 §7.1). ``extract_text_pages`` runs in the sandbox."""

from __future__ import annotations

import io
import logging
from typing import Any

from app.domain.enums import ContentFormat, ParserType
from app.parsers.base import ParseFailure, ParseResult, ranges_warning
from app.parsers.sandbox import Sandbox

logger = logging.getLogger(__name__)


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")


def open_reader(pdf: bytes, max_pages: int) -> Any:
    """Open and validate an untrusted PDF (sandbox only). Raises ParseFailure with
    encrypted_pdf / invalid_pdf / too_many_pages. Shared by every parser."""
    import pypdf
    from pypdf.errors import FileNotDecryptedError, PdfReadError, PdfStreamError

    try:
        reader = pypdf.PdfReader(io.BytesIO(pdf), strict=False)
        if reader.is_encrypted:
            try:
                decrypted = reader.decrypt("")
            except Exception as exc:  # noqa: BLE001 - unsupported/broken encryption
                raise ParseFailure("encrypted_pdf", f"cannot decrypt: {exc}") from None
            if decrypted == pypdf.PasswordType.NOT_DECRYPTED:
                raise ParseFailure("encrypted_pdf", "the PDF requires a password")  # noqa: TRY301
        page_count = len(reader.pages)
    except ParseFailure:
        raise
    except FileNotDecryptedError as exc:
        raise ParseFailure("encrypted_pdf", str(exc)) from None
    except (PdfReadError, PdfStreamError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ParseFailure("invalid_pdf", f"not a readable PDF: {exc}") from None

    if page_count == 0:
        raise ParseFailure("invalid_pdf", "the PDF has no pages")
    if page_count > max_pages:
        raise ParseFailure("too_many_pages", f"{page_count} pages; the limit is {max_pages}")
    return reader


def extract_text_pages(pdf: bytes, max_pages: int) -> dict[str, Any]:
    """Runs inside a sandbox child: bytes in, plain data out (picklable)."""
    reader = open_reader(pdf, max_pages)
    pages: list[str] = []
    failed: list[int] = []
    empty: list[int] = []
    for number, page in enumerate(reader.pages, start=1):
        try:
            text = _normalize(page.extract_text() or "")
        except MemoryError:
            raise
        except Exception:  # noqa: BLE001 - one bad page must not fail the document
            text = ""
            failed.append(number)
        if not text.strip() and number not in failed:
            empty.append(number)
        pages.append(text)

    warnings = []
    if empty:
        warnings.append(ranges_warning("pages_without_text", empty))
    if failed:
        warnings.append(ranges_warning("page_extract_failed", failed))
    return {"pages": pages, "warnings": warnings}


class PyPdfParser:
    name = ParserType.PYPDF
    content_format = ContentFormat.TEXT

    def __init__(self, sandbox: Sandbox, max_pages: int) -> None:
        import pypdf

        self.version = f"pypdf/{pypdf.__version__}"
        self._sandbox = sandbox
        self._max_pages = max_pages

    async def parse(self, pdf: bytes) -> ParseResult:
        out = await self._sandbox.run(extract_text_pages, pdf, self._max_pages)
        return ParseResult(pages=list(out["pages"]), warnings=list(out["warnings"]))
