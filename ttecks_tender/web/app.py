"""Local dashboard: watch the 7 agents work, read packages, approve or reject.

Runs on 127.0.0.1 only by default. It has no submit, email or upload function: approving here
does exactly what the CLI approve command does (moves a folder and logs a line).
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

import markdown
import yaml
from fastapi import Body, FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import ai_match, private_search, approval, discovery, events, settings
from ..package import PACKAGE_FILES

STATIC = Path(__file__).parent / "static"
SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,160}$")
DOC_TITLES = {"00_GO_NO_GO_MEMO.md": "Go / no-go memo", "01_cover_letter.md": "Cover letter",
              "02_technical_proposal.md": "Technical proposal", "03_financial_proposal.md": "Financial proposal",
              "04_compliance_matrix.md": "Compliance matrix", "05_arabic_summary.md": "Arabic summary",
              "APPROVAL.md": "Approval checklist", "REJECTED.md": "Why it was stopped"}

app = FastAPI(title="T-TECKS Tender Desk", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
_threads: dict[str, threading.Thread] = {}


@app.middleware("http")
async def no_cache(request, call_next):
    """Local tool: always serve fresh files so edits show on reload."""
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


RTL_OPEN = '<div dir="rtl" lang="ar" markdown="1">'
RTL_TOKEN, RTL_END_TOKEN = "@@RTL_OPEN@@", "@@RTL_END@@"


def _md(text: str) -> str:
    """Render package markdown. Raw HTML from tender text is escaped; only our RTL wrapper is kept."""
    text = text.replace(RTL_OPEN, RTL_TOKEN).replace("</div>", RTL_END_TOKEN)
    text = text.replace("<", "&lt;")
    text = text.replace(RTL_TOKEN, RTL_OPEN).replace(RTL_END_TOKEN, "</div>")
    return markdown.markdown(text, extensions=["tables", "fenced_code", "md_in_html", "sane_lists"])


def _safe(pkg_id: str) -> str:
    if not SAFE_ID.match(pkg_id):
        raise HTTPException(400, "Bad id")
    return pkg_id


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/api/overview")
def overview() -> dict:
    with open(Path(__file__).parent.parent / "config" / "agents.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    agents = [{"key": k, "name": name, "role": cfg[k]["role"], "goal": " ".join(cfg[k]["goal"].split()),
               "tools": cfg[k].get("tools", [])} for k, name in events.AGENTS]
    inbox = [{"name": p.name, "size": p.stat().st_size}
             for p in sorted(settings.INBOX.iterdir()) if p.is_file() and not p.name.startswith(".")]
    chain = [{"provider": c["provider"], "model": c["model"]} for c in settings.llm_candidates()]
    counts = {s: len(approval.list_packages(s)) for s in ("pending", "approved", "rejected")}
    store = discovery.load_store()
    return {"agents": agents, "inbox": inbox, "llm": chain, "counts": counts, "today": settings.today().isoformat(),
            "opportunities": {"updated": store.get("updated"), "days": store.get("days"),
                              "count": len(discovery.list_opportunities())}}


def _background(run: events.RunLog, fn) -> dict:
    def work() -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - the run log already holds the error event
            if not any(ev["type"] == "run_finished" for ev in events.read_events(run.run_id)):
                from ..crew import friendly_error
                run.emit("error", friendly_error(e))
                run.emit("run_finished", friendly_error(e), status="error")

    t = threading.Thread(target=work, daemon=True, name=f"run-{run.run_id}")
    _threads[run.run_id] = t
    t.start()
    return {"run_id": run.run_id}


def _start_crew(file: str) -> dict:
    if not settings.llm_candidates():
        raise HTTPException(400, "No LLM key in .env. Add GROQ_API_KEY, GEMINI_API_KEY or OPENROUTER_API_KEY.")
    run = events.RunLog("live", label=file)

    def go() -> None:
        from ..crew import run_live
        run_live(file=file, run=run)
    return _background(run, go)


@app.post("/api/runs")
def start_run(payload: dict = Body(...)) -> dict:
    file = Path(str(payload.get("file") or "")).name
    if not file or not (settings.INBOX / file).is_file():
        raise HTTPException(400, "Choose a file from the inbox")
    return _start_crew(file)


@app.post("/api/discover")
def start_discover(payload: dict = Body(...)) -> dict:
    days = int(payload.get("days", 7))
    if days not in discovery.WINDOWS:
        raise HTTPException(400, "days must be 1, 7 or 30")
    busy = [k for k, t in _threads.items() if "discover" in k and t.is_alive()]
    if busy:
        return {"run_id": busy[0], "already_running": True}
    run = events.RunLog("discover", label=f"Opportunity search, last {days} day{'s' if days > 1 else ''}")
    use_ai, private = bool(payload.get("ai", True)), bool(payload.get("private", True))
    return _background(run, lambda: discovery.discover(days, run=run, use_ai=use_ai, include_private=private))


@app.get("/api/opportunities")
def opportunities(tier: str = "high", hidden: bool = False, sector: str = "all") -> dict:
    store = discovery.load_store()
    sector = sector if sector in ("government", "private", "unknown") else "all"
    everything = discovery.list_opportunities(include_hidden=hidden, min_tier="low", sector=sector)
    best = everything[0] if everything else None
    if tier == "low":  # "weaker matches": everything with some signal, closest first
        items = [i for i in everything if (i.get("score") or 0) >= 20][:60]
    else:
        items = [i for i in everything if i["tier"] == "high"]
    for i in items:
        i.pop("excerpt", None)
        if i.get("closes"):
            from datetime import date as _d
            i["days_left"] = (_d.fromisoformat(i["closes"]) - settings.today()).days
    return {"updated": store.get("updated"), "days": store.get("days"), "since": store.get("since"),
            "total_in_window": store.get("total_in_window"), "items": items,
            "best": {k: best.get(k) for k in ("title", "score", "buyer", "url")} if best else None,
            "similar_past": store.get("similar_past") or [], "ai": store.get("ai", False),
            "private": store.get("private", False),
            "can_ai": ai_match.available(), "can_private": private_search.enabled()}


@app.post("/api/opportunities/{oid}/hide")
def hide_opportunity(oid: str, payload: dict = Body(default={})) -> dict:
    try:
        return discovery.set_status(_safe(oid), "new" if payload.get("undo") else "hidden")
    except KeyError:
        raise HTTPException(404, "No such opportunity")


@app.post("/api/opportunities/{oid}/run")
def run_opportunity(oid: str) -> dict:
    try:
        path = discovery.to_inbox(_safe(oid))
    except KeyError:
        raise HTTPException(404, "No such opportunity")
    res = _start_crew(path.name)
    discovery.set_status(oid, "run", run_id=res["run_id"], inbox_file=path.name)
    return res | {"file": path.name}


@app.post("/api/llm/check")
def llm_check() -> list[dict]:
    from ..crew import check_providers
    return check_providers()


@app.get("/api/runs")
def list_runs(limit: int = 15) -> list[dict]:
    out = []
    if not settings.RUNS.exists():
        return out
    for d in sorted((p for p in settings.RUNS.iterdir() if p.is_dir()), reverse=True)[:limit]:
        meta = json.loads((d / "run.json").read_text(encoding="utf-8")) if (d / "run.json").exists() else {}
        evs = events.read_events(d.name)
        fin = next((e for e in reversed(evs) if e["type"] == "run_finished"), None)
        out.append({**meta, "run_id": d.name, "finished": bool(fin), "message": fin["message"] if fin else "Running",
                    "status": (fin or {}).get("data", {}).get("status")})
    return out


@app.get("/api/runs/{run_id}/events")
def run_events(run_id: str, after: int = 0) -> dict:
    _safe(run_id)
    evs = events.read_events(run_id, after)
    alive = run_id in _threads and _threads[run_id].is_alive()
    return {"events": evs, "alive": alive}


@app.get("/api/packages")
def packages() -> dict:
    return {s: approval.list_packages(s) for s in ("pending", "approved", "rejected")}


@app.get("/api/packages/{pkg_id}")
def package(pkg_id: str) -> dict:
    try:
        status, folder = approval.find_package(_safe(pkg_id))
    except FileNotFoundError:
        raise HTTPException(404, "No such package")
    docs = []
    for name in PACKAGE_FILES + ["APPROVAL.md", "REJECTED.md"]:
        p = folder / name
        if p.exists():
            text = p.read_text(encoding="utf-8")
            docs.append({"name": name, "title": DOC_TITLES.get(name, name), "html": _md(text),
                         "placeholders": text.count("[PLACEHOLDER"), "rtl": name.startswith("05_")})
    data = {}
    for p in (folder / "data").glob("*.json"):
        data[p.stem] = json.loads(p.read_text(encoding="utf-8"))
    blockers = approval.approval_blockers(folder) if status == "pending" and (folder / "data" / "memo.json").exists() else []
    return {"status": status, "docs": docs, "data": data, "blockers": blockers}


@app.post("/api/packages/{pkg_id}/approve")
def approve(pkg_id: str, payload: dict = Body(...)):
    try:
        return approval.approve(_safe(pkg_id), by=str(payload.get("by", "")), note=str(payload.get("note", "")),
                                override_reason=payload.get("override_reason") or None)
    except approval.ApprovalError as e:
        return JSONResponse({"reasons": e.reasons}, status_code=409)
    except FileNotFoundError:
        raise HTTPException(404, "No such package")


@app.post("/api/packages/{pkg_id}/reject")
def reject(pkg_id: str, payload: dict = Body(...)):
    try:
        return approval.reject(_safe(pkg_id), by=str(payload.get("by", "")), reason=str(payload.get("reason", "")))
    except approval.ApprovalError as e:
        return JSONResponse({"reasons": e.reasons}, status_code=409)
    except FileNotFoundError:
        raise HTTPException(404, "No such package")


@app.get("/api/catalog")
def catalog(q: str = "") -> dict:
    from ..tools.catalog_search import load_catalog, search_catalog
    prices = {}
    try:
        from ..tools.pricing import load_price_list
        prices = load_price_list()
    except Exception:  # noqa: BLE001
        pass
    products = [{**p, "has_price": bool((prices.get(p["id"]) or {}).get("ttecks_unit_cost_usd"))} for p in load_catalog()]
    results = search_catalog(q, top_k=6) if q.strip() else []
    return {"products": products, "results": results}
