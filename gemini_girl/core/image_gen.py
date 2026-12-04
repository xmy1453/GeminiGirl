"""独立生图模型（Image Generation）多协议适配器与服务。

支持三种主流生图 API 格式：
1. openai_images：兼容 OpenAI Images API (/v1/images/generations)，适用于 DALL-E 3、GPT-Image-1、SiliconFlow Flux/Kolors、NewAPI 等；
2. gemini_image：兼容 Google Gemini 原生生图模型（generateContent + responseModalities: ["TEXT", "IMAGE"]）；
3. sd_webui：兼容本地 Stable Diffusion WebUI / Forge (/sdapi/v1/txt2img)。
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any

import aiohttp

from gemini_girl.antigravity.model_registry import ImageProviderConfig, ModelRegistry
from gemini_girl.antigravity.sdk_auth import get_api_key, has_sdk_auth, missing_auth_message
from gemini_girl.core.config import AppConfigManager
from gemini_girl.core.models import ImageAttachment
from gemini_girl.core.runtime_logs import redact_runtime_message
from gemini_girl.core.vision import download_and_prepare_image, prepare_image_from_bytes

logger = logging.getLogger("gemini_girl.image_gen")


def build_openai_image_payload(model: str, prompt: str, size: str = "1024x1024") -> dict[str, Any]:
    """构造 OpenAI Images API (/v1/images/generations) 请求体。"""
    return {
        "model": model or "dall-e-3",
        "prompt": prompt,
        "n": 1,
        "size": size or "1024x1024",
    }


def parse_openai_image_response(data: dict[str, Any]) -> tuple[str, str]:
    """解析 OpenAI Images API 返回结果，返回 (base64_data, image_url)。"""
    items = data.get("data") or []
    if not items or not isinstance(items[0], dict):
        raise ValueError(f"生图接口返回数据为空：{data}")
    first = items[0]
    return str(first.get("b64_json") or "").strip(), str(first.get("url") or "").strip()


def build_gemini_image_payload(prompt: str) -> dict[str, Any]:
    """构造 Google Gemini 原生生图接口请求体。"""
    return {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseModalities": ["TEXT", "IMAGE"],
        },
    }


def parse_gemini_image_response(data: dict[str, Any]) -> str:
    """解析 Gemini 原生生图返回的 Base64 图片数据。"""
    candidates = data.get("candidates") or []
    if not candidates:
        raise ValueError(f"Gemini 生图未返回 candidates：{data}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    for part in parts:
        if not isinstance(part, dict):
            continue
        inline = part.get("inlineData") or part.get("inline_data")
        if isinstance(inline, dict) and inline.get("data"):
            return str(inline["data"]).strip()
    raise ValueError("Gemini 响应中未包含图片 inlineData")


def build_sd_webui_payload(
    prompt: str,
    negative_prompt: str = "",
    size: str = "1024x1024",
) -> dict[str, Any]:
    """构造本地 Stable Diffusion WebUI /sdapi/v1/txt2img 请求体。"""
    try:
        w_str, h_str = (size or "1024x1024").lower().split("x", 1)
        width, height = int(w_str), int(h_str)
    except Exception:
        width, height = 1024, 1024
    return {
        "prompt": prompt,
        "negative_prompt": negative_prompt,
        "width": width,
        "height": height,
        "steps": 24,
        "cfg_scale": 7.0,
    }


def parse_sd_webui_response(data: dict[str, Any]) -> str:
    """解析 SD WebUI 返回的 Base64 图片字符串。"""
    images = data.get("images") or []
    if not images:
        raise ValueError(f"SD WebUI 未返回图片数据：{data}")
    return str(images[0]).split(",", 1)[-1].strip()


class ImageGenerationService:
    """日常生图路由与显式独立生图供应商调用。"""

    def __init__(self, config_mgr: AppConfigManager, registry: ModelRegistry) -> None:
        self.config_mgr = config_mgr
        self.registry = registry

    async def generate_image(
        self,
        prompt: str,
        *,
        provider_id: str | None = None,
        size: str | None = None,
    ) -> ImageAttachment:
        """独立生图开启时走独立供应商，否则调用当前 Antigravity 主模型的原生生图工具。

        显式传入 provider_id 仅用于独立供应商连通测试，不受日常路由开关影响。
        """
        img_cfg = self.config_mgr.get_section("image_gen")
        prefix = str(img_cfg.get("style_prefix") or "").strip()
        full_prompt = f"{prefix}, {prompt}".strip(", ") if prefix else prompt.strip()
        target_size = size or str(img_cfg.get("default_size") or "1024x1024")
        neg = str(img_cfg.get("negative_prompt") or "").strip()

        if provider_id:
            prov = self.registry.get_image_provider(provider_id)
            if not prov:
                raise RuntimeError(f"找不到生图供应商：{provider_id}")
            if not prov.enabled:
                raise RuntimeError(f"生图供应商 [{prov.name}] 已停用")
            return await self._generate_with_provider(prov, full_prompt, target_size, neg)

        if img_cfg.get("enabled"):
            prov = self.registry.get_active_image_provider()
            if not prov:
                raise RuntimeError("已开启独立生图模型，但没有可用的生图供应商")
            return await self._generate_with_provider(prov, full_prompt, target_size, neg)

        route_id, model_id, _ = self.registry.get_active_selection("chat")
        if route_id != "antigravity":
            raise RuntimeError(
                f"当前主模型 {route_id}/{model_id} 没有可确认的原生生图接口；"
                "请启用并配置独立生图模型，或切换回 Antigravity 主模型。"
            )
        return await self._generate_with_antigravity(model_id, full_prompt, target_size)

    async def _generate_with_provider(
        self, prov: ImageProviderConfig, prompt: str, size: str, negative_prompt: str,
    ) -> ImageAttachment:

        timeout = aiohttp.ClientTimeout(total=120)
        logger.debug("正在调用生图供应商 %s（%s）", prov.id, prov.protocol)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                image = await self._dispatch_provider(session, prov, prompt, size, negative_prompt)
            except Exception as exc:
                logger.warning("生图供应商 %s 请求失败：%s", prov.id,
                               redact_runtime_message(str(exc), self.config_mgr.get_all()))
                raise
        logger.info("生图供应商 %s 返回图片（%d×%d）", prov.id, image.width, image.height)
        return image

    async def _generate_via_sidecar_or_ls(
        self,
        *,
        model_id: str,
        effort: str,
        prompt: str,
        size: str,
    ) -> ImageAttachment | None:
        """优先通过运行中的 Sidecar 桥接或本机 LS Connect 调用主模型原生生图工具。"""
        agy_cfg = self.config_mgr.get_section("antigravity")
        mute_notifications = bool(agy_cfg.get("mute_chat_notifications", True))
        draw_prompt = (
            f"请直接调用内置 generate_image 图片生成工具生成一张图片（不要只做文字描述）。\n"
            f"目标尺寸：{size}。\n图片描述：{prompt}"
        )

        # 1. 优先尝试 Sidecar 本地桥接
        state_file = self.config_mgr.data_dir / "sidecar_state.json"
        if state_file.exists():
            try:
                state = json.loads(state_file.read_text(encoding="utf-8"))
            except Exception:
                state = None
            if isinstance(state, dict) and state.get("ls_ready") and state.get("bridge_url") and state.get("bridge_token"):
                bridge_url = str(state["bridge_url"]).rstrip("/")
                bridge_token = str(state["bridge_token"])
                timeout = aiohttp.ClientTimeout(total=200)
                try:
                    async with aiohttp.ClientSession(timeout=timeout) as session:
                        async with session.post(
                            f"{bridge_url}/chat",
                            json={
                                "prompt_text": draw_prompt,
                                "model": model_id,
                                "thinking_level": effort,
                                "extract_image": True,
                                "poll_timeout_seconds": 180.0,
                                "archive_after": True,
                                "delete_after": True,
                                "mute_notifications": mute_notifications,
                            },
                            headers={"X-GeminiGirl-Bridge-Token": bridge_token},
                        ) as resp:
                            if resp.status not in (401, 503):
                                data = await resp.json()
                                if not data.get("ok"):
                                    raise RuntimeError(str(data.get("error") or "Sidecar 原生生图失败"))
                                img_info = data.get("image")
                                if isinstance(img_info, dict) and img_info.get("base64_data"):
                                    raw = base64.b64decode(str(img_info["base64_data"]), validate=True)
                                    return prepare_image_from_bytes(raw, source_url="antigravity://generated-image")
                                raise RuntimeError("Antigravity 主模型未生成可读取的图片；请确认当前账号支持原生生图，或开启独立生图供应商")
                except aiohttp.ClientError:
                    pass

        # 2. 尝试环境变量或手动配置的 LS Connect 接口
        ls_addr = str(agy_cfg.get("ls_address") or os.environ.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
        csrf = str(agy_cfg.get("csrf_token") or os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
        if ls_addr and csrf:
            from gemini_girl.sidecar_bridge import call_antigravity_conversation_service

            app_data_dir = str(
                os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
                or (Path.home() / ".gemini" / "antigravity")
            )
            timeout = aiohttp.ClientTimeout(total=200)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                res = await call_antigravity_conversation_service(
                    session,
                    ls_address=ls_addr,
                    csrf_token=csrf,
                    app_data_dir=app_data_dir,
                    prompt_text=draw_prompt,
                    model_id=model_id,
                    thinking_level=effort,
                    extract_image=True,
                    poll_timeout_seconds=180.0,
                    archive_after=True,
                    delete_after=True,
                    mute_notifications=mute_notifications,
                    title="GeminiGirl 原生生图",
                )
            img_info = res.get("image")
            if isinstance(img_info, dict) and img_info.get("base64_data"):
                raw = base64.b64decode(str(img_info["base64_data"]), validate=True)
                return prepare_image_from_bytes(raw, source_url="antigravity://generated-image")
            raise RuntimeError("Antigravity 主模型未生成可读取的图片；请确认当前账号支持原生生图，或开启独立生图供应商")

        return None

    async def _generate_with_antigravity(self, model_id: str, prompt: str, size: str) -> ImageAttachment:
        """在本次请求专属的临时工作区内调用主模型的原生图片工具。"""
        if self.config_mgr.get_section("antigravity").get("connection_mode") != "sdk":
            effort = self.registry.get_active_selection("chat")[2]
            sidecar_img = await self._generate_via_sidecar_or_ls(
                model_id=model_id,
                effort=effort.value,
                prompt=prompt,
                size=size,
            )
            if sidecar_img is not None:
                return sidecar_img
            from gemini_girl.antigravity import native_media
            raw = await native_media.draw(model_id, effort.value, prompt, size)
            return prepare_image_from_bytes(raw, source_url="antigravity://generated-image")
        try:
            from google.antigravity import Agent, types
            from google.antigravity.connections.local import LocalAgentConfig
        except ImportError as exc:
            raise RuntimeError("当前环境没有可用的 Antigravity 原生生图 SDK，请更新插件运行环境") from exc

        agy_cfg = self.config_mgr.get_section("antigravity")
        if not has_sdk_auth(agy_cfg):
            raise RuntimeError(missing_auth_message("主模型原生生图"))
        api_key = get_api_key(agy_cfg)
        with tempfile.TemporaryDirectory(prefix="geminigirl-image-") as workspace:
            try:
                config_kwargs: dict[str, Any] = {
                    "system_instructions": (
                        "你是图像生成助手。请使用内置 generate_image 工具生成用户要求的图片。"
                        "不要只描述图片，也不要读写与本次生成无关的文件。"
                    ),
                    "model": model_id,
                    "workspaces": [workspace],
                    "capabilities": types.CapabilitiesConfig(
                        enabled_tools=[types.BuiltinTools.GENERATE_IMAGE],
                        enable_subagents=False,
                    ),
                }
                if api_key:
                    from google.antigravity.types import GeminiAPIEndpoint, ModelTarget, ModelType

                    config_kwargs.pop("model")
                    config_kwargs["models"] = [
                        ModelTarget(
                            name=model_id,
                            types=[ModelType.TEXT],
                            endpoint=GeminiAPIEndpoint(api_key=api_key),
                        )
                    ]
                config = LocalAgentConfig(**config_kwargs)
                async with Agent(config) as agent:
                    response = await agent.chat(
                        f"生成图片：{prompt}\n目标尺寸：{size}。请直接调用图片生成工具，并将生成的图片文件保存在当前工作区。"
                    )
                    async for _ in response:
                        pass
            except Exception as exc:
                safe_error = redact_runtime_message(str(exc), self.config_mgr.get_all())
                logger.warning("Antigravity 主模型原生生图失败：%s", safe_error)
                raise RuntimeError(f"Antigravity 主模型生图失败：{safe_error}") from exc

            root = Path(workspace).resolve()
            candidates: list[Path] = []
            for path in root.rglob("*"):
                if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                    continue
                try:
                    resolved = path.resolve(strict=True)
                    resolved.relative_to(root)
                    if resolved.is_file() and resolved.stat().st_size <= 10 * 1024 * 1024:
                        candidates.append(resolved)
                except (OSError, ValueError):
                    continue
            if not candidates:
                raise RuntimeError("主模型没有在本次生图工作区中生成可用图片；请确认 Antigravity 原生生图功能可用")
            output = max(candidates, key=lambda p: p.stat().st_mtime_ns)
            return prepare_image_from_bytes(output.read_bytes(), source_url="antigravity://generated-image")

    async def _dispatch_provider(
        self,
        session: aiohttp.ClientSession,
        prov: ImageProviderConfig,
        prompt: str,
        size: str,
        negative_prompt: str,
    ) -> ImageAttachment:
        model = prov.default_model or (prov.models[0] if prov.models else "")
        protocol = prov.protocol

        if protocol == "openai_images":
            if not prov.api_key:
                raise RuntimeError(f"生图供应商 [{prov.name}] 未填写 API Key")
            url = prov.base_url
            if not url.endswith("/images/generations"):
                url = f"{url}/v1/images/generations" if not url.endswith("/v1") else f"{url}/images/generations"
            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {prov.api_key}"}
            payload = build_openai_image_payload(model, prompt, size)
            async with session.post(url, json=payload, headers=headers) as resp:
                data = await self._read_json(resp, prov.name)
            b64, img_url = parse_openai_image_response(data)
            if b64:
                return prepare_image_from_bytes(base64.b64decode(b64), source_url=url)
            if img_url:
                att = await download_and_prepare_image(img_url)
                if att:
                    return att
            raise RuntimeError("生图接口未返回有效的图片数据或 URL")

        if protocol == "gemini_image":
            if not prov.api_key:
                raise RuntimeError(f"生图供应商 [{prov.name}] 未填写 API Key")
            model_id = model or "gemini-2.5-flash-image"
            url = prov.base_url
            if not url.endswith(":generateContent"):
                base = url if url.endswith(("/v1", "/v1beta")) else f"{url}/v1beta"
                url = f"{base}/models/{model_id.removeprefix('models/')}:generateContent"
            payload = build_gemini_image_payload(prompt)
            async with session.post(url, json=payload, headers={"x-goog-api-key": prov.api_key}) as resp:
                data = await self._read_json(resp, prov.name)
            b64 = parse_gemini_image_response(data)
            return prepare_image_from_bytes(base64.b64decode(b64), source_url=url)

        if protocol == "sd_webui":
            url = prov.base_url
            if not url.endswith("/txt2img"):
                url = f"{url}/sdapi/v1/txt2img"
            payload = build_sd_webui_payload(prompt, negative_prompt=negative_prompt, size=size)
            async with session.post(url, json=payload, headers={"Content-Type": "application/json"}) as resp:
                data = await self._read_json(resp, prov.name)
            b64 = parse_sd_webui_response(data)
            return prepare_image_from_bytes(base64.b64decode(b64), source_url=url)

        raise ValueError(f"不支持的生图协议：{protocol}")

    async def test_provider(self, provider_id: str) -> dict[str, Any]:
        """测试指定生图供应商连通性并生成一张预览小图。"""
        started = time.perf_counter()
        try:
            att = await self.generate_image(
                "a cute anime girl smiling under warm starry night sky, soft illustration",
                provider_id=provider_id,
                size="1024x1024",
            )
            return {
                "ok": True,
                "provider_id": provider_id,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "image_base64": f"data:{att.mime_type};base64,{att.base64_data}",
                "width": att.width,
                "height": att.height,
            }
        except Exception as exc:
            return {
                "ok": False,
                "provider_id": provider_id,
                "latency_ms": int((time.perf_counter() - started) * 1000),
                "error": str(exc),
            }

    @staticmethod
    async def _read_json(resp: aiohttp.ClientResponse, name: str) -> dict[str, Any]:
        text = await resp.text()
        if resp.status >= 400:
            raise RuntimeError(f"[{name}] 生图请求失败（HTTP {resp.status}）：{text[:260]}")
        import json
        return json.loads(text)
