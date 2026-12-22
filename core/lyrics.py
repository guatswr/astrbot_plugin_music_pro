"""Parse NetEase LRC responses and build one bounded group lyric message."""

import re
from bisect import bisect_left
from dataclasses import dataclass
from math import ceil

ALIGN_TOLERANCE_MS = 200
LINE_CHAR_LIMIT = 100
TITLE_CHAR_LIMIT = 40
PARTIAL_MESSAGE_LIMIT = 500
FULL_MESSAGE_LIMIT = 1500
FULL_MAX_LINES = 200
NODE_LINES = 6
NODE_TARGET = 20
NODE_CHAR_LIMIT = 450

_TIMESTAMP = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_METADATA_TAG = re.compile(r"^\[[A-Za-z][A-Za-z0-9_-]*:[^\]]*\]")
_CREDIT = re.compile(
    r"^(作词|作曲|编曲|制作人|制作|混音|母带|监制|录音|演唱|词|曲|"
    r"lyrics?|composer|arranger|producer)\s*[:：]",
    re.IGNORECASE,
)
_PURE_MUSIC = re.compile(r"纯音乐|没有填词|暂无歌词|无歌词|请欣赏")


@dataclass(frozen=True)
class LyricLine:
    time_ms: int | None
    text: str
    translation: str = ""
    roman: str = ""


@dataclass(frozen=True)
class Lyrics:
    lines: tuple[LyricLine, ...] = ()
    instrumental: bool = False


def _parse_lrc(text) -> list[tuple[int | None, str]]:
    """Return (timestamp, text) pairs, dropping blanks, tags and credits."""
    if not isinstance(text, str):
        return []
    entries: list[tuple[int | None, str]] = []
    for raw in text.replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line or line.startswith("{"):
            continue
        stamps: list[int] = []
        rest = line
        while True:
            match = _TIMESTAMP.match(rest)
            if not match:
                break
            minutes, seconds, fraction = match.groups()
            millis = int((fraction or "0").ljust(3, "0")[:3])
            stamps.append((int(minutes) * 60 + int(seconds)) * 1000 + millis)
            rest = rest[match.end():]
        if not stamps and _METADATA_TAG.match(line):
            continue
        body = " ".join(rest.split())
        if not body or _CREDIT.match(body):
            continue
        if not stamps:
            entries.append((None, body))
        entries.extend((stamp, body) for stamp in stamps)
    if all(stamp is not None for stamp, _ in entries):
        entries.sort(key=lambda item: item[0])
    return entries


def _timeline(entries: list[tuple[int | None, str]]) -> tuple[list[int], list[str]]:
    pairs = sorted(
        (stamp, body) for stamp, body in entries if stamp is not None
    )
    return [stamp for stamp, _ in pairs], [body for _, body in pairs]


def _match(times: list[int], texts: list[str], used: set[int], stamp: int | None) -> str:
    """Pick the nearest same-timeline line; never force a mismatch."""
    if stamp is None or not times:
        return ""
    index = bisect_left(times, stamp)
    best = None
    for candidate in (index - 1, index):
        if 0 <= candidate < len(times) and candidate not in used:
            gap = abs(times[candidate] - stamp)
            if gap <= ALIGN_TOLERANCE_MS and (best is None or gap < best[0]):
                best = (gap, candidate)
    if best is None:
        return ""
    used.add(best[1])
    return texts[best[1]]


def _text_of(data, key: str) -> str:
    block = data.get(key) if isinstance(data, dict) else None
    value = block.get("lyric") if isinstance(block, dict) else None
    return value if isinstance(value, str) else ""


def parse_lyrics(data) -> Lyrics | None:
    """Parse a lyric response; ``None`` means no usable original text.

    Only lrc/tlyric/romalrc are read. ``yrc`` is word-level and is not LRC.
    """
    if not isinstance(data, dict) or data.get("code", 200) != 200:
        return None
    if data.get("pureMusic") is True:
        return Lyrics(instrumental=True)
    if data.get("nolyric") is True or data.get("uncollected") is True:
        return None
    original = _parse_lrc(_text_of(data, "lrc"))
    if not original:
        return None
    if len(original) <= 3 and any(_PURE_MUSIC.search(body) for _, body in original):
        return Lyrics(instrumental=True)
    trans = _timeline(_parse_lrc(_text_of(data, "tlyric")))
    roman = _timeline(_parse_lrc(_text_of(data, "romalrc")))
    used_trans: set[int] = set()
    used_roman: set[int] = set()
    lines = []
    for stamp, body in original:
        translation = _match(*trans, used_trans, stamp)
        romanized = _match(*roman, used_roman, stamp)
        lines.append(LyricLine(
            stamp,
            body,
            "" if translation == body else translation,
            "" if romanized == body else romanized,
        ))
    return Lyrics(tuple(lines))


def _clip(text: str, limit: int = LINE_CHAR_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_lyrics_message(
    title: str,
    song_id: int | str,
    lyrics: Lyrics,
    *,
    max_lines: int = 4,
    full: bool = False,
    romaji: bool = False,
) -> str:
    """Build a single capped message; excess is cut, never split or filed."""
    if not lyrics.lines or lyrics.instrumental:
        return ""
    header = f"《{_clip(' '.join(str(title).split()), TITLE_CHAR_LIMIT)}》· 歌词"
    footer = f"https://music.163.com/song?id={song_id}"
    line_cap = FULL_MAX_LINES if full else max(1, min(int(max_lines), 10))
    char_cap = FULL_MESSAGE_LIMIT if full else PARTIAL_MESSAGE_LIMIT
    budget = char_cap - len(header) - len(footer) - 8
    blocks: list[str] = []
    truncated = False
    for line in lyrics.lines:
        parts = [_clip(line.text)]
        if romaji and line.roman:
            parts.append(_clip(line.roman))
        if line.translation:
            parts.append(_clip(line.translation))
        block = "\n".join(parts)
        if len(blocks) >= line_cap or len(block) + 1 > budget:
            truncated = True
            break
        budget -= len(block) + 1
        blocks.append(block)
    if not blocks:
        return ""
    return "\n".join([header, *blocks, *(["……"] if truncated else []), footer])


def format_lyrics_nodes(
    title: str,
    song_id: int | str,
    lyrics: Lyrics,
    *,
    max_lines: int = 4,
    full: bool = False,
    romaji: bool = False,
    per_node: int | None = None,
) -> list[str]:
    """Keep aligned lines together and batch longer songs into fewer nodes."""
    if not lyrics.lines or lyrics.instrumental:
        return []
    line_cap = FULL_MAX_LINES if full else max(1, min(int(max_lines), 10))
    lines = lyrics.lines[:line_cap]
    paired = any(line.translation or (romaji and line.roman) for line in lines)
    if per_node is None:
        per_node = NODE_LINES
        if paired:
            per_node = 1 if len(lines) <= 10 else max(2, ceil(len(lines) / NODE_TARGET))
    per_node = max(1, per_node)
    separator = "\n\n" if paired else "\n"
    header = f"《{_clip(' '.join(str(title).split()), TITLE_CHAR_LIMIT)}》· 歌词"
    footer = f"https://music.163.com/song?id={song_id}"
    if len(lyrics.lines) > line_cap:
        footer = "……\n" + footer

    nodes: list[str] = []
    current: list[str] = []
    for index, line in enumerate(lines):
        parts = [_clip(line.text)]
        if romaji and line.roman:
            parts.append(_clip(line.roman))
        if line.translation:
            parts.append(_clip(line.translation))
        block = "\n".join(parts)
        if index == 0:
            block = header + separator + block
        if index == len(lines) - 1:
            block += separator + footer
        if current and (
            len(current) >= per_node
            or len(separator.join([*current, block])) > NODE_CHAR_LIMIT
        ):
            nodes.append(separator.join(current))
            current = []
        current.append(block)
    nodes.append(separator.join(current))
    return nodes
