"""
Розрахунок вільного часу. Окремо від бота, щоб логіку було легко перевірити.
"""
from datetime import date, datetime, time, timedelta

from config import DAYS_AHEAD, MASTERS, MIN_LEAD_MIN, SERVICES, SLOT_STEP_MIN


def _t(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def masters_for(service_id: str) -> list[str]:
    """Майстри, які роблять цю послугу."""
    return [mid for mid, m in MASTERS.items() if service_id in m["services"]]


def free_slots(master_id: str, day: date, service_id: str,
               busy: list[tuple[datetime, datetime]], now: datetime) -> list[datetime]:
    """
    Вільні моменти початку для майстра в конкретний день.
    busy: зайняті проміжки (початок, кінець) цього майстра в цей день.
    Усі datetime — з часовим поясом закладу.
    """
    hours = MASTERS[master_id]["hours"].get(day.weekday())
    if not hours:
        return []
    tz = now.tzinfo
    duration = timedelta(minutes=SERVICES[service_id][2])
    start = datetime.combine(day, _t(hours[0]), tz)
    end = datetime.combine(day, _t(hours[1]), tz)
    earliest = now + timedelta(minutes=MIN_LEAD_MIN)

    result = []
    t = start
    while t + duration <= end:
        if t >= earliest and all(t + duration <= b0 or t >= b1 for b0, b1 in busy):
            result.append(t)
        t += timedelta(minutes=SLOT_STEP_MIN)
    return result


def upcoming_days(now: datetime) -> list[date]:
    return [now.date() + timedelta(days=i) for i in range(DAYS_AHEAD)]
