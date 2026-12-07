from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Lane, Settings, StorageBackend

PROD_OK = {
    "app_env": "production",
    "log_format": "json",
    "storage_backend": "s3",
    "s3_access_key": "api-7f3a9c",
    "s3_secret_key": "c2VjcmV0LXZhbHVlLWZvci10ZXN0cw",
    "redis_password": "r3dis-pw-for-tests",
    "auth_disabled": False,
    "cors_origins": "https://pdf.example.com",
}


def test_defaults_require_s3_credentials() -> None:
    with pytest.raises(ValidationError, match="S3_ACCESS_KEY and S3_SECRET_KEY"):
        Settings()


def test_valid_development_settings(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings()
    assert settings.storage_backend is StorageBackend.LOCAL
    assert settings.worker_lanes == list(Lane)
    assert settings.max_file_size_bytes == 20 * 1024 * 1024


def test_csv_and_json_lists(make_settings: Callable[..., Settings]) -> None:
    settings = make_settings(
        cors_origins="https://a.test, https://b.test", worker_lanes="summarize"
    )
    assert settings.cors_origins == ["https://a.test", "https://b.test"]
    assert settings.worker_lanes == [Lane.SUMMARIZE]
    settings = make_settings(cors_origins='["https://c.test"]')
    assert settings.cors_origins == ["https://c.test"]


def test_env_list_parsing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CORS_ORIGINS", "https://x.test,https://y.test")
    monkeypatch.setenv("WORKER_LANES", "parse_pypdf,summarize")
    monkeypatch.setenv("STORAGE_BACKEND", "local")
    settings = Settings()
    assert settings.cors_origins == ["https://x.test", "https://y.test"]
    assert settings.worker_lanes == [Lane.PARSE_PYPDF, Lane.SUMMARIZE]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"heartbeat_interval_seconds": 20}, "HEARTBEAT_INTERVAL_SECONDS"),
        ({"lease_ttl_ms": 70_000}, "LEASE_TTL_MS must be < CLAIM_IDLE_MS"),
        ({"max_request_mb": 5, "max_file_size_mb": 10}, "MAX_REQUEST_MB"),
        ({"upload_lifecycle_backstop_days": 1}, "UPLOAD_LIFECYCLE_BACKSTOP_DAYS"),
    ],
)
def test_invariants(
    make_settings: Callable[..., Settings], overrides: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        make_settings(**overrides)


def test_file_secret_wins_over_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret = tmp_path / "s3_secret"
    secret.write_text("from-file\n")
    monkeypatch.setenv("S3_ACCESS_KEY", "id")
    monkeypatch.setenv("S3_SECRET_KEY", "from-env")
    monkeypatch.setenv("S3_SECRET_KEY_FILE", str(secret))
    settings = Settings()
    assert settings.s3_secret_key is not None
    assert settings.s3_secret_key.get_secret_value() == "from-file"


def test_production_happy_path() -> None:
    settings = Settings(**PROD_OK)
    assert settings.is_production


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"auth_disabled": True}, "AUTH_DISABLED"),
        ({"storage_backend": "local"}, "STORAGE_BACKEND=local"),
        ({"log_format": "console"}, "LOG_FORMAT"),
        ({"cors_origins": "*"}, "CORS_ORIGINS"),
        ({"s3_secret_key": "change-me-please"}, "S3_SECRET_KEY uses a placeholder"),
        ({"s3_access_key": "minioadmin"}, "S3_ACCESS_KEY uses a placeholder"),
        ({"gemini_api_key": "AIza-test"}, "ADR-0010"),
    ],
)
def test_production_guards(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Settings(**{**PROD_OK, **overrides})


def test_unpaid_llm_allowed_with_explicit_override_or_paid() -> None:
    assert Settings(**PROD_OK, gemini_api_key="k", llm_allow_unpaid_in_production=True)
    assert Settings(**PROD_OK, gemini_api_key="k", gemini_billing="paid")
    assert Settings(**PROD_OK, gemini_backend="vertex", vertex_project="p")
