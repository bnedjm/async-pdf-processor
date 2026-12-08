-- Shared LLM quota (docs/05 §8.2): RPM and input-TPM token buckets plus the daily
-- request counter, taken atomically so a request never consumes one limit while being
-- refused by another. Time comes from Redis.
-- KEYS[1] rpm bucket hash {tokens, ts}, KEYS[2] tpm bucket hash, KEYS[3] rpd counter
-- ARGV[1] rpm capacity, ARGV[2] tpm capacity, ARGV[3] estimated input tokens,
-- ARGV[4] rpd limit (0 = unlimited), ARGV[5] rpd counter TTL ms, ARGV[6] bucket TTL ms
-- Returns {status, wait_ms}: 1 granted, 0 wait wait_ms, 2 daily limit reached
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local function refill(key, capacity)
  local state = redis.call('HMGET', key, 'tokens', 'ts')
  local tokens = tonumber(state[1])
  local ts = tonumber(state[2])
  if tokens == nil or ts == nil then
    return capacity
  end
  if now > ts then
    -- capacity per minute, refilled continuously
    tokens = math.min(capacity, tokens + (now - ts) * capacity / 60000)
  end
  return tokens
end

local rpm_cap = tonumber(ARGV[1])
local tpm_cap = tonumber(ARGV[2])
local cost = math.min(tonumber(ARGV[3]), tpm_cap)
local rpd_limit = tonumber(ARGV[4])

if rpd_limit > 0 then
  local used = tonumber(redis.call('GET', KEYS[3]) or '0')
  if used >= rpd_limit then
    return {2, 0}
  end
end

local rpm = refill(KEYS[1], rpm_cap)
local tpm = refill(KEYS[2], tpm_cap)

local wait = 0
if rpm < 1 then
  wait = math.max(wait, math.ceil((1 - rpm) * 60000 / rpm_cap))
end
if tpm < cost then
  wait = math.max(wait, math.ceil((cost - tpm) * 60000 / tpm_cap))
end

local status = 0
if wait == 0 then
  rpm = rpm - 1
  tpm = tpm - cost
  status = 1
  if rpd_limit > 0 then
    if redis.call('INCR', KEYS[3]) == 1 then
      redis.call('PEXPIRE', KEYS[3], tonumber(ARGV[5]))
    end
  end
end

-- Persist the refilled state even when refused, so `ts` moves forward consistently.
redis.call('HSET', KEYS[1], 'tokens', tostring(rpm), 'ts', tostring(now))
redis.call('HSET', KEYS[2], 'tokens', tostring(tpm), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[6]))
redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[6]))
return {status, wait}
