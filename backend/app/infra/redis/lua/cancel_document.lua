-- Cancel an in-flight document before erasure (docs/04-data-model.md §6, ADR-0006).
-- Revoking the lease makes any worker's next fenced write fail, so it gives up.
-- KEYS[1] doc hash, KEYS[2] lease, KEYS[3] idx:inflight, KEYS[4] batch events stream
-- ARGV[1] doc_id, ARGV[2] now (RFC 3339)
-- Returns: 0 = document missing, 1 = cancelled (was in flight), 2 = already terminal
local status = redis.call('HGET', KEYS[1], 'status')
if not status then
  return 0
end
redis.call('DEL', KEYS[2])
redis.call('ZREM', KEYS[3], ARGV[1])
if status == 'completed' or status == 'failed' or status == 'cancelled' then
  return 2
end
redis.call('HSET', KEYS[1], 'status', 'cancelled', 'updated_at', ARGV[2], 'finished_at', ARGV[2])
redis.call('XADD', KEYS[4], 'MAXLEN', '~', '1000', '*',
  'doc_id', ARGV[1], 'status', 'cancelled', 'updated_at', ARGV[2])
return 1
