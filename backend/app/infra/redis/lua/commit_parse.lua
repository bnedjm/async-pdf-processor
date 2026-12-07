-- Atomic hand-off parse lane -> summarize lane (ADR-0005/0006, docs/04 §6).
-- KEYS[1] doc, KEYS[2] lease, KEYS[3] pages, KEYS[4] summarize stream,
-- KEYS[5] batch events, KEYS[6] source stream, KEYS[7] idx:inflight
-- ARGV[1] token, ARGV[2] group, ARGV[3] source message id, ARGV[4] now (RFC 3339),
-- ARGV[5] page_count, ARGV[6] result_bytes, ARGV[7] warnings (JSON), ARGV[8] parser_version,
-- ARGV[9] ttl seconds, ARGV[10] expires_at, ARGV[11] doc_id, ARGV[12] batch_id,
-- ARGV[13] stream maxlen, ARGV[14] schema version,
-- ARGV[15..] page contents in page order (page n = ARGV[14 + n])
-- Returns 1 committed, 0 lease lost (nothing written)
if redis.call('GET', KEYS[2]) ~= ARGV[1] then
  return 0
end

local page_count = tonumber(ARGV[5])
redis.call('DEL', KEYS[3])
for n = 1, page_count do
  redis.call('HSET', KEYS[3], tostring(n), ARGV[14 + n])
end

local now = ARGV[4]
redis.call('HSET', KEYS[1],
  'status', 'summarizing', 'page_count', ARGV[5], 'result_bytes', ARGV[6],
  'warnings', ARGV[7], 'parser_version', ARGV[8], 'parse_finished_at', now,
  'updated_at', now, 'expires_at', ARGV[10])

redis.call('XADD', KEYS[4], 'MAXLEN', '~', ARGV[13], '*',
  'schema_version', ARGV[14], 'doc_id', ARGV[11], 'batch_id', ARGV[12],
  'lane', 'summarize', 'enqueued_at', now)
redis.call('XADD', KEYS[5], 'MAXLEN', '~', '1000', '*',
  'doc_id', ARGV[11], 'status', 'summarizing', 'page_count', ARGV[5], 'updated_at', now)

local t = redis.call('TIME')
redis.call('ZADD', KEYS[7], tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000), ARGV[11])
redis.call('XACK', KEYS[6], ARGV[2], ARGV[3])
redis.call('DEL', KEYS[2])

local ttl = tonumber(ARGV[9])
redis.call('EXPIRE', KEYS[1], ttl)
if page_count > 0 then
  redis.call('EXPIRE', KEYS[3], ttl)
end
redis.call('EXPIRE', KEYS[5], ttl)
return 1
