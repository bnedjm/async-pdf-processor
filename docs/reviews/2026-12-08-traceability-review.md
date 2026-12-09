# Review against the brief and the requirements — 2026-12-08 (M9)

Every requirement in [01](../01-requirements.md) traced to where it is implemented and what
proves it. Done by the author (the same agent that wrote the code), so it checks
coverage and consistency rather than giving a fresh pair of eyes; an independent review
is offered in the M9 notes.

**Result:** every requirement is implemented and has automated evidence. One inconsistency
between the docs and the code was found and fixed (the docs were wrong, not the code). The
load test and the security pass found eight further issues, all fixed; see their reports.

## The brief

| Brief | Status | Where |
|---|---|---|
| Upload one or more PDFs, from a website or Postman/cURL | Done | `POST /api/v1/documents`; the UI (M8); `postman/`; `scripts/demo.sh` |
| Per-upload parser choice: PyPDF (text) or Gemini (Markdown) | Done | `parser` form field; `GET /parsers` |
| Per-page content and one summary per file, stored in Redis | Done | `pages`, `content`, `summary` on the document; Redis with TTL |
| Asynchronous, Redis Streams as the queue | Done | Three lanes plus `stream:dead` (ADR-0005) |
| Results shown when ready (polling, WebSockets or SSE) | Done | SSE with resume, ETag polling fallback (ADR-0008) |
| Docker Compose | Done | `docker-compose.yml`, run end to end in CI |
| Priority 5, GPT-5 Mini OCR | Out of scope | ADR-0004; listed under next steps |
| Model `gemini-3.1-flash-lite` | Changed | Default `gemini-3.5-flash-lite` after 3.1 was overloaded (ADR-0012); configurable |

## Functional requirements

| ID | Implementation | Evidence |
|---|---|---|
| FR-1 Upload 1..N with a parser | `api/routes/documents.py`, `services/ingest.py` | `test_upload.py` (multi-file, limits, whole-request validation) |
| FR-2 `202` with batch and document ids | `UploadResponse` | `test_upload.py`, `test_openapi_contract.py`, CI smoke |
| FR-3 Per-page content: text (PyPDF), Markdown (Gemini) | `parsers/pypdf_parser.py` in the sandbox, `parsers/gemini_parser.py` | `test_pipeline_e2e.py`, `test_gemini_parser.py`, live nightly test |
| FR-4 Exactly one summary per document | `worker/summarizer.py`, fenced `commit_summary` | `test_summarizer.py`; `test_duplicate_and_unsupported_jobs` (a duplicate delivery commits once) |
| FR-5 Results in Redis for a retention period | `RESULT_TTL_SECONDS` on every result key | `test_lua_pipeline.py`, `test_read_delete.py` |
| FR-6 Status and results per document and batch; paginated pages; own batches; combined Markdown | `routes/documents.py`, `routes/batches.py` | `test_read_delete.py` (ETag, pagination, ownership, `/content`) |
| FR-7 SSE with `Last-Event-ID` resume; polling | `routes/events.py`, ETag polling | `test_sse.py` (resume, gap detection, capacity), `events.test.ts`, CI SSE step |
| FR-8 Delete cancels and erases | `services/deletion.py` | `test_read_delete.py`, `test_delete_mid_parse_cancels_and_nothing_is_resurrected`, audit test |
| FR-9 Idempotent uploads | `Idempotency-Key`, fingerprint | `test_upload.py` (replay, reuse with another body → 422, in-progress) |
| FR-10 Parsers and data notice | `GET /parsers` with limits | `test_read_delete.py`, `KeyGate`/`Uploader` tests |
| FR-11 Inspect queues, dead letters; replay (admin) | `routes/admin.py` | `test_admin_api.py`, `test_acl.py` |
| FR-12 Web UI: upload, live progress, safe rendering | `frontend/` | Vitest (incl. 16 XSS fixtures), Playwright smoke in CI |

## Non-functional requirements

| ID | Evidence |
|---|---|
| NFR-1 Concurrency, never blocks the event loop | Load test (all SLOs met at 50 uploads, 500 readers); file and PDF work runs in threads or the sandbox (checked by search of blocking calls in `app/`); auth dependencies made `async` in M9 |
| NFR-2 Horizontal scaling | Stateless API; consumer groups per lane; leader-elected maintenance (`test_recovery.py`) |
| NFR-3 Exactly-once effect with fencing | `test_lua_pipeline.py` (`test_stale_fence_cannot_commit`), `test_chaos.py` (kills, stale workers) |
| NFR-4 Durability, no lost work | Reconciler and reclaimer (`test_recovery.py`); load test: 260 of 260 completed |
| NFR-5 Isolation | Sandbox limits (`test_sandbox.py`, `poison-pdf` runbook); separate lanes and LLM-lane pause (`test_runner.py`) |
| NFR-6 Security | [Security pass](2026-12-08-security-pass.md) |
| NFR-7 Privacy | ADR-0010; TTLs; `DELETE`; no content in logs (security pass) |
| NFR-8 Quota safety | `test_llm.py` (shared buckets, RPD by Pacific day, circuit breaker, pause instead of failure) |
| NFR-9 Observability | `test_tracing.py`; CI observability step (Prometheus, Grafana, Jaeger); alerts and runbooks |
| NFR-10 Operability | Graceful drain (`test_worker_skeleton.py`); health checks in Compose and CI; schema N/N-1 (`jobs.py`, `test_duplicate_and_unsupported_jobs`); production guards (`test_config.py`) |
| NFR-11 Quality gates | CI: ruff, mypy strict, ESLint strict, coverage ≥ 85 %, pip-audit, npm audit, trivy, hadolint, gitleaks, e2e |

## SLOs

| SLO | Evidence |
|---|---|
| Availability 99.9 % | Error-budget burn alert (`ApiErrorBudgetBurn`); load test had no errors |
| Reads p95 < 100 ms, p99 < 300 ms | Load test: 99.94 % within 100 ms, 100 % within 300 ms |
| Upload acknowledgement p95 < 1.5 s | Load test: 100 % within 1.5 s (server-side) |
| PyPDF p95 < 30 s at nominal load | Load test: p95 0.1 s at 20 uploads/min |
| Gemini lanes, best effort with visible progress | Per-chunk progress events; the quota pauses work instead of failing it |
| No lost work within 24 h | Reconciler; load test 100 % completed |

## Finding

| Finding | Fix |
|---|---|
| docs/05 said a job with an unsupported `schema_version` fails its document. The code moves the message to the dead letters and leaves the document, which the reconciler re-drives: the safer behaviour, since the message may only be too new for one old worker. docs/09 didn't say in which order to deploy when the version changes. | docs/05 corrected; docs/09 now says to roll out workers before the API and how a too-new message is recovered. |
