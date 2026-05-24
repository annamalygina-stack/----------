r"""Первичное заполнение базы расписанием.

Запуск (бот можно при этом не выключать — но потом его придётся перезапустить,
чтобы планировщик увидел новые события):
    .\.venv\Scripts\python.exe seed.py

Скрипт безопасно повторно запускать: одинаковые события не задублируются.
"""
from __future__ import annotations

import db

# Дни недели: 0=Пн, 1=Вт, 2=Ср, 3=Чт, 4=Пт, 5=Сб, 6=Вс

SASHA_SCHEDULE = [
    # (день_недели, время, название, место)
    (0, "18:15", "Шахматы", "ХЦ"),
    (1, "17:00", "Футбол", "Школа"),
    (2, "15:30", "Спортивное ориентирование", "Парк Жданова"),
    (2, "18:15", "Шахматы", "ХЦ"),
    (3, "17:30", "Футбол", "Школа"),
    (4, "16:15", "Теория спортивного ориентирования", "каб. 220, Хорошёво"),
    (4, "19:00", "Английский язык", None),
    (6, "15:00", "Английский язык", None),
]

MAYA_SCHEDULE = [
    (1, "17:00", "Танцы", None),
    (1, "18:30", "Доп. английский", None),
    (2, "14:00", "Рисование", "у Гали"),
    (3, "17:00", "Доп. английский", None),
    (4, "17:00", "Танцы", None),
]


def _existing_keys() -> set[tuple]:
    """Множество «отпечатков» уже добавленных еженедельных событий,
    чтобы повторный запуск не плодил дубли."""
    return {
        (e.child_name, e.weekday, e.event_time, e.title)
        for e in db.list_events()
        if e.kind == "weekly"
    }


def _seed_child(name: str, schedule: list[tuple]) -> tuple[int, int]:
    child_id = db.add_child(name)
    existing = _existing_keys()
    added = skipped = 0
    for weekday, t, title, place in schedule:
        key = (name, weekday, t, title)
        if key in existing:
            skipped += 1
            continue
        db.add_event(
            child_id=child_id,
            title=title,
            location=place,
            kind="weekly",
            weekday=weekday,
            event_date=None,
            event_time=t,
            created_by=0,
        )
        added += 1
    return added, skipped


def main() -> None:
    db.init_db()
    sasha_added, sasha_skipped = _seed_child("Саша", SASHA_SCHEDULE)
    maya_added, maya_skipped = _seed_child("Майя", MAYA_SCHEDULE)
    print(f"Саша: добавлено {sasha_added}, пропущено (уже было) {sasha_skipped}")
    print(f"Майя: добавлено {maya_added}, пропущено (уже было) {maya_skipped}")
    print()
    print("Готово. Не забудьте перезапустить bot.py, чтобы планировщик")
    print("подхватил новые события и расставил напоминания.")


if __name__ == "__main__":
    main()
