"""Helpers and data structures for batch song broadcasting across groups."""

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any

BROADCAST_SESSION_TIMEOUT = 180
MAX_GREETING_LENGTH = 1000
DEFAULT_BROADCAST_INTERVAL = 3.0
MAX_BROADCAST_INTERVAL = 60.0
MAX_LISTED_GROUPS = 50

_GROUP_ID_RE = re.compile(r"[1-9][0-9]{0,17}")
_INDEX_RANGE_RE = re.compile(r"^(\d+)\s*[-~～到]\s*(\d+)$")


@dataclass(frozen=True)
class BroadcastGroup:
    group_id: int
    group_name: str = ""

    @property
    def display_label(self) -> str:
        name = self.group_name.strip()
        return f"{name} ({self.group_id})" if name else str(self.group_id)

    @property
    def short_name(self) -> str:
        name = self.group_name.strip()
        return name if name else str(self.group_id)


@dataclass
class BroadcastSession:
    stage: str
    song: dict
    available_groups: list[BroadcastGroup] = field(default_factory=list)
    groups: list[BroadcastGroup] = field(default_factory=list)
    excluded_count: int = 0
    greeting: str = ""
    timeout_task: asyncio.Task | None = None
    message_ids: list[Any] = field(default_factory=list)
    processed_message_ids: set[str] = field(default_factory=set)


@dataclass
class GroupDeliveryResult:
    group_id: int
    group_name: str = ""
    greeting_ok: bool | None = None
    card_ok: bool = False
    voice_ok: bool = False
    file_ok: bool = False
    lyrics_ok: bool | None = None

    @property
    def failed_steps(self) -> list[str]:
        failures: list[str] = []
        if self.greeting_ok is False:
            failures.append("祝福语")
        if not self.card_ok:
            failures.append("音乐卡片")
        if not self.voice_ok:
            failures.append("音乐语音")
        if not self.file_ok:
            failures.append("音频文件")
        if self.lyrics_ok is False:
            failures.append("歌词")
        return failures

    @property
    def fully_delivered(self) -> bool:
        return not self.failed_steps

    @property
    def any_delivered(self) -> bool:
        return any(
            status is True
            for status in (
                self.greeting_ok,
                self.card_ok,
                self.voice_ok,
                self.file_ok,
                self.lyrics_ok,
            )
        )


@dataclass
class BroadcastReport:
    song: dict
    results: list[GroupDeliveryResult] = field(default_factory=list)

    @property
    def total_groups(self) -> int:
        return len(self.results)

    @property
    def full_success_count(self) -> int:
        return sum(1 for item in self.results if item.fully_delivered)

    @property
    def partial_success_count(self) -> int:
        return sum(
            1
            for item in self.results
            if item.any_delivered and not item.fully_delivered
        )

    @property
    def failed_count(self) -> int:
        return sum(1 for item in self.results if not item.any_delivered)


def parse_excluded_groups(raw: Any) -> set[int]:
    """Parse excluded QQ group IDs from a delimited string or iterable."""
    if not raw:
        return set()
    if isinstance(raw, (list, tuple, set)):
        tokens = [str(item).strip() for item in raw]
    elif isinstance(raw, str):
        tokens = re.split(r"[\s,，;；]+", raw.strip())
    else:
        return set()
    excluded: set[int] = set()
    for token in tokens:
        if _GROUP_ID_RE.fullmatch(token):
            excluded.add(int(token))
    return excluded


def parse_broadcast_interval(
    raw: Any,
    default: float = DEFAULT_BROADCAST_INTERVAL,
) -> float:
    """Parse inter-group delay in seconds, bounded to [0, 60]."""
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value < 0:
        return 0.0
    return min(value, MAX_BROADCAST_INTERVAL)


def parse_group_list(
    response: Any,
    excluded: set[int] | None = None,
) -> tuple[list[BroadcastGroup], int]:
    """Extract deduplicated BroadcastGroup items from a OneBot get_group_list response."""
    if isinstance(response, dict):
        items = response.get("data")
        if items is None and isinstance(response.get("groups"), list):
            items = response["groups"]
    elif isinstance(response, list):
        items = response
    else:
        return [], 0

    if not isinstance(items, list):
        return [], 0

    excluded_set = excluded or set()
    groups: list[BroadcastGroup] = []
    seen: set[int] = set()
    excluded_count = 0

    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("group_id")
        if isinstance(raw_id, bool):
            continue
        id_text = str(raw_id).strip() if raw_id is not None else ""
        if not _GROUP_ID_RE.fullmatch(id_text):
            continue
        group_id = int(id_text)
        if group_id in seen:
            continue
        seen.add(group_id)
        if group_id in excluded_set:
            excluded_count += 1
            continue
        name = str(item.get("group_name") or "").strip()
        groups.append(BroadcastGroup(group_id=group_id, group_name=name))

    return groups, excluded_count


def parse_group_selection(
    text: str,
    available_groups: list[BroadcastGroup],
) -> tuple[list[BroadcastGroup], list[str]]:
    """Parse '全部' or a list of 1-based indices, index ranges, or group IDs.

    Returns ``(selected_groups, invalid_tokens)``. When ``invalid_tokens`` is
    non-empty, ``selected_groups`` is returned empty so callers can prompt again.
    """
    cleaned = text.strip()
    if not cleaned:
        return [], []
    if cleaned.lower() in {"全部", "/全部", "全选", "所有", "all"}:
        return list(available_groups), []

    by_id = {group.group_id: group for group in available_groups}
    total = len(available_groups)
    selected: list[BroadcastGroup] = []
    seen: set[int] = set()
    invalid: list[str] = []

    def add_group(group: BroadcastGroup) -> None:
        if group.group_id not in seen:
            seen.add(group.group_id)
            selected.append(group)

    tokens = [token for token in re.split(r"[\s,，;；、]+", cleaned) if token]
    for token in tokens:
        range_match = _INDEX_RANGE_RE.fullmatch(token)
        if range_match:
            start, end = int(range_match.group(1)), int(range_match.group(2))
            if 1 <= start <= end <= total:
                for idx in range(start - 1, end):
                    add_group(available_groups[idx])
            else:
                invalid.append(token)
            continue

        if token.isdigit():
            num = int(token)
            if num in by_id:
                add_group(by_id[num])
                continue
            if 1 <= num <= total:
                add_group(available_groups[num - 1])
                continue

        invalid.append(token)

    if invalid:
        return [], invalid
    return selected, []


def format_group_selection_prompt(
    song: dict,
    available_groups: list[BroadcastGroup],
    excluded_count: int = 0,
) -> str:
    """Format the interactive group checklist with group names and IDs."""
    excluded_note = f"，已按黑名单排除 {excluded_count} 个" if excluded_count else ""
    lines = [
        f"已选定群发歌曲：《{song['name']}》- {song['artist']}",
        f"可选目标群聊（共 {len(available_groups)} 个{excluded_note}）：",
    ]
    for idx, group in enumerate(available_groups[:MAX_LISTED_GROUPS], 1):
        lines.append(f"{idx}. {group.display_label}")
    remaining = len(available_groups) - MAX_LISTED_GROUPS
    if remaining > 0:
        lines.append(f"……另有 {remaining} 个群聊未展开，可直接输入群号或回复“全部”")
    lines.extend([
        "──────────────",
        "请回复要发送的目标群聊：",
        "• 回复“全部”发送给以上全部群聊",
        "• 回复序号或群号定向发送（支持多选，如：1 3、1-3 或 群号）",
        "• 回复“/取消”取消本次群发",
    ])
    return "\n".join(lines)


def _format_selected_groups_summary(
    groups: list[BroadcastGroup],
    *,
    max_items: int = 8,
    include_id: bool = False,
) -> str:
    labels = [
        group.display_label if include_id else group.short_name
        for group in groups[:max_items]
    ]
    summary = "、".join(labels)
    if len(groups) > max_items:
        summary += f" 等共 {len(groups)} 个群聊"
    return summary


def format_greeting_prompt(
    song: dict,
    groups: list[BroadcastGroup],
    *,
    total_available: int = 0,
    excluded_count: int = 0,
) -> str:
    """Format the prompt asking the admin for an optional broadcast greeting."""
    scope = (
        f"全部 {len(groups)} 个群聊"
        if total_available and len(groups) == total_available
        else f"已选 {len(groups)} 个群聊"
    )
    if excluded_count and total_available and len(groups) == total_available:
        scope += f"（已按黑名单排除 {excluded_count} 个）"
    preview = _format_selected_groups_summary(groups, max_items=5, include_id=False)
    return (
        f"已选定群发歌曲：《{song['name']}》- {song['artist']}\n"
        f"目标群聊：{scope}\n"
        f"发送对象：{preview}\n\n"
        "请直接回复要发送的祝福语（支持多行）：\n"
        "• 回复“跳过”或“无”可不发祝福语\n"
        "• 回复“重选”重新勾选目标群聊\n"
        "• 回复“/取消”可取消本次群发"
    )


def format_confirm_prompt(
    song: dict,
    greeting: str,
    groups: list[BroadcastGroup],
    *,
    total_available: int = 0,
    excluded_count: int = 0,
) -> str:
    """Format the confirmation summary before starting batch delivery."""
    scope = (
        f"共 {len(groups)} 个群聊（已排除 {excluded_count} 个）"
        if excluded_count and total_available and len(groups) == total_available
        else f"共 {len(groups)} 个群聊"
    )
    target_lines = "\n".join(
        f"• {group.display_label}" for group in groups[:8]
    )
    if len(groups) > 8:
        target_lines += f"\n……等共 {len(groups)} 个群聊"
    greeting_preview = greeting if greeting else "（无，跳过发送）"
    items = (
        "祝福语 → 音乐卡片 → 音乐语音 → 音频文件 → 歌词"
        if greeting
        else "音乐卡片 → 音乐语音 → 音频文件 → 歌词"
    )
    return (
        "【点歌群发确认】\n"
        f"歌曲：《{song['name']}》- {song['artist']}\n"
        f"目标：{scope}\n"
        f"{target_lines}\n"
        f"发送顺序：{items}\n"
        f"祝福语：\n{greeting_preview}\n"
        "──────────────\n"
        "回复“确认”开始群发，回复“重填”修改祝福语，回复“重选”重选群聊，回复“/取消”取消。"
    )


def format_broadcast_report(report: BroadcastReport, *, max_details: int = 10) -> str:
    """Format a concise completion report for the admin."""
    lines = [
        f"点歌群发已完成：《{report.song['name']}》- {report.song['artist']}",
        f"总计：{report.total_groups} 个群聊",
        (
            f"全部成功：{report.full_success_count} | "
            f"部分成功：{report.partial_success_count} | "
            f"全部失败：{report.failed_count}"
        ),
    ]
    issues = [item for item in report.results if not item.fully_delivered]
    if issues:
        lines.append("异常明细：")
        for item in issues[:max_details]:
            label = (
                f"{item.group_name}({item.group_id})"
                if item.group_name
                else str(item.group_id)
            )
            lines.append(f"• {label}：{'、'.join(item.failed_steps)}失败")
        remaining = len(issues) - max_details
        if remaining > 0:
            lines.append(f"……另有 {remaining} 个群聊存在部分或全部失败")
    return "\n".join(lines)
