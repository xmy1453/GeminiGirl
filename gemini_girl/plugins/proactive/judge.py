"""主动聊天确定性闸门过滤器与人格复核器。

确保主动聊天「有礼貌、有分寸、绝不骚扰」：
1. 检查总开关与临时暂停到期时间 (pause_until)；
2. 检查夜间免打扰时段 (quiet_hours)；
3. 检查道别宽限期 (closing_grace_minutes)：刚互道晚安/去忙了不马上打扰；
4. 检查连续未回复退避 (unanswered_streak >= max_unanswered_streak)；
5. 检查每日上限、最小间隔与主人空闲时长。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from gemini_girl.core.database import CompanionDatabase
from gemini_girl.plugins.proactive.config import is_in_quiet_hours


@dataclass(frozen=True, slots=True)
class GateVerdict:
    """主动聊天闸门判定结果。"""

    allowed: bool
    reason: str


def evaluate_proactive_gates(
    *,
    db: CompanionDatabase,
    cfg: dict[str, Any],
    subject_id: str,
    role_id: str,
    now_local: datetime,
    now_utc: datetime,
    bypass_idle_and_interval: bool = False,
) -> GateVerdict:
    """执行确定性主动聊天闸门检查，返回是否放行及详细拦截原因。"""
    if not cfg.get("enabled", True) or cfg.get("frequency_preset") == "off":
        return GateVerdict(False, "主动聊天总开关已关闭")

    # 1. 临时暂停检查
    pause_until = str(cfg.get("pause_until") or "").strip()
    if pause_until:
        try:
            pause_dt = datetime.fromisoformat(pause_until)
            if pause_dt.tzinfo is None:
                pause_dt = pause_dt.replace(tzinfo=timezone.utc)
            if now_utc < pause_dt:
                return GateVerdict(False, f"主动聊天处于临时暂停期（至 {pause_until}）")
        except ValueError:
            pass

    # 2. 夜间免打扰检查
    if cfg.get("quiet_enabled", True) and not bypass_idle_and_interval:
        if is_in_quiet_hours(now_local, cfg.get("quiet_start", "23:30"), cfg.get("quiet_end", "08:00")):
            return GateVerdict(False, "当前处于夜间免打扰时段")

    # 3. 退避与连续未回检查
    p_state = db.fetch_one(
        "SELECT * FROM proactive_state WHERE subject_id = ? AND role_id = ?",
        (subject_id, role_id),
    )
    max_streak = max(1, int(cfg.get("max_unanswered_streak", 2)))
    if p_state and not bypass_idle_and_interval:
        if int(p_state.get("unanswered_streak") or 0) >= max_streak:
            return GateVerdict(False, f"连续 {p_state['unanswered_streak']} 次主动消息未获回复，已进入防打扰退避")

        # 最小间隔检查
        if p_state.get("last_proactive_at"):
            try:
                last_p = datetime.fromisoformat(p_state["last_proactive_at"])
                if last_p.tzinfo is None:
                    last_p = last_p.replace(tzinfo=timezone.utc)
                elapsed_min = (now_utc - last_p).total_seconds() / 60.0
                min_interval = max(1, int(cfg.get("min_interval_minutes", 120)))
                if elapsed_min < min_interval:
                    return GateVerdict(False, f"距离上次主动联系仅 {int(elapsed_min)} 分钟（小于最小间隔 {min_interval} 分钟）")
            except ValueError:
                pass

    # 4. 每日发送上限检查
    if not bypass_idle_and_interval:
        today_prefix = now_local.strftime("%Y-%m-%d")
        row = db.fetch_one(
            """
            SELECT COUNT(*) AS cnt FROM proactive_logs
            WHERE subject_id = ? AND role_id = ? AND delivered = 1 AND created_at LIKE ?
            """,
            (subject_id, role_id, f"{today_prefix}%"),
        )
        sent_today = int((row or {}).get("cnt") or 0)
        max_daily = int(cfg.get("max_daily_contacts", 4))
        if sent_today >= max_daily:
            return GateVerdict(False, f"今日主动消息已达上限（{sent_today}/{max_daily}）")

    # 5. 主人空闲时间与道别宽限期检查
    role_state = db.fetch_one("SELECT last_chat_at, last_closing_at FROM role_states WHERE role_id = ?", (role_id,))
    if role_state and not bypass_idle_and_interval:
        if role_state.get("last_closing_at"):
            try:
                close_dt = datetime.fromisoformat(role_state["last_closing_at"])
                if close_dt.tzinfo is None:
                    close_dt = close_dt.replace(tzinfo=timezone.utc)
                close_min = (now_utc - close_dt).total_seconds() / 60.0
                grace = int(cfg.get("closing_grace_minutes", 90))
                if close_min < grace:
                    return GateVerdict(False, f"处于道别宽限期内（{int(close_min)}/{grace} 分钟）")
            except ValueError:
                pass

        if role_state.get("last_chat_at"):
            try:
                chat_dt = datetime.fromisoformat(role_state["last_chat_at"])
                if chat_dt.tzinfo is None:
                    chat_dt = chat_dt.replace(tzinfo=timezone.utc)
                idle_min = (now_utc - chat_dt).total_seconds() / 60.0
                min_idle = int(cfg.get("min_idle_minutes", 45))
                if idle_min < min_idle:
                    return GateVerdict(False, f"主人刚刚聊过天（空闲 {int(idle_min)} 分钟 < {min_idle} 分钟）")
            except ValueError:
                pass

    return GateVerdict(True, "闸门通过")
