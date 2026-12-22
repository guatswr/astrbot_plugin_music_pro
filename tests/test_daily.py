import asyncio
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_music_pro.core.daily import DailyHistory, parse_plans
from astrbot_plugin_music_pro.core.music_api import DownloadSource, MusicAPI
from astrbot_plugin_music_pro.core.song_info import SongInfo
from astrbot_plugin_music_pro.main import MusicPlugin


ROW = dict(platform_id="bot", group_id="123", playlist_id="456")
TODAY = date(2026, 12, 23)


def test_daily_plans():
    plans = parse_plans([
        None, {}, dict(ROW, enabled=False), dict(ROW, time="24:00"),
        dict(ROW, playlist_id="bad"), ROW, dict(ROW, time="12:00"),
        dict(ROW, group_id="234", playlist_id="789", time="09:15"),
    ])
    assert len(plans) == 2
    assert plans[0].due(datetime(2026, 12, 23, 8, 0))
    assert not plans[0].due(datetime(2026, 12, 23, 8, 5))
    assert plans[1].playlist_id == 789
    assert plans[1].due(datetime(2026, 12, 23, 9, 15))


def test_playlist_and_strict_lossless():
    async def run():
        api = MusicAPI("https://example.com")
        api._get_json = AsyncMock(side_effect=[
            None, {"code": 200, "playlist": []},
            {"code": 200, "playlist": {"trackIds": [
                {}, None, {"id": True}, {"id": -3}, {"id": 7}, {"id": 7},
            ]}},
        ])
        assert await api.playlist_ids(1) == []
        assert await api.playlist_ids(1) == []
        assert await api.playlist_ids(1) == [7]
        item = dict(id=7, url="https://example.com/a.mp3", level="exhigh")
        api._get_json = AsyncMock(return_value={"code": 200, "data": [item]})
        assert await api.get_download_source(7, lossless_only=True) is None
        assert api._get_json.await_count == 2
        item.update(url="https://example.com/a.flac", level="lossless", freeTrialInfo={})
        assert await api.get_download_source(7, lossless_only=True) is None
        item.pop("freeTrialInfo")
        assert (await api.get_download_source(7, lossless_only=True)).extension == ".flac"

    asyncio.run(run())


def make_plugin(tmp_path):
    context = Mock()
    platform = context.get_platform_inst.return_value
    platform.meta.return_value.name = "aiocqhttp"
    action = AsyncMock(return_value={"status": "ok"})
    platform.get_client.return_value.api.call_action = action
    plugin = MusicPlugin(context, {"daily_music": [ROW], "song_info_poster": False})
    plugin.library = SimpleNamespace(root=tmp_path / "music_library")
    plugin.music.playlist_ids = AsyncMock(return_value=[1, 2])
    plugin.music.get_download_source = AsyncMock(return_value=DownloadSource(
        "https://example.com/song.flac", ".flac", "lossless"
    ))
    plugin.music.get_song_metadata = AsyncMock(return_value=("歌名", "歌手"))
    plugin.music.get_song_info = AsyncMock(return_value=(SongInfo(2, "歌名", "歌手"), b""))
    plugin.music.get_song_url = AsyncMock(return_value="https://example.com/song.mp3")
    return plugin, action


def test_daily_delivery_and_restart(tmp_path):
    async def run():
        plugin, action = make_plugin(tmp_path)
        plan = parse_plans([ROW])[0]
        DailyHistory(tmp_path, 123, TODAY - timedelta(days=31)).record(2)
        DailyHistory(tmp_path, 123, TODAY - timedelta(days=30)).record(1)
        with patch("astrbot_plugin_music_pro.core.song_poster.render_poster", return_value=b"png"):
            assert await plugin._push_daily(plan, TODAY)
            assert await plugin._push_daily(plan, TODAY)
        plugin.music.playlist_ids.assert_awaited_once_with(456)
        plugin.music.get_download_source.assert_awaited_once_with(2, "lossless", lossless_only=True)
        calls = action.await_args_list
        assert all(call.kwargs["group_id"] == 123 for call in calls)
        assert len(calls) == 4
        messages = [call.kwargs["message"][0] for call in calls[:3]]
        assert [msg["type"] for msg in messages] == ["text", "image", "record"]
        assert messages[0]["data"]["text"] == "早上好，今日份的推歌是《歌名》，祝今天一切顺利~"
        assert calls[-1].args == ("upload_group_file",)
        assert calls[-1].kwargs["name"] == "歌名-歌手.flac"
        assert await plugin._push_daily(plan, TODAY + timedelta(days=1))
        assert action.await_count == 8
        assert not DailyHistory(tmp_path, 234, TODAY).entries
        await plugin.terminate()

    asyncio.run(run())


def test_exhaustion_and_fallback(tmp_path):
    async def run():
        plugin, action = make_plugin(tmp_path)
        plan = parse_plans([ROW])[0]
        plugin.music.playlist_ids.return_value = [1]
        DailyHistory(tmp_path, 123, TODAY - timedelta(days=1)).record(1)
        assert await plugin._push_daily(plan, TODAY)
        action.assert_not_awaited()
        plugin.music.playlist_ids.return_value = [2]
        plugin.music.get_song_info.return_value = (None, b"")
        action.side_effect = [{}, RuntimeError(), RuntimeError(), RuntimeError(), {}]
        assert await plugin._push_daily(plan, TODAY)
        assert action.await_args.kwargs["message"][0]["data"]["text"].endswith(".flac")
        await plugin.initialize()
        task, = plugin._background_tasks
        await plugin.terminate()
        assert task.cancelled()

    asyncio.run(run())


def test_scheduler_retries_then_waits_until_next_day(tmp_path):
    async def run():
        plugin, _ = make_plugin(tmp_path)
        plugin._push_daily = AsyncMock(side_effect=[False, True, True])
        plan = parse_plans([ROW])[0]
        with (
            patch("astrbot_plugin_music_pro.main.datetime") as clock,
            patch("asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            clock.now.side_effect = [
                datetime(2026, 12, 23, 7, 59),
                datetime(2026, 12, 23, 8, 0),
                datetime(2026, 12, 23, 8, 1),
                datetime(2026, 12, 23, 8, 2),
                datetime(2026, 12, 24, 8, 0),
            ]
            sleep.side_effect = [None, None, None, None, asyncio.CancelledError()]
            await plugin.initialize()
            task, = plugin._background_tasks
            await asyncio.gather(task, return_exceptions=True)
            assert task.cancelled()
        assert [call.args for call in plugin._push_daily.await_args_list] == [
            (plan, TODAY), (plan, TODAY), (plan, TODAY + timedelta(days=1))
        ]
        await plugin.terminate()

    asyncio.run(run())
