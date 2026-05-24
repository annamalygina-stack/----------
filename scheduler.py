"""Планировщик напоминаний на APScheduler.

Что делает:
- На старте загружает из БД все события и регистрирует напоминания за 30 мин.
- При добавлении/изменении события — перерегистрирует задачу.
- При удалении — снимает задачу.
- Раз в день в DAILY_DIGEST_TIME шлёт всем подписчикам сводку «на сегодня».
"""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from aiogram import Bot
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

import db
from config import (
    DAILY_DIGEST_HOUR,
    DAILY_DIGEST_MINUTE,
    REMIND_BEFORE_MINUTES,
    TIMEZONE,
)

log = logging.getLogger(__name__)

_DAILY_DIGEST_JOB_ID = "daily_digest"


def _reminder_job_id(event_id: int) -> str:
    return f"event:{event_id}:remind"


def create_scheduler() -> AsyncIOScheduler:
    return AsyncIOScheduler(timezone=TIMEZONE)


# ---------- форматирование сообщений ----------

def _format_event_line(event: db.Event) -> str:
    parts = [f"{event.event_time} — {event.title}"]
    if event.location:
        parts.append(f"({event.location})")
    return " ".join(parts)


def _format_reminder(event: db.Event) -> str:
    place = f" в «{event.location}»" if event.location else ""
    return (
        f"⏰ Через {REMIND_BEFORE_MINUTES} минут:\n"
        f"👤 {event.child_name} — {event.title}{place}\n"
        f"🕒 в {event.event_time}"
    )


def _format_change(event: db.Event, action: str) -> str:
    """action: 'добавлено', 'изменено', 'удалено'."""
    when = _human_when(event)
    place = f", место: {event.location}" if event.location else ""
    return (
        f"✏️ Расписание {action}:\n"
        f"👤 {event.child_name} — {event.title}\n"
        f"🕒 {when}{place}"
    )


def _human_when(event: db.Event) -> str:
    if event.kind == "weekly":
        wd = db.WEEKDAY_NAMES_RU[event.weekday] if event.weekday is not None else "?"
        return f"каждый(ую) {wd}, {event.event_time}"
    return f"{event.event_date}, {event.event_time}"


# ---------- задачи, которые крутит планировщик ----------

async def send_reminder(bot: Bot, event_id: int) -> None:
    event = db.get_event(event_id)
    if not event:
        return
    text = _format_reminder(event)
    await _broadcast(bot, text)


async def send_daily_digest(bot: Bot) -> None:
    today = datetime.now(TIMEZONE).date()
    is_weekday = today.weekday() < 5  # пн-пт
    events = db.events_for_date(today)

    if not events and not is_weekday:
        return

    weekday_name = db.WEEKDAY_NAMES_RU[today.weekday()]
    lines = [
        f"🌅 Доброе утро! Расписание на сегодня "
        f"({weekday_name}, {today.strftime('%d.%m.%Y')}):"
    ]

    if is_weekday:
        lines.append("")
        lines.append("🏫 В школу к 08:30")

    by_child: dict[str, list[db.Event]] = {}
    for e in events:
        by_child.setdefault(e.child_name, []).append(e)

    for name, items in by_child.items():
        lines.append("")
        lines.append(f"👤 {name}")
        for ev in items:
            lines.append(f"• {_format_event_line(ev)}")

    await _broadcast(bot, "\n".join(lines))


async def announce_event_change(bot: Bot, event: db.Event, action: str) -> None:
    await _broadcast(bot, _format_change(event, action))


async def _broadcast(bot: Bot, text: str) -> None:
    for chat_id in db.approved_subscriber_chat_ids():
        try:
            await bot.send_message(chat_id, text)
        except Exception as exc:
            log.warning("Не удалось отправить %s: %s", chat_id, exc)


async def notify_admins(bot: Bot, text: str, reply_markup=None) -> None:
    """Шлёт сообщение только админам (одобрение/отклонение заявок и т.п.)."""
    for sub in db.list_subscribers():
        if sub.is_admin:
            try:
                await bot.send_message(sub.chat_id, text, reply_markup=reply_markup)
            except Exception as exc:
                log.warning("Не удалось уведомить админа %s: %s", sub.chat_id, exc)


# ---------- регистрация / снятие напоминаний ----------

def _reminder_time(event_time_str: str) -> time:
    """Время события минус 30 минут, как объект time."""
    h, m = (int(p) for p in event_time_str.split(":"))
    dt = datetime(2000, 1, 1, h, m) - timedelta(minutes=REMIND_BEFORE_MINUTES)
    return dt.time()


def schedule_event(scheduler: AsyncIOScheduler, bot: Bot, event: db.Event) -> None:
    job_id = _reminder_job_id(event.id)
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)

    remind_t = _reminder_time(event.event_time)

    if event.kind == "weekly":
        trigger = CronTrigger(
            day_of_week=event.weekday,
            hour=remind_t.hour,
            minute=remind_t.minute,
            timezone=TIMEZONE,
        )
    else:
        y, mo, d = (int(p) for p in event.event_date.split("-"))
        run_at = datetime(y, mo, d, remind_t.hour, remind_t.minute, tzinfo=TIMEZONE)
        if run_at <= datetime.now(TIMEZONE):
            return  # дата уже прошла — не планируем
        trigger = DateTrigger(run_date=run_at, timezone=TIMEZONE)

    scheduler.add_job(
        send_reminder,
        trigger=trigger,
        id=job_id,
        replace_existing=True,
        kwargs={"bot": bot, "event_id": event.id},
    )
    log.info("Запланировано напоминание для события #%s (%s)", event.id, event.title)


def unschedule_event(scheduler: AsyncIOScheduler, event_id: int) -> None:
    job_id = _reminder_job_id(event_id)
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)


def schedule_all_events(scheduler: AsyncIOScheduler, bot: Bot) -> None:
    count = 0
    for event in db.all_future_events():
        schedule_event(scheduler, bot, event)
        count += 1
    log.info("Загружено напоминаний из базы: %s", count)


def schedule_daily_digest(scheduler: AsyncIOScheduler, bot: Bot) -> None:
    trigger = CronTrigger(
        hour=DAILY_DIGEST_HOUR,
        minute=DAILY_DIGEST_MINUTE,
        timezone=TIMEZONE,
    )
    scheduler.add_job(
        send_daily_digest,
        trigger=trigger,
        id=_DAILY_DIGEST_JOB_ID,
        replace_existing=True,
        kwargs={"bot": bot},
    )
    log.info(
        "Ежедневная сводка запланирована на %02d:%02d (%s)",
        DAILY_DIGEST_HOUR, DAILY_DIGEST_MINUTE, TIMEZONE,
    )
