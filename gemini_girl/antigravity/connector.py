"""统一大模型调用网关：Antigravity 本地直连 + 第三方 API 供应商 + 额度降级。

严格遵循用户约束：
- 不使用任何反代客户端，仅支持 Antigravity 本地官方 SDK 或本地 Language Server Connect API；
- 当本地 Antigravity 额度不足或未连接时，支持自动降级到已启用的第三方 API（OpenAI / Anthropic / Gemini）。
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import logging
import os
from pathlib import Path
import time
from typing import Any

import aiohttp

from gemini_girl.antigravity.model_registry import ExternalProviderConfig, ModelRegistry
from gemini_girl.antigravity.sdk_auth import get_api_key, has_sdk_auth, missing_auth_message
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
from gemini_girl.sidecar_bridge import call_antigravity_conversation_service


logger = logging.getLogger("gemini_girl.connector")


class QuotaOrUnavailableError(RuntimeError):
    """表示模型通道额度耗尽（429/Quota）或本地客户端暂不可用，可触发自动备用降级。"""


# Anthropic 默认可用模型兜底清单（部分兼容网关不提供 /v1/models 列表接口）
BUILTIN_ANTHROPIC_MODELS: tuple[str, ...] = (
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-3-7-sonnet-latest",
    "claude-3-5-sonnet-latest",
    "claude-3-5-haiku-latest",
)


def parse_models_response(protocol: str, data: dict[str, Any]) -> list[str]:
    """解析不同协议 /models 接口返回，提取排序去重后的模型 ID 列表。"""
    proto = (protocol or "openai").strip().lower()
    models: list[str] = []
    if proto in ("openai", "anthropic"):
        for item in data.get("data") or []:
            if isinstance(item, dict) and item.get("id"):
                models.append(str(item["id"]).strip())
    elif proto == "gemini":
        for item in data.get("models") or []:
            if not isinstance(item, dict):
                continue
            methods = item.get("supportedGenerationMethods") or []
            if methods and "generateContent" not in methods:
                continue
            raw_name = str(item.get("name") or "").strip()
            if raw_name.startswith("models/"):
                raw_name = raw_name[len("models/") :]
            if raw_name:
                models.append(raw_name)
    # 保序去重并排序
    unique = sorted({m for m in models if m})
    if proto == "anthropic" and not unique:
        return list(BUILTIN_ANTHROPIC_MODELS)
    return unique


class UnifiedModelGateway:
    """Antigravity 与第三方 API 的统一异步调用网关。"""

    def __init__(self, config_mgr: AppConfigManager, registry: ModelRegistry) -> None:
        self.config_mgr = config_mgr
        self.registry = registry
        self._http_session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._http_session is None or self._http_session.closed:
            timeout = aiohttp.ClientTimeout(total=120)
            self._http_session = aiohttp.ClientSession(timeout=timeout)
        return self._http_session

    async def close(self) -> None:
        """关闭底层 HTTP 连接池。"""
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    async def generate(
        self,
        system_prompt: str,
        messages: list[dict[str, str]],
        *,
        images: list[ImageAttachment] | None = None,
        route: str | None = None,
        model: str | None = None,
        thinking_level: ThinkingLevel | None = None,
        task_kind: str = "chat",
        temperature: float = 0.8,
        max_tokens: int = 2048,
    ) -> ModelReply:
        """统一执行一次大模型对话生成，并在必要时自动降级到备用第三方 API。"""
        default_route, default_model, default_effort = self.registry.get_active_selection(task_kind)
        target_route = route or default_route
        target_model = model or default_model
        target_effort = thinking_level or default_effort

        started = time.perf_counter()
        fallback_cfg = self.config_mgr.get_section("fallback")
        auto_fallback = bool(fallback_cfg.get("auto_fallback_on_quota", True))

        try:
            reply = await self._dispatch_single(
                route_id=target_route,
                model_id=target_model,
                system_prompt=system_prompt,
                messages=messages,
                thinking_level=target_effort,
                images=images,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            reply.latency_ms = int((time.perf_counter() - started) * 1000)
            return reply
        except QuotaOrUnavailableError as primary_err:
            if not auto_fallback:
                raise
            logger.warning("主通道 [%s/%s] 不可用或额度受限，尝试自动降级到第三方 API：%s", target_route, target_model, primary_err)
            candidates = self.registry.get_fallback_candidates(require_vision=bool(images))
            for prov in candidates:
                if prov.id == target_route:
                    continue
                fb_model = prov.default_model or (prov.models[0] if prov.models else "")
                if not fb_model:
                    continue
                try:
                    reply = await self._call_external_provider(
                        prov,
                        fb_model,
                        system_prompt,
                        messages,
                        target_effort,
                        images=images,
                        temperature=temperature,
                        max_tokens=max_tokens,
                    )
                    reply.latency_ms = int((time.perf_counter() - started) * 1000)
                    reply.fallback_from = f"{target_route}:{target_model}"
                    return reply
                except Exception as fb_err:
                    logger.warning("备用通道 [%s] 调用失败，继续尝试下一顺位：%s", prov.id, fb_err)
            raise primary_err

    async def _dispatch_single(
        self,
        *,
        route_id: str,
        model_id: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        thinking_level: ThinkingLevel,
        images: list[ImageAttachment] | None,
        temperature: float,
        max_tokens: int,
    ) -> ModelReply:
        if route_id == "antigravity":
            return await self._call_antigravity_local(
                model_id=model_id,
                system_prompt=system_prompt,
                messages=messages,
                thinking_level=thinking_level,
                images=images,
            )
        prov = self.registry.get_provider(route_id)
        if not prov or not prov.enabled:
            raise QuotaOrUnavailableError(f"第三方 API 供应商 [{route_id}] 未启用或不存在")
        return await self._call_external_provider(
            prov,
            model_id or prov.default_model,
            system_prompt,
            messages,
            thinking_level,
            images=images,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def _call_antigravity_local(
        self,
        *,
        model_id: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        thinking_level: ThinkingLevel,
        images: list[ImageAttachment] | None,
        is_connection_test: bool = False,
    ) -> ModelReply:
        """直连本机 Antigravity 客户端。

        优先级：
        1. 官方 Sidecar 本地桥接（Antigravity 启动时自动注入本地 Connect 凭据，免 API Key）；
        2. 直接配置的本机 Connect 环境变量 / 手动填写地址；
        3. 本机 google-antigravity Python SDK（需配置 gemini_api_key 或 GEMINI_API_KEY / Vertex）。
        """
        agy_cfg = self.config_mgr.get_section("antigravity")
        mode = str(agy_cfg.get("connection_mode") or "auto").lower()

        # 1. 优先尝试官方 Sidecar 本地桥接（文本与图片均支持，免 API Key / 免额外 CLI）
        if mode in ("auto", "ls"):
            sidecar_reply = await self._try_sidecar_bridge(
                model_id=model_id,
                system_prompt=system_prompt,
                messages=messages,
                thinking_level=thinking_level,
                images=images,
                is_connection_test=is_connection_test,
            )
            if sidecar_reply is not None:
                return sidecar_reply

            # 2. 尝试环境变量或手动填写的本机 Connect 接口
            ls_addr = str(agy_cfg.get("ls_address") or os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
            csrf = str(agy_cfg.get("csrf_token") or os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
            if ls_addr and csrf:
                return await self._try_antigravity_ls(
                    model_id=model_id,
                    system_prompt=system_prompt,
                    messages=messages,
                    thinking_level=thinking_level,
                    images=images,
                    ls_addr=ls_addr,
                    csrf=csrf,
                    is_connection_test=is_connection_test,
                )

        # 3. Sidecar / LS 均不可用时，图片请求回退到独立 agy CLI（若已安装）
        cli_error: str | None = None
        if images and mode != "sdk":
            from gemini_girl.antigravity import native_media
            question = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
            try:
                observation = await native_media.describe(model_id, thinking_level.value, images, question)
                return ModelReply(text=observation, model_used=model_id, thinking_level=thinking_level.value)
            except native_media.NativeMediaError as exc:
                cli_error = str(exc)
                if mode == "ls" or not has_sdk_auth(agy_cfg):
                    raise QuotaOrUnavailableError(cli_error) from exc

        # 独立 SDK：仅在显式选择 sdk 时承接图片。

        if mode in ("auto", "sdk"):
            sdk_auth_ready = has_sdk_auth(agy_cfg)
            if sdk_auth_ready:
                try:
                    return await self._try_antigravity_sdk(
                        model_id=model_id,
                        system_prompt=system_prompt,
                        messages=messages,
                        thinking_level=thinking_level,
                        images=images,
                    )
                except ImportError:
                    if mode == "sdk" or images:
                        raise QuotaOrUnavailableError("当前 Python 环境未安装 google-antigravity SDK")
                except Exception as exc:
                    if mode == "sdk" or images:
                        raise QuotaOrUnavailableError(f"Antigravity SDK 调用异常：{exc}") from exc
                    logger.debug("Antigravity SDK 调用失败：%s", exc)
            elif mode == "sdk":
                raise QuotaOrUnavailableError(missing_auth_message("主模型调用"))

        if images:
            raise QuotaOrUnavailableError(cli_error or missing_auth_message("图片识别"))
        raise QuotaOrUnavailableError(
            "未检测到运行中的 Antigravity Sidecar 桥接或有效 SDK 凭据。"
            "若您刚刚安装/更新本插件，请重启一次 Antigravity 桌面端让 Sidecar 自动拉起；"
            "或在设置中填写 Gemini API Key / 添加第三方备用 API。"
        )

    def _read_sidecar_state(self) -> dict[str, Any] | None:
        state_file = self.config_mgr.data_dir / "sidecar_state.json"
        if not state_file.exists():
            return None
        try:
            data = json.loads(state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("bridge_url") and data.get("bridge_token"):
                return data
        except Exception:
            return None
        return None

    async def _try_sidecar_bridge(
        self,
        *,
        model_id: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        thinking_level: ThinkingLevel,
        images: list[ImageAttachment] | None = None,
        is_connection_test: bool = False,
    ) -> ModelReply | None:
        state = self._read_sidecar_state()
        if not state or not state.get("ls_ready"):
            return None
        bridge_url = str(state["bridge_url"]).rstrip("/")
        bridge_token = str(state["bridge_token"])
        agy_cfg = self.config_mgr.get_section("antigravity")
        mute_notifications = bool(agy_cfg.get("mute_chat_notifications", True))
        prompt_text = f"{system_prompt}\n\n{self._flatten_messages_for_prompt(messages, None)}".strip()
        image_payload = [
            {"mime_type": img.mime_type, "base64_data": img.base64_data}
            for img in (images or ())
            if img.base64_data
        ]
        payload: dict[str, Any] = {
            "prompt_text": prompt_text,
            "model": model_id,
            "thinking_level": thinking_level.value,
            "archive_after": True,
            "is_connection_test": is_connection_test,
            "delete_after": not is_connection_test,
            "mute_notifications": mute_notifications,
        }
        if image_payload:
            payload["images"] = image_payload
        session = await self._get_session()
        try:
            async with session.post(
                f"{bridge_url}/chat",
                json=payload,
                headers={"X-GeminiGirl-Bridge-Token": bridge_token},
                timeout=aiohttp.ClientTimeout(total=120 if image_payload else 100),
            ) as resp:
                if resp.status in (401, 503):
                    return None
                data = await resp.json()
                if not data.get("ok"):
                    raise QuotaOrUnavailableError(str(data.get("error") or "Sidecar 转发失败"))
                return ModelReply(
                    text=str(data.get("text") or "").strip(),
                    thoughts=str(data.get("thoughts") or "").strip(),
                    model_used=str(data.get("model") or model_id),
                    provider_used="antigravity",
                    thinking_level=thinking_level.value,
                    usage=data.get("usage") or {},
                )
        except aiohttp.ClientError:
            # Sidecar 进程未存活（例如上次重启残留的 state 文件），静默回退
            return None

    async def _try_antigravity_sdk(
        self,
        *,
        model_id: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        thinking_level: ThinkingLevel,
        images: list[ImageAttachment] | None,
    ) -> ModelReply:
        """通过 google-antigravity 官方 Python SDK 与本地运行时通信（支持思考等级与 API Key）。"""
        from google.antigravity import (  # type: ignore[import-not-found]
            Agent,
            CapabilitiesConfig,
            GeminiAPIEndpoint,
            GeminiModelOptions,
            LocalAgentConfig,
            ModelTarget,
            ModelType,
            ThinkingLevel as SDKThinkingLevel,
        )

        agy_cfg = self.config_mgr.get_section("antigravity")
        api_key = get_api_key(agy_cfg)

        # 将本地五档思考等级映射至 SDK ThinkingLevel 枚举
        sdk_effort_map = {
            ThinkingLevel.MINIMAL: SDKThinkingLevel.MINIMAL,
            ThinkingLevel.LOW: SDKThinkingLevel.LOW,
            ThinkingLevel.MEDIUM: SDKThinkingLevel.MEDIUM,
            ThinkingLevel.HIGH: SDKThinkingLevel.HIGH,
            ThinkingLevel.MAX: SDKThinkingLevel.EXTRA_HIGH,
        }
        sdk_effort = sdk_effort_map.get(thinking_level)
        options = GeminiModelOptions(thinking_level=sdk_effort) if sdk_effort else None
        endpoint = GeminiAPIEndpoint(api_key=api_key, options=options) if api_key else None

        prompt = self._flatten_messages_for_prompt(messages, None)
        if images:
            from google.antigravity.types import Image

            prompt = [prompt, *(Image(data=base64.b64decode(img.base64_data, validate=True), mime_type=img.mime_type) for img in images)]
        config_kwargs: dict[str, Any] = {
            "system_instructions": system_prompt,
        }
        if images:
            # Untrusted image content gets a read-only perception turn, never host tools.
            config_kwargs["capabilities"] = CapabilitiesConfig(enabled_tools=[], enable_subagents=False)
        if endpoint is not None:
            config_kwargs["models"] = [
                ModelTarget(name=model_id, types=[ModelType.TEXT], endpoint=endpoint)
            ]
        else:
            config_kwargs["model"] = model_id

        config = LocalAgentConfig(**config_kwargs)
        thoughts_chunks: list[str] = []
        text_chunks: list[str] = []

        async with Agent(config) as agent:
            response = await agent.chat(prompt)
            if thinking_level != ThinkingLevel.OFF and hasattr(response, "thoughts"):
                async for thought in response.thoughts:
                    thoughts_chunks.append(str(thought))
            async for token in response:
                text_chunks.append(str(token))

        return ModelReply(
            text="".join(text_chunks).strip(),
            thoughts="".join(thoughts_chunks).strip(),
            model_used=model_id,
            provider_used="antigravity",
            thinking_level=thinking_level.value,
        )

    async def _try_antigravity_ls(
        self,
        *,
        model_id: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        thinking_level: ThinkingLevel,
        images: list[ImageAttachment] | None = None,
        ls_addr: str = "",
        csrf: str = "",
        is_connection_test: bool = False,
    ) -> ModelReply:
        """通过本机 Antigravity Language Server ConversationService Connect API 调用。"""
        agy_cfg = self.config_mgr.get_section("antigravity")
        ls_addr = ls_addr or str(agy_cfg.get("ls_address") or os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        csrf = csrf or str(agy_cfg.get("csrf_token") or os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        if not ls_addr or not csrf:
            raise QuotaOrUnavailableError("未检测到本机 Antigravity Connect 地址与 CSRF Token")

        app_data_dir = str(
            os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
            or (Path.home() / ".gemini" / "antigravity")
        )
        project_id = (
            str(os.environ.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
            if is_connection_test
            else ""
        )
        prompt_text = f"{system_prompt}\n\n{self._flatten_messages_for_prompt(messages, None)}".strip()
        image_payload = [
            {"mime_type": img.mime_type, "base64_data": img.base64_data}
            for img in (images or ())
            if img.base64_data
        ] or None
        session = await self._get_session()
        try:
            res = await call_antigravity_conversation_service(
                session,
                ls_address=ls_addr,
                csrf_token=csrf,
                app_data_dir=app_data_dir,
                prompt_text=prompt_text,
                model_id=model_id,
                thinking_level=thinking_level.value,
                images=image_payload,
                project_id=project_id,
                archive_after=True,
                delete_after=not is_connection_test,
                mute_notifications=bool(agy_cfg.get("mute_chat_notifications", True)),
                title="GeminiGirl 连接测试" if is_connection_test else "GeminiGirl 陪伴会话",
            )
        except Exception as exc:
            raise QuotaOrUnavailableError(f"无法连接本机 Antigravity Connect 服务：{exc}") from exc

        return ModelReply(
            text=str(res.get("text") or "").strip(),
            thoughts=str(res.get("thoughts") or "").strip(),
            model_used=str(res.get("model") or model_id),
            provider_used="antigravity",
            thinking_level=thinking_level.value,
            usage=res.get("usage") or {},
        )

    async def _call_external_provider(
        self,
        provider: ExternalProviderConfig,
        model_id: str,
        system_prompt: str,
        messages: list[dict[str, str]],
        thinking_level: ThinkingLevel,
        *,
        images: list[ImageAttachment] | None,
        temperature: float,
        max_tokens: int,
    ) -> ModelReply:
        """调用第三方外部 API（原生兼容 OpenAI / Anthropic / Gemini 三大标准格式）。"""
        if not provider.api_key:
            raise QuotaOrUnavailableError(f"第三方供应商 [{provider.name}] 尚未填写 API Key")

        session = await self._get_session()
        protocol = provider.protocol

        if protocol == "openai":
            url = provider.base_url
            if not url.endswith("/chat/completions"):
                url = f"{url}/v1/chat/completions" if not url.endswith("/v1") else f"{url}/chat/completions"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {provider.api_key}",
            }
            payload = build_openai_payload(
                model_id, messages, system_prompt, thinking_level, images,
                temperature=temperature, max_tokens=max_tokens,
            )
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await self._read_json_or_raise(resp, provider.name)
            text, thoughts, usage = parse_openai_response(data)

        elif protocol == "anthropic":
            url = provider.base_url
            if not url.endswith("/messages"):
                url = f"{url}/v1/messages" if not url.endswith("/v1") else f"{url}/messages"
            headers = {
                "Content-Type": "application/json",
                "x-api-key": provider.api_key,
                "anthropic-version": "2023-06-01",
            }
            payload = build_anthropic_payload(
                model_id, messages, system_prompt, thinking_level, images,
                temperature=temperature, max_tokens=max_tokens,
            )
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await self._read_json_or_raise(resp, provider.name)
            text, thoughts, usage = parse_anthropic_response(data)

        elif protocol == "gemini":
            base = provider.base_url.rstrip("/")
            if ":generateContent" in base:
                url = base
            else:
                url = f"{base}/v1beta/models/{model_id}:generateContent?key={provider.api_key}"
            headers = {"Content-Type": "application/json"}
            payload = build_gemini_payload(
                messages, system_prompt, thinking_level, images,
                temperature=temperature, max_tokens=max_tokens,
            )
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await self._read_json_or_raise(resp, provider.name)
            text, thoughts, usage = parse_gemini_response(data)

        else:
            raise ValueError(f"不支持的第三方 API 协议：{protocol}")

        return ModelReply(
            text=text,
            thoughts=thoughts,
            model_used=model_id,
            provider_used=provider.id,
            thinking_level=thinking_level.value,
            usage=usage,
        )

    async def test_provider(self, provider_id: str) -> dict[str, Any]:
        """测试指定供应商（或 antigravity 本地通道）的连通性。"""
        started = time.perf_counter()
        try:
            if provider_id == "antigravity":
                _, model, effort = self.registry.get_active_selection("chat")
                reply = await self._call_antigravity_local(
                    model_id=model,
                    system_prompt="你是一个测试助手，请只回复 OK。",
                    messages=[{"role": "user", "content": "ping"}],
                    thinking_level=ThinkingLevel.MINIMAL,
                    images=None,
                    is_connection_test=True,
                )
                return {
                    "ok": True,
                    "provider": "antigravity",
                    "model": reply.model_used,
                    "latency_ms": int((time.perf_counter() - started) * 1000),
                    "preview": reply.text[:120],
                }

            prov = self.registry.get_provider(provider_id)
            if not prov:
                return {"ok": False, "error": f"未找到供应商：{provider_id}"}
            model = prov.default_model or (prov.models[0] if prov.models else "")
            if not model:
                return {"ok": False, "error": "该供应商尚未配置可用模型名"}
            reply = await self._call_external_provider(
                prov,
                model,
                "请只回复：连接成功",
                [{"role": "user", "content": "测试连通性"}],
                ThinkingLevel.OFF,
                images=None,
                temperature=0.2,
                max_tokens=64,
            )
            return {
                "ok": True,
                "provider": prov.id,
                "model": model,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "preview": reply.text[:120],
            }
        except Exception as exc:
            return {
                "ok": False,
                "provider": provider_id,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "error": str(exc),
            }

    async def fetch_provider_models(
        self,
        *,
        protocol: str,
        base_url: str,
        api_key: str,
    ) -> list[str]:
        """自动请求第三方供应商 /models 接口识别可用模型清单。"""
        proto = (protocol or "openai").strip().lower()
        base = (base_url or "").strip().rstrip("/")
        if not base:
            raise ValueError("请先填写 Base URL")
        if not api_key and proto in ("openai", "gemini"):
            raise ValueError("请先填写 API Key")

        session = await self._get_session()
        if proto == "openai":
            url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            async with session.get(url, headers=headers) as resp:
                data = await self._read_json_or_raise(resp, "OpenAI 模型列表")
            return parse_models_response("openai", data)

        if proto == "anthropic":
            url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
            headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
            try:
                async with session.get(url, headers=headers) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        parsed = parse_models_response("anthropic", data)
                        if parsed:
                            return parsed
            except Exception:
                pass
            return list(BUILTIN_ANTHROPIC_MODELS)

        if proto == "gemini":
            url = f"{base}/v1beta/models?key={api_key}"
            async with session.get(url) as resp:
                data = await self._read_json_or_raise(resp, "Gemini 模型列表")
            return parse_models_response("gemini", data)

        raise ValueError(f"暂不支持自动拉取 {proto} 协议的模型列表")

    async def fetch_antigravity_models(self) -> list[str]:
        """从 Sidecar 本地桥接拉取当前 Antigravity Connect 实际支持的模型清单。"""
        state = self._read_sidecar_state()
        if state and state.get("ls_ready"):
            bridge_url = str(state["bridge_url"]).rstrip("/")
            bridge_token = str(state["bridge_token"])
            session = await self._get_session()
            try:
                async with session.get(
                    f"{bridge_url}/models?probe=1",
                    headers={"X-GeminiGirl-Bridge-Token": bridge_token},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        models = [str(m).strip() for m in data.get("models") or [] if str(m).strip()]
                        if models:
                            return models
            except Exception as exc:
                logger.debug("通过 Sidecar 拉取 Antigravity 模型列表失败：%s", exc)
            cached = [str(m).strip() for m in state.get("available_models") or [] if str(m).strip()]
            if cached:
                return cached
        from gemini_girl.antigravity.model_registry import BUILTIN_ANTIGRAVITY_MODELS
        return [m.model_id for m in BUILTIN_ANTIGRAVITY_MODELS]

    def get_antigravity_diagnostics(self) -> dict[str, Any]:
        """精准检测本机 Sidecar 桥接、SDK Key 就绪度、Connect 环境变量与第三方备用通道数量。"""
        agy_cfg = self.config_mgr.get_section("antigravity")
        sdk_installed = importlib.util.find_spec("google.antigravity") is not None
        sdk_key_present = has_sdk_auth(agy_cfg)
        sdk_ready = sdk_installed and sdk_key_present

        sidecar = self._read_sidecar_state()
        sidecar_ready = bool(sidecar and sidecar.get("ls_ready"))

        ls_addr = str(agy_cfg.get("ls_address") or os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        csrf = str(agy_cfg.get("csrf_token") or os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        ls_configured = bool(ls_addr and csrf)

        external_ready = [p for p in self.registry.list_providers() if p.enabled and p.api_key]
        return {
            "sidecar_ready": sidecar_ready,
            "sidecar_url": (sidecar or {}).get("bridge_url", ""),
            "sdk_installed": sdk_installed,
            "sdk_ready": sdk_ready,
            "ls_configured": ls_configured,
            "ls_address": ls_addr or (sidecar or {}).get("ls_address", ""),
            "local_ready": sidecar_ready or ls_configured or sdk_ready,
            "external_ready_count": len(external_ready),
        }

    @staticmethod
    async def _read_json_or_raise(resp: aiohttp.ClientResponse, provider_name: str) -> dict[str, Any]:
        text = await resp.text()
        if resp.status in (402, 429, 503):
            raise QuotaOrUnavailableError(f"[{provider_name}] 额度不足或限流（HTTP {resp.status}）：{text[:240]}")
        if resp.status >= 400:
            raise RuntimeError(f"[{provider_name}] 接口请求失败（HTTP {resp.status}）：{text[:300]}")
        try:
            import json
            return json.loads(text)
        except Exception as exc:
            raise RuntimeError(f"[{provider_name}] 返回了非 JSON 数据：{text[:200]}") from exc

    @staticmethod
    def _flatten_messages_for_prompt(
        messages: list[dict[str, str]],
        images: list[ImageAttachment] | None,
    ) -> str:
        lines: list[str] = []
        for msg in messages[-12:]:
            role_label = "主人" if msg.get("role") == "user" else "星璃"
            lines.append(f"{role_label}: {msg.get('content', '')}")
        if images:
            lines.append(f"[本轮附带 {len(images)} 张图片]")
        return "\n".join(lines)
