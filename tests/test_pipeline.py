"""Tests 5, 6 and 7: dry run, approval gate and the no-submit guard."""
import json
import re
from pathlib import Path

import pytest

from ttecks_tender import approval, logic
from tests.dry_run_pipeline import run_dry
from ttecks_tender.package import PACKAGE_FILES

ROOT = Path(__file__).resolve().parent.parent


def test_dry_run_writes_all_package_files(isolated_outputs):
    res = run_dry()
    assert res["status"] == "pending"
    folder = isolated_outputs / "pending" / res["package_id"]
    for name in PACKAGE_FILES + ["APPROVAL.md"]:
        assert (folder / name).is_file(), name
    for name in ["tender", "verification", "fit", "compliance", "quote", "memo"]:
        assert (folder / "data" / f"{name}.json").is_file(), name
    assert "SAMPLE - NOT A REAL TENDER" in (folder / "00_GO_NO_GO_MEMO.md").read_text(encoding="utf-8")
    # full run log
    run_dir = isolated_outputs / "runs" / res["run_id"]
    events = [json.loads(l) for l in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    finished = [e["agent"] for e in events if e["type"] == "agent_finished"]
    assert finished == ["scout", "verifier", "matcher", "compliance", "pricing", "writer", "manager"]
    assert any(e["type"] == "tool_called" for e in events)


def test_financial_numbers_match_quote(isolated_outputs):
    res = run_dry()
    folder = isolated_outputs / "pending" / res["package_id"]
    memo = json.loads((folder / "data" / "memo.json").read_text(encoding="utf-8"))
    assert memo["consistency_errors"] == []
    from ttecks_tender.schemas import PriceQuote
    quote = PriceQuote(**json.loads((folder / "data" / "quote.json").read_text(encoding="utf-8")))
    assert logic.check_financial_numbers("Total 999,999.99 SAR", quote)  # an invented number is caught


def test_scam_dry_run_goes_to_rejected(isolated_outputs):
    res = run_dry("SAMPLE_scam.md")
    assert res["status"] == "stopped"
    assert (isolated_outputs / "rejected" / res["package_id"] / "REJECTED.md").is_file()


def test_approve_refuses_with_placeholders(isolated_outputs):
    res = run_dry()
    with pytest.raises(approval.ApprovalError) as e:
        approval.approve(res["package_id"], by="Tester", note="try")
    assert any("Placeholders remain" in r for r in e.value.reasons)
    assert (isolated_outputs / "pending" / res["package_id"]).is_dir()


def test_approve_moves_clean_package(isolated_outputs):
    res = run_dry()
    folder = isolated_outputs / "pending" / res["package_id"]
    for md in folder.glob("*.md"):
        md.write_text(re.sub(r"\[PLACEHOLDER:[^\]]*\]", "filled", md.read_text(encoding="utf-8")), encoding="utf-8")
    out = approval.approve(res["package_id"], by="Tester", note="ok")
    assert (isolated_outputs / "approved" / res["package_id"]).is_dir()
    log = (isolated_outputs / "approvals.jsonl").read_text(encoding="utf-8").splitlines()
    entry = json.loads(log[-1])
    assert entry["by"] == "Tester" and entry["files"]
    assert out["next_steps"]


def test_reject_moves_package(isolated_outputs):
    res = run_dry()
    approval.reject(res["package_id"], by="Tester", reason="not now")
    assert (isolated_outputs / "rejected" / res["package_id"]).is_dir()


FORBIDDEN = [r"\bsmtplib\b", r"requests\.post", r"httpx\.post", r"urllib\.request\.urlopen\([^)]*data=",
             r"send_keys\(", r"\.submit\(\)", r"selenium", r"playwright", r"\bftplib\b"]
# Building a request with a body or a POST method is allowed only in readonly_api.py, which may only
# call a fixed list of read-only search APIs (tested below).
POST_BUILDERS = [r"method\s*=\s*['\"]POST", r"Request\([^)]*data\s*=", r"(?<!@app)\.post\(", r"requests\.request\("]
READONLY_API = "readonly_api.py"


def test_no_submit_guard():
    """The code must contain no way to email, post forms or upload (BUILD_SPEC rule 1)."""
    offenders = []
    for py in (ROOT / "ttecks_tender").rglob("*.py"):
        text = py.read_text(encoding="utf-8")
        for pat in FORBIDDEN:
            if re.search(pat, text):
                offenders.append(f"{py.relative_to(ROOT)}: {pat}")
        if py.name != READONLY_API:
            for pat in POST_BUILDERS:
                if re.search(pat, text):
                    offenders.append(f"{py.relative_to(ROOT)}: {pat} (only {READONLY_API} may send a query body)")
    js = ROOT / "ttecks_tender" / "web" / "static"
    for f in js.rglob("*.js") if js.exists() else []:
        text = f.read_text(encoding="utf-8")
        for m in re.finditer(r"fetch\(\s*['\"`]([^'\"`]+)", text):
            if not m.group(1).startswith("/api/"):
                offenders.append(f"{f.relative_to(ROOT)}: fetch to {m.group(1)}")
    assert not offenders, offenders


def test_readonly_api_refuses_other_addresses():
    import pytest
    from ttecks_tender import readonly_api
    assert set(readonly_api.ALLOWED) == {"https://mnaqasat.daall.sa/mcp", "https://google.serper.dev/search"}
    for url in ("https://tenders.etimad.sa/Tender/Submit", "https://mnaqasat.daall.sa/login", "https://example.com"):
        with pytest.raises(PermissionError):
            readonly_api.query(url, {"q": "x"})
