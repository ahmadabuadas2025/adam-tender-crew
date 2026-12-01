"""The only place that may send an HTTP POST: queries to a short list of read-only search APIs.

BUILD_SPEC rule 1: the system never submits, emails, uploads, pays or signs anything. Some search
APIs take their query as a POST body (JSON-RPC, JSON search). That is a question, not a submission,
so it is allowed here and only to the endpoints below. The no-submit guard test checks that no other
module builds a POST, and that this module refuses any other address.
"""
from __future__ import annotations

import json
import urllib.request
from typing import Any

ALLOWED = {
    "https://mnaqasat.daall.sa/mcp": "mnaqasat public tender search (read-only MCP; tools are readOnlyHint)",
    "https://google.serper.dev/search": "Serper web search (Google results)",
}


def query(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None,
          timeout: int = 30) -> tuple[str, dict[str, str]]:
    """Send one search query. Returns (response text, response headers)."""
    if url not in ALLOWED:
        raise PermissionError(f"{url} is not an allowed read-only search API")
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace"), dict(r.headers.items())
