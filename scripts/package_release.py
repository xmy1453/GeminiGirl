"""GeminiGirl 一键打包发布脚本：生成 release/gemini-girl-v<版本号>/ 与 .zip 归档。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import zipfile


INCLUDE_ITEMS = (
    "plugin.json",
    "mcp_config.json",
    "pyproject.toml",
    "requirements.txt",
    "config.example.json",
    "README.md",
    "assets",
    "rules",
    "sidecars",
    "skills",
    "web_ui",
    "gemini_girl",
    "scripts",
    "tests",
)


def _ignore_patterns(_dir: str, files: list[str]) -> list[str]:
    return [
        f
        for f in files
        if f in ("__pycache__", ".pytest_cache", "data", "release", "studio - 副本.html")
        or f.endswith((".pyc", ".pyo", ".zip"))
    ]


def package_release(*, project_root: Path | None = None, copy_to_root: bool = False) -> Path:
    """将 GeminiGirl 打包到 release/gemini-girl-v<version>.zip。"""
    root = project_root or Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    version = str(manifest.get("version") or "0.1.1").strip()
    bundle_name = f"gemini-girl-v{version}"

    # 打包前先由 web_ui/src/ 重建单文件 studio.html，保证发布包内产物与源码一致
    from build_web_ui import build as build_web_ui

    built = build_web_ui().replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    (root / "web_ui" / "studio.html").write_bytes(built.encode("utf-8"))

    release_dir = root / "release"
    stage_dir = release_dir / bundle_name
    zip_path = release_dir / f"{bundle_name}.zip"

    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    if zip_path.exists():
        zip_path.unlink()
    stage_dir.mkdir(parents=True, exist_ok=True)

    for rel in INCLUDE_ITEMS:
        src = root / rel
        dst = stage_dir / rel
        if src.is_dir():
            shutil.copytree(src, dst, ignore=_ignore_patterns)
        elif src.is_file():
            shutil.copy2(src, dst)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(stage_dir.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(stage_dir))

    if copy_to_root:
        shutil.copy2(zip_path, root / zip_path.name)
    return zip_path


def main() -> None:
    parser = argparse.ArgumentParser(description="打包 GeminiGirl 插件发布包")
    parser.add_argument("--copy-to-root", action="store_true", help="将生成的 .zip 复制一份到项目根目录")
    args = parser.parse_args()
    zip_path = package_release(copy_to_root=args.copy_to_root)
    print(f"✅ 已打包发布包：{zip_path} ({zip_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
