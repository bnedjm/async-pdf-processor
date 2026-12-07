#!/bin/sh
# One-shot: sets a TTL on the bucket path as a retention *backstop*. The 24 h retention
# itself is enforced by the application's object sweeper (docs/05 §6.1).
#
# Robust to start-up ordering: waits for the filer, then retries the shell command,
# because SeaweedFS components become ready at slightly different times.
set -eu
BUCKET="${S3_BUCKET:-documents}"
DAYS="${UPLOAD_LIFECYCLE_BACKSTOP_DAYS:-2}"
MASTER="${SEAWEED_MASTER:-storage:9333}"
FILER="${SEAWEED_FILER:-storage:8888}"
ATTEMPTS="${INIT_ATTEMPTS:-30}"

i=1
until wget -q -O /dev/null "http://${FILER}/"; do
  if [ "$i" -ge "$ATTEMPTS" ]; then
    echo "storage-init: filer ${FILER} not reachable after ${ATTEMPTS} attempts" >&2
    exit 1
  fi
  echo "storage-init: waiting for filer ${FILER} (${i}/${ATTEMPTS})"
  i=$((i + 1))
  sleep 2
done

i=1
while :; do
  # fs.* commands talk to the filer; without -filer the shell retries localhost forever.
  if out=$(echo "fs.configure -locationPrefix=/buckets/${BUCKET}/ -ttl=${DAYS}d -apply" \
      | timeout 60 weed shell -master="${MASTER}" -filer="${FILER}" 2>&1) \
     && echo "$out" | grep -q "\"ttl\": \"${DAYS}d\""; then
    echo "$out"
    echo "storage-init: TTL ${DAYS}d applied to /buckets/${BUCKET}/"
    exit 0
  fi
  if [ "$i" -ge "$ATTEMPTS" ]; then
    echo "$out" >&2
    echo "storage-init: failed to apply TTL after ${ATTEMPTS} attempts" >&2
    exit 1
  fi
  echo "storage-init: attempt ${i}/${ATTEMPTS} failed, retrying: $(echo "$out" | tail -n 1)"
  i=$((i + 1))
  sleep 2
done
