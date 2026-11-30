"""Tests 3 and 4: buyer check (scam sample) and catalog search."""
from ttecks_tender import logic
from ttecks_tender.tools.buyer_check import verify_buyer
from ttecks_tender.tools.catalog_search import search_catalog
from ttecks_tender.tools.tender_reader import read_tender_file


def _tender(name):
    return logic.parse_tender_text(read_tender_file(name), name)


def _verify(t):
    return verify_buyer(buyer_name=t.buyer_name, contact_email=t.contact_email, url=t.source_url,
                        tender_ref=t.tender_ref, deadline=t.submission_deadline.isoformat(),
                        text=t.raw_text_excerpt, source=t.source)


def test_scam_sample_is_suspicious_and_stops():
    v = _verify(_tender("SAMPLE_scam.md"))
    assert v["trust_level"] == "suspicious"
    assert v["recommendation"] == "stop"
    ids = " ".join(v["red_flags"])
    assert "RF-01" in ids and "RF-02" in ids and "RF-07" in ids


def test_real_sample_is_verified():
    v = _verify(_tender("SAMPLE_tvtc_ev_lab.md"))
    assert v["matched_known_buyer"] == "tvtc"
    assert v["contact_domain_ok"] is True
    assert v["trust_level"] == "verified" and v["recommendation"] == "proceed"


def test_lookalike_domain_is_critical():
    v = verify_buyer(buyer_name="Technical and Vocational Training Corporation",
                     contact_email="tenders@tvtc-gov.sa", deadline="2027-01-30")
    assert v["recommendation"] == "stop"
    assert any("RF-04" in f for f in v["red_flags"])


def test_short_deadline_flagged():
    v = verify_buyer(buyer_name="King Saud University", contact_email="p@ksu.edu.sa", deadline="2026-12-03",
                     source="Etimad")
    assert v["deadline_ok"] is False


def test_negated_fee_is_not_a_red_flag():
    v = verify_buyer(buyer_name="King Saud University", contact_email="p@ksu.edu.sa", deadline="2027-01-30",
                     source="Etimad", text="No registration fees required. Documents are bought on Etimad.")
    assert not any("RF-02" in f for f in v["red_flags"])
    v = verify_buyer(buyer_name="King Saud University", contact_email="p@ksu.edu.sa", deadline="2027-01-30",
                     source="Etimad", text="Suppliers must pay a registration fee to the account below.")
    assert any("RF-02" in f for f in v["red_flags"])


def test_llm_only_stop_is_downgraded_but_stays_suspicious():
    from ttecks_tender.crew import _stricter
    from ttecks_tender.schemas import BuyerVerification
    llm = BuyerVerification(buyer_name="X", deadline_ok=True, trust_level="suspicious", recommendation="stop",
                            red_flags=["invented"])
    det = {"trust_level": "verified", "recommendation": "proceed", "red_flags": [], "evidence": []}
    v = _stricter(llm, det)
    assert v.recommendation == "proceed_with_caution" and v.trust_level == "suspicious"
    det_stop = {"trust_level": "suspicious", "recommendation": "stop", "red_flags": ["RF-02 (critical)"], "evidence": []}
    llm_ok = BuyerVerification(buyer_name="X", deadline_ok=True, trust_level="verified", recommendation="proceed")
    assert _stricter(llm_ok, det_stop).recommendation == "stop"


def test_catalog_plc_siemens_top2():
    ids = [r["id"] for r in search_catalog("PLC trainer siemens", top_k=2)]
    assert "PLCA-0033" in ids


def test_catalog_high_voltage_battery_first():
    assert search_catalog("high voltage battery")[0]["id"] == "HVB-0033"


def test_catalog_pv_prefers_photovoltaics_trainer():
    assert search_catalog("PV solar trainer")[0]["id"] == "SPPT-0033"
