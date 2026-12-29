from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any


COOKIE_NAME_RE = re.compile(
    r"(?i)(^|_)(hatch|session|auth|cookie|secret|token|__host-|__secure-|"
    r"one_?tap|refresh|access)"
)

# 显示参数和开关，值是 "2"、"1280x720"、"0" 这类，不是凭据。把它们当原值全文替换，
# 日志里短数字会被打码，避免误伤号代号与任务 ID。
BENIGN_COOKIE_NAMES = frozenset({"dpr", "wd", "ps_l", "ps_n"})

# 名字不像凭据的 cookie，值短于这个长度不做全文替换（以它为键名的字段照样整值打码）：
# 这么短当不了凭据，替换了只会把日志里的数字和单词打烂。名字像凭据的（hatch_*、session、token……）再短也照样替换。
MIN_SCRUB_LENGTH = 8


class Redactor:
    """按 cookie 名脱敏，并对日志字符串中出现的 cookie 原值做二次清除。"""

    def __init__(self) -> None:
        self._names: set[str] = set()
        self._values: list[str] = []
        self._lock = threading.Lock()

    def add_cookie(self, name: str, value: Any) -> None:
        if not name or str(name) in BENIGN_COOKIE_NAMES:
            return
        with self._lock:
            self._names.add(str(name))
            if value is not None and str(value) != "":
                text = str(value)
                if len(text) < MIN_SCRUB_LENGTH and not COOKIE_NAME_RE.search(str(name)):
                    return
                if text not in self._values:
                    self._values.append(text)
                    self._values.sort(key=len, reverse=True)

    def add_cookies(self, cookies: dict[str, Any] | None) -> None:
        for name, value in (cookies or {}).items():
            self.add_cookie(str(name), value)

    def _is_cookie_name(self, name: str) -> bool:
        return name in self._names or bool(COOKIE_NAME_RE.search(name))

    def scrub_text(self, text: str) -> str:
        result = text
        with self._lock:
            values = list(self._values)
        for value in values:
            if value and value in result:
                result = result.replace(value, "[REDACTED]")
        return result

    def redact(self, value: Any, key: str = "") -> Any:
        if key and self._is_cookie_name(key):
            return "[REDACTED]"
        if isinstance(value, dict):
            return {str(k): self.redact(v, str(k)) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.redact(v) for v in value]
        if isinstance(value, str):
            return self.scrub_text(value)
        return value


class JsonLogger:
    def __init__(self, path: Path, redactor: Redactor | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.redactor = redactor or Redactor()
        self._lock = threading.Lock()

    def log(self, event: str, **fields: Any) -> None:
        record = {
            "at": time.time(),
            "event": event,
            **fields,
        }
        safe = self.redactor.redact(record)
        line = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with self.path.open("a", encoding="utf-8", newline="") as handle:
                handle.write(line + "\n")

    def info(self, event: str, **fields: Any) -> None:
        self.log(event, **fields)

    def error(self, event: str, **fields: Any) -> None:
        self.log(event, level="error", **fields)
