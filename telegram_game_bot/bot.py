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

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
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


db = Database(DB_PATH)


def main_inline_keyboard() -> InlineKeyboardMarkup:
    """Persistent menu attached to a bot message, not to the typing area."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="➕ Додати", callback_data="menu:add"),
            InlineKeyboardButton(text="🏆 ТОП", callback_data="menu:top"),
        ],
        [
            InlineKeyboardButton(text="⚔️ Дуель", callback_data="menu:duel"),
            InlineKeyboardButton(text="👤 Профіль", callback_data="menu:profile"),
        ],
        [InlineKeyboardButton(text="ℹ️ Правила", callback_data="menu:rules")],
    ])


async def send_group_menu(message: Message, *, clear_legacy_keyboard: bool = True) -> None:
    """Remove any old reply keyboard, then show the inline menu under a bot message."""
    if clear_legacy_keyboard:
        await message.answer(
            "✅ Стару клавіатуру біля поля вводу прибрано. Меню тепер буде під повідомленням бота.",
            reply_markup=ReplyKeyboardRemove(),
        )
    await message.answer(
        "👑 <b>Меню гри</b>\nОбери потрібну дію:",
        reply_markup=main_inline_keyboard(),
    )


def age_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Мені є 18 років", callback_data="age:yes")],
        [InlineKeyboardButton(text="Мені немає 18", callback_data="age:no")],
    ])


def category_keyboard(prefix: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=CATEGORIES["boobs"], callback_data=f"{prefix}:boobs"),
         InlineKeyboardButton(text=CATEGORIES["ass"], callback_data=f"{prefix}:ass"),
         InlineKeyboardButton(text=CATEGORIES["dick"], callback_data=f"{prefix}:dick")]
    ])


def duel_keyboard(duel_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Прийняти", callback_data=f"duel:accept:{duel_id}"),
         InlineKeyboardButton(text="❌ Відхилити", callback_data=f"duel:decline:{duel_id}")]
    ])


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
        "Підтверди, що тобі виповнилося 18 років. Усі сантиметри в боті — "
        "умовні ігрові бали, а не реальні вимірювання."
    )


async def authorize_message(message: Message) -> bool:
    user = message.from_user
    if not user:
        return False
    if not db.is_adult(user.id):
        if message.chat.type == "private":
            await message.answer(age_gate_text(), reply_markup=age_keyboard())
        else:
            link = f"https://t.me/{bot_username}?start=verify" if bot_username else "відкрий бота в особистих повідомленнях"
            await message.answer(
                f"🔞 Спочатку підтверди вік 18+ в особистих повідомленнях: {link}"
            )
        return False
    db.upsert_member(message.chat.id, user.id, user.username, user.full_name)
    return True


async def authorize_callback(callback: CallbackQuery) -> bool:
    user = callback.from_user
    if not callback.message:
        await callback.answer("Повідомлення недоступне.", show_alert=True)
        return False
    if not db.is_adult(user.id):
        await callback.answer("Спочатку підтверди вік 18+ в особистих повідомленнях із ботом.", show_alert=True)
        return False
    db.upsert_member(callback.message.chat.id, user.id, user.username, user.full_name)
    return True


async def show_top(message: Message) -> None:
    await message.answer("🏆 <b>Обери категорію для рейтингу:</b>", reply_markup=category_keyboard("top"))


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
            opponent_id = int(item["target_id"] if int(item["challenger_id"]) == user_id else item["challenger_id"])
            opponent = db.member(chat_id, opponent_id)
            outcome = "перемога" if int(item["winner_id"]) == user_id else "поразка"
            lines.append(
                f"• {CATEGORIES[item['category']]} — {outcome}, ставка {item['stake']} см "
                f"(суперник: {escape(opponent['full_name']) if opponent else 'Учасник'})"
            )
    return "\n".join(lines)


async def show_profile(message: Message) -> None:
    user = message.from_user
    if user:
        await message.answer(build_profile_text(message.chat.id, user.id, user.full_name))


@router.message(CommandStart())
async def start_handler(message: Message) -> None:
    if message.chat.type == "private":
        if not db.is_adult(message.from_user.id):
            await message.answer(age_gate_text(), reply_markup=age_keyboard())
            return
        db.upsert_member(message.chat.id, message.from_user.id, message.from_user.username, message.from_user.full_name)
        await message.answer(
            f"Привіт! Це ігровий бот 18+ у режимі <b>{MODE_NAME}</b>.\n\n"
            "Додай мене до групи, щоб вести спільний рейтинг і грати в дуелі. "
            "Статистика в кожній групі окрема.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return
    if not await authorize_message(message):
        return
    await send_group_menu(message, clear_legacy_keyboard=True)


@router.callback_query(F.data == "age:yes")
async def age_yes(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer("Підтвердження доступне в особистих повідомленнях.", show_alert=True)
        return
    db.set_adult(callback.from_user.id, True)
    db.upsert_member(callback.message.chat.id, callback.from_user.id, callback.from_user.username, callback.from_user.full_name)
    await callback.answer("Вік підтверджено.")
    await callback.message.answer(
        "✅ Доступ активовано. Пам’ятай: це лише гра з умовними балами. Меню можна відкрити командою /menu.",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.callback_query(F.data == "age:no")
async def age_no(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer("Ця дія доступна в особистих повідомленнях.", show_alert=True)
        return
    db.set_adult(callback.from_user.id, False)
    await callback.answer("Доступ не надано.", show_alert=True)
    await callback.message.answer("Доступ до цього бота дозволений лише повнолітнім.")


@router.message(Command("menu"))
async def menu_command(message: Message) -> None:
    if await authorize_message(message):
        await send_group_menu(message, clear_legacy_keyboard=True)


@router.message(Command("hide"))
async def hide_menu_command(message: Message) -> None:
    await message.answer(
        "Меню тепер розташоване під повідомленням бота. Його можна використовувати, "
        "не відкриваючи клавіатуру біля поля вводу.",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.callback_query(F.data.startswith("menu:"))
async def main_menu_callback(callback: CallbackQuery) -> None:
    if not await authorize_callback(callback):
        return
    if not callback.message:
        return

    action = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id
    user = callback.from_user

    if action == "add":
        await callback.message.answer(
            "➕ <b>Що будемо прокачувати?</b>",
            reply_markup=category_keyboard("add"),
        )
    elif action == "top":
        await callback.message.answer(
            "🏆 <b>Обери категорію для рейтингу:</b>",
            reply_markup=category_keyboard("top"),
        )
    elif action == "profile":
        await callback.message.answer(build_profile_text(chat_id, user.id, user.full_name))
    elif action == "duel":
        await callback.message.answer(
            "⚔️ <b>Як викликати на дуель</b>\n\n"
            "Напиши в групі команду у форматі:\n"
            "<code>/duel @username сиськи 5</code>\n\n"
            "Замість «сиськи» можна вказати «жопа» або «член». "
            "Число в кінці — ставка в сантиметрах. Суперник має хоча б раз скористатися ботом у цій групі."
        )
    elif action == "rules":
        await callback.message.answer(rules_text())
    else:
        await callback.answer("Невідома дія меню.", show_alert=True)
        return

    await callback.answer()


def rules_text() -> str:
    if BOT_MODE == "classic":
        text = (
            "ℹ️ <b>Правила — класичний режим</b>\n\n"
            "1. Звичайний бонус — від 1 до 10 см; із шансом 1% випадає джекпот +100 см.\n"
            "2. Додавати можна без денного ліміту.\n"
            "3. Для дуелі напиши: <code>/duel @username сиськи 5</code>.\n"
            "4. Суперник приймає або відхиляє виклик кнопкою. Переможець визначається випадково.\n"
            "5. Обидва мають мати щонайменше стільки балів, скільки становить ставка.\n"
            "6. Переможець отримує ставку, у суперника вона віднімається."
        )
    else:
        text = (
            "ℹ️ <b>Правила — покращений режим</b>\n\n"
            "1. У кожній категорії можна отримати бонус один раз на день: зазвичай від 1 до 10 см.\n"
            "2. Є шанс 1% виграти джекпот +100 см замість звичайного бонусу.\n"
            "3. Для дуелі напиши: <code>/duel @username сиськи 5</code>.\n"
            "4. Суперник має прийняти виклик протягом 3 хвилин.\n"
            "5. Переможець визначається чесним кидком кубиків: найкращий результат із трьох раундів.\n"
            "6. Обидва гравці повинні мати достатньо балів для ставки.\n"
            "7. Не можна брати участь у кількох активних дуелях одночасно.\n"
            "8. Є профіль, історія дуелей і рейтинг окремо для кожної групи."
        )
    return text + "\n\nУсі сантиметри — умовні ігрові бали. Ставки лише віртуальні, без реальних грошей."


@router.message(Command("rules"))
@router.message(F.text == "ℹ️ Правила")
async def rules_handler(message: Message) -> None:
    if await authorize_message(message):
        await message.answer(rules_text())


@router.message(F.text == "➕ Додати")
async def add_menu(message: Message) -> None:
    if await authorize_message(message):
        await message.answer("➕ <b>Що будемо прокачувати?</b>", reply_markup=category_keyboard("add"))


@router.callback_query(F.data.startswith("add:"))
async def add_callback(callback: CallbackQuery) -> None:
    if not await authorize_callback(callback):
        return
    if not callback.message:
        return
    category = callback.data.split(":", 1)[1]
    if category not in CATEGORIES:
        await callback.answer("Невідома категорія.", show_alert=True)
        return
    amount, jackpot = roll_bonus()
    chat_id = callback.message.chat.id
    user_id = callback.from_user.id
    if BOT_MODE == "improved":
        allowed, total = db.try_daily_add(chat_id, user_id, category, local_day(), amount)
        if not allowed:
            await callback.answer("У цій категорії ти вже отримав бонус сьогодні.", show_alert=True)
            return
    else:
        total = db.add_cm(chat_id, user_id, category, amount)
    if jackpot:
        await callback.answer("🎰 ДЖЕКПОТ! +100 см!", show_alert=True)
        result_title = "🎰 <b>ДЖЕКПОТ!</b>"
        result_detail = "Тобі неймовірно пощастило — випало <b>+100 см</b>!"
    else:
        await callback.answer(f"+{amount} см!")
        result_title = "🎉 <b>Бонус отримано!</b>"
        result_detail = f"Тобі випало <b>+{amount} см</b>."
    await callback.message.answer(
        f"{result_title} {escape(callback.from_user.full_name)}\n"
        f"{result_detail} Категорія: <b>{CATEGORIES[category]}</b>.\n"
        f"Тепер у тебе: <b>{total} см</b>."
    )


@router.message(F.text == "🏆 ТОП")
@router.message(Command("top"))
async def top_menu(message: Message) -> None:
    if await authorize_message(message):
        await show_top(message)


@router.callback_query(F.data.startswith("top:"))
async def top_callback(callback: CallbackQuery) -> None:
    if not await authorize_callback(callback):
        return
    if not callback.message:
        return
    category = callback.data.split(":", 1)[1]
    if category not in CATEGORIES:
        await callback.answer("Невідома категорія.", show_alert=True)
        return
    rows = db.top(callback.message.chat.id, category)
    if not rows:
        await callback.message.answer(f"У категорії <b>{CATEGORIES[category]}</b> поки немає результатів.")
    else:
        lines = [f"🏆 <b>ТОП групи — {CATEGORIES[category]}</b>"]
        medals = ["🥇", "🥈", "🥉"]
        for index, row in enumerate(rows, start=1):
            medal = medals[index - 1] if index <= 3 else f"{index}."
            name = escape(str(row["full_name"]))
            username = row["username"]
            if username:
                name += f" (@{escape(str(username))})"
            lines.append(f"{medal} {name} — <b>{row['cm']} см</b>")
        await callback.message.answer("\n".join(lines))
    await callback.answer()


@router.message(F.text == "👤 Профіль")
@router.message(Command("profile"))
async def profile_handler(message: Message) -> None:
    if await authorize_message(message):
        await show_profile(message)


@router.message(F.text == "⚔️ Дуель")
async def duel_help(message: Message) -> None:
    if not await authorize_message(message):
        return
    await message.answer(
        "⚔️ <b>Як викликати на дуель</b>\n\n"
        "Напиши в групі команду у форматі:\n"
        "<code>/duel @username сиськи 5</code>\n\n"
        "Замість «сиськи» можна вказати «жопа» або «член». "
        "Число в кінці — ставка в сантиметрах. Суперник має хоча б раз скористатися ботом у цій групі."
    )


@router.message(Command("duel"))
async def duel_command(message: Message, command: CommandObject) -> None:
    if not await authorize_message(message):
        return
    if message.chat.type == "private":
        await message.answer("Дуелі доступні в групах, де додано бота.")
        return

    args = (command.args or "").split()
    target_id: int | None = None
    target_member: sqlite3.Row | None = None
    category: str | None = None
    stake: int | None = None

    try:
        if message.reply_to_message and message.reply_to_message.from_user and len(args) == 2:
            target_user = message.reply_to_message.from_user
            target_id = target_user.id
            target_member = db.member(message.chat.id, target_id)
            stake = int(args[0])
            category = ALIASES.get(args[1].lower())
            if not target_member and db.is_adult(target_id):
                db.upsert_member(message.chat.id, target_id, target_user.username, target_user.full_name)
                target_member = db.member(message.chat.id, target_id)
        elif len(args) == 3:
            username = args[0].lstrip("@")
            category = ALIASES.get(args[1].lower())
            stake = int(args[2])
            target_member = db.member_by_username(message.chat.id, username)
            if target_member:
                target_id = int(target_member["user_id"])
        else:
            raise ValueError
    except (ValueError, TypeError):
        await message.answer(
            "Формат команди:\n<code>/duel @username сиськи 5</code>\n"
            "Або відповіддю на повідомлення суперника: <code>/duel 5 сиськи</code>."
        )
        return

    if not category or category not in CATEGORIES or stake is None or stake < 1:
        await message.answer("Вкажи категорію та ставку від 1 см. Наприклад: <code>/duel @username жопа 3</code>.")
        return
    if target_id is None or target_member is None:
        await message.answer("Не знайшов цього учасника. Він має підтвердити 18+ і хоча б раз скористатися ботом у цій групі.")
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
    challenger = escape(message.from_user.full_name)
    target_name = display_member(target_member)
    await message.answer(
        f"⚔️ <b>Виклик на дуель!</b>\n\n"
        f"{challenger} викликає {target_name}.\n"
        f"Категорія: <b>{CATEGORIES[category]}</b>\n"
        f"Ставка: <b>{stake} см</b> з кожного.\n\n"
        f"Переможець забере ставку суперника. Час на відповідь: {CHALLENGE_MINUTES} хв.",
        reply_markup=duel_keyboard(duel_id),
    )


@router.callback_query(F.data.startswith("duel:"))
async def duel_callback(callback: CallbackQuery) -> None:
    if not await authorize_callback(callback):
        return
    if not callback.message:
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await callback.answer("Некоректний виклик.", show_alert=True)
        return
    action, duel_id_text = parts[1], parts[2]
    try:
        duel_id = int(duel_id_text)
    except ValueError:
        await callback.answer("Некоректний виклик.", show_alert=True)
        return
    duel = db.get_duel(duel_id)
    if not duel:
        await callback.answer("Виклик не знайдено.", show_alert=True)
        return
    if int(duel["chat_id"]) != callback.message.chat.id:
        await callback.answer("Цей виклик з іншої групи.", show_alert=True)
        return

    if action == "decline":
        ok, text = db.decline_duel(duel_id, callback.from_user.id)
        await callback.answer(text, show_alert=not ok)
        if ok:
            await callback.message.edit_reply_markup(reply_markup=None)
            await callback.message.answer(f"❌ {escape(callback.from_user.full_name)} відхилив дуель.")
        return

    if action != "accept":
        await callback.answer("Невідома дія.", show_alert=True)
        return

    challenger_id = int(duel["challenger_id"])
    target_id = int(duel["target_id"])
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

    ok, result_text, fresh_duel = db.finish_duel(duel_id, callback.from_user.id, winner_id)
    await callback.answer(result_text, show_alert=not ok)
    if not ok:
        if result_text.startswith("Відхилити") or result_text.startswith("Прийняти"):
            return
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(result_text)
        return

    await callback.message.edit_reply_markup(reply_markup=None)
    challenger_member = db.member(callback.message.chat.id, challenger_id)
    target_member = db.member(callback.message.chat.id, target_id)
    winner_member = db.member(callback.message.chat.id, winner_id)
    loser_id = target_id if winner_id == challenger_id else challenger_id
    loser_member = db.member(callback.message.chat.id, loser_id)
    category_label = CATEGORIES[str(duel["category"])]
    winner_total = db.balance(callback.message.chat.id, winner_id, str(duel["category"]))
    loser_total = db.balance(callback.message.chat.id, loser_id, str(duel["category"]))
    await callback.message.answer(
        f"🏁 <b>Дуель завершена!</b>\n\n"
        f"Переможець: <b>{display_member(winner_member)}</b> 🏆\n"
        f"Програв: {display_member(loser_member)}\n"
        f"Категорія: <b>{category_label}</b>\n"
        f"Ставка: <b>{duel['stake']} см</b>\n"
        f"{details}\n\n"
        f"Баланс переможця: <b>{winner_total} см</b>\n"
        f"Баланс другого гравця: <b>{loser_total} см</b>"
    )


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Не задано BOT_TOKEN. Створи .env за прикладом .env.example")
    db.init()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    global bot_username
    me = await bot.get_me()
    bot_username = me.username or ""
    print(f"Бот @{bot_username} запущений у режимі: {MODE_NAME}")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("Бот зупинений.")
