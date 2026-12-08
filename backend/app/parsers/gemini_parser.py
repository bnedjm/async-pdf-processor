"""Gemini parser: PDF → per-page Markdown (docs/05 §7.2, ADR-0003).

1. Plan chunks in the sandbox: ``GEMINI_PAGES_PER_CHUNK`` pages each, halved until a
   chunk fits ``GEMINI_MAX_INLINE_BYTES``; one page that still doesn't → page_too_large.
2. One structured-output call per chunk (``{pages:[{page_number, markdown}]}``),
   ``GEMINI_CHUNK_CONCURRENCY`` at a time per document, all through the shared quota.
3. Outcomes per chunk:
   * valid JSON with pages 1..n → done;
   * invalid (unparseable, wrong count or numbering) → retry once, then one call per page;
   * ``MAX_TOKENS`` → split in half and retry each half; a single page falls back to
     the per-page call;
   * blocked (safety, recitation) → one call per page; pages still blocked are empty
     with ``page_blocked`` / ``page_recitation`` warnings. Every page blocked → the
     document fails with ``llm_blocked``.
4. Per-page calls ask for plain Markdown (the page number is known), so a truncated
   answer can still be kept (``page_truncated``). A page whose call keeps failing in
   that way is left empty with ``page_failed``.

Transient errors (quota, 5xx, open circuit) propagate: the job is released and retried.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from google.genai import types

from app.config import Settings
from app.domain.enums import ContentFormat, ParserType
from app.llm.client import GeminiClient, LlmResult
from app.llm.errors import LlmBadRequestError, LlmBlockedError
from app.llm.prompts import Prompt, load_prompt
from app.parsers.base import ParseFailure, ParseResult, ranges_warning
from app.parsers.pdf_split import plan_chunks, split_pdf
from app.parsers.sandbox import Sandbox

logger = logging.getLogger(__name__)

PROMPT_NAME = "parse_v1"
PROMPT_OVERHEAD_TOKENS = 600
MAX_OUTPUT_TOKENS = 65_536

PAGES_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "pages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "page_number": {"type": "integer"},
                    "markdown": {"type": "string"},
                },
                "required": ["page_number", "markdown"],
            },
        }
    },
    "required": ["pages"],
}


class InvalidChunkOutput(Exception):  # noqa: N818 - internal control flow
    """The model's JSON doesn't match the chunk (unparseable, count, numbering)."""


def parse_chunk_json(text: str, expected_pages: int) -> list[str]:
    """Validate structured output: exactly ``expected_pages`` pages numbered 1..n."""
    try:
        data = json.loads(text)
        pages = data["pages"]
        numbers = [int(p["page_number"]) for p in pages]
        markdown = [str(p["markdown"]) for p in pages]
    except (ValueError, KeyError, TypeError) as exc:
        raise InvalidChunkOutput(f"unparseable output: {exc}") from exc
    if numbers != list(range(1, expected_pages + 1)):
        raise InvalidChunkOutput(f"expected pages 1..{expected_pages}, got {numbers[:20]}")
    return [m.strip() for m in markdown]


def strip_fence(text: str) -> str:
    """Per-page answers sometimes wrap everything in ```markdown ... ```: unwrap."""
    stripped = text.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        first_newline = stripped.find("\n")
        if first_newline != -1:
            return stripped[first_newline + 1 : -3].strip()
    return stripped


@dataclass
class _Outcome:
    pages: dict[int, str] = field(default_factory=dict)  # absolute page number → markdown
    blocked: list[int] = field(default_factory=list)
    recitation: list[int] = field(default_factory=list)
    truncated: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    fallbacks: int = 0


class GeminiParser:
    name = ParserType.GEMINI
    content_format = ContentFormat.MARKDOWN

    def __init__(self, sandbox: Sandbox, client: GeminiClient, settings: Settings) -> None:
        self._sandbox = sandbox
        self._client = client
        self._settings = settings
        self.prompt: Prompt = load_prompt(PROMPT_NAME)
        self.version = f"gemini/{client.model}/{self.prompt.version}"

    async def parse(self, pdf: bytes) -> ParseResult:
        s = self._settings
        plan = await self._sandbox.run(
            plan_chunks, pdf, s.gemini_pages_per_chunk, s.gemini_max_inline_bytes, s.max_pages
        )
        page_count = int(plan["page_count"])
        outcome = _Outcome()
        limit = asyncio.Semaphore(s.gemini_chunk_concurrency)

        async def run(first: int, last: int, data: bytes) -> None:
            async with limit:
                await self._chunk(first, last, data, outcome, retried=False)

        await asyncio.gather(*(run(f, last, d) for f, last, d in plan["chunks"]))

        blocked = sorted(outcome.blocked + outcome.recitation)
        if len(blocked) == page_count:
            raise LlmBlockedError(f"all {page_count} pages were blocked by the model")
        warnings: list[str] = []
        for label, pages in (
            ("page_blocked", outcome.blocked),
            ("page_recitation", outcome.recitation),
            ("page_truncated", outcome.truncated),
            ("page_failed", outcome.failed),
        ):
            if pages:
                warnings.append(ranges_warning(label, sorted(pages)))
        empty = [n for n in range(1, page_count + 1) if not outcome.pages.get(n, "").strip()]
        quiet = set(blocked) | set(outcome.failed)
        if empty_text := [n for n in empty if n not in quiet]:
            warnings.append(ranges_warning("pages_without_text", empty_text))
        if outcome.fallbacks:
            logger.info("gemini parse used fallbacks", extra={"fallbacks": outcome.fallbacks})
        return ParseResult(
            pages=[outcome.pages.get(n, "") for n in range(1, page_count + 1)],
            warnings=warnings,
        )

    # --- one chunk ------------------------------------------------------------------
    async def _chunk(
        self, first: int, last: int, data: bytes, outcome: _Outcome, *, retried: bool
    ) -> None:
        count = last - first + 1
        if count == 1:
            await self._page(first, data, outcome)
            return
        try:
            result = await self._call(data, count, structured=True)
        except LlmBlockedError:
            logger.info("chunk blocked; per-page fallback", extra={"pages": f"{first}-{last}"})
            await self._per_page(first, last, data, outcome)
            return
        except LlmBadRequestError:
            await self._per_page(first, last, data, outcome)
            return
        if result.truncated:
            middle = first + count // 2 - 1
            logger.info("chunk output truncated; splitting", extra={"pages": f"{first}-{last}"})
            outcome.fallbacks += 1
            left, right = await self._sandbox.run(
                split_pdf, data, [(1, middle - first + 1), (middle - first + 2, count)]
            )
            await self._chunk(first, middle, left, outcome, retried=False)
            await self._chunk(middle + 1, last, right, outcome, retried=False)
            return
        try:
            pages = parse_chunk_json(result.text, count)
        except InvalidChunkOutput as exc:
            if not retried:
                logger.info("invalid chunk output; retrying", extra={"error": str(exc)[:200]})
                outcome.fallbacks += 1
                await self._chunk(first, last, data, outcome, retried=True)
            else:
                logger.info("invalid chunk output again; per-page fallback")
                await self._per_page(first, last, data, outcome)
            return
        for offset, markdown in enumerate(pages):
            outcome.pages[first + offset] = markdown

    async def _per_page(self, first: int, last: int, data: bytes, outcome: _Outcome) -> None:
        outcome.fallbacks += 1
        count = last - first + 1
        singles = await self._sandbox.run(split_pdf, data, [(n, n) for n in range(1, count + 1)])
        for offset, single in enumerate(singles):
            await self._page(first + offset, single, outcome)

    async def _page(self, number: int, data: bytes, outcome: _Outcome) -> None:
        try:
            result = await self._call(data, 1, structured=False)
        except LlmBlockedError as exc:
            (outcome.recitation if "RECITATION" in exc.reason else outcome.blocked).append(number)
            outcome.pages[number] = ""
            return
        except LlmBadRequestError as exc:
            logger.warning(
                "page rejected by the model", extra={"page": number, "error": exc.message[:200]}
            )
            outcome.failed.append(number)
            outcome.pages[number] = ""
            return
        if result.truncated:
            outcome.truncated.append(number)
        outcome.pages[number] = strip_fence(result.text)

    async def _call(self, data: bytes, pages: int, *, structured: bool) -> LlmResult:
        s = self._settings
        instruction = self.prompt.render("chunk" if structured else "page", pages=pages)
        return await self._client.generate(
            contents=[types.Part.from_bytes(data=data, mime_type="application/pdf"), instruction],
            system_instruction=self.prompt.system,
            estimated_input_tokens=pages * s.gemini_tokens_per_pdf_page + PROMPT_OVERHEAD_TOKENS,
            max_output_tokens=min(
                MAX_OUTPUT_TOKENS, pages * s.gemini_output_tokens_per_page + 1024
            ),
            purpose="parse" if structured else "parse_page",
            response_json_schema=PAGES_SCHEMA if structured else None,
        )


__all__ = ["GeminiParser", "ParseFailure", "parse_chunk_json", "strip_fence"]
