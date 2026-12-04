"""GeminiGirl 一键安装至本机 Antigravity 2.0 插件目录脚本。

将源码工作区中的插件清单、规则、技能与自动适配当前 Python 绝对路径的 mcp_config.json
安全安装到 C:\\Users\\<用户>\\.gemini\\config\\plugins\\gemini-girl，实现开箱即用。
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys


def install_to_antigravity(
    *,
    project_root: Path | None = None,
    plugins_root: Path | None = None,
) -> Path:
    """将 GeminiGirl 注册安装到 Antigravity 全局插件目录。"""
    root = project_root or Path(__file__).resolve().parents[1]
    target_base = plugins_root or (Path.home() / ".gemini" / "config" / "plugins")
    target_dir = target_base / "gemini-girl"
    target_dir.mkdir(parents=True, exist_ok=True)

    # 1. 复制核心清单、图标、规则与技能目录
    shutil.copy2(root / "plugin.json", target_dir / "plugin.json")
    for subdir in ("assets", "rules", "skills"):
        src_sub = root / subdir
        dst_sub = target_dir / subdir
        if dst_sub.exists():
            shutil.rmtree(dst_sub)
        if src_sub.exists():
            shutil.copytree(src_sub, dst_sub)

    # 2. 生成指向源码工作区与当前 Python 解释器的 mcp_config.json（避免 PATH 找不到 python）
    py_exe = sys.executable.replace("\\", "/")
    mcp_script = (root / "gemini_girl" / "mcp_server.py").resolve().as_posix()
    mcp_cfg = {
        "mcpServers": {
            "gemini_girl": {
                "command": py_exe,
                "args": [
                    "-X",
                    "utf8",
                    mcp_script,
                    "--data-dir=${PLUGIN_DATA}",
                ],
            }
        }
    }
    (target_dir / "mcp_config.json").write_text(
        json.dumps(mcp_cfg, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 3. 安装官方 Sidecar 配置，让 Antigravity 宿主自动启动桥接并注入 LS/CSRF 环境变量
    sidecar_script = (root / "gemini_girl" / "sidecar_bridge.py").resolve().as_posix()
    sidecar_dir = target_dir / "sidecars" / "bridge"
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    sidecar_cfg = {
        "command": py_exe,
        "args": [
            "-X",
            "utf8",
            sidecar_script,
            "--data-dir=${PLUGIN_DATA}",
        ],
        "restart_policy": "always",
    }
    (sidecar_dir / "sidecar.json").write_text(
        json.dumps(sidecar_cfg, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return target_dir


def main() -> None:
    """命令行执行安装并输出检查结果。"""
    installed_dir = install_to_antigravity()
    print(f"✅ GeminiGirl 插件已成功安装到：{installed_dir}")
    print("包含文件：")
    for p in sorted(installed_dir.rglob("*")):
        if p.is_file():
            print(f"  - {p.relative_to(installed_dir)}")
    print("\n💡 在 Antigravity 中启用后，可点击侧边栏「GeminiGirl」或直接对话管理！")


if __name__ == "__main__":
    main()
