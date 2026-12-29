from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from .governance_store import GovernanceStore
from .logging_utils import Redactor


EXCLUDED_SEMANTIC_CODES = frozenset(
    {
        "egress_transport",
        "timeout",
        "rate_limited",
        "rate_limited_hourly",
        "rate_limited_7d",
        "vm_unavailable",
        "network",
        "tls_error",
    }
)

_SEGMENT_LIMIT = 64
_URL_RE = re.compile(r"[a-z][a-z0-9+.-]*://\S+")
_SENSITIVE_HEADER_NAMES = frozenset(
    {
        "cookie",
        "set-cookie",
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "api-key",
        "x-auth-token",
        "x-csrf-token",
    }
)
_SENSITIVE_HEADER_MARKERS = (
    "cookie",
    "authorization",
    "token",
    "secret",
    "api-key",
    "apikey",
    "session",
)
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_SECRET_PAIR_RE = re.compile(
    r"(?i)\b(hatch_sess|__Host-hatch_one_tap|access_token|refresh_token|token|"
    r"secret|password|authorization|cookie|set-cookie)\b\s*([:=])\s*([^\s,;\"']+)"
)


def _normalize_segment(value: Any, limit: int = _SEGMENT_LIMIT) -> str:
    text = str(value or "").strip().lower()
    text = _URL_RE.sub("url", text)
    text = re.sub(r"[^a-z0-9_.-]+", "_", text)
    text = text.strip("_.-")
    return text[:limit]


def normalize_error_sig(
    provider: str,
    target_domain: str,
    semantic_code: str,
    response_shape: str,
) -> str:
    return ":".join(
        (
            _normalize_segment(provider),
            _normalize_segment(target_domain),
            _normalize_segment(semantic_code),
            _normalize_segment(response_shape),
        )
    )


def _is_sensitive_header(name: str) -> bool:
    low = str(name or "").strip().lower()
    if not low:
        return True
    if low in _SENSITIVE_HEADER_NAMES:
        return True
    return any(marker in low for marker in _SENSITIVE_HEADER_MARKERS)


def _scrub_secret_text(text: str) -> str:
    result = _BEARER_RE.sub(lambda match: f"{match.group(1)} [REDACTED]", text)
    return _SECRET_PAIR_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]", result
    )


class FleetDriftGuard:
    def __init__(
        self,
        store: GovernanceStore,
        *,
        evidence_dir: Path,
        pool_key: str = "muse",
        window_seconds: float = 600.0,
        min_accounts: int = 3,
        min_nodes: int = 2,
        quiet_seconds: float = 600.0,
        redactor: Redactor | None = None,
    ) -> None:
        self.store = store
        self.evidence_dir = Path(evidence_dir)
        self.pool_key = str(pool_key or "muse")
        self.window_seconds = float(window_seconds)
        self.min_accounts = max(1, int(min_accounts))
        self.min_nodes = max(1, int(min_nodes))
        self.quiet_seconds = float(quiet_seconds)
        self.redactor = redactor or Redactor()

    def _register_header_secrets(self, headers: dict[str, Any] | None) -> None:
        for name, value in (headers or {}).items():
            header = str(name or "").strip()
            if not _is_sensitive_header(header):
                continue
            low = header.lower()
            values = value if isinstance(value, (list, tuple)) else [value]
            for item in values:
                text = str(item)
                if low in ("cookie", "set-cookie"):
                    for part in text.split(";"):
                        piece = part.strip()
                        if "=" in piece:
                            cname, cval = piece.split("=", 1)
                            self.redactor.add_cookie(cname.strip(), cval.strip())
                else:
                    self.redactor.add_cookie(header, text)
                    if " " in text:
                        self.redactor.add_cookie(
                            header, text.split(" ", 1)[1].strip()
                        )

    def _sanitize_headers(
        self, headers: dict[str, Any] | None
    ) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for name, value in (headers or {}).items():
            header = str(name or "").strip()
            if _is_sensitive_header(header):
                continue
            if isinstance(value, (list, tuple)):
                text = "; ".join(str(item) for item in value)
            else:
                text = str(value)
            text = _scrub_secret_text(text)
            text = self.redactor.scrub_text(text)
            cleaned[header] = text[:512]
        return cleaned

    def _sanitize_body(self, body_snippet: str) -> str:
        text = str(body_snippet or "")[:4000]
        text = _scrub_secret_text(text)
        return self.redactor.scrub_text(text)

    def _sanitize_schema_keys(self, schema_keys: list[str] | None) -> list[str]:
        keys: list[str] = []
        for item in (schema_keys or [])[:100]:
            text = self.redactor.scrub_text(str(item or ""))
            text = _scrub_secret_text(text)
            keys.append(text[:128])
        return keys

    def _write_evidence(
        self,
        *,
        now: float,
        freeze_epoch: int,
        error_sig: str,
        provider: str,
        target_domain: str,
        semantic_code: str,
        response_shape: str,
        http_status: int,
        distinct_accounts: int,
        distinct_nodes: int,
        headers: dict[str, str],
        body_snippet: str,
        schema_keys: list[str],
        account_ref: str,
        node_name: str,
    ) -> Path:
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        recent = self.store.recent_drift_events(
            error_sig,
            since=now - self.window_seconds,
            until=now,
            limit=100,
        )
        payload: dict[str, Any] = {
            "created_at": now,
            "pool_key": self.pool_key,
            "freeze_epoch": int(freeze_epoch),
            "error_sig": error_sig,
            "provider": provider,
            "target_domain": target_domain,
            "semantic_code": semantic_code,
            "response_shape": response_shape,
            "http_status": int(http_status),
            "window_seconds": self.window_seconds,
            "min_accounts": self.min_accounts,
            "min_nodes": self.min_nodes,
            "distinct_accounts": int(distinct_accounts),
            "distinct_nodes": int(distinct_nodes),
            "trigger_account_ref": account_ref,
            "trigger_node_name": node_name,
            "headers": headers,
            "body_snippet": body_snippet,
            "schema_keys": schema_keys,
            "recent_events": recent,
        }
        safe_payload = self.redactor.redact(payload)
        safe_text = json.dumps(
            safe_payload, ensure_ascii=False, indent=2, sort_keys=True
        )
        safe_sig = re.sub(r"[^a-z0-9_.-]+", "_", error_sig)[:100] or "drift"
        path = self.evidence_dir / f"{int(now)}-{safe_sig}.json"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(safe_text, encoding="utf-8")
        os.replace(tmp, path)
        return path

    def record_event(
        self,
        *,
        account_ref: str,
        node_name: str,
        provider: str = "muse",
        target_domain: str = "muse.ai",
        semantic_code: str,
        response_shape: str = "",
        http_status: int = 0,
        headers: dict[str, Any] | None = None,
        body_snippet: str = "",
        schema_keys: list[str] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        semantic = str(semantic_code or "").strip().lower()
        if semantic in EXCLUDED_SEMANTIC_CODES:
            state = self.state()
            return {
                "ignored": True,
                "error_sig": "",
                "triggered": False,
                "frozen": bool(state.get("frozen")),
                "freeze_epoch": int(state.get("freeze_epoch") or 0),
                "distinct_accounts": 0,
                "distinct_nodes": 0,
                "evidence_path": "",
            }
        ts = time.time() if now is None else float(now)
        error_sig = normalize_error_sig(
            provider, target_domain, semantic, response_shape
        )
        self._register_header_secrets(headers)
        clean_headers = self._sanitize_headers(headers)
        clean_body = self._sanitize_body(body_snippet)
        clean_keys = self._sanitize_schema_keys(schema_keys)
        detail: dict[str, Any] = {
            "provider": str(provider or ""),
            "target_domain": str(target_domain or ""),
            "semantic_code": semantic,
            "response_shape": str(response_shape or ""),
            "headers": clean_headers,
            "body_snippet": clean_body,
            "schema_keys": clean_keys,
        }
        detail = self.redactor.redact(detail)
        result = self.store.append_drift_event(
            pool_key=self.pool_key,
            account_ref=str(account_ref or ""),
            node_name=str(node_name or ""),
            error_sig=error_sig,
            http_status=int(http_status or 0),
            detail=detail,
            window_seconds=self.window_seconds,
            min_accounts=self.min_accounts,
            min_nodes=self.min_nodes,
            now=ts,
        )
        evidence_path = ""
        if result["triggered"]:
            epoch = int(result["freeze_epoch"])
            path = self._write_evidence(
                now=ts,
                freeze_epoch=epoch,
                error_sig=error_sig,
                provider=str(provider or ""),
                target_domain=str(target_domain or ""),
                semantic_code=semantic,
                response_shape=str(response_shape or ""),
                http_status=int(http_status or 0),
                distinct_accounts=int(result["distinct_accounts"]),
                distinct_nodes=int(result["distinct_nodes"]),
                headers=clean_headers,
                body_snippet=clean_body,
                schema_keys=clean_keys,
                account_ref=str(account_ref or ""),
                node_name=str(node_name or ""),
            )
            evidence_path = str(path)
            self.store.set_pool_evidence_path(
                self.pool_key, epoch, evidence_path, now=ts
            )
        return {
            "ignored": False,
            "error_sig": error_sig,
            "triggered": bool(result["triggered"]),
            "frozen": bool(result["frozen"]),
            "freeze_epoch": int(result["freeze_epoch"]),
            "distinct_accounts": int(result["distinct_accounts"]),
            "distinct_nodes": int(result["distinct_nodes"]),
            "evidence_path": evidence_path,
        }

    def record_canary_success(
        self,
        node_name: str,
        freeze_epoch: int,
        now: float | None = None,
    ) -> dict[str, Any]:
        result = self.store.record_canary_success(
            self.pool_key,
            node_name,
            int(freeze_epoch),
            quiet_seconds=self.quiet_seconds,
            now=now,
        )
        state = self.state()
        state["accepted"] = bool(result.get("accepted"))
        state["unfrozen"] = bool(result.get("unfrozen"))
        return state

    def unfreeze_manual(
        self,
        *,
        expected_epoch: int | None = None,
        force: bool = False,
        reason: str = "",
        now: float | None = None,
    ) -> bool:
        return self.store.unfreeze_pool_manual(
            self.pool_key,
            expected_epoch=expected_epoch,
            force=force,
            reason=reason,
            now=now,
        )

    def is_frozen(self) -> bool:
        state = self.store.get_pool_guard_state(self.pool_key)
        return str(state.get("mode") or "normal") == "frozen_drift"

    def state(self) -> dict[str, Any]:
        row = self.store.get_pool_guard_state(self.pool_key)
        try:
            parsed = json.loads(str(row.get("canary_ok_nodes_json") or "[]"))
        except (TypeError, ValueError):
            parsed = []
        nodes = (
            [str(item) for item in parsed if str(item).strip()]
            if isinstance(parsed, list)
            else []
        )
        result = dict(row)
        result["canary_ok_nodes"] = nodes
        result["frozen"] = str(row.get("mode") or "normal") == "frozen_drift"
        return result
