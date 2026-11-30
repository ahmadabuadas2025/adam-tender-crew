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


# Every provider the crew can use. Free tiers have daily limits, so the crew walks this chain:
# when one provider runs out mid-run, the stage is retried on the next one.
PROVIDERS: dict[str, dict] = {
    "groq": {"key_env": "GROQ_API_KEY", "model_env": "GROQ_MODEL", "default_model": "openai/gpt-oss-120b",
             "prefix": "openai/", "base_url": "https://api.groq.com/openai/v1",
             "signup": "https://console.groq.com/keys", "max_tokens": 4000},
    "gemini": {"key_env": "GEMINI_API_KEY", "model_env": "GEMINI_MODEL", "default_model": "gemini-flash-lite-latest",
               "prefix": "openai/", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
               "signup": "https://aistudio.google.com/apikey"},
    "openrouter": {"key_env": "OPENROUTER_API_KEY", "model_env": "OPENROUTER_MODEL",
                   "default_model": "nvidia/nemotron-3-ultra-550b-a55b:free", "prefix": "openrouter/",
                   "base_url": "https://openrouter.ai/api/v1", "signup": "https://openrouter.ai/keys"},
    "cerebras": {"key_env": "CEREBRAS_API_KEY", "model_env": "CEREBRAS_MODEL", "default_model": "gpt-oss-120b",
                 "prefix": "cerebras/", "base_url": None, "signup": "https://cloud.cerebras.ai"},
    "anthropic": {"key_env": "ANTHROPIC_API_KEY", "model_env": "MODEL", "default_model": "claude-sonnet-5-5",
                  "prefix": "anthropic/", "base_url": None, "signup": "https://console.anthropic.com"},
    "ollama": {"key_env": None, "model_env": "OLLAMA_MODEL", "default_model": None, "prefix": "ollama/",
               "base_url": None, "signup": "https://ollama.com/download"},
}
DEFAULT_CHAIN = "groq,gemini,openrouter,cerebras,anthropic,ollama"


def _clean(value: str | None) -> str:
    v = (value or "").strip()
    return "" if v.startswith("#") or v.lower() in ("", "none", "your-key-here") else v


def llm_candidates(kind: str = "main") -> list[dict]:
    """Configured providers in fallback order (LLM_PROVIDERS, else LLM_PROVIDER first, else DEFAULT_CHAIN)."""
    order = os.getenv("LLM_PROVIDERS") or DEFAULT_CHAIN
    first = _clean(os.getenv("LLM_PROVIDER")).lower()
    names = [n.strip().lower() for n in order.split(",") if n.strip()]
    if first and first in names:
        names.remove(first)
        names.insert(0, first)
    out = []
    for name in names:
        p = PROVIDERS.get(name)
        if not p:
            continue
        key = _clean(os.getenv(p["key_env"])) if p["key_env"] else "ollama"
        model = _clean(os.getenv(p["model_env"])) or p["default_model"]
        if name == "anthropic" and kind == "scout" and _clean(os.getenv("SCOUT_MODEL")):
            model = _clean(os.getenv("SCOUT_MODEL"))
        if not key or not model:
            continue
        if name == "ollama" and not _clean(os.getenv("OLLAMA_MODEL")):
            continue  # local models only when the user names one
        model = model.split("/", 1)[1] if name == "anthropic" and model.startswith("anthropic/") else model
        cfg = {"provider": name, "model": p["prefix"] + model, "api_key": key, "max_tokens": p.get("max_tokens", 8000)}
        if p["base_url"]:
            cfg["base_url"] = p["base_url"]
        out.append(cfg)
    return out


def llm_settings(kind: str = "main") -> dict:
    """The first configured provider, or {} when no key is set."""
    c = llm_candidates(kind)
    return c[0] if c else {}
