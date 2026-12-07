-- Acquire the document lease for a lane (ADR-0006, docs/04 §6).
-- KEYS[1] doc hash, KEYS[2] lease, KEYS[3] idx:inflight, KEYS[4] batch events stream
-- ARGV[1] consumer, ARGV[2] lease ttl ms, ARGV[3] lane, ARGV[4] now (RFC 3339),
-- ARGV[5] deliveries, ARGV[6] doc_id
-- Returns {"OK", fence} | {"MISSING"} | {"ALREADY_LEASED"} | {"GUARD_REJECTED", status}
local status = redis.call('HGET', KEYS[1], 'status')
if not status then
  return {'MISSING'}
end
if redis.call('EXISTS', KEYS[2]) == 1 then
  return {'ALREADY_LEASED'}
end

local lane = ARGV[3]
local parse_lane = (lane == 'parse_pypdf' or lane == 'parse_gemini')
if parse_lane then
  if status ~= 'queued' and status ~= 'parsing' then
    return {'GUARD_REJECTED', status}
  end
elseif lane == 'summarize' then
  if status ~= 'summarizing' then
    return {'GUARD_REJECTED', status}
  end
else
  return {'GUARD_REJECTED', 'unknown_lane'}
end

local fence = redis.call('HINCRBY', KEYS[1], 'fence', 1)
redis.call('SET', KEYS[2], ARGV[1] .. '|' .. fence, 'PX', tonumber(ARGV[2]))

local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZADD', KEYS[3], now_ms, ARGV[6])

if parse_lane then
  redis.call('HSET', KEYS[1], 'status', 'parsing', 'parse_started_at', ARGV[4],
    'updated_at', ARGV[4], 'deliveries', ARGV[5])
  if status ~= 'parsing' then
    redis.call('XADD', KEYS[4], 'MAXLEN', '~', '1000', '*',
      'doc_id', ARGV[6], 'status', 'parsing', 'updated_at', ARGV[4])
  end
else
  redis.call('HSET', KEYS[1], 'summary_started_at', ARGV[4], 'updated_at', ARGV[4],
    'deliveries', ARGV[5])
end
return {'OK', fence}
