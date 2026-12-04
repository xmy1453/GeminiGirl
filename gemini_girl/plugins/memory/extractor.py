"""异步自动记忆提取器与每日反思模块（含语用基调确定性门禁）。

核心防污染设计（吸收自参考插件 companion_v2/memory/models.py & prompts.py）：
1. 只有用户原话支持的明确事实、稳定偏好、明确计划或近期临时状态才允许入库；
2. 确定性拦截玩笑调侃 (joke_or_banter)、角色扮演 (roleplay_or_fiction)、假设推演 (hypothetical) 与一时情绪气话 (venting)；
3. 置信度低于 0.65 的候选自动丢弃；
4. 普通短期状态 (temporary_state) 自动赋予 14 天过期时间；主人明确强调或影响深刻的内容升级为长期记忆；
5. 自动识别并替换相互矛盾的旧事实 (supersedes_ids)。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import Any

from gemini_girl.antigravity.connector import UnifiedModelGateway
from gemini_girl.plugins.memory.store import MemoryStore


logger = logging.getLogger("gemini_girl.memory.extractor")

# 允许入库的语用基调
DURABLE_DISCOURSE_BASES = frozenset({
    "direct_fact",
    "stable_preference",
    "explicit_plan",
    "temporary_state",
})

# 必须确定性拦截的非事实语用基调
NON_DURABLE_DISCOURSE_BASES = frozenset({
    "joke_or_banter",
    "roleplay_or_fiction",
    "hypothetical",
    "venting",
})

VALID_DOMAINS = frozenset({
    "identity", "preference", "habit", "relationship",
    "work_study", "health", "schedule", "boundary", "other",
})

# 敏感凭据关键词，严禁将密码、私钥、Token 写入记忆库
SECRET_PATTERN = re.compile(r"(sk-[a-zA-Z0-9]{16,}|ghp_[a-zA-Z0-9]{20,}|BEGIN [A-Z ]+ PRIVATE KEY)", re.I)

EXTRACTION_SYSTEM_PROMPT = """你是一个严谨的长期记忆整理助手。请根据提供的近期对话与已有记忆清单，提取真正值得长期记住的关于【主人】的事实、偏好、约定或近期状态。
严格遵守以下规则：
1. 自动从近期对话中提取关于主人的重要信息；必须区分真实陈述与玩笑/气话/假设/角色扮演，后者绝不入库。
2. 机器人自己说出的安慰或承诺不等于主人的客观事实。
3. 判断每条信息的 importance（normal/high）和 emphasized（true/false）：影响深刻、长期改变生活或主人明确说“请记住/不要忘记/这对我很重要”的内容标为 high 或 emphasized；普通临时状态保持 normal。
4. 高影响或被主人强调的真实信息归为长期记忆；普通近期状态归为短期记忆（14 天后遗忘）。
5. 每条候选必须给出 discourse_basis：
   - direct_fact（明确事实）
   - stable_preference（稳定偏好）
   - explicit_plan（明确计划或约定）
   - temporary_state（近期临时状态，如本周感冒/出差/备考）
   - joke_or_banter / roleplay_or_fiction / hypothetical / venting（仅作标注，系统会自动拦截）
6. 若新事实覆盖了已有记忆列表中某条旧事实（例如搬家、换工作、改喜好），请在 supersedes_ids 中填入被取代旧记忆的整数 id。
7. 只输出合法 JSON，格式如下：
{
  "proposals": [
    {
      "memory_type": "fact",
      "domain": "preference",
      "predicate": "饮食偏好",
      "content": "主人对芒果过敏，不能吃芒果制品。",
      "discourse_basis": "direct_fact",
      "confidence": 0.95,
      "importance": "high",
      "emphasized": false,
      "supersedes_ids": []
    }
  ],
  "episode_summary": "若有近期经历可记忆，用一句话总结；无则填 null",
  "episode_importance": "high 或 normal；只有深刻/主人强调的共同经历标 high"
}"""


def validate_and_filter_proposals(
    proposals: list[dict[str, Any]],
    *,
    min_confidence: float = 0.65,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """对模型提取出的记忆候选执行确定性规则过滤与字段规范化（纯函数）。"""
    accepted: list[dict[str, Any]] = []
    cur = now or datetime.now(timezone.utc)

    for raw in proposals:
        if not isinstance(raw, dict):
            continue
        content = str(raw.get("content") or "").strip()
        if not content or len(content) > 500 or SECRET_PATTERN.search(content):
            continue

        basis = str(raw.get("discourse_basis") or "direct_fact").strip().lower()
        if basis in NON_DURABLE_DISCOURSE_BASES or basis not in DURABLE_DISCOURSE_BASES:
            continue

        try:
            confidence = float(raw.get("confidence", 0.0))
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < min_confidence:
            continue

        domain = str(raw.get("domain") or "other").strip().lower()
        if domain not in VALID_DOMAINS:
            domain = "other"

        mtype = str(raw.get("memory_type") or "fact").strip().lower()
        if mtype not in ("fact", "episode", "anniversary"):
            mtype = "fact"

        importance = str(raw.get("importance") or "normal").strip().lower()
        emphasized_value = raw.get("emphasized")
        emphasized = emphasized_value is True or (
            isinstance(emphasized_value, str) and emphasized_value.strip().lower() in ("true", "yes", "1")
        )
        promote = emphasized or importance == "high"
        retention = "short" if basis == "temporary_state" and not promote else "durable"
        valid_to = (cur + timedelta(days=14)).isoformat() if retention == "short" else None

        raw_supersedes = raw.get("supersedes_ids") or []
        supersedes_ids = [int(x) for x in raw_supersedes if isinstance(x, int) or (isinstance(x, str) and x.isdigit())]

        accepted.append({
            "memory_type": mtype,
            "domain": domain,
            "predicate": str(raw.get("predicate") or "").strip()[:64],
            "content": content,
            "discourse_basis": basis,
            "confidence": round(confidence, 3),
            "retention": retention,
            "valid_to": valid_to,
            "importance": "high" if promote else "normal",
            "emphasized": emphasized,
            "supersedes_ids": supersedes_ids,
        })

    return accepted[:12]




def classify_episode_retention(importance: str) -> str:
    """仅将深刻或明确强调的共同经历保存为长期记忆。"""
    return "durable" if str(importance or "").strip().lower() == "high" else "short"

def _extract_json_block(text: str) -> dict[str, Any]:
    """容错提取模型回复中的 JSON 对象（支持去除 ```json 围栏）。"""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        cleaned = cleaned[start : end + 1]
    return json.loads(cleaned)


class MemoryExtractor:
    """后台异步自动记忆提取与反思器。"""

    def __init__(self, store: MemoryStore, gateway: UnifiedModelGateway) -> None:
        self.store = store
        self.gateway = gateway

    async def extract_from_turns(
        self,
        *,
        subject_id: str,
        role_id: str,
        turns: list[dict[str, str]],
        min_confidence: float = 0.65,
    ) -> list[dict[str, Any]]:
        """从近期对话片段中异步提取新记忆，通过门禁校验后入库。"""
        if not turns:
            return []
        existing = self.store.list_memories(subject_id=subject_id, role_id=role_id, limit=30)
        existing_lines = [
            f"- [id={m['id']}] ({m['domain']}) {m['content']}" for m in existing
        ] or ["（暂无已有记忆）"]

        dialogue_lines = [
            f"{'主人' if t.get('role') == 'user' else '角色'}: {t.get('content', '')}"
            for t in turns[-12:]
        ]

        user_prompt = (
            "【已有记忆清单】\n"
            + "\n".join(existing_lines)
            + "\n\n【近期对话原文】\n"
            + "\n".join(dialogue_lines)
        )

        try:
            reply = await self.gateway.generate(
                EXTRACTION_SYSTEM_PROMPT,
                [{"role": "user", "content": user_prompt}],
                task_kind="background",
                temperature=0.2,
                max_tokens=1024,
            )
            parsed = _extract_json_block(reply.text)
        except Exception as exc:
            logger.warning("后台记忆提取失败（已安全跳过，不影响聊天）：%s", exc)
            return []

        raw_proposals = parsed.get("proposals") if isinstance(parsed, dict) else []
        valid_items = validate_and_filter_proposals(
            raw_proposals if isinstance(raw_proposals, list) else [],
            min_confidence=min_confidence,
        )

        saved: list[dict[str, Any]] = []
        existing_contents = {m["content"] for m in existing}
        # A user-forgotten durable item stays out of future automatic extraction too;
        # the archive is for recovery/audit only and is never added to the AI prompt.
        archived = self.store.list_forgotten_memories(
            subject_id=subject_id, role_id=role_id, limit=200,
        )
        existing_contents.update(m["content"] for m in archived)
        for item in valid_items:
            if item["content"] in existing_contents:
                continue
            if (
                item["retention"] == "short"
                and not item["emphasized"]
                and item["importance"] != "high"
                and self.store.is_forgotten_short_content(
                    subject_id=subject_id, role_id=role_id, content=item["content"],
                )
            ):
                continue
            record = self.store.add_memory(
                subject_id=subject_id,
                role_id=role_id,
                content=item["content"],
                memory_type=item["memory_type"],
                domain=item["domain"],
                predicate=item["predicate"],
                discourse_basis=item["discourse_basis"],
                confidence=item["confidence"],
                retention=item["retention"],
                valid_to=item["valid_to"],
                source_kind="auto_extract",
                supersedes_ids=item["supersedes_ids"],
            )
            saved.append(record)

        ep = parsed.get("episode_summary") if isinstance(parsed, dict) else None
        if isinstance(ep, str) and ep.strip() and ep.strip().lower() != "null" and len(ep.strip()) >= 8:
            episode_importance = str(parsed.get("episode_importance") or "normal").strip().lower()
            episode_retention = classify_episode_retention(episode_importance)
            if episode_retention == "short" and self.store.is_forgotten_short_content(
                subject_id=subject_id, role_id=role_id, content=ep.strip(),
            ):
                return saved
            saved.append(
                self.store.add_memory(
                    subject_id=subject_id,
                    role_id=role_id,
                    content=ep.strip(),
                    memory_type="episode",
                    domain="relationship",
                    predicate="共同经历",
                    discourse_basis="direct_fact",
                    confidence=0.9,
                    retention=episode_retention,
                    source_kind="reflection",
                )
            )
        return saved
