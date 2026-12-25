import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from astrbot.api import logger

from .lyrics import Lyrics, parse_lyrics
from .song_info import SongInfo, lyric_types, parse_song_info

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=12, connect=4)
DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=300, connect=10, sock_read=60)
LYRICS_CACHE_TTL = 600
LYRICS_MISS_TTL = 30
LYRICS_CACHE_MAX = 128
DEFAULT_AUDIO_QUALITY = "exhigh"
DEFAULT_DOWNLOAD_QUALITY = "lossless"
AUDIO_QUALITY_BITRATES = {
    "standard": 128000,
    "higher": 192000,
    "exhigh": 320000,
    "lossless": 999000,
    "hires": 999000,
}


DOWNLOAD_LEVELS = ("hires", "lossless", "exhigh", "higher", "standard")


@dataclass(frozen=True)
class DownloadSource:
    url: str = field(repr=False)
    extension: str
    quality: str
    size: int | None = None


class DownloadTooLargeError(Exception):
    """Raised when a streamed download exceeds its configured byte limit."""


class MusicAPI:
    """网易云音乐 Nodejs API 封装"""

    def __init__(
        self,
        base_url: str,
        audio_quality: str = DEFAULT_AUDIO_QUALITY,
        download_quality: str = DEFAULT_DOWNLOAD_QUALITY,
        cookie: str = "",
    ):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.cookie = str(cookie or "").strip()
        normalized_quality = str(audio_quality or "").strip().lower()
        if normalized_quality not in AUDIO_QUALITY_BITRATES:
            logger.warning(
                f"不支持的播放音质 {audio_quality!r}，将使用 {DEFAULT_AUDIO_QUALITY}"
            )
            normalized_quality = DEFAULT_AUDIO_QUALITY
        self.audio_quality = normalized_quality
        normalized_download_quality = str(download_quality or "").strip().lower()
        if normalized_download_quality not in AUDIO_QUALITY_BITRATES:
            logger.warning(
                f"不支持的下载音质 {download_quality!r}，"
                f"将使用 {DEFAULT_DOWNLOAD_QUALITY}"
            )
            normalized_download_quality = DEFAULT_DOWNLOAD_QUALITY
        self.download_quality = normalized_download_quality
        self._session = None
        self._info_cache: dict[int, tuple[float, SongInfo, bytes]] = {}
        self._info_slots = asyncio.Semaphore(2)
        self._lyrics_cache: dict[int, tuple[float, Lyrics | None]] = {}
        self._lyrics_inflight: dict[int, asyncio.Task] = {}

    @property
    def configuration_error(self) -> str:
        if not self.base_url:
            return "未配置 nodejs_base_url"
        try:
            parsed = urlsplit(self.base_url)
        except ValueError:
            return "nodejs_base_url 格式无效"
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return "nodejs_base_url 必须是有效的 HTTP(S) 地址"
        if "\r" in self.cookie or "\n" in self.cookie:
            return "nodejs_cookie 不能包含换行符"
        return ""

    def _api_url(self, path: str) -> str:
        """Return a validated API URL, or an empty string when misconfigured."""
        error = self.configuration_error
        if error:
            logger.error(error)
            return ""
        return f"{self.base_url}/{path.lstrip('/')}"

    @staticmethod
    def _is_http_url(value) -> bool:
        if not isinstance(value, str):
            return False
        try:
            parsed = urlsplit(value)
        except ValueError:
            return False
        return parsed.scheme in {"http", "https"} and bool(parsed.netloc)

    async def _get_json(
        self,
        url: str,
        *,
        params: dict | None = None,
        use_auth: bool = False,
    ):
        """Fetch JSON with bounded latency and basic response validation."""
        if not url:
            return None
        session = await self._get_session()
        headers = {"Cookie": self.cookie} if use_auth and self.cookie else None
        try:
            async with session.get(
                url,
                params=params,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    logger.warning(f"API 请求失败: HTTP {resp.status} ({url})")
                    return None
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            logger.warning(f"API 请求异常 ({url}): {type(e).__name__}: {e}")
            return None

    async def _get_session(self):
        if not self._session or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def playlist_ids(self, playlist_id: int) -> list[int]:
        """Use trackIds because tracks may contain only the first page."""
        data = await self._get_json(
            self._api_url("playlist/detail"), params={"id": playlist_id}, use_auth=True
        )
        if not isinstance(data, dict) or data.get("code") != 200:
            return []
        playlist = data.get("playlist")
        if not isinstance(playlist, dict):
            return []
        tracks = playlist.get("trackIds") or playlist.get("tracks")
        if not isinstance(tracks, list):
            return []
        return list(dict.fromkeys(
            item["id"] for item in tracks
            if isinstance(item, dict) and type(item.get("id")) is int
            and item["id"] > 0
        ))

    async def search(self, keyword: str, limit: int = 10) -> list:
        url = self._api_url("search")
        params = {"keywords": keyword, "limit": limit}
        data = await self._get_json(url, params=params, use_auth=True)
        if not isinstance(data, dict) or data.get("code") != 200:
            logger.error("搜索接口返回无效数据")
            return []

        result = data.get("result")
        if not isinstance(result, dict):
            return []
        raw_songs = result.get("songs", [])
        if not isinstance(raw_songs, list):
            return []

        songs = []
        for item in raw_songs:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            artists = item.get("artists", [])
            first_artist = (
                artists[0] if isinstance(artists, list) and artists else {}
            )
            artist = (
                first_artist.get("name") or "未知歌手"
                if isinstance(first_artist, dict)
                else "未知歌手"
            )
            songs.append({
                "id": item["id"],
                "name": item.get("name") or "未知歌曲",
                "artist": artist,
                "cover": "",
            })
        return songs

    async def _album_art(self, url: str) -> bytes:
        """Fetch a small NetEase thumbnail without forwarding login headers."""
        if not url:
            return b""
        session = await self._get_session()
        try:
            async with session.get(
                url, params={"param": "480y480"}, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=1.5),
            ) as response:
                if response.status == 200:
                    buf = bytearray()
                    async for chunk in response.content.iter_chunked(32768):
                        if len(buf) + len(chunk) > 512 * 1024:
                            return b""
                        buf.extend(chunk)
                    return bytes(buf)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass
        return b""

    async def get_song_info(self, song_id: int) -> tuple[SongInfo | None, bytes]:
        """Fetch public metadata concurrently and cache only normalized facts."""
        async with self._info_slots:
            cached = self._info_cache.get(song_id)
            if cached and cached[0] > time.monotonic():
                return cached[1], cached[2]

            async def fetch(path: str) -> dict:
                params = {"ids" if path == "song/detail" else "id": song_id}
                if path == "comment/music":
                    params["limit"] = 1
                try:
                    result = await asyncio.wait_for(
                        self._get_json(self._api_url(path), params=params), 1.8
                    )
                except asyncio.TimeoutError:
                    return {}
                if not isinstance(result, dict) or result.get("code", 200) != 200:
                    return {}
                return result

            async def lyrics() -> dict:
                result = await fetch("lyric/new")
                if result.get("nolyric") or lyric_types(result):
                    return result
                return await fetch("lyric")

            paths = (
                "song/detail", "song/wiki/summary", "song/wiki/info",
                "song/creators", "comment/music", "song/chorus", "lyric/new",
            )
            values = await asyncio.gather(
                *(lyrics() if p == "lyric/new" else fetch(p) for p in paths),
                return_exceptions=True,
            )
            info = parse_song_info(song_id, dict(zip(paths, values)))
            if not info:
                return None, b""
            art = await self._album_art(info.cover)
            if song_id not in self._info_cache and len(self._info_cache) >= 24:
                self._info_cache.pop(next(iter(self._info_cache)))
            ttl = 1800 if info.genre and info.bpm else 90
            self._info_cache[song_id] = (time.monotonic() + ttl, info, art)
            return info, art

    async def get_song_metadata(self, song_id: int) -> tuple[str, str] | None:
        """Resolve (title, artist) from cache or song/detail without credentials."""
        cached = self._info_cache.get(song_id)
        if cached and cached[0] > time.monotonic():
            return cached[1].title, cached[1].artist
        data = await self._get_json(
            self._api_url("song/detail"),
            params={"ids": song_id},
            use_auth=False,
        )
        info = parse_song_info(song_id, {"song/detail": data})
        if not info:
            return None
        return info.title, info.artist

    async def get_cover(self, song_id: int) -> str:
        """通过 meting API 获取封面真实地址"""
        info_url = f"https://api.qijieya.cn/meting/?type=song&id={song_id}"
        data = await self._get_json(info_url)
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            return ""
        pic_url = data[0].get("pic", "")
        if not self._is_http_url(pic_url):
            return ""

        session = await self._get_session()
        try:
            async with session.get(
                pic_url,
                allow_redirects=True,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                if resp.status == 200 and resp.url.scheme in {"http", "https"}:
                    return str(resp.url)
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            logger.warning(f"获取封面失败: {type(e).__name__}: {e}")
        return ""

    async def _song_sources(self, song_id: int, quality: str) -> AsyncIterator[dict]:
        """Try both API versions, retaining metadata for quality selection."""
        requests = (
            (
                "song/url/v1",
                {"id": song_id, "level": quality},
            ),
            (
                "song/url",
                {"id": song_id, "br": AUDIO_QUALITY_BITRATES[quality]},
            ),
        )

        for path, params in requests:
            data = await self._get_json(
                self._api_url(path),
                params=params,
                use_auth=True,
            )
            if not isinstance(data, dict) or data.get("code") != 200:
                continue
            songs = data.get("data", [])
            if (
                not isinstance(songs, list)
                or not songs
                or not isinstance(songs[0], dict)
            ):
                continue

            song = songs[0]
            audio_url = song.get("url", "") or ""
            if not self._is_http_url(audio_url):
                continue
            yield song

    async def _probe_format(self, url: str) -> str | None:
        """Read only the file signature, without API credentials or redirects."""
        session = await self._get_session()
        try:
            async with session.get(
                url,
                headers={"Range": "bytes=0-11", "Accept-Encoding": "identity"},
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as response:
                if response.status not in (200, 206):
                    return None
                header = await response.content.readexactly(12)
        except (
            aiohttp.ClientError, asyncio.TimeoutError,
            asyncio.IncompleteReadError, ValueError,
        ):
            return None
        if header.startswith(b"fLaC"):
            return "flac"
        if header.startswith(b"ID3") or header[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xe3"):
            return "mp3"
        if header.startswith(b"OggS"):
            return "ogg"
        if header[4:8] == b"ftyp":
            return "m4a"
        if header[:2] in (b"\xff\xf1", b"\xff\xf9"):
            return "aac"
        return None

    async def get_download_source(
        self, song_id: int, quality: str = DEFAULT_DOWNLOAD_QUALITY,
        *, lossless_only: bool = False,
    ) -> DownloadSource | None:
        """Compare complete sources, including silent downgrades from either API."""
        best = None
        best_rate = -1
        probes: dict[str, str | None] = {}
        for level_request in DOWNLOAD_LEVELS[DOWNLOAD_LEVELS.index(quality):]:
            async for song in self._song_sources(song_id, level_request):
                if (
                    str(song.get("id")) != str(song_id)
                    or song.get("code", 200) != 200
                    or song.get("freeTrialInfo") is not None
                ):
                    continue
                url = song["url"]
                level = song.get("level")
                suffix = Path(urlsplit(url).path).suffix.lower()
                formats = {
                    str(song[key]).lower()
                    for key in ("type", "encodeType")
                    if song.get(key)
                }
                if suffix in (".flac", ".mp3", ".aac", ".m4a", ".ogg", ".wav"):
                    formats.add(suffix[1:])
                # Real FLAC responses sometimes carry encodeType=mp3.
                if len(formats) != 1 or (
                    level in ("lossless", "hires") and "flac" not in formats
                ):
                    if url not in probes:
                        probes[url] = await self._probe_format(url)
                        logger.info(
                            f"歌曲 {song_id} 格式核验结果: {probes[url] or '无法确认'}"
                        )
                    fmt = probes[url]
                else:
                    fmt = formats.pop()
                size = song.get("size")
                if type(size) is not int or size <= 0:
                    size = None
                if fmt == "flac" and level in (None, "lossless", "hires"):
                    return DownloadSource(url, ".flac", level or "lossless", size)
                if lossless_only or fmt not in ("mp3", "aac", "m4a", "ogg"):
                    continue
                rate = song.get("br")
                if type(rate) is not int or not 0 < rate <= 320000:
                    rate = AUDIO_QUALITY_BITRATES.get(str(level), 0)
                    if rate > 320000:
                        rate = 0
                if rate > best_rate:
                    quality_key = next(
                        (key for key in ("exhigh", "higher", "standard")
                         if rate == AUDIO_QUALITY_BITRATES[key]),
                        f"{rate / 1000:g} kbps" if rate else fmt.upper(),
                    )
                    best = DownloadSource(url, "." + fmt, quality_key, size)
                    best_rate = rate
                    if rate >= AUDIO_QUALITY_BITRATES[level_request]:
                        return best
            if lossless_only or best_rate >= min(AUDIO_QUALITY_BITRATES[level_request], 320000):
                break
        return best

    async def get_song_url(
        self,
        song_id: int,
        quality: str | None = None,
        allow_preview: bool = True,
    ) -> str:
        """优先获取非试听的高音质播放地址，并兼容旧版接口。"""
        selected_quality = str(quality or self.audio_quality).strip().lower()
        if selected_quality not in AUDIO_QUALITY_BITRATES:
            logger.warning(
                f"不支持的临时音质 {quality!r}，将使用 {self.audio_quality}"
            )
            selected_quality = self.audio_quality
        preview_url = ""
        async for song in self._song_sources(song_id, selected_quality):
            audio_url = song["url"]
            if not song.get("freeTrialInfo"):
                return audio_url
            if not preview_url:
                preview_url = audio_url

        if preview_url:
            if self.cookie:
                logger.warning(
                    "音乐服务仅返回试听音源，请检查登录 Cookie 是否过期及账号权限"
                )
            else:
                logger.warning(
                    "音乐服务仅返回试听音源；会员歌曲需配置 nodejs_cookie"
                )
            if not allow_preview:
                logger.error("下载歌曲不使用试听音源")
                return ""
            return preview_url

        logger.error("音源接口未返回可用地址")
        return ""

    async def download_audio(
        self,
        audio_url: str,
        target_path: str | Path,
        max_bytes: int | None = None,
    ) -> bool:
        """Stream an audio URL to disk without buffering the whole song."""
        if not self._is_http_url(audio_url):
            logger.error("拒绝下载无效的音频地址")
            return False

        target = Path(target_path)
        session = await self._get_session()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            async with session.get(audio_url, timeout=DOWNLOAD_TIMEOUT) as resp:
                if resp.status not in {200, 206}:
                    logger.warning(f"音频下载失败: HTTP {resp.status}")
                    return False
                content_length = getattr(resp, "headers", {}).get("Content-Length")
                if (
                    max_bytes is not None
                    and content_length
                    and int(content_length) > max_bytes
                ):
                    raise DownloadTooLargeError
                written = 0
                with target.open("wb") as file_obj:
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        if not chunk:
                            continue
                        if max_bytes is not None and written + len(chunk) > max_bytes:
                            raise DownloadTooLargeError
                        file_obj.write(chunk)
                        written += len(chunk)
                if written == 0:
                    logger.warning("音频下载失败: 响应内容为空")
                    target.unlink(missing_ok=True)
                    return False
                return True
        except DownloadTooLargeError:
            target.unlink(missing_ok=True)
            raise
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError) as e:
            logger.warning(f"音频下载异常: {type(e).__name__}: {e}")
            target.unlink(missing_ok=True)
            return False

    async def get_lyrics(self, song_id) -> Lyrics | None:
        """Fetch lyrics without credentials; concurrent calls share one request."""
        try:
            sid = int(song_id)
        except (TypeError, ValueError):
            return None
        if sid <= 0:
            return None
        hit = self._lyrics_cache.get(sid)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        task = self._lyrics_inflight.get(sid)
        if task is None:
            task = asyncio.create_task(self._load_lyrics(sid))
            self._lyrics_inflight[sid] = task

            def forget(done: asyncio.Task, key: int = sid) -> None:
                if self._lyrics_inflight.get(key) is done:
                    del self._lyrics_inflight[key]

            task.add_done_callback(forget)
        return await asyncio.shield(task)

    async def _load_lyrics(self, sid: int) -> Lyrics | None:
        lyrics = None
        # The new endpoint first; the legacy one only when it failed or had no original.
        for path in ("lyric/new", "lyric"):
            data = await self._get_json(
                self._api_url(path), params={"id": sid}, use_auth=False
            )
            lyrics = parse_lyrics(data)
            if lyrics is not None:
                break
        if lyrics is not None and lyrics.instrumental:
            lyrics = None
        if len(self._lyrics_cache) >= LYRICS_CACHE_MAX:
            self._lyrics_cache.pop(next(iter(self._lyrics_cache)))
        ttl = LYRICS_CACHE_TTL if lyrics else LYRICS_MISS_TTL
        self._lyrics_cache[sid] = (time.monotonic() + ttl, lyrics)
        return lyrics

    @staticmethod
    def format_search_result(songs: list, operation: str = "play") -> str:
        actions = {
            "download": "下载",
            "broadcast": "准备群发",
        }
        action = actions.get(operation, "播放")
        lines = ["高性能的亚托莉为你找到了这些歌曲！"]
        for i, s in enumerate(songs, 1):
            source = "[曲库] " if s.get("source") == "library" else ""
            lines.append(f"{i}. {source}{s['name']} - {s['artist']}")
        lines.append("──────────────")
        lines.append(f"回复数字序号，亚托莉马上为你{action}♪")
        return "\n".join(lines)

    async def close(self):
        self._info_cache.clear()
        self._lyrics_cache.clear()
        for task in list(self._lyrics_inflight.values()):
            task.cancel()
        self._lyrics_inflight.clear()
        if self._session and not self._session.closed:
            await self._session.close()
