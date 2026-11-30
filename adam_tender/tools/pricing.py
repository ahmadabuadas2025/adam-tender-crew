"""PricingCalculatorTool: the ONLY source of numbers in a bid (BUILD_SPEC 7.3).

Deterministic Python. Agents may not invent or change numbers.
Missing T-TECKS cost -> line status NEEDS_TTECKS_QUOTE and the quote is incomplete.
"""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Literal

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from .. import settings
from ..schemas import PriceLine, PriceQuote
from ._base import logged_call, to_text

PRICE_LIST = settings.KNOWLEDGE / "ttecks_price_list.csv"


def _r(x: float) -> float:
    return round(x + 0.0, 2)


def load_price_list(path: Path | None = None) -> dict[str, dict]:
    path = path or PRICE_LIST
    rows: dict[str, dict] = {}
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            cost = (row.get("ttecks_unit_cost_usd") or "").strip()
            row["ttecks_unit_cost_usd"] = float(cost) if cost else None
            rows.setdefault(row["product_id"], row)  # first variant wins
    return rows


def calculate_quote(
    lines: list[dict],
    training_days: int = 0,
    trips: int = 0,
    route: str = "SAUDI_PARTNER",
    margin_override: float | None = None,
    bid_bond_percent: float | None = None,
    tender_ref: str | None = None,
    price_list_path: Path | None = None,
    rules: dict | None = None,
) -> dict[str, Any]:
    """Run the formula. lines = [{product_id, qty, description?}]. Returns quote + full breakdown."""
    rules = rules or settings.pricing_rules()
    prices = load_price_list(price_list_path)
    pct = lambda v: float(v) / 100.0  # noqa: E731

    fx = float(rules["fx"]["usd_to_sar"])
    lg, cert, svc = rules["logistics"], rules["certification"], rules["services"]
    fin, com, tax = rules["finance"], rules["commercial"], rules["tax"]

    margin_pct = float(margin_override) if margin_override is not None else float(com["adam_target_margin_percent"])
    commission_pct = float(com["partner_commission_percent"]) if route == "SAUDI_PARTNER" else 0.0
    bid_bond_pct = float(bid_bond_percent) if bid_bond_percent is not None else float(fin["bid_bond_percent_default"])
    if margin_pct + commission_pct >= 100:
        raise ValueError("margin + commission must be below 100%")

    uplift_logistics = pct(lg["freight_percent_of_cost"]) + pct(lg["insurance_percent"]) + pct(lg["customs_duty_percent"])
    uplift_direct = (pct(svc["installation_percent"]) + pct(svc["warranty_reserve_percent"])
                     + pct(com["contingency_percent"]) + pct(fin["payment_delay_cost_percent"]))
    finance_factor = (bid_bond_pct / 100 + pct(fin["performance_bond_percent"])) * pct(fin["bank_guarantee_fee_percent_per_year"])
    divisor = 1 - margin_pct / 100 - commission_pct / 100
    fixed_per_shipment = float(lg["clearance_fixed_sar"]) + float(cert["saber_per_product_type_sar"])

    out_lines: list[PriceLine] = []
    breakdown: list[dict] = []
    missing: list[str] = []
    sum_base_cost = 0.0
    for item in lines:
        pid = item["product_id"]
        qty = int(item.get("qty") or item.get("quantity") or 0)
        desc = item.get("description") or pid
        if qty <= 0:
            raise ValueError(f"quantity must be positive for {pid}")
        cost_usd = (prices.get(pid) or {}).get("ttecks_unit_cost_usd")
        if cost_usd is None:
            missing.append(f"{pid}: no T-TECKS unit cost in the price list")
            out_lines.append(PriceLine(ttecks_product_id=pid, description=desc, quantity=qty,
                                       status="NEEDS_TTECKS_QUOTE"))
            breakdown.append({"product_id": pid, "status": "NEEDS_TTECKS_QUOTE"})
            continue
        cost_sar = cost_usd * fx
        landed = cost_sar * (1 + uplift_logistics) + fixed_per_shipment / qty
        direct = landed * (1 + uplift_direct)
        finance = direct * finance_factor
        base = direct + finance
        unit_price = _r(base / divisor)
        line_total = _r(unit_price * qty)
        sum_base_cost += base * qty
        out_lines.append(PriceLine(ttecks_product_id=pid, description=desc, quantity=qty,
                                   ttecks_unit_cost_usd=_r(cost_usd), landed_unit_cost_sar=_r(landed),
                                   unit_price_sar_ex_vat=unit_price, line_total_sar_ex_vat=line_total,
                                   status="priced"))
        breakdown.append({"product_id": pid, "qty": qty, "cost_sar": _r(cost_sar), "landed_unit_sar": _r(landed),
                          "direct_unit_sar": _r(direct), "finance_unit_sar": _r(finance),
                          "base_unit_sar": _r(base), "unit_price_ex_vat": unit_price, "line_total": line_total})

    if not out_lines:
        missing.append("No matched T-TECKS product to price")
    services = _r(training_days * float(svc["training_per_day_sar"]) + trips * float(svc["travel_per_trip_sar"]))
    complete = not missing
    assumptions = [
        f"USD/SAR {fx}; freight {lg['freight_percent_of_cost']}%, insurance {lg['insurance_percent']}%, customs duty {lg['customs_duty_percent']}% (GAFTA origin assumed [VERIFY])",
        f"Clearance {lg['clearance_fixed_sar']} SAR + SABER {cert['saber_per_product_type_sar']} SAR spread over each line's quantity",
        f"Installation {svc['installation_percent']}%, warranty reserve {svc['warranty_reserve_percent']}%, contingency {com['contingency_percent']}%, payment delay {fin['payment_delay_cost_percent']}%",
        f"Bid bond {bid_bond_pct}% + performance bond {fin['performance_bond_percent']}% at {fin['bank_guarantee_fee_percent_per_year']}% bank fee",
        f"ADAM margin {margin_pct}% of selling price{' (override)' if margin_override is not None else ''}; partner commission {commission_pct}% (route {route})",
        f"Services: {training_days} training day(s) x {svc['training_per_day_sar']} SAR + {trips} trip(s) x {svc['travel_per_trip_sar']} SAR, passed through at cost",
    ]
    q = PriceQuote(tender_ref=tender_ref, lines=out_lines, services_sar=services, assumptions=assumptions,
                   missing_costs=missing, complete=complete)
    flags: list[str] = []
    if complete:
        lines_total = _r(sum(l.line_total_sar_ex_vat for l in out_lines))
        subtotal = _r(lines_total + services)
        vat = _r(subtotal * pct(tax["ksa_vat_percent"]))
        total = _r(subtotal + vat)
        commission = _r(lines_total * commission_pct / 100)
        margin = _r(subtotal - sum_base_cost - services - commission)
        q.subtotal_sar_ex_vat, q.vat_sar, q.total_sar_inc_vat = subtotal, vat, total
        q.partner_commission_sar = commission
        q.adam_gross_margin_sar = margin
        q.adam_gross_margin_percent = _r(margin / subtotal * 100) if subtotal else 0.0
        q.bid_bond_amount_sar = _r(total * bid_bond_pct / 100)
        if q.adam_gross_margin_percent < float(com["adam_min_margin_percent"]):
            flags.append(f"Margin {q.adam_gross_margin_percent}% is under the {com['adam_min_margin_percent']}% minimum")
    else:
        priced = [l.line_total_sar_ex_vat for l in out_lines if l.line_total_sar_ex_vat is not None]
        flags.append(f"Incomplete: {len(missing)} line(s) need a T-TECKS quote. Priced lines so far total {_r(sum(priced))} SAR ex VAT.")
    return {"quote": q, "breakdown": breakdown, "flags": flags}


class PricingLineIn(BaseModel):
    product_id: str = Field(..., description="T-TECKS product id from the fit report")
    qty: int = Field(..., description="Quantity requested")
    description: str = Field("", description="Short description of the line")


class PricingInput(BaseModel):
    lines: list[PricingLineIn] = Field(..., description="One entry per matched line")
    training_days: int = Field(0, description="Training days required by the tender")
    trips: int = Field(0, description="Number of T-TECKS engineer trips from Amman")
    route: Literal["ADAM_DIRECT", "SAUDI_PARTNER", "ADAM_KSA_ENTITY", "NOT_ELIGIBLE"] = "SAUDI_PARTNER"
    margin_override: float | None = Field(None, description="Optional ADAM margin % set by a human")
    bid_bond_percent: float | None = Field(None, description="Bid bond % from the tender, if stated")
    tender_ref: str | None = None


class PricingCalculatorTool(BaseTool):
    name: str = "pricing_calculator"
    description: str = ("Deterministic bid pricing. The ONLY allowed source of prices. Give it the matched "
                        "product ids and quantities; it returns the full PriceQuote and per-line breakdown.")
    args_schema: type[BaseModel] = PricingInput
    price_list_path: Path | None = None

    def _run(self, **kwargs: Any) -> str:
        kwargs["lines"] = [l.model_dump() if isinstance(l, BaseModel) else dict(l) for l in kwargs.get("lines") or []]
        result = logged_call(self.name, calculate_quote, price_list_path=self.price_list_path, **kwargs)
        from .. import events
        run = events.current()
        if run is not None:
            run.last_quote = result  # the crew packages these exact numbers, not the LLM's copy
        return to_text({"quote": result["quote"].model_dump(), "breakdown": result["breakdown"], "flags": result["flags"]})
