"""TenderFileReaderTool: reads pdf/txt/md/docx files, only inside tenders/inbox/."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from crewai.tools import BaseTool
from pydantic import BaseModel, Field

from .. import settings
from ._base import logged_call

MAX_CHARS = 30_000


def _resolve(path: str) -> Path:
    inbox = settings.INBOX.resolve()
    p = Path(path)
    candidate = (p if p.is_absolute() else (settings.ROOT / p if (settings.ROOT / p).exists() else inbox / p)).resolve()
    if inbox not in candidate.parents:
        raise PermissionError(f"Only files inside {inbox} can be read")
    if not candidate.is_file():
        raise FileNotFoundError(f"No such tender file: {path}")
    return candidate


def read_tender_file(path: str) -> str:
    p = _resolve(path)
    ext = p.suffix.lower()
    if ext in (".txt", ".md"):
        text = p.read_text(encoding="utf-8", errors="replace")
    elif ext == ".pdf":
        from pypdf import PdfReader
        text = "\n".join((page.extract_text() or "") for page in PdfReader(str(p)).pages)
    elif ext == ".docx":
        import docx  # python-docx
        text = "\n".join(par.text for par in docx.Document(str(p)).paragraphs)
    else:
        raise ValueError(f"Unsupported file type: {ext}")
    return text[:MAX_CHARS]


class ReaderInput(BaseModel):
    path: str = Field(..., description="File name inside tenders/inbox/, e.g. 'SAMPLE_tvtc_ev_lab.md'")


class TenderFileReaderTool(BaseTool):
    name: str = "tender_file_reader"
    description: str = "Read a tender document (pdf, txt, md, docx) from tenders/inbox/. Returns up to 30,000 characters."
    args_schema: type[BaseModel] = ReaderInput

    def _run(self, **kwargs: Any) -> str:
        try:
            return logged_call(self.name, read_tender_file, **kwargs)
        except (PermissionError, FileNotFoundError, ValueError) as e:
            return f"ERROR: {e}"
