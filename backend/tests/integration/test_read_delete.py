"""Read, list and delete endpoints against real Redis 7 + local storage (docs/03)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from redis.asyncio import Redis

from app.config import Settings
from app.observability.context import get_log_context
from tests.helpers import files_part, make_pdf, running_app

pytestmark = pytest.mark.redis


async def _upload(client: httpx.AsyncClient, n: int = 1, **headers: str) -> dict[str, Any]:
    resp = await client.post(
        "/api/v1/documents",
        data={"parser": "pypdf"},
        files=files_part(*[(f"doc{i}.pdf", make_pdf(f"text {i}")) for i in range(n)]),
        headers=headers,
    )
    assert resp.status_code == 202, resp.text
    result: dict[str, Any] = resp.json()
    return result


async def _simulate_parsed(redis: Redis, prefix: str, doc_id: str, pages: list[str]) -> None:
    """What the M3 worker will do: store pages and move the status on."""
    await redis.hset(
        f"{prefix}doc:{doc_id}:pages", mapping={str(i + 1): p for i, p in enumerate(pages)}
    )
    await redis.hset(
        f"{prefix}doc:{doc_id}",
        mapping={
            "page_count": str(len(pages)),
            "status": "completed",
            "summary": "**Summary.**",
            "updated_at": "2026-12-07T15:00:00.000Z",
        },
    )


async def test_get_document_etag_and_ownership(
    redis_client: Redis, make_settings: Callable[..., Settings], api_keys: dict[str, str]
) -> None:
    alice = {"Authorization": f"Bearer {api_keys['user']}"}
    ops = {"Authorization": f"Bearer {api_keys['admin']}"}
    async with running_app(make_settings, auth_disabled=False) as (_app, client):
        up = await _upload(client, **alice)
        doc_id = up["documents"][0]["id"]

        resp = await client.get(f"/api/v1/documents/{doc_id}", headers=alice)
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "queued"
        assert body["summary"] is None
        assert body["links"]["pages"] == f"/api/v1/documents/{doc_id}/pages"
        etag = resp.headers["etag"]

        cached = await client.get(
            f"/api/v1/documents/{doc_id}", headers={**alice, "If-None-Match": etag}
        )
        assert cached.status_code == 304

        other = await client.get(f"/api/v1/documents/{doc_id}", headers=ops)
        assert other.status_code == 404
        assert other.json()["code"] == "document_not_found"

        assert (await client.get("/api/v1/documents/not-a-uuid", headers=alice)).status_code == 404


async def test_pages_and_content(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    async with running_app(make_settings) as (_app, client):
        doc_id = (await _upload(client))["documents"][0]["id"]

        early = await client.get(f"/api/v1/documents/{doc_id}/pages")
        assert early.status_code == 200
        assert early.json()["pages"] == []
        assert early.headers["x-document-status"] == "queued"
        assert (await client.get(f"/api/v1/documents/{doc_id}/content")).status_code == 409

        before = (await client.get(f"/api/v1/documents/{doc_id}")).headers["etag"]
        await _simulate_parsed(redis_client, key_prefix, doc_id, ["p1", "p2", "p3"])
        after = await client.get(f"/api/v1/documents/{doc_id}", headers={"If-None-Match": before})
        assert after.status_code == 200  # state changed -> new ETag
        assert after.json()["summary"] == "**Summary.**"

        page = await client.get(f"/api/v1/documents/{doc_id}/pages?offset=1&limit=5")
        assert [p["page_number"] for p in page.json()["pages"]] == [2, 3]
        assert page.json()["page_count"] == 3
        assert (await client.get(f"/api/v1/documents/{doc_id}/pages?limit=101")).status_code == 422

        content = await client.get(f"/api/v1/documents/{doc_id}/content")
        assert content.status_code == 200
        assert content.headers["content-type"].startswith("text/plain")
        assert content.text == "p1\n\n---\n<!-- page 2 -->\n\np2\n\n---\n<!-- page 3 -->\n\np3"
        assert 'filename="doc0.txt"' in content.headers["content-disposition"]


async def test_batch_get_and_list_pagination(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    async with running_app(make_settings, api_uploads_per_minute=100) as (_app, client):
        created = [(await _upload(client, n=2))["batch_id"] for _ in range(5)]

        batch = await client.get(f"/api/v1/batches/{created[0]}")
        assert batch.status_code == 200
        body = batch.json()
        assert body["status"] == "queued"
        assert body["counts"]["queued"] == 2
        assert body["document_count"] == 2
        assert body["last_event_id"]
        assert len(body["documents"]) == 2

        seen: list[str] = []
        cursor: str | None = None
        while True:
            params = {"limit": "2", **({"cursor": cursor} if cursor else {})}
            page = (await client.get("/api/v1/batches", params=params)).json()
            seen += [item["batch_id"] for item in page["items"]]
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert seen == list(reversed(created))  # newest first, no gaps or duplicates

        bad = await client.get("/api/v1/batches", params={"cursor": "garbage!"})
        assert bad.status_code == 400
        assert bad.json()["code"] == "malformed_request"


async def test_list_skips_expired_batches(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    async with running_app(make_settings) as (_app, client):
        batch_id = (await _upload(client))["batch_id"]
        await redis_client.delete(f"{key_prefix}batch:{batch_id}")  # simulate TTL expiry
        page = (await client.get("/api/v1/batches")).json()
    assert page["items"] == []
    assert await redis_client.zscore(f"{key_prefix}idx:owner:dev:batches", batch_id) is None


async def test_delete_document_erases_everything(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str, tmp_path: Path
) -> None:
    p = key_prefix
    async with running_app(make_settings) as (_app, client):
        up = await _upload(client, n=2)
        batch_id = up["batch_id"]
        first, second = (d["id"] for d in up["documents"])
        object_key = await redis_client.hget(f"{p}doc:{first}", "object_key")
        await redis_client.set(f"{p}lease:{first}", "worker-x|1")  # simulate in-flight work

        assert (await client.delete(f"/api/v1/documents/{first}")).status_code == 204
        assert not await redis_client.exists(f"{p}doc:{first}", f"{p}lease:{first}")
        assert not (tmp_path / "objects" / str(object_key)).exists()
        assert await redis_client.zscore(f"{p}idx:objects", str(object_key)) is None
        assert await redis_client.zscore(f"{p}idx:inflight", first) is None
        assert await redis_client.lrange(f"{p}batch:{batch_id}:docs", 0, -1) == [second]
        statuses = [
            e[1]["status"] for e in await redis_client.xrange(f"{p}events:batch:{batch_id}")
        ]
        assert statuses[-2:] == ["cancelled", "deleted"]

        assert (await client.delete(f"/api/v1/documents/{first}")).status_code == 204  # idempotent
        assert (await client.get(f"/api/v1/batches/{batch_id}")).json()["document_count"] == 1

        assert (await client.delete(f"/api/v1/documents/{second}")).status_code == 204
        # Last document gone -> the batch disappears too.
        assert (await client.get(f"/api/v1/batches/{batch_id}")).status_code == 404
        assert not await redis_client.exists(f"{p}batch:{batch_id}", f"{p}events:batch:{batch_id}")


async def test_delete_batch_and_deferred_object_delete(
    redis_client: Redis,
    make_settings: Callable[..., Settings],
    key_prefix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = key_prefix
    async with running_app(make_settings) as (app, client):
        up = await _upload(client, n=3)
        keys = [await redis_client.hget(f"{p}doc:{d['id']}", "object_key") for d in up["documents"]]

        async def storage_down(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("storage down")

        monkeypatch.setattr(app.state.services.storage, "delete", storage_down)
        resp = await client.delete(f"/api/v1/batches/{up['batch_id']}")
        assert resp.status_code == 204
        assert (await client.get(f"/api/v1/batches/{up['batch_id']}")).status_code == 404
        assert await redis_client.zscore(f"{p}idx:owner:dev:batches", up["batch_id"]) is None
        # Objects stay indexed so the sweeper deletes them later.
        for key in keys:
            assert await redis_client.zscore(f"{p}idx:objects", str(key)) is not None
        assert (await client.delete(f"/api/v1/batches/{up['batch_id']}")).status_code == 204


async def test_other_principal_cannot_delete_or_list(
    redis_client: Redis, make_settings: Callable[..., Settings], api_keys: dict[str, str]
) -> None:
    alice = {"Authorization": f"Bearer {api_keys['user']}"}
    ops = {"Authorization": f"Bearer {api_keys['admin']}"}
    async with running_app(make_settings, auth_disabled=False) as (_app, client):
        up = await _upload(client, **alice)
        doc_id = up["documents"][0]["id"]
        assert (await client.delete(f"/api/v1/documents/{doc_id}", headers=ops)).status_code == 204
        assert (
            await client.delete(f"/api/v1/batches/{up['batch_id']}", headers=ops)
        ).status_code == 204
        assert (await client.get(f"/api/v1/documents/{doc_id}", headers=alice)).status_code == 200
        assert (await client.get("/api/v1/batches", headers=ops)).json()["items"] == []
        assert len((await client.get("/api/v1/batches", headers=alice)).json()["items"]) == 1


async def test_parsers_endpoint_notices(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with running_app(make_settings) as (_app, client):
        none = (await client.get("/api/v1/parsers")).json()
    assert none["parsers"][1] == {
        "id": "gemini",
        "label": "Gemini gemini-3.5-flash-lite (markdown)",
        "output": "markdown",
        "available": False,
        "reason": "no LLM backend configured",
    }
    assert "nothing is sent" in none["llm"]["data_notice"]

    async with running_app(make_settings, gemini_api_key="k") as (_app, client):
        unpaid = (await client.get("/api/v1/parsers")).json()
    assert unpaid["parsers"][1]["available"] is True
    assert unpaid["parsers"][1]["reason"] is None
    assert unpaid["llm"]["available"] is True  # summaries do use Gemini
    assert "human reviewers" in unpaid["llm"]["data_notice"]

    async with running_app(make_settings, gemini_api_key="k", gemini_billing="paid") as (_a, c):
        paid = (await c.get("/api/v1/parsers")).json()
    assert "not used to improve" in paid["llm"]["data_notice"]


async def test_batch_etag_for_polling(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    async with running_app(make_settings) as (_app, client):
        batch_id = (await _upload(client))["batch_id"]
        first = await client.get(f"/api/v1/batches/{batch_id}")
        etag = first.headers["etag"]
        assert etag.startswith('W/"')
        unchanged = await client.get(f"/api/v1/batches/{batch_id}", headers={"If-None-Match": etag})
        assert unchanged.status_code == 304
        assert unchanged.content == b""
        # A document changes: the ETag changes.
        doc_id = first.json()["documents"][0]["id"]
        await redis_client.hset(
            f"{key_prefix}doc:{doc_id}",
            mapping={"status": "parsing", "updated_at": "2026-12-08T23:00:00.000Z"},
        )
        changed = await client.get(f"/api/v1/batches/{batch_id}", headers={"If-None-Match": etag})
        assert changed.status_code == 200
        assert changed.headers["etag"] != etag


async def test_parsers_exposes_upload_limits(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with running_app(make_settings, max_file_size_mb=7, max_files_per_request=3) as (
        _a,
        client,
    ):
        limits = (await client.get("/api/v1/parsers")).json()["limits"]
    assert limits == {
        "max_file_bytes": 7 * 1024 * 1024,
        "max_files": 3,
        "max_request_bytes": 100 * 1024 * 1024,
        "max_pages": 300,
    }


async def test_upload_and_delete_are_audited(
    redis_client: Redis, make_settings: Callable[..., Settings], api_keys: dict[str, str]
) -> None:
    # docs/08 §2 (Repudiation): who, what, from where, which request; never content.
    records: list[logging.LogRecord] = []
    contexts: list[dict[str, Any]] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)
            contexts.append(get_log_context())

    handler = Capture()
    audit_log = logging.getLogger("app.audit")
    audit_log.addHandler(handler)
    previous = audit_log.level
    audit_log.setLevel(logging.INFO)
    alice = {"Authorization": f"Bearer {api_keys['user']}"}
    try:
        async with running_app(make_settings, auth_disabled=False) as (_app, client):
            up = await _upload(client, **alice)
            doc = up["documents"][0]
            deleted = await client.delete(f"/api/v1/documents/{doc['id']}", headers=alice)
            assert deleted.status_code == 204
    finally:
        audit_log.removeHandler(handler)
        audit_log.setLevel(previous)

    assert [r.__dict__["action"] for r in records] == ["upload", "delete"]
    upload, delete = records
    assert upload.__dict__["documents"] == [
        {"id": doc["id"], "sha256": doc["sha256"], "size_bytes": doc["size_bytes"]}
    ]
    assert delete.__dict__["doc_id"] == doc["id"]
    assert delete.__dict__["sha256"] == doc["sha256"]
    for record, context in zip(records, contexts, strict=True):
        assert record.__dict__["audit"] is True
        assert record.__dict__["client_ip"] == "127.0.0.1"
        assert context["principal"] == "alice"
        assert context["request_id"]
        assert "doc0.pdf" not in str(record.__dict__)  # no filenames in the audit trail
