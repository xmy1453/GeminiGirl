"""分层长期记忆存储与中文混合检索引擎。

借鉴参考插件 companion_v2/memory 的核心理念：
1. 区分置顶核心记忆 (pinned)、长期/短期事实 (fact)、共同经历 (episode) 与纪念日 (anniversary)；
2. 支持新旧事实取代链 (superseded_by)，避免记忆前后矛盾；
3. 支持短期状态自动过期 (valid_to)，到期不再召回污染对话；
4. 针对中文无空格分词场景实现 2-gram + 关键词混合加权检索，并附带自然时间质感描述。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re
from typing import Any

from gemini_girl.core.database import CompanionDatabase, utc_now_iso


def format_relative_time_zh(iso_time: str, *, now: datetime | None = None) -> str:
    """将 ISO 时间戳转换为贴近真人回忆的模糊时间跨度，避免生硬报数据库时间戳。"""
    if not iso_time:
        return "之前"
    try:
        dt = datetime.fromisoformat(iso_time)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return "之前"
    cur = now or datetime.now(timezone.utc)
    delta = cur - dt
    days = max(0, delta.days)
    if days == 0:
        hours = int(delta.total_seconds() // 3600)
        if hours < 1:
            return "刚才"
        return f"{hours}小时前"
    if days == 1:
        return "昨天"
    if days < 7:
        return f"{days}天前"
    if days < 30:
        return f"{days // 7}周前"
    if days < 365:
        return f"{days // 30}个月前"
    return f"{days // 365}年前"


def _extract_query_tokens(query: str) -> list[str]:
    """针对中英文混合查询提取检索 Token（中文按连续词与 2-gram 切分，英文按单词切分）。"""
    text = (query or "").strip().lower()
    if not text:
        return []
    tokens: list[str] = []
    # 英文/数字单词
    for word in re.findall(r"[a-z0-9_]+", text):
        if len(word) >= 2:
            tokens.append(word)
    # 中文连续片段与 2-gram
    for seg in re.findall(r"[\u4e00-\u9fff]+", text):
        if len(seg) <= 4:
            tokens.append(seg)
        for i in range(len(seg) - 1):
            tokens.append(seg[i : i + 2])
    # 去重保序
    seen: set[str] = set()
    result: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.add(tok)
            result.append(tok)
    return result


class MemoryStore:
    """SQLite 分层记忆存储与混合检索管理器。"""

    def __init__(self, db: CompanionDatabase) -> None:
        self.db = db
        self._run_lifecycle_migrations()

    def _record_source_tombstone(self, conn: Any, item: dict[str, Any], now: str) -> None:
        """保留来源去重键，但不把短期记忆正文留在遗忘标记中。"""
        source = str(item.get("source_kind") or "")
        if not source:
            return
        content = str(item.get("content") or "").strip()
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest() if content else ""
        excerpt = str(item.get("source_excerpt") or "")[:300]
        if not excerpt and not digest:
            return
        conn.execute(
            """INSERT OR IGNORE INTO forgotten_memory_sources(
                   subject_id, role_id, source_kind, source_excerpt, content_hash, forgotten_at
               ) VALUES (?, ?, ?, ?, ?, ?)""",
            (item["subject_id"], item["role_id"], source, excerpt, digest, now),
        )

    def _run_lifecycle_migrations(self) -> None:
        """补齐旧短期记忆期限，归档旧长期遗忘项并清除旧 B 站记忆缓存。"""
        rows = self.db.fetch_all(
            "SELECT id, created_at FROM memories WHERE retention = 'short' AND valid_to IS NULL AND deleted_at IS NULL"
        )
        for row in rows:
            try:
                created = datetime.fromisoformat(row["created_at"])
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                created = datetime.now(timezone.utc)
            self.db.execute(
                "UPDATE memories SET valid_to = ? WHERE id = ? AND valid_to IS NULL",
                ((created + timedelta(days=14)).isoformat(), int(row["id"])),
            )

        self.db.execute(
            "CREATE TABLE IF NOT EXISTS memory_maintenance (key TEXT PRIMARY KEY, completed_at TEXT NOT NULL)"
        )
        migration_key = "memory_forgetting_migration_v2"
        if self.db.fetch_one("SELECT key FROM memory_maintenance WHERE key = ?", (migration_key,)):
            self.forget_expired_short_memories()
            return

        now = utc_now_iso()
        with self.db.transaction() as conn:
            # The old implementation soft-deleted records but never archived long-term
            # memories or erased short-term payloads. Migrate those states once.
            old_deleted = [dict(row) for row in conn.execute(
                "SELECT * FROM memories WHERE deleted_at IS NOT NULL OR superseded_by IS NOT NULL"
            ).fetchall()]
            for item in old_deleted:
                if item["retention"] == "short":
                    self._record_source_tombstone(conn, item, item.get("deleted_at") or now)
                else:
                    conn.execute(
                        """INSERT INTO forgotten_memories(
                               original_memory_id, subject_id, role_id, memory_type, domain,
                               predicate, content, discourse_basis, confidence, retention,
                               valid_to, superseded_by, source_kind, source_excerpt,
                               created_at, updated_at, forgotten_at, reason
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'legacy_forgotten')""",
                        (
                            item["id"], item["subject_id"], item["role_id"], item["memory_type"],
                            item["domain"], item["predicate"], item["content"], item["discourse_basis"],
                            item["confidence"], item["retention"], item["valid_to"], item["superseded_by"],
                            item["source_kind"], item["source_excerpt"], item["created_at"],
                            item["updated_at"], item.get("deleted_at") or now,
                        ),
                    )

            # B 站短期条目属于独立模块缓存：保留无正文 tombstone，清掉当前缓存正文。
            old_bili = [dict(row) for row in conn.execute(
                "SELECT * FROM memories WHERE source_kind = 'bilibili_browse'"
            ).fetchall()]
            for item in old_bili:
                self._record_source_tombstone(conn, item, now)
            conn.execute(
                "DELETE FROM memories WHERE deleted_at IS NOT NULL "
                "OR superseded_by IS NOT NULL OR source_kind = 'bilibili_browse'"
            )
            conn.execute(
                "INSERT INTO memory_maintenance(key, completed_at) VALUES (?, ?)",
                (migration_key, now),
            )

        self.forget_expired_short_memories()

    def forget_expired_short_memories(self) -> int:
        """物理遗忘到期短期正文；来源型条目只保留不含正文的防重标记。"""
        now = utc_now_iso()
        with self.db.transaction() as conn:
            rows = [dict(row) for row in conn.execute(
                """SELECT * FROM memories
                   WHERE retention = 'short' AND deleted_at IS NULL
                     AND valid_to IS NOT NULL AND valid_to <= ?""",
                (now,),
            ).fetchall()]
            for item in rows:
                self._record_source_tombstone(conn, item, now)
            if rows:
                ids = [int(item["id"]) for item in rows]
                placeholders = ",".join("?" for _ in ids)
                conn.execute(f"DELETE FROM memories WHERE id IN ({placeholders})", tuple(ids))
        return len(rows)

    def add_memory(
        self,
        *,
        subject_id: str,
        role_id: str,
        content: str,
        memory_type: str = "fact",
        domain: str = "other",
        predicate: str = "",
        discourse_basis: str = "direct_fact",
        confidence: float = 1.0,
        retention: str = "durable",
        valid_to: str | None = None,
        source_kind: str = "manual",
        source_excerpt: str = "",
        supersedes_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        """写入一条新记忆，并在需要时自动将旧冲突事实标记为已被取代。"""
        cleaned = (content or "").strip()
        if not cleaned:
            raise ValueError("记忆内容不能为空")
        now = utc_now_iso()
        if retention == "short" and not valid_to:
            valid_to = (datetime.now(timezone.utc) + timedelta(days=14)).isoformat()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO memories(
                    subject_id, role_id, memory_type, domain, predicate, content,
                    discourse_basis, confidence, retention, valid_to, superseded_by,
                    source_kind, source_excerpt, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    subject_id, role_id, memory_type, domain, predicate.strip(), cleaned,
                    discourse_basis, float(confidence), retention, valid_to,
                    source_kind, source_excerpt[:300], now, now,
                ),
            )
            new_id = int(cur.lastrowid)
            if supersedes_ids:
                placeholders = ",".join("?" for _ in supersedes_ids)
                ids = [int(i) for i in supersedes_ids]
                old_rows = [dict(row) for row in conn.execute(
                    f"""SELECT * FROM memories WHERE id IN ({placeholders})
                        AND subject_id = ? AND role_id = ? AND deleted_at IS NULL
                        AND superseded_by IS NULL""",
                    (*ids, subject_id, role_id),
                ).fetchall()]
                for old_item in old_rows:
                    if old_item["retention"] == "short":
                        self._record_source_tombstone(conn, old_item, now)
                conn.execute(
                    f"""
                    INSERT INTO forgotten_memories(
                        original_memory_id, subject_id, role_id, memory_type, domain,
                        predicate, content, discourse_basis, confidence, retention,
                        valid_to, superseded_by, source_kind, source_excerpt,
                        created_at, updated_at, forgotten_at, reason
                    )
                    SELECT id, subject_id, role_id, memory_type, domain, predicate,
                           content, discourse_basis, confidence, retention, valid_to,
                           ?, source_kind, source_excerpt, created_at, updated_at, ?, 'superseded'
                    FROM memories
                    WHERE id IN ({placeholders}) AND subject_id = ? AND role_id = ?
                      AND retention != 'short' AND deleted_at IS NULL AND superseded_by IS NULL
                    """,
                    (new_id, now, *ids, subject_id, role_id),
                )
                conn.execute(
                    f"""DELETE FROM memories WHERE id IN ({placeholders})
                        AND subject_id = ? AND role_id = ? AND deleted_at IS NULL
                        AND superseded_by IS NULL""",
                    (*ids, subject_id, role_id),
                )
        item = self.get_memory(new_id)
        assert item is not None
        return item

    def get_memory(self, memory_id: int) -> dict[str, Any] | None:
        """按主键 ID 查询单条记忆（含已删除检查）。"""
        return self.db.fetch_one(
            "SELECT * FROM memories WHERE id = ? AND deleted_at IS NULL",
            (int(memory_id),),
        )

    def update_memory(
        self,
        memory_id: int,
        *,
        content: str | None = None,
        memory_type: str | None = None,
        domain: str | None = None,
        predicate: str | None = None,
    ) -> dict[str, Any] | None:
        """手动编辑已有记忆的内容、类型或语义域。"""
        existing = self.get_memory(memory_id)
        if not existing:
            return None
        new_content = content.strip() if content is not None else existing["content"]
        if not new_content:
            raise ValueError("记忆内容不能为空")
        new_type = memory_type or existing["memory_type"]
        new_domain = domain or existing["domain"]
        new_pred = predicate if predicate is not None else existing["predicate"]
        now = utc_now_iso()
        self.db.execute(
            """
            UPDATE memories
            SET content = ?, memory_type = ?, domain = ?, predicate = ?, updated_at = ?
            WHERE id = ? AND deleted_at IS NULL
            """,
            (new_content, new_type, new_domain, new_pred, now, int(memory_id)),
        )
        return self.get_memory(memory_id)

    def toggle_pin(self, memory_id: int, pinned: bool) -> dict[str, Any] | None:
        """置顶或取消置顶一条记忆（置顶记忆每轮对话稳定注入）。"""
        existing = self.get_memory(memory_id)
        if not existing:
            return None
        target_type = "pinned" if pinned else "fact"
        self.db.execute(
            "UPDATE memories SET memory_type = ?, updated_at = ? WHERE id = ?",
            (target_type, utc_now_iso(), int(memory_id)),
        )
        return self.get_memory(memory_id)

    def delete_memory(self, memory_id: int) -> bool:
        """遗忘记忆；长期记忆先复制到独立档案，短期记忆直接逻辑遗忘。"""
        now = utc_now_iso()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ? AND deleted_at IS NULL",
                (int(memory_id),),
            ).fetchone()
            if row is None:
                return False
            item = dict(row)
            if item["retention"] != "short":
                conn.execute(
                    """
                    INSERT INTO forgotten_memories(
                        original_memory_id, subject_id, role_id, memory_type, domain,
                        predicate, content, discourse_basis, confidence, retention,
                        valid_to, superseded_by, source_kind, source_excerpt,
                        created_at, updated_at, forgotten_at, reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'user_forgot')
                    """,
                    (
                        item["id"], item["subject_id"], item["role_id"], item["memory_type"],
                        item["domain"], item["predicate"], item["content"], item["discourse_basis"],
                        item["confidence"], item["retention"], item["valid_to"], item["superseded_by"],
                        item["source_kind"], item["source_excerpt"], item["created_at"], item["updated_at"], now,
                    ),
                )
            else:
                self._record_source_tombstone(conn, item, now)
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (int(memory_id),))
            return cur.rowcount > 0

    def is_forgotten_short_content(self, *, subject_id: str, role_id: str, content: str) -> bool:
        """判断短期正文是否已被显式遗忘或过期（仅以哈希查询）。"""
        cleaned = (content or "").strip()
        if not cleaned:
            return False
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
        return self.db.fetch_one(
            """SELECT 1 AS found FROM forgotten_memory_sources
               WHERE subject_id = ? AND role_id = ? AND content_hash = ? LIMIT 1""",
            (subject_id, role_id, digest),
        ) is not None

    def list_forgotten_memories(
        self, *, subject_id: str, role_id: str, limit: int = 80,
    ) -> list[dict[str, Any]]:
        """列出被遗忘并归档的长期记忆（不参与 AI 召回）。"""
        return self.db.fetch_all(
            """SELECT * FROM forgotten_memories
               WHERE subject_id = ? AND role_id = ?
               ORDER BY forgotten_at DESC, id DESC LIMIT ?""",
            (subject_id, role_id, max(1, min(200, int(limit)))),
        )

    def list_memories(
        self,
        *,
        subject_id: str,
        role_id: str | None = None,
        memory_type: str | None = None,
        retention: str | None = None,
        source_kind: str | None = None,
        exclude_source_kinds: list[str] | None = None,
        exclude_short: bool = False,
        keyword: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """分页列出当前有效记忆（支持按长期/短期、来源分类与关键词筛选）。"""
        self.forget_expired_short_memories()
        now = utc_now_iso()
        clauses = [
            "subject_id = ?",
            "deleted_at IS NULL",
            "superseded_by IS NULL",
            "(valid_to IS NULL OR valid_to > ?)",
        ]
        params: list[Any] = [subject_id, now]
        if role_id:
            clauses.append("role_id = ?")
            params.append(role_id)
        if memory_type and memory_type != "all":
            clauses.append("memory_type = ?")
            params.append(memory_type)
        if retention and retention != "all":
            clauses.append("retention = ?")
            params.append(retention)
        elif exclude_short:
            clauses.append("retention != 'short'")
        if source_kind and source_kind != "all":
            clauses.append("source_kind = ?")
            params.append(source_kind)
        for excluded_source in exclude_source_kinds or []:
            clauses.append("source_kind != ?")
            params.append(str(excluded_source))
        if keyword.strip():
            clauses.append("(content LIKE ? OR predicate LIKE ?)")
            kw = f"%{keyword.strip()}%"
            params.extend([kw, kw])
        params.append(max(1, min(200, int(limit))))
        sql = f"""
            SELECT * FROM memories
            WHERE {' AND '.join(clauses)}
            ORDER BY CASE WHEN memory_type = 'pinned' THEN 0 ELSE 1 END, id DESC
            LIMIT ?
        """
        return self.db.fetch_all(sql, tuple(params))

    def delete_by_source_kind(
        self,
        *,
        subject_id: str,
        role_id: str,
        source_kind: str,
    ) -> int:
        """批量删除指定来源的记忆（如 bilibili_browse 或 proactive）。"""
        now = utc_now_iso()
        with self.db.transaction() as conn:
            source_rows = [dict(row) for row in conn.execute(
                """SELECT * FROM memories WHERE subject_id = ? AND role_id = ?
                   AND source_kind = ? AND retention = 'short' AND deleted_at IS NULL""",
                (subject_id, role_id, source_kind),
            ).fetchall()]
            for item in source_rows:
                self._record_source_tombstone(conn, item, now)
            conn.execute(
                """
                INSERT INTO forgotten_memories(
                    original_memory_id, subject_id, role_id, memory_type, domain,
                    predicate, content, discourse_basis, confidence, retention,
                    valid_to, superseded_by, source_kind, source_excerpt,
                    created_at, updated_at, forgotten_at, reason
                )
                SELECT id, subject_id, role_id, memory_type, domain, predicate, content,
                       discourse_basis, confidence, retention, valid_to, superseded_by,
                       source_kind, source_excerpt, created_at, updated_at, ?, 'user_forgot'
                FROM memories
                WHERE subject_id = ? AND role_id = ? AND source_kind = ?
                  AND retention != 'short' AND deleted_at IS NULL
                """,
                (now, subject_id, role_id, source_kind),
            )
            cur = conn.execute(
                """DELETE FROM memories
                   WHERE subject_id = ? AND role_id = ? AND source_kind = ? AND deleted_at IS NULL""",
                (subject_id, role_id, source_kind),
            )
        return int(cur.rowcount or 0)

    def sync_recent_memories(
        self,
        *,
        subject_id: str,
        role_id: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """自动读取最近的刷 B 站记录与主动聊天记录，去重后沉淀为短期记忆。"""
        added: list[dict[str, Any]] = []
        # Keep deleted source-backed rows in the dedupe set: otherwise a list refresh
        # immediately recreates a memory the user just deleted from its source log.
        existing_rows = self.db.fetch_all(
            """
            SELECT source_kind, source_excerpt, content FROM memories
            WHERE subject_id = ? AND role_id = ?
              AND source_kind IN ('bilibili_browse', 'proactive')
            """,
            (subject_id, role_id),
        )
        seen_tags: set[str] = set()
        # Keep the two short-term feeds independent: one feed must not suppress a
        # distinct memory from the other feed merely because their text happens to match.
        seen_contents: dict[str, set[str]] = {
            "bilibili_browse": set(),
            "proactive": set(),
        }
        seen_hashes: dict[str, set[str]] = {"bilibili_browse": set(), "proactive": set()}
        for r in existing_rows:
            source = str(r.get("source_kind") or "")
            if r.get("source_excerpt"):
                seen_tags.add(f"{source}:{r['source_excerpt']}")
            if r.get("content") and source in seen_contents:
                content = str(r["content"]).strip()
                seen_contents[source].add(content)
                seen_hashes[source].add(hashlib.sha256(content.encode("utf-8")).hexdigest())
        forgotten_sources = self.db.fetch_all(
            """SELECT source_kind, source_excerpt, content_hash FROM forgotten_memory_sources
               WHERE subject_id = ? AND role_id = ?""",
            (subject_id, role_id),
        )
        for row in forgotten_sources:
            source = str(row.get("source_kind") or "")
            if source not in seen_contents:
                continue
            if row.get("source_excerpt"):
                seen_tags.add(f"{source}:{row['source_excerpt']}")
            if row.get("content_hash"):
                seen_hashes[source].add(str(row["content_hash"]))

        # 1. 自动读取最近刷 B 站记录
        bili_rows = self.db.fetch_all(
            "SELECT id, bvid, title, author, thought FROM bilibili_browse_logs ORDER BY id DESC LIMIT ?",
            (max(1, min(30, limit)),),
        )
        for row in reversed(bili_rows):
            bvid = str(row.get("bvid") or "").strip()
            tag = f"bilibili_browse:bili:{bvid}" if bvid else f"bilibili_browse:bili_id:{row['id']}"
            content = (
                f"在 B 站刷到了《{row.get('title') or ''}》"
                f"（UP主：{row.get('author') or '未知'}，{bvid}），"
                f"感想：{row.get('thought') or ''}"
            ).strip()
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if tag in seen_tags or content_hash in seen_hashes["bilibili_browse"] or content in seen_contents["bilibili_browse"] or any(
                bvid and bvid in existing_content for existing_content in seen_contents["bilibili_browse"]
            ):
                continue
            item = self.add_memory(
                subject_id=subject_id,
                role_id=role_id,
                content=content,
                memory_type="episode",
                domain="other",
                predicate="B站刷视频",
                discourse_basis="direct_fact",
                confidence=0.85,
                retention="short",
                source_kind="bilibili_browse",
                source_excerpt=f"bili:{bvid}" if bvid else f"bili_id:{row['id']}",
            )
            seen_tags.add(tag)
            seen_contents["bilibili_browse"].add(content)
            seen_hashes["bilibili_browse"].add(content_hash)
            added.append(item)

        # 2. 自动读取最近主动聊天记录
        proactive_rows = self.db.fetch_all(
            """
            SELECT id, trigger_type, message_preview, channel
            FROM proactive_logs
            WHERE subject_id = ? AND role_id = ?
              AND decision IN ('delivered', 'preview_only')
              AND message_preview != ''
            ORDER BY id DESC LIMIT ?
            """,
            (subject_id, role_id, max(1, min(30, limit))),
        )
        for row in reversed(proactive_rows):
            pid = int(row["id"])
            tag = f"proactive:proactive:{pid}"
            preview = str(row.get("message_preview") or "").strip()
            if not preview:
                continue
            content = f"主动联系了主人（{row.get('trigger_type') or '日常'}）：{preview}"
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            if tag in seen_tags or content_hash in seen_hashes["proactive"] or content in seen_contents["proactive"]:
                continue
            item = self.add_memory(
                subject_id=subject_id,
                role_id=role_id,
                content=content,
                memory_type="episode",
                domain="relationship",
                predicate="主动聊天",
                discourse_basis="direct_fact",
                confidence=0.85,
                retention="short",
                source_kind="proactive",
                source_excerpt=f"proactive:{pid}",
            )
            seen_tags.add(tag)
            seen_contents["proactive"].add(content)
            seen_hashes["proactive"].add(content_hash)
            added.append(item)

        return added

    def get_pinned_memories(self, *, subject_id: str, role_id: str, limit: int = 12) -> list[dict[str, Any]]:
        """获取所有置顶核心记忆。"""
        return self.list_memories(subject_id=subject_id, role_id=role_id, memory_type="pinned", limit=limit)

    def search_memories(
        self,
        *,
        subject_id: str,
        role_id: str,
        query: str,
        limit: int = 6,
        source_kind: str | None = None,
        retention: str | None = None,
        exclude_short: bool = False,
        exclude_source_kinds: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """中文友好混合检索：结合词法匹配度、置信度与时间新鲜度返回 Top-K 相关记忆。"""
        self.forget_expired_short_memories()
        excluded = [str(item) for item in (exclude_source_kinds or []) if str(item)]
        exclusion_sql = ""
        exclusion_params: list[str] = []
        if source_kind and source_kind != "all":
            exclusion_sql += " AND source_kind = ?"
            exclusion_params.append(str(source_kind))
        if retention and retention != "all":
            exclusion_sql += " AND retention = ?"
            exclusion_params.append(str(retention))
        elif exclude_short:
            exclusion_sql += " AND retention != 'short'"
        if excluded:
            exclusion_sql += f" AND source_kind NOT IN ({','.join('?' for _ in excluded)})"
            exclusion_params.extend(excluded)
        candidates = self.db.fetch_all(
            f"""
            SELECT * FROM memories
            WHERE subject_id = ? AND role_id = ?
              AND memory_type != 'pinned'
              AND deleted_at IS NULL
              AND superseded_by IS NULL
              AND (valid_to IS NULL OR valid_to > ?)
              {exclusion_sql}
            ORDER BY id DESC
            LIMIT 300
            """,
            (subject_id, role_id, utc_now_iso(), *exclusion_params),
        )
        if not candidates:
            return []

        tokens = _extract_query_tokens(query)
        now = datetime.now(timezone.utc)
        scored: list[tuple[float, dict[str, Any]]] = []

        for row in candidates:
            haystack = f"{row['predicate']} {row['content']} {row['domain']}".lower()
            hit_score = 0.0
            if tokens:
                for tok in tokens:
                    if tok in haystack:
                        hit_score += 2.0 if len(tok) >= 3 else 1.0
                if hit_score == 0.0:
                    continue
            else:
                # 查询词为空时按最新经历/事实兜底
                hit_score = 0.5

            # 结合置信度与时间衰减
            try:
                created = datetime.fromisoformat(row["created_at"])
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                age_days = max(0.0, (now - created).total_seconds() / 86400.0)
            except ValueError:
                age_days = 7.0
            recency_bonus = 1.0 / (1.0 + age_days / 30.0)
            total_score = hit_score + float(row.get("confidence", 1.0)) * 0.6 + recency_bonus * 0.5
            row_copy = dict(row)
            row_copy["relative_time"] = format_relative_time_zh(row["created_at"], now=now)
            scored.append((total_score, row_copy))

        scored.sort(key=lambda item: item[0], reverse=True)
        return [item[1] for item in scored[:limit]]

    def stats(
        self, *, subject_id: str, role_id: str, exclude_source_kinds: list[str] | None = None,
    ) -> dict[str, int]:
        """统计当前各类有效记忆数量，供仪表盘展示。"""
        self.forget_expired_short_memories()
        rows = self.db.fetch_all(
            """SELECT memory_type, retention, source_kind, COUNT(*) AS cnt FROM memories
               WHERE subject_id = ? AND role_id = ?
                 AND deleted_at IS NULL AND superseded_by IS NULL
                 AND (valid_to IS NULL OR valid_to > ?)
               GROUP BY memory_type, retention, source_kind""",
            (subject_id, role_id, utc_now_iso()),
        )
        excluded = set(exclude_source_kinds or [])
        counts = {
            "pinned": 0, "fact": 0, "episode": 0, "anniversary": 0,
            "durable": 0, "short": 0, "ordinary_short": 0,
            "bilibili_browse": 0, "proactive": 0,
        }
        for row in rows:
            source = str(row.get("source_kind") or "")
            if source in excluded:
                continue
            count = int(row["cnt"])
            memory_type = str(row.get("memory_type") or "")
            if memory_type in counts:
                counts[memory_type] += count
            if row.get("retention") == "short":
                counts["short"] += count
                if source not in ("bilibili_browse", "proactive"):
                    counts["ordinary_short"] += count
            else:
                counts["durable"] += count
            if source in ("bilibili_browse", "proactive"):
                counts[source] += count
        counts["total"] = counts["pinned"] + counts["fact"] + counts["episode"] + counts["anniversary"]
        return counts
