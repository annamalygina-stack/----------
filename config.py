"""Настройки бота: всё, что читается из .env."""
from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(
            f"В файле .env не задана переменная {name}. "
            "Откройте .env и пропишите её."
        )
    return value


BOT_TOKEN: str = _require("BOT_TOKEN")

ADMIN_IDS: set[int] = {
    int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x
}

TIMEZONE_NAME: str = os.getenv("TIMEZONE", "Europe/Moscow")
TIMEZONE: ZoneInfo = ZoneInfo(TIMEZONE_NAME)

REMIND_BEFORE_MINUTES: int = int(os.getenv("REMIND_BEFORE_MINUTES", "30"))

_digest_raw = os.getenv("DAILY_DIGEST_TIME", "08:00")
DAILY_DIGEST_HOUR, DAILY_DIGEST_MINUTE = (int(p) for p in _digest_raw.split(":"))

DB_PATH: Path = BASE_DIR / "bot.db"
