"""Bounded, process-local diagnostics for the authenticated management panel."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
from typing import Any, Callable
from urllib.parse import quote, quote_plus
from uuid import uuid4

from gemini_girl.core.config import SENSITIVE_KEYS


LOG_LIMIT = 300
LOG_LEVELS = {name: getattr(logging, name) for name in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")}
SECRET_FIELDS = SENSITIVE_KEYS | {"authorization", "cookie", "set_cookie", "bridge_token", "session_cookie", "x_api_key", "key"}
_AUTH = re.compile(r"(?i)\b(Basic|Bearer|QQBot) [\w./+=:-]+")
_FIELD = re.compile(
    r"(?i)(\b(?:" + "|".join(sorted(re.escape(key).replace("_", "[-_]") for key in SECRET_FIELDS))
    + r")\b[\"']?\s*[:=]\s*)(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;&}\]]+)"
)
_URL = re.compile(r"(?i)\b(?:https?|wss?)://[^\s'\"<>]+")
_COOKIE = re.compile(r"(?im)(\b(?:set[-_]cookie|cookie)\b[\"']?\s*[:=]\s*)[^\r\n]+")
_BASE64 = re.compile(r"(?i)data:[^\s,]{1,100};base64,[a-z0-9+/=]+|[a-z0-9+/=]{160,}")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def _secret_values(node: Any) -> set[str]:
    if isinstance(node, dict):
        values = set()
        for key, value in node.items():
            if str(key).lower().replace("-", "_") in SECRET_FIELDS and isinstance(value, str) and value:
                values.add(value)
            elif isinstance(value, (dict, list)):
                values.update(_secret_values(value))
        return values
    if isinstance(node, list):
        return {value for item in node for value in _secret_values(item)}
    return set()


def redact_log(text: str, secrets: set[str]) -> str:
    variants = {item for value in secrets for item in (value, quote(value, safe=""), quote_plus(value))}
    if variants:
        pattern = "|".join(re.escape(v) if len(v) > 3 else rf"(?<!\w){re.escape(v)}(?!\w)"
                           for v in sorted(variants, key=lambda v: (-len(v), v)))
        text = re.sub(pattern, "[已脱敏]", text)

    def clean_url(match: re.Match[str]) -> str:
        scheme, suffix = match[0].split("://", 1)
        target = re.split(r"[?#]", suffix, maxsplit=1)[0]
        authority, slash, path = target.partition("/")
        path = re.sub(r"(?i)^bot\d+:[^/]+", "bot[已脱敏]", path)
        return f"{scheme}://{authority.rsplit('@', 1)[-1]}{slash}{path}"

    text = _URL.sub(clean_url, text)
    text = _AUTH.sub(lambda m: f"{m[1]} [已脱敏]", text)
    text = _COOKIE.sub(r"\1[已脱敏]", text)
    text = _FIELD.sub(r"\1[已脱敏]", text)
    return _CONTROLS.sub("", _BASE64.sub("[已省略编码数据]", text))


def redact_runtime_message(text: str, config: dict[str, Any]) -> str:
    return redact_log(text, _secret_values(config))


class RuntimeLogs(logging.Handler):
    def __init__(self, config: Callable[[], dict[str, Any]], *, capacity: int = LOG_LIMIT) -> None:
        super().__init__(logging.DEBUG)
        self._config = config
        self._entries: deque[dict[str, Any]] = deque(maxlen=capacity)
        self._cursor = 0
        self.stream_id = uuid4().hex
        self._logger = logging.getLogger("gemini_girl")
        existing = next((h for h in self._logger.handlers if isinstance(h, RuntimeLogs)), None)
        self._original_level = existing._original_level if existing else self._logger.level
        self._logger.addHandler(self)
        self._logger.setLevel(logging.DEBUG)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = redact_runtime_message(self.format(record), self._config())
            self._cursor += 1
            self._entries.append({
                "id": self._cursor,
                "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
                "level": record.levelname,
                "source": record.name.removeprefix("gemini_girl."),
                "message": (message[:1800] + ("…" if len(message) > 1800 else "")).replace("\n", "\n  "),
            })
        except Exception:
            # Never fall back to printing the raw record on a redaction failure.
            pass

    def snapshot(self, *, stream_id: str = "", after: int = 0) -> dict[str, Any]:
        self.acquire()
        try:
            reset = stream_id != self.stream_id or after > self._cursor
            oldest = self._entries[0]["id"] if self._entries else self._cursor + 1
            reset = reset or after < oldest - 1
            return {"stream_id": self.stream_id, "cursor": self._cursor, "oldest": oldest, "reset": reset,
                    "entries": [item.copy() for item in self._entries if reset or item["id"] > after]}
        finally:
            self.release()

    def export(self, data_dir: Path, level: str, *, stream_id: str = "", first: int = 0, last: int = 0) -> Path | None:
        minimum = LOG_LEVELS[level]
        batch = self.snapshot()
        if stream_id and (stream_id != batch["stream_id"] or first < batch["oldest"] or last > batch["cursor"]):
            raise ValueError("日志已滚动淘汰或服务已重启，请刷新后再导出")
        entries = [item for item in batch["entries"] if LOG_LEVELS.get(item["level"], 0) >= minimum
                   and (not stream_id or first <= item["id"] <= last)]
        if not entries:
            return None
        directory = data_dir / "log"
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = directory / f"geminigirl-{stamp}.log"
        with path.open("x", encoding="utf-8-sig", newline="\n") as file:
            for item in entries:
                file.write(f"[{item['timestamp']}] [{item['level']}] [{item['source']}] {item['message']}\n")
        return path.resolve()

    def close(self) -> None:
        if self in self._logger.handlers:
            self._logger.removeHandler(self)
            if not any(isinstance(handler, RuntimeLogs) for handler in self._logger.handlers):
                self._logger.setLevel(self._original_level)
        super().close()
