"""Настройки: секреты из .env, параметры клиники из config.yaml."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Secrets:
    mcp_url: str
    mcp_token: str
    shop_id: str
    bot_token: str
    gigachat_key: str
    salutespeech_key: str


@dataclass
class ReceiptSettings:
    tax_system_code: int = 2       # 2: УСН доходы
    vat_code: int = 1              # 1: без НДС
    payment_subject: str = "service"
    payment_mode: str = "full_payment"


@dataclass
class ClinicConfig:
    name: str
    price_file: Path
    auto_limit_rub: int            # доплату до этой суммы агент отправляет без администратора
    staff_chat_ids: list[int] = field(default_factory=list)
    admin_chat_ids: list[int] = field(default_factory=list)
    reminders_max: int = 2
    poll_seconds: int = 5
    remind_seconds: int = 120      # через сколько напоминать о неоплаченной доплате
    receipt: ReceiptSettings = field(default_factory=ReceiptSettings)


def load_secrets() -> Secrets:
    load_dotenv(ROOT / ".env")
    return Secrets(
        mcp_url=os.getenv("YOOKASSA_MCP_URL", "https://mcp.yookassa.ru/hackathon"),
        mcp_token=os.environ["YOOKASSA_MCP_TOKEN"],
        shop_id=os.getenv("YOOKASSA_SHOP_ID", ""),
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        gigachat_key=os.getenv("GIGACHAT_AUTH_KEY", ""),
        salutespeech_key=os.getenv("SALUTESPEECH_AUTH_KEY", ""),
    )


def load_clinic(path: Path | None = None) -> ClinicConfig:
    path = Path(path or os.getenv("CLINIC_CONFIG") or ROOT / "clinics" / "vet" / "config.yaml")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    receipt = ReceiptSettings(**raw.pop("receipt", {}))
    raw["price_file"] = (path.parent / raw["price_file"]).resolve()
    return ClinicConfig(receipt=receipt, **raw)
