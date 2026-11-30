"""BuyerVerificationTool: deterministic buyer and tender checks (no network)."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from crewai.tools import BaseTool
from pydantic import BaseModel, Field
from rapidfuzz import fuzz

from .. import settings
from ._base import logged_call, to_text


def _buyers() -> list[dict]:
    return settings.load_yaml("ksa_buyers.yaml")["buyers"]


def _flags() -> dict:
    return settings.load_yaml("buyer_red_flags.yaml")


def _domain_of(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip().lower()
    if "@" in v:
        return v.split("@", 1)[1].strip(" >)")
    m = re.match(r"^(?:https?://)?([^/:?#]+)", v)
    host = m.group(1) if m else v
    return host[4:] if host.startswith("www.") else host


NEGATION = re.compile(r"\b(no|not|never|without|free of|zero|nor)\b[^.;:\n]{0,25}$")


def _mentions(low_text: str, pattern: str) -> bool:
    """True if the pattern appears in a sentence that is not negated ('no registration fee' does not count)."""
    start = 0
    while (i := low_text.find(pattern, start)) != -1:
        if not NEGATION.search(low_text[max(0, i - 40):i]):
            return True
        start = i + len(pattern)
    return False


def _domain_matches(domain: str, official: str) -> bool:
    return domain == official or domain.endswith("." + official)


def match_buyer(name: str) -> tuple[dict | None, int]:
    best, best_score = None, 0
    for b in _buyers():
        names = [b["name_en"], b.get("name_ar") or ""] + list(b.get("aliases") or [])
        for n in names:
            if not n:
                continue
            s = max(fuzz.token_set_ratio(name.lower(), n.lower()), fuzz.partial_ratio(n.lower(), name.lower()) if len(n) >= 4 else 0)
            if s > best_score:
                best, best_score = b, s
    return (best, best_score) if best_score >= 85 else (None, best_score)


def _lookalike(domain: str) -> str | None:
    """Return the official domain a lookalike imitates (e.g. tvtc-gov.sa -> tvtc.gov.sa)."""
    for b in _buyers():
        for off in b["official_domains"]:
            if _domain_matches(domain, off):
                return None
    flat = lambda d: re.sub(r"[^a-z0-9]", "", d)  # noqa: E731
    for b in _buyers():
        for off in b["official_domains"]:
            stem = off.split(".")[0]
            # tvtc-gov.sa / tvtcgov.sa: same letters, different punctuation
            if flat(domain) == flat(off):
                return off
            # ksu-edu.com / tvtc-sa.net: carries the buyer's name outside the Saudi .gov.sa/.edu.sa space
            label = re.split(r"[.\-]", domain)
            if len(stem) >= 3 and stem in label and not domain.endswith((".gov.sa", ".edu.sa")):
                return off
    return None


def verify_buyer(buyer_name: str, contact_email: str | None = None, url: str | None = None,
                 tender_ref: str | None = None, deadline: str | date | None = None,
                 text: str | None = None, source: str | None = None) -> dict[str, Any]:
    cfg = _flags()
    sev = {f["id"]: f["severity"] for f in cfg["flags"]}
    titles = {f["id"]: f["title"] for f in cfg["flags"]}
    flags: list[tuple[str, str]] = []
    evidence: list[str] = []

    known, score = match_buyer(buyer_name)
    official = known["official_domains"][0] if known else None
    if known:
        evidence.append(f"Buyer name matches known buyer '{known['name_en']}' ({known['id']}, score {score})")

    email_domain = _domain_of(contact_email)
    contact_ok: bool | None = None
    if email_domain:
        if email_domain in cfg["free_email_domains"]:
            contact_ok = False
            flags.append(("RF-01", f"contact {contact_email} uses free email domain {email_domain}"))
        elif known:
            contact_ok = any(_domain_matches(email_domain, d) for d in known["official_domains"])
            if not contact_ok:
                look = _lookalike(email_domain)
                if look:
                    flags.append(("RF-04", f"contact domain {email_domain} imitates {look}"))
        else:
            look = _lookalike(email_domain)
            if look:
                contact_ok = False
                flags.append(("RF-04", f"contact domain {email_domain} imitates {look}"))
        if contact_ok:
            evidence.append(f"Contact email domain {email_domain} is an official domain of the buyer")

    url_domain = _domain_of(url)
    if url_domain:
        look = _lookalike(url_domain)
        if look:
            flags.append(("RF-04", f"source URL domain {url_domain} imitates {look}"))

    # Text patterns (fees, passport requests, urgency, bribery, brand lock-in)
    low = (text or "").lower()
    for f in cfg["flags"]:
        for pat in f.get("patterns") or []:
            if _mentions(low, pat.lower()):
                flags.append((f["id"], f"tender text contains '{pat}'"))
                break

    # Official source: we cannot browse here, so only trust explicit official listings.
    src = (source or "").lower()
    found_official: bool | None = None
    if "etimad" in src or (url_domain and (url_domain.endswith("etimad.sa") or
                                         (known and any(_domain_matches(url_domain, d) for d in known["official_domains"])))):
        found_official = True
        evidence.append(f"Listed on an official source: {source or url}")
    elif "email" in src or "unknown" in src:
        found_official = False
        flags.append(("RF-03", f"tender came from '{source}', not Etimad or the buyer's site"))

    if not known:
        flags.append(("RF-08", f"buyer '{buyer_name}' is not in ksa_buyers.yaml; independent web presence not checked"))

    deadline_ok = True
    if deadline:
        d = deadline if isinstance(deadline, date) else date.fromisoformat(str(deadline)[:10])
        days = (d - settings.today()).days
        deadline_ok = days >= settings.min_days_to_prepare()
        if not deadline_ok:
            flags.append(("RF-05", f"{days} day(s) left; minimum is {settings.min_days_to_prepare()}"))
        else:
            evidence.append(f"{days} days until submission deadline {d.isoformat()}")
    else:
        deadline_ok = False
        flags.append(("RF-05", "no submission deadline found"))

    # de-duplicate by id, keep first explanation
    seen, uniq = set(), []
    for fid, why in flags:
        if fid not in seen:
            seen.add(fid)
            uniq.append((fid, why))
    severities = [sev[fid] for fid, _ in uniq]
    if "critical" in severities:
        trust, rec = "suspicious", "stop"
    elif severities.count("high") >= 2:
        trust, rec = "unverified", "proceed_with_caution"
    elif known and found_official and contact_ok is not False and not uniq:
        trust, rec = "verified", "proceed"
    elif known and contact_ok is not False and "high" not in severities:
        trust, rec = ("likely", "proceed_with_caution") if uniq or not found_official else ("verified", "proceed")
    else:
        trust, rec = "unverified", "proceed_with_caution"

    return {
        "tender_ref": tender_ref,
        "buyer_name": buyer_name,
        "matched_known_buyer": known["id"] if known else None,
        "official_domain": official,
        "contact_domain_ok": contact_ok,
        "found_on_official_source": found_official,
        "deadline_ok": deadline_ok,
        "red_flags": [f"{fid} ({sev[fid]}): {titles[fid]}: {why}" for fid, why in uniq],
        "trust_level": trust,
        "recommendation": rec,
        "evidence": evidence,
    }


class BuyerCheckInput(BaseModel):
    buyer_name: str
    contact_email: str | None = None
    url: str | None = None
    tender_ref: str | None = None
    deadline: str | None = Field(None, description="Submission deadline YYYY-MM-DD")
    text: str | None = Field(None, description="Tender wording to scan for red-flag phrases")
    source: str | None = Field(None, description="Where the tender came from, e.g. 'Etimad'")


class BuyerVerificationTool(BaseTool):
    name: str = "buyer_verification"
    description: str = ("Check a buyer against the known Saudi buyer list and red-flag rules: domains, "
                        "free email, lookalike domains, fee requests, deadlines. Returns a draft BuyerVerification.")
    args_schema: type[BaseModel] = BuyerCheckInput

    def _run(self, **kwargs: Any) -> str:
        # Scan the original tender wording, never an LLM rewrite of it.
        from .. import events
        run = events.current()
        if run is not None and getattr(run, "source_text", None):
            kwargs["text"] = run.source_text
        return to_text(logged_call(self.name, verify_buyer, **kwargs))
