"""Versioned prompt files live in /prompts as <name>.<version>.md."""

from __future__ import annotations

import os
from functools import cache

from trustdesk.config import PROMPTS_DIR

# The active version of each prompt. Bump here (or via env PROMPT_<NAME>=v2) to switch.
ACTIVE = {
    "agent_system": "v2",
    "confirm_classifier": "v1",
    "shopper": "v1",
    "baseline_system": "v1",
    "case_generator": "v1",
}


def version(name: str) -> str:
    return os.getenv(f"PROMPT_{name.upper()}") or ACTIVE[name]  # blank in .env means "default"


@cache
def _read(name: str, ver: str) -> str:
    return (PROMPTS_DIR / f"{name}.{ver}.md").read_text(encoding="utf-8")


def load(prompt_name: str, /, **values: str) -> str:
    text = _read(prompt_name, version(prompt_name))
    return text.format(**values) if values else text


def prompt_id(name: str) -> str:
    return f"{name}.{version(name)}"
