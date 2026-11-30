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

from .. import approval, events, settings
from ..package import PACKAGE_FILES

STATIC = Path(__file__).parent / "static"
SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,160}$")
DOC_TITLES = {"00_GO_NO_GO_MEMO.md": "Go / no-go memo", "01_cover_letter.md": "Cover letter",
              "02_technical_proposal.md": "Technical proposal", "03_financial_proposal.md": "Financial proposal",
              "04_compliance_matrix.md": "Compliance matrix", "05_arabic_summary.md": "Arabic summary",
              "APPROVAL.md": "Approval checklist", "REJECTED.md": "Why it was stopped"}

app = FastAPI(title="ADAM Tender Desk", docs_url=None, redoc_url=None)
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
    inbox = [{"name": p.name, "size": p.stat().st_size, "sample": p.name.upper().startswith("SAMPLE")}
             for p in sorted(settings.INBOX.iterdir()) if p.is_file()]
    llm = settings.llm_settings()
    counts = {s: len(approval.list_packages(s)) for s in ("pending", "approved", "rejected")}
    return {"agents": agents, "inbox": inbox, "llm": {"provider": llm.get("provider"), "model": llm.get("model")},
            "counts": counts, "today": settings.today().isoformat()}


@app.post("/api/runs")
def start_run(payload: dict = Body(...)) -> dict:
    file = Path(str(payload.get("file") or "")).name
    mode = payload.get("mode", "dry")
    pace = float(payload.get("pace", 0.9))
    if not file or not (settings.INBOX / file).is_file():
        raise HTTPException(400, "Choose a file from the inbox")
    if mode == "live" and not settings.llm_settings():
        raise HTTPException(400, "No LLM key in .env. Use a dry run, or add ANTHROPIC_API_KEY or OPENROUTER_API_KEY.")
    run = events.RunLog(mode, label=file)

    def work() -> None:
        try:
            if mode == "live":
                from ..crew import run_live
                run_live(file=file, run=run)
            else:
                from ..dry_run import run_dry
                run_dry(file, pace=max(0.0, min(pace, 3.0)), run=run)
        except Exception as e:  # noqa: BLE001 - the run log already holds the error event
            if not any(ev["type"] == "run_finished" for ev in events.read_events(run.run_id)):
                run.emit("error", f"Run failed: {e}")
                run.emit("run_finished", f"Run failed: {e}", status="error")

    t = threading.Thread(target=work, daemon=True, name=f"run-{run.run_id}")
    _threads[run.run_id] = t
    t.start()
    return {"run_id": run.run_id}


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
