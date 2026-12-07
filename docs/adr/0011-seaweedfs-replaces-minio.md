# ADR-0011 — SeaweedFS replaces MinIO as the bundled S3 store

- **Status:** Accepted. Amends [ADR-0001](0001-object-storage-claim-check.md).
- **Date:** 2026-12-07

## Context

ADR-0001 picked MinIO as the local, S3-compatible store. While starting M1 we checked its current status:

- MinIO **stopped publishing community Docker images** on 2025-10-23.
- It entered **maintenance mode** on 2025-12-03.
- The repository was **archived** ("no longer maintained") in February 2026.
- **CVEs** have been disclosed against the last community release (e.g. CVE-2026-39414, CVE-2026-34204), and fixes are not backported.

Shipping it in a production-grade stack would add an unmaintained dependency with known vulnerabilities.

## Options considered

| Option | License | Maturity | Single-container dev setup | Per-identity, per-bucket permissions | Notes |
|---|---|---|---|---|---|
| **SeaweedFS** | Apache-2.0 | Mature (since 2015), widely adopted | ✅ `weed mini` with `-bucket` | ✅ identities file (`Read:bucket`, `Write:bucket`, …) | Chosen |
| Garage | AGPL-3.0 | Stable | ✅ (requires layout and key setup commands) | ✅ per-key bucket permissions | Copyleft license; more setup steps |
| RustFS | Apache-2.0 | Alpha/beta through 2026 | ✅ | ✅ | Too new for a production default |
| Ceph RGW | LGPL | Enterprise | ❌ heavy | ✅ | Far too much for this project |
| Forked or ELS MinIO images | AGPL / commercial | Varies | ✅ | ✅ | Third-party supply chain for an archived project |

## Decision

- The Compose `storage` service runs **SeaweedFS** in single-container mode, pinned to an exact version. Specifically:
  - S3 API on port 8333 on the internal `data` network.
  - Bucket `documents` created at startup.
  - S3 identities generated from secrets at container start, scoped to that bucket:
    - `api`: Write + List.
    - `worker`: Read + Write.
- A one-shot `storage-init` sets a 2-day TTL on the bucket path as a retention backup. The 24 h retention itself is enforced by the object sweeper.
- **Encryption at rest:** with the bundled SeaweedFS, it relies on host or volume encryption. `S3_SSE=AES256` stays available for managed S3.
- **Production recommendation:** managed object storage (AWS S3, GCS through S3 interoperability, Cloudflare R2). The application only depends on the S3 API, so switching is configuration only (`S3_ENDPOINT_URL`, credentials, `S3_SSE`).

## Consequences

- No application code changes; boto3 talks plain S3.
- The SeaweedFS service config is verified by the product owner's local Docker run and by the CI end-to-end job, because the author's sandbox can't pull images.
- **Lesson** (added to the review as R31): check the maintenance status of every infrastructure dependency before committing to it. CI now pins images and Dependabot watches them.
