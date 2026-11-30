"""Opportunity search: finds Saudi tenders from the last 1, 7 or 30 days without using an LLM.

Source: mnaqasat.daall.sa, a public site that lists every new Etimad tender (title, buyer,
reference, publish date, deadline, activity, document fee). Its robots.txt allows the pages read
here. Etimad itself shows a CAPTCHA to automated visitors, so it is linked, never fetched.

How it works (read-only GET requests, robots.txt honoured, one page per ~1.5 s):
1. Read the newest-first list at /tenders, page by page, until tenders are older than the window.
2. Score each tender 0-100 for T-TECKS training equipment (Arabic and English keywords, buyer type,
   supply vs services). Nothing is sent anywhere.
3. Save the list to tenders/found/opportunities.json. Hidden/run status survives later searches.

LLM calls only happen when a person chooses "Run the crew" on one opportunity.
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import settings
from .events import RunLog

WINDOWS = (1, 7, 30)
STORE = "opportunities.json"
SITE = "https://mnaqasat.daall.sa"
USER_AGENT = "Mozilla/5.0 (compatible; ADAM-Tender-Desk/0.2; read-only tender research)"
PAGE_DELAY_S = 1.5
MAX_PAGES = 10  # the public list stops after about 5 pages

AR_MONTHS = {"يناير": 1, "فبراير": 2, "مارس": 3, "أبريل": 4, "ابريل": 4, "مايو": 5, "يونيو": 6, "يوليو": 7,
             "أغسطس": 8, "اغسطس": 8, "سبتمبر": 9, "أكتوبر": 10, "اكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12}

# Relevance vocabulary. Lowercased substring match on title, activity, tags and buyer.
LAB = ["معمل", "معامل", "مختبر", "مختبرات", "ورش ", "ورشة", "وسائل تعليمية", "أجهزة تعليمية", "حقائب تدريبية",
       "أجهزة تدريب", "معدات تدريب", "مدرب", "laboratory", " lab ", " labs ", "training equipment", "trainer",
       "workshop"]
TEACHING = ["تعليمية", "تعليمي", "تدريبية", "التدريب", "educational", "teaching"]
MEDICAL = ["طبي", "الطبية", "أدوية", "الادوية", "صيدل", "مستشفى", "انعاش", "medical", "hospital"]
FIELD = ["كهرب", "إلكترون", "الكترون", "ميكانيك", "هيدروليك", "نيوماتيك", "هوائية", "طاقة شمسية", "الطاقة المتجددة",
         "متجددة", "رياح", "سيارات", "مركبات", "محركات", "تبريد", "تكييف", "أتمتة", "تحكم آلي", "روبوت", "plc",
         "ميكاترونكس", "قياس", "electric", "electronic", "mechanic", "hydraulic", "pneumatic", "renewable", "solar",
         "automotive", "vehicle", "hvac", "refrigeration", "automation", "robot", "mechatronic"]
EDU = ["التدريب التقني", "التقني والمهني", "الكلية التقنية", "كلية", "كليات", "جامعة", "وزارة التعليم", "معهد",
       "تعليم", "tvtc", "university", "college", "institute"]
SUPPLY = ["توريد", "تجهيز", "شراء", "supply", "procurement of"]
GOOD_ACTIVITY = ["تجارة الأدوات والآلات والأجهزة", "الأجهزة العلمية", "الأجهزة الكهربائية", "الأجهزة التعليمية",
                 "تقنية المعلومات"]
OFF_TOPIC = ["تشطيب", "نظافة", "إعاشة", "اعاشة", "تغذية", "ضيافة", "حراسة", "تأمين طبي", "صيانة مباني", "مقاولات",
             "إنشاء", "انشاء", "ترميم", "أثاث", "اثاث", "مواد غذائية", "تموين", "طباعة", "نقل ", "إسكان", "طرق",
             "سفلتة", "أشجار", "زراعة", "مياه", "صرف صحي", "قطع غيار", "صيانة", "اصلاح", "إصلاح", "معايرة", "رخص", "تراخيص",
             "اشتراك", "استشار", "catering", "cleaning", "security guard", "spare part", "maintenance", "license"]


# ---------------------------------------------------------------- fetching
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@lru_cache(maxsize=4)
def _robots(host: str) -> urllib.robotparser.RobotFileParser | None:
    rp = urllib.robotparser.RobotFileParser()
    req = urllib.request.Request(f"https://{host}/robots.txt", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:  # GET only
            rp.parse(r.read(200_000).decode("utf-8", errors="replace").splitlines())
        return rp
    except Exception:  # noqa: BLE001 - if robots.txt cannot be read, do not crawl
        return None


def fetch(url: str, timeout: int = 25) -> str:
    """Read-only GET of a public page on SITE, honouring robots.txt. Raises on failure."""
    host = urllib.parse.urlparse(url).netloc.lower()
    if f"https://{host}" != SITE:
        raise PermissionError(f"Only {SITE} is read")
    rp = _robots(host)
    if rp is None or not rp.can_fetch(USER_AGENT, url):
        raise PermissionError(f"robots.txt does not allow {url}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ar,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # GET only
        return r.read(2_000_000).decode("utf-8", errors="replace")


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


# ---------------------------------------------------------------- parsing
def parse_cards(page_html: str) -> list[dict]:
    """Parse the tender cards on a /tenders listing page."""
    out = []
    for chunk in page_html.split('data-testid="tender-card"')[1:]:
        m = re.search(r'href="/tender/(\d{6,14})"[^>]*>(.*?)</a>', chunk, re.S)
        if not m:
            continue
        ref, title = m.group(1), _text(m.group(2))
        buyer = re.search(r'<span[^>]*class="[^"]*line-clamp-2 text-\[12\.5px\][^"]*"[^>]*>(.*?)</span>', chunk, re.S)
        published = re.search(r"نُشر\s*<span[^>]*>\s*<bdi>(\d{4}-\d{2}-\d{2})</bdi>", chunk)
        facts = {_text(k): _text(v) for k, v in re.findall(r"<dt>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>", chunk, re.S)}
        tags = [_text(t) for t in re.findall(r'<span lang="ar" dir="rtl">([^<]{2,60})</span><b', chunk)]
        fee = re.search(r"([\d,]+)", facts.get("قيمة الوثائق", ""))
        deadline = re.search(r"(\d{4}-\d{2}-\d{2})", facts.get("آخر موعد", ""))
        out.append({
            "id": ref, "ref": ref, "title": title, "url": f"{SITE}/tender/{ref}",
            "buyer": _text(buyer.group(1)) if buyer else None,
            "published": published.group(1) if published else None,
            "closes": deadline.group(1) if deadline else None,
            "activity": facts.get("النشاط"), "tender_type": facts.get("نوع المنافسة"),
            "contract_duration": facts.get("مدة العقد"),
            "document_fee_sar": float(fee.group(1).replace(",", "")) if fee else None,
            "tags": tags, "source": "mnaqasat.daall.sa",
        })
    return out


def parse_detail(page_html: str, ref: str | None = None) -> dict:
    """All listing fields plus a text excerpt from one /tender/<ref> page."""
    text = _text(re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</>", " ", page_html))
    out: dict[str, Any] = {"source": "mnaqasat.daall.sa", "tags": []}
    if ref:
        out.update(id=ref, ref=ref, url=f"{SITE}/tender/{ref}")
    m = re.search(r"<h1[^>]*>(.*?)</h1>", page_html, re.S)
    if m:
        out["title"] = _text(m.group(1))
    m = re.search(r"منافسة \S+ من (.{3,140}?) بعنوان «([^»]{3,400})»", text)
    if m:
        out["buyer"] = m.group(1).strip()
        out.setdefault("title", m.group(2).strip())
    m = re.search(r"تُغلق \S+ (\d{1,2}) (\S+) (\d{4})", text)
    if m:
        d = _ar_date(*m.groups())
        out["closes"] = d.isoformat() if d else None
    m = re.search(r"نُشر (\d{4}-\d{2}-\d{2})", text)
    if m:
        out["published"] = m.group(1)
    m = re.search(r"(?:قيمة الوثائق|رسوم اعتماد) ([\d,]+) ر\.س", text)
    if m:
        out["document_fee_sar"] = float(m.group(1).replace(",", ""))
    m = re.search(r"\(نشاط ([^)]{3,120})\)", text) or re.search(r"النشاط (.{3,80}?) (?:مجال|مدة|قيمة)", text)
    if m:
        out["activity"] = m.group(1).strip()
    m = re.search(r"نوع المنافسة (\S+ \S+)", text)
    if m:
        out["tender_type"] = m.group(1)
    m = re.search(r"مدة العقد (\d+ \S+)", text)
    if m:
        out["contract_duration"] = m.group(1)
    m = re.search(r"مكان التنفيذ داخل المملكة · ([^·]{2,40}) · (\S+(?: \S+)?)", text)
    if m:
        out["location"] = f"{m.group(2).strip()}, {m.group(1).strip()}"
    k = text.find("منافسة عامة من")
    out["excerpt"] = text[max(k, 0):][:6000]
    return out


def _ar_date(day: str, month: str, year: str) -> date | None:
    mo = AR_MONTHS.get(month.strip())
    try:
        return date(int(year), mo, int(day)) if mo else None
    except ValueError:
        return None


def sitemap_refs(fetcher=fetch) -> dict[str, str]:
    """{ref: lastmod} for open tenders listed in the site's sitemaps."""
    refs: dict[str, str] = {}
    for name in ("new", "tenders"):
        try:
            xml = fetcher(f"{SITE}/sitemaps/{name}.xml")
        except Exception:  # noqa: BLE001
            continue
        for ref, mod in re.findall(r"<loc>[^<]*/tender/(\d{6,14})</loc>(?:<lastmod>([^<]+)</lastmod>)?", xml):
            refs.setdefault(ref, (mod or "")[:10])
    return refs


def load_cache() -> dict:
    p = settings.FOUND / "tender_cache.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_cache(cache: dict) -> None:
    settings.FOUND.mkdir(parents=True, exist_ok=True)
    (settings.FOUND / "tender_cache.json").write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------- scoring
def relevance(item: dict) -> tuple[int, list[str]]:
    # The site's own topic tags are broad ("medical and laboratories"), so they are not scored.
    blob = " " + " ".join(str(x) for x in [item.get("title"), item.get("activity"), item.get("buyer")]
                          if x).lower() + " "
    hits = lambda words: sorted({w.strip() for w in words if w in blob})  # noqa: E731
    lab, field, edu, sup, off = hits(LAB), hits(FIELD), hits(EDU), hits(SUPPLY), hits(OFF_TOPIC)
    teach, med = hits(TEACHING), hits(MEDICAL)
    good_act = any(a in (item.get("activity") or "") for a in GOOD_ACTIVITY)
    score = (35 * bool(lab) + min(24, 12 * len(field)) + 20 * bool(edu) + 10 * bool(teach)
             + 10 * bool(sup) + 5 * good_act - 35 * bool(off) - 20 * bool(med))
    if not lab:
        score = min(score, 50)  # "strong" needs a lab, workshop or trainer word
    return max(0, min(100, score)), lab + field + edu + teach


def tier(score: int) -> str:
    return "high" if score >= 55 else "medium" if score >= 30 else "low"


def guess_buyer_type(buyer: str) -> str:
    b = (buyer or "").lower()
    if "التدريب التقني" in b or "tvtc" in b:
        return "tvtc"
    if "جامعة" in b or "university" in b:
        return "university"
    if "مدارس" in b or "مدرسة" in b:
        return "school"
    return "government" if b else "other"


# ---------------------------------------------------------------- store
def load_store() -> dict:
    p = settings.FOUND / STORE
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"updated": None, "days": None, "items": {}}


def save_store(store: dict) -> None:
    settings.FOUND.mkdir(parents=True, exist_ok=True)
    (settings.FOUND / STORE).write_text(json.dumps(store, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- main
def discover(days: int = 7, run: RunLog | None = None, fetcher=fetch, delay: float = PAGE_DELAY_S,
             max_details: int = 1200) -> dict:
    """Collect every tender published in the last `days` (1, 7 or 30) and score it."""
    if days not in WINDOWS:
        raise ValueError("days must be 1, 7 or 30")
    settings.ensure_dirs()
    run = run or RunLog("discover", label=f"Last {days} day{'s' if days > 1 else ''}")
    today = settings.today()
    since = today - timedelta(days=days - 1)  # "last 1 day" = published today
    with run:
        run.active_agent = "scout"
        run.emit("run_started", f"Searching Saudi tenders published since {since} (no LLM)", mode="discover",
                 days=days)
        run.emit("agent_started", "Tender Scout started", agent="scout",
                 task=f"Read the public tender list back to {since}")
        found: dict[str, dict] = {}
        pages = 0
        for page in range(1, MAX_PAGES + 1):
            url = f"{SITE}/tenders" + (f"?page={page}" if page > 1 else "")
            run.emit("tool_called", "read_tender_list", agent="scout", tool="read_tender_list", args={"page": page})
            try:
                cards = parse_cards(fetcher(url))
            except Exception as e:  # noqa: BLE001
                run.emit("tool_result", f"Could not read page {page}: {str(e)[:120]}", agent="scout",
                         tool="read_tender_list")
                if page == 1:
                    raise
                break
            pages += 1
            if not cards:
                break
            in_window = [c for c in cards if c["published"] and date.fromisoformat(c["published"]) >= since]
            for c in in_window:
                found.setdefault(c["id"], c)
            run.emit("tool_result", f"Page {page}: {len(in_window)} of {len(cards)} tenders in the window",
                     agent="scout", tool="read_tender_list")
            dated = [c for c in cards if c["published"]]
            if dated and all(date.fromisoformat(c["published"]) < since for c in dated):
                break
            time.sleep(delay)

        # The list only reaches back a few days. For longer windows, take tender numbers from the
        # sitemap and read each detail page once (cached in tenders/found/tender_cache.json).
        oldest_listed = min((date.fromisoformat(c["published"]) for c in found.values() if c.get("published")),
                            default=today)
        if days > 1 and oldest_listed > since:
            cache = load_cache()
            refs = sitemap_refs(fetcher)
            todo = [r for r, mod in refs.items() if r not in found and r not in cache
                    and (not mod or date.fromisoformat(mod) >= since - timedelta(days=2))][:max_details]
            cached = [cache[r] for r in refs if r in cache and r not in found]
            run.emit("tool_result", f"Sitemap lists {len(refs)} open tenders; {len(todo)} new pages to read, "
                     f"{len(cached)} already cached", agent="scout", tool="read_sitemap")
            for n, ref in enumerate(todo, 1):
                try:
                    cache[ref] = parse_detail(fetcher(f"{SITE}/tender/{ref}"), ref)
                except Exception as e:  # noqa: BLE001
                    cache[ref] = {"id": ref, "ref": ref, "error": str(e)[:120]}
                if n % 10 == 0 or n == len(todo):
                    save_cache(cache)
                    run.emit("tool_result", f"Read {n} of {len(todo)} tender pages", agent="scout",
                             tool="read_tender_page", progress=[n, len(todo)])
                time.sleep(delay)
            for ref in refs:
                c = cache.get(ref)
                if c and not c.get("error") and c.get("published") and date.fromisoformat(c["published"]) >= since:
                    found.setdefault(ref, {k: v for k, v in c.items() if k != "excerpt"})

        old = load_store().get("items", {})
        items: dict[str, dict] = {}
        for oid, c in found.items():
            if c.get("closes") and date.fromisoformat(c["closes"]) < today:
                continue
            score, words = relevance(c)
            prev = old.get(oid, {})
            c.update(score=score, tier=tier(score), matched_words=words, found_at=prev.get("found_at", _now_iso()),
                     days_left=(date.fromisoformat(c["closes"]) - today).days if c.get("closes") else None,
                     status=prev.get("status", "new"), run_id=prev.get("run_id"), inbox_file=prev.get("inbox_file"))
            items[oid] = c
        store = {"updated": _now_iso(), "days": days, "since": since.isoformat(), "pages_read": pages,
                 "total_in_window": len(found), "items": items}
        save_store(store)
        counts = {t: sum(1 for i in items.values() if i["tier"] == t) for t in ("high", "medium", "low")}
        msg = (f"Read {len(found)} tenders from the last {days} day(s): {counts['high']} highly relevant, "
               f"{counts['medium']} possibly relevant.")
        run.emit("agent_finished", msg, agent="scout", stamp=f"{counts['high'] + counts['medium']} relevant",
                 tone="ok" if counts["high"] else "warn", output={"counts": counts, "days": days, "read": len(found)})
        run.emit("run_finished", msg, status="done", counts=counts)
    return store | {"run_id": run.run_id}


def list_opportunities(include_hidden: bool = False, min_tier: str = "medium") -> list[dict]:
    order = {"high": 0, "medium": 1, "low": 2}
    items = [i for i in load_store().get("items", {}).values()
             if (include_hidden or i.get("status") != "hidden") and order[i["tier"]] <= order[min_tier]]
    return sorted(items, key=lambda i: (order[i["tier"]], -(i.get("score") or 0), i.get("closes") or "9999"))


def set_status(oid: str, status: str, **extra: Any) -> dict:
    store = load_store()
    item = store["items"].get(oid)
    if not item:
        raise KeyError(oid)
    item["status"] = status
    item.update(extra)
    save_store(store)
    return item


def to_inbox(oid: str, fetcher=fetch) -> Path:
    """Write the opportunity (plus its public detail page text) as a tender file in tenders/inbox/."""
    item = load_store()["items"].get(oid)
    if not item:
        raise KeyError(oid)
    try:
        item.update({k: v for k, v in parse_detail(fetcher(item["url"])).items() if v})
    except Exception:  # noqa: BLE001 - the card data alone is still useful
        pass
    from .logic import slug
    name = f"{slug(item.get('buyer') or 'tender', 24)}-{item['ref']}.md"
    fee = f"{item['document_fee_sar']:.0f} SAR" if item.get("document_fee_sar") else "Not stated"
    lines = [f"# {item.get('title') or 'Tender'}", "",
             f"**Buyer:** {item.get('buyer') or 'Not stated in the listing'}",
             f"**Buyer type:** {guess_buyer_type(item.get('buyer') or '')}",
             f"**Reference:** {item['ref']} (Etimad reference number)",
             f"**Title:** {item.get('title') or ''}",
             f"**Source:** {item['source']} public listing of an Etimad tender",
             f"**Source URL:** {item['url']}",
             f"**Published:** {item.get('published') or 'Not stated'}",
             f"**Submission:** {item.get('closes') or 'Not stated'}",
             f"**Tender type:** {item.get('tender_type') or 'Not stated'}",
             f"**Contract duration:** {item.get('contract_duration') or 'Not stated'}",
             f"**Document fee:** {fee}",
             f"**Location:** {item.get('location') or 'Not stated'}",
             f"**Activity:** {item.get('activity') or 'Not stated'}", "",
             "This file was created from a public listing found by the opportunity search. It is a summary, "
             "not the full tender documents: requested items, quantities and conditions must be confirmed from "
             "the documents bought on Etimad.", "",
             "## Listing text", "", (item.get("excerpt") or "").strip(), ""]
    path = settings.INBOX / name
    path.write_text("\n".join(lines), encoding="utf-8")
    set_status(oid, "run", inbox_file=name)
    return path
