"""Domain errors mapped to RFC 9457 Problem Details (docs/03-api-spec.md#errors).

Each error class carries a stable ``code`` (part of the public API), an HTTP status
and a human-readable title. Handlers in ``app.api.errors`` render them.
"""

from __future__ import annotations

from typing import Any, ClassVar


class AppError(Exception):
    status: ClassVar[int] = 500
    code: ClassVar[str] = "internal_error"
    title: ClassVar[str] = "Internal server error"

    def __init__(
        self,
        detail: str | None = None,
        *,
        errors: list[dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail or self.title)
        self.detail = detail or self.title
        self.errors = errors
        self.headers = headers or {}

    @classmethod
    def problem_type(cls) -> str:
        return "/problems/" + cls.code.replace("_", "-")


# 400 -----------------------------------------------------------------------------
class MalformedRequest(AppError):
    status, code, title = 400, "malformed_request", "Malformed request"


# 401 / 403 -------------------------------------------------------------------------
class Unauthenticated(AppError):
    status, code, title = 401, "unauthenticated", "Authentication required"

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(detail, headers={"WWW-Authenticate": 'Bearer realm="api"'})


class Forbidden(AppError):
    status, code, title = 403, "forbidden", "Forbidden"


# 404 / 405 -------------------------------------------------------------------------
class NotFound(AppError):
    status, code, title = 404, "not_found", "Not found"


class DocumentNotFound(NotFound):
    code, title = "document_not_found", "Document not found"


class BatchNotFound(NotFound):
    code, title = "batch_not_found", "Batch not found"


class DeadLetterNotFound(NotFound):
    code, title = "dead_letter_not_found", "Dead-letter entry not found"


class MethodNotAllowed(AppError):
    status, code, title = 405, "method_not_allowed", "Method not allowed"


# 409 ---------------------------------------------------------------------------------
class IdempotencyInProgress(AppError):
    status, code, title = 409, "idempotency_in_progress", "Request with this key is in progress"

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(detail, headers={"Retry-After": "1"})


class NotReady(AppError):
    status, code, title = 409, "not_ready", "Resource not ready"


class NotReplayable(AppError):
    status, code, title = 409, "not_replayable", "Dead-letter entry cannot be replayed"


# 413 / 415 ---------------------------------------------------------------------------
class RequestTooLarge(AppError):
    status, code, title = 413, "request_too_large", "Request body too large"


class FileTooLarge(AppError):
    status, code, title = 413, "file_too_large", "File too large"


class UnsupportedMediaType(AppError):
    status, code, title = 415, "unsupported_media_type", "Unsupported media type"


# 422 ---------------------------------------------------------------------------------
class ValidationFailed(AppError):
    status, code, title = 422, "validation_error", "Request validation failed"


class TooManyFiles(AppError):
    status, code, title = 422, "too_many_files", "Too many files"


class EmptyFile(AppError):
    status, code, title = 422, "empty_file", "Empty file"


class ParserUnavailable(AppError):
    status, code, title = 422, "parser_unavailable", "Parser unavailable"


class IdempotencyKeyMismatch(AppError):
    status, code, title = (
        422,
        "idempotency_key_mismatch",
        "Idempotency key reused with a different request",
    )


# 429 / 5xx ---------------------------------------------------------------------------
class RateLimited(AppError):
    status, code, title = 429, "rate_limited", "Too many requests"

    def __init__(self, retry_after_seconds: int, detail: str | None = None) -> None:
        super().__init__(detail, headers={"Retry-After": str(max(1, retry_after_seconds))})


class InternalError(AppError):
    status, code, title = 500, "internal_error", "Internal server error"


class Overloaded(AppError):
    status, code, title = 503, "overloaded", "Service overloaded"

    def __init__(self, retry_after_seconds: int = 5, detail: str | None = None) -> None:
        super().__init__(detail, headers={"Retry-After": str(max(1, retry_after_seconds))})


class ServiceUnavailable(AppError):
    status, code, title = 503, "service_unavailable", "Dependency unavailable"

    def __init__(self, detail: str | None = None, retry_after_seconds: int = 5) -> None:
        super().__init__(detail, headers={"Retry-After": str(max(1, retry_after_seconds))})


class SseCapacity(AppError):
    status, code, title = 503, "sse_capacity", "Too many live connections"

    def __init__(self, retry_after_seconds: int = 10) -> None:
        super().__init__(
            "Live-update capacity reached; fall back to polling.",
            headers={"Retry-After": str(retry_after_seconds)},
        )
