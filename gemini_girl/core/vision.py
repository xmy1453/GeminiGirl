"""多模态图片识别预处理与视觉降级转述模块。

使用 Pillow 将任意平台入站图片安全缩放（最大边 1280px）并统一编码为轻量 JPEG Base64，
防止超大原图撑爆请求体；当主对话模型不支持视觉时，自动调用独立视觉模型生成描述。
"""

from __future__ import annotations

import base64
from io import BytesIO
import ipaddress
import logging
from typing import Any
from urllib.parse import urlparse

import aiohttp
from PIL import Image

from gemini_girl.antigravity.connector import UnifiedModelGateway
from gemini_girl.core.models import ImageAttachment
from gemini_girl.core.runtime_logs import redact_runtime_message


logger = logging.getLogger("gemini_girl.vision")

MAX_RAW_IMAGE_BYTES = 10 * 1024 * 1024  # 单张入站图片上限 10MB
MAX_IMAGE_EDGE = 1280                   # 缩放最大边长


def is_safe_image_url(url: str) -> bool:
    """基础 SSRF 防护：拦截云厂商元数据内网地址，允许公网与已配置本机协议端地址。"""
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        if host in ("169.254.169.254", "metadata.google.internal"):
            return False
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_link_local:
                return False
        except ValueError:
            pass
        return True
    except Exception:
        return False


def prepare_image_from_bytes(
    raw_bytes: bytes,
    *,
    source_url: str = "",
    max_edge: int = MAX_IMAGE_EDGE,
) -> ImageAttachment:
    """使用 Pillow 校验、缩放并转码图片字节为标准 JPEG ImageAttachment。"""
    if not raw_bytes:
        raise ValueError("图片数据为空")
    if len(raw_bytes) > MAX_RAW_IMAGE_BYTES:
        raise ValueError("图片体积超过 10MB 限制")

    with Image.open(BytesIO(raw_bytes)) as img:
        if img.mode not in ("RGB", "L"):
            # 处理 RGBA / P 透明通道，统一铺白底转 RGB
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            rgb_img = bg
        else:
            rgb_img = img.convert("RGB")

        w, h = rgb_img.size
        if max(w, h) > max_edge:
            rgb_img.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
            w, h = rgb_img.size

        buf = BytesIO()
        rgb_img.save(buf, format="JPEG", quality=85, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    return ImageAttachment(
        mime_type="image/jpeg",
        base64_data=b64,
        source_url=source_url,
        width=w,
        height=h,
    )


async def download_and_prepare_image(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
) -> ImageAttachment | None:
    """异步下载远程图片并完成 Pillow 预处理，失败时安全返回 None。"""
    if not is_safe_image_url(url):
        logger.warning("拦截不安全的图片下载 URL：%s", url)
        return None
    try:
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers or {}, proxy=proxy or None) as resp:
                if resp.status >= 400:
                    return None
                data = await resp.read()
        return prepare_image_from_bytes(data, source_url=url)
    except Exception as exc:
        logger.warning("图片下载或预处理失败：%s", exc)
        return None


async def describe_images_fallback(
    gateway: UnifiedModelGateway,
    images: list[ImageAttachment],
    *, question: str = "", route: str | None = None, model: str | None = None,
) -> list[str]:
    """当主模型不支持多模态识图时，调用辅助视觉模型生成中文画面描述。"""
    if not images:
        return []
    try:
        reply = await gateway.generate(
            "你是一个精准的视觉观察助手。请用简洁自然的中文描述图片中的人物、场景、情绪与关键文字内容。",
            [{"role": "user", "content": question or "请描述我发送的图片。"}],
            images=images,
            task_kind="vision", route=route, model=model,
            temperature=0.2,
            max_tokens=512,
        )
        text = reply.text.strip()
        if not text:
            raise RuntimeError("识图模型返回空结果")
        return [text]
    except Exception as exc:
        safe_error = redact_runtime_message(str(exc), gateway.config_mgr.get_all())
        logger.warning("辅助识图降级调用失败：%s", safe_error)
        raise RuntimeError(f"识图模型调用失败：{safe_error}") from exc
