from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.api.auth import (
    ApiKeyFileError,
    ApiKeyStore,
    generate_api_key,
    hash_api_key,
    load_records,
    new_record,
)
from app.domain.models import Scope


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _write(path: Path, records: list[dict[str, object]], mtime: int | None = None) -> None:
    path.write_text(json.dumps(records))
    if mtime is not None:
        os.utime(path, ns=(mtime, mtime))


def test_generated_keys_have_prefix_and_entropy() -> None:
    keys = {generate_api_key() for _ in range(100)}
    assert len(keys) == 100
    assert all(k.startswith("app_") and len(k) == 47 for k in keys)


def test_authenticate(tmp_path: Path, api_keys: dict[str, str]) -> None:
    store = ApiKeyStore(tmp_path / "api_keys.json")
    alice = store.authenticate(api_keys["user"])
    ops = store.authenticate(api_keys["admin"])
    assert alice is not None
    assert alice.id == "alice"
    assert not alice.has(Scope.ADMIN)
    assert ops is not None
    assert ops.has(Scope.ADMIN)
    assert store.authenticate(generate_api_key()) is None
    assert store.authenticate("not-a-key") is None


def test_file_never_contains_plaintext(tmp_path: Path, api_keys: dict[str, str]) -> None:
    content = (tmp_path / "api_keys.json").read_text()
    assert api_keys["user"] not in content
    assert hash_api_key(api_keys["user"]) in content


def test_missing_or_invalid_file_fails_fast(tmp_path: Path) -> None:
    with pytest.raises(ApiKeyFileError, match="not found"):
        load_records(tmp_path / "nope.json")
    bad = tmp_path / "bad.json"
    bad.write_text('[{"id": "x", "sha256": "short"}]')
    with pytest.raises(ApiKeyFileError, match="invalid"):
        load_records(bad)
    key = generate_api_key()
    dup = new_record("x", key, {Scope.USER}).model_dump(mode="json")
    bad.write_text(json.dumps([dup, dup]))
    with pytest.raises(ApiKeyFileError, match="duplicate"):
        load_records(bad)


def test_reload_on_change_and_keep_previous_on_error(tmp_path: Path) -> None:
    path = tmp_path / "keys.json"
    first, second = generate_api_key(), generate_api_key()
    _write(path, [new_record("a", first, {Scope.USER}).model_dump(mode="json")], mtime=1_000)
    clock = FakeClock()
    store = ApiKeyStore(path, reload_seconds=30, clock=clock)

    _write(path, [new_record("b", second, {Scope.USER}).model_dump(mode="json")], mtime=2_000)
    clock.now = 10  # before the reload interval: old keys still active
    assert store.authenticate(first) is not None
    clock.now = 31
    assert store.authenticate(second) is not None
    assert store.authenticate(first) is None

    path.write_text("{broken")
    os.utime(path, ns=(3_000, 3_000))
    clock.now = 62
    assert store.authenticate(second) is not None  # broken file: previous keys kept
