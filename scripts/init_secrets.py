#!/usr/bin/env python3
"""Create the ./secrets files used by docker compose (idempotent; never overwrites).

    python3 scripts/init_secrets.py                 # random dev secrets + API keys
    GEMINI_API_KEY=... python3 scripts/init_secrets.py   # also store your Gemini key

Prints newly created API keys ONCE (only their hashes are stored). Uses only the
standard library so it runs before any dependency is installed.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import string
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SECRETS = ROOT / "secrets"
ALPHABET = string.ascii_letters + string.digits


def token(n: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(n))


def write_once(name: str, value: str) -> bool:
    path = SECRETS / name
    if path.exists():
        return False
    path.write_text(value)
    # 0644: the containers run as non-root users that must be able to read the
    # bind-mounted secret; the ./secrets directory itself is 0700 and git-ignored.
    path.chmod(0o644)
    return True


def api_key_record(key_id: str, key: str, scopes: list[str]) -> dict[str, object]:
    return {
        "id": key_id,
        "sha256": hashlib.sha256(key.encode()).hexdigest(),
        "scopes": scopes,
        "created_at": datetime.now(UTC).isoformat(),
    }


def main() -> int:
    SECRETS.mkdir(mode=0o700, exist_ok=True)
    created = []
    for name, value in {
        "redis_api_password": token(40),
        "redis_worker_password": token(40),
        "s3_api_access_key": "api" + token(17),
        "s3_api_secret_key": token(40),
        "s3_worker_access_key": "wrk" + token(17),
        "s3_worker_secret_key": token(40),
        "gemini_api_key": os.environ.get("GEMINI_API_KEY", ""),
    }.items():
        if write_once(name, value):
            created.append(name)

    keys_file = SECRETS / "api_keys.json"
    if not keys_file.exists():
        user_key, admin_key = "app_" + token(43), "app_" + token(43)
        records = [
            api_key_record("demo-user", user_key, ["user"]),
            api_key_record("demo-admin", admin_key, ["user", "admin"]),
        ]
        write_once("api_keys.json", json.dumps(records, indent=2))
        created.append("api_keys.json")
        print("API keys (shown once; store them now):")
        print(f"  demo-user  (user)        {user_key}")
        print(f"  demo-admin (user, admin) {admin_key}")

    print("created: " + (", ".join(created) if created else "nothing (all secrets exist)"))
    if not (SECRETS / "gemini_api_key").read_text().strip():
        print(
            "note: secrets/gemini_api_key is empty; Gemini parsing and summaries are disabled "
            "until you put your key there (see docs/adr/0010 for the free-tier data notice)."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
