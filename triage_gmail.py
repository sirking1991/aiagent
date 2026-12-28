import base64
import json
import sqlite3
import urllib.parse
from email.message import EmailMessage

from config import log
from db import is_mail_seen, mark_mail_seen
from gmail_client import (
    ensure_label,
    get_access_token,
    get_gmail_accounts,
    gmail_req,
    resolve_account,
)

DRAFT_CATEGORIES: set[str] = set()
ALERT_CATEGORIES = {"urgent"}
VALID_CATEGORIES = {"urgent", "client", "billing", "newsletter", "promo", "spam"}
CLIENT_DIGEST_KEY = "client_digest_queue"


def _enqueue_client_digest(conn: sqlite3.Connection, item: dict) -> None:
    from db import get_state, set_state

    raw = get_state(conn, CLIENT_DIGEST_KEY)
    try:
        queue = json.loads(raw) if raw else []
        if not isinstance(queue, list):
            queue = []
    except Exception:
        queue = []
    queue.append(item)
    set_state(conn, CLIENT_DIGEST_KEY, json.dumps(queue[-50:], ensure_ascii=False))


def run_triage(
    env: dict[str, str],
    conn: sqlite3.Connection,
    call_llm_fn,
    limit: int = 5,
    account: str | None = None,
) -> dict:
    limit = max(1, min(int(limit), 5))
    alias, tpath = resolve_account(env, account)
    primary_alias = get_gmail_accounts(env)[0][0]
    token = get_access_token(env, token_path=tpath)
    cache: dict[str, str] = {}
    triaged_id = ensure_label(token, "AI_TRIAGED", cache)

    q = urllib.parse.quote("is:unread newer_than:1d -label:AI_TRIAGED")
    msgs = gmail_req(
        "GET", f"/messages?q={q}&maxResults={limit}", token
    ).get("messages", [])
    stats: dict = {
        "account": alias,
        "seen": 0,
        "drafts": 0,
        "by_cat": {},
        "alerts": [],
    }

    for m in msgs:
        mid = m["id"]
        seen_key = f"{alias}:{mid}"
        if is_mail_seen(conn, seen_key) or (
            alias == primary_alias and is_mail_seen(conn, mid)
        ):
            continue
        msg = gmail_req(
            "GET",
            f"/messages/{mid}?format=metadata&metadataHeaders=From&metadataHeaders=Subject&metadataHeaders=Message-ID",
            token,
        )
        hdrs = {
            h["name"].lower(): h["value"]
            for h in msg.get("payload", {}).get("headers", [])
        }
        sender = hdrs.get("from", "")
        subject = hdrs.get("subject", "(no subject)")
        rfc_id = hdrs.get("message-id", "")
        snippet = msg.get("snippet", "")[:1000]

        raw_llm = call_llm_fn(
            env,
            (
                'Return JSON only: {"category":"urgent|client|billing|newsletter|promo|spam"}\n'
                "Classification rules:\n"
                "- urgent: ONLY real time-sensitive human requests, account-security breaches/locks, payment failures, or hard deadlines.\n"
                "- client: genuine business/client/personal emails worth reading later (NOT automated blasts).\n"
                "- newsletter/promo: ALWAYS classify job alerts (SEEK, LinkedIn, Indeed), social media notifications (Instagram, Facebook, X), marketing, digests, and automated FYI notices here (NEVER urgent or client).\n"
                "- billing: routine receipts, invoices, statements with no failure.\n"
                "- spam: unsolicited junk.\n"
                f"Account: {alias}\nFrom: {sender}\nSubject: {subject}\nSnippet: {snippet}"
            ),
        )
        cleaned = (
            raw_llm.strip()
            .removeprefix("```json")
            .removeprefix("```")
            .removesuffix("```")
            .strip()
        )
        try:
            parsed = json.loads(cleaned)
        except Exception:
            parsed = {"category": "client", "draft_reply": ""}

        cat = str(parsed.get("category", "client")).lower()
        if cat not in VALID_CATEGORIES:
            cat = "client"
        cat_id = ensure_label(token, f"AI/{cat}", cache)

        drafted = False
        draft_body = (parsed.get("draft_reply") or "").strip()
        if cat in DRAFT_CATEGORIES and draft_body:
            draft = EmailMessage()
            draft["To"] = sender
            draft["Subject"] = (
                subject if subject.lower().startswith("re:") else f"Re: {subject}"
            )
            if rfc_id:
                draft["In-Reply-To"] = rfc_id
                draft["References"] = rfc_id
            draft.set_content(draft_body)
            payload: dict = {
                "message": {
                    "raw": base64.urlsafe_b64encode(draft.as_bytes()).decode("ascii")
                }
            }
            if msg.get("threadId"):
                payload["message"]["threadId"] = msg["threadId"]
            gmail_req("POST", "/drafts", token, payload)
            stats["drafts"] += 1
            drafted = True

        gmail_req(
            "POST",
            f"/messages/{mid}/modify",
            token,
            {"addLabelIds": [triaged_id, cat_id]},
        )
        mark_mail_seen(conn, seen_key)
        stats["seen"] += 1
        stats["by_cat"][cat] = stats["by_cat"].get(cat, 0) + 1
        if cat in ALERT_CATEGORIES:
            stats["alerts"].append(
                {
                    "account": alias,
                    "id": mid,
                    "category": cat,
                    "from": sender,
                    "subject": subject,
                    "drafted": drafted,
                }
            )
        elif cat == "client":
            _enqueue_client_digest(
                conn,
                {
                    "account": alias,
                    "id": mid,
                    "category": cat,
                    "from": sender,
                    "subject": subject,
                    "drafted": False,
                },
            )

    return stats


def run_triage_all(
    env: dict[str, str],
    conn: sqlite3.Connection,
    call_llm_fn,
    limit: int = 5,
) -> dict:
    total: dict = {
        "seen": 0,
        "drafts": 0,
        "by_cat": {},
        "alerts": [],
        "accounts": {},
    }
    for alias, _ in get_gmail_accounts(env):
        try:
            st = run_triage(env, conn, call_llm_fn, limit=limit, account=alias)
            total["seen"] += st["seen"]
            total["drafts"] += st["drafts"]
            for cat, cnt in st["by_cat"].items():
                total["by_cat"][cat] = total["by_cat"].get(cat, 0) + cnt
            total["alerts"].extend(st["alerts"])
            total["accounts"][alias] = st["seen"]
        except Exception as exc:
            log.warning("triage failed account=%s: %s", alias, exc)
            total["accounts"][alias] = f"err:{exc}"
    return total
