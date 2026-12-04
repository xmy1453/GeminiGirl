"""单元测试：主动聊天闸门（总开关/频率/免打扰/退避/道别宽限期）、防抖合并与引文保护分段。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from pathlib import Path

from gemini_girl.core.config import build_default_config
from gemini_girl.core.database import CompanionDatabase
from gemini_girl.core.debounce import PrivateDebounceManager
from gemini_girl.core.models import UnifiedMessage
from gemini_girl.core.pipeline import is_closing_utterance
from gemini_girl.core.segmentation import clean_reply_text, split_into_bubbles
from gemini_girl.plugins.proactive.config import apply_frequency_preset, is_in_quiet_hours
from gemini_girl.plugins.proactive.judge import evaluate_proactive_gates


class TestProactiveAndPipeline(unittest.TestCase):
    """验证主动聊天控制逻辑与拟人对话管线核心工具。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = CompanionDatabase(Path(self.tmp.name) / "proactive.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_proactive_presets_and_quiet_hours(self) -> None:
        cfg = build_default_config()["proactive"]
        high = apply_frequency_preset(cfg, "high")
        self.assertEqual(high["max_daily_contacts"], 10)
        off = apply_frequency_preset(cfg, "off")
        self.assertFalse(off["enabled"])

        # 跨午夜免打扰 23:30 - 08:00
        self.assertTrue(is_in_quiet_hours(datetime(2026, 12, 2, 23, 45), "23:30", "08:00"))
        self.assertTrue(is_in_quiet_hours(datetime(2026, 12, 3, 7, 15), "23:30", "08:00"))
        self.assertFalse(is_in_quiet_hours(datetime(2026, 12, 3, 14, 0), "23:30", "08:00"))

    def test_proactive_gates_streak_and_closing_grace(self) -> None:
        cfg = build_default_config()["proactive"]
        now_local = datetime(2026, 12, 2, 15, 0)
        now_utc = datetime(2026, 12, 2, 7, 0, tzinfo=timezone.utc)

        # 默认允许
        v1 = evaluate_proactive_gates(
            db=self.db, cfg=cfg, subject_id="master", role_id="default_xingli",
            now_local=now_local, now_utc=now_utc,
        )
        self.assertTrue(v1.allowed)

        # 连续 2 次未回触发退避拦截
        self.db.execute(
            "INSERT INTO proactive_state(subject_id, role_id, unanswered_streak, updated_at) VALUES ('master', 'default_xingli', 2, ?)",
            (now_utc.isoformat(),),
        )
        v2 = evaluate_proactive_gates(
            db=self.db, cfg=cfg, subject_id="master", role_id="default_xingli",
            now_local=now_local, now_utc=now_utc,
        )
        self.assertFalse(v2.allowed)
        self.assertIn("退避", v2.reason)

        # 恢复 streak，测试道别宽限期拦截
        self.db.execute("UPDATE proactive_state SET unanswered_streak = 0")
        self.db.execute(
            "INSERT INTO role_states(role_id, last_closing_at, updated_at) VALUES ('default_xingli', ?, ?)",
            ((now_utc - timedelta(minutes=20)).isoformat(), now_utc.isoformat()),
        )
        v3 = evaluate_proactive_gates(
            db=self.db, cfg=cfg, subject_id="master", role_id="default_xingli",
            now_local=now_local, now_utc=now_utc,
        )
        self.assertFalse(v3.allowed)
        self.assertIn("宽限期", v3.reason)

    def test_segmentation_protects_quotes_and_codeblocks(self) -> None:
        quoted = '我今天看书看到一句：“别慌张！慢慢来，月亮也在慢慢变圆。”你觉得是不是很有道理？'
        bubbles = split_into_bubbles(quoted, max_bubbles=4)
        # 引号内部的“！”绝不能把引号拆成两半
        self.assertTrue(any("“别慌张！慢慢来，月亮也在慢慢变圆。”" in b for b in bubbles))

        code_text = "给你写好啦！\n```python\nprint('hello!')\nprint('world!')\n```\n快试试看～"
        code_bubbles = split_into_bubbles(code_text, max_bubbles=4)
        self.assertTrue(any("print('hello!')\nprint('world!')" in b for b in code_bubbles))

        cleaned = clean_reply_text("<pc_reaction>今天好开心呀</pc_reaction>\n今天心情超级棒呢呀\n今天心情超级棒呢呀")
        self.assertNotIn("pc_reaction", cleaned)
        self.assertEqual(cleaned.count("今天心情超级棒呢呀"), 1)

    def test_debounce_merge_and_closing_utterance(self) -> None:
        m1 = UnifiedMessage("1", "qq", "bot", "u1", "private", "u1", "主人", "在吗")
        m2 = UnifiedMessage("2", "qq", "bot", "u1", "private", "u1", "主人", "我刚下班")
        merged = PrivateDebounceManager.merge_messages([m1, m2])
        self.assertEqual(merged.text, "在吗\n我刚下班")

        self.assertTrue(is_closing_utterance("晚安啦~"))
        self.assertFalse(is_closing_utterance("晚安？你睡了吗"))
