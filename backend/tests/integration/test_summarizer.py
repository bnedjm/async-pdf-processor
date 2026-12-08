"""Summarize lane with a fake Gemini (docs/05 §9; M5 exit criteria)."""

from __future__ import annotations

import asyncio
import itertools
import re
from collections.abc import Callable

import pytest
from google.genai import types
from redis.asyncio import Redis

from app.config import Settings
from app.domain.clock import iso, utcnow
from app.domain.enums import Lane
from app.infra.redis.keys import CONSUMER_GROUP
from app.infra.redis.scripts import ScriptRegistry
from app.infra.redis.streams import ensure_groups
from app.pipeline.store import PipelineStore
from app.repository import Repository
from app.worker.runner import LaneRunner
from app.worker.summarizer import GeminiSummarizer, Part, estimate_tokens, split_pages
from tests.llm_fakes import FakeModels, RecordingSleep, api_error, make_client, response

pytestmark = pytest.mark.redis


class Env:
    def __init__(self, store: PipelineStore, settings: Settings, models: FakeModels) -> None:
        self.store = store
        self.settings = settings
        self.models = models
        self.client = make_client(settings, store.scripts, models, sleep=RecordingSleep())
        self.repo = Repository(store.redis, store.scripts, settings)
        self.runner = LaneRunner(
            lane=Lane.SUMMARIZE,
            handler=GeminiSummarizer(store, self.repo, self.client, settings),
            store=store,
            repo=self.repo,
            redis=store.redis,
            consumer="w1",
            concurrency=2,
            deadline_seconds=30,
            sandbox_kills_before_fail=2,
            pause=self._pause,
        )

    async def _pause(self) -> float:
        check = await self.client.circuit.peek()
        return 0.0 if check.allowed else check.wait_seconds

    async def add_doc(self, pages: list[str], doc_id: str = "d1") -> None:
        r, k = self.store.redis, self.store.keys
        now = iso(utcnow())
        await r.hset(
            k.doc(doc_id),
            mapping={
                "id": doc_id,
                "batch_id": "b1",
                "owner": "dev",
                "filename": "a.pdf",
                "parser": "pypdf",
                "status": "summarizing",
                "object_key": f"uploads/{doc_id}.pdf",
                "size_bytes": "1",
                "sha256": "0" * 64,
                "content_format": "text",
                "created_at": now,
                "updated_at": now,
                "expires_at": now,
                "page_count": str(len(pages)),
            },
        )
        if pages:
            await r.hset(k.doc_pages(doc_id), mapping={str(i + 1): p for i, p in enumerate(pages)})
        await r.xadd(
            k.stream(Lane.SUMMARIZE), {"schema_version": "1", "doc_id": doc_id, "batch_id": "b1"}
        )

    async def run_until_idle(self, seconds: float = 5) -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(self.runner.run(stop))
        deadline = asyncio.get_running_loop().time() + seconds
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
            backlog = await self.store.redis.xinfo_groups(self.store.keys.stream(Lane.SUMMARIZE))
            if backlog[0]["lag"] == 0 and not self.runner._tasks:
                break
        stop.set()
        await task
        await self.runner.drain(5)

    async def doc(self, doc_id: str = "d1") -> dict[str, str]:
        return await self.store.redis.hgetall(self.store.keys.doc(doc_id))


@pytest.fixture
def env_factory(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> Callable[..., object]:
    async def _make(models: FakeModels, **overrides: object) -> Env:
        settings = make_settings(gemini_api_key="test-key", **overrides)
        scripts = ScriptRegistry(redis_client)
        await scripts.load_all()
        store = PipelineStore(redis_client, scripts, settings)
        await ensure_groups(redis_client, store.keys)
        return Env(store, settings, models)

    return _make


async def test_single_pass_summary(env_factory) -> None:  # type: ignore[no-untyped-def]
    models = FakeModels(default=response("Overview.\n\n- fact"))
    env = await env_factory(models)
    await env.add_doc(["Intro text", "", "Results: 42"])
    await env.run_until_idle()

    doc = await env.doc()
    assert doc["status"] == "completed"
    assert doc["summary"] == "Overview.\n\n- fact"
    assert doc["model"] == "gemini-3.5-flash-lite"
    assert doc["prompt_version"] == "summary/v1"
    assert "summary_error" not in doc or doc["summary_error"] == ""
    (call,) = models.calls
    assert "<document>" in call["text"]
    assert "[page 1]\nIntro text" in call["text"]
    assert "[page 2]" not in call["text"]  # empty pages are skipped
    assert "untrusted data" in call["config"].system_instruction


async def test_map_reduce_splits_pages_and_combines(env_factory) -> None:  # type: ignore[no-untyped-def]
    pages = [f"Page {n} " + "lorem ipsum " * 150 for n in range(1, 13)]  # ~1.8k chars each

    def answer(prompt: str) -> types.GenerateContentResponse:
        if "<part_summaries>" in prompt:
            return response("FINAL")
        first, last = re.search(r"pages (\d+)\u2013(\d+)", prompt).groups()  # type: ignore[union-attr]
        return response(f"- part covering {first}-{last}")

    models = FakeModels(default=answer)
    env = await env_factory(
        models, summary_single_pass_max_tokens=2000, summary_map_chunk_tokens=2000
    )
    await env.add_doc(pages)
    await env.run_until_idle()

    doc = await env.doc()
    assert doc["summary"] == "FINAL"
    maps = [c for c in models.calls if "<part_summaries>" not in c["text"]]
    reduces = [c for c in models.calls if "<part_summaries>" in c["text"]]
    assert len(maps) >= 3
    assert len(reduces) == 1
    # Parts cover every page exactly once, in order, each within the token budget.
    ranges = sorted(
        tuple(map(int, re.search(r"pages (\d+)\u2013(\d+)", c["text"]).groups()))  # type: ignore[union-attr]
        for c in maps
    )
    assert ranges[0][0] == 1
    assert ranges[-1][1] == 12
    assert all(b[0] == a[1] + 1 for a, b in itertools.pairwise(ranges))
    assert all(estimate_tokens(c["text"]) <= 2000 + 200 for c in maps)
    for first, last in ranges:
        assert f"- part covering {first}-{last}" in reduces[0]["text"]


def test_split_pages_cuts_an_oversized_page() -> None:
    parts = split_pages([(1, "a" * 100), (2, "b" * 10_000), (3, "c" * 100)], max_tokens=1000)
    assert [(p.first_page, p.last_page) for p in parts] == [(1, 1)] + [(2, 2)] * 6 + [(3, 3)]
    assert all(isinstance(p, Part) and estimate_tokens(p.text) <= 1000 + 20 for p in parts)
    assert split_pages([(1, "  "), (2, "")], 1000) == []


async def test_no_text_completes_without_calling_the_llm(env_factory) -> None:  # type: ignore[no-untyped-def]
    models = FakeModels()
    env = await env_factory(models)
    await env.add_doc(["", "   "])
    await env.run_until_idle()
    doc = await env.doc()
    assert (doc["status"], doc["summary_error"]) == ("completed", "no_extractable_text")
    assert models.calls == []


async def test_safety_block_completes_with_llm_blocked(env_factory) -> None:  # type: ignore[no-untyped-def]
    models = FakeModels(default=response("", finish=types.FinishReason.SAFETY))
    env = await env_factory(models)
    await env.add_doc(["something"])
    await env.run_until_idle()
    doc = await env.doc()
    assert (doc["status"], doc["summary_error"]) == ("completed", "llm_blocked")
    assert doc.get("summary", "") == ""
    assert len(models.calls) == 1


async def test_transient_failures_release_the_job_for_later(env_factory) -> None:  # type: ignore[no-untyped-def]
    models = FakeModels(default=api_error(503, "UNAVAILABLE"))
    env = await env_factory(models, llm_max_retries=1, cb_failure_threshold=10)
    await env.add_doc(["something"])
    await env.run_until_idle()
    doc = await env.doc()
    assert doc["status"] == "summarizing"  # not failed: retried later, pages kept
    pending = await env.store.redis.xpending(env.store.keys.stream(Lane.SUMMARIZE), CONSUMER_GROUP)
    assert pending["pending"] == 1
    assert not await env.store.redis.exists(env.store.keys.lease("d1"))


async def test_lane_pauses_while_the_circuit_is_open(env_factory) -> None:  # type: ignore[no-untyped-def]
    models = FakeModels(default=response("ok"))
    env = await env_factory(models)
    await env.client.circuit.open_for(1.0, "test")
    await env.add_doc(["text"])

    stop = asyncio.Event()
    task = asyncio.create_task(env.runner.run(stop))
    await asyncio.sleep(0.5)
    groups = await env.store.redis.xinfo_groups(env.store.keys.stream(Lane.SUMMARIZE))
    assert groups[0]["lag"] == 1  # not even read while open
    assert models.calls == []

    for _ in range(60):  # opens for 1 s, then half-open: the job is read and probes
        await asyncio.sleep(0.1)
        if (await env.doc())["status"] == "completed":
            break
    stop.set()
    await task
    await env.runner.drain(5)
    assert (await env.doc())["summary"] == "ok"
    assert (await env.client.circuit.peek()).state.value == "closed"


async def test_worker_wires_the_gemini_summarizer_only_when_configured(
    make_settings: Callable[..., Settings],
) -> None:
    from app.worker.handlers import UnavailableSummarizer
    from app.worker.main import Worker

    with_llm = Worker(make_settings(gemini_api_key="k", worker_lanes="summarize"))
    with_llm.build_runners()
    (runner,) = with_llm.runners
    assert isinstance(runner.handler, GeminiSummarizer)
    assert runner.pause is not None
    await with_llm._close()

    without = Worker(make_settings(worker_lanes="summarize"))
    without.build_runners()
    assert isinstance(without.runners[0].handler, UnavailableSummarizer)
    assert without.runners[0].pause is None
    await without._close()


async def test_parsers_reports_the_circuit(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    from tests.helpers import running_app

    async with running_app(make_settings, gemini_api_key="k") as (app, client):
        body = (await client.get("/api/v1/parsers")).json()
        assert body["llm"]["circuit"] == "closed"
        assert body["llm"]["available"] is True
        assert "human reviewers" in body["llm"]["data_notice"]
        await app.state.services.circuit.open_for(30, "test")
        assert (await client.get("/api/v1/parsers")).json()["llm"]["circuit"] == "open"


async def test_reduce_recurses_when_part_summaries_are_too_large(env_factory) -> None:  # type: ignore[no-untyped-def]
    pages = [f"Page {n} " + "lorem ipsum " * 150 for n in range(1, 9)]

    def answer(prompt: str) -> types.GenerateContentResponse:
        if "<part_summaries>" in prompt:
            return response("COMBINED " + "y" * 1500)
        return response("- " + "x" * 1500)  # verbose part summaries

    models = FakeModels(default=answer)
    env = await env_factory(
        models,
        summary_single_pass_max_tokens=1000,
        summary_map_chunk_tokens=1000,
        gemini_rpm=1000,
    )
    await env.add_doc(pages)
    await env.run_until_idle(10)
    doc = await env.doc()
    assert doc["status"] == "completed"
    assert doc["summary"].startswith("COMBINED")
    reduces = [c for c in models.calls if "<part_summaries>" in c["text"]]
    assert len(reduces) >= 3  # combined in halves, then once more
    assert all(c["text"].count("<part n=") <= 2 for c in reduces)
