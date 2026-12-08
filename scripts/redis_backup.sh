#!/usr/bin/env bash
# Cold backup and restore of the Compose Redis volume (docs/runbooks/redis-backup-restore.md).
#
#   scripts/redis_backup.sh backup  backups/redis-20261208.tgz
#   scripts/redis_backup.sh restore backups/redis-20261208.tgz
#
# Cold: the API and the worker are stopped, then Redis, which on a clean shutdown
# fsyncs its AOF and writes its RDB snapshot, so the copied files are consistent. The
# app's Redis users can't run BGSAVE (their ACL excludes @admin), and copying the AOF
# directory of a running Redis can catch a rewrite half-way. Expect a minute of
# downtime; for a hot backup, use the managed service's snapshots or copy from a replica.
#
# Run from the repository root (it uses `docker compose` with the project's files).
# COMPOSE_PROJECT_NAME and extra `docker compose` files (COMPOSE_FILE) are honoured.
set -euo pipefail

usage() { echo "usage: $0 backup|restore FILE.tgz" >&2; exit 2; }
[[ $# -eq 2 ]] || usage
action=$1
file=$2

project=${COMPOSE_PROJECT_NAME:-async-pdf-processor}
volume="${project}_redis-data"
image=$(docker compose config --images | grep -m1 '^redis:') || {
  echo "no redis image in the compose configuration" >&2; exit 1; }
dir=$(cd "$(dirname "$file")" 2>/dev/null && pwd) || { echo "no such directory: $(dirname "$file")" >&2; exit 1; }
name=$(basename "$file")

restart() {
  # `up` rather than `start`: it also recreates a container that was removed.
  docker compose up -d --no-deps --no-build --wait redis
  docker compose up -d --no-deps --no-build --wait api worker
  python3 scripts/compose_wait.py --timeout 180
}

case "$action" in
  backup)
    [[ ! -e "$file" ]] || { echo "refusing to overwrite $file" >&2; exit 1; }
    echo "stopping writers, then Redis (it saves on a clean shutdown)"
    docker compose stop api worker
    docker compose stop redis
    trap restart EXIT  # bring the stack back even if the copy fails
    docker run --rm --network none --user 0 -v "$volume:/data:ro" -v "$dir:/backup" \
      --entrypoint sh "$image" -c \
      "tar -C /data -czf /backup/$name . && chown $(id -u):$(id -g) /backup/$name"
    tar -tzf "$file" | grep -E 'appendonly|dump.rdb' || { echo "backup holds no AOF or RDB" >&2; exit 1; }
    echo "backup written: $file ($(du -h "$file" | cut -f1))"
    ;;
  restore)
    [[ -f "$file" ]] || { echo "no such file: $file" >&2; exit 1; }
    gzip -t "$file"
    echo "stopping the API, the worker and Redis; the volume's contents are replaced"
    docker compose stop api worker redis
    # Let Compose create the volume (with its labels) if it's gone, e.g. on a new host.
    docker compose create --no-recreate redis >/dev/null
    trap restart EXIT
    docker run --rm --network none --user 0 -v "$volume:/data" -v "$dir:/backup:ro" \
      --entrypoint sh "$image" -c \
      "find /data -mindepth 1 -delete && tar -C /data -xzf /backup/$name && chown -R redis:redis /data"
    echo "restored $file into $volume"
    ;;
  *) usage ;;
esac
