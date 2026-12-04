"""核心领域数据模型定义模块。

本模块定义跨平台消息、图像附件、思考等级枚举与模型统一返回体，
严格保持平台无关性，确保核心业务层不反向依赖任何具体聊天软件 SDK。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class ThinkingLevel(str, Enum):
    """模型思考等级标准枚举（对应 Antigravity 及各大模型推理深度）。"""

    OFF = "off"          # 关闭思考（极速直出）
    MINIMAL = "minimal"  # 极简思考（轻量推理）
    LOW = "low"          # 轻量思考
    MEDIUM = "medium"    # 均衡思考（推荐日常陪伴）
    HIGH = "high"        # 深度思考
    MAX = "max"          # 极限推演（复杂规划/深度共情）

    @classmethod
    def parse(cls, value: str | None, default: "ThinkingLevel" = None) -> "ThinkingLevel":
        """将用户输入或配置字符串宽容解析为标准思考等级枚举。"""
        fallback = default or cls.MEDIUM
        if not value:
            return fallback
        cleaned = str(value).strip().lower()
        aliases = {
            "none": cls.OFF,
            "close": cls.OFF,
            "关闭": cls.OFF,
            "极简": cls.MINIMAL,
            "min": cls.MINIMAL,
            "低": cls.LOW,
            "中": cls.MEDIUM,
            "高": cls.HIGH,
            "最高": cls.MAX,
            "极限": cls.MAX,
            "xhigh": cls.MAX,
        }
        if cleaned in aliases:
            return aliases[cleaned]
        try:
            return cls(cleaned)
        except ValueError:
            return fallback


@dataclass(slots=True)
class ImageAttachment:
    """标准化多模态图片附件模型（所有入站图片经 Pillow 预处理后统一为本格式）。"""

    mime_type: str = "image/jpeg"       # 图片 MIME 类型（如 image/jpeg、image/png）
    base64_data: str = ""               # 去掉 data URI 前缀后的纯 Base64 编码字符串
    source_url: str = ""                # 原始来源 URL（如有）
    width: int = 0                      # 缩放后宽度（像素）
    height: int = 0                     # 缩放后高度（像素）
    caption: str = ""                   # 当主模型不支持视觉时由辅助视觉模型生成的转述说明


@dataclass(slots=True)
class UnifiedMessage:
    """平台无关的标准化入站消息事件。"""

    event_id: str                                         # 平台消息唯一标识（用于去重与引用回复）
    platform: str                                         # 平台标识：qq / wechat / telegram / discord / feishu / web
    account_id: str                                       # 接收消息的 Bot 实例或账号标识
    chat_id: str                                          # 会话窗口 ID（私聊为用户 ID，群聊为群/频道 ID）
    chat_type: str                                        # 会话类型："private"（私聊）或 "group"（群聊）
    sender_id: str                                        # 发送者原生用户 ID
    sender_name: str                                      # 发送者昵称（仅作展示，不作权限凭证）
    text: str                                             # 清洗后的纯文本内容
    images: list[ImageAttachment] = field(default_factory=list)  # 附带图片列表
    is_mentioned: bool = False                            # 群聊中是否明确 @ 或提及本机器人
    reply_to_id: str = ""                                 # 被引用的消息 ID
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))  # 消息时间（UTC）
    raw_meta: dict[str, Any] = field(default_factory=dict)       # 平台透传附加元数据


@dataclass(slots=True)
class OutboundMessage:
    """标准化出站消息对象（由核心管线生成，交由各平台适配器投递）。"""

    text: str = ""                                        # 待发送文本正文（已分段与清洗）
    images: list[ImageAttachment] = field(default_factory=list)  # 附带图片
    audio_path: str = ""                                  # 可选 Edge-TTS 生成的语音文件本地路径
    reply_to_id: str = ""                                 # 可选引用回复的原消息 ID


@dataclass(slots=True)
class ModelReply:
    """统一大模型生成响应对象，屏蔽本地 Antigravity 与第三方 API 的协议差异。"""

    text: str                                             # 模型最终回复正文
    thoughts: str = ""                                    # 内部思考过程（若后端返回且支持）
    model_used: str = ""                                  # 实际执行本次生成的模型 ID
    provider_used: str = "antigravity"                    # 实际执行供应商（antigravity 或第三方供应商 ID）
    thinking_level: str = ThinkingLevel.MEDIUM.value      # 本次使用的思考等级
    usage: dict[str, int] = field(default_factory=dict)   # Token 统计（input/output/thoughts/cached）
    latency_ms: int = 0                                   # 本次生成总耗时（毫秒）
    fallback_from: str = ""                               # 若触发额度/故障降级，记录原主通道名称
