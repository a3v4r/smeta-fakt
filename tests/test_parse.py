from pathlib import Path

import pytest

from app.parse import parse_codes, parse_rules
from app.pricing import PriceList, total

PRICE = Path(__file__).resolve().parent.parent / "clinics" / "vet" / "price.csv"


@pytest.fixture(scope="module")
def prices() -> PriceList:
    return PriceList.load(PRICE)


def lines(parsed, prices):
    return [prices.line(i.code, i.qty) for i in parsed.items if i.code]


def test_demo_increase(prices):
    r = parse_rules("два зуба под удаление, один сложный, наркоз на полчаса дольше, на дом синулокс 7 таблеток", prices)
    assert r.kind == "increase"
    assert not r.unsure
    assert {(i.code, i.qty) for i in r.items} == {("V032", 1), ("V031", 1), ("V042", 2), ("V070", 7)}
    assert total(lines(r, prices)) == 5_130_00


def test_demo_decrease(prices):
    r = parse_rules("Тимофею ЭКГ не делали, биохимию тоже, воротник не нужен", prices)
    assert r.kind == "decrease"
    assert sorted(i.code for i in r.items) == ["V011", "V016", "V062"]
    assert total(lines(r, prices)) == 4_100_00


def test_codes_direct(prices):
    r = parse_codes("V032 1, V031 1, V042 2, V070 7", prices)
    assert total(lines(r, prices)) == 5_130_00



def test_demo_voice_text(prices):
    text = ("По Ричу. Два зуба под удаление: верхний четвёртый премоляр справа, там сложное, и нижний резец, простое. "
            "Наркоз продлеваем минут на тридцать. На дом синулокс двести пятьдесят, семь таблеток.")
    r = parse_rules(text, prices)
    assert not r.unsure
    assert total(lines(r, prices)) == 5_130_00


def test_doctor_comments_are_notes(prices):
    r = parse_rules("Тимофею ЭКГ не делали, биохимию тоже, хозяин принёс свежие анализы. Воротник не нужен, свой принесли.",
                    prices)
    assert not r.unsure
    assert r.notes == ["хозяин принёс свежие анализы", "свой принесли"]
    assert total(lines(r, prices)) == 4_100_00


def test_whisper_text(prices):
    text = ("два зуба под удаление, верхнюю, четвёртую, прямоляр справа, там сложная и нижняя резец, простое, "
            "наркоз продлевая минуту на 30, надом, синулекс, семь таблеток.")
    r = parse_rules(text, prices)
    assert not r.unsure
    assert total(lines(r, prices)) == 5_130_00
