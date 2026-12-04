"""端到端单元测试：MCP stdio JSON-RPC 2.0 真实子进程协议握手、UI 资源读取与全套聊天指令。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from gemini_girl.app import GeminiGirlRuntime
from gemini_girl.core.models import ModelReply, UnifiedMessage
from unittest.mock import AsyncMock


class TestMCPAndCommands(unittest.IsolatedAsyncioTestCase):
    """验证 MCP Server 子进程接口与全平台聊天指令路由器。"""

    def test_mcp_stdio_subprocess_handshake_and_tools(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://gemini-girl/studio.html"}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "open_companion_studio", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                    "name": "companion_manage_memory",
                    "arguments": {"op": "add", "content": "主人喜欢喝乌龙茶", "memory_type": "pinned"},
                }},
            ]
            stdin_payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n"
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", "-m", "gemini_girl.mcp_server", "--data-dir", tmp],
                input=stdin_payload,
                text=True,
                capture_output=True,
                cwd=str(project_root),
                encoding="utf-8",
                timeout=30,
                check=True,
            )
            lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
            self.assertEqual(len(lines), 5)  # notification 无返回
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "gemini-girl")
            self.assertEqual(lines[0]["result"]["serverInfo"]["version"], "0.1.5.5")
            tool_names = {t["name"] for t in lines[1]["result"]["tools"]}
            self.assertIn("open_companion_studio", tool_names)
            studio_html = lines[2]["result"]["contents"][0]["text"]
            self.assertIn("<title>GeminiGirl</title>", studio_html)
            self.assertIn("聊天机器人连接", studio_html)
            self.assertTrue(lines[4]["result"]["structuredContent"]["ok"])

    def test_mcp_stdio_works_without_pythonutf8(self) -> None:
        """验证即使在 PYTHONUTF8=0（Windows 默认 GBK 环境）下，MCP Server 仍能正常输出包含 emoji 的响应。"""
        project_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
                {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "ui://gemini-girl/studio.html"}},
            ]
            stdin_payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n").encode("utf-8")
            env = os.environ.copy()
            env["PYTHONUTF8"] = "0"
            env.pop("PYTHONIOENCODING", None)
            proc = subprocess.run(
                [sys.executable, str(project_root / "gemini_girl" / "mcp_server.py"), f"--data-dir={tmp}"],
                input=stdin_payload,
                capture_output=True,
                cwd=str(project_root),
                env=env,
                timeout=30,
                check=True,
            )
            lines = [json.loads(line) for line in proc.stdout.decode("utf-8").strip().splitlines() if line.strip()]
            self.assertEqual(len(lines), 4)
            self.assertIn("<title>GeminiGirl</title>", lines[3]["result"]["contents"][0]["text"])

    async def test_chat_commands_bind_model_effort_mem_and_proactive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = GeminiGirlRuntime(data_dir=tmp)
            try:
                bind_code = rt.config_mgr.get_section("master")["bind_code"]
                # 未绑定前执行管理指令应提示绑定
                msg_unauth = UnifiedMessage("e1", "qq", "bot", "10086", "private", "10086", "主人", "/model neon")
                res0 = await rt.command_router.try_handle(msg_unauth)
                self.assertIn("/bind", res0)

                # 执行绑定
                msg_bind = UnifiedMessage("e2", "qq", "bot", "10086", "private", "10086", "主人", f"/bind {bind_code}")
                res1 = await rt.command_router.try_handle(msg_bind)
                self.assertIn("绑定成功", res1)

                # 切换模型与思考等级
                res2 = await rt.command_router.try_handle(
                    UnifiedMessage("e3", "qq", "bot", "10086", "private", "10086", "主人", "/model neon")
                )
                self.assertIn("gemini-4-neon", res2)
                res3 = await rt.command_router.try_handle(
                    UnifiedMessage("e4", "qq", "bot", "10086", "private", "10086", "主人", "/effort high")
                )
                self.assertIn("high", res3)

                # 记忆增查与主动关闭
                res4 = await rt.command_router.try_handle(
                    UnifiedMessage("e5", "qq", "bot", "10086", "private", "10086", "主人", "/mem add 周末去看电影")
                )
                self.assertIn("已记住", res4)
                res5 = await rt.command_router.try_handle(
                    UnifiedMessage("e6", "qq", "bot", "10086", "private", "10086", "主人", "/proactive off")
                )
                self.assertIn("已关闭主动聊天", res5)

                # 未连接本地 Antigravity 时，simulate_chat 返回结构化 ok=False 而不崩溃抛异常
                with patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": "", "GEMINI_API_KEY": ""}):
                    sim_err = await rt.dispatch_action("simulate_chat", {"text": "你好"})
                self.assertFalse(sim_err["ok"])
                self.assertEqual(sim_err["error_code"], "antigravity_not_connected")
                self.assertTrue(len(sim_err["hints"]) >= 1)

                # 验证静默通知开关可通过 set_model 切换并持久化
                st_res = await rt.dispatch_action("set_model", {"mute_chat_notifications": False})
                self.assertFalse(st_res["state"]["antigravity"]["mute_chat_notifications"])
                st_res2 = await rt.dispatch_action("set_model", {"mute_chat_notifications": True})
                self.assertTrue(st_res2["state"]["antigravity"]["mute_chat_notifications"])

                # 验证 Skill 生成、编辑与重置流程
                mock_reply = ModelReply(
                    text='```json\n{"name": "sleep-helper", "description": "温柔哄睡", "always_on": false, "triggers": ["睡不着", "失眠"], "body": "# 哄睡\\n轻声安抚。"}\n```',
                    model_used="gemini-4-carbon",
                    provider_used="antigravity",
                )
                with patch.object(rt.gateway, "generate", new=AsyncMock(return_value=mock_reply)):
                    gen_res = await rt.dispatch_action("manage_skills", {
                        "op": "generate",
                        "prompt": "生成一个温柔哄睡的技能",
                        "save": True,
                    })
                self.assertTrue(gen_res["ok"])
                self.assertEqual(gen_res["skill"]["name"], "sleep-helper")
                got = await rt.dispatch_action("manage_skills", {"op": "get", "name": "sleep-helper"})
                self.assertTrue(got["ok"])
                self.assertIn("轻声安抚", got["skill"]["body"])

                # 验证本地 Skill 导入与本地目录挂载
                local_dir = Path(tmp) / "ext_skills"
                (local_dir / "study-buddy").mkdir(parents=True, exist_ok=True)
                (local_dir / "study-buddy" / "SKILL.md").write_text(
                    "---\nname: study-buddy\ndescription: 自习陪伴\ntriggers: [自习]\n---\n\n安静陪主人自习。\n",
                    encoding="utf-8",
                )
                mount_res = await rt.dispatch_action("manage_skills", {"op": "add_local_dir", "path": str(local_dir)})
                self.assertTrue(mount_res["ok"])
                self.assertTrue(any(s["name"] == "study-buddy" and s["source_kind"] == "local_dir" for s in mount_res["skills"]))
                imp_res = await rt.dispatch_action("manage_skills", {
                    "op": "import_files",
                    "files": [{"filename": "morning.md", "relative_path": "morning.md", "content": "---\ndescription: 早安问候\n---\n早安呀！"}],
                })
                self.assertEqual(imp_res["count"], 1)
                self.assertEqual(imp_res["imported"][0]["name"], "morning")
            finally:
                await rt.stop_all()
