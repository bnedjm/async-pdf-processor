# ADR-0005 — Staged pipeline with isolated lanes

- **Status:** Accepted. Amends ADR-0002 (one stream → one stream per lane).
- **Date:** 2026-12-07

## Context

v1 ran parse and summarise as one job on one stream with shared concurrency slots. That had three problems:

- **Head-of-line blocking:** PyPDF jobs that take seconds waited behind Gemini jobs sleeping on the rate limiter for minutes.
- **Wasteful retries:** a failed summary re-ran the whole parse.
- **No independent control:** the LLM-bound work couldn't be paused or scaled separately when quota ran out.

## Decision

Split the work into **three lanes**. Each lane has its own stream, the consumer group `workers`, its own concurrency and deadline, and its own metrics:

| Lane | Stream | Needs LLM |
|---|---|---|
| `parse_pypdf` | `stream:parse:pypdf` | no |
| `parse_gemini` | `stream:parse:gemini` | yes |
| `summarize` | `stream:summarize` | yes |

- **Atomic hand-off:** one fenced Lua commit saves the stage's results, enqueues the next stage, acks the current job and appends an event.
- **Placement:** `WORKER_LANES` chooses which lanes a worker runs. Compose runs all of them by default; production can run dedicated services per lane.
- **Pausing:** the LLM lanes pause when the circuit breaker is open. PyPDF parsing keeps going.

## Consequences

**Benefits:**

- Fast work is never stuck behind slow, quota-bound work.
- A summary retry never re-parses.
- Each lane can be scaled on its own.

**Costs:**

- One extra queue hop per document (sub-millisecond).
- Three streams to monitor, covered by per-lane metrics.

## Scaling path

Every lane commit is a multi-key atomic step, so we need a single-primary Redis. That primary handles far more operations than our quota-bound throughput needs. If we ever have to go beyond it, shard by `{batch_id}` hash tags: put the per-document keys and per-shard lane streams under the same tag, so each commit stays within one slot. Workers then read all the shard streams.
