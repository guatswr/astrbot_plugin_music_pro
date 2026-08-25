import asyncio
from unittest.mock import AsyncMock

from core.music_api import MusicAPI


def test_api_url_accepts_http_and_https():
    assert MusicAPI("")._api_url("search") == ""
    assert (
        MusicAPI("http://example.com")._api_url("search")
        == "http://example.com/search"
    )
    assert (
        MusicAPI("http://localhost:3000/")._api_url("search")
        == "http://localhost:3000/search"
    )
    assert (
        MusicAPI("https://music.example/")._api_url("song/url")
        == "https://music.example/song/url"
    )


def test_search_skips_malformed_songs():
    client = MusicAPI("https://music.example")
    client._get_json = AsyncMock(return_value={
        "code": 200,
        "result": {
            "songs": [
                {"id": 1, "name": "Song", "artists": [{}]},
                {"name": "missing id", "artists": []},
                "malformed",
            ]
        },
    })

    result = asyncio.run(client.search("Song"))

    assert result == [{
        "id": 1,
        "name": "Song",
        "artist": "未知歌手",
        "cover": "",
    }]


def test_song_url_rejects_non_http_values():
    client = MusicAPI("https://music.example")
    client._get_json = AsyncMock(return_value={
        "code": 200,
        "data": [{"url": "file:///etc/passwd"}],
    })

    assert asyncio.run(client.get_song_url(1)) == ""


def test_song_url_falls_back_when_new_api_returns_preview():
    client = MusicAPI("https://music.example")
    client._get_json = AsyncMock(side_effect=[
        {
            "code": 200,
            "data": [{
                "url": "https://music.example/preview.mp3",
                "freeTrialInfo": {"start": 0, "end": 30},
            }],
        },
        {
            "code": 200,
            "data": [{
                "url": "https://music.example/full.mp3",
                "freeTrialInfo": None,
            }],
        },
    ])

    result = asyncio.run(client.get_song_url(1))

    assert result == "https://music.example/full.mp3"
    assert client._get_json.await_count == 2


def test_search_result_uses_atri_voice():
    result = MusicAPI.format_search_result([
        {"name": "Song", "artist": "Artist"},
    ])

    assert "高性能的亚托莉" in result
    assert "亚托莉马上为你播放" in result
