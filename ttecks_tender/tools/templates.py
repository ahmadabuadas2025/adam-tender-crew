"""ProposalTemplateTool: returns a proposal template; render() fills {{placeholders}}."""
from __future__ import annotations

import re
from typing import Any, Literal

from crewai.tools import BaseTool
from pydantic import BaseModel

from .. import settings
from ._base import logged_call

TEMPLATE_NAMES = ["cover_letter", "technical_proposal", "financial_proposal", "compliance_matrix", "go_no_go_memo"]


def get_template(template_name: str) -> str:
    name = template_name.removesuffix(".md")
    if name not in TEMPLATE_NAMES:
        raise ValueError(f"Unknown template {template_name}; choose one of {TEMPLATE_NAMES}")
    return (settings.TEMPLATES / f"{name}.md").read_text(encoding="utf-8")


def render(template_name: str, values: dict[str, Any]) -> str:
    """Fill {{key}} slots. Missing/None keys become [PLACEHOLDER: key] so nothing is silently invented."""
    text = get_template(template_name)

    def sub(m: re.Match) -> str:
        key = m.group(1).strip()
        v = values.get(key)
        if v is None:
            return f"[PLACEHOLDER: {key}]"
        return str(v)

    return re.sub(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", sub, text).lstrip("\n")


class TemplateInput(BaseModel):
    template_name: Literal["cover_letter", "technical_proposal", "financial_proposal", "compliance_matrix", "go_no_go_memo"]


class ProposalTemplateTool(BaseTool):
    name: str = "proposal_template"
    description: str = "Get a proposal template (markdown with {{placeholders}})."
    args_schema: type[BaseModel] = TemplateInput

    def _run(self, **kwargs: Any) -> str:
        return logged_call(self.name, get_template, **kwargs)
