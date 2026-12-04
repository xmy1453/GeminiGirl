"""基于 edge-tts 的轻量级可选语音合成服务。"""

from __future__ import annotations

import logging
from pathlib import Path
import time

from gemini_girl.core.config import AppConfigManager


logger = logging.getLogger("gemini_girl.tts")


class EdgeTTSService:
    """轻量语音合成器（仅在用户开启 tts.enabled 时按需合成 MP3）。"""

    def __init__(self, config_mgr: AppConfigManager) -> None:
        self.config_mgr = config_mgr
        self.cache_dir = config_mgr.data_dir / "tts_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    async def synthesize(self, text: str) -> str:
        """将文本合成为本地 MP3 文件并返回路径；未启用或失败时返回空字符串。"""
        cfg = self.config_mgr.get_section("tts")
        if not cfg.get("enabled", False):
            return ""
        cleaned = (text or "").strip()
        if not cleaned or len(cleaned) > 400:
            return ""
        try:
            import edge_tts
        except ImportError:
            logger.warning("未安装 edge-tts，已跳过语音合成")
            return ""

        voice = str(cfg.get("voice") or "zh-CN-XiaoxiaoNeural")
        rate = str(cfg.get("rate") or "+0%")
        pitch = str(cfg.get("pitch") or "+0Hz")
        out_path = self.cache_dir / f"tts_{int(time.time() * 1000)}.mp3"
        try:
            communicate = edge_tts.Communicate(cleaned, voice=voice, rate=rate, pitch=pitch)
            await communicate.save(str(out_path))
            return str(out_path)
        except Exception as exc:
            logger.warning("Edge-TTS 合成失败：%s", exc)
            return ""
