import base64
import html
import json
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from config import BASE_DIR, TOKEN_DEFAULT_PATH, log
from db import get_state, set_state
from llm import PLAIN_TEXT_RULES, call_llm, strip_markdown

GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
TOKEN_URL = "https://oauth2.googleapis.com/token"
_LOCKS_GUARD = threading.Lock()
_TOKEN_LOCKS: dict[str, threading.Lock] = {}
LABELS_CACHE_KEY = "gmail_labels_cache"
LABELS_CACHE_TTL_SEC = 600
LAST_EMAIL_LIST_KEY = "last_email_list"
LAST_ALERT_LIST_KEY = "last_alert_list"


def save_last_email_list(conn: sqlite3.Connection, items: list[dict]) -> None:
    set_state(conn, LAST_EMAIL_LIST_KEY, json.dumps(items, ensure_ascii=False))


def get_last_email_list(conn: sqlite3.Connection) -> list[dict]:
    raw = get_state(conn, LAST_EMAIL_LIST_KEY)
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def save_last_alert_list(conn: sqlite3.Connection, items: list[dict]) -> None:
    set_state(conn, LAST_ALERT_LIST_KEY, json.dumps(items, ensure_ascii=False))


def get_last_alert_list(conn: sqlite3.Connection) -> list[dict]:
    raw = get_state(conn, LAST_ALERT_LIST_KEY)
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def parse_selection_indices(spec: str, max_n: int) -> list[int]:
    if max_n <= 0 or not spec:
        return []
    normalized = spec.lower()
    normalized = re.sub(r"#", "", normalized)
    normalized = re.sub(r"\b(?:and|&)\b", ",", normalized)
    normalized = re.sub(r"\s*(?:-|\bto\b)\s*", "-", normalized)
    picked: set[int] = set()
    for part in re.split(r"[,;\s]+", normalized.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)-(\d+)", part)
        if m:
            start, end = int(m.group(1)), int(m.group(2))
            if start > end:
                start, end = end, start
            for n in range(start, end + 1):
                if 1 <= n <= max_n:
                    picked.add(n)
        elif re.fullmatch(r"\d+", part):
            n = int(part)
            if 1 <= n <= max_n:
                picked.add(n)
    return sorted(picked)


def _get_lock(token_path: Path) -> threading.Lock:
    key = str(token_path.resolve())
    with _LOCKS_GUARD:
        lock = _TOKEN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _TOKEN_LOCKS[key] = lock
        return lock


def _token_path(env: dict[str, str]) -> Path:
    configured = env.get("GMAIL_TOKEN_JSON", "").strip()
    if not configured:
        return TOKEN_DEFAULT_PATH
    p = Path(configured)
    return p if p.is_absolute() else (BASE_DIR / p)


def get_gmail_accounts(env: dict[str, str]) -> list[tuple[str, Path]]:
    raw = env.get("GMAIL_ACCOUNTS", "").strip()
    if not raw:
        return [("default", _token_path(env))]
    accounts: list[tuple[str, Path]] = []
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        if ":" in item:
            alias, rel = item.split(":", 1)
            alias = alias.strip().lower()
            p = Path(rel.strip())
            path = p if p.is_absolute() else (BASE_DIR / p)
        else:
            p = Path(item)
            path = p if p.is_absolute() else (BASE_DIR / p)
            alias = path.stem.lower()
        if alias:
            accounts.append((alias, path))
    return accounts or [("default", _token_path(env))]


def resolve_account(
    env: dict[str, str], account: str | None = None
) -> tuple[str, Path]:
    accounts = get_gmail_accounts(env)
    if account:
        target = account.strip().lower()
        for alias, path in accounts:
            if alias == target:
                return alias, path
    return accounts[0]


def get_access_token(
    env: dict[str, str],
    account: str | None = None,
    token_path: Path | None = None,
) -> str:
    if token_path is None:
        _, token_path = resolve_account(env, account)
    lock = _get_lock(token_path)
    with lock:
        tok = json.loads(token_path.read_text(encoding="utf-8"))
        now = int(time.time())
        if tok.get("access_token") and now < int(tok.get("expires_at", 0)) - 60:
            return tok["access_token"]

        client_id = tok.get("client_id") or env.get("GOOGLE_CLIENT_ID", "")
        client_secret = tok.get("client_secret") or env.get("GOOGLE_CLIENT_SECRET", "")
        refresh_token = tok.get("refresh_token", "")
        if not (refresh_token and client_id and client_secret):
            fallback = tok.get("access_token") or tok.get("token", "")
            if fallback:
                return fallback
            raise RuntimeError(f"No usable access_token or refresh_token in {token_path.name}")

        body = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            tok.get("token_uri", TOKEN_URL),
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            ref = json.loads(resp.read().decode("utf-8"))
        tok["access_token"] = ref["access_token"]
        tok["expires_at"] = now + int(ref.get("expires_in", 3600))
        token_path.write_text(json.dumps(tok, indent=2), encoding="utf-8")
        return tok["access_token"]


def gmail_req(
    method: str, path: str, token: str, payload: dict | None = None
) -> dict:
    raw = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"{GMAIL_BASE}{path}",
        data=raw,
        method=method,
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        text = resp.read().decode("utf-8")
        return json.loads(text) if text else {}


def extract_body_text(payload: dict) -> str:
    def walk(part: dict) -> list[str]:
        mime = part.get("mimeType", "")
        body = (part.get("body") or {}).get("data")
        out: list[str] = []

        if body and mime in ("text/plain", "text/html"):
            decoded = base64.urlsafe_b64decode(
                body + "=" * (-len(body) % 4)
            ).decode("utf-8", errors="replace")
            if mime == "text/html":
                decoded = re.sub(r"<[^>]+>", " ", decoded)
                decoded = html.unescape(decoded)
            out.append(re.sub(r"\s+", " ", decoded).strip())

        for sub in part.get("parts") or []:
            out.extend(walk(sub))
        return out

    parts = walk(payload or {})
    return "\n".join(p for p in parts if p)


def ensure_label(token: str, name: str, cache: dict[str, str]) -> str:
    if name in cache:
        return cache[name]
    for lbl in gmail_req("GET", "/labels", token).get("labels", []):
        if lbl.get("name") == name:
            cache[name] = lbl["id"]
            return lbl["id"]
    created = gmail_req(
        "POST",
        "/labels",
        token,
        {"name": name, "labelListVisibility": "labelShow"},
    )
    cache[name] = created["id"]
    return created["id"]


def list_labels_live(env: dict[str, str], account: str | None = None) -> list[str]:
    token = get_access_token(env, account=account)
    labels = gmail_req("GET", "/labels", token).get("labels", [])
    names = sorted(
        {
            str(lbl.get("name", "")).strip()
            for lbl in labels
            if lbl.get("name")
            and (
                lbl.get("type") == "user"
                or str(lbl.get("name")).startswith("CATEGORY_")
                or lbl.get("name") in {"INBOX", "UNREAD", "STARRED", "IMPORTANT", "SENT", "DRAFT", "TRASH", "SPAM"}
            )
        }
    )
    return names


def get_cached_labels(
    env: dict[str, str],
    conn: sqlite3.Connection,
    force: bool = False,
    account: str | None = None,
) -> list[str]:
    alias, _ = resolve_account(env, account)
    cache_key = (
        LABELS_CACHE_KEY if alias == "default" else f"{LABELS_CACHE_KEY}:{alias}"
    )
    now = int(time.time())
    if not force:
        raw = get_state(conn, cache_key)
        if raw:
            try:
                cached = json.loads(raw)
                if now - int(cached.get("ts", 0)) < LABELS_CACHE_TTL_SEC:
                    return list(cached.get("labels", []))
            except Exception:
                pass
    try:
        labels = list_labels_live(env, account=alias)
        set_state(conn, cache_key, json.dumps({"ts": now, "labels": labels}))
        return labels
    except Exception as exc:
        log.warning("label refresh failed account=%s: %s", alias, exc)
        return []


def _target_accounts(
    env: dict[str, str], account: str | None = None
) -> list[tuple[str, Path]]:
    accounts = get_gmail_accounts(env)
    if not account or account.strip().lower() in ("all", "*"):
        return accounts
    target = account.strip().lower()
    matched = [(a, p) for a, p in accounts if a == target]
    return matched if matched else accounts


def search_messages_raw(
    env: dict[str, str],
    query: str,
    limit: int = 8,
    account: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> str:
    limit = max(1, min(int(limit), 10))
    targets = _target_accounts(env, account)
    q = urllib.parse.quote(query)
    all_lines: list[str] = []
    saved_items: list[dict] = []
    idx = 0

    for alias, tpath in targets:
        try:
            token = get_access_token(env, token_path=tpath)
            listing = gmail_req("GET", f"/messages?q={q}&maxResults={limit}", token)
            msgs = listing.get("messages", [])
            for m in msgs:
                mid = m["id"]
                full = gmail_req(
                    "GET",
                    f"/messages/{mid}?format=metadata&metadataHeaders=Date&metadataHeaders=From&metadataHeaders=Subject",
                    token,
                )
                hdrs = {
                    h["name"]: h["value"]
                    for h in (full.get("payload") or {}).get("headers", [])
                }
                idx += 1
                sender = hdrs.get("From", "?")
                subject = hdrs.get("Subject", "(no subject)")
                snippet = (full.get("snippet") or "")[:300]
                prefix = f"[{alias}] " if len(targets) > 1 or alias != "default" else ""
                saved_items.append(
                    {
                        "n": idx,
                        "account": alias,
                        "id": mid,
                        "from": sender,
                        "subject": subject,
                    }
                )
                all_lines.append(
                    f"{idx}. {prefix}id={mid} | [{hdrs.get('Date', '?')}] From: {sender} | "
                    f"Subject: {subject} | Snippet: {snippet}"
                )
        except Exception as exc:
            all_lines.append(f"- [{alias}] Search failed: {exc}")

    if conn is not None and saved_items:
        save_last_email_list(conn, saved_items)

    if not all_lines:
        return f"No emails matched query: {query}"
    return "\n".join(all_lines)


def read_email_raw(
    env: dict[str, str], message_id: str, account: str | None = None
) -> str:
    alias, tpath = resolve_account(env, account)
    token = get_access_token(env, token_path=tpath)
    mid = urllib.parse.quote(message_id.strip(), safe="")
    full = gmail_req("GET", f"/messages/{mid}?format=full", token)
    hdrs = {
        h["name"]: h["value"]
        for h in (full.get("payload") or {}).get("headers", [])
    }
    body_text = extract_body_text(full.get("payload") or {}) or full.get("snippet", "")
    return (
        f"account={alias}\n"
        f"id={full.get('id', message_id)}\n"
        f"Date: {hdrs.get('Date', '?')}\n"
        f"From: {hdrs.get('From', '?')}\n"
        f"Subject: {hdrs.get('Subject', '(no subject)')}\n"
        f"Body:\n{body_text[:2500]}"
    )


def summarize_unread_sync(
    env: dict[str, str],
    limit: int = 10,
    account: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> str:
    limit = max(1, min(int(limit), 10))
    targets = _target_accounts(env, account)
    q = urllib.parse.quote("is:unread in:inbox")
    lines: list[str] = []
    saved_items: list[dict] = []
    idx = 0

    for alias, tpath in targets:
        try:
            token = get_access_token(env, token_path=tpath)
            listing = gmail_req("GET", f"/messages?q={q}&maxResults={limit}", token)
            msgs = listing.get("messages", [])
            for m in msgs:
                msg_id = m["id"]
                full = gmail_req(
                    "GET",
                    f"/messages/{msg_id}?format=metadata&metadataHeaders=From&metadataHeaders=Subject",
                    token,
                )
                headers = {
                    h["name"]: h["value"]
                    for h in (full.get("payload") or {}).get("headers", [])
                }
                idx += 1
                sender = headers.get("From", "?")
                subject = headers.get("Subject", "(no subject)")
                saved_items.append(
                    {
                        "n": idx,
                        "account": alias,
                        "id": msg_id,
                        "from": sender,
                        "subject": subject,
                    }
                )
                prefix = f"[{alias}] " if len(targets) > 1 or alias != "default" else ""
                lines.append(
                    f"{idx}. {prefix}From: {sender} | "
                    f"Subject: {subject} | "
                    f"Snippet: {full.get('snippet', '')}"
                )
        except Exception as exc:
            lines.append(f"- [{alias}] Error fetching unread: {exc}")

    if conn is not None and saved_items:
        save_last_email_list(conn, saved_items)

    if not lines:
        return "No unread emails in your inbox."

    try:
        prompt = (
            f"{PLAIN_TEXT_RULES}\n\n"
            "Summarize these unread emails briefly with priority/action items. "
            "ALWAYS keep each email's exact number (1., 2., 3., ...) and account tag ([bizwerks], [personal], etc.) so the user can say 'trash 3 and 5-9':\n\n"
            + "\n".join(lines)
        )
        return strip_markdown(call_llm(env, prompt))
    except Exception as exc:
        return f"Could not summarize unread emails: {exc}"


def preview_trash_sync(
    env: dict[str, str],
    conn: sqlite3.Connection,
    query: str,
    limit: int = 20,
    account: str | None = None,
) -> str:
    limit = max(1, min(int(limit), 20))
    alias, tpath = resolve_account(env, account)
    try:
        token = get_access_token(env, token_path=tpath)
        q = urllib.parse.quote(query)
        listing = gmail_req("GET", f"/messages?q={q}&maxResults={limit}", token)
        msgs = listing.get("messages", [])
        if not msgs:
            return f"Nothing to trash in [{alias}] for query: {query}"

        ids: list[str] = []
        preview_lines: list[str] = []
        for idx, m in enumerate(msgs, start=1):
            msg_id = m["id"]
            ids.append(msg_id)
            if idx <= 8:
                full = gmail_req(
                    "GET",
                    f"/messages/{msg_id}?format=metadata&metadataHeaders=From&metadataHeaders=Subject",
                    token,
                )
                headers = {
                    h["name"]: h["value"]
                    for h in (full.get("payload") or {}).get("headers", [])
                }
                subj = headers.get("Subject", "(no subject)")[:60]
                sender = headers.get("From", "?")[:40]
                preview_lines.append(f"{idx}. {sender} - {subj}")

        if len(ids) > 8:
            preview_lines.append(f"...and {len(ids) - 8} more.")

        pending = {
            "account": alias,
            "query": query,
            "ids": ids,
            "ts": int(time.time()),
        }
        set_state(conn, "pending_trash", json.dumps(pending))
        log.info("trash staged account=%s query=%r count=%s", alias, query, len(ids))

        return (
            f"Ready to move {len(ids)} email(s) in [{alias}] to Trash (query: {query}):\n"
            + "\n".join(preview_lines)
            + "\n\nReply CONFIRM within 5 minutes to proceed, or CANCEL to abort."
        )
    except Exception as exc:
        return f"Trash preview failed: {exc}"


def preview_trash_by_numbers_sync(
    env: dict[str, str], conn: sqlite3.Connection, selection: str
) -> str:
    stripped = selection.strip().lower()
    use_alerts = bool(re.search(r"\ba\d+", stripped))
    if use_alerts:
        saved = get_last_alert_list(conn)
        cleaned_sel = re.sub(r"\ba(\d+)", r"\1", stripped)
        label_prefix = "A"
        list_name = "priority alert list"
    else:
        saved = get_last_email_list(conn)
        cleaned_sel = selection
        label_prefix = ""
        list_name = "numbered email list"

    if not saved:
        return f"No recent {list_name} to select from. List or search emails first."

    nums = parse_selection_indices(cleaned_sel, len(saved))
    if not nums:
        return f"No valid email numbers in '{selection}' (valid range: {label_prefix}1-{label_prefix}{len(saved)})."

    by_num = {int(item["n"]): item for item in saved if "n" in item}
    selected: list[dict] = []
    preview_lines: list[str] = []
    for n in nums:
        item = by_num.get(n)
        if not item:
            continue
        selected.append({"account": item["account"], "id": item["id"]})
        if len(preview_lines) < 12:
            sender = str(item.get("from", "?"))[:40]
            subj = str(item.get("subject", "(no subject)"))[:60]
            preview_lines.append(f"{label_prefix}{n}. [{item['account']}] {sender} - {subj}")

    if not selected:
        return f"No matching emails found for '{selection}'."
    if len(selected) > len(preview_lines):
        preview_lines.append(f"...and {len(selected) - len(preview_lines)} more.")

    pending = {
        "query": f"selection:{selection}",
        "items": selected,
        "ts": int(time.time()),
    }
    set_state(conn, "pending_trash", json.dumps(pending))
    log.info("trash staged selection=%r count=%s", selection, len(selected))

    return (
        f"Ready to move {len(selected)} email(s) to Trash:\n"
        + "\n".join(preview_lines)
        + "\n\nReply CONFIRM within 5 minutes to proceed, or CANCEL to abort."
    )


def execute_pending_trash_sync(
    env: dict[str, str], conn: sqlite3.Connection
) -> str:
    raw = get_state(conn, "pending_trash")
    if not raw:
        return "No pending trash action."

    set_state(conn, "pending_trash", "")
    try:
        pending = json.loads(raw)
    except Exception:
        return "Pending trash state was invalid and has been cleared."

    if int(time.time()) - int(pending.get("ts", 0)) > 300:
        return "Pending trash expired (over 5 minutes). Run the request again."

    query = pending.get("query", "")
    items = pending.get("items") or []
    ids = pending.get("ids") or []
    if not items and not ids:
        return "No emails queued to trash."

    try:
        trashed = 0
        if items:
            counts: dict[str, int] = {}
            token_cache: dict[str, str] = {}
            for entry in items:
                resolved_alias, tpath = resolve_account(env, entry.get("account"))
                if resolved_alias not in token_cache:
                    token_cache[resolved_alias] = get_access_token(env, token_path=tpath)
                gmail_req("POST", f"/messages/{entry['id']}/trash", token_cache[resolved_alias], {})
                counts[resolved_alias] = counts.get(resolved_alias, 0) + 1
                trashed += 1
            breakdown = ", ".join(f"{a}: {c}" for a, c in counts.items())
            log.info("trash executed query=%r trashed=%s breakdown=%s", query, trashed, breakdown)
            return f"Moved {trashed} email(s) to Trash ({breakdown})."

        alias = pending.get("account") or None
        resolved_alias, tpath = resolve_account(env, alias)
        token = get_access_token(env, token_path=tpath)
        for msg_id in ids:
            gmail_req("POST", f"/messages/{msg_id}/trash", token, {})
            trashed += 1
        log.info(
            "trash executed account=%s query=%r trashed=%s",
            resolved_alias,
            query,
            trashed,
        )
        return f"Moved {trashed} email(s) in [{resolved_alias}] to Trash (query: {query})."
    except Exception as exc:
        return f"Trash failed after partial progress: {exc}"
