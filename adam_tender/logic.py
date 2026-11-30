"""Deterministic bid logic shared by the dry run and the crew's guardrails.

The dry run fills every schema from these functions. The live crew uses the same
functions to enforce the hard rules (memo rules, price consistency) on LLM output.
"""
from __future__ import annotations

import hashlib
import math
import re
from datetime import date, timedelta
from typing import Any

from . import settings
from .schemas import (BuyerVerification, ComplianceReport, FitReport, GoNoGoMemo, LineMatch, PriceQuote,
                      ProposalDraft, Requirement, Tender)
from .tools.catalog_search import get_product, search_catalog
from .tools.company_profile import get_profile, has_fill
from .tools.compliance import checklist
from .tools.templates import render

PLACEHOLDER_RE = re.compile(r"\[PLACEHOLDER:[^\]]*\]")
MONEY_RE = re.compile(r"(?<![\w.,-])\d{1,3}(?:,\d{3})+(?:\.\d{2})?(?![\w,]|\.\d)|(?<![\w.,-])\d+\.\d{2}(?![\w,]|\.\d)")
ITEM_QTY_RE = re.compile(r"^\s*(\d+)\s*(?:x|×|\*|nos\.?|pcs\.?|units?)\s+(.+)$", re.I)
PLC_BRANDS = ["siemens", "allen-bradley", "allen bradley", "rockwell", "schneider", "mitsubishi", "omron", "delta", "abb"]
TRAINER_BRANDS = ["festo", "lab-volt", "labvolt", "amatrol", "lucas-nülle", "lucas-nulle", "gunt", "de lorenzo", "edibon"]


def money(x: float | None) -> str:
    return "" if x is None else f"{x:,.2f}"


def slug(text: str, n: int = 32) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:n].strip("-") or "buyer"


def package_id(tender: Tender, on: date | None = None) -> str:
    on = on or settings.today()
    ref = tender.tender_ref or hashlib.sha1(tender.title_en.encode()).hexdigest()[:8]
    buyer = slug(tender.buyer_name, 24) if re.search(r"[A-Za-z]", tender.buyer_name or "") else "tender"
    return f"{on:%Y%m%d}-{buyer}-{slug(ref, 40)}"


# ---------------------------------------------------------------- 1. scout (rule-based parse)
def _field(text: str, label: str) -> str | None:
    m = re.search(rf"^\s*\**{re.escape(label)}\**\s*:\**\s*(.+?)\s*$", text, re.I | re.M)
    return m.group(1).strip().strip("*").strip() if m else None


def _language(text: str) -> str:
    ar = len(re.findall(r"[؀-ۿ]", text))
    lat = len(re.findall(r"[A-Za-z]", text))
    if ar and lat:
        return "mixed" if min(ar, lat) / max(ar, lat) > 0.1 else ("ar" if ar > lat else "en")
    return "ar" if ar else "en"


def _section_bullets(text: str, heading_word: str) -> list[str]:
    m = re.search(rf"^#+[^\n]*{heading_word}[^\n]*\n(.*?)(?=^#+ |\Z)", text, re.I | re.M | re.S)
    if not m:
        return []
    return [b.strip() for b in re.findall(r"^\s*[-*]\s+(.+)$", m.group(1), re.M)]


def parse_tender_text(text: str, source_name: str) -> Tender:
    """Simple rules for the dry run. The live Scout agent does this with an LLM."""
    t0 = settings.today()
    buyer = _field(text, "Buyer") or "Unknown buyer"
    btype_raw = (_field(text, "Buyer type") or "other").split()[0].lower()
    btype = btype_raw if btype_raw in {"government", "university", "tvtc", "school", "private", "other"} else "other"
    submission = None
    sub_txt = _field(text, "Submission") or ""
    m = re.search(r"in\s+(\d+)\s+days", sub_txt, re.I)
    if m:
        submission = t0 + timedelta(days=int(m.group(1)))
    m = re.search(r"(\d{4}-\d{2}-\d{2})", sub_txt)
    if m:
        submission = date.fromisoformat(m.group(1))
    published = t0 if (_field(text, "Published") or "").lower().startswith("today") else None
    contact = _field(text, "Contact") or ""
    email = (re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", contact) or re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", text))
    contact_name = contact.split(",")[0].strip() if "," in contact else None
    items = _section_bullets(text, "Requested items")
    conds = _section_bullets(text, "conditions")
    bond = None
    for c in conds:
        mm = re.search(r"(?:initial guarantee|bid bond)[^0-9]*([\d.]+)\s*%", c, re.I)
        if mm:
            bond = float(mm.group(1))
    city = _field(text, "Location")
    return Tender(
        tender_ref=_field(text, "Reference"),
        title_en=_field(text, "Title") or source_name,
        buyer_name=buyer,
        buyer_type=btype,
        source=_field(text, "Source") or "inbox file",
        source_url=None,
        published_date=published,
        submission_deadline=submission,
        bid_bond_required=bond is not None if conds else None,
        bid_bond_percent=bond,
        location_city=city,
        contact_name=contact_name,
        contact_email=email.group(0) if email else None,
        requested_items=items,
        raw_text_excerpt=text[:3000],
        language=_language(text),
        notes=("; ".join(conds) if conds else None),
    )


def tender_conditions(tender: Tender) -> list[str]:
    return [c.strip() for c in (tender.notes or "").split(";") if c.strip()]


def training_days(tender: Tender) -> int:
    m = re.search(r"training[^0-9]{0,20}(\d+)\s*days?", (tender.notes or "") + " " + tender.raw_text_excerpt, re.I)
    return int(m.group(1)) if m else 0


def needs_60hz(tender: Tender) -> bool:
    """KSA mains is 60 Hz, so every electrical item must be confirmed for 60 Hz whatever the tender says."""
    return True


def on_etimad(tender: Tender) -> bool:
    blob = f"{tender.source} {tender.source_url or ''} {tender.raw_text_excerpt}".lower()
    return "etimad" in blob


# ---------------------------------------------------------------- 3. matcher
def split_item(item: str) -> tuple[int | None, str]:
    m = ITEM_QTY_RE.match(item)
    return (int(m.group(1)), m.group(2).strip()) if m else (None, item.strip())


def match_line(item: str, tender: Tender) -> LineMatch:
    qty, what = split_item(item)
    hits = search_catalog(what, top_k=3)
    best = hits[0] if hits else None
    low = what.lower()
    brand_risk = any(b in low for b in TRAINER_BRANDS)
    if not best or best["score"] < 45:
        return LineMatch(requested_item=item, quantity=qty, match_level="none", match_score=best["score"] if best else 0,
                         gaps=["No T-TECKS product matches this item closely enough"], brand_name_spec_risk=brand_risk)
    p = get_product(best["id"])
    gaps, custom = [], []
    if needs_60hz(tender) and p.get("ksa_power_ok") != "yes":
        rating = p.get("supply_voltage") or "not documented"
        gaps.append(f"KSA mains is 230/400 V 60 Hz; T-TECKS supply rating is {rating}. Confirm a 60 Hz version.")
        custom.append("60 Hz version and Saudi plug (SASO 2203)")
    if not p.get("description"):
        gaps.append("Specs not documented in the catalog; need the T-TECKS datasheet")
    desc = (p.get("description") or "").lower()
    for brand in PLC_BRANDS:
        if brand in low and brand not in desc:
            opts = " ".join(p.get("customizable") or []).lower()
            if brand in opts:
                custom.append(f"PLC brand {brand.title()} (available on request)")
            gaps.append(f"Tender names {brand.title()}; T-TECKS default is not {brand.title()}")
    if "hmi" in low and "hmi" not in desc:
        gaps.append("Tender asks for an HMI; not listed in the T-TECKS description")
    if brand_risk:
        gaps.append("Tender names a competitor brand; offer as equivalent and list deviations")
    level = "full" if best["score"] >= 70 and not gaps else "partial"
    return LineMatch(requested_item=item, quantity=qty, ttecks_product_id=p["id"], ttecks_product_name=p["name"],
                     match_level=level, match_score=best["score"], gaps=gaps, required_customization=custom,
                     brand_name_spec_risk=brand_risk)


def fit_report(tender: Tender) -> FitReport:
    lines = [match_line(i, tender) for i in tender.requested_items]
    n = len(lines) or 1
    full = sum(l.match_level == "full" for l in lines)
    partial = sum(l.match_level == "partial" for l in lines)
    weighted = (full + 0.6 * partial) / n
    overall = "strong" if weighted >= 0.75 else "moderate" if weighted >= 0.45 else "weak"
    questions = []
    for l in lines:
        if l.ttecks_product_id:
            questions.append(f"{l.ttecks_product_id}: confirm 60 Hz version, lead time, weight/volume, HS code and SABER category")
            for c in l.required_customization:
                if "PLC brand" in c:
                    questions.append(f"{l.ttecks_product_id}: confirm {c}")
        else:
            questions.append(f"Can T-TECKS build '{l.requested_item}' as a custom trainer?")
    return FitReport(tender_ref=tender.tender_ref, lines=lines, coverage_percent=round(100 * (full + partial) / n, 1),
                     overall_fit=overall, questions_for_ttecks=list(dict.fromkeys(questions)))


# ---------------------------------------------------------------- 4. compliance
def choose_route(tender: Tender) -> tuple[str, str]:
    adam = get_profile("adam")["adam"]
    presence = adam.get("ksa_presence", "none")
    if presence in ("cr", "misa_license"):
        return "ADAM_KSA_ENTITY", f"ADAM holds a Saudi presence ({presence}) and can bid in its own name."
    if on_etimad(tender) or tender.buyer_type in ("government", "tvtc"):
        return "SAUDI_PARTNER", ("Government/Etimad tender: a Saudi CR is required (KSA-01) and foreign firms without a "
                                 "regional HQ are restricted (KSA-02). ADAM has no KSA presence, so a Saudi partner "
                                 "bids and ADAM/T-TECKS supply under a manufacturer authorization. [VERIFY]")
    return "ADAM_DIRECT", ("Non-Etimad buyer with its own procurement; foreign suppliers may be accepted directly (KSA-20). "
                           "Get the buyer's written confirmation. [VERIFY]")


def compliance_report(tender: Tender, fit: FitReport) -> ComplianceReport:
    route, why = choose_route(tender)
    pids = [l.ttecks_product_id for l in fit.lines if l.ttecks_product_id]
    cats = sorted({get_product(p)["category"] for p in pids})
    rules = checklist(tender.buyer_type, on_etimad(tender), route, cats, pids)
    profile = get_profile()
    partner_known = not has_fill(str(profile["adam"]["saudi_partner"].get("name")))
    reqs: list[Requirement] = []
    for r in rules:
        if not r["applies"]:
            reqs.append(Requirement(rule_id=r["rule_id"], description=r["title"], applies=False,
                                    status="not_applicable", owner=r["owner"], blocking=r["blocking"]))
            continue
        status, action = "unknown", f"Provide: {r['evidence_needed']}"
        if r["rule_id"] == "KSA-14":
            if not profile["ttecks"].get("authorization_letter_on_file"):
                status, action = "not_met", "Get a signed T-TECKS authorization letter naming the bidder of record"
            else:
                status, action = "met", None
        elif r["owner"] == "SAUDI_PARTNER" and not partner_known:
            action = f"Sign a Saudi partner who can provide: {r['evidence_needed']}"
        if r["verify"] and action:
            action += " [VERIFY]"
        reqs.append(Requirement(rule_id=r["rule_id"], description=r["title"], applies=True, status=status,
                                action_needed=action, owner=r["owner"], blocking=r["blocking"]))
    for i, cond in enumerate(tender_conditions(tender), 1):
        owner = "TTECKS" if re.search(r"hz|power|manual|warranty", cond, re.I) else "ADAM"
        reqs.append(Requirement(rule_id=f"TENDER-{i}", description=cond, applies=True, status="unknown",
                                action_needed=f"Confirm we can meet: {cond}", owner=owner,
                                blocking=bool(re.search(r"hz|guarantee", cond, re.I))))
    blocking = [f"{r.rule_id}: {r.description}" for r in reqs if r.applies and r.blocking and r.status == "not_met"]
    docs = list(dict.fromkeys(r["evidence_needed"] for r in rules if r["applies"] and r.get("evidence_needed")))
    gov = tender.buyer_type in ("government", "tvtc", "university")
    lc = ("Government buyer: LCGPA gives national products a price preference and may weight local content. T-TECKS "
          "goods are Jordanian (foreign), so the evaluated price is effectively raised against Saudi-made bids. Check "
          "whether any item is on a mandatory local list. [VERIFY]") if gov else \
        "Non-government buyer: LCGPA preferences are unlikely to apply. [VERIFY]"
    not_ok = [l.ttecks_product_id for l in fit.lines if l.ttecks_product_id and get_product(l.ttecks_product_id).get("ksa_power_ok") != "yes"]
    elec = ("KSA mains is 230/400 V at 60 Hz (Jordan is 50 Hz). Saudi plugs are types G and B (SASO 2203) and safety "
            "labels must be in Arabic. " + (f"Confirm 60 Hz versions for: {', '.join(not_ok)}." if not_ok else
                                            "All matched products are rated for 60 Hz."))
    return ComplianceReport(tender_ref=tender.tender_ref, bidder_route=route, route_reason=why, requirements=reqs,
                            blocking_issues=blocking, documents_to_prepare=docs, local_content_impact=lc,
                            electrical_notes=elec)


# ---------------------------------------------------------------- 5. pricing inputs
def pricing_inputs(tender: Tender, fit: FitReport, compliance: ComplianceReport) -> dict[str, Any]:
    lines = [{"product_id": l.ttecks_product_id, "qty": l.quantity or 1,
              "description": f"{l.ttecks_product_name} ({split_item(l.requested_item)[1]})"}
             for l in fit.lines if l.ttecks_product_id]
    days = training_days(tender)
    trips = 1 + max(1, math.ceil(days / 10)) if days else 1  # one installation trip + training trip(s)
    return {"lines": lines, "training_days": days, "trips": trips, "route": compliance.bidder_route,
            "bid_bond_percent": tender.bid_bond_percent, "tender_ref": tender.tender_ref}


# ---------------------------------------------------------------- 6. proposal
def _ph(value: Any, label: str) -> str:
    if value is None or value == "" or has_fill(str(value)) or value == []:
        return f"[PLACEHOLDER: {label}]"
    return str(value)


def financial_md(tender: Tender, quote: PriceQuote, banner: str = "") -> str:
    rows = []
    for i, l in enumerate(quote.lines, 1):
        unit = money(l.unit_price_sar_ex_vat) if l.status == "priced" else "[PLACEHOLDER: T-TECKS quote needed]"
        tot = money(l.line_total_sar_ex_vat) if l.status == "priced" else "[PLACEHOLDER: T-TECKS quote needed]"
        rows.append(f"| {i} | {l.description} | {l.quantity} | {unit} | {tot} |")
    return render("financial_proposal", {
        "sample_banner": banner, "tender_title": tender.title_en, "tender_ref": tender.tender_ref,
        "price_rows": "\n".join(rows), "services_sar": money(quote.services_sar),
        "subtotal_sar": money(quote.subtotal_sar_ex_vat) or "[PLACEHOLDER: needs T-TECKS quote]",
        "vat_sar": money(quote.vat_sar) or "[PLACEHOLDER: needs T-TECKS quote]",
        "total_sar": money(quote.total_sar_inc_vat) or "[PLACEHOLDER: needs T-TECKS quote]", "validity_days": 90,
        "payment_terms": "30% advance against an advance-payment guarantee, 60% on delivery, 10% after commissioning and training (proposal; buyer's terms prevail).",
        "location_city": tender.location_city or "[PLACEHOLDER: delivery city]",
        "exclusions": "Civil works, site preparation, furniture not listed, internet connectivity, and any item not listed in the price schedule.",
    })


def proposal_draft(tender: Tender, fit: FitReport, compliance: ComplianceReport, quote: PriceQuote,
                   sample: bool = False) -> ProposalDraft:
    prof = get_profile()
    adam, tt = prof["adam"], prof["ttecks"]
    banner = settings.SAMPLE_BANNER if sample else ""
    partner = adam["saudi_partner"].get("name")
    bidder = (_ph(partner, "Saudi partner legal name (bidder of record)") if compliance.bidder_route == "SAUDI_PARTNER"
              else _ph(adam["legal_name"], "ADAM legal name"))
    cover = render("cover_letter", {
        "sample_banner": banner, "buyer_name": tender.buyer_name,
        "buyer_address": _ph(None, "buyer postal address from tender documents"),
        "tender_ref": tender.tender_ref, "tender_title": tender.title_en, "bidder_of_record": bidder,
        "bidder_route": compliance.bidder_route, "adam_legal_name": _ph(adam["legal_name"], "ADAM legal name"),
        "validity_days": 90, "submission_deadline": tender.submission_deadline,
        "contact_name": _ph(adam["contact_name"], "ADAM contact name"),
        "contact_email": _ph(adam["contact_email"], "ADAM contact email"),
        "contact_phone": _ph(adam["contact_phone"], "ADAM contact phone"),
        "signatory_name": _ph(None, "authorized signatory name"), "signatory_title": _ph(None, "signatory title"),
        "date": settings.today().isoformat(),
    })
    sol, dev = [], []
    for i, l in enumerate(fit.lines, 1):
        if l.ttecks_product_id:
            p = get_product(l.ttecks_product_id)
            spec = p.get("description") or "[PLACEHOLDER: T-TECKS datasheet specs]"
            sol.append(f"### 3.{i} {l.requested_item}\n- **Offered:** T-TECKS {p['name']} ({p['id']}), quantity {l.quantity}\n"
                       f"- **Key specification:** {spec}\n- **Compliance:** {l.match_level} match (score {l.match_score}/100)")
            for g in l.gaps:
                dev.append(f"- **{p['id']}:** {g}")
            for c in l.required_customization:
                dev.append(f"- **{p['id']} customization:** {c}")
        else:
            sol.append(f"### 3.{i} {l.requested_item}\n- **Not offered.** No matching T-TECKS product. [PLACEHOLDER: decide whether to offer a custom build or declare non-compliance]")
    days = training_days(tender)
    certs = tt.get("certifications") or []
    refs = (adam.get("references") or []) + (tt.get("references") or [])
    attachments = ["T-TECKS datasheets for each offered product", "T-TECKS manufacturer authorization letter",
                   "Bid guarantee (bank)", "Saudi partner CR, ZATCA, GOSI, Nitaqat and Chamber certificates",
                   "SABER product certificates (or plan)", "Certificate of origin (Jordan)"]
    tech = render("technical_proposal", {
        "sample_banner": banner, "tender_title": tender.title_en, "tender_ref": tender.tender_ref, "buyer_name": tender.buyer_name,
        "company_overview": (f"{_ph(adam['legal_name'], 'ADAM legal name')} (United States) is the authorized partner of T-Tecks for Saudi Arabia "
                             f"and manages sales, project management and customer support. T-Tecks (Technical Education and Training Equipment), "
                             f"{tt['address']}, has designed and built training equipment as a company since {tt['founded']} "
                             f"(team since {tt['team_since']}), including custom trainers, lab planning, curriculum content and its own "
                             f"{tt['software']} software. Bidder of record: {bidder} (route {compliance.bidder_route})."),
        "understanding": (f"{tender.buyer_name} requires: {tender.title_en.lower()}. The scope covers "
                          f"{len(tender.requested_items)} line items, delivery to {tender.location_city or '[PLACEHOLDER: city]'}, "
                          f"installation, commissioning and training. Conditions: {tender.notes or 'see tender documents'}."),
        "solution_per_line": "\n\n".join(sol),
        "deviations": "\n".join(dev) or "None.",
        "delivery_plan": ("Shipment by road from Amman to the buyer's site (DAP). Indicative plan: manufacturing and 60 Hz "
                          "adaptation, SABER certification, road freight and customs clearance, then installation and "
                          "commissioning on site. Lead time: [PLACEHOLDER: T-TECKS lead time in weeks]."),
        "training_plan": (f"{days} days of hands-on training on site by T-TECKS engineers, with material in Arabic and English. "
                          f"Number of trainees: [PLACEHOLDER: trainees per session from buyer]."),
        "warranty": ("Warranty as required by the tender. Local after-sales service in KSA through "
                     f"{_ph(partner, 'Saudi service partner')}; spare parts held per [PLACEHOLDER: spare-parts plan]."),
        "curriculum": "Lab manuals and experiment guides per trainer in Arabic and English. [PLACEHOLDER: list of manuals per product from T-TECKS]",
        "certifications": ("\n".join(f"- {c}" for c in certs) if certs else "[PLACEHOLDER: real T-TECKS certifications (ISO 9001, CE, CB reports); none on file]"),
        "references": ("\n".join(f"- {r}" for r in refs) if refs else "[PLACEHOLDER: real reference installations; none on file]"),
        "appendices": "\n".join(f"- {a}" for a in attachments),
    })
    fin = financial_md(tender, quote, banner)
    mrows = []
    for i, l in enumerate(fit.lines, 1):
        resp = {"full": "Comply", "partial": "Partial", "none": "Not comply"}[l.match_level]
        expl = "; ".join(l.gaps) or "Meets the stated requirement"
        mrows.append(f"| {i} | {l.requested_item} | {resp} | {expl} | Technical proposal 3.{i} |")
    n0 = len(mrows)
    for j, r in enumerate([r for r in compliance.requirements if r.rule_id.startswith("TENDER-")], 1):
        mrows.append(f"| {n0 + j} | {r.description} | Partial | To be confirmed: {r.action_needed} | Technical proposal 4-7 |")
    matrix = render("compliance_matrix", {"sample_banner": banner, "tender_title": tender.title_en,
                                          "tender_ref": tender.tender_ref, "matrix_rows": "\n".join(mrows)})
    arabic = arabic_summary(tender, fit, compliance, quote, banner)
    parts = [cover, tech, fin, matrix, arabic or ""]
    placeholders = sorted(set(m for p in parts for m in PLACEHOLDER_RE.findall(p)))
    return ProposalDraft(tender_ref=tender.tender_ref, cover_letter_md=cover, technical_proposal_md=tech,
                         financial_proposal_md=fin, compliance_matrix_md=matrix, arabic_summary_md=arabic,
                         placeholders=placeholders, attachments_needed=attachments)


def arabic_summary(tender: Tender, fit: FitReport, compliance: ComplianceReport, quote: PriceQuote, banner: str = "") -> str:
    total = f"{money(quote.total_sar_inc_vat)} ريال سعودي شاملة ضريبة القيمة المضافة" if quote.complete else \
        "يُستكمل بعد ورود عرض سعر T-TECKS"
    lines = "\n".join(f"- {l.requested_item}: {l.ttecks_product_name or 'لا يوجد منتج مطابق'}" for l in fit.lines)
    return (f"{banner}\n\n<div dir=\"rtl\" lang=\"ar\" markdown=\"1\">\n\n# ملخص العرض\n\n"
            f"**المنافسة:** {tender.title_en}\n\n**الرقم المرجعي:** {tender.tender_ref}\n\n**الجهة:** {tender.buyer_name}\n\n"
            f"## نطاق العمل\nتوريد وتركيب وتشغيل وتدريب للمعدات التالية من إنتاج شركة T-Tecks (عمّان، الأردن):\n\n{lines}\n\n"
            f"## السعر الإجمالي\n{total}\n\n"
            f"## مسار تقديم العرض\n{compliance.bidder_route}\n\n"
            f"## ملاحظات\nيلزم تأكيد توافق المعدات مع جهد 230/400 فولت وتردد 60 هرتز، وشهادات سابر، وخطاب التفويض من المصنّع.\n\n</div>\n").lstrip()


# ---------------------------------------------------------------- 7. review
def check_financial_numbers(md: str, quote: PriceQuote) -> list[str]:
    """Every money-formatted number in the financial proposal must exist in the PriceQuote."""
    allowed = set()
    for v in [quote.services_sar, quote.subtotal_sar_ex_vat, quote.vat_sar, quote.total_sar_inc_vat,
              quote.adam_gross_margin_sar, quote.partner_commission_sar, quote.bid_bond_amount_sar]:
        if v is not None:
            allowed.add(round(float(v), 2))
    for l in quote.lines:
        for v in (l.unit_price_sar_ex_vat, l.line_total_sar_ex_vat, l.landed_unit_cost_sar, l.ttecks_unit_cost_usd):
            if v is not None:
                allowed.add(round(float(v), 2))
    for text in quote.assumptions:  # rates the calculator itself reported (FX, clearance, per-day rates)
        for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text):
            try:
                allowed.add(round(float(n.replace(",", "")), 2))
            except ValueError:
                pass
    errors = []
    for m in MONEY_RE.findall(md):
        val = round(float(m.replace(",", "")), 2)
        if val not in allowed:
            errors.append(f"Financial proposal shows {m}, which is not in the PriceQuote")
    return errors


def scorecard(verification: BuyerVerification, fit: FitReport, compliance: ComplianceReport, quote: PriceQuote,
              tender: Tender) -> dict[str, int]:
    w = settings.pricing_rules()["scoring"]["weights"]
    com = settings.pricing_rules()["commercial"]
    trust = {"verified": 1.0, "likely": 0.75, "unverified": 0.4, "suspicious": 0.0}[verification.trust_level]
    n = len(fit.lines) or 1
    fitv = (sum(l.match_level == "full" for l in fit.lines) + 0.6 * sum(l.match_level == "partial" for l in fit.lines)) / n
    elig = {"ADAM_DIRECT": 1.0, "ADAM_KSA_ENTITY": 1.0, "SAUDI_PARTNER": 0.7, "NOT_ELIGIBLE": 0.0}[compliance.bidder_route]
    if compliance.blocking_issues:
        elig *= 0.8
    m = quote.adam_gross_margin_percent
    if m is None:
        marg = 0.0
    elif m >= com["adam_target_margin_percent"] * 0.9:
        marg = 1.0
    elif m >= com["adam_min_margin_percent"]:
        marg = 0.65
    else:
        marg = 0.25
    days = (tender.submission_deadline - settings.today()).days if tender.submission_deadline else -1
    tl = 1.0 if days >= 21 else 0.75 if days >= 14 else 0.45 if days >= settings.min_days_to_prepare() else 0.0
    return {"buyer_trust": round(w["buyer_trust"] * trust), "product_fit": round(w["product_fit"] * fitv),
            "eligibility": round(w["eligibility"] * elig), "margin": round(w["margin"] * marg),
            "timeline": round(w["timeline"] * tl)}


def apply_memo_rules(memo: GoNoGoMemo, verification: BuyerVerification, compliance: ComplianceReport,
                     quote: PriceQuote) -> GoNoGoMemo:
    """Hard rules from BUILD_SPEC section 5 (Agent 7). Applied to LLM output too."""
    rec, reasons = memo.recommendation, list(memo.reasons)
    min_go = settings.pricing_rules()["scoring"]["min_go_score"]
    memo.score = sum(memo.scorecard.values())
    if verification.trust_level == "suspicious":
        rec = "NO_GO"; reasons.append("Rule: suspicious buyer -> NO_GO")
    if compliance.bidder_route == "NOT_ELIGIBLE" and compliance.blocking_issues:
        rec = "NO_GO"; reasons.append("Rule: blocking compliance issue with no bidder route -> NO_GO")
    if memo.score < min_go:
        rec = "NO_GO"; reasons.append(f"Rule: score {memo.score} < {min_go} -> NO_GO")
    if not quote.complete and rec == "GO":
        rec = "GO_WITH_CONDITIONS"; reasons.append("Rule: a line needs a T-TECKS quote -> at best GO_WITH_CONDITIONS")
    if rec == "GO" and (memo.conditions or memo.consistency_errors):
        rec = "GO_WITH_CONDITIONS"
    memo.recommendation = rec
    memo.reasons = list(dict.fromkeys(reasons))
    return memo


def review_memo(tender: Tender, verification: BuyerVerification, fit: FitReport, compliance: ComplianceReport,
                quote: PriceQuote, proposal: ProposalDraft) -> GoNoGoMemo:
    sc = scorecard(verification, fit, compliance, quote, tender)
    errors = check_financial_numbers(proposal.financial_proposal_md, quote)
    quoted = {l.ttecks_product_id for l in quote.lines}
    for l in fit.lines:
        if l.ttecks_product_id and l.ttecks_product_id not in quoted:
            errors.append(f"{l.ttecks_product_id} matched but not priced")
    reasons = [f"Buyer trust: {verification.trust_level} ({verification.recommendation})",
               f"Product fit: {fit.overall_fit}, coverage {fit.coverage_percent}%",
               f"Route: {compliance.bidder_route}",
               (f"Margin {quote.adam_gross_margin_percent}% on {money(quote.subtotal_sar_ex_vat)} SAR ex VAT"
                if quote.complete else f"Quote incomplete: {len(quote.missing_costs)} line(s) need a T-TECKS quote")]
    conditions = [f"Resolve blocking issue {b}" for b in compliance.blocking_issues]
    conditions += [f"Get T-TECKS cost for {m}" for m in quote.missing_costs]
    if proposal.placeholders:
        conditions.append(f"Fill {len(proposal.placeholders)} placeholder(s) in the drafts")
    if any(r.applies and r.status == "unknown" and r.blocking for r in compliance.requirements):
        conditions.append("Confirm every blocking requirement marked unknown in the compliance report")
    if compliance.bidder_route == "SAUDI_PARTNER":
        conditions.append("Sign a Saudi partner (CR holder) as bidder of record")
    days = (tender.submission_deadline - settings.today()).days if tender.submission_deadline else None
    deadline = (f"Submission deadline {tender.submission_deadline} ({days} days from today)." if days is not None
                else "Submission deadline not found.")
    steps = []
    if on_etimad(tender):
        steps.append("Partner buys the tender documents on Etimad and checks the full conditions")
    steps += ["Send the questions list to T-TECKS and get a signed quote", "Get the T-TECKS authorization letter",
              "Arrange the bid guarantee with the bank", "Fill placeholders, then approve this package"]
    if tender.submission_deadline:
        who = "Partner uploads" if compliance.bidder_route == "SAUDI_PARTNER" else "ADAM submits"
        steps.append(f"{who} the offer by hand before {tender.submission_deadline}")
    memo = GoNoGoMemo(tender_ref=tender.tender_ref, recommendation="GO", score=sum(sc.values()), scorecard=sc,
                      reasons=reasons, conditions=conditions, open_questions=fit.questions_for_ttecks + quote.missing_costs,
                      consistency_errors=errors, deadline_summary=deadline, next_human_steps=steps)
    return apply_memo_rules(memo, verification, compliance, quote)


def memo_md(tender: Tender, memo: GoNoGoMemo, sample: bool = False) -> str:
    bullets = lambda xs: "\n".join(f"- {x}" for x in xs) or "- None"  # noqa: E731
    return render("go_no_go_memo", {
        "sample_banner": settings.SAMPLE_BANNER if sample else "", "tender_title": tender.title_en,
        "tender_ref": tender.tender_ref, "buyer_name": tender.buyer_name, "date": settings.today().isoformat(),
        "recommendation": memo.recommendation.replace("_", " "), "score": memo.score,
        "scorecard_rows": "\n".join(f"| {k.replace('_', ' ').capitalize()} | {v} |" for k, v in memo.scorecard.items()),
        "reasons": bullets(memo.reasons), "conditions": bullets(memo.conditions),
        "consistency_errors": bullets(memo.consistency_errors), "open_questions": bullets(memo.open_questions),
        "deadline_summary": memo.deadline_summary, "next_human_steps": bullets(memo.next_human_steps),
    })
