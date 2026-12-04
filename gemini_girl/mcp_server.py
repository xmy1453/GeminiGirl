"""Antigravity MCP (Model Context Protocol) JSON-RPC 2.0 stdio Server。

严格遵守 MCP 与 Antigravity MCP Apps 规范：
1. 所有日志强制输出到 sys.stderr，严禁向 sys.stdout 写入非 JSON-RPC 内容；
2. 暴露 `ui://gemini-girl/studio.html` 交互面板资源（text/html;profile=mcp-app）；
3. 暴露 `open_companion_studio`（支持 aux_pane 与 global 侧边栏入口）及模型、API、记忆、人设、技能、主动聊天、通道管理等全套工具。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from pathlib import Path
import sys
from typing import Any

_PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

from gemini_girl.app import GeminiGirlRuntime


def _ensure_utf8_stdio() -> None:
    """强制标准输入输出与错误流使用 UTF-8 编码，避免 Windows 默认 GBK/cp936 导致 JSON-RPC 编码崩溃。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_ensure_utf8_stdio()

# 严格把所有日志输出至 stderr，保护 stdout 上的 JSON-RPC 通道
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s][%(name)s][%(levelname)s] %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("gemini_girl.mcp")

STUDIO_URI = "ui://gemini-girl/studio.html"


TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "open_companion_studio",
        "description": "打开 GeminiGirl 可视化面板，管理 QQ 官方机器人接入、模型与思考等级、第三方 API、记忆、人设与 Skill、主动聊天频率及 B 站直播陪伴。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": True},
        "_meta": {
            "ui": {"resourceUri": STUDIO_URI},
            "com.google.antigravity/ui": {
                "entrypoints": [
                    {"type": "aux_pane", "title": "GeminiGirl"},
                    {"type": "global", "title": "GeminiGirl"},
                ]
            },
        },
    },
    {
        "name": "companion_dashboard_state",
        "description": "获取 GeminiGirl 当前模型、思考等级、第三方 API、记忆统计、人设、主动频率与各平台连接状态。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "companion_runtime_logs",
        "description": "读取脱敏的本次运行日志，或导出到插件数据目录。",
        "inputSchema": {"type": "object", "properties": {
            "op": {"type": "string", "enum": ["list", "export"]},
            "stream_id": {"type": "string"}, "after": {"type": "integer", "minimum": 0},
            "first": {"type": "integer", "minimum": 1}, "last": {"type": "integer", "minimum": 1},
            "level": {"type": "string", "enum": ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]},
        }},
        "_meta": {"ui": {"visibility": ["app"]}},
    },
    {
        "name": "companion_set_model",
        "description": "切换主对话模型、五档思考等级（off/minimal/low/medium/high/max）及额度耗尽自动降级策略。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "model": {"type": "string", "description": "模型名或 供应商:模型（如 carbon / neon / deepseek:deepseek-chat）"},
                "thinking_level": {"type": "string", "enum": ["off", "minimal", "low", "medium", "high", "max"]},
                "vision": {"type": "object", "properties": {
                    "mode": {"type": "string", "enum": ["follow_chat", "dedicated"]},
                    "provider_id": {"type": "string"}, "model": {"type": "string"},
                }},
                "auto_fallback_on_quota": {"type": "boolean"},
                "mute_chat_notifications": {"type": "boolean", "description": "是否关闭机器人聊天时 Antigravity 右下角通知（仅控制本插件创建的会话）"},
            },
        },
    },
    {
        "name": "companion_manage_api",
        "description": "管理第三方对话/视觉/生图 API 供应商：列出、拉取可用模型列表、新增更新、删除、切换或测试连通性。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": [
                        "list", "fetch_models", "upsert", "delete", "use", "test",
                        "upsert_image", "delete_image", "use_image", "test_image", "update_image_cfg"
                    ],
                },
                "id": {"type": "string"},
                "protocol": {"type": "string"},
                "base_url": {"type": "string"},
                "api_key": {"type": "string"},
                "provider": {"type": "object"},
                "config": {"type": "object"},
            },
            "required": ["op"],
        },
    },
    {
        "name": "companion_manage_memory",
        "description": "管理陪伴机器人的长期记忆与置顶记忆：列出、中文检索、手动添加、编辑、置顶、遗忘归档或立即触发一次记忆提取。短期记忆会自动过期，重要/强调内容由提取器归入长期记忆。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["list", "search", "forgotten", "add", "update", "pin", "delete", "extract_now", "sync_recent", "clear_source"]},
                "id": {"type": "integer"},
                "content": {"type": "string"},
                "query": {"type": "string"},
                "memory_type": {"type": "string"},
                "retention": {"type": "string"},
                "source_kind": {"type": "string"},
                "exclude_short": {"type": "boolean"},
                "exclude_source_kinds": {"type": "array", "items": {"type": "string"}},
                "auto_sync": {"type": "boolean"},
                "domain": {"type": "string"},
                "pinned": {"type": "boolean"},
            },
            "required": ["op"],
        },
    },
    {
        "name": "companion_manage_persona",
        "description": "管理人设卡、不可变版本历史链（回滚/删除/清理重复版本）、SillyTavern 角色卡导入与主人关系档案。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": [
                        "list", "activate", "create", "update", "rollback",
                        "delete_version", "prune_versions", "import_card", "update_relationship"
                    ],
                },
                "id": {"type": "string"},
                "name": {"type": "string"},
                "system_prompt": {"type": "string"},
                "version_tag": {"type": "string"},
                "card": {"type": "object"},
                "relationship": {"type": "object"},
            },
            "required": ["op"],
        },
    },
    {
        "name": "companion_manage_skills",
        "description": "管理陪伴角色的 SKILL.md 技能包（含默认人设 default-persona）：列出全部技能、获取详情、开关挂载、新建或直接编辑、导入本地 SKILL.md/文件夹、挂载本地技能目录、恢复预设默认、删除自定义技能或通过 AI 生成草稿。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": [
                        "list", "get", "toggle", "upsert", "reset", "delete",
                        "generate", "import_files", "import_local_path", "add_local_dir", "remove_local_dir"
                    ],
                },
                "name": {"type": "string"},
                "description": {"type": "string"},
                "body": {"type": "string"},
                "triggers": {"type": "array", "items": {"type": "string"}},
                "always_on": {"type": "boolean"},
                "raw_markdown": {"type": "string"},
                "path": {"type": "string"},
                "files": {"type": "array", "items": {"type": "object"}},
                "prompt": {"type": "string"},
                "save": {"type": "boolean"},
                "enabled": {"type": "boolean"},
            },
            "required": ["op"],
        },
    },
    {
        "name": "companion_manage_proactive",
        "description": "管理主动聊天功能：开启/关闭、调整频率档位（off/low/balanced/high/custom）、设置免打扰时段、临时暂停或立即测试主动发送。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["status", "update", "pause", "test"]},
                "config": {"type": "object"},
                "minutes": {"type": "integer"},
            },
            "required": ["op"],
        },
    },
    {
        "name": "companion_manage_channels",
        "description": "管理 QQ 官方机器人 / QQ 个人号 / 微信 / Telegram / Discord / 飞书 接入配置、扫码/账密登录与 B 站直播间监听，或执行面板模拟试聊（simulate_chat）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": [
                        "status", "update_channel", "update_bilibili", "update_master", "simulate_chat",
                        "channel_test", "channel_login_start", "channel_login_poll", "channel_login_password", "channel_logout",
                    ],
                },
                "channel": {"type": "string"},
                "config": {"type": "object"},
                "account": {"type": "string"},
                "password": {"type": "string"},
                "uuid": {"type": "string"},
                "captcha": {"type": "string"},
                "text": {"type": "string"},
                "images_base64": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["op"],
        },
    },
    {
        "name": "companion_manage_bilibili",
        "description": "管理 GeminiGirl 自主刷 B 站模块：开启/关闭插件开关、查看账号登录态、发起扫码/Cookie 登录、调整口味与互动设置，或立即刷一次 B 站并与主人分享互动。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": ["status", "update", "qr_start", "qr_poll", "cookie_login", "logout", "browse_now"],
                },
                "config": {"type": "object"},
                "session_id": {"type": "string"},
                "cookie": {"type": "string"},
            },
            "required": ["op"],
        },
    },
]


class MCPStdioServer:
    """轻量纯 Python MCP JSON-RPC 2.0 Server。"""

    def __init__(self, runtime: GeminiGirlRuntime) -> None:
        self.rt = runtime

    async def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        """处理单条 JSON-RPC 请求并返回响应（通知类消息返回 None）。"""
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        # Notification 无需回复
        if req_id is None:
            return None

        try:
            if method == "initialize":
                return self._ok(req_id, {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {
                        "tools": {},
                        "resources": {},
                    },
                    "serverInfo": {"name": "gemini-girl", "version": "0.1.5.6"},
                })

            if method == "ping":
                return self._ok(req_id, {})

            if method == "tools/list":
                return self._ok(req_id, {"tools": TOOLS_SPEC})

            if method == "resources/list":
                return self._ok(req_id, {
                    "resources": [
                        {
                            "uri": STUDIO_URI,
                            "name": "GeminiGirl",
                            "description": "拟人聊天陪伴机器人可视化控制台",
                            "mimeType": "text/html;profile=mcp-app",
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                })

            if method == "resources/read":
                uri = params.get("uri")
                if uri != STUDIO_URI:
                    return self._err(req_id, -32602, f"未知资源 URI：{uri}")
                html_path = self.rt.project_root / "web_ui" / "studio.html"
                html_text = (
                    html_path.read_text(encoding="utf-8")
                    if html_path.exists()
                    else "<!doctype html><html><head><meta charset='utf-8'><title>GeminiGirl</title></head><body><h3>GeminiGirl MCP Service</h3><p>WebUI 已移除，请通过 MCP 工具管理。</p></body></html>"
                )
                return self._ok(req_id, {
                    "contents": [
                        {
                            "uri": STUDIO_URI,
                            "mimeType": "text/html;profile=mcp-app",
                            "text": html_text,
                        }
                    ]
                })

            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                arguments = params.get("arguments") or {}
                try:
                    result_data = await self._dispatch_tool(tool_name, arguments)
                except Exception as tool_exc:
                    logger.warning("工具 %s 执行返回业务错误：%s", tool_name, tool_exc)
                    result_data = {"ok": False, "error": str(tool_exc)}
                return self._ok(req_id, {
                    "content": [
                        {"type": "text", "text": json.dumps(result_data, ensure_ascii=False, indent=2)}
                    ],
                    "structuredContent": result_data,
                })

            return self._err(req_id, -32601, f"不支持的方法：{method}")
        except Exception as exc:
            logger.exception("MCP 请求处理异常 (%s)", method)
            return self._err(req_id, -32000, str(exc))

    async def _dispatch_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name in ("open_companion_studio", "companion_dashboard_state"):
            return await self.rt.dispatch_action("dashboard_state")
        if tool_name == "companion_runtime_logs":
            return await self.rt.dispatch_action("runtime_logs", args)
        if tool_name == "companion_set_model":
            return await self.rt.dispatch_action("set_model", args)
        if tool_name == "companion_manage_api":
            return await self.rt.dispatch_action("manage_api", args)
        if tool_name == "companion_manage_memory":
            return await self.rt.dispatch_action("manage_memory", args)
        if tool_name == "companion_manage_persona":
            return await self.rt.dispatch_action("manage_persona", args)
        if tool_name == "companion_manage_skills":
            return await self.rt.dispatch_action("manage_skills", args)
        if tool_name == "companion_manage_proactive":
            return await self.rt.dispatch_action("manage_proactive", args)
        if tool_name == "companion_manage_channels":
            if args.get("op") == "simulate_chat":
                return await self.rt.dispatch_action("simulate_chat", args)
            return await self.rt.dispatch_action("manage_channels", args)
        if tool_name == "companion_manage_bilibili":
            return await self.rt.dispatch_action("manage_bilibili_browse", args)
        raise ValueError(f"未知工具：{tool_name}")

    @staticmethod
    def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    @staticmethod
    def _err(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


async def serve_stdio(data_dir: str | None = None) -> None:
    """运行 MCP stdio 事件主循环。"""
    _ensure_utf8_stdio()
    runtime = GeminiGirlRuntime(data_dir=data_dir)
    runtime.start_background_services()
    server = MCPStdioServer(runtime)
    loop = asyncio.get_running_loop()

    try:
        while True:
            line = await loop.run_in_executor(None, sys.stdin.readline)
            if not line:
                break
            raw = line.strip()
            if not raw:
                continue
            try:
                req = json.loads(raw)
            except json.JSONDecodeError:
                continue
            resp = await server.handle_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        await runtime.stop_all()


def main() -> None:
    """MCP Server 命令行入口。"""
    _ensure_utf8_stdio()
    parser = argparse.ArgumentParser(description="GeminiGirl Antigravity MCP Server")
    parser.add_argument("--data-dir", default=None, help="持久化数据目录路径")
    args, _ = parser.parse_known_args()
    asyncio.run(serve_stdio(data_dir=args.data_dir))


if __name__ == "__main__":
    main()
