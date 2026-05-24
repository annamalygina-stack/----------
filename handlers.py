"""Обработчики команд Telegram.

Сценарии пользователя (всё через Router из aiogram 3):
- /start, /help, /myid      — для всех
- /schedule, /today          — для всех подписчиков
- /add, /edit, /delete       — только для админов (FSM-диалоги)
- /children, /admins         — только для админов
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler

import db
import scheduler as sched
from config import ADMIN_IDS, TIMEZONE

log = logging.getLogger(__name__)
router = Router()

# Эти объекты прокидываются из bot.py через middleware-словарь
# (см. dispatcher.workflow_data в bot.py).
# В handlers они доступны как параметры функций — aiogram сам подставит.


# ============================================================
# Утилиты доступа
# ============================================================

def _user_is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS or db.is_admin(user_id)


async def _require_admin(message: Message) -> bool:
    if not _user_is_admin(message.from_user.id):
        await message.answer("⛔ Эта команда только для админов.")
        return False
    return True


# ============================================================
# /start, /help, /myid
# ============================================================

def _approval_keyboard(chat_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Одобрить",
                                 callback_data=f"appr:yes:{chat_id}"),
            InlineKeyboardButton(text="❌ Отклонить",
                                 callback_data=f"appr:no:{chat_id}"),
        ],
    ])


@router.message(CommandStart())
async def cmd_start(message: Message, bot: Bot) -> None:
    user = message.from_user
    is_admin_user = user.id in ADMIN_IDS
    existing = db.get_subscriber(message.chat.id)
    was_approved = bool(existing and existing.approved)

    if is_admin_user or was_approved:
        db.upsert_subscriber(
            chat_id=message.chat.id,
            full_name=user.full_name,
            username=user.username,
            is_admin=is_admin_user,
            approved=True,
        )
        greeting = (
            f"Привет, {user.first_name}! 👋\n\n"
            "Я — семейный бот-напоминалка. Буду присылать:\n"
            "• утреннюю сводку с расписанием на день,\n"
            "• напоминания за 30 минут до каждой тренировки/кружка.\n\n"
            "📋 Полезные команды:\n"
            "/today — расписание на сегодня\n"
            "/schedule — полное расписание\n"
            "/help — список всех команд\n"
            "/myid — узнать свой Telegram ID"
        )
        if is_admin_user:
            greeting += (
                "\n\n🛡 Вы зарегистрированы как админ. "
                "Вам доступны: /add, /edit, /delete, /children, "
                "/admins, /pending, /invite, /kick."
            )
        await message.answer(greeting)
        return

    db.upsert_subscriber(
        chat_id=message.chat.id,
        full_name=user.full_name,
        username=user.username,
        is_admin=False,
        approved=False,
    )

    if existing and not existing.approved:
        await message.answer(
            "🕒 Ваша заявка ещё рассматривается. "
            "Дождитесь одобрения от админа."
        )
        return

    await message.answer(
        f"Здравствуйте, {user.first_name}!\n\n"
        "🕒 Я отправил заявку на подписку. "
        "Когда админ её одобрит — вы начнёте получать напоминания. "
        "А пока, пожалуйста, подождите."
    )

    uname = f" (@{user.username})" if user.username else ""
    notif = (
        "📥 *Новая заявка на подписку:*\n"
        f"👤 {user.full_name}{uname}\n"
        f"🆔 chat_id: `{message.chat.id}`"
    )
    for sub in db.list_subscribers():
        if not sub.is_admin:
            continue
        try:
            await bot.send_message(
                sub.chat_id,
                notif,
                parse_mode="Markdown",
                reply_markup=_approval_keyboard(message.chat.id),
            )
        except Exception as exc:
            log.warning("Не уведомил админа %s: %s", sub.chat_id, exc)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    text = (
        "📋 *Команды*\n\n"
        "*Для всех:*\n"
        "/start — подать заявку на подписку\n"
        "/today — расписание на сегодня\n"
        "/schedule — полное расписание (можно выбрать ребёнка)\n"
        "/myid — узнать свой Telegram ID\n"
        "/stop — отписаться от напоминаний\n\n"
        "*Для админов:*\n"
        "/add — добавить событие\n"
        "/edit — изменить событие\n"
        "/delete — удалить событие\n"
        "/children — список детей (добавить/удалить)\n"
        "/admins — список подписчиков и админов\n"
        "/pending — заявки, ожидающие одобрения\n"
        "/invite `<chat_id>` — заранее одобрить кого-то\n"
        "/kick `<chat_id>` — отписать подписчика\n"
        "/promote `<chat_id>` — сделать админом\n"
        "/demote `<chat_id>` — снять права админа"
    )
    await message.answer(text, parse_mode="Markdown")


@router.message(Command("myid"))
async def cmd_myid(message: Message) -> None:
    await message.answer(
        f"Ваш Telegram ID: `{message.from_user.id}`\n"
        f"Chat ID: `{message.chat.id}`",
        parse_mode="Markdown",
    )


@router.message(Command("stop"))
async def cmd_stop(message: Message) -> None:
    db.remove_subscriber(message.chat.id)
    await message.answer(
        "Вы отписались от напоминаний. Когда захотите вернуться — /start."
    )


# ============================================================
# /schedule, /today  — просмотр
# ============================================================

def _format_event_for_list(event: db.Event) -> str:
    place = f" — {event.location}" if event.location else ""
    if event.kind == "weekly":
        wd = db.WEEKDAY_NAMES_RU_SHORT[event.weekday]
        return f"#{event.id} • {wd} {event.event_time} • {event.title}{place}"
    return f"#{event.id} • {event.event_date} {event.event_time} • {event.title}{place}"


def _children_keyboard(prefix: str, include_all: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for c in db.list_children():
        rows.append([InlineKeyboardButton(text=c.name, callback_data=f"{prefix}:{c.id}")])
    if include_all:
        rows.append([InlineKeyboardButton(text="Все дети", callback_data=f"{prefix}:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("today"))
async def cmd_today(message: Message) -> None:
    today = datetime.now(TIMEZONE).date()
    events = db.events_for_date(today)
    if not events:
        await message.answer("На сегодня в расписании пусто 🙂")
        return
    wd = db.WEEKDAY_NAMES_RU[today.weekday()]
    lines = [f"📅 Сегодня ({wd}, {today.strftime('%d.%m.%Y')}):", ""]
    by_child: dict[str, list[db.Event]] = {}
    for e in events:
        by_child.setdefault(e.child_name, []).append(e)
    for name, items in by_child.items():
        lines.append(f"👤 {name}")
        for ev in items:
            place = f" ({ev.location})" if ev.location else ""
            lines.append(f"• {ev.event_time} — {ev.title}{place}")
        lines.append("")
    await message.answer("\n".join(lines).strip())


@router.message(Command("schedule"))
async def cmd_schedule(message: Message) -> None:
    children = db.list_children()
    if not children:
        await message.answer(
            "В базе пока нет ни одного ребёнка. "
            "Админ может добавить: /children"
        )
        return
    await message.answer(
        "Чьё расписание показать?",
        reply_markup=_children_keyboard("show", include_all=True),
    )


@router.callback_query(F.data.startswith("show:"))
async def cb_show_schedule(cb: CallbackQuery) -> None:
    child_id = int(cb.data.split(":")[1])
    if child_id == 0:
        events = db.list_events(None)
        title = "📅 Полное расписание"
    else:
        child = db.get_child(child_id)
        if not child:
            await cb.answer("Ребёнок не найден", show_alert=True)
            return
        events = db.list_events(child_id)
        title = f"📅 Расписание — {child.name}"

    if not events:
        await cb.message.edit_text(title + "\n\n(пусто)")
        await cb.answer()
        return

    lines = [title, ""]
    weekly = [e for e in events if e.kind == "weekly"]
    onetime = [e for e in events if e.kind == "onetime"]

    if weekly:
        lines.append("*Еженедельно:*")
        weekly.sort(key=lambda e: (e.weekday or 0, e.event_time))
        for e in weekly:
            lines.append(_format_event_for_list(e))
        lines.append("")
    if onetime:
        lines.append("*Разовые:*")
        for e in onetime:
            lines.append(_format_event_for_list(e))

    await cb.message.edit_text("\n".join(lines), parse_mode="Markdown")
    await cb.answer()


# ============================================================
# /add  — добавление события (FSM-диалог)
# ============================================================

class AddEventStates(StatesGroup):
    child = State()
    title = State()
    kind = State()
    weekday = State()
    date_ = State()
    time_ = State()
    location = State()
    confirm = State()


def _kind_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔁 Каждую неделю", callback_data="kind:weekly")],
        [InlineKeyboardButton(text="📆 Один раз (дата)", callback_data="kind:onetime")],
    ])


def _weekday_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for idx, name in enumerate(db.WEEKDAY_NAMES_RU):
        rows.append([InlineKeyboardButton(text=name.capitalize(),
                                          callback_data=f"wd:{idx}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Сохранить", callback_data="confirm:yes"),
         InlineKeyboardButton(text="❌ Отмена", callback_data="confirm:no")],
    ])


def _summary(data: dict) -> str:
    when = (
        f"каждую неделю, {db.WEEKDAY_NAMES_RU[data['weekday']]}, {data['time_']}"
        if data["kind"] == "weekly"
        else f"{data['date_']} в {data['time_']}"
    )
    place = f"\nМесто: {data['location']}" if data.get("location") else ""
    return (
        "Проверьте, всё ли верно:\n\n"
        f"Ребёнок: {data['child_name']}\n"
        f"Событие: {data['title']}\n"
        f"Когда: {when}"
        f"{place}"
    )


@router.message(Command("add"))
async def cmd_add(message: Message, state: FSMContext) -> None:
    if not await _require_admin(message):
        return
    children = db.list_children()
    if not children:
        await message.answer(
            "Сначала добавьте хотя бы одного ребёнка через /children."
        )
        return
    await state.clear()
    await state.set_state(AddEventStates.child)
    await message.answer(
        "Шаг 1/6. Выберите ребёнка:",
        reply_markup=_children_keyboard("add_child"),
    )


@router.callback_query(AddEventStates.child, F.data.startswith("add_child:"))
async def add_pick_child(cb: CallbackQuery, state: FSMContext) -> None:
    child_id = int(cb.data.split(":")[1])
    child = db.get_child(child_id)
    if not child:
        await cb.answer("Ребёнок не найден", show_alert=True)
        return
    await state.update_data(child_id=child.id, child_name=child.name)
    await state.set_state(AddEventStates.title)
    await cb.message.edit_text(
        f"Шаг 2/6. Ребёнок: *{child.name}*.\n\n"
        "Как назвать событие? (например: «Футбол», «Шахматы», «Английский»)",
        parse_mode="Markdown",
    )
    await cb.answer()


@router.message(AddEventStates.title)
async def add_set_title(message: Message, state: FSMContext) -> None:
    title = message.text.strip()
    if not title:
        await message.answer("Пустое название не подходит, попробуйте ещё раз.")
        return
    await state.update_data(title=title)
    await state.set_state(AddEventStates.kind)
    await message.answer(
        "Шаг 3/6. Как часто это событие?",
        reply_markup=_kind_keyboard(),
    )


@router.callback_query(AddEventStates.kind, F.data.startswith("kind:"))
async def add_pick_kind(cb: CallbackQuery, state: FSMContext) -> None:
    kind = cb.data.split(":")[1]
    await state.update_data(kind=kind)
    if kind == "weekly":
        await state.set_state(AddEventStates.weekday)
        await cb.message.edit_text(
            "Шаг 4/6. В какой день недели?",
            reply_markup=_weekday_keyboard(),
        )
    else:
        await state.set_state(AddEventStates.date_)
        await cb.message.edit_text(
            "Шаг 4/6. Введите дату в формате ГГГГ-ММ-ДД "
            "(например: 2026-05-25)."
        )
    await cb.answer()


@router.callback_query(AddEventStates.weekday, F.data.startswith("wd:"))
async def add_pick_weekday(cb: CallbackQuery, state: FSMContext) -> None:
    wd = int(cb.data.split(":")[1])
    await state.update_data(weekday=wd, event_date=None)
    await state.set_state(AddEventStates.time_)
    await cb.message.edit_text(
        f"Шаг 5/6. День: *{db.WEEKDAY_NAMES_RU[wd].capitalize()}*.\n\n"
        "Во сколько начало? Формат ЧЧ:ММ (например: 17:00)",
        parse_mode="Markdown",
    )
    await cb.answer()


@router.message(AddEventStates.date_)
async def add_set_date(message: Message, state: FSMContext) -> None:
    raw = message.text.strip()
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        await message.answer("Не понял дату. Введите её в формате 2026-05-25.")
        return
    if d < datetime.now(TIMEZONE).date():
        await message.answer("Дата уже в прошлом, введите будущую дату.")
        return
    await state.update_data(event_date=d.isoformat(), weekday=None)
    await state.set_state(AddEventStates.time_)
    await message.answer(
        "Шаг 5/6. Во сколько начало? Формат ЧЧ:ММ (например: 17:00)"
    )


@router.message(AddEventStates.time_)
async def add_set_time(message: Message, state: FSMContext) -> None:
    raw = message.text.strip()
    try:
        h, m = (int(p) for p in raw.split(":"))
        assert 0 <= h <= 23 and 0 <= m <= 59
        time_str = f"{h:02d}:{m:02d}"
    except (ValueError, AssertionError):
        await message.answer("Не понял время. Введите в формате 17:00.")
        return
    await state.update_data(time_=time_str)
    await state.set_state(AddEventStates.location)
    await message.answer(
        "Шаг 6/6. Место проведения? Если не нужно — отправьте «-»."
    )


@router.message(AddEventStates.location)
async def add_set_location(message: Message, state: FSMContext) -> None:
    raw = message.text.strip()
    location = None if raw in {"-", "—", ""} else raw
    await state.update_data(location=location)
    data = await state.get_data()
    await state.set_state(AddEventStates.confirm)
    await message.answer(_summary(data), reply_markup=_confirm_keyboard())


@router.callback_query(AddEventStates.confirm, F.data.startswith("confirm:"))
async def add_confirm(
    cb: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    scheduler: AsyncIOScheduler,
) -> None:
    decision = cb.data.split(":")[1]
    if decision == "no":
        await state.clear()
        await cb.message.edit_text("Отменено.")
        await cb.answer()
        return

    data = await state.get_data()
    event_id = db.add_event(
        child_id=data["child_id"],
        title=data["title"],
        location=data.get("location"),
        kind=data["kind"],
        weekday=data.get("weekday"),
        event_date=data.get("event_date"),
        event_time=data["time_"],
        created_by=cb.from_user.id,
    )
    event = db.get_event(event_id)
    sched.schedule_event(scheduler, bot, event)
    await sched.announce_event_change(bot, event, "добавлено")

    await state.clear()
    await cb.message.edit_text(f"✅ Сохранено (id #{event_id}).")
    await cb.answer()


# ============================================================
# /delete  — удаление события
# ============================================================

def _events_keyboard(prefix: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for e in db.list_events():
        label = (
            f"{e.child_name}: {e.title} • "
            f"{db.WEEKDAY_NAMES_RU_SHORT[e.weekday]} {e.event_time}"
            if e.kind == "weekly"
            else f"{e.child_name}: {e.title} • {e.event_date} {e.event_time}"
        )
        rows.append([InlineKeyboardButton(text=label, callback_data=f"{prefix}:{e.id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("delete"))
async def cmd_delete(message: Message) -> None:
    if not await _require_admin(message):
        return
    if not db.list_events():
        await message.answer("В расписании пока ничего нет.")
        return
    await message.answer(
        "Какое событие удалить?",
        reply_markup=_events_keyboard("del"),
    )


@router.callback_query(F.data.startswith("del:"))
async def cb_delete_event(
    cb: CallbackQuery, bot: Bot, scheduler: AsyncIOScheduler
) -> None:
    if not _user_is_admin(cb.from_user.id):
        await cb.answer("Только для админов", show_alert=True)
        return
    event_id = int(cb.data.split(":")[1])
    event = db.get_event(event_id)
    if not event:
        await cb.answer("Событие уже удалено", show_alert=True)
        return
    await sched.announce_event_change(bot, event, "удалено")
    sched.unschedule_event(scheduler, event_id)
    db.delete_event(event_id)
    await cb.message.edit_text(f"🗑 Событие #{event_id} удалено.")
    await cb.answer()


# ============================================================
# /edit  — изменение времени/дня события
# ============================================================

class EditEventStates(StatesGroup):
    pick = State()
    new_time = State()
    new_when = State()  # для weekly: новый день; для onetime: новая дата


def _edit_field_keyboard(event_id: int, kind: str) -> InlineKeyboardMarkup:
    when_label = "📅 Изменить день недели" if kind == "weekly" else "📅 Изменить дату"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🕒 Изменить время",
                              callback_data=f"editf:time:{event_id}")],
        [InlineKeyboardButton(text=when_label,
                              callback_data=f"editf:when:{event_id}")],
        [InlineKeyboardButton(text="📍 Изменить место",
                              callback_data=f"editf:place:{event_id}")],
        [InlineKeyboardButton(text="❌ Отмена",
                              callback_data="editf:cancel:0")],
    ])


@router.message(Command("edit"))
async def cmd_edit(message: Message, state: FSMContext) -> None:
    if not await _require_admin(message):
        return
    if not db.list_events():
        await message.answer("В расписании пока ничего нет.")
        return
    await state.clear()
    await state.set_state(EditEventStates.pick)
    await message.answer(
        "Какое событие изменить?",
        reply_markup=_events_keyboard("edit"),
    )


@router.callback_query(EditEventStates.pick, F.data.startswith("edit:"))
async def edit_pick(cb: CallbackQuery, state: FSMContext) -> None:
    event_id = int(cb.data.split(":")[1])
    event = db.get_event(event_id)
    if not event:
        await cb.answer("Событие не найдено", show_alert=True)
        return
    await state.update_data(event_id=event_id)
    text = (
        f"Событие #{event.id}: *{event.child_name} — {event.title}*\n"
        f"Сейчас: { _when_str(event) }\n"
        f"Место: { event.location or '—' }\n\n"
        "Что меняем?"
    )
    await cb.message.edit_text(
        text,
        parse_mode="Markdown",
        reply_markup=_edit_field_keyboard(event.id, event.kind),
    )
    await cb.answer()


def _when_str(event: db.Event) -> str:
    if event.kind == "weekly":
        return (
            f"{db.WEEKDAY_NAMES_RU[event.weekday].capitalize()}, {event.event_time}"
        )
    return f"{event.event_date} в {event.event_time}"


@router.callback_query(F.data.startswith("editf:"))
async def edit_field(cb: CallbackQuery, state: FSMContext) -> None:
    _, field, event_id_str = cb.data.split(":")
    event_id = int(event_id_str)
    if field == "cancel":
        await state.clear()
        await cb.message.edit_text("Отменено.")
        await cb.answer()
        return

    event = db.get_event(event_id)
    if not event:
        await cb.answer("Событие не найдено", show_alert=True)
        return
    await state.update_data(event_id=event_id, edit_field=field)

    if field == "time":
        await state.set_state(EditEventStates.new_time)
        await cb.message.edit_text("Введите новое время (ЧЧ:ММ):")
    elif field == "when":
        if event.kind == "weekly":
            await state.set_state(EditEventStates.new_when)
            await cb.message.edit_text(
                "Выберите новый день недели:",
                reply_markup=_weekday_keyboard(),
            )
        else:
            await state.set_state(EditEventStates.new_when)
            await cb.message.edit_text(
                "Введите новую дату в формате ГГГГ-ММ-ДД:"
            )
    elif field == "place":
        await state.set_state(EditEventStates.new_when)  # переиспользуем
        await state.update_data(edit_field="place")
        await cb.message.edit_text(
            "Введите новое место (или «-», чтобы очистить):"
        )
    await cb.answer()


async def _apply_edit_and_notify(
    cb_or_msg, state: FSMContext, bot: Bot, scheduler: AsyncIOScheduler,
    fields: dict,
) -> None:
    data = await state.get_data()
    event_id = data["event_id"]
    db.update_event(event_id, **fields)
    event = db.get_event(event_id)
    sched.schedule_event(scheduler, bot, event)
    await sched.announce_event_change(bot, event, "изменено")
    await state.clear()
    text = f"✅ Изменено. Новое время/день/место:\n{_when_str(event)}" + (
        f"\nМесто: {event.location}" if event.location else ""
    )
    if isinstance(cb_or_msg, CallbackQuery):
        await cb_or_msg.message.edit_text(text)
        await cb_or_msg.answer()
    else:
        await cb_or_msg.answer(text)


@router.message(EditEventStates.new_time)
async def edit_apply_time(
    message: Message, state: FSMContext, bot: Bot, scheduler: AsyncIOScheduler
) -> None:
    raw = message.text.strip()
    try:
        h, m = (int(p) for p in raw.split(":"))
        assert 0 <= h <= 23 and 0 <= m <= 59
        time_str = f"{h:02d}:{m:02d}"
    except (ValueError, AssertionError):
        await message.answer("Не понял время. Введите ЧЧ:ММ, например 17:30.")
        return
    await _apply_edit_and_notify(
        message, state, bot, scheduler, {"event_time": time_str}
    )


@router.callback_query(EditEventStates.new_when, F.data.startswith("wd:"))
async def edit_apply_weekday(
    cb: CallbackQuery, state: FSMContext, bot: Bot, scheduler: AsyncIOScheduler
) -> None:
    wd = int(cb.data.split(":")[1])
    await _apply_edit_and_notify(cb, state, bot, scheduler, {"weekday": wd})


@router.message(EditEventStates.new_when)
async def edit_apply_when_text(
    message: Message, state: FSMContext, bot: Bot, scheduler: AsyncIOScheduler
) -> None:
    data = await state.get_data()
    field = data.get("edit_field")
    if field == "place":
        raw = message.text.strip()
        location = None if raw in {"-", "—", ""} else raw
        await _apply_edit_and_notify(
            message, state, bot, scheduler, {"location": location}
        )
        return
    # иначе ожидаем дату для onetime
    raw = message.text.strip()
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        await message.answer("Не понял дату. Формат: 2026-05-25.")
        return
    if d < datetime.now(TIMEZONE).date():
        await message.answer("Дата уже в прошлом.")
        return
    await _apply_edit_and_notify(
        message, state, bot, scheduler, {"event_date": d.isoformat()}
    )


# ============================================================
# /children  — добавить/удалить ребёнка
# ============================================================

class AddChildStates(StatesGroup):
    name = State()


@router.message(Command("children"))
async def cmd_children(message: Message) -> None:
    if not await _require_admin(message):
        return
    children = db.list_children()
    lines = ["👨‍👩‍👧‍👦 *Дети в базе:*"]
    if children:
        for c in children:
            lines.append(f"• {c.name} (id {c.id})")
    else:
        lines.append("(пока никого)")
    lines.append("")
    lines.append("/addchild — добавить ребёнка")
    lines.append("/delchild — удалить ребёнка")
    await message.answer("\n".join(lines), parse_mode="Markdown")


@router.message(Command("addchild"))
async def cmd_add_child(message: Message, state: FSMContext) -> None:
    if not await _require_admin(message):
        return
    await state.set_state(AddChildStates.name)
    await message.answer("Введите имя ребёнка:", reply_markup=ReplyKeyboardRemove())


@router.message(AddChildStates.name)
async def add_child_name(message: Message, state: FSMContext) -> None:
    name = message.text.strip()
    if not name:
        await message.answer("Пустое имя не подходит.")
        return
    cid = db.add_child(name)
    await state.clear()
    await message.answer(f"Добавлено: {name} (id {cid}).")


@router.message(Command("delchild"))
async def cmd_del_child(message: Message) -> None:
    if not await _require_admin(message):
        return
    children = db.list_children()
    if not children:
        await message.answer("Детей в базе нет.")
        return
    rows = [
        [InlineKeyboardButton(text=c.name, callback_data=f"delchild:{c.id}")]
        for c in children
    ]
    await message.answer(
        "Кого удалить? (все его события тоже удалятся)",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


@router.callback_query(F.data.startswith("delchild:"))
async def cb_del_child(
    cb: CallbackQuery, bot: Bot, scheduler: AsyncIOScheduler
) -> None:
    if not _user_is_admin(cb.from_user.id):
        await cb.answer("Только для админов", show_alert=True)
        return
    child_id = int(cb.data.split(":")[1])
    for e in db.list_events(child_id):
        sched.unschedule_event(scheduler, e.id)
    db.delete_child(child_id)
    await cb.message.edit_text("Ребёнок и его события удалены.")
    await cb.answer()


# ============================================================
# /admins  — список подписчиков и переключение прав
# ============================================================

@router.message(Command("admins"))
async def cmd_admins(message: Message) -> None:
    if not await _require_admin(message):
        return
    subs = db.list_subscribers()
    if not subs:
        await message.answer("Подписчиков пока нет.")
        return
    lines = ["👥 *Подписчики:*"]
    for s in subs:
        if s.is_admin:
            role = "🛡 админ"
        elif s.approved:
            role = "✅ подписчик"
        else:
            role = "🕒 ждёт одобрения"
        uname = f" (@{s.username})" if s.username else ""
        lines.append(f"• {s.full_name}{uname} — {role}\n  chat_id: `{s.chat_id}`")
    lines.append("")
    lines.append("Команды: /pending /invite /kick /promote /demote")
    await message.answer("\n".join(lines), parse_mode="Markdown")


@router.message(Command("promote"))
async def cmd_promote(message: Message) -> None:
    if not await _require_admin(message):
        return
    await _toggle_admin(message, make_admin=True)


@router.message(Command("demote"))
async def cmd_demote(message: Message) -> None:
    if not await _require_admin(message):
        return
    await _toggle_admin(message, make_admin=False)


async def _toggle_admin(message: Message, make_admin: bool) -> None:
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].lstrip("-").isdigit():
        await message.answer("Использование: /promote 123456789 или /demote 123456789")
        return
    chat_id = int(parts[1])
    db.set_admin(chat_id, make_admin)
    if make_admin:
        # Если делаем кого-то админом — он автоматически одобрен.
        db.set_approved(chat_id, True)
    await message.answer(
        f"{'🛡 Назначен админом' if make_admin else 'Снят с админа'}: {chat_id}"
    )


# ============================================================
# Контроль подписчиков: /pending, /invite, /kick + кнопки
# ============================================================

@router.message(Command("pending"))
async def cmd_pending(message: Message, bot: Bot) -> None:
    if not await _require_admin(message):
        return
    pending = db.list_pending_subscribers()
    if not pending:
        await message.answer("Заявок на одобрение нет.")
        return
    await message.answer(f"📥 *Ждут одобрения ({len(pending)}):*",
                         parse_mode="Markdown")
    for s in pending:
        uname = f" (@{s.username})" if s.username else ""
        text = (
            f"👤 {s.full_name or 'без имени'}{uname}\n"
            f"🆔 chat_id: `{s.chat_id}`"
        )
        await message.answer(
            text,
            parse_mode="Markdown",
            reply_markup=_approval_keyboard(s.chat_id),
        )


@router.callback_query(F.data.startswith("appr:"))
async def cb_approval(cb: CallbackQuery, bot: Bot) -> None:
    if not _user_is_admin(cb.from_user.id):
        await cb.answer("Только для админов", show_alert=True)
        return
    _, decision, chat_id_str = cb.data.split(":")
    chat_id = int(chat_id_str)
    sub = db.get_subscriber(chat_id)
    if not sub:
        await cb.answer("Запись не найдена", show_alert=True)
        await cb.message.edit_text("⚠️ Подписчика больше нет в базе.")
        return

    if decision == "yes":
        db.set_approved(chat_id, True)
        await cb.message.edit_text(
            f"✅ Одобрено: {sub.full_name} (chat_id: {chat_id})"
        )
        try:
            await bot.send_message(
                chat_id,
                "✅ Ваша заявка одобрена! Теперь вы будете получать "
                "напоминания и утренние сводки.\n\n"
                "Полезные команды: /today, /schedule, /help",
            )
        except Exception as exc:
            log.warning("Не смог уведомить одобренного %s: %s", chat_id, exc)
    else:
        db.remove_subscriber(chat_id)
        await cb.message.edit_text(
            f"❌ Отклонено и удалено: {sub.full_name} (chat_id: {chat_id})"
        )
        try:
            await bot.send_message(
                chat_id,
                "❌ К сожалению, ваш запрос на доступ к боту отклонён.",
            )
        except Exception as exc:
            log.warning("Не смог уведомить отклонённого %s: %s", chat_id, exc)
    await cb.answer()


@router.message(Command("invite"))
async def cmd_invite(message: Message, bot: Bot) -> None:
    if not await _require_admin(message):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2 or not parts[1].lstrip("-").isdigit():
        await message.answer(
            "Использование: `/invite 123456789 [Имя]`\n\n"
            "Где 123456789 — Telegram ID человека "
            "(пусть он напишет @userinfobot и пришлёт вам своё число).",
            parse_mode="Markdown",
        )
        return

    chat_id = int(parts[1])
    name = parts[2] if len(parts) >= 3 else "(приглашён админом)"
    db.upsert_subscriber(
        chat_id=chat_id,
        full_name=name,
        username=None,
        is_admin=False,
        approved=True,
    )
    await message.answer(
        f"✅ {name} (chat_id {chat_id}) добавлен(а) как одобренный подписчик.\n\n"
        f"⚠️ Чтобы бот смог ему/ей писать — попросите его(её) самостоятельно "
        f"открыть чат с ботом и нажать /start "
        f"(до этого момента Telegram не позволит боту отправлять сообщения)."
    )


@router.message(Command("kick"))
async def cmd_kick(message: Message, bot: Bot) -> None:
    if not await _require_admin(message):
        return
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].lstrip("-").isdigit():
        await message.answer("Использование: `/kick 123456789`",
                             parse_mode="Markdown")
        return
    chat_id = int(parts[1])
    if chat_id == message.from_user.id:
        await message.answer("Себя удалить нельзя 🙂")
        return
    sub = db.get_subscriber(chat_id)
    if not sub:
        await message.answer("Такого подписчика нет.")
        return
    db.remove_subscriber(chat_id)
    await message.answer(
        f"🗑 Удалён: {sub.full_name} (chat_id {chat_id})."
    )
    try:
        await bot.send_message(
            chat_id,
            "ℹ️ Админ отписал вас от бота. "
            "Если это ошибка — обратитесь к нему.",
        )
    except Exception:
        pass
