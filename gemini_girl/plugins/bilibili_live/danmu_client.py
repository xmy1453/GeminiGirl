"""B 站直播 WebSocket 二进制帧编解码与弹幕客户端（纯标准库 struct/zlib + aiohttp）。

协议格式参考 B 站直播官方开放数据包结构（16 字节大端帧头）：
- total_len (4B uint32)
- header_len (2B uint16, 固定 16)
- proto_ver (2B uint16: 0=明文JSON, 1=Int32心跳/认证, 2=zlib压缩聚合包)
- operation (4B uint32: 2=心跳, 3=心跳回包/人气, 5=通知业务包, 7=进房认证, 8=进房回包)
- sequence  (4B uint32, 固定 1)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
import struct
import time
from typing import Any, Callable
import zlib

import aiohttp


logger = logging.getLogger("gemini_girl.bilibili.danmu")

HEADER_STRUCT = struct.Struct(">IHHII")
OP_HEARTBEAT = 2
OP_HEARTBEAT_REPLY = 3
OP_NOTIFY = 5
OP_AUTH = 7
OP_AUTH_REPLY = 8


@dataclass(slots=True)
class LiveEvent:
    """标准化后的直播间公开事件（明确标记为不可信公开弹幕）。"""

    event_type: str      # danmu / gift / superchat / interact
    username: str
    content: str
    ts: float
    room_id: str
    untrusted_public_input: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "username": self.username,
            "content": self.content,
            "ts": round(self.ts, 2),
            "room_id": self.room_id,
            "untrusted_public_input": self.untrusted_public_input,
        }


def pack_packet(body: bytes, operation: int, proto_ver: int = 1, sequence: int = 1) -> bytes:
    """封装 B 站直播 16 字节帧头二进制数据包。"""
    total_len = HEADER_STRUCT.size + len(body)
    header = HEADER_STRUCT.pack(total_len, HEADER_STRUCT.size, proto_ver, operation, sequence)
    return header + body


def unpack_packets(raw: bytes) -> list[tuple[int, Any]]:
    """递归解包 B 站直播二进制数据流（支持 proto=2 的 zlib 压缩聚合帧）。"""
    results: list[tuple[int, Any]] = []
    offset = 0
    total_size = len(raw)

    while offset + HEADER_STRUCT.size <= total_size:
        pkt_len, header_len, proto_ver, operation, _ = HEADER_STRUCT.unpack_from(raw, offset)
        if pkt_len < header_len or offset + pkt_len > total_size:
            break
        body = raw[offset + header_len : offset + pkt_len]
        offset += pkt_len

        if proto_ver == 2:
            try:
                decompressed = zlib.decompress(body)
                results.extend(unpack_packets(decompressed))
            except zlib.error:
                continue
        elif operation == OP_HEARTBEAT_REPLY and len(body) >= 4:
            popularity = struct.unpack(">I", body[:4])[0]
            results.append((operation, popularity))
        else:
            try:
                payload = json.loads(body.decode("utf-8", errors="ignore")) if body else {}
                results.append((operation, payload))
            except json.JSONDecodeError:
                continue
    return results


def parse_notify_payload(payload: dict[str, Any], room_id: str) -> LiveEvent | None:
    """将 B 站 OP=5 的 JSON 通知解析为标准 LiveEvent。"""
    cmd = str(payload.get("cmd") or "")
    now = time.time()

    if cmd.startswith("DANMU_MSG"):
        info = payload.get("info") or []
        if len(info) >= 3:
            text = str(info[1] or "").strip()[:200]
            user_info = info[2] if isinstance(info[2], list) else []
            uname = str(user_info[1] if len(user_info) >= 2 else "观众")[:40]
            if text:
                return LiveEvent("danmu", uname, text, now, room_id)

    elif cmd == "SEND_GIFT":
        data = payload.get("data") or {}
        uname = str(data.get("uname") or "观众")[:40]
        gift_name = str(data.get("giftName") or "礼物")
        num = int(data.get("num") or 1)
        return LiveEvent("gift", uname, f"送出了 {gift_name} x{num}", now, room_id)

    elif cmd == "SUPER_CHAT_MESSAGE":
        data = payload.get("data") or {}
        uname = str((data.get("user_info") or {}).get("uname") or "观众")[:40]
        price = data.get("price") or 0
        msg = str(data.get("message") or "").strip()[:200]
        return LiveEvent("superchat", uname, f"[SC ¥{price}] {msg}", now, room_id)

    return None


class BilibiliDanmuClient:
    """异步 B 站直播间 WS 弹幕监听客户端。"""

    def __init__(
        self,
        room_id: str,
        *,
        sessdata: str = "",
        on_event: Callable[[LiveEvent], None] | None = None,
    ) -> None:
        self.room_id = str(room_id)
        self.sessdata = sessdata
        self.on_event = on_event
        self._stop = asyncio.Event()

    async def run(self, session: aiohttp.ClientSession) -> None:
        """连接弹幕服务器并保持心跳接收消息，直到被外部取消。"""
        headers = {"User-Agent": "Mozilla/5.0 GeminiGirl/1.0"}
        if self.sessdata:
            headers["Cookie"] = f"SESSDATA={self.sessdata}"

        info_url = f"https://api.live.bilibili.com/xlive/web-room/v1/index/getDanmuInfo?id={self.room_id}"
        async with session.get(info_url, headers=headers) as resp:
            data = await resp.json()
        d_data = data.get("data") or {}
        token = str(d_data.get("token") or "")
        host_list = d_data.get("host_list") or [{"host": "broadcastlv.chat.bilibili.com", "wss_port": 443}]
        host_info = host_list[0]
        ws_url = f"wss://{host_info['host']}:{host_info.get('wss_port', 443)}/sub"

        async with session.ws_connect(ws_url, headers=headers) as ws:
            auth_body = json.dumps({
                "uid": 0,
                "roomid": int(self.room_id),
                "protover": 2,
                "platform": "web",
                "type": 2,
                "key": token,
            }).encode("utf-8")
            await ws.send_bytes(pack_packet(auth_body, OP_AUTH, proto_ver=1))

            hb_task = asyncio.create_task(self._heartbeat_loop(ws))
            try:
                async for msg in ws:
                    if self._stop.is_set():
                        break
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        for op, pkt in unpack_packets(msg.data):
                            if op == OP_NOTIFY and isinstance(pkt, dict) and self.on_event:
                                evt = parse_notify_payload(pkt, self.room_id)
                                if evt:
                                    self.on_event(evt)
            finally:
                hb_task.cancel()

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(30)
            await ws.send_bytes(pack_packet(b"[object Object]", OP_HEARTBEAT, proto_ver=1))

    def stop(self) -> None:
        self._stop.set()
