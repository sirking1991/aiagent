"""SQLite-backed CRUD helpers for pending clarification/confirmation tasks."""

import datetime
import json
import sqlite3

from db import DB_LOCK

_VALID_KINDS = ("clarification", "confirmation")
_DEFAULT_TTL_HOURS = {
    "clarification": 168.0,
    "confirmation": 0.25,
}
_SELECT_COLUMNS = (
    "id, user_id, kind, status, original_request, intent, "
    "collected_json, missing_json, question_asked, expires_at, "
    "created_at, updated_at"
)


def _normalize_utc(now_utc: datetime.datetime | None) -> datetime.datetime:
    if now_utc is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=datetime.timezone.utc)
    return now_utc.astimezone(datetime.timezone.utc)


def _to_iso_z(dt: datetime.datetime) -> str:
    return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_load_dict(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _safe_load_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
        return value if isinstance(value, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _row_to_dict(row: tuple | sqlite3.Row) -> dict:
    return {
        "id": row[0],
        "user_id": row[1],
        "kind": row[2],
        "status": row[3],
        "original_request": row[4],
        "intent": row[5],
        "collected": _safe_load_dict(row[6]),
        "missing": _safe_load_list(row[7]),
        "question_asked": row[8],
        "expires_at": row[9],
        "created_at": row[10],
        "updated_at": row[11],
    }


def create_pending_task(
    conn: sqlite3.Connection,
    user_id: str,
    kind: str,
    original_request: str,
    intent: str,
    collected: dict | None = None,
    missing: list[str] | None = None,
    question_asked: str | None = None,
    ttl_hours: float | None = None,
    now_utc: datetime.datetime | None = None,
) -> dict:
    if kind not in _VALID_KINDS:
        raise ValueError(f"Invalid pending task kind: {kind!r}. Must be one of {_VALID_KINDS}.")

    now_dt = _normalize_utc(now_utc)
    now_iso = _to_iso_z(now_dt)

    effective_ttl = _DEFAULT_TTL_HOURS[kind] if ttl_hours is None else ttl_hours
    expires_at = _to_iso_z(now_dt + datetime.timedelta(hours=effective_ttl))

    collected_dict = dict(collected) if collected is not None else {}
    missing_list = list(missing) if missing is not None else []
    collected_json = json.dumps(collected_dict, ensure_ascii=False)
    missing_json = json.dumps(missing_list, ensure_ascii=False)

    with DB_LOCK:
        cur = conn.execute(
            """
            INSERT INTO pending_tasks (
                user_id, kind, status, original_request, intent,
                collected_json, missing_json, question_asked, expires_at,
                created_at, updated_at
            ) VALUES (?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                kind,
                original_request,
                intent,
                collected_json,
                missing_json,
                question_asked,
                expires_at,
                now_iso,
                now_iso,
            ),
        )
        task_id = cur.lastrowid
        conn.commit()

    return {
        "id": task_id,
        "user_id": user_id,
        "kind": kind,
        "status": "open",
        "original_request": original_request,
        "intent": intent,
        "collected": collected_dict,
        "missing": missing_list,
        "question_asked": question_asked,
        "expires_at": expires_at,
        "created_at": now_iso,
        "updated_at": now_iso,
    }


def get_open_tasks(
    conn: sqlite3.Connection,
    user_id: str,
    now_utc: datetime.datetime | None = None,
) -> list[dict]:
    now_iso = _to_iso_z(_normalize_utc(now_utc))

    with DB_LOCK:
        cur = conn.execute(
            """
            UPDATE pending_tasks
            SET status = 'expired', updated_at = ?
            WHERE user_id = ?
              AND status = 'open'
              AND expires_at IS NOT NULL
              AND expires_at <= ?
            """,
            (now_iso, user_id, now_iso),
        )
        if cur.rowcount > 0:
            conn.commit()

        rows = conn.execute(
            f"""
            SELECT {_SELECT_COLUMNS}
            FROM pending_tasks
            WHERE user_id = ? AND status = 'open'
            ORDER BY id ASC
            """,
            (user_id,),
        ).fetchall()

    return [_row_to_dict(row) for row in rows]


def get_task_by_id(
    conn: sqlite3.Connection,
    user_id: str,
    task_id: int,
) -> dict | None:
    with DB_LOCK:
        row = conn.execute(
            f"""
            SELECT {_SELECT_COLUMNS}
            FROM pending_tasks
            WHERE id = ? AND user_id = ?
            """,
            (task_id, user_id),
        ).fetchone()

    return _row_to_dict(row) if row is not None else None


def update_pending_task(
    conn: sqlite3.Connection,
    user_id: str,
    task_id: int,
    collected_patch: dict | None = None,
    remaining_missing: list[str] | None = None,
    question_asked: str | None = None,
    now_utc: datetime.datetime | None = None,
) -> dict | None:
    now_iso = _to_iso_z(_normalize_utc(now_utc))

    with DB_LOCK:
        row = conn.execute(
            f"""
            SELECT {_SELECT_COLUMNS}
            FROM pending_tasks
            WHERE id = ? AND user_id = ?
            """,
            (task_id, user_id),
        ).fetchone()
        if row is None:
            return None

        task = _row_to_dict(row)
        merged_collected = dict(task["collected"])
        if collected_patch is not None:
            merged_collected.update(collected_patch)

        new_missing = list(remaining_missing) if remaining_missing is not None else task["missing"]
        new_question = question_asked if question_asked is not None else task["question_asked"]

        conn.execute(
            """
            UPDATE pending_tasks
            SET collected_json = ?,
                missing_json = ?,
                question_asked = ?,
                updated_at = ?
            WHERE id = ? AND user_id = ?
            """,
            (
                json.dumps(merged_collected, ensure_ascii=False),
                json.dumps(new_missing, ensure_ascii=False),
                new_question,
                now_iso,
                task_id,
                user_id,
            ),
        )
        conn.commit()

    task["collected"] = merged_collected
    task["missing"] = new_missing
    task["question_asked"] = new_question
    task["updated_at"] = now_iso
    return task


def resolve_pending_task(
    conn: sqlite3.Connection,
    user_id: str,
    task_id: int,
    now_utc: datetime.datetime | None = None,
) -> bool:
    now_iso = _to_iso_z(_normalize_utc(now_utc))

    with DB_LOCK:
        cur = conn.execute(
            """
            UPDATE pending_tasks
            SET status = 'resolved', updated_at = ?
            WHERE id = ? AND user_id = ? AND status = 'open'
            """,
            (now_iso, task_id, user_id),
        )
        changed = cur.rowcount > 0
        if changed:
            conn.commit()

    return changed


def cancel_pending_task(
    conn: sqlite3.Connection,
    user_id: str,
    task_id: int,
    now_utc: datetime.datetime | None = None,
) -> bool:
    now_iso = _to_iso_z(_normalize_utc(now_utc))

    with DB_LOCK:
        cur = conn.execute(
            """
            UPDATE pending_tasks
            SET status = 'cancelled', updated_at = ?
            WHERE id = ? AND user_id = ? AND status = 'open'
            """,
            (now_iso, task_id, user_id),
        )
        changed = cur.rowcount > 0
        if changed:
            conn.commit()

    return changed


def format_open_tasks_for_prompt(tasks: list[dict]) -> str:
    if not tasks:
        return ""

    lines: list[str] = []
    for task in tasks:
        collected_str = json.dumps(task.get("collected") or {}, ensure_ascii=False)
        missing_str = json.dumps(task.get("missing") or [], ensure_ascii=False)
        parts = [
            f"[#{task.get('id')}] ({task.get('kind')}) intent={task.get('intent')}",
            f"request={task.get('original_request')!r}",
            f"collected={collected_str}",
            f"missing={missing_str}",
        ]
        question = task.get("question_asked")
        if question:
            parts.append(f"question={question!r}")
        lines.append(" | ".join(parts))
    return "\n".join(lines)
