import base64
import json
import sqlite3
import urllib.parse
from email.message import EmailMessage

from db import is_mail_seen, mark_mail_seen
from gmail_client import ensure_label, get_access_token, gmail_req

DRAFT_CATEGORIES = {"urgent", "client"}
ALERT_CATEGORIES = {"urgent", "client"}
VALID_CATEGORIES = {"urgent", "client", "billing", "newsletter", "promo", "spam"}


def run_triage(
    env: dict[str, str],
    conn: sqlite3.Connection,
    call_llm_fn,
    limit: int = 5,
) -> dict:
    limit = max(1, min(int(limit), 5))
    token = get_access_token(env)
    cache: dict[str, str] = {}
    triaged_id = ensure_label(token, "AI_TRIAGED", cache)

    q = urllib.parse.quote("is:unread -label:AI_TRIAGED")
    msgs = gmail_req(
        "GET", f"/messages?q={q}&maxResults={limit}", token
    ).get("messages", [])
    stats: dict = {"seen": 0, "drafts": 0, "by_cat": {}, "alerts": []}

    for m in msgs:
        mid = m["id"]
        if is_mail_seen(conn, mid):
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
                'Return JSON only: {"category":"urgent|client|billing|newsletter|promo|spam",'
                '"draft_reply":"short plain-text reply or empty"}\n'
                f"From: {sender}\nSubject: {subject}\nSnippet: {snippet}"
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
        mark_mail_seen(conn, mid)
        stats["seen"] += 1
        stats["by_cat"][cat] = stats["by_cat"].get(cat, 0) + 1
        if cat in ALERT_CATEGORIES:
            stats["alerts"].append(
                {
                    "id": mid,
                    "category": cat,
                    "from": sender,
                    "subject": subject,
                    "drafted": drafted,
                }
            )

    return stats
