"""SQLite 数据库连接管理、Schema 初始化与安全在线备份模块。

采用 WAL 日志模式与可重入线程锁，保障多异步任务并发读写下的数据一致性与零锁死。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import threading
from typing import Iterator


def utc_now_iso() -> str:
    """返回标准 UTC ISO-8601 时间字符串。"""
    return datetime.now(timezone.utc).isoformat()


SCHEMA_SQL = """
-- 1. 跨平台对话历史表
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    account_id TEXT,
    chat_id TEXT NOT NULL,
    chat_type TEXT NOT NULL DEFAULT 'private',
    role TEXT NOT NULL,                  -- user / assistant / system
    sender_id TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    has_image INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_chat_time
    ON messages(platform, chat_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_subject_time
    ON messages(subject_id, created_at DESC);

-- 2. 跨平台账号身份归属绑定表（支持 QQ/微信/TG/Discord/飞书 映射到同一主人）
CREATE TABLE IF NOT EXISTS subject_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT 'default',
    user_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    is_master INTEGER NOT NULL DEFAULT 0,
    display_name TEXT NOT NULL DEFAULT '',
    bound_at TEXT NOT NULL,
    UNIQUE(platform, account_id, user_id)
);

-- 3. 分层长期记忆表（含置顶、分类事实、经历摘要、纪念日与取代链）
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    memory_type TEXT NOT NULL DEFAULT 'fact',       -- pinned / fact / episode / anniversary
    domain TEXT NOT NULL DEFAULT 'other',           -- identity / preference / habit / relationship / work_study / health / schedule / boundary / other
    predicate TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    discourse_basis TEXT NOT NULL DEFAULT 'direct_fact',
    confidence REAL NOT NULL DEFAULT 1.0,
    retention TEXT NOT NULL DEFAULT 'durable',      -- durable / short / protected
    valid_to TEXT DEFAULT NULL,                     -- 短期状态过期时间（ISO UTC）
    superseded_by INTEGER DEFAULT NULL,             -- 若被新事实取代，记录新记忆 ID
    source_kind TEXT NOT NULL DEFAULT 'manual',     -- manual / auto_extract / reflection / bilibili_live
    source_excerpt TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT DEFAULT NULL
);
CREATE INDEX IF NOT EXISTS idx_memories_active
    ON memories(subject_id, role_id, deleted_at, superseded_by);

-- 3b. 长期记忆遗忘档案（被主人删除的长期记忆不再参与召回，但可追溯）
CREATE TABLE IF NOT EXISTS forgotten_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    original_memory_id INTEGER NOT NULL,
    subject_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    memory_type TEXT NOT NULL,
    domain TEXT NOT NULL,
    predicate TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    discourse_basis TEXT NOT NULL DEFAULT 'direct_fact',
    confidence REAL NOT NULL DEFAULT 1.0,
    retention TEXT NOT NULL DEFAULT 'durable',
    valid_to TEXT DEFAULT NULL,
    superseded_by INTEGER DEFAULT NULL,
    source_kind TEXT NOT NULL DEFAULT 'manual',
    source_excerpt TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    forgotten_at TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT 'user_forgot'
);
CREATE INDEX IF NOT EXISTS idx_forgotten_memories_owner
    ON forgotten_memories(subject_id, role_id, forgotten_at DESC);

-- 3c. 短期来源遗忘标记：只留去重所需的来源键/内容哈希，不保留被遗忘正文。
CREATE TABLE IF NOT EXISTS forgotten_memory_sources (
    subject_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_excerpt TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    forgotten_at TEXT NOT NULL,
    PRIMARY KEY(subject_id, role_id, source_kind, source_excerpt, content_hash)
);

-- 4. 人设配置主表
CREATE TABLE IF NOT EXISTS personas (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    avatar TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL,
    style_rules TEXT NOT NULL DEFAULT '',
    world_view TEXT NOT NULL DEFAULT '',
    sample_dialogues TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 0,
    current_version TEXT NOT NULL DEFAULT 'v0001',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 5. 人设不可变版本历史链（支持一键回退）
CREATE TABLE IF NOT EXISTS persona_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    persona_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    version_tag TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    snapshot_json TEXT NOT NULL,
    restored_from TEXT DEFAULT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_persona_versions_pid
    ON persona_versions(persona_id, sequence DESC);

-- 6. 主人关系档案表
CREATE TABLE IF NOT EXISTS relationships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    master_nickname TEXT NOT NULL DEFAULT '主人',
    bot_self_name TEXT NOT NULL DEFAULT '星璃',
    relationship_type TEXT NOT NULL DEFAULT '贴心陪伴伙伴',
    intimacy_level INTEGER NOT NULL DEFAULT 60,
    interaction_notes TEXT NOT NULL DEFAULT '',
    birthday TEXT NOT NULL DEFAULT '',
    anniversaries_json TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL,
    UNIQUE(role_id, subject_id)
);

-- 7. 人设挂载的 SKILL.md 状态表
CREATE TABLE IF NOT EXISTS persona_skills (
    persona_id TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(persona_id, skill_name)
);

-- 8. 角色当前生活与心情状态表
CREATE TABLE IF NOT EXISTS role_states (
    role_id TEXT PRIMARY KEY,
    mood TEXT NOT NULL DEFAULT '愉悦温和',
    energy INTEGER NOT NULL DEFAULT 85,
    sleep_state TEXT NOT NULL DEFAULT 'awake',      -- awake / resting / sleeping
    current_activity TEXT NOT NULL DEFAULT '在书桌前整理笔记、等着主人来聊天',
    daily_schedule_json TEXT NOT NULL DEFAULT '[]',
    last_chat_at TEXT DEFAULT NULL,
    last_closing_at TEXT DEFAULT NULL,
    updated_at TEXT NOT NULL
);

-- 9. 主动聊天节律与退避状态表
CREATE TABLE IF NOT EXISTS proactive_state (
    subject_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    last_proactive_at TEXT DEFAULT NULL,
    unanswered_streak INTEGER NOT NULL DEFAULT 0,
    pause_until TEXT DEFAULT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(subject_id, role_id)
);

-- 10. 主动聊天候选与投递审计日志表
CREATE TABLE IF NOT EXISTS proactive_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    decision TEXT NOT NULL,              -- delivered / skipped / blocked / failed
    reason TEXT NOT NULL DEFAULT '',
    message_preview TEXT NOT NULL DEFAULT '',
    delivered INTEGER NOT NULL DEFAULT 0,
    channel TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_proactive_logs_time
    ON proactive_logs(created_at DESC);

-- 11. 未完话头跟进表
CREATE TABLE IF NOT EXISTS followup_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id TEXT NOT NULL,
    role_id TEXT NOT NULL,
    topic TEXT NOT NULL,
    due_after TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',         -- pending / asked / resolved / expired
    created_at TEXT NOT NULL,
    resolved_at TEXT DEFAULT NULL
);

-- 12. B 站直播间场次记录表
CREATE TABLE IF NOT EXISTS bilibili_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    uname TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    ended_at TEXT DEFAULT NULL,
    danmu_count INTEGER NOT NULL DEFAULT 0,
    gift_count INTEGER NOT NULL DEFAULT 0,
    summary_saved INTEGER NOT NULL DEFAULT 0
);

-- 13. B 站自主刷视频与互动记录表
CREATE TABLE IF NOT EXISTS bilibili_browse_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bvid TEXT NOT NULL,
    aid INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    thought TEXT NOT NULL DEFAULT '',
    comment_text TEXT NOT NULL DEFAULT '',
    liked INTEGER NOT NULL DEFAULT 0,
    commented INTEGER NOT NULL DEFAULT 0,
    shared_to_master INTEGER NOT NULL DEFAULT 0,
    shared_channel TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bili_browse_bvid
    ON bilibili_browse_logs(bvid);
CREATE INDEX IF NOT EXISTS idx_bili_browse_time
    ON bilibili_browse_logs(created_at DESC);
"""


class CompanionDatabase:
    """线程安全的 SQLite 陪伴数据库管理器。"""

    def __init__(self, db_path: str | Path) -> None:
        """初始化数据库路径、建表并开启 WAL 并发模式。

        Args:
            db_path: SQLite 文件路径（支持传 ':memory:' 用于单元测试）。
        """
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if self.db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(SCHEMA_SQL)
            with self.transaction() as conn:
                conn.execute("BEGIN IMMEDIATE")
                columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
                if "account_id" not in columns:
                    # Legacy messages have no provable owner account. Do not assign one.
                    conn.execute("ALTER TABLE messages ADD COLUMN account_id TEXT")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_messages_conversation "
                    "ON messages(platform, account_id, chat_type, chat_id, id DESC)"
                )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """提供自动提交/回滚的线程安全事务上下文。"""
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        """执行单条写 SQL 并提交事务。"""
        with self.transaction() as conn:
            return conn.execute(sql, params)

    def fetch_one(self, sql: str, params: tuple = ()) -> dict | None:
        """查询单条记录并以字典形式返回，不存在则返回 None。"""
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def fetch_all(self, sql: str, params: tuple = ()) -> list[dict]:
        """查询多条记录并以字典列表形式返回。"""
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def create_backup(self, backup_dir: str | Path) -> Path:
        """使用 SQLite 原生在线备份 API 创建一致性数据库快照。"""
        if self.db_path == ":memory:":
            raise ValueError("内存数据库不支持导出物理备份文件")
        target_dir = Path(backup_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = target_dir / f"companion_backup_{stamp}.db"
        with self._lock:
            dst = sqlite3.connect(str(backup_path))
            try:
                self._conn.backup(dst)
            finally:
                dst.close()
        return backup_path

    def close(self) -> None:
        """安全关闭数据库连接。"""
        with self._lock:
            self._conn.close()
