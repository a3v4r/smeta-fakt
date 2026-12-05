"""Прайс и все расчёты денег. Только код, без языковой модели.

Суммы в копейках (int) внутри, в ЮKassa уходят строкой "5130.00".
"""
from __future__ import annotations

import csv
import difflib
import math
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PriceItem:
    code: str
    name: str
    unit: str
    price_kop: int
    synonyms: tuple[str, ...]
    deferrable: bool

    @property
    def minutes_per_unit(self) -> int | None:
        m = re.fullmatch(r"(\d+)\s*мин", self.unit)
        return int(m.group(1)) if m else None


@dataclass(frozen=True)
class Line:
    """Позиция сметы или изменения: что, сколько, по какой цене."""
    code: str
    name: str
    qty: int
    price_kop: int

    @property
    def total_kop(self) -> int:
        return self.qty * self.price_kop


class PriceList:
    def __init__(self, items: list[PriceItem]) -> None:
        self.items = {i.code: i for i in items}

    @classmethod
    def load(cls, path: Path) -> "PriceList":
        with open(path, encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        items = [
            PriceItem(
                code=r["code"].strip(),
                name=r["name"].strip(),
                unit=r["unit"].strip(),
                price_kop=int(r["price"]) * 100,
                synonyms=tuple(s.strip() for s in r["synonyms"].split(";") if s.strip()),
                deferrable=r["deferrable"].strip() == "1",
            )
            for r in rows
        ]
        return cls(items)

    def get(self, code: str) -> PriceItem:
        return self.items[code]

    def line(self, code: str, qty: int) -> Line:
        it = self.items[code]
        if qty <= 0:
            raise ValueError("количество должно быть больше нуля")
        return Line(code=it.code, name=it.name, qty=qty, price_kop=it.price_kop)

    def qty_from_minutes(self, code: str, minutes: int) -> int:
        """30 минут продления при цене за 15 минут дают 2 единицы, округление вверх."""
        per = self.items[code].minutes_per_unit
        if not per:
            raise ValueError(f"{code}: позиция считается не по минутам")
        return max(1, math.ceil(minutes / per))

    def candidates(self, phrase: str, limit: int = 5) -> list[PriceItem]:
        """Кандидаты для фразы врача: по названию и синонимам. Модель выбирает только из них."""
        return [it for _, it in self.scored(phrase, limit)]

    def scored(self, phrase: str, limit: int = 5) -> list[tuple[float, PriceItem]]:
        p = _norm(phrase)
        scored: list[tuple[float, PriceItem]] = []
        for it in self.items.values():
            names = [_norm(it.name), *(_norm(s) for s in it.synonyms)]
            best = 0.0
            for n in names:
                if not n:
                    continue
                if n in p or (len(p) > 3 and p in n):
                    best = max(best, 0.9 + min(len(n), 30) / 300)
                best = max(best, difflib.SequenceMatcher(None, p, n).ratio())
                best = max(best, _word_overlap(p, n))
            scored.append((best, it))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [(s, it) for s, it in scored[:limit] if s > 0.3]


MAX_QTY = {"таблетка": 60, "зуб": 12, "инъекция": 10, "сутки": 14, "15 мин": 16, "флакон": 5, "шт": 5,
           "л": 12, "комплект": 2}


def code_qty(s: str) -> tuple[str, int]:
    """«A011*4» → ("A011", 4); «A012» → ("A012", 1)."""
    code, _, n = str(s).partition("*")
    return code.strip().upper(), int(n or 1)


def qty_ok(item: PriceItem, qty: int) -> bool:
    """Защита от ошибок распознавания: «двести пятьдесят, семь таблеток» → «257 таблеток»."""
    return 1 <= qty <= MAX_QTY.get(item.unit, 3)


def total(lines: list[Line]) -> int:
    return sum(ln.total_kop for ln in lines)


def rub(kop: int) -> str:
    """Для ЮKassa: 513000 -> "5130.00"."""
    return f"{kop // 100}.{kop % 100:02d}"


def rub_human(kop: int) -> str:
    """Для людей: 513000 -> "5 130 ₽"."""
    r, k = divmod(kop, 100)
    s = f"{r:,}".replace(",", " ")
    return f"{s},{k:02d} ₽" if k else f"{s} ₽"


def without(lines: list[Line], codes: set[str]) -> list[Line]:
    return [ln for ln in lines if ln.code not in codes]


def deferred_cost_estimate(prices: PriceList, deferred: list[Line], extra_codes: list[str]) -> int:
    """Сколько будет стоить отложенная работа отдельным визитом: сама работа плюс подготовка (наркоз и т.п.)."""
    return total(deferred) + sum(prices.get(c).price_kop for c in extra_codes if c in prices.items)


def refund_available(paid_kop: int, refunded_kop: list[int]) -> int:
    return max(0, paid_kop - sum(refunded_kop))


def _norm(s: str) -> str:
    s = s.lower().replace("ё", "е")
    return re.sub(r"[^a-zа-я0-9 ]+", " ", s).strip()


def _word_overlap(a: str, b: str) -> float:
    aw = {w[:5] for w in a.split() if len(w) > 2}
    bw = {w[:5] for w in b.split() if len(w) > 2}
    if not aw or not bw:
        return 0.0
    common = len(aw & bw)
    # доля слов позиции и доля слов фразы: короткая фраза «сложный» тоже должна находить позицию
    return max(common / len(bw) * 0.85, common / len(aw) * 0.7)
