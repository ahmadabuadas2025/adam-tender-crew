import os
import shutil
from pathlib import Path

import pytest

os.environ.setdefault("TENDER_TODAY", "2026-11-30")


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def fixtures_as_inbox(monkeypatch):
    """Sample tenders live in tests/fixtures, never in the real inbox."""
    from ttecks_tender import settings
    monkeypatch.setattr(settings, "INBOX", FIXTURES)


@pytest.fixture()
def isolated_outputs(tmp_path, monkeypatch):
    """Point every output path at a temp folder so tests never touch real packages."""
    from ttecks_tender import approval, settings

    out = tmp_path / "outputs"
    paths = {"OUTPUTS": out, "RUNS": out / "runs", "PENDING": out / "pending", "APPROVED": out / "approved",
             "REJECTED": out / "rejected", "APPROVALS_LOG": out / "approvals.jsonl",
             "SEEN_FILE": tmp_path / "seen.json"}
    for k, v in paths.items():
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(approval, "STATUS_DIRS", {"pending": out / "pending", "approved": out / "approved",
                                                  "rejected": out / "rejected"})
    settings.ensure_dirs()
    yield out
    shutil.rmtree(out, ignore_errors=True)
