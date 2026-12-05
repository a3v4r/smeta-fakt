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
class StaffWords:
    """Как называть того, кто делает работу: врач, мастер. Нужны падежи для сообщений."""
    nom: str = "врач"
    dat: str = "врачу"
    gen: str = "врача"
    icon: str = "🩺"


@dataclass
class DemoEstimate:
    id: str
    client: str
    subject: str                  # питомец, автомобиль, устройство
    email: str
    codes: list[str]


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
    demo_mode: bool = True         # любой чат может стать персоналом через /staff; в работе false и списки chat_id
    receipt: ReceiptSettings = field(default_factory=ReceiptSettings)
    business_gen: str = "клиники"  # «клиенту ветклиники», «клиенту автосервиса»
    subject_title: str = "Питомец"  # что в смете: питомец, автомобиль
    staff: StaffWords = field(default_factory=StaffWords)
    speech_hint: str = ""          # пример диктовки для Whisper
    staff_example: str = ""        # пример сообщения персонала в меню /staff
    code_example: str = "V032 1"   # пример позиции кодом прайса
    parse_hints: str = ""          # особые правила разбора для GigaChat
    defer_extra_codes: list[str] = field(default_factory=list)  # что добавится, если работу отложить на отдельный визит
    defer_note: str = "Позже понадобится отдельный визит"      # текст к defer_extra_codes
    bundles: dict[str, list[str]] = field(default_factory=dict)  # работа → запчасти к ней: {"A040": ["A041*4"]}
    demo: list[DemoEstimate] = field(default_factory=list)
    db_file: Path = ROOT / "smeta.db"


def load_secrets() -> Secrets:
    load_dotenv(ROOT / ".env")
    token = os.getenv("YOOKASSA_MCP_TOKEN", "").strip()
    if not token:
        raise SystemExit("Заполните YOOKASSA_MCP_TOKEN в .env (шаблон: .env.example)")
    return Secrets(
        mcp_url=os.getenv("YOOKASSA_MCP_URL", "https://mcp.yookassa.ru/hackathon"),
        mcp_token=token,
        shop_id=os.getenv("YOOKASSA_SHOP_ID", ""),
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        gigachat_key=os.getenv("GIGACHAT_AUTH_KEY", ""),
        salutespeech_key=os.getenv("SALUTESPEECH_AUTH_KEY", ""),
    )


def load_clinic(path: Path | None = None) -> ClinicConfig:
    path = Path(path or os.getenv("CLINIC_CONFIG") or ROOT / "clinics" / "vet" / "config.yaml")
    if not path.is_absolute():
        path = ROOT / path
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    receipt = ReceiptSettings(**raw.pop("receipt", {}))
    staff = StaffWords(**raw.pop("staff", {}))
    demo = [DemoEstimate(**d) for d in raw.pop("demo", [])]
    raw["price_file"] = (path.parent / raw["price_file"]).resolve()
    if raw.get("db_file"):
        raw["db_file"] = (ROOT / raw["db_file"]).resolve()
    return ClinicConfig(receipt=receipt, staff=staff, demo=demo, **raw)
