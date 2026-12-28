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

from config import TOKEN_DEFAULT_PATH, log
from db import get_state, set_state
from llm import PLAIN_TEXT_RULES, call_llm, strip_markdown

GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
TOKEN_URL = "https://oauth2.googleapis.com/token"
_TOKEN_LOCK = threading.Lock()
LABELS_CACHE_KEY = "gmail_labels_cache"
LABELS_CACHE_TTL_SEC = 600


def _token_path(env: dict[str, str]) -> Path:
    configured = env.get("GMAIL_TOKEN_JSON", "").strip()
    return Path(configured) if configured else TOKEN_DEFAULT_PATH


def get_access_token(env: dict[str, str]) -> str:
    with _TOKEN_LOCK:
        token_path = _token_path(env)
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
            raise RuntimeError("No usable access_token or refresh_token in token.json")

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


def list_labels_live(env: dict[str, str]) -> list[str]:
    token = get_access_token(env)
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
    env: dict[str, str], conn: sqlite3.Connection, force: bool = False
) -> list[str]:
    now = int(time.time())
    if not force:
        raw = get_state(conn, LABELS_CACHE_KEY)
        if raw:
            try:
                cached = json.loads(raw)
                if now - int(cached.get("ts", 0)) < LABELS_CACHE_TTL_SEC:
                    return list(cached.get("labels", []))
            except Exception:
                pass
    try:
        labels = list_labels_live(env)
        set_state(conn, LABELS_CACHE_KEY, json.dumps({"ts": now, "labels": labels}))
        return labels
    except Exception as exc:
        log.warning("label refresh failed: %s", exc)
        return []


def search_messages_raw(env: dict[str, str], query: str, limit: int = 8) -> str:
    limit = max(1, min(int(limit), 10))
    token = get_access_token(env)
    q = urllib.parse.quote(query)
    listing = gmail_req("GET", f"/messages?q={q}&maxResults={limit}", token)
    msgs = listing.get("messages", [])
    if not msgs:
        return f"No emails matched query: {query}"

    lines = []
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
        snippet = (full.get("snippet") or "")[:300]
        lines.append(
            f"- id={mid} | [{hdrs.get('Date', '?')}] From: {hdrs.get('From', '?')} | "
            f"Subject: {hdrs.get('Subject', '(no subject)')} | Snippet: {snippet}"
        )
    return "\n".join(lines)


def read_email_raw(env: dict[str, str], message_id: str) -> str:
    token = get_access_token(env)
    mid = urllib.parse.quote(message_id.strip(), safe="")
    full = gmail_req("GET", f"/messages/{mid}?format=full", token)
    hdrs = {
        h["name"]: h["value"]
        for h in (full.get("payload") or {}).get("headers", [])
    }
    body_text = extract_body_text(full.get("payload") or {}) or full.get("snippet", "")
    return (
        f"id={full.get('id', message_id)}\n"
        f"Date: {hdrs.get('Date', '?')}\n"
        f"From: {hdrs.get('From', '?')}\n"
        f"Subject: {hdrs.get('Subject', '(no subject)')}\n"
        f"Body:\n{body_text[:2500]}"
    )


def summarize_unread_sync(env: dict[str, str], limit: int = 10) -> str:
    limit = max(1, min(int(limit), 10))
    try:
        token = get_access_token(env)
        q = urllib.parse.quote("is:unread in:inbox")
        listing = gmail_req("GET", f"/messages?q={q}&maxResults={limit}", token)
        msgs = listing.get("messages", [])
        if not msgs:
            return "No unread emails in your inbox."

        lines = []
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
            lines.append(
                f"- From: {headers.get('From', '?')} | "
                f"Subject: {headers.get('Subject', '(no subject)')} | "
                f"Snippet: {full.get('snippet', '')}"
            )

        prompt = (
            f"{PLAIN_TEXT_RULES}\n\n"
            "Summarize these unread emails briefly with priority/action items:\n\n"
            + "\n".join(lines)
        )
        return strip_markdown(call_llm(env, prompt))
    except Exception as exc:
        return f"Could not summarize unread emails: {exc}"


def preview_trash_sync(
    env: dict[str, str], conn: sqlite3.Connection, query: str, limit: int = 20
) -> str:
    limit = max(1, min(int(limit), 20))
    try:
        token = get_access_token(env)
        q = urllib.parse.quote(query)
        listing = gmail_req("GET", f"/messages?q={q}&maxResults={limit}", token)
        msgs = listing.get("messages", [])
        if not msgs:
            return f"Nothing to trash for query: {query}"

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

        pending = {"query": query, "ids": ids, "ts": int(time.time())}
        set_state(conn, "pending_trash", json.dumps(pending))
        log.info("trash staged query=%r count=%s", query, len(ids))

        return (
            f"Ready to move {len(ids)} email(s) to Trash (query: {query}):\n"
            + "\n".join(preview_lines)
            + "\n\nReply CONFIRM within 5 minutes to proceed, or CANCEL to abort."
        )
    except Exception as exc:
        return f"Trash preview failed: {exc}"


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

    ids = pending.get("ids") or []
    query = pending.get("query", "")
    if not ids:
        return "No emails queued to trash."

    try:
        token = get_access_token(env)
        trashed = 0
        for msg_id in ids:
            gmail_req("POST", f"/messages/{msg_id}/trash", token, {})
            trashed += 1
        log.info("trash executed query=%r trashed=%s", query, trashed)
        return f"Moved {trashed} email(s) to Trash (query: {query})."
    except Exception as exc:
        return f"Trash failed after partial progress: {exc}"
