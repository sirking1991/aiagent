import base64
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid

from config import log
from gmail_client import get_access_token
from llm import call_llm, strip_markdown

TTS_SYNTH_URL = "https://texttospeech.googleapis.com/v1/text:synthesize"
DEFAULT_TTS_LANG = "fil-PH"
DEFAULT_TTS_VOICE = "fil-PH-Wavenet-A"


def download_telegram_file(env: dict[str, str], file_id: str) -> bytes:
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not file_id:
        raise RuntimeError("Missing Telegram token or file_id")
    q = urllib.parse.urlencode({"file_id": file_id})
    with urllib.request.urlopen(
        f"https://api.telegram.org/bot{token}/getFile?{q}", timeout=20
    ) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    if not info.get("ok"):
        raise RuntimeError(f"Telegram getFile failed: {info}")
    file_path = (info.get("result") or {}).get("file_path") or ""
    if not file_path:
        raise RuntimeError("Telegram getFile returned empty file_path")
    with urllib.request.urlopen(
        f"https://api.telegram.org/file/bot{token}/{file_path}", timeout=30
    ) as resp:
        return resp.read()


def extract_telegram_media(
    env: dict[str, str], msg: dict
) -> tuple[str, list[dict], bool]:
    """Return (prompt_text, media_parts, is_voice) from a Telegram message dict."""
    caption = (msg.get("caption") or "").strip()
    text = (msg.get("text") or "").strip()
    media_parts: list[dict] = []
    is_voice = False

    photos = msg.get("photo") or []
    if photos:
        best = max(photos, key=lambda p: int(p.get("file_size") or 0))
        raw = download_telegram_file(env, str(best.get("file_id", "")))
        media_parts.append(
            {
                "mime_type": "image/jpeg",
                "data_b64": base64.b64encode(raw).decode("ascii"),
            }
        )
        prompt = caption or text or "Describe what you see in this image and help me with it."
        return prompt, media_parts, False

    voice = msg.get("voice") or msg.get("audio")
    if voice:
        is_voice = True
        mime = str(voice.get("mime_type") or "audio/ogg").strip()
        raw = download_telegram_file(env, str(voice.get("file_id", "")))
        media_parts.append(
            {
                "mime_type": mime,
                "data_b64": base64.b64encode(raw).decode("ascii"),
            }
        )
        prompt = (
            caption
            or text
            or "Listen carefully to the attached voice message from the user and carry out their request or answer their question."
        )
        return prompt, media_parts, True

    return text, [], False


def summarize_for_voice(env: dict[str, str], reply_text: str) -> str:
    clean = strip_markdown(reply_text).strip()
    if not clean:
        return "Done."
    has_list = bool(re.search(r"^\s*(?:[-*]|\d+\.|A\d+\.)\s+", clean, flags=re.MULTILINE))
    if len(clean) <= 180 and "\n" not in clean and not has_list:
        return clean
    prompt = (
        "Write ONE short, natural spoken sentence (max 25 words, plain text, no lists, no URLs) "
        "introducing or summarizing this assistant reply so the user can check the full details in text below.\n\n"
        f"Reply:\n{clean[:1500]}"
    )
    summary = strip_markdown(call_llm(env, prompt)).strip()
    if not summary or summary.startswith("[LLM"):
        first_line = clean.splitlines()[0][:120]
        return first_line or "Here are the details in text."
    return summary[:300]


def synthesize_speech_ogg(env: dict[str, str], text: str) -> bytes:
    clean = (text or "").strip()
    if not clean:
        raise ValueError("Empty TTS text")
    voice_name = (env.get("TTS_VOICE") or DEFAULT_TTS_VOICE).strip()
    lang_code = (env.get("TTS_LANG") or DEFAULT_TTS_LANG).strip()
    token = get_access_token(env)
    payload = json.dumps(
        {
            "input": {"text": clean[:400]},
            "voice": {"languageCode": lang_code, "name": voice_name},
            "audioConfig": {"audioEncoding": "OGG_OPUS"},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        TTS_SYNTH_URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8")[:250]
        except Exception:
            pass
        raise RuntimeError(f"Cloud TTS HTTP {exc.code}: {detail or exc.reason}") from exc

    b64 = data.get("audioContent") or ""
    if not b64:
        raise RuntimeError("Cloud TTS returned empty audioContent")
    return base64.b64decode(b64)


def send_telegram_voice(
    env: dict[str, str],
    ogg_bytes: bytes,
    caption: str = "",
    chat_id: str | None = None,
    session_id: str | None = None,
) -> None:
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    target_chat = (chat_id or env.get("TELEGRAM_CHAT_ID", "")).strip()
    if not token or not target_chat or not ogg_bytes:
        return
    boundary = f"----agentboundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    def _add_field(name: str, value: str) -> None:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )

    _add_field("chat_id", str(int(target_chat)))
    if caption:
        _add_field("caption", caption[:1000])

    chunks.append(
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="voice"; filename="reply.ogg"\r\n'
            "Content-Type: audio/ogg\r\n\r\n"
        ).encode("utf-8")
        + ogg_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    body = b"".join(chunks)
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendVoice",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        cap_preview = " ".join((caption or "").split())[:120]
        log.info(
            "tg out_voice session=%s chat=%s bytes=%s caption=%r",
            session_id or "-",
            target_chat,
            len(ogg_bytes),
            cap_preview,
        )
    except Exception as exc:
        log.warning("tg sendVoice failed: %s", exc)
