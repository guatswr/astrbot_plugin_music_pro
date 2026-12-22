"""Render a compact listening guide locally, without uploading user data."""

from functools import lru_cache
from io import BytesIO
from math import cos, hypot, pi
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from .song_info import SongInfo


ASSETS = Path(__file__).resolve().parents[1] / "assets"
FONT = ASSETS / "fonts/DroidSansFallback.ttf"
INK = "#1B3237"
HEAD_INK = "#1A3136"
PAPER = "#FBF7F1"
CORAL = "#E66A4E"
MUTED = "#6D7E82"
MAST_BG, MAST_LINE, MAST_MUTED = "#CFDEDE", "#BACCCC", "#6D8488"
HERO_BG, HERO_SUB, TRACK_BG = "#DDE8E7", "#3F5B60", "#B8C9C9"
BPM_BG, BPM_LINE, ROW_LINE = "#F1E6D6", "#B5AEA2", "#E6DDD0"
MAST_H = 84
RECORD_DY = 10
WIDTH = 1000


def _clock(seconds: int) -> str:
    return f"{seconds // 60:02}:{seconds % 60:02}"


def _likes(count: int) -> str:
    return f"{count} 赞" if count < 10000 else f"{count / 10000:.1f} 万赞"


def _two_lines(text: str, size: int, width: int) -> tuple[str, str]:
    """Wrap into two lines; hide whatever does not fit behind an ellipsis."""
    font = _font(size)
    cut = len(text)
    while cut and font.getlength(text[:cut]) > width:
        cut -= 1
    return text[:cut], (_fit(text[cut:], size, width) if text[cut:] else "")


def _listening_tip(info: SongInfo) -> tuple[str, str] | None:
    """Keep explanations tied to known attributes, without guessing the song's story."""
    if "歌声合成" in info.genre:
        return (
            "歌声合成",
            "创作者用音符和歌词控制合成歌声。听一听长音的尾部，"
            "你能分辨出音高的滑动和颤动吗？",
        )
    if info.chorus:
        return (
            "听辨副歌",
            f"从 {_clock(max(0, info.chorus[0] - 10))} 开始听，"
            "对比进入副歌前后的旋律和伴奏。哪些声音留了下来，哪些刚刚加入？",
        )
    if "纯音乐" in info.language:
        return (
            "追踪主旋律",
            "试着哼出最容易记住的一小段旋律。它再次出现时，"
            "留意演奏它的乐器和背后的节奏有没有变化。",
        )
    if any("编曲" in role for role, _ in info.credits):
        return (
            "编曲在做什么？",
            "同一段旋律可以配上不同的节奏与乐器。第二遍听时，"
            "暂时放下主旋律，跟着低音走一遍，听听它如何衬托旋律。",
        )
    if "逐字" in info.lyrics:
        return (
            "逐字歌词",
            "普通时间轴标出每句的起点，逐字时间轴还能标出字词的时长。"
            "试试找出一句里唱得最久的字。",
        )
    return None


@lru_cache(maxsize=20)
def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT), size)


def _fit(text: str, size: int, width: int) -> str:
    font = _font(size)
    if font.getlength(text) <= width:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if font.getlength(text[:mid] + "…") <= width:
            low = mid
        else:
            high = mid - 1
    return text[:low] + "…"


@lru_cache(maxsize=1)
def _vinyl() -> Image.Image:
    """Cache the grooves and two opposing reflections separately from album art."""
    disc = Image.new("RGBA", (396, 396))
    ImageDraw.Draw(disc).ellipse((23, 31, 373, 381), fill=(26, 49, 54, 40))
    disc = disc.filter(ImageFilter.GaussianBlur(9))
    pixels = disc.load()
    for y in range(22, 374):
        for x in range(22, 374):
            dx, dy = x - 197.5, y - 197.5
            radius = hypot(dx, dy)
            if radius >= 176 or radius < 115:
                continue
            light = ((dx - dy) / (1.414214 * radius)) ** 6
            groove = cos(2 * pi * radius / 3.4)
            value = int(13 + 47 * light + (4 + 3 * light) * groove)
            if radius >= 172:
                value = int(6 + (35 + 65 * light) * (1 - abs(radius - 174) / 2))
            elif radius < 121:
                value = int(5 + 10 * light)
            alpha = int(min(1, 176 - radius) * 255)
            pixels[x, y] = (value, value, value + 2, alpha)
    return disc


def _sleeve(art: bytes) -> Image.Image:
    if art:
        try:
            with Image.open(BytesIO(art), formats=("JPEG", "PNG", "WEBP")) as cover:
                if cover.width * cover.height <= 4000000:
                    return ImageOps.fit(cover.convert("RGB"), (236, 236), Image.Resampling.LANCZOS)
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    with Image.open(ASSETS / "fallback_cover.png") as fallback:
        return ImageOps.fit(fallback.convert("RGB"), (236, 236), Image.Resampling.LANCZOS)


def _record(pic: Image.Image, art: bytes) -> None:
    disc = _vinyl()
    pic.paste(disc, (33, 78 + RECORD_DY), disc)
    mask = Image.new("L", (944, 944))
    ImageDraw.Draw(mask).ellipse((0, 0, 943, 943), fill=255)
    mask = mask.resize((236, 236), Image.Resampling.LANCZOS)
    pic.paste(_sleeve(art), (113, 158 + RECORD_DY), mask)


def render_poster(info: SongInfo, art: bytes = b"", audio: str = "") -> bytes:
    """Build one image, removing absent facts and shortening long credit lists."""
    facts = [
        ("专辑", info.album), ("发行日期", info.released),
        ("曲风", info.genre), ("语种", info.language),
        *info.credits, ("歌词版本", "  /  ".join(info.lyrics)),
        ("本次下载", audio),
    ]
    if info.chorus:
        start, end = info.chorus
        facts.insert(4, ("副歌片段", f"{_clock(start)}  –  {_clock(end)}"))
    stats = []
    if info.popularity is not None:
        stats.append(f"热度 {info.popularity}")
    if info.comments is not None:
        stats.append(f"{info.comments:,} 条评论")
    if info.mv:
        stats.append("有 MV")
    if stats:
        facts.append(("网易云", "   ·   ".join(stats)))
    rows = [(k, v) for k, v in facts if v]
    y = 484 + (226 if info.bpm else 0)
    if info.hot_comment:
        user = _fit(info.hot_comment_user, 33, 430) if info.hot_comment_user else ""
        tip = (
            "热门评论" + (f"   /   {user}" if user else ""),
            info.hot_comment,
            _likes(info.hot_comment_likes) if info.hot_comment_likes else "",
        )
    else:
        guide = _listening_tip(info)
        tip = ("听听看   /   " + guide[0], guide[1], "") if guide else None
    height = y + len(rows) * 76 + 130 + (195 if tip else 0)
    pic = Image.new("RGB", (WIDTH, height), PAPER)
    draw = ImageDraw.Draw(pic)

    def text(x, y, value, size, color=INK, stroke=0, anchor="lm"):
        draw.text((x, y), value, font=_font(size), fill=color,
                  stroke_width=stroke, anchor=anchor)

    draw.rectangle((0, 0, WIDTH, 483), HERO_BG)
    draw.rectangle((0, 0, WIDTH, MAST_H - 1), MAST_BG)
    draw.line((0, MAST_H - 1, WIDTH, MAST_H - 1), MAST_LINE, 1)
    for i, h in enumerate((7, 15, 22, 11, 17, 6)):
        x = 51 + i * 10
        draw.rounded_rectangle((x, 42-h, x+5, 42+h), 3, CORAL)
    text(133, 41, "ATRI   /   听歌手册", 34, HEAD_INK, 1)
    text(950, 41, f"TRACK   {info.song_id}", 26, MAST_MUTED, anchor="rm")
    _record(pic, art)
    if info.duration:
        text(462, 143, _clock(info.duration), 36, HERO_SUB, 1)
        draw.line((595, 144, 950, 144), TRACK_BG, 5)
        if info.chorus:
            a, b = (595 + round(t / info.duration * 355) for t in info.chorus)
            draw.line((a, 144, b, 144), CORAL, 12)
    size = 56 if _font(56).getlength(info.title) <= 966 else 44
    rest = info.title
    lines = []
    while rest and len(lines) < 3:
        if _font(size).getlength(rest) <= 482 or len(lines) == 2:
            lines.append(_fit(rest, size, 482))
            break
        n = len(_fit(rest, size, 482)) - 1
        space = rest.rfind(" ", 0, n+1)
        if space >= n // 2:
            n = space
        lines.append(rest[:n])
        rest = rest[n:].lstrip()
    step = size + 12
    top = 266 - (len(lines)-1) * step // 2
    for i, line in enumerate(lines):
        text(461, top + i * step, line, size, HEAD_INK, 1)
    text(462, 400, _fit(info.artist, 35, 485), 35, HERO_SUB, 1)

    if info.bpm:
        draw.rectangle((0, 484, WIDTH, 709), BPM_BG)
        text(50, 550, f"{info.bpm:g} BPM", 57, HEAD_INK, 2)
        text(52, 634, "每分钟的拍数", 30, MUTED)
        interval = 60 / info.bpm
        seconds = f"{interval:.2f}".rstrip("0").rstrip(".")
        hint = f"跟着节拍，每隔约 {seconds} 秒轻拍一下"
        text(394, 547, hint, 29 if len(seconds) > 4 else 31, HEAD_INK, 1)
        draw.line((411, 618, 930, 618), BPM_LINE, 3)
        for i in range(5):
            x = 411 + i * 129
            draw.ellipse((x-12, 606, x+12, 630), CORAL if not i else HEAD_INK)
            elapsed = f"{interval*i:.2f}".rstrip("0").rstrip(".")
            text(x, 664, elapsed + "s", 24, MUTED, anchor="mm")

    for label, value in rows:
        if len(label) > 5:
            label = label.replace("、", "·")
        label_size = 28 if len(label) > 5 else 31
        label_width = min(415, max(177, int(_font(label_size).getlength(label)) + 30))
        if label == "副歌片段":
            draw.rectangle((29, y+23, 36, y+55), CORAL)
        text(51, y+39, _fit(label, label_size, label_width-20), label_size, MUTED)
        width = 894 - label_width
        value_size = 34 if _font(34).getlength(value) <= width else 29
        text(51+label_width, y+39, _fit(value, value_size, width), value_size, INK, 1)
        y += 76
        draw.line((50, y, 950, y), ROW_LINE, 1)
    if tip:
        heading, body, side = tip
        text(51, y+48, heading, 33, INK, 1)
        if side:
            text(949, y+48, side, 27, MUTED, anchor="rm")
        first, second = _two_lines(body, 31, 894)
        text(51, y+101, first, 31, MUTED)
        if second:
            text(51, y+146, second, 31, MUTED)
        y += 195
        draw.line((50, y, 950, y), ROW_LINE, 1)
    draw.rectangle((51, y+47, 60, y+81), CORAL)
    text(80, y+64, "资料来自网易云音乐与歌曲百科", 27, MUTED)
    text(949, y+64, "ATRI   /   MUSIC", 27, INK, 1, "rm")
    buf = BytesIO()
    pic.save(buf, "PNG")
    return buf.getvalue()
