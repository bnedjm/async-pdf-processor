"""Gemini parse lane with a fake model and the real sandbox (docs/05 §7.2; M6 exit
criteria)."""

from __future__ import annotations

import itertools
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from google.genai import types
from redis.asyncio import Redis

from app.config import Settings
from app.infra.redis.scripts import ScriptRegistry
from app.llm.errors import LlmBlockedError
from app.parsers.base import ParseFailure
from app.parsers.gemini_parser import GeminiParser, parse_chunk_json, strip_fence
from app.parsers.pdf_split import plan_chunks
from app.parsers.sandbox import Sandbox
from tests.llm_fakes import PdfModels, RecordingSleep, faithful, make_client, pages_json, response
from tests.pdf_factory import make_pdf

pytestmark = pytest.mark.redis

PAGES = [f"P{n}" for n in range(1, 26)]
ENCRYPTED_SAMPLE = Path(__file__).resolve().parents[3] / "samples" / "password-protected.pdf"


@pytest.fixture(scope="module")
def sandbox() -> Any:
    box = Sandbox(workers=1, max_tasks=50, timeout_seconds=30, memory_mb=512)
    yield box
    box.close()


@pytest.fixture
async def make_parser(
    redis_client: Redis, make_settings: Callable[..., Settings], sandbox: Sandbox
) -> Callable[..., GeminiParser]:
    scripts = ScriptRegistry(redis_client)
    await scripts.load_all()

    def _make(models: PdfModels, **overrides: Any) -> GeminiParser:
        settings = make_settings(gemini_api_key="k", gemini_rpm=10_000, **overrides)
        client = make_client(settings, scripts, models, sleep=RecordingSleep())  # type: ignore[arg-type]
        return GeminiParser(sandbox, client, settings)

    return _make


async def test_25_pages_in_chunks_of_10_10_5(make_parser) -> None:  # type: ignore[no-untyped-def]
    models = PdfModels(faithful)
    result = await make_parser(models).parse(make_pdf(*PAGES))

    assert sorted(c["texts"] for c in models.calls) == sorted(
        [PAGES[0:10], PAGES[10:20], PAGES[20:25]]
    )
    assert all(c["structured"] for c in models.calls)
    assert result.pages == [f"# {p}" for p in PAGES]  # shifted to document positions
    assert result.warnings == []
    config = models.calls[0]["config"]
    assert config.response_json_schema["required"] == ["pages"]
    assert config.max_output_tokens == 10 * 2048 + 1024


async def test_wrong_count_retries_once_then_falls_back_to_pages(make_parser) -> None:  # type: ignore[no-untyped-def]
    def answer(texts: list[str], structured: bool) -> types.GenerateContentResponse:
        if structured:
            return pages_json(texts[:-1])  # one page missing
        return response(f"```markdown\n# {texts[0]}\n```")  # fenced: unwrapped

    models = PdfModels(answer)
    result = await make_parser(models).parse(make_pdf(*PAGES[:4]))

    structured = [c for c in models.calls if c["structured"]]
    singles = [c for c in models.calls if not c["structured"]]
    assert len(structured) == 2  # the chunk, then one retry
    assert [c["texts"] for c in singles] == [[p] for p in PAGES[:4]]
    assert result.pages == [f"# {p}" for p in PAGES[:4]]


async def test_wrong_numbering_then_valid_retry(make_parser) -> None:  # type: ignore[no-untyped-def]
    attempts: list[int] = []

    def answer(texts: list[str], structured: bool) -> types.GenerateContentResponse:
        attempts.append(1)
        if len(attempts) == 1:
            return pages_json(texts, numbering=[5, 6, 7])
        return pages_json(texts)

    models = PdfModels(answer)
    result = await make_parser(models).parse(make_pdf(*PAGES[:3]))
    assert len(models.calls) == 2
    assert result.pages == ["# P1", "# P2", "# P3"]


async def test_max_tokens_splits_the_chunk(make_parser) -> None:  # type: ignore[no-untyped-def]
    def answer(texts: list[str], structured: bool) -> types.GenerateContentResponse:
        if structured and len(texts) > 3:
            return response(
                '{"pages": [{"page_number": 1, "markdown": "# P',
                finish=types.FinishReason.MAX_TOKENS,
            )
        return faithful(texts, structured)

    models = PdfModels(answer)
    result = await make_parser(models).parse(make_pdf(*PAGES[:10]))

    sizes = [len(c["texts"]) for c in models.calls]
    assert sizes[0] == 10
    assert max(sizes[1:]) <= 5
    assert sum(len(c["texts"]) for c in models.calls if len(c["texts"]) <= 3) == 10
    assert result.pages == [f"# {p}" for p in PAGES[:10]]
    assert result.warnings == []


async def test_single_page_truncation_keeps_the_text(make_parser) -> None:  # type: ignore[no-untyped-def]
    def answer(texts: list[str], structured: bool) -> types.GenerateContentResponse:
        if structured:
            return response("{", finish=types.FinishReason.MAX_TOKENS)
        if texts == ["P2"]:
            return response("# P2 (cut", finish=types.FinishReason.MAX_TOKENS)
        return faithful(texts, structured)

    result = await make_parser(PdfModels(answer)).parse(make_pdf("P1", "P2"))
    assert result.pages == ["# P1", "# P2 (cut"]
    assert result.warnings == ["page_truncated:[2]"]


async def test_blocked_pages_are_empty_with_warnings(make_parser) -> None:  # type: ignore[no-untyped-def]
    def answer(texts: list[str], structured: bool) -> types.GenerateContentResponse:
        if structured and ("P3" in texts or "P4" in texts):
            return response("", finish=types.FinishReason.SAFETY)
        if texts == ["P3"]:
            return response("", finish=types.FinishReason.SAFETY)
        if texts == ["P4"]:
            return response("", finish=types.FinishReason.RECITATION)
        return faithful(texts, structured)

    result = await make_parser(PdfModels(answer)).parse(make_pdf(*PAGES[:5]))
    assert result.pages == ["# P1", "# P2", "", "", "# P5"]
    assert result.warnings == ["page_blocked:[3]", "page_recitation:[4]"]


async def test_every_page_blocked_fails_the_document(make_parser) -> None:  # type: ignore[no-untyped-def]
    models = PdfModels(
        lambda texts, structured: response("", finish=types.FinishReason.PROHIBITED_CONTENT)
    )
    with pytest.raises(LlmBlockedError) as info:
        await make_parser(models).parse(make_pdf("P1", "P2"))
    assert info.value.code == "llm_blocked"
    assert len(models.calls) == 3  # the chunk, then each page


async def test_oversized_chunks_are_halved_and_calls_cover_every_page(make_parser) -> None:  # type: ignore[no-untyped-def]
    pdf = make_pdf(*PAGES[:10])
    three = len(plan_chunks(make_pdf(*PAGES[:3]), 3, 10**9, 100)["chunks"][0][2])
    models = PdfModels(faithful)
    result = await make_parser(models, gemini_max_inline_bytes=three + 50).parse(pdf)
    assert max(len(c["texts"]) for c in models.calls) <= 3
    assert sorted(t for c in models.calls for t in c["texts"]) == sorted(PAGES[:10])
    assert result.pages == [f"# {p}" for p in PAGES[:10]]


def test_plan_chunks_halving_and_page_too_large() -> None:
    pdf = make_pdf(*PAGES[:10])
    whole = plan_chunks(pdf, 10, 10**9, 100)
    assert [(f, last) for f, last, _ in whole["chunks"]] == [(1, 10)]
    one = len(plan_chunks(make_pdf("P1"), 1, 10**9, 100)["chunks"][0][2])
    halved = plan_chunks(pdf, 10, one * 4, 100)
    ranges = [(f, last) for f, last, _ in halved["chunks"]]
    assert ranges[0][0] == 1
    assert ranges[-1][1] == 10
    assert all(b[0] == a[1] + 1 for a, b in itertools.pairwise(ranges))
    assert all(len(data) <= one * 4 for _f, _l, data in halved["chunks"])
    with pytest.raises(ParseFailure) as info:
        plan_chunks(pdf, 10, 100, 100)
    assert info.value.code == "page_too_large"
    with pytest.raises(ParseFailure) as info:
        plan_chunks(pdf, 10, 10**9, 5)
    assert info.value.code == "too_many_pages"


def test_parse_chunk_json_validation() -> None:
    assert parse_chunk_json('{"pages":[{"page_number":1,"markdown":" a "}]}', 1) == ["a"]
    for bad in ("not json", '{"pages": [{"page_number": 2, "markdown": "x"}]}', '{"x": 1}'):
        with pytest.raises(Exception, match=r"unparseable|expected"):
            parse_chunk_json(bad, 1)
    assert strip_fence("```markdown\n# A\n```") == "# A"
    assert strip_fence("# A") == "# A"


async def test_encrypted_pdf_is_rejected_before_any_call(make_parser) -> None:  # type: ignore[no-untyped-def]
    pdf = ENCRYPTED_SAMPLE.read_bytes()
    models = PdfModels(faithful)
    with pytest.raises(ParseFailure) as info:
        await make_parser(models).parse(pdf)
    assert info.value.code == "encrypted_pdf"
    assert models.calls == []


async def test_lane_end_to_end_upload_to_summarizing(
    redis_client: Redis,
    make_settings: Callable[..., Settings],
    sandbox: Sandbox,
    key_prefix: str,
    tmp_path: Any,
) -> None:
    from app.domain.enums import Lane
    from app.infra.redis.streams import ensure_groups
    from app.infra.storage.local import LocalStorage
    from app.pipeline.store import PipelineStore
    from app.repository import Repository
    from app.worker.handlers import ParseHandler
    from app.worker.runner import LaneRunner
    from tests.helpers import files_part, running_app

    settings = make_settings(
        gemini_api_key="k", gemini_rpm=10_000, local_storage_dir=tmp_path / "o"
    )
    async with running_app(make_settings, gemini_api_key="k", local_storage_dir=tmp_path / "o") as (
        _a,
        api,
    ):
        parsers = (await api.get("/api/v1/parsers")).json()["parsers"]
        assert parsers[1]["available"] is True
        up = await api.post(
            "/api/v1/documents",
            data={"parser": "gemini"},
            files=files_part(("a.pdf", make_pdf(*PAGES[:12]))),
        )
        assert up.status_code == 202, up.text
        doc_id = up.json()["documents"][0]["id"]

    scripts = ScriptRegistry(redis_client)
    await scripts.load_all()
    store = PipelineStore(redis_client, scripts, settings)
    await ensure_groups(redis_client, store.keys)
    client = make_client(settings, scripts, PdfModels(faithful), sleep=RecordingSleep())  # type: ignore[arg-type]
    parser = GeminiParser(sandbox, client, settings)
    runner = LaneRunner(
        lane=Lane.PARSE_GEMINI,
        handler=ParseHandler(
            Lane.PARSE_GEMINI,
            parser,
            store,
            LocalStorage(tmp_path / "o"),
            settings.max_result_bytes,
        ),
        store=store,
        repo=Repository(redis_client, scripts, settings),
        redis=redis_client,
        consumer="w1",
        concurrency=1,
        deadline_seconds=60,
        sandbox_kills_before_fail=2,
    )
    stream = store.keys.stream(Lane.PARSE_GEMINI)
    ((_s, messages),) = await redis_client.xreadgroup("workers", "w1", {stream: ">"}, count=1)
    message_id, fields = messages[0]
    runner._spawn(message_id, fields)
    await runner.drain(30)

    doc = await redis_client.hgetall(f"{key_prefix}doc:{doc_id}")
    assert doc["status"] == "summarizing", doc
    assert doc["page_count"] == "12"
    assert doc["content_format"] == "markdown"
    assert doc["parser_version"] == "gemini/gemini-3.5-flash-lite/parse/v1"
    assert await redis_client.hget(f"{key_prefix}doc:{doc_id}:pages", "12") == "# P12"
    assert await redis_client.xlen(f"{key_prefix}stream:summarize") == 1
