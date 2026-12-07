"""Admin endpoints (docs/03): queues, dead letters, replay."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from redis.asyncio import Redis

from app.config import Settings
from tests.helpers import files_part, make_pdf, running_app

pytestmark = pytest.mark.redis


async def _dead_letter(redis: Redis, prefix: str, doc_id: str, lane: str, code: str) -> str:
    return str(
        await redis.xadd(
            f"{prefix}stream:dead",
            {
                "doc_id": doc_id,
                "batch_id": "b",
                "lane": lane,
                "error_code": code,
                "error_message": "m",
                "deliveries": "3",
                "failed_at": "2026-12-07T00:00:00.000Z",
                "source_stream": "s",
                "source_id": "1-0",
            },
        )
    )


async def test_admin_scope_required(
    redis_client: Redis, make_settings: Callable[..., Settings], api_keys: dict[str, str]
) -> None:
    async with running_app(make_settings, auth_disabled=False) as (_app, client):
        user = {"Authorization": f"Bearer {api_keys['user']}"}
        admin = {"Authorization": f"Bearer {api_keys['admin']}"}
        assert (await client.get("/api/v1/admin/queues", headers=user)).status_code == 403
        assert (await client.get("/api/v1/admin/queues", headers=admin)).status_code == 200


async def test_queues_report_lanes(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    async with running_app(make_settings) as (_app, client):
        await client.post(
            "/api/v1/documents", data={"parser": "pypdf"}, files=files_part(("a.pdf", make_pdf()))
        )
        await redis_client.xreadgroup(
            "workers", "w1", {f"{key_prefix}stream:parse:pypdf": ">"}, count=1
        )
        body = (await client.get("/api/v1/admin/queues")).json()
    lanes = {lane["lane"]: lane for lane in body["lanes"]}
    pypdf = lanes["parse_pypdf"]
    assert (pypdf["length"], pypdf["pending"], pypdf["lag"]) == (1, 1, 0)
    assert pypdf["oldest_pending_idle_ms"] is not None
    assert [c["name"] for c in pypdf["consumers"]] == ["w1"]
    assert lanes["summarize"]["length"] == 0
    assert body["dead_letter"] == 0


async def test_dead_letter_listing_filter_and_pagination(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    ids = [
        await _dead_letter(redis_client, key_prefix, f"d{i}", lane, "x")
        for i, lane in enumerate(["parse_pypdf", "summarize", "parse_pypdf", "parse_pypdf"])
    ]
    async with running_app(make_settings) as (_app, client):
        page1 = (await client.get("/api/v1/admin/dead-letters?limit=2")).json()
        assert [i["id"] for i in page1["items"]] == [ids[3], ids[2]]
        page2 = (
            await client.get(f"/api/v1/admin/dead-letters?limit=2&cursor={page1['next_cursor']}")
        ).json()
        assert [i["id"] for i in page2["items"]] == [ids[1], ids[0]]
        assert page2["next_cursor"] is None

        summ = (await client.get("/api/v1/admin/dead-letters?lane=summarize")).json()
        assert [i["doc_id"] for i in summ["items"]] == ["d1"]
        assert summ["items"][0]["deliveries"] == 3

        bad = await client.get("/api/v1/admin/dead-letters?cursor=nope")
        assert bad.status_code == 400


async def test_replay_parse_failure(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    p = key_prefix
    async with running_app(make_settings) as (_app, client):
        up = await client.post(
            "/api/v1/documents", data={"parser": "pypdf"}, files=files_part(("a.pdf", make_pdf()))
        )
        doc_id = up.json()["documents"][0]["id"]
        batch_id = up.json()["batch_id"]
        await redis_client.hset(
            f"{p}doc:{doc_id}",
            mapping={"status": "failed", "error_code": "invalid_pdf", "error_message": "x"},
        )
        entry = await _dead_letter(redis_client, p, doc_id, "parse_pypdf", "invalid_pdf")
        jobs_before = await redis_client.xlen(f"{p}stream:parse:pypdf")

        resp = await client.post(f"/api/v1/admin/dead-letters/{entry}/replay")
        assert resp.status_code == 202, resp.text
        assert resp.json() == {
            "entry_id": entry,
            "doc_id": doc_id,
            "lane": "parse_pypdf",
            "status": "queued",
        }
        doc = await redis_client.hgetall(f"{p}doc:{doc_id}")
        assert doc["status"] == "queued"
        assert "error_code" not in doc
        assert await redis_client.xlen(f"{p}stream:parse:pypdf") == jobs_before + 1
        assert await redis_client.xlen(f"{p}stream:dead") == 0
        events = await redis_client.xrange(f"{p}events:batch:{batch_id}")
        assert events[-1][1]["status"] == "queued"

        again = await client.post(f"/api/v1/admin/dead-letters/{entry}/replay")
        assert again.status_code == 404


async def test_replay_summary_exhaustion_and_refusals(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    p = key_prefix
    async with running_app(make_settings) as (_app, client):
        up = await client.post(
            "/api/v1/documents", data={"parser": "pypdf"}, files=files_part(("a.pdf", make_pdf()))
        )
        doc_id = up.json()["documents"][0]["id"]
        await redis_client.hset(
            f"{p}doc:{doc_id}",
            mapping={"status": "completed", "page_count": "1", "summary_error": "llm_unavailable"},
        )
        entry = await _dead_letter(redis_client, p, doc_id, "summarize", "llm_unavailable")

        await redis_client.set(f"{p}lease:{doc_id}", "w|1")
        busy = await client.post(f"/api/v1/admin/dead-letters/{entry}/replay")
        assert busy.status_code == 409
        await redis_client.delete(f"{p}lease:{doc_id}")

        ok = await client.post(f"/api/v1/admin/dead-letters/{entry}/replay")
        assert ok.json()["lane"] == "summarize"
        assert ok.json()["status"] == "summarizing"
        doc = await redis_client.hgetall(f"{p}doc:{doc_id}")
        assert doc["status"] == "summarizing"
        assert "summary_error" not in doc

        orphan = await _dead_letter(redis_client, p, "no-such-doc", "parse_pypdf", "x")
        assert (await client.post(f"/api/v1/admin/dead-letters/{orphan}/replay")).status_code == 409
        schema = str(
            await redis_client.xadd(f"{p}stream:dead", {"error_code": "unsupported_schema"})
        )
        assert (await client.post(f"/api/v1/admin/dead-letters/{schema}/replay")).status_code == 409
        assert (await client.post("/api/v1/admin/dead-letters/1-1/replay")).status_code == 404
        assert (await client.post("/api/v1/admin/dead-letters/bad/replay")).status_code == 404
