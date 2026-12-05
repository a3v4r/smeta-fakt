"""Разбор фраз врача или мастера в позиции прайса.

Основной путь: GigaChat выбирает код позиции из кандидатов (app/llm.py).
Этот модуль даёт кандидатов, правила для количества и запасной режим без модели.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.pricing import PriceList

NUM_WORDS = {
    "один": 1, "одна": 1, "одно": 1, "одного": 1, "два": 2, "две": 2, "двух": 2, "три": 3, "трёх": 3, "трех": 3,
    "четыре": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10,
    "четырнадцать": 14, "пятнадцать": 15, "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50,
    "пару": 2, "пара": 2,
}
SKIP_RE = re.compile(r"^(по \w+|на ?дом|ещё|еще|также|и|(?:тоже )?(?:меняем|делаем|ставим|заменить))$")  # «По Ричу», «меняем»
MINUTE_WORDS = {"полчаса": 30, "час": 60, "полтора часа": 90, "четверть часа": 15}
NEGATIVE = re.compile(r"\b(не делали|не делаем|не нужн\w*|не понадоб\w*|отмен\w*|убира\w*|убрать|минус|без)\b")
CODE_RE = re.compile(r"\b([VA]\d{3})\s*[x×*]?\s*(\d+)?", re.I)


@dataclass
class ParsedItem:
    phrase: str
    code: str | None
    qty: int
    confidence: float
    minutes: int | None = None
    candidates: list[str] = field(default_factory=list)


@dataclass
class Parsed:
    kind: str                      # increase | decrease
    items: list[ParsedItem]
    notes: list[str] = field(default_factory=list)   # фразы без позиции прайса: пояснения врача

    @property
    def unsure(self) -> list[ParsedItem]:
        return [i for i in self.items if i.code is None or i.confidence < 0.6]


def split_phrases(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text.strip())
    parts = re.split(r"[,.;\n]| и (?=[а-яё])| плюс ", text, flags=re.I)
    return [p.strip(" -:") for p in parts if len(p.strip(" -:")) > 2]


def detect_kind(text: str) -> str:
    return "decrease" if NEGATIVE.search(text.lower()) else "increase"


def extract_minutes(phrase: str) -> int | None:
    p = phrase.lower()
    for w, m in MINUTE_WORDS.items():
        if w in p:
            return m
    m = re.search(r"(\d+)\s*мин", p) or re.search(r"мин\w*\s+на\s+(\d+)", p)
    if m:
        return int(m.group(1))
    for w, n in NUM_WORDS.items():
        if re.search(rf"\b{w}\b\s*мин|мин\w*\s+на\s+{w}\b", p):
            return n
    return None


def extract_qty(phrase: str) -> int:
    p = phrase.lower()
    m = re.search(r"\b(\d+)\s*(шт|таб|зуб|флак|инъек|укол|сут|раз|л\b|литр)", p) or re.search(r"\b(\d+)\b", p)
    if m:
        return max(1, int(m.group(1)))
    for w, n in NUM_WORDS.items():
        if re.search(rf"\b{w}\b", p):
            return n
    return 1


def parse_codes(text: str, prices: PriceList) -> Parsed | None:
    """Врач может прислать коды напрямую: «V032 1, V031 1, V042 2». Это всегда точно."""
    found = CODE_RE.findall(text)
    if not found:
        return None
    items = []
    for code, qty in found:
        code = code.upper()
        if code in prices.items:
            items.append(ParsedItem(phrase=code, code=code, qty=int(qty or 1), confidence=1.0))
    return Parsed(kind=detect_kind(text), items=items) if items else None


EXTEND_RE = re.compile(r"дольше|ещ[её]|продл|дополнит")
TOOTH_MOD_RE = re.compile(r"^(?:из них\s+|там\s+|он\s+|она\s+)?(?:(\w+)\s+)?(сложн|прост)\w*$")
TOOTH_NAME_RE = re.compile(r"премоляр|моляр|резц|резец|клык")
TOOTH_CODES = {"сложн": "V032", "прост": "V031"}


def _pick(phrase: str, prices: PriceList) -> tuple[str | None, float, list[str]]:
    """Лучший кандидат и уверенность: высокая, только если он заметно лучше второго."""
    scored = prices.scored(phrase)
    if not scored:
        return None, 0.0, []
    cands = [it.code for _, it in scored]
    top = scored[0][0]
    if top < 0.5 or (len(phrase.split()) == 1 and top < 0.6):  # одно слово без явного совпадения: «четвёртую»
        return None, 0.0, cands  # похоже на пояснение, а не на работу из прайса
    second = scored[1][0] if len(scored) > 1 else 0.0
    conf = 0.8 if top >= 0.9 and top - second >= 0.05 else (0.6 if top >= 0.75 and top - second >= 0.1 else 0.45)
    code = cands[0]
    low = phrase.lower()
    if "наркоз" in low and EXTEND_RE.search(low) and "V042" in prices.items:
        code, conf = "V042", 0.8
    return code, conf, cands


def parse_rules(text: str, prices: PriceList) -> Parsed:
    """Запасной режим без модели: кандидат с лучшим совпадением, количество по правилам."""
    direct = parse_codes(text, prices)
    if direct:
        return direct
    items: list[ParsedItem] = []
    notes: list[str] = []
    for phrase in split_phrases(text):
        mod = TOOTH_MOD_RE.match(phrase.lower())
        prev = items[-1] if items else None
        if mod and prev and prev.code in ("V031", "V032"):
            code = TOOTH_CODES[mod.group(2)]
            other = "V031" if code == "V032" else "V032"
            n = NUM_WORDS.get(mod.group(1) or "") or (int(mod.group(1)) if (mod.group(1) or "").isdigit() else 0)
            items.pop()
            if not n:
                # «нижний резец, простое»: уточнение к прошлому зубу
                items.append(ParsedItem(phrase=f"{prev.phrase}, {phrase}", code=code, qty=prev.qty, confidence=0.8,
                                        candidates=[code, other]))
                continue
            # «два зуба под удаление, один сложный»: делим количество между простым и сложным
            items.append(ParsedItem(phrase=f"{prev.phrase}, {phrase}", code=code, qty=n, confidence=0.8,
                                    candidates=[code, other]))
            if prev.qty - n > 0:
                items.append(ParsedItem(phrase=f"{prev.phrase}, остальные", code=other, qty=prev.qty - n,
                                        confidence=0.8, candidates=[other, code]))
            continue
        if SKIP_RE.match(phrase.lower()):
            continue
        code, conf, cands = _pick(phrase, prices)
        minutes = extract_minutes(phrase)
        qty = extract_qty(phrase)
        if prev and prev.code and conf < 0.6 and qty > 1 and not minutes:
            # «синулокс, семь таблеток»: количество относится к прошлой позиции
            prev.qty, prev.phrase = qty, f"{prev.phrase}, {phrase}"
            continue
        if code is None:
            notes.append(phrase)
            continue
        if code in ("V031", "V032") and TOOTH_NAME_RE.search(phrase.lower()):
            qty = 1  # назван конкретный зуб: «два зуба под удаление: премоляр…» дальше перечисляет по одному
        if code and prices.get(code).minutes_per_unit and minutes:
            qty = prices.qty_from_minutes(code, minutes)
        items.append(ParsedItem(phrase=phrase, code=code, qty=qty, confidence=conf, minutes=minutes, candidates=cands))
    named = [i for i in items if i.code in TOOTH_CODES.values() and TOOTH_NAME_RE.search(i.phrase.lower())]
    if named:
        generic = [i for i in items if i.code in TOOTH_CODES.values() and i not in named
                   and not TOOTH_NAME_RE.search(i.phrase.lower()) and "зуб" in i.phrase.lower()]
        items = [i for i in items if i not in generic]
        notes += [i.phrase for i in generic]
    return Parsed(kind=detect_kind(text), items=items, notes=notes)
