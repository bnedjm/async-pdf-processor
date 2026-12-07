-- Heartbeat for one in-flight job (ADR-0006). Only while the caller still holds the
-- lease: extend it AND reset the stream entry's idle time. XCLAIM ... JUSTID does not
-- increment the delivery counter. A worker that lost its lease can never re-steal.
-- KEYS[1] lease, KEYS[2] lane stream
-- ARGV[1] token "consumer|fence", ARGV[2] ttl ms, ARGV[3] group, ARGV[4] consumer,
-- ARGV[5] message id
-- Returns 1 renewed, 0 lost
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
  return 0
end
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
redis.call('XCLAIM', KEYS[2], ARGV[3], ARGV[4], 0, ARGV[5], 'JUSTID')
return 1
