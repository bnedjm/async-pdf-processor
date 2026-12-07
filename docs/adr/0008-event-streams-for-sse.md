# ADR-0008 — Per-batch Redis Streams for live updates (SSE)

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

v1 published status changes over Redis pub/sub. Pub/sub doesn't store anything: a client that is disconnected or slow misses events, and resuming isn't possible. Each SSE client also held its own subscription connection, with no upper limit.

## Decision

- Every lane commit (and every upload and cancellation) runs `XADD events:batch:{batch_id} MAXLEN ~ 1000` **in the same atomic step** as the state change. The TTL matches the batch's.
- **SSE endpoint:**
  - Sends a `snapshot` that includes `last_event_id`, then streams with `XREAD BLOCK` from that id.
  - Supports `Last-Event-ID` to resume. If the requested id has been trimmed away, it sends a new snapshot first.
  - Sends `complete` and closes once every document is terminal.
- **Capacity:**
  - SSE uses a dedicated connection pool, capped per process (`SSE_MAX_CONNECTIONS`).
  - Beyond the cap the endpoint returns `503` + `Retry-After`, and clients fall back to ETag polling.
  - The edge sets `proxy_buffering off` and long read timeouts for this route.
  - **Future option:** one multiplexed `XREAD` reader per process that fans events out to many clients.

## Consequences

**Benefits:**

- No lost updates; clients can resume.
- Events are always consistent with state, because they're written in the same atomic step.

**Costs:**

- A little extra memory per active batch (capped and expiring).
- One blocking Redis connection per SSE client until the multiplexed reader is built.
