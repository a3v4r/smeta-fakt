"""Демо-сметы из config.yaml бизнеса. Предоплату клиент оплачивает по ссылке из бота.
Повторный запуск сбрасывает демо-сметы: старые изменения, платежи и возвраты из базы убираются.

Запуск: python -m app.seed
"""
from __future__ import annotations

from app.config import DemoEstimate
from app.pricing import PriceList, code_qty
from app.store import Store


def seed(store: Store, prices: PriceList, demo: list[DemoEstimate]) -> list[str]:
    ids = []
    for d in demo:
        old = store.estimate(d.id)
        chat = old["client_chat_id"] if old else None
        store.reset_estimate(d.id)   # повторный /demo начинает прогон заново: без старых доплат, возвратов и журнала
        store.add_estimate(d.id, d.client, d.subject, chat, d.email, [prices.line(*code_qty(c)) for c in d.codes])
        store.log(d.id, "смета создана", detail=f"{d.subject}, {len(d.codes)} позиций")
        ids.append(d.id)
    return ids


if __name__ == "__main__":
    from app.config import load_clinic

    cfg = load_clinic()
    print(seed(Store(cfg.db_file), PriceList.load(cfg.price_file), cfg.demo))
