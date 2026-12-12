import os
import re
import json
import html
import time
import hashlib
import threading
import sqlite3
import uuid
import traceback
import requests
from datetime import datetime, timedelta
import pytz

from flask import Flask, request, jsonify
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

ADMIN_ID = int(ADMIN_ID)
WEBHOOK_URL = WEBHOOK_URL.rstrip("/")

BRAND = "ТОП СЕРВІС"
BANNER_PATH = os.getenv("BANNER_PATH", "banner.png")
BANNER_FILE_ID = None  # кэш file_id после первой отправки баннера

_digest = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()
WEBHOOK_PATH = f"/wh_{_digest[:32]}"
WEBHOOK_SECRET = _digest[32:64]

try:
    KYIV_TZ = pytz.timezone("Europe/Kyiv")
except pytz.UnknownTimeZoneError:
    KYIV_TZ = pytz.timezone("Europe/Kiev")

# Сайт: с каких адресов разрешены заявки (через запятую). Пусто — с любого.
# Пример: SITE_ORIGINS=https://topservis.com.ua,https://www.topservis.com.ua
SITE_ORIGINS = [o.strip().rstrip("/") for o in os.getenv("SITE_ORIGINS", "").split(",") if o.strip()]
LEAD_RATE_LIMIT = (5, 10 * 60)    # не больше 5 заявок с одного IP за 10 минут
LEAD_DEDUP_SECONDS = 120          # повтор того же номера за 2 минуты игнорируем

INACTIVITY_TIMEOUT = 10 * 60     # автозакрытие чата, секунд
SWEEP_INTERVAL = 30              # как часто проверять неактивные чаты, секунд
STALE_FLOW_TIMEOUT = 60 * 60     # незавершённая анкета (телефон/имя) живёт 1 час

# weekday(): 0 = понеділок ... 6 = неділя; значение (открытие, закрытие) или None
SCHEDULE = {0: (10, 18), 1: (10, 18), 2: (10, 18), 3: (10, 18), 4: (10, 18), 5: (11, 14), 6: None}
DAY_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]
DAY_ACC = ["понеділок", "вівторок", "середу", "четвер", "п'ятницю", "суботу", "неділю"]

# Эффекты сообщений (анимация на весь экран в личных чатах)
FX_PARTY = "5046509860389126442"   # 🎉

bot = telebot.TeleBot(BOT_TOKEN, threaded=False)
app = Flask(__name__)

# ── База данных ──
# Turso (облачная libSQL) — если заданы обе переменные. Иначе локальный SQLite-файл (только для тестов:
# на бесплатных хостингах он стирается при деплое).
TURSO_URL = (os.getenv("TURSO_DATABASE_URL") or "").strip()
TURSO_TOKEN = (os.getenv("TURSO_AUTH_TOKEN") or "").strip()
USE_TURSO = bool(TURSO_URL and TURSO_TOKEN)
DB_FILE = os.getenv("DB_FILE", "bot.db")
# старый JSON с сессиями — будет один раз импортирован в базу
LEGACY_JSON = os.getenv("DATA_FILE", "chat_sessions.json")
data_lock = threading.RLock()

# Статусы сессии (хранятся в файле, переживают перезапуск):
#   need_phone  — ждём номер телефона
#   need_name   — ждём имя
#   waiting_admin — заявка отправлена мастеру
#   chat_active — идёт чат
#   closed      — завершено
BTN_CLOSE = "🛑 Завершити чат"
BTN_CANCEL = "❌ Скасувати"


# ───────────────────────── База данных ─────────────────────────
class DBResult:
    def __init__(self, rows=None, affected=0):
        self.rows = rows or []
        self.affected = affected


_http = requests.Session()
_sqlite_conn = None
_sqlite_lock = threading.Lock()
_schema_ready = False
_schema_lock = threading.Lock()


def _turso_endpoint():
    u = TURSO_URL.rstrip("/")
    if u.startswith("libsql://"):
        u = "https://" + u[len("libsql://"):]
    elif not u.startswith("http"):
        u = "https://" + u
    return u + "/v2/pipeline"


def _t_enc(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        return {"type": "integer", "value": str(int(v))}
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    return {"type": "text", "value": str(v)}


def _t_dec(c):
    t = c.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(c["value"])
    if t == "float":
        return float(c["value"])
    return c.get("value")


def _turso_run(sql, args):
    body = {"requests": [
        {"type": "execute", "stmt": {"sql": sql, "args": [_t_enc(a) for a in args]}},
        {"type": "close"},
    ]}
    headers = {"Authorization": f"Bearer {TURSO_TOKEN}", "Content-Type": "application/json"}
    last = None
    for attempt in range(3):
        try:
            r = _http.post(_turso_endpoint(), json=body, headers=headers, timeout=15)
            if r.status_code >= 500:
                raise RuntimeError(f"Turso HTTP {r.status_code}")
            if r.status_code >= 400:
                raise RuntimeError(f"Turso HTTP {r.status_code}: {r.text[:200]}")
            item = r.json()["results"][0]
            if item.get("type") == "error":
                raise RuntimeError(f"Turso SQL error: {item['error'].get('message')}")
            res = item["response"]["result"]
            cols = [c.get("name") for c in res.get("cols", [])]
            rows = [dict(zip(cols, [_t_dec(c) for c in row])) for row in res.get("rows", [])]
            return DBResult(rows, res.get("affected_row_count") or 0)
        except RuntimeError as e:
            if "SQL error" in str(e) or "HTTP 4" in str(e):
                raise
            last = e
        except Exception as e:
            last = e
        time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(f"Turso недоступна: {last}")


def _sqlite_run(sql, args):
    global _sqlite_conn
    with _sqlite_lock:
        if _sqlite_conn is None:
            _sqlite_conn = sqlite3.connect(DB_FILE, check_same_thread=False, isolation_level=None)
        cur = _sqlite_conn.execute(sql, tuple(args))
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = [dict(zip(cols, r)) for r in cur.fetchall()] if cols else []
        return DBResult(rows, cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0)


def _run(sql, args=()):
    return _turso_run(sql, args) if USE_TURSO else _sqlite_run(sql, args)


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS sessions (
        user_id INTEGER PRIMARY KEY,
        status TEXT,
        phone TEXT,
        name TEXT,
        admin_id INTEGER,
        timestamp TEXT,
        last_activity REAL,
        updated REAL,
        notified INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS blocked (
        user_id INTEGER PRIMARY KEY,
        name TEXT,
        phone TEXT,
        blocked_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS leads (
        id TEXT PRIMARY KEY,
        name TEXT,
        phone TEXT,
        details TEXT,
        created TEXT,
        ts REAL,
        notified INTEGER,
        done INTEGER DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_sessions_status ON sessions(status)",
]


def import_legacy_json():
    """Разовый перенос старого chat_sessions.json в базу."""
    if not os.path.exists(LEGACY_JSON):
        return
    try:
        if _run("SELECT COUNT(*) AS c FROM sessions").rows[0]["c"] > 0:
            return
        with open(LEGACY_JSON, "r", encoding="utf-8") as f:
            old = json.load(f)
        for k, s in old.items():
            _run("INSERT OR IGNORE INTO sessions(user_id,status,phone,name,admin_id,timestamp,updated,notified) "
                 "VALUES(?,?,?,?,?,?,?,1)",
                 (int(k), s.get("status"), s.get("phone"), s.get("name"), s.get("admin_id"),
                  s.get("timestamp"), time.time()))
        os.replace(LEGACY_JSON, LEGACY_JSON + ".migrated")
        print(f"✅ Импортировано сессий из JSON: {len(old)}")
    except Exception as e:
        print(f"legacy import skipped: {e}")


def _ensure_schema():
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        for stmt in SCHEMA:
            _run(stmt)
        try:  # база от прошлой версии: добавляем колонку, если её ещё нет
            _run("ALTER TABLE sessions ADD COLUMN notified INTEGER")
        except Exception:
            pass
        _schema_ready = True
        import_legacy_json()


# Кэш на время обработки одного апдейта (запросы к облачной БД не мгновенные)
_tls = threading.local()
MEMO_TTL = 2.0


def _memo():
    d = getattr(_tls, "d", None)
    if d is None:
        d = _tls.d = {}
    return d


def memo_clear():
    _memo().clear()


def memo_get(key):
    hit = _memo().get(key)
    if hit and time.time() - hit[1] < MEMO_TTL:
        return True, hit[0]
    return False, None


def memo_put(key, value):
    _memo()[key] = (value, time.time())
    return value


def db(sql, args=()):
    _ensure_schema()
    res = _run(sql, args)
    if not sql.lstrip().upper().startswith("SELECT"):
        memo_clear()
    return res


# ───────────────────────── Сессии ─────────────────────────
SESSION_FIELDS = {"status", "phone", "name", "admin_id", "timestamp", "last_activity", "notified"}


def get_session(uid):
    ok, val = memo_get(("s", uid))
    if ok:
        return dict(val) if val else None
    rows = db("SELECT * FROM sessions WHERE user_id=?", (uid,)).rows
    s = {k: v for k, v in rows[0].items() if v is not None} if rows else None
    memo_put(("s", uid), s)
    return dict(s) if s else None


def get_status(uid):
    s = get_session(uid)
    return s.get("status") if s else None


def new_session(uid, status):
    """Начать анкету заново (старая сессия клиента заменяется)."""
    db("INSERT OR REPLACE INTO sessions(user_id,status,updated) VALUES(?,?,?)", (uid, status, time.time()))


def update_session(uid, **fields):
    """Обновить поля существующей сессии. Возвращает сессию или None, если её нет."""
    fields = {k: v for k, v in fields.items() if k in SESSION_FIELDS}
    cols = ", ".join(f"{k}=?" for k in fields)
    res = db(f"UPDATE sessions SET {cols}{', ' if cols else ''}updated=? WHERE user_id=?",
             (*fields.values(), time.time(), uid))
    if not res.affected:
        return None
    return get_session(uid)


def drop_session(uid):
    db("DELETE FROM sessions WHERE user_id=?", (uid,))


def drop_pending_flow(uid):
    """Сбросить незавершённую анкету (телефон/имя)."""
    db("DELETE FROM sessions WHERE user_id=? AND status IN ('need_phone','need_name')", (uid,))


def touch(uid):
    """Отметить активность в чате (для автозакрытия)."""
    db("UPDATE sessions SET last_activity=? WHERE user_id=?", (time.time(), uid))


def close_session(uid):
    """Атомарно закрыть открытый чат. True — если именно этот вызов его закрыл."""
    return db("UPDATE sessions SET status='closed', updated=? WHERE user_id=? AND status='chat_active'",
              (time.time(), uid)).affected > 0


# ───────────────────────── Блокировки ─────────────────────────
def is_blocked(uid):
    if uid == ADMIN_ID:
        return False
    ok, val = memo_get(("b", uid))
    if ok:
        return val
    return memo_put(("b", uid), bool(db("SELECT 1 AS x FROM blocked WHERE user_id=?", (uid,)).rows))


def get_blocked(uid):
    rows = db("SELECT * FROM blocked WHERE user_id=?", (uid,)).rows
    return rows[0] if rows else None


def block_user(uid):
    """Заблокировать клиента. Открытый чат и неотвеченная заявка закрываются.
    Возвращает (успех, был_ли_открыт_чат)."""
    if uid == ADMIN_ID:
        return False, False
    s = get_session(uid) or {}
    was_active = s.get("status") == "chat_active"
    with data_lock:
        db("INSERT OR REPLACE INTO blocked(user_id,name,phone,blocked_at) VALUES(?,?,?,?)",
           (uid, s.get("name") or "—", s.get("phone") or "—", datetime.now(KYIV_TZ).isoformat()))
        db("UPDATE sessions SET status='closed', updated=? WHERE user_id=? "
           "AND status IN ('chat_active','waiting_admin','need_phone','need_name')", (time.time(), uid))
    if was_active:
        try:
            bot.send_message(uid, "🛑 Чат завершено.", reply_markup=types.ReplyKeyboardRemove())
        except Exception as e:
            print(f"block notify user: {e}")
        try:
            bot.send_message(ADMIN_ID, "🛑 Чат завершено.", reply_markup=types.ReplyKeyboardRemove())
        except Exception:
            pass
    return True, was_active


def unblock_user(uid):
    return db("DELETE FROM blocked WHERE user_id=?", (uid,)).affected > 0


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
        # localize — чтобы переход на летнее/зимнее время не сдвигал час
        start = KYIV_TZ.localize(datetime(d.year, d.month, d.day, s[0]))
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
    m.add(types.KeyboardButton(BTN_CANCEL))
    return m


def name_keyboard():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True)
    m.add(types.KeyboardButton(BTN_CANCEL))
    return m


def chat_keyboard():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True)
    m.add(types.KeyboardButton(BTN_CLOSE))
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
    """Заменить экран «на месте» (работает и для фото-баннера, и для текста).
    Если редактирование невозможно — отправляем экран новым сообщением."""
    msg = call.message
    for styled in (True, False):
        try:
            if getattr(msg, "content_type", None) == "photo":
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
    try:
        send(msg.chat.id, text, markup)
    except Exception as e:
        print(f"edit_screen send fallback: {e}")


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
                    bot.send_photo(chat_id, BANNER_FILE_ID, caption=text, parse_mode="HTML",
                                   reply_markup=home_markup(styled))
                else:
                    with open(BANNER_PATH, "rb") as f:
                        m = bot.send_photo(chat_id, f, caption=text, parse_mode="HTML",
                                           reply_markup=home_markup(styled))
                    BANNER_FILE_ID = m.photo[-1].file_id
                return
            except Exception as e:
                print(f"banner send ({'styled' if styled else 'plain'}): {e}")
                if BANNER_FILE_ID and os.path.exists(BANNER_PATH):
                    BANNER_FILE_ID = None  # кэш мог протухнуть — в следующий раз грузим файл
    send(chat_id, text, home_markup)


def display_name(user):
    return (user.first_name or "друже") if user else "друже"


# ───────────────────────── Автозакрытие по неактивности ─────────────────────────
def find_active_user_for_admin():
    ok, val = memo_get(("active",))
    if ok:
        return val
    rows = db("SELECT user_id FROM sessions WHERE status='chat_active' AND admin_id=? "
              "ORDER BY last_activity DESC LIMIT 1", (ADMIN_ID,)).rows
    return memo_put(("active",), rows[0]["user_id"] if rows else None)


def block_prompt_markup(uid):
    def build(styled=True):
        m = types.InlineKeyboardMarkup(row_width=1)
        m.add(StyledButton("🚫  Заблокувати клієнта", style="danger" if styled else None,
                           callback_data=f"pb:{uid}"))
        m.add(types.InlineKeyboardButton("✅  Не блокувати", callback_data=f"pk:{uid}"))
        return m
    return build


def ask_block(uid, name):
    """После завершения чата спрашиваем админа: заблокировать клиента или нет."""
    if uid == ADMIN_ID or is_blocked(uid):
        return
    try:
        send(ADMIN_ID, f"🚫 Заблокувати клієнта <b>{html.escape(name or 'Без імені')}</b>?",
             block_prompt_markup(uid))
    except Exception as e:
        print(f"ask_block error: {e}")


def notify_admin_new_request(uid):
    """Отправить админу карточку «Нова заявка». Заблокированным и уже обработанным — не шлём.
    Помечаем доставленной только после успешной отправки; иначе sweeper повторит попытку."""
    s = get_session(uid)
    if not s or s.get("status") != "waiting_admin" or is_blocked(uid):
        return False
    try:
        when = datetime.fromisoformat(s["timestamp"]) if s.get("timestamp") else datetime.now(KYIV_TZ)
    except Exception:
        when = datetime.now(KYIV_TZ)
    try:
        send(ADMIN_ID,
             admin_card_text(s.get("name") or "Без імені", s.get("phone") or "—", uid, when,
                             not is_working_hours(when)),
             request_markup(uid))
    except Exception as e:
        print(f"⚠️ Не вдалося сповістити адміна про заявку {uid}: {e} "
              f"(адмін має хоча б раз натиснути /start у боті)")
        return False
    db("UPDATE sessions SET notified=1 WHERE user_id=?", (uid,))
    return True


# ───────────────────────── Заявки с сайта ─────────────────────────
_lead_hits = {}
_lead_lock = threading.Lock()


def lead_card_text(lead):
    try:
        when = datetime.fromisoformat(lead["created"]).strftime("%d.%m  %H:%M")
    except Exception:
        when = "—"
    details = f"\n🛠 {html.escape(lead['details'])}" if lead.get("details") else ""
    return (
        f"🌐 <b>Нова заявка з сайту!</b>\n\n"
        f"<blockquote>👤 <b>{html.escape(lead.get('name') or 'Без імені')}</b>\n"
        f"📱 <code>{html.escape(lead.get('phone') or '—')}</code>{details}</blockquote>\n"
        f"🕒 {when}"
    )


def lead_markup(lead_id):
    def build(styled=True):
        m = types.InlineKeyboardMarkup()
        m.add(StyledButton("✅  Опрацьовано", style="success" if styled else None,
                           callback_data=f"lead:done:{lead_id}"))
        return m
    return build


def notify_admin_lead(lead_id):
    """Отправить админу заявку с сайта. Помечаем доставленной только после успеха — иначе повторит sweeper."""
    rows = db("SELECT * FROM leads WHERE id=?", (lead_id,)).rows
    if not rows or rows[0].get("notified") or rows[0].get("done"):
        return False
    lead = rows[0]
    try:
        send(ADMIN_ID, lead_card_text(lead), lead_markup(lead_id))
    except Exception as e:
        print(f"⚠️ Не вдалося сповістити адміна про заявку з сайту {lead_id}: {e} "
              f"(адмін має хоча б раз натиснути /start у боті)")
        return False
    db("UPDATE leads SET notified=1 WHERE id=?", (lead_id,))
    return True


def send_pending_leads(chat_id=None):
    chat_id = chat_id or ADMIN_ID
    rows = db("SELECT * FROM leads WHERE done=0 AND notified=1 ORDER BY ts ASC LIMIT 10").rows
    for lead in rows:
        send(chat_id, lead_card_text(lead), lead_markup(lead["id"]))
    return len(rows)


def _client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() if fwd else request.remote_addr) or "?"


def _rate_limited(ip):
    limit, window = LEAD_RATE_LIMIT
    now = time.time()
    with _lead_lock:
        hits = [t for t in _lead_hits.get(ip, []) if now - t < window]
        if len(hits) >= limit:
            _lead_hits[ip] = hits
            return True
        hits.append(now)
        _lead_hits[ip] = hits
        if len(_lead_hits) > 5000:   # чтобы словарь не рос бесконечно
            for k in [k for k, v in _lead_hits.items() if not v or now - v[-1] > window]:
                _lead_hits.pop(k, None)
    return False


def _pick(data, *names):
    for n in names:
        v = data.get(n)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _cors(resp):
    origin = request.headers.get("Origin", "")
    if not SITE_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = "*"
    elif origin.rstrip("/") in SITE_ORIGINS:
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Vary"] = "Origin"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


def _lead_response(payload, code=200):
    return _cors(jsonify(payload)), code


def notify_auto_closed(user_id, name, admin_id):
    try:
        send(user_id, "⏱ <b>Чат закрито</b>\n<i>10 хвилин без активності.</i>")
        show_home(user_id, name)
    except Exception as e:
        print(f"auto-close notify user: {e}")
    if admin_id:
        try:
            bot.send_message(admin_id, f"⏱ Чат з {name} закрито автоматично (10 хв без активності).",
                             reply_markup=types.ReplyKeyboardRemove())
        except Exception as e:
            print(f"auto-close notify admin: {e}")
        ask_block(user_id, name)


def sweep_once():
    """Закрыть чаты без активности и вычистить протухшие анкеты.
    Работает от времени в базе, поэтому переживает перезапуск сервера."""
    memo_clear()
    now = time.time()
    expired = []
    with data_lock:
        for r in db("SELECT user_id, name, admin_id, last_activity FROM sessions "
                    "WHERE status='chat_active'").rows:
            last = r.get("last_activity")
            if last is None:
                db("UPDATE sessions SET last_activity=? WHERE user_id=?", (now, r["user_id"]))
            elif now - last >= INACTIVITY_TIMEOUT and close_session(r["user_id"]):
                expired.append((r["user_id"], r.get("name") or "друже", r.get("admin_id")))
        db("DELETE FROM sessions WHERE status IN ('need_phone','need_name') AND updated < ?",
           (now - STALE_FLOW_TIMEOUT,))
    for uid, name, admin_id in expired:
        notify_auto_closed(uid, name, admin_id)
    # заявки, о которых админу не удалось сообщить (сбой сети, админ не нажал /start)
    for r in db("SELECT user_id FROM sessions WHERE status='waiting_admin' "
                "AND (notified IS NULL OR notified=0) LIMIT 5").rows:
        notify_admin_new_request(r["user_id"])
    for r in db("SELECT id FROM leads WHERE (notified IS NULL OR notified=0) AND done=0 LIMIT 5").rows:
        notify_admin_lead(r["id"])


def sweeper_loop():
    while True:
        time.sleep(SWEEP_INTERVAL)
        try:
            sweep_once()
        except Exception as e:
            print(f"sweeper error: {e}")


# ───────────────────────── Пересылка сообщений ─────────────────────────
LABEL_ONLY_TYPES = {"sticker", "video_note", "location", "contact"}


def forward_media(message, target_id, label):
    """label — готовый HTML-заголовок, например '🛠 Майстер'. Возвращает True при успехе."""
    head = f"<b>{label}</b>"
    caption = message.caption or ""
    cap = f"{head}\n{html.escape(caption)}" if caption else head
    ct = message.content_type

    try:
        if ct == "text":
            bot.send_message(target_id, f"{head}\n{html.escape(message.text)}", parse_mode="HTML")
            return True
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
        return True
    except Exception as e:
        print(f"forward_media error: {e}")
        try:
            bot.send_message(message.chat.id, f"❌ Не вдалося передати повідомлення: {html.escape(str(e))}",
                             parse_mode="HTML")
        except Exception:
            pass
        return False


# ───────────────────────── Утилиты ─────────────────────────
def _is_in_active_chat(message):
    """Идёт ли у этого человека открытый чат (для админа — с любым клиентом)."""
    if message.text == BTN_CLOSE:
        return False
    chat_id = message.chat.id
    if chat_id == ADMIN_ID:
        return find_active_user_for_admin() is not None
    s = get_session(chat_id)
    return bool(s and s.get("status") == "chat_active")


def has_status(*statuses):
    return lambda m: get_status(m.chat.id) in statuses


def normalize_phone(raw):
    """Приводит номер к виду +380XXXXXXXXX (для украинских) или +<цифры>. None — если не похоже на номер."""
    raw = str(raw).strip()
    digits = re.sub(r"\D", "", raw)
    if not 9 <= len(digits) <= 15:
        return None
    if raw.startswith("+"):
        return "+" + digits
    if len(digits) == 10 and digits.startswith("0"):
        return "+38" + digits
    if len(digits) == 9:
        return "+380" + digits
    return "+" + digits


def admin_card_text(name, phone, user_id, when, off_hours):
    off = "\n🌙 <i>Подано поза робочим часом</i>" if off_hours else ""
    return (
        f"🔔 <b>Нова заявка!</b>{off}\n\n"
        f"<blockquote>👤 <b>{html.escape(name)}</b>\n"
        f"📱 <code>{html.escape(str(phone))}</code>\n"
        f"🆔 <a href=\"tg://user?id={user_id}\">{user_id}</a></blockquote>\n"
        f"🕒 {when.strftime('%d.%m  %H:%M')}"
    )


# ───────────────────────── Команды ─────────────────────────
@bot.message_handler(commands=["start"])
def start(message):
    uid = message.chat.id
    # Идёт чат — не ломаем его, просто напоминаем
    if _is_in_active_chat(message):
        send(uid, "💬 <b>Чат відкрито</b>\nПишіть — повідомлення будуть передані.", chat_keyboard())
        return
    if uid == ADMIN_ID:
        show_admin_menu(uid)
        return
    drop_pending_flow(uid)
    show_home(uid, display_name(message.from_user))


@bot.message_handler(commands=["help"])
def help_command(message):
    extra = ""
    if message.chat.id == ADMIN_ID:
        extra = "\n\n🛠 <b>Адміністратор:</b> /menu — мастер-меню, /requests — нові заявки"
    send(
        message.chat.id,
        "ℹ️ <b>Як це працює</b>\n\n"
        "<blockquote>1️⃣  Натисніть «Написати майстру»\n"
        "2️⃣  Поділіться номером і назвіться\n"
        "3️⃣  Майстер відкриє чат — і ви на зв'язку</blockquote>\n"
        f"{status_line()}{extra}",
        home_markup,
    )


def send_pending_requests(chat_id=None):
    """Отправляет админу карточки неотвеченных заявок. Возвращает их количество."""
    chat_id = chat_id or ADMIN_ID
    pending = db("SELECT * FROM sessions WHERE status='waiting_admin' ORDER BY timestamp ASC").rows
    for s in pending[:10]:
        try:
            when = datetime.fromisoformat(s["timestamp"]) if s.get("timestamp") else datetime.now(KYIV_TZ)
        except Exception:
            when = datetime.now(KYIV_TZ)
        send(chat_id, admin_card_text(s.get("name") or "Без імені", s.get("phone") or "—",
                                      s["user_id"], when, False), request_markup(s["user_id"]))
    if len(pending) > 10:
        send(chat_id, f"…і ще {len(pending) - 10}. Обробіть ці — і відкрийте «Нові заявки» знову.")
    return len(pending)


@bot.message_handler(commands=["requests"], func=lambda m: m.chat.id == ADMIN_ID)
def admin_requests(message):
    if not send_pending_requests(message.chat.id):
        send(message.chat.id, "📭 Нових заявок немає.")


# ───────────────────────── Мастер-меню (только для админа) ─────────────────────────
def _short(text, n=18):
    text = (text or "—").strip()
    return text if len(text) <= n else text[:n - 1] + "…"


def _count(sql, args=()):
    return db(sql, args).rows[0]["c"]


def back_markup(target="adm:home"):
    def build(styled=True):
        m = types.InlineKeyboardMarkup()
        m.add(types.InlineKeyboardButton("‹  Назад", callback_data=target))
        return m
    return build


def render_admin_menu():
    n_req = _count("SELECT COUNT(*) AS c FROM sessions WHERE status='waiting_admin'")
    n_ban = _count("SELECT COUNT(*) AS c FROM blocked")
    n_leads = _count("SELECT COUNT(*) AS c FROM leads WHERE done=0 AND notified=1")
    active = find_active_user_for_admin()
    if active:
        s = get_session(active) or {}
        chat_line = f"💬 Активний чат: <b>{html.escape(s.get('name') or 'клієнт')}</b>"
    else:
        chat_line = "💬 Активного чату немає"
    text = (
        f"🛠 <b>Мастер-меню</b>\n<i>{BRAND}</i>\n\n"
        f"📬 Нових заявок: <b>{n_req}</b>\n"
        f"🌐 Заявок з сайту: <b>{n_leads}</b>\n"
        f"{chat_line}\n"
        f"🚫 Заблоковано: <b>{n_ban}</b>"
    )

    def build(styled=True):
        m = types.InlineKeyboardMarkup(row_width=1)
        m.add(types.InlineKeyboardButton(f"📬  Нові заявки ({n_req})", callback_data="adm:req"))
        m.add(types.InlineKeyboardButton(f"🌐  Заявки з сайту ({n_leads})", callback_data="adm:leads"))
        m.add(types.InlineKeyboardButton("🕘  Останні клієнти · блокування", callback_data="adm:recent"))
        m.add(types.InlineKeyboardButton(f"🚫  Заблоковані ({n_ban})", callback_data="adm:blocked"))
        return m
    return text, build


def render_recent():
    rows = db(
        "SELECT s.user_id AS user_id, s.name AS name, s.phone AS phone, "
        "(b.user_id IS NOT NULL) AS banned "
        "FROM sessions s LEFT JOIN blocked b ON b.user_id = s.user_id "
        "WHERE s.name IS NOT NULL AND s.user_id != ? ORDER BY s.updated DESC LIMIT 5", (ADMIN_ID,)
    ).rows
    if not rows:
        return "🕘 <b>Останні клієнти</b>\n\nПоки що клієнтів немає.", back_markup()
    lines = []
    for i, r in enumerate(rows, 1):
        icon = "🚫" if r["banned"] else "👤"
        lines.append(f"{i}. {icon} <b>{html.escape(r['name'])}</b> · <code>{html.escape(r['phone'] or '—')}</code>")
    text = "🕘 <b>Останні клієнти</b>\n<i>Натисніть, щоб заблокувати або розблокувати.</i>\n\n" + "\n".join(lines)

    def build(styled=True):
        m = types.InlineKeyboardMarkup(row_width=1)
        for r in rows:
            label = _short(r["name"])
            if r["banned"]:
                m.add(StyledButton(f"✅  Розблокувати · {label}", style="success" if styled else None,
                                   callback_data=f"adm:u:{r['user_id']}:rc"))
            else:
                m.add(StyledButton(f"🚫  Заблокувати · {label}", style="danger" if styled else None,
                                   callback_data=f"adm:b:{r['user_id']}:rc"))
        m.add(types.InlineKeyboardButton("‹  Назад", callback_data="adm:home"))
        return m
    return text, build


def render_blocked():
    total = _count("SELECT COUNT(*) AS c FROM blocked")
    rows = db("SELECT * FROM blocked ORDER BY blocked_at DESC LIMIT 20").rows
    if not rows:
        return "🚫 <b>Заблоковані</b>\n\nСписок порожній.", back_markup()
    lines = []
    for r in rows:
        try:
            d = datetime.fromisoformat(r["blocked_at"]).strftime("%d.%m.%Y")
        except Exception:
            d = "—"
        lines.append(f"• <b>{html.escape(r['name'] or '—')}</b> · <code>{html.escape(r['phone'] or '—')}</code> · {d}")
    more = f"\n\n<i>Показано 20 з {total}.</i>" if total > 20 else ""
    text = f"🚫 <b>Заблоковані ({total})</b>\n<i>Натисніть, щоб розблокувати.</i>\n\n" + "\n".join(lines) + more

    def build(styled=True):
        m = types.InlineKeyboardMarkup(row_width=1)
        for r in rows:
            m.add(StyledButton(f"✅  Розблокувати · {_short(r['name'])}", style="success" if styled else None,
                               callback_data=f"adm:u:{r['user_id']}:bl"))
        m.add(types.InlineKeyboardButton("‹  Назад", callback_data="adm:home"))
        return m
    return text, build


def show_admin_menu(chat_id=None):
    text, markup = render_admin_menu()
    send(chat_id or ADMIN_ID, text, markup)


@bot.message_handler(commands=["menu", "admin"], func=lambda m: m.chat.id == ADMIN_ID)
def admin_menu_command(message):
    show_admin_menu(message.chat.id)


def _finish_prompt(call, text, markup=None):
    """Обновить сообщение-вопрос о блокировке (после выбора админа)."""
    try:
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id,
                              parse_mode="HTML", reply_markup=markup)
    except Exception as e:
        if "not modified" not in str(e):
            print(f"_finish_prompt: {e}")


def undo_markup(uid):
    def build(styled=True):
        m = types.InlineKeyboardMarkup()
        m.add(types.InlineKeyboardButton("↩️  Розблокувати", callback_data=f"pu:{uid}"))
        return m
    return build


@bot.callback_query_handler(func=lambda c: bool(c.data) and c.data.split(":")[0] in ("adm", "pb", "pk", "pu", "lead"))
def cb_admin(call):
    # Всё это — только для админа. Остальным не отвечаем ничего.
    if call.from_user.id != ADMIN_ID:
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass
        return

    parts = call.data.split(":")
    action = parts[0]
    toast = None
    try:
        if action == "pb":                       # из вопроса «заблокировать?»
            uid = int(parts[1])
            ok, _ = block_user(uid)
            name = (get_blocked(uid) or {}).get("name") or "клієнта"
            if ok:
                _finish_prompt(call, f"🚫 <b>{html.escape(name)}</b> заблоковано.", undo_markup(uid)(True))
                toast = "🚫 Заблоковано"
        elif action == "pk":                     # «не блокувати»
            _finish_prompt(call, "✅ Клієнта залишено без блокування.", None)
            toast = "Ок"
        elif action == "lead":                   # lead:done:<id>
            lead_id = parts[2] if len(parts) > 2 else ""
            db("UPDATE leads SET done=1 WHERE id=?", (lead_id,))
            _finish_prompt(call, f"{call.message.html_text}\n\n✅ <b>Опрацьовано</b>", None)
            toast = "✅ Опрацьовано"
        elif action == "pu":                     # «розблокувати» после случайной блокировки
            uid = int(parts[1])
            name = (get_blocked(uid) or {}).get("name") or "Клієнта"
            unblock_user(uid)
            _finish_prompt(call, f"✅ <b>{html.escape(name)}</b> розблоковано.", None)
            toast = "✅ Розблоковано"
        else:                                    # adm:*
            sub = parts[1] if len(parts) > 1 else "home"
            if sub == "home":
                text, markup = render_admin_menu()
                edit_screen(call, text, markup)
            elif sub == "recent":
                text, markup = render_recent()
                edit_screen(call, text, markup)
            elif sub == "blocked":
                text, markup = render_blocked()
                edit_screen(call, text, markup)
            elif sub == "leads":
                if send_pending_leads(call.message.chat.id) == 0:
                    toast = "📭 Нових заявок з сайту немає"
            elif sub == "req":
                if send_pending_requests(call.message.chat.id) == 0:
                    toast = "📭 Нових заявок немає"
            elif sub in ("b", "u"):
                uid, ctx = int(parts[2]), (parts[3] if len(parts) > 3 else "rc")
                if sub == "b":
                    ok, was_active = block_user(uid)
                    toast = "🚫 Заблоковано" if ok else "Неможливо заблокувати"
                else:
                    unblock_user(uid)
                    toast = "✅ Розблоковано"
                text, markup = render_blocked() if ctx == "bl" else render_recent()
                edit_screen(call, text, markup)
    except Exception as e:
        print(f"cb_admin error: {e}\n{traceback.format_exc()}")
        toast = "⚠️ Помилка, спробуйте ще раз"
    try:
        bot.answer_callback_query(call.id, toast)
    except Exception as e:
        print(f"answer_callback_query: {e}")


# ───────────────────────── Меню (inline) ─────────────────────────
@bot.callback_query_handler(func=lambda c: c.data == "menu:home")
def cb_home(call):
    bot.answer_callback_query(call.id)
    edit_screen(call, home_text(display_name(call.from_user)), home_markup)


@bot.callback_query_handler(func=lambda c: c.data == "menu:schedule")
def cb_schedule(call):
    bot.answer_callback_query(call.id)
    edit_screen(call, schedule_text(), schedule_markup)


@bot.callback_query_handler(func=lambda c: c.data == "req:start")
def cb_request(call):
    bot.answer_callback_query(call.id)
    begin_request(call.message.chat.id)


# Совместимость со старой нижней клавиатурой (только если человек не в чате)
@bot.message_handler(func=lambda m: m.text == "📅 Графік роботи" and not _is_in_active_chat(m))
def legacy_schedule(message):
    send(message.chat.id, schedule_text(), schedule_markup)


@bot.message_handler(func=lambda m: m.text == "✍️ Написати майстру" and not _is_in_active_chat(m))
def legacy_request(message):
    begin_request(message.chat.id)


# ───────────────────────── Заявка ─────────────────────────
def begin_request(chat_id):
    if chat_id == ADMIN_ID:
        send(chat_id, "👨‍💼 Ви адміністратор. Мастер-меню: /menu")
        return

    status = get_status(chat_id)
    if status == "chat_active":
        send(chat_id, "💬 <b>Чат вже відкрито</b>\nПросто пишіть — майстер на зв'язку.", chat_keyboard())
        return
    if status == "waiting_admin":
        send(chat_id, "📬 <b>Заявку вже прийнято</b>\nМайстер зв'яжеться з вами найближчим часом.",
             thanks_markup)
        return

    note = ""
    if not is_working_hours():
        note = "\n\n🌙 <i>Зараз неробочий час — майстер відповість, щойно відкриється.</i>"

    new_session(chat_id, "need_phone")
    send(
        chat_id,
        f"<b>Крок 1 з 2</b>  ▰▱\n\n"
        f"📱 Поділіться номером телефону — натисніть кнопку нижче "
        f"або напишіть номер повідомленням.{note}",
        phone_keyboard(),
    )


@bot.message_handler(func=lambda m: m.text == BTN_CANCEL and has_status("need_phone", "need_name")(m))
def cancel_request(message):
    drop_session(message.chat.id)
    send(message.chat.id, "❌ Заявку скасовано.", types.ReplyKeyboardRemove())
    show_home(message.chat.id, display_name(message.from_user), clear_kb=False)


def accept_phone(chat_id, phone):
    if not update_session(chat_id, phone=phone, status="need_name"):
        send(chat_id, "❌ Сесія застаріла. Почніть спочатку.", types.ReplyKeyboardRemove())
        show_home(chat_id, "друже", clear_kb=False)
        return
    send(
        chat_id,
        f"✅ Номер збережено: <code>{html.escape(str(phone))}</code>\n\n"
        f"<b>Крок 2 з 2</b>  ▰▰\n\n"
        f"👤 Як до вас звертатися? Напишіть ваше ім'я.",
        name_keyboard(),
    )


@bot.message_handler(content_types=["contact"], func=has_status("need_phone"))
def handle_contact(message):
    c = message.contact
    # Контакт должен быть именно самого человека, а не чужой из записной книжки
    if c.user_id is not None and message.from_user and c.user_id != message.from_user.id:
        send(message.chat.id, "⚠️ Будь ласка, поділіться <b>власним</b> номером — кнопкою нижче.",
             phone_keyboard())
        return
    phone = normalize_phone(c.phone_number) or str(c.phone_number)
    accept_phone(message.chat.id, phone)


@bot.message_handler(content_types=["text"], func=has_status("need_phone"))
def handle_typed_phone(message):
    if message.text.startswith("/"):
        return
    phone = normalize_phone(message.text)
    if not phone:
        send(message.chat.id,
             "📱 Не схоже на номер. Натисніть кнопку <b>«Поділитися номером»</b> "
             "або напишіть номер, наприклад <code>+380501234567</code>.",
             phone_keyboard())
        return
    accept_phone(message.chat.id, phone)


@bot.message_handler(content_types=["text"], func=has_status("need_name"))
def handle_name(message):
    if message.text.startswith("/"):
        return
    name = message.text.strip()[:100]
    if not name:
        send(message.chat.id, "👤 Напишіть, будь ласка, ваше ім'я.")
        return
    user_id = message.chat.id

    now = datetime.now(KYIV_TZ)
    session = update_session(user_id, name=name, status="waiting_admin", timestamp=now.isoformat())
    if not session:
        send(user_id, "❌ Сесія застаріла. Спробуйте ще раз.", types.ReplyKeyboardRemove())
        show_home(user_id, name, clear_kb=False)
        return
    phone = session.get("phone", "—")

    when = "найближчим часом" if is_working_hours(now) else "у робочий час"
    # убираем нижнюю клавиатуру вместе с благодарностью
    notify_admin_new_request(user_id)   # мастер должен узнать о заявке в первую очередь
    try:
        clear_reply_keyboard(user_id)
        send(
            user_id,
            f"🎉 <b>Дякуємо, {html.escape(name)}!</b>\n\n"
            f"Заявку прийнято. Майстер зв'яжеться з вами {when}.",
            thanks_markup,
            effect=FX_PARTY,
        )
    except Exception as e:
        print(f"thanks send error: {e}")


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

        problem = None
        with data_lock:
            memo_clear()
            session = get_session(user_id)
            if not session:
                problem = "❌ Заявку не знайдено."
            elif is_blocked(user_id):
                problem = "🚫 Цей клієнт заблокований. Розблокуйте його в мастер-меню (/menu)."
            else:
                status = session.get("status")
                other = find_active_user_for_admin()
                if status == "chat_active":
                    problem = "ℹ️ Чат вже відкрито."
                elif status == "closed":
                    problem = "ℹ️ Чат вже завершено."
                elif status != "waiting_admin":
                    problem = "ℹ️ Клієнт ще заповнює заявку або скасував її."
                elif other and other != user_id:
                    other_name = (get_session(other) or {}).get("name", "клієнтом")
                    problem = (f"⚠️ Спочатку завершіть поточний чат з {html.escape(other_name)} "
                               f"(кнопка «{BTN_CLOSE}»).")
                else:
                    # атомарно: сработает, только если заявка всё ещё ждёт мастера
                    res = db("UPDATE sessions SET status='chat_active', admin_id=?, last_activity=?, updated=? "
                             "WHERE user_id=? AND status='waiting_admin'",
                             (ADMIN_ID, time.time(), time.time(), user_id))
                    if not res.affected:
                        problem = "ℹ️ Заявку вже оброблено."
        if problem:
            bot.send_message(ADMIN_ID, problem, parse_mode="HTML")
            return

        name = session.get("name") or "клієнтом"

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
            close_session(user_id)
            bot.send_message(ADMIN_ID, f"⚠️ Не вдалося написати користувачу (можливо, він заблокував бота): {e}")
            return

        send(
            ADMIN_ID,
            f"💬 <b>Чат з {html.escape(name)} відкрито</b>\n"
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
@bot.message_handler(func=lambda m: m.text == BTN_CLOSE)
def close_chat(message):
    uid = message.chat.id

    if uid == ADMIN_ID:
        target = find_active_user_for_admin()
        if not target:
            bot.send_message(ADMIN_ID, "⚠️ Немає активних чатів.", reply_markup=types.ReplyKeyboardRemove())
            return
        name = (get_session(target) or {}).get("name") or "друже"
        if not close_session(target):
            bot.send_message(ADMIN_ID, "ℹ️ Чат вже завершено.", reply_markup=types.ReplyKeyboardRemove())
            return
        try:
            send(target, f"🛑 <b>Майстер завершив чат</b>\nДякуємо, що звернулися до {BRAND}!")
            show_home(target, name)
        except Exception as e:
            print(f"close notify user: {e}")
        bot.send_message(ADMIN_ID, "🛑 Чат завершено.", reply_markup=types.ReplyKeyboardRemove())
        ask_block(target, name)
        return

    session = get_session(uid)
    if not session or session.get("status") != "chat_active" or not close_session(uid):
        send(uid, "⚠️ Активний чат не знайдено.", types.ReplyKeyboardRemove())
        show_home(uid, display_name(message.from_user), clear_kb=False)
        return
    name = session.get("name") or display_name(message.from_user)
    admin_id = session.get("admin_id")
    if admin_id:
        try:
            bot.send_message(admin_id, f"🛑 {name} завершив(ла) чат.", reply_markup=types.ReplyKeyboardRemove())
        except Exception as e:
            print(f"close notify admin: {e}")
        ask_block(uid, name)
    send(uid, f"🛑 <b>Чат завершено</b>\nДякуємо, що звернулися до {BRAND}!")
    show_home(uid, display_name(message.from_user))


# ───────────────────────── Переписка ─────────────────────────
CHAT_CONTENT_TYPES = [
    "text", "photo", "video", "voice", "video_note",
    "audio", "document", "sticker", "animation", "location", "contact",
]
ALL_CONTENT_TYPES = CHAT_CONTENT_TYPES + ["poll", "dice", "venue", "game"]


@bot.message_handler(content_types=CHAT_CONTENT_TYPES, func=lambda m: _is_in_active_chat(m))
def handle_chat(message):
    uid = message.chat.id

    if uid == ADMIN_ID:
        target = find_active_user_for_admin()
        if target:
            touch(target)
            forward_media(message, target, "🛠 Майстер")
        else:
            bot.send_message(ADMIN_ID, "⚠️ Немає активних чатів.")
    else:
        session = get_session(uid) or {}
        admin_id = session.get("admin_id")
        if admin_id:
            touch(uid)
            forward_media(message, admin_id, f"👤 {html.escape(session.get('name', 'Користувач'))}")


@bot.message_handler(content_types=ALL_CONTENT_TYPES, func=lambda m: True)
def other_messages(message):
    chat_id = message.chat.id
    status = get_status(chat_id)

    if _is_in_active_chat(message):
        send(chat_id, "⚠️ Цей тип повідомлення не можна передати. Надішліть текст, фото, відео, голосове чи файл.")
    elif status == "need_phone":
        send(chat_id, "📱 Натисніть кнопку <b>«Поділитися номером»</b> нижче або напишіть номер.",
             phone_keyboard())
    elif status == "need_name":
        send(chat_id, "👤 Напишіть, будь ласка, ваше ім'я текстом.")
    elif status == "waiting_admin":
        send(chat_id, "📬 Вашу заявку прийнято — майстер зв'яжеться з вами найближчим часом.", thanks_markup)
    elif chat_id == ADMIN_ID:
        send(chat_id, "🛠 Мастер-меню: /menu")
    else:
        send(chat_id, "Оберіть дію:", home_markup)


# ───────────────────────── Веб-сервер ─────────────────────────
@app.route("/", methods=["GET"])
def index():
    return "Bot is running", 200


def _is_private_update(update):
    m = update.message or (update.callback_query.message if update.callback_query else None)
    return m is None or m.chat.type == "private"


@app.route("/api/lead", methods=["POST", "OPTIONS"])
def api_lead():
    """Приём заявок с сайта. Принимает JSON или обычную форму (name, phone, message/comment, device...)."""
    if request.method == "OPTIONS":
        return _cors(app.make_response(("", 204)))
    try:
        data = request.get_json(silent=True) or request.form.to_dict() or {}
        if not isinstance(data, dict):
            data = {}

        # ловушка для ботов: поле, которое люди не видят и не заполняют
        if _pick(data, "website", "url", "honeypot", "_gotcha"):
            return _lead_response({"ok": True})
        if _rate_limited(_client_ip()):
            return _lead_response({"ok": False, "error": "too_many_requests"}, 429)

        phone = normalize_phone(_pick(data, "phone", "tel", "telephone", "phone_number"))
        if not phone:
            return _lead_response({"ok": False, "error": "invalid_phone"}, 400)
        name = _pick(data, "name", "fullname", "client_name")[:100]
        # поля формы сайта: device (пристрій), problem (несправність), comment (коментар)
        parts = [_pick(data, "device", "model"),
                 _pick(data, "problem", "service", "type"),
                 _pick(data, "comment", "message", "text", "description", "issue")]
        details = " · ".join(p for p in parts if p)[:1000]

        # номер заблокированного клиента — принимаем «молча», мастеру не шлём
        if db("SELECT 1 AS x FROM blocked WHERE phone=?", (phone,)).rows:
            return _lead_response({"ok": True})
        # тот же номер за последние минуты — дубль нажатия кнопки
        if db("SELECT 1 AS x FROM leads WHERE phone=? AND ts > ?",
              (phone, time.time() - LEAD_DEDUP_SECONDS)).rows:
            return _lead_response({"ok": True})

        lead_id = uuid.uuid4().hex[:10]
        db("INSERT INTO leads(id,name,phone,details,created,ts,notified,done) VALUES(?,?,?,?,?,?,0,0)",
           (lead_id, name, phone, details, datetime.now(KYIV_TZ).isoformat(), time.time()))
        notify_admin_lead(lead_id)     # если не получилось — повторит sweeper, заявка не потеряется
        return _lead_response({"ok": True})
    except Exception as e:
        print(f"api_lead error: {e}\n{traceback.format_exc()}")
        return _lead_response({"ok": False, "error": "server_error"}, 500)


def _reject_if_blocked(update):
    """Заблокированный клиент не может ничего: ему отвечаем коротко, дальше апдейт не идёт."""
    cq, msg = update.callback_query, update.message
    sender = cq.from_user.id if cq else (msg.from_user.id if msg and msg.from_user else None)
    if sender is None or sender == ADMIN_ID or not is_blocked(sender):
        return False
    try:
        if cq:
            bot.answer_callback_query(cq.id, "🚫 Доступ до бота обмежено.", show_alert=True)
        else:
            bot.send_message(msg.chat.id, "🚫 Доступ до бота обмежено.", reply_markup=types.ReplyKeyboardRemove())
    except Exception as e:
        print(f"blocked reply error: {e}")
    return True


@app.route(WEBHOOK_PATH, methods=["POST"])
def webhook():
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        return "Forbidden", 403
    try:
        memo_clear()
        update = telebot.types.Update.de_json(request.get_data().decode("UTF-8"))
        kind = "callback_query" if update.callback_query else "message" if update.message else "other"
        print(f"update {update.update_id}: {kind}")
        if _is_private_update(update):
            if _reject_if_blocked(update):
                return "OK", 200
            bot.process_new_updates([update])
    except Exception as e:
        print(f"webhook error: {e}\n{traceback.format_exc()}")
    return "OK", 200  # всегда 200, иначе Telegram будет бесконечно повторять апдейт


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


def check_admin_reachable():
    try:
        bot.get_chat(ADMIN_ID)
        print("✅ Адмін доступний для сповіщень")
    except Exception as e:
        print(f"⚠️ Бот не може писати адміну ({e}). Відкрийте бота з акаунта адміна і натисніть /start; "
              f"перевірте ADMIN_ID.")


def setup_profile():
    """Меню команд и описание бота (то, что клиент видит ещё до /start)."""
    try:
        bot.set_my_commands([
            types.BotCommand("start", "Головне меню"),
            types.BotCommand("help", "Як це працює"),
        ])
        bot.set_my_commands([
            types.BotCommand("start", "Головне меню"),
            types.BotCommand("help", "Як це працює"),
            types.BotCommand("menu", "Мастер-меню"),
            types.BotCommand("requests", "Нові заявки"),
        ], scope=types.BotCommandScopeChat(ADMIN_ID))
        bot.set_my_short_description(f"{BRAND} — напишіть майстру прямо в Telegram")
        bot.set_my_description(
            f"{BRAND}: залиште заявку за хвилину — майстер зв'яжеться з вами в цьому чаті.\n\n"
            "Пн–Пт 10:00–18:00 · Сб 11:00–14:00 · Нд вихідний"
        )
    except Exception as e:
        print(f"Profile setup failed: {e}")


try:
    _ensure_schema()
    print("✅ DB: Turso" if USE_TURSO else f"⚠️ DB: локальний SQLite ({DB_FILE}) — на хостингу без диска дані зникнуть при деплої")
except Exception as e:
    print(f"❌ DB init failed (повторимо при першому запиті): {e}")

setup_webhook()
check_admin_reachable()
if os.getenv("SETUP_PROFILE", "1") == "1":
    setup_profile()

_sweeper = threading.Thread(target=sweeper_loop, daemon=True, name="chat-sweeper")
_sweeper.start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
