# 07 — Implementation plan

- **Plan version:** v2. It was reworked after the [principal design review](reviews/2026-12-07-principal-design-review.md) to reach a production-grade bar.
- **Approach:**
  - The milestones follow the brief's priority order. Correctness, security and delivery practices are built in from M1 rather than added at the end.
  - Each milestone leaves `main` releasable, demoable and green in CI.
  - Every milestone ends with a short status note to the product owner.

## Overview

| Milestone | Theme | Brief priority | Review findings closed |
|---|---|---|---|
| M0 | Specs, review, plan ✅ | — | all (design) |
| M1 | Foundations & delivery pipeline | 1 | R3, R7, R18, R19, R21, R22 |
| M2 | Ingestion API | 1, 3 | R5, R6 (create), R12 (API), R14, R15, R16, R26, R27, R28 |
| M3 | Lane runtime & PyPDF lane | 2, 3 | R1, R2, R8, R23, R24, R25 |
| M4 | Recovery & failure handling | 3 | R6 (reconciler), R16 (cancel path) |
| M5 | LLM platform & summarize lane | 4 | R4, R10, R11 (summary), R20, R29 |
| M6 | Gemini parse lane | (parser 2) | R11, R12 (LLM) |
| M7 | Realtime, observability, developer experience | display | R9, R17 |
| M8 | Frontend | 6 | R13 (UI) |
| M9 | Production readiness | all | verification of everything |

---

## M0 — Specs, review, plan ✅

- **Deliverables:** `docs/` v2, ADR-0001…0010, the design review.
- **Exit:** the product owner approves (including the open questions in the review).

## M1 — Foundations & delivery pipeline ✅ (PR #1)

> **Delivered 2026-12-07.** CI is fully green, including the Compose stack end to end, and **the product owner's local run is healthy**. The ten issues found along the way, three of them only on the product owner's machine, and the resulting process changes are in the [M1 retrospective](reviews/2026-12-07-m1-retrospective.md). Items carried into later milestones are listed there in §4.

**Deliverables:**

- **Project setup:** repo layout ([02 §5](02-architecture.md#5-repository-layout)), `uv` project and lockfile, ruff, mypy strict, pre-commit.
- **Config:** `config.py` with profiles, `*_FILE` secrets and the production startup guards.
- **Observability base:** JSON logging with redaction, request ids, Prometheus metrics base, optional OpenTelemetry setup.
- **API skeleton:**
  - Domain errors mapped to RFC 9457 problem responses.
  - App factory and health endpoints.
  - API-key authentication: `api_keys` file, hashed keys, scopes, reload when the file changes, dev bypass, plus `scripts/create_api_key.py`.
- **Redis:** client factory (ACL users, TLS), Lua loader with `NOSCRIPT` recovery.
- **Storage:** `Storage` protocol; `S3Storage` (bounded thread pool, SHA-256, server-side encryption); `LocalStorage` (development only).
- **Containers:**
  - Hardened `backend/Dockerfile`: multi-stage, non-root, runs on a read-only filesystem, has a health check.
  - Compose: `docker-compose.yml` (base), override (development), `compose.prod.yml` (production).
  - `infra/redis/redis.conf` + ACL file.
  - `infra/storage/`: SeaweedFS identities template (api and worker identities scoped to the bucket), bucket created at startup, TTL backup.
  - `infra/nginx` edge.
- **CI:** GitHub Actions `ci.yml` with lint, types, tests (Redis service; S3 via moto), pip-audit, hadolint, image build and trivy, gitleaks.

**Exit criteria:**

- CI green on GitHub.
- `docker compose config` validates for every profile.
- `/health/ready` returns `ok` locally (native Redis) and in CI (the full stack).
- Production refuses to start with auth disabled or default credentials (tested).

## M2 — Ingestion API ✅ (PR #2)

> **Implementation notes (2026-12-07):**
> - **Security ordering:** the upload route parses its own form, so the API key and the rate limit are checked **before** any body byte is read. FastAPI's `File()` parameters would spool the whole body first. As a result, a replayed idempotent request still costs one rate-limit token (documented in [03](03-api-spec.md#admission-control)).
> - **Bug caught before Docker:** Lua scripts call `TIME`, which the restricted Redis ACL users lacked (`@fast` only), so every upload would have failed in the stack. Fixed with `+time`. `tests/integration/test_acl.py` now runs the API flow as a Redis user built from the real ACL file, and CI's end-to-end job now uploads, reads and deletes through the edge.
> - **Ahead of plan:** `cancel_document` (planned for M4) is implemented and used by `DELETE`. Consumer groups are created at id `0` (not `$`), so no job can be skipped whichever process starts first.
> - **Spool:** uploads above 1 MB spool to a dedicated `TMPDIR` volume instead of the small `/tmp` tmpfs.


**Deliverables:**

- **Upload path:**
  - Request-size middleware: `Content-Length` check and byte counting as the body arrives.
  - Multipart limits; file checks (`%PDF-` signature, size, filename sanitising).
  - Admission control: per-principal token bucket, lane backlog shedding.
  - Idempotency keys.
  - Storage upload with SHA-256.
  - **One `MULTI` that creates the records and `XADD`s the jobs and events.**
- **Reads:**
  - Document (with ETag), pages (paginated), content download.
  - Batch, batch list (cursor).
  - `/parsers`.
- **Deletion:** `DELETE` document and batch (erasure; in-flight cancellation is completed in M4).
- **Ids:** UUIDv7.

**Exit criteria:**

- API tests for every row of the [03](03-api-spec.md) status table.
- 50 parallel uploads → 50 × `202`, exactly 50 jobs, no partial records.
- An oversized body is rejected **before** it's fully read (asserted with a slow streaming client).
- Idempotent replay and mismatch both behave as specified.
- schemathesis is green.

## M3 — Lane runtime & PyPDF lane ✅ (PR, 2026-12-07)

> **Implementation notes:**
> - **Exit criteria met:**
>   - Two real worker processes (`python -m app worker`) complete batches end to end.
>   - Duplicate deliveries change nothing.
>   - Corrupt and encrypted PDFs end `failed` and are dead-lettered.
>   - A stale fence can't write, and a lost lease never re-claims.
>   - A decompression bomb, a 1 GiB allocation, a busy loop and a hard crash are all contained by the sandbox.
> - **The M2 lesson applied:** `test_acl.py` now also runs the **worker** as a Redis user built from the real ACL file, exercising every pipeline Lua script and stream command.
> - **Samples:** `samples/` holds five PDFs from py-pdf/sample-files (CC BY-SA 4.0, see `samples/ATTRIBUTION.md`): 4- and 117-page text documents, an office file, an image-only PDF, and a password-protected PDF. CI's end-to-end job processes two of them in Docker.
> - **Deferred, as planned:** reclaiming released jobs (M4), real summaries (M5), the Gemini parse lane (M6).


**Deliverables:**

- **Lane runner:** reader that fetches only for free slots; per-lane concurrency and deadlines; consumer naming; group creation; graceful shutdown.
- **Lua scripts:** `lease_acquire`, `lease_renew`, `commit_parse`, `commit_summary`, `release_lease`, `fail_document`. Stage guards and schema N/N-1 handling.
- **Heartbeat:** lease renewal and liveness key.
- **Sandbox:** pebble process pool with resource limits, hard kill and recycling.
- **PyPDF parser.**
- **Summarize lane:** stub that commits `summarizer_unavailable` until M5.
- **Events:** written by the commit scripts.
- **Samples and fixtures:** public-domain sample PDFs plus the malicious fixture corpus.

**Exit criteria:**

- Integration test: API with two worker processes on real Redis 7; three PDFs reach `completed` with correct per-page text.
- Lua tests: a stale fence can't write; renewing a lost lease returns `LOST` and doesn't reclaim the job.
- Sandbox test: a decompression bomb is killed within the timeout and the worker survives.

## M4 — Recovery & failure handling ✅ (PR, 2026-12-07)

> **Implementation notes:**
> - **Exit criteria met:**
>   - `tests/integration/test_chaos.py` runs real `python -m app worker` processes with compressed timings (lease 2.5 s, claim after 3 s) on a 234-page PDF:
>     - `kill -9` mid-parse → reclaimed and completed with exactly one `summarizing` event.
>     - `SIGSTOP` past the lease → the resumed worker's commit is rejected, and the document, its fence and `updated_at` stay untouched.
>     - `DELETE` mid-parse → erased, nothing pending, nothing resurrected.
>   - `tests/integration/test_recovery.py` covers exhaustion (parse → `failed/max_deliveries_exceeded` + `stream:dead`; summarize → `completed` + `llm_unavailable` + a dead-letter copy), the reconciler re-driving a dropped job, the sweeper, leader election and consumer cleanup.
> - **Found while testing:** the reclaimer and maintenance were implemented but never called from the worker's loop; only the chaos test with real processes showed it (the in-process tests called them directly). They now run from the heartbeat loop.
> - **Additions beyond the plan:**
>   - Consumer cleanup (`XGROUP DELCONSUMER` for long-idle consumers with nothing pending), since each worker start creates a new consumer.
>   - Replay is a Lua script and refuses while a lease is held (`409`).
>   - Readiness executes a script; the Redis ACL rules moved from the entrypoint into `docker-compose.yml`, so changing them recreates Redis (the stale-ACL failure from the M3 local run).
>   - 500 responses carry the `request_id`; `scripts/demo.sh` and zsh-safe README commands.
> - **Changed:** `scripts/dlq.py` was dropped. The admin endpoints plus `docs/runbooks/dead-letters.md` cover listing and replay with `curl`, without a second client to maintain.
> - **Deferred:** the circuit state in `/admin/queues` is always `closed` until the breaker lands in M5.


**Deliverables:**

- **Reclaimer:** `XPENDING IDLE` → check the lease → `XCLAIM`, with the max-delivery rules per lane.
- **Dead letters:** `stream:dead`; admin endpoints (`/admin/queues`, dead-letter list and replay); `scripts/dlq.py`.
- **Reconciler:** leader election and the `idx:inflight` sweep.
- **Cancellation:** `cancel_document` script wired into `DELETE`.
- **Error taxonomy:** complete, with sandbox-kill escalation.

**Exit criteria (chaos tests):**

- `kill -9` during a parse → the job is reclaimed and completed **exactly once** (fence = 2, the final state is correct).
- `SIGSTOP` past the lease → the resumed worker's commit is rejected.
- A job that always crashes → `failed/max_deliveries_exceeded` and present in `stream:dead`.
- Deleting mid-parse → status `cancelled`, then erased, and the worker aborts.
- A job artificially dropped → the reconciler re-drives it.

## M5 — LLM platform & summarize lane ✅ (PR, 2026-12-08)

> **Implementation notes:**
> - **Exit criteria:**
>   - Fake-client tests (`tests/integration/test_llm.py`, `test_summarizer.py`) run against real Redis with a fake provider returning real SDK types: 429 with `RetryInfo` then success; the circuit opening after the threshold, the lane pausing (not even reading), the half-open probe (exactly one of three callers gets it) and closing; two workers with three tasks each never exceeding RPM or TPM together (randomised costs, three seeds); the map-reduce split covering every page once, in order, within budget; `SAFETY` → `llm_blocked`.
>   - **Live smoke test** (`tests/live/test_gemini_live.py`, marker `live`, excluded by default): summarises the 4-page public sample with the real API. Run locally with `GEMINI_API_KEY=... uv run pytest -m live tests/live`, or nightly via `.github/workflows/live.yml` once the repository secret `GEMINI_API_KEY` exists.
>   - **Verified live end to end (2026-12-08, product owner's machine, Docker Compose):** both samples completed with real summaries in one call each: English for the 4-page sample, German for the 117-page thesis, both in the prompt's format (3-sentence overview + 5–6 bullets), with model and prompt version recorded.
> - **Incident during the live run:** `gemini-3.1-flash-lite` returned `503` "high demand" for every request (confirmed with a direct `curl`). The app behaved as designed: circuit open, lane paused, documents kept in `summarizing`. The default model became `gemini-3.5-flash-lite` ([ADR-0012](adr/0012-default-model-gemini-3-5-flash-lite.md)).
> - **For M8:** summaries can contain LaTeX math (`$\mathbb{R}^3$` in the thesis summary): the UI's Markdown renderer needs math support (KaTeX) or must show it as plain text.
> - **Found while testing:**
>   - The reduce step recursed forever when two part summaries were together larger than the single-pass limit. Two summaries are now always combined directly.
>   - The SDK (3.7) sends through `httpx2`, not `httpx`, so network errors slipped past the transient mapping. Both are mapped now.
>   - The first local run against Google (503 "high demand") showed two requests from one worker going out together as the half-open probe: the probe was owned per worker. It is owned per request now, and other requests re-check every second while it runs instead of waiting out the probe's TTL.
>   - The first fix for that imported `httpx`, which is only a dev dependency: the worker image crashed at import (CI e2e and the first local run). Both modules are now optional imports, and CI imports the app with runtime dependencies only.
> - **Changed from the plan:**
>   - Temperature stays at the provider default (Google's Gemini 3 guidance), not 0.
>   - The retry loop is hand-written instead of `tenacity` (see 05 §8.4).
>   - Prompts live in `app/llm/prompts/`, so they ship inside the package.
>   - With a key configured, the Gemini **parser** is still refused (`422`) until M6, so uploads can't wait in an unconsumed lane.
> - **Additions:** `LLM_MAX_WAIT_SECONDS`, `GEMINI_THINKING_LEVEL`, `SUMMARY_MAP_CHUNK_TOKENS`, `SUMMARY_MAX_OUTPUT_TOKENS`; metrics `llm_*` and `lane_paused`; LLM lanes stop reclaiming while the circuit is open; `scripts/demo.sh` shows status counts.
> - **Set before relying on it:** `GEMINI_RPM` / `GEMINI_TPM` / `GEMINI_RPD` to the limits AI Studio shows for your project (`docs/runbooks/gemini.md`).


**Deliverables:**

- **`GeminiClient`:** AI Studio and Vertex backends; maps errors and `finish_reason` values to our error classes; retries honouring the provider's delay; reconciles token usage.
- **Rate limits:** Lua token buckets for RPM and TPM; RPD counter keyed by the Pacific-time date.
- **Circuit breaker:** with a half-open probe; lanes pause while it's open.
- **Data policy guard:** the `GEMINI_BILLING` and production rules, plus the data notice in `/parsers`.
- **Prompts:** versioned files (`prompts/summary_v1.md`); `model` and `prompt_version` recorded.
- **Summarizer:** single pass and map-reduce, plus empty-text handling.

**Exit criteria:**

- Fake-client tests cover:
  - 429 with retry info, then success.
  - The circuit opening, then pausing a lane, then the half-open probe.
  - Two simulated workers never exceeding RPM or TPM together (property test against Redis).
  - The map-reduce split.
  - `SAFETY` → `llm_blocked`.
- **Live smoke test passes** with a real key: run by you locally or by CI nightly.

## M6 — Gemini parse lane ✅ (PR, 2026-12-08)

> **Implementation notes:**
> - **Exit criteria (fake model, real sandbox and Redis, `tests/integration/test_gemini_parser.py`):** the fake reads each PDF chunk it receives (pypdf), so numbering is checked end to end.
>   - 25 pages → chunks 1–10, 11–20, 21–25, mapped back to document positions.
>   - A wrong page count → one retry, then per-page calls.
>   - Wrong numbering → the retry succeeds.
>   - `MAX_TOKENS` → the chunk is split until it fits.
>   - An oversized chunk → halved by bytes; a single oversized page → `page_too_large`.
>   - Every page blocked → `llm_blocked`; some blocked → `page_blocked` / `page_recitation` warnings.
>   - Upload → lane → `summarizing` with Markdown pages, through the real `ParseHandler`.
> - **Live smoke test:** `test_real_markdown_parse_of_a_public_sample` (marker `live`) parses the 4-page sample. **Run it on the product owner's machine before merging** (this sandbox can't reach Google).
> - **Changed from the plan:**
>   - Per-page fallback calls ask for plain Markdown instead of JSON, so truncated pages stay usable.
>   - A chunk rejected with `400` also falls back to per-page calls.
>   - `parser_version` carries model and prompt version (`gemini/<model>/parse/v1`), because the document's `model`/`prompt_version` fields belong to the summary.
> - **Refactor:** PyPDF's validation moved into `open_reader`, shared with the Gemini splitter.
> - **New setting:** `GEMINI_OUTPUT_TOKENS_PER_PAGE` (2048). `GEMINI_PARSE_LANE_IMPLEMENTED` is now `True`; it is kept as a switch.


**Deliverables:**

- Sandboxed chunk planning: by page count and by bytes, plus a single-page size check.
- Structured output, validation, retrying a chunk once, falling back to one call per page.
- `MAX_TOKENS` splitting, per-page safety fallback with warnings.
- Chunks processed in parallel through the limiter; enforcement of `MAX_RESULT_BYTES`.

**Exit criteria:**

- Fake-client tests:
  - 25 pages → chunks of 10, 10 and 5, numbered correctly.
  - A wrong count → fallback.
  - `MAX_TOKENS` → split.
  - An oversized chunk → halved.
  - Every page blocked → permanent error.
- **Live smoke test:** the sample PDFs produce sensible Markdown.

## M7 — Realtime, observability, developer experience ✅ (PR, 2026-12-08)

> **Implementation notes:**
> - **Exit criteria:**
>   - **SSE** (`tests/integration/test_sse.py`, against a real uvicorn server because httpx's ASGI transport buffers whole responses): snapshot → events → `complete`; resume after a disconnect delivers exactly the stream's entries after the id, in order. Also covered: resume from trimmed history (snapshot first), resume into a finished batch, pings, a deleted batch, the connection cap and ownership. CI also streams through the nginx edge.
>   - **Dashboard:** CI brings up the `observability` profile and checks Prometheus targets (API and worker) are up, the alert rules load, the dashboard is provisioned, Grafana queries Prometheus, and traces from both services reach Jaeger.
>   - **Demo script:** green in CI since M4.
> - **Bugs found and fixed:**
>   - `GET /batches/{id}` read the state before `last_event_id`: a client resuming from that id could miss an event. The id is now read first.
>   - Trim detection: `XTRIM` doesn't update `max-deleted-entry-id` on Redis 7.0; detection now uses `entries-added` − `length`.
>   - Resume checked for completion before replaying, which dropped the missed events of a finished batch.
>   - Grafana's data volume was mounted at a path the image doesn't own (crash loop in CI).
>   - **The edge resolved `api` once at startup:** after `api` was recreated with a new IP (as the runbooks' `--force-recreate api worker` does), nginx kept proxying to the dead address (502, or hangs). CI's observability step caught it. The edge now re-resolves through Docker's DNS (`server api:8000 resolve`, nginx ≥ 1.27.3), and every request in that CI step has a time limit.
> - **Changed from the plan:**
>   - Request spans come from **FastAPI's native OpenTelemetry** (0.165) instead of our own middleware span, which would have duplicated them.
>   - The trace parent lives on the document instead of in each job message (09 §1).
>   - Queue gauges are cleared when a worker loses leadership.
>   - `scripts/dlq.py` stays dropped (M4); `llm-quota-exhausted.md` is part of `gemini.md`.
> - **Developer experience:** runbooks (queue stalled, poison PDFs, Redis memory, secret rotation); a Postman collection (`postman/`); the README rewritten (quick start, Gemini key and limits, API usage including SSE, architecture, observability, troubleshooting, project layout).
> - **CI:** gitleaks findings are now reported as annotations (rule, file, line). One false positive (the local Grafana's default password in a CI check, removed in the next commit) is recorded in `.gitleaksignore`.
> - **Not included:** a Redis exporter (it needs its own Redis user with `INFO`); `RedisMemoryHigh` stays documented for production.


**Deliverables:**

- **SSE:** reads the per-batch event stream with `XREAD`; snapshot handling; `Last-Event-ID` resume; pings; connection cap → `503`.
- **Metrics:** the full catalogue ([09 §1](09-operations.md#1-telemetry)), with queue gauges sampled by the leader.
- **Tracing:** carried from the upload through the stream messages to the workers.
- **`observability` Compose profile:** Prometheus, Grafana dashboard, alert rules.
- **Developer experience:**
  - Runbooks.
  - `scripts/demo.sh` (curl).
  - Postman collection.
  - Full `README.md`: quick start, how to get the Gemini key and set the limits, the demo, architecture overview, troubleshooting.

**Exit criteria:**

- SSE tests: snapshot → events → `complete`; resume after a disconnect with no gaps.
- The dashboard loads in the profile.
- The demo script is green in CI end to end.

## M8 — Frontend ✅ (PR, 2026-12-08)

> **Implementation notes:**
> - **Exit criteria:**
>   - `tsc` (strict, `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`), ESLint (`strictTypeChecked` + React hooks, `dangerouslySetInnerHTML` forbidden) and Vitest are green: 55 tests, including 16 XSS fixtures plus `safeUrl` cases, the SSE parser, resume with `Last-Event-ID`, fallback to ETag polling, and live component updates.
>   - The Playwright smoke test (upload → completed → read pages → reload keeps key and batch, no console errors) runs in the CI e2e job against the Compose edge. It also checks the edge's CSP and cache headers.
> - **Design:** a "light table" — a cool work surface with documents as white sheets, a sans for the interface and a serif for document content (both self-hosted), and one distinctive element, the **page strip**: one mark per page, used to navigate (keyboard: one tab stop, arrow keys, Home/End, PageUp/PageDown), with pages that have warnings marked.
> - **Backend additions:**
>   - `GET /parsers` returns `limits`, so the UI checks selections against the server's real limits.
>   - `GET /batches/{id}` has `ETag` and `304`, for the polling fallback.
> - **Live updates:** SSE over `fetch` (`EventSource` can't send `Authorization`). On a drop it reconnects with `Last-Event-ID` and the server's `retry` (exponential backoff, max 30 s). It switches to ETag polling on `503 sse_capacity` or after 3 failed connections. Document events carry only changed fields, so at `summarizing`/`completed`/`failed` the UI fetches the full document.
> - **Serving:** the edge image builds the frontend (multi-stage, `infra/nginx/Dockerfile`). Its build context is filtered by `Dockerfile.dockerignore`, so `secrets/` never reaches the Docker daemon. The CSP no longer needs `'unsafe-inline'`. Hashed assets are cached for a year; the HTML shell is revalidated.
> - **Found during the build:**
>   - React's hook rules flagged state resets in effects; the components are now keyed by batch and document id instead.
>   - Screenshots showed three problems: the history didn't refresh when a batch finished; plain text was wrapped twice; the parser labels repeated themselves.
>   - The tests showed that a one-file batch repeated the filename in two headings.
> - **Not included:** LaTeX is shown as text (a math renderer would need more CSS and fonts; revisit if users ask). There's no upload progress bar (fetch has no upload progress; uploads are ≤ 100 MB on a local edge).


**Deliverables:**

- **Stack:** Vite + React + TypeScript (strict).
- **Screens and flows:**
  - API-key entry (kept in session storage).
  - Data notice from `/parsers`.
  - Drag-and-drop multi-file upload, with client-side checks that mirror the server limits.
  - Parser picker.
  - Batch history (`GET /batches`).
  - Batch view: one card per document with a progress badge, the summary, and paginated pages.
- **Live updates:** fetch-based SSE with `Last-Event-ID` resume, falling back to polling with `ETag`.
- **Safe rendering:** Markdown via `react-markdown` + `remark-gfm` with no raw HTML and sanitised links; plain text for PyPDF.
- **Accessibility:** keyboard navigation, ARIA live region for status changes.
- **Serving:** the edge serves the build with CSP.

**Exit criteria:**

- `tsc`, eslint and vitest green, including XSS fixture tests.
- Playwright smoke test (upload → completed) green in the CI end-to-end job.

## M9 — Production readiness ✅ (PR, 2026-12-09)

> **Implementation notes:**
> - **Load test** ([results](reviews/2026-12-08-load-test.md), `scripts/loadtest.py`): every SLO met at 50 concurrent uploads and 500 readers per replica, judged server-side from the API's own histogram, with a check that the load generator kept its schedule. It found:
>   - The Redis pool failed reads with **500** under bursts (`MaxConnectionsError`). Now a blocking pool (`REDIS_POOL_TIMEOUT_SECONDS`), and Redis being unavailable answers 503 with `Retry-After`.
>   - The auth dependencies ran in a thread each (4 hops per request), and the principal they bound never reached the logs. Now `async`.
>   - Histogram buckets missed the SLO thresholds (0.3 s, 1.5 s), so alerts interpolated.
> - **Security pass** ([results](reviews/2026-12-08-security-pass.md)): an audit trail for upload and delete; a client IP the client can't choose; memory and process limits on every container; the edge image scanned too, which found HIGH and CRITICAL CVEs because its base, `nginxinc/nginx-unprivileged`, is archived (now `nginx/nginx-unprivileged:1.30-alpine`); SBOMs; weekly CI; pinned Redis; Dependabot for npm and the edge.
> - **Data loss on Redis restart, found by the restore rehearsal.** Redis 7.4 replays the AOF's `MULTI`/`EXEC` blocks as the `default` user and re-checks ACLs at `EXEC`; with that user disabled, every Lua script's effects and `XREADGROUP`'s bookkeeping were dropped on load. Bisected in CI by ACL shape and workload. The default user now has a password nobody knows instead of being disabled, and CI restarts Redis and checks the data survives.
> - **Review against the brief and the requirements** ([results](reviews/2026-12-08-traceability-review.md)): every item traced to code and evidence; one doc/code mismatch fixed (unsupported job schema), and the deploy order for schema changes written down.
> - **Operational readiness:** `infra/observability/alerts.test.yml` fires every alert on purpose and checks the quiet cases (promtool in CI). `scripts/redis_backup.sh` and its [runbook](runbooks/redis-backup-restore.md), rehearsed in CI: restart, backup, volume loss, restore, byte-for-byte check. docs/09 §6 no longer claims off-host snapshots that didn't exist.
> - **First live run:** [11 — Go-live](11-go-live.md): checklist, known limitations, next steps.
> - **Not included:** an independent review by someone other than the author (offered separately), the 1 h soak, and SSE under load.

**Plan:**


- **Load test** against the SLOs; tune pool sizes and concurrency; record the results in `docs/reviews/`.
- **Security pass:** go through the threat-model checklist; scans clean; confirm the production startup guards.
- **Independent code review:** a fresh reviewer checks the code against the specs and the brief; every finding is fixed or recorded as an accepted risk.
- **Operational readiness:** alerts tested by firing them on purpose, runbooks walked through, backup and restore rehearsed on Redis.
- **First live run with you:** a checklist plus a section on known limitations and next steps:
  - OIDC
  - OCR fallback for pages without text
  - Redis Cluster sharding by lane
  - Kubernetes manifests

---

## Verification matrix

| What | Author's sandbox (Redis 7 native, PyPI and npm; no registries, no Gemini) | GitHub CI | You (live) |
|---|---|---|---|
| API, auth, limits, idempotency | ✅ | ✅ | — |
| Lua scripts, lanes, fencing, chaos | ✅ real Redis 7 | ✅ | — |
| S3 storage | ✅ moto | ✅ SeaweedFS (end to end) | ✅ |
| Sandbox / malicious corpus | ✅ | ✅ | — |
| Docker images, Compose, edge, end to end | ⚠️ config validation only | ✅ full stack | ✅ |
| Gemini parse and summary | ✅ fake client | ✅ fake + nightly live (if the secret is set) | ✅ **with your key** |
| Frontend | ✅ build, unit tests, run against the local API | ✅ Playwright | ✅ |

## Working agreements

- Conventional commits. Each milestone is delivered as one or more PRs into `main` with CI green.
- Specs change in the same PR as the behaviour they describe. New decisions get a new ADR.
- Risks or scope changes found during implementation are raised with you immediately, not at the end of a milestone.
