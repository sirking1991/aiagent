"""SQLite-backed memory store for user settings, people, and facts."""

import datetime
import json
import re
import sqlite3

from db import DB_LOCK

DEFAULT_TIMEZONE = "Asia/Manila"
DEFAULT_HOUR = 9
DEFAULT_MINUTE = 0

_BIRTHDAY_MM_DD_RE = re.compile(r"^(\d{1,2})-(\d{1,2})$")
_BIRTHDAY_YYYY_MM_DD_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_TG_NUMERIC_ID_RE = re.compile(r"^-?\d+$")
_TG_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,64}$")


def _utc_now() -> str:
    """Return current UTC timestamp in ISO-8601 format ending with 'Z'."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_aliases(raw_json: str | None) -> list[str]:
    """Safely deserialize aliases_json into a list of strings."""
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item).strip() for item in parsed if isinstance(item, str) and item.strip()]


def _merge_aliases(existing: list[str], incoming: list[str] | None) -> list[str]:
    """Merge alias lists uniquely (case-insensitive) while preserving order."""
    merged: list[str] = []
    seen: set[str] = set()
    for source in (existing, incoming or []):
        for alias in source:
            if not isinstance(alias, str):
                continue
            cleaned = alias.strip()
            if not cleaned:
                continue
            key = cleaned.lower()
            if key not in seen:
                seen.add(key)
                merged.append(cleaned)
    return merged


def _row_to_person(row: tuple) -> dict:
    """Convert a selected people row to a dictionary."""
    return {
        "id": row[0],
        "name": row[1],
        "aliases": _parse_aliases(row[2]),
        "relationship": row[3],
        "birthday": row[4],
        "email": row[5],
        "notes": row[6],
    }


def _escape_like(value: str) -> str:
    """Escape SQL LIKE wildcard characters."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_tg_account(raw: str) -> str:
    """Validate and normalize a Telegram chat/user ID or @username."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise ValueError(
            "Telegram account must not be empty. Provide a numeric chat/user ID or @username."
        )

    if cleaned.startswith(("https://t.me/", "http://t.me/", "t.me/")):
        cleaned = cleaned.split("t.me/", 1)[1].split("?", 1)[0].strip("/")

    if _TG_NUMERIC_ID_RE.match(cleaned):
        if int(cleaned) == 0:
            raise ValueError("Telegram chat/user ID cannot be 0.")
        return str(int(cleaned))

    handle = cleaned.lstrip("@")
    if _TG_USERNAME_RE.match(handle):
        return f"@{handle.lower()}"

    raise ValueError(
        f"Invalid Telegram account {raw!r}. Expected a numeric chat/user ID (e.g. 123456789) or @username."
    )


def _parse_tg_accounts(raw_json: str | None) -> list[str]:
    """Safely deserialize allowed_tg_accounts_json into normalized identifiers."""
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        try:
            norm = normalize_tg_account(str(item))
        except ValueError:
            continue
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def _merge_tg_accounts(accounts: list[str]) -> list[str]:
    """Normalize and deduplicate a list of Telegram account identifiers."""
    merged: list[str] = []
    seen: set[str] = set()
    for item in accounts:
        norm = normalize_tg_account(str(item))
        if norm not in seen:
            seen.add(norm)
            merged.append(norm)
    return merged


def get_user_settings(conn: sqlite3.Connection, user_id: str) -> dict:
    """Return user settings, falling back to defaults if not stored."""
    with DB_LOCK:
        row = conn.execute(
            """
            SELECT timezone, default_hour, default_minute, allowed_tg_accounts_json, updated_at
            FROM user_settings
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

    if row is None:
        return {
            "user_id": user_id,
            "timezone": DEFAULT_TIMEZONE,
            "default_hour": DEFAULT_HOUR,
            "default_minute": DEFAULT_MINUTE,
            "allowed_tg_accounts": [],
            "updated_at": None,
        }

    return {
        "user_id": user_id,
        "timezone": row[0],
        "default_hour": row[1],
        "default_minute": row[2],
        "allowed_tg_accounts": _parse_tg_accounts(row[3]),
        "updated_at": row[4],
    }


def set_user_settings(
    conn: sqlite3.Connection,
    user_id: str,
    timezone: str | None = None,
    default_hour: int | None = None,
    default_minute: int | None = None,
    allowed_tg_accounts: list[str] | None = None,
) -> dict:
    """Upsert user settings, overwriting only non-None fields."""
    if timezone is not None:
        timezone = timezone.strip()
        if not timezone:
            raise ValueError("timezone must not be empty")

    if default_hour is not None:
        if isinstance(default_hour, bool) or not isinstance(default_hour, int) or not (0 <= default_hour <= 23):
            raise ValueError("default_hour must be an integer between 0 and 23")

    if default_minute is not None:
        if isinstance(default_minute, bool) or not isinstance(default_minute, int) or not (0 <= default_minute <= 59):
            raise ValueError("default_minute must be an integer between 0 and 59")

    normalized_tg = (
        _merge_tg_accounts(allowed_tg_accounts)
        if allowed_tg_accounts is not None
        else None
    )

    now = _utc_now()
    with DB_LOCK:
        row = conn.execute(
            """
            SELECT timezone, default_hour, default_minute, allowed_tg_accounts_json
            FROM user_settings
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

        cur_tz = row[0] if row is not None else DEFAULT_TIMEZONE
        cur_hour = row[1] if row is not None else DEFAULT_HOUR
        cur_minute = row[2] if row is not None else DEFAULT_MINUTE
        cur_tg = _parse_tg_accounts(row[3]) if row is not None else []

        new_tz = timezone if timezone is not None else cur_tz
        new_hour = default_hour if default_hour is not None else cur_hour
        new_minute = default_minute if default_minute is not None else cur_minute
        new_tg = normalized_tg if normalized_tg is not None else cur_tg

        conn.execute(
            """
            INSERT INTO user_settings (
                user_id, timezone, default_hour, default_minute,
                allowed_tg_accounts_json, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                timezone = excluded.timezone,
                default_hour = excluded.default_hour,
                default_minute = excluded.default_minute,
                allowed_tg_accounts_json = excluded.allowed_tg_accounts_json,
                updated_at = excluded.updated_at
            """,
            (user_id, new_tz, new_hour, new_minute, json.dumps(new_tg), now),
        )
        conn.commit()

    return {
        "user_id": user_id,
        "timezone": new_tz,
        "default_hour": new_hour,
        "default_minute": new_minute,
        "allowed_tg_accounts": new_tg,
        "updated_at": now,
    }


def _owner_norm(owner_user_id: str) -> str:
    cleaned = (owner_user_id or "").strip()
    if not cleaned:
        return ""
    try:
        return normalize_tg_account(cleaned)
    except ValueError:
        return cleaned


def ensure_primary_tg_account(conn: sqlite3.Connection, owner_user_id: str) -> list[str]:
    """Ensure the primary Telegram owner ID is stored in user_settings preferences."""
    owner = _owner_norm(owner_user_id)
    if not owner:
        return []
    settings = get_user_settings(conn, owner)
    accounts = list(settings.get("allowed_tg_accounts") or [])
    if owner not in accounts:
        accounts = [owner, *accounts]
        set_user_settings(conn, owner, allowed_tg_accounts=accounts)
    return accounts


def get_allowed_tg_accounts(conn: sqlite3.Connection, owner_user_id: str) -> list[str]:
    """Return all allowed Telegram accounts from preferences (always keeping primary first)."""
    owner = _owner_norm(owner_user_id)
    if not owner:
        return []
    settings = get_user_settings(conn, owner)
    stored = list(settings.get("allowed_tg_accounts") or [])
    if owner not in stored:
        return [owner, *stored]
    return [owner, *[a for a in stored if a != owner]]


def add_allowed_tg_account(
    conn: sqlite3.Connection, owner_user_id: str, account: str
) -> tuple[str, list[str], bool]:
    """Add a Telegram chat/user ID or @username to owner preferences."""
    owner = _owner_norm(owner_user_id)
    if not owner:
        raise ValueError("Missing primary owner user_id")
    normalized = normalize_tg_account(account)
    current = ensure_primary_tg_account(conn, owner)
    if normalized in current:
        return normalized, get_allowed_tg_accounts(conn, owner), False
    updated = [*current, normalized]
    set_user_settings(conn, owner, allowed_tg_accounts=updated)
    return normalized, get_allowed_tg_accounts(conn, owner), True


def remove_allowed_tg_account(
    conn: sqlite3.Connection, owner_user_id: str, account: str
) -> tuple[str, list[str], bool]:
    """Remove a non-primary Telegram account from owner preferences."""
    owner = _owner_norm(owner_user_id)
    if not owner:
        raise ValueError("Missing primary owner user_id")
    normalized = normalize_tg_account(account)
    if normalized == owner:
        raise ValueError("Cannot remove the primary Telegram account configured in .env.")
    current = ensure_primary_tg_account(conn, owner)
    if normalized not in current:
        return normalized, get_allowed_tg_accounts(conn, owner), False
    updated = [a for a in current if a != normalized]
    set_user_settings(conn, owner, allowed_tg_accounts=updated)
    return normalized, get_allowed_tg_accounts(conn, owner), True


def is_tg_sender_allowed(
    conn: sqlite3.Connection,
    owner_user_id: str,
    chat_id: str,
    chat_type: str = "",
    username: str = "",
) -> bool:
    """Return True if an incoming Telegram sender/chat is authorized in preferences."""
    clean_chat = (chat_id or "").strip()
    if not clean_chat:
        return False
    owner = _owner_norm(owner_user_id)
    if owner and clean_chat == owner:
        return True
    allowed = set(get_allowed_tg_accounts(conn, owner))
    if clean_chat in allowed:
        return True
    clean_uname = (username or "").strip().lstrip("@").lower()
    if chat_type.strip().lower() == "private" and clean_uname:
        if f"@{clean_uname}" in allowed:
            return True
    return False


def normalize_birthday(raw: str | None) -> str | None:
    """Validate and normalize a birthday in MM-DD or YYYY-MM-DD format.

    Allows 02-29 for month-day birthdays. Raises ValueError on invalid input.
    """
    if raw is None:
        return None

    cleaned = raw.strip()
    if not cleaned:
        return None

    full_match = _BIRTHDAY_YYYY_MM_DD_RE.match(cleaned)
    if full_match:
        year = int(full_match.group(1))
        month = int(full_match.group(2))
        day = int(full_match.group(3))
        try:
            normalized = datetime.date(year, month, day)
        except ValueError as exc:
            raise ValueError(f"Invalid birthday date: {raw!r}") from exc
        return normalized.strftime("%Y-%m-%d")

    short_match = _BIRTHDAY_MM_DD_RE.match(cleaned)
    if short_match:
        month = int(short_match.group(1))
        day = int(short_match.group(2))
        try:
            # Use leap year 2000 so 02-29 is accepted.
            normalized = datetime.date(2000, month, day)
        except ValueError as exc:
            raise ValueError(f"Invalid birthday date: {raw!r}") from exc
        return normalized.strftime("%m-%d")

    raise ValueError(f"Invalid birthday format: {raw!r}. Expected MM-DD or YYYY-MM-DD.")


def lookup_person(conn: sqlite3.Connection, user_id: str, query: str) -> list[dict]:
    """Search people case-insensitively across name, aliases, relationship, and email.

    Exact name/alias matches are returned before substring matches.
    """
    cleaned = (query or "").strip()
    if not cleaned:
        return []
    q_lower = cleaned.lower()

    with DB_LOCK:
        rows = conn.execute(
            """
            SELECT id, name, aliases_json, relationship, birthday, email, notes
            FROM people
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchall()

    exact_matches: list[dict] = []
    partial_matches: list[dict] = []

    for row in rows:
        person = _row_to_person(row)
        name_lower = person["name"].lower()
        alias_lowers = [a.lower() for a in person["aliases"]]

        if name_lower == q_lower or q_lower in alias_lowers:
            exact_matches.append(person)
            continue

        haystacks = [name_lower, *alias_lowers]
        if person["relationship"]:
            haystacks.append(person["relationship"].lower())
        if person["email"]:
            haystacks.append(person["email"].lower())

        if any(q_lower in text for text in haystacks):
            partial_matches.append(person)

    exact_matches.sort(key=lambda p: p["name"].lower())
    partial_matches.sort(key=lambda p: p["name"].lower())
    return exact_matches + partial_matches


def upsert_person(
    conn: sqlite3.Connection,
    user_id: str,
    name: str,
    relationship: str | None = None,
    birthday: str | None = None,
    email: str | None = None,
    notes: str | None = None,
    aliases: list[str] | None = None,
) -> dict:
    """Create or update a person matched case-insensitively by name.

    Only non-None fields are overwritten. Aliases are merged uniquely
    in a case-insensitive manner.
    """
    cleaned_name = (name or "").strip()
    if not cleaned_name:
        raise ValueError("name must not be empty")

    normalized_bday = normalize_birthday(birthday) if birthday is not None else None
    now = _utc_now()

    with DB_LOCK:
        row = conn.execute(
            """
            SELECT id, name, aliases_json, relationship, birthday, email, notes, created_at
            FROM people
            WHERE user_id = ? AND LOWER(name) = LOWER(?)
            """,
            (user_id, cleaned_name),
        ).fetchone()

        if row is not None:
            person_id = row[0]
            stored_name = row[1]
            merged_aliases = _merge_aliases(_parse_aliases(row[2]), aliases)
            new_relationship = relationship.strip() if relationship is not None else row[3]
            new_birthday = normalized_bday if birthday is not None else row[4]
            new_email = email.strip() if email is not None else row[5]
            new_notes = notes.strip() if notes is not None else row[6]
            created_at = row[7]

            conn.execute(
                """
                UPDATE people
                SET aliases_json = ?,
                    relationship = ?,
                    birthday = ?,
                    email = ?,
                    notes = ?,
                    updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    json.dumps(merged_aliases),
                    new_relationship,
                    new_birthday,
                    new_email,
                    new_notes,
                    now,
                    person_id,
                    user_id,
                ),
            )
            conn.commit()
        else:
            stored_name = cleaned_name
            merged_aliases = _merge_aliases([], aliases)
            new_relationship = relationship.strip() if relationship is not None else None
            new_birthday = normalized_bday
            new_email = email.strip() if email is not None else None
            new_notes = notes.strip() if notes is not None else None
            created_at = now

            cursor = conn.execute(
                """
                INSERT INTO people (
                    user_id, name, aliases_json, relationship, birthday, email, notes, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    stored_name,
                    json.dumps(merged_aliases),
                    new_relationship,
                    new_birthday,
                    new_email,
                    new_notes,
                    created_at,
                    now,
                ),
            )
            person_id = cursor.lastrowid
            conn.commit()

    return {
        "id": person_id,
        "name": stored_name,
        "aliases": merged_aliases,
        "relationship": new_relationship,
        "birthday": new_birthday,
        "email": new_email,
        "notes": new_notes,
        "created_at": created_at,
        "updated_at": now,
    }


def list_people(conn: sqlite3.Connection, user_id: str, limit: int = 25) -> list[dict]:
    """List people for a user ordered alphabetically by name."""
    if limit <= 0:
        return []

    with DB_LOCK:
        rows = conn.execute(
            """
            SELECT id, name, aliases_json, relationship, birthday, email, notes
            FROM people
            WHERE user_id = ?
            ORDER BY LOWER(name) ASC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()

    return [_row_to_person(row) for row in rows]


def search_facts(conn: sqlite3.Connection, user_id: str, query: str, limit: int = 10) -> list[dict]:
    """Case-insensitive substring search across category, subject, and content."""
    cleaned = (query or "").strip()
    if not cleaned or limit <= 0:
        return []

    pattern = f"%{_escape_like(cleaned.lower())}%"

    with DB_LOCK:
        rows = conn.execute(
            """
            SELECT id, category, subject, content, source_msg, created_at, updated_at
            FROM facts
            WHERE user_id = ?
              AND (
                  LOWER(category) LIKE ? ESCAPE '\\'
                  OR LOWER(subject) LIKE ? ESCAPE '\\'
                  OR LOWER(content) LIKE ? ESCAPE '\\'
              )
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            """,
            (user_id, pattern, pattern, pattern, limit),
        ).fetchall()

    return [
        {
            "id": row[0],
            "category": row[1],
            "subject": row[2],
            "content": row[3],
            "source_msg": row[4],
            "created_at": row[5],
            "updated_at": row[6],
        }
        for row in rows
    ]


def save_fact(
    conn: sqlite3.Connection,
    user_id: str,
    category: str,
    subject: str,
    content: str,
    source_msg: str | None = None,
) -> dict:
    """Insert a new fact for a user and return the stored record."""
    cleaned_category = (category or "").strip() or "general"
    cleaned_subject = (subject or "").strip()
    cleaned_content = (content or "").strip()
    if not cleaned_subject:
        raise ValueError("subject must not be empty")
    if not cleaned_content:
        raise ValueError("content must not be empty")

    now = _utc_now()
    with DB_LOCK:
        cursor = conn.execute(
            """
            INSERT INTO facts (user_id, category, subject, content, source_msg, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, cleaned_category, cleaned_subject, cleaned_content, source_msg, now, now),
        )
        fact_id = cursor.lastrowid
        conn.commit()

    return {
        "id": fact_id,
        "category": cleaned_category,
        "subject": cleaned_subject,
        "content": cleaned_content,
        "source_msg": source_msg,
        "created_at": now,
        "updated_at": now,
    }


def delete_fact(conn: sqlite3.Connection, user_id: str, fact_id: int) -> bool:
    """Delete a fact by id for the given user. Returns True if a row was deleted."""
    with DB_LOCK:
        cursor = conn.execute(
            "DELETE FROM facts WHERE id = ? AND user_id = ?",
            (fact_id, user_id),
        )
        conn.commit()
        return cursor.rowcount > 0


def delete_person(conn: sqlite3.Connection, user_id: str, person_id: int) -> bool:
    """Delete a person by id for the given user. Returns True if a row was deleted."""
    with DB_LOCK:
        cursor = conn.execute(
            "DELETE FROM people WHERE id = ? AND user_id = ?",
            (person_id, user_id),
        )
        conn.commit()
        return cursor.rowcount > 0
