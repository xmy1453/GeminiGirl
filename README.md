# GeminiGirl (v0.1.5.6) —— 基于 Antigravity 的多平台拟人陪伴机器人插件

GeminiGirl 是一款专为 **Google Antigravity 2.0** 打造的轻量、高拟人度、全中文注释的多平台聊天陪伴机器人插件。支持通过官方 Sidecar / Connect API / Python SDK 直连本地 Antigravity 运行时，并内置第三方 API（OpenAI / Anthropic / Gemini 标准格式）备用与额度自动降级切换。

> 本地服务首页和 MCP 侧栏共用聊天指令面板，可按用途查找并复制指令。配置、记忆、人设、通道与 B 站互动仍可通过 Antigravity 对话或 MCP 工具管理。

---

## 核心特性

1. **Antigravity 本地直连与工作区对话隔离**
   - 优先通过官方 Sidecar 桥接免 API Key 直连本地 Antigravity 模型，支持模型与思考等级（`off / minimal / low / medium / high / max`）动态切换。
   - **工作区无打扰**：机器人日常回复、后台提取与主动聊天均不绑定 Antigravity 当前工作区 `projectId`，并在读取完回复后自动调用 `DeleteConversation` 清理临时会话（仅连接测试时按需关联工作区）。
   - 内置第三方 API 供应商管理，支持 OpenAI / Anthropic / Gemini 格式外部 API 并在 429 / 额度不足时自动降级。

2. **多平台聊天软件全接入**
   - **QQ 官方机器人**（WebSocket 网关 / Webhook + Ed25519 验签）与
    **QQ 个人号**（OneBot v11 正向/反向 WebSocket，支持扫码/~~账密登录~~）[请自行使用Napcat等协议端]。
   - ~~微信（Gewechat / WeChatPad 个人微信 + 企业微信自建应用）。~~
   - ~~Telegram、Discord、飞书（官方长连接免公网域名）。~~ **（后续计划）**
   - 支持 `/bind <口令>` 将多平台账号绑定至同一「主人」身份，共享记忆与亲密度。

3. **自主刷 B 站与主人互动模块（独立开关）**
   - **账号登录**：支持 B 站官方扫码登录与手动 Cookie（`SESSDATA` / `bili_jct`）校验，凭据仅保存本地并自动脱敏。
   - **自主刷片与互动**：支持设置独立总开关 `enabled`、巡检间隔、每日上限、喜好关键词与屏蔽词；自动捞取推荐/热门/搜索视频，结合当前人设生成感想，支持自动点赞、限额内评论、通过默认聊天通道或 B 站私信分享安利给主人。
   - **B 站直播间陪看**：支持开播主动提醒、安全隔离弹幕缓冲及下播余韵沉淀。

4. **分层记忆管理（自动提取、遗忘与归档）**
   - **自动分析与分类**：私聊达到轮次阈值后，AI 自动提取近期对话；普通临时状态进入 14 天短期记忆，重要/深刻或主人明确强调的内容进入长期记忆，玩笑、气话与低置信度内容会被过滤。
   - **短期记忆自动遗忘**：普通短期、主动聊天与 B 站模块记忆分别保留来源；过期后不再召回并由记忆生命周期清理，避免相同项目交叉重复。
   - **长期遗忘档案**：主人手动遗忘或被新事实取代的长期记忆移入独立归档表，不再注入 AI 上下文；WebUI 提供遗忘档案浏览。B 站短期记忆在 WebUI 中隐藏，升级时清理既有记忆缓存。
   - **自动读取**：私聊回复时自动检索有效记忆并注入上下文；已过期或归档的记忆不会参与召回。
   - **语用门禁**：自动过滤玩笑、气话、低置信度发言及潜在密钥文本，支持冲突事实取代链（`superseded_by`）。

5. **分层人格工坊、主动聊天与多模态**
   - 支持多人设切换、不可变版本历史链回滚、SillyTavern 角色卡导入与 `SKILL.md` 按需加载。
   - 支持可控主动聊天节律（`off / low / balanced / high / custom`）、夜间免打扰与连续未回退避。
   - 支持图片缩放预处理与多模态识图、独立生图模型配置以及轻量 Edge-TTS 语音合成。
   

## 目录结构

```text
GeminiGirl/
├── assets/                     # 插件图标资源
├── web_ui/                     # 独立服务与 MCP 共用的聊天指令面板
├── gemini_girl/
│   ├── adapters/               # QQ / 微信 / Telegram / Discord / 飞书 通道适配器
│   ├── antigravity/            # 模型网关、注册表与多协议转换器
│   ├── core/                   # 配置管理、SQLite 数据库、指令路由、管线、防抖、TTS、视觉与生图
│   ├── plugins/
│   │   ├── bilibili_browse/    # B 站扫码/Cookie 登录与自主刷 B 站互动模块
│   │   ├── bilibili_live/      # B 站直播间监听与弹幕陪看
│   │   ├── memory/             # 分层记忆存储、中文混合检索与自动提取/同步
│   │   ├── persona/            # 人设版本链、Prompt 构建与 Skill 加载
│   │   └── proactive/          # 主动聊天门禁、触发器与后台调度
│   ├── app.py                  # 统一运行时与动作分发器
│   ├── main.py                 # 独立守护进程与本地管理入口
│   ├── mcp_server.py           # MCP JSON-RPC 2.0 Server
│   └── sidecar_bridge.py       # Antigravity Sidecar 本地桥接服务
├── rules/                      # 插件协同规则
├── scripts/                    # 安装、打包与重置脚本
├── sidecars/                   # Sidecar 启动配置
├── skills/                     # 内置技能与预设人设 Skill
├── tests/                      # 全量单元测试
├── config.example.json         # 配置示例
├── mcp_config.json             # MCP Server 配置模板
├── plugin.json                 # 插件清单 (v0.1.5.6)
├── pyproject.toml              # Python 包配置
├──install_gemini_girl_deps.bat #一键安装依赖脚本
└── requirements.txt            # 依赖清单
```

---

## 快速开始

### 1. 安装依赖
```powershell
pip install -r requirements.txt
```
或者直接使用项目中的一键安装脚本 install_gemini_girl_deps.bat

### 解压插件后在插件根目录打开Powershell或cmd
### 2. 安装为 Antigravity 本地插件
```powershell
python -X utf8 scripts/install_plugin.py
```
安装后重启 Antigravity 桌面端即可自动拉起 MCP Server 与 Sidecar 桥接。

### 3. 独立启动后台守护进程（用于挂机监听聊天通道与定时任务）
```powershell
python -X utf8 -m gemini_girl.main
```

- 管理面板默认监听 `127.0.0.1:8765`，仅允许绑定本机回环地址。首次启动会在数据目录的 `config.json` 中生成 `web_ui.admin_token`；在浏览器提示中输入该令牌即可登录。直接调用管理 RPC 时须使用 `Authorization: Bearer <管理令牌>`。Antigravity 内嵌面板继续通过 MCP 管理，不使用该令牌。
- 平台回调不再走 `8765`。QQ 官方 Webhook 使用 `channels.qq_official.webhook_port`（默认 `8768`）；微信使用 `channels.wechat.webhook_port`（默认 `8769`）。此前使用 `external_webhook_mode` 或反向代理到统一端口的部署，需要改为代理至对应的适配器端口，并且不要代理管理接口。
- Gewechat 在连接时自动注册带凭据的回调。使用自定义 `callback_url` 或反向代理时，请保留查询参数并关闭回调 URL 日志。企业微信需要配置与平台一致的回调 Token、EncodingAESKey 与 CorpID。
- 首次启动会升级聊天历史表。旧消息仍保存在数据库中，但由于没有可核验的机器人账号归属，不会被自动加入新对话上下文或手动记忆提取；已有记忆不受影响。
- WebUI 最后一个「运行日志」页签显示当前服务最近 300 条运行事件，可自动刷新、按级别筛选、复制或导出。收到消息时记录平台、会话类型和图片数量等元数据，不采集正文；复制与导出使用已脱敏的日志。日志缓冲不跨重启；独立 WebUI 下载 `.log`，Antigravity 内嵌面板导出到当前插件数据目录的 `logs` 子目录。两个服务进程及 Sidecar 不共享日志缓冲。

### 4. 查看主人绑定口令（Windows PowerShell）

通过 Antigravity 启动插件后，`config.json` 会生成在插件数据目录中，不在 ZIP 解压目录里。使用默认数据目录时，在本机 PowerShell 运行：

```powershell
(Get-Content -LiteralPath "$HOME\.gemini\antigravity\plugin_data\gemini-girl\config.json" -Raw -Encoding UTF8 | ConvertFrom-Json).master.bind_code
```

`$HOME` 会展开为当前用户的主目录。命令读取本地文件，解析 JSON，只显示 `master.bind_code`，不会修改配置或发出网络请求。独立启动时，默认配置在解压目录下的 `data/config.json`；指定了 `--data-dir` 时，请改用该目录中的 `config.json`。

在与机器人的**私聊**中发送 `/bind <口令>`，把 `<口令>` 换成实际输出（不带尖括号）。**命令可以公开，输出的真实口令不能公开**：不要发到群里、提交到仓库或放进截图、日志。如果口令已泄露，请更换口令并检查已有绑定。


### 5.识图与生图功能

在机器人运行账户下执行 `agy acp --help`，再用 `agy acp --login` 登录 CLI。仅登录桌面程序不能证明 CLI 已登录。机器人找不到 `agy` 时，将环境变量 `ANTIGRAVITY_CLI_PATH` 设为 CLI 可执行文件的完整路径，再重启机器人。这里的「本地」指调用本机客户端，并不表示离线推理。

WebUI 的本地连接驱动选 **auto**。识图选「跟随主模型」时，本次图片和问题交给选中的 Antigravity 模型，识图结果再用于聊天；选独立视觉模型时按其配置调用。关闭独立生图时，`/draw` 请求当前 Antigravity 主模型的内置图片工具；开启后只调用独立供应商。显式选择 **sdk** 仍然使用独立 SDK 凭据。若需要确保图片不发给第三方，请同时关闭自动降级。

验证时可发一张带数字的图片问「图上的数字是什么？」，再发送 `/draw 一只蓝色的小鸟`。在最后的「运行日志」模块查看所选模型或失败原因，可复制或导出 `.log`。插件接收内联图片、本次临时工作区的 result.png 或此次 CLI 会话新生成的图片文件。

不建议使用本地生图功能建议另接生图api或者本地部署生图ai

### 6.卸载插件
在antigravity客户端自定义配置中直接卸载即可


---

## MCP 工具一览

安装插件后，可在 Antigravity 对话中直接调用以下 MCP 工具完成全部管理操作：

| 工具名 | 用途 |
| :--- | :--- |
| `companion_dashboard_state` | 查看当前路由、模型、诊断状态、人设、记忆统计、通道与 B 站状态 |
| `companion_set_model` | 切换主模型、后台模型、独立视觉模型、思考等级及通知静音 |
| `companion_manage_api` | 增删改查、测试并切换第三方对话/生图 API 供应商，测试本地连通性 |
| `companion_manage_memory` | 列出/检索/添加/编辑/置顶/遗忘归档记忆，支持短期过期与 `forgotten` / `sync_recent` / `extract_now` / `clear_source` |
| `companion_manage_persona` | 管理人设卡、版本回滚/清理、导入角色卡及主人关系档案 |
| `companion_manage_skills` | 创建、更新、启停、重置与删除自定义 `SKILL.md` 技能 |
| `companion_manage_proactive` | 开关主动聊天、设置频率档位与免打扰时段、暂停或立即测试 |
| `companion_manage_channels` | 配置各聊天平台通道、扫码/账密登录、设置默认主动投递目标及模拟试聊 |
| `companion_manage_bilibili` | 开关自主刷 B 站模块、扫码/Cookie 登录、更新口味与互动参数、立即刷一次 B 站 |

---

## 常用维护脚本

- **打包发布包**（生成 `release/gemini-girl-v<version>.zip`，加 `--copy-to-root` 同时复制到根目录）：
  ```powershell
  python -X utf8 scripts/package_release.py --copy-to-root
  ```
- **清除敏感信息缓存并恢复默认状态**（重置 `config.json` 中的账号、API Key、Token、Cookie 并清理缓存；加 `--clear-db` 可同时清空本地数据库）：
  ```powershell
  python -X utf8 scripts/reset_defaults.py
  ```
- **运行单元测试**：
  ```powershell
  python -X utf8 -m unittest discover -s tests -v
  ```

---



