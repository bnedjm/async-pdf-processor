#!/bin/sh
# One-shot: sets a TTL on the bucket path as a retention *backstop*. The 24 h retention
# itself is enforced by the application's object sweeper (docs/05 §6.1).
set -eu
BUCKET="${S3_BUCKET:-documents}"
DAYS="${UPLOAD_LIFECYCLE_BACKSTOP_DAYS:-2}"
MASTER="${SEAWEED_MASTER:-storage:9333}"
FILER="${SEAWEED_FILER:-storage:8888}"

# fs.* commands talk to the filer; without -filer the shell retries localhost forever.
echo "fs.configure -locationPrefix=/buckets/${BUCKET}/ -ttl=${DAYS}d -apply" \
  | timeout 60 weed shell -master="${MASTER}" -filer="${FILER}"
echo "storage-init: TTL ${DAYS}d applied to /buckets/${BUCKET}/"
