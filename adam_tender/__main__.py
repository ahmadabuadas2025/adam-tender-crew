"""CLI: python -m adam_tender <command>.

Commands: dry-run, scout, run, list, approve, reject, web.
Nothing here submits, emails or uploads. Approval moves a folder and prints the manual next steps.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import approval, settings

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")  # Arabic text and arrows on Windows consoles

app = typer.Typer(add_completion=False, help="ADAM Tender Crew. Finds, checks, prices and drafts bids. Never submits.")
con = Console()


def _print_result(res: dict) -> None:
    color = {"pending": "green", "stopped": "red"}.get(res.get("status"), "yellow")
    con.print(f"[{color}]{res['message']}[/{color}]")
    if res.get("run_id"):
        con.print(f"Run log: outputs/runs/{res['run_id']}/")


@app.command("dry-run")
def dry_run(file: str = typer.Option("SAMPLE_tvtc_ev_lab.md", help="Tender file in tenders/inbox/"),
            pace: float = typer.Option(0.0, help="Seconds of pause per step, for watching")) -> None:
    """Run the whole flow without an LLM on the sample tender (fake prices)."""
    from .dry_run import run_dry
    _print_result(run_dry(file, pace=pace))


@app.command()
def scout(days: Optional[int] = typer.Option(None, help="Look back this many days (default TENDER_LOOKBACK_DAYS)")) -> None:
    """Search sources with the Scout agent and save a TenderList to tenders/found/."""
    from .crew import NoLLMConfigured, run_scout
    try:
        path = run_scout(days)
    except NoLLMConfigured as e:
        con.print(f"[red]{e}[/red]"); raise typer.Exit(1)
    data = json.loads(path.read_text(encoding="utf-8"))
    con.print(f"Found {len(data['tenders'])} tender(s). Saved to {path}")
    con.print(f"Next: python -m adam_tender run --found {path.name}")


@app.command()
def run(file: Optional[str] = typer.Option(None, help="Tender file in tenders/inbox/"),
        all_inbox: bool = typer.Option(False, "--all-inbox", help="Run every file in tenders/inbox/"),
        found: Optional[str] = typer.Option(None, help="TenderList JSON in tenders/found/ from the scout command")) -> None:
    """Run the 7-agent crew (needs an LLM key) and write packages to outputs/pending/."""
    from .crew import NoLLMConfigured, run_live
    from .schemas import TenderList
    jobs: list[dict] = []
    if file:
        jobs.append({"file": file})
    if all_inbox:
        jobs += [{"file": p.name} for p in sorted(settings.INBOX.iterdir()) if p.is_file() and p.suffix.lower() in
                 (".md", ".txt", ".pdf", ".docx")]
    if found:
        tl = TenderList.model_validate_json((settings.FOUND / Path(found).name).read_text(encoding="utf-8"))
        jobs += [{"tender": t} for t in tl.tenders]
    if not jobs:
        con.print("Give --file, --all-inbox or --found."); raise typer.Exit(1)
    for job in jobs:
        try:
            _print_result(run_live(**job))
        except NoLLMConfigured as e:
            con.print(f"[red]{e}[/red]"); raise typer.Exit(1)
        except Exception as e:  # noqa: BLE001 - continue with the next tender
            from .crew import friendly_error
            con.print(f"[red]{friendly_error(e)}[/red] (full error in the run's error.txt)")


@app.command("list")
def list_cmd(status: str = typer.Option("pending", help="pending | approved | rejected")) -> None:
    """List packages with recommendation and deadline."""
    rows = approval.list_packages(status)
    t = Table(title=f"{status.capitalize()} packages")
    for col in ("Package", "Recommendation", "Score", "Deadline", "Days left", "Placeholders"):
        t.add_column(col)
    for r in rows:
        t.add_row(r["package_id"], str(r.get("recommendation")), str(r.get("score", "")),
                  str(r.get("submission_deadline")), str(r.get("days_left")), str(r.get("placeholders", "")))
    con.print(t if rows else f"No {status} packages.")


@app.command()
def approve(package_id: str, by: str = typer.Option(..., "--by"), note: str = typer.Option("", "--note"),
            override: Optional[str] = typer.Option(None, "--override", help="Typed reason to approve a NO_GO")) -> None:
    """Approve a pending package. Refuses NO_GO, placeholders, incomplete quotes and passed deadlines."""
    try:
        res = approval.approve(package_id, by=by, note=note, override_reason=override)
    except approval.ApprovalError as e:
        con.print("[red]Not approved:[/red]")
        for r in e.reasons:
            con.print(f"  - {r}")
        raise typer.Exit(1)
    con.print(f"[green]Approved.[/green] Moved to {res['path']}")
    con.print("Manual next steps (the system does not submit anything):")
    for s in res["next_steps"]:
        con.print(f"  - {s}")


@app.command()
def reject(package_id: str, by: str = typer.Option(..., "--by"), reason: str = typer.Option(..., "--reason")) -> None:
    """Reject a pending package."""
    try:
        res = approval.reject(package_id, by=by, reason=reason)
    except approval.ApprovalError as e:
        con.print(f"[red]{e}[/red]"); raise typer.Exit(1)
    con.print(f"Rejected. Moved to {res['path']}")


@app.command()
def web(port: int = typer.Option(8765), host: str = typer.Option("127.0.0.1"),
        open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the dashboard in your browser")) -> None:
    """Open the dashboard: watch the agents work, read packages, approve or reject."""
    import socket
    import threading
    import webbrowser

    import uvicorn

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex((host, port)) == 0:
            con.print(f"[yellow]Port {port} is already in use.[/yellow] The dashboard may already be running: "
                      f"open http://{host}:{port}\nOr start another copy with: python -m adam_tender web --port {port + 1}")
            raise typer.Exit(1)

    from .web.app import app as web_app  # import errors show here, not inside uvicorn
    url = f"http://{host}:{port}"
    con.print(f"[green]Dashboard starting on {url}[/green]  (keep this window open; press Ctrl+C to stop)")
    if open_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(web_app, host=host, port=port, log_level="info")
    con.print("Dashboard stopped.")


if __name__ == "__main__":
    app()
