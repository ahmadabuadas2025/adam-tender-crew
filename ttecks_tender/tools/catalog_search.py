"""CatalogSearchTool: fuzzy search over the T-TECKS catalog (name + keywords + description)."""
from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

from crewai.tools import BaseTool
from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from .. import settings
from ._base import logged_call, to_text

STOPWORDS = {"the", "a", "an", "of", "for", "and", "or", "with", "to", "in", "on", "set", "system", "unit",
             "equivalent", "including", "include", "x", "pcs", "nos", "kit", "lab", "laboratory", "training", "trainer"}
# "trainer"/"lab" appear in almost every product name, so they carry no signal.


@lru_cache(maxsize=1)
def load_catalog() -> list[dict]:
    with open(settings.KNOWLEDGE / "ttecks_catalog.json", encoding="utf-8") as f:
        return json.load(f)["products"]


def get_product(product_id: str) -> dict | None:
    return next((p for p in load_catalog() if p["id"].lower() == (product_id or "").lower()), None)


def _tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", (text or "").lower())]


def _split(tokens: list[str]) -> set[str]:
    out = set()
    for t in tokens:
        out.add(t)
        out.update(p for p in t.split("-") if p)
    return out


def _hit(token: str, vocab: set[str]) -> bool:
    if token in vocab:
        return True
    if len(token) < 4:
        return False
    return any(len(v) >= 4 and fuzz.ratio(token, v) >= 88 for v in vocab)


# Common abbreviations in tender wording -> the words used in product names.
SYNONYMS = {
    "pv": ["photovoltaics", "photovoltaic", "solar"],
    "ev": ["electric", "vehicle"],
    "hv": ["high", "voltage"],
    "plc": ["programmable", "logic", "controller"],
    "vfd": ["inverter", "variable", "frequency", "drive"],
    "iot": ["internet", "things"],
    "hev": ["hybrid", "vehicle"],
    "hmi": ["hmi"],
}


def score_product(query: str, p: dict) -> int:
    q = [t for t in _split(_tokens(query)) if t not in STOPWORDS and not t.isdigit()]
    if not q:
        return 0
    name_v = _split(_tokens(p["name"])) | _split(_tokens(p["id"]))
    kw_v = _split(_tokens(" ".join(p.get("keywords") or [])))
    desc_v = _split(_tokens(p.get("description") or ""))
    expanded = set(q)
    for t in q:
        expanded.update(SYNONYMS.get(t, []))

    # recall: how much of the request the product covers
    pts, maxpts = 0.0, 0.0
    for t in q:
        maxpts += 3
        alts = [t] + SYNONYMS.get(t, [])
        if any(_hit(a, name_v) for a in alts):
            pts += 3
        elif any(_hit(a, kw_v) for a in alts):
            pts += 2.4
        elif _hit(t, desc_v):
            pts += 1
    token_score = 100 * pts / maxpts

    # precision: how much of the product name the request asks for (punishes "hybrid", "wind" extras)
    name_tokens = [t for t in _split(_tokens(p["name"])) if t not in STOPWORDS and not t.isdigit()]
    name_tokens = [t for t in name_tokens if "-" not in t]
    precision = (sum(1 for t in name_tokens if _hit(t, expanded)) / len(name_tokens)) if name_tokens else 0.0

    ql = " " + " ".join(_tokens(query)).replace("-", " ") + " "
    phrase_bonus = sum(5 for k in (p.get("keywords") or []) if " " in k and f" {k.replace('-', ' ')} " in ql)
    return int(max(0, min(100, round(0.7 * token_score + 0.3 * 100 * precision + phrase_bonus))))


def search_catalog(query: str, category: str | None = None, top_k: int = 5) -> list[dict]:
    results = []
    for p in load_catalog():
        if category and p["category"].lower() != category.lower():
            continue
        s = score_product(query, p)
        if s > 0:
            results.append({"id": p["id"], "name": p["name"], "category": p["category"], "score": s,
                            "description": p.get("description"), "supply_voltage": p.get("supply_voltage"),
                            "ksa_power_ok": p.get("ksa_power_ok"), "customizable": p.get("customizable"),
                            "ksa_fit": p.get("ksa_fit"), "notes": p.get("notes")})
    results.sort(key=lambda r: (-r["score"], r["name"]))
    return results[: max(1, int(top_k))]


class CatalogSearchInput(BaseModel):
    query: str = Field(..., description="Requested item wording, e.g. 'PLC trainer Siemens S7-1200 with HMI'")
    category: str | None = Field(None, description="Optional exact T-TECKS category name")
    top_k: int = Field(5, description="How many products to return")


class CatalogSearchTool(BaseTool):
    name: str = "catalog_search"
    description: str = "Search the T-TECKS product catalog. Returns ranked products with a 0-100 match score."
    args_schema: type[BaseModel] = CatalogSearchInput

    def _run(self, **kwargs: Any) -> str:
        return to_text(logged_call(self.name, search_catalog, **kwargs))
