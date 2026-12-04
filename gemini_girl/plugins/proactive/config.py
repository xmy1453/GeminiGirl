"""主动聊天频率预设、免打扰时段解析与配置校验器。

借鉴参考插件 companion_v2/proactive/configuration.py，提供五档清晰可控的频率档位，
并支持临时暂停 (pause_until) 与每小时活跃度权重调节。
"""

from __future__ import annotations

from datetime import datetime, time
from typing import Any


# 五档主动聊天频率预设
PROACTIVE_PRESETS: dict[str, dict[str, Any]] = {
    "off": {
        "label": "已关闭",
        "enabled": False,
        "min_interval_minutes": 9999,
        "min_idle_minutes": 9999,
        "max_daily_contacts": 0,
        "max_unanswered_streak": 1,
    },
    "low": {
        "label": "安静陪伴（低频）",
        "enabled": True,
        "min_interval_minutes": 240,
        "min_idle_minutes": 120,
        "max_daily_contacts": 2,
        "max_unanswered_streak": 2,
    },
    "balanced": {
        "label": "自然日常（推荐）",
        "enabled": True,
        "min_interval_minutes": 120,
        "min_idle_minutes": 45,
        "max_daily_contacts": 4,
        "max_unanswered_streak": 2,
    },
    "high": {
        "label": "粘人热聊（高频）",
        "enabled": True,
        "min_interval_minutes": 40,
        "min_idle_minutes": 20,
        "max_daily_contacts": 10,
        "max_unanswered_streak": 3,
    },
    "custom": {
        "label": "自定义细调",
        "enabled": True,
    },
}


def parse_hhmm(value: str, fallback: time) -> time:
    """安全解析 HH:MM 格式时间字符串。"""
    try:
        parts = (value or "").strip().split(":")
        return time(hour=int(parts[0]), minute=int(parts[1]))
    except Exception:
        return fallback


def is_in_quiet_hours(now_local: datetime, quiet_start: str, quiet_end: str) -> bool:
    """判断当前本地时间是否处于夜间免打扰时段（支持跨午夜区间如 23:30-08:00）。"""
    start_t = parse_hhmm(quiet_start, time(23, 30))
    end_t = parse_hhmm(quiet_end, time(8, 0))
    cur_t = now_local.time().replace(second=0, microsecond=0)
    if start_t == end_t:
        return False
    if start_t < end_t:
        return start_t <= cur_t < end_t
    # 跨午夜区间：大于等于开始时间 或 小于结束时间
    return cur_t >= start_t or cur_t < end_t


def is_in_time_window(now_local: datetime, window_str: str) -> bool:
    """判断当前本地时间是否落在 HH:MM-HH:MM 问候时间窗内。"""
    if "-" not in (window_str or ""):
        return False
    start_s, end_s = window_str.split("-", 1)
    start_t = parse_hhmm(start_s, time(8, 0))
    end_t = parse_hhmm(end_s, time(9, 0))
    cur_t = now_local.time().replace(second=0, microsecond=0)
    return start_t <= cur_t <= end_t


def apply_frequency_preset(proactive_cfg: dict[str, Any], preset_name: str) -> dict[str, Any]:
    """将指定频率预设参数合入主动聊天配置字典。"""
    key = (preset_name or "balanced").strip().lower()
    if key not in PROACTIVE_PRESETS:
        raise ValueError(f"不支持的频率档位：{preset_name}，可选：off / low / balanced / high / custom")
    updated = dict(proactive_cfg)
    updated["frequency_preset"] = key
    preset = PROACTIVE_PRESETS[key]
    if key != "custom":
        for field_name in ("enabled", "min_interval_minutes", "min_idle_minutes", "max_daily_contacts", "max_unanswered_streak"):
            if field_name in preset:
                updated[field_name] = preset[field_name]
    return updated
