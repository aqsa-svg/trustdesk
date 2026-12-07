"""Versioned prompt files live in /prompts as <name>.<version>.md."""

from __future__ import annotations

import os
from functools import cache

from trustdesk.config import PROMPTS_DIR

# The active version of each prompt. Bump here (or via env PROMPT_<NAME>=v2) to switch.
ACTIVE = {
    "agent_system": "v1",
    "confirm_classifier": "v1",
    "shopper": "v1",
    "baseline_system": "v1",
}


def version(name: str) -> str:
    return os.getenv(f"PROMPT_{name.upper()}", ACTIVE[name])


@cache
def _read(name: str, ver: str) -> str:
    return (PROMPTS_DIR / f"{name}.{ver}.md").read_text(encoding="utf-8")


def load(name: str, **values: str) -> str:
    text = _read(name, version(name))
    return text.format(**values) if values else text


def prompt_id(name: str) -> str:
    return f"{name}.{version(name)}"
