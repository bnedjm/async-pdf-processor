-- Give up a job without acknowledging it (transient failure, deadline, shutdown):
-- the message stays pending and is reclaimed later (docs/05 §4).
-- KEYS[1] lease; ARGV[1] token. Returns 1 released, 0 not the holder.
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1])
  return 1
end
return 0
