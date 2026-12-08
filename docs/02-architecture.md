# 02 — Architecture

## 1. Component overview

```
                 ┌────────────────────────────────────────────┐
  Browser ──────►│ edge (nginx)                               │  TLS (prod), body-size limit,
  curl/Postman ─►│  /        → SPA static files               │  security headers, SSE-friendly
                 │  /api/*   → api:8000  (buffering off)      │  proxying, access logs
                 └───────────────────┬────────────────────────┘
                                     ▼
                 ┌────────────────────────────────────────────┐   ① PUT object (sha256, SSE)
                 │ api × R  (FastAPI / uvicorn)               │ ─────────────────────────────┐
                 │  auth · limits · idempotency · backpressure│                              ▼
                 │  ② MULTI{records + XADD job + event} EXEC  │                  ┌──────────────────────┐
                 │  reads · SSE (XREAD events) · admin        │                  │ storage (SeaweedFS)  │
                 └───────────────────┬────────────────────────┘                  │ bucket: documents    │
                                     │                                           │ retention: 24 h      │
                                     ▼                                           └──────────▲───────────┘
   ┌─────────────────────────────────────────────────────────────────────┐                  │ ③ GET object
   │ redis 7 (single primary, noeviction, AOF)                           │                  │
   │  streams:  stream:parse:pypdf  stream:parse:gemini  stream:summarize│                  │
   │            stream:dead         events:batch:{id}                    │                  │
   │  hashes:   doc:{id}  doc:{id}:pages  batch:{id}                     │                  │
   │  control:  lease:{doc}  idx:inflight  rl:*  cb:gemini  idem:*       │                  │
   └───────▲────────────────────────▲──────────────────────────▲─────────┘                  │
           │ lane: parse_pypdf      │ lane: parse_gemini       │ lane: summarize            │
   ┌───────┴────────┐       ┌───────┴─────────┐        ┌───────┴─────────┐                  │
   │ worker(s)      │       │ worker(s)       │        │ worker(s)       │──────────────────┘
   │ sandbox pool   │       │ sandbox pool    │        │                 │
   │ (pypdf)        │       │ (split) + LLM   │        │ LLM             │────► Gemini API
   └────────────────┘       └─────────────────┘        └─────────────────┘      (AI Studio | Vertex AI)
     ↑ every worker also runs: heartbeat · reclaimer · reconciler (leader-elected) · /metrics
```

| Service | Image / build | Role |
|---|---|---|
| `edge` | `nginx` (pinned digest) | Single entry point. Serves the SPA, proxies `/api`, enforces the body-size limit, adds security headers. |
| `api` | `backend/` image, `api` command | Stateless HTTP service. Scales to R replicas. |
| `worker` | `backend/` image, `worker` command | Runs one or more **lanes** (`WORKER_LANES`). By default one service runs all lanes; production can split them into `worker-pypdf`, `worker-gemini` and `worker-summarize`. |
| `redis` | `redis:7.4.12-alpine` | Queue, state, leases, rate limits, events. Mounted `redis.conf` with production settings ([09 §5](09-operations.md#5-redis-production-settings)). |
| `storage` | `chrislusf/seaweedfs` (pinned), single-container `mini` mode | S3-compatible object storage ([ADR-0011](adr/0011-seaweedfs-replaces-minio.md)). The bucket is created at startup, and per-service S3 identities come from a config file built from secrets. |
| `storage-init` | same image, one-shot | Sets the bucket's 2-day TTL as a retention backup (`weed shell fs.configure`). |
| `prometheus`, `grafana` | optional `observability` profile | Metrics scraping, the bundled dashboard, alert rules. |

## 2. Pipeline: three lanes ([ADR-0005](adr/0005-staged-pipeline-lanes.md))

```
 upload ──► stream:parse:{pypdf|gemini} ──► [parse lane] ──commit──► stream:summarize ──► [summarize lane] ──commit──► completed
                                                 │                                              │
                                                 └──────────── permanent / max deliveries ──────┴──► stream:dead + failed
```

- **Lanes are isolated.** Each lane has its own stream, consumer group (`workers`), concurrency, deadline and metrics.
- **The LLM lanes pause when the shared circuit breaker opens:** `parse_gemini` and `summarize` stop reading new jobs. The `parse_pypdf` lane keeps going.
- **Lanes hand off atomically.** A lane finishes with one fenced Lua script ([04 §6](04-data-model.md#6-lua-scripts)) that writes the results, moves the status, enqueues the next lane, appends an event, acks the job and releases the lease, all at once.

## 3. Request lifecycle (happy path)

1. **The edge rejects oversized bodies** (`client_max_body_size`). The API middleware checks `Content-Length` and counts bytes as they arrive.
2. **The API authenticates the key** and loads the principal. It then checks idempotency, the caller's rate limit and the queue-depth backpressure limit.
3. **It parses the multipart body** with file and field limits, and checks each file: size, the `%PDF-` signature, whether the parser is available.
4. **For each file, it streams the bytes to object storage** (claim check, [ADR-0001](adr/0001-object-storage-claim-check.md)), computing SHA-256 along the way and recording it as object metadata.
5. **One `MULTI`/`EXEC` transaction** creates the document and batch records, adds them to the owner's index and the in-flight index, `XADD`s one job per document to the chosen parse lane, and appends a `queued` event to the batch's event stream.
6. **The API responds `202`** and stores the response under the idempotency key.
7. **A parse-lane worker:**
   1. Acquires the lease (the document's fence goes up by one) and checks the stage guard.
   2. Downloads the PDF and verifies its SHA-256.
   3. Parses it in the sandbox.
   4. Commits: pages saved, status → `summarizing`, job enqueued to `stream:summarize`.
8. **A summarize-lane worker** acquires the lease, summarises the pages and commits: status → `completed`, document removed from `idx:inflight`, TTLs refreshed.
9. **The client follows progress** over SSE (`XREAD` on `events:batch:{id}`, resumable) or by polling with `ETag`.

## 4. Concurrency model

- **API:**
  - uvicorn with `API_WORKERS` processes on `uvloop`; Redis access through `redis.asyncio` with a bounded connection pool.
  - Storage calls run in a bounded thread pool, so blocking boto3 calls never block the event loop.
  - SSE connections use a **separate**, capped Redis pool.
- **Worker:**
  - One asyncio loop per container. For each lane: a reader that only fetches as many jobs as it has free slots (`LANE_CONCURRENCY_<LANE>`) and one task per job.
  - CPU-heavy or untrusted PDF work (PyPDF parsing, splitting PDFs into chunks) runs in a **sandboxed process pool** ([ADR-0007](adr/0007-sandboxed-pdf-parsing.md)).
  - LLM calls use the async `google-genai` client.
  - Background tasks: heartbeat, reclaimer, reconciler (only on the elected leader), metrics server.
- **Coordination:** consumer groups hand out jobs, leases with fencing protect ownership, token buckets enforce the shared quota and a circuit breaker reacts to provider failures. All of this state lives in Redis and is updated by atomic Lua scripts that use Redis `TIME`, never host clocks.

## 5. Repository layout

```
async-pdf-processor/
├── docker-compose.yml              # base: all services, internal networks, hardening
├── docker-compose.override.yml     # dev: published ports, auth may be off
├── compose.prod.yml                # prod: TLS edge, secrets, resource limits, no debug ports
├── .env.example                    # non-secret settings
├── secrets/                        # git-ignored secret files (scripts/init_secrets.py)
├── README.md
├── docs/                           # specs (source of truth), ADRs, reviews, runbooks
├── infra/
│   ├── nginx/                      # edge templates (dev, prod/TLS) + shared snippets/app.conf
│   ├── redis/                      # redis.conf (noeviction, AOF) + entrypoint.sh (ACLs from secrets)
│   ├── storage/                    # SeaweedFS S3 identities template + init (TTL backstop)
│   └── observability/              # prometheus.yml, alert rules, grafana dashboard
├── samples/                        # public-domain demo PDFs (no sensitive content)
├── scripts/                        # init_secrets.py, create_api_key.py, demo.sh, dlq tools
├── .github/workflows/              # ci.yml (lint/type/test/scan/e2e), release.yml
├── backend/
│   ├── Dockerfile                  # multi-stage, non-root, read-only compatible
│   ├── pyproject.toml / uv.lock
│   ├── app/
│   │   ├── config.py               # pydantic-settings, profiles, *_FILE secrets, startup guards
│   │   ├── observability/          # logging (redaction), metrics, tracing
│   │   ├── domain/                 # models, enums, errors (problem types), state machine
│   │   ├── infra/
│   │   │   ├── redis/              # client factory, Lua scripts (*.lua) + loader
│   │   │   ├── storage/            # Storage protocol, S3Storage, LocalStorage (dev)
│   │   │   └── llm/                # GeminiClient, token buckets, circuit breaker, prompts/
│   │   ├── repository.py           # documents/batches (reads + MULTI create)
│   │   ├── pipeline/               # lanes, commit protocol, stage guards
│   │   ├── parsers/                # base, pypdf, gemini; sandbox pool
│   │   ├── summarizer.py
│   │   ├── api/                    # app factory, middleware, routers, auth, deps
│   │   └── worker/                 # runner, lane reader, heartbeat, reclaimer, reconciler
│   └── tests/ (unit/ integration/ contract/ chaos/ load/)
└── frontend/                       # Vite + React + TS strict; built into the edge image (infra/nginx/Dockerfile)
```

## 6. Deployment profiles

| Aspect | `development` (default override) | `production` (`compose.prod.yml`) |
|---|---|---|
| Auth | API keys (may be disabled with `AUTH_DISABLED=true`) | API keys required; startup fails if auth is disabled |
| Published ports | edge 8080, api 8000, S3 18333, Redis 16379 (all bound to 127.0.0.1, overridable) | edge 443, and 80 for the redirect to HTTPS |
| TLS | none | at the edge (certificate files mounted as secrets) |
| Secrets | `.env` | Docker secrets via `*_FILE` variables |
| Storage backend | `s3` (SeaweedFS) or `local` | `s3` only |
| LLM policy | free tier allowed with a warning | paid tier or Vertex AI required ([ADR-0010](adr/0010-llm-data-handling-policy.md)) |
| Resource limits | memory and process (`pids`) limits on every service | the same, with production memory values and CPU limits |
| Logs | pretty-printed allowed | JSON only |

**Start-up order** (enforced with `depends_on` conditions, never just "started"):

1. `redis` healthy (`PING` as the `healthcheck` ACL user).
2. `storage` healthy: SeaweedFS master, filer **and** the S3 port all respond. They start at different times; checking only the master caused a race in M1.
3. `storage-init` exits 0: it waits for the filer, retries, and verifies the TTL took effect.
4. `api` healthy, then `edge`. `worker` needs `redis` and `storage` healthy.

Both `api` and `worker` declare the same `build:` with `pull_policy: build`. A service that only names a locally built image may be pulled from a registry before it has been built.

Readiness of the whole stack: `python3 scripts/compose_wait.py`. `docker compose up --wait` treats successful one-shot jobs as failures.

**Networks:**

- `public`: edge only.
- `app`: edge ↔ api.
- `data`: api/worker ↔ redis/storage. Marked internal, so it has no route outside the host.
- `egress`: workers → Gemini.

## 7. Cross-cutting concerns

- **Security & privacy:** [08](08-security-and-privacy.md)
- **Observability, SLOs, alerting, runbooks, capacity, DR:** [09](09-operations.md)
- **Testing, CI/CD, quality gates:** [10](10-testing-and-delivery.md)
