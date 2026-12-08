# Runbook: Gemini summaries

Summaries use Gemini through the shared quota and circuit breaker described in
[05 §8](../05-processing-pipeline.md#8-llm-platform). Without a key everything still
works: documents complete with `summary_error: summarizer_unavailable`.

> **Data:** on the unpaid (free) tier Google may use what you send to improve its
> products, and human reviewers may read it. Process **public, non-sensitive documents
> only** ([ADR-0010](../adr/0010-llm-data-handling-policy.md)).

## 1. Enable summaries locally

1. Create a key in [Google AI Studio](https://aistudio.google.com/apikey).
2. Store it (the file is git-ignored) and restart the services that read it:

   ```bash
   printf '%s' 'PASTE_YOUR_KEY' > secrets/gemini_api_key
   docker compose up -d --force-recreate api worker
   ```

3. Set the limits to what AI Studio shows for **your project and model** (Usage & limits). The defaults (`10` RPM, `200000` TPM, `500` RPD) are placeholders; too-high values only mean more `429`s, which the client absorbs, but correct ones keep the circuit quiet. In `.env`:

   ```bash
   GEMINI_RPM=15
   GEMINI_TPM=250000
   GEMINI_RPD=1000
   ```

   then `docker compose up -d api worker`.

4. Check: `curl -s -H "Authorization: Bearer $API_KEY" http://localhost:8080/api/v1/parsers` shows `"llm": {"available": true, "circuit": "closed", ...}`. Then:

   ```bash
   scripts/demo.sh
   ```

   Both samples should now finish with a Markdown summary and no `summary_error`.

## 2. Gemini parser (Markdown)

```bash
scripts/demo.sh -p gemini samples/latex-4-pages.pdf
```

Each upload costs about one request per 10 pages (`GEMINI_PAGES_PER_CHUNK`), plus fallbacks, plus the summary, all from the same RPM/RPD budget. On the free tier, a 117-page PDF is about 13 requests. Warnings such as `page_blocked:[3]` or `page_truncated:[7]` mean the document completed, but those pages are empty or cut short.

## 2b. Live smoke test

Sends the 4-page public sample to Gemini twice: its text for a summary (overview and bullet points), and the PDF itself for per-page Markdown:

```bash
cd backend
GEMINI_API_KEY="$(cat ../secrets/gemini_api_key)" uv run pytest -m live -s tests/live
```

Needs a local Redis (`TEST_REDIS_URL`, default `redis://127.0.0.1:6379/15`; the Compose Redis is on port 16379 with a password, so use a throwaway one: `docker run --rm -d -p 6379:6379 redis:7.4-alpine`). To try another model: `GEMINI_MODEL=gemini-3.1-flash-lite ...`.

**Nightly in CI:** add the repository secret `GEMINI_API_KEY` (Settings → Secrets and variables → Actions). `.github/workflows/live.yml` then runs every night and can be started by hand (with an optional model).

## 3. Choosing or checking a model

List the models your key can use, then test candidates with the settings the app sends (`thinkingLevel: minimal`). In zsh write `${m}`, not `$m:` (zsh reads `$m:g...` as a modifier and mangles the URL):

```bash
curl -s "https://generativelanguage.googleapis.com/v1beta/models?pageSize=100" -H "x-goog-api-key: $(cat secrets/gemini_api_key)" | python3 -c 'import json,sys; [print(m["name"].split("/")[1]) for m in json.load(sys.stdin)["models"] if "generateContent" in m.get("supportedGenerationMethods", [])]'
for m in gemini-3.5-flash-lite gemini-3.1-flash-lite; do printf '%-28s ' "${m}"; curl -s -o /dev/null -w '%{http_code}\n' "https://generativelanguage.googleapis.com/v1beta/models/${m}:generateContent" -H "x-goog-api-key: $(cat secrets/gemini_api_key)" -H 'Content-Type: application/json' -d '{"contents":[{"parts":[{"text":"Say hi"}]}],"generationConfig":{"thinkingConfig":{"thinkingLevel":"minimal"}}}'; done
```

`200` works; `503` overloaded right now; `400` the model doesn't accept `thinkingLevel: minimal` (set `GEMINI_THINKING_LEVEL`); `404` not available to your key. Avoid `*-latest` aliases as the configured model: they change under you.

## 4. When summaries stop arriving

```bash
curl -s -H "Authorization: Bearer $ADMIN_KEY" http://localhost:8080/api/v1/admin/queues
docker compose logs worker | grep -E "LLM|circuit|quota"
```

| What you see | Meaning | Action |
|---|---|---|
| `"circuit": "open"`, logs `daily quota exhausted` | RPD used up (by the local counter or a provider `429` per-day) | Nothing: it reopens after midnight Pacific time and pending summaries continue. Raise the tier, or lower usage |
| `"circuit": "open"`, logs `provider asked to wait` | A `429` with a long retry delay | Wait; check that `GEMINI_RPM`/`TPM` match AI Studio |
| `"circuit": "open"`, logs `LLM configuration error` | 401/403/404: bad key, missing permission, or unknown model id | Fix `secrets/gemini_api_key` or `GEMINI_MODEL`, recreate `api worker` |
| `summarize` lane `lag` grows, circuit `closed` | Quota waits (`llm_quota_wait_seconds`) | Expected under load; the limits are the bottleneck |
| `summary_error: llm_unavailable` on documents | Transient failures exhausted `MAX_DELIVERIES` | Replay from the dead letters once Gemini works ([dead-letters.md](dead-letters.md)) |
| `summary_error: llm_blocked` | The model refused the content | Not retryable; the pages are still available |

While the circuit is open, the summarize lane neither reads nor reclaims, so work
waits in the stream instead of using up its deliveries.
