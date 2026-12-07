"""Render every error as RFC 9457 Problem Details (docs/03-api-spec.md#errors)."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.domain.errors import (
    AppError,
    InternalError,
    MalformedRequest,
    MethodNotAllowed,
    NotFound,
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


async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("unhandled error")
    return problem_response(InternalError("Unexpected error; quote the request_id."), request)


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unhandled)
