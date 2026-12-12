import os
import json
import html
import hashlib
import threading
from datetime import datetime, timedelta
import pytz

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

ADMIN_ID = int(ADMIN_ID)
WEBHOOK_URL = WEBHOOK_URL.rstrip("/")

BRAND = "ТОП СЕРВІС"
BANNER_PATH = os.getenv("BANNER_PATH", "banner.png")
BANNER_FILE_ID = None  # кэш file_id после первой отправки баннера

_digest = hashlib.sha256(BOT_TOKEN.encode()).hexdigest()
WEBHOOK_PATH = f"/wh_{_digest[:32]}"
WEBHOOK_SECRET = _digest[32:64]

KYIV_TZ = pytz.timezone("Europe/Kiev")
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

DATA_FILE = "chat_sessions.json"
data_lock = threading.RLock()

waiting_for_phone = {}
waiting_for_name = {}

inactivity_timers = {}
timers_lock = threading.Lock()


# ───────────────────────── Хранилище ─────────────────────────
def load_chats():
    with data_lock:
        if os.path.exists(DATA_FILE):
            try:
                with open(DATA_FILE, "r", encoding="utf-8") as f:
                    return {int(k): v for k, v in json.load(f).items()}
            except Exception as e:
                print(f"Error loading chats: {e}")
        return {}


def save_chats(data):
    with data_lock:
        try:
            tmp = DATA_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, DATA_FILE)
        except Exception as e:
            print(f"Error saving chats: {e}")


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
    with data_lock:
        chats = get_active_chats()
        session = chats.get(user_id)
        if not session or session.get("status") != "chat_active":
            return
        admin_id = session.get("admin_id")
        session["status"] = "closed"
        save_chats(chats)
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

    with data_lock:
        chats = get_active_chats()
        if user_id not in chats:
            waiting_for_name.pop(user_id, None)
            send(user_id, "❌ Сесія застаріла. Спробуйте ще раз.")
            show_home(user_id, name)
            return
        chats[user_id]["name"] = name
        chats[user_id]["status"] = "waiting_admin"
        chats[user_id]["timestamp"] = datetime.now(KYIV_TZ).isoformat()
        save_chats(chats)
        phone = chats[user_id]["phone"]
    waiting_for_name.pop(user_id, None)

    when = "найближчим часом" if is_working_hours() else "у робочий час"
    send(
        user_id,
        f"🎉 <b>Дякуємо, {html.escape(name)}!</b>\n\n"
        f"Заявку прийнято. Майстер зв'яжеться з вами {when}.",
        thanks_markup,
        effect=FX_PARTY,
    )

    now = datetime.now(KYIV_TZ)
    off = "\n🌙 <i>Подано поза робочим часом</i>" if not is_working_hours(now) else ""
    admin_text = (
        f"📬 <b>Нова заявка</b>{off}\n\n"
        f"<blockquote>👤 <b>{html.escape(name)}</b>\n"
        f"📱 <code>{html.escape(str(phone))}</code>\n"
        f"🆔 <a href=\"tg://user?id={user_id}\">{user_id}</a></blockquote>\n"
        f"🕒 {now.strftime('%d.%m  %H:%M')}"
    )
    try:
        send(ADMIN_ID, admin_text, request_markup(user_id))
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

        with data_lock:
            chats = get_active_chats()
            session = chats.get(user_id)
            if not session:
                bot.send_message(ADMIN_ID, "❌ Заявку не знайдено (можливо, файл сесій був скинутий).")
                return
            status = session.get("status")
            if status == "chat_active":
                bot.send_message(ADMIN_ID, "ℹ️ Чат вже відкрито.")
                return
            if status == "closed":
                bot.send_message(ADMIN_ID, "ℹ️ Чат вже завершено.")
                return
            session["status"] = "chat_active"
            session["admin_id"] = ADMIN_ID
            save_chats(chats)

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
                chats = get_active_chats()
                if user_id in chats:
                    chats[user_id]["status"] = "closed"
                    save_chats(chats)
            cancel_inactivity_timer(user_id)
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

    with data_lock:
        chats = get_active_chats()

        if uid == ADMIN_ID:
            target = find_active_user_for_admin()
            if not target:
                bot.send_message(ADMIN_ID, "⚠️ Немає активних чатів.", reply_markup=types.ReplyKeyboardRemove())
                return
            cancel_inactivity_timer(target)
            chats[target]["status"] = "closed"
            save_chats(chats)
            target_name = chats[target].get("name", "друже")
        else:
            session = chats.get(uid)
            if not session or session.get("status") != "chat_active":
                send(uid, "⚠️ Активний чат не знайдено.")
                show_home(uid, message.from_user.first_name or "друже")
                return
            cancel_inactivity_timer(uid)
            admin_id = session.get("admin_id")
            session["status"] = "closed"
            save_chats(chats)

    if uid == ADMIN_ID:
        try:
            send(target, f"🛑 <b>Майстер завершив чат</b>\nДякуємо, що звернулися до {BRAND}!")
            show_home(target, target_name)
        except Exception as e:
            print(f"close notify user: {e}")
        bot.send_message(ADMIN_ID, "🛑 Чат завершено.", reply_markup=types.ReplyKeyboardRemove())
    else:
        if admin_id:
            try:
                bot.send_message(admin_id, "🛑 Користувач завершив чат.", reply_markup=types.ReplyKeyboardRemove())
            except Exception as e:
                print(f"close notify admin: {e}")
        send(uid, f"🛑 <b>Чат завершено</b>\nДякуємо, що звернулися до {BRAND}!")
        show_home(uid, message.from_user.first_name or "друже")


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
        bot.process_new_updates([update])
    except Exception as e:
        print(f"webhook error: {e}")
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
        ])
        bot.set_my_short_description(f"{BRAND} — напишіть майстру прямо в Telegram")
        bot.set_my_description(
            f"{BRAND}: залиште заявку за хвилину — майстер зв'яжеться з вами в цьому чаті.\n\n"
            "Пн–Пт 10:00–18:00 · Сб 11:00–14:00 · Нд вихідний"
        )
    except Exception as e:
        print(f"Profile setup failed: {e}")


setup_webhook()
if os.getenv("SETUP_PROFILE", "1") == "1":
    setup_profile()
