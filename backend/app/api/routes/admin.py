"""Admin endpoints (docs/03-api-spec.md#admin-endpoints). Require the `admin` scope."""

from __future__ import annotations

import re
from typing import Annotated, Any, cast

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from redis.exceptions import ResponseError

from app.api.deps import AdminDep, ServicesDep
from app.domain.enums import Lane
from app.domain.errors import DeadLetterNotFound, MalformedRequest, NotReplayable
from app.infra.redis.keys import CONSUMER_GROUP
from app.pipeline.store import PipelineStore

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

_ENTRY_ID = re.compile(r"^\d{1,20}-\d{1,20}$")


class ConsumerOut(BaseModel):
    name: str
    pending: int
    idle_ms: int


class LaneQueueOut(BaseModel):
    lane: Lane
    stream: str
    length: int
    pending: int
    lag: int | None
    oldest_pending_idle_ms: int | None
    consumers: list[ConsumerOut]


class QueuesOut(BaseModel):
    lanes: list[LaneQueueOut]
    dead_letter: int
    circuit: str


class DeadLetterOut(BaseModel):
    id: str
    doc_id: str | None
    batch_id: str | None
    lane: str | None
    error_code: str | None
    error_message: str | None
    deliveries: int | None
    failed_at: str | None
    source_stream: str | None
    source_id: str | None
    replayable: bool


class DeadLetterPage(BaseModel):
    items: list[DeadLetterOut]
    next_cursor: str | None


class ReplayOut(BaseModel):
    entry_id: str
    doc_id: str
    lane: Lane
    status: str


def _store(services: ServicesDep) -> PipelineStore:
    return PipelineStore(services.redis, services.scripts, services.settings)


@router.get("/queues", response_model=QueuesOut)
async def queues(services: ServicesDep, _admin: AdminDep) -> QueuesOut:
    redis, keys = services.redis, services.repo.keys
    lanes: list[LaneQueueOut] = []
    for lane in Lane:
        stream = keys.stream(lane)
        pending, lag = 0, None
        consumers: list[ConsumerOut] = []
        try:
            groups: list[dict[str, Any]] = await redis.xinfo_groups(stream)
            for group in groups:
                if group.get("name") == CONSUMER_GROUP:
                    pending = int(group.get("pending") or 0)
                    lag = None if group.get("lag") is None else int(group["lag"])
            raw_consumers: list[dict[str, Any]] = await redis.xinfo_consumers(
                stream, CONSUMER_GROUP
            )
            consumers = [
                ConsumerOut(name=str(c["name"]), pending=int(c["pending"]), idle_ms=int(c["idle"]))
                for c in raw_consumers
            ]
        except ResponseError:
            pass  # stream or group not created yet
        oldest = (
            await redis.xpending_range(stream, CONSUMER_GROUP, min="-", max="+", count=1)
            if (pending)
            else []
        )
        lanes.append(
            LaneQueueOut(
                lane=lane,
                stream=stream,
                length=int(await redis.xlen(stream)),
                pending=pending,
                lag=lag,
                oldest_pending_idle_ms=int(oldest[0]["time_since_delivered"]) if oldest else None,
                consumers=consumers,
            )
        )
    return QueuesOut(
        lanes=lanes,
        dead_letter=int(await redis.xlen(keys.dead)),
        circuit=await services.circuit_state(),
    )


def _entry(entry_id: str, fields: dict[str, str]) -> DeadLetterOut:
    deliveries = fields.get("deliveries")
    return DeadLetterOut(
        id=entry_id,
        doc_id=fields.get("doc_id"),
        batch_id=fields.get("batch_id"),
        lane=fields.get("lane"),
        error_code=fields.get("error_code"),
        error_message=fields.get("error_message"),
        deliveries=int(deliveries) if deliveries and deliveries.isdigit() else None,
        failed_at=fields.get("failed_at"),
        source_stream=fields.get("source_stream"),
        source_id=fields.get("source_id"),
        replayable=bool(fields.get("doc_id")),
    )


@router.get("/dead-letters", response_model=DeadLetterPage)
async def dead_letters(
    services: ServicesDep,
    _admin: AdminDep,
    lane: Lane | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query(max_length=64)] = None,
) -> DeadLetterPage:
    """Newest first. `cursor` is the id of the last entry of the previous page."""
    if cursor is not None and not _ENTRY_ID.fullmatch(cursor):
        raise MalformedRequest("Invalid cursor.")
    dead = services.repo.keys.dead
    items: list[DeadLetterOut] = []
    upper = f"({cursor}" if cursor else "+"
    exhausted = False
    while len(items) < limit + 1 and not exhausted:
        rows = cast(
            list[tuple[str, dict[str, str]]],
            await services.redis.xrevrange(dead, max=upper, min="-", count=limit * 2),
        )
        if not rows:
            break
        exhausted = len(rows) < limit * 2
        for entry_id, fields in rows:
            if lane is None or fields.get("lane") == lane.value:
                items.append(_entry(str(entry_id), dict(fields)))
        upper = f"({rows[-1][0]}"
    page = items[:limit]
    next_cursor = page[-1].id if len(items) > limit else None
    return DeadLetterPage(items=page, next_cursor=next_cursor)


@router.post(
    "/dead-letters/{entry_id}/replay",
    status_code=202,
    response_model=ReplayOut,
)
async def replay(entry_id: str, services: ServicesDep, _admin: AdminDep) -> JSONResponse:
    if not _ENTRY_ID.fullmatch(entry_id):
        raise DeadLetterNotFound()
    rows = cast(
        list[tuple[str, dict[str, str]]],
        await services.redis.xrange(services.repo.keys.dead, entry_id, entry_id, count=1),
    )
    if not rows:
        raise DeadLetterNotFound()
    fields = dict(rows[0][1])
    doc_id = fields.get("doc_id")
    if not doc_id:
        raise NotReplayable("This entry has no document (e.g. an unsupported job schema).")
    result = await _store(services).replay(entry_id, doc_id, fields.get("batch_id", ""))
    if result == "not_found":
        raise DeadLetterNotFound()
    if result == "busy":
        raise NotReplayable("The document is being processed right now.")
    if not result.startswith("replayed:"):
        raise NotReplayable("The document no longer exists or was cancelled.")
    lane = Lane(result.split(":", 1)[1])
    status = "summarizing" if lane is Lane.SUMMARIZE else "queued"
    body = ReplayOut(entry_id=entry_id, doc_id=doc_id, lane=lane, status=status)
    return JSONResponse(body.model_dump(mode="json"), status_code=202)
