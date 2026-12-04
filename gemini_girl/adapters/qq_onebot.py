"""QQ 个人号适配器：支持 OneBot v11 正向/反向 WS + NapCat/Lagrange WebUI 扫码与账密登录。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any

import aiohttp
from aiohttp import web

from gemini_girl.adapters.base import BaseChannelAdapter
from gemini_girl.core.models import ImageAttachment, OutboundMessage, UnifiedMessage
from gemini_girl.core.vision import download_and_prepare_image


CQ_IMAGE_RE = re.compile(r"\[CQ:image,[^\]]*(?:url|file)=([^,\]]+)[^\]]*\]")
CQ_AT_RE = re.compile(r"\[CQ:at,qq=(\d+)\]")
CQ_ANY_RE = re.compile(r"\[CQ:[^\]]+\]")


class QQOneBotAdapter(BaseChannelAdapter):
    """QQ 个人号异步适配器（OneBot v11 + WebUI 扫码/账密登录管理）。"""

    platform_name = "qq"

    def __init__(self, config: dict[str, Any], on_message) -> None:
        super().__init__(config, on_message)
        self._ws: aiohttp.ClientWebSocketResponse | web.WebSocketResponse | None = None
        self._http_session: aiohttp.ClientSession | None = None
        self._bot_qq: str = str(config.get("login_qq") or "").strip()
        self._bot_nickname: str = ""
        self._webui_jwt: str = ""
        self._last_qr: dict[str, Any] = {}

    async def _get_http(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        return self._http_session

    async def stop(self) -> None:
        await super().stop()
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    def _webui_base(self) -> str:
        return str(self.config.get("webui_url") or "http://127.0.0.1:6099").strip().rstrip("/")

    async def _webui_headers(self) -> dict[str, str]:
        token = str(self.config.get("webui_token") or self.config.get("access_token") or "").strip()
        if not token:
            return {"Content-Type": "application/json"}
        if self._webui_jwt:
            return {"Content-Type": "application/json", "Authorization": f"Bearer {self._webui_jwt}"}

        base = self._webui_base()
        sess = await self._get_http()
        # 兼容 NapCat WebUI 登录鉴权（SHA-256(token + ".napcat") 或明文密码换取 Credential）
        hashed = hashlib.sha256(f"{token}.napcat".encode("utf-8")).hexdigest()
        for body in ({"hash": hashed}, {"password": token}, {"token": token}):
            try:
                async with sess.post(f"{base}/api/auth/login", json=body) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        cred = str(((data.get("data") or {}).get("Credential")) or data.get("token") or "").strip()
                        if cred:
                            self._webui_jwt = cred
                            return {"Content-Type": "application/json", "Authorization": f"Bearer {cred}"}
            except Exception:
                break
        return {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}

    async def _webui_request(
        self,
        method: str,
        paths: list[str],
        *,
        payload: dict[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any], str]:
        base = self._webui_base()
        sess = await self._get_http()
        headers = await self._webui_headers()
        last_err = ""
        for path in paths:
            url = f"{base}{path}"
            try:
                async with sess.request(method, url, json=payload if method != "GET" else None, headers=headers) as resp:
                    text = await resp.text()
                    data = json.loads(text) if text.strip().startswith("{") else {}
                    if resp.status == 401:
                        self._webui_jwt = ""
                        headers = await self._webui_headers()
                        async with sess.request(method, url, json=payload if method != "GET" else None, headers=headers) as r2:
                            t2 = await r2.text()
                            d2 = json.loads(t2) if t2.strip().startswith("{") else {}
                            if r2.status < 400:
                                return True, d2, ""
                            last_err = str(d2.get("message") or t2[:200] or f"HTTP {r2.status}")
                            continue
                    if resp.status < 400:
                        return True, data, ""
                    last_err = str(data.get("message") or text[:200] or f"HTTP {resp.status}")
            except aiohttp.ClientError as exc:
                last_err = f"无法连接 QQ 协议端 WebUI（{base}）：{exc}"
                break
            except Exception as exc:
                last_err = str(exc)
        return False, {}, last_err or "请求失败"

    async def login_start(self) -> dict[str, Any]:
        """向本地 QQ 协议端（NapCat / Lagrange / OneBot WebUI）请求登录二维码。"""
        ok, data, err = await self._webui_request(
            "POST",
            ["/api/QQLogin/GetQQLoginQrcode", "/api/login/qrcode", "/get_login_qrcode"],
            payload={},
        )
        if not ok:
            # 再尝试 GET 兼容部分面板
            ok, data, err2 = await self._webui_request(
                "GET",
                ["/api/QQLogin/GetQQLoginQrcode", "/get_login_qrcode"],
            )
            if not ok:
                return {
                    "ok": False,
                    "status": "error",
                    "error": (
                        f"{err or err2}。个人 QQ 扫码/账密登录依赖本机运行的 NTQQ 协议端"
                        "（如 NapCatQQ WebUI 默认端口 6099）；若无第三方协议端，推荐使用「腾讯官方 QQ 机器人」。"
                    ),
                }

        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        qr_url = str(inner.get("qrcode") or inner.get("qrCodeUrl") or inner.get("url") or "").strip()
        qr_base64 = str(inner.get("qrImgBase64") or inner.get("base64") or inner.get("img") or "").strip()
        if qr_base64.startswith("data:image/"):
            qr_base64 = qr_base64.split(",", 1)[1]
        if not qr_url and not qr_base64:
            msg = str(data.get("message") or inner.get("message") or "未返回二维码，可能已登录或正在初始化")
            poll = await self.login_poll()
            if poll.get("logged_in"):
                return {"ok": True, **poll}
            return {"ok": False, "status": "error", "error": msg}

        self._last_qr = {"qr_url": qr_url, "qr_base64": qr_base64}
        return {
            "ok": True,
            "status": "waiting",
            "qr_url": qr_url,
            "qr_base64": qr_base64,
            "message": "请使用手机 QQ 扫描二维码确认登录",
        }

    async def login_poll(self) -> dict[str, Any]:
        """轮询 QQ 扫码/在线状态。"""
        # 1. 若 OneBot WS 已连上且拿到 self_id，直接返回已登录
        if self.connected and self._bot_qq:
            return {
                "ok": True,
                "status": "logged_in",
                "logged_in": True,
                "account": self._bot_qq,
                "nickname": self._bot_nickname or self._bot_qq,
            }

        ok, data, err = await self._webui_request(
            "GET",
            ["/api/QQLogin/CheckLoginStatus", "/api/login/status", "/get_login_info"],
        )
        if not ok:
            return {"ok": False, "status": "error", "logged_in": False, "error": err}

        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        is_online = bool(
            inner.get("isLogin")
            or inner.get("online")
            or inner.get("logged_in")
            or inner.get("user_id")
            or inner.get("uin")
        )
        uin = str(inner.get("uin") or inner.get("user_id") or inner.get("qq") or "").strip()
        nick = str(inner.get("nickName") or inner.get("nickname") or "").strip()
        qrcode_err = str(inner.get("loginError") or inner.get("errMsg") or "").strip()
        if is_online and uin:
            self._bot_qq = uin
            self._bot_nickname = nick
            return {
                "ok": True,
                "status": "logged_in",
                "logged_in": True,
                "account": uin,
                "nickname": nick or uin,
            }
        if qrcode_err:
            return {"ok": True, "status": "waiting", "logged_in": False, "message": qrcode_err}
        return {"ok": True, "status": "waiting", "logged_in": False, "message": "等待手机 QQ 扫码确认..."}

    async def login_with_password(self, account: str, password: str = "", captcha: str = "") -> dict[str, Any]:
        """通过 QQ 协议端执行账号密码/快速登录。"""
        uin = (account or "").strip()
        if not uin:
            return {"ok": False, "error": "请输入 QQ 账号"}

        # 若未提供密码，优先尝试协议端快速登录（SetQuickLogin）
        if not password:
            ok, data, err = await self._webui_request(
                "POST",
                ["/api/QQLogin/SetQuickLogin", "/api/login/quick"],
                payload={"uin": uin},
            )
            if not ok:
                return {"ok": False, "error": f"快速登录失败：{err}。如需密码登录请填写密码或使用扫码登录。"}
            code = data.get("code", 0)
            if code not in (0, 200, None):
                return {"ok": False, "error": str(data.get("message") or "快速登录被协议端拒绝，请尝试扫码登录")}
            self._bot_qq = uin
            return {"ok": True, "status": "logged_in", "account": uin, "message": "已提交快速登录请求，正在建立连接"}

        # 账密登录请求（由本机协议端处理加密与风控校验）
        ok, data, err = await self._webui_request(
            "POST",
            ["/api/QQLogin/LoginByPassword", "/api/login/password", "/login_by_password"],
            payload={"uin": uin, "account": uin, "password": password, "captcha": captcha},
        )
        if not ok:
            return {
                "ok": False,
                "error": f"账密登录请求失败：{err}。提示：新版 NTQQ 协议对密码登录有设备锁/滑块风控限制，推荐直接点击「扫码登录 QQ」。",
            }
        code = data.get("code", 0)
        if code not in (0, 200, None):
            return {"ok": False, "error": str(data.get("message") or data.get("msg") or "账密登录失败，请尝试扫码")}
        self._bot_qq = uin
        return {"ok": True, "status": "logged_in", "account": uin, "message": "账密登录成功"}

    async def logout(self) -> dict[str, Any]:
        """注销 QQ 登录态并断开连接。"""
        await self._webui_request("POST", ["/api/QQLogin/Logout", "/logout"], payload={})
        self._bot_qq = ""
        self._bot_nickname = ""
        self.connected = False
        return {"ok": True}

    async def _run(self) -> None:
        mode = str(self.config.get("mode") or "forward_ws").lower()
        if mode == "reverse_ws":
            await self._run_reverse_ws()
        else:
            await self._run_forward_ws()

    async def _run_forward_ws(self) -> None:
        ws_url = str(self.config.get("ws_url") or "ws://127.0.0.1:3001").strip()
        token = str(self.config.get("access_token") or "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}

        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(ws_url, headers=headers, heartbeat=25.0) as ws:
                self._ws = ws
                self.connected = True
                self.logger.info("QQ OneBot v11 正向 WS 已连接：%s", ws_url)
                # 主动拉取一次登录账号信息
                await ws.send_str(json.dumps({"action": "get_login_info", "echo": "gemini_girl_login_info"}))
                async for msg in ws:
                    if self._stop_event.is_set():
                        break
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await self._handle_payload(json.loads(msg.data))

    async def _run_reverse_ws(self) -> None:
        host = str(self.config.get("reverse_host") or "127.0.0.1")
        port = int(self.config.get("reverse_port") or 8766)
        token = str(self.config.get("access_token") or "").strip()

        async def _ws_handler(request: web.Request) -> web.WebSocketResponse:
            if token and request.headers.get("Authorization") != f"Bearer {token}":
                raise web.HTTPUnauthorized(text="Invalid OneBot access_token")
            ws = web.WebSocketResponse(heartbeat=25.0)
            await ws.prepare(request)
            self._ws = ws
            self.connected = True
            self.logger.info("QQ OneBot v11 反向 WS 收到协议端接入")
            await ws.send_str(json.dumps({"action": "get_login_info", "echo": "gemini_girl_login_info"}))
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await self._handle_payload(json.loads(msg.data))
            self.connected = False
            return ws

        app = web.Application()
        app.router.add_get("/", _ws_handler)
        app.router.add_get("/onebot/v11/ws", _ws_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        self.logger.info("QQ OneBot v11 反向 WS 监听已启动：ws://%s:%s", host, port)
        try:
            await self._stop_event.wait()
        finally:
            await runner.cleanup()

    async def _handle_payload(self, data: dict[str, Any]) -> None:
        if data.get("echo") == "gemini_girl_login_info" and isinstance(data.get("data"), dict):
            info = data["data"]
            self._bot_qq = str(info.get("user_id") or self._bot_qq)
            self._bot_nickname = str(info.get("nickname") or self._bot_nickname)
            return

        if data.get("post_type") == "meta_event":
            if data.get("self_id"):
                self._bot_qq = str(data["self_id"])
            return

        if data.get("post_type") != "message":
            return
        self._bot_qq = str(data.get("self_id") or self._bot_qq)
        msg_type = str(data.get("message_type") or "private")
        sender = data.get("sender") or {}
        user_id = str(data.get("user_id") or "")
        group_id = str(data.get("group_id") or "")
        chat_id = group_id if msg_type == "group" else user_id
        chat_type = "group" if msg_type == "group" else "private"

        # 群聊白名单检查（若配置了 allow_groups，则仅允许白名单内的群）
        allow_groups = [str(g) for g in self.config.get("allow_groups", []) if str(g).strip()]
        if chat_type == "group" and allow_groups and group_id not in allow_groups:
            return

        text, image_urls, is_mentioned = self._extract_message_parts(data.get("message"), data.get("raw_message", ""))
        images: list[ImageAttachment] = []
        failed_images = 0
        for url in image_urls[:3]:
            att = await download_and_prepare_image(url)
            if att:
                images.append(att)
            else:
                failed_images += 1

        if not text and not images:
            # Do not silently drop pure-image messages. Group wake-up rules still apply.
            if image_urls and (chat_type == "private" or is_mentioned):
                self.logger.warning("QQ 图片消息无法下载或解码（%d 张）", failed_images)
                await self.send_direct(
                    chat_id,
                    OutboundMessage(
                        text="⚠️ 我收到了图片，但暂时无法读取它。请重新发送图片，或检查 QQ 协议端的图片下载设置。",
                        reply_to_id=str(data.get("message_id") or ""),
                    ),
                    chat_type=chat_type,
                )
            return

        if failed_images:
            self.logger.warning("QQ 图文消息中有 %d 张图片无法下载或解码", failed_images)
            await self.send_direct(
                chat_id,
                OutboundMessage(
                    text=f"⚠️ 其中 {failed_images} 张图片无法读取；我会继续处理可读取的图片和文字。",
                    reply_to_id=str(data.get("message_id") or "") if chat_type == "group" else "",
                ),
                chat_type=chat_type,
            )

        unified = UnifiedMessage(
            event_id=str(data.get("message_id") or ""),
            platform="qq",
            account_id=self._bot_qq or "default",
            chat_id=chat_id,
            chat_type=chat_type,
            sender_id=user_id,
            sender_name=str(sender.get("card") or sender.get("nickname") or user_id),
            text=text,
            images=images,
            is_mentioned=is_mentioned,
            raw_meta={"group_id": group_id},
        )

        async def _reply(out: OutboundMessage) -> None:
            await self.send_direct(chat_id, out, chat_type=chat_type)

        await self.on_message(unified, _reply)

    def _extract_message_parts(self, message: Any, raw_message: str) -> tuple[str, list[str], bool]:
        text_parts: list[str] = []
        image_urls: list[str] = []
        is_mentioned = False

        if isinstance(message, list):
            for seg in message:
                if not isinstance(seg, dict):
                    continue
                stype = seg.get("type")
                sdata = seg.get("data") or {}
                if stype == "text":
                    text_parts.append(str(sdata.get("text") or ""))
                elif stype == "image":
                    # Local OneBot file/path values are retained only to surface an
                    # unsupported download to the sender; they are never read as paths.
                    url = str(sdata.get("url") or sdata.get("file") or sdata.get("path") or "").strip()
                    if url:
                        image_urls.append(url)
                elif stype == "at":
                    qq_target = str(sdata.get("qq") or "")
                    if self._bot_qq and qq_target == self._bot_qq:
                        is_mentioned = True
            return "".join(text_parts).strip(), image_urls, is_mentioned

        raw = str(message or raw_message or "")
        for m in CQ_IMAGE_RE.finditer(raw):
            u = m.group(1).replace("&amp;", "&")
            if u:
                image_urls.append(u)
        for m in CQ_AT_RE.finditer(raw):
            if self._bot_qq and m.group(1) == self._bot_qq:
                is_mentioned = True
        clean_txt = CQ_ANY_RE.sub("", raw).strip()
        return clean_txt, image_urls, is_mentioned

    async def send_direct(self, chat_id: str, message: OutboundMessage, *, chat_type: str = "private") -> bool:
        if not self._ws or self._ws.closed:
            return False
        segments: list[dict[str, Any]] = []
        if message.reply_to_id and chat_type == "group":
            segments.append({"type": "reply", "data": {"id": str(message.reply_to_id)}})
        if message.text:
            segments.append({"type": "text", "data": {"text": message.text}})
        for img in message.images:
            if img.base64_data:
                segments.append({"type": "image", "data": {"file": f"base64://{img.base64_data}"}})
        if message.audio_path:
            segments.append({"type": "record", "data": {"file": f"file:///{message.audio_path.replace(chr(92), '/')}"}})

        if not segments:
            return False

        action = "send_group_msg" if chat_type == "group" else "send_private_msg"
        params: dict[str, Any] = {"message": segments}
        if chat_type == "group":
            params["group_id"] = int(chat_id) if str(chat_id).isdigit() else chat_id
        else:
            params["user_id"] = int(chat_id) if str(chat_id).isdigit() else chat_id

        await self._ws.send_str(json.dumps({"action": action, "params": params}, ensure_ascii=False))
        return True

    def status_dict(self) -> dict[str, Any]:
        st = super().status_dict()
        st["mode"] = str(self.config.get("mode") or "forward_ws")
        st["bot_qq"] = self._bot_qq
        st["bot_nickname"] = self._bot_nickname
        return st
