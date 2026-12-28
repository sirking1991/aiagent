import asyncio
import datetime
import os

from config import BASE_DIR, DB_PATH, load_env, log
from db import connect_db, get_state, init_db, set_state
from gmail_client import summarize_unread_sync
from llm import call_llm
from monitor import check_endpoints_sync
from reminders import (
    advance_after_due_sent,
    fetch_due_reminders,
    format_due_notification,
    mark_lead_sent,
)
from telegram_client import (
    format_triage_alerts,
    poll_telegram_commands_sync,
    send_telegram,
)
from triage_gmail import run_triage_all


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
        send_telegram(env, msg)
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
    raw_hour = env.get("DIGEST_HOUR", "").strip()
    if not raw_hour:
        return
    try:
        target_hour = int(raw_hour)
    except ValueError:
        return
    now = datetime.datetime.now()
    today = now.strftime("%Y-%m-%d")
    if now.hour == target_hour and get_state(conn, "last_digest_date") != today:
        summary = summarize_unread_sync(env, limit=10)
        send_telegram(env, f"Morning digest ({today}):\n{summary}")
        set_state(conn, "last_digest_date", today)
        log.info("morning digest sent date=%s", today)


async def agent_loop() -> None:
    env = load_env()
    interval = int(env.get("POLL_INTERVAL_SEC", "300"))

    conn = connect_db(DB_PATH)
    init_db(conn)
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


if __name__ == "__main__":
    os.chdir(BASE_DIR)
    asyncio.run(agent_loop())
