"""Live smoke test against the real Gemini API (M5 exit criterion).

Skipped unless ``GEMINI_API_KEY`` is set. Run locally with:

    GEMINI_API_KEY=... uv run pytest -m live -p no:cacheprovider tests/live

or nightly in CI (``.github/workflows/live.yml``, repository secret GEMINI_API_KEY).
Sends one public sample (``samples/latex-4-pages.pdf``, extracted text) to Google:
never point it at private documents on the unpaid tier (ADR-0010).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pypdf
import pytest
from redis.asyncio import Redis

from app.config import Settings
from app.infra.redis.keys import Keys
from app.infra.redis.scripts import ScriptRegistry
from app.llm.circuit import CircuitBreaker
from app.llm.client import build_gemini_client
from app.llm.quota import LlmQuota
from app.worker.summarizer import GeminiSummarizer

# Read at import, before the autouse fixture strips GEMINI_* from the environment.
LIVE_KEY = os.environ.get("GEMINI_API_KEY", "")
LIVE_MODEL = os.environ.get("GEMINI_MODEL", "")
SAMPLE = Path(__file__).resolve().parents[3] / "samples" / "latex-4-pages.pdf"

pytestmark = [
    pytest.mark.live,
    pytest.mark.redis,
    pytest.mark.skipif(not LIVE_KEY, reason="GEMINI_API_KEY not set"),
]


async def test_real_summary_of_a_public_sample(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    overrides: dict[str, object] = {"gemini_api_key": LIVE_KEY, "llm_max_retries": 2}
    if LIVE_MODEL:
        overrides["gemini_model"] = LIVE_MODEL
    settings = make_settings(**overrides)
    scripts = ScriptRegistry(redis_client)
    await scripts.load_all()
    keys = Keys(settings.key_prefix)
    quota = LlmQuota(
        scripts, keys, rpm=settings.gemini_rpm, tpm=settings.gemini_tpm, rpd=settings.gemini_rpd
    )
    circuit = CircuitBreaker(
        scripts, keys, failure_threshold=5, open_seconds=60, probe_ttl_seconds=150
    )
    client = build_gemini_client(settings, quota, circuit)
    try:
        reader = pypdf.PdfReader(SAMPLE)
        pages = [(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]
        summarizer = GeminiSummarizer(None, None, client, settings)  # type: ignore[arg-type]
        summary = await summarizer.summarize(pages, len(pages))
    finally:
        await client.aclose()

    print(f"\n--- {settings.gemini_model} summary ---\n{summary}\n")
    assert len(summary) > 80
    assert summary.count("\n- ") + summary.count("\n* ") >= 2  # overview + bullets
    assert "here is" not in summary.lower()[:40]


async def test_real_markdown_parse_of_a_public_sample(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    """M6 exit criterion: the 4-page public sample becomes sensible per-page Markdown."""
    from app.parsers.gemini_parser import GeminiParser
    from app.parsers.sandbox import Sandbox

    overrides: dict[str, object] = {"gemini_api_key": LIVE_KEY, "llm_max_retries": 2}
    if LIVE_MODEL:
        overrides["gemini_model"] = LIVE_MODEL
    settings = make_settings(**overrides)
    scripts = ScriptRegistry(redis_client)
    await scripts.load_all()
    keys = Keys(settings.key_prefix)
    quota = LlmQuota(
        scripts, keys, rpm=settings.gemini_rpm, tpm=settings.gemini_tpm, rpd=settings.gemini_rpd
    )
    circuit = CircuitBreaker(
        scripts, keys, failure_threshold=5, open_seconds=60, probe_ttl_seconds=150
    )
    client = build_gemini_client(settings, quota, circuit)
    sandbox = Sandbox(workers=1, max_tasks=10, timeout_seconds=60, memory_mb=1024)
    try:
        parser = GeminiParser(sandbox, client, settings)
        result = await parser.parse(SAMPLE.read_bytes())
    finally:
        sandbox.close()
        await client.aclose()

    for number, page in enumerate(result.pages, start=1):
        print(f"\n--- page {number} ({parser.version}) ---\n{page[:600]}")
    print(f"\nwarnings: {result.warnings}")
    assert len(result.pages) == 4
    assert sum(len(p) for p in result.pages) > 1000
    assert "text without a meaning" in result.pages[0].lower()
    assert not any(w.startswith(("page_blocked", "page_failed")) for w in result.warnings)
