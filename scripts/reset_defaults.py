"""一键清除 GeminiGirl 敏感信息缓存（账号、API Key、Token、Cookie）并恢复默认状态。"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sqlite3
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from gemini_girl.core.config import AppConfigManager


def reset_data_dir(data_dir: Path, *, clear_db: bool = False) -> list[str]:
    """将指定数据目录下的 config.json 恢复为默认状态，并清理临时缓存。"""
    cleaned: list[str] = []
    if not data_dir.exists():
        return cleaned

    cfg_mgr = AppConfigManager(data_dir=data_dir)
    cfg_mgr.reset_to_default()
    cleaned.append(str(data_dir / "config.json"))

    for cache_name in ("tts_cache", "__pycache__"):
        cache_dir = data_dir / cache_name
        if cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)
            cleaned.append(str(cache_dir))

    # 导出的诊断日志可能包含本机使用信息，恢复默认时一并清除。
    log_dir = data_dir / "log"
    if log_dir.exists():
        shutil.rmtree(log_dir, ignore_errors=True)
        cleaned.append(str(log_dir))

    for state_name in ("sidecar_state.json",):
        state_file = data_dir / state_name
        if state_file.exists():
            state_file.unlink()
            cleaned.append(str(state_file))

    if clear_db:
        db_file = data_dir / "companion.db"
        if db_file.exists():
            # SQLite may be open in the host app, so clear rows transactionally instead
            # of unlinking a live database file (which fails on Windows). Secure-delete
            # plus VACUUM/checkpoint removes old row content from the database and WAL.
            conn = sqlite3.connect(db_file, timeout=30)
            try:
                conn.execute("PRAGMA secure_delete = ON")
                conn.execute("BEGIN IMMEDIATE")
                tables = [row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )]
                for table in tables:
                    quoted = '"' + table.replace('"', '""') + '"'
                    conn.execute(f"DELETE FROM {quoted}")
                conn.commit()
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                conn.execute("VACUUM")
            finally:
                conn.close()
            cleaned.append(str(db_file) + " (已清空并压缩)")
        for suffix in ("companion.db-wal", "companion.db-shm"):
            sidecar = data_dir / suffix
            if sidecar.exists() and sidecar.stat().st_size == 0:
                sidecar.unlink()
                cleaned.append(str(sidecar))

    return cleaned


def clean_workspace_caches(project_root: Path) -> list[str]:
    """清理项目工作区内的 __pycache__ 与 .pytest_cache 临时缓存。"""
    removed: list[str] = []
    excluded = {".git", "venv", ".venv", "env", "release", "node_modules"}
    for current, dirs, _files in os.walk(project_root):
        dirs[:] = [name for name in dirs if name not in excluded]
        for pattern in ("__pycache__", ".pytest_cache"):
            if pattern not in dirs:
                continue
            path = Path(current) / pattern
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
                removed.append(str(path))
                dirs.remove(pattern)
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description="清除 GeminiGirl 敏感信息缓存并恢复默认状态")
    parser.add_argument("--clear-db", action="store_true", help="同时清空本地聊天与记忆数据库")
    args = parser.parse_args()

    ws_removed = clean_workspace_caches(PROJECT_ROOT)
    candidate_dirs = [
        PROJECT_ROOT / "data",
        Path.home() / ".gemini" / "antigravity" / "plugin_data" / "gemini-girl",
    ]
    reset_items: list[str] = []
    for d in candidate_dirs:
        if d.exists():
            reset_items.extend(reset_data_dir(d, clear_db=args.clear_db))

    print("✅ 已恢复默认状态并清理缓存：")
    for item in reset_items + ws_removed:
        print(f"  - {item}")


if __name__ == "__main__":
    main()
