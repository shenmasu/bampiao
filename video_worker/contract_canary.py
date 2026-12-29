from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .egress import is_transport_error
from .hatch_client import (
    HatchBootstrapSchemaError,
    HatchClient,
    HatchError,
    HatchVmUnavailableError,
)
from .rule_engine import get_rule_engine


_CHECK_NAMES = (
    "auth_session",
    "ssr_bootstrap",
    "quota_contract",
    "rules_consistency",
)
_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_EMAIL_RE = re.compile(
    r"(?i)[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}"
)
_SECRET_PAIR_RE = re.compile(
    r"(?i)\b(cookie|token|password|passwd|secret|authorization|bearer)"
    r"(\s*[:=]\s*)[^\s,;]+"
)


def _safe_token(value: Any, *, limit: int = 160) -> str:
    cleaned = _SAFE_TOKEN_RE.sub(
        "_", _safe_text(value, limit=max(limit * 2, 300))
    ).strip("_.:-")
    return cleaned[:limit] or "unknown"


def _safe_text(value: Any, *, limit: int = 300) -> str:
    text = _EMAIL_RE.sub("[REDACTED]", str(value or ""))
    text = _SECRET_PAIR_RE.sub(r"\1\2[REDACTED]", text)
    return text[:limit]


def _transport_error(exc: BaseException) -> bool:
    if is_transport_error(exc) or isinstance(
        exc,
        (
            TimeoutError,
            ConnectionError,
            OSError,
            HatchVmUnavailableError,
        ),
    ):
        return True
    if isinstance(exc, HatchError) and exc.status in (502, 503, 504):
        return True
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        name = type(current).__name__.lower()
        text = f"{name}:{current}".lower()
        if any(
            marker in text
            for marker in (
                "proxy",
                "networkerror",
                "network error",
                "network is unreachable",
                "connection",
                "socket",
                "timed out",
                "timeout",
                "ssl",
                "tls",
                "name resolution",
            )
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _nonnegative_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and value >= 0


def _has_nonnegative_number(value: Any) -> bool:
    if _nonnegative_number(value):
        return True
    if isinstance(value, dict):
        return any(_has_nonnegative_number(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_nonnegative_number(item) for item in value)
    return False


def _bootstrap_complete(result: Any) -> bool:
    if result is None:
        return False
    if isinstance(result, dict):
        gateway = result.get("gateway_url") or result.get("gatewayUrl")
        vm_name = result.get("vm_name") or result.get("vmName")
        auth_token = (
            result.get("auth_token")
            or result.get("admission")
            or result.get("authToken")
        )
        return bool(gateway and vm_name and auth_token)
    gateway = getattr(result, "gateway_url", "")
    vm_name = getattr(result, "vm_name", "")
    auth_token = getattr(result, "admission", "") or getattr(
        result, "auth_token", ""
    )
    return bool(gateway and vm_name and auth_token)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = (
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")
    tmp = target.with_name(
        f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        tmp.write_bytes(raw)
        if os.name == "posix":
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, target)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _safe_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        token = _safe_token(item, limit=120)
        if token != "unknown" and token not in result:
            result.append(token)
        if len(result) >= 60:
            break
    return result


def _safe_check_entry(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    raw_results = value.get("results")
    results: dict[str, bool | None] = {}
    if isinstance(raw_results, dict):
        for name in _CHECK_NAMES:
            item = raw_results.get(name)
            results[name] = item if isinstance(item, bool) else None
    sample_raw = value.get("sample")
    sample = sample_raw if isinstance(sample_raw, int) and not isinstance(sample_raw, bool) else 0
    return {
        "sample": sample,
        "node": _safe_text(value.get("node"), limit=120),
        "country": _safe_token(value.get("country"), limit=16),
        "results": results,
        "ok": value.get("ok") is True,
        "failed_checks": _safe_string_list(value.get("failed_checks")),
        "error_sigs": _safe_string_list(value.get("error_sigs")),
    }


def read_contract_canary_summary(path: Path) -> dict[str, Any] | None:
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    ran_at = data.get("ran_at")
    if not _nonnegative_number(ran_at):
        ran_at = _safe_text(ran_at, limit=64) if ran_at is not None else 0
    ok = data.get("ok")
    if not isinstance(ok, bool):
        ok = None
    samples = data.get("samples_checked")
    if (
        isinstance(samples, bool)
        or not isinstance(samples, (int, float))
        or not math.isfinite(float(samples))
        or samples < 0
    ):
        samples = 0
    raw_checks = data.get("checks")
    checks = [
        entry
        for entry in (
            _safe_check_entry(item)
            for item in (raw_checks if isinstance(raw_checks, list) else [])
        )
        if entry is not None
    ][:10]
    return {
        "ran_at": ran_at,
        "ok": ok,
        "samples_checked": int(samples),
        "drift_triggered": data.get("drift_triggered") is True,
        "rules_version": _safe_text(data.get("rules_version"), limit=120),
        "failed_checks": _safe_string_list(data.get("failed_checks")),
        "error_sigs": _safe_string_list(data.get("error_sigs")),
        "checks": checks,
    }


class ContractCanary:
    def __init__(
        self,
        store: Any,
        accounts: Any,
        config: Any,
        egress_arbiter: Any,
        drift_guard: Any,
        *,
        logger: Any = None,
        client_factory: Callable[..., Any] | None = None,
        candidate_nodes_provider: Callable[[], list[str]] | None = None,
        max_samples: int = 2,
    ) -> None:
        self.store = store
        self.accounts = accounts
        self.config = config
        self.egress_arbiter = egress_arbiter
        self.drift_guard = drift_guard
        self.logger = logger or logging.getLogger(__name__)
        self.client_factory = client_factory or HatchClient
        self.candidate_nodes_provider = candidate_nodes_provider
        self.max_samples = max(0, int(max_samples))

    def _candidates(self) -> list[dict[str, Any]]:
        rows = [
            dict(row)
            for row in self.store.list_accounts()
            if str(row.get("auth_state") or "") == "valid"
            and str(row.get("account_ref") or "").strip()
        ]
        remaining = sorted(
            rows, key=lambda row: str(row.get("account_ref") or "")
        )
        ordered: list[dict[str, Any]] = []
        used_nodes: set[str] = set()
        used_countries: set[str] = set()
        while remaining:
            best_index = 0
            best_score: tuple[bool, bool] | None = None
            for index, row in enumerate(remaining):
                node = str(row.get("preferred_node") or "").strip()
                country = str(row.get("preferred_country") or "").strip().upper()
                score = (
                    bool(node and node in used_nodes),
                    bool(country and country in used_countries),
                )
                if best_score is None or score < best_score:
                    best_index = index
                    best_score = score
                    if score == (False, False):
                        break
            selected = remaining.pop(best_index)
            ordered.append(selected)
            node = str(selected.get("preferred_node") or "").strip()
            country = str(selected.get("preferred_country") or "").strip().upper()
            if node:
                used_nodes.add(node)
            if country:
                used_countries.add(country)
        return ordered

    def _candidate_nodes(self) -> list[str] | None:
        if self.candidate_nodes_provider is None:
            return None
        nodes = self.candidate_nodes_provider()
        if not nodes:
            return None
        return [str(node) for node in nodes if str(node).strip()]

    def _make_client(self, account: dict[str, Any], binding: Any) -> Any:
        return self.client_factory(
            account,
            self.config,
            logger=self.logger,
            binding=binding,
        )

    def _record_egress_failure(
        self,
        binding: Any,
        check_name: str,
        exc: BaseException,
    ) -> None:
        node = str(getattr(binding, "node_name", "") or "")
        if not node:
            return
        self.store.record_egress_result(
            "muse.ai",
            node,
            ok=False,
            error=f"contract_canary_{check_name}:{type(exc).__name__}",
        )

    def _record_drift(self, **kwargs: Any) -> dict[str, Any]:
        try:
            result = self.drift_guard.record_event(**kwargs)
            return result if isinstance(result, dict) else {}
        except Exception:
            return {}

    async def _check_sample(
        self,
        client: Any,
        *,
        account_ref: str,
        node_name: str,
        binding: Any,
    ) -> dict[str, Any]:
        results: dict[str, bool | None] = {
            "auth_session": None,
            "ssr_bootstrap": None,
            "quota_contract": None,
            "rules_consistency": None,
        }
        failed_checks: list[str] = []
        error_sigs: list[str] = []
        drift_triggered = False
        network_blocked = False

        try:
            auth = await client.auth_check()
            try:
                status = int(auth.get("status") or 200)
            except (AttributeError, TypeError, ValueError):
                status = 0
            auth_ok = (
                isinstance(auth, dict)
                and status not in (401, 403)
                and auth.get("ok") is not False
            )
            results["auth_session"] = auth_ok
            if not auth_ok:
                failed_checks.append("auth_session")
                error_sigs.append(_safe_token(f"auth_session_{status or 'invalid'}"))
        except Exception as exc:
            results["auth_session"] = False
            failed_checks.append("auth_session")
            if _transport_error(exc):
                network_blocked = True
                self._record_egress_failure(binding, "auth_session", exc)
                error_sigs.append(
                    _safe_token(f"auth_session_transport_{type(exc).__name__}")
                )
            else:
                error_sigs.append(
                    _safe_token(f"auth_session_{type(exc).__name__}")
                )

        if not network_blocked:
            try:
                bootstrap = await client.bootstrap_page()
                bootstrap_ok = _bootstrap_complete(bootstrap)
                results["ssr_bootstrap"] = bootstrap_ok
                if not bootstrap_ok:
                    failed_checks.append("ssr_bootstrap")
                    error_sigs.append("ssr_bootstrap_incomplete")
            except HatchBootstrapSchemaError as exc:
                results["ssr_bootstrap"] = False
                failed_checks.append("ssr_bootstrap")
                drift_triggered = True
                event = self._record_drift(
                    account_ref=account_ref,
                    node_name=node_name,
                    provider="muse",
                    target_domain="muse.ai",
                    semantic_code="ssr_field_missing",
                    response_shape=f"missing_{exc.missing_field.lower()}",
                    schema_keys=exc.candidate_keys,
                )
                error_sigs.append(
                    str(event.get("error_sig") or "ssr_field_missing")
                )
            except Exception as exc:
                results["ssr_bootstrap"] = False
                failed_checks.append("ssr_bootstrap")
                if _transport_error(exc):
                    network_blocked = True
                    self._record_egress_failure(binding, "ssr_bootstrap", exc)
                    error_sigs.append(
                        _safe_token(f"ssr_bootstrap_transport_{type(exc).__name__}")
                    )
                else:
                    error_sigs.append(
                        _safe_token(f"ssr_bootstrap_{type(exc).__name__}")
                    )

        if not network_blocked:
            try:
                quota = await client.read_quota()
                quota_ok = isinstance(quota, dict) and _has_nonnegative_number(quota)
                results["quota_contract"] = quota_ok
                if not quota_ok:
                    failed_checks.append("quota_contract")
                    keys = sorted(str(key) for key in quota) if isinstance(quota, dict) else []
                    drift_triggered = True
                    event = self._record_drift(
                        account_ref=account_ref,
                        node_name=node_name,
                        provider="muse",
                        target_domain="muse.ai",
                        semantic_code="quota_schema_drift",
                        response_shape="quota_keys_changed",
                        schema_keys=keys,
                    )
                    error_sigs.append(
                        str(event.get("error_sig") or "quota_schema_drift")
                    )
            except Exception as exc:
                results["quota_contract"] = False
                failed_checks.append("quota_contract")
                if _transport_error(exc):
                    network_blocked = True
                    self._record_egress_failure(binding, "quota_contract", exc)
                    error_sigs.append(
                        _safe_token(f"quota_contract_transport_{type(exc).__name__}")
                    )
                else:
                    error_sigs.append(
                        _safe_token(f"quota_contract_{type(exc).__name__}")
                    )

        try:
            rules_meta = get_rule_engine().active_rules_meta()
            rules_ok = str(rules_meta.get("last_reload_error") or "") == ""
            results["rules_consistency"] = rules_ok
            if not rules_ok:
                failed_checks.append("rules_consistency")
                error_sigs.append("rules_reload_error")
        except Exception as exc:
            results["rules_consistency"] = False
            failed_checks.append("rules_consistency")
            error_sigs.append(
                _safe_token(f"rules_consistency_{type(exc).__name__}")
            )

        return {
            "results": results,
            "ok": all(results[name] is True for name in _CHECK_NAMES),
            "failed_checks": failed_checks,
            "error_sigs": list(dict.fromkeys(error_sigs)),
            "drift_triggered": drift_triggered,
        }

    async def _run_sample(
        self,
        account_ref: str,
        candidate_nodes: list[str] | None,
    ) -> tuple[dict[str, Any] | None, Any]:
        ttl_seconds = max(1.0, float(self.config.lease_seconds))
        acquired = self.store.acquire_account_lease(
            consumer="probe",
            forced_ref=account_ref,
            ttl_seconds=ttl_seconds,
            allow_resume_full=True,
            allow_same_consumer_concurrency=1,
        )
        if acquired is None:
            return None, None
        gov_row, lease_id, fencing_token, _tier = acquired
        binding: Any = None
        client: Any = None
        try:
            binding = await self.egress_arbiter.acquire_binding(
                gov_row,
                lease_id=lease_id,
                consumer="probe",
                fencing_token=fencing_token,
                expires_at=time.time() + ttl_seconds,
                candidate_nodes=candidate_nodes,
            )
            account = self.accounts.by_ref(account_ref)
            if account is None:
                return None, binding
            client = self._make_client(account, binding)
            check = await self._check_sample(
                client,
                account_ref=account_ref,
                node_name=str(getattr(binding, "node_name", "") or ""),
                binding=binding,
            )
            if check["ok"] and str(getattr(binding, "node_name", "") or ""):
                if self.drift_guard.is_frozen():
                    state = self.drift_guard.state()
                    freeze_epoch = int(state.get("freeze_epoch") or 0)
                    if freeze_epoch > 0:
                        self.drift_guard.record_canary_success(
                            binding.node_name,
                            freeze_epoch,
                        )
            return check, binding
        finally:
            try:
                if client is not None:
                    try:
                        await client.close()
                    except Exception:
                        pass
            finally:
                try:
                    if binding is not None:
                        try:
                            await self.egress_arbiter.release_binding(binding)
                        except Exception:
                            pass
                finally:
                    self.store.release_lease(lease_id, fencing_token)

    async def run_once(self) -> dict[str, Any]:
        candidate_nodes = self._candidate_nodes()
        checks: list[dict[str, Any]] = []
        failed_checks: list[str] = []
        error_sigs: list[str] = []
        drift_triggered = False
        samples_checked = 0

        for row in self._candidates():
            if samples_checked >= self.max_samples:
                break
            account_ref = str(row.get("account_ref") or "")
            binding: Any = None
            try:
                check, binding = await self._run_sample(
                    account_ref, candidate_nodes
                )
            except Exception as exc:
                error_sigs.append(
                    _safe_token(f"canary_{type(exc).__name__}")
                )
                continue
            if check is None:
                continue
            samples_checked += 1
            drift_triggered = drift_triggered or bool(
                check.get("drift_triggered")
            )
            failed_checks.extend(check["failed_checks"])
            error_sigs.extend(check["error_sigs"])
            checks.append(
                {
                    "sample": samples_checked,
                    "node": _safe_text(getattr(binding, "node_name", ""), limit=120),
                    "country": _safe_token(getattr(binding, "country", ""), limit=16),
                    "results": check["results"],
                    "ok": bool(check["ok"]),
                    "failed_checks": list(check["failed_checks"]),
                    "error_sigs": [
                        _safe_token(item) for item in check["error_sigs"]
                    ],
                }
            )

        rules_meta = get_rule_engine().active_rules_meta()
        failed_checks = list(dict.fromkeys(failed_checks))
        error_sigs = list(dict.fromkeys(_safe_token(item) for item in error_sigs))
        ok: bool | None
        if samples_checked == 0:
            ok = None
        else:
            ok = not failed_checks and not drift_triggered and all(
                entry["ok"] for entry in checks
            )
        summary = {
            "ran_at": int(time.time()),
            "ok": ok,
            "samples_checked": samples_checked,
            "drift_triggered": drift_triggered,
            "rules_version": _safe_text(rules_meta.get("version"), limit=120),
            "failed_checks": failed_checks,
            "error_sigs": error_sigs,
            "checks": checks,
        }
        _atomic_write_json(self.config.contract_canary_path, summary)
        return summary
