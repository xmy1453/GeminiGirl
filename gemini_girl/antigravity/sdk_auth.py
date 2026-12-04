"""Authentication readiness helpers for the standalone Antigravity SDK."""

from __future__ import annotations

import os
from typing import Mapping


def get_api_key(config: Mapping[str, object]) -> str | None:
    """Return an explicitly configured Gemini API key, if present."""
    value = config.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    return str(value).strip() or None if value else None


def vertex_auth_requested() -> bool:
    """Whether the SDK has been explicitly told to use Vertex/Enterprise auth."""
    truthy = {"1", "true", "yes", "on"}
    return any(
        os.environ.get(name, "").strip().lower() in truthy
        for name in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE")
    )


def has_sdk_auth(config: Mapping[str, object]) -> bool:
    return bool(get_api_key(config) or vertex_auth_requested())


def missing_auth_message(capability: str) -> str:
    return (
        f"无法通过独立 google-antigravity SDK 调用{capability}：该 SDK 需要 Gemini API Key "
        "或已配置的 Vertex AI/Enterprise ADC。Antigravity 客户端登录态与独立 SDK 凭据不同，"
        "不会自动成为 SDK 凭据。可切换到 auto 使用本机 CLI 处理图片，或配置独立 SDK 凭据。"
    )
