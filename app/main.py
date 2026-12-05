"""Запуск: python -m app.main"""
from __future__ import annotations

import asyncio
import os
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from app.agent import Agent
from app.bot import TgNotifier, build_router
from app.config import ROOT, load_clinic, load_secrets
from app.pay.mcp import YooKassaMcp
from app.pricing import PriceList
from app.store import Store


def print_event(est_id, step, tool, detail) -> None:
    tool = f" [{tool}]" if tool else ""
    print(f"  {est_id or '':8} {step}{tool} {detail if len(str(detail)) < 120 else str(detail)[:117] + '...'}", flush=True)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)

    secrets = load_secrets()
    cfg = load_clinic()
    prices = PriceList.load(cfg.price_file)
    store = Store(cfg.db_file)
    store.listeners.append(print_event)
    mcp = YooKassaMcp(secrets.mcp_url, secrets.mcp_token)
    bot = Bot(secrets.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    brain = None
    if secrets.gigachat_key:
        from app.llm import GigaBrain
        brain = GigaBrain(secrets.gigachat_key, model=os.getenv("GIGACHAT_MODEL", "GigaChat-2-Pro"), cfg=cfg)
    agent = Agent(cfg, prices, store, mcp, TgNotifier(bot, store, cfg), brain)

    dp = Dispatcher()
    speech = None
    if os.getenv("WHISPER_MODEL", "small") != "off":
        from app.speech import Transcriber
        speech = Transcriber(prices, hint=cfg.speech_hint)
        await speech.warm_up()  # модель грузится ~20 с, лучше до первого голосового
    dp.include_router(build_router(agent, store, speech))
    watcher = asyncio.create_task(agent.watch_forever())
    print(f"{cfg.name}: {len(prices.items)} позиций в прайсе, порог {cfg.auto_limit_rub} ₽, ИИ: {brain.model if brain else 'нет, правила'}, голос: {speech.model_name if speech else 'нет'}. Журнал агента:", flush=True)
    try:
        await dp.start_polling(bot)
    finally:
        watcher.cancel()
        await mcp.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
