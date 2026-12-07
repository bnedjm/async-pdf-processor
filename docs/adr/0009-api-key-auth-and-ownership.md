# ADR-0009 — API-key authentication and resource ownership

- **Status:** Accepted. Product owner, 2026-12-07: API keys are sufficient until external users are onboarded; revisit OIDC at that point.
- **Date:** 2026-12-07

## Context

v1 had no authentication, so any client could read any result whose id it knew. Uploaded documents may be confidential. We need something that works for cURL, Postman and the UI, has no external identity provider, and can be upgraded later.

## Decision

- **Keys:**
  - Callers send `Authorization: Bearer <key>`.
  - Keys are 32 random bytes, base62-encoded, with a `app_` prefix so secret scanners can recognise them.
  - The server stores only `{id, sha256(key), scopes, created_at}` in `API_KEYS_FILE` (a secret) and compares hashes in constant time.
  - The key file is reloaded when its modification time changes, checked at most every `API_KEYS_RELOAD_SECONDS` (30 s). A broken file keeps the previous keys and logs an error. No signals are needed, which also works with several uvicorn worker processes.
- **Principal = the key's `id`.**
  - Every batch and document records its `owner`.
  - Every read and delete checks the owner, and resources belonging to someone else return **404**.
- **Scopes:** `user` (default) and `admin` (`/admin/*`).
- **Development:** `AUTH_DISABLED=true` maps every request to the principal `dev`. This is refused in `production`.
- **The UI** asks for a key and keeps it in `sessionStorage`. It uses fetch-based SSE so it can send the header. In production, the UI can also sit behind an SSO reverse proxy; that's outside the app.

## Consequences

**Benefits:**

- Simple, stateless, and works with every client the brief lists.
- Upgrade path: replace key checking with OIDC or JWT validation behind the same `Principal` dependency, without touching routes or data.

**Costs:**

- Keys are long-lived bearer secrets. Mitigated by hashing at rest, scanners recognising the prefix, easy rotation and TLS.
