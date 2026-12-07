"""Domain models shared by the API and the worker.

M1 contains only what the foundations need; document/batch models arrive in M2.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class Scope(StrEnum):
    USER = "user"
    ADMIN = "admin"


class Principal(BaseModel):
    """An authenticated caller (ADR-0009). ``id`` owns batches and documents."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    scopes: frozenset[Scope] = frozenset({Scope.USER})

    def has(self, scope: Scope) -> bool:
        return scope in self.scopes
