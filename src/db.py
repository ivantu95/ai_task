"""
Database layer. Uses plain sqlite3 (no ORM) since this is a small personal
app - a single file database is enough, no separate DB server needed.
"""
import re
import sqlite3
from datetime import datetime, date, timedelta
from pathlib import Path

WEEKDAY_CODES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

DB_PATH = Path(__file__).parent.parent / "tasks.db"


def init_db():
    """Create tables if they don't exist yet. Call once at startup."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            chat_id INTEGER PRIMARY KEY,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL DEFAULT 0,
            text TEXT NOT NULL,
            due_time TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            priority TEXT NOT NULL DEFAULT 'normal',
            snooze_count INTEGER NOT NULL DEFAULT 0,
            is_recurring INTEGER NOT NULL DEFAULT 0,
            recurring_time TEXT,
            exclude_days TEXT,
            completed_at TEXT,
            category TEXT NOT NULL DEFAULT 'general',
            end_time TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS recurring_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            log_date TEXT NOT NULL,
            completed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS recurring_overrides (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            orig_date TEXT NOT NULL,
            new_due_time TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            pre_msg_id INTEGER,
            created_at TEXT NOT NULL,
            UNIQUE(task_id, orig_date)
        )
    """)

    # Migrations for columns added after the table was first created.
    existing_columns = [row[1] for row in conn.execute("PRAGMA table_info(tasks)")]
    if "chat_id" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN chat_id INTEGER NOT NULL DEFAULT 0")
    if "is_recurring" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN is_recurring INTEGER NOT NULL DEFAULT 0")
    if "recurring_time" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN recurring_time TEXT")
    if "exclude_days" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN exclude_days TEXT")
    if "priority" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'")
    if "completed_at" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN completed_at TEXT")
    if "snooze_count" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN snooze_count INTEGER NOT NULL DEFAULT 0")
    if "category" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN category TEXT NOT NULL DEFAULT 'general'")
    if "end_time" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN end_time TEXT")
    if "remind_before_minutes" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN remind_before_minutes INTEGER NOT NULL DEFAULT 0")
    if "last_pre_msg_id" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN last_pre_msg_id INTEGER")
    if "last_pre_date" not in existing_columns:
        conn.execute("ALTER TABLE tasks ADD COLUMN last_pre_date TEXT")

    conn.commit()
    conn.close()


def register_user(chat_id: int):
    """Records that this chat_id has talked to the bot, so the daily
    reminder job knows who to message."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT OR IGNORE INTO users (chat_id, created_at) VALUES (?, ?)",
        (chat_id, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()


def list_all_chat_ids() -> list[int]:
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("SELECT chat_id FROM users").fetchall()
    conn.close()
    return [row[0] for row in rows]


def add_task(
    chat_id: int,
    text: str,
    due_time: str | None = None,
    priority: str = "normal",
    snooze_count: int = 0,
    category: str = "general",
    end_time: str | None = None,
) -> int:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute(
        """INSERT INTO tasks (chat_id, text, due_time, end_time, status, created_at, priority, snooze_count, category)
           VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)""",
        (chat_id, text, due_time, end_time, datetime.now().isoformat(), priority, snooze_count, category),
    )
    conn.commit()
    task_id = cur.lastrowid
    conn.close()
    return task_id


def list_pending_tasks(chat_id: int, category: str | None = None) -> list[dict]:
    """Возвращает активные разовые задачи (включая reminded и in_progress), опционально фильтруя по категории."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    if category:
        rows = conn.execute(
            """SELECT id, text, due_time, end_time, priority, snooze_count, status, category, created_at FROM tasks
               WHERE chat_id = ? AND status IN ('pending', 'reminded', 'in_progress') AND is_recurring = 0 AND category = ?
               ORDER BY CASE WHEN status = 'in_progress' THEN 0 WHEN priority = 'high' THEN 1 ELSE 2 END, id""",
            (chat_id, category),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT id, text, due_time, end_time, priority, snooze_count, status, category, created_at FROM tasks
               WHERE chat_id = ? AND status IN ('pending', 'reminded', 'in_progress') AND is_recurring = 0
               ORDER BY CASE WHEN status = 'in_progress' THEN 0 WHEN priority = 'high' THEN 1 ELSE 2 END, id""",
            (chat_id,),
        ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_tasks_completed_today(chat_id: int) -> int:
    """Количество задач, закрытых сегодня (для вечерней рефлексии)."""
    conn = sqlite3.connect(DB_PATH)
    today_start = date.today().isoformat()
    row = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE chat_id = ? AND status = 'done' AND completed_at >= ?",
        (chat_id, today_start),
    ).fetchone()
    conn.close()
    return row[0] if row else 0


def reschedule_overdue_tasks_to_tomorrow(chat_id: int, new_due_time: str) -> int:
    """Переносит все просроченные и сегодняшние невыполненные задачи на завтра."""
    conn = sqlite3.connect(DB_PATH)
    now_iso = date.today().isoformat()
    cur = conn.execute(
        """UPDATE tasks SET due_time = ?, status = 'pending'
           WHERE chat_id = ? AND status IN ('pending', 'reminded', 'in_progress') AND is_recurring = 0
           AND (
               (due_time IS NOT NULL AND due_time <= ?)
               OR (due_time IS NULL AND date(created_at) = ? AND category != 'shopping')
           )""",
        (new_due_time, chat_id, now_iso + " 23:59", now_iso),
    )
    conn.commit()
    count = cur.rowcount
    conn.close()
    return count


def get_task_by_id(chat_id: int, task_id: int) -> dict | None:
    """Возвращает задачу по id и chat_id."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM tasks WHERE id = ? AND chat_id = ?", (task_id, chat_id)).fetchone()
    conn.close()
    return dict(row) if row else None


def mark_task_reminded(chat_id: int, task_id: int):
    """Помечает задачу как напомненную (reminded), но оставляет в списке активных."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE tasks SET status = 'reminded' WHERE id = ? AND chat_id = ? AND status = 'pending'",
        (task_id, chat_id),
    )
    conn.commit()
    conn.close()


def update_task_due_time(chat_id: int, task_id: int, new_due_time: str, snooze_count: int):
    """Обновляет время выполнения и возвращает статус в pending при переносе/snooze."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE tasks SET due_time = ?, status = 'pending', snooze_count = ? WHERE id = ? AND chat_id = ?",
        (new_due_time, snooze_count, task_id, chat_id),
    )
    conn.commit()
    conn.close()


def mark_done(chat_id: int, task_id: int) -> bool:
    """Отмечает задачу выполненной (status='done')."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute(
        "UPDATE tasks SET status = 'done', completed_at = ? WHERE id = ? AND chat_id = ? AND status IN ('pending', 'reminded', 'in_progress')",
        (datetime.now().isoformat(), task_id, chat_id),
    )
    conn.commit()
    updated = cur.rowcount > 0
    conn.close()
    return updated


def mark_in_progress(chat_id: int, task_id: int) -> bool:
    """Переводит задачу в статус 'in_progress' (пользователь уже выполняет её прямо сейчас)."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute(
        "UPDATE tasks SET status = 'in_progress' WHERE id = ? AND chat_id = ? AND status IN ('pending', 'reminded', 'in_progress')",
        (task_id, chat_id),
    )
    conn.commit()
    updated = cur.rowcount > 0
    conn.close()
    return updated


def add_recurring_task(
    chat_id: int,
    text: str,
    recurring_time: str,
    exclude_days: list[str],
    category: str = "general",
    remind_before_minutes: int = 0,
) -> int:
    """Создает регулярную (ежедневную или еженедельную) задачу.
    exclude_days — список дней недели (mon..sun), которые нужно ПРОПУСКАТЬ."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute(
        """INSERT INTO tasks (
               chat_id, text, status, created_at, is_recurring,
               recurring_time, exclude_days, category, remind_before_minutes
           )
           VALUES (?, ?, 'pending', ?, 1, ?, ?, ?, ?)""",
        (
            chat_id, text, datetime.now().isoformat(),
            recurring_time, ",".join(exclude_days), category, remind_before_minutes,
        ),
    )
    conn.commit()
    task_id = cur.lastrowid
    conn.close()
    return task_id


def list_recurring_tasks(chat_id: int) -> list[dict]:
    """Возвращает все регулярные задачи пользователя."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT id, text, recurring_time, exclude_days, category,
                  remind_before_minutes, last_pre_msg_id, last_pre_date
           FROM tasks
           WHERE chat_id = ? AND is_recurring = 1
           ORDER BY recurring_time ASC, id ASC""",
        (chat_id,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def update_recurring_schedule(
    chat_id: int,
    task_id: int,
    recurring_time: str | None = None,
    exclude_days: list[str] | None = None,
    remind_before_minutes: int | None = None,
) -> bool:
    """Постоянно (навсегда) обновляет время, дни недели или преднапоминание регулярной задачи."""
    fields = []
    params: list = []
    if recurring_time is not None:
        fields.append("recurring_time = ?")
        params.append(recurring_time)
    if exclude_days is not None:
        fields.append("exclude_days = ?")
        params.append(",".join(exclude_days))
    if remind_before_minutes is not None:
        fields.append("remind_before_minutes = ?")
        params.append(remind_before_minutes)
    if not fields:
        return False

    params.extend([task_id, chat_id])
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute(
        f"UPDATE tasks SET {', '.join(fields)} WHERE id = ? AND chat_id = ? AND is_recurring = 1",
        params,
    )
    conn.commit()
    updated = cur.rowcount > 0
    conn.close()
    return updated


def set_recurring_pre_msg(chat_id: int, task_id: int, msg_id: int | None, msg_date: str | None):
    """Сохраняет или очищает ID сообщения-преднапоминания для последующего удаления."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE tasks SET last_pre_msg_id = ?, last_pre_date = ? WHERE id = ? AND chat_id = ?",
        (msg_id, msg_date, task_id, chat_id),
    )
    conn.commit()
    conn.close()


def upsert_recurring_override(
    chat_id: int,
    task_id: int,
    orig_date: str,
    new_due_time: str | None,
    status: str = "active",
) -> int:
    """Создает или обновляет разовый перенос (или пропуск) регулярного события для конкретной даты orig_date."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """INSERT INTO recurring_overrides (task_id, chat_id, orig_date, new_due_time, status, pre_msg_id, created_at)
           VALUES (?, ?, ?, ?, ?, NULL, ?)
           ON CONFLICT(task_id, orig_date) DO UPDATE SET
               new_due_time = excluded.new_due_time,
               status = excluded.status,
               pre_msg_id = NULL,
               created_at = excluded.created_at""",
        (task_id, chat_id, orig_date, new_due_time, status, datetime.now().isoformat()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT id FROM recurring_overrides WHERE task_id = ? AND orig_date = ?",
        (task_id, orig_date),
    ).fetchone()
    conn.close()
    return row[0] if row else 0


def get_recurring_override(chat_id: int, task_id: int, orig_date: str) -> dict | None:
    """Возвращает разовое переопределение для регулярной задачи на orig_date, если оно есть."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM recurring_overrides WHERE chat_id = ? AND task_id = ? AND orig_date = ?",
        (chat_id, task_id, orig_date),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def set_override_pre_msg(override_id: int, msg_id: int | None):
    """Сохраняет или очищает ID преднапоминания для разового переноса."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE recurring_overrides SET pre_msg_id = ? WHERE id = ?",
        (msg_id, override_id),
    )
    conn.commit()
    conn.close()


def update_override_status(chat_id: int, task_id: int, orig_date: str, status: str):
    """Обновляет статус разового переопределения ('active', 'done', 'fired', 'cancelled')."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE recurring_overrides SET status = ? WHERE chat_id = ? AND task_id = ? AND orig_date = ?",
        (status, chat_id, task_id, orig_date),
    )
    conn.commit()
    conn.close()


def list_active_recurring_overrides(chat_id: int) -> list[dict]:
    """Возвращает активные разовые переносы, которые еще не сработали."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT o.*, t.text, t.category, t.remind_before_minutes
           FROM recurring_overrides o
           JOIN tasks t ON t.id = o.task_id
           WHERE o.chat_id = ? AND o.status = 'active' AND o.new_due_time IS NOT NULL""",
        (chat_id,),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def delete_task(chat_id: int, task_id: int) -> bool:
    """Hard delete - used both to auto-clean a one-time reminder after it
    fires, and to stop a recurring reminder permanently."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("DELETE FROM recurring_overrides WHERE task_id = ? AND chat_id = ?", (task_id, chat_id))
    conn.execute("DELETE FROM recurring_logs WHERE task_id = ? AND chat_id = ?", (task_id, chat_id))
    cur = conn.execute("DELETE FROM tasks WHERE id = ? AND chat_id = ?", (task_id, chat_id))
    conn.commit()
    deleted = cur.rowcount > 0
    conn.close()
    return deleted




def get_weekly_stats(chat_id: int) -> dict:
    """Compares this week vs last week - created tasks, completed tasks,
    and how high-priority tasks specifically were handled."""
    from datetime import timedelta

    conn = sqlite3.connect(DB_PATH)
    now = datetime.now()
    week_start = (now - timedelta(days=7)).isoformat()
    prev_week_start = (now - timedelta(days=14)).isoformat()

    def count(query, params):
        return conn.execute(query, params).fetchone()[0]

    created_this_week = count(
        "SELECT COUNT(*) FROM tasks WHERE chat_id=? AND is_recurring=0 AND created_at >= ?",
        (chat_id, week_start),
    )
    done_this_week = count(
        "SELECT COUNT(*) FROM tasks WHERE chat_id=? AND is_recurring=0 AND status='done' AND completed_at >= ?",
        (chat_id, week_start),
    )
    created_prev_week = count(
        "SELECT COUNT(*) FROM tasks WHERE chat_id=? AND is_recurring=0 AND created_at >= ? AND created_at < ?",
        (chat_id, prev_week_start, week_start),
    )
    done_prev_week = count(
        "SELECT COUNT(*) FROM tasks WHERE chat_id=? AND is_recurring=0 AND status='done' AND completed_at >= ? AND completed_at < ?",
        (chat_id, prev_week_start, week_start),
    )
    high_priority_created = count(
        "SELECT COUNT(*) FROM tasks WHERE chat_id=? AND is_recurring=0 AND priority='high' AND created_at >= ?",
        (chat_id, week_start),
    )
    high_priority_done = count(
        "SELECT COUNT(*) FROM tasks WHERE chat_id=? AND is_recurring=0 AND priority='high' AND status='done' AND completed_at >= ?",
        (chat_id, week_start),
    )
    conn.close()

    return {
        "created_this_week": created_this_week,
        "done_this_week": done_this_week,
        "completion_rate": round(done_this_week / created_this_week * 100) if created_this_week else 0,
        "prev_completion_rate": round(done_prev_week / created_prev_week * 100) if created_prev_week else 0,
        "high_priority_created": high_priority_created,
        "high_priority_done": high_priority_done,
    }


def log_recurring_fired(chat_id: int, task_id: int):
    """Called every time a recurring reminder actually fires - records
    that today's occurrence happened, so we can later check if it was
    completed or not."""
    conn = sqlite3.connect(DB_PATH)
    today = date.today().isoformat()
    conn.execute(
        "INSERT INTO recurring_logs (task_id, chat_id, log_date, completed, created_at) VALUES (?, ?, ?, 0, ?)",
        (task_id, chat_id, today, datetime.now().isoformat()),
    )
    conn.commit()
    conn.close()


def mark_recurring_done(chat_id: int, task_id: int, log_date: str | None = None):
    """Marks a recurring task occurrence (defaults to today) as completed."""
    conn = sqlite3.connect(DB_PATH)
    target_date = log_date or date.today().isoformat()
    cur = conn.execute(
        "UPDATE recurring_logs SET completed = 1 WHERE task_id = ? AND chat_id = ? AND log_date = ? AND completed = 0",
        (task_id, chat_id, target_date),
    )
    if cur.rowcount == 0:
        # No log row yet for target_date (e.g. user marked it done before the
        # scheduled reminder fired) - just insert a completed row directly.
        conn.execute(
            "INSERT INTO recurring_logs (task_id, chat_id, log_date, completed, created_at) VALUES (?, ?, ?, 1, ?)",
            (task_id, chat_id, target_date, datetime.now().isoformat()),
        )
    conn.commit()
    conn.close()


def get_recurring_weekly_stats(chat_id: int) -> dict:
    from datetime import timedelta
    conn = sqlite3.connect(DB_PATH)
    week_start = (date.today() - timedelta(days=7)).isoformat()

    fired = conn.execute(
        "SELECT COUNT(*) FROM recurring_logs WHERE chat_id = ? AND log_date >= ?",
        (chat_id, week_start),
    ).fetchone()[0]
    completed = conn.execute(
        "SELECT COUNT(*) FROM recurring_logs WHERE chat_id = ? AND log_date >= ? AND completed = 1",
        (chat_id, week_start),
    ).fetchone()[0]
    conn.close()

    return {
        "recurring_fired_this_week": fired,
        "recurring_completed_this_week": completed,
        "recurring_completion_rate": round(completed / fired * 100) if fired else 0,
    }


def search_tasks(chat_id: int, query: str) -> list[dict]:
    """Simple substring search over pending one-time tasks."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT id, text, due_time, priority, status FROM tasks
           WHERE chat_id = ? AND status IN ('pending', 'reminded', 'in_progress') AND is_recurring = 0
           AND text LIKE ?
           ORDER BY CASE WHEN status = 'in_progress' THEN 0 WHEN priority = 'high' THEN 1 ELSE 2 END, id""",
        (chat_id, f"%{query}%"),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]



def archive_fired_task(chat_id: int, task_id: int):
    """Called when a one-time reminder fires, INSTEAD of deleting it. Keeps
    the row around (status='fired') so it can be found later via history
    search - we just don't know for sure if the user actually did it."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "UPDATE tasks SET status = 'fired', completed_at = ? WHERE id = ? AND chat_id = ?",
        (datetime.now().isoformat(), task_id, chat_id),
    )
    conn.commit()
    conn.close()


def get_task_history(chat_id: int, limit: int = 200) -> list[dict]:
    """Returns past tasks - both explicitly completed ('done') and reminders
    that fired ('fired' / 'reminded') - most recent first, for semantic history search."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT id, text, status, priority, created_at, completed_at FROM tasks
           WHERE chat_id = ? AND status IN ('done', 'fired', 'reminded')
           ORDER BY COALESCE(completed_at, created_at) DESC LIMIT ?""",
        (chat_id, limit),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_tasks_for_date(chat_id: int, date_str: str) -> list[dict]:
    """Возвращает активные задачи на указанную дату (YYYY-MM-DD), отсортированные по времени."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT id, text, due_time, end_time, priority, snooze_count, status, category, created_at FROM tasks
           WHERE chat_id = ? AND status IN ('pending', 'reminded', 'in_progress') AND is_recurring = 0
           AND (due_time LIKE ? OR (due_time IS NULL AND date(created_at) = ?))
           ORDER BY CASE WHEN status = 'in_progress' THEN 0 WHEN due_time IS NULL THEN 2 ELSE 1 END, due_time ASC, id ASC""",
        (chat_id, f"{date_str}%", date_str),
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def get_recurring_events_for_date(chat_id: int, date_str: str) -> list[dict]:
    """Возвращает регулярные события, приходящиеся на date_str (с учетом разовых переносов и пропусков)."""
    try:
        target_dt = date.fromisoformat(date_str)
    except ValueError:
        return []

    wd_code = WEEKDAY_CODES[target_dt.weekday()]
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    recurring_rows = conn.execute(
        """SELECT id, text, recurring_time, exclude_days, category, remind_before_minutes
           FROM tasks WHERE chat_id = ? AND is_recurring = 1""",
        (chat_id,),
    ).fetchall()

    overrides_from_date = {
        row["task_id"]: dict(row)
        for row in conn.execute(
            "SELECT * FROM recurring_overrides WHERE chat_id = ? AND orig_date = ?",
            (chat_id, date_str),
        ).fetchall()
    }

    overrides_to_date = conn.execute(
        """SELECT o.*, t.text, t.category, t.remind_before_minutes
           FROM recurring_overrides o
           JOIN tasks t ON t.id = o.task_id
           WHERE o.chat_id = ? AND o.new_due_time LIKE ? AND o.status != 'cancelled'""",
        (chat_id, f"{date_str}%"),
    ).fetchall()

    done_ids = {
        row[0]
        for row in conn.execute(
            "SELECT task_id FROM recurring_logs WHERE chat_id = ? AND log_date = ? AND completed = 1",
            (chat_id, date_str),
        ).fetchall()
    }
    conn.close()

    events = []
    # 1. Обычные регулярные слоты на date_str (если не переопределены/не отменены на эту дату)
    for row in recurring_rows:
        t = dict(row)
        if t["id"] in overrides_from_date:
            continue
        excluded = {d.strip() for d in (t.get("exclude_days") or "").split(",") if d.strip()}
        if wd_code in excluded:
            continue
        events.append({
            "id": t["id"],
            "text": t["text"],
            "due_time": f"{date_str} {t['recurring_time']}",
            "end_time": None,
            "priority": "normal",
            "status": "done" if t["id"] in done_ids else "pending",
            "category": t.get("category") or "general",
            "is_recurring": 1,
            "is_override": False,
            "orig_date": date_str,
            "remind_before_minutes": t.get("remind_before_minutes") or 0,
        })

    # 2. Разовые переносы НА date_str
    for row in overrides_to_date:
        ov = dict(row)
        events.append({
            "id": ov["task_id"],
            "text": ov["text"],
            "due_time": ov["new_due_time"],
            "end_time": None,
            "priority": "normal",
            "status": "done" if (ov["status"] == "done" or ov["task_id"] in done_ids) else "pending",
            "category": ov.get("category") or "general",
            "is_recurring": 1,
            "is_override": True,
            "orig_date": ov["orig_date"],
            "remind_before_minutes": ov.get("remind_before_minutes") or 0,
        })

    events.sort(key=lambda e: e["due_time"])
    return events


def get_task_dates_in_range(chat_id: int, start_date: str, end_date: str) -> set[str]:
    """Возвращает даты (YYYY-MM-DD), на которые запланированы задачи (включая регулярные) в диапазоне [start_date, end_date]."""
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        """SELECT DISTINCT substr(due_time, 1, 10) FROM tasks
           WHERE chat_id = ? AND status IN ('pending', 'reminded', 'in_progress') AND is_recurring = 0
           AND due_time IS NOT NULL AND substr(due_time, 1, 10) BETWEEN ? AND ?""",
        (chat_id, start_date, end_date),
    ).fetchall()
    dates = {row[0] for row in rows if row[0]}

    # Учитываем регулярные задачи и их разовые переносы в диапазоне
    rec_rows = conn.execute(
        "SELECT id, exclude_days FROM tasks WHERE chat_id = ? AND is_recurring = 1",
        (chat_id,),
    ).fetchall()
    ov_rows = conn.execute(
        """SELECT task_id, orig_date, new_due_time, status FROM recurring_overrides
           WHERE chat_id = ?""",
        (chat_id,),
    ).fetchall()
    conn.close()

    ov_by_orig = {(r[0], r[1]): (r[2], r[3]) for r in ov_rows}
    for r in ov_rows:
        if r[2] and r[3] != "cancelled":
            d_part = r[2][:10]
            if start_date <= d_part <= end_date:
                dates.add(d_part)

    if rec_rows:
        try:
            cur_d = date.fromisoformat(start_date)
            end_d = date.fromisoformat(end_date)
            while cur_d <= end_d:
                d_str = cur_d.isoformat()
                wd_code = WEEKDAY_CODES[cur_d.weekday()]
                for tid, excl_str in rec_rows:
                    if (tid, d_str) in ov_by_orig:
                        continue
                    excluded = {x.strip() for x in (excl_str or "").split(",") if x.strip()}
                    if wd_code not in excluded:
                        dates.add(d_str)
                        break
                cur_d += timedelta(days=1)
        except ValueError:
            pass

    return dates


def check_time_conflict(
    chat_id: int, start_time_str: str, end_time_str: str | None = None, exclude_id: int | None = None
) -> list[dict]:
    """Проверяет, пересекается ли интервал задачи с уже существующими задачами и регулярными событиями."""
    if not start_time_str or " " not in start_time_str:
        return []

    try:
        new_start = datetime.strptime(start_time_str, "%Y-%m-%d %H:%M")
    except ValueError:
        return []

    if end_time_str:
        try:
            new_end = datetime.strptime(end_time_str, "%Y-%m-%d %H:%M")
        except ValueError:
            new_end = new_start + timedelta(minutes=30)
    else:
        new_end = new_start + timedelta(minutes=30)

    date_str = start_time_str.split(" ")[0]
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT id, text, due_time, end_time, category FROM tasks
           WHERE chat_id = ? AND status IN ('pending', 'reminded', 'in_progress') AND is_recurring = 0
           AND due_time LIKE ?""",
        (chat_id, f"{date_str}%"),
    ).fetchall()
    conn.close()

    candidates = [dict(r) for r in rows] + [
        e for e in get_recurring_events_for_date(chat_id, date_str)
        if e.get("status") != "done"
    ]

    conflicts = []
    for t in candidates:
        if exclude_id and t["id"] == exclude_id:
            continue
        try:
            ex_start = datetime.strptime(t["due_time"], "%Y-%m-%d %H:%M")
            if t.get("end_time"):
                ex_end = datetime.strptime(t["end_time"], "%Y-%m-%d %H:%M")
            else:
                ex_end = ex_start + timedelta(minutes=30)

            # Пересечение: max(A_start, B_start) < min(A_end, B_end)
            if max(new_start, ex_start) < min(new_end, ex_end):
                conflicts.append(t)
        except Exception:
            continue

    return conflicts


def _match_task_in_list(tasks: list[dict], query: str) -> dict | None:
    """Общий нечеткий поиск задачи/события в списке по подстроке или основам слов."""
    if not query or not tasks:
        return None

    clean_query = query.lower().strip()
    for t in tasks:
        t_text = t["text"].lower()
        if clean_query in t_text or t_text in clean_query:
            return t

    stop_words = {
        "я", "мы", "сделал", "сделано", "выполнил", "выполнено", "закрыл", "закрыть",
        "купил", "купила", "купили", "завершил", "завершено", "было", "задачу", "дело",
        "отметь", "отметить", "готово", "пожалуйста", "событие", "перенеси", "на",
        "сегодня", "завтра", "навсегда", "разово", "единоразово",
    }

    def _stems(s: str) -> set[str]:
        res = set()
        for w in re.findall(r"[а-яёa-z0-9]+", s.lower()):
            if len(w) <= 2 or w in stop_words:
                continue
            res.add(w[:4] if len(w) >= 5 else w[:3])
        return res

    q_stems = _stems(clean_query)
    if not q_stems:
        return None

    best_match = None
    best_score = 0
    for t in tasks:
        t_stems = _stems(t["text"])
        overlap = len(q_stems & t_stems)
        if overlap > best_score:
            best_score = overlap
            best_match = t

    return best_match if best_score > 0 else None


def find_task_by_text(chat_id: int, query: str) -> dict | None:
    """Умный нечеткий поиск активной задачи по фрагменту текста или ключевым словам."""
    return _match_task_in_list(list_pending_tasks(chat_id), query)


def find_recurring_task_by_text(chat_id: int, query: str) -> dict | None:
    """Умный нечеткий поиск регулярной/еженедельной задачи по названию."""
    return _match_task_in_list(list_recurring_tasks(chat_id), query)
