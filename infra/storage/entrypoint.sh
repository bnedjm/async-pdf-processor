#!/bin/sh
# Builds the SeaweedFS S3 identities file from secrets and starts a single-container
# SeaweedFS (master + volume + filer + S3) with the application bucket pre-created.
# ADR-0011: per-service identities scoped to the bucket; no admin identity at runtime.
set -eu

read_secret() {
  f="/run/secrets/$1"
  [ -r "$f" ] || { echo "storage-entrypoint: missing secret $f" >&2; exit 1; }
  tr -d '\r\n' < "$f"
}

BUCKET="${S3_BUCKET:-documents}"
API_AK="$(read_secret s3_api_access_key)"
API_SK="$(read_secret s3_api_secret_key)"
WK_AK="$(read_secret s3_worker_access_key)"
WK_SK="$(read_secret s3_worker_secret_key)"

mkdir -p /tmp/seaweed
umask 077
cat > /tmp/seaweed/s3.json <<EOF
{
  "identities": [
    {
      "name": "api",
      "credentials": [{ "accessKey": "${API_AK}", "secretKey": "${API_SK}" }],
      "actions": ["Write:${BUCKET}", "List:${BUCKET}"]
    },
    {
      "name": "worker",
      "credentials": [{ "accessKey": "${WK_AK}", "secretKey": "${WK_SK}" }],
      "actions": ["Read:${BUCKET}", "Write:${BUCKET}", "List:${BUCKET}"]
    }
  ]
}
EOF

exec weed mini -dir=/data -s3.config=/tmp/seaweed/s3.json -bucket="${BUCKET}" "$@"
