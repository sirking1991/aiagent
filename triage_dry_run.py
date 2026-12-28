import base64
import json
import os
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path

BASE = Path.home() / "agent"
env = {}
for line in (BASE / ".env").read_text().splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")

tok_path = Path(env["GMAIL_TOKEN_JSON"])
tok = json.loads(tok_path.read_text())

if tok.get("refresh_token"):
    body = urllib.parse.urlencode({
        "client_id": env["GOOGLE_CLIENT_ID"],
        "client_secret": env["GOOGLE_CLIENT_SECRET"],
        "refresh_token": tok["refresh_token"],
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=body, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        ref = json.loads(r.read().decode())
    tok["access_token"] = ref["access_token"]
    tok["expires_at"] = int(time.time()) + int(ref.get("expires_in", 3600))
    tok_path.write_text(json.dumps(tok))

headers = {"Authorization": f"Bearer {tok['access_token']}"}
q = urllib.parse.quote("is:unread -label:AI_TRIAGED")
with urllib.request.urlopen(
    urllib.request.Request(f"https://gmail.googleapis.com/gmail/v1/users/me/messages?q={q}&maxResults=3", headers=headers),
    timeout=20,
) as r:
    msgs = json.loads(r.read().decode()).get("messages", [])

print(f"Found {len(msgs)} candidate unread message(s).")
for m in msgs:
    mid = m["id"]
    url = f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{mid}?format=metadata&metadataHeaders=From&metadataHeaders=Subject"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
        data = json.loads(r.read().decode())
    hdrs = {h["name"].lower(): h["value"] for h in data.get("payload", {}).get("headers", [])}
    print(f"- {mid}: From={hdrs.get('from','')} | Subject={hdrs.get('subject','')} | Snippet={data.get('snippet','')[:120]}")
