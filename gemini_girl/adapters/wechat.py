"""微信双模式适配器：Gewechat / WeChatPad（含内置扫码登录、状态轮询与本地回调监听） + 企业微信。

回调由适配器的独立监听端口接收，不与管理面板共用端口。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any
import xml.etree.ElementTree as ET

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from yarl import URL

from gemini_girl.adapters.base import BaseChannelAdapter
from gemini_girl.core.models import OutboundMessage, UnifiedMessage
from gemini_girl.core.vision import download_and_prepare_image


class WeChatAdapter(BaseChannelAdapter):
    """微信（个人微信协议网关扫码登录 + 企业微信自建应用）异步适配器。"""

    platform_name = "wechat"

    def __init__(self, config: dict[str, Any], on_message) -> None:
        super().__init__(config, on_message)
        self._wecom_token: str = ""
        self._wecom_token_expire: float = 0.0
        self._session: aiohttp.ClientSession | None = None
        self._wxid: str = ""
        self._nickname: str = ""
        self._pending_uuid: str = ""

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        return self._session

    async def stop(self) -> None:
        await super().stop()
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    def _gewe_base(self) -> str:
        return str(self.config.get("gewechat_base_url") or "http://127.0.0.1:2531/v2/api").strip().rstrip("/")

    def _gewe_headers(self) -> dict[str, str]:
        token = str(self.config.get("gewechat_token") or "").strip()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-GEWE-TOKEN"] = token
        return headers

    def _effective_callback_url(self) -> str:
        explicit = str(self.config.get("callback_url") or "").strip()
        port = int(self.config.get("webhook_port") or 8769)
        token = self._gewe_callback_token()
        if not token:
            return ""
        url = URL(explicit or f"http://127.0.0.1:{port}/webhook/wechat/gewechat")
        if url.scheme not in ("http", "https") or not url.host:
            return ""
        return str(url.update_query(callback_token=token))

    def _gewe_callback_token(self) -> str:
        explicit = str(self.config.get("callback_token") or "").strip()
        if explicit.isascii() and len(explicit) >= 32:
            return explicit
        gateway_token = str(self.config.get("gewechat_token") or "").strip()
        return hmac.digest(gateway_token.encode(), b"gemini-girl:gewechat:callback", "sha256").hex() if gateway_token else ""

    async def _register_gewechat_callback(self) -> bool:
        base = self._gewe_base()
        token = str(self.config.get("gewechat_token") or "").strip()
        callback_url = self._effective_callback_url()
        if not base or not callback_url:
            return False
        sess = await self._get_session()
        for path in ("/tools/setCallback", "/login/setCallback"):
            try:
                async with sess.post(
                    f"{base}{path}",
                    json={"token": token, "callbackUrl": callback_url},
                    headers=self._gewe_headers(),
                ) as resp:
                    if resp.status < 400:
                        data = await resp.json()
                        if data.get("ret") in (200, 0, None):
                            return True
            except Exception:
                continue
        return False

    async def login_start(self) -> dict[str, Any]:
        """向 Gewechat / WeChatPad 网关获取微信登录二维码。"""
        mode = str(self.config.get("mode") or "gewechat").lower()
        if mode == "wecom":
            return {
                "ok": False,
                "status": "error",
                "error": "当前微信处于企业微信（wecom）模式，请直接填写 CorpID / AgentID / Secret 后保存连接。",
            }

        base = self._gewe_base()
        app_id = str(self.config.get("gewechat_app_id") or "").strip()
        sess = await self._get_session()
        try:
            async with sess.post(
                f"{base}/login/getLoginQrCode",
                json={"appId": app_id},
                headers=self._gewe_headers(),
            ) as resp:
                text = await resp.text()
                data = json.loads(text) if text.strip().startswith("{") else {}
                if resp.status >= 400 or (data.get("ret") not in (200, 0, None)):
                    return {
                        "ok": False,
                        "status": "error",
                        "error": str(data.get("msg") or text[:240] or f"获取微信二维码失败（HTTP {resp.status}）"),
                    }
        except aiohttp.ClientError as exc:
            return {
                "ok": False,
                "status": "error",
                "error": f"无法连接 Gewechat/WeChatPad 网关（{base}）：{exc}。请先启动本地微信协议网关或改用企业微信模式。",
            }

        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        new_app_id = str(inner.get("appId") or app_id).strip()
        uuid = str(inner.get("uuid") or inner.get("loginKey") or "").strip()
        qr_base64 = str(inner.get("qrImgBase64") or inner.get("base64") or "").strip()
        qr_url = str(inner.get("qrCodeUrl") or inner.get("qrData") or "").strip()
        if qr_base64.startswith("data:image/"):
            qr_base64 = qr_base64.split(",", 1)[1]
        self._pending_uuid = uuid
        return {
            "ok": True,
            "status": "waiting",
            "app_id": new_app_id,
            "uuid": uuid,
            "qr_base64": qr_base64,
            "qr_url": qr_url,
            "message": "请使用手机微信扫描二维码并在手机上确认登录",
        }

    async def login_poll(self, uuid: str = "", captcha: str = "") -> dict[str, Any]:
        """轮询 Gewechat / WeChatPad 扫码登录结果。"""
        base = self._gewe_base()
        app_id = str(self.config.get("gewechat_app_id") or "").strip()
        target_uuid = (uuid or self._pending_uuid or "").strip()
        if not app_id or not target_uuid:
            return {"ok": False, "status": "error", "logged_in": False, "error": "缺少 app_id 或 uuid，请重新获取二维码"}

        sess = await self._get_session()
        payload = {
            "appId": app_id,
            "uuid": target_uuid,
            "loginKey": target_uuid,
            "captchCode": captcha.strip(),
        }
        try:
            async with sess.post(
                f"{base}/login/checkLogin",
                json=payload,
                headers=self._gewe_headers(),
            ) as resp:
                text = await resp.text()
                data = json.loads(text) if text.strip().startswith("{") else {}
                if resp.status >= 400:
                    return {"ok": False, "status": "error", "logged_in": False, "error": text[:200]}
        except aiohttp.ClientError as exc:
            return {"ok": False, "status": "error", "logged_in": False, "error": str(exc)}

        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        status_code = inner.get("status")
        login_info = inner.get("loginInfo") if isinstance(inner.get("loginInfo"), dict) else inner
        wxid = str(login_info.get("wxid") or inner.get("wxid") or "").strip()
        nickname = str(login_info.get("nickName") or inner.get("nickName") or "").strip()

        if status_code == 2 or (wxid and status_code in (None, 2)):
            self._wxid = wxid
            self._nickname = nickname
            self.connected = True
            self.last_error = ""
            return {
                "ok": True,
                "status": "logged_in",
                "logged_in": True,
                "account": wxid,
                "nickname": nickname or wxid,
                "app_id": app_id,
            }
        if status_code == 1:
            return {
                "ok": True,
                "status": "scanned",
                "logged_in": False,
                "nickname": nickname,
                "message": "已扫码，请在手机微信点击确认登录（若提示验证码请输入后重试）",
            }
        if inner.get("needCaptcha") or status_code == 3:
            return {
                "ok": True,
                "status": "need_captcha",
                "logged_in": False,
                "message": "异地登录需要输入验证码后继续确认",
            }
        return {"ok": True, "status": "waiting", "logged_in": False, "message": "等待手机微信扫码..."}

    async def logout(self) -> dict[str, Any]:
        """退出微信登录态。"""
        app_id = str(self.config.get("gewechat_app_id") or "").strip()
        if app_id:
            sess = await self._get_session()
            try:
                await sess.post(f"{self._gewe_base()}/login/logout", json={"appId": app_id}, headers=self._gewe_headers())
            except Exception:
                pass
        self._wxid = ""
        self._nickname = ""
        self.connected = False
        return {"ok": True}

    async def _run(self) -> None:
        mode = str(self.config.get("mode") or "gewechat").lower()
        session = await self._get_session()

        if mode == "wecom":
            token = await self._ensure_wecom_token(session)
            if not token:
                raise RuntimeError("企业微信鉴权失败：请检查 CorpID 与 Secret 配置")
            self.connected = True
        else:
            app_id = str(self.config.get("gewechat_app_id") or "").strip()
            if not app_id:
                self.connected = False
                self.last_error = "微信尚未扫码登录（缺少 appId），请在面板点击「扫码登录微信」"
            else:
                # 校验 Gewechat 网关连通性与在线状态
                try:
                    async with session.post(
                        f"{self._gewe_base()}/login/checkOnline",
                        json={"appId": app_id},
                        headers=self._gewe_headers(),
                    ) as resp:
                        data = await resp.json()
                        online = bool(data.get("data") is True or (isinstance(data.get("data"), dict) and data["data"].get("online")))
                        if resp.status < 400 and data.get("ret") in (200, 0, None):
                            self.connected = online
                            if not online:
                                self.last_error = "微信当前处于离线状态，请点击「扫码登录微信」重新登录"
                        else:
                            self.connected = False
                            self.last_error = str(data.get("msg") or "微信在线状态校验失败")
                except aiohttp.ClientError as exc:
                    raise RuntimeError(f"无法连接 Gewechat 网关（{self._gewe_base()}）：{exc}") from exc

        # Both runtime modes use the adapter's own callback listener.
        host = str(self.config.get("webhook_host") or "127.0.0.1").strip()
        port = int(self.config.get("webhook_port") or 8769)

        app = web.Application()
        app.router.add_post("/webhook/wechat/gewechat", self.handle_gewechat_request)
        app.router.add_get("/webhook/wechat/wecom", self.handle_wecom_request, allow_head=False)
        app.router.add_post("/webhook/wechat/wecom", self.handle_wecom_request)
        # The Gewechat callback credential is carried in the configured URL.
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, host, port).start()
            self.logger.info("微信本地 Webhook 回调服务已启动：http://%s:%s/webhook/wechat/%s", host, port, mode)
            if mode == "gewechat" and self.connected and not await self._register_gewechat_callback():
                raise RuntimeError("Gewechat 回调注册失败，请检查回调 URL、端口与网关 Token")
            await self._stop_event.wait()
        finally:
            self.connected = False
            await runner.cleanup()

    async def handle_gewechat_request(self, request: web.Request) -> web.Response:
        if not self.config.get("enabled") or str(self.config.get("mode") or "gewechat").lower() != "gewechat":
            raise web.HTTPNotFound()
        expected = self._gewe_callback_token()
        supplied = request.query.get("callback_token", "")
        if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
            raise web.HTTPForbidden()
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError()
        except ValueError:
            raise web.HTTPBadRequest() from None
        await self._handle_gewechat_webhook(payload)
        return web.json_response({"ret": 200})

    async def _handle_gewechat_webhook(self, payload: dict[str, Any]) -> None:
        """处理 Gewechat / WeChatPad 协议网关推送的入站消息 JSON。"""
        if not self.config.get("enabled"):
            return
        data = payload.get("Data") or payload.get("data") or payload
        if not isinstance(data, dict):
            return

        from_user = str((data.get("FromUserName") or {}).get("string") or data.get("fromUser") or "").strip()
        if not from_user:
            return
        is_group = "@chatroom" in from_user
        sender_id = from_user
        raw_text = str((data.get("Content") or {}).get("string") or data.get("content") or "").strip()

        if is_group and ":\n" in raw_text:
            actual_sender, raw_text = raw_text.split(":\n", 1)
            sender_id = actual_sender.strip()

        images = []
        img_url = str(data.get("imageUrl") or "").strip()
        if img_url:
            att = await download_and_prepare_image(img_url)
            if att:
                images.append(att)

        if not raw_text and not images:
            return

        unified = UnifiedMessage(
            event_id=str(data.get("MsgId") or time.time()),
            platform="wechat",
            account_id=str(self.config.get("gewechat_app_id") or "gewechat"),
            chat_id=from_user,
            chat_type="group" if is_group else "private",
            sender_id=sender_id,
            sender_name=sender_id,
            text=raw_text,
            images=images,
            is_mentioned=not is_group,
        )

        async def _reply(out: OutboundMessage) -> None:
            await self.send_direct(from_user, out, chat_type="group" if is_group else "private")

        await self.on_message(unified, _reply)

    async def handle_wecom_request(self, request: web.Request) -> web.Response:
        if not self.config.get("enabled") or str(self.config.get("mode") or "gewechat").lower() != "wecom":
            raise web.HTTPNotFound()
        q = request.query
        if request.method == "GET":
            encrypted = q.get("echostr", "")
        else:
            try:
                encrypted = ET.fromstring(await request.read()).findtext("Encrypt") or ""
            except ET.ParseError:
                raise web.HTTPBadRequest() from None
        if not self.verify_wecom_signature(q.get("msg_signature", ""), q.get("timestamp", ""), q.get("nonce", ""), encrypted):
            raise web.HTTPForbidden()
        try:
            plain = self._decrypt_wecom_callback(encrypted)
            if request.method == "GET":
                return web.Response(body=plain, content_type="text/plain", charset="utf-8")
            root = ET.fromstring(plain)
        except (ValueError, ET.ParseError):
            raise web.HTTPForbidden() from None
        await self._handle_wecom_webhook(root)
        return web.Response(text="success")

    async def _handle_wecom_webhook(self, root: ET.Element) -> None:
        """处理已经验签、解密并验证接收方的企业微信消息。"""
        if not self.config.get("enabled"):
            return
        msg_type = (root.findtext("MsgType") or "").strip()
        from_user = (root.findtext("FromUserName") or "").strip()
        if not from_user:
            return
        msg_id = (root.findtext("MsgId") or str(time.time())).strip()
        text = (root.findtext("Content") or "").strip()
        pic_url = (root.findtext("PicUrl") or "").strip()

        images = []
        if msg_type == "image" and pic_url:
            att = await download_and_prepare_image(pic_url)
            if att:
                images.append(att)

        if not text and not images:
            return

        unified = UnifiedMessage(
            event_id=msg_id,
            platform="wechat",
            account_id=str(self.config.get("wecom_corp_id") or "wecom"),
            chat_id=from_user,
            chat_type="private",
            sender_id=from_user,
            sender_name=from_user,
            text=text,
            images=images,
            is_mentioned=True,
        )

        async def _reply(out: OutboundMessage) -> None:
            await self.send_direct(from_user, out, chat_type="private")

        await self.on_message(unified, _reply)

    def verify_wecom_signature(self, msg_signature: str, timestamp: str, nonce: str, echostr: str) -> bool:
        """校验企业微信回调 URL 签名。"""
        token = str(self.config.get("wecom_token") or "")
        if (not token or not nonce or not echostr or not re.fullmatch(r"[0-9]{1,16}", timestamp)
                or abs(time.time() - int(timestamp)) > 300 or not re.fullmatch(r"[0-9a-f]{40}", msg_signature)):
            return False
        items = sorted([token, timestamp, nonce, echostr])
        digest = hashlib.sha1("".join(items).encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest, msg_signature)

    def _decrypt_wecom_callback(self, encrypted: str) -> bytes:
        corp_id = str(self.config.get("wecom_corp_id") or "").strip().encode()
        encoding_key = str(self.config.get("wecom_encoding_aes_key") or "").strip()
        if not corp_id or not re.fullmatch(r"[A-Za-z0-9+/]{43}", encoding_key):
            raise ValueError("Missing WeCom callback configuration")
        key = base64.b64decode(encoding_key + "=", validate=True)
        ciphertext = base64.b64decode(encrypted, validate=True)
        decryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        # WeCom uses a 32-byte padding boundary and a 16-byte random prefix.
        pad = padded[-1] if padded else 0
        if not 1 <= pad <= 32 or padded[-pad:] != bytes([pad]) * pad or len(padded) - pad < 20:
            raise ValueError("Invalid WeCom callback padding")
        data = padded[:-pad]
        end = 20 + int.from_bytes(data[16:20], "big")
        if end > len(data) or not hmac.compare_digest(data[end:], corp_id):
            raise ValueError("Invalid WeCom receiver ID")
        return data[20:end]

    async def send_direct(self, chat_id: str, message: OutboundMessage, *, chat_type: str = "private") -> bool:
        mode = str(self.config.get("mode") or "gewechat").lower()
        session = await self._get_session()

        if mode == "wecom":
            token = await self._ensure_wecom_token(session)
            if not token:
                return False
            url = f"https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token={token}"
            body = {
                "touser": chat_id,
                "msgtype": "text",
                "agentid": int(self.config.get("wecom_agent_id") or 0),
                "text": {"content": message.text},
            }
            async with session.post(url, json=body) as resp:
                res = await resp.json()
                return res.get("errcode", -1) == 0

        # Gewechat / WeChatPad HTTP API 发送
        base = self._gewe_base()
        app_id = str(self.config.get("gewechat_app_id") or "")
        headers = self._gewe_headers()
        sent = False
        if message.text:
            payload = {"appId": app_id, "toWxid": chat_id, "content": message.text}
            async with session.post(f"{base}/message/postText", json=payload, headers=headers) as resp:
                if resp.status < 400:
                    sent = True
        for img in message.images:
            if img.base64_data:
                data_uri = f"data:{img.mime_type};base64,{img.base64_data}"
                img_payload = {"appId": app_id, "toWxid": chat_id, "imgUrl": data_uri}
                async with session.post(f"{base}/message/postImage", json=img_payload, headers=headers) as resp:
                    if resp.status < 400:
                        sent = True
        return sent

    async def _ensure_wecom_token(self, session: aiohttp.ClientSession) -> str:
        if self._wecom_token and time.time() < self._wecom_token_expire:
            return self._wecom_token
        corp_id = str(self.config.get("wecom_corp_id") or "")
        secret = str(self.config.get("wecom_secret") or "")
        if not corp_id or not secret:
            return ""
        url = f"https://qyapi.weixin.qq.com/cgi-bin/gettoken?corpid={corp_id}&corpsecret={secret}"
        async with session.get(url) as resp:
            data = await resp.json()
        self._wecom_token = str(data.get("access_token") or "")
        if not self._wecom_token:
            self.last_error = str(data.get("errmsg") or "获取企业微信 access_token 失败")
            return ""
        self._wecom_token_expire = time.time() + max(60, int(data.get("expires_in") or 7200) - 120)
        return self._wecom_token

    def status_dict(self) -> dict[str, Any]:
        st = super().status_dict()
        st["mode"] = str(self.config.get("mode") or "gewechat")
        st["wxid"] = self._wxid
        st["nickname"] = self._nickname
        return st
