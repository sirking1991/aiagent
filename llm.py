import json
import re
import time
import urllib.error
import urllib.request

from config import log

PLAIN_TEXT_RULES = (
    "Output plain text only for Telegram. Do NOT use Markdown syntax "
    "(no ### headings, no **bold**, no *italics*, no backticks). "
    "Use simple '-' bullets when listing items."
)

DEFAULT_TIER_MODELS = {
    "fast": "gemini-3.5-flash-lite",
    "balanced": "gemini-3.5-flash",
    "smart": "gemini-4-hydrogen",
}

TIER_FALLBACK_CHAIN = {
    "smart": ["gemini-4-hydrogen", "gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite"],
    "balanced": ["gemini-3.5-flash", "gemini-3.5-flash-lite"],
    "fast": ["gemini-3.5-flash-lite"],
}

_SMART_KEYWORDS = (
    "code", "optimize", "refactor", "debug", "bug", "fix", "patch",
    "self-update", "source file", "function", "script", "python",
    "make triage", "change your", "update your", "add a /", "add command",
)
_BALANCED_KEYWORDS = (
    "summarize", "summary", "compare", "research", "analyze", "analyse",
    "explain", "draft", "plan", "places", "clinics", "restaurants",
)


def classify_task_tier(
    user_message: str,
    tool_history: str = "",
    has_media: bool = False,
    explicit_tier: str | None = None,
) -> str:
    if explicit_tier in ("fast", "balanced", "smart"):
        return explicit_tier
    haystack = f"{user_message}\n{tool_history}".lower()
    if (
        "tool read_source_file" in haystack
        or "tool list_source_files" in haystack
        or any(k in user_message.lower() for k in _SMART_KEYWORDS)
    ):
        return "smart"
    if has_media or any(k in user_message.lower() for k in _BALANCED_KEYWORDS):
        return "balanced"
    if tool_history and len(tool_history) > 1200:
        return "balanced"
    return "fast"


def _endpoint_for_model(base_endpoint: str, model_name: str) -> str:
    if "/models/" in base_endpoint and ":generateContent" in base_endpoint:
        return re.sub(
            r"/models/[^/:]+:generateContent",
            f"/models/{model_name}:generateContent",
            base_endpoint,
        )
    return base_endpoint


def resolve_endpoint_for_tier(env: dict[str, str], tier: str) -> tuple[str, str]:
    base_ep = env.get("LLM_ENDPOINT", "").strip()
    env_key = f"LLM_MODEL_{tier.upper()}"
    model = env.get(env_key, "").strip() or DEFAULT_TIER_MODELS.get(
        tier, DEFAULT_TIER_MODELS["fast"]
    )
    return _endpoint_for_model(base_ep, model), model


def strip_markdown(text: str) -> str:
    cleaned = re.sub(r"^\s*#{1,6}\s+", "", text, flags=re.MULTILINE)
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    return cleaned.strip()


def _call_endpoint(
    url: str,
    payload: bytes,
    timeout: int = 35,
    retries: int = 2,
) -> tuple[str | None, str]:
    retry_codes = {429, 500, 502, 503, 504}
    backoffs = (2, 4, 8)
    last_err = ""

    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            candidates = data.get("candidates") or []
            parts = candidates[0]["content"]["parts"]
            text = "\n".join(p.get("text", "") for p in parts).strip()
            return (text or "[LLM returned empty response]"), ""
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP Error {exc.code}: {exc.reason}"
            if exc.code not in retry_codes or attempt >= retries:
                break
        except Exception as exc:
            last_err = str(exc)
            if attempt >= retries:
                break
        time.sleep(backoffs[min(attempt, len(backoffs) - 1)])

    return None, last_err


def call_llm(
    env: dict[str, str],
    prompt: str,
    media_parts: list[dict] | None = None,
    tier: str = "fast",
) -> str:
    api_key = env.get("LLM_API_KEY", "").strip()
    base_endpoint = env.get("LLM_ENDPOINT", "").strip()
    if not api_key or not base_endpoint:
        return "LLM not configured."

    parts: list[dict] = [{"text": prompt}]
    for mp in media_parts or []:
        mime = str(mp.get("mime_type") or "").strip()
        data_b64 = str(mp.get("data_b64") or "").strip()
        if mime and data_b64:
            parts.append({"inlineData": {"mimeType": mime, "data": data_b64}})
    payload = json.dumps({"contents": [{"parts": parts}]}).encode("utf-8")

    selected_ep, selected_model = resolve_endpoint_for_tier(env, tier)
    chain_models = [selected_model] + [
        m for m in TIER_FALLBACK_CHAIN.get(tier, []) if m != selected_model
    ]
    last_err = ""
    for idx, model_name in enumerate(chain_models):
        ep = _endpoint_for_model(base_endpoint, model_name)
        sep = "&" if "?" in ep else "?"
        timeout = 45 if idx == 0 and tier == "smart" else 30
        retries = 1 if idx < len(chain_models) - 1 else 2
        log.info("llm tier=%s model=%s attempt=%s", tier, model_name, idx + 1)
        text, err = _call_endpoint(
            f"{ep}{sep}key={api_key}",
            payload,
            timeout=timeout,
            retries=retries,
        )
        if text is not None:
            return text
        last_err = err
        if idx < len(chain_models) - 1:
            log.warning(
                "llm fallback tier=%s %s -> %s (%s)",
                tier,
                model_name,
                chain_models[idx + 1],
                err,
            )

    return f"[LLM error: {last_err}]"


def _parse_json_object(raw: str) -> dict | None:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass
    return None


def plan_tool_call(
    env: dict[str, str],
    user_message: str,
    labels: list[str],
    last_context: str = "",
    tool_history: str = "",
    now_local: str = "",
    timezone_name: str = "Asia/Manila",
    open_tasks_text: str = "",
    gmail_accounts: list[str] | None = None,
    media_parts: list[dict] | None = None,
) -> dict:
    label_list = ", ".join(labels) if labels else "(none discovered)"
    acct_block = (
        f"\nConnected Gmail accounts: {', '.join(gmail_accounts)}\n"
        if gmail_accounts
        else ""
    )
    time_block = (
        f"\nCurrent local time: {now_local} ({timezone_name})\n"
        if now_local
        else f"\nTimezone: {timezone_name}\n"
    )
    tasks_block = (
        f"\nOpen pending tasks (waiting for user reply or confirmation):\n{open_tasks_text}\n"
        if open_tasks_text
        else ""
    )
    ctx_block = (
        f"\nRecent conversation context:\n{last_context}\n"
        if last_context
        else ""
    )
    hist_block = (
        f"\nTool results from earlier in this turn:\n{tool_history}\n"
        if tool_history
        else ""
    )

    prompt = f"""You are a personal AI assistant on Telegram (Gmail, ops, memory, and reminders).
Return ONLY one raw JSON object (no markdown fences).
{time_block}{acct_block}{tasks_block}{ctx_block}{hist_block}
Live Gmail labels currently in this mailbox:
{label_list}

Available tools:
Gmail & ops:
- {{"tool": "list_labels", "account": "<optional account alias>"}}
- {{"tool": "search_mail", "query": "<valid Gmail search query>", "limit": 8, "account": "<optional account alias or omit for all>"}}
- {{"tool": "read_email", "message_id": "<gmail message id>", "account": "<account alias>", "number": "<optional list number from last numbered email list>"}}
- {{"tool": "summarize_unread", "account": "<optional account alias or omit for all>"}}
- {{"tool": "run_triage", "account": "<optional account alias or omit for all>"}}
- {{"tool": "preview_trash", "query": "<valid Gmail search query>", "limit": 20, "account": "<optional account alias>"}}
- {{"tool": "preview_trash_numbers", "selection": "<e.g. 3 and 5-9, or A1-A2 for priority alerts>"}}
- {{"tool": "check_endpoints"}}

Memory (people & facts):
- {{"tool": "lookup_person", "query": "<name, nickname, relationship, or email>"}}
- {{"tool": "upsert_person", "name": "<canonical name>", "relationship": "<optional>", "birthday": "<MM-DD or YYYY-MM-DD, optional>", "email": "<optional>", "notes": "<optional>", "aliases": ["<optional>"]}}
- {{"tool": "list_people"}}
- {{"tool": "search_facts", "query": "<search text>"}}
- {{"tool": "save_fact", "category": "<general|preference|personal|work>", "subject": "<short subject>", "content": "<fact text>"}}
- {{"tool": "delete_person", "person_id": 1}}
- {{"tool": "delete_fact", "fact_id": 1}}

Preferences & Telegram access:
- {{"tool": "get_preferences"}}
- {{"tool": "update_preferences", "timezone": "<optional IANA timezone>", "default_hour": 9, "default_minute": 0}}
- {{"tool": "allow_tg_account", "account": "<numeric Telegram chat/user ID or @username>"}}
- {{"tool": "remove_tg_account", "account": "<numeric Telegram chat/user ID or @username>"}}

Pending tasks (clarification queue):
- {{"tool": "create_pending_task", "kind": "clarification", "original_request": "<user request>", "intent": "<e.g. create_reminder>", "collected": {{}}, "missing": ["<field1>", "<field2>"], "question_asked": "<concise question>"}}
- {{"tool": "update_pending_task", "task_id": 1, "collected_patch": {{}}, "remaining_missing": ["<field>"]}}
- {{"tool": "resolve_pending_task", "task_id": 1}}
- {{"tool": "cancel_pending_task", "task_id": 1}}

Reminders:
- {{"tool": "create_reminder", "title": "<short title>", "due_at_iso": "<optional ISO datetime>", "month": 5, "day": 14, "year": null, "hour": 9, "minute": 0, "recurrence": "<none|daily|weekly|monthly|yearly>", "lead_days": 0, "person_id": null, "details": "<optional>"}}
- {{"tool": "list_reminders"}}
- {{"tool": "cancel_reminder", "reminder_id": 1}}

Local research (Google Places):
- {{"tool": "search_places", "query": "<business/place query with location, e.g. dental clinics in Bataan, Philippines>", "limit": 20}}

Google Drive (full read-only search + saves new files inside "AI Agent" folder):
- {{"tool": "save_to_drive", "title": "<clear file title>", "content": "<full text content, or valid CSV rows when format is sheet (omit if source='last_places')>", "format": "<doc|sheet|txt>", "source": "<optional: 'last_places' to export every saved Google Places result directly with zero truncation>"}}
- {{"tool": "list_drive_files", "query": "<keyword matching filename or text inside the file>", "limit": 10}}
- {{"tool": "read_drive_file", "file_id": "<Drive file id from list_drive_files>"}}

Self-update (branch mode — never edits live main directly):
- {{"tool": "list_source_files"}}
- {{"tool": "read_source_file", "path": "<relative .py path, e.g. reminders.py>"}}
- {{"tool": "propose_code_update", "path": "<relative .py path>", "target": "<exact unique snippet to replace>", "replacement": "<new snippet>", "summary": "<short commit summary>"}}
- {{"tool": "pull_updates"}}

Final reply:
- {{"tool": "answer", "text": "<final plain text reply>"}}

Rules:
- ALWAYS call lookup_person or search_facts first before assuming you know someone or before asking the user who they are.
- If a command needs missing information (e.g. you do not know who someone is or when their birthday is), call create_pending_task(kind="clarification", ...) and THEN return {{"tool": "answer", "text": "<one concise plain-text question covering only the missing items>"}}.
- If there is an open clarification task and the user's message answers it, first save the new info (upsert_person / save_fact), then execute the paused intent (e.g. create_reminder), then call resolve_pending_task(task_id=...), and finally return {{"tool": "answer", ...}} confirming what was saved and scheduled. Do NOT make the user repeat their request.
- If the user asks an unrelated question while a clarification task is open, answer it normally without cancelling the open task, and briefly remind them you are still waiting on the missing info.
- For birthday/gift/occasion reminders where preparation makes sense (e.g. sending flowers), default to lead_days=2 and recurrence="yearly" unless the user specifies otherwise. Mention both the lead-time date and the main date in your final reply.
- When no time is given for a date reminder, default to 09:00 in the user's timezone.
- For local businesses, clinics, restaurants, shops, services, addresses, phone numbers, ratings, or places near a location, ALWAYS call search_places first instead of answering from memory. Include the verified names, addresses, phone numbers, and ratings in your reply.
- When the user asks to save place/business search results (e.g. clinics, restaurants, shops) to Google Drive or a Google Sheet, ALWAYS pass "source": "last_places" to save_to_drive so Python exports EVERY verified row verbatim (NEVER retype or invent rows). If there are no recent Places results yet (or they ask for a new search / more results), call search_places with limit=40 (max 60) first, then call save_to_drive with "source": "last_places" and "format": "sheet".
- When the user says "put that on Google Drive", "save that to Drive", or "save as a Google Sheet" for non-Places content, pull the full content from Recent conversation context and call save_to_drive. Always include the returned Google Drive URL in your reply.
- When the user asks for an existing document, proposal, sheet, or file they made (e.g. "give me the proposal I made to Quasha last December"), search BOTH list_drive_files(query="<key name>") AND search_mail if helpful. Call read_drive_file when they want details/summaries from the file, and always include the Drive link.
- When the user asks to change, fix, or optimize your own code/behavior, NEVER reply with plain text first — ALWAYS call list_source_files or read_source_file first, then propose_code_update with an exact unique target snippet. It tests the patch in a temp dir and pushes a self-update/* branch to GitHub for review without modifying live main. Return the branch name and GitHub compare URL clearly.
- When the user says "pull updates" or "update yourself from GitHub" after merging, call pull_updates.
- Prefer exact label names from the live Gmail labels list above (e.g. label:AI/newsletter) rather than guessing subject:<name>.
- For deleting/trashing emails by search query, use preview_trash. For deleting/trashing strictly by list number (e.g. "trash 3 and 5-9", "delete #2", "trash A1"), use preview_trash_numbers (the system enforces confirmation in Python). Priority alert numbers start with A (A1, A2, ...) and are stored separately from your numbered search/list results (1, 2, 3, ...).
- If the user pastes specific email subjects/senders to trash instead of just numbers, use preview_trash with a matching Gmail query rather than assuming the pasted list matches last_email_list.
- When presenting emails from search_mail, ALWAYS keep their exact numbers (1., 2., 3., ...) and account tags ([bizwerks], [personal], [clinix], [revex]) so the user can refer to them by number.
- For delete_person / delete_fact, call the tool directly (Python enforces a confirmation prompt automatically).
- When the user asks to allow/whitelist or remove/revoke a Telegram account (or asks which Telegram accounts are allowed or who just tried messaging), use get_preferences, allow_tg_account, or remove_tg_account (only the primary owner account can modify allowed Telegram accounts).
- When the user asks to view or change reminder/timezone preferences, use get_preferences or update_preferences.
- If the user refers to "it", "that", or "them", resolve using Recent conversation context.
- Never invent email IDs, people, birthdays, or reminder IDs.
- If tool results already answer the user's question, return {{"tool": "answer", "text": "..."}}.
- {PLAIN_TEXT_RULES}

User message: {user_message}"""

    tier = classify_task_tier(
        user_message,
        tool_history=tool_history,
        has_media=bool(media_parts),
    )
    raw = call_llm(env, prompt, media_parts=media_parts, tier=tier)
    parsed = _parse_json_object(raw)
    if parsed and parsed.get("tool"):
        return parsed
    log.warning("plan_tool_call json parse failed tier=%s raw=%r", tier, (raw or "")[:200])
    return {
        "tool": "answer",
        "text": strip_markdown(
            call_llm(
                env,
                f"You are a helpful personal assistant on Telegram. Answer the user naturally and never repeat their message verbatim.\n{PLAIN_TEXT_RULES}\n\nUser message: {user_message}",
                media_parts=media_parts,
                tier=tier,
            )
        ),
    }
