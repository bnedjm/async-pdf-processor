# 10 — Testing & delivery

## 1. Test strategy

| Layer | Tooling | Scope | Runs |
|---|---|---|---|
| **Unit** | pytest, hypothesis | Pure logic: validation, filename sanitising, chunk planning (property tests: every page covered exactly once, in order), problem mapping, state-machine guards, prompt rendering, config guards | Every push |
| **Lua scripts** | pytest + **real Redis 7** | Every script's branches: fencing (a stale token can't write), the commit's atomic effects, renew vs lost lease, the `XCLAIM JUSTID` idle reset, token-bucket maths with Redis `TIME`, cancellation | Every push (Redis service container) |
| **Integration** | pytest + real Redis + moto S3 (or SeaweedFS in CI) + fake Gemini | Full API → lanes → results flows for each parser; idempotency; deletion while in flight; SSE resume | Every push |
| **Contract** | schemathesis against `/openapi.json` | Fuzzes the API: no 500s, responses match the schema, `problem+json` on errors | Every push |
| **Chaos** | pytest orchestrating worker subprocesses | `kill -9` a worker mid-parse → reclaimed and completed **once**; pause (`SIGSTOP`) a worker past its lease → it can't overwrite (fencing); Redis restart; object-storage outage → readiness 503 and recovery; poison PDF → sandbox kill → dead-letter after N | Every push (short versions), nightly (full) |
| **Malicious corpus** | Bundled fixtures: deeply nested objects, a huge xref, decompression bomb, malformed and truncated files, encrypted, 0-byte, PDF-polyglot | Sandbox containment, error codes | Every push |
| **Load** | k6 (or locust) | Upload and poll profile at the NFR-1 targets; check SLOs (p95/p99) and that no errors occur; soak test 1 h | Before release, nightly |
| **End to end** | `docker compose up` in CI + `scripts/demo.sh` | The real images, SeaweedFS, edge, healthy services, PyPDF flow completes; frontend smoke test with Playwright | Every PR |
| **Live LLM smoke** | Real Gemini key from a CI secret | One small PDF through each Gemini lane; asserts structure, not wording | Nightly / manual; skipped if the secret is missing |
| **Frontend** | vitest + Testing Library, Playwright | Components, the API client, the SSE reconnect logic, safe Markdown rendering (XSS fixtures) | Every push |

**The fake Gemini** sits behind the `GeminiClient` interface. It can script `STOP`, `MAX_TOKENS`, `SAFETY`, 429 with retry info, 5xx, malformed JSON and wrong page counts.

## 2. Quality gates (CI fails if any fails)

| Gate | Requirement |
|---|---|
| Lint and format | `ruff check`, `ruff format --check`, `eslint`, `prettier --check` |
| Types | `mypy --strict` on `app/`; `tsc --noEmit` |
| Tests | All green. Line coverage ≥ 85 % on `app/`, and **100 % of Lua script branches** exercised |
| Security | `pip-audit`, `npm audit --audit-level=high`, `trivy image` (HIGH and CRITICAL), `hadolint`, `gitleaks` |
| Contract | schemathesis passes |
| End to end | The Compose stack is healthy and the demo succeeds |

## 3. CI/CD (GitHub Actions)

**`ci.yml`** runs on push and PR:

1. `lint-type`: Python and TypeScript.
2. `test-backend`: services `redis:7` and SeaweedFS, then `uv run pytest` (unit, lua, integration, contract, short chaos) with coverage.
3. `test-frontend`.
4. `build-images`: buildx with cache, then trivy and an SBOM.
5. `e2e`: `docker compose up -d --build --wait` (base + development override; the production profile is checked with `docker compose config`), run `scripts/demo.sh`, run the Playwright smoke test, collect logs as artefacts.

**`nightly.yml`:** full chaos, load test, live Gemini smoke test (if the secret exists).

**`release.yml`:** on a `v*` tag, build multi-arch images, push them to GHCR tagged `vX.Y.Z` and with the git SHA, attach the SBOM, and publish release notes from conventional commits.

**Note:** CI runs in GitHub's environment, which has Docker Hub and network access. It therefore covers the gaps of the author's sandbox (no registry pulls, no Gemini access) on every PR.

## 4. CI diagnostics conventions

The author's sandbox can read **check-run annotations** through the GitHub API, but **not** Actions logs or artefacts. CI therefore makes every failure self-explanatory in annotations:

| Job | On failure it emits |
|---|---|
| `image` | One annotation per fixable HIGH/CRITICAL trivy finding (`id severity :: target pkg installed -> fixed`) |
| `e2e` | The failing smoke command and line (`trap … ERR`), `docker compose ps -a`, and the last 25 log lines of every service |
| `backend` | ruff's GitHub output format (inline annotations); pytest failures in the summary |

**Local equivalents** to run before pushing:

| Tool | Command |
|---|---|
| actionlint | `uvx --from actionlint-py actionlint .github/workflows/ci.yml` |
| hadolint | `hadolint --failure-threshold warning backend/Dockerfile` |
| gitleaks 8.30.1 | `gitleaks git --redact .` |
| shellcheck | `shellcheck -s sh infra/**/*.sh` |
| nginx | `nginx -t` on the rendered templates |
| Compose | `docker compose config --quiet` (dev and prod) |

**Version pins:** every action, image and tool version is looked up (`git ls-remote --tags`, registry) before it's pinned, never guessed.

## 5. Engineering conventions

- **Python:**
  - Version 3.12, managed with `uv`.
  - Async everywhere in I/O paths.
  - No global mutable state other than the app container (wired explicitly, no service locators).
- **Git:**
  - Conventional commits.
  - Small PRs per milestone task.
  - `main` stays releasable.
- **Specs:**
  - A behaviour change updates the relevant `docs/` file in the same PR.
  - New decisions get an ADR.
- **Definition of done** for every milestone task:
  - Code, tests, docs and metrics/logging are all in place.
  - CI is green.
  - Error paths are exercised.
