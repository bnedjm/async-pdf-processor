# async-pdf-processor

An asynchronous PDF processing service. Upload PDFs, choose a parser (**PyPDF** for plain
text or **Gemini** for Markdown), and get back the content of every page plus a summary of
each file, with live progress over Server-Sent Events.

Built with FastAPI, Redis Streams, SeaweedFS (S3), React and Docker Compose.

> **Status:** M8. A web app, parsing (PyPDF in a sandbox, Gemini in chunks with
> fallbacks), Gemini summaries, crash recovery, live updates (SSE), metrics, traces,
> dashboards and runbooks are in place. See the [implementation plan](docs/07-implementation-plan.md).

> **Data notice:** this project uses the **free tier** of the Gemini API by default. Google
> may use content sent to the free tier to improve its products, and human reviewers may
> read it. **Only upload public or non-sensitive documents.** See
> [ADR-0010](docs/adr/0010-llm-data-handling-policy.md).

Command blocks in this README contain no inline `#` comments and no `<placeholders>`, so
they can be pasted into **zsh** (the macOS default) as well as bash.

## Contents

- [Quick start](#quick-start-docker)
- [The web app](#the-web-app)
- [Gemini: key and limits](#gemini-key-and-limits)
- [Using the API](#using-the-api)
- [How it works](#how-it-works)
- [Observability](#observability)
- [Troubleshooting](#troubleshooting)
- [Development](#development)
- [Documentation](#documentation)

## Quick start (Docker)

1. Create the settings and secrets. `init_secrets.py` prints two API keys **once**, so
   copy them now.

   ```bash
   cp .env.example .env
   python3 scripts/init_secrets.py
   ```

2. Optional, for Gemini parsing and summaries: see [Gemini: key and limits](#gemini-key-and-limits).
   Without a key, PyPDF works and documents finish with `summary_error: summarizer_unavailable`.

3. Start the stack and wait until every service is healthy:

   ```bash
   docker compose up -d --build
   python3 scripts/compose_wait.py
   ```

4. Run the end-to-end demo. It creates an API key, uploads two sample PDFs, waits and
   prints the results:

   ```bash
   scripts/demo.sh
   ```

   Other files: `scripts/demo.sh samples/latex-4-pages.pdf`. The Gemini parser (needs a
   key): `scripts/demo.sh -p gemini samples/latex-4-pages.pdf`.

| What | Where |
|---|---|
| Web app and API (the edge) | http://localhost:8080 |
| API directly (development only) | http://127.0.0.1:8000, Swagger UI at `/docs` |
| Readiness | `curl http://127.0.0.1:8000/health/ready` |
| S3 (SeaweedFS, development only) | http://127.0.0.1:18333 |
| Redis (development only) | `127.0.0.1:16379` |

If these ports clash with something on your machine, change `EDGE_PORT`, `API_PORT`,
`REDIS_PORT` or `S3_PORT` in `.env`.

**Production:** follow the [go-live checklist](docs/11-go-live.md). In short,
`docker compose -f docker-compose.yml -f compose.prod.yml up -d` with
`secrets/tls_cert.pem` and `secrets/tls_key.pem`; it refuses unsafe settings at startup
([docs/06](docs/06-configuration.md)). Known limitations and next steps are listed there too.

## The web app

Open http://localhost:8080 and paste an API key (from `init_secrets.py` or
`python3 scripts/create_api_key.py --id your-name`). The key stays in that browser tab
and is forgotten when you close it.

- **Upload:** drop PDFs or choose files, pick plain text (PyPDF) or Markdown (Gemini), and
  upload. Files are checked against the server's limits before anything is sent.
- **Follow:** the batch view updates live (Server-Sent Events, with polling as a
  fallback). Each status change is also announced to screen readers.
- **Read:** each document shows its summary and its pages. The row of marks above a page
  is the **page strip**: one mark per page, click (or use the arrow keys) to jump; marks
  with a red edge have a warning (no text, blocked, cut short).
- **History:** your uploads from the last 24 hours, in the left column.

Markdown from Gemini is rendered without raw HTML, links open without a referrer, and
images in the content are shown as links rather than loaded.

## Gemini: key and limits

1. Create a key in [Google AI Studio](https://aistudio.google.com/apikey) and store it
   (the file is git-ignored):

   ```bash
   printf '%s' 'PASTE_YOUR_KEY' > secrets/gemini_api_key
   docker compose up -d --force-recreate api worker
   ```

2. Set the limits AI Studio shows for your project and model (Usage & limits) in `.env`,
   then `docker compose up -d api worker`. The defaults are conservative placeholders:

   ```bash
   GEMINI_RPM=10
   GEMINI_TPM=200000
   GEMINI_RPD=500
   ```

3. Check: `GET /api/v1/parsers` shows `"llm": {"available": true, "circuit": "closed"}`.

The default model is `gemini-3.5-flash-lite` ([ADR-0012](docs/adr/0012-default-model-gemini-3-5-flash-lite.md));
set `GEMINI_MODEL` to use another. **Cost:** a Gemini-parsed document takes about one
request per 10 pages plus one for its summary; a PyPDF document takes one (the summary).
When the quota or Google is unavailable, work waits instead of failing. Details, model
checks and what to do when summaries stop: [docs/runbooks/gemini.md](docs/runbooks/gemini.md).

## Using the API

Full reference: [docs/03-api-spec.md](docs/03-api-spec.md). A Postman collection is in
[`postman/`](postman/async-pdf-processor.postman_collection.json) (import it, set
`apiKey`, run **Upload PDFs** first).

### Keys

```bash
python3 scripts/create_api_key.py --id my-name
```

It prints one line starting with `app_`; paste it into the `export` line:

```bash
export API_KEY=app_PASTE_THE_PRINTED_KEY_HERE
export E=http://localhost:8080/api/v1
```

The API picks up new keys within 30 s. Other key commands:

```bash
python3 scripts/create_api_key.py --id ops --admin
python3 scripts/create_api_key.py --revoke my-name
```

Keys are stored hashed in `secrets/api_keys.json`. `--admin` grants the scope used by
`/api/v1/admin/*` (queues, dead letters, replay).

### Upload and read results

```bash
curl -s -H "Authorization: Bearer $API_KEY" -H "Idempotency-Key: $(uuidgen)" -F parser=pypdf -F files=@samples/latex-4-pages.pdf -F files=@samples/geotopo-thesis-117-pages.pdf $E/documents | tee /tmp/upload.json
```

```bash
export BATCH=$(python3 -c 'import json; print(json.load(open("/tmp/upload.json"))["batch_id"])')
export DOC=$(python3 -c 'import json; print(json.load(open("/tmp/upload.json"))["documents"][0]["id"])')
```

```bash
curl -s -H "Authorization: Bearer $API_KEY" $E/batches/$BATCH | python3 -m json.tool
curl -s -H "Authorization: Bearer $API_KEY" $E/documents/$DOC | python3 -m json.tool
curl -s -H "Authorization: Bearer $API_KEY" "$E/documents/$DOC/pages?offset=0&limit=2" | python3 -m json.tool
curl -s -H "Authorization: Bearer $API_KEY" $E/documents/$DOC/content
curl -s -H "Authorization: Bearer $API_KEY" $E/batches | python3 -m json.tool
```

`/content` returns the whole document as plain text (PyPDF) or Markdown (Gemini), with a
`<!-- page n -->` marker between pages.

### Live progress (Server-Sent Events)

```bash
curl -N -H "Authorization: Bearer $API_KEY" $E/batches/$BATCH/events
```

You get a `snapshot`, then one `document` event per status change, then `complete` when
every document is finished (the stream closes). To resume after a disconnect, send the
last received id as a `Last-Event-ID` header; nothing is skipped.

### Delete

```bash
curl -s -X DELETE -H "Authorization: Bearer $API_KEY" $E/batches/$BATCH
```

Results and uploads are deleted automatically after 24 hours.

The samples are public test PDFs (CC BY-SA 4.0, see [samples/ATTRIBUTION.md](samples/ATTRIBUTION.md)).

## How it works

```mermaid
flowchart LR
  client([Client]) -->|HTTPS| edge[nginx edge]
  edge --> api[FastAPI API]
  api -->|PDF bytes| s3[(SeaweedFS S3)]
  api -->|document, job, event| redis[(Redis 7)]
  redis -->|XREADGROUP| worker[Worker]
  worker -->|PDF| s3
  worker -->|sandboxed pypdf| sandbox[[Parser sandbox]]
  worker -->|chunks, summaries| gemini[Gemini API]
  worker -->|pages, status, events| redis
  api -.->|SSE: XREAD| client
```

- **Claim check:** the API stores the PDF in S3 and puts a small job in a Redis Stream
  ([ADR-0001](docs/adr/0001-object-storage-claim-check.md)). It never parses PDFs itself.
- **Three lanes:** `parse_pypdf`, `parse_gemini` and `summarize`, each a Redis Stream with
  a consumer group, so slow LLM work never blocks fast parsing
  ([ADR-0005](docs/adr/0005-staged-pipeline-lanes.md)).
- **Exactly one result per stage:** each job takes a fenced lease; every state change is a
  Lua script that checks the fence, so a slow or frozen worker can't overwrite a newer
  result ([ADR-0006](docs/adr/0006-leases-and-fencing.md)).
- **Recovery:** jobs of dead workers are reclaimed, repeated failures go to a dead-letter
  stream (inspect and replay through `/api/v1/admin`), a leader-elected reconciler
  re-drives anything stuck, and a sweeper enforces the 24 h retention.
- **Sandbox:** PDFs are parsed in child processes with memory, CPU and file limits
  ([ADR-0007](docs/adr/0007-sandboxed-pdf-parsing.md)).
- **Gemini:** one shared quota (RPM, TPM, daily requests) and one circuit breaker for the
  whole fleet; PDFs are sent in 10-page chunks with structured output and validated
  page numbers ([ADR-0003](docs/adr/0003-gemini-chunked-structured-parsing.md)).
- **Live updates:** every state change also appends to a per-batch event stream, which
  the SSE endpoint reads ([ADR-0008](docs/adr/0008-event-streams-for-sse.md)).

More: [architecture](docs/02-architecture.md), [processing pipeline](docs/05-processing-pipeline.md),
[data model](docs/04-data-model.md), [security](docs/08-security-and-privacy.md).

## Observability

Logs are JSON lines on stdout (`docker compose logs api worker`), with `request_id`, and
`trace_id` / `span_id` when tracing is on. The API and every worker expose Prometheus
metrics.

The `observability` profile adds Prometheus (with the alert rules), Grafana (with a
dashboard) and Jaeger (traces):

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318 docker compose --profile observability up -d
python3 scripts/compose_wait.py
```

| What | Where |
|---|---|
| Grafana dashboard (anonymous view; admin password `GRAFANA_ADMIN_PASSWORD`, default `admin`) | http://127.0.0.1:3000 |
| Prometheus (targets, alerts) | http://127.0.0.1:9090 |
| Jaeger (one trace per upload, from the request to the worker's commit) | http://127.0.0.1:16686 |

All three listen on 127.0.0.1 only. Without `OTEL_EXPORTER_OTLP_ENDPOINT`, tracing is off
and costs nothing. Metrics, alerts and SLOs: [docs/09-operations.md](docs/09-operations.md).

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `401 unauthenticated` | Empty or new key in this terminal | `echo $API_KEY`; new keys take up to 30 s |
| zsh: `parse error near '\n'`, `no matches found` | `<placeholders>`, `?` or `#` pasted into zsh | Use the commands as written here, or `scripts/demo.sh` |
| Documents stay `queued` | Worker not running | `docker compose ps worker`, `docker compose logs worker`; [queue-stalled.md](docs/runbooks/queue-stalled.md) |
| Documents stay `summarizing` | Gemini quota, overload or bad key: the circuit is open | `GET /api/v1/parsers` (`llm.circuit`), worker logs; [gemini.md](docs/runbooks/gemini.md) |
| `summary_error: summarizer_unavailable` | No Gemini key | [Gemini: key and limits](#gemini-key-and-limits) |
| `summary_error: llm_unavailable` | Gemini kept failing | Replay from the dead letters: [dead-letters.md](docs/runbooks/dead-letters.md) |
| `error.code: encrypted_pdf`, `invalid_pdf`, `unprocessable_pdf` | The file itself | Not retryable; [poison-pdf.md](docs/runbooks/poison-pdf.md) for the last one |
| `/health/ready` shows `scripts: fail` | Redis kept an old ACL | `docker compose up -d --force-recreate redis api worker` |
| `503 overloaded` / `503 service_unavailable` on upload | Backlog full or Redis memory full | Retry later; [redis-memory-high.md](docs/runbooks/redis-memory-high.md) |
| Port already allocated | Another service on the same port | Change the `*_PORT` values in `.env` |

All runbooks: [docs/runbooks/](docs/runbooks/), including
[rotating secrets](docs/runbooks/rotate-secrets.md) and
[local development](docs/runbooks/local-development.md).

## Development

Python 3.12 with locked dependencies (`uv`), and a local Redis on 127.0.0.1:6379 (the
tests use db 15):

```bash
cd backend
uv sync
redis-server --daemonize yes
uv run pytest --cov
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

Frontend (Node 22), with the Compose stack running on :8080 for the API:

```bash
cd frontend
npm ci
npm run dev
```

It serves on http://localhost:5173 and proxies `/api` to the edge. Checks:
`npx tsc -b && npx eslint . && npx vitest run`. The browser smoke test needs the stack:
`npx playwright install chromium && E2E_API_KEY=app_PASTE_KEY npx playwright test`.

Load test against the SLOs (stack running with `API_UPLOADS_PER_MINUTE=100000`; results
and method in [docs/reviews](docs/reviews/2026-12-08-load-test.md)):
`uv run --project backend python scripts/loadtest.py --base http://127.0.0.1:8000/api/v1 --metrics-url http://127.0.0.1:8000/metrics`.

The backend tests run against real Redis, real sandbox processes and, for the chaos tests, real
worker processes. Tests that call the real Gemini API are marked `live` and skipped by
default ([runbook](docs/runbooks/gemini.md)).

```
backend/app/
  api/        FastAPI app: routes, auth, middleware, SSE
  worker/     lane runners, summarizer, maintenance (reclaim, reconcile, sweep)
  pipeline/   job messages and the fenced state changes (Lua)
  parsers/    PyPDF and Gemini parsers, the sandbox, PDF chunking
  llm/        Gemini client, shared quota, circuit breaker, versioned prompts
  infra/      Redis (keys, Lua scripts) and object storage
frontend/src/
  api/        typed API client, SSE over fetch (resume, polling fallback)
  components/ upload, history, batch view, document reader, page strip, safe Markdown
docs/         specs, ADRs, runbooks
infra/        nginx (edge image with the web app), Redis, SeaweedFS, observability
scripts/      demo.sh, key and secret tools, load test, Redis backup/restore
```

CI runs lint, types and tests for both backend and frontend, unit-tests the alert rules,
builds and scans both images (with SBOMs), runs the whole Compose stack end to end (the
demo, SSE through the edge, a Redis restart and a backup/restore rehearsal, a Playwright
browser test of the web app, the observability profile) and scans the history for
secrets. It also runs weekly, so new CVEs surface without a change.

## Documentation

All specs, decision records, reviews and runbooks are in [`docs/`](docs/README.md).
