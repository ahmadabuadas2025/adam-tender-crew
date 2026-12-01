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
    ("تجهيز معامل بكالوريوس العلوم في هندسة الميكاترونيكس بكلية الهندسة بالخرج", "جامعة الأمير سطام بن عبدالعزيز", "high"),
    ("توريد وتركيب معمل التحكم الألي والحاكمات المنطقية المبرمجة بجامعة بيشة", "جامعة بيشة", "high"),
    ("توريد أجهزة تدريبية لمعمل التبريد", "شركة المياه الوطنية", "medium"),  # lab trainer, not an education buyer
    # Labs T-TECKS does not equip, lab furniture and consumables, "power factor" (معامل القدرة).
    ("تأمين وتوريد المستلزمات التعليمية للمعامل", "جامعة أم القرى", "low"),
    ("تأمين طاولات معامل وورش لتخصص الكهرباء والالكترونيات", "المؤسسة العامة للتدريب التقني والمهني", "medium"),
    ("تأمين جهاز قياس معامل القدرة لقسم الكهرباء بالكلية التقنية", "المؤسسة العامة للتدريب التقني والمهني", "low"),
    ("تجهيز معامل قسم الجغرافيا بأجهزة نظم المعلومات الجغرافية", "جامعة الملك فيصل", "low"),
    # Not T-TECKS work: research/medical labs, building solar, fleet cars, computer labs.
    ("توريد وتركيب وتشغيل اجهزة بحثية ومستلزمات وادوات معملية مركز الصحة الواحدة", "جامعة الملك فيصل", "low"),
    ("تجهيز معمل فسيولوجية الجهد البدني وعلم الحركة", "جامعة حائل", "low"),
    ("توريد وتركيب ألواح طاقة شمسية لمبنى الإدارة", "بلدية", "low"),
    ("توريد سيارات للجامعة", "جامعة تبوك", "low"),
    ("تجهيز معمل الحاسب الآلي", "جامعة طيبة", "low"),
])
def test_relevance_follows_ttecks_work(title, buyer, want):
    score, _, _ = discovery.relevance({"title": title, "buyer": buyer})
    assert discovery.tier(score) == want, (title, score)


def test_discover_uses_window_and_keeps_status(isolated_outputs, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "FOUND", tmp_path / "found")
    monkeypatch.setenv("TENDER_TODAY", "2026-11-30")
    pages = {f"{discovery.SITE}/tenders": _page("daall_list.html")}

    def fake_fetch(url):
        return pages.get(url, "<html></html>")  # list page 2: no cards, stop

    asked = []

    def fake_search(query):
        asked.append(query)
        return [discovery.api_item({
            "reference_no": "261139099999", "name": "توريد أجهزة تدريبية لمعمل الميكاترونكس",
            "agency": "المؤسسة العامة للتدريب التقني والمهني", "activity": "تجارة الأدوات والآلات والأجهزة",
            "publish_date": "2026-11-30", "closes_at": "2026-12-20T09:59:00+03:00"}),
            discovery.api_item({"reference_no": "251139000001", "name": "قديمة", "publish_date": "2026-10-01"})]

    store = discovery.discover(1, fetcher=fake_fetch, searcher=fake_search, delay=0, use_ai=False, include_private=False)
    assert asked  # the keyword list was used
    api_hit = store["items"]["261139099999"]
    assert api_hit["tier"] == "high" and api_hit["closes"] == "2026-12-20"
    assert "251139000001" not in store["items"]  # published before the window
    assert len(store["items"]) >= 2  # plus the newest-list cards
    oid = next(iter(store["items"]))
    discovery.set_status(oid, "hidden")
    store2 = discovery.discover(1, fetcher=fake_fetch, searcher=fake_search, delay=0, use_ai=False, include_private=False)
    assert store2["items"][oid]["status"] == "hidden"  # a new search keeps the person's choices


def test_search_still_works_when_the_api_is_down(isolated_outputs, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "FOUND", tmp_path / "found")
    monkeypatch.setenv("TENDER_TODAY", "2026-11-30")
    pages = {f"{discovery.SITE}/tenders": _page("daall_list.html")}

    def down(query):
        raise OSError("connection refused")

    store = discovery.discover(1, fetcher=lambda u: pages.get(u, "<html></html>"), searcher=down, delay=0, use_ai=False, include_private=False)
    assert store["items"]  # the newest list alone still gives results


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


def test_buyer_page_open_list_and_education_filter():
    cards = discovery.parse_agency_open(_page("daall_agency.html"))
    assert [c["ref"] for c in cards] == ["261139000765", "261139099001"]  # only the "open now" list
    c = cards[1]
    assert c["buyer"] == "المؤسسة العامة للتدريب التقني والمهني" and c["closes"] == "2026-12-20"
    assert c["title"].endswith("التحكم الآلي") and c["location"] == "الرياض"
    xml = "".join(f"<loc>{discovery.SITE}/agencies/{s}</loc>" for s in
                  ["282-jama-al-mlk-swd", "122-al-mwssa-al-ama-lltdryb-al-tqny-walmhny", "93-al-qwat-al-brya",
                   "304-ryasa-al-hyya-al-mlkya-lljbyl-wynb", "178-brnamj-al-khdmat-al-shyh-balhyya-al-mlkya-baljbyl"])
    urls = discovery.education_agencies(lambda u: xml)
    assert [u.rsplit("/", 1)[1].split("-")[0] for u in urls] == ["282", "122", "304"]


def test_buyer_pages_feed_the_search(isolated_outputs, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "FOUND", tmp_path / "found")
    monkeypatch.setenv("TENDER_TODAY", "2026-11-30")
    agency = f"{discovery.SITE}/agencies/122-al-mwssa-al-ama-lltdryb-al-tqny-walmhny"
    detail = '<html><body>منافسة عامة من المؤسسة العامة للتدريب التقني والمهني بعنوان «x» نُشر 2026-11-29</body></html>'
    pages = {f"{discovery.SITE}/sitemaps/agencies.xml": f"<loc>{agency}</loc>", agency: _page("daall_agency.html"),
             f"{discovery.SITE}/tender/261139099001": detail}
    read = []

    def fake_fetch(url):
        read.append(url)
        return pages.get(url, "<html></html>")

    store = discovery.discover(7, fetcher=fake_fetch, searcher=lambda q: [], delay=0, use_ai=False, include_private=False)
    hit = store["items"]["261139099001"]
    assert hit["tier"] == "high" and hit["published"] == "2026-11-29"
    assert f"{discovery.SITE}/tender/261139000765" not in read  # off-topic titles never get a detail read


def test_wrong_etimad_activity_does_not_hide_a_lab():
    item = {"title": "تامين وسائل تدريب لمعمل الحساسات والآلات الكهربائية لتخصص الالكترونيات",
            "buyer": "المؤسسة العامة للتدريب التقني والمهني",
            "activity": "التشغيل والصيانة والنظافة للمنشآت - التشغيل والصيانة"}
    assert discovery.relevance(item)[0] >= discovery.STRONG


def test_closed_matches_are_kept_as_references(isolated_outputs, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "FOUND", tmp_path / "found")
    monkeypatch.setenv("TENDER_TODAY", "2026-11-30")
    old_lab = discovery.api_item({"reference_no": "260339000001", "agency": "جامعة الأمير سطام بن عبدالعزيز",
                                  "name": "تجهيز معامل بكالوريوس العلوم في هندسة الميكاترونيكس بكلية الهندسة",
                                  "publish_date": "2026-03-02", "closes_at": "2026-04-01T10:00:00+03:00"})
    store = discovery.discover(7, fetcher=lambda u: "<html></html>", searcher=lambda q: [],
                               past_searcher=lambda q: [old_lab], delay=0, use_ai=False, include_private=False)
    assert not store["items"]
    assert [c["ref"] for c in store["similar_past"]] == ["260339000001"]


def test_ai_check_and_private_results(isolated_outputs, monkeypatch, tmp_path):
    """The AI score replaces the keyword score; web results need the AI to call them a real request."""
    monkeypatch.setattr(settings, "FOUND", tmp_path / "found")
    monkeypatch.setenv("TENDER_TODAY", "2026-11-30")
    gov = discovery.api_item({"reference_no": "261139099999", "name": "توريد أجهزة تدريبية لمعمل الميكاترونكس",
                              "agency": "جامعة بيشة", "publish_date": "2026-11-30",
                              "closes_at": "2026-12-20T09:59:00+03:00"})
    web = {"web-1": {"id": "web-1", "ref": "web-1", "title": "RFQ: mechatronics training lab equipment",
                     "snippet": "Private university in Riyadh invites suppliers", "url": "https://example.com/rfq",
                     "source": "example.com", "sector": "unknown", "buyer": None, "published": None, "closes": None},
           "web-2": {"id": "web-2", "ref": "web-2", "title": "Mechatronics lab opened at a college",
                     "snippet": "News", "url": "https://example.com/news", "source": "example.com",
                     "sector": "unknown", "buyer": None, "published": None, "closes": None}}
    sent = []

    def rater(items):
        sent.extend(i["id"] for i in items)
        return {"261139099999": {"match": 92, "opportunity": True, "sector": "government", "buyer": None,
                                 "reason": "Mechatronics trainers for a university"},
                "web-1": {"match": 88, "opportunity": True, "sector": "private", "buyer": "Private university",
                          "reason": "RFQ for a mechatronics lab"},
                "web-2": {"match": 90, "opportunity": False, "sector": "unknown", "buyer": None, "reason": "News"}}

    store = discovery.discover(7, fetcher=lambda u: "<html></html>", searcher=lambda q: [gov], delay=0,
                               web_searcher=lambda days: web, ai_rater=rater)
    assert set(sent) == {"261139099999", "web-1", "web-2"}
    assert store["items"]["261139099999"]["score"] == 92
    assert store["items"]["web-1"]["sector"] == "private" and store["items"]["web-1"]["tier"] == "high"
    assert store["items"]["web-2"]["tier"] == "low"  # not a request to buy
    private = discovery.list_opportunities(sector="private")
    assert [i["id"] for i in private] == ["web-1"]
    assert [i["id"] for i in discovery.list_opportunities(sector="government")] == ["261139099999"]


def test_ai_rate_parses_model_answer_and_survives_bad_output():
    from ttecks_tender import ai_match
    items = [{"id": "a", "title": "تجهيز معامل الميكاترونكس"}, {"id": "b", "title": "توريد أثاث"}]
    answer = 'Here you go:\n[{"id": "a", "match": 97, "opportunity": true, "sector": "government", ' \
             '"buyer": null, "reason": "Mechatronics lab fit-out"}, {"id": "b", "match": "x"}, {"id": "zzz", "match": 99}]'
    out = ai_match.rate(items, ask=lambda prompt: answer, pause=0)
    assert out == {"a": {"match": 97, "opportunity": True, "sector": "government", "buyer": None,
                         "reason": "Mechatronics lab fit-out"}}
    assert ai_match.rate(items, ask=lambda prompt: "sorry, no JSON", pause=0) == {}
