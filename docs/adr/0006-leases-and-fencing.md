# ADR-0006 — Document leases with fencing tokens

- **Status:** Accepted. Amends ADR-0002 (replaces the v1 heartbeat).
- **Date:** 2026-12-07

## Context

Consumer groups deliver each job **at least once**. When a worker is reclaimed (it died, or merely *looked* dead because of GC pauses, CPU starvation or a network partition), two workers can end up processing the same document. v1 also had a bug: its heartbeat `XCLAIM`ed with zero minimum idle time, so a paused worker that woke up could take a job back from the worker that had reclaimed it.

Idempotent rewrites don't protect against **concurrent** writers, or against a stale writer finishing last and overwriting newer state. This is the classic case for fencing tokens (Kleppmann, *How to do distributed locking*).

## Decision

- **Fence:** each document has a monotonic `fence` counter. Acquiring a lease (`lease_acquire`, Lua) atomically increments it and stores `lease:{doc} = "{consumer}|{fence}"` with a TTL.
- **Every write is fenced:** commit, fail, release and cancel run as Lua scripts that first check that the lease matches the caller's token. A worker whose lease expired or was revoked **can't change anything**.
- **Renewal is guarded:** `lease_renew` extends the lease **and** resets the stream idle time (`XCLAIM … 0 id JUSTID`, which doesn't increase the delivery count), atomically and only while the caller still holds the lease. A `LOST` result cancels the job.
- **Reclaim is gated:** the reclaimer only claims jobs idle longer than `CLAIM_IDLE_MS` with **no lease**. `XCLAIM` with a minimum idle time succeeds for at most one claimer.
- **Timing invariant**, checked when config loads: `HEARTBEAT_INTERVAL < LEASE_TTL / 2 < LEASE_TTL < CLAIM_IDLE_MS`.

## Consequences

**Benefits:**

- Each lane's *effects* on a document happen exactly once, even though delivery is at-least-once.
- Cancellation falls out naturally: revoke the lease.

**Costs:**

- Every state change runs a Lua script.
- Results pass through script arguments, bounded by `MAX_RESULT_BYTES`, i.e. at most a few milliseconds of Redis time per commit.

**Testing:** dedicated Lua tests, plus `SIGSTOP` chaos tests.
