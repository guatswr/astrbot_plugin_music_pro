import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.music_api import DownloadTooLargeError, MusicAPI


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
    client = MusicAPI("https://music.example", audio_quality="standard")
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
    calls = client._get_json.await_args_list
    assert calls[0].kwargs == {
        "params": {"id": 1, "level": "standard"},
        "use_auth": True,
    }
    assert calls[1].kwargs == {
        "params": {"id": 1, "br": 128000},
        "use_auth": True,
    }


def test_song_url_accepts_independent_download_quality():
    client = MusicAPI(
        "https://music.example",
        audio_quality="standard",
        download_quality="hires",
    )
    client._get_json = AsyncMock(return_value={
        "code": 200,
        "data": [{
            "url": "https://music.example/full.flac",
            "freeTrialInfo": None,
        }],
    })

    result = asyncio.run(client.get_song_url(1, quality=client.download_quality))

    assert result == "https://music.example/full.flac"
    assert client._get_json.await_args.kwargs == {
        "params": {"id": 1, "level": "hires"},
        "use_auth": True,
    }


def test_song_download_rejects_preview_only_source():
    client = MusicAPI("https://music.example")
    client._get_json = AsyncMock(return_value={
        "code": 200,
        "data": [{
            "url": "https://music.example/preview.mp3",
            "freeTrialInfo": {"start": 0, "end": 30},
        }],
    })

    result = asyncio.run(client.get_song_url(1, allow_preview=False))

    assert result == ""
    assert client._get_json.await_count == 2


def test_authenticated_api_request_sends_cookie_header():
    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self, content_type=None):
            return {"code": 200}

    async def scenario():
        client = MusicAPI(
            "https://music.example",
            cookie="MUSIC_U=member-token; __csrf=csrf-token",
        )
        session = SimpleNamespace(get=Mock(return_value=Response()))
        client._get_session = AsyncMock(return_value=session)

        result = await client._get_json(
            "https://music.example/song/url/v1",
            params={"id": 1},
            use_auth=True,
        )

        assert result == {"code": 200}
        assert session.get.call_args.kwargs["headers"] == {
            "Cookie": "MUSIC_U=member-token; __csrf=csrf-token",
        }

    asyncio.run(scenario())


def test_external_request_does_not_receive_login_cookie():
    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self, content_type=None):
            return []

    async def scenario():
        client = MusicAPI(
            "https://music.example",
            cookie="MUSIC_U=member-token",
        )
        session = SimpleNamespace(get=Mock(return_value=Response()))
        client._get_session = AsyncMock(return_value=session)

        await client._get_json("https://covers.example/song/1")

        assert session.get.call_args.kwargs["headers"] is None

    asyncio.run(scenario())


def test_invalid_audio_quality_falls_back_to_exhigh():
    client = MusicAPI(
        "https://music.example",
        audio_quality="unknown",
        download_quality="unknown",
    )

    assert client.audio_quality == "exhigh"
    assert client.download_quality == "lossless"


def test_cookie_rejects_header_injection():
    client = MusicAPI(
        "https://music.example",
        cookie="MUSIC_U=token\r\nX-Injected: value",
    )

    assert client.configuration_error == "nodejs_cookie 不能包含换行符"


def test_search_result_uses_atri_voice():
    result = MusicAPI.format_search_result([
        {"name": "Song", "artist": "Artist"},
    ])

    assert "高性能的亚托莉" in result
    assert "亚托莉马上为你播放" in result


def test_download_search_result_uses_download_action():
    result = MusicAPI.format_search_result(
        [{"name": "Song", "artist": "Artist"}],
        operation="download",
    )

    assert "亚托莉马上为你下载" in result


def test_search_result_marks_local_library_song():
    result = MusicAPI.format_search_result([{
        "name": "Song",
        "artist": "Artist",
        "source": "library",
    }])

    assert "[曲库] Song - Artist" in result


def test_download_audio_streams_response_to_file(tmp_path):
    class Content:
        async def iter_chunked(self, size):
            yield b"first-"
            yield b"second"

    class Response:
        status = 200
        content = Content()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    async def scenario():
        client = MusicAPI("https://music.example")
        session = SimpleNamespace(get=Mock(return_value=Response()))
        client._get_session = AsyncMock(return_value=session)
        target = tmp_path / "Song-Artist.mp3"

        result = await client.download_audio(
            "https://music.example/full.mp3",
            target,
        )

        assert result is True
        assert target.read_bytes() == b"first-second"
        assert session.get.call_args.kwargs["timeout"].total == 300

    asyncio.run(scenario())


def test_download_audio_rejects_declared_oversized_file(tmp_path):
    class Response:
        status = 200
        headers = {"Content-Length": str(51 * 1024 * 1024)}
        content = SimpleNamespace()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    async def scenario():
        client = MusicAPI("https://music.example")
        session = SimpleNamespace(get=Mock(return_value=Response()))
        client._get_session = AsyncMock(return_value=session)
        target = tmp_path / "too-large.flac"

        with pytest.raises(DownloadTooLargeError):
            await client.download_audio(
                "https://music.example/full.flac",
                target,
                max_bytes=50 * 1024 * 1024,
            )

        assert not target.exists()

    asyncio.run(scenario())
