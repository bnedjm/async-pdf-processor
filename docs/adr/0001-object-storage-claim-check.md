# ADR-0001 — Store uploads in object storage (claim-check pattern)

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

Workers need the uploaded PDF bytes, but the job queue (Redis Streams) shouldn't carry them. There were three options:

1. **Put the PDF bytes in the stream message or a Redis key.** The simplest option.
2. **A Docker volume shared by `api` and `worker`.** Simple, and nothing needs to be added.
3. **Object storage (S3 API), with only a reference in the message.** This is the claim-check pattern from *Enterprise Integration Patterns*.

What the industry recommends:

- Large blobs don't belong in Redis. They use expensive memory, slow down replication and cause latency spikes, because Redis serves requests on a single thread. The common advice is to keep objects in object storage and only metadata in Redis.
- Local or shared disks don't work across hosts. A volume only works while the API and every worker run on the same machine. Most platform guides (Vercel, GitLab's uploads guide, Upstash's guide to storing uploads) recommend object storage, with the database holding only the key and metadata.
- **Claim check:** the producer stores the payload and gets a key back, then publishes a small message containing that key. The consumer uses the key to fetch the payload. The payload must be written **before** the message is published: an object without a message is a harmless orphan that expires, while a message without an object points at nothing.

## Decision

Use **object storage through an S3-compatible API**, with a self-hosted S3-compatible store in Docker Compose (originally MinIO, now **SeaweedFS**; see [ADR-0011](0011-seaweedfs-replaces-minio.md)). Code depends on a small `Storage` protocol (`put`, `get`, `delete`, `healthcheck`) with two implementations:

- **`S3Storage`** (boto3): the default. It works with SeaweedFS, AWS S3, Cloudflare R2, and GCS in S3 mode.
- **`LocalStorage`**: for tests and minimal setups.

Stream messages carry only `doc_id`, `batch_id`, `object_key` and `parser`. Objects expire through a bucket lifecycle rule.

## Consequences

**Benefits:**

- Redis memory stays small and predictable.
- Workers can run on other hosts.
- Moving to managed S3 or GCS is a configuration change.

**Costs:**

- One more service (`storage`, plus a one-shot `storage-init`).
- An extra network hop for each job.

**Mitigations:**

- SeaweedFS runs in a single container and starts in seconds.
- The `local` backend is still available when no S3 service is wanted.
