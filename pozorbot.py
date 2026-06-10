# bot.py
# pip install pyTelegramBotAPI

import sqlite3
import time
import uuid
import threading
from typing import Optional, Dict, Any

import telebot
from telebot import types
from telebot.types import LabeledPrice

# =========================
# CONFIG
# =========================
TOKEN = "8699445701:AAHQbBhtXyo58CPU7mffoJb0KbYD-81QjEc"
CHANNEL_ID = "https://t.me/popkamladenca1234"  # бот должен быть админом канала
ADMIN_IDS = {
    7956854610,
    222222222,
}

FREE_LIMIT = 2
WINDOW_SECONDS = 24 * 60 * 60
ENABLE_STARS = True
STAR_PRICE = 5  # 5 Stars = 1 extra submission

DB_FILE = "bot.db"

if not TOKEN or TOKEN == "PASTE_YOUR_BOT_TOKEN_HERE":
    raise RuntimeError("Впиши TOKEN в переменную TOKEN перед запуском.")

bot = telebot.TeleBot(TOKEN, parse_mode=None)

# =========================
# SQLITE
# =========================
conn = sqlite3.connect(DB_FILE, check_same_thread=False)
conn.row_factory = sqlite3.Row
cur = conn.cursor()
DB_LOCK = threading.Lock()


def table_columns(table_name: str) -> set[str]:
    cur.execute(f"PRAGMA table_info({table_name})")
    return {row["name"] for row in cur.fetchall()}


def ensure_column(table: str, column_name: str, column_sql: str):
    cols = table_columns(table)
    if column_name not in cols:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column_sql}")


with DB_LOCK:
    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS ads (
        ad_id TEXT PRIMARY KEY
    )
    """)

    # users migration
    ensure_column("users", "username", "username TEXT DEFAULT ''")
    ensure_column("users", "first_name", "first_name TEXT DEFAULT ''")
    ensure_column("users", "banned", "banned INTEGER DEFAULT 0")
    ensure_column("users", "free_used", "free_used INTEGER DEFAULT 0")
    ensure_column("users", "paid_unlocks", "paid_unlocks INTEGER DEFAULT 0")
    ensure_column("users", "free_reset_at", "free_reset_at REAL DEFAULT 0")
    ensure_column("users", "created_at", "created_at REAL DEFAULT 0")

    # ads migration
    ensure_column("ads", "user_id", "user_id INTEGER DEFAULT 0")
    ensure_column("ads", "photo", "photo TEXT DEFAULT ''")
    ensure_column("ads", "text", "text TEXT DEFAULT ''")
    ensure_column("ads", "status", "status TEXT DEFAULT 'draft'")
    ensure_column("ads", "created_at", "created_at REAL DEFAULT 0")
    ensure_column("ads", "updated_at", "updated_at REAL DEFAULT 0")

    conn.commit()

# =========================
# RUNTIME STATE
# =========================
state: Dict[int, Dict[str, Any]] = {}


# =========================
# HELPERS
# =========================
def now_ts() -> float:
    return time.time()


def is_admin(uid: int) -> bool:
    return uid in ADMIN_IDS


def short_text(text: str, limit: int = 900) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def get_user(uid: int) -> sqlite3.Row:
    with DB_LOCK:
        cur.execute("SELECT * FROM users WHERE id=?", (uid,))
        row = cur.fetchone()
        if row is None:
            cur.execute(
                "INSERT INTO users (id, created_at) VALUES (?, ?)",
                (uid, now_ts())
            )
            conn.commit()
            cur.execute("SELECT * FROM users WHERE id=?", (uid,))
            row = cur.fetchone()
        return row


def get_or_create_user(tg_user: types.User) -> sqlite3.Row:
    with DB_LOCK:
        cur.execute("SELECT * FROM users WHERE id=?", (tg_user.id,))
        row = cur.fetchone()

        if row is None:
            cur.execute(
                "INSERT INTO users (id, username, first_name, created_at) VALUES (?, ?, ?, ?)",
                (tg_user.id, tg_user.username or "", tg_user.first_name or "", now_ts())
            )
            conn.commit()
        else:
            cur.execute(
                "UPDATE users SET username=?, first_name=? WHERE id=?",
                (tg_user.username or "", tg_user.first_name or "", tg_user.id)
            )
            conn.commit()

        cur.execute("SELECT * FROM users WHERE id=?", (tg_user.id,))
        return cur.fetchone()


def update_user(uid: int, **fields):
    if not fields:
        return
    with DB_LOCK:
        keys = list(fields.keys())
        values = list(fields.values())
        set_clause = ", ".join([f"{k}=?" for k in keys])
        values.append(uid)
        cur.execute(f"UPDATE users SET {set_clause} WHERE id=?", tuple(values))
        conn.commit()


def get_ad(ad_id: str) -> Optional[sqlite3.Row]:
    with DB_LOCK:
        cur.execute("SELECT * FROM ads WHERE ad_id=?", (ad_id,))
        return cur.fetchone()


def upsert_ad(ad_id: str, user_id: int, photo: str, text: str, status: str):
    with DB_LOCK:
        cur.execute("""
            INSERT INTO ads (ad_id, user_id, photo, text, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ad_id) DO UPDATE SET
                user_id=excluded.user_id,
                photo=excluded.photo,
                text=excluded.text,
                status=excluded.status,
                updated_at=excluded.updated_at
        """, (ad_id, user_id, photo, text, status, now_ts(), now_ts()))
        conn.commit()


def set_ad_status(ad_id: str, from_status: str, to_status: str) -> bool:
    with DB_LOCK:
        cur.execute(
            "UPDATE ads SET status=?, updated_at=? WHERE ad_id=? AND status=?",
            (to_status, now_ts(), ad_id, from_status)
        )
        conn.commit()
        return cur.rowcount > 0


def delete_ad(ad_id: str):
    with DB_LOCK:
        cur.execute("DELETE FROM ads WHERE ad_id=?", (ad_id,))
        conn.commit()


def refresh_free_window(uid: int):
    """
    Каждые 24 часа обнуляет free_used.
    """
    row = get_user(uid)
    last_reset = float(row["free_reset_at"] or 0)
    now = now_ts()

    if last_reset == 0 or (now - last_reset) >= WINDOW_SECONDS:
        update_user(uid, free_used=0, free_reset_at=now)


def consume_submission_slot(uid: int) -> bool:
    """
    True  -> слот найден и списан
    False -> слотов нет
    """
    refresh_free_window(uid)
    row = get_user(uid)

    if row["free_used"] < FREE_LIMIT:
        update_user(uid, free_used=row["free_used"] + 1)
        return True

    if row["paid_unlocks"] > 0:
        update_user(uid, paid_unlocks=row["paid_unlocks"] - 1)
        return True

    return False


# =========================
# KEYBOARDS
# =========================
def start_kb():
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("Написать объявление", callback_data="user:new_ad"))
    return kb


def preview_kb(ad_id: str):
    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton("Отправить", callback_data=f"user:send:{ad_id}"),
        types.InlineKeyboardButton("Изменить", callback_data=f"user:edit:{ad_id}")
    )
    kb.row(types.InlineKeyboardButton("Отмена", callback_data=f"user:cancel:{ad_id}"))
    return kb


def admin_kb():
    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton("Список", callback_data="adm:list"),
        types.InlineKeyboardButton("Бан", callback_data="adm:ban")
    )
    kb.row(
        types.InlineKeyboardButton("Разбан", callback_data="adm:unban"),
        types.InlineKeyboardButton("Отправка всем", callback_data="adm:broadcast")
    )
    return kb


def broadcast_choice_kb():
    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton("Текст", callback_data="adm:broadcast:text"),
        types.InlineKeyboardButton("Фото", callback_data="adm:broadcast:photo")
    )
    return kb


def moderation_kb(ad_id: str):
    kb = types.InlineKeyboardMarkup()
    kb.row(
        types.InlineKeyboardButton("Отправить на канал", callback_data=f"mod:approve:{ad_id}"),
        types.InlineKeyboardButton("Отмена", callback_data=f"mod:reject:{ad_id}")
    )
    return kb


# =========================
# FLOW HELPERS
# =========================
def start_new_ad(uid: int):
    state[uid] = {"mode": "await_photo"}
    bot.send_message(
        uid,
        "Отправь фото объявления.",
        reply_markup=types.ReplyKeyboardRemove()
    )


def show_admin_panel(uid: int):
    bot.send_message(uid, "Админ-панель активна.", reply_markup=admin_kb())


def list_text() -> str:
    with DB_LOCK:
        cur.execute("SELECT COUNT(*) AS c FROM users")
        users_count = cur.fetchone()["c"]

        cur.execute("SELECT COUNT(*) AS c FROM users WHERE banned=1")
        banned_count = cur.fetchone()["c"]

        cur.execute("SELECT COUNT(*) AS c FROM ads")
        ads_count = cur.fetchone()["c"]

        cur.execute("SELECT COUNT(*) AS c FROM ads WHERE status='pending'")
        pending_count = cur.fetchone()["c"]

        cur.execute("SELECT COUNT(*) AS c FROM ads WHERE status='approved'")
        approved_count = cur.fetchone()["c"]

        cur.execute("SELECT COUNT(*) AS c FROM ads WHERE status='rejected'")
        rejected_count = cur.fetchone()["c"]

        lines = [
            f"Пользователей: {users_count}",
            f"Забанено: {banned_count}",
            f"Объявлений всего: {ads_count}",
            f"На модерации: {pending_count}",
            f"Одобрено: {approved_count}",
            f"Отклонено: {rejected_count}",
            "",
            "Последние пользователи:"
        ]

        cur.execute("SELECT id, banned, free_used, paid_unlocks, free_reset_at FROM users ORDER BY created_at DESC LIMIT 25")
        for r in cur.fetchall():
            status = "BAN" if r["banned"] else "OK"
            lines.append(
                f"{r['id']} | {status} | free={r['free_used']} | paid={r['paid_unlocks']}"
            )

        return "\n".join(lines)


def send_to_admins(ad: sqlite3.Row):
    caption = short_text(ad["text"], 900)
    for admin_id in ADMIN_IDS:
        try:
            bot.send_photo(
                admin_id,
                ad["photo"],
                caption=caption,
                reply_markup=moderation_kb(ad["ad_id"])
            )
            if len(ad["text"]) > 900:
                bot.send_message(admin_id, ad["text"])
        except Exception:
            pass


def publish_to_channel(ad: sqlite3.Row):
    if len(ad["text"]) <= 1024:
        bot.send_photo(CHANNEL_ID, ad["photo"], caption=ad["text"])
    else:
        bot.send_photo(CHANNEL_ID, ad["photo"], caption=short_text(ad["text"], 1000))
        bot.send_message(CHANNEL_ID, ad["text"])


def try_submit_ad(uid: int, ad_id: str):
    ad = get_ad(ad_id)
    if not ad:
        bot.send_message(uid, "Черновик не найден.")
        return

    if ad["user_id"] != uid:
        bot.send_message(uid, "Это не твой черновик.")
        return

    if ad["status"] not in ("draft", "ready"):
        bot.send_message(uid, "Это объявление уже отправлено или обработано.")
        return

    user_row = get_user(uid)
    if user_row["banned"]:
        bot.send_message(uid, "Тебе закрыт доступ к боту.")
        return

    # сначала проверяем, есть ли бесплатный/платный слот
    refresh_free_window(uid)
    user_row = get_user(uid)

    has_free = user_row["free_used"] < FREE_LIMIT
    has_paid = user_row["paid_unlocks"] > 0

    if not has_free and not has_paid:
        if ENABLE_STARS:
            state[uid] = {"mode": "await_payment", "ad_id": ad_id}
            bot.send_invoice(
                chat_id=uid,
                title="Дополнительная отправка объявления",
                description="1 дополнительная отправка объявления за 5 Telegram Stars",
                invoice_payload=f"unlock:{uid}:{ad_id}",
                provider_token="",
                currency="XTR",
                prices=[LabeledPrice(label="1 отправка", amount=STAR_PRICE)]
            )
            bot.send_message(uid, "Бесплатный лимит исчерпан. Оплати 5 Stars, чтобы отправить ещё одно объявление.")
            return

        bot.send_message(uid, "Бесплатный лимит исчерпан.")
        return

    # списываем слот
    if has_free:
        update_user(uid, free_used=user_row["free_used"] + 1)
    else:
        update_user(uid, paid_unlocks=user_row["paid_unlocks"] - 1)

    if not set_ad_status(ad_id, "ready", "pending") and not set_ad_status(ad_id, "draft", "pending"):
        bot.send_message(uid, "Не удалось поставить объявление на модерацию.")
        return

    bot.send_message(uid, "Отлично, проверяется модератором.", reply_markup=start_kb())

    ad = get_ad(ad_id)
    if ad:
        send_to_admins(ad)


def send_broadcast_text(text: str):
    ok = 0
    fail = 0
    with DB_LOCK:
        cur.execute("SELECT id FROM users WHERE banned=0")
        rows = cur.fetchall()

    for r in rows:
        try:
            bot.send_message(int(r["id"]), text)
            ok += 1
        except Exception:
            fail += 1
    return ok, fail


def send_broadcast_photo(photo: str, caption: str):
    ok = 0
    fail = 0
    with DB_LOCK:
        cur.execute("SELECT id FROM users WHERE banned=0")
        rows = cur.fetchall()

    for r in rows:
        try:
            if caption:
                bot.send_photo(int(r["id"]), photo, caption=caption)
            else:
                bot.send_photo(int(r["id"]), photo)
            ok += 1
        except Exception:
            fail += 1
    return ok, fail


# =========================
# COMMANDS
# =========================
@bot.message_handler(commands=["start"])
def cmd_start(message):
    row = get_or_create_user(message.from_user)
    if row["banned"]:
        bot.send_message(message.chat.id, "Тебе закрыт доступ к боту.")
        return

    bot.send_message(
        message.chat.id,
        "Приветствую, отправь объявление.",
        reply_markup=start_kb()
    )


@bot.message_handler(commands=["admin"])
def cmd_admin(message):
    get_or_create_user(message.from_user)
    if not is_admin(message.from_user.id):
        return
    show_admin_panel(message.from_user.id)


@bot.message_handler(func=lambda m: isinstance(m.text, str) and m.text.strip() == "/ admin")
def weird_admin_cmd(message):
    get_or_create_user(message.from_user)
    if not is_admin(message.from_user.id):
        return
    show_admin_panel(message.from_user.id)


# =========================
# CALLBACKS
# =========================
@bot.callback_query_handler(func=lambda call: True)
def on_callback(call):
    uid = call.from_user.id
    data = call.data or ""

    # ---------- USER ----------
    if data == "user:new_ad":
        row = get_user(uid)
        if row["banned"]:
            bot.answer_callback_query(call.id, "Доступ закрыт")
            return
        start_new_ad(uid)
        bot.answer_callback_query(call.id)
        return

    if data.startswith("user:send:"):
        ad_id = data.split(":", 2)[2]
        bot.answer_callback_query(call.id)
        try_submit_ad(uid, ad_id)
        return

    if data.startswith("user:edit:"):
        ad_id = data.split(":", 2)[2]
        ad = get_ad(ad_id)
        if ad and ad["user_id"] == uid:
            delete_ad(ad_id)
        state[uid] = {"mode": "await_photo"}
        bot.answer_callback_query(call.id)
        bot.send_message(uid, "Ок, отправь новое фото объявления.")
        return

    if data.startswith("user:cancel:"):
        ad_id = data.split(":", 2)[2]
        ad = get_ad(ad_id)
        if ad and ad["user_id"] == uid:
            delete_ad(ad_id)
        state.pop(uid, None)
        bot.answer_callback_query(call.id)
        bot.send_message(uid, "Отменено.", reply_markup=start_kb())
        return

    # ---------- ADMIN PANEL ----------
    if data == "adm:list":
        if not is_admin(uid):
            bot.answer_callback_query(call.id, "Нет доступа")
            return
        bot.answer_callback_query(call.id)
        bot.send_message(uid, list_text(), reply_markup=admin_kb())
        return

    if data == "adm:ban":
        if not is_admin(uid):
            bot.answer_callback_query(call.id, "Нет доступа")
            return
        state[uid] = {"mode": "admin_ban_wait"}
        bot.answer_callback_query(call.id)
        bot.send_message(uid, "Отправь Telegram ID пользователя для бана.")
        return

    if data == "adm:unban":
        if not is_admin(uid):
            bot.answer_callback_query(call.id, "Нет доступа")
            return
        state[uid] = {"mode": "admin_unban_wait"}
        bot.answer_callback_query(call.id)
        bot.send_message(uid, "Отправь Telegram ID пользователя для разбана.")
        return

    if data == "adm:broadcast":
        if not is_admin(uid):
            bot.answer_callback_query(call.id, "Нет доступа")
            return
        bot.answer_callback_query(call.id)
        bot.send_message(uid, "Что отправляем всем?", reply_markup=broadcast_choice_kb())
        return

    if data == "adm:broadcast:text":
        if not is_admin(uid):
            bot.answer_callback_query(call.id, "Нет доступа")
            return
        state[uid] = {"mode": "admin_broadcast_text"}
        bot.answer_callback_query(call.id)
        bot.send_message(uid, "Отправь текст рассылки.")
        return

    if data == "adm:broadcast:photo":
        if not is_admin(uid):
            bot.answer_callback_query(call.id, "Нет доступа")
            return
        state[uid] = {"mode": "admin_broadcast_photo"}
        bot.answer_callback_query(call.id)
        bot.send_message(uid, "Отправь фото рассылки. Подпись к фото тоже можно.")
        return

    # ---------- MODERATION ----------
    if data.startswith("mod:approve:"):
        if not is_admin(uid):
            bot.answer_callback_query(call.id, "Нет доступа")
            return

        ad_id = data.split(":", 2)[2]
        ad = get_ad(ad_id)
        if not ad:
            bot.answer_callback_query(call.id, "Объявление не найдено")
            return

        if ad["status"] != "pending":
            bot.answer_callback_query(call.id, "Уже обработано")
            return

        with DB_LOCK:
            cur.execute(
                "UPDATE ads SET status='approved', updated_at=? WHERE ad_id=? AND status='pending'",
                (now_ts(), ad_id)
            )
            conn.commit()

        try:
            publish_to_channel(ad)
        except Exception as e:
            bot.answer_callback_query(call.id, f"Ошибка публикации: {e}")
            return

        try:
            bot.send_message(ad["user_id"], "Твоё объявление опубликовано.")
        except Exception:
            pass

        try:
            bot.edit_message_caption(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                caption="✅ Одобрено и отправлено в канал.",
                reply_markup=None
            )
        except Exception:
            pass

        bot.answer_callback_query(call.id, "Отправлено на канал")
        return

    if data.startswith("mod:reject:"):
        if not is_admin(uid):
            bot.answer_callback_query(call.id, "Нет доступа")
            return

        ad_id = data.split(":", 2)[2]
        ad = get_ad(ad_id)
        if not ad:
            bot.answer_callback_query(call.id, "Объявление не найдено")
            return

        if ad["status"] != "pending":
            bot.answer_callback_query(call.id, "Уже обработано")
            return

        with DB_LOCK:
            cur.execute(
                "UPDATE ads SET status='rejected', updated_at=? WHERE ad_id=? AND status='pending'",
                (now_ts(), ad_id)
            )
            conn.commit()

        try:
            bot.send_message(ad["user_id"], "Твоё объявление отклонено модератором.")
        except Exception:
            pass

        try:
            bot.edit_message_caption(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                caption="❌ Отклонено модератором.",
                reply_markup=None
            )
        except Exception:
            pass

        bot.answer_callback_query(call.id, "Отклонено")
        return

    bot.answer_callback_query(call.id)


# =========================
# PHOTO
# =========================
@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    uid = message.from_user.id
    row = get_or_create_user(message.from_user)
    if row["banned"]:
        return

    mode = state.get(uid, {}).get("mode")

    # admin broadcast photo
    if is_admin(uid) and mode == "admin_broadcast_photo":
        photo_id = message.photo[-1].file_id
        caption = message.caption or ""
        ok, fail = send_broadcast_photo(photo_id, caption)
        state.pop(uid, None)
        bot.send_message(uid, f"Рассылка завершена.\nУспешно: {ok}\nОшибки: {fail}", reply_markup=admin_kb())
        return

    # user flow
    if mode != "await_photo":
        return

    file_id = message.photo[-1].file_id
    draft_id = state.get(uid, {}).get("draft_id") or uuid.uuid4().hex[:10]

    state[uid] = {
        "mode": "await_text",
        "draft_id": draft_id,
        "photo": file_id
    }

    upsert_ad(draft_id, uid, file_id, "", "draft")
    bot.send_message(uid, "Фото принято. Теперь отправь текст объявления.")


# =========================
# TEXT
# =========================
@bot.message_handler(content_types=["text"])
def handle_text(message):
    uid = message.from_user.id
    txt = (message.text or "").strip()

    row = get_or_create_user(message.from_user)
    if row["banned"]:
        return

    mode = state.get(uid, {}).get("mode")

    # admin first
    if is_admin(uid):
        if mode == "admin_ban_wait":
            if not txt.isdigit():
                bot.send_message(uid, "Нужен числовой Telegram ID.")
                return
            target = int(txt)
            update_user(target, banned=1)
            state.pop(uid, None)
            bot.send_message(uid, f"Пользователь {target} забанен.", reply_markup=admin_kb())
            return

        if mode == "admin_unban_wait":
            if not txt.isdigit():
                bot.send_message(uid, "Нужен числовой Telegram ID.")
                return
            target = int(txt)
            update_user(target, banned=0)
            state.pop(uid, None)
            bot.send_message(uid, f"Пользователь {target} разбанен.", reply_markup=admin_kb())
            return

        if mode == "admin_broadcast_text":
            ok, fail = send_broadcast_text(txt)
            state.pop(uid, None)
            bot.send_message(uid, f"Рассылка завершена.\nУспешно: {ok}\nОшибки: {fail}", reply_markup=admin_kb())
            return

    # user button text
    if txt == "Написать объявление":
        start_new_ad(uid)
        return

    if mode == "await_text":
        ad_id = state[uid]["draft_id"]
        photo = state[uid]["photo"]

        upsert_ad(ad_id, uid, photo, txt, "ready")
        state[uid] = {"mode": "preview", "draft_id": ad_id}

        try:
            bot.send_photo(
                uid,
                photo,
                caption=short_text(txt, 900),
                reply_markup=preview_kb(ad_id)
            )
        except Exception:
            bot.send_message(uid, txt, reply_markup=preview_kb(ad_id))
        return


# =========================
# PAYMENTS
# =========================
@bot.pre_checkout_query_handler(func=lambda query: True)
def pre_checkout(pre_checkout_query):
    bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)


@bot.message_handler(content_types=["successful_payment"])
def successful_payment(message):
    uid = message.from_user.id
    row = get_or_create_user(message.from_user)

    update_user(uid, paid_unlocks=row["paid_unlocks"] + 1)

    current = state.get(uid, {})
    if current.get("mode") == "await_payment" and current.get("ad_id"):
        ad_id = current["ad_id"]
        state.pop(uid, None)
        bot.send_message(uid, "Оплата прошла. Продолжаю отправку объявления...")
        try_submit_ad(uid, ad_id)
        return

    bot.send_message(uid, "Оплата прошла. Добавлен 1 дополнительный слот на отправку.")


# =========================
# RUN
# =========================
if __name__ == "__main__":
    print("Bot started...")
    bot.infinity_polling(skip_pending=True)