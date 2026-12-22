import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from astrbot.api import logger


BEIJING = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class DailyPlan:
    platform_id: str
    group_id: int
    playlist_id: int
    minute: int

    def due(self, now: datetime) -> bool:
        return 0 <= now.hour * 60 + now.minute - self.minute < 5


def parse_plans(rows: list) -> list[DailyPlan]:
    plans = {}
    for index, row in enumerate(rows, 1):
        try:
            if not isinstance(row, dict):
                raise ValueError
            if not row.get("enabled", True):
                continue
            platform = str(row.get("platform_id") or "").strip()
            group = str(row["group_id"]).strip()
            playlist = str(row["playlist_id"]).strip()
            clock = str(row.get("time", "08:00")).strip()
            if not all(re.fullmatch(r"[1-9][0-9]{0,17}", n) for n in (group, playlist)):
                raise ValueError
            if not platform or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
                raise ValueError
            if group in plans:
                logger.warning(f"每日推歌第 {index} 项群号重复，仅使用第一项")
                continue
            minute = int(clock[:2]) * 60 + int(clock[3:])
            plans[group] = DailyPlan(platform, int(group), int(playlist), minute)
        except (ValueError, KeyError):
            logger.warning(f"每日推歌第 {index} 项配置无效，已跳过")
    return list(plans.values())


class DailyHistory:
    """Keep the last 30 calendar days per group across reloads and playlist changes."""

    def __init__(self, root: Path, group_id: int, today: date):
        self.path = root / f"daily_{group_id}.json"
        self.today = today.isoformat()
        cutoff = (today - timedelta(days=30)).isoformat()
        data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self.entries = {day: sid for day, sid in data.items() if day >= cutoff}

    def record(self, song_id: int) -> None:
        self.entries[self.today] = song_id
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.entries), encoding="utf-8")
        tmp.replace(self.path)


@dataclass
class GroupTarget:
    """OneBot destination for the same group operations used by incoming events."""

    bot: Any
    group_id: int
    self_id: str = ""

    def get_group_id(self) -> int:
        return self.group_id

    def get_self_id(self) -> str:
        return self.self_id

    def is_private_chat(self) -> bool:
        return False
