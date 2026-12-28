"""
Online music search service.

Uses only stdlib (urllib) — zero new dependencies. Provider chain:
1. Audius (free API, no key needed) — primary
2. Archive.org (public metadata API, no key needed) — fallback

Each provider returns a list of dicts:
{"title", "artist", "duration_s", "source", "url", "page_url", "provider", "provider_id"}
"""
import json
import urllib.parse
import urllib.request
from typing import List, Optional

TIMEOUT = 20  # seconds
USER_AGENT = "MemoriesApp/1.0"
MAX_SEARCH_BYTES = 2_000_000


def _http_get_json(url: str, params: Optional[dict] = None):
    """GET a URL with a browser-ish UA and return parsed JSON (stdlib only)."""
    if params:
        parts = []
        for k, v in params.items():
            if isinstance(v, (list, tuple)):
                parts.extend((k, str(item)) for item in v)
            else:
                parts.append((k, str(v)))
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(parts)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        data = resp.read(MAX_SEARCH_BYTES)
    return json.loads(data.decode("utf-8", errors="replace"))


def search_audius(query: str, limit: int = 20) -> List[dict]:
    """Search Audius discovery node. Returns streamable tracks."""
    data = _http_get_json(
        "https://discoveryprovider.audius.co/v1/tracks/search",
        params={"query": query, "app_name": "memories-app", "limit": limit},
    )
    results = []
    for t in data.get("data", []):
        if not t.get("is_streamable"):
            continue
        artists = t.get("artists") or ([t["user"]] if t.get("user") else [])
        artist = ", ".join(a.get("name", "") for a in artists if a.get("name"))
        results.append({
            "title": t.get("title") or "",
            "artist": artist,
            "duration_s": t.get("duration"),
            "source": "online",
            "url": f"https://discoveryprovider.audius.co/v1/tracks/{t['id']}/stream",
            "page_url": t.get("permalink"),
            "provider": "audius",
            "provider_id": t.get("id"),
        })
    return results


def search_archive(query: str, limit: int = 10) -> List[dict]:
    """Search Archive.org audio items, then resolve one mp3 per item."""
    q = f"mediatype:audio AND ({query})"
    data = _http_get_json(
        "https://archive.org/advancedsearch.php",
        params={
            "q": q,
            "fl[]": ["identifier", "title", "creator"],
            "rows": limit,
            "output": "json",
        },
    )
    results = []
    for doc in data.get("response", {}).get("docs", []):
        ident = doc.get("identifier")
        if not ident:
            continue
        try:
            meta = _http_get_json(f"https://archive.org/metadata/{ident}")
            server = meta.get("server") or "archive.org"
            mp3 = None
            for f in meta.get("files", []):
                name = f.get("name", "")
                fmt = (f.get("format") or "").lower()
                if name.lower().endswith(".mp3") and fmt in ("vbr mp3", "mp3", "128mp3", "64mp3", "derivative"):
                    mp3 = f
                    break
            if not mp3:
                continue
            results.append({
                "title": doc.get("title") or ident,
                "artist": doc.get("creator") or "Archive.org",
                "duration_s": None,
                "source": "online",
                "url": f"https://{server}{meta.get('dir', '')}/{urllib.parse.quote(mp3['name'])}",
                "page_url": f"https://archive.org/details/{ident}",
                "provider": "archive",
                "provider_id": ident,
            })
        except Exception:
            continue  # one bad item must not kill the whole search
    return results


def search_online(query: str, limit: int = 20) -> List[dict]:
    """Search online music with provider fallback chain."""
    errors = []
    for provider in (search_audius, search_archive):
        try:
            results = provider(query, limit)
            if results:
                return results
            errors.append(f"{provider.__name__}: 0 results")
        except Exception as e:
            errors.append(f"{provider.__name__}: {type(e).__name__}: {e}")
    if errors:
        raise RuntimeError("Toate sursele online au esuat: " + " | ".join(errors))
    return []
