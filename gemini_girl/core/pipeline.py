"""GeminiGirl 核心拟人对话主链路编排器。

完整串联：
入站准入 → 指令路由 → 私聊连续输入防抖 → 收尾沉默守卫（防互道晚安死循环） →
图片多模态预处理（支持独立视觉降级） → 记忆检索与分层提示词组装 →
Antigravity / 第三方 API 生成 → 清理与引文保护分段 → 逐段投递（含可选 TTS）→
异步后台自动记忆提取。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from traceback import format_exc
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from gemini_girl.antigravity.connector import QuotaOrUnavailableError
from gemini_girl.core.database import utc_now_iso
from gemini_girl.core.debounce import PrivateDebounceManager
from gemini_girl.core.models import OutboundMessage, UnifiedMessage
from gemini_girl.core.runtime_logs import redact_runtime_message
from gemini_girl.core.segmentation import calc_typing_delay, clean_reply_text, split_into_bubbles
from gemini_girl.core.vision import describe_images_fallback

if TYPE_CHECKING:
    from gemini_girl.app import GeminiGirlRuntime


logger = logging.getLogger("gemini_girl.pipeline")

# 常见的道别收尾短语，用于防止双方互道晚安陷入死循环
CLOSING_WORDS = frozenset({
    "晚安", "晚安啦", "晚安安", "拜拜", "再见", "去忙啦", "我先睡啦",
    "好的晚安", "嗯嗯晚安", "嗯呐", "好哒", "好的呀", "睡啦", "goodnight", "gn",
})


def is_closing_utterance(text: str) -> bool:
    """判断一句话是否属于纯道别或简短收尾应声（不含新问题或请求）。"""
    cleaned = (text or "").strip().lower().rstrip("！!。.~～呀啦啊嘛")
    if not cleaned or "?" in cleaned or "？" in cleaned:
        return False
    return cleaned in CLOSING_WORDS


class CompanionPipeline:
    """跨平台统一拟人对话处理管线。"""

    def __init__(self, runtime: "GeminiGirlRuntime") -> None:
        self.rt = runtime
        persona_cfg = runtime.config_mgr.get_section("persona")
        self.debounce = PrivateDebounceManager(
            window_seconds=float(persona_cfg.get("debounce_seconds", 2.0)),
            max_wait_seconds=float(persona_cfg.get("debounce_max_wait", 8.0)),
        )
        self._turn_counters: dict[str, int] = {}

    async def handle_incoming(
        self,
        msg: UnifiedMessage,
        send_fn: Callable[[OutboundMessage], Awaitable[None]],
    ) -> dict[str, Any] | None:
        """处理任意平台入站消息，返回本次生成元数据（供 Web 试聊或日志审计）。"""
        logger.info("收到消息 [%s/%s] 文本 %d 字符，图片 %d 张，提及机器人=%s",
                    msg.platform, msg.chat_type, len(msg.text or ""), len(msg.images), msg.is_mentioned)
        # 1. 群聊唤醒检查：群聊仅在明确 @ 或含机器人名字时响应
        if msg.chat_type == "group" and not msg.is_mentioned:
            persona = self.rt.persona_mgr.ensure_default_persona()
            bot_name = persona["name"]
            if bot_name not in (msg.text or ""):
                logger.debug("[%s] 群聊消息未触发唤醒，已跳过", msg.platform)
                return None

        # 2. 斜杠指令直通（不走防抖与大模型，支持图文指令如 /draw）
        cmd_out = await self.rt.command_router.try_handle_outbound(msg)
        if cmd_out is not None:
            try:
                await send_fn(cmd_out)
            except Exception:
                logger.error("[%s] 指令回复投递失败\n%s", msg.platform,
                             redact_runtime_message(format_exc(), self.rt.config_mgr.get_all()))
                raise
            logger.debug("[%s] 已处理指令；回复图片 %d 张", msg.platform, len(cmd_out.images))
            return {
                "command": True,
                "reply_text": cmd_out.text,
                "images": [f"data:{img.mime_type};base64,{img.base64_data}" for img in cmd_out.images if img.base64_data],
            }

        # 3. Web 试聊同步直出；IM 私聊走防抖合并窗口（动态读取配置）
        if msg.platform == "web":
            return await self._process_turn(msg, send_fn)

        persona_cfg = self.rt.config_mgr.get_section("persona")
        self.debounce.window_seconds = max(0.0, float(persona_cfg.get("debounce_seconds", 2.0)))
        self.debounce.max_wait_seconds = max(self.debounce.window_seconds, float(persona_cfg.get("debounce_max_wait", 8.0)))

        result_holder: dict[str, Any] = {}

        async def _on_flush(merged_msg: UnifiedMessage) -> None:
            res = await self._process_turn(merged_msg, send_fn)
            if res:
                result_holder.update(res)

        await self.debounce.submit(msg, _on_flush)
        return result_holder or None

    async def _process_turn(
        self,
        msg: UnifiedMessage,
        send_fn: Callable[[OutboundMessage], Awaitable[None]],
    ) -> dict[str, Any]:
        try:
            return await self._run_turn(msg, send_fn)
        except QuotaOrUnavailableError as exc:
            logger.warning("[%s] 模型调用不可用：%s", msg.platform,
                           redact_runtime_message(str(exc), self.rt.config_mgr.get_all()))
            raise
        except Exception:
            logger.error("[%s] 处理或投递消息失败\n%s", msg.platform,
                         redact_runtime_message(format_exc(), self.rt.config_mgr.get_all()))
            raise

    async def _run_turn(
        self,
        msg: UnifiedMessage,
        send_fn: Callable[[OutboundMessage], Awaitable[None]],
    ) -> dict[str, Any]:
        subject_id, _ = self.rt.command_router.resolve_subject(msg)
        persona = self.rt.persona_mgr.ensure_default_persona()
        role_id = persona["id"]

        # 若主人主动发言，清零主动聊天的未回退避计数
        self.rt.proactive_scheduler.reset_unanswered_streak(subject_id=subject_id, role_id=role_id)

        # 4. 收尾沉默守卫：若 3 分钟内刚刚收尾道别，且对方只是简短“晚安/嗯嗯”应声，优雅跳过不回复
        if msg.chat_type == "private" and not msg.images and is_closing_utterance(msg.text):
            role_state = self.rt.persona_mgr.ensure_role_state(role_id)
            last_close = role_state.get("last_closing_at")
            if last_close:
                try:
                    close_dt = datetime.fromisoformat(last_close)
                    if close_dt.tzinfo is None:
                        close_dt = close_dt.replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - close_dt).total_seconds() <= 180:
                        logger.debug("触发私聊收尾沉默守卫，跳过重复道别")
                        return {"skipped": True, "reason": "closing_silence_guard"}
                except ValueError:
                    pass

        # 5. 保存用户消息入库
        user_text = (msg.text or "").strip() or ("[发送了图片]" if msg.images else "")
        self._save_message(msg, subject_id=subject_id, role="user", content=user_text)

        # 6. 多模态视觉路由判断：若开启独立视觉模型，或当前主模型不支持视觉，则先由视觉模型识图转述
        route_id, model_id, _ = self.rt.model_registry.get_active_selection("chat")
        vision_cfg = self.rt.config_mgr.get_section("vision")
        vision_descriptions: list[str] = []
        pass_images = msg.images
        use_dedicated_vision = vision_cfg.get("mode") == "dedicated"
        native_main = (route_id == "antigravity" and not use_dedicated_vision and
                       self.rt.config_mgr.get_section("antigravity").get("connection_mode") != "sdk")
        if msg.images and (native_main or use_dedicated_vision or not self.rt.model_registry.current_supports_vision(route_id, model_id)):
            logger.debug("[%s] 将 %d 张图片交给识图模型", msg.platform, len(msg.images))
            try:
                vision_descriptions = await describe_images_fallback(
                    self.rt.gateway, msg.images, question=msg.text,
                    route=route_id if native_main else None, model=model_id if native_main else None,
                )
            except Exception as exc:
                detail = redact_runtime_message(str(exc), self.rt.config_mgr.get_all())
                logger.warning("[%s] 图片识别失败：%s", msg.platform, detail)
                await send_fn(OutboundMessage(
                    text=f"⚠️ 图片识别失败：{detail}。请检查识图模型配置后重试。",
                    reply_to_id=msg.event_id if msg.chat_type == "group" else "",
                ))
                return {"ok": False, "error_code": "vision_failed", "error": detail}
            pass_images = []

        # 7. 召回记忆 + 组装 Prompt Cache 友好上下文
        mem_cfg = self.rt.config_mgr.get_section("memory")
        pinned: list[dict[str, Any]] = []
        recalled: list[dict[str, Any]] = []
        if mem_cfg.get("enabled", True) and msg.chat_type == "private":
            pinned = self.rt.memory_store.get_pinned_memories(subject_id=subject_id, role_id=role_id)
            recalled = self.rt.memory_store.search_memories(
                subject_id=subject_id,
                role_id=role_id,
                query=user_text,
                limit=int(mem_cfg.get("recall_limit", 6)),
            )

        live_ctx = self.rt.bilibili_service.build_prompt_context()
        agy_cfg = self.rt.config_mgr.get_section("antigravity")
        static_sys, dyn_ctx = self.rt.prompt_builder.build_chat_prompts(
            subject_id=subject_id,
            user_text=user_text,
            chat_type=msg.chat_type,
            pinned_memories=pinned,
            recalled_memories=recalled,
            live_context=live_ctx,
            vision_descriptions=vision_descriptions,
            show_thoughts_hint=bool(agy_cfg.get("show_thoughts_summary", False)),
        )

        # 拉取近期会话历史，并将当轮动态感知合并到最后一条用户消息块中（不写回历史）
        history = self._load_recent_history(msg, limit=14)
        if history and history[-1]["role"] == "user":
            history[-1]["content"] = f"{dyn_ctx}\n\n【主人本轮发言】\n{history[-1]['content']}"
        else:
            history.append({"role": "user", "content": f"{dyn_ctx}\n\n【主人本轮发言】\n{user_text}"})

        # 8. 调用 Antigravity / 第三方 API 生成回复
        reply = await self.rt.gateway.generate(
            static_sys,
            history,
            images=pass_images,
            task_kind="chat",
        )

        cleaned_text = clean_reply_text(reply.text)
        if not cleaned_text:
            cleaned_text = "唔，我刚刚走神了一下，你再说一遍好不好？"

        # 9. 记录助手回复并更新道别状态
        self._save_message(msg, subject_id=subject_id, role="assistant", content=cleaned_text)
        self.rt.persona_mgr.touch_chat_activity(role_id, is_closing=is_closing_utterance(user_text))

        # 10. 智能分段与可选 Edge-TTS 语音发送
        persona_cfg = self.rt.config_mgr.get_section("persona")
        if persona_cfg.get("enable_segmentation", True) and msg.platform != "web":
            bubbles = split_into_bubbles(cleaned_text, max_bubbles=int(persona_cfg.get("max_bubbles", 4)))
        else:
            bubbles = [cleaned_text]

        audio_path = await self.rt.tts_service.synthesize(cleaned_text)
        for idx, seg in enumerate(bubbles):
            if idx > 0:
                await asyncio.sleep(calc_typing_delay(seg))
            await send_fn(OutboundMessage(
                text=seg,
                audio_path=audio_path if idx == 0 else "",
                reply_to_id=msg.event_id if idx == 0 and msg.chat_type == "group" else "",
            ))
        logger.info("[%s] 已完成回复；模型 %s/%s，生成耗时 %dms，%d 段",
                    msg.platform, reply.provider_used, reply.model_used, reply.latency_ms, len(bubbles))

        # 11. 达到轮次阈值后异步触发后台记忆提取（零阻塞）
        if mem_cfg.get("enabled", True) and mem_cfg.get("auto_extract_enabled", True) and msg.chat_type == "private":
            cnt = self._turn_counters.get(subject_id, 0) + 1
            self._turn_counters[subject_id] = cnt
            threshold = max(2, int(mem_cfg.get("extract_every_turns", 6)))
            if cnt >= threshold:
                self._turn_counters[subject_id] = 0
                recent_turns = self._load_recent_history(msg, limit=12)
                asyncio.create_task(
                    self.rt.memory_extractor.extract_from_turns(
                        subject_id=subject_id,
                        role_id=role_id,
                        turns=recent_turns,
                        min_confidence=float(mem_cfg.get("min_confidence", 0.65)),
                    )
                )

        return {
            "reply_text": cleaned_text,
            "bubbles": bubbles,
            "thoughts": reply.thoughts,
            "model_used": reply.model_used,
            "provider_used": reply.provider_used,
            "thinking_level": reply.thinking_level,
            "latency_ms": reply.latency_ms,
            "fallback_from": reply.fallback_from,
        }

    def _save_message(self, msg: UnifiedMessage, *, subject_id: str, role: str, content: str) -> None:
        self.rt.db.execute(
            """
            INSERT INTO messages(
                subject_id, platform, account_id, chat_id, chat_type, role, sender_id, sender_name, content, has_image, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                subject_id, msg.platform, msg.account_id, msg.chat_id, msg.chat_type,
                role, msg.sender_id, msg.sender_name, content,
                1 if (role == "user" and msg.images) else 0, utc_now_iso(),
            ),
        )

    def _load_recent_history(self, msg: UnifiedMessage, *, limit: int = 14) -> list[dict[str, str]]:
        rows = self.rt.db.fetch_all(
            """
            SELECT role, content FROM messages
            WHERE platform = ? AND account_id = ? AND chat_type = ? AND chat_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (msg.platform, msg.account_id, msg.chat_type, msg.chat_id, limit),
        )
        rows.reverse()
        return [{"role": r["role"], "content": r["content"]} for r in rows]
