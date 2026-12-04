"""飞书开放平台适配器（官方 WebSocket 长连接免公网模式 + 纯 Python 轻量 Protobuf Frame 编解码）。"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import aiohttp

from gemini_girl.adapters.base import BaseChannelAdapter
from gemini_girl.core.models import ImageAttachment, OutboundMessage, UnifiedMessage


FEISHU_API_BASE = "https://open.feishu.cn/open-apis"


def _encode_varint(value: int) -> bytes:
    """编码 Protobuf 无符号 Varint 整数。"""
    out = bytearray()
    v = value
    while True:
        byte = v & 0x7F
        v >>= 7
        if v:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            break
    return bytes(out)


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """从缓冲指定偏移解码 Protobuf Varint。"""
    result = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
    raise ValueError("Protobuf varint 数据不完整")


def decode_feishu_frame(raw: bytes) -> dict[str, Any]:
    """轻量解码飞书 WS 二进制 Frame（提取 method、headers 与 JSON payload）。"""
    pos = 0
    frame: dict[str, Any] = {"method": 0, "headers": {}, "payload": b"", "seq_id": 0, "log_id": 0, "service": 0}
    while pos < len(raw):
        tag, pos = _decode_varint(raw, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _decode_varint(raw, pos)
            if field_num == 1:
                frame["seq_id"] = val
            elif field_num == 2:
                frame["log_id"] = val
            elif field_num == 3:
                frame["service"] = val
            elif field_num == 4:
                frame["method"] = val
        elif wire_type == 2:
            length, pos = _decode_varint(raw, pos)
            data = raw[pos : pos + length]
            pos += length
            if field_num == 5:
                hk, hv = _decode_feishu_header(data)
                if hk:
                    frame["headers"][hk] = hv
            elif field_num == 8:
                frame["payload"] = data
        else:
            break
    return frame


def _decode_feishu_header(raw: bytes) -> tuple[str, str]:
    pos, key, val = 0, "", ""
    while pos < len(raw):
        tag, pos = _decode_varint(raw, pos)
        fnum, wtype = tag >> 3, tag & 0x07
        if wtype == 2:
            length, pos = _decode_varint(raw, pos)
            txt = raw[pos : pos + length].decode("utf-8", errors="ignore")
            pos += length
            if fnum == 1:
                key = txt
            elif fnum == 2:
                val = txt
        else:
            break
    return key, val


def encode_feishu_frame(
    *,
    seq_id: int,
    log_id: int,
    service: int,
    method: int,
    headers: dict[str, str] | None = None,
    payload: bytes = b"",
) -> bytes:
    """编码飞书 WS Frame 响应/心跳包。"""
    out = bytearray()
    for fnum, val in ((1, seq_id), (2, log_id), (3, service), (4, method)):
        out.extend(_encode_varint((fnum << 3) | 0))
        out.extend(_encode_varint(val))
    for hk, hv in (headers or {}).items():
        sub = bytearray()
        kb, vb = hk.encode("utf-8"), hv.encode("utf-8")
        sub.extend(_encode_varint((1 << 3) | 2))
        sub.extend(_encode_varint(len(kb)))
        sub.extend(kb)
        sub.extend(_encode_varint((2 << 3) | 2))
        sub.extend(_encode_varint(len(vb)))
        sub.extend(vb)
        out.extend(_encode_varint((5 << 3) | 2))
        out.extend(_encode_varint(len(sub)))
        out.extend(sub)
    if payload:
        out.extend(_encode_varint((8 << 3) | 2))
        out.extend(_encode_varint(len(payload)))
        out.extend(payload)
    return bytes(out)


class FeishuAdapter(BaseChannelAdapter):
    """飞书官方长连接 & 消息收发适配器。"""

    platform_name = "feishu"

    def __init__(self, config: dict[str, Any], on_message) -> None:
        super().__init__(config, on_message)
        self._session: aiohttp.ClientSession | None = None
        self._tenant_token: str = ""
        self._token_expire: float = 0.0

    async def stop(self) -> None:
        await super().stop()
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        return self._session

    async def _ensure_tenant_token(self) -> str:
        if self._tenant_token and time.time() < self._token_expire:
            return self._tenant_token
        session = await self._get_session()
        app_id = str(self.config.get("app_id") or "").strip()
        app_secret = str(self.config.get("app_secret") or "").strip()
        if not app_id or not app_secret:
            raise ValueError("未配置飞书 app_id 或 app_secret")
        async with session.post(
            f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
            json={"app_id": app_id, "app_secret": app_secret},
        ) as resp:
            data = await resp.json()
        if data.get("code", -1) != 0:
            raise RuntimeError(f"获取飞书 tenant_access_token 失败：{data}")
        self._tenant_token = str(data["tenant_access_token"])
        self._token_expire = time.time() + max(120, int(data.get("expire", 7200)) - 180)
        return self._tenant_token

    async def _run(self) -> None:
        await self._ensure_tenant_token()
        mode = str(self.config.get("mode") or "websocket").lower()
        if mode != "websocket":
            self.connected = True
            await self._stop_event.wait()
            return

        session = await self._get_session()
        app_id = str(self.config.get("app_id") or "").strip()
        app_secret = str(self.config.get("app_secret") or "").strip()
        async with session.post(
            "https://open.feishu.cn/callback/ws/endpoint",
            json={"AppID": app_id, "AppSecret": app_secret},
            headers={"locale": "zh"},
        ) as resp:
            ep = await resp.json()
        ws_url = str((ep.get("data") or {}).get("URL") or "")
        if not ws_url:
            raise RuntimeError(f"获取飞书 WS 长连接地址失败：{ep}")

        async with session.ws_connect(ws_url, heartbeat=30.0) as ws:
            self.connected = True
            self.logger.info("飞书官方 WebSocket 长连接已建立")
            async for msg in ws:
                if self._stop_event.is_set():
                    break
                if msg.type != aiohttp.WSMsgType.BINARY:
                    continue
                frame = decode_feishu_frame(msg.data)
                if frame["method"] == 1 and frame["payload"]:
                    # 回传 ACK 防止飞书重投
                    ack_payload = json.dumps({"code": 200}).encode("utf-8")
                    await ws.send_bytes(encode_feishu_frame(
                        seq_id=frame["seq_id"],
                        log_id=frame["log_id"],
                        service=frame["service"],
                        method=1,
                        headers=frame["headers"],
                        payload=ack_payload,
                    ))
                    try:
                        event_body = json.loads(frame["payload"].decode("utf-8"))
                        await self.handle_event_callback(event_body)
                    except Exception as exc:
                        self.logger.warning("解析飞书事件异常：%s", exc)

    async def handle_event_callback(self, body: dict[str, Any]) -> None:
        """处理飞书 im.message.receive_v1 事件。"""
        header = body.get("header") or {}
        if header.get("event_type") != "im.message.receive_v1":
            return
        event = body.get("event") or {}
        message = event.get("message") or {}
        sender = event.get("sender") or {}

        chat_id = str(message.get("chat_id") or "")
        chat_type = "private" if message.get("chat_type") == "p2p" else "group"
        sender_id = str(((sender.get("sender_id") or {}).get("open_id")) or "")
        msg_type = str(message.get("message_type") or "text")
        content_raw = str(message.get("content") or "{}")
        content_obj = json.loads(content_raw) if content_raw else {}

        text = ""
        images: list[ImageAttachment] = []
        if msg_type == "text":
            text = str(content_obj.get("text") or "").strip()
        elif msg_type == "image" and content_obj.get("image_key"):
            att = await self._download_feishu_image(str(message.get("message_id") or ""), str(content_obj["image_key"]))
            if att:
                images.append(att)

        if not text and not images:
            return

        mentions = message.get("mentions") or []
        unified = UnifiedMessage(
            event_id=str(message.get("message_id") or ""),
            platform="feishu",
            account_id=str(self.config.get("app_id") or "default"),
            chat_id=chat_id,
            chat_type=chat_type,
            sender_id=sender_id,
            sender_name=sender_id,
            text=text,
            images=images,
            is_mentioned=(chat_type == "private" or len(mentions) > 0),
        )

        async def _reply(out: OutboundMessage) -> None:
            await self.send_direct(chat_id, out, chat_type=chat_type)

        await self.on_message(unified, _reply)

    async def _download_feishu_image(self, message_id: str, image_key: str) -> ImageAttachment | None:
        try:
            token = await self._ensure_tenant_token()
            session = await self._get_session()
            url = f"{FEISHU_API_BASE}/im/v1/messages/{message_id}/resources/{image_key}?type=image"
            async with session.get(url, headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status >= 400:
                    return None
                raw = await resp.read()
            from gemini_girl.core.vision import prepare_image_from_bytes
            return prepare_image_from_bytes(raw, source_url=url)
        except Exception:
            return None

    async def send_direct(self, chat_id: str, message: OutboundMessage, *, chat_type: str = "private") -> bool:
        if not message.text:
            return False
        token = await self._ensure_tenant_token()
        session = await self._get_session()
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        payload = {
            "receive_id": chat_id,
            "msg_type": "text",
            "content": json.dumps({"text": message.text}, ensure_ascii=False),
        }
        async with session.post(
            f"{FEISHU_API_BASE}/im/v1/messages?receive_id_type=chat_id",
            json=payload,
            headers=headers,
        ) as resp:
            data = await resp.json()
            return data.get("code", -1) == 0
