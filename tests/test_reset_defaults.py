"""回归覆盖：默认配置重置、敏感运行数据清理与缓存目录边界。"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.reset_defaults import clean_workspace_caches, reset_data_dir


class TestResetDefaults(unittest.TestCase):
    def test_reset_defaults_clears_config_database_logs_and_tts_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "plugin-data"
            data_dir.mkdir()
            (data_dir / "config.json").write_text(json.dumps({
                "channels": {"qq": {"login_qq": "sensitive", "enabled": True}},
                "master": {"default_proactive_chat_id": "sensitive-chat"},
            }), encoding="utf-8")
            (data_dir / "log").mkdir()
            (data_dir / "log" / "session.log").write_text("redacted test fixture", encoding="utf-8")
            (data_dir / "tts_cache").mkdir()
            (data_dir / "tts_cache" / "voice.bin").write_bytes(b"cache")
            with closing(sqlite3.connect(data_dir / "companion.db")) as conn:
                conn.execute("CREATE TABLE sensitive_cache (value TEXT)")
                conn.execute("INSERT INTO sensitive_cache VALUES ('fixture')")

            reset_data_dir(data_dir, clear_db=True)

            config = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(config["channels"]["qq"]["login_qq"], "")
            self.assertFalse(config["channels"]["qq"]["enabled"])
            self.assertEqual(config["master"]["default_proactive_chat_id"], "")
            self.assertFalse((data_dir / "log").exists())
            self.assertFalse((data_dir / "tts_cache").exists())
            with closing(sqlite3.connect(data_dir / "companion.db")) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sensitive_cache").fetchone()[0], 0)

    def test_workspace_cache_cleanup_skips_virtualenv_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            normal = root / "src" / "__pycache__"
            virtualenv = root / "venv" / "Lib" / "__pycache__"
            release = root / "release" / "bundle" / "__pycache__"
            for path in (normal, virtualenv, release):
                path.mkdir(parents=True)
                (path / "fixture.pyc").write_bytes(b"cache")

            removed = clean_workspace_caches(root)

            self.assertEqual(removed, [str(normal)])
            self.assertFalse(normal.exists())
            self.assertTrue(virtualenv.exists())
            self.assertTrue(release.exists())


if __name__ == "__main__":
    unittest.main()
