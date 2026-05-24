"""Работа с базой данных SQLite.

База хранит:
- children: список детей (Саша, Майя, ...)
- subscribers: чаты, которым шлём напоминания (и кто из них админ)
- events: события расписания (weekly = повторяется каждую неделю;
                              onetime = разовое в конкретную дату).
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import date as date_type
from typing import Iterable

from config import DB_PATH

WEEKDAY_NAMES_RU = [
    "понедельник", "вторник", "среда", "четверг",
    "пятница", "суббота", "воскресенье",
]
WEEKDAY_NAMES_RU_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


@dataclass
class Child:
    id: int
    name: str


@dataclass
class Subscriber:
    chat_id: int
    full_name: str
    username: str | None
    is_admin: bool
    approved: bool


@dataclass
class Event:
    id: int
    child_id: int
    child_name: str
    title: str
    location: str | None
    kind: str  # 'weekly' | 'onetime'
    weekday: int | None  # 0=Mon..6=Sun
    event_date: str | None  # 'YYYY-MM-DD'
    event_time: str  # 'HH:MM'


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS children (
                id   INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT    NOT NULL UNIQUE
            );

            CREATE TABLE IF NOT EXISTS subscribers (
                chat_id      INTEGER PRIMARY KEY,
                full_name    TEXT,
                username     TEXT,
                is_admin     INTEGER NOT NULL DEFAULT 0,
                approved     INTEGER NOT NULL DEFAULT 0,
                subscribed_at TEXT   NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                child_id    INTEGER NOT NULL
                            REFERENCES children(id) ON DELETE CASCADE,
                title       TEXT    NOT NULL,
                location    TEXT,
                kind        TEXT    NOT NULL CHECK (kind IN ('weekly','onetime')),
                weekday     INTEGER,
                event_date  TEXT,
                event_time  TEXT    NOT NULL,
                created_by  INTEGER,
                created_at  TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_events_child   ON events(child_id);
            CREATE INDEX IF NOT EXISTS idx_events_weekday ON events(weekday);
            CREATE INDEX IF NOT EXISTS idx_events_date    ON events(event_date);
            """
        )
        # Миграция: если 'approved' нет в старой БД — добавим и
        # одобрим всех уже существующих подписчиков (они подписались до того,
        # как мы ввели контроль доступа).
        cols = {r["name"] for r in conn.execute(
            "PRAGMA table_info(subscribers)"
        ).fetchall()}
        if "approved" not in cols:
            conn.execute(
                "ALTER TABLE subscribers ADD COLUMN approved "
                "INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute("UPDATE subscribers SET approved = 1")


# ---------- children ----------

def add_child(name: str) -> int:
    with _connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO children(name) VALUES (?)", (name.strip(),)
        )
        if cur.lastrowid:
            return cur.lastrowid
        row = conn.execute(
            "SELECT id FROM children WHERE name = ?", (name.strip(),)
        ).fetchone()
        return row["id"]


def list_children() -> list[Child]:
    with _connect() as conn:
        rows = conn.execute("SELECT id, name FROM children ORDER BY name").fetchall()
        return [Child(**dict(r)) for r in rows]


def get_child(child_id: int) -> Child | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, name FROM children WHERE id = ?", (child_id,)
        ).fetchone()
        return Child(**dict(row)) if row else None


def delete_child(child_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM children WHERE id = ?", (child_id,))


# ---------- subscribers ----------

def upsert_subscriber(
    chat_id: int,
    full_name: str | None,
    username: str | None,
    is_admin: bool,
    approved: bool | None = None,
) -> None:
    """Создаёт или обновляет подписчика.

    - full_name/username обновляются только если переданы непустые значения
      (чтобы placeholder вроде '(admin)' не перезаписывал реальное имя).
    - is_admin никогда не «понижается»: max(старый, новый).
    - approved=None — не трогаем поле; True/False — выставляем.
    """
    appr_val = None if approved is None else (1 if approved else 0)
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO subscribers(chat_id, full_name, username, is_admin, approved)
            VALUES (?, ?, ?, ?, COALESCE(?, 0))
            ON CONFLICT(chat_id) DO UPDATE SET
                full_name = COALESCE(NULLIF(excluded.full_name, ''),
                                     subscribers.full_name),
                username  = COALESCE(NULLIF(excluded.username,  ''),
                                     subscribers.username),
                is_admin  = MAX(subscribers.is_admin, excluded.is_admin),
                approved  = COALESCE(?, subscribers.approved)
            """,
            (
                chat_id, full_name, username,
                1 if is_admin else 0,
                appr_val, appr_val,
            ),
        )


def remove_subscriber(chat_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM subscribers WHERE chat_id = ?", (chat_id,))


def _row_to_subscriber(r: sqlite3.Row) -> Subscriber:
    return Subscriber(
        chat_id=r["chat_id"],
        full_name=r["full_name"],
        username=r["username"],
        is_admin=bool(r["is_admin"]),
        approved=bool(r["approved"]),
    )


def list_subscribers() -> list[Subscriber]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT chat_id, full_name, username, is_admin, approved "
            "FROM subscribers "
            "ORDER BY is_admin DESC, approved DESC, full_name"
        ).fetchall()
        return [_row_to_subscriber(r) for r in rows]


def list_pending_subscribers() -> list[Subscriber]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT chat_id, full_name, username, is_admin, approved "
            "FROM subscribers WHERE approved = 0 "
            "ORDER BY subscribed_at"
        ).fetchall()
        return [_row_to_subscriber(r) for r in rows]


def get_subscriber(chat_id: int) -> Subscriber | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT chat_id, full_name, username, is_admin, approved "
            "FROM subscribers WHERE chat_id = ?",
            (chat_id,),
        ).fetchone()
        return _row_to_subscriber(row) if row else None


def approved_subscriber_chat_ids() -> list[int]:
    """Только одобренные — им рассылаем напоминания и сводки."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT chat_id FROM subscribers WHERE approved = 1"
        ).fetchall()
        return [r["chat_id"] for r in rows]


def set_approved(chat_id: int, approved: bool) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE subscribers SET approved = ? WHERE chat_id = ?",
            (1 if approved else 0, chat_id),
        )


def is_approved(chat_id: int) -> bool:
    with _connect() as conn:
        row = conn.execute(
            "SELECT approved FROM subscribers WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return bool(row and row["approved"])


def set_admin(chat_id: int, is_admin: bool) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE subscribers SET is_admin = ? WHERE chat_id = ?",
            (1 if is_admin else 0, chat_id),
        )


def is_admin(chat_id: int) -> bool:
    with _connect() as conn:
        row = conn.execute(
            "SELECT is_admin FROM subscribers WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return bool(row and row["is_admin"])


# ---------- events ----------

def _row_to_event(row: sqlite3.Row) -> Event:
    return Event(
        id=row["id"],
        child_id=row["child_id"],
        child_name=row["child_name"],
        title=row["title"],
        location=row["location"],
        kind=row["kind"],
        weekday=row["weekday"],
        event_date=row["event_date"],
        event_time=row["event_time"],
    )


_SELECT_EVENT = """
SELECT e.id, e.child_id, c.name AS child_name, e.title, e.location,
       e.kind, e.weekday, e.event_date, e.event_time
FROM events e
JOIN children c ON c.id = e.child_id
"""


def add_event(
    *,
    child_id: int,
    title: str,
    location: str | None,
    kind: str,
    weekday: int | None,
    event_date: str | None,
    event_time: str,
    created_by: int,
) -> int:
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO events(child_id, title, location, kind, weekday,
                               event_date, event_time, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                child_id, title.strip(),
                (location.strip() if location else None),
                kind, weekday, event_date, event_time, created_by,
            ),
        )
        return cur.lastrowid


def update_event(event_id: int, **fields) -> None:
    if not fields:
        return
    allowed = {
        "child_id", "title", "location", "kind",
        "weekday", "event_date", "event_time",
    }
    pairs = [(k, v) for k, v in fields.items() if k in allowed]
    if not pairs:
        return
    set_clause = ", ".join(f"{k} = ?" for k, _ in pairs)
    values = [v for _, v in pairs] + [event_id]
    with _connect() as conn:
        conn.execute(f"UPDATE events SET {set_clause} WHERE id = ?", values)


def delete_event(event_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM events WHERE id = ?", (event_id,))


def get_event(event_id: int) -> Event | None:
    with _connect() as conn:
        row = conn.execute(_SELECT_EVENT + " WHERE e.id = ?", (event_id,)).fetchone()
        return _row_to_event(row) if row else None


def list_events(child_id: int | None = None) -> list[Event]:
    sql = _SELECT_EVENT
    params: tuple = ()
    if child_id is not None:
        sql += " WHERE e.child_id = ?"
        params = (child_id,)
    sql += (
        " ORDER BY e.kind, "
        "CASE WHEN e.weekday IS NULL THEN 99 ELSE e.weekday END, "
        "e.event_date, e.event_time"
    )
    with _connect() as conn:
        rows = conn.execute(sql, params).fetchall()
        return [_row_to_event(r) for r in rows]


def events_for_date(d: date_type) -> list[Event]:
    """Все события на конкретную дату: разовые на этот день + еженедельные на этот день недели."""
    weekday = d.weekday()
    iso = d.isoformat()
    with _connect() as conn:
        rows = conn.execute(
            _SELECT_EVENT
            + " WHERE (e.kind = 'weekly' AND e.weekday = ?)"
            + "    OR (e.kind = 'onetime' AND e.event_date = ?)"
            + " ORDER BY e.event_time",
            (weekday, iso),
        ).fetchall()
        return [_row_to_event(r) for r in rows]


def all_future_events() -> Iterable[Event]:
    """События, для которых имеет смысл планировать напоминания.

    Для weekly возвращаем все (они повторяются вечно).
    Для onetime — только те, у которых дата >= сегодня.
    """
    today = date_type.today().isoformat()
    with _connect() as conn:
        rows = conn.execute(
            _SELECT_EVENT
            + " WHERE e.kind = 'weekly' OR (e.kind = 'onetime' AND e.event_date >= ?)",
            (today,),
        ).fetchall()
        return [_row_to_event(r) for r in rows]
