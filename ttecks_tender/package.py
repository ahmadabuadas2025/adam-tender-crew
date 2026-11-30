"""Writes bid packages to outputs/pending/ (or outputs/rejected/ for stopped tenders)."""
from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from . import settings
from .logic import PLACEHOLDER_RE
from .schemas import (BuyerVerification, ComplianceReport, FitReport, GoNoGoMemo, PriceQuote, ProposalDraft,
                      Tender)

PACKAGE_FILES = ["00_GO_NO_GO_MEMO.md", "01_cover_letter.md", "02_technical_proposal.md",
                 "03_financial_proposal.md", "04_compliance_matrix.md", "05_arabic_summary.md"]


def _dump(path: Path, obj: Any) -> None:
    data = json.loads(obj.model_dump_json()) if isinstance(obj, BaseModel) else obj
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _fresh(folder: Path) -> Path:
    if folder.exists():
        shutil.rmtree(folder)
    (folder / "data").mkdir(parents=True)
    return folder


def approval_md(pkg_id: str, memo: GoNoGoMemo, quote: PriceQuote, placeholders: list[str], tender: Tender,
                sample: bool) -> str:
    lines = [f"# Approval: {pkg_id}", "", "status: PENDING", ""]
    if sample:
        lines += [settings.SAMPLE_BANNER, ""]
    lines += [f"- Recommendation: **{memo.recommendation}** (score {memo.score}/100)",
              f"- Submission deadline: {tender.submission_deadline or 'unknown'}",
              f"- Quote complete: {'yes' if quote.complete else 'NO, T-TECKS quote needed'}", "",
              "## Before approving", ""]
    lines += [f"- [ ] {c}" for c in memo.conditions] or ["- [ ] No conditions"]
    lines += ["", f"## Open placeholders ({len(placeholders)})", ""]
    lines += [f"- [ ] `{p}`" for p in placeholders] or ["- None"]
    lines += ["", "## How to decide", "",
              f"    python -m ttecks_tender approve {pkg_id} --by \"Your name\" --note \"...\"",
              f"    python -m ttecks_tender reject  {pkg_id} --by \"Your name\" --reason \"...\"", "",
              "Approving does not submit anything. A person submits by hand."]
    return "\n".join(lines) + "\n"


def write_package(pkg_id: str, tender: Tender, verification: BuyerVerification, fit: FitReport,
                  compliance: ComplianceReport, quote: PriceQuote, proposal: ProposalDraft, memo: GoNoGoMemo,
                  memo_markdown: str, run_id: str, sample: bool = False) -> Path:
    folder = _fresh(settings.PENDING / pkg_id)
    texts = [memo_markdown, proposal.cover_letter_md, proposal.technical_proposal_md, proposal.financial_proposal_md,
             proposal.compliance_matrix_md, proposal.arabic_summary_md or "(No Arabic summary required.)\n"]
    for name, text in zip(PACKAGE_FILES, texts):
        (folder / name).write_text(text, encoding="utf-8")
    for name, obj in [("tender", tender), ("verification", verification), ("fit", fit), ("compliance", compliance),
                      ("quote", quote), ("memo", memo), ("proposal", proposal)]:
        _dump(folder / "data" / f"{name}.json", obj)
    placeholders = sorted(set(m for t in texts for m in PLACEHOLDER_RE.findall(t)))
    (folder / "APPROVAL.md").write_text(approval_md(pkg_id, memo, quote, placeholders, tender, sample), encoding="utf-8")
    _dump(folder / "data" / "meta.json", {
        "package_id": pkg_id, "status": "PENDING", "sample": sample, "run_id": run_id,
        "created": datetime.now(timezone.utc).isoformat(), "tender_ref": tender.tender_ref,
        "title": tender.title_en, "buyer": tender.buyer_name,
        "submission_deadline": tender.submission_deadline.isoformat() if tender.submission_deadline else None,
        "recommendation": memo.recommendation, "score": memo.score, "placeholders": len(placeholders),
        "quote_complete": quote.complete, "total_sar_inc_vat": quote.total_sar_inc_vat,
        "bidder_route": compliance.bidder_route,
    })
    return folder


def write_rejected(pkg_id: str, tender: Tender, verification: BuyerVerification, run_id: str,
                   sample: bool = False) -> Path:
    folder = _fresh(settings.REJECTED / pkg_id)
    _dump(folder / "data" / "tender.json", tender)
    _dump(folder / "data" / "verification.json", verification)
    body = [f"# Stopped by the verifier: {pkg_id}", ""]
    if sample:
        body += [settings.SAMPLE_BANNER, ""]
    body += [f"- Buyer: {tender.buyer_name}", f"- Tender: {tender.tender_ref} {tender.title_en}",
             f"- Trust level: **{verification.trust_level}**, recommendation **{verification.recommendation}**", "",
             "## Red flags", ""] + [f"- {f}" for f in verification.red_flags] + \
            ["", "Do not pay any fee or send any documents. Report the sender if this looks like fraud."]
    (folder / "REJECTED.md").write_text("\n".join(body) + "\n", encoding="utf-8")
    _dump(folder / "data" / "meta.json", {
        "package_id": pkg_id, "status": "REJECTED", "sample": sample, "run_id": run_id,
        "created": datetime.now(timezone.utc).isoformat(), "tender_ref": tender.tender_ref,
        "title": tender.title_en, "buyer": tender.buyer_name, "recommendation": "STOPPED",
        "reason": "; ".join(verification.red_flags),
        "submission_deadline": tender.submission_deadline.isoformat() if tender.submission_deadline else None,
    })
    return folder


def mark_seen(tender: Tender) -> None:
    if not tender.tender_ref:
        return
    data = json.loads(settings.SEEN_FILE.read_text(encoding="utf-8")) if settings.SEEN_FILE.exists() else {"seen": []}
    if tender.tender_ref not in data["seen"]:
        data["seen"].append(tender.tender_ref)
        settings.SEEN_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def seen_refs() -> set[str]:
    if not settings.SEEN_FILE.exists():
        return set()
    return set(json.loads(settings.SEEN_FILE.read_text(encoding="utf-8")).get("seen", []))
