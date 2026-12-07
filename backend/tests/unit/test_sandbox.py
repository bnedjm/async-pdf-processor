"""ADR-0007: untrusted work runs in killable, resource-limited children."""

from __future__ import annotations

import time
import zlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.parsers.base import ParseFailure
from app.parsers.pypdf_parser import PyPdfParser, extract_text_pages
from app.parsers.sandbox import Sandbox, SandboxError, SandboxReason
from tests import sandbox_targets as t
from tests.pdf_factory import make_pdf

SAMPLES = Path(__file__).resolve().parents[3] / "samples"


@pytest.fixture
def sandbox() -> Iterator[Sandbox]:
    box = Sandbox(workers=2, max_tasks=10, timeout_seconds=3, memory_mb=256)
    yield box
    box.close()


async def test_runs_functions(sandbox: Sandbox) -> None:
    assert await sandbox.run(t.add, 2, 3) == 5


async def test_timeout_kills_the_child(sandbox: Sandbox) -> None:
    started = time.monotonic()
    with pytest.raises(SandboxError) as err:
        await sandbox.run(t.sleep_forever, limit_seconds=1)
    assert err.value.reason is SandboxReason.TIMEOUT
    assert time.monotonic() - started < 5
    assert await sandbox.run(t.add, 1, 1) == 2  # the pool recovered


async def test_busy_loop_is_killed(sandbox: Sandbox) -> None:
    with pytest.raises(SandboxError) as err:
        await sandbox.run(t.busy_loop, limit_seconds=1)
    assert err.value.reason is SandboxReason.TIMEOUT


async def test_memory_limit(sandbox: Sandbox) -> None:
    with pytest.raises(SandboxError) as err:
        await sandbox.run(t.allocate, 1024)  # 1 GiB > 256 MiB RLIMIT_AS
    assert err.value.reason is SandboxReason.MEMORY
    assert await sandbox.run(t.allocate, 16) == 16 * 1024 * 1024


async def test_crash_is_contained(sandbox: Sandbox) -> None:
    with pytest.raises(SandboxError) as err:
        await sandbox.run(t.die)
    assert err.value.reason is SandboxReason.CRASH
    assert await sandbox.run(t.add, 2, 2) == 4


def _bomb_pdf(decompressed_mb: int) -> bytes:
    """A PDF whose page content stream inflates to `decompressed_mb` of zeros."""
    comp = zlib.compressobj(9)
    chunk = b"\0" * (1024 * 1024)
    data = b"".join(comp.compress(chunk) for _ in range(decompressed_mb)) + comp.flush()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >>",
        b"<< /Length "
        + str(len(data)).encode()
        + b" /Filter /FlateDecode >>\nstream\n"
        + data
        + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for n, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


async def test_decompression_bomb_is_contained(sandbox: Sandbox) -> None:
    bomb = _bomb_pdf(1024)  # ~1 MB on disk, 1 GiB inflated
    assert len(bomb) < 3 * 1024 * 1024
    parser = PyPdfParser(sandbox, max_pages=300)
    started = time.monotonic()
    try:
        result = await parser.parse(bomb)
    except (SandboxError, ParseFailure):
        pass  # killed by a limit, or refused by pypdf's own decompression guard
    else:
        # pypdf may refuse to inflate and report the page as unreadable instead.
        assert result.pages == [""]
    assert time.monotonic() - started < 10
    assert await sandbox.run(t.add, 3, 4) == 7  # the worker side is unaffected


@pytest.mark.parametrize(
    ("pdf", "code"),
    [
        (b"%PDF-1.7\nthis is not really a pdf", "invalid_pdf"),
        ((SAMPLES / "password-protected.pdf").read_bytes(), "encrypted_pdf"),
    ],
)
def test_classified_failures(pdf: bytes, code: str) -> None:
    with pytest.raises(ParseFailure) as err:
        extract_text_pages(pdf, 300)
    assert err.value.code == code


def test_page_limit_and_warnings() -> None:
    with pytest.raises(ParseFailure) as err:
        extract_text_pages(make_pdf("a", "b", "c"), 2)
    assert err.value.code == "too_many_pages"

    out = extract_text_pages(make_pdf("first", " ", "third"), 300)
    assert [p.strip() for p in out["pages"]] == ["first", "", "third"]
    assert out["warnings"] == ["pages_without_text:[2]"]


def test_parse_failure_pickles() -> None:
    import pickle

    err = pickle.loads(pickle.dumps(ParseFailure("invalid_pdf", "msg")))  # noqa: S301
    assert (err.code, err.message) == ("invalid_pdf", "msg")


def test_real_samples() -> None:
    out = extract_text_pages((SAMPLES / "latex-4-pages.pdf").read_bytes(), 300)
    assert len(out["pages"]) == 4
    assert out["pages"][0].startswith("Hello, here is some text")
    images = extract_text_pages((SAMPLES / "images-only-6-pages.pdf").read_bytes(), 300)
    assert len(images["pages"]) == 6
    assert any(w.startswith("pages_without_text:") for w in images["warnings"])
