import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_music_pro.core.broadcast import (
    MAX_GREETING_LENGTH,
    MAX_LISTED_GROUPS,
    BroadcastGroup,
    BroadcastReport,
    BroadcastSession,
    GroupDeliveryResult,
    format_broadcast_report,
    format_confirm_prompt,
    format_group_selection_prompt,
    parse_broadcast_interval,
    parse_excluded_groups,
    parse_group_list,
    parse_group_selection,
)
from astrbot_plugin_music_pro.core.lyrics import LyricLine, Lyrics
from astrbot_plugin_music_pro.core.music_api import DownloadSource, MusicAPI
from astrbot_plugin_music_pro.main import MusicPlugin, PendingSelection


class FakeEvent:
    def __init__(
        self,
        message="",
        sender="admin",
        group="999",
        self_id="10001",
        message_id=202,
        call_action=None,
    ):
        self.message_str = message
        self.sender = sender
        self.group = group
        self._self_id = self_id
        self.message_obj = SimpleNamespace(
            message_id=message_id,
            message=[],
            raw_message=None,
        )
        self.bot = SimpleNamespace(
            api=SimpleNamespace(
                call_action=call_action or AsyncMock(return_value={"status": "ok", "retcode": 0, "message_id": 500})
            )
        )
        self.sent = []
        self.stopped = False

    def get_platform_id(self):
        return "bot-1"

    def get_sender_id(self):
        return self.sender

    def get_self_id(self):
        return self._self_id

    def get_group_id(self):
        return self.group

    def plain_result(self, text):
        return text

    def chain_result(self, chain):
        return chain

    def is_private_chat(self):
        return not self.group

    def get_messages(self):
        return self.message_obj.message

    async def send(self, result):
        self.sent.append(result)

    def stop_event(self):
        self.stopped = True


def make_broadcast_plugin(config=None):
    cfg = {
        "nodejs_base_url": "https://music.example",
        "broadcast_interval_seconds": 0,
    }
    if config:
        cfg.update(config)
    plugin = MusicPlugin(None, cfg)
    plugin._is_aiocqhttp_event = lambda event: True
    return plugin


def test_parse_excluded_groups_and_interval():
    assert parse_excluded_groups("123, 456；789\n000 bad -1") == {123, 456, 789}
    assert parse_excluded_groups([111, "222", "invalid"]) == {111, 222}
    assert parse_excluded_groups("") == set()
    assert parse_excluded_groups(None) == set()

    assert parse_broadcast_interval(None) == 3.0
    assert parse_broadcast_interval("") == 3.0
    assert parse_broadcast_interval("bad") == 3.0
    assert parse_broadcast_interval(-5) == 0.0
    assert parse_broadcast_interval(5) == 5.0
    assert parse_broadcast_interval(120) == 60.0


def test_parse_group_list_deduplicates_filters_and_handles_malformed():
    raw = {
        "status": "ok",
        "retcode": 0,
        "data": [
            None,
            "bad",
            {"group_id": True, "group_name": "Bool"},
            {"group_id": "abc", "group_name": "Invalid"},
            {"group_id": 1001, "group_name": "Group A"},
            {"group_id": "1001", "group_name": "Group A Dup"},
            {"group_id": 1002, "group_name": "Excluded Group"},
            {"group_id": 1003, "group_name": "Group C"},
        ],
    }
    groups, excluded_count = parse_group_list(raw, excluded={1002})
    assert groups == [
        BroadcastGroup(1001, "Group A"),
        BroadcastGroup(1003, "Group C"),
    ]
    assert excluded_count == 1
    assert parse_group_list("not-a-list") == ([], 0)


def test_parse_group_selection_supports_all_indices_ranges_and_ids():
    available = [
        BroadcastGroup(1001, "群A"),
        BroadcastGroup(1002, "群B"),
        BroadcastGroup(1003, "群C"),
        BroadcastGroup(1004, ""),
    ]

    assert parse_group_selection("全部", available) == (available, [])
    assert parse_group_selection("all", available) == (available, [])
    assert parse_group_selection("2", available) == ([available[1]], [])
    assert parse_group_selection("1, 3、1", available) == ([available[0], available[2]], [])
    assert parse_group_selection("2-4", available) == (available[1:4], [])
    assert parse_group_selection("1003 1", available) == ([available[2], available[0]], [])
    assert parse_group_selection("5", available) == ([], ["5"])
    assert parse_group_selection("1 99999", available) == ([], ["99999"])
    assert parse_group_selection("3-1", available) == ([], ["3-1"])
    assert parse_group_selection("abc", available) == ([], ["abc"])


def test_format_prompts_and_report():
    song = {"id": 1, "name": "新年快乐", "artist": "歌手"}
    groups = [BroadcastGroup(1001, "群A"), BroadcastGroup(1002, "群B")]

    group_prompt = format_group_selection_prompt(song, groups, excluded_count=1)
    assert "1. 群A (1001)" in group_prompt
    assert "2. 群B (1002)" in group_prompt
    assert "已按黑名单排除 1 个" in group_prompt

    many_groups = [BroadcastGroup(10000 + i, f"群{i}") for i in range(MAX_LISTED_GROUPS + 3)]
    long_prompt = format_group_selection_prompt(song, many_groups)
    assert "另有 3 个群聊未展开" in long_prompt

    confirm = format_confirm_prompt(
        song,
        "祝大家新年快乐！",
        groups,
        total_available=2,
        excluded_count=1,
    )
    assert "《新年快乐》- 歌手" in confirm
    assert "共 2 个群聊（已排除 1 个）" in confirm
    assert "• 群A (1001)" in confirm
    assert "• 群B (1002)" in confirm
    assert "祝福语 → 音乐卡片 → 音乐语音 → 音频文件 → 歌词" in confirm
    assert "祝大家新年快乐！" in confirm

    confirm_skip = format_confirm_prompt(song, "", groups)
    assert "（无，跳过发送）" in confirm_skip
    assert "发送顺序：音乐卡片 → 音乐语音 → 音频文件 → 歌词" in confirm_skip

    report = BroadcastReport(
        song=song,
        results=[
            GroupDeliveryResult(1001, "群A", True, True, True, True, True),
            GroupDeliveryResult(1002, "群B", True, True, False, True, False),
            GroupDeliveryResult(1003, "", False, False, False, False, False),
        ],
    )
    text = format_broadcast_report(report)
    assert "总计：3 个群聊" in text
    assert "全部成功：1 | 部分成功：1 | 全部失败：1" in text
    assert "群B(1002)：音乐语音、歌词失败" in text
    assert "1003：祝福语、音乐卡片、音乐语音、音频文件、歌词失败" in text


def test_format_search_result_supports_broadcast_operation():
    text = MusicAPI.format_search_result(
        [{"id": 1, "name": "Song", "artist": "Artist"}],
        operation="broadcast",
    )
    assert "准备群发" in text


def test_broadcast_command_validations():
    async def run():
        plugin = make_broadcast_plugin()

        # Non-aiocqhttp platform rejected
        plugin._is_aiocqhttp_event = lambda event: False
        yielded = [r async for r in plugin.on_broadcast_search(FakeEvent("/点歌群发 稻香"))]
        assert "仅支持 aiocqhttp" in yielded[0]

        # Missing keyword prompt
        plugin._is_aiocqhttp_event = lambda event: True
        yielded = [r async for r in plugin.on_broadcast_search(FakeEvent("/点歌群发"))]
        assert "请告诉亚托莉要群发的歌名" in yielded[0]

        # Concurrent run rejected
        plugin._broadcast_running.add("bot-1")
        yielded = [r async for r in plugin.on_broadcast_search(FakeEvent("/点歌群发 稻香"))]
        assert "已有正在进行的点歌群发任务" in yielded[0]
        plugin._broadcast_running.clear()

        # Valid command enters broadcast selection mode
        plugin._begin_selection = AsyncMock(return_value=None)
        event = FakeEvent("/点歌群发 稻香")
        yielded = [r async for r in plugin.on_broadcast_search(event)]
        assert yielded == []
        plugin._begin_selection.assert_awaited_once_with(
            event,
            "稻香",
            operation="broadcast",
        )
        await plugin.terminate()

    asyncio.run(run())


def test_broadcast_interactive_flow_group_pick_reenter_skip_and_confirm():
    async def run():
        action = AsyncMock(
            side_effect=lambda name, **kwargs: (
                {
                    "status": "ok",
                    "retcode": 0,
                    "data": [
                        {"group_id": 1001, "group_name": "测试一群"},
                        {"group_id": 1002, "group_name": "排除群"},
                        {"group_id": 1003, "group_name": "测试三群"},
                    ],
                }
                if name == "get_group_list"
                else {"status": "ok", "retcode": 0, "message_id": 700}
            )
        )
        plugin = make_broadcast_plugin({"broadcast_exclude_groups": "1002"})
        plugin._execute_broadcast = AsyncMock()

        song = {"id": 42, "name": "新年好", "artist": "合唱团"}
        select_event = FakeEvent(message="1", group="", message_id=10, call_action=action)
        key = plugin._selection_key(select_event)
        plugin._pending_selections[key] = PendingSelection(
            songs=[song],
            prompt_message_id=9,
            operation="broadcast",
        )

        # 1. Select song -> enters interactive group selection stage with group names
        await plugin.on_selection(select_event)
        assert key in plugin._broadcast_sessions
        assert plugin._broadcast_sessions[key].stage == "groups"
        assert [g.group_id for g in plugin._broadcast_sessions[key].available_groups] == [1001, 1003]
        assert plugin._broadcast_sessions[key].excluded_count == 1
        prompt_texts = [
            call.kwargs["message"][0]["data"]["text"]
            for call in action.await_args_list
            if call.args[0] == "send_private_msg"
        ]
        assert any("1. 测试一群 (1001)" in t and "2. 测试三群 (1003)" in t for t in prompt_texts)

        # 2. Invalid group selection stays in groups stage
        bad_group_event = FakeEvent(message="99", group="", message_id=101, call_action=action)
        await plugin.on_broadcast_input(bad_group_event)
        assert plugin._broadcast_sessions[key].stage == "groups"

        # 3. Pick a single group by index -> enters greeting stage
        pick_event = FakeEvent(message="2", group="", message_id=102, call_action=action)
        await plugin.on_broadcast_input(pick_event)
        assert plugin._broadcast_sessions[key].stage == "greeting"
        assert [g.group_id for g in plugin._broadcast_sessions[key].groups] == [1003]

        # 4. Re-pick groups from greeting stage -> select 全部
        repick_event = FakeEvent(message="重选", group="", message_id=103, call_action=action)
        await plugin.on_broadcast_input(repick_event)
        assert plugin._broadcast_sessions[key].stage == "groups"

        all_event = FakeEvent(message="全部", group="", message_id=104, call_action=action)
        await plugin.on_broadcast_input(all_event)
        assert plugin._broadcast_sessions[key].stage == "greeting"
        assert [g.group_id for g in plugin._broadcast_sessions[key].groups] == [1001, 1003]

        # 5. Overlong greeting rejected
        long_event = FakeEvent(
            message="祝" * (MAX_GREETING_LENGTH + 1),
            group="",
            message_id=11,
            call_action=action,
        )
        await plugin.on_broadcast_input(long_event)
        assert plugin._broadcast_sessions[key].stage == "greeting"

        # 6. Valid greeting -> confirm stage
        greet_event = FakeEvent(
            message="祝大家节日快乐！",
            group="",
            message_id=12,
            call_action=action,
        )
        await plugin.on_broadcast_input(greet_event)
        assert plugin._broadcast_sessions[key].stage == "confirm"
        assert plugin._broadcast_sessions[key].greeting == "祝大家节日快乐！"

        # Duplicate message_id ignored
        await plugin.on_broadcast_input(greet_event)
        assert plugin._broadcast_sessions[key].stage == "confirm"

        # 7. Re-enter greeting
        reenter_event = FakeEvent(message="重填", group="", message_id=13, call_action=action)
        await plugin.on_broadcast_input(reenter_event)
        assert plugin._broadcast_sessions[key].stage == "greeting"

        # 8. Skip greeting -> confirm -> re-pick single group by group_id
        skip_event = FakeEvent(message="跳过", group="", message_id=14, call_action=action)
        await plugin.on_broadcast_input(skip_event)
        assert plugin._broadcast_sessions[key].stage == "confirm"
        assert plugin._broadcast_sessions[key].greeting == ""

        repick_from_confirm = FakeEvent(message="重选", group="", message_id=141, call_action=action)
        await plugin.on_broadcast_input(repick_from_confirm)
        assert plugin._broadcast_sessions[key].stage == "groups"

        pick_by_id = FakeEvent(message="1001", group="", message_id=142, call_action=action)
        await plugin.on_broadcast_input(pick_by_id)
        assert plugin._broadcast_sessions[key].stage == "greeting"
        assert [g.group_id for g in plugin._broadcast_sessions[key].groups] == [1001]

        skip_again = FakeEvent(message="跳过", group="", message_id=143, call_action=action)
        await plugin.on_broadcast_input(skip_again)
        assert plugin._broadcast_sessions[key].stage == "confirm"

        # 9. Unknown confirm text keeps session
        unknown_event = FakeEvent(message="嗯？", group="", message_id=15, call_action=action)
        await plugin.on_broadcast_input(unknown_event)
        assert plugin._broadcast_sessions[key].stage == "confirm"

        # 10. Confirm starts background broadcast with only the chosen group
        confirm_event = FakeEvent(message="确认", group="", message_id=16, call_action=action)
        await plugin.on_broadcast_input(confirm_event)
        assert key not in plugin._broadcast_sessions
        await asyncio.gather(*list(plugin._background_tasks))
        plugin._execute_broadcast.assert_awaited_once()
        delivered_session = plugin._execute_broadcast.await_args.args[1]
        assert [g.group_id for g in delivered_session.groups] == [1001]
        assert "bot-1" not in plugin._broadcast_running
        await plugin.terminate()

    asyncio.run(run())


def test_broadcast_cancel_and_empty_group_list():
    async def run():
        # Group list fetch failure
        fail_action = AsyncMock(side_effect=RuntimeError("offline"))
        plugin = make_broadcast_plugin()
        event = FakeEvent(message="1", call_action=fail_action)
        await plugin._start_broadcast_group_selection(event, {"id": 1, "name": "S", "artist": "A"})
        assert not plugin._broadcast_sessions
        assert "获取群聊列表失败" in event.sent[0]

        # All groups excluded
        empty_action = AsyncMock(
            return_value={"status": "ok", "retcode": 0, "data": [{"group_id": 1001}]}
        )
        plugin_ex = make_broadcast_plugin({"broadcast_exclude_groups": "1001"})
        event2 = FakeEvent(message="1", call_action=empty_action)
        await plugin_ex._start_broadcast_group_selection(event2, {"id": 1, "name": "S", "artist": "A"})
        assert not plugin_ex._broadcast_sessions
        # Message sent via direct OneBot send_group_msg
        sent_texts = [
            call.kwargs["message"][0]["data"]["text"]
            for call in empty_action.await_args_list
            if call.args[0] == "send_group_msg"
        ]
        assert any("没有找到可群发的目标群聊" in t for t in sent_texts)

        # Cancel active session
        ok_action = AsyncMock(return_value={"status": "ok", "retcode": 0, "message_id": 333})
        cancel_event = FakeEvent(message="/取消", message_id=444, call_action=ok_action)
        key = plugin._selection_key(cancel_event)
        plugin._broadcast_sessions[key] = BroadcastSession(
            stage="groups",
            song={"id": 1, "name": "S", "artist": "A"},
            available_groups=[BroadcastGroup(1001, "G1")],
            message_ids=[222],
        )
        await plugin.on_broadcast_input(cancel_event)
        assert key not in plugin._broadcast_sessions
        assert cancel_event.stopped
        await plugin.terminate()
        await plugin_ex.terminate()

    asyncio.run(run())


def test_execute_broadcast_delivers_all_five_items_in_order_and_reuses_media():
    async def run():
        calls = []

        async def fake_call_action(action, **kwargs):
            calls.append((action, kwargs))
            return {"status": "ok", "retcode": 0, "message_id": 888}

        plugin = make_broadcast_plugin({"broadcast_interval_seconds": 2})
        plugin.music.get_download_source = AsyncMock(
            return_value=DownloadSource(
                "https://cdn.example/song.flac",
                ".flac",
                "lossless",
                123456,
            )
        )
        plugin.music.get_song_url = AsyncMock(
            return_value="https://cdn.example/song.mp3"
        )
        plugin.music.get_cover = AsyncMock(
            return_value="https://cdn.example/cover.jpg"
        )
        plugin.signer.sign = AsyncMock(
            return_value={"app": "com.tencent.structmsg", "view": "music"}
        )
        plugin.music.get_lyrics = AsyncMock(
            return_value=Lyrics((LyricLine(1000, "新年快乐", "Happy New Year"),))
        )

        event = FakeEvent(group="", self_id="10001", call_action=AsyncMock(side_effect=fake_call_action))
        session = BroadcastSession(
            stage="confirm",
            song={"id": 99, "name": "贺岁曲", "artist": "群星"},
            greeting="祝大家新年快乐！",
            groups=[
                BroadcastGroup(1001, "一群"),
                BroadcastGroup(1002, "二群"),
            ],
        )

        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await plugin._execute_broadcast(event, session)

        # Shared fetches happen only once
        plugin.music.get_download_source.assert_awaited_once_with(99, "lossless")
        plugin.music.get_song_url.assert_awaited_once_with(99)
        plugin.music.get_cover.assert_awaited_once_with(99)
        plugin.signer.sign.assert_awaited_once()
        plugin.music.get_lyrics.assert_awaited_once_with(99)

        # Sleep happens only between group 1 and group 2
        mock_sleep.assert_awaited_once_with(2.0)

        # Verify exact 5-step delivery order for each group
        for gid in (1001, 1002):
            group_calls = [
                (action, kwargs)
                for action, kwargs in calls
                if kwargs.get("group_id") == gid
            ]
            assert len(group_calls) == 5
            assert group_calls[0][0] == "send_group_msg"
            assert group_calls[0][1]["message"] == [
                {"type": "text", "data": {"text": "祝大家新年快乐！"}}
            ]
            assert group_calls[1][0] == "send_group_msg"
            assert group_calls[1][1]["message"][0]["type"] == "json"
            assert json.loads(group_calls[1][1]["message"][0]["data"]["data"])["view"] == "music"
            assert group_calls[2][0] == "send_group_msg"
            assert group_calls[2][1]["message"] == [
                {"type": "record", "data": {"file": "https://cdn.example/song.mp3"}}
            ]
            assert group_calls[3][0] == "upload_group_file"
            assert group_calls[3][1]["name"] == "贺岁曲-群星.flac"
            assert group_calls[3][1]["file"] == "https://cdn.example/song.flac"
            assert group_calls[4][0] == "send_group_forward_msg"

        # Final summary sent back to admin in private chat
        private_msgs = [
            kwargs["message"][0]["data"]["text"]
            for action, kwargs in calls
            if action == "send_private_msg"
        ]
        assert any("全部成功：2 | 部分成功：0 | 全部失败：0" in m for m in private_msgs)
        await plugin.terminate()

    asyncio.run(run())


def test_execute_broadcast_handles_partial_failures_and_lyrics_fallback():
    async def run():
        calls = []

        async def fake_call_action(action, **kwargs):
            calls.append((action, kwargs))
            gid = kwargs.get("group_id")
            if gid == 1001 and action == "send_group_forward_msg":
                raise RuntimeError("forward rejected")
            if gid == 1002 and action in ("upload_group_file", "send_group_msg"):
                if action == "upload_group_file":
                    raise RuntimeError("no permission")
                msg = kwargs.get("message", [{}])[0]
                if msg.get("type") in ("file", "record"):
                    raise RuntimeError("blocked")
            return {"status": "ok", "retcode": 0}

        plugin = make_broadcast_plugin({"broadcast_interval_seconds": 0})
        plugin.music.get_download_source = AsyncMock(
            return_value=DownloadSource("https://cdn.example/s.mp3", ".mp3", "exhigh", None)
        )
        plugin.music.get_song_url = AsyncMock(return_value="https://cdn.example/s.mp3")
        plugin.music.get_cover = AsyncMock(return_value="")
        plugin.signer.sign = AsyncMock(return_value=None)  # Card sign fails
        plugin.music.get_lyrics = AsyncMock(
            return_value=Lyrics((LyricLine(1000, "第一行歌词"),))
        )

        event = FakeEvent(group="", self_id="10001", call_action=AsyncMock(side_effect=fake_call_action))
        session = BroadcastSession(
            stage="confirm",
            song={"id": 7, "name": "测试曲", "artist": "歌手"},
            greeting="节日快乐",
            groups=[
                BroadcastGroup(1001, "一群"),
                BroadcastGroup(1002, "二群"),
            ],
        )

        await plugin._execute_broadcast(event, session)

        # Group 1001 fell back to plain text lyrics after forward failure
        g1_texts = [
            kwargs["message"][0]["data"]["text"]
            for action, kwargs in calls
            if action == "send_group_msg"
            and kwargs.get("group_id") == 1001
            and kwargs["message"][0]["type"] == "text"
        ]
        assert any("第一行歌词" in text for text in g1_texts)

        # Admin receives accurate partial failure details
        private_msgs = [
            kwargs["message"][0]["data"]["text"]
            for action, kwargs in calls
            if action == "send_private_msg"
        ]
        report = private_msgs[-1]
        assert "全部成功：0 | 部分成功：2 | 全部失败：0" in report
        assert "一群(1001)：音乐卡片失败" in report
        assert "二群(1002)：音乐卡片、音乐语音、音频文件失败" in report
        await plugin.terminate()

    asyncio.run(run())


def test_execute_broadcast_aborts_when_no_audio_source():
    async def run():
        action = AsyncMock(return_value={"status": "ok", "retcode": 0})
        plugin = make_broadcast_plugin()
        plugin.music.get_download_source = AsyncMock(return_value=None)
        plugin.music.get_song_url = AsyncMock(return_value="")

        event = FakeEvent(group="", call_action=action)
        session = BroadcastSession(
            stage="confirm",
            song={"id": 55, "name": "无音源歌", "artist": "歌手"},
            greeting="hi",
            groups=[BroadcastGroup(1001, "一群")],
        )

        await plugin._execute_broadcast(event, session)

        assert "bot-1" not in plugin._broadcast_running
        private_texts = [
            call.kwargs["message"][0]["data"]["text"]
            for call in action.await_args_list
            if call.args[0] == "send_private_msg"
        ]
        assert any("找不到《无音源歌》的可用音源" in t for t in private_texts)
        await plugin.terminate()

    asyncio.run(run())
