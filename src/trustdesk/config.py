"""Settings, read from environment variables (and `.env` when present)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
FIXTURES_DIR = ROOT / "fixtures"
PROMPTS_DIR = ROOT / "prompts"
BENCHMARK_DIR = ROOT / "benchmark"

load_dotenv(ROOT / ".env")


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    return float(raw) if raw else default


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    llm_provider: str
    agent_model: str
    shopper_provider: str
    shopper_model: str
    anthropic_api_key: str
    gemini_api_key: str
    database_path: Path
    owner_password: str
    session_secret: str
    github_repo_url: str
    rate_limit_per_hour: int
    daily_spend_cap_usd: float


def get_settings() -> Settings:
    provider = os.getenv("LLM_PROVIDER", "anthropic").strip().lower() or "anthropic"
    db = Path(os.getenv("DATABASE_PATH", "data/trustdesk.db"))
    if not db.is_absolute():
        db = ROOT / db
    return Settings(
        llm_provider=provider,
        agent_model=os.getenv("AGENT_MODEL", "").strip()
        or ("claude-sonnet-5-5" if provider == "anthropic" else "gemini-2.5-flash"),
        shopper_provider=os.getenv("SHOPPER_PROVIDER", "").strip().lower() or provider,
        shopper_model=os.getenv("SHOPPER_MODEL", "").strip()
        or ("claude-haiku-5-5" if provider == "anthropic" else "gemini-2.5-flash-lite"),
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
        gemini_api_key=(os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip(),
        database_path=db,
        owner_password=os.getenv("OWNER_PASSWORD", "change-me"),
        session_secret=os.getenv("SESSION_SECRET", "change-me-too"),
        github_repo_url=os.getenv("GITHUB_REPO_URL", "https://github.com/your-name/trustdesk"),
        rate_limit_per_hour=_int("RATE_LIMIT_PER_HOUR", 30),
        daily_spend_cap_usd=_float("DAILY_SPEND_CAP_USD", 2.0),
    )
