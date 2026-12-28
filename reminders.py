"""Pure stdlib reminder scheduling and SQLite persistence helpers."""

import calendar
import datetime
import sqlite3

try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

from db import DB_LOCK

VALID_RECURRENCES = ("none", "daily", "weekly", "monthly", "yearly")
VALID_STATUSES = ("active", "completed", "cancelled")

_FALLBACK_OFFSETS = {
    "asia/manila": datetime.timezone(datetime.timedelta(hours=8), name="Asia/Manila"),
    "asia/singapore": datetime.timezone(datetime.timedelta(hours=8), name="Asia/Singapore"),
    "asia/taipei": datetime.timezone(datetime.timedelta(hours=8), name="Asia/Taipei"),
    "asia/hong_kong": datetime.timezone(datetime.timedelta(hours=8), name="Asia/Hong_Kong"),
    "asia/tokyo": datetime.timezone(datetime.timedelta(hours=9), name="Asia/Tokyo"),
    "utc": datetime.timezone.utc,
    "gmt": datetime.timezone.utc,
}


def get_tz(tz_name: str) -> datetime.tzinfo:
    """Return a tzinfo for tz_name, falling back to fixed offsets if tzdata is missing."""
    name = (tz_name or "UTC").strip()
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass

    key = name.lower()
    if key in _FALLBACK_OFFSETS:
        return _FALLBACK_OFFSETS[key]
    if "manila" in key:
        return _FALLBACK_OFFSETS["asia/manila"]
    return datetime.timezone.utc


def _normalize_utc(dt: datetime.datetime | None) -> datetime.datetime:
    """Return an aware UTC datetime, defaulting to current UTC time."""
    if dt is None:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc, microsecond=0)
    return dt.astimezone(datetime.timezone.utc).replace(microsecond=0)


def parse_utc_iso(ts: str) -> datetime.datetime:
    """Parse an ISO-8601 timestamp (accepting trailing Z or offset) into aware UTC datetime."""
    if not ts or not isinstance(ts, str):
        raise ValueError("Timestamp must be a non-empty ISO-8601 string")
    raw = ts.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def format_utc_iso(dt: datetime.datetime) -> str:
    """Format a datetime as UTC ISO-8601 ending in 'Z' with no microseconds."""
    if dt.tzinfo is None:
        utc_dt = dt.replace(tzinfo=datetime.timezone.utc)
    else:
        utc_dt = dt.astimezone(datetime.timezone.utc)
    return utc_dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clamp_day(year: int, month: int, day: int) -> int:
    """Clamp day to the valid range for the given year and month (handles Feb 29 -> Feb 28)."""
    last_day = calendar.monthrange(year, month)[1]
    return min(day, last_day)


def _validate_recurrence(recurrence: str) -> str:
    rec = (recurrence or "none").strip().lower()
    if rec not in VALID_RECURRENCES:
        raise ValueError(
            f"Invalid recurrence {recurrence!r}; expected one of {VALID_RECURRENCES}"
        )
    return rec


def _row_to_dict(cursor: sqlite3.Cursor, row: sqlite3.Row | tuple) -> dict:
    if isinstance(row, sqlite3.Row):
        return dict(row)
    columns = [col[0] for col in cursor.description]
    return dict(zip(columns, row))


def compute_next_due_utc(
    due_at_iso: str | None = None,
    month: int | None = None,
    day: int | None = None,
    year: int | None = None,
    hour: int = 9,
    minute: int = 0,
    tz_name: str = "Asia/Manila",
    recurrence: str = "none",
    now_utc: datetime.datetime | None = None,
) -> datetime.datetime:
    """Compute the next due timestamp in UTC."""
    _validate_recurrence(recurrence)
    now = _normalize_utc(now_utc)
    tz = get_tz(tz_name)

    if due_at_iso is not None:
        raw = due_at_iso.strip()
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        dt = datetime.datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.astimezone(datetime.timezone.utc).replace(microsecond=0)

    if month is not None and day is not None:
        if not (1 <= month <= 12):
            raise ValueError(f"month must be between 1 and 12, got {month}")
        if not (1 <= day <= 31):
            raise ValueError(f"day must be between 1 and 31, got {day}")
        if not (0 <= hour <= 23) or not (0 <= minute <= 59):
            raise ValueError(f"Invalid time {hour:02d}:{minute:02d}")

        now_local = now.astimezone(tz)
        if year is not None:
            target_day = _clamp_day(year, month, day)
            local_due = datetime.datetime(year, month, target_day, hour, minute, tzinfo=tz)
        else:
            candidate_year = now_local.year
            target_day = _clamp_day(candidate_year, month, day)
            local_due = datetime.datetime(
                candidate_year, month, target_day, hour, minute, tzinfo=tz
            )
            if local_due <= now_local:
                candidate_year += 1
                target_day = _clamp_day(candidate_year, month, day)
                local_due = datetime.datetime(
                    candidate_year, month, target_day, hour, minute, tzinfo=tz
                )
        return local_due.astimezone(datetime.timezone.utc).replace(microsecond=0)

    raise ValueError("Provide either due_at_iso or both month and day")


def compute_lead_utc(
    next_due_utc: datetime.datetime,
    lead_days: int,
    now_utc: datetime.datetime | None = None,
) -> datetime.datetime | None:
    """Return lead reminder UTC datetime if lead_days > 0 and strictly after now_utc."""
    if lead_days is None or lead_days <= 0:
        return None
    due = _normalize_utc(next_due_utc)
    now = _normalize_utc(now_utc)
    lead_dt = due - datetime.timedelta(days=int(lead_days))
    if lead_dt > now:
        return lead_dt
    return None


def _advance_local_once(
    local_dt: datetime.datetime,
    recurrence: str,
    tz: datetime.tzinfo,
) -> datetime.datetime:
    """Advance a timezone-aware local datetime by one recurrence interval."""
    if recurrence == "daily":
        next_date = local_dt.date() + datetime.timedelta(days=1)
        return datetime.datetime(
            next_date.year, next_date.month, next_date.day,
            local_dt.hour, local_dt.minute, local_dt.second, tzinfo=tz,
        )
    if recurrence == "weekly":
        next_date = local_dt.date() + datetime.timedelta(days=7)
        return datetime.datetime(
            next_date.year, next_date.month, next_date.day,
            local_dt.hour, local_dt.minute, local_dt.second, tzinfo=tz,
        )
    if recurrence == "monthly":
        next_month = local_dt.month + 1
        next_year = local_dt.year
        if next_month > 12:
            next_month = 1
            next_year += 1
        clamped_day = _clamp_day(next_year, next_month, local_dt.day)
        return datetime.datetime(
            next_year, next_month, clamped_day,
            local_dt.hour, local_dt.minute, local_dt.second, tzinfo=tz,
        )
    if recurrence == "yearly":
        next_year = local_dt.year + 1
        clamped_day = _clamp_day(next_year, local_dt.month, local_dt.day)
        return datetime.datetime(
            next_year, local_dt.month, clamped_day,
            local_dt.hour, local_dt.minute, local_dt.second, tzinfo=tz,
        )
    raise ValueError(f"Cannot advance non-recurring interval {recurrence!r}")


def create_reminder(
    conn: sqlite3.Connection,
    user_id: str,
    title: str,
    due_at_iso: str | None = None,
    month: int | None = None,
    day: int | None = None,
    year: int | None = None,
    hour: int = 9,
    minute: int = 0,
    tz_name: str = "Asia/Manila",
    recurrence: str = "none",
    lead_days: int = 0,
    person_id: int | None = None,
    details: str | None = None,
    now_utc: datetime.datetime | None = None,
) -> dict:
    """Create a reminder row and return it as a dict."""
    clean_title = (title or "").strip()
    if not clean_title:
        raise ValueError("Reminder title must not be empty")
    rec = _validate_recurrence(recurrence)
    safe_lead_days = max(0, int(lead_days or 0))
    now = _normalize_utc(now_utc)
    now_iso = format_utc_iso(now)

    next_due_utc = compute_next_due_utc(
        due_at_iso=due_at_iso,
        month=month,
        day=day,
        year=year,
        hour=hour,
        minute=minute,
        tz_name=tz_name,
        recurrence=rec,
        now_utc=now,
    )
    next_lead_utc = compute_lead_utc(next_due_utc, safe_lead_days, now_utc=now)
    next_due_iso = format_utc_iso(next_due_utc)
    next_lead_iso = format_utc_iso(next_lead_utc) if next_lead_utc is not None else None

    with DB_LOCK:
        cur = conn.execute(
            """
            INSERT INTO reminders (
                user_id, person_id, title, details, next_due_at,
                lead_days, next_lead_at, lead_sent, recurrence,
                timezone, status, last_sent_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'active', NULL, ?, ?)
            """,
            (
                str(user_id),
                person_id,
                clean_title,
                details.strip() if isinstance(details, str) and details.strip() else None,
                next_due_iso,
                safe_lead_days,
                next_lead_iso,
                rec,
                tz_name or "Asia/Manila",
                now_iso,
                now_iso,
            ),
        )
        reminder_id = cur.lastrowid
        conn.commit()
        row_cur = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,))
        row = row_cur.fetchone()
        return _row_to_dict(row_cur, row)


def list_reminders(
    conn: sqlite3.Connection,
    user_id: str,
    status: str = "active",
    limit: int = 30,
) -> list[dict]:
    """List reminders for a user ordered by next_due_at ascending."""
    safe_limit = max(1, min(int(limit or 30), 200))
    with DB_LOCK:
        if status and status != "all":
            cur = conn.execute(
                """
                SELECT * FROM reminders
                WHERE user_id = ? AND status = ?
                ORDER BY next_due_at ASC, id ASC
                LIMIT ?
                """,
                (str(user_id), status, safe_limit),
            )
        else:
            cur = conn.execute(
                """
                SELECT * FROM reminders
                WHERE user_id = ?
                ORDER BY next_due_at ASC, id ASC
                LIMIT ?
                """,
                (str(user_id), safe_limit),
            )
        rows = cur.fetchall()
        return [_row_to_dict(cur, r) for r in rows]


def cancel_reminder(
    conn: sqlite3.Connection,
    user_id: str,
    reminder_id: int,
    now_utc: datetime.datetime | None = None,
) -> bool:
    """Cancel an active reminder. Returns True if a row was updated."""
    now_iso = format_utc_iso(_normalize_utc(now_utc))
    with DB_LOCK:
        cur = conn.execute(
            """
            UPDATE reminders
            SET status = 'cancelled', next_lead_at = NULL, updated_at = ?
            WHERE id = ? AND user_id = ? AND status = 'active'
            """,
            (now_iso, int(reminder_id), str(user_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def fetch_due_reminders(
    conn: sqlite3.Connection,
    now_utc: datetime.datetime | None = None,
) -> list[tuple[str, dict]]:
    """Fetch active reminders with due or lead notifications ready to send."""
    now_iso = format_utc_iso(_normalize_utc(now_utc))
    results: list[tuple[str, dict]] = []
    due_ids: set[int] = set()

    with DB_LOCK:
        due_cur = conn.execute(
            """
            SELECT * FROM reminders
            WHERE status = 'active' AND next_due_at <= ?
            ORDER BY next_due_at ASC, id ASC
            """,
            (now_iso,),
        )
        for row in due_cur.fetchall():
            item = _row_to_dict(due_cur, row)
            due_ids.add(item["id"])
            results.append(("due", item))

        lead_cur = conn.execute(
            """
            SELECT * FROM reminders
            WHERE status = 'active'
              AND lead_sent = 0
              AND next_lead_at IS NOT NULL
              AND next_lead_at <= ?
            ORDER BY next_lead_at ASC, id ASC
            """,
            (now_iso,),
        )
        for row in lead_cur.fetchall():
            item = _row_to_dict(lead_cur, row)
            if item["id"] not in due_ids:
                results.append(("lead", item))

    return results


def mark_lead_sent(
    conn: sqlite3.Connection,
    reminder_id: int,
    now_utc: datetime.datetime | None = None,
) -> None:
    """Mark a reminder's lead notification as sent."""
    now_iso = format_utc_iso(_normalize_utc(now_utc))
    with DB_LOCK:
        conn.execute(
            """
            UPDATE reminders
            SET lead_sent = 1, next_lead_at = NULL, last_sent_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (now_iso, now_iso, int(reminder_id)),
        )
        conn.commit()


def advance_after_due_sent(
    conn: sqlite3.Connection,
    reminder: dict,
    now_utc: datetime.datetime | None = None,
) -> dict | None:
    """Complete a one-shot reminder or advance a recurring reminder to its next future due time."""
    now = _normalize_utc(now_utc)
    now_iso = format_utc_iso(now)
    reminder_id = int(reminder["id"])
    recurrence = _validate_recurrence(reminder.get("recurrence", "none"))

    if recurrence == "none":
        with DB_LOCK:
            conn.execute(
                """
                UPDATE reminders
                SET status = 'completed', next_lead_at = NULL, last_sent_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (now_iso, now_iso, reminder_id),
            )
            conn.commit()
            cur = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,))
            row = cur.fetchone()
            return _row_to_dict(cur, row) if row is not None else None

    tz = get_tz(reminder.get("timezone", "Asia/Manila"))
    current_due_utc = parse_utc_iso(reminder["next_due_at"])
    local_due = current_due_utc.astimezone(tz)

    while True:
        local_due = _advance_local_once(local_due, recurrence, tz)
        candidate_utc = local_due.astimezone(datetime.timezone.utc).replace(microsecond=0)
        if candidate_utc > now:
            next_due_utc = candidate_utc
            break

    lead_days = max(0, int(reminder.get("lead_days") or 0))
    next_lead_utc = compute_lead_utc(next_due_utc, lead_days, now_utc=now)
    next_due_iso = format_utc_iso(next_due_utc)
    next_lead_iso = format_utc_iso(next_lead_utc) if next_lead_utc is not None else None

    with DB_LOCK:
        conn.execute(
            """
            UPDATE reminders
            SET next_due_at = ?,
                next_lead_at = ?,
                lead_sent = 0,
                last_sent_at = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (next_due_iso, next_lead_iso, now_iso, now_iso, reminder_id),
        )
        conn.commit()
        cur = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,))
        row = cur.fetchone()
        return _row_to_dict(cur, row) if row is not None else None


def format_due_notification(alert_kind: str, reminder: dict) -> str:
    """Format a plain-text Telegram notification showing local date/time in reminder['timezone']."""
    tz_name = reminder.get("timezone") or "Asia/Manila"
    tz = get_tz(tz_name)
    due_utc = parse_utc_iso(reminder["next_due_at"])
    local_due = due_utc.astimezone(tz)
    when_str = local_due.strftime("%a, %b %d, %Y at %I:%M %p")
    title = (reminder.get("title") or "Reminder").strip()
    details = (reminder.get("details") or "").strip()
    lead_days = int(reminder.get("lead_days") or 0)

    if alert_kind == "lead":
        day_label = "day" if lead_days == 1 else "days"
        header = (
            f"Heads up ({lead_days} {day_label} away): {title}"
            if lead_days > 0
            else f"Upcoming reminder: {title}"
        )
    else:
        header = f"Reminder: {title}"

    lines = [header, f"When: {when_str} ({tz_name})"]
    if details:
        lines.append(f"Details: {details}")
    recurrence = (reminder.get("recurrence") or "none").lower()
    if recurrence != "none":
        lines.append(f"Repeats: {recurrence}")
    return "\n".join(lines)
