"""Telegram: чат персонала (врач или мастер и администратор) и чат клиента в одном боте.

Персонал: /staff. Клиент: ссылка вида t.me/<бот>?start=SF-0042.
Для показа с одного аккаунта: /client переключает чат в роль клиента, /staff обратно.
"""
from __future__ import annotations

import html
import logging
import re
import tempfile
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.agent import Agent, Buttons
from app.config import ClinicConfig
from app.pricing import rub_human
from app.seed import seed
from app.store import Store

log = logging.getLogger(__name__)
EST_RE = re.compile(r"\b[A-ZА-Я]{2,4}-\d{3,5}\b", re.I)  # SF-0042, AS-0101


def keyboard(buttons: Buttons | None) -> InlineKeyboardMarkup | None:
    if not buttons:
        return None
    rows = []
    for row in buttons:
        rows.append([
            InlineKeyboardButton(text=t, url=d[4:]) if d.startswith("url:") else InlineKeyboardButton(text=t, callback_data=d)
            for t, d in row
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


class TgNotifier:
    """Куда агент пишет: персоналу, администраторам, клиенту."""

    def __init__(self, bot: Bot, store: Store, cfg: ClinicConfig) -> None:
        self.bot, self.store, self.cfg = bot, store, cfg

    def _staff(self) -> list[int]:
        return list(dict.fromkeys([*self.cfg.staff_chat_ids, *self.store.staff_chats()]))

    def _admins(self) -> list[int]:
        # для показа администратор сидит в том же чате персонала
        return list(dict.fromkeys([*self.cfg.admin_chat_ids, *self.store.staff_chats()]))

    async def _send(self, chat_id: int, text: str, buttons: Buttons | None) -> None:
        if len(text) > 4000:   # лимит Telegram 4096: длинное сообщение клиента обрезаем, а не теряем
            text = re.sub(r"<[^>]*$", "", text[:3990]) + "…"
        try:
            await self.bot.send_message(chat_id, text, reply_markup=keyboard(buttons), disable_web_page_preview=True)
        except Exception as e:  # noqa: BLE001
            log.warning("send to %s failed: %s", chat_id, e)

    async def staff(self, text: str, buttons: Buttons | None = None) -> None:
        for cid in self._staff():
            await self._send(cid, f"{self.cfg.staff.icon} <i>{self.cfg.staff.dat.capitalize()}</i>\n" + text, buttons)

    async def admin(self, text: str, buttons: Buttons | None = None) -> None:
        for cid in self._admins():
            await self._send(cid, "🧾 <i>Администратору</i>\n" + text, buttons)

    async def client(self, chat_id: int, text: str, buttons: Buttons | None = None) -> None:
        ch = self.store.chat(chat_id)
        prefix = "👤 <i>Клиенту</i>\n" if ch and ch["staff"] else ""
        await self._send(chat_id, prefix + text, buttons)


def build_router(agent: Agent, store: Store, speech=None) -> Router:
    r = Router()

    def is_staff(chat_id: int) -> bool:
        ch = store.chat(chat_id)
        return bool(ch and ch["staff"]) or chat_id in agent.cfg.staff_chat_ids or chat_id in agent.cfg.admin_chat_ids

    def est_list() -> str:
        rows = []
        for e in store.estimates():
            pre = store.prepay(e["id"])
            state = f"предоплата {rub_human(pre['amount_kop'])} ✅" if pre else "предоплаты нет"
            client = "клиент в боте" if e["client_chat_id"] else "клиент не подключён"
            rows.append(f"• <b>{e['id']}</b> {e['pet']}: {state}, {client}")
        return "\n".join(rows) or "Смет нет. /demo создаст две демо-сметы."

    async def staff_menu(m: Message) -> None:
        me = await m.bot.get_me()
        links = "\n".join(f"{e['id']}: t.me/{me.username}?start={e['id']}" for e in store.estimates())
        buttons = [[InlineKeyboardButton(text=f"{e['id']} {e['pet']}", callback_data=f"est:{e['id']}")]
                   for e in store.estimates()]
        ch = store.chat(m.chat.id)
        cur = ch["current_est"] if ch else None
        await m.answer(
            f"<b>{agent.cfg.name}</b>, чат персонала.\n{est_list()}\n\n"
            f"Текущая смета: <b>{cur or 'не выбрана'}</b>. Пишите изменения обычным текстом, например:\n"
            f"<i>{html.escape(agent.cfg.staff_example)}</i>\n\n"
            f"Ссылки для клиентов:\n{links or 'нет'}\n\n"
            "/demo демо-сметы, /log журнал, /stats итоги смены, /unbind SF-… отвязать клиента, /client стать клиентом",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
            disable_web_page_preview=True,
        )

    @r.message(CommandStart(deep_link=True))
    async def start_client(m: Message, command: CommandObject) -> None:
        est_id = (command.args or "").upper()
        est = store.estimate(est_id)
        if not est:
            await m.answer("Смета не найдена. Проверьте ссылку от клиники.")
            return
        if est["client_chat_id"] and est["client_chat_id"] != m.chat.id and not is_staff(m.chat.id):
            # смету уже открыл другой чат: чужой номер сметы не даёт перехватить клиента
            store.log(est_id, "смету пытались открыть из другого чата", detail=m.chat.id)
            await m.answer("Эта смета уже открыта в другом чате. Если это ваша смета, обратитесь в клинику.")
            await agent.notify.staff(f"{est_id}: смету пытались открыть из другого чата Telegram. "
                                     f"Если клиент сменил аккаунт, отвяжите старый чат: /unbind {est_id}, "
                                     "и попросите клиента открыть ссылку снова.")
            return
        store.set_client_chat(est_id, m.chat.id)
        if not is_staff(m.chat.id):
            store.set_chat(m.chat.id, mode="client")   # чат персонала (демо с одного аккаунта) остаётся персоналом
        store.log(est_id, "клиент открыл бота")
        await agent.send_prepay(est_id, m.chat.id)
        await agent.resume_client(est_id)

    @r.message(CommandStart())
    async def start(m: Message) -> None:
        await m.answer("Бот клиники для смет и доплат. Клиенту: откройте ссылку, которую прислала клиника. "
                       "Персоналу: /staff.")

    @r.message(Command("staff"))
    async def staff(m: Message) -> None:
        cfg = agent.cfg
        if not cfg.demo_mode and m.chat.id not in cfg.staff_chat_ids + cfg.admin_chat_ids:
            await m.answer("Этот чат не указан в настройках как чат персонала.")
            return
        store.set_chat(m.chat.id, staff=1, mode="staff")
        await staff_menu(m)

    @r.message(Command("client"))
    async def client_mode(m: Message) -> None:
        store.set_chat(m.chat.id, mode="client")
        await m.answer("Теперь этот чат пишет как клиент. Вернуться: /staff")

    @r.message(Command("unbind"))
    async def unbind(m: Message, command: CommandObject) -> None:
        if not is_staff(m.chat.id):
            return
        est_id = (command.args or "").strip().upper()
        if not store.estimate(est_id):
            await m.answer("Нет такой сметы. Пример: /unbind SF-1042")
            return
        store.set_client_chat(est_id, None)
        store.log(est_id, "человек: отвязал чат клиента")
        await m.answer(f"{est_id}: чат клиента отвязан. Клиент может открыть ссылку заново.")

    @r.message(Command("demo"))
    async def demo(m: Message) -> None:
        if not is_staff(m.chat.id):
            return
        for task in list(agent._tasks):   # отложенные проверки старого прогона не должны трогать новые сметы
            task.cancel()
        ids = seed(store, agent.prices, agent.cfg.demo)
        # новый прогон начинается с первой демо-сметы, а не с той, что осталась выбранной от прошлого
        store.set_chat(m.chat.id, staff=1, mode="staff", current_est=ids[0] if ids else None)
        await staff_menu(m)

    @r.message(Command("est"))
    async def est(m: Message, command: CommandObject) -> None:
        est_id = (command.args or "").strip().upper()
        if not store.estimate(est_id):
            await m.answer("Нет такой сметы.")
            return
        store.set_chat(m.chat.id, current_est=est_id, mode="staff")
        await m.answer(f"Текущая смета: <b>{est_id}</b>")

    @r.message(Command("log"))
    async def journal(m: Message) -> None:
        if not is_staff(m.chat.id):
            return
        rows = []
        for e in store.events(20):
            tool = f" <code>{e['tool']}</code>" if e["tool"] else ""
            rows.append(f"{e['ts'][11:19]} {e['estimate_id'] or ''} {html.escape(e['step'])}{tool}")
        await m.answer("<b>Журнал агента</b> (время UTC)\n" + "\n".join(rows))

    @r.message(Command("stats"))
    async def stats(m: Message) -> None:
        if not is_staff(m.chat.id):
            return
        s = store.stats()
        await m.answer(
            "<b>Итоги смены</b>\n"
            f"Доплат получено: {rub_human(s['extra_paid_kop'])}\n"
            f"Ссылок на доплату: {s['extra_sent']}\n"
            f"Возвращено: {rub_human(s['refunds_kop'])} ({s['refunds']} возвр.)\n"
            f"Действий через MCP ЮKassa: {s['mcp_calls']}\n"
            f"Нажатий людей: {s['human_clicks']}"
        )

    @r.callback_query(F.data.startswith("est:"))
    async def pick_est(c: CallbackQuery) -> None:
        est_id = c.data.split(":", 1)[1]
        store.set_chat(c.message.chat.id, current_est=est_id, mode="staff")
        await c.answer(f"Текущая смета {est_id}")
        await c.message.answer(f"Текущая смета: <b>{est_id}</b>. Пишите изменения.")

    @r.callback_query()
    async def buttons(c: CallbackQuery) -> None:
        parts = (c.data or "").split(":")
        action, cid = parts[0], int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        chat_id = c.message.chat.id
        ch = store.change(cid) if cid else None
        if not ch:
            await c.answer("Устарело")
            return
        est = store.estimate(ch["estimate_id"])
        who = c.from_user.full_name if c.from_user else "администратор"
        staff_actions = {"approve", "cancel", "refund", "defer_ok", "defer_no"}
        if action in staff_actions and not is_staff(chat_id):
            await c.answer("Только для персонала")
            return
        if action not in staff_actions and chat_id != est["client_chat_id"]:
            await c.answer("Эта кнопка для клиента")
            return
        await c.answer()
        if action != "ask":
            try:
                await c.message.edit_reply_markup(reply_markup=None)
            except Exception:  # noqa: BLE001
                pass
        if action == "approve":
            await agent.admin_approve(cid, who)
        elif action == "cancel":
            await agent.cancel(cid)
        elif action == "refund":
            await agent.admin_refund(cid)
        elif action in ("defer_ok", "defer_no"):
            await agent.doctor_defer(cid, parts[2], action == "defer_ok")
        elif action == "agree":
            await agent.client_agree(cid, chat_id)
        elif action == "all":
            await agent.client_all_now(cid, parts[2], chat_id)
        elif action == "ask":
            store.set_chat(chat_id, mode="client")
            await c.message.answer("Напишите вопрос одним сообщением.")

    @r.message(F.voice | F.audio)
    async def voice(m: Message) -> None:
        if not speech:
            await m.answer("Голос не подключён, пришлите текстом.")
            return
        note = await m.answer("🎙 Распознаю голосовое…")
        media = m.voice or m.audio
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "voice.ogg"
            try:
                await m.bot.download(media, destination=path)
                said = await speech.transcribe(path)
            except Exception as e:  # noqa: BLE001
                log.warning("whisper: %s", e)
                said = ""
        if not said:
            await note.edit_text("Не разобрал голосовое, пришлите текстом.")
            return
        await note.edit_text(f"🎙 Распознано: <i>{html.escape(said)}</i>")
        await handle_text(m.chat.id, said, voice=True)

    @r.message(F.text)
    async def text(m: Message) -> None:
        await handle_text(m.chat.id, m.text)

    async def handle_text(chat_id: int, text: str, voice: bool = False) -> None:
        ch = store.chat(chat_id)
        if (ch is None or ch["mode"] == "staff") and is_staff(chat_id):
            est_id = _find_estimate(store, text, ch["current_est"] if ch else None)
            if not est_id:
                await agent.notify._send(chat_id, "По какой смете? Выберите в /staff или начните с номера сметы.", None)
                return
            if ch is None:
                store.set_chat(chat_id, current_est=est_id, staff=1, mode="staff")
            else:
                store.set_chat(chat_id, current_est=est_id)
            if voice:
                store.log(est_id, f"голосовое {agent.cfg.staff.gen} распознано (Whisper)", detail=text)
            await agent.on_doctor_text(est_id, text)
        else:
            await agent.client_text(chat_id, text)

    return r


def _find_estimate(store: Store, text: str, current: str | None) -> str | None:
    m = EST_RE.search(text)
    if m and store.estimate(m.group(0).upper()):
        return m.group(0).upper()
    low = text.lower()
    for e in store.estimates():
        pet = (e["pet"] or "").lower()
        if len(pet) >= 3 and re.search(rf"\b{re.escape(pet[:-1] if len(pet) > 3 else pet)}", low):
            return e["id"]
    return current
