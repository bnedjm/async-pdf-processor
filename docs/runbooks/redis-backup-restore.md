# Runbook: Redis backup and restore

Redis holds everything but the uploaded PDFs: document state, results, the queues and the
quota counters ([04](../04-data-model.md)). Its own persistence (AOF every second, plus an
hourly RDB) covers a crash; this runbook covers losing the volume, or going back to a
known state. Policy and RPO: [09 §6](../09-operations.md#6-backup-and-disaster-recovery).

`scripts/redis_backup.sh` does a **cold** copy: it stops the API and the worker, then
Redis, which on a clean shutdown flushes its AOF and writes its RDB; copies the volume;
and starts everything again. About a minute of downtime: the edge answers 502 meanwhile
and the UI retries. A hot copy isn't offered because the app's Redis users can't run
`BGSAVE` (their ACL excludes `@admin`, [08](../08-security-and-privacy.md#redis-acls)), and
copying a running Redis's AOF directory can catch a rewrite half-way. With a managed
Redis, use the provider's snapshots instead of this runbook.

The CI e2e job rehearses this runbook on every change: it backs up, writes a document,
destroys the Redis container and volume, restores, and checks that the backed-up document
is back byte for byte, that the later one is gone, and that new work still completes.

## Back up

From the repository root:

```bash
mkdir -p backups
scripts/redis_backup.sh backup "backups/redis-$(date -u +%Y%m%dT%H%MZ).tgz"
```

Then copy the file **off the host** (object storage in another account or region, with
its own retention). It contains document content, so it's as sensitive as the data:
encrypt it at rest and limit who can read it. Keep backups no longer than the data
retention allows ([08 §4](../08-security-and-privacy.md#4-privacy)): a deleted
document survives in older backups until they expire.

## Restore

1. Copy the backup to the host and check it: `tar -tzf FILE.tgz` lists `appendonlydir/`
   and `dump.rdb`.
2. Restore. This **replaces** the volume's contents; everything written since the backup
   is lost:

   ```bash
   scripts/redis_backup.sh restore backups/redis-20261208T0300Z.tgz
   ```

   It works on a new host too: Compose creates the volume if it's missing.
3. Verify:
   - `scripts/compose_wait.py` reports every service healthy (the script runs it).
   - A document you know read back: `GET /api/v1/documents/{id}` → `200`.
   - `GET /api/v1/admin/queues` (admin key) shows the lanes, and new uploads complete.

## After a restore

- **Documents uploaded after the backup** are unknown to Redis. Their PDFs stay in object
  storage until the bucket lifecycle rule removes them (2 days), since the sweeper only
  knows objects recorded in Redis.
- **Documents that were in flight at backup time** are picked up again: by the reclaimer
  for jobs still pending in a stream, otherwise by the reconciler after
  `STUCK_AFTER_SECONDS` (30 min). Those whose PDF has since expired fail with
  `object_not_found`; their owners re-upload.
- **Quota counters** go back to the backup's values. If that under-counts today's Gemini
  usage, the provider's own 429s and the circuit breaker take over ([gemini](gemini.md)).
- **Results past their TTL** at restore time expire right away: Redis stores absolute
  expiry times.
