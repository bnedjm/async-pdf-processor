# async-pdf-processor

An asynchronous PDF processing service. Users upload PDFs, choose a parser (**PyPDF** for plain text or **Gemini 3.5 Flash-Lite** for Markdown), and get back the content of every page plus a summary of each file. It's built with FastAPI, Redis Streams, SeaweedFS (S3) and Docker Compose, with a React frontend.

> **Status:** M6 is done: PDFs are parsed with **PyPDF** (text) or **Gemini** (Markdown, in chunks with fallbacks), survive worker crashes (M4), and get a **Gemini summary** when a key is configured ([runbook](docs/runbooks/gemini.md)); without a key, PyPDF still works and summaries report `summarizer_unavailable`. See the [implementation plan](docs/07-implementation-plan.md).

> **Data notice:** this project currently uses the **free tier** of the Gemini API. Google may use content sent to the free tier to improve its products, and human reviewers may read it. **Only upload public or non-sensitive documents.** See [ADR-0010](docs/adr/0010-llm-data-handling-policy.md).

## Quick start (Docker)

> The command blocks below contain no inline `#` comments and no `<placeholders>`, so they can be pasted into **zsh** (the macOS default) as well as bash.

1. Create the settings and secrets. `init_secrets.py` prints two API keys **once**, so copy them now.

   ```bash
   cp .env.example .env
   python3 scripts/init_secrets.py
   ```

2. Optional, for summaries: put your Gemini API key in `secrets/gemini_api_key` and set `GEMINI_RPM`/`TPM`/`RPD` to your AI Studio limits ([runbook](docs/runbooks/gemini.md)).

3. Start the stack and wait until every service is healthy:

   ```bash
   docker compose up -d --build
   python3 scripts/compose_wait.py
   ```

4. Run the end-to-end demo. It creates an API key, uploads two sample PDFs, waits and prints the results:

   ```bash
   scripts/demo.sh
   ```

   Other files: `scripts/demo.sh samples/latex-4-pages.pdf`; the Gemini parser (Markdown, needs a key): `scripts/demo.sh -p gemini samples/latex-4-pages.pdf`.

| What | Where |
|---|---|
| Edge (the public entry point) | http://localhost:8080 |
| API directly (development only) | http://127.0.0.1:8000, Swagger UI at `/docs` |
| Readiness | `curl http://127.0.0.1:8000/health/ready` |
| S3 (SeaweedFS, development only) | http://127.0.0.1:18333 |
| Redis (development only) | `127.0.0.1:16379` |

If these ports clash with something on your machine, change `EDGE_PORT`, `API_PORT`, `REDIS_PORT` or `S3_PORT` in `.env`.

Production profile: `docker compose -f docker-compose.yml -f compose.prod.yml up -d`. It needs `secrets/tls_cert.pem` and `secrets/tls_key.pem`, and refuses unsafe settings at startup ([docs/06](docs/06-configuration.md)).

### Using the API by hand

Create a key. It prints one line starting with `app_`; paste it into the `export` line:

```bash
python3 scripts/create_api_key.py --id my-name
```

```bash
export API_KEY=app_PASTE_THE_PRINTED_KEY_HERE
export E=http://localhost:8080/api/v1
```

The API picks up new keys within 30 s; `docker compose restart api` makes it immediate.

Upload, then keep the batch and document ids in variables:

```bash
curl -s -H "Authorization: Bearer $API_KEY" -H "Idempotency-Key: $(uuidgen)" -F parser=pypdf -F files=@samples/latex-4-pages.pdf -F files=@samples/geotopo-thesis-117-pages.pdf $E/documents | tee /tmp/upload.json
```

```bash
export BATCH=$(python3 -c 'import json; print(json.load(open("/tmp/upload.json"))["batch_id"])')
export DOC=$(python3 -c 'import json; print(json.load(open("/tmp/upload.json"))["documents"][0]["id"])')
```

Read the results:

```bash
curl -s -H "Authorization: Bearer $API_KEY" $E/batches/$BATCH | python3 -m json.tool
curl -s -H "Authorization: Bearer $API_KEY" $E/documents/$DOC | python3 -m json.tool
curl -s -H "Authorization: Bearer $API_KEY" "$E/documents/$DOC/pages?offset=0&limit=2" | python3 -m json.tool
curl -s -H "Authorization: Bearer $API_KEY" $E/documents/$DOC/content
curl -s -H "Authorization: Bearer $API_KEY" $E/batches | python3 -m json.tool
curl -s -H "Authorization: Bearer $API_KEY" $E/parsers | python3 -m json.tool
```

Delete:

```bash
curl -s -X DELETE -H "Authorization: Bearer $API_KEY" $E/batches/$BATCH
```

The samples are public test PDFs (CC BY-SA 4.0, see [samples/ATTRIBUTION.md](samples/ATTRIBUTION.md)). Full reference: [docs/03-api-spec.md](docs/03-api-spec.md).

### Managing API keys

```bash
python3 scripts/create_api_key.py --id alice
python3 scripts/create_api_key.py --id ops --admin
python3 scripts/create_api_key.py --revoke alice
```

Keys are stored hashed in `secrets/api_keys.json` and picked up within 30 s. `--admin` grants the admin scope used by `/api/v1/admin/*`.

## Development (without Docker)

Python 3.12 with locked dependencies, and a local Redis on 127.0.0.1:6379 (the tests use db 15):

```bash
cd backend
uv sync
redis-server --daemonize yes
uv run pytest --cov
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

## Documentation

All specs, decision records and reviews are in [`docs/`](docs/README.md).
