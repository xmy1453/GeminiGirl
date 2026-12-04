"""腾讯官方 QQ 机器人（API v2）适配器。

严格遵循腾讯 QQ 机器人官方开发文档（https://bot.q.qq.com/wiki/develop/api-v2/）：
1. 鉴权凭证：POST https://bots.qq.com/app/getAppAccessToken（失败回退 api.bot.qq.com），
   使用 Authorization: QQBot {access_token} 访问 OpenAPI，并自动缓存与过期续期；
2. 双接入模式：
   - websocket 模式：GET /gateway 获取 WSS 网关，完成 op=10 Hello -> op=2 Identify -> op=1/11 心跳保活
     与 op=0 事件派发（支持单聊 C2C_MESSAGE_CREATE、群 @ GROUP_AT_MESSAGE_CREATE、群全量 GROUP_MESSAGE_CREATE、
     频道 AT_MESSAGE_CREATE / MESSAGE_CREATE、频道私信 DIRECT_MESSAGE_CREATE）；
   - webhook 模式：完成 op=13 回调验证，并对业务事件原始请求体做 Ed25519 验签；
3. 消息发送：支持单聊（/v2/users/{openid}/messages）、群聊（/v2/groups/{openid}/messages）、
   频道与频道私信，自动附带 60 分钟有效期内的被动 msg_id 与递增 msg_seq，并支持图片富媒体上传（/files）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import Any

import aiohttp
from aiohttp import web
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from gemini_girl.adapters.base import BaseChannelAdapter
from gemini_girl.core.models import ImageAttachment, OutboundMessage, UnifiedMessage
from gemini_girl.core.vision import download_and_prepare_image


# 官方 API v2 常用 Intent 位掩码常量
INTENT_GUILDS = 1 << 0
INTENT_GUILD_MEMBERS = 1 << 1
INTENT_GUILD_MESSAGES = 1 << 9
INTENT_DIRECT_MESSAGE = 1 << 12
INTENT_GROUP_AND_C2C_EVENT = 1 << 25
INTENT_PUBLIC_GUILD_MESSAGES = 1 << 30
DEFAULT_INTENTS = INTENT_GROUP_AND_C2C_EVENT | INTENT_PUBLIC_GUILD_MESSAGES | INTENT_DIRECT_MESSAGE

AT_TAG_RE = re.compile(r"<@!?[^>]+>\s*")

# ---------------------------------------------------------------------------
# 纯 Python RFC 8032 Ed25519 实现（零第三方加密库依赖，专供官方 Webhook 校验签名）
# ---------------------------------------------------------------------------
_ED_Q = 2**255 - 19
_ED_L = 2**252 + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, _ED_Q - 2, _ED_Q)) % _ED_Q
_ED_I = pow(2, (_ED_Q - 1) // 4, _ED_Q)


def _ed_xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_ED_D * y * y + 1, _ED_Q - 2, _ED_Q) % _ED_Q
    x = pow(xx, (_ED_Q + 3) // 8, _ED_Q)
    if (x * x - xx) % _ED_Q != 0:
        x = (x * _ED_I) % _ED_Q
    if x % 2 != 0:
        x = _ED_Q - x
    return x


_ED_BY = (4 * pow(5, _ED_Q - 2, _ED_Q)) % _ED_Q
_ED_BX = _ed_xrecover(_ED_BY)
_ED_B = (_ED_BX, _ED_BY, 1, (_ED_BX * _ED_BY) % _ED_Q)


def _ed_point_add(p: tuple[int, int, int, int], q: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _ED_Q
    b = ((y1 + x1) * (y2 + x2)) % _ED_Q
    c = (2 * _ED_D * t1 * t2) % _ED_Q
    d = (2 * z1 * z2) % _ED_Q
    e = (b - a) % _ED_Q
    f = (d - c) % _ED_Q
    g = (d + c) % _ED_Q
    h = (b + a) % _ED_Q
    return (e * f) % _ED_Q, (g * h) % _ED_Q, (f * g) % _ED_Q, (e * h) % _ED_Q


def _ed_scalar_mult(p: tuple[int, int, int, int], e: int) -> tuple[int, int, int, int]:
    res = (0, 1, 1, 0)
    addend = p
    while e > 0:
        if e & 1:
            res = _ed_point_add(res, addend)
        addend = _ed_point_add(addend, addend)
        e >>= 1
    return res


def _ed_encode_point(p: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = p
    inv_z = pow(z, _ED_Q - 2, _ED_Q)
    px = (x * inv_z) % _ED_Q
    py = (y * inv_z) % _ED_Q
    encoded = bytearray(py.to_bytes(32, "little"))
    if px & 1:
        encoded[31] |= 0x80
    return bytes(encoded)


def ed25519_sign_with_seed(seed32: bytes, message: bytes) -> bytes:
    """使用 32 字节 Ed25519 种子对消息签名，返回 64 字节签名。"""
    if len(seed32) != 32:
        raise ValueError("Ed25519 seed 必须为 32 字节")
    h = hashlib.sha512(seed32).digest()
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    prefix = h[32:64]

    pub_bytes = _ed_encode_point(_ed_scalar_mult(_ED_B, a))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _ED_L
    r_bytes = _ed_encode_point(_ed_scalar_mult(_ED_B, r))
    k = int.from_bytes(hashlib.sha512(r_bytes + pub_bytes + message).digest(), "little") % _ED_L
    s = (r + k * a) % _ED_L
    return r_bytes + s.to_bytes(32, "little")


def derive_qq_webhook_seed(client_secret: str) -> bytes:
    """按腾讯 QQ 机器人官方 Webhook 规范，将 ClientSecret 重复拼接并截取至 32 字节种子。"""
    raw = client_secret.encode("utf-8")
    if not raw:
        raise ValueError("client_secret 不能为空")
    while len(raw) < 32:
        raw += raw
    return raw[:32]


def sign_qq_webhook_challenge(client_secret: str, event_ts: str, plain_token: str) -> str:
    """计算腾讯官方 QQ 机器人 Webhook op=13 验证签名（十六进制小写字符串）。"""
    seed = derive_qq_webhook_seed(client_secret)
    msg = f"{event_ts}{plain_token}".encode("utf-8")
    return ed25519_sign_with_seed(seed, msg).hex()


class QQOfficialBotAdapter(BaseChannelAdapter):
    """腾讯官方 QQ 机器人（API v2）异步适配器。"""

    platform_name = "qq_official"

    def __init__(self, config: dict[str, Any], on_message) -> None:
        super().__init__(config, on_message)
        self._session: aiohttp.ClientSession | None = None
        self._access_token: str = ""
        self._token_expire_at: float = 0.0
        self._last_seq: int | None = None
        self._session_id: str = ""
        self._bot_info: dict[str, Any] = {}
        self._dispatch_tasks: set[asyncio.Task[None]] = set()
        # 按 msg_id 独立记录自增 msg_seq，避免多条并发消息互相覆盖
        self._msg_seq_by_id: dict[str, tuple[int, float]] = {}
        # 记录各会话最近一次收到的被动 msg_id（供主动消息兜底，60 分钟有效）
        self._latest_msg_id: dict[str, tuple[str, float]] = {}

    def _api_base(self) -> str:
        custom = str(self.config.get("api_base") or "").strip().rstrip("/")
        if custom:
            return custom
        if bool(self.config.get("sandbox", False)):
            return "https://sandbox.api.sgroup.qq.com"
        return "https://api.sgroup.qq.com"

    def _token_urls(self) -> list[str]:
        custom = str(self.config.get("token_url") or "").strip()
        if custom:
            return [custom]
        return [
            "https://bots.qq.com/app/getAppAccessToken",
            "https://api.bot.qq.com/app/getAppAccessToken",
        ]

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        return self._session

    async def stop(self) -> None:
        await super().stop()
        for task in list(self._dispatch_tasks):
            task.cancel()
        self._dispatch_tasks.clear()
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _ensure_access_token(self, *, force_refresh: bool = False) -> str:
        if not force_refresh and self._access_token and time.time() < self._token_expire_at:
            return self._access_token

        app_id = str(self.config.get("app_id") or "").strip()
        client_secret = str(self.config.get("client_secret") or "").strip()
        if not app_id or not client_secret:
            raise RuntimeError("请先填写腾讯官方 QQ 机器人的 AppID 与 ClientSecret")

        session = await self._get_session()
        last_err: Exception | None = None
        for url in self._token_urls():
            try:
                async with session.post(url, json={"appId": app_id, "clientSecret": client_secret}) as resp:
                    text = await resp.text()
                    data = json.loads(text) if text.strip().startswith("{") else {}
                    token = str(data.get("access_token") or "").strip()
                    if resp.status < 400 and token:
                        expires_in = int(data.get("expires_in") or 7200)
                        self._access_token = token
                        self._token_expire_at = time.time() + max(60, expires_in - 120)
                        return token
                    last_err = RuntimeError(f"getAppAccessToken 失败（HTTP {resp.status}）：{text[:240]}")
            except Exception as exc:
                last_err = exc
        raise RuntimeError(str(last_err or "无法获取 QQ 官方机器人 AccessToken"))

    async def test_credentials(self) -> dict[str, Any]:
        """校验 AppID / ClientSecret 并测试获取网关信息。"""
        started = time.perf_counter()
        try:
            token = await self._ensure_access_token(force_refresh=True)
            session = await self._get_session()
            headers = {"Authorization": f"QQBot {token}"}
            gw_url = ""
            async with session.get(f"{self._api_base()}/gateway", headers=headers) as resp:
                data = await resp.json()
                if resp.status >= 400:
                    return {
                        "ok": False,
                        "latency_ms": int((time.perf_counter() - started) * 1000),
                        "error": f"获取网关失败（HTTP {resp.status}）：{json.dumps(data, ensure_ascii=False)[:200]}",
                    }
                gw_url = str(data.get("url") or "")
            return {
                "ok": True,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "gateway_url": gw_url,
                "mode": str(self.config.get("mode") or "websocket"),
                "sandbox": bool(self.config.get("sandbox", False)),
            }
        except Exception as exc:
            return {
                "ok": False,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "error": str(exc),
            }

    async def _run(self) -> None:
        mode = str(self.config.get("mode") or "websocket").strip().lower()
        if mode == "webhook":
            await self._run_webhook()
        else:
            await self._run_websocket()

    async def _run_websocket(self) -> None:
        token = await self._ensure_access_token()
        session = await self._get_session()
        headers = {"Authorization": f"QQBot {token}"}
        async with session.get(f"{self._api_base()}/gateway", headers=headers) as resp:
            gw_data = await resp.json()
            if resp.status >= 400 or not gw_data.get("url"):
                raise RuntimeError(f"获取 QQ 官方 Gateway 地址失败（HTTP {resp.status}）：{gw_data}")
        ws_url = str(gw_data["url"])

        intents = int(self.config.get("intents") or DEFAULT_INTENTS)
        hb_task: asyncio.Task[None] | None = None
        try:
            async with session.ws_connect(ws_url) as ws:
                async for msg in ws:
                    if self._stop_event.is_set():
                        break
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    pkt = json.loads(msg.data)
                    op = pkt.get("op")
                    if pkt.get("s") is not None:
                        self._last_seq = int(pkt["s"])

                    if op == 10:
                        # Hello：启动周期心跳并发送 op=2 Identify 鉴权
                        interval_ms = int((pkt.get("d") or {}).get("heartbeat_interval") or 45000)
                        if hb_task and not hb_task.done():
                            hb_task.cancel()
                        hb_task = asyncio.create_task(self._heartbeat_loop(ws, interval_ms / 1000.0))
                        fresh_token = await self._ensure_access_token()
                        identify = {
                            "op": 2,
                            "d": {
                                "token": f"QQBot {fresh_token}",
                                "intents": intents,
                                "shard": [0, 1],
                                "properties": {
                                    "$os": "windows",
                                    "$browser": "gemini-girl",
                                    "$device": "gemini-girl",
                                },
                            },
                        }
                        await ws.send_str(json.dumps(identify))
                    elif op == 0:
                        evt_type = str(pkt.get("t") or "")
                        evt_data = pkt.get("d") or {}
                        if evt_type in ("READY", "RESUMED"):
                            await self._handle_dispatch_event(evt_type, evt_data)
                        else:
                            # 异步派发消息处理，避免阻塞 WS 收包与心跳保活
                            task = asyncio.create_task(self._handle_dispatch_safe(evt_type, evt_data))
                            self._dispatch_tasks.add(task)
                            task.add_done_callback(self._dispatch_tasks.discard)
                    elif op == 7:
                        self.logger.info("收到 QQ 官方网关 Reconnect 指令，准备重连")
                        break
                    elif op == 9:
                        self.logger.warning("QQ 官方网关 Invalid Session，刷新凭证后重试")
                        self._access_token = ""
                        await asyncio.sleep(2)
                        break
        finally:
            self.connected = False
            if hb_task and not hb_task.done():
                hb_task.cancel()

    async def _heartbeat_loop(self, ws: aiohttp.ClientWebSocketResponse, interval_sec: float) -> None:
        interval = max(5.0, interval_sec)
        while not self._stop_event.is_set() and not ws.closed:
            await asyncio.sleep(interval)
            if ws.closed:
                break
            await ws.send_str(json.dumps({"op": 1, "d": self._last_seq}))

    async def _run_webhook(self) -> None:
        # 校验基本配置，保证凭证存在
        await self._ensure_access_token()
        host = str(self.config.get("webhook_host") or "127.0.0.1").strip()
        port = int(self.config.get("webhook_port") or 8768)
        path = str(self.config.get("webhook_path") or "/webhook/qq_official").strip() or "/webhook/qq_official"
        if not path.startswith("/"):
            path = f"/{path}"

        app = web.Application()
        app.router.add_post(path, self.handle_webhook_request)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        self.connected = True
        self.logger.info("QQ 官方机器人 Webhook 监听已启动：http://%s:%s%s", host, port, path)
        try:
            await self._stop_event.wait()
        finally:
            self.connected = False
            await runner.cleanup()

    async def handle_webhook_request(self, request: web.Request) -> web.Response:
        if not self.config.get("enabled") or str(self.config.get("mode") or "websocket").lower() != "webhook":
            raise web.HTTPNotFound()
        client_secret = str(self.config.get("client_secret") or "").strip()
        if not client_secret:
            raise web.HTTPServiceUnavailable()
        raw_body = await request.read()
        try:
            payload = json.loads(raw_body)
            if not isinstance(payload, dict) or not isinstance(payload.get("d"), dict):
                raise ValueError()
        except ValueError:
            raise web.HTTPBadRequest() from None

        op = payload.get("op")
        data = payload["d"]
        if op == 13:
            plain_token, event_ts = data.get("plain_token"), data.get("event_ts")
            # An unsigned challenge must not be usable to sign a JSON event body.
            if (not isinstance(plain_token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", plain_token)
                    or not isinstance(event_ts, str) or not re.fullmatch(r"[0-9]{1,16}", event_ts)):
                raise web.HTTPBadRequest()
            return web.json_response({
                "plain_token": plain_token,
                "signature": sign_qq_webhook_challenge(client_secret, event_ts, plain_token),
            })

        timestamp = request.headers.get("X-Signature-Timestamp", "")
        signature = request.headers.get("X-Signature-Ed25519", "")
        if (not re.fullmatch(r"[0-9]{1,16}", timestamp)
                or abs(time.time() - int(timestamp)) > 300
                or not re.fullmatch(r"[0-9a-fA-F]{128}", signature)):
            raise web.HTTPForbidden()
        public_key = Ed25519PrivateKey.from_private_bytes(derive_qq_webhook_seed(client_secret)).public_key()
        try:
            public_key.verify(bytes.fromhex(signature), timestamp.encode("ascii") + raw_body)
        except InvalidSignature:
            raise web.HTTPForbidden() from None
        if op == 0:
            await self._handle_dispatch_event(str(payload.get("t") or ""), data)
            return web.json_response({"op": 12, "d": 0})
        return web.json_response({"ok": True})

    async def _handle_dispatch_safe(self, event_type: str, data: dict[str, Any]) -> None:
        try:
            await self._handle_dispatch_event(event_type, data)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.last_error = str(exc)
            self.logger.exception("处理 QQ 官方事件 %s 异常", event_type)

    async def _handle_dispatch_event(self, event_type: str, data: dict[str, Any]) -> None:
        if event_type in ("READY", "RESUMED"):
            self.connected = True
            if event_type == "READY":
                self._session_id = str(data.get("session_id") or "")
                user = data.get("user") or {}
                self._bot_info = {
                    "id": str(user.get("id") or ""),
                    "username": str(user.get("username") or "QQ官方机器人"),
                }
                self.logger.info("QQ 官方机器人已上线：%s (%s)", self._bot_info["username"], self._bot_info["id"])
            return

        if event_type == "C2C_MESSAGE_CREATE":
            author = data.get("author") or {}
            user_openid = str(author.get("user_openid") or author.get("id") or "").strip()
            if not user_openid:
                return
            await self._dispatch_chat_message(
                event_type=event_type,
                data=data,
                chat_id=user_openid,
                chat_type="private",
                sender_id=user_openid,
                sender_name=f"QQ用户_{user_openid[:8]}",
                is_mentioned=True,
            )
            return

        if event_type in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
            group_openid = str(data.get("group_openid") or "").strip()
            if not group_openid:
                return
            allow_groups = [str(g).strip() for g in self.config.get("allow_groups", []) if str(g).strip()]
            if allow_groups and group_openid not in allow_groups:
                return
            author = data.get("author") or {}
            member_openid = str(author.get("member_openid") or author.get("id") or "").strip()
            await self._dispatch_chat_message(
                event_type=event_type,
                data=data,
                chat_id=group_openid,
                chat_type="group",
                sender_id=member_openid or group_openid,
                sender_name=f"群成员_{(member_openid or group_openid)[:8]}",
                is_mentioned=(event_type == "GROUP_AT_MESSAGE_CREATE"),
            )
            return

        if event_type in ("AT_MESSAGE_CREATE", "MESSAGE_CREATE", "DIRECT_MESSAGE_CREATE"):
            author = data.get("author") or {}
            if author.get("bot"):
                return
            is_dm = event_type == "DIRECT_MESSAGE_CREATE"
            chat_id = str(data.get("guild_id") if is_dm else data.get("channel_id") or "").strip()
            if not chat_id:
                return
            sender_id = str(author.get("id") or "")
            await self._dispatch_chat_message(
                event_type=event_type,
                data=data,
                chat_id=chat_id,
                chat_type="guild_dm" if is_dm else "guild",
                sender_id=sender_id or chat_id,
                sender_name=str(author.get("username") or sender_id or "频道用户"),
                is_mentioned=is_dm or (event_type == "AT_MESSAGE_CREATE"),
            )

    async def _dispatch_chat_message(
        self,
        *,
        event_type: str,
        data: dict[str, Any],
        chat_id: str,
        chat_type: str,
        sender_id: str,
        sender_name: str,
        is_mentioned: bool,
    ) -> None:
        msg_id = str(data.get("id") or "").strip()
        if msg_id:
            self._latest_msg_id[f"{chat_type}:{chat_id}"] = (msg_id, time.time())

        raw_text = str(data.get("content") or "").strip()
        clean_text = AT_TAG_RE.sub("", raw_text).strip()

        images: list[ImageAttachment] = []
        for att in (data.get("attachments") or [])[:3]:
            if not isinstance(att, dict):
                continue
            ctype = str(att.get("content_type") or "")
            url = str(att.get("url") or "").strip()
            if url.startswith("//"):
                url = f"https:{url}"
            if url.startswith("http") and (not ctype or ctype.startswith("image/")):
                prepared = await download_and_prepare_image(url)
                if prepared:
                    images.append(prepared)

        if not clean_text and not images:
            return

        unified = UnifiedMessage(
            event_id=msg_id or str(time.time()),
            platform="qq_official",
            account_id=str(self.config.get("app_id") or "qq_official"),
            chat_id=chat_id,
            chat_type=chat_type,
            sender_id=sender_id,
            sender_name=sender_name,
            text=clean_text,
            images=images,
            is_mentioned=is_mentioned,
            raw_meta={"event_type": event_type, "msg_id": msg_id},
        )

        async def _reply(out: OutboundMessage) -> None:
            out_with_id = out
            if not out.reply_to_id and msg_id:
                out_with_id = OutboundMessage(
                    text=out.text,
                    images=out.images,
                    audio_path=out.audio_path,
                    reply_to_id=msg_id,
                )
            await self.send_direct(chat_id, out_with_id, chat_type=chat_type)

        await self.on_message(unified, _reply)

    def _next_msg_id_and_seq(self, chat_type: str, chat_id: str, explicit_msg_id: str = "") -> tuple[str | None, int]:
        now = time.time()
        target_id = explicit_msg_id.strip()
        if not target_id:
            latest = self._latest_msg_id.get(f"{chat_type}:{chat_id}")
            if latest and now - latest[1] < 3300:
                target_id = latest[0]
        if not target_id:
            return None, 1

        # 清理过期缓存防止长期运行内存增长
        if len(self._msg_seq_by_id) > 512:
            expired = [k for k, (_, ts) in self._msg_seq_by_id.items() if now - ts >= 3600]
            for k in expired:
                self._msg_seq_by_id.pop(k, None)

        prev_seq, prev_ts = self._msg_seq_by_id.get(target_id, (0, now))
        seq = (prev_seq + 1) if (now - prev_ts < 3300) else 1
        self._msg_seq_by_id[target_id] = (seq, now)
        return target_id, seq

    async def send_direct(self, chat_id: str, message: OutboundMessage, *, chat_type: str = "private") -> bool:
        token = await self._ensure_access_token()
        session = await self._get_session()
        headers = {
            "Authorization": f"QQBot {token}",
            "Content-Type": "application/json",
        }
        base = self._api_base()
        msg_id, msg_seq = self._next_msg_id_and_seq(chat_type, chat_id, message.reply_to_id)

        if chat_type in ("guild", "guild_dm"):
            endpoint = f"{base}/dms/{chat_id}/messages" if chat_type == "guild_dm" else f"{base}/channels/{chat_id}/messages"
            payload: dict[str, Any] = {"content": message.text}
            if msg_id:
                payload["msg_id"] = msg_id
            async with session.post(endpoint, json=payload, headers=headers) as resp:
                return resp.status < 400

        is_group = chat_type == "group"
        msg_endpoint = f"{base}/v2/groups/{chat_id}/messages" if is_group else f"{base}/v2/users/{chat_id}/messages"
        file_endpoint = f"{base}/v2/groups/{chat_id}/files" if is_group else f"{base}/v2/users/{chat_id}/files"

        sent_any = False
        if message.text:
            body: dict[str, Any] = {
                "content": message.text,
                "msg_type": 0,
                "msg_seq": msg_seq,
            }
            if msg_id:
                body["msg_id"] = msg_id
            async with session.post(msg_endpoint, json=body, headers=headers) as resp:
                if resp.status < 400:
                    sent_any = True
                else:
                    err_text = await resp.text()
                    self.last_error = f"发送失败（HTTP {resp.status}）：{err_text[:180]}"
                    self.logger.warning("QQ 官方发送文本失败（HTTP %s）：%s", resp.status, err_text[:200])

        for img in message.images:
            if not img.base64_data:
                continue
            upload_body = {
                "file_type": 1,
                "file_data": img.base64_data,
                "srv_send_msg": False,
            }
            async with session.post(file_endpoint, json=upload_body, headers=headers) as up_resp:
                if up_resp.status >= 400:
                    continue
                up_data = await up_resp.json()
                file_info = str(up_data.get("file_info") or "").strip()
                if not file_info:
                    continue
            _, img_seq = self._next_msg_id_and_seq(chat_type, chat_id, msg_id or "")
            media_body: dict[str, Any] = {
                "msg_type": 7,
                "media": {"file_info": file_info},
                "msg_seq": img_seq,
            }
            if msg_id:
                media_body["msg_id"] = msg_id
            async with session.post(msg_endpoint, json=media_body, headers=headers) as m_resp:
                if m_resp.status < 400:
                    sent_any = True

        return sent_any

    def status_dict(self) -> dict[str, Any]:
        st = super().status_dict()
        st["mode"] = str(self.config.get("mode") or "websocket")
        st["bot_info"] = dict(self._bot_info)
        return st
