#!/usr/bin/env python3
"""Wait until the compose stack is ready (stdlib only).

Ready means: every long-running service is `running` and, if it has a health check,
`healthy`; every one-shot service (``restart: "no"``, e.g. storage-init) has exited
with code 0. `docker compose up --wait` cannot express the latter.

    docker compose up -d --build && python3 scripts/compose_wait.py [--timeout 180]

Extra arguments after ``--`` are passed to ``docker compose`` (e.g. ``-- -f a.yml``).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time

ONE_SHOT = {"storage-init"}


def compose_ps(extra: list[str]) -> list[dict[str, object]]:
    out = subprocess.run(  # noqa: S603 - fixed command, no shell
        ["docker", "compose", *extra, "ps", "-a", "--format", "json"],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if not out:
        return []
    # Compose prints either a JSON array or one JSON object per line, by version.
    if out.startswith("["):
        return list(json.loads(out))
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def status(rows: list[dict[str, object]]) -> tuple[bool, list[str], list[str]]:
    pending: list[str] = []
    failed: list[str] = []
    for row in rows:
        name = str(row.get("Service"))
        state = str(row.get("State"))
        health = str(row.get("Health") or "")
        if name in ONE_SHOT:
            if state == "exited":
                if int(str(row.get("ExitCode", 1))) != 0:
                    failed.append(f"{name} exited {row.get('ExitCode')}")
            else:
                pending.append(f"{name}={state}")
            continue
        if state in {"exited", "dead"}:
            failed.append(f"{name} {state} (exit {row.get('ExitCode')})")
        elif state != "running" or health not in {"", "healthy"}:
            pending.append(f"{name}={state}/{health or '-'}")
    return (not pending and not failed and bool(rows)), pending, failed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("compose_args", nargs="*")
    args = parser.parse_args()

    deadline = time.monotonic() + args.timeout
    last = ""
    while True:
        ready, pending, failed = status(compose_ps(args.compose_args))
        if failed:
            print("stack failed: " + ", ".join(failed), file=sys.stderr)
            return 1
        if ready:
            print("stack ready")
            return 0
        summary = ", ".join(pending)
        if summary != last:
            print("waiting: " + summary)
            last = summary
        if time.monotonic() > deadline:
            print(f"timeout after {args.timeout}s: {summary}", file=sys.stderr)
            return 1
        time.sleep(2)


if __name__ == "__main__":
    sys.exit(main())
