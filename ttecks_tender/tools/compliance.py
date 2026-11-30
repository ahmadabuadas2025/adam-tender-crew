"""ComplianceChecklistTool: returns the Saudi rules that apply to a tender."""
from __future__ import annotations

from typing import Any

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from .. import settings
from ._base import logged_call, to_text

SAUDI_ROUTES = {"SAUDI_PARTNER", "TTECKS_KSA_ENTITY"}


def _applies(cond: dict, buyer_type: str, on_etimad: bool, route: str, categories: set[str], product_ids: set[str]) -> bool:
    if not cond:
        return False
    if cond.get("always") or cond.get("electrical"):
        pass
    if "buyer_types" in cond and buyer_type not in cond["buyer_types"]:
        return False
    if "on_etimad" in cond and bool(cond["on_etimad"]) != bool(on_etimad):
        return False
    if "routes" in cond and route not in cond["routes"]:
        return False
    if cond.get("foreign_bidder") and route != "TTECKS_DIRECT":
        return False
    if cond.get("saudi_bidder") and route not in SAUDI_ROUTES:
        return False
    if "categories" in cond and not (categories & set(cond["categories"])):
        return False
    if "product_ids" in cond and not (product_ids & set(cond["product_ids"])):
        return False
    return True


def checklist(buyer_type: str, on_etimad: bool, bidder_route: str, item_categories: list[str] | None = None,
              product_ids: list[str] | None = None) -> list[dict]:
    rules = settings.load_yaml("ksa_compliance_rules.yaml")["rules"]
    cats, pids = set(item_categories or []), set(product_ids or [])
    out = []
    for r in rules:
        applies = _applies(r.get("applies_when") or {}, buyer_type, on_etimad, bidder_route, cats, pids)
        out.append({"rule_id": r["id"], "title": r["title"], "description": r["description"], "applies": applies,
                    "owner": r["owner"], "blocking": bool(r["blocking"]), "evidence_needed": r.get("evidence_needed"),
                    "verify": bool(r.get("verify")), "notes": r.get("notes"), "source": r.get("source")})
    return out


class ComplianceInput(BaseModel):
    buyer_type: str = Field(..., description="government | university | tvtc | school | private | other")
    on_etimad: bool = Field(..., description="Is the tender published on Etimad?")
    bidder_route: str = Field(..., description="TTECKS_DIRECT | SAUDI_PARTNER | TTECKS_KSA_ENTITY")
    item_categories: list[str] = Field(default_factory=list, description="T-TECKS categories of matched items")
    product_ids: list[str] = Field(default_factory=list, description="Matched T-TECKS product ids")


class ComplianceChecklistTool(BaseTool):
    name: str = "compliance_checklist"
    description: str = ("List the Saudi procurement rules (KSA-01..KSA-20) with whether each applies for a "
                        "given buyer type, Etimad status, bidder route and item categories.")
    args_schema: type[BaseModel] = ComplianceInput

    def _run(self, **kwargs: Any) -> str:
        return to_text(logged_call(self.name, checklist, **kwargs))
