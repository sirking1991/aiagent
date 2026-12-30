import datetime
import json
import re
import sqlite3
import subprocess
import threading
import time
import urllib.request

from config import BASE_DIR, LOG_PATH, log
from db import get_state, set_state
from gmail_client import (
    execute_pending_trash_sync,
    get_cached_labels,
    get_gmail_accounts,
    get_last_alert_list,
    get_last_email_list,
    preview_trash_by_numbers_sync,
    preview_trash_sync,
    read_email_raw,
    save_last_alert_list,
    save_last_email_list,
    search_messages_raw,
    summarize_unread_sync,
)
from llm import call_llm, plan_tool_call, strip_markdown
from media import (
    extract_telegram_media,
    send_telegram_voice,
    summarize_for_voice,
    synthesize_speech_ogg,
)
from memory_store import (
    add_allowed_tg_account,
    delete_fact,
    delete_person,
    ensure_primary_tg_account,
    get_allowed_tg_accounts,
    get_user_settings,
    is_tg_sender_allowed,
    list_people,
    lookup_person,
    remove_allowed_tg_account,
    save_fact,
    search_facts,
    set_user_settings,
    upsert_person,
)
from monitor import check_endpoints_sync
from pending_tasks import (
    cancel_pending_task,
    create_pending_task,
    format_open_tasks_for_prompt,
    get_open_tasks,
    resolve_pending_task,
    update_pending_task,
)
from reminders import (
    cancel_reminder,
    create_reminder,
    get_tz,
    list_reminders,
    parse_utc_iso,
)
from triage_gmail import run_triage, run_triage_all
from self_update import (
    list_source_files,
    propose_branch_update,
    pull_and_verify_main,
    read_source_file,
)
from tools.gdrive import list_drive_files, read_drive_file, records_to_csv, save_to_drive
from tools.research import format_places_plain, places_to_records, search_places_raw


_START_TS = time.time()
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_TASK: str = ""
_SESSION_TIMEOUT_SEC = 1800
_CHAT_SESSIONS: dict[str, tuple[str, float]] = {}
_RECENT_IGNORED_TG_KEY = "recent_ignored_tg"


def _log_preview(text: str, limit: int = 240) -> str:
    """Collapse whitespace so log lines stay single-line and bounded."""
    collapsed = " ".join((text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3] + "..."


def _last_context_key(primary_chat_id: str, chat_id: str) -> str:
    return "last_context" if chat_id == primary_chat_id else f"last_context:{chat_id}"


def _get_or_start_chat_session(
    chat_id: str,
    user_label: str = "-",
    role: str = "owner",
    now_ts: float | None = None,
) -> str:
    """Return an active session ID for chat_id, starting a new one after inactivity."""
    now = time.time() if now_ts is None else now_ts
    with _ACTIVE_LOCK:
        existing = _CHAT_SESSIONS.get(chat_id)
        if existing and (now - existing[1]) <= _SESSION_TIMEOUT_SEC:
            session_id = existing[0]
            _CHAT_SESSIONS[chat_id] = (session_id, now)
            return session_id
        stamp = datetime.datetime.now(get_tz("Asia/Manila")).strftime("%Y%m%d-%H%M%S")
        tail = chat_id[-4:] if len(chat_id) >= 4 else chat_id
        session_id = f"{stamp}-{tail}"
        _CHAT_SESSIONS[chat_id] = (session_id, now)
    log.info(
        "tg session start session=%s chat=%s user=%s role=%s",
        session_id,
        chat_id,
        user_label,
        role,
    )
    return session_id


def _load_recent_ignored_tg(conn: sqlite3.Connection) -> list[dict]:
    raw = get_state(conn, _RECENT_IGNORED_TG_KEY)
    if not raw:
        return []
    try:
        items = json.loads(raw)
        return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []
    except Exception:
        return []


def _record_ignored_tg(
    conn: sqlite3.Connection, chat_id: str, username: str, display_name: str
) -> None:
    items = [i for i in _load_recent_ignored_tg(conn) if str(i.get("chat_id", "")) != chat_id]
    entry = {
        "chat_id": chat_id,
        "username": f"@{username.lstrip('@').lower()}" if username else "",
        "name": display_name or "",
        "seen_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    items.insert(0, entry)
    set_state(conn, _RECENT_IGNORED_TG_KEY, json.dumps(items[:5], ensure_ascii=False))


def _clear_ignored_tg(conn: sqlite3.Connection, account: str) -> None:
    items = _load_recent_ignored_tg(conn)
    if not items:
        return
    clean = account.strip().lower()
    kept = [
        i
        for i in items
        if str(i.get("chat_id", "")).lower() != clean
        and str(i.get("username", "")).lower() != clean
    ]
    if len(kept) != len(items):
        set_state(conn, _RECENT_IGNORED_TG_KEY, json.dumps(kept, ensure_ascii=False))


def _set_active_task(label: str) -> None:
    global _ACTIVE_TASK
    with _ACTIVE_LOCK:
        _ACTIVE_TASK = label


def _get_active_task() -> str:
    with _ACTIVE_LOCK:
        return _ACTIVE_TASK


def _format_uptime(seconds: float) -> str:
    secs = max(0, int(seconds))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def format_tasks_status(
    conn: sqlite3.Connection, chat_id: str, is_owner: bool = True
) -> str:
    import os

    uptime = _format_uptime(time.time() - _START_TS)
    active = _get_active_task()
    lines = [
        f"Agent Status (PID {os.getpid()}, up {uptime})",
        f"Active now: {active or 'Idle'}",
        "",
    ]

    # Pending trash (owner-only global queue)
    pending_trash_raw = get_state(conn, "pending_trash") if is_owner else ""
    open_tasks = get_open_tasks(conn, chat_id)
    if pending_trash_raw or open_tasks:
        lines.append("Waiting on you:")
        if pending_trash_raw:
            try:
                pt = json.loads(pending_trash_raw)
                cnt = len(pt.get("items") or pt.get("ids") or [])
                lines.append(f"- [CONFIRM] Trash {cnt} email(s) ({pt.get('query', '')})")
            except Exception:
                lines.append("- [CONFIRM] Pending trash action")
        for t in open_tasks[:5]:
            kind = str(t.get("kind", "task")).upper()
            lines.append(f"- [{kind}] #{t['id']} {t.get('intent')}: {str(t.get('original_request', ''))[:60]}")
        lines.append("")
    else:
        lines.append("Waiting on you: none\n")

    # Upcoming reminders
    rems = list_reminders(conn, chat_id, status="active", limit=5)
    if rems:
        lines.append("Upcoming reminders:")
        for r in rems:
            lines.append(f"- {_format_reminder_row(r)}")
        lines.append("")
    else:
        lines.append("Upcoming reminders: none\n")

    # Self-update branches
    try:
        br = subprocess.run(
            ["git", "branch", "--list", "self-update/*"],
            cwd=str(BASE_DIR),
            capture_output=True,
            text=True,
            timeout=5,
        )
        branches = [ln.strip().lstrip("* ").strip() for ln in br.stdout.splitlines() if ln.strip()]
        if branches:
            lines.append("Self-update branches:")
            for b in branches[-5:]:
                lines.append(f"- {b}")
            lines.append("")
    except Exception:
        pass

    # Recent log lines
    try:
        if LOG_PATH.exists():
            raw_lines = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
            tail = [ln for ln in raw_lines[-20:] if ln.strip()][-5:]
            if tail:
                lines.append("Recent activity:")
                for ln in tail:
                    lines.append(f"- {ln[:120]}")
    except Exception:
        pass

    footer = "Commands: /canceltask <id> | /reminders | /delreminder <id>"
    if is_owner:
        footer += " | /tgaccounts"
    lines.append("\n" + footer)
    return "\n".join(lines).strip()[:4000]


def _parse_ids(raw: str) -> list[int]:
    normalized = re.sub(r"#", "", (raw or "").lower())
    normalized = re.sub(r"\b(?:and|&)\b", ",", normalized)
    normalized = re.sub(r"\s*(?:-|\bto\b)\s*", "-", normalized)
    ids: set[int] = set()
    for part in re.split(r"[,;\s]+", normalized.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)-(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            for n in range(a, b + 1):
                if n > 0:
                    ids.add(n)
        elif re.fullmatch(r"\d+", part):
            n = int(part)
            if n > 0:
                ids.add(n)
    return sorted(ids)


def format_reminders_list(conn: sqlite3.Connection, chat_id: str) -> str:
    items = list_reminders(conn, chat_id, status="active", limit=30)
    if not items:
        return "No active reminders."
    lines = ["Active reminders:"]
    for r in items:
        lines.append(f"- {_format_reminder_row(r)}")
    lines.append("\nTo delete: /delreminder <id> (e.g. /delreminder 1 or /delreminder 1,3)")
    return "\n".join(lines)[:4000]


def _cancel_tasks_by_spec(conn: sqlite3.Connection, chat_id: str, spec: str) -> str:
    if spec.strip().lower() == "trash":
        if get_state(conn, "pending_trash"):
            set_state(conn, "pending_trash", "")
            return "Pending trash cancelled."
        return "No pending trash action."
    ids = _parse_ids(spec)
    if not ids:
        return "Specify task number(s), e.g. /canceltask 1 or /canceltask trash"
    cancelled: list[str] = []
    missing: list[str] = []
    for tid in ids:
        if cancel_pending_task(conn, chat_id, tid):
            cancelled.append(f"#{tid}")
        else:
            missing.append(f"#{tid}")
    parts = []
    if cancelled:
        parts.append(f"Cancelled task(s): {', '.join(cancelled)}")
    if missing:
        parts.append(f"Not found / not open: {', '.join(missing)}")
    return "\n".join(parts)


def _delete_reminders_by_spec(conn: sqlite3.Connection, chat_id: str, spec: str) -> str:
    ids = _parse_ids(spec)
    if not ids:
        return "Specify reminder number(s), e.g. /delreminder 1 or /delreminder 1-3"
    deleted: list[str] = []
    missing: list[str] = []
    for rid in ids:
        if cancel_reminder(conn, chat_id, rid):
            deleted.append(f"#{rid}")
        else:
            missing.append(f"#{rid}")
    parts = []
    if deleted:
        parts.append(f"Deleted reminder(s): {', '.join(deleted)}")
    if missing:
        parts.append(f"Not found / already cancelled: {', '.join(missing)}")
    return "\n".join(parts)


def format_tg_accounts_status(conn: sqlite3.Connection, primary_chat_id: str) -> str:
    """Format stored preferences and allowed Telegram accounts for the primary owner."""
    ensure_primary_tg_account(conn, primary_chat_id)
    settings = get_user_settings(conn, primary_chat_id)
    accounts = get_allowed_tg_accounts(conn, primary_chat_id)
    lines = [
        "Preferences & Telegram Access:",
        f"- Timezone: {settings.get('timezone', 'Asia/Manila')}",
        f"- Default reminder time: {int(settings.get('default_hour', 9)):02d}:{int(settings.get('default_minute', 0)):02d}",
        "",
        "Allowed Telegram accounts:",
    ]
    for acct in accounts:
        suffix = " (primary)" if acct == primary_chat_id else ""
        lines.append(f"- {acct}{suffix}")

    ignored = [
        i
        for i in _load_recent_ignored_tg(conn)
        if str(i.get("chat_id", "")) not in accounts
        and (not i.get("username") or str(i["username"]).lower() not in accounts)
    ]
    if ignored:
        lines.append("")
        lines.append("Recent unapproved Telegram account(s) that messaged the bot:")
        for item in ignored:
            cid = item.get("chat_id", "?")
            label_parts = [p for p in [item.get("name"), item.get("username")] if p]
            label = f" ({', '.join(label_parts)})" if label_parts else ""
            lines.append(f"- {cid}{label} -> /allowtg {cid}")

    lines.append("\nCommands: /allowtg <id or @username> | /removetg <id or @username>")
    return "\n".join(lines)[:4000]


def _handle_allow_tg_cmd(
    conn: sqlite3.Connection, primary_chat_id: str, spec: str, is_owner: bool
) -> str:
    if not is_owner:
        return "Only the primary Telegram owner account can manage allowed Telegram accounts."
    cleaned = (spec or "").strip()
    if not cleaned:
        lines = ["Specify a Telegram chat/user ID or @username, e.g. /allowtg 123456789 or /allowtg @alice"]
        ignored = _load_recent_ignored_tg(conn)
        if ignored:
            lines.append("\nRecent unapproved sender(s):")
            for item in ignored[:3]:
                cid = item.get("chat_id", "?")
                uname = item.get("username") or item.get("name") or ""
                lines.append(f"- {cid}" + (f" ({uname})" if uname else ""))
        return "\n".join(lines)
    try:
        normalized, accounts, added = add_allowed_tg_account(conn, primary_chat_id, cleaned)
    except ValueError as exc:
        return str(exc)
    _clear_ignored_tg(conn, normalized)
    if added:
        log.info("tg allowlist added account=%s owner=%s", normalized, primary_chat_id)
        header = f"Allowed Telegram account saved in preferences: {normalized}"
    else:
        header = f"Telegram account already allowed in preferences: {normalized}"
    return header + "\nAllowed accounts: " + ", ".join(accounts)


def _handle_remove_tg_cmd(
    conn: sqlite3.Connection, primary_chat_id: str, spec: str, is_owner: bool
) -> str:
    if not is_owner:
        return "Only the primary Telegram owner account can manage allowed Telegram accounts."
    cleaned = (spec or "").strip()
    if not cleaned:
        accounts = get_allowed_tg_accounts(conn, primary_chat_id)
        extras = [a for a in accounts if a != primary_chat_id]
        if not extras:
            return "No additional Telegram accounts are currently allowed."
        return "Specify which account to remove, e.g. /removetg " + extras[0]
    try:
        normalized, accounts, removed = remove_allowed_tg_account(conn, primary_chat_id, cleaned)
    except ValueError as exc:
        return str(exc)
    if removed:
        log.info("tg allowlist removed account=%s owner=%s", normalized, primary_chat_id)
        header = f"Removed Telegram account from preferences: {normalized}"
    else:
        header = f"Telegram account was not in preferences: {normalized}"
    return header + "\nAllowed accounts: " + ", ".join(accounts)


def send_chat_action(
    env: dict[str, str], action: str = "typing", chat_id: str | None = None
) -> None:
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    target_chat = (chat_id or env.get("TELEGRAM_CHAT_ID", "")).strip()
    if not token or not target_chat:
        return
    payload = json.dumps({"chat_id": int(target_chat), "action": action}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendChatAction",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
    except Exception:
        pass


def send_telegram(
    env: dict[str, str],
    text: str,
    chat_id: str | None = None,
    session_id: str | None = None,
) -> None:
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    target_chat = (chat_id or env.get("TELEGRAM_CHAT_ID", "")).strip()
    if not token or not target_chat:
        return
    payload = json.dumps(
        {"chat_id": int(target_chat), "text": text[:4000]}
    ).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
        log.info(
            "tg out session=%s chat=%s text=%r",
            session_id or "-",
            target_chat,
            _log_preview(text),
        )
    except Exception as exc:
        log.warning("tg send failed: %s", exc)


def format_triage_alerts(
    alerts: list[dict], conn: sqlite3.Connection | None = None
) -> str:
    lines = ["New priority email(s):"]
    saved_items: list[dict] = []
    for idx, item in enumerate(alerts, start=1):
        acct = str(item.get("account") or "").strip()
        acct_tag = f"[{acct}] " if acct else ""
        tag = str(item.get("category", "client")).upper()
        sender = str(item.get("from", "?"))[:60]
        subject = str(item.get("subject", "(no subject)"))[:80]
        suffix = " (draft ready)" if item.get("drafted") else ""
        lines.append(f"A{idx}. {acct_tag}[{tag}] {sender}: {subject}{suffix}")
        if item.get("id") and acct:
            saved_items.append(
                {
                    "n": idx,
                    "account": acct,
                    "id": str(item["id"]),
                    "from": str(item.get("from", "?")),
                    "subject": str(item.get("subject", "(no subject)")),
                }
            )
    if conn is not None and saved_items:
        save_last_alert_list(conn, saved_items)
    return "\n".join(lines)


def _format_reminder_row(r: dict) -> str:
    tz = get_tz(str(r.get("timezone") or "Asia/Manila"))
    due_local = parse_utc_iso(str(r["next_due_at"])).astimezone(tz)
    due_str = due_local.strftime("%Y-%m-%d %H:%M")
    rec = r.get("recurrence", "none")
    lead_part = ""
    if r.get("next_lead_at") and not r.get("lead_sent"):
        lead_local = parse_utc_iso(str(r["next_lead_at"])).astimezone(tz)
        lead_part = f", early heads-up: {lead_local.strftime('%Y-%m-%d %H:%M')}"
    return f"#{r['id']} {r['title']} (due {due_str}, repeat: {rec}{lead_part})"


def _execute_confirmation_task(
    conn: sqlite3.Connection, chat_id: str, task: dict
) -> str:
    intent = str(task.get("intent", ""))
    collected = task.get("collected") or {}
    task_id = int(task["id"])

    if intent == "delete_person":
        pid = int(collected.get("person_id") or 0)
        ok = delete_person(conn, chat_id, pid)
        resolve_pending_task(conn, chat_id, task_id)
        return (
            f"Deleted person #{pid} from memory."
            if ok
            else f"Person #{pid} was not found."
        )

    if intent == "delete_fact":
        fid = int(collected.get("fact_id") or 0)
        ok = delete_fact(conn, chat_id, fid)
        resolve_pending_task(conn, chat_id, task_id)
        return (
            f"Deleted fact #{fid} from memory."
            if ok
            else f"Fact #{fid} was not found."
        )

    resolve_pending_task(conn, chat_id, task_id)
    return f"Confirmed unknown task intent: {intent}."


def _stage_delete_confirmation(
    conn: sqlite3.Connection,
    chat_id: str,
    body: str,
    intent: str,
    collected: dict,
    summary: str,
) -> str:
    create_pending_task(
        conn,
        chat_id,
        kind="confirmation",
        original_request=body,
        intent=intent,
        collected=collected,
        missing=[],
        question_asked=summary,
    )
    return f"{summary}\nReply CONFIRM within 15 minutes to proceed, or CANCEL to abort."


def _handle_with_tools(
    env: dict[str, str],
    conn: sqlite3.Connection,
    body: str,
    chat_id: str,
    media_parts: list[dict] | None = None,
    session_id: str | None = None,
) -> str:
    primary_chat_id = env.get("TELEGRAM_CHAT_ID", "").strip()
    is_owner = chat_id == primary_chat_id
    last_ctx = get_state(conn, _last_context_key(primary_chat_id, chat_id))
    gmail_accounts = [a for a, _ in get_gmail_accounts(env)]
    labels = get_cached_labels(env, conn)
    settings = get_user_settings(conn, chat_id)
    tz_name = str(settings.get("timezone") or "Asia/Manila")
    now_local = datetime.datetime.now(get_tz(tz_name)).strftime("%Y-%m-%d %H:%M %A")
    open_tasks = get_open_tasks(conn, chat_id)
    open_tasks_text = format_open_tasks_for_prompt(open_tasks)
    history_parts: list[str] = []
    send_chat_action(env, "typing", chat_id=chat_id)
    sent_status: set[str] = set()

    def _progress(msg_text: str) -> None:
        _set_active_task(msg_text)
        if msg_text not in sent_status:
            sent_status.add(msg_text)
            send_telegram(env, msg_text, chat_id=chat_id, session_id=session_id)
        send_chat_action(env, "typing", chat_id=chat_id)

    for step in range(4):
        plan = plan_tool_call(
            env,
            body,
            labels=labels,
            last_context=last_ctx,
            tool_history="\n\n".join(history_parts),
            now_local=now_local,
            timezone_name=tz_name,
            open_tasks_text=open_tasks_text,
            gmail_accounts=gmail_accounts,
            media_parts=media_parts if step == 0 else None,
        )
        tool = str(plan.get("tool", "answer")).strip()
        log.info("tg cmd session=%s chat=%s step=%s tool=%s", session_id or "-", chat_id, step + 1, tool)

        if tool == "answer":
            return strip_markdown(str(plan.get("text") or "Done."))

        # --- Ops & Gmail tools ---
        if tool == "check_endpoints":
            alerts = check_endpoints_sync(env, conn)
            return "All endpoints OK." if not alerts else "Alerts:\n" + "\n".join(alerts)

        if tool == "preview_trash":
            q = str(plan.get("query") or "").strip()
            if not q:
                return "Refused to trash: empty search query."
            limit = int(plan.get("limit") or 20)
            acct = str(plan.get("account") or "").strip() or None
            return preview_trash_sync(
                env, conn, q, limit=min(max(limit, 1), 20), account=acct
            )

        if tool == "preview_trash_numbers":
            selection = str(plan.get("selection") or "").strip()
            if not selection:
                return "Specify which email numbers to trash (e.g. 'trash 3 and 5-9')."
            return preview_trash_by_numbers_sync(env, conn, selection)

        if tool == "run_triage":
            _progress("Running email triage...")
            acct = str(plan.get("account") or "").strip() or None
            if acct and acct.lower() != "all":
                stats = run_triage(env, conn, call_llm, limit=5, account=acct)
            else:
                stats = run_triage_all(env, conn, call_llm, limit=5)
            summary = (
                f"Triage complete: seen={stats['seen']}, "
                f"drafts={stats['drafts']}, categories={stats['by_cat']}"
            )
            if stats.get("alerts"):
                summary += "\n\n" + format_triage_alerts(stats["alerts"], conn=conn)
            return summary

        if tool == "summarize_unread":
            _progress("Summarizing unread emails...")
            acct = str(plan.get("account") or "").strip() or None
            return summarize_unread_sync(env, limit=10, account=acct, conn=conn)

        if tool == "list_labels":
            acct = str(plan.get("account") or "").strip() or None
            labels = get_cached_labels(env, conn, force=True, account=acct)
            if not labels:
                return "No Gmail labels found (or failed to fetch)."
            hdr = f"Gmail labels [{acct}]:\n" if acct else "Gmail labels:\n"
            return hdr + "\n".join(f"- {name}" for name in labels)

        if tool == "search_mail":
            q = str(plan.get("query") or body).strip()
            limit = int(plan.get("limit") or 8)
            acct = str(plan.get("account") or "").strip() or None
            try:
                res = search_messages_raw(
                    env, q, limit=min(max(limit, 1), 10), account=acct, conn=conn
                )
            except Exception as exc:
                res = f"Search failed: {exc}"
            history_parts.append(
                f"Tool search_mail(query={q!r}, account={acct!r}) result:\n{res}"
            )
            continue

        if tool == "read_email":
            mid = str(plan.get("message_id") or "").strip()
            acct = str(plan.get("account") or "").strip() or None
            num = plan.get("number")
            if num is not None and not mid:
                try:
                    raw_num = str(num).strip().lower()
                    if raw_num.startswith("a"):
                        target_n = int(raw_num[1:])
                        source_list = get_last_alert_list(conn)
                    else:
                        target_n = int(raw_num)
                        source_list = get_last_email_list(conn)
                    for item in source_list:
                        if int(item.get("n", 0)) == target_n:
                            mid = str(item["id"])
                            acct = str(item["account"])
                            break
                except Exception:
                    pass
            if not mid:
                history_parts.append("Tool read_email failed: missing message_id or valid number.")
                continue
            try:
                res = read_email_raw(env, mid, account=acct)
            except Exception as exc:
                res = f"read_email failed: {exc}"
            history_parts.append(
                f"Tool read_email(message_id={mid!r}, account={acct!r}) result:\n{res}"
            )
            continue

        # --- Memory tools ---
        if tool == "lookup_person":
            q = str(plan.get("query") or "").strip()
            matches = lookup_person(conn, chat_id, q) if q else []
            history_parts.append(
                f"Tool lookup_person(query={q!r}) result:\n{json.dumps(matches, ensure_ascii=False)}"
            )
            continue

        if tool == "upsert_person":
            name = str(plan.get("name") or "").strip()
            if not name:
                history_parts.append("Tool upsert_person failed: missing name.")
                continue
            try:
                aliases = plan.get("aliases")
                if aliases is not None and not isinstance(aliases, list):
                    aliases = None
                person = upsert_person(
                    conn,
                    chat_id,
                    name=name,
                    relationship=plan.get("relationship"),
                    birthday=plan.get("birthday"),
                    email=plan.get("email"),
                    notes=plan.get("notes"),
                    aliases=aliases,
                )
                history_parts.append(
                    f"Tool upsert_person result:\n{json.dumps(person, ensure_ascii=False)}"
                )
            except Exception as exc:
                history_parts.append(f"Tool upsert_person failed: {exc}")
            continue

        if tool == "list_people":
            people = list_people(conn, chat_id)
            history_parts.append(
                f"Tool list_people result:\n{json.dumps(people, ensure_ascii=False)}"
            )
            continue

        if tool == "search_facts":
            q = str(plan.get("query") or "").strip()
            facts = search_facts(conn, chat_id, q)
            history_parts.append(
                f"Tool search_facts(query={q!r}) result:\n{json.dumps(facts, ensure_ascii=False)}"
            )
            continue

        if tool == "save_fact":
            subject = str(plan.get("subject") or "").strip()
            content = str(plan.get("content") or "").strip()
            category = str(plan.get("category") or "general").strip()
            if not subject or not content:
                history_parts.append("Tool save_fact failed: subject and content required.")
                continue
            fact = save_fact(conn, chat_id, category, subject, content, source_msg=body)
            history_parts.append(
                f"Tool save_fact result:\n{json.dumps(fact, ensure_ascii=False)}"
            )
            continue

        if tool == "delete_person":
            pid = int(plan.get("person_id") or 0)
            if not pid:
                return "Refused to delete person: missing person_id."
            return _stage_delete_confirmation(
                conn,
                chat_id,
                body,
                intent="delete_person",
                collected={"person_id": pid},
                summary=f"Ready to delete person #{pid} from memory.",
            )

        if tool == "delete_fact":
            fid = int(plan.get("fact_id") or 0)
            if not fid:
                return "Refused to delete fact: missing fact_id."
            return _stage_delete_confirmation(
                conn,
                chat_id,
                body,
                intent="delete_fact",
                collected={"fact_id": fid},
                summary=f"Ready to delete fact #{fid} from memory.",
            )

        # --- Preferences & Telegram access tools ---
        if tool == "get_preferences":
            prefs = get_user_settings(conn, chat_id)
            out: dict = {
                "timezone": prefs.get("timezone"),
                "default_hour": prefs.get("default_hour"),
                "default_minute": prefs.get("default_minute"),
            }
            if is_owner:
                ensure_primary_tg_account(conn, primary_chat_id)
                out["primary_tg_chat_id"] = primary_chat_id
                out["allowed_tg_accounts"] = get_allowed_tg_accounts(conn, primary_chat_id)
                out["recent_ignored_tg"] = _load_recent_ignored_tg(conn)
            history_parts.append(
                f"Tool get_preferences result:\n{json.dumps(out, ensure_ascii=False)}"
            )
            continue

        if tool == "update_preferences":
            try:
                updated = set_user_settings(
                    conn,
                    chat_id,
                    timezone=plan.get("timezone"),
                    default_hour=int(plan["default_hour"]) if plan.get("default_hour") is not None else None,
                    default_minute=int(plan["default_minute"]) if plan.get("default_minute") is not None else None,
                )
                settings = updated
                tz_name = str(settings.get("timezone") or "Asia/Manila")
                history_parts.append(
                    f"Tool update_preferences result:\n{json.dumps(updated, ensure_ascii=False)}"
                )
            except Exception as exc:
                history_parts.append(f"Tool update_preferences failed: {exc}")
            continue

        if tool == "allow_tg_account":
            acct = str(plan.get("account") or "").strip()
            history_parts.append(
                "Tool allow_tg_account result:\n"
                + _handle_allow_tg_cmd(conn, primary_chat_id, acct, is_owner)
            )
            continue

        if tool == "remove_tg_account":
            acct = str(plan.get("account") or "").strip()
            history_parts.append(
                "Tool remove_tg_account result:\n"
                + _handle_remove_tg_cmd(conn, primary_chat_id, acct, is_owner)
            )
            continue

        # --- Pending task (clarification) tools ---
        if tool == "create_pending_task":
            try:
                task = create_pending_task(
                    conn,
                    chat_id,
                    kind=str(plan.get("kind") or "clarification"),
                    original_request=str(plan.get("original_request") or body),
                    intent=str(plan.get("intent") or "general"),
                    collected=plan.get("collected") if isinstance(plan.get("collected"), dict) else {},
                    missing=plan.get("missing") if isinstance(plan.get("missing"), list) else [],
                    question_asked=plan.get("question_asked"),
                )
                open_tasks = get_open_tasks(conn, chat_id)
                open_tasks_text = format_open_tasks_for_prompt(open_tasks)
                history_parts.append(
                    f"Tool create_pending_task result:\n{json.dumps(task, ensure_ascii=False)}"
                )
            except Exception as exc:
                history_parts.append(f"Tool create_pending_task failed: {exc}")
            continue

        if tool == "update_pending_task":
            tid = int(plan.get("task_id") or 0)
            updated = update_pending_task(
                conn,
                chat_id,
                tid,
                collected_patch=plan.get("collected_patch") if isinstance(plan.get("collected_patch"), dict) else None,
                remaining_missing=plan.get("remaining_missing") if isinstance(plan.get("remaining_missing"), list) else None,
                question_asked=plan.get("question_asked"),
            )
            open_tasks = get_open_tasks(conn, chat_id)
            open_tasks_text = format_open_tasks_for_prompt(open_tasks)
            history_parts.append(
                f"Tool update_pending_task result:\n{json.dumps(updated, ensure_ascii=False)}"
            )
            continue

        if tool == "resolve_pending_task":
            tid = int(plan.get("task_id") or 0)
            ok = resolve_pending_task(conn, chat_id, tid)
            open_tasks = get_open_tasks(conn, chat_id)
            open_tasks_text = format_open_tasks_for_prompt(open_tasks)
            history_parts.append(f"Tool resolve_pending_task(task_id={tid}) ok={ok}")
            continue

        if tool == "cancel_pending_task":
            tid = int(plan.get("task_id") or 0)
            ok = cancel_pending_task(conn, chat_id, tid)
            open_tasks = get_open_tasks(conn, chat_id)
            open_tasks_text = format_open_tasks_for_prompt(open_tasks)
            history_parts.append(f"Tool cancel_pending_task(task_id={tid}) ok={ok}")
            continue

        # --- Reminder tools ---
        if tool == "create_reminder":
            title = str(plan.get("title") or "").strip()
            if not title:
                history_parts.append("Tool create_reminder failed: missing title.")
                continue
            try:
                rem = create_reminder(
                    conn,
                    chat_id,
                    title=title,
                    due_at_iso=plan.get("due_at_iso"),
                    month=int(plan["month"]) if plan.get("month") is not None else None,
                    day=int(plan["day"]) if plan.get("day") is not None else None,
                    year=int(plan["year"]) if plan.get("year") is not None else None,
                    hour=int(plan["hour"]) if plan.get("hour") is not None else int(settings.get("default_hour", 9)),
                    minute=int(plan["minute"]) if plan.get("minute") is not None else int(settings.get("default_minute", 0)),
                    tz_name=tz_name,
                    recurrence=str(plan.get("recurrence") or "none"),
                    lead_days=int(plan.get("lead_days") or 0),
                    person_id=int(plan["person_id"]) if plan.get("person_id") is not None else None,
                    details=plan.get("details"),
                )
                formatted = _format_reminder_row(rem)
                history_parts.append(f"Tool create_reminder result:\n{formatted}\n{json.dumps(rem, ensure_ascii=False)}")
            except Exception as exc:
                history_parts.append(f"Tool create_reminder failed: {exc}")
            continue

        if tool == "list_reminders":
            items = list_reminders(conn, chat_id)
            if not items:
                history_parts.append("Tool list_reminders result: No active reminders.")
            else:
                lines = [_format_reminder_row(r) for r in items]
                history_parts.append("Tool list_reminders result:\n" + "\n".join(lines))
            continue

        if tool == "cancel_reminder":
            rid = int(plan.get("reminder_id") or 0)
            ok = cancel_reminder(conn, chat_id, rid)
            history_parts.append(f"Tool cancel_reminder(reminder_id={rid}) ok={ok}")
            continue

        # --- Local research (Google Places) ---
        if tool == "search_places":
            _progress("Searching Google Places...")
            q = str(plan.get("query") or body).strip()
            limit = min(max(int(plan.get("limit") or 20), 1), 60)
            try:
                raw_places = search_places_raw(env, q, limit=limit)
                records = places_to_records(raw_places)
                set_state(
                    conn,
                    "last_places_list",
                    json.dumps({"query": q, "records": records}, ensure_ascii=False),
                )
                res = format_places_plain(raw_places, query=q)
            except Exception as exc:
                res = f"search_places failed: {exc}"
            history_parts.append(f"Tool search_places(query={q!r}, limit={limit}) result:\n{res}")
            continue

        # --- Google Drive ---
        if tool == "save_to_drive":
            title = str(plan.get("title") or "AI Agent Note").strip()
            content = str(plan.get("content") or "").strip()
            fmt = str(plan.get("format") or "doc").strip()
            source = str(plan.get("source") or "").strip().lower()
            row_count_note = ""
            if source == "last_places":
                raw_saved = get_state(conn, "last_places_list")
                records: list[dict] = []
                if raw_saved:
                    try:
                        records = list((json.loads(raw_saved) or {}).get("records") or [])
                    except Exception:
                        records = []
                if not records:
                    history_parts.append(
                        "Tool save_to_drive failed: no saved last_places results yet. Call search_places first."
                    )
                    continue
                if fmt.lower() in ("sheet", "google sheet", "spreadsheet", "csv", "gsheet") or not fmt:
                    fmt = "sheet"
                    content = records_to_csv(records)
                else:
                    content = "\n".join(
                        f"{i}. {r.get('name', '')} | {r.get('address', '')} | {r.get('phone', '')} | {r.get('website', '')} | {r.get('maps_url', '')}"
                        for i, r in enumerate(records, start=1)
                    )
                row_count_note = f", {len(records)} row(s)"
            if not content:
                history_parts.append("Tool save_to_drive failed: content is empty.")
                continue
            _progress(f"Saving '{title[:40]}' to Google Drive...")
            try:
                res = save_to_drive(env, title=title, content=content, fmt=fmt)
                log.info("drive saved name=%r fmt=%s source=%s", res.get("name"), res.get("format"), source or "inline")
                return (
                    f"Saved to Google Drive ({res['format']} in '{res['folder']}'{row_count_note}):\n"
                    f"{res['name']}\n"
                    f"{res['url']}"
                )
            except Exception as exc:
                log.warning("drive save failed: %s", exc)
                return f"Could not save to Google Drive: {exc}"

        if tool == "list_drive_files":
            _progress("Searching Google Drive...")
            q = str(plan.get("query") or "").strip()
            limit = int(plan.get("limit") or 10)
            try:
                files = list_drive_files(env, query=q, limit=limit)
                if not files:
                    history_parts.append("Tool list_drive_files result: No matching files found.")
                else:
                    lines = [
                        f"- id={f['id']} | {f['name']} (modified {str(f.get('modifiedTime', ''))[:10]}) | {f.get('webViewLink', '')}"
                        for f in files
                    ]
                    history_parts.append("Tool list_drive_files result:\n" + "\n".join(lines))
            except Exception as exc:
                history_parts.append(f"Tool list_drive_files failed: {exc}")
            continue

        if tool == "read_drive_file":
            fid = str(plan.get("file_id") or "").strip()
            _progress("Reading Drive file...")
            try:
                res = read_drive_file(env, fid)
                history_parts.append(f"Tool read_drive_file({fid!r}) result:\n{res}")
            except Exception as exc:
                history_parts.append(f"Tool read_drive_file({fid!r}) failed: {exc}")
            continue

        # --- Self-update (branch mode + pull updates) ---
        if tool == "list_source_files":
            _progress("Inspecting codebase...")
            files = list_source_files()
            history_parts.append(
                "Tool list_source_files result:\n" + "\n".join(f"- {f}" for f in files)
            )
            continue

        if tool == "read_source_file":
            rel = str(plan.get("path") or "").strip()
            _progress(f"Reading {rel}...")
            try:
                content = read_source_file(rel)
                history_parts.append(f"Tool read_source_file({rel!r}) result:\n{content}")
            except Exception as exc:
                history_parts.append(f"Tool read_source_file({rel!r}) failed: {exc}")
            continue

        if tool == "propose_code_update":
            rel = str(plan.get("path") or "").strip()
            _progress(f"Testing & pushing update branch for {rel}...")
            target = str(plan.get("target") or "")
            replacement = str(plan.get("replacement") or "")
            summary = str(plan.get("summary") or f"Update {rel}").strip()
            try:
                res = propose_branch_update(rel, target, replacement, summary)
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            if res.get("ok"):
                lines = [
                    f"Proposed update pushed for review (live main untouched):",
                    f"Branch: {res['branch']}",
                    f"Commit: {res['commit']}",
                    f"Checks: {res['verify']}",
                ]
                if res.get("compare_url"):
                    lines.append(f"Review/PR: {res['compare_url']}")
                if res.get("diff_preview"):
                    lines.append("Diff:\n" + res["diff_preview"][:1200])
                return "\n".join(lines)
            history_parts.append(f"Tool propose_code_update failed: {res.get('error')}")
            continue

        if tool == "pull_updates":
            _progress("Pulling updates & running tests...")
            try:
                res = pull_and_verify_main()
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            if res.get("ok"):
                return str(res.get("message") or "Done.")
            return f"Pull failed: {res.get('error')}"

        return strip_markdown(str(plan.get("text") or f"Unknown action: {tool}"))

    if history_parts:
        final_plan = plan_tool_call(
            env,
            body + "\n\n(Now provide your final plain-text answer using the tool results above.)",
            labels=labels,
            last_context=last_ctx,
            tool_history="\n\n".join(history_parts),
            now_local=now_local,
            timezone_name=tz_name,
            open_tasks_text=open_tasks_text,
            gmail_accounts=gmail_accounts,
            media_parts=media_parts if step == 0 else None,
        )
        if final_plan.get("tool") == "answer" and final_plan.get("text"):
            return strip_markdown(str(final_plan["text"]))
        return strip_markdown("\n\n".join(history_parts))
    return "Could not complete request."


def poll_telegram_commands_sync(
    env: dict[str, str], conn: sqlite3.Connection
) -> None:
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    primary_chat = env.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not primary_chat:
        return

    ensure_primary_tg_account(conn, primary_chat)

    offset = int(get_state(conn, "tg_offset", "0") or "0")
    url = f"https://api.telegram.org/bot{token}/getUpdates?timeout=0"
    if offset:
        url += f"&offset={offset}"

    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        log.warning("tg poll failed: %s", exc)
        return

    if not data.get("ok"):
        return

    for upd in data.get("result", []):
        upd_id = int(upd["update_id"])
        offset = max(offset, upd_id + 1)

        msg = upd.get("message") or {}
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        chat_id = str(chat.get("id", "")).strip()
        chat_type = str(chat.get("type", "")).strip().lower()
        from_username = str(sender.get("username") or chat.get("username") or "").strip()
        sender_name = (
            " ".join(
                p
                for p in [
                    str(sender.get("first_name") or "").strip(),
                    str(sender.get("last_name") or "").strip(),
                ]
                if p
            )
            or str(chat.get("title") or "").strip()
        )
        sender_tag = f"@{from_username.lower()}" if from_username else "-"

        if not is_tg_sender_allowed(
            conn,
            primary_chat,
            chat_id,
            chat_type=chat_type,
            username=from_username,
        ):
            if chat_id:
                _record_ignored_tg(conn, chat_id, from_username, sender_name)
                raw_preview = (
                    msg.get("text")
                    or msg.get("caption")
                    or (
                        "[photo]"
                        if msg.get("photo")
                        else "[voice]"
                        if (msg.get("voice") or msg.get("audio"))
                        else "[message]"
                    )
                )
                log.info(
                    "tg ignored chat=%s user=%s name=%r text=%r",
                    chat_id,
                    sender_tag,
                    sender_name or "-",
                    _log_preview(raw_preview),
                )
            continue

        is_owner = chat_id == primary_chat
        role = "owner" if is_owner else "allowed"

        body = (msg.get("text") or "").strip()
        media_parts: list[dict] = []
        is_voice = False
        if msg.get("photo") or msg.get("voice") or msg.get("audio"):
            session_id = _get_or_start_chat_session(chat_id, sender_tag, role)
            try:
                body, media_parts, is_voice = extract_telegram_media(env, msg)
                log.info(
                    "tg media session=%s chat=%s voice=%s parts=%s",
                    session_id,
                    chat_id,
                    is_voice,
                    len(media_parts),
                )
            except Exception as exc:
                log.warning("tg media download failed: %s", exc)
                send_telegram(
                    env,
                    f"Could not read that attachment: {exc}",
                    chat_id=chat_id,
                    session_id=session_id,
                )
                continue
            if not body:
                continue
        else:
            if not body:
                continue
            session_id = _get_or_start_chat_session(chat_id, sender_tag, role)

        log.info(
            "tg in session=%s chat=%s user=%s role=%s upd=%s text=%r",
            session_id,
            chat_id,
            sender_tag,
            role,
            upd_id,
            _log_preview(body),
        )
        lower = body.lower()

        if lower in ("status", "/status"):
            log.info("tg cmd session=%s chat=%s action=status", session_id, chat_id)
            alerts = check_endpoints_sync(env, conn)
            reply = "All endpoints OK." if not alerts else "Alerts:\n" + "\n".join(alerts)
            send_telegram(env, reply, chat_id=chat_id, session_id=session_id)
            continue

        if lower in ("tasks", "/tasks", "activity", "/activity"):
            log.info("tg cmd session=%s chat=%s action=tasks", session_id, chat_id)
            send_telegram(
                env,
                format_tasks_status(conn, chat_id, is_owner=is_owner),
                chat_id=chat_id,
                session_id=session_id,
            )
            continue

        if lower in ("reminders", "/reminders"):
            log.info("tg cmd session=%s chat=%s action=reminders", session_id, chat_id)
            send_telegram(
                env,
                format_reminders_list(conn, chat_id),
                chat_id=chat_id,
                session_id=session_id,
            )
            continue

        if lower in (
            "tgaccounts",
            "/tgaccounts",
            "allowedtg",
            "/allowedtg",
            "prefs",
            "/prefs",
            "preferences",
            "/preferences",
        ):
            log.info("tg cmd session=%s chat=%s action=tg_accounts", session_id, chat_id)
            reply = (
                format_tg_accounts_status(conn, primary_chat)
                if is_owner
                else "Only the primary Telegram owner account can view allowed Telegram accounts."
            )
            send_telegram(env, reply, chat_id=chat_id, session_id=session_id)
            continue

        m_allow = re.fullmatch(
            r"(?:/(?:allowtg|allow_tg|allow\s+tg)(?:\s+(.*))?|(?:allowtg|allow_tg)(?:\s+(.*))?|allow\s+tg(?:\s+(\S+))?)",
            body,
            flags=re.IGNORECASE,
        )
        if m_allow:
            spec = (m_allow.group(1) or m_allow.group(2) or m_allow.group(3) or "").strip()
            log.info("tg cmd session=%s chat=%s action=allow_tg spec=%r", session_id, chat_id, spec)
            send_telegram(
                env,
                _handle_allow_tg_cmd(conn, primary_chat, spec, is_owner),
                chat_id=chat_id,
                session_id=session_id,
            )
            continue

        m_remove = re.fullmatch(
            r"(?:/(?:removetg|revoketg|disallowtg|deltg|remove_tg|revoke_tg|remove\s+tg|revoke\s+tg|disallow\s+tg|delete\s+tg)(?:\s+(.*))?|(?:removetg|revoketg|disallowtg|deltg|remove_tg|revoke_tg)(?:\s+(.*))?|(?:remove|revoke|disallow|delete)\s+tg(?:\s+(\S+))?)",
            body,
            flags=re.IGNORECASE,
        )
        if m_remove:
            spec = (m_remove.group(1) or m_remove.group(2) or m_remove.group(3) or "").strip()
            log.info("tg cmd session=%s chat=%s action=remove_tg spec=%r", session_id, chat_id, spec)
            send_telegram(
                env,
                _handle_remove_tg_cmd(conn, primary_chat, spec, is_owner),
                chat_id=chat_id,
                session_id=session_id,
            )
            continue

        m_ct = re.fullmatch(r"/?(?:canceltask|deltask|cancel task|delete task)\s+(.+)", lower)
        if m_ct:
            log.info("tg cmd session=%s chat=%s action=cancel_task spec=%r", session_id, chat_id, m_ct.group(1))
            send_telegram(
                env,
                _cancel_tasks_by_spec(conn, chat_id, m_ct.group(1)),
                chat_id=chat_id,
                session_id=session_id,
            )
            continue

        m_dr = re.fullmatch(
            r"/?(?:delreminder|cancelreminder|delete reminder|cancel reminder|remove reminder)\s+(.+)",
            lower,
        )
        if m_dr:
            log.info("tg cmd session=%s chat=%s action=del_reminder spec=%r", session_id, chat_id, m_dr.group(1))
            send_telegram(
                env,
                _delete_reminders_by_spec(conn, chat_id, m_dr.group(1)),
                chat_id=chat_id,
                session_id=session_id,
            )
            continue

        if is_owner and lower in ("confirm", "/confirm", "yes") and get_state(conn, "pending_trash"):
            log.info("tg cmd session=%s chat=%s action=confirm_trash", session_id, chat_id)
            send_telegram(
                env,
                execute_pending_trash_sync(env, conn),
                chat_id=chat_id,
                session_id=session_id,
            )
            continue

        if is_owner and lower in ("cancel", "/cancel", "no") and get_state(conn, "pending_trash"):
            log.info("tg cmd session=%s chat=%s action=cancel_trash", session_id, chat_id)
            set_state(conn, "pending_trash", "")
            send_telegram(env, "Pending trash cancelled.", chat_id=chat_id, session_id=session_id)
            continue

        if lower in ("confirm", "/confirm", "yes"):
            conf_tasks = [
                t for t in get_open_tasks(conn, chat_id) if t.get("kind") == "confirmation"
            ]
            if conf_tasks:
                log.info("tg cmd session=%s chat=%s action=confirm_task id=%s", session_id, chat_id, conf_tasks[-1]["id"])
                send_telegram(
                    env,
                    _execute_confirmation_task(conn, chat_id, conf_tasks[-1]),
                    chat_id=chat_id,
                    session_id=session_id,
                )
                continue

        if lower in ("cancel", "/cancel", "no"):
            conf_tasks = [
                t for t in get_open_tasks(conn, chat_id) if t.get("kind") == "confirmation"
            ]
            if conf_tasks:
                log.info("tg cmd session=%s chat=%s action=cancel_task id=%s", session_id, chat_id, conf_tasks[-1]["id"])
                cancel_pending_task(conn, chat_id, int(conf_tasks[-1]["id"]))
                send_telegram(env, "Pending action cancelled.", chat_id=chat_id, session_id=session_id)
                continue

        _set_active_task(f"Handling: {body[:50]}")
        try:
            reply = _handle_with_tools(
                env, conn, body, chat_id, media_parts=media_parts, session_id=session_id
            )
        finally:
            _set_active_task("")
        if is_voice:
            try:
                spoken = summarize_for_voice(env, reply)
                ogg = synthesize_speech_ogg(env, spoken)
                send_telegram_voice(env, ogg, chat_id=chat_id, session_id=session_id)
            except Exception as exc:
                log.warning("voice reply failed: %s", exc)
        send_telegram(env, reply, chat_id=chat_id, session_id=session_id)
        set_state(
            conn,
            _last_context_key(primary_chat, chat_id),
            f"User: {body}\nBot: {reply[:3500]}",
        )

    if offset:
        set_state(conn, "tg_offset", str(offset))
