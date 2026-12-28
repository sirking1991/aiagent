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
    ]
)


def search_places_raw(
    env: dict[str, str], query: str, limit: int = 5
) -> list[dict]:
    clean_query = query.strip()
    if not clean_query:
        return []
    count = max(1, min(int(limit or 5), 10))
    token = get_access_token(env)
    payload = json.dumps(
        {"textQuery": clean_query, "maxResultCount": count}
    ).encode("utf-8")
    req = urllib.request.Request(
        PLACES_SEARCH_URL,
        data=payload,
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

    return list(data.get("places") or [])


def format_places_plain(places: list[dict], query: str = "") -> str:
    if not places:
        return f"No places found for: {query}" if query else "No places found."
    lines: list[str] = []
    for p in places:
        name = ((p.get("displayName") or {}).get("text") or "Unnamed").strip()
        addr = (p.get("formattedAddress") or "").strip()
        phone = (p.get("nationalPhoneNumber") or "").strip()
        rating = p.get("rating")
        rating_count = p.get("userRatingCount")
        website = (p.get("websiteUri") or "").strip()
        maps_url = (p.get("googleMapsUri") or "").strip()

        header = f"- {name}"
        if rating is not None:
            if rating_count:
                header += f" (rating {rating}/5, {rating_count} reviews)"
            else:
                header += f" (rating {rating}/5)"
        lines.append(header)
        if addr:
            lines.append(f"  Address: {addr}")
        if phone:
            lines.append(f"  Phone: {phone}")
        if website:
            lines.append(f"  Website: {website}")
        if maps_url:
            lines.append(f"  Map: {maps_url}")
    return "\n".join(lines)


def search_places_sync(
    env: dict[str, str], query: str, limit: int = 5
) -> str:
    places = search_places_raw(env, query, limit=limit)
    return format_places_plain(places, query=query)
