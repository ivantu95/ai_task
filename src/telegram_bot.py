"""
Основной модуль Telegram-бота.
Использует long polling (не требует webhook, белого IP или ngrok)
и JobQueue для надежной отправки запланированных напоминаний.

Включает:
- Интерактивный Live Checklist (зачеркивание в 1 клик прямо в сообщении)
- Автоматические категории и фильтры (#покупки, #работа, #личное, #идеи)
- Отдельный режим списка покупок (/shopping, /buy)
- Вечерний обзор и рефлексию (Evening Wind-Down в 21:00)
- Контрольный переспрос невыполненных задач (Follow-up)
- Подсветку просроченных дел (⚠️ просрочено)
"""
import html
import os
import re
import tempfile
from collections import defaultdict
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
load_dotenv()

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)

from src.db import (
    init_db, add_task, list_pending_tasks, mark_done, register_user, list_all_chat_ids,
    add_recurring_task, list_recurring_tasks, delete_task, get_weekly_stats,
    log_recurring_fired, mark_recurring_done, get_recurring_weekly_stats,
    get_task_history, get_task_by_id, mark_task_reminded, update_task_due_time,
    get_tasks_completed_today, reschedule_overdue_tasks_to_tomorrow,
    get_tasks_for_date, get_task_dates_in_range, check_time_conflict, find_task_by_text,
    mark_in_progress, update_recurring_schedule, set_recurring_pre_msg,
    upsert_recurring_override, get_recurring_override, set_override_pre_msg,
    update_override_status, list_active_recurring_overrides,
    get_recurring_events_for_date, find_recurring_task_by_text,
)
from src.llm_parser import (
    parse_task, transcribe_voice, generate_weekly_insight, generate_history_answer,
    structure_smart_note, parse_schedule_edit,
)
from src.semantic_search import semantic_search

ALL_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
PYTHON_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
# В python-telegram-bot v20+ run_daily использует 0=Вс, 1=Пн, ..., 6=Сб
PTB_WEEKDAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
WEEKDAY_NUMBERS = PYTHON_WEEKDAYS  # алиас обратной совместимости для Python weekday()
RU_WEEKDAYS = {"mon": "пн", "tue": "вт", "wed": "ср", "thu": "чт", "fri": "пт", "sat": "сб", "sun": "вс"}
RU_WEEKDAYS_CAP = {"mon": "Пн", "tue": "Вт", "wed": "Ср", "thu": "Чт", "fri": "Пт", "sat": "Сб", "sun": "Вс"}

RU_CATEGORIES = {
    "all": "📋 Все",
    "shopping": "🛒 Покупки",
    "work": "💼 Работа",
    "personal": "🏠 Личное",
    "ideas": "💡 Идеи",
}

RU_CATEGORY_TAGS = {
    "work": " <i>#работа</i>",
    "personal": " <i>#личное</i>",
    "shopping": " <i>#покупки</i>",
    "ideas": " <i>#идеи</i>",
    "general": "",
}

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
REMINDER_TIME = os.environ.get("REMINDER_TIME", "08:00")
EVENING_TIME = os.environ.get("EVENING_TIME", "21:00")
TIMEZONE_NAME = os.environ.get("TIMEZONE", "Europe/Moscow")
try:
    BOT_TZ = ZoneInfo(TIMEZONE_NAME)
except Exception:
    BOT_TZ = ZoneInfo("UTC")
IST = BOT_TZ  # алиас для обратной совместимости

_last_list_mapping: dict[int, dict[int, int]] = {}  # chat_id -> {номер в списке: id в базе данных}
_recurring_mapping: dict[int, dict[int, int]] = {}  # chat_id -> {номер в списке: id в базе данных}
_last_fired: dict[int, tuple[str, int]] = {}  # chat_id -> (текст, счетчик откладываний)
_last_fired_recurring: dict[int, int] = {}  # chat_id -> task_id последнего регулярного напоминания
_pending_recurring_action: dict[int, dict] = {}  # chat_id -> {"mode": "once"|"permanent", "task_id": int, ...}
_pending_reschedule_choices: dict[str, dict] = {}  # token -> данные неоднозначного переноса


def _parse_due_datetime(due_time_str: str) -> datetime | None:
    try:
        naive = datetime.strptime(due_time_str, "%Y-%m-%d %H:%M")
        return naive.replace(tzinfo=BOT_TZ)
    except (ValueError, TypeError):
        return None


def get_reminder_keyboard(task_id: int) -> InlineKeyboardMarkup:
    """Клавиатура с быстрыми действиями под сработавшим напоминанием."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Выполнено", callback_data=f"done:{task_id}"),
            InlineKeyboardButton("⏳ В процессе", callback_data=f"inp:{task_id}"),
        ],
        [
            InlineKeyboardButton("⏰ +15 мин", callback_data=f"snooze:{task_id}:15"),
            InlineKeyboardButton("⏰ +1 час", callback_data=f"snooze:{task_id}:60"),
            InlineKeyboardButton("📅 На завтра", callback_data=f"snooze:{task_id}:tomorrow"),
        ],
        [
            InlineKeyboardButton("🗑 Удалить", callback_data=f"del:{task_id}"),
        ],
    ])


def get_followup_keyboard(task_id: int) -> InlineKeyboardMarkup:
    """Клавиатура для контрольного переспроса."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Да, сделано", callback_data=f"done:{task_id}"),
            InlineKeyboardButton("⏳ В процессе", callback_data=f"inp:{task_id}"),
        ],
        [
            InlineKeyboardButton("⏰ Напомнить через 30 мин", callback_data=f"snooze:{task_id}:30"),
            InlineKeyboardButton("📅 Перенести на завтра", callback_data=f"snooze:{task_id}:tomorrow"),
        ],
    ])


def get_recurring_pre_keyboard(task_id: int, orig_date: str) -> InlineKeyboardMarkup:
    """Клавиатура под предварительным напоминанием (за 15 минут до события)."""
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⏱ +30 мин (сегодня)", callback_data=f"rec_shift:{task_id}:{orig_date}:30"),
            InlineKeyboardButton("⏱ +1 час (сегодня)", callback_data=f"rec_shift:{task_id}:{orig_date}:60"),
        ],
        [
            InlineKeyboardButton("📅 Другое время (разово)", callback_data=f"rec_ask1:{task_id}:{orig_date}"),
            InlineKeyboardButton("🔁 Перенести навсегда", callback_data=f"rec_askp:{task_id}"),
        ],
        [
            InlineKeyboardButton("⏭ Пропустить сегодня", callback_data=f"rec_skip:{task_id}:{orig_date}"),
        ],
    ])


def get_recurring_keyboard(task_id: int, orig_date: str | None = None) -> InlineKeyboardMarkup:
    """Клавиатура для сработавшего регулярного/еженедельного события."""
    date_part = orig_date or date.today().isoformat()
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Выполнено", callback_data=f"rec_done:{task_id}:{date_part}"),
            InlineKeyboardButton("⏰ +15 мин", callback_data=f"rec_snooze:{task_id}:15"),
            InlineKeyboardButton("⏰ +1 час", callback_data=f"rec_snooze:{task_id}:60"),
        ],
        [
            InlineKeyboardButton("📅 Перенести сегодня", callback_data=f"rec_ask1:{task_id}:{date_part}"),
            InlineKeyboardButton("🔁 Изменить расписание", callback_data=f"rec_menu:{task_id}"),
        ],
    ])


def get_recurring_manage_keyboard(
    task_id: int, next_orig_date: str, remind_before: int
) -> InlineKeyboardMarkup:
    """Меню управления еженедельным/регулярным событием."""
    pre_label = "🔔 За 15 мин: Вкл" if remind_before > 0 else "🔕 За 15 мин: Выкл"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⏱ Ближайший раз +30м", callback_data=f"rec_shift:{task_id}:{next_orig_date}:30"),
            InlineKeyboardButton("⏱ +1 час", callback_data=f"rec_shift:{task_id}:{next_orig_date}:60"),
        ],
        [
            InlineKeyboardButton("📅 Перенести разово...", callback_data=f"rec_ask1:{task_id}:{next_orig_date}"),
            InlineKeyboardButton("🔁 Перенести навсегда...", callback_data=f"rec_askp:{task_id}"),
        ],
        [
            InlineKeyboardButton(pre_label, callback_data=f"rec_tog15:{task_id}"),
            InlineKeyboardButton("🗑 Удалить", callback_data=f"rec_del:{task_id}"),
        ],
        [
            InlineKeyboardButton("◀ К списку регулярных", callback_data="rec_back"),
        ],
    ])


async def send_task_reminder(context: ContextTypes.DEFAULT_TYPE):
    """Срабатывание разового напоминания."""
    chat_id = context.job.chat_id
    task_id, text, snooze_count = context.job.data
    mark_task_reminded(chat_id, task_id)
    _last_fired[chat_id] = (text, snooze_count)

    await context.bot.send_message(
        chat_id,
        f"⏰ <b>Напоминание:</b> {text}",
        parse_mode="HTML",
        reply_markup=get_reminder_keyboard(task_id),
    )

    # Планируем контрольный переспрос через 45 минут
    schedule_followup_check(context.job_queue, chat_id, task_id, text, delay_minutes=45)


def schedule_followup_check(job_queue, chat_id: int, task_id: int, text: str, delay_minutes: int = 45):
    """Планирует контрольный опрос, если задача не будет выполнена вовремя."""
    if not job_queue:
        return
    job_queue.run_once(
        send_followup_reminder,
        when=timedelta(minutes=delay_minutes),
        chat_id=chat_id,
        data=(task_id, text),
        name=f"followup_{chat_id}_{task_id}",
    )


async def send_followup_reminder(context: ContextTypes.DEFAULT_TYPE):
    """Контрольный переспрос: проверяет, была ли задача закрыта."""
    chat_id = context.job.chat_id
    task_id, text = context.job.data
    task = get_task_by_id(chat_id, task_id)
    if not task or task.get("status") == "done":
        return

    await context.bot.send_message(
        chat_id,
        f"🔔 <b>Контрольный вопрос:</b>\nЗадача «{text}» всё еще не отмечена выполненной.\nУдалось сделать?",
        parse_mode="HTML",
        reply_markup=get_followup_keyboard(task_id),
    )


def schedule_task_reminder(
    job_queue, chat_id: int, task_id: int, text: str, due_time_str: str | None, snooze_count: int = 0
):
    due_dt = _parse_due_datetime(due_time_str) if due_time_str else None
    if due_dt and due_dt > datetime.now(BOT_TZ):
        job_queue.run_once(
            send_task_reminder,
            when=due_dt,
            chat_id=chat_id,
            data=(task_id, text, snooze_count),
            name=f"task_{chat_id}_{task_id}",
        )


async def _safe_delete_message(bot, chat_id: int, message_id: int | None):
    """Удаляет устаревшее сообщение (например, преднапоминание за 15 мин), не падая при ошибке."""
    if not message_id:
        return
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        pass


async def send_recurring_pre_reminder(context: ContextTypes.DEFAULT_TYPE):
    """Предварительное напоминание (за N минут до регулярного события)."""
    chat_id = context.job.chat_id
    task_id, text, remind_before = context.job.data
    task = get_task_by_id(chat_id, task_id)
    if not task:
        return

    now_dt = datetime.now(BOT_TZ)
    orig_date = (now_dt + timedelta(minutes=remind_before)).date().isoformat()
    if get_recurring_override(chat_id, task_id, orig_date):
        return  # На эту дату есть разовый перенос или пропуск

    event_time = task.get("recurring_time") or now_dt.strftime("%H:%M")
    msg = await context.bot.send_message(
        chat_id,
        f"⏳ <b>Через {remind_before} мин. ({event_time}):</b> {html.escape(text)}",
        parse_mode="HTML",
        reply_markup=get_recurring_pre_keyboard(task_id, orig_date),
    )
    set_recurring_pre_msg(chat_id, task_id, msg.message_id, orig_date)


async def send_recurring_reminder(context: ContextTypes.DEFAULT_TYPE):
    """Срабатывание регулярного напоминания (с автоудалением преднапоминания за 15 мин)."""
    chat_id = context.job.chat_id
    task_id, text = context.job.data
    task = get_task_by_id(chat_id, task_id)
    if not task:
        return

    today_str = datetime.now(BOT_TZ).date().isoformat()
    if get_recurring_override(chat_id, task_id, today_str):
        return  # На сегодня событие перенесено разово или отменено

    if task.get("last_pre_msg_id") and task.get("last_pre_date") == today_str:
        await _safe_delete_message(context.bot, chat_id, task["last_pre_msg_id"])
        set_recurring_pre_msg(chat_id, task_id, None, None)

    is_weekly_or_pre = bool(task.get("exclude_days")) or (task.get("remind_before_minutes") or 0) > 0
    if is_weekly_or_pre:
        header = f"🔔 <b>Сейчас ({task.get('recurring_time', '')}):</b> {html.escape(text)}"
    else:
        header = f"🔁 <b>Регулярное дело:</b> {html.escape(text)}"

    await context.bot.send_message(
        chat_id,
        header,
        parse_mode="HTML",
        reply_markup=get_recurring_keyboard(task_id, today_str),
    )
    _last_fired[chat_id] = (text, 0)
    _last_fired_recurring[chat_id] = task_id
    log_recurring_fired(chat_id, task_id)


async def send_override_pre_reminder(context: ContextTypes.DEFAULT_TYPE):
    """Предварительное напоминание за 15 мин для разово перенесенного события."""
    chat_id = context.job.chat_id
    task_id, orig_date, text, new_due_time, remind_before = context.job.data
    ov = get_recurring_override(chat_id, task_id, orig_date)
    if not ov or ov.get("status") != "active" or ov.get("new_due_time") != new_due_time:
        return

    time_only = new_due_time.split(" ")[1] if " " in new_due_time else new_due_time
    msg = await context.bot.send_message(
        chat_id,
        f"⏳ <b>Через {remind_before} мин. ({time_only}, перенесено):</b> {html.escape(text)}",
        parse_mode="HTML",
        reply_markup=get_recurring_pre_keyboard(task_id, orig_date),
    )
    set_override_pre_msg(ov["id"], msg.message_id)


async def send_override_main_reminder(context: ContextTypes.DEFAULT_TYPE):
    """Основное напоминание для разово перенесенного события (удаляет 15-минутное сообщение)."""
    chat_id = context.job.chat_id
    task_id, orig_date, text, new_due_time = context.job.data
    ov = get_recurring_override(chat_id, task_id, orig_date)
    if not ov or ov.get("status") != "active" or ov.get("new_due_time") != new_due_time:
        return

    if ov.get("pre_msg_id"):
        await _safe_delete_message(context.bot, chat_id, ov["pre_msg_id"])
        set_override_pre_msg(ov["id"], None)

    update_override_status(chat_id, task_id, orig_date, "fired")
    time_only = new_due_time.split(" ")[1] if " " in new_due_time else new_due_time
    await context.bot.send_message(
        chat_id,
        f"🔔 <b>Сейчас ({time_only}, перенесено):</b> {html.escape(text)}",
        parse_mode="HTML",
        reply_markup=get_recurring_keyboard(task_id, orig_date),
    )
    _last_fired[chat_id] = (text, 0)
    _last_fired_recurring[chat_id] = task_id
    log_recurring_fired(chat_id, task_id)


def _clear_recurring_jobs(job_queue, chat_id: int, task_id: int):
    if not job_queue:
        return
    for prefix in ("recurring_", "recurring_pre_"):
        for job in job_queue.get_jobs_by_name(f"{prefix}{chat_id}_{task_id}"):
            job.schedule_removal()


def _clear_override_jobs(job_queue, chat_id: int, task_id: int, orig_date: str):
    if not job_queue:
        return
    for prefix in ("rec_ov_pre_", "rec_ov_main_"):
        for job in job_queue.get_jobs_by_name(f"{prefix}{chat_id}_{task_id}_{orig_date}"):
            job.schedule_removal()


def schedule_recurring_reminder(
    job_queue,
    chat_id: int,
    task_id: int,
    text: str,
    recurring_time_str: str,
    exclude_days: list[str],
    remind_before_minutes: int = 0,
):
    if not job_queue or not recurring_time_str:
        return
    _clear_recurring_jobs(job_queue, chat_id, task_id)

    hour, minute = map(int, recurring_time_str.split(":"))
    excluded_set = {d.strip() for d in exclude_days if d and d.strip() in ALL_WEEKDAYS}
    active_py_days = [PYTHON_WEEKDAYS[d] for d in ALL_WEEKDAYS if d not in excluded_set]
    if not active_py_days:
        return

    ptb_days = tuple(sorted(PTB_WEEKDAYS[ALL_WEEKDAYS[d]] for d in active_py_days))
    job_queue.run_daily(
        send_recurring_reminder,
        time=dtime(hour=hour, minute=minute, tzinfo=BOT_TZ),
        days=ptb_days,
        chat_id=chat_id,
        data=(task_id, text),
        name=f"recurring_{chat_id}_{task_id}",
    )

    if remind_before_minutes and remind_before_minutes > 0:
        total_min = hour * 60 + minute - remind_before_minutes
        day_shift = 0
        while total_min < 0:
            total_min += 24 * 60
            day_shift -= 1
        pre_hour, pre_minute = divmod(total_min, 60)
        pre_ptb_days = tuple(sorted(PTB_WEEKDAYS[ALL_WEEKDAYS[(d + day_shift) % 7]] for d in active_py_days))
        job_queue.run_daily(
            send_recurring_pre_reminder,
            time=dtime(hour=pre_hour, minute=pre_minute, tzinfo=BOT_TZ),
            days=pre_ptb_days,
            chat_id=chat_id,
            data=(task_id, text, remind_before_minutes),
            name=f"recurring_pre_{chat_id}_{task_id}",
        )


def schedule_recurring_override(
    job_queue,
    chat_id: int,
    task_id: int,
    orig_date: str,
    text: str,
    new_due_time: str | None,
    remind_before_minutes: int = 0,
):
    if not job_queue:
        return
    _clear_override_jobs(job_queue, chat_id, task_id, orig_date)
    if not new_due_time:
        return

    due_dt = _parse_due_datetime(new_due_time)
    if not due_dt:
        return
    now_dt = datetime.now(BOT_TZ)

    if remind_before_minutes and remind_before_minutes > 0:
        pre_dt = due_dt - timedelta(minutes=remind_before_minutes)
        if pre_dt > now_dt:
            job_queue.run_once(
                send_override_pre_reminder,
                when=pre_dt,
                chat_id=chat_id,
                data=(task_id, orig_date, text, new_due_time, remind_before_minutes),
                name=f"rec_ov_pre_{chat_id}_{task_id}_{orig_date}",
            )

    if due_dt > now_dt:
        job_queue.run_once(
            send_override_main_reminder,
            when=due_dt,
            chat_id=chat_id,
            data=(task_id, orig_date, text, new_due_time),
            name=f"rec_ov_main_{chat_id}_{task_id}_{orig_date}",
        )


def _group_by_date(tasks: list[dict]) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for t in tasks:
        date_part = t["due_time"].split(" ")[0] if t["due_time"] else "No due date"
        grouped[date_part].append(t)
    return grouped


RU_MONTH_GENITIVE = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря"
]
RU_WEEKDAYS_LONG = [
    "Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"
]
RU_WEEKDAYS_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def _format_daily_time(t: dict) -> str:
    """Форматирует время для отображения в ежедневном расписании/календаре."""
    if t.get("is_recurring"):
        start_time = t["due_time"].split(" ")[1] if t.get("due_time") and " " in t["due_time"] else ""
        if t.get("status") == "done":
            return f"✅🔁 {start_time}"
        if t.get("is_override"):
            return f"🔁⚡ {start_time}"
        return f"🔁 {start_time}"
    if t.get("status") == "in_progress":
        return "⏳ В процессе"
    if not t.get("due_time"):
        return "📝"
    start_time = t["due_time"].split(" ")[1] if " " in t["due_time"] else t["due_time"]
    if t.get("end_time"):
        end_time = t["end_time"].split(" ")[1] if " " in t["end_time"] else t["end_time"]
        return f"⏱ {start_time} – {end_time}"
    return f"⏰ {start_time}"


def _format_task_due(t: dict) -> str:
    """Форматирует метку времени (с учетом диапазона start - end) и подсветкой просроченных задач."""
    if t.get("status") == "in_progress":
        return " (⏳ в процессе)"

    if not t.get("due_time"):
        today_iso = date.today().isoformat()
        if t.get("created_at", "").startswith(today_iso):
            return " (📝 сегодня в течение дня)"
        return " (📝 заметка)"

    due_dt = _parse_due_datetime(t["due_time"])
    now_dt = datetime.now(BOT_TZ)
    is_overdue = due_dt and due_dt < now_dt and t.get("status") != "done"

    start_part = t["due_time"]
    end_part = t.get("end_time")

    if end_part:
        if start_part[:10] == end_part[:10] and " " in end_part:
            time_range = f"{start_part} – {end_part.split(' ')[1]}"
        else:
            time_range = f"{start_part} – {end_part}"
        prefix = "⚠️ (просрочено: " if is_overdue else " (⏱ "
        return f" {prefix}{time_range})"

    if is_overdue:
        return f" ⚠️ (просрочено: {start_part})"
    return f" (⏰ {start_part})"


def _build_calendar_view(chat_id: int, target_date: date) -> tuple[str, InlineKeyboardMarkup]:
    """Строит визуальный интерактивный календарь с сеткой недели и таймлайном выбранного дня."""
    start_of_week = target_date - timedelta(days=target_date.weekday())
    end_of_week = start_of_week + timedelta(days=6)

    dates_with_tasks = get_task_dates_in_range(chat_id, start_of_week.isoformat(), end_of_week.isoformat())

    # Кнопки дней недели (Row 1: Пн-Чт, Row 2: Пт-Вс)
    week_buttons_row1 = []
    week_buttons_row2 = []

    for i in range(7):
        cur_day = start_of_week + timedelta(days=i)
        wd_name = RU_WEEKDAYS_SHORT[i]
        day_num = cur_day.day

        if cur_day == target_date:
            btn_label = f"• {wd_name} {day_num} •"
        elif cur_day.isoformat() in dates_with_tasks:
            btn_label = f"{wd_name} {day_num}•"
        else:
            btn_label = f"{wd_name} {day_num}"

        btn = InlineKeyboardButton(btn_label, callback_data=f"cal_d:{cur_day.isoformat()}")
        if i < 4:
            week_buttons_row1.append(btn)
        else:
            week_buttons_row2.append(btn)

    # Кнопки навигации (Row 3)
    prev_week = start_of_week - timedelta(days=7)
    next_week = start_of_week + timedelta(days=7)
    today_dt = date.today()

    nav_row = [
        InlineKeyboardButton("◀ Пред. неделя", callback_data=f"cal_w:{prev_week.isoformat()}"),
        InlineKeyboardButton("Сегодня", callback_data=f"cal_d:{today_dt.isoformat()}"),
        InlineKeyboardButton("След. неделя ▶", callback_data=f"cal_w:{next_week.isoformat()}"),
    ]

    # Данные за выбранный день (обычные задачи + регулярные/еженедельные события)
    date_iso = target_date.isoformat()
    one_time_tasks = get_tasks_for_date(chat_id, date_iso)
    rec_events = get_recurring_events_for_date(chat_id, date_iso)
    tasks = sorted(
        one_time_tasks + rec_events,
        key=lambda x: (0 if x.get("status") == "in_progress" else (2 if not x.get("due_time") else 1), x.get("due_time") or "9999", x["id"]),
    )
    day_name = RU_WEEKDAYS_LONG[target_date.weekday()]
    month_name = RU_MONTH_GENITIVE[target_date.month - 1]

    header = f"📅 <b>Календарь: {day_name}, {target_date.day} {month_name}</b>\n━━━━━━━━━━━━━━━━━━━━"

    check_buttons = []
    if not tasks:
        content = "<i>✨ На этот день ничего не запланировано.</i>"
    else:
        # Локальная нумерация от 1 до N (для разовых задач)
        _last_list_mapping[chat_id] = {
            i + 1: t["id"] for i, t in enumerate(tasks) if not t.get("is_recurring")
        }

        lines = []
        chk_row = []
        for i, t in enumerate(tasks, 1):
            time_badge = _format_daily_time(t)
            mark = "🔴 " if t["priority"] == "high" else ""
            tag = RU_CATEGORY_TAGS.get(t.get("category"), "")
            lines.append(f"<b>{i}.</b> {time_badge} | {mark}{html.escape(t['text'])}{tag}")

            if t.get("is_recurring"):
                if t.get("status") != "done":
                    orig_d = t.get("orig_date") or date_iso
                    chk_row.append(
                        InlineKeyboardButton(f"{i}. ✅", callback_data=f"chk_rcal:{t['id']}:{orig_d}:{date_iso}")
                    )
            else:
                chk_row.append(InlineKeyboardButton(f"{i}. ✅", callback_data=f"chk_cal:{t['id']}:{date_iso}"))

            if len(chk_row) == 4:
                check_buttons.append(chk_row)
                chk_row = []

        if chk_row:
            check_buttons.append(chk_row)

        content = "\n".join(lines)

    all_keyboard_rows = []
    if check_buttons:
        all_keyboard_rows.extend(check_buttons)
    all_keyboard_rows.append(week_buttons_row1)
    all_keyboard_rows.append(week_buttons_row2)
    all_keyboard_rows.append(nav_row)

    text_reply = f"{header}\n{content}"
    return text_reply, InlineKeyboardMarkup(all_keyboard_rows)


def _build_checklist(chat_id: int, category: str = "all") -> tuple[str, InlineKeyboardMarkup]:
    """Строит интерактивный чек-лист дел с кнопками зачеркивания и фильтрами по категориям."""
    cat_filter = None if category in (None, "all", "") else category
    tasks = list_pending_tasks(chat_id, category=cat_filter)
    cat_name = RU_CATEGORIES.get(category, "📋 Все задачи")

    _last_list_mapping[chat_id] = {i + 1: t["id"] for i, t in enumerate(tasks)}

    filter_row = [
        InlineKeyboardButton("• Все •" if category == "all" else "📋 Все", callback_data="flt:all"),
        InlineKeyboardButton("• Покупки •" if category == "shopping" else "🛒 Покупки", callback_data="flt:shopping"),
        InlineKeyboardButton("• Работа •" if category == "work" else "💼 Работа", callback_data="flt:work"),
        InlineKeyboardButton("• Идеи •" if category == "ideas" else "💡 Идеи", callback_data="flt:ideas"),
    ]

    if not tasks:
        text = f"<b>{cat_name}:</b>\n<i>Нет активных задач в этом списке.</i>"
        keyboard = InlineKeyboardMarkup([filter_row])
        return text, keyboard

    lines = [f"<b>{cat_name}</b> ({len(tasks)}):"]
    for i, t in enumerate(tasks):
        mark = "🔴 " if t["priority"] == "high" else ""
        tag = RU_CATEGORY_TAGS.get(t.get("category"), "")
        lines.append(f"{i + 1}. {mark}{t['text']}{_format_task_due(t)}{tag}")

    lines.append("\n<i>Нажмите кнопку ниже, чтобы отметить выполненной:</i>")

    # Кнопки для завершения задач (по 4 в ряд)
    check_buttons = []
    current_row = []
    for i, t in enumerate(tasks[:16]):  # до 16 задач в кнопках
        current_row.append(InlineKeyboardButton(f"{i + 1}. ✅", callback_data=f"chk:{t['id']}:{category}"))
        if len(current_row) == 4:
            check_buttons.append(current_row)
            current_row = []
    if current_row:
        check_buttons.append(current_row)

    check_buttons.append(filter_row)
    return "\n".join(lines), InlineKeyboardMarkup(check_buttons)


def _build_today_reply(chat_id: int) -> str:
    tasks = list_pending_tasks(chat_id)
    today_str = date.today().isoformat()
    now_dt = datetime.now(BOT_TZ)

    todays_tasks = [
        t for t in tasks
        if (t.get("due_time") and t["due_time"].startswith(today_str))
        or (t.get("status") in ("reminded", "in_progress"))
        or (not t.get("due_time") and t.get("created_at", "").startswith(today_str) and t.get("category") != "shopping")
    ]
    rec_today = [e for e in get_recurring_events_for_date(chat_id, today_str) if e.get("status") != "done"]

    if not todays_tasks and not rec_today:
        return "На сегодня нет запланированных задач."

    _last_list_mapping[chat_id] = {i + 1: t["id"] for i, t in enumerate(todays_tasks)}
    lines = ["📅 <b>Задачи на сегодня:</b>"]
    for i, t in enumerate(todays_tasks):
        mark = "🔴 " if t["priority"] == "high" else ""
        time_part = t["due_time"].split(" ")[1] if t.get("due_time") and " " in t["due_time"] else ""
        due_dt = _parse_due_datetime(t["due_time"]) if t.get("due_time") else None

        if t.get("status") == "in_progress":
            suffix = " (⏳ в процессе)"
        elif due_dt and due_dt < now_dt:
            suffix = f" (⚠️ просрочено: {time_part})" if time_part else " ⚠️ (просрочено)"
        elif time_part:
            suffix = f" (в {time_part})"
        else:
            suffix = " (📝 в течение дня)"

        tag = RU_CATEGORY_TAGS.get(t.get("category"), "")
        lines.append(f"{i + 1}. {mark}{t['text']}{suffix}{tag}")

    if rec_today:
        lines.append("\n🔁 <b>Регулярные события сегодня:</b>")
        for ev in rec_today:
            time_part = ev["due_time"].split(" ")[1] if " " in ev["due_time"] else ev["due_time"]
            ov_mark = " ⚡ перенесено" if ev.get("is_override") else ""
            tag = RU_CATEGORY_TAGS.get(ev.get("category"), "")
            lines.append(f"• {time_part}{ov_mark} — {html.escape(ev['text'])}{tag}")

    if todays_tasks:
        lines.append("\nЧтобы отметить выполненной: /done <номер>")
    return "\n".join(lines)


def _build_search_reply(chat_id: int, query: str) -> str:
    if not query:
        return "Укажите, что нужно найти (например: /search продукты)."

    tasks = list_pending_tasks(chat_id)
    matches = semantic_search(query, tasks, text_key="text", top_k=5, threshold=0.3)
    if not matches:
        return f"По запросу «{query}» ничего не найдено среди активных задач."

    _last_list_mapping[chat_id] = {i + 1: t["id"] for i, t in enumerate(matches)}
    lines = [f"🔍 Результаты поиска для «{query}» среди активных задач:"]
    for i, t in enumerate(matches):
        mark = "🔴 " if t["priority"] == "high" else ""
        lines.append(f"{i + 1}. {mark}{t['text']}{_format_task_due(t)}")
    lines.append("\nЧтобы отметить выполненной: /done <номер>")
    return "\n".join(lines)


def _build_history_reply(chat_id: int, query: str) -> str:
    if not query:
        return "Укажите, что найти в истории (например: /history финансы)."

    history = get_task_history(chat_id)
    if not history:
        return "В истории пока нет завершенных или архивных задач."

    matches = semantic_search(query, history, text_key="text", top_k=8, threshold=0.25)
    candidates_for_ai = matches if matches else history[:25]
    return generate_history_answer(query, candidates_for_ai)


async def search_history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    query = " ".join(context.args) if context.args else ""
    await update.message.reply_text(_build_history_reply(chat_id, query))


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    query = " ".join(context.args) if context.args else ""
    await update.message.reply_text(_build_search_reply(chat_id, query))


async def list_tasks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    text_reply, kb = _build_checklist(chat_id, category="all")
    await update.message.reply_text(text_reply, parse_mode="HTML", reply_markup=kb)


async def shopping_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    text_reply, kb = _build_checklist(chat_id, category="shopping")
    await update.message.reply_text(text_reply, parse_mode="HTML", reply_markup=kb)


def _build_bydate_reply(chat_id: int) -> str:
    tasks = list_pending_tasks(chat_id)
    if not tasks:
        return "У вас нет активных задач и заметок."

    grouped = _group_by_date(tasks)
    ordered_dates = sorted(grouped.keys(), key=lambda d: (d == "No due date", d))

    mapping = {}
    blocks = []
    counter = 1
    for date_str in ordered_dates:
        header = "📝 Без даты (заметки)" if date_str == "No due date" else f"📅 {date_str}"
        lines = [header]
        for t in grouped[date_str]:
            mapping[counter] = t["id"]
            mark = "🔴 " if t["priority"] == "high" else ""
            tag = RU_CATEGORY_TAGS.get(t.get("category"), "")
            lines.append(f"  {counter}. {mark}{t['text']}{_format_task_due(t)}{tag}")
            counter += 1
        blocks.append("\n".join(lines))

    _last_list_mapping[chat_id] = mapping
    blocks.append("Чтобы отметить выполненной: /done <номер>")
    return "\n\n".join(blocks)


async def bydate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    await update.message.reply_text(_build_bydate_reply(chat_id))


async def today_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    await update.message.reply_text(_build_today_reply(chat_id), parse_mode="HTML")


async def done_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    if not context.args:
        await update.message.reply_text("Использование: /done <номер> или /done <название задачи>")
        return

    arg = " ".join(context.args).strip()
    if arg.isdigit():
        reply = _mark_done_smart(chat_id, task_number=int(arg), job_queue=context.job_queue)
    else:
        reply = _mark_done_smart(chat_id, task_text=arg, job_queue=context.job_queue)
    await update.message.reply_text(reply)


def _format_recurring_schedule(
    recurring_time: str, exclude_days: list[str] | str | None, remind_before_minutes: int = 0
) -> str:
    """Форматирует расписание регулярного/еженедельного события на русском."""
    if isinstance(exclude_days, str):
        excluded = {d.strip() for d in exclude_days.split(",") if d.strip()}
    elif exclude_days:
        excluded = {d.strip() for d in exclude_days if d}
    else:
        excluded = set()

    active = [d for d in ALL_WEEKDAYS if d not in excluded]
    if not excluded:
        when_str = f"ежедневно в {recurring_time}"
    elif excluded == {"sat", "sun"}:
        when_str = f"по будням (Пн–Пт) в {recurring_time}"
    elif len(active) <= 4:
        days_str = ", ".join(RU_WEEKDAYS_CAP[d] for d in active)
        when_str = f"по {days_str} в {recurring_time}"
    else:
        skip_str = ", ".join(RU_WEEKDAYS[d] for d in ALL_WEEKDAYS if d in excluded)
        when_str = f"ежедневно в {recurring_time}, кроме {skip_str}"

    if remind_before_minutes and remind_before_minutes > 0:
        return f"{when_str} (🔔 за {remind_before_minutes} мин)"
    return when_str


def _get_next_recurring_date(
    task: dict, from_dt: datetime | None = None, allow_passed_today: bool = False
) -> date:
    """Находит ближайшую дату срабатывания регулярного события."""
    now_dt = from_dt or datetime.now(BOT_TZ)
    excluded = {d.strip() for d in (task.get("exclude_days") or "").split(",") if d.strip()}
    r_time = task.get("recurring_time") or "09:00"
    try:
        hh, mm = map(int, r_time.split(":"))
    except ValueError:
        hh, mm = 9, 0

    for offset in range(8):
        cand_date = now_dt.date() + timedelta(days=offset)
        wd_code = ALL_WEEKDAYS[cand_date.weekday()]
        if wd_code in excluded:
            continue
        if offset == 0 and not allow_passed_today:
            cand_dt = datetime(cand_date.year, cand_date.month, cand_date.day, hh, mm, tzinfo=BOT_TZ)
            if cand_dt <= now_dt:
                continue
        return cand_date
    return now_dt.date()


def _build_recurring_reply(chat_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    tasks = list_recurring_tasks(chat_id)
    if not tasks:
        return "Нет активных регулярных и еженедельных событий.", None

    _recurring_mapping[chat_id] = {i + 1: t["id"] for i, t in enumerate(tasks)}
    active_overrides = list_active_recurring_overrides(chat_id)
    ov_by_task: dict[int, list[dict]] = defaultdict(list)
    for ov in active_overrides:
        ov_by_task[ov["task_id"]].append(ov)

    lines = ["🔁 <b>Регулярные и еженедельные события:</b>"]
    buttons = []
    for i, t in enumerate(tasks, 1):
        sched = _format_recurring_schedule(
            t["recurring_time"], t.get("exclude_days"), t.get("remind_before_minutes") or 0
        )
        tag = RU_CATEGORY_TAGS.get(t.get("category"), "")
        lines.append(f"<b>{i}.</b> {html.escape(t['text'])} — {sched}{tag}")
        for ov in ov_by_task.get(t["id"], []):
            lines.append(f"   ⚡ <i>Разовый перенос ({ov['orig_date']} ➔ {ov['new_due_time']})</i>")

        if i <= 8:
            buttons.append([
                InlineKeyboardButton(f"{i}. ✏️ Перенести / настроить", callback_data=f"rec_menu:{t['id']}"),
                InlineKeyboardButton(f"{i}. 🗑", callback_data=f"rec_del:{t['id']}"),
            ])

    lines.append("\n<i>Можно писать прямо в чат: «перенеси созвон на 15:00 навсегда» или «перенеси сегодняшний созвон на 16:30».</i>")
    kb = InlineKeyboardMarkup(buttons) if buttons else None
    return "\n".join(lines), kb


async def recurring_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    text_reply, kb = _build_recurring_reply(chat_id)
    await update.message.reply_text(text_reply, parse_mode="HTML", reply_markup=kb)


def _stop_recurring_by_number(
    chat_id: int, task_number: int | None, job_queue, task_text: str | None = None
) -> str:
    task_id = None
    if task_number is not None:
        task_id = _recurring_mapping.get(chat_id, {}).get(task_number)
        if task_id is None:
            tasks = list_recurring_tasks(chat_id)
            if 1 <= task_number <= len(tasks):
                task_id = tasks[task_number - 1]["id"]
    elif task_text:
        matched = find_recurring_task_by_text(chat_id, task_text)
        if matched:
            task_id = matched["id"]

    if task_id is None:
        return "Регулярное событие не найдено. Проверьте список через /recurring."

    task = get_task_by_id(chat_id, task_id)
    name = task.get("text", f"#{task_id}") if task else f"#{task_id}"
    _clear_recurring_jobs(job_queue, chat_id, task_id)
    for ov in list_active_recurring_overrides(chat_id):
        if ov["task_id"] == task_id:
            _clear_override_jobs(job_queue, chat_id, task_id, ov["orig_date"])
    delete_task(chat_id, task_id)
    return f"🗑 Регулярное событие «{name}» отключено и удалено."


async def stop_recurring_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not context.args:
        await update.message.reply_text("Использование: /stoprecurring <номер или название из /recurring>")
        return

    arg = " ".join(context.args).strip()
    if arg.isdigit():
        reply = _stop_recurring_by_number(chat_id, int(arg), context.job_queue)
    else:
        reply = _stop_recurring_by_number(chat_id, None, context.job_queue, task_text=arg)
    await update.message.reply_text(reply)


async def _apply_recurring_once_reschedule(
    chat_id: int,
    task: dict,
    orig_date: str,
    new_due_time: str,
    job_queue,
    bot=None,
) -> str:
    """Применяет разовый перенос одного экземпляра регулярного события (не меняя общее расписание)."""
    task_id = task["id"]
    remind_before = task.get("remind_before_minutes") or 0

    # Удаляем старое преднапоминание в чате, если оно уже сработало для orig_date
    if bot:
        if task.get("last_pre_msg_id") and task.get("last_pre_date") == orig_date:
            await _safe_delete_message(bot, chat_id, task["last_pre_msg_id"])
            set_recurring_pre_msg(chat_id, task_id, None, None)
        existing_ov = get_recurring_override(chat_id, task_id, orig_date)
        if existing_ov and existing_ov.get("pre_msg_id"):
            await _safe_delete_message(bot, chat_id, existing_ov["pre_msg_id"])
            set_override_pre_msg(existing_ov["id"], None)

    upsert_recurring_override(chat_id, task_id, orig_date, new_due_time, status="active")
    schedule_recurring_override(
        job_queue, chat_id, task_id, orig_date, task["text"], new_due_time, remind_before_minutes=remind_before
    )

    pre_note = f" (напомню за {remind_before} мин и в момент начала)" if remind_before > 0 else ""
    return (
        f"📅 <b>Перенесено единоразово:</b> «{html.escape(task['text'])}»\n"
        f"• Дата {orig_date} ➔ <b>{new_due_time}</b>{pre_note}\n"
        f"<i>Постоянное расписание на остальные дни сохранено.</i>"
    )


async def _apply_recurring_permanent_reschedule(
    chat_id: int,
    task: dict,
    new_time: str | None,
    new_exclude_days: list[str] | None,
    job_queue,
    bot=None,
) -> str:
    """Постоянно (навсегда) переносит регулярное/еженедельное событие на новое время и/или дни."""
    task_id = task["id"]
    target_time = new_time or task["recurring_time"]
    if new_exclude_days is not None:
        target_exclude = new_exclude_days
    else:
        target_exclude = [d.strip() for d in (task.get("exclude_days") or "").split(",") if d.strip()]
    remind_before = task.get("remind_before_minutes") or 0

    if bot and task.get("last_pre_msg_id"):
        await _safe_delete_message(bot, chat_id, task["last_pre_msg_id"])
        set_recurring_pre_msg(chat_id, task_id, None, None)

    update_recurring_schedule(
        chat_id, task_id, recurring_time=target_time, exclude_days=target_exclude
    )
    schedule_recurring_reminder(
        job_queue, chat_id, task_id, task["text"], target_time, target_exclude,
        remind_before_minutes=remind_before,
    )
    sched_str = _format_recurring_schedule(target_time, target_exclude, remind_before)
    return f"🔁 <b>Расписание изменено навсегда:</b> «{html.escape(task['text'])}»\n• Новое время: <b>{sched_str}</b>"


async def _handle_reschedule_recurring_intent(
    chat_id: int, parsed: dict, job_queue, bot=None
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Обрабатывает текстовую/голосовую просьбу перенести регулярное или разовое событие."""
    query = (parsed.get("task") or "").strip()
    rec_task = find_recurring_task_by_text(chat_id, query) if query else None

    new_time = parsed.get("new_time")
    new_date = parsed.get("new_date")
    new_days = parsed.get("new_days")
    orig_date = parsed.get("orig_date")
    scope = parsed.get("reschedule_scope") or "ask"

    # Если регулярное событие не найдено — пробуем найти разовую задачу и перенести её
    if not rec_task:
        one_time = find_task_by_text(chat_id, query) if query else None
        if one_time and (new_time or new_date):
            target_d = new_date or (
                one_time["due_time"].split(" ")[0] if one_time.get("due_time") and " " in one_time["due_time"] else date.today().isoformat()
            )
            target_t = new_time or (
                one_time["due_time"].split(" ")[1] if one_time.get("due_time") and " " in one_time["due_time"] else "09:00"
            )
            new_due = f"{target_d} {target_t}"
            update_task_due_time(chat_id, one_time["id"], new_due, one_time.get("snooze_count", 0))
            if job_queue:
                for job in job_queue.get_jobs_by_name(f"task_{chat_id}_{one_time['id']}"):
                    job.schedule_removal()
                schedule_task_reminder(job_queue, chat_id, one_time["id"], one_time["text"], new_due, snooze_count=one_time.get("snooze_count", 0))
            return f"📅 Задача «{html.escape(one_time['text'])}» перенесена на <b>{new_due}</b>.", None
        return "Не нашел подходящее регулярное событие или задачу. Проверьте список: /recurring или /list", None

    # Определяем новые exclude_days, если указаны новые дни недели
    new_exclude_days = None
    if isinstance(new_days, list) and new_days:
        valid = {d for d in new_days if d in ALL_WEEKDAYS}
        if valid:
            new_exclude_days = [d for d in ALL_WEEKDAYS if d not in valid]
            scope = "permanent"  # Смена дней недели недели по смыслу постоянная

    if scope == "permanent":
        if not new_time and new_exclude_days is None:
            return "Укажите новое время или дни недели (например: «на 15:00 навсегда»).", None
        reply = await _apply_recurring_permanent_reschedule(
            chat_id, rec_task, new_time, new_exclude_days, job_queue, bot=bot
        )
        return reply, None

    # Для "once" или "ask" определяем ближайшую/целевую исходную дату
    resolved_orig = orig_date or _get_next_recurring_date(rec_task, allow_passed_today=False).isoformat()
    resolved_new_date = new_date or resolved_orig
    resolved_new_time = new_time or rec_task["recurring_time"]
    new_due = f"{resolved_new_date} {resolved_new_time}"

    if scope == "once" or new_date is not None:
        reply = await _apply_recurring_once_reschedule(
            chat_id, rec_task, resolved_orig, new_due, job_queue, bot=bot
        )
        return reply, None

    # Неоднозначный перенос (не указано "разово" или "навсегда") — спрашиваем в 1 клик
    hhmm = resolved_new_time.replace(":", "")
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"📅 Только {resolved_orig} ➔ {resolved_new_time}",
                callback_data=f"ro:{rec_task['id']}:{resolved_orig}:{resolved_new_date}:{hhmm}",
            ),
        ],
        [
            InlineKeyboardButton(
                f"🔁 Навсегда (все на {resolved_new_time})",
                callback_data=f"rp:{rec_task['id']}:{hhmm}",
            ),
        ],
        [
            InlineKeyboardButton("❌ Отмена", callback_data="rec_cancel_prompt"),
        ],
    ])
    return (
        f"❓ Как перенести регулярное событие «<b>{html.escape(rec_task['text'])}</b>» на <b>{resolved_new_time}</b>?",
        kb,
    )


async def _handle_pending_recurring_input(
    chat_id: int, text: str, job_queue, bot=None
) -> str | None:
    """Обрабатывает ответ пользователя после нажатия кнопки ручного переноса."""
    pending = _pending_recurring_action.get(chat_id)
    if not pending:
        return None

    low = text.strip().lower()
    if low in ("отмена", "cancel", "/cancel", "стоп"):
        _pending_recurring_action.pop(chat_id, None)
        return "Перенос отменен."

    task_id = pending["task_id"]
    task = get_task_by_id(chat_id, task_id)
    if not task:
        _pending_recurring_action.pop(chat_id, None)
        return "Событие не найдено (возможно, уже удалено)."

    parsed_edit = parse_schedule_edit(text)
    new_time = parsed_edit.get("new_time")
    new_date = parsed_edit.get("new_date")
    new_days = parsed_edit.get("new_days")

    if not new_time and not new_days and not new_date:
        return (
            "Не понял формат времени. Напишите, например: <code>15:30</code>, "
            "<code>завтра 11:00</code> или <code>отмена</code>."
        )

    _pending_recurring_action.pop(chat_id, None)

    if pending["mode"] == "once":
        orig_date = pending.get("orig_date") or _get_next_recurring_date(task, allow_passed_today=True).isoformat()
        target_date = new_date or orig_date
        target_time = new_time or task["recurring_time"]
        return await _apply_recurring_once_reschedule(
            chat_id, task, orig_date, f"{target_date} {target_time}", job_queue, bot=bot
        )

    new_exclude_days = None
    if isinstance(new_days, list) and new_days:
        valid = {d for d in new_days if d in ALL_WEEKDAYS}
        if valid:
            new_exclude_days = [d for d in ALL_WEEKDAYS if d not in valid]
    return await _apply_recurring_permanent_reschedule(
        chat_id, task, new_time, new_exclude_days, job_queue, bot=bot
    )


async def _process_parsed_task(chat_id: int, parsed: dict, job_queue) -> str:
    """Общая логика сохранения задач и заметок (для текста и голоса)."""
    if parsed.get("recurring"):
        category = parsed.get("category", "general")
        rec_time = parsed.get("recurring_time") or "09:00"
        excl_days = parsed.get("exclude_days") or []
        remind_before = parsed.get("remind_before_minutes")
        if remind_before is None:
            remind_before = 15 if excl_days else 0

        task_id = add_recurring_task(
            chat_id, parsed["task"], rec_time, excl_days,
            category=category, remind_before_minutes=int(remind_before),
        )
        schedule_recurring_reminder(
            job_queue, chat_id, task_id, parsed["task"], rec_time, excl_days,
            remind_before_minutes=int(remind_before),
        )
        sched_str = _format_recurring_schedule(rec_time, excl_days, int(remind_before))
        tag = RU_CATEGORY_TAGS.get(category, "")
        extra = "\n<i>Напоминание за 15 мин автоматически удалится в момент начала события.</i>" if int(remind_before) > 0 else ""
        return f"🔁 <b>Регулярное событие создано:</b> {html.escape(parsed['task'])} — {sched_str}{tag}{extra}"

    priority = parsed.get("priority", "normal")
    category = parsed.get("category", "general")
    due_time = parsed.get("due_time")
    end_time = parsed.get("end_time")

    task_id = add_task(
        chat_id, parsed["task"], due_time, priority, snooze_count=0, category=category, end_time=end_time
    )
    schedule_task_reminder(job_queue, chat_id, task_id, parsed["task"], due_time, snooze_count=0)

    if due_time and end_time:
        if due_time[:10] == end_time[:10] and " " in end_time:
            due_str = f" (⏱ {due_time} – {end_time.split(' ')[1]})"
        else:
            due_str = f" (⏱ {due_time} – {end_time})"
    elif due_time:
        due_str = f" (⏰ {due_time})"
    else:
        due_str = " (📝 заметка)"

    mark = "🔴 " if priority == "high" else ""
    tag = RU_CATEGORY_TAGS.get(category, "")

    # Проверка наложений (conflict detection)
    conflict_note = ""
    if due_time:
        conflicts = check_time_conflict(chat_id, due_time, end_time, exclude_id=task_id)
        if conflicts:
            conflict_names = []
            for c in conflicts[:2]:
                c_time = c["due_time"].split(" ")[1] if " " in c["due_time"] else c["due_time"]
                if c.get("end_time") and " " in c["end_time"]:
                    c_time = f"{c_time} – {c['end_time'].split(' ')[1]}"
                conflict_names.append(f"«{c['text']}» ({c_time})")
            conflict_note = f"\n⚠️ <i>Внимание: пересекается по времени с {', '.join(conflict_names)}</i>"

    return f"✅ <b>Добавлено:</b> {mark}{html.escape(parsed['task'])}{due_str}{tag}{conflict_note}"


def _mark_done_smart(
    chat_id: int, task_number: int | None = None, task_text: str | None = None, job_queue=None
) -> str:
    """Умное завершение задачи по номеру или фрагменту названия."""
    target_id = None
    target_text = ""

    # 1. Поиск по тексту (например: "я купил молоко", "сдал отчет")
    if task_text:
        matched = find_task_by_text(chat_id, task_text)
        if matched:
            target_id = matched["id"]
            target_text = matched["text"]

    # 2. Поиск по локальному номеру
    elif task_number is not None:
        target_id = _last_list_mapping.get(chat_id, {}).get(task_number)
        if target_id is None:
            active_tasks = list_pending_tasks(chat_id)
            if 1 <= task_number <= len(active_tasks):
                target_id = active_tasks[task_number - 1]["id"]
                target_text = active_tasks[task_number - 1]["text"]

        if target_id is not None and not target_text:
            task = get_task_by_id(chat_id, target_id)
            target_text = task.get("text", f"#{task_number}") if task else f"#{task_number}"

    if target_id is not None:
        if mark_done(chat_id, target_id):
            if job_queue:
                for job in job_queue.get_jobs_by_name(f"followup_{chat_id}_{target_id}"):
                    job.schedule_removal()
            return f"✅ Выполнено: «{target_text}»!"
        return f"Задача «{target_text}» уже была завершена ранее."

    recurring_task_id = _last_fired_recurring.get(chat_id)
    if recurring_task_id is not None:
        mark_recurring_done(chat_id, recurring_task_id)
        return "Отлично! Регулярная привычка отмечена выполненной за сегодня. 🔥"

    return "Не понял, какую задачу отметить. Вы можете указать номер (например, /done 1) или написать: «сделал <название задачи>»."


def _mark_in_progress_smart(
    chat_id: int, task_number: int | None = None, task_text: str | None = None, job_queue=None
) -> tuple[str, InlineKeyboardMarkup | None]:
    """Умный перевод задачи в статус 'in_progress' по номеру или фрагменту текста."""
    target_id = None
    target_text = ""

    if task_text:
        matched = find_task_by_text(chat_id, task_text)
        if matched:
            target_id = matched["id"]
            target_text = matched["text"]
    elif task_number is not None:
        target_id = _last_list_mapping.get(chat_id, {}).get(task_number)
        if target_id is None:
            active_tasks = list_pending_tasks(chat_id)
            if 1 <= task_number <= len(active_tasks):
                target_id = active_tasks[task_number - 1]["id"]
                target_text = active_tasks[task_number - 1]["text"]

        if target_id is not None and not target_text:
            task = get_task_by_id(chat_id, target_id)
            target_text = task.get("text", f"#{task_number}") if task else f"#{task_number}"
    else:
        fired = _last_fired.get(chat_id)
        if fired:
            text_fired, _ = fired
            matched = find_task_by_text(chat_id, text_fired)
            if matched:
                target_id = matched["id"]
                target_text = matched["text"]

    if target_id is not None:
        mark_in_progress(chat_id, target_id)
        if job_queue:
            for job in job_queue.get_jobs_by_name(f"followup_{chat_id}_{target_id}"):
                job.schedule_removal()
            for job in job_queue.get_jobs_by_name(f"task_{chat_id}_{target_id}"):
                job.schedule_removal()

        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Завершить", callback_data=f"done:{target_id}"),
                InlineKeyboardButton("⏰ Напомнить через 1 час", callback_data=f"snooze:{target_id}:60"),
            ]
        ])
        return (
            f"⏳ <b>В процессе:</b> «{target_text}»\n"
            f"Отличный фокус! Не буду отвлекать уведомлениями. Как завершите — нажмите кнопку ниже:",
            kb,
        )

    return (
        "Не понял, какую задачу перевести в статус «В процессе». Укажите номер или название (например: «делаю отчет»).",
        None,
    )


def _extract_stems(text: str) -> set[str]:
    """Извлекает грубые основы слов для оценки смыслового пересечения текста."""
    stop_words = {
        "нужно", "надо", "чтобы", "если", "для", "или", "как", "при", "что",
        "это", "быть", "того", "чтоб", "также", "еще", "уже", "все", "всё",
    }
    stems = set()
    for w in re.findall(r"[а-яёa-z0-9]+", text.lower()):
        if len(w) <= 2 or w in stop_words:
            continue
        stems.add(w[:4] if len(w) >= 5 else w[:3])
    return stems


def _is_note_redundant_with_tasks(title: str, summary: str, tasks: list[dict]) -> bool:
    """Проверяет, не дублирует ли конспект заметки уже созданные из этого сообщения задачи."""
    if not tasks:
        return False
    note_stems = _extract_stems(f"{title} {summary}")
    if not note_stems:
        return True
    all_task_stems: set[str] = set()
    for t in tasks:
        t_stems = _extract_stems(t.get("text", ""))
        all_task_stems |= t_stems
        if t_stems and len(t_stems & note_stems) / len(t_stems) >= 0.6 and len(t_stems & note_stems) / len(note_stems) >= 0.45:
            return True
    if all_task_stems and len(all_task_stems & note_stems) / len(note_stems) >= 0.55:
        return True
    return False


async def _process_smart_voice_note(chat_id: int, text: str, duration: int, job_queue) -> str:
    """Обрабатывает длинный монолог/поток сознания (AudioPen style):
    структурирует мысли, выделяет задачи с дедлайнами и сохраняет их в базу данных."""
    smart = structure_smart_note(text)

    title = smart.get("title") or "Голосовая заметка"
    summary = smart.get("summary") or text
    key_points = smart.get("key_points") or []
    category = smart.get("category") or "general"
    save_separate_note = bool(smart.get("save_separate_note", False))
    action_items = smart.get("action_items") or []

    created_tasks = []
    for item in action_items:
        task_text = item.get("task", "").strip()
        if not task_text:
            continue
        due_time = item.get("due_time")
        end_time = item.get("end_time")
        priority = item.get("priority", "normal")
        item_cat = item.get("category") or category
        if item_cat not in RU_CATEGORIES and item_cat != "general":
            item_cat = category

        # Защита от случайного дубля одной и той же задачи внутри action_items
        new_stems = _extract_stems(task_text)
        is_dup = False
        for existing in created_tasks:
            if existing.get("due_time") == due_time:
                ex_stems = _extract_stems(existing["text"])
                union = new_stems | ex_stems
                if union and len(new_stems & ex_stems) / len(union) >= 0.75:
                    is_dup = True
                    break
        if is_dup:
            continue

        task_id = add_task(
            chat_id=chat_id,
            text=task_text,
            due_time=due_time,
            priority=priority,
            snooze_count=0,
            category=item_cat,
            end_time=end_time,
        )
        if due_time:
            schedule_task_reminder(job_queue, chat_id, task_id, task_text, due_time, snooze_count=0)

        created_tasks.append({
            "id": task_id,
            "text": task_text,
            "due_time": due_time,
            "end_time": end_time,
            "priority": priority,
            "category": item_cat,
        })

    saved_note_id = None
    # Если задач не было — обязательно сохраняем саму мысль как заметку.
    # Если задачи уже созданы — сохраняем заметку только при наличии отдельного недублирующего контекста.
    if not created_tasks:
        note_text = f"📝 {title}: {summary}"
        saved_note_id = add_task(
            chat_id=chat_id,
            text=note_text,
            due_time=None,
            priority="normal",
            snooze_count=0,
            category=category,
        )
    elif save_separate_note and not _is_note_redundant_with_tasks(title, summary, created_tasks):
        note_text = f"📝 {title}: {summary}"
        saved_note_id = add_task(
            chat_id=chat_id,
            text=note_text,
            due_time=None,
            priority="normal",
            snooze_count=0,
            category=category,
        )

    dur_str = f"{duration // 60}:{duration % 60:02d}" if duration else ""
    dur_badge = f" (<i>{dur_str}</i>)" if dur_str else ""
    tag = RU_CATEGORY_TAGS.get(category, "")

    header = f"🎙 <b>Умная голосовая заметка</b>{dur_badge}{tag}" if duration else f"📝 <b>Умная заметка</b>{tag}"

    blocks = [
        header,
        f"📌 <b>{html.escape(title)}</b>",
        f"<b>Суть:</b>\n{html.escape(summary)}",
    ]

    if key_points:
        points = "\n".join(f"• {html.escape(str(p))}" for p in key_points)
        blocks.append(f"<b>Ключевые мысли:</b>\n{points}")

    if created_tasks:
        task_lines = []
        for i, t in enumerate(created_tasks, 1):
            mark = "🔴 " if t["priority"] == "high" else ""
            if t.get("end_time") and t.get("due_time"):
                if t["due_time"][:10] == t["end_time"][:10] and " " in t["end_time"]:
                    t_due = f" (⏱ <i>{t['due_time']} – {t['end_time'].split(' ')[1]}</i>)"
                else:
                    t_due = f" (⏱ <i>{t['due_time']} – {t['end_time']}</i>)"
            elif t.get("due_time"):
                t_due = f" (⏰ <i>{t['due_time']}</i>)"
            else:
                t_due = ""
            t_tag = RU_CATEGORY_TAGS.get(t["category"], "")
            task_lines.append(f"{i}. {mark}{html.escape(t['text'])}{t_due}{t_tag}")
        blocks.append("📋 <b>Выделенные задачи:</b>\n" + "\n".join(task_lines))
    elif saved_note_id:
        blocks.append("<i>Сохранено в список заметок</i>")

    blocks.append("<i>Список дел: /list | Календарь: /calendar | Покупки: /shopping</i>")
    return "\n\n".join(blocks)


async def note_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /note или /memo для текстовой структуризации мыслей и конспектов встреч."""
    chat_id = update.effective_chat.id
    register_user(chat_id)
    if not context.args:
        await update.message.reply_text("Использование: /note <напишите мысли, идею или итоги встречи>")
        return

    text = " ".join(context.args)
    reply_html = await _process_smart_voice_note(chat_id, text, duration=0, job_queue=context.job_queue)
    await update.message.reply_text(reply_html, parse_mode="HTML")


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Любое сообщение, не являющееся /командой, анализируется на намерение (intent)."""
    chat_id = update.effective_chat.id
    register_user(chat_id)
    text = update.message.text.strip()

    pending_reply = await _handle_pending_recurring_input(chat_id, text, context.job_queue, bot=context.bot)
    if pending_reply is not None:
        await update.message.reply_text(pending_reply, parse_mode="HTML")
        return

    words = text.split()
    if len(words) >= 30 and len(text) >= 150:
        reply_html = await _process_smart_voice_note(chat_id, text, duration=0, job_queue=context.job_queue)
        await update.message.reply_text(reply_html, parse_mode="HTML")
        return

    parsed = parse_task(text)

    intent = parsed.get("intent")

    if intent == "show_shopping":
        text_reply, kb = _build_checklist(chat_id, category="shopping")
        await update.message.reply_text(text_reply, parse_mode="HTML", reply_markup=kb)
        return
    if intent == "show_today":
        await update.message.reply_text(_build_today_reply(chat_id), parse_mode="HTML")
        return
    if intent == "show_calendar":
        target_str = parsed.get("target_date")
        target_dt = date.today()
        if target_str:
            try:
                target_dt = date.fromisoformat(target_str)
            except Exception:
                target_dt = date.today()
        text_reply, kb = _build_calendar_view(chat_id, target_dt)
        await update.message.reply_text(text_reply, parse_mode="HTML", reply_markup=kb)
        return
    if intent == "show_list":
        text_reply, kb = _build_checklist(chat_id, category="all")
        await update.message.reply_text(text_reply, parse_mode="HTML", reply_markup=kb)
        return
    if intent == "show_bydate":
        await update.message.reply_text(_build_bydate_reply(chat_id))
        return
    if intent == "mark_done":
        await update.message.reply_text(
            _mark_done_smart(
                chat_id,
                task_number=parsed.get("task_number"),
                task_text=parsed.get("task"),
                job_queue=context.job_queue,
            )
        )
        return
    if intent == "mark_in_progress":
        reply_text, kb = _mark_in_progress_smart(
            chat_id,
            task_number=parsed.get("task_number"),
            task_text=parsed.get("task"),
            job_queue=context.job_queue,
        )
        await update.message.reply_text(reply_text, parse_mode="HTML", reply_markup=kb)
        return
    if intent == "snooze":
        minutes = parsed.get("snooze_minutes") or 10
        for msg in await _snooze_last_fired(chat_id, minutes, context.job_queue):
            await update.message.reply_text(msg)
        return
    if intent == "show_recurring":
        text_reply, kb = _build_recurring_reply(chat_id)
        await update.message.reply_text(text_reply, parse_mode="HTML", reply_markup=kb)
        return
    if intent == "stop_recurring":
        await update.message.reply_text(
            _stop_recurring_by_number(
                chat_id, parsed.get("task_number"), context.job_queue, task_text=parsed.get("task")
            )
        )
        return
    if intent == "reschedule_recurring":
        reply_text, kb = await _handle_reschedule_recurring_intent(
            chat_id, parsed, context.job_queue, bot=context.bot
        )
        await update.message.reply_text(reply_text, parse_mode="HTML", reply_markup=kb)
        return
    if intent == "show_insights":
        await update.message.reply_text(f"📊 Еженедельная сводка:\n{_build_insights_reply(chat_id)}")
        return
    if intent == "search_task":
        await update.message.reply_text(_build_search_reply(chat_id, parsed.get("search_query")))
        return
    if intent == "search_history":
        await update.message.reply_text(_build_history_reply(chat_id, parsed.get("search_query")))
        return

    reply = await _process_parsed_task(chat_id, parsed, context.job_queue)
    await update.message.reply_text(reply, parse_mode="HTML")


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Скачивает голосовую заметку, транскрибирует через Groq Whisper
    и направляет результат в умный диктофон (AudioPen) или общий пайплайн."""
    chat_id = update.effective_chat.id
    register_user(chat_id)

    duration = update.message.voice.duration if update.message.voice else 0

    voice_file = await context.bot.get_file(update.message.voice.file_id)
    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
        tmp_path = tmp.name
    await voice_file.download_to_drive(tmp_path)

    try:
        text = transcribe_voice(tmp_path)
    finally:
        os.remove(tmp_path)

    if not text or not text.strip():
        await update.message.reply_text("Не удалось распознать речь в голосовом сообщении. Попробуйте еще раз.")
        return

    pending_reply = await _handle_pending_recurring_input(chat_id, text, context.job_queue, bot=context.bot)
    if pending_reply is not None:
        await update.message.reply_text(f"🎙 Распознано: «{html.escape(text)}»\n\n{pending_reply}", parse_mode="HTML")
        return

    words = text.strip().split()
    # Если длинное голосовое (>18 сек и не менее 12 слов, либо от 25 слов) — включаем умный диктофон (AudioPen)
    if (duration >= 18 and len(words) >= 12) or (len(words) >= 25):
        reply_html = await _process_smart_voice_note(chat_id, text, duration, context.job_queue)
        await update.message.reply_text(reply_html, parse_mode="HTML")
        return

    parsed = parse_task(text)
    intent = parsed.get("intent")

    if intent == "show_shopping":
        text_reply, kb = _build_checklist(chat_id, category="shopping")
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{text_reply}", parse_mode="HTML", reply_markup=kb)
        return
    if intent == "show_today":
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{_build_today_reply(chat_id)}", parse_mode="HTML")
        return
    if intent == "show_calendar":
        target_str = parsed.get("target_date")
        target_dt = date.today()
        if target_str:
            try:
                target_dt = date.fromisoformat(target_str)
            except Exception:
                target_dt = date.today()
        text_reply, kb = _build_calendar_view(chat_id, target_dt)
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{text_reply}", parse_mode="HTML", reply_markup=kb)
        return
    if intent == "show_list":
        text_reply, kb = _build_checklist(chat_id, category="all")
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{text_reply}", parse_mode="HTML", reply_markup=kb)
        return
    if intent == "show_bydate":
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{_build_bydate_reply(chat_id)}")
        return
    if intent == "mark_done":
        reply = _mark_done_smart(
            chat_id,
            task_number=parsed.get("task_number"),
            task_text=parsed.get("task"),
            job_queue=context.job_queue,
        )
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{reply}")
        return
    if intent == "mark_in_progress":
        reply_text, kb = _mark_in_progress_smart(
            chat_id,
            task_number=parsed.get("task_number"),
            task_text=parsed.get("task"),
            job_queue=context.job_queue,
        )
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{reply_text}", parse_mode="HTML", reply_markup=kb)
        return
    if intent == "snooze":
        minutes = parsed.get("snooze_minutes") or 10
        replies = await _snooze_last_fired(chat_id, minutes, context.job_queue)
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n" + "\n".join(replies))
        return
    if intent == "show_recurring":
        text_reply, kb = _build_recurring_reply(chat_id)
        await update.message.reply_text(f"🎙 Распознано: «{html.escape(text)}»\n\n{text_reply}", parse_mode="HTML", reply_markup=kb)
        return
    if intent == "stop_recurring":
        result = _stop_recurring_by_number(
            chat_id, parsed.get("task_number"), context.job_queue, task_text=parsed.get("task")
        )
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{result}")
        return
    if intent == "reschedule_recurring":
        reply_text, kb = await _handle_reschedule_recurring_intent(
            chat_id, parsed, context.job_queue, bot=context.bot
        )
        await update.message.reply_text(f"🎙 Распознано: «{html.escape(text)}»\n\n{reply_text}", parse_mode="HTML", reply_markup=kb)
        return
    if intent == "show_insights":
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n📊 Еженедельная сводка:\n{_build_insights_reply(chat_id)}")
        return
    if intent == "search_task":
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{_build_search_reply(chat_id, parsed.get('search_query'))}")
        return
    if intent == "search_history":
        await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{_build_history_reply(chat_id, parsed.get('search_query'))}")
        return

    reply = await _process_parsed_task(chat_id, parsed, context.job_queue)
    await update.message.reply_text(f"🎙 Распознано: «{text}»\n\n{reply}", parse_mode="HTML")


async def _snooze_last_fired(chat_id: int, minutes: int, job_queue) -> list[str]:
    """Логика откладывания последнего напоминания на N минут."""
    fired = _last_fired.get(chat_id)
    if fired is None:
        return ["Нет недавних сработавших напоминаний, которые можно отложить."]

    text, prev_snooze_count = fired
    new_snooze_count = prev_snooze_count + 1

    new_due_dt = datetime.now(BOT_TZ) + timedelta(minutes=minutes)
    new_due = new_due_dt.strftime("%Y-%m-%d %H:%M")

    tasks = list_pending_tasks(chat_id)
    matching = [t for t in tasks if t["text"] == text]
    if matching:
        task_id = matching[0]["id"]
        update_task_due_time(chat_id, task_id, new_due, new_snooze_count)
    else:
        task_id = add_task(chat_id, text, new_due, snooze_count=new_snooze_count)

    for job in job_queue.get_jobs_by_name(f"task_{chat_id}_{task_id}"):
        job.schedule_removal()
    for job in job_queue.get_jobs_by_name(f"followup_{chat_id}_{task_id}"):
        job.schedule_removal()

    schedule_task_reminder(job_queue, chat_id, task_id, text, new_due, snooze_count=new_snooze_count)
    _last_fired[chat_id] = (text, new_snooze_count)

    messages = [f"Хорошо, напомню через {minutes} мин.: {text}"]
    if new_snooze_count >= 3:
        messages.append(
            f"💡 Заметил, что ты откладываешь «{text}» уже {new_snooze_count} раз(а). "
            f"Возможно, лучше перенести задачу на определенное время, например, на завтра? "
            f"Просто напиши новое время, и я обновлю напоминание."
        )
    return messages


async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка нажатий на инлайн-кнопки под напоминаниями, в списках и вечернем обзоре."""
    query = update.callback_query
    await query.answer()

    chat_id = update.effective_chat.id
    data = query.data or ""
    parts = data.split(":")
    action = parts[0]

    if action == "done":
        task_id = int(parts[1])
        task = get_task_by_id(chat_id, task_id)
        task_text = task.get("text", "") if task else ""
        if mark_done(chat_id, task_id):
            for job in context.job_queue.get_jobs_by_name(f"followup_{chat_id}_{task_id}"):
                job.schedule_removal()
            await query.edit_message_text(f"✅ Выполнено: «{task_text}»\nОтличная работа!")
        else:
            await query.edit_message_text("Задача уже отмечена выполненной.")

    elif action == "inp":
        task_id = int(parts[1])
        task = get_task_by_id(chat_id, task_id)
        task_text = task.get("text", "") if task else ""
        mark_in_progress(chat_id, task_id)

        for job in context.job_queue.get_jobs_by_name(f"followup_{chat_id}_{task_id}"):
            job.schedule_removal()
        for job in context.job_queue.get_jobs_by_name(f"task_{chat_id}_{task_id}"):
            job.schedule_removal()

        in_progress_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Завершить", callback_data=f"done:{task_id}"),
                InlineKeyboardButton("⏰ Напомнить через 1 час", callback_data=f"snooze:{task_id}:60"),
            ]
        ])
        await query.edit_message_text(
            f"⏳ <b>В процессе:</b> «{task_text}»\n"
            f"Отличный фокус! Не буду отвлекать короткими напоминаниями. Как освободитесь — нажмите «Завершить»:",
            parse_mode="HTML",
            reply_markup=in_progress_kb,
        )

    elif action == "chk":
        task_id = int(parts[1])
        current_cat = parts[2]
        task = get_task_by_id(chat_id, task_id)
        if mark_done(chat_id, task_id):
            for job in context.job_queue.get_jobs_by_name(f"followup_{chat_id}_{task_id}"):
                job.schedule_removal()

        # Обновляем список прямо в сообщении
        new_text, new_kb = _build_checklist(chat_id, category=current_cat)
        await query.edit_message_text(new_text, parse_mode="HTML", reply_markup=new_kb)

    elif action == "flt":
        target_cat = parts[1]
        new_text, new_kb = _build_checklist(chat_id, category=target_cat)
        await query.edit_message_text(new_text, parse_mode="HTML", reply_markup=new_kb)

    elif action == "snooze":
        task_id = int(parts[1])
        snooze_arg = parts[2]
        task = get_task_by_id(chat_id, task_id)
        if not task:
            await query.edit_message_text("Задача не найдена.")
            return

        text = task.get("text", "")
        prev_snooze_count = task.get("snooze_count", 0)
        new_snooze_count = prev_snooze_count + 1

        if snooze_arg == "tomorrow":
            new_due_dt = (datetime.now(BOT_TZ) + timedelta(days=1)).replace(hour=9, minute=0)
            time_label = "завтра в 09:00"
        else:
            mins = int(snooze_arg)
            new_due_dt = datetime.now(BOT_TZ) + timedelta(minutes=mins)
            time_label = f"через {mins} мин."

        new_due = new_due_dt.strftime("%Y-%m-%d %H:%M")
        update_task_due_time(chat_id, task_id, new_due, new_snooze_count)

        for job in context.job_queue.get_jobs_by_name(f"task_{chat_id}_{task_id}"):
            job.schedule_removal()
        for job in context.job_queue.get_jobs_by_name(f"followup_{chat_id}_{task_id}"):
            job.schedule_removal()

        schedule_task_reminder(context.job_queue, chat_id, task_id, text, new_due, snooze_count=new_snooze_count)
        _last_fired[chat_id] = (text, new_snooze_count)

        nudge = ""
        if new_snooze_count >= 3:
            nudge = f"\n💡 Задача переносится уже {new_snooze_count}-й раз. Рекомендую выбрать удобное окно в расписании."

        await query.edit_message_text(f"⏰ Напоминание отложено ({time_label}): «{text}»{nudge}")

    elif action == "del":
        task_id = int(parts[1])
        for job in context.job_queue.get_jobs_by_name(f"task_{chat_id}_{task_id}"):
            job.schedule_removal()
        for job in context.job_queue.get_jobs_by_name(f"followup_{chat_id}_{task_id}"):
            job.schedule_removal()
        delete_task(chat_id, task_id)
        await query.edit_message_text("🗑 Задача удалена.")

    elif action == "rec_done":
        task_id = int(parts[1])
        orig_date = parts[2] if len(parts) > 2 else date.today().isoformat()
        mark_recurring_done(chat_id, task_id, log_date=orig_date)
        update_override_status(chat_id, task_id, orig_date, "done")
        task = get_task_by_id(chat_id, task_id)
        text = task.get("text", "") if task else ""
        await query.edit_message_text(f"🔥 Выполнено: «{text}»\nОтличная работа!")

    elif action == "rec_snooze":
        task_id = int(parts[1])
        mins = int(parts[2])
        task = get_task_by_id(chat_id, task_id)
        text = task.get("text", "событие") if task else "событие"
        new_dt = datetime.now(BOT_TZ) + timedelta(minutes=mins)
        new_due = new_dt.strftime("%Y-%m-%d %H:%M")
        orig_date = date.today().isoformat()
        reply = await _apply_recurring_once_reschedule(
            chat_id, task, orig_date, new_due, context.job_queue, bot=context.bot
        ) if task else f"⏰ Напомню о «{text}» через {mins} мин."
        await query.edit_message_text(reply, parse_mode="HTML")

    elif action == "rec_shift":
        task_id = int(parts[1])
        orig_date = parts[2]
        mins = int(parts[3])
        task = get_task_by_id(chat_id, task_id)
        if not task:
            await query.edit_message_text("Событие не найдено.")
            return

        now_dt = datetime.now(BOT_TZ)
        ov = get_recurring_override(chat_id, task_id, orig_date)
        if ov and ov.get("new_due_time"):
            base_dt = _parse_due_datetime(ov["new_due_time"]) or now_dt
        else:
            base_dt = _parse_due_datetime(f"{orig_date} {task.get('recurring_time', '09:00')}") or now_dt
        if base_dt < now_dt:
            base_dt = now_dt
        new_dt = base_dt + timedelta(minutes=mins)
        new_due = new_dt.strftime("%Y-%m-%d %H:%M")

        # Очищаем ID сообщения-преднапоминания до редактирования, чтобы не удалить подтверждение переноса
        if task.get("last_pre_msg_id") == query.message.message_id:
            set_recurring_pre_msg(chat_id, task_id, None, None)
        if ov and ov.get("pre_msg_id") == query.message.message_id:
            set_override_pre_msg(ov["id"], None)

        reply = await _apply_recurring_once_reschedule(
            chat_id, task, orig_date, new_due, context.job_queue, bot=context.bot
        )
        await query.edit_message_text(reply, parse_mode="HTML")

    elif action == "rec_skip":
        task_id = int(parts[1])
        orig_date = parts[2]
        task = get_task_by_id(chat_id, task_id)
        text = task.get("text", "") if task else ""
        if task and task.get("last_pre_msg_id") == query.message.message_id:
            set_recurring_pre_msg(chat_id, task_id, None, None)
        _clear_override_jobs(context.job_queue, chat_id, task_id, orig_date)
        upsert_recurring_override(chat_id, task_id, orig_date, None, status="cancelled")
        await query.edit_message_text(
            f"⏭ Событие «{html.escape(text)}» пропущено на {orig_date}.\n"
            f"<i>Постоянное расписание на следующие дни сохранено.</i>",
            parse_mode="HTML",
        )

    elif action == "rec_menu":
        task_id = int(parts[1])
        task = get_task_by_id(chat_id, task_id)
        if not task:
            await query.edit_message_text("Событие не найдено.")
            return
        sched = _format_recurring_schedule(
            task["recurring_time"], task.get("exclude_days"), task.get("remind_before_minutes") or 0
        )
        next_orig = _get_next_recurring_date(task, allow_passed_today=False).isoformat()
        kb = get_recurring_manage_keyboard(task_id, next_orig, task.get("remind_before_minutes") or 0)
        await query.edit_message_text(
            f"⚙️ <b>Настройка события:</b> «{html.escape(task['text'])}»\n"
            f"📅 Расписание: {sched}\n"
            f"⏭ Ближайший раз: {next_orig}",
            parse_mode="HTML",
            reply_markup=kb,
        )

    elif action == "rec_ask1":
        task_id = int(parts[1])
        orig_date = parts[2]
        task = get_task_by_id(chat_id, task_id)
        if not task:
            await query.edit_message_text("Событие не найдено.")
            return
        if task.get("last_pre_msg_id") == query.message.message_id:
            set_recurring_pre_msg(chat_id, task_id, None, None)
        _pending_recurring_action[chat_id] = {
            "mode": "once", "task_id": task_id, "orig_date": orig_date
        }
        await query.edit_message_text(
            f"📅 <b>Разовый перенос</b> «{html.escape(task['text'])}» (за {orig_date}):\n"
            f"Напишите или надиктуйте новое время, например:\n"
            f"<code>16:30</code> или <code>завтра в 11:00</code>\n"
            f"<i>(Для отмены напишите «отмена»)</i>",
            parse_mode="HTML",
        )

    elif action == "rec_askp":
        task_id = int(parts[1])
        task = get_task_by_id(chat_id, task_id)
        if not task:
            await query.edit_message_text("Событие не найдено.")
            return
        if task.get("last_pre_msg_id") == query.message.message_id:
            set_recurring_pre_msg(chat_id, task_id, None, None)
        _pending_recurring_action[chat_id] = {"mode": "permanent", "task_id": task_id}
        await query.edit_message_text(
            f"🔁 <b>Постоянный перенос (навсегда)</b> для «{html.escape(task['text'])}»:\n"
            f"Напишите или надиктуйте новое время или дни недели, например:\n"
            f"<code>15:30</code> или <code>вторник и четверг в 16:00</code>\n"
            f"<i>(Для отмены напишите «отмена»)</i>",
            parse_mode="HTML",
        )

    elif action == "ro":
        task_id = int(parts[1])
        orig_date = parts[2]
        new_date = parts[3]
        hhmm = parts[4]
        new_time = f"{hhmm[:2]}:{hhmm[2:]}"
        task = get_task_by_id(chat_id, task_id)
        if not task:
            await query.edit_message_text("Событие не найдено.")
            return
        reply = await _apply_recurring_once_reschedule(
            chat_id, task, orig_date, f"{new_date} {new_time}", context.job_queue, bot=context.bot
        )
        await query.edit_message_text(reply, parse_mode="HTML")

    elif action == "rp":
        task_id = int(parts[1])
        hhmm = parts[2]
        new_time = f"{hhmm[:2]}:{hhmm[2:]}"
        task = get_task_by_id(chat_id, task_id)
        if not task:
            await query.edit_message_text("Событие не найдено.")
            return
        reply = await _apply_recurring_permanent_reschedule(
            chat_id, task, new_time, None, context.job_queue, bot=context.bot
        )
        await query.edit_message_text(reply, parse_mode="HTML")

    elif action == "rec_cancel_prompt":
        await query.edit_message_text("Перенос отменен.")

    elif action == "rec_tog15":
        task_id = int(parts[1])
        task = get_task_by_id(chat_id, task_id)
        if not task:
            await query.edit_message_text("Событие не найдено.")
            return
        new_pre = 0 if (task.get("remind_before_minutes") or 0) > 0 else 15
        excl = [d.strip() for d in (task.get("exclude_days") or "").split(",") if d.strip()]
        update_recurring_schedule(chat_id, task_id, remind_before_minutes=new_pre)
        schedule_recurring_reminder(
            context.job_queue, chat_id, task_id, task["text"], task["recurring_time"], excl,
            remind_before_minutes=new_pre,
        )
        sched = _format_recurring_schedule(task["recurring_time"], excl, new_pre)
        next_orig = _get_next_recurring_date(task, allow_passed_today=False).isoformat()
        kb = get_recurring_manage_keyboard(task_id, next_orig, new_pre)
        await query.edit_message_text(
            f"⚙️ <b>Настройка события:</b> «{html.escape(task['text'])}»\n"
            f"📅 Расписание: {sched}\n"
            f"⏭ Ближайший раз: {next_orig}",
            parse_mode="HTML",
            reply_markup=kb,
        )

    elif action == "rec_del":
        task_id = int(parts[1])
        task = get_task_by_id(chat_id, task_id)
        name = task.get("text", "") if task else ""
        _clear_recurring_jobs(context.job_queue, chat_id, task_id)
        for ov in list_active_recurring_overrides(chat_id):
            if ov["task_id"] == task_id:
                _clear_override_jobs(context.job_queue, chat_id, task_id, ov["orig_date"])
        delete_task(chat_id, task_id)
        await query.edit_message_text(f"🗑 Регулярное событие «{html.escape(name)}» удалено.", parse_mode="HTML")

    elif action == "rec_back":
        text_reply, kb = _build_recurring_reply(chat_id)
        await query.edit_message_text(text_reply, parse_mode="HTML", reply_markup=kb)

    elif action == "ev_tomorrow":
        tomorrow_09 = (datetime.now(BOT_TZ) + timedelta(days=1)).strftime("%Y-%m-%d 09:00")
        count = reschedule_overdue_tasks_to_tomorrow(chat_id, tomorrow_09)
        # Регистрируем новые таймеры в job_queue на завтрашнее утро
        for t in list_pending_tasks(chat_id):
            if t.get("due_time") == tomorrow_09:
                for job in context.job_queue.get_jobs_by_name(f"task_{chat_id}_{t['id']}"):
                    job.schedule_removal()
                schedule_task_reminder(
                    context.job_queue, chat_id, t["id"], t["text"], tomorrow_09, snooze_count=0
                )
        await query.edit_message_text(
            f"✨ Незавершенные задачи ({count} шт.) успешно перенесены на завтра в 09:00!\n"
            f"Хорошего вечера и приятного отдыха 🌙"
        )

    elif action == "ev_dismiss":
        await query.edit_message_text("👌 Задачи оставлены в текущем расписании. Приятного вечера! 🌙")

    elif action == "cal_d":
        target_dt = date.fromisoformat(parts[1])
        new_text, new_kb = _build_calendar_view(chat_id, target_dt)
        await query.edit_message_text(new_text, parse_mode="HTML", reply_markup=new_kb)

    elif action == "cal_w":
        target_dt = date.fromisoformat(parts[1])
        new_text, new_kb = _build_calendar_view(chat_id, target_dt)
        await query.edit_message_text(new_text, parse_mode="HTML", reply_markup=new_kb)

    elif action == "chk_cal":
        task_id = int(parts[1])
        target_dt = date.fromisoformat(parts[2])
        if mark_done(chat_id, task_id):
            for job in context.job_queue.get_jobs_by_name(f"followup_{chat_id}_{task_id}"):
                job.schedule_removal()
        new_text, new_kb = _build_calendar_view(chat_id, target_dt)
        await query.edit_message_text(new_text, parse_mode="HTML", reply_markup=new_kb)

    elif action == "chk_rcal":
        task_id = int(parts[1])
        orig_date = parts[2]
        target_dt = date.fromisoformat(parts[3])
        mark_recurring_done(chat_id, task_id, log_date=target_dt.isoformat())
        update_override_status(chat_id, task_id, orig_date, "done")
        new_text, new_kb = _build_calendar_view(chat_id, target_dt)
        await query.edit_message_text(new_text, parse_mode="HTML", reply_markup=new_kb)


async def calendar_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Отображает интерактивный календарь с сеткой недели и расписанием дня."""
    chat_id = update.effective_chat.id
    register_user(chat_id)
    target_dt = date.today()
    if context.args:
        arg = context.args[0].lower()
        if arg in ("tomorrow", "завтра"):
            target_dt = date.today() + timedelta(days=1)
        elif arg in ("yesterday", "вчера"):
            target_dt = date.today() - timedelta(days=1)
        else:
            try:
                target_dt = date.fromisoformat(arg)
            except Exception:
                pass
    text_reply, kb = _build_calendar_view(chat_id, target_dt)
    await update.message.reply_text(text_reply, parse_mode="HTML", reply_markup=kb)


async def snooze_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Использование: /snooze <минуты>")
        return

    minutes = int(context.args[0])
    for msg in await _snooze_last_fired(chat_id, minutes, context.job_queue):
        await update.message.reply_text(msg)


def _build_insights_reply(chat_id: int) -> str:
    stats = {**get_weekly_stats(chat_id), **get_recurring_weekly_stats(chat_id)}
    if stats["created_this_week"] == 0 and stats["recurring_fired_this_week"] == 0:
        return "За эту неделю пока нет данных для статистики."
    return generate_weekly_insight(stats)


async def insights_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    register_user(chat_id)
    await update.message.reply_text(f"📊 Еженедельная сводка:\n{_build_insights_reply(chat_id)}")


async def send_weekly_insight(context: ContextTypes.DEFAULT_TYPE):
    for chat_id in list_all_chat_ids():
        stats = {**get_weekly_stats(chat_id), **get_recurring_weekly_stats(chat_id)}
        if stats["created_this_week"] == 0 and stats["recurring_fired_this_week"] == 0:
            continue
        insight = generate_weekly_insight(stats)
        await context.bot.send_message(chat_id, f"📊 Еженедельный отчет по продуктивности:\n{insight}")


async def send_daily_reminder(context: ContextTypes.DEFAULT_TYPE):
    for chat_id in list_all_chat_ids():
        tasks = list_pending_tasks(chat_id)

        if not tasks:
            await context.bot.send_message(chat_id, "Сегодня нет незавершенных дел. Отличного дня! ✨")
            continue

        lines = ["☀️ <b>Ваши активные дела и заметки:</b>"]
        for i, t in enumerate(tasks):
            tag = RU_CATEGORY_TAGS.get(t.get("category"), "")
            lines.append(f"{i + 1}. {t['text']}{_format_task_due(t)}{tag}")
        lines.append("\nЧтобы открыть интерактивный список с кнопками: /list")

        _last_list_mapping[chat_id] = {i + 1: t["id"] for i, t in enumerate(tasks)}
        await context.bot.send_message(chat_id, "\n".join(lines), parse_mode="HTML")


async def send_evening_review(context: ContextTypes.DEFAULT_TYPE):
    """Вечерний обзор дня в 21:00: итоги и предложение перенести несделанное на завтра."""
    for chat_id in list_all_chat_ids():
        done_today = get_tasks_completed_today(chat_id)
        pending = list_pending_tasks(chat_id)
        today_str = date.today().isoformat()
        now_dt = datetime.now(BOT_TZ)

        # Невыполненные задачи, назначенные на сегодня, просроченные или созданные сегодня без точного времени
        overdue_or_today = [
            t for t in pending
            if (
                t.get("due_time") and (
                    t["due_time"].startswith(today_str) or (_parse_due_datetime(t["due_time"]) and _parse_due_datetime(t["due_time"]) < now_dt)
                )
            )
            or (
                not t.get("due_time")
                and t.get("created_at", "").startswith(today_str)
                and t.get("category") != "shopping"
            )
        ]

        if not overdue_or_today and done_today == 0:
            continue

        if not overdue_or_today and done_today > 0:
            await context.bot.send_message(
                chat_id,
                f"🌙 <b>Добрый вечер!</b>\n"
                f"Сегодня ты отлично поработал и закрыл <b>{done_today}</b> задач(и) 🎉\n"
                f"Все запланированные дела выполнены. Спокойного отдыха!",
                parse_mode="HTML",
            )
            continue

        lines = [
            f"🌙 <b>Вечерний обзор дня:</b>",
            f"✅ Выполнено сегодня: <b>{done_today}</b>",
            f"⏳ Остались незавершенными ({len(overdue_or_today)}):",
        ]
        for i, t in enumerate(overdue_or_today[:5]):
            lines.append(f"• {t['text']}")
        if len(overdue_or_today) > 5:
            lines.append(f"<i>...и еще {len(overdue_or_today) - 5} задач</i>")

        lines.append("\nПеренести незавершенные дела на завтра?")

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("📅 Перенести всё на завтра 09:00", callback_data="ev_tomorrow"),
            ],
            [
                InlineKeyboardButton("👌 Оставить как есть", callback_data="ev_dismiss"),
            ]
        ])

        await context.bot.send_message(
            chat_id,
            "\n".join(lines),
            parse_mode="HTML",
            reply_markup=keyboard,
        )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    register_user(update.effective_chat.id)
    await update.message.reply_text(
        "👋 <b>Привет! Я твой персональный AI-копилот для дел, заметок и встреч.</b>\n\n"
        "Общайся со мной как с живым ассистентом — <b>голосом</b> или <b>текстом</b> на обычном разговорном языке.\n\n"
        "🚀 <b>Главные возможности:</b>\n"
        "• <b>🎙 Умный диктофон (AudioPen)</b>: запишите голосовое с потоком мыслей — я уберу слова-паразиты, оформлю емкий конспект и сам добавлю найденные задачи в расписание.\n"
        "• <b>📅 Интерактивный календарь (/calendar)</b>: сетка недели, таймлайн дня по часам, интервалы времени (например, <i>«с 14:00 до 15:30»</i>) и проверка наложений.\n"
        "• <b>✅ Live-списки (/list и /shopping)</b>: интерактивные чек-листы с кнопками мгновенного вычеркивания в 1 клик без спама в чат.\n"
        "• <b>🏷 Автокатегории</b>: автоматически определяю категорию дела (<i>#покупки</i>, <i>#работа</i>, <i>#личное</i>, <i>#идеи</i>) с удобными фильтрами.\n"
        "• <b>🎯 Умное закрытие</b>: не нужно помнить цифры — просто напишите или скажите <i>«купил молоко»</i> или <i>«отчет сдал»</i>.\n"
        "• <b>🌙 Вечерний обзор (21:00)</b>: подведение итогов дня и возможность перенести незавершенные дела на завтра в 1 клик.\n\n"
        "💬 <b>Примеры фраз (голосом или текстом):</b>\n"
        "• <i>«Созвон с клиентом завтра с 15:00 до 16:30 #работа»</i>\n"
        "• <i>«В понедельник и среду созвоны с командой в 14:00»</i> ➔ напомнит за 15 мин и в 14:00\n"
        "• <i>«Перенеси сегодняшний созвон с командой на 16:00»</i> (или <i>«навсегда на 15:00»</i>)\n"
        "• <i>«Купить молоко, сыр и кофе»</i> ➔ добавит в /shopping\n"
        "• <i>«Напоминай каждый день в 09:00 пить воду кроме воскресенья»</i>\n"
        "• <i>«Что у меня в календаре на четверг?»</i>\n"
        "• <i>«Купил молоко»</i> ➔ вычеркнет из покупок\n\n"
        "📌 <b>Основные команды:</b>\n"
        "/calendar — интерактивный календарь и расписание\n"
        "/list — чек-лист активных дел с кнопками\n"
        "/shopping — отдельный список покупок\n"
        "/today — задачи на сегодня\n"
        "/note &lt;мысли&gt; — структурировать заметку или встречу\n"
        "/done &lt;номер или название&gt; — отметить выполненным\n"
        "/bydate — дела, сгруппированные по датам\n"
        "/recurring — регулярные и еженедельные события\n"
        "/history &lt;вопрос&gt; — умный AI-поиск по выполненным делам\n"
        "/insights — сводка продуктивности",
        parse_mode="HTML"
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Глобальный обработчик ошибок Telegram."""
    print(f"[Bot] Ошибка при обработке запроса: {context.error}")
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ Не удалось обработать запрос. Пожалуйста, попробуйте еще раз."
            )
        except Exception:
            pass


def main():
    if not BOT_TOKEN:
        raise ValueError("TELEGRAM_BOT_TOKEN не задан. Укажите его в файле .env.")
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_error_handler(on_error)

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler(["calendar", "cal", "schedule"], calendar_cmd))
    app.add_handler(CommandHandler("list", list_tasks_cmd))
    app.add_handler(CommandHandler("shopping", shopping_cmd))
    app.add_handler(CommandHandler("buy", shopping_cmd))
    app.add_handler(CommandHandler(["note", "memo"], note_cmd))
    app.add_handler(CommandHandler("bydate", bydate_cmd))
    app.add_handler(CommandHandler("today", today_cmd))
    app.add_handler(CommandHandler("done", done_cmd))
    app.add_handler(CommandHandler("recurring", recurring_cmd))
    app.add_handler(CommandHandler("stoprecurring", stop_recurring_cmd))
    app.add_handler(CommandHandler("snooze", snooze_cmd))
    app.add_handler(CommandHandler("insights", insights_cmd))
    app.add_handler(CommandHandler("search", search_cmd))
    app.add_handler(CommandHandler("history", search_history_cmd))
    app.add_handler(CallbackQueryHandler(handle_callback_query))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    # Утренний дайджест в 08:00
    hour, minute = map(int, REMINDER_TIME.split(":"))
    app.job_queue.run_daily(send_daily_reminder, time=dtime(hour=hour, minute=minute, tzinfo=BOT_TZ))

    # Вечерний обзор дня в 21:00
    ehour, eminute = map(int, EVENING_TIME.split(":"))
    app.job_queue.run_daily(send_evening_review, time=dtime(hour=ehour, minute=eminute, tzinfo=BOT_TZ))

    # Еженедельный отчет в воскресенье (в PTB v20+ воскресенье = 0)
    app.job_queue.run_daily(
        send_weekly_insight, time=dtime(hour=hour, minute=minute, tzinfo=BOT_TZ), days=(0,)
    )

    for chat_id in list_all_chat_ids():
        for t in list_pending_tasks(chat_id):
            schedule_task_reminder(
                app.job_queue, chat_id, t["id"], t["text"], t["due_time"], snooze_count=t["snooze_count"]
            )
        for t in list_recurring_tasks(chat_id):
            exclude_days = t["exclude_days"].split(",") if t["exclude_days"] else []
            schedule_recurring_reminder(
                app.job_queue, chat_id, t["id"], t["text"], t["recurring_time"], exclude_days,
                remind_before_minutes=t.get("remind_before_minutes") or 0,
            )
        for ov in list_active_recurring_overrides(chat_id):
            schedule_recurring_override(
                app.job_queue, chat_id, ov["task_id"], ov["orig_date"],
                ov["text"], ov["new_due_time"], remind_before_minutes=ov.get("remind_before_minutes") or 0,
            )

    print(f"Бот запущен (таймзона: {BOT_TZ}). Ожидание сообщений... (Ctrl+C для остановки)")
    app.run_polling()


if __name__ == "__main__":
    main()
