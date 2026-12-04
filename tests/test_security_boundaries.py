"""Regression tests for the daemon, webhook and conversation trust boundaries."""

import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from yarl import URL

from gemini_girl.adapters.qq_official import QQOfficialBotAdapter, derive_qq_webhook_seed
from gemini_girl.adapters.wechat import WeChatAdapter
from gemini_girl.app import GeminiGirlRuntime
from gemini_girl.core.config import AppConfigManager
from gemini_girl.core.database import SCHEMA_SQL
from gemini_girl.core.models import UnifiedMessage
from gemini_girl.main import create_web_app
from gemini_girl.mcp_server import MCPStdioServer


class TestSecurityBoundaries(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rt = GeminiGirlRuntime(data_dir=self.root)
        self.addAsyncCleanup(self.rt.stop_all)

    async def test_admin_requires_persistent_token_and_has_no_webhooks(self) -> None:
        app = create_web_app(self.rt)
        config = AppConfigManager(data_dir=self.root)
        token = config.get_section("web_ui")["admin_token"]
        self.assertEqual(config.ensure_web_admin_token(), token)
        self.assertGreaterEqual(len(token), 32)
        async with TestClient(TestServer(app)) as client:
            data = {"action": "dashboard_state"}
            self.assertEqual((await client.post("/api/rpc", json=data)).status, 401)
            self.assertEqual((await client.post("/api/rpc", json=data, headers={"Authorization": "Bearer incorrect"})).status, 401)
            headers = {"Authorization": f"Bearer {token}"}
            self.assertEqual((await client.post("/api/rpc", data="{}", headers=headers)).status, 415)
            res = await client.post("/api/rpc", json=data, headers=headers)
            self.assertEqual(res.status, 200)
            self.assertNotIn(token, await res.text())
            self.assertEqual((await client.post("/webhook/qq_official", json={})).status, 404)
            self.assertEqual((await client.post("/webhook/wechat/wecom", data="<xml />")).status, 404)

    async def test_provider_and_channel_secrets_are_redacted(self) -> None:
        rt = self.rt
        chat_key, image_key = "unmasked-chat-api-key", "unmasked-image-api-key"
        server = MCPStdioServer(rt)

        async def call(name, arguments):
            response = await server.handle_request({"id": 1, "method": "tools/call", "params": {
                "name": name, "arguments": arguments,
            }})
            self.assertIn("structuredContent", response["result"])
            return response["result"]

        for op, provider_id, key in (("upsert", "chat", chat_key), ("upsert_image", "image", image_key)):
            result = await call("companion_manage_api", {"op": op, "provider": {
                "id": provider_id, "base_url": "https://example.test", "api_key": key,
            }})
            self.assertEqual(result["structuredContent"]["provider"]["api_key"], "******")
            self.assertNotIn(key, json.dumps(result))
        result = await call("companion_manage_api", {"op": "list"})
        self.assertNotIn(chat_key, json.dumps(result))
        self.assertNotIn(image_key, json.dumps(result))
        self.assertEqual(rt.model_registry.get_provider("chat").api_key, chat_key)
        self.assertEqual(rt.model_registry.get_image_provider("image").api_key, image_key)

        wechat = {key: f"test-{key}-value" for key in (
            "gewechat_token", "wecom_secret", "wecom_token", "wecom_encoding_aes_key", "callback_token",
        )}
        feishu = {key: f"test-{key}-value" for key in ("verification_token", "encrypt_key")}
        rt.config_mgr.update_section("channels", {"wechat": wechat, "feishu": feishu})
        result = await call("companion_manage_channels", {"op": "status"})
        for value in [*wechat.values(), *feishu.values(), rt.config_mgr.get_section("master")["bind_code"]]:
            self.assertNotIn(value, json.dumps(result))

    async def test_skill_deletion_requires_contained_registered_directory(self) -> None:
        mgr = self.rt.skill_mgr
        mgr.create_or_update_custom_skill(name="registered", body="Test body")
        with patch("gemini_girl.plugins.persona.skill_loader.shutil.rmtree") as remove:
            for name in ("", ".", "../outside", "nested/skill", str(self.root), "missing"):
                self.assertFalse(mgr.delete_custom_skill(name))
                self.assertFalse(mgr.reset_preset_skill(name))
            remove.assert_not_called()
            remove.side_effect = PermissionError("test")
            with self.assertRaises(PermissionError):
                mgr.delete_custom_skill("registered")
        self.assertTrue((mgr.custom_dir / "registered" / "SKILL.md").is_file())

    async def test_private_commands_do_not_bind_or_disclose_in_group(self) -> None:
        rt = self.rt
        code = rt.config_mgr.get_section("master")["bind_code"]

        def msg(text, chat_type):
            return UnifiedMessage("id", "qq", "bot", "test-chat", chat_type, "user", "User", text)

        group_bind = msg(f"/bind {code}", "group")
        await rt.command_router.try_handle(group_bind)
        self.assertFalse(rt.command_router.resolve_subject(group_bind)[1])
        await rt.command_router.try_handle(msg(f"/bind {code}", "private"))
        self.assertTrue(rt.command_router.resolve_subject(group_bind)[1])
        await rt.command_router.try_handle(msg("/mem add private-note", "private"))
        self.assertIn("private-note", await rt.command_router.try_handle(msg("/mem list", "private")))
        self.assertNotIn("private-note", await rt.command_router.try_handle(msg("/mem list", "group")))

    async def test_history_isolation_and_legacy_migration(self) -> None:
        legacy_dir = self.root / "legacy"
        legacy_dir.mkdir()
        with sqlite3.connect(legacy_dir / "companion.db") as conn:
            conn.executescript(SCHEMA_SQL.replace("    account_id TEXT,\n", "", 1))
            conn.execute(
                "INSERT INTO messages(subject_id, platform, chat_id, role, content, created_at) "
                "VALUES ('master', 'qq', '42', 'user', 'legacy', '2026-01-01')"
            )
        conn.close()
        rt = GeminiGirlRuntime(data_dir=legacy_dir)
        self.addAsyncCleanup(rt.stop_all)

        def msg(account, kind):
            return UnifiedMessage("id", "qq", account, "42", kind, "user", "User", "hello")

        for account, kind in (("first", "private"), ("first", "group"), ("second", "private")):
            rt.pipeline._save_message(msg(account, kind), subject_id="master", role="user", content=f"{account}:{kind}")
        for account, kind in (("first", "private"), ("first", "group"), ("second", "private")):
            self.assertEqual(rt.pipeline._load_recent_history(msg(account, kind)), [
                {"role": "user", "content": f"{account}:{kind}"},
            ])
        self.assertIsNone(rt.db.fetch_one("SELECT account_id FROM messages WHERE content = 'legacy'")["account_id"])

    async def test_qq_only_dispatches_a_valid_signed_event(self) -> None:
        secret = "qq-test-secret"
        adapter = QQOfficialBotAdapter({"enabled": True, "mode": "webhook", "client_secret": secret}, AsyncMock())
        adapter._handle_dispatch_event = AsyncMock()
        app = web.Application()
        app.router.add_post("/qq", adapter.handle_webhook_request)
        key = Ed25519PrivateKey.from_private_bytes(derive_qq_webhook_seed(secret))
        raw = b'{"op":0, "t":"C2C_MESSAGE_CREATE", "d":{"id":"example"}}'

        def headers(stamp):
            return {"X-Signature-Timestamp": stamp, "X-Signature-Ed25519": key.sign(stamp.encode() + raw).hex()}

        async with TestClient(TestServer(app)) as client:
            stamp = str(int(time.time()))
            signed = headers(stamp)
            self.assertEqual((await client.post("/qq", data=raw)).status, 403)
            self.assertEqual((await client.post("/qq", data=raw + b" ", headers=signed)).status, 403)
            self.assertEqual((await client.post("/qq", data=raw, headers=headers("1"))).status, 403)
            adapter._handle_dispatch_event.assert_not_called()
            self.assertEqual((await client.post("/qq", data=raw, headers=signed)).status, 200)
            adapter._handle_dispatch_event.assert_awaited_once_with("C2C_MESSAGE_CREATE", {"id": "example"})
            challenge = {"op": 13, "d": {"event_ts": stamp, "plain_token": "TestChallenge"}}
            res = await client.post("/qq", json=challenge)
            self.assertEqual(res.status, 200)
            key.public_key().verify(bytes.fromhex((await res.json())["signature"]), (stamp + "TestChallenge").encode())
            adapter.config["enabled"] = False
            self.assertEqual((await client.post("/qq", data=raw, headers=signed)).status, 404)

    async def test_wechat_requires_gateway_token_or_verified_wecom_envelope(self) -> None:
        key = bytes(range(32))
        config = {"enabled": True, "gewechat_token": "gateway-token", "wecom_token": "verify-token",
                  "wecom_encoding_aes_key": base64.b64encode(key).decode().rstrip("="), "wecom_corp_id": "corp"}
        on_message = AsyncMock()
        adapter = WeChatAdapter(config, on_message)
        app = web.Application()
        app.router.add_post("/webhook/wechat/gewechat", adapter.handle_gewechat_request)
        app.router.add_post("/wecom", adapter.handle_wecom_request)
        app.router.add_get("/wecom", adapter.handle_wecom_request)

        def wecom_payload(plain, receiver=b"corp"):
            raw = b"0123456789abcdef" + len(plain).to_bytes(4, "big") + plain + receiver
            pad = 32 - len(raw) % 32
            encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
            encrypted = base64.b64encode(encryptor.update(raw + bytes([pad]) * pad) + encryptor.finalize()).decode()
            stamp, nonce = str(int(time.time())), "example-nonce"
            signature = hashlib.sha1("".join(sorted([config["wecom_token"], stamp, nonce, encrypted])).encode()).hexdigest()
            return encrypted, {"msg_signature": signature, "timestamp": stamp, "nonce": nonce}

        async with TestClient(TestServer(app)) as client:
            url = URL(adapter._effective_callback_url())
            payload = {"data": {"fromUser": "friend", "content": "Hello"}}
            self.assertEqual((await client.post(url.path, json=payload)).status, 403)
            self.assertEqual((await client.post(url.path_qs, json=payload)).status, 200)
            on_message.assert_awaited_once()
            on_message.reset_mock()

            config["mode"] = "wecom"
            plain = b"<xml><FromUserName>friend</FromUserName><MsgType>text</MsgType><Content>Hello</Content></xml>"
            self.assertEqual((await client.post("/wecom", data=plain)).status, 403)
            encrypted, params = wecom_payload(plain, receiver=b"other-corp")
            self.assertEqual((await client.post("/wecom", params=params, data=f"<xml><Encrypt>{encrypted}</Encrypt></xml>")).status, 403)
            on_message.assert_not_called()
            encrypted, params = wecom_payload(plain)
            self.assertEqual((await client.post("/wecom", params=params, data=f"<xml><Encrypt>{encrypted}</Encrypt></xml>")).status, 200)
            self.assertEqual(on_message.await_args.args[0].text, "Hello")
            encrypted, params = wecom_payload(b"Echo message")
            response = await client.get("/wecom", params={**params, "echostr": encrypted})
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.text(), "Echo message")
