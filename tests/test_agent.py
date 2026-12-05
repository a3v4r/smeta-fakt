"""Сквозные сценарии агента на поддельном MCP: без сети и без Telegram."""
import asyncio
from pathlib import Path

import pytest

from app.agent import Agent
from app.config import load_clinic
from app.pricing import PriceList
from app.store import Store

ROOT = Path(__file__).resolve().parent.parent


class FakeMcp:
    def __init__(self):
        self.calls = []
        self.payments = {}
        self.refunds = {}

    async def create_payment(self, amount, description, receipt=None, save_payment_method=None, payment_method_id=None):
        assert receipt, "в магазине включены чеки"
        s = sum(float(i["amount"]["value"]) * i["quantity"] for i in receipt["items"])
        assert abs(s - float(amount)) < 0.01, "сумма чека равна сумме платежа"
        pid = f"pay-{len(self.payments) + 1}"
        self.payments[pid] = {"id": pid, "status": "pending", "amount": {"value": amount},
                              "confirmation_url": f"https://yoomoney.ru/checkout/{pid}"}
        self.calls.append(("create_payment", amount))
        return dict(self.payments[pid])

    async def get_payment(self, pid):
        return self.payments[pid]

    async def create_refund(self, payment_id, amount, description, receipt=None):
        assert receipt
        rid = f"ref-{len(self.refunds) + 1}"
        self.refunds[rid] = {"id": rid, "status": "pending", "payment_id": payment_id, "amount": {"value": amount}}
        self.calls.append(("create_refund", amount))
        return dict(self.refunds[rid])

    async def get_refunds(self, payment_id):
        return [r for r in self.refunds.values() if r["payment_id"] == payment_id]

    async def get_receipts(self, payment_id=None, refund_id=None):
        return [{"type": "payment" if payment_id else "refund", "status": "succeeded"}]

    async def call(self, tool, args):
        assert tool == "get_refund"
        return self.refunds[args["id"]]


class FakeNotify:
    def __init__(self):
        self.log = []

    async def staff(self, text, buttons=None):
        self.log.append(("staff", text, buttons))

    async def admin(self, text, buttons=None):
        self.log.append(("admin", text, buttons))

    async def client(self, chat_id, text, buttons=None):
        self.log.append(("client", text, buttons))

    def last(self, who):
        return next(m for m in reversed(self.log) if m[0] == who)


@pytest.fixture
def env(tmp_path):
    cfg = load_clinic(ROOT / "clinics" / "vet" / "config.yaml")
    prices = PriceList.load(cfg.price_file)
    store = Store(tmp_path / "t.db")
    mcp, notify = FakeMcp(), FakeNotify()
    agent = Agent(cfg, prices, store, mcp, notify)
    pre42 = [prices.line(c, 1) for c in ("V040", "V022", "V041", "V030", "V033", "V073")]
    store.add_estimate("SF-0042", "Анна", "Рич", 111, "anna@example.com", pre42)
    store.add_payment({"id": "pre-42", "status": "succeeded"}, "SF-0042", None, "prepay", 12_550_00)
    pre43 = [prices.line(c, 1) for c in ("V016", "V011", "V062", "V013", "V010")]
    store.add_estimate("SF-0043", "Олег", "Тимофей", 222, "oleg@example.com", pre43)
    store.add_payment({"id": "pre-43", "status": "succeeded"}, "SF-0043", None, "prepay", 9_500_00)
    return agent, store, mcp, notify


def run(coro):
    return asyncio.run(coro)


def test_increase_over_limit_needs_admin_then_paid(env):
    agent, store, mcp, notify = env
    text = "два зуба под удаление, один сложный, наркоз на полчаса дольше, на дом синулокс 7 таблеток"
    cid = run(agent.on_doctor_text("SF-0042", text))
    assert "5 130 ₽" in notify.last("admin")[1]
    assert mcp.calls == []                       # без администратора денег не просим
    run(agent.admin_approve(cid))
    run(agent.client_agree(cid, 111))
    assert mcp.calls == [("create_payment", "5130.00")]
    mcp.payments["pay-1"]["status"] = "succeeded"
    run(agent.tick())
    assert "оплатил 5 130 ₽" in notify.last("staff")[1]
    assert store.change(cid)["status"] == "paid"
    assert store.change(cid)["consent_by"] == 111


def test_dispute_split(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0042", "V032 1, V031 1, V042 2, V070 7"))
    run(agent.admin_approve(cid))
    run(agent.client_text(111, "а резец можно потом?"))
    assert "Можно отложить" in notify.last("staff")[1]
    run(agent.doctor_defer(cid, "V031", True))
    msg = notify.last("client")[1]
    assert "4 430 ₽" in msg and "5 200 ₽" in msg
    run(agent.client_agree(cid, 111))
    assert mcp.calls == [("create_payment", "4430.00")]


def test_small_change_goes_without_admin(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0042", "V070 7, V020 1"))
    assert not [m for m in notify.log if m[0] == "admin"]
    run(agent.client_agree(cid, 111))
    assert mcp.calls == [("create_payment", "880.00")]


def test_decrease_refund(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0043", "Тимофею ЭКГ не делали, биохимию тоже, воротник не нужен"))
    assert "Вернуть 4 100 ₽" in notify.last("admin")[2][0][0][0]
    run(agent.admin_refund(cid))
    assert mcp.calls == [("create_refund", "4100.00")]
    mcp.refunds["ref-1"]["status"] = "succeeded"
    run(agent.tick())
    assert "вернули 4 100 ₽" in notify.last("client")[1]
    assert store.change(cid)["status"] == "refunded"


@pytest.mark.parametrize("text,intent,code", [
    ("а резец можно потом удалить?", "defer", "V031"),
    ("давайте сложный зуб в следующий раз", "defer", "V032"),
    ("антибиотик потом купим сами", "defer", "V070"),
    ("Да, оплачу", "agree", None),
    ("а зачем наркоз дольше?", "question", None),
])
def test_client_intent_rules(text, intent, code):
    from app.agent import _intent_rules
    prices = PriceList.load(ROOT / "clinics" / "vet" / "price.csv")
    lines = [prices.line(c, 1) for c in ("V032", "V031", "V042", "V070")]
    r = _intent_rules(text, lines, prices)
    assert r["intent"] == intent
    if code:
        assert r["codes"] == [code]


class FakeBrain:
    """Модель, которая теряет позицию: агент должен заметить расхождение с правилами."""

    def __init__(self, codes):
        self.codes = codes

    async def parse_doctor(self, text, prices):
        from app.parse import Parsed, ParsedItem
        return Parsed("decrease", [ParsedItem(c, c, 1, 0.9) for c in self.codes], notes=["воротник не нужен"])

    async def explain_change(self, *a):
        return None


def test_llm_disagreement_prefers_sure_rules(env):
    agent, store, mcp, notify = env
    agent.brain = FakeBrain(["V016", "V011"])
    text = "Тимофею ЭКГ не делали, биохимию тоже, хозяин принёс свежие анализы. Воротник не нужен, свой принесли."
    parsed, mode = run(agent._parse("SF-0043", text))
    assert sorted(i.code for i in parsed.items) == ["V011", "V016", "V062"]
    assert "правила" in mode


def test_voice_misrecognition_is_caught(env):
    """Whisper склеил «двести пятьдесят, семь таблеток» в «257 таблеток»: агент спрашивает врача, а не берёт деньги."""
    agent, store, mcp, notify = env
    text = ("паричу, два зуба под удаление, верхний четвёртый, прямоляр справа, там сложный и нижний резец, простое, "
            "наркоз продлеваем минут на 30, надом, синулокс, 257 таблеток.")
    cid = run(agent.on_doctor_text("SF-0042", text))
    codes = {ln.code: ln.qty for ln in store.change_lines(cid)}
    assert codes == {"V032": 1, "V031": 1, "V042": 2}
    msg = notify.last("admin")[1]
    assert "V070 × 257?" in msg and "4 500 ₽" in msg


def test_second_business_autoservice_without_code_changes(tmp_path):
    """Автосервис подключён только папкой clinics/auto: прайс, конфиг, слова «мастер», запчасти к работам."""
    from app.seed import seed

    cfg = load_clinic(ROOT / "clinics" / "auto" / "config.yaml")
    prices = PriceList.load(cfg.price_file)
    store = Store(tmp_path / "auto.db")
    mcp, notify = FakeMcp(), FakeNotify()
    agent = Agent(cfg, prices, store, mcp, notify)
    assert seed(store, prices, cfg.demo) == ["AS-0101"]
    from app.pricing import total
    assert total(store.estimate_lines("AS-0101")) == 7_250_00
    store.set_client_chat("AS-0101", 333)
    store.add_payment({"id": "pre-a", "status": "succeeded"}, "AS-0101", None, "prepay", 7_250_00)

    text = "Колодки передние до металла, меняем. Стойка стабилизатора стучит, тоже меняем"
    cid = run(agent.on_doctor_text("AS-0101", text))
    msg = notify.last("admin")[1]
    assert "8 200 ₽" in msg and "Не учёл" not in msg        # 1800 + 3900 + 900 + 1600: работы и запчасти
    run(agent.admin_approve(cid))
    run(agent.client_text(333, "а стойку можно в следующий раз?"))
    assert "Можно отложить" in notify.last("staff")[1] and "🩺" not in notify.last("staff")[1]
    run(agent.doctor_defer(cid, "A030", True))
    assert "Мастер разрешил" in notify.last("client")[1] and "наркоз" not in notify.last("client")[1]
    assert {ln.code for ln in store.change_lines(cid)} == {"A020", "A021"}   # стойка ушла вместе с запчастью


def test_receipt_not_ready_is_not_reported_as_checked(env):
    agent, store, mcp, notify = env

    async def no_receipts(payment_id=None, refund_id=None):
        return []
    mcp.get_receipts = no_receipts
    run(agent._check_receipts("SF-0043", refund_id="ref-1"))
    steps = [r["step"] for r in store.events()]
    assert any("формируется" in s for s in steps) and not any(s == "чек пробит" for s in steps)


# Регрессии: ошибки, найденные проверкой 6.12


def test_cancelled_change_cannot_be_paid(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0042", "V070 7, V020 1"))
    run(agent.cancel(cid))
    assert "отменила" in notify.last("client")[1]
    run(agent.client_agree(cid, 111))
    assert mcp.calls == []


def test_cancel_after_paid_is_refused(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0042", "V070 7, V020 1"))
    run(agent.client_agree(cid, 111))
    mcp.payments["pay-1"]["status"] = "succeeded"
    run(agent.tick())
    run(agent.cancel(cid))
    assert store.change(cid)["status"] == "paid"
    assert "отменить нельзя" in notify.last("staff")[1]


def test_cancel_stops_reminders(env):
    agent, store, mcp, notify = env
    agent.cfg.remind_seconds = 0
    cid = run(agent.on_doctor_text("SF-0042", "V070 7, V020 1"))
    run(agent.client_agree(cid, 111))
    run(agent.cancel(cid))
    n = len(notify.log)
    run(agent.tick())
    run(agent.tick())
    assert not [m for m in notify.log[n:] if "напоминаем" in m[1]]


def test_defer_button_after_payment_does_not_charge_twice(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0042", "V032 1, V031 1, V042 2, V070 7"))
    run(agent.admin_approve(cid))
    run(agent.client_text(111, "а резец можно потом?"))
    run(agent.client_agree(cid, 111))
    mcp.payments["pay-1"]["status"] = "succeeded"
    run(agent.tick())
    run(agent.doctor_defer(cid, "V031", True))
    run(agent.client_agree(cid, 111))
    assert mcp.calls == [("create_payment", "5130.00")]
    assert store.change(cid)["status"] == "paid"


@pytest.mark.parametrize("text", ["не согласен", "Нет, не согласна, дорого", "хорошо, подумаю",
                                  "да ну, это дорого", "оплачу позже"])
def test_client_refusal_is_not_consent(text):
    from app.agent import _intent_rules
    prices = PriceList.load(ROOT / "clinics" / "vet" / "price.csv")
    lines = [prices.line(c, 1) for c in ("V032", "V031", "V042", "V070")]
    assert _intent_rules(text, lines, prices)["intent"] != "agree"


def test_client_without_item_defers_it():
    from app.agent import _intent_rules
    prices = PriceList.load(ROOT / "clinics" / "vet" / "price.csv")
    lines = [prices.line(c, 1) for c in ("V032", "V031", "V042", "V070")]
    assert _intent_rules("давайте без синулокса", lines, prices) == {"intent": "defer", "codes": ["V070"]}


def test_mixed_message_asks_staff(env):
    agent, store, mcp, notify = env
    assert run(agent.on_doctor_text("SF-0042", "V070 7 добавили, V033 не делали")) is None
    assert "двумя" in notify.last("staff")[1] and mcp.calls == []


def test_collar_not_needed_is_refund_not_charge(env):
    agent, store, mcp, notify = env
    run(agent.on_doctor_text("SF-0043", "Воротник не нужен, свой принесли"))
    assert "Вернуть 600 ₽" in notify.last("admin")[2][0][0][0]


def test_nothing_left_to_refund(env):
    agent, store, mcp, notify = env
    mcp.refunds["old"] = {"id": "old", "status": "succeeded", "payment_id": "pre-43", "amount": {"value": "9500.00"}}
    cid = run(agent.on_doctor_text("SF-0043", "Тимофею ЭКГ не делали"))
    assert "вернуть нечего" in notify.last("admin")[1] and not notify.last("admin")[2]
    run(agent.admin_refund(cid))
    assert mcp.calls == []


def test_refund_limited_to_estimate(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0043", "ЭКГ не делали"))
    run(agent.admin_refund(cid))
    run(agent.on_doctor_text("SF-0043", "ЭКГ не делали"))   # повторно: уже вернули
    assert "нет в смете или уже вернули" in notify.last("staff")[1]
    run(agent.on_doctor_text("SF-0043", "V051 не делали"))  # стерилизации в смете нет
    assert mcp.calls == [("create_refund", "1300.00")]


def test_payment_error_lets_client_retry(env):
    agent, store, mcp, notify = env
    from app.pay.mcp import McpError
    real = mcp.create_payment

    async def broken(*a, **k):
        raise McpError("сеть")
    mcp.create_payment = broken
    cid = run(agent.on_doctor_text("SF-0042", "V070 7, V020 1"))
    run(agent.client_agree(cid, 111))
    assert store.change(cid)["status"] == "sent"
    mcp.create_payment = real
    run(agent.client_agree(cid, 111))
    assert mcp.calls == [("create_payment", "880.00")]


def test_canceled_payment_gives_new_button(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0042", "V070 7, V020 1"))
    run(agent.client_agree(cid, 111))
    mcp.payments["pay-1"]["status"] = "canceled"
    run(agent.tick())
    assert store.change(cid)["status"] == "sent"
    run(agent.client_agree(cid, 111))
    assert len(mcp.calls) == 2


def test_failed_poll_does_not_block_others(env):
    agent, store, mcp, notify = env
    store.add_payment({"id": "ghost", "status": "pending"}, "SF-0042", None, "prepay", 100)
    cid = run(agent.on_doctor_text("SF-0043", "Тимофею ЭКГ не делали, биохимию тоже, воротник не нужен"))
    run(agent.admin_refund(cid))
    mcp.refunds["ref-1"]["status"] = "succeeded"
    run(agent.tick())   # get_payment("ghost") падает KeyError, возврат всё равно проверен
    assert store.change(cid)["status"] == "refunded"


def test_paid_old_link_stops_reminders_for_new(env):
    agent, store, mcp, notify = env
    agent.cfg.remind_seconds = 0
    cid = run(agent.on_doctor_text("SF-0042", "V032 1, V031 1, V042 2, V070 7"))
    run(agent.admin_approve(cid))
    run(agent.client_text(111, "а резец можно потом?"))
    run(agent.client_agree(cid, 111))              # pay-1 на 5 130
    store.update_change(cid, status="disputed")    # врач ещё думает, клиент ждёт
    run(agent.doctor_defer(cid, "V031", True))
    run(agent.client_agree(cid, 111))              # pay-2 на 4 430, pay-1 заменена
    mcp.payments["pay-1"]["status"] = "succeeded"
    n = len(notify.log)
    run(agent.tick())
    run(agent.tick())
    assert not [m for m in notify.log[n:] if "напоминаем" in m[1]]
    assert "Отложено" not in notify.last("staff")[1]


def test_defer_offer_shows_real_amounts(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0042", "V031 2, V032 1"))
    run(agent.admin_approve(cid))
    run(agent.client_text(111, "резец потом"))
    run(agent.doctor_defer(cid, "V031", True))
    assert "вместо 1 400 ₽" in notify.last("client")[1]


def test_parts_quantity_goes_to_part():
    from app.parse import ParsedItem, Parsed
    cfg = load_clinic(ROOT / "clinics" / "auto" / "config.yaml")
    prices = PriceList.load(cfg.price_file)
    agent = Agent(cfg, prices, None, None, None)
    p = Parsed("increase", [ParsedItem("три свечи", "A040", 3, 0.8)])
    agent._add_bundles(p)
    assert [(i.code, i.qty) for i in p.items] == [("A040", 1), ("A041", 3)]


def test_llm_and_rules_disagree_on_qty_asks_doctor(env):
    agent, store, mcp, notify = env

    class Brain:
        async def parse_doctor(self, text, prices):
            from app.parse import Parsed, ParsedItem
            return Parsed("increase", [ParsedItem("синулокс", "V070", 12, 0.9)])

        async def explain_change(self, *a):
            return None
    agent.brain = Brain()
    parsed, mode = run(agent._parse("SF-0042", "синулокс 7 таблеток"))
    assert parsed.unsure and "количеств" in mode


def test_demo_reseed_resets_runs(tmp_path):
    from app.seed import seed
    cfg = load_clinic(ROOT / "clinics" / "vet" / "config.yaml")
    prices = PriceList.load(cfg.price_file)
    store = Store(tmp_path / "d.db")
    seed(store, prices, cfg.demo)
    store.add_payment({"id": "p1", "status": "succeeded"}, cfg.demo[0].id, None, "prepay", 100)
    seed(store, prices, cfg.demo)
    assert store.prepay(cfg.demo[0].id) is None and store.stats()["mcp_calls"] == 0


def test_numbers_check_catches_rubles_without_sign():
    from app.agent import numbers_ok
    prices = PriceList.load(ROOT / "clinics" / "vet" / "price.csv")
    lines = [prices.line("V042", 2)]
    assert not numbers_ok("Это стоит 1500 р.", lines)
    assert not numbers_ok("около 2 тыс. ₽", lines)
    assert numbers_ok("всего 1 600 ₽", lines)


@pytest.mark.parametrize("text,code,qty", [
    ("синулокс двадцать восемь таблеток", "V070", 28),
    ("наркоз ещё на сорок пять минут", "V042", 3),
    ("наркоз продлили на полтора часа", "V042", 6),
    ("удалили два моляра", "V032", 2),
    ("стационар двое суток", "V060", 2),
])
def test_numerals(text, code, qty):
    from app.parse import parse_rules
    prices = PriceList.load(ROOT / "clinics" / "vet" / "price.csv")
    p = parse_rules(text, prices)
    assert [(i.code, i.qty) for i in p.items] == [(code, qty)]


@pytest.mark.parametrize("text,kind", [
    ("V016 1, V011 1 не делали", "decrease"),
    ("ЭКГ и биохимию не делали", "decrease"),
    ("ЭКГ не делали. Синулокс семь таблеток на дом.", "mixed"),
    ("рентген не сделали", "decrease"),
    ("рентгена не будет", "decrease"),
    ("узи не проводили", "decrease"),
    ("наркоз не потребовался", "decrease"),
    ("обошлись без наркоза", "decrease"),
])
def test_sign_of_phrases(text, kind):
    from app.parse import parse_rules
    prices = PriceList.load(ROOT / "clinics" / "vet" / "price.csv")
    assert parse_rules(text, prices).kind == kind


@pytest.mark.parametrize("text,code,qty", [
    ("наркоз ещё пол часа", "V042", 2),
    ("наркоз продлили на два часа", "V042", 8),
    ("верхний 4 премоляр, сложное", "V032", 1),
])
def test_minutes_and_teeth(text, code, qty):
    from app.parse import parse_rules
    prices = PriceList.load(ROOT / "clinics" / "vet" / "price.csv")
    assert [(i.code, i.qty) for i in parse_rules(text, prices).items] == [(code, qty)]


def test_refund_timeout_finds_lost_refund_without_second_refund(env):
    from app.pay.mcp import McpMaybeDone
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0043", "ЭКГ не делали"))
    orig = mcp.create_refund

    async def lost(payment_id, amount, description, receipt=None):
        await orig(payment_id, amount, description, receipt)   # в ЮKassa возврат создан, ответ потерян
        raise McpMaybeDone("timeout")
    mcp.create_refund = lost
    run(agent.admin_refund(cid))
    assert len(mcp.refunds) == 1
    assert store.change(cid)["status"] == "refunding"          # нашёл возврат в get_refunds и взял его
    run(agent.admin_refund(cid))                               # повторное нажатие ничего не создаёт
    assert len(mcp.refunds) == 1


def test_refund_timeout_not_found_asks_admin(env):
    from app.pay.mcp import McpMaybeDone
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0043", "ЭКГ не делали"))

    async def lost(*a, **k):
        raise McpMaybeDone("timeout")
    mcp.create_refund = lost
    run(agent.admin_refund(cid))
    assert store.change(cid)["status"] == "needs_admin"
    assert "Проверьте в личном кабинете" in notify.last("admin")[1]


def test_payment_timeout_gives_no_retry_button(env):
    from app.pay.mcp import McpMaybeDone
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0042", "V070 7"))

    async def lost(*a, **k):
        raise McpMaybeDone("timeout")
    mcp.create_payment = lost
    run(agent.client_agree(cid, 111))
    assert notify.last("client")[2] is None                    # кнопки «Согласен» снова нет: платёж мог пройти
    assert f"cancel:{cid}" in str(notify.last("admin")[2])


def test_cancel_while_payment_is_created_sends_no_link(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0042", "V070 7"))
    orig = mcp.create_payment

    async def slow(*a, **k):
        store.update_change(cid, status="cancelled")           # администратор отменил, пока ЮKassa отвечала
        return await orig(*a, **k)
    mcp.create_payment = slow
    run(agent.client_agree(cid, 111))
    assert not any("checkout" in m[1] for m in notify.log if m[0] == "client")
    assert store.stats()["extra_sent"] == 0


def test_llm_and_rules_differ_in_codes_asks_doctor(env):
    agent, store, mcp, notify = env

    class Brain:
        async def parse_doctor(self, text, prices):
            from app.parse import Parsed, ParsedItem
            return Parsed("increase", [ParsedItem("удаление", "V031", 1, 0.9)])
    agent.brain = Brain()
    parsed, mode = run(agent._parse("SF-0042", "удалили моляр"))
    assert parsed.unsure


@pytest.mark.parametrize("text,intent", [
    ("да", "agree"),
    ("Да, согласен, присылайте ссылку", "agree"),
    ("давайте только синулокс", "question"),
    ("не согласен", "question"),
    ("да, но дорого", "question"),
])
def test_agree_is_strict(text, intent):
    from app.agent import _intent_rules
    prices = PriceList.load(ROOT / "clinics" / "vet" / "price.csv")
    lines = [prices.line(c, 1) for c in ("V032", "V070")]
    assert _intent_rules(text, lines, prices)["intent"] == intent


def test_double_defer_ok_sends_offer_once(env):
    agent, store, mcp, notify = env
    cid = run(agent.on_doctor_text("SF-0042", "V031 2, V032 1"))
    run(agent.admin_approve(cid))
    run(agent.client_text(111, "резец потом"))
    run(agent.doctor_defer(cid, "V031", True))
    n = len(notify.log)
    run(agent.doctor_defer(cid, "V031", True))
    assert len(notify.log) == n


def test_price_question_gets_table_from_code(env):
    agent, store, mcp, notify = env

    class Brain:
        async def client_intent(self, text, lines):
            return {"intent": "question", "codes": []}

        async def answer_question(self, text, pet, lines):
            return "Синулокс нужен, чтобы не было воспаления."

        async def parse_doctor(self, text, prices):
            return None

        async def explain_change(self, *a):
            return None
    agent.brain = Brain()
    cid = run(agent.on_doctor_text("SF-0042", "V070 7"))
    run(agent.client_text(111, "а сколько стоит синулокс?"))
    msg = notify.last("client")[1]
    assert "воспаления" in msg and "Цены по прайсу" in msg and "630 ₽" in msg


def test_reseed_unbinds_client(tmp_path):
    from app.seed import seed
    cfg = load_clinic(ROOT / "clinics" / "vet" / "config.yaml")
    prices = PriceList.load(cfg.price_file)
    store = Store(tmp_path / "u.db")
    seed(store, prices, cfg.demo)
    store.set_client_chat(cfg.demo[0].id, 555)
    seed(store, prices, cfg.demo)
    assert store.estimate(cfg.demo[0].id)["client_chat_id"] is None
