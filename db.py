import sqlite3
import threading
import time
from pathlib import Path

DB_LOCK = threading.Lock()


def connect_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30.0, check_same_thread=False)
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    with DB_LOCK:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS seen_mail (
                uid TEXT PRIMARY KEY,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS endpoint_state (
                url TEXT PRIMARY KEY,
                last_ok INTEGER NOT NULL,
                last_alert INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_settings (
                user_id TEXT PRIMARY KEY,
                timezone TEXT NOT NULL DEFAULT 'Asia/Manila',
                default_hour INTEGER NOT NULL DEFAULT 9,
                default_minute INTEGER NOT NULL DEFAULT 0,
                allowed_tg_accounts_json TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS people (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                name TEXT NOT NULL,
                aliases_json TEXT NOT NULL DEFAULT '[]',
                relationship TEXT,
                birthday TEXT,
                email TEXT,
                notes TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(user_id, name)
            );
            CREATE INDEX IF NOT EXISTS idx_people_user_name
                ON people(user_id, lower(name));

            CREATE TABLE IF NOT EXISTS facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                subject TEXT NOT NULL,
                content TEXT NOT NULL,
                source_msg TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_facts_user_subject
                ON facts(user_id, lower(subject));

            CREATE TABLE IF NOT EXISTS pending_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                original_request TEXT NOT NULL,
                intent TEXT NOT NULL,
                collected_json TEXT NOT NULL DEFAULT '{}',
                missing_json TEXT NOT NULL DEFAULT '[]',
                question_asked TEXT,
                expires_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_pending_user_status
                ON pending_tasks(user_id, status);

            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                person_id INTEGER REFERENCES people(id) ON DELETE SET NULL,
                title TEXT NOT NULL,
                details TEXT,
                next_due_at TEXT NOT NULL,
                lead_days INTEGER NOT NULL DEFAULT 0,
                next_lead_at TEXT,
                lead_sent INTEGER NOT NULL DEFAULT 0,
                recurrence TEXT NOT NULL DEFAULT 'none',
                timezone TEXT NOT NULL DEFAULT 'Asia/Manila',
                status TEXT NOT NULL DEFAULT 'active',
                last_sent_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_reminders_due
                ON reminders(status, next_due_at, next_lead_at);
            """
        )
        user_settings_cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(user_settings)").fetchall()
        }
        if "allowed_tg_accounts_json" not in user_settings_cols:
            conn.execute(
                "ALTER TABLE user_settings "
                "ADD COLUMN allowed_tg_accounts_json TEXT NOT NULL DEFAULT '[]'"
            )
        conn.commit()


def get_state(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    with DB_LOCK:
        row = conn.execute(
            "SELECT value FROM bot_state WHERE key = ?", (key,)
        ).fetchone()
    return row[0] if row else default


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    with DB_LOCK:
        conn.execute(
            """
            INSERT INTO bot_state (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        conn.commit()


def is_mail_seen(conn: sqlite3.Connection, uid: str) -> bool:
    with DB_LOCK:
        row = conn.execute(
            "SELECT 1 FROM seen_mail WHERE uid = ?", (uid,)
        ).fetchone()
    return row is not None


def mark_mail_seen(conn: sqlite3.Connection, uid: str) -> None:
    with DB_LOCK:
        conn.execute(
            "INSERT OR IGNORE INTO seen_mail (uid, created_at) VALUES (?, ?)",
            (uid, int(time.time())),
        )
        conn.commit()


def get_endpoint_state(conn: sqlite3.Connection, url: str) -> tuple[int, int]:
    with DB_LOCK:
        row = conn.execute(
            "SELECT last_ok, last_alert FROM endpoint_state WHERE url = ?",
            (url,),
        ).fetchone()
    if not row:
        return 1, 0
    return int(row[0]), int(row[1])


def upsert_endpoint_state(
    conn: sqlite3.Connection, url: str, ok: int, last_alert: int
) -> None:
    with DB_LOCK:
        conn.execute(
            """
            INSERT INTO endpoint_state (url, last_ok, last_alert)
            VALUES (?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                last_ok = excluded.last_ok,
                last_alert = excluded.last_alert
            """,
            (url, ok, last_alert),
        )
        conn.commit()
