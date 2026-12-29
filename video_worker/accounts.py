from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from typing import Any

from .config import WorkerConfig
from .governance_store import GovernanceStore
from .vault import Vault

_EXTRA_METER = re.compile("额外|extra", re.I)
WEEK_SECONDS = 120


def _current_week_seconds() -> int:
    try:
        from .rule_engine import get_rule_engine

        value = int(get_rule_engine().current().constants["week_seconds"])
        return value if value > 0 else WEEK_SECONDS
    except Exception:
        return WEEK_SECONDS


def projected_slot(account: dict[str, Any], pin_count: int = 12) -> int:
    count = max(1, int(pin_count))
    raw_slot = account.get("slot")
    if (
        isinstance(raw_slot, int)
        and not isinstance(raw_slot, bool)
        and 0 <= raw_slot < count
    ):
        return raw_slot
    ref = str(account.get("account_ref") or "")
    digest = hashlib.sha256(ref.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % count


def quota_summary(week_quota: Any) -> tuple[float | None, str]:
    """号库存的是读额度原样（额度条列表）。按契约上报：week_quota 是周额度已用百分比，extra_quota 是额外额度一句话。

    原先把整个读数对象塞进 week_quota，云端按数字收，管理台一直是空的。
    """
    if isinstance(week_quota, bool):
        return None, ""
    if isinstance(week_quota, (int, float)):
        return float(week_quota), ""
    meters = week_quota.get("meters") if isinstance(week_quota, dict) else None
    weekly: float | None = None
    extra = ""
    for meter in meters or []:
        if not isinstance(meter, dict):
            continue
        name = str(meter.get("name") or "")
        if _EXTRA_METER.search(name):
            if not extra:
                texts = [str(t) for t in meter.get("texts") or [] if str(t) and str(t) != name]
                used_text = next((t for t in texts if t.startswith("已使用")), "")
                extra = (used_text or f"已使用 {meter.get('used')}%")[:80]
            continue
        if weekly is None:
            try:
                weekly = float(meter.get("used"))
            except (TypeError, ValueError):
                weekly = None
    return weekly, extra


def is_pinned_node(node: Any) -> bool:
    """egress_node 是具体节点名（不是 auto、PIN-n 这类还没钉上的写法）。"""
    text = str(node or "")
    return bool(text) and text != "auto" and not text.startswith("PIN-")


@dataclass
class AccountSlot:
    account: dict[str, Any]
    inflight: int = 0

    @property
    def account_ref(self) -> str:
        return str(self.account.get("account_ref") or "")

    @property
    def slot(self) -> int:
        return int(self.account.get("slot") or 0)

    @property
    def status(self) -> str:
        return str(self.account.get("status") or "ready")


class AccountManager:
    """号库读取、收件箱导入、选号与并发计数。"""

    def __init__(
        self,
        config: WorkerConfig,
        vault: Vault,
        logger: Any = None,
        *,
        governance: GovernanceStore | None = None,
    ) -> None:
        self.config = config
        self.vault = vault
        self.logger = logger
        self.governance = governance
        self._inflight: dict[str, int] = {}
        self._inflight_leases: dict[str, list[dict[str, Any]]] = {}
        self.revision: int = 0
        self._last_vault_signature: tuple[int, int] | None = None
        self._last_used: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}
        self._accounts_cache: tuple[float, tuple[int, int] | None, list[dict[str, Any]]] | None = None
        if self.vault.path.exists():
            with self.vault._lock:
                initial = self.vault.load()
                self._store_cache(list(initial.get("accounts", [])))
                self.revision = max(1, self.revision)

    def _vault_signature(self) -> tuple[int, int] | None:
        try:
            stat = self.vault.path.stat()
        except OSError:
            return None
        return (int(stat.st_mtime_ns), int(stat.st_size))

    def _store_cache(self, items: list[dict[str, Any]]) -> None:
        signature = self._vault_signature()
        if signature != self._last_vault_signature and self._accounts_cache is not None:
            self.revision += 1
        self._last_vault_signature = signature
        self._accounts_cache = (
            time.monotonic(),
            signature,
            [dict(item) for item in items],
        )

    def cooldown(self, account_ref: str, seconds: float = 300.0) -> None:
        self._cooldown_until[str(account_ref)] = time.monotonic() + max(
            0.0, float(seconds)
        )

    def is_cooling(self, account_ref: str) -> bool:
        ref = str(account_ref)
        until = self._cooldown_until.get(ref, 0.0)
        if until <= time.monotonic():
            self._cooldown_until.pop(ref, None)
            return False
        return True

    def import_inbox(self) -> list[dict[str, Any]]:
        with self.vault._lock:
            imported = self.vault.import_inbox(self.config.inbox_dir)
            if imported:
                if self.logger:
                    self.logger.info(
                        "inbox_imported",
                        count=len(imported),
                        accounts=[a.get("account_ref") for a in imported],
                    )
            self._accounts_cache = None
            if imported:
                self.revision += 1
            if self.governance is not None:
                self.governance.sync_accounts(self.accounts())
            return imported

    def cleanup_inbox(self) -> int:
        return self.vault.cleanup_inbox(
            self.config.inbox_dir,
            now=int(time.time()),
            stale_seconds=self.config.inbox_stale_seconds,
        )

    def accounts(self) -> list[dict[str, Any]]:
        with self.vault._lock:
            signature = self._vault_signature()
            if signature is None:
                return []
            cached = self._accounts_cache
            if (
                cached is not None
                and cached[1] == signature
                and time.monotonic() - cached[0] <= 1.5
            ):
                return [dict(item) for item in cached[2]]
            data = self.vault.load()
            items = list(data.get("accounts", []))
            self._store_cache(items)
            return [dict(item) for item in items]

    def by_ref(self, account_ref: str) -> dict[str, Any] | None:
        for account in self.accounts():
            if account.get("account_ref") == account_ref:
                return account
        return None

    def inflight_count(self, account_ref: str) -> int:
        return self._inflight.get(account_ref, 0)

    def inflight_leases(self, account_ref: str) -> list[dict[str, Any]]:
        return [dict(item) for item in self._inflight_leases.get(account_ref, [])]

    def reserve(self, account_ref: str) -> bool:
        if self._inflight.get(account_ref, 0) >= self.config.max_per_account:
            return False
        now = time.time()
        token = "acct_%s_%d" % (account_ref, int(now * 1000) % 1000000)
        self._inflight[account_ref] = self._inflight.get(account_ref, 0) + 1
        self._inflight_leases.setdefault(account_ref, []).append(
            {"token": token, "since": now, "inflight": self._inflight[account_ref]}
        )
        return True

    def release(self, account_ref: str, *, token: str | None = None) -> bool:
        leases = self._inflight_leases.get(account_ref) or []
        if leases:
            if token:
                for idx, item in enumerate(leases):
                    if item.get("token") == token:
                        leases.pop(idx)
                        break
                else:
                    return False
            else:
                leases.pop(0)
            if not leases:
                self._inflight_leases.pop(account_ref, None)
        current = self._inflight.get(account_ref, 0)
        if current <= 0:
            return False
        self._inflight[account_ref] = max(0, current - 1)
        self._last_used[account_ref] = int(time.time())
        return True

    def total_inflight(self) -> int:
        return sum(self._inflight.values())

    def available_for(
        self,
        account: dict[str, Any],
        *,
        resume: bool = False,
        now: int | None = None,
    ) -> bool:
        ref = str(account.get("account_ref") or "")
        if self.is_cooling(ref):
            return False
        status = str(account.get("status") or "ready")
        if resume:
            if status not in ("ready", "full"):
                return False
        else:
            if status == "full":
                full_until = int(account.get("full_until") or 0)
                if full_until > int(now if now is not None else time.time()):
                    return False
            elif status != "ready":
                return False
        inflight = self._inflight.get(ref, 0)
        if inflight >= self.config.max_per_account:
            return False
        if resume:
            return True
        remaining = self.remaining(account, now=now)
        if remaining <= inflight:
            return False
        capacity = self.config.max_per_account
        if remaining <= capacity:
            capacity = min(capacity, 1)
        return inflight < capacity

    def account_free(self, account: dict[str, Any], now: int | None = None) -> int:
        if not self.available_for(account, now=now):
            return 0
        ref = str(account.get("account_ref"))
        remaining = self.remaining(account, now=now)
        capacity = self.config.max_per_account
        if remaining <= capacity:
            capacity = min(capacity, 1)
        return max(0, capacity - self._inflight.get(ref, 0))

    def resume_free(self, account: dict[str, Any], now: int | None = None) -> int:
        """取回/续跑可用并发数：号满额或 7 日额度为 0 时仍允许取回已提交成片。"""
        if not self.available_for(account, resume=True, now=now):
            return 0
        ref = str(account.get("account_ref") or "")
        return max(0, self.config.max_per_account - self._inflight.get(ref, 0))

    def free_slots(self, allowed_refs: set[str] | None = None) -> int:
        accounts = self.accounts()
        free = 0
        for account in accounts:
            ref = str(account.get("account_ref"))
            if allowed_refs is not None and ref not in allowed_refs:
                continue
            free += self.account_free(account)
        return min(free, max(0, self.config.max_global - self.total_inflight()))

    def remaining(self, account: dict[str, Any], now: int | None = None) -> int:
        week_quota, _ = quota_summary(account.get("week_quota"))
        if week_quota is not None:
            return max(0, int(round(self.remaining_seconds(account, week_quota) / 5.0)))
        now = int(now if now is not None else time.time())
        limit = int(account.get("estimated_limit") or 20)
        count = self.weighted_seven_day_count(account, now=now)
        return max(0, limit - count)

    def weighted_seven_day_count(
        self, account: dict[str, Any], now: int | None = None
    ) -> int:
        now = int(now if now is not None else time.time())
        seed_at = int(account.get("seed_7d_at") or 0)
        seed_count = int(account.get("seed_7d_count") or 0)
        count = seed_count if seed_at and now - seed_at < 7 * 86400 else 0
        for event in account.get("local_7d_events") or []:
            if not isinstance(event, dict):
                continue
            at = int(event.get("at") or 0)
            if at and now - at < 7 * 86400:
                count += int(event.get("weight") or 1)
        return count

    def select_for_task(
        self,
        task: dict[str, Any],
        *,
        available_refs: set[str] | None = None,
    ) -> dict[str, Any] | None:
        resume = task.get("resume") or {}
        parent = task.get("parent") or {}
        mode = str(task.get("mode") or "")
        uses_parent = (
            mode == "remix"
            or (mode == "edit" and bool(parent))
            or (mode == "extend" and str(task.get("extend_strategy") or "") == "thread")
        )
        forced = str(
            resume.get("account_ref")
            or (parent.get("account_ref") if uses_parent else "")
            or ""
        )
        now = int(time.time())
        resume_flag = bool(resume)
        if forced:
            if available_refs is not None and forced not in available_refs:
                return None
            account = self.by_ref(forced)
            if not account:
                return None
            if not self.available_for(
                account, resume=resume_flag, now=now
            ):
                return None
            return account
        preferred = str(task.get("account_ref") or "")
        candidates = []
        for account in self.accounts():
            ref = str(account.get("account_ref") or "")
            if available_refs is not None and ref not in available_refs:
                continue
            if not self.available_for(
                account, resume=resume_flag, now=now
            ):
                continue
            candidates.append(account)
        candidates.sort(
            key=lambda a: (
                0 if str(a.get("account_ref") or "") == preferred else 1,
                self._inflight.get(str(a.get("account_ref") or ""), 0),
                -self.remaining(a, now=now),
                self._last_used.get(str(a.get("account_ref")), 0),
                int(a.get("slot") or 0),
            )
        )
        return candidates[0] if candidates else None

    def record_success(self, account_ref: str, seconds: int = 5) -> dict[str, Any]:
        def update(data: dict[str, Any]) -> dict[str, Any]:
            for account in data.get("accounts", []):
                if account.get("account_ref") != account_ref:
                    continue
                events = list(account.get("local_7d_events") or [])
                events.append(
                    {
                        "at": int(time.time()),
                        "weight": 2 if int(seconds) >= 10 else 1,
                        "seconds": max(1, int(seconds)),
                    }
                )
                account["local_7d_events"] = events
                account["last_success"] = int(time.time())
                account["last_error"] = ""
                if account.get("status") == "full":
                    account["status"] = "ready"
                    account["full_until"] = None
                account["updated_at"] = int(time.time())
                return dict(account)
            raise KeyError(account_ref)

        result = self.vault.mutate(update)
        self._accounts_cache = None
        self.revision += 1
        return result

    def mark_error(
        self,
        account_ref: str,
        reason: str,
        *,
        status: str | None = None,
        full_until: int | None = None,
        challenge: dict[str, Any] | None = None,
        egress_retry_at: int | None = None,
        last_egress_ip: str | None = None,
        egress_prev_status: str | None = None,
    ) -> dict[str, Any]:
        changes: dict[str, Any] = {
            "last_error": reason,
        }
        if status:
            changes["status"] = status
        if full_until is not None:
            changes["full_until"] = int(full_until)
        if challenge is not None:
            changes["challenge"] = challenge
        if egress_retry_at is not None:
            changes["egress_retry_at"] = int(egress_retry_at)
        if last_egress_ip is not None:
            changes["last_egress_ip"] = last_egress_ip
        if egress_prev_status is not None:
            changes["egress_prev_status"] = egress_prev_status
        result = self.vault.update(account_ref, **changes)
        self._accounts_cache = None
        self.revision += 1
        return result

    @staticmethod
    def egress_label(account: dict[str, Any], pin_count: int = 12) -> str:
        """上报给管理台的出口：钉好的节点名；还没钉上（auto / PIN-n）就报槽位。"""
        node = str(account.get("egress_node") or "")
        if is_pinned_node(node):
            return node
        slot = projected_slot(account, pin_count)
        return f"PIN-{slot + 1}"

    def remaining_seconds(
        self, account: dict[str, Any], week_quota: float | None
    ) -> int:
        """按 Muse 周额度 120 秒估算；没有百分比时退回本地 7 天秒数账。"""
        if week_quota is not None:
            week_seconds = _current_week_seconds()
            return max(
                0,
                int(round(week_seconds * max(0.0, 100.0 - float(week_quota)) / 100.0)),
            )
        now = int(time.time())
        spent = 0
        for event in account.get("local_7d_events") or []:
            if not isinstance(event, dict):
                continue
            at = int(event.get("at") or 0)
            if not at or now - at >= 7 * 86400:
                continue
            seconds = event.get("seconds")
            if seconds is not None:
                try:
                    spent += max(0, int(seconds))
                    continue
                except (TypeError, ValueError):
                    pass
            spent += max(0, int(event.get("weight") or 1)) * 5
        return max(0, _current_week_seconds() - spent)

    def pool_accounts(self, egress_ok: bool = True) -> list[dict[str, Any]]:
        now = int(time.time())
        governance_rows = {
            str(row.get("account_ref") or ""): row
            for row in (
                self.governance.list_accounts() if self.governance is not None else []
            )
        }
        result = []
        for account in self.accounts():
            status = str(account.get("status") or "ready")
            if status not in ("ready", "full", "challenge", "relogin", "paused", "disabled"):
                status = "ready"
            week_quota, extra_quota = quota_summary(account.get("week_quota"))
            remaining_s = self.remaining_seconds(account, week_quota)
            full_until = int(account.get("full_until") or 0)
            if status == "full" and 0 < full_until <= now and remaining_s > 0:
                status = "ready"
            slot = projected_slot(account, self.config.pin_count)
            node = str(account.get("egress_node") or "")
            if not is_pinned_node(node):
                node = ""
            ref = str(account.get("account_ref") or "")
            gov = governance_rows.get(ref)
            if gov is None:
                if status in ("relogin", "challenge"):
                    auth_state = "need_human"
                elif status in ("paused", "disabled"):
                    auth_state = "disabled"
                else:
                    auth_state = "valid"
                quota_state = "full_weekly" if status == "full" else "ready"
                egress_state = "healthy" if egress_ok else "degraded"
                preferred_node = node
            else:
                auth_state = str(gov.get("auth_state") or "valid")
                quota_state = str(gov.get("quota_state") or "ready")
                egress_state = str(gov.get("egress_state") or "healthy")
                preferred_node = str(gov.get("preferred_node") or node)
            result.append(
                {
                    "account_ref": account.get("account_ref"),
                    "email": str(account.get("email") or ""),
                    "status": status,
                    "egress": self.egress_label(account, self.config.pin_count),
                    "slot": slot,
                    "node": node,
                    "auth_state": auth_state,
                    "quota_state": quota_state,
                    "egress_state": egress_state,
                    "preferred_node": preferred_node,
                    "week_quota": week_quota,
                    "extra_quota": extra_quota,
                    "seven_day_count": self.weighted_seven_day_count(account),
                    "estimated_limit": int(account.get("estimated_limit") or 20),
                    "remaining_seconds": remaining_s,
                    "full_until": account.get("full_until"),
                    "session_expires": account.get("session_expires"),
                    "renewable": bool(account.get("renewable")),
                    "last_success": account.get("last_success"),
                    "last_error": account.get("last_error") or "",
                }
            )
        return result
