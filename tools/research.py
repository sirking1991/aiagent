import json
import urllib.error
import urllib.request

from gmail_client import get_access_token

PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_FIELD_MASK = ",".join(
    [
        "places.displayName",
        "places.formattedAddress",
        "places.nationalPhoneNumber",
        "places.rating",
        "places.userRatingCount",
        "places.websiteUri",
        "places.googleMapsUri",
        "nextPageToken",
    ]
)


def search_places_raw(
    env: dict[str, str], query: str, limit: int = 20
) -> list[dict]:
    clean_query = query.strip()
    if not clean_query:
        return []
    target = max(1, min(int(limit or 20), 60))
    token = get_access_token(env)
    results: list[dict] = []
    page_token: str | None = None

    while len(results) < target:
        page_size = min(20, target - len(results))
        body: dict = {"textQuery": clean_query, "pageSize": page_size}
        if page_token:
            body["pageToken"] = page_token
        req = urllib.request.Request(
            PLACES_SEARCH_URL,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "X-Goog-FieldMask": PLACES_FIELD_MASK,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8")[:300]
            except Exception:
                pass
            raise RuntimeError(f"Places API HTTP {exc.code}: {detail or exc.reason}") from exc

        batch = list(data.get("places") or [])
        if not batch:
            break
        results.extend(batch)
        page_token = data.get("nextPageToken")
        if not page_token:
            break

    return results[:target]


def places_to_records(places: list[dict]) -> list[dict]:
    records: list[dict] = []
    for p in places:
        records.append(
            {
                "name": ((p.get("displayName") or {}).get("text") or "Unnamed").strip(),
                "rating": p.get("rating") if p.get("rating") is not None else "",
                "reviews": p.get("userRatingCount") if p.get("userRatingCount") is not None else "",
                "address": (p.get("formattedAddress") or "").strip(),
                "phone": (p.get("nationalPhoneNumber") or "").strip(),
                "website": (p.get("websiteUri") or "").strip(),
                "maps_url": (p.get("googleMapsUri") or "").strip(),
            }
        )
    return records


def format_places_plain(places: list[dict], query: str = "") -> str:
    if not places:
        return f"No places found for: {query}" if query else "No places found."
    records = places_to_records(places)
    lines: list[str] = [f"Found {len(records)} place(s) for '{query}':" if query else f"Found {len(records)} place(s):"]
    for idx, r in enumerate(records, start=1):
        header = f"{idx}. {r['name']}"
        if r["rating"] != "":
            if r["reviews"] != "":
                header += f" (rating {r['rating']}/5, {r['reviews']} reviews)"
            else:
                header += f" (rating {r['rating']}/5)"
        lines.append(header)
        if r["address"]:
            lines.append(f"   Address: {r['address']}")
        if r["phone"]:
            lines.append(f"   Phone: {r['phone']}")
        if r["website"]:
            lines.append(f"   Website: {r['website']}")
        if r["maps_url"]:
            lines.append(f"   Map: {r['maps_url']}")
    return "\n".join(lines)


def search_places_sync(
    env: dict[str, str], query: str, limit: int = 20
) -> str:
    places = search_places_raw(env, query, limit=limit)
    return format_places_plain(places, query=query)
