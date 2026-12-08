# Runbook: Redis memory high

**Symptoms:** uploads fail with `503 service_unavailable`; logs show `OOM command not
allowed`; Redis container memory near its limit.

Redis runs with `maxmemory-policy noeviction` (`infra/redis/redis.conf`): when memory is
full, writes fail instead of silently dropping streams, leases or results. Reads keep working.

## 1. How full?

```bash
docker stats --no-stream async-pdf-processor-redis-1
grep -E "^maxmemory" infra/redis/redis.conf
```

## 2. What uses the memory?

Redis has no admin user at runtime (least privilege). The `worker` user can scan keys,
which is enough to find large ones:

```bash
docker compose exec redis sh -c 'redis-cli --user worker --pass "$(cat /run/secrets/redis_worker_password)" --no-auth-warning --memkeys --memkeys-samples 64' | tail -20
```

Typical big keys, in order of likelihood:

| Key | What it is | Bounded by |
|---|---|---|
| `doc:{id}:pages` | Parsed content | `MAX_RESULT_BYTES` (10 MB) per document, TTL `RESULT_TTL_SECONDS` (24 h) |
| `stream:parse:*`, `stream:summarize` | Job queues | `STREAM_MAXLEN` (approximate trim) |
| `events:batch:{id}` | SSE history | 1000 entries per batch, batch TTL |
| `stream:dead` | Dead letters | Approximate trim; replay or let them age out |

## 3. Act

- **Short term:** the API sheds load by itself when a lane's backlog exceeds
  `MAX_LANE_BACKLOG` (`503 overloaded` with `Retry-After`). To free memory sooner, lower
  `RESULT_TTL_SECONDS` (applies to new results) or delete old batches through the API
  (`DELETE /api/v1/batches/{id}`).
- **Capacity:** raise `maxmemory` in `infra/redis/redis.conf` (and the container's memory
  limit), then `docker compose up -d --force-recreate redis`. Size it as described in
  [09 §4](../09-operations.md#4-capacity-planning): peak in-flight plus retained results ×
  average size × 1.5.
- **Never** switch to an evicting policy: evicting a lease or a stream entry corrupts
  processing state.
