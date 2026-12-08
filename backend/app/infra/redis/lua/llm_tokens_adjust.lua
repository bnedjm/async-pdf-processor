-- Reconcile the TPM bucket with the provider's reported usage (docs/05 §8.1 step 5).
-- KEYS[1] tpm bucket hash {tokens, ts}
-- ARGV[1] tpm capacity, ARGV[2] delta = actual - estimated input tokens
--   (positive: we under-estimated, debit; negative: credit back), ARGV[3] bucket TTL ms
-- The balance may go negative ("debt"): later takes then wait until it refills.
-- Returns the new balance (floor).
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local capacity = tonumber(ARGV[1])
local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now
end
if now > ts then
  tokens = math.min(capacity, tokens + (now - ts) * capacity / 60000)
end
tokens = math.max(-capacity, math.min(capacity, tokens - tonumber(ARGV[2])))
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[3]))
return math.floor(tokens)
