# ADR-0007 — Sandboxed PDF parsing in killable worker processes

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

PDFs are a well-known source of parser denial-of-service: decompression bombs, cyclic or deeply nested object graphs, huge cross-reference tables. Python threads can't be killed, so `asyncio.wait_for(to_thread(...))` only stops waiting while the parse carries on using CPU and memory. Memory exhaustion then kills the whole worker container, together with every other in-flight job, and redelivery spreads the same poison file across the fleet.

## Decision

- Run every operation on untrusted PDF bytes (PyPDF text extraction, page counting, chunk splitting for Gemini) in a **`pebble.ProcessPool`**:
  - A per-task timeout that **kills** the child process.
  - Child processes recycled after `SANDBOX_MAX_TASKS` tasks.
  - Limits set when each child starts: `RLIMIT_AS`, `RLIMIT_CPU`, `RLIMIT_NOFILE`.
- Children are pure functions: bytes in, plain data out. They never get Redis, storage or LLM handles.
- Check page and output limits (`MAX_PAGES`, `MAX_RESULT_BYTES`) at the boundary.
- **Escalation:** a sandbox kill counts as a transient failure the first time. Once the delivery count reaches `SANDBOX_KILLS_BEFORE_FAIL`, the document fails permanently as `unprocessable_pdf`.

## Alternatives considered

- **A separate parser microservice per request (gVisor, Firecracker):** stronger isolation, but too much for this scope. Noted as a hardening option.
- **`multiprocessing` directly:** possible, but pebble already provides killable timeouts and recycling, both tested.

## Consequences

A bad PDF costs one child process, not a worker. Each sandbox call adds fork or IPC overhead of a few milliseconds, which doesn't matter next to parse time. Memory use must be planned: sandbox processes × the memory limit ([09 §4](../09-operations.md#4-capacity-planning)).
