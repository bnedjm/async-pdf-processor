# 03 — API specification

- **Base path:** `/api/v1`. JSON (UTF-8) everywhere, except the multipart upload, the SSE stream and the Markdown download.
- **Generated schema:** `/openapi.json`, with Swagger UI at `/docs` (Swagger UI is disabled in production). Both are served by the API container only: the edge returns 404 for `/health/*`, `/metrics`, `/docs` and `/openapi.json`. In development, use `http://127.0.0.1:8000/docs`. The generated schema must match this document; contract tests enforce it ([10](10-testing-and-delivery.md)).
- **Versioning:** URI major version. Within `v1`, changes are additive only.

## Conventions

| Concern | Rule |
|---|---|
| **Auth** | `Authorization: Bearer <api_key>` on every `/api/*` route. `/health/*` and `/metrics` are not under `/api` and aren't exposed by the edge in production. |
| **Ownership** | Batches and documents belong to the principal that created them. Requesting another principal's resource returns **404**, not 403, so ids can't be probed. |
| **Ids** | UUIDv7 (time-ordered), as strings. |
| **Times** | RFC 3339 UTC with milliseconds. |
| **Request id** | Every response has `X-Request-ID`, echoed from the request if valid, otherwise generated. It is also the `trace_id` in logs. |
| **Errors** | RFC 9457 Problem Details, `Content-Type: application/problem+json` (see [Errors](#errors)). |
| **Caching** | Result endpoints return `ETag` and `Cache-Control: no-store`, and honour `If-None-Match` → `304`. |
| **Rate limits** | Rate-limited endpoints (currently uploads) return `RateLimit-Limit`, `RateLimit-Remaining` and `RateLimit-Reset` (IETF draft fields, seconds). A `429` also carries `Retry-After`. |
| **Pagination** | Cursor-based: `?limit=` (default 50, max 200) and `?cursor=`; the response includes `next_cursor` (null at the end). |

## Endpoints

| Method | Path | Scope | Purpose |
|---|---|---|---|
| `POST` | `/api/v1/documents` | user | Upload 1..N PDFs (creates a batch) |
| `GET` | `/api/v1/batches` | user | List the caller's batches (newest first) |
| `GET` | `/api/v1/batches/{batch_id}` | user | Batch status and documents (without pages) |
| `GET` | `/api/v1/batches/{batch_id}/events` | user | SSE stream for the batch (resumable) |
| `DELETE` | `/api/v1/batches/{batch_id}` | user | Cancel and erase every document in the batch |
| `GET` | `/api/v1/documents/{document_id}` | user | Document status, metadata and summary |
| `GET` | `/api/v1/documents/{document_id}/pages` | user | Paginated page content |
| `GET` | `/api/v1/documents/{document_id}/content` | user | All pages as one `text/markdown` (or `text/plain`) download |
| `DELETE` | `/api/v1/documents/{document_id}` | user | Cancel if in flight, then erase data and object |
| `GET` | `/api/v1/parsers` | user | Available parsers, LLM backend and data notice |
| `GET` | `/api/v1/admin/queues` | admin | Per-lane stream statistics |
| `GET` | `/api/v1/admin/dead-letters` | admin | Browse dead-lettered jobs |
| `POST` | `/api/v1/admin/dead-letters/{entry_id}/replay` | admin | Re-enqueue a dead-lettered job |
| `GET` | `/health/live` | none | Liveness |
| `GET` | `/health/ready` | none | Readiness (Redis, storage, scripts loaded) |
| `GET` | `/metrics` | none (internal only) | Prometheus metrics. Served on the API port; the worker uses `METRICS_PORT`. |

---

## `POST /api/v1/documents`

**Request:** `multipart/form-data`

| Part | Type | Required | Notes |
|---|---|---|---|
| `files` | file, repeatable | yes | 1..`MAX_FILES_PER_REQUEST` |
| `parser` | string | yes | `pypdf` \| `gemini` |

**Headers:**

- `Idempotency-Key` (optional): 1–255 printable ASCII characters. See [Idempotency](#idempotency).

```bash
curl -H "Authorization: Bearer $API_KEY" \
     -H "Idempotency-Key: $(uuidgen)" \
     -F parser=pypdf \
     -F files=@samples/report.pdf \
     -F files=@samples/paper.pdf \
     http://localhost:8080/api/v1/documents
```

**`202 Accepted`.** The `Location` header points to `/api/v1/batches/{batch_id}`.

```json
{
  "batch_id": "01938f5e-6a1c-7c2e-9a51-2a8f0e0f7c11",
  "parser": "pypdf",
  "created_at": "2026-12-07T14:05:12.311Z",
  "documents": [
    {
      "id": "01938f5e-6a20-7b11-8d2f-5c0e…",
      "filename": "report.pdf",
      "size_bytes": 482113,
      "sha256": "9f2c…",
      "status": "queued",
      "links": { "self": "/api/v1/documents/01938f5e-6a20-…" }
    }
  ],
  "links": {
    "self": "/api/v1/batches/01938f5e-6a1c-…",
    "events": "/api/v1/batches/01938f5e-6a1c-…/events"
  }
}
```

### Upload limits

Limits are applied in layers, cheapest first, so oversized bodies are cut off before they're read in full:

1. **Edge:** `client_max_body_size = MAX_REQUEST_MB`.
2. **API middleware:**
   - Rejects a `Content-Length` above `MAX_REQUEST_MB` immediately.
   - Otherwise counts bytes as they arrive, and aborts with `413` as soon as the limit is crossed.
   - Bodies with a chunked transfer encoding are counted the same way.
3. **Multipart parser:**
   - Hard bound `max_files = 2 × MAX_FILES_PER_REQUEST`. Beyond it: `400 malformed_request`. Between the business limit and the hard bound: `422 too_many_files`.
   - `max_fields = 5`.
   - Non-file fields may be at most 1 KB.
   - Files above 1 MB spool to disk under `TMPDIR` (a dedicated volume in Compose, not the small `/tmp` tmpfs).
4. **Per file:**
   - Size between 1 byte and `MAX_FILE_SIZE_MB`.
   - Must start with the `%PDF-` signature (the first 1024 bytes are checked). The client's declared content type is ignored.
   - The filename is sanitised (path stripped, control characters removed, at most 255 bytes) and used only for display.
5. **Whole request:** every check runs before anything is stored. Any failure rejects the whole request, and nothing is stored or queued.

### Admission control

FastAPI normally reads multipart bodies **before** running dependencies. The upload route therefore parses the form itself, so the cheapest rejections happen before any body byte is read. Order of checks:

| # | Check | Failure | Reads the body? |
|---|---|---|---|
| 1 | Body size (edge + middleware) | `413` `request_too_large` | No / partly |
| 2 | API key | `401` `unauthenticated` | **No** |
| 3 | Per-principal upload token bucket (`API_UPLOADS_PER_MINUTE`) | `429` `rate_limited` + `Retry-After` + `RateLimit-*` | **No** |
| 4 | `Idempotency-Key` format | `422` `validation_error` | No |
| 5 | Form, files and parser validation | `400` / `413` / `415` / `422` | Yes |
| 6 | `parser=gemini` when no LLM is configured | `422` `parser_unavailable` | Yes |
| 7 | Idempotency lookup (replay / mismatch / in progress) | `202` replay / `422` / `409` | Yes |
| 8 | Lane backpressure: pending + undelivered jobs in the target lane ≥ `MAX_LANE_BACKLOG` | `503` `overloaded` + `Retry-After: 30` | Yes |

A replayed request still costs one rate-limit token, because the limit runs before the body (and therefore the fingerprint) is known. That's a deliberate trade-off: floods are rejected without spooling.

### Idempotency

- **Scope:** the key is per principal, so `(principal, Idempotency-Key)` identifies a request.
- **First request:** the API stores a fingerprint (SHA-256 of the parser plus each file's name, size and SHA-256) and, once done, the `202` response. Both are kept for 24 h.
- **Same key, same fingerprint:** the stored response is returned again with header `Idempotent-Replayed: true`.
- **Same key, different fingerprint:** `422` `idempotency_key_mismatch`.
- **Same key while the first request is still running:** `409` `idempotency_in_progress` + `Retry-After: 1`. A pending claim expires after 5 minutes, so a crashed request can't block its key.
- **First request failed** (validation, storage, backlog …): the claim is released, so the client can retry with the same key.
- **Key format:** 1–255 printable ASCII characters, no spaces; otherwise `422` `validation_error`.

---

## `GET /api/v1/documents/{document_id}`

**`200 OK`**

```json
{
  "id": "01938f5e-6a20-…",
  "batch_id": "01938f5e-6a1c-…",
  "filename": "report.pdf",
  "parser": "gemini",
  "status": "completed",
  "content_format": "markdown",
  "size_bytes": 482113,
  "sha256": "9f2c…",
  "page_count": 12,
  "summary": "**Overview.** …\n\n- Key point 1\n- Key point 2",
  "summary_error": null,
  "error": null,
  "warnings": [],
  "processing": {
    "model": "gemini-3.5-flash-lite",
    "prompt_version": "parse-v1/summary-v1",
    "parser_version": "gemini-parser/1",
    "deliveries": 1
  },
  "timings": {
    "created_at": "…", "parse_started_at": "…", "parse_finished_at": "…",
    "summary_started_at": "…", "finished_at": "…"
  },
  "updated_at": "2026-12-07T14:05:31.420Z",
  "expires_at": "2026-12-08T14:05:31.420Z",
  "links": {
    "self": "/api/v1/documents/…",
    "pages": "/api/v1/documents/…/pages",
    "content": "/api/v1/documents/…/content"
  }
}
```

Pages are never embedded here; use `/pages` or `/content`. The response has a weak `ETag` derived from `(id, status, updated_at, fence)`. `If-None-Match` with a matching tag gives `304`.

**Field rules:**

- `summary` is `null` until the document is `completed`. It stays `null` when summarisation failed, in which case `summary_error` is set to one of:
  - `no_extractable_text`
  - `summarizer_unavailable`
  - `llm_blocked`
  - `llm_unavailable`
- `error` is set only when `status = failed`: `{ "code": "...", "message": "..." }`. The codes are listed in [05 §10](05-processing-pipeline.md#10-error-taxonomy).
- `warnings` holds non-fatal notes, for example `pages_without_text:[3,4]` or `page_extract_failed:[7]`.

## `GET /api/v1/documents/{document_id}/pages?offset=0&limit=20`

Pages use offset pagination, because page numbers are dense and stable. `limit` is at most 100.

```json
{
  "document_id": "…",
  "status": "completed",
  "content_format": "markdown",
  "page_count": 12,
  "offset": 0,
  "limit": 20,
  "pages": [ { "page_number": 1, "content": "# Annual Report\n…" } ]
}
```

- Before parsing finishes, the response is `200` with `pages: []` and the current status in the `X-Document-Status` header.

## `GET /api/v1/documents/{document_id}/content`

- **Response:** `text/markdown; charset=utf-8` (or `text/plain` for PyPDF), with `Content-Disposition: attachment; filename="<name>.md"; filename*=UTF-8''<name>.md` (`.txt` for PyPDF).
- **Body:** the pages are separated by `\n\n---\n<!-- page N -->\n\n`.
- **Not parsed yet:** `409` `not_ready`.

## `DELETE /api/v1/documents/{document_id}` · `DELETE /api/v1/batches/{batch_id}`

- **`204 No Content`.**
- **In-flight documents:** the status becomes `cancelled`, the lease is revoked (the worker's next fenced write fails and it gives up), and a `cancelled` event is appended.
- **Erasure:** the document's Redis keys and stored object are deleted, and a `deleted` event is appended to the batch's event stream. The batch's `document_count` drops by one. When the last document of a batch is deleted, the batch itself (hash, list, events, index entry) is removed too.
- **Storage down:** the Redis data is still erased and the call returns `204`. The object stays in `idx:objects`, so the object sweeper deletes it later.
- **Idempotent:** a document or batch that is already gone, or belongs to someone else, returns `204`.

---

## `GET /api/v1/batches?limit=&cursor=`

Returns the caller's batches, newest first. Each item is `{batch_id, parser, status, counts, created_at, document_count, links}`. The cursor is opaque (base64url of the last item's score and id) and stable while new batches arrive. An invalid cursor gives `400` `malformed_request`. Expired batches are skipped and lazily removed from the index.

## `GET /api/v1/batches/{batch_id}`

Returns a weak `ETag` covering the batch's documents (id, status, `updated_at`) and its `last_event_id`; `If-None-Match` with a matching tag gives `304` (M8). This is the polling fallback when SSE isn't available.

```json
{
  "batch_id": "…",
  "parser": "gemini",
  "status": "processing",
  "counts": { "queued": 1, "parsing": 0, "summarizing": 1, "completed": 1, "failed": 0, "cancelled": 0 },
  "created_at": "…",
  "last_event_id": "1733580331420-0",
  "documents": [ { "…": "document objects without pages" } ]
}
```

**Batch `status`, worked out from its documents:**

| Status | When |
|---|---|
| `queued` | Every document is queued |
| `processing` | Some document isn't finished |
| `completed` | Every document completed |
| `partially_failed` | Every document is finished, and some failed or were cancelled |
| `failed` | Every document failed |
| `cancelled` | Every document was cancelled |

## `GET /api/v1/batches/{batch_id}/events` (SSE) — [ADR-0008](adr/0008-event-streams-for-sse.md)

- **Format:** `text/event-stream`; headers `Cache-Control: no-store` and `X-Accel-Buffering: no`.
- **Fresh connection** (no `Last-Event-ID` header and no `?last_event_id=` parameter):
  - The server sends `event: snapshot`, which contains the batch object, including its `last_event_id`.
  - It then streams events newer than that id.
- **Resuming:** the server replays events after the given id from the batch's event stream.
  - If the id is older than the trimmed history, the server sends a `snapshot` first.
- **Event types:**
  - `document`: a status change.

    ```
    id: 1733580331420-0
    event: document
    data: {"id":"…","status":"summarizing","page_count":12,"updated_at":"…"}
    ```

  - `complete`: sent when every document is in a terminal state. It carries the final snapshot, and the stream then closes.
  - `: ping` comment lines every `SSE_PING_SECONDS` (15).
- **Auth:** browsers can't add headers with `EventSource`, so the UI uses a fetch-based SSE client that can send `Authorization`. Query-string tokens aren't accepted, because they leak into logs.
- **Connection cap:** once a process holds more than `SSE_MAX_CONNECTIONS` streams, new ones get `503` + `Retry-After` and clients fall back to polling.
- **As implemented (M7):**
  - The stream starts with `retry: 3000`. The snapshot's `last_event_id` is read **before** the batch state (here and in `GET /batches/{id}`), so an event landing in between is sent again after the snapshot instead of being lost; clients treat `document` events idempotently.
  - `document` data is the event-stream entry with `doc_id` renamed to `id`: `{"id", "status", "updated_at", ...}` plus `page_count`, `error_code` or `summary_error` when the change carries them.
  - **Resume:** `Last-Event-ID` (header) or `?last_event_id=`; an id in another format is ignored (fresh snapshot). The missed events are replayed **before** the completion check, so reconnecting to a batch that finished meanwhile still delivers them, then `complete`.
  - **Trimmed history:** detected from `XINFO STREAM` (`entries-added` − `length` with the first remaining id, and `max-deleted-entry-id`); on Redis 7.0 trimming doesn't update `max-deleted-entry-id`, so it can't be used alone. A possible gap → `snapshot` first (a false positive only costs a snapshot).
  - The batch disappearing (deleted, expired) → `event: deleted` with `{"batch_id"}`, then the stream closes. This is checked after every ping and every batch of events.
  - Streams read with `XREAD BLOCK` (`SSE_PING_SECONDS`) from a separate Redis pool sized `SSE_MAX_CONNECTIONS` + 4, so they can't starve ordinary requests. A client disconnect frees the slot at once (gauge `sse_connections`).

---

## `GET /api/v1/parsers`

```json
{
  "parsers": [
    { "id": "pypdf",  "label": "PyPDF (text)", "output": "text", "available": true },
    { "id": "gemini", "label": "Gemini gemini-3.5-flash-lite (markdown)", "output": "markdown",
      "available": true }
  ],
  "llm": {
    "backend": "ai_studio",
    "model": "gemini-3.5-flash-lite",
    "available": true,
    "circuit": "closed",
    "data_notice": "Documents parsed with Gemini and all summaries are sent to Google (unpaid tier: content may be used to improve Google products and reviewed by humans). Do not upload sensitive documents."
  },
  "limits": { "max_file_bytes": 20971520, "max_files": 10, "max_request_bytes": 104857600, "max_pages": 300 }
}
```

- `limits` (M8): what uploads must respect (`MAX_FILE_SIZE_MB`, `MAX_FILES_PER_REQUEST`, `MAX_REQUEST_MB`, `MAX_PAGES`), so clients can check a selection before sending it. The server still enforces them.

- `parsers[].available` / `reason`: the Gemini parser needs an LLM backend (and the `parse_gemini` lane switched on, which it is since M6). Without one, uploads with `parser=gemini` get `422 parser_unavailable`, so documents never wait in a lane no worker consumes.
- `llm.available`: an LLM backend is configured (summaries and the Gemini parser use it).
- `llm.circuit`: `closed`, `open` (summaries wait) or `half_open` (one probe request in flight).

## Admin endpoints

All three need the `admin` scope (`403 forbidden` otherwise).

- **`GET /admin/queues`:** for each lane, the stream length, pending count, group `lag` (Redis 7), age of the oldest pending job, consumers with their idle times, plus the dead-letter length and the LLM circuit state (`closed`, `open` or `half_open`).

  ```json
  {"lanes": [{"lane": "parse_pypdf", "stream": "stream:parse:pypdf", "length": 12, "pending": 1,
              "lag": 0, "oldest_pending_idle_ms": 840,
              "consumers": [{"name": "worker-7-ab12", "pending": 1, "idle_ms": 840}]}],
   "dead_letter": 2, "circuit": "closed"}
  ```

- **`GET /admin/dead-letters?lane=&limit=&cursor=`:** newest first (`XREVRANGE`). `limit` is 1–200 (default 50); `cursor` is the `next_cursor` of the previous page (an entry id, exclusive; malformed → `400`); `lane` filters by lane. Items: `id`, `doc_id`, `batch_id`, `lane`, `error_code`, `error_message`, `deliveries`, `failed_at`, `source_stream`, `source_id` (each may be `null` for entries of unparseable messages).
- **`POST /admin/dead-letters/{entry_id}/replay`:** one Lua script (`replay_dead_letter`), so a replay can't race a worker or a second replay.
  - Puts the document back into its lane: a `summarize` entry whose document has pages → status `summarizing` (the summary error is cleared); otherwise → `queued` (error fields cleared). The fence is unchanged; the job carries `replayed=<entry_id>`.
  - Re-adds the document to the in-flight index, appends an event and deletes the dead-letter entry.
  - Responds `202` with `{entry_id, doc_id, lane, status}`.
  - `404` `not_found` if the entry doesn't exist (or was already replayed).
  - `409` `not_replayable` if the entry has no `doc_id` (e.g. `unsupported_schema`), the document was deleted, cancelled or expired, or a lease is held (the document is being processed).

## Health

| Endpoint | Behaviour |
|---|---|
| `GET /health/live` | `200 {"status":"ok"}` whenever the event loop is responsive |
| `GET /health/ready` | Checks Redis `PING`, Lua scripts loaded, storage `ListObjectsV2` (1 key; works with List-only identities); each with a 1 s timeout. Returns `200` with per-check results, or `503` naming the check that failed. |

---

## Errors

Every error is an RFC 9457 Problem Details document:

```json
{
  "type": "/problems/file-too-large",
  "title": "File too large",
  "status": 413,
  "detail": "report.pdf is 31.2 MB; the per-file limit is 20 MB.",
  "instance": "/api/v1/documents",
  "code": "file_too_large",
  "request_id": "b6a1…",
  "errors": [ { "file": "report.pdf", "limit_mb": 20 } ]
}
```

| Status | `code` values |
|---|---|
| 400 | `malformed_request` (broken multipart, bad cursor) |
| 401 | `unauthenticated` |
| 403 | `forbidden` (missing admin scope) |
| 404 | `document_not_found`, `batch_not_found` (also for other principals' resources), `dead_letter_not_found` |
| 409 | `idempotency_in_progress`, `not_ready`, `not_replayable` |
| 413 | `request_too_large`, `file_too_large` |
| 415 | `unsupported_media_type` |
| 422 | `validation_error`, `too_many_files`, `empty_file`, `parser_unavailable`, `idempotency_key_mismatch` |
| 429 | `rate_limited` |
| 500 | `internal_error` (no details leaked; quote the `request_id`) |
| 503 | `overloaded`, `service_unavailable`, `sse_capacity` |
