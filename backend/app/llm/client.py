"""Gemini client (docs/05 §8.1).

Every call goes, in order, through:

1. the circuit breaker (fleet-wide; waits briefly, or raises ``CircuitOpenError``),
2. the shared quota (RPM, input TPM and RPD, atomically in Redis),
3. the provider call with a per-request timeout,
4. usage reconciliation (estimated vs reported input tokens),
5. error and ``finish_reason`` mapping, with retries that honour the provider's
   ``RetryInfo`` delay (otherwise exponential backoff with full jitter).

The data policy (ADR-0010) is enforced at startup (``Settings``), so a client only
exists when sending data to this backend is allowed.

The SDK's own retries stay off (its default): one retry policy, ours, owns the quota.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import random
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from google.genai import errors as genai_errors
from google.genai import types

from app.config import GeminiBackend, Settings
from app.llm.circuit import CircuitBreaker
from app.llm.errors import (
    CircuitOpenError,
    LlmBadRequestError,
    LlmBlockedError,
    LlmConfigError,
    LlmRateLimitedError,
    LlmTransientError,
)
from app.llm.quota import DailyQuotaExhaustedError, LlmQuota, seconds_until_pacific_midnight
from app.observability.metrics import (
    LLM_LATENCY,
    LLM_REQUESTS,
    LLM_TOKEN_ESTIMATE_ERROR,
    LLM_TOKENS,
)
from app.observability.tracing import span

logger = logging.getLogger(__name__)

PROVIDER = "gemini"
BLOCKED_FINISH = {
    types.FinishReason.SAFETY,
    types.FinishReason.PROHIBITED_CONTENT,
    types.FinishReason.BLOCKLIST,
    types.FinishReason.SPII,
    types.FinishReason.RECITATION,
    types.FinishReason.IMAGE_SAFETY,
    types.FinishReason.IMAGE_PROHIBITED_CONTENT,
    types.FinishReason.MODEL_ARMOR,
}
# The SDK sends through httpx or its fork httpx2 depending on version and transport, and
# only one of them may be installed at runtime: map whichever is present.
_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = ()
for _module in ("httpx", "httpx2"):
    with contextlib.suppress(ImportError):  # depends on the installed SDK
        _TRANSPORT_ERRORS = (*_TRANSPORT_ERRORS, importlib.import_module(_module).TransportError)
BACKOFF_BASE = 2.0
BACKOFF_CAP = 60.0


class ModelsApi(Protocol):
    """The slice of ``genai.Client().aio.models`` we use; fakes implement it in tests."""

    async def generate_content(
        self, *, model: str, contents: Any, config: types.GenerateContentConfig | None = None
    ) -> types.GenerateContentResponse: ...


@dataclass(frozen=True)
class LlmResult:
    text: str
    finish_reason: str
    input_tokens: int
    output_tokens: int
    truncated: bool


def _retry_delay(details: Any) -> float | None:
    """``google.rpc.RetryInfo.retryDelay`` ("37s", "1.5s") from an error body."""
    error = details.get("error", details) if isinstance(details, dict) else {}
    for item in error.get("details", []) if isinstance(error, dict) else []:
        if isinstance(item, dict) and str(item.get("@type", "")).endswith("RetryInfo"):
            match = re.fullmatch(r"([0-9.]+)s", str(item.get("retryDelay", "")))
            if match:
                return float(match.group(1))
    return None


def _is_daily(details: Any) -> bool:
    """A 429 for a per-day quota (QuotaFailure violation ids contain "PerDay")."""
    return "perday" in str(details).replace("_", "").lower()


def map_api_error(exc: genai_errors.APIError) -> Exception:
    code = exc.code or 0
    message = f"{code} {exc.status}: {exc.message}"
    if code == 429:
        return LlmRateLimitedError(
            message, retry_after=_retry_delay(exc.details), daily=_is_daily(exc.details)
        )
    if code in (401, 403, 404):
        return LlmConfigError(message)
    if code == 400:
        return LlmBadRequestError(message)
    if code == 408 or code >= 500:
        return LlmTransientError(message, retry_after=_retry_delay(exc.details))
    return LlmBadRequestError(message)


def map_response(response: types.GenerateContentResponse) -> LlmResult:
    usage = response.usage_metadata
    input_tokens = (usage.prompt_token_count or 0) if usage else 0
    output_tokens = (usage.candidates_token_count or 0) if usage else 0
    feedback = response.prompt_feedback
    if feedback is not None and feedback.block_reason is not None:
        raise LlmBlockedError(f"prompt {feedback.block_reason.value}")
    candidate = response.candidates[0] if response.candidates else None
    if candidate is None:
        raise LlmTransientError("response without candidates")
    reason = candidate.finish_reason
    if reason in BLOCKED_FINISH:
        assert reason is not None
        raise LlmBlockedError(reason.value)
    parts = candidate.content.parts if candidate.content and candidate.content.parts else []
    text = "".join(p.text for p in parts if p.text and not p.thought).strip()
    if not text:
        raise LlmTransientError(f"empty response (finish_reason={reason})")
    truncated = reason is types.FinishReason.MAX_TOKENS
    return LlmResult(
        text=text,
        finish_reason=reason.value if reason else "UNSPECIFIED",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        truncated=truncated,
    )


class GeminiClient:
    def __init__(
        self,
        settings: Settings,
        models: ModelsApi,
        quota: LlmQuota,
        circuit: CircuitBreaker,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        close: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.settings = settings
        self.models = models
        self.quota = quota
        self.circuit = circuit
        self.model = settings.gemini_model
        self._sleep = sleep
        self._close = close

    async def aclose(self) -> None:
        if self._close is not None:
            await self._close()

    def _config(
        self,
        system_instruction: str,
        max_output_tokens: int,
        response_json_schema: dict[str, Any] | None = None,
    ) -> types.GenerateContentConfig:
        # Temperature stays at the default: Google recommends 1.0 for Gemini 3 models
        # (lower values can cause looping). Thinking is constrained explicitly.
        structured: dict[str, Any] = (
            {"response_mime_type": "application/json", "response_json_schema": response_json_schema}
            if response_json_schema is not None
            else {}
        )
        return types.GenerateContentConfig(
            **structured,
            system_instruction=system_instruction,
            max_output_tokens=max_output_tokens,
            # No tools are passed; also silences the SDK's per-call "AFC is enabled" log.
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(
                thinking_level=types.ThinkingLevel(self.settings.gemini_thinking_level.upper())
            ),
        )

    async def _wait_for_circuit(self, request_id: str) -> None:
        waited = 0.0
        while True:
            check = await self.circuit.check(request_id)
            if check.allowed:
                return
            if waited + check.wait_seconds > self.settings.llm_max_wait_seconds:
                raise CircuitOpenError(check.wait_seconds, check.state.value)
            pause = min(check.wait_seconds, 5.0) + random.uniform(0, 0.5)  # noqa: S311
            await self._sleep(pause)
            waited += pause

    async def generate(
        self,
        *,
        contents: Sequence[str | types.Part],
        system_instruction: str,
        estimated_input_tokens: int,
        max_output_tokens: int,
        purpose: str,
        response_json_schema: dict[str, Any] | None = None,
    ) -> LlmResult:
        """One logical request, retried up to ``LLM_MAX_RETRIES`` times on transient
        failures. Raises LlmBlockedError / LlmBadRequestError (permanent) or a
        TransientError subclass once retries are exhausted."""
        attempts = self.settings.llm_max_retries + 1
        config = self._config(system_instruction, max_output_tokens, response_json_schema)
        # Retries of this request keep the half-open probe; other requests don't get it.
        request_id = f"{self.circuit.caller}:{secrets.token_hex(6)}"
        for attempt in range(1, attempts + 1):
            await self._wait_for_circuit(request_id)
            try:
                await self.quota.acquire(
                    estimated_input_tokens, max_wait=self.settings.llm_max_wait_seconds
                )
            except DailyQuotaExhaustedError as exc:
                wait = seconds_until_pacific_midnight()
                await self.circuit.open_for(wait, "daily quota exhausted (local count)")
                raise CircuitOpenError(wait, "daily quota") from exc
            except TimeoutError as exc:
                raise LlmTransientError(str(exc)) from exc

            started = time.monotonic()
            try:
                result = await self._call(contents, config)
            except (LlmBlockedError, LlmBadRequestError) as exc:
                # The provider is healthy; the input is the problem.
                await self.circuit.record_success()
                LLM_REQUESTS.labels(PROVIDER, purpose, exc.code).inc()
                raise
            except LlmTransientError as exc:
                LLM_LATENCY.labels(PROVIDER, purpose).observe(time.monotonic() - started)
                outcome = type(exc).__name__.removeprefix("Llm").removesuffix("Error").lower()
                LLM_REQUESTS.labels(PROVIDER, purpose, outcome).inc()
                await self._after_failure(exc, attempt, attempts)
                continue

            LLM_LATENCY.labels(PROVIDER, purpose).observe(time.monotonic() - started)
            LLM_REQUESTS.labels(PROVIDER, purpose, "ok").inc()
            await self.circuit.record_success()
            if result.input_tokens:
                await self.quota.reconcile(estimated_input_tokens, result.input_tokens)
                LLM_TOKEN_ESTIMATE_ERROR.labels(PROVIDER).observe(
                    result.input_tokens / max(1, estimated_input_tokens)
                )
            LLM_TOKENS.labels(PROVIDER, "input").inc(result.input_tokens)
            LLM_TOKENS.labels(PROVIDER, "output").inc(result.output_tokens)
            if result.truncated:
                logger.warning(
                    "LLM output truncated at max_output_tokens", extra={"purpose": purpose}
                )
            return result
        raise AssertionError("unreachable")  # pragma: no cover

    async def _call(
        self, contents: Sequence[str | types.Part], config: types.GenerateContentConfig
    ) -> LlmResult:
        try:
            with span(
                "llm.generate",
                attributes={"gen_ai.system": PROVIDER, "gen_ai.request.model": self.model},
            ):
                async with asyncio.timeout(self.settings.gemini_timeout_seconds):
                    response = await self.models.generate_content(
                        model=self.model, contents=list(contents), config=config
                    )
        except genai_errors.APIError as exc:
            raise map_api_error(exc) from exc
        except TimeoutError as exc:
            raise LlmTransientError("LLM request timed out") from exc
        except _TRANSPORT_ERRORS as exc:
            raise LlmTransientError(f"network error: {type(exc).__name__}") from exc
        return map_response(response)

    async def _after_failure(self, exc: LlmTransientError, attempt: int, attempts: int) -> None:
        """Decide between retrying in place, opening the circuit, or giving up."""
        if isinstance(exc, LlmRateLimitedError) and exc.daily:
            wait = seconds_until_pacific_midnight()
            await self.circuit.open_for(wait, "daily quota exhausted (provider 429)")
            raise CircuitOpenError(wait, "daily quota") from exc
        if exc.retry_after is not None and exc.retry_after > self.settings.llm_max_wait_seconds:
            await self.circuit.open_for(exc.retry_after, f"provider asked to wait: {exc}")
            raise CircuitOpenError(exc.retry_after, "provider retry delay") from exc
        if isinstance(exc, LlmConfigError):
            logger.error(
                "LLM configuration error (key, permission or model)", extra={"error": str(exc)}
            )
        check = await self.circuit.record_failure(str(exc)[:200])
        if attempt >= attempts:
            raise exc
        if exc.retry_after is not None:
            delay = exc.retry_after + random.uniform(0, 1)  # noqa: S311
        else:  # exponential backoff with full jitter
            delay = random.uniform(0, min(BACKOFF_CAP, BACKOFF_BASE * 2 ** (attempt - 1)))  # noqa: S311
        logger.warning(
            "LLM call failed; retrying",
            extra={
                "attempt": attempt,
                "delay_s": round(delay, 2),
                "error": str(exc)[:300],
                "circuit": check.state.value,
            },
        )
        await self._sleep(delay)


def build_gemini_client(
    settings: Settings, quota: LlmQuota, circuit: CircuitBreaker
) -> GeminiClient:
    """The real client, for AI Studio or Vertex AI (docs/06)."""
    from google import genai

    http_options = types.HttpOptions(timeout=settings.gemini_timeout_seconds * 1000)
    if settings.gemini_backend is GeminiBackend.VERTEX:
        client = genai.Client(
            vertexai=True,
            project=settings.vertex_project,
            location=settings.vertex_location,
            http_options=http_options,
        )
    else:
        assert settings.gemini_api_key is not None
        client = genai.Client(
            api_key=settings.gemini_api_key.get_secret_value(), http_options=http_options
        )
    return GeminiClient(settings, client.aio.models, quota, circuit, close=client.aio.aclose)
