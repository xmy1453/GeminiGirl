# WebUI 源码结构说明

`web_ui/studio.html` 是**构建产物**，不是源码。真正的源码在 `web_ui/src/` 下，按职责拆分。

## 为什么需要构建步骤

`studio.html` 有两种运行形态，二者都要求它是**自包含的单文件**：

| 模式 | 加载方式 | 后果 |
| --- | --- | --- |
| 本地 WebUI | aiohttp 只注册 `/` 路由，直接返回 HTML 文本 | 外部 `<script src>` / `<link>` 会 404 |
| MCP App | HTML 作为 `text/html;profile=mcp-app` 资源注入 iframe | 相对路径无基准，同样 404 |

因此**不能**直接拆成外部文件，而采用「源码模块化 + 构建时内联」的方式：
既获得可维护的模块边界，又保证运行时产物零外部依赖。

## 目录结构

```
web_ui/
├── studio.html              # 构建产物（勿直接编辑）
├── src/
│   ├── index.template.html  # HTML 骨架，含 {{STYLES}} / {{HEAD_SCRIPT}} / {{SCRIPTS}} 占位符
│   ├── styles/              # CSS 模块，按文件名顺序内联
│   │   ├── 01-tokens.css        # 主题色板与样式令牌
│   │   ├── 02-base.css          # 全局重置与基础排版
│   │   ├── 03-layout.css        # 布局与选项卡容器
│   │   ├── 04-components.css    # 卡片 / 表单 / 按钮
│   │   ├── 05-chat.css          # 聊天窗口与消息气泡
│   │   ├── 06-lists.css         # 列表项、标签、Toast
│   │   ├── 07-responsive.css    # 移动端断点（首组）
│   │   ├── 08-polish.css        # 视觉微调与主题控件
│   │   ├── 09-logs.css          # 日志控制台
│   │   └── 10-responsive.css    # 响应式断点与减少动效
│   └── scripts/             # JS 模块，按文件名顺序内联
│       ├── 00-theme-boot.js      # 首屏主题引导（单独放入 <head>）
│       ├── 01-core-bridge.js    # 双模 RPC 通信桥
│       ├── 02-feature-logs.js   # 运行日志面板
│       ├── 03-core-nav.js       # 导航切换
│       ├── 04-core-state.js     # 全局状态拉取与渲染
│       ├── 05-feature-model.js  # 模型路由与 API / 生图供应商
│       ├── 06-feature-memory.js # 记忆管理中心
│       ├── 07-feature-persona.js# 人设与 Skill 工坊
│       ├── 08-feature-proactive.js # 主动聊天
│       ├── 09-feature-channels.js# 聊天机器人连接
│       ├── 10-feature-bilibili.js # B 站相关
│       ├── 11-feature-chat.js   # 即时试聊
│       ├── 12-core-util.js      # HTML / 属性转义
│       └── 13-theme-boot.js     # 主题控件与启动引导
```

## 常用命令

```bash
# 构建（改完 src/ 后执行）
python scripts/build_web_ui.py

# 校验产物是否与源码同步（CI / 提交前）
python scripts/build_web_ui.py --check

# 打包发布（会自动先构建）
python scripts/package_release.py
```

## 编写模块的约定

1. **零缩进存放**：模块文件内容以 0 缩进保存，构建时统一回填 4 空格。
2. **头注释用 `@module` 标记**：
   ```js
   /* @module 04-core-state.js */
   /* 全局状态拉取与渲染 */
   ```
   构建时 `/* @module ... */` 标记行会被剥离，产物保持干净。
3. **保持全局作用域**：页面大量使用内联 `onclick="fnName()"`，
   模块内定义的函数必须挂到全局（即顶层 `function` / `var` 声明），
   否则内联事件会失效。
4. **不要跨模块共享可变状态**：各模块的自有状态写在模块顶层即可，
   因为所有模块最终合并到同一个 `<script>` 作用域。
5. **文件名编号即内联顺序**：新增模块请按现有编号插入，不要随意改名。

## 等价性保证

拆分遵循「只搬不改」原则：每个模块都是原文件对应行区间的**原文切片**，
构建脚本按序拼接后与拆分前的 `studio.html` 逐行一致（仅多出模块描述注释）。
可用 `web_ui/src/` 与产物对比来复核任何一次改动。
