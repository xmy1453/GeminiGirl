"""端到端单元测试：腾讯官方 QQ 机器人 (API v2)、QQ 扫码/账密登录、微信扫码登录与本地回调监听。"""

from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import unittest
from pathlib import Path

from aiohttp import ClientSession, web

from gemini_girl.adapters.qq_official import (
    QQOfficialBotAdapter,
    ed25519_sign_with_seed,
)
from gemini_girl.adapters.qq_onebot import QQOneBotAdapter
from gemini_girl.app import GeminiGirlRuntime
from gemini_girl.core.models import OutboundMessage, UnifiedMessage


class TestSocialChannels(unittest.IsolatedAsyncioTestCase):
    """覆盖 QQ 官方机器人 API v2、QQ 个人号登录、微信扫码登录与配置脱敏。"""

    async def test_onebot_image_failure_is_reported_without_reading_local_paths(self) -> None:
        from unittest.mock import AsyncMock, patch

        received: list[UnifiedMessage] = []
        adapter = QQOneBotAdapter({}, lambda msg, send: self._capture(msg, send, received))
        sent: list[tuple[str, OutboundMessage, str]] = []

        async def _send(chat_id: str, out: OutboundMessage, *, chat_type: str = "private") -> bool:
            sent.append((chat_id, out, chat_type))
            return True

        adapter.send_direct = _send  # type: ignore[method-assign]
        payload = {
            "post_type": "message", "message_type": "private", "user_id": 42,
            "message_id": 99, "message": [{"type": "image", "data": {"file": r"C:\private\image.png"}}],
        }
        with patch("gemini_girl.adapters.qq_onebot.download_and_prepare_image", new_callable=AsyncMock, return_value=None) as download:
            await adapter._handle_payload(payload)
            download.assert_awaited_once_with(r"C:\private\image.png")
        self.assertEqual(received, [])
        self.assertEqual(len(sent), 1)
        self.assertIn("无法读取", sent[0][1].text)
        self.assertEqual(sent[0][0], "42")

    async def test_onebot_unmentioned_group_image_failure_stays_silent(self) -> None:
        from unittest.mock import AsyncMock, patch

        adapter = QQOneBotAdapter({}, lambda *_: asyncio.sleep(0))
        sent: list[OutboundMessage] = []

        async def _send(chat_id: str, out: OutboundMessage, *, chat_type: str = "private") -> bool:
            sent.append(out)
            return True

        adapter.send_direct = _send  # type: ignore[method-assign]
        payload = {
            "post_type": "message", "message_type": "group", "group_id": 7,
            "user_id": 42, "message_id": 99,
            "message": [{"type": "image", "data": {"url": "https://example.invalid/image.png"}}],
        }
        with patch("gemini_girl.adapters.qq_onebot.download_and_prepare_image", new_callable=AsyncMock, return_value=None):
            await adapter._handle_payload(payload)
        self.assertEqual(sent, [])

    @staticmethod
    async def _capture(msg: UnifiedMessage, send, target: list[UnifiedMessage]) -> None:
        target.append(msg)

    async def test_web_chat_reports_vision_errors_instead_of_success(self) -> None:
        from unittest.mock import AsyncMock, patch

        with tempfile.TemporaryDirectory() as tmp:
            rt = GeminiGirlRuntime(data_dir=tmp)
            try:
                rt.config_mgr.update_section("vision", {"mode": "dedicated", "provider_id": "antigravity"})
                # The image path is checked with a real small data URI so no network/file access occurs.
                from io import BytesIO
                import base64
                from PIL import Image
                buf = BytesIO()
                Image.new("RGB", (2, 2), "red").save(buf, format="PNG")
                encoded = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
                with patch.object(rt.gateway, "generate", new_callable=AsyncMock, side_effect=RuntimeError("vision backend unavailable")):
                    result = await rt.dispatch_action("simulate_chat", {
                        "text": "这是什么？", "images_base64": [encoded],
                    })
                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "vision_failed")
                self.assertTrue(any("图片识别失败" in bubble for bubble in result["bubbles"]))
            finally:
                await rt.gateway.close()
                rt.db.close()

    async def test_ed25519_rfc8032_and_qq_official_ws(self) -> None:
        # 1. RFC 8032 官方测试向量 #1 校验，确保纯 Python Ed25519 实现字节级精确
        seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        expected_sig = (
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        )
        self.assertEqual(ed25519_sign_with_seed(seed, b"").hex(), expected_sig)

        # 2. Mock 官方 getAppAccessToken + /gateway + /v2/users + /v2/groups + WS 网关
        sent_api_calls: list[tuple[str, dict]] = []
        received_messages: list[UnifiedMessage] = []

        async def _mock_token(req: web.Request) -> web.Response:
            body = await req.json()
            if body.get("appId") == "bot-100" and body.get("clientSecret") == "sec-xyz":
                return web.json_response({"access_token": "tok_v2_abc", "expires_in": 7200})
            return web.Response(status=401, text="bad secret")

        async def _mock_gateway(req: web.Request) -> web.Response:
            if req.headers.get("Authorization") != "QQBot tok_v2_abc":
                return web.Response(status=401)
            port = req.app["port"]
            return web.json_response({"url": f"ws://127.0.0.1:{port}/ws"})

        async def _mock_ws(req: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse()
            await ws.prepare(req)
            await ws.send_str(json.dumps({"op": 10, "d": {"heartbeat_interval": 30000}}))
            ident = json.loads(await ws.receive_str())
            assert ident["op"] == 2 and ident["d"]["token"] == "QQBot tok_v2_abc"
            await ws.send_str(json.dumps({
                "op": 0, "s": 1, "t": "READY",
                "d": {"session_id": "sess-1", "user": {"id": "bot-100", "username": "星璃官方Bot"}},
            }))
            await ws.send_str(json.dumps({
                "op": 0, "s": 2, "t": "C2C_MESSAGE_CREATE",
                "d": {"id": "msg_c2c_1", "content": "你好呀", "author": {"user_openid": "u_open_1"}},
            }))
            await ws.send_str(json.dumps({
                "op": 0, "s": 3, "t": "GROUP_AT_MESSAGE_CREATE",
                "d": {"id": "msg_grp_1", "group_openid": "g_open_1", "content": "<@!bot-100> 报时", "author": {"member_openid": "m_1"}},
            }))
            await ws.receive()  # 等待客户端关闭或心跳
            return ws

        async def _mock_send_c2c(req: web.Request) -> web.Response:
            sent_api_calls.append((f"c2c:{req.match_info['openid']}", await req.json()))
            return web.json_response({"id": "out_1"})

        async def _mock_send_group(req: web.Request) -> web.Response:
            sent_api_calls.append((f"group:{req.match_info['group_openid']}", await req.json()))
            return web.json_response({"id": "out_2"})

        port_key = web.AppKey("port", int)
        app = web.Application()
        app.router.add_post("/app/getAppAccessToken", _mock_token)
        app.router.add_get("/gateway", lambda req: web.json_response({"url": f"ws://127.0.0.1:{req.app[port_key]}/ws"}) if req.headers.get("Authorization") == "QQBot tok_v2_abc" else web.Response(status=401))
        app.router.add_get("/ws", _mock_ws)
        app.router.add_post("/v2/users/{openid}/messages", _mock_send_c2c)
        app.router.add_post("/v2/groups/{group_openid}/messages", _mock_send_group)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        app[port_key] = port

        async def _on_msg(msg: UnifiedMessage, reply_fn) -> None:
            received_messages.append(msg)
            await reply_fn(OutboundMessage(text=f"收到:{msg.text}"))

        adapter = QQOfficialBotAdapter(
            {
                "enabled": True,
                "mode": "websocket",
                "app_id": "bot-100",
                "client_secret": "sec-xyz",
                "api_base": f"http://127.0.0.1:{port}",
                "token_url": f"http://127.0.0.1:{port}/app/getAppAccessToken",
            },
            _on_msg,
        )
        try:
            # 校验凭证测试接口
            cred_res = await adapter.test_credentials()
            self.assertTrue(cred_res["ok"])
            self.assertIn("/ws", cred_res["gateway_url"])

            # 启动 WS 长连接收发消息
            adapter.start()
            for _ in range(40):
                if len(sent_api_calls) >= 2:
                    break
                await asyncio.sleep(0.05)

            self.assertEqual(len(received_messages), 2)
            msgs_by_type = {m.chat_type: m for m in received_messages}
            self.assertEqual(msgs_by_type["private"].text, "你好呀")
            self.assertEqual(msgs_by_type["group"].text, "报时")
            calls_by_target = dict(sent_api_calls)
            self.assertEqual(calls_by_target["c2c:u_open_1"]["msg_id"], "msg_c2c_1")
            self.assertEqual(calls_by_target["group:g_open_1"]["msg_id"], "msg_grp_1")
        finally:
            await adapter.stop()
            await runner.cleanup()

    async def test_qq_and_wechat_qr_and_password_login_flows(self) -> None:
        # Mock QQ NapCat WebUI + WeChat Gewechat API
        qq_poll_count = 0
        wx_callbacks: list[dict] = []

        async def _qq_auth(req: web.Request) -> web.Response:
            return web.json_response({"code": 0, "data": {"Credential": "jwt_qq_1"}})

        async def _qq_qr(req: web.Request) -> web.Response:
            return web.json_response({"code": 0, "data": {"qrcode": "https://qq.example/qr", "qrImgBase64": "QUJD"}})

        async def _qq_status(req: web.Request) -> web.Response:
            nonlocal qq_poll_count
            qq_poll_count += 1
            if qq_poll_count == 1:
                return web.json_response({"code": 0, "data": {"isLogin": False}})
            return web.json_response({"code": 0, "data": {"isLogin": True, "uin": "12345678", "nickName": "星璃测试QQ"}})

        async def _qq_pwd(req: web.Request) -> web.Response:
            body = await req.json()
            if body.get("password") == "pw123":
                return web.json_response({"code": 0, "message": "ok"})
            return web.json_response({"code": -1, "message": "bad password"})

        async def _wx_qr(req: web.Request) -> web.Response:
            return web.json_response({
                "ret": 200,
                "data": {"appId": "wx_app_99", "uuid": "uuid_888", "qrImgBase64": "data:image/png;base64,WFla"},
            })

        async def _wx_check(req: web.Request) -> web.Response:
            return web.json_response({
                "ret": 200,
                "data": {"status": 2, "loginInfo": {"wxid": "wxid_master_1", "nickName": "微信主人"}},
            })

        async def _wx_set_cb(req: web.Request) -> web.Response:
            data = await req.json()
            async with ClientSession() as session:
                async with session.post(data["callbackUrl"], json={"testMsg": "probe"}) as response:
                    if response.status != 200:
                        return web.json_response({"ret": 500})
            wx_callbacks.append(data)
            wx_callback_registered.set()
            return web.json_response({"ret": 200})

        async def _wx_online(req: web.Request) -> web.Response:
            return web.json_response({"ret": 200, "data": True})

        mock_app = web.Application()
        mock_app.router.add_post("/api/auth/login", _qq_auth)
        mock_app.router.add_post("/api/QQLogin/GetQQLoginQrcode", _qq_qr)
        mock_app.router.add_get("/api/QQLogin/CheckLoginStatus", _qq_status)
        mock_app.router.add_post("/api/QQLogin/LoginByPassword", _qq_pwd)
        mock_app.router.add_post("/login/getLoginQrCode", _wx_qr)
        mock_app.router.add_post("/login/checkLogin", _wx_check)
        mock_app.router.add_post("/tools/setCallback", _wx_set_cb)
        mock_app.router.add_post("/login/checkOnline", _wx_online)
        runner = web.AppRunner(mock_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        wx_callback_registered = asyncio.Event()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            callback_port = sock.getsockname()[1]

        with tempfile.TemporaryDirectory() as tmp:
            rt = GeminiGirlRuntime(data_dir=tmp)
            try:
                # 配置 QQ 与微信指向 mock 协议端（禁用外网连接，仅测试登录流程与脱敏）
                await rt.dispatch_action("manage_channels", {
                    "op": "update_channel",
                    "channel": "qq",
                    "config": {
                        "enabled": False,
                        "webui_url": f"http://127.0.0.1:{port}",
                        "webui_token": "qq_secret_token_999",
                        "ws_url": f"ws://127.0.0.1:{port}/nonexistent",
                    },
                })
                await rt.dispatch_action("manage_channels", {
                    "op": "update_channel",
                    "channel": "wechat",
                    "config": {
                        "enabled": False,
                        "mode": "gewechat",
                        "gewechat_base_url": f"http://127.0.0.1:{port}",
                        "gewechat_token": "gewe_tok_888",
                        "webhook_port": callback_port,
                    },
                })
                await rt.dispatch_action("manage_channels", {
                    "op": "update_channel",
                    "channel": "qq_official",
                    "config": {"enabled": False, "app_id": "app1", "client_secret": "very_secret_key_123"},
                })

                # 1. 验证脱敏导出不泄露 client_secret / webui_token
                st_res = await rt.dispatch_action("manage_channels", {"op": "status"})
                self.assertIn("****", st_res["config"]["qq_official"]["client_secret"])
                self.assertIn("****", st_res["config"]["qq"]["webui_token"])

                # 2. QQ 扫码登录获取二维码 -> 轮询 -> 成功
                qq_qr = await rt.dispatch_action("manage_channels", {"op": "channel_login_start", "channel": "qq"})
                self.assertTrue(qq_qr["ok"])
                self.assertEqual(qq_qr["qr_base64"], "QUJD")
                poll1 = await rt.dispatch_action("manage_channels", {"op": "channel_login_poll", "channel": "qq"})
                self.assertFalse(poll1["logged_in"])
                poll2 = await rt.dispatch_action("manage_channels", {"op": "channel_login_poll", "channel": "qq"})
                self.assertTrue(poll2["logged_in"])
                self.assertEqual(poll2["account"], "12345678")

                # 3. QQ 账密登录
                pwd_res = await rt.dispatch_action("manage_channels", {
                    "op": "channel_login_password",
                    "channel": "qq",
                    "account": "12345678",
                    "password": "pw123",
                })
                self.assertTrue(pwd_res["ok"])

                # 4. 微信扫码登录获取二维码 -> 持久化 appId -> 轮询成功并自动注册回调
                wx_qr = await rt.dispatch_action("manage_channels", {"op": "channel_login_start", "channel": "wechat"})
                self.assertTrue(wx_qr["ok"])
                self.assertEqual(wx_qr["app_id"], "wx_app_99")
                self.assertEqual(wx_qr["qr_base64"], "WFla")
                wx_poll = await rt.dispatch_action("manage_channels", {
                    "op": "channel_login_poll",
                    "channel": "wechat",
                    "uuid": wx_qr["uuid"],
                })
                self.assertTrue(wx_poll["logged_in"])
                self.assertEqual(wx_poll["account"], "wxid_master_1")
                await asyncio.wait_for(wx_callback_registered.wait(), timeout=3)
                self.assertIn("callback_token=", wx_callbacks[0]["callbackUrl"])
            finally:
                await rt.stop_all()
                await runner.cleanup()
