import asyncio
import datetime
import fcntl
import os

from config import BASE_DIR, DB_PATH, load_env, log
from db import connect_db, get_state, init_db, set_state
from gmail_client import summarize_unread_sync
from llm import call_llm
from memory_store import ensure_primary_tg_account
from monitor import check_endpoints_sync
from reminders import (
    advance_after_due_sent,
    fetch_due_reminders,
    format_due_notification,
    get_tz,
    mark_lead_sent,
)
from telegram_client import (
    format_triage_alerts,
    poll_telegram_commands_sync,
    send_telegram,
)
from triage_gmail import CLIENT_DIGEST_KEY, run_triage_all

DIGEST_HOURS_MANILA = (8, 18)


async def telegram_loop(env: dict[str, str], conn) -> None:
    while True:
        try:
            await asyncio.to_thread(poll_telegram_commands_sync, env, conn)
        except Exception:
            log.exception("tg loop error")
        await asyncio.sleep(5)


def _process_due_reminders_sync(env: dict[str, str], conn) -> int:
    due_items = fetch_due_reminders(conn)
    sent = 0
    for alert_kind, reminder in due_items:
        msg = format_due_notification(alert_kind, reminder)
        target_chat = str(reminder.get("user_id") or "").strip() or None
        send_telegram(env, msg, chat_id=target_chat)
        if alert_kind == "lead":
            mark_lead_sent(conn, int(reminder["id"]))
        else:
            advance_after_due_sent(conn, reminder)
        log.info(
            "reminder sent id=%s kind=%s title=%r",
            reminder.get("id"),
            alert_kind,
            str(reminder.get("title", ""))[:60],
        )
        sent += 1
    return sent


async def reminder_loop(env: dict[str, str], conn) -> None:
    while True:
        try:
            await asyncio.to_thread(_process_due_reminders_sync, env, conn)
        except Exception:
            log.exception("reminder loop error")
        await asyncio.sleep(30)


def _maybe_send_digest(env: dict[str, str], conn) -> None:
    import json

    tz = get_tz("Asia/Manila")
    now = datetime.datetime.now(tz)
    if now.hour not in DIGEST_HOURS_MANILA:
        return
    slot = now.strftime("%Y-%m-%d-%H")
    if get_state(conn, "last_client_digest_slot") == slot:
        return

    raw = get_state(conn, CLIENT_DIGEST_KEY)
    try:
        queued = json.loads(raw) if raw else []
        if not isinstance(queued, list):
            queued = []
    except Exception:
        queued = []

    set_state(conn, "last_client_digest_slot", slot)
    if not queued:
        return

    set_state(conn, CLIENT_DIGEST_KEY, "[]")
    label = "Morning" if now.hour == 8 else "Evening"
    header = f"{label} client email digest ({now.strftime('%Y-%m-%d %I:%M %p')} Asia/Manila):"
    body = format_triage_alerts(queued, conn=conn)
    body = body.replace("New priority email(s):", header, 1)
    send_telegram(env, body)
    log.info("client digest sent slot=%s count=%s", slot, len(queued))


async def agent_loop() -> None:
    env = load_env()
    interval = int(env.get("POLL_INTERVAL_SEC", "300"))

    conn = connect_db(DB_PATH)
    init_db(conn)
    ensure_primary_tg_account(conn, env.get("TELEGRAM_CHAT_ID", "").strip())
    tg_task = asyncio.create_task(telegram_loop(env, conn))
    reminder_task = asyncio.create_task(reminder_loop(env, conn))

    log.info("agent starting pid=%s interval=%ss", os.getpid(), interval)
    try:
        while True:
            try:
                stats = await asyncio.to_thread(run_triage_all, env, conn, call_llm, 5)
                alerts = await asyncio.to_thread(check_endpoints_sync, env, conn)

                priority_alerts = stats.get("alerts") or []
                if priority_alerts:
                    await asyncio.to_thread(
                        send_telegram, env, format_triage_alerts(priority_alerts, conn=conn)
                    )
                if alerts:
                    await asyncio.to_thread(
                        send_telegram, env, "DOWN:\n" + "\n".join(alerts)
                    )
                await asyncio.to_thread(_maybe_send_digest, env, conn)

                log.info(
                    "triage seen=%s drafts=%s by_cat=%s priority_alerts=%s endpoint_alerts=%s",
                    stats.get("seen", 0),
                    stats.get("drafts", 0),
                    stats.get("by_cat", {}),
                    len(priority_alerts),
                    len(alerts),
                )
            except Exception:
                log.exception("cycle error")

            await asyncio.sleep(interval)
    finally:
        tg_task.cancel()
        reminder_task.cancel()


_LOCK_PATH = BASE_DIR / "agent.lock"


def _acquire_single_instance_lock():
    fh = open(_LOCK_PATH, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(f"{os.getpid()}\n")
    fh.flush()
    return fh


if __name__ == "__main__":
    os.chdir(BASE_DIR)
    _lock_fh = _acquire_single_instance_lock()
    if _lock_fh is None:
        log.info("agent already running; exiting duplicate pid=%s", os.getpid())
        raise SystemExit(0)
    try:
        asyncio.run(agent_loop())
    finally:
        _lock_fh.close()
