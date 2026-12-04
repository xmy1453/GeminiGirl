"""SKILL.md 人设技能包扫描、解析与渐进式披露按需激活器。

完全兼容 Antigravity 标准 skills/<name>/SKILL.md 格式（YAML Frontmatter + Markdown 正文），
同时支持在线新建、编辑自定义人设技能，并按触发词或显式点名按需注入上下文以节省 Token。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
from typing import Any, Callable

from gemini_girl.core.database import CompanionDatabase, utc_now_iso


@dataclass(slots=True)
class SkillPackage:
    """解析后的 SKILL.md 技能包元数据与正文。"""

    name: str
    description: str
    body: str
    triggers: list[str] = field(default_factory=list)
    always_on: bool = False
    source_path: str = ""
    source_kind: str = "preset"
    is_builtin: bool = True
    is_overridden: bool = False
    enabled_for_persona: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "body": self.body,
            "triggers": list(self.triggers),
            "always_on": self.always_on,
            "source_path": self.source_path,
            "source_kind": self.source_kind,
            "is_builtin": self.is_builtin,
            "is_overridden": self.is_overridden,
            "enabled": self.enabled_for_persona,
        }


def parse_skill_markdown(raw_text: str, *, fallback_name: str = "") -> tuple[str, str, list[str], bool, str]:
    """纯 Python 解析标准 SKILL.md（YAML Frontmatter + Markdown 正文，不依赖 PyYAML）。"""
    text = (raw_text or "").replace("\r\n", "\n").strip()
    name = fallback_name
    description = ""
    triggers: list[str] = []
    always_on = False
    body = text

    if text.startswith("---\n"):
        end_idx = text.find("\n---", 4)
        if end_idx != -1:
            fm_block = text[4:end_idx]
            body = text[end_idx + 4 :].strip()
            for line in fm_block.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if ":" in stripped:
                    k, v = stripped.split(":", 1)
                    k = k.strip().lower()
                    v = v.strip().strip('"').strip("'")
                    if k == "name" and v:
                        name = v
                    elif k == "description" and v:
                        description = v
                    elif k == "always_on":
                        always_on = v.lower() in ("true", "1", "yes", "on")
                    elif k == "triggers" and v:
                        # 支持逗号分隔或 [a, b] 数组简写
                        v_clean = v.strip("[]")
                        triggers = [t.strip().strip('"').strip("'") for t in re.split(r"[,，]+", v_clean) if t.strip()]

    return name or "unnamed-skill", description or "扩展陪伴人设技能", triggers, always_on, body


class PersonaSkillManager:
    """人设 Skill 技能包管理器（扫描预置 + 自定义创建 + 人设绑定 + 渐进式披露）。"""

    def __init__(
        self,
        db: CompanionDatabase,
        *,
        presets_dir: str | Path,
        custom_dir: str | Path,
        extra_dirs_provider: Callable[[], list[str | Path]] | None = None,
    ) -> None:
        self.db = db
        self.presets_dir = Path(presets_dir)
        self.custom_dir = Path(custom_dir)
        self.custom_dir.mkdir(parents=True, exist_ok=True)
        self._extra_dirs_provider = extra_dirs_provider

    @staticmethod
    def _iter_skill_files(directory: Path) -> list[Path]:
        """收集目录下的 SKILL.md（兼容直接传入单技能目录或包含多个子技能的根目录）。"""
        if not directory.exists() or not directory.is_dir():
            return []
        files: list[Path] = []
        direct_file = directory / "SKILL.md"
        if direct_file.is_file():
            files.append(direct_file)
        for child_file in sorted(directory.glob("*/SKILL.md")):
            if child_file != direct_file:
                files.append(child_file)
        return files

    def scan_all_skills(self, persona_id: str | None = None) -> list[SkillPackage]:
        """扫描预置、用户挂载本地目录与自定义 SKILL.md，并结合数据库记录标记当前人设是否启用。"""
        binding_map: dict[str, bool] = {}
        if persona_id:
            rows = self.db.fetch_all(
                "SELECT skill_name, enabled FROM persona_skills WHERE persona_id = ?",
                (persona_id,),
            )
            binding_map = {r["skill_name"]: bool(r["enabled"]) for r in rows}

        scan_sources: list[tuple[Path, str]] = [(self.presets_dir, "preset")]
        if self._extra_dirs_provider is not None:
            for raw_dir in self._extra_dirs_provider():
                text = str(raw_dir).strip()
                if text:
                    scan_sources.append((Path(text).expanduser(), "local_dir"))
        scan_sources.append((self.custom_dir, "custom"))

        packages: dict[str, SkillPackage] = {}
        preset_names: set[str] = set()
        for directory, src_kind in scan_sources:
            is_builtin = src_kind == "preset"
            for skill_md in self._iter_skill_files(directory):
                try:
                    raw = skill_md.read_text(encoding="utf-8")
                except OSError:
                    continue
                name, desc, triggers, always_on, body = parse_skill_markdown(raw, fallback_name=skill_md.parent.name)
                if is_builtin:
                    preset_names.add(name)
                enabled = binding_map.get(name, True)
                is_preset_item = is_builtin or (name in preset_names)
                packages[name] = SkillPackage(
                    name=name,
                    description=desc,
                    body=body,
                    triggers=triggers,
                    always_on=always_on,
                    source_path=str(skill_md),
                    source_kind=src_kind,
                    is_builtin=is_preset_item,
                    is_overridden=(src_kind == "custom") and (name in preset_names),
                    enabled_for_persona=enabled,
                )
        # 常驻人设 Skill（尤其是 default-persona）优先排在最前
        return sorted(
            packages.values(),
            key=lambda s: (0 if s.name == "default-persona" else (1 if s.always_on else 2), 0 if s.is_builtin else 1, s.name),
        )

    def get_skill(self, skill_name: str, persona_id: str | None = None) -> SkillPackage | None:
        """按名称获取单个 Skill 详情。"""
        target = (skill_name or "").strip().lower()
        for skill in self.scan_all_skills(persona_id):
            if skill.name.lower() == target:
                return skill
        return None

    def set_skill_enabled(self, persona_id: str, skill_name: str, enabled: bool) -> bool:
        """为指定人设挂载开启或关闭某个 Skill。"""
        all_skills = {s.name for s in self.scan_all_skills()}
        if skill_name not in all_skills:
            return False
        self.db.execute(
            """
            INSERT INTO persona_skills(persona_id, skill_name, enabled, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(persona_id, skill_name) DO UPDATE SET enabled = excluded.enabled, updated_at = excluded.updated_at
            """,
            (persona_id, skill_name, 1 if enabled else 0, utc_now_iso()),
        )
        return True

    def create_or_update_custom_skill(
        self,
        *,
        name: str,
        description: str = "",
        body: str = "",
        triggers: list[str] | None = None,
        always_on: bool = False,
        raw_markdown: str = "",
    ) -> SkillPackage:
        """在线创建或更新一个 SKILL.md 技能包（支持直接编辑预设技能并保存在 custom_dir 覆盖）。"""
        if raw_markdown and raw_markdown.strip():
            parsed_name, parsed_desc, parsed_triggers, parsed_always, parsed_body = parse_skill_markdown(
                raw_markdown, fallback_name=name,
            )
            name = name.strip() or parsed_name
            description = description.strip() or parsed_desc
            if triggers is None:
                triggers = parsed_triggers
            always_on = bool(always_on or parsed_always)
            body = body.strip() or parsed_body

        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip()).strip("-").lower()
        if not slug:
            raise ValueError("Skill 名称必须包含有效英文或数字字符")
        if not body.strip():
            raise ValueError("SKILL.md 正文不能为空")
        skill_dir = self.custom_dir / slug
        skill_dir.mkdir(parents=True, exist_ok=True)
        clean_triggers = [t.strip() for t in (triggers or []) if str(t).strip()]
        trigger_str = ", ".join(clean_triggers)
        md_content = (
            f"---\n"
            f"name: {slug}\n"
            f"description: {description.strip() or '扩展陪伴人设技能'}\n"
            f"always_on: {'true' if always_on else 'false'}\n"
            f"triggers: [{trigger_str}]\n"
            f"---\n\n"
            f"{body.strip()}\n"
        )
        target_file = skill_dir / "SKILL.md"
        target_file.write_text(md_content, encoding="utf-8")
        is_preset = (self.presets_dir / slug / "SKILL.md").exists()
        return SkillPackage(
            name=slug,
            description=description.strip() or "扩展陪伴人设技能",
            body=body.strip(),
            triggers=clean_triggers,
            always_on=bool(always_on),
            source_path=str(target_file),
            source_kind="custom",
            is_builtin=is_preset,
            is_overridden=is_preset,
            enabled_for_persona=True,
        )

    @staticmethod
    def _infer_fallback_name(filename: str, relative_path: str = "") -> str:
        """根据文件名或相对路径推断合理的 Skill 英文标识回退名。"""
        rel_parts = [part for part in relative_path.replace("\\", "/").split("/") if part]
        fname = Path(filename or (rel_parts[-1] if rel_parts else "custom-skill")).name
        if fname.lower() == "skill.md" and len(rel_parts) >= 2:
            return rel_parts[-2]
        stem = Path(fname).stem
        if stem.lower() == "skill":
            return "local-skill"
        return stem or "local-skill"

    def import_markdown_items(self, items: list[dict[str, str]]) -> list[SkillPackage]:
        """批量导入前端选择器上传的本地 SKILL.md / .md 文件内容到 custom_dir。"""
        imported: list[SkillPackage] = []
        for item in items:
            raw = str(item.get("content") or "")
            if not raw.strip():
                continue
            filename = str(item.get("filename") or "")
            rel_path = str(item.get("relative_path") or "")
            fallback = self._infer_fallback_name(filename, rel_path)
            name, desc, triggers, always_on, body = parse_skill_markdown(raw, fallback_name=fallback)
            if not body.strip():
                continue
            pkg = self.create_or_update_custom_skill(
                name=name,
                description=desc,
                body=body,
                triggers=triggers,
                always_on=always_on,
            )
            imported.append(pkg)
        if not imported:
            raise ValueError("未在所选文件中解析到有效的 SKILL.md 或 Markdown 技能内容")
        return imported

    def import_local_path(self, raw_path: str | Path) -> list[SkillPackage]:
        """从本机磁盘文件或目录路径导入 SKILL.md 副本到 custom_dir。"""
        target = Path(str(raw_path or "").strip().strip('"').strip("'")).expanduser()
        if not str(raw_path or "").strip() or not target.exists():
            raise ValueError(f"本地路径不存在：{raw_path}")

        candidates: list[tuple[Path, str]] = []
        if target.is_file():
            fallback = target.parent.name if target.name.lower() == "skill.md" else target.stem
            candidates.append((target, fallback))
        elif target.is_dir():
            for skill_md in self._iter_skill_files(target):
                candidates.append((skill_md, skill_md.parent.name))
            if not candidates:
                for md_file in sorted(target.glob("*.md")):
                    if md_file.name.upper() not in ("README.MD", "AGENTS.MD"):
                        candidates.append((md_file, md_file.stem))
        if not candidates:
            raise ValueError(f"在路径中未找到 SKILL.md 或 .md 技能文件：{target}")

        imported: list[SkillPackage] = []
        for file_path, fallback in candidates:
            raw = file_path.read_text(encoding="utf-8")
            name, desc, triggers, always_on, body = parse_skill_markdown(raw, fallback_name=fallback)
            if not body.strip():
                continue
            imported.append(
                self.create_or_update_custom_skill(
                    name=name,
                    description=desc,
                    body=body,
                    triggers=triggers,
                    always_on=always_on,
                )
            )
        if not imported:
            raise ValueError(f"未在路径中解析到有效的技能正文：{target}")
        return imported

    def reset_preset_skill(self, skill_name: str) -> bool:
        """恢复某个预置 Skill 的默认 SKILL.md（删除 custom_dir 中的用户覆盖副本）。"""
        target = self._custom_skill_delete_target(skill_name)
        if target is None or not (self.presets_dir / target.name / "SKILL.md").is_file():
            return False
        shutil.rmtree(target)
        return True

    def delete_custom_skill(self, skill_name: str) -> bool:
        """删除用户自定义的 Skill 目录（内置预置 Skill 受保护不允许删除，仅可停用或恢复默认）。"""
        target = self._custom_skill_delete_target(skill_name)
        if target is None or (self.presets_dir / target.name / "SKILL.md").is_file():
            return False
        shutil.rmtree(target)
        self.db.execute("DELETE FROM persona_skills WHERE skill_name = ?", (target.name,))
        return True

    def _custom_skill_delete_target(self, skill_name: str) -> Path | None:
        slug = (skill_name or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9_-]+", slug):
            return None
        root = self.custom_dir.resolve()
        target = root / slug
        if target.is_symlink() or target.resolve() != target or not (target / "SKILL.md").is_file():
            return None
        return target

    def get_always_on_skills(self, persona_id: str) -> list[SkillPackage]:
        """获取所有启用且标记为 always_on 的核心人设/常驻 Skill。"""
        return [s for s in self.scan_all_skills(persona_id) if s.enabled_for_persona and s.always_on]

    def build_skill_catalog_prompt(self, persona_id: str) -> str:
        """生成用于静态系统提示词的按需 Skill 目录（渐进式披露第一层，排除已全文常驻的 always_on Skill）。"""
        enabled_skills = [
            s for s in self.scan_all_skills(persona_id) if s.enabled_for_persona and not s.always_on
        ]
        if not enabled_skills:
            return ""
        lines = ["【已挂载陪伴技能目录（情境匹配时按对应技能规范回应）】"]
        for s in enabled_skills:
            lines.append(f"- {s.name}: {s.description}")
        return "\n".join(lines)

    def match_and_load_active_skills(self, persona_id: str, user_text: str) -> list[SkillPackage]:
        """根据当轮用户输入按需激活匹配的按需型 SKILL.md 完整正文（渐进式披露第二层）。"""
        text_lower = (user_text or "").lower()
        if not text_lower:
            return []
        enabled_skills = [
            s for s in self.scan_all_skills(persona_id) if s.enabled_for_persona and not s.always_on
        ]
        matched: list[SkillPackage] = []
        for skill in enabled_skills:
            if skill.name.lower() in text_lower:
                matched.append(skill)
                continue
            if any(trig.lower() in text_lower for trig in skill.triggers if trig.strip()):
                matched.append(skill)
        return matched[:2]
