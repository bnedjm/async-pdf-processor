# async-pdf-processor

An asynchronous PDF processing service. Users upload PDFs, choose a parser (**PyPDF** for plain text or **Gemini 3.1 Flash-Lite** for Markdown), and get back the content of every page plus a summary of each file. It's built with FastAPI, Redis Streams, SeaweedFS (S3) and Docker Compose, with a React frontend.

> **Status:** M1 (foundations) is done: the services run, authentication works and the infrastructure is hardened. Document upload and processing arrive in M2 and M3. See the [implementation plan](docs/07-implementation-plan.md).

> **Data notice:** this project currently uses the **free tier** of the Gemini API. Google may use content sent to the free tier to improve its products, and human reviewers may read it. **Only upload public or non-sensitive documents.** See [ADR-0010](docs/adr/0010-llm-data-handling-policy.md).

## Quick start (Docker)

```bash
cp .env.example .env                 # non-secret settings
python3 scripts/init_secrets.py      # random secrets in ./secrets, prints 2 API keys ONCE
# optional: put your Gemini key in secrets/gemini_api_key (needed from M5)
docker compose up -d --build
python3 scripts/compose_wait.py     # waits for healthy services + one-shot init jobs
```

| What | Where |
|---|---|
| Edge (the public entry point) | http://localhost:8080 |
| API directly (development only) | http://127.0.0.1:8000, Swagger UI at `/docs` |
| Readiness | `curl http://127.0.0.1:8000/health/ready` |
| S3 (SeaweedFS, development only) | http://127.0.0.1:18333 |
| Redis (development only) | `127.0.0.1:16379`, or `docker compose exec redis redis-cli --user ...` |

Host ports can be changed in `.env` (`EDGE_PORT`, `API_PORT`, `REDIS_PORT`, `S3_PORT`) if they clash with something on your machine.

Quick check through the edge (any `/api` call needs a key; unknown routes return Problem Details):

```bash
curl -i http://localhost:8080/api/v1/does-not-exist
```

Production profile: `docker compose -f docker-compose.yml -f compose.prod.yml up -d`. It needs `secrets/tls_cert.pem` and `secrets/tls_key.pem` and refuses unsafe settings at startup ([docs/06](docs/06-configuration.md)).

### API keys

```bash
python3 scripts/create_api_key.py --id alice            # prints the key once
python3 scripts/create_api_key.py --id ops --admin      # admin scope
python3 scripts/create_api_key.py --revoke alice
```

The API picks up changes within 30 s, with no restart needed.

## Development (without Docker)

```bash
cd backend
uv sync                               # Python 3.12, locked dependencies
redis-server --daemonize yes          # tests use db 15 on 127.0.0.1:6379
uv run pytest --cov                   # unit + integration (real Redis)
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

## Documentation

All specs, decision records and reviews are in [`docs/`](docs/README.md).
