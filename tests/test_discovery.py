"""Opportunity search (no network: pages come from tests/fixtures) and the LLM provider chain."""
from pathlib import Path

import pytest

from ttecks_tender import discovery, settings

FIX = Path(__file__).parent / "fixtures"


def _page(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def test_parse_list_cards():
    cards = discovery.parse_cards(_page("daall_list.html"))
    assert len(cards) == 3
    c = cards[0]
    assert c["ref"].isdigit() and len(c["ref"]) == 12
    assert c["title"] and c["buyer"] and c["published"] and c["closes"]
    assert c["url"].endswith(c["ref"])


def test_parse_detail_page():
    d = discovery.parse_detail(_page("daall_tender.html"), "261039007518")
    assert d["title"].startswith("توريد أدوات وأجهزة ميكانيكية")
    assert d["buyer"] == "المؤسسة العامة للصناعات العسكرية"
    assert d["published"] == "2026-11-08" and d["closes"] == "2026-12-02"
    assert d["document_fee_sar"] == 500.0


def test_relevance_ranks_training_labs_over_catering():
    lab, _, fams = discovery.relevance({"title": "توريد أجهزة معامل الكهرباء والإلكترونيات للكلية التقنية",
                                        "buyer": "المؤسسة العامة للتدريب التقني والمهني"})
    food, _, _ = discovery.relevance({"title": "توريد وجبات إعاشة للطلاب", "buyer": "جامعة الملك سعود"})
    assert discovery.tier(lab) == "high" and "Electronics & embedded" in fams
    assert discovery.tier(food) == "low"


@pytest.mark.parametrize("title,buyer,want", [
    ("توريد وتركيب أجهزة تدريبية لمعمل التبريد والتكييف", "الكلية التقنية بالرياض", "high"),
    ("توريد أجهزة تدريب على المتحكمات المنطقية المبرمجة PLC", "المؤسسة العامة للتدريب التقني والمهني", "high"),
    ("تجهيز معمل السيارات الكهربائية", "الكلية التقنية بجدة", "high"),
    ("تأمين وتوريد المستلزمات التعليمية للمعامل", "جامعة أم القرى", "medium"),
    # Not T-TECKS work: research/medical labs, building solar, fleet cars, computer labs.
    ("توريد وتركيب وتشغيل اجهزة بحثية ومستلزمات وادوات معملية مركز الصحة الواحدة", "جامعة الملك فيصل", "low"),
    ("تجهيز معمل فسيولوجية الجهد البدني وعلم الحركة", "جامعة حائل", "low"),
    ("توريد وتركيب ألواح طاقة شمسية لمبنى الإدارة", "بلدية", "low"),
    ("توريد سيارات للجامعة", "جامعة تبوك", "low"),
    ("تجهيز معمل الحاسب الآلي", "جامعة طيبة", "low"),
])
def test_relevance_follows_ttecks_products(title, buyer, want):
    score, _, _ = discovery.relevance({"title": title, "buyer": buyer})
    assert discovery.tier(score) == want, (title, score)


def test_discover_uses_window_and_keeps_status(isolated_outputs, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "FOUND", tmp_path / "found")
    monkeypatch.setenv("TENDER_TODAY", "2026-11-30")
    pages = {f"{discovery.SITE}/tenders": _page("daall_list.html")}

    def fake_fetch(url):
        if url in pages:
            return pages[url]
        if "sitemaps" in url:
            return "<urlset></urlset>"
        return "<html></html>"  # list page 2: no cards, stop

    store = discovery.discover(1, fetcher=fake_fetch, delay=0)
    assert store["total_in_window"] >= 1
    oid = next(iter(store["items"]))
    discovery.set_status(oid, "hidden")
    store2 = discovery.discover(1, fetcher=fake_fetch, delay=0)
    assert store2["items"][oid]["status"] == "hidden"  # a new search keeps the person's choices


def test_bad_window_rejected():
    with pytest.raises(ValueError):
        discovery.discover(3)


def test_fetch_only_reads_the_listing_site():
    with pytest.raises(PermissionError):
        discovery.fetch("https://tenders.etimad.sa/Tender/AllTendersForVisitor")


# ---------------- LLM provider chain ----------------
def _clear_keys(monkeypatch):
    for k in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "CEREBRAS_API_KEY", "ANTHROPIC_API_KEY",
              "OLLAMA_MODEL", "LLM_PROVIDER", "LLM_PROVIDERS"):
        monkeypatch.delenv(k, raising=False)


def test_chain_order_and_only_configured(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("GROQ_API_KEY", "groq-key")
    chain = settings.llm_candidates()
    assert [c["provider"] for c in chain] == ["groq", "openrouter"]
    assert chain[0]["base_url"].startswith("https://api.groq.com")
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    assert settings.llm_candidates()[0]["provider"] == "openrouter"


def test_stage_falls_back_to_next_provider(monkeypatch, isolated_outputs):
    from ttecks_tender import crew
    from ttecks_tender.events import RunLog
    _clear_keys(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "b")
    used = []

    def fake_kickoff(self, names, inputs, earlier=None):
        used.append(self.llm_cfg["provider"])
        if self.llm_cfg["provider"] == "groq":
            raise RuntimeError("Error code: 429 - rate limit exceeded")

    monkeypatch.setattr(crew.CrewRunner, "kickoff_stage", fake_kickoff)
    run = RunLog("test")
    chain = crew._ProviderChain(run)
    chain.stage(crew.STAGE_A, {})
    assert used == ["groq", "openrouter"]
    events = (run.dir / "events.jsonl").read_text(encoding="utf-8")
    assert "provider_switch" in events


def test_non_limit_errors_are_not_retried(monkeypatch, isolated_outputs):
    from ttecks_tender import crew
    from ttecks_tender.events import RunLog
    _clear_keys(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "b")

    def boom(self, names, inputs, earlier=None):
        raise ValueError("schema validation failed in my own code")

    monkeypatch.setattr(crew.CrewRunner, "kickoff_stage", boom)
    with pytest.raises(ValueError):
        crew._ProviderChain(RunLog("test")).stage(crew.STAGE_A, {})


def test_run_finishes_with_rules_when_every_model_is_out(monkeypatch, isolated_outputs):
    """Free quotas can run out mid-run: the crew still produces a package, marked as done by rules."""
    from ttecks_tender import crew
    _clear_keys(monkeypatch)
    monkeypatch.setenv("GROQ_API_KEY", "a")

    def limited(self, names, inputs, earlier=None):
        raise RuntimeError("Error code: 429 - rate limit exceeded")

    monkeypatch.setattr(crew.CrewRunner, "kickoff_stage", limited)
    res = crew.run_live(file="SAMPLE_tvtc_ev_lab.md")
    assert res["status"] == "pending"
    memo = (isolated_outputs / "pending" / res["package_id"] / "data" / "memo.json").read_text(encoding="utf-8")
    assert "built-in rules" in memo


def test_quote_without_products_is_incomplete():
    from ttecks_tender.tools.pricing import calculate_quote
    q = calculate_quote([], training_days=10, trips=2)["quote"]
    assert q.complete is False and q.total_sar_inc_vat is None
