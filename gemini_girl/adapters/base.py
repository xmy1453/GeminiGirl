"""聊天平台适配器抽象基类与断线重连守护器。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Awaitable, Callable

from gemini_girl.core.models import OutboundMessage, UnifiedMessage


MessageHandler = Callable[[UnifiedMessage, Callable[[OutboundMessage], Awaitable[None]]], Awaitable[None]]


class BaseChannelAdapter:
    """所有聊天软件适配器的统一生命周期基类。"""

    platform_name: str = "base"

    def __init__(self, config: dict[str, Any], on_message: MessageHandler) -> None:
        self.config = config
        self.on_message = on_message
        self.logger = logging.getLogger(f"gemini_girl.adapter.{self.platform_name}")
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self.connected: bool = False
        self.last_error: str = ""
        self.generation: int = 0

    def update_config(self, config: dict[str, Any]) -> None:
        """热更新通道配置。"""
        self.config = config

    def start(self) -> None:
        """启动适配器后台运行协程（内置 15 秒断线自动重连）。"""
        if self._task and not self._task.done():
            return
        self._stop_event.clear()
        self.generation += 1
        self._task = asyncio.create_task(self._supervised_loop(), name=f"adapter-{self.platform_name}")

    async def stop(self) -> None:
        """停止适配器并清理连接状态。"""
        self._stop_event.set()
        self.connected = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _supervised_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.last_error = ""
                await self._run()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)
                self.logger.warning("[%s] 连接中断，15 秒后自动重连：%s", self.platform_name, exc)
            if not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    continue

    async def _run(self) -> None:
        """子类实现具体长连接或轮询主循环。"""
        await self._stop_event.wait()

    async def send_direct(self, chat_id: str, message: OutboundMessage, *, chat_type: str = "private") -> bool:
        """主动向指定会话投递消息（用于主动聊天与提醒），子类重写实现。"""
        return False

    def status_dict(self) -> dict[str, Any]:
        """返回适配器运行状态摘要，供面板展示。"""
        return {
            "platform": self.platform_name,
            "enabled": bool(self.config.get("enabled", False)),
            "running": bool(self._task and not self._task.done()),
            "connected": self.connected,
            "generation": self.generation,
            "last_error": self.last_error,
        }
