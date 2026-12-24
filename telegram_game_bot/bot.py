from __future__ import annotations

import asyncio
import html
from contextlib import contextmanager
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardRemove
)
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BOT_MODE = os.getenv("BOT_MODE", "improved").strip().lower()
DB_PATH = os.getenv("DB_PATH", "game.sqlite3")

if BOT_MODE not in {"classic", "improved"}:
    raise ValueError("BOT_MODE має бути classic або improved")

MODE_NAME = "Класичний" if BOT_MODE == "classic" else "Покращений"
CHALLENGE_MINUTES = 10 if BOT_MODE == "classic" else 3
JACKPOT_CHANCE_PERCENT = 1  # Шанс джекпоту під час кожного доступного нарахування
JACKPOT_REWARD = 100

CATEGORIES: dict[str, str] = {
    "boobs": "Сиськи",
    "ass": "Жопа",
    "dick": "Член",
}
ALIASES = {
    "boobs": "boobs", "сиськи": "boobs", "сиська": "boobs", "груди": "boobs",
    "ass": "ass", "жопа": "ass", "сідниці": "ass", "попа": "ass",
    "dick": "dick", "член": "dick", "пеніс": "dick", "penis": "dick",
}

router = Router()
dp = Dispatcher()
dp.include_router(router)
bot_username = ""
pending_duel_category: dict[tuple[int, int], str] = {}


class Database:
    def __init__(self, path: str) -> None:
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init(self) -> None:
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    adult_confirmed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS members (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    full_name TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    PRIMARY KEY (chat_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS stats (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    cm INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (chat_id, user_id, category)
                );
                CREATE TABLE IF NOT EXISTS daily_rolls (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    last_day TEXT NOT NULL,
                    PRIMARY KEY (chat_id, user_id, category)
                );
                CREATE TABLE IF NOT EXISTS duels (
                    duel_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    challenger_id INTEGER NOT NULL,
                    target_id INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    stake INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS duel_history (
                    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    challenger_id INTEGER NOT NULL,
                    target_id INTEGER NOT NULL,
                    winner_id INTEGER NOT NULL,
                    category TEXT NOT NULL,
                    stake INTEGER NOT NULL,
                    finished_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_keyboard_state (
                    chat_id INTEGER PRIMARY KEY,
                    registered_at TEXT NOT NULL
                );
                -- Existing chats already received the reply keyboard in the old version.
                -- Mark them as registered so /start won't resend it and pop it open again.
                INSERT OR IGNORE INTO chat_keyboard_state(chat_id, registered_at)
                SELECT DISTINCT chat_id, CURRENT_TIMESTAMP FROM members;
                CREATE INDEX IF NOT EXISTS idx_stats_top ON stats(chat_id, category, cm DESC);
                CREATE INDEX IF NOT EXISTS idx_duels_status ON duels(chat_id, status, expires_at);
                """
            )

    def register_chat_keyboard_once(self, chat_id: int) -> bool:
        """Return True only the first time a group receives the custom keyboard."""
        with self.connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO chat_keyboard_state(chat_id, registered_at) VALUES(?, ?)",
                (chat_id, datetime.now(timezone.utc).isoformat()),
            )
            return cursor.rowcount == 1

    def is_adult(self, user_id: int) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT adult_confirmed FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
        return bool(row and row["adult_confirmed"])

    def set_adult(self, user_id: int, value: bool) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO users(user_id, adult_confirmed) VALUES(?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET adult_confirmed = excluded.adult_confirmed",
                (user_id, int(value)),
            )

    def upsert_member(self, chat_id: int, user_id: int, username: str | None, full_name: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        uname = username.lower() if username else None
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO members(chat_id, user_id, username, full_name, last_seen) "
                "VALUES(?, ?, ?, ?, ?) "
                "ON CONFLICT(chat_id, user_id) DO UPDATE SET "
                "username=excluded.username, full_name=excluded.full_name, last_seen=excluded.last_seen",
                (chat_id, user_id, uname, full_name, now),
            )

    def member_by_username(self, chat_id: int, username: str) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                "SELECT user_id, username, full_name FROM members "
                "WHERE chat_id = ? AND username = ? COLLATE NOCASE LIMIT 1",
                (chat_id, username.lstrip("@").lower()),
            ).fetchone()

    def member(self, chat_id: int, user_id: int) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(
                "SELECT user_id, username, full_name FROM members WHERE chat_id=? AND user_id=?",
                (chat_id, user_id),
            ).fetchone()

    def balance(self, chat_id: int, user_id: int, category: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT cm FROM stats WHERE chat_id=? AND user_id=? AND category=?",
                (chat_id, user_id, category),
            ).fetchone()
        return int(row["cm"]) if row else 0

    def add_cm(self, chat_id: int, user_id: int, category: str, amount: int) -> int:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO stats(chat_id, user_id, category, cm) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(chat_id, user_id, category) DO UPDATE SET cm=cm+excluded.cm",
                (chat_id, user_id, category, amount),
            )
            row = conn.execute(
                "SELECT cm FROM stats WHERE chat_id=? AND user_id=? AND category=?",
                (chat_id, user_id, category),
            ).fetchone()
        return int(row["cm"])

    def try_daily_add(self, chat_id: int, user_id: int, category: str, day: str, amount: int) -> tuple[bool, int]:
        """Atomically apply the improved-mode one-roll-per-category-per-day rule."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT last_day FROM daily_rolls WHERE chat_id=? AND user_id=? AND category=?",
                (chat_id, user_id, category),
            ).fetchone()
            if row and row["last_day"] == day:
                current = conn.execute(
                    "SELECT cm FROM stats WHERE chat_id=? AND user_id=? AND category=?",
                    (chat_id, user_id, category),
                ).fetchone()
                conn.commit()
                return False, int(current["cm"]) if current else 0
            conn.execute(
                "INSERT INTO daily_rolls(chat_id, user_id, category, last_day) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(chat_id, user_id, category) DO UPDATE SET last_day=excluded.last_day",
                (chat_id, user_id, category, day),
            )
            conn.execute(
                "INSERT INTO stats(chat_id, user_id, category, cm) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(chat_id, user_id, category) DO UPDATE SET cm=cm+excluded.cm",
                (chat_id, user_id, category, amount),
            )
            current = conn.execute(
                "SELECT cm FROM stats WHERE chat_id=? AND user_id=? AND category=?",
                (chat_id, user_id, category),
            ).fetchone()
            conn.commit()
            return True, int(current["cm"])

    def top(self, chat_id: int, category: str, limit: int = 10) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return list(conn.execute(
                "SELECT s.user_id, s.cm, m.full_name, m.username FROM stats s "
                "JOIN members m ON m.chat_id=s.chat_id AND m.user_id=s.user_id "
                "WHERE s.chat_id=? AND s.category=? AND s.cm > 0 "
                "ORDER BY s.cm DESC, m.full_name COLLATE NOCASE ASC LIMIT ?",
                (chat_id, category, limit),
            ).fetchall())

    def profile(self, chat_id: int, user_id: int) -> dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT category, cm FROM stats WHERE chat_id=? AND user_id=?",
                (chat_id, user_id),
            ).fetchall()
        result = {key: 0 for key in CATEGORIES}
        for row in rows:
            result[row["category"]] = int(row["cm"])
        return result

    def duel_record(self, chat_id: int, user_id: int) -> tuple[int, int, list[sqlite3.Row]]:
        with self.connect() as conn:
            wins = conn.execute(
                "SELECT COUNT(*) AS n FROM duel_history WHERE chat_id=? AND winner_id=?",
                (chat_id, user_id),
            ).fetchone()["n"]
            losses = conn.execute(
                "SELECT COUNT(*) AS n FROM duel_history "
                "WHERE chat_id=? AND (challenger_id=? OR target_id=?) AND winner_id<>?",
                (chat_id, user_id, user_id, user_id),
            ).fetchone()["n"]
            history = conn.execute(
                "SELECT h.category, h.stake, h.winner_id, h.challenger_id, h.target_id, "
                "h.finished_at, m1.full_name AS challenger_name, m2.full_name AS target_name "
                "FROM duel_history h "
                "LEFT JOIN members m1 ON m1.chat_id=h.chat_id AND m1.user_id=h.challenger_id "
                "LEFT JOIN members m2 ON m2.chat_id=h.chat_id AND m2.user_id=h.target_id "
                "WHERE h.chat_id=? AND (h.challenger_id=? OR h.target_id=?) "
                "ORDER BY h.history_id DESC LIMIT 5",
                (chat_id, user_id, user_id),
            ).fetchall()
        return int(wins), int(losses), list(history)

    def create_duel(self, chat_id: int, challenger_id: int, target_id: int, category: str, stake: int) -> tuple[int | None, str | None]:
        now = datetime.now(timezone.utc)
        expires = now + timedelta(minutes=CHALLENGE_MINUTES)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE duels SET status='expired' WHERE chat_id=? AND status='pending' AND expires_at<=?",
                (chat_id, now.isoformat()),
            )
            if BOT_MODE == "improved":
                active = conn.execute(
                    "SELECT duel_id FROM duels WHERE chat_id=? AND status='pending' "
                    "AND (challenger_id IN (?, ?) OR target_id IN (?, ?)) LIMIT 1",
                    (chat_id, challenger_id, target_id, challenger_id, target_id),
                ).fetchone()
                if active:
                    conn.commit()
                    return None, "У тебе або суперника вже є активна дуель. Спочатку завершіть її."
            cur = conn.execute(
                "INSERT INTO duels(chat_id, challenger_id, target_id, category, stake, status, created_at, expires_at) "
                "VALUES(?, ?, ?, ?, ?, 'pending', ?, ?)",
                (chat_id, challenger_id, target_id, category, stake, now.isoformat(), expires.isoformat()),
            )
            duel_id = int(cur.lastrowid)
            conn.commit()
            return duel_id, None

    def get_duel(self, duel_id: int) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute("SELECT * FROM duels WHERE duel_id=?", (duel_id,)).fetchone()

    def decline_duel(self, duel_id: int, actor_id: int) -> tuple[bool, str]:
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            duel = conn.execute("SELECT * FROM duels WHERE duel_id=?", (duel_id,)).fetchone()
            if not duel or duel["status"] != "pending":
                conn.commit()
                return False, "Цей виклик уже неактивний."
            if int(duel["target_id"]) != actor_id:
                conn.commit()
                return False, "Відхилити виклик може тільки той, кому його адресовано."
            if duel["expires_at"] <= now:
                conn.execute("UPDATE duels SET status='expired' WHERE duel_id=?", (duel_id,))
                conn.commit()
                return False, "Час відповіді минув."
            conn.execute("UPDATE duels SET status='declined' WHERE duel_id=?", (duel_id,))
            conn.commit()
            return True, "Виклик відхилено."

    def finish_duel(self, duel_id: int, actor_id: int, winner_id: int) -> tuple[bool, str, sqlite3.Row | None]:
        now = datetime.now(timezone.utc).isoformat()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            duel = conn.execute("SELECT * FROM duels WHERE duel_id=?", (duel_id,)).fetchone()
            if not duel or duel["status"] != "pending":
                conn.commit()
                return False, "Цей виклик уже неактивний.", duel
            if int(duel["target_id"]) != actor_id:
                conn.commit()
                return False, "Прийняти виклик може тільки той, кому його адресовано.", duel
            if duel["expires_at"] <= now:
                conn.execute("UPDATE duels SET status='expired' WHERE duel_id=?", (duel_id,))
                conn.commit()
                return False, "Час відповіді минув. Створіть новий виклик.", duel

            chat_id = int(duel["chat_id"])
            challenger_id = int(duel["challenger_id"])
            target_id = int(duel["target_id"])
            category = str(duel["category"])
            stake = int(duel["stake"])

            rows = conn.execute(
                "SELECT user_id, cm FROM stats WHERE chat_id=? AND category=? AND user_id IN (?, ?)",
                (chat_id, category, challenger_id, target_id),
            ).fetchall()
            balances = {int(r["user_id"]): int(r["cm"]) for r in rows}
            if balances.get(challenger_id, 0) < stake or balances.get(target_id, 0) < stake:
                conn.execute("UPDATE duels SET status='cancelled' WHERE duel_id=?", (duel_id,))
                conn.commit()
                return False, "Дуель скасовано: в одного з учасників уже недостатньо балів для ставки.", duel

            loser_id = target_id if winner_id == challenger_id else challenger_id
            conn.execute(
                "UPDATE stats SET cm=cm-? WHERE chat_id=? AND user_id=? AND category=?",
                (stake, chat_id, loser_id, category),
            )
            conn.execute(
                "INSERT INTO stats(chat_id, user_id, category, cm) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(chat_id, user_id, category) DO UPDATE SET cm=cm+excluded.cm",
                (chat_id, winner_id, category, stake),
            )
            conn.execute("UPDATE duels SET status='finished' WHERE duel_id=?", (duel_id,))
            conn.execute(
                "INSERT INTO duel_history(chat_id, challenger_id, target_id, winner_id, category, stake, finished_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?)",
                (chat_id, challenger_id, target_id, winner_id, category, stake, now),
            )
            conn.commit()
            return True, "Дуель завершена.", duel


# Create the mount directory when running locally or in a container.
if DB_PATH != ":memory:":
    Path(DB_PATH).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

db = Database(DB_PATH)

def escape(value: str | None) -> str:
    return html.escape(value or "Учасник", quote=True)


def display_member(member: sqlite3.Row | None) -> str:
    if not member:
        return "Учасник"
    name = escape(str(member["full_name"]))
    username = member["username"]
    if username:
        return f"{name} (@{escape(str(username))})"
    return name


def local_day() -> str:
    return datetime.now(ZoneInfo("Europe/Berlin")).date().isoformat()


def roll_bonus() -> tuple[int, bool]:
    """Return the bonus amount and whether the 1% jackpot was won."""
    if secrets.randbelow(100) < JACKPOT_CHANCE_PERCENT:
        return JACKPOT_REWARD, True
    return secrets.randbelow(10) + 1, False


def age_gate_text() -> str:
    return (
        "🔞 <b>Перевірка віку</b>\n\n"
        "Цей ігровий бот призначений виключно для повнолітніх (18+). "
        "Щоб підтвердити вік, надішли команду <code>/confirm18</code>.\n"
        "Якщо тобі немає 18 років, надішли <code>/under18</code>. "
        "Усі сантиметри — умовні ігрові бали, не реальні вимірювання."
    )


def command_help_text() -> str:
    return (
        "👑 <b>Команди DavydGameBot</b>\n\n"
        "<b>Бонус</b>\n"
        "• <code>/bonus</code> — відкрити вибір категорії кнопками\n"
        "• <code>/add сиськи</code>, <code>/add жопа</code>, <code>/add член</code> — додати бонус напряму\n\n"
        "<b>Дуель</b>\n"
        "• <code>/duel</code> — відкрити вибір категорії дуелі\n"
        "• <code>/duel @username сиськи 5</code> — одразу кинути виклик\n"
        "• <code>/accept ID</code> — прийняти виклик; <code>/decline ID</code> — відхилити\n\n"
        "<b>Інші розділи</b>\n"
        "• <code>/top</code> — вибрати категорію рейтингу кнопками; або <code>/top сиськи</code>\n"
        "• <code>/profile</code> — твій профіль у цій групі\n"
        "• <code>/rules</code> — правила гри\n"
        "• <code>/menu</code> — показати цей список команд\n\n"
        "Головного меню з п'ятьма кнопками немає. Кнопки з'являються лише після відповідної команди.\n"
        "Усі сантиметри — умовні ігрові бали; ставки лише віртуальні."
    )


def top_categories_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Сиськи", callback_data="top:boobs"),
            InlineKeyboardButton(text="Жопа", callback_data="top:ass"),
            InlineKeyboardButton(text="Член", callback_data="top:dick"),
        ]
    ])


def bonus_categories_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Сиськи", callback_data="bonus:boobs"),
            InlineKeyboardButton(text="Жопа", callback_data="bonus:ass"),
            InlineKeyboardButton(text="Член", callback_data="bonus:dick"),
        ]
    ])


def duel_categories_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="Сиськи", callback_data="duelcat:boobs"),
            InlineKeyboardButton(text="Жопа", callback_data="duelcat:ass"),
            InlineKeyboardButton(text="Член", callback_data="duelcat:dick"),
        ]
    ])


async def authorize_message(message: Message) -> bool:
    user = message.from_user
    if not user:
        return False
    if not db.is_adult(user.id):
        if message.chat.type == "private":
            await message.answer(age_gate_text())
        else:
            link = (
                f"https://t.me/{bot_username}?start=verify"
                if bot_username else "відкрий бота в особистих повідомленнях"
            )
            await message.answer(
                "🔞 Спочатку підтверди вік 18+ в особистих повідомленнях: "
                f"{link}\nНадішли боту команду <code>/confirm18</code>."
            )
        return False
    db.upsert_member(message.chat.id, user.id, user.username, user.full_name)
    return True


def build_profile_text(chat_id: int, user_id: int, full_name: str) -> str:
    values = db.profile(chat_id, user_id)
    lines = [f"👤 <b>Профіль {escape(full_name)}</b>"]
    for key, label in CATEGORIES.items():
        lines.append(f"• {label}: <b>{values[key]} см</b>")
    wins, losses, history = db.duel_record(chat_id, user_id)
    lines.append(f"\n⚔️ Перемоги: <b>{wins}</b> | Поразки: <b>{losses}</b>")
    if BOT_MODE == "improved" and history:
        lines.append("\n<b>Останні дуелі:</b>")
        for item in history:
            opponent_id = int(
                item["target_id"] if int(item["challenger_id"]) == user_id
                else item["challenger_id"]
            )
            opponent = db.member(chat_id, opponent_id)
            outcome = "перемога" if int(item["winner_id"]) == user_id else "поразка"
            opponent_name = escape(str(opponent["full_name"])) if opponent else "Учасник"
            lines.append(
                f"• {CATEGORIES[item['category']]} — {outcome}, ставка {item['stake']} см "
                f"(суперник: {opponent_name})"
            )
    return "\n".join(lines)


def rules_text() -> str:
    if BOT_MODE == "classic":
        text = (
            "ℹ️ <b>Правила — класичний режим</b>\n\n"
            "1. Звичайний бонус — від 1 до 10 см; із шансом 1% випадає джекпот +100 см.\n"
            "2. Додавати можна без денного ліміту.\n"
            "3. Дуель: <code>/duel @username сиськи 5</code>.\n"
            "4. Суперник приймає або відхиляє виклик командами /accept ID або /decline ID.\n"
            "5. Обидва мають мати щонайменше стільки балів, скільки становить ставка.\n"
            "6. Переможець визначається випадково 50/50 та отримує ставку суперника."
        )
    else:
        text = (
            "ℹ️ <b>Правила — покращений режим</b>\n\n"
            "1. У кожній категорії можна отримати бонус один раз на день: зазвичай від 1 до 10 см.\n"
            "2. Є шанс 1% виграти джекпот +100 см замість звичайного бонусу.\n"
            "3. Дуель: <code>/duel @username сиськи 5</code>.\n"
            "4. Суперник має прийняти виклик командою /accept ID протягом 3 хвилин.\n"
            "5. Для відмови використай /decline ID.\n"
            "6. Переможець визначається кидками кубиків: найкращий результат із трьох раундів.\n"
            "7. Обидва гравці повинні мати достатньо балів для ставки.\n"
            "8. Не можна брати участь у кількох активних дуелях одночасно."
        )
    return text + "\n\nУсі сантиметри — умовні ігрові бали. Ставки лише віртуальні, без реальних грошей."


@router.message(CommandStart())
async def start_handler(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    if message.chat.type == "private" and not db.is_adult(user.id):
        await message.answer(age_gate_text(), reply_markup=ReplyKeyboardRemove())
        return
    if not await authorize_message(message):
        return
    intro = (
        f"Привіт! Це ігровий бот 18+ у режимі <b>{MODE_NAME}</b>.\n\n"
        "Постійної клавіатури та загального меню з кнопками немає.\n"
        "Викликай потрібний розділ окремою командою: /bonus, /duel, /top, /profile або /rules.\n"
        "Напиши /menu, щоб побачити всі команди. Статистика в кожній групі окрема."
    )
    # Clear the legacy reply keyboard from earlier versions; inline buttons are sent in chat.
    await message.answer(intro, reply_markup=ReplyKeyboardRemove())


@router.message(Command("confirm18"))
async def confirm_age_command(message: Message) -> None:
    if message.chat.type != "private" or not message.from_user:
        await message.answer("Підтвердження 18+ доступне лише в особистих повідомленнях із ботом.")
        return
    db.set_adult(message.from_user.id, True)
    db.upsert_member(
        message.chat.id, message.from_user.id,
        message.from_user.username, message.from_user.full_name
    )
    await message.answer(
        "✅ Вік підтверджено. Тепер додай бота до групи та використовуй /menu. "
        "Усі сантиметри — лише умовні ігрові бали.",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.message(Command("under18"))
async def under_age_command(message: Message) -> None:
    if not message.from_user:
        return
    db.set_adult(message.from_user.id, False)
    await message.answer("Доступ до цього бота дозволений лише повнолітнім (18+).", reply_markup=ReplyKeyboardRemove())


@router.message(Command("menu"))
@router.message(Command("help"))
@router.message(lambda message: bool(message.text) and message.text.strip().casefold() in {"менюшка", "меню"})
async def menu_command(message: Message) -> None:
    if await authorize_message(message):
        # Text-only command index. No global five-button menu is sent.
        await message.answer(command_help_text(), reply_markup=ReplyKeyboardRemove())


@router.message(Command("rules"))
async def rules_handler(message: Message) -> None:
    if await authorize_message(message):
        await message.answer(rules_text())


@router.message(Command("bonus"))
async def bonus_command(message: Message) -> None:
    if not await authorize_message(message):
        return
    await message.answer(
        "➕ <b>Обери категорію для бонусу:</b>\n"
        "Звичайний бонус — від 1 до 10 см; шанс джекпоту — 1% на +100 см.",
        reply_markup=bonus_categories_keyboard(),
    )


@router.message(Command("add"))
async def add_command(message: Message, command: CommandObject) -> None:
    if not await authorize_message(message) or not message.from_user:
        return
    raw_category = (command.args or "").strip().lower()
    category = ALIASES.get(raw_category)
    if not category:
        await message.answer(
            "➕ <b>Обери категорію для бонусу:</b>",
            reply_markup=bonus_categories_keyboard(),
        )
        return

    amount, jackpot = roll_bonus()
    chat_id = message.chat.id
    user_id = message.from_user.id
    if BOT_MODE == "improved":
        allowed, total = db.try_daily_add(chat_id, user_id, category, local_day(), amount)
        if not allowed:
            await message.answer(
                f"⏳ У категорії <b>{CATEGORIES[category]}</b> ти вже отримав бонус сьогодні. "
                "Спробуй після опівночі за німецьким часом."
            )
            return
    else:
        total = db.add_cm(chat_id, user_id, category, amount)

    if jackpot:
        result_title = "🎰 <b>ДЖЕКПОТ!</b>"
        result_detail = "Неймовірна удача — випало <b>+100 см</b>!"
    else:
        result_title = "🎉 <b>Бонус отримано!</b>"
        result_detail = f"Тобі випало <b>+{amount} см</b>."
    await message.answer(
        f"{result_title} {escape(message.from_user.full_name)}\n"
        f"{result_detail} Категорія: <b>{CATEGORIES[category]}</b>.\n"
        f"Тепер у тебе: <b>{total} см</b>."
    )


@router.message(Command("top"))
async def top_command(message: Message, command: CommandObject) -> None:
    if not await authorize_message(message):
        return
    raw_category = (command.args or "").strip().lower()
    category = ALIASES.get(raw_category)
    if not category:
        await message.answer(
            "🏆 <b>Обери категорію рейтингу:</b>",
            reply_markup=top_categories_keyboard(),
        )
        return
    rows = db.top(message.chat.id, category)
    if not rows:
        await message.answer(f"У категорії <b>{CATEGORIES[category]}</b> поки немає результатів.")
        return
    lines = [f"🏆 <b>ТОП групи — {CATEGORIES[category]}</b>"]
    medals = ["🥇", "🥈", "🥉"]
    for index, row in enumerate(rows, start=1):
        medal = medals[index - 1] if index <= 3 else f"{index}."
        name = escape(str(row["full_name"]))
        if row["username"]:
            name += f" (@{escape(str(row['username']))})"
        lines.append(f"{medal} {name} — <b>{row['cm']} см</b>")
    await message.answer("\n".join(lines))


@router.message(Command("profile"))
async def profile_handler(message: Message) -> None:
    if not await authorize_message(message) or not message.from_user:
        return
    await message.answer(build_profile_text(message.chat.id, message.from_user.id, message.from_user.full_name))


@router.message(Command("duel"))
async def duel_command(message: Message, command: CommandObject) -> None:
    if not await authorize_message(message) or not message.from_user:
        return
    if message.chat.type == "private":
        await message.answer("Дуелі доступні в групах, де додано бота.")
        return

    args = (command.args or "").split()
    target_id: int | None = None
    target_member: sqlite3.Row | None = None
    category: str | None = None
    stake: int | None = None
    pending_category = pending_duel_category.get((message.chat.id, message.from_user.id))

    if not args:
        await message.answer(
            "⚔️ <b>Обери категорію дуелі:</b>",
            reply_markup=duel_categories_keyboard(),
        )
        return

    try:
        if message.reply_to_message and message.reply_to_message.from_user and len(args) == 2:
            # Backward-compatible syntax: /duel 5 сиськи as a reply.
            target_user = message.reply_to_message.from_user
            target_id = target_user.id
            target_member = db.member(message.chat.id, target_id)
            stake = int(args[0])
            category = ALIASES.get(args[1].lower())
            if not target_member and db.is_adult(target_id):
                db.upsert_member(message.chat.id, target_id, target_user.username, target_user.full_name)
                target_member = db.member(message.chat.id, target_id)
        elif message.reply_to_message and message.reply_to_message.from_user and len(args) == 1 and pending_category:
            # Wizard syntax after /duel -> category button: reply to opponent with /duel 5.
            target_user = message.reply_to_message.from_user
            target_id = target_user.id
            target_member = db.member(message.chat.id, target_id)
            stake = int(args[0])
            category = pending_category
            if not target_member and db.is_adult(target_id):
                db.upsert_member(message.chat.id, target_id, target_user.username, target_user.full_name)
                target_member = db.member(message.chat.id, target_id)
        elif len(args) == 3:
            # Direct syntax always works, whether or not a category was selected first.
            username = args[0].lstrip("@")
            category = ALIASES.get(args[1].lower())
            stake = int(args[2])
            target_member = db.member_by_username(message.chat.id, username)
            if target_member:
                target_id = int(target_member["user_id"])
        elif len(args) == 2 and pending_category:
            # Wizard syntax after /duel -> category button: /duel @username 5.
            username = args[0].lstrip("@")
            category = pending_category
            stake = int(args[1])
            target_member = db.member_by_username(message.chat.id, username)
            if target_member:
                target_id = int(target_member["user_id"])
        else:
            raise ValueError
    except (ValueError, TypeError):
        await message.answer(
            "Формат команди: <code>/duel @username сиськи 5</code>.\n"
            "Або спочатку напиши /duel, обери категорію кнопкою, а потім: "
            "<code>/duel @username 5</code> чи відповіддю на повідомлення суперника <code>/duel 5</code>."
        )
        return

    if not category or stake is None or stake < 1:
        await message.answer("Вкажи категорію та ставку від 1 см. Наприклад: <code>/duel @username жопа 3</code>.")
        return
    if target_id is None or target_member is None:
        await message.answer("Не знайшов учасника. Він має підтвердити 18+ і хоча б раз скористатися ботом у цій групі.")
        return
    if target_id == message.from_user.id:
        await message.answer("Не можна викликати самого себе 🙂")
        return
    if not db.is_adult(target_id):
        await message.answer("Цей учасник ще не підтвердив вік 18+.")
        return

    challenger_balance = db.balance(message.chat.id, message.from_user.id, category)
    target_balance = db.balance(message.chat.id, target_id, category)
    if challenger_balance < stake:
        await message.answer(f"У тебе лише {challenger_balance} см у категорії {CATEGORIES[category]}. Ставка завелика.")
        return
    if target_balance < stake:
        await message.answer(f"У суперника лише {target_balance} см у категорії {CATEGORIES[category]}. Ставка завелика.")
        return

    duel_id, error = db.create_duel(message.chat.id, message.from_user.id, target_id, category, stake)
    if error:
        await message.answer(error)
        return
    pending_duel_category.pop((message.chat.id, message.from_user.id), None)
    await message.answer(
        f"⚔️ <b>Виклик на дуель №{duel_id}!</b>\n\n"
        f"{escape(message.from_user.full_name)} викликає {display_member(target_member)}.\n"
        f"Категорія: <b>{CATEGORIES[category]}</b>\nСтавка: <b>{stake} см</b> з кожного.\n\n"
        f"Переможець забере ставку суперника. Час на відповідь: {CHALLENGE_MINUTES} хв.\n"
        f"Прийняти: <code>/accept {duel_id}</code>\n"
        f"Відхилити: <code>/decline {duel_id}</code>"
    )


async def parse_duel_id(message: Message, command: CommandObject) -> int | None:
    raw = (command.args or "").strip()
    try:
        duel_id = int(raw)
        if duel_id > 0:
            return duel_id
    except ValueError:
        pass
    await message.answer("Вкажи номер дуелі. Наприклад: <code>/accept 12</code>.")
    return None


@router.message(Command("decline"))
async def decline_command(message: Message, command: CommandObject) -> None:
    if not await authorize_message(message) or not message.from_user:
        return
    duel_id = await parse_duel_id(message, command)
    if duel_id is None:
        return
    duel = db.get_duel(duel_id)
    if not duel or int(duel["chat_id"]) != message.chat.id:
        await message.answer("Дуель із таким номером у цій групі не знайдена.")
        return
    ok, result = db.decline_duel(duel_id, message.from_user.id)
    await message.answer(("❌ " if ok else "⚠️ ") + result)
    if ok:
        await message.answer(f"Виклик №{duel_id} відхилено.")


@router.message(Command("accept"))
async def accept_command(message: Message, command: CommandObject) -> None:
    if not await authorize_message(message) or not message.from_user:
        return
    duel_id = await parse_duel_id(message, command)
    if duel_id is None:
        return
    duel = db.get_duel(duel_id)
    if not duel or int(duel["chat_id"]) != message.chat.id:
        await message.answer("Дуель із таким номером у цій групі не знайдена.")
        return
    challenger_id = int(duel["challenger_id"])
    target_id = int(duel["target_id"])
    if message.from_user.id != target_id:
        await message.answer("Прийняти цей виклик може тільки користувач, якому він адресований.")
        return

    if BOT_MODE == "classic":
        winner_id = secrets.choice([challenger_id, target_id])
        details = "Випадковий результат 50/50."
    else:
        challenger_score = 0
        target_score = 0
        rounds: list[str] = []
        while challenger_score < 2 and target_score < 2:
            a = secrets.randbelow(6) + 1
            b = secrets.randbelow(6) + 1
            rounds.append(f"{a}:{b}")
            if a > b:
                challenger_score += 1
            elif b > a:
                target_score += 1
        winner_id = challenger_id if challenger_score > target_score else target_id
        details = f"Кубики (раунди): <code>{', '.join(rounds)}</code>."

    ok, result_text, fresh_duel = db.finish_duel(duel_id, message.from_user.id, winner_id)
    if not ok:
        await message.answer(result_text)
        return

    challenger_member = db.member(message.chat.id, challenger_id)
    target_member = db.member(message.chat.id, target_id)
    winner_member = db.member(message.chat.id, winner_id)
    loser_id = target_id if winner_id == challenger_id else challenger_id
    loser_member = db.member(message.chat.id, loser_id)
    category_label = CATEGORIES[str(duel["category"])]
    winner_total = db.balance(message.chat.id, winner_id, str(duel["category"]))
    loser_total = db.balance(message.chat.id, loser_id, str(duel["category"]))
    await message.answer(
        f"🏁 <b>Дуель №{duel_id} завершена!</b>\n\n"
        f"Переможець: <b>{display_member(winner_member)}</b> 🏆\n"
        f"Програв: {display_member(loser_member)}\n"
        f"Категорія: <b>{category_label}</b>\nСтавка: <b>{duel['stake']} см</b>\n"
        f"{details}\n\nБаланс переможця: <b>{winner_total} см</b>\n"
        f"Баланс другого гравця: <b>{loser_total} см</b>"
    )


@router.callback_query(F.data.startswith("bonus:"))
async def bonus_category_callback(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer()
        return
    if not db.is_adult(callback.from_user.id):
        await callback.answer("Спочатку підтверди вік 18+ у приватному чаті з ботом: /confirm18", show_alert=True)
        return
    if not isinstance(callback.message, Message):
        await callback.answer("Не вдалося додати бонус.", show_alert=True)
        return
    category = callback.data.split(":", 1)[1]
    if category not in CATEGORIES:
        await callback.answer("Невідома категорія.", show_alert=True)
        return

    user = callback.from_user
    chat_id = callback.message.chat.id
    db.upsert_member(chat_id, user.id, user.username, user.full_name)
    amount, jackpot = roll_bonus()
    if BOT_MODE == "improved":
        allowed, total = db.try_daily_add(chat_id, user.id, category, local_day(), amount)
        if not allowed:
            await callback.answer("Бонус у цій категорії вже отримано сьогодні.", show_alert=True)
            return
    else:
        total = db.add_cm(chat_id, user.id, category, amount)

    await callback.answer("Джекпот! +100 см" if jackpot else f"Бонус +{amount} см")
    result_title = "🎰 <b>ДЖЕКПОТ!</b>" if jackpot else "🎉 <b>Бонус отримано!</b>"
    result_detail = "Неймовірна удача — випало <b>+100 см</b>!" if jackpot else f"Тобі випало <b>+{amount} см</b>."
    await callback.message.answer(
        f"{result_title} {escape(user.full_name)}\n"
        f"{result_detail} Категорія: <b>{CATEGORIES[category]}</b>.\n"
        f"Тепер у тебе: <b>{total} см</b>."
    )


@router.callback_query(F.data.startswith("duelcat:"))
async def duel_category_callback(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer()
        return
    if not db.is_adult(callback.from_user.id):
        await callback.answer("Спочатку підтверди вік 18+ у приватному чаті з ботом: /confirm18", show_alert=True)
        return
    if not isinstance(callback.message, Message):
        await callback.answer("Не вдалося вибрати категорію.", show_alert=True)
        return
    category = callback.data.split(":", 1)[1]
    if category not in CATEGORIES:
        await callback.answer("Невідома категорія.", show_alert=True)
        return
    user = callback.from_user
    db.upsert_member(callback.message.chat.id, user.id, user.username, user.full_name)
    pending_duel_category[(callback.message.chat.id, user.id)] = category
    await callback.answer(f"Категорія: {CATEGORIES[category]}")
    await callback.message.answer(
        f"⚔️ Категорія дуелі: <b>{CATEGORIES[category]}</b>.\n\n"
        "Тепер виклич суперника одним зі способів:\n"
        f"• <code>/duel @username 5</code> — ставка 5 см у категорії «{CATEGORIES[category]}».\n"
        "• Або відповідай на повідомлення суперника командою <code>/duel 5</code>.\n\n"
        "Також можна використати повну команду без попереднього вибору категорії: "
        "<code>/duel @username сиськи 5</code>."
    )


@router.callback_query(F.data.startswith("top:"))
async def top_category_callback(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer()
        return
    if not db.is_adult(callback.from_user.id):
        await callback.answer("Спочатку підтверди вік 18+ у приватному чаті з ботом: /confirm18", show_alert=True)
        return
    if not isinstance(callback.message, Message):
        await callback.answer("Не вдалося відкрити рейтинг.", show_alert=True)
        return
    category = callback.data.split(":", 1)[1]
    if category not in CATEGORIES:
        await callback.answer("Невідома категорія.", show_alert=True)
        return
    user = callback.from_user
    db.upsert_member(callback.message.chat.id, user.id, user.username, user.full_name)
    rows = db.top(callback.message.chat.id, category)
    await callback.answer()
    if not rows:
        await callback.message.answer(f"У категорії <b>{CATEGORIES[category]}</b> поки немає результатів.")
        return
    lines = [f"🏆 <b>ТОП групи — {CATEGORIES[category]}</b>"]
    medals = ["🥇", "🥈", "🥉"]
    for index, row in enumerate(rows, start=1):
        medal = medals[index - 1] if index <= 3 else f"{index}."
        name = escape(str(row["full_name"]))
        if row["username"]:
            name += f" (@{escape(str(row['username']))})"
        lines.append(f"{medal} {name} — <b>{row['cm']} см</b>")
    await callback.message.answer("\n".join(lines))


# Ignore callbacks from obsolete keyboards that may remain in chat history.
@router.callback_query()
async def unknown_callback(callback: CallbackQuery) -> None:
    await callback.answer("Ця кнопка застаріла. Напиши /menu, щоб відкрити актуальне меню.", show_alert=True)


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задано BOT_TOKEN. Додай змінну BOT_TOKEN у Railway Variables.")
    db.init()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    global bot_username
    me = await bot.get_me()
    bot_username = me.username or ""

    commands = [
        BotCommand(command="start", description="Запустити бота"),
        BotCommand(command="menu", description="Список усіх команд (без кнопок)"),
        BotCommand(command="bonus", description="Вибрати категорію бонусу"),
        BotCommand(command="confirm18", description="Підтвердити вік 18+ у приваті"),
        BotCommand(command="under18", description="Відмовитися від доступу 18+"),
        BotCommand(command="add", description="Додати бонус або вибрати категорію"),
        BotCommand(command="top", description="Вибрати або показати рейтинг"),
        BotCommand(command="profile", description="Показати свій профіль"),
        BotCommand(command="duel", description="Викликати на дуель"),
        BotCommand(command="accept", description="Прийняти дуель за ID"),
        BotCommand(command="decline", description="Відхилити дуель за ID"),
        BotCommand(command="rules", description="Правила гри"),
    ]
    try:
        await bot.set_my_commands(commands)
    except Exception as exc:
        print(f"Не вдалося оновити список команд Telegram: {exc}")

    print(f"Бот @{bot_username} запущений у режимі: {MODE_NAME} (окремі команди + локальні inline-підменю; без головного меню)")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Бот зупинений.")
