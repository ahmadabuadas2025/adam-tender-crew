"""Run log: every run writes inputs, agent outputs and tool calls to outputs/runs/<run_id>/.

events.jsonl is append-only. The web dashboard tails it to show agents working live,
so CLI runs and web runs look the same.
"""
from __future__ import annotations

import contextvars
import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from . import settings

# The active run for the current thread/context, so tools can log their calls.
_current: contextvars.ContextVar["RunLog | None"] = contextvars.ContextVar("current_run", default=None)
# Fallback for tools that CrewAI runs on worker threads (contextvars do not follow them).
_last_entered: "RunLog | None" = None

AGENTS = [
    ("scout", "Tender Scout"),
    ("verifier", "Buyer & Tender Verifier"),
    ("matcher", "Product Fit Matcher"),
    ("compliance", "Compliance & Eligibility Officer"),
    ("pricing", "Pricing Analyst"),
    ("writer", "Proposal Writer"),
    ("manager", "Bid Manager"),
]


def _default(o: Any) -> Any:
    if isinstance(o, BaseModel):
        return o.model_dump(mode="json")  # nested models stay structured, not str()
    return str(o)


def _jsonable(obj: Any) -> Any:
    return json.loads(json.dumps(obj, default=_default, ensure_ascii=False))


class RunLog:
    def __init__(self, mode: str, label: str = "", run_id: str | None = None):
        settings.ensure_dirs()
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run_id = run_id or f"{stamp}-{mode}-{uuid.uuid4().hex[:6]}"
        self.dir: Path = settings.RUNS / self.run_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.mode = mode
        self.label = label
        self._lock = threading.Lock()
        self._seq = 0
        self._token = None
        self.active_agent: str | None = None
        self.last_quote = None  # set by PricingCalculatorTool so the crew uses the tool's exact numbers
        self.source_text: str | None = None  # original tender wording, scanned by the buyer check
        self.write_json("run.json", {"run_id": self.run_id, "mode": mode, "label": label,
                                     "started": datetime.now(timezone.utc).isoformat()})

    # context management so tools can find the active run
    def __enter__(self) -> "RunLog":
        global _last_entered
        self._token = _current.set(self)
        _last_entered = self
        return self

    def __exit__(self, *exc) -> None:
        global _last_entered
        if self._token is not None:
            _current.reset(self._token)
        if _last_entered is self:
            _last_entered = None

    def emit(self, type: str, message: str = "", agent: str | None = None, **data: Any) -> dict:
        with self._lock:
            self._seq += 1
            event = {"seq": self._seq, "ts": datetime.now(timezone.utc).isoformat(), "run_id": self.run_id,
                     "type": type, "agent": agent, "message": message, "data": _jsonable(data)}
            with open(self.dir / "events.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def write_json(self, name: str, obj: Any) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_jsonable(obj), ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def write_text(self, name: str, text: str) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


def current() -> RunLog | None:
    return _current.get() or _last_entered


def bind(run: RunLog | None):
    """Bind a run in another thread (contextvars do not cross threads)."""
    return _current.set(run)


def read_events(run_id: str, after: int = 0) -> list[dict]:
    path = settings.RUNS / run_id / "events.jsonl"
    if not path.exists():
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue  # partially written line; picked up next poll
            if ev.get("seq", 0) > after:
                out.append(ev)
    return out
