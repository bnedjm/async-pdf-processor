"""Render every error as RFC 9457 Problem Details (docs/03-api-spec.md#errors)."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.domain.errors import (
    AppError,
    MalformedRequest,
    MethodNotAllowed,
    NotFound,
    ServiceUnavailable,
    ValidationFailed,
)
from app.observability.context import request_id

logger = logging.getLogger(__name__)

PROBLEM_JSON = "application/problem+json"


def problem_response(error: AppError, request: Request) -> JSONResponse:
    body: dict[str, Any] = {
        "type": error.problem_type(),
        "title": error.title,
        "status": error.status,
        "detail": error.detail,
        "instance": request.url.path,
        "code": error.code,
        "request_id": request_id(),
    }
    if error.errors:
        body["errors"] = error.errors
    return JSONResponse(
        body, status_code=error.status, headers=error.headers, media_type=PROBLEM_JSON
    )


async def _app_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, AppError)
    if exc.status >= 500:
        logger.error("request failed", extra={"code": exc.code, "detail": exc.detail})
    return problem_response(exc, request)


async def _validation_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    # Never echo submitted input back (it may be large or sensitive).
    errors = [
        {"loc": list(err.get("loc", ())), "msg": err.get("msg"), "type": err.get("type")}
        for err in exc.errors()
    ]
    return problem_response(ValidationFailed("Request validation failed.", errors=errors), request)


async def _http_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    error: AppError
    if exc.status_code == 404:
        error = NotFound("No such resource.")
    elif exc.status_code == 405:
        error = MethodNotAllowed()
    elif exc.status_code == 400:
        error = MalformedRequest(str(exc.detail))
    else:
        error = AppError(str(exc.detail))
        error.status = exc.status_code  # type: ignore[misc]
    if exc.headers:
        error.headers.update(exc.headers)
    return problem_response(error, request)


async def _redis_unavailable(request: Request, exc: Exception) -> JSONResponse:
    # Redis unreachable after the client's retries, or no pooled connection free within
    # REDIS_POOL_TIMEOUT_SECONDS: a transient condition the client should retry, not a bug.
    logger.warning("redis unavailable", extra={"error": type(exc).__name__})
    return problem_response(
        ServiceUnavailable("The data store is busy or unavailable; please retry.", 2), request
    )


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error)
    app.add_exception_handler(RedisConnectionError, _redis_unavailable)
    app.add_exception_handler(RedisTimeoutError, _redis_unavailable)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    # Unexpected exceptions are rendered by RequestContextMiddleware (keeps the request id).
