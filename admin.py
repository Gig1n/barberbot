"""
Частина для власника: розклад на день і закритий час (вихідні, перерви).
Доступна лише тим, чий Telegram id вписаний в ADMIN_IDS у файлі .env.
"""
from datetime import date, datetime, time, timedelta
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

import db
from common import (ADMIN_IDS, BTN_BLOCK, BTN_TODAY, BTN_TOMORROW, TZ,
                    booking_line, day_bounds, fmt_day, is_admin, now, short_day)
from config import MASTERS, SERVICES, SLOT_STEP_MIN

router = Router()
BLOCK_DAYS_AHEAD = 14
# Кнопки й команди власника реагують лише на адмінів; для інших бот їх «не бачить».
ADMIN = F.from_user.id.in_(ADMIN_IDS)


@router.message(Command("myid"))
async def my_id(msg: Message):
    await msg.answer(
        f"Ваш Telegram id: <code>{msg.from_user.id}</code>\n\n"
        "Щоб отримувати сповіщення власника, впишіть його у файл .env:\n"
        f"<code>ADMIN_IDS={msg.from_user.id}</code>\n"
        "і перезапустіть бота."
    )


# ---------- розклад на день ----------

def schedule(d: date):
    start, end = day_bounds(d)
    rows = db.day_schedule(start, end)
    blocks = [b for b in db.upcoming_blocks(start) if b["start_at"] < end and b["end_at"] > start]

    lines = [f"📋 <b>{fmt_day(d).capitalize()}</b>"]
    if not rows:
        lines.append("\nЗаписів немає.")
    for mid, m in MASTERS.items():
        mine = [b for b in rows if b["master_id"] == mid]
        if not mine:
            continue
        lines.append(f"\n<b>{m['name']}</b>")
        for b in mine:
            mark = " 👍" if b["confirmed"] else ""
            lines.append(f"{b['start_at']:%H:%M}–{b['end_at']:%H:%M} · {SERVICES[b['service_id']][0]} — "
                         f"{escape(b['client_name'])}, {b['phone']}{mark}")
    if blocks:
        lines.append("\n⛔ <b>Закрито</b>")
        for b in blocks:
            lines.append(f"{b['start_at']:%H:%M}–{b['end_at']:%H:%M} · {MASTERS[b['master_id']]['name']}")
    if rows:
        total = sum(SERVICES[b["service_id"]][1] for b in rows)
        lines.append(f"\nУсього: {len(rows)} зап., ≈ {total} грн")
        if any(b["confirmed"] for b in rows):
            lines.append("<i>👍 — клієнт відповів «Буду» на нагадування</i>")

    kb = InlineKeyboardBuilder()
    kb.button(text="← " + short_day(d - timedelta(days=1)), callback_data=f"sch:{(d - timedelta(days=1)).isoformat()}")
    kb.button(text=short_day(d + timedelta(days=1)) + " →", callback_data=f"sch:{(d + timedelta(days=1)).isoformat()}")
    return "\n".join(lines), kb.as_markup()


@router.message(ADMIN, F.text == BTN_TODAY)
@router.message(ADMIN, Command("today"))
async def today(msg: Message):
    text, kb = schedule(now().date())
    await msg.answer(text, reply_markup=kb)


@router.message(ADMIN, F.text == BTN_TOMORROW)
@router.message(ADMIN, Command("tomorrow"))
async def tomorrow(msg: Message):
    text, kb = schedule(now().date() + timedelta(days=1))
    await msg.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("sch:"))
async def schedule_nav(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer()
    text, kb = schedule(date.fromisoformat(cb.data[4:]))
    await cb.message.edit_text(text, reply_markup=kb)
    await cb.answer()


# ---------- закритий час ----------

def hours_on(master_ids: list[str], d: date):
    """Робочий проміжок дня для вибраних майстрів (найраніший початок, найпізніший кінець)."""
    spans = [MASTERS[m]["hours"][d.weekday()] for m in master_ids if d.weekday() in MASTERS[m]["hours"]]
    if not spans:
        return None
    return min(s[0] for s in spans), max(s[1] for s in spans)


def chosen_masters(data: dict) -> list[str]:
    return list(MASTERS) if data.get("blk_master") == "all" else [data["blk_master"]]


def time_buttons(d: date, frm: str, to: str, prefix: str, include_end: bool):
    kb = InlineKeyboardBuilder()
    t = datetime.combine(d, time.fromisoformat(frm))
    end = datetime.combine(d, time.fromisoformat(to))
    while t < end or (include_end and t == end):
        kb.button(text=f"{t:%H:%M}", callback_data=f"{prefix}{t:%H:%M}")
        t += timedelta(minutes=SLOT_STEP_MIN)
    kb.adjust(4)
    return kb


def blocks_screen():
    blocks = db.upcoming_blocks(now())
    kb = InlineKeyboardBuilder()
    lines = ["⛔ <b>Закритий час</b>",
             "Тут можна позначити вихідний, лікарняний чи перерву. "
             "У цей час клієнти не зможуть записатися."]
    if blocks:
        lines.append("\nЗараз закрито (натисніть, щоб відкрити):")
        for b in blocks:
            label = (f"{short_day(b['start_at'].date())} {b['start_at']:%H:%M}–{b['end_at']:%H:%M} · "
                     f"{MASTERS[b['master_id']]['name']}")
            kb.row(InlineKeyboardButton(text="🔓 " + label, callback_data=f"blk:rm:{b['id']}"))
    kb.row(InlineKeyboardButton(text="➕ Закрити час", callback_data="blk:new"))
    return "\n".join(lines), kb.as_markup()


@router.message(ADMIN, F.text == BTN_BLOCK)
@router.message(ADMIN, Command("block"))
async def blocks_menu(msg: Message):
    text, kb = blocks_screen()
    await msg.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("blk:"))
async def blocks_flow(cb: CallbackQuery, state: FSMContext):
    if not is_admin(cb.from_user.id):
        return await cb.answer()
    _, step, *rest = cb.data.split(":", 2)
    arg = rest[0] if rest else ""
    data = await state.get_data()

    if step == "list":
        text, kb = blocks_screen()
        await cb.message.edit_text(text, reply_markup=kb)
        return await cb.answer()

    if step == "rm":
        db.remove_block(int(arg))
        text, kb = blocks_screen()
        await cb.message.edit_text(text, reply_markup=kb)
        return await cb.answer("Час відкрито")

    if step == "new":
        kb = InlineKeyboardBuilder()
        for mid, m in MASTERS.items():
            kb.button(text=m["name"], callback_data=f"blk:m:{mid}")
        kb.button(text="Усі майстри", callback_data="blk:m:all")
        kb.adjust(2)
        await cb.message.edit_text("Для кого закрити час?", reply_markup=kb.as_markup())
        return await cb.answer()

    if step == "m":
        await state.update_data(blk_master=arg)
        masters = chosen_masters({"blk_master": arg})
        kb = InlineKeyboardBuilder()
        for i in range(BLOCK_DAYS_AHEAD):
            d = now().date() + timedelta(days=i)
            if hours_on(masters, d):
                kb.button(text=short_day(d), callback_data=f"blk:d:{d.isoformat()}")
        kb.adjust(3)
        await cb.message.edit_text("Який день?", reply_markup=kb.as_markup())
        return await cb.answer()

    if not data.get("blk_master") or not data.get("blk_day") and step != "d" \
            or step == "e" and not data.get("blk_start"):
        # бот перезапускався і забув попередні кроки
        text, kb = blocks_screen()
        await cb.message.edit_text(text, reply_markup=kb)
        return await cb.answer()
    masters = chosen_masters(data)

    if step == "d":
        d = date.fromisoformat(arg)
        await state.update_data(blk_day=arg)
        frm, to = hours_on(masters, d)
        kb = time_buttons(d, frm, to, "blk:s:", include_end=False)
        kb.row(InlineKeyboardButton(text="Весь день", callback_data="blk:s:all"))
        await cb.message.edit_text(f"{fmt_day(d).capitalize()}. З якого часу закрити?",
                                   reply_markup=kb.as_markup())
        return await cb.answer()

    d = date.fromisoformat(data["blk_day"])
    frm, to = hours_on(masters, d)

    if step == "s" and arg != "all":
        await state.update_data(blk_start=arg)
        start_dt = datetime.combine(d, time.fromisoformat(arg))
        first_end = f"{start_dt + timedelta(minutes=SLOT_STEP_MIN):%H:%M}"
        kb = time_buttons(d, first_end, to, "blk:e:", include_end=True)
        await cb.message.edit_text(f"{fmt_day(d).capitalize()}, з {arg}. До якого часу?",
                                   reply_markup=kb.as_markup())
        return await cb.answer()

    # Маємо все: зберігаємо закритий час.
    if step == "s":       # весь день
        start_s, end_s = "00:00", "23:59"
    else:                 # step == "e"
        start_s, end_s = data["blk_start"], arg
    start = datetime.combine(d, time.fromisoformat(start_s), TZ)
    end = datetime.combine(d, time.fromisoformat(end_s), TZ)

    clashes = []
    for mid in masters:
        db.add_block(mid, start, end)
        clashes += db.bookings_overlapping(mid, start, end)
    await state.update_data(blk_master=None)

    who = "усіх майстрів" if len(masters) > 1 else MASTERS[masters[0]]["name_to"]
    span = "весь день" if step == "s" else f"{start_s}–{end_s}"
    text = f"⛔ Закрито для {who}: {fmt_day(d)}, {span}."
    kb = InlineKeyboardBuilder()
    if clashes:
        text += "\n\n⚠️ На цей час уже є записи. Їх не скасовано:"
        for b in clashes:
            text += f"\n• {booking_line(b)} — {escape(b['client_name'])}, {b['phone']}"
            kb.row(InlineKeyboardButton(text=f"Скасувати {b['start_at']:%H:%M} і повідомити клієнта",
                                        callback_data=f"adm:cancel:{b['id']}"))
    kb.row(InlineKeyboardButton(text="До списку закритого часу", callback_data="blk:list"))
    await cb.message.edit_text(text, reply_markup=kb.as_markup())
    await cb.answer("Збережено")


@router.callback_query(F.data.startswith("adm:cancel:"))
async def admin_cancel(cb: CallbackQuery):
    if not is_admin(cb.from_user.id):
        return await cb.answer()
    booking_id = int(cb.data.split(":")[2])
    b = db.get(booking_id, TZ)
    if not b or not db.cancel(booking_id):
        return await cb.answer("Цей запис уже скасовано")
    try:
        await cb.bot.send_message(
            b["user_id"],
            "😔 На жаль, ваш запис скасовано: майстер не зможе прийняти вас у цей час.\n\n"
            + booking_line(b) + "\n\nОберіть, будь ласка, інший час — «📅 Записатися».",
        )
    except Exception:
        pass
    await cb.answer("Скасовано, клієнта повідомлено")
    await cb.message.answer(f"Скасовано запис {fmt_day(b['start_at'].date())} о {b['start_at']:%H:%M} "
                            f"({escape(b['client_name'])}). Клієнт отримав повідомлення.")
