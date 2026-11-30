"""Shared helpers: every tool call is logged to the active run."""
from __future__ import annotations

import json
from typing import Any, Callable

from .. import events


def logged_call(tool_name: str, fn: Callable[..., Any], **kwargs: Any) -> Any:
    run = events.current()
    agent = getattr(run, "active_agent", None) if run else None
    if run:
        run.emit("tool_called", f"{tool_name}", agent=agent, tool=tool_name, args=kwargs)
    result = fn(**kwargs)
    if run:
        preview = result if isinstance(result, str) else json.dumps(result, default=str, ensure_ascii=False)
        run.emit("tool_result", f"{tool_name} returned", agent=agent, tool=tool_name,
                 preview=preview[:600])
    return result


def to_text(result: Any) -> str:
    """CrewAI tools return strings to the LLM."""
    if isinstance(result, str):
        return result
    return json.dumps(result, default=str, ensure_ascii=False, indent=1)
