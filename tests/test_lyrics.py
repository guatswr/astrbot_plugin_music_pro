import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.lyrics import (
    LyricLine,
    Lyrics,
    format_lyrics_message,
    format_lyrics_nodes,
    parse_lyrics,
)
from core.music_api import DownloadSource, MusicAPI
from test_selection import FakeEvent, MusicPlugin

LRC = (
    "[ti:Song]\n[ar:Artist]\n[by:]\n"
    "[00:00.000] 作词 : Someone\n"
    "[00:01.00]first\n\n[00:05.50]second\n[00:09.00]third\n"
    "[00:12.00]fourth\n[00:15.00]fifth\n"
)
TLRC = "[00:01.00]一\n[00:05.50]二\n[00:10.50]对不上\n"
ROMA = "[00:01.00]ichi\n"
NEW = {
    "code": 200,
    "lrc": {"lyric": LRC},
    "tlyric": {"lyric": TLRC},
    "romalrc": {"lyric": ROMA},
    "yrc": {"lyric": "[1000,500](1000,250,0)word"},
}


def client() -> MusicAPI:
    return MusicAPI("https://music.example", cookie="secret-cookie")


def test_parse_filters_noise_and_aligns_only_matching_lines():
    lyrics = parse_lyrics(NEW)
    assert [line.text for line in lyrics.lines] == [
        "first", "second", "third", "fourth", "fifth",
    ]
    assert [line.translation for line in lyrics.lines][:3] == ["一", "二", ""]
    assert lyrics.lines[0].roman == "ichi"
    assert lyrics.lines[1].roman == ""
    assert "word" not in {line.text for line in lyrics.lines}


def test_new_endpoint_without_cookie():
    async def run():
        api = client()
        api._get_json = AsyncMock(return_value=NEW)
        lyrics = await api.get_lyrics(7)
        assert len(lyrics.lines) == 5
        api._get_json.assert_awaited_once_with(
            "https://music.example/lyric/new", params={"id": 7}, use_auth=False
        )

    asyncio.run(run())


@pytest.mark.parametrize("first", [None, {"code": 200, "lrc": {"lyric": ""}}])
def test_legacy_endpoint_only_when_new_fails_or_has_no_original(first):
    async def run():
        api = client()
        api._get_json = AsyncMock(
            side_effect=[first, {"code": 200, "lrc": {"lyric": "[00:01.00]old"}}]
        )
        lyrics = await api.get_lyrics(7)
        assert [line.text for line in lyrics.lines] == ["old"]
        urls = [call.args[0] for call in api._get_json.await_args_list]
        assert urls == [
            "https://music.example/lyric/new", "https://music.example/lyric"
        ]
        assert all(
            call.kwargs["use_auth"] is False for call in api._get_json.await_args_list
        )

    asyncio.run(run())


def test_missing_translation_does_not_trigger_fallback():
    async def run():
        api = client()
        api._get_json = AsyncMock(
            return_value={"code": 200, "lrc": {"lyric": "[00:01.00]only"}}
        )
        lyrics = await api.get_lyrics(7)
        assert lyrics.lines[0].translation == ""
        api._get_json.assert_awaited_once()

    asyncio.run(run())


def test_pure_music_is_skipped_without_fallback():
    async def run():
        api = client()
        api._get_json = AsyncMock(
            return_value={"code": 200, "lrc": {"lyric": "[00:00.00]纯音乐，请欣赏"}}
        )
        assert await api.get_lyrics(7) is None
        api._get_json.assert_awaited_once()

    asyncio.run(run())


def test_timeouts_return_none_and_send_no_cookie():
    async def run():
        api = client()
        session = Mock()
        session.get.side_effect = TimeoutError
        api._get_session = AsyncMock(return_value=session)
        assert await api.get_lyrics(7) is None
        assert session.get.call_count == 2
        assert all(call.kwargs["headers"] is None for call in session.get.call_args_list)

    asyncio.run(run())


def test_concurrent_requests_share_one_lookup_and_are_cached():
    async def run():
        api = client()

        async def slow(*args, **kwargs):
            await asyncio.sleep(0.01)
            return NEW

        api._get_json = AsyncMock(side_effect=slow)
        results = await asyncio.gather(*(api.get_lyrics(7) for _ in range(3)))
        assert results[0] is results[1] is results[2]
        await api.get_lyrics(7)
        api._get_json.assert_awaited_once()
        await api.close()

    asyncio.run(run())


def test_format_is_capped_and_aligned():
    text = format_lyrics_message("Song", 7, parse_lyrics(NEW))
    lines = text.splitlines()
    assert lines[0] == "《Song》· 歌词"
    assert lines[1:6] == ["first", "一", "second", "二", "third"]
    assert "ichi" not in text and "对不上" not in text
    assert lines[-2:] == ["……", "https://music.163.com/song?id=7"]
    assert "fourth" in text and "fifth" not in text
    assert "ichi" in format_lyrics_message("Song", 7, parse_lyrics(NEW), romaji=True)


def test_full_text_is_still_one_bounded_message():
    body = "\n".join(f"[{i // 60:02}:{i % 60:02}.00]{'x' * 90}{i}" for i in range(200))
    lyrics = parse_lyrics({"code": 200, "lrc": {"lyric": body}})
    text = format_lyrics_message("Song", 7, lyrics, full=True)
    assert len(text) <= 1500
    assert text.splitlines()[-2:] == ["……", "https://music.163.com/song?id=7"]


# ---------- plugin delivery ----------
def lyric_plugin():
    plugin = MusicPlugin(None, {})
    plugin.music.get_lyrics = AsyncMock(return_value=parse_lyrics(NEW))
    plugin._send_trackable_text = AsyncMock()
    plugin._send_lyrics_forward = AsyncMock()
    plugin._send_song_info = AsyncMock(return_value="")
    plugin._send_card = AsyncMock(return_value=True)
    plugin._send_voice_loading_notice = AsyncMock(return_value=1)
    plugin._send_download_loading_notice = AsyncMock(return_value=1)
    plugin._recall_messages = AsyncMock()
    plugin.music.get_song_url = AsyncMock(return_value="https://cdn.example/a.mp3")
    plugin.music.get_cover = AsyncMock(return_value="")
    plugin.music.get_download_source = AsyncMock(
        return_value=DownloadSource("https://cdn.example/a.flac", ".flac", "lossless")
    )
    plugin._is_aiocqhttp_event = lambda event: True
    return plugin


SONG = {"id": 1, "name": "Song", "artist": "Artist"}


async def settle(plugin):
    await asyncio.gather(*plugin._background_tasks)


def test_play_triggers_exactly_one_lyric_message_after_voice():
    async def run():
        plugin = lyric_plugin()
        plugin._send_voice = AsyncMock(return_value=True)
        assert await plugin._send_song(FakeEvent(), dict(SONG)) is True
        await settle(plugin)
        plugin.music.get_lyrics.assert_awaited_once_with(1)
        plugin._send_lyrics_forward.assert_awaited_once()
        plugin._send_trackable_text.assert_not_awaited()
        assert plugin._send_lyrics_forward.await_args.args[1][0].startswith("《Song》· 歌词")
        await plugin.terminate()

    asyncio.run(run())


def test_download_triggers_exactly_one_lyric_message_after_upload():
    async def run():
        plugin = lyric_plugin()
        plugin._send_aiocqhttp_download_file = AsyncMock(return_value=True)
        assert await plugin._send_download(FakeEvent(), dict(SONG)) is True
        await settle(plugin)
        plugin.music.get_lyrics.assert_awaited_once_with(1)
        plugin._send_lyrics_forward.assert_awaited_once()
        await plugin.terminate()

    asyncio.run(run())


def test_failed_delivery_does_not_trigger():
    async def run():
        plugin = lyric_plugin()
        plugin._send_voice = AsyncMock(return_value=False)
        plugin._send_aiocqhttp_download_file = AsyncMock(return_value=False)
        event = FakeEvent()
        assert await plugin._send_song(event, dict(SONG)) is False
        assert await plugin._send_download(event, dict(SONG)) is False
        assert not plugin._background_tasks
        plugin.music.get_lyrics.assert_not_awaited()
        await plugin.terminate()

    asyncio.run(run())


def test_private_chat_gets_nothing_and_any_group_gets_lyrics():
    async def run():
        plugin = lyric_plugin()
        plugin._send_voice = AsyncMock(return_value=True)
        plugin._send_aiocqhttp_download_file = AsyncMock(return_value=True)
        private = FakeEvent(group="")
        await plugin._send_song(private, dict(SONG))
        await plugin._send_download(private, dict(SONG))
        assert not plugin._background_tasks
        plugin.music.get_lyrics.assert_not_awaited()
        await plugin._send_song(FakeEvent(group="any-group"), dict(SONG))
        await settle(plugin)
        plugin._send_lyrics_forward.assert_awaited_once()
        await plugin.terminate()

    asyncio.run(run())


def test_same_operation_sends_once_and_card_download_sends_lyrics():
    async def run():
        plugin = lyric_plugin()
        event = FakeEvent()
        plugin._schedule_lyrics(event, dict(SONG))
        plugin._schedule_lyrics(event, dict(SONG))
        await settle(plugin)
        plugin._send_lyrics_forward.assert_awaited_once()

        plugin.music.get_lyrics.reset_mock()
        plugin._send_lyrics_forward.reset_mock()
        plugin._send_aiocqhttp_message = AsyncMock(return_value=11)
        plugin._send_aiocqhttp_download_file = AsyncMock(return_value=True)
        await plugin._upload_card_song(FakeEvent(message_id=303), dict(SONG))
        await settle(plugin)
        plugin.music.get_lyrics.assert_awaited_once_with(1)
        plugin._send_lyrics_forward.assert_awaited_once()
        await plugin.terminate()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["missing", "timeout", "send"])
def test_lyric_problems_are_silent(failure):
    async def run():
        plugin = lyric_plugin()
        plugin._send_voice = AsyncMock(return_value=True)
        if failure == "missing":
            plugin.music.get_lyrics = AsyncMock(return_value=None)
        elif failure == "timeout":
            plugin.music.get_lyrics = AsyncMock(side_effect=TimeoutError)
        else:
            plugin._send_lyrics_forward = AsyncMock(side_effect=RuntimeError("boom"))
            plugin._send_trackable_text = AsyncMock(side_effect=RuntimeError("boom"))
        event = FakeEvent()
        assert await plugin._send_song(event, dict(SONG)) is True
        await settle(plugin)
        assert event.stopped and not event.sent
        if failure != "send":
            plugin._send_lyrics_forward.assert_not_awaited()
            plugin._send_trackable_text.assert_not_awaited()
        else:
            plugin._send_trackable_text.assert_awaited_once()
        await plugin.terminate()

    asyncio.run(run())


def test_config_schema_has_no_group_whitelist():
    import json
    from pathlib import Path

    schema = json.loads(
        (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text("utf-8")
    )
    assert "lyrics_groups" not in schema
    assert schema["lyrics_full_text"]["default"] is False
    assert schema["lyrics_romaji"]["default"] is False
    assert schema["lyrics_max_lines"]["default"] == 4


def test_short_forward_keeps_each_pair_in_its_own_node():
    nodes = format_lyrics_nodes("Song", 7, parse_lyrics(NEW), romaji=True)
    assert nodes == [
        "《Song》· 歌词\n\nfirst\nichi\n一",
        "second\n二",
        "third",
        "fourth\n\n……\nhttps://music.163.com/song?id=7",
    ]


@pytest.mark.parametrize("count", [11, 40, 41, 200])
def test_long_forward_groups_pairs_with_blank_lines(count):
    lyrics = Lyrics(tuple(LyricLine(i, f"L{i}", f"T{i}") for i in range(count)))
    nodes = format_lyrics_nodes("Song", 7, lyrics, full=True)
    assert len(nodes) <= 20
    assert "\n\n".join(nodes).split("\n\n")[1:-1] == [
        f"L{i}\nT{i}" for i in range(count)
    ]


def test_forward_counts_title_and_link_toward_node_limit():
    line = LyricLine(0, "a" * 100, "b" * 100, "c" * 10)
    nodes = format_lyrics_nodes(
        "歌" * 40, 12345678, Lyrics((line,) * 12), full=True, romaji=True
    )
    assert all(len(node) <= 450 for node in nodes)
    assert sum(node.count("a" * 100) for node in nodes) == 12


def test_nodes_split_every_few_lines_and_keep_link_last():
    body = "\n".join(f"[00:{i:02}.00]line{i}" for i in range(20))
    lyrics = parse_lyrics({"code": 200, "lrc": {"lyric": body}})
    nodes = format_lyrics_nodes("Song", 7, lyrics, full=True)
    assert [n.count("line") for n in nodes] == [6, 6, 6, 2]
    assert nodes[0].startswith("《Song》· 歌词\nline0")
    assert nodes[-1].endswith("https://music.163.com/song?id=7")
    assert all(len(n) < 1500 for n in nodes)
    partial = format_lyrics_nodes("Song", 7, lyrics)
    assert len(partial) == 1 and partial[0].count("line") == 4
    assert "……" in partial[0]

    long_body = "\n".join(f"[00:{i:02}.00]{'a' * 95}" for i in range(10))
    long_nodes = format_lyrics_nodes(
        "Song", 7, parse_lyrics({"code": 200, "lrc": {"lyric": long_body}}), full=True
    )
    assert len(long_nodes) >= 3


def test_forward_payload_goes_to_same_group_and_failure_falls_back():
    async def run():
        plugin = lyric_plugin()
        del plugin._send_lyrics_forward  # use the real method
        event = FakeEvent(group="123456")
        event.get_self_id = lambda: "10001"
        action = AsyncMock(return_value={"status": "ok", "retcode": 0})
        event.bot = SimpleNamespace(api=SimpleNamespace(call_action=action))
        plugin._schedule_lyrics(event, dict(SONG))
        await settle(plugin)
        action.assert_awaited_once()
        assert action.await_args.args[0] == "send_group_forward_msg"
        assert action.await_args.kwargs["group_id"] == 123456
        node = action.await_args.kwargs["messages"][0]
        assert node["type"] == "node"
        assert node["data"]["uin"] == "10001"
        assert node["data"]["name"] == "亚托莉"
        assert node["data"]["user_id"] == "10001"
        assert node["data"]["nickname"] == "亚托莉"
        assert node["data"]["content"][0]["data"]["text"].startswith("《Song》· 歌词")
        plugin._send_trackable_text.assert_not_awaited()

        action.side_effect = RuntimeError("nope")
        event2 = FakeEvent(group="123456", message_id=303)
        event2.get_self_id = lambda: "10001"
        event2.bot = event.bot
        plugin._schedule_lyrics(event2, dict(SONG))
        await settle(plugin)
        plugin._send_trackable_text.assert_awaited_once()
        await plugin.terminate()

    asyncio.run(run())
