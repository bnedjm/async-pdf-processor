-- Fleet-wide circuit breaker for the LLM provider (docs/05 §8.3).
-- KEYS[1] cb hash {state, failures, opened_until, reason}, KEYS[2] half-open probe key
-- ARGV[1] op: check | success | failure | open | peek
-- ARGV[2] failure threshold, ARGV[3] open duration ms, ARGV[4] probe TTL ms,
-- ARGV[5] reason (open/failure), ARGV[6] caller id (probe owner)
-- Returns {allowed (0|1), wait_ms, state} where state is closed | open | half_open
--   check:   may this caller make a request now? In half-open, exactly one caller
--            (the probe) is allowed until it reports success or failure.
--   success: close the circuit and reset the failure count.
--   failure: count a transient failure; at the threshold, or when the probe fails,
--            open for ARGV[3] ms.
--   open:    open now for ARGV[3] ms (never shortens an existing longer opening).
--   peek:    report the state without taking the probe.
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local op = ARGV[1]
local threshold = tonumber(ARGV[2])
local open_ms = tonumber(ARGV[3])
local probe_ttl = tonumber(ARGV[4])

local state = redis.call('HGET', KEYS[1], 'state') or 'closed'
local opened_until = tonumber(redis.call('HGET', KEYS[1], 'opened_until') or '0')

local function open_for(ms, reason)
  local until_ms = math.max(opened_until, now + ms)
  redis.call('HSET', KEYS[1], 'state', 'open', 'opened_until', tostring(until_ms),
    'failures', '0', 'reason', reason, 'opened_at', tostring(now))
  redis.call('DEL', KEYS[2])
  return {0, until_ms - now, 'open'}
end

if op == 'open' then
  return open_for(open_ms, ARGV[5])
end

if op == 'success' then
  if state ~= 'closed' or redis.call('HGET', KEYS[1], 'failures') ~= '0' then
    redis.call('HSET', KEYS[1], 'state', 'closed', 'failures', '0', 'opened_until', '0',
      'reason', '')
  end
  redis.call('DEL', KEYS[2])
  return {1, 0, 'closed'}
end

if op == 'failure' then
  if state == 'open' then
    if now >= opened_until then
      -- the half-open probe failed: open again
      return open_for(open_ms, 'probe failed: ' .. ARGV[5])
    end
    return {0, opened_until - now, 'open'}
  end
  local failures = redis.call('HINCRBY', KEYS[1], 'failures', 1)
  if failures >= threshold then
    return open_for(open_ms, ARGV[5])
  end
  return {1, 0, 'closed'}
end

-- check / peek
if state ~= 'open' then
  return {1, 0, 'closed'}
end
if now < opened_until then
  return {0, opened_until - now, 'open'}
end
if op == 'peek' then
  return {1, 0, 'half_open'}
end
if redis.call('SET', KEYS[2], ARGV[6], 'NX', 'PX', probe_ttl) then
  return {1, 0, 'half_open'}
end
if redis.call('GET', KEYS[2]) == ARGV[6] then
  return {1, 0, 'half_open'}  -- the probe owner retrying
end
-- Another request is probing: re-check soon (its result closes or reopens the circuit),
-- rather than waiting for the probe key's TTL, which only bounds a lost probe.
local ttl = redis.call('PTTL', KEYS[2])
if ttl < 0 then ttl = probe_ttl end
return {0, math.min(ttl, 1000), 'half_open'}
