"""CompanyProfileTool: ADAM and T-TECKS facts. Hides fields listed as sensitive."""
from __future__ import annotations

import copy
from typing import Any

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from .. import settings
from ._base import logged_call, to_text


def get_profile(section: str | None = None) -> dict:
    data = copy.deepcopy(settings.load_yaml("company_profile.yaml"))
    for dotted in data.pop("sensitive_fields", []) or []:
        node = data
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.get(part, {}) if isinstance(node, dict) else {}
        if isinstance(node, dict) and parts[-1] in node:
            node[parts[-1]] = "[HIDDEN]"
    if section:
        return {section: data.get(section)}
    return data


def has_fill(value: Any) -> bool:
    return isinstance(value, str) and "[FILL" in value


class ProfileInput(BaseModel):
    section: str | None = Field(None, description="adam | ttecks | agreement, or empty for all")


class CompanyProfileTool(BaseTool):
    name: str = "company_profile"
    description: str = ("ADAM Data Services and T-TECKS company facts. Values containing [FILL] are unknown: "
                        "write them as [PLACEHOLDER: ...] and never invent them.")
    args_schema: type[BaseModel] = ProfileInput

    def _run(self, **kwargs: Any) -> str:
        return to_text(logged_call(self.name, get_profile, **kwargs))
