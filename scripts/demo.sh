#!/usr/bin/env bash
# End-to-end demo against a running stack: creates an API key, uploads PDFs, waits for
# processing and prints the results. Needs: bash, curl, python3 (standard library only).
#
#   scripts/demo.sh                                  # pypdf, two bundled samples
#   scripts/demo.sh -p gemini samples/latex-4-pages.pdf
#   API_BASE=https://pdf.example.com/api/v1 API_KEY=app_... scripts/demo.sh my.pdf
#
# Environment:
#   API_BASE   default http://localhost:8080/api/v1 (through the edge)
#   API_KEY    reuse an existing key instead of creating one
#   KEYS_FILE  key file to add a new key to (default: secrets/api_keys.json)
#   TIMEOUT    seconds to wait for processing (default: 180)
set -euo pipefail

cd "$(dirname "$0")/.."
API_BASE="${API_BASE:-http://localhost:8080/api/v1}"
KEYS_FILE="${KEYS_FILE:-secrets/api_keys.json}"
TIMEOUT="${TIMEOUT:-180}"
PARSER="pypdf"

while getopts "p:h" opt; do
  case "$opt" in
    p) PARSER="$OPTARG" ;;
    h) sed -n '2,13p' "$0"; exit 0 ;;
    *) exit 2 ;;
  esac
done
shift $((OPTIND - 1))
if [ "$#" -eq 0 ]; then
  set -- samples/latex-4-pages.pdf samples/geotopo-thesis-117-pages.pdf
fi
for f in "$@"; do
  [ -f "$f" ] || { echo "no such file: $f" >&2; exit 2; }
done

json() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

# 1. API key ---------------------------------------------------------------------------
if [ -z "${API_KEY:-}" ]; then
  key_id="demo-$(date +%s)"
  API_KEY="$(python3 scripts/create_api_key.py --id "$key_id" --file "$KEYS_FILE")"
  echo "created API key '$key_id' (stored hashed in $KEYS_FILE)"
  echo "  export API_KEY=$API_KEY"
fi
AUTH="Authorization: Bearer $API_KEY"

printf "waiting for the API to accept the key"
for _ in $(seq 1 45); do
  code="$(curl -s -o /dev/null -w '%{http_code}' -H "$AUTH" "$API_BASE/parsers" || true)"
  [ "$code" = "200" ] && break
  printf "."
  sleep 1
done
echo
[ "$code" = "200" ] || { echo "API did not accept the key (last HTTP $code)" >&2; exit 1; }

# 2. Upload ----------------------------------------------------------------------------
form=(-F "parser=$PARSER")
for f in "$@"; do form+=(-F "files=@$f"); done
response="$(curl -s -w '\n%{http_code}' -H "$AUTH" -H "Idempotency-Key: demo-$(date +%s%N)" \
  "${form[@]}" "$API_BASE/documents")"
status="${response##*$'\n'}"
body="${response%$'\n'*}"
if [ "$status" != "202" ]; then
  echo "upload failed: HTTP $status" >&2
  echo "$body" >&2
  exit 1
fi
batch="$(echo "$body" | json 'd["batch_id"]')"
echo "uploaded $# file(s) with parser=$PARSER -> batch $batch"

# 3. Wait ------------------------------------------------------------------------------
deadline=$(( $(date +%s) + TIMEOUT ))
while :; do
  batch_json="$(curl -s -H "$AUTH" "$API_BASE/batches/$batch")"
  summary="$(echo "$batch_json" | json '" · ".join(s + " " + str(n) + ("/" + str(len(d["documents"])) if s == "completed" else "") for s, n in ((s, sum(x["status"] == s for x in d["documents"])) for s in ("completed", "summarizing", "parsing", "queued", "failed", "cancelled")) if n)')"
  printf "\r  %-70s" "$summary"
  if echo "$batch_json" | json 'all(x["status"] in ("completed","failed","cancelled") for x in d["documents"])' \
     | grep -q True; then
    echo
    break
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo; echo "timed out after ${TIMEOUT}s" >&2; exit 1
  fi
  sleep 1
done

# 4. Results ---------------------------------------------------------------------------
BATCH_JSON="$batch_json" python3 - <<'PY'
import json
import os

batch = json.loads(os.environ["BATCH_JSON"])
print()
print("batch", batch["batch_id"] + ":", batch["status"])
for d in batch["documents"]:
    parts = [d["filename"] + ": " + d["status"]]
    if d["page_count"] is not None:
        parts.append(str(d["page_count"]) + " pages")
    if d["error"]:
        parts.append("error=" + d["error"]["code"])
    if d["summary_error"]:
        parts.append("summary_error=" + d["summary_error"])
    if d["warnings"]:
        parts.append("warnings=" + ",".join(d["warnings"]))
    print("- " + ", ".join(parts))
    if d["summary"]:
        print("  summary:", d["summary"].replace("\n", " ")[:300])
PY
for doc in $(echo "$batch_json" | json '" ".join(x["id"] for x in d["documents"] if x["status"] == "completed")'); do
  echo
  echo "== first page of $doc"
  curl -s -H "$AUTH" "$API_BASE/documents/$doc/pages?limit=1" \
    | json '(d["pages"][0]["content"] if d["pages"] else "(no pages)")[:400]'
done
echo
echo "more: curl -s -H \"Authorization: Bearer \$API_KEY\" $API_BASE/batches/$batch"
