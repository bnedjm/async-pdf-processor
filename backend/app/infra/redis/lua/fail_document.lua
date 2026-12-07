-- Terminal failure of a document (docs/04 §6, docs/05 §10). Fenced by the lease.
-- KEYS[1] doc, KEYS[2] lease, KEYS[3] batch events, KEYS[4] source stream,
-- KEYS[5] idx:inflight, KEYS[6] dead-letter stream
-- ARGV[1] token, ARGV[2] group, ARGV[3] message id, ARGV[4] now, ARGV[5] error_code,
-- ARGV[6] error_message, ARGV[7] doc_id, ARGV[8] batch_id, ARGV[9] lane,
-- ARGV[10] deliveries, ARGV[11] source stream name, ARGV[12] ttl seconds, ARGV[13] expires_at
-- Returns 1 failed, 0 lease lost
if redis.call('GET', KEYS[2]) ~= ARGV[1] then
  return 0
end
local now = ARGV[4]
redis.call('HSET', KEYS[1], 'status', 'failed', 'error_code', ARGV[5],
  'error_message', ARGV[6], 'finished_at', now, 'updated_at', now, 'expires_at', ARGV[13])
redis.call('XADD', KEYS[6], 'MAXLEN', '~', '10000', '*',
  'doc_id', ARGV[7], 'batch_id', ARGV[8], 'lane', ARGV[9], 'error_code', ARGV[5],
  'error_message', ARGV[6], 'deliveries', ARGV[10], 'failed_at', now,
  'source_stream', ARGV[11], 'source_id', ARGV[3])
redis.call('XADD', KEYS[3], 'MAXLEN', '~', '1000', '*',
  'doc_id', ARGV[7], 'status', 'failed', 'error_code', ARGV[5], 'updated_at', now)
redis.call('XACK', KEYS[4], ARGV[2], ARGV[3])
redis.call('DEL', KEYS[2])
redis.call('ZREM', KEYS[5], ARGV[7])
local ttl = tonumber(ARGV[12])
redis.call('EXPIRE', KEYS[1], ttl)
redis.call('EXPIRE', KEYS[3], ttl)
return 1
