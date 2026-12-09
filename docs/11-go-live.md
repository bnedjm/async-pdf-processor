# 11 — Go-live: first live run, known limitations, next steps

The checklist for the first production run on a single Docker host with Compose
(the supported deployment, [02 §6](02-architecture.md#6-deployment-profiles)), then what
the system doesn't do yet and the order in which to address it. Evidence that it is
ready: the M9 reviews ([load test](reviews/2026-12-08-load-test.md),
[security pass](reviews/2026-12-08-security-pass.md),
[traceability](reviews/2026-12-08-traceability-review.md)).

## 1. Before the run

### Decisions (product owner)

- [ ] **Gemini tier.** The decision of 2026-12-07 is the free tier, for public,
  non-sensitive documents only ([ADR-0010](adr/0010-llm-data-handling-policy.md)). Google
  may use free-tier content to improve its products, so production refuses to start with
  it unless that is explicit: set `LLM_ALLOW_UNPAID_IN_PRODUCTION=true` (it logs a
  warning), or `GEMINI_BILLING=paid` with a billed project. Without a key, PyPDF works
  and summaries are marked unavailable.
- [ ] **Who gets API keys**, and who holds the admin key.
- [ ] **Backups:** daily cold backup (about a minute of downtime) or none
  (accept re-uploading after a disk loss), [09 §6](09-operations.md#6-backup-and-disaster-recovery).

### Host

- [ ] Docker Engine with Compose v2, 4 CPUs and 8 GB RAM or more (the limits in
  `compose.prod.yml` add up to about 6.5 GB), disk for Redis and 24 h of uploads.
- [ ] `sysctl vm.overcommit_memory=1`, persisted in `/etc/sysctl.d/`. Redis warns
  without it, and its background saves and AOF rewrites can fail under memory pressure.
- [ ] Disk encryption for the Docker volumes (Redis and SeaweedFS rely on it,
  [08 At rest](08-security-and-privacy.md#at-rest)).
- [ ] Only ports 80 and 443 reachable from outside.

### Configuration and secrets

- [ ] `cp .env.example .env`; set `APP_ENV=production`, `EDGE_SERVER_NAME`, and
  `CORS_ORIGINS` (the site's own origin; `*` is refused).
- [ ] `python3 scripts/init_secrets.py`: random Redis and S3 credentials, and the first
  API keys, printed **once**. Store them in the team's password manager.
- [ ] TLS: `secrets/tls_cert.pem` (full chain) and `secrets/tls_key.pem` for
  `EDGE_SERVER_NAME`. Note the expiry date; renewal is a file swap and an edge restart.
- [ ] Gemini, if used: the key in `secrets/gemini_api_key`, and `GEMINI_RPM`, `GEMINI_TPM`
  and `GEMINI_RPD` set to the project's real limits from AI Studio
  ([runbook](runbooks/gemini.md)).
- [ ] More API keys: `scripts/create_api_key.py --id NAME` (`--admin` for operators).

### Monitoring

- [ ] Prometheus scraping the API and worker metrics, with `infra/observability/alerts.yml`
  loaded (the `observability` profile, or an existing Prometheus).
- [ ] **Alert routing:** an Alertmanager (not included) sending `severity: page` to
  whoever is on call and `ticket` to the team's queue. Without it, alerts only show in
  Prometheus.
- [ ] The Grafana dashboard imported (`infra/observability/grafana/dashboards/`).
- [ ] Log shipping and retention for the containers' JSON logs; the audit records are
  the lines with `"audit": true` ([08](08-security-and-privacy.md)).

## 2. The run

```bash
docker compose -f docker-compose.yml -f compose.prod.yml up -d --build
python3 scripts/compose_wait.py -- -f docker-compose.yml -f compose.prod.yml
```

A refused setting stops the API or worker at startup with the reason in its log
(`docker compose logs api worker`).

**Smoke test**, from outside the host:

- [ ] `https://EDGE_SERVER_NAME/` loads the app; `http://` redirects to it.
- [ ] Sign in with a user key; upload `samples/latex-4-pages.pdf` with PyPDF. It
  reaches `completed` with 4 pages, live, without a page reload.
- [ ] With Gemini: the same file with the Gemini parser gets Markdown pages and a summary.
- [ ] `password-protected.pdf` fails with `encrypted_pdf`; the other files of its batch
  are unaffected.
- [ ] Delete the batch; it disappears from the history, and a direct link returns 404.
- [ ] `GET /api/v1/admin/queues` with the admin key: three lanes, nothing pending.
- [ ] Prometheus shows the API and worker targets up and no alert firing.

**First day:** watch the dashboard's read latency, lane queue wait and Gemini quota
panels. The first `ReconcilerActive` or `DeadLettersIncreasing` ticket deserves a look
even if it resolves itself: each runbook says what to check.

**Rollback:** `docker compose ... up -d` with the previous image tag (`IMAGE_TAG`). The
job schema is compatible across one release ([09 §7](09-operations.md#7-deployments)).

## 3. Known limitations

| Limitation | Effect | Mitigation today |
|---|---|---|
| **No OCR.** PyPDF reads the text layer only. | Scanned pages come back empty with a warning. | Use the Gemini parser for scans. |
| **API keys only** (ADR-0009). No SSO, no per-user sign-in in the UI. | Keys are shared secrets; revocation is per key. | Keys are hashed, rotated by file (`create_api_key.py --revoke`), reloaded within 30 s. |
| **One Redis primary** (no Cluster). | Throughput and memory are bounded by one Redis. | Sized for well beyond the free-tier Gemini quota, which is the real bottleneck (09 §4). |
| **One host** with Compose. | The host is a single point of failure. RTO is a rebuild plus a restore. | Every service restarts on failure; backups per the runbook. |
| **Gemini free tier** (decision above). | About 10 summaries a minute, 500 requests a day; work waits when quota runs out. | Work pauses rather than failing; progress shows in the UI. |
| **No upload progress bar.** | Large uploads on slow links show only a spinner. | The 20 MB file limit keeps waits short. |
| **No LaTeX rendering.** | Formulas in Gemini Markdown show as source. | Readable as text; copy works. |
| **Cold Redis backups only.** | About a minute of downtime per backup. | Schedule off-peak; a managed Redis or a replica removes it. |
| **Not penetration-tested by a third party.** | — | The security pass covers the threat model; do this before external users. |

## 4. Next steps, in order

1. **OIDC sign-in** before any external user: an auth proxy (e.g. oauth2-proxy) in front
   of the edge, with principals from the identity provider. ADR-0009 already keeps
   authentication behind one dependency, so the API change is small.
2. **OCR fallback** for pages without text: route them to the Gemini parser per page, or
   to Tesseract in the sandbox when documents must not leave the deployment.
3. **Kubernetes manifests** when one host is no longer enough: API and lanes as separate
   Deployments (they already scale independently), the sandbox limits as pod limits,
   probes from the existing health checks, secrets from the cluster.
4. **Redis Cluster**, only if one primary becomes the bottleneck. The plan's "sharding by
   lane" is refined by ADR-0005: shard by `{batch_id}` hash tags, with per-shard lane
   streams, so each fenced commit stays within one slot and workers read every shard.
5. Smaller items: upload progress, LaTeX rendering (KaTeX, self-hosted for the CSP),
   digest-pinned images, the 1 h soak test, and SSE under load.
