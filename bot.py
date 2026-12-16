"""
Telegram-бот записи клиентов к частному мастеру (парикмахер / массажист / репетитор).
Стек: Python 3.11+, pyTelegramBotAPI (telebot), PostgreSQL (Neon.tech).
Запуск: 
TOKEN="ТВОЙ_ТОКЕН_ОТ_BOTFATHER" ADMIN_ID="ТВОЙ_TELEGRAM_ID" python main.py   (или через файл .env рядом с main.py)
"""

import io
import os
import re
import html
import time
import logging
import threading
from types import SimpleNamespace
import schedule
import pytz
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import psycopg2
import psycopg2.extras

import telebot
from telebot import types

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_OK = True
except Exception:
    PIL_OK = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(BASE_DIR, "fonts")
last_portfolio_msg = {}

# ==========================================================
#                    0. ЗАГРУЗКА НАСТРОЕК
# ==========================================================

def load_env_file(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except Exception as exc:
        print(f"[WARN] Не удалось прочитать {path}: {exc}")


load_env_file()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("booking-bot")

try:
    from logging.handlers import RotatingFileHandler

    LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.log")
    _file_handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3,
                                        encoding="utf-8")
    _file_handler.setFormatter(logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(_file_handler)
except Exception as exc:
    LOG_FILE = ""
    print(f"[WARN] Файловый лог недоступен: {exc}")


def env_int(name: str, default: int = 0) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Переменная %s='%s' не является числом, использую %s", name, raw, default)
        return default


TOKEN = os.getenv("TOKEN", "ВАШ_ТОКЕН")
if not TOKEN or TOKEN == "ВАШ_ТОКЕН":
    raise SystemExit(
        "\n❌ ОШИБКА ЗАПУСКА: не задан TOKEN.\n"
        "   Добавь переменную окружения TOKEN на Render или в файл .env\n"
    )

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
if not DATABASE_URL:
    raise SystemExit(
        "\n❌ ОШИБКА ЗАПУСКА: не задан DATABASE_URL.\n"
        "   Получи строку подключения на neon.tech и добавь её в переменные Render.\n"
    )

ADMIN_ID = env_int("ADMIN_ID", 0)
if ADMIN_ID == 0:
    logger.warning("ADMIN_ID не задан — админ-панель и уведомления мастеру будут отключены!")

TZ_OFFSET = env_int("TZ_OFFSET", 3)
LOCAL_TZ = timezone(timedelta(hours=TZ_OFFSET))
MASTER_NAME = os.getenv("MASTER_NAME", "")
MASTER_CONTACT = os.getenv("MASTER_CONTACT", "").strip()

bot = telebot.TeleBot(TOKEN, parse_mode="HTML", threaded=True)

BTN_BOOK = "📅 Записаться"
BTN_MY = "📋 Мои записи"
BTN_CANCEL = "❌ Отменить запись"
BTN_ADMIN = "⚙️ Админ-панель"
BTN_PORTFOLIO = "📁 Портфолио"
BTN_FAQ = "💬 Вопросы и связь"

MASTER_COMMANDS = (
    ("add_photo", "добавить фото в портфолио"),
    ("del_photo", "удалить фото из портфолио"),
    ("broadcast", "рассылка клиентам"),
    ("myid", "узнать свой Telegram ID"),
    ("my_q", "посмотреть вопросы клиентов"),
    ("edit_faq", "изменить текст вопросы и связь"),
)


def master_commands_text() -> str:
    return "\n".join(
        f"🔹 <b>/{name}</b> - {description}"
        for name, description in MASTER_COMMANDS
    )

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
MAX_MSG_LEN = 3500

STUDIO_NAME = (os.getenv("STUDIO_NAME") or "Beauty Studio").strip() or "Beauty Studio"
STUDIO_ADDRESS = (os.getenv("STUDIO_ADDRESS") or "Махачкала, просп. Имама Шамиля, 93").strip()
STUDIO_HOURS = (os.getenv("STUDIO_HOURS") or "ежедневно 9:00–19:00").strip()
STUDIO_CONTACT = (os.getenv("STUDIO_CONTACT") or "Telegram: @Yumiii3_3").strip()
COVER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cover.jpg")


# ==========================================================
#                    1. РАБОТА С БАЗОЙ PostgreSQL
# ==========================================================

@contextmanager
def get_conn():
    conn = psycopg2.connect(DATABASE_URL)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def q_all(sql: str, params: tuple = ()) -> list:
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params)
                return cur.fetchall()
    except Exception as exc:
        logger.exception("Ошибка q_all: %s | SQL=%s", exc, sql)
        return []


def q_one(sql: str, params: tuple = ()):
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params)
                return cur.fetchone()
    except Exception as exc:
        logger.exception("Ошибка q_one: %s | SQL=%s", exc, sql)
        return None


def q_exec(sql: str, params: tuple = ()) -> int:
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.rowcount
    except Exception as exc:
        logger.exception("Ошибка q_exec: %s | SQL=%s", exc, sql)
        return -1


def _ensure_slots_unique_index(cur) -> bool:
    """Create the slot uniqueness index without poisoning init_db's transaction."""
    cur.execute("SAVEPOINT slots_unique_index")
    try:
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_slots_unique "
            "ON slots (service_id, date, time)"
        )
        cur.execute("RELEASE SAVEPOINT slots_unique_index")
        return True
    except Exception as exc:
        cur.execute("ROLLBACK TO SAVEPOINT slots_unique_index")
        cur.execute("RELEASE SAVEPOINT slots_unique_index")
        logger.warning(
            "Не удалось создать уникальный индекс слотов. "
            "Проверь дубликаты (service_id, date, time); записи автоматически не удалялись: %s",
            exc,
        )
        return False


def init_db() -> None:
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS services (
                        id       SERIAL PRIMARY KEY,
                        name     TEXT    NOT NULL,
                        duration INTEGER NOT NULL DEFAULT 60,
                        price    INTEGER NOT NULL DEFAULT 0,
                        break_min INTEGER NOT NULL DEFAULT 0
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS slots (
                        id          SERIAL PRIMARY KEY,
                        service_id  INTEGER NOT NULL,
                        date        TEXT    NOT NULL,
                        time        TEXT    NOT NULL,
                        is_booked   INTEGER NOT NULL DEFAULT 0,
                        client_id   BIGINT,
                        client_name TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS clients (
                        user_id  BIGINT PRIMARY KEY,
                        name     TEXT,
                        username TEXT,
                        notes    TEXT NOT NULL DEFAULT ''
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS portfolio (
                        id SERIAL PRIMARY KEY,
                        master_id BIGINT NOT NULL,
                        file_id TEXT NOT NULL,
                        caption TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS reminders (
                        id SERIAL PRIMARY KEY,
                        user_id BIGINT NOT NULL,
                        text TEXT NOT NULL,
                        remind_time TEXT NOT NULL,
                        is_sent INTEGER NOT NULL DEFAULT 0
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS cancellations (
                        id SERIAL PRIMARY KEY,
                        slot_id BIGINT,
                        user_id BIGINT NOT NULL,
                        client_name TEXT,
                        service_name TEXT,
                        price INTEGER,
                        date TEXT,
                        time TEXT,
                        cancelled_at TEXT NOT NULL
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS chat_screens (
                        chat_id    BIGINT PRIMARY KEY,
                        message_id BIGINT NOT NULL,
                        is_photo   BOOLEAN NOT NULL DEFAULT FALSE,
                        updated_at TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS config (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS questions (
                        id SERIAL PRIMARY KEY,
                        user_id BIGINT NOT NULL,
                        question_text TEXT NOT NULL,
                        answer_text TEXT,
                        is_answered INTEGER DEFAULT 0,
                        created_at TEXT NOT NULL,
                        confirmation_message_id BIGINT
                    )
                """)
                cur.execute("""
                    INSERT INTO config (key, value) VALUES ('faq_text',
                        '💬 Вопросы и связь\n\nНапишите прямо в этот чат, и мастер ответит, как только освободится.\n\n<b>Часто спрашивают:</b>\n• можно ли с дизайном? — да\n• можно ли раньше/позже? — если есть окно, бот покажет\n• можно ли перенести запись? — да, через «Мои записи» или сообщением мастеру')
                    ON CONFLICT (key) DO NOTHING
                """)
                for table, column in (
                    ("slots", "client_id"),
                    ("clients", "user_id"),
                    ("portfolio", "master_id"),
                    ("reminders", "user_id"),
                    ("questions", "user_id"),
                ):
                    cur.execute("SAVEPOINT migr_id")
                    try:
                        cur.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE BIGINT")
                        cur.execute("RELEASE SAVEPOINT migr_id")
                        logger.info("Миграция %s.%s → BIGINT: ок", table, column)
                    except Exception as exc:
                        cur.execute("ROLLBACK TO SAVEPOINT migr_id")
                        logger.warning("Миграция %s.%s → BIGINT: %s", table, column, exc)
                cur.execute("SAVEPOINT migr_break")
                try:
                    cur.execute("ALTER TABLE services ADD COLUMN IF NOT EXISTS break_min INTEGER NOT NULL DEFAULT 0")
                    cur.execute("RELEASE SAVEPOINT migr_break")
                    logger.info("Миграция services.break_min: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_break")
                    logger.warning("Миграция services.break_min: %s", exc)
                cur.execute("SAVEPOINT migr_notes")
                try:
                    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS notes TEXT NOT NULL DEFAULT ''")
                    cur.execute("RELEASE SAVEPOINT migr_notes")
                    logger.info("Миграция clients.notes: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_notes")
                    logger.warning("Миграция clients.notes: %s", exc)
                cur.execute("SAVEPOINT migr_black")
                try:
                    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS is_blacklisted BOOLEAN NOT NULL DEFAULT FALSE")
                    cur.execute("RELEASE SAVEPOINT migr_black")
                    logger.info("Миграция clients.is_blacklisted: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_black")
                    logger.warning("Миграция clients.is_blacklisted: %s", exc)
                cur.execute("SAVEPOINT migr_rslot")
                try:
                    cur.execute("ALTER TABLE reminders ADD COLUMN IF NOT EXISTS slot_id BIGINT")
                    cur.execute("RELEASE SAVEPOINT migr_rslot")
                    logger.info("Миграция reminders.slot_id: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_rslot")
                    logger.warning("Миграция reminders.slot_id: %s", exc)
                cur.execute("SAVEPOINT migr_rkind")
                try:
                    cur.execute("ALTER TABLE reminders ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'plain'")
                    cur.execute("RELEASE SAVEPOINT migr_rkind")
                    logger.info("Миграция reminders.kind: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_rkind")
                    logger.warning("Миграция reminders.kind: %s", exc)
                cur.execute("SAVEPOINT migr_qconf")
                try:
                    cur.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS confirmation_message_id BIGINT")
                    cur.execute("RELEASE SAVEPOINT migr_qconf")
                    logger.info("Миграция questions.confirmation_message_id: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_qconf")
                    logger.warning("Миграция questions.confirmation_message_id: %s", exc)
                cur.execute("DELETE FROM reminders WHERE is_sent = 0 AND length(remind_time) <> 16")
                if cur.rowcount:
                    logger.info("Очищено старых напоминаний: %s", cur.rowcount)
                cur.execute("CREATE INDEX IF NOT EXISTS idx_slots_lookup ON slots (service_id, date, is_booked)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_slots_client ON slots (client_id, is_booked)")
                _ensure_slots_unique_index(cur)
                for index_sql in (
                    "CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders (is_sent, remind_time)",
                    "CREATE INDEX IF NOT EXISTS idx_cancel_user ON cancellations (user_id, date)",
                ):
                    cur.execute("SAVEPOINT migr_idx")
                    try:
                        cur.execute(index_sql)
                        cur.execute("RELEASE SAVEPOINT migr_idx")
                        logger.info("Индекс готов: %s", index_sql.split(" ON ")[-1])
                    except Exception as exc:
                        cur.execute("ROLLBACK TO SAVEPOINT migr_idx")
                        logger.warning("Индекс не создан (%s): %s", index_sql, exc)
        logger.info("База данных PostgreSQL готова")
    except Exception as exc:
        logger.exception("КРИТИЧЕСКАЯ ошибка init_db: %s", exc)
        alert_admin_error("Инициализация базы", exc)
        raise


# ==========================================================
#                    2. УТИЛИТЫ
# ==========================================================

def esc(text) -> str:
    return html.escape(str(text if text is not None else ""))


def now_local() -> datetime:
    return datetime.now(LOCAL_TZ)


def today_str() -> str:
    return now_local().strftime("%Y-%m-%d")


def time_str() -> str:
    return now_local().strftime("%H:%M")


def hm_to_min(hm) -> int:
    parts = str(hm or "0:0").split(":")
    return int(parts[0]) * 60 + int(parts[1])


def fmt_date(date_iso: str) -> str:
    try:
        d = datetime.strptime(date_iso, "%Y-%m-%d")
        return f"{d.strftime('%d.%m.%Y')} ({WEEKDAYS[d.weekday()]})"
    except Exception:
        return str(date_iso)


def fmt_date_short(date_iso: str) -> str:
    try:
        d = datetime.strptime(date_iso, "%Y-%m-%d")
        return f"{d.strftime('%d.%m')} {WEEKDAYS[d.weekday()]}"
    except Exception:
        return str(date_iso)


def fmt_price(value) -> str:
    try:
        amount = int(value or 0)
    except (TypeError, ValueError):
        amount = 0
    return f"{amount:,}".replace(",", " ") + " ₽"


def plural_ru(n, one: str, few: str, many: str) -> str:
    try:
        n = abs(int(n))
    except (TypeError, ValueError):
        n = 0
    tail = n % 100
    if 11 <= tail <= 14:
        return many
    tail %= 10
    if tail == 1:
        return one
    if 2 <= tail <= 4:
        return few
    return many


def btn_text(value, limit: int = 60) -> str:
    return str(value or "").replace("\n", " ").replace("\r", " ").strip()[:limit]


def booking_status(date_iso: str, time_hm: str) -> str:
    try:
        moment = datetime.strptime(f"{date_iso} {time_hm}", "%Y-%m-%d %H:%M")
        delta = moment - now_local().replace(tzinfo=None)
        if timedelta(0) <= delta <= timedelta(hours=24):
            return "⏳ Скоро"
    except (TypeError, ValueError):
        pass
    return "✅ Подтверждена"


def days_left_text(date_iso: str) -> str:
    try:
        moment = datetime.strptime(date_iso, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return ""
    delta = (moment - now_local().date()).days
    if delta == 0:
        return "сегодня"
    if delta == 1:
        return "завтра"
    if delta < 0:
        return ""
    if 10 <= delta % 100 <= 20:
        word = "дней"
    elif delta % 10 == 1:
        word = "день"
    elif 2 <= delta % 10 <= 4:
        word = "дня"
    else:
        word = "дней"
    return f"через {delta} {word}"


MOVE_CUTOFF_HOURS = 2


def can_move(slot) -> bool:
    """Перенос разрешён, пока до записи остаётся не меньше 2 часов."""
    try:
        moment = datetime.strptime(f"{slot['date']} {slot['time']}", "%Y-%m-%d %H:%M")
    except (KeyError, TypeError, ValueError):
        return False
    return now_local().replace(tzinfo=None) <= moment - timedelta(hours=MOVE_CUTOFF_HOURS)


def date_button_label(date_iso: str, count: int) -> str:
    try:
        d = datetime.strptime(date_iso, "%Y-%m-%d")
    except (TypeError, ValueError):
        return f"{date_iso} · {count}"
    tomorrow = (now_local() + timedelta(days=1)).strftime("%Y-%m-%d")
    if date_iso == today_str():
        prefix = "Сегодня"
    elif date_iso == tomorrow:
        prefix = "Завтра"
    else:
        prefix = f"{WEEKDAYS[d.weekday()]}, {d.strftime('%d.%m')}"
    return f"{prefix} · {count}"


def parse_date_input(text: str):
    raw = (text or "").strip().lower().replace("/", ".")
    today = now_local().date()
    if raw in ("сегодня", "today"):
        return today.isoformat()
    if raw in ("завтра", "tomorrow"):
        return (today + timedelta(days=1)).isoformat()
    if raw in ("послезавтра",):
        return (today + timedelta(days=2)).isoformat()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%d.%m"):
        try:
            parsed = datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
        if fmt == "%d.%m":
            parsed = parsed.replace(year=today.year)
            if parsed < today:
                parsed = parsed.replace(year=today.year + 1)
        return parsed.isoformat()
    return None


def parse_times_input(text: str):
    parts = [p for p in re.split(r"[,;\s]+", (text or "").strip()) if p]
    good, bad = [], []
    for part in parts:
        candidate = part.replace(".", ":").replace("-", ":")
        try:
            good.append(datetime.strptime(candidate, "%H:%M").strftime("%H:%M"))
        except ValueError:
            bad.append(part)
    unique = list(dict.fromkeys(good))
    return unique, bad


MAX_GEN_SLOTS = 400


def norm_time(part: str):
    p = (part or "").strip().replace(".", ":")
    if p.isdigit():
        p = f"{int(p):02d}:00" if len(p) <= 2 else p
    try:
        return datetime.strptime(p, "%H:%M").strftime("%H:%M")
    except ValueError:
        return None


def parse_hours_range(text: str):
    raw = (text or "").strip().lower().replace(" ", "")
    for dash in ("—", "–", "..", "до"):
        raw = raw.replace(dash, "-")
    parts = [p for p in raw.split("-") if p]
    if len(parts) != 2:
        return None
    start, end = norm_time(parts[0]), norm_time(parts[1])
    if not start or not end or start >= end:
        return None
    return start, end


def generate_slots(service_id: int, start_hm: str, end_hm: str,
                   break_min: int, days: int, only_weekdays: bool = False):
    service = get_service(service_id)
    duration = int((service or {}).get("duration") or 0)
    if duration <= 0:
        return 0, 0, 0, False
    step_min = duration + max(0, int(break_min))
    t_start = datetime.strptime(start_hm, "%H:%M")
    t_end = datetime.strptime(end_hm, "%H:%M")
    today = now_local().date()
    now_hm = time_str()

    rows, days_used, capped = [], 0, False
    for offset in range(days):
        day = today + timedelta(days=offset)
        if only_weekdays and day.weekday() >= 5:
            continue
        day_iso = day.isoformat()
        added_today = False
        times = []
        cur = t_start
        while cur + timedelta(minutes=duration) <= t_end:
            times.append(cur.strftime("%H:%M"))
            cur += timedelta(minutes=step_min)
        # Добавляем слот у конца рабочего дня только если он сохраняет
        # полный интервал duration + break после предыдущего слота.
        final_slot = t_end - timedelta(minutes=duration)
        if final_slot >= t_start:
            final_hm = final_slot.strftime("%H:%M")
            if final_hm not in times:
                last_start = (
                    datetime.strptime(times[-1], "%H:%M") if times else None
                )
                if last_start is None or final_slot >= last_start + timedelta(minutes=step_min):
                    times.append(final_hm)
        for hm in times:
            if day == today and hm <= now_hm:
                continue
            if len(rows) >= MAX_GEN_SLOTS:
                capped = True
                break
            rows.append((service_id, day_iso, hm))
            added_today = True
        if added_today:
            days_used += 1
        if capped:
            break

    if not rows:
        return 0, 0, 0, capped

    dates = sorted({r[1] for r in rows})
    marks = ",".join(["%s"] * len(dates))
    existing = {
        (r["date"], r["time"])
        for r in q_all(f"SELECT date, time FROM slots WHERE service_id = %s AND date IN ({marks})",
                       (service_id, *dates))
    }
    fresh = [r for r in rows if (r[1], r[2]) not in existing]
    skipped = len(rows) - len(fresh)
    if not fresh:
        return 0, skipped, days_used, capped
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO slots (service_id, date, time, is_booked) VALUES (%s,%s,%s,0) "
                    "ON CONFLICT DO NOTHING",
                    fresh,
                )
        logger.info("Генерация: сервис=%s длительность=%s перерыв=%s создано=%s пропущено=%s",
                    service_id, duration, break_min, len(fresh), skipped)
        return len(fresh), skipped, days_used, capped
    except Exception as exc:
        logger.exception("Ошибка генерации слотов: %s", exc)
        return 0, skipped, days_used, capped


def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID


def safe_send(chat_id: int, text: str, reply_markup=None):
    try:
        if len(text) <= MAX_MSG_LEN:
            return bot.send_message(chat_id, text, reply_markup=reply_markup)
        chunks, buf = [], ""
        for line in text.split("\n"):
            if len(buf) + len(line) + 1 > MAX_MSG_LEN:
                chunks.append(buf)
                buf = ""
            buf += line + "\n"
        if buf:
            chunks.append(buf)
        last = None
        for i, chunk in enumerate(chunks):
            last = bot.send_message(chat_id, chunk, reply_markup=reply_markup if i == len(chunks) - 1 else None)
        return last
    except Exception as exc:
        logger.error("Не удалось отправить сообщение в %s: %s", chat_id, exc)
        return None


_screens = {}
_photo_screens = {}
_cover_messages = {}
_portfolio_messages = {}
_user_inputs = {}
_question_prompts = {}


def _message_id(value):
    if value is None:
        return None
    if hasattr(value, "message_id"):
        value = value.message_id
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _track_id(store: dict, chat_id: int, value) -> None:
    message_id = _message_id(value)
    if not message_id:
        return
    ids = store.setdefault(chat_id, [])
    if message_id not in ids:
        ids.append(message_id)


def _pop_id(store: dict, chat_id: int):
    value = store.pop(chat_id, None)
    return _message_id(value)


def _pop_ids(store: dict, chat_id: int):
    """Извлекает все ID из хранилища, поддерживая одиночные ID и списки."""
    value = store.pop(chat_id, None)
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [mid for item in value if (mid := _message_id(item))]
    mid = _message_id(value)
    return [mid] if mid else []


def _safe_delete(chat_id: int, message_id) -> None:
    message_id = _message_id(message_id)
    if not message_id:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except Exception as exc:
        logger.debug("Не удалось удалить сообщение %s в %s: %s", message_id, chat_id, exc)


def _screen_id(chat_id: int):
    """Текущий экран чата. Поднимается из базы после перезапуска бота."""
    if chat_id in _screens:
        return _screens[chat_id]
    row = q_one("SELECT message_id, is_photo FROM chat_screens WHERE chat_id = %s", (chat_id,))
    if not row:
        return None
    _screens[chat_id] = row["message_id"]
    if row["is_photo"]:
        _photo_screens[chat_id] = row["message_id"]
    return row["message_id"]


def _screen_is_photo(chat_id: int) -> bool:
    mid = _screen_id(chat_id)
    return bool(mid) and _photo_screens.get(chat_id) == mid


def _screen_clear(chat_id: int):
    mid = _screen_id(chat_id)
    _screens.pop(chat_id, None)
    _photo_screens.pop(chat_id, None)
    q_exec("DELETE FROM chat_screens WHERE chat_id = %s", (chat_id,))
    return mid


def _remember_id(chat_id: int, message_id, photo: bool = False) -> None:
    mid = _message_id(message_id)
    if not mid:
        return
    _screens[chat_id] = mid
    if photo:
        _photo_screens[chat_id] = mid
    else:
        _photo_screens.pop(chat_id, None)
    q_exec("""
        INSERT INTO chat_screens (chat_id, message_id, is_photo, updated_at)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (chat_id) DO UPDATE
        SET message_id = excluded.message_id,
            is_photo = excluded.is_photo,
            updated_at = excluded.updated_at
    """, (chat_id, mid, bool(photo), now_local().strftime("%Y-%m-%d %H:%M")))


def _drop_prompt(chat_id: int, message_id) -> None:
    """Удаляет приглашение, если его не перепишет send_screen."""
    mid = _message_id(message_id)
    if not mid or _message_id(_screen_id(chat_id)) == mid:
        return
    _safe_delete(chat_id, mid)


def _delete_ids(chat_id: int, ids) -> None:
    seen = set()
    for value in ids:
        message_id = _message_id(value)
        if not message_id or message_id in seen:
            continue
        seen.add(message_id)
        _safe_delete(chat_id, message_id)


def _delete_user_inputs(chat_id: int) -> None:
    _delete_ids(chat_id, _user_inputs.pop(chat_id, []))


def _drop_tap(message) -> None:
    """Убирает нажатие кнопки нижнего меню из чата (в приватном чате — до 48 часов)."""
    chat = getattr(message, "chat", None)
    if chat is None or getattr(chat, "type", "private") != "private":
        return
    _safe_delete(chat.id, getattr(message, "message_id", None))


def _drop_input(message) -> None:
    """Убирает ввод клиента или мастера из чата (только приватный чат)."""
    chat = getattr(message, "chat", None)
    if chat is None or getattr(chat, "type", "private") != "private":
        return
    _safe_delete(chat.id, getattr(message, "message_id", None))


def _drop_question_prompt(chat_id: int) -> None:
    """Убирает все приглашения написать вопрос, если клиент ушёл в другой раздел."""
    _delete_ids(chat_id, _pop_ids(_question_prompts, chat_id))


def _clear_active(chat_id: int) -> None:
    ids = []
    ids.extend(_user_inputs.pop(chat_id, []))
    ids.extend(_portfolio_messages.pop(chat_id, []))
    ids.extend(_pop_ids(_cover_messages, chat_id))
    ids.extend(_pop_ids(_question_prompts, chat_id))
    ids.append(_screen_clear(chat_id))
    _delete_ids(chat_id, ids)


def _cleanup_question(chat_id: int, keep_message_id, extra_user_message_id=None) -> None:
    ids = list(_user_inputs.pop(chat_id, []))
    if extra_user_message_id:
        ids.append(extra_user_message_id)
    ids.extend(_pop_ids(_question_prompts, chat_id))
    old_screen = _screen_clear(chat_id)
    keep = _message_id(keep_message_id)
    if old_screen and _message_id(old_screen) != keep:
        ids.append(old_screen)
    if keep:
        _remember_id(chat_id, keep)
    _delete_ids(chat_id, ids)


def _remember_screen(chat_id: int, message, photo: bool = False) -> None:
    if message is None:
        return
    _remember_id(chat_id, getattr(message, "message_id", None), photo)


def send_screen(chat_id: int, text: str, reply_markup=None):
    _drop_question_prompt(chat_id)
    if isinstance(reply_markup, (types.ReplyKeyboardMarkup, types.ReplyKeyboardRemove, types.ForceReply)):
        old_id = _message_id(_screen_id(chat_id))
        message = safe_send(chat_id, text, reply_markup)
        if message and old_id and old_id != message.message_id:
            _safe_delete(chat_id, old_id)
        _remember_screen(chat_id, message)
        return message
    message_id = _message_id(_screen_id(chat_id))
    if message_id and _screen_is_photo(chat_id):
        _safe_delete(chat_id, message_id)
        _screen_clear(chat_id)
        message_id = None
    if message_id:
        try:
            message = bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup,
            )
            _remember_screen(chat_id, message)
            return message
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return None
            logger.debug("Не удалось изменить экран (%s), отправляю новое сообщение", exc)
    message = safe_send(chat_id, text, reply_markup)
    _remember_screen(chat_id, message)
    return message


def safe_edit(call, text: str, reply_markup=None):
    try:
        message = bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=text,
            reply_markup=reply_markup,
        )
        _remember_screen(call.message.chat.id, message)
        return message
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return None
        logger.debug("edit_message_text не удался (%s), отправляю новое сообщение", exc)
        chat_id = call.message.chat.id
        old_id = getattr(call.message, "message_id", None)
        _screen_id(chat_id)
        if old_id and _photo_screens.get(chat_id) == old_id:
            _safe_delete(chat_id, old_id)
            _screen_clear(chat_id)
        message = safe_send(chat_id, text, reply_markup)
        _remember_screen(chat_id, message)
        return message


def _call_screen(call, text: str, reply_markup=None):
    """Ответ на нажатие кнопки: картинку убираем, текстовый экран правим."""
    msg = getattr(call, "message", None)
    if msg is not None and (getattr(msg, "photo", None) or getattr(msg, "document", None)
                            or getattr(msg, "video", None)):
        chat_id = msg.chat.id
        _safe_delete(chat_id, msg.message_id)
        if _message_id(_screen_id(chat_id)) == _message_id(msg.message_id):
            _screen_clear(chat_id)
        return send_screen(chat_id, text, reply_markup)
    return safe_edit(call, text, reply_markup)


# ==========================================================
#                2.1. БАННЕРЫ ЗАПИСИ (Pillow)
# ==========================================================

BANNER_W = 900
_BANNER_BG = "#f6eddd"
_BANNER_CARD = "#fffdf7"
_BANNER_BORDER = "#e0cbaa"
_BANNER_INK = "#282320"
_BANNER_MUTED = "#73665c"
_BANNER_GOLD = "#b08a52"
_BANNER_GREEN = "#3f8f69"
_BANNER_GREEN_BG = "#eef6f0"
_BANNER_GREEN_BORDER = "#bcd9c6"
_BANNER_RULE = "#ecdfc9"


def _banner_font(name, size):
    if not PIL_OK:
        return None
    for base in (FONT_DIR, "/usr/share/fonts/truetype/dejavu"):
        path = os.path.join(base, name)
        if os.path.exists(path):
            try:
                font = ImageFont.truetype(path, size)
                if "Lora" in name:
                    try:
                        font.set_variation_by_name("Bold")
                    except Exception:
                        pass
                return font
            except Exception:
                continue
    if name.startswith("Lora"):
        return _banner_font("DejaVuSerif-Bold.ttf", size)
    return None


def _banner_tw(draw, text, font):
    box = draw.textbbox((0, 0), str(text), font=font)
    return box[2] - box[0]


def _banner_wrap(draw, text, font, max_w):
    lines, cur = [], ""
    for word in str(text).split():
        probe = (cur + " " + word).strip()
        if not cur or _banner_tw(draw, probe, font) <= max_w:
            cur = probe
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _banner_canvas(height):
    img = Image.new("RGB", (BANNER_W, height), _BANNER_BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([40, 40, BANNER_W - 40, height - 40], radius=44,
                           fill=_BANNER_CARD, outline=_BANNER_BORDER, width=2)
    return img, draw


def _banner_check(draw, cy, r=36):
    cx = BANNER_W // 2
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=_BANNER_GREEN_BG,
                 outline=_BANNER_GREEN_BORDER, width=2)
    draw.line([(cx - 15, cy + 1), (cx - 4, cy + 12), (cx + 16, cy - 12)],
              fill=_BANNER_GREEN, width=5, joint="curve")


def _banner_center(draw, text, font, y, fill=None):
    draw.text(((BANNER_W - _banner_tw(draw, text, font)) // 2, y),
              str(text), font=font, fill=fill or _BANNER_INK)


def _banner_rows(draw, y, rows, label_font, value_font, pad=64):
    for label, value in rows:
        draw.text((pad, y), str(label), font=label_font, fill=_BANNER_MUTED)
        draw.text((BANNER_W - pad - _banner_tw(draw, value, value_font), y),
                  str(value), font=value_font, fill=_BANNER_INK)
        y += 44
    return y


def _banner_bytes(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    buf.name = "booking.png"
    return buf


def render_success_banner(master, service, date_line, price, code, name=""):
    if not PIL_OK:
        return None
    sub_f = _banner_font("DejaVuSans.ttf", 26)
    code_f = _banner_font("Lora-Bold.ttf", 30)
    if not (sub_f and code_f):
        return None

    name_clean = " ".join((name or "").split())
    if len(name_clean) > 24:
        cut = name_clean[:23]
        if " " in cut:
            cut = cut[:cut.rfind(" ")]
        name_clean = cut.rstrip() + "…"
    title = f"{name_clean}, всё готово!" if name_clean else "Готово! Ты записан(а)"

    measure = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    title_f = None
    for size in (40, 36, 32, 28, 26):
        font = _banner_font("Lora-Bold.ttf", size)
        if font and _banner_tw(measure, title, font) <= BANNER_W - 150:
            title_f = font
            break
    if not title_f:
        title_f = _banner_font("Lora-Bold.ttf", 26)
    if not title_f:
        return None

    img, draw = _banner_canvas(600)
    _banner_check(draw, 128)
    _banner_center(draw, title, title_f, 188)
    _banner_center(draw, f"к {master} · {service}", sub_f, 252, _BANNER_MUTED)
    draw.line([(90, 318), (BANNER_W - 90, 318)], fill=_BANNER_RULE, width=1)
    _banner_center(draw, date_line, sub_f, 350)
    _banner_center(draw, price, sub_f, 394)
    _banner_center(draw, code, code_f, 456)
    return _banner_bytes(img)


def render_reminder_banner(master, when, rows, note):
    if not PIL_OK:
        return None
    kick_f = _banner_font("DejaVuSans-Bold.ttf", 18)
    title_f = _banner_font("Lora-Bold.ttf", 32)
    text_f = _banner_font("DejaVuSans.ttf", 24)
    label_f = _banner_font("DejaVuSans.ttf", 24)
    value_f = _banner_font("DejaVuSans-Bold.ttf", 24)
    if not (kick_f and title_f and text_f and label_f and value_f):
        return None

    measure = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    title_lines = _banner_wrap(measure, f"{when} ждём тебя у {master}", title_f, BANNER_W - 128)
    text_lines = _banner_wrap(measure, "Если планы изменились — просто дай знать.", text_f, BANNER_W - 128)
    note_lines = _banner_wrap(measure, note, text_f, BANNER_W - 128)

    height = (84 + 26 + len(title_lines) * 42 + 8 + len(text_lines) * 34 + 16
              + 1 + 24 + len(rows) * 44 + 14 + len(note_lines) * 34 + 62)
    img, draw = _banner_canvas(height)

    draw.text((64, 84), "НАПОМИНАНИЕ", font=kick_f, fill=_BANNER_GOLD)
    y = 116
    for line in title_lines:
        draw.text((64, y), line, font=title_f, fill=_BANNER_INK)
        y += 42
    y += 4
    for line in text_lines:
        draw.text((64, y), line, font=text_f, fill=_BANNER_MUTED)
        y += 34
    y += 16
    draw.line([(64, y), (BANNER_W - 64, y)], fill=_BANNER_RULE, width=1)
    y += 24
    y = _banner_rows(draw, y, rows, label_f, value_f)
    y += 14
    for line in note_lines:
        draw.text((64, y), line, font=text_f, fill=_BANNER_MUTED)
        y += 34
    return _banner_bytes(img)


def send_banner(chat_id, image, caption, reply_markup=None):
    if not image:
        return None
    try:
        return bot.send_photo(chat_id, image, caption=caption,
                              reply_markup=reply_markup, parse_mode="HTML")
    except Exception as exc:
        logger.error("Не удалось отправить баннер: %s", exc)
        return None


def notify_admin(text: str, reply_markup=None) -> None:
    if ADMIN_ID:
        safe_send(ADMIN_ID, text, reply_markup)


_error_alert_times: dict = {}
_error_queue: list = []


_ERROR_HINTS = (
    ("Инициализация базы",
     "Бот не смог подготовить базу при запуске. Проверьте, что база доступна и пароль верный."),
    ("Бронирование слота",
     "Клиент не смог записаться, слот остался свободным. Проверьте базу и свободные места."),
    ("Кнопка:",
     "Клиент нажал кнопку, и действие не выполнилось. Напишите ему — он видел сбой."),
    ("Шаг:",
     "Клиент вводил данные, и бот их не принял. Ничего не сохранилось — попросите повторить."),
    ("Планировщик напоминаний",
     "Напоминания не ушли. Клиенты могут не узнать о записи — проверьте их вручную."),
    ("Веб-сервер",
     "Не отвечает проверка «бот жив». На записи это не влияет, но мониторинг может ругаться."),
    ("Проверка токена",
     "Telegram не принял токен бота. Бот не заработает, пока токен не заменят."),
    ("Polling",
     "Пропала связь с Telegram. Бот временно не отвечает; обычно восстанавливается сам."),
)

_EXC_HINTS = (
    ("Timeout", "не дождались ответа — медленная сеть или тяжёлый запрос"),
    ("Connection", "нет связи с внешним сервисом"),
    ("UndefinedColumn", "в базе нет нужного столбца — не прошла миграция"),
    ("UndefinedTable", "в базе нет нужной таблицы"),
    ("UniqueViolation", "запись с такими данными уже есть"),
    ("ForeignKeyViolation", "ссылка на запись, которой нет"),
    ("OperationalError", "база недоступна или запрос не выполнился"),
    ("KeyError", "в данных не оказалось нужного поля"),
    ("ValueError", "пришло неожиданное значение"),
    ("TypeError", "пришло значение не того типа"),
)


def _human_hint(context: str, exc: Exception = None) -> str:
    lines = []
    for prefix, hint in _ERROR_HINTS:
        if context.startswith(prefix):
            lines.append(hint)
            break
    if exc is not None:
        name = type(exc).__name__.lower()
        for key, hint in _EXC_HINTS:
            if key.lower() in name:
                lines.append(f"Причина: {hint}.")
                break
    return "\n".join(lines)


def _error_text(context: str, exc: Exception = None) -> str:
    detail = ""
    if exc is not None:
        detail = f"{type(exc).__name__}: {exc}"[:700]
        for secret in (TOKEN, DATABASE_URL):
            if secret:
                detail = detail.replace(secret, "***")
        detail = re.sub(r"(?i)(password|pwd)=\S+", r"\1=***", detail)
        detail = re.sub(r"postgres(?:ql)?://\S+", "postgres://***", detail)
    text = (f"⚠️ <b>Ошибка в боте</b>\n\n"
            f"🕒 {now_local().strftime('%d.%m.%Y %H:%M:%S')}\n"
            f"📍 {esc(context)}")
    hint = _human_hint(context, exc)
    if hint:
        text += "\n\n💡 " + esc(hint)
    if detail:
        text += f"\n\n<code>{esc(detail)}</code>"
    return text


def _send_alert(context: str, text: str, now_ts: float = None) -> None:
    now_ts = now_ts or time.time()
    _error_alert_times["__global__"] = now_ts
    _error_alert_times[context] = now_ts
    if len(_error_alert_times) > 200:
        _error_alert_times.clear()
        _error_alert_times["__global__"] = now_ts
        _error_alert_times[context] = now_ts
    safe_send(ADMIN_ID, text)


def alert_admin_error(context: str, exc: Exception = None) -> None:
    if not ADMIN_ID:
        return
    now_ts = time.time()
    if now_ts - _error_alert_times.get(context, 0) < 300:
        return
    text = _error_text(context, exc)
    if now_ts - _error_alert_times.get("__global__", 0) < 60:
        if not any(ctx == context for ctx, _ in _error_queue):
            _error_queue.append((context, text))
            logger.info("Алерт отложен до окна: %s", context)
        return
    _send_alert(context, text, now_ts)


def flush_error_queue() -> None:
    """Отправляет отложенные алерты, как только прошла минута."""
    while _error_queue and time.time() - _error_alert_times.get("__global__", 0) >= 60:
        context, text = _error_queue.pop(0)
        _send_alert(context, text)


# ==========================================================
#                3. FSM
# ==========================================================

user_states: dict = {}
STATE_LOCK = threading.Lock()


def set_state(user_id: int, step: str, **data) -> None:
    with STATE_LOCK:
        user_states[user_id] = {"step": step, "data": data}


def get_state(user_id: int):
    with STATE_LOCK:
        return user_states.get(user_id)


def clear_state(user_id: int) -> None:
    with STATE_LOCK:
        user_states.pop(user_id, None)


# ==========================================================
#           4. ПРОСМОТР ГЛАЗАМИ КЛИЕНТА
# ==========================================================

PREVIEW_LOCK = threading.Lock()
_preview_users: set = set()
PREVIEW_BACK_TEXT = "⬅️ Вернуться к управлению"


def is_preview(user_id: int) -> bool:
    with PREVIEW_LOCK:
        return user_id in _preview_users and is_admin(user_id)


def set_preview(user_id: int, enabled: bool) -> None:
    with PREVIEW_LOCK:
        if enabled and is_admin(user_id):
            _preview_users.add(user_id)
        else:
            _preview_users.discard(user_id)


def preview_exit_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(
        PREVIEW_BACK_TEXT, callback_data="preview:exit"))
    return kb


def add_preview_back(kb: types.InlineKeyboardMarkup) -> types.InlineKeyboardMarkup:
    kb.row(types.InlineKeyboardButton(
        PREVIEW_BACK_TEXT, callback_data="preview:exit"))
    return kb


def preview_result_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton(
        "⬅️ К просмотру", callback_data="preview:home"))
    kb.add(types.InlineKeyboardButton(
        PREVIEW_BACK_TEXT, callback_data="preview:exit"))
    return kb


def preview_client_reply_menu() -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.row(BTN_BOOK)
    kb.row(BTN_PORTFOLIO, BTN_FAQ)
    kb.row(PREVIEW_BACK_TEXT)
    return kb


def preview_confirm_kb(slot_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(
        "✅ Подтвердить", callback_data=f"conf:{slot_id}"))
    kb.row(types.InlineKeyboardButton(
        "◀️ К выбору времени", callback_data=f"chg:{slot_id}"))
    kb.add(types.InlineKeyboardButton(
        PREVIEW_BACK_TEXT, callback_data="preview:exit"))
    return kb


def clear_pending_steps(chat_id: int) -> None:
    try:
        bot.clear_step_handler_by_chat_id(chat_id)
    except Exception:
        pass


def preview_admin_denied(chat_id: int, user_id: int) -> bool:
    if not is_preview(user_id):
        return False
    send_screen(
        chat_id,
        "👁 <b>Режим просмотра</b>\n\n"
        "Для выполнения действия вернитесь к управлению.",
        preview_exit_kb(),
    )
    return True


def preview_callback_denied(call, user_id: int) -> bool:
    if not is_preview(user_id):
        return False
    safe_edit(
        call,
        "👁 <b>Режим просмотра</b>\n\n"
        "Для выполнения действия вернитесь к управлению.",
        preview_exit_kb(),
    )
    return True


def preview_callback_allowed(data: str) -> bool:
    """Callbacks that are strictly read-only/navigation within client preview."""
    if data in {
        "start:book", "start:portfolio", "faq_start",
        "back:services", "back_to_main", "abort",
    }:
        return True
    return data.startswith((
        "svc:", "dts:", "day:", "busy:", "slot:", "skip:",
        "conf:", "bname:", "chg:", "port:",
    ))


# ==========================================================
#                    4. КЛАВИАТУРЫ
# ==========================================================

def admin_reply_menu() -> types.ReplyKeyboardMarkup:
    """Постоянная клавиатура мастера с теми же разделами, что и админ-панель."""
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.row("📅 Записи", "🗓 Расписание")
    kb.row("🧾 Услуги", "👥 Клиенты")
    kb.row("📊 Статистика", "⚙️ Ещё")
    kb.row("👁 Посмотреть глазами клиента")
    return kb


def main_menu(user_id: int):
    if is_admin(user_id):
        return admin_reply_menu()
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.row(BTN_BOOK)
    kb.row(BTN_MY, BTN_PORTFOLIO)
    kb.row(BTN_FAQ)
    return kb


def services_kb(prefix: str) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    rows = q_all("SELECT id, name, duration, price FROM services ORDER BY id")
    for row in rows:
        name = btn_text(row["name"], 40)
        kb.add(types.InlineKeyboardButton(
            text=f"{name} · {fmt_price(row['price'])}",
            callback_data=f"{prefix}:{row['id']}",
        ))
    return kb


def admin_menu_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("📅 Записи", callback_data="adm:bookings"),
        types.InlineKeyboardButton("🗓 Расписание", callback_data="adm:schedule"),
    )
    kb.row(
        types.InlineKeyboardButton("🧾 Услуги", callback_data="adm:services"),
        types.InlineKeyboardButton("👥 Клиенты", callback_data="adm:clients"),
    )
    kb.row(
        types.InlineKeyboardButton("📊 Статистика", callback_data="adm:stats"),
        types.InlineKeyboardButton("⚙️ Ещё", callback_data="adm:more"),
    )
    kb.row(types.InlineKeyboardButton(
        "👁 Посмотреть глазами клиента", callback_data="preview:enter"))
    return kb


def send_admin_panel(chat_id: int) -> None:
    send_screen(
        chat_id,
        "⚙️ <b>Панель управления</b>\n\nВыбери раздел на клавиатуре ниже.",
        admin_reply_menu(),
    )


def admin_bookings_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("📆 На сегодня", callback_data="adm:today"),
        types.InlineKeyboardButton("📚 Все записи", callback_data="adm:all"),
    )
    kb.row(types.InlineKeyboardButton("🕳 Свободные слоты", callback_data="adm:free"))
    kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:menu"))
    return kb


def admin_schedule_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("➕ Добавить слот", callback_data="adm:add_slot"),
        types.InlineKeyboardButton("🗑 Удалить слот", callback_data="adm:delslot"),
    )
    kb.row(
        types.InlineKeyboardButton("📅 На неделю", callback_data="adm:gen_week"),
        types.InlineKeyboardButton("🗑 Удалить день", callback_data="adm:deld"),
    )
    kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:menu"))
    return kb


def admin_services_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("➕ Добавить", callback_data="adm:add_service"),
        types.InlineKeyboardButton("❌ Удалить", callback_data="adm:del_service"),
    )
    kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:menu"))
    return kb


def admin_more_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("📖 Команды", callback_data="adm:commands"))
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:menu"))
    return kb


def show_services_screen(chat_id: int, user_id: int) -> None:
    _clear_active(chat_id)
    kb = services_kb("svc")
    if not kb.keyboard:
        markup = preview_exit_kb() if is_preview(user_id) else main_menu(user_id)
        send_screen(chat_id, "Пока нет доступных услуг. Загляни чуть позже.", markup)
        return
    if is_preview(user_id):
        add_preview_back(kb)
    else:
        kb.row(types.InlineKeyboardButton("◀️ В меню", callback_data="back_to_main"))
    send_screen(
        chat_id,
        "Шаг 1 из 5\n\n💅 <b>Выбери услугу</b>\nПокажу свободное время и цену.",
        kb,
    )


def bookings_view(user_id: int):
    rows = my_bookings(user_id)
    if not rows:
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("📅 Записаться", callback_data="start:book"))
        kb.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
        return (
            "📋 <b>Мои записи</b>\n\n"
            "Пока пусто. Выбери время для себя — это займёт меньше минуты.",
            kb,
        )

    lines = ["📋 <b>Мои записи</b>", f"Активных: <b>{len(rows)}</b>"]
    kb = types.InlineKeyboardMarkup()
    for row in rows:
        service = esc(row["service_name"] or "услуга")
        left = days_left_text(row["date"])
        status = booking_status(row["date"], row["time"])
        lines.append("")
        lines.append(f"💅 <b>{service}</b> · {fmt_price(row['price'])}")
        lines.append(f"📅 {fmt_date(row['date'])} · {esc(row['time'])}")
        lines.append(f"{status} · {left}" if left else status)
        if not can_move(row):
            lines.append("Перенос закрыт: до записи меньше 2 часов")
        lines.append(f"📍 {esc(STUDIO_ADDRESS)}")
        lines.append(f"🔖 Код записи AB-{int(row['id']):04d}")
        nav = []
        if can_move(row):
            nav.append(types.InlineKeyboardButton(
                "🕒 Перенести", callback_data=f"mv:{row['id']}"))
        nav.append(types.InlineKeyboardButton(
            "❌ Отменить", callback_data=f"cxl:{row['id']}"))
        kb.row(*nav)
    kb.row(
        types.InlineKeyboardButton("➕ Записаться ещё", callback_data="start:book"),
        types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
    )
    return "\n".join(lines).strip(), kb


def show_my_bookings(chat_id: int, user_id: int, call=None) -> None:
    _clear_active(chat_id)
    text, kb = bookings_view(user_id)
    send_screen(chat_id, text, kb)


def calendar_link(slot) -> str:
    title = f"Запись: {slot['service_name'] or 'услуга'}"
    try:
        start_dt = datetime.strptime(f"{slot['date']} {slot['time']}", "%Y-%m-%d %H:%M")
        duration = int(slot["duration"] or 60)
    except (TypeError, ValueError):
        return "https://calendar.google.com/calendar/render"
    end_dt = start_dt + timedelta(minutes=duration)
    dates = f"{start_dt.strftime('%Y%m%dT%H%M%S')}/{end_dt.strftime('%Y%m%dT%H%M%S')}"
    return (
        "https://calendar.google.com/calendar/render?action=TEMPLATE"
        f"&text={urllib.parse.quote(title)}&dates={dates}"
    )


# ==========================================================
#              5. ЗАПРОСЫ К БД
# ==========================================================

def get_service(service_id: int):
    return q_one("SELECT id, name, duration, price, break_min FROM services WHERE id = %s", (service_id,))


def get_slot(slot_id: int):
    return q_one("""
        SELECT s.id, s.service_id, s.date, s.time, s.is_booked, s.client_id, s.client_name,
               sv.name AS service_name, sv.price AS price, sv.duration AS duration
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.id = %s
    """, (slot_id,))


def _windows_for(rows, length: int) -> list:
    windows = []
    for row in rows:
        start = hm_to_min(row["time"])
        windows.append((start, start + length))
    return windows


def _time_free(hm: str, length: int, windows: list) -> bool:
    start = hm_to_min(hm)
    end = start + length
    for win_start, win_end in windows:
        if start < win_end and win_start < end:
            return False
    return True


def free_dates(service_id: int) -> list:
    service = get_service(service_id)
    if not service:
        return []
    length = int(service["duration"] or 0) + int(service["break_min"] or 0)
    if length <= 0:
        return []
    free = q_all("""
        SELECT date, time
        FROM slots
        WHERE service_id = %s AND is_booked = 0
          AND (date > %s OR (date = %s AND time >= %s))
        ORDER BY date, time
    """, (service_id, today_str(), today_str(), time_str()))
    booked = q_all("""
        SELECT date, time
        FROM slots
        WHERE service_id = %s AND is_booked = 1 AND date >= %s
    """, (service_id, today_str()))
    busy = {}
    for row in booked:
        busy.setdefault(row["date"], []).append(row)
    counts = {}
    for row in free:
        day = row["date"]
        if _time_free(row["time"], length, _windows_for(busy.get(day, []), length)):
            counts[day] = counts.get(day, 0) + 1
    result = [{"date": day, "cnt": cnt} for day, cnt in sorted(counts.items())]
    return result[:30]


def free_slots_on_date(service_id: int, date_iso: str) -> list:
    service = get_service(service_id)
    if not service:
        return []
    length = int(service["duration"] or 0) + int(service["break_min"] or 0)
    if length <= 0:
        return []
    rows = q_all("""
        SELECT id, time
        FROM slots
        WHERE service_id = %s AND date = %s AND is_booked = 0
          AND (date > %s OR (date = %s AND time >= %s))
        ORDER BY time
    """, (service_id, date_iso, today_str(), today_str(), time_str()))
    booked = q_all("""
        SELECT time FROM slots
        WHERE service_id = %s AND date = %s AND is_booked = 1
    """, (service_id, date_iso))
    windows = _windows_for(booked, length)
    return [row for row in rows if _time_free(row["time"], length, windows)]


def all_slots_on_date(service_id: int, date_iso: str) -> list:
    return q_all("""
        SELECT id, time, is_booked
        FROM slots
        WHERE service_id = %s AND date = %s
        ORDER BY time
    """, (service_id, date_iso))


def my_bookings(user_id: int) -> list:
    return q_all("""
        SELECT s.id, s.date, s.time, sv.name AS service_name, sv.price AS price, sv.duration AS duration
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.client_id = %s
          AND (s.date > %s OR (s.date = %s AND s.time >= %s))
        ORDER BY s.date, s.time
    """, (user_id, today_str(), today_str(), time_str()))


def all_bookings(only_today: bool = False) -> list:
    if only_today:
        return q_all("""
            SELECT s.id, s.date, s.time, s.client_id, s.client_name,
                   sv.name AS service_name, sv.price AS price
            FROM slots s LEFT JOIN services sv ON sv.id = s.service_id
            WHERE s.is_booked = 1 AND s.date = %s
            ORDER BY s.time
        """, (today_str(),))
    return q_all("""
        SELECT s.id, s.date, s.time, s.client_id, s.client_name,
               sv.name AS service_name, sv.price AS price
        FROM slots s LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1
          AND (s.date > %s OR (s.date = %s AND s.time >= %s))
        ORDER BY s.date, s.time
        LIMIT 100
    """, (today_str(), today_str(), time_str()))


def book_slot(slot_id: int, user_id: int, client_name: str):
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("""
                    SELECT s.service_id, s.date, sv.duration, sv.break_min
                    FROM slots s
                    JOIN services sv ON sv.id = s.service_id
                    WHERE s.id = %s
                """, (slot_id,))
                slot = cur.fetchone()
                if not slot:
                    logger.warning("Бронь %s: слот не найден", slot_id)
                    return False

                cur.execute("""
                    SELECT id, time, is_booked, client_id
                    FROM slots
                    WHERE service_id = %s AND date = %s
                    ORDER BY id
                    FOR UPDATE
                """, (slot["service_id"], slot["date"]))
                rows = cur.fetchall()
                current = next((row for row in rows if row["id"] == slot_id), None)
                if current is None:
                    logger.warning("Бронь %s: слот не найден", slot_id)
                    return False

                if current["is_booked"]:
                    if current["client_id"] == user_id:
                        logger.info("Бронь %s: слот уже принадлежит %s (дубль)", slot_id, user_id)
                        return True
                    if current["client_id"] is None:
                        logger.warning("Бронь %s: слот был занят без клиента, освобождаю "
                                       "и записываю %s", slot_id, user_id)
                        cur.execute("""
                            UPDATE slots
                            SET client_id = %s, client_name = %s
                            WHERE id = %s
                        """, (user_id, client_name[:100], slot_id))
                        return cur.rowcount == 1
                    logger.warning("Бронь %s: слот занят пользователем %s",
                                   slot_id, current["client_id"])
                    return False

                length = int(slot["duration"] or 0) + int(slot["break_min"] or 0)
                start = hm_to_min(current["time"])
                end = start + length
                for row in rows:
                    if row["id"] == slot_id or not row["is_booked"]:
                        continue
                    busy_start = hm_to_min(row["time"])
                    if start < busy_start + length and busy_start < end:
                        logger.warning("Бронь %s: пересечение с записью %s (%s)",
                                       slot_id, row["id"], row["time"])
                        return False

                cur.execute("""
                    UPDATE slots
                    SET is_booked = 1, client_id = %s, client_name = %s
                    WHERE id = %s AND is_booked = 0
                """, (user_id, client_name[:100], slot_id))
                return cur.rowcount == 1
    except Exception as exc:
        logger.exception("Ошибка бронирования слота %s: %s", slot_id, exc)
        alert_admin_error(f"Бронирование слота {slot_id}", exc)
        return None


def unbook_slot(slot_id: int, user_id: int, force: bool = False) -> bool:
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("""
                    SELECT s.id, s.client_id, s.client_name, s.date, s.time,
                           sv.name AS service_name, sv.price
                    FROM slots s
                    LEFT JOIN services sv ON sv.id = s.service_id
                    WHERE s.id = %s
                """, (slot_id,))
                slot = cur.fetchone()
                if force:
                    cur.execute(
                        "UPDATE slots SET is_booked = 0, client_id = NULL, client_name = NULL "
                        "WHERE id = %s AND is_booked = 1", (slot_id,))
                else:
                    cur.execute(
                        "UPDATE slots SET is_booked = 0, client_id = NULL, client_name = NULL "
                        "WHERE id = %s AND is_booked = 1 AND client_id = %s", (slot_id, user_id))
                if cur.rowcount != 1:
                    return False
                if slot and slot["client_id"]:
                    log_cancellation(cur, slot)
                return True
    except Exception as exc:
        logger.exception("Ошибка отмены слота %s: %s", slot_id, exc)
        return False


def confirm_visit(call, slot_id: int) -> None:
    user_id = call.from_user.id
    slot = get_slot(slot_id)
    if not slot or not slot["is_booked"] or slot["client_id"] != user_id:
        _call_screen(call, "⚠️ Эта запись не найдена или уже отменена.")
        return
    q_exec("UPDATE reminders SET is_sent = 1 WHERE slot_id = %s AND is_sent = 0", (slot_id,))
    _call_screen(
        call,
        "✅ <b>Спасибо, ждём вас!</b>\n\n"
        f"💅 {esc(slot['service_name'] or 'услуга')}\n"
        f"🗓 {fmt_date(slot['date'])} в {esc(slot['time'])}\n"
        f"📍 {esc(STUDIO_ADDRESS)}",
        types.InlineKeyboardMarkup().add(
            types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list")),
    )
    notify_admin(f"✅ {esc(slot['client_name'] or user_id)} подтвердил(а) запись: "
                 f"{fmt_date(slot['date'])} в {esc(slot['time'])}")


def cancel_visit(call, slot_id: int) -> None:
    user_id = call.from_user.id
    slot = get_slot(slot_id)
    if not slot or not slot["is_booked"] or slot["client_id"] != user_id:
        _call_screen(call, "⚠️ Эта запись не найдена или уже отменена.")
        return
    if not unbook_slot(slot_id, user_id):
        _call_screen(call, "⚠️ Не удалось отменить — попробуйте в «Моих записях».")
        return
    q_exec("UPDATE reminders SET is_sent = 1 WHERE slot_id = %s AND is_sent = 0", (slot_id,))
    _call_screen(
        call,
        "❌ <b>Запись отменена</b>\n\n"
        f"💅 {esc(slot['service_name'] or 'услуга')}\n"
        f"🗓 {fmt_date(slot['date'])} в {esc(slot['time'])}\n\n"
        "Записаться снова можно в любой момент.",
        types.InlineKeyboardMarkup().add(
            types.InlineKeyboardButton("📅 Записаться", callback_data="start:book")),
    )
    notify_admin(f"❌ Отмена: {esc(slot['client_name'] or user_id)} — "
                 f"{fmt_date(slot['date'])} в {esc(slot['time'])}")


def move_booking(old_slot_id: int, new_slot_id: int, user_id: int):
    """Переносит запись на другой слот.

    True — успех, "busy" — занято/пересечение, "late" — меньше 2 часов, None — ошибка.
    Слоты, проверка времени и напоминания меняются в одной транзакции.
    """
    now = now_local().replace(tzinfo=None)
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT id, service_id, date FROM slots WHERE id IN (%s, %s)",
                            (old_slot_id, new_slot_id))
                preview = {row["id"]: row for row in cur.fetchall()}
                if old_slot_id not in preview or new_slot_id not in preview:
                    return None
                new_service = preview[new_slot_id]["service_id"]
                new_date = preview[new_slot_id]["date"]

                # один запрос, один порядок блокировок: меньше шансов на deadlock
                cur.execute("""
                    SELECT id, service_id, date, time, is_booked, client_id, client_name
                    FROM slots
                    WHERE id IN (%s, %s) OR (service_id = %s AND date = %s)
                    ORDER BY id
                    FOR UPDATE
                """, (old_slot_id, new_slot_id, new_service, new_date))
                rows = {row["id"]: row for row in cur.fetchall()}
                old = rows.get(old_slot_id)
                new = rows.get(new_slot_id)
                if not old or not new:
                    return None
                if not old["is_booked"] or old["client_id"] != user_id:
                    return None
                if old["service_id"] != new["service_id"] or old["id"] == new["id"]:
                    return None
                if new["is_booked"]:
                    return "busy"

                moment = None
                for slot in (old, new):
                    try:
                        slot_moment = datetime.strptime(
                            f"{slot['date']} {slot['time']}", "%Y-%m-%d %H:%M")
                    except (TypeError, ValueError):
                        return "late"
                    if now > slot_moment - timedelta(hours=MOVE_CUTOFF_HOURS):
                        return "late"
                    if slot["id"] == new_slot_id:
                        moment = slot_moment

                cur.execute("SELECT duration, break_min, name FROM services WHERE id = %s",
                            (new["service_id"],))
                service = cur.fetchone() or {}
                new["duration"] = service.get("duration")
                new["break_min"] = service.get("break_min")

                length = int(new["duration"] or 0) + int(new["break_min"] or 0)
                start = hm_to_min(new["time"])
                end = start + length
                for row in rows.values():
                    if row["id"] in (old_slot_id, new_slot_id) or not row["is_booked"]:
                        continue
                    busy_start = hm_to_min(row["time"])
                    if start < busy_start + length and busy_start < end:
                        return "busy"

                cur.execute(
                    "UPDATE slots SET is_booked = 0, client_id = NULL, client_name = NULL "
                    "WHERE id = %s", (old_slot_id,))
                cur.execute("""
                    UPDATE slots SET is_booked = 1, client_id = %s, client_name = %s
                    WHERE id = %s AND is_booked = 0
                """, (user_id, (old["client_name"] or "")[:100], new_slot_id))
                if cur.rowcount != 1:
                    return "busy"

                # напоминания — в той же транзакции, что и перенос
                cur.execute("DELETE FROM reminders WHERE slot_id = %s", (old_slot_id,))
                service_name = service.get("name") or "услугу"
                text = f"У вас запись на {esc(service_name)} к {esc(MASTER_NAME)}"
                for kind, delta in (("confirm", timedelta(hours=24)),
                                    ("nudge", timedelta(hours=3))):
                    when = moment - delta
                    if when <= now:
                        continue
                    cur.execute(
                        "INSERT INTO reminders (user_id, text, remind_time, slot_id, kind) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (user_id, text, when.strftime("%Y-%m-%d %H:%M"), new_slot_id, kind),
                    )
                return True
    except Exception as exc:
        logger.exception("Ошибка переноса %s -> %s: %s", old_slot_id, new_slot_id, exc)
        return None


def save_client(user_id: int, name: str, username: str = "") -> None:
    q_exec("""
        INSERT INTO clients (user_id, name, username) VALUES (%s, %s, %s)
        ON CONFLICT (user_id) DO UPDATE SET name = excluded.name, username = excluded.username
    """, (user_id, (name or "").strip()[:100], (username or "")[:64]))


def get_client_name(user_id: int):
    row = q_one("SELECT name FROM clients WHERE user_id = %s", (user_id,))
    return row["name"] if row and row["name"] else None


def get_client(user_id: int):
    return q_one("SELECT user_id, name, username, notes, is_blacklisted FROM clients WHERE user_id = %s", (user_id,))


def set_client_note(user_id: int, note: str) -> None:
    q_exec("""
        INSERT INTO clients (user_id, notes) VALUES (%s, %s)
        ON CONFLICT (user_id) DO UPDATE SET notes = excluded.notes
    """, (user_id, (note or "").strip()[:1000]))


def set_client_name(user_id: int, name: str) -> None:
    q_exec("""
        INSERT INTO clients (user_id, name) VALUES (%s, %s)
        ON CONFLICT (user_id) DO UPDATE SET name = excluded.name
    """, (user_id, (name or "").strip()[:100]))


def client_label(row) -> str:
    name = (row["name"] or "").strip()
    if name:
        return name
    username = (row["username"] or "").strip()
    if username:
        return f"@{username}"
    return f"Клиент {row['user_id']}"


def set_client_blacklist(user_id: int, flag: bool) -> None:
    q_exec("""
        INSERT INTO clients (user_id, is_blacklisted) VALUES (%s, %s)
        ON CONFLICT (user_id) DO UPDATE SET is_blacklisted = excluded.is_blacklisted
    """, (user_id, bool(flag)))


def is_client_blacklisted(user_id: int) -> bool:
    try:
        row = q_one("SELECT is_blacklisted FROM clients WHERE user_id = %s", (user_id,))
    except Exception:
        return False
    if not row:
        return False
    try:
        return bool(row["is_blacklisted"])
    except (KeyError, IndexError, TypeError):
        return False


def client_stats(user_id: int):
    today = today_str()
    return q_one("""
        SELECT COUNT(*) FILTER (WHERE s.date < %s) AS visits,
               MIN(s.date) FILTER (WHERE s.date < %s) AS first_date,
               MAX(s.date) FILTER (WHERE s.date < %s) AS last_date,
               COALESCE(SUM(sv.price) FILTER (WHERE s.date < %s), 0) AS total,
               MIN(s.date) FILTER (WHERE s.date >= %s) AS next_date
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.client_id = %s
    """, (today, today, today, today, today, user_id))


def client_visits(user_id: int, limit: int = 5):
    return q_all("""
        SELECT s.date, s.time, sv.name AS service_name, sv.price
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.client_id = %s AND s.date < %s
        ORDER BY s.date DESC, s.time DESC
        LIMIT %s
    """, (user_id, today_str(), limit))


def client_cancel_stats(user_id: int):
    return q_one("""
        SELECT COUNT(*) AS n, MAX(date) AS last_date
        FROM cancellations
        WHERE user_id = %s
    """, (user_id,))


def log_cancellation(cur, slot) -> None:
    cur.execute("""
        INSERT INTO cancellations (slot_id, user_id, client_name, service_name,
                                   price, date, time, cancelled_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """, (slot["id"], slot["client_id"], slot["client_name"], slot["service_name"],
          slot["price"], slot["date"], slot["time"],
          now_local().strftime("%Y-%m-%d %H:%M")))


def client_card_text(client) -> str:
    user_id = client["user_id"]
    name = (client["name"] or "").strip() or "Клиент"
    username = f"@{client['username']}" if client.get("username") else "—"
    stats = client_stats(user_id) or {}
    visits = stats.get("visits") or 0
    first_date = fmt_date(stats["first_date"]) if stats.get("first_date") else "—"
    last_date = fmt_date(stats["last_date"]) if stats.get("last_date") else "—"
    next_date = fmt_date(stats["next_date"]) if stats.get("next_date") else "—"
    total = int(stats.get("total") or 0)
    note = (client.get("notes") or "").strip()

    lines = [f"👤 <b>{esc(name)}</b>",
             f"{esc(username)} · id {user_id}"]
    if client.get("is_blacklisted"):
        lines.append("🚫 <b>В чёрном списке</b>")
    lines += ["",
              f"📅 Визитов: <b>{visits}</b> · <b>{esc(fmt_price(total))}</b>",
              f"🕓 Первый: {esc(first_date)} · последний: {esc(last_date)}",
              f"⏭ Ближайшая запись: {esc(next_date)}"]

    cancels = client_cancel_stats(user_id) or {}
    n_cancel = cancels.get("n") or 0
    if n_cancel:
        last_cancel = fmt_date(cancels["last_date"]) if cancels.get("last_date") else "—"
        lines.append(f"🚫 Отмен: <b>{n_cancel}</b> · последняя {esc(last_cancel)}")

    lines += ["", "🗓 <b>Последние визиты</b>"]
    recent = client_visits(user_id, 5)
    if recent:
        for row in recent:
            lines.append(f"• {esc(fmt_date(row['date']))} — "
                         f"{esc(row['service_name'] or 'услуга')}, {esc(fmt_price(row['price']))}")
    else:
        lines.append("— пока не было")

    lines += ["", "🗒 <b>Заметка</b>", esc(note) if note else "—"]
    return "\n".join(lines)


def client_card_kb(user_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    if is_client_blacklisted(user_id):
        kb.add(types.InlineKeyboardButton("✅ Убрать из чёрного списка", callback_data=f"unbl:{user_id}"))
    else:
        kb.add(types.InlineKeyboardButton("🚫 В чёрный список", callback_data=f"bl:{user_id}"))
    kb.add(types.InlineKeyboardButton("✏️ Изменить имя", callback_data=f"clname:{user_id}"))
    kb.add(types.InlineKeyboardButton("✏️ Изменить заметку", callback_data=f"clnote:{user_id}"))
    kb.add(types.InlineKeyboardButton("◀️ К клиентам", callback_data="adm:clients"))
    kb.add(types.InlineKeyboardButton("⚙️ Меню", callback_data="adm:menu"))
    return kb


def show_client_card(call, user_id: int) -> None:
    client = get_client(user_id)
    if not client:
        safe_edit(call, "Клиент не найден.", admin_menu_kb())
        return
    safe_edit(call, client_card_text(client), client_card_kb(user_id))


CLIENTS_PAGE = 10


def clients_list_kb(rows, offset: int = 0, total: int = 0) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("🔎 Найти по имени", callback_data="adm:clients_find"))
    kb.add(types.InlineKeyboardButton("🚫 Чёрный список", callback_data="adm:blacklist"))
    for row in rows:
        mark = " 🚫" if row.get("is_blacklisted") else ""
        if (row["notes"] or "").strip():
            mark += " 📝"
        label = f"{client_label(row)}{mark}".replace("\n", " ").replace("\r", " ")[:60]
        kb.add(types.InlineKeyboardButton(label, callback_data=f"cl:{row['user_id']}"))
    nav = []
    if offset > 0:
        nav.append(types.InlineKeyboardButton(
            "‹ Назад", callback_data=f"clp:{max(0, offset - CLIENTS_PAGE)}"))
    if total and offset + CLIENTS_PAGE < total:
        nav.append(types.InlineKeyboardButton(
            "Вперёд ›", callback_data=f"clp:{offset + CLIENTS_PAGE}"))
    if nav:
        kb.row(*nav)
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:menu"))
    return kb


def show_clients_page(call, offset: int = 0) -> None:
    total_row = q_one("SELECT COUNT(*) AS n FROM clients")
    total = int(total_row["n"]) if total_row else 0
    if total == 0:
        safe_edit(call, "👥 <b>Клиенты</b>\n\nПока никого нет — клиенты появятся после первой записи.",
                  admin_menu_kb())
        return
    offset = max(0, min(int(offset or 0), ((total - 1) // CLIENTS_PAGE) * CLIENTS_PAGE))
    rows = q_all("""
        SELECT user_id, name, username, notes, is_blacklisted
        FROM clients
        ORDER BY (COALESCE(TRIM(name), '') = '') ASC,
                 LOWER(COALESCE(TRIM(name), '')),
                 LOWER(COALESCE(username, '')),
                 user_id
        LIMIT %s OFFSET %s
    """, (CLIENTS_PAGE, offset))
    pages = (total + CLIENTS_PAGE - 1) // CLIENTS_PAGE
    page = offset // CLIENTS_PAGE + 1
    text = ("👥 <b>Клиенты</b>\n\n"
            "Выбери клиента, чтобы открыть карточку и заметку.")
    if pages > 1:
        text += f"\n\nСтр. {page} из {pages} · всего {total}"
    else:
        text += f"\n\nВсего: {total}"
    safe_edit(call, text, clients_list_kb(rows, offset, total))


# ==========================================================
#                 6. КОМАНДЫ И ГЛАВНОЕ МЕНЮ
# ==========================================================

def send_client_welcome(chat_id: int, user_id: int, preview: bool = False) -> None:
    text = (
        f"<b>{esc(STUDIO_NAME)}</b>\n"
        "Красота в каждой детали.\n\n"
        "Здравствуйте! Меня зовут "
        f"{esc(MASTER_NAME)}, я мастер маникюра.\n"
        "Выберите удобное время, посмотрите работы\n"
        "или спросите что угодно — отвечу лично.\n\n"
        f"📍 {esc(STUDIO_ADDRESS)}\n"
        f"🕰 {esc(STUDIO_HOURS)}\n"
        f"👩 Мастер: <b>{esc(MASTER_NAME)}</b>\n"
        f"💬 {esc(STUDIO_CONTACT)}"
    )
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(types.InlineKeyboardButton("📅 Записаться", callback_data="start:book"))
    kb.row(
        types.InlineKeyboardButton("📁 Портфолио", callback_data="start:portfolio"),
        types.InlineKeyboardButton("💬 Вопросы", callback_data="faq_start"),
    )
    if preview:
        add_preview_back(kb)

    photo_sent = False
    if os.path.exists(COVER_PATH):
        try:
            with open(COVER_PATH, "rb") as photo:
                cover_message = bot.send_photo(
                    chat_id,
                    photo,
                    caption=text,
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            if cover_message:
                _track_id(_cover_messages, chat_id, cover_message)
            photo_sent = True
        except Exception as exc:
            logger.warning("Не удалось отправить обложку: %s", exc)
    if not photo_sent:
        send_screen(chat_id, text, kb)

    if preview:
        send_screen(
            chat_id,
            "Меню клиента всегда под рукой 👇",
            preview_client_reply_menu(),
        )
    else:
        send_screen(
            chat_id,
            "Меню всегда под рукой 👇",
            main_menu(user_id),
        )


@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    _drop_input(message)
    clear_state(message.from_user.id)
    _clear_active(message.chat.id)
    if is_admin(message.from_user.id):
        set_preview(message.from_user.id, False)
        clear_pending_steps(message.chat.id)
        send_admin_panel(message.chat.id)
        return
    send_client_welcome(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["cancel"])
def cmd_cancel_state(message):
    _drop_input(message)
    clear_state(message.from_user.id)
    _clear_active(message.chat.id)
    send_screen(message.chat.id, "🔄 Действие отменено. Выбери пункт меню 👇", main_menu(message.from_user.id))


@bot.message_handler(commands=["admin"])
def cmd_admin(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    clear_state(message.from_user.id)
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Раздел доступен только мастеру.", main_menu(message.from_user.id))
        return
    send_admin_panel(message.chat.id)


@bot.message_handler(commands=["myid"])
def cmd_myid(message):
    _drop_input(message)
    send_screen(message.chat.id, f"🆔 Твой Telegram ID: <code>{message.from_user.id}</code>")


@bot.message_handler(commands=["edit_faq"])
def cmd_edit_faq(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        return
    row = q_one("SELECT value FROM config WHERE key='faq_text'")
    current_text = row["value"] if row else "Текст не найден."
    send_screen(message.chat.id, f"💬 <b>Текущий текст «Вопросы и связь»:</b>\n\n{current_text}\n\n✏️ Отправь новый текст «Вопросы и связь» (одним сообщением):")
    bot.register_next_step_handler(message, save_new_faq)


def save_new_faq(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    new_text = message.text.strip()
    if len(new_text) < 10:
        send_screen(message.chat.id, "Текст слишком короткий. Попробуй ещё раз через /edit_faq.")
        return
    q_exec("UPDATE config SET value=%s WHERE key='faq_text'", (new_text,))
    _drop_input(message)
    send_screen(message.chat.id, "✅ Текст «Вопросы и связь» обновлён!")


@bot.message_handler(commands=["my_q"])
def cmd_my_questions(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        return
    rows = q_all("SELECT id, user_id, question_text, created_at FROM questions WHERE is_answered=0 ORDER BY created_at ASC")
    if not rows:
        send_screen(message.chat.id, "🎉 У тебя пока нет новых вопросов от клиентов.")
        return

    lines = ["📋 <b>Новые вопросы от клиентов:</b>\n"]
    kb = types.InlineKeyboardMarkup()
    for index, row in enumerate(rows, start=1):
        lines.append(f"🕒 {row['created_at']}\n💬 {row['question_text']}\n")
        kb.add(types.InlineKeyboardButton(
            f"✍️ Ответить (вопрос №{index})",
            callback_data=f"ans_q:{row['id']}"
        ))
    send_screen(message.chat.id, "\n".join(lines), reply_markup=kb)


@bot.message_handler(commands=["info"])
def cmd_info(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Эта команда только для мастера.")
        return
    text = (
        "📖 <b>Шпаргалка по командам мастера</b>\n\n"
        + master_commands_text()
        + "\n\n📍 <i>Все команды работают только для мастера.</i>"
    )
    send_screen(message.chat.id, text, main_menu(message.from_user.id))


@bot.message_handler(content_types=["photo"], func=lambda m: is_admin(m.from_user.id))
def catch_file_id(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    file_id = message.photo[-1].file_id
    send_screen(message.chat.id, f"<b>file_id получен:</b>\n<code>{file_id}</code>")


@bot.message_handler(func=lambda m: m.text == PREVIEW_BACK_TEXT)
def on_preview_back_button(message):
    if not is_admin(message.from_user.id) or not is_preview(message.from_user.id):
        return
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    clear_state(message.from_user.id)
    set_preview(message.from_user.id, False)
    clear_pending_steps(message.chat.id)
    _clear_active(message.chat.id)
    send_admin_panel(message.chat.id)


@bot.message_handler(func=lambda m: m.text == BTN_ADMIN)
def on_admin_button(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    clear_state(message.from_user.id)
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Раздел доступен только мастеру.", main_menu(message.from_user.id))
        return
    _clear_active(message.chat.id)
    send_admin_panel(message.chat.id)


@bot.message_handler(func=lambda m: m.text == BTN_BOOK)
def on_book(message):
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    clear_state(message.from_user.id)
    if not is_admin(message.from_user.id) and is_client_blacklisted(message.from_user.id):
        send_screen(
            message.chat.id,
            "🚫 <b>Онлайн-запись недоступна</b>\n\nНапиши нам — подберём время вручную.",
            main_menu(message.from_user.id),
        )
        return
    show_services_screen(message.chat.id, message.from_user.id)


@bot.message_handler(func=lambda m: m.text == BTN_MY)
def on_my(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    clear_state(message.from_user.id)
    show_my_bookings(message.chat.id, message.from_user.id)


@bot.message_handler(func=lambda m: m.text == BTN_CANCEL)
def on_cancel_booking(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    clear_state(message.from_user.id)
    _clear_active(message.chat.id)
    rows = my_bookings(message.from_user.id)
    if not rows:
        send_screen(
            message.chat.id,
            "📭 Нет записей, которые можно отменить.\n\nСамое время выбрать время для себя.",
            main_menu(message.from_user.id),
        )
        return
    kb = types.InlineKeyboardMarkup()
    for row in rows:
        label = f"🚫 {fmt_date_short(row['date'])} {row['time']} · {row['service_name'] or 'услуга'}"
        kb.add(types.InlineKeyboardButton(
            text=btn_text(label),
            callback_data=f"cxl:{row['id']}",
        ))
    kb.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
    send_screen(message.chat.id, "❌ <b>Какую запись отменить?</b>", kb)


@bot.message_handler(func=lambda m: m.text == BTN_FAQ)
def faq_contact(message):
    _drop_tap(message)
    chat_id = message.chat.id
    user_id = message.from_user.id
    if is_preview(user_id):
        _drop_question_prompt(chat_id)
        clear_state(user_id)
        _clear_active(chat_id)
        row = q_one("SELECT value FROM config WHERE key='faq_text'")
        faq_text = row["value"] if row else "Текст FAQ не найден."
        send_screen(chat_id, faq_text, preview_exit_kb())
        prompt = safe_send(chat_id, "✍️ Если у тебя есть вопрос, напиши его прямо сейчас. Мастер ответит, как только освободится.")
        if prompt:
            _track_id(_question_prompts, chat_id, prompt)
            set_state(user_id, "await_client_question")
        return
    _clear_active(chat_id)
    row = q_one("SELECT value FROM config WHERE key='faq_text'")
    faq_text = row["value"] if row else "Текст FAQ не найден."
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("⬅️ Вернуться", callback_data="back_to_main"))
    send_screen(chat_id, faq_text, kb)
    prompt = safe_send(chat_id, "✍️ Если у тебя есть вопрос, напиши его прямо сейчас. Мастер ответит, как только освободится.")
    if prompt:
        _track_id(_question_prompts, chat_id, prompt)
        set_state(user_id, "await_client_question")


def _submit_client_question(message):
    question = (message.text or "").strip()
    chat_id = message.chat.id
    user_id = message.from_user.id
    if is_preview(user_id):
        clear_state(user_id)
        _drop_question_prompt(chat_id)
        _safe_delete(chat_id, getattr(message, "message_id", None))
        safe_send(
            chat_id,
            "👁 <b>Предварительный просмотр</b>\n\n"
            "Вопрос не отправлен: это режим просмотра.",
            preview_result_kb(),
        )
        return
    if len(question) < 3:
        safe_send(chat_id, "❓ Вопрос слишком короткий. Напиши подробнее.")
        return
    row = q_one(
        "INSERT INTO questions (user_id, question_text, created_at) "
        "VALUES (%s, %s, %s) RETURNING id",
        (user_id, question, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    if not row:
        safe_send(chat_id, "⚠️ Не удалось отправить вопрос. Попробуй ещё раз.")
        return
    q_id = row["id"]
    clear_state(user_id)
    notify_admin(
        f"📩 <b>Новый вопрос от клиента!</b>\n\n"
        f"👤 От: {esc(message.from_user.first_name or 'Клиент')}\n"
        f"💬 Вопрос: {esc(question)}\n\n"
        f"Чтобы ответить, используйте команду /my_q."
    )
    confirmation = safe_send(
        chat_id,
        "✅ <b>Вопрос отправлен мастеру</b>\n\nМастер ответит здесь, как только освободится.",
        main_menu(user_id),
    )
    if confirmation:
        q_exec(
            "UPDATE questions SET confirmation_message_id=%s WHERE id=%s",
            (confirmation.message_id, q_id),
        )
        _cleanup_question(chat_id, confirmation.message_id, message.message_id)


def save_client_question(message):
    _submit_client_question(message)


@bot.message_handler(commands=["stats"])
def cmd_stats(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Статистика доступна только мастеру.")
        return

    today = today_str()
    rows_today = q_all("""
        SELECT s.time, s.client_name, sv.name AS service_name, sv.price
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.date = %s
        ORDER BY s.time
    """, (today,))

    count_today = len(rows_today)
    revenue_today = sum(row["price"] or 0 for row in rows_today)

    week_start = (now_local() - timedelta(days=7)).strftime("%Y-%m-%d")
    rows_week = q_all("""
        SELECT COUNT(*) AS cnt, SUM(sv.price) AS total_revenue
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.date >= %s AND s.date <= %s
    """, (week_start, today))

    count_week = rows_week[0]["cnt"] if rows_week else 0

    popular = q_one("""
        SELECT sv.name, COUNT(*) AS cnt
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1
        GROUP BY sv.name
        ORDER BY cnt DESC
        LIMIT 1
    """)

    lines = [
        "📊 <b>Статистика мастера</b>\n",
        f"📅 Сегодня: {count_today} записей",
        f"💰 Выручка: {revenue_today} ₽\n",
        f"📈 За неделю: {count_week} записей",
    ]
    if popular and popular["name"]:
        lines.append(f"🏆 Самая популярная: {popular['name']} ({popular['cnt']} раз)\n")

    if rows_today:
        lines.append("📍 <b>Детали по записям:</b>")
        for row in rows_today:
            lines.append(
                f"  • {row['time']} — {row['client_name'] or '—'} "
                f"({row['service_name'] or 'услуга'}) — {row['price'] or 0} ₽"
            )
    else:
        lines.append("\n📭 На сегодня записей нет.")

    send_screen(message.chat.id, "\n".join(lines), main_menu(message.from_user.id))


@bot.message_handler(commands=["reminders"])
def cmd_reminders(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Доступно только мастеру.")
        return
    rows = q_all("""
        SELECT user_id, text, remind_time
        FROM reminders
        WHERE is_sent = 0
        ORDER BY remind_time
        LIMIT 50
    """)
    if not rows:
        send_screen(message.chat.id, "📭 Нет ожидающих напоминаний.")
        return
    lines = ["⏰ <b>Ожидающие напоминания:</b>\n"]
    for row in rows:
        lines.append(f"• {esc(row['remind_time'])} — {esc(row['text'])} (id {row['user_id']})")
    send_screen(message.chat.id, "\n".join(lines))


@bot.message_handler(commands=["broadcast"])
def cmd_broadcast(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Рассылку может делать только мастер.")
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        send_screen(message.chat.id, "📝 Напиши текст рассылки. Например: /broadcast Скидка 20%!")
        return
    text = parts[1]
    send_screen(message.chat.id, "⏳ Начинаю рассылку...")
    rows = q_all("SELECT user_id FROM clients")
    if not rows:
        send_screen(message.chat.id, "📭 У тебя пока нет клиентов для рассылки.")
        return
    success = 0
    fail = 0
    for row in rows:
        try:
            bot.send_message(row["user_id"], f"📢 <b>Рассылка от мастера:</b>\n\n{text}", parse_mode='HTML')
            success += 1
            time.sleep(0.05)
        except Exception:
            fail += 1
    send_screen(message.chat.id, f"✅ Рассылка завершена!\n📨 Отправлено: {success}\n❌ Не доставлено: {fail}")


@bot.message_handler(commands=["dbfree"])
def cmd_dbfree(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Доступно только мастеру.")
        return
    rows = q_all("""
        SELECT s.id, s.date, s.time, s.client_id, s.client_name, sv.name AS service_name
        FROM slots s LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1
        ORDER BY s.date, s.time
        LIMIT 60
    """)
    if not rows:
        send_screen(message.chat.id, "📭 В базе нет ни одной занятой записи. Всё чисто.")
        return
    lines = [f"📋 Занято слотов: <b>{len(rows)}</b> (показаны первые 60)\n"]
    for row in rows:
        who = row["client_name"] or row["client_id"] or "—"
        lines.append(f"• {fmt_date_short(row['date'])} {row['time']} — {esc(who)} · {esc(row['service_name'] or 'услуга')}")
    lines.append("\nЧтобы освободить ВСЕ эти слоты, отправь: /dbfree да")
    send_screen(message.chat.id, "\n".join(lines))


@bot.message_handler(commands=["dbfree_yes"])
def cmd_dbfree_yes(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Доступно только мастеру.")
        return
    rowcount = q_exec("UPDATE slots SET is_booked = 0, client_id = NULL, client_name = NULL WHERE is_booked = 1")
    send_screen(message.chat.id, f"✅ Освобождено слотов: {rowcount}. Теперь все времена свободны.")


def send_portfolio_to(chat_id: int, user_id: int) -> None:
    _clear_active(chat_id)
    rows = q_all("SELECT file_id, caption FROM portfolio")
    if not rows:
        markup = preview_exit_kb() if is_preview(user_id) else main_menu(user_id)
        send_screen(chat_id, "📭 В портфолио пока нет фото. Совсем скоро здесь появятся работы.", markup)
        return
    media_group = [types.InputMediaPhoto(media=row["file_id"]) for row in rows[:10]]
    sent = bot.send_media_group(chat_id, media_group)
    ids = []
    if isinstance(sent, (list, tuple)):
        for item in sent:
            message_id = _message_id(item)
            if message_id:
                ids.append(message_id)
    elif sent:
        message_id = _message_id(sent)
        if message_id:
            ids.append(message_id)
    final = send_screen(
        chat_id,
        "📁 Работы мастера ✨",
        preview_exit_kb() if is_preview(user_id) else main_menu(user_id),
    )
    if final:
        ids.append(_message_id(final))
    _portfolio_messages[chat_id] = [x for x in ids if x]


@bot.message_handler(func=lambda m: m.text == BTN_PORTFOLIO)
def show_portfolio(message):
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    send_portfolio_to(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["add_photo"])
def cmd_add_photo(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Добавлять фото может только мастер.")
        return
    msg = bot.send_message(message.chat.id, "📸 Отправь фото, которое хочешь добавить в портфолио. Можно с подписью.")
    bot.register_next_step_handler(msg, save_portfolio_photo)


@bot.message_handler(commands=["del_photo"])
def cmd_del_photo(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "🌷 Фото удалено.")
        return
    rows = q_all("SELECT id, file_id, caption FROM portfolio WHERE master_id=%s", (message.from_user.id,))
    if not rows:
        send_screen(message.chat.id, "📭 В портфолио пока нет фото для удаления.", main_menu(message.from_user.id))
        return
    chunk_size = 9
    chunks = [rows[i:i + chunk_size] for i in range(0, len(rows), chunk_size)]
    send_del_portfolio_chunk(message.chat.id, chunks[0], 0, len(chunks))


def send_portfolio_chunk(chat_id, chunk, chunk_index, total_chunks):
    media_group = [types.InputMediaPhoto(media=row["file_id"]) for row in chunk]
    bot.send_media_group(chat_id, media_group)
    if chunk_index + 1 < total_chunks:
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("➡️ Дальше", callback_data=f"port:{chunk_index + 1}"))
        send_screen(chat_id, "📁 Ещё фото:", reply_markup=kb)


def send_del_portfolio_chunk(chat_id, chunk, chunk_index, total_chunks):
    media_group = []
    kb_list = []
    for index, row in enumerate(chunk):
        media_group.append(types.InputMediaPhoto(media=row["file_id"]))
        kb_list.append(types.InlineKeyboardButton(
            f"🗑️ Удалить фото {index + 1}",
            callback_data=f"delport:{row['id']}"
        ))
    bot.send_media_group(chat_id, media_group)
    kb = types.InlineKeyboardMarkup(row_width=1)
    for btn in kb_list:
        kb.add(btn)
    if chunk_index > 0:
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data=f"delport_nav:{chunk_index - 1}"))
    if chunk_index + 1 < total_chunks:
        kb.add(types.InlineKeyboardButton("Вперёд ➡️", callback_data=f"delport_nav:{chunk_index + 1}"))
    send_screen(chat_id, "📁 Нажми на кнопку под фото, которое хочешь удалить.", reply_markup=kb)


def save_portfolio_photo(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not message.photo:
        send_screen(message.chat.id, "❌ Пожалуйста, отправь фото.", main_menu(message.from_user.id))
        return
    file_id = message.photo[-1].file_id
    caption = message.caption or ""
    q_exec("INSERT INTO portfolio (master_id, file_id, caption) VALUES (%s, %s, %s)",
           (message.from_user.id, file_id, caption))
    send_screen(message.chat.id, "✅ Фото добавлено в портфолио!", main_menu(message.from_user.id))


# ==========================================================
# 7. CALLBACK-ОБРАБОТЧИК
# ==========================================================

@bot.callback_query_handler(func=lambda call: True)
def on_callback(call):
    data = call.data or ""
    if not data.startswith("busy:"):
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass

    user_id = call.from_user.id
    _chat = getattr(call.message, "chat", None)
    if _chat is not None:
        had_question_prompt = bool(_question_prompts.get(_chat.id))
        _drop_question_prompt(_chat.id)
        if had_question_prompt:
            clear_state(user_id)

    try:
        if data == "preview:enter":
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Просмотр доступен только мастеру.")
                return
            set_preview(user_id, True)
            clear_state(user_id)
            clear_pending_steps(call.message.chat.id)
            _clear_active(call.message.chat.id)
            send_client_welcome(call.message.chat.id, user_id, preview=True)
        elif data == "preview:exit":
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Доступно только мастеру.")
                return
            set_preview(user_id, False)
            clear_state(user_id)
            clear_pending_steps(call.message.chat.id)
            _clear_active(call.message.chat.id)
            send_admin_panel(call.message.chat.id)
        elif data == "preview:home":
            if not is_admin(user_id) or not is_preview(user_id):
                safe_edit(call, "⛔️ Просмотр недоступен.")
                return
            clear_state(user_id)
            _clear_active(call.message.chat.id)
            send_client_welcome(call.message.chat.id, user_id, preview=True)
        elif is_preview(user_id) and not preview_callback_allowed(data):
            preview_callback_denied(call, user_id)
        elif data == "start:book":
            _drop_question_prompt(call.message.chat.id)
            clear_state(user_id)
            if not is_admin(user_id) and is_client_blacklisted(user_id):
                send_screen(
                    call.message.chat.id,
                    "🚫 <b>Онлайн-запись недоступна</b>\n\nНапиши нам — подберём время вручную.",
                    main_menu(user_id),
                )
                return
            show_services_screen(call.message.chat.id, user_id)
        elif data == "start:portfolio":
            _drop_question_prompt(call.message.chat.id)
            send_portfolio_to(call.message.chat.id, user_id)
        elif data == "my:list":
            _drop_question_prompt(call.message.chat.id)
            show_my_bookings(call.message.chat.id, user_id, call=call)
        elif data.startswith("mvday:"):
            _, old_id, sid, date_iso = data.split(":", 3)
            show_times(call, int(sid), date_iso, move_id=int(old_id))
        elif data.startswith("mvslot:"):
            _, old_id, new_id = data.split(":", 2)
            do_move(call, int(old_id), int(new_id))
        elif data.startswith("mvback:"):
            show_my_bookings(call.message.chat.id, user_id, call=call)
        elif data.startswith("mvd:"):
            _, old_id, sid, offset = data.split(":", 3)
            show_dates(call, int(sid), int(offset), move_id=int(old_id))
        elif data.startswith("cf:"):
            confirm_visit(call, int(data.split(":")[1]))
        elif data.startswith("cc:"):
            cancel_visit(call, int(data.split(":")[1]))
        elif data.startswith("mv:"):
            start_move(call, int(data.split(":")[1]))
        elif data.startswith("svc:"):
            show_dates(call, int(data.split(":")[1]))
        elif data.startswith("dts:"):
            _, sid, offset = data.split(":", 2)
            show_dates(call, int(sid), int(offset))
        elif data.startswith("day:"):
            _, sid, date_iso = data.split(":", 2)
            show_times(call, int(sid), date_iso)
        elif data.startswith("busy:"):
            bot.answer_callback_query(call.id, "Это время уже занято — выбери другое")
        elif data.startswith("slot:"):
            start_confirm(call, int(data.split(":")[1]))
        elif data.startswith("skip:"):
            slot_id = int(data.split(":")[1])
            slot = get_slot(slot_id)
            if not slot or slot["is_booked"]:
                clear_state(user_id)
                safe_edit(call, "Это время уже заняли. Нажми «📅 Записаться».")
                return
            set_state(user_id, "await_confirm", slot_id=slot_id, comment="-")
            name = get_client_name(user_id) or "Клиент"
            safe_edit(call, confirm_text(slot, name, "-"), confirm_kb(slot_id))
        elif data.startswith("conf:"):
            do_book(call, int(data.split(":")[1]))
        elif data.startswith("bname:"):
            target = get_slot(int(data.split(":", 1)[1]))
            if not target:
                safe_edit(call, "Запись не найдена. Начни заново: «📅 Записаться».",
                          main_menu(user_id))
                return
            set_state(user_id, "await_name", slot_id=target["id"])
            kb = types.InlineKeyboardMarkup()
            kb.row(
                types.InlineKeyboardButton(
                    "◀️ Назад",
                    callback_data=f"day:{target['service_id']}:{target['date']}"),
                types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
            )
            safe_edit(
                call,
                "Шаг 4 из 5\n\n<b>Как тебя зовут?</b>\n"
                "Напиши имя — сохраню его для следующих записей.\n──────────────",
                kb,
            )
        elif data.startswith("chg:"):
            slot = get_slot(int(data.split(":")[1]))
            if not slot:
                safe_edit(call, "Запись не найдена. Начни заново: «📅 Записаться».")
                return
            clear_state(user_id)
            show_times(call, slot["service_id"], slot["date"])
        elif data == "back:services":
            kb = services_kb("svc")
            if not kb.keyboard:
                markup = preview_exit_kb() if is_preview(user_id) else main_menu(user_id)
                safe_edit(call, "Пока нет доступных услуг.", markup)
                return
            if is_preview(user_id):
                add_preview_back(kb)
            else:
                kb.row(types.InlineKeyboardButton("◀️ В меню", callback_data="back_to_main"))
            safe_edit(call, "Шаг 1 из 5\n\n💅 <b>Выбери услугу</b>\nПокажу свободное время и цену.", kb)
        elif data.startswith("cal:"):
            slot_id = int(data.split(":")[1])
            slot = get_slot(slot_id)
            if not slot:
                safe_edit(call, "Запись не найдена.")
                return
            calendar_url = calendar_link(slot)
            bot.answer_callback_query(call.id, "📅 Открываю календарь...")
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("📅 Добавить в календарь", url=calendar_url))
            safe_edit(
                call,
                "📅 <b>Добавь запись в календарь</b>\n\nНажми на кнопку ниже.",
                reply_markup=kb,
            )
        elif data.startswith("delport:"):
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Удалять фото может только мастер.")
                return
            photo_id = int(data.split(":")[1])
            q_exec("DELETE FROM portfolio WHERE id=%s", (photo_id,))
            bot.answer_callback_query(call.id, "🗑️ Фото удалено. Обновляю список...")
            cmd_del_photo(call.message)
        elif data.startswith("delport_nav:"):
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Доступно только мастеру.")
                return
            chunk_index = int(data.split(":")[1])
            rows = q_all("SELECT id, file_id, caption FROM portfolio")
            chunk_size = 9
            chunks = [rows[i:i + chunk_size] for i in range(0, len(rows), chunk_size)]
            send_del_portfolio_chunk(call.message.chat.id, chunks[chunk_index], chunk_index, len(chunks))
            bot.answer_callback_query(call.id, "📂 Загружаю следующую партию...")
        elif data.startswith("ans_q:"):
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Отвечать на вопросы может только мастер.")
                return
            q_id = int(data.split(":")[1])
            row = q_one("SELECT user_id, question_text FROM questions WHERE id=%s", (q_id,))
            if not row:
                safe_edit(call, "❌ Вопрос не найден.", admin_menu_kb())
                return
            set_state(call.from_user.id, "reply_to_q", q_id=q_id, client_id=row["user_id"])
            msg = bot.send_message(call.from_user.id, f"✍️ Напиши ответ на вопрос клиента:\n\n💬 {row['question_text']}")
            bot.register_next_step_handler(msg, save_master_reply)
        elif data == "faq_start":
            chat_id = call.message.chat.id
            user_id = call.from_user.id
            _clear_active(chat_id)
            row = q_one("SELECT value FROM config WHERE key='faq_text'")
            faq_text = row["value"] if row else "Текст FAQ не найден."
            kb = types.InlineKeyboardMarkup()
            if is_preview(user_id):
                add_preview_back(kb)
                send_screen(chat_id, faq_text, kb)
                prompt = safe_send(chat_id, "✍️ Если у тебя есть вопрос, напиши его прямо сейчас. Мастер ответит, как только освободится.")
                if prompt:
                    _track_id(_question_prompts, chat_id, prompt)
                    set_state(user_id, "await_client_question")
                return
            kb.add(types.InlineKeyboardButton("⬅️ Вернуться", callback_data="back_to_main"))
            send_screen(chat_id, faq_text, kb)
            prompt = safe_send(chat_id, "✍️ Если у тебя есть вопрос, напиши его прямо сейчас. Мастер ответит, как только освободится.")
            if prompt:
                _track_id(_question_prompts, chat_id, prompt)
                set_state(user_id, "await_client_question")
        elif data == "back_to_main":
            if is_preview(user_id):
                set_preview(user_id, False)
                clear_state(user_id)
                _clear_active(call.message.chat.id)
                send_admin_panel(call.message.chat.id)
                return
            clear_state(call.from_user.id)
            _clear_active(call.message.chat.id)
            send_screen(
                call.message.chat.id,
                "🏠 <b>Главное меню</b>\n\nВыбери действие 👇",
                main_menu(call.from_user.id),
            )
        elif data == "abort":
            if is_preview(user_id):
                clear_state(user_id)
                safe_edit(
                    call,
                    "👁 <b>Предварительный просмотр</b>\n\n"
                    "Реальная запись не создана.",
                    preview_result_kb(),
                )
                return
            clear_state(user_id)
            _delete_user_inputs(user_id)
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("📅 Выбрать время", callback_data="start:book"))
            kb.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
            safe_edit(
                call,
                "❌ <b>Запись не подтверждена</b>\n\nВсё в порядке — можно выбрать другое время.",
                kb,
            )
        elif data.startswith("cxl:"):
            do_unbook(call, int(data.split(":")[1]))
        elif (data.startswith("adm:") or data.startswith("aslot:") or data.startswith("adel:")
              or data.startswith("gsvc:") or data.startswith("delsvc:")
              or data.startswith("deld") or data.startswith("delsl")
              or data.startswith("cl:") or data.startswith("clp:")
              or data.startswith("clnote:") or data.startswith("bl:")
              or data.startswith("unbl:") or data.startswith("clname:")):
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Доступно только мастеру.")
                return
            handle_admin_callback(call, data)
        elif data.startswith("port:"):
            chunk_index = int(data.split(":")[1])
            rows = q_all("SELECT file_id, caption FROM portfolio")
            chunk_size = 9
            chunks = [rows[i:i + chunk_size] for i in range(0, len(rows), chunk_size)]
            if chunk_index >= len(chunks):
                chunk_index = len(chunks) - 1
            send_portfolio_chunk(call.message.chat.id, chunks[chunk_index], chunk_index, len(chunks))
            bot.answer_callback_query(call.id, "📁 Загружаю следующее...")
        else:
            safe_edit(call, "Не понял кнопку. Открой меню командой /start")

    except Exception as exc:
        logger.exception("Ошибка в callback '%s': %s", data, exc)
        alert_admin_error(f"Кнопка: {data[:40]}", exc)
        send_screen(user_id, "⚠️ Что-то пошло не так. Попробуй ещё раз или напиши /start")


def save_master_reply(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    state = get_state(message.from_user.id)
    if not state or state.get("step") != "reply_to_q":
        return
    q_id = state["data"]["q_id"]
    client_id = state["data"]["client_id"]
    answer = message.text.strip()
    if len(answer) < 2:
        send_screen(message.chat.id, "Ответ слишком короткий.")
        return
    _safe_delete(message.chat.id, getattr(message, "message_id", None))
    q_exec("UPDATE questions SET answer_text=%s, is_answered=1 WHERE id=%s", (answer, q_id))
    clear_state(message.from_user.id)
    send_screen(message.chat.id, "✅ Ответ сохранён! Он отправлен клиенту.")
    try:
        q = q_one("SELECT question_text, confirmation_message_id FROM questions WHERE id=%s", (q_id,))
        if q:
            sent = bot.send_message(
                client_id,
                f"📬 <b>Ответ от мастера:</b>\n\n💬 Ваш вопрос: {q['question_text']}\n✍️ Ответ: {answer}",
            )
            if sent:
                confirmation_id = q.get("confirmation_message_id")
                if confirmation_id:
                    _safe_delete(client_id, confirmation_id)
                    if _message_id(_screen_id(client_id)) == _message_id(confirmation_id):
                        _screen_clear(client_id)
    except Exception as e:
        logger.error(f"Не удалось отправить ответ клиенту: {e}")


def confirm_text(slot, client_name: str, comment: str = "-") -> str:
    lines = [
        "Шаг 4 из 4",
        "",
        "<b>Проверь запись</b>",
        "",
        f"👤 {esc(client_name)}",
        f"💅 {esc(slot['service_name'] or 'услуга')}",
        f"📅 {fmt_date(slot['date'])} · {esc(slot['time'])}",
        f"⏱ {slot['duration'] or 0} мин",
        f"💰 <b>{fmt_price(slot['price'])}</b>",
    ]
    if comment and comment != "-":
        lines += ["", f"📝 {esc(comment)}"]
    lines += ["", "Всё верно?"]
    return "\n".join(lines)


def confirm_text_with_comment(slot, client_name: str, comment: str) -> str:
    return confirm_text(slot, client_name, comment)


def show_dates(call, service_id: int, offset: int = 0, move_id=None) -> None:
    service = get_service(service_id)
    if not service:
        safe_edit(call, "Услуга не найдена. Начни запись заново: «📅 Записаться».")
        return
    dates = free_dates(service_id)
    if not dates:
        kb = types.InlineKeyboardMarkup()
        back = f"mvback:{move_id}" if move_id else "back:services"
        label = "◀️ К записи" if move_id else "◀️ Назад"
        kb.add(types.InlineKeyboardButton(label, callback_data=back))
        if is_preview(call.from_user.id):
            add_preview_back(kb)
        safe_edit(call, f"На услугу <b>{esc(service['name'])}</b> пока нет свободного времени.", kb)
        return

    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    page_size = 6
    max_offset = max(0, ((len(dates) - 1) // page_size) * page_size)
    offset = min(max(0, offset), max_offset)
    page = dates[offset:offset + page_size]

    buttons = [
        types.InlineKeyboardButton(
            text=date_button_label(row["date"], row["cnt"]),
            callback_data=(f"mvday:{move_id}:{service_id}:{row['date']}" if move_id
                           else f"day:{service_id}:{row['date']}"),
        )
        for row in page
    ]
    kb = types.InlineKeyboardMarkup()
    for i in range(0, len(buttons), 2):
        kb.row(*buttons[i:i + 2])

    nav = []
    def _nav_cb(value: int) -> str:
        return f"mvd:{move_id}:{service_id}:{value}" if move_id else f"dts:{service_id}:{value}"

    if offset > 0:
        nav.append(types.InlineKeyboardButton("‹ Раньше", callback_data=_nav_cb(max(0, offset - page_size))))
    if offset + page_size < len(dates):
        nav.append(types.InlineKeyboardButton("Позже ›", callback_data=_nav_cb(offset + page_size)))
    if nav:
        kb.row(*nav)
    if move_id:
        kb.row(types.InlineKeyboardButton("◀️ К записи", callback_data=f"mvback:{move_id}"))
    else:
        kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="back:services"))
    if is_preview(call.from_user.id):
        add_preview_back(kb)

    head = ("🕒 <b>Перенос записи</b>\n\n" if move_id else "Шаг 2 из 5\n\n")
    safe_edit(
        call,
        (f"{head}<b>{esc(service['name'])}</b> · {fmt_price(service['price'])}\n"
         f"{service['duration']} мин\n\n"
         "Выбери день — покажу свободное время.\n"
         "Цифра на кнопке — число окон."),
        kb,
    )


def show_times(call, service_id: int, date_iso: str, move_id=None, note=None) -> None:
    service = get_service(service_id)
    slots = free_slots_on_date(service_id, date_iso)
    if not service:
        safe_edit(call, "Услуга не найдена. Начни запись заново: «📅 Записаться».")
        return
    back_cb = f"mvd:{move_id}:{service_id}:0" if move_id else f"svc:{service_id}"
    back_label = "◀️ Назад"
    kb = types.InlineKeyboardMarkup()

    free_ids = {row["id"] for row in slots}
    now = now_local().replace(tzinfo=None)
    now_min = now.hour * 60 + now.minute
    is_today = date_iso == today_str()
    time_buttons = []
    for row in all_slots_on_date(service_id, date_iso):
        if is_today and hm_to_min(row["time"]) <= now_min:
            continue
        if move_id and not can_move({"date": date_iso, "time": row["time"]}):
            continue
        if row["id"] in free_ids:
            cb = f"mvslot:{move_id}:{row['id']}" if move_id else f"slot:{row['id']}"
            time_buttons.append(types.InlineKeyboardButton(
                text=f"🟢 {row['time']}", callback_data=cb))
        else:
            time_buttons.append(types.InlineKeyboardButton(
                text=f"🔴 {row['time']}", callback_data=f"busy:{row['id']}"))

    if not time_buttons:
        kb.add(types.InlineKeyboardButton(back_label, callback_data=back_cb))
        if is_preview(call.from_user.id):
            add_preview_back(kb)
        safe_edit(
            call,
            f"На {fmt_date(date_iso)} свободного времени уже нет.\n\nВыбери другой день — я рядом.",
            kb,
        )
        return

    for i in range(0, len(time_buttons), 3):
        kb.row(*time_buttons[i:i + 3])
    kb.row(types.InlineKeyboardButton(back_label, callback_data=back_cb))
    if is_preview(call.from_user.id):
        add_preview_back(kb)
    head = ("🕒 <b>Перенос записи</b>\n\n" if move_id else "Шаг 3 из 5\n\n")
    if note:
        head = f"{note}\n\n{head}"
    legend = "\n\n🟢 свободно · 🔴 занято" if len(free_ids) < len(time_buttons) else ""
    safe_edit(
        call,
        (f"{head}<b>{esc(service['name'])}</b> · {fmt_price(service['price'])}\n"
         f"📅 {fmt_date(date_iso)}\n\n"
         f"Выбери удобное время:{legend}"),
        kb,
    )


def confirm_kb(slot_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✅ Подтвердить", callback_data=f"conf:{slot_id}"))
    kb.row(
        types.InlineKeyboardButton("◀️ Назад", callback_data=f"chg:{slot_id}"),
        types.InlineKeyboardButton("❌ Отмена", callback_data="abort"),
    )
    return kb


def start_confirm(call, slot_id: int) -> None:
    slot = get_slot(slot_id)
    if not slot or slot["is_booked"]:
        safe_edit(call, "Это время только что заняли. Выбери другое.")
        return
    user_id = call.from_user.id
    if is_preview(user_id):
        safe_edit(
            call,
            confirm_text(slot, get_client_name(user_id) or "Клиент", "-")
            + "\n\n👁 <i>Режим просмотра: реальная запись не будет создана.</i>",
            preview_confirm_kb(slot_id),
        )
        return
    name = get_client_name(user_id)
    if not name:
        set_state(user_id, "await_name", slot_id=slot_id)
        kb = types.InlineKeyboardMarkup()
        kb.row(
            types.InlineKeyboardButton("◀️ Назад", callback_data=f"day:{slot['service_id']}:{slot['date']}"),
            types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
        )
        safe_edit(
            call,
            "Шаг 4 из 5\n\n<b>Как тебя зовут?</b>\n"
            "Напиши имя — сохраню его для следующих записей.\n──────────────",
            kb,
        )
        return
    set_state(user_id, "await_comment", slot_id=slot_id)
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("➡️ Пропустить", callback_data=f"skip:{slot_id}"))
    kb.row(
        types.InlineKeyboardButton("◀️ Назад", callback_data=f"bname:{slot_id}"),
        types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
    )
    safe_edit(
        call,
        "Шаг 5 из 5\n\n💬 <b>Пожелания к записи</b>\n"
        "Напиши, что важно учесть.\n──────────────",
        reply_markup=kb,
    )


def _move_kb(slot) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(
        "🕒 Выбрать другое время",
        callback_data=f"mvd:{slot['id']}:{slot['service_id']}:0",
    ))
    kb.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
    return kb


def start_move(call, slot_id: int) -> None:
    user_id = call.from_user.id
    slot = get_slot(slot_id)
    if not slot or not slot["is_booked"] or slot["client_id"] != user_id:
        safe_edit(call, "Эта запись уже неактивна.", main_menu(user_id))
        return
    if not can_move(slot):
        safe_edit(
            call,
            "⏳ <b>Перенос недоступен</b>\n\n"
            "До записи меньше 2 часов. Напиши мастеру — подберём время вручную.",
            main_menu(user_id),
        )
        return
    clear_state(user_id)
    show_dates(call, slot["service_id"], 0, move_id=slot_id)


def do_move(call, old_slot_id: int, new_slot_id: int) -> None:
    user_id = call.from_user.id
    old_slot = get_slot(old_slot_id)
    if not old_slot or not old_slot["is_booked"] or old_slot["client_id"] != user_id:
        safe_edit(call, "Эта запись уже неактивна.", main_menu(user_id))
        return
    if not can_move(old_slot):
        safe_edit(call, "⏳ <b>Перенос недоступен</b>\n\nДо записи меньше 2 часов.",
                  main_menu(user_id))
        return
    new_slot = get_slot(new_slot_id)
    if not new_slot:
        show_times(call, old_slot["service_id"], old_slot["date"], move_id=old_slot_id,
                   note="Это время уже недоступно — вот актуальные окна:")
        return
    if new_slot["is_booked"]:
        show_times(call, old_slot["service_id"], new_slot["date"], move_id=old_slot_id,
                   note="Это время только что заняли — вот актуальные окна:")
        return
    if not can_move(new_slot):
        safe_edit(call, "⏳ <b>Слишком поздно</b>\n\nДо выбранного времени меньше 2 часов.",
                  _move_kb(old_slot))
        return

    result = move_booking(old_slot_id, new_slot_id, user_id)
    if result is None:
        safe_edit(call, "⚠️ Не удалось перенести запись. Попробуй ещё раз.", _move_kb(old_slot))
        return
    if result == "busy":
        show_times(call, old_slot["service_id"], new_slot["date"], move_id=old_slot_id,
                   note="Это время только что заняли — вот актуальные окна:")
        return
    if result == "late":
        safe_edit(call, "⏳ <b>Слишком поздно</b>\n\nДо записи меньше 2 часов — перенос закрыт.",
                  main_menu(user_id))
        return

    new_slot = get_slot(new_slot_id) or new_slot
    booking_code = f"AB-{int(new_slot_id):04d}"

    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list"),
        types.InlineKeyboardButton("📅 В календарь", url=calendar_link(new_slot)),
    )
    kb.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
    safe_edit(
        call,
        "🕒 <b>Запись перенесена</b>\n\n"
        f"💅 {esc(new_slot['service_name'] or 'услуга')}\n"
        f"Было: {fmt_date(old_slot['date'])} · {esc(old_slot['time'])}\n"
        f"Стало: <b>{fmt_date(new_slot['date'])} · {esc(new_slot['time'])}</b>\n"
        f"🔖 Новый код: <code>{booking_code}</code>",
        kb,
    )
    notify_admin(
        "🕒 <b>ПЕРЕНОС ЗАПИСИ</b>\n\n"
        f"👤 {esc(old_slot['client_name'] or call.from_user.first_name)} "
        f"(id {user_id})\n"
        f"💅 {esc(new_slot['service_name'] or 'услуга')}\n"
        f"Было: {fmt_date(old_slot['date'])} в {esc(old_slot['time'])}\n"
        f"Стало: {fmt_date(new_slot['date'])} в {esc(new_slot['time'])}"
    )
    logger.info("Перенос: slot=%s -> %s user=%s", old_slot_id, new_slot_id, user_id)


_confirm_locks = {}


def do_book(call, slot_id: int) -> None:
    user_id = call.from_user.id
    if is_preview(user_id):
        clear_state(user_id)
        safe_edit(
            call,
            "👁 <b>Предварительный просмотр</b>\n\n"
            "Это предварительный просмотр. Реальная запись не создана.",
            preview_result_kb(),
        )
        return
    if not is_admin(user_id) and is_client_blacklisted(user_id):
        safe_edit(call, "🚫 <b>Онлайн-запись недоступна</b>\n\nНапиши нам — подберём время вручную.")
        return
    key = (user_id, slot_id)
    lock = _confirm_locks.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        # Параллельный дубль того же подтверждения — молча игнорируем.
        logger.info("Пропущен дубль confirm: user=%s slot=%s", user_id, slot_id)
        return
    try:
        state = get_state(user_id)
        comment = "-"
        if state and state.get("step") == "await_confirm":
            saved = state.get("data") or {}
            try:
                saved_slot = int(saved.get("slot_id", 0))
            except (TypeError, ValueError):
                saved_slot = 0
            if saved_slot == int(slot_id):
                comment = (saved.get("comment") or "-").strip() or "-"
        clear_state(user_id)
        name = get_client_name(user_id) or (call.from_user.first_name or "Клиент")
        slot = get_slot(slot_id)
        if not slot:
            safe_edit(call, "Слот не найден. Попробуй записаться заново.")
            return
        book_result = book_slot(slot_id, user_id, name)
        if book_result is None:
            safe_edit(call, "⚠️ Техническая ошибка при записи. Попробуй ещё раз через минуту.")
            return
        if book_result is False:
            safe_edit(call, "Это время занял другой клиент. Выбери другое: " + BTN_BOOK)
            return

        booking_code = f"AB-{int(slot_id):04d}"
        kb_success = types.InlineKeyboardMarkup(row_width=2)
        kb_success.row(
            types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list"),
            types.InlineKeyboardButton("📅 В календарь", url=calendar_link(slot)),
        )
        if can_move(slot):
            kb_success.add(types.InlineKeyboardButton("🕒 Перенести", callback_data=f"mv:{int(slot_id)}"))
        kb_success.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
        text_success = (
            f"🥳 <b>Запись успешно оформлена!</b>\n\n"
            "Мы забронировали для вас окошко. Ждем вас в нашей студии.\n"
            "Накануне пришлем напоминание.\n\n"
            f"💅 <b>{esc(slot['service_name'] or 'услуга')}</b> · "
            f"{fmt_date(slot['date'])} · {esc(slot['time'])}\n"
            f"💰 {fmt_price(slot['price'])}\n"
            f"🎟 Код вашей записи: <code>{booking_code}</code>"
        )
        try:
            bot.send_chat_action(call.message.chat.id, "upload_photo")
        except Exception:
            pass
        banner = None
        try:
            banner = render_success_banner(
                MASTER_NAME or "мастер",
                slot["service_name"] or "услуга",
                f"{fmt_date(slot['date'])} · {slot['time']}",
                f"{slot['service_name'] or 'услуга'} · {fmt_price(slot['price'])}",
                booking_code,
                name=name,
            )
        except Exception as exc:
            logger.error("Баннер записи: %s", exc)
        sent = None
        if banner:
            sent = send_banner(
                call.message.chat.id,
                banner,
                (f"🥳 <b>Запись успешно оформлена!</b>\n\n"
                 "Мы забронировали для вас окошко. Ждем вас в нашей студии.\n"
                 "Накануне пришлем напоминание.\n\n"
                 f"🎟 Код вашей записи: <code>{booking_code}</code>"),
                kb_success,
            )
        if sent:
            _remember_screen(call.message.chat.id, sent, photo=True)
            old_id = getattr(call.message, "message_id", None)
            if old_id and old_id != sent.message_id:
                _safe_delete(call.message.chat.id, old_id)
        else:
            safe_edit(call, text_success, kb_success)
        _delete_user_inputs(call.message.chat.id)

        try:
            schedule_slot_reminders(slot_id, user_id, slot["service_name"], slot["date"], slot["time"])
        except Exception as exc:
            logger.warning("Напоминание для слота %s: %s", slot_id, exc)

        username = f"@{call.from_user.username}" if call.from_user.username else "—"
        admin_text = ("🔔 <b>НОВАЯ ЗАПИСЬ</b>\n\n"
            f"👤 {esc(name)} ({esc(username)}, id {user_id})\n"
            f"💅 {esc(slot['service_name'] or 'услуга')}\n"
            f"🗓 {fmt_date(slot['date'])} в {esc(slot['time'])}\n"
            f"🔖 Код записи: <code>{booking_code}</code>\n")
        if comment and comment != "-":
            admin_text += f"📝 Пожелание: {esc(comment)}\n"
        try:
            client = get_client(user_id)
            note = (client["notes"] or "").strip() if client else ""
        except Exception as exc:
            logger.warning("Не удалось прочитать заметку клиента %s: %s", user_id, exc)
            note = ""
        if note:
            admin_text += f"🗒 Заметка: {esc(note)}\n"
        admin_text += f"💰 {fmt_price(slot['price'])} · ⏱ {slot['duration'] or 0} мин"
        note_kb = types.InlineKeyboardMarkup()
        note_kb.add(types.InlineKeyboardButton("🗒 Заметка", callback_data=f"clnote:{user_id}"))
        notify_admin(admin_text, note_kb)
        logger.info("Запись: slot=%s user=%s comment=%s", slot_id, user_id, comment)
    finally:
        try:
            lock.release()
        finally:
            _confirm_locks.pop(key, None)


def do_unbook(call, slot_id: int) -> None:
    user_id = call.from_user.id
    slot = get_slot(slot_id)
    if not slot or not slot["is_booked"] or slot["client_id"] != user_id:
        safe_edit(call, "Эта запись уже неактивна.")
        return
    if not unbook_slot(slot_id, user_id):
        safe_edit(call, "⚠️ Не удалось отменить запись.")
        return
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list"))
    kb.row(
        types.InlineKeyboardButton("📅 Записаться", callback_data="start:book"),
        types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
    )
    safe_edit(
        call,
        ("✅ <b>Запись отменена</b>\n\n"
         f"💅 {esc(slot['service_name'] or 'услуга')}\n"
         f"📅 {fmt_date(slot['date'])} · {esc(slot['time'])}\n\n"
         "Спасибо, что предупредили. Слот снова свободен."),
        kb,
    )
    notify_admin("⚠️ <b>ОТМЕНА ЗАПИСИ</b>\n\n"
        f"👤 {esc(slot['client_name'] or call.from_user.first_name)} (id {user_id})\n"
        f"💅 {esc(slot['service_name'] or 'услуга')}\n"
        f"🗓 {fmt_date(slot['date'])} в {esc(slot['time'])}\n"
        "🟢 Слот снова свободен.")
    logger.info("Отмена: slot=%s user=%s", slot_id, user_id)


# --------------- админские callback-и ----------------

def _render_delslot_day(call, service_id: int, date_iso: str, note=None) -> None:
    service = get_service(service_id)
    rows = q_all("""
        SELECT id, time FROM slots
        WHERE service_id = %s AND date = %s AND is_booked = 0
        ORDER BY time
    """, (service_id, date_iso))
    kb = types.InlineKeyboardMarkup()
    for row in rows:
        kb.add(types.InlineKeyboardButton(
            text=f"🗑 {row['time']}", callback_data=f"delsl1:{row['id']}"))
    kb.add(types.InlineKeyboardButton("◀️ К дням", callback_data=f"delsl:{service_id}"))
    head = f"🗑 <b>{esc(service['name']) if service else 'Услуга'}</b>\n📅 {fmt_date(date_iso)}\n\n"
    if note:
        head = f"{note}\n\n{head}"
    if not rows:
        safe_edit(call, head + "Свободных слотов на этот день нет.", kb)
        return
    safe_edit(call, head + "Нажми на время, чтобы удалить слот.", kb)


def delete_service_safely(service_id: int) -> tuple[bool, int]:
    """Delete a service only when it has no booked slots; preserve bookings."""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                # Блокируем слоты до проверки, чтобы параллельная запись не
                # превратила свободный слот в занятый между проверкой и удалением.
                cur.execute(
                    "SELECT id, is_booked FROM slots WHERE service_id=%s ORDER BY id FOR UPDATE",
                    (service_id,),
                )
                locked_slots = cur.fetchall()
                booked_count = sum(1 for row in locked_slots if int(row[1]) == 1)
                if booked_count:
                    return False, booked_count
                cur.execute("DELETE FROM slots WHERE service_id=%s AND is_booked=0", (service_id,))
                cur.execute("DELETE FROM services WHERE id=%s", (service_id,))
                deleted_service = cur.rowcount
                return deleted_service == 1, 0
    except Exception as exc:
        logger.exception("Не удалось безопасно удалить услугу %s: %s", service_id, exc)
        return False, 0


def handle_admin_callback(call, data: str) -> None:
    user_id = call.from_user.id
    if preview_callback_denied(call, user_id):
        return

    if data == "adm:menu":
        clear_state(user_id)
        _clear_active(call.message.chat.id)
        send_admin_panel(call.message.chat.id)

    elif data == "adm:bookings":
        clear_state(user_id)
        safe_edit(call, "📅 <b>Записи</b>\n\nЧто показать?", admin_bookings_kb())

    elif data == "adm:schedule":
        clear_state(user_id)
        safe_edit(call, "🗓 <b>Расписание</b>\n\nУправление слотами.", admin_schedule_kb())

    elif data == "adm:services":
        clear_state(user_id)
        safe_edit(call, "🧾 <b>Услуги</b>\n\nДобавить или удалить позицию.", admin_services_kb())

    elif data == "adm:more":
        clear_state(user_id)
        safe_edit(call, "⚙️ <b>Ещё</b>\n\nПолезные разделы.", admin_more_kb())

    elif data == "adm:add_service":
        set_state(user_id, "svc_name")
        safe_edit(call, "🧾 <b>Новая услуга</b>\n\nШаг 1/3. Введи название:\nОтмена — /cancel")

    elif data == "adm:add_slot":
        kb = services_kb("aslot")
        if not kb.keyboard:
            safe_edit(call, "Сначала добавь хотя бы одну услугу.", admin_schedule_kb())
            return
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:schedule"))
        safe_edit(call, "➕ <b>Новый слот</b>\n\nДля какой услуги?", kb)

    elif data == "adm:today":
        rows = all_bookings(only_today=True)
        if not rows:
            safe_edit(call, "📆 На сегодня записей нет. Отдыхай 😎", admin_bookings_kb())
            return
        lines = [f"📆 <b>Записи на {fmt_date(today_str())}</b>", ""]
        total = 0
        for row in rows:
            total += row["price"] or 0
            lines.append(f"🕒 <b>{esc(row['time'])}</b> — {esc(row['client_name'] or '—')} · "
                         f"{esc(row['service_name'] or 'услуга')} · {fmt_price(row['price'])}")
        lines.append(f"\n💰 Итого за день: <b>{fmt_price(total)}</b>")
        safe_edit(call, "\n".join(lines), admin_bookings_kb())

    elif data == "adm:all":
        rows = all_bookings()
        if not rows:
            safe_edit(call, "📚 Активных записей нет.", admin_bookings_kb())
            return
        lines = ["📚 <b>Все активные записи</b>", ""]
        current_date = None
        for row in rows:
            if row["date"] != current_date:
                current_date = row["date"]
                lines.append(f"\n<b>🗓 {fmt_date(current_date)}</b>")
            lines.append(f"  🕒 {esc(row['time'])} — {esc(row['client_name'] or '—')} · "
                         f"{esc(row['service_name'] or 'услуга')} · {fmt_price(row['price'])}")
        safe_edit(call, "\n".join(lines), admin_bookings_kb())

    elif data == "adm:clients":
        clear_state(user_id)
        show_clients_page(call, 0)

    elif data.startswith("clp:"):
        try:
            offset = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            offset = 0
        show_clients_page(call, offset)

    elif data == "adm:clients_find":
        set_state(user_id, "client_search")
        safe_edit(call, "🔎 <b>Поиск клиента</b>\n\nНапиши имя или его часть:")

    elif data == "adm:blacklist":
        clear_state(user_id)
        rows = q_all("""
            SELECT user_id, name, username
            FROM clients
            WHERE is_blacklisted = TRUE
            ORDER BY name NULLS LAST, user_id
            LIMIT 50
        """)
        kb = types.InlineKeyboardMarkup()
        for row in rows:
            name = (row["name"] or "").strip() or f"Клиент {row['user_id']}"
            kb.add(types.InlineKeyboardButton(f"✅ {name}"[:60], callback_data=f"unbl:{row['user_id']}"))
        kb.add(types.InlineKeyboardButton("🔎 Найти по имени", callback_data="adm:clients_find"))
        kb.add(types.InlineKeyboardButton("◀️ К клиентам", callback_data="adm:clients"))
        if rows:
            text = ("🚫 <b>Чёрный список</b>\n\n"
                    f"Заблокировано: <b>{len(rows)}</b>\n\n"
                    "Нажми на имя, чтобы открыть карточку и разблокировать.")
        else:
            text = ("🚫 <b>Чёрный список</b>\n\n"
                    "Пока пусто. Открой карточку клиента и нажми «🚫 В чёрный список».")
        safe_edit(call, text, kb)

    elif data.startswith("bl:"):
        try:
            client_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        if not get_client(client_id):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        set_client_blacklist(client_id, True)
        clear_state(user_id)
        show_client_card(call, client_id)

    elif data.startswith("unbl:"):
        try:
            client_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        if not get_client(client_id):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        set_client_blacklist(client_id, False)
        clear_state(user_id)
        show_client_card(call, client_id)

    elif data.startswith("clnote:"):
        try:
            client_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        client = get_client(client_id)
        if not client:
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        name = (client["name"] or "").strip() or "Клиент"
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("◀️ К карточке", callback_data=f"cl:{client_id}"))
        prompt = safe_send(call.message.chat.id,
                           f"🗒 <b>Заметка о клиенте</b>\n\n"
                           f"👤 {esc(name)}\n\n"
                           "Напиши текст заметки одним сообщением. Чтобы удалить заметку — отправь «-».\n"
                           "Отмена — /cancel",
                           kb)
        set_state(user_id, "client_note", client_id=client_id,
                  prompt_id=getattr(prompt, "message_id", None))
        if prompt:
            _remember_screen(call.message.chat.id, prompt)

    elif data.startswith("clname:"):
        try:
            client_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        client = get_client(client_id)
        if not client:
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("◀️ К карточке", callback_data=f"cl:{client_id}"))
        prompt = safe_send(call.message.chat.id,
                           f"✏️ <b>Имя клиента</b>\n\n"
                           f"Сейчас: {esc(client_label(client))}\n\n"
                           "Напиши новое имя одним сообщением.\n"
                           "Отмена — /cancel",
                           kb)
        set_state(user_id, "client_name", client_id=client_id,
                  prompt_id=getattr(prompt, "message_id", None))
        if prompt:
            _remember_screen(call.message.chat.id, prompt)

    elif data.startswith("cl:"):
        try:
            client_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        clear_state(user_id)
        show_client_card(call, client_id)

    elif data == "adm:free":
        rows = q_all("""
            SELECT s.id, s.date, s.time, sv.name AS service_name
            FROM slots s LEFT JOIN services sv ON sv.id = s.service_id
            WHERE s.is_booked = 0 AND (s.date > %s OR (s.date = %s AND s.time >= %s))
            ORDER BY s.date, s.time LIMIT 40
        """, (today_str(), today_str(), time_str()))
        if not rows:
            safe_edit(call, "🕳 Свободных слотов нет — добавь новые.", admin_bookings_kb())
            return
        kb = types.InlineKeyboardMarkup()
        for row in rows:
            label = f"🗑 {fmt_date_short(row['date'])} {row['time']} · {row['service_name'] or 'услуга'}"
            kb.add(types.InlineKeyboardButton(text=btn_text(label), callback_data=f"adel:{row['id']}"))
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:bookings"))
        safe_edit(call, "🕳 <b>Свободные слоты</b>\nНажми, чтобы удалить слот:", kb)

    elif data == "adm:del_service":
        rows = q_all("SELECT id, name FROM services ORDER BY id")
        if not rows:
            safe_edit(call, "📭 Нет услуг для удаления.", admin_services_kb())
            return
        kb = types.InlineKeyboardMarkup()
        for row in rows:
            kb.add(types.InlineKeyboardButton(
                text=btn_text(f"❌ {row['name']}"),
                callback_data=f"delsvc:{row['id']}",
            ))
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:services"))
        safe_edit(call, "❌ <b>Какую услугу удалить?</b>", kb)

    elif data == "adm:stats":
        user_id = call.from_user.id
        today = today_str()
        rows_today = q_all("""
            SELECT s.time, s.client_name, sv.name AS service_name, sv.price
            FROM slots s
            LEFT JOIN services sv ON sv.id = s.service_id
            WHERE s.is_booked = 1 AND s.date = %s
            ORDER BY s.time
        """, (today,))
        count_today = len(rows_today)
        revenue_today = sum(row["price"] or 0 for row in rows_today)

        week_start = (now_local() - timedelta(days=7)).strftime("%Y-%m-%d")
        rows_week = q_all("""
            SELECT COUNT(*) AS cnt, SUM(sv.price) AS total_revenue
            FROM slots s
            LEFT JOIN services sv ON sv.id = s.service_id
            WHERE s.is_booked = 1 AND s.date >= %s AND s.date <= %s
        """, (week_start, today))
        count_week = rows_week[0]["cnt"] if rows_week else 0

        popular = q_one("""
            SELECT sv.name, COUNT(*) AS cnt
            FROM slots s
            LEFT JOIN services sv ON sv.id = s.service_id
            WHERE s.is_booked = 1
            GROUP BY sv.name
            ORDER BY cnt DESC
            LIMIT 1
        """)

        lines = [
            "📊 <b>Статистика мастера</b>\n",
            f"📅 Сегодня: {count_today} записей",
            f"💰 Выручка: {revenue_today} ₽\n",
            f"📈 За неделю: {count_week} записей",
        ]
        if popular and popular["name"]:
            lines.append(f"🏆 Самая популярная: {popular['name']} ({popular['cnt']} раз)\n")
        if rows_today:
            lines.append("📍 <b>Детали по записям:</b>")
            for row in rows_today:
                lines.append(f"  • {row['time']} — {row['client_name'] or '—'} "
                             f"({row['service_name'] or 'услуга'}) — {row['price'] or 0} ₽")
        else:
            lines.append("\n📭 На сегодня записей нет.")
        safe_edit(call, "\n".join(lines), admin_menu_kb())

    elif data.startswith("delsvc:"):
        service_id = int(data.split(":")[1])
        deleted, booked_count = delete_service_safely(service_id)
        if booked_count:
            safe_edit(
                call,
                f"⚠️ Нельзя удалить услугу: по ней есть активные записи ({booked_count}).\n\n"
                "Сначала перенеси или отмени эти записи, затем повтори удаление. "
                "Сами записи и слоты не изменены.",
                admin_menu_kb(),
            )
        elif deleted:
            safe_edit(call, "🗑 Услуга и её свободные слоты удалены.", admin_menu_kb())
        else:
            safe_edit(call, "⚠️ Услуга не удалена. Возможно, она уже отсутствует или произошла ошибка.",
                      admin_menu_kb())

    elif data.startswith("adel:"):
        slot_id = int(data.split(":")[1])
        rowcount = q_exec("DELETE FROM slots WHERE id = %s AND is_booked = 0", (slot_id,))
        if rowcount == 1:
            safe_edit(call, "🗑 Слот удалён.", admin_menu_kb())
        else:
            safe_edit(call, "⚠️ Не удалось удалить (возможно, слот уже занят).", admin_menu_kb())

    elif data == "adm:delslot":
        kb = services_kb("delsl")
        if not kb.keyboard:
            safe_edit(call, "Сначала добавь хотя бы одну услугу.", admin_schedule_kb())
            return
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:schedule"))
        safe_edit(call, "🗑 <b>Удаление слота</b>\n\nВыбери услугу.", kb)

    elif data.startswith("delsl:"):
        service_id = int(data.split(":")[1])
        service = get_service(service_id)
        rows = q_all("""
            SELECT date, COUNT(*) AS cnt
            FROM slots
            WHERE service_id = %s AND is_booked = 0 AND date >= %s
            GROUP BY date ORDER BY date LIMIT 30
        """, (service_id, today_str()))
        title = f"🗑 <b>{esc(service['name']) if service else 'Услуга'}</b>\n\n"
        if not rows:
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:delslot"))
            safe_edit(call, title + "Свободных слотов нет.", kb)
            return
        kb = types.InlineKeyboardMarkup()
        buttons = [
            types.InlineKeyboardButton(
                text=btn_text(f"{fmt_date_short(row['date'])} · {row['cnt']}"),
                callback_data=f"delsld:{service_id}:{row['date']}",
            )
            for row in rows
        ]
        for i in range(0, len(buttons), 2):
            kb.row(*buttons[i:i + 2])
        kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:delslot"))
        safe_edit(call, title + "Выбери день — покажу свободные окна.", kb)

    elif data.startswith("delsld:"):
        _, sid, date_iso = data.split(":", 2)
        _render_delslot_day(call, int(sid), date_iso)

    elif data.startswith("delsl1:"):
        slot_id = int(data.split(":")[1])
        row = q_one("SELECT service_id, date, time FROM slots WHERE id = %s", (slot_id,))
        if not row:
            safe_edit(call, "Слот уже удалён.", admin_schedule_kb())
            return
        deleted = q_exec("DELETE FROM slots WHERE id = %s AND is_booked = 0", (slot_id,))
        note = (f"✅ Слот {row['time']} удалён." if deleted
                else f"⚠️ Слот {row['time']} занят — удалить нельзя.")
        _render_delslot_day(call, row["service_id"], row["date"], note)

    elif data == "adm:deld":
        kb = services_kb("deld")
        if not kb.keyboard:
            safe_edit(call, "Сначала добавь хотя бы одну услугу.", admin_schedule_kb())
            return
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:schedule"))
        safe_edit(
            call,
            "🗑 <b>Удаление свободных слотов</b>\n\n"
            "Выбери услугу — покажу дни, где есть свободные окна.\n"
            "Записи клиентов не удаляются.",
            kb,
        )

    elif data.startswith("deld:"):
        service_id = int(data.split(":")[1])
        service = get_service(service_id)
        rows = q_all("""
            SELECT date, COUNT(*) AS cnt
            FROM slots
            WHERE service_id = %s AND is_booked = 0 AND date >= %s
            GROUP BY date ORDER BY date LIMIT 30
        """, (service_id, today_str()))
        title = f"🗑 <b>{esc(service['name']) if service else 'Услуга'}</b>\n\n"
        if not rows:
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:deld"))
            safe_edit(call, title + "Свободных слотов нет.", kb)
            return
        kb = types.InlineKeyboardMarkup()
        buttons = [
            types.InlineKeyboardButton(
                text=btn_text(f"{fmt_date_short(row['date'])} · {row['cnt']}"),
                callback_data=f"delddate:{service_id}:{row['date']}",
            )
            for row in rows
        ]
        for i in range(0, len(buttons), 2):
            kb.row(*buttons[i:i + 2])
        kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:deld"))
        safe_edit(call, title + "Выбери день — удалю все свободные окна этого дня.", kb)

    elif data.startswith("delddate:"):
        _, sid, date_iso = data.split(":", 2)
        service_id = int(sid)
        service = get_service(service_id)
        cnt_row = q_one(
            "SELECT COUNT(*) AS cnt FROM slots "
            "WHERE service_id = %s AND date = %s AND is_booked = 0",
            (service_id, date_iso))
        cnt = cnt_row["cnt"] if cnt_row else 0
        kb = types.InlineKeyboardMarkup()
        if cnt:
            kb.add(types.InlineKeyboardButton(
                f"🗑 Удалить {cnt}", callback_data=f"deldok:{service_id}:{date_iso}"))
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data=f"deld:{service_id}"))
        safe_edit(
            call,
            f"🗑 <b>{esc(service['name']) if service else 'Услуга'}</b>\n"
            f"📅 {fmt_date(date_iso)}\n\n"
            f"Свободных слотов: <b>{cnt}</b>.\n"
            "Записи клиентов останутся на месте.\n\nУдалить весь день?",
            kb,
        )

    elif data.startswith("deldok:"):
        _, sid, date_iso = data.split(":", 2)
        service_id = int(sid)
        deleted = q_exec(
            "DELETE FROM slots WHERE service_id = %s AND date = %s AND is_booked = 0",
            (service_id, date_iso))
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("🗑 Ещё день", callback_data=f"deld:{service_id}"))
        kb.add(types.InlineKeyboardButton("🏠 В админку", callback_data="adm:menu"))
        safe_edit(
            call,
            f"✅ Удалено слотов: <b>{deleted}</b>\n📅 {fmt_date(date_iso)}\n\n"
            "Записи клиентов не тронуты.",
            kb,
        )

    elif data == "adm:gen_week":
        kb = services_kb("gsvc")
        if not kb.keyboard:
            safe_edit(call, "Сначала добавь хотя бы одну услугу.", admin_schedule_kb())
            return
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:schedule"))
        safe_edit(call, "📅 <b>Расписание на неделе</b>\n\nДля какой услуги?", kb)

    elif data == "adm:gen_go":
        state = get_state(user_id)
        if not state or state.get("step") != "gen_confirm":
            safe_edit(call, "⚠️ Данные устарели. Запусти расписание заново.", admin_menu_kb())
            return
        d = state["data"]
        clear_state(user_id)
        service_id = int(d["service_id"])
        service = get_service(service_id)
        if not service:
            safe_edit(call, "Услуга не найдена.", admin_menu_kb())
            return
        break_min = int(d["break_min"])
        q_exec("UPDATE services SET break_min=%s WHERE id=%s", (break_min, service_id))
        booked = q_one("SELECT COUNT(*) AS cnt FROM slots WHERE service_id=%s AND is_booked=1",
                       (service_id,))
        booked_count = int(booked["cnt"]) if booked else 0
        deleted = q_exec("DELETE FROM slots WHERE service_id=%s AND is_booked=0", (service_id,))
        added, skipped, days_used, capped = generate_slots(
            service_id, d["start"], d["end"], break_min, int(d["days"]),
            bool(d["only_weekdays"]))
        report = [f"📅 <b>Расписание обновлено: {esc(service['name'])}</b>",
                  f"🕒 {d['start']}–{d['end']} · услуга {service['duration']} мин · перерыв {break_min} мин",
                  f"🗓 Дней: {days_used}" + (" (только будни)" if d["only_weekdays"] else ""),
                  ""]
        if deleted >= 0:
            report.append(f"🗑 Удалено старых свободных слотов: {deleted}")
        report.append(f"✅ Создано слотов: <b>{added}</b>")
        if booked_count:
            report.append(f"💾 Сохранено записей клиентов: {booked_count}")
        if skipped:
            report.append(f"⏭ Не создано (совпало с записями): {skipped}")
        if capped:
            report.append(f"⚠️ Лимит {MAX_GEN_SLOTS} слотов за раз.")
        if not added and not skipped:
            report.append("😕 Слоты не созданы — проверь рабочие часы и длительность услуги.")
        safe_edit(call, "\n".join(report), admin_menu_kb())

    elif data == "adm:gen_cancel":
        clear_state(user_id)
        safe_edit(call, "🚫 Расписание не изменено.", admin_menu_kb())

    elif data.startswith("gsvc:"):
        service_id = int(data.split(":")[1])
        service = get_service(service_id)
        if not service:
            safe_edit(call, "Услуга не найдена.", admin_menu_kb())
            return
        set_state(user_id, "gen_hours", service_id=service_id)
        safe_edit(call, f"💅 Услуга: <b>{esc(service['name'])}</b>\n\n"
                        "Шаг 1/3. Твои рабочие часы:\n<code>10:00-19:00</code>")

    elif data == "adm:commands":
        text = "📖 <b>Команды мастера</b>\n\n" + master_commands_text()
        safe_edit(call, text, admin_more_kb())

    elif data.startswith("aslot:"):
        service_id = int(data.split(":")[1])
        service = get_service(service_id)
        if not service:
            safe_edit(call, "Услуга не найдена.", admin_menu_kb())
            return
        set_state(user_id, "slot_date", service_id=service_id)
        safe_edit(call, f"➕ Услуга: <b>{esc(service['name'])}</b>\n\n"
                        "Шаг 1/2. Введи дату:\nсегодня / завтра / 15.03 / 2025-03-15")


# ==========================================================
# 8. ТЕКСТОВЫЙ ОБРАБОТЧИК
# ==========================================================

@bot.message_handler(content_types=["text"])
def on_text(message):
    user_id = message.from_user.id
    text = (message.text or "").strip()
    state = get_state(user_id)

    # Кнопки постоянной клавиатуры мастера работают и во время незавершённого ввода.
    if is_admin(user_id) and not is_preview(user_id):
        admin_actions = {
            "📅 Записи": "adm:bookings",
            "🗓 Расписание": "adm:schedule",
            "🧾 Услуги": "adm:services",
            "👥 Клиенты": "adm:clients",
            "📊 Статистика": "adm:stats",
            "⚙️ Ещё": "adm:more",
            "👁 Посмотреть глазами клиента": "preview:enter",
        }
        action = admin_actions.get(text)
        if action:
            _drop_tap(message)
            _drop_question_prompt(message.chat.id)
            clear_state(user_id)
            _clear_active(message.chat.id)
            fake_message = SimpleNamespace(
                chat=message.chat, message_id=message.message_id,
                photo=None, document=None, video=None,
            )
            fake_call = SimpleNamespace(
                id=None, data=action,
                from_user=message.from_user, message=fake_message,
            )
            if action == "preview:enter":
                set_preview(user_id, True)
                clear_pending_steps(message.chat.id)
                send_client_welcome(message.chat.id, user_id, preview=True)
            else:
                handle_admin_callback(fake_call, action)
            return

    # При уходе из ввода вопроса по Reply-кнопке удаляем приглашение и состояние.
    if state and state.get("step") == "await_client_question":
        if text in {BTN_BOOK, BTN_MY, BTN_CANCEL, BTN_PORTFOLIO, BTN_FAQ, BTN_ADMIN}:
            clear_state(user_id)
            _drop_question_prompt(message.chat.id)

    if is_preview(user_id):
        if state and state.get("step") == "await_client_question":
            _submit_client_question(message)
        else:
            safe_send(
                message.chat.id,
                "👁 <b>Предварительный просмотр</b>\\n\\n"
                "Действия в просмотре не изменяют данные.",
                preview_result_kb(),
            )
        return

    if not state:
        _kb_ask = types.InlineKeyboardMarkup()
        _kb_ask.add(types.InlineKeyboardButton(
            "💬 Задать вопрос мастеру", callback_data="faq_start"))
        send_screen(
            message.chat.id,
            "Я всего лишь бот и пока не умею отвечать на сообщения текстом.\n"
            "Но вы можете нажать кнопку ниже, чтобы задать вопрос мастеру 🤍",
            _kb_ask,
        )
        return

    step = state["step"]
    data = state["data"]

    if step in ("await_name", "await_comment", "await_client_question", "reply_to_q",
                "client_note", "client_search",
                "svc_name", "svc_duration", "svc_price",
                "slot_date", "slot_time",
                "gen_hours", "gen_step", "gen_days"):
        _drop_input(message)

    try:
        if step == "await_name":
            if len(text) < 2 or len(text) > 60:
                send_screen(message.chat.id, "✍️ Имя должно быть от 2 до 60 символов. Попробуй ещё раз:")
                return
            save_client(user_id, text, message.from_user.username or "")
            clear_state(user_id)
            slot = get_slot(int(data.get("slot_id", 0)))
            if not slot or slot["is_booked"]:
                send_screen(message.chat.id, "Это время уже заняли.", main_menu(user_id))
                return
            set_state(user_id, "await_comment", slot_id=data["slot_id"])
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("➡️ Пропустить", callback_data=f"skip:{data['slot_id']}"))
            kb.row(
                types.InlineKeyboardButton("◀️ Назад", callback_data=f"bname:{data['slot_id']}"),
                types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
            )
            send_screen(
                message.chat.id,
                "Шаг 5 из 5\n\n💬 <b>Пожелания к записи</b>\n"
                "Напиши, что важно учесть.\n──────────────",
                reply_markup=kb,
            )
            return

        if step == "await_comment":
            if text == "➡️ Далее" or text == "-":
                comment = "-"
            else:
                comment = text
            slot = get_slot(data["slot_id"])
            if not slot:
                clear_state(user_id)
                send_screen(message.chat.id, "Слот не найден. Начни запись заново: /start",
                            main_menu(user_id))
                return
            set_state(user_id, "await_confirm", slot_id=data["slot_id"], comment=comment)
            name = get_client_name(user_id) or "Клиент"
            send_screen(message.chat.id, confirm_text(slot, name, comment), confirm_kb(slot["id"]))
            return

        if step == "await_client_question":
            _submit_client_question(message)
            return

        if step == "client_note":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            if not text:
                send_screen(message.chat.id, "Напиши текст заметки или «-», чтобы удалить:")
                return
            if len(text) > 1000:
                send_screen(message.chat.id, "Заметка слишком длинная (максимум 1000 символов). Сократи:")
                return
            try:
                client_id = int(data.get("client_id", 0))
            except (TypeError, ValueError):
                clear_state(user_id)
                send_screen(message.chat.id, "⚠️ Данные устарели, открой клиента заново.", admin_menu_kb())
                return
            set_client_note(client_id, "" if text == "-" else text)
            _drop_prompt(message.chat.id, data.get("prompt_id"))
            _safe_delete(message.chat.id, getattr(message, "message_id", None))
            clear_state(user_id)
            client = get_client(client_id)
            if client:
                send_screen(message.chat.id,
                            "✅ Заметка сохранена.\n\n" + client_card_text(client),
                            client_card_kb(client_id))
            else:
                send_screen(message.chat.id, "✅ Заметка сохранена.", admin_menu_kb())
            return

        if step == "client_name":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            new_name = (text or "").strip()
            if len(new_name) < 2:
                send_screen(message.chat.id, "Имя слишком короткое. Напиши хотя бы 2 символа:")
                return
            if len(new_name) > 100:
                send_screen(message.chat.id, "Слишком длинно (максимум 100 символов). Сократи:")
                return
            try:
                client_id = int(data.get("client_id", 0))
            except (TypeError, ValueError):
                clear_state(user_id)
                send_screen(message.chat.id, "⚠️ Данные устарели, открой клиента заново.", admin_menu_kb())
                return
            set_client_name(client_id, new_name)
            _drop_prompt(message.chat.id, data.get("prompt_id"))
            _safe_delete(message.chat.id, getattr(message, "message_id", None))
            clear_state(user_id)
            client = get_client(client_id)
            if client:
                send_screen(message.chat.id, "✅ Имя сохранено.\n\n" + client_card_text(client),
                            client_card_kb(client_id))
            else:
                send_screen(message.chat.id, "✅ Имя сохранено.", admin_menu_kb())
            return

        if step == "client_search":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            if len(text) < 2:
                send_screen(message.chat.id, "Введи хотя бы 2 символа имени:")
                return
            rows = q_all("""
                SELECT user_id, name, username, notes, is_blacklisted
                FROM clients
                WHERE name ILIKE %s
                ORDER BY name NULLS LAST, user_id
                LIMIT 30
            """, (f"%{text}%",))
            _safe_delete(message.chat.id, getattr(message, "message_id", None))
            clear_state(user_id)
            if not rows:
                kb = types.InlineKeyboardMarkup()
                kb.add(types.InlineKeyboardButton("🔎 Искать снова", callback_data="adm:clients_find"))
                kb.add(types.InlineKeyboardButton("👥 Все клиенты", callback_data="adm:clients"))
                send_screen(message.chat.id, f"🔎 По запросу «{esc(text)}» никого не нашёл.", kb)
                return
            send_screen(message.chat.id, f"🔎 <b>Найдено: {len(rows)}</b>\nВыбери клиента:",
                        clients_list_kb(rows))
            return

        if step == "svc_name":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            if len(text) < 2 or len(text) > 80:
                send_screen(message.chat.id, "Название должно быть 2–80 символов:")
                return
            set_state(user_id, "svc_duration", name=text)
            _delete_user_inputs(message.chat.id)
            send_screen(message.chat.id, "Шаг 2/3. Длительность в минутах:")
            return

        if step == "svc_duration":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            if not text.isdigit() or not (5 <= int(text) <= 600):
                send_screen(message.chat.id, "Нужно число от 5 до 600:")
                return
            set_state(user_id, "svc_price", name=data["name"], duration=int(text))
            _delete_user_inputs(message.chat.id)
            send_screen(message.chat.id, "Шаг 3/3. Цена в рублях:")
            return

        if step == "svc_price":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            digits = text.replace(" ", "").replace("₽", "")
            if not digits.isdigit() or int(digits) > 1_000_000:
                send_screen(message.chat.id, "Нужно целое число:")
                return
            price = int(digits)
            q_exec("INSERT INTO services (name, duration, price) VALUES (%s,%s,%s)",
                   (data["name"], data["duration"], price))
            clear_state(user_id)
            _delete_user_inputs(message.chat.id)
            send_screen(
                message.chat.id,
                f"✅ <b>Услуга добавлена</b>\n\n"
                f"💅 {esc(data['name'])}\n"
                f"⏱ {data['duration']} мин · 💰 {price} ₽\n\n"
                "⚙️ Выбери раздел:",
                admin_menu_kb(),
            )
            return

        if step == "slot_date":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            date_iso = parse_date_input(text)
            if not date_iso:
                send_screen(message.chat.id, "❗️ Не понял дату. Примеры: завтра, 15.03, 2025-03-15")
                return
            if date_iso < today_str():
                send_screen(message.chat.id, "❗️ Дата в прошлом.")
                return
            set_state(user_id, "slot_time", service_id=data["service_id"], date=date_iso)
            send_screen(message.chat.id,
                      f"🗓 Дата: <b>{fmt_date(date_iso)}</b>\n\n"
                      "Шаг 2/2. Введи время (можно несколько через запятую):\n10:00, 11:30, 13:00")
            return

        if step == "slot_time":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            times, bad = parse_times_input(text)
            if not times:
                send_screen(message.chat.id, "❗️ Не понял время. Формат ЧЧ:ММ")
                return
            service_id = int(data["service_id"])
            date_iso = data["date"]
            added, skipped = [], []
            for t in times:
                exists = q_one("SELECT id FROM slots WHERE service_id = %s AND date = %s AND time = %s",
                               (service_id, date_iso, t))
                if exists:
                    skipped.append(t)
                    continue
                if q_exec("INSERT INTO slots (service_id, date, time, is_booked) VALUES (%s,%s,%s, 0)",
                          (service_id, date_iso, t)) == 1:
                    added.append(t)
                else:
                    skipped.append(t)
            clear_state(user_id)
            _delete_user_inputs(message.chat.id)
            service = get_service(service_id)
            report = [f"💅 <b>{esc(service['name'] if service else 'услуга')}</b>\n🗓 {fmt_date(date_iso)}"]
            if added:
                report.append("✅ Добавлено: " + ", ".join(added))
            if skipped:
                report.append("⏭ Пропущено: " + ", ".join(skipped))
            if bad:
                report.append("⚠️ Не распознано: " + ", ".join(bad))
            send_screen(message.chat.id, "\n".join(report) + "\n\n⚙️ Выбери раздел:", admin_menu_kb())
            return

        if step == "gen_hours":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            rng = parse_hours_range(text)
            if not rng:
                send_screen(message.chat.id, "❗️ Формат: <code>10:00-19:00</code>")
                return
            set_state(user_id, "gen_step", service_id=data["service_id"], start=rng[0], end=rng[1])
            _delete_user_inputs(message.chat.id)
            send_screen(message.chat.id,
                      f"🕒 Часы: <b>{rng[0]}–{rng[1]}</b>\n\n"
                      "Шаг 2/3. Перерыв между записями, мин:\n<code>0</code> · <code>10</code> · <code>15</code> · <code>20</code>")
            return

        if step == "gen_step":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            if not text.isdigit() or not (0 <= int(text) <= 120):
                send_screen(message.chat.id, "Нужно число от 0 до 120:")
                return
            set_state(user_id, "gen_days", service_id=data["service_id"],
                      start=data["start"], end=data["end"], break_min=int(text))
            _delete_user_inputs(message.chat.id)
            send_screen(message.chat.id,
                      "Шаг 3/3. На сколько дней вперёд? (1–60)\n\n"
                      "Добавь <b>будни</b>, чтобы пропустить Сб и Вс:\n"
                      "<code>7</code> · <code>14</code> · <code>14 будни</code>")
            return

        if step == "gen_days":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            only_weekdays = "будн" in text.lower()
            digits = re.sub(r"\D", "", text)
            if not digits or not (1 <= int(digits) <= 60):
                send_screen(message.chat.id, "Нужно число от 1 до 60.")
                return
            service_id = int(data["service_id"])
            service = get_service(service_id)
            if not service:
                clear_state(user_id)
                send_screen(message.chat.id, "Услуга не найдена.")
                return
            set_state(user_id, "gen_confirm", service_id=service_id,
                      start=data["start"], end=data["end"],
                      break_min=int(data["break_min"]), days=int(digits),
                      only_weekdays=only_weekdays)
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("✅ Продолжить", callback_data="adm:gen_go"))
            kb.add(types.InlineKeyboardButton("🚫 Отмена", callback_data="adm:gen_cancel"))
            days_line = f"🗓 Дней: {int(digits)}"
            if only_weekdays:
                days_line += " (только будни)"
            send_screen(message.chat.id,
                "⚠️ <b>Пересоздание расписания</b>\n\n"
                f"💅 {esc(service['name'])}\n"
                f"🕒 {data['start']}–{data['end']}\n"
                f"⏱ Услуга: {service['duration']} мин\n"
                f"☕️ Перерыв: {int(data['break_min'])} мин\n"
                f"{days_line}\n\n"
                "Все старые свободные слоты этой услуги будут удалены и созданы заново.\n"
                "Записи клиентов сохранятся.\n\n"
                "Продолжить?",
                reply_markup=kb)
            return

        clear_state(user_id)
        send_screen(message.chat.id, "🔄 Диалог сброшен.", main_menu(user_id))

    except Exception as exc:
        logger.exception("Ошибка в шаге '%s': %s", step, exc)
        alert_admin_error(f"Шаг: {step}", exc)
        clear_state(user_id)
        send_screen(message.chat.id, "⚠️ Ошибка обработки. Начни заново: /start", main_menu(user_id))


@bot.message_handler(content_types=["photo", "sticker", "voice", "video", "document",
                                    "audio", "location", "contact", "animation"])
def on_other_content(message):
    _kb_ask = types.InlineKeyboardMarkup()
    _kb_ask.add(types.InlineKeyboardButton(
        "💬 Задать вопрос мастеру", callback_data="faq_start"))
    send_screen(
        message.chat.id,
        "Я всего лишь бот и пока не умею отвечать на сообщения текстом.\n"
        "Но вы можете нажать кнопку ниже, чтобы задать вопрос мастеру 🤍",
        _kb_ask,
    )


# ---------- Планировщик ----------
def schedule_slot_reminders(slot_id: int, user_id: int, service_name: str,
                           date_iso: str, time_hm: str) -> None:
    """Напоминание за сутки (с кнопками) и контрольное за 3 часа."""
    try:
        moment = datetime.strptime(f"{date_iso} {time_hm}", "%Y-%m-%d %H:%M")
    except (TypeError, ValueError) as exc:
        logger.warning("Напоминания для слота %s: %s", slot_id, exc)
        return
    text = f"У вас запись на {esc(service_name)} к {esc(MASTER_NAME)}"
    now = now_local().replace(tzinfo=None)
    for kind, delta in (("confirm", timedelta(hours=24)), ("nudge", timedelta(hours=3))):
        when = moment - delta
        if when <= now:
            continue
        q_exec(
            "INSERT INTO reminders (user_id, text, remind_time, slot_id, kind) "
            "VALUES (%s, %s, %s, %s, %s)",
            (user_id, text, when.strftime("%Y-%m-%d %H:%M"), slot_id, kind),
        )


def check_reminders():
    now = now_local().replace(tzinfo=None)
    now_str = now.strftime("%Y-%m-%d %H:%M")
    contact = f"\n\n📞 Связь с мастером: {esc(MASTER_CONTACT)}" if MASTER_CONTACT else ""
    with get_conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                SELECT id, user_id, text, remind_time, slot_id, kind
                FROM reminders
                WHERE is_sent = 0 AND remind_time <= %s
                ORDER BY remind_time
            """, (now_str,))
            due = cur.fetchall()
            for row in due:
                r_id = row["id"]
                user_id = row["user_id"]
                text = row["text"]
                try:
                    remind_dt = datetime.strptime(row["remind_time"], "%Y-%m-%d %H:%M")
                except (TypeError, ValueError):
                    cur.execute("UPDATE reminders SET is_sent=1 WHERE id=%s", (r_id,))
                    continue
                slot_id = row.get("slot_id")
                slot = get_slot(slot_id) if slot_id else None
                if slot_id:
                    if not (slot and slot["is_booked"] and slot["client_id"] == user_id):
                        cur.execute("UPDATE reminders SET is_sent=1 WHERE id=%s", (r_id,))
                        continue
                    try:
                        visit_at = datetime.strptime(f"{slot['date']} {slot['time']}", "%Y-%m-%d %H:%M")
                    except (TypeError, ValueError):
                        visit_at = None
                    deadline = visit_at or (remind_dt + timedelta(hours=6))
                else:
                    deadline = remind_dt + timedelta(minutes=15)
                if now >= deadline:
                    logger.warning("Напоминание %s просрочено (%s) — пропущено",
                                   r_id, deadline.strftime("%Y-%m-%d %H:%M"))
                    cur.execute("UPDATE reminders SET is_sent=1 WHERE id=%s", (r_id,))
                    continue

                try:
                    sent = False
                    kind = row.get("kind") or "plain"
                    if slot:
                        when_text = (f"Сегодня в {slot['time']}" if kind == "nudge"
                                     else f"{fmt_date(slot['date'])} в {slot['time']}")
                        when_word = "Сегодня" if kind == "nudge" else "Завтра"
                        svc = slot["service_name"] or "услуга"
                        image = render_reminder_banner(
                            MASTER_NAME or "мастер",
                            when_text,
                            [("Услуга", f"{svc} · {slot['duration'] or 0} мин"),
                             ("Адрес", STUDIO_ADDRESS),
                             ("Код", f"AB-{int(slot_id):04d}")],
                            "Подтвердите запись кнопкой ниже.",
                        )
                        kb = types.InlineKeyboardMarkup()
                        kb.row(
                            types.InlineKeyboardButton(
                                "✅ Приду, всё в силе", callback_data=f"cf:{int(slot_id)}"),
                            types.InlineKeyboardButton(
                                "❌ Отменить запись", callback_data=f"cc:{int(slot_id)}"),
                        )
                        if can_move(slot):
                            kb.add(types.InlineKeyboardButton(
                                "⏰ Перенести", callback_data=f"mv:{int(slot_id)}"))
                        cap = (f"⏰ <b>Напоминание о визите</b>\n\n"
                               f"Здравствуйте! {when_word} ждем вас на {esc(svc)}.\n"
                               "Пожалуйста, подтвердите запись или предупредите, "
                               "если планы изменились.")
                        if image:
                            sent = bot.send_photo(
                                user_id, image,
                                caption=cap,
                                reply_markup=kb,
                            ) is not None
                        if not sent:
                            bot.send_message(user_id, cap,
                                parse_mode='HTML', reply_markup=kb)
                            sent = True
                    if not sent:
                        bot.send_message(user_id,
                            f"⏰ <b>Напоминание:</b> {text}{contact}",
                            parse_mode='HTML')
                except Exception as e:
                    reason = str(e).lower()
                    if ("bot was blocked" in reason or "chat not found" in reason
                            or "user is deactivated" in reason):
                        logger.warning("Напоминание %s доставить нельзя (%s) — снимаю", r_id, e)
                        cur.execute("UPDATE reminders SET is_sent=1 WHERE id=%s", (r_id,))
                        continue
                    logger.warning("Напоминание %s не отправлено: %s", r_id, e)
                    continue
                cur.execute("UPDATE reminders SET is_sent=1 WHERE id=%s", (r_id,))
        conn.commit()


def run_scheduler():
    schedule.every(1).minutes.do(check_reminders)
    schedule.every(1).minutes.do(flush_error_queue)
    while True:
        try:
            schedule.run_pending()
        except Exception as exc:
            logger.exception("Планировщик: %s", exc)
            alert_admin_error("Планировщик напоминаний", exc)
        time.sleep(1)


_scheduler_thread = None
_scheduler_lock = threading.Lock()


def scheduler_disabled() -> bool:
    raw = (os.getenv("BOT_DISABLE_SCHEDULER") or "").strip().lower()
    return raw in ("1", "true", "yes")


def start_scheduler() -> bool:
    global _scheduler_thread
    if scheduler_disabled():
        logger.info("Планировщик отключён: BOT_DISABLE_SCHEDULER")
        return False
    with _scheduler_lock:
        if _scheduler_thread is not None and _scheduler_thread.is_alive():
            return False
        _scheduler_thread = threading.Thread(
            target=run_scheduler, daemon=True, name="scheduler")
        _scheduler_thread.start()
        logger.info("Планировщик запущен")
        return True


# ==========================================================
# 9. FLASK-ЗАГЛУШКА (health-check для Render)
# ==========================================================

def start_web_server() -> None:
    port_raw = (os.getenv("PORT") or "").strip()
    if not port_raw:
        logger.info("PORT не задан — веб-сервер не запускаю.")
        return
    try:
        from flask import Flask
    except ImportError:
        logger.warning("Flask не установлен — health-check пропущен.")
        return

    app = Flask(__name__)

    @app.route("/")
    @app.route("/health")
    def health():
        return "Bot is alive", 200

    def run():
        try:
            app.run(host="0.0.0.0", port=int(port_raw), debug=False, use_reloader=False)
        except Exception as exc:
            logger.error("Веб-сервер упал: %s", exc)
            alert_admin_error("Веб-сервер (health-check)", exc)

    threading.Thread(target=run, daemon=True, name="flask-health").start()
    logger.info("Health-check сервер запущен на порту %s", port_raw)


# ==========================================================
# 10. ТОЧКА ВХОДА
# ==========================================================

def main() -> None:
    init_db()
    start_web_server()
    start_scheduler()

    try:
        me = bot.get_me()
        logger.info("Бот @%s запущен. ADMIN_ID=%s, TZ=UTC+%s", me.username, ADMIN_ID, TZ_OFFSET)
    except Exception as exc:
        logger.error("Не удалось проверить токен (get_me): %s", exc)
        alert_admin_error("Проверка токена (get_me)", exc)

    while True:
        try:
            bot.delete_webhook(drop_pending_updates=True)
            bot.infinity_polling(none_stop=True, timeout=30, long_polling_timeout=30, skip_pending=True)
        except Exception as exc:
            logger.exception("Polling прервался: %s. Перезапуск через 10 сек...", exc)
            alert_admin_error("Polling (связь с Telegram)", exc)
            time.sleep(10)


if __name__ == "__main__":
    main()
