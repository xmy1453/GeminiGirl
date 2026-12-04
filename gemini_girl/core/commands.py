"""全平台统一聊天控制指令路由器。

允许主人在 QQ / 微信 / Telegram / Discord / 飞书任意聊天框直接发送斜杠指令：
- /help：查看指令帮助
- /bind <口令>：认领为主人账号（实现跨平台身份合并）
- /status：查看当前模型、思考等级、人设、技能、主动频率与通道状态
- /model [模型]：切换模型（支持 carbon/neon/hydrogen 或 供应商:模型）
- /effort [等级]：切换思考等级（off/minimal/low/medium/high/max）
- /api [list|use <id>|test <id>]：管理或切换第三方备用 API
- /mem [add|pin|list|search|del]：手动增删查置顶记忆
- /persona [list|use <名>]：查看或切换人设
- /skill [list|on <名>|off <名>]：查看或开关人设 Skill
- /proactive [on|off|freq <档位>|pause <分钟>|test]：控制主动聊天
- /live [status|watch <房间号>|stop]：控制 B 站直播间监听
- /tts [on|off]：开关语音回复
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hmac import compare_digest
from typing import TYPE_CHECKING, Any

from gemini_girl.antigravity.model_registry import BUILTIN_ANTIGRAVITY_MODELS
from gemini_girl.core.database import utc_now_iso
from gemini_girl.core.models import OutboundMessage, ThinkingLevel, UnifiedMessage
from gemini_girl.plugins.proactive.config import PROACTIVE_PRESETS, apply_frequency_preset

if TYPE_CHECKING:
    from gemini_girl.app import GeminiGirlRuntime


HELP_TEXT = """✨ GeminiGirl 陪伴指令速查：
【模型与思考】
/model              查看当前模型与可用清单
/model <名>         切换模型（如 carbon / neon / deepseek:deepseek-chat）
/effort <档位>      切换思考等级（off / minimal / low / medium / high / max）
/api list           查看第三方备用 API 列表
/api use <id>       切换主路由到指定 API（或 antigravity）
/api test <id>      测试指定供应商连通性

【记忆管理】
/mem add <内容>     手动添加长期记忆
/mem pin <内容>     添加置顶核心记忆
/mem list           查看最近记忆
/mem search <词>    检索相关记忆
/mem del <id>       删除指定编号记忆

【人格、技能与主动】
/persona list       查看所有人设
/persona use <名>   切换人设
/skill list         查看已安装 Skill
/skill on|off <名>  启用或停用指定 Skill
/proactive on|off   开启或关闭主动聊天
/proactive freq <low|balanced|high>  调整主动聊天频率
/proactive pause <分钟>  临时暂停主动聊天
/proactive test     立即测试一次主动发消息

【扩展与绑定】
/draw <描述>        使用当前主模型生图；开启独立生图后改用独立模型（别名 /画图）
/live status        查看 B 站直播间监听状态
/live watch <房号>  添加并开启 B 站房间监听
/tts on|off         开启或关闭 Edge-TTS 语音
/bind <口令>        将当前聊天账号绑定为主人"""


class CommandRouter:
    """全平台通用斜杠指令解析与执行器。"""

    def __init__(self, runtime: "GeminiGirlRuntime") -> None:
        self.rt = runtime

    def resolve_subject(self, msg: UnifiedMessage) -> tuple[str, bool]:
        """解析发送者所属的稳定 subject_id 及是否拥有主人权限。"""
        row = self.rt.db.fetch_one(
            "SELECT subject_id, is_master FROM subject_links WHERE platform = ? AND account_id = ? AND user_id = ?",
            (msg.platform, msg.account_id, msg.sender_id),
        )
        if row:
            return str(row["subject_id"]), bool(row["is_master"])
        # Web 试聊面板默认视为当前主人
        if msg.platform == "web":
            return "master", True
        return f"{msg.platform}:{msg.sender_id}", False

    async def try_handle_outbound(self, msg: UnifiedMessage) -> OutboundMessage | None:
        """若消息为 / 指令则执行并返回标准化 OutboundMessage（支持图文回复）。"""
        raw = (msg.text or "").strip()
        if not raw.startswith("/"):
            return None
        parts = raw.split(maxsplit=1)
        cmd = parts[0].lower().split("@")[0]
        if cmd in ("/draw", "/画图"):
            _, is_master = self.resolve_subject(msg)
            if not is_master:
                return OutboundMessage(
                    text="⚠️ 当前账号尚未绑定为主人，请先发送 `/bind <配置中的绑定口令>` 完成认领。",
                    reply_to_id=msg.event_id,
                )
            prompt = parts[1].strip() if len(parts) > 1 else ""
            if not prompt:
                return OutboundMessage(text="用法：`/draw <画面描述>`，例如 `/draw 星空下看书的少女`", reply_to_id=msg.event_id)
            try:
                img = await self.rt.image_gen.generate_image(prompt)
                return OutboundMessage(text=f"🎨 已为你画好啦：{prompt}", images=[img], reply_to_id=msg.event_id)
            except Exception as exc:
                return OutboundMessage(text=f"⚠️ 生图失败：{exc}", reply_to_id=msg.event_id)

        reply_text = await self.try_handle(msg)
        if reply_text is None:
            return None
        return OutboundMessage(text=reply_text, reply_to_id=msg.event_id)

    async def try_handle(self, msg: UnifiedMessage) -> str | None:
        """若消息为 / 指令则执行并返回回执文本，否则返回 None 交由对话管线处理。"""
        raw = (msg.text or "").strip()
        if not raw.startswith("/"):
            return None

        parts = raw.split(maxsplit=2)
        cmd = parts[0].lower().split("@")[0]  # 兼容 Telegram /cmd@botname
        arg1 = parts[1] if len(parts) >= 2 else ""
        arg2 = parts[2] if len(parts) >= 3 else ""
        rest = raw[len(parts[0]) :].strip()

        subject_id, is_master = self.resolve_subject(msg)

        if cmd in ("/help", "/start"):
            return HELP_TEXT

        if cmd == "/bind":
            if msg.chat_type != "private":
                return "请在私聊中绑定账号，不要在群里发送绑定口令。"
            return self._handle_bind(msg, arg1)

        if cmd == "/status":
            return self._handle_status(subject_id, is_master)

        # 以下管理指令要求主人身份（未绑定任何人时给出引导）
        if not is_master:
            return "⚠️ 当前账号尚未绑定为主人，请先发送 `/bind <配置中的绑定口令>` 完成认领。"

        if cmd == "/model":
            return self._handle_model(rest)
        if cmd == "/effort":
            return self._handle_effort(arg1)
        if cmd == "/api":
            return await self._handle_api(arg1, arg2)
        if cmd == "/mem":
            if msg.chat_type != "private":
                return "私密记忆只能在私聊中管理。"
            return self._handle_memory(subject_id, arg1, arg2)
        if cmd == "/persona":
            return self._handle_persona(arg1, rest)
        if cmd == "/skill":
            return self._handle_skill(arg1, arg2)
        if cmd == "/proactive":
            return await self._handle_proactive(arg1, arg2)
        if cmd == "/live":
            return self._handle_live(arg1, arg2)
        if cmd == "/tts":
            return self._handle_tts(arg1)

        return None

    def _handle_bind(self, msg: UnifiedMessage, code: str) -> str:
        expected = str(self.rt.config_mgr.get_section("master").get("bind_code") or "").strip()
        if not expected or not compare_digest(code.strip().upper().encode(), expected.upper().encode()):
            return "❌ 绑定口令不正确，请在本机 data/config.json 中查看 master.bind_code。"

        now = utc_now_iso()
        self.rt.db.execute(
            """
            INSERT INTO subject_links(platform, account_id, user_id, subject_id, is_master, display_name, bound_at)
            VALUES (?, ?, ?, 'master', 1, ?, ?)
            ON CONFLICT(platform, account_id, user_id) DO UPDATE SET
                subject_id = 'master', is_master = 1, display_name = excluded.display_name, bound_at = excluded.bound_at
            """,
            (msg.platform, msg.account_id, msg.sender_id, msg.sender_name or msg.sender_id, now),
        )
        if msg.chat_type == "private":
            self.rt.config_mgr.update_section("master", {
                "default_proactive_channel": msg.platform,
                "default_proactive_chat_id": msg.chat_id,
            })
        return f"✅ 绑定成功！当前 {msg.platform} 账号已合并至「主人」身份，并将作为默认主动聊天投递窗口。"

    def _handle_status(self, subject_id: str, is_master: bool) -> str:
        route, model, effort = self.rt.model_registry.get_active_selection("chat")
        persona = self.rt.persona_mgr.ensure_default_persona()
        pro_cfg = self.rt.config_mgr.get_section("proactive")
        mem_stats = self.rt.memory_store.stats(subject_id=subject_id, role_id=persona["id"])
        live = self.rt.bilibili_service.get_status()
        return (
            f"📊 GeminiGirl 运行状态\n"
            f"- 身份：{'👑 主人' if is_master else '访客'} ({subject_id})\n"
            f"- 模型路由：{route} / {model}（思考等级：{effort.value}）\n"
            f"- 当前人设：{persona['name']}（{persona['current_version']}）\n"
            f"- 记忆统计：总计 {mem_stats['total']} 条（置顶 {mem_stats['pinned']}）\n"
            f"- 主动聊天：{'开启' if pro_cfg.get('enabled') else '关闭'}（档位：{pro_cfg.get('frequency_preset')}）\n"
            f"- B站直播监听：{'开启' if live['enabled'] else '关闭'}（房间数：{len(live['room_ids'])}）"
        )

    def _handle_model(self, target: str) -> str:
        if not target:
            route, model, effort = self.rt.model_registry.get_active_selection("chat")
            builtin = "、".join(m.model_id for m in BUILTIN_ANTIGRAVITY_MODELS)
            provs = self.rt.model_registry.list_providers()
            ext = "、".join(f"{p.id}:{p.default_model}" for p in provs if p.enabled) or "暂无"
            return (
                f"🤖 当前模型：`{route}:{model}`（思考等级：`{effort.value}`）\n"
                f"- Antigravity 本地模型：{builtin}\n"
                f"- 已启用第三方 API：{ext}\n"
                f"发送 `/model <名称>` 即可切换（支持简写如 `/model neon` 或 `/model carbon`）。"
            )
        route, model = self.rt.model_registry.set_chat_model(target)
        return f"✅ 已切换主模型为：`{route}:{model}`"

    def _handle_effort(self, level: str) -> str:
        if not level:
            _, _, current = self.rt.model_registry.get_active_selection("chat")
            return f"🧠 当前思考等级：`{current.value}`\n可选：off / minimal / low / medium / high / max"
        parsed = self.rt.model_registry.set_thinking_level(level)
        return f"✅ 已将思考等级调整为：`{parsed.value}`"

    async def _handle_api(self, sub: str, target: str) -> str:
        if sub in ("", "list"):
            provs = self.rt.model_registry.list_providers()
            if not provs:
                return "当前尚未添加第三方 API 供应商，请在可视化面板「模型与第三方 API」中添加。"
            lines = ["🔌 第三方 API 供应商列表："]
            for p in provs:
                lines.append(f"- `{p.id}` ({p.protocol})｜{p.name}｜默认模型：{p.default_model}｜{'启用' if p.enabled else '停用'}")
            return "\n".join(lines)
        if sub == "use" and target:
            route = self.rt.model_registry.switch_route(target)
            return f"✅ 已切换当前主路由至：`{route}`"
        if sub == "test" and target:
            res = await self.rt.gateway.test_provider(target)
            if res.get("ok"):
                return f"✅ [{target}] 测试连通成功（{res.get('latency_ms')}ms）：{res.get('preview')}"
            return f"❌ [{target}] 连接失败：{res.get('error')}"
        return "用法：/api list | /api use <id|antigravity> | /api test <id|antigravity>"

    def _handle_memory(self, subject_id: str, sub: str, content: str) -> str:
        role_id = self.rt.persona_mgr.ensure_default_persona()["id"]
        if sub in ("add", "pin") and content:
            mtype = "pinned" if sub == "pin" else "fact"
            item = self.rt.memory_store.add_memory(
                subject_id=subject_id,
                role_id=role_id,
                content=content,
                memory_type=mtype,
                source_kind="manual",
            )
            return f"✅ 已{'置顶' if sub == 'pin' else ''}记住 [#{item['id']}]：{item['content']}"
        if sub == "list":
            items = self.rt.memory_store.list_memories(subject_id=subject_id, role_id=role_id, limit=10)
            if not items:
                return "当前还没有保存任何记忆。"
            return "\n".join(f"[#{m['id']}] ({m['memory_type']}) {m['content']}" for m in items)
        if sub == "search" and content:
            items = self.rt.memory_store.search_memories(subject_id=subject_id, role_id=role_id, query=content, limit=8)
            if not items:
                return f"未检索到与「{content}」相关的记忆。"
            return "\n".join(f"[#{m['id']}] ({m.get('relative_time', '')}) {m['content']}" for m in items)
        if sub == "del" and content.isdigit():
            ok = self.rt.memory_store.delete_memory(int(content))
            return f"✅ 已删除记忆 #{content}" if ok else f"❌ 未找到记忆 #{content}"
        return "用法：/mem add <内容> | /mem pin <内容> | /mem list | /mem search <词> | /mem del <id>"

    def _handle_persona(self, sub: str, rest: str) -> str:
        if sub in ("", "list"):
            items = self.rt.persona_mgr.list_personas()
            return "\n".join(
                f"{'👉 ' if p['is_active'] else '   '}{p['avatar']} {p['name']} (`{p['id']}`, {p['current_version']})"
                for p in items
            )
        if sub == "use":
            target = rest[3:].strip()
            p = self.rt.persona_mgr.activate_persona(target)
            return f"✅ 已切换当前人设为：{p['avatar']} {p['name']}（{p['current_version']}）"
        return "用法：/persona list | /persona use <人设名或ID>"

    def _handle_skill(self, sub: str, name: str) -> str:
        role_id = self.rt.persona_mgr.ensure_default_persona()["id"]
        if sub in ("", "list"):
            skills = self.rt.skill_mgr.scan_all_skills(role_id)
            if not skills:
                return "暂无已安装的 Skill 技能包。"
            return "\n".join(
                f"- {'✅' if s.enabled_for_persona else '⬜'} `{s.name}`：{s.description}"
                for s in skills
            )
        if sub in ("on", "off") and name:
            ok = self.rt.skill_mgr.set_skill_enabled(role_id, name, sub == "on")
            return f"✅ 已{'启用' if sub == 'on' else '停用'} Skill：{name}" if ok else f"❌ 未找到 Skill：{name}"
        return "用法：/skill list | /skill on <名称> | /skill off <名称>"

    async def _handle_proactive(self, sub: str, arg: str) -> str:
        cfg = self.rt.config_mgr.get_section("proactive")
        if sub == "on":
            self.rt.config_mgr.update_section("proactive", {"enabled": True, "pause_until": ""})
            return "✅ 已开启主动聊天功能。"
        if sub == "off":
            self.rt.config_mgr.update_section("proactive", {"enabled": False})
            return "✅ 已关闭主动聊天功能。"
        if sub == "freq" and arg:
            updated = apply_frequency_preset(cfg, arg)
            self.rt.config_mgr.update_section("proactive", updated)
            label = PROACTIVE_PRESETS[updated["frequency_preset"]]["label"]
            return f"✅ 已切换主动聊天频率为：{label}"
        if sub == "pause":
            minutes = int(arg) if arg.isdigit() else 120
            until = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
            self.rt.config_mgr.update_section("proactive", {"pause_until": until})
            return f"⏸️ 已临时暂停主动聊天 {minutes} 分钟。"
        if sub == "test":
            res = await self.rt.proactive_scheduler.run_once(force=True)
            if res.get("triggered"):
                return f"💌 主动测试生成成功（{res.get('trigger_type')}）：\n{res.get('message')}"
            return f"⚠️ 主动测试未触发：{res.get('reason')}"
        return "用法：/proactive on|off | /proactive freq <low|balanced|high> | /proactive pause <分钟> | /proactive test"

    def _handle_live(self, sub: str, arg: str) -> str:
        if sub in ("", "status"):
            st = self.rt.bilibili_service.get_status()
            rooms = ", ".join(st["room_ids"]) or "未配置"
            return f"📺 B站直播监听：{'运行中' if st['enabled'] else '已关闭'}｜监听房间：{rooms}"
        if sub == "watch" and arg.isdigit():
            cfg = self.rt.config_mgr.get_section("bilibili_live")
            rooms = list(cfg.get("room_ids", []))
            if arg not in rooms:
                rooms.append(arg)
            self.rt.config_mgr.update_section("bilibili_live", {"enabled": True, "room_ids": rooms})
            return f"✅ 已添加并开启 B 站直播间监听：{arg}"
        if sub == "stop":
            self.rt.config_mgr.update_section("bilibili_live", {"enabled": False})
            return "✅ 已关闭 B 站直播间监听。"
        return "用法：/live status | /live watch <房间号> | /live stop"

    def _handle_tts(self, sub: str) -> str:
        if sub == "on":
            self.rt.config_mgr.update_section("tts", {"enabled": True})
            return "🔊 已开启 Edge-TTS 语音回复。"
        if sub == "off":
            self.rt.config_mgr.update_section("tts", {"enabled": False})
            return "🔇 已关闭 Edge-TTS 语音回复。"
        return "用法：/tts on | /tts off"
