import sqlite3
import time
import urllib.error
import urllib.request

from db import get_endpoint_state, upsert_endpoint_state


def check_endpoints_sync(env: dict[str, str], conn: sqlite3.Connection) -> list[str]:
    urls = [u.strip() for u in env.get("WATCH_URLS", "").split(",") if u.strip()]
    alerts: list[str] = []
    now = int(time.time())

    for url in urls:
        ok = 0
        status_label = "ERR"
        try:
            req = urllib.request.Request(
                url,
                method="HEAD",
                headers={"User-Agent": "j6-agent/1.0"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                ok = 1 if 200 <= resp.status < 400 else 0
                status_label = str(resp.status)
        except urllib.error.HTTPError as exc:
            status_label = str(exc.code)
        except Exception:
            status_label = "DOWN"

        prev_ok, last_alert = get_endpoint_state(conn, url)
        if ok == 0 and (prev_ok == 1 or now - last_alert > 3600):
            alerts.append(f"{url} -> {status_label}")
            last_alert = now

        upsert_endpoint_state(conn, url, ok, last_alert)
    return alerts
