"""第三方标准协议请求体构造与响应解析器（纯函数模块，零网络副作用）。

支持三大主流 API 接收格式：
1. OpenAI Chat Completions (/v1/chat/completions)
2. Anthropic Messages (/v1/messages)
3. Google Gemini REST API (generateContent)

重点处理五档思考等级（ThinkingLevel）参数转换与多模态图片（Base64）注入。
"""

from __future__ import annotations

from typing import Any

from gemini_girl.core.models import ImageAttachment, ThinkingLevel


# Anthropic 思考等级对应的预算 Token 数
ANTHROPIC_THINKING_BUDGETS: dict[ThinkingLevel, int] = {
    ThinkingLevel.LOW: 2048,
    ThinkingLevel.MEDIUM: 8192,
    ThinkingLevel.HIGH: 16384,
    ThinkingLevel.MAX: 32768,
}

# Gemini REST 思考等级对应的思维预算与层级名称
GEMINI_THINKING_BUDGETS: dict[ThinkingLevel, int] = {
    ThinkingLevel.OFF: 0,
    ThinkingLevel.MINIMAL: 512,
    ThinkingLevel.LOW: 2048,
    ThinkingLevel.MEDIUM: 8192,
    ThinkingLevel.HIGH: 16384,
    ThinkingLevel.MAX: 24576,
}


def build_openai_payload(
    model: str,
    messages: list[dict[str, str]],
    system_prompt: str,
    thinking_level: ThinkingLevel,
    images: list[ImageAttachment] | None = None,
    *,
    temperature: float = 0.8,
    max_tokens: int = 2048,
) -> dict[str, Any]:
    """构造 OpenAI Chat Completions 标准请求体。"""
    api_messages: list[dict[str, Any]] = []
    if system_prompt:
        api_messages.append({"role": "system", "content": system_prompt})

    last_user_idx = -1
    for idx, msg in enumerate(messages):
        if msg.get("role") == "user":
            last_user_idx = idx

    for idx, msg in enumerate(messages):
        role = msg.get("role", "user")
        content = msg.get("content", "")
        if idx == last_user_idx and images:
            parts: list[dict[str, Any]] = [{"type": "text", "text": content}]
            for img in images:
                if img.base64_data:
                    parts.append({
                        "type": "image_url",
                        "image_url": {"url": f"data:{img.mime_type};base64,{img.base64_data}"},
                    })
            api_messages.append({"role": role, "content": parts})
        else:
            api_messages.append({"role": role, "content": content})

    payload: dict[str, Any] = {
        "model": model,
        "messages": api_messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }

    # OpenAI 标准 reasoning_effort 仅支持 low / medium / high（minimal 映射 low，max 映射 high）
    effort_map = {
        ThinkingLevel.MINIMAL: "low",
        ThinkingLevel.LOW: "low",
        ThinkingLevel.MEDIUM: "medium",
        ThinkingLevel.HIGH: "high",
        ThinkingLevel.MAX: "high",
    }
    if thinking_level in effort_map:
        payload["reasoning_effort"] = effort_map[thinking_level]

    return payload


def parse_openai_response(data: dict[str, Any]) -> tuple[str, str, dict[str, int]]:
    """解析 OpenAI 兼容接口返回的正文、思考内容与 Token 用量。"""
    choices = data.get("choices") or []
    if not choices:
        raise ValueError(f"OpenAI 响应缺少 choices 字段：{data}")
    message = choices[0].get("message") or {}
    raw_content = message.get("content")
    if isinstance(raw_content, list):
        text = "".join(
            part.get("text", "") for part in raw_content if isinstance(part, dict)
        ).strip()
    else:
        text = str(raw_content or "").strip()

    thoughts = str(message.get("reasoning_content") or message.get("reasoning") or "").strip()
    usage_raw = data.get("usage") or {}
    usage = {
        "input_tokens": int(usage_raw.get("prompt_tokens") or 0),
        "output_tokens": int(usage_raw.get("completion_tokens") or 0),
    }
    return text, thoughts, usage


def build_anthropic_payload(
    model: str,
    messages: list[dict[str, str]],
    system_prompt: str,
    thinking_level: ThinkingLevel,
    images: list[ImageAttachment] | None = None,
    *,
    temperature: float = 0.8,
    max_tokens: int = 2048,
) -> dict[str, Any]:
    """构造 Anthropic Messages (/v1/messages) 标准请求体。"""
    api_messages: list[dict[str, Any]] = []
    last_user_idx = -1
    for idx, msg in enumerate(messages):
        if msg.get("role") == "user":
            last_user_idx = idx

    for idx, msg in enumerate(messages):
        role = "assistant" if msg.get("role") == "assistant" else "user"
        content = msg.get("content", "")
        if idx == last_user_idx and images:
            blocks: list[dict[str, Any]] = []
            for img in images:
                if img.base64_data:
                    blocks.append({
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": img.mime_type,
                            "data": img.base64_data,
                        },
                    })
            blocks.append({"type": "text", "text": content})
            api_messages.append({"role": role, "content": blocks})
        else:
            api_messages.append({"role": role, "content": content})

    payload: dict[str, Any] = {
        "model": model,
        "messages": api_messages,
        "max_tokens": max_tokens,
    }
    if system_prompt:
        payload["system"] = system_prompt

    budget = ANTHROPIC_THINKING_BUDGETS.get(thinking_level)
    if budget:
        # Anthropic 协议强制要求开启 thinking 时 max_tokens 必须大于 budget_tokens，且不能传自定义 temperature
        payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        if payload["max_tokens"] <= budget:
            payload["max_tokens"] = budget + 2048
    else:
        payload["temperature"] = temperature

    return payload


def parse_anthropic_response(data: dict[str, Any]) -> tuple[str, str, dict[str, int]]:
    """解析 Anthropic Messages 返回的思考块、文本块与用量统计。"""
    blocks = data.get("content") or []
    text_parts: list[str] = []
    thought_parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "thinking":
            thought_parts.append(str(block.get("thinking") or ""))
        elif btype == "text":
            text_parts.append(str(block.get("text") or ""))

    usage_raw = data.get("usage") or {}
    usage = {
        "input_tokens": int(usage_raw.get("input_tokens") or 0),
        "output_tokens": int(usage_raw.get("output_tokens") or 0),
        "cached_tokens": int(usage_raw.get("cache_read_input_tokens") or 0),
    }
    return "".join(text_parts).strip(), "\n".join(thought_parts).strip(), usage


def build_gemini_payload(
    messages: list[dict[str, str]],
    system_prompt: str,
    thinking_level: ThinkingLevel,
    images: list[ImageAttachment] | None = None,
    *,
    temperature: float = 0.8,
    max_tokens: int = 2048,
) -> dict[str, Any]:
    """构造 Google Gemini REST (generateContent) 标准请求体。"""
    contents: list[dict[str, Any]] = []
    last_user_idx = -1
    for idx, msg in enumerate(messages):
        if msg.get("role") == "user":
            last_user_idx = idx

    for idx, msg in enumerate(messages):
        role = "model" if msg.get("role") == "assistant" else "user"
        parts: list[dict[str, Any]] = [{"text": msg.get("content", "")}]
        if idx == last_user_idx and images:
            for img in images:
                if img.base64_data:
                    parts.append({
                        "inlineData": {
                            "mimeType": img.mime_type,
                            "data": img.base64_data,
                        }
                    })
        contents.append({"role": role, "parts": parts})

    budget = GEMINI_THINKING_BUDGETS.get(thinking_level, 8192)
    gen_config: dict[str, Any] = {
        "temperature": temperature,
        "maxOutputTokens": max_tokens,
        "thinkingConfig": {
            "thinkingBudget": budget,
            "includeThoughts": budget > 0,
        },
    }

    payload: dict[str, Any] = {
        "contents": contents,
        "generationConfig": gen_config,
    }
    if system_prompt:
        payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
    return payload


def parse_gemini_response(data: dict[str, Any]) -> tuple[str, str, dict[str, int]]:
    """解析 Gemini REST generateContent 返回的思考部分、正文部分与用量统计。"""
    candidates = data.get("candidates") or []
    if not candidates:
        raise ValueError(f"Gemini 响应缺少 candidates 字段：{data}")
    content = (candidates[0].get("content") or {})
    parts = content.get("parts") or []
    text_parts: list[str] = []
    thought_parts: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought"):
            thought_parts.append(str(part.get("text") or ""))
        elif "text" in part:
            text_parts.append(str(part.get("text") or ""))

    usage_raw = data.get("usageMetadata") or {}
    usage = {
        "input_tokens": int(usage_raw.get("promptTokenCount") or 0),
        "output_tokens": int(usage_raw.get("candidatesTokenCount") or 0),
        "thoughts_tokens": int(usage_raw.get("thoughtsTokenCount") or 0),
        "cached_tokens": int(usage_raw.get("cachedContentTokenCount") or 0),
    }
    return "".join(text_parts).strip(), "\n".join(thought_parts).strip(), usage
