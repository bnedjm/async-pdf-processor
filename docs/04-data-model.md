# 04 — Data model

Redis holds the queue, state, results and coordination data. Object storage holds the PDF bytes. Every Redis key is prefixed with `KEY_PREFIX` (default empty).

**Constraint:** we need a **single-primary** Redis (no Cluster). Creating an upload and committing a stage each touch several keys in one atomic step. Scaling options are in [ADR-0005](adr/0005-staged-pipeline-lanes.md).

## 1. Key catalogue

| Key | Type | TTL | Purpose |
|---|---|---|---|
| `doc:{doc_id}` | hash | `RESULT_TTL_SECONDS` | Document state (§2) |
| `doc:{doc_id}:pages` | hash | same | field `"{n}"` → page content |
| `batch:{batch_id}` | hash | same | `batch_id`, `owner`, `parser`, `created_at`, `document_count` |
| `batch:{batch_id}:docs` | list | same | Document ids in upload order |
| `events:batch:{batch_id}` | stream | same, `MAXLEN ~ 1000` | Per-batch event log for SSE ([ADR-0008](adr/0008-event-streams-for-sse.md)) |
| `idx:owner:{principal}:batches` | sorted set | refreshed on write, `RESULT_TTL_SECONDS` | batch_id scored by creation time in ms (listing) |
| `idx:inflight` | sorted set | none | Non-terminal doc_id scored by `updated_at` in ms (reconciler) |
| `idx:objects` | sorted set | none | `object_key` scored by its delete-at time in ms (`uploaded_at + UPLOAD_RETENTION_SECONDS`), used by the object sweeper |
| `stream:parse:pypdf` | stream | `MAXLEN ~ STREAM_MAXLEN` | Parse jobs, PyPDF lane |
| `stream:parse:gemini` | stream | same | Parse jobs, Gemini lane |
| `stream:summarize` | stream | same | Summary jobs |
| `stream:dead` | stream | `MAXLEN ~ 10000` | Dead-lettered jobs, all lanes |
| `lease:{doc_id}` | string | `LEASE_TTL_MS` | `"{consumer}|{fence}"`: who currently owns the document |
| `idem:{principal}:{key}` | hash | 24 h | `state` (`pending` \| `done`), `fingerprint`, `response` |
| `rl:gemini:rpm` / `rl:gemini:tpm` | hash | 10 min | Token buckets: `tokens`, `ts`. Capacity = the per-minute limit, refilled continuously. TPM may go negative after usage reconciliation (debt) |
| `rl:gemini:rpd:{YYYY-MM-DD in America/Los_Angeles}` | string | 48 h | Requests sent today (Pacific-time day); `GEMINI_RPD=0` disables the counter |
| `rl:api:{principal}` | hash | 120 s | Upload token bucket |
| `cb:gemini` | hash | none | Circuit breaker: `state` (`closed`/`open`), `failures` (consecutive), `opened_until` (ms), `opened_at`, `reason`. Half-open is derived: `open` with `opened_until` in the past |
| `cb:gemini:probe` | string | `GEMINI_TIMEOUT_SECONDS` + 30 s | Half-open probe owner (consumer name), `SET NX PX` |
| `leader:maintenance` | string | `LEADER_TTL_MS` (30 s) | Leader election for the reconciler, sweeper and consumer cleanup |
| `worker:{consumer}:alive` | string | 30 s | Worker liveness, used by health checks and admin views |

Every key belonging to a document gets its TTL when created, and the TTL is refreshed at each lane commit. Retention therefore counts from the latest result, not from the upload.

## 2. `doc:{doc_id}` hash

| Field | Type | Notes |
|---|---|---|
| `id`, `batch_id` | uuid v7 | |
| `owner` | string | Principal id ([ADR-0009](adr/0009-api-key-auth-and-ownership.md)) |
| `filename` | string | Sanitised, display only |
| `parser` | enum | `pypdf` \| `gemini` |
| `status` | enum | §5 |
| `object_key`, `size_bytes`, `sha256` | | Claim check plus integrity |
| `content_format` | enum | `text` \| `markdown` |
| `page_count` | int | Set by the parse commit |
| `result_bytes` | int | Size of all pages together. A commit is rejected if this exceeds `MAX_RESULT_BYTES`. |
| `summary`, `summary_error` | string | |
| `error_code`, `error_message` | string | Set when `failed` |
| `warnings` | JSON array | |
| `fence` | int | Lease epoch. Goes up by one each time any lane acquires the lease ([ADR-0006](adr/0006-leases-and-fencing.md)) |
| `deliveries` | int | Copied from the stream's pending list each time a lane starts (for display) |
| `model`, `prompt_version`, `parser_version` | string | For reproducibility |
| `trace_parent` | string | W3C `traceparent` of the upload request |
| `created_at`, `updated_at`, `parse_started_at`, `parse_finished_at`, `summary_started_at`, `finished_at` | RFC 3339 (ms, `Z`) |
| `expires_at` | RFC 3339 | When the record's TTL runs out; updated whenever the TTL is refreshed | |

- **One module owns these hashes.** Only `repository.py` and the Lua scripts read or write them, converting to and from the pydantic models in `app/domain/models.py`.
- **Pages are stored apart** in `doc:{doc_id}:pages`, so status polling never loads large page contents.

## 3. Job messages

Each lane has its own stream, all read by one consumer group called `workers`.

| Field | Example | Notes |
|---|---|---|
| `schema_version` | `1` | Workers accept N and N-1. Any other version goes to the dead-letter stream as `unsupported_schema` |
| `doc_id`, `batch_id` | | |
| `lane` | `parse_gemini` | Redundant with the stream name, but makes dead-letter entries self-describing |
| `object_key` | `uploads/{principal}/2026/12/07/{doc_id}.pdf` | Parse lanes only |
| `enqueued_at` | RFC 3339 | Used for the queue-wait metric |
| `traceparent` | W3C | Carries the trace context across the queue |

- **Group setup:** the API (at startup and on readiness) and the worker both run `XGROUP CREATE <stream> workers 0 MKSTREAM`; `BUSYGROUP` is ignored. The id is `0`, not `$`: whichever process starts first, a job already in the stream can never be skipped. Stage guards make re-reading harmless.
- **Delivery counts** come from Redis's own count for each pending job: `XPENDING` reports it and `XCLAIM` increments it. We don't keep a separate counter.

### `stream:dead` entry

For documents failed by `fail_document`: `doc_id`, `batch_id`, `lane`, plus the fields below. For messages that can't even be parsed (unknown `schema_version`), the original fields are copied with an `orig_` prefix, plus:

- `error_code`, `error_message`
- `deliveries`
- `failed_at`
- `source_stream`, `source_id`

## 4. Object storage

| Aspect | Value |
|---|---|
| Bucket | `S3_BUCKET` (default `documents`) |
| Object key | `uploads/{principal}/{yyyy}/{mm}/{dd}/{doc_id}.pdf`. Never contains user input. The principal prefix makes per-tenant deletion and policies possible. |
| Metadata | `Content-Type: application/pdf`, `x-amz-meta-sha256`, `x-amz-meta-doc-id`, `x-amz-meta-batch-id` |
| Encryption | `S3_SSE` (e.g. `AES256`) on managed S3. Bundled SeaweedFS: host-volume encryption (documented in [08](08-security-and-privacy.md)) |
| Retention | **24 h** (`UPLOAD_RETENTION_SECONDS`), enforced by the object sweeper through `idx:objects`. A bucket lifecycle rule (`UPLOAD_LIFECYCLE_BACKSTOP_DAYS`, 2) is a backup in case the sweeper isn't running; S3 lifecycle rules only work in whole days and run on a schedule, so they can't enforce 24 h precisely. `DELETE` removes objects right away. |
| Access | Separate S3 identities scoped to the bucket. `api`: `Write` (put/delete) + `List` (health check). `worker`: `Read` + `Write` (the object sweeper deletes). No admin identity is used at runtime. |

## 5. Status machine

```
                    parse lane                       summarize lane
 ┌────────┐  lease   ┌─────────┐  commit_parse  ┌─────────────┐  commit_summary  ┌───────────┐
 │ queued │────────► │ parsing │──────────────► │ summarizing │────────────────► │ completed │
 └───┬────┘          └────┬────┘                └──────┬──────┘                  └───────────┘
     │                    │ permanent / max deliveries │ (summary errors complete the doc with
     │                    ▼                            │  summary_error; only infra-level
     │               ┌────────┐ ◄──────────────────────┘  exhaustion fails it)
     │               │ failed │
     │               └────────┘
     └──── DELETE (any non-terminal state) ───────────► ┌───────────┐
                                                        │ cancelled │ (then erased)
                                                        └───────────┘
```

**Stage guards:** a lane only acts on a document whose status it expects. Anything else means a stale or duplicate job: the lane acks it and does nothing.

| Lane | Acts when status is | Sets status on start |
|---|---|---|
| `parse_pypdf`, `parse_gemini` | `queued` or `parsing` | `parsing` |
| `summarize` | `summarizing` | (unchanged; sets `summary_started_at`) |

**Terminal statuses:** `completed`, `failed` and `cancelled`. Every transition updates `updated_at`, appends to the batch's event stream and updates `idx:inflight`: the score is refreshed while the document is active, and the entry is removed once it's terminal.

## 6. Lua scripts

The scripts live in `app/infra/redis/lua/*.lua` and are loaded at startup with `SCRIPT LOAD` (readiness waits for this) and called with `EVALSHA`. If Redis replies `NOSCRIPT`, the client reloads the script and retries. Keys are always passed as `KEYS[]`.

| Script | Atomic effect |
|---|---|
| `lease_acquire` | Unless a lease exists: checks the stage guard, `fence = HINCRBY doc fence 1`, `SET lease "{consumer}|{fence}" PX ttl`, refreshes `idx:inflight`, records `deliveries`. Parse lanes: status → `parsing` + `parse_started_at`, and a `parsing` event only on the `queued → parsing` transition (no duplicate on redelivery). Summarize lane: `summary_started_at`. Returns `{OK, fence}`, `{MISSING}`, `{ALREADY_LEASED}` or `{GUARD_REJECTED, status}`. |
| `lease_renew` | If the lease equals the caller's token: `PEXPIRE lease ttl` **and** `XCLAIM stream workers consumer 0 id JUSTID` (resets the job's idle time without raising its delivery count). Otherwise returns `LOST`. |
| `commit_parse` | Checks the token, deletes and rewrites `doc:{id}:pages`, sets `page_count`, `result_bytes`, `warnings`, `parser_version`, status → `summarizing`. `XADD stream:summarize`, `XADD events:batch`, `XACK` the source, `DEL lease`, refresh TTLs and the in-flight index. |
| `commit_summary` | Checks the token, sets `summary` or `summary_error`, status → `completed`, `finished_at`. `XADD` an event, `XACK`, `DEL lease`, `ZREM idx:inflight`, refresh TTLs. When the reclaimer passes a delivery count (summary exhaustion), also `XADD stream:dead` with `error_code` = the summary error, so the copy and the commit are atomic. |
| `fail_document` | Checks the token, or the reclaimer's exclusive claim. Status → `failed` with error fields, `XADD stream:dead`, `XADD` an event, `XACK`, `DEL lease`, `ZREM idx:inflight`. |
| `release_lease` | If the token matches, `DEL lease`. The job stays unacked, so it is redelivered later (used for transient-failure exhaustion and deadlines). |
| `cancel_document` | Always `DEL lease` and `ZREM idx:inflight`. If the document isn't terminal: status → `cancelled`, `finished_at`, `XADD` a `cancelled` event. Returns 0 (missing), 1 (cancelled), 2 (already terminal). The API then erases the data keys, appends a `deleted` event and deletes the object. |
| `token_bucket_take` | Refill from Redis `TIME`, take n tokens or return the wait in ms; returns `{allowed, remaining, wait_ms}`. Used for API upload limits. Needs `+time` in the Redis ACL (`TIME` is only in `@fast`). |
| `llm_quota_take` | RPM bucket, TPM bucket and the RPD counter in one step: grants only if all three allow, otherwise returns the wait (or `2` = daily limit reached), so a refused request never consumes one limit. Time from `TIME`. |
| `llm_tokens_adjust` | Reconciles TPM with the provider's reported input tokens (credit or debit, clamped to ±capacity). |
| `circuit_breaker` | `check` / `peek` / `success` / `failure` / `open` on `cb:gemini` and its probe key; returns `{allowed, wait_ms, state}`. |
| `leader_acquire_renew` | `leader:maintenance`: `PEXPIRE` when the caller already holds it, `SET PX` when free, else 0. |
| `reconcile_document` | For one `idx:inflight` member: `missing` / `terminal` → `ZREM`; lease held → `leased`; otherwise `XADD` to the lane matching the status (with `reconciled=1`) and refresh the score from `TIME` → `requeued:<lane>`. |
| `replay_dead_letter` | Checks the entry, the document (exists, not cancelled, same `doc_id`) and the lease, then resets the status, `XADD`s the job and an event, `ZADD`s `idx:inflight` and `XDEL`s the entry. Returns `not_found`, `not_replayable`, `busy` or `replayed:<lane>`. |

**Upload creation** uses `MULTI`/`EXEC` rather than Lua. It has no conditions to check, and keeping it in a transaction keeps large file metadata out of script arguments. In one transaction it:

- writes the document and batch hashes and the batch's document list;
- adds to the owner index, the in-flight index and the object-retention index (`idx:objects`);
- `XADD`s each job and one `queued` event per document;
- sets every TTL.
