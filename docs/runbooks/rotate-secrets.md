# Runbook: rotate secrets

All secrets are files under `./secrets` (git-ignored), mounted as Docker secrets.
`scripts/init_secrets.py` creates any that are missing and never overwrites existing ones.

## API keys (no restart)

The API reloads `secrets/api_keys.json` every `API_KEYS_RELOAD_SECONDS` (30 s).

```bash
python3 scripts/create_api_key.py --revoke alice
export NEW_KEY="$(python3 scripts/create_api_key.py --id alice)"
```

Give the new key to its owner; the old one stops working within 30 s. Add `--admin` for an
admin key. Keys are stored hashed: a lost key can only be replaced, not recovered.

## Gemini key

```bash
printf '%s' 'NEW_GEMINI_KEY' > secrets/gemini_api_key
docker compose up -d --force-recreate api worker
```

Revoke the old key in Google AI Studio afterwards. Check with `GET /api/v1/parsers`
(`"llm": {"available": true, ...}`).

## Redis passwords and S3 identities

`init_secrets.py` recreates any missing secret file in the right format, so rotating means
deleting the files and running it again. The services read these at start, so they restart
together (a few seconds of `503` on the API; workers reconnect and reclaim their jobs).

**Redis** (Redis builds its ACL file from these at start):

```bash
rm secrets/redis_api_password secrets/redis_worker_password
python3 scripts/init_secrets.py
docker compose up -d --force-recreate redis api worker
```

**S3** (the storage container builds its identities from these at start,
`infra/storage/entrypoint.sh`):

```bash
rm secrets/s3_api_access_key secrets/s3_api_secret_key secrets/s3_worker_access_key secrets/s3_worker_secret_key
python3 scripts/init_secrets.py
docker compose up -d --force-recreate storage api worker
```

## After any rotation

```bash
curl -s http://127.0.0.1:8000/health/ready
scripts/demo.sh
```
