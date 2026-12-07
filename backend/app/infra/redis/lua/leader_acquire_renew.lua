-- Leader election for maintenance jobs (reconciler, object sweeper, consumer cleanup).
-- KEYS[1] leader key; ARGV[1] candidate id, ARGV[2] ttl ms
-- Returns 1 if the caller is (still) the leader, 0 otherwise.
local holder = redis.call('GET', KEYS[1])
if holder == ARGV[1] then
  redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
  return 1
end
if not holder then
  redis.call('SET', KEYS[1], ARGV[1], 'PX', tonumber(ARGV[2]))
  return 1
end
return 0
