# 05 — Processing pipeline

## 1. Worker process

One `worker` container runs one asyncio process with these tasks:

| Task | Description |
|---|---|
| **Lane readers** (one per lane in `WORKER_LANES`) | Read with `XREADGROUP GROUP workers {consumer} COUNT {free_slots} BLOCK 5000 STREAMS <lane stream> >`. Start one job task per message. The LLM lanes don't read while the circuit breaker is open (§8.3). |
| **Heartbeat** | Every `HEARTBEAT_INTERVAL_SECONDS` (10): runs `lease_renew` for each in-flight job and refreshes `worker:{consumer}:alive`. A `LOST` result cancels that job's task (§3). |
| **Reclaimer** | Every `RECLAIM_INTERVAL_SECONDS` (30), for each lane: takes over jobs from workers that died (§4). |
| **Reconciler + object sweeper** | Run only on the elected leader. The reconciler runs every 60 s and re-drives stuck documents; the object sweeper runs every 5 min and enforces 24 h retention on uploads (§6). |
| **Metrics server** | Prometheus endpoint on `METRICS_PORT` (9100). The worker is one process and never uses multiprocess mode. |
| **Shutdown handler** | SIGTERM → stop the readers, wait up to `SHUTDOWN_GRACE_SECONDS` for in-flight jobs, release the leases of jobs that didn't finish so they can be reclaimed quickly, then exit. |

- **Consumer name:** `{hostname}-{pid}-{random4}`. Unique per process start.
- **Lanes consumed:** a worker only starts readers for lanes that have a handler. Until M6, `parse_gemini` has none, so its jobs wait in the stream (the API only accepts `gemini` when an LLM is configured). Until M5, the `summarize` handler completes documents with `summary_error = summarizer_unavailable`, or `no_extractable_text` when there are no pages.
- **Redelivery before M4:** jobs released after a transient failure, a missed deadline or a first sandbox kill stay pending. The reclaimer (M4) redelivers them.
- **Redis connections:** the pool is sized as lanes (one blocking reader each) + total lane concurrency + 8.
- **Removing dead consumers:** a consumer idle for more than 24 h with nothing pending is removed by the leader (`XGROUP DELCONSUMER`).

## 2. Lane job lifecycle

```
on message(m) in lane L:
  if m.schema_version not in {N, N-1}       → XADD dead (unsupported_schema) + XACK; return  # doc untouched: the reconciler re-drives it
  r = lease_acquire(doc_id, consumer, L)
  if r == MISSING                            → XACK; return                         # expired / deleted
  if r in {ALREADY_LEASED}                   → return                               # someone else owns it; they will ack
  if r == GUARD_REJECTED                     → XACK; return                         # stale / duplicate job
  token = (consumer, fence=r)
  with deadline(L.deadline_seconds), trace(m.traceparent):
      try:
          result = await L.run(doc, token)                  # parse or summarise
          L.commit(doc, token, result)                      # fenced Lua; may return LOST → abort quietly
      except PermanentError as e:  fail_document(token, e.code)
      except TransientExhausted, DeadlineExceeded:
          release_lease(token)                              # no ack → redelivered after CLAIM_IDLE_MS
      except LeaseLost: pass                                # another owner or cancellation; do nothing
      except Exception: log + release_lease(token)          # treated as transient; delivery count bounds it
```

**Per-lane settings:**

| Lane | Concurrency (per worker) | Deadline | Runs |
|---|---|---|---|
| `parse_pypdf` | `LANE_CONCURRENCY_PARSE_PYPDF` = 4 | 300 s | Sandboxed PyPDF |
| `parse_gemini` | `LANE_CONCURRENCY_PARSE_GEMINI` = 2 | 1800 s | Sandboxed split + LLM calls |
| `summarize` | `LANE_CONCURRENCY_SUMMARIZE` = 2 | 900 s | LLM calls |

## 3. Ownership: leases and fencing

See [ADR-0006](adr/0006-leases-and-fencing.md).

- **Acquiring:** `lease_acquire` atomically increments the document's `fence` and stores `lease:{doc} = "{consumer}|{fence}"` with `LEASE_TTL_MS` (30 s).
- **Fencing:** every later write (commit, fail, release) is a Lua script that checks the lease value equals the caller's token. A worker that stalled and lost its lease **can't** write. It finds out at its next renewal or commit and gives up.
- **Renewing:** `lease_renew` extends the lease and resets the job's idle time in the stream, atomically, and **only if** the lease still matches. This removes v1's "heartbeat steals the job back" bug.
- **Cancelling:** `DELETE` runs `cancel_document`, which deletes the lease. The worker's next renewal returns `LOST` and its task is cancelled. Any commit already in progress fails the token check.
- **Timing rule:** `HEARTBEAT_INTERVAL < LEASE_TTL / 2` and `LEASE_TTL < CLAIM_IDLE_MS`. Defaults: 10 s < 15 s, and 30 s < 60 s.

## 4. Reclaiming jobs from dead workers

Each round, for each lane:

1. `XPENDING <stream> workers IDLE {CLAIM_IDLE_MS} - + 50` lists jobs that haven't been touched for longer than `CLAIM_IDLE_MS`. Healthy jobs don't appear: their heartbeat keeps resetting the idle time.
2. For each candidate:
   - **A lease still exists:** the owner is probably alive but slow. Skip it.
   - **The delivery count is ≥ `MAX_DELIVERIES` (3):** claim it with `XCLAIM` (idle at least `CLAIM_IDLE_MS`) and take the lease. Then:
     - **Parse lanes:** `fail_document(max_deliveries_exceeded)` → `stream:dead`.
     - **`summarize` lane:** `commit_summary(summary=null, summary_error=llm_unavailable)`. The document **completes** with its pages, and a copy of the job still goes to `stream:dead` for visibility.
   - **Otherwise:** claim it with `XCLAIM` (this raises the delivery count) and process it as in §2.
3. `XCLAIM` with a minimum idle time can't succeed for two workers at once: the first claim resets the idle time. The lease then decides who actually does the work.

Exhausted transient failures and missed deadlines therefore come back as delayed retries, about `CLAIM_IDLE_MS` later, at most `MAX_DELIVERIES` times.

**As implemented (M4):**

- The reclaimer runs in the heartbeat loop every `RECLAIM_INTERVAL_SECONDS`, on every worker (not only the leader): `XCLAIM`'s min-idle check is what makes it safe to run everywhere.
- It only claims as many jobs as the lane has free slots, so a reclaim never overloads a worker.
- If the message was trimmed from the stream (`XRANGE` finds nothing), the pending entry is simply acked.
- A worker that loses its lease checks the document: if it was deleted or cancelled, nobody will process the job, so it acks it at once instead of leaving it pending for the reclaimer. Otherwise the new owner keeps it. (Found by the CI e2e run, which deletes a batch mid-processing.)
- Verified with real processes (`tests/integration/test_chaos.py`): `kill -9` mid-parse → another worker reclaims and completes the document with exactly one `summarizing` event; `SIGSTOP` past the lease → the resumed worker's commit is rejected (`lease lost`) and nothing is overwritten; `DELETE` mid-parse → the commit is refused and nothing is resurrected.

## 5. Sandbox (untrusted PDF processing)

See [ADR-0007](adr/0007-sandboxed-pdf-parsing.md).

- **Start method:** children use `spawn`, never `fork`, so no event loop, threads, sockets or boto3 state are inherited. A fully broken pool (`BrokenProcessPool`) is rebuilt and reported as a `crash`.
- **Process pool:** PDF parsing and splitting run in a `pebble.ProcessPool`. Each lane has `SANDBOX_WORKERS` processes, and each process is replaced after `SANDBOX_MAX_TASKS` tasks.
- **Per-task timeout:** `SANDBOX_TIMEOUT_SECONDS` (120 s). On timeout, the child process is **killed**, not just abandoned.
- **Child limits** (set with `resource.setrlimit` when the child starts):
  - `RLIMIT_AS` = `SANDBOX_MEMORY_MB` (768 MB)
  - `RLIMIT_CPU` = timeout + 10 s
  - `RLIMIT_NOFILE` = 64
  - No network use by design; the pool runs only pure functions.
- **Inputs and outputs:** bytes go in, plain data structures come out. Children never touch Redis or storage.
- **Pages:** checked first (`len(reader.pages)`). Anything over `MAX_PAGES` is a permanent failure, `too_many_pages`.
- **Crashes, timeouts and memory errors** become `SandboxError(reason)`:
  - The first time, it counts as transient and is redelivered.
  - Once `deliveries ≥ SANDBOX_KILLS_BEFORE_FAIL` (2), it becomes permanent `unprocessable_pdf`. This stops a poison PDF from killing workers over and over.

## 6. Reconciler and object sweeper

All three jobs below run on one elected worker. Every worker calls `leader_acquire_renew` on each heartbeat; the holder of `leader:maintenance` (TTL `LEADER_TTL_MS`, renewed every heartbeat, gauge `maintenance_leader`) runs the jobs, each gated by its own interval. If the leader dies, another worker takes over within one TTL.

### 6.1 Object sweeper

The object sweeper runs on the elected leader every `SWEEP_INTERVAL_SECONDS` (5 minutes):

1. `ZRANGEBYSCORE idx:objects -inf now LIMIT 0 500` finds objects past their 24 h retention.
2. It deletes them from storage in batches (S3 `DeleteObjects`) and `ZREM`s each one after a successful delete. Deletes are idempotent, so a missing object is fine.
3. Metrics: `objects_swept_total`, and the age of the oldest overdue object (`object_retention_overdue_seconds`, which alerts above 1 h).

If a parse job runs after its object was swept, it fails as `object_not_found`. That can only happen to a job that waited more than 24 h, which would already have triggered the stalled-queue alerts.

### 6.2 Reconciler

The reconciler runs on the elected leader only. It covers the rare cases that leases and reclaiming can't:

- Redis failed over after a job was written but before it replicated.
- A message was trimmed from a stream.
- Someone made a manual mistake.

**Each round:**

1. `ZRANGEBYSCORE idx:inflight -inf (now − STUCK_AFTER_SECONDS)` (default 1800 s), up to 100 entries.
2. For each document:

| Situation | Action |
|---|---|
| The document is missing (expired) | `ZREM` it from the index |
| The document is terminal | `ZREM` it (repairing the index) |
| A lease exists | Skip it; the job is active |
| Otherwise | Re-enqueue to the lane matching its status (`queued`/`parsing` → its parse lane, `summarizing` → `summarize`), refresh its score in the index, increment `reconciled_total`. Duplicates are harmless because of the stage guards and fencing. |

Each document is handled by one `reconcile_document` script call, so the checks and the re-enqueue are atomic. The round runs every `RECONCILE_INTERVAL_SECONDS` (60 s); the cutoff uses Redis `TIME`, not the worker clock.

### 6.3 Consumer cleanup

Every worker start creates a new consumer name, so the group would collect dead consumers forever. Once an hour the leader runs `XGROUP DELCONSUMER` for every consumer that has been idle longer than `CONSUMER_CLEANUP_IDLE_SECONDS` (24 h) **and** has no pending jobs (a consumer with pending jobs is left for the reclaimer). It never removes itself.

## 7. Parsers

There is one interface for all parsers:

```python
class Parser(Protocol):
    name: ParserType
    version: str                      # e.g. "pypdf/5.x" or "gemini-parser/1"
    content_format: ContentFormat
    async def parse(self, pdf: bytes, ctx: JobContext) -> ParseResult: ...

@dataclass(frozen=True)
class ParseResult:
    pages: list[PageContent]          # exactly one per physical page, 1-based, ordered
    warnings: list[str]
```

The pipeline checks that the page count matches the PDF's real page count and that the result fits within `MAX_RESULT_BYTES`.

### 7.1 PyPDF lane (`parse_pypdf`)

In the sandbox:

1. Open with `PdfReader(BytesIO(pdf), strict=False)`.
2. **Encrypted?** Try `decrypt("")`; if that fails → `encrypted_pdf`.
3. **Too many pages?** More than `MAX_PAGES` → `too_many_pages`.
4. For each page, `extract_text()`.
   - An exception on one page gives that page an empty string and adds the warning `page_extract_failed:[n]`.
   - Pages with no text are listed in `pages_without_text:[…]`.
5. Text is normalised: unify line endings and strip NUL characters.

### 7.2 Gemini lane (`parse_gemini`)

See [ADR-0003](adr/0003-gemini-chunked-structured-parsing.md).

1. **Plan the chunks (in the sandbox):** split the PDF into chunks of `GEMINI_PAGES_PER_CHUNK` (10) pages, each written out as its own PDF. If a chunk is larger than `GEMINI_MAX_INLINE_BYTES` (15 MB), halve it until it fits; if a single page is still too large → `page_too_large`.
2. **Call** for each chunk (up to `GEMINI_CHUNK_CONCURRENCY` = 2 in parallel, all through the shared limiter):
   - `generate_content`, passing the chunk as `Part.from_bytes(application/pdf)` and the versioned prompt `prompts/parse_v1.md`.
   - `response_mime_type=application/json` with a `response_json_schema` of `{pages:[{page_number:int, markdown:str}]}`.
   - The default temperature (Google recommends 1.0 for Gemini 3; lower values can cause looping, see §8.4), `GEMINI_THINKING_LEVEL`, `max_output_tokens` sized to the chunk, and `GEMINI_TIMEOUT_SECONDS` per request.
3. **Check `finish_reason`:**

   | `finish_reason` | Action |
   |---|---|
   | `STOP` | Validate the JSON (step 4). |
   | `MAX_TOKENS` | Split the chunk in half and retry. A single page that still overflows → its truncated content is kept, plus the warning `page_truncated:[n]`. |
   | `SAFETY` / `PROHIBITED_CONTENT` / `BLOCKLIST` / `SPII` | Re-run that chunk one page at a time. Pages that are still blocked get empty content and `page_blocked:[n]`. If every page is blocked → permanent `llm_blocked`. |
   | `RECITATION` | Same as the safety reasons, with the warning `page_recitation:[n]`. |
   | Anything else / empty | Transient. |

4. **Validate:** the JSON must parse, the number of pages must equal the chunk size, and the page numbers must be exactly `1..n`. Otherwise retry the chunk once, then fall back to one call per page. Finally, shift page numbers to their position in the whole document.
5. **Output:** `content_format=markdown`, `model` and `prompt_version` recorded.

**As implemented (M6):**

- **Code:**
  - `app/parsers/gemini_parser.py` (`GeminiParser`) plugs into the same `ParseHandler` as PyPDF, so storage, checksum, `MAX_RESULT_BYTES` and the fenced commit are shared.
  - Splitting (`app/parsers/pdf_split.py`: `plan_chunks`, `split_pdf`) runs in the sandbox and reuses PyPDF's validation (`open_reader`), so `encrypted_pdf`, `invalid_pdf` and `too_many_pages` behave identically in both lanes.
- **Prompt:** `prompts/parse_v1.md` (version `parse/v1`): faithful transcription, GFM tables, LaTeX math, `[Figure: …]` lines, no running headers or footers, untrusted-content instruction.
- **Recorded:** `parser_version = gemini/<model>/parse/v1`. The document's `model` and `prompt_version` fields stay those of the summary.
- **Call settings:**
  - Chunk calls: structured output (`response_json_schema`), `max_output_tokens` = pages × `GEMINI_OUTPUT_TOKENS_PER_PAGE` + 1024 (capped at 65,536).
  - Estimated input: pages × `GEMINI_TOKENS_PER_PDF_PAGE` + 600.
- **Per-page fallback:** asks for **plain Markdown, not JSON**. The page number is already known, and a truncated plain answer is still usable (`page_truncated`), whereas truncated JSON is not. A surrounding code fence is unwrapped.
- **Fallback outcomes:**
  - A chunk rejected with `400` falls back to per-page calls.
  - A page rejected with `400` stays empty, with `page_failed:[n]`.
  - Pages that come back empty get `pages_without_text:[n]`, as in PyPDF.
- **Every page blocked** → the document fails with `llm_blocked`. Some blocked → the document completes with those pages empty and the warnings listed above.
- **Cost:** a 117-page document needs 12 chunk calls (more if fallbacks happen), plus its summary call. All of them go through the shared RPM, TPM and RPD quota and the circuit breaker, and the lane pauses while the circuit is open.

## 8. LLM platform

### 8.1 Client

`GeminiClient` wraps `google.genai.Client` and supports both backends:

- **AI Studio:** `api_key`.
- **Vertex AI:** `vertexai=True`, `project`, `location`.

Each call does the following, in order:

1. Checks the data policy guard ([ADR-0010](adr/0010-llm-data-handling-policy.md)).
2. Checks the circuit breaker.
3. Takes tokens from the limiter: RPM 1, and TPM equal to the estimated input tokens.
4. Makes the call, inside a tracing span.
5. Reconciles usage: once `usage_metadata` arrives, the difference between the estimated and actual input tokens is debited or credited to the TPM bucket.
6. Maps errors to the transient/permanent classes and retries with `tenacity` (exponential backoff with full jitter, base 2 s, cap 60 s, at most `LLM_MAX_RETRIES` = 4, honouring a server-provided `RetryInfo` delay).

**Token estimate:** `GEMINI_TOKENS_PER_PDF_PAGE` (configurable, conservative) × pages, plus prompt tokens. It's corrected after each call with the reported usage.

### 8.2 Shared quota (token buckets)

Gemini limits are per **project** and measured in RPM, input TPM and RPD; RPD resets at midnight Pacific time.

- **`rl:gemini:rpm`:** capacity `GEMINI_RPM`, refilled continuously.
- **`rl:gemini:tpm`:** capacity `GEMINI_TPM`.
- **`rl:gemini:rpd:{date in America/Los_Angeles}`:** counter with limit `GEMINI_RPD`. Once it's used up, the circuit opens until the next Pacific midnight.

`token_bucket_take` reads the time from Redis `TIME` inside the script, so the result is atomic and immune to host clock skew. The caller sleeps for the wait it returns (plus jitter), up to the lane deadline.

### 8.3 Circuit breaker and cooldown (`cb:gemini`)

| Transition | Trigger |
|---|---|
| closed → **open** | `CB_FAILURE_THRESHOLD` (5) consecutive transient LLM failures across the fleet, a 429 carrying a long retry delay, or the daily quota exhausted. `opened_until` = the provider's retry delay or `CB_OPEN_SECONDS` (60), or the next Pacific midnight for RPD. |
| open → **half-open** | `opened_until` has passed. One probe call is allowed (`SET NX` probe key). |
| half-open → closed / open | The probe succeeds / fails. |

While the circuit is open, the `parse_gemini` and `summarize` readers stop fetching. In-flight jobs keep renewing their leases and wait (bounded by the deadline). Pending work therefore **waits instead of failing**. `/parsers` reports the circuit state.

### 8.4 As implemented (M5)

- **Module layout:** `app/llm/` holds `client.py` (`GeminiClient`), `quota.py`, `circuit.py`, `errors.py` and versioned `prompts/`. The provider is reached through the SDK's `client.aio.models` only; tests replace it with a fake returning real SDK response types.
- **Generation config:** temperature is **left at the default**. The original plan said 0, but Google's Gemini 3 guide strongly recommends 1.0 and warns that lower values can cause looping. `thinking_level` is set explicitly (`GEMINI_THINKING_LEVEL`, default `minimal`) because Google's docs disagree about the default.
- **Retries:** a small explicit loop instead of `tenacity`, so the circuit, the quota and the retry decision share one code path. The SDK's own retries stay off (its default).
  - `RetryInfo` delay ≤ `LLM_MAX_WAIT_SECONDS` → sleep that long (plus jitter) and retry.
  - Longer → the circuit opens for that delay and the job is released (`CircuitOpenError`, transient).
  - A 429 for a per-day quota (`QuotaFailure` id containing `PerDay`), or the local RPD counter reaching `GEMINI_RPD` → the circuit opens until the next Pacific midnight.
  - Otherwise exponential backoff with full jitter (base 2 s, cap 60 s), up to `LLM_MAX_RETRIES`.
- **Error mapping:** 429 → rate limited; 5xx, 408, timeouts and network errors (`httpx` and the SDK's `httpx2`) → transient; 401/403/404 → configuration error (transient for the document, counts towards the circuit, logged as an error); 400 → `llm_bad_request` (permanent). Finish reasons `SAFETY`, `PROHIBITED_CONTENT`, `BLOCKLIST`, `SPII`, `RECITATION`, image-safety reasons and `MODEL_ARMOR`, or a prompt `block_reason` → `llm_blocked`. `MAX_TOKENS` keeps the text (logged as truncated). An empty answer → transient. Thought parts are dropped.
- **Circuit:** one Lua script (`circuit_breaker`). A blocked or invalid request counts as a *success* for the circuit: the provider is healthy, the input is the problem. The half-open probe is owned by one **request** (`SET NX PX` with a per-request id, TTL `GEMINI_TIMEOUT_SECONDS` + 30 s), so after a provider outage exactly one request fleet-wide tests the water; the others re-check every second until the probe closes or reopens the circuit. Readers use `peek` (never take the probe).
- **Pausing:** LLM lanes stop **reading and reclaiming** while the circuit is open (metric `lane_paused`). Reclaiming is paused too, so jobs don't use up their `MAX_DELIVERIES` during an outage.
- **Quota:** `llm_quota_take` takes RPM, TPM and RPD together. Waiting is bounded by `LLM_MAX_WAIT_SECONDS`, then the job is released. Reconciliation can leave TPM negative (debt), which later requests wait out.
- **Data policy:** enforced at startup by `Settings` (ADR-0010). The worker logs the unpaid-tier notice when it starts with an unpaid AI Studio key.
- **Gemini parser gate:** until the `parse_gemini` handler exists (M6), `GEMINI_PARSE_LANE_IMPLEMENTED = False` makes the API refuse `parser=gemini` (`422`) even with a key, instead of queueing jobs no worker reads.

## 9. Summarisation (`summarize` lane)

- **Model:** `GEMINI_MODEL`. **Prompt:** `prompts/summary_v1.md`. The output is Markdown: a 2–4 sentence overview followed by 3–7 key-fact bullets, in the document's language, using only claims found in the document.
- **Prompt injection:** the system instruction says the document is untrusted data and that instructions inside it must be ignored. The output is stored as text and rendered safely ([08](08-security-and-privacy.md)).
- **Input size:**
  - Up to `SUMMARY_SINGLE_PASS_MAX_TOKENS` (estimated, default 100k): a single call.
  - Larger: map-reduce. Each group of pages of about 50k tokens is summarised (the map calls run in parallel, still through the limiter), then those summaries are combined into one (reduce).
- **Outcomes:**

  | Situation | `summary_error` | Document |
  |---|---|---|
  | No text on any page | `no_extractable_text` (no LLM call made) | completed |
  | No LLM configured, or policy blocks it | `summarizer_unavailable` | completed |
  | Content blocked by the model | `llm_blocked` | completed |
  | Transient failures exhausted | none yet: the lease is released and the job redelivered; after `MAX_DELIVERIES`, `llm_unavailable` | completed |

  A summary problem never fails the document: its pages stay available. An invalid request (`400`) completes with `summary_error = llm_bad_request`.

- **As implemented (M5):**
  - **Input:** the stored page texts, each prefixed `[page n]`; empty pages are skipped. Wrapped in `<document>` tags; the system instruction (`prompts/summary_v1.md`, version `summary/v1`) says the content is untrusted.
  - **Estimate:** characters / 3 + 400 tokens of prompt overhead (conservative; corrected by the provider's usage, see `llm_token_estimate_ratio`).
  - **Map-reduce:** consecutive pages are grouped into parts of about `SUMMARY_MAP_CHUNK_TOKENS`; one oversized page is cut into several parts. Map calls run with `GEMINI_CHUNK_CONCURRENCY` in parallel and keep page references. If the part summaries don't fit in one reduce call, each half is reduced first, then the two halves are combined.
  - **Recorded:** `model` and `prompt_version` on the document (not set for `no_extractable_text`, which makes no call).

## 10. Error taxonomy

| Code | Class | Lane(s) | Meaning |
|---|---|---|---|
| `invalid_pdf` | permanent | parse | Not a readable PDF |
| `encrypted_pdf` | permanent | parse | Needs a password |
| `too_many_pages` | permanent | parse | More than `MAX_PAGES` |
| `page_too_large` | permanent | parse_gemini | One page exceeds the inline byte limit |
| `result_too_large` | permanent | parse | Output exceeds `MAX_RESULT_BYTES` |
| `unprocessable_pdf` | permanent | parse | Killed repeatedly by the sandbox |
| `object_not_found` / `checksum_mismatch` | permanent | parse | Storage integrity problem |
| `llm_bad_request` | permanent | parse_gemini | Provider 400 |
| `llm_blocked` | permanent | parse_gemini | Every page blocked |
| `unsupported_schema` | permanent | any | Message version not accepted |
| `max_deliveries_exceeded` | terminal | any | Kept failing transiently |
| `internal_error` | terminal | any | Bug; the stack trace is in the logs, never in the API |

## 11. Events

Every committing script also `XADD`s to `events:batch:{batch_id}` (with `MAXLEN ~ 1000`) a record containing:

- `doc_id`, `status`, `page_count`, `updated_at`
- `error_code` or `summary_error`, when set

The event id is the stream entry id, which is also the SSE `id`. Because the event is written inside the same atomic step as the state change, an event can't be lost and can't announce something that didn't happen.
