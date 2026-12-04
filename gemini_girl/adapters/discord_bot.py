"""Discord Gateway v10 WebSocket 适配器（支持 DM 私聊、频道 @ 提及与图片附件）。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import aiohttp

from gemini_girl.adapters.base import BaseChannelAdapter
from gemini_girl.core.models import ImageAttachment, OutboundMessage, UnifiedMessage
from gemini_girl.core.vision import download_and_prepare_image


DISCORD_GATEWAY_URL = "wss://gateway.discord.gg/?v=10&encoding=json"
DISCORD_API_BASE = "https://discord.com/api/v10"


class DiscordAdapter(BaseChannelAdapter):
    """Discord Gateway 异步长连接适配器。"""

    platform_name = "discord"

    def __init__(self, config: dict[str, Any], on_message) -> None:
        super().__init__(config, on_message)
        self._session: aiohttp.ClientSession | None = None
        self._bot_user_id: str = ""
        self._seq: int | None = None

    async def stop(self) -> None:
        await super().stop()
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _run(self) -> None:
        token = str(self.config.get("bot_token") or "").strip()
        if not token:
            raise ValueError("未配置 Discord bot_token")
        proxy = str(self.config.get("proxy") or "").strip() or None
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60))

        async with self._session.ws_connect(DISCORD_GATEWAY_URL, proxy=proxy) as ws:
            hb_task: asyncio.Task[None] | None = None
            try:
                async for msg in ws:
                    if self._stop_event.is_set():
                        break
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    pkt = json.loads(msg.data)
                    if pkt.get("s") is not None:
                        self._seq = pkt["s"]
                    op = pkt.get("op")
                    t = pkt.get("t")
                    d = pkt.get("d") or {}

                    if op == 10:  # Hello
                        interval = float(d.get("heartbeat_interval", 41250)) / 1000.0
                        hb_task = asyncio.create_task(self._heartbeat_loop(ws, interval))
                        # Intents: GUILDS(1) | GUILD_MESSAGES(512) | DIRECT_MESSAGES(4096) | MESSAGE_CONTENT(32768) = 37377
                        await ws.send_str(json.dumps({
                            "op": 2,
                            "d": {
                                "token": token,
                                "intents": 37377,
                                "properties": {"os": "windows", "browser": "gemini-girl", "device": "gemini-girl"},
                            },
                        }))
                    elif op == 0 and t == "READY":
                        self._bot_user_id = str((d.get("user") or {}).get("id") or "")
                        self.connected = True
                        self.logger.info("Discord Bot (%s) 已连接 Gateway", self._bot_user_id)
                    elif op == 0 and t == "MESSAGE_CREATE":
                        await self._handle_discord_message(d, proxy=proxy)
            finally:
                if hb_task:
                    hb_task.cancel()

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse, interval: float) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(interval)
            await ws.send_str(json.dumps({"op": 1, "d": self._seq}))

    async def _handle_discord_message(self, data: dict[str, Any], *, proxy: str | None) -> None:
        author = data.get("author") or {}
        if author.get("bot"):
            return
        guild_id = data.get("guild_id")
        chat_type = "group" if guild_id else "private"
        if chat_type == "private" and not self.config.get("allow_dm", True):
            return
        if chat_type == "group" and not self.config.get("allow_guilds", True):
            return

        mentions = data.get("mentions") or []
        is_mentioned = chat_type == "private" or any(str(m.get("id")) == self._bot_user_id for m in mentions)
        text = str(data.get("content") or "").strip()
        if self._bot_user_id:
            text = text.replace(f"<@{self._bot_user_id}>", "").replace(f"<@!{self._bot_user_id}>", "").strip()

        images: list[ImageAttachment] = []
        for att in data.get("attachments") or []:
            ctype = str(att.get("content_type") or "")
            url = str(att.get("url") or "")
            if ctype.startswith("image/") and url:
                prepared = await download_and_prepare_image(url, proxy=proxy)
                if prepared:
                    images.append(prepared)

        if not text and not images:
            return

        channel_id = str(data.get("channel_id") or "")
        sender_id = str(author.get("id") or "")
        unified = UnifiedMessage(
            event_id=str(data.get("id") or ""),
            platform="discord",
            account_id=self._bot_user_id or "default",
            chat_id=channel_id,
            chat_type=chat_type,
            sender_id=sender_id,
            sender_name=str(author.get("global_name") or author.get("username") or sender_id),
            text=text,
            images=images,
            is_mentioned=is_mentioned,
        )

        async def _reply(out: OutboundMessage) -> None:
            await self.send_direct(channel_id, out, chat_type=chat_type)

        await self.on_message(unified, _reply)

    async def send_direct(self, chat_id: str, message: OutboundMessage, *, chat_type: str = "private") -> bool:
        if not self._session or self._session.closed or not message.text:
            return False
        token = str(self.config.get("bot_token") or "").strip()
        proxy = str(self.config.get("proxy") or "").strip() or None
        headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
        payload: dict[str, Any] = {"content": message.text}
        if message.reply_to_id and chat_type == "group":
            payload["message_reference"] = {"message_id": message.reply_to_id}
        async with self._session.post(f"{DISCORD_API_BASE}/channels/{chat_id}/messages", json=payload, headers=headers, proxy=proxy) as resp:
            return resp.status < 400
