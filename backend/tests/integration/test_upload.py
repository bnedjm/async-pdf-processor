"""POST /api/v1/documents against real Redis 7 + local storage (docs/03)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from redis.asyncio import Redis

from app.config import Settings
from app.infra.storage.base import StorageUnavailableError
from tests.helpers import files_part, make_pdf, running_app

pytestmark = pytest.mark.redis

PDF_A = make_pdf("alpha page 1", "alpha page 2")
PDF_B = make_pdf("bravo")


async def _keys(redis: Redis, prefix: str) -> list[str]:
    return sorted([k async for k in redis.scan_iter(match=f"{prefix}*")])


async def test_upload_happy_path_writes_everything_atomically(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str, tmp_path: Path
) -> None:
    async with running_app(make_settings) as (_app, client):
        resp = await client.post(
            "/api/v1/documents",
            data={"parser": "pypdf"},
            files=files_part(("a.pdf", PDF_A), ("../b.pdf", PDF_B)),
        )
    assert resp.status_code == 202, resp.text
    body = resp.json()
    batch_id = body["batch_id"]
    assert resp.headers["location"] == f"/api/v1/batches/{batch_id}"
    assert resp.headers["ratelimit-limit"] == "30"
    assert resp.headers["ratelimit-remaining"] == "29"
    assert [d["filename"] for d in body["documents"]] == ["a.pdf", "b.pdf"]
    assert body["documents"][0]["sha256"] == hashlib.sha256(PDF_A).hexdigest()
    assert all(d["status"] == "queued" for d in body["documents"])

    p = key_prefix
    doc_id = body["documents"][0]["id"]
    doc = await redis_client.hgetall(f"{p}doc:{doc_id}")
    assert doc["owner"] == "dev"
    assert doc["status"] == "queued"
    assert doc["content_format"] == "text"
    assert (
        doc["object_key"] == f"uploads/dev/{doc['created_at'][:10].replace('-', '/')}/{doc_id}.pdf"
    )
    assert 0 < await redis_client.ttl(f"{p}doc:{doc_id}") <= 86_400

    assert await redis_client.lrange(f"{p}batch:{batch_id}:docs", 0, -1) == [
        d["id"] for d in body["documents"]
    ]
    assert await redis_client.zscore(f"{p}idx:owner:dev:batches", batch_id) is not None
    assert await redis_client.zcard(f"{p}idx:inflight") == 2
    retention = await redis_client.zscore(f"{p}idx:objects", doc["object_key"])
    created = await redis_client.zscore(f"{p}idx:inflight", doc_id)
    assert retention is not None
    assert created is not None
    assert retention - created == 86_400_000

    jobs = await redis_client.xrange(f"{p}stream:parse:pypdf")
    assert len(jobs) == 2
    fields = jobs[0][1]
    assert fields["doc_id"] == doc_id
    assert fields["lane"] == "parse_pypdf"
    assert fields["schema_version"] == "1"
    assert fields["object_key"] == doc["object_key"]
    assert await redis_client.xlen(f"{p}stream:parse:gemini") == 0

    events = await redis_client.xrange(f"{p}events:batch:{batch_id}")
    assert [e[1]["status"] for e in events] == ["queued", "queued"]

    stored = (tmp_path / "objects" / doc["object_key"]).read_bytes()
    assert stored == PDF_A


async def test_groups_exist_before_first_job(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    async with running_app(make_settings) as (_app, _client):
        groups = await redis_client.xinfo_groups(f"{key_prefix}stream:parse:pypdf")
    assert [g["name"] for g in groups] == ["workers"]


@pytest.mark.parametrize(
    ("data", "files", "status", "code"),
    [
        ({"parser": "pypdf"}, [], 422, "validation_error"),
        ({"parser": "nope"}, files_part(("a.pdf", PDF_A)), 422, "validation_error"),
        ({}, files_part(("a.pdf", PDF_A)), 422, "validation_error"),
        ({"parser": "pypdf"}, files_part(("a.pdf", b"")), 422, "empty_file"),
        ({"parser": "pypdf"}, files_part(("a.pdf", b"hello world")), 415, "unsupported_media_type"),
        ({"parser": "gemini"}, files_part(("a.pdf", PDF_A)), 422, "parser_unavailable"),
    ],
)
async def test_validation_errors(
    redis_client: Redis,
    make_settings: Callable[..., Settings],
    key_prefix: str,
    data: dict[str, str],
    files: list[Any],
    status: int,
    code: str,
) -> None:
    async with running_app(make_settings) as (_app, client):
        resp = await client.post("/api/v1/documents", data=data, files=files or None)
    assert resp.status_code == status, resp.text
    assert resp.headers["content-type"].startswith("application/problem+json")
    assert resp.json()["code"] == code
    assert await redis_client.xlen(f"{key_prefix}stream:parse:pypdf") == 0


async def test_files_field_as_text_is_rejected(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with running_app(make_settings) as (_app, client):
        resp = await client.post("/api/v1/documents", data={"parser": "pypdf", "files": "x"})
    assert resp.status_code == 422
    assert resp.json()["code"] == "validation_error"


async def test_pdf_header_within_first_kilobyte_is_accepted(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with running_app(make_settings) as (_app, client):
        resp = await client.post(
            "/api/v1/documents",
            data={"parser": "pypdf"},
            files=files_part(("junk-prefix.pdf", b"\x00" * 100 + PDF_B)),
        )
    assert resp.status_code == 202


async def test_too_many_files_and_too_large(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with running_app(make_settings, max_files_per_request=2, max_file_size_mb=1) as (
        _app,
        client,
    ):
        many = await client.post(
            "/api/v1/documents",
            data={"parser": "pypdf"},
            files=files_part(*[(f"{i}.pdf", PDF_B) for i in range(3)]),
        )
        assert many.status_code == 422
        assert many.json()["code"] == "too_many_files"

        way_too_many = await client.post(
            "/api/v1/documents",
            data={"parser": "pypdf"},
            files=files_part(*[(f"{i}.pdf", PDF_B) for i in range(6)]),
        )
        assert way_too_many.status_code == 400  # beyond the parser's hard bound

        big = PDF_B + b"%" * (1024 * 1024)
        large = await client.post(
            "/api/v1/documents", data={"parser": "pypdf"}, files=files_part(("big.pdf", big))
        )
        assert large.status_code == 413
        assert large.json()["code"] == "file_too_large"
        assert large.json()["errors"] == [{"file": "big.pdf", "limit_mb": 1}]


async def test_one_bad_file_rejects_whole_request(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str, tmp_path: Path
) -> None:
    async with running_app(make_settings) as (_app, client):
        resp = await client.post(
            "/api/v1/documents",
            data={"parser": "pypdf"},
            files=files_part(("ok.pdf", PDF_A), ("bad.pdf", b"not a pdf")),
        )
    assert resp.status_code == 415
    assert await _keys(redis_client, f"{key_prefix}doc:") == []
    assert await redis_client.xlen(f"{key_prefix}stream:parse:pypdf") == 0
    assert not (tmp_path / "objects").exists() or not any((tmp_path / "objects").rglob("*.pdf"))


async def test_gemini_parser_refused_when_its_lane_is_switched_off(
    redis_client: Redis,
    make_settings: Callable[..., Settings],
    key_prefix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.config.GEMINI_PARSE_LANE_IMPLEMENTED", False)
    async with running_app(make_settings, gemini_api_key="test-key") as (_app, client):
        resp = await client.post(
            "/api/v1/documents", data={"parser": "gemini"}, files=files_part(("a.pdf", PDF_A))
        )
    assert resp.status_code == 422
    assert await redis_client.xlen(f"{key_prefix}stream:parse:gemini") == 0


async def test_gemini_lane_when_llm_configured(
    redis_client: Redis,
    make_settings: Callable[..., Settings],
    key_prefix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with running_app(make_settings, gemini_api_key="test-key") as (_app, client):
        resp = await client.post(
            "/api/v1/documents", data={"parser": "gemini"}, files=files_part(("a.pdf", PDF_A))
        )
    assert resp.status_code == 202
    assert await redis_client.xlen(f"{key_prefix}stream:parse:gemini") == 1
    doc_id = resp.json()["documents"][0]["id"]
    assert await redis_client.hget(f"{key_prefix}doc:{doc_id}", "content_format") == "markdown"


async def test_rate_limit(redis_client: Redis, make_settings: Callable[..., Settings]) -> None:
    async with running_app(make_settings, api_uploads_per_minute=2) as (_app, client):
        for _ in range(2):
            ok = await client.post(
                "/api/v1/documents", data={"parser": "pypdf"}, files=files_part(("a.pdf", PDF_B))
            )
            assert ok.status_code == 202
        limited = await client.post(
            "/api/v1/documents", data={"parser": "pypdf"}, files=files_part(("a.pdf", PDF_B))
        )
    assert limited.status_code == 429
    assert limited.json()["code"] == "rate_limited"
    assert int(limited.headers["retry-after"]) >= 1
    assert limited.headers["ratelimit-remaining"] == "0"


async def test_backlog_sheds_load(
    redis_client: Redis, make_settings: Callable[..., Settings]
) -> None:
    async with running_app(make_settings, max_lane_backlog=1) as (_app, client):
        first = await client.post(
            "/api/v1/documents", data={"parser": "pypdf"}, files=files_part(("a.pdf", PDF_B))
        )
        second = await client.post(
            "/api/v1/documents", data={"parser": "pypdf"}, files=files_part(("a.pdf", PDF_B))
        )
    assert first.status_code == 202
    assert second.status_code == 503
    assert second.json()["code"] == "overloaded"
    assert second.headers["retry-after"] == "30"


async def test_idempotency(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    async with running_app(make_settings) as (_app, client):

        async def post(key: str, pdf: bytes = PDF_A) -> Any:
            return await client.post(
                "/api/v1/documents",
                data={"parser": "pypdf"},
                files=files_part(("a.pdf", pdf)),
                headers={"Idempotency-Key": key},
            )

        first = await post("key-1")
        replay = await post("key-1")
        mismatch = await post("key-1", PDF_B)
        bad = await post("has space")
        await redis_client.set(
            f"{key_prefix}idem:dev:key-2",
            json.dumps({"state": "pending", "fingerprint": "x"}),
        )
        in_progress_other = await post("key-2")

    assert first.status_code == 202
    assert replay.status_code == 202
    assert replay.headers["idempotent-replayed"] == "true"
    assert replay.json() == first.json()
    assert await redis_client.xlen(f"{key_prefix}stream:parse:pypdf") == 1
    assert mismatch.status_code == 422
    assert mismatch.json()["code"] == "idempotency_key_mismatch"
    assert bad.status_code == 422
    assert in_progress_other.status_code == 422  # different fingerprint wins over pending


async def test_idempotency_in_progress(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    from app.domain.enums import ParserType
    from app.services.ingest import ValidatedFile, fingerprint

    fp = fingerprint(
        ParserType.PYPDF,
        [ValidatedFile("a.pdf", None, len(PDF_A), hashlib.sha256(PDF_A).hexdigest())],  # type: ignore[arg-type]
    )
    await redis_client.set(
        f"{key_prefix}idem:dev:k", json.dumps({"state": "pending", "fingerprint": fp})
    )
    async with running_app(make_settings) as (_app, client):
        resp = await client.post(
            "/api/v1/documents",
            data={"parser": "pypdf"},
            files=files_part(("a.pdf", PDF_A)),
            headers={"Idempotency-Key": "k"},
        )
    assert resp.status_code == 409
    assert resp.json()["code"] == "idempotency_in_progress"
    assert resp.headers["retry-after"] == "1"


async def test_storage_failure_leaves_nothing_behind(
    redis_client: Redis,
    make_settings: Callable[..., Settings],
    key_prefix: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with running_app(make_settings) as (app, client):

        async def broken(*_a: Any, **_k: Any) -> None:
            raise StorageUnavailableError("down")

        monkeypatch.setattr(app.state.services.storage, "put", broken)
        resp = await client.post(
            "/api/v1/documents",
            data={"parser": "pypdf"},
            files=files_part(("a.pdf", PDF_A)),
            headers={"Idempotency-Key": "retry-me"},
        )
    assert resp.status_code == 503
    assert resp.json()["code"] == "service_unavailable"
    assert await _keys(redis_client, f"{key_prefix}doc:") == []
    assert await redis_client.xlen(f"{key_prefix}stream:parse:pypdf") == 0
    assert await redis_client.get(f"{key_prefix}idem:dev:retry-me") is None  # retryable


async def test_concurrent_uploads(
    redis_client: Redis, make_settings: Callable[..., Settings], key_prefix: str
) -> None:
    async with running_app(make_settings, api_uploads_per_minute=1000) as (_app, client):
        responses = await asyncio.gather(
            *(
                client.post(
                    "/api/v1/documents",
                    data={"parser": "pypdf"},
                    files=files_part((f"{i}.pdf", make_pdf(f"doc {i}"))),
                )
                for i in range(50)
            )
        )
    assert [r.status_code for r in responses] == [202] * 50
    assert await redis_client.xlen(f"{key_prefix}stream:parse:pypdf") == 50
    assert len(await _keys(redis_client, f"{key_prefix}doc:")) == 50
    batch_ids = {r.json()["batch_id"] for r in responses}
    assert len(batch_ids) == 50
    assert await redis_client.zcard(f"{key_prefix}idx:owner:dev:batches") == 50


async def test_upload_metrics(redis_client: Redis, make_settings: Callable[..., Settings]) -> None:
    from prometheus_client import REGISTRY

    def value(name: str, labels: dict[str, str] | None = None) -> float:
        return REGISTRY.get_sample_value(name, labels or {}) or 0.0

    accepted = {"parser": "pypdf", "outcome": "accepted"}
    before = (
        value("upload_files_total", accepted),
        value("upload_bytes_total"),
        value("idempotent_replays_total"),
        value("rate_limited_total", {"kind": "principal"}),
    )
    async with running_app(make_settings, api_uploads_per_minute=2) as (_app, client):
        headers = {"Idempotency-Key": "metrics-key-1"}
        body = files_part(("a.pdf", PDF_A))
        for _ in range(2):
            await client.post(
                "/api/v1/documents", data={"parser": "pypdf"}, files=body, headers=headers
            )
        limited = await client.post("/api/v1/documents", data={"parser": "pypdf"}, files=body)
    assert limited.status_code == 429
    assert value("upload_files_total", accepted) == before[0] + 1
    assert value("upload_bytes_total") == before[1] + len(PDF_A)
    assert value("idempotent_replays_total") == before[2] + 1
    assert value("rate_limited_total", {"kind": "principal"}) == before[3] + 1
