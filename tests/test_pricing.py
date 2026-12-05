from pathlib import Path

import pytest

from app.pricing import PriceList, deferred_cost_estimate, refund_available, rub, rub_human, total, without

PRICE = Path(__file__).resolve().parent.parent / "clinics" / "vet" / "price.csv"


@pytest.fixture(scope="module")
def prices() -> PriceList:
    return PriceList.load(PRICE)


def test_prepaid_estimate_sf0042(prices):
    lines = [prices.line(c, 1) for c in ("V040", "V022", "V041", "V030", "V033", "V073")]
    assert total(lines) == 12_550_00


def test_change_sf0042_is_5130(prices):
    change = [
        prices.line("V032", 1),
        prices.line("V031", 1),
        prices.line("V042", prices.qty_from_minutes("V042", 30)),
        prices.line("V070", 7),
    ]
    assert total(change) == 5_130_00
    assert rub(total(change)) == "5130.00"
    assert rub_human(total(change)) == "5 130 ₽"


def test_split_defer_incisor(prices):
    change = [prices.line("V032", 1), prices.line("V031", 1), prices.line("V042", 2), prices.line("V070", 7)]
    now = without(change, {"V031"})
    assert total(now) == 4_430_00
    later = deferred_cost_estimate(prices, [prices.line("V031", 1)], ["V040", "V022", "V041"])
    assert later == 5_200_00


def test_refund_sf0043_is_4100(prices):
    cancelled = [prices.line("V016", 1), prices.line("V011", 1), prices.line("V062", 1)]
    assert total(cancelled) == 4_100_00
    assert refund_available(9_500_00, [4_100_00]) == 5_400_00


def test_minutes_round_up(prices):
    assert prices.qty_from_minutes("V042", 20) == 2
    assert prices.qty_from_minutes("V042", 15) == 1


@pytest.mark.parametrize("phrase,code", [
    ("премоляр сложное удаление", "V032"),
    ("резец простое удаление", "V031"),
    ("продлить наркоз", "V042"),
    ("синулокс", "V070"),
    ("ЭКГ", "V016"),
    ("биохимия", "V011"),
    ("воротник", "V062"),
])
def test_candidates_contain_right_code(prices, phrase, code):
    assert code in [c.code for c in prices.candidates(phrase)]
