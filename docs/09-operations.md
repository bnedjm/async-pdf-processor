# 09 — Operations: observability, SLOs, capacity, runbooks

## 1. Telemetry

### Logs

- **Format:** JSON lines to stdout.
- **Fields on every line:** `ts`, `level`, `logger`, `msg`, `service`, `env`, `version`, `request_id` / `trace_id`, `span_id`.
- **Fields where relevant:** `principal`, `batch_id`, `doc_id`, `lane`, `fence`, `delivery`, `consumer`.
- **Redaction:** a filter scrubs `authorization`, `api_key`, `*_secret` and `password` values and refuses to log content fields.

### Traces (OpenTelemetry, optional exporter)

- A request span covers the upload: FastAPI's native OpenTelemetry server span (with an incoming `traceparent` honoured), plus its dependency and endpoint spans. Probes and `/metrics` are excluded.
- The upload's span context is stored **on the document** (`trace_parent`), not in each job message: every lane job, reclaim, reconciler re-drive and dead-letter replay continues the same trace without passing it through every message and Lua script.
- The worker continues the trace: one `CONSUMER` span per lane job (`doc_id`, `lane`, `delivery`, `fence`), with child spans `storage.get`, `parse` → `sandbox`, `llm.generate` (every LLM call), `commit_parse` / `commit_summary`.
- The result is one end-to-end trace from the upload to `completed`, visible in Jaeger with the `observability` profile.

### Metrics (Prometheus)

**API** (`/metrics` on each process; multiprocess mode for uvicorn workers):

| Metric | Type | Labels |
|---|---|---|
| `http_requests_total` | counter | `route`, `method`, `status` |
| `http_request_duration_seconds` | histogram | `route`, `method` |
| `upload_files_total` | counter | `parser`, `outcome` = `accepted` \| `rejected` (validation) |
| `upload_bytes_total` | counter | — |
| `sse_connections` | gauge | — |
| `rate_limited_total` | counter | `kind` = `principal` \| `backlog` |
| `idempotent_replays_total` | counter | — |

**Worker:**

| Metric | Type | Labels |
|---|---|---|
| `lane_jobs_total` | counter | `lane`, `outcome` = `completed` \| `failed` \| `released` \| `lease_lost` \| `guard_skipped` |
| `lane_job_duration_seconds` | histogram | `lane` |
| `lane_queue_wait_seconds` | histogram | `lane` (time from `enqueued_at` to start) |
| `lane_inflight` | gauge | `lane` |
| `stream_length` | gauge | `stream` |
| `stream_pending` | gauge | `stream` |
| `stream_lag` | gauge | `stream` |
| `stream_oldest_pending_age_seconds` | gauge | `stream` |
| `dead_letter_total` | counter | `lane`, `code` |
| `reclaimed_total`, `reconciled_total`, `lease_lost_total` | counter | `lane` |
| `sandbox_kills_total` | counter | `reason` = `timeout` \| `memory` \| `crash` |
| `llm_requests_total` | counter | `provider`, `purpose` (`summary`, `summary_map`, `summary_reduce`, later `parse`), `outcome` (`ok`, `llm_blocked`, `llm_bad_request`, `ratelimited`, `transient`, `config`) |
| `llm_request_duration_seconds` | histogram | `provider`, `purpose` |
| `llm_tokens_total` | counter | `provider`, `kind` = `input` \| `output` (as reported by the provider) |
| `llm_quota_wait_seconds` | histogram | `provider`: time waiting for the shared RPM/TPM quota |
| `llm_token_estimate_ratio` | histogram | `provider`: actual / estimated input tokens (estimate quality) |
| `llm_circuit_state` | gauge | `provider`: 0 closed, 1 half-open, 2 open |
| `lane_paused` | gauge | `lane`: 1 while an LLM lane stops reading because the circuit is open |

The leader samples queue gauges every 15 s from `XLEN` / `XINFO GROUPS` / `XPENDING`, so N workers don't all poll Redis. A worker that loses leadership clears its queue gauges, so two workers never report them at once (query them with `max by (stream)`).

**Local stack:** `docker compose --profile observability up -d` runs Prometheus (scraping the API and every worker replica through Docker DNS), the alert rules from `infra/observability/alerts.yml`, Grafana with the dashboard below, and Jaeger. CI checks that the targets are up, the rules load, the dashboard is provisioned and traces from both services arrive.

## 2. SLOs and alerts

The SLO targets are in [01 §3](01-requirements.md#service-level-objectives). Alert rules ship in `infra/observability/alerts.yml`:

| Alert | Condition | Severity |
|---|---|---|
| `ApiErrorBudgetBurn` | 5xx ratio burns the 99.9 % budget at 14.4× (1 h) or 6× (6 h) | page |
| `ApiLatencyHigh` | p99 of read routes > 300 ms for 10 min | ticket |
| `PypdfLaneSlow` | p95 `lane_queue_wait_seconds{lane="parse_pypdf"}` > 20 s for 10 min | ticket |
| `QueueStalled` | `stream_oldest_pending_age_seconds` > 15 min, **or** lag growing for 15 min while `lane_jobs_total` flat | page |
| `NoWorkers` | No `worker:*:alive` keys, or no consumer with idle < 60 s, for 2 min | page |
| `DeadLettersIncreasing` | `increase(dead_letter_total[15m]) > 5` | ticket |
| `PoisonPdfs` | `increase(sandbox_kills_total[1h]) > 10` | ticket |
| `LlmCircuitOpen` | `max(llm_circuit_state) == 2` for 15 min | ticket (summaries wait; check the reason in `GET /admin/queues` and the worker logs) |
| `RedisMemoryHigh` | `used_memory / maxmemory > 0.8` (needs redis_exporter with its own Redis user; not in the local profile) | page at 0.9 |
| `RetentionOverdue` | `object_retention_overdue_seconds > 3600` (the sweeper is falling behind or not running) | ticket |
| `ReconcilerActive` | `increase(reconciled_total[1h]) > 0` | ticket (it should normally be zero) |

## 3. Dashboards

`infra/observability/grafana/async-pdf-processor.json` has these rows:

1. **Traffic:** requests, errors, latency.
2. **Lanes:** throughput, queue wait, duration, in-flight, lag.
3. **Failures:** dead-letter count by code, reclaims, lease losses, sandbox kills.
4. **LLM:** requests and outcome, tokens, limiter waits, circuit state, daily-quota use.
5. **Redis:** memory, operations per second, connections (needs redis_exporter; not in the local profile).

As shipped, the dashboard also has an **Overview** row (workers up, documents completed, dead letters, oldest pending job, open SSE streams, circuit state).

## 4. Capacity planning

**LLM requests per document** = `ceil(pages / GEMINI_PAGES_PER_CHUNK)` for the Gemini parse (0 for PyPDF) + 1 summary (+ map-reduce calls when the document is large).

**Throughput ceiling** in documents per minute ≈ `min(GEMINI_RPM / requests_per_doc, GEMINI_TPM / tokens_per_doc)`, and the daily ceiling ≈ `GEMINI_RPD / requests_per_doc`.

- **Example:** 10 RPM, 20-page Gemini documents → 2 + 1 = 3 requests each → **about 3 documents per minute**.
- **The same documents with PyPDF** need 1 request each → **about 10 documents per minute** for summaries.

On the free tier, quota is the bottleneck, not compute. Scale workers only on the PyPDF lane, or once the quota grows.

**Redis memory per document** ≈ the result size (capped at 10 MB, typically 2–50 KB per page) plus about 2 KB of metadata and events. Size `maxmemory` for peak in-flight + retained results × the average size × 1.5.

**Sandbox memory per worker** = `SANDBOX_WORKERS` × `SANDBOX_MEMORY_MB` × the number of lanes that parse PDFs. Set the container memory limit to that plus 256 MB.

## 5. Redis production settings

`infra/redis/redis.conf`:

```
maxmemory <sized per §4>
maxmemory-policy noeviction        # never silently drop streams, leases or results
appendonly yes
appendfsync everysec               # RPO ≈ 1 s
aclfile /usr/local/etc/redis/users.acl
protected-mode yes
rename-command FLUSHALL ""         # in addition to ACLs
latency-monitor-threshold 100
```

- **Host setting:** `vm.overcommit_memory=1` on Redis hosts. Without it, background saves (RDB, AOF rewrite) can fail under memory pressure, and Redis logs a warning at start.
- **High availability:** a primary with a replica and Sentinel, or a managed **non-cluster** service (e.g. Memorystore or ElastiCache with cluster mode disabled).
- **Failover:** replication is asynchronous, so a failover can lose the last ~1 s. The reconciler re-drives documents left in an inconsistent state. Documents whose upload transaction was lost entirely return 404, and the client must retry; idempotency keys make that retry safe.
- **When memory is full:** `noeviction` makes writes fail. The API maps that to `503 service_unavailable`, the alert fires, and nothing is silently lost.

## 6. Backup and disaster recovery

- **Redis, process or host crash:** AOF with `appendfsync everysec` plus an hourly RDB on the same volume. RPO ≤ 1 s.
- **Redis, volume lost:** only an off-host copy helps, and the RDB on the volume is not one. With Compose, take cold backups with `scripts/redis_backup.sh` ([runbook](runbooks/redis-backup-restore.md), about a minute of downtime each, rehearsed in CI on every change); the RPO is the time since the last one. With a managed Redis, use its snapshots or a replica, which need no downtime. Since results live 24 h, a daily backup bounds the loss to one day of results; most deployments can instead accept re-uploading. RTO target: 15 min.
- **Object storage (SeaweedFS):** objects only last 24 h, so there are no backups, by design. A lost object makes its jobs fail with `object_not_found`.
- **Why this is acceptable:** results are temporary and can be regenerated while the source PDF still exists. This is documented as acceptable for the product.

## 7. Deployments

- **Rolling restart:** start the new workers before stopping the old ones. Old workers drain on SIGTERM (within the grace period); work they didn't finish is reclaimed through the lease.
- **Message compatibility:** `schema_version` N and N-1 are accepted, so mixed-version fleets are safe for one release. When a release raises the version, **roll out the workers before the API** (the API enqueues the new version). A message too new for a worker still running is moved to `stream:dead` as `unsupported_schema` without touching the document; the reconciler re-drives the document after `STUCK_AFTER_SECONDS`, or replay it from the dead letters once every worker is upgraded ([runbook](runbooks/dead-letters.md)).
- **Lua scripts:** versioned by content hash (SHA) and loaded at startup, so old and new code can run their own versions side by side.
- **Configuration** changes go through environment and secrets; API keys are reloaded automatically when the key file changes (checked every `API_KEYS_RELOAD_SECONDS`, 30 s by default).

## 8. Runbooks (`docs/runbooks/`)

| Runbook | When to use it |
|---|---|
| [`queue-stalled.md`](runbooks/queue-stalled.md) | Documents not finishing: workers alive → circuit state → lag/pending → leases and recovery → Redis |
| [`dead-letters.md`](runbooks/dead-letters.md) | Inspect with `/admin/dead-letters`, decide by error code, replay with the admin endpoint |
| [`gemini.md`](runbooks/gemini.md) | Key, limits and model checks; quota exhausted or circuit open (pending work resumes when the circuit closes) |
| [`poison-pdf.md`](runbooks/poison-pdf.md) | `sandbox_kills_total` rising: find the documents and hashes, decide whether to raise limits or leave them failed |
| [`redis-memory-high.md`](runbooks/redis-memory-high.md) | Find large keys (`--memkeys`, as the `worker` user: there is no admin user at runtime), lower the TTL, scale `maxmemory` |
| [`redis-backup-restore.md`](runbooks/redis-backup-restore.md) | Cold backup and restore with `scripts/redis_backup.sh`; what to expect after a restore. Rehearsed in CI |
| [`rotate-secrets.md`](runbooks/rotate-secrets.md) | API keys (no restart), Gemini key, Redis ACL passwords, S3 identities |
| [`local-development.md`](runbooks/local-development.md) | Local stack, demo script, common local problems |
