#!/bin/sh
# Generates the Redis ACL file from secret files, then starts redis-server.
# Secrets are mounted under /run/secrets (docker compose `secrets:`).
set -eu

read_secret() {
  # $1 = secret name; prints its content without trailing newline, or fails.
  f="/run/secrets/$1"
  [ -r "$f" ] || { echo "redis-entrypoint: missing secret $f" >&2; exit 1; }
  tr -d '\r\n' < "$f"
}

API_PW="$(read_secret redis_api_password)"
WORKER_PW="$(read_secret redis_worker_password)"

mkdir -p /tmp/redis
umask 077
# Least privilege (docs/08 §3): app users get data, stream and scripting commands only.
# Dangerous/admin commands (FLUSH*, CONFIG, DEBUG, KEYS, ...) are excluded. TIME is
# granted explicitly (category @fast only): Lua token buckets read time from Redis.
# Rules are exercised by backend/tests/integration/test_acl.py.
# `healthcheck` can only PING (used by the container health check).
cat > /tmp/redis/users.acl <<EOF
user default off
user healthcheck on nopass -@all +ping
user api on >${API_PW} ~* &* -@all +@read +@write +@stream +@scripting +@transaction +@connection +@keyspace -@dangerous -@admin +time
user worker on >${WORKER_PW} ~* &* -@all +@read +@write +@stream +@scripting +@transaction +@connection +@keyspace -@dangerous -@admin +time
EOF

exec redis-server /usr/local/etc/redis/redis.conf "$@"
