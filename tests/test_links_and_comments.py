import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from core.lyrics import parse_lyrics
from core.music_card import parse_music_link
from core.song_info import SongInfo, parse_song_info
from core.song_poster import render_poster
from test_selection import FakeEvent, MusicPlugin
from astrbot_plugin_music_pro.core.music_api import DownloadSource

URL = (
    "https://music.163.com/#/song?id=33367332"
    "&uct2=U2FsdGVkX1/wbp/yzoEhzseTg7VkWimcj+CR04I+ZiE="
)


@pytest.mark.parametrize("text", [
    URL,
    f"听听这首 {URL} 超好听",
    "(https://music.163.com/song?id=33367332)",
    "https://y.music.163.com/m/song?id=33367332&userid=1",
    "https://music.163.com/song/33367332",
])
def test_song_links_are_recognised(text):
    assert parse_music_link(text)["id"] == 33367332


@pytest.mark.parametrize("text", [
    None, "", "https://music.163.com/playlist?id=1",
    "https://evil.example/song?id=1", "https://music.163.com.evil.example/song?id=1",
    "music.163.com/song?id=1",
])
def test_other_links_are_ignored(text):
    assert parse_music_link(text) is None


def test_hot_comment_picks_most_liked_non_empty():
    info = parse_song_info(5, {
        "song/detail": {"songs": [{"id": 5, "name": "S"}]},
        "comment/music": {"total": 3, "hotComments": [
            {"content": "  ", "likedCount": 99},
            {"content": "低赞", "likedCount": 2, "user": {"nickname": "a"}},
            {"content": "高赞\n评论", "likedCount": 50, "user": {"nickname": "b"}},
        ]},
    })
    assert (info.hot_comment, info.hot_comment_user, info.hot_comment_likes) == (
        "高赞 评论", "b", 50)
    assert parse_song_info(5, {"song/detail": {"songs": [{"id": 5, "name": "S"}]}}
                           ).hot_comment == ""


def test_long_comment_is_hidden_behind_ellipsis_in_two_lines():
    short = SongInfo(1, "S", "A", hot_comment="很短", hot_comment_user="u")
    long_ = SongInfo(1, "S", "A", hot_comment="很长" * 200, hot_comment_user="u" * 80,
                     hot_comment_likes=123456)
    a = Image.open(BytesIO(render_poster(short)))
    b = Image.open(BytesIO(render_poster(long_)))
    assert a.width == b.width == 1000
    assert b.height == a.height  # never grows with comment length


def test_comment_replaces_tip_and_tip_remains_fallback():
    base = dict(song_id=1, title="S", artist="A", genre="歌声合成")
    with_comment = render_poster(SongInfo(**base, hot_comment="好听"))
    with_tip = render_poster(SongInfo(**base))
    without = render_poster(SongInfo(1, "S", "A"))
    assert Image.open(BytesIO(with_comment)).height == Image.open(BytesIO(with_tip)).height
    assert Image.open(BytesIO(with_tip)).height > Image.open(BytesIO(without)).height
    assert with_comment != with_tip


def card_event(message, group="group", sender="user"):
    event = FakeEvent(message=message, group=group, sender=sender)
    event.bot = SimpleNamespace(api=SimpleNamespace(
        call_action=AsyncMock(return_value={"retcode": 0, "message_id": 9})))
    return event


def link_plugin(**cfg):
    plugin = MusicPlugin(None, cfg)
    plugin._is_aiocqhttp_event = lambda event: True
    plugin._send_song_info = AsyncMock(return_value="")
    plugin.music.get_song_metadata = AsyncMock(return_value=None)
    plugin.music.get_lyrics = AsyncMock(return_value=None)
    plugin.music.get_download_source = AsyncMock(
        return_value=DownloadSource("https://cdn.example/t", ".flac", "lossless"))
    plugin._send_aiocqhttp_download_file = AsyncMock(return_value=True)
    return plugin


def test_link_downloads_lossless_once_in_groups_only():
    async def run():
        plugin = link_plugin()
        event = card_event(f"看看 {URL}")
        await plugin.on_music_card(event)
        await plugin.on_music_card(event)  # duplicate delivery
        await plugin.on_music_card(card_event(URL, group=""))
        await plugin.on_music_card(card_event(URL, sender="bot"))
        await plugin.on_music_card(card_event("没有链接"))
        await asyncio.gather(*plugin._background_tasks)
        plugin.music.get_download_source.assert_awaited_once_with(33367332, "lossless")
        plugin._send_aiocqhttp_download_file.assert_awaited_once()
        await plugin.terminate()

    asyncio.run(run())


@pytest.mark.parametrize("voice_ok,file_ok", [
    (True, True),
    (False, True),
    (True, False),
    (False, False),
])
def test_link_delivers_poster_voice_file_and_lyrics(voice_ok, file_ok):
    async def run():
        plugin = link_plugin()
        plugin.music.get_song_url = AsyncMock(return_value="https://cdn.example/v.mp3")
        plugin._send_aiocqhttp_download_file.return_value = file_ok
        plugin.music.get_song_metadata.return_value = ("Song", "Artist")
        plugin.music.get_lyrics.return_value = parse_lyrics({
            "lrc": {"lyric": "[00:01]first\n[00:02]second"},
            "tlyric": {"lyric": "[00:01]一\n[00:02]二"},
        })
        event = card_event(URL, group="123456")

        async def fake_action(action, **kwargs):
            if (
                not voice_ok
                and action == "send_group_msg"
                and kwargs.get("message", [{}])[0].get("type") == "record"
            ):
                raise RuntimeError("voice failed")
            return {"retcode": 0, "message_id": 9}

        event.bot.api.call_action = AsyncMock(side_effect=fake_action)
        await plugin.on_music_card(event)
        await plugin.on_music_card(event)
        while plugin._background_tasks:
            await asyncio.gather(*plugin._background_tasks)

        plugin._send_song_info.assert_awaited_once()
        plugin._send_aiocqhttp_download_file.assert_awaited_once()
        records = [
            call.kwargs["message"][0]
            for call in event.bot.api.call_action.await_args_list
            if call.args and call.args[0] == "send_group_msg"
            and call.kwargs["message"][0].get("type") == "record"
        ]
        assert records == [{"type": "record", "data": {"file": "https://cdn.example/v.mp3"}}]

        forwards = [
            call.kwargs for call in event.bot.api.call_action.await_args_list
            if call.args and call.args[0] == "send_group_forward_msg"
        ]
        if voice_ok or file_ok:
            plugin.music.get_lyrics.assert_awaited_once_with(33367332)
            assert len(forwards) == 1
            assert forwards[0]["group_id"] == 123456
            first, second = forwards[0]["messages"]
            assert first["data"]["content"][0]["data"]["text"] == "《Song》· 歌词\n\nfirst\n一"
            assert second["data"]["content"][0]["data"]["text"].startswith("second\n二")
        else:
            plugin.music.get_lyrics.assert_not_awaited()
            assert not forwards
        await plugin.terminate()

    asyncio.run(run())


def test_card_delivers_poster_voice_file_and_lyrics_in_order():
    async def run():
        order = []
        plugin = link_plugin()

        async def record_poster(*args, **kwargs):
            order.append("poster")
            return ""

        async def record_file(*args, **kwargs):
            order.append("file")
            return True

        plugin._send_song_info = AsyncMock(side_effect=record_poster)
        plugin._send_aiocqhttp_download_file = AsyncMock(side_effect=record_file)
        plugin.music.get_song_url = AsyncMock(return_value="https://cdn.example/voice.mp3")
        plugin.music.get_lyrics.return_value = parse_lyrics({
            "lrc": {"lyric": "[00:01]hello"},
        })

        card_json = json.dumps({
            "meta": {
                "music": {
                    "jumpUrl": "https://y.music.163.com/m/song?id=12345",
                    "title": "TestSong",
                    "desc": "TestArtist",
                    "musicUrl": "https://ignored.example/",
                }
            }
        })
        event = FakeEvent(
            group="123456",
            raw_message={"message": [{"type": "json", "data": {"data": card_json}}]},
        )

        async def fake_action(action, **kwargs):
            if action == "send_group_msg":
                msg_type = kwargs.get("message", [{}])[0].get("type")
                if msg_type == "record":
                    order.append("voice")
            elif action == "send_group_forward_msg":
                order.append("lyrics")
            return {"retcode": 0, "message_id": 9}

        event.bot = SimpleNamespace(api=SimpleNamespace(call_action=AsyncMock(side_effect=fake_action)))
        await plugin.on_music_card(event)
        while plugin._background_tasks:
            await asyncio.gather(*plugin._background_tasks)

        assert order == ["poster", "voice", "file", "lyrics"]
        await plugin.terminate()

    asyncio.run(run())


def test_link_switch_is_independent_of_card_switch():
    async def run():
        plugin = link_plugin(auto_download_music_link=False)
        await plugin.on_music_card(card_event(URL))
        assert not plugin._background_tasks
        plugin = link_plugin(auto_download_music_card=False)
        await plugin.on_music_card(card_event(URL))
        await asyncio.gather(*plugin._background_tasks)
        plugin.music.get_download_source.assert_awaited_once()
        await plugin.terminate()

    asyncio.run(run())


def test_schema_has_link_switch_on_by_default():
    from pathlib import Path
    schema = json.loads((Path(__file__).resolve().parents[1] / "_conf_schema.json")
                        .read_text("utf-8"))
    assert schema["auto_download_music_link"]["default"] is True


def test_link_download_uses_resolved_song_name():
    async def run():
        plugin = link_plugin()
        plugin.music.get_song_metadata = AsyncMock(return_value=("Sweety Love", "chia"))
        await plugin.on_music_card(card_event("https://music.163.com/song?id=27605584"))
        await asyncio.gather(*plugin._background_tasks)
        plugin.music.get_song_metadata.assert_awaited_once_with(27605584)
        filename = plugin._send_aiocqhttp_download_file.await_args.args[1]
        assert filename == "Sweety Love-chia.flac"
        await plugin.terminate()

    asyncio.run(run())


def test_link_download_reuses_poster_metadata_without_extra_lookup():
    async def run():
        plugin = link_plugin()
        del plugin._send_song_info  # run real _send_song_info
        plugin.music.get_song_info = AsyncMock(
            return_value=(SongInfo(27605584, "Sweety Love", "chia"), b"")
        )
        plugin.music.get_song_metadata = AsyncMock()
        await plugin.on_music_card(card_event("https://music.163.com/song?id=27605584"))
        await asyncio.gather(*plugin._background_tasks)
        plugin.music.get_song_metadata.assert_not_awaited()
        filename = plugin._send_aiocqhttp_download_file.await_args.args[1]
        assert filename == "Sweety Love-chia.flac"
        await plugin.terminate()

    asyncio.run(run())


def test_get_song_metadata_fetches_detail_without_cookie():
    from core.music_api import MusicAPI

    async def run():
        api = MusicAPI("https://music.example", cookie="secret")
        api._get_json = AsyncMock(return_value={
            "code": 200,
            "songs": [{"id": 27605584, "name": "Sweety Love", "ar": [{"name": "chia"}]}],
        })
        assert await api.get_song_metadata(27605584) == ("Sweety Love", "chia")
        api._get_json.assert_awaited_once_with(
            "https://music.example/song/detail",
            params={"ids": 27605584},
            use_auth=False,
        )

    asyncio.run(run())
