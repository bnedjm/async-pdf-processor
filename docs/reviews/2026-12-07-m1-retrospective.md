# M1 retrospective — foundations & delivery pipeline

- **Date:** 2026-12-07
- **PR:** #1 (`feat/m1-foundations`)
- **Outcome:** delivered. CI fully green, including the Compose stack end to end, and the product owner's local `docker compose up` is healthy (`/health/ready` → all checks `ok`).

## 1. What shipped

- **Backend foundations:**
  - Configuration with production startup guards and secrets read from `*_FILE`.
  - JSON logging with redaction.
  - RFC 9457 errors and request-id middleware.
  - API-key authentication.
  - Redis client and Lua script registry.
  - S3 and local storage.
  - Health checks and metrics, plus the worker skeleton.
- **Infrastructure:**
  - A hardened image.
  - Compose: base file, development override, production profile.
  - Redis ACLs generated from secrets.
  - SeaweedFS (ADR-0011).
  - nginx edge with a TLS template.
- **CI:**
  - Lint, strict types, tests, pip-audit.
  - hadolint, image build, trivy.
  - Compose end to end, gitleaks, Dependabot.
- **Tests:** 59, with 91 % coverage.

## 2. Issues found after the first "done"

Ten issues came up while delivering M1: one before coding, six in CI and three on the product owner's machine. The table records each one: what caught it, why it happened, and how it was fixed.

| # | Symptom | Found by | Root cause | Fix |
|---|---|---|---|---|
| 1 | Bundled object store end of life | Author, before coding | MinIO CE archived Feb 2026, unpatched CVEs | SeaweedFS (ADR-0011, review R31) |
| 2 | Worker and health check crashed at start | Author, local process run | `prometheus_client` decides multiprocess mode **at import time**; the directory was set for the whole image | Only the API process enables it, before importing the library; health checks import nothing heavy |
| 3 | `image` job failed | CI | Pinned a trivy-action version that doesn't exist | Real versions looked up with `git ls-remote`; findings emitted as annotations |
| 4 | gitleaks failure | CI | Fake test value looked high-entropy | Obviously fake value + `.gitleaksignore` for the old commit |
| 5 | Storage crash-looped | CI | Replaced the image entrypoint (which drops to uid 1000) while dropping all capabilities: root couldn't write `/data` | Run as `user: "1000:1000"` |
| 6 | Readiness 503 on storage | CI | `HeadBucket` needs `Read` in SeaweedFS, and the API identity is List-only on purpose | Readiness uses one-key `ListObjectsV2` |
| 7 | `storage-init` hung, then `up --wait` failed | CI | `weed shell` needs `-filer`; `--wait` treats an exited one-shot container as failed | `-filer` + timeout; `scripts/compose_wait.py` |
| 8 | `pull access denied` for worker | **Product owner, local** | `worker` had only `image:`; Compose may pull before `api` builds it | Both services `build:` with `pull_policy: build` |
| 9 | Port 6379 already allocated | **Product owner, local** | Development override published Redis on the default port | Dev host ports 16379 / 18333, overridable in `.env` |
| 10 | `storage-init` exit 1 | **Product owner, local** | Start-up race: health check only covered the master, not the filer | Health check covers master, filer and S3 port; init waits and retries, then checks the TTL took effect |

## 3. What we learned and what changes

| Lesson | Change, from M2 on |
|---|---|
| **CI green isn't the same as "works on your machine".** Three of the issues only showed up on a different machine, through timing, port clashes and pull ordering. | Every service waits on **explicit readiness** of what it needs, never on "started". Init jobs retry with bounded waits. Defaults avoid well-known host ports. |
| **The author can't read Actions logs** (sandbox proxy), so the first failures were blind. | Convention: CI turns failures into **check annotations** (trivy findings, failing smoke command, `compose ps`, service logs). See [10 §5](../10-testing-and-delivery.md#4-ci-diagnostics-conventions). |
| **Guessed versions break builds.** | Look up every pinned version (`git ls-remote --tags`, registry) before using it; Dependabot keeps them current. |
| **Images built in the session can't be run in the sandbox.** | Run everything possible natively (real Redis with the real ACL file, the real processes, nginx with the real templates) before pushing. CI covers the container layer, and the product owner's run covers local variance. |
| **Infrastructure dependencies age** (MinIO). | Check maintenance status before adopting anything (now in the review checklist, R31). |

## 4. Carried forward

| Item | Where it lands |
|---|---|
| Pin base images by **digest**: CI has now pulled them, so the digests are known | M9 hardening (Dependabot keeps exact tags until then) |
| Redis ACL **key patterns** per user (currently `~*`; commands are already restricted) | M4, once key families are final |
| Edge overwrites any client `X-Request-ID` with its own `$request_id`. Decide whether to keep a valid client id end to end | M7 (tracing) |
| Redis logs "memory overcommit must be enabled": host setting `vm.overcommit_memory=1` for background saves | Ops note added ([09 §5](../09-operations.md#5-redis-production-settings)) |
| SeaweedFS admin UI binds to localhost without a password (logged warning) | Acceptable: internal network and localhost only. Revisit if the storage service is ever exposed |
| `compose_wait.py` hard-codes the one-shot service names | Extend the set as new init jobs are added |
