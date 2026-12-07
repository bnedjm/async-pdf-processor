# Design review — async-pdf-processor specs v1

- **Reviewer stance:** principal engineer, production readiness review
- **Date:** 2026-12-07
- **Scope:** `docs/` v1 (requirements, architecture, API, data model, pipeline, configuration, plan, ADR-0001…0004)
- **Outcome:** **Changes required.** (R31 was added on 2026-12-07 at the start of M1.) All findings below were addressed in specs v2. Each row names the document or ADR that now covers it.

## What v1 got right (keep)

- **Claim-check uploads** (ADR-0001) keep PDF bytes out of Redis, and the order is right: write the object first, then publish the message.
- **Consumer groups with ack after storing results.** This is the right base for at-least-once delivery.
- **Chunked Gemini parsing with structured output** (ADR-0003). Page mapping is reliable and output stays bounded.
- **The docs are the source of truth,** with ADRs and exit criteria per milestone.
- **Failure classes are named** (transient, permanent, unexpected), and a dead-letter stream exists.

## Severity scale

| Level | Meaning |
|---|---|
| **Critical** | Data corruption, security or compliance exposure, or a single input that can take the system down. Blocks production. |
| **High** | Likely incident under normal production conditions. Must fix before GA. |
| **Medium** | Operability or product gap. Fix before or soon after GA. |
| **Low** | Polish or clarity. |

---

## Critical

| ID | Area | Finding | Resolution (v2) |
|---|---|---|---|
| R1 | Concurrency correctness | **The heartbeat could steal back a reclaimed job.** v1's heartbeat runs `XCLAIM … 0 <id> JUSTID` with zero minimum idle time. Picture a worker paused by GC, CPU starvation or a network partition: another worker reclaims its job, then the paused worker wakes up and its next heartbeat claims the job back. Now two workers process the same document at once. "Idempotent rewrite" doesn't help with *concurrent* writers: the stale worker can overwrite a `completed` document with older data. | **Leases with fencing tokens.** Every state change runs as a Lua script that first checks the lease token. The heartbeat renews the lease and resets idle time in the same atomic script, and only if the worker still holds the lease. A worker that lost its lease aborts. → [ADR-0006](../adr/0006-leases-and-fencing.md), [05 §3](../05-processing-pipeline.md#3-ownership-leases-and-fencing) |
| R2 | Availability / security | **Parser timeouts didn't stop anything.** `asyncio.wait_for(asyncio.to_thread(...))` stops *waiting*, but the thread keeps running. A malformed or malicious PDF (decompression bomb, cyclic object graph) can pin a CPU and grow memory until the container is killed by OOM, taking every in-flight job with it. Redelivery then hands the same file to the next worker, which also dies, and the failure cascades across the fleet. | **Parsing runs in a separate, disposable process** (process pool with a hard kill on timeout, memory and CPU limits, one task per process), plus caps on pages and bytes. The worker records a `sandbox_killed` reason and dead-letters the file after N kills. → [ADR-0007](../adr/0007-sandboxed-pdf-parsing.md) |
| R3 | Security | **No authentication or authorisation.** Anyone who can reach the API can upload, read any result by id and see internal queue statistics. A random id isn't access control, and ids leak through logs, browser history and referrer headers. | **API-key authentication.** Keys are stored hashed and map to a principal. Every batch and document records its owner, and reading someone else's returns 404. Admin endpoints need an admin scope. Disabling auth is only allowed when `APP_ENV=development`; startup refuses it otherwise. → [ADR-0009](../adr/0009-api-key-auth-and-ownership.md), [08](../08-security-and-privacy.md) |
| R4 | Compliance / privacy | **The LLM data policy was ignored.** Under the Gemini API terms, content sent to **unpaid** quota is used to improve Google products and may be read by human reviewers, and Google says not to submit sensitive, confidential or personal information to it. The terms also restrict apps offered to users in the EEA, Switzerland and the UK to **Paid Services**. The product owner is in the EEA (Poland). | Data-handling policy: unpaid quota only for `development` with non-sensitive samples. `production` refuses Gemini features unless the operator declares paid billing (`GEMINI_BILLING=paid`) or uses the Vertex AI backend. The UI and API show a notice about where data goes. → [ADR-0010](../adr/0010-llm-data-handling-policy.md) |
| R5 | Availability | **Upload size limits came too late.** Starlette/FastAPI parse and spool the *whole* multipart body before the handler runs, so v1's per-file check happened after the bytes were already on disk. An unauthenticated client could fill the disk or tie up workers. The doc also called the upload "streamed", which wasn't accurate. | **Layered limits:** the edge proxy's `client_max_body_size`; an ASGI middleware that checks `Content-Length` and counts bytes as they arrive (413 as soon as the limit is crossed); a multipart parser with file and field limits; and per-file checks. → [03](../03-api-spec.md#upload-limits), [08](../08-security-and-privacy.md) |
| R31 | Supply chain | **The bundled object store was end-of-life** (found at the start of M1). MinIO stopped publishing community images in Oct 2025, entered maintenance mode in Dec 2025 and was archived in Feb 2026, with unpatched CVEs. | Replaced by **SeaweedFS** (Apache-2.0, maintained) → [ADR-0011](../adr/0011-seaweedfs-replaces-minio.md). Process fix: check maintenance status before adopting any infrastructure dependency; Dependabot watches pinned images. |

## High

| ID | Area | Finding | Resolution (v2) |
|---|---|---|---|
| R6 | Consistency | **Dual write between the records and the queue.** v1 wrote the records in one `MULTI`, then ran `XADD` separately. A crash between the two leaves documents `queued` forever. Redis replication is asynchronous, so a failover can also lose writes that were already acknowledged. | **One `MULTI` that includes the `XADD`** (needs a single-primary Redis). A **reconciler** scans an index of in-flight documents and re-enqueues stuck ones. Stage guards make duplicate jobs harmless. → [05 §6](../05-processing-pipeline.md#62-reconciler), [04](../04-data-model.md) |
| R7 | Data durability | **Redis memory policy wasn't specified.** Under any `allkeys-*` eviction policy, Redis silently evicts stream entries, results and leases when memory runs short. That loses work without a trace. | **Required Redis settings:** `maxmemory-policy noeviction`, a `maxmemory` budget, AOF `everysec`, ACL users per service, TLS in production, and memory alerts. Result size is capped. → [09 §5](../09-operations.md#5-redis-production-settings) |
| R8 | Throughput / isolation | **Head-of-line blocking.** One stream and one set of slots meant PyPDF jobs (seconds) waited behind Gemini jobs sleeping on the rate limiter (minutes). Also, a failed summary forced a full re-parse on redelivery. | **Staged pipeline with three lanes**, each its own stream and consumer group: `parse_pypdf`, `parse_gemini`, `summarize`. Lanes scale and pause independently, and a summary retry never re-parses. → [ADR-0005](../adr/0005-staged-pipeline-lanes.md) |
| R9 | Realtime correctness | **Pub/sub drops events,** so clients miss updates while reconnecting. Every SSE client also held its own pub/sub connection, with no upper bound. | **Per-batch event streams** (`XADD` inside the commit script) with `Last-Event-ID` resume, a cap on SSE connections per process, and `503` + `Retry-After` so clients fall back to polling. → [ADR-0008](../adr/0008-event-streams-for-sse.md) |
| R10 | Quota management | **The limiter only covered requests per minute.** Gemini enforces **RPM, TPM (input tokens) and RPD** per *project*, not per key, and RPD resets at **midnight Pacific time**. A fixed window also allows bursts at the minute boundary and depends on each host's clock. 429 storms burn redeliveries. | **Atomic Lua token buckets** for RPM and TPM, using Redis `TIME` so host clocks don't matter. An RPD counter keyed by the Pacific-time date. A shared **cooldown and circuit breaker** pauses the LLM lanes (no new reads) instead of burning deliveries. Real usage from response metadata corrects the TPM bucket. → [05 §8](../05-processing-pipeline.md#8-llm-platform) |
| R11 | LLM robustness | **`finish_reason` wasn't handled.** `MAX_TOKENS` truncates the JSON output, and v1 would misclassify that as a bad response. `SAFETY`, `RECITATION` and `PROHIBITED_CONTENT` weren't mapped to anything. | `MAX_TOKENS` → split the chunk in half and retry. Safety-type reasons → permanent `llm_blocked`, recording the per-page outcome where possible. → [05 §7.2](../05-processing-pipeline.md#72-gemini-lane-parse_gemini) |
| R12 | Resource bounds | **No limit on work per document.** A 2,000-page PDF meant about 200 Gemini calls, multi-MB Redis values and enormous `GET` responses. | Caps: `MAX_PAGES` (300), `MAX_RESULT_BYTES` (10 MB), Gemini page budget. Pages are paginated (`/documents/{id}/pages`), and the combined Markdown is a separate download. → [03](../03-api-spec.md) |
| R13 | Security | **Untrusted output was rendered.** Markdown derived from the PDF or the LLM is shown in the browser, which is stored XSS if raw HTML is allowed. Text inside a PDF can also steer the summary (prompt injection). | The UI renders Markdown with raw HTML off, sanitises links and sends a strict CSP. Prompts tell the model to treat the document as data, outputs are typed as untrusted and never executed, and the remaining risk is documented. → [08](../08-security-and-privacy.md) |

## Medium

| ID | Area | Finding | Resolution (v2) |
|---|---|---|---|
| R14 | API semantics | Uploads weren't idempotent: a client retry led to duplicate processing and wasted quota. | `Idempotency-Key` header, with the result stored per principal for 24 h. → [03](../03-api-spec.md#idempotency) |
| R15 | Load management | No backpressure and no per-client rate limits. | Per-principal token bucket (`429`), plus a queue-depth threshold that sheds load (`503` + `Retry-After`). `RateLimit-*` headers. |
| R16 | Privacy / product | No deletion, erasure or cancellation; retention relied on TTL alone. | `DELETE /documents/{id}` and `DELETE /batches/{id}` cancel in-flight work through fencing and erase the Redis data and stored object. → [03](../03-api-spec.md) |
| R17 | Observability | Logs only: no metrics, traces, SLOs, alerts or runbooks. | New [09 — Operations](../09-operations.md): SLOs, Prometheus metrics, OpenTelemetry traces carried through stream messages, alert rules, runbooks, and an optional observability Compose profile. |
| R18 | API consistency | A custom error format, and ambiguous codes ("413 / 422"). | **RFC 9457 Problem Details** (`application/problem+json`) with a fixed status table. |
| R19 | Data integrity / security | No integrity check, no encryption at rest, and one root MinIO credential shared by everything. | SHA-256 computed during upload and checked by the worker. Server-side encryption. Separate least-privilege MinIO users for the API (`put`) and the worker (`get`/`delete`). |
| R20 | Reproducibility | Model, prompt and parser versions weren't recorded. | `model`, `prompt_version` and `parser_version` are stored on each document and returned by the API. |
| R21 | Runtime hardening | Development and production configs were mixed (MinIO console and Redis ports exposed). No container hardening. | A base Compose file plus a development override and a production profile. Non-root users, read-only filesystem, all capabilities dropped, `no-new-privileges`, CPU and memory limits, internal networks, secrets read from `*_FILE`, images pinned by digest. |
| R22 | Delivery | No CI, lockfile, type checking, dependency or image scanning, contract tests, load tests or chaos tests. | New [10 — Testing & delivery](../10-testing-and-delivery.md). The GitHub Actions pipeline runs the **full Compose stack end to end**, which also covers what can't be tested in the author's sandbox. |
| R23 | Evolvability | `schema_version` existed, but nothing said what happens on a mismatch. During a rolling deploy, unknown versions could crash workers. | Workers accept versions N and N-1. Unknown versions are dead-lettered with `unsupported_schema` instead of crashing. |
| R24 | Liveness | No overall job deadline: retry loops plus limiter waits could hold a slot for hours. | Per-lane deadlines (`*_DEADLINE_SECONDS`). Exceeding one counts as a transient failure, which leads to redelivery and eventually the dead-letter stream. |

## Low

| ID | Finding | Resolution |
|---|---|---|
| R25 | `attempts` duplicated Redis's delivery count and its meaning was unclear. | Replaced by `fence` (the lease epoch) and `deliveries` (from the pending list). |
| R26 | Polling had no caching semantics. | `ETag` + `If-None-Match` → `304`. `Cache-Control: no-store` on results. |
| R27 | UUIDv4 ids have no order, which hurts debugging and listing. | UUIDv7. |
| R28 | No batch history for the UI. | `GET /batches` with cursor pagination, scoped to the caller. |
| R29 | Summary size thresholds were in characters, not tokens. | Keep the character heuristic for planning, but calibrate it from the `usage_metadata` of real calls. Documented as an approximation. |
| R30 | `LocalStorage` doesn't enforce retention. | Allowed only in development; the production profile refuses it. |

## Open questions for the product owner — answered 2026-12-07

1. **Gemini billing for production.** → **Stay on the free tier for now.** Recorded in ADR-0010 together with the operating constraints (public or non-sensitive documents only, explicit production override, when to revisit).
2. **Who are the users?** → **API keys for now.** OIDC to be revisited when external users arrive (ADR-0009).
3. **Retention.** → **24 h for both** results and uploads. Because S3 lifecycle rules only work in whole days, the 24 h upload retention is enforced by an object sweeper, with a lifecycle rule as backup ([05 §6.1](../05-processing-pipeline.md#61-object-sweeper)).
