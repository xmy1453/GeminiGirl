"""单元测试：Antigravity 模型路由、五档思考等级协议翻译及配额耗尽自动降级。"""

from __future__ import annotations

import base64
from io import BytesIO
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image

from gemini_girl.antigravity.connector import QuotaOrUnavailableError, UnifiedModelGateway, parse_models_response
from gemini_girl.antigravity.model_registry import ModelRegistry
from gemini_girl.core.image_gen import (
    ImageGenerationService,
    build_gemini_image_payload,
    build_openai_image_payload,
    build_sd_webui_payload,
    parse_gemini_image_response,
    parse_openai_image_response,
    parse_sd_webui_response,
)
from gemini_girl.antigravity.translator import (
    build_anthropic_payload,
    build_gemini_payload,
    build_openai_payload,
    parse_anthropic_response,
    parse_gemini_response,
    parse_openai_response,
)
from gemini_girl.core.config import AppConfigManager
from gemini_girl.core.models import ImageAttachment, ModelReply, ThinkingLevel


class TestModelAndTranslator(unittest.IsolatedAsyncioTestCase):
    """验证多模型路由、五档思考参数翻译与自动降级逻辑。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = AppConfigManager(self.tmp.name)
        self.registry = ModelRegistry(self.cfg)
        self.gateway = UnifiedModelGateway(self.cfg, self.registry)

    async def asyncTearDown(self) -> None:
        await self.gateway.close()
        self.tmp.cleanup()

    async def test_sdk_receives_pixels_instead_of_image_count(self) -> None:
        try:
            from google.antigravity import Agent
        except ImportError:
            self.skipTest("optional Antigravity SDK not installed")
        self.cfg.update_section("antigravity", {"connection_mode": "sdk", "gemini_api_key": "test-key"})
        attachment = ImageAttachment(base64_data="AQID")
        with patch.object(Agent, "__init__", return_value=None) as init, patch.object(
            Agent, "__aenter__", new_callable=AsyncMock
        ) as enter, patch.object(Agent, "__aexit__", new_callable=AsyncMock), patch.object(
            self.gateway, "_try_sidecar_bridge", new_callable=AsyncMock
        ) as bridge:
            enter.return_value.chat = AsyncMock(return_value=MagicMock())
            await self.gateway.generate("system", [{"role": "user", "content": "identify"}],
                                        images=[attachment], thinking_level=ThinkingLevel.OFF)
            parts = enter.return_value.chat.await_args.args[0]
            self.assertIn("identify", parts[0])
            self.assertEqual((parts[1].mime_type, parts[1].data), ("image/jpeg", b"\x01\x02\x03"))
            self.assertEqual(init.call_args.args[-1].capabilities.enabled_tools, [])
            bridge.assert_not_awaited()

    async def test_antigravity_image_requests_without_sdk_auth_fail_clearly(self) -> None:
        self.cfg.update_section("antigravity", {"connection_mode": "auto", "gemini_api_key": ""})
        attachment = ImageAttachment(base64_data="AQID")
        with patch("gemini_girl.antigravity.native_media._find_cli_binary", return_value=None), patch.dict("os.environ", {
            "ANTIGRAVITY_CLI_PATH": "", "ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": "",
            "GEMINI_API_KEY": "", "GOOGLE_API_KEY": "",
            "GOOGLE_GENAI_USE_VERTEXAI": "", "GOOGLE_GENAI_USE_ENTERPRISE": "",
        }), patch.object(self.gateway, "_try_sidecar_bridge", new_callable=AsyncMock, return_value=None) as bridge, patch.object(
            self.gateway, "_try_antigravity_sdk", new_callable=AsyncMock
        ) as sdk:
            with self.assertRaisesRegex(QuotaOrUnavailableError, "未找到 Antigravity CLI"):
                await self.gateway._call_antigravity_local(
                    model_id="gemini-test", system_prompt="system",
                    messages=[{"role": "user", "content": "这是什么"}],
                    thinking_level=ThinkingLevel.MEDIUM, images=[attachment],
                )
            bridge.assert_awaited_once()
            sdk.assert_not_awaited()

    async def test_antigravity_image_requests_prefer_sidecar_bridge(self) -> None:
        self.cfg.update_section("antigravity", {"connection_mode": "auto", "gemini_api_key": ""})
        attachment = ImageAttachment(mime_type="image/png", base64_data="AQID")
        expected = ModelReply(text="这是一张测试图片", model_used="gemini-4-hydrogen-medium", provider_used="antigravity")
        with patch("gemini_girl.antigravity.native_media.describe", new_callable=AsyncMock) as cli_desc, patch.object(
            self.gateway, "_try_sidecar_bridge", new_callable=AsyncMock, return_value=expected
        ) as bridge:
            reply = await self.gateway.generate(
                "system",
                [{"role": "user", "content": "这是什么"}],
                images=[attachment],
                thinking_level=ThinkingLevel.MEDIUM,
            )
            self.assertEqual(reply.text, "这是一张测试图片")
            bridge.assert_awaited_once()
            cli_desc.assert_not_awaited()

    async def test_text_only_routes_never_receive_image_requests(self) -> None:
        self.cfg.update_section("antigravity", {"connection_mode": "ls"})
        self.registry.upsert_provider({"id": "text", "base_url": "https://example.com", "api_key": "test",
                                       "default_model": "text", "supports_vision": False})
        with patch.dict("os.environ", {"ANTIGRAVITY_CLI_PATH": "", "ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}), patch(
            "gemini_girl.antigravity.native_media._find_cli_binary", return_value=None
        ), patch.object(
            self.gateway, "_try_sidecar_bridge", new_callable=AsyncMock, return_value=None
        ), patch.object(self.gateway, "_call_external_provider", new_callable=AsyncMock) as external:
            with self.assertRaisesRegex(QuotaOrUnavailableError, "未找到 Antigravity CLI"):
                await self.gateway.generate("sys", [], images=[ImageAttachment(base64_data="AQID")])
            external.assert_not_awaited()

    async def test_gemini_image_preview_and_disabled_switch(self) -> None:
        buf = BytesIO()
        Image.new("RGB", (6, 4), "red").save(buf, format="PNG")
        pixels = base64.b64encode(buf.getvalue()).decode("ascii")
        calls = []

        async def generate(request):
            calls.append((request.headers.get("x-goog-api-key"), request.query_string, await request.json()))
            return web.json_response({"candidates": [{"content": {"parts": [{"inlineData": {"data": pixels}}]}}]})

        app = web.Application()
        app.router.add_post("/v1beta/models/test:generateContent", generate)
        async with TestServer(app) as server:
            prov = self.registry.upsert_image_provider({"id": "image", "protocol": "gemini_image",
                "api_key": "test-key", "default_model": "models/test", "base_url": str(server.make_url("/v1beta"))})
            service = ImageGenerationService(self.cfg, self.registry)
            preview = await service.test_provider(prov.id)
            self.assertTrue(preview["ok"], preview.get("error"))
            self.assertTrue(preview["image_base64"].startswith("data:image/jpeg;base64,"))
            self.assertEqual((preview["width"], preview["height"]), (6, 4))
            self.assertEqual(calls[0][:2], ("test-key", ""))
            self.cfg.update_section("image_gen", {"enabled": True})
            dedicated = await service.generate_image("daily")
            self.assertEqual((dedicated.width, dedicated.height), (6, 4))
            self.assertEqual(len(calls), 2)

            self.cfg.update_section("image_gen", {"enabled": False})
            with patch.object(service, "_generate_with_antigravity", new_callable=AsyncMock) as main_image:
                main_image.return_value = ImageAttachment(width=6, height=4)
                await service.generate_image("draw")
                main_image.assert_awaited_once_with(
                    self.registry.get_active_selection("chat")[1], "draw", "1024x1024"
                )
            # The disabled daily route did not issue a third independent supplier request.
            self.assertEqual(len(calls), 2)

    async def test_main_model_native_image_tool_returns_only_workspace_artifacts(self) -> None:
        from google import antigravity

        image_path = BytesIO()
        Image.new("RGB", (7, 5), "blue").save(image_path, format="PNG")
        image_bytes = image_path.getvalue()
        agent = MagicMock()
        agent.__aenter__ = AsyncMock(return_value=agent)
        agent.__aexit__ = AsyncMock(return_value=False)

        class _EmptyResponse:
            def __aiter__(self):
                return self

            async def __anext__(self):
                raise StopAsyncIteration

        async def _chat(prompt):
            cfg = agent_class.call_args.args[0]
            self.assertEqual(cfg.models[0].name, self.registry.get_active_selection("chat")[1])
            self.assertEqual(cfg.capabilities.enabled_tools, [antigravity.types.BuiltinTools.GENERATE_IMAGE])
            self.assertEqual(cfg.workspaces, [str(Path(cfg.workspaces[0]).resolve())])
            Path(cfg.workspaces[0], "generated.png").write_bytes(image_bytes)
            return _EmptyResponse()

        agent.chat = AsyncMock(side_effect=_chat)
        self.cfg.update_section("antigravity", {"connection_mode": "sdk", "gemini_api_key": "test-key"})
        with patch.object(antigravity, "Agent", return_value=agent) as agent_class:
            service = ImageGenerationService(self.cfg, self.registry)
            attachment = await service.generate_image("blue bird")
        self.assertEqual((attachment.width, attachment.height), (7, 5))
        self.assertEqual(attachment.source_url, "antigravity://generated-image")

    async def test_main_model_image_generation_requires_sdk_auth_without_sidecar_key(self) -> None:
        self.cfg.update_section("antigravity", {"connection_mode": "sdk", "gemini_api_key": ""})
        service = ImageGenerationService(self.cfg, self.registry)
        with patch.dict("os.environ", {
            "GEMINI_API_KEY": "", "GOOGLE_API_KEY": "",
            "GOOGLE_GENAI_USE_VERTEXAI": "", "GOOGLE_GENAI_USE_ENTERPRISE": "",
        }), patch("google.antigravity.Agent") as agent:
            with self.assertRaisesRegex(RuntimeError, "独立 SDK 凭据不同"):
                await service.generate_image("blue bird")
            agent.assert_not_called()

    async def test_image_generation_fails_clearly_for_non_antigravity_main_route(self) -> None:
        prov = self.registry.upsert_provider({
            "id": "text-main", "name": "Text API", "protocol": "openai",
            "base_url": "https://example.invalid/v1", "api_key": "test",
            "default_model": "text-model",
        })
        self.registry.set_chat_model(f"{prov.id}:{prov.default_model}")
        service = ImageGenerationService(self.cfg, self.registry)
        with patch.object(service, "_generate_with_provider", new_callable=AsyncMock) as independent:
            with self.assertRaisesRegex(RuntimeError, "没有可确认的原生生图接口"):
                await service.generate_image("draw")
            independent.assert_not_awaited()


    def test_thinking_level_translations(self) -> None:
        img = [ImageAttachment(mime_type="image/jpeg", base64_data="AQID")]
        msgs = [{"role": "user", "content": "看看这张图"}]

        # 1. OpenAI 格式
        oai = build_openai_payload("gpt-5", msgs, "sys", ThinkingLevel.HIGH, img)
        self.assertEqual(oai["reasoning_effort"], "high")
        self.assertEqual(oai["messages"][-1]["content"][1]["type"], "image_url")
        t, th, _ = parse_openai_response({
            "choices": [{"message": {"content": "收到", "reasoning_content": "先观察"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        })
        self.assertEqual((t, th), ("收到", "先观察"))

        # 2. Anthropic 格式（自动保证 max_tokens > budget_tokens）
        ant = build_anthropic_payload("claude-sonnet-4-6", msgs, "sys", ThinkingLevel.MAX, img, max_tokens=2048)
        self.assertEqual(ant["thinking"]["budget_tokens"], 32768)
        self.assertGreater(ant["max_tokens"], 32768)
        self.assertNotIn("temperature", ant)
        t2, th2, _ = parse_anthropic_response({
            "content": [{"type": "thinking", "thinking": "思考中"}, {"type": "text", "text": "你好"}],
            "usage": {"input_tokens": 8, "output_tokens": 4},
        })
        self.assertEqual((t2, th2), ("你好", "思考中"))

        # 3. Gemini REST 格式
        gem = build_gemini_payload(msgs, "sys", ThinkingLevel.MEDIUM, img)
        self.assertTrue(gem["generationConfig"]["thinkingConfig"]["includeThoughts"])
        self.assertEqual(gem["generationConfig"]["thinkingConfig"]["thinkingBudget"], 8192)
        t3, th3, _ = parse_gemini_response({
            "candidates": [{"content": {"parts": [{"thought": True, "text": "推演"}, {"text": "回复"}]}}],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3, "thoughtsTokenCount": 7},
        })
        self.assertEqual((t3, th3), ("回复", "推演"))

    def test_model_switching_and_provider_crud(self) -> None:
        route, model = self.registry.set_chat_model("neon")
        self.assertEqual((route, model), ("antigravity", "gemini-4-neon"))
        effort = self.registry.set_thinking_level("max")
        self.assertEqual(effort, ThinkingLevel.MAX)

        prov = self.registry.upsert_provider({
            "id": "deepseek",
            "name": "DeepSeek",
            "protocol": "openai",
            "base_url": "https://api.deepseek.com",
            "api_key": "sk-test",
            "default_model": "deepseek-chat",
        })
        self.assertEqual(prov.id, "deepseek")
        route2, model2 = self.registry.set_chat_model("deepseek:deepseek-reasoner")
        self.assertEqual((route2, model2), ("deepseek", "deepseek-reasoner"))

    async def test_auto_fallback_on_quota_exceeded(self) -> None:
        self.registry.upsert_provider({
            "id": "backup-oai",
            "name": "备用OpenAI",
            "protocol": "openai",
            "base_url": "https://api.example.com",
            "api_key": "sk-backup",
            "default_model": "gpt-4o-mini",
            "enabled": True,
        })

        fallback_reply = ModelReply(text="备用通道已接管回复", model_used="gpt-4o-mini", provider_used="backup-oai")
        with (
            patch.object(self.gateway, "_call_antigravity_local", side_effect=QuotaOrUnavailableError("429 Quota")),
            patch.object(self.gateway, "_call_external_provider", new=AsyncMock(return_value=fallback_reply)),
        ):
            res = await self.gateway.generate("sys", [{"role": "user", "content": "hi"}])
            self.assertEqual(res.provider_used, "backup-oai")
            self.assertIn("antigravity", res.fallback_from)

    def test_parse_models_response_and_multi_vision_image_providers(self) -> None:
        # 1. 自动识别模型列表解析
        oai_models = parse_models_response("openai", {"data": [{"id": "gpt-4o"}, {"id": "deepseek-chat"}]})
        self.assertEqual(oai_models, ["deepseek-chat", "gpt-4o"])
        gem_models = parse_models_response("gemini", {
            "models": [
                {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]},
            ]
        })
        self.assertEqual(gem_models, ["gemini-2.5-flash"])

        # 2. 多第三方供应商并行添加互不覆盖 + 独立视觉模型路由
        p1 = self.registry.upsert_provider({
            "name": "DeepSeek", "protocol": "openai", "base_url": "https://api.deepseek.com", "api_key": "k1",
            "default_model": "deepseek-chat",
        })
        p2 = self.registry.upsert_provider({
            "name": "QwenVL", "protocol": "openai", "base_url": "https://api.siliconflow.cn", "api_key": "k2",
            "default_model": "Qwen/Qwen2.5-VL-72B-Instruct", "supports_vision": True,
        })
        self.assertNotEqual(p1.id, p2.id)
        self.assertEqual(len(self.registry.list_providers()), 2)

        self.cfg.update_section("vision", {"mode": "dedicated", "provider_id": p2.id, "model": "Qwen/Qwen2.5-VL-72B-Instruct"})
        v_route, v_model, _ = self.registry.get_active_selection("vision")
        self.assertEqual((v_route, v_model), (p2.id, "Qwen/Qwen2.5-VL-72B-Instruct"))

        # 3. 独立生图供应商管理与三协议构造/解析
        img_p = self.registry.upsert_image_provider({
            "name": "Flux 生图", "protocol": "openai_images", "base_url": "https://api.siliconflow.cn",
            "api_key": "k3", "default_model": "black-forest-labs/FLUX.1-schnell",
        })
        self.assertEqual(self.registry.get_active_image_provider().id, img_p.id)
        self.assertEqual(build_openai_image_payload("dall-e-3", "cat")["size"], "1024x1024")
        self.assertEqual(parse_openai_image_response({"data": [{"b64_json": "AA=="}]})[0], "AA==")
        self.assertIn("IMAGE", build_gemini_image_payload("cat")["generationConfig"]["responseModalities"])
        self.assertEqual(parse_gemini_image_response({"candidates": [{"content": {"parts": [{"inlineData": {"data": "BB=="}}]}}]}), "BB==")
        self.assertEqual(build_sd_webui_payload("cat", size="768x1024")["height"], 1024)
        self.assertEqual(parse_sd_webui_response({"images": ["data:image/png;base64,CC=="]}), "CC==")

    async def test_sidecar_bridge_transcript_and_diagnostics(self) -> None:
        import json
        from pathlib import Path
        from aiohttp import web
        from gemini_girl.sidecar_bridge import create_sidecar_app, read_reply_from_transcript

        app_dir = Path(self.tmp.name) / "app_data"
        conv_id = "conv-test-123"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)

        # 1. 验证 transcript.jsonl + truncated_fields 回读 transcript_full.jsonl
        (logs_dir / "transcript.jsonl").write_text(
            json.dumps({"type": "USER_INPUT", "content": "hi"}) + "\n"
            + json.dumps({
                "type": "PLANNER_RESPONSE",
                "content": "截断...",
                "truncated_fields": ["content"],
                "input_tokens": 12,
                "output_tokens": 34,
            }) + "\n",
            encoding="utf-8",
        )
        (logs_dir / "transcript_full.jsonl").write_text(
            json.dumps({"type": "USER_INPUT", "content": "hi"}) + "\n"
            + json.dumps({
                "type": "PLANNER_RESPONSE",
                "content": "主人好呀，这是来自完整日志的回复！",
                "thinking": "内部推理过程",
                "input_tokens": 12,
                "output_tokens": 34,
                "cache_read_tokens": 8,
            }) + "\n",
            encoding="utf-8",
        )
        parsed = read_reply_from_transcript(app_dir, conv_id)
        self.assertEqual(parsed["text"], "主人好呀，这是来自完整日志的回复！")
        self.assertEqual(parsed["thoughts"], "内部推理过程")
        self.assertEqual(parsed["usage"]["cached_tokens"], 8)

        # 2. 验证精确诊断（无 Key 无 Sidecar 时 local_ready=False；填入 Key 后 sdk_ready=True）
        from unittest.mock import patch
        with patch.dict("os.environ", {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": "", "GEMINI_API_KEY": ""}):
            diag0 = self.gateway.get_antigravity_diagnostics()
            self.assertFalse(diag0["local_ready"])
            self.cfg.update_section("antigravity", {"gemini_api_key": "AIzaTestKey123"})
            diag1 = self.gateway.get_antigravity_diagnostics()
            self.assertTrue(diag1["sdk_ready"])
            self.assertEqual(self.cfg.export_masked()["antigravity"]["gemini_api_key"], "******")
            self.cfg.update_section("antigravity", {"gemini_api_key": ""})

        # 3. 端到端 Mock ConversationService + Sidecar HTTP 桥接 + UnifiedModelGateway 自动调用
        call_order: list[str] = []
        archived_calls: list[dict] = []

        async def _mock_create(req: web.Request) -> web.Response:
            call_order.append("create")
            return web.json_response({"conversation": {"id": conv_id, "state": {"runState": "RUN_STATE_RUNNING"}}})

        async def _mock_get(req: web.Request) -> web.Response:
            call_order.append("get")
            # 官方 GetConversation 返回顶层 Conversation 对象（无 conversation 包装键）
            return web.json_response({"id": conv_id, "state": {"runState": "RUN_STATE_IDLE"}})

        async def _mock_update(req: web.Request) -> web.Response:
            call_order.append("update")
            archived_calls.append(await req.json())
            return web.json_response({})

        ls_app = web.Application()
        ls_app.router.add_post("/product.v1.ConversationService/CreateConversation", _mock_create)
        ls_app.router.add_post("/product.v1.ConversationService/GetConversation", _mock_get)
        ls_app.router.add_post("/product.v1.ConversationService/UpdateConversation", _mock_update)
        ls_runner = web.AppRunner(ls_app)
        await ls_runner.setup()
        ls_site = web.TCPSite(ls_runner, "127.0.0.1", 0)
        await ls_site.start()
        ls_port = ls_site._server.sockets[0].getsockname()[1]

        sidecar_app = create_sidecar_app(
            ls_address=f"127.0.0.1:{ls_port}",
            csrf_token="test-csrf",
            app_data_dir=str(app_dir),
            project_id="proj-1",
            bridge_token="bridge-secret",
        )
        sc_runner = web.AppRunner(sidecar_app)
        await sc_runner.setup()
        sc_site = web.TCPSite(sc_runner, "127.0.0.1", 0)
        await sc_site.start()
        sc_port = sc_site._server.sockets[0].getsockname()[1]

        try:
            (Path(self.tmp.name) / "sidecar_state.json").write_text(
                json.dumps({
                    "bridge_url": f"http://127.0.0.1:{sc_port}",
                    "bridge_token": "bridge-secret",
                    "ls_ready": True,
                }),
                encoding="utf-8",
            )
            diag2 = self.gateway.get_antigravity_diagnostics()
            self.assertTrue(diag2["sidecar_ready"])
            self.assertTrue(diag2["local_ready"])

            reply = await self.gateway.generate("你是星璃", [{"role": "user", "content": "你好"}])
            self.assertEqual(reply.provider_used, "antigravity")
            self.assertEqual(reply.text, "主人好呀，这是来自完整日志的回复！")
            self.assertTrue(len(archived_calls) == 1 and archived_calls[0]["annotations"]["archived"] is True)
            # 默认开启 mute_chat_notifications=True 时，应在 GetConversation 完成前先预归档
            self.assertEqual(call_order, ["create", "update", "get"])

            # 关闭 mute_chat_notifications 后，应在 GetConversation 完成后再归档
            call_order.clear()
            archived_calls.clear()
            self.cfg.update_section("antigravity", {"mute_chat_notifications": False})
            await self.gateway.generate("你是星璃", [{"role": "user", "content": "再试一次"}])
            self.assertEqual(call_order, ["create", "get", "update"])
        finally:
            await sc_runner.cleanup()
            await ls_runner.cleanup()

    async def test_sidecar_resolves_unknown_model_from_400_available_models(self) -> None:
        import json
        from pathlib import Path
        from aiohttp import web
        from gemini_girl.sidecar_bridge import (
            create_sidecar_app,
            parse_available_models_from_error,
            resolve_conversation_model,
        )

        # 1. 验证超长 available models 字符串完整解析且不截断
        raw_err = json.dumps({
            "code": "invalid_argument",
            "message": (
                'invalid_argument: unknown model "gemini-4-hydrogen"; available models: '
                "claude-opus-5-5-high, claude-opus-5-5-low, claude-opus-5-5-medium, "
                "claude-sonnet-5-5-high, claude-sonnet-5-5-low, claude-sonnet-5-5-medium, "
                "gemini-4-hydrogen-high, gemini-4-hydrogen-low, gemini-4-hydrogen-medium"
            ),
        })
        parsed = parse_available_models_from_error(raw_err)
        self.assertIn("gemini-4-hydrogen-medium", parsed)
        self.assertEqual(resolve_conversation_model("gemini-4-hydrogen", "medium", parsed), "gemini-4-hydrogen-medium")
        self.assertEqual(resolve_conversation_model("gemini-4-hydrogen", "minimal", parsed), "gemini-4-hydrogen-low")
        self.assertEqual(resolve_conversation_model("gemini-4-hydrogen", "max", parsed), "gemini-4-hydrogen-high")
        self.assertIsNone(resolve_conversation_model("nonexistent-model", "medium", parsed))

        # 2. 验证 Sidecar 遇 HTTP 400 unknown model 自动重映射到匹配模型并持久化到 sidecar_state.json
        app_dir = Path(self.tmp.name) / "app_data_retry"
        conv_id = "conv-retry-456"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "transcript.jsonl").write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "content": "自动匹配模型后回复成功！"}) + "\n",
            encoding="utf-8",
        )

        seen_models: list[str] = []

        async def _mock_create(req: web.Request) -> web.Response:
            body = await req.json()
            m = body.get("model", "")
            seen_models.append(m)
            if m != "gemini-4-hydrogen-low":
                return web.Response(status=400, text=raw_err, content_type="application/json")
            return web.json_response({"conversation": {"id": conv_id, "state": {"runState": "RUN_STATE_IDLE"}}})

        ls_app = web.Application()
        ls_app.router.add_post("/product.v1.ConversationService/CreateConversation", _mock_create)
        ls_runner = web.AppRunner(ls_app)
        await ls_runner.setup()
        ls_site = web.TCPSite(ls_runner, "127.0.0.1", 0)
        await ls_site.start()
        ls_port = ls_site._server.sockets[0].getsockname()[1]

        state_file = Path(self.tmp.name) / "sidecar_state.json"
        state_base = {
            "bridge_url": "",
            "bridge_token": "bridge-secret",
            "ls_ready": True,
        }
        sidecar_app = create_sidecar_app(
            ls_address=f"127.0.0.1:{ls_port}",
            csrf_token="test-csrf",
            app_data_dir=str(app_dir),
            project_id="",
            bridge_token="bridge-secret",
            state_file=state_file,
            state_payload_base=state_base,
        )
        sc_runner = web.AppRunner(sidecar_app)
        await sc_runner.setup()
        sc_site = web.TCPSite(sc_runner, "127.0.0.1", 0)
        await sc_site.start()
        sc_port = sc_site._server.sockets[0].getsockname()[1]
        state_base["bridge_url"] = f"http://127.0.0.1:{sc_port}"
        state_file.write_text(json.dumps(state_base), encoding="utf-8")

        try:
            self.cfg.update_section("antigravity", {"default_model": "gemini-4-hydrogen", "default_thinking_level": "low"})
            reply = await self.gateway.generate("你是星璃", [{"role": "user", "content": "hi"}])
            self.assertEqual(seen_models, ["gemini-4-hydrogen", "gemini-4-hydrogen-low"])
            self.assertEqual(reply.model_used, "gemini-4-hydrogen-low")
            self.assertEqual(reply.text, "自动匹配模型后回复成功！")

            # 验证可用模型已写入 sidecar_state.json 且 catalog 能读取
            catalog = self.registry.build_model_catalog()["antigravity"]
            self.assertIn("claude-opus-5-5-high", [c["id"] for c in catalog])
            fetched = await self.gateway.fetch_antigravity_models()
            self.assertIn("gemini-4-hydrogen-medium", fetched)
        finally:
            await sc_runner.cleanup()
            await ls_runner.cleanup()

    async def test_chat_avoids_workspace_conversation_and_deletes_after(self) -> None:
        import json
        from pathlib import Path
        from unittest.mock import patch
        from aiohttp import web
        from gemini_girl.sidecar_bridge import create_sidecar_app

        app_dir = Path(self.tmp.name) / "app_data_ws"
        conv_id = "conv-ws-789"
        logs_dir = app_dir / "brain" / conv_id / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "transcript.jsonl").write_text(
            json.dumps({"type": "PLANNER_RESPONSE", "content": "OK"}) + "\n",
            encoding="utf-8",
        )

        create_payloads: list[dict] = []
        deleted_ids: list[str] = []

        async def _mock_create(req: web.Request) -> web.Response:
            payload = await req.json()
            create_payloads.append(payload)
            return web.json_response({"conversation": {"id": conv_id, "state": {"runState": "RUN_STATE_IDLE"}}})

        async def _mock_update(req: web.Request) -> web.Response:
            return web.json_response({})

        async def _mock_delete(req: web.Request) -> web.Response:
            payload = await req.json()
            deleted_ids.append(str(payload.get("conversationId") or ""))
            return web.json_response({})

        ls_app = web.Application()
        ls_app.router.add_post("/product.v1.ConversationService/CreateConversation", _mock_create)
        ls_app.router.add_post("/product.v1.ConversationService/UpdateConversation", _mock_update)
        ls_app.router.add_post("/product.v1.ConversationService/DeleteConversation", _mock_delete)
        ls_runner = web.AppRunner(ls_app)
        await ls_runner.setup()
        ls_site = web.TCPSite(ls_runner, "127.0.0.1", 0)
        await ls_site.start()
        ls_port = ls_site._server.sockets[0].getsockname()[1]

        sidecar_app = create_sidecar_app(
            ls_address=f"127.0.0.1:{ls_port}",
            csrf_token="test-csrf",
            app_data_dir=str(app_dir),
            project_id="workspace-proj-1",
            bridge_token="bridge-secret",
        )
        sc_runner = web.AppRunner(sidecar_app)
        await sc_runner.setup()
        sc_site = web.TCPSite(sc_runner, "127.0.0.1", 0)
        await sc_site.start()
        sc_port = sc_site._server.sockets[0].getsockname()[1]

        state_file = Path(self.tmp.name) / "sidecar_state.json"
        try:
            state_file.write_text(
                json.dumps({
                    "bridge_url": f"http://127.0.0.1:{sc_port}",
                    "bridge_token": "bridge-secret",
                    "ls_ready": True,
                }),
                encoding="utf-8",
            )

            # 1. 普通机器人回复（通过 Sidecar）：不传 projectId，且用完后调用 DeleteConversation 删除
            reply = await self.gateway.generate("你是星璃", [{"role": "user", "content": "你好"}])
            self.assertEqual(reply.text, "OK")
            self.assertNotIn("projectId", create_payloads[-1])
            self.assertEqual(deleted_ids, [conv_id])

            # 2. 连接测试（通过 Sidecar）：允许传 projectId，且不调用 DeleteConversation
            deleted_ids.clear()
            test_res = await self.gateway.test_provider("antigravity")
            self.assertTrue(test_res["ok"])
            self.assertEqual(create_payloads[-1].get("projectId"), "workspace-proj-1")
            self.assertEqual(create_payloads[-1].get("title"), "GeminiGirl 连接测试")
            self.assertEqual(deleted_ids, [])

            # 3. 直连 LS（无 Sidecar 时）：同样仅连接测试才携带 ANTIGRAVITY_PROJECT_ID
            state_file.unlink()
            with patch.dict(
                "os.environ",
                {
                    "ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{ls_port}",
                    "ANTIGRAVITY_CSRF_TOKEN": "test-csrf",
                    "ANTIGRAVITY_APP_DATA_DIR": str(app_dir),
                    "ANTIGRAVITY_PROJECT_ID": "workspace-proj-2",
                },
            ):
                await self.gateway.generate("你是星璃", [{"role": "user", "content": "直连测试"}])
                self.assertNotIn("projectId", create_payloads[-1])
                self.assertEqual(deleted_ids, [conv_id])

                deleted_ids.clear()
                test_res2 = await self.gateway.test_provider("antigravity")
                self.assertTrue(test_res2["ok"])
                self.assertEqual(create_payloads[-1].get("projectId"), "workspace-proj-2")
                self.assertEqual(deleted_ids, [])
        finally:
            await sc_runner.cleanup()
            await ls_runner.cleanup()

