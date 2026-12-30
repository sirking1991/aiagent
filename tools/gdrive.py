import csv
import io
import json
import urllib.error
import urllib.parse
import urllib.request
import uuid

from gmail_client import get_access_token

DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
DEFAULT_FOLDER_NAME = "AI Agent"

TARGET_MIME_MAP = {
    "doc": ("application/vnd.google-apps.document", "text/plain"),
    "sheet": ("application/vnd.google-apps.spreadsheet", "text/csv"),
    "txt": ("text/plain", "text/plain"),
}


def _drive_json(
    method: str,
    url: str,
    token: str,
    payload: dict | None = None,
) -> dict:
    raw = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=raw, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            text = resp.read().decode("utf-8")
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8")[:300]
        except Exception:
            pass
        raise RuntimeError(f"Drive API HTTP {exc.code}: {detail or exc.reason}") from exc


def _ensure_folder(token: str, name: str = DEFAULT_FOLDER_NAME) -> str:
    safe_name = name.replace("'", "\\'")
    q = f"name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    params = urllib.parse.urlencode({"q": q, "fields": "files(id,name)", "pageSize": 1})
    data = _drive_json("GET", f"{DRIVE_FILES_URL}?{params}", token)
    files = data.get("files") or []
    if files:
        return str(files[0]["id"])

    created = _drive_json(
        "POST",
        f"{DRIVE_FILES_URL}?fields=id,name",
        token,
        {"name": name, "mimeType": "application/vnd.google-apps.folder"},
    )
    return str(created["id"])


def save_to_drive(
    env: dict[str, str],
    title: str,
    content: str,
    fmt: str = "doc",
    folder_name: str = DEFAULT_FOLDER_NAME,
) -> dict:
    clean_title = (title or "AI Agent Note").strip()[:120]
    clean_fmt = (fmt or "doc").strip().lower()
    if clean_fmt in ("google doc", "document", "gdoc"):
        clean_fmt = "doc"
    elif clean_fmt in ("google sheet", "spreadsheet", "csv", "gsheet"):
        clean_fmt = "sheet"
    elif clean_fmt not in TARGET_MIME_MAP:
        clean_fmt = "doc"

    target_mime, source_mime = TARGET_MIME_MAP[clean_fmt]
    if clean_fmt == "txt" and not clean_title.lower().endswith(".txt"):
        clean_title += ".txt"

    token = get_access_token(env)
    folder_id = _ensure_folder(token, folder_name)

    meta = {
        "name": clean_title,
        "mimeType": target_mime,
        "parents": [folder_id],
    }
    boundary = f"----agentdrive{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(meta)}\r\n"
        f"--{boundary}\r\n"
        f"Content-Type: {source_mime}; charset=UTF-8\r\n\r\n"
        f"{content}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")

    url = f"{DRIVE_UPLOAD_URL}?uploadType=multipart&fields=id,name,mimeType,webViewLink"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            created = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8")[:300]
        except Exception:
            pass
        raise RuntimeError(f"Drive upload HTTP {exc.code}: {detail or exc.reason}") from exc

    return {
        "id": str(created.get("id", "")),
        "name": str(created.get("name", clean_title)),
        "format": clean_fmt,
        "folder": folder_name,
        "url": str(created.get("webViewLink", "")),
    }


def list_drive_files(
    env: dict[str, str], query: str = "", limit: int = 10
) -> list[dict]:
    token = get_access_token(env)
    q_parts = ["trashed = false", "mimeType != 'application/vnd.google-apps.folder'"]
    clean_q = (query or "").strip().replace("'", "\\'")
    if clean_q:
        q_parts.append(f"(name contains '{clean_q}' or fullText contains '{clean_q}')")
    params = urllib.parse.urlencode(
        {
            "q": " and ".join(q_parts),
            "pageSize": max(1, min(int(limit or 10), 25)),
            "orderBy": "modifiedTime desc",
            "fields": "files(id,name,mimeType,webViewLink,modifiedTime)",
        }
    )
    data = _drive_json("GET", f"{DRIVE_FILES_URL}?{params}", token)
    return list(data.get("files") or [])


def read_drive_file(
    env: dict[str, str], file_id: str, max_chars: int = 4000
) -> str:
    clean_id = (file_id or "").strip()
    if not clean_id:
        raise ValueError("Missing Drive file_id")
    token = get_access_token(env)
    meta = _drive_json(
        "GET",
        f"{DRIVE_FILES_URL}/{urllib.parse.quote(clean_id, safe='')}?fields=id,name,mimeType,webViewLink,modifiedTime",
        token,
    )
    name = str(meta.get("name", clean_id))
    mime = str(meta.get("mimeType", ""))
    link = str(meta.get("webViewLink", ""))
    mod = str(meta.get("modifiedTime", ""))[:10]

    export_mime = None
    if mime == "application/vnd.google-apps.document":
        export_mime = "text/plain"
    elif mime == "application/vnd.google-apps.spreadsheet":
        export_mime = "text/csv"
    elif mime == "application/vnd.google-apps.presentation":
        export_mime = "text/plain"

    text_content = ""
    if export_mime:
        url = (
            f"{DRIVE_FILES_URL}/{urllib.parse.quote(clean_id, safe='')}/export"
            f"?mimeType={urllib.parse.quote(export_mime, safe='')}"
        )
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            text_content = resp.read().decode("utf-8", errors="replace")
    elif mime.startswith("text/") or mime in ("application/json", "application/csv"):
        url = f"{DRIVE_FILES_URL}/{urllib.parse.quote(clean_id, safe='')}?alt=media"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            text_content = resp.read().decode("utf-8", errors="replace")
    else:
        return (
            f"Name: {name}\nModified: {mod}\nType: {mime}\nURL: {link}\n"
            "(Binary file — open the link above to view it.)"
        )

    snippet = text_content.strip()[:max_chars]
    return f"Name: {name}\nModified: {mod}\nURL: {link}\n\nContent:\n{snippet}"


def records_to_csv(records: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Name", "Rating", "Reviews", "Address", "Phone", "Website", "Google Maps"])
    for r in records:
        writer.writerow(
            [
                r.get("name", ""),
                r.get("rating", ""),
                r.get("reviews", ""),
                r.get("address", ""),
                r.get("phone", ""),
                r.get("website", ""),
                r.get("maps_url", ""),
            ]
        )
    return buf.getvalue()
