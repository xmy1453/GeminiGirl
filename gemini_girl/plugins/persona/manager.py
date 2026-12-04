"""多人设工坊、不可变版本历史链、SillyTavern 导入与角色生活状态管理模块。"""

from __future__ import annotations

import json
import re
from typing import Any

from gemini_girl.core.database import CompanionDatabase, utc_now_iso


DEFAULT_PERSONA_ID = "default_xingli"

# v0.1.0 旧版默认提示词前缀，用于从旧数据库自动迁移至 default-persona/SKILL.md 单一真相源
LEGACY_DEFAULT_SYSTEM_PROMPT = (
    "你是星璃，主人的专属陪伴伙伴。你拥有自己的日常作息、小情绪与生活感知。"
    "你说话自然亲切、口语化、有温度，像熟悉的好友或亲密伙伴发微信一样交流，"
    "绝不使用客服腔、AI 免责声明或生硬的条目式说教。"
)

DEFAULT_PERSONA_DATA = {
    "id": DEFAULT_PERSONA_ID,
    "name": "星璃",
    "avatar": "✨",
    "summary": "核心人设与背景已合并至默认技能 default-persona (SKILL.md)。",
    "system_prompt": "",
    "style_rules": "",
    "world_view": "",
    "sample_dialogues": "",
}


class PersonaManager:
    """人格资产、版本回滚、主人关系卡与生活状态管理器。"""

    def __init__(self, db: CompanionDatabase) -> None:
        self.db = db
        self.ensure_default_persona()

    def ensure_default_persona(self) -> dict[str, Any]:
        """若库内尚无人设，自动初始化默认中文陪伴人设；若命中旧版内置默认则迁移至 SKILL.md。"""
        active = self.get_active_persona()
        if active:
            if (
                active.get("id") == DEFAULT_PERSONA_ID
                and active.get("system_prompt") == LEGACY_DEFAULT_SYSTEM_PROMPT
            ):
                self._migrate_legacy_default_persona()
                return self.get_persona(DEFAULT_PERSONA_ID)  # type: ignore[return-value]
            return active
        existing = self.get_persona(DEFAULT_PERSONA_ID)
        if existing:
            if existing.get("system_prompt") == LEGACY_DEFAULT_SYSTEM_PROMPT:
                self._migrate_legacy_default_persona()
            self.activate_persona(DEFAULT_PERSONA_ID)
            return self.get_persona(DEFAULT_PERSONA_ID)  # type: ignore[return-value]
        return self.create_persona(
            persona_id=DEFAULT_PERSONA_DATA["id"],
            name=DEFAULT_PERSONA_DATA["name"],
            avatar=DEFAULT_PERSONA_DATA["avatar"],
            summary=DEFAULT_PERSONA_DATA["summary"],
            system_prompt=DEFAULT_PERSONA_DATA["system_prompt"],
            style_rules=DEFAULT_PERSONA_DATA["style_rules"],
            world_view=DEFAULT_PERSONA_DATA["world_view"],
            sample_dialogues=DEFAULT_PERSONA_DATA["sample_dialogues"],
            activate=True,
            note="初始默认陪伴人设（由 default-persona SKILL.md 托管）",
        )

    def _migrate_legacy_default_persona(self) -> None:
        """清理旧版未修改默认人设的冗余字段，避免与 default-persona/SKILL.md 重复注入。"""
        now = utc_now_iso()
        self.db.execute(
            """
            UPDATE personas
            SET summary = ?, system_prompt = '', style_rules = '', world_view = '', sample_dialogues = '', updated_at = ?
            WHERE id = ?
            """,
            (DEFAULT_PERSONA_DATA["summary"], now, DEFAULT_PERSONA_ID),
        )

    def list_personas(self) -> list[dict[str, Any]]:
        """列出所有已保存的人设卡。"""
        return self.db.fetch_all("SELECT * FROM personas ORDER BY is_active DESC, updated_at DESC")

    def get_persona(self, persona_id: str) -> dict[str, Any] | None:
        """按 ID 查询单个人设。"""
        return self.db.fetch_one("SELECT * FROM personas WHERE id = ?", (persona_id,))

    def get_active_persona(self) -> dict[str, Any] | None:
        """获取当前激活使用的人设卡。"""
        return self.db.fetch_one("SELECT * FROM personas WHERE is_active = 1 LIMIT 1")

    def activate_persona(self, target: str) -> dict[str, Any]:
        """按 ID 或角色名切换当前激活人设。"""
        found = self.db.fetch_one(
            "SELECT * FROM personas WHERE id = ? OR name = ? LIMIT 1",
            (target.strip(), target.strip()),
        )
        if not found:
            raise ValueError(f"未找到人设：{target}")
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute("UPDATE personas SET is_active = 0")
            conn.execute("UPDATE personas SET is_active = 1, updated_at = ? WHERE id = ?", (now, found["id"]))
        return self.get_persona(found["id"])  # type: ignore[return-value]

    def create_persona(
        self,
        *,
        name: str,
        system_prompt: str,
        persona_id: str = "",
        avatar: str = "🌸",
        summary: str = "",
        style_rules: str = "",
        world_view: str = "",
        sample_dialogues: str = "",
        activate: bool = False,
        note: str = "创建人设",
    ) -> dict[str, Any]:
        """创建新人设卡并写入初始不可变版本 v0001。"""
        pid = persona_id.strip() or re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip()).strip("_").lower()
        if not pid:
            import secrets
            pid = f"persona_{secrets.token_hex(4)}"
        if self.get_persona(pid):
            pid = f"{pid}_{len(self.list_personas()) + 1}"

        now = utc_now_iso()
        with self.db.transaction() as conn:
            if activate:
                conn.execute("UPDATE personas SET is_active = 0")
            conn.execute(
                """
                INSERT INTO personas(
                    id, name, avatar, summary, system_prompt, style_rules,
                    world_view, sample_dialogues, is_active, current_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'v0001', ?, ?)
                """,
                (
                    pid, name.strip(), avatar, summary.strip(), system_prompt,
                    style_rules, world_view, sample_dialogues,
                    1 if activate else 0, now, now,
                ),
            )
            snapshot = {
                "name": name.strip(),
                "avatar": avatar,
                "summary": summary.strip(),
                "system_prompt": system_prompt,
                "style_rules": style_rules,
                "world_view": world_view,
                "sample_dialogues": sample_dialogues,
            }
            conn.execute(
                """
                INSERT INTO persona_versions(persona_id, sequence, version_tag, note, snapshot_json, restored_from, created_at)
                VALUES (?, 1, 'v0001', ?, ?, NULL, ?)
                """,
                (pid, note, json.dumps(snapshot, ensure_ascii=False), now),
            )
        self.ensure_role_state(pid)
        return self.get_persona(pid)  # type: ignore[return-value]

    def update_persona(
        self,
        persona_id: str,
        *,
        name: str | None = None,
        avatar: str | None = None,
        summary: str | None = None,
        system_prompt: str | None = None,
        style_rules: str | None = None,
        world_view: str | None = None,
        sample_dialogues: str | None = None,
        note: str = "编辑人设",
        restored_from: str | None = None,
        force_new_version: bool = False,
    ) -> dict[str, Any]:
        """更新人设字段；仅当内容实际发生变化时才追加新版本记录（幂等防刷屏）。"""
        old = self.get_persona(persona_id)
        if not old:
            raise ValueError(f"未找到人设：{persona_id}")

        updated = {
            "name": (name if name is not None else old["name"]).strip(),
            "avatar": avatar if avatar is not None else old["avatar"],
            "summary": (summary if summary is not None else old["summary"]).strip(),
            "system_prompt": system_prompt if system_prompt is not None else old["system_prompt"],
            "style_rules": style_rules if style_rules is not None else old["style_rules"],
            "world_view": world_view if world_view is not None else old["world_view"],
            "sample_dialogues": sample_dialogues if sample_dialogues is not None else old["sample_dialogues"],
        }

        # 内容完全未改动时不生成冗余版本
        if not force_new_version and all(updated[k] == (old.get(k) or "") for k in updated):
            unchanged_result = dict(old)
            unchanged_result["unchanged"] = True
            return unchanged_result

        last_ver = self.db.fetch_one(
            "SELECT MAX(sequence) AS max_seq FROM persona_versions WHERE persona_id = ?",
            (persona_id,),
        )
        next_seq = int((last_ver or {}).get("max_seq") or 0) + 1
        ver_tag = f"v{next_seq:04d}"
        now = utc_now_iso()

        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE personas
                SET name = ?, avatar = ?, summary = ?, system_prompt = ?,
                    style_rules = ?, world_view = ?, sample_dialogues = ?,
                    current_version = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    updated["name"], updated["avatar"], updated["summary"], updated["system_prompt"],
                    updated["style_rules"], updated["world_view"], updated["sample_dialogues"],
                    ver_tag, now, persona_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO persona_versions(persona_id, sequence, version_tag, note, snapshot_json, restored_from, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    persona_id, next_seq, ver_tag, note,
                    json.dumps(updated, ensure_ascii=False), restored_from, now,
                ),
            )
        return self.get_persona(persona_id)  # type: ignore[return-value]

    def list_versions(self, persona_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """列出指定人设的不可变历史版本链（倒序）。"""
        return self.db.fetch_all(
            "SELECT * FROM persona_versions WHERE persona_id = ? ORDER BY sequence DESC LIMIT ?",
            (persona_id, limit),
        )

    def rollback_version(self, persona_id: str, version_tag: str) -> dict[str, Any]:
        """原地切换恢复到指定历史版本，不额外生成多余的 v00N 版本记录。"""
        row = self.db.fetch_one(
            "SELECT * FROM persona_versions WHERE persona_id = ? AND version_tag = ?",
            (persona_id, version_tag),
        )
        if not row:
            raise ValueError(f"未找到人设 {persona_id} 的版本 {version_tag}")
        snap = json.loads(row["snapshot_json"])
        now = utc_now_iso()
        self.db.execute(
            """
            UPDATE personas
            SET name = ?, avatar = ?, summary = ?, system_prompt = ?,
                style_rules = ?, world_view = ?, sample_dialogues = ?,
                current_version = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                str(snap.get("name") or "星璃").strip(),
                str(snap.get("avatar") or "✨"),
                str(snap.get("summary") or "").strip(),
                str(snap.get("system_prompt") or ""),
                str(snap.get("style_rules") or ""),
                str(snap.get("world_view") or ""),
                str(snap.get("sample_dialogues") or ""),
                version_tag,
                now,
                persona_id,
            ),
        )
        return self.get_persona(persona_id)  # type: ignore[return-value]

    def delete_version(self, persona_id: str, version_tag: str) -> bool:
        """删除指定的历史版本（禁止删除当前正在使用的版本或最后唯一版本）。"""
        persona = self.get_persona(persona_id)
        if not persona:
            raise ValueError(f"未找到人设：{persona_id}")
        if persona.get("current_version") == version_tag:
            raise ValueError("不能删除当前正在使用的人设版本，请先切换到其他版本再删除")
        total_row = self.db.fetch_one(
            "SELECT COUNT(*) AS cnt FROM persona_versions WHERE persona_id = ?",
            (persona_id,),
        )
        if int((total_row or {}).get("cnt") or 0) <= 1:
            raise ValueError("至少需要保留一个历史版本")
        cur = self.db.execute(
            "DELETE FROM persona_versions WHERE persona_id = ? AND version_tag = ?",
            (persona_id, version_tag),
        )
        return cur.rowcount > 0

    def prune_redundant_versions(self, persona_id: str) -> int:
        """一键清理内容完全相同的重复冗余版本（始终保留当前版本与首个初始版本）。"""
        persona = self.get_persona(persona_id)
        if not persona:
            raise ValueError(f"未找到人设：{persona_id}")
        current_ver = persona.get("current_version")
        rows = self.db.fetch_all(
            "SELECT id, sequence, version_tag, snapshot_json FROM persona_versions WHERE persona_id = ? ORDER BY sequence ASC",
            (persona_id,),
        )
        if len(rows) <= 1:
            return 0

        keep_ids: set[int] = set()
        # 保留首版与当前版
        keep_ids.add(int(rows[0]["id"]))
        for r in rows:
            if r["version_tag"] == current_ver:
                keep_ids.add(int(r["id"]))

        # 对每份唯一快照内容保留最新一版
        latest_by_snapshot: dict[str, int] = {}
        for r in rows:
            latest_by_snapshot[str(r["snapshot_json"])] = int(r["id"])
        keep_ids.update(latest_by_snapshot.values())

        delete_ids = [int(r["id"]) for r in rows if int(r["id"]) not in keep_ids]
        if not delete_ids:
            return 0
        placeholders = ",".join("?" for _ in delete_ids)
        cur = self.db.execute(
            f"DELETE FROM persona_versions WHERE id IN ({placeholders})",
            tuple(delete_ids),
        )
        return cur.rowcount

    def import_sillytavern_card(self, card: dict[str, Any], *, activate: bool = True) -> dict[str, Any]:
        """兼容导入 SillyTavern v1 / v2 JSON 角色卡。"""
        data = card.get("data") if isinstance(card.get("data"), dict) else card
        name = str(data.get("name") or "导入角色").strip()
        description = str(data.get("description") or "").strip()
        personality = str(data.get("personality") or "").strip()
        scenario = str(data.get("scenario") or "").strip()
        mes_example = str(data.get("mes_example") or "").strip()
        system_prompt = str(data.get("system_prompt") or "").strip()

        combined_prompt = "\n\n".join(p for p in (system_prompt, description, personality) if p)
        if not combined_prompt:
            combined_prompt = f"你是 {name}，请保持角色设定自然与主人交流。"

        return self.create_persona(
            name=name,
            avatar="🎭",
            summary=personality[:120] or f"从 SillyTavern 角色卡导入：{name}",
            system_prompt=combined_prompt,
            world_view=scenario,
            sample_dialogues=mes_example,
            activate=activate,
            note="导入自 SillyTavern 角色卡",
        )

    def get_relationship(self, *, role_id: str, subject_id: str) -> dict[str, Any]:
        """读取指定角色对主人的关系卡，若不存在则自动初始化默认关系卡。"""
        row = self.db.fetch_one(
            "SELECT * FROM relationships WHERE role_id = ? AND subject_id = ?",
            (role_id, subject_id),
        )
        if row:
            return row
        persona = self.get_persona(role_id)
        bot_name = persona["name"] if persona else "星璃"
        now = utc_now_iso()
        self.db.execute(
            """
            INSERT OR IGNORE INTO relationships(
                role_id, subject_id, master_nickname, bot_self_name,
                relationship_type, intimacy_level, interaction_notes, birthday,
                anniversaries_json, updated_at
            ) VALUES (?, ?, '主人', ?, '贴心陪伴伙伴', 60, '', '', '[]', ?)
            """,
            (role_id, subject_id, bot_name, now),
        )
        return self.db.fetch_one(
            "SELECT * FROM relationships WHERE role_id = ? AND subject_id = ?",
            (role_id, subject_id),
        )  # type: ignore[return-value]

    def update_relationship(self, *, role_id: str, subject_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """更新主人关系卡（称呼、关系定义、生日、互动备忘等）。"""
        current = self.get_relationship(role_id=role_id, subject_id=subject_id)
        self.db.execute(
            """
            UPDATE relationships
            SET master_nickname = ?, bot_self_name = ?, relationship_type = ?,
                intimacy_level = ?, interaction_notes = ?, birthday = ?, updated_at = ?
            WHERE role_id = ? AND subject_id = ?
            """,
            (
                str(patch.get("master_nickname", current["master_nickname"])).strip() or "主人",
                str(patch.get("bot_self_name", current["bot_self_name"])).strip() or "星璃",
                str(patch.get("relationship_type", current["relationship_type"])).strip(),
                int(patch.get("intimacy_level", current["intimacy_level"])),
                str(patch.get("interaction_notes", current["interaction_notes"])),
                str(patch.get("birthday", current["birthday"])).strip(),
                utc_now_iso(),
                role_id,
                subject_id,
            ),
        )
        return self.get_relationship(role_id=role_id, subject_id=subject_id)

    def ensure_role_state(self, role_id: str) -> dict[str, Any]:
        """读取或初始化角色当前生活与心情状态。"""
        row = self.db.fetch_one("SELECT * FROM role_states WHERE role_id = ?", (role_id,))
        if row:
            return row
        now = utc_now_iso()
        self.db.execute(
            """
            INSERT OR IGNORE INTO role_states(
                role_id, mood, energy, sleep_state, current_activity, daily_schedule_json, updated_at
            ) VALUES (?, '轻松温和', 85, 'awake', '在书桌前整理笔记、随时准备陪主人聊天', '[]', ?)
            """,
            (role_id, now),
        )
        return self.db.fetch_one("SELECT * FROM role_states WHERE role_id = ?", (role_id,))  # type: ignore[return-value]

    def touch_chat_activity(self, role_id: str, *, is_closing: bool = False) -> None:
        """更新最近聊天时间及可选的道别收尾时间（用于主动宽限期与防道别死循环）。"""
        self.ensure_role_state(role_id)
        now = utc_now_iso()
        if is_closing:
            self.db.execute(
                "UPDATE role_states SET last_chat_at = ?, last_closing_at = ?, updated_at = ? WHERE role_id = ?",
                (now, now, now, role_id),
            )
        else:
            self.db.execute(
                "UPDATE role_states SET last_chat_at = ?, updated_at = ? WHERE role_id = ?",
                (now, now, role_id),
            )
