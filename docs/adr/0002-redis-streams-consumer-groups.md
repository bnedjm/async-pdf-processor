# ADR-0002 — Redis Streams with consumer groups as the job queue

- **Status:** Accepted. **Amended** by [ADR-0005](0005-staged-pipeline-lanes.md) (one stream per lane) and [ADR-0006](0006-leases-and-fencing.md) (leases and fencing replace the v1 heartbeat).
- **Date:** 2026-12-07

## Context

The brief requires Redis Streams as the queue. We need each job handled by one worker at a time, horizontal scaling, survival of worker crashes, and bounded retries.

## Decision

- **Streams and consumers:** each lane has one stream read by the consumer group `workers`. A consumer is one worker process, named `{hostname}-{pid}-{rand}`. It reads with `XREADGROUP … >`, only fetching as many jobs as it has free slots.
- **Ack after commit:** delivery is at-least-once. Fencing ([ADR-0006](0006-leases-and-fencing.md)) and stage guards make the *effect* on each document happen exactly once.
- **Crash recovery:** `XPENDING … IDLE` + `XCLAIM`, gated on the job having no live lease. The delivery count Redis keeps for each pending job (`XPENDING`) enforces `MAX_DELIVERIES`, after which the job goes to `stream:dead`.
- **Transient errors** are retried inside the job with backoff first. When retries run out, the lease is released and the job isn't acked, so it comes back later as a delayed retry.
- **Stream size:** `XADD … MAXLEN ~ STREAM_MAXLEN`.
- **Upload atomicity:** jobs are enqueued in the same `MULTI` that creates the records, so there's no dual write. A reconciler covers failover edge cases.

## Alternatives considered

- **Lists (`BLMOVE`) or pub/sub:** no consumer groups, no pending-entries list, and pub/sub can lose messages.
- **Celery or RQ on top of Redis:** they hide the Streams mechanics the brief asks for, and we'd still need fencing for correctness.

## Consequences

We own about 300 lines of queue runtime (reader, heartbeat, reclaimer, reconciler). They are covered by Lua, integration and chaos tests.
