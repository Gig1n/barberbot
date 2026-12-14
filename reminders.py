"""
Нагадування клієнтам: за 24 години і за 2 години до візиту.
Раз на хвилину бот перевіряє, кому пора нагадати.
"""
import asyncio
import logging
from datetime import timedelta

from aiogram import Bot, F, Router
from aiogram.types import CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

import db
from common import (TZ, booking_line, cancel_by_client, client_line, fmt_day,
                    notify_admins, now)
from config import BUSINESS, MASTERS, SERVICES

router = Router()
CHECK_EVERY_SEC = 60


def reminder_text(b: dict, hours: int) -> str:
    service = SERVICES[b["service_id"]][0].lower()
    master = MASTERS[b["master_id"]]["name_to"]
    t = f"{b['start_at']:%H:%M}"
    d = b["start_at"].date()
    if d == now().date():
        when = "сьогодні"
    elif d == now().date() + timedelta(days=1):
        when = "завтра"
    else:
        when = fmt_day(d)
    if hours == 24:
        head = f"💈 Нагадування: <b>{when} о {t}</b> у вас {service} до {master}."
    else:
        head = f"💈 Чекаємо вас <b>{when} о {t}</b>: {service} до {master}."
    return f"{head}\n📍 {BUSINESS['address']}\n\nВсе в силі?"


def reminder_kb(booking_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="👍 Буду", callback_data=f"rem:ok:{booking_id}")
    kb.button(text="Скасувати", callback_data=f"rem:no:{booking_id}")
    return kb.as_markup()


async def send_due(bot: Bot):
    # (за скільки годин, колонка-позначка, не слати, якщо до візиту менше N годин)
    for hours, column, skip in ((2, "reminded_2", 0), (24, "reminded_24", 2)):
        for b in db.due_reminders(now(), hours, column, skip):
            # Позначаємо одразу, навіть якщо надіслати не вийшло (клієнт заблокував бота),
            # щоб не пробувати щохвилини.
            db.set_flag(b["id"], column)
            try:
                await bot.send_message(b["user_id"], reminder_text(b, hours),
                                       reply_markup=reminder_kb(b["id"]))
            except Exception as e:
                logging.warning("Нагадування для запису %s не надіслано: %s", b["id"], e)


async def loop(bot: Bot):
    while True:
        try:
            await send_due(bot)
        except Exception:
            logging.exception("Помилка в нагадуваннях")
        await asyncio.sleep(CHECK_EVERY_SEC)


@router.callback_query(F.data.startswith("rem:ok:"))
async def will_come(cb: CallbackQuery):
    booking_id = int(cb.data.split(":")[2])
    b = db.get(booking_id, TZ)
    if not b or b["status"] != "active" or b["user_id"] != cb.from_user.id:
        await cb.answer("Цей запис уже неактивний")
        return
    db.set_flag(booking_id, "confirmed")
    await cb.message.edit_text(cb.message.html_text + "\n\n👍 Чудово, чекаємо на вас!")
    await cb.answer()
    await notify_admins(cb.bot, "👍 Клієнт підтвердив візит\n" + booking_line(b) + "\n" + client_line(b))


@router.callback_query(F.data.startswith("rem:no:"))
async def wont_come(cb: CallbackQuery):
    ok = await cancel_by_client(cb.bot, int(cb.data.split(":")[2]), cb.from_user.id)
    await cb.message.edit_text(cb.message.html_text + (
        "\n\n❌ Запис скасовано. Будемо раді бачити вас іншим разом — «📅 Записатися»."
        if ok else "\n\nЗапис уже скасовано."))
    await cb.answer()
