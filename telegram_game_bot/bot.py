import logging
import os
import random
import sqlite3
from datetime import datetime
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

# ------------------------------------------------------------
# Налаштування
# ------------------------------------------------------------
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.sqlite3")
DAILY_LIMIT = 3
TIMEZONE = ZoneInfo("Europe/Berlin")

CATEGORIES = {
    "butt": {"title": "Жопа", "emoji": "🍑"},
    "breasts": {"title": "Сиськи", "emoji": "🍒"},
    "penis": {"title": "Член", "emoji": "🍆"},
}

CATEGORY_ALIASES = {
    "butt": "butt",
    "жопа": "butt",
    "попа": "butt",
    "🍑": "butt",
    "breasts": "breasts",
    "сиськи": "breasts",
    "груди": "breasts",
    "🍒": "breasts",
    "penis": "penis",
    "член": "penis",
    "🍆": "penis",
}

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


def today_key() -> str:
    """Повертає локальну дату за часовим поясом Німеччини."""
    return datetime.now(TIMEZONE).date().isoformat()


def connect_db() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    return connection


def init_db() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with connect_db() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS members (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                username TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, user_id)
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS stats (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                centimeters INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (chat_id, user_id, category)
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS daily_uses (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                uses INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (chat_id, user_id, day)
            )
            """
        )


def display_name(user) -> str:
    name = user.full_name or user.username or str(user.id)
    return name[:80]


def register_member(db: sqlite3.Connection, chat_id: int, user) -> None:
    db.execute(
        """
        INSERT INTO members (chat_id, user_id, display_name, username, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(chat_id, user_id) DO UPDATE SET
            display_name = excluded.display_name,
            username = excluded.username,
            updated_at = excluded.updated_at
        """,
        (
            chat_id,
            user.id,
            display_name(user),
            user.username,
            datetime.now(TIMEZONE).isoformat(timespec="seconds"),
        ),
    )


def get_total(db: sqlite3.Connection, chat_id: int, user_id: int) -> int:
    row = db.execute(
        "SELECT COALESCE(SUM(centimeters), 0) AS total FROM stats WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    ).fetchone()
    return int(row["total"] if row else 0)


def get_category_stats(db: sqlite3.Connection, chat_id: int, user_id: int) -> dict[str, int]:
    values = {key: 0 for key in CATEGORIES}
    rows = db.execute(
        "SELECT category, centimeters FROM stats WHERE chat_id=? AND user_id=?",
        (chat_id, user_id),
    ).fetchall()
    for row in rows:
        if row["category"] in values:
            values[row["category"]] = int(row["centimeters"])
    return values


def add_roll(chat_id: int, user, category: str) -> dict:
    """Атомарно перевіряє денний ліміт і додає сантиметри."""
    day = today_key()
    with connect_db() as db:
        db.execute("BEGIN IMMEDIATE")
        register_member(db, chat_id, user)

        usage = db.execute(
            "SELECT uses FROM daily_uses WHERE chat_id=? AND user_id=? AND day=?",
            (chat_id, user.id, day),
        ).fetchone()
        used = int(usage["uses"]) if usage else 0

        if used >= DAILY_LIMIT:
            db.commit()
            return {"limited": True, "used": used}

        jackpot = random.randint(1, 100) == 1
        gained = 100 if jackpot else random.randint(1, 10)

        db.execute(
            """
            INSERT INTO stats (chat_id, user_id, category, centimeters)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(chat_id, user_id, category)
            DO UPDATE SET centimeters = centimeters + excluded.centimeters
            """,
            (chat_id, user.id, category, gained),
        )
        db.execute(
            """
            INSERT INTO daily_uses (chat_id, user_id, day, uses)
            VALUES (?, ?, ?, 1)
            ON CONFLICT(chat_id, user_id, day)
            DO UPDATE SET uses = uses + 1
            """,
            (chat_id, user.id, day),
        )

        new_category_total = db.execute(
            "SELECT centimeters FROM stats WHERE chat_id=? AND user_id=? AND category=?",
            (chat_id, user.id, category),
        ).fetchone()["centimeters"]
        total = get_total(db, chat_id, user.id)
        db.commit()

    return {
        "limited": False,
        "used": used + 1,
        "gained": gained,
        "jackpot": jackpot,
        "category_total": int(new_category_total),
        "total": total,
    }


def make_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🍑 Жопа", callback_data="roll:butt"),
                InlineKeyboardButton("🍒 Сиськи", callback_data="roll:breasts"),
            ],
            [InlineKeyboardButton("🍆 Член", callback_data="roll:penis")],
            [
                InlineKeyboardButton("👤 Мій профіль", callback_data="show:profile"),
                InlineKeyboardButton("🏆 Топ групи", callback_data="show:top"),
            ],
        ]
    )


def achievement(total: int) -> str:
    if total >= 250:
        return "👑 Імператор сантиметрів"
    if total >= 100:
        return "🔥 Легенда групи"
    if total >= 50:
        return "💪 Ветеран"
    if total >= 10:
        return "⭐ Новачок"
    return "🌱 Початківець"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if user and chat:
        with connect_db() as db:
            register_member(db, chat.id, user)
    await update.effective_message.reply_text(
        "🎮 <b>Гра сантиметрів запущена!</b>\n\n"
        "Обирай категорію — і отримуй випадковий приріст від 1 до 10 см.\n"
        "🎰 Джекпот: шанс 1% отримати +100 см!\n"
        "⏳ Кожному гравцю доступно 3 спроби на день у цій групі.\n\n"
        "Команди: /profile, /top, /duel, /help",
        reply_markup=make_keyboard(),
        parse_mode="HTML",
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "📖 <b>Правила гри</b>\n\n"
        "• Натискай одну з трьох кнопок, щоб додати сантиметри до категорії.\n"
        "• Є 3 натискання на день на одного гравця в кожній групі.\n"
        "• Звичайний результат — від 1 до 10 см.\n"
        "• Шанс джекпоту — 1%, нагорода +100 см.\n\n"
        "<b>Команди</b>\n"
        "/profile — твоя статистика (або відповідай цією командою на повідомлення іншого гравця)\n"
        "/top — загальний рейтинг групи\n"
        "/top butt — рейтинг жопи\n"
        "/top breasts — рейтинг сісек\n"
        "/top penis — рейтинг члена\n"
        "/duel — виклик на дуель (відповідай командою на повідомлення суперника)\n"
        "/start — показати кнопки",
        parse_mode="HTML",
    )


async def roll_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    chat = update.effective_chat
    user = query.from_user
    if not chat:
        return

    action, _, category = (query.data or "").partition(":")
    if action != "roll" or category not in CATEGORIES:
        return

    result = add_roll(chat.id, user, category)
    if result["limited"]:
        await query.message.reply_text(
            f"⛔ {escape(display_name(user))}, сьогодні ти вже використав усі {DAILY_LIMIT} спроби.\n"
            "Нові спроби з’являться після опівночі за німецьким часом."
        )
        return

    item = CATEGORIES[category]
    if result["jackpot"]:
        headline = "🎰 <b>ДЖЕКПОТ!!!</b> Тобі випало +100 см!"
    else:
        headline = f"🎲 Тобі випало <b>+{result['gained']} см</b>!"

    remaining = DAILY_LIMIT - result["used"]
    text = (
        f"{item['emoji']} <b>{item['title']}</b>\n"
        f"{escape(display_name(user))}, {headline}\n\n"
        f"У цій категорії: <b>{result['category_total']} см</b>\n"
        f"Усього: <b>{result['total']} см</b>\n"
        f"Спроб залишилося сьогодні: <b>{remaining}</b>\n"
        f"Титул: {achievement(result['total'])}"
    )
    await query.message.reply_text(text, parse_mode="HTML")


async def profile_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    caller = update.effective_user
    if not message or not chat or not caller:
        return

    target = caller
    if message.reply_to_message and message.reply_to_message.from_user:
        target = message.reply_to_message.from_user

    with connect_db() as db:
        register_member(db, chat.id, target)
        values = get_category_stats(db, chat.id, target.id)
        total = sum(values.values())
        today = db.execute(
            "SELECT uses FROM daily_uses WHERE chat_id=? AND user_id=? AND day=?",
            (chat.id, target.id, today_key()),
        ).fetchone()
        used = int(today["uses"]) if today else 0

    lines = [
        f"👤 <b>Профіль: {escape(display_name(target))}</b>",
        "",
    ]
    for key, item in CATEGORIES.items():
        lines.append(f"{item['emoji']} {item['title']}: <b>{values[key]} см</b>")
    lines.extend(
        [
            "",
            f"📏 Загалом: <b>{total} см</b>",
            f"🎖 Титул: {achievement(total)}",
            f"🔋 Спроб використано сьогодні: <b>{used}/{DAILY_LIMIT}</b>",
        ]
    )
    await message.reply_text("\n".join(lines), parse_mode="HTML")


def get_leaderboard(chat_id: int, category: str | None = None, limit: int = 10) -> list[sqlite3.Row]:
    with connect_db() as db:
        if category:
            rows = db.execute(
                """
                SELECT m.user_id, m.display_name,
                       COALESCE(s.centimeters, 0) AS score
                FROM members m
                LEFT JOIN stats s
                  ON s.chat_id=m.chat_id AND s.user_id=m.user_id AND s.category=?
                WHERE m.chat_id=?
                ORDER BY score DESC, m.display_name COLLATE NOCASE ASC
                LIMIT ?
                """,
                (category, chat_id, limit),
            ).fetchall()
        else:
            rows = db.execute(
                """
                SELECT m.user_id, m.display_name,
                       COALESCE(SUM(s.centimeters), 0) AS score
                FROM members m
                LEFT JOIN stats s ON s.chat_id=m.chat_id AND s.user_id=m.user_id
                WHERE m.chat_id=?
                GROUP BY m.user_id, m.display_name
                ORDER BY score DESC, m.display_name COLLATE NOCASE ASC
                LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
    return rows


async def send_top(message, chat_id: int, category: str | None = None) -> None:
    rows = get_leaderboard(chat_id, category)
    if not rows:
        await message.reply_text("Поки що рейтинг порожній. Зроби перше натискання через /start!")
        return

    if category:
        item = CATEGORIES[category]
        heading = f"🏆 <b>Топ групи: {item['emoji']} {item['title']}</b>"
    else:
        heading = "🏆 <b>Загальний топ групи</b>"

    medals = ["🥇", "🥈", "🥉"]
    lines = [heading, ""]
    for index, row in enumerate(rows, start=1):
        medal = medals[index - 1] if index <= 3 else f"{index}."
        lines.append(f"{medal} {escape(row['display_name'])} — <b>{row['score']} см</b>")
    await message.reply_text("\n".join(lines), parse_mode="HTML")


async def top_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    message = update.effective_message
    if not chat or not message:
        return

    category = None
    if context.args:
        category = CATEGORY_ALIASES.get(context.args[0].lower())
        if not category:
            await message.reply_text("Вкажи: /top butt, /top breasts або /top penis. Або просто /top.")
            return
    await send_top(message, chat.id, category)


async def top_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    if update.effective_chat:
        await send_top(query.message, update.effective_chat.id)


async def duel_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    chat = update.effective_chat
    challenger = update.effective_user
    if not message or not chat or not challenger:
        return

    if not message.reply_to_message or not message.reply_to_message.from_user:
        await message.reply_text("Щоб почати дуель, відповідай командою /duel на повідомлення суперника.")
        return

    opponent = message.reply_to_message.from_user
    if opponent.is_bot or opponent.id == challenger.id:
        await message.reply_text("З цим суперником дуель не вийде. Обери іншого учасника групи 🙂")
        return

    with connect_db() as db:
        register_member(db, chat.id, challenger)
        register_member(db, chat.id, opponent)
        challenger_total = get_total(db, chat.id, challenger.id)
        opponent_total = get_total(db, chat.id, opponent.id)

    challenger_power = challenger_total + random.randint(1, 20)
    opponent_power = opponent_total + random.randint(1, 20)
    if challenger_power == opponent_power:
        result = "🤝 Нічия! Сили рівні."
    elif challenger_power > opponent_power:
        result = f"🏅 Переміг {escape(display_name(challenger))}!"
    else:
        result = f"🏅 Переміг {escape(display_name(opponent))}!"

    await message.reply_text(
        "⚔️ <b>ДУЕЛЬ ГРУПИ</b>\n\n"
        f"{escape(display_name(challenger))}: {challenger_total} + 🎲 = <b>{challenger_power}</b>\n"
        f"{escape(display_name(opponent))}: {opponent_total} + 🎲 = <b>{opponent_power}</b>\n\n"
        f"{result}",
        parse_mode="HTML",
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Помилка під час обробки оновлення: %s", context.error, exc_info=context.error)


def main() -> None:
    if not TOKEN:
        raise RuntimeError(
            "Не знайдено TELEGRAM_BOT_TOKEN. Додай токен у змінні середовища хостингу."
        )

    init_db()
    application = Application.builder().token(TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("profile", profile_command))
    application.add_handler(CommandHandler("top", top_command))
    application.add_handler(CommandHandler("duel", duel_command))
    application.add_handler(CallbackQueryHandler(roll_button, pattern=r"^roll:"))
    application.add_handler(CallbackQueryHandler(top_button, pattern=r"^show:top$"))
    application.add_handler(CallbackQueryHandler(profile_button, pattern=r"^show:profile$"))
    application.add_error_handler(error_handler)

    logger.info("Бот запущений. База даних: %s", DB_PATH)
    application.run_polling(allowed_updates=Update.ALL_TYPES)


async def profile_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    chat = update.effective_chat
    if chat:
        # Профіль показується користувачу, який натиснув кнопку.
        user = query.from_user
        with connect_db() as db:
            register_member(db, chat.id, user)
            values = get_category_stats(db, chat.id, user.id)
            total = sum(values.values())
            today = db.execute(
                "SELECT uses FROM daily_uses WHERE chat_id=? AND user_id=? AND day=?",
                (chat.id, user.id, today_key()),
            ).fetchone()
            used = int(today["uses"]) if today else 0
        lines = [f"👤 <b>Профіль: {escape(display_name(user))}</b>", ""]
        for key, item in CATEGORIES.items():
            lines.append(f"{item['emoji']} {item['title']}: <b>{values[key]} см</b>")
        lines.extend(
            [
                "",
                f"📏 Загалом: <b>{total} см</b>",
                f"🎖 Титул: {achievement(total)}",
                f"🔋 Спроб використано сьогодні: <b>{used}/{DAILY_LIMIT}</b>",
            ]
        )
        await query.message.reply_text("\n".join(lines), parse_mode="HTML")

if __name__ == "__main__":
    main()
