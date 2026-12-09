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

: "${REDIS_ACL_API_RULES:?REDIS_ACL_API_RULES must be set (docker-compose.yml)}"
: "${REDIS_ACL_WORKER_RULES:?REDIS_ACL_WORKER_RULES must be set (docker-compose.yml)}"
API_PW="$(read_secret redis_api_password)"
WORKER_PW="$(read_secret redis_worker_password)"

# The default user keeps every permission but gets a password nobody knows: the SHA-256
# of 32 random bytes, new at each start and never stored, so no client can log in as it.
# It can't simply be disabled: Redis 7.4 replays MULTI/EXEC blocks from the AOF as the
# default user and re-checks ACLs at EXEC, so with a disabled default user every Lua
# script's effects and XREADGROUP's bookkeeping were dropped on restart. Found in M9;
# the CI e2e job restarts Redis and checks that the data survives.
DEFAULT_HASH="$(head -c 32 /dev/urandom | sha256sum | cut -d' ' -f1)"

mkdir -p /tmp/redis
umask 077
# Least privilege (docs/08 §3). The app users' rules come from docker-compose.yml
# (REDIS_ACL_*_RULES) so that a rule change recreates this container.
# `healthcheck` can only PING (used by the container health check).
cat > /tmp/redis/users.acl <<EOF
user default on #${DEFAULT_HASH} ~* &* +@all
user healthcheck on nopass -@all +ping
user api on >${API_PW} ${REDIS_ACL_API_RULES}
user worker on >${WORKER_PW} ${REDIS_ACL_WORKER_RULES}
EOF

exec redis-server /usr/local/etc/redis/redis.conf "$@"
