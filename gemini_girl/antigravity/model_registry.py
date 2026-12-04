"""Antigravity 本地模型目录、五档思考等级映射与第三方 API 供应商管理模块。

负责：
1. 维护 Antigravity 原生支持的主流模型清单及口语别名（如 carbon / neon / hydrogen）；
2. 管理用户自由添加的第三方 API 供应商（支持 OpenAI / Anthropic / Gemini 格式）；
3. 解析统一路由字符串（如 'antigravity:gemini-4-carbon' 或 'deepseek:deepseek-chat'）并生成降级候选链。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any

from gemini_girl.core.config import AppConfigManager
from gemini_girl.core.models import ThinkingLevel


@dataclass(frozen=True, slots=True)
class ModelSpec:
    """Antigravity 本地模型规格描述。"""

    model_id: str                  # 模型标准 ID
    display_name: str              # 中文友好展示名
    supports_thinking: bool = True # 是否支持思考等级切换
    supports_vision: bool = True   # 是否支持多模态图片识别
    tier_hint: str = "standard"    # 定位提示：reasoning / balanced / fast


# Antigravity 本地客户端预置常用模型目录
BUILTIN_ANTIGRAVITY_MODELS: tuple[ModelSpec, ...] = (
    ModelSpec("gemini-4-neon", "Gemini 4 Neon（深度规划）", True, True, "reasoning"),
    ModelSpec("gemini-4-carbon", "Gemini 4 Carbon（全能陪伴）", True, True, "balanced"),
    ModelSpec("gemini-4-hydrogen", "Gemini 4 Hydrogen（轻量高效）", True, True, "balanced"),
    ModelSpec("gemini-3.1-pro", "Gemini 3.1 Pro", True, True, "reasoning"),
    ModelSpec("gemini-3-flash", "Gemini 3 Flash（极速低耗）", True, True, "fast"),
    ModelSpec("gemini-flash-lite", "Gemini Flash Lite（超轻后台）", False, True, "fast"),
)

# 常用口语别名映射，方便用户在聊天中使用 /model carbon 等快捷指令切换
MODEL_ALIASES: dict[str, str] = {
    "neon": "gemini-4-neon",
    "carbon": "gemini-4-carbon",
    "hydrogen": "gemini-4-hydrogen",
    "pro": "gemini-3.1-pro",
    "flash": "gemini-3-flash",
    "lite": "gemini-flash-lite",
}


@dataclass(slots=True)
class ExternalProviderConfig:
    """第三方外部 API 供应商配置模型（用于 Gemini 额度不足时补充或备用切换）。"""

    id: str
    name: str
    protocol: str = "openai"       # openai / anthropic / gemini
    base_url: str = ""
    api_key: str = ""
    models: list[str] = field(default_factory=list)
    default_model: str = ""
    supports_vision: bool = False
    enabled: bool = True
    priority: int = 10
    category: str = "chat"         # 用途分类：chat（对话）/ vision（专用识图）/ all

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "id": self.id,
            "name": self.name,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "models": list(self.models),
            "default_model": self.default_model,
            "supports_vision": self.supports_vision,
            "enabled": self.enabled,
            "priority": self.priority,
            "category": self.category,
        }


@dataclass(slots=True)
class ImageProviderConfig:
    """独立生图模型 API 供应商配置模型（支持 OpenAI Images / Gemini Image / SD WebUI）。"""

    id: str
    name: str
    protocol: str = "openai_images"  # openai_images / gemini_image / sd_webui
    base_url: str = ""
    api_key: str = ""
    models: list[str] = field(default_factory=list)
    default_model: str = ""
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化的字典。"""
        return {
            "id": self.id,
            "name": self.name,
            "protocol": self.protocol,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "models": list(self.models),
            "default_model": self.default_model,
            "enabled": self.enabled,
        }


class ModelRegistry:
    """统一模型路由与第三方 API 供应商管理器。"""

    def __init__(self, config_mgr: AppConfigManager) -> None:
        self.config_mgr = config_mgr

    @staticmethod
    def resolve_antigravity_model(name: str) -> str:
        """将用户输入或别名解析为标准 Antigravity 模型 ID。"""
        cleaned = (name or "").strip().lower()
        return MODEL_ALIASES.get(cleaned, (name or "gemini-4-carbon").strip())

    def get_active_selection(self, task_kind: str = "chat") -> tuple[str, str, ThinkingLevel]:
        """读取指定任务类型当前激活的 (route_id, model_id, thinking_level)。

        Args:
            task_kind: 'chat'（主对话） / 'background'（后台记忆反思与主动判断） / 'vision'（辅助识图）。
        """
        agy_cfg = self.config_mgr.get_section("antigravity")
        fallback_cfg = self.config_mgr.get_section("fallback")
        active_route = str(fallback_cfg.get("active_route") or "antigravity").strip()

        if task_kind == "background":
            model = str(agy_cfg.get("bg_model") or "gemini-3-flash")
            effort = ThinkingLevel.parse(agy_cfg.get("bg_thinking_level"), ThinkingLevel.LOW)
            return "antigravity", model, effort

        if task_kind == "vision":
            vision_cfg = self.config_mgr.get_section("vision")
            if vision_cfg.get("mode") == "dedicated":
                v_route = str(vision_cfg.get("provider_id") or "antigravity").strip()
                v_model = str(vision_cfg.get("model") or "").strip()
                if v_route != "antigravity":
                    prov = self.get_provider(v_route)
                    if prov and prov.enabled:
                        return prov.id, v_model or prov.default_model, ThinkingLevel.LOW
                return "antigravity", v_model or str(agy_cfg.get("vision_model") or "gemini-4-carbon"), ThinkingLevel.LOW
            model = str(agy_cfg.get("vision_model") or "gemini-4-carbon")
            return "antigravity", model, ThinkingLevel.LOW

        # 主对话优先看 active_route 是否指向第三方供应商
        effort = ThinkingLevel.parse(agy_cfg.get("default_thinking_level"), ThinkingLevel.MEDIUM)
        if active_route != "antigravity":
            provider = self.get_provider(active_route)
            if provider and provider.enabled:
                model = provider.default_model or (provider.models[0] if provider.models else "")
                return provider.id, model, effort

        model = str(agy_cfg.get("default_model") or "gemini-4-carbon")
        return "antigravity", model, effort

    def set_chat_model(self, target: str) -> tuple[str, str]:
        """切换前台主对话模型（支持 'carbon' 简写或 'provider_id:model_id' 格式）。"""
        raw = target.strip()
        if ":" in raw:
            route_id, model_name = raw.split(":", 1)
            route_id = route_id.strip()
            model_name = model_name.strip()
            if route_id == "antigravity":
                resolved = self.resolve_antigravity_model(model_name)
                self.config_mgr.update_section("fallback", {"active_route": "antigravity"})
                self.config_mgr.update_section("antigravity", {"default_model": resolved})
                return "antigravity", resolved
            provider = self.get_provider(route_id)
            if not provider:
                raise ValueError(f"未找到第三方 API 供应商：{route_id}")
            self.config_mgr.update_section("fallback", {"active_route": provider.id})
            if model_name:
                self._update_provider_default_model(provider.id, model_name)
                return provider.id, model_name
            return provider.id, provider.default_model

        # 未带冒号时，先检查是否匹配某个第三方供应商的模型名，否则按 Antigravity 模型解析
        resolved = self.resolve_antigravity_model(raw)
        if any(m.model_id == resolved for m in BUILTIN_ANTIGRAVITY_MODELS):
            self.config_mgr.update_section("fallback", {"active_route": "antigravity"})
            self.config_mgr.update_section("antigravity", {"default_model": resolved})
            return "antigravity", resolved

        for prov in self.list_providers():
            if prov.enabled and raw in prov.models:
                self.config_mgr.update_section("fallback", {"active_route": prov.id})
                self._update_provider_default_model(prov.id, raw)
                return prov.id, raw

        # 默认允许录入自定义 Antigravity 模型名
        self.config_mgr.update_section("fallback", {"active_route": "antigravity"})
        self.config_mgr.update_section("antigravity", {"default_model": raw})
        return "antigravity", raw

    def set_thinking_level(self, level: str) -> ThinkingLevel:
        """设置并持久化主对话思考等级。"""
        parsed = ThinkingLevel.parse(level, ThinkingLevel.MEDIUM)
        self.config_mgr.update_section("antigravity", {"default_thinking_level": parsed.value})
        return parsed

    def switch_route(self, route_id: str) -> str:
        """切换当前激活路由（'antigravity' 或第三方供应商 ID）。"""
        target = route_id.strip()
        if target != "antigravity" and not self.get_provider(target):
            raise ValueError(f"未找到目标路由供应商：{target}")
        self.config_mgr.update_section("fallback", {"active_route": target})
        return target

    def list_providers(self) -> list[ExternalProviderConfig]:
        """获取按优先级排序的第三方 API 供应商列表。"""
        raw_list = self.config_mgr.get_all().get("external_providers", [])
        items: list[ExternalProviderConfig] = []
        for row in raw_list:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            items.append(ExternalProviderConfig(
                id=str(row["id"]),
                name=str(row.get("name") or row["id"]),
                protocol=str(row.get("protocol") or "openai").lower(),
                base_url=str(row.get("base_url") or "").rstrip("/"),
                api_key=str(row.get("api_key") or ""),
                models=[str(m).strip() for m in row.get("models", []) if str(m).strip()],
                default_model=str(row.get("default_model") or ""),
                supports_vision=bool(row.get("supports_vision", False)),
                enabled=bool(row.get("enabled", True)),
                priority=int(row.get("priority", 10)),
                category=str(row.get("category") or "chat"),
            ))
        items.sort(key=lambda x: x.priority)
        return items

    def get_provider(self, provider_id: str) -> ExternalProviderConfig | None:
        """按 ID 查找第三方 API 供应商。"""
        for item in self.list_providers():
            if item.id == provider_id:
                return item
        return None

    def upsert_provider(self, payload: dict[str, Any]) -> ExternalProviderConfig:
        """新增或更新一个第三方 API 供应商配置。"""
        protocol = str(payload.get("protocol") or "openai").strip().lower()
        if protocol not in ("openai", "anthropic", "gemini"):
            raise ValueError("不支持的协议格式，仅支持 openai / anthropic / gemini")

        raw_id = str(payload.get("id") or "").strip()
        if not raw_id:
            name_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(payload.get("name") or "custom")).strip("-").lower()
            raw_id = name_slug or "custom-api"

        models_raw = payload.get("models", [])
        if isinstance(models_raw, str):
            models = [m.strip() for m in re.split(r"[,，\s]+", models_raw) if m.strip()]
        else:
            models = [str(m).strip() for m in models_raw if str(m).strip()]

        default_model = str(payload.get("default_model") or (models[0] if models else "")).strip()
        if default_model and default_model not in models:
            models.insert(0, default_model)

        item = {
            "id": raw_id,
            "name": str(payload.get("name") or raw_id).strip(),
            "protocol": protocol,
            "base_url": str(payload.get("base_url") or "").strip().rstrip("/"),
            "api_key": str(payload.get("api_key") or "").strip(),
            "models": models,
            "default_model": default_model,
            "supports_vision": bool(payload.get("supports_vision", protocol in ("anthropic", "gemini"))),
            "enabled": bool(payload.get("enabled", True)),
            "priority": int(payload.get("priority", 10)),
            "category": str(payload.get("category") or "chat"),
        }
        if not item["base_url"]:
            raise ValueError("第三方 API 必须填写 Base URL")

        current_raw = self.config_mgr.get_all().get("external_providers", [])
        updated_list: list[dict[str, Any]] = []
        replaced = False
        for old in current_raw:
            if isinstance(old, dict) and old.get("id") == raw_id:
                updated_list.append(item)
                replaced = True
            else:
                updated_list.append(old)
        if not replaced:
            updated_list.append(item)

        self.config_mgr.replace_external_providers(updated_list)
        saved = self.get_provider(raw_id)
        assert saved is not None
        return saved

    def delete_provider(self, provider_id: str) -> bool:
        """删除指定的第三方 API 供应商；若其为当前激活路由则自动切回 antigravity。"""
        current_raw = self.config_mgr.get_all().get("external_providers", [])
        filtered = [p for p in current_raw if isinstance(p, dict) and p.get("id") != provider_id]
        if len(filtered) == len(current_raw):
            return False
        self.config_mgr.replace_external_providers(filtered)
        fallback_cfg = self.config_mgr.get_section("fallback")
        if fallback_cfg.get("active_route") == provider_id:
            self.config_mgr.update_section("fallback", {"active_route": "antigravity"})
        return True

    def get_fallback_candidates(self, *, require_vision: bool = False) -> list[ExternalProviderConfig]:
        """获取按优先级排序、可用于额度耗尽降级的已启用第三方 API 列表。"""
        candidates = [p for p in self.list_providers() if p.enabled and p.api_key]
        if require_vision:
            return [p for p in candidates if p.supports_vision]
        return candidates

    def current_supports_vision(self, route_id: str, model_id: str) -> bool:
        """判断当前所选路由与模型是否原生支持多模态识图。"""
        if route_id == "antigravity":
            for spec in BUILTIN_ANTIGRAVITY_MODELS:
                if spec.model_id == model_id:
                    return spec.supports_vision
            return True
        prov = self.get_provider(route_id)
        return bool(prov and prov.supports_vision)

    def _update_provider_default_model(self, provider_id: str, model_name: str) -> None:
        raw_list = self.config_mgr.get_all().get("external_providers", [])
        for row in raw_list:
            if isinstance(row, dict) and row.get("id") == provider_id:
                row["default_model"] = model_name
                if model_name not in row.get("models", []):
                    row.setdefault("models", []).append(model_name)
                break
        self.config_mgr.replace_external_providers(raw_list)

    def update_provider_models(self, provider_id: str, models: list[str]) -> list[str]:
        """将自动识别拉取到的模型列表持久化到指定第三方供应商配置中。"""
        cleaned = [str(m).strip() for m in models if str(m).strip()]
        raw_list = self.config_mgr.get_all().get("external_providers", [])
        for row in raw_list:
            if isinstance(row, dict) and row.get("id") == provider_id:
                row["models"] = cleaned
                if cleaned and not row.get("default_model"):
                    row["default_model"] = cleaned[0]
                break
        self.config_mgr.replace_external_providers(raw_list)
        return cleaned

    def build_model_catalog(self) -> dict[str, list[dict[str, Any]]]:
        """构建按供应商路由分组的完整可用模型目录，供面板二级联动下拉选择。"""
        builtin_map = {m.model_id: m for m in BUILTIN_ANTIGRAVITY_MODELS}
        live_models: list[str] = []
        state_file = self.config_mgr.data_dir / "sidecar_state.json"
        if state_file.exists():
            try:
                state_data = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(state_data, dict):
                    live_models = [
                        str(m).strip()
                        for m in state_data.get("available_models") or []
                        if str(m).strip()
                    ]
            except Exception:
                live_models = []

        antigravity_items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for live_id in live_models:
            spec = builtin_map.get(live_id)
            antigravity_items.append({
                "id": live_id,
                "name": spec.display_name if spec else f"{live_id} (本机可用)",
                "vision": spec.supports_vision if spec else True,
                "thinking": spec.supports_thinking if spec else True,
            })
            seen_ids.add(live_id)
        for m in BUILTIN_ANTIGRAVITY_MODELS:
            if m.model_id not in seen_ids:
                antigravity_items.append({
                    "id": m.model_id,
                    "name": m.display_name,
                    "vision": m.supports_vision,
                    "thinking": m.supports_thinking,
                })

        catalog: dict[str, list[dict[str, Any]]] = {
            "antigravity": antigravity_items
        }
        for prov in self.list_providers():
            models = list(prov.models)
            if prov.default_model and prov.default_model not in models:
                models.insert(0, prov.default_model)
            catalog[prov.id] = [
                {
                    "id": m,
                    "name": m,
                    "vision": prov.supports_vision,
                    "thinking": True,
                }
                for m in models
            ]
        return catalog

    # =========================================================================
    # 独立生图模型供应商（ImageProvider）增删改查管理
    # =========================================================================

    def list_image_providers(self) -> list[ImageProviderConfig]:
        """列出所有独立配置的生图 API 供应商。"""
        img_cfg = self.config_mgr.get_section("image_gen")
        items: list[ImageProviderConfig] = []
        for row in img_cfg.get("providers", []):
            if not isinstance(row, dict) or not row.get("id"):
                continue
            items.append(ImageProviderConfig(
                id=str(row["id"]),
                name=str(row.get("name") or row["id"]),
                protocol=str(row.get("protocol") or "openai_images").lower(),
                base_url=str(row.get("base_url") or "").rstrip("/"),
                api_key=str(row.get("api_key") or ""),
                models=[str(m).strip() for m in row.get("models", []) if str(m).strip()],
                default_model=str(row.get("default_model") or ""),
                enabled=bool(row.get("enabled", True)),
            ))
        return items

    def get_image_provider(self, provider_id: str) -> ImageProviderConfig | None:
        """按 ID 查询生图供应商。"""
        for item in self.list_image_providers():
            if item.id == provider_id:
                return item
        return None

    def get_active_image_provider(self) -> ImageProviderConfig | None:
        """获取当前激活的默认生图供应商（若未显式指定则返回第一个已启用项）。"""
        img_cfg = self.config_mgr.get_section("image_gen")
        active_id = str(img_cfg.get("active_provider_id") or "").strip()
        if active_id:
            found = self.get_image_provider(active_id)
            if found and found.enabled:
                return found
        for item in self.list_image_providers():
            if item.enabled:
                return item
        return None

    def upsert_image_provider(self, payload: dict[str, Any]) -> ImageProviderConfig:
        """新增或更新一个独立生图 API 供应商。"""
        protocol = str(payload.get("protocol") or "openai_images").strip().lower()
        if protocol not in ("openai_images", "gemini_image", "sd_webui"):
            raise ValueError("不支持的生图协议，仅支持 openai_images / gemini_image / sd_webui")

        raw_id = str(payload.get("id") or "").strip()
        if not raw_id:
            name_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(payload.get("name") or "img")).strip("-").lower()
            raw_id = name_slug or "img-api"

        models_raw = payload.get("models", [])
        if isinstance(models_raw, str):
            models = [m.strip() for m in re.split(r"[,，\s]+", models_raw) if m.strip()]
        else:
            models = [str(m).strip() for m in models_raw if str(m).strip()]

        default_model = str(payload.get("default_model") or (models[0] if models else "")).strip()
        if default_model and default_model not in models:
            models.insert(0, default_model)

        base_url = str(payload.get("base_url") or "").strip().rstrip("/")
        if not base_url:
            raise ValueError("生图 API 必须填写 Base URL")

        item = {
            "id": raw_id,
            "name": str(payload.get("name") or raw_id).strip(),
            "protocol": protocol,
            "base_url": base_url,
            "api_key": str(payload.get("api_key") or "").strip(),
            "models": models,
            "default_model": default_model,
            "enabled": bool(payload.get("enabled", True)),
        }

        current_raw = self.config_mgr.get_section("image_gen").get("providers", [])
        updated_list: list[dict[str, Any]] = []
        replaced = False
        for old in current_raw:
            if isinstance(old, dict) and old.get("id") == raw_id:
                updated_list.append(item)
                replaced = True
            else:
                updated_list.append(old)
        if not replaced:
            updated_list.append(item)

        self.config_mgr.replace_image_providers(updated_list)
        if not self.config_mgr.get_section("image_gen").get("active_provider_id"):
            self.config_mgr.update_section("image_gen", {"active_provider_id": raw_id, "enabled": True})
        saved = self.get_image_provider(raw_id)
        assert saved is not None
        return saved

    def delete_image_provider(self, provider_id: str) -> bool:
        """删除指定生图 API 供应商。"""
        img_cfg = self.config_mgr.get_section("image_gen")
        current_raw = img_cfg.get("providers", [])
        filtered = [p for p in current_raw if isinstance(p, dict) and p.get("id") != provider_id]
        if len(filtered) == len(current_raw):
            return False
        self.config_mgr.replace_image_providers(filtered)
        if img_cfg.get("active_provider_id") == provider_id:
            next_id = filtered[0]["id"] if filtered else ""
            self.config_mgr.update_section("image_gen", {"active_provider_id": next_id})
        return True
