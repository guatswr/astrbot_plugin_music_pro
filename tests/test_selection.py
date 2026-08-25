import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_music_pro.main import MusicPlugin


class FakeEvent:
    def __init__(self, message="1", sender="user", group="group"):
        self.message_str = message
        self.sender = sender
        self.group = group
        self.sent = []
        self.stopped = False

    def get_platform_id(self):
        return "bot"

    def get_sender_id(self):
        return self.sender

    def get_group_id(self):
        return self.group

    def plain_result(self, text):
        return text

    def chain_result(self, chain):
        return chain

    def is_private_chat(self):
        return not self.group

    async def send(self, result):
        self.sent.append(result)

    def stop_event(self):
        self.stopped = True


def make_plugin():
    plugin = object.__new__(MusicPlugin)
    plugin._pending_selections = {}
    plugin._selection_timeouts = {}
    plugin._send_song = AsyncMock()
    return plugin


def test_plugin_injects_configured_audio_quality():
    plugin = MusicPlugin(None, {
        "nodejs_base_url": "https://music.example",
        "audio_quality": "lossless",
    })

    assert plugin.music.audio_quality == "lossless"


def test_selection_key_is_scoped_to_group_and_sender():
    first = FakeEvent(sender="user-a", group="group-a")
    second = FakeEvent(sender="user-b", group="group-a")

    assert MusicPlugin._selection_key(first) != MusicPlugin._selection_key(second)


def test_numeric_reply_sends_selected_song_and_clears_pending():
    async def scenario():
        plugin = make_plugin()
        event = FakeEvent(message="2")
        songs = [{"id": 1}, {"id": 2}]
        key = plugin._selection_key(event)
        plugin._pending_selections[key] = songs
        timeout_task = asyncio.create_task(asyncio.sleep(60))
        plugin._selection_timeouts[key] = timeout_task

        await plugin.on_selection(event)
        await asyncio.gather(timeout_task, return_exceptions=True)

        plugin._send_song.assert_awaited_once_with(event, songs[1])
        assert key not in plugin._pending_selections
        assert event.stopped

    asyncio.run(scenario())


def test_out_of_range_reply_keeps_pending_selection():
    async def scenario():
        plugin = make_plugin()
        event = FakeEvent(message="3")
        key = plugin._selection_key(event)
        plugin._pending_selections[key] = [{"id": 1}]

        await plugin.on_selection(event)

        plugin._send_song.assert_not_awaited()
        assert key in plugin._pending_selections
        assert event.sent == ["这个序号不对哦，请回复 1 到 1 之间的数字"]
        assert event.stopped

    asyncio.run(scenario())


def test_song_delivery_sends_card_and_voice():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin.music = SimpleNamespace(
            audio_quality="exhigh",
            get_song_url=AsyncMock(return_value="https://music.example/song.mp3"),
            get_cover=AsyncMock(return_value="https://music.example/cover.jpg"),
        )
        plugin._send_card = AsyncMock(return_value=True)
        plugin._send_voice_loading_notice = AsyncMock()
        plugin._send_voice = AsyncMock(return_value=True)
        event = FakeEvent()
        song = {"id": 1, "name": "Song", "artist": "Artist"}

        await plugin._send_song(event, song)

        plugin._send_card.assert_awaited_once_with(
            event,
            song,
            "https://music.example/song.mp3",
            "https://music.example/cover.jpg",
        )
        plugin._send_voice.assert_awaited_once_with(
            event,
            song,
            "https://music.example/song.mp3",
        )
        plugin._send_voice_loading_notice.assert_awaited_once_with(event)
        assert event.stopped

    asyncio.run(scenario())


def test_aiocqhttp_voice_uses_direct_url():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._is_aiocqhttp_event = lambda event: True
        event = FakeEvent()
        call_action = AsyncMock()
        event.bot = SimpleNamespace(api=SimpleNamespace(call_action=call_action))
        song = {"name": "Song", "artist": "Artist"}

        result = await plugin._send_voice(
            event,
            song,
            "https://music.example/song.mp3",
        )

        assert result is True
        payload = call_action.await_args.kwargs
        assert payload["message"][1] == {
            "type": "record",
            "data": {"file": "https://music.example/song.mp3"},
        }
        assert event.sent == []

    asyncio.run(scenario())


def test_direct_voice_failure_falls_back_to_compatible_send():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin._is_aiocqhttp_event = lambda event: True
        event = FakeEvent()
        call_action = AsyncMock(side_effect=RuntimeError("unsupported URL"))
        event.bot = SimpleNamespace(api=SimpleNamespace(call_action=call_action))
        song = {"name": "Song", "artist": "Artist"}

        result = await plugin._send_voice(
            event,
            song,
            "https://music.example/song.mp3",
        )

        assert result is True
        assert len(event.sent) == 1

    asyncio.run(scenario())


def test_loading_notice_uses_quality_estimate():
    async def scenario():
        plugin = object.__new__(MusicPlugin)
        plugin.music = SimpleNamespace(audio_quality="lossless")
        event = FakeEvent()

        await plugin._send_voice_loading_notice(event)

        assert "无损音质" in event.sent[0]
        assert "20～60 秒" in event.sent[0]

    asyncio.run(scenario())
