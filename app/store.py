"""SQLite: сметы, изменения, платежи, возвраты и журнал решений агента."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.pricing import Line

SCHEMA = """
CREATE TABLE IF NOT EXISTS estimates (
    id TEXT PRIMARY KEY,            -- SF-0042
    client_name TEXT, pet TEXT, client_chat_id INTEGER, client_email TEXT,
    status TEXT DEFAULT 'open', created_at TEXT
);
CREATE TABLE IF NOT EXISTS estimate_items (
    estimate_id TEXT, code TEXT, name TEXT, qty INTEGER, price_kop INTEGER
);
CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    estimate_id TEXT, kind TEXT,    -- increase | decrease
    status TEXT,                    -- priced | needs_admin | sent | disputed | split_offered | paid | refunded | ...
    total_kop INTEGER, approved_kop INTEGER, approved_by TEXT,
    consent_at TEXT, consent_by INTEGER, source_text TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS change_items (
    change_id INTEGER, code TEXT, name TEXT, qty INTEGER, price_kop INTEGER,
    phrase TEXT, deferred INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY, estimate_id TEXT, change_id INTEGER, kind TEXT,  -- prepay | extra
    amount_kop INTEGER, status TEXT, url TEXT, payment_method_id TEXT,
    replaced INTEGER DEFAULT 0, reminders INTEGER DEFAULT 0, created_at TEXT
);
CREATE TABLE IF NOT EXISTS refunds (
    id TEXT PRIMARY KEY, estimate_id TEXT, payment_id TEXT, change_id INTEGER,
    amount_kop INTEGER, status TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY, staff INTEGER DEFAULT 0, mode TEXT DEFAULT 'client', current_est TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, estimate_id TEXT,
    step TEXT, tool TEXT, detail TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path | str) -> None:
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.listeners: list[Any] = []   # колбэки на новые события (журнал на экране)

    # Журнал

    def log(self, estimate_id: str | None, step: str, tool: str = "", detail: Any = "") -> None:
        if not isinstance(detail, str):
            detail = json.dumps(detail, ensure_ascii=False)
        self.db.execute(
            "INSERT INTO events(ts, estimate_id, step, tool, detail) VALUES (?,?,?,?,?)",
            (now(), estimate_id, step, tool, detail[:500]),
        )
        self.db.commit()
        for cb in self.listeners:
            try:
                cb(estimate_id, step, tool, detail)
            except Exception:  # журнал не должен ронять агента
                pass

    def events(self, limit: int = 30) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()[::-1]

    # Сметы

    def add_estimate(self, est_id: str, client_name: str, pet: str, client_chat_id: int | None,
                     client_email: str, lines: list[Line]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO estimates(id, client_name, pet, client_chat_id, client_email, status, created_at)"
            " VALUES (?,?,?,?,?, 'open', ?)",
            (est_id, client_name, pet, client_chat_id, client_email, now()),
        )
        self.db.execute("DELETE FROM estimate_items WHERE estimate_id=?", (est_id,))
        self.db.executemany(
            "INSERT INTO estimate_items(estimate_id, code, name, qty, price_kop) VALUES (?,?,?,?,?)",
            [(est_id, ln.code, ln.name, ln.qty, ln.price_kop) for ln in lines],
        )
        self.db.commit()

    def estimate(self, est_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM estimates WHERE id=?", (est_id,)).fetchone()

    def estimates(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM estimates ORDER BY created_at DESC").fetchall()

    def estimate_lines(self, est_id: str) -> list[Line]:
        rows = self.db.execute("SELECT * FROM estimate_items WHERE estimate_id=?", (est_id,)).fetchall()
        return [Line(r["code"], r["name"], r["qty"], r["price_kop"]) for r in rows]

    def set_client_chat(self, est_id: str, chat_id: int | None) -> None:
        self.db.execute("UPDATE estimates SET client_chat_id=? WHERE id=?", (chat_id, est_id))
        self.db.commit()

    def estimate_by_client(self, chat_id: int) -> sqlite3.Row | None:
        # у одного клиента может быть несколько смет: берём ту, где было последнее изменение
        return self.db.execute(
            "SELECT e.* FROM estimates e WHERE client_chat_id=? ORDER BY"
            " (SELECT MAX(id) FROM changes c WHERE c.estimate_id=e.id) DESC NULLS LAST, created_at DESC",
            (chat_id,),
        ).fetchone()

    # Изменения сметы

    def add_change(self, est_id: str, kind: str, lines: list[Line], phrases: list[str], source_text: str) -> int:
        cur = self.db.execute(
            "INSERT INTO changes(estimate_id, kind, status, total_kop, source_text, created_at)"
            " VALUES (?,?, 'priced', ?, ?, ?)",
            (est_id, kind, sum(ln.total_kop for ln in lines), source_text, now()),
        )
        cid = cur.lastrowid
        self.db.executemany(
            "INSERT INTO change_items(change_id, code, name, qty, price_kop, phrase) VALUES (?,?,?,?,?,?)",
            [(cid, ln.code, ln.name, ln.qty, ln.price_kop, ph) for ln, ph in zip(lines, phrases)],
        )
        self.db.commit()
        return cid

    def change(self, cid: int) -> sqlite3.Row:
        return self.db.execute("SELECT * FROM changes WHERE id=?", (cid,)).fetchone()

    def change_lines(self, cid: int, include_deferred: bool = False) -> list[Line]:
        q = "SELECT * FROM change_items WHERE change_id=?" + ("" if include_deferred else " AND deferred=0")
        rows = self.db.execute(q, (cid,)).fetchall()
        return [Line(r["code"], r["name"], r["qty"], r["price_kop"]) for r in rows]

    def deferred_lines(self, cid: int) -> list[Line]:
        rows = self.db.execute("SELECT * FROM change_items WHERE change_id=? AND deferred=1", (cid,)).fetchall()
        return [Line(r["code"], r["name"], r["qty"], r["price_kop"]) for r in rows]

    def set_deferred(self, cid: int, code: str, deferred: bool = True) -> None:
        self.db.execute("UPDATE change_items SET deferred=? WHERE change_id=? AND code=?", (int(deferred), cid, code))
        total_kop = sum(ln.total_kop for ln in self.change_lines(cid))
        self.db.execute("UPDATE changes SET total_kop=? WHERE id=?", (total_kop, cid))
        self.db.commit()

    def update_change(self, cid: int, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE changes SET {cols} WHERE id=?", (*fields.values(), cid))
        self.db.commit()

    def last_change(self, est_id: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM changes WHERE estimate_id=? ORDER BY id DESC", (est_id,)
        ).fetchone()

    def changes(self, est_id: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM changes WHERE estimate_id=? ORDER BY id", (est_id,)).fetchall()

    def open_change(self, est_id: str, statuses: tuple[str, ...]) -> sqlite3.Row | None:
        """Последнее изменение, которое ждёт ответа клиента (а не просто последнее по номеру)."""
        marks = ",".join("?" * len(statuses))
        return self.db.execute(
            f"SELECT * FROM changes WHERE estimate_id=? AND status IN ({marks}) ORDER BY id DESC",
            (est_id, *statuses),
        ).fetchone()

    def reset_estimate(self, est_id: str) -> None:
        """Для повторного демо: убрать изменения, платежи, возвраты и журнал сметы."""
        self.db.execute("DELETE FROM change_items WHERE change_id IN (SELECT id FROM changes WHERE estimate_id=?)", (est_id,))
        for table in ("changes", "payments", "refunds", "events"):
            self.db.execute(f"DELETE FROM {table} WHERE estimate_id=?", (est_id,))
        self.db.commit()

    # Платежи и возвраты

    def add_payment(self, p: dict, est_id: str, change_id: int | None, kind: str, amount_kop: int) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO payments(id, estimate_id, change_id, kind, amount_kop, status, url,"
            " payment_method_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (p["id"], est_id, change_id, kind, amount_kop, p.get("status"), p.get("confirmation_url"),
             p.get("payment_method_id"), now()),
        )
        self.db.commit()

    def payments(self, est_id: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM payments WHERE estimate_id=? ORDER BY created_at", (est_id,)).fetchall()

    def pending_payments(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM payments WHERE status IN ('pending','waiting_for_capture')").fetchall()

    def update_payment(self, pid: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE payments SET {cols} WHERE id=?", (*fields.values(), pid))
        self.db.commit()

    def prepay(self, est_id: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM payments WHERE estimate_id=? AND kind='prepay' AND status='succeeded'", (est_id,)
        ).fetchone()

    def add_refund(self, r: dict, est_id: str, change_id: int | None, amount_kop: int) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO refunds(id, estimate_id, payment_id, change_id, amount_kop, status, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (r["id"], est_id, r.get("payment_id"), change_id, amount_kop, r.get("status"), now()),
        )
        self.db.commit()

    def pending_refunds(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM refunds WHERE status='pending'").fetchall()

    def update_refund(self, rid: str, **fields: Any) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE refunds SET {cols} WHERE id=?", (*fields.values(), rid))
        self.db.commit()

    # Чаты: кто персонал, в каком режиме чат (врач или клиент), с какой сметой работает врач

    def chat(self, chat_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()

    def set_chat(self, chat_id: int, **fields: Any) -> None:
        self.db.execute("INSERT OR IGNORE INTO chats(chat_id) VALUES (?)", (chat_id,))
        if fields:
            cols = ", ".join(f"{k}=?" for k in fields)
            self.db.execute(f"UPDATE chats SET {cols} WHERE chat_id=?", (*fields.values(), chat_id))
        self.db.commit()

    def staff_chats(self) -> list[int]:
        return [r[0] for r in self.db.execute("SELECT chat_id FROM chats WHERE staff=1").fetchall()]

    def stats(self) -> dict[str, int]:
        q = lambda sql: self.db.execute(sql).fetchone()[0] or 0  # noqa: E731
        return {
            "extra_paid_kop": q("SELECT SUM(amount_kop) FROM payments WHERE kind='extra' AND status='succeeded'"),
            "extra_sent": q("SELECT COUNT(*) FROM payments WHERE kind='extra' AND replaced=0 AND status<>'canceled'"),
            "refunds_kop": q("SELECT SUM(amount_kop) FROM refunds WHERE status='succeeded'"),
            "refunds": q("SELECT COUNT(*) FROM refunds WHERE status='succeeded'"),
            "mcp_calls": q("SELECT COUNT(*) FROM events WHERE tool<>''"),
            "human_clicks": q("SELECT COUNT(*) FROM events WHERE step LIKE 'человек:%'"),
        }
