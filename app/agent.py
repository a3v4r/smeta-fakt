"""Агент «Смета → факт»: ведёт изменение сметы от слов мастера или врача до денег в кассе.

Не зависит от Telegram: общается через Notifier. Деньги считает pricing, двигает MCP ЮKassa,
языковая модель (если подключена) только сопоставляет фразы и пишет тексты.
"""
from __future__ import annotations

import asyncio
import html
import re
import logging
from dataclasses import dataclass, field
from typing import Protocol

from app.config import ClinicConfig
from app.parse import SKIP_RE, Parsed, ParsedItem, parse_codes, parse_rules
from app.pay.mcp import McpError, McpMaybeDone, YooKassaMcp
from app.pricing import Line, PriceList, code_qty, deferred_cost_estimate, qty_ok, refund_available, rub, rub_human, total
from app.store import Store, now

log = logging.getLogger(__name__)

Buttons = list[list[tuple[str, str]]]   # ряды кнопок: (текст, callback_data)
PAYABLE = ("sent", "disputed", "split_offered")   # статусы, в которых клиент может согласиться и оплатить


class Notifier(Protocol):
    async def staff(self, text: str, buttons: Buttons | None = None) -> None: ...
    async def admin(self, text: str, buttons: Buttons | None = None) -> None: ...
    async def client(self, chat_id: int, text: str, buttons: Buttons | None = None) -> None: ...


class Brain(Protocol):
    """Языковая модель. Если её нет или она ошиблась, агент работает по правилам."""
    async def parse_doctor(self, text: str, prices: PriceList) -> Parsed | None: ...
    async def explain_change(self, pet: str, lines: list[Line], kind: str, source: str = "") -> str | None: ...
    async def client_intent(self, text: str, lines: list[Line]) -> dict | None: ...
    async def answer_question(self, text: str, pet: str, lines: list[Line]) -> str | None: ...


@dataclass
class Agent:
    cfg: ClinicConfig
    prices: PriceList
    store: Store
    mcp: YooKassaMcp
    notify: Notifier
    brain: Brain | None = None
    _tasks: set = field(default_factory=set)  # отложенные проверки чеков: держим ссылки, чтобы задачи не собрал GC

    @property
    def w(self):
        return self.cfg.staff

    # 1. Врач (мастер) надиктовал изменения

    async def on_doctor_text(self, est_id: str, text: str) -> int | None:
        est = self.store.estimate(est_id)
        if not est:
            await self.notify.staff(f"Смета {est_id} не найдена.")
            return None
        self.store.log(est_id, f"{self.w.nom} прислал изменения", detail=text)
        # «По Ричу» / «паричу» (так его слышит распознавание): обращение к питомцу, не работа
        pet = (est["pet"] or "").lower()
        if len(pet) >= 3:
            text = re.sub(rf"\b(?:по|па)\s*{re.escape(pet[:3])}\w*[,.:]?", " ", text, flags=re.I).strip()
        parsed, mode = await self._parse(est_id, text)
        self.store.log(est_id, f"сопоставление с прайсом: {mode}",
                       detail=[(i.phrase, i.code, i.qty, round(i.confidence, 2)) for i in parsed.items])
        for i in parsed.items:
            if i.code and not qty_ok(self.prices.get(i.code), i.qty):
                self.store.log(est_id, f"подозрительное количество {i.code} × {i.qty}: спрашиваю {self.w.gen}")
                i.confidence = 0.0
                i.candidates = [f"{i.code} × {i.qty}?"]

        if parsed.kind == "mixed":
            # и добавление, и отмена в одном сообщении: знак каждой позиции сам не угадываю
            self.store.log(est_id, f"в сообщении и добавление, и отмена: спрашиваю {self.w.gen}")
            await self.notify.staff(f"{est_id}: в сообщении есть и новые работы, и отменённые. Пришлите двумя "
                                    "сообщениями: отдельно что добавили и отдельно что не делали.")
            return None
        self._add_bundles(parsed)
        sure = [i for i in parsed.items if i.code and i.confidence >= 0.6]
        unsure = parsed.unsure
        lines = [self.prices.line(i.code, i.qty) for i in sure]
        phrases = [i.phrase for i in sure]
        if parsed.kind == "decrease" and lines:
            lines, phrases, gone = self._clamp_to_estimate(est_id, lines, phrases)
            if gone:
                unsure = [*unsure, *(ParsedItem(phrase=f"{g}: нет в смете или уже вернули", code=None, qty=0,
                                                confidence=0.0) for g in gone)]
        if not lines:
            await self.notify.staff(self._unsure_text(unsure) or f"Не нашёл позиций в прайсе. Пришлите коды, например: {self.cfg.code_example}")
            return None

        cid = self.store.add_change(est_id, parsed.kind, lines, phrases, text)
        table = self._table(lines, phrases)
        sign = "Доплата" if parsed.kind == "increase" else "К возврату"
        msg = f"<b>{est_id}, {est['pet']}</b>: изменения сметы\n{table}\n<b>{sign}: {rub_human(total(lines))}</b>"
        if unsure:
            msg += "\n\n" + self._unsure_text(unsure)
        notes = [n for n in parsed.notes if not SKIP_RE.match(n.lower().strip(" .:"))]  # «По Ричу» не показываем
        if notes:
            msg += ("\n\nНе учёл как работы: " + ", ".join(f"«{html.escape(n)}»" for n in notes)
                    + ". Если это работа, пришлите код.")

        if parsed.kind == "decrease":
            await self._propose_refund(cid, msg)
            return cid

        amount = total(lines)
        if amount <= self.cfg.auto_limit_rub * 100:
            self.store.log(est_id, f"доплата {rub_human(amount)} ниже порога {self.cfg.auto_limit_rub} ₽: отправляю клиенту сам")
            await self.notify.staff(msg + "\n\nСумма ниже порога, отправляю клиенту сам.",
                                    [[("Отменить", f"cancel:{cid}")]])
            await self.send_to_client(cid)
        else:
            self.store.update_change(cid, status="needs_admin")
            self.store.log(est_id, f"доплата {rub_human(amount)} выше порога {self.cfg.auto_limit_rub} ₽: нужен администратор")
            await self.notify.admin(msg + f"\n\nВыше порога {self.cfg.auto_limit_rub} ₽, нужно ваше подтверждение.",
                                    [[("Отправить клиенту", f"approve:{cid}"), ("Отклонить", f"cancel:{cid}")]])
        return cid

    def _add_bundles(self, parsed: Parsed) -> None:
        """Работа тянет за собой запчасти из конфига: «замена колодок» → работа + комплект колодок."""
        have = {i.code for i in parsed.items}
        for i in list(parsed.items):
            if not i.code or i.confidence < 0.6:
                continue
            for part in self.cfg.bundles.get(i.code, []):
                code, n = code_qty(part)
                if code in have or code not in self.prices.items:
                    continue
                if n > 1 and self.prices.get(i.code).unit == "работа":
                    # «три свечи меняем», «антифриза два литра»: число относится к запчасти, работа одна
                    qty, i.qty = (i.qty if i.qty > 1 else n), 1
                else:
                    qty = i.qty * n
                parsed.items.append(ParsedItem(phrase=f"{i.phrase}: запчасть", code=code, qty=qty,
                                               confidence=i.confidence))
                have.add(code)

    def _clamp_to_estimate(self, est_id: str, lines: list[Line], phrases: list[str]):
        """Вернуть можно только то, что есть в смете или в оплаченных доплатах, минус прошлые уменьшения."""
        left: dict[str, int] = {}
        for ln in self.store.estimate_lines(est_id):
            left[ln.code] = left.get(ln.code, 0) + ln.qty
        for ch in self.store.changes(est_id):
            if ch["kind"] == "increase" and ch["status"] == "paid":
                for ln in self.store.change_lines(ch["id"]):
                    left[ln.code] = left.get(ln.code, 0) + ln.qty
            elif ch["kind"] == "decrease" and ch["status"] not in ("cancelled", "priced"):
                for ln in self.store.change_lines(ch["id"]):
                    left[ln.code] = left.get(ln.code, 0) - ln.qty
        out, out_ph, gone = [], [], []
        for ln, ph in zip(lines, phrases):
            n = min(ln.qty, left.get(ln.code, 0))
            if n <= 0:
                gone.append(f"{ln.code} {ln.name}")
                continue
            left[ln.code] -= n
            out.append(self.prices.line(ln.code, n))
            out_ph.append(ph)
        return out, out_ph, gone

    async def _parse(self, est_id: str, text: str) -> tuple[Parsed, str]:
        """Два независимых разбора: правила и GigaChat. Расходятся: берём тот, где все позиции найдены уверенно."""
        direct = parse_codes(text, self.prices)
        if direct:
            return direct, "коды"
        rules = parse_rules(text, self.prices)
        if not self.brain or rules.kind == "mixed":
            return rules, "правила"
        try:
            llm = await self.brain.parse_doctor(text, self.prices)
        except Exception as e:  # noqa: BLE001
            log.warning("LLM parse failed: %s", e)
            llm = None
        if not llm:
            return rules, "правила (GigaChat не ответил)"
        sig = lambda p: (p.kind, sorted((i.code, i.qty) for i in p.items if i.code))  # noqa: E731
        if sig(llm) == sig(rules) or not rules.items:
            return llm, "GigaChat, правила согласны"
        self.store.log(est_id, "разборы GigaChat и правил разошлись",
                       detail={"GigaChat": sig(llm), "правила": sig(rules)})
        if llm.kind != rules.kind and not llm.unsure and not rules.unsure:
            # один разбор слышит доплату, другой возврат: решает человек
            for i in rules.items:
                i.confidence, i.candidates = 0.0, [f"{i.code} ({'возврат' if rules.kind == 'decrease' else 'доплата'})"]
            return rules, f"разошлись в знаке, вопрос {self.w.dat}"
        codes = lambda p: sorted({i.code for i in p.items if i.code})  # noqa: E731
        if codes(llm) == codes(rules) and not llm.unsure and not rules.unsure:
            # позиции те же, количества разные: такие позиции спрашиваем, остальные берём
            lq = {}
            for i in llm.items:
                lq[i.code] = lq.get(i.code, 0) + i.qty
            rq = {}
            for i in rules.items:
                rq[i.code] = rq.get(i.code, 0) + i.qty
            for i in rules.items:
                if lq.get(i.code) != rq.get(i.code):
                    i.confidence = 0.0
                    i.candidates = [f"{i.code} × {lq[i.code]}", f"{i.code} × {rq[i.code]}"]
            return rules, f"разошлись в количестве, вопрос {self.w.dat}"
        if not llm.unsure and rules.unsure:
            return llm, "GigaChat (правила не уверены)"
        if not llm.unsure and not rules.unsure:
            only_llm = set(codes(llm)) - set(codes(rules))
            only_rules = set(codes(rules)) - set(codes(llm))
            if only_llm and only_rules:
                # оба уверены, но назвали разные позиции: сумму без человека не считаем
                for i in rules.items:
                    if i.code in only_rules:
                        i.confidence = 0.0
                        i.candidates = [f"{i.code} × {i.qty} (правила)",
                                        *(f"{j.code} × {j.qty} (GigaChat)" for j in llm.items if j.code in only_llm)]
                return rules, f"разошлись в позициях, вопрос {self.w.dat}"
            # один разбор нашёл больше позиций, второй их просто пропустил: берём полный
            return (llm, "GigaChat (правила пропустили позицию)") if only_llm else (rules, "правила (GigaChat пропустил позицию)")
        if not rules.unsure:
            return rules, "правила (GigaChat разошёлся)"
        return llm, f"GigaChat, есть вопросы {self.w.dat}"

    async def admin_approve(self, cid: int, who: str = "администратор") -> None:
        ch = self.store.change(cid)
        if ch["status"] != "needs_admin" or ch["kind"] != "increase":
            return  # повторное нажатие или кнопка устарела
        # статус меняем сразу, до ожидания модели: второе нажатие не отправит объяснение ещё раз
        self.store.update_change(cid, status="approved", approved_kop=ch["total_kop"], approved_by=who)
        self.store.log(ch["estimate_id"], "человек: администратор подтвердил доплату", detail=rub_human(ch["total_kop"]))
        await self.send_to_client(cid)

    async def cancel(self, cid: int) -> None:
        ch = self.store.change(cid)
        est = self.store.estimate(ch["estimate_id"])
        st = ch["status"]
        if st == "cancelled":
            return
        if st in ("paid", "refunding", "refunded"):
            what = {"paid": "клиент уже оплатил", "refunding": "возврат уже идёт", "refunded": "возврат уже проведён"}[st]
            hint = (f" Если работы не будет, напишите, что её не делали: предложу возврат." if st == "paid" else "")
            await self.notify.staff(f"{est['id']}: отменить нельзя, {what}.{hint}")
            return
        self.store.update_change(cid, status="cancelled")
        for p in self.store.payments(est["id"]):
            if p["change_id"] == cid and p["status"] == "pending" and not p["replaced"]:
                self.store.update_payment(p["id"], replaced=1)
                self.store.log(est["id"], "ссылка отменённого изменения помечена «заменена»", detail=p["id"])
        self.store.log(est["id"], "человек: изменение отменено")
        await self.notify.staff(f"Изменение по {est['id']} отменено.")
        if ch["kind"] == "increase" and st in ("sent", "disputed", "split_offered", "paying") and est["client_chat_id"]:
            await self.notify.client(est["client_chat_id"],
                                     f"{est['pet']}: клиника отменила доплату {rub_human(ch['total_kop'])}, оплачивать не нужно.")

    # 2. Объяснение клиенту и согласие

    async def send_to_client(self, cid: int) -> None:
        ch = self.store.change(cid)
        if ch["status"] not in ("priced", "approved", "waiting_client"):
            return  # уже отправлено, оплачивается или отменено
        est = self.store.estimate(ch["estimate_id"])
        lines = self.store.change_lines(cid)
        if not est["client_chat_id"]:
            # отправим, как только клиент откроет бота по ссылке (resume_client)
            self.store.update_change(cid, status="waiting_client")
            await self.notify.staff(f"Клиент по {est['id']} ещё не подключил бота: ссылка /start {est['id']}. "
                                    "Отправлю изменения, как только он откроет ссылку.")
            return
        self.store.update_change(cid, status="sending")
        text = await self._explain(est["pet"], lines, "increase", ch["source_text"] or "")
        if self.store.change(cid)["status"] != "sending":
            return  # пока писали объяснение, изменение отменили
        self.store.update_change(cid, status="sent")
        self.store.log(est["id"], "объяснение отправлено клиенту")
        await self.notify.client(est["client_chat_id"], text, [
            [(f"Согласен, {rub_human(total(lines))}", f"agree:{cid}")],
            [("Задать вопрос", f"ask:{cid}")],
        ])

    async def resume_client(self, est_id: str) -> None:
        """Клиент открыл бота: отправить изменения, которые ждали его подключения."""
        for ch in self.store.changes(est_id):
            if ch["status"] == "waiting_client":
                await self.send_to_client(ch["id"])

    async def client_agree(self, cid: int, chat_id: int) -> None:
        ch = self.store.change(cid)
        est_id = ch["estimate_id"]
        if ch["status"] not in PAYABLE:
            if ch["status"] == "cancelled":
                await self.notify.client(chat_id, "Это изменение клиника отменила, оплачивать не нужно.")
            return  # уже оплачивается, оплачено или ждёт администратора
        lines = self.store.change_lines(cid)
        amount = total(lines)
        approved = ch["approved_kop"]
        if amount > self.cfg.auto_limit_rub * 100 and approved is not None and amount > approved:
            self.store.update_change(cid, status="needs_admin")
            await self.notify.client(chat_id, "Сумма выросла, нужно подтверждение администратора. Напишем вам.")
            await self.notify.admin(f"{est_id}: сумма выросла до {rub_human(amount)}.", [[("Отправить клиенту", f"approve:{cid}")]])
            return
        self.store.update_change(cid, status="paying", consent_at=now(), consent_by=chat_id)
        self.store.log(est_id, "человек: клиент согласился", detail={"сумма": rub_human(amount), "позиции": [ln.code for ln in lines]})
        # старые ссылки этого изменения больше не актуальны
        for p in self.store.payments(est_id):
            if p["change_id"] == cid and p["status"] == "pending":
                self.store.update_payment(p["id"], replaced=1)
                self.store.log(est_id, "старая ссылка помечена «заменена»", detail=p["id"])

        est = self.store.estimate(est_id)
        prepay = self.store.prepay(est_id)
        receipt = self._receipt(est["client_email"], lines)
        desc = f"{est_id} доплата"
        saved_card = bool(prepay and prepay["payment_method_id"])
        try:
            if saved_card:
                p = await self.mcp.create_payment(rub(amount), desc, receipt=receipt,
                                                  payment_method_id=prepay["payment_method_id"])
            else:
                p = await self.mcp.create_payment(rub(amount), desc, receipt=receipt)
        except McpMaybeDone as e:
            # ЮKassa не ответила, платёж мог создаться: повтор мог бы задвоить списание, кнопку не даём
            self.store.log(est_id, "ЮKassa не ответила: платёж мог создаться", "create_payment", str(e))
            await self.notify.admin(f"{est_id}: ЮKassa не ответила на создание доплаты {rub_human(amount)}, платёж мог "
                                    "создаться. Проверьте в личном кабинете. Если платежа нет, отмените изменение и "
                                    "пришлите его снова.", [[("Отменить изменение", f"cancel:{cid}")]])
            await self.notify.client(chat_id, "Ссылка задерживается, администратор проверит и напишет вам.")
            return
        except McpError as e:
            # ЮKassa точно отказала: возвращаем изменение в прежний статус, чтобы «Согласен» сработал снова
            if self.store.change(cid)["status"] == "paying":
                self.store.update_change(cid, status=ch["status"])
            self.store.log(est_id, "ошибка ЮKassa", "create_payment", str(e))
            await self.notify.staff(f"Не удалось создать платёж по {est_id}: {html.escape(str(e))}")
            if self.store.change(cid)["status"] in PAYABLE:
                await self.notify.client(chat_id, "Не получилось создать ссылку на оплату. Нажмите ещё раз через минуту.",
                                         [[(f"Согласен, {rub_human(amount)}", f"agree:{cid}")]])
            return
        self.store.add_payment(p, est_id, cid, "extra", amount)
        step = "автоплатёж с сохранённой карты" if saved_card else "ссылка на доплату"
        self.store.log(est_id, step, "create_payment", {"id": p["id"], "status": p["status"], "сумма": rub(amount)})
        if self.store.change(cid)["status"] == "cancelled":
            # пока ЮKassa создавала платёж, изменение отменили: ссылку клиенту не отправляем
            self.store.update_payment(p["id"], replaced=1)
            self.store.log(est_id, "платёж создан уже после отмены: ссылка не отправлена", detail=p["id"])
            if saved_card:
                await self.notify.admin(f"{est_id}: списание {rub_human(amount)} с сохранённой карты ушло уже после "
                                        "отмены изменения. Если оно пройдёт, верните его в личном кабинете ЮKassa.")
            return
        if saved_card:
            await self.notify.client(chat_id, f"Списываем {rub_human(amount)} с карты, сохранённой при предоплате. Пришлём подтверждение.")
        else:
            await self.notify.client(chat_id, f"Ссылка на оплату {rub_human(amount)}:\n{p['confirmation_url']}",
                                     [[("Оплатить", "url:" + p["confirmation_url"])]])

    # 3. Спор и разбивка

    async def client_text(self, chat_id: int, text: str) -> None:
        est = self.store.estimate_by_client(chat_id)
        if not est:
            await self.notify.client(chat_id, "Не нашёл вашу смету. Откройте ссылку, которую прислала клиника.")
            return
        if len(text) > 3000:   # пересылаем персоналу целиком в одно сообщение Telegram
            text = text[:3000] + "…"
        ch = self.store.open_change(est["id"], PAYABLE)
        if not ch:
            await self.notify.client(chat_id, f"Передал ваше сообщение {self.w.dat}.")
            await self.notify.staff(f"{est['id']}, сообщение клиента: {html.escape(text)}")
            return
        lines = self.store.change_lines(ch["id"])
        intent = None
        if self.brain:
            try:
                intent = await self.brain.client_intent(text, lines)
            except Exception as e:  # noqa: BLE001
                log.warning("LLM intent failed: %s", e)
        intent = intent or _intent_rules(text, lines, self.prices)
        self.store.log(est["id"], "разбор ответа клиента", detail=intent)

        kind = intent.get("intent")
        if kind == "agree":
            await self.client_agree(ch["id"], chat_id)
        elif kind == "defer" and intent.get("codes"):
            codes = [c for c in intent["codes"] if any(ln.code == c for ln in lines)]
            if not codes:
                await self.notify.client(chat_id, f"Уточню у {self.w.gen} и вернусь.")
                return
            self.store.update_change(ch["id"], status="disputed")
            for code in codes:
                it = self.prices.get(code)
                note = "" if it.deferrable else " (в прайсе отмечено как неоткладываемое)"
                self.store.log(est["id"], f"клиент просит отложить {code}: спрашиваю {self.w.gen}")
                await self.notify.staff(
                    f"{est['id']}: клиент просит отложить «{it.name}»{note}. Можно отложить?",
                    [[("Да, можно", f"defer_ok:{ch['id']}:{code}"), ("Нет, нужно сейчас", f"defer_no:{ch['id']}:{code}")]],
                )
            await self.notify.client(chat_id, f"Спросил {self.w.gen}, можно ли это отложить. Ответ придёт через пару минут.")
        else:
            answer = None
            if self.brain:
                try:
                    answer = await self.brain.answer_question(text, est["pet"], lines)
                    # цены в ответе пишет только код: любые числа от модели отбрасываем
                    if answer and (not numbers_ok(answer, lines) or re.search(r"\d{3,}|тыс", answer)):
                        log.warning("LLM answer rejected by number check")
                        answer = None
                    answer = html.escape(answer) if answer else None
                except Exception as e:  # noqa: BLE001
                    log.warning("LLM answer failed: %s", e)
            if re.search(r"сколько|стоит|цен|дорог", text.lower()):
                # цены пишет только код: таблицей к ответу модели или вместо него
                table = "Цены по прайсу:\n" + self._rows(lines)
                answer = f"{answer}\n\n{table}" if answer else f"{table}\n\nОстальное уточню у {self.w.gen}."
            answer = answer or f"Передал вопрос {self.w.dat}, он ответит в этом чате."
            await self.notify.client(chat_id, answer, [[(f"Согласен, {rub_human(total(lines))}", f"agree:{ch['id']}")]])
            await self.notify.staff(f"{est['id']}, вопрос клиента: {html.escape(text)}")

    async def doctor_defer(self, cid: int, code: str, allowed: bool) -> None:
        ch = self.store.change(cid)
        est = self.store.estimate(ch["estimate_id"])
        it = self.prices.get(code)
        if ch["status"] not in ("disputed", "split_offered"):
            # клиент уже согласился, оплатил или изменение отменили: кнопка устарела
            self.store.log(est["id"], f"кнопка «отложить {code}» устарела", detail=ch["status"])
            await self.notify.staff(f"{est['id']}: уже неактуально, клиент согласился, оплатил или изменение отменено.")
            return
        moved = {code} | {code_qty(p)[0] for p in self.cfg.bundles.get(code, [])}   # запчасти откладываются с работой
        already = {ln.code for ln in self.store.deferred_lines(cid)}
        if allowed and code in already:
            return  # повторное нажатие «Да, можно»: предложение уже у клиента
        self.store.log(est["id"], f"человек: {self.w.nom} {'разрешил' if allowed else 'не разрешил'} отложить {code}")
        full = self.store.change_lines(cid, include_deferred=True)
        if not allowed:
            for c in moved & already:   # нельзя откладывать: позиция снова в сумме
                self.store.set_deferred(cid, c, False)
            await self.notify.client(est["client_chat_id"],
                                     f"{self.w.nom.capitalize()} считает, что «{lc(it.name)}» откладывать нельзя: это нужно сделать сейчас.",
                                     [[(f"Согласен, {rub_human(total(self.store.change_lines(cid)))}", f"agree:{cid}")],
                                      [("Задать вопрос", f"ask:{cid}")]])
            return
        for c in moved:
            if any(ln.code == c for ln in self.store.change_lines(cid)):
                self.store.set_deferred(cid, c, True)
        now_lines = self.store.change_lines(cid)
        deferred = self.store.deferred_lines(cid)
        this_now = total(deferred)
        later = deferred_cost_estimate(self.prices, deferred, self.cfg.defer_extra_codes)
        self.store.update_change(cid, status="split_offered")
        self.store.log(est["id"], "предложена разбивка", detail={"всё": rub_human(total(full)), "сейчас": rub_human(total(now_lines)), "потом": rub_human(later)})
        works = [d for d in deferred if d.code not in {code_qty(p)[0] for ps in self.cfg.bundles.values() for p in ps}]
        what = ", ".join(f"«{lc(d.name)}»" for d in (works or deferred))
        many = len(works or deferred) > 1
        text = (
            f"{self.w.nom.capitalize()} разрешил отложить {what}. Два варианта:\n"
            f"1. Всё сейчас: {rub_human(total(full))}.\n"
            f"2. Сейчас без {'этих позиций' if many else 'этой позиции'}: {rub_human(total(now_lines))}. "
            + (f"{self.cfg.defer_note}, это от {rub_human(later)} вместо {rub_human(this_now)} сейчас.\n"
               if self.cfg.defer_extra_codes else f"Позже это можно сделать отдельно, примерно {rub_human(later)}.\n")
            +
            "Как вам удобнее?"
        )
        await self.notify.client(est["client_chat_id"], text, [
            [(f"Всё сейчас, {rub_human(total(full))}", f"all:{cid}:{code}")],
            [(f"Только необходимое, {rub_human(total(now_lines))}", f"agree:{cid}")],
        ])

    async def client_all_now(self, cid: int, code: str, chat_id: int) -> None:
        if self.store.change(cid)["status"] not in PAYABLE:
            await self.client_agree(cid, chat_id)   # он сам ответит, почему оплатить нельзя
            return
        for ln in self.store.deferred_lines(cid):   # «всё сейчас»: возвращаем все отложенные позиции и запчасти
            self.store.set_deferred(cid, ln.code, False)
        await self.client_agree(cid, chat_id)

    # 4. Смета уменьшилась: возврат

    async def _propose_refund(self, cid: int, msg: str) -> None:
        ch = self.store.change(cid)
        est_id = ch["estimate_id"]
        prepay = self.store.prepay(est_id)
        if not prepay:
            self.store.update_change(cid, status="cancelled")
            await self.notify.admin(msg + "\n\nОплаченной предоплаты не нашёл, вернуть нечего.")
            return
        avail = await self._refund_left(est_id, prepay)
        if avail is None:
            self.store.update_change(cid, status="cancelled")
            await self.notify.admin(msg + "\n\nНе смог проверить прошлые возвраты в ЮKassa. "
                                    f"Пришлите изменения ещё раз через минуту.")
            return
        if avail <= 0:
            self.store.update_change(cid, status="cancelled")
            self.store.log(est_id, "возвращать нечего: предоплата уже возвращена")
            await self.notify.admin(msg + f"\n\nПредоплата {rub_human(prepay['amount_kop'])} уже возвращена полностью, вернуть нечего.")
            return
        amount = min(ch["total_kop"], avail)
        self.store.update_change(cid, status="needs_admin", approved_kop=amount)
        short = ""
        if amount < ch["total_kop"]:
            short = (f"\nИз предоплаты можно вернуть только {rub_human(amount)}. Остальные "
                     f"{rub_human(ch['total_kop'] - amount)} оплачены доплатой: их верните в личном кабинете ЮKassa.")
        await self.notify.admin(
            msg + f"\n\nПредоплата {rub_human(prepay['amount_kop'])}, доступно к возврату {rub_human(avail)}.{short}",
            [[(f"Вернуть {rub_human(amount)}", f"refund:{cid}"), ("Не возвращать", f"cancel:{cid}")]],
        )

    async def _refund_left(self, est_id: str, prepay) -> int | None:
        """Сколько ещё можно вернуть из предоплаты: по данным ЮKassa (get_refunds). None, если ЮKassa не ответила."""
        try:
            refunds = await self.mcp.get_refunds(prepay["id"])
        except Exception as e:  # noqa: BLE001
            self.store.log(est_id, "ошибка ЮKassa", "get_refunds", str(e))
            return None
        done = [int(round(float(r["amount"]["value"]) * 100)) for r in refunds if r.get("status") != "canceled"]
        avail = refund_available(prepay["amount_kop"], done)
        self.store.log(est_id, "проверил прошлые возвраты", "get_refunds", {"было": len(done), "доступно": rub_human(avail)})
        return avail

    async def _find_lost_refund(self, est_id: str, payment_id: str, amount: int) -> dict | None:
        """Возврат, который ЮKassa создала, но ответ до нас не дошёл: в ЮKassa он есть, у нас в базе нет."""
        try:
            refunds = await self.mcp.get_refunds(payment_id)
        except Exception as e:  # noqa: BLE001
            self.store.log(est_id, "ошибка ЮKassa", "get_refunds", str(e))
            return None
        known = {row["id"] for row in self.store.db.execute("SELECT id FROM refunds WHERE payment_id=? OR estimate_id=?",
                                                            (payment_id, est_id))}
        for r in refunds:
            if r.get("id") not in known and r.get("status") != "canceled" and r["amount"]["value"] == rub(amount):
                self.store.log(est_id, "возврат нашёлся в ЮKassa", "get_refunds", {"id": r["id"], "status": r.get("status")})
                return r
        return None

    async def admin_refund(self, cid: int) -> None:
        ch = self.store.change(cid)
        if ch["status"] != "needs_admin" or ch["kind"] != "decrease":
            return  # повторное нажатие или кнопка устарела
        self.store.update_change(cid, status="refunding")
        est_id = ch["estimate_id"]
        est = self.store.estimate(est_id)
        prepay = self.store.prepay(est_id)
        lines = self.store.change_lines(cid)
        amount = ch["approved_kop"] if ch["approved_kop"] is not None else total(lines)
        # пока кнопка ждала, могли пройти другие возвраты: сверяемся с ЮKassa ещё раз
        avail = await self._refund_left(est_id, prepay) if prepay else 0
        if avail is None:
            self.store.update_change(cid, status="needs_admin")
            await self.notify.admin(f"Возврат по {est_id}: ЮKassa не ответила, попробуйте ещё раз.",
                                    [[(f"Вернуть {rub_human(amount)}", f"refund:{cid}"), ("Не возвращать", f"cancel:{cid}")]])
            return
        amount = min(amount, avail)
        if amount <= 0:
            self.store.update_change(cid, status="cancelled")
            await self.notify.admin(f"{est_id}: предоплата уже возвращена полностью, вернуть нечего.")
            return
        self.store.update_change(cid, approved_kop=amount)
        self.store.log(est_id, "человек: администратор подтвердил возврат", detail=rub_human(amount))
        if amount == total(lines):
            receipt = self._receipt(est["client_email"], lines)
        else:  # возврат меньше суммы позиций (часть уже вернули): одна строка чека на сумму возврата
            receipt = self._receipt(est["client_email"], [Line("REFUND", "Возврат за неоказанные услуги", 1, amount)])
        try:
            r = await self.mcp.create_refund(prepay["id"], rub(amount), f"{est_id}: работы не понадобились", receipt=receipt)
        except McpMaybeDone as e:
            # ЮKassa не ответила: возврат мог пройти. Ищем его в ЮKassa, вслепую не повторяем
            self.store.log(est_id, "ЮKassa не ответила: возврат мог пройти", "create_refund", str(e))
            r = await self._find_lost_refund(est_id, prepay["id"], amount)
            if not r:
                await self.notify.admin(f"{est_id}: ЮKassa не ответила на возврат {rub_human(amount)}, и я не вижу его в "
                                        "списке возвратов. Проверьте в личном кабинете, прежде чем возвращать снова.",
                                        [[("Проверил, вернуть снова", f"refund:{cid}"), ("Не возвращать", f"cancel:{cid}")]])
                self.store.update_change(cid, status="needs_admin")
                return
        except McpError as e:
            self.store.log(est_id, "ошибка возврата", "create_refund", str(e))
            self.store.update_change(cid, status="needs_admin")   # кнопка снова работает
            await self.notify.admin(f"Возврат по {est_id} не прошёл: {html.escape(str(e))}",
                                    [[(f"Повторить, {rub_human(amount)}", f"refund:{cid}"), ("Не возвращать", f"cancel:{cid}")]])
            return
        self.store.add_refund(r, est_id, cid, amount)
        self.store.update_change(cid, status="refunding")
        self.store.log(est_id, "возврат создан", "create_refund", {"id": r["id"], "status": r["status"], "сумма": rub(amount)})
        if r.get("status") == "succeeded":
            await self._refund_done(r["id"])
        else:
            await self.notify.admin(f"Возврат {rub_human(amount)} по {est_id} создан, жду подтверждения ЮKassa.")

    # 0. Предоплата по смете (до начала работ)

    async def send_prepay(self, est_id: str, chat_id: int) -> None:
        est = self.store.estimate(est_id)
        lines = self.store.estimate_lines(est_id)
        rows = "\n".join(f"• {ln.name}" + (f" × {ln.qty}" if ln.qty > 1 else "") + f": {rub_human(ln.total_kop)}" for ln in lines)
        head = f"Смета {est_id}, {est['pet']}:\n{rows}\n<b>Итого: {rub_human(total(lines))}</b>"
        if self.store.prepay(est_id):
            await self.notify.client(chat_id, head + "\n\nПредоплата получена. Если по ходу работ что-то изменится, напишем сюда.")
            return
        pending = [p for p in self.store.payments(est_id) if p["kind"] == "prepay" and p["status"] == "pending"]
        if pending:
            url = pending[-1]["url"]
        else:
            try:
                p = await self.mcp.create_payment(rub(total(lines)), f"{est_id} предоплата",
                                                  receipt=self._receipt(est["client_email"], lines))
            except McpError as e:
                self.store.log(est_id, "ошибка ЮKassa", "create_payment", str(e))
                await self.notify.client(chat_id, head + "\n\nНе удалось создать ссылку, администратор свяжется с вами.")
                return
            self.store.add_payment(p, est_id, None, "prepay", total(lines))
            self.store.log(est_id, "ссылка на предоплату", "create_payment", {"id": p["id"], "status": p["status"], "сумма": rub(total(lines))})
            url = p["confirmation_url"]
        await self.notify.client(chat_id, head + "\n\nОплатите предоплату по ссылке:", [[("Оплатить", "url:" + url)]])

    # 5. Наблюдение за платежами и возвратами

    async def watch_forever(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception as e:  # noqa: BLE001
                log.exception("watcher: %s", e)
            await asyncio.sleep(self.cfg.poll_seconds)

    async def tick(self) -> None:
        # каждый платёж и возврат проверяем отдельно: ошибка по одному не останавливает остальные
        for p in self.store.pending_payments():
            try:
                await self._check_payment(p)
            except Exception as e:  # noqa: BLE001
                log.warning("get_payment %s: %s", p["id"], e)
        for r in self.store.pending_refunds():
            try:
                await self._check_refund(r)
            except Exception as e:  # noqa: BLE001
                log.warning("get_refund %s: %s", r["id"], e)

    async def _check_payment(self, p) -> None:
        info = await self.mcp.get_payment(p["id"])
        status = info.get("status")
        if status == p["status"]:
            await self._maybe_remind(p)
            return
        self.store.update_payment(p["id"], status=status, payment_method_id=info.get("payment_method_id"))
        self.store.log(p["estimate_id"], f"платёж {status}", "get_payment", {"id": p["id"], "сумма": rub_human(p["amount_kop"])})
        if status == "succeeded":
            await self._payment_done(p)
        elif status == "canceled":
            await self._payment_canceled(p)

    async def _payment_canceled(self, p) -> None:
        """Платёж не прошёл или ссылка истекла: изменение снова ждёт согласия, клиенту новая кнопка."""
        est = self.store.estimate(p["estimate_id"])
        if p["kind"] == "prepay":
            await self.notify.staff(f"{est['id']}: предоплата {rub_human(p['amount_kop'])} не прошла (платёж отменён).")
            return
        ch = self.store.change(p["change_id"])
        if p["replaced"] or not ch or ch["status"] != "paying":
            return
        self.store.update_change(ch["id"], status="sent")
        amount = total(self.store.change_lines(ch["id"]))
        await self.notify.staff(f"{est['id']}: доплата {rub_human(p['amount_kop'])} не прошла, клиенту отправлена новая кнопка.")
        if est["client_chat_id"]:
            await self.notify.client(est["client_chat_id"],
                                     f"{est['pet']}: платёж {rub_human(p['amount_kop'])} не прошёл. Нажмите «Согласен», пришлю новую ссылку.",
                                     [[(f"Согласен, {rub_human(amount)}", f"agree:{ch['id']}")]])

    async def _check_refund(self, r) -> None:
        info = await self.mcp.call("get_refund", {"id": r["id"]})
        status = info.get("status")
        if status == r["status"]:
            return
        self.store.update_refund(r["id"], status=status)
        self.store.log(r["estimate_id"], f"возврат {status}", "get_refund", {"id": r["id"]})
        if status == "succeeded":
            await self._refund_done(r["id"])
        elif status == "canceled":
            ch = self.store.change(r["change_id"])
            self.store.update_change(r["change_id"], status="needs_admin")
            await self.notify.admin(f"{r['estimate_id']}: ЮKassa отменила возврат {rub_human(r['amount_kop'])}. Повторить?",
                                    [[(f"Вернуть {rub_human(ch['approved_kop'] or r['amount_kop'])}", f"refund:{r['change_id']}"),
                                      ("Не возвращать", f"cancel:{r['change_id']}")]])

    async def _maybe_remind(self, p) -> None:
        """Клиент не оплатил доплату: не больше reminders_max напоминаний с интервалом remind_seconds."""
        if p["kind"] != "extra" or p["replaced"] or p["reminders"] >= self.cfg.reminders_max:
            return
        ch = self.store.change(p["change_id"]) if p["change_id"] else None
        if not ch or ch["status"] != "paying":
            return  # изменение оплачено другой ссылкой или отменено
        from datetime import datetime, timezone
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(p["created_at"])).total_seconds()
        if age < self.cfg.remind_seconds * (p["reminders"] + 1):
            return
        est = self.store.estimate(p["estimate_id"])
        self.store.update_payment(p["id"], reminders=p["reminders"] + 1)
        self.store.log(est["id"], f"напоминание клиенту {p['reminders'] + 1} из {self.cfg.reminders_max}")
        if est["client_chat_id"]:
            await self.notify.client(est["client_chat_id"],
                                     f"{est['pet']}: напоминаем про доплату {rub_human(p['amount_kop'])}.",
                                     [[("Оплатить", "url:" + p["url"])]] if p["url"] else None)
        if p["reminders"] + 1 >= self.cfg.reminders_max:
            await self.notify.admin(f"{est['id']}: клиент не оплатил доплату после {self.cfg.reminders_max} напоминаний. Позвоните ему.")

    async def _payment_done(self, p) -> None:
        est = self.store.estimate(p["estimate_id"])
        if p["kind"] == "prepay":
            await self.notify.staff(f"{est['id']}, {est['pet']}: предоплата {rub_human(p['amount_kop'])} получена.")
            if est["client_chat_id"]:
                await self.notify.client(est["client_chat_id"], f"Предоплата {rub_human(p['amount_kop'])} получена, спасибо.")
            return
        ch = self.store.change(p["change_id"])
        if ch["status"] == "cancelled":
            self.store.log(est["id"], "оплачено отменённое изменение: нужен возврат", detail=p["id"])
            await self.notify.admin(f"{est['id']}: клиент оплатил {rub_human(p['amount_kop'])} по отменённому изменению. "
                                    "Нужен возврат этого платежа в личном кабинете ЮKassa.")
            await self._check_receipts(est["id"], payment_id=p["id"])
            return
        if ch["status"] == "paid":
            # изменение уже оплачено другой ссылкой: это переплата
            self.store.log(est["id"], "вторая оплата одного изменения: переплата", detail=p["id"])
            await self.notify.admin(f"{est['id']}: клиент оплатил ещё и вторую ссылку на {rub_human(p['amount_kop'])}. "
                                    "Это переплата, верните её в личном кабинете ЮKassa.")
            await self._check_receipts(est["id"], payment_id=p["id"])
            return
        if p["replaced"]:
            self.store.log(est["id"], "клиент оплатил прежнюю ссылку", detail=p["id"])
            await self.notify.admin(f"{est['id']}: клиент оплатил прежнюю ссылку на {rub_human(p['amount_kop'])}, "
                                    "новая ссылка больше не нужна.")
        self.store.update_change(ch["id"], status="paid")
        for other in self.store.payments(est["id"]):   # остальные ссылки этого изменения больше не нужны
            if other["change_id"] == ch["id"] and other["id"] != p["id"] and other["status"] == "pending" and not other["replaced"]:
                self.store.update_payment(other["id"], replaced=1)
                self.store.log(est["id"], "ссылка помечена «заменена»: изменение уже оплачено", detail=other["id"])
        if p["amount_kop"] >= total(self.store.change_lines(ch["id"], include_deferred=True)):
            for ln in self.store.deferred_lines(ch["id"]):   # оплачено всё, ничего не отложено
                self.store.set_deferred(ch["id"], ln.code, False)
        deferred = self.store.deferred_lines(ch["id"])
        note = ""
        if deferred:
            note = "\nОтложено на следующий визит: " + ", ".join(lc(d.name) for d in deferred) + "."
        await self.notify.staff(f"✅ {est['id']}: клиент оплатил {rub_human(p['amount_kop'])}. Можно продолжать.{note}")
        if est["client_chat_id"]:
            await self.notify.client(est["client_chat_id"], f"Оплата {rub_human(p['amount_kop'])} получена, спасибо. Чек придёт на почту.")
        await self._check_receipts(est["id"], payment_id=p["id"])

    async def _refund_done(self, refund_id: str) -> None:
        r = self.store.db.execute("SELECT * FROM refunds WHERE id=?", (refund_id,)).fetchone()
        est = self.store.estimate(r["estimate_id"])
        self.store.update_refund(refund_id, status="succeeded")
        self.store.update_change(r["change_id"], status="refunded")
        lines = self.store.change_lines(r["change_id"])
        names = ", ".join(lc(ln.name) for ln in lines)
        await self.notify.admin(f"✅ {est['id']}: возврат {rub_human(r['amount_kop'])} проведён.")
        rest = total(lines) - r["amount_kop"]
        if rest > 0:
            await self.notify.admin(f"{est['id']}: осталось вернуть клиенту {rub_human(rest)} из доплаты, "
                                    "это нужно сделать в личном кабинете ЮKassa.")
        if est["client_chat_id"]:
            await self.notify.client(
                est["client_chat_id"],
                f"{est['pet']}: не понадобились {names}. Мы вернули {rub_human(r['amount_kop'])} на карту, "
                "обычно деньги приходят за несколько дней. Чек возврата придёт на почту."
                + (f" Остальные {rub_human(rest)} вернёт администратор отдельно." if rest > 0 else ""),
            )
        await self._check_receipts(est["id"], refund_id=refund_id)

    async def _check_receipts(self, est_id: str, payment_id: str | None = None, refund_id: str | None = None,
                              attempt: int = 1) -> None:
        """Чек пробивается не сразу: сначала его нет или он pending. Проверяем ещё раз через минуту, до 3 раз."""
        try:
            items = await self.mcp.get_receipts(payment_id=payment_id, refund_id=refund_id)
        except Exception as e:  # noqa: BLE001
            self.store.log(est_id, "чек не проверен", "get_receipts", str(e))
            return
        found = [(i.get("type"), i.get("status")) for i in items]
        if items and all(i.get("status") == "succeeded" for i in items):
            self.store.log(est_id, "чек пробит", "get_receipts", found)
            return
        if attempt >= 3:
            self.store.log(est_id, "чек так и не пробит: нужна проверка человеком", "get_receipts", found)
            await self.notify.admin(f"{est_id}: чек по {'возврату' if refund_id else 'платежу'} не пробит, проверьте кассу.")
            return
        self.store.log(est_id, "чек ещё формируется, проверю через минуту", "get_receipts", found)

        async def later() -> None:
            await asyncio.sleep(60)
            await self._check_receipts(est_id, payment_id, refund_id, attempt + 1)
        task = asyncio.create_task(later())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # Вспомогательное

    def _receipt(self, email: str, lines: list[Line]) -> dict:
        rc = self.cfg.receipt
        return {
            "customer": {"email": email or "client@example.com"},
            "internet": True,
            "tax_system_code": rc.tax_system_code,
            "items": [
                {
                    "description": ln.name[:128],
                    "amount": {"value": rub(ln.price_kop), "currency": "RUB"},
                    "quantity": ln.qty,
                    "vat_code": rc.vat_code,
                    "measure": "piece",
                    "payment_subject": rc.payment_subject,
                    "payment_mode": rc.payment_mode,
                }
                for ln in lines
            ],
        }

    @staticmethod
    def _rows(lines: list[Line]) -> str:
        return "\n".join(f"• {ln.name}" + (f" × {ln.qty}" if ln.qty > 1 else "") + f": {rub_human(ln.total_kop)}" for ln in lines)

    async def _explain(self, pet: str, lines: list[Line], kind: str, source: str = "") -> str:
        table = f"{self._rows(lines)}\n\n<b>Доплата: {rub_human(total(lines))}</b>"
        if self.brain:
            try:
                text = await self.brain.explain_change(pet, lines, kind, source)
                # модель пишет только «зачем», цены и суммы добавляет код
                if text and numbers_ok(text, lines) and not re.search(r"\d{3,}", text):
                    return f"Здравствуйте! {html.escape(text)}\n\n{table}"
                log.warning("LLM explanation rejected by number check")
            except Exception as e:  # noqa: BLE001
                log.warning("LLM explain failed: %s", e)
        return (f"Здравствуйте! {pet}: по ходу работы {self.w.nom} добавил:\n{table}\n"
                "Если есть вопросы, нажмите «Задать вопрос».")

    def _table(self, lines: list[Line], phrases: list[str]) -> str:
        return "\n".join(
            f"• «{html.escape(ph)}» → {ln.code} {ln.name} × {ln.qty} = {rub_human(ln.total_kop)}" for ln, ph in zip(lines, phrases)
        )

    def _unsure_text(self, unsure) -> str:
        if not unsure:
            return ""
        rows = []
        for i in unsure:
            c = ", ".join(i.candidates[:3]) if i.candidates else "нет вариантов"
            rows.append(f"• «{html.escape(i.phrase)}»: не уверен (варианты: {c})")
        return f"Уточните, пришлите коды, например «{self.cfg.code_example}»:\n" + "\n".join(rows)


def lc(name: str) -> str:
    """Название с маленькой буквы, но аббревиатуры (ЭКГ, УЗИ) как есть."""
    return name if name[:2].isupper() else name[:1].lower() + name[1:]


def numbers_ok(text: str, lines: list[Line]) -> bool:
    """Все суммы в тексте модели должны совпадать с посчитанными кодом."""
    from app.parse import words_to_digits
    text = words_to_digits(text)   # «тысяча шестьсот рублей» тоже проверяем, хотя бы десятки и единицы
    allowed = {ln.total_kop // 100 for ln in lines} | {ln.price_kop // 100 for ln in lines} | {total(lines) // 100}
    for m in re.finditer(r"(\d[\d  ]*)\s*(тыс\w*\.?\s*)?(₽|руб|р\.|р\b)", text):
        val = int(re.sub(r"\D", "", m.group(1))) * (1000 if m.group(2) else 1)
        if val not in allowed:
            return False
    return True


DEFER_RE = re.compile(r"потом|отлож\w*|не сейчас|позже|в следующий раз|следующ\w+ раз|в другой раз"
                      r"|\bбез\b|не надо|не нужн\w*|не будем|не делайте|уберите|купим сами|сами купим")
NEG_RE = re.compile(r"\bне\s+(?:соглас\w*|хоч\w*|готов\w*|буду)|\bнет\b|дорог|подума|отказ|не уверен"
                    r"|только|частичн|дешевл|скидк|обсуд|перезвон|созвон|посмотр|половин")
# согласие: ответ состоит только из слов согласия и вежливости («Да, согласен, спасибо»)
AGREE_WORDS = re.compile(r"\b(?:да|согласен|согласна|согласны|оплачу|ок|окей|хорошо|ладно|давайте|делайте|спасибо"
                         r"|конечно|всё|все|пожалуйста|выставляйте|присылайте|ссылку)\b")
FILLER_RE = re.compile(r"\b(а|можно|давайте|пожалуйста|ли|это|мы|сами|купим|сделаем|зуб|зуба|но|хорошо|да|нет)\b")


def _intent_rules(text: str, lines: list[Line], prices: PriceList) -> dict:
    """Запасной разбор ответа клиента без модели. Сомневаемся: это вопрос, а не согласие."""
    t = text.lower()
    if DEFER_RE.search(t):
        in_change = {ln.code for ln in lines}
        # ищем позицию по словам клиента без слов про отсрочку; «оплачу позже» позицию не называет
        what = FILLER_RE.sub(" ", DEFER_RE.sub(" ", t))
        codes = [it.code for s, it in prices.scored(what, limit=10) if it.code in in_change and s >= 0.5]
        if codes:
            return {"intent": "defer", "codes": codes[:1]}
        return {"intent": "question"}
    if NEG_RE.search(t) or "?" in t:
        return {"intent": "question"}
    if AGREE_WORDS.search(t) and not re.sub(r"[\W_]+", "", AGREE_WORDS.sub(" ", t)):
        return {"intent": "agree"}
    return {"intent": "question"}
