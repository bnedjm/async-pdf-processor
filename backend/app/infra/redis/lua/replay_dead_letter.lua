-- Re-enqueue a dead-lettered document (docs/03 admin replay).
-- KEYS[1] stream:dead, KEYS[2] doc, KEYS[3] lease, KEYS[4] idx:inflight, KEYS[5] events,
-- KEYS[6] stream:parse:pypdf, KEYS[7] stream:parse:gemini, KEYS[8] stream:summarize
-- ARGV[1] dead entry id, ARGV[2] now, ARGV[3] stream maxlen, ARGV[4] schema version,
-- ARGV[5] doc_id
-- Returns "not_found" | "not_replayable" | "busy" | "replayed:<lane>"
local entries = redis.call('XRANGE', KEYS[1], ARGV[1], ARGV[1])
if #entries == 0 then
  return 'not_found'
end
local fields = {}
local raw = entries[1][2]
for i = 1, #raw, 2 do
  fields[raw[i]] = raw[i + 1]
end
if fields['doc_id'] ~= ARGV[5] then
  return 'not_replayable'
end
local d = redis.call('HMGET', KEYS[2], 'status', 'parser', 'batch_id', 'object_key', 'page_count')
local status, parser, batch_id, object_key, page_count = d[1], d[2], d[3], d[4], d[5]
if not status or status == 'cancelled' then
  return 'not_replayable'
end
if redis.call('EXISTS', KEYS[3]) == 1 then
  return 'busy'
end

local now = ARGV[2]
local stream, lane, new_status
if fields['lane'] == 'summarize' and page_count then
  stream, lane, new_status = KEYS[8], 'summarize', 'summarizing'
  redis.call('HDEL', KEYS[2], 'summary_error', 'summary', 'finished_at')
elseif parser == 'gemini' then
  stream, lane, new_status = KEYS[7], 'parse_gemini', 'queued'
else
  stream, lane, new_status = KEYS[6], 'parse_pypdf', 'queued'
end
if new_status == 'queued' then
  redis.call('HDEL', KEYS[2], 'error_code', 'error_message', 'finished_at', 'summary',
    'summary_error')
end
redis.call('HSET', KEYS[2], 'status', new_status, 'updated_at', now)
redis.call('XADD', stream, 'MAXLEN', '~', ARGV[3], '*',
  'schema_version', ARGV[4], 'doc_id', ARGV[5], 'batch_id', batch_id or '',
  'lane', lane, 'object_key', object_key or '', 'enqueued_at', now, 'replayed', ARGV[1])
redis.call('XADD', KEYS[5], 'MAXLEN', '~', '1000', '*',
  'doc_id', ARGV[5], 'status', new_status, 'updated_at', now)
local t = redis.call('TIME')
redis.call('ZADD', KEYS[4], tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000), ARGV[5])
redis.call('XDEL', KEYS[1], ARGV[1])
return 'replayed:' .. lane
