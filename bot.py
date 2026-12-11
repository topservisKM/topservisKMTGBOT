import os
import json
import html
import hashlib
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
import pytz
import turso_serverless

from flask import Flask, request
import telebot
from telebot import types


# ───────────────────────── Конфиг ─────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = os.getenv("ADMIN_ID")
WEBHOOK_URL = os.getenv("WEBHOOK_URL")

if not BOT_TOKEN:
    raise Exception("BOT_TOKEN missing")
if not ADMIN_ID:
    raise Exception("ADMIN_ID missing")
if not WEBHOOK_URL:
    raise Exception("WEBHOOK_URL missing")

try:
    ADMIN_ID = int(ADMIN_ID)
except (TypeError, ValueError) as e:
    raise RuntimeError("ADMIN_ID must be a numeric Telegram user ID") from e
WEBHOOK_URL = WEBHOOK_URL.rstrip("/")
print("Starting Telegram bot application; required environment variables are present.")

BRAND = "ТОП СЕРВІС"
BANNER_PATH = os.getenv("BANNER_PATH", "banner.png")
BANNER_FILE_ID = None  # кэш file_id после первой отправки баннера

_digest = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()
WEBHOOK_PATH = f"/wh_{_digest[:32]}"
WEBHOOK_SECRET = _digest[32:64]

KYIV_TZ = pytz.timezone("Europe/Kyiv")
INACTIVITY_TIMEOUT = 10 * 60

# weekday(): 0 = понеділок ... 6 = неділя; значение (открытие, закрытие) или None
SCHEDULE = {0: (10, 18), 1: (10, 18), 2: (10, 18), 3: (10, 18), 4: (10, 18), 5: (11, 14), 6: None}
DAY_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]
DAY_ACC = ["понеділок", "вівторок", "середу", "четвер", "п'ятницю", "суботу", "неділю"]

# Эффекты сообщений (анимация на весь экран в личных чатах)
FX_PARTY = "5046509860389126442"   # 🎉
FX_LIKE = "5107584321108051014"    # 👍

bot = telebot.TeleBot(BOT_TOKEN, threaded=False)
app = Flask(__name__)

DATA_FILE = os.getenv("DATA_FILE", "chat_sessions.json")
data_lock = threading.RLock()

waiting_for_phone = {}
waiting_for_name = {}
pending_block_actions = {}
admin_input_state = {}
request_cooldowns = {}

inactivity_timers = {}
timers_lock = threading.Lock()


# ───────────────────────── Turso ─────────────────────────
TURSO_DATABASE_URL = os.getenv("TURSO_DATABASE_URL")
TURSO_AUTH_TOKEN = os.getenv("TURSO_AUTH_TOKEN")
if not TURSO_DATABASE_URL or not TURSO_AUTH_TOKEN:
    raise RuntimeError("Missing required environment variables: TURSO_DATABASE_URL and/or TURSO_AUTH_TOKEN")


def db_connect():
    return turso_serverless.connect(TURSO_DATABASE_URL, auth_token=TURSO_AUTH_TOKEN)


@contextmanager
def db_transaction():
    """A write transaction on Turso. Fail closed if Turso is unavailable."""
    conn = db_connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def init_db():
    conn = db_connect()
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS support_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, phone TEXT, name TEXT,
            status TEXT NOT NULL, admin_id INTEGER, created_at TEXT,
            updated_at TEXT, last_update_id INTEGER)""")
        conn.execute("CREATE INDEX IF NOT EXISTS support_requests_user_latest ON support_requests(user_id, id DESC)")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_open_request_per_user
            ON support_requests(user_id) WHERE status IN ('waiting', 'chat_active')""")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_active_chat
            ON support_requests(status) WHERE status = 'chat_active'""")
        conn.execute("""CREATE TABLE IF NOT EXISTS blocked_users (
            telegram_user_id INTEGER PRIMARY KEY, reason TEXT NOT NULL,
            blocked_by INTEGER NOT NULL, blocked_at TEXT NOT NULL,
            expires_at TEXT, is_active INTEGER NOT NULL DEFAULT 1,
            unblocked_by INTEGER, unblocked_at TEXT, updated_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS request_intakes (
            user_id INTEGER PRIMARY KEY, phone TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS daily_request_limits (
            telegram_user_id INTEGER NOT NULL, kyiv_date TEXT NOT NULL,
            request_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (telegram_user_id, kyiv_date))""")
        conn.execute("""CREATE TABLE IF NOT EXISTS security_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL,
            telegram_user_id INTEGER, admin_id INTEGER, reason TEXT,
            created_at TEXT NOT NULL, details TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS processed_updates (
            update_id INTEGER PRIMARY KEY, processed_at TEXT NOT NULL)""")
        conn.commit()
        migrate_json_sessions(conn)
    finally:
        conn.close()


def kyiv_now():
    return datetime.now(KYIV_TZ)


def valid_telegram_id(value):
    if not value or not value.isdigit() or len(value) > 19:
        return False
    return 0 < int(value) <= 9223372036854775807


def log_event(conn, event_type, user_id=None, admin_id=None, reason=None, details=None):
    conn.execute("""INSERT INTO security_events
        (event_type, telegram_user_id, admin_id, reason, created_at, details)
        VALUES (?, ?, ?, ?, ?, ?)""",
        (event_type, user_id, admin_id, reason, datetime.utcnow().isoformat(), details))


def migrate_json_sessions(conn):
    """One-time best-effort import from the old JSON file; never deletes the source."""
    try:
        rows = conn.execute("SELECT COUNT(*) FROM support_requests").fetchone()
        if rows and rows[0]:
            return
        if not os.path.exists(DATA_FILE):
            return
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            old = json.load(f)
        for key, data in old.items():
            user_id = int(key)
            old_status = data.get("status", "closed")
            status = {"waiting_admin": "waiting", "chat_active": "chat_active", "closed": "completed"}.get(old_status, "intake")
            stamp = data.get("timestamp") or datetime.utcnow().isoformat()
            conn.execute("""INSERT OR IGNORE INTO support_requests
                (user_id, phone, name, status, admin_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (user_id, data.get("phone"), data.get("name"), status,
                 data.get("admin_id"), stamp, stamp))
        conn.commit()
        print("Imported legacy chat_sessions.json into Turso")
    except Exception as e:
        print(f"Legacy JSON import skipped/failed: {e}")
        raise


def is_blocked(user_id, conn=None):
    own = conn is None
    conn = conn or db_connect()
    try:
        row = conn.execute("""SELECT 1 FROM blocked_users WHERE telegram_user_id=?
            AND is_active=1 AND (expires_at IS NULL OR expires_at > ?)""",
            (int(user_id), datetime.utcnow().isoformat())).fetchone()
        return bool(row)
    finally:
        if own:
            conn.close()


def load_chats():
    conn = db_connect()
    try:
        rows = conn.execute("""SELECT r.user_id, r.phone, r.name, r.status, r.admin_id, r.created_at
            FROM support_requests r JOIN (SELECT user_id, MAX(id) AS id FROM support_requests GROUP BY user_id) latest
            ON latest.id=r.id""").fetchall()
        result = {}
        for user_id, phone, name, status, admin_id, created_at in rows:
            result[int(user_id)] = {"user_id": int(user_id), "phone": phone, "name": name,
                "status": status, "admin_id": admin_id, "timestamp": created_at}
        for user_id, phone, _ in conn.execute("SELECT user_id, phone, updated_at FROM request_intakes").fetchall():
            if int(user_id) not in result or result[int(user_id)].get("status") not in ("waiting", "chat_active"):
                result[int(user_id)] = {"user_id": int(user_id), "phone": phone, "status": "intake"}
        return result
    finally:
        conn.close()


def save_chats(data):
    with db_transaction() as conn:
        now = datetime.utcnow().isoformat()
        for user_id, session in data.items():
            if session.get("status", "intake") == "intake":
                conn.execute("""INSERT INTO request_intakes(user_id, phone, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET phone=excluded.phone, updated_at=excluded.updated_at""",
                    (int(user_id), session.get("phone"), now))
            else:
                conn.execute("""UPDATE support_requests SET phone=?, name=?, status=?, admin_id=?, updated_at=?
                    WHERE id=(SELECT MAX(id) FROM support_requests WHERE user_id=?)""",
                    (session.get("phone"), session.get("name"), session.get("status"),
                     session.get("admin_id"), now, int(user_id)))


def queue_position(conn, user_id):
    row = conn.execute("""SELECT COUNT(*) FROM support_requests
        WHERE status='waiting' AND (created_at < (SELECT created_at FROM support_requests WHERE user_id=? AND status='waiting' ORDER BY id DESC LIMIT 1)
        OR (created_at = (SELECT created_at FROM support_requests WHERE user_id=? AND status='waiting' ORDER BY id DESC LIMIT 1)
            AND id <= (SELECT id FROM support_requests WHERE user_id=? AND status='waiting' ORDER BY id DESC LIMIT 1)))""",
        (int(user_id), int(user_id), int(user_id))).fetchone()
    return int(row[0] or 0)


def create_support_request(user_id, phone, name, update_id=None):
    """Reserve the Kyiv-day quota and create the request in one DB transaction."""
    day = kyiv_now().date().isoformat()
    now = datetime.utcnow().isoformat()
    with db_transaction() as conn:
        if is_blocked(user_id, conn):
            log_event(conn, "blocked_request_denied", user_id=user_id, reason="active block")
            return "blocked", None, None
        existing = conn.execute("SELECT status FROM support_requests WHERE user_id=? AND status IN ('waiting','chat_active') ORDER BY id DESC LIMIT 1", (int(user_id),)).fetchone()
        if existing:
            status = existing[0]
            pos = queue_position(conn, user_id) if status == "waiting" else 0
            log_event(conn, "duplicate_request", user_id=user_id, details=status)
            return status, pos, None
        conn.execute("""INSERT OR IGNORE INTO daily_request_limits
            (telegram_user_id, kyiv_date, request_count) VALUES (?, ?, 0)""", (int(user_id), day))
        count = conn.execute("SELECT request_count FROM daily_request_limits WHERE telegram_user_id=? AND kyiv_date=?",
            (int(user_id), day)).fetchone()[0]
        if int(count) >= 3:
            log_event(conn, "daily_limit_reached", user_id=user_id, details=day)
            return "limit", None, None
        active_block = conn.execute("SELECT COUNT(*) FROM support_requests WHERE status='chat_active'").fetchone()[0]
        conn.execute("UPDATE daily_request_limits SET request_count=request_count+1 WHERE telegram_user_id=? AND kyiv_date=?",
            (int(user_id), day))
        conn.execute("""INSERT INTO support_requests
            (user_id, phone, name, status, admin_id, created_at, updated_at, last_update_id)
            VALUES (?, ?, ?, 'waiting', NULL, ?, ?, ?)""",
            (int(user_id), phone, name, now, now, update_id))
        conn.execute("DELETE FROM request_intakes WHERE user_id=?", (int(user_id),))
        pos = queue_position(conn, user_id)
        log_event(conn, "request_queued", user_id=user_id, details=f"position={pos}; active={int(active_block)}")
        return "waiting", pos, active_block


def claim_next_request(user_id=None):
    """Atomically claim only the FIFO head and refuse blocked users."""
    with db_transaction() as conn:
        if conn.execute("SELECT 1 FROM support_requests WHERE status='chat_active'").fetchone():
            return None, "busy"
        row = conn.execute("SELECT user_id, name FROM support_requests WHERE status='waiting' ORDER BY created_at, id LIMIT 1").fetchone()
        if not row:
            return None, "empty"
        next_id = int(row[0])
        if user_id is not None and next_id != int(user_id):
            return None, "not_next"
        if is_blocked(next_id, conn):
            conn.execute("UPDATE support_requests SET status='cancelled', updated_at=? WHERE user_id=?", (datetime.utcnow().isoformat(), next_id))
            log_event(conn, "blocked_queue_skipped", user_id=next_id)
            return None, "blocked"
        now = datetime.utcnow().isoformat()
        conn.execute("UPDATE support_requests SET status='chat_active', admin_id=?, updated_at=? WHERE user_id=? AND status='waiting'",
            (ADMIN_ID, now, next_id))
        return {"user_id": next_id, "name": row[1] or "Клієнт"}, "claimed"


def notify_queue_positions():
    """Refresh clients' displayed positions after queue changes."""
    try:
        conn = db_connect()
        try:
            rows = conn.execute("SELECT user_id FROM support_requests WHERE status='waiting' ORDER BY created_at, id").fetchall()
        finally:
            conn.close()
    except Exception as e:
        print(f"queue position read failed: {e}")
        return
    for position, row in enumerate(rows, 1):
        try:
            send(int(row[0]), f"⏳ Обновление очереди: ваша позиция №{position}.", status_markup())
        except Exception as e:
            print(f"queue position notify failed for {row[0]}: {e}")


def promote_next_request():
    claimed, result = claim_next_request()
    if not claimed:
        if result == "blocked":
            promote_next_request()
        return
    user_id = claimed["user_id"]
    try:
        send(user_id, "✅ <b>Майстер підключився</b>\n\nМожете писати — ми на зв'язку.\n<i>Чат закриється через 10 хвилин без активності.</i>", chat_keyboard(), effect=FX_PARTY)
    except Exception as e:
        print(f"queue promotion could not reach client {user_id}: {e}")
        try:
            with db_transaction() as conn:
                conn.execute("UPDATE support_requests SET status='completed', updated_at=? WHERE user_id=? AND status='chat_active'",
                             (datetime.utcnow().isoformat(), user_id))
                log_event(conn, "queue_assignment_failed", user_id=user_id, reason="Telegram delivery failed")
            promote_next_request()
        except Exception as db_error:
            print(f"queue recovery failed: {db_error}")
        return
    try:
        send(ADMIN_ID, f"💬 <b>Следующий клиент подключён: {html.escape(claimed['name'])}</b>\n🆔 Telegram ID: <code>{user_id}</code>", chat_keyboard())
    except Exception as e:
        print(f"admin promotion notification failed: {e}")
    reset_inactivity_timer(user_id)
    notify_queue_positions()


def admin_menu_markup():
    m = types.InlineKeyboardMarkup(row_width=1)
    m.add(types.InlineKeyboardButton("⛔ Заблокировать клиента", callback_data="admin:block"))
    m.add(types.InlineKeyboardButton("📋 Активные блокировки", callback_data="admin:list"))
    m.add(types.InlineKeyboardButton("🔎 Найти блокировку по ID", callback_data="admin:search"))
    m.add(types.InlineKeyboardButton("✅ Разблокировать по ID", callback_data="admin:unblock"))
    return m


def admin_block_confirmation_markup(user_id):
    m = types.InlineKeyboardMarkup(row_width=1)
    m.add(types.InlineKeyboardButton("✅ Подтвердить блокировку", callback_data=f"block_confirm:{int(user_id)}"))
    m.add(types.InlineKeyboardButton("Отмена", callback_data="block_cancel"))
    return m


def get_active_chats():
    return load_chats()


def get_user_name(user_id, default="друже"):
    return get_active_chats().get(user_id, {}).get("name") or default


# ───────────────────────── Графік / статус ─────────────────────────
def is_working_hours(now=None):
    now = now or datetime.now(KYIV_TZ)
    s = SCHEDULE[now.weekday()]
    return bool(s and s[0] <= now.hour < s[1])


def status_line():
    now = datetime.now(KYIV_TZ)
    if is_working_hours(now):
        end = SCHEDULE[now.weekday()][1]
        return f"🟢 <b>Зараз відкрито</b> · працюємо до {end:02d}:00"
    for i in range(0, 8):
        d = now + timedelta(days=i)
        s = SCHEDULE[d.weekday()]
        if not s:
            continue
        start = d.replace(hour=s[0], minute=0, second=0, microsecond=0)
        if start > now:
            when = "сьогодні" if i == 0 else "завтра" if i == 1 else f"у {DAY_ACC[d.weekday()]}"
            return f"🔴 <b>Зараз зачинено</b> · відкриємось {when} о {s[0]:02d}:00"
    return "🔴 <b>Зараз зачинено</b>"


def schedule_text():
    today = datetime.now(KYIV_TZ).weekday()
    lines = []
    for wd in range(7):
        s = SCHEDULE[wd]
        mark = "▸" if wd == today else " "
        value = f"{s[0]:02d}:00 – {s[1]:02d}:00" if s else "вихідний"
        lines.append(f"{mark} {DAY_SHORT[wd]}   {value}")
    return (
        f"📅 <b>Графік роботи</b>\n"
        f"<i>{BRAND}</i>\n\n"
        f"<pre>{chr(10).join(lines)}</pre>\n"
        f"{status_line()}"
    )


def home_text(name):
    return (
        f"✨ <b>{BRAND}</b>\n"
        f"<i>Сервісна підтримка</i>\n\n"
        f"Вітаємо, <b>{html.escape(name)}</b>!\n"
        f"Оберіть дію — майстер на зв'язку.\n\n"
        f"{status_line()}"
    )


# ───────────────────────── Кнопки ─────────────────────────
class StyledButton(types.InlineKeyboardButton):
    """Inline-кнопка с цветом (Bot API 9.4+): style = primary | success | danger."""

    def __init__(self, text, style=None, **kwargs):
        super().__init__(text, **kwargs)
        self.style = style

    def to_dict(self):
        d = super().to_dict()
        if self.style:
            d["style"] = self.style
        return d


def home_markup(styled=True):
    m = types.InlineKeyboardMarkup(row_width=1)
    m.add(StyledButton("✍️  Написати майстру", style="primary" if styled else None, callback_data="req:start"))
    m.add(types.InlineKeyboardButton("📍  Мій статус", callback_data="request:status"))
    m.add(types.InlineKeyboardButton("📅  Графік роботи", callback_data="menu:schedule"))
    return m


def schedule_markup(styled=True):
    m = types.InlineKeyboardMarkup(row_width=1)
    m.add(StyledButton("✍️  Написати майстру", style="primary" if styled else None, callback_data="req:start"))
    m.add(types.InlineKeyboardButton("‹  Назад", callback_data="menu:home"))
    return m


def thanks_markup(styled=True):
    m = types.InlineKeyboardMarkup()
    m.add(types.InlineKeyboardButton("🏠  У меню", callback_data="menu:home"))
    return m


def status_markup(styled=True):
    m = types.InlineKeyboardMarkup(row_width=1)
    m.add(types.InlineKeyboardButton("📍 Мій статус", callback_data="request:status"))
    m.add(types.InlineKeyboardButton("❌ Скасувати очікування", callback_data="request:cancel"))
    return m


def request_markup(user_id):
    def build(styled=True):
        m = types.InlineKeyboardMarkup()
        m.add(StyledButton("💬  Відкрити чат", style="success" if styled else None,
                           callback_data=f"open_chat_{user_id}"))
        return m
    return build


def phone_keyboard():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, one_time_keyboard=True)
    m.add(types.KeyboardButton("📱 Поділитися номером", request_contact=True))
    m.add(types.KeyboardButton("❌ Скасувати"))
    return m


def chat_keyboard():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True)
    m.add(types.KeyboardButton("🛑 Завершити чат"))
    return m


# ───────────────────────── Хелперы отправки ─────────────────────────
def send(chat_id, text, markup=None, effect=None, **kw):
    """Отправка HTML-сообщения. markup — объект или функция(styled).
    Если Telegram/библиотека не принимает цвет кнопок или эффект — повтор без них."""
    def build(styled):
        return markup(styled) if callable(markup) else markup
    try:
        return bot.send_message(chat_id, text, parse_mode="HTML",
                                reply_markup=build(True), message_effect_id=effect, **kw)
    except Exception as e:
        print(f"send fallback ({e})")
        return bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=build(False), **kw)


def edit_screen(call, text, markup):
    """Заменить экран «на месте» (работает и для фото-баннера, и для текста)."""
    msg = call.message
    for styled in (True, False):
        try:
            if msg.content_type == "photo":
                bot.edit_message_caption(text, msg.chat.id, msg.message_id,
                                         parse_mode="HTML", reply_markup=markup(styled))
            else:
                bot.edit_message_text(text, msg.chat.id, msg.message_id,
                                      parse_mode="HTML", reply_markup=markup(styled))
            return
        except Exception as e:
            if "not modified" in str(e):
                return
            print(f"edit_screen ({'styled' if styled else 'plain'}): {e}")


def clear_reply_keyboard(chat_id):
    """Убрать нижнюю клавиатуру: отправляем невидимое сообщение и сразу удаляем."""
    try:
        m = bot.send_message(chat_id, "✨", reply_markup=types.ReplyKeyboardRemove())
        bot.delete_message(chat_id, m.message_id)
    except Exception:
        pass


def show_home(chat_id, name="друже", clear_kb=True):
    global BANNER_FILE_ID
    if clear_kb:
        clear_reply_keyboard(chat_id)
    text = home_text(name)
    if BANNER_FILE_ID or os.path.exists(BANNER_PATH):
        for styled in (True, False):
            try:
                if BANNER_FILE_ID:
                    m = bot.send_photo(chat_id, BANNER_FILE_ID, caption=text, parse_mode="HTML",
                                       reply_markup=home_markup(styled))
                else:
                    with open(BANNER_PATH, "rb") as f:
                        m = bot.send_photo(chat_id, f, caption=text, parse_mode="HTML",
                                           reply_markup=home_markup(styled))
                    BANNER_FILE_ID = m.photo[-1].file_id
                return
            except Exception as e:
                print(f"banner send ({'styled' if styled else 'plain'}): {e}")
    send(chat_id, text, home_markup)


# ───────────────────────── Таймеры неактивности ─────────────────────────
def find_active_user_for_admin():
    for chat_id, data in get_active_chats().items():
        if data.get("status") == "chat_active" and data.get("admin_id") == ADMIN_ID:
            return chat_id
    return None


def cancel_inactivity_timer(user_id):
    with timers_lock:
        timer = inactivity_timers.pop(user_id, None)
    if timer:
        timer.cancel()


def reset_inactivity_timer(user_id):
    cancel_inactivity_timer(user_id)
    timer = threading.Timer(INACTIVITY_TIMEOUT, auto_close_chat, args=[user_id])
    timer.daemon = True
    with timers_lock:
        inactivity_timers[user_id] = timer
    timer.start()


def auto_close_chat(user_id):
    chats = get_active_chats()
    session = chats.get(user_id)
    if not session or session.get("status") != "chat_active":
        return
    admin_id = session.get("admin_id")
    try:
        with db_transaction() as conn:
            conn.execute("UPDATE support_requests SET status='completed', updated_at=? WHERE user_id=? AND status='chat_active'",
                         (datetime.utcnow().isoformat(), int(user_id)))
            log_event(conn, "request_auto_completed", user_id=user_id, admin_id=admin_id, reason="inactivity")
    except Exception as e:
        print(f"auto-close database error: {e}")
        return
    with timers_lock:
        inactivity_timers.pop(user_id, None)
    try:
        send(user_id, "⏱ <b>Чат закрито</b>\n<i>10 хвилин без активності.</i>")
        show_home(user_id, session.get("name", "друже"))
    except Exception as e:
        print(f"auto-close notify user: {e}")
    if admin_id:
        try:
            bot.send_message(admin_id, "⏱ Чат закрито автоматично (10 хв без активності).",
                             reply_markup=types.ReplyKeyboardRemove())
        except Exception as e:
            print(f"auto-close notify admin: {e}")
    promote_next_request()


# ───────────────────────── Пересылка сообщений ─────────────────────────
LABEL_ONLY_TYPES = {"sticker", "video_note", "location", "contact"}


def forward_media(message, target_id, label):
    """label — готовый HTML-заголовок, например '🛠 Майстер'."""
    head = f"<b>{label}</b>"
    caption = message.caption or ""
    cap = f"{head}\n{html.escape(caption)}" if caption else head
    ct = message.content_type

    try:
        if ct == "text":
            bot.send_message(target_id, f"{head}\n{html.escape(message.text)}", parse_mode="HTML")
            return
        if ct in LABEL_ONLY_TYPES:
            bot.send_message(target_id, head, parse_mode="HTML")

        if ct == "photo":
            bot.send_photo(target_id, message.photo[-1].file_id, caption=cap, parse_mode="HTML")
        elif ct == "video":
            bot.send_video(target_id, message.video.file_id, caption=cap, parse_mode="HTML")
        elif ct == "voice":
            bot.send_voice(target_id, message.voice.file_id, caption=cap, parse_mode="HTML")
        elif ct == "audio":
            bot.send_audio(target_id, message.audio.file_id, caption=cap, parse_mode="HTML")
        elif ct == "document":
            bot.send_document(target_id, message.document.file_id, caption=cap, parse_mode="HTML")
        elif ct == "animation":
            bot.send_animation(target_id, message.animation.file_id, caption=cap, parse_mode="HTML")
        elif ct == "video_note":
            bot.send_video_note(target_id, message.video_note.file_id)
        elif ct == "sticker":
            bot.send_sticker(target_id, message.sticker.file_id)
        elif ct == "location":
            bot.send_location(target_id, message.location.latitude, message.location.longitude)
        elif ct == "contact":
            c = message.contact
            bot.send_contact(target_id, c.phone_number, c.first_name, last_name=c.last_name)
        else:
            bot.send_message(target_id, f"{head}\n<i>[Непідтримуваний тип: {html.escape(ct)}]</i>",
                             parse_mode="HTML")
    except Exception as e:
        print(f"forward_media error: {e}")
        try:
            bot.send_message(message.chat.id, f"❌ Не вдалося передати повідомлення: {html.escape(str(e))}",
                             parse_mode="HTML")
        except Exception:
            pass


# ───────────────────────── Команди ─────────────────────────
@bot.message_handler(commands=["start"])
def start(message):
    waiting_for_phone.pop(message.chat.id, None)
    waiting_for_name.pop(message.chat.id, None)
    if message.from_user.id == ADMIN_ID:
        send_admin_menu(ADMIN_ID)
        return
    show_home(message.chat.id, message.from_user.first_name or "друже")


@bot.message_handler(commands=["help"])
def help_command(message):
    send(
        message.chat.id,
        "ℹ️ <b>Як це працює</b>\n\n"
        "<blockquote>1️⃣  Натисніть «Написати майстру»\n"
        "2️⃣  Поділіться номером і назвіться\n"
        "3️⃣  Майстер відкриє чат — і ви на зв'язку</blockquote>\n"
        f"{status_line()}",
        home_markup,
    )


def send_request_status(user_id):
    if int(user_id) == ADMIN_ID:
        send_admin_menu(user_id)
        return
    try:
        conn = db_connect()
        try:
            row = conn.execute("SELECT status FROM support_requests WHERE user_id=? ORDER BY id DESC LIMIT 1", (int(user_id),)).fetchone()
            if not row or row[0] in ("completed", "cancelled", "intake"):
                send(user_id, "Сейчас у вас нет активного обращения.", home_markup)
            elif row[0] == "chat_active":
                send(user_id, "💬 Вы уже общаетесь с мастером.", chat_keyboard())
            else:
                send(user_id, f"⏳ Ваш запрос ожидает мастера. Позиция: №{queue_position(conn, user_id)}.", status_markup())
        finally:
            conn.close()
    except Exception as e:
        print(f"status lookup failed: {e}")
        send(user_id, "⚠️ Не удалось получить статус. Попробуйте позже.")


def send_admin_menu(chat_id):
    send(chat_id, "🛠 <b>Панель администратора</b>\n\nВыберите действие:", admin_menu_markup())


@bot.message_handler(commands=["admin"])
def admin_command(message):
    if message.from_user.id == ADMIN_ID:
        send_admin_menu(ADMIN_ID)


@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("admin:"))
def admin_menu_callback(call):
    bot.answer_callback_query(call.id)
    if call.from_user.id != ADMIN_ID:
        return
    action = call.data.split(":", 1)[1]
    if action == "block":
        admin_input_state[ADMIN_ID] = "block_id"
        send(ADMIN_ID, "Введите числовой Telegram ID клиента для блокировки:")
    elif action == "list":
        show_blocked_list()
    elif action == "search":
        admin_input_state[ADMIN_ID] = "search_id"
        send(ADMIN_ID, "Введите Telegram ID для поиска блокировки:")
    elif action == "unblock":
        admin_input_state[ADMIN_ID] = "unblock_id"
        send(ADMIN_ID, "Введите Telegram ID клиента, которого нужно разблокировать:")


@bot.message_handler(commands=["status", "my_status"])
def status_command(message):
    send_request_status(message.chat.id)


@bot.message_handler(commands=["cancel_wait"])
def cancel_wait_command(message):
    user_id = int(message.from_user.id)
    try:
        with db_transaction() as conn:
            exists = conn.execute("SELECT 1 FROM support_requests WHERE user_id=? AND status='waiting'", (user_id,)).fetchone()
            if exists:
                conn.execute("UPDATE support_requests SET status='cancelled', updated_at=? WHERE user_id=? AND status='waiting'",
                             (datetime.utcnow().isoformat(), user_id))
                log_event(conn, "request_cancelled", user_id=user_id, reason="client")
        send(user_id, "Ожидание отменено." if exists else "Активное ожидание не найдено.", home_markup)
        if exists:
            notify_queue_positions()
    except Exception as e:
        print(f"cancel wait failed: {e}")
        send(user_id, "Не удалось отменить ожидание. Попробуйте позже.")


@bot.message_handler(commands=["block"])
def block_command(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 3 or not valid_telegram_id(parts[1]) or not parts[2].strip():
        send(ADMIN_ID, "Формат: /block TELEGRAM_ID причина")
        return
    target = int(parts[1])
    if target == ADMIN_ID:
        send(ADMIN_ID, "Нельзя заблокировать аккаунт администратора.")
        return
    pending_block_actions[message.from_user.id] = (target, parts[2].strip()[:500])
    send(ADMIN_ID, f"Подтвердите блокировку клиента <code>{target}</code>. Причина: {html.escape(parts[2].strip())}", admin_block_confirmation_markup(target))


@bot.callback_query_handler(func=lambda c: bool(c.data) and (c.data.startswith("block_confirm:") or c.data == "block_cancel"))
def block_confirmation(call):
    bot.answer_callback_query(call.id)
    if call.from_user.id != ADMIN_ID:
        return
    pending = pending_block_actions.pop(call.from_user.id, None)
    if call.data == "block_cancel":
        send(ADMIN_ID, "Блокировка отменена.")
        return
    try:
        target = int(call.data.split(":", 1)[1])
        if not pending or pending[0] != target:
            send(ADMIN_ID, "Подтверждение устарело. Запустите /block ещё раз.")
            return
        reason = pending[1]
        now = datetime.utcnow().isoformat()
        with db_transaction() as conn:
            conn.execute("""INSERT INTO blocked_users
                (telegram_user_id, reason, blocked_by, blocked_at, expires_at, is_active, updated_at)
                VALUES (?, ?, ?, ?, NULL, 1, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET reason=excluded.reason,
                blocked_by=excluded.blocked_by, blocked_at=excluded.blocked_at,
                expires_at=NULL, is_active=1, unblocked_by=NULL, unblocked_at=NULL,
                updated_at=excluded.updated_at""", (target, reason, ADMIN_ID, now, now))
            log_event(conn, "client_blocked", user_id=target, admin_id=ADMIN_ID, reason=reason)
            # A queued client is cancelled in the same transaction as the block.
            conn.execute("UPDATE support_requests SET status='cancelled', updated_at=? WHERE user_id=? AND status='waiting'",
                         (datetime.utcnow().isoformat(), target))
        send(ADMIN_ID, f"✅ Клиент <code>{target}</code> заблокирован.")
        notify_queue_positions()
        try:
            send(target, "Возможность создавать обращения временно ограничена. Если считаете это ошибкой, обратитесь к администрации.")
        except Exception:
            pass
    except Exception as e:
        print(f"block action failed: {e}")
        send(ADMIN_ID, "Не удалось сохранить блокировку в базе. Проверьте соединение и повторите попытку.")


def show_blocked_list(target_id=None):
    conn = db_connect()
    try:
        if target_id is not None:
            rows = conn.execute("SELECT telegram_user_id, reason, blocked_at FROM blocked_users WHERE telegram_user_id=? AND is_active=1",
                                (int(target_id),)).fetchall()
        else:
            rows = conn.execute("SELECT telegram_user_id, reason, blocked_at FROM blocked_users WHERE is_active=1 ORDER BY blocked_at DESC LIMIT 50").fetchall()
    finally:
        conn.close()
    if not rows:
        send(ADMIN_ID, "Активных блокировок нет.")
        return
    for target, reason, blocked_at in rows:
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("Снять блокировку", callback_data=f"unblock:{int(target)}"))
        send(ADMIN_ID, f"⛔ <code>{int(target)}</code>\nПричина: {html.escape(reason)}\nДата: {html.escape(blocked_at)}", markup)


@bot.message_handler(commands=["blocked"])
def blocked_command(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split(maxsplit=1)
    target_id = int(parts[1]) if len(parts) == 2 and valid_telegram_id(parts[1]) else None
    show_blocked_list(target_id)


@bot.message_handler(func=lambda m: m.chat.id == ADMIN_ID and m.from_user.id == ADMIN_ID and ADMIN_ID in admin_input_state,
                     content_types=["text"])
def admin_menu_text_input(message):
    state = admin_input_state.get(ADMIN_ID)
    value = (message.text or "").strip()
    if value.lower() in ("отмена", "cancel"):
        admin_input_state.pop(ADMIN_ID, None)
        send_admin_menu(ADMIN_ID)
        return
    if state in ("block_id", "search_id", "unblock_id") and not valid_telegram_id(value):
        send(ADMIN_ID, "Нужен положительный числовой Telegram ID. Введите ещё раз или напишите «Отмена».")
        return
    if state == "block_id":
        target = int(value)
        if target == ADMIN_ID:
            send(ADMIN_ID, "Нельзя заблокировать аккаунт администратора. Введите другой ID или «Отмена».")
            return
        admin_input_state[ADMIN_ID] = ("block_reason", target)
        send(ADMIN_ID, f"Введите причину блокировки клиента <code>{target}</code>:")
    elif isinstance(state, tuple) and state[0] == "block_reason":
        target = state[1]
        admin_input_state.pop(ADMIN_ID, None)
        if not value:
            send(ADMIN_ID, "Причина обязательна. Нажмите «Заблокировать клиента» и повторите.")
            return
        pending_block_actions[ADMIN_ID] = (target, value[:500])
        send(ADMIN_ID, f"Подтвердите блокировку клиента <code>{target}</code>. Причина: {html.escape(value[:500])}",
             admin_block_confirmation_markup(target))
    elif state == "search_id":
        admin_input_state.pop(ADMIN_ID, None)
        show_blocked_list(int(value))
    elif state == "unblock_id":
        admin_input_state.pop(ADMIN_ID, None)
        unblock_user(int(value))


def unblock_user(target):
    try:
        now = datetime.utcnow().isoformat()
        with db_transaction() as conn:
            conn.execute("UPDATE blocked_users SET is_active=0, unblocked_by=?, unblocked_at=?, updated_at=? WHERE telegram_user_id=? AND is_active=1",
                         (ADMIN_ID, now, now, target))
            log_event(conn, "client_unblocked", user_id=target, admin_id=ADMIN_ID)
        send(ADMIN_ID, f"✅ Блокировка клиента <code>{target}</code> снята.")
    except Exception as e:
        print(f"unblock failed: {e}")
        send(ADMIN_ID, "Не удалось снять блокировку в базе.")


@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("unblock:"))
def unblock_callback(call):
    bot.answer_callback_query(call.id)
    if call.from_user.id != ADMIN_ID:
        return
    try:
        target = int(call.data.split(":", 1)[1])
        unblock_user(target)
    except Exception as e:
        print(f"unblock callback failed: {e}")


@bot.message_handler(commands=["unblock"])
def unblock_command(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not valid_telegram_id(parts[1]):
        send(ADMIN_ID, "Формат: /unblock TELEGRAM_ID")
        return
    target = int(parts[1])
    unblock_user(target)


# ───────────────────────── Меню (inline) ─────────────────────────
@bot.callback_query_handler(func=lambda c: c.data == "menu:home")
def cb_home(call):
    bot.answer_callback_query(call.id)
    name = call.from_user.first_name or "друже"
    edit_screen(call, home_text(name), home_markup)


@bot.callback_query_handler(func=lambda c: c.data == "menu:schedule")
def cb_schedule(call):
    bot.answer_callback_query(call.id)
    edit_screen(call, schedule_text(), schedule_markup)


@bot.callback_query_handler(func=lambda c: c.data == "req:start")
def cb_request(call):
    bot.answer_callback_query(call.id)
    begin_request(call.message.chat.id)


@bot.callback_query_handler(func=lambda c: c.data == "request:status")
def cb_request_status(call):
    bot.answer_callback_query(call.id)
    send_request_status(call.message.chat.id)


@bot.callback_query_handler(func=lambda c: c.data == "request:cancel")
def cb_request_cancel(call):
    bot.answer_callback_query(call.id)
    user_id = int(call.from_user.id)
    try:
        with db_transaction() as conn:
            changed = bool(conn.execute("SELECT 1 FROM support_requests WHERE user_id=? AND status='waiting'", (user_id,)).fetchone())
            if changed:
                conn.execute("UPDATE support_requests SET status='cancelled', updated_at=? WHERE user_id=? AND status='waiting'",
                             (datetime.utcnow().isoformat(), user_id))
                log_event(conn, "request_cancelled", user_id=user_id, reason="client")
        if changed:
            send(user_id, "Ожидание отменено. Если понадобится помощь, можно создать новое обращение.", home_markup)
            notify_queue_positions()
        else:
            send_request_status(user_id)
    except Exception as e:
        print(f"request cancel failed: {e}")
        send(user_id, "Не удалось отменить ожидание. Попробуйте позже.")


# Совместимость со старой нижней клавиатурой
@bot.message_handler(func=lambda m: m.text == "📅 Графік роботи")
def legacy_schedule(message):
    send(message.chat.id, schedule_text(), schedule_markup)


@bot.message_handler(func=lambda m: m.text == "✍️ Написати майстру")
def legacy_request(message):
    begin_request(message.chat.id)


# ───────────────────────── Заявка ─────────────────────────
def begin_request(chat_id):
    if chat_id == ADMIN_ID:
        send(chat_id, "👨‍💼 Ви адміністратор.")
        return
    now_tick = time.monotonic()
    if now_tick - request_cooldowns.get(chat_id, 0) < 2:
        return
    request_cooldowns[chat_id] = now_tick

    try:
        if is_blocked(chat_id):
            send(chat_id, "⛔️ Возможность создавать обращения временно ограничена. Если считаете это ошибкой, обратитесь к администрации.")
            return
        conn = db_connect()
        try:
            row = conn.execute("SELECT status FROM support_requests WHERE user_id=? AND status IN ('waiting','chat_active') ORDER BY id DESC LIMIT 1", (int(chat_id),)).fetchone()
            if row and row[0] in ("waiting", "chat_active"):
                if row[0] == "chat_active":
                    send(chat_id, "💬 У вас уже идёт диалог с мастером.", chat_keyboard())
                else:
                    send(chat_id, f"⏳ Ваше обращение уже в очереди. Позиция: №{queue_position(conn, chat_id)}.", status_markup())
                return
        finally:
            conn.close()
    except Exception as e:
        print(f"request pre-check failed: {e}")
        send(chat_id, "⚠️ Сейчас не удаётся проверить возможность создать обращение. Попробуйте чуть позже.")
        return

    note = ""
    if not is_working_hours():
        note = "\n\n🌙 <i>Зараз неробочий час — майстер відповість, щойно відкриється.</i>"

    waiting_for_phone[chat_id] = True
    send(
        chat_id,
        f"<b>Крок 1 з 2</b>  ▰▱\n\n"
        f"📱 Поділіться номером телефону — натисніть кнопку нижче.{note}",
        phone_keyboard(),
    )


@bot.message_handler(func=lambda m: m.text == "❌ Скасувати")
def cancel_request(message):
    waiting_for_phone.pop(message.chat.id, None)
    waiting_for_name.pop(message.chat.id, None)
    try:
        with db_transaction() as conn:
            conn.execute("DELETE FROM request_intakes WHERE user_id=?", (int(message.chat.id),))
    except Exception as e:
        print(f"cancel intake cleanup failed: {e}")
    send(message.chat.id, "❌ Заявку скасовано.", types.ReplyKeyboardRemove())
    show_home(message.chat.id, message.from_user.first_name or "друже", clear_kb=False)


@bot.message_handler(content_types=["contact"])
def handle_contact(message):
    if message.chat.id not in waiting_for_phone:
        if _is_in_active_chat(message):
            handle_chat(message)
        return
    phone = message.contact.phone_number
    with data_lock:
        chats = get_active_chats()
        chats[message.chat.id] = {"phone": phone, "user_id": message.chat.id}
        save_chats(chats)
    waiting_for_phone.pop(message.chat.id, None)
    waiting_for_name[message.chat.id] = True
    send(
        message.chat.id,
        f"✅ Номер збережено: <code>{html.escape(str(phone))}</code>\n\n"
        f"<b>Крок 2 з 2</b>  ▰▰\n\n"
        f"👤 Як до вас звертатися? Напишіть ваше ім'я.",
        types.ReplyKeyboardRemove(),
    )


@bot.message_handler(func=lambda m: m.chat.id in waiting_for_name)
def handle_name(message):
    if message.text and message.text.startswith("/"):
        return
    name = (message.text or "Без імені").strip()[:100]
    user_id = message.chat.id

    chats = get_active_chats()
    if user_id not in chats or not chats[user_id].get("phone"):
        waiting_for_name.pop(user_id, None)
        send(user_id, "❌ Сесія застаріла. Спробуйте ще раз.")
        show_home(user_id, name)
        return
    phone = chats[user_id]["phone"]
    waiting_for_name.pop(user_id, None)

    try:
        status, position, busy = create_support_request(user_id, phone, name, message.message_id)
    except Exception as e:
        print(f"request creation failed: {e}")
        send(user_id, "⚠️ Не вдалося зберегти звернення. Перевірте інтернет і спробуйте ще раз.")
        return
    if status == "blocked":
        send(user_id, "⛔️ Возможность создавать обращения временно ограничена. Если считаете это ошибкой, обратитесь к администрации.")
        return
    if status == "limit":
        send(user_id, "🚫 Вы достигли лимита запросов на связь с оператором — 3 за сегодня. Пожалуйста, попробуйте завтра.")
        return
    if status == "chat_active":
        send(user_id, "💬 У вас уже идёт диалог с мастером.", chat_keyboard())
        return

    when = "найближчим часом" if is_working_hours() else "у робочий час"
    send(
        user_id,
        f"🎉 <b>Дякуємо, {html.escape(name)}!</b>\n\n"
        f"Запрос принят. Позиция в очереди: №{position}. Мастер подключится, когда освободится.{'' if is_working_hours() else ' Сейчас нерабочее время — мы свяжемся в рабочие часы.'}",
        status_markup,
        effect=FX_PARTY,
    )

    now = datetime.now(KYIV_TZ)
    off = "\n🌙 <i>Подано поза робочим часом</i>" if not is_working_hours(now) else ""
    admin_text = (
        f"📬 <b>Нова заявка</b>{off}\n\n"
        f"<blockquote>👤 <b>{html.escape(name)}</b>\n"
        f"📱 <code>{html.escape(str(phone))}</code>\n"
        f"🆔 Telegram ID: <code>{user_id}</code></blockquote>\n"
        f"🕒 {now.strftime('%d.%m  %H:%M')}"
    )
    try:
        send(ADMIN_ID, admin_text, request_markup(user_id))
        notify_queue_positions()
    except Exception as e:
        print(f"Failed to notify admin: {e}")


# ───────────────────────── Відкриття чату ─────────────────────────
@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.startswith("open_chat_"))
def open_chat(call):
    try:
        bot.answer_callback_query(call.id)
    except Exception as e:
        print(f"answer_callback_query error: {e}")

    try:
        if call.from_user.id != ADMIN_ID:
            return
        user_id = int(call.data.split("_")[-1])
        session, result = claim_next_request(user_id)
        if not session:
            message = {"busy": "⚠️ Сначала завершите текущий диалог.",
                       "empty": "Заявка не найдена или уже закрыта.",
                       "not_next": "Заявки обрабатываются по очереди. Сначала откройте самое раннее обращение.",
                       "blocked": "Клиент заблокирован и пропущен."}.get(result, "Не удалось открыть обращение.")
            bot.send_message(ADMIN_ID, message)
            return
        notify_queue_positions()

        reset_inactivity_timer(user_id)

        # карточка заявки: убрать кнопку и поставить отметку
        try:
            bot.edit_message_text(
                f"{call.message.html_text}\n\n✅ <b>Чат відкрито</b>",
                call.message.chat.id, call.message.message_id,
                parse_mode="HTML", reply_markup=None,
            )
        except Exception:
            try:
                bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
            except Exception:
                pass

        try:
            send(
                user_id,
                "✅ <b>Майстер підключився</b>\n\n"
                "Можете писати — ми на зв'язку.\n"
                "<i>Чат закриється через 10 хвилин без активності.</i>",
                chat_keyboard(),
                effect=FX_PARTY,
            )
        except Exception as e:
            print(f"Cannot message user {user_id}: {e}")
            bot.send_message(ADMIN_ID, f"⚠️ Не вдалося написати користувачу (можливо, він заблокував бота): {e}")
            with data_lock:
                with db_transaction() as conn:
                    conn.execute("UPDATE support_requests SET status='completed', updated_at=? WHERE user_id=? AND status='chat_active'",
                                 (datetime.utcnow().isoformat(), user_id))
            cancel_inactivity_timer(user_id)
            promote_next_request()
            return

        send(
            ADMIN_ID,
            f"💬 <b>Чат з {html.escape(session.get('name', 'клієнтом'))} відкрито</b>\n"
            f"Пишіть — повідомлення будуть передані.\n"
            f"<i>Закриється через 10 хвилин без активності.</i>",
            chat_keyboard(),
        )
    except Exception as e:
        print(f"open_chat error: {e}")
        try:
            bot.send_message(ADMIN_ID, f"❌ Помилка відкриття чату: {e}")
        except Exception:
            pass


# ───────────────────────── Закриття чату ─────────────────────────
@bot.message_handler(func=lambda m: m.text == "🛑 Завершити чат")
def close_chat_button(message):
    close_chat(message)


def close_chat(message):
    uid = message.chat.id
    target = find_active_user_for_admin() if uid == ADMIN_ID else uid
    if not target:
        bot.send_message(ADMIN_ID, "⚠️ Нет активных диалогов.", reply_markup=types.ReplyKeyboardRemove())
        return
    chats = get_active_chats()
    session = chats.get(target)
    if not session or session.get("status") != "chat_active":
        if uid != ADMIN_ID:
            send(uid, "⚠️ Активный диалог не найден.")
            show_home(uid, message.from_user.first_name or "друже")
        return
    cancel_inactivity_timer(target)
    try:
        with db_transaction() as conn:
            conn.execute("UPDATE support_requests SET status='completed', updated_at=? WHERE user_id=? AND status='chat_active'",
                         (datetime.utcnow().isoformat(), int(target)))
            log_event(conn, "request_completed", user_id=target, admin_id=ADMIN_ID)
    except Exception as e:
        print(f"close chat database error: {e}")
        send(uid, "⚠️ Не удалось завершить диалог из-за ошибки базы. Попробуйте ещё раз.")
        return
    target_name = session.get("name", "друже")

    if uid == ADMIN_ID:
        try:
            send(target, f"🛑 <b>Майстер завершив чат</b>\nДякуємо, що звернулися до {BRAND}!")
            show_home(target, target_name)
        except Exception as e:
            print(f"close notify user: {e}")
        bot.send_message(ADMIN_ID, "🛑 Диалог завершён.", reply_markup=types.ReplyKeyboardRemove())
    else:
        if admin_id:
            try:
                bot.send_message(admin_id, "🛑 Користувач завершив чат.", reply_markup=types.ReplyKeyboardRemove())
            except Exception as e:
                print(f"close notify admin: {e}")
        send(uid, f"🛑 <b>Чат завершено</b>\nДякуємо, що звернулися до {BRAND}!")
        show_home(uid, message.from_user.first_name or "друже")
    promote_next_request()


# ───────────────────────── Переписка ─────────────────────────
def _is_in_active_chat(message):
    if message.text == "🛑 Завершити чат":
        return False
    chat_id = message.chat.id
    if chat_id == ADMIN_ID:
        return find_active_user_for_admin() is not None
    session = get_active_chats().get(chat_id)
    return bool(session and session.get("status") == "chat_active")


CHAT_CONTENT_TYPES = [
    "text", "photo", "video", "voice", "video_note",
    "audio", "document", "sticker", "animation", "location", "contact",
]


@bot.message_handler(content_types=CHAT_CONTENT_TYPES, func=lambda m: _is_in_active_chat(m))
def handle_chat(message):
    uid = message.chat.id
    chats = get_active_chats()

    if uid == ADMIN_ID:
        target = find_active_user_for_admin()
        if target:
            reset_inactivity_timer(target)
            forward_media(message, target, "🛠 Майстер")
        else:
            bot.send_message(ADMIN_ID, "⚠️ Немає активних чатів.")
    else:
        session = chats.get(uid, {})
        admin_id = session.get("admin_id")
        if admin_id:
            reset_inactivity_timer(uid)
            forward_media(message, admin_id, f"👤 {html.escape(session.get('name', 'Користувач'))}")


@bot.message_handler(func=lambda m: True)
def other_messages(message):
    chat_id = message.chat.id
    if chat_id in waiting_for_phone:
        send(chat_id, "📱 Натисніть кнопку <b>«Поділитися номером»</b> нижче.", phone_keyboard())
    elif chat_id in waiting_for_name:
        send(chat_id, "👤 Напишіть, будь ласка, ваше ім'я.")
    else:
        send(chat_id, "Оберіть дію:", home_markup)


# ───────────────────────── Веб-сервер ─────────────────────────
@app.route("/", methods=["GET"])
def index():
    return "Bot is running", 200


@app.route(WEBHOOK_PATH, methods=["POST"])
def webhook():
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return "Forbidden", 403
    try:
        update = telebot.types.Update.de_json(request.get_data().decode("UTF-8"))
        kind = "callback_query" if update.callback_query else "message" if update.message else "other"
        print(f"update {update.update_id}: {kind}")
        with db_transaction() as conn:
            duplicate = conn.execute("SELECT 1 FROM processed_updates WHERE update_id=?", (int(update.update_id),)).fetchone()
            if duplicate:
                log_event(conn, "duplicate_telegram_update", details=str(update.update_id))
                return "OK", 200
            conn.execute("INSERT INTO processed_updates(update_id, processed_at) VALUES (?, ?)",
                         (int(update.update_id), datetime.utcnow().isoformat()))
        bot.process_new_updates([update])
    except Exception as e:
        print(f"webhook error: {e}")
        return "Internal Server Error", 500
    return "OK", 200


def setup_webhook():
    try:
        bot.remove_webhook()
        bot.set_webhook(
            url=f"{WEBHOOK_URL}{WEBHOOK_PATH}",
            allowed_updates=["message", "callback_query"],
            secret_token=WEBHOOK_SECRET,
        )
        print("✅ Webhook set")
    except Exception as e:
        print(f"❌ Webhook setup failed: {e}")


def setup_profile():
    """Меню команд и описание бота (то, что клиент видит ещё до /start)."""
    try:
        bot.set_my_commands([
            types.BotCommand("start", "Головне меню"),
            types.BotCommand("help", "Як це працює"),
            types.BotCommand("admin", "Панель адміністратора"),
        ])
        bot.set_my_short_description(f"{BRAND} — напишіть майстру прямо в Telegram")
        bot.set_my_description(
            f"{BRAND}: залиште заявку за хвилину — майстер зв'яжеться з вами в цьому чаті.\n\n"
            "Пн–Пт 10:00–18:00 · Сб 11:00–14:00 · Нд вихідний"
        )
    except Exception as e:
        print(f"Profile setup failed: {e}")


print("Connecting to Turso and initializing schema...")
init_db()
print("Turso schema is ready.")
for active_id, active_session in load_chats().items():
    if active_session.get("status") == "chat_active":
        reset_inactivity_timer(active_id)

setup_webhook()
if os.getenv("SETUP_PROFILE", "1") == "1":
    setup_profile()
