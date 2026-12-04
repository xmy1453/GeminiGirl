"""拟人回复清理、引文与代码块保护智能分段器及自然打字延迟计算模块。

借鉴参考插件 core_reply_cleanup.py 与 segmentation 规范：
1. 自动剥离模型误残留的内部控制标签，合并完全相同的整段复读；
2. 分段时严格保护成对引号（“” / ""）、括号（（） / ()）与 Markdown 三反引号代码块内部不被切断；
3. 按字符数计算贴近真人的打字延迟（0.5s ~ 2.0s）。
"""

from __future__ import annotations

import re


# 匹配误输出的 XML/尖括号内部控制标签
INTERNAL_TAG_RE = re.compile(r"</?(?:pc_[a-z0-9_]+|thought|thinking|internal_note)[^>]*>", re.I)


def clean_reply_text(text: str) -> str:
    """清理模型回复中的内部控制标签、多余空行与整段重复内容。"""
    cleaned = INTERNAL_TAG_RE.sub("", text or "").strip()
    if not cleaned:
        return ""
    lines = [line.rstrip() for line in cleaned.splitlines()]
    deduped: list[str] = []
    for line in lines:
        # 仅合并连续出现的完全相同长句，保留正常叠词或短语气词
        if deduped and line.strip() and len(line.strip()) >= 8 and line.strip() == deduped[-1].strip():
            continue
        deduped.append(line)
    result = "\n".join(deduped).strip()
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result


def split_into_bubbles(text: str, *, max_bubbles: int = 4) -> list[str]:
    """将一段回复拆分为多个自然聊天气泡，严格保护引文、括号与代码块不被拦腰切断。"""
    cleaned = clean_reply_text(text)
    if not cleaned:
        return []
    if max_bubbles <= 1 or len(cleaned) <= 28:
        return [cleaned]

    # 若包含 Markdown 代码块，优先按代码块整体边界切分或直接整体返回，避免代码语法断裂
    if "```" in cleaned:
        return _split_respecting_codeblocks(cleaned, max_bubbles=max_bubbles)

    # 扫描字符级安全切分点（仅在引号深度与括号深度均为 0 时允许断句）
    candidates: list[str] = []
    buf: list[str] = []
    quote_pairs = {'"': '"', "“": "”", "「": "」", "『": "』"}
    close_to_open = {v: k for k, v in quote_pairs.items()}
    quote_stack: list[str] = []
    paren_depth = 0

    sentence_enders = frozenset("。！？!?；;\n")

    for i, ch in enumerate(cleaned):
        buf.append(ch)
        if ch in quote_pairs:
            # 英文直双引号同一字符开闭切换
            if ch == '"' and quote_stack and quote_stack[-1] == '"':
                quote_stack.pop()
            else:
                quote_stack.append(ch)
        elif ch in close_to_open and quote_stack and quote_stack[-1] == close_to_open[ch]:
            quote_stack.pop()
        elif ch in ("(", "（", "[", "【"):
            paren_depth += 1
        elif ch in (")", "）", "]", "】"):
            paren_depth = max(0, paren_depth - 1)

        is_safe = not quote_stack and paren_depth == 0
        if is_safe and ch in sentence_enders:
            # 连续标点（如 "！？" 或 "..."）不拆开
            next_ch = cleaned[i + 1] if i + 1 < len(cleaned) else ""
            if next_ch in sentence_enders or next_ch in ("”", "」", "』", '"', "）", ")"):
                continue
            seg = "".join(buf).strip()
            if seg:
                candidates.append(seg)
                buf.clear()

    tail = "".join(buf).strip()
    if tail:
        candidates.append(tail)

    if not candidates:
        return [cleaned]

    # 合并过短气泡并限制不超过 max_bubbles
    merged: list[str] = []
    for seg in candidates:
        if merged and len(merged[-1]) < 12 and len(merged[-1]) + len(seg) < 80:
            merged[-1] = f"{merged[-1]} {seg}" if merged[-1][-1].isascii() else f"{merged[-1]}{seg}"
        else:
            merged.append(seg)

    while len(merged) > max_bubbles:
        # 将最短的相邻两段合并
        best_idx = 0
        best_len = 10**9
        for idx in range(len(merged) - 1):
            pair_len = len(merged[idx]) + len(merged[idx + 1])
            if pair_len < best_len:
                best_len = pair_len
                best_idx = idx
        merged[best_idx : best_idx + 2] = [f"{merged[best_idx]}\n{merged[best_idx + 1]}"]

    return [m.strip() for m in merged if m.strip()]


def _split_respecting_codeblocks(text: str, *, max_bubbles: int) -> list[str]:
    """包含三反引号代码块时的安全分段：代码块永不被拆开。"""
    parts = re.split(r"(```[\s\S]*?```)", text)
    bubbles: list[str] = []
    for part in parts:
        p = part.strip()
        if not p:
            continue
        if p.startswith("```"):
            bubbles.append(p)
        else:
            bubbles.extend(split_into_bubbles(p, max_bubbles=max(1, max_bubbles - len(bubbles))))
    while len(bubbles) > max_bubbles:
        bubbles[-2] = f"{bubbles[-2]}\n{bubbles[-1]}"
        bubbles.pop()
    return bubbles


def calc_typing_delay(segment: str) -> float:
    """根据段落长度计算自然打字间隔（秒）。"""
    length = len(segment or "")
    return round(min(2.0, max(0.5, 0.4 + length * 0.018)), 2)
