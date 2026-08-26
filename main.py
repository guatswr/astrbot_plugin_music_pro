import asyncio
import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
from astrbot.api import logger
from astrbot.api.message_components import File, Plain
from astrbot.core.message.components import Record
from astrbot.core.config.astrbot_config import AstrBotConfig

from .core.music_api import MusicAPI
from .core.card_signer import CardSigner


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


@dataclass
class PendingSelection:
    songs: list[dict]
    prompt_message_id: Any = None
    operation: str = "play"


@register("music_pro", "一只小白", "点歌插件Pro", "v1.4.0")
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
        self._pending_selections: dict[str, PendingSelection] = {}
        self._selection_timeouts: dict[str, asyncio.Task] = {}

    async def terminate(self):
        timeout_tasks = list(self._selection_timeouts.values())
        for task in timeout_tasks:
            task.cancel()
        if timeout_tasks:
            await asyncio.gather(*timeout_tasks, return_exceptions=True)
        self._pending_selections.clear()
        self._selection_timeouts.clear()
        await self.music.close()
        await self.signer.close()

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

    @staticmethod
    def _is_aiocqhttp_event(event: AstrMessageEvent) -> bool:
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
        event: AstrMessageEvent,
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

    async def _send_voice(self, event: AstrMessageEvent, song: dict, audio: str) -> bool:
        title = f"亚托莉为你播放：{song['name']} - {song['artist']}"

        # 直接把 URL 交给 OneBot/NapCat，避免 AstrBot 先下载再转 Base64。
        if self._is_aiocqhttp_event(event):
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

        try:
            await event.send(event.chain_result([
                Plain(title),
                Record.fromURL(audio),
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

    async def _send_download_loading_notice(
        self,
        event: AstrMessageEvent,
        filename: str,
    ) -> Any:
        quality = self.music.download_quality
        quality_name = QUALITY_DISPLAY_NAMES.get(quality, quality)
        text = (
            f"亚托莉正在准备「{filename}」的{quality_name}文件～"
            "下载和上传需要一点时间，请稍等♪"
        )
        if self._is_aiocqhttp_event(event):
            try:
                return await self._send_aiocqhttp_message(
                    event,
                    [{"type": "text", "data": {"text": text}}],
                )
            except Exception as e:
                logger.warning(f"直发歌曲下载提示失败，将使用兼容路径: {e}")
        try:
            await event.send(event.plain_result(text))
        except Exception as e:
            logger.warning(f"发送歌曲下载提示失败: {e}")
        return None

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
    async def _send_song(
        self,
        event: AstrMessageEvent,
        song: dict,
        cleanup_message_ids: tuple[Any, ...] = (),
    ):
        """发送歌曲卡片和语音，失败时降级为文本链接。"""
        logger.info(f"正在获取《{song['name']}》的播放链接...")

        # 获取音频直链
        audio = await self.music.get_song_url(song["id"])
        if not audio:
            await event.send(event.plain_result("呜……亚托莉暂时找不到这首歌的音源"))
            event.stop_event()
            return

        # 通过 meting API 获取封面
        cover = await self.music.get_cover(song["id"])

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
            return

        try:
            await event.send(event.plain_result(f"{song['name']} - {song['artist']}\n{audio}"))
        except Exception as e:
            logger.error(f"文本链接发送失败: {e}")
        event.stop_event()

    @staticmethod
    def _download_filename(song: dict, audio_url: str) -> str:
        extension = Path(urlsplit(audio_url).path).suffix.lower()
        if extension not in {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".wav"}:
            extension = ".mp3"
        stem = f"{song.get('name', '')}-{song.get('artist', '')}"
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

    async def _send_aiocqhttp_download_file(
        self,
        event: AstrMessageEvent,
        filename: str,
        audio_url: str,
    ) -> bool:
        """让 NapCat 自行拉取音频，避免跨容器传递本地路径。"""
        try:
            response = await event.bot.api.call_action(
                "upload_group_file",
                group_id=event.get_group_id(),
                file=audio_url,
                name=filename,
            )
            self._ensure_onebot_success(response, "upload_group_file")
            return True
        except Exception as e:
            logger.warning(f"NapCat 直链群文件上传失败，将尝试文件消息: {e}")
        try:
            await self._send_aiocqhttp_message(
                event,
                [{
                    "type": "file",
                    "data": {"file": audio_url, "name": filename},
                }],
            )
            return True
        except Exception as e:
            logger.warning(f"NapCat 直链文件消息发送失败: {e}")
            return False

    async def _send_download(
        self,
        event: AstrMessageEvent,
        song: dict,
        cleanup_message_ids: tuple[Any, ...] = (),
    ) -> None:
        """发送歌曲卡片并将完整音频作为命名文件上传。"""
        quality = self.music.download_quality
        logger.info(
            f"正在获取《{song['name']}》的 {quality} 下载链接..."
        )
        audio = await self.music.get_song_url(
            song["id"],
            quality=quality,
            allow_preview=False,
        )
        if not audio:
            await self._recall_messages(event, *cleanup_message_ids)
            await event.send(
                event.plain_result("呜……亚托莉暂时找不到这首歌的下载音源")
            )
            event.stop_event()
            return

        cover = await self.music.get_cover(song["id"])
        await self._send_card(event, song, audio, cover)
        await self._recall_messages(event, *cleanup_message_ids)

        filename = self._download_filename(song, audio)
        loading_message_id = await self._send_download_loading_notice(
            event,
            filename,
        )
        file_sent = False
        try:
            if self._is_aiocqhttp_event(event):
                file_sent = await self._send_aiocqhttp_download_file(
                    event,
                    filename,
                    audio,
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

    async def _begin_selection(
        self,
        event: AstrMessageEvent,
        keyword: str,
        operation: str,
    ) -> str | None:
        songs = await self.music.search(keyword)
        if not songs:
            return f"亚托莉没有找到与「{keyword}」相关的歌曲……"

        songs = songs[:10]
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
            await self._send_song(
                event,
                pending.songs[idx],
                cleanup_message_ids=cleanup_message_ids,
            )

    # ---------- /点歌 ----------
    @filter.command("点歌")
    async def on_search(self, event: AstrMessageEvent):
        ''' /点歌 名称'''
        if self.music.configuration_error:
            yield event.plain_result(
                f"点歌服务配置无效：{self.music.configuration_error}，请联系管理员"
            )
            return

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
        if self.music.configuration_error:
            return f"点歌服务配置无效：{self.music.configuration_error}"

        songs = await self.music.search(song_name)
        if not songs:
            return f"亚托莉没有找到与「{song_name}」相关的歌曲……"

        song = songs[0]
        audio = await self.music.get_song_url(song["id"])
        if not audio:
            return f"呜……亚托莉暂时找不到《{song['name']}》的音源"

        cover = await self.music.get_cover(song["id"])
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
