"""
AI-помічник: розуміє звичайний текст клієнта через Gemini.

Gemini лише розбирає, ЩО хоче людина (послуга, майстер, дні, час).
Вільні слоти рахує наш код — модель ніколи не вигадує час чи ціни.
"""
import asyncio
import json
import logging
import os
import re
import time as _time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import aiohttp

from config import BUSINESS, DAYS_AHEAD, MASTERS, SERVICES

API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_TEXT_LEN = 500
ATTEMPT_TIMEOUT_SEC = 12
ATTEMPTS = 2

# Захист ключа в публічному демо: не більше стількох AI-запитів від людини за годину.
LIMIT_PER_HOUR = 20
_usage: dict[int, list[float]] = {}

WEEKDAYS_FULL = ["понеділок", "вівторок", "середа", "четвер", "пʼятниця", "субота", "неділя"]


@dataclass
class Intent:
    kind: str = "other"                 # book / question / my_bookings / other
    service: str | None = None
    master: str = "any"
    days: list[date] = field(default_factory=list)
    time_from: str | None = None        # "18:00"
    time_to: str | None = None
    answer: str | None = None           # відповідь на питання (лише з фактів)
    new_request: bool = False           # новий запит, а не уточнення попереднього
    show_options: bool = False          # клієнт питає «коли вільно?» — показати варіанти


def enabled() -> bool:
    return bool(os.getenv("GEMINI_API_KEY"))


def allowed(user_id: int) -> bool:
    """Рахує запити користувача; False, якщо ліміт за годину вичерпано."""
    now = _time.time()
    recent = [t for t in _usage.get(user_id, []) if now - t < 3600]
    if len(recent) >= LIMIT_PER_HOUR:
        _usage[user_id] = recent
        return False
    recent.append(now)
    _usage[user_id] = recent
    return True


def _facts() -> str:
    """Усе, що модель має знати про заклад. Відповідати можна лише з цього."""
    lines = [f"Заклад: {BUSINESS['name']}. {BUSINESS['about']}",
             f"Адреса: {BUSINESS['address']}. Телефон: {BUSINESS['phone']}.", "Послуги:"]
    for sid, (name, price, dur) in SERVICES.items():
        lines.append(f"- id={sid}: {name}, {price} грн, {dur} хв")
    lines.append("Майстри:")
    for mid, m in MASTERS.items():
        hours = ", ".join(f"{WEEKDAYS_FULL[d]} {h[0]}–{h[1]}" for d, h in sorted(m["hours"].items()))
        services = ", ".join(SERVICES[s][0] for s in m["services"])
        lines.append(f"- id={mid}: {m['name']} (послуги: {services}; графік: {hours})")
    return "\n".join(lines)


def _context_text(prev: "Intent | None") -> str:
    if not prev:
        return ""
    parts = [f"послуга={prev.service or 'не вказано'}", f"майстер={prev.master}",
             "дати=" + (", ".join(d.isoformat() for d in prev.days) or "не вказано"),
             f"час з {prev.time_from or '—'} до {prev.time_to or '—'}"]
    return ("\nПопередній запит клієнта в цій розмові: " + "; ".join(parts) + ".\n"
            "Нове повідомлення може його уточнювати («а на 12?», «стрижка», «давай до Андрія»). "
            "Тоді поверни ПОВНИЙ оновлений запит: поєднай попереднє з новим, нове має пріоритет.\n")


def _prompt(text: str, now: datetime, prev: "Intent | None" = None) -> str:
    return f"""Ти — помічник барбершопу в Telegram. Розбери повідомлення клієнта.

Зараз: {WEEKDAYS_FULL[now.weekday()]}, {now:%Y-%m-%d %H:%M} (Київ).
Записатися можна на найближчі {DAYS_AHEAD} днів.

{_facts()}
{_context_text(prev)}
Поверни ЛИШЕ JSON такого вигляду:
{{
  "intent": "book" | "question" | "my_bookings" | "other",
  "service": id послуги або null,
  "master": id майстра або "any",
  "dates": ["YYYY-MM-DD", ...],
  "time_from": "HH:MM" або null,
  "time_to": "HH:MM" або null,
  "answer": текст або null,
  "new_request": true або false,
  "show_options": true або false
}}

Правила:
- "book" — людина хоче записатися (навіть якщо не назвала все). Відносні дати
  («завтра», «у пʼятницю», «на вихідних») переведи в конкретні дати. Якщо день не названо — dates = [].
- Час: «після шостої» → time_from "18:00"; «до обіду» → time_to "13:00"; «зранку» → "10:00"–"12:00";
  «ввечері» → "17:00"–"21:00"; конкретний час «о 15:30» → time_from = time_to = "15:30".
- Година без уточнення («на 6», «о 5», «на сьому») — це денний/вечірній час у межах графіка:
  1–9 → 13:00–21:00 («на 6» → "18:00»), 10–12 → як є («на 11» → "11:00"). «На пів сьомої» → "18:30".
- Послугу визнач за змістом («підстригтись» → стрижка; «стрижка і борода» → комбо). Не впевнений — null.
- "question" — питання про ціни, адресу, графік, послуги. У "answer" дай коротку ввічливу
  відповідь українською ЛИШЕ на основі фактів вище. Якщо фактів бракує — порадь зателефонувати.
- "my_bookings" — хоче подивитися, перенести чи скасувати свій запис.
- "other" — усе інше; у "answer" коротко й привітно поясни, що ти допомагаєш із записом.
- "new_request": true, якщо клієнт починає новий запит (вітається, «хочу записатися…»,
  називає іншу послугу чи майстра без звʼязку з попереднім). false — якщо уточнює попередній
  («а на 12?», «стрижка», «давай до Андрія», «так, у суботу»). Якщо попереднього запиту немає — true.
- "show_options": true, якщо клієнт питає, який час вільний, або просить варіанти
  («коли вільно?», «які є години?», «що є на завтра?»). Тоді не обирай конкретний час за нього.
- Ніколи не вигадуй ціни, послуги, знижки чи вільний час.

Повідомлення клієнта: \"\"\"{text}\"\"\""""


async def _call_gemini(prompt: str) -> str:
    key = os.getenv("GEMINI_API_KEY")
    model = os.getenv("GEMINI_MODEL") or "gemini-3.1-flash-lite"
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    # Безкоштовний ключ інколи «зависає». Не чекаємо довго — краще швидко спробувати ще раз.
    timeout = aiohttp.ClientTimeout(total=ATTEMPT_TIMEOUT_SEC)
    last_error = None
    for attempt in range(ATTEMPTS):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as s:
                async with s.post(API_URL.format(model=model), json=body,
                                  headers={"x-goog-api-key": key}) as r:
                    data = await r.json(content_type=None)
                    if r.status == 200:
                        return data["candidates"][0]["content"]["parts"][0]["text"]
                    last_error = RuntimeError(f"Gemini {r.status}: {str(data)[:300]}")
                    if r.status not in (429, 500, 502, 503, 504):
                        break  # помилка в запиті — повтор не допоможе
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            last_error = e
            logging.warning("AI: спроба %s не вдалася (%s)", attempt + 1, type(e).__name__)
        await asyncio.sleep(1)
    raise last_error or RuntimeError("Gemini не відповів")


# Коротка відповідь на питання «Яка послуга?» — розпізнаємо без AI.
_SERVICE_WORDS = [
    ("combo", r"(стриж\w*|підстриг\w*).*(бород\w*)|(бород\w*).*(стриж\w*)|комбо"),
    ("kids", r"дитяч\w*|дитин\w*|синов\w*|сина\b|малого|малому"),
    ("beard", r"бород\w*"),
    ("cut", r"стриж\w*|підстриг\w*|постриг\w*|зачіск\w*"),
]


def local_service(text: str) -> str | None:
    t = text.lower()
    for sid, pattern in _SERVICE_WORDS:
        if sid in SERVICES and re.search(pattern, t):
            return sid
    return None


def _hhmm(v) -> str | None:
    if isinstance(v, str) and re.fullmatch(r"\d{1,2}:\d{2}", v.strip()):
        h, m = map(int, v.strip().split(":"))
        if 0 <= h <= 23 and 0 <= m <= 59:
            return f"{h:02d}:{m:02d}"
    return None


def normalize(raw: dict, now: datetime) -> Intent:
    """Перевіряє відповідь моделі: усе, чого немає в нашому конфігу, відкидаємо."""
    it = Intent()
    kind = raw.get("intent")
    it.kind = kind if kind in ("book", "question", "my_bookings", "other") else "other"

    sid = raw.get("service")
    it.service = sid if sid in SERVICES else None

    mid = raw.get("master")
    it.master = mid if mid in MASTERS else "any"
    if it.service and it.master != "any" and it.service not in MASTERS[it.master]["services"]:
        it.master = "any"   # цей майстер такої послуги не робить

    first, last = now.date(), now.date() + timedelta(days=DAYS_AHEAD - 1)
    for d in raw.get("dates") or []:
        try:
            dd = date.fromisoformat(str(d))
        except ValueError:
            continue
        if first <= dd <= last and dd not in it.days:
            it.days.append(dd)
    it.days.sort()

    it.time_from, it.time_to = _hhmm(raw.get("time_from")), _hhmm(raw.get("time_to"))
    it.new_request = raw.get("new_request") is True
    it.show_options = raw.get("show_options") is True
    ans = raw.get("answer")
    it.answer = ans.strip()[:800] if isinstance(ans, str) and ans.strip() else None
    return it


async def understand(text: str, now: datetime, prev: Intent | None = None) -> Intent | None:
    """Головна функція: текст клієнта (+ попередній запит у розмові) → Intent."""
    if not enabled():
        return None
    sid = local_service(text)
    # Бот щойно спитав послугу, а клієнт відповів коротко («стрижка») — AI не потрібен.
    if prev and not prev.service and sid and len(text.split()) <= 4:
        return merge(Intent(kind="book", service=sid), prev)
    try:
        raw_text = await _call_gemini(_prompt(text[:MAX_TEXT_LEN], now, prev))
        raw_text = raw_text.strip().removeprefix("```json").removeprefix("```").removesuffix("```")
        raw = json.loads(raw_text)
        if isinstance(raw, list) and raw:
            raw = raw[0]
        it = normalize(raw, now)
    except Exception as e:
        logging.warning("AI: не вдалося розібрати повідомлення: %r", e)
        # Запасний варіант: у тексті є назва послуги — продовжуємо запис і без AI.
        if sid:
            return merge(Intent(kind="book", service=sid), prev)
        return None
    return merge(it, prev)


def merge(new: Intent, prev: Intent | None) -> Intent:
    """Страховка поверх моделі: чого немає в новому запиті, беремо з попереднього."""
    if not prev or new.kind != "book" or new.new_request:
        return new   # новий запит — старі побажання не підтягуємо
    new.service = new.service or prev.service
    if new.master == "any" and prev.master != "any":
        new.master = prev.master
    if new.service and new.master != "any" and new.service not in MASTERS[new.master]["services"]:
        new.master = "any"
    if not new.days:
        new.days = list(prev.days)
    if not new.time_from and not new.time_to:
        new.time_from, new.time_to = prev.time_from, prev.time_to
    return new


# Контекст розмови зберігаємо у стані бота як словник; через 30 хв він «забувається».
CONTEXT_TTL_SEC = 30 * 60


def to_dict(it: Intent) -> dict:
    return {"service": it.service, "master": it.master, "days": [d.isoformat() for d in it.days],
            "time_from": it.time_from, "time_to": it.time_to, "ts": _time.time()}


def from_dict(d: dict | None, now: datetime) -> Intent | None:
    if not d or _time.time() - d.get("ts", 0) > CONTEXT_TTL_SEC:
        return None
    days = [date.fromisoformat(x) for x in d.get("days", [])]
    return Intent(kind="book", service=d.get("service"), master=d.get("master") or "any",
                  days=[x for x in days if x >= now.date()],
                  time_from=d.get("time_from"), time_to=d.get("time_to"))


def pick_slots(free_by_day: dict[date, dict[str, str]], it: Intent, limit: int = 8):
    """
    З усіх вільних слотів обирає ті, що підходять під побажання.
    Повертає (список (день, час, майстер), чи_точний_збіг).
    """
    def mins(hhmm: str) -> int:
        h, m = map(int, hhmm.split(":"))
        return h * 60 + m

    lo = mins(it.time_from) if it.time_from else 0
    hi = mins(it.time_to) if it.time_to else 24 * 60
    exact_time = it.time_from and it.time_from == it.time_to

    all_slots = [(d, t, mid) for d, slots in sorted(free_by_day.items()) for t, mid in slots.items()]
    if exact_time:
        matched = [s for s in all_slots if s[1] == it.time_from]
    else:
        matched = [s for s in all_slots if lo <= mins(s[1]) < hi]
    if matched:
        return matched[:limit], True

    # Точного збігу немає — показуємо найближчі за часом до побажання.
    target = lo if it.time_from else (hi if it.time_to else 0)
    nearest = sorted(all_slots, key=lambda s: (abs(mins(s[1]) - target), s[0]))
    return sorted(nearest[:limit], key=lambda s: (s[0], s[1])), False
