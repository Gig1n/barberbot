"""
Спільні речі для всіх частин бота: час, форматування дат, кнопки меню, адміни.
"""
import logging
import os
from datetime import date, datetime, time, timedelta
from html import escape
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.types import KeyboardButton, ReplyKeyboardMarkup
from dotenv import load_dotenv

import db
from config import MASTERS, SERVICES, TIMEZONE

load_dotenv()

TZ = ZoneInfo(TIMEZONE)

# Telegram id власника/адмінів через кому в .env: ADMIN_IDS=123456789,987654321
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}

BTN_BOOK = "📅 Записатися"
BTN_MY = "🗓 Мої записи"
BTN_INFO = "💈 Ціни та адреса"
BTN_TODAY = "📋 Сьогодні"
BTN_TOMORROW = "📋 Завтра"
BTN_BLOCK = "⛔ Закрити час"

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]
MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
          "серпня", "вересня", "жовтня", "листопада", "грудня"]


def now() -> datetime:
    return datetime.now(TZ)


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def fmt_day(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]}, {d.day} {MONTHS[d.month - 1]}"


def fmt_dt(dt: datetime) -> str:
    return f"{fmt_day(dt.date())} о {dt:%H:%M}"


def short_day(d: date) -> str:
    if d == now().date():
        return "Сьогодні"
    if d == now().date() + timedelta(days=1):
        return "Завтра"
    return f"{WEEKDAYS[d.weekday()].capitalize()} {d:%d.%m}"


def day_bounds(d: date):
    start = datetime.combine(d, time(0, 0), TZ)
    return start, start + timedelta(days=1)


def main_menu(user_id: int) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text=BTN_BOOK)],
            [KeyboardButton(text=BTN_MY), KeyboardButton(text=BTN_INFO)]]
    if is_admin(user_id):
        rows.append([KeyboardButton(text=BTN_TODAY), KeyboardButton(text=BTN_TOMORROW),
                     KeyboardButton(text=BTN_BLOCK)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, is_persistent=True)


def booking_line(b: dict) -> str:
    """Короткий опис запису з бази: послуга, майстер, коли."""
    return (f"<b>{SERVICES[b['service_id']][0]}</b> до {MASTERS[b['master_id']]['name_to']}\n"
            f"{fmt_dt(b['start_at'])}")


def client_line(b: dict) -> str:
    """Контакт клієнта для власника, з посиланням, щоб написати йому в Telegram."""
    return (f"{escape(b['client_name'])}, {b['phone']} · "
            f"<a href=\"tg://user?id={b['user_id']}\">написати</a>")


async def notify_admins(bot: Bot, text: str, **kwargs):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, **kwargs)
        except Exception as e:  # адмін міг ще не натиснути /start у боті
            logging.warning("Не вдалося надіслати адміну %s: %s", admin_id, e)


async def cancel_by_client(bot: Bot, booking_id: int, user_id: int) -> bool:
    """Скасування клієнтом (з «Мої записи» або з нагадування) + сповіщення власнику."""
    if not db.cancel(booking_id, user_id):
        return False
    b = db.get(booking_id, TZ)
    await notify_admins(bot, "❌ <b>Скасування</b>\n" + booking_line(b) + "\n" + client_line(b) +
                        "\n\nЦей час знову вільний.")
    return True
