"""Versioned prompt files (docs/05 §9).

A prompt file has sections introduced by ``# <name>`` lines; ``# system`` is the system
instruction and the others are templates filled with ``str.format``. The file name is
the version: ``summary_v1.md`` → ``summary/v1``, which is stored with every result.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from importlib import resources

_SECTION = re.compile(r"^# (\w+)\s*$", re.MULTILINE)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


@dataclass(frozen=True)
class Prompt:
    version: str
    sections: dict[str, str]

    @property
    def system(self) -> str:
        return self.sections["system"]

    def render(self, section: str, **values: object) -> str:
        return self.sections[section].format(**values)


@cache
def load_prompt(name: str) -> Prompt:
    """``load_prompt("summary_v1")`` → Prompt(version="summary/v1", ...)."""
    source = resources.files(__package__).joinpath(f"{name}.md").read_text(encoding="utf-8")
    source = _COMMENT.sub("", source)
    parts = _SECTION.split(source)
    sections = {parts[i]: parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
    if "system" not in sections:
        raise ValueError(f"prompt {name} has no '# system' section")
    family, _, version = name.rpartition("_")
    return Prompt(version=f"{family}/{version}", sections=sections)
