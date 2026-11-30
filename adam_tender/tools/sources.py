"""TenderSourcesTool: where to look and what to search for."""
from __future__ import annotations

from typing import Any

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from .. import settings
from ._base import logged_call, to_text


def get_sources(source_id: str | None = None) -> dict:
    data = settings.load_yaml("tender_sources.yaml")
    sources = data["sources"]
    if source_id:
        sources = [s for s in sources if s["id"] == source_id]
    inbox = sorted(p.name for p in settings.INBOX.glob("*") if p.is_file())
    return {"sources": sources, "search_terms_en": data["search_terms_en"],
            "search_terms_ar": data["search_terms_ar"], "inbox_files": inbox}


class SourcesInput(BaseModel):
    source_id: str | None = Field(None, description="Optional source id, e.g. 'etimad'")


class TenderSourcesTool(BaseTool):
    name: str = "tender_sources"
    description: str = "List the tender sources, the English and Arabic search terms, and the files in the inbox."
    args_schema: type[BaseModel] = SourcesInput

    def _run(self, **kwargs: Any) -> str:
        return to_text(logged_call(self.name, get_sources, **kwargs))
