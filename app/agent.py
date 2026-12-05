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
from app.pay.mcp import McpError, YooKassaMcp
from app.pricing import Line, PriceList, code_qty, deferred_cost_estimate, qty_ok, refund_available, rub, rub_human, total
from app.store import Store, now

log = logging.getLogger(__name__)

Buttons = list[list[tuple[str, str]]]   # ряды кнопок: (текст, callback_data)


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

        self._add_bundles(parsed)
        sure = [i for i in parsed.items if i.code and i.confidence >= 0.6]
        unsure = parsed.unsure
        lines = [self.prices.line(i.code, i.qty) for i in sure]
        phrases = [i.phrase for i in sure]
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
                parsed.items.append(ParsedItem(phrase=f"{i.phrase}: запчасть", code=code, qty=i.qty * n,
                                               confidence=i.confidence))
                have.add(code)

    async def _parse(self, est_id: str, text: str) -> tuple[Parsed, str]:
        """Два независимых разбора: правила и GigaChat. Расходятся: берём тот, где все позиции найдены уверенно."""
        direct = parse_codes(text, self.prices)
        if direct:
            return direct, "коды"
        rules = parse_rules(text, self.prices)
        if not self.brain:
            return rules, "правила"
        try:
            llm = await self.brain.parse_doctor(text, self.prices)
        except Exception as e:  # noqa: BLE001
            log.warning("LLM parse failed: %s", e)
            llm = None
        if not llm:
            return rules, "правила (GigaChat не ответил)"
        sig = lambda p: sorted((i.code, i.qty) for i in p.items if i.code)  # noqa: E731
        if sig(llm) == sig(rules) or not rules.items:
            return llm, "GigaChat, правила согласны"
        self.store.log(est_id, "разборы GigaChat и правил разошлись",
                       detail={"GigaChat": sig(llm), "правила": sig(rules)})
        if not llm.unsure and rules.unsure:
            return llm, "GigaChat (правила не уверены)"
        if not rules.unsure:
            return rules, "правила (GigaChat разошёлся)"
        return llm, f"GigaChat, есть вопросы {self.w.dat}"

    async def admin_approve(self, cid: int, who: str = "администратор") -> None:
        ch = self.store.change(cid)
        if ch["status"] != "needs_admin":
            return  # повторное нажатие
        self.store.update_change(cid, approved_kop=ch["total_kop"], approved_by=who)
        self.store.log(ch["estimate_id"], "человек: администратор подтвердил доплату", detail=rub_human(ch["total_kop"]))
        await self.send_to_client(cid)

    async def cancel(self, cid: int) -> None:
        ch = self.store.change(cid)
        self.store.update_change(cid, status="cancelled")
        self.store.log(ch["estimate_id"], "человек: изменение отменено")
        await self.notify.staff(f"Изменение по {ch['estimate_id']} отменено.")

    # 2. Объяснение клиенту и согласие

    async def send_to_client(self, cid: int) -> None:
        ch = self.store.change(cid)
        est = self.store.estimate(ch["estimate_id"])
        lines = self.store.change_lines(cid)
        if not est["client_chat_id"]:
            await self.notify.staff(f"Клиент по {est['id']} ещё не подключил бота: ссылка /start {est['id']}")
            return
        text = await self._explain(est["pet"], lines, "increase", ch["source_text"] or "")
        self.store.update_change(cid, status="sent")
        self.store.log(est["id"], "объяснение отправлено клиенту")
        await self.notify.client(est["client_chat_id"], text, [
            [(f"Согласен, {rub_human(total(lines))}", f"agree:{cid}")],
            [("Задать вопрос", f"ask:{cid}")],
        ])

    async def client_agree(self, cid: int, chat_id: int) -> None:
        ch = self.store.change(cid)
        est_id = ch["estimate_id"]
        if ch["status"] in ("paying", "paid"):
            return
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
        try:
            if prepay and prepay["payment_method_id"]:
                p = await self.mcp.create_payment(rub(amount), desc, receipt=receipt,
                                                  payment_method_id=prepay["payment_method_id"])
                self.store.log(est_id, "автоплатёж с сохранённой карты", "create_payment", {"id": p["id"], "status": p["status"]})
                self.store.add_payment(p, est_id, cid, "extra", amount)
                await self.notify.client(chat_id, f"Списываем {rub_human(amount)} с карты, сохранённой при предоплате. Пришлём подтверждение.")
            else:
                p = await self.mcp.create_payment(rub(amount), desc, receipt=receipt)
                self.store.log(est_id, "ссылка на доплату", "create_payment", {"id": p["id"], "status": p["status"]})
                self.store.add_payment(p, est_id, cid, "extra", amount)
                await self.notify.client(chat_id, f"Ссылка на оплату {rub_human(amount)}:\n{p['confirmation_url']}",
                                         [[("Оплатить", "url:" + p["confirmation_url"])]])
        except McpError as e:
            self.store.log(est_id, "ошибка ЮKassa", "create_payment", str(e))
            await self.notify.staff(f"Не удалось создать платёж по {est_id}: {e}")

    # 3. Спор и разбивка

    async def client_text(self, chat_id: int, text: str) -> None:
        est = self.store.estimate_by_client(chat_id)
        if not est:
            await self.notify.client(chat_id, "Не нашёл вашу смету. Откройте ссылку, которую прислала клиника.")
            return
        ch = self.store.last_change(est["id"])
        if not ch or ch["status"] not in ("sent", "disputed", "split_offered"):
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
                    if answer and not numbers_ok(answer, lines):
                        log.warning("LLM answer rejected by number check")
                        answer = None
                    answer = html.escape(answer) if answer else None
                except Exception as e:  # noqa: BLE001
                    log.warning("LLM answer failed: %s", e)
            answer = answer or f"Передал вопрос {self.w.dat}, он ответит в этом чате."
            await self.notify.client(chat_id, answer, [[(f"Согласен, {rub_human(total(lines))}", f"agree:{ch['id']}")]])
            await self.notify.staff(f"{est['id']}, вопрос клиента: {html.escape(text)}")

    async def doctor_defer(self, cid: int, code: str, allowed: bool) -> None:
        ch = self.store.change(cid)
        est = self.store.estimate(ch["estimate_id"])
        it = self.prices.get(code)
        self.store.log(est["id"], f"человек: {self.w.nom} {'разрешил' if allowed else 'не разрешил'} отложить {code}")
        full = self.store.change_lines(cid, include_deferred=True)
        if not allowed:
            await self.notify.client(est["client_chat_id"],
                                     f"{self.w.nom.capitalize()} считает, что «{lc(it.name)}» откладывать нельзя: это нужно сделать сейчас.",
                                     [[(f"Согласен, {rub_human(total(full))}", f"agree:{cid}")], [("Задать вопрос", f"ask:{cid}")]])
            return
        self.store.set_deferred(cid, code, True)
        for part in self.cfg.bundles.get(code, []):  # запчасти откладываются вместе с работой
            if any(ln.code == code_qty(part)[0] for ln in self.store.change_lines(cid)):
                self.store.set_deferred(cid, code_qty(part)[0], True)
        now_lines = self.store.change_lines(cid)
        later = deferred_cost_estimate(self.prices, self.store.deferred_lines(cid), self.cfg.defer_extra_codes)
        self.store.update_change(cid, status="split_offered")
        self.store.log(est["id"], "предложена разбивка", detail={"всё": rub_human(total(full)), "сейчас": rub_human(total(now_lines)), "потом": rub_human(later)})
        text = (
            f"{self.w.nom.capitalize()} разрешил отложить «{lc(it.name)}». Два варианта:\n"
            f"1. Всё сейчас: {rub_human(total(full))}.\n"
            f"2. Сейчас без этой позиции: {rub_human(total(now_lines))}. "
            + (f"{self.cfg.defer_note}, это от {rub_human(later)} вместо {rub_human(it.price_kop)} сейчас.\n"
               if self.cfg.defer_extra_codes else f"Позже это можно сделать отдельно, примерно {rub_human(later)}.\n")
            +
            "Как вам удобнее?"
        )
        await self.notify.client(est["client_chat_id"], text, [
            [(f"Всё сейчас, {rub_human(total(full))}", f"all:{cid}:{code}")],
            [(f"Только необходимое, {rub_human(total(now_lines))}", f"agree:{cid}")],
        ])

    async def client_all_now(self, cid: int, code: str, chat_id: int) -> None:
        self.store.set_deferred(cid, code, False)
        await self.client_agree(cid, chat_id)

    # 4. Смета уменьшилась: возврат

    async def _propose_refund(self, cid: int, msg: str) -> None:
        ch = self.store.change(cid)
        est_id = ch["estimate_id"]
        prepay = self.store.prepay(est_id)
        if not prepay:
            await self.notify.admin(msg + "\n\nОплаченной предоплаты не нашёл, вернуть нечего.")
            return
        refunds = await self.mcp.get_refunds(prepay["id"])
        done = [int(round(float(r["amount"]["value"]) * 100)) for r in refunds if r.get("status") != "canceled"]
        avail = refund_available(prepay["amount_kop"], done)
        self.store.log(est_id, "проверил прошлые возвраты", "get_refunds", {"было": len(done), "доступно": rub_human(avail)})
        amount = min(ch["total_kop"], avail)
        self.store.update_change(cid, status="needs_admin", approved_kop=amount)
        await self.notify.admin(
            msg + f"\n\nПредоплата {rub_human(prepay['amount_kop'])}, доступно к возврату {rub_human(avail)}.",
            [[(f"Вернуть {rub_human(amount)}", f"refund:{cid}"), ("Не возвращать", f"cancel:{cid}")]],
        )

    async def admin_refund(self, cid: int) -> None:
        ch = self.store.change(cid)
        if ch["status"] != "needs_admin":
            return  # повторное нажатие
        self.store.update_change(cid, status="refunding")
        est_id = ch["estimate_id"]
        est = self.store.estimate(est_id)
        prepay = self.store.prepay(est_id)
        lines = self.store.change_lines(cid)
        amount = ch["approved_kop"] or total(lines)
        self.store.log(est_id, "человек: администратор подтвердил возврат", detail=rub_human(amount))
        if amount == total(lines):
            receipt = self._receipt(est["client_email"], lines)
        else:  # возврат меньше суммы позиций (часть уже вернули): одна строка чека на сумму возврата
            receipt = self._receipt(est["client_email"], [Line("REFUND", "Возврат за неоказанные услуги", 1, amount)])
        try:
            r = await self.mcp.create_refund(prepay["id"], rub(amount), f"{est_id}: работы не понадобились", receipt=receipt)
        except McpError as e:
            self.store.log(est_id, "ошибка возврата", "create_refund", str(e))
            await self.notify.admin(f"Возврат по {est_id} не прошёл: {e}")
            return
        self.store.add_refund(r, est_id, cid, amount)
        self.store.update_change(cid, status="refunding")
        self.store.log(est_id, "возврат создан", "create_refund", {"id": r["id"], "status": r["status"]})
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
            self.store.log(est_id, "ссылка на предоплату", "create_payment", {"id": p["id"], "status": p["status"]})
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
        for p in self.store.pending_payments():
            info = await self.mcp.get_payment(p["id"])
            status = info.get("status")
            if status == p["status"]:
                await self._maybe_remind(p)
                continue
            self.store.update_payment(p["id"], status=status, payment_method_id=info.get("payment_method_id"))
            self.store.log(p["estimate_id"], f"платёж {status}", "get_payment", {"id": p["id"], "сумма": rub_human(p["amount_kop"])})
            if status == "succeeded":
                await self._payment_done(p)

        for r in self.store.pending_refunds():
            info = await self.mcp.call("get_refund", {"id": r["id"]})
            if info.get("status") != r["status"]:
                self.store.update_refund(r["id"], status=info.get("status"))
                self.store.log(r["estimate_id"], f"возврат {info.get('status')}", "get_refund", {"id": r["id"]})
                if info.get("status") == "succeeded":
                    await self._refund_done(r["id"])

    async def _maybe_remind(self, p) -> None:
        """Клиент не оплатил доплату: не больше reminders_max напоминаний с интервалом remind_seconds."""
        if p["kind"] != "extra" or p["replaced"] or p["reminders"] >= self.cfg.reminders_max:
            return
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
        if p["replaced"]:
            self.store.log(est["id"], "оплачена заменённая ссылка: возможна переплата")
            await self.notify.admin(f"{est['id']}: клиент оплатил и старую ссылку на {rub_human(p['amount_kop'])}. Проверьте переплату.")
        ch = self.store.change(p["change_id"])
        self.store.update_change(ch["id"], status="paid")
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
        if est["client_chat_id"]:
            await self.notify.client(
                est["client_chat_id"],
                f"{est['pet']}: не понадобились {names}. Мы вернули {rub_human(r['amount_kop'])} на карту, "
                "обычно деньги приходят за несколько дней. Чек возврата придёт на почту.",
            )
        await self._check_receipts(est["id"], refund_id=refund_id)

    async def _check_receipts(self, est_id: str, payment_id: str | None = None, refund_id: str | None = None,
                              attempt: int = 1) -> None:
        """Чек пробивается не сразу: сначала его нет или он pending. Проверяем ещё раз через минуту, до 3 раз."""
        try:
            items = await self.mcp.get_receipts(payment_id=payment_id, refund_id=refund_id)
        except McpError as e:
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

    async def _explain(self, pet: str, lines: list[Line], kind: str, source: str = "") -> str:
        rows = "\n".join(f"• {ln.name}" + (f" × {ln.qty}" if ln.qty > 1 else "") + f": {rub_human(ln.total_kop)}" for ln in lines)
        table = f"{rows}\n\n<b>Доплата: {rub_human(total(lines))}</b>"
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
    import re
    allowed = {ln.total_kop // 100 for ln in lines} | {ln.price_kop // 100 for ln in lines} | {total(lines) // 100}
    for m in re.finditer(r"(\d[\d  ]{2,})\s*(₽|руб)", text):
        val = int(re.sub(r"\D", "", m.group(1)))
        if val not in allowed:
            return False
    return True


DEFER_RE = re.compile(r"потом|отлож\w*|не сейчас|позже|в следующий раз|следующ\w+ раз|в другой раз")
AGREE_RE = re.compile(r"\b(согласен|согласна|ок|окей|давайте|оплачу|хорошо|да)\b")
FILLER_RE = re.compile(r"\b(а|можно|давайте|пожалуйста|ли|это|мы|сами|купим|сделаем|зуб|зуба)\b")


def _intent_rules(text: str, lines: list[Line], prices: PriceList) -> dict:
    t = text.lower()
    if DEFER_RE.search(t):
        in_change = {ln.code for ln in lines}
        # ищем позицию по словам клиента без слов про отсрочку
        what = FILLER_RE.sub(" ", DEFER_RE.sub(" ", t))
        codes = [c.code for c in prices.candidates(what, limit=10) if c.code in in_change]
        return {"intent": "defer", "codes": codes[:1]}
    if AGREE_RE.search(t) and "?" not in t:
        return {"intent": "agree"}
    return {"intent": "question"}
