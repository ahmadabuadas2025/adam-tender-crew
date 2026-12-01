"""AI match check: a language model rates how closely each candidate tender fits T-TECKS's work.

The keyword score is fast and free but literal. The model reads the title (and the web snippet for
private-sector results) the way a T-TECKS sales engineer would, and returns a match % and a short
reason. To keep it cheap, only candidates the keywords already found plausible are sent, in
batches of 20 titles (about 3,000 tokens a batch). It uses the same model chain as the crew
(LLM_PROVIDERS in .env). If no model is available, the keyword scores are kept unchanged.
"""
from __future__ import annotations

import json
import re
import time

from . import settings

BATCH = 20

PROFILE = (
    "T-TECKS (Amman, Jordan) designs and manufactures educational lab trainers and fits out complete "
    "teaching labs for universities, technical colleges, TVTC and vocational institutes. Families: "
    "mechatronics, PLC and industrial automation, pneumatics and hydraulics, educational robot arms, "
    "process control; electrical machines, transformers, VFD, power electronics, electrical "
    "installations, smart home; electronics, digital logic, microcontrollers, microprocessors, FPGA, "
    "IoT, embedded systems; renewable energy (solar PV, wind, fuel cells, solar thermal); automotive, "
    "EV and hybrid trainers, engine trainers; HVAC and refrigeration trainers. It also supplies data "
    "acquisition software, curriculum, installation, commissioning and instructor training, and custom "
    "trainers. It does NOT make medical, chemistry, biology or physics research instruments, computers, "
    "IT or networks, lab furniture, consumables, spare parts, vehicles, building works or maintenance "
    "services."
)

INSTRUCTIONS = (
    "Rate each item for how closely it matches work T-TECKS could bid for.\n"
    "100 = fitting out a mechatronics, electrical or electronics training lab for a university or "
    "technical institute. 80 = supplying training equipment or trainers in one of T-TECKS's families. "
    "50 = a teaching lab or training centre purchase where T-TECKS might supply part. 20 = lab related "
    "but not T-TECKS products. 0 = unrelated.\n"
    "For web results (source is not mnaqasat) also decide whether it is a real, current request to buy "
    "(tender, RFQ, RFP, call for suppliers) in Saudi Arabia or the Gulf, not a news story, product page, "
    "job advert or past award.\n"
    "Return only a JSON array, one object per item, no other text: "
    '[{"id": "...", "match": 0-100, "opportunity": true/false, '
    '"sector": "government" | "private" | "unknown", "buyer": "name or null", '
    '"reason": "max 15 words, English"}]'
)


def available() -> bool:
    return bool(settings.llm_candidates())


def _items_text(items: list[dict]) -> str:
    rows = []
    for c in items:
        row = {"id": c["id"], "title": (c.get("title") or "")[:220], "buyer": c.get("buyer"),
               "source": c.get("source")}
        if c.get("snippet"):
            row["snippet"] = c["snippet"][:260]
        rows.append(row)
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)


def _parse(text: str) -> list[dict]:
    m = re.search(r"\[.*\]", text or "", re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    return [d for d in data if isinstance(d, dict) and d.get("id")]


def _ask(prompt: str, run=None) -> str:
    """Call the first model in the chain that still has quota."""
    from .crew import build_llm, is_provider_exhausted  # heavy import, only when the AI check runs
    last: Exception | None = None
    for cfg in settings.llm_candidates():
        try:
            return str(build_llm(cfg | {"max_tokens": 2500}).call(prompt))
        except Exception as e:  # noqa: BLE001
            if not is_provider_exhausted(e):
                raise
            last = e
            if run:
                run.emit("tool_result", f"{cfg['provider']} is out of quota; trying the next model", agent="scout",
                         tool="ai_match")
    raise RuntimeError(f"no model available: {last}")


def rate(items: list[dict], run=None, ask=None, pause: float = 2.0) -> dict[str, dict]:
    """{id: {match, opportunity, sector, buyer, reason}} for the items the model rated."""
    ask = ask or (lambda p: _ask(p, run))
    out: dict[str, dict] = {}
    batches = [items[i:i + BATCH] for i in range(0, len(items), BATCH)]
    for n, batch in enumerate(batches, 1):
        if run:
            run.emit("tool_called", f"AI match check, batch {n} of {len(batches)}", agent="scout", tool="ai_match",
                     args={"items": len(batch)})
        prompt = f"{PROFILE}\n\n{INSTRUCTIONS}\n\nItems (one JSON object per line):\n{_items_text(batch)}"
        try:
            rated = _parse(ask(prompt))
        except Exception as e:  # noqa: BLE001 - keep the keyword scores for this batch
            if run:
                run.emit("tool_result", f"AI check skipped: {str(e)[:140]}", agent="scout", tool="ai_match")
            break
        ids = {c["id"] for c in batch}
        for r in rated:
            if str(r["id"]) in ids:
                try:
                    match = max(0, min(100, int(r.get("match", 0))))
                except (TypeError, ValueError):
                    continue
                out[str(r["id"])] = {"match": match, "opportunity": bool(r.get("opportunity", True)),
                                     "sector": r.get("sector") or "unknown", "buyer": r.get("buyer"),
                                     "reason": str(r.get("reason") or "")[:160]}
        if run:
            run.emit("tool_result", f"AI rated {len(rated)} of {len(batch)} items", agent="scout", tool="ai_match",
                     progress=[n, len(batches)])
        if n < len(batches):
            time.sleep(pause)
    return out
