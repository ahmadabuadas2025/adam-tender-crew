"""Paths and environment settings shared by every module."""
from __future__ import annotations

import os
from datetime import date
from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
# Unattended runs: no telemetry and no interactive "View trace?" prompt from CrewAI.
os.environ.setdefault("CREWAI_TELEMETRY_OPT_OUT", "true")
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")

KNOWLEDGE = ROOT / "knowledge"
TEMPLATES = KNOWLEDGE / "templates"
TENDERS = ROOT / "tenders"
INBOX = TENDERS / "inbox"
FOUND = TENDERS / "found"
SEEN_FILE = TENDERS / "seen.json"
OUTPUTS = ROOT / "outputs"
RUNS = OUTPUTS / "runs"
PENDING = OUTPUTS / "pending"
APPROVED = OUTPUTS / "approved"
REJECTED = OUTPUTS / "rejected"
APPROVALS_LOG = OUTPUTS / "approvals.jsonl"

SAMPLE_BANNER = "> **SAMPLE - NOT A REAL TENDER.** Built from fictional data and fake prices for testing."


def ensure_dirs() -> None:
    for p in (INBOX, FOUND, RUNS, PENDING, APPROVED, REJECTED):
        p.mkdir(parents=True, exist_ok=True)


def today() -> date:
    """Today's date. TENDER_TODAY=YYYY-MM-DD overrides it (used in tests)."""
    override = os.getenv("TENDER_TODAY")
    return date.fromisoformat(override) if override else date.today()


@lru_cache(maxsize=None)
def load_yaml(name: str) -> dict:
    with open(KNOWLEDGE / name, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def pricing_rules() -> dict:
    return load_yaml("pricing_rules.yaml")


def min_days_to_prepare() -> int:
    env = os.getenv("MIN_DAYS_TO_PREPARE")
    if env:
        return int(env)
    return int(pricing_rules()["scoring"]["min_days_to_prepare"])


def llm_settings(kind: str = "main") -> dict:
    """Which LLM to use. Returns {} when no key is configured.

    LLM_PROVIDER=openrouter uses OPENROUTER_API_KEY + OPENROUTER_MODEL.
    Otherwise Anthropic is used with ANTHROPIC_API_KEY + MODEL (SCOUT_MODEL for the scout).
    """
    provider = (os.getenv("LLM_PROVIDER") or "").strip().lower()
    if not provider:
        provider = "anthropic" if os.getenv("ANTHROPIC_API_KEY") else (
            "openrouter" if os.getenv("OPENROUTER_API_KEY") else "")
    if provider == "openrouter" and os.getenv("OPENROUTER_API_KEY"):
        model = os.getenv("OPENROUTER_MODEL", "meta-llama/llama-3.3-70b-instruct:free")
        return {
            "provider": "openrouter",
            "model": f"openrouter/{model}",
            "api_key": os.getenv("OPENROUTER_API_KEY"),
            "base_url": "https://openrouter.ai/api/v1",
        }
    if provider == "anthropic" and os.getenv("ANTHROPIC_API_KEY"):
        model = os.getenv("MODEL", "anthropic/claude-sonnet-5-5")
        if kind == "scout" and os.getenv("SCOUT_MODEL"):
            model = os.getenv("SCOUT_MODEL")
        return {"provider": "anthropic", "model": model, "api_key": os.getenv("ANTHROPIC_API_KEY")}
    return {}
