"""Разбор фраз врача или мастера в позиции прайса.

Основной путь: GigaChat выбирает код позиции из кандидатов (app/llm.py).
Этот модуль даёт кандидатов, правила для количества и запасной режим без модели.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.pricing import PriceList

UNITS = {
    "один": 1, "одна": 1, "одно": 1, "одного": 1, "одну": 1, "два": 2, "две": 2, "двух": 2, "три": 3, "трёх": 3,
    "трех": 3, "четыре": 4, "четырёх": 4, "четырех": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9,
}
TEENS = {
    "десять": 10, "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14, "пятнадцать": 15,
    "шестнадцать": 16, "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19,
}
TENS = {"двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50, "шестьдесят": 60}
COLLECTIVE = {"двое": 2, "трое": 3, "четверо": 4, "пятеро": 5, "оба": 2, "обе": 2, "обеих": 2, "пару": 2, "пара": 2}
NUM_WORDS = {**UNITS, **TEENS, **TENS, **COLLECTIVE}
SKIP_RE = re.compile(r"^(по \w+|на ?дом|ещё|еще|также|и|(?:тоже )?(?:меняем|делаем|ставим|заменить))$")  # «По Ричу», «меняем»
MINUTE_WORDS = {"полтора часа": 90, "четверть часа": 15, "пол часа": 30, "пол-часа": 30, "полчаса": 30}  # длинные раньше коротких
NEGATIVE = re.compile(
    r"\bне\s+(?:с?дела\w*|нуж\w*|надо|понадоб\w*|потребова\w*|стал\w*|буд\w*|провод\w*|провел\w*|провёл\w*"
    r"|трога\w*|меня\w*|продлева\w*|став\w*|постав\w*)"
    r"|\b(?:отмен\w*|убира\w*|убрать|убрали|минус|отказал\w*)|\bобо(?:шл|йд)\w*\s+без")
SAME_RE = re.compile(r"\b(?:тоже|также)\b")
POSITIVE = re.compile(r"\b(?:добав\w*|бер[её]м|сделали|делаем|меняем|поменяли|ставим|поставили|назнач\w*|продл\w*|будет|нужн[оаы]?)\b")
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
    return [p for p, _ in split_sentences(text)]


def split_sentences(text: str) -> list[tuple[str, int]]:
    """Фразы и номер предложения каждой: знак отмены не переходит через точку."""
    out = []
    for n, sent in enumerate(re.split(r"[.!?\n]+", text)):
        sent = re.sub(r"\s+", " ", sent.strip())
        for p in re.split(r"[,;]| и (?=[а-яё])| плюс ", sent, flags=re.I):
            if len(p.strip(" -:")) > 2:
                out.append((p.strip(" -:"), n))
    return out


def detect_kind(text: str) -> str:
    return "decrease" if NEGATIVE.search(text.lower()) else "increase"


def explicit_kind(phrase: str) -> str | None:
    low = phrase.lower()
    if NEGATIVE.search(low):
        return "decrease"
    if POSITIVE.search(low):
        return "increase"
    if SAME_RE.search(low):
        return "same"
    return None


def assign_kinds(phrases: list[str], sentences: list[int]) -> list[str]:
    """Знак каждой фразы.

    Явные слова («не делали», «добавили») решают сами. «Тоже» повторяет знак прошлой фразы.
    Фраза без слов берёт знак следующей фразы того же предложения («ЭКГ и биохимию не делали»),
    иначе прошлой фразы того же предложения. В новом предложении без слов знак «доплата»:
    «ЭКГ не делали. Синулокс семь таблеток» даёт смешанное сообщение, и агент спросит человека.
    """
    exp = [explicit_kind(p) for p in phrases]
    out: list[str] = []
    for i, e in enumerate(exp):
        if e in ("decrease", "increase"):
            out.append(e)
        elif e == "same" and out:
            out.append(out[-1])
        else:
            nxt = next((exp[j] for j in range(i + 1, len(exp)) if sentences[j] == sentences[i]
                        and exp[j] in ("decrease", "increase")), None)
            prev = out[-1] if out and sentences[i - 1] == sentences[i] else None
            out.append(nxt or prev or "increase")
    return out


def overall_kind(kinds: list[str]) -> str:
    """mixed: в одном сообщении и добавление, и отмена. Такое агент сам не считает, а спрашивает человека."""
    k = set(kinds)
    return "mixed" if len(k) > 1 else (k.pop() if k else "increase")


def words_to_digits(text: str) -> str:
    """«двадцать восемь таблеток» → «28 таблеток», «сорок пять минут» → «45 минут», «двое суток» → «2 суток»."""
    out: list[str] = []
    for tok in re.split(r"(\s+)", text):
        w = tok.lower().strip(",.:;")
        if w in UNITS and out and len(out) >= 2 and out[-2].isdigit() and int(out[-2]) % 10 == 0 and int(out[-2]) >= 20:
            out[-2] = str(int(out[-2]) + UNITS[w])
            out.pop()   # пробел между десятками и единицами
            continue
        out.append(str(NUM_WORDS[w]) if w in NUM_WORDS else tok)
    return "".join(out)


def extract_minutes(phrase: str) -> int | None:
    p = words_to_digits(phrase.lower())
    for w, m in MINUTE_WORDS.items():
        if re.search(rf"\b{w}", p):
            return m
    h = re.search(r"\b(\d+)\s*час", p)
    if h:
        return int(h.group(1)) * 60
    if re.search(r"\bчас", p):
        return 60
    m = re.search(r"(\d+)\s*мин", p) or re.search(r"мин\w*\s+на\s+(\d+)", p)
    if m:
        return int(m.group(1))
    for w, n in NUM_WORDS.items():
        if re.search(rf"\b{w}\b\s*мин|мин\w*\s+на\s+{w}\b", p):
            return n
    return None


def extract_qty(phrase: str) -> int:
    p = words_to_digits(phrase.lower())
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
    segs = split_sentences(text)
    seg_kinds = assign_kinds([s for s, _ in segs], [n for _, n in segs])
    items, kinds = [], []
    for (seg, _), k in zip(segs, seg_kinds):
        for code, qty in CODE_RE.findall(seg):
            code = code.upper()
            if code in prices.items:
                items.append(ParsedItem(phrase=code, code=code, qty=int(qty or 1), confidence=1.0))
                kinds.append(k)
    return Parsed(kind=overall_kind(kinds), items=items) if items else None


EXTEND_RE = re.compile(r"дольше|ещ[её]|продл|дополнит")
TOOTH_MOD_RE = re.compile(r"^(?:из них\s+|там\s+|он\s+|она\s+)?(?:(\w+)\s+)?(сложн|прост)\w*$")
TOOTH_NAME_RE = re.compile(r"премоляр|моляр|резц|резец|клык")
# «два моляра», «3 резца»: счётная форма. «верхний 4 премоляр» это номер зуба, а не количество
NAMED_QTY_RE = re.compile(r"\b(\d+)\s+(?:премоляр(?:а|ов)|моляр(?:а|ов)|резц(?:а|ов)|клык(?:а|ов))\b")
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
    elif "задн" in low and "передн" in prices.get(code).name.lower():
        conf = min(conf, 0.45)   # «задние колодки», а в прайсе только передние: спросим
    return code, conf, cands


def parse_rules(text: str, prices: PriceList) -> Parsed:
    """Запасной режим без модели: кандидат с лучшим совпадением, количество по правилам."""
    direct = parse_codes(text, prices)
    if direct:
        return direct
    items: list[ParsedItem] = []
    notes: list[str] = []
    kinds: dict[int, str] = {}   # id(позиции) → знак её фразы
    segs = split_sentences(text)
    phrases = [s for s, _ in segs]
    kind = "increase"
    for phrase, kind in zip(phrases, assign_kinds(phrases, [n for _, n in segs])):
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
                kinds[id(items[-1])] = kinds.get(id(prev), kind)
                continue
            # «два зуба под удаление, один сложный»: делим количество между простым и сложным
            items.append(ParsedItem(phrase=f"{prev.phrase}, {phrase}", code=code, qty=n, confidence=0.8,
                                    candidates=[code, other]))
            kinds[id(items[-1])] = kinds.get(id(prev), kind)
            if prev.qty - n > 0:
                items.append(ParsedItem(phrase=f"{prev.phrase}, остальные", code=other, qty=prev.qty - n,
                                        confidence=0.8, candidates=[other, code]))
                kinds[id(items[-1])] = kinds.get(id(prev), kind)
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
            # назван конкретный зуб: «два зуба под удаление: премоляр…» дальше перечисляет по одному;
            # число прямо перед названием («два моляра») тоже количество
            m = NAMED_QTY_RE.search(words_to_digits(phrase.lower()))
            qty = int(m.group(1)) if m else 1
        if code and prices.get(code).minutes_per_unit and minutes:
            qty = prices.qty_from_minutes(code, minutes)
        items.append(ParsedItem(phrase=phrase, code=code, qty=qty, confidence=conf, minutes=minutes, candidates=cands))
        kinds[id(items[-1])] = kind
    named = [i for i in items if i.code in TOOTH_CODES.values() and TOOTH_NAME_RE.search(i.phrase.lower())]
    if named:
        generic = [i for i in items if i.code in TOOTH_CODES.values() and i not in named
                   and not TOOTH_NAME_RE.search(i.phrase.lower()) and "зуб" in i.phrase.lower()]
        items = [i for i in items if i not in generic]
        notes += [i.phrase for i in generic]
    return Parsed(kind=overall_kind([kinds.get(id(i), kind) for i in items]), items=items, notes=notes)
