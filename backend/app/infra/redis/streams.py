"""Stream helpers shared by API and worker: group creation and backlog measurement."""

from __future__ import annotations

import logging
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.domain.enums import Lane
from app.infra.redis.keys import CONSUMER_GROUP, Keys

logger = logging.getLogger(__name__)


async def ensure_groups(redis: Redis, keys: Keys) -> None:
    """Create the consumer group of every lane stream (idempotent).

    Created at id ``0`` (not ``$``): whichever side starts first, no job that is
    already in the stream can be skipped. Re-processing is harmless (stage guards).
    """
    for lane in Lane:
        try:
            await redis.xgroup_create(keys.stream(lane), CONSUMER_GROUP, id="0", mkstream=True)
            logger.info("consumer group created", extra={"stream": keys.stream(lane)})
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise


async def lane_backlog(redis: Redis, keys: Keys, lane: Lane) -> int:
    """Jobs not yet finished in a lane: pending (delivered, unacked) + lag (undelivered).

    Falls back to the stream length when Redis cannot compute the lag (e.g. after
    trimming or deletes), which over-estimates and therefore sheds load early, not late.
    """
    stream = keys.stream(lane)
    try:
        groups: list[dict[str, Any]] = await redis.xinfo_groups(stream)
    except ResponseError:
        return 0  # stream does not exist yet: nothing queued
    for group in groups:
        if group.get("name") == CONSUMER_GROUP:
            pending = int(group.get("pending") or 0)
            lag = group.get("lag")
            if lag is None:
                return int(await redis.xlen(stream))
            return pending + int(lag)
    return int(await redis.xlen(stream))
