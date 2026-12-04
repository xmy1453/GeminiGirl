"""GeminiGirl 总控装配器（Runtime）。

统一装配配置、SQLite 数据库、Antigravity 模型网关、记忆/人格/Skill/主动聊天/B站直播子插件
以及五大聊天平台适配器，并提供同构的 dispatch_action() 业务分发接口供 MCP 与 WebUI 共用。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import secrets
from typing import Any

from gemini_girl.adapters.base import BaseChannelAdapter
from gemini_girl.adapters.discord_bot import DiscordAdapter
from gemini_girl.adapters.feishu import FeishuAdapter
from gemini_girl.adapters.qq_official import QQOfficialBotAdapter
from gemini_girl.adapters.qq_onebot import QQOneBotAdapter
from gemini_girl.adapters.telegram import TelegramAdapter
from gemini_girl.adapters.wechat import WeChatAdapter
from gemini_girl.antigravity.connector import QuotaOrUnavailableError, UnifiedModelGateway
from gemini_girl.antigravity.model_registry import BUILTIN_ANTIGRAVITY_MODELS, ModelRegistry
from gemini_girl.core.commands import CommandRouter
from gemini_girl.core.config import AppConfigManager, mask_config_tree
from gemini_girl.core.database import CompanionDatabase, utc_now_iso
from gemini_girl.core.image_gen import ImageGenerationService
from gemini_girl.core.models import OutboundMessage, UnifiedMessage
from gemini_girl.core.pipeline import CompanionPipeline
from gemini_girl.core.runtime_logs import LOG_LEVELS, RuntimeLogs
from gemini_girl.core.tts import EdgeTTSService
from gemini_girl.core.vision import prepare_image_from_bytes
from gemini_girl.plugins.bilibili_browse.service import BilibiliBrowseService
from gemini_girl.plugins.bilibili_live.service import BilibiliLiveService
from gemini_girl.plugins.memory.extractor import MemoryExtractor
from gemini_girl.plugins.memory.store import MemoryStore
from gemini_girl.plugins.persona.manager import PersonaManager
from gemini_girl.plugins.persona.prompt_builder import PromptBuilder
from gemini_girl.plugins.persona.skill_loader import PersonaSkillManager
from gemini_girl.plugins.proactive.config import PROACTIVE_PRESETS, apply_frequency_preset
from gemini_girl.plugins.proactive.scheduler import ProactiveScheduler


logger = logging.getLogger("gemini_girl.runtime")


class GeminiGirlRuntime:
    """GeminiGirl 陪伴机器人统一核心运行时。"""

    def __init__(self, *, data_dir: str | Path | None = None, project_root: str | Path | None = None) -> None:
        self.project_root = Path(project_root) if project_root else Path(__file__).resolve().parents[1]
        self.config_mgr = AppConfigManager(data_dir=data_dir or (self.project_root / "data"))
        self.db = CompanionDatabase(self.config_mgr.data_dir / "companion.db")

        self.model_registry = ModelRegistry(self.config_mgr)
        self.gateway = UnifiedModelGateway(self.config_mgr, self.model_registry)

        self.memory_store = MemoryStore(self.db)
        self.memory_extractor = MemoryExtractor(self.memory_store, self.gateway)

        self.persona_mgr = PersonaManager(self.db)
        self.skill_mgr = PersonaSkillManager(
            self.db,
            presets_dir=self.project_root / "skills" / "presets",
            custom_dir=self.config_mgr.data_dir / "custom_skills",
            extra_dirs_provider=lambda: list(self.config_mgr.get_section("persona").get("local_skill_dirs") or []),
        )
        self.prompt_builder = PromptBuilder(self.persona_mgr, self.skill_mgr)

        self.tts_service = EdgeTTSService(self.config_mgr)
        self.image_gen = ImageGenerationService(self.config_mgr, self.model_registry)
        self.proactive_scheduler = ProactiveScheduler(
            db=self.db,
            config_mgr=self.config_mgr,
            gateway=self.gateway,
            persona_mgr=self.persona_mgr,
            memory_store=self.memory_store,
            prompt_builder=self.prompt_builder,
            deliver_fn=self._deliver_proactive_message,
        )
        self.bilibili_service = BilibiliLiveService(
            db=self.db,
            config_mgr=self.config_mgr,
            memory_store=self.memory_store,
            on_live_start=self.proactive_scheduler.push_live_start_event,
        )
        self.bilibili_browse_service = BilibiliBrowseService(
            db=self.db,
            config_mgr=self.config_mgr,
            gateway=self.gateway,
            persona_mgr=self.persona_mgr,
            memory_store=self.memory_store,
            deliver_fn=self._deliver_proactive_message,
        )

        self.command_router = CommandRouter(self)
        self.pipeline = CompanionPipeline(self)

        self.adapters: dict[str, BaseChannelAdapter] = self._init_adapters()
        self.runtime_logs = RuntimeLogs(self.config_mgr.get_all)
        logger.info("GeminiGirl 运行时已初始化")

    def _init_adapters(self) -> dict[str, BaseChannelAdapter]:
        ch_cfg = self.config_mgr.get_section("channels")
        return {
            "qq_official": QQOfficialBotAdapter(ch_cfg.get("qq_official", {}), self.pipeline.handle_incoming),
            "qq": QQOneBotAdapter(ch_cfg.get("qq", {}), self.pipeline.handle_incoming),
            "wechat": WeChatAdapter(ch_cfg.get("wechat", {}), self.pipeline.handle_incoming),
            "telegram": TelegramAdapter(ch_cfg.get("telegram", {}), self.pipeline.handle_incoming),
            "discord": DiscordAdapter(ch_cfg.get("discord", {}), self.pipeline.handle_incoming),
            "feishu": FeishuAdapter(ch_cfg.get("feishu", {}), self.pipeline.handle_incoming),
        }

    def start_background_services(self) -> None:
        """启动所有已启用通道适配器、主动聊天调度器与 B 站直播监听服务。"""
        ch_cfg = self.config_mgr.get_section("channels")
        for name, adapter in self.adapters.items():
            cfg = ch_cfg.get(name, {})
            adapter.update_config(cfg)
            if cfg.get("enabled"):
                adapter.start()
        self.proactive_scheduler.start()
        self.bilibili_service.start()
        self.bilibili_browse_service.start()
        logger.info("后台服务已启动；已启用通道：%s", ", ".join(name for name in self.adapters if ch_cfg.get(name, {}).get("enabled")) or "无")

    async def stop_all(self) -> None:
        """优雅关闭所有通道、调度器、模型连接池与数据库。"""
        try:
            self.pipeline.debounce.cancel_all()
            await self.proactive_scheduler.stop()
            await self.bilibili_service.stop()
            await self.bilibili_browse_service.stop()
            for adapter in self.adapters.values():
                await adapter.stop()
            await self.gateway.close()
            self.db.close()
        finally:
            self.runtime_logs.close()

    async def _deliver_proactive_message(self, channel: str, chat_id: str, text: str) -> bool:
        adapter = self.adapters.get(channel)
        if not adapter:
            return False
        audio = await self.tts_service.synthesize(text)
        return await adapter.send_direct(chat_id, OutboundMessage(text=text, audio_path=audio), chat_type="private")

    async def reload_channel(self, channel: str) -> dict[str, Any]:
        """热重载单个聊天通道的配置与连接状态。"""
        adapter = self.adapters.get(channel)
        if not adapter:
            raise ValueError(f"未知聊天通道：{channel}")
        cfg = self.config_mgr.get_section("channels").get(channel, {})
        await adapter.stop()
        adapter.update_config(cfg)
        if cfg.get("enabled"):
            adapter.start()
        return adapter.status_dict()

    async def dispatch_action(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """统一业务动作分发入口，供 MCP Server 工具与 WebUI HTTP API 共用。"""
        args = params or {}

        if action == "dashboard_state":
            return self._build_dashboard_state()

        if action == "runtime_logs":
            op = args.get("op", "list")
            if op == "list":
                after = args.get("after", 0)
                if type(after) is not int or after < 0:
                    raise ValueError("日志游标必须是非负整数")
                return {"ok": True, **self.runtime_logs.snapshot(stream_id=str(args.get("stream_id") or ""), after=after)}
            if op == "export":
                level = str(args.get("level") or "DEBUG").upper()
                if level not in LOG_LEVELS:
                    raise ValueError("不支持的日志级别")
                stream_id = str(args.get("stream_id") or "")
                first, last = args.get("first", 0), args.get("last", 0)
                if stream_id and (type(first) is not int or type(last) is not int or not 1 <= first <= last):
                    raise ValueError("日志导出范围无效")
                path = self.runtime_logs.export(self.config_mgr.data_dir, level, stream_id=stream_id, first=first, last=last)
                if path is None:
                    return {"ok": False, "error": "没有符合筛选条件的日志"}
                return {"ok": True, "path": str(path)}
            raise ValueError("不支持的日志操作")

        if action == "reset_defaults":
            self.config_mgr.reset_to_default()
            # 清理缓存目录（如 TTS 音频缓存、Sidecar 状态缓存）
            tts_cache = self.config_mgr.data_dir / "tts_cache"
            if tts_cache.exists():
                import shutil
                shutil.rmtree(tts_cache, ignore_errors=True)
            sidecar_state = self.config_mgr.data_dir / "sidecar_state.json"
            if sidecar_state.exists():
                try:
                    sidecar_state.unlink()
                except OSError:
                    pass
            return {"ok": True, "message": "已清除账号与 API Key 等敏感信息缓存并恢复默认状态", "state": self._build_dashboard_state()}

        if action == "set_model":
            if args.get("model"):
                route, model = self.model_registry.set_chat_model(str(args["model"]))
            else:
                route, model, _ = self.model_registry.get_active_selection("chat")
            if args.get("thinking_level"):
                self.model_registry.set_thinking_level(str(args["thinking_level"]))
            agy_patch: dict[str, Any] = {}
            for k in (
                "bg_model", "bg_thinking_level", "vision_model",
                "connection_mode", "show_thoughts_summary", "mute_chat_notifications",
                "ls_address", "csrf_token", "gemini_api_key",
            ):
                if k in args:
                    agy_patch[k] = args[k]
            if "mute_chat_notifications" in agy_patch:
                agy_patch["mute_chat_notifications"] = bool(agy_patch["mute_chat_notifications"])
            if agy_patch:
                self.config_mgr.update_section("antigravity", agy_patch)
            if isinstance(args.get("vision"), dict):
                self.config_mgr.update_section("vision", args["vision"])
            if "auto_fallback_on_quota" in args:
                self.config_mgr.update_section("fallback", {"auto_fallback_on_quota": bool(args["auto_fallback_on_quota"])})
            return {"ok": True, "route": route, "model": model, "state": self._build_dashboard_state()}

        if action == "manage_api":
            op = str(args.get("op") or "list")
            if op == "list":
                return {
                    "providers": [mask_config_tree(p.to_dict()) for p in self.model_registry.list_providers()],
                    "image_providers": [mask_config_tree(p.to_dict()) for p in self.model_registry.list_image_providers()],
                }
            if op == "fetch_models":
                pid = str(args.get("id") or "").strip()
                if pid == "antigravity":
                    try:
                        models = await self.gateway.fetch_antigravity_models()
                        return {"ok": True, "models": models, "state": self._build_dashboard_state()}
                    except Exception as exc:
                        return {"ok": False, "error": str(exc), "models": []}
                if pid:
                    prov = self.model_registry.get_provider(pid)
                    if not prov:
                        return {"ok": False, "error": f"未找到供应商：{pid}"}
                    protocol, base_url, api_key = prov.protocol, prov.base_url, prov.api_key
                else:
                    protocol = str(args.get("protocol") or "openai")
                    base_url = str(args.get("base_url") or "")
                    api_key = str(args.get("api_key") or "")
                try:
                    models = await self.gateway.fetch_provider_models(
                        protocol=protocol, base_url=base_url, api_key=api_key,
                    )
                    if pid and models:
                        self.model_registry.update_provider_models(pid, models)
                    return {"ok": True, "models": models, "state": self._build_dashboard_state()}
                except Exception as exc:
                    return {"ok": False, "error": str(exc), "models": []}
            if op == "upsert":
                saved = self.model_registry.upsert_provider(args.get("provider") or args)
                return {"ok": True, "provider": mask_config_tree(saved.to_dict()), "state": self._build_dashboard_state()}
            if op == "delete":
                ok = self.model_registry.delete_provider(str(args.get("id") or ""))
                return {"ok": ok, "state": self._build_dashboard_state()}
            if op == "use":
                route = self.model_registry.switch_route(str(args.get("id") or "antigravity"))
                return {"ok": True, "active_route": route, "state": self._build_dashboard_state()}
            if op == "test":
                return await self.gateway.test_provider(str(args.get("id") or "antigravity"))
            if op == "upsert_image":
                saved_img = self.model_registry.upsert_image_provider(args.get("provider") or args)
                return {"ok": True, "provider": mask_config_tree(saved_img.to_dict()), "state": self._build_dashboard_state()}
            if op == "delete_image":
                ok = self.model_registry.delete_image_provider(str(args.get("id") or ""))
                return {"ok": ok, "state": self._build_dashboard_state()}
            if op == "use_image":
                pid = str(args.get("id") or "")
                self.config_mgr.update_section("image_gen", {"active_provider_id": pid, "enabled": True})
                return {"ok": True, "state": self._build_dashboard_state()}
            if op == "test_image":
                return await self.image_gen.test_provider(str(args.get("id") or ""))
            if op == "update_image_cfg":
                patch = dict(args.get("config") or {})
                self.config_mgr.update_section("image_gen", patch)
                return {"ok": True, "state": self._build_dashboard_state()}
            raise ValueError(f"不支持的 manage_api 操作：{op}")

        if action == "manage_memory":
            op = str(args.get("op") or "list")
            persona = self.persona_mgr.ensure_default_persona()
            role_id = str(args.get("role_id") or persona["id"])
            subject_id = str(args.get("subject_id") or "master")
            if op == "forgotten":
                return {"items": self.memory_store.list_forgotten_memories(
                    subject_id=subject_id, role_id=role_id, limit=int(args.get("limit") or 80),
                )}
            if op == "list":
                synced = []
                if args.get("auto_sync"):
                    synced = self.memory_store.sync_recent_memories(
                        subject_id=subject_id, role_id=role_id,
                    )
                items = self.memory_store.list_memories(
                    subject_id=subject_id,
                    role_id=role_id,
                    memory_type=args.get("memory_type"),
                    retention=args.get("retention"),
                    source_kind=args.get("source_kind"),
                    exclude_source_kinds=[str(v) for v in args.get("exclude_source_kinds", []) if str(v)],
                    exclude_short=bool(args.get("exclude_short", False)),
                    keyword=str(args.get("keyword") or ""),
                    limit=int(args.get("limit") or 80),
                )
                return {
                    "items": items,
                    "synced_count": len(synced),
                    "stats": self.memory_store.stats(
                        subject_id=subject_id, role_id=role_id,
                        exclude_source_kinds=["bilibili_browse"],
                    ),
                }
            if op == "search":
                items = self.memory_store.search_memories(
                    subject_id=subject_id,
                    role_id=role_id,
                    query=str(args.get("query") or ""),
                    limit=int(args.get("limit") or 10),
                    source_kind=args.get("source_kind"),
                    retention=args.get("retention"),
                    exclude_short=bool(args.get("exclude_short", False)),
                    exclude_source_kinds=[str(v) for v in args.get("exclude_source_kinds", []) if str(v)],
                )
                return {"items": items}
            if op == "add":
                source_kind = str(args.get("source_kind") or "manual").strip() or "manual"
                default_ret = "short" if source_kind in ("bilibili_browse", "proactive") else "durable"
                retention = str(args.get("retention") or default_ret).strip() or default_ret
                default_type = "episode" if retention == "short" and not args.get("memory_type") else str(args.get("memory_type") or "fact")
                predicate = str(args.get("predicate") or "")
                if not predicate and source_kind == "bilibili_browse":
                    predicate = "B站刷视频"
                elif not predicate and source_kind == "proactive":
                    predicate = "主动聊天"
                item = self.memory_store.add_memory(
                    subject_id=subject_id,
                    role_id=role_id,
                    content=str(args.get("content") or ""),
                    memory_type=default_type,
                    domain=str(args.get("domain") or "other"),
                    predicate=predicate,
                    retention=retention,
                    source_kind=source_kind,
                )
                return {"ok": True, "item": item}
            if op == "update":
                item = self.memory_store.update_memory(
                    int(args["id"]),
                    content=args.get("content"),
                    memory_type=args.get("memory_type"),
                    domain=args.get("domain"),
                )
                return {"ok": item is not None, "item": item}
            if op == "pin":
                item = self.memory_store.toggle_pin(int(args["id"]), bool(args.get("pinned", True)))
                return {"ok": item is not None, "item": item}
            if op == "delete":
                memory = self.memory_store.get_memory(int(args["id"]))
                ok = self.memory_store.delete_memory(int(args["id"]))
                return {"ok": ok, "archived": bool(ok and memory and memory.get("retention") != "short")}
            if op == "clear_source":
                sk = str(args.get("source_kind") or "").strip()
                if not sk:
                    raise ValueError("请指定要清理的 source_kind")
                deleted_count = self.memory_store.delete_by_source_kind(
                    subject_id=subject_id, role_id=role_id, source_kind=sk,
                )
                return {"ok": True, "deleted_count": deleted_count}
            if op == "sync_recent":
                synced = self.memory_store.sync_recent_memories(
                    subject_id=subject_id, role_id=role_id,
                )
                return {"ok": True, "synced_count": len(synced), "items": synced}
            if op == "extract_now":
                synced = self.memory_store.sync_recent_memories(
                    subject_id=subject_id, role_id=role_id,
                )
                rows = self.db.fetch_all(
                    "SELECT role, content FROM messages WHERE subject_id = ? AND chat_type = 'private' "
                    "AND account_id IS NOT NULL ORDER BY id DESC LIMIT 12",
                    (subject_id,),
                )
                rows.reverse()
                saved = []
                if rows:
                    saved = await self.memory_extractor.extract_from_turns(
                        subject_id=subject_id, role_id=role_id, turns=rows,
                    )
                combined = synced + saved
                return {"ok": True, "extracted_count": len(combined), "items": combined}
            raise ValueError(f"不支持的 manage_memory 操作：{op}")

        if action == "manage_persona":
            op = str(args.get("op") or "list")
            if op == "list":
                active = self.persona_mgr.ensure_default_persona()
                return {
                    "personas": self.persona_mgr.list_personas(),
                    "active": active,
                    "relationship": self.persona_mgr.get_relationship(role_id=active["id"], subject_id="master"),
                    "versions": self.persona_mgr.list_versions(active["id"]),
                }
            if op == "activate":
                p = self.persona_mgr.activate_persona(str(args["id"]))
                return {"ok": True, "active": p}
            if op == "create":
                p = self.persona_mgr.create_persona(
                    name=str(args["name"]),
                    avatar=str(args.get("avatar") or "🌸"),
                    summary=str(args.get("summary") or ""),
                    system_prompt=str(args["system_prompt"]),
                    style_rules=str(args.get("style_rules") or ""),
                    world_view=str(args.get("world_view") or ""),
                    sample_dialogues=str(args.get("sample_dialogues") or ""),
                    activate=bool(args.get("activate", True)),
                    note=str(args.get("note") or "面板创建"),
                )
                return {"ok": True, "persona": p}
            if op == "update":
                p = self.persona_mgr.update_persona(
                    str(args["id"]),
                    name=args.get("name"),
                    avatar=args.get("avatar"),
                    summary=args.get("summary"),
                    system_prompt=args.get("system_prompt"),
                    style_rules=args.get("style_rules"),
                    world_view=args.get("world_view"),
                    sample_dialogues=args.get("sample_dialogues"),
                    note=str(args.get("note") or "面板编辑"),
                )
                return {"ok": True, "unchanged": bool(p.pop("unchanged", False)), "persona": p}
            if op == "rollback":
                p = self.persona_mgr.rollback_version(str(args["id"]), str(args["version_tag"]))
                return {"ok": True, "persona": p}
            if op == "delete_version":
                ok = self.persona_mgr.delete_version(str(args["id"]), str(args["version_tag"]))
                return {"ok": ok}
            if op == "prune_versions":
                removed = self.persona_mgr.prune_redundant_versions(str(args["id"]))
                return {"ok": True, "removed_count": removed}
            if op == "import_card":
                p = self.persona_mgr.import_sillytavern_card(args["card"], activate=True)
                return {"ok": True, "persona": p}
            if op == "update_relationship":
                active = self.persona_mgr.ensure_default_persona()
                role_id = str(args.get("role_id") or active["id"])
                rel_patch = args.get("relationship") or args
                rel = self.persona_mgr.update_relationship(
                    role_id=role_id,
                    subject_id="master",
                    patch=rel_patch,
                )
                if "bot_self_name" in rel_patch and str(rel.get("bot_self_name") or "").strip():
                    self.db.execute(
                        "UPDATE personas SET name = ?, updated_at = ? WHERE id = ?",
                        (str(rel["bot_self_name"]).strip(), utc_now_iso(), role_id),
                    )
                return {"ok": True, "relationship": rel}
            raise ValueError(f"不支持的 manage_persona 操作：{op}")

        if action == "manage_skills":
            op = str(args.get("op") or "list")
            active = self.persona_mgr.ensure_default_persona()
            role_id = str(args.get("persona_id") or active["id"])
            if op == "list":
                return {
                    "skills": [s.to_dict() for s in self.skill_mgr.scan_all_skills(role_id)],
                    "local_skill_dirs": list(self.config_mgr.get_section("persona").get("local_skill_dirs") or []),
                }
            if op == "get":
                pkg = self.skill_mgr.get_skill(str(args.get("name") or ""), role_id)
                return {"ok": pkg is not None, "skill": pkg.to_dict() if pkg else None}
            if op == "toggle":
                ok = self.skill_mgr.set_skill_enabled(role_id, str(args["name"]), bool(args.get("enabled", True)))
                return {"ok": ok}
            if op == "upsert":
                triggers_raw = args.get("triggers")
                if isinstance(triggers_raw, str):
                    triggers_list = [t.strip() for t in re.split(r"[,，]+", triggers_raw) if t.strip()]
                elif isinstance(triggers_raw, list):
                    triggers_list = [str(t).strip() for t in triggers_raw if str(t).strip()]
                else:
                    triggers_list = None
                pkg = self.skill_mgr.create_or_update_custom_skill(
                    name=str(args.get("name") or ""),
                    description=str(args.get("description") or ""),
                    body=str(args.get("body") or ""),
                    triggers=triggers_list,
                    always_on=bool(args.get("always_on", False)),
                    raw_markdown=str(args.get("raw_markdown") or ""),
                )
                return {"ok": True, "skill": pkg.to_dict()}
            if op == "import_files":
                files = list(args.get("files") or [])
                imported = self.skill_mgr.import_markdown_items(files)
                return {"ok": True, "count": len(imported), "imported": [s.to_dict() for s in imported]}
            if op == "import_local_path":
                imported = self.skill_mgr.import_local_path(str(args.get("path") or ""))
                return {"ok": True, "count": len(imported), "imported": [s.to_dict() for s in imported]}
            if op == "add_local_dir":
                raw_dir = str(args.get("path") or "").strip().strip('"').strip("'")
                dir_path = Path(raw_dir).expanduser()
                if not raw_dir or not dir_path.exists() or not dir_path.is_dir():
                    return {"ok": False, "error": f"目录不存在：{raw_dir}"}
                resolved = str(dir_path.resolve())
                persona_cfg = self.config_mgr.get_section("persona")
                dirs = [str(d) for d in (persona_cfg.get("local_skill_dirs") or []) if str(d).strip()]
                if resolved not in dirs:
                    dirs.append(resolved)
                self.config_mgr.update_section("persona", {"local_skill_dirs": dirs})
                return {
                    "ok": True,
                    "local_skill_dirs": dirs,
                    "skills": [s.to_dict() for s in self.skill_mgr.scan_all_skills(role_id)],
                }
            if op == "remove_local_dir":
                target_dir = str(args.get("path") or "").strip()
                persona_cfg = self.config_mgr.get_section("persona")
                dirs = [str(d) for d in (persona_cfg.get("local_skill_dirs") or []) if str(d).strip() and str(d) != target_dir]
                self.config_mgr.update_section("persona", {"local_skill_dirs": dirs})
                return {"ok": True, "local_skill_dirs": dirs}
            if op == "reset":
                ok = self.skill_mgr.reset_preset_skill(str(args.get("name") or ""))
                return {"ok": ok}
            if op == "delete":
                ok = self.skill_mgr.delete_custom_skill(str(args["name"]))
                return {"ok": ok}
            if op == "generate":
                return await self._generate_skill_from_prompt(
                    prompt=str(args.get("prompt") or "").strip(),
                    always_on=args.get("always_on"),
                    save=bool(args.get("save", False)),
                )
            raise ValueError(f"不支持的 manage_skills 操作：{op}")

        if action == "manage_proactive":
            op = str(args.get("op") or "status")
            cfg = self.config_mgr.get_section("proactive")
            if op == "status":
                return {
                    "config": cfg,
                    "presets": PROACTIVE_PRESETS,
                    "logs": self.proactive_scheduler.list_recent_logs(20),
                }
            if op == "update":
                patch = dict(args.get("config") or args)
                patch.pop("op", None)
                if "frequency_preset" in patch and patch["frequency_preset"] != "custom":
                    cfg = apply_frequency_preset(cfg, str(patch["frequency_preset"]))
                    patch.pop("frequency_preset")
                cfg.update(patch)
                saved = self.config_mgr.update_section("proactive", cfg)
                return {"ok": True, "config": saved}
            if op == "pause":
                minutes = int(args.get("minutes") or 120)
                until = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
                saved = self.config_mgr.update_section("proactive", {"pause_until": until})
                return {"ok": True, "config": saved}
            if op == "test":
                return await self.proactive_scheduler.run_once(force=True)
            raise ValueError(f"不支持的 manage_proactive 操作：{op}")

        if action == "manage_channels":
            op = str(args.get("op") or "status")
            if op == "status":
                return {
                    "channels": {k: v.status_dict() for k, v in self.adapters.items()},
                    "config": self.config_mgr.export_masked().get("channels", {}),
                    "bilibili_live": self.bilibili_service.get_status(),
                    "master": self.config_mgr.export_masked().get("master", {}),
                }
            if op == "update_channel":
                ch_name = str(args["channel"])
                patch = dict(args.get("config") or {})
                if isinstance(patch.get("allow_groups"), str):
                    patch["allow_groups"] = [g.strip() for g in patch["allow_groups"].replace("，", ",").split(",") if g.strip()]
                for int_field in ("reverse_port", "webhook_port", "intents", "poll_timeout"):
                    if int_field in patch and isinstance(patch[int_field], str) and patch[int_field].strip().isdigit():
                        patch[int_field] = int(patch[int_field].strip())
                current = self.config_mgr.get_section("channels")
                current[ch_name] = {**current.get(ch_name, {}), **patch}
                self.config_mgr.update_section("channels", current, merge_nested=True)
                st = await self.reload_channel(ch_name)
                return {"ok": True, "status": st}
            if op == "channel_test":
                ch_name = str(args.get("channel") or "")
                adapter = self.adapters.get(ch_name)
                if not adapter:
                    return {"ok": False, "error": f"未知通道：{ch_name}"}
                if hasattr(adapter, "test_credentials"):
                    return await adapter.test_credentials()
                return {"ok": True, "status": adapter.status_dict()}
            if op == "channel_login_start":
                ch_name = str(args.get("channel") or "")
                adapter = self.adapters.get(ch_name)
                if not adapter or not hasattr(adapter, "login_start"):
                    return {"ok": False, "error": f"通道 {ch_name} 不支持扫码登录"}
                res = await adapter.login_start()
                if res.get("ok") and ch_name == "wechat" and res.get("app_id"):
                    current = self.config_mgr.get_section("channels")
                    current.setdefault("wechat", {})["gewechat_app_id"] = str(res["app_id"])
                    self.config_mgr.update_section("channels", current, merge_nested=True)
                    adapter.update_config(self.config_mgr.get_section("channels").get("wechat", {}))
                return res
            if op == "channel_login_poll":
                ch_name = str(args.get("channel") or "")
                adapter = self.adapters.get(ch_name)
                if not adapter or not hasattr(adapter, "login_poll"):
                    return {"ok": False, "error": f"通道 {ch_name} 不支持扫码轮询"}
                if ch_name == "wechat":
                    res = await adapter.login_poll(
                        uuid=str(args.get("uuid") or ""),
                        captcha=str(args.get("captcha") or ""),
                    )
                else:
                    res = await adapter.login_poll()
                if res.get("logged_in"):
                    current = self.config_mgr.get_section("channels")
                    ch_cfg = current.setdefault(ch_name, {})
                    ch_cfg["enabled"] = True
                    if ch_name == "qq" and res.get("account"):
                        ch_cfg["login_qq"] = str(res["account"])
                    if ch_name == "wechat" and res.get("app_id"):
                        ch_cfg["gewechat_app_id"] = str(res["app_id"])
                    self.config_mgr.update_section("channels", current, merge_nested=True)
                    await self.reload_channel(ch_name)
                return res
            if op == "channel_login_password":
                ch_name = str(args.get("channel") or "")
                adapter = self.adapters.get(ch_name)
                if ch_name == "wechat":
                    return {
                        "ok": False,
                        "error": "微信个人号协议仅支持扫码登录，不支持账号密码登录；企业微信请在配置中填写 CorpID 与 Secret。",
                    }
                if ch_name == "qq_official":
                    return {
                        "ok": False,
                        "error": "腾讯官方 QQ 机器人使用 AppID + ClientSecret 鉴权，请在配置栏填写后点击「保存并连接」。",
                    }
                if not adapter or not hasattr(adapter, "login_with_password"):
                    return {"ok": False, "error": f"通道 {ch_name} 不支持账号密码登录"}
                res = await adapter.login_with_password(
                    account=str(args.get("account") or ""),
                    password=str(args.get("password") or ""),
                    captcha=str(args.get("captcha") or ""),
                )
                if res.get("ok"):
                    current = self.config_mgr.get_section("channels")
                    ch_cfg = current.setdefault(ch_name, {})
                    ch_cfg["enabled"] = True
                    if res.get("account"):
                        ch_cfg["login_qq"] = str(res["account"])
                    self.config_mgr.update_section("channels", current, merge_nested=True)
                    await self.reload_channel(ch_name)
                return res
            if op == "channel_logout":
                ch_name = str(args.get("channel") or "")
                adapter = self.adapters.get(ch_name)
                if adapter and hasattr(adapter, "logout"):
                    return await adapter.logout()
                return {"ok": False, "error": f"通道 {ch_name} 不支持登出操作"}
            if op == "update_bilibili":
                patch = dict(args.get("config") or args)
                patch.pop("op", None)
                saved = self.config_mgr.update_section("bilibili_live", patch)
                return {"ok": True, "bilibili_live": mask_config_tree(saved)}
            if op == "update_master":
                patch = dict(args.get("master") or args)
                patch.pop("op", None)
                saved = self.config_mgr.update_section("master", patch)
                return {"ok": True, "master": mask_config_tree(saved)}
            raise ValueError(f"不支持的 manage_channels 操作：{op}")

        if action == "manage_bilibili_browse":
            op = str(args.get("op") or "status")
            if op == "status":
                return {"ok": True, **self.bilibili_browse_service.get_status()}
            if op == "update":
                patch = dict(args.get("config") or args)
                patch.pop("op", None)
                # 防止通过通用配置更新接口覆盖脱敏凭据或直接写入空密钥
                for secret_key in ("sessdata", "bili_jct", "buvid3"):
                    patch.pop(secret_key, None)
                self.config_mgr.update_section("bilibili_browse", patch)
                return {"ok": True, **self.bilibili_browse_service.get_status()}
            if op == "qr_start":
                return await self.bilibili_browse_service.start_qr_login()
            if op == "qr_poll":
                return await self.bilibili_browse_service.poll_qr_login(
                    session_id=str(args.get("session_id") or "")
                )
            if op == "cookie_login":
                return await self.bilibili_browse_service.login_with_cookie(
                    str(args.get("cookie") or "")
                )
            if op == "logout":
                return self.bilibili_browse_service.logout()
            if op == "browse_now":
                return await self.bilibili_browse_service.run_once(force=True)
            raise ValueError(f"不支持的 manage_bilibili_browse 操作：{op}")

        if action == "simulate_chat":
            text = str(args.get("text") or "").strip()
            images = []
            for img_b64 in args.get("images_base64") or []:
                import base64
                raw_b64 = str(img_b64).split(",")[-1]
                images.append(prepare_image_from_bytes(base64.b64decode(raw_b64)))
            if not text and not images:
                raise ValueError("请输入消息内容或附带图片")

            msg = UnifiedMessage(
                event_id=f"web_{utc_now_iso()}",
                platform="web",
                account_id="studio",
                chat_id="studio_master",
                chat_type="private",
                sender_id="master",
                sender_name="主人",
                text=text,
                images=images,
                is_mentioned=True,
            )
            sent_bubbles: list[str] = []
            sent_images: list[str] = []

            async def _collect(out: OutboundMessage) -> None:
                if out.text:
                    sent_bubbles.append(out.text)
                for img in out.images:
                    if img.base64_data:
                        sent_images.append(f"data:{img.mime_type};base64,{img.base64_data}")

            try:
                res = await self.pipeline.handle_incoming(msg, _collect) or {}
                res.setdefault("ok", True)
                res["bubbles"] = sent_bubbles
                if sent_images and not res.get("images"):
                    res["images"] = sent_images
                return res
            except QuotaOrUnavailableError as exc:
                # 优雅返回结构化错误与修复引导，避免 MCP 工具抛异常崩溃
                return {
                    "ok": False,
                    "error_code": "antigravity_not_connected",
                    "error": str(exc),
                    "hints": [
                        "在「模型与第三方 API」中添加 OpenAI / Anthropic / Gemini 格式的备用 API 并设为当前或开启自动降级；",
                        "或在 Antigravity 侧边栏模式下点击「发送到当前 Antigravity 对话回复」直接调用桌面端模型；",
                        "也可在本机安装 google-antigravity SDK 或在设置中填写本机 Connect 地址与 CSRF Token。",
                    ],
                }
            except Exception as exc:
                return {
                    "ok": False,
                    "error_code": "chat_failed",
                    "error": str(exc),
                }

        if action == "generate_image":
            prompt = str(args.get("prompt") or "").strip()
            if not prompt:
                return {"ok": False, "error": "请输入画面描述"}
            try:
                att = await self.image_gen.generate_image(prompt, provider_id=args.get("provider_id"))
                return {
                    "ok": True,
                    "image_base64": f"data:{att.mime_type};base64,{att.base64_data}",
                    "width": att.width,
                    "height": att.height,
                }
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        raise ValueError(f"未知操作：{action}")

    async def _generate_skill_from_prompt(
        self,
        *,
        prompt: str,
        always_on: bool | None = None,
        save: bool = False,
    ) -> dict[str, Any]:
        """根据用户输入的自然语言需求，调用当前前台模型生成一个标准 SKILL.md 技能草稿。"""
        if not prompt:
            return {"ok": False, "error": "请输入想要生成的 Skill 或人设提示词"}

        sys_inst = (
            "你是 GeminiGirl 陪伴机器人的 SKILL.md 设计师。"
            "请严格根据用户需求生成一个可直接投入使用的陪伴技能或人设 SKILL.md 结构化 JSON，"
            "不要输出多余解释，仅返回一个 JSON 对象，字段必须包含：\n"
            '- "name": 简短英文 kebab-case 标识（如 tsundere-catgirl、sleep-story）\n'
            '- "description": 一句话中文描述\n'
            '- "always_on": 布尔值（核心人设/背景/全局说话规范为 true，特定话题或场景按需触发为 false）\n'
            '- "triggers": 中文触发词数组（always_on 为 true 时可为空数组 []，否则给 3-6 个常见触发词）\n'
            '- "body": 完整的 Markdown 指导正文（包含角色设定/行为规范/说话风格/示例等，中文书写）'
        )
        user_msg = f"用户需求：{prompt}"
        if always_on is not None:
            user_msg += f"\n约束：always_on 请设为 {'true' if always_on else 'false'}。"

        try:
            reply = await self.gateway.generate(
                sys_inst,
                [{"role": "user", "content": user_msg}],
                task_kind="chat",
                temperature=0.7,
                max_tokens=1600,
            )
            raw = (reply.text or "").strip()
            fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL)
            json_text = fence_match.group(1) if fence_match else raw
            if not json_text.startswith("{"):
                brace_match = re.search(r"\{.*\}", json_text, flags=re.DOTALL)
                if brace_match:
                    json_text = brace_match.group(0)
            parsed = json.loads(json_text)
            if not isinstance(parsed, dict):
                raise ValueError("模型未返回有效 JSON 对象")
        except QuotaOrUnavailableError as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": f"生成 Skill 解析失败：{exc}"}

        slug_raw = str(parsed.get("name") or "").strip()
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", slug_raw).strip("-").lower()
        if not slug:
            slug = f"custom-skill-{secrets.token_hex(3)}"
        desc = str(parsed.get("description") or prompt[:40]).strip()
        resolved_always = bool(always_on) if always_on is not None else bool(parsed.get("always_on", False))
        raw_trigs = parsed.get("triggers") or []
        if isinstance(raw_trigs, str):
            triggers = [t.strip() for t in re.split(r"[,，]+", raw_trigs) if t.strip()]
        elif isinstance(raw_trigs, list):
            triggers = [str(t).strip() for t in raw_trigs if str(t).strip()]
        else:
            triggers = []
        body = str(parsed.get("body") or "").strip() or f"# {desc}\n\n{prompt}"

        draft = {
            "name": slug,
            "description": desc,
            "always_on": resolved_always,
            "triggers": triggers,
            "body": body,
        }
        if save:
            pkg = self.skill_mgr.create_or_update_custom_skill(
                name=slug,
                description=desc,
                body=body,
                triggers=triggers,
                always_on=resolved_always,
            )
            return {"ok": True, "saved": True, "draft": pkg.to_dict(), "skill": pkg.to_dict()}
        return {"ok": True, "saved": False, "draft": draft}

    def _build_dashboard_state(self) -> dict[str, Any]:
        route, model, effort = self.model_registry.get_active_selection("chat")
        active_persona = self.persona_mgr.ensure_default_persona()
        masked = self.config_mgr.export_masked()
        return {
            "active_route": route,
            "active_model": model,
            "thinking_level": effort.value,
            "antigravity_status": self.gateway.get_antigravity_diagnostics(),
            "model_catalog": self.model_registry.build_model_catalog(),
            "builtin_models": [
                {"id": m.model_id, "name": m.display_name, "vision": m.supports_vision, "thinking": m.supports_thinking}
                for m in BUILTIN_ANTIGRAVITY_MODELS
            ],
            "antigravity": masked.get("antigravity", {}),
            "vision": masked.get("vision", {}),
            "image_gen": masked.get("image_gen", {}),
            "fallback": masked.get("fallback", {}),
            "external_providers": masked.get("external_providers", []),
            "active_persona": active_persona,
            "memory_stats": self.memory_store.stats(subject_id="master", role_id=active_persona["id"]),
            "proactive": masked.get("proactive", {}),
            "channels_status": {k: v.status_dict() for k, v in self.adapters.items()},
            "channels_config": masked.get("channels", {}),
            "bilibili_live": self.bilibili_service.get_status(),
            "bilibili_browse": self.bilibili_browse_service.get_status(),
            "master": masked.get("master", {}),
            "tts": masked.get("tts", {}),
        }
