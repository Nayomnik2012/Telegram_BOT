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

Заявки 1551 хранятся за 3 месяца (текущий + 2 архивных), более старые удаляются.
Кнопка «Показать все заявки» выводит текущий месяц, под списком — кнопки архивных месяцев.

Команды админа (в личке с ботом):
    /post_menu — публикует в канале пост с кнопкой «Открыть бота».
                 Для этого у бота в канале должно быть право публиковать сообщения.
    /stats     — статистика посещений за сегодня (только владельцу бота).

Кнопка «📊 Статистика» в меню видна только владельцу бота (ID из ADMIN_IDS).
Под сводкой: «👤 Кто заходил» и переход по дням ◀️ ▶️.

Статистика: бот записывает, кто и какие разделы открывает. Каждый день в 10:00 (Киев)
админам приходит отчёт за вчера: уникальные пользователи, новые, заходы по разделам.
Действия самих админов в статистику не попадают (STATS_EXCLUDE_ADMINS=0 — учитывать).
Журнал посещений хранится 90 дней. База копируется админам после отчёта, при изменении
заявок и при остановке бота (деплой/рестарт на Render), чтобы статистика не пропала
при сбросе диска. После старта бот восстанавливает всё из закреплённой копии.
В чате у админа хранится только последняя копия, предыдущая удаляется.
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
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
                      ReplyKeyboardMarkup, Update)
from telegram.constants import ChatMemberStatus, ParseMode
from telegram.error import Conflict, TelegramError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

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
KEEP_MONTHS = 3  # сколько месяцев заявок хранить: текущий + 2 архивных
REPORT_HOUR = 10  # ежедневный отчёт статистики админам, час по Киеву
STATS_KEEP_DAYS = 90  # сколько дней хранить журнал посещений
STATS_EXCLUDE_ADMINS = os.environ.get("STATS_EXCLUDE_ADMINS", "1") != "0"

MONTHS_RU = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
             "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")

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
SHUTDOWN_CATCH_SECONDS = 300  # сколько после старта ждать копию от останавливаемого экземпляра

BTN_REQUESTS = "📝 Заявки по дому"
BTN_MONEY = "💵 Остаток денег"
# Старые надписи: у кого на экране ещё прежнее меню, кнопки продолжают работать
REQUESTS_TEXTS = {BTN_REQUESTS, "📝 Показать все заявки по дому"}
MONEY_TEXTS = {BTN_MONEY, "💵 Остаток денег на нужды дома"}
BTN_PHONES = "📞 Телефоны"
BTN_BACK = "⬅️ Назад"
BTN_STATS = "📊 Статистика"  # видна только владельцу бота

MAIN_KB = ReplyKeyboardMarkup(
    [[KeyboardButton(BTN_REQUESTS), KeyboardButton(BTN_MONEY)],
     [KeyboardButton(BTN_PHONES)]],
    resize_keyboard=True, is_persistent=True,
)
OWNER_KB = ReplyKeyboardMarkup(
    [[KeyboardButton(BTN_REQUESTS), KeyboardButton(BTN_MONEY)],
     [KeyboardButton(BTN_PHONES), KeyboardButton(BTN_STATS)]],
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
        CREATE INDEX IF NOT EXISTS idx_requests_date ON requests(received_date);

        -- Статистика: каждое открытие раздела
        CREATE TABLE IF NOT EXISTS visits (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            ts       TEXT,     -- время по Киеву, ISO
            day      TEXT,     -- день по Киеву (YYYY-MM-DD)
            user_id  INTEGER,
            section  TEXT      -- раздел: start, requests, archive, money, phones, phone:<кнопка>, menu, denied
        );
        CREATE INDEX IF NOT EXISTS idx_visits_day ON visits(day);
        -- Пользователи бота (только участники канала): когда впервые и последний раз заходили
        CREATE TABLE IF NOT EXISTS bot_users (
            user_id    INTEGER PRIMARY KEY,
            first_seen TEXT,
            last_seen  TEXT,
            username   TEXT,
            full_name  TEXT
        );
        """
    )
    db.commit()


ensure_schema()
FIELDS = ("received_date", "content", "street", "house", "status", "organization", "result")


def db_is_empty() -> bool:
    return db.execute("SELECT 1 FROM requests LIMIT 1").fetchone() is None


def save_requests(rows: list[dict], insert: bool = True) -> int:
    """Добавляет новые заявки и обновляет изменившиеся. Возвращает число изменений.
    insert=False — только обновляет заявки, которые уже есть в базе (для архивных месяцев)."""
    changed = 0
    for r in rows:
        old = db.execute("SELECT * FROM requests WHERE id=?", (r["id"],)).fetchone()
        if not old and not insert:
            continue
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


Month = tuple[int, int]  # (год, месяц)


def shift_month(ym: Month, delta: int) -> Month:
    y, m = ym
    idx = y * 12 + (m - 1) + delta
    return idx // 12, idx % 12 + 1


def month_start(ym: Month) -> str:
    return f"{ym[0]:04d}-{ym[1]:02d}-01"


def window_months(now: datetime | None = None) -> list[Month]:
    """Хранимые месяцы: [текущий, прошлый, позапрошлый]."""
    now = now or datetime.now(TZ)
    cur = (now.year, now.month)
    return [shift_month(cur, -i) for i in range(KEEP_MONTHS)]


def requests_for_month(ym: Month) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM requests WHERE received_date >= ? AND received_date < ? "
        "ORDER BY received_date DESC, id DESC",
        (month_start(ym), month_start(shift_month(ym, 1))),
    ).fetchall()


def month_has_data(ym: Month) -> bool:
    return db.execute(
        "SELECT 1 FROM requests WHERE received_date >= ? AND received_date < ? LIMIT 1",
        (month_start(ym), month_start(shift_month(ym, 1))),
    ).fetchone() is not None


def purge_old(now: datetime | None = None) -> int:
    """Удаляет заявки старше KEEP_MONTHS месяцев. Возвращает число удалённых."""
    cutoff = month_start(window_months(now)[-1])
    cur = db.execute("DELETE FROM requests WHERE received_date < ?", (cutoff,))
    db.commit()
    if cur.rowcount:
        log.info("Удалено старых заявок (до %s): %d", cutoff, cur.rowcount)
    return cur.rowcount


def get_setting(key: str) -> str:
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else ""


def set_setting(key: str, value: str) -> None:
    db.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    db.commit()


# ───────────────────────── Статистика посещений ─────────────────────────

SECTION_NAMES = {
    "start": "▶️ Запуск бота (/start)",
    "requests": "📝 Заявки — текущий месяц",
    "archive": "📁 Заявки — архивные месяцы",
    "money": "💵 Остаток денег",
    "phones": "📞 Телефоны (список)",
    "menu": "⬅️ Назад / главное меню",
}


def section_title(section: str) -> str:
    if section.startswith("phone:"):
        return "   └ " + section[len("phone:"):]
    return SECTION_NAMES.get(section, section)


def record_visit(user, section: str) -> None:
    """Записывает заход пользователя в раздел. Ошибки статистики не мешают работе бота."""
    if user is None or (STATS_EXCLUDE_ADMINS and user.id in ADMIN_IDS):
        return
    now = datetime.now(TZ)
    day = now.strftime("%Y-%m-%d")
    try:
        db.execute(
            "INSERT INTO visits(ts, day, user_id, section) VALUES (?, ?, ?, ?)",
            (now.isoformat(timespec="seconds"), day, user.id, section),
        )
        if section != "denied":  # не участников канала в пользователи бота не записываем
            db.execute(
                "INSERT INTO bot_users(user_id, first_seen, last_seen, username, full_name) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
                "last_seen=excluded.last_seen, username=excluded.username, full_name=excluded.full_name",
                (user.id, day, day, user.username or "", user.full_name or ""),
            )
        db.commit()
    except sqlite3.Error:
        log.exception("Статистика: не удалось записать заход")


def purge_old_visits() -> None:
    cutoff = (datetime.now(TZ).date() - timedelta(days=STATS_KEEP_DAYS)).isoformat()
    cur = db.execute("DELETE FROM visits WHERE day < ?", (cutoff,))
    db.commit()
    if cur.rowcount:
        log.info("Статистика: удалено старых записей (до %s): %d", cutoff, cur.rowcount)


def sort_sections(rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """Порядок как в меню бота; номера телефонов — сразу под разделом «Телефоны»."""
    order = list(SECTION_NAMES) + [f"phone:{p}" for p in PHONES]
    rank = {s: i for i, s in enumerate(order)}
    return sorted(rows, key=lambda r: rank.get(r["section"], len(order)))


def build_report(day: str, title: str) -> str:
    d = date.fromisoformat(day)
    week_from = (d - timedelta(days=6)).isoformat()
    total = db.execute(
        "SELECT COUNT(*) AS c, COUNT(DISTINCT user_id) AS u FROM visits WHERE day=? AND section!='denied'",
        (day,),
    ).fetchone()
    new_users = db.execute("SELECT COUNT(*) FROM bot_users WHERE first_seen=?", (day,)).fetchone()[0]
    denied = db.execute(
        "SELECT COUNT(DISTINCT user_id) FROM visits WHERE day=? AND section='denied'", (day,)
    ).fetchone()[0]
    week_users = db.execute(
        "SELECT COUNT(DISTINCT user_id) FROM visits WHERE day BETWEEN ? AND ? AND section!='denied'",
        (week_from, day),
    ).fetchone()[0]
    all_users = db.execute("SELECT COUNT(*) FROM bot_users").fetchone()[0]
    sections = sort_sections(db.execute(
        "SELECT section, COUNT(*) AS c, COUNT(DISTINCT user_id) AS u FROM visits "
        "WHERE day=? AND section!='denied' GROUP BY section",
        (day,),
    ).fetchall())

    lines = [
        f"📊 <b>{esc(title)} · {d.strftime('%d.%m.%Y')}</b>",
        "",
        f"👥 Уникальных пользователей: <b>{total['u']}</b>",
        f"🆕 Новых (зашли впервые): <b>{new_users}</b>",
        f"👆 Всего заходов в разделы: <b>{total['c']}</b>",
    ]
    if denied:
        lines.append(f"⛔ Не участники канала (доступ закрыт): {denied}")
    lines += ["", "<b>Разделы</b> — уникальных / заходов:"]
    if sections:
        lines += [f"{esc(section_title(r['section']))} — <b>{r['u']}</b> / {r['c']}" for r in sections]
    else:
        lines.append("Заходов не было.")
    lines += [
        "",
        f"📅 Уникальных за 7 дней: <b>{week_users}</b>",
        f"🗂 Всего пользователей бота: <b>{all_users}</b>",
    ]
    return "\n".join(lines)


def short_section(section: str) -> str:
    """Короткое имя раздела для списка пользователей (без эмодзи и пояснений)."""
    if section.startswith("phone:"):
        return "тел. " + section[len("phone:"):].split(" ", 1)[-1]
    return {
        "start": "старт", "requests": "заявки", "archive": "архив заявок",
        "money": "деньги", "phones": "телефоны", "menu": "меню", "denied": "отказ",
    }.get(section, section)


def build_users_report(day: str) -> list[str]:
    """Кто заходил за день и куда. Возвращает список строк (по одной на пользователя)."""
    rows = db.execute(
        "SELECT v.user_id, v.section, COUNT(*) AS c, MIN(v.ts) AS first_ts, MAX(v.ts) AS last_ts, "
        "u.username, u.full_name FROM visits v LEFT JOIN bot_users u ON u.user_id = v.user_id "
        "WHERE v.day=? GROUP BY v.user_id, v.section",
        (day,),
    ).fetchall()
    users: dict[int, dict] = {}
    for r in rows:
        u = users.setdefault(r["user_id"], {
            "name": r["full_name"] or "", "username": r["username"] or "",
            "sections": [], "total": 0, "last": "", "denied": False,
        })
        if r["section"] == "denied":
            u["denied"] = True
            continue
        u["sections"].append(r)
        u["total"] += r["c"]
        u["last"] = max(u["last"], r["last_ts"])

    lines = []
    members = sorted((x for x in users.items() if x[1]["sections"]), key=lambda x: x[1]["last"], reverse=True)
    for i, (uid, u) in enumerate(members, 1):
        name = esc(u["name"] or f"ID {uid}")
        who = f'<a href="tg://user?id={uid}">{name}</a>'
        if u["username"]:
            who += f" @{esc(u['username'])}"
        secs = ", ".join(
            f"{esc(short_section(r['section']))}" + (f" ×{r['c']}" if r["c"] > 1 else "")
            for r in sort_sections(u["sections"])
        )
        lines.append(f"{i}. {who} · {u['last'][11:16]}\n    {secs}")
    outsiders = [uid for uid, u in users.items() if u["denied"] and not u["sections"]]
    if outsiders:
        lines.append("⛔ <b>Не участники канала:</b> " + ", ".join(
            f'<a href="tg://user?id={uid}">ID {uid}</a>' for uid in outsiders))
    return lines


def stats_title(day: str) -> str:
    d = date.fromisoformat(day)
    today = datetime.now(TZ).date()
    if d == today:
        return "Статистика бота за сегодня"
    if d == today - timedelta(days=1):
        return "Статистика бота за вчера"
    return "Статистика бота"


def stats_kb(day: str) -> InlineKeyboardMarkup:
    """Под сводкой: «Кто заходил» и переход на соседние дни."""
    d = date.fromisoformat(day)
    today = datetime.now(TZ).date()
    nav = []
    prev = d - timedelta(days=1)
    if prev >= today - timedelta(days=STATS_KEEP_DAYS):
        nav.append(InlineKeyboardButton(f"◀️ {prev:%d.%m}", callback_data=f"stats:sum:{prev.isoformat()}"))
    if d < today:
        nxt = d + timedelta(days=1)
        label = "Сегодня" if nxt == today else f"{nxt:%d.%m}"
        nav.append(InlineKeyboardButton(f"{label} ▶️", callback_data=f"stats:sum:{nxt.isoformat()}"))
    rows = [[InlineKeyboardButton("👤 Кто заходил", callback_data=f"stats:users:{day}")]]
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


async def send_stats(bot, chat_id: int, day: str) -> None:
    text = build_report(day, stats_title(day))
    if day == datetime.now(TZ).strftime("%Y-%m-%d"):
        text += f"\n\n<i>Ежедневный отчёт за вчера приходит в {REPORT_HOUR:02d}:00.</i>"
    await bot.send_message(chat_id, text, parse_mode=HTML, reply_markup=stats_kb(day))


async def send_users(bot, chat_id: int, day: str) -> None:
    """Кто заходил за день; длинный список режется по лимиту Telegram (4096 символов)."""
    lines = build_users_report(day)
    chunk = f"👤 <b>Кто заходил · {date.fromisoformat(day):%d.%m.%Y}</b> (последний заход · разделы):\n"
    if not lines:
        chunk += "\nНикто не заходил."
    for line in lines:
        if len(chunk) + len(line) + 2 > 3900:
            await bot.send_message(chat_id, chunk, parse_mode=HTML, disable_web_page_preview=True)
            chunk = ""
        chunk += "\n" + line
    await bot.send_message(chat_id, chunk, parse_mode=HTML, disable_web_page_preview=True)


async def send_daily_report(bot, day: str) -> None:
    text = build_report(day, "Статистика бота за вчера")
    purge_old_visits()
    set_setting("stats_report_day", day)
    await backup_to_admins(bot)  # статистика попадает в закреплённую копию
    for admin_id in sorted(ADMIN_IDS):
        try:
            await bot.send_message(admin_id, text, parse_mode=HTML, reply_markup=stats_kb(day))
        except TelegramError as e:
            log.warning("Отчёт не отправлен %s: %s", admin_id, e)
    log.info("Статистика: отчёт за %s отправлен", day)


def next_report(now: datetime) -> datetime:
    slot = now.replace(hour=REPORT_HOUR, minute=0, second=0, microsecond=0)
    return slot if slot > now else slot + timedelta(days=1)


async def report_loop(bot) -> None:
    """Каждый день в REPORT_HOUR:00 — отчёт за вчера. Если бот перезапускался
    и пропустил 10:00, отчёт уходит сразу после старта (но не дважды за день)."""
    if not get_setting("stats_report_day"):  # первый запуск: за прошлые дни данных нет
        set_setting("stats_report_day", (datetime.now(TZ).date() - timedelta(days=1)).isoformat())
    while True:
        now = datetime.now(TZ)
        yesterday = (now.date() - timedelta(days=1)).isoformat()
        if now.hour >= REPORT_HOUR and get_setting("stats_report_day") < yesterday:
            try:
                await send_daily_report(bot, yesterday)
            except Exception:
                log.exception("Статистика: ошибка отправки отчёта")
        now = datetime.now(TZ)
        await asyncio.sleep(max(1.0, (next_report(now) - now).total_seconds()))


# ───────────────────────── API 1551 ─────────────────────────


def _http_get(url: str, timeout: int) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": "house-bot"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read()


def fetch_1551(ym: Month) -> list[dict] | None:
    """Заявки по дому за указанный год и месяц. None — API не ответил."""
    url = API_URL.format(year=ym[0], month=ym[1])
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
    """Опрашивает 1551: текущий месяц — добавляет новые заявки и обновляет статусы;
    архивные месяцы — только обновляет статусы заявок, которые уже есть в базе
    (новые за прошлые месяцы не докачиваются). Удаляет данные старше 3 месяцев."""
    changed = purge_old()
    current, *archive = window_months()
    rows = await asyncio.to_thread(fetch_1551, current)
    if rows is not None:
        changed += save_requests(rows)
    for ym in archive:
        if not month_has_data(ym):  # в архиве за этот месяц ничего нет — не качаем
            continue
        rows = await asyncio.to_thread(fetch_1551, ym)
        if rows is not None:
            changed += save_requests(rows, insert=False)
    if changed:
        await backup_to_admins(bot)


def next_poll(now: datetime) -> datetime:
    for h in POLL_HOURS:
        slot = now.replace(hour=h, minute=0, second=0, microsecond=0)
        if slot > now:
            return slot
    return (now + timedelta(days=1)).replace(hour=POLL_HOURS[0], minute=0, second=0, microsecond=0)


async def poll_loop(bot) -> None:
    try:
        if db_is_empty():  # первый запуск без копии — сразу заполняем текущий месяц
            await poll_1551(bot)
        elif purge_old():  # при старте убираем заявки старше 3 месяцев
            await backup_to_admins(bot)
    except Exception:
        log.exception("1551: ошибка первичного опроса")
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


_backup_lock = asyncio.Lock()


async def backup_to_admins(bot) -> None:
    """Отправляет копию базы админам и закрепляет её. Предыдущую копию удаляет,
    чтобы в чате оставалась только последняя (Telegram даёт боту удалять свои
    сообщения в течение 48 часов; если старше — просто открепляет)."""
    if db_is_empty():
        return
    async with _backup_lock:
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
                set_setting(f"backup_msg:{admin_id}", str(msg.message_id))
                if old and old != str(msg.message_id):
                    await drop_backup_message(bot, admin_id, int(old))
            except (TelegramError, ValueError) as e:
                log.warning("Копия не отправлена %s: %s", admin_id, e)


async def drop_backup_message(bot, admin_id: int, message_id: int) -> None:
    try:
        await bot.delete_message(admin_id, message_id)
    except TelegramError:
        try:
            await bot.unpin_chat_message(admin_id, message_id)
        except TelegramError:
            pass


def merge_from_file(path: Path) -> int:
    """Вливает в текущую базу данные из копии: заявки, визиты, пользователей.
    Ничего из уже записанного не теряется, дубли визитов не создаются.
    Возвращает число добавленных визитов."""
    db.execute("ATTACH DATABASE ? AS src", (str(path),))
    try:
        db.execute(
            "INSERT INTO requests (id, received_date, content, street, house, status, organization, result) "
            "SELECT id, received_date, content, street, house, status, organization, result FROM src.requests "
            "WHERE true ON CONFLICT(id) DO UPDATE SET received_date=excluded.received_date, "
            "content=excluded.content, street=excluded.street, house=excluded.house, "
            "status=excluded.status, organization=excluded.organization, result=excluded.result"
        )
        added = db.execute(
            "INSERT INTO visits (ts, day, user_id, section) "
            "SELECT s.ts, s.day, s.user_id, s.section FROM src.visits s WHERE NOT EXISTS ("
            "SELECT 1 FROM visits v WHERE v.ts=s.ts AND v.user_id=s.user_id AND v.section=s.section)"
        ).rowcount
        db.execute(
            "INSERT INTO bot_users (user_id, first_seen, last_seen, username, full_name) "
            "SELECT user_id, first_seen, last_seen, username, full_name FROM src.bot_users WHERE true "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "first_seen=MIN(bot_users.first_seen, excluded.first_seen), "
            "username=CASE WHEN excluded.last_seen > bot_users.last_seen THEN excluded.username ELSE bot_users.username END, "
            "full_name=CASE WHEN excluded.last_seen > bot_users.last_seen THEN excluded.full_name ELSE bot_users.full_name END, "
            "last_seen=MAX(bot_users.last_seen, excluded.last_seen)"
        )
        db.execute(
            "INSERT INTO settings (key, value) SELECT key, value FROM src.settings "
            "WHERE key NOT LIKE 'backup_msg:%' AND true "
            "ON CONFLICT(key) DO UPDATE SET value=CASE WHEN settings.key='stats_report_day' "
            "THEN MAX(settings.value, excluded.value) ELSE settings.value END"
        )
        db.commit()
    finally:
        db.execute("DETACH DATABASE src")
    return added


async def pinned_backup(bot, admin_id: int):
    """Закреплённая у админа копия: (message_id, document) или None."""
    chat = await bot.get_chat(admin_id)
    pm = chat.pinned_message
    doc = pm.document if pm else None
    if not doc or not (doc.file_name or "").startswith(BACKUP_PREFIX):
        return None
    return pm.message_id, doc


async def download_backup(bot, doc) -> Path:
    path = Path(tempfile.mkdtemp()) / "pinned.db"
    await (await bot.get_file(doc.file_id)).download_to_drive(path)
    return path


async def catch_shutdown_backup(bot) -> None:
    """При деплое Render сначала запускает новый экземпляр, и только потом останавливает
    старый. Старый при остановке присылает свежую копию — подхватываем её и вливаем
    в базу, чтобы не потерять визиты, записанные после прошлой копии."""
    deadline = time.monotonic() + SHUTDOWN_CATCH_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(10)
        try:
            fresh = []
            for admin_id in sorted(ADMIN_IDS):
                found = await pinned_backup(bot, admin_id)
                if found and str(found[0]) != get_setting(f"backup_msg:{admin_id}"):
                    fresh.append((admin_id, *found))
            if not fresh:
                continue
            added = merge_from_file(await download_backup(bot, fresh[0][2]))
            for admin_id, message_id, _ in fresh:
                set_setting(f"backup_msg:{admin_id}", str(message_id))
            log.info("Влита копия от остановленного экземпляра: +%s визитов", added)
            await backup_to_admins(bot)  # одна общая копия вместо копии старого экземпляра
            return
        except Exception as e:
            log.warning("Не удалось подхватить копию старого экземпляра: %s", e)


async def restore_on_startup(bot) -> None:
    """Пустая база (сброс на Render) -> восстанавливаемся из закреплённой копии."""
    if not db_is_empty():
        return
    pinned = {}
    for admin_id in sorted(ADMIN_IDS):
        try:
            found = await pinned_backup(bot, admin_id)
            if found:
                pinned[admin_id] = found
        except Exception as e:
            log.warning("Закреплённая копия у %s недоступна: %s", admin_id, e)
    for admin_id, (message_id, doc) in pinned.items():
        try:
            path = await download_backup(bot, doc)
            src = sqlite3.connect(path)
            try:
                src.backup(db)
            finally:
                src.close()
            ensure_schema()
            # Копия делалась до своей отправки, поэтому id её сообщения в ней нет:
            # запоминаем, чтобы при следующей копии удалить именно её.
            for aid, (mid, _) in pinned.items():
                set_setting(f"backup_msg:{aid}", str(mid))
            log.info("База восстановлена из закреплённой копии у %s (визиты, пользователи, заявки)", admin_id)
            return
        except Exception as e:
            log.warning("Закреплённая копия у %s недоступна: %s", admin_id, e)
    log.info("Закреплённой копии нет — старт с пустой базой")


# ───────────────────────── Доступ: только участники канала ─────────────────────────

_access: dict[int, tuple[bool, float]] = {}
ACCESS_TTL = 600


async def is_member(bot, uid: int) -> bool:
    """Участник канала дома. Владельцу бота (ADMIN_IDS) доступ открыт всегда."""
    if uid in ADMIN_IDS:
        return True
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


def is_owner(uid: int) -> bool:
    """Владелец бота — Telegram ID из переменной ADMIN_IDS."""
    return uid in ADMIN_IDS


def kb_for(uid: int) -> ReplyKeyboardMarkup:
    """Главное меню: у владельца бота — с кнопкой «Статистика»."""
    return OWNER_KB if is_owner(uid) else MAIN_KB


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


def month_title(ym: Month) -> str:
    return f"{MONTHS_RU[ym[1] - 1]} {ym[0]}"


def months_kb(shown: Month) -> InlineKeyboardMarkup:
    """Кнопки под списком: остальные месяцы из хранимых трёх."""
    months = window_months()
    rows = []
    for ym in months:
        if ym == shown:
            continue
        if ym == months[0]:
            label = f"📅 {ym[0]} {MONTHS_RU[ym[1] - 1]} (текущий)"
        else:
            label = f"📁 {ym[0]} {MONTHS_RU[ym[1] - 1]}"
        rows.append([InlineKeyboardButton(label, callback_data=f"month:{ym[0]:04d}-{ym[1]:02d}")])
    return InlineKeyboardMarkup(rows)


async def send_month(bot, chat_id: int, ym: Month) -> None:
    """Список заявок за месяц; под последним сообщением — кнопки других месяцев."""
    is_current = ym == window_months()[0]
    rows = requests_for_month(ym)
    text = (
        "⚠️ <b>Внимание! данные в службе 1551 обновляются раз в день:</b>\n"
        f"\n🗓 <b>{month_title(ym)}</b>{'' if is_current else ' (архив)'}"
        f" · заявок: {len(rows)}\n" + "—" * 12
    )
    if not rows:
        text += "\nЗаявок по дому за этот месяц нет."
    chunks = []
    for r in rows:  # лимит сообщения Telegram — 4096 символов
        part = "\n" + card(r) + "\n" + "—" * 12
        if len(text) + len(part) > 3900:
            chunks.append(text)
            text = ""
        text += part
    chunks.append(text)
    kb = months_kb(ym)
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1
        await bot.send_message(chat_id, chunk, parse_mode=HTML, reply_markup=kb if last else kb_for(chat_id))


async def show_requests(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_month(context.bot, update.effective_chat.id, window_months()[0])


async def on_month(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Нажатие на кнопку месяца под списком заявок."""
    query = update.callback_query
    user = update.effective_user
    if not await is_member(context.bot, user.id):
        record_visit(user, "denied")
        await query.answer("⛔ Бот доступен только участникам канала дома.", show_alert=True)
        return
    y, m = map(int, query.data.split(":", 1)[1].split("-"))
    months = window_months()
    if (y, m) not in months:
        await query.answer("Этот месяц уже удалён: храним заявки за последние 3 месяца.", show_alert=True)
        return
    record_visit(user, "requests" if (y, m) == months[0] else "archive")
    await query.answer()
    await send_month(context.bot, update.effective_chat.id, (y, m))


async def show_money(update: Update):
    value = await asyncio.to_thread(fetch_money_left)
    text = f"💵 {esc(value)} грн." if value else "Не удалось получить данные, попробуйте позже."
    await update.message.reply_text(text, reply_markup=kb_for(update.effective_user.id))


async def call_phone(update: Update, label: str):
    phone, name = PHONES[label]
    if not phone:
        await update.message.reply_text("Номер не указан.", reply_markup=kb_for(update.effective_user.id))
        return
    # Карточка контакта: по нажатию Telegram сразу предлагает позвонить
    await update.message.reply_contact(phone_number=phone, first_name=name, reply_markup=kb_for(update.effective_user.id))


def text_section(text: str) -> str:
    if text.startswith("/start"):
        return "start"
    if text in REQUESTS_TEXTS:
        return "requests"
    if text in MONEY_TEXTS:
        return "money"
    if text == BTN_PHONES:
        return "phones"
    if text in PHONES:
        return f"phone:{text}"
    return "menu"


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    text = update.message.text or ""
    if not await is_member(context.bot, user.id):
        record_visit(user, "denied")
        await update.message.reply_text(
            "⛔ Бот доступен только участникам канала «Канал новостей дома ул. Керченская 11»."
        )
        return
    if text == BTN_STATS and is_owner(user.id):
        await send_stats(context.bot, user.id, datetime.now(TZ).strftime("%Y-%m-%d"))
        return
    record_visit(user, text_section(text))
    if text in REQUESTS_TEXTS:
        await show_requests(update, context)
    elif text in MONEY_TEXTS:
        await show_money(update)
    elif text == BTN_PHONES:
        await update.message.reply_text("Выберите:", reply_markup=PHONES_KB)
    elif text in PHONES:
        await call_phone(update, text)
    else:  # «Назад», /start и любой другой текст — главное меню
        await update.message.reply_text("Выберите действие:", reply_markup=kb_for(user.id))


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


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/stats — то же, что кнопка «📊 Статистика» (только владельцу бота)."""
    if not is_owner(update.effective_user.id):
        return
    await send_stats(context.bot, update.effective_user.id, datetime.now(TZ).strftime("%Y-%m-%d"))


async def on_stats_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопки под сводкой: stats:sum:<день> — сводка за день, stats:users:<день> — кто заходил."""
    query = update.callback_query
    if not is_owner(update.effective_user.id):
        await query.answer("⛔ Статистика доступна только владельцу бота.", show_alert=True)
        return
    _, kind, day = query.data.split(":", 2)
    await query.answer()
    chat_id = update.effective_chat.id
    if kind == "users":
        await send_users(context.bot, chat_id, day)
    else:
        await send_stats(context.bot, chat_id, day)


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
    app.bot_data["report_task"] = asyncio.create_task(report_loop(app.bot))
    log.info("Отчёт статистики админам ежедневно в %02d:00 (Киев)", REPORT_HOUR)
    app.bot_data["catch_task"] = asyncio.create_task(catch_shutdown_backup(app.bot))


async def post_stop(app: Application) -> None:
    """Render перед перезапуском/деплоем шлёт SIGTERM: успеваем сохранить свежую копию,
    чтобы статистика за день не пропала вместе с диском."""
    for key in ("poll_task", "report_task", "catch_task"):
        task = app.bot_data.get(key)
        if task:
            task.cancel()
    try:
        await asyncio.wait_for(backup_to_admins(app.bot), timeout=20)
        log.info("Копия базы перед остановкой отправлена")
    except Exception:
        log.exception("Копия перед остановкой не удалась")


def main():
    if not ADMIN_IDS:
        raise SystemExit("Задайте переменную окружения ADMIN_IDS.")
    start_health_server()
    start_keepalive()

    private = filters.ChatType.PRIVATE
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).post_stop(post_stop).build()
    app.add_handler(CommandHandler("start", on_text, filters=private))
    app.add_handler(CommandHandler("post_menu", cmd_post_menu, filters=private))
    app.add_handler(CommandHandler("stats", cmd_stats, filters=private))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & private, on_text))
    app.add_handler(CallbackQueryHandler(on_month, pattern=r"^month:\d{4}-\d{2}$"))
    app.add_handler(CallbackQueryHandler(on_stats_button, pattern=r"^stats:(sum|users):\d{4}-\d{2}-\d{2}$"))
    app.add_error_handler(on_error)

    log.info("Бот запущен. БД: %s", DB_PATH)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
