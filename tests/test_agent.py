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
