"""Application settings (docs/06-configuration.md).

All settings come from environment variables. Any field can alternatively be
provided through ``<NAME>_FILE`` pointing at a file (Docker secrets); the file
wins over the plain variable. Invalid configuration fails fast at startup.
"""

from __future__ import annotations

import json
import os
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from app.domain.enums import Lane


class AppEnv(StrEnum):
    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class StorageBackend(StrEnum):
    S3 = "s3"
    LOCAL = "local"


class GeminiBackend(StrEnum):
    AI_STUDIO = "ai_studio"
    VERTEX = "vertex"


# The parse_gemini lane has a handler since M6; kept as a switch for disabling it.
GEMINI_PARSE_LANE_IMPLEMENTED = True


class GeminiBilling(StrEnum):
    UNPAID = "unpaid"
    PAID = "paid"


_PLACEHOLDER_SECRET_PREFIXES = ("change-me", "changeme", "minioadmin", "password")


class FileSecretsSource(PydanticBaseSettingsSource):
    """Reads ``<FIELD>_FILE`` env vars and returns the referenced file contents."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        path = os.environ.get(f"{field_name.upper()}_FILE")
        if not path:
            return None, field_name, False
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError as exc:  # pragma: no cover - exercised via config error test
            raise ValueError(f"{field_name.upper()}_FILE: cannot read {path!r}: {exc}") from exc
        return value, field_name, False

    def __call__(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for name, field in self.settings_cls.model_fields.items():
            value, key, _ = self.get_field_value(field, name)
            if value is not None:
                data[key] = value
        return data


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", case_sensitive=False, frozen=True)

    # --- core -----------------------------------------------------------------
    app_env: AppEnv = AppEnv.DEVELOPMENT
    service_name: str = "async-pdf-processor"
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"
    redis_url: str = "redis://redis:6379/0"
    redis_username: str | None = None
    redis_password: SecretStr | None = None
    redis_pool_size: int = Field(default=50, ge=2)
    redis_pool_timeout_seconds: float = Field(default=2.0, gt=0)
    key_prefix: str = ""
    result_ttl_seconds: int = Field(default=86_400, ge=60)
    otel_exporter_otlp_endpoint: str | None = None
    metrics_port: int = 9100

    # --- api ------------------------------------------------------------------
    api_workers: int = Field(default=2, ge=1)
    api_port: int = 8000
    auth_disabled: bool = False
    api_keys_file: Path = Path("/run/secrets/api_keys")
    api_keys_reload_seconds: int = Field(default=30, ge=1)
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:8080"]
    )
    max_file_size_mb: int = Field(default=20, ge=1)
    max_files_per_request: int = Field(default=10, ge=1)
    max_request_mb: int = Field(default=100, ge=1)
    api_uploads_per_minute: int = Field(default=30, ge=1)
    max_lane_backlog: int = Field(default=1000, ge=1)
    idempotency_ttl_seconds: int = Field(default=86_400, ge=60)
    sse_max_connections: int = Field(default=200, ge=1)
    sse_ping_seconds: int = Field(default=15, ge=1)
    storage_threadpool_size: int = Field(default=16, ge=1)

    # --- storage --------------------------------------------------------------
    storage_backend: StorageBackend = StorageBackend.S3
    s3_endpoint_url: str | None = "http://storage:8333"
    s3_bucket: str = "documents"
    s3_region: str = "us-east-1"
    s3_access_key: SecretStr | None = None
    s3_secret_key: SecretStr | None = None
    s3_sse: str | None = None
    upload_retention_seconds: int = Field(default=86_400, ge=60)
    upload_lifecycle_backstop_days: int = Field(default=2, ge=1)
    local_storage_dir: Path = Path("/data/uploads")

    # --- pipeline / worker ----------------------------------------------------
    worker_lanes: Annotated[list[Lane], NoDecode] = Field(default_factory=lambda: list(Lane))
    lane_concurrency_parse_pypdf: int = Field(default=4, ge=1)
    lane_concurrency_parse_gemini: int = Field(default=2, ge=1)
    lane_concurrency_summarize: int = Field(default=2, ge=1)
    lane_deadline_parse_pypdf: int = Field(default=300, ge=1)
    lane_deadline_parse_gemini: int = Field(default=1800, ge=1)
    lane_deadline_summarize: int = Field(default=900, ge=1)
    stream_maxlen: int = Field(default=100_000, ge=1000)
    max_deliveries: int = Field(default=3, ge=1)
    lease_ttl_ms: int = Field(default=30_000, ge=1000)
    heartbeat_interval_seconds: int = Field(default=10, ge=1)
    claim_idle_ms: int = Field(default=60_000, ge=1000)
    reclaim_interval_seconds: int = Field(default=30, ge=1)
    stuck_after_seconds: int = Field(default=1800, ge=1)
    reconcile_interval_seconds: int = Field(default=60, ge=1)
    sweep_interval_seconds: int = Field(default=300, ge=1)
    consumer_cleanup_idle_seconds: int = Field(default=86_400, ge=1)
    leader_ttl_ms: int = Field(default=30_000, ge=1000)
    shutdown_grace_seconds: int = Field(default=30, ge=1)
    max_pages: int = Field(default=300, ge=1)
    max_result_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)

    # --- sandbox --------------------------------------------------------------
    sandbox_workers: int = Field(default=2, ge=1)
    sandbox_max_tasks: int = Field(default=20, ge=1)
    sandbox_timeout_seconds: int = Field(default=120, ge=1)
    sandbox_memory_mb: int = Field(default=768, ge=64)
    sandbox_kills_before_fail: int = Field(default=2, ge=1)

    # --- llm ------------------------------------------------------------------
    gemini_backend: GeminiBackend = GeminiBackend.AI_STUDIO
    gemini_api_key: SecretStr | None = None
    gemini_billing: GeminiBilling = GeminiBilling.UNPAID
    vertex_project: str | None = None
    vertex_location: str = "europe-west4"
    gemini_model: str = "gemini-3.5-flash-lite"  # ADR-0012
    gemini_rpm: int = Field(default=10, ge=1)
    gemini_tpm: int = Field(default=200_000, ge=1)
    gemini_rpd: int = Field(default=500, ge=0)
    gemini_tokens_per_pdf_page: int = Field(default=600, ge=1)
    gemini_pages_per_chunk: int = Field(default=10, ge=1)
    gemini_max_inline_bytes: int = Field(default=15_000_000, ge=1)
    gemini_chunk_concurrency: int = Field(default=2, ge=1)
    gemini_output_tokens_per_page: int = Field(default=2048, ge=256)
    gemini_timeout_seconds: int = Field(default=120, ge=1)
    llm_max_retries: int = Field(default=4, ge=0)
    cb_failure_threshold: int = Field(default=5, ge=1)
    cb_open_seconds: int = Field(default=60, ge=1)
    summary_single_pass_max_tokens: int = Field(default=100_000, ge=1000)
    summary_map_chunk_tokens: int = Field(default=50_000, ge=1000)
    summary_max_output_tokens: int = Field(default=2048, ge=128)
    gemini_thinking_level: str = Field(default="minimal", pattern="^(minimal|low|medium|high)$")
    llm_max_wait_seconds: int = Field(default=60, ge=1)
    llm_allow_unpaid_in_production: bool = False

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Precedence (highest first): explicit init kwargs, *_FILE secrets, env vars.
        return (init_settings, FileSecretsSource(settings_cls), env_settings)

    @field_validator("cors_origins", "worker_lanes", mode="before")
    @classmethod
    def _split_csv(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                return json.loads(stripped)
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return value

    # --- derived ----------------------------------------------------------------
    @property
    def is_production(self) -> bool:
        return self.app_env is AppEnv.PRODUCTION

    @property
    def llm_configured(self) -> bool:
        if self.gemini_backend is GeminiBackend.VERTEX:
            return bool(self.vertex_project)
        return self.gemini_api_key is not None and bool(self.gemini_api_key.get_secret_value())

    @property
    def gemini_parser_available(self) -> bool:
        """The Gemini parse lane needs an LLM *and* its handler (M6). Until then uploads
        with parser=gemini are refused instead of waiting forever in the stream."""
        return self.llm_configured and GEMINI_PARSE_LANE_IMPLEMENTED

    @property
    def llm_unpaid(self) -> bool:
        return (
            self.gemini_backend is GeminiBackend.AI_STUDIO
            and self.gemini_billing is GeminiBilling.UNPAID
        )

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @property
    def max_request_bytes(self) -> int:
        return self.max_request_mb * 1024 * 1024

    # --- validation -------------------------------------------------------------
    @model_validator(mode="after")
    def _check_invariants(self) -> Settings:
        problems: list[str] = []

        # Lease timing invariant (ADR-0006), enforced in every environment.
        lease_s = self.lease_ttl_ms / 1000
        if not self.heartbeat_interval_seconds < lease_s / 2:
            problems.append("HEARTBEAT_INTERVAL_SECONDS must be < LEASE_TTL_MS/2")
        if not self.lease_ttl_ms < self.claim_idle_ms:
            problems.append("LEASE_TTL_MS must be < CLAIM_IDLE_MS")
        if not self.heartbeat_interval_seconds < self.leader_ttl_ms / 2000:
            problems.append("HEARTBEAT_INTERVAL_SECONDS must be < LEADER_TTL_MS/2")
        if self.max_request_mb < self.max_file_size_mb:
            problems.append("MAX_REQUEST_MB must be >= MAX_FILE_SIZE_MB")
        if self.upload_lifecycle_backstop_days * 86_400 <= self.upload_retention_seconds:
            problems.append("UPLOAD_LIFECYCLE_BACKSTOP_DAYS must exceed UPLOAD_RETENTION_SECONDS")
        if self.storage_backend is StorageBackend.S3 and not (
            self.s3_access_key and self.s3_secret_key
        ):
            problems.append("S3_ACCESS_KEY and S3_SECRET_KEY are required for STORAGE_BACKEND=s3")

        if self.is_production:
            problems.extend(self._production_problems())

        if problems:
            raise ValueError("Invalid configuration: " + "; ".join(problems))
        return self

    def _production_problems(self) -> list[str]:
        problems: list[str] = []
        if self.auth_disabled:
            problems.append("AUTH_DISABLED is not allowed in production")
        if self.storage_backend is StorageBackend.LOCAL:
            problems.append("STORAGE_BACKEND=local is not allowed in production")
        if self.log_format != "json":
            problems.append("LOG_FORMAT must be json in production")
        if any(origin.strip() == "*" for origin in self.cors_origins):
            problems.append("CORS_ORIGINS must not contain '*' in production")
        for name in ("s3_access_key", "s3_secret_key", "redis_password"):
            secret: SecretStr | None = getattr(self, name)
            if secret is not None and _is_placeholder(secret.get_secret_value()):
                problems.append(f"{name.upper()} uses a placeholder value")
        if self.llm_configured and self.llm_unpaid and not self.llm_allow_unpaid_in_production:
            problems.append(
                "Gemini unpaid tier in production requires GEMINI_BILLING=paid, "
                "GEMINI_BACKEND=vertex, or LLM_ALLOW_UNPAID_IN_PRODUCTION=true (ADR-0010)"
            )
        return problems


def _is_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return not lowered or lowered.startswith(_PLACEHOLDER_SECRET_PREFIXES)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
