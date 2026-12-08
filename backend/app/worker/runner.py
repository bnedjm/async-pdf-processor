"""One lane's consumer loop (docs/05 §1-§3).

* Reads with XREADGROUP only as many messages as it has free slots.
* Every job: parse message -> acquire lease (stage guard) -> handler -> fenced commit.
* Per-lane deadline; lease renewals come from the worker heartbeat (``renew_all``).
* Outcomes: completed / failed (permanent, dead-lettered) / released (transient: left
  pending for redelivery) / lease_lost / skipped (missing, guard, already leased).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, cast

from opentelemetry.trace import SpanKind
from redis.asyncio import Redis

from app.domain.clock import parse_iso, utcnow
from app.domain.enums import DocumentStatus, Lane
from app.infra.redis.keys import CONSUMER_GROUP, Keys
from app.observability.context import scoped
from app.observability.metrics import (
    DEAD_LETTERED,
    LANE_INFLIGHT,
    LANE_JOB_DURATION,
    LANE_JOBS,
    LANE_PAUSED,
    LANE_QUEUE_WAIT,
    LEASE_LOST,
    RECLAIMED,
)
from app.observability.tracing import context_from, span
from app.parsers.sandbox import SandboxError
from app.pipeline.errors import LeaseLostError, PermanentError, TransientError
from app.pipeline.jobs import JobMessage, UnsupportedSchemaError
from app.pipeline.store import AcquireStatus, LeaseToken, PipelineStore
from app.repository import Repository
from app.worker.handlers import LaneHandler

logger = logging.getLogger(__name__)

READ_BLOCK_MS = 2000


@dataclass
class InFlight:
    job: JobMessage
    token: LeaseToken
    task: asyncio.Task[None]
    lost: bool = False
    started: float = field(default_factory=time.monotonic)


class LaneRunner:
    def __init__(
        self,
        *,
        lane: Lane,
        handler: LaneHandler,
        store: PipelineStore,
        repo: Repository,
        redis: Redis,
        consumer: str,
        concurrency: int,
        deadline_seconds: int,
        sandbox_kills_before_fail: int,
        max_deliveries: int = 3,
        claim_idle_ms: int = 60_000,
        pause: Callable[[], Awaitable[float]] | None = None,
    ) -> None:
        self.lane = lane
        self.handler = handler
        self.store = store
        self.repo = repo
        self.redis = redis
        self.keys: Keys = store.keys
        self.consumer = consumer
        self.concurrency = concurrency
        self.deadline_seconds = deadline_seconds
        self.sandbox_kills_before_fail = sandbox_kills_before_fail
        self.max_deliveries = max_deliveries
        self.claim_idle_ms = claim_idle_ms
        # Seconds this lane should stop fetching (e.g. the LLM circuit is open); 0 = run.
        self.pause = pause
        self.inflight: dict[str, InFlight] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._slot_freed = asyncio.Event()

    # --- reading ---------------------------------------------------------------------
    async def run(self, stop: asyncio.Event) -> None:
        stream = self.keys.stream(self.lane)
        while not stop.is_set():
            if await self._paused():
                continue
            free = self.concurrency - len(self._tasks)
            if free <= 0:
                self._slot_freed.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._slot_freed.wait(), timeout=1)
                continue
            try:
                response = await self.redis.xreadgroup(
                    CONSUMER_GROUP,
                    self.consumer,
                    {stream: ">"},
                    count=free,
                    block=READ_BLOCK_MS,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("xreadgroup failed", extra={"lane": self.lane.value})
                await asyncio.sleep(1)
                continue
            batches = cast(list[tuple[str, list[tuple[str, dict[str, str]]]]], response or [])
            for _stream, messages in batches:
                for message_id, fields in messages:
                    self._spawn(str(message_id), dict(fields))

    async def _paused(self) -> bool:
        """While paused, wait (at most 5 s at a time) instead of reading. In-flight jobs
        continue and their leases keep being renewed."""
        if self.pause is None:
            return False
        try:
            wait = await self.pause()
        except Exception:
            logger.exception("pause check failed; reading anyway", extra={"lane": self.lane.value})
            return False
        LANE_PAUSED.labels(lane=self.lane.value).set(1 if wait > 0 else 0)
        if wait > 0:
            await asyncio.sleep(min(wait, 5.0))
            return True
        return False

    def _spawn(
        self, message_id: str, fields: dict[str, Any], *, exhausted_deliveries: int | None = None
    ) -> None:
        work = (
            self._exhaust(message_id, fields, exhausted_deliveries)
            if exhausted_deliveries is not None
            else self._process(message_id, fields)
        )
        task = asyncio.create_task(work, name=f"job:{message_id}")
        self._tasks.add(task)
        LANE_INFLIGHT.labels(lane=self.lane.value).set(len(self._tasks))

        def done(t: asyncio.Task[None]) -> None:
            self._tasks.discard(t)
            LANE_INFLIGHT.labels(lane=self.lane.value).set(len(self._tasks))
            self._slot_freed.set()

        task.add_done_callback(done)

    # --- one job -----------------------------------------------------------------------
    async def _process(self, message_id: str, fields: dict[str, str]) -> None:
        lane = self.lane.value
        try:
            job = JobMessage.parse(message_id, self.lane, fields)
        except UnsupportedSchemaError as exc:
            logger.warning("unsupported job", extra={"lane": lane, "error": str(exc)})
            await self.store.dead_letter_unparseable(
                self.lane, message_id, fields, "unsupported_schema", str(exc)
            )
            LANE_JOBS.labels(lane=lane, outcome="unsupported").inc()
            return

        with scoped(doc_id=job.doc_id, batch_id=job.batch_id, lane=lane):
            deliveries = await self.store.deliveries(self.lane, message_id)
            acquired = await self.store.acquire(job, self.consumer, deliveries)
            if acquired.status is not AcquireStatus.OK:
                await self._skip(job, acquired.status, acquired.detail)
                return
            assert acquired.token is not None
            token = acquired.token
            self._observe_queue_wait(job)

            current = asyncio.current_task()
            assert current is not None
            entry = InFlight(job=job, token=token, task=current)
            self.inflight[message_id] = entry
            outcome = "completed"
            try:
                outcome = await self._run_handler(job, token, deliveries)
            except asyncio.CancelledError:
                if entry.lost:
                    outcome = "lease_lost"
                    LEASE_LOST.labels(lane=lane).inc()
                    logger.warning("lease lost; job abandoned")
                    # Swallow: the new owner (or a cancellation) is responsible now.
                    await self._ack_if_abandoned(job)
                else:
                    outcome = "released"
                    await self._release(job, token)
                    raise
            finally:
                self.inflight.pop(message_id, None)
                LANE_JOBS.labels(lane=lane, outcome=outcome).inc()
                LANE_JOB_DURATION.labels(lane=lane).observe(time.monotonic() - entry.started)

    async def _ack_if_abandoned(self, job: JobMessage) -> None:
        """After losing the lease: if the document was deleted or cancelled, nobody will
        process this job, so ack it now instead of leaving it for the reclaimer. If the
        document still exists, the new owner holds the job: leave it alone."""
        try:
            doc = await self.repo.get_document(job.doc_id)
            if doc is None or doc.status is DocumentStatus.CANCELLED:
                await self.store.ack(self.lane, job.message_id)
        except Exception:
            logger.warning("could not check an abandoned job; the reclaimer will", exc_info=True)

    async def _run_handler(self, job: JobMessage, token: LeaseToken, deliveries: int) -> str:
        doc = await self.repo.get_document(job.doc_id)
        if doc is None:  # deleted between acquire and read
            await self._release(job, token)
            await self.store.ack(self.lane, job.message_id)
            return "skipped"
        try:
            with span(
                f"{self.lane.value} job",
                kind=SpanKind.CONSUMER,
                context=context_from(doc.trace_parent),
                attributes={
                    "doc_id": job.doc_id,
                    "batch_id": job.batch_id,
                    "lane": self.lane.value,
                    "delivery": deliveries,
                    "fence": token.fence,
                    "messaging.message.id": job.message_id,
                },
            ):
                async with asyncio.timeout(self.deadline_seconds):
                    await self.handler.handle(job, doc, token)
        except PermanentError as exc:
            return await self._fail(job, token, exc.code, exc.message, deliveries)
        except SandboxError as exc:
            if deliveries >= self.sandbox_kills_before_fail:
                return await self._fail(
                    job, token, "unprocessable_pdf", f"{exc} (delivery {deliveries})", deliveries
                )
            logger.warning("sandbox failure; will retry", extra={"reason": exc.reason.value})
            await self._release(job, token)
            return "released"
        except LeaseLostError:
            LEASE_LOST.labels(lane=self.lane.value).inc()
            logger.warning("commit rejected: lease lost")
            await self._ack_if_abandoned(job)
            return "lease_lost"
        except (TransientError, TimeoutError) as exc:
            logger.warning(
                "transient failure; released for redelivery",
                extra={"error": f"{type(exc).__name__}: {exc}"},
            )
            await self._release(job, token)
            return "released"
        except Exception:
            logger.exception("unexpected error; released for redelivery")
            await self._release(job, token)
            return "released"
        else:
            logger.info("job committed", extra={"fence": token.fence, "deliveries": deliveries})
            return "completed"

    async def _fail(
        self, job: JobMessage, token: LeaseToken, code: str, message: str, deliveries: int
    ) -> str:
        if await self.store.fail(job, token, code=code, message=message, deliveries=deliveries):
            DEAD_LETTERED.labels(lane=self.lane.value, code=code).inc()
            logger.warning("document failed", extra={"error_code": code})
            return "failed"
        LEASE_LOST.labels(lane=self.lane.value).inc()
        return "lease_lost"

    async def _release(self, job: JobMessage, token: LeaseToken) -> None:
        try:
            await self.store.release(job, token)
        except Exception:
            logger.warning("lease release failed; it will expire", exc_info=True)

    async def _skip(self, job: JobMessage, status: AcquireStatus, detail: str | None) -> None:
        if status is AcquireStatus.ALREADY_LEASED:
            # Another worker owns it and will ack this message id itself.
            LANE_JOBS.labels(lane=self.lane.value, outcome="already_leased").inc()
            return
        await self.store.ack(self.lane, job.message_id)
        outcome = "missing" if status is AcquireStatus.MISSING else "guard_skipped"
        LANE_JOBS.labels(lane=self.lane.value, outcome=outcome).inc()
        logger.info("job skipped", extra={"reason": status.value, "detail": detail})

    def _observe_queue_wait(self, job: JobMessage) -> None:
        if job.enqueued_at:
            with contextlib.suppress(ValueError):
                waited = (utcnow() - parse_iso(job.enqueued_at)).total_seconds()
                LANE_QUEUE_WAIT.labels(lane=self.lane.value).observe(max(0.0, waited))

    # --- reclaim (docs/05 §4) ----------------------------------------------------------
    async def reclaim_once(self) -> int:
        """Take over jobs idle longer than CLAIM_IDLE_MS whose lease is gone (worker died,
        or released the job after a transient failure). Returns the number claimed."""
        free = self.concurrency - len(self._tasks)
        if free <= 0:
            return 0
        if self.pause is not None and await self.pause() > 0:
            return 0  # don't burn deliveries while the provider is unavailable
        claimed = 0
        candidates = await self.store.idle_pending(self.lane, self.claim_idle_ms, count=50)
        for row in candidates:
            if claimed >= free:
                break
            message_id = str(row["message_id"])
            deliveries = int(row["times_delivered"])
            fields = await self.store.message(self.lane, message_id)
            if fields is None:  # trimmed from the stream: nothing left to process
                await self.store.ack(self.lane, message_id)
                continue
            doc_id = fields.get("doc_id")
            if doc_id and await self.store.lease_exists(doc_id):
                continue  # owner alive but slow; heartbeats will reset its idle time
            fresh = await self.store.claim(self.lane, self.consumer, message_id, self.claim_idle_ms)
            if fresh is None:
                continue  # another worker won the claim
            claimed += 1
            RECLAIMED.labels(lane=self.lane.value).inc()
            logger.info(
                "job reclaimed",
                extra={"lane": self.lane.value, "doc_id": doc_id, "deliveries": deliveries + 1},
            )
            if deliveries >= self.max_deliveries:
                self._spawn(message_id, fresh, exhausted_deliveries=deliveries + 1)
            else:
                self._spawn(message_id, fresh)
        return claimed

    async def _exhaust(
        self, message_id: str, fields: dict[str, str], deliveries: int | None
    ) -> None:
        """MAX_DELIVERIES reached. Parse lanes: fail + dead-letter. Summarize lane: complete
        with summary_error=llm_unavailable (pages stay) + dead-letter copy (docs/05 §4)."""
        lane = self.lane.value
        count = deliveries or self.max_deliveries
        try:
            job = JobMessage.parse(message_id, self.lane, fields)
        except UnsupportedSchemaError as exc:
            await self.store.dead_letter_unparseable(
                self.lane, message_id, fields, "unsupported_schema", str(exc)
            )
            return
        with scoped(doc_id=job.doc_id, batch_id=job.batch_id, lane=lane):
            acquired = await self.store.acquire(job, self.consumer, count)
            if acquired.status is not AcquireStatus.OK:
                await self._skip(job, acquired.status, acquired.detail)
                return
            assert acquired.token is not None
            if self.lane is Lane.SUMMARIZE:
                ok = await self.store.commit_summary(
                    job,
                    acquired.token,
                    summary=None,
                    summary_error="llm_unavailable",
                    model=None,
                    prompt_version=None,
                    dead_letter_deliveries=count,
                )
                code = "llm_unavailable"
            else:
                ok = await self.store.fail(
                    job,
                    acquired.token,
                    code="max_deliveries_exceeded",
                    message=f"gave up after {count} deliveries",
                    deliveries=count,
                )
                code = "max_deliveries_exceeded"
            outcome = "exhausted" if ok else "lease_lost"
            if ok:
                DEAD_LETTERED.labels(lane=lane, code=code).inc()
            LANE_JOBS.labels(lane=lane, outcome=outcome).inc()
            logger.warning("deliveries exhausted", extra={"error_code": code, "deliveries": count})

    # --- heartbeat & shutdown ------------------------------------------------------------
    async def renew_all(self) -> None:
        for entry in list(self.inflight.values()):
            try:
                renewed = await self.store.renew(entry.job, entry.token)
            except Exception:
                logger.warning("lease renew failed", exc_info=True)
                continue
            if not renewed and not entry.lost:
                entry.lost = True
                entry.task.cancel()

    async def drain(self, grace_seconds: float) -> None:
        """Wait for in-flight jobs; then cancel the rest (their leases are released)."""
        if not self._tasks:
            return
        _done, pending = await asyncio.wait(set(self._tasks), timeout=grace_seconds)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
