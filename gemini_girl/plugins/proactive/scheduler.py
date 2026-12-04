"""主动聊天异步后台调度器与投递审计服务。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from typing import Any, Awaitable, Callable

from gemini_girl.antigravity.connector import UnifiedModelGateway
from gemini_girl.core.config import AppConfigManager
from gemini_girl.core.database import CompanionDatabase, utc_now_iso
from gemini_girl.plugins.memory.store import MemoryStore
from gemini_girl.plugins.persona.manager import PersonaManager
from gemini_girl.plugins.persona.prompt_builder import PromptBuilder
from gemini_girl.plugins.proactive.judge import evaluate_proactive_gates
from gemini_girl.plugins.proactive.triggers import ProactiveCandidate, evaluate_triggers


logger = logging.getLogger("gemini_girl.proactive.scheduler")

DeliverCallback = Callable[[str, str, str], Awaitable[bool]]


class ProactiveScheduler:
    """主动聊天后台周期巡检与一键测试控制器。"""

    def __init__(
        self,
        *,
        db: CompanionDatabase,
        config_mgr: AppConfigManager,
        gateway: UnifiedModelGateway,
        persona_mgr: PersonaManager,
        memory_store: MemoryStore,
        prompt_builder: PromptBuilder,
        deliver_fn: DeliverCallback,
    ) -> None:
        self.db = db
        self.config_mgr = config_mgr
        self.gateway = gateway
        self.persona_mgr = persona_mgr
        self.memory_store = memory_store
        self.prompt_builder = prompt_builder
        self.deliver_fn = deliver_fn
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._pending_live_events: list[dict[str, Any]] = []

    def push_live_start_event(self, event: dict[str, Any]) -> None:
        """接收 B 站直播插件推送的开播事件，供下次巡检优先提醒主人。"""
        self._pending_live_events.append(event)

    def start(self) -> None:
        """启动后台主动聊天巡检协程（每 60 秒本地零成本检查一次）。"""
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="gemini-girl-proactive-loop")

    async def stop(self) -> None:
        """优雅停止主动聊天调度循环。"""
        self._stop_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.run_once(force=False)
            except Exception as exc:
                logger.exception("主动聊天巡检周期异常：%s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=60.0)
            except asyncio.TimeoutError:
                continue

    def reset_unanswered_streak(self, *, subject_id: str, role_id: str) -> None:
        """当主人主动回复消息后，清零未回复退避计数。"""
        now = utc_now_iso()
        self.db.execute(
            """
            INSERT INTO proactive_state(subject_id, role_id, unanswered_streak, updated_at)
            VALUES (?, ?, 0, ?)
            ON CONFLICT(subject_id, role_id) DO UPDATE SET unanswered_streak = 0, updated_at = excluded.updated_at
            """,
            (subject_id, role_id, now),
        )

    async def run_once(self, *, force: bool = False) -> dict[str, Any]:
        """执行一次主动聊天评估与投递；force=True 时用于面板/指令立即测试。"""
        cfg = self.config_mgr.get_section("proactive")
        master_cfg = self.config_mgr.get_section("master")
        channel = str(master_cfg.get("default_proactive_channel") or "").strip()
        chat_id = str(master_cfg.get("default_proactive_chat_id") or "").strip()

        persona = self.persona_mgr.ensure_default_persona()
        role_id = persona["id"]
        subject_id = "master"

        now_local = datetime.now()
        now_utc = datetime.now(timezone.utc)

        verdict = evaluate_proactive_gates(
            db=self.db,
            cfg=cfg,
            subject_id=subject_id,
            role_id=role_id,
            now_local=now_local,
            now_utc=now_utc,
            bypass_idle_and_interval=force,
        )
        if not verdict.allowed:
            return {"triggered": False, "decision": "blocked", "reason": verdict.reason}

        live_evt = self._pending_live_events.pop(0) if self._pending_live_events else None
        candidate = evaluate_triggers(
            db=self.db,
            cfg=cfg,
            subject_id=subject_id,
            role_id=role_id,
            now_local=now_local,
            now_utc=now_utc,
            recent_live_event=live_evt,
        )
        if not candidate:
            return {"triggered": False, "decision": "skipped", "reason": "暂无合适的主动开口契机"}

        # 构建主动发言上下文并调用模型生成
        message_text = await self._generate_proactive_message(subject_id=subject_id, role_id=role_id, candidate=candidate)
        if not message_text:
            self._record_log(subject_id, role_id, candidate.trigger_type, "failed", "模型生成为空", "", False, channel)
            return {"triggered": False, "decision": "failed", "reason": "模型返回内容为空"}

        delivered = False
        deliver_reason = "未配置默认主动投递通道（仅生成预览并记录日志）"
        if channel and chat_id:
            try:
                delivered = await self.deliver_fn(channel, chat_id, message_text)
                deliver_reason = "投递成功" if delivered else "平台发送返回失败"
            except Exception as exc:
                deliver_reason = f"投递异常：{exc}"

        self._record_log(
            subject_id,
            role_id,
            candidate.trigger_type,
            "delivered" if delivered else "preview_only",
            deliver_reason,
            message_text,
            delivered,
            channel or "none",
        )

        if delivered or force:
            now_iso = now_utc.isoformat()
            self.db.execute(
                """
                INSERT INTO proactive_state(subject_id, role_id, last_proactive_at, unanswered_streak, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(subject_id, role_id) DO UPDATE SET
                    last_proactive_at = excluded.last_proactive_at,
                    unanswered_streak = proactive_state.unanswered_streak + ?,
                    updated_at = excluded.updated_at
                """,
                (subject_id, role_id, now_iso, 1 if delivered else 0, now_iso, 1 if delivered else 0),
            )
            if candidate.followup_id:
                self.db.execute(
                    "UPDATE followup_topics SET status = 'asked', resolved_at = ? WHERE id = ?",
                    (now_iso, candidate.followup_id),
                )

        return {
            "triggered": True,
            "delivered": delivered,
            "trigger_type": candidate.trigger_type,
            "message": message_text,
            "reason": deliver_reason,
        }

    async def _generate_proactive_message(
        self,
        *,
        subject_id: str,
        role_id: str,
        candidate: ProactiveCandidate,
    ) -> str:
        pinned = self.memory_store.get_pinned_memories(subject_id=subject_id, role_id=role_id, limit=8)
        recalled = self.memory_store.search_memories(subject_id=subject_id, role_id=role_id, query=candidate.reason_hint, limit=4)
        static_sys, dyn_ctx = self.prompt_builder.build_chat_prompts(
            subject_id=subject_id,
            user_text="",
            chat_type="private",
            pinned_memories=pinned,
            recalled_memories=recalled,
        )
        proactive_prompt = (
            f"{dyn_ctx}\n\n"
            f"【主动联系任务】\n"
            f"你想主动给主人发一条简短自然的微信/QQ消息。\n"
            f"开口缘由：{candidate.reason_hint}\n"
            f"要求：1–2 句话即可，口语化、有生活感，不要像机器人问候模板，不要连续追问。"
        )
        reply = await self.gateway.generate(
            static_sys,
            [{"role": "user", "content": proactive_prompt}],
            task_kind="chat",
            temperature=0.85,
            max_tokens=256,
        )
        return reply.text.strip()

    def _record_log(
        self,
        subject_id: str,
        role_id: str,
        trigger_type: str,
        decision: str,
        reason: str,
        preview: str,
        delivered: bool,
        channel: str,
    ) -> None:
        self.db.execute(
            """
            INSERT INTO proactive_logs(
                subject_id, role_id, trigger_type, decision, reason, message_preview, delivered, channel, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (subject_id, role_id, trigger_type, decision, reason, preview[:400], 1 if delivered else 0, channel, utc_now_iso()),
        )

    def list_recent_logs(self, limit: int = 20) -> list[dict[str, Any]]:
        """获取最近的主动聊天审计日志。"""
        return self.db.fetch_all("SELECT * FROM proactive_logs ORDER BY id DESC LIMIT ?", (limit,))
