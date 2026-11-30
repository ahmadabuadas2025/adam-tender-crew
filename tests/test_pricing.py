"""Tests 1 and 2: pricing formula and missing costs."""
import pytest

from ttecks_tender.tools.pricing import calculate_quote
from tests.dry_run_pipeline import SAMPLE_PRICE_LIST


def test_formula_on_known_inputs():
    # PLCA-0033 costs 6,400 USD in the SAMPLE list. Route TTECKS_DIRECT -> no commission.
    res = calculate_quote([{"product_id": "PLCA-0033", "qty": 6}], training_days=10, trips=2,
                          route="TTECKS_DIRECT", price_list_path=SAMPLE_PRICE_LIST)
    q = res["quote"]
    # Hand calculation of section 7.3:
    cost_sar = 6400 * 3.75                                       # 24,000
    landed = cost_sar * (1 + 0.06 + 0.005 + 0) + (1500 + 2500) / 6
    direct = landed * (1 + 0.04 + 0.02 + 0.03 + 0.02)
    base = direct + direct * (0.01 + 0.05) * 0.015
    unit = round(base / (1 - 0.20), 2)
    assert unit == 36422.25
    line = q.lines[0]
    assert line.status == "priced"
    assert line.landed_unit_cost_sar == round(landed, 2)
    assert line.unit_price_sar_ex_vat == unit
    assert line.line_total_sar_ex_vat == round(unit * 6, 2) == 218533.50
    assert q.services_sar == 10 * 3000 + 2 * 8000 == 46000
    assert q.subtotal_sar_ex_vat == pytest.approx(218533.50 + 46000, abs=0.001)
    assert q.vat_sar == pytest.approx(264533.50 * 0.15, abs=0.01)
    assert q.total_sar_inc_vat == pytest.approx(q.subtotal_sar_ex_vat + q.vat_sar, abs=0.001)
    assert q.gross_margin_sar == pytest.approx(218533.50 - base * 6, abs=0.05)
    assert q.complete is True
    assert q.bid_bond_amount_sar == pytest.approx(q.total_sar_inc_vat * 0.01, abs=0.01)


def test_margin_override_changes_price():
    a = calculate_quote([{"product_id": "PLCA-0033", "qty": 6}], price_list_path=SAMPLE_PRICE_LIST)["quote"]
    b = calculate_quote([{"product_id": "PLCA-0033", "qty": 6}], margin_override=10,
                        price_list_path=SAMPLE_PRICE_LIST)["quote"]
    assert b.lines[0].unit_price_sar_ex_vat < a.lines[0].unit_price_sar_ex_vat


def test_low_margin_is_flagged():
    res = calculate_quote([{"product_id": "PLCA-0033", "qty": 6}], margin_override=5, price_list_path=SAMPLE_PRICE_LIST)
    assert any("under the 12" in f for f in res["flags"])


def test_missing_cost_needs_quote():
    # TT-AUT-02 has no cost in the sample list
    res = calculate_quote([{"product_id": "PLCA-0033", "qty": 2}, {"product_id": "TT-AUT-02", "qty": 3}],
                          price_list_path=SAMPLE_PRICE_LIST)
    q = res["quote"]
    assert q.complete is False
    assert q.lines[1].status == "NEEDS_TTECKS_QUOTE"
    assert q.lines[1].unit_price_sar_ex_vat is None
    assert q.subtotal_sar_ex_vat is None and q.total_sar_inc_vat is None
    assert any("TT-AUT-02" in m for m in q.missing_costs)


def test_real_price_list_is_all_missing():
    # Until T-TECKS sends prices, the real list must never produce numbers.
    q = calculate_quote([{"product_id": "PLCA-0033", "qty": 1}])["quote"]
    assert q.complete is False and q.lines[0].status == "NEEDS_TTECKS_QUOTE"
