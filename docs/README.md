# Documentation

Reference specs for **async-pdf-processor** (specs **v2**, production-grade). These documents are the source of truth for the implementation. A change in behaviour updates the matching doc in the same PR.

| # | Document | What it covers |
|---|----------|----------------|
| 01 | [Requirements](01-requirements.md) | Brief, functional and non-functional requirements, SLOs, assumptions, non-goals |
| 02 | [Architecture](02-architecture.md) | Components, lanes, request lifecycle, concurrency, repo layout, deployment profiles |
| 03 | [API specification](03-api-spec.md) | Endpoints, auth, limits, idempotency, SSE, Problem Details errors |
| 04 | [Data model](04-data-model.md) | Redis keys, job messages, object storage, status machine, Lua scripts |
| 05 | [Processing pipeline](05-processing-pipeline.md) | Lane runtime, leases and fencing, reclaimer, reconciler, sandbox, parsers, LLM platform, error codes |
| 06 | [Configuration](06-configuration.md) | Every setting, with defaults and production startup guards |
| 07 | [Implementation plan](07-implementation-plan.md) | Milestones M0–M9, exit criteria, verification matrix |
| 08 | [Security & privacy](08-security-and-privacy.md) | Threat model, controls, LLM-specific risks, privacy |
| 09 | [Operations](09-operations.md) | Telemetry, SLO alerts, capacity, Redis settings, DR, deployments, runbooks |
| 10 | [Testing & delivery](10-testing-and-delivery.md) | Test strategy, quality gates, CI/CD |
| 11 | [Go-live](11-go-live.md) | First live run checklist, known limitations, next steps |
| — | [Design review 2026-12-07](reviews/2026-12-07-principal-design-review.md) | Principal review of v1 and how each finding was resolved |
| — | [M1 retrospective](reviews/2026-12-07-m1-retrospective.md) | What shipped, issues found, lessons and process changes, carried-forward items |
| — | [Runbooks](runbooks/) | [Local development](runbooks/local-development.md), [queue stalled](runbooks/queue-stalled.md), [dead letters](runbooks/dead-letters.md), [Gemini](runbooks/gemini.md) (keys, limits, quota, circuit), [poison PDFs](runbooks/poison-pdf.md), [Redis memory high](runbooks/redis-memory-high.md), [Redis backup and restore](runbooks/redis-backup-restore.md), [rotate secrets](runbooks/rotate-secrets.md) |

## Architecture decision records

| ADR | Title | Status |
|-----|-------|--------|
| [0001](adr/0001-object-storage-claim-check.md) | Store uploads in object storage (claim-check pattern) | Accepted (amended by 0011) |
| [0002](adr/0002-redis-streams-consumer-groups.md) | Redis Streams with consumer groups as the job queue | Accepted (amended by 0005, 0006) |
| [0003](adr/0003-gemini-chunked-structured-parsing.md) | Chunked, structured-output parsing with Gemini | Accepted (amended) |
| [0004](adr/0004-drop-gpt5-mini.md) | Leave the GPT-5 Mini parser out of scope | Accepted |
| [0005](adr/0005-staged-pipeline-lanes.md) | Staged pipeline with isolated lanes | Accepted |
| [0006](adr/0006-leases-and-fencing.md) | Document leases with fencing tokens | Accepted |
| [0007](adr/0007-sandboxed-pdf-parsing.md) | Sandboxed PDF parsing in killable processes | Accepted |
| [0008](adr/0008-event-streams-for-sse.md) | Per-batch Redis Streams for live updates (SSE) | Accepted |
| [0009](adr/0009-api-key-auth-and-ownership.md) | API-key authentication and resource ownership | Accepted |
| [0010](adr/0010-llm-data-handling-policy.md) | LLM data-handling policy | Accepted (free tier for now) |
| [0011](adr/0011-seaweedfs-replaces-minio.md) | SeaweedFS replaces MinIO as the bundled S3 store | Accepted |
| [0012](adr/0012-default-model-gemini-3-5-flash-lite.md) | Default model `gemini-3.5-flash-lite` | Accepted |
