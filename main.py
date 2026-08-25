import asyncio
import json

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Context, Star, register
from astrbot.api import logger
from astrbot.api.message_components import Plain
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


@register("music_pro", "一只小白", "点歌插件Pro", "v1.3.0")
class MusicPlugin(Star):

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = config
        base_url = config.get("nodejs_base_url", "")
        audio_quality = config.get("audio_quality", "exhigh")

        self.music = MusicAPI(base_url, audio_quality=audio_quality)
        self.signer = CardSigner()
        self._pending_selections: dict[str, list[dict]] = {}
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
    def _extract_keyword(message: str) -> str:
        text = message.strip()
        for prefix in ("/点歌", "点歌"):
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

    def _clear_pending_selection(self, key: str) -> list[dict] | None:
        songs = self._pending_selections.pop(key, None)
        timeout_task = self._selection_timeouts.pop(key, None)
        if timeout_task and timeout_task is not asyncio.current_task():
            timeout_task.cancel()
        return songs

    async def _expire_selection(self, key: str, event: AstrMessageEvent) -> None:
        try:
            await asyncio.sleep(60)
            if key not in self._pending_selections:
                return
            self._clear_pending_selection(key)
            await event.send(
                event.plain_result("选歌时间到啦，请重新告诉亚托莉：/点歌 歌名")
            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"发送点歌超时提示失败: {e}")

    def _set_pending_selection(
        self,
        event: AstrMessageEvent,
        songs: list[dict],
    ) -> None:
        key = self._selection_key(event)
        self._clear_pending_selection(key)
        self._pending_selections[key] = songs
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

    async def _send_voice(self, event: AstrMessageEvent, song: dict, audio: str) -> bool:
        title = f"亚托莉为你播放：{song['name']} - {song['artist']}"

        # 直接把 URL 交给 OneBot/NapCat，避免 AstrBot 先下载再转 Base64。
        if self._is_aiocqhttp_event(event):
            payloads = {
                "message": [
                    {"type": "text", "data": {"text": title}},
                    {"type": "record", "data": {"file": audio}},
                ]
            }
            try:
                if event.is_private_chat():
                    payloads["user_id"] = event.get_sender_id()
                    await event.bot.api.call_action("send_private_msg", **payloads)
                else:
                    payloads["group_id"] = event.get_group_id()
                    await event.bot.api.call_action("send_group_msg", **payloads)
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

    async def _send_voice_loading_notice(self, event: AstrMessageEvent) -> None:
        quality = self.music.audio_quality
        low, high = VOICE_LOADING_ESTIMATES.get(quality, (10, 30))
        quality_name = QUALITY_DISPLAY_NAMES.get(quality, quality)
        try:
            await event.send(event.plain_result(
                f"语音正在加载中～{quality_name}预计需要 {low}～{high} 秒，"
                "亚托莉马上回来♪"
            ))
        except Exception as e:
            logger.warning(f"发送语音加载提示失败: {e}")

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

            payloads = {
                "message": [
                    {
                        "type": "json",
                        "data": {"data": json.dumps(card, ensure_ascii=False)},
                    }
                ]
            }
            if event.is_private_chat():
                payloads["user_id"] = event.get_sender_id()
                await event.bot.api.call_action("send_private_msg", **payloads)
            else:
                payloads["group_id"] = event.get_group_id()
                await event.bot.api.call_action("send_group_msg", **payloads)
            return True
        except Exception as e:
            logger.warning(f"Ark 卡片发送失败，继续尝试语音: {e}")
            return False

    # ---------- 发送歌曲 ----------
    async def _send_song(self, event: AstrMessageEvent, song: dict):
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
        if card_sent:
            await self._send_voice_loading_notice(event)
        if await self._send_voice(event, song, audio):
            event.stop_event()
            return

        try:
            await event.send(event.plain_result(f"{song['name']} - {song['artist']}\n{audio}"))
        except Exception as e:
            logger.error(f"文本链接发送失败: {e}")
        event.stop_event()

    # ---------- /点歌 ----------
    @filter.regex(r"^\d+$", priority=1000)
    async def on_selection(self, event: AstrMessageEvent):
        key = self._selection_key(event)
        songs = self._pending_selections.get(key)
        if not songs:
            return

        idx = int(event.message_str.strip()) - 1
        if idx < 0 or idx >= len(songs):
            await event.send(
                event.plain_result(
                    f"这个序号不对哦，请回复 1 到 {len(songs)} 之间的数字"
                )
            )
            event.stop_event()
            return

        songs = self._clear_pending_selection(key)
        if not songs:
            return
        event.stop_event()
        logger.info(f"收到选歌序号 {idx + 1}，开始发送歌曲")
        await self._send_song(event, songs[idx])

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

        songs = await self.music.search(kw)
        if not songs:
            yield event.plain_result(f"亚托莉没有找到与「{kw}」相关的歌曲……")
            return

        songs = songs[:10]
        self._set_pending_selection(event, songs)
        yield event.plain_result(self.music.format_search_result(songs))
        event.stop_event()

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
        if card_sent:
            await self._send_voice_loading_notice(event)

        if await self._send_voice(event, song, audio):
            return f"亚托莉已经为你播放《{song['name']}》- {song['artist']}啦！"

        # 最终兜底：返回文本信息
        return f"{song['name']} - {song['artist']}\n{audio}"
