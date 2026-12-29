from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)
DEFAULT_RULES_PATH = Path(__file__).resolve().parent / "rules" / "muse_rules.json"

REQUIRED_PATTERNS = (
    "quota",
    "actual_quota",
    "hourly_quota",
    "policy",
    "region",
    "busy",
    "question",
    "unknown",
    "challenge_text",
)
REQUIRED_SSR_FIELDS = (
    "gateway_url",
    "vm_name",
    "auth_token",
    "notary_token",
    "viewer_locale",
)
REQUIRED_NUMERIC_CONSTANTS = (
    "week_seconds",
    "hourly_quota_s",
    "vm_unavailable_s",
    "egress_bad_node_s",
    "keepalive_ahead_s",
    "keepalive_idle_s",
    "drift_window_s",
    "drift_quiet_s",
    "drift_min_accounts",
    "drift_min_nodes",
    "relogin_max_attempts_24h",
)
_WILDCARD_PATTERNS = frozenset(
    (".*", "^.*$", ".+", "^$", "(?s).*", r"[\s\S]*")
)


class RuleSchemaError(ValueError):
    """Raised when a declarative Muse rules payload fails schema checks."""


@dataclass(frozen=True)
class MuseRules:
    patterns: dict[str, re.Pattern[str]]
    ssr_fields: dict[str, list[str]]
    constants: dict[str, Any]
    version: str = ""


def _require_mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuleSchemaError(f"{field} must be an object")
    return value


def _validate_rules(payload: Any) -> MuseRules:
    data = _require_mapping(payload, "rules")
    schema_version = data.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != 1:
        raise RuleSchemaError("schema_version must be 1")

    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, (str, int)):
        raise RuleSchemaError("version must be a non-empty string or integer")
    if isinstance(version, str) and not version.strip():
        raise RuleSchemaError("version must not be empty")

    raw_patterns = _require_mapping(data.get("patterns"), "patterns")
    patterns: dict[str, re.Pattern[str]] = {}
    for name, raw_pattern in raw_patterns.items():
        if not isinstance(name, str) or not name.strip():
            raise RuleSchemaError("patterns keys must be non-empty strings")
        if not isinstance(raw_pattern, str) or not raw_pattern:
            raise RuleSchemaError(f"patterns.{name} must be a non-empty regex")
        try:
            patterns[name] = re.compile(raw_pattern)
        except re.error as exc:
            raise RuleSchemaError(f"patterns.{name} invalid regex: {exc}") from exc
    missing_patterns = [name for name in REQUIRED_PATTERNS if name not in patterns]
    if missing_patterns:
        raise RuleSchemaError(f"patterns missing required keys: {', '.join(missing_patterns)}")

    raw_ssr_fields = _require_mapping(data.get("ssr_fields"), "ssr_fields")
    ssr_fields: dict[str, list[str]] = {}
    for name, aliases in raw_ssr_fields.items():
        if not isinstance(name, str) or not name.strip():
            raise RuleSchemaError("ssr_fields keys must be non-empty strings")
        if not isinstance(aliases, list) or not aliases:
            raise RuleSchemaError(f"ssr_fields.{name} must be a non-empty string list")
        if any(not isinstance(alias, str) or not alias.strip() for alias in aliases):
            raise RuleSchemaError(f"ssr_fields.{name} must contain only non-empty strings")
        ssr_fields[name] = list(aliases)
    missing_ssr_fields = [name for name in REQUIRED_SSR_FIELDS if name not in ssr_fields]
    if missing_ssr_fields:
        raise RuleSchemaError(
            f"ssr_fields missing required keys: {', '.join(missing_ssr_fields)}"
        )

    raw_constants = _require_mapping(data.get("constants"), "constants")
    constants: dict[str, Any] = {}
    for name, value in raw_constants.items():
        if not isinstance(name, str) or not name.strip():
            raise RuleSchemaError("constants keys must be non-empty strings")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if not math.isfinite(float(value)) or value <= 0:
                raise RuleSchemaError(f"constants.{name} must be positive")
        constants[name] = list(value) if isinstance(value, list) else value
    missing_constants = [
        name for name in REQUIRED_NUMERIC_CONSTANTS if name not in constants
    ]
    if missing_constants:
        raise RuleSchemaError(
            f"constants missing required keys: {', '.join(missing_constants)}"
        )
    for name in REQUIRED_NUMERIC_CONSTANTS:
        value = constants[name]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(float(value))
            or value <= 0
        ):
            raise RuleSchemaError(f"constants.{name} must be positive")

    allowed_countries = constants.get("allowed_countries")
    if (
        not isinstance(allowed_countries, list)
        or not allowed_countries
        or any(not isinstance(item, str) or not item.strip() for item in allowed_countries)
    ):
        raise RuleSchemaError("constants.allowed_countries must be a non-empty string list")

    return MuseRules(
        patterns=patterns,
        ssr_fields=ssr_fields,
        constants=constants,
        version=str(version).strip(),
    )


def validate_rules_payload(payload: Any) -> MuseRules:
    rules = _validate_rules(payload)
    for name, pattern in rules.patterns.items():
        if pattern.pattern.strip() in _WILDCARD_PATTERNS or pattern.search("") is not None:
            raise RuleSchemaError(f"patterns.{name} must not match empty string or be a pure wildcard")
    return rules


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        tmp.write_bytes(data)
        if mode is not None and os.name == "posix":
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _default_backup_path(target_path: Path) -> Path:
    return target_path.with_suffix(".prev.json")


def atomic_install_rules(
    payload: dict[str, Any],
    target_path: Path,
    *,
    backup_path: Path | None = None,
) -> MuseRules:
    target = Path(target_path)
    backup = Path(backup_path) if backup_path is not None else _default_backup_path(target)
    rules = validate_rules_payload(payload)
    encoded = (
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    if target.exists():
        _atomic_write_bytes(backup, target.read_bytes())
    _atomic_write_bytes(target, encoded, mode=0o644)
    return rules


def rollback_rules(
    target_path: Path,
    *,
    backup_path: Path | None = None,
) -> MuseRules:
    target = Path(target_path)
    backup = Path(backup_path) if backup_path is not None else _default_backup_path(target)
    try:
        raw = backup.read_bytes()
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuleSchemaError(
            f"unable to read or parse rules backup: {type(exc).__name__}"
        ) from exc
    rules = validate_rules_payload(payload)
    _atomic_write_bytes(target, raw)
    return rules


class RuleEngine:
    def __init__(
        self,
        rules_path: Path = DEFAULT_RULES_PATH,
        *,
        fallback_path: Path | None = None,
    ) -> None:
        self.rules_path = Path(rules_path)
        self.fallback_path = Path(fallback_path) if fallback_path is not None else None
        self._fallback_distinct = bool(
            self.fallback_path is not None
            and self.fallback_path.resolve() != self.rules_path.resolve()
        )
        self._lock = threading.RLock()
        self._observed_sig: tuple[int, int] | None = None
        self._last_reload_error = ""
        self._source = ""
        self._loaded_path = self.rules_path
        self._loaded_at = 0.0

        if self.rules_path.is_file():
            initial_sig = self._signature(self.rules_path)
            try:
                self._rules = self._load(self.rules_path)
                self._source = "override"
                self._loaded_path = self.rules_path
                self._loaded_at = time.time()
                self._observed_sig = initial_sig
                return
            except RuleSchemaError as exc:
                if not self._fallback_distinct:
                    raise
                self._observed_sig = initial_sig
                self._last_reload_error = self._error_summary(exc)
                logger.warning(
                    "规则覆盖加载被拒绝，回退到内置规则: %s",
                    self._last_reload_error,
                )

        fallback = self.fallback_path if self._fallback_distinct else None
        if fallback is None:
            if not self.rules_path.is_file():
                raise RuleSchemaError("无法读取规则文件: 文件不存在")
            fallback = self.rules_path
        self._rules = self._load(fallback)
        self._source = "bundled"
        self._loaded_path = fallback
        self._loaded_at = time.time()

    @staticmethod
    def _signature(path: Path) -> tuple[int, int]:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)

    @staticmethod
    def _error_summary(exc: BaseException) -> str:
        return f"{type(exc).__name__}: {exc}"[:300]

    def _load(self, path: Path | None = None) -> MuseRules:
        source = Path(path) if path is not None else self.rules_path
        try:
            payload = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuleSchemaError(
                f"无法读取或解析规则: {type(exc).__name__}: {exc}"
            ) from exc
        return validate_rules_payload(payload)

    def _load_fallback(self) -> bool:
        fallback = self.fallback_path
        if fallback is None or not self._fallback_distinct:
            return False
        try:
            loaded = self._load(fallback)
        except RuleSchemaError as exc:
            self._last_reload_error = self._error_summary(exc)
            logger.warning(
                "内置规则回退失败，保留上一健康版本: %s",
                self._last_reload_error,
            )
            return False
        self._rules = loaded
        self._source = "bundled"
        self._loaded_path = fallback
        self._loaded_at = time.time()
        self._observed_sig = None
        self._last_reload_error = ""
        return True

    def current(self) -> MuseRules:
        try:
            sig = self._signature(self.rules_path)
        except OSError as exc:
            with self._lock:
                if self._source != "bundled" and self._load_fallback():
                    logger.warning(
                        "规则覆盖已移除，回退到内置规则: %s",
                        type(exc).__name__,
                    )
                elif self._source == "bundled":
                    if self._observed_sig is not None:
                        logger.warning(
                            "规则覆盖已移除，继续使用内置规则: %s",
                            type(exc).__name__,
                        )
                    self._observed_sig = None
                    self._last_reload_error = ""
                elif self._source != "bundled":
                    self._last_reload_error = self._error_summary(exc)
                    if self._observed_sig is not None:
                        logger.warning(
                            "规则文件不可读，保留上一健康版本: %s",
                            self._last_reload_error,
                        )
                    self._observed_sig = None
                return self._rules

        with self._lock:
            if sig == self._observed_sig:
                return self._rules
            try:
                loaded = self._load()
            except RuleSchemaError as exc:
                self._observed_sig = sig
                self._last_reload_error = self._error_summary(exc)
                logger.warning(
                    "规则热重载被拒绝，保留上一健康版本: %s",
                    self._last_reload_error,
                )
                return self._rules
            self._rules = loaded
            self._source = "override"
            self._loaded_path = self.rules_path
            self._loaded_at = time.time()
            self._observed_sig = sig
            self._last_reload_error = ""
            return loaded

    def active_rules_meta(self) -> dict[str, Any]:
        self.current()
        with self._lock:
            return {
                "source": self._source,
                "path": str(self._loaded_path),
                "version": self._rules.version,
                "schema_version": 1,
                "loaded_at": self._loaded_at,
                "last_reload_error": self._last_reload_error,
            }


_ENGINE_LOCK = threading.Lock()
_ENGINE: RuleEngine | None = None


def get_rule_engine() -> RuleEngine:
    global _ENGINE
    engine = _ENGINE
    if engine is None:
        with _ENGINE_LOCK:
            if _ENGINE is None:
                _ENGINE = RuleEngine()
            engine = _ENGINE
    return engine


def configure_rule_engine(
    rules_path: Path | None = None,
    *,
    fallback_path: Path = DEFAULT_RULES_PATH,
) -> RuleEngine:
    global _ENGINE
    fallback = Path(fallback_path)
    selected = rules_path
    if selected is None:
        env_path = os.environ.get("BAMPIAO_RULES_PATH", "").strip()
        selected = Path(env_path) if env_path else fallback
    target = Path(selected)
    engine = RuleEngine(
        target,
        fallback_path=fallback if target.resolve() != fallback.resolve() else None,
    )
    with _ENGINE_LOCK:
        _ENGINE = engine
    return engine
