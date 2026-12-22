import asyncio
from io import BytesIO
from unittest.mock import AsyncMock

from PIL import Image

from core.music_api import MusicAPI
from core.song_info import SongInfo, lyric_types, parse_song_info
from core.song_poster import render_poster


def _block(title, values):
    return {"blockInfo": {
        "title": title,
        "wikiSubElementVos": [{"title": k, "content": v} for k, v in values.items()],
    }}


def _track():
    return {
        "id": 33367332, "name": "もうじき夏が終わるから",
        "al": {"name": "花と水飴、最終電車", "picUrl": "https://p1.music.126.net/a.jpg"},
        "ar": [{"name": "n-buna"}, {"name": "初音未来"}],
        "dt": 312293, "pop": 95, "mv": 0,
    }


def test_parse_track_scoped_facts_and_render():
    basic = _block("歌曲基本信息", {
        "BPM": "120", "语种": "日语", "发行时间": "2015-07-22",
    })
    summary = {
        "code": "SONG_PLAY_ABOUT_SONG_BASIC",
        "creatives": [{
            "uiElement": {"mainTitle": {"title": "曲风"}},
            "resources": [{"uiElement": {"mainTitle": {"title": "二次元-歌声合成"}}}],
        }],
    }
    info = parse_song_info(33367332, {
        "song/detail": {"songs": [{"id": 1}, _track()]},
        "song/wiki/summary": {"data": {"blocks": [{}, summary]}},
        "song/wiki/info": {"data": {"blocks": [{"rnData": {"blocks": [
            _block("推荐歌曲", {"BPM": 60}), basic,
        ]}}]}},
        "song/creators": {"data": {"songCreatorsRoleVos": [
            {"roleName": role, "creatorMetaVOS": [{"artistName": "n-buna"}]}
            for role in ("作词", "作曲", "编曲", "制作人")
        ]}},
        "comment/music": {"total": 10584},
        "song/chorus": {"data": [{"startTime": 137847, "endTime": 167764}]},
        "lyric/new": {"lrc": {"lyric": "[00:01.00]text"}},
    })
    assert info.bpm == 120 and info.genre == "二次元-歌声合成"
    assert info.artist == "n-buna / 初音未来" and info.language == "日语"
    assert info.released == "2015-07-22" and info.duration == 312
    assert info.credits == (("作词、作曲、编曲、制作人", "n-buna"),)
    assert info.chorus == (137, 167) and info.comments == 10584
    assert info.popularity == 95 and info.lyrics == ("原文",)
    assert "text" not in repr(info)
    png = render_poster(info, b"malformed", "无损音质")
    with Image.open(BytesIO(png)) as image:
        assert image.width == 1000 and image.height > 1200
        image.verify()


def test_invalid_or_missing_fields():
    assert parse_song_info(2, {"song/detail": {"songs": [_track()]}}) is None
    track = _track()
    track["al"]["picUrl"] = "https://p1.music.126.net.evil.example/test.png"
    info = parse_song_info(33367332, {
        "song/detail": {"songs": [track]},
        "song/wiki/info": {"data": {"blocks": [{"rnData": {"blocks": [
            _block("歌曲基本信息", {"BPM": "NaN"}),
        ]}}]}},
        "song/wiki/summary": {"data": {"blocks": [None, {"creatives": 1}]}},
        "song/chorus": {"data": [{"startTime": -1, "endTime": 1000000}]},
    })
    assert not info.bpm and not info.cover and not info.chorus and not info.genre
    assert not lyric_types({"lrc": {"lyric": "[00:00]纯音乐，请欣赏"}})
    assert lyric_types({
        "tlyric": {"lyric": "[00:01.00]翻译"},
        "yrc": {"lyric": "[1000,500](1000,500,0)字"},
        "romalrc": {"lyric": "[00:01]"},
    }) == ("翻译", "逐字")


def test_parallel_fetch_partial_failure_lyric_fallback_and_cache():
    async def scenario():
        api = MusicAPI("https://local.example", cookie="private")
        track = _track()

        async def fetch(url, *, params):
            if url.endswith("/song/detail"):
                assert params == {"ids": 33367332}
                return {"songs": [track]}
            if url.endswith("/song/wiki/info"):
                raise asyncio.TimeoutError
            if url.endswith("/lyric"):
                return {"lrc": {"lyric": "[00:02]sample"}}
            return {"code": 404}

        api._get_json = AsyncMock(side_effect=fetch)
        api._album_art = AsyncMock(return_value=b"")
        info, _ = await api.get_song_info(33367332)
        assert info.lyrics == ("原文",) and info.bpm == 0
        assert (await api.get_song_info(33367332))[0] == info
        api._album_art.assert_awaited_once()
        await api.close()
        assert not api._info_cache

    asyncio.run(scenario())


def test_long_titles_with_art_and_optional_fields():
    cover = BytesIO()
    Image.new("RGB", (240, 200), "red").save(cover, "JPEG")
    info = SongInfo(123, "Long title" * 30, "歌手" * 50)
    with Image.open(BytesIO(render_poster(info, cover.getvalue()))) as image:
        assert image.getpixel((231, 276))[0] > 240  # Cover center
        assert image.getpixel((119, 164))[0] < 100  # Outside the circular mask
        assert image.getpixel((390, 276))[0] < 100  # Grooves
        assert image.getpixel((53, 109)) == (221, 232, 231)  # Hero background
        assert image.getpixel((20, 20)) == (207, 222, 222)  # Masthead
        assert image.getpixel((20, 83)) == (186, 204, 204)  # Masthead divider
        assert image.height < 1000
