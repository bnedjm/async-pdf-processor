"""Parser contract (docs/05 §7)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from app.domain.enums import ContentFormat, ParserType


class ParseFailure(Exception):  # noqa: N818 - public pipeline error codes, picklable
    """A permanent, classified parse error. Raised inside sandbox children, so it must
    pickle: all state lives in ``args``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message)

    @property
    def code(self) -> str:
        return str(self.args[0])

    @property
    def message(self) -> str:
        return str(self.args[1])


@dataclass(frozen=True, slots=True)
class ParseResult:
    pages: list[str]  # exactly one entry per physical page, in order
    warnings: list[str] = field(default_factory=list)


class Parser(Protocol):
    name: ParserType
    version: str
    content_format: ContentFormat

    async def parse(self, pdf: bytes) -> ParseResult: ...


def ranges_warning(label: str, pages: list[int]) -> str:
    return f"{label}:[{','.join(str(p) for p in pages)}]"
