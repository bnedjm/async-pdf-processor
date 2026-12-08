-- Final commit of the summarize lane (docs/04 §6). A summary failure still completes
-- the document (pages stay available) with summary_error set.
-- KEYS[1] doc, KEYS[2] lease, KEYS[3] pages, KEYS[4] batch events, KEYS[5] source stream,
-- KEYS[6] idx:inflight, KEYS[7] stream:dead
-- ARGV[1] token, ARGV[2] group, ARGV[3] message id, ARGV[4] now, ARGV[5] summary ("" = none),
-- ARGV[6] summary_error ("" = none), ARGV[7] model, ARGV[8] prompt_version,
-- ARGV[9] ttl seconds, ARGV[10] expires_at, ARGV[11] doc_id,
-- ARGV[12] dead-letter deliveries ("" = no dead-letter copy), ARGV[13] batch_id,
-- ARGV[14] source stream name
-- With ARGV[12] set (summary retries exhausted, docs/05 §4) the document still COMPLETES
-- with its pages, and a copy of the job goes to the dead-letter stream for visibility.
-- Returns 1 committed, 0 lease lost
if redis.call('GET', KEYS[2]) ~= ARGV[1] then
  return 0
end
local now = ARGV[4]
redis.call('HSET', KEYS[1], 'status', 'completed', 'finished_at', now, 'updated_at', now,
  'expires_at', ARGV[10])
if ARGV[5] ~= '' then
  redis.call('HSET', KEYS[1], 'summary', ARGV[5])
  redis.call('HDEL', KEYS[1], 'summary_error')
else
  redis.call('HDEL', KEYS[1], 'summary')
end
if ARGV[6] ~= '' then
  redis.call('HSET', KEYS[1], 'summary_error', ARGV[6])
end
if ARGV[7] ~= '' then
  redis.call('HSET', KEYS[1], 'model', ARGV[7])
end
if ARGV[8] ~= '' then
  redis.call('HSET', KEYS[1], 'prompt_version', ARGV[8])
end

local fields = {'doc_id', ARGV[11], 'status', 'completed', 'updated_at', now}
if ARGV[6] ~= '' then
  table.insert(fields, 'summary_error')
  table.insert(fields, ARGV[6])
end
redis.call('XADD', KEYS[4], 'MAXLEN', '~', '1000', '*', unpack(fields))
if ARGV[12] ~= '' then
  redis.call('XADD', KEYS[7], 'MAXLEN', '~', '10000', '*',
    'doc_id', ARGV[11], 'batch_id', ARGV[13], 'lane', 'summarize',
    'error_code', ARGV[6], 'error_message', 'summary retries exhausted',
    'deliveries', ARGV[12], 'failed_at', now, 'source_stream', ARGV[14],
    'source_id', ARGV[3])
end
redis.call('XACK', KEYS[5], ARGV[2], ARGV[3])
redis.call('DEL', KEYS[2])
redis.call('ZREM', KEYS[6], ARGV[11])

local ttl = tonumber(ARGV[9])
redis.call('EXPIRE', KEYS[1], ttl)
redis.call('EXPIRE', KEYS[3], ttl)
redis.call('EXPIRE', KEYS[4], ttl)
return 1
