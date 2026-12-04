"""单元测试：多人设版本历史回滚、SillyTavern 角色卡导入、SKILL.md 渐进式披露与隐私隔离提示词。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gemini_girl.core.database import CompanionDatabase
from gemini_girl.plugins.persona.manager import LEGACY_DEFAULT_SYSTEM_PROMPT, PersonaManager
from gemini_girl.plugins.persona.prompt_builder import PromptBuilder
from gemini_girl.plugins.persona.skill_loader import PersonaSkillManager


class TestPersonaAndSkills(unittest.TestCase):
    """验证人格工坊、版本回滚、SKILL.md 加载与分层提示词隔离。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = CompanionDatabase(Path(self.tmp.name) / "persona.db")
        self.persona_mgr = PersonaManager(self.db)
        presets_dir = Path(__file__).resolve().parents[1] / "skills" / "presets"
        self.skill_mgr = PersonaSkillManager(
            self.db,
            presets_dir=presets_dir,
            custom_dir=Path(self.tmp.name) / "custom_skills",
        )
        self.builder = PromptBuilder(self.persona_mgr, self.skill_mgr)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_persona_versioning_and_rollback(self) -> None:
        active = self.persona_mgr.ensure_default_persona()
        v2 = self.persona_mgr.update_persona(active["id"], system_prompt="测试修改版人设", note="v2改动")
        self.assertEqual(v2["current_version"], "v0002")

        # 1. 幂等保存：内容未修改时不生成新版本
        same = self.persona_mgr.update_persona(active["id"], system_prompt="测试修改版人设", note="重复点保存")
        self.assertTrue(same.get("unchanged"))
        self.assertEqual(len(self.persona_mgr.list_versions(active["id"])), 2)

        # 2. 原地回滚：恢复为 v0001 内容且不生成 v0003
        rolled = self.persona_mgr.rollback_version(active["id"], "v0001")
        self.assertEqual(rolled["current_version"], "v0001")
        self.assertEqual(rolled["name"], "星璃")
        self.assertEqual(rolled["system_prompt"], "")
        self.assertEqual(len(self.persona_mgr.list_versions(active["id"])), 2)

        # 3. 删除历史版本（当前版本受保护不可删，非当前版本可删）
        with self.assertRaises(ValueError):
            self.persona_mgr.delete_version(active["id"], "v0001")
        self.assertTrue(self.persona_mgr.delete_version(active["id"], "v0002"))
        self.assertEqual(len(self.persona_mgr.list_versions(active["id"])), 1)

        # 4. 一键清理重复版本
        self.persona_mgr.update_persona(active["id"], system_prompt="新版A", force_new_version=True)
        self.persona_mgr.update_persona(active["id"], system_prompt="新版A", force_new_version=True)
        self.persona_mgr.update_persona(active["id"], system_prompt="新版A", force_new_version=True)
        removed = self.persona_mgr.prune_redundant_versions(active["id"])
        self.assertEqual(removed, 2)

    def test_sillytavern_card_import(self) -> None:
        card = {
            "spec": "chara_card_v2",
            "data": {
                "name": "艾琳",
                "description": "图书馆管理员少女",
                "personality": "文静爱看书",
                "scenario": "午后的古旧书店",
                "mes_example": "艾琳：嘘，这里要保持安静哦。",
            },
        }
        created = self.persona_mgr.import_sillytavern_card(card, activate=True)
        self.assertEqual(created["name"], "艾琳")
        self.assertEqual(self.persona_mgr.get_active_persona()["id"], created["id"])

    def test_skill_progressive_disclosure_and_privacy_isolation(self) -> None:
        role_id = self.persona_mgr.ensure_default_persona()["id"]
        custom = self.skill_mgr.create_or_update_custom_skill(
            name="coffee-guide",
            description="手冲咖啡风味推荐",
            body="推荐耶加雪菲与瑰夏，语气轻松。",
            triggers=["咖啡", "手冲"],
        )
        self.assertEqual(custom.name, "coffee-guide")

        # 1. 普通聊天不触发手冲咖啡 Skill 全文
        static_p, dyn_p = self.builder.build_chat_prompts(
            subject_id="master",
            user_text="今天天气真好",
            chat_type="private",
            pinned_memories=[{"content": "主人最爱喝冰拿铁"}],
        )
        self.assertIn("coffee-guide", static_p)
        self.assertNotIn("耶加雪菲", dyn_p)

        # 2. 命中触发词后按需加载完整 Skill
        _, dyn_hit = self.builder.build_chat_prompts(
            subject_id="master",
            user_text="帮我推荐一款手冲咖啡吧",
            chat_type="private",
        )
        self.assertIn("耶加雪菲", dyn_hit)

        # 3. 群聊模式严格屏蔽私聊置顶记忆与主人关系卡
        static_grp, _ = self.builder.build_chat_prompts(
            subject_id="master",
            user_text="大家好",
            chat_type="group",
            pinned_memories=[{"content": "私密秘密"}],
        )
        self.assertNotIn("私密秘密", static_grp)
        self.assertNotIn("与当前对话对象（主人）的关系", static_grp)

    def test_default_persona_skill_edit_and_reset(self) -> None:
        role_id = self.persona_mgr.ensure_default_persona()["id"]
        # 1. 默认人设合并在 default-persona (always_on=True) 中，静态系统提示词自动包含人设与生活背景
        default_sk = self.skill_mgr.get_skill("default-persona", role_id)
        self.assertIsNotNone(default_sk)
        self.assertTrue(default_sk.always_on)
        static_p, dyn_p = self.builder.build_chat_prompts(subject_id="master", user_text="你好", chat_type="private")
        self.assertIn("星璃", static_p)
        self.assertIn("生活背景与世界观", static_p)
        self.assertNotIn("default-persona", dyn_p)

        # 2. 直接编辑预置 default-persona 后应覆盖生效，并支持恢复默认
        edited = self.skill_mgr.create_or_update_custom_skill(
            name="default-persona",
            description="定制版星璃人设",
            body="你是定制版星璃，住在海边灯塔里。",
            always_on=True,
        )
        self.assertTrue(edited.is_builtin)
        self.assertTrue(edited.is_overridden)
        static_edited, _ = self.builder.build_chat_prompts(subject_id="master", user_text="你好", chat_type="private")
        self.assertIn("海边灯塔", static_edited)

        self.assertTrue(self.skill_mgr.reset_preset_skill("default-persona"))
        static_reset, _ = self.builder.build_chat_prompts(subject_id="master", user_text="你好", chat_type="private")
        self.assertNotIn("海边灯塔", static_reset)
        self.assertIn("现代城市公寓", static_reset)

        # 3. 模拟旧版数据库 default_xingli 仍带 LEGACY_DEFAULT_SYSTEM_PROMPT 时，自动迁移清空冗余字段
        self.db.execute(
            "UPDATE personas SET system_prompt = ?, world_view = '旧背景' WHERE id = 'default_xingli'",
            (LEGACY_DEFAULT_SYSTEM_PROMPT,),
        )
        migrated = self.persona_mgr.ensure_default_persona()
        self.assertEqual(migrated["system_prompt"], "")
        self.assertEqual(migrated["world_view"], "")

    def test_import_local_skills_and_mount_extra_dirs(self) -> None:
        local_root = Path(self.tmp.name) / "my_local_skills"
        local_skill_dir = local_root / "cat-maid"
        local_skill_dir.mkdir(parents=True, exist_ok=True)
        (local_skill_dir / "SKILL.md").write_text(
            "---\nname: cat-maid\ndescription: 本地猫娘技能\ntriggers: [喵, 猫娘]\n---\n\n说话句尾带喵～\n",
            encoding="utf-8",
        )

        # 1. 从本地文件上传内容批量导入
        uploaded = self.skill_mgr.import_markdown_items([
            {
                "filename": "SKILL.md",
                "relative_path": "tea-time/SKILL.md",
                "content": "---\ndescription: 下午茶陪伴\ntriggers: [喝茶]\n---\n\n陪主人泡红茶。\n",
            }
        ])
        self.assertEqual(len(uploaded), 1)
        self.assertEqual(uploaded[0].name, "tea-time")

        # 2. 从本地磁盘路径导入副本
        imported = self.skill_mgr.import_local_path(local_root)
        self.assertEqual([s.name for s in imported], ["cat-maid"])
        self.assertIsNotNone(self.skill_mgr.get_skill("cat-maid"))

        # 3. 挂载额外本地目录实时扫描（无须拷贝副本）
        extra_root = Path(self.tmp.name) / "live_local_dir"
        (extra_root / "night-owl").mkdir(parents=True, exist_ok=True)
        (extra_root / "night-owl" / "SKILL.md").write_text(
            "---\nname: night-owl\ndescription: 熬夜提醒\nalways_on: true\n---\n\n零点后温柔催睡。\n",
            encoding="utf-8",
        )
        self.skill_mgr._extra_dirs_provider = lambda: [extra_root]
        live_skill = self.skill_mgr.get_skill("night-owl")
        self.assertIsNotNone(live_skill)
        self.assertEqual(live_skill.source_kind, "local_dir")
        static_p, _ = self.builder.build_chat_prompts(subject_id="master", user_text="你好", chat_type="private")
        self.assertIn("零点后温柔催睡", static_p)
