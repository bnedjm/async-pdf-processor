# Security pass — 2026-12-08 (M9)

Each control in [08](../08-security-and-privacy.md) checked against the code, tests and
configuration, plus dependency scans. **Result: seven issues found and fixed, two accepted
risks recorded.** Nothing found was exploitable for data access. The most serious, #7,
was a data-loss bug found by the backup/restore rehearsal: the ACL hardening made every
Redis restart drop most recent writes. The others were in accountability (audit),
resilience (resource limits) and the supply chain.

## Scans

| Scan | Scope | Result |
|---|---|---|
| `pip-audit --strict` | Backend runtime dependencies (hash-pinned export of `uv.lock`) | No known vulnerabilities |
| `npm audit` | Frontend, runtime and dev | 0 vulnerabilities |
| `trivy` (fixable HIGH/CRITICAL) | Backend image; **edge image added** in this pass | CI gate; the edge's first scan failed, see #6 |
| `gitleaks` | Full history | CI gate; one false positive recorded in `.gitleaksignore` (M7) |
| `hadolint` | Both Dockerfiles | CI gate |

## Findings and fixes

| # | Control (docs/08) | Finding | Fix | Evidence |
|---|---|---|---|---|
| 1 | Repudiation: audit log for upload and delete | No audit record existed: one "batch accepted" line without hashes or IP, and no principal on it (the principal binding was lost, see the load test, finding 2). | `app.audit` logger: `upload` (batch id, parser, each document's id, SHA-256, size) and `delete` (ids, SHA-256), each with principal, client IP and request id. No content, no filenames. | `test_upload_and_delete_are_audited` |
| 2 | Repudiation: the recorded IP | nginx *appended* to `X-Forwarded-For` and the API trusts all proxies on its internal network, so uvicorn used the leftmost entry: a value the client chooses. | The edge, the first hop, sets `X-Forwarded-For $remote_addr`. If a load balancer is ever put in front, use nginx's `real_ip` module with that balancer's address. | `infra/nginx/snippets/app.conf` |
| 3 | Denial of service: resource limits | The production file (`compose.prod.yml`) set memory and CPU limits, but the default stack had none, and no container anywhere had a process limit. A runaway or fork-bombing process could take the host. | Memory and `pids` limits on every service in `docker-compose.yml`, as `deploy.resources.limits` so the production file's values override them; overridable from `.env` (docs/06). | `docker compose config` for both profiles in CI; the e2e job runs under the limits |
| 4 | Supply chain: image scans and SBOM | The edge image (nginx + the UI bundle) was never scanned, and no SBOM was produced although docs/08 and docs/10 said so. | CI builds and scans both images and keeps a CycloneDX SBOM of each as the `sbom` artifact. | `.github/workflows/ci.yml`, job `image` |
| 5 | Supply chain: pins and updates | `redis:7.4-alpine` was a moving tag; Dependabot didn't cover the frontend's npm packages or the edge Dockerfile. | `redis:7.4.12-alpine`; Dependabot for `npm` and `infra/nginx`. | `docker-compose.yml`, `.github/dependabot.yml` |
| 6 | Supply chain: the edge image | Once scanned (#4), the edge image showed fixable HIGH and CRITICAL CVEs: in curl, c-ares, brotli and busybox, and in **nginx 1.28.2** itself. The base, `nginxinc/nginx-unprivileged`, is archived: its tags stopped getting fixes in 2026-10, so rebuilding could never pick them up. | `nginx/nginx-unprivileged:1.30-alpine` (the maintained successor, stable line), `apk upgrade` at build time, and curl removed (the health check uses busybox `wget`). | trivy gate on the edge image in CI |
| 7 | Redis ACLs: `default` user disabled | **Data loss on every Redis restart.** Redis 7.4 replays the AOF's `MULTI`/`EXEC` blocks as the `default` user and re-checks ACLs at `EXEC`. With that user disabled, every block holding commands it may not run was rejected (`NOPERM`) on load: the effects of our Lua scripts (state changes, leases, results) and `XREADGROUP`'s bookkeeping. A restart kept only what the last AOF rewrite had compacted. Found when the restore rehearsal's document came back 404, then reproduced with a plain restart and bisected in CI (ACL shape × workload, 10 cases). | The default user keeps all permissions behind a password nobody knows (SHA-256 of 32 random bytes, new at each start, never stored). On upgrade, the next restart replays the AOF correctly, recovering anything not yet lost. | CI e2e: a plain restart, then backup, volume loss and restore; each checks the document byte for byte and no `NOPERM` in the Redis log |

The docs/08 text was also corrected where it described something slightly different
from the code: the `Permissions-Policy` value, and which images are pinned exactly.

## Verified as described

- **Spoofing:** keys are ≥ 32 random bytes, stored as SHA-256, compared with
  `hmac.compare_digest` against every record (`app/api/auth.py`); the key file is re-read within 30 s of a
  change (`test_auth.py`, `test_api_foundations.py`).
- **Ownership:** foreign ids answer 404 (`test_read_delete.py`).
- **Input handling:** `Content-Length` and streamed body limits, auth before the body is
  read (`test_body_limits.py`); the `%PDF-` signature check, page and result caps, and
  parsing only in the sandbox (`test_upload.py`, `test_sandbox.py`).
- **Tampering:** SHA-256 recorded at upload and checked by the worker; fenced Lua writes
  (`test_lua_scripts.py`, `test_chaos.py`).
- **Elevation of privilege:** every service non-root (except where the image sets its own
  user), `cap_drop: [ALL]`, `no-new-privileges`, read-only root filesystem except the
  observability profile; admin scope on `/admin/*`; Redis ACLs exercised by `test_acl.py`.
- **Startup guards (production):** auth can't be disabled; no local storage; JSON logs
  only; no `*` CORS origin; no placeholder secrets; the Gemini unpaid tier needs an
  explicit override (`test_production_guards`).
- **Secrets:** read from `*_FILE`; redaction of `Authorization`, keys and secrets in logs;
  no filename or content in any log line (checked by search of every logging call).
- **Transport:** HTTP → HTTPS (308) and HSTS in the production edge; TLS 1.2+.
- **LLM risks:** as recorded in docs/08 (M5, M6, M8), with the 16 XSS fixtures.

## Accepted risks

| Risk | Why accepted | Revisit when |
|---|---|---|
| A malicious PDF can steer its own summary (LLM01). | The summary is only shown to its uploader, the model has no tools, and output is never executed or rendered as HTML. | Summaries are shared between users. |
| Redis key patterns are `~*` for both ACL users. | Command categories are restricted; key-family restriction adds defence in depth only. Both users need most families. | Moving to a multi-tenant Redis, or the Redis Cluster path (ADR-0005). |

## Not covered

- A penetration test by a third party, recommended before external users (docs/08 §1's
  trust boundary changes then, as does ADR-0009's API-key model).
- Runtime image scanning after deployment (new CVEs in a running image): Dependabot and
  the weekly CI run (added in this pass: scans re-run on Mondays even without changes)
  cover the repository side only.
