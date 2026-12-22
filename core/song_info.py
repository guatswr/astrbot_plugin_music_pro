"""Extract only track-level facts from NetEase detail and wiki responses."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit


def _text(value: object) -> str:
    return " ".join(value[:500].split()) if isinstance(value, str) else ""


def _obj(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(value: object) -> list[dict]:
    return [item for item in value[:100] if isinstance(item, dict)] if isinstance(value, list) else []


def _title(row: dict) -> str:
    return _text(_obj(_obj(row.get("uiElement")).get("mainTitle")).get("title"))


def _genres(summary: dict) -> str:
    names = []
    for block in _rows(summary.get("blocks")):
        if block.get("code") != "SONG_PLAY_ABOUT_SONG_BASIC":
            continue
        for item in _rows(block.get("creatives")):
            if _title(item) == "曲风":
                names.extend(_title(r) for r in _rows(item.get("resources")))
    return " / ".join(dict.fromkeys(filter(None, names)))


def _basic(wiki: dict) -> dict:
    for outer in _rows(wiki.get("blocks")):
        for block in _rows(_obj(outer.get("rnData")).get("blocks")):
            info = _obj(block.get("blockInfo"))
            fields = {
                _text(row.get("title")): row.get("content")
                for row in _rows(info.get("wikiSubElementVos"))
            }
            label = _text(info.get("title")) or _text(block.get("title"))
            if "基本信息" in label or (
                not label and fields.keys() & {"语种", "发行时间", "曲风"}
            ):
                return fields
    return {}


def _credits(data: dict) -> tuple[tuple[str, str], ...]:
    by_role = {}
    for item in _rows(data.get("songCreatorsRoleVos")):
        role = _text(item.get("roleName"))
        if role:
            names = by_role.setdefault(role, [])
            for creator in _rows(item.get("creatorMetaVOS")):
                name = _text(creator.get("artistName"))
                if name and name not in names:
                    names.append(name)
    grouped = {}
    for role, artists in by_role.items():
        if artists:
            grouped.setdefault(" / ".join(artists), []).append(role)
    return tuple(("、".join(roles), names) for names, roles in grouped.items())[:6]


def lyric_types(data: dict) -> tuple[str, ...]:
    """Check for real lines, ignoring metadata, empty timestamps and placeholders."""
    labels = []
    for key, label in (
        ("lrc", "原文"), ("tlyric", "翻译"), ("romalrc", "转写"),
        ("yrc", "逐字"), ("ytlrc", "逐字翻译"), ("yromalrc", "逐字转写"),
    ):
        value = _obj(data.get(key)).get("lyric")
        if not isinstance(value, str):
            continue
        for line in value[:100000].splitlines():
            line = line.strip()
            if not line or line.startswith(("{", "[ar:", "[ti:", "[by:", "[al:")):
                continue
            if key.startswith("y"):
                if not re.search(r"\[\d+,\d+\]\(\d+,\d+,\d+\)\S", line):
                    continue
            else:
                line = re.sub(r"^(?:\[[^\]]*\]\s*)+", "", line)
                if not line or "纯音乐" in line or "暂无歌词" in line:
                    continue
            labels.append(label)
            break
    return tuple(labels)


def _date(value: object, timestamp: object) -> str:
    try:
        return date.fromisoformat(_text(value)).isoformat()
    except ValueError:
        pass
    if type(timestamp) is int and 0 < timestamp < 4102444800000:
        return datetime.fromtimestamp(
            timestamp / 1000, timezone(timedelta(hours=8))
        ).date().isoformat()
    return ""


@dataclass(frozen=True)
class SongInfo:
    song_id: int
    title: str
    artist: str
    album: str = ""
    cover: str = ""
    duration: int = 0
    released: str = ""
    language: str = ""
    genre: str = ""
    bpm: float = 0
    credits: tuple[tuple[str, str], ...] = ()
    lyrics: tuple[str, ...] = ()
    popularity: int | None = None
    comments: int | None = None
    mv: bool = False
    chorus: tuple[int, int] | None = None
    hot_comment: str = ""
    hot_comment_user: str = ""
    hot_comment_likes: int = 0


def _hot_comment(response: object) -> tuple[str, str, int]:
    """Pick the most liked public comment from the first comment page."""
    best = ("", "", -1)
    for item in _rows(_obj(response).get("hotComments")):
        content = _text(item.get("content"))
        likes = item.get("likedCount")
        likes = likes if type(likes) is int and likes >= 0 else 0
        if content and likes > best[2]:
            best = (content, _text(_obj(item.get("user")).get("nickname")), likes)
    return (best[0], best[1], max(best[2], 0)) if best[0] else ("", "", 0)


def parse_song_info(song_id: int, responses: dict) -> SongInfo | None:
    """Require matching detail. Missing optional endpoints simply omit fields."""
    detail = _obj(responses.get("song/detail"))
    track = next((s for s in _rows(detail.get("songs"))
                  if str(s.get("id")) == str(song_id)), {})
    title = _text(track.get("name"))
    if not title:
        return None

    def data(key: str) -> dict:
        return _obj(_obj(responses.get(key)).get("data"))

    album = _obj(track.get("al"))
    cover = _text(album.get("picUrl"))
    try:
        link = urlsplit(cover)
        host = link.hostname or ""
        if link.scheme not in ("http", "https") or not re.fullmatch(
            r"p[0-9]+[a-z]*\.music\.126\.net", host
        ) or link.netloc != host:
            cover = ""
    except ValueError:
        cover = ""
    fields = _basic(data("song/wiki/info"))
    try:
        bpm = float(str(fields.get("BPM")))
    except ValueError:
        bpm = 0
    duration, pop, mv = track.get("dt"), track.get("pop"), track.get("mv")
    comments = _obj(responses.get("comment/music")).get("total")
    chorus = None
    if type(duration) is int and 0 < duration < 86400000:
        for section in _rows(_obj(responses.get("song/chorus")).get("data")):
            start, end = section.get("startTime"), section.get("endTime")
            if type(start) is int and type(end) is int and 0 <= start < end <= duration:
                if end - start >= 1000:
                    chorus = start // 1000, end // 1000
                    break
    hot = _hot_comment(responses.get("comment/music"))
    return SongInfo(
        song_id=song_id, title=title,
        artist=" / ".join(filter(None, (_text(a.get("name")) for a in _rows(track.get("ar"))))),
        album=_text(album.get("name")), cover=cover,
        duration=duration // 1000 if type(duration) is int and 0 < duration < 86400000 else 0,
        released=_date(fields.get("发行时间"), track.get("publishTime")),
        language=_text(fields.get("语种")), genre=_genres(data("song/wiki/summary")),
        bpm=bpm if 1 <= bpm <= 999 else 0,
        credits=_credits(data("song/creators")),
        lyrics=lyric_types(_obj(responses.get("lyric/new"))),
        popularity=pop if type(pop) is int and 0 <= pop <= 100 else None,
        comments=comments if type(comments) is int and comments >= 0 else None,
        mv=type(mv) is int and mv > 0,
        chorus=chorus,
        hot_comment=hot[0], hot_comment_user=hot[1], hot_comment_likes=hot[2],
    )
