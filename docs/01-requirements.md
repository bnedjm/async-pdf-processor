# 01 — Requirements

- **Specs version:** v2 (after the [principal design review](reviews/2026-12-07-principal-design-review.md))

## 1. Original brief (summarised)

Build an **asynchronous document processing application**:

- Users upload **one or more PDF files** (website, or Postman/cURL for the demo).
- For each upload the user picks a parser:
  - **PyPDF** — plain text only.
  - **Google `gemini-3.1-flash-lite`** — PDF → Markdown.
- The backend parses each PDF into **per-page content** and produces **one summary per file** (always via `gemini-3.1-flash-lite`). Both are stored in **Redis**.
- Processing is asynchronous, using **Redis Streams** as the queue.
- Results are displayed once ready (polling, WebSockets or SSE).
- Everything runs under **Docker Compose**.

### Mandated stack

| Concern | Technology |
|---|---|
| Backend | Python 3.12+, FastAPI |
| Queue + results store | Redis 7+ (Streams) |
| Simple parsing | PyPDF |
| Advanced parsing + summaries | Google `gemini-3.1-flash-lite` |
| Frontend | React + TypeScript |
| Packaging | Docker Compose |

### Priority order (from the brief)

1. Backend that runs and serves **concurrent** API requests
2. Upload + processing with **PyPDF**
3. Async queue with **Redis Streams**
4. **Summaries** via Gemini
5. ~~GPT-5 Mini (OCR)~~ — out of scope ([ADR-0004](adr/0004-drop-gpt5-mini.md))
6. **Frontend**

**Quality bar (from the product owner):** production-grade. Correct under concurrency and failure, secure by default, observable and operable.

## 2. Functional requirements

| ID | Requirement |
|----|-------------|
| FR-1 | An authenticated client uploads 1..N PDFs in one request with a parser choice (`pypdf` \| `gemini`). |
| FR-2 | The upload returns `202 Accepted` with a batch id and one document id per file. Processing is asynchronous. |
| FR-3 | Each document is parsed page by page into `{page_number, content}`: Markdown for Gemini, plain text for PyPDF. |
| FR-4 | Each document gets exactly one summary from `gemini-3.1-flash-lite`, whichever parser was used. **Superseded 2026-12-08:** the default model is now `gemini-3.5-flash-lite` ([ADR-0012](adr/0012-default-model-gemini-3-5-flash-lite.md)); the model is configurable (`GEMINI_MODEL`). |
| FR-5 | Parsed pages and summaries are stored in Redis for a configured retention period. |
| FR-6 | Clients can read status and results per document (pages paginated) and per batch, list their own batches, and download a document's combined Markdown. |
| FR-7 | Clients get live updates over Server-Sent Events and can resume after a disconnect (`Last-Event-ID`). Polling stays supported. |
| FR-8 | Clients can **delete** a document or a whole batch. This cancels in-flight work and erases the stored data and object. |
| FR-9 | Uploads are **idempotent** when the client sends an `Idempotency-Key` header. |
| FR-10 | The API reports which parsers are available, along with the data-handling notice for the LLM backend in use. |
| FR-11 | Operators can inspect queues and dead-lettered jobs and **replay** them (admin scope). |
| FR-12 | A web UI uploads files, shows live per-document progress, and renders summaries and per-page content safely (M8). |

## 3. Non-functional requirements

| ID | Category | Requirement |
|----|----------|-------------|
| NFR-1 | Concurrency | The API is fully async and never blocks the event loop. Under the load-test profile it serves ≥ 50 concurrent uploads and ≥ 500 concurrent status reads per API replica within the SLOs. |
| NFR-2 | Scalability | API replicas and each worker lane scale horizontally with no code changes. |
| NFR-3 | Correctness | Delivery is at-least-once, but the effect on a document happens exactly once. Fencing tokens make sure a stale worker can never overwrite newer state ([ADR-0006](adr/0006-leases-and-fencing.md)). |
| NFR-4 | Durability | Every accepted document reaches a terminal state (`completed`, `failed` or `cancelled`) or is deleted. Nothing is silently lost: a reconciler re-drives stuck documents. |
| NFR-5 | Isolation | One malicious or broken PDF can't take down a worker or affect other jobs ([ADR-0007](adr/0007-sandboxed-pdf-parsing.md)). A slow lane can't starve another ([ADR-0005](adr/0005-staged-pipeline-lanes.md)). |
| NFR-6 | Security | Authentication on every API route except health. Results are scoped to their owner. Inputs are validated with limits applied before the body is read. Secrets come from files or the environment and are never logged. Containers are hardened. See [08](08-security-and-privacy.md). |
| NFR-7 | Privacy / compliance | LLM data handling follows [ADR-0010](adr/0010-llm-data-handling-policy.md). Retention is configurable, deletion is on demand, and no document content appears in logs. |
| NFR-8 | Quota safety | A single shared limiter enforces Gemini RPM, TPM and RPD across the whole deployment. When quota runs out, work **pauses** rather than failing. |
| NFR-9 | Observability | Structured logs, Prometheus metrics, OpenTelemetry traces carried across the queue, SLO-based alerts and runbooks. See [09](09-operations.md). |
| NFR-10 | Operability | Graceful shutdown, health checks, rolling-deploy compatibility (message schema N/N-1), separate development and production profiles. |
| NFR-11 | Quality | CI enforces lint, strict type checks, tests (≥ 85 % line coverage on `app/`), dependency and image scanning, and an end-to-end Compose test. See [10](10-testing-and-delivery.md). |

### Service-level objectives

| SLO | Target |
|---|---|
| API availability (non-5xx for valid requests), monthly | 99.9 % |
| Read endpoints, server-side latency | p95 < 100 ms, p99 < 300 ms |
| Upload acknowledgement (≤ 20 MB, excluding client network) | p95 < 1.5 s |
| PyPDF parse lane: queue wait + processing for ≤ 100 pages at nominal load | p95 < 30 s |
| Gemini lanes | Best effort, bounded by quota. Progress must be visible and ETA-able. |
| No lost work: accepted documents reaching a terminal state within 24 h | 100 % |

## 4. Assumptions

- **Single-primary Redis 7** (standalone, or a primary with replicas behind Sentinel, or a managed non-cluster service). Redis Cluster isn't supported because we rely on multi-key atomic scripts. The scale-out path is documented in [ADR-0005](adr/0005-staged-pipeline-lanes.md).
- **Authentication uses API keys** mapped to principals. The UI asks the user for a key; SSO/OIDC in front of the UI is a deployment option and out of scope.
- **Default limits** (all configurable):
  - 20 MB per file, 10 files and 100 MB per request
  - 300 pages per document
  - 10 MB of results per document
- **Default retention** (configurable, decided by the product owner on 2026-12-07): **24 h for both**.
  - Results: a Redis TTL, counted from the latest result.
  - Uploaded objects: deleted 24 h after upload by the object sweeper ([05 §6](05-processing-pipeline.md#6-reconciler-and-object-sweeper)), with a bucket lifecycle rule as a backup.
- **Product-owner decisions (2026-12-07):**
  - Gemini **free tier** for now; only public, non-sensitive documents ([ADR-0010](adr/0010-llm-data-handling-policy.md)).
  - API keys are enough until there are external users ([ADR-0009](adr/0009-api-key-auth-and-ownership.md)).
- **Whole-request validation:** any invalid file rejects the request, and nothing is queued.
- **One parser per request.**
- **PyPDF does no OCR.** Pages with no text layer are flagged with a warning.
- **A summary failure doesn't discard the parse:** the document is `completed` with `summary_error` set.
- **Encrypted PDFs:** an empty password is tried, then the document fails with `encrypted_pdf`.
- **Gemini limits** are per Google Cloud project and change over time. Every limit is configurable and the limiter matches the provider's dimensions (RPM, TPM, RPD).

## 5. Non-goals

- The GPT-5 Mini / OpenAI parser.
- End-user identity (accounts, SSO, OIDC), billing, per-tenant quotas beyond request rate limiting.
- Long-term archival, search, or versioning of results.
- Redis Cluster, multi-region deployment, Kubernetes manifests. Compose is the deployment target; the design carries over to Kubernetes.
- WebSockets (SSE covers server → client updates).
