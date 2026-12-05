"""GigaChat: сопоставляет слова врача с прайсом, разбирает ответы клиента и пишет тексты.

Модель не считает деньги: она возвращает коды позиций и количества, суммы считает pricing.
Любой ответ проверяется кодом: неизвестный код идёт вопросом врачу, текст с чужими числами отбрасывается.
"""
from __future__ import annotations

import json
import logging
import re

from gigachat import GigaChat
from gigachat.models import Chat, Messages, MessagesRole

from app.config import ROOT
from app.parse import Parsed, ParsedItem, extract_minutes
from app.pricing import Line, PriceList

log = logging.getLogger(__name__)
CA = ROOT / "certs" / "russian_trusted_root_ca.pem"

PARSE_PROMPT = """Ты помощник администратора клиники. Врач надиктовал изменения сметы. Сопоставь каждую работу,
препарат или материал из его слов с позицией прайса.

Прайс (код | название | единица):
{price}

Верни только JSON без пояснений:
{{"kind": "increase" или "decrease",
  "items": [{{"phrase": "слова врача", "code": "код из прайса или null", "qty": целое число, "minutes": число или null}}],
  "notes": ["фразы-пояснения, которые не являются работой"]}}

Правила:
- kind = "decrease", если врач говорит, что работы НЕ делали или они не нужны; иначе "increase".
- Код бери только из прайса. Если подходящей позиции нет, code = null: человек уточнит.
- qty: количество единиц (зубов, таблеток, инъекций). Для позиций с единицей «15 мин» укажи minutes, а qty = 1.
- «два зуба, один сложный» значит одна сложная и одна простая позиция.
- Пояснения без работы («хозяин принёс анализы», «по Ричу») клади в notes. Если во фразе есть работа или
  материал из прайса («воротник не нужен, свой принесли»), это item, а не note."""

INTENT_PROMPT = """Клиент клиники получил список дополнительных работ с ценами и ответил. Позиции:
{lines}

Ответ клиента: «{text}»

Определи намерение и верни только JSON:
{{"intent": "agree" | "defer" | "question", "codes": [коды позиций, которые клиент хочет отложить]}}
agree: согласен оплатить всё. defer: просит отложить или убрать конкретные позиции (укажи их коды).
question: спрашивает или сомневается."""

EXPLAIN_PROMPT = """Ты пишешь клиенту ветклиники от имени клиники. Питомец: {pet}. Врач добавил работы:
{lines}
{source}
Напиши 2-3 коротких предложения: что нашли и зачем эти работы, простыми словами, спокойно, без давления.
Не пиши цены, суммы и числа: таблицу с ценами клиент увидит отдельно. Не обещай результат лечения.
Не придумывай диагнозы, которых нет в словах врача. Без приветствия и подписи."""

ANSWER_PROMPT = """Ты отвечаешь клиенту ветклиники от имени клиники. Питомец: {pet}. Предложенные доп. работы:
{lines}
Вопрос клиента: «{text}»
Ответь коротко (1-3 предложения), простыми словами. Цены называй только из списка выше. Если вопрос медицинский
и ответа нет в списке, скажи, что передал вопрос врачу. Ничего не обещай от имени врача."""


def _json(text: str) -> dict | None:
    m = re.search(r"\{.*\}", text, flags=re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def _rows(lines: list[Line]) -> str:
    return "\n".join(f"- {ln.code} | {ln.name} | {ln.qty} шт | {ln.total_kop // 100} ₽" for ln in lines)


class GigaBrain:
    def __init__(self, credentials: str, model: str = "GigaChat-2-Pro", scope: str = "GIGACHAT_API_PERS") -> None:
        self.model = model
        self.client = GigaChat(credentials=credentials, scope=scope, model=model,
                               ca_bundle_file=str(CA), timeout=60)

    async def _ask(self, prompt: str, temperature: float = 0.1) -> str:
        chat = Chat(messages=[Messages(role=MessagesRole.USER, content=prompt)], temperature=temperature)
        r = await self.client.achat(chat)
        return r.choices[0].message.content.strip()

    async def parse_doctor(self, text: str, prices: PriceList) -> Parsed | None:
        price = "\n".join(f"{it.code} | {it.name} | {it.unit}" for it in prices.items.values())
        raw = await self._ask(PARSE_PROMPT.format(price=price) + f"\n\nСлова врача: «{text}»")
        data = _json(raw)
        if not data or not isinstance(data.get("items"), list):
            log.warning("GigaChat parse: не JSON")
            return None
        items = []
        for it in data["items"]:
            phrase = str(it.get("phrase") or "").strip()
            code = (it.get("code") or None)
            code = str(code).upper() if code else None
            cands = [c.code for c in prices.candidates(phrase)] if phrase else []
            if code and code not in prices.items:
                code = None  # модель выдумала код: спросим врача
            try:
                qty = max(1, int(it.get("qty") or 1))
            except (TypeError, ValueError):
                qty = 1
            minutes = it.get("minutes") or extract_minutes(phrase)
            if code and prices.get(code).minutes_per_unit:
                if not minutes:
                    code = None  # для наркоза по 15 минут нужно время: спросим врача
                else:
                    qty = prices.qty_from_minutes(code, int(minutes))
            items.append(ParsedItem(phrase=phrase, code=code, qty=qty, confidence=0.9 if code else 0.0,
                                    minutes=int(minutes) if minutes else None, candidates=cands))
        kind = "decrease" if data.get("kind") == "decrease" else "increase"
        notes = [str(n) for n in data.get("notes") or []]
        return Parsed(kind=kind, items=items, notes=notes) if items else None

    async def client_intent(self, text: str, lines: list[Line]) -> dict | None:
        data = _json(await self._ask(INTENT_PROMPT.format(lines=_rows(lines), text=text)))
        if not data or data.get("intent") not in ("agree", "defer", "question"):
            return None
        codes = [str(c).upper() for c in data.get("codes") or [] if str(c).upper() in {ln.code for ln in lines}]
        return {"intent": data["intent"], "codes": codes}

    async def explain_change(self, pet: str, lines: list[Line], kind: str, source: str = "") -> str | None:
        src = f"Слова врача: «{source}»\n" if source else ""
        return await self._ask(EXPLAIN_PROMPT.format(pet=pet, lines=_rows(lines), source=src), temperature=0.4)

    async def answer_question(self, text: str, pet: str, lines: list[Line]) -> str | None:
        return await self._ask(ANSWER_PROMPT.format(pet=pet, lines=_rows(lines), text=text), temperature=0.3)
