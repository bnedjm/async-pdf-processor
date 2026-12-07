"""Contract test (docs/10): fuzz every operation of the real API over HTTP.

Runs uvicorn in a subprocess (local storage, dev auth, a throw-away Redis key prefix)
and drives it with schemathesis from the served /openapi.json. Checks: no 5xx ever,
and documented responses match their schemas.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import schemathesis
from hypothesis import HealthCheck, settings
from schemathesis.checks import not_a_server_error
from schemathesis.specs.openapi.checks import response_schema_conformance

from tests.conftest import REDIS_URL

pytestmark = pytest.mark.redis


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _redis_up() -> bool:
    import redis

    try:
        return bool(redis.Redis.from_url(REDIS_URL).ping())
    except Exception:
        return False


@pytest.fixture(scope="session")
def api_base_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    if not _redis_up():
        pytest.skip(f"Redis not reachable at {REDIS_URL}")
    port = _free_port()
    tmp: Path = tmp_path_factory.mktemp("contract")
    env = {
        **os.environ,
        "APP_ENV": "test",
        "LOG_FORMAT": "console",
        "LOG_LEVEL": "WARNING",
        "REDIS_URL": REDIS_URL,
        "KEY_PREFIX": f"contract:{uuid.uuid4().hex[:8]}:",
        "STORAGE_BACKEND": "local",
        "LOCAL_STORAGE_DIR": str(tmp / "objects"),
        "AUTH_DISABLED": "true",
        "API_UPLOADS_PER_MINUTE": "100000",
        "TMPDIR": str(tmp),
    }
    proc = subprocess.Popen(  # noqa: S603 - fixed argv
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.api.main:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        env=env,
        cwd=Path(__file__).resolve().parents[2],
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"{base}/health/live", timeout=1):  # noqa: S310
                    break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail("API did not start")
        yield base
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture(scope="session")
def api_schema(api_base_url: str) -> schemathesis.Schema:
    return schemathesis.openapi.from_url(f"{api_base_url}/openapi.json")


schema = schemathesis.pytest.from_fixture("api_schema")


@schema.parametrize()
@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
def test_api_contract(case: schemathesis.Case) -> None:
    case.call_and_validate(checks=[not_a_server_error, response_schema_conformance])
