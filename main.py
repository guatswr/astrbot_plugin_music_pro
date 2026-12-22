import asyncio
import base64
import json
import random
import re
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.api import logger
from astrbot.api.message_components import File, Plain
from astrbot.core.message.components import Record
from astrbot.core.config.astrbot_config import AstrBotConfig

from .core.music_api import DOWNLOAD_LEVELS, DownloadSource, DownloadTooLargeError, MusicAPI
from .core.lyrics import format_lyrics_message, format_lyrics_nodes
from .core.music_card import parse_music_card, parse_music_link
from .core.card_signer import CardSigner
from .core.local_library import LocalMusicLibrary
from .core.daily import BEIJING, DailyHistory, DailyPlan, GroupTarget, parse_plans


VOICE_LOADING_ESTIMATES = {
    "standard": (5, 15),
    "higher": (5, 20),
    "exhigh": (10, 30),
    "lossless": (20, 60),
    "hires": (30, 90),
}
QUALITY_DISPLAY_NAMES = {
    "standard": "标准音质",
    "higher": "较高音质",
    "exhigh": "极高音质",
    "lossless": "无损音质",
    "hires": "Hi-Res 音质",
}
MAX_LIBRARY_FILE_SIZE = 50 * 1024 * 1024
LIBRARY_METADATA_TIMEOUT = 120
LIBRARY_FILE_TIMEOUT = 300
LIBRARY_VOICE_TRANSCODE_TIMEOUT = 180
DIRECT_MP3_SIZE_LIMIT = 12 * 1024 * 1024
LIBRARY_SEND_CONCURRENCY = 2
LYRICS_TIMEOUT = 15
LYRICS_MAX_PENDING = 8


@dataclass
class PendingSelection:
    songs: list[dict]
    prompt_message_id: Any = None
    operation: str = "play"


@dataclass
class LibraryUploadSession:
    stage: str = "metadata"
    name: str = ""
    artist: str = ""
    timeout_task: asyncio.Task | None = None
    message_ids: list[Any] = field(default_factory=list)
    notice_text: str = ""
    processed_message_ids: set[str] = field(default_factory=set)


@register("music_pro", "一只小白", "点歌插件Pro", "v1.11.0")
class MusicPlugin(Star):

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = config
        base_url = config.get("nodejs_base_url", "")
        audio_quality = config.get("audio_quality", "exhigh")
        download_quality = config.get("download_quality", "lossless")
        nodejs_cookie = config.get("nodejs_cookie", "")

        self.music = MusicAPI(
            base_url,
            audio_quality=audio_quality,
            download_quality=download_quality,
            cookie=nodejs_cookie,
        )
        self.signer = CardSigner()
        self.library = LocalMusicLibrary(
            StarTools.get_data_dir("astrbot_plugin_music_pro")
        )
        self._pending_selections: dict[str, PendingSelection] = {}
        self._selection_timeouts: dict[str, asyncio.Task] = {}
        self._library_uploads: dict[str, LibraryUploadSession] = {}
        self._background_tasks: set[asyncio.Task] = set()
        self._recent_cards: deque[tuple[str, str, str]] = deque(maxlen=256)
        self._card_slots = asyncio.Semaphore(2)
        self._lyrics_pending = 0
        self._recent_lyrics: deque[tuple[str, str, str]] = deque(maxlen=64)
        self._library_voice_locks: dict[str, asyncio.Lock] = {}
        self._library_send_semaphore = asyncio.Semaphore(
            LIBRARY_SEND_CONCURRENCY
        )

    async def initialize(self) -> None:
        for plan in parse_plans(self.cfg.get("daily_music") or []):
            self._start_background_task(self._daily_loop(plan), "每日推歌")

    async def _daily_loop(self, plan: DailyPlan) -> None:
        finished = None
        while True:
            now = datetime.now(BEIJING)
            if plan.due(now) and finished != now.date():
                try:
                    if await asyncio.wait_for(self._push_daily(plan, now.date()), 300):
                        finished = now.date()
                except Exception as error:
                    logger.warning(f"群 {plan.group_id} 每日推歌失败: {type(error).__name__}")
            await asyncio.sleep(30)

    async def _push_daily(self, plan: DailyPlan, today: date) -> bool:
        """Retry temporary failures only until the greeting has been delivered."""
        history = DailyHistory(self.library.root.parent, plan.group_id, today)
        if history.today in history.entries:
            return True
        platform = self.context.get_platform_inst(plan.platform_id)
        if not platform or platform.meta().name != "aiocqhttp":
            logger.warning(f"群 {plan.group_id} 每日推歌未找到 aiocqhttp 实例")
            return False
        target = GroupTarget(platform.get_client(), plan.group_id)
        tracks = await self.music.playlist_ids(plan.playlist_id)
        if not tracks:
            logger.warning(f"群 {plan.group_id} 每日推歌未读取到歌单歌曲")
            return False
        candidates = list(set(tracks).difference(history.entries.values()))
        for sid in random.sample(candidates, min(10, len(candidates))):
            source = await self.music.get_download_source(
                sid, "lossless", lossless_only=True
            )
            if not source:
                continue
            metadata = await self.music.get_song_metadata(sid)
            if not metadata:
                continue
            song = {"id": sid, "name": metadata[0], "artist": metadata[1]}
            greeting = f"早上好，今日份的推歌是《{song['name']}》，祝今天一切顺利~"
            await self._send_aiocqhttp_message(
                target, [{"type": "text", "data": {"text": greeting}}]
            )
            try:
                history.record(sid)
            except OSError as error:
                logger.error(f"每日推歌历史写入失败: {type(error).__name__}")
            await self._send_daily_media(target, song, source)
            return True
        logger.warning(f"群 {plan.group_id} 今日未选到符合去重要求的无损歌曲")
        return True

    async def _send_daily_media(
        self, target: GroupTarget, song: dict, source: DownloadSource
    ) -> None:
        await self._send_song_info(target, song, source)
        try:
            voice = await self.music.get_song_url(song["id"], "exhigh", allow_preview=False)
            await self._send_aiocqhttp_message(
                target, [{"type": "record", "data": {"file": voice or source.url}}]
            )
        except Exception as error:
            logger.warning(f"每日推歌语音失败，继续上传文件: {type(error).__name__}")
        filename = self._download_filename(song, source.url, extension=source.extension)
        if not await self._send_aiocqhttp_download_file(
            target, filename, source.url, source.size
        ):
            await self._send_aiocqhttp_message(
                target, [{"type": "text", "data": {"text": source.url}}]
            )

    async def terminate(self):
        timeout_tasks = list(self._selection_timeouts.values())
        timeout_tasks.extend(
            session.timeout_task
            for session in self._library_uploads.values()
            if session.timeout_task is not None
        )
        for task in timeout_tasks:
            task.cancel()
        if timeout_tasks:
            await asyncio.gather(*timeout_tasks, return_exceptions=True)
        background_tasks = list(self._background_tasks)
        for task in background_tasks:
            task.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)
        self._pending_selections.clear()
        self._selection_timeouts.clear()
        self._library_uploads.clear()
        self._background_tasks.clear()
        self._library_voice_locks.clear()
        await self.music.close()
        await self.signer.close()

    def _start_background_task(
        self,
        coroutine,
        description: str,
    ) -> asyncio.Task:
        tasks = getattr(self, "_background_tasks", None)
        if tasks is None:
            tasks = set()
            self._background_tasks = tasks
        task = asyncio.create_task(coroutine)
        tasks.add(task)

        def finish(completed: asyncio.Task) -> None:
            tasks.discard(completed)
            if completed.cancelled():
                return
            try:
                error = completed.exception()
            except asyncio.CancelledError:
                return
            if error:
                logger.error(f"{description}失败: {error}")

        task.add_done_callback(finish)
        return task

    @staticmethod
    def _extract_keyword(
        message: str,
        prefixes: tuple[str, ...] = ("/点歌", "点歌"),
    ) -> str:
        text = message.strip()
        for prefix in prefixes:
            if text.startswith(prefix):
                return text[len(prefix):].strip()
        return text

    @staticmethod
    def _selection_key(event: AstrMessageEvent) -> str:
        """Build a stable, per-user chat key independent of unique_session."""
        platform_id = event.get_platform_id()
        sender_id = event.get_sender_id()
        group_id = event.get_group_id()
        chat_id = f"group:{group_id}" if group_id else f"private:{sender_id}"
        return f"{platform_id}:{chat_id}:user:{sender_id}"

    def _clear_pending_selection(self, key: str) -> PendingSelection | None:
        pending = self._pending_selections.pop(key, None)
        timeout_task = self._selection_timeouts.pop(key, None)
        if timeout_task and timeout_task is not asyncio.current_task():
            timeout_task.cancel()
        return pending

    async def _expire_selection(self, key: str, event: AstrMessageEvent) -> None:
        try:
            await asyncio.sleep(60)
            if key not in self._pending_selections:
                return
            pending = self._clear_pending_selection(key)
            if pending and pending.prompt_message_id is not None:
                await self._recall_messages(event, pending.prompt_message_id)
            command = (
                "/下载歌曲 歌名"
                if pending and pending.operation == "download"
                else "/点歌 歌名"
            )
            await event.send(
                event.plain_result(f"选择时间到啦，请重新告诉亚托莉：{command}")
            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"发送点歌超时提示失败: {e}")

    async def _set_pending_selection(
        self,
        event: AstrMessageEvent,
        songs: list[dict],
        prompt_message_id: Any = None,
        operation: str = "play",
    ) -> None:
        key = self._selection_key(event)
        previous = self._clear_pending_selection(key)
        if previous and previous.prompt_message_id is not None:
            await self._recall_messages(event, previous.prompt_message_id)
        self._pending_selections[key] = PendingSelection(
            songs=songs,
            prompt_message_id=prompt_message_id,
            operation=operation,
        )
        self._selection_timeouts[key] = asyncio.create_task(
            self._expire_selection(key, event)
        )

    def _clear_library_upload(self, key: str) -> LibraryUploadSession | None:
        session = self._library_uploads.pop(key, None)
        if (
            session
            and session.timeout_task
            and session.timeout_task is not asyncio.current_task()
        ):
            session.timeout_task.cancel()
        return session

    async def _expire_library_upload(
        self,
        key: str,
        event: AstrMessageEvent,
        expected_stage: str,
    ) -> None:
        delay = (
            LIBRARY_METADATA_TIMEOUT
            if expected_stage == "metadata"
            else LIBRARY_FILE_TIMEOUT
        )
        try:
            await asyncio.sleep(delay)
            session = self._library_uploads.get(key)
            if not session or session.stage != expected_stage:
                return
            expired = self._clear_library_upload(key)
            if expired:
                await self._recall_messages(event, *expired.message_ids)
            await self._send_trackable_text(
                event,
                "曲库上传已超时，需要的话请重新发送 /曲库上传",
            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"发送曲库上传超时提示失败: {e}")

    def _reset_library_upload_timeout(
        self,
        key: str,
        event: AstrMessageEvent,
    ) -> None:
        session = self._library_uploads.get(key)
        if not session:
            return
        if session.timeout_task:
            session.timeout_task.cancel()
        session.timeout_task = asyncio.create_task(
            self._expire_library_upload(key, event, session.stage)
        )

    @staticmethod
    def _parse_library_metadata(text: str) -> tuple[str, str] | None:
        separators = list(re.finditer(r"\s*[-－—]\s*", text.strip()))
        if not separators:
            return None
        separator = separators[-1]
        name = text[:separator.start()].strip()
        artist = text[separator.end():].strip()
        if not name or not artist or len(name) > 100 or len(artist) > 100:
            return None
        return name, artist

    @staticmethod
    def _declared_file_size(event: AstrMessageEvent, component: File) -> int | None:
        sizes = []
        for attribute in ("size", "file_size", "size_bytes"):
            value = getattr(component, attribute, None)
            try:
                if value is not None:
                    sizes.append(int(value))
            except (TypeError, ValueError):
                pass

        raw_event = getattr(getattr(event, "message_obj", None), "raw_message", None)
        raw_segments = None
        if isinstance(raw_event, dict):
            raw_segments = raw_event.get("message")
        else:
            raw_segments = getattr(raw_event, "message", None)
            if raw_segments is None and hasattr(raw_event, "get"):
                raw_segments = raw_event.get("message")
        if not isinstance(raw_segments, list):
            return max(sizes) if sizes else None
        for segment in raw_segments:
            if not isinstance(segment, dict) or segment.get("type") != "file":
                continue
            data = segment.get("data")
            if not isinstance(data, dict):
                continue
            for key in ("file_size", "size"):
                try:
                    if data.get(key) is not None:
                        sizes.append(int(data[key]))
                except (TypeError, ValueError):
                    pass
        return max(sizes) if sizes else None

    @staticmethod
    def _copy_local_file_limited(source: Path, destination: Path) -> None:
        written = 0
        with source.open("rb") as source_file, destination.open("wb") as output:
            while chunk := source_file.read(256 * 1024):
                if written + len(chunk) > MAX_LIBRARY_FILE_SIZE:
                    raise DownloadTooLargeError
                output.write(chunk)
                written += len(chunk)

    async def _store_library_file(
        self,
        component: File,
        name: str,
        artist: str,
    ) -> dict:
        original_name = str(component.name or "audio")
        source = await component.get_file(allow_return_url=True)
        if not source:
            raise ValueError("无法取得上传文件")

        source_name = original_name
        if not Path(source_name).suffix and MusicAPI._is_http_url(source):
            source_name = Path(urlsplit(source).path).name
        extension = self.library.validate_extension(source_name)
        if not extension:
            raise ValueError("仅支持 mp3、flac、m4a、aac、ogg、opus、wav、wma、ape")

        staging_path = self.library.create_staging_path(extension)
        try:
            if MusicAPI._is_http_url(source):
                downloaded = await self.music.download_audio(
                    source,
                    staging_path,
                    max_bytes=MAX_LIBRARY_FILE_SIZE,
                )
                if not downloaded:
                    raise ValueError("音频文件下载失败")
            else:
                local_source = Path(await component.get_file()).resolve(strict=True)
                if local_source.stat().st_size > MAX_LIBRARY_FILE_SIZE:
                    raise DownloadTooLargeError
                await asyncio.to_thread(
                    self._copy_local_file_limited,
                    local_source,
                    staging_path,
                )

            size_bytes = staging_path.stat().st_size
            if size_bytes <= 0:
                raise ValueError("音频文件为空")
            if size_bytes > MAX_LIBRARY_FILE_SIZE:
                raise DownloadTooLargeError
            return self.library.add_song(
                name=name,
                artist=artist,
                original_name=original_name,
                staging_path=staging_path,
                extension=extension,
                size_bytes=size_bytes,
            )
        finally:
            staging_path.unlink(missing_ok=True)

    @staticmethod
    def _is_aiocqhttp_event(event: AstrMessageEvent | GroupTarget) -> bool:
        if isinstance(event, GroupTarget):
            return True
        try:
            from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
                AiocqhttpMessageEvent,
            )
        except ImportError:
            return False
        return isinstance(event, AiocqhttpMessageEvent)

    @staticmethod
    def _extract_message_id(response: Any) -> Any:
        if isinstance(response, dict):
            if response.get("message_id") is not None:
                return response["message_id"]
            data = response.get("data")
            if isinstance(data, dict):
                return data.get("message_id")
        message_id = getattr(response, "message_id", None)
        if message_id is not None:
            return message_id
        data = getattr(response, "data", None)
        if isinstance(data, dict):
            return data.get("message_id")
        return getattr(data, "message_id", None)

    @staticmethod
    def _event_message_id(event: AstrMessageEvent) -> Any:
        return getattr(getattr(event, "message_obj", None), "message_id", None)

    @staticmethod
    def _ensure_onebot_success(response: Any, action: str) -> None:
        if not isinstance(response, dict):
            return
        status = response.get("status")
        retcode = response.get("retcode")
        if status not in {None, "ok", "async"} or retcode not in {None, 0}:
            raise RuntimeError(f"OneBot {action} 调用失败: {response!r}")

    async def _send_aiocqhttp_message(
        self,
        event: AstrMessageEvent | GroupTarget,
        message: list[dict],
    ) -> Any:
        payloads = {"message": message}
        if event.is_private_chat():
            action = "send_private_msg"
            payloads["user_id"] = event.get_sender_id()
        else:
            action = "send_group_msg"
            payloads["group_id"] = event.get_group_id()
        response = await event.bot.api.call_action(action, **payloads)
        self._ensure_onebot_success(response, action)
        return self._extract_message_id(response)

    async def _send_trackable_text(
        self,
        event: AstrMessageEvent,
        text: str,
    ) -> Any:
        """Send text and return its message ID when the adapter exposes one."""
        if self._is_aiocqhttp_event(event):
            try:
                return await self._send_aiocqhttp_message(
                    event,
                    [{"type": "text", "data": {"text": text}}],
                )
            except Exception as e:
                logger.warning(f"直发提示失败，将使用兼容路径: {type(e).__name__}")
        await event.send(event.plain_result(text))
        return None

    async def _recall_messages(self, event: AstrMessageEvent, *message_ids: Any) -> None:
        if not self._is_aiocqhttp_event(event):
            return
        for message_id in message_ids:
            if message_id is None:
                continue
            try:
                response = await event.bot.api.call_action(
                    "delete_msg",
                    message_id=message_id,
                )
                self._ensure_onebot_success(response, "delete_msg")
            except Exception as e:
                logger.warning(f"撤回消息 {message_id} 失败: {e}")

    async def _replace_library_upload_notice(
        self,
        event: AstrMessageEvent,
        session: LibraryUploadSession,
        text: str,
        *additional_message_ids: Any,
    ) -> None:
        if session.notice_text == text:
            await self._recall_messages(event, *additional_message_ids)
            return
        await self._recall_messages(
            event,
            *session.message_ids,
            *additional_message_ids,
        )
        session.message_ids.clear()
        message_id = await self._send_trackable_text(event, text)
        session.notice_text = text
        if message_id is not None:
            session.message_ids.append(message_id)

    @staticmethod
    def _encode_file_base64(path: str | Path) -> str:
        with Path(path).open("rb") as audio_file:
            return base64.b64encode(audio_file.read()).decode("ascii")

    async def _prepare_library_voice(self, song: dict, audio: str) -> str:
        """Create and reuse a compact MP3 rendition for QQ voice delivery."""
        source = Path(audio).resolve(strict=True)
        if (
            source.suffix.lower() == ".mp3"
            and source.stat().st_size <= DIRECT_MP3_SIZE_LIMIT
        ):
            return str(source)

        cache_path = self.library.get_voice_cache_path(song["id"])
        if cache_path.is_file() and cache_path.stat().st_size > 0:
            return str(cache_path)

        locks = getattr(self, "_library_voice_locks", None)
        if locks is None:
            locks = {}
            self._library_voice_locks = locks
        lock = locks.setdefault(str(song["id"]), asyncio.Lock())
        async with lock:
            if cache_path.is_file() and cache_path.stat().st_size > 0:
                return str(cache_path)

            temporary_path = cache_path.with_suffix(".mp3.part")
            temporary_path.unlink(missing_ok=True)
            process = None
            try:
                process = await asyncio.create_subprocess_exec(
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(source),
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "24000",
                    "-b:a",
                    "64k",
                    "-f",
                    "mp3",
                    str(temporary_path),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await asyncio.wait_for(
                    process.communicate(),
                    timeout=LIBRARY_VOICE_TRANSCODE_TIMEOUT,
                )
                if process.returncode != 0:
                    detail = stderr.decode("utf-8", errors="replace")[-500:]
                    raise RuntimeError(
                        f"ffmpeg exited with {process.returncode}: {detail}"
                    )
                if not temporary_path.is_file() or temporary_path.stat().st_size <= 0:
                    raise RuntimeError("ffmpeg did not create a voice cache file")
                temporary_path.replace(cache_path)
                return str(cache_path)
            except asyncio.CancelledError:
                if process and process.returncode is None:
                    process.kill()
                    await process.communicate()
                raise
            except asyncio.TimeoutError:
                if process and process.returncode is None:
                    process.kill()
                    await process.communicate()
                logger.warning(
                    f"曲库语音转码超过 {LIBRARY_VOICE_TRANSCODE_TIMEOUT} 秒，"
                    "将使用原文件"
                )
            except Exception as e:
                logger.warning(f"曲库语音缓存生成失败，将使用原文件: {e}")
            finally:
                temporary_path.unlink(missing_ok=True)
            return str(source)

    async def _send_local_voice_aiocqhttp(
        self,
        event: AstrMessageEvent,
        song: dict,
        audio: str,
    ) -> None:
        prepared_audio = await self._prepare_library_voice(song, audio)
        encoded_audio = await asyncio.to_thread(
            self._encode_file_base64,
            prepared_audio,
        )
        await self._send_aiocqhttp_message(
            event,
            [
                {
                    "type": "text",
                    "data": {
                        "text": (
                            f"亚托莉为你播放：{song['name']} - {song['artist']}"
                        )
                    },
                },
                {
                    "type": "record",
                    "data": {"file": f"base64://{encoded_audio}"},
                },
            ],
        )

    async def _send_voice(self, event: AstrMessageEvent, song: dict, audio: str) -> bool:
        title = f"亚托莉为你播放：{song['name']} - {song['artist']}"
        is_remote_audio = MusicAPI._is_http_url(audio)

        # 直接把 URL 交给 OneBot/NapCat，避免 AstrBot 先下载再转 Base64。
        if self._is_aiocqhttp_event(event) and is_remote_audio:
            try:
                await self._send_aiocqhttp_message(
                    event,
                    [
                        {"type": "text", "data": {"text": title}},
                        {"type": "record", "data": {"file": audio}},
                    ],
                )
                return True
            except Exception as e:
                logger.warning(f"语音直链发送失败，将尝试 Base64 兼容路径: {e}")

        if self._is_aiocqhttp_event(event) and not is_remote_audio:
            try:
                await self._send_local_voice_aiocqhttp(event, song, audio)
                return True
            except Exception as e:
                logger.warning(f"曲库语音发送失败: {e}")
                return False

        try:
            record = (
                Record.fromURL(audio)
                if is_remote_audio
                else Record.fromFileSystem(audio)
            )
            await event.send(event.chain_result([
                Plain(title),
                record,
            ]))
            return True
        except Exception as e:
            logger.warning(f"语音发送失败，将回退为文本链接: {e}")
            return False

    async def _send_voice_loading_notice(self, event: AstrMessageEvent) -> Any:
        quality = self.music.audio_quality
        low, high = VOICE_LOADING_ESTIMATES.get(quality, (10, 30))
        quality_name = QUALITY_DISPLAY_NAMES.get(quality, quality)
        text = (
            f"语音正在加载中～{quality_name}预计需要 {low}～{high} 秒，"
            "亚托莉马上回来♪"
        )

        if self._is_aiocqhttp_event(event):
            try:
                return await self._send_aiocqhttp_message(
                    event,
                    [{"type": "text", "data": {"text": text}}],
                )
            except Exception as e:
                logger.warning(f"直发语音加载提示失败，将使用兼容路径: {e}")

        try:
            await event.send(event.plain_result(text))
        except Exception as e:
            logger.warning(f"发送语音加载提示失败: {e}")
        return None

    async def _send_library_loading_notice(
        self,
        event: AstrMessageEvent,
        song: dict,
    ) -> Any:
        text = f"亚托莉正在从曲库准备《{song['name']}》的语音，请稍等一下♪"
        if self._is_aiocqhttp_event(event):
            try:
                return await self._send_aiocqhttp_message(
                    event,
                    [{"type": "text", "data": {"text": text}}],
                )
            except Exception as e:
                logger.warning(f"直发曲库加载提示失败，将使用兼容路径: {e}")
        try:
            await event.send(event.plain_result(text))
        except Exception as e:
            logger.warning(f"发送曲库加载提示失败: {e}")
        return None

    async def _send_download_loading_notice(
        self,
        event: AstrMessageEvent,
        title: str,
        quality: str,
        requested: str,
    ) -> Any:
        quality_name = QUALITY_DISPLAY_NAMES.get(quality, quality)
        prefix = "亚托莉即将开始下载"
        if quality in DOWNLOAD_LEVELS:
            if DOWNLOAD_LEVELS.index(quality) > DOWNLOAD_LEVELS.index(requested):
                prefix = f"暂时没拿到{QUALITY_DISPLAY_NAMES[requested]}，亚托莉改为下载"
        elif requested in ("lossless", "hires"):
            prefix = f"暂时没拿到{QUALITY_DISPLAY_NAMES[requested]}，亚托莉改为下载"
        text = f"{prefix}《{title}》的{quality_name}版本，稍等哦～"
        try:
            return await self._send_trackable_text(event, text)
        except Exception as e:
            logger.warning(f"发送歌曲下载提示失败: {type(e).__name__}")
        return None

    async def _send_song_info(
        self, event: AstrMessageEvent | GroupTarget, song: dict,
        source: DownloadSource | None = None,
    ) -> str:
        """Send the guide before media. Never make media depend on the guide."""
        if not isinstance(event, GroupTarget) and not self.cfg.get("song_info_poster", True):
            return ""
        info = None

        async def send() -> None:
            nonlocal info
            from .core.song_poster import render_poster

            info, art = await self.music.get_song_info(int(song["id"]))
            if not info:
                return
            self._apply_song_metadata(song, info.title, info.artist)
            audio = ""
            if source:
                quality = QUALITY_DISPLAY_NAMES.get(source.quality, source.quality)
                fmt = source.extension.lstrip(".").upper()
                audio = quality if quality == fmt else f"{quality}   ·   {fmt}"
                if source.size:
                    audio += f"   ·   {source.size / 1048576:.1f} MiB"
            png = await asyncio.to_thread(render_poster, info, art, audio)
            if self._is_aiocqhttp_event(event):
                encoded = base64.b64encode(png).decode("ascii")
                await self._send_aiocqhttp_message(
                    event, [{"type": "image", "data": {"file": "base64://" + encoded}}]
                )
            else:
                from astrbot.api.message_components import Image

                await event.send(event.chain_result([Image.fromBytes(png)]))

        try:
            await asyncio.wait_for(send(), timeout=5)
        except Exception as error:
            logger.warning(f"跳过听歌手册，继续发送歌曲: {type(error).__name__}")
        return info.cover if info else ""

    def _lyrics_allowed(self, event: AstrMessageEvent, song: dict) -> bool:
        """Only send lyrics for online songs delivered in groups."""
        if song.get("source") == "library" or event.is_private_chat():
            return False
        return bool(event.get_group_id())

    def _schedule_lyrics(self, event: AstrMessageEvent, song: dict) -> None:
        """Queue one lyric message for a delivered song; never raises."""
        try:
            if not self._lyrics_allowed(event, song):
                return
            song_id = int(song["id"])
            message_id = self._event_message_id(event)
            if message_id is not None:
                key = (str(event.get_group_id()), str(message_id), str(song_id))
                if key in self._recent_lyrics:
                    return
                self._recent_lyrics.append(key)
            if self._lyrics_pending >= LYRICS_MAX_PENDING:
                return
            self._lyrics_pending += 1
            task = self._start_background_task(
                self._deliver_lyrics(event, song_id, str(song.get("name", ""))),
                "歌词消息",
            )
            task.add_done_callback(self._lyrics_done)
        except Exception as error:
            logger.warning(f"跳过歌词消息: {type(error).__name__}")

    def _lyrics_done(self, _task: asyncio.Task) -> None:
        self._lyrics_pending = max(0, self._lyrics_pending - 1)

    async def _send_lyrics_forward(
        self, event: AstrMessageEvent, texts: list[str]
    ) -> None:
        """Send lyric chunks as one merged-forward message in the same group."""
        self_id = str(event.get_self_id() or "").strip()
        uin = self_id if self_id.isdigit() else "10000"
        raw_group_id = event.get_group_id()
        group_id = (
            int(str(raw_group_id))
            if str(raw_group_id).isdigit()
            else raw_group_id
        )
        nodes = [
            {
                "type": "node",
                "data": {
                    "uin": uin,
                    "name": "亚托莉",
                    "user_id": uin,
                    "nickname": "亚托莉",
                    "content": [{"type": "text", "data": {"text": text}}],
                },
            }
            for text in texts
        ]
        try:
            response = await event.bot.api.call_action(
                "send_group_forward_msg",
                group_id=group_id,
                messages=nodes,
            )
            self._ensure_onebot_success(response, "send_group_forward_msg")
            return
        except Exception as direct_error:
            logger.warning(
                f"send_group_forward_msg 失败，尝试 AstrBot Nodes 合并转发: {direct_error}"
            )
            try:
                from astrbot.api.message_components import Node, Nodes

                forward_nodes = Nodes(
                    [
                        Node(uin=uin, name="亚托莉", content=[Plain(text)])
                        for text in texts
                    ]
                )
                await event.send(event.chain_result([forward_nodes]))
                return
            except Exception as nodes_error:
                logger.warning(f"AstrBot Nodes 合并转发失败: {nodes_error}")
                raise direct_error from nodes_error

    async def _deliver_lyrics(
        self, event: AstrMessageEvent, song_id: int, title: str
    ) -> None:
        """Silently skip when lyrics are missing or any step fails."""
        try:
            lyrics = await asyncio.wait_for(
                self.music.get_lyrics(song_id), timeout=LYRICS_TIMEOUT
            )
            if not lyrics:
                return
            try:
                max_lines = int(self.cfg.get("lyrics_max_lines", 4))
            except (TypeError, ValueError):
                max_lines = 4
            options = dict(
                max_lines=max_lines,
                full=bool(self.cfg.get("lyrics_full_text", False)),
                romaji=bool(self.cfg.get("lyrics_romaji", False)),
            )
            if self._is_aiocqhttp_event(event):
                nodes = format_lyrics_nodes(title, song_id, lyrics, **options)
                if not nodes:
                    return
                try:
                    await self._send_lyrics_forward(event, nodes)
                    return
                except Exception as error:
                    logger.warning(f"歌词合并转发失败，改发单条消息: {type(error).__name__}: {error}")
            text = format_lyrics_message(title, song_id, lyrics, **options)
            if text:
                await self._send_trackable_text(event, text)
        except Exception as error:
            logger.debug(f"跳过歌词消息: {type(error).__name__}")

    async def _send_card(
        self,
        event: AstrMessageEvent,
        song: dict,
        audio: str,
        cover: str,
    ) -> bool:
        if not self._is_aiocqhttp_event(event):
            return False

        try:
            card = await self.signer.sign(
                url=f"https://music.163.com/song?id={song['id']}",
                audio=audio,
                title=song["name"],
                desc=song["artist"],
                image=cover,
                type_="163",
            )
            if not card:
                return False

            await self._send_aiocqhttp_message(
                event,
                [
                    {
                        "type": "json",
                        "data": {"data": json.dumps(card, ensure_ascii=False)},
                    }
                ],
            )
            return True
        except Exception as e:
            logger.warning(f"Ark 卡片发送失败，继续尝试语音: {e}")
            return False

    # ---------- 发送歌曲 ----------
    async def _send_library_song(
        self,
        event: AstrMessageEvent,
        song: dict,
        cleanup_message_ids: tuple[Any, ...] = (),
    ) -> bool:
        stored_song = self.library.get_song(song["id"])
        if not stored_song or not stored_song.get("path"):
            await self._recall_messages(event, *cleanup_message_ids)
            await event.send(event.plain_result("这首曲库歌曲的文件已经不存在了……"))
            event.stop_event()
            return False

        await self._recall_messages(event, *cleanup_message_ids)
        loading_message_id = await self._send_library_loading_notice(
            event,
            stored_song,
        )
        semaphore = getattr(self, "_library_send_semaphore", None)
        if semaphore is None:
            semaphore = asyncio.Semaphore(LIBRARY_SEND_CONCURRENCY)
            self._library_send_semaphore = semaphore
        try:
            async with semaphore:
                voice_sent = await self._send_voice(
                    event,
                    stored_song,
                    stored_song["path"],
                )
        finally:
            if loading_message_id is not None:
                await self._recall_messages(event, loading_message_id)
        if not voice_sent:
            await event.send(
                event.plain_result("曲库音频发送失败了，请联系管理员检查文件格式")
            )
        event.stop_event()
        return voice_sent

    async def _send_song(
        self,
        event: AstrMessageEvent,
        song: dict,
        cleanup_message_ids: tuple[Any, ...] = (),
    ) -> bool:
        """发送歌曲卡片和语音，失败时降级为文本链接；仅语音送达时返回 True。"""
        if song.get("source") == "library":
            return await self._send_library_song(event, song, cleanup_message_ids)
        logger.info(f"正在获取《{song['name']}》的播放链接...")

        # 获取音频直链
        audio = await self.music.get_song_url(song["id"])
        if not audio:
            await event.send(event.plain_result("呜……亚托莉暂时找不到这首歌的音源"))
            event.stop_event()
            return False

        cover = await self._send_song_info(event, song)
        cover = cover or await self.music.get_cover(song["id"])

        # aiocqhttp 会先发送卡片，但无论卡片是否成功都继续发送语音。
        card_sent = await self._send_card(event, song, audio, cover)
        loading_message_id = None
        if card_sent:
            await self._recall_messages(event, *cleanup_message_ids)
            loading_message_id = await self._send_voice_loading_notice(event)

        voice_sent = await self._send_voice(event, song, audio)
        if loading_message_id is not None:
            await self._recall_messages(event, loading_message_id)
        if voice_sent:
            event.stop_event()
            self._schedule_lyrics(event, song)
            return True

        try:
            await event.send(event.plain_result(f"{song['name']} - {song['artist']}\n{audio}"))
        except Exception as e:
            logger.error(f"文本链接发送失败: {e}")
        event.stop_event()
        return False

    @staticmethod
    def _apply_song_metadata(song: dict, title: str, artist: str) -> None:
        if title and (not song.get("name") or song.get("name") == "网易云音乐"):
            song["name"] = title
        if artist and (
            not song.get("artist") or str(song.get("artist")) == str(song.get("id"))
        ):
            song["artist"] = artist

    @staticmethod
    def _download_filename(song: dict, audio_url: str, *, extension: str = "") -> str:
        extension = extension or Path(urlsplit(audio_url).path).suffix.lower()
        if extension not in {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".wav"}:
            extension = ".mp3"
        name = str(song.get("name", "")).strip()
        artist = str(song.get("artist", "")).strip()
        stem = f"{name}-{artist}" if name and artist else name or artist
        stem = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", stem)
        stem = re.sub(r"\s+", " ", stem).strip(" .")
        if not stem:
            stem = f"song-{song.get('id', 'unknown')}"
        return f"{stem[:120].rstrip(' .')}{extension}"

    async def _send_download_file(
        self,
        event: AstrMessageEvent,
        file_path: Path,
        filename: str,
        audio_url: str,
    ) -> bool:
        try:
            await event.send(event.chain_result([
                File(name=filename, file=str(file_path)),
            ]))
            return True
        except Exception as e:
            logger.warning(f"本地歌曲文件发送失败，将尝试直链文件: {e}")
        try:
            await event.send(event.chain_result([
                File(name=filename, url=audio_url),
            ]))
            return True
        except Exception as e:
            logger.warning(f"直链歌曲文件发送失败: {e}")
            return False

    @staticmethod
    def _log_upload_error(stage: str, error: Exception, response: Any = None) -> None:
        code = getattr(error, "retcode", None)
        if isinstance(response, dict):
            code = response.get("retcode", code)
        if not re.fullmatch(r"-?[0-9]{1,10}", str(code)):
            code = "unknown"
        logger.warning(f"NapCat {stage} 异常: {type(error).__name__}, retcode={code}")

    async def _group_file_delivered(
        self, event: AstrMessageEvent | GroupTarget, filename: str, size: int, started: int
    ) -> bool:
        response = None
        try:
            if isinstance(event, GroupTarget):
                login = await asyncio.wait_for(event.bot.api.call_action("get_login_info"), 5)
                event.self_id = str(login.get("data", login)["user_id"])
            response = await asyncio.wait_for(
                event.bot.api.call_action(
                    "get_group_root_files", group_id=event.get_group_id()
                ),
                timeout=5,
            )
            self._ensure_onebot_success(response, "get_group_root_files")
            data = response.get("data", response)
            files = data.get("files")
            if not isinstance(files, list):
                return False
            return any(
                isinstance(item, dict)
                and item.get("file_name") == filename
                and str(item.get("file_size")) == str(size)
                and str(item.get("upload_uin", item.get("uploader"))) == str(event.get_self_id())
                and type(item.get("upload_time")) is int
                and item["upload_time"] >= started
                for item in files
            )
        except Exception as error:
            self._log_upload_error("get_group_root_files", error, response)
            return False

    async def _send_aiocqhttp_download_file(
        self,
        event: AstrMessageEvent | GroupTarget,
        filename: str,
        audio_url: str,
        size: int | None = None,
    ) -> bool:
        """Check for a completed upload before retrying an ambiguous failure."""
        started = int(time.time())
        response = None
        try:
            response = await event.bot.api.call_action(
                "upload_group_file",
                group_id=event.get_group_id(),
                file=audio_url,
                name=filename,
            )
            self._ensure_onebot_success(response, "upload_group_file")
            return True
        except Exception as error:
            self._log_upload_error("upload_group_file", error, response)
        if size and await self._group_file_delivered(event, filename, size, started):
            return True
        response = None
        try:
            response = await event.bot.api.call_action(
                "send_group_msg",
                group_id=event.get_group_id(),
                message=[{
                    "type": "file",
                    "data": {"file": audio_url, "name": filename},
                }],
            )
            self._ensure_onebot_success(response, "send_group_msg")
            return True
        except Exception as error:
            self._log_upload_error("send_group_msg", error, response)
            return False

    async def _send_download(
        self,
        event: AstrMessageEvent,
        song: dict,
        cleanup_message_ids: tuple[Any, ...] = (),
    ) -> bool:
        """发送歌曲卡片并将完整音频作为命名文件上传；仅文件送达时返回 True。"""
        quality = self.music.download_quality
        logger.info(
            f"正在获取《{song['name']}》的 {quality} 下载链接..."
        )
        source = await self.music.get_download_source(song["id"], quality)
        if not source:
            await self._recall_messages(event, *cleanup_message_ids)
            await event.send(
                event.plain_result("呜……亚托莉暂时找不到这首歌的下载音源")
            )
            event.stop_event()
            return False

        audio = source.url
        cover = await self._send_song_info(event, song, source)
        cover = cover or await self.music.get_cover(song["id"])
        await self._send_card(event, song, audio, cover)
        await self._recall_messages(event, *cleanup_message_ids)

        filename = self._download_filename(song, audio, extension=source.extension)
        loading_message_id = await self._send_download_loading_notice(
            event, song["name"], source.quality, quality
        )
        file_sent = False
        try:
            if self._is_aiocqhttp_event(event):
                file_sent = await self._send_aiocqhttp_download_file(
                    event,
                    filename,
                    audio,
                    source.size,
                )
            else:
                with tempfile.TemporaryDirectory(prefix="music_pro_") as temp_dir:
                    file_path = Path(temp_dir) / filename
                    downloaded = await self.music.download_audio(audio, file_path)
                    if downloaded:
                        file_sent = await self._send_download_file(
                            event,
                            file_path,
                            filename,
                            audio,
                        )
        finally:
            if loading_message_id is not None:
                await self._recall_messages(event, loading_message_id)

        if not file_sent:
            await event.send(event.plain_result(
                f"文件上传失败了……可以先从这里下载：\n{audio}"
            ))
        event.stop_event()
        if file_sent:
            self._schedule_lyrics(event, song)
        return file_sent

    async def _begin_selection(
        self,
        event: AstrMessageEvent,
        keyword: str,
        operation: str,
    ) -> str | None:
        local_songs = (
            self.library.search(keyword, limit=10)
            if operation == "play"
            else []
        )
        remote_songs = []
        if not self.music.configuration_error:
            remote_songs = await self.music.search(keyword)
            for song in remote_songs:
                song.setdefault("source", "netease")

        songs = []
        seen = set()
        for song in [*local_songs, *remote_songs]:
            identity = (
                str(song.get("name", "")).casefold(),
                str(song.get("artist", "")).casefold(),
            )
            if identity in seen:
                continue
            seen.add(identity)
            songs.append(song)
            if len(songs) >= 10:
                break
        if not songs:
            if self.music.configuration_error:
                return (
                    "本地曲库中没有找到这首歌，而且网易云服务配置无效："
                    f"{self.music.configuration_error}"
                )
            return f"亚托莉没有找到与「{keyword}」相关的歌曲……"

        search_result = self.music.format_search_result(songs, operation=operation)
        prompt_message_id = None
        if self._is_aiocqhttp_event(event):
            try:
                prompt_message_id = await self._send_aiocqhttp_message(
                    event,
                    [{"type": "text", "data": {"text": search_result}}],
                )
            except Exception as e:
                logger.warning(f"直发歌曲列表失败，将使用兼容路径: {e}")
                await event.send(event.plain_result(search_result))
        else:
            await event.send(event.plain_result(search_result))

        await self._set_pending_selection(
            event,
            songs,
            prompt_message_id,
            operation=operation,
        )
        event.stop_event()
        return None

    # ---------- 曲库上传会话 ----------
    @staticmethod
    def _shared_song(event: AstrMessageEvent) -> dict | None:
        raw = getattr(event.message_obj, "raw_message", None)
        segments = (
            raw.get("message") if hasattr(raw, "get") else getattr(raw, "message", None)
        )
        if isinstance(segments, list):
            for segment in segments:
                if not isinstance(segment, dict):
                    continue
                kind, data = segment.get("type"), segment.get("data")
                if kind == "json" and isinstance(data, dict):
                    data = data.get("data")
                song = parse_music_card(kind, data)
                if song:
                    return song
        for component in event.get_messages() or []:
            kind = getattr(component, "type", None)
            if getattr(kind, "value", kind) == "json":
                song = parse_music_card("json", getattr(component, "data", None))
                if song:
                    return song
        return None

    @filter.event_message_type(filter.EventMessageType.ALL, priority=900)
    async def on_music_card(self, event: AstrMessageEvent) -> None:
        if (
            not self._is_aiocqhttp_event(event)
            or not event.get_group_id()
            or str(event.get_sender_id()) == str(event.get_self_id())
        ):
            return
        song = None
        if self.cfg.get("auto_download_music_card", True):
            song = self._shared_song(event)
        if not song and self.cfg.get("auto_download_music_link", True):
            song = parse_music_link(getattr(event, "message_str", None))
        if not song:
            return
        message_id = self._event_message_id(event)
        if message_id:
            key = (event.get_platform_id(), event.get_group_id(), str(message_id))
            if key in self._recent_cards:
                return
            self._recent_cards.append(key)
        self._start_background_task(self._upload_card_song(event, song), "卡片歌曲下载")

    async def _upload_card_song(self, event: AstrMessageEvent, song: dict) -> None:
        async with self._card_slots:
            source = await self.music.get_download_source(song["id"], "lossless")
            if not source:
                await event.send(event.plain_result("未获取到完整音源，已跳过下载。"))
                return
            await self._send_song_info(event, song, source)
            if song.get("name") == "网易云音乐":
                try:
                    metadata = await asyncio.wait_for(
                        self.music.get_song_metadata(int(song["id"])), timeout=3
                    )
                    if metadata:
                        self._apply_song_metadata(song, *metadata)
                except Exception as error:
                    logger.debug(f"跳过补全歌曲名称: {type(error).__name__}")
            filename = self._download_filename(song, source.url, extension=source.extension)
            title = " ".join(song["name"].split())[:100]
            if title == "网易云音乐":
                title = f"网易云单曲 {song['id']}"
            notice_id = await self._send_download_loading_notice(
                event, title, source.quality, "lossless"
            )
            try:
                sent = await self._send_aiocqhttp_download_file(
                    event, filename, source.url, source.size
                )
            finally:
                await self._recall_messages(event, notice_id)
            if not sent:
                await event.send(event.plain_result("歌曲文件上传失败，请检查群文件权限和容量。"))
            elif song.get("source") == "link":
                self._schedule_lyrics(event, {**song, "name": title})

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1100)
    async def on_library_upload_input(self, event: AstrMessageEvent):
        key = self._selection_key(event)
        session = self._library_uploads.get(key)
        if not session:
            return

        message = event.message_str.strip()
        if message in {"/曲库上传", "曲库上传"}:
            previous = self._clear_library_upload(key)
            if previous:
                await self._recall_messages(event, *previous.message_ids)
            return

        event.stop_event()
        input_message_id = self._event_message_id(event)
        if input_message_id is not None:
            normalized_message_id = str(input_message_id)
            if normalized_message_id in session.processed_message_ids:
                return
            session.processed_message_ids.add(normalized_message_id)
        if message in {"/取消", "取消", "/取消上传", "取消上传"}:
            cancelled = self._clear_library_upload(key)
            if cancelled:
                await self._recall_messages(
                    event,
                    *cancelled.message_ids,
                    input_message_id,
                )
            await self._send_trackable_text(
                event,
                "好吧，亚托莉已取消这次曲库上传",
            )
            return

        if session.stage == "metadata":
            metadata = self._parse_library_metadata(message)
            if not metadata:
                self._reset_library_upload_timeout(key, event)
                await self._replace_library_upload_notice(
                    event,
                    session,
                    "格式不对哦，请按“歌名-作者”发送，例如："
                    "Grand Blue-湘南乃風\n发送 /取消 可退出上传",
                    input_message_id,
                )
                return
            session.name, session.artist = metadata
            session.stage = "file"
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                f"记下啦：《{session.name}》- {session.artist}\n"
                "现在请上传一个音频文件，大小不能超过 50 MB",
                input_message_id,
            )
            return

        files = [
            component
            for component in event.get_messages()
            if isinstance(component, File)
        ]
        if len(files) != 1:
            if not message and not files:
                return
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                "请一次上传一个音频文件，大小不能超过 50 MB",
                input_message_id,
            )
            return

        component = files[0]
        declared_size = self._declared_file_size(event, component)
        if declared_size is not None and declared_size > MAX_LIBRARY_FILE_SIZE:
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                "这个文件超过 50 MB 啦，请换一个更小的音频文件",
                input_message_id,
            )
            return

        try:
            song = await self._store_library_file(
                component,
                session.name,
                session.artist,
            )
        except DownloadTooLargeError:
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                "这个文件实际大小超过 50 MB，请换一个文件",
                input_message_id,
            )
            return
        except (OSError, ValueError) as e:
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                f"音频没有保存成功：{e}",
                input_message_id,
            )
            return
        except Exception as e:
            logger.exception(f"曲库音频保存失败: {e}")
            self._reset_library_upload_timeout(key, event)
            await self._replace_library_upload_notice(
                event,
                session,
                "曲库保存时出了点问题，请稍后重试",
                input_message_id,
            )
            return

        completed = self._clear_library_upload(key)
        if completed:
            await self._recall_messages(
                event,
                *completed.message_ids,
                input_message_id,
            )
        if song.get("path") and self._is_aiocqhttp_event(event):
            self._start_background_task(
                self._prepare_library_voice(song, song["path"]),
                f"预生成《{song['name']}》语音缓存",
            )
        size_mb = song["size_bytes"] / 1024 / 1024
        await self._send_trackable_text(
            event,
            f"曲库上传完成♪《{song['name']}》- {song['artist']} "
            f"({size_mb:.1f} MB)",
        )

    @filter.command("曲库上传")
    async def on_library_upload(self, event: AstrMessageEvent):
        key = self._selection_key(event)
        previous_selection = self._clear_pending_selection(key)
        if previous_selection and previous_selection.prompt_message_id is not None:
            await self._recall_messages(
                event,
                previous_selection.prompt_message_id,
            )
        previous_upload = self._clear_library_upload(key)
        if previous_upload:
            await self._recall_messages(event, *previous_upload.message_ids)
        session = LibraryUploadSession()
        command_message_id = self._event_message_id(event)
        if command_message_id is not None:
            session.message_ids.append(command_message_id)
        self._library_uploads[key] = session
        self._reset_library_upload_timeout(key, event)
        prompt_text = (
            "请发送歌曲信息，格式为“歌名-作者”\n"
            "例如：皇后大道东-罗大佑\n发送 /取消 可退出上传"
        )
        prompt_message_id = await self._send_trackable_text(event, prompt_text)
        session.notice_text = prompt_text
        if prompt_message_id is not None:
            session.message_ids.append(prompt_message_id)
        event.stop_event()

    # ---------- 数字选择 ----------
    @filter.regex(r"^\d+$", priority=1000)
    async def on_selection(self, event: AstrMessageEvent):
        key = self._selection_key(event)
        pending = self._pending_selections.get(key)
        if not pending:
            return

        idx = int(event.message_str.strip()) - 1
        if idx < 0 or idx >= len(pending.songs):
            await event.send(
                event.plain_result(
                    f"这个序号不对哦，请回复 1 到 {len(pending.songs)} 之间的数字"
                )
            )
            event.stop_event()
            return

        pending = self._clear_pending_selection(key)
        if not pending:
            return
        event.stop_event()
        cleanup_message_ids = (
            pending.prompt_message_id,
            self._event_message_id(event),
        )
        if pending.operation == "download":
            logger.info(f"收到下载序号 {idx + 1}，开始准备歌曲文件")
            await self._send_download(
                event,
                pending.songs[idx],
                cleanup_message_ids=cleanup_message_ids,
            )
        else:
            logger.info(f"收到选歌序号 {idx + 1}，开始发送歌曲")
            selected_song = pending.songs[idx]
            if selected_song.get("source") == "library":
                self._start_background_task(
                    self._send_song(
                        event,
                        selected_song,
                        cleanup_message_ids=cleanup_message_ids,
                    ),
                    f"发送曲库歌曲《{selected_song['name']}》",
                )
            else:
                await self._send_song(
                    event,
                    selected_song,
                    cleanup_message_ids=cleanup_message_ids,
                )

    # ---------- /点歌 ----------
    @filter.command("点歌")
    async def on_search(self, event: AstrMessageEvent):
        ''' /点歌 名称'''
        kw = self._extract_keyword(event.message_str)
        if not kw:
            yield event.plain_result("请告诉亚托莉歌名，例如：/点歌 天下")
            return

        error = await self._begin_selection(event, kw, operation="play")
        if error:
            yield event.plain_result(error)

    # ---------- /下载歌曲、/下歌 ----------
    @filter.command("下载歌曲", alias={"下歌"})
    async def on_download_search(self, event: AstrMessageEvent):
        if event.is_private_chat():
            yield event.plain_result("歌曲文件下载目前只支持群聊哦")
            return
        if self.music.configuration_error:
            yield event.plain_result(
                f"下载服务配置无效：{self.music.configuration_error}，请联系管理员"
            )
            return

        keyword = self._extract_keyword(
            event.message_str,
            prefixes=("/下载歌曲", "下载歌曲", "/下歌", "下歌"),
        )
        if not keyword:
            yield event.plain_result(
                "请告诉亚托莉歌名，例如：/下载歌曲 Grand Blue"
            )
            return

        error = await self._begin_selection(event, keyword, operation="download")
        if error:
            yield event.plain_result(error)

    # ========== LLM 工具函数 ==========

    @filter.llm_tool()
    async def play_song(self, event: AstrMessageEvent, song_name: str):
        """当用户想听歌时，根据歌名搜索并播放音乐。
        
        Args:
            song_name (str): 歌曲名称，可包含歌手名
        """
        songs = self.library.search(song_name, limit=1)
        if not songs and not self.music.configuration_error:
            songs = await self.music.search(song_name)
        if not songs:
            if self.music.configuration_error:
                return f"点歌服务配置无效：{self.music.configuration_error}"
            return f"亚托莉没有找到与「{song_name}」相关的歌曲……"

        song = songs[0]
        if song.get("source") == "library":
            sent = await self._send_library_song(event, song)
            if sent:
                return (
                    f"亚托莉已经从曲库为你播放《{song['name']}》"
                    f"- {song['artist']}啦！"
                )
            return f"曲库中的《{song['name']}》暂时无法播放"

        audio = await self.music.get_song_url(song["id"])
        if not audio:
            return f"呜……亚托莉暂时找不到《{song['name']}》的音源"

        cover = await self._send_song_info(event, song)
        cover = cover or await self.music.get_cover(song["id"])
        card_sent = await self._send_card(event, song, audio, cover)
        loading_message_id = None
        if card_sent:
            loading_message_id = await self._send_voice_loading_notice(event)

        voice_sent = await self._send_voice(event, song, audio)
        if loading_message_id is not None:
            await self._recall_messages(event, loading_message_id)
        if voice_sent:
            return f"亚托莉已经为你播放《{song['name']}》- {song['artist']}啦！"

        # 最终兜底：返回文本信息
        return f"{song['name']} - {song['artist']}\n{audio}"
