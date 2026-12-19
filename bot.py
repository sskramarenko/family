# -*- coding: utf-8 -*-
"""
Семейный бот для чата «Моя семья и другие звери».

Умеет:
  • игру «5 букв»
  • викторину «Кто это сказал?» по архиву чата
  • машину времени («что было год назад»)
  • анекдоты и вопрос дня для разговора
  • добрый стёб: изредка комментирует происходящее
  • напоминания: дни рождения и личные «напомни мне»
  • подпинывает чат, если все замолчали

Запуск: положите токен в token.txt рядом с этим файлом и запустите python bot.py
"""

import asyncio
import base64
import json
import logging
import os
import random
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError
from aiogram.filters import Command, CommandStart
from aiogram.types import (CallbackQuery, ErrorEvent, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)

# ---------------------------------------------------------------- настройки

MAX_ATTEMPTS = 8           # попыток на слово в «5 букв»
NO_DOUBLE_TURN = True      # нельзя ходить два раза подряд
STRICT_DICTIONARY = True   # принимать только слова из словаря
MORNING_HOUR = 12          # час ежедневного поста (пик активности чата)
BIRTHDAY_WARNING_DAYS = 3  # за сколько дней напоминать о дне рождения
QUIET_HOURS = 5           # время без сообщений от участников
QUIET_START = 10          # МСК, включительно
QUIET_END = 22            # МСК, не включая 22:00
BANTER_DAILY_MAX = 3       # максимум реакций в день на чат
BANTER_COOLDOWN_MIN = 40   # не чаще, чем раз в N минут
FAMILY_DAD_ID = os.getenv("FAMILY_DAD_ID", "").strip()
FAMILY_DAD_LINE = "А Хатя это согласовала?"

BIRTHDAYS = {
    "11.01": "Алисы",
    "27.01": "тёти Марины",
    "09.02": "Александра",
    "18.02": "Киры",
    "30.03": "Марины (Димина жена)",
    "25.07": "Димы",
    "20.08": "Сергея",
    "22.09": "Кати",
    "08.12": "папы (Сергей Борисович)",
}

# Бот отвечает только в этих чатах (id через запятую в переменной ALLOWED_CHATS).
# Пока список пуст, бот работает везде — узнайте id командой /chatid и заполните переменную.
ALLOWED_CHATS = {int(x) for x in os.getenv("ALLOWED_CHATS", "").replace(" ", "").split(",")
                 if x.lstrip("-").isdigit()}

MSK = timezone(timedelta(hours=3))
BASE_DIR = Path(__file__).resolve().parent
STATE_FILE_OVERRIDE = os.getenv("FAMILY_STATE_FILE", "").strip()
DATA_FILE = Path(STATE_FILE_OVERRIDE) if STATE_FILE_OVERRIDE else BASE_DIR / "data.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("family-bot")


def now_msk() -> datetime:
    return datetime.now(MSK)

# ---------------------------------------------------------------- данные


def load_words(name: str) -> list[str]:
    words = (BASE_DIR / name).read_text(encoding="utf-8").split()
    return [w.strip().lower().replace("ё", "е") for w in words if len(w.strip()) == 5]


SALT = b"oushen-aeroport-2026"


def _fernet(password: str):
    """Ключ шифрования из пароля."""
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=SALT, iterations=200_000)
    return Fernet(base64.urlsafe_b64encode(kdf.derive(password.encode())))


def load_json(name: str, default):
    """Читает файл. Если рядом лежит зашифрованный .enc — расшифровывает ключом DATA_KEY."""
    path = BASE_DIR / name
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning("Не удалось прочитать %s: %s", name, e)
            return default

    enc = BASE_DIR / (name + ".enc")
    key = os.getenv("DATA_KEY", "").strip()
    if enc.exists():
        if not key:
            log.warning("Есть %s.enc, но не задан DATA_KEY — данные не расшифровать", name)
            return default
        try:
            return json.loads(_fernet(key).decrypt(enc.read_bytes()).decode("utf-8"))
        except Exception as e:
            log.warning("Не удалось расшифровать %s.enc: %s (неверный DATA_KEY?)", name, e)
            return default

    log.warning("Файл %s не найден — часть функций будет отключена", name)
    return default


SECRET_WORDS = load_words("words_secret.txt")
ALLOWED_WORDS = set(load_words("words_all.txt")) | set(SECRET_WORDS)
QUOTES_DATA = load_json("quotes.json", {"players": [], "quotes": []})
QUOTES = QUOTES_DATA.get("quotes", [])
PLAYERS = QUOTES_DATA.get("players", [])
ARCHIVE = load_json("archive.json", {})
FUN = load_json("jokes.json", {"jokes": [], "questions": []})
JOKES = FUN.get("jokes", [])
QUESTIONS = FUN.get("questions", [])

WORD_RE = re.compile(r"^[а-яё]{5}$", re.IGNORECASE)
ALPHABET = "абвгдежзийклмнопрстуфхцчшщъыьэюя"
RANK = {"⬛": 1, "🟨": 2, "🟩": 3}

# ---------------------------------------------------------------- хранилище

DEFAULT_DATA = {
    "scores": {},         # «5 букв»
    "quiz_scores": {},    # викторина
    "reminders": [],      # напоминания «напомни мне»
    "banter": {},         # чат -> включён ли стёб
    "last_msg": {},       # чат -> когда последний раз писали
    "quiet_posted_for": {},  # чат -> отметка активности, уже получившая реплику
    "quiet_recent": {},      # чат -> последние реплики после затишья
    "morning_chats": [],  # чаты с ежедневным постом
    "users": {},          # user_id -> имя (для личных сообщений о ДР)
    "last_morning": "",
    "last_birthday": "",
}

data: dict = dict(DEFAULT_DATA)


def load_data() -> None:
    global data
    if STATE_FILE_OVERRIDE:
        # Do not silently start empty if the configured migration file is missing or invalid.
        try:
            stored = json.loads(DATA_FILE.read_text(encoding="utf-8-sig"))
            if not isinstance(stored, dict):
                raise ValueError("state must be a JSON object")
        except (OSError, ValueError) as exc:
            raise RuntimeError("Cannot load FAMILY_STATE_FILE; check the state backup and path") from exc
    else:
        stored = load_json("data.json", {})
    data = {**DEFAULT_DATA, **stored}


def save_data() -> None:
    try:
        temp_file = DATA_FILE.with_name(DATA_FILE.name + ".tmp")
        temp_file.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        temp_file.replace(DATA_FILE)
    except Exception as e:
        log.warning("Не удалось сохранить данные: %s", e)


def add_points(table: str, chat_id: int, user_id: int, name: str, points: int) -> int:
    chat = data[table].setdefault(str(chat_id), {})
    rec = chat.setdefault(str(user_id), {"name": name, "points": 0, "wins": 0})
    rec["name"] = name
    rec["points"] += points
    rec["wins"] = rec.get("wins", 0) + 1
    save_data()
    return rec["points"]


def scoreboard(table: str, chat_id: int, title: str) -> str:
    chat = data[table].get(str(chat_id), {})
    if not chat:
        return "Счёт пока пустой."
    rows = sorted(chat.values(), key=lambda r: -r["points"])
    medals = ["🥇", "🥈", "🥉"]
    lines = [f"<b>{title}</b>\n"]
    for i, r in enumerate(rows):
        mark = medals[i] if i < len(medals) else "▫️"
        lines.append(f"{mark} {r['name']} — <b>{r['points']}</b>")
    return "\n".join(lines)


def remember_user(message: Message) -> None:
    u = message.from_user
    if not u or u.is_bot:
        return
    name = u.first_name or u.username or "Игрок"
    if data["users"].get(str(u.id)) != name:
        data["users"][str(u.id)] = name
        save_data()


def display_name(message: Message) -> str:
    u = message.from_user
    return u.first_name or u.username or "Игрок"

# ---------------------------------------------------------------- «5 букв»


@dataclass
class Game:
    secret: str
    guesses: list[tuple[str, str, str]] = field(default_factory=list)
    last_player: int | None = None
    finished: bool = False


games: dict[int, Game] = {}


def compare(guess: str, secret: str) -> str:
    result = ["⬛"] * 5
    rest: dict[str, int] = {}
    for i, ch in enumerate(guess):
        if ch == secret[i]:
            result[i] = "🟩"
        else:
            rest[secret[i]] = rest.get(secret[i], 0) + 1
    for i, ch in enumerate(guess):
        if result[i] == "🟩":
            continue
        if rest.get(ch, 0) > 0:
            result[i] = "🟨"
            rest[ch] -= 1
    return "".join(result)


def render_board(game: Game) -> str:
    lines = [f"{p}  <b>{w.upper()}</b>  <i>{n}</i>" for w, p, n in game.guesses]
    lines.append(f"\nОсталось попыток: <b>{MAX_ATTEMPTS - len(game.guesses)}</b>")
    return "\n".join(lines)


def render_letters(game: Game) -> str:
    status: dict[str, str] = {}
    for word, pattern, _ in game.guesses:
        for ch, mark in zip(word, pattern):
            if RANK[mark] > RANK.get(status.get(ch, ""), 0):
                status[ch] = mark
    rows = []
    for i in range(0, len(ALPHABET), 8):
        rows.append(" ".join(f"{status.get(c, '⬜')}{c.upper()}" for c in ALPHABET[i:i + 8]))
    return "\n".join(rows)


def start_game(chat_id: int) -> Game:
    game = Game(secret=random.choice(SECRET_WORDS))
    games[chat_id] = game
    log.info("Новая игра в чате %s: %s", chat_id, game.secret)
    return game

# ---------------------------------------------------------------- викторина


@dataclass
class Quiz:
    author: str
    date: str
    text: str
    answered: set = field(default_factory=set)
    finished: bool = False


quizzes: dict[int, Quiz] = {}


def quiz_keyboard() -> InlineKeyboardMarkup:
    names = random.sample(PLAYERS, len(PLAYERS))
    rows, row = [], []
    for n in names:
        row.append(InlineKeyboardButton(text=n, callback_data=f"q:{n}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)

# ---------------------------------------------------------------- тексты


MONTHS = ("января февраля марта апреля мая июня июля августа сентября "
          "октября ноября декабря").split()


def flashback_text(day: str | None = None) -> str | None:
    if not ARCHIVE:
        return None
    if day is None:
        today = now_msk()
        day = None
        for years in (1, 2, 3):
            try:
                key = today.replace(year=today.year - years).strftime("%Y-%m-%d")
            except ValueError:
                continue
            if key in ARCHIVE:
                day = key
                break
        if day is None:
            day = random.choice(list(ARCHIVE))
    elif day not in ARCHIVE:
        return None

    d = datetime.strptime(day, "%Y-%m-%d")
    head = f"🕰 <b>{d.day} {MONTHS[d.month - 1]} {d.year}</b>\n"
    body = "\n".join(f"<i>{m['t']}</i>  <b>{m['a']}:</b> {m['x']}" for m in ARCHIVE[day])
    return head + body


def next_birthdays() -> list[tuple[int, str, str]]:
    """[(дней осталось, имя, дата)], отсортировано."""
    today = now_msk().date()
    out = []
    for ddmm, name in BIRTHDAYS.items():
        d, m = (int(x) for x in ddmm.split("."))
        for year in (today.year, today.year + 1):
            try:
                date = datetime(year, m, d).date()
            except ValueError:
                continue
            if date >= today:
                out.append(((date - today).days, name, ddmm))
                break
    return sorted(out)

# ---------------------------------------------------------------- хэндлеры

router = Router()


# ---------------------------------------------------------------- доступ


async def access_guard(handler, event, ctx):
    """Пускает только свои чаты: чужой человек не увидит наш архив."""
    message = event if isinstance(event, Message) else event.message
    chat = message.chat
    user = event.from_user

    text = (message.text or "") if isinstance(event, Message) else ""
    if text.startswith("/chatid"):
        return await handler(event, ctx)

    if not ALLOWED_CHATS:
        return await handler(event, ctx)

    if chat.type in ("group", "supergroup"):
        if chat.id not in ALLOWED_CHATS:
            log.warning("Чужой чат %s (%s) — игнорирую", chat.id, chat.title)
            if isinstance(event, Message):
                await message.answer("Этот бот сделан для одной конкретной компании 🙂")
            return None
    else:
        if str(user.id) not in data["users"]:
            log.warning("Чужая личка от %s (%s) — игнорирую", user.id, user.full_name)
            if isinstance(event, Message):
                await message.answer("Этот бот сделан для одной конкретной компании 🙂")
            return None

    return await handler(event, ctx)


@router.message(Command("chatid"))
async def cmd_chatid(message: Message):
    await message.answer(
        f"id этого чата: <code>{message.chat.id}</code>\n\n"
        f"Впишите его в переменную окружения ALLOWED_CHATS — "
        f"тогда бот будет работать только здесь."
    )


HELP = (
    "👨‍👩‍👧 <b>Что я умею</b>\n\n"
    "<b>Игры</b>\n"
    "/game — «5 букв»: загадываю слово, пишите варианты в чат\n"
    "/score — таблица · /board — поле · /stop — сдаться\n"
    "/quiz — «Кто это сказал?»: цитата из нашего чата\n"
    "/quiztop — кто лучше всех знает своих\n\n"
    "<b>Разговоры</b>\n"
    "/анекдот — свежая шутка\n"
    "/вопрос — вопрос для семейного разговора\n"
    "/flashback — что у нас было год назад\n\n"
    "<b>Напоминания</b>\n"
    "/напомни завтра позвонить папе\n"
    "/напоминания — список\n"
    "/др — ближайшие дни рождения\n\n"
    "<b>Настройки</b>\n"
    "/стеб выкл — если мои комментарии надоели\n"
    "/morning_on — вопрос дня каждый день в 12:00\n"
    "/morning_off — отключить"
)


@router.message(CommandStart())
async def cmd_start(message: Message):
    remember_user(message)
    await message.answer(HELP)


@router.message(Command("help"))
async def cmd_help(message: Message):
    remember_user(message)
    await message.answer(HELP)


@router.message(Command("game", "new", "играть"))
async def cmd_game(message: Message):
    remember_user(message)
    game = games.get(message.chat.id)
    if game and not game.finished:
        await message.answer("Игра уже идёт 🙂\n\n" + render_board(game))
        return
    start_game(message.chat.id)
    await message.answer(
        f"Слово загадано! Пять букв, существительное.\n"
        f"Попыток у команды: <b>{MAX_ATTEMPTS}</b>. Пишите варианты 👇"
    )


@router.message(Command("board"))
async def cmd_board(message: Message):
    game = games.get(message.chat.id)
    if not game or game.finished:
        await message.answer("Сейчас игра не идёт. /game — начать.")
    elif not game.guesses:
        await message.answer("Поле пустое. Пишите слово из пяти букв.")
    else:
        await message.answer(render_board(game) + "\n\n" + render_letters(game))


@router.message(Command("stop", "сдаюсь"))
async def cmd_stop(message: Message):
    game = games.get(message.chat.id)
    if not game or game.finished:
        await message.answer("Сейчас игра не идёт. /game — начать новую.")
        return
    game.finished = True
    await message.answer(f"Было загадано слово: <b>{game.secret.upper()}</b>\n\n/game — ещё раз")


@router.message(Command("score"))
async def cmd_score(message: Message):
    await message.answer(scoreboard("scores", message.chat.id, "🏆 Пять букв"))


@router.message(Command("quiz", "кто"))
async def cmd_quiz(message: Message):
    remember_user(message)
    if not QUOTES:
        await message.answer("Архив цитат не загружен — нет файла quotes.json.")
        return
    q = random.choice(QUOTES)
    sent = await message.answer(
        f"🎭 <b>Кто это сказал?</b>\n\n«{q['text']}»",
        reply_markup=quiz_keyboard(),
    )
    quizzes[sent.message_id] = Quiz(author=q["author"], date=q["date"], text=q["text"])


@router.callback_query(F.data.startswith("q:"))
async def on_quiz_answer(call: CallbackQuery):
    quiz = quizzes.get(call.message.message_id)
    if not quiz:
        await call.answer("Эта викторина уже в прошлом 🙂")
        return
    if quiz.finished:
        await call.answer("Уже отгадали!")
        return
    if call.from_user.id in quiz.answered:
        await call.answer("Вы уже отвечали в этом раунде")
        return

    choice = call.data.split(":", 1)[1]
    quiz.answered.add(call.from_user.id)
    name = call.from_user.first_name or "Игрок"

    if choice != quiz.author:
        await call.answer(f"Мимо. Это не {choice}")
        return

    quiz.finished = True
    total = add_points("quiz_scores", call.message.chat.id, call.from_user.id, name, 1)
    d = quiz.date
    await call.message.edit_text(
        f"🎭 <b>Кто это сказал?</b>\n\n«{quiz.text}»\n\n"
        f"✅ Это <b>{quiz.author}</b>, {d[8:10]}.{d[5:7]}.{d[:4]}\n"
        f"Угадал(а) <b>{name}</b> — всего очков: {total}\n\n/quiz — ещё"
    )
    await call.answer("В точку!")


@router.message(Command("quiztop"))
async def cmd_quiztop(message: Message):
    await message.answer(scoreboard("quiz_scores", message.chat.id, "🎭 Знатоки друзей"))


@router.message(Command("flashback", "год"))
async def cmd_flashback(message: Message):
    text = flashback_text()
    await message.answer(text or "Архив не загружен — нет файла archive.json.")



# ---- юмор и разговоры

@router.message(Command("анекдот", "шутка", "joke"))
async def cmd_joke(message: Message):
    remember_user(message)
    if not JOKES:
        await message.answer("База шуток не загружена.")
        return
    await message.answer("😄 " + random.choice(JOKES))


@router.message(Command("вопрос", "question"))
async def cmd_question(message: Message):
    if not QUESTIONS:
        await message.answer("Вопросы не загружены.")
        return
    await message.answer(f"💬 <b>Вопрос дня</b>\n{random.choice(QUESTIONS)}")


@router.message(Command("стеб", "стёб", "banter"))
async def cmd_banter(message: Message):
    chat = str(message.chat.id)
    arg = (message.text or "").split()[-1].lower()
    if arg in ("выкл", "off", "хватит"):
        data["banter"][chat] = False
        save_data()
        await message.answer("Молчу 🤐 Включить обратно: <code>/стеб вкл</code>")
    elif arg in ("вкл", "on"):
        data["banter"][chat] = True
        save_data()
        await message.answer("Буду иногда вставлять свои пять копеек 😏")
    else:
        state = data["banter"].get(chat, True)
        await message.answer(
            f"Стёб сейчас {'включён' if state else 'выключен'}.\n"
            f"<code>/стеб вкл</code> · <code>/стеб выкл</code>"
        )


# ---- напоминания

RELATIVE = {"завтра": 1, "послезавтра": 2, "сегодня": 0}


def parse_when(text: str) -> tuple[datetime | None, str]:
    """Разбирает «завтра позвонить папе», «через 3 дня …», «25.12 …», «в 18:00 …»."""
    t = text.strip()
    now = now_msk()
    when = None

    m = re.match(r"^(сегодня|завтра|послезавтра)\s+(.*)", t, re.I)
    if m:
        when = now + timedelta(days=RELATIVE[m.group(1).lower()])
        t = m.group(2)
    if when is None:
        m = re.match(r"^через\s+(\d+)\s*(?:дн|день|дня|дней)\w*\s+(.*)", t, re.I)
        if m:
            when = now + timedelta(days=int(m.group(1)))
            t = m.group(2)
    if when is None:
        m = re.match(r"^(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?\s+(.*)", t)
        if m:
            day, month = int(m.group(1)), int(m.group(2))
            year = int(m.group(3) or now.year)
            if year < 100:
                year += 2000
            try:
                when = now.replace(year=year, month=month, day=day)
                if when.date() < now.date():
                    when = when.replace(year=year + 1)
            except ValueError:
                return None, text
            t = m.group(4)

    m = re.match(r"^(?:в\s+)?(\d{1,2}):(\d{2})\s+(.*)", t)
    hour, minute = 10, 0
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        t = m.group(3)

    if when is None:
        if m:  # указано только время — значит сегодня, а если уже прошло, то завтра
            when = now
            if (hour, minute) <= (now.hour, now.minute):
                when = now + timedelta(days=1)
        else:
            return None, text
    return when.replace(hour=hour, minute=minute, second=0, microsecond=0), t.strip()


@router.message(Command("напомни", "remind"))
async def cmd_remind(message: Message):
    remember_user(message)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Примеры:\n"
            "<code>/напомни завтра позвонить папе</code>\n"
            "<code>/напомни через 3 дня заказать торт</code>\n"
            "<code>/напомни 25.12 в 09:00 поздравить всех</code>"
        )
        return

    when, what = parse_when(parts[1])
    if not when or not what:
        await message.answer(
            "Не понял, когда напомнить. Начните с «завтра», «через 2 дня» или даты вида 25.12"
        )
        return

    data["reminders"].append({
        "chat": message.chat.id,
        "when": when.strftime("%Y-%m-%d %H:%M"),
        "what": what,
        "who": display_name(message),
    })
    save_data()
    await message.answer(
        f"⏰ Напомню <b>{when.day} {MONTHS[when.month - 1]}</b> в {when.strftime('%H:%M')}: {what}"
    )


@router.message(Command("напоминания", "reminders"))
async def cmd_reminders(message: Message):
    mine = [r for r in data["reminders"] if r["chat"] == message.chat.id]
    if not mine:
        await message.answer("Напоминаний нет. <code>/напомни завтра позвонить папе</code>")
        return
    lines = ["⏰ <b>Напоминания</b>\n"]
    for r in sorted(mine, key=lambda r: r["when"]):
        d = datetime.strptime(r["when"], "%Y-%m-%d %H:%M")
        lines.append(f"• {d.day} {MONTHS[d.month - 1]}, {d.strftime('%H:%M')} — {r['what']} <i>({r['who']})</i>")
    await message.answer("\n".join(lines))


@router.message(Command("dr", "др"))
async def cmd_dr(message: Message):
    lines = ["🎂 <b>Ближайшие дни рождения</b>\n"]
    for days, name, ddmm in next_birthdays():
        when = "сегодня!" if days == 0 else f"через {days} дн."
        lines.append(f"{name} — {ddmm}, {when}")
    await message.answer("\n".join(lines))


@router.message(Command("morning_on"))
async def cmd_morning_on(message: Message):
    if message.chat.id not in data["morning_chats"]:
        data["morning_chats"].append(message.chat.id)
        save_data()
    await message.answer(
        f"Готово. Каждое утро в {MORNING_HOUR}:00 по Москве — карта дня, "
        f"что было год назад и свежее слово.\n/morning_off — отключить."
    )


@router.message(Command("morning_off"))
async def cmd_morning_off(message: Message):
    if message.chat.id in data["morning_chats"]:
        data["morning_chats"].remove(message.chat.id)
        save_data()
    await message.answer("Утренний ритуал отключён.")


@router.message(F.text.regexp(WORD_RE))
async def handle_guess(message: Message):
    remember_user(message)
    game = games.get(message.chat.id)
    if not game or game.finished:
        return

    word = message.text.strip().lower().replace("ё", "е")
    user_id = message.from_user.id
    name = display_name(message)

    if any(g[0] == word for g in game.guesses):
        await message.reply("Это слово уже называли 🙂")
        return
    if STRICT_DICTIONARY and word not in ALLOWED_WORDS:
        await message.reply("Такого слова нет в словаре. Нужно существительное в единственном числе.")
        return
    if NO_DOUBLE_TURN and game.last_player == user_id and game.guesses:
        await message.reply("Пусть кто-нибудь другой попробует 🙂")
        return

    pattern = compare(word, game.secret)
    game.guesses.append((word, pattern, name))
    game.last_player = user_id

    if word == game.secret:
        game.finished = True
        attempts = len(game.guesses)
        points = max(1, MAX_ATTEMPTS - attempts + 1)
        total = add_points("scores", message.chat.id, user_id, name, points)
        await message.answer(
            f"{pattern}  <b>{word.upper()}</b>\n\n"
            f"🎉 <b>{name}</b> угадал(а) с {attempts}-й попытки!\n"
            f"+{points} очков, всего: {total}\n\n/game — ещё слово · /score — таблица"
        )
        return

    if len(game.guesses) >= MAX_ATTEMPTS:
        game.finished = True
        await message.answer(
            render_board(game)
            + f"\n\n😔 Попытки кончились. Слово было: <b>{game.secret.upper()}</b>\n\n/game — ещё раз"
        )
        return

    await message.answer(render_board(game) + "\n\n" + render_letters(game))



# ---- добрый стёб: изредка бот вставляет реплику

BANTER_LINES = {
    "hamster": (
        "🐹 Ждите хомяка в шоке от Серёжи.",
        "🐹 Хомяку пока ничего не говорите. Пусть и он удивится.",
        "🐹 Семейный хомяк просит повторить новость помедленнее.",
        "🐹 Хомяк сел. Теперь рассказывайте.",
        "🐹 Новость принята. Хомяк уже репетирует лицо.",
        "🐹 Серёж, хомяка держать или уже поздно?",
        "🐹 Хомяк прочитал начало. Дальше читает из-под пледа.",
        "🐹 Прежде чем продолжить: у хомяка точно есть куда присесть?",
    ),
    "hatya": (
        "🐈 Хатя согласовала публикацию. Папа, видимо, тоже.",
        "🐈 Если Хатя уже легла, этот вопрос сегодня не решится.",
        "📸 У Хати снова удачный кадр. Остальные могут не стараться.",
        "🐾 Папа ведёт репортаж. Хатя по-прежнему не даёт интервью.",
        "🐈 Хатя не пропала. Просто решила, что вы недостаточно соскучились.",
        "👑 Сначала выясним, где Хатя. Потом уже кто где сидит.",
        "🐾 Хатя на месте. Дежурному можно выдохнуть.",
        "📷 Пап, один кадр из десяти можно было не присылать. Но какой именно?",
    ),
    "ama": (
        "🐈 Ама свою версию изложит после кормления.",
        "🐾 Ама ничего не замышляет. Она пока выбирает место.",
        "🐈 У Амы безупречное алиби: её опять никто не видел.",
        "😼 Если Ама рядом и слишком тихо, проверьте, где она была минуту назад.",
        "🐾 Ама просто проверяет, всё ли на своих местах. Своих же мест у неё много.",
        "🐈 Свидетели говорят «опять». Адвокат Амы просит уточнить «что именно».",
        "😼 Ама в курсе претензий. Сейчас ей некогда.",
        "🐾 По версии Амы, вещь сама упала. И вообще она была в другой комнате.",
    ),
    "sonya": (
        "🐶 Соня уже на кухне. Остальные ещё обсуждают меню.",
        "🐶 Соня услышала «еда». Остальную часть сообщения можно было не писать.",
        "🐾 С точки зрения Сони стол накрыт уже на этапе открытия холодильника.",
        "🐶 Соня не выпрашивает. Она напоминает о предварительных договорённостях.",
        "🥺 Есть версия, что Соня уже ела. По глазам не скажешь.",
        "🐶 Соня пришла просто составить компанию. Желательно с кусочком.",
        "🍽️ Соня просит уточнить, почему дегустация опять без неё.",
        "🐶 Соня не торопит. Просто стоит здесь. И смотрит. Уже давно.",
    ),
    "grill": (
        "🔥 Катя у мангала. У остальных совещательная роль.",
        "🍢 По шашлыку предлагаю дождаться человека, у которого в руках щипцы.",
        "🔥 У мангала опять пять советчиков. Катя всё равно сделает вкусно.",
        "🍢 Спор о маринаде можно закрывать. Несите тарелки.",
        "🔥 «Почти готово» означает «Кате мешать не надо».",
        "🍢 Вопрос «кому первый шампур?» лучше не ставить на голосование.",
        "🔥 Кто предлагал перевернуть раньше, тот теперь пробует первым.",
        "🍽️ Самая опасная должность у мангала — принести пустую тарелку и уйти с ней.",
    ),
    "roses": (
        "🌹 Марина вышла посмотреть одну розу. Чай пока не наливайте.",
        "🌹 У Марины «ещё один кустик» — это уже единица площади.",
        "🌿 Марина, а можно общий план? Мы хотим понять, где теперь дорожка.",
        "🌹 В объектив поместились розы. Дом можно снять отдельно.",
        "✂️ Если Марина говорит «сейчас только подрежу», чайник можно пока выключить.",
        "🌹 Розы шикарные. Теперь вопрос: в доме хоть одна свободная ваза осталась?",
        "🌱 Кустик был маленький только в момент покупки.",
        "🌹 Марина обещала показать одну. Первые двенадцать уже посмотрели.",
    ),
    "dacha": (
        "☕ «На дачу на час» — это когда чай с собой, а обратно уже в темноте.",
        "🧤 По дачным правилам после «пять минут» нужно надевать вторую пару перчаток.",
        "🏡 Дела на даче закончились. Теперь можно заметить остальные.",
        "🛠️ Кто сказал «там ничего делать не надо», тот просто ещё не дошёл до сарая.",
        "☕ На дачу ехали отдыхать. Поэтому чай пьём стоя.",
        "🧹 Дачная смена закончится, когда никто больше не скажет «а ещё вот тут».",
        "🏡 К дачному плану прилагается второй план: что делать, если первый внезапно оказался ремонтом.",
        "🧰 Дачный оптимизм — это когда инструмент ещё не купили, а работа уже на полчаса.",
    ),
    "music": (
        "🎧 Саша за пультом. Заявки «включи ту самую» принимаются без названия.",
        "🎶 Кто попросил сделать потише, сам сейчас подпевает.",
        "🎛️ Саша, семейный плейлист опять начинается со слов «найди, как её там».",
        "🎧 У Саши есть трек на этот случай. У семьи есть ещё семь просьб.",
        "🎶 Отличная песня. Особенно во второй раз, когда все вспомнили слова.",
        "🔊 «Включи что-нибудь фоном» — а через пять минут весь стол поёт.",
        "🎤 Кто напел первые три ноты, тот теперь уверен, что объяснил всё.",
        "🎧 Саша, трек с припевом «ну вот этот, да» ставим следующим?",
    ),
    "plans": (
        "📋 Семейный стол ещё не накрыт, а логистика уже сложнее свадьбы.",
        "🚗 «Мы уже выезжаем» — подождём, пока это скажет и тот, у кого ключи.",
        "🍰 Кто везёт торт, тому можно опоздать. Но лучше пусть торт приедет вовремя.",
        "📍 «Там же, где в прошлый раз». Как быстро у нас появляются два прошлых раза.",
        "🪑 Договорились. Осталось решить, кто всех соберёт и откуда взять ещё два стула.",
        "🫖 «Чисто на чай» — пожалуйста, запомните эту фразу до горячего.",
        "⏰ Мы ещё не выбрали время, зато уже знаем, кто опоздает.",
        "🥄 Каждый приносит по мелочи. На четыре мелочи нужен второй стол.",
    ),
    "snow": (
        "☃️ Доставка снега бесплатная. Самовывоз лопатой.",
        "❄️ Снег уже приехал. Кто его звал, теперь выходите встречать.",
        "🧹 По документам двор чистый. По документам снег об этом не знает.",
        "☃️ Снег можно брать оптом. Мелкий тоже лежит бесплатно.",
    ),
    "tea": (
        "🫖 Чай налили. Теперь самое время выяснить, кто прячет печенье.",
        "☕ Заседание открыто. Кворум: чайник, кружки и хотя бы один человек.",
        "🍪 Печенье к чаю считается расходным материалом. Улики съедаем.",
        "🫖 Чай остывает быстрее, чем семейный чат успевает договориться.",
    ),
    "cats": (
        "🐈 Кот ничего не натворил. Это была проверка на прочность.",
        "🐾 Пока нет комментария кошки, считаю человеческую версию предварительной.",
        "😼 У кота на этот счёт своё мнение. Оно заняло лучшее место на диване.",
        "📷 Кошка в кадре? Тогда ей гонорар, фотографу спасибо.",
    ),
    "comeback": (
        "🍿 Я только сел. Кто перескажет предыдущие две серии?",
        "🎬 Семейный чат продлён на новый сезон. Никто не подписывал, но все в кадре.",
        "🍿 Пульт у кого? Хочу пересмотреть, с чего мы вообще начали.",
        "🎭 Не по сценарию, зато в нашем стиле.",
    ),
    "generic": (
        "📜 В летопись пока не вношу. Жду, когда кто-нибудь скажет «я не так имел в виду».",
        "👀 Чат свернул с темы. Кажется, теперь он на своей обычной дороге.",
        "🫖 Я отошёл за чаем на минуту. Почему у нас уже есть вторая версия событий?",
        "📸 Если это станет вопросом «Кто это сказал?», я вас не предупреждал.",
        "🍿 Я прочитал всё. Удивительно, что начал читать с другого вопроса.",
        "✍️ Не удаляйте. В следующем году опять будем выяснять, о чём это.",
        "🎬 У нас даже короткое «ага» иногда оказывается началом второй серии.",
        "📎 Понял. Если завтра спросят, кто первый это предложил, меня здесь не было.",
    ),
}

BANTER_RULES = [
    ("hatya", r"\b(?:хатхор|хат[яюие])\b"),
    ("ama", r"\b(?:ама|аму|аме|амой|аманати|амк[аиуе])\b"),
    ("grill", r"\b(?:мангал\w*|шашлык\w*|шампур\w*|маринад\w*)\b"),
    ("roses", r"\b(?:роз[ауыей]|розам[и]?|розов(?:ый|ом|ом[у]?) сад\w*)\b"),
    ("snow", r"\b(?:снег(?:а|у|ом|е)?|снегопад\w*|сугроб\w*|снегоубор\w*)\b"),
    ("tea", r"\b(?:чай|чаю|чаем|чайник\w*|чаепити\w*)\b"),
    ("cats", r"\b(?:кошк\w*|кошеч\w*|кот(?:ик\w*|ят\w*|а|у|ом|е|ы|ов|ам|ами|ах)?|котен\w*|мяук\w*|мурлы\w*)\b"),
    ("comeback", r"\b(?:пошла жара|слишком предсказуемо|неугомонн\w*|в (?:приятном|легком) шоке)\b"),
    ("dacha", r"\b(?:дач[ауеи]|на дачу|с дачи|грядк\w*|снегопад\w*|чист\w* снег)\b"),
    ("music", r"\b(?:дидже[йяю]|плейлист\w*|став\w* (?:песню|музыку|трек)|саша.{0,30}(?:музык\w*|пульт\w*|трек\w*))\b"),
    ("plans", r"\b(?:кто что (?:везет|берет|несет)|во сколько (?:выезжаем|собираемся|встречаемся)|мы уже выезжаем|накрыва\w* стол|кто везет торт)\b"),
]
BANTER_SENSITIVE = re.compile(
    r"\b(?:боле(?:ет|ют|ю|знь)|забол\w*|больниц\w*|госпитал\w*|"
    r"ветеринар\w*|привив\w*|отрав\w*|травм\w*|паник\w*|"
    r"умер\w*|погиб\w*|похорон\w*|соболез\w*|"
    r"ссор\w*|поругал\w*|развод\w*|пропал\w*|авари\w*|дтп|диагноз\w*|"
    r"операци\w*|срочно|помогите|не смешно)\b"
)
BANTER_SERGEY = re.compile(r"\b(?:сереж(?:а|е|у|ей)?|сергей|сергею)\b")
BANTER_SURPRISE = re.compile(
    r"\b(?:новость|сюрприз\w*|не удивляйся|удивишься|ты не поверишь|"
    r"только не падай|только не пугайся|держись|будешь в шоке)\b"
)


def banter_topic(text: str, first_name: str, hour: int, forwarded: bool = False,
                 is_family_dad: bool = False) -> str | None:
    low = text.strip().lower().replace("ё", "е")
    if (not low or low.startswith("/") or forwarded or not 8 <= hour < 23
            or BANTER_SENSITIVE.search(low)):
        return None
    if is_family_dad and re.search(
            r"\b(?:кошк\w*|кот(?:ик\w*|ят\w*|а|у|ом|е|ы|ов|ам|ами|ах)?|"
            r"кошеч\w*|котен\w*|кис(?:а|у|ы|е|ой|к\w*)|мяук\w*|замяук\w*|"
            r"замурлы\w*|мурлы\w*|хатхор|хат[яюие]|"
            r"аманати|ам[ауе]|амой|амк[аиуе])\b", low):
        return "dad_hatya"
    if BANTER_SERGEY.search(low) and BANTER_SURPRISE.search(low):
        # Exclude Sergey by display name rather than putting an account ID in Git.
        author = first_name.lower().replace("ё", "е")
        if author and not re.search(r"\b(?:serg\w*|серг\w*|сереж\w*)\b", author):
            return "hamster"
        return None
    if (re.search(r"\b(?:сон[яюие]|бигл\w*)\b", low)
            and re.search(r"\b(?:ед[ауые]|поел\w*|корм\w*|кухн\w*|меню|шашлык\w*|"
                          r"кусоч\w*|вкусня\w*|мис[кч]\w*|холодильник\w*)\b", low)):
        return "sonya"
    for topic, pattern in BANTER_RULES:
        if re.search(pattern, low):
            return topic
    # Captions use the same matcher; ordinary small replies don't need commentary.
    return ("dad_hatya_rare" if is_family_dad else "generic") if len(low) >= 24 else None


@router.message((F.text & ~F.text.startswith("/")) | (F.photo & F.caption))
async def on_any_message(message: Message):
    """Запоминает активность и изредка подкидывает реплику."""
    remember_user(message)
    now = now_msk()
    stamp = now.strftime("%Y-%m-%d %H:%M")
    chat = str(message.chat.id)

    user = message.from_user
    if (message.chat.type not in ("group", "supergroup") or not user or user.is_bot
            or message.sender_chat or not data["banter"].get(chat, True)):
        save_data()
        return

    topic = banter_topic(message.text or message.caption or "", user.first_name or "",
                         now.hour, forwarded=bool(message.forward_origin),
                         is_family_dad=(str(user.id) == FAMILY_DAD_ID
                                        and message.chat.title == "Моя семья и другие звери"))
    if topic in {"generic", "dad_hatya_rare"} and not message.text:
        topic = None
    if not topic:
        save_data()
        return

    rare_dad = topic == "dad_hatya_rare"
    if rare_dad:
        topic = "dad_hatya"

    times = data.setdefault("banter_at", {})
    last = times.get(chat)
    if last:
        delta = now - datetime.strptime(last, "%Y-%m-%d %H:%M").replace(tzinfo=MSK)
        if delta < timedelta(minutes=BANTER_COOLDOWN_MIN):
            save_data()
            return

    by_chat = data.setdefault("banter_history", {})
    history = by_chat.setdefault(chat, [])
    today = now.date().isoformat()
    if sum(entry["date"] == today for entry in history) >= BANTER_DAILY_MAX:
        save_data()
        return
    if topic in {"hamster", "dad_hatya"} and any(entry["topic"] == topic and entry["date"] == today
                                  for entry in history):
        save_data()
        return

    chance = 0.08 if rare_dad else {"generic": 0.06, "hamster": 0.55, "dad_hatya": 0.65}.get(topic, 0.50)
    if random.random() < chance:
        # Keep a rolling memory across restarts without making small pools go silent.
        recent = {entry["line"] for entry in history if entry["topic"] == topic}
        pool = (FAMILY_DAD_LINE,) if topic == "dad_hatya" else BANTER_LINES[topic]
        choices = [line for line in pool if line not in recent]
        if not choices:
            # All have played: reuse the least recently heard line in this pool.
            choices = [next(entry["line"] for entry in history
                            if entry["topic"] == topic and entry["line"] in pool)]
        line = choices[0] if topic == "hamster" and not recent else random.choice(choices)
        # Reserve the slot before awaiting Telegram so simultaneous messages can't double-send.
        times[chat] = stamp
        entry = {"date": today, "topic": topic, "line": line}
        history.append(entry)
        try:
            await message.reply(line)
        except Exception:
            history.remove(entry)
            if last:
                times[chat] = last
            else:
                times.pop(chat, None)
            save_data()
            raise
        del history[:-40]
    save_data()


# ---------------------------------------------------------------- расписание


async def post_morning(bot: Bot) -> None:
    flash = flashback_text()
    for chat_id in list(data["morning_chats"]):
        try:
            parts = [f"💬 <b>Вопрос дня</b>\n{random.choice(QUESTIONS)}" if QUESTIONS else ""]
            if flash:
                parts.append(flash)
            await bot.send_message(chat_id, "\n\n".join(p for p in parts if p))
        except Exception as e:
            log.warning("Утренний пост в чат %s не ушёл: %s", chat_id, e)


async def check_birthdays(bot: Bot) -> None:
    today = now_msk().strftime("%d.%m")

    for days, name, _ in next_birthdays():
        if days != BIRTHDAY_WARNING_DAYS:
            continue
        for uid, uname in data["users"].items():
            if uname.lower()[:3] == name.lower()[:3]:
                continue  # самому имениннику не пишем
            try:
                await bot.send_message(
                    int(uid),
                    f"🤫 Через {BIRTHDAY_WARNING_DAYS} дня день рождения у <b>{name}</b>.\n"
                    f"Напоминаю заранее — чтобы не в последний момент.",
                )
            except Exception:
                pass  # человек не открывал личку с ботом

    if today in BIRTHDAYS:
        for chat_id in list(data["morning_chats"]):
            try:
                await bot.send_message(
                    chat_id, f"🎂 Сегодня день рождения у <b>{BIRTHDAYS[today]}</b>!\nПоздравляем 🎉"
                )
            except Exception:
                pass


QUIET_LINES = (
    "👀 Все живы? Если да, моргните. Хатя, тебе можно одним глазом.",
    "🐈 Пять часов тишины. Пап, у тебя там Хатя на коленях или у всей семьи?",
    "🐾 Пять часов без семейных новостей. Ама, анкету «где была» можно заполнить лапой.",
    "🐹 Серёжа, пока хомяка можно не будить. Самая громкая новость дня — никто ничего не написал.",
    "🍿 Я отошёл за чаем, вернулся, а вы всё ещё на той же реплике. Кто поставил семью на паузу?",
    "📡 Проверка семейной связи. Кто слышит, пришлите кота. Голос тоже подойдёт.",
    "🫖 Пять часов тишины. Я уже начал понимать, зачем у чайника одна кнопка.",
    "🛎️ Перекличка! Люди могут ответить позже. Зверям явка обязательна.",
    "🎬 В предыдущих сериях «Моей семьи и других зверей»… А, нет. Это всё ещё рекламная пауза.",
    "🎧 Саша, у нас пять часов тишины. Это ремикс или оригинал?",
    "🕵️ Кто-нибудь видел последнее сообщение? Ушло пять часов назад и больше никто не возвращался.",
    "🌹 Марина, если все пошли смотреть одну розу, начинать беспокоиться или ставить чайник?",
    "🐶 Соня, если все на кухне, подай знак. Только не такой, чтобы пришлось мыть пол.",
    "📜 Семейная летопись за сегодня: «…». Коротко, но есть над чем подумать.",
    "📺 Я уже проверил, не выключен ли у меня звук. Это вы на самом деле так тихо.",
    "🐾 Семья, отметьтесь. А то по названию чата я начинаю подозревать, что звери остались за главных.",
    "Все живы? 🙂",
    "Как вы там?",
    "Кто на связи? 👋",
    "Как день идёт?",
    "Что у вас нового?",
    "Всем привет! Как дела?",
    "Кто чем занят сегодня?",
    "Заглянул узнать, как вы. ☕",
)


async def mark_group_activity(handler, event, ctx):
    """Count all new human messages, including photos, stickers and commands."""
    if (event.chat.type in ("group", "supergroup")
            and event.from_user and not event.from_user.is_bot):
        chat = str(event.chat.id)
        stamp = event.date.astimezone(MSK).strftime("%Y-%m-%d %H:%M:%S")
        previous = data["last_msg"].get(chat, "")
        if stamp > previous:
            data["last_msg"][chat] = stamp
            save_data()
    return await handler(event, ctx)


async def post_if_quiet(bot: Bot, now: datetime) -> None:
    if not QUIET_START <= now.hour < QUIET_END:
        return

    posted = data.setdefault("quiet_posted_for", {})
    by_chat = data.setdefault("quiet_recent", {})
    for chat_id in list(data["morning_chats"]):
        if chat_id >= 0 or (ALLOWED_CHATS and chat_id not in ALLOWED_CHATS):
            continue
        chat = str(chat_id)
        if not data["banter"].get(chat, True):
            continue
        last = data["last_msg"].get(chat)
        if not last or posted.get(chat) == last:
            continue
        try:
            last_seen = datetime.fromisoformat(last).replace(tzinfo=MSK)
        except (ValueError, TypeError):
            continue
        if now - last_seen < timedelta(hours=QUIET_HOURS):
            continue
        # The noon question is already a fresh prompt for that minute.
        if now.hour == MORNING_HOUR and now.minute < 5:
            continue

        recent = by_chat.setdefault(chat, [])
        line = random.choice([line for line in QUIET_LINES if line not in recent] or QUIET_LINES)
        try:
            await bot.send_message(chat_id, line)
        except Exception as exc:
            log.warning("Не удалось отправить дневную реплику: %s", exc)
            continue
        posted[chat] = last
        recent.append(line)
        del recent[:-8]
        save_data()


async def scheduler(bot: Bot) -> None:
    while True:
        try:
            now = now_msk()
            today = now.strftime("%Y-%m-%d")
            # сработавшие напоминания
            due = [r for r in data["reminders"] if r["when"] <= now.strftime("%Y-%m-%d %H:%M")]
            for r in due:
                try:
                    await bot.send_message(r["chat"], f"⏰ <b>Напоминание</b>\n{r['what']}\n<i>просил(а) {r['who']}</i>")
                except Exception as e:
                    log.warning("Напоминание не ушло: %s", e)
                data["reminders"].remove(r)
            if due:
                save_data()

            await post_if_quiet(bot, now)

            if now.hour == MORNING_HOUR:
                if data.get("last_morning") != today:
                    data["last_morning"] = today
                    save_data()
                    await post_morning(bot)
                if data.get("last_birthday") != today:
                    data["last_birthday"] = today
                    save_data()
                    await check_birthdays(bot)
        except Exception as e:
            log.warning("Ошибка в расписании: %s", e)
        await asyncio.sleep(60)

# ---------------------------------------------------------------- запуск


def get_proxy() -> str | None:
    proxy = os.getenv("TG_PROXY", "").strip()
    if not proxy:
        f = BASE_DIR / "proxy.txt"
        if f.exists():
            proxy = f.read_text(encoding="utf-8").strip()
    return proxy or None


def get_token() -> str:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token:
        f = BASE_DIR / "token.txt"
        if f.exists():
            token = f.read_text(encoding="utf-8").strip()
    if not token:
        raise SystemExit(
            "Не найден токен бота.\n"
            "Положите его в файл token.txt рядом с bot.py "
            "или задайте переменную окружения BOT_TOKEN."
        )
    return token


async def on_error(event: ErrorEvent) -> None:
    if isinstance(event.exception, TelegramNetworkError):
        log.error("Нет связи с Telegram — сообщение не доставлено.")
    else:
        log.exception("Ошибка при обработке: %s", event.exception)


async def main() -> None:
    load_data()
    if STATE_FILE_OVERRIDE:
        log.info("Family state loaded: persistent=yes birthday_group=%s dad_reply=%s", bool(data["morning_chats"]), bool(FAMILY_DAD_ID))
    proxy = get_proxy()
    session = AiohttpSession(proxy=proxy) if proxy else None
    if proxy:
        log.info("Используется прокси: %s", proxy)

    bot = Bot(token=get_token(), session=session,
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    router.message.outer_middleware(access_guard)
    router.message.outer_middleware(mark_group_activity)
    router.callback_query.outer_middleware(access_guard)
    if os.getenv("FIT_ENABLED") == "yes":
        try:
            from fitness import install
            await install(dp, bot)
        except Exception as exc:
            log.error("Fitness disabled: %s", type(exc).__name__)
    dp.include_router(router)
    dp.errors.register(on_error)

    log.info("Слов: %s · цитат: %s · дней в архиве: %s · шуток: %s",
             len(SECRET_WORDS), len(QUOTES), len(ARCHIVE), len(JOKES))
    log.info("Разрешённые чаты: %s", ALLOWED_CHATS or "(пока все — задайте ALLOWED_CHATS)")
    log.info("Family banter: themed=50%% generic=6%% dad_cats=65%% daily_limit=%s cooldown_min=%s",
             BANTER_DAILY_MAX, BANTER_COOLDOWN_MIN)
    asyncio.create_task(scheduler(bot))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
