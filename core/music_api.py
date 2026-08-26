from urllib.parse import urlsplit

import aiohttp
from astrbot.api import logger


REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=12, connect=4)
DEFAULT_AUDIO_QUALITY = "exhigh"
AUDIO_QUALITY_BITRATES = {
    "standard": 128000,
    "higher": 192000,
    "exhigh": 320000,
    "lossless": 999000,
    "hires": 999000,
}


class MusicAPI:
    """网易云音乐 Nodejs API 封装"""

    def __init__(
        self,
        base_url: str,
        audio_quality: str = DEFAULT_AUDIO_QUALITY,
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
        self._session = None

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

    async def get_song_url(self, song_id: int) -> str:
        """优先获取非试听的高音质播放地址，并兼容旧版接口。"""
        requests = (
            (
                "song/url/v1",
                {"id": song_id, "level": self.audio_quality},
            ),
            (
                "song/url",
                {"id": song_id, "br": AUDIO_QUALITY_BITRATES[self.audio_quality]},
            ),
        )
        preview_url = ""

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
            return preview_url

        logger.error("音源接口未返回可用地址")
        return ""

    @staticmethod
    def format_search_result(songs: list) -> str:
        lines = ["高性能的亚托莉为你找到了这些歌曲！"]
        for i, s in enumerate(songs, 1):
            lines.append(f"{i}. {s['name']} - {s['artist']}")
        lines.append("──────────────")
        lines.append("回复数字序号，亚托莉马上为你播放♪")
        return "\n".join(lines)

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()
