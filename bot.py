"""
Telegram-бот для запису клієнтів у барбершоп.

Запуск:  python bot.py
Налаштування в .env:
    BOT_TOKEN=токен від BotFather
    ADMIN_IDS=ваш Telegram id (дізнатися: команда /myid у боті)

Файли:
    bot.py       — клієнтська частина: запис, «Мої записи», ціни
    admin.py     — для власника: розклад на день, закритий час
    reminders.py — нагадування клієнтам
"""
import asyncio
import logging
import os
import re
import sys
from datetime import date, datetime, time, timedelta
from html import escape

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton, KeyboardButton,
                           Message, ReplyKeyboardMarkup)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import admin
import ai
import db
import reminders
from common import (ADMIN_IDS, BTN_BOOK, BTN_INFO, BTN_MY, TZ, booking_line,
                    cancel_by_client, client_line, day_bounds, fmt_day, fmt_dt,
                    is_admin, main_menu, notify_admins, now, short_day)
from config import BUSINESS, MASTERS, SERVICES
from slots import free_slots, masters_for, upcoming_days

router = Router()


class Booking(StatesGroup):
    contact = State()


def contact_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Поділитися номером", request_contact=True)]],
        resize_keyboard=True, one_time_keyboard=True,
    )


def slots_for(service_id: str, master_choice: str, d: date) -> dict[str, str]:
    """Вільний час на день: {"17:00": "max", ...}. Для «будь-хто» беремо першого вільного майстра."""
    masters = masters_for(service_id) if master_choice == "any" else [master_choice]
    start, end = day_bounds(d)
    result: dict[str, str] = {}
    for mid in masters:
        for t in free_slots(mid, d, service_id, db.busy_for(mid, start, end), now()):
            result.setdefault(f"{t:%H:%M}", mid)
    return dict(sorted(result.items()))


def summary(data: dict) -> str:
    name, price, dur = SERVICES[data["service"]]
    start = datetime.fromisoformat(data["start"])
    return (f"<b>{name}</b> · {price} грн · {dur} хв\n"
            f"Майстер: {MASTERS[data['master']]['name']}\n"
            f"Коли: {fmt_dt(start)}\n"
            f"Адреса: {BUSINESS['address']}")


# ---------- екрани вибору (одне повідомлення, яке змінюється) ----------

def services_screen():
    kb = InlineKeyboardBuilder()
    for sid, (name, price, _) in SERVICES.items():
        kb.button(text=f"{name} · {price} грн", callback_data=f"svc:{sid}")
    kb.adjust(1)
    return "Оберіть послугу:", kb.as_markup()


def masters_screen(service_id: str):
    kb = InlineKeyboardBuilder()
    for mid in masters_for(service_id):
        kb.button(text=MASTERS[mid]["name"], callback_data=f"m:{mid}")
    kb.adjust(2)
    kb.row(InlineKeyboardButton(text="Будь-який майстер", callback_data="m:any"))
    kb.row(InlineKeyboardButton(text="← Назад", callback_data="back:svc"))
    return f"{SERVICES[service_id][0]}. До якого майстра?", kb.as_markup()


def days_screen(service_id: str, master_choice: str):
    kb = InlineKeyboardBuilder()
    count = 0
    for d in upcoming_days(now()):
        if slots_for(service_id, master_choice, d):
            kb.button(text=short_day(d), callback_data=f"d:{d.isoformat()}")
            count += 1
    kb.adjust(3)
    kb.row(InlineKeyboardButton(text="← Назад", callback_data="back:master"))
    if not count:
        return "На найближчий тиждень вільного часу немає 😔 Спробуйте іншого майстра.", kb.as_markup()
    return "Оберіть день:", kb.as_markup()


def times_screen(service_id: str, master_choice: str, d: date):
    kb = InlineKeyboardBuilder()
    times = slots_for(service_id, master_choice, d)
    for t in times:
        kb.button(text=t, callback_data=f"t:{t}")
    kb.adjust(4)
    kb.row(InlineKeyboardButton(text="← Інший день", callback_data="back:day"))
    if not times:
        return f"На {fmt_day(d)} вже все зайнято. Оберіть інший день.", kb.as_markup()
    return f"Вільний час на {fmt_day(d)}:", kb.as_markup()


async def restart(cb: CallbackQuery, state: FSMContext):
    """Якщо бот перезапускався і забув, що обирав клієнт, починаємо заново."""
    await state.clear()
    text, kb = services_screen()
    await cb.message.edit_text("Почнімо спочатку. " + text, reply_markup=kb)
    await cb.answer()


# ---------- команди й меню ----------

@router.message(CommandStart())
async def start(msg: Message, state: FSMContext):
    await state.clear()
    text = (f"Привіт! Це бот <b>{BUSINESS['name']}</b> 💈\n"
            f"{BUSINESS['about']}\n\n"
            "Тут можна записатися на зручний час без дзвінків і переписок.")
    if ai.enabled():
        text += ("\n\n💬 Можна просто написати, як вам зручно, наприклад: "
                 "<i>«завтра після 18 до Макса на стрижку»</i> або <i>«скільки коштує борода?»</i>")
    if is_admin(msg.from_user.id):
        text += ("\n\n<i>Ви власник: кнопки «Сьогодні», «Завтра» і «Закрити час» "
                 "внизу видно лише вам.</i>")
    await msg.answer(text, reply_markup=main_menu(msg.from_user.id))
    text, kb = services_screen()
    await msg.answer(text, reply_markup=kb)


@router.message(F.text == BTN_BOOK)
@router.message(Command("book"))
async def book(msg: Message, state: FSMContext):
    await state.clear()
    text, kb = services_screen()
    await msg.answer(text, reply_markup=kb)


@router.message(F.text == BTN_INFO)
async def info(msg: Message):
    lines = [f"<b>{BUSINESS['name']}</b>", ""]
    for name, price, dur in SERVICES.values():
        lines.append(f"• {name} — {price} грн ({dur} хв)")
    lines += ["", f"📍 {BUSINESS['address']}", f"📞 {BUSINESS['phone']}"]
    await msg.answer("\n".join(lines))


@router.message(F.text == BTN_MY)
@router.message(Command("my"))
async def my_bookings(msg: Message):
    rows = db.user_upcoming(msg.from_user.id, now())
    if not rows:
        await msg.answer("У вас немає майбутніх записів. Натисніть «📅 Записатися».")
        return
    for b in rows:
        kb = InlineKeyboardBuilder()
        kb.button(text="Скасувати запис", callback_data=f"cancel:{b['id']}")
        await msg.answer(booking_line(b), reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("cancel:"))
async def cancel_booking(cb: CallbackQuery):
    ok = await cancel_by_client(cb.bot, int(cb.data.split(":")[1]), cb.from_user.id)
    await cb.message.edit_text(cb.message.html_text + ("\n\n❌ Скасовано" if ok else "\n\nЗапис уже скасовано"))
    await cb.answer()


# ---------- крок за кроком ----------

@router.callback_query(F.data.startswith("svc:"))
async def pick_service(cb: CallbackQuery, state: FSMContext):
    sid = cb.data.split(":")[1]
    await state.set_data({"service": sid})
    text, kb = masters_screen(sid)
    await cb.message.edit_text(text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("m:"))
async def pick_master(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "service" not in data:
        return await restart(cb, state)
    await state.update_data(master_choice=cb.data.split(":")[1])
    text, kb = days_screen(data["service"], cb.data.split(":")[1])
    await cb.message.edit_text(text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("d:"))
async def pick_day(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if "master_choice" not in data:
        return await restart(cb, state)
    d = date.fromisoformat(cb.data[2:])
    await state.update_data(day=d.isoformat())
    text, kb = times_screen(data["service"], data["master_choice"], d)
    await cb.message.edit_text(text, reply_markup=kb)
    await cb.answer()


@router.callback_query(F.data.startswith("t:"))
async def pick_time(cb: CallbackQuery, state: FSMContext):
    if "day" not in await state.get_data():
        return await restart(cb, state)
    await select_time(cb.message, cb.from_user.id, state, cb.data[2:])
    await cb.answer()


async def select_time(target: Message, user_id: int, state: FSMContext, t: str):
    """
    Спільний крок для кнопок і AI: перевіряємо, що час ще вільний, і йдемо до контакту.
    target — повідомлення бота, яке замінюємо на підсумок вибору.
    """
    data = await state.get_data()
    d = date.fromisoformat(data["day"])
    free = slots_for(data["service"], data["master_choice"], d)
    if t not in free:
        text, kb = times_screen(data["service"], data["master_choice"], d)
        return await target.edit_text("Цей час щойно зайняли. " + text, reply_markup=kb)

    h, m = map(int, t.split(":"))
    start = datetime.combine(d, time(h, m), TZ)
    await state.update_data(master=free[t], start=start.isoformat())
    data = await state.get_data()
    await target.edit_text("Ви обрали:\n\n" + summary(data))

    known = db.last_contact(user_id)
    if known:
        await state.update_data(name=known[0], phone=known[1])
        await ask_confirm(target, state)
    else:
        await state.set_state(Booking.contact)
        await target.answer(
            "Залиште номер телефону, щоб майстер міг з вами зв'язатися. "
            "Натисніть кнопку нижче або напишіть номер.",
            reply_markup=contact_kb(),
        )


@router.message(Booking.contact, F.contact)
async def got_contact(msg: Message, state: FSMContext):
    c = msg.contact
    if c.user_id and c.user_id != msg.from_user.id:
        await msg.answer("Надішліть, будь ласка, свій номер кнопкою нижче.")
        return
    name = " ".join(filter(None, [c.first_name, c.last_name])) or msg.from_user.full_name
    await save_contact(msg, state, name, c.phone_number)


@router.message(Booking.contact, F.text)
async def got_phone_text(msg: Message, state: FSMContext):
    digits = re.sub(r"[^\d+]", "", msg.text)
    if not re.fullmatch(r"\+?\d{10,13}", digits):
        await msg.answer("Не схоже на номер телефону. Приклад: +380671234567")
        return
    await save_contact(msg, state, msg.from_user.full_name, digits)


async def save_contact(msg: Message, state: FSMContext, name: str, phone: str):
    if not phone.startswith("+"):
        phone = "+" + phone
    await state.update_data(name=name, phone=phone)
    await state.set_state(None)
    await msg.answer("Дякую, номер отримав ✅", reply_markup=main_menu(msg.from_user.id))
    await ask_confirm(msg, state)


async def ask_confirm(msg: Message, state: FSMContext):
    data = await state.get_data()
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Підтвердити", callback_data="confirm")
    kb.button(text="✖️ Скасувати", callback_data="abort")
    await msg.answer(
        summary(data) + f"\n\nКонтакт: {escape(data['name'])}, {data['phone']}\n\n"
        "Підтверджуєте запис? Можна натиснути кнопку або просто написати «так».",
        reply_markup=kb.as_markup(),
    )


@router.callback_query(F.data == "confirm")
async def confirm(cb: CallbackQuery, state: FSMContext):
    if "phone" not in await state.get_data():
        return await restart(cb, state)
    ok = await do_confirm(cb.bot, cb.from_user.id, state, cb.message.edit_text)
    await cb.answer("Записано!" if ok else None)


async def do_confirm(bot: Bot, user_id: int, state: FSMContext, show) -> bool:
    """Зберігає запис. show(text, reply_markup=...) — як показати результат (змінити чи надіслати)."""
    data = await state.get_data()
    start = datetime.fromisoformat(data["start"])
    end = start + timedelta(minutes=SERVICES[data["service"]][2])
    booking_id = db.add_booking(user_id, data["name"], data["phone"],
                                data["service"], data["master"], start, end)
    if booking_id is None:
        text, kb = times_screen(data["service"], data["master_choice"], start.date())
        await show("Ой, цей час щойно зайняли 😔 " + text, reply_markup=kb)
        return False

    await state.clear()
    await show("✅ <b>Ви записані!</b>\n\n" + summary(data) +
               "\n\nМи нагадаємо про візит. Змінити чи скасувати запис можна в меню «🗓 Мої записи».")
    b = db.get(booking_id, TZ)
    await notify_admins(bot, "🆕 <b>Новий запис</b>\n" + booking_line(b) + "\n" + client_line(b))
    return True


@router.callback_query(F.data == "abort")
async def abort(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.edit_text("Запис скасовано. Щоб почати знову, натисніть «📅 Записатися».")
    await cb.answer()


@router.callback_query(F.data.startswith("back:"))
async def back(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    where = cb.data.split(":")[1]
    if where == "svc" or "service" not in data:
        text, kb = services_screen()
    elif where == "master" or "master_choice" not in data:
        text, kb = masters_screen(data["service"])
    else:
        text, kb = days_screen(data["service"], data["master_choice"])
    await cb.message.edit_text(text, reply_markup=kb)
    await cb.answer()


# ---------- AI: запис звичайним текстом ----------

FALLBACK = "Скористайтеся кнопками меню внизу 👇"


def ai_slots_screen(it: ai.Intent):
    """Вільні варіанти під побажання клієнта, кнопками."""
    sid = it.service
    days = it.days or upcoming_days(now())
    free = {}
    for d in days:
        s = slots_for(sid, it.master, d)
        if s:
            free[d] = s

    who = MASTERS[it.master]["name_to"] if it.master != "any" else "будь-якого майстра"
    when = ", ".join(short_day(d).lower() for d in it.days) if it.days else "найближчі дні"
    if it.time_from and it.time_from == it.time_to:
        when += f", о {it.time_from}"
    elif it.time_from or it.time_to:
        when += "," + (f" з {it.time_from}" if it.time_from else "") + (f" до {it.time_to}" if it.time_to else "")
    head = f"🤖 Зрозумів: <b>{SERVICES[sid][0]}</b> до {who}, {when}."

    kb = InlineKeyboardBuilder()
    if not free:
        kb.row(InlineKeyboardButton(text="Обрати інший день", callback_data=f"svc:{sid}"))
        return head + "\n\nНа ці дні вільного часу вже немає 😔", kb.as_markup()

    slots, exact = ai.pick_slots(free, it)
    for d, t, mid in slots:
        kb.row(InlineKeyboardButton(text=f"{short_day(d)} · {t} · {MASTERS[mid]['name']}",
                                    callback_data=f"ai:{sid}:{d.isoformat()}:{t.replace(':', '')}:{mid}"))
    kb.row(InlineKeyboardButton(text="Інший час — кнопками", callback_data=f"svc:{sid}"))
    note = "Ось вільні варіанти:" if exact else "Точно під ваш запит вільного часу немає. Ось найближчі варіанти:"
    return f"{head}\n\n{note}", kb.as_markup()


@router.message(StateFilter(None), F.text)
async def free_text(msg: Message, state: FSMContext):
    """Будь-який текст поза кроками запису: пробуємо зрозуміти його через AI."""
    menu = main_menu(msg.from_user.id)
    if msg.text.startswith("/"):
        return await msg.answer(FALLBACK, reply_markup=menu)
    # Клієнт на кроці підтвердження відповів текстом «так» / «ні».
    data = await state.get_data()
    if data.get("phone") and data.get("start"):
        answer = msg.text.strip().lower()
        if YES.fullmatch(answer):
            return await do_confirm(msg.bot, msg.from_user.id, state, msg.answer)
        if NO.fullmatch(answer):
            await state.clear()
            return await msg.answer("Запис скасовано. Щоб почати знову, натисніть «📅 Записатися».")
    if not ai.enabled():
        return await msg.answer(FALLBACK, reply_markup=menu)

    if not ai.allowed(msg.from_user.id):
        return await msg.answer("Забагато запитів за годину 🙈 Скористайтеся, будь ласка, кнопками меню.",
                                reply_markup=menu)

    # Одразу показуємо, що повідомлення прийняте, а потім замінюємо цей текст на відповідь.
    wait = await msg.answer("🤖 Секунду, розбираю ваше повідомлення…")
    prev = ai.from_dict(data.get("ai"), now())
    it = await ai.understand(msg.text, now(), prev)
    if it is None:
        return await wait.edit_text("Не вдалося розібрати повідомлення 🙈 " + FALLBACK)

    if it.kind == "my_bookings":
        await wait.delete()
        return await my_bookings(msg)

    if it.kind in ("question", "other"):
        kb = InlineKeyboardBuilder()
        kb.button(text="📅 Записатися", callback_data="go:book")
        text = escape(it.answer or "Я допомагаю записатися до барбершопу. Напишіть, коли вам зручно 🙂")
        return await wait.edit_text(text, reply_markup=kb.as_markup())

    # kind == "book": запам'ятовуємо запит, щоб наступне повідомлення могло його уточнити
    await state.update_data(ai=ai.to_dict(it))
    if not it.service:
        kb = InlineKeyboardBuilder()
        for sid, (name, price, _) in SERVICES.items():
            kb.button(text=f"{name} · {price} грн", callback_data=f"ais:{sid}")
        kb.adjust(1)
        return await wait.edit_text("🤖 Із радістю запишу! Яка послуга потрібна?", reply_markup=kb.as_markup())

    await show_ai_result(wait, msg.from_user.id, state, it)


YES = re.compile(r"(так|да|ок|окей|ok|ага|добре|підтверджую|підтвердити|згоден|згодна|yes|\+|👍)[.!) ]*")
NO = re.compile(r"(ні|нет|no|не треба|скасуй|скасувати|відміна)[.!) ]*")


def exact_pick(it: ai.Intent):
    """
    Клієнт назвав конкретний час («на 18:00») — шукаємо, коли він вільний:
    у названі дні, а якщо день не названо — у найближчий день, коли цей час вільний.
    Повертає (день, час, майстер) або None.
    """
    if it.show_options or not (it.time_from and it.time_from == it.time_to):
        return None
    for d in it.days or upcoming_days(now()):
        free = slots_for(it.service, it.master, d)
        if it.time_from in free:
            return d, it.time_from, free[it.time_from]
    return None


async def show_ai_result(target: Message, user_id: int, state: FSMContext, it: ai.Intent):
    """Точний вільний час — одразу до підтвердження; інакше — варіанти кнопками."""
    pick = exact_pick(it)
    if pick:
        d, t, mid = pick
        await state.update_data(service=it.service, master_choice=mid, day=d.isoformat())
        return await select_time(target, user_id, state, t)
    text, kb = ai_slots_screen(it)
    await target.edit_text(text, reply_markup=kb)


@router.callback_query(F.data.startswith("ais:"))
async def ai_service_chosen(cb: CallbackQuery, state: FSMContext):
    """Клієнт не назвав послугу — обрав її кнопкою, решту побажань беремо із запам'ятованого."""
    sid = cb.data.split(":")[1]
    it = ai.from_dict((await state.get_data()).get("ai"), now()) or ai.Intent(kind="book")
    it.service = sid
    if it.master != "any" and sid not in MASTERS[it.master]["services"]:
        it.master = "any"
    await state.update_data(ai=ai.to_dict(it))
    await show_ai_result(cb.message, cb.from_user.id, state, it)
    await cb.answer()


@router.callback_query(F.data.startswith("ai:"))
async def ai_slot_chosen(cb: CallbackQuery, state: FSMContext):
    try:
        _, sid, d, hhmm, mid = cb.data.split(":")
        assert sid in SERVICES and mid in MASTERS
    except (ValueError, AssertionError):
        return await restart(cb, state)
    await state.update_data(service=sid, master_choice=mid, day=d)
    await select_time(cb.message, cb.from_user.id, state, f"{hhmm[:2]}:{hhmm[2:]}")
    await cb.answer()


@router.callback_query(F.data == "go:book")
async def go_book(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = services_screen()
    await cb.message.answer(text, reply_markup=kb)
    await cb.answer()


@router.message()
async def fallback(msg: Message):
    await msg.answer(FALLBACK, reply_markup=main_menu(msg.from_user.id))


# ---------- запуск ----------

async def main():
    token = os.getenv("BOT_TOKEN")
    if not token:
        sys.exit("Немає BOT_TOKEN. Створіть файл .env з рядком BOT_TOKEN=ваш_токен")
    if not ADMIN_IDS:
        logging.warning("ADMIN_IDS не задано: сповіщення власнику не надсилатимуться. "
                        "Напишіть боту /myid і додайте число в .env")
    db.init()
    bot = Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    # Порядок важливий: спершу команди власника й нагадування, наприкінці — клієнтська частина.
    dp.include_routers(admin.router, reminders.router, router)
    reminder_task = asyncio.create_task(reminders.loop(bot))  # noqa: F841 (тримаємо посилання)
    logging.info("Бот запущено. Зупинити: Ctrl+C")
    await dp.start_polling(bot)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    asyncio.run(main())
