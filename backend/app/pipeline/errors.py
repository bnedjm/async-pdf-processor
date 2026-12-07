"""Error classes of the processing pipeline (docs/05 §2, §10)."""

from __future__ import annotations


class PermanentError(Exception):
    """Retrying cannot help: fail the document, dead-letter the job, ack it."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class TransientError(Exception):
    """Retrying later may help: release the lease without acking (redelivered later)."""


class LeaseLostError(Exception):
    """Another owner (or a cancellation) holds the document now: stop quietly."""
