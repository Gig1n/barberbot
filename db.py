"""
База даних у файлі bookings.db (SQLite). Окремий сервер бази не потрібен.

Таблиці:
- bookings — записи клієнтів;
- blocks   — закритий час (вихідний, перерва), який власник ставить сам.
Увесь час у базі зберігається в UTC.
"""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

DB_PATH = "bookings.db"


def _raw():
    conn = sqlite3.connect(DB_PATH, isolation_level=None)  # транзакціями керуємо самі
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _conn():
    conn = _raw()
    try:
        yield conn
    finally:
        conn.close()


def _utc(dt: datetime) -> str:
    """Час у базі зберігаємо в UTC, щоб порівняння працювали навіть при переході на літній час."""
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _local(s: str, tz) -> datetime:
    return datetime.fromisoformat(s).astimezone(tz)


def _booking(row, tz) -> dict:
    d = dict(row)
    d["start_at"] = _local(row["start_at"], tz)
    d["end_at"] = _local(row["end_at"], tz)
    d["created_at"] = _local(row["created_at"], tz)
    return d


def init():
    with _conn() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS bookings (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                client_name TEXT    NOT NULL,
                phone       TEXT    NOT NULL,
                service_id  TEXT    NOT NULL,
                master_id   TEXT    NOT NULL,
                start_at    TEXT    NOT NULL,
                end_at      TEXT    NOT NULL,
                status      TEXT    NOT NULL DEFAULT 'active',  -- active / cancelled
                created_at  TEXT    NOT NULL
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS ix_master_start ON bookings(master_id, start_at)")
        # Нові колонки другого етапу. Додаємо, якщо база створена ще першою версією.
        have = {r["name"] for r in c.execute("PRAGMA table_info(bookings)")}
        for col in ("reminded_24", "reminded_2", "confirmed"):
            if col not in have:
                c.execute(f"ALTER TABLE bookings ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        c.execute("""
            CREATE TABLE IF NOT EXISTS blocks (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                master_id TEXT NOT NULL,
                start_at  TEXT NOT NULL,
                end_at    TEXT NOT NULL
            )""")


# ---------- зайнятість ----------

def busy_for(master_id: str, day_start: datetime, day_end: datetime):
    """Зайняті проміжки майстра (записи + закритий час) між day_start і day_end."""
    args = (master_id, _utc(day_end), _utc(day_start))
    with _conn() as c:
        rows = c.execute(
            "SELECT start_at, end_at FROM bookings "
            "WHERE master_id=? AND status='active' AND start_at<? AND end_at>? "
            "UNION ALL "
            "SELECT start_at, end_at FROM blocks WHERE master_id=? AND start_at<? AND end_at>?",
            args + args,
        ).fetchall()
    tz = day_start.tzinfo
    return [(_local(r["start_at"], tz), _local(r["end_at"], tz)) for r in rows]


# ---------- записи ----------

def add_booking(user_id, client_name, phone, service_id, master_id,
                start: datetime, end: datetime) -> int | None:
    """
    Зберігає запис. Повертає його id або None, якщо цей час щойно хтось зайняв.
    Перевірка й запис в одній транзакції, тому двох людей на один час не буде.
    """
    c = _raw()
    try:
        c.execute("BEGIN IMMEDIATE")
        args = (master_id, _utc(end), _utc(start))
        clash = c.execute(
            "SELECT 1 FROM bookings WHERE master_id=? AND status='active' AND start_at<? AND end_at>? "
            "UNION ALL SELECT 1 FROM blocks WHERE master_id=? AND start_at<? AND end_at>?",
            args + args,
        ).fetchone()
        if clash:
            c.execute("ROLLBACK")
            return None
        cur = c.execute(
            "INSERT INTO bookings (user_id, client_name, phone, service_id, master_id, "
            "start_at, end_at, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (user_id, client_name, phone, service_id, master_id,
             _utc(start), _utc(end), _utc(datetime.now(timezone.utc))),
        )
        c.execute("COMMIT")
        return cur.lastrowid
    finally:
        c.close()


def get(booking_id: int, tz) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()
    return _booking(r, tz) if r else None


def user_upcoming(user_id: int, now: datetime) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM bookings WHERE user_id=? AND status='active' AND start_at>? "
            "ORDER BY start_at",
            (user_id, _utc(now)),
        ).fetchall()
    return [_booking(r, now.tzinfo) for r in rows]


def day_schedule(day_start: datetime, day_end: datetime) -> list[dict]:
    """Усі активні записи за день (для власника)."""
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM bookings WHERE status='active' AND start_at>=? AND start_at<? "
            "ORDER BY start_at",
            (_utc(day_start), _utc(day_end)),
        ).fetchall()
    return [_booking(r, day_start.tzinfo) for r in rows]


def cancel(booking_id: int, user_id: int | None = None) -> bool:
    """Скасовує запис. user_id — щоб клієнт міг скасувати лише свій; None — для власника."""
    sql = "UPDATE bookings SET status='cancelled' WHERE id=? AND status='active'"
    args: tuple = (booking_id,)
    if user_id is not None:
        sql += " AND user_id=?"
        args += (user_id,)
    with _conn() as c:
        return c.execute(sql, args).rowcount == 1


def set_flag(booking_id: int, column: str):
    assert column in ("reminded_24", "reminded_2", "confirmed")
    with _conn() as c:
        c.execute(f"UPDATE bookings SET {column}=1 WHERE id=?", (booking_id,))


def due_reminders(now: datetime, hours_before: int, column: str,
                  skip_within_hours: int = 0) -> list[dict]:
    """
    Записи, яким пора надіслати нагадування за hours_before годин.
    Якщо людина записалася пізніше, ніж за стільки годин, це нагадування пропускаємо:
    дивно отримати «нагадуємо про завтра» через хвилину після запису.
    skip_within_hours: не надсилати, якщо до візиту вже менше стількох годин
    (тоді прийде ближче нагадування, і двох підряд не буде).
    """
    assert column in ("reminded_24", "reminded_2")
    window = timedelta(hours=hours_before)
    with _conn() as c:
        rows = c.execute(
            f"SELECT * FROM bookings WHERE status='active' AND {column}=0 "
            "AND start_at>? AND start_at<=?",
            (_utc(now + timedelta(hours=skip_within_hours)), _utc(now + window)),
        ).fetchall()
    out = []
    for r in rows:
        b = _booking(r, now.tzinfo)
        if b["start_at"] - b["created_at"] > window:
            out.append(b)
    return out


def last_contact(user_id: int):
    """Ім'я й телефон з останнього запису клієнта, щоб не питати вдруге."""
    with _conn() as c:
        r = c.execute(
            "SELECT client_name, phone FROM bookings WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    return (r["client_name"], r["phone"]) if r else None


# ---------- закритий час ----------

def add_block(master_id: str, start: datetime, end: datetime) -> int:
    with _conn() as c:
        return c.execute(
            "INSERT INTO blocks (master_id, start_at, end_at) VALUES (?,?,?)",
            (master_id, _utc(start), _utc(end)),
        ).lastrowid


def upcoming_blocks(now: datetime) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM blocks WHERE end_at>? ORDER BY start_at", (_utc(now),)
        ).fetchall()
    return [{"id": r["id"], "master_id": r["master_id"],
             "start_at": _local(r["start_at"], now.tzinfo),
             "end_at": _local(r["end_at"], now.tzinfo)} for r in rows]


def remove_block(block_id: int) -> bool:
    with _conn() as c:
        return c.execute("DELETE FROM blocks WHERE id=?", (block_id,)).rowcount == 1


def bookings_overlapping(master_id: str, start: datetime, end: datetime) -> list[dict]:
    """Записи, що потрапляють у проміжок (щоб попередити власника, коли він закриває час)."""
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM bookings WHERE master_id=? AND status='active' AND start_at<? AND end_at>? "
            "ORDER BY start_at",
            (master_id, _utc(end), _utc(start)),
        ).fetchall()
    return [_booking(r, start.tzinfo) for r in rows]
