#!/usr/bin/env python3
"""Add an API key to a key file (ADR-0009). Prints the key ONCE; stores only its hash.

    python3 scripts/create_api_key.py --id alice
    python3 scripts/create_api_key.py --id ops --admin --file secrets/api_keys.json
    python3 scripts/create_api_key.py --revoke alice

The API reloads the file automatically (checked every API_KEYS_RELOAD_SECONDS).
Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import string
import sys
from datetime import UTC, datetime
from pathlib import Path

ALPHABET = string.ascii_letters + string.digits
ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, default=Path("secrets/api_keys.json"))
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--id", help="principal id that will own uploads")
    group.add_argument("--revoke", metavar="ID", help="remove the key with this id")
    parser.add_argument("--admin", action="store_true", help="grant the admin scope")
    args = parser.parse_args()

    records = json.loads(args.file.read_text()) if args.file.exists() else []

    if args.revoke:
        remaining = [r for r in records if r["id"] != args.revoke]
        if len(remaining) == len(records):
            print(f"no key with id {args.revoke!r}", file=sys.stderr)
            return 1
        args.file.write_text(json.dumps(remaining, indent=2))
        print(f"revoked {args.revoke!r}")
        return 0

    if not ID_RE.fullmatch(args.id):
        print("id must match [A-Za-z0-9_.-]{1,64}", file=sys.stderr)
        return 2
    if any(r["id"] == args.id for r in records):
        print(f"id {args.id!r} already exists; revoke it first to rotate", file=sys.stderr)
        return 1

    key = "app_" + "".join(secrets.choice(ALPHABET) for _ in range(43))
    records.append(
        {
            "id": args.id,
            "sha256": hashlib.sha256(key.encode()).hexdigest(),
            "scopes": ["user", "admin"] if args.admin else ["user"],
            "created_at": datetime.now(UTC).isoformat(),
        }
    )
    args.file.parent.mkdir(parents=True, exist_ok=True)
    args.file.write_text(json.dumps(records, indent=2))
    print(key)
    return 0


if __name__ == "__main__":
    sys.exit(main())
