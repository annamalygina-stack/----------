"""Точка входа. Запускает планировщик и polling-цикл Telegram."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

import db
import scheduler as sched
from config import ADMIN_IDS, BOT_TOKEN
from handlers import router


async def _seed_admins() -> None:
    """Гарантируем, что админы из .env есть в subscribers и сразу одобрены.

    Реальное имя/username придёт при первом /start от них; этот
    seed не затирает уже записанные значения (см. COALESCE в upsert).
    """
    for admin_id in ADMIN_IDS:
        existing = db.get_subscriber(admin_id)
        db.upsert_subscriber(
            chat_id=admin_id,
            full_name=existing.full_name if existing else "(admin)",
            username=existing.username if existing else None,
            is_admin=True,
            approved=True,
        )


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    db.init_db()
    await _seed_admins()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=None),
    )
    dp = Dispatcher()

    scheduler = sched.create_scheduler()
    sched.schedule_all_events(scheduler, bot)
    sched.schedule_daily_digest(scheduler, bot)
    scheduler.start()

    # Прокидываем bot и scheduler внутрь хендлеров — aiogram сам подставит
    # их в функции по именам параметров.
    dp.workflow_data.update(bot=bot, scheduler=scheduler)
    dp.include_router(router)

    me = await bot.get_me()
    logging.info("Бот @%s запущен. Жду команды в Telegram…", me.username)

    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Остановлено вручную.")
