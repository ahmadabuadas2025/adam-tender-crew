"""Opportunity search: finds Saudi tenders from the last 1, 7 or 30 days without using an LLM.

Source: mnaqasat.daall.sa, a public site that mirrors every Etimad tender. It offers a public,
read-only search API (MCP over HTTP, no key, 60 requests a minute); its terms ask automated tools to
use that API rather than pull pages in bulk. Etimad itself shows a CAPTCHA, so it is linked, never
fetched.

How it works:
1. Ask the search API for each query in knowledge/tender_keywords.yaml (mechatronics, electrical,
   electronics, renewable, automotive and lab words). Each returns up to 20 open tenders.
2. Read the "open now" list on about 50 education buyer pages (universities, colleges, TVTC,
   institutes, Royal Commission), filter the titles locally, and read detail pages only for matches.
3. Read the newest-first public list (/tenders, about 5 pages) so nothing new is missed.
4. Score each tender 0-100 for T-TECKS training equipment and keep those published in the window.
   Nothing is sent anywhere except the search words.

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
USER_AGENT = "Mozilla/5.0 (compatible; TTECKS-Tender-Desk/0.3; read-only tender research)"
PAGE_DELAY_S = 1.5
MAX_PAGES = 10  # the public list stops after about 5 pages

AR_MONTHS = {"يناير": 1, "فبراير": 2, "مارس": 3, "أبريل": 4, "ابريل": 4, "مايو": 5, "يونيو": 6, "يوليو": 7,
             "أغسطس": 8, "اغسطس": 8, "سبتمبر": 9, "أكتوبر": 10, "اكتوبر": 10, "نوفمبر": 11, "ديسمبر": 12}

# Relevance vocabulary lives in knowledge/tender_keywords.yaml.
_AR_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})


def norm(text: str) -> str:
    """Lowercase and fold Arabic spelling variants so keyword matching is forgiving."""
    return re.sub(r"[ً-ْـ]", "", (text or "").lower()).translate(_AR_FOLD)


def keywords() -> dict:
    raw = settings.load_yaml("tender_keywords.yaml")
    terms = lambda xs: [(w, norm(w)) for w in xs or []]  # noqa: E731
    return {"families": {name: terms(ws) for name, ws in (raw.get("families") or {}).items()},
            **{k: terms(raw.get(k)) for k in ("training", "education_buyers", "supply", "off_topic",
                                                "science_medical", "good_activities")},
            "priority_families": set(raw.get("priority_families") or [])}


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


def education_agencies(fetcher=fetch) -> list[str]:
    """Page addresses of universities, colleges, TVTC, institutes and Royal Commission bodies."""
    cfg = settings.load_yaml("tender_keywords.yaml")
    pats = [re.compile(x) for x in cfg.get("education_agency_patterns") or []]
    skip = cfg.get("education_agency_exclude") or []
    xml = fetcher(f"{SITE}/sitemaps/agencies.xml")
    out = []
    for url in re.findall(r"<loc>([^<]*/agencies/[^<]+)</loc>", xml):
        slug = url.rsplit("/", 1)[-1]
        if any(p.search(slug) for p in pats) and not any(s in slug for s in skip):
            out.append(url)
    return list(dict.fromkeys(out))


def parse_agency_open(page_html: str, url: str = "") -> list[dict]:
    """The "open now" tenders listed on one buyer page (title, activity, city, deadline; no publish date)."""
    body = re.sub(r"(?is)<script.*?</script>", " ", page_html)
    m = re.search(r"<h2[^>]*>([^<]*)المفتوحة الآن</h2>\s*<ul[^>]*>(.*?)</ul>", body, re.S)
    if not m:
        return []
    buyer = re.sub(r"^\s*منافسات\s*", "", _text(m.group(1))).strip() or None
    out = []
    for ref, title, meta in re.findall(r'<li[^>]*><a[^>]*href="/tender/(\d{6,14})"[^>]*>(.*?)</a>\s*<span[^>]*>(.*?)</span>',
                                       m.group(2), re.S):
        title = re.sub(r"\s*—\s*رقم\s*\d+\s*$", "", _text(title))
        parts = [x.strip() for x in _text(meta).split("·")]
        closes = re.search(r"(\d{4}-\d{2}-\d{2})", parts[-1] if parts else "")
        out.append({"id": ref, "ref": ref, "title": title, "url": f"{SITE}/tender/{ref}", "buyer": buyer,
                    "published": None, "closes": closes.group(1) if closes else None,
                    "activity": parts[0] if len(parts) > 1 else None,
                    "location": parts[1] if len(parts) > 2 else None, "tags": [], "source": "mnaqasat.daall.sa",
                    "agency_url": url})
    return out


def load_cache() -> dict:
    p = settings.FOUND / "tender_cache.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_cache(cache: dict) -> None:
    settings.FOUND.mkdir(parents=True, exist_ok=True)
    (settings.FOUND / "tender_cache.json").write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")


class SearchAPI:
    """Minimal client for mnaqasat's public read-only MCP endpoint (JSON-RPC over HTTP POST)."""

    URL = f"{SITE}/mcp"
    MIN_INTERVAL_S = 1.1  # the site allows 60 requests a minute

    def __init__(self, timeout: int = 30):
        self.timeout, self.session, self._n, self._last = timeout, None, 0, 0.0

    def _post(self, method: str, params: dict | None = None, notify: bool = False) -> Any:
        wait = self.MIN_INTERVAL_S - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._n += 1
        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method, **({"params": params} if params else {})}
        if not notify:
            body["id"] = self._n
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "User-Agent": USER_AGENT}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        req = urllib.request.Request(self.URL, data=json.dumps(body).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            self._last = time.monotonic()
            self.session = r.headers.get("Mcp-Session-Id") or self.session
            raw, ctype = r.read().decode("utf-8", "replace"), r.headers.get("Content-Type") or ""
        if notify:
            return None
        if "event-stream" in ctype:
            raw = "\n".join(line[5:].strip() for line in raw.splitlines() if line.startswith("data:"))
        msg = json.loads(raw)
        if "error" in msg:
            raise RuntimeError(f"search API error: {msg['error']}")
        return msg["result"]

    def connect(self) -> None:
        self._post("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                  "clientInfo": {"name": "ttecks-tender-desk", "version": "0.3"}})
        self._post("notifications/initialized", notify=True)

    def search(self, query: str, limit: int = 20) -> list[dict]:
        """Open tenders matching `query`, mapped to the same fields as a listing card."""
        if self._n == 0:
            self.connect()
        res = self._post("tools/call", {"name": "search_tenders",
                                        "arguments": {"query": query, "open_only": True, "limit": limit}})
        data = res.get("structuredContent")
        if data is None:
            data = json.loads(next((c["text"] for c in res.get("content", []) if c.get("type") == "text"), "{}"))
        return [api_item(i) for i in data.get("items", []) if i.get("reference_no")]


def api_item(i: dict) -> dict:
    ref = str(i["reference_no"])
    return {"id": ref, "ref": ref, "title": (i.get("name") or "").strip(), "url": i.get("url") or f"{SITE}/tender/{ref}",
            "buyer": i.get("agency"), "published": (i.get("publish_date") or "")[:10] or None,
            "closes": (i.get("closes_at") or "")[:10] or None, "activity": i.get("activity"),
            "tender_type": i.get("tender_type"), "tags": [], "source": "mnaqasat.daall.sa"}


# ---------------------------------------------------------------- scoring
def relevance(item: dict, kw: dict | None = None) -> tuple[int, list[str], list[str]]:
    """Score 0-100 for T-TECKS training equipment. Returns (score, matched words, product families).

    Strong (55+) needs both a training-lab word and a T-TECKS product family word. The site's own topic
    tags are broad ("medical and laboratories"), so they are not scored.
    """
    kw = kw or keywords()
    blob = " " + norm(" ".join(str(item.get(k) or "") for k in ("title", "activity", "buyer"))) + " "
    hits = lambda terms: [w.strip() for w, n in terms if n in blob]  # noqa: E731
    fams = {name: hits(terms) for name, terms in kw["families"].items()}
    fams = {k: v for k, v in fams.items() if v}
    train, edu, sup = hits(kw["training"]), hits(kw["education_buyers"]), hits(kw["supply"])
    off, sci = hits(kw["off_topic"]), hits(kw["science_medical"])
    good_act = any(n in norm(item.get("activity") or "") for _, n in kw["good_activities"])
    priority = bool(edu) and any(f in kw.get("priority_families", ()) for f in fams)
    score = (30 * bool(train) + (25 if fams else 0) + 10 * (len(fams) > 1) + 20 * bool(edu) + 10 * bool(sup)
             + 10 * priority + 5 * good_act - 40 * bool(off) - 40 * bool(sci))
    if not train:
        score = min(score, 25)  # product words without any lab or training word: a normal purchase
    elif not fams:
        score = min(score, 35 if edu else 25)  # a teaching lab, product unclear: "possible" for education buyers
    words = list(dict.fromkeys(train + [w for ws in fams.values() for w in ws] + edu))
    return max(0, min(100, score)), words, sorted(fams)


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
def discover(days: int = 7, run: RunLog | None = None, fetcher=fetch, searcher=None,
             delay: float = PAGE_DELAY_S) -> dict:
    """Find open tenders published in the last `days` (1, 7 or 30) that may fit T-TECKS, and score them.

    `searcher(query) -> list[card]` defaults to mnaqasat's public search API; tests pass a fake one.
    """
    if days not in WINDOWS:
        raise ValueError("days must be 1, 7 or 30")
    settings.ensure_dirs()
    run = run or RunLog("discover", label=f"Last {days} day{'s' if days > 1 else ''}")
    today = settings.today()
    since = today - timedelta(days=days - 1)  # "last 1 day" = published today
    kw = keywords()
    queries = settings.load_yaml("tender_keywords.yaml").get("search_queries") or []
    searcher = searcher or SearchAPI().search
    in_window = lambda c: bool(c.get("published")) and date.fromisoformat(c["published"]) >= since  # noqa: E731
    with run:
        run.active_agent = "scout"
        run.emit("run_started", f"Searching Saudi tenders published since {since} (no LLM)", mode="discover",
                 days=days)
        run.emit("agent_started", "Tender Scout started", agent="scout",
                 task=f"Search {len(queries)} T-TECKS keywords and the newest tender list back to {since}")
        found: dict[str, dict] = {}
        seen = 0

        # 1. Keyword search through the site's public API.
        api_ok = 0
        for n, q in enumerate(queries, 1):
            run.emit("tool_called", f"search: {q}", agent="scout", tool="search_tenders", args={"query": q})
            try:
                cards = searcher(q)
                api_ok += 1
            except Exception as e:  # noqa: BLE001 - one failed query should not stop the search
                run.emit("tool_result", f"Search '{q}' failed: {str(e)[:120]}", agent="scout", tool="search_tenders")
                if n >= 3 and api_ok == 0:
                    break  # the API is down: fall back to the newest list only
                continue
            seen += len(cards)
            hits = [c for c in cards if in_window(c)]
            for c in hits:
                found.setdefault(c["id"], c)
            run.emit("tool_result", f"'{q}': {len(cards)} open, {len(hits)} published in the window", agent="scout",
                     tool="search_tenders", progress=[n, len(queries)])

        # 2. The "open now" list on each university, college, TVTC and Royal Commission page. Titles are
        #    filtered with the T-TECKS keywords first; only matching tenders get their detail page read
        #    (for the publish date), so the search stays short.
        try:
            agencies = education_agencies(fetcher)
        except Exception as e:  # noqa: BLE001
            agencies = []
            run.emit("tool_result", f"Could not read the buyer list: {str(e)[:120]}", agent="scout",
                     tool="read_buyer_pages")
        run.emit("tool_called", f"read {len(agencies)} education buyer pages", agent="scout",
                 tool="read_buyer_pages", args={"buyers": len(agencies)})
        candidates: dict[str, dict] = {}
        for n, url in enumerate(agencies, 1):
            try:
                cards = parse_agency_open(fetcher(url), url)
            except Exception:  # noqa: BLE001 - skip one unreadable page
                cards = []
            seen += len(cards)
            for c in cards:
                if c["id"] not in found and relevance(c, kw)[0] >= 30:
                    candidates.setdefault(c["id"], c)
            if n % 10 == 0 or n == len(agencies):
                run.emit("tool_result", f"Read {n} of {len(agencies)} buyer pages; {len(candidates)} possible "
                         f"T-TECKS tenders so far", agent="scout", tool="read_buyer_pages", progress=[n, len(agencies)])
            time.sleep(delay)
        cache = load_cache()
        for ref, c in candidates.items():
            if ref not in cache:
                try:
                    cache[ref] = {k: v for k, v in parse_detail(fetcher(c["url"]), ref).items() if k != "excerpt"}
                except Exception:  # noqa: BLE001
                    cache[ref] = {}
                time.sleep(delay)
            c.update({k: v for k, v in cache[ref].items() if v and k in ("published", "closes", "buyer", "location",
                                                                          "document_fee_sar", "tender_type")})
            if in_window(c):
                found.setdefault(ref, c)
        save_cache(cache)

        # 3. The newest-first public list, so brand-new tenders are never missed.
        for page in range(1, MAX_PAGES + 1):
            url = f"{SITE}/tenders" + (f"?page={page}" if page > 1 else "")
            run.emit("tool_called", "read_tender_list", agent="scout", tool="read_tender_list", args={"page": page})
            try:
                cards = parse_cards(fetcher(url))
            except Exception as e:  # noqa: BLE001
                run.emit("tool_result", f"Could not read page {page}: {str(e)[:120]}", agent="scout",
                         tool="read_tender_list")
                if page == 1 and not api_ok:
                    raise
                break
            if not cards:
                break
            seen += len(cards)
            hits = [c for c in cards if in_window(c)]
            for c in hits:
                found.setdefault(c["id"], c)
            run.emit("tool_result", f"Newest list page {page}: {len(hits)} of {len(cards)} in the window",
                     agent="scout", tool="read_tender_list")
            dated = [c for c in cards if c["published"]]
            if dated and all(date.fromisoformat(c["published"]) < since for c in dated):
                break
            time.sleep(delay)

        old = load_store().get("items", {})
        items: dict[str, dict] = {}
        for oid, c in found.items():
            if c.get("closes") and date.fromisoformat(c["closes"]) < today:
                continue
            score, words, fams = relevance(c, kw)
            prev = old.get(oid, {})
            c.update(score=score, tier=tier(score), matched_words=words, families=fams,
                     found_at=prev.get("found_at", _now_iso()),
                     days_left=(date.fromisoformat(c["closes"]) - today).days if c.get("closes") else None,
                     status=prev.get("status", "new"), run_id=prev.get("run_id"), inbox_file=prev.get("inbox_file"))
            items[oid] = c
        store = {"updated": _now_iso(), "days": days, "since": since.isoformat(), "queries": len(queries),
                 "total_in_window": len(items), "items": items}
        save_store(store)
        counts = {t: sum(1 for i in items.values() if i["tier"] == t) for t in ("high", "medium", "low")}
        msg = (f"Checked {len(items)} open tenders from the last {days} day(s): {counts['high']} strong fit, "
               f"{counts['medium']} possible.")
        run.emit("agent_finished", msg, agent="scout", stamp=f"{counts['high'] + counts['medium']} relevant",
                 tone="ok" if counts["high"] else "warn", output={"counts": counts, "days": days, "read": len(items)})
        run.emit("run_finished", msg, status="done", counts=counts)
    return store | {"run_id": run.run_id}


def list_opportunities(include_hidden: bool = False, min_tier: str = "medium") -> list[dict]:
    """Saved opportunities, re-scored with the current keyword list so edits apply without a new search."""
    order = {"high": 0, "medium": 1, "low": 2}
    kw = keywords()
    items = []
    for i in load_store().get("items", {}).values():
        score, words, fams = relevance(i, kw)
        i = i | {"score": score, "tier": tier(score), "matched_words": words, "families": fams}
        if (include_hidden or i.get("status") != "hidden") and order[i["tier"]] <= order[min_tier]:
            items.append(i)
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
    name = f"tender-{item['ref']}.md"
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
