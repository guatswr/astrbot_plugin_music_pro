"""Extract NetEase song IDs from OneBot cards without visiting shared URLs."""

import json
import re
from urllib.parse import parse_qs, urlsplit


def _song_id(value: object) -> int | None:
    if isinstance(value, (str, int)) and re.fullmatch(r"[1-9][0-9]{0,17}", str(value)):
        return int(value)
    return None


def _jump_id(url: object) -> int | None:
    if not isinstance(url, str):
        return None
    try:
        link = urlsplit(url)
        if link.scheme not in ("http", "https") or link.hostname not in (
            "music.163.com", "y.music.163.com", "www.music.163.com",
        ):
            return None
        if link.fragment.startswith("/"):
            link = urlsplit(link.fragment)
        if link.path.rstrip("/") in ("/song", "/m/song"):
            return _song_id(parse_qs(link.query).get("id", [None])[0])
        match = re.fullmatch(r"/(?:m/)?song/([0-9]+)/?", link.path)
        return _song_id(match[1]) if match else None
    except ValueError:
        return None


def parse_music_card(kind: str, payload: object) -> dict | None:
    """Accept native music segments or Ark music metadata, never plain text."""
    if kind == "music" and isinstance(payload, dict):
        song_id = _song_id(payload.get("id"))
        if payload.get("type") == "163" and song_id:
            return {"id": song_id, "name": "网易云音乐", "artist": str(song_id)}
    if kind != "json":
        return None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError):
            return None
    meta = payload.get("meta") if isinstance(payload, dict) else None
    music = meta.get("music") if isinstance(meta, dict) else None
    if not isinstance(music, dict):
        return None
    song_id = _jump_id(music.get("jumpUrl") or music.get("jump_url"))
    if not song_id:
        return None
    name, artist = music.get("title"), music.get("desc")
    return {
        "id": song_id,
        "name": name if isinstance(name, str) and name.strip() else "网易云音乐",
        "artist": artist if isinstance(artist, str) and artist.strip() else str(song_id),
    }


def parse_music_link(text: object) -> dict | None:
    """Find a NetEase single-song URL in plain text, without opening it."""
    if not isinstance(text, str):
        return None
    for match in re.finditer(
        r"https?://(?:[A-Za-z0-9-]+\.)?music\.163\.com/[^\s<>\"']+", text[:4000]
    ):
        song_id = _jump_id(match[0].rstrip(")）]】,，.。!！"))
        if song_id:
            return {
                "id": song_id,
                "name": "网易云音乐",
                "artist": str(song_id),
                "source": "link",
            }
    return None
