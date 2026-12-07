-- Token bucket (docs/04-data-model.md §6). Time comes from Redis, never the caller.
-- KEYS[1] bucket hash {tokens, ts}
-- ARGV[1] capacity, ARGV[2] refill tokens per second (may be fractional),
-- ARGV[3] cost, ARGV[4] key TTL in ms
-- Returns {allowed (0|1), remaining tokens (floor), wait_ms until `cost` is available}
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local capacity = tonumber(ARGV[1])
local rate_per_ms = tonumber(ARGV[2]) / 1000
local cost = tonumber(ARGV[3])

local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now
end
if now > ts then
  tokens = math.min(capacity, tokens + (now - ts) * rate_per_ms)
end

local allowed = 0
local wait = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  wait = math.ceil((cost - tokens) / rate_per_ms)
end

redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[4]))
return {allowed, math.floor(tokens), wait}
