"""Fake Gemini ``models`` API returning real SDK types, so the client's response and
error mapping run exactly as against the provider."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from google.genai import errors as genai_errors
from google.genai import types

from app.config import Settings
from app.infra.redis.keys import Keys
from app.infra.redis.scripts import ScriptRegistry
from app.llm.circuit import CircuitBreaker
from app.llm.client import GeminiClient
from app.llm.quota import LlmQuota


def response(
    text: str = "A summary.",
    *,
    finish: types.FinishReason = types.FinishReason.STOP,
    input_tokens: int = 100,
    output_tokens: int = 20,
    block_reason: types.BlockedReason | None = None,
) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[]
        if block_reason
        else [
            types.Candidate(
                content=types.Content(role="model", parts=[types.Part(text=text)] if text else []),
                finish_reason=finish,
            )
        ],
        prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason=block_reason)
        if block_reason
        else None,
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=input_tokens, candidates_token_count=output_tokens
        ),
    )


def api_error(
    code: int,
    status: str,
    *,
    retry_delay: str | None = None,
    quota_id: str | None = None,
) -> genai_errors.APIError:
    details: list[dict[str, Any]] = []
    if quota_id:
        details.append(
            {
                "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                "violations": [{"quotaMetric": "generate_content_requests", "quotaId": quota_id}],
            }
        )
    if retry_delay:
        details.append(
            {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay}
        )
    body = {
        "error": {"code": code, "message": f"fake {status}", "status": status, "details": details}
    }
    cls = genai_errors.ClientError if code < 500 else genai_errors.ServerError
    return cls(code, body)


Outcome = (
    types.GenerateContentResponse | BaseException | Callable[[str], types.GenerateContentResponse]
)


@dataclass
class FakeModels:
    """Plays ``outcomes`` in order; once exhausted, repeats ``default``. Callables get the
    prompt text and return a response (to answer based on the content)."""

    outcomes: list[Outcome] = field(default_factory=list)
    default: Outcome | None = None
    delay: float = 0.0
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def generate_content(
        self, *, model: str, contents: Any, config: types.GenerateContentConfig | None = None
    ) -> types.GenerateContentResponse:
        text = "\n".join(c if isinstance(c, str) else str(c) for c in contents)
        self.calls.append({"model": model, "text": text, "config": config})
        if self.delay:
            await asyncio.sleep(self.delay)
        outcome = self.outcomes.pop(0) if self.outcomes else self.default
        if outcome is None:
            outcome = response()
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            return outcome(text)
        return outcome


class RecordingSleep:
    """Replaces asyncio.sleep in the client: records delays, yields without waiting."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)
        await asyncio.sleep(0)


def make_client(
    settings: Settings,
    scripts: ScriptRegistry,
    models: FakeModels,
    *,
    sleep: RecordingSleep | None = None,
    caller: str = "test",
) -> GeminiClient:
    keys = Keys(settings.key_prefix)
    quota = LlmQuota(
        scripts, keys, rpm=settings.gemini_rpm, tpm=settings.gemini_tpm, rpd=settings.gemini_rpd
    )
    circuit = CircuitBreaker(
        scripts,
        keys,
        failure_threshold=settings.cb_failure_threshold,
        open_seconds=settings.cb_open_seconds,
        probe_ttl_seconds=settings.gemini_timeout_seconds + 30,
        caller=caller,
    )
    if sleep is None:
        return GeminiClient(settings, models, quota, circuit)
    return GeminiClient(settings, models, quota, circuit, sleep=sleep)
