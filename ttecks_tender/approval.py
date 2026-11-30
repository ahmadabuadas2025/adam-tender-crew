"""Human approval gate (BUILD_SPEC section 10).

Approving only moves a folder and writes a log line. There is no submit function.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

from . import settings

STATUS_DIRS = {"pending": settings.PENDING, "approved": settings.APPROVED, "rejected": settings.REJECTED}


class ApprovalError(Exception):
    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def _meta(folder: Path) -> dict:
    p = folder / "data" / "meta.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"package_id": folder.name}


def list_packages(status: str = "pending") -> list[dict]:
    base = STATUS_DIRS[status]
    if not base.exists():
        return []
    out = []
    for folder in sorted((p for p in base.iterdir() if p.is_dir()), reverse=True):
        m = _meta(folder)
        m["status"] = status.upper()
        dl = m.get("submission_deadline")
        m["days_left"] = (date.fromisoformat(dl) - settings.today()).days if dl else None
        out.append(m)
    return out


def find_package(pkg_id: str) -> tuple[str, Path]:
    for status, base in STATUS_DIRS.items():
        if (base / pkg_id).is_dir():
            return status, base / pkg_id
    raise FileNotFoundError(f"No package named {pkg_id}")


def approval_blockers(folder: Path, override_reason: str | None = None) -> list[str]:
    reasons = []
    data = folder / "data"
    memo = json.loads((data / "memo.json").read_text(encoding="utf-8"))
    quote = json.loads((data / "quote.json").read_text(encoding="utf-8"))
    tender = json.loads((data / "tender.json").read_text(encoding="utf-8"))
    if memo["recommendation"] == "NO_GO" and not (override_reason and override_reason.strip()):
        reasons.append("The memo says NO_GO. Use --override with a typed reason to approve anyway.")
    hits = []
    for md in sorted(folder.glob("*.md")):
        if md.name == "APPROVAL.md":
            continue
        n = md.read_text(encoding="utf-8").count("[PLACEHOLDER")
        if n:
            hits.append(f"{md.name} ({n})")
    if hits:
        reasons.append("Placeholders remain in: " + ", ".join(hits))
    if not quote.get("complete"):
        reasons.append("The quote is incomplete: some lines need a T-TECKS quote.")
    dl = tender.get("submission_deadline")
    if dl and date.fromisoformat(dl) < settings.today():
        reasons.append(f"The submission deadline {dl} has passed.")
    return reasons


def _hashes(folder: Path) -> dict[str, str]:
    return {str(p.relative_to(folder)).replace("\\", "/"): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


def _log(entry: dict) -> None:
    settings.APPROVALS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(settings.APPROVALS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _set_status(folder: Path, status: str, by: str, text: str) -> None:
    ap = folder / "APPROVAL.md"
    if ap.exists():
        body = ap.read_text(encoding="utf-8").replace("status: PENDING", f"status: {status}", 1)
        body += f"\n---\n{status} by {by} at {datetime.now(timezone.utc).isoformat()}: {text}\n"
        ap.write_text(body, encoding="utf-8")
    meta_p = folder / "data" / "meta.json"
    if meta_p.exists():
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        meta.update({"status": status, "decided_by": by, "decision_note": text,
                     "decided_at": datetime.now(timezone.utc).isoformat()})
        meta_p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def approve(pkg_id: str, by: str, note: str = "", override_reason: str | None = None) -> dict:
    if not by or not by.strip():
        raise ApprovalError(["Give the approver's name with --by."])
    status, folder = find_package(pkg_id)
    if status != "pending":
        raise ApprovalError([f"Package is already {status}."])
    blockers = approval_blockers(folder, override_reason)
    if blockers:
        raise ApprovalError(blockers)
    memo = json.loads((folder / "data" / "memo.json").read_text(encoding="utf-8"))
    _set_status(folder, "APPROVED", by, note + (f" | override: {override_reason}" if override_reason else ""))
    entry = {"timestamp": datetime.now(timezone.utc).isoformat(), "action": "approve", "by": by,
             "package": pkg_id, "note": note, "override_reason": override_reason, "files": _hashes(folder)}
    _log(entry)
    dest = settings.APPROVED / pkg_id
    shutil.move(str(folder), str(dest))
    return {"package": pkg_id, "path": str(dest), "next_steps": memo.get("next_human_steps", [])}


def reject(pkg_id: str, by: str, reason: str) -> dict:
    if not by or not by.strip() or not reason or not reason.strip():
        raise ApprovalError(["Give a name with --by and a reason with --reason."])
    status, folder = find_package(pkg_id)
    if status != "pending":
        raise ApprovalError([f"Package is already {status}."])
    _set_status(folder, "REJECTED", by, reason)
    _log({"timestamp": datetime.now(timezone.utc).isoformat(), "action": "reject", "by": by, "package": pkg_id,
          "reason": reason, "files": _hashes(folder)})
    dest = settings.REJECTED / pkg_id
    if dest.exists():
        shutil.rmtree(dest)
    shutil.move(str(folder), str(dest))
    return {"package": pkg_id, "path": str(dest)}
