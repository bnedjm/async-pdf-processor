-- Re-drive one stuck document (docs/05 §6.2). Duplicates are harmless: stage guards and
-- fencing make a second job for the same stage either a no-op or an exact re-run.
-- KEYS[1] doc, KEYS[2] lease, KEYS[3] idx:inflight, KEYS[4] stream:parse:pypdf,
-- KEYS[5] stream:parse:gemini, KEYS[6] stream:summarize
-- ARGV[1] doc_id, ARGV[2] now (RFC 3339), ARGV[3] stream maxlen, ARGV[4] schema version
-- Returns "missing" | "terminal" | "leased" | "requeued:<lane>"
local d = redis.call('HMGET', KEYS[1], 'status', 'parser', 'batch_id', 'object_key')
local status, parser, batch_id, object_key = d[1], d[2], d[3], d[4]
if not status then
  redis.call('ZREM', KEYS[3], ARGV[1])
  return 'missing'
end
if status == 'completed' or status == 'failed' or status == 'cancelled' then
  redis.call('ZREM', KEYS[3], ARGV[1])
  return 'terminal'
end
if redis.call('EXISTS', KEYS[2]) == 1 then
  return 'leased'
end

local stream, lane
if status == 'summarizing' then
  stream, lane = KEYS[6], 'summarize'
elseif parser == 'gemini' then
  stream, lane = KEYS[5], 'parse_gemini'
else
  stream, lane = KEYS[4], 'parse_pypdf'
end
redis.call('XADD', stream, 'MAXLEN', '~', ARGV[3], '*',
  'schema_version', ARGV[4], 'doc_id', ARGV[1], 'batch_id', batch_id or '',
  'lane', lane, 'object_key', object_key or '', 'enqueued_at', ARGV[2],
  'reconciled', '1')
local t = redis.call('TIME')
redis.call('ZADD', KEYS[3], tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000), ARGV[1])
return 'requeued:' .. lane
