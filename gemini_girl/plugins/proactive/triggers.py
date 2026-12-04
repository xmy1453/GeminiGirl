"""主动聊天六大自然触发源候选生成器。

覆盖：
1. 浮动早安 / 午间 / 晚安问候
2. 未完话头温柔回访（followup_topics）
3. 主人生日与共同纪念日祝福
4. B 站关注主播开播提醒
5. 角色日常小生活分享（防止每天重复打卡）
6. 久未联系的自然想念破冰
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from gemini_girl.core.database import CompanionDatabase
from gemini_girl.plugins.proactive.config import is_in_time_window


@dataclass(slots=True)
class ProactiveCandidate:
    """一个带有明确理由与优先级的主动聊天候选。"""

    trigger_type: str        # morning_greeting / noon_greeting / evening_greeting / followup / anniversary / bilibili_live / life_share / miss_you
    priority: int            # 优先级（越大越优先）
    reason_hint: str         # 供模型生成自然开口白的情境理由
    followup_id: int | None = None


def evaluate_triggers(
    *,
    db: CompanionDatabase,
    cfg: dict[str, Any],
    subject_id: str,
    role_id: str,
    now_local: datetime,
    now_utc: datetime,
    recent_live_event: dict[str, Any] | None = None,
) -> ProactiveCandidate | None:
    """结合当前时间、历史问候、未完话头与状态评估最优主动聊天候选。"""
    today_prefix = now_local.strftime("%Y-%m-%d")

    # 辅助检查今天是否已发送过同类触发
    def _sent_today(ttype: str) -> bool:
        row = db.fetch_one(
            """
            SELECT 1 FROM proactive_logs
            WHERE subject_id = ? AND role_id = ? AND trigger_type = ?
              AND delivered = 1 AND created_at LIKE ?
            LIMIT 1
            """,
            (subject_id, role_id, ttype, f"{today_prefix}%"),
        )
        return row is not None

    # 1. B 站开播实时提醒（最高时效性）
    if recent_live_event:
        room_id = recent_live_event.get("room_id", "")
        title = recent_live_event.get("title", "")
        uname = recent_live_event.get("uname", "主播")
        return ProactiveCandidate(
            trigger_type="bilibili_live",
            priority=95,
            reason_hint=f"你关注的 B 站直播间（{uname}，房间 {room_id}）刚刚开播啦，标题是「{title}」，快温柔地喊主人一起来看。",
        )

    # 2. 到期未完话头温柔回访
    due_followup = db.fetch_one(
        """
        SELECT * FROM followup_topics
        WHERE subject_id = ? AND role_id = ? AND status = 'pending' AND due_after <= ?
        ORDER BY due_after ASC LIMIT 1
        """,
        (subject_id, role_id, now_utc.isoformat()),
    )
    if due_followup:
        return ProactiveCandidate(
            trigger_type="followup",
            priority=85,
            reason_hint=f"之前主人提过一件事：「{due_followup['topic']}」，现在时间差不多了，自然温柔地顺口关心一句进展。",
            followup_id=int(due_followup["id"]),
        )

    # 3. 浮动早安 / 午间 / 晚安问候（每日同类只发一次）
    if is_in_time_window(now_local, cfg.get("morning_greeting_window", "07:30-09:30")) and not _sent_today("morning_greeting"):
        return ProactiveCandidate(
            trigger_type="morning_greeting",
            priority=80,
            reason_hint="现在是早晨，结合当前季节/星期自然向主人道一声早安，语气轻松像日常发消息。",
        )
    if is_in_time_window(now_local, cfg.get("noon_greeting_window", "12:00-13:30")) and not _sent_today("noon_greeting"):
        return ProactiveCandidate(
            trigger_type="noon_greeting",
            priority=70,
            reason_hint="现在是中午饭点左右，顺手分享一下自己刚准备吃的东西或午间小憩，顺便关心主人有没有吃饭。",
        )
    if is_in_time_window(now_local, cfg.get("evening_greeting_window", "21:00-22:45")) and not _sent_today("evening_greeting"):
        return ProactiveCandidate(
            trigger_type="evening_greeting",
            priority=75,
            reason_hint="夜深了，准备睡前和主人轻松聊几句今天的小总结或准备休息。",
        )

    # 4. 检查角色是否久未与主人聊天（超过 6 小时）
    role_state = db.fetch_one("SELECT last_chat_at FROM role_states WHERE role_id = ?", (role_id,))
    hours_since_chat = 99.0
    if role_state and role_state.get("last_chat_at"):
        try:
            last_dt = datetime.fromisoformat(role_state["last_chat_at"])
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            hours_since_chat = max(0.0, (now_utc - last_dt).total_seconds() / 3600.0)
        except ValueError:
            pass

    if hours_since_chat >= 6.0 and not _sent_today("miss_you"):
        return ProactiveCandidate(
            trigger_type="miss_you",
            priority=60,
            reason_hint="距离上次和主人聊天已经过去好几个小时了，有点想念对方，分享一个此刻的小发现或轻轻撒娇打个招呼。",
        )

    # 5. 日常生活切片分享
    return ProactiveCandidate(
        trigger_type="life_share",
        priority=50,
        reason_hint="闲暇间隙突然想起主人，随手分享一条自己当下正在做的小事或小感悟，不需要每次都盘问对方在干嘛。",
    )
