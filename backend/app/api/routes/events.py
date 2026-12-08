"""GET /api/v1/batches/{batch_id}/events — Server-Sent Events (docs/03, ADR-0008).

* Fresh connection: ``snapshot`` (the batch, with ``last_event_id``), then ``document``
  events after that id, then ``complete`` (final snapshot) once every document is
  terminal, and the stream closes.
* Resume (``Last-Event-ID`` header or ``?last_event_id=``): replays the events after that
  id. If the id is older than the trimmed history (``max-deleted-entry-id``, Redis 7),
  a ``snapshot`` comes first, so a client never silently misses a change.
* ``: ping`` comments every ``SSE_PING_SECONDS``; ``retry: 3000`` for reconnects.
* The batch disappearing (deleted, expired) → ``event: deleted`` and the stream closes.
* At most ``SSE_MAX_CONNECTIONS`` streams per process; beyond → 503 ``sse_capacity``
  with ``Retry-After`` (clients fall back to polling). Streams use their own Redis pool.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator
from typing import Annotated, Any, cast

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from app.api.deps import PrincipalDep, ServicesDep
from app.api.routes.batches import _load_owned, batch_out
from app.api.state import Services
from app.domain.enums import DocumentStatus
from app.domain.errors import SseCapacity
from app.observability.metrics import SSE_CONNECTIONS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["batches"])

STREAM_ID = re.compile(r"^\d{1,20}-\d{1,20}$")
TERMINAL = {DocumentStatus.COMPLETED, DocumentStatus.FAILED, DocumentStatus.CANCELLED}
RETRY_MS = 3000
READ_COUNT = 100


def _id_tuple(entry_id: str) -> tuple[int, int]:
    ms, _, seq = entry_id.partition("-")
    return int(ms), int(seq or 0)


def format_event(event: str, data: Any, event_id: str | None = None) -> str:
    lines = [f"id: {event_id}"] if event_id else []
    lines.append(f"event: {event}")
    payload = json.dumps(data, separators=(",", ":"), default=str)
    lines.append(f"data: {payload}")
    return "\n".join(lines) + "\n\n"


def document_event(fields: dict[str, str]) -> dict[str, Any]:
    """Event-stream entry → the public `document` event payload."""
    data: dict[str, Any] = {"id": fields.get("doc_id")}
    for name, value in fields.items():
        if name == "doc_id":
            continue
        data[name] = int(value) if name == "page_count" and value.isdigit() else value
    return data


class BatchEventStream:
    def __init__(self, services: Services, batch_id: str, resume_from: str | None) -> None:
        self.services = services
        self.batch_id = batch_id
        self.resume_from = resume_from
        self.redis = services.sse_redis
        self.key = services.repo.keys.events(batch_id)
        self.ping_ms = services.settings.sse_ping_seconds * 1000

    async def _snapshot(self) -> tuple[str | None, dict[str, Any] | None]:
        # The id is read *before* the batch: an event landing in between is then sent
        # again after the snapshot (harmless) instead of being lost.
        last_id = await self.services.repo.last_event_id(self.batch_id)
        found = await self.services.repo.get_batch(self.batch_id)
        if found is None:
            return last_id, None
        body = batch_out(found[0], found[1], last_id).model_dump(mode="json")
        return last_id, body

    async def _history_gap(self, cursor: str) -> bool:
        """True if events after ``cursor`` may have been removed (trimmed by MAXLEN or
        deleted). Conservative: a false positive only costs a snapshot.

        ``max-deleted-entry-id`` alone isn't enough: on Redis 7.0 trimming doesn't update
        it, only XDEL does. ``entries-added - length`` counts every removed entry."""
        try:
            info = await self.redis.xinfo_stream(self.key)
        except Exception:  # noqa: BLE001 - no stream (no events yet, or gone)
            return True
        position = _id_tuple(cursor)
        deleted = str(info.get("max-deleted-entry-id") or "0-0")
        if deleted != "0-0" and position <= _id_tuple(deleted):
            return True
        removed = int(info.get("entries-added") or 0) - int(info.get("length") or 0)
        first = info.get("first-entry")
        first_id = str(first[0]) if first else None
        return removed > 0 and (first_id is None or position < _id_tuple(first_id))

    async def _finished(self) -> tuple[str, dict[str, Any] | None] | None:
        """('complete', snapshot) when every document is terminal, ('deleted', None) when
        the batch is gone, otherwise None."""
        found = await self.services.repo.get_batch(self.batch_id)
        if found is None:
            return "deleted", None
        batch, docs = found
        if docs and all(d.status in TERMINAL for d in docs):
            last_id = await self.services.repo.last_event_id(self.batch_id)
            return "complete", batch_out(batch, docs, last_id).model_dump(mode="json")
        return None

    async def events(self, request: Request) -> AsyncIterator[str]:
        SSE_CONNECTIONS.inc()
        self.services.sse_active += 1
        try:
            yield f"retry: {RETRY_MS}\n\n"
            cursor = self.resume_from
            if cursor is None or await self._history_gap(cursor):
                snap_id, body = await self._snapshot()
                if body is None:
                    yield format_event("deleted", {"batch_id": self.batch_id})
                    return
                yield format_event("snapshot", body, snap_id)
                cursor = snap_id or "0-0"
                check = True  # the snapshot may already be final
                block: int | None = self.ping_ms
            else:
                # Resuming: replay what was missed (without blocking) *before* checking
                # for completion, or a finished batch would skip the missed events.
                check = False
                block = None
            while True:
                if check:
                    done = await self._finished()
                    if done is not None:
                        event, body = done
                        yield format_event(
                            event, body if body is not None else {"batch_id": self.batch_id}
                        )
                        return
                if await request.is_disconnected():
                    return
                response = cast(
                    list[tuple[str, list[tuple[str, dict[str, str]]]]],
                    await self.redis.xread({self.key: cursor}, count=READ_COUNT, block=block),
                )
                if block is None:  # the non-blocking replay round of a resume
                    block = self.ping_ms
                    check = True
                    if not response:
                        continue
                if not response:
                    yield ": ping\n\n"
                    check = True  # periodic check: the batch may have been deleted
                    continue
                for _stream, entries in response:
                    for entry_id, fields in entries:
                        cursor = str(entry_id)
                        yield format_event("document", document_event(dict(fields)), cursor)
                check = True
        finally:
            self.services.sse_active -= 1
            SSE_CONNECTIONS.dec()


@router.get(
    "/batches/{batch_id}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def batch_events(
    batch_id: str,
    request: Request,
    services: ServicesDep,
    principal: PrincipalDep,
    last_event_id: Annotated[str | None, Query(max_length=45)] = None,
) -> StreamingResponse:
    await _load_owned(services, principal.id, batch_id)
    if services.sse_active >= services.settings.sse_max_connections:
        raise SseCapacity()
    resume = request.headers.get("last-event-id") or last_event_id
    if resume is not None and not STREAM_ID.match(resume):
        resume = None  # unknown format: start fresh with a snapshot
    stream = BatchEventStream(services, batch_id, resume)
    return StreamingResponse(
        stream.events(request),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
