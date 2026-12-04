"""Telegram Bot API 异步长轮询适配器（支持图文、Edge-TTS 语音气泡与快捷指令）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import aiohttp

from gemini_girl.adapters.base import BaseChannelAdapter
from gemini_girl.core.models import ImageAttachment, OutboundMessage, UnifiedMessage
from gemini_girl.core.vision import download_and_prepare_image


class TelegramAdapter(BaseChannelAdapter):
    """Telegram Bot API 适配器（基于 aiohttp 异步 Long Polling）。"""

    platform_name = "telegram"

    def __init__(self, config: dict[str, Any], on_message) -> None:
        super().__init__(config, on_message)
        self._offset: int = 0
        self._session: aiohttp.ClientSession | None = None
        self._bot_username: str = ""

    def _api_url(self, method: str) -> str:
        token = str(self.config.get("bot_token") or "").strip()
        return f"https://api.telegram.org/bot{token}/{method}"

    async def stop(self) -> None:
        await super().stop()
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _run(self) -> None:
        token = str(self.config.get("bot_token") or "").strip()
        if not token:
            raise ValueError("未配置 Telegram bot_token")
        proxy = str(self.config.get("proxy") or "").strip() or None
        poll_timeout = int(self.config.get("poll_timeout") or 30)

        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=poll_timeout + 15))
        async with self._session.get(self._api_url("getMe"), proxy=proxy) as resp:
            me = await resp.json()
            if not me.get("ok"):
                raise RuntimeError(f"Telegram getMe 失败：{me}")
            self._bot_username = str((me.get("result") or {}).get("username") or "")

        self.connected = True
        self.logger.info("Telegram Bot (@%s) 长轮询已启动", self._bot_username)

        while not self._stop_event.is_set():
            params = {"offset": self._offset, "timeout": poll_timeout}
            async with self._session.get(self._api_url("getUpdates"), params=params, proxy=proxy) as resp:
                data = await resp.json()
            if not data.get("ok"):
                await asyncio.sleep(3)
                continue
            for upd in data.get("result") or []:
                self._offset = max(self._offset, int(upd["update_id"]) + 1)
                msg = upd.get("message")
                if msg:
                    await self._handle_tg_message(msg, proxy=proxy)

    async def _handle_tg_message(self, msg: dict[str, Any], *, proxy: str | None) -> None:
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        ctype = str(chat.get("type") or "private")
        chat_type = "private" if ctype == "private" else "group"
        sender = msg.get("from") or {}
        sender_id = str(sender.get("id") or chat_id)
        sender_name = str(sender.get("first_name") or sender.get("username") or sender_id)
        text = str(msg.get("text") or msg.get("caption") or "").strip()

        is_mentioned = chat_type == "private"
        if self._bot_username and f"@{self._bot_username}" in text:
            is_mentioned = True

        images: list[ImageAttachment] = []
        photos = msg.get("photo") or []
        if photos:
            best_photo = photos[-1]
            file_id = best_photo.get("file_id")
            if file_id and self._session:
                async with self._session.get(self._api_url("getFile"), params={"file_id": file_id}, proxy=proxy) as resp:
                    f_data = await resp.json()
                fpath = ((f_data.get("result") or {}).get("file_path") or "").strip()
                if fpath:
                    token = str(self.config.get("bot_token") or "").strip()
                    dl_url = f"https://api.telegram.org/file/bot{token}/{fpath}"
                    att = await download_and_prepare_image(dl_url, proxy=proxy)
                    if att:
                        images.append(att)

        if not text and not images:
            return

        unified = UnifiedMessage(
            event_id=str(msg.get("message_id") or ""),
            platform="telegram",
            account_id=self._bot_username or "default",
            chat_id=chat_id,
            chat_type=chat_type,
            sender_id=sender_id,
            sender_name=sender_name,
            text=text,
            images=images,
            is_mentioned=is_mentioned,
        )

        async def _reply(out: OutboundMessage) -> None:
            await self.send_direct(chat_id, out, chat_type=chat_type)

        await self.on_message(unified, _reply)

    async def send_direct(self, chat_id: str, message: OutboundMessage, *, chat_type: str = "private") -> bool:
        if not self._session or self._session.closed:
            return False
        proxy = str(self.config.get("proxy") or "").strip() or None
        if message.text:
            payload: dict[str, Any] = {"chat_id": chat_id, "text": message.text}
            if message.reply_to_id and chat_type == "group":
                payload["reply_to_message_id"] = int(message.reply_to_id)
            async with self._session.post(self._api_url("sendMessage"), json=payload, proxy=proxy) as resp:
                if resp.status >= 400:
                    return False

        if message.audio_path and Path(message.audio_path).exists():
            form = aiohttp.FormData()
            form.add_field("chat_id", chat_id)
            form.add_field("voice", Path(message.audio_path).read_bytes(), filename="voice.mp3")
            async with self._session.post(self._api_url("sendVoice"), data=form, proxy=proxy):
                pass
        return True
