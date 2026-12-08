"""Batch endpoints (docs/03-api-spec.md)."""

from __future__ import annotations

import hashlib
from typing import Annotated

from fastapi import APIRouter, Header, Query, Response
from fastapi.responses import JSONResponse

from app.api.deps import PrincipalDep, ServicesDep
from app.api.routes.documents import etag_matches
from app.domain.enums import batch_status
from app.domain.errors import BatchNotFound, MalformedRequest
from app.domain.ids import is_uuid
from app.domain.models import (
    BatchListOut,
    BatchOut,
    BatchRecord,
    BatchSummaryOut,
    DocumentOut,
    DocumentRecord,
)
from app.repository import InvalidCursorError, counts_by_status

router = APIRouter(prefix="/api/v1", tags=["batches"])


def _summary(batch: BatchRecord, docs: list[DocumentRecord]) -> BatchSummaryOut:
    return BatchSummaryOut(
        batch_id=batch.batch_id,
        parser=batch.parser,
        status=batch_status([d.status for d in docs]),
        counts=counts_by_status(docs),
        created_at=batch.created_at,
        document_count=len(docs),
        links={
            "self": f"/api/v1/batches/{batch.batch_id}",
            "events": f"/api/v1/batches/{batch.batch_id}/events",
        },
    )


async def _load_owned(
    services: ServicesDep, owner: str, batch_id: str
) -> tuple[BatchRecord, list[DocumentRecord]]:
    if not is_uuid(batch_id):
        raise BatchNotFound()
    found = await services.repo.get_batch(batch_id)
    if found is None or found[0].owner != owner:
        raise BatchNotFound()
    return found


@router.get("/batches", response_model=BatchListOut)
async def list_batches(
    services: ServicesDep,
    principal: PrincipalDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query(max_length=512)] = None,
) -> BatchListOut:
    try:
        page = await services.repo.list_batches(principal.id, limit, cursor)
    except InvalidCursorError as exc:
        raise MalformedRequest("Invalid cursor.") from exc
    return BatchListOut(
        items=[_summary(batch, docs) for batch, docs in page.batches],
        next_cursor=page.next_cursor,
    )


def batch_out(
    batch: BatchRecord, docs: list[DocumentRecord], last_event_id: str | None
) -> BatchOut:
    return BatchOut(
        **_summary(batch, docs).model_dump(),
        last_event_id=last_event_id,
        documents=[DocumentOut.from_record(d) for d in docs],
    )


def batch_etag(body: BatchOut) -> str:
    """Changes whenever any document changes (or the batch's event history moves)."""
    parts = [body.batch_id, body.last_event_id or ""]
    parts += [f"{d.id}:{d.status}:{d.updated_at.isoformat()}" for d in body.documents]
    return f'W/"{hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]}"'


@router.get("/batches/{batch_id}", response_model=BatchOut)
async def get_batch(
    batch_id: str,
    services: ServicesDep,
    principal: PrincipalDep,
    if_none_match: Annotated[str | None, Header(alias="If-None-Match")] = None,
) -> Response:
    # Read the event id before the state: an event landing in between is then replayed
    # after this snapshot (harmless) instead of being skipped by a client that resumes
    # from last_event_id.
    last_event_id = await services.repo.last_event_id(batch_id) if is_uuid(batch_id) else None
    batch, docs = await _load_owned(services, principal.id, batch_id)
    body = batch_out(batch, docs, last_event_id)
    # Polling fallback when SSE isn't available (ADR-0008): 304 while nothing changed.
    etag = batch_etag(body)
    if etag_matches(if_none_match, etag):
        return Response(status_code=304, headers={"ETag": etag})
    return JSONResponse(body.model_dump(mode="json"), headers={"ETag": etag})


@router.delete("/batches/{batch_id}", status_code=204, response_class=Response)
async def delete_batch(batch_id: str, services: ServicesDep, principal: PrincipalDep) -> Response:
    try:
        batch, docs = await _load_owned(services, principal.id, batch_id)
    except BatchNotFound:
        return Response(status_code=204)  # idempotent
    await services.deletion.delete_batch(batch, docs)
    return Response(status_code=204)
