"""LLM error classes (docs/05 §8.1, §10).

They extend the pipeline classes, so a lane that doesn't catch them gets the right
default behaviour: transient → lease released and the job redelivered later;
permanent → the document fails with the code.
"""

from __future__ import annotations

from app.pipeline.errors import PermanentError, TransientError


class LlmTransientError(TransientError):
    """The provider failed in a way that may succeed later (5xx, timeout, network)."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LlmRateLimitedError(LlmTransientError):
    """HTTP 429. ``daily`` is set when the exhausted quota is a per-day one."""

    def __init__(self, message: str, *, retry_after: float | None, daily: bool) -> None:
        super().__init__(message, retry_after=retry_after)
        self.daily = daily


class LlmConfigError(LlmTransientError):
    """401/403/404: a bad key, missing permission or unknown model. Not the document's
    fault, so it is not permanent for the document; it counts towards the circuit."""


class CircuitOpenError(TransientError):
    """The circuit is open for longer than a job should wait: release the job."""

    def __init__(self, wait_seconds: float, reason: str = "") -> None:
        super().__init__(f"LLM circuit open for {wait_seconds:.0f}s more ({reason})")
        self.wait_seconds = wait_seconds


class LlmBlockedError(PermanentError):
    """The model refused the content (SAFETY, PROHIBITED_CONTENT, ...)."""

    def __init__(self, reason: str) -> None:
        super().__init__("llm_blocked", f"content blocked by the model: {reason}")
        self.reason = reason


class LlmBadRequestError(PermanentError):
    """HTTP 400: the request itself is invalid; retrying the same input cannot help."""

    def __init__(self, message: str) -> None:
        super().__init__("llm_bad_request", message)
