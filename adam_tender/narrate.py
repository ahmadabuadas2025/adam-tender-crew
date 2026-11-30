"""Short stamps and summaries for each agent's output, shared by the dry run, the crew and the dashboard."""
from __future__ import annotations

from .logic import money
from .schemas import (BuyerVerification, ComplianceReport, FitReport, GoNoGoMemo, PriceQuote, ProposalDraft,
                      Tender)


def describe(key: str, out) -> tuple[str, str, str]:
    """Return (stamp, summary, tone) where tone is ok | warn | stop."""
    if key == "scout" and isinstance(out, Tender):
        return (f"{len(out.requested_items)} line items",
                f"Captured {out.tender_ref or 'untitled tender'}: {out.title_en} ({out.buyer_name})", "ok")
    if key == "verifier" and isinstance(out, BuyerVerification):
        tone = {"proceed": "ok", "proceed_with_caution": "warn", "stop": "stop"}[out.recommendation]
        return out.trust_level.capitalize(), f"Trust {out.trust_level}; recommendation {out.recommendation}", tone
    if key == "matcher" and isinstance(out, FitReport):
        c = lambda lvl: sum(l.match_level == lvl for l in out.lines)  # noqa: E731
        return (f"{out.coverage_percent:.0f}% covered",
                f"Fit {out.overall_fit}: {c('full')} full, {c('partial')} partial, {c('none')} none",
                "ok" if out.overall_fit == "strong" else "warn" if out.overall_fit == "moderate" else "stop")
    if key == "compliance" and isinstance(out, ComplianceReport):
        applies = sum(r.applies for r in out.requirements)
        return (out.bidder_route.replace("_", " ").title(),
                f"Route {out.bidder_route}; {applies} requirements apply, {len(out.blocking_issues)} blocking",
                "stop" if out.bidder_route == "NOT_ELIGIBLE" else "warn" if out.blocking_issues else "ok")
    if key == "pricing" and isinstance(out, PriceQuote):
        if out.complete:
            return (f"SAR {money(out.total_sar_inc_vat)}",
                    f"Total {money(out.total_sar_inc_vat)} SAR inc VAT, margin {out.adam_gross_margin_percent}%", "ok")
        return "Needs T-TECKS quote", f"{len(out.missing_costs)} line(s) need a T-TECKS quote", "warn"
    if key == "writer" and isinstance(out, ProposalDraft):
        return (f"{len(out.placeholders)} placeholders",
                f"Drafted 5 documents; {len(out.placeholders)} placeholders left for a person",
                "warn" if out.placeholders else "ok")
    if key == "manager" and isinstance(out, GoNoGoMemo):
        tone = {"GO": "ok", "GO_WITH_CONDITIONS": "warn", "NO_GO": "stop"}[out.recommendation]
        return (out.recommendation.replace("_", " ").capitalize(),
                f"{out.recommendation} with score {out.score}/100", tone)
    return "Done", "Finished", "ok"
