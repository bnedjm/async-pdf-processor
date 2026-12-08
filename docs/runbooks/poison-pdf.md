# Runbook: poison PDFs (sandbox kills)

**Symptoms:** alert `PoisonPdfs` (`sandbox_kills_total` rising); documents failing with
`unprocessable_pdf`; worker logs `sandbox failure; will retry`.

PDF parsing runs in sandboxed child processes with memory, CPU-time and file limits
([ADR-0007](../adr/0007-sandboxed-pdf-parsing.md)). A PDF that crashes, exhausts memory or
loops is killed; after `SANDBOX_KILLS_BEFORE_FAIL` (2) deliveries the document fails with
`unprocessable_pdf` and the job is dead-lettered. Other documents are not affected.

## 1. Find the documents

```bash
curl -s -H "Authorization: Bearer $ADMIN_KEY" "http://localhost:8080/api/v1/admin/dead-letters?limit=50" \
  | python3 -c 'import json,sys; [print(i["doc_id"], i["lane"], i["error_code"], i["error_message"]) for i in json.load(sys.stdin)["items"] if i["error_code"] == "unprocessable_pdf"]'
docker compose logs worker | grep -E "sandbox failure|unprocessable_pdf"
```

The `reason` label of `sandbox_kills_total` tells which limit fired: `timeout`
(`SANDBOX_TIMEOUT_SECONDS`), `memory` (`SANDBOX_MEMORY_MB`) or `crash`.

## 2. Same file again and again?

Each document records the SHA-256 of its upload (`sha256` in `GET /api/v1/documents/{id}`).
Several dead letters with the same hash mean the same file is being re-uploaded (a retrying
client, or a deliberate attack).

## 3. Decide

| Situation | Action |
|---|---|
| A legitimate but very large or complex PDF | Raise `SANDBOX_MEMORY_MB` or `SANDBOX_TIMEOUT_SECONDS` for the worker, restart it, then replay the dead letter ([dead-letters.md](dead-letters.md)) |
| A malformed or hostile PDF | Nothing to do: it is contained, failed and dead-lettered. Don't replay it |
| One client repeatedly uploading it | Revoke or rotate that client's API key ([rotate-secrets.md](rotate-secrets.md)); the upload rate limit already bounds the cost |

Blocking a specific hash at upload is not implemented; if it becomes necessary, it belongs
in the ingest validation (docs/03 "Upload limits").
