"""Exercise the shared log buffer and both authenticated UI transports."""

import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from gemini_girl.app import GeminiGirlRuntime
from gemini_girl.core.runtime_logs import RuntimeLogs
from gemini_girl.main import create_web_app
from gemini_girl.mcp_server import MCPStdioServer


class TestRuntimeLogs(unittest.IsolatedAsyncioTestCase):
    def test_bounded_buffer_cursor_and_handler_cleanup(self):
        logger = logging.getLogger("gemini_girl.log_test")
        initial = logging.getLogger("gemini_girl").level
        logs = RuntimeLogs(dict, capacity=2)
        try:
            logger.debug("first")
            initial_batch = logs.snapshot()
            logger.debug("second")
            delta = logs.snapshot(stream_id=logs.stream_id, after=initial_batch["cursor"])
            self.assertFalse(delta["reset"])
            self.assertEqual([entry["message"] for entry in delta["entries"]], ["second"])
            logger.debug("third")
            rolled = logs.snapshot(stream_id=logs.stream_id)
            self.assertTrue(rolled["reset"])
            self.assertEqual([entry["message"] for entry in rolled["entries"]], ["second", "third"])
            self.assertTrue(logs.snapshot(stream_id="previous-process", after=rolled["cursor"])["reset"])
        finally:
            logs.close()
        self.assertNotIn(logs, logging.getLogger("gemini_girl").handlers)
        self.assertEqual(logging.getLogger("gemini_girl").level, initial)

    async def test_authenticated_message_diagnostics_and_export(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        rt = GeminiGirlRuntime(data_dir=tmp.name)
        self.addAsyncCleanup(rt.stop_all)
        secret = "config-private-key"
        rt.config_mgr.update_section("antigravity", {"gemini_api_key": secret})
        app = create_web_app(rt)
        token = rt.config_mgr.get_section("web_ui")["admin_token"]
        headers = {"Authorization": f"Bearer {token}"}
        params = {"action": "runtime_logs"}
        async with TestClient(TestServer(app)) as client:
            for args in ({}, {"op": "export"}):
                res = await client.post("/api/rpc", json={**params, "params": args})
                self.assertEqual(res.status, 401)
            html = await (await client.get("/")).text()
            self.assertIn('id="tab-logs"', html)
            self.assertIn('id="log-clear"', html)
            with patch.object(rt.gateway, "generate", new=AsyncMock(side_effect=RuntimeError(
                f"provider error: {secret} https://demo.invalid/api?private=value Authorization: Bearer {token}"
            ))):
                await client.post("/api/rpc", headers=headers, json={
                    "action": "simulate_chat", "params": {"text": "private chat body"},
                })
            snapshot = (await (await client.post("/api/rpc", json=params, headers=headers)).json())["data"]
            self.assertTrue(any("web/private" in row["message"] and row["level"] == "INFO" for row in snapshot["entries"]))
            self.assertTrue(any("provider error" in row["message"] and row["level"] == "ERROR" for row in snapshot["entries"]))

            logging.getLogger("gemini_girl.log_test").error("added after the screen snapshot")
            mcp = MCPStdioServer(rt)
            result = await mcp.handle_request({"id": 1, "method": "tools/call", "params": {
                "name": "companion_runtime_logs", "arguments": {
                    "op": "export", "level": "ERROR", "stream_id": snapshot["stream_id"],
                    "first": snapshot["oldest"], "last": snapshot["cursor"],
                },
            }})
            exported = Path(result["result"]["structuredContent"]["path"])
            self.assertEqual(exported.parent, Path(tmp.name).resolve() / "log")
            text = exported.read_text(encoding="utf-8-sig")
            self.assertIn("provider error", text)
            self.assertNotIn("added after", text)
            self.assertNotIn("web/private", text)
            for sensitive in (secret, token, "private=value", "private chat body"):
                self.assertNotIn(sensitive, text)
                self.assertNotIn(sensitive, str(snapshot))
