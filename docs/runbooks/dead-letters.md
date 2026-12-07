# Runbook: dead letters and stuck jobs

Admin endpoints need a key with the `admin` scope. In local development:

```bash
export API_KEY="$(python3 scripts/create_api_key.py --id ops --admin)"
export API=http://127.0.0.1:8000/api/v1
```

The script prints the key once and stores only its hash in `secrets/api_keys.json`; the API picks it up within `API_KEYS_RELOAD_SECONDS`. If `ops` already exists, revoke it first or pick another id.

## 1. Look at the queues

```bash
curl -s -H "Authorization: Bearer $API_KEY" $API/admin/queues
```

What to look for:

| Field | Healthy | Investigate when |
|---|---|---|
| `lag` | near 0 | it keeps growing: not enough workers, or a lane isn't consumed |
| `pending` | ≤ the lane's total concurrency | well above it: jobs held by dead consumers (the reclaimer should drain them within `CLAIM_IDLE_MS` + `RECLAIM_INTERVAL_SECONDS`) |
| `oldest_pending_idle_ms` | below `CLAIM_IDLE_MS` | far above it: the reclaimer isn't running (check worker logs for `reclaim failed`) |
| `dead_letter` | 0 or stable | rising |

A `parse_gemini` lane with a growing `length` and no consumers is expected until M6.

## 2. Browse dead letters

```bash
curl -s -H "Authorization: Bearer $API_KEY" "$API/admin/dead-letters?limit=20"
curl -s -H "Authorization: Bearer $API_KEY" "$API/admin/dead-letters?lane=summarize"
```

Newest first. Pass the response's `next_cursor` as `cursor=` for the next page.

| `error_code` | Meaning | Replay? |
|---|---|---|
| `invalid_pdf`, `encrypted_pdf`, `too_many_pages`, `result_too_large` | The input itself is the problem | No; the user should upload a different file |
| `unprocessable_pdf` | The sandbox killed the parser repeatedly (bomb, runaway memory or CPU) | Only after a parser or limits change |
| `max_deliveries_exceeded` | Workers kept dying or timing out on this job | Yes, once the cause (crashes, deadlines) is fixed |
| `object_not_found` | The upload was swept or lost before parsing | No; it can't succeed |
| `llm_unavailable` (lane `summarize`) | The summary gave up; the document **completed** with its pages | Yes, to get a summary once the LLM is reachable |
| `unsupported_schema` | A message from an incompatible version | No; `409`. Investigate the deploy |

## 3. Replay

```bash
export ENTRY=1765123456789-0
curl -s -X POST -H "Authorization: Bearer $API_KEY" $API/admin/dead-letters/$ENTRY/replay
```

- `202`: the document is back in its lane (`queued`, or `summarizing` for a summary); the entry is removed.
- `404`: no such entry (already replayed?).
- `409 not_replayable`: the document was deleted, cancelled or expired, the entry has no document, or a worker currently holds its lease (try again later).

Replay is atomic and safe to repeat: a second call returns `404`.

## 4. Jobs that look stuck without being dead-lettered

- **Pending for a long time:** the reclaimer should take them. Worker logs show `job reclaimed`; metric `reclaimed_total{lane}`.
- **In `idx:inflight` but in no stream** (e.g. after a Redis failover): the elected leader's reconciler re-drives documents older than `STUCK_AFTER_SECONDS` (30 min). Metric `reconciled_total{lane}`; gauge `maintenance_leader` shows which worker runs it.
- **Uploads older than 24 h still in storage:** gauge `object_retention_overdue_seconds`; the sweeper runs every `SWEEP_INTERVAL_SECONDS` on the leader.
