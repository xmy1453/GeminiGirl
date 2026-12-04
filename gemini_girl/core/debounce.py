"""私聊纯文本连续输入滑动窗口防抖合并器。

借鉴参考插件 private_debounce.py：
当主人习惯把一句话拆成两三条连续发出时（例如先发“在吗”，1秒后再发“今天下班好累啊”），
开启 1.5~3 秒的滑动静默等待窗口（受总上限 8 秒约束），待主人停手后再合并为同一轮请求，
避免机器人抢答或连续输出多条割裂回复。图片与 / 指令消息立即放行不等待。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import time
from typing import Awaitable, Callable

from gemini_girl.core.models import UnifiedMessage


@dataclass(slots=True)
class _DebounceBucket:
    """单个会话窗口的防抖缓冲桶。"""

    messages: list[UnifiedMessage] = field(default_factory=list)
    first_at: float = 0.0
    timer_task: asyncio.Task[None] | None = None


class PrivateDebounceManager:
    """异步私聊连续消息防抖合并器。"""

    def __init__(
        self,
        *,
        window_seconds: float = 2.0,
        max_wait_seconds: float = 8.0,
    ) -> None:
        self.window_seconds = max(0.0, float(window_seconds))
        self.max_wait_seconds = max(self.window_seconds, float(max_wait_seconds))
        self._buckets: dict[str, _DebounceBucket] = {}

    def _bucket_key(self, msg: UnifiedMessage) -> str:
        return f"{msg.platform}:{msg.account_id}:{msg.chat_id}:{msg.sender_id}"

    async def submit(
        self,
        msg: UnifiedMessage,
        on_flush: Callable[[UnifiedMessage], Awaitable[None]],
    ) -> None:
        """提交一条入站消息；若满足合并条件则进入防抖窗口，否则立即触发回调。"""
        # 群聊、带图消息、斜杠指令或防抖时间为 0 时立即放行
        is_cmd = (msg.text or "").strip().startswith("/")
        if self.window_seconds <= 0 or msg.chat_type != "private" or msg.images or is_cmd:
            await on_flush(msg)
            return

        key = self._bucket_key(msg)
        now = time.monotonic()
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = _DebounceBucket(first_at=now)
            self._buckets[key] = bucket

        bucket.messages.append(msg)
        if bucket.timer_task and not bucket.timer_task.done():
            bucket.timer_task.cancel()

        elapsed = now - bucket.first_at
        remaining_cap = max(0.1, self.max_wait_seconds - elapsed)
        delay = min(self.window_seconds, remaining_cap)

        async def _delayed_flush() -> None:
            try:
                await asyncio.sleep(delay)
                await self._flush_bucket(key, on_flush)
            except asyncio.CancelledError:
                pass

        bucket.timer_task = asyncio.create_task(_delayed_flush())

    async def _flush_bucket(
        self,
        key: str,
        on_flush: Callable[[UnifiedMessage], Awaitable[None]],
    ) -> None:
        bucket = self._buckets.pop(key, None)
        if not bucket or not bucket.messages:
            return
        merged = self.merge_messages(bucket.messages)
        await on_flush(merged)

    @staticmethod
    def merge_messages(items: list[UnifiedMessage]) -> UnifiedMessage:
        """将同一防抖窗口内的多条连续短消息合并为一条完整消息。"""
        if len(items) == 1:
            return items[0]
        last = items[-1]
        joined_text = "\n".join(m.text.strip() for m in items if m.text and m.text.strip())
        all_images = [img for m in items for img in m.images]
        return UnifiedMessage(
            event_id=last.event_id,
            platform=last.platform,
            account_id=last.account_id,
            chat_id=last.chat_id,
            chat_type=last.chat_type,
            sender_id=last.sender_id,
            sender_name=last.sender_name,
            text=joined_text,
            images=all_images,
            is_mentioned=any(m.is_mentioned for m in items),
            reply_to_id=items[0].reply_to_id,
            timestamp=last.timestamp,
            raw_meta=last.raw_meta,
        )

    def cancel_all(self) -> None:
        """停机时取消所有挂起的防抖定时器。"""
        for bucket in self._buckets.values():
            if bucket.timer_task and not bucket.timer_task.done():
                bucket.timer_task.cancel()
        self._buckets.clear()
