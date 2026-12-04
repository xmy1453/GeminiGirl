"""单元测试：B 站账号扫码/Cookie 登录、自主刷 B 站模块开关控制与主人互动。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiohttp import web

from gemini_girl.app import GeminiGirlRuntime
from gemini_girl.core.models import ModelReply
from gemini_girl.mcp_server import MCPStdioServer
from gemini_girl.plugins.bilibili_browse.auth import BilibiliAuthManager, parse_cookie_string
from gemini_girl.plugins.bilibili_browse.client import BiliVideoItem
from gemini_girl.plugins.bilibili_browse.qr_svg import render_qr_data_url


class TestBilibiliBrowse(unittest.IsolatedAsyncioTestCase):
    """验证 GeminiGirl 自主刷 B 站模块登录、开关与互动流程。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.rt = GeminiGirlRuntime(
            data_dir=self.tmp.name,
            project_root=Path(__file__).resolve().parents[1],
        )

    async def asyncTearDown(self) -> None:
        await self.rt.stop_all()
        self.tmp.cleanup()

    def test_qr_data_url_and_cookie_parser(self) -> None:
        data_url = render_qr_data_url("https://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key=abc123")
        self.assertTrue(
            data_url.startswith("data:image/svg+xml;base64,")
            or data_url.startswith("data:image/png;base64,")
        )
        studio_html = (Path(__file__).resolve().parents[1] / "web_ui" / "studio.html").read_text(encoding="utf-8")
        self.assertIn('manage_bilibili_browse: "companion_manage_bilibili"', studio_html)
        self.assertIn('id="mem-subnav"', studio_html)
        self.assertIn('data-mem-tab="bilibili_browse"', studio_html)
        self.assertIn('data-mem-tab="proactive"', studio_html)
        parsed = parse_cookie_string("buvid3=B123; SESSDATA=secret_sess_val; bili_jct=csrf_tok_999")
        self.assertEqual(parsed["sessdata"], "secret_sess_val")
        self.assertEqual(parsed["bili_jct"], "csrf_tok_999")
        self.assertEqual(parsed["buvid3"], "B123")

    async def test_qr_login_cookie_login_and_logout_with_mock_server(self) -> None:
        async def _qr_gen(req: web.Request) -> web.Response:
            return web.json_response({
                "code": 0,
                "data": {
                    "url": "https://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key=qk_test_1",
                    "qrcode_key": "qk_test_1",
                },
            })

        poll_step = {"n": 0}

        async def _qr_poll(req: web.Request) -> web.Response:
            poll_step["n"] += 1
            if poll_step["n"] == 1:
                return web.json_response({"code": 0, "data": {"code": 86101, "message": "未扫码"}})
            resp = web.json_response({"code": 0, "data": {"code": 0, "url": ""}})
            resp.headers.add("Set-Cookie", "SESSDATA=sess_abc123456; Path=/; HttpOnly")
            resp.headers.add("Set-Cookie", "bili_jct=jct_xyz789; Path=/")
            return resp

        async def _nav(req: web.Request) -> web.Response:
            cookie = req.headers.get("Cookie", "")
            if "SESSDATA=sess_abc123456" not in cookie and "SESSDATA=manual_sess_12345" not in cookie:
                return web.json_response({"code": 0, "data": {"isLogin": False}})
            return web.json_response({
                "code": 0,
                "data": {"isLogin": True, "mid": 998877, "uname": "星璃的B站号"},
            })

        mock_app = web.Application()
        mock_app.router.add_get("/x/passport-login/web/qrcode/generate", _qr_gen)
        mock_app.router.add_get("/x/passport-login/web/qrcode/poll", _qr_poll)
        mock_app.router.add_get("/x/web-interface/nav", _nav)

        runner = web.AppRunner(mock_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        try:
            with (
                patch("gemini_girl.plugins.bilibili_browse.auth.PASSPORT_BASE", base),
                patch("gemini_girl.plugins.bilibili_browse.auth.NAV_URL", f"{base}/x/web-interface/nav"),
            ):
                start_res = await self.rt.dispatch_action("manage_bilibili_browse", {"op": "qr_start"})
                self.assertTrue(start_res["ok"])
                self.assertTrue(start_res["qr_image"].startswith("data:image/"))
                sid = start_res["session_id"]

                p1 = await self.rt.dispatch_action("manage_bilibili_browse", {"op": "qr_poll", "session_id": sid})
                self.assertEqual(p1["status"], "waiting")
                self.assertFalse(p1["logged_in"])

                p2 = await self.rt.dispatch_action("manage_bilibili_browse", {"op": "qr_poll", "session_id": sid})
                self.assertTrue(p2["logged_in"])
                self.assertEqual(p2["account"]["account_uid"], "998877")

                # 导出配置时 SESSDATA 与 bili_jct 必须脱敏
                masked = self.rt.config_mgr.export_masked()["bilibili_browse"]
                self.assertNotEqual(masked["sessdata"], "sess_abc123456")
                self.assertIn("****", masked["sessdata"])
                self.assertIn("****", masked["bili_jct"])

                # 退出登录
                out_res = await self.rt.dispatch_action("manage_bilibili_browse", {"op": "logout"})
                self.assertTrue(out_res["ok"])
                self.assertFalse(self.rt.bilibili_browse_service.auth_mgr.get_account_status()["logged_in"])

                # 手动 Cookie 登录
                ck_res = await self.rt.dispatch_action(
                    "manage_bilibili_browse",
                    {"op": "cookie_login", "cookie": "SESSDATA=manual_sess_12345; bili_jct=manual_jct_678"},
                )
                self.assertTrue(ck_res["ok"])
                self.assertTrue(self.rt.bilibili_browse_service.auth_mgr.get_account_status()["can_interact"])
        finally:
            await runner.cleanup()

    async def test_browse_toggle_and_master_interaction(self) -> None:
        # 1. 默认关闭时，非强制执行应跳过
        skip_res = await self.rt.bilibili_browse_service.run_once(force=False)
        self.assertTrue(skip_res["skipped"])

        # 2. 通过 MCP 工具打开开关并配置口味与主人投递目标
        mcp = MCPStdioServer(self.rt)
        toggle_resp = await mcp.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "companion_manage_bilibili",
                "arguments": {
                    "op": "update",
                    "config": {
                        "enabled": True,
                        "like_keywords": ["猫咪"],
                        "block_keywords": ["广告"],
                        "auto_like": True,
                        "auto_comment": True,
                        "share_to_master": True,
                        "save_memory": True,
                    },
                },
            },
        })
        assert toggle_resp is not None
        self.assertTrue(toggle_resp["result"]["structuredContent"]["enabled"])

        self.rt.config_mgr.update_section("master", {
            "default_proactive_channel": "qq",
            "default_proactive_chat_id": "123456",
        })
        self.rt.config_mgr.update_section("bilibili_browse", {
            "sessdata": "test_sess",
            "bili_jct": "test_jct",
            "account_uid": "1001",
            "account_name": "星璃",
        })

        # Mock B 站客户端、模型网关和消息投递
        svc = self.rt.bilibili_browse_service
        svc.client.search_videos = AsyncMock(return_value=[
            BiliVideoItem(bvid="BV1bad000", aid=1, title="这是一个广告视频", author="某商"),
            BiliVideoItem(bvid="BV1cat999", aid=999, title="小橘猫踩奶合集", author="猫猫观察站", desc="超治愈"),
        ])
        svc.client.fetch_feed_videos = AsyncMock(return_value=[])
        svc.client.fetch_video_detail = AsyncMock(return_value=BiliVideoItem(
            bvid="BV1cat999", aid=999, title="小橘猫踩奶合集", author="猫猫观察站",
            desc="超治愈", hot_comments=["太可爱了吧！"],
        ))
        svc.client.like_video = AsyncMock(return_value=(True, "ok"))
        svc.client.post_comment = AsyncMock(return_value=(True, "ok"))

        delivered_msgs: list[tuple[str, str, str]] = []

        async def _fake_deliver(ch: str, cid: str, txt: str) -> bool:
            delivered_msgs.append((ch, cid, txt))
            return True

        svc.deliver_fn = _fake_deliver
        svc.gateway.generate = AsyncMock(return_value=ModelReply(
            text=json.dumps({
                "selected_bvid": "BV1cat999",
                "thought": "小橘猫踩奶太软萌啦！",
                "should_like": True,
                "comment_text": "小橘猫好乖呀～",
                "share_message": "主人快来看这只踩奶的小橘猫！",
            }, ensure_ascii=False),
            model_used="gemini-3-flash",
            provider_used="antigravity",
        ))

        res = await svc.run_once(force=False)
        self.assertTrue(res["ok"])
        self.assertFalse(res["skipped"])
        self.assertEqual(res["bvid"], "BV1cat999")
        self.assertTrue(res["liked"])
        self.assertTrue(res["commented"])
        self.assertTrue(res["shared_to_master"])
        self.assertEqual(len(delivered_msgs), 1)
        self.assertIn("BV1cat999", delivered_msgs[0][2])

        # 验证已记录浏览日志（后续同一视频自动去重）和写入短期记忆
        logs = svc.list_recent_logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["bvid"], "BV1cat999")
        mems = self.rt.memory_store.search_memories(subject_id="master", role_id="default_xingli", query="小橘猫")
        self.assertTrue(len(mems) >= 1)
