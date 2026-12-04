# GeminiGirl 陪伴插件协同规则

- 当用户要求打开 GeminiGirl 控制面板、管理陪伴机器人的模型、思考等级、第三方 API、记忆、人设、Skill、主动聊天频率或聊天软件通道时，优先调用 `gemini-girl_gemini_girl` MCP Server 提供的 `open_companion_studio` 或对应 `companion_*` 工具。
- 修改或创建人设 Skill 时，遵循标准 `skills/<name>/SKILL.md` 格式（包含 `name`、`description`、`triggers` 及可选 `always_on` Frontmatter）；若收到面板发起的前台一键生成 Skill 请求，应生成完整人设/技能正文并直接调用 `companion_manage_skills`（`op="upsert"`）保存挂载。
- 严禁在未授权的情况下向用户暴露完整的 API Key 或 Bot Token 明文。
