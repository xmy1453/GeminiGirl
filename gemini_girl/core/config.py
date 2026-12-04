"""全局配置加载、热更新、持久化与安全脱敏管理模块。

所有敏感凭据（API Key、Bot Token、App Secret、SESSDATA）均仅保存在本地数据目录的
config.json 中，并在对外输出到面板或日志时自动执行掩码脱敏。
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import secrets
import threading
from typing import Any


# 敏感字段关键词集合，用于导出展示时自动脱敏
SENSITIVE_KEYS = frozenset({
    "api_key", "gemini_api_key", "token", "bot_token", "access_token", "app_secret",
    "secret", "client_secret", "webui_token", "password", "login_password",
    "encoding_aes_key", "sessdata", "bili_jct", "csrf_token",
    "gewechat_token", "wecom_secret", "wecom_token", "wecom_encoding_aes_key",
    "verification_token", "encrypt_key", "admin_token", "callback_token", "bind_code",
})


def build_default_config() -> dict[str, Any]:
    """构建带完整默认值的 GeminiGirl 全局配置字典。"""
    return {
        "antigravity": {
            # 本地连接模式：auto（文本优先 Sidecar，图片走本地 CLI）/ sdk / ls
            "connection_mode": "auto",
            # 前台陪伴主模型与思考等级
            "default_model": "gemini-4-carbon",
            "default_thinking_level": "medium",
            # 后台轻量任务模型（用于自动记忆提取、每日反思、主动聊天判断，极省额度）
            "bg_model": "gemini-3-flash",
            "bg_thinking_level": "low",
            # 当主模型不支持视觉时的独立辅助识图模型
            "vision_model": "gemini-4-carbon",
            # 是否在聊天或试聊窗口展示折叠思考摘要
            "show_thoughts_summary": False,
            # 是否关闭与机器人聊天时电脑右下角 Antigravity 显示的通知（仅控制本插件创建的会话，不影响其他项目）
            "mute_chat_notifications": True,
            # 本地 Antigravity Language Server 地址与 CSRF（留空则自动通过官方 Sidecar 或环境变量获取）
            "ls_address": "",
            "csrf_token": "",
            # 可选：独立 google-antigravity SDK 直连需 Gemini API Key；桌面端 Sidecar 登录态不等于 SDK API 凭据
            "gemini_api_key": "",
        },
        # 第三方外部 API 供应商列表（支持 openai / anthropic / gemini 三种标准格式）
        "external_providers": [],
        "fallback": {
            # 当前激活路由："antigravity" 表示使用本地 Antigravity；也可设为第三方供应商 ID
            "active_route": "antigravity",
            # 当 Antigravity / Gemini 触发额度限制（429/Quota）时，是否自动降级到已启用的第三方 API
            "auto_fallback_on_quota": True,
        },
        "master": {
            # 一次性认领主人身份口令（首次私聊发送 /bind <口令> 即可绑定为主人）
            "bind_code": secrets.token_hex(4).upper(),
            # 默认主动聊天投递通道（如 qq / telegram / discord / feishu / wechat）
            "default_proactive_channel": "",
            "default_proactive_chat_id": "",
        },
        "channels": {
            "qq_official": {
                "enabled": False,
                "mode": "websocket",       # websocket（官方 WSS 网关）或 webhook（HTTP 回调 + Ed25519 校验）
                "app_id": "",
                "client_secret": "",
                "sandbox": False,
                "intents": (1 << 25) | (1 << 30) | (1 << 12),
                "webhook_host": "127.0.0.1",
                "webhook_port": 8768,
                "webhook_path": "/webhook/qq_official",
                "allow_groups": [],
            },
            "qq": {
                "enabled": False,
                "mode": "forward_ws",       # forward_ws（连 NapCat）或 reverse_ws（等待协议端连入）
                "ws_url": "ws://127.0.0.1:3001",
                "reverse_host": "127.0.0.1",
                "reverse_port": 8766,
                "access_token": "",
                "webui_url": "http://127.0.0.1:6099",
                "webui_token": "",
                "login_qq": "",
                "allow_groups": [],         # 允许响应的 QQ 群号白名单（留空表示群内需 @ 才响应）
            },
            "wechat": {
                "enabled": False,
                "mode": "gewechat",         # gewechat（个人微信协议网关）或 wecom（企业微信自建应用）
                "gewechat_base_url": "http://127.0.0.1:2531/v2/api",
                "gewechat_token": "",
                "gewechat_app_id": "",
                "webhook_host": "127.0.0.1",
                "webhook_port": 8769,
                "callback_url": "",
                "callback_token": "",
                "wecom_corp_id": "",
                "wecom_agent_id": "",
                "wecom_secret": "",
                "wecom_token": "",
                "wecom_encoding_aes_key": "",
            },
            "telegram": {
                "enabled": False,
                "bot_token": "",
                "proxy": "",                # 可选 HTTP 代理，如 http://127.0.0.1:7890
                "poll_timeout": 30,
            },
            "discord": {
                "enabled": False,
                "bot_token": "",
                "proxy": "",
                "allow_dm": True,
                "allow_guilds": True,
            },
            "feishu": {
                "enabled": False,
                "mode": "websocket",        # websocket（官方长连接免公网）或 webhook
                "app_id": "",
                "app_secret": "",
                "verification_token": "",
                "encrypt_key": "",
            },
        },
        "memory": {
            "enabled": True,
            "auto_extract_enabled": True,
            "extract_every_turns": 6,       # 每累计多少轮对话触发一次后台自动记忆提取
            "recall_limit": 6,              # 每轮检索注入的相关记忆最大条数
            "min_confidence": 0.65,         # 自动记忆写入最低置信度阈值
        },
        "persona": {
            "active_persona_id": "default_xingli",
            "debounce_seconds": 2.0,        # 私聊连续输入防抖窗口（秒）
            "debounce_max_wait": 8.0,       # 防抖单轮最长等待上限（秒）
            "enable_segmentation": True,    # 是否启用引文保护智能分段发送
            "max_bubbles": 4,               # 单轮最多拆分气泡数
            "local_skill_dirs": [],         # 用户挂载的额外本地 Skills 目录列表
        },
        "proactive": {
            "enabled": True,                # 主动聊天总开关
            "frequency_preset": "balanced", # 预设档位：off / low / balanced / high / custom
            "min_interval_minutes": 120,    # 两次主动聊天最小间隔（分钟）
            "min_idle_minutes": 45,         # 要求主人空闲多久后才允许主动开口（分钟）
            "max_daily_contacts": 4,        # 每日主动联系上限
            "max_unanswered_streak": 2,     # 连续几次未回后暂停主动（防打扰退避）
            "closing_grace_minutes": 90,    # 互道晚安/再见后的静默宽限期（分钟）
            "quiet_enabled": True,          # 是否启用夜间免打扰时段
            "quiet_start": "23:30",
            "quiet_end": "08:00",
            "pause_until": "",              # ISO 时间戳：临时暂停主动聊天直到该时刻
            "morning_greeting_window": "07:30-09:30",
            "noon_greeting_window": "12:00-13:30",
            "evening_greeting_window": "21:00-22:45",
        },
        "bilibili_live": {
            "enabled": False,
            "room_ids": [],                 # 监听的 B 站直播间号列表
            "sessdata": "",                 # 可选 B 站 SESSDATA Cookie（用于获取完整用户昵称）
            "notify_on_live_start": True,   # 主播开播时是否主动通知主人
            "save_session_memory": True,    # 下播后是否将直播间互动余韵沉淀为短期记忆
            "poll_interval_seconds": 60,
        },
        "bilibili_browse": {
            "enabled": False,               # 自主刷 B 站插件总开关（可随时自行开启/关闭）
            "sessdata": "",                 # B 站账号登录态 SESSDATA（脱敏保存）
            "bili_jct": "",                 # B 站 CSRF Token（脱敏保存）
            "buvid3": "",                   # 可选 B 站 buvid3 Cookie
            "account_uid": "",              # 已登录 B 站账号 UID
            "account_name": "",             # 已登录 B 站账号昵称
            "master_uid": "",               # 主人的 B 站 UID（用于 B 站私信互动 / @提醒）
            "master_name": "",              # 主人的 B 站昵称
            "like_keywords": [],            # 喜欢的视频关键词（用于定向搜索/加权）
            "block_keywords": [],           # 屏蔽词列表
            "browse_interval_minutes": 90,  # 自主刷 B 站巡检间隔（分钟）
            "max_daily_rounds": 4,          # 每日最多自主刷几轮
            "max_candidates_per_round": 5,  # 每轮最多浏览候选视频数
            "auto_like": True,              # 刷到喜欢的视频是否自动点赞
            "auto_comment": False,          # 是否允许在评论区自动留言（默认关闭，安全可控）
            "max_daily_comments": 2,        # 每日自动评论上限
            "share_to_master": True,        # 刷到好视频时是否主动分享给主人（默认聊天通道）
            "share_via_bili_dm": False,     # 是否同时通过 B 站私信发给主人（需填 master_uid 且已登录）
            "save_memory": True,            # 是否将刷 B 站发现写入短期记忆
        },
        "tts": {
            "enabled": False,               # 轻量语音回复开关（默认关闭）
            "voice": "zh-CN-XiaoxiaoNeural",
            "rate": "+0%",
            "pitch": "+0Hz",
        },
        "vision": {
            # 独立视觉（视图）模型配置：follow_chat（跟随主模型）或 dedicated（独立专用视觉模型）
            "mode": "follow_chat",
            "provider_id": "antigravity",
            "model": "gemini-4-carbon",
        },
        "image_gen": {
            # 独立生图模型配置
            "enabled": False,
            "active_provider_id": "",
            "default_size": "1024x1024",
            "style_prefix": "",
            "negative_prompt": "",
            "providers": [],
        },
        "web_ui": {
            "host": "127.0.0.1",
            "port": 8765,
            "admin_token": "",
        },
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并配置字典，确保旧配置文件在升级后自动补齐新增默认字段。"""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def mask_sensitive_value(value: str) -> str:
    """仅显示凭据是否已配置，不返回任何原始字符。"""
    return "******" if value else ""


def mask_config_tree(node: Any) -> Any:
    """递归遍历配置树并脱敏所有敏感凭据字段。"""
    if isinstance(node, dict):
        masked: dict[str, Any] = {}
        for k, v in node.items():
            if k.lower() in SENSITIVE_KEYS and isinstance(v, str):
                masked[k] = mask_sensitive_value(v)
            else:
                masked[k] = mask_config_tree(v)
        return masked
    if isinstance(node, list):
        return [mask_config_tree(item) for item in node]
    return node


class AppConfigManager:
    """线程安全的本地 JSON 配置管理器。"""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        """初始化配置管理器并加载（或创建）本地配置文件。

        Args:
            data_dir: 数据存储根目录；未指定时默认使用当前项目下的 data 目录。
        """
        if data_dir is None:
            project_root = Path(__file__).resolve().parents[2]
            data_dir = project_root / "data"
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "config.json"
        self._lock = threading.RLock()
        self._data: dict[str, Any] = build_default_config()
        self.load()

    def load(self) -> dict[str, Any]:
        """从磁盘读取配置文件并与默认结构合并。"""
        with self._lock:
            defaults = build_default_config()
            if self.config_path.exists():
                try:
                    raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        self._data = _deep_merge(defaults, raw)
                except (OSError, json.JSONDecodeError):
                    self._data = defaults
            else:
                self._data = defaults
                self.save()
            return copy.deepcopy(self._data)

    def save(self) -> None:
        """以原子替换方式将当前配置持久化写入磁盘（UTF-8 编码）。"""
        with self._lock:
            tmp_path = self.config_path.with_suffix(".tmp")
            payload = json.dumps(self._data, ensure_ascii=False, indent=2)
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, self.config_path)

    def ensure_web_admin_token(self) -> str:
        """Return the configured admin token, generating it on first daemon start."""
        with self._lock:
            token = self.get_section("web_ui").get("admin_token")
            if not isinstance(token, str) or not token.isascii() or len(token) < 32 or not token.isalnum():
                token = secrets.token_hex(32)
                self.update_section("web_ui", {"admin_token": token})
            return token

    def get_all(self) -> dict[str, Any]:
        """返回完整配置深拷贝。"""
        with self._lock:
            return copy.deepcopy(self._data)

    def get_section(self, section: str) -> dict[str, Any]:
        """读取指定顶层配置分区的深拷贝。"""
        with self._lock:
            return copy.deepcopy(self._data.get(section, {}))

    def update_section(self, section: str, patch: dict[str, Any], *, merge_nested: bool = True) -> dict[str, Any]:
        """更新指定配置分区并立即保存。

        Args:
            section: 顶层配置分区名（如 antigravity / proactive / channels）。
            patch: 需要更新的键值补丁；若包含全星号掩码值则跳过覆盖原密钥。
            merge_nested: 是否对嵌套字典做深度合并。
        """
        with self._lock:
            current = self._data.get(section, {})
            cleaned_patch = self._strip_masked_placeholders(patch, current)
            if merge_nested and isinstance(current, dict) and isinstance(cleaned_patch, dict):
                self._data[section] = _deep_merge(current, cleaned_patch)
            else:
                self._data[section] = copy.deepcopy(cleaned_patch)
            self.save()
            return copy.deepcopy(self._data[section])

    def replace_external_providers(self, providers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """整体保存第三方 API 供应商列表（自动保留未修改的脱敏密钥）。"""
        with self._lock:
            existing_by_id = {
                item.get("id"): item for item in self._data.get("external_providers", []) if isinstance(item, dict)
            }
            merged: list[dict[str, Any]] = []
            for item in providers:
                pid = item.get("id")
                old = existing_by_id.get(pid, {})
                merged.append(self._strip_masked_placeholders(item, old))
            self._data["external_providers"] = merged
            self.save()
            return copy.deepcopy(merged)

    def replace_image_providers(self, providers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """整体保存独立生图 API 供应商列表（自动保留未修改的脱敏密钥）。"""
        with self._lock:
            img_cfg = self._data.setdefault("image_gen", {})
            existing_by_id = {
                item.get("id"): item for item in img_cfg.get("providers", []) if isinstance(item, dict)
            }
            merged: list[dict[str, Any]] = []
            for item in providers:
                pid = item.get("id")
                old = existing_by_id.get(pid, {})
                merged.append(self._strip_masked_placeholders(item, old))
            img_cfg["providers"] = merged
            self.save()
            return copy.deepcopy(merged)

    def reset_to_default(self) -> dict[str, Any]:
        """清除所有账号、API Key 等敏感配置并恢复插件出厂默认状态。"""
        with self._lock:
            self._data = build_default_config()
            self.save()
            return copy.deepcopy(self._data)
            self.save()
            return copy.deepcopy(merged)

    def export_masked(self) -> dict[str, Any]:
        """导出已脱敏的配置副本，供可视化控制面板安全渲染。"""
        with self._lock:
            return mask_config_tree(self._data)

    @classmethod
    def _strip_masked_placeholders(cls, patch: Any, existing: Any) -> Any:
        """防止前端回传的脱敏占位符覆盖真实密钥。"""
        if isinstance(patch, dict) and isinstance(existing, dict):
            result: dict[str, Any] = {}
            for k, v in patch.items():
                if k.lower() in SENSITIVE_KEYS and isinstance(v, str):
                    if v == "******" or ("****" in v and existing.get(k)):
                        result[k] = existing.get(k, "")
                        continue
                result[k] = cls._strip_masked_placeholders(v, existing.get(k))
            return result
        return copy.deepcopy(patch)
