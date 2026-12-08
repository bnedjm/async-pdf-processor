"""Gemini summaries (docs/05 §9).

* No text on any page → ``no_extractable_text`` (no LLM call).
* Estimated input ≤ ``SUMMARY_SINGLE_PASS_MAX_TOKENS`` → one call.
* Larger → map-reduce: consecutive pages are grouped into parts of about
  ``SUMMARY_MAP_CHUNK_TOKENS``; parts are summarised in parallel (bounded, and all
  through the shared quota), then combined. The combine step recurses if the part
  summaries are themselves too large.
* The model refusing the content → ``llm_blocked``; an invalid request →
  ``llm_bad_request``. A summary problem never fails the document.
* Transient failures propagate: the runner releases the lease and the job is retried
  later; after ``MAX_DELIVERIES`` the reclaimer completes it with ``llm_unavailable``.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass

from app.config import Settings
from app.domain.enums import Lane
from app.domain.models import DocumentRecord
from app.llm.client import GeminiClient
from app.llm.errors import LlmBadRequestError, LlmBlockedError
from app.llm.prompts import Prompt, load_prompt
from app.observability.tracing import span
from app.pipeline.errors import LeaseLostError
from app.pipeline.jobs import JobMessage
from app.pipeline.store import LeaseToken, PipelineStore
from app.repository import Repository

logger = logging.getLogger(__name__)

PROMPT_NAME = "summary_v1"
# Conservative: Latin-script prose is ~4 characters per token; other scripts and dense
# numbers use fewer. Over-estimating only borrows TPM that reconciliation pays back.
CHARS_PER_TOKEN = 3
PROMPT_OVERHEAD_TOKENS = 400


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN) + PROMPT_OVERHEAD_TOKENS


def format_pages(pages: Sequence[tuple[int, str]]) -> str:
    return "\n\n".join(f"[page {n}]\n{text.strip()}" for n, text in pages if text.strip())


@dataclass(frozen=True)
class Part:
    first_page: int
    last_page: int
    text: str


def split_pages(pages: Sequence[tuple[int, str]], max_tokens: int) -> list[Part]:
    """Group consecutive pages into parts of at most ``max_tokens`` (estimated). A single
    page larger than that is cut at character boundaries into several parts."""
    budget = max(1, (max_tokens - PROMPT_OVERHEAD_TOKENS) * CHARS_PER_TOKEN)
    parts: list[Part] = []
    current: list[tuple[int, str]] = []
    size = 0

    def flush() -> None:
        nonlocal current, size
        if current:
            parts.append(Part(current[0][0], current[-1][0], format_pages(current)))
            current, size = [], 0

    for number, text in pages:
        text = text.strip()
        if not text:
            continue
        cost = len(text) + 12
        if cost > budget:
            flush()
            for start in range(0, len(text), budget):
                parts.append(
                    Part(number, number, format_pages([(number, text[start : start + budget])]))
                )
            continue
        if size + cost > budget:
            flush()
        current.append((number, text))
        size += cost
    flush()
    return parts


class GeminiSummarizer:
    lane = Lane.SUMMARIZE

    def __init__(
        self, store: PipelineStore, repo: Repository, client: GeminiClient, settings: Settings
    ) -> None:
        self.store = store
        self.repo = repo
        self.client = client
        self.settings = settings
        self.prompt: Prompt = load_prompt(PROMPT_NAME)

    async def handle(self, job: JobMessage, doc: DocumentRecord, token: LeaseToken) -> None:
        page_count = doc.page_count or 0
        pages = await self.repo.get_pages(doc.id, 0, page_count, page_count)
        summary: str | None = None
        error: str | None = None
        if not any(text.strip() for _n, text in pages):
            error = "no_extractable_text"
        else:
            try:
                summary = await self.summarize(pages, page_count)
            except LlmBlockedError as exc:
                logger.warning("summary blocked by the model", extra={"reason": exc.reason})
                error = "llm_blocked"
            except LlmBadRequestError as exc:
                logger.warning("summary request rejected", extra={"error": exc.message[:300]})
                error = "llm_bad_request"
        with span("commit_summary", summary_error=error):
            committed = await self.store.commit_summary(
                job,
                token,
                summary=summary,
                summary_error=error,
                model=self.client.model if error != "no_extractable_text" else None,
                prompt_version=self.prompt.version if error != "no_extractable_text" else None,
            )
        if not committed:
            raise LeaseLostError(job.doc_id)

    async def summarize(self, pages: Sequence[tuple[int, str]], page_count: int) -> str:
        text = format_pages(pages)
        if estimate_tokens(text) <= self.settings.summary_single_pass_max_tokens:
            return await self._call("single", text, purpose="summary", pages=page_count)
        parts = split_pages(pages, self.settings.summary_map_chunk_tokens)
        logger.info("map-reduce summary", extra={"parts": len(parts), "pages": page_count})
        limit = asyncio.Semaphore(self.settings.gemini_chunk_concurrency)

        async def summarize_part(index: int, part: Part) -> str:
            async with limit:
                return await self._call(
                    "map",
                    part.text,
                    purpose="summary_map",
                    part=f"part {index + 1} of {len(parts)}",
                    first_page=part.first_page,
                    last_page=part.last_page,
                )

        partials = await asyncio.gather(*(summarize_part(i, p) for i, p in enumerate(parts)))
        return await self._reduce(list(partials), page_count)

    async def _reduce(self, partials: list[str], page_count: int) -> str:
        """Combine part summaries. If they don't fit in one call, combine each half first
        (recursively), then the two halves. Two summaries are always combined directly:
        their size is bounded by 2 x SUMMARY_MAX_OUTPUT_TOKENS, and splitting them again
        could not make progress."""
        limit = self.settings.summary_single_pass_max_tokens
        if len(partials) > 2 and estimate_tokens(self._join(partials)) > limit:
            middle = len(partials) // 2
            left, right = await asyncio.gather(
                self._reduce(partials[:middle], page_count),
                self._reduce(partials[middle:], page_count),
            )
            partials = [left, right]
        return await self._call(
            "reduce", self._join(partials), purpose="summary_reduce", pages=page_count
        )

    @staticmethod
    def _join(partials: list[str]) -> str:
        return "\n\n".join(f"<part n={i + 1}>\n{s}\n</part>" for i, s in enumerate(partials))

    async def _call(self, section: str, text: str, *, purpose: str, **values: object) -> str:
        content = self.prompt.render(section, text=text, **values)
        result = await self.client.generate(
            contents=[content],
            system_instruction=self.prompt.system,
            estimated_input_tokens=estimate_tokens(content),
            max_output_tokens=self.settings.summary_max_output_tokens,
            purpose=purpose,
        )
        return result.text
