from __future__ import annotations

import json
import logging
import os
import re
import secrets
from collections import defaultdict
from datetime import date, datetime, time
from io import BytesIO
from pathlib import Path
from threading import RLock
from typing import Any, Dict, List, Optional, Tuple
from uuid import uuid4
from zoneinfo import ZoneInfo

from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    Chat,
    InputFile,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    User,
)
from telegram.constants import ChatType
from telegram.request import HTTPXRequest
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters


BOT_TOKEN = os.getenv("BOT_TOKEN", "PASTE_TELEGRAM_BOT_TOKEN")
BOT_TIMEZONE_NAME = os.getenv("BOT_TIMEZONE", "Europe/Astrakhan")
DEFAULT_NOTIFY_TIMES = os.getenv("LATE_NOTIFY_TIMES", "08:30,10:00,11:30,13:30,15:00")
CONNECT_TIMEOUT = float(os.getenv("BOT_CONNECT_TIMEOUT", "20"))
READ_TIMEOUT = float(os.getenv("BOT_READ_TIMEOUT", "30"))
WRITE_TIMEOUT = float(os.getenv("BOT_WRITE_TIMEOUT", "30"))
POOL_TIMEOUT = float(os.getenv("BOT_POOL_TIMEOUT", "10"))

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data"))).resolve()
GROUPS_DIR = DATA_DIR / "groups"
USERS_FILE = DATA_DIR / "users.json"
LOG_FILE = BASE_DIR / "bot.log"

PRIVATE_MENU = [["Мой чат", "Отчет"], ["Опоздания"]]
ROLE_MENU = [["Староста"], ["Студент"]]
PAIR_WINDOWS = [
    ("1", "08:30", "09:50"),
    ("2", "10:00", "11:20"),
    ("3", "11:30", "12:50"),
    ("4", "13:30", "14:50"),
    ("5", "15:00", "16:20"),
    ("6", "16:30", "17:50"),
    ("7", "18:00", "19:20"),
    ("8", "19:30", "20:50"),
]

ABSENT_PATTERN = re.compile(
    r"^/(?P<command>небудет|absent)(?:@[\w_]+)?(?:\s+(?P<pair>\S+))?\s*$",
    re.IGNORECASE,
)
LATE_PATTERN = re.compile(
    r"^/(?P<command>опоздаю|late)(?:@[\w_]+)?(?:\s+(?P<reason>.+))?\s*$",
    re.IGNORECASE,
)
CONNECT_PATTERN = re.compile(
    r"^/(?P<command>подключить|connect)(?:@[\w_]+)?(?:\s+(?P<code>[A-Za-z0-9]{4,16}))\s*$",
    re.IGNORECASE,
)


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        handlers=[
            logging.FileHandler(LOG_FILE, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )


LOGGER = logging.getLogger("attendance_bot")
BOT_TZ = ZoneInfo(BOT_TIMEZONE_NAME)


def now_local() -> datetime:
    return datetime.now(BOT_TZ)


def now_iso() -> str:
    return now_local().isoformat(timespec="seconds")


def today_iso() -> str:
    return format_date_ru(now_local().date())


def format_date_ru(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def parse_date_value(value: str) -> Optional[date]:
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def display_date_value(value: str) -> str:
    parsed = parse_date_value(value)
    if not parsed:
        return value
    return format_date_ru(parsed)


def to_local_datetime(value: Optional[datetime]) -> datetime:
    if value is None:
        return now_local()
    if value.tzinfo is None:
        return value.replace(tzinfo=BOT_TZ)
    return value.astimezone(BOT_TZ)


def time_to_minutes(value: str) -> int:
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def detect_pair_number(value: Optional[datetime]) -> str:
    local_dt = to_local_datetime(value)
    current_minutes = local_dt.hour * 60 + local_dt.minute
    for pair_number, start, end in PAIR_WINDOWS:
        if time_to_minutes(start) <= current_minutes <= time_to_minutes(end):
            return pair_number
    return ""


def pair_sort_value(value: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 99


def parse_notify_times(raw: str) -> List[time]:
    items = []
    for chunk in raw.split(","):
        value = chunk.strip()
        if not value:
            continue
        try:
            hour, minute = value.split(":")
            items.append(time(hour=int(hour), minute=int(minute), tzinfo=BOT_TZ))
        except ValueError as exc:
            raise RuntimeError(f"Неверный формат времени в LATE_NOTIFY_TIMES: {value}") from exc
    if not items:
        raise RuntimeError("LATE_NOTIFY_TIMES не должен быть пустым")
    return items


def user_label(user: User) -> str:
    if user.username:
        return f"@{user.username}"
    full_name = " ".join(part for part in [user.first_name, user.last_name] if part).strip()
    return full_name or f"user_{user.id}"


def record_label(record: Dict[str, Any]) -> str:
    return record.get("username") or record.get("display_name") or f"user_{record['user_id']}"


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip())


def safe_join_code() -> str:
    return secrets.token_hex(3).upper()


def private_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(PRIVATE_MENU, resize_keyboard=True)


def role_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(ROLE_MENU, resize_keyboard=True, one_time_keyboard=True)


class JsonStorage:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.groups_dir = data_dir / "groups"
        self.users_file = data_dir / "users.json"
        self.lock = RLock()
        self.groups_dir.mkdir(parents=True, exist_ok=True)
        if not self.users_file.exists():
            self._write_json(self.users_file, {})

    @staticmethod
    def _read_json(path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            LOGGER.exception("Не удалось прочитать JSON из %s", path)
            return default

    @staticmethod
    def _write_json(path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_suffix(path.suffix + ".tmp")
        temp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temp_path.replace(path)

    def _group_path(self, group_id: str) -> Path:
        return self.groups_dir / f"{group_id}.json"

    def _save_group(self, group_data: Dict[str, Any]) -> None:
        self._write_json(self._group_path(group_data["group_id"]), group_data)

    def get_user(self, user_id: int) -> Dict[str, Any]:
        with self.lock:
            users = self._read_json(self.users_file, {})
            return users.get(str(user_id), {})

    def upsert_user(self, telegram_user: User, **fields: Any) -> Dict[str, Any]:
        with self.lock:
            users = self._read_json(self.users_file, {})
            key = str(telegram_user.id)
            current = users.get(key, {})
            payload = {
                "user_id": telegram_user.id,
                "username": f"@{telegram_user.username}" if telegram_user.username else "",
                "display_name": user_label(telegram_user),
                "role": current.get("role"),
                "state": current.get("state", "idle"),
                "group_id": current.get("group_id", ""),
                "created_at": current.get("created_at", now_iso()),
                "updated_at": now_iso(),
            }
            payload.update(current)
            payload.update(fields)
            users[key] = payload
            self._write_json(self.users_file, users)
            return payload

    def list_groups(self) -> List[Dict[str, Any]]:
        with self.lock:
            groups: List[Dict[str, Any]] = []
            for path in sorted(self.groups_dir.glob("*.json")):
                data = self._read_json(path, {})
                if data:
                    groups.append(data)
            return groups

    def get_group(self, group_id: str) -> Dict[str, Any]:
        with self.lock:
            return self._read_json(self._group_path(group_id), {})

    def get_group_by_starosta(self, user_id: int) -> Dict[str, Any]:
        with self.lock:
            for group in self.list_groups():
                if group.get("starosta_user_id") == user_id:
                    return group
            return {}

    def get_group_by_chat(self, chat_id: int) -> Dict[str, Any]:
        with self.lock:
            for group in self.list_groups():
                if group.get("chat_id") == chat_id:
                    return group
            return {}

    def get_group_by_join_code(self, join_code: str) -> Dict[str, Any]:
        with self.lock:
            code = join_code.upper()
            for group in self.list_groups():
                if group.get("join_code", "").upper() == code:
                    return group
            return {}

    def create_or_update_group(self, starosta: User, group_name: str) -> Dict[str, Any]:
        with self.lock:
            existing = self.get_group_by_starosta(starosta.id)
            if existing:
                existing["group_name"] = group_name
                existing["updated_at"] = now_iso()
                if not existing.get("join_code"):
                    existing["join_code"] = safe_join_code()
                self._save_group(existing)
                return existing

            group_id = f"group_{uuid4().hex[:8]}"
            payload = {
                "group_id": group_id,
                "group_name": group_name,
                "join_code": safe_join_code(),
                "starosta_user_id": starosta.id,
                "starosta_username": f"@{starosta.username}" if starosta.username else "",
                "starosta_name": user_label(starosta),
                "chat_id": 0,
                "chat_title": "",
                "chat_type": "",
                "created_at": now_iso(),
                "updated_at": now_iso(),
                "records": [],
            }
            self._save_group(payload)
            return payload

    def link_chat(self, group_id: str, chat: Chat) -> Dict[str, Any]:
        with self.lock:
            group = self.get_group(group_id)
            if not group:
                return {}
            group["chat_id"] = chat.id
            group["chat_title"] = chat.title or str(chat.id)
            group["chat_type"] = chat.type
            group["updated_at"] = now_iso()
            self._save_group(group)
            return group

    def save_attendance_record(
        self,
        chat_id: int,
        telegram_user: User,
        status: str,
        pair: str = "",
        reason: str = "",
        source_text: str = "",
        event_dt: Optional[datetime] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], bool]:
        with self.lock:
            group = self.get_group_by_chat(chat_id)
            if not group:
                return {}, {}, False

            records = group.setdefault("records", [])
            local_dt = to_local_datetime(event_dt)
            date_value = format_date_ru(local_dt.date())
            cleaned_pair = normalize_text(pair) if pair else ""
            cleaned_reason = normalize_text(reason) if reason else ""
            event_iso = local_dt.isoformat(timespec="seconds")

            if status == "late":
                for record in records:
                    if (
                        record.get("status") == "late"
                        and record.get("user_id") == telegram_user.id
                        and record.get("date") == date_value
                        and record.get("pair", "") == cleaned_pair
                    ):
                        record["reason"] = cleaned_reason
                        record["pair"] = cleaned_pair
                        record["display_name"] = user_label(telegram_user)
                        record["username"] = f"@{telegram_user.username}" if telegram_user.username else ""
                        record["updated_at"] = now_iso()
                        record["source_text"] = source_text
                        self._save_group(group)
                        return group, record, False

            if status == "absent":
                for record in records:
                    if (
                        record.get("status") == "absent"
                        and record.get("user_id") == telegram_user.id
                        and record.get("date") == date_value
                        and record.get("pair", "") == cleaned_pair
                    ):
                        record["updated_at"] = now_iso()
                        record["source_text"] = source_text
                        record["display_name"] = user_label(telegram_user)
                        record["username"] = f"@{telegram_user.username}" if telegram_user.username else ""
                        self._save_group(group)
                        return group, record, False

            record = {
                "record_id": uuid4().hex,
                "user_id": telegram_user.id,
                "username": f"@{telegram_user.username}" if telegram_user.username else "",
                "display_name": user_label(telegram_user),
                "date": date_value,
                "status": status,
                "pair": cleaned_pair,
                "reason": cleaned_reason,
                "sent_slots": [],
                "source_text": source_text,
                "created_at": event_iso,
                "updated_at": now_iso(),
            }
            records.append(record)
            group["updated_at"] = now_iso()
            self._save_group(group)
            return group, record, True

    def get_today_late_records(
        self,
        group_id: str,
        only_unsent_for_slot: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self.lock:
            group = self.get_group(group_id)
            if not group:
                return []

            items = []
            today_value = now_local().date()
            for record in group.get("records", []):
                if record.get("status") != "late":
                    continue
                record_date = parse_date_value(record.get("date", ""))
                if record_date != today_value:
                    continue
                if only_unsent_for_slot and only_unsent_for_slot in record.get("sent_slots", []):
                    continue
                items.append(record)

            return sorted(
                items,
                key=lambda item: (
                    pair_sort_value(item.get("pair", "")),
                    item.get("created_at", ""),
                ),
            )

    def mark_late_records_sent(self, group_id: str, record_ids: List[str], slot: str) -> None:
        with self.lock:
            group = self.get_group(group_id)
            if not group:
                return
            changed = False
            record_ids_set = set(record_ids)
            for record in group.get("records", []):
                if record.get("record_id") in record_ids_set:
                    sent_slots = record.setdefault("sent_slots", [])
                    if slot not in sent_slots:
                        sent_slots.append(slot)
                        record["updated_at"] = now_iso()
                        changed = True
            if changed:
                group["updated_at"] = now_iso()
                self._save_group(group)


def get_storage(context: ContextTypes.DEFAULT_TYPE) -> JsonStorage:
    return context.application.bot_data["storage"]


def starosta_home_text(group: Dict[str, Any]) -> str:
    chat_status = "подключен" if group.get("chat_id") else "не подключен"
    chat_title = group.get("chat_title") or "нет"
    return (
        f"Группа: {group['group_name']}\n"
        f"Чат: {chat_status} ({chat_title})\n"
        f"Код подключения: {group['join_code']}\n\n"
        "Кнопки внизу:\n"
        "Мой чат — получить инструкцию для привязки группы\n"
        "Отчет — выгрузить посещаемость\n"
        "Опоздания — посмотреть сегодняшние опоздания"
    )


def chat_connect_text(group: Dict[str, Any]) -> str:
    return (
        f"Подключение группы {group['group_name']}:\n\n"
        "1. Добавьте бота в чат группы.\n"
        "2. В BotFather отключите Privacy Mode, если хотите использовать русские команды "
        "вроде /небудет и /опоздаю.\n"
        "3. В групповом чате отправьте одну из команд:\n"
        f"/connect {group['join_code']}\n"
        f"/подключить {group['join_code']}\n\n"
        "После привязки бот начнет сохранять /небудет [пара] и /опоздаю [причина]. "
        "Для /опоздаю номер пары определяется автоматически по времени сообщения."
    )


def summarize_day(records: List[Dict[str, Any]]) -> str:
    if any(item.get("status") == "absent" for item in records):
        return "Н"
    return ""


def build_report_text(group: Dict[str, Any]) -> str:
    records = [record for record in group.get("records", []) if record.get("status") == "absent"]
    if not records:
        return ""

    dates = sorted(
        {display_date_value(record.get("date", "")) for record in records if record.get("date")},
        key=lambda value: parse_date_value(value) or date.min,
    )
    students_map: Dict[Tuple[int, str], Dict[str, List[Dict[str, Any]]]] = {}
    for record in records:
        date_key = display_date_value(record.get("date", ""))
        key = (record["user_id"], record_label(record))
        per_date = students_map.setdefault(key, defaultdict(list))
        per_date[date_key].append(record)

    header = ["Студент"] + dates
    rows: List[List[str]] = []
    for student_id, student_name in sorted(students_map.keys(), key=lambda item: item[1].lower()):
        day_map = students_map[(student_id, student_name)]
        row = [student_name]
        for date_value in dates:
            row.append(summarize_day(day_map.get(date_value, [])))
        rows.append(row)

    widths: List[int] = []
    for index, title in enumerate(header):
        max_value = len(title)
        for row in rows:
            max_value = max(max_value, len(row[index]))
        widths.append(max_value)

    def format_row(values: List[str]) -> str:
        return " | ".join(values[index].ljust(widths[index]) for index in range(len(values)))

    separator = "-+-".join("-" * width for width in widths)

    lines = [
        f"Отчет по группе: {group['group_name']}",
        f"Сформирован: {now_local().strftime('%d.%m.%Y %H:%M')}",
        "",
        format_row(header),
        separator,
    ]
    for row in rows:
        lines.append(format_row(row))

    lines.extend(
        [
            "",
            "Обозначения:",
            "Н = отсутствовал",
        ]
    )
    return "\n".join(lines)


def format_late_list(group: Dict[str, Any], records: List[Dict[str, Any]], slot: Optional[str] = None) -> str:
    if not records:
        return f"На {today_iso()} по группе {group['group_name']} опозданий нет."

    title = f"Опоздания {today_iso()} | {group['group_name']}"
    if slot:
        title = f"{title} | слот {slot}"

    lines = [title, ""]
    for index, record in enumerate(records, start=1):
        reason = record.get("reason") or "без причины"
        pair_number = record.get("pair") or "?"
        lines.append(f"{index}. {record_label(record)} — {pair_number} пара — {reason}")
    return "\n".join(lines)


def report_filename(group: Dict[str, Any]) -> str:
    return f"attendance_{group['group_id']}_{today_iso()}.txt"


def is_private_chat(update: Update) -> bool:
    return bool(update.effective_chat and update.effective_chat.type == ChatType.PRIVATE)


def build_request() -> HTTPXRequest:
    return HTTPXRequest(
        connect_timeout=CONNECT_TIMEOUT,
        read_timeout=READ_TIMEOUT,
        write_timeout=WRITE_TIMEOUT,
        pool_timeout=POOL_TIMEOUT,
        httpx_kwargs={"trust_env": False},
    )


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_private_chat(update):
        if update.effective_message:
            await update.effective_message.reply_text("Регистрация старосты работает только в личном чате с ботом.")
        return

    storage = get_storage(context)
    telegram_user = update.effective_user
    if telegram_user is None or update.effective_message is None:
        return

    storage.upsert_user(telegram_user, state="waiting_role")
    group = storage.get_group_by_starosta(telegram_user.id)
    if group:
        storage.upsert_user(
            telegram_user,
            role="starosta",
            state="idle",
            group_id=group["group_id"],
        )
        await update.effective_message.reply_text(
            starosta_home_text(group),
            reply_markup=private_keyboard(),
        )
        return

    await update.effective_message.reply_text(
        "Кто вы?",
        reply_markup=role_keyboard(),
    )


async def private_report_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_report(update, context)


async def private_lateness_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_late_records(update, context)


async def private_chat_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_chat_instructions(update, context)


async def send_chat_instructions(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message or not update.effective_user:
        return
    if not is_private_chat(update):
        await update.effective_message.reply_text("Эта команда работает только в личном чате с ботом.")
        return

    storage = get_storage(context)
    group = storage.get_group_by_starosta(update.effective_user.id)
    if not group:
        await update.effective_message.reply_text(
            "Сначала зарегистрируйтесь как староста через /start.",
            reply_markup=role_keyboard(),
        )
        return

    await update.effective_message.reply_text(
        chat_connect_text(group),
        reply_markup=private_keyboard(),
    )


async def send_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message or not update.effective_user:
        return
    if not is_private_chat(update):
        await update.effective_message.reply_text("Отчет можно получить только в личном чате с ботом.")
        return

    storage = get_storage(context)
    group = storage.get_group_by_starosta(update.effective_user.id)
    if not group:
        await update.effective_message.reply_text("Для отчета сначала зарегистрируйтесь как староста.")
        return

    report = build_report_text(group)
    if not report:
        await update.effective_message.reply_text(
            f"По группе {group['group_name']} пока нет записей.",
            reply_markup=private_keyboard(),
        )
        return

    payload = BytesIO(report.encode("utf-8"))
    payload.seek(0)
    document = InputFile(payload, filename=report_filename(group))
    await update.effective_message.reply_document(
        document=document,
        caption=f"Отчет по группе {group['group_name']}",
    )


async def send_late_records(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message or not update.effective_user:
        return
    if not is_private_chat(update):
        await update.effective_message.reply_text("Список опозданий доступен только в личном чате с ботом.")
        return

    storage = get_storage(context)
    group = storage.get_group_by_starosta(update.effective_user.id)
    if not group:
        await update.effective_message.reply_text("Для просмотра опозданий сначала зарегистрируйтесь как староста.")
        return

    records = storage.get_today_late_records(group["group_id"])
    await update.effective_message.reply_text(
        format_late_list(group, records),
        reply_markup=private_keyboard(),
    )


async def private_text_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    telegram_user = update.effective_user
    if message is None or telegram_user is None or not message.text:
        return

    storage = get_storage(context)
    profile = storage.upsert_user(telegram_user)
    text = normalize_text(message.text)
    lowered = text.lower()

    if lowered == "староста":
        storage.upsert_user(telegram_user, role="starosta", state="awaiting_group_name")
        await message.reply_text(
            "Введите название группы, например: ВДО-21",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    if lowered == "студент":
        storage.upsert_user(telegram_user, role="student", state="idle", group_id="")
        await message.reply_text(
            "Бот пока предназначен только для старост.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    if lowered in {"мой чат", "/mychat", "/чат"}:
        await send_chat_instructions(update, context)
        return

    if lowered in {"отчет", "/отчет", "/report"}:
        await send_report(update, context)
        return

    if lowered in {"опоздания", "/опоздания", "/lateness"}:
        await send_late_records(update, context)
        return

    if profile.get("state") == "awaiting_group_name":
        group_name = normalize_text(text)
        if len(group_name) < 2:
            await message.reply_text("Название группы слишком короткое. Попробуйте еще раз.")
            return

        group = storage.create_or_update_group(telegram_user, group_name)
        storage.upsert_user(
            telegram_user,
            role="starosta",
            state="idle",
            group_id=group["group_id"],
        )
        await message.reply_text(
            f"Группа {group['group_name']} сохранена.\n\n{chat_connect_text(group)}",
            reply_markup=private_keyboard(),
        )
        return

    if profile.get("role") == "starosta":
        group = storage.get_group_by_starosta(telegram_user.id)
        if group:
            await message.reply_text(
                starosta_home_text(group),
                reply_markup=private_keyboard(),
            )
            return

    await message.reply_text(
        "Нажмите /start, чтобы зарегистрироваться.",
        reply_markup=ReplyKeyboardRemove(),
    )


async def group_text_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    telegram_user = update.effective_user
    chat = update.effective_chat
    if message is None or telegram_user is None or chat is None or not message.text:
        return

    if telegram_user.is_bot:
        return

    text = normalize_text(message.text)
    storage = get_storage(context)

    connect_match = CONNECT_PATTERN.match(text)
    if connect_match:
        await handle_connect_group(message, telegram_user, chat, storage, context)
        return

    absent_match = ABSENT_PATTERN.match(text)
    if absent_match:
        group = storage.get_group_by_chat(chat.id)
        if not group:
            await message.reply_text("Чат еще не подключен. Пусть староста привяжет его через /connect CODE.")
            return

        pair = absent_match.group("pair") or ""
        event_dt = to_local_datetime(message.date)
        _, _, created = storage.save_attendance_record(
            chat_id=chat.id,
            telegram_user=telegram_user,
            status="absent",
            pair=pair,
            source_text=text,
            event_dt=event_dt,
        )
        suffix = f" на паре {pair}" if pair else ""
        answer = f"Отсутствие сохранено{suffix}." if created else f"Запись уже была, обновил отметку{suffix}."
        await message.reply_text(answer)
        return

    late_match = LATE_PATTERN.match(text)
    if late_match:
        group = storage.get_group_by_chat(chat.id)
        if not group:
            await message.reply_text("Чат еще не подключен. Пусть староста привяжет его через /connect CODE.")
            return

        reason = late_match.group("reason") or ""
        event_dt = to_local_datetime(message.date)
        detected_pair = detect_pair_number(event_dt)
        if not detected_pair:
            await message.reply_text(
                "Время сообщения не попало ни в один учебный интервал, поэтому опоздание не сохранено."
            )
            return

        _, _, created = storage.save_attendance_record(
            chat_id=chat.id,
            telegram_user=telegram_user,
            status="late",
            pair=detected_pair,
            reason=reason,
            source_text=text,
            event_dt=event_dt,
        )
        if created:
            await message.reply_text(f"Опоздание сохранено: {detected_pair} пара.")
        else:
            await message.reply_text(
                f"Опоздание на {detected_pair} пару уже было отмечено сегодня, причину обновил."
            )


async def handle_connect_group(
    message,
    telegram_user: User,
    chat: Chat,
    storage: JsonStorage,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    match = CONNECT_PATTERN.match(normalize_text(message.text or ""))
    if not match:
        return

    code = match.group("code").upper()
    group = storage.get_group_by_join_code(code)
    if not group:
        await message.reply_text("Код подключения не найден.")
        return

    if group.get("starosta_user_id") != telegram_user.id:
        await message.reply_text("Привязать чат может только староста, который зарегистрировал группу.")
        return

    existing_group = storage.get_group_by_chat(chat.id)
    if existing_group and existing_group.get("group_id") != group["group_id"]:
        await message.reply_text(
            f"Этот чат уже привязан к группе {existing_group['group_name']}. "
            "Сначала отвяжите или используйте другой чат."
        )
        return

    group = storage.link_chat(group["group_id"], chat)
    await message.reply_text(f"Чат подключен к группе {group['group_name']}.")

    try:
        await context.bot.send_message(
            chat_id=group["starosta_user_id"],
            text=(
                f"Чат {group.get('chat_title') or chat.id} успешно подключен к группе "
                f"{group['group_name']}."
            ),
        )
    except Exception:
        LOGGER.exception("Не удалось отправить старосте подтверждение о подключении чата")


async def notify_late_students(context: ContextTypes.DEFAULT_TYPE) -> None:
    storage = get_storage(context)
    slot = str(context.job.data.get("slot"))
    for group in storage.list_groups():
        if not group.get("starosta_user_id"):
            continue
        records = storage.get_today_late_records(group["group_id"], only_unsent_for_slot=slot)
        if not records:
            continue

        text = format_late_list(group, records, slot=slot)
        try:
            await context.bot.send_message(chat_id=group["starosta_user_id"], text=text)
        except Exception:
            LOGGER.exception(
                "Не удалось отправить рассылку опозданий для группы %s",
                group.get("group_name"),
            )
            continue

        storage.mark_late_records_sent(
            group_id=group["group_id"],
            record_ids=[record["record_id"] for record in records],
            slot=slot,
        )


async def post_init(application: Application) -> None:
    private_commands = [
        BotCommand("start", "регистрация старосты"),
        BotCommand("mychat", "инструкция по подключению чата"),
        BotCommand("report", "отчет по посещаемости"),
        BotCommand("lateness", "сегодняшние опоздания"),
    ]
    group_commands = [
        BotCommand("connect", "привязать чат к группе"),
        BotCommand("absent", "отметить отсутствие"),
        BotCommand("late", "отметить опоздание"),
    ]
    await application.bot.set_my_commands(
        private_commands,
        scope=BotCommandScopeAllPrivateChats(),
    )
    await application.bot.set_my_commands(
        group_commands,
        scope=BotCommandScopeAllGroupChats(),
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    LOGGER.exception("Необработанная ошибка", exc_info=context.error)


def build_application() -> Application:
    storage = JsonStorage(DATA_DIR)
    request = build_request()
    get_updates_request = build_request()
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(request)
        .get_updates_request(get_updates_request)
        .post_init(post_init)
        .build()
    )
    application.bot_data["storage"] = storage

    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("mychat", private_chat_command))
    application.add_handler(CommandHandler("report", private_report_command))
    application.add_handler(CommandHandler("lateness", private_lateness_command))

    application.add_handler(
        MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            private_text_router,
        )
    )
    application.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.TEXT,
            group_text_router,
        )
    )
    application.add_error_handler(on_error)

    if application.job_queue is None:
        raise RuntimeError(
            "JobQueue недоступен. Установите зависимость: pip install \"python-telegram-bot[job-queue]\""
        )

    for notify_time in parse_notify_times(DEFAULT_NOTIFY_TIMES):
        slot = notify_time.strftime("%H:%M")
        application.job_queue.run_daily(
            notify_late_students,
            time=notify_time,
            data={"slot": slot},
            name=f"late_notice_{slot}",
        )

    return application


def main() -> None:
    configure_logging()

    if not BOT_TOKEN or BOT_TOKEN == "PASTE_TELEGRAM_BOT_TOKEN":
        raise RuntimeError("Укажите токен бота в переменной окружения BOT_TOKEN")

    LOGGER.info("Запуск бота")
    application = build_application()
    application.run_polling()


if __name__ == "__main__":
    main()
