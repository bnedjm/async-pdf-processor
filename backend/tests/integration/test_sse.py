"""SSE: GET /api/v1/batches/{id}/events against a real uvicorn server (docs/03, ADR-0008;
M7 exit criteria)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis

from app.config import Settings
from app.domain.enums import Lane
from app.infra.redis.keys import CONSUMER_GROUP
from app.pipeline.jobs import JobMessage
from app.pipeline.store import PipelineStore
from tests.helpers import files_part, live_server, make_pdf

pytestmark = pytest.mark.redis


@dataclass
class Event:
    event: str | None = None
    id: str | None = None
    data: Any = None
    comment: str | None = None


async def read_events(response: httpx.Response) -> AsyncIterator[Event]:
    current = Event()
    async for line in response.aiter_lines():
        if line == "":
            if current.event or current.comment:
                yield current
            current = Event()
        elif line.startswith(":"):
            yield Event(comment=line[1:].strip())
        elif line.startswith("id: "):
            current.id = line[4:]
        elif line.startswith("event: "):
            current.event = line[7:]
        elif line.startswith("data: "):
            current.data = json.loads(line[6:])


class Pipeline:
    """Moves a document through the real Lua scripts, step by step."""

    def __init__(self, app: FastAPI) -> None:
        s = app.state.services
        self.store = PipelineStore(s.redis, s.scripts, s.settings)
        self.redis: Redis = s.redis

    async def _job(self, lane: Lane) -> JobMessage:
        ((_stream, messages),) = await self.redis.xreadgroup(
            CONSUMER_GROUP, "t", {self.store.keys.stream(lane): ">"}, count=1
        )
        message_id, fields = messages[0]
        return JobMessage.parse(message_id, lane, fields)

    async def parse(self) -> None:
        job = await self._job(Lane.PARSE_PYPDF)
        acquired = await self.store.acquire(job, "t", 1)
        assert acquired.token is not None
        assert await self.store.commit_parse(
            job, acquired.token, pages=["x"], warnings=[], parser_version="t", result_bytes=1
        )

    async def summarize(self) -> None:
        job = await self._job(Lane.SUMMARIZE)
        acquired = await self.store.acquire(job, "t", 1)
        assert acquired.token is not None
        assert await self.store.commit_summary(
            job, acquired.token, summary="s", summary_error=None, model=None, prompt_version=None
        )


async def upload(client: httpx.AsyncClient, *names: str) -> dict[str, Any]:
    files = files_part(*((n, make_pdf(n)) for n in names or ("a.pdf",)))
    resp = await client.post("/api/v1/documents", data={"parser": "pypdf"}, files=files)
    assert resp.status_code == 202, resp.text
    body: dict[str, Any] = resp.json()
    return body


async def next_event(events: AsyncIterator[Event], *, skip_comments: bool = True) -> Event:
    """The stream's own read timeout bounds the wait (no wait_for: cancelling anext()
    would break the generator)."""
    while True:
        event = await anext(events)
        if event.comment is None or not skip_comments:
            return event


async def test_snapshot_then_events_then_complete(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with (
        live_server(make_settings) as (app, base),
        httpx.AsyncClient(base_url=base) as client,
    ):
        batch = await upload(client)
        pipeline = Pipeline(app)
        url = f"/api/v1/batches/{batch['batch_id']}/events"
        async with client.stream("GET", url, timeout=20) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-accel-buffering"] == "no"
            events = read_events(response)

            snapshot = await next_event(events)
            assert snapshot.event == "snapshot"
            assert snapshot.data["documents"][0]["status"] == "queued"
            assert snapshot.id == snapshot.data["last_event_id"]

            await pipeline.parse()
            parsing = await next_event(events)
            summarizing = await next_event(events)
            assert [parsing.data["status"], summarizing.data["status"]] == [
                "parsing",
                "summarizing",
            ]
            assert parsing.data["id"] == batch["documents"][0]["id"]
            assert summarizing.data["page_count"] == 1
            await pipeline.summarize()
            rest = [e async for e in events if e.comment is None]

        completed = [e for e in rest if e.event == "document"]
        assert completed[-1].data["status"] == "completed"
        assert rest[-1].event == "complete"
        assert rest[-1].data["status"] == "completed"
        assert rest[-1].data["documents"][0]["summary"] == "s"


async def test_resume_after_disconnect_has_no_gaps(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    async with (
        live_server(make_settings) as (app, base),
        httpx.AsyncClient(base_url=base) as client,
    ):
        batch = await upload(client)
        pipeline = Pipeline(app)
        url = f"/api/v1/batches/{batch['batch_id']}/events"
        async with client.stream("GET", url, timeout=20) as response:
            events = read_events(response)
            snapshot = await next_event(events)
            await pipeline.parse()
            first = await next_event(events)
            assert first.data["status"] == "parsing"
        # Disconnected. Meanwhile the document moves on.
        await asyncio.sleep(0.2)
        await pipeline.summarize()

        async with client.stream(
            "GET", url, headers={"Last-Event-ID": first.id or ""}, timeout=20
        ) as response:
            replayed = [e async for e in read_events(response) if e.comment is None]

    assert replayed[0].event == "document"  # no snapshot: the history is intact
    stream = await redis_client.xrange(f"{key_prefix}events:batch:{batch['batch_id']}")
    after = [entry_id for entry_id, _f in stream if entry_id > (first.id or "")]
    assert [e.id for e in replayed if e.event == "document"] == after  # every event, in order
    assert replayed[-1].event == "complete"
    assert snapshot.id is not None


async def test_resume_from_trimmed_history_sends_a_snapshot_first(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    async with (
        live_server(make_settings) as (app, base),
        httpx.AsyncClient(base_url=base) as client,
    ):
        batch = await upload(client)
        key = f"{key_prefix}events:batch:{batch['batch_id']}"
        old_id = (await redis_client.xrange(key))[0][0]
        await Pipeline(app).parse()
        await redis_client.xtrim(key, maxlen=1, approximate=False)  # history lost
        url = f"/api/v1/batches/{batch['batch_id']}/events?last_event_id={old_id}"
        async with client.stream("GET", url, timeout=20) as response:
            first = await next_event(read_events(response))
    assert first.event == "snapshot"
    assert first.data["documents"][0]["status"] == "summarizing"


async def test_resume_when_already_finished_completes_at_once(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with (
        live_server(make_settings) as (app, base),
        httpx.AsyncClient(base_url=base) as client,
    ):
        batch = await upload(client)
        pipeline = Pipeline(app)
        await pipeline.parse()
        await pipeline.summarize()
        last = (await client.get(f"/api/v1/batches/{batch['batch_id']}")).json()["last_event_id"]
        url = f"/api/v1/batches/{batch['batch_id']}/events"
        async with client.stream("GET", url, headers={"Last-Event-ID": last}, timeout=20) as r:
            events = [e async for e in read_events(r) if e.comment is None]
    assert [e.event for e in events] == ["complete"]


async def test_pings_and_deleted_batch(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with (
        live_server(make_settings, sse_ping_seconds=1) as (_app, base),
        httpx.AsyncClient(base_url=base) as client,
    ):
        batch = await upload(client)
        url = f"/api/v1/batches/{batch['batch_id']}/events"
        async with client.stream("GET", url, timeout=20) as response:
            events = read_events(response)
            assert (await next_event(events)).event == "snapshot"
            ping = await next_event(events, skip_comments=False)
            assert ping.comment == "ping"
            assert (await client.delete(f"/api/v1/batches/{batch['batch_id']}")).status_code == 204
            tail = [e async for e in events if e.comment is None]
    assert tail[-1].event == "deleted"


async def test_connection_cap_and_ownership(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with (
        live_server(make_settings, sse_max_connections=1) as (_app, base),
        httpx.AsyncClient(base_url=base) as client,
    ):
        batch = await upload(client)
        url = f"/api/v1/batches/{batch['batch_id']}/events"
        async with client.stream("GET", url, timeout=20) as first:
            # Keep a reference: a garbage-collected reader closes the stream (and the
            # server then frees the slot at once).
            first_events = read_events(first)
            assert (await next_event(first_events)).event == "snapshot"
            second = await client.get(url)
            assert second.status_code == 503
            assert second.json()["code"] == "sse_capacity"
            assert "retry-after" in second.headers
        await asyncio.sleep(0.3)  # the first stream is closed: capacity is free again
        missing = await client.get("/api/v1/batches/01938f5e-6a1c-7000-8000-000000000000/events")
        assert missing.status_code == 404
        async with client.stream("GET", url, timeout=20) as again:
            assert again.status_code == 200
