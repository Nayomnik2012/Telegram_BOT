"""
Telegram-бот дома ул. Керченская 11.

Переменные окружения (Render -> Environment):
    BOT_TOKEN   - токен от @BotFather                                   (обязательно)
    ADMIN_IDS   - Telegram ID администратора(ов) через запятую.
                  Им приходят и закрепляются резервные копии базы          (обязательно)
    CHANNEL_ID  - ID канала «Канал новостей дома ул. Керченская 11»,
                  вида -100xxxxxxxxxx. Бот должен быть админом канала      (обязательно)
    DB_PATH     - путь к файлу базы, например /data/house.db             (необязательно)
    PHONE_ZHEK  - номер ЖЭК 902                                          (необязательно)

Команда админа (в личке с ботом): /post_menu — публикует в канале пост с кнопкой
«Открыть бота». Для этого у бота в канале должно быть право публиковать сообщения.
"""

import asyncio
import csv
import html
import io
import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                      ReplyKeyboardMarkup, Update)
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import Conflict, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("house_bot")

# ───────────────────────── Настройки ─────────────────────────

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}
CHANNEL_ID = int(os.environ["CHANNEL_ID"])
DB_PATH = os.environ.get("DB_PATH") or ("/data/house.db" if Path("/data").is_dir() else "house.db")

TZ = ZoneInfo("Europe/Kyiv")
POLL_HOURS = (4, 8, 13, 18, 22)  # опрос API 1551 по Киеву
API_URL = "https://data.1551.gov.ua/api/data/file/{year}/{month}"
STREET = "вул. Керченська"
HOUSE = "11"

SHEET_ID = "1HQO7OxGDE35AfrdlGAhTP9j--kqPRQn6HbqNG7kxLwQ"
SHEET_GID = "0"
SHEET_CELL = "R26"

PHONES = {
    "❄️ Мастер по кондиционерам": ("+380968243742", "Олександр"),
    "🚨 Аварийная служба": ("+380442909050", "Аварийная служба"),
    "🏢 ЖЭК 902": (os.environ.get("PHONE_ZHEK", "").strip(), "ЖЭК 902"),
}

KEEPALIVE_URL = os.environ.get("KEEPALIVE_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")
KEEPALIVE_INTERVAL = 300
BACKUP_PREFIX = "house-backup-"

BTN_REQUESTS = "📝 Показать все заявки по дому"
BTN_MONEY = "💵 Остаток денег на нужды дома"
BTN_PHONES = "📞 Телефоны"
BTN_BACK = "⬅️ Назад"

MAIN_KB = ReplyKeyboardMarkup(
    [[KeyboardButton(BTN_REQUESTS)], [KeyboardButton(BTN_MONEY)], [KeyboardButton(BTN_PHONES)]],
    resize_keyboard=True, is_persistent=True,
)
PHONES_KB = ReplyKeyboardMarkup(
    [[KeyboardButton(b)] for b in PHONES] + [[KeyboardButton(BTN_BACK)]], resize_keyboard=True
)

HTML = ParseMode.HTML
esc = html.escape

# ───────────────────────── База данных ─────────────────────────

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row


def ensure_schema() -> None:
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS requests (
            id            INTEGER PRIMARY KEY,  -- Id из API 1551
            received_date TEXT,                 -- Дата подачи заявки (YYYY-MM-DD)
            content       TEXT,                 -- Тип обращения
            street        TEXT,                 -- Улица
            house         TEXT,                 -- Номер дома
            status        TEXT,                 -- Статус обращения
            organization  TEXT,                 -- Служба исполнения
            result        TEXT                  -- Результат исполнения
        );
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        """
    )
    db.commit()


ensure_schema()
FIELDS = ("received_date", "content", "street", "house", "status", "organization", "result")


def db_is_empty() -> bool:
    return db.execute("SELECT 1 FROM requests LIMIT 1").fetchone() is None


def save_requests(rows: list[dict]) -> int:
    """Добавляет новые заявки и обновляет изменившиеся. Возвращает число изменений."""
    changed = 0
    for r in rows:
        old = db.execute("SELECT * FROM requests WHERE id=?", (r["id"],)).fetchone()
        if old and all(old[f] == r[f] for f in FIELDS):
            continue
        db.execute(
            "INSERT INTO requests (id, received_date, content, street, house, status, organization, result) "
            "VALUES (:id, :received_date, :content, :street, :house, :status, :organization, :result) "
            "ON CONFLICT(id) DO UPDATE SET received_date=excluded.received_date, content=excluded.content, "
            "street=excluded.street, house=excluded.house, status=excluded.status, "
            "organization=excluded.organization, result=excluded.result",
            r,
        )
        changed += 1
    db.commit()
    return changed


def get_setting(key: str) -> str:
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else ""


def set_setting(key: str, value: str) -> None:
    db.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    db.commit()


# ───────────────────────── API 1551 ─────────────────────────


def _http_get(url: str, timeout: int) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": "house-bot"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def fetch_1551() -> list[dict] | None:
    """Заявки по дому за текущий год и месяц. None — API не ответил."""
    now = datetime.now(TZ)
    url = API_URL.format(year=now.year, month=now.month)
    try:
        status, body = _http_get(url, timeout=180)
        data = json.loads(body)
    except Exception as e:
        log.warning("1551: %s -> %s", url, e)
        return None
    if status != 200 or not isinstance(data, list):
        log.warning("1551: %s -> неожиданный ответ (HTTP %s)", url, status)
        return None

    rows = []
    for item in data:
        if (item.get("addressThoroughfare") or "").strip() != STREET:
            continue
        if (item.get("addressLocatorDesignator") or "").strip() != HOUSE:
            continue
        rows.append({
            "id": int(item["Id"]),
            "received_date": (item.get("receivedDateTime") or "")[:10],
            "content": item.get("content") or "",
            "street": item.get("addressThoroughfare") or "",
            "house": item.get("addressLocatorDesignator") or "",
            "status": item.get("status") or "",
            "organization": item.get("organizationName") or "",
            "result": item.get("result") or "",
        })
    log.info("1551: %s -> всего %d, по дому %d", url, len(data), len(rows))
    return rows


async def poll_1551(bot) -> None:
    rows = await asyncio.to_thread(fetch_1551)
    if rows is None:
        return
    if save_requests(rows):
        await backup_to_admins(bot)


def next_poll(now: datetime) -> datetime:
    for h in POLL_HOURS:
        slot = now.replace(hour=h, minute=0, second=0, microsecond=0)
        if slot > now:
            return slot
    return (now + timedelta(days=1)).replace(hour=POLL_HOURS[0], minute=0, second=0, microsecond=0)


async def poll_loop(bot) -> None:
    if db_is_empty():  # первый запуск без копии — сразу заполняем базу
        await poll_1551(bot)
    while True:
        now = datetime.now(TZ)
        await asyncio.sleep(max(1.0, (next_poll(now) - now).total_seconds()))
        try:
            await poll_1551(bot)
        except Exception:
            log.exception("1551: ошибка опроса")


# ───────────────────────── Google-таблица ─────────────────────────


def fetch_money_left() -> str | None:
    url = (f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export"
           f"?format=csv&gid={SHEET_GID}&range={SHEET_CELL}")
    try:
        status, body = _http_get(url, timeout=20)
        text = body.decode("utf-8-sig")
    except Exception as e:
        log.warning("Google Sheets: %s", e)
        return None
    if status != 200 or text.lstrip().startswith("<"):
        return None
    first = next(csv.reader(io.StringIO(text)), [])
    return first[0].strip() if first and first[0].strip() else None


# ───────────────────────── Резервные копии ─────────────────────────


def make_snapshot() -> bytes:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "snapshot.db"
        dst = sqlite3.connect(path)
        try:
            db.backup(dst)
        finally:
            dst.close()
        return path.read_bytes()


async def backup_to_admins(bot) -> None:
    """Отправляет копию базы админам и закрепляет её (предыдущую открепляет)."""
    if db_is_empty():
        return
    snapshot = make_snapshot()
    stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    for admin_id in sorted(ADMIN_IDS):
        try:
            msg = await bot.send_document(
                admin_id, document=snapshot, filename=f"{BACKUP_PREFIX}{stamp}.db",
                caption=f"💾 Автокопия базы бота дома · {stamp}", disable_notification=True,
            )
            await bot.pin_chat_message(admin_id, msg.message_id, disable_notification=True)
            old = get_setting(f"backup_msg:{admin_id}")
            if old:
                try:
                    await bot.unpin_chat_message(admin_id, int(old))
                except (TelegramError, ValueError):
                    pass
            set_setting(f"backup_msg:{admin_id}", str(msg.message_id))
        except TelegramError as e:
            log.warning("Копия не отправлена %s: %s", admin_id, e)


async def restore_on_startup(bot) -> None:
    """Пустая база (сброс на Render) -> восстанавливаемся из закреплённой копии."""
    if not db_is_empty():
        return
    for admin_id in sorted(ADMIN_IDS):
        try:
            chat = await bot.get_chat(admin_id)
            pm = chat.pinned_message
            doc = pm.document if pm else None
            if not doc or not (doc.file_name or "").startswith(BACKUP_PREFIX):
                continue
            path = Path(tempfile.mkdtemp()) / "pinned.db"
            await (await bot.get_file(doc.file_id)).download_to_drive(path)
            src = sqlite3.connect(path)
            try:
                src.backup(db)
            finally:
                src.close()
            ensure_schema()
            log.info("База восстановлена из закреплённой копии у %s", admin_id)
            return
        except Exception as e:
            log.warning("Закреплённая копия у %s недоступна: %s", admin_id, e)
    log.info("Закреплённой копии нет — старт с пустой базой")


# ───────────────────────── Доступ: только участники канала ─────────────────────────

_access: dict[int, tuple[bool, float]] = {}
ACCESS_TTL = 600


async def is_member(bot, uid: int) -> bool:
    cached = _access.get(uid)
    if cached and time.time() - cached[1] < ACCESS_TTL:
        return cached[0]
    try:
        m = await bot.get_chat_member(CHANNEL_ID, uid)
        ok = m.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER) \
            or (m.status == ChatMemberStatus.RESTRICTED and getattr(m, "is_member", False))
    except TelegramError as e:
        log.warning("get_chat_member(%s): %s", uid, e)
        ok = False
    _access[uid] = (ok, time.time())
    return ok


# ───────────────────────── Обработчики ─────────────────────────


def card(r) -> str:
    return (
        f"📅 <b>Дата подачи заявки:</b> {esc(r['received_date'])}\n"
        f"📌 <b>Тип обращения:</b> {esc(r['content'])}\n"
        f"🏠 <b>Улица:</b> {esc(r['street'])} дом. {esc(r['house'])}\n"
        f"🔖 <b>Статус обращения:</b> {esc(r['status'])}\n"
        f"🏛 <b>Служба исполнения:</b> {esc(r['organization'])}\n"
        f"✅ <b>Результат исполнения:</b> {esc(r['result'])}"
    )


async def show_requests(update: Update):
    rows = db.execute("SELECT * FROM requests ORDER BY received_date DESC, id DESC").fetchall()
    text = "⚠️ <b>Внимание! данные в службе 1551 обновляются раз в день:</b>\n"
    if not rows:
        await update.message.reply_text(text + "\nЗаявок по дому пока нет.", parse_mode=HTML, reply_markup=MAIN_KB)
        return
    chunks = []
    for r in rows:  # лимит сообщения Telegram — 4096 символов
        part = "\n" + card(r) + "\n" + "—" * 12
        if len(text) + len(part) > 3900:
            chunks.append(text)
            text = ""
        text += part
    chunks.append(text)
    for chunk in chunks:
        await update.message.reply_text(chunk, parse_mode=HTML, reply_markup=MAIN_KB)


async def show_money(update: Update):
    value = await asyncio.to_thread(fetch_money_left)
    text = f"💵 {esc(value)} грн." if value else "Не удалось получить данные, попробуйте позже."
    await update.message.reply_text(text, reply_markup=MAIN_KB)


async def call_phone(update: Update, label: str):
    phone, name = PHONES[label]
    if not phone:
        await update.message.reply_text("Номер не указан.", reply_markup=MAIN_KB)
        return
    # Карточка контакта: по нажатию Telegram сразу предлагает позвонить
    await update.message.reply_contact(phone_number=phone, first_name=name, reply_markup=MAIN_KB)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_member(context.bot, update.effective_user.id):
        await update.message.reply_text(
            "⛔ Бот доступен только участникам канала «Канал новостей дома ул. Керченская 11»."
        )
        return
    text = update.message.text
    if text == BTN_REQUESTS:
        await show_requests(update)
    elif text == BTN_MONEY:
        await show_money(update)
    elif text == BTN_PHONES:
        await update.message.reply_text("Выберите:", reply_markup=PHONES_KB)
    elif text in PHONES:
        await call_phone(update, text)
    else:  # «Назад», /start и любой другой текст — главное меню
        await update.message.reply_text("Выберите действие:", reply_markup=MAIN_KB)


async def cmd_post_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/post_menu — публикует в канале пост с кнопкой «Открыть бота» (только для ADMIN_IDS)."""
    if update.effective_user.id not in ADMIN_IDS:
        return
    me = await context.bot.get_me()
    try:
        await context.bot.send_message(
            CHANNEL_ID,
            "🏠 Бот дома ул. Керченская 11: заявки 1551, остаток денег на нужды дома, телефоны.",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🤖 Открыть бота", url=f"https://t.me/{me.username}?start=menu")]]
            ),
        )
        await update.message.reply_text("✅ Пост с кнопкой опубликован в канале.")
    except TelegramError as e:
        await update.message.reply_text(
            f"Не удалось опубликовать: {e}\nПроверьте, что бот — админ канала с правом публиковать сообщения."
        )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    if isinstance(context.error, Conflict):
        log.warning("Conflict: с этим токеном ещё работает другой экземпляр бота")
        return
    log.error("Ошибка при обработке обновления", exc_info=context.error)


# ───────────────────────── Запуск ─────────────────────────


def start_health_server():
    """Render Web Service требует открытый порт."""
    port = os.environ.get("PORT")
    if not port:
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("0.0.0.0", int(port)), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def start_keepalive():
    """Не даёт бесплатному Render заснуть, иначе опросы по расписанию не выполнятся."""
    if not KEEPALIVE_URL or not os.environ.get("PORT"):
        return

    def loop():
        while True:
            time.sleep(KEEPALIVE_INTERVAL)
            try:
                with urllib.request.urlopen(KEEPALIVE_URL, timeout=20) as resp:
                    resp.read()
            except Exception as e:
                log.warning("Keep-alive не удался: %s", e)

    threading.Thread(target=loop, daemon=True, name="keepalive").start()


async def post_init(app: Application) -> None:
    try:
        await restore_on_startup(app.bot)
    except Exception:
        log.exception("Автовосстановление не удалось")
    app.bot_data["poll_task"] = asyncio.create_task(poll_loop(app.bot))
    log.info("Опрос 1551 в %s (Киев)", ", ".join(f"{h:02d}:00" for h in POLL_HOURS))


def main():
    if not ADMIN_IDS:
        raise SystemExit("Задайте переменную окружения ADMIN_IDS.")
    start_health_server()
    start_keepalive()

    private = filters.ChatType.PRIVATE
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", on_text, filters=private))
    app.add_handler(CommandHandler("post_menu", cmd_post_menu, filters=private))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & private, on_text))
    app.add_error_handler(on_error)

    log.info("Бот запущен. БД: %s", DB_PATH)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
