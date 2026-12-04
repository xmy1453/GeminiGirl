"""单元测试：SQLite 数据库、配置脱敏、记忆 CRUD、中文检索、语用基调拦截与取代链。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gemini_girl.core.config import AppConfigManager
from gemini_girl.core.database import CompanionDatabase
from gemini_girl.plugins.memory.extractor import classify_episode_retention, validate_and_filter_proposals
from gemini_girl.plugins.memory.store import MemoryStore


class TestDatabaseAndMemory(unittest.TestCase):
    """验证数据库与双轨记忆子插件核心功能。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = CompanionDatabase(Path(self.tmp.name) / "test.db")
        self.store = MemoryStore(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_config_masking_and_persistence(self) -> None:
        cfg_mgr = AppConfigManager(self.tmp.name)
        cfg_mgr.replace_external_providers([
            {
                "id": "ds",
                "name": "DeepSeek",
                "protocol": "openai",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-1234567890abcdef",
                "default_model": "deepseek-chat",
            }
        ])
        masked = cfg_mgr.export_masked()
        self.assertEqual(masked["external_providers"][0]["api_key"], "******")

        # 模拟前端将掩码回传，不应覆盖真实密钥
        cfg_mgr.replace_external_providers(masked["external_providers"])
        raw = cfg_mgr.get_all()
        self.assertEqual(raw["external_providers"][0]["api_key"], "sk-1234567890abcdef")

        # 测试重置默认状态：清除 API Key 与账号缓存
        cfg_mgr.update_section("bilibili_browse", {"sessdata": "secret_bili", "account_uid": "12345"})
        cfg_mgr.reset_to_default()
        reset_raw = cfg_mgr.get_all()
        self.assertEqual(reset_raw["external_providers"], [])
        self.assertEqual(reset_raw["bilibili_browse"]["sessdata"], "")
        self.assertEqual(reset_raw["bilibili_browse"]["account_uid"], "")

    def test_memory_crud_pin_search_and_supersede(self) -> None:
        m1 = self.store.add_memory(
            subject_id="master",
            role_id="default_xingli",
            content="主人目前居住在杭州西湖区。",
            domain="identity",
            predicate="现居城市",
        )
        m2 = self.store.add_memory(
            subject_id="master",
            role_id="default_xingli",
            content="主人对芒果严重过敏，绝不能吃芒果。",
            memory_type="pinned",
            domain="health",
            predicate="过敏源",
        )
        # 测试置顶查询
        pinned = self.store.get_pinned_memories(subject_id="master", role_id="default_xingli")
        self.assertEqual(len(pinned), 1)
        self.assertEqual(pinned[0]["id"], m2["id"])

        # 测试中文混合检索
        hits = self.store.search_memories(subject_id="master", role_id="default_xingli", query="主人住在杭州哪里")
        self.assertTrue(any("杭州" in h["content"] for h in hits))

        # 测试新旧事实取代链
        m3 = self.store.add_memory(
            subject_id="master",
            role_id="default_xingli",
            content="主人搬家到了上海浦东新区。",
            domain="identity",
            predicate="现居城市",
            supersedes_ids=[m1["id"]],
        )
        active = self.store.list_memories(subject_id="master", role_id="default_xingli")
        active_ids = {item["id"] for item in active}
        self.assertNotIn(m1["id"], active_ids)
        self.assertIn(m3["id"], active_ids)
        archived_superseded = self.store.list_forgotten_memories(subject_id="master", role_id="default_xingli")
        self.assertTrue(any(item["original_memory_id"] == m1["id"] and item["reason"] == "superseded" for item in archived_superseded))

        # 测试编辑与删除
        updated = self.store.update_memory(m3["id"], content="主人搬家到了上海静安区。")
        self.assertIn("静安区", updated["content"])
        self.assertTrue(self.store.delete_memory(m3["id"]))
        self.assertIsNone(self.store.get_memory(m3["id"]))
        archive_after_delete = self.store.list_forgotten_memories(subject_id="master", role_id="default_xingli")
        self.assertTrue(any(item["original_memory_id"] == m3["id"] and item["reason"] == "user_forgot" for item in archive_after_delete))


    def test_automatic_memory_classification_promotes_only_emphasized_or_impactful_items(self) -> None:
        ordinary_temporary = validate_and_filter_proposals([
            {"content": "主人这周在准备一次普通考试。", "discourse_basis": "temporary_state",
             "confidence": 0.9, "importance": "normal", "emphasized": False},
        ])
        emphasized_temporary = validate_and_filter_proposals([
            {"content": "主人强调这次治疗安排非常重要，请一定记住。", "discourse_basis": "temporary_state",
             "confidence": 0.95, "importance": "high", "emphasized": True},
        ])
        self.assertEqual(ordinary_temporary[0]["retention"], "short")
        self.assertEqual(emphasized_temporary[0]["retention"], "durable")
        self.assertIsNone(emphasized_temporary[0]["valid_to"])
        self.assertEqual(classify_episode_retention("normal"), "short")
        self.assertEqual(classify_episode_retention("high"), "durable")

    def test_bilibili_legacy_memory_cache_is_cleared_once(self) -> None:
        legacy = self.store.add_memory(
            subject_id="master", role_id="default_xingli", content="旧 B 站短期缓存",
            retention="short", source_kind="bilibili_browse", source_excerpt="bili:old",
        )
        self.db.execute(
            "DELETE FROM memory_maintenance WHERE key = ?",
            ("memory_forgetting_migration_v2",),
        )
        migrated_store = MemoryStore(self.db)
        self.assertIsNone(migrated_store.get_memory(legacy["id"]))

        fresh = migrated_store.add_memory(
            subject_id="master", role_id="default_xingli", content="新 B 站短期记录",
            retention="short", source_kind="bilibili_browse", source_excerpt="bili:new",
        )
        MemoryStore(self.db)
        self.assertIsNotNone(migrated_store.get_memory(fresh["id"]))

    def test_short_memory_expires_and_durable_memory_is_archived_on_forget(self) -> None:
        from datetime import datetime, timedelta, timezone

        expired = self.store.add_memory(
            subject_id="master", role_id="default_xingli",
            content="短期记忆到期应被遗忘", retention="short",
            valid_to=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat(),
        )
        self.assertEqual(self.store.list_memories(subject_id="master", role_id="default_xingli"), [])
        self.assertIsNone(self.store.get_memory(expired["id"]))
        self.assertTrue(self.store.is_forgotten_short_content(
            subject_id="master", role_id="default_xingli", content=expired["content"],
        ))
        self.assertEqual(self.store.list_forgotten_memories(subject_id="master", role_id="default_xingli"), [])

        durable = self.store.add_memory(
            subject_id="master", role_id="default_xingli",
            content="主人明确强调的长期重要事项", retention="durable",
        )
        self.assertTrue(self.store.delete_memory(durable["id"]))
        archive = self.store.list_forgotten_memories(subject_id="master", role_id="default_xingli")
        self.assertEqual(len(archive), 1)
        self.assertEqual(archive[0]["content"], durable["content"])
        self.assertIsNone(self.store.get_memory(durable["id"]))

    def test_discourse_basis_gate_filters_jokes_and_low_confidence(self) -> None:
        proposals = [
            {"content": "主人喜欢喝冰美式。", "discourse_basis": "stable_preference", "confidence": 0.9, "domain": "preference"},
            {"content": "主人说自己是宇宙大魔王。", "discourse_basis": "joke_or_banter", "confidence": 0.95},
            {"content": "主人气话说明天就辞职去火星。", "discourse_basis": "venting", "confidence": 0.88},
            {"content": "可能喜欢绿色。", "discourse_basis": "direct_fact", "confidence": 0.4},
            {"content": "主人本周有点感冒发烧。", "discourse_basis": "temporary_state", "confidence": 0.85, "domain": "health"},
            {"content": "api key is sk-abcdefghijklmnop1234", "discourse_basis": "direct_fact", "confidence": 0.99},
        ]
        filtered = validate_and_filter_proposals(proposals, min_confidence=0.65)
        self.assertEqual(len(filtered), 2)
        self.assertEqual(filtered[0]["retention"], "durable")
        self.assertEqual(filtered[1]["retention"], "short")
        self.assertIsNotNone(filtered[1]["valid_to"])

        emphasized_temporary = validate_and_filter_proposals([
            {"content": "主人强调这次手术安排非常重要，请一定记住。", "discourse_basis": "temporary_state",
             "confidence": 0.95, "importance": "high", "emphasized": True},
        ])
        self.assertEqual(emphasized_temporary[0]["retention"], "durable")
        self.assertIsNone(emphasized_temporary[0]["valid_to"])

    def test_sqlite_online_backup(self) -> None:
        backup_file = self.db.create_backup(Path(self.tmp.name) / "backups")
        self.assertTrue(backup_file.exists())
        self.assertGreater(backup_file.stat().st_size, 0)

    def test_memory_subnav_filters_sync_and_clear_source(self) -> None:
        from gemini_girl.core.database import utc_now_iso

        # 1. 写入长期记忆、手动刷B站短期记忆与手动主动聊天短期记忆
        self.store.add_memory(
            subject_id="master", role_id="default_xingli",
            content="主人喜欢喝拿铁", retention="durable", source_kind="manual",
        )
        self.store.add_memory(
            subject_id="master", role_id="default_xingli",
            content="刷到可爱的柴犬视频", memory_type="episode",
            retention="short", source_kind="bilibili_browse",
        )

        # 2. 插入刷B站日志与主动聊天日志，验证自动读取并去重添加最近记忆
        self.db.execute(
            """
            INSERT INTO bilibili_browse_logs(
                bvid, aid, title, author, url, thought, comment_text,
                liked, commented, shared_to_master, shared_channel, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("BV1sync001", 101, "猫咪踩奶日记", "猫屋", "https://www.bilibili.com/video/BV1sync001", "好治愈呀", "", 1, 0, 1, "qq", utc_now_iso()),
        )
        self.db.execute(
            """
            INSERT INTO proactive_logs(
                subject_id, role_id, trigger_type, decision, reason, message_preview, delivered, channel, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("master", "default_xingli", "idle_care", "delivered", "ok", "主人今天工作辛苦啦，记得喝水～", 1, "qq", utc_now_iso()),
        )

        synced = self.store.sync_recent_memories(subject_id="master", role_id="default_xingli")
        self.assertEqual(len(synced), 2)
        # 再次同步应自动去重，不重复添加
        synced_again = self.store.sync_recent_memories(subject_id="master", role_id="default_xingli")
        self.assertEqual(len(synced_again), 0)

        # 删除自动同步的来源记忆后，后续 WebUI 列表刷新不得从原始日志重新生成它。
        bili_memory = next(item for item in synced if item["source_kind"] == "bilibili_browse")
        self.assertTrue(self.store.delete_memory(bili_memory["id"]))
        synced_after_delete = self.store.sync_recent_memories(subject_id="master", role_id="default_xingli")
        self.assertFalse(any(item["source_kind"] == "bilibili_browse" for item in synced_after_delete))

        # 3. 验证长期/短期、刷B站/主动聊天来源相互独立筛选
        durable_only = self.store.list_memories(subject_id="master", role_id="default_xingli", exclude_short=True)
        self.assertEqual(len(durable_only), 1)
        short_only = self.store.list_memories(subject_id="master", role_id="default_xingli", retention="short")
        self.assertEqual(len(short_only), 2)
        ordinary_short = self.store.list_memories(
            subject_id="master", role_id="default_xingli", retention="short",
            exclude_source_kinds=["bilibili_browse", "proactive"],
        )
        self.assertEqual(len(ordinary_short), 0)
        bili_only = self.store.list_memories(subject_id="master", role_id="default_xingli", source_kind="bilibili_browse")
        self.assertEqual(len(bili_only), 1)
        proactive_only = self.store.list_memories(subject_id="master", role_id="default_xingli", source_kind="proactive")
        self.assertEqual(len(proactive_only), 1)

        st = self.store.stats(subject_id="master", role_id="default_xingli")
        self.assertEqual(st["durable"], 1)
        self.assertEqual(st["short"], 2)
        self.assertEqual(st["bilibili_browse"], 1)
        self.assertEqual(st["proactive"], 1)

        # 4. 验证按来源清理刷B站与主动聊天记忆
        self.assertEqual(self.store.delete_by_source_kind(subject_id="master", role_id="default_xingli", source_kind="bilibili_browse"), 1)
        self.assertEqual(self.store.delete_by_source_kind(subject_id="master", role_id="default_xingli", source_kind="proactive"), 1)
        self.assertEqual(self.store.stats(subject_id="master", role_id="default_xingli")["short"], 0)


