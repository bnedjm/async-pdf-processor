# Runbook: queue stalled / documents not finishing

**Symptoms:** documents stay `queued`, `parsing` or `summarizing`; alerts `QueueStalled`,
`NoWorkers`, `ReconcilerActive` or `RetentionOverdue`; `demo.sh` times out.

Work through the checks in order; each one rules out a layer.

## 1. Are workers running?

```bash
docker compose ps worker
docker compose logs worker --tail 50 | grep -v heartbeat
```

- Not running, or restarting: the logs show why (a crash at import or config validation
  prints a traceback right at the start). Fix, then `docker compose up -d --build worker`.
- `lane needs an LLM backend; not consuming lane=parse_gemini`: expected without a
  Gemini key (the API then refuses `parser=gemini` anyway).

## 2. Is the LLM circuit open? (`parse_gemini` and `summarize` only)

```bash
curl -s -H "Authorization: Bearer $ADMIN_KEY" http://localhost:8080/api/v1/admin/queues | python3 -m json.tool
```

`"circuit": "open"` → the LLM lanes pause on purpose (they neither read nor reclaim).
See [gemini.md](gemini.md) §4 for the reason in the logs. PyPDF parsing is unaffected.

## 3. Where is the work?

In the same `/admin/queues` output, per lane:

| Field | Meaning | If high |
|---|---|---|
| `lag` | Not delivered to any worker yet | Workers are busy or not reading this lane: scale (`docker compose up -d --scale worker=3`) or check step 1/2 |
| `pending` | Delivered, not acknowledged | Jobs in progress, or held by a dead worker; the reclaimer takes them after `CLAIM_IDLE_MS` (60 s) |
| `oldest_pending_idle_ms` | Age of the oldest pending job | Far above 60 000 while workers are up → the reclaimer isn't running: look for `reclaim failed` in worker logs |
| `consumers[].idle_ms` | Time since a consumer last read | Old consumers with `pending > 0` are dead workers whose jobs will be reclaimed |

## 4. Leases and recovery

```bash
docker compose logs worker | grep -E "job reclaimed|lease lost|reconcil|max_deliveries"
```

- `job reclaimed`: recovery working (worker crash or release).
- `commit rejected: lease lost`: a slow or frozen worker lost its job to another; harmless.
- Documents in `idx:inflight` for longer than `STUCK_AFTER_SECONDS` (30 min) are re-driven
  by the elected leader's reconciler (metric `reconciled_total`). It should normally be
  zero; a non-zero value after a Redis failover is expected.

## 5. Redis itself

```bash
docker compose ps redis
curl -s http://127.0.0.1:8000/health/ready
```

`/health/ready` reports `redis`, `scripts` and `storage`. `scripts: fail` with Redis up
usually means a stale ACL (fix: `docker compose up -d --force-recreate redis api worker`).
Memory full → writes fail with `503 service_unavailable`: see
[redis-memory-high.md](redis-memory-high.md).

## 6. Still stuck

Collect, then open an issue:

```bash
docker compose logs --since 30m worker api > /tmp/stuck-logs.txt
curl -s -H "Authorization: Bearer $ADMIN_KEY" http://localhost:8080/api/v1/admin/queues > /tmp/queues.json
```
