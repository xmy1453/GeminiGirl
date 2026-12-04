"""GeminiGirl WebUI 构建脚本：把 web_ui/src/ 下的模块源码内联回单文件 studio.html。

为什么需要构建步骤：
  studio.html 存在两种运行形态，二者都要求它是一个自包含的单文件——
  1. 本地模式：aiohttp 只注册了 "/" 路由，直接把 HTML 文本返回浏览器；
  2. MCP 模式：HTML 作为 text/html;profile=mcp-app 资源被注入 iframe，
     没有可供相对路径解析的静态服务器。
  因此外部 <script src> / <link> 在两种模式下都会 404。
  构建脚本保证产物依然是「零外部依赖的单文件」，同时源码保持模块化。

模块约定：
  web_ui/src/styles/*.css 与 web_ui/src/scripts/*.js 按文件名顺序内联；
  每个模块文件保存原始代码内容（缩进基准为 0），构建时统一回填 4 空格；
  各模块的行区间连续覆盖原始文件的对应区块，因此拼接结果与原始文件字节级一致。

用法：
  python scripts/build_web_ui.py            # 构建 web_ui/studio.html
  python scripts/build_web_ui.py --check    # 仅校验产物与源码是否同步（CI 用）
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "web_ui" / "src"
OUTPUT = ROOT / "web_ui" / "studio.html"

STYLE_DIR = SRC / "styles"
SCRIPT_DIR = SRC / "scripts"
TEMPLATE = SRC / "index.template.html"

# head 里的主题引导脚本必须早于 body 渲染，避免主题闪烁，单独内联
HEAD_SCRIPT = "00-theme-boot.js"

# 模块源码以「零缩进」存放，构建时统一回填，与原始 studio.html 排版一致
INDENT = "    "

# 模块头注释标记：构建时剥离，使产物与原始 studio.html 保持字节级一致
MODULE_MARKER = re.compile(r"^\s*/\*\s*@module\s+[^*]*\*/\s*$", re.MULTILINE)


def _read_module(path: Path) -> str:
    """读取单个模块源码并回填缩进；末尾保留一个换行符作为行终止符。"""
    raw = path.read_text(encoding="utf-8")
    raw = MODULE_MARKER.sub("", raw)
    if raw.startswith("\n"):
        raw = raw[1:]
    if raw.endswith("\n"):
        raw = raw[:-1]
    if not raw:
        return ""
    lines = raw.split("\n")
    return "\n".join(INDENT + line if line else "" for line in lines) + "\n"


def _module_blocks(directory: Path, exclude: set[str] | None = None) -> list[str]:
    """按文件名自然排序读取模块源码（编号前缀保证顺序稳定）。"""
    blocks: list[str] = []
    for path in sorted(directory.iterdir(), key=lambda p: p.name):
        if path.suffix not in (".css", ".js"):
            continue
        if exclude and path.name in exclude:
            continue
        blocks.append(_read_module(path))
    return blocks


def _join(blocks: list[str]) -> str:
    """拼接模块块；末尾的换行由模板占位符位置负责补回。"""
    return "".join(blocks)[:-1] if blocks else ""


def build() -> str:
    template = TEMPLATE.read_text(encoding="utf-8")

    styles = _join(_module_blocks(STYLE_DIR))
    main_scripts = _join(_module_blocks(SCRIPT_DIR, exclude={HEAD_SCRIPT}))
    head_script = _join([_read_module(SCRIPT_DIR / HEAD_SCRIPT)])

    out = template.replace("{{STYLES}}", styles)
    out = out.replace("{{HEAD_SCRIPT}}", head_script)
    out = out.replace("{{SCRIPTS}}", main_scripts)
    return out


def _write_output(content: str) -> None:
    """写出产物：显式使用 CRLF 行尾，避免不同平台上写出不同的字节结果。"""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    OUTPUT.write_bytes(normalized.encode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 GeminiGirl 单文件 WebUI")
    parser.add_argument("--check", action="store_true", help="仅校验产物是否与源码同步")
    args = parser.parse_args()

    if not TEMPLATE.exists():
        print(f"[构建失败] 找不到模板：{TEMPLATE}", file=sys.stderr)
        return 1

    content = build()
    expected = content.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")

    if args.check:
        if not OUTPUT.exists():
            print("[校验失败] 产物不存在，请先执行构建", file=sys.stderr)
            return 1
        if OUTPUT.read_bytes() != expected.encode("utf-8"):
            print("[校验失败] studio.html 与 src/ 源码不同步，请重新构建", file=sys.stderr)
            return 1
        print("[校验通过] studio.html 与 src/ 源码一致")
        return 0

    _write_output(content)
    print(f"[构建完成] {OUTPUT}（{len(expected.encode('utf-8')):,} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
