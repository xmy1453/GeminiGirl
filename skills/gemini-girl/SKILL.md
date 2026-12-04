---
name: gemini-girl
description: 打开并操控 GeminiGirl 拟人陪伴机器人：管理聊天机器人连接（QQ 官方机器人 / QQ 个人号扫码账密登录）、切换 Antigravity 模型与思考等级、控制聊天静默通知、添加第三方备用 API、增删查置顶记忆、编辑默认人设与挂载 Skill、调节主动聊天频率及监听 B 站直播间。
---

# GeminiGirl 陪伴机器人控制技能

本技能由 `gemini-girl` 插件提供，直接联动内置 MCP Server 与可视化面板「GeminiGirl」。

## 常用工具入口

1. **打开可视化面板**：调用 `open_companion_studio`（参数 `{}`），可在 Antigravity 侧边栏或全屏视图直接配置全部功能并试聊。
2. **模型、思考等级、静默通知与第三方 API**：
   - `companion_set_model`：切换主对话模型（如 `gemini-4-carbon`、`gemini-4-neon`）、思考等级（`off` / `minimal` / `low` / `medium` / `high` / `max`）、额度不足自动降级，以及 `mute_chat_notifications`（关闭聊天时 Antigravity 右下角通知，仅限本插件会话）。
   - `companion_manage_api`：添加、更新、删除、切换或测试第三方 OpenAI / Anthropic / Gemini API 供应商。
3. **双轨记忆管理**：调用 `companion_manage_memory` 执行 `list`、`search`、`add`、`update`、`pin`、`delete` 或 `extract_now`。
4. **人格与 Skill 工坊**：
   - 默认人设与背景（星璃）已合并为常驻技能 `default-persona`（`SKILL.md`，`always_on: true`）。
   - 调用 `companion_manage_skills` 执行 `list`、`get`、`toggle`、`upsert`（支持 `name`、`description`、`triggers`、`always_on`、`body`）、`import_files` / `import_local_path`（导入本地 `SKILL.md`/文件夹）、`add_local_dir` / `remove_local_dir`（挂载本地目录）、`reset`（恢复预置默认）、`delete` 或 `generate`。
   - 调用 `companion_manage_persona` 管理主人关系档案（`update_relationship`）等。
5. **主动聊天与聊天机器人连接**：调用 `companion_manage_proactive` 与 `companion_manage_channels` 调整主动频率、免打扰时段、QQ 官方机器人 / QQ 个人号（扫码与账密登录）及 B 站直播间监听。
