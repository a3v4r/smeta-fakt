"""Демо-сметы SF-0042 (Рич) и SF-0043 (Тимофей). Предоплату клиент оплачивает по ссылке из бота.

Запуск: python -m app.seed
"""
from __future__ import annotations

from app.pricing import PriceList
from app.store import Store

DEMO = [
    ("SF-0042", "Анна", "Рич", "demo-anna@example.com", ["V040", "V022", "V041", "V030", "V033", "V073"]),
    ("SF-0043", "Олег", "Тимофей", "demo-oleg@example.com", ["V010", "V011", "V016", "V050", "V062"]),
]


def seed(store: Store, prices: PriceList) -> list[str]:
    ids = []
    for est_id, name, pet, email, codes in DEMO:
        old = store.estimate(est_id)
        chat = old["client_chat_id"] if old else None
        store.add_estimate(est_id, name, pet, chat, email, [prices.line(c, 1) for c in codes])
        store.log(est_id, "смета создана", detail=f"{pet}, {len(codes)} позиций")
        ids.append(est_id)
    return ids


if __name__ == "__main__":
    from app.config import ROOT, load_clinic

    cfg = load_clinic()
    print(seed(Store(ROOT / "smeta.db"), PriceList.load(cfg.price_file)))
