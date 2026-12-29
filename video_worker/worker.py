from __future__ import annotations

import asyncio
import json
import os
import random
import secrets
import shutil
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .accounts import AccountManager, is_pinned_node, projected_slot
from .browser import BrowserManager, BrowserSlotError
from .classify import Classification
from .contract_canary import ContractCanary, read_contract_canary_summary
from .drift_guard import FleetDriftGuard
from .egress_arbiter import EgressArbiter
from .hatch_client import (
    HatchBootstrapSchemaError,
    HatchClient,
    HatchError,
    HatchVmUnavailableError,
)
from .hatch_page import HatchPage
from .cloud import CloudClient, CloudError
from .config import WorkerConfig
from .egress import (
    EgressGate,
    ProxyTraceFetcher,
    is_transport_error,
)
from .heartbeat import HeartbeatManager
from .import_crypto import decrypt_envelope, ensure_keypair
from .governance_store import GovernanceStore, LeaseBinding
from .ledger import WorkerLedger
from .logging_utils import JsonLogger, Redactor
from .mihomo_control import MihomoControl
from .relogin_adapter import ReloginAdapter, validate_relogin_source
from .rule_engine import configure_rule_engine, get_rule_engine
from .muse_page import (
    MuseCancelled,
    MuseChallenge,
    MuseFetchError,
    MuseNotSent,
    MuseAuthRedirect,
    MusePage,
    MusePageError,
    MuseRefused,
    MuseSendUnconfirmed,
    MuseVmUnavailable,
    PageObservation,
    classify_observation,
    normalize_thread_ref,
    resolve_prompt_bubble_index,
    user_bubble_matches_prompt,
)
from .transcode import make_assets, validate_original
from .vault import (
    SESSION_COOKIE,
    Vault,
    clean_country,
    has_renew_credential,
    node_country,
    session_expiry,
)

# 跨区兜底顺序：只允许配置中的地区，禁止 CN/HK 或未知地区。
EGRESS_COUNTRY_ORDER: tuple[str, ...] = ("TW", "JP", "US", "SG")
RULE_CONSTANT_DEFAULTS: dict[str, Any] = {
    "vm_unavailable_s": 900.0,
    "egress_bad_node_s": 600.0,
    "hourly_quota_s": 3600.0,
    "drift_window_s": 600.0,
    "drift_min_accounts": 3,
    "drift_min_nodes": 2,
    "drift_quiet_s": 600.0,
    "allowed_countries": list(EGRESS_COUNTRY_ORDER),
}


FAIL_REASONS = {
    "content_policy",
    "rate_limited_7d",
    "rate_limited_hourly",
    "auth_redirect",
    "page_not_ready",
    "released",
    "fetch_failed",
    "viewer_timeout",
    "verify_failed",
    "upload_failed",
    "challenge",
    "not_sent",
    "region_blocked",
    "upstream_busy",
    "unknown",
    "cancelled",
}


@dataclass
class TaskContext:
    task: dict[str, Any]
    lease_id: str
    account: dict[str, Any]
    page: MusePage
    thread_ref: str = ""
    sent_at: int = 0
    user_bubble_count: int = 0
    user_bubble_known: bool = True
    attachment_count: int = 0
    prompt_sha256: str = ""
    prompt: str = ""
    baseline_media_names: list[str] = field(default_factory=list)
    baseline_attachment_count: int | None = None
    exclude_media_names: list[str] = field(default_factory=list)
    target_media_name: str = ""
    send_clicked: bool = False
    # 主提示词已确认发出（续跑也算）。此后任何"没发出"都只是补发的通道答复没发出，整单仍是已发出。
    main_sent: bool = False
    # 主提示词气泡的序号，上报云端和记账本只用它；user_bubble_count/prompt 是当前等待的锚，
    # 只有答复气泡没紧跟主提示词的兜底情况才会改指答复气泡。
    main_user_bubble_count: int | None = None
    # 回答过通道追问时是答复原文：本单范围从主提示词气泡延到答复之后（O27①）。
    followup_prompt: str | None = None
    gov_lease_id: str = ""
    fencing_token: int = 0
    binding: Any = None

    @property
    def job_id(self) -> str:
        return str(self.task.get("id") or "")

    @property
    def ref(self) -> str:
        return str(self.account.get("account_ref") or "")


class VideoWorker:
    def __init__(
        self,
        config: WorkerConfig | None = None,
        *,
        cloud: CloudClient | None = None,
        browser: BrowserManager | None = None,
    ) -> None:
        self.config = config or WorkerConfig.from_env()
        self.config.ensure_dirs()
        self.rule_engine = configure_rule_engine(self.config.rules_override_path)
        self.redactor = Redactor()
        self.logger = JsonLogger(self.config.log_dir / "worker.jsonl", self.redactor)
        self.vault = Vault(
            self.config.vault_path,
            self.config.vault_key_file,
            inbox_stale_seconds=self.config.inbox_stale_seconds,
        )
        self.governance = GovernanceStore(
            self.config.governance_db_path,
            pin_base_port=self.config.pin_base_port,
            pin_count=self.config.pin_count,
        )
        self.accounts = AccountManager(
            self.config,
            self.vault,
            self.logger,
            governance=self.governance,
        )
        self.ledger = WorkerLedger(self.config.ledger_path)
        self.cloud = cloud or CloudClient(
            self.config.cloud_base_url, self.config.worker_token_file
        )
        self.browser = browser or BrowserManager(self.config, self.logger)
        self.trace_fetcher = ProxyTraceFetcher(
            self.config.proxy_url_for_slot if self.config.proxy_enabled else None,
            self.config.trace_url,
        )
        self.egress = EgressGate(self.config, self.trace_fetcher)
        self.mihomo = MihomoControl(
            self.config.mihomo_control_url, self.config.mihomo_secret_file
        )
        consts = self._rule_constants()
        self.egress_arbiter = EgressArbiter(
            self.governance,
            self.mihomo,
            self.trace_fetcher,
            drain_lane_cb=self.browser.close_lane_contexts,
            proxy_enabled=self.config.proxy_enabled,
            allowed_countries=self._allowed_countries(),
            cache_seconds=float(self.config.egress_cache_seconds),
            retry_seconds=float(self.config.egress_retry_seconds),
            default_country=str(self.config.egress_country or ""),
        )
        self.drift_guard = FleetDriftGuard(
            self.governance,
            evidence_dir=self.config.drift_evidence_dir,
            redactor=self.redactor,
            window_seconds=float(consts["drift_window_s"]),
            min_accounts=int(consts["drift_min_accounts"]),
            min_nodes=int(consts["drift_min_nodes"]),
            quiet_seconds=float(consts["drift_quiet_s"]),
        )
        self.contract_canary = ContractCanary(
            self.governance,
            self.accounts,
            self.config,
            self.egress_arbiter,
            self.drift_guard,
            logger=self.logger,
            candidate_nodes_provider=lambda: list(self._node_list),
        )
        self.relogin_adapter = ReloginAdapter(
            site=self.config.muse_site,
            logger=self.logger,
        )
        self.heartbeat = HeartbeatManager(
            self._heartbeat_send,
            interval=self.config.heartbeat_interval,
            timeout=self.config.heartbeat_timeout,
            logger=self.logger,
            on_beat_ok=self._on_heartbeat_ok,
            on_lease_lost=self._on_heartbeat_lease_lost,
            lease_seconds=float(self.config.lease_seconds),
        )
        self.governance.sync_accounts(self.accounts.accounts())
        self._active_tasks: dict[str, asyncio.Task[Any]] = {}
        self._active_kinds: dict[str, str] = {}
        self._claim_meta: dict[str, dict[str, Any]] = {}
        self._pending_claim_tasks: dict[str, asyncio.Task[Any]] = {}
        self._pool_revision: int = 0
        self._capacity_epoch: int = 0
        self._pool_revision_sig: str = ""
        self._last_memory_level: str = "normal"
        self._last_memory_rss: int = 0
        self._vm_drain_epoch: int = 0
        self._vm_draining: bool = False
        self._last_account_wait_reason: str = ""
        self._last_lane_wait_reason: str = ""
        self._last_snapshot_id: str = ""
        self._revision_task: asyncio.Task[Any] | None = None
        self._running_jobs: dict[str, set[Any]] = {}
        self._pool_task: asyncio.Task[Any] | None = None
        self._inbox_task: asyncio.Task[Any] | None = None
        self._maintenance_task: asyncio.Task[Any] | None = None
        self._governance_task: asyncio.Task[Any] | None = None
        self._stop = asyncio.Event()
        self._pending_commands: list[dict[str, Any]] = []
        # 会切节点的几条路（开机核对、出口兜底、导入对齐、换出口）共用这把锁排队：上报循环和认领循环同时在跑，
        # 不排队就两边各切各的，号库记的节点和 mihomo 实际节点对不上（1.0.4 上线时开机核对就并发跑了两遍）。
        # 锁里只会再去拿浏览器建上下文的锁，反过来没有，不会互相卡死。
        self._pin_lock = asyncio.Lock()
        self._verify_queue: list[str] = []
        self._verify_task: asyncio.Task[Any] | None = None
        self._node_list: list[str] = []
        self._node_list_at = 0.0
        self._next_claim_at = 0.0
        self._import_priv_path: Path | None = None
        self._import_public_key = ""
        try:
            self._import_priv_path, self._import_public_key = ensure_keypair(
                self.config.state_dir / "import_keys"
            )
        except Exception as exc:
            self.logger.error("import_keypair_error", error=f"{type(exc).__name__}:{exc}")
        try:
            self._sync_redactor()
        except Exception:
            pass
        self._cleanup_archive()
        self._cleanup_state()
        self.logger.info(
            "worker_started",
            version=__version__,
            worker_id=self.config.worker_id,
            accounts=len(self.accounts.accounts()),
            pin_count=self.config.pin_count,
        )

    def _rule_constants(self) -> dict[str, Any]:
        consts = dict(RULE_CONSTANT_DEFAULTS)
        try:
            consts.update(get_rule_engine().current().constants)
        except Exception:
            pass
        return consts

    def _allowed_countries(self) -> tuple[str, ...]:
        raw = self._rule_constants().get("allowed_countries") or ()
        values = tuple(
            str(item).strip().upper()
            for item in raw
            if str(item).strip()
        )
        return values or EGRESS_COUNTRY_ORDER

    def _on_heartbeat_ok(self, state: Any) -> None:
        if state.gov_lease_id:
            renewed = self.governance.renew_lease(
                state.gov_lease_id,
                state.fencing_token,
                self.config.lease_seconds,
            )
            if not renewed:
                state.lease_lost = True
                state.stopped = True
                self.logger.error(
                    "governance_lease_lost",
                    job_id=state.job_id,
                    gov_lease_id=state.gov_lease_id,
                )
        meta = self._claim_meta.get(str(getattr(state, "job_id", "") or "")) or {}
        binding = meta.get("binding")
        if binding is not None:
            lane_ok = self.egress_arbiter.renew_binding(binding, self.config.lease_seconds)
            if not lane_ok:
                state.lease_lost = True
                state.stopped = True
                self.logger.error(
                    "egress_lane_lease_lost",
                    job_id=state.job_id,
                    account_ref=str(getattr(binding, "account_ref", "") or ""),
                )

    def _on_heartbeat_lease_lost(self, state: Any) -> None:
        if state.gov_lease_id:
            self.governance.release_lease(
                state.gov_lease_id,
                state.fencing_token,
            )

    def _use_hatch_transport(self) -> bool:
        if str(self.config.muse_transport or "hatch").lower() == "browser":
            return False
        host = (urlsplit(self.config.muse_site).hostname or "").lower()
        return host not in {"127.0.0.1", "localhost", "::1"}

    async def _heartbeat_send(
        self, job_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        out = dict(payload)
        meta = self._claim_meta.get(str(job_id)) or {}
        if meta.get("fencing_token") is not None:
            out["fencing_token"] = int(meta["fencing_token"])
        if meta.get("state_version") is not None:
            out["expected_state_version"] = int(meta["state_version"])
        if meta.get("claim_kind"):
            out["dispatch_state"] = (
                "in_progress_retrieval"
                if str(meta["claim_kind"]) == "retrieval"
                else "in_progress_generation"
            )
        if out.get("submitted_at"):
            out["upstream_receipt_at"] = int(out["submitted_at"])
        out["watchdog_deadline"] = int(time.time()) + int(self.config.watchdog_seconds or 300)
        out["worker_build"] = __version__
        body = await self.cloud.heartbeat(job_id, out)
        if isinstance(body, dict):
            if meta:
                if body.get("state_version") is not None:
                    meta["state_version"] = int(body["state_version"])
                if body.get("fencing_token") is not None:
                    meta["fencing_token"] = int(body["fencing_token"])
                if body.get("upstream_receipt_at"):
                    meta["upstream_receipt_at"] = int(body["upstream_receipt_at"])
        return body

    def _sync_redactor(self) -> None:
        for account in self.accounts.accounts():
            self.redactor.add_cookies(account.get("cookies") or {})

    async def import_inbox(self) -> list[dict[str, Any]]:
        imported = self.accounts.import_inbox()
        self._sync_redactor()
        if imported:
            self._queue_verify(
                [str(item.get("account_ref") or "") for item in imported if item.get("account_ref")]
            )
        return imported

    def _queue_verify(self, refs: list[str]) -> None:
        for ref in refs:
            if ref not in self._verify_queue:
                self._verify_queue.append(ref)
        if self._verify_queue and (self._verify_task is None or self._verify_task.done()):
            self._verify_task = asyncio.create_task(self._verify_imported())

    async def _verify_imported(self) -> None:
        """加号、重登导入后马上验活：等号空闲 → 核对出口 → 打开 /api/session（顺手写回 cookie）
        → 读一次额度 → 上报。管理台很快就能看到新号是不是好的，不用等出片才发现。"""
        while self._verify_queue and not self._stop.is_set():
            ref = self._verify_queue.pop(0)
            for _ in range(60):  # 正在出片就等，最多 10 分钟：上下文要等页面关了才换成新 cookie
                if self.accounts.inflight_count(ref) == 0:
                    break
                await asyncio.sleep(10)
            try:
                result = await self.renew_account(ref)
                ok = not (isinstance(result, dict) and result.get("ok") is False)
                if ok:
                    self.logger.info("account_verified", account_ref=ref)
                    try:
                        await self.read_account_quota(ref)
                    except Exception as exc:  # noqa: BLE001 - 额度读不到不影响号能用
                        self.logger.error(
                            "quota_after_import_failed", account_ref=ref, error=type(exc).__name__
                        )
                else:
                    self.logger.error(
                        "account_verify_failed", account_ref=ref, status=result.get("status")
                    )
            except Exception as exc:  # noqa: BLE001 - 验活失败只记日志，号的状态由各步自己标
                self.logger.error(
                    "account_verify_failed", account_ref=ref, error=f"{type(exc).__name__}:{exc}"
                )
            await self._report_pool_safely()

    async def poll_inbox_once(self) -> int:
        await self.import_inbox()
        return self.accounts.cleanup_inbox()

    async def _inbox_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.poll_inbox_once()
            except Exception as exc:
                self.logger.error("inbox_error", error=f"{type(exc).__name__}:{exc}")
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self.config.inbox_scan_interval
                )
            except asyncio.TimeoutError:
                pass

    async def _mihomo_nodes(self, group: str) -> list[str]:
        return await asyncio.to_thread(self.mihomo.list_nodes, group)

    def _worker_slots(self) -> list[dict[str, Any]]:
        pin_count = max(1, int(self.config.pin_count))
        lane_rows = {
            int(row.get("lane_id", -1)): row
            for row in self.governance.list_lanes()
        }
        members_by_slot: dict[int, list[dict[str, Any]]] = {}
        for account in self.accounts.accounts():
            members_by_slot.setdefault(
                projected_slot(account, pin_count), []
            ).append(account)
        result: list[dict[str, Any]] = []
        for slot in range(pin_count):
            lane = lane_rows.get(slot) or {}
            node = str(lane.get("node_name") or "")
            country = clean_country(lane.get("country")) or node_country(node)
            healthy = str(lane.get("state") or "") == "active" and bool(node)
            members = members_by_slot.get(slot, [])
            result.append(
                {
                    "slot": slot,
                    "node": node,
                    "country": country,
                    "status": "healthy" if healthy else "unknown",
                    "bad_until": 0,
                    "last_error": "",
                    "free": sum(self.accounts.account_free(account) for account in members),
                }
            )
        return result

    def _pool_payload(
        self,
        egress_ok: bool = True,
        *,
        allowed_refs: set[str] | None = None,
    ) -> dict[str, Any]:
        accounts = self.accounts.accounts()
        self.governance.sync_accounts(accounts)
        rules_meta = get_rule_engine().active_rules_meta()
        canary_summary = read_contract_canary_summary(
            self.config.contract_canary_path
        )
        canary_ok = (
            canary_summary.get("ok") if canary_summary is not None else None
        )
        if not isinstance(canary_ok, bool):
            canary_ok = None
        if not accounts:
            egress_ok = True
        free_slots = self.accounts.free_slots(allowed_refs)
        max_slots = max(len(accounts) * max(1, int(self.config.max_per_account)), free_slots)
        slot_view = self._worker_slots()
        memory = self._memory_snapshot()
        pool_revision = self._compute_pool_revision(accounts)
        pin_lanes_free = sum(1 for item in slot_view if int(item.get("free") or 0) > 0)
        worker_meta: dict[str, Any] = {
            "version": __version__,
            "last_seen": int(time.time()),
            "free_slots": free_slots,
            "max_slots": max_slots,
            "max_global": int(self.config.max_global),
            "max_retrieval_global": int(self.config.max_retrieval_global),
            "pool_revision": int(pool_revision),
            "capacity_epoch": int(getattr(self, "_capacity_epoch", 0) or 0),
            "egress_ok": bool(egress_ok),
            "slots": slot_view,
            "rules_version": str(rules_meta.get("version") or ""),
            "contract_canary_ok": canary_ok,
            "drift_frozen": self.drift_guard.is_frozen(),
            "freeze_epoch": int(
                self.drift_guard.state().get("freeze_epoch") or 0
            ),
            "hatch_connections_active": int(HatchClient.active_connections),
            "playwright_contexts_active": int(
                self.browser.active_context_count() if getattr(self, "browser", None) is not None else 0
            ),
            "memory_rss_bytes": int(memory["rss_bytes"]),
            "memory_limit_bytes": int(memory["limit_bytes"]),
            "memory_level": str(memory["level"]),
            "pin_lanes_total": int(max(1, int(self.config.pin_count))),
            "pin_lanes_free": int(pin_lanes_free),
            "vm_draining": bool(getattr(self, "_vm_draining", False)),
            "drain_epoch": int(getattr(self, "_vm_drain_epoch", 0) or 0),
            "accounts_revision": int(getattr(self.governance, "accounts_revision", 0) or 0),
            "lane_wait_reason": str(
                getattr(getattr(self, "egress_arbiter", None), "last_lane_wait_reason", "")
                or getattr(self, "_last_lane_wait_reason", "")
            ),
            "account_wait_reason": str(getattr(self, "_last_account_wait_reason", "") or ""),
            "active_claim_lease_age_seconds": max(
                [0.0] + [
                    max(0.0, time.time() - float(item.get("lease_acquired_at") or time.time()))
                    for item in (getattr(self, "_claim_meta", {}) or {}).values()
                    if isinstance(item, dict) and item.get("lease_acquired_at")
                ]
            ),
            # 订阅里的全部节点名，管理台换节点时按地区列出来（节点不限地区）。
            "nodes": list(self._node_list),
        }
        if self._import_public_key:
            worker_meta["import_public_key"] = self._import_public_key
        return {
            "worker_id": self.config.worker_id,
            "worker": worker_meta,
            "accounts": self.accounts.pool_accounts(egress_ok),
            "command_acks": [
                {
                    "id": cmd.get("id"),
                    "ok": bool(cmd.get("ok")),
                    "message": str(cmd.get("message") or ""),
                }
                for cmd in self._pending_commands
            ],
        }

    async def report_pool(
        self,
        egress_ok: bool | None = None,
        *,
        allowed_refs: set[str] | None = None,
    ) -> dict[str, Any]:
        if egress_ok is None:
            accounts = self.accounts.accounts()
            if not accounts:
                egress_ok = True
            elif not self.config.proxy_enabled:
                await self._probe_direct_egress_gate()
                egress_ok = any(
                    str(row.get("egress_state") or "") == "healthy"
                    for row in self.governance.list_accounts()
                )
            else:
                await self._refresh_node_list()
                egress_ok = self.egress_arbiter.has_healthy_egress(
                    "muse.ai", self._node_list or None
                ) and any(
                    str(row.get("egress_state") or "") == "healthy"
                    for row in self.governance.list_accounts()
                )
        await self._refresh_node_list()
        payload = self._pool_payload(egress_ok, allowed_refs=allowed_refs)
        response = await self.cloud.pool(payload)
        self.heartbeat.note_pool_success()
        self._pending_commands = []
        if isinstance(response, dict):
            if response.get("queue_snapshot_id"):
                self._last_snapshot_id = str(response.get("queue_snapshot_id") or "")
        if isinstance(response, dict) and response.get("drain_epoch") is not None:
            try:
                drain_val = int(response.get("drain_epoch") or 0)
                if drain_val > self._vm_drain_epoch:
                    self._vm_drain_epoch = drain_val
                    self._vm_draining = True
                    self.logger.info("worker_drain_requested", drain_epoch=drain_val)
            except (TypeError, ValueError):
                pass
        handled_import = False
        for command in response.get("commands") or []:
            await self.handle_command(command)
            if str(command.get("action") or "") == "import_account":
                handled_import = True
        if handled_import and self._pending_commands:
            try:
                await self.cloud.pool(self._pool_payload(egress_ok, allowed_refs=allowed_refs))
                self._pending_commands = []
            except Exception:
                pass
        return response

    async def _probe_direct_egress_gate(self) -> None:
        if self.config.proxy_enabled:
            return
        self.governance.sync_accounts(self.accounts.accounts())
        for row in self.governance.list_accounts():
            await self.egress_arbiter.check_direct_egress(row)

    async def _refresh_node_list(self) -> None:
        if not self.config.proxy_enabled:
            return
        now = time.monotonic()
        if self._node_list_at and now - self._node_list_at < (600 if self._node_list else 60):
            return
        self._node_list_at = now
        try:
            self._node_list = [str(node) for node in await self._mihomo_nodes("PIN-1")][:200]
        except Exception as exc:  # noqa: BLE001 - 节点表拿不到就沿用上次的
            self.logger.error("node_list_error", error=type(exc).__name__)

    async def _report_pool_safely(self) -> None:
        try:
            await self.report_pool()
        except Exception as exc:
            self.logger.error(
                "pool_report_error", error=f"{type(exc).__name__}:{exc}"
            )

    async def _apply_repin_node(
        self,
        account: dict[str, Any],
        node: str,
    ) -> tuple[bool, str]:
        """单号固定节点，不再换槽或修改同槽位其他账号。"""
        node = str(node or "").strip()
        if not node:
            return False, "repin 缺少节点"
        ref = str(account.get("account_ref") or "")
        if not ref:
            return False, "账号缺少 account_ref"
        country = node_country(node) or clean_country(account.get("egress_country"))
        now = int(time.time())
        self.vault.update(
            ref,
            egress_node=node,
            egress_country=country,
            updated_at=now,
        )
        self.governance.update_account_state(
            ref,
            preferred_node=node,
            preferred_country=country,
        )
        return True, f"已固定到 {node}（{country or '未知'}）"

    def _auto_pin_egress_if_unpinned(
        self, account_ref: str, binding: LeaseBinding | None
    ) -> None:
        """首次在健康同区节点跑通后，把初始为 auto 的账号自动固定到该节点，防跨节点漂移触发风控。"""
        if binding is None or not is_pinned_node(binding.node_name):
            return
        account = self.accounts.by_ref(account_ref)
        if account is None:
            return
        raw_node = str(account.get("egress_node") or "").strip().lower()
        if raw_node != "auto":
            return
        gov_row = self.governance.get_account(account_ref) or {}
        if is_pinned_node(gov_row.get("preferred_node")):
            return
        pref_country = clean_country(
            gov_row.get("preferred_country") or account.get("egress_country")
        )
        bind_country = clean_country(binding.country) or node_country(binding.node_name)
        if pref_country and bind_country and bind_country != pref_country:
            return
        final_country = pref_country or bind_country
        self.vault.update(
            account_ref,
            egress_node=binding.node_name,
            egress_country=final_country,
            updated_at=int(time.time()),
        )
        self.governance.update_account_state(
            account_ref,
            preferred_node=binding.node_name,
            preferred_country=final_country,
        )
        self.logger.info(
            "auto_pinned_egress",
            account_ref=account_ref,
            node=binding.node_name,
            country=final_country,
        )

    async def _apply_repin_country(
        self,
        account: dict[str, Any],
        country: str,
    ) -> tuple[bool, str]:
        """单号固定国家，下一张租约由出口仲裁选节点。"""
        country = clean_country(country)
        if not country:
            return False, "repin 国家代码不对"
        allowed = self._allowed_countries()
        if country in ("CN", "HK") or ("*" not in allowed and country not in allowed):
            return False, "no_candidate"
        try:
            nodes = await self._mihomo_nodes("PIN-1")
        except Exception:
            nodes = []
        if nodes and not any(node_country(n) == country for n in nodes):
            return False, "no_candidate"
        ref = str(account.get("account_ref") or "")
        if not ref:
            return False, "账号缺少 account_ref"
        self.vault.update(
            ref,
            egress_node="",
            egress_country=country,
            updated_at=int(time.time()),
        )
        self.governance.update_account_state(
            ref,
            preferred_node="",
            preferred_country=country,
        )
        return True, f"已固定到 {country}"

    def _verify_muse_session_http(self, cookies: dict[str, str], slot: int) -> tuple[str, str]:
        """用指定槽位代理核验 Cookie 有效性与 vm_id，不启动额外浏览器。"""
        cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)
        headers = {
            "Cookie": cookie_header,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json",
        }
        handlers = []
        if self.config.proxy_enabled:
            proxy_url = self.config.proxy_url_for_slot(slot)
            handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        opener = urllib.request.build_opener(*handlers)
        site = self.config.muse_site.rstrip("/")
        req = urllib.request.Request(f"{site}/api/session", headers=headers)
        try:
            with opener.open(req, timeout=18) as resp:
                if resp.status != 200:
                    return "", f"会话校验返回 HTTP {resp.status}"
                body = json.loads(resp.read().decode("utf-8", errors="ignore"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return "", f"Cookie 已失效或出口受限（HTTP {exc.code}）"
            return "", f"会话接口返回 HTTP {exc.code}"
        except Exception as exc:
            return "", f"会话校验网络异常（{type(exc).__name__}）"
        if not isinstance(body, dict) or body.get("status") != "assigned":
            return "", "账号未分配会话或尚未完成登录"
        vm_id = str(body.get("vm_id") or "").strip()
        if not vm_id:
            return "", "会话响应缺少 vm_id"
        return vm_id, ""

    def _pick_import_slot(self, egress_node: str, target_ref: str) -> tuple[int, str]:
        if target_ref:
            existing = self.accounts.by_ref(target_ref)
            if existing is not None:
                slot = int(existing.get("slot") or 0)
                node = str(existing.get("egress_node") or egress_node or "auto")
                return slot, node
        accounts = self.accounts.accounts()
        used_slots: dict[int, int] = {}
        for acc in accounts:
            s = int(acc.get("slot") or 0)
            used_slots[s] = used_slots.get(s, 0) + 1
            if egress_node and egress_node != "auto" and str(acc.get("egress_node") or "") == egress_node:
                return s, egress_node
        best_slot = min(range(max(1, int(self.config.pin_count))), key=lambda i: (used_slots.get(i, 0), i))
        chosen_node = egress_node if egress_node and egress_node != "auto" else f"PIN-{best_slot + 1}"
        return best_slot, chosen_node

    async def _handle_import_account(self, command: dict[str, Any]) -> tuple[bool, str]:
        if self._import_priv_path is None or not self._import_priv_path.is_file():
            return False, "Worker 导入私钥未就绪"
        envelope = command.get("envelope")
        payload = decrypt_envelope(self._import_priv_path, envelope)
        raw_cookies = payload.get("cookies")
        if not isinstance(raw_cookies, dict):
            return False, "缺少 cookies"
        cookies = {
            str(k).strip(): str(v)
            for k, v in raw_cookies.items()
            if str(k).strip() and v is not None and str(v) != ""
        }
        if not cookies.get(SESSION_COOKIE):
            return False, f"缺少必填 Cookie：{SESSION_COOKIE}"
        if not cookies.get("hatch_native_auth_device"):
            return False, "缺少必填 Cookie：hatch_native_auth_device"
        raw_exp = payload.get("cookies_exp")
        cookies_exp: dict[str, int] = {}
        if isinstance(raw_exp, dict):
            for k, v in raw_exp.items():
                try:
                    num = int(float(v))
                    if num > 0:
                        cookies_exp[str(k)] = num
                except (TypeError, ValueError):
                    continue
        target_ref = str(payload.get("target_ref") or "").strip()
        label = str(payload.get("label") or "").strip()[:80]
        egress_node = str(payload.get("egress_node") or "auto").strip() or "auto"
        login_country = clean_country(payload.get("login_country")) or node_country(egress_node)
        slot, resolved_egress = self._pick_import_slot(egress_node, target_ref)
        vm_id, err = await asyncio.to_thread(self._verify_muse_session_http, cookies, slot)
        if not vm_id:
            return False, err or "会话校验失败"
        existing = self.accounts.by_ref(target_ref) if target_ref else None
        if existing is not None and str(existing.get("vm_id") or "") and str(existing.get("vm_id")) != vm_id:
            return False, "该 Cookie 属于另一个 Muse 账号，请改用「新增 Muse 号」"
        # 组装 inbox v1 记录并原子落盘，100% 复用既有 import_inbox 流程
        record = {
            "version": 1,
            "vm_id": vm_id,
            "account_ref": str((existing or {}).get("account_ref") or ""),
            "label": label or str((existing or {}).get("label") or ""),
            "egress_node": str((existing or {}).get("egress_node") or resolved_egress),
            "login_country": login_country,
            "source": "admin_import",
            "cookies": cookies,
            "cookies_exp": cookies_exp,
            "seed_7d_count": 0,
            "seed_7d_at": 0,
        }
        inbox_file = self.config.inbox_dir / f"admin-{int(time.time())}-{secrets.token_hex(4)}.json"
        tmp_file = inbox_file.with_suffix(".json.tmp")
        fd = os.open(str(tmp_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(record, fh, ensure_ascii=False)
        except Exception:
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        os.replace(tmp_file, inbox_file)
        imported = await self.import_inbox()
        if not imported:
            return False, "写入号库失败，请检查 Worker 日志"
        info = imported[0]
        ref = str(info.get("account_ref") or "")
        renew_flag = "含续签凭据" if has_renew_credential(cookies) else "无续签凭据"
        return True, f"已导入 {ref}（{renew_flag}，出口 {resolved_egress}）"

    async def handle_command(self, command: dict[str, Any]) -> None:
        action = str(command.get("action") or "")
        account_ref = str(command.get("account_ref") or "")
        ok = True
        message = ""
        try:
            if action == "pause":
                self.accounts.mark_error(
                    account_ref,
                    "admin_paused",
                    status="paused",
                    egress_retry_at=0,
                    egress_prev_status="",
                )
                self.governance.sync_accounts(self.accounts.accounts())
            elif action == "resume":
                self.accounts.mark_error(
                    account_ref,
                    "",
                    status="ready",
                    egress_retry_at=0,
                    egress_prev_status="",
                )
                self.governance.sync_accounts(self.accounts.accounts())
            elif action == "read_quota":
                await self.read_account_quota(account_ref)
            elif action == "renew":
                await self.renew_account(account_ref)
            elif action == "import_account":
                ok, message = await self._handle_import_account(command)
            elif action == "run_contract_canary":
                summary = await self.run_contract_canary_once()
                message = (
                    f"samples={int(summary.get('samples_checked') or 0)} "
                    f"ok={summary.get('ok')} "
                    f"drift={bool(summary.get('drift_triggered'))}"
                )
            elif action == "unfreeze_drift":
                raw_epoch = command.get("expected_epoch")
                if raw_epoch is None:
                    expected_epoch = int(
                        self.drift_guard.state().get("freeze_epoch") or 0
                    )
                else:
                    expected_epoch = int(raw_epoch)
                raw_force = command.get("force", False)
                force = (
                    raw_force
                    if isinstance(raw_force, bool)
                    else str(raw_force).strip().lower() in ("1", "true", "yes", "on")
                )
                reason = str(command.get("reason") or "manual_unfreeze")
                ok = self.drift_guard.unfreeze_manual(
                    expected_epoch=expected_epoch,
                    force=force,
                    reason=reason,
                )
                message = "已解除漂移冻结" if ok else "冻结状态或 epoch 不匹配"
            elif action == "repin":
                node = str(command.get("node") or "").strip()
                country = clean_country(command.get("country"))
                async with self._pin_lock:
                    account = self.accounts.by_ref(account_ref)
                    if account is None:
                        raise KeyError(account_ref)
                    if node:
                        ok, message = await self._apply_repin_node(account, node)
                    elif country:
                        ok, message = await self._apply_repin_country(account, country)
                    else:
                        ok, message = False, "repin 缺少 node 或 country"
            elif action in ("node_down", "node_up"):
                node = str(command.get("node") or "").strip()
                if not node:
                    ok, message = False, "node 无效"
                else:
                    if action == "node_down":
                        hours = max(1, min(168, int(command.get("hours") or 6)))
                        self.governance.record_egress_result(
                            "muse.ai",
                            node,
                            ok=False,
                            error="admin_node_down",
                            cooldown_seconds=hours * 3600,
                        )
                        message = f"节点 {node} 已隔离 {hours} 小时"
                    else:
                        self.governance.record_egress_result(
                            "muse.ai",
                            node,
                            ok=True,
                        )
                        message = f"节点 {node} 已恢复"
                    ok = True
            else:
                ok, message = False, "不支持的命令"
        except Exception as exc:
            ok = False
            message = f"{type(exc).__name__}:{exc}"
            self.logger.error(
                "command_failed",
                action=action,
                account_ref=account_ref,
                error=message,
            )
        self._pending_commands.append(
            {
                "id": command.get("id"),
                "action": action,
                "ok": ok,
                "message": message,
            }
        )
        if action == "import_account":
            self.logger.info("import_account_ack", ok=ok, message=message)

    async def _pool_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.report_pool()
            except Exception as exc:
                self.logger.error("pool_error", error=f"{type(exc).__name__}:{exc}")
            try:
                await asyncio.wait_for(
                    self._stop.wait(), timeout=self.config.pool_interval
                )
            except asyncio.TimeoutError:
                pass

    def _acquire_specific_lease(
        self,
        account_ref: str,
        consumer: str,
        *,
        allow_resume_full: bool = False,
        ttl_seconds: float | None = None,
    ) -> tuple[dict[str, Any], str, int, str] | None:
        ttl = (
            float(ttl_seconds)
            if ttl_seconds is not None
            else float(self.config.lease_seconds)
        )
        row = self.governance.get_account(account_ref)
        if row is None:
            return None
        original_auth = str(row.get("auth_state") or "")
        if original_auth not in ("valid", "verifying", "recovering"):
            return None
        changed = original_auth != "valid"
        if changed and not self.governance.update_account_state(
            account_ref, auth_state="valid"
        ):
            return None
        try:
            return self.governance.acquire_account_lease(
                consumer=consumer,
                forced_ref=account_ref,
                ttl_seconds=ttl,
                allow_resume_full=allow_resume_full,
                allow_same_consumer_concurrency=1,
            )
        finally:
            if changed:
                self.governance.update_account_state(
                    account_ref, auth_state=original_auth
                )

    async def _acquire_aux_binding(
        self,
        account_ref: str,
        consumer: str,
        *,
        exclude_nodes: set[str] | None = None,
        allow_resume_full: bool = True,
        ttl_seconds: float | None = None,
    ) -> tuple[dict[str, Any], str, int, LeaseBinding] | None:
        ttl = (
            float(ttl_seconds)
            if ttl_seconds is not None
            else float(self.config.lease_seconds)
        )
        acquired = self._acquire_specific_lease(
            account_ref,
            consumer,
            allow_resume_full=allow_resume_full,
            ttl_seconds=ttl,
        )
        if acquired is None:
            return None
        gov_row, lease_id, fencing_token, _tier = acquired
        try:
            binding = await self.egress_arbiter.acquire_binding(
                gov_row,
                lease_id=lease_id,
                consumer=consumer,
                fencing_token=fencing_token,
                expires_at=time.time() + ttl,
                candidate_nodes=self._node_list or None,
                exclude_nodes=exclude_nodes,
            )
        except Exception as exc:  # noqa: BLE001 - 绑不到出口必须立刻释放账号租约
            self.governance.release_lease(lease_id, fencing_token)
            self.logger.error(
                "egress_binding_failed",
                consumer=consumer,
                account_ref=account_ref,
                error_type=type(exc).__name__,
            )
            return None
        return gov_row, lease_id, fencing_token, binding

    async def _release_governance_binding(
        self,
        lease_id: str,
        fencing_token: int,
        binding: LeaseBinding | None,
    ) -> None:
        if binding is not None:
            try:
                await self.egress_arbiter.release_binding(binding)
            except Exception as exc:  # noqa: BLE001 - 围栏租约释放仍必须继续
                self.logger.error(
                    "egress_binding_release_failed",
                    error_type=type(exc).__name__,
                )
        if lease_id:
            self.governance.release_lease(lease_id, fencing_token)

    def _persist_hatch_cookies(
        self,
        account: dict[str, Any],
        cookies: dict[str, str],
        cookies_exp: dict[str, int],
    ) -> bool:
        ref = str(account.get("account_ref") or "")
        if not ref:
            return False
        if not isinstance(cookies, dict) or not cookies.get(SESSION_COOKIE):
            self.logger.error("cookies_not_saved", account_ref=ref, reason="no_session")
            return False
        self.redactor.add_cookies(cookies)
        saved = self.vault.update_cookies_if_fresh(
            ref,
            expected_imported_at=float(account.get("imported_at") or 0),
            cookies=cookies,
            cookies_exp=cookies_exp,
        )
        if saved:
            self.logger.info("cookies_saved", account_ref=ref)
        else:
            self.logger.info(
                "cookies_not_saved",
                account_ref=ref,
                reason="stale_imported_at",
            )
        return saved

    def _record_egress_failure(
        self,
        binding: LeaseBinding | None,
        error: str,
        *,
        cooldown_seconds: float = 0.0,
    ) -> None:
        if binding is None or not binding.node_name:
            return
        cooldown = float(cooldown_seconds or 0.0) or float(
            self._rule_constants()["egress_bad_node_s"]
        )
        self.governance.record_egress_result(
            "muse.ai",
            binding.node_name,
            ok=False,
            country=binding.country,
            error=str(error or "egress_error")[:300],
            cooldown_seconds=cooldown,
        )
        if (
            self.config.proxy_enabled
            and self._node_list
            and not self.egress_arbiter.has_healthy_egress(
                "muse.ai", self._node_list
            )
            and binding.account_ref
        ):
            self.governance.update_account_state(
                binding.account_ref, egress_state="no_egress"
            )

    def _record_bootstrap_schema_drift(
        self,
        exc: HatchBootstrapSchemaError,
        *,
        account_ref: str,
        binding: LeaseBinding | None,
    ) -> dict[str, Any]:
        return self.drift_guard.record_event(
            account_ref=account_ref,
            node_name=str(getattr(binding, "node_name", "") or ""),
            provider="muse",
            target_domain="muse.ai",
            semantic_code="bootstrap_incomplete",
            response_shape=f"missing_{exc.missing_field.lower()}",
            schema_keys=exc.candidate_keys,
        )

    def _handle_auth_suspect(
        self,
        account: dict[str, Any],
        *,
        bad_node: str = "",
        http_status: int = 401,
        response_shape: str = "auth_redirect",
    ) -> None:
        ref = str(account.get("account_ref") or "")
        if not ref:
            return
        self.governance.update_account_state(
            ref,
            auth_state="verifying",
            auth_fail_streak=1,
            verify_attempts=1,
            last_error_class="auth_suspect",
            last_error_msg=f"bad_node={str(bad_node or '').strip()}",
        )
        self.logger.info(
            "auth_suspect",
            account_ref=ref,
            bad_node=str(bad_node or ""),
            http_status=int(http_status or 0),
            response_shape=str(response_shape or ""),
        )

    async def read_account_quota(self, account_ref: str) -> dict[str, Any]:
        account = self.accounts.by_ref(account_ref)
        if account is None:
            raise KeyError(account_ref)
        lease = await self._acquire_aux_binding(account_ref, "probe")
        if lease is None:
            raise RuntimeError("没有可用账号租约或出口")
        _gov_row, gov_lease_id, fencing_token, binding = lease
        try:
            if self._use_hatch_transport():
                client = HatchClient(
                    account, self.config, logger=self.logger, binding=binding
                )
                try:
                    usage = await client.read_quota()
                    self.governance.record_egress_result(
                        "muse.ai", binding.node_name, ok=True
                    )
                    self.vault.update(
                        account_ref,
                        week_quota=usage,
                        updated_at=int(time.time()),
                    )
                    return usage
                finally:
                    await client.close()
            page = await self.browser.new_page(account, binding=binding)
            try:
                muse = MusePage(page, self.config)
                usage = await muse.read_quota()
                self.governance.record_egress_result(
                    "muse.ai", binding.node_name, ok=True
                )
                self.vault.update(
                    account_ref,
                    week_quota=usage,
                    updated_at=int(time.time()),
                )
                return usage
            finally:
                await page.close()
        finally:
            await self._release_governance_binding(
                gov_lease_id, fencing_token, binding
            )

    async def renew_account(self, account_ref: str) -> dict[str, Any]:
        account = self.accounts.by_ref(account_ref)
        if account is None:
            raise KeyError(account_ref)
        lease = await self._acquire_aux_binding(account_ref, "probe")
        if lease is None:
            return {"ok": False, "status": 0, "message": "no_account_lease"}
        _gov_row, gov_lease_id, fencing_token, binding = lease
        try:
            if self._use_hatch_transport():
                client = HatchClient(
                    account, self.config, logger=self.logger, binding=binding
                )
                try:
                    result = await client.auth_check()
                    status = int(result.get("status") or (200 if result.get("ok") else 0))
                    if status in (401, 403):
                        self._handle_auth_suspect(
                            account,
                            bad_node=binding.node_name,
                            http_status=status,
                            response_shape="renew_auth",
                        )
                        return {"ok": False, "status": status}
                    if status != 200 or result.get("ok") is False:
                        return {"ok": False, "status": status}
                    cookies, cookies_exp, dirty = client.export_refreshed_cookies()
                    if dirty:
                        self._persist_hatch_cookies(account, cookies, cookies_exp)
                    self.governance.update_account_state(
                        account_ref,
                        last_active_at=time.time(),
                        auth_state="valid",
                        auth_fail_streak=0,
                        verify_attempts=0,
                    )
                    self.governance.record_egress_result(
                        "muse.ai", binding.node_name, ok=True
                    )
                    return {"ok": True, "transport": "hatch", "session": result}
                finally:
                    await client.close()
            page = await self.browser.new_page(account, binding=binding)
            try:
                response = await page.goto(
                    f"{self.config.muse_site}/api/session",
                    wait_until="domcontentloaded",
                    timeout=30_000,
                )
                status = response.status if response else 0
                if status == 200:
                    if self._context_stale(account_ref):
                        return {"ok": True, "skipped": "context_busy"}
                    stored = self._store_cookies(
                        account_ref, await page.context.cookies(), status="ready"
                    )
                    if stored is None:
                        raise RuntimeError("/api/session 200 但没有会话 cookie，未写回")
                    self.governance.record_egress_result(
                        "muse.ai", binding.node_name, ok=True
                    )
                    return stored
                if status in (401, 403):
                    self._handle_auth_suspect(
                        account,
                        bad_node=binding.node_name,
                        http_status=status,
                        response_shape="renew_auth",
                    )
                    return {"ok": False, "status": status}
                raise RuntimeError(f"/api/session HTTP {status}")
            finally:
                await page.close()
        finally:
            await self._release_governance_binding(
                gov_lease_id, fencing_token, binding
            )

    def _context_stale(self, account_ref: str) -> bool:
        """这个号的浏览器上下文早于最近一次导入（重登）：里面是旧 cookie。"""
        account = self.accounts.by_ref(account_ref) or {}
        created_at = getattr(self.browser, "context_created_at", None)
        created = float(created_at(account) or 0) if account and callable(created_at) else 0.0
        try:
            imported = float(account.get("imported_at") or 0)
        except (TypeError, ValueError):
            imported = 0.0
        return created > 0 and imported > created

    def _store_cookies(
        self, account_ref: str, cookies: list[dict[str, Any]], **extra: Any
    ) -> dict[str, Any] | None:
        """把浏览器里这个号的 Muse cookie 写回号库。

        同名 cookie 可能有 muse.ai 与 .muse.ai 两份，Muse 续期只更新其中一份：取到期最晚的那份。
        会话 cookie（到期 -1）不覆盖号库里已知的到期时刻。没有 hatch_sess 就不写，免得把好号写坏。
        """
        host = (urlsplit(self.config.muse_site).hostname or "").lower()

        def at(value: Any) -> int:
            try:
                return int(float(value or 0))
            except (TypeError, ValueError):
                return 0

        best: dict[str, dict[str, Any]] = {}
        for item in cookies or []:
            name = str(item.get("name") or "")
            domain = str(item.get("domain") or "").lstrip(".").lower()
            if not name or item.get("value") is None:
                continue
            if domain and domain != host and not domain.endswith("." + host) and not host.endswith("." + domain):
                continue
            previous = best.get(name)
            if previous is None or at(item.get("expires")) > at(previous.get("expires")):
                best[name] = item
        jar = {name: str(item["value"]) for name, item in best.items()}
        if not jar.get(SESSION_COOKIE):
            return None
        account = self.accounts.by_ref(account_ref) or {}
        known = account.get("cookies_exp") or {}
        expires: dict[str, int] = {}
        for name, item in best.items():
            fresh = at(item.get("expires"))
            if fresh > 0:
                expires[name] = fresh
            elif at(known.get(name)) > 0:
                expires[name] = at(known.get(name))
        self.redactor.add_cookies(jar)
        changes: dict[str, Any] = {
            "cookies": jar,
            "cookies_exp": expires,
            "renewable": has_renew_credential(jar),
            **extra,
        }
        session = session_expiry(expires)
        if session:
            changes["session_expires"] = session
        return self.vault.update(account_ref, **changes)

    async def _save_cookies_after_success(self, ctx: TaskContext) -> None:
        """交片后把 Muse 刚续过的 cookie 写回号库，容器重启不会退回旧 cookie。尽力而为，不影响已交的片。"""
        try:
            exporter = getattr(ctx.page, "export_refreshed_cookies", None)
            if callable(exporter):
                cookies, cookies_exp, dirty = exporter()
                if dirty:
                    self._persist_hatch_cookies(
                        ctx.account, cookies, cookies_exp
                    )
                return
            if self._context_stale(ctx.ref):
                # 出片途中号被重新导入：上下文里是旧 cookie，写回会盖掉新登录的。
                self.logger.info("cookies_not_saved", account_ref=ctx.ref, reason="reimported")
                return
            cookies = await self.browser.context_cookies(ctx.account)
            # 没写回也要记一行，不能装作写回了：交片时上下文本该开着、带着 hatch_sess
            if not cookies:
                self.logger.error("cookies_not_saved", account_ref=ctx.ref, reason="no_context")
            elif self._store_cookies(ctx.ref, cookies) is None:
                self.logger.error("cookies_not_saved", account_ref=ctx.ref, reason="no_session")
            else:
                self.logger.info("cookies_saved", account_ref=ctx.ref)
        except Exception as exc:  # noqa: BLE001 - 写回失败只记一行，片已经交了
            self.logger.error(
                "cookies_save_failed", account_ref=ctx.ref, error=type(exc).__name__
            )

    def _attachment_guide(self, input_items: list[dict[str, Any]]) -> str:
        """为多附件生成清晰的角色编号说明，与 Muse 网页上传顺序严格一致。"""
        counts = {"image": 0, "video": 0, "audio": 0, "doc": 0}
        label_prefix = {"image": "Image", "video": "Video", "audio": "Audio", "doc": "Document"}
        role_desc = {
            "first_frame": "作为视频第一帧（开头画面）",
            "last_frame": "作为视频最后一帧（结尾画面）",
            "reference_image": "作为参考图（保留人物、物体、风格或场景特征）",
            "reference_video": "作为参考视频（参考运镜、动作节奏或编辑内容）",
            "reference_audio": "作为参考音频（配音、对白音色或音效氛围）",
            "reference_doc": "作为参考文档",
        }
        lines: list[str] = []
        for item in sorted(input_items, key=lambda x: int(x.get("idx") or 0)):
            kind = str(item.get("kind") or "image")
            role = str(item.get("role") or "reference_image")
            if kind not in counts:
                kind = "image"
            counts[kind] += 1
            tag = f"{label_prefix[kind]} {counts[kind]}"
            desc = role_desc.get(role, "作为参考素材")
            lines.append(f"- {tag}：{desc}")
        return "\n".join(lines)

    def _task_prompt(self, task: dict[str, Any]) -> str:
        mode = str(task.get("mode") or "t2v")
        if mode == "remix":
            return self._remix_prompt(task)
        if mode == "edit":
            return self._edit_prompt(task)
        if mode == "extend":
            return self._extend_prompt(task)
        return self._build_prompt(task)

    def _uses_parent_thread(self, task: dict[str, Any]) -> bool:
        mode = str(task.get("mode") or "t2v")
        if mode == "remix":
            return True
        if mode == "edit":
            return bool(task.get("parent"))
        if mode == "extend":
            return str(task.get("extend_strategy") or "") == "thread"
        return False

    @staticmethod
    def _format_video_directives(task: dict[str, Any]) -> str:
        """可选导演级扩展指令（运镜 / 原生音画同步 / 风格与角色锁定），未传时保持旧行为零变化。"""
        parts: list[str] = []
        style_anchor = str(task.get("style_anchor") or "").strip().rstrip("。 ")
        camera_motion = str(task.get("camera_motion") or "").strip().rstrip("。 ")
        audio_prompt = str(task.get("audio_prompt") or "").strip().rstrip("。 ")
        if style_anchor:
            parts.append(f"视觉与主体锁定：{style_anchor}。")
        if camera_motion:
            parts.append(f"运镜控制：{camera_motion}。")
        if audio_prompt:
            parts.append(f"原生音画同步（环境音/音效/对白）：{audio_prompt}。")
        return ("\n" + "\n".join(parts)) if parts else ""

    def _build_prompt(self, task: dict[str, Any]) -> str:
        prompt = str(task.get("prompt") or "")
        ratio = str(task.get("ratio") or "16:9")
        seconds = int(task.get("seconds") or 5)
        mode = str(task.get("mode") or "t2v")
        input_items = list(task.get("inputs") or [])
        directives = self._format_video_directives(task)
        if mode == "fl2v":
            return (
                "我上传了两张同画幅图片：Image 1 是视频的第一帧（开头画面），"
                "Image 2 是视频的最后一帧（结尾画面）。"
                f"请生成一段从 Image 1 自然连续过渡到 Image 2 的视频：{prompt}{directives}\n\n"
                f"画面比例 {ratio}，时长 {seconds} 秒。{self.config.generation_prompt_suffix}"
            )
        if mode == "ref2v" and input_items:
            guide = self._attachment_guide(input_items)
            return (
                f"请严格按以下附件说明使用我上传的参考素材：\n{guide}\n\n"
                f"视频需求：{prompt}{directives}\n\n"
                f"画面比例 {ratio}，时长 {seconds} 秒。{self.config.generation_prompt_suffix}"
            )
        return (
            f"{prompt}{directives}\n\n"
            f"画面比例 {ratio}，时长 {seconds} 秒。{self.config.generation_prompt_suffix}"
        )

    def _remix_prompt(self, task: dict[str, Any]) -> str:
        prompt = str(task.get("prompt") or "")
        directives = self._format_video_directives(task)
        return (
            f"请在上面这个视频的基础上修改：{prompt}。{directives}"
            "直接生成视频，不要提问。"
        )

    def _extend_prompt(self, task: dict[str, Any]) -> str:
        prompt = str(task.get("prompt") or "")
        ratio = str(task.get("ratio") or "16:9")
        seconds = int(task.get("seconds") or 5)
        strategy = str(task.get("extend_strategy") or "thread")
        directives = self._format_video_directives(task)
        if strategy == "last_frame":
            input_items = list(task.get("inputs") or [])
            extra = ""
            if len(input_items) > 1:
                extra = "\n" + self._attachment_guide(input_items) + "\n"
            return (
                "我上传的 Image 1 是上一段视频的最后一帧，请以它为首帧，"
                f"自然延续动作、人物、光影和环境继续拍摄：{prompt}{extra}{directives}\n\n"
                f"画面比例 {ratio}，时长 {seconds} 秒。{self.config.generation_prompt_suffix}"
            )
        return (
            "请继续上面这段视频，从最后一帧自然接着拍，"
            f"保持人物、场景、光影、运镜和声音连续：{prompt}{directives}\n\n"
            f"生成一段 {seconds} 秒的延续视频，画面比例 {ratio}。直接生成视频，不要提问。"
        )

    def _edit_prompt(self, task: dict[str, Any]) -> str:
        prompt = str(task.get("prompt") or "")
        ratio = str(task.get("ratio") or "16:9")
        seconds = int(task.get("seconds") or 5)
        input_items = list(task.get("inputs") or [])
        directives = self._format_video_directives(task)
        guide = ""
        if input_items:
            guide = "\n同时参考以下上传素材：\n" + self._attachment_guide(input_items) + "\n"
        return (
            "请在上面这个视频的基础上进行编辑修改，保留未要求改动的主体、构图、光线和镜头语言："
            f"{prompt}{guide}{directives}\n\n"
            f"画面比例 {ratio}，时长 {seconds} 秒。直接输出修改后的新视频，不要提问。"
        )

    async def _upload_with_retry(
        self,
        job_id: str,
        kind: str,
        path: Path,
        lease_id: str,
        sha256: str,
        *,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        delays = list(self.config.upload_retry_delays)
        attempts = max(1, self.config.upload_max_attempts if max_attempts is None else int(max_attempts))
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                return await self.cloud.put_asset(
                    job_id, kind, path, lease_id, sha256
                )
            except CloudError as exc:
                if exc.status == 409:
                    raise
                last_error = exc
                if attempt + 1 >= attempts:
                    break
                delay = delays[min(attempt, len(delays) - 1)] if delays else 0
                self.logger.error(
                    "upload_retry",
                    job_id=job_id,
                    kind=kind,
                    attempt=attempt + 1,
                    delay=delay,
                    error=f"{type(exc).__name__}:{exc}",
                )
                await asyncio.sleep(delay)
            except Exception as exc:
                last_error = exc
                if attempt + 1 >= attempts:
                    break
                delay = delays[min(attempt, len(delays) - 1)] if delays else 0
                self.logger.error(
                    "upload_retry",
                    job_id=job_id,
                    kind=kind,
                    attempt=attempt + 1,
                    delay=delay,
                    error=f"{type(exc).__name__}:{exc}",
                )
                await asyncio.sleep(delay)
        raise MusePageError(f"上传 {kind} 失败: {last_error}")

    async def _mark_possibly_sent(
        self,
        job_id: str,
        lease_id: str,
        account_ref: str,
        thread_ref: str,
        sent_at: int,
        user_bubble_count: int,
        attachment_count: int,
    ) -> None:
        thread_ref = normalize_thread_ref(thread_ref)
        try:
            self.ledger.mark_submitted(job_id, thread_ref)
        except Exception as exc:
            self.logger.error(
                "ledger_mark_submitted_error",
                job_id=job_id,
                error=f"{type(exc).__name__}:{exc}",
            )
        self.heartbeat.update(
            job_id,
            stage="generating",
            account_ref=account_ref,
            thread_ref=thread_ref,
            submitted_at=int(sent_at),
            user_bubble_count=int(user_bubble_count),
            attachment_count=int(attachment_count),
        )
        try:
            await self.heartbeat.flush(job_id)
        except Exception as exc:
            self.logger.error(
                "possibly_sent_heartbeat_error",
                job_id=job_id,
                error=f"{type(exc).__name__}:{exc}",
            )

    async def _mark_ctx_possibly_sent(
        self,
        ctx: TaskContext,
        *,
        thread_ref: str = "",
        sent_at: int = 0,
    ) -> None:
        row = self.ledger.get(ctx.job_id) or {}
        used_ctx = bool(ctx.send_clicked)
        if ctx.main_user_bubble_count is not None:
            # 回答过通道追问时 ctx.user_bubble_count 指的是答复气泡，云端和账本只认主提示词气泡
            bubble_count = int(ctx.main_user_bubble_count)
        elif used_ctx:
            bubble_count = int(ctx.user_bubble_count)
        else:
            bubble_count = int(
                ctx.user_bubble_count or row.get("user_bubble_count") or 0
            )
        await self._mark_possibly_sent(
            ctx.job_id,
            ctx.lease_id,
            str(row.get("account_ref") or ctx.ref),
            thread_ref or ctx.thread_ref or str(row.get("thread_ref") or ""),
            int(sent_at or ctx.sent_at or row.get("sent_at") or 0),
            bubble_count,
            int(
                ctx.attachment_count
                if used_ctx
                else (ctx.attachment_count or row.get("attachment_count") or 0)
            ),
        )

    def _cleanup_task_dirs(self, job_id: str) -> None:
        if self._running_jobs.get(job_id) or self._active_tasks.get(job_id):
            return
        for name in ("downloads", "assets"):
            target = self.config.state_dir / name / job_id
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)

    def _archive_timestamp(self, path: Path) -> float:
        meta = path / "meta.json"
        if meta.is_file():
            try:
                raw = json.loads(meta.read_text(encoding="utf-8"))
                archived_at = float(raw.get("archived_at") or 0)
                if archived_at > 0:
                    return archived_at
            except (OSError, TypeError, ValueError):
                pass
        return float(path.stat().st_mtime)

    def _cleanup_archive(self) -> int:
        root = self.config.archive_dir
        if not root.exists():
            return 0
        cutoff = time.time() - max(0, int(self.config.archive_ttl_days)) * 86400
        removed = 0
        for path in list(root.glob("*/*/*")):
            if not path.is_dir():
                continue
            try:
                if self._archive_timestamp(path) < cutoff:
                    shutil.rmtree(path)
                    removed += 1
            except OSError:
                pass
        return removed

    def _cleanup_state(self) -> int:
        inflight = set(self._active_tasks.keys())
        inflight.update(self.heartbeat.states.keys())
        cutoff = time.time() - 86400
        removed = 0
        for name in ("downloads", "assets"):
            root = self.config.state_dir / name
            if not root.exists():
                continue
            for path in list(root.iterdir()):
                if not path.is_dir() or path.name in inflight:
                    continue
                try:
                    if path.stat().st_mtime < cutoff:
                        shutil.rmtree(path)
                        removed += 1
                except OSError:
                    pass
        return removed

    async def _maintenance_loop(self) -> None:
        while not self._stop.is_set():
            self._cleanup_archive()
            self._cleanup_state()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=3600.0)
            except asyncio.TimeoutError:
                pass

    async def run_keepalive_once(self, *, jitter_max: float = 0.0) -> dict[str, int]:
        stats = {
            "checked": 0,
            "ok": 0,
            "auth_suspect": 0,
            "vm_unavailable": 0,
            "transport": 0,
            "errors": 0,
            "cookies_written": 0,
        }
        if not self._use_hatch_transport():
            return stats

        self.governance.sync_accounts(self.accounts.accounts())
        try:
            constants = get_rule_engine().current().constants
        except Exception:
            constants = {
                "keepalive_ahead_s": 86400,
                "keepalive_idle_s": 21600,
            }
        constants = {**RULE_CONSTANT_DEFAULTS, **constants}
        hints = self.governance.pop_cookie_refresh_hints()
        candidates = self.governance.list_keepalive_candidates(
            expire_ahead_seconds=float(constants["keepalive_ahead_s"]),
            idle_seconds=float(constants["keepalive_idle_s"]),
        )
        refs: list[str] = []
        seen: set[str] = set()
        for item in [*hints, *candidates]:
            ref = str(item.get("account_ref") or "")
            if ref and ref not in seen:
                seen.add(ref)
                refs.append(ref)
        if not refs:
            return stats

        sem = asyncio.Semaphore(2)

        async def _one(ref: str) -> None:
            account = self.accounts.by_ref(ref)
            if account is None:
                return
            async with sem:
                if jitter_max > 0:
                    await asyncio.sleep(random.uniform(0.0, float(jitter_max)))
                lease = await self._acquire_aux_binding(
                    ref, "keepalive", allow_resume_full=True
                )
                if lease is None:
                    return
                _gov_row, gov_lease_id, fencing_token, binding = lease
                client: HatchClient | None = None
                try:
                    stats["checked"] += 1
                    client = HatchClient(
                        account,
                        self.config,
                        logger=self.logger,
                        binding=binding,
                    )
                    result = await client.auth_check()
                    status = int(
                        result.get("status")
                        or (200 if result.get("ok") is not False else 0)
                    )
                    if status in (401, 403):
                        stats["auth_suspect"] += 1
                        is_cp = bool(result.get("checkpoint_required")) or (
                            str(result.get("error_type") or "").strip().lower()
                            == "checkpointrequired"
                        )
                        self._handle_auth_suspect(
                            account,
                            bad_node=binding.node_name,
                            http_status=status,
                            response_shape=(
                                "checkpoint_required" if is_cp else "keepalive_auth"
                            ),
                        )
                        return
                    if status != 200 or result.get("ok") is False:
                        stats["errors"] += 1
                        self._record_egress_failure(
                            binding, f"keepalive_http_{status}"
                        )
                        return

                    try:
                        await client.read_session_info()
                    except HatchError as exc:
                        session_status = int(exc.status or 0)
                        if session_status in (401, 403):
                            stats["auth_suspect"] += 1
                            self._handle_auth_suspect(
                                account,
                                bad_node=binding.node_name,
                                http_status=session_status,
                                response_shape="keepalive_session",
                            )
                            return
                        self.logger.info(
                            "keepalive_session_info_failed",
                            account_ref=ref,
                            status=session_status,
                        )
                    except Exception as exc:  # noqa: BLE001 - session 信息只是顺手刷新
                        self.logger.info(
                            "keepalive_session_info_failed",
                            account_ref=ref,
                            error_type=type(exc).__name__,
                        )

                    stats["ok"] += 1
                    cookies, cookies_exp, dirty = client.export_refreshed_cookies()
                    saved = False
                    if dirty:
                        saved = self._persist_hatch_cookies(
                            account, cookies, cookies_exp
                        )
                        if saved:
                            stats["cookies_written"] += 1
                    updates: dict[str, Any] = {
                        "last_keepalive_at": time.time()
                    }
                    if saved:
                        expires = session_expiry(cookies_exp)
                        if expires > 0:
                            updates["session_expires"] = expires
                    self.governance.update_account_state(ref, **updates)
                    self.governance.record_egress_result(
                        "muse.ai", binding.node_name, ok=True
                    )
                    self._auto_pin_egress_if_unpinned(ref, binding)
                except HatchVmUnavailableError as exc:
                    stats["vm_unavailable"] += 1
                    self._record_egress_failure(binding, f"vm_unavailable:{exc}")
                except HatchError as exc:
                    status = int(exc.status or 0)
                    if status in (401, 403):
                        stats["auth_suspect"] += 1
                        self._handle_auth_suspect(
                            account,
                            bad_node=binding.node_name,
                            http_status=status,
                            response_shape="keepalive_auth",
                        )
                    elif status == 503 or "vm" in str(exc).lower():
                        stats["vm_unavailable"] += 1
                        self._record_egress_failure(binding, f"vm_unavailable:{exc}")
                    else:
                        stats["errors"] += 1
                        self._record_egress_failure(binding, f"hatch_http_{status}")
                except Exception as exc:
                    transport = is_transport_error(exc) or isinstance(
                        exc, (TimeoutError, OSError, ConnectionError)
                    )
                    if transport:
                        stats["transport"] += 1
                    else:
                        stats["errors"] += 1
                    self._record_egress_failure(
                        binding,
                        f"keepalive:{type(exc).__name__}",
                        cooldown_seconds=min(
                            float(constants["egress_bad_node_s"]),
                            float(self.config.egress_retry_seconds),
                        ),
                    )
                finally:
                    if client is not None:
                        try:
                            await client.close()
                        except Exception:
                            pass
                    await self._release_governance_binding(
                        gov_lease_id, fencing_token, binding
                    )

        await asyncio.gather(*(_one(ref) for ref in refs))
        self.logger.info("keepalive_done", **stats)
        return stats

    async def verify_suspect_account(
        self,
        account_ref: str,
        *,
        exclude_node: str = "",
    ) -> str:
        self.governance.sync_accounts(self.accounts.accounts())
        account = self.accounts.by_ref(account_ref)
        row = self.governance.get_account(account_ref) or {}
        current = str(row.get("auth_state") or "verifying")
        if account is None:
            return current
        lease = await self._acquire_aux_binding(
            account_ref,
            "probe",
            exclude_nodes={exclude_node} if exclude_node else None,
            allow_resume_full=True,
        )
        if lease is None:
            return current
        _gov_row, gov_lease_id, fencing_token, binding = lease
        client: HatchClient | None = None
        try:
            client = HatchClient(
                account,
                self.config,
                logger=self.logger,
                binding=binding,
            )
            try:
                result = await client.auth_check()
            except HatchError as exc:
                status = int(exc.status or 0)
                if status not in (401, 403):
                    self._record_egress_failure(binding, f"verify_http_{status}")
                    return current or "verifying"
                result = {"ok": False, "status": status}
            status = int(
                result.get("status")
                or (200 if result.get("ok") is not False else 0)
            )
            if status == 200 and result.get("ok") is not False:
                self.governance.update_account_state(
                    account_ref,
                    auth_state="valid",
                    auth_fail_streak=0,
                    verify_attempts=0,
                    last_error_class="",
                    last_error_msg="",
                )
                if exclude_node:
                    self.governance.record_egress_result(
                        "muse.ai",
                        exclude_node,
                        ok=False,
                        error="auth_suspect_other_node",
                    )
                self.governance.record_egress_result(
                    "muse.ai", binding.node_name, ok=True
                )
                return "valid"
            if status not in (401, 403):
                self._record_egress_failure(binding, f"verify_http_{status}")
                return current or "verifying"

            latest = self.governance.get_account(account_ref) or row
            streak = int(latest.get("auth_fail_streak") or 0) + 1
            attempts = int(latest.get("verify_attempts") or 0) + 1
            is_checkpoint = bool(result.get("checkpoint_required")) or (
                str(result.get("error_type") or "").strip().lower()
                == "checkpointrequired"
            )
            if is_checkpoint:
                applied = self.governance.update_account_state(
                    account_ref,
                    auth_state="need_human",
                    auth_fail_streak=streak,
                    verify_attempts=attempts,
                    last_error_class="checkpoint_required",
                    last_error_msg=(
                        f"bad_node={exclude_node or binding.node_name}"
                    ),
                    respect_drift_freeze=False,
                )
                if applied:
                    self.vault.update(
                        account_ref,
                        status="relogin",
                        last_error="checkpoint_required",
                        updated_at=int(time.time()),
                    )
                return "need_human" if applied else "verifying"

            self.drift_guard.record_event(
                account_ref=account_ref,
                node_name=binding.node_name,
                provider="muse",
                target_domain="muse.ai",
                semantic_code="auth_failed",
                response_shape="auth_check",
                http_status=status,
                headers={},
                body_snippet="",
            )
            if self.drift_guard.is_frozen():
                self.governance.update_account_state(
                    account_ref,
                    verify_attempts=attempts,
                    auth_fail_streak=streak,
                )
                return "verifying"
            source_ok, _reason = validate_relogin_source(
                account.get("relogin_source")
            )
            target = "recovering" if source_ok else "need_human"
            applied = self.governance.update_account_state(
                account_ref,
                auth_state=target,
                auth_fail_streak=streak,
                verify_attempts=attempts,
                last_error_class="auth_failed",
                last_error_msg=(
                    f"bad_node={exclude_node or binding.node_name}"
                ),
            )
            if applied and target == "need_human":
                self.vault.update(
                    account_ref,
                    status="relogin",
                    last_error="auth_failed",
                    updated_at=int(time.time()),
                )
            return target if applied else "verifying"
        except Exception as exc:
            if is_transport_error(exc) or isinstance(
                exc, (TimeoutError, OSError, ConnectionError)
            ):
                self._record_egress_failure(
                    binding, f"verify:{type(exc).__name__}"
                )
            self.logger.info(
                "verify_suspect_error",
                account_ref=account_ref,
                error_type=type(exc).__name__,
            )
            return current or "verifying"
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception:
                    pass
            await self._release_governance_binding(
                gov_lease_id, fencing_token, binding
            )

    async def run_relogin_once(self) -> dict[str, int]:
        stats = {
            "checked": 0,
            "ok": 0,
            "need_human": 0,
            "invalid_source": 0,
            "retryable_error": 0,
            "skipped": 0,
        }
        self.governance.sync_accounts(self.accounts.accounts())
        try:
            constants = get_rule_engine().current().constants
            max_attempts = int(constants["relogin_max_attempts_24h"])
        except Exception:
            max_attempts = 2
        candidates = self.governance.list_recovering_candidates(
            max_attempts_24h=max_attempts
        )
        for row in candidates:
            ref = str(row.get("account_ref") or "")
            account = self.accounts.by_ref(ref)
            if not ref or account is None:
                stats["skipped"] += 1
                continue
            lease = await self._acquire_aux_binding(
                ref,
                "probe",
                allow_resume_full=True,
                ttl_seconds=float(self.relogin_adapter.timeout_seconds) + 60.0,
            )
            if lease is None:
                stats["skipped"] += 1
                continue
            _gov_row, gov_lease_id, fencing_token, binding = lease
            try:
                stats["checked"] += 1
                result = await self.relogin_adapter.relogin(
                    ref,
                    account.get("relogin_source"),
                    proxy_url=binding.proxy_url,
                )
                status = str(getattr(result, "status", "") or "")
                if status == "ok":
                    cookies = dict(getattr(result, "cookies", {}) or {})
                    cookies_exp = dict(getattr(result, "cookies_exp", {}) or {})
                    self.redactor.add_cookies(cookies)
                    now = int(time.time())
                    imported_at = max(
                        now, int(account.get("imported_at") or 0) + 1
                    )
                    expires = session_expiry(cookies_exp)
                    self.vault.update(
                        ref,
                        cookies=cookies,
                        cookies_exp=cookies_exp,
                        session_expires=expires,
                        renewable=has_renew_credential(cookies),
                        imported_at=imported_at,
                        status="ready",
                        last_error="",
                        updated_at=now,
                    )
                    self.governance.update_account_state(
                        ref,
                        auth_state="valid",
                        auth_fail_streak=0,
                        verify_attempts=0,
                        relogin_attempts_24h=0,
                        last_error_class="",
                        last_error_msg="",
                        session_expires=expires,
                    )
                    stats["ok"] += 1
                elif status in ("need_human", "invalid_source"):
                    reason = str(getattr(result, "reason", "") or status)[:300]
                    applied = self.governance.update_account_state(
                        ref,
                        auth_state="need_human",
                        last_error_class=status,
                        last_error_msg=reason,
                    )
                    if applied:
                        self.vault.update(
                            ref,
                            status="relogin",
                            last_error=reason,
                            updated_at=int(time.time()),
                        )
                    stats[status] += 1
                else:
                    reason = str(getattr(result, "reason", "") or status)[:300]
                    now = float(time.time())
                    self.governance.update_account_state(
                        ref,
                        auth_state="recovering",
                        relogin_attempts_24h=int(
                            row.get("relogin_attempts_24h") or 0
                        )
                        + 1,
                        last_relogin_attempt_at=now,
                        last_error_class="relogin_retryable",
                        last_error_msg=reason,
                    )
                    stats["retryable_error"] += 1
            except Exception as exc:
                stats["retryable_error"] += 1
                self.governance.update_account_state(
                    ref,
                    auth_state="recovering",
                    relogin_attempts_24h=int(
                        row.get("relogin_attempts_24h") or 0
                    )
                    + 1,
                    last_relogin_attempt_at=time.time(),
                    last_error_class="relogin_exception",
                    last_error_msg=type(exc).__name__,
                )
                self.logger.error(
                    "relogin_error",
                    account_ref=ref,
                    error_type=type(exc).__name__,
                )
            finally:
                await self._release_governance_binding(
                    gov_lease_id, fencing_token, binding
                )
        self.logger.info("relogin_done", **stats)
        return stats

    async def run_contract_canary_once(self) -> dict[str, Any]:
        return await self.contract_canary.run_once()

    async def run_drift_canary_once(self) -> bool:
        if not self.drift_guard.is_frozen():
            return False
        state = self.drift_guard.state()
        freeze_epoch = int(state.get("freeze_epoch") or 0)
        already_ok = {
            str(node) for node in state.get("canary_ok_nodes") or [] if str(node)
        }
        for row in self.governance.list_accounts():
            if str(row.get("auth_state") or "") != "valid":
                continue
            ref = str(row.get("account_ref") or "")
            account = self.accounts.by_ref(ref)
            if not ref or account is None:
                continue
            acquired = self._acquire_specific_lease(
                ref, "probe", allow_resume_full=True
            )
            if acquired is None:
                continue
            _gov_row, gov_lease_id, fencing_token, _tier = acquired
            binding: LeaseBinding | None = None
            client: HatchClient | None = None
            try:
                binding = await self.egress_arbiter.acquire_binding(
                    dict(row),
                    lease_id=gov_lease_id,
                    consumer="probe",
                    fencing_token=fencing_token,
                    expires_at=time.time() + float(self.config.lease_seconds),
                    candidate_nodes=self._node_list or None,
                    exclude_nodes=already_ok or None,
                )
                client = HatchClient(
                    account,
                    self.config,
                    logger=self.logger,
                    binding=binding,
                )
                result = await client.probe_health()
                if result.get("ok") and binding.node_name:
                    recorded = self.drift_guard.record_canary_success(
                        binding.node_name, freeze_epoch
                    )
                    return bool(
                        recorded.get("accepted")
                        or recorded.get("unfrozen")
                    )
                self._record_egress_failure(
                    binding,
                    f"canary_{result.get('reason') or 'failed'}",
                )
                return False
            except Exception as exc:
                if binding is not None:
                    self._record_egress_failure(
                        binding, f"canary:{type(exc).__name__}"
                    )
                self.logger.info(
                    "drift_canary_error",
                    account_ref=ref,
                    error_type=type(exc).__name__,
                )
            finally:
                if client is not None:
                    try:
                        await client.close()
                    except Exception:
                        pass
                await self._release_governance_binding(
                    gov_lease_id, fencing_token, binding
                )
        return False

    async def _governance_loop(self) -> None:
        keep_interval = max(0.0, float(self.config.keepalive_interval))
        relogin_interval = max(0.0, float(self.config.relogin_interval))
        canary_interval = max(
            0.0, float(self.config.contract_canary_interval)
        )
        now = time.monotonic()
        next_keepalive = now + (keep_interval if keep_interval > 0 else 0.0)
        next_relogin = now + (relogin_interval if relogin_interval > 0 else 0.0)
        next_canary = now + (canary_interval if canary_interval > 0 else 0.0)
        while not self._stop.is_set():
            try:
                frozen_now = self.drift_guard.is_frozen()
                for row in self.governance.list_accounts():
                    if str(row.get("auth_state") or "") != "verifying":
                        continue
                    # 冻结期内已完成过一次跨节点核验的账号暂缓重测，避免每分钟刷漂移时间锁死解冻窗口
                    if frozen_now and int(row.get("verify_attempts") or 0) >= 2:
                        continue
                    ref = str(row.get("account_ref") or "")
                    message = str(row.get("last_error_msg") or "")
                    bad_node = (
                        message.split("=", 1)[1].strip()
                        if message.startswith("bad_node=")
                        else ""
                    )
                    await self.verify_suspect_account(
                        ref, exclude_node=bad_node
                    )

                now = time.monotonic()
                if now >= next_keepalive:
                    jitter = min(30.0, keep_interval * 0.05) if keep_interval > 0 else 0.0
                    await self.run_keepalive_once(jitter_max=jitter)
                    next_keepalive = time.monotonic() + (
                        keep_interval if keep_interval > 0 else 1.0
                    )
                if time.monotonic() >= next_relogin:
                    await self.run_relogin_once()
                    next_relogin = time.monotonic() + (
                        relogin_interval if relogin_interval > 0 else 1.0
                    )
                if canary_interval > 0 and time.monotonic() >= next_canary:
                    next_canary = time.monotonic() + canary_interval
                    await self.run_contract_canary_once()
                await self.run_drift_canary_once()
            except Exception as exc:
                self.logger.error(
                    "governance_loop_error",
                    error_type=type(exc).__name__,
                )
            waits = [
                max(0.0, next_keepalive - time.monotonic()),
                max(0.0, next_relogin - time.monotonic()),
                60.0,
            ]
            if canary_interval > 0:
                waits.append(max(0.0, next_canary - time.monotonic()))
            try:
                await asyncio.wait_for(
                    self._stop.wait(),
                    timeout=max(0.05, min(waits)),
                )
            except asyncio.TimeoutError:
                pass

    async def _fail_task(
        self,
        job_id: str,
        lease_id: str,
        reason: str,
        *,
        retry_after: int | None = None,
        message: str = "",
    ) -> dict[str, Any] | None:
        if reason not in FAIL_REASONS:
            reason = "unknown"
        payload: dict[str, Any] = {
            "lease_id": lease_id,
            "reason": reason,
            "message": message,
        }
        meta = self._claim_meta.get(str(job_id)) or {}
        if meta.get("fencing_token") is not None:
            payload["fencing_token"] = int(meta["fencing_token"])
        if meta.get("state_version") is not None:
            payload["expected_state_version"] = int(meta["state_version"])
        if retry_after is not None:
            payload["retry_after"] = int(retry_after)
        try:
            return await self.cloud.fail(job_id, payload)
        except CloudError as exc:
            self.logger.error(
                "fail_report_error",
                job_id=job_id,
                reason=reason,
                error=f"{type(exc).__name__}:{exc}",
            )
            return None

    def _classify_observation(self, observation: PageObservation) -> Classification:
        return classify_observation(observation)

    def _classify_for_task(
        self,
        ctx: TaskContext,
        observation: PageObservation,
    ) -> Classification:
        return classify_observation(
            observation,
            ctx.prompt or None,
            baseline_media_names=ctx.baseline_media_names,
            exclude_media_names=ctx.exclude_media_names,
            baseline_attachment_count=ctx.baseline_attachment_count,
            user_bubble_count=ctx.user_bubble_count,
            followup=ctx.followup_prompt,
        )

    def _cancel_requested(self, job_id: str, state: Any) -> bool:
        live = self.heartbeat.states.get(job_id)
        return bool(
            getattr(state, "cancel_requested", False)
            or getattr(live, "cancel_requested", False)
            or getattr(state, "lease_lost", False)
            or getattr(live, "lease_lost", False)
        )

    async def _handle_cancelled(
        self, job_id: str, lease_id: str, state: Any, message: str = "cancelled"
    ) -> None:
        live = self.heartbeat.states.get(job_id)
        lease_lost = bool(
            getattr(state, "lease_lost", False) or getattr(live, "lease_lost", False)
        )
        explicit_cancel = bool(
            getattr(state, "cancel_requested", False)
            or getattr(live, "cancel_requested", False)
        )
        if lease_lost and not explicit_cancel:
            self.logger.info("task_aborted_lease_lost", job_id=job_id, lease_id=lease_id)
            return
        await self._fail_task(job_id, lease_id, "cancelled", message=message)

    async def _process_task(
        self,
        task: dict[str, Any],
        lease_id: str,
        account: dict[str, Any],
        *,
        gov_lease_id: str = "",
        fencing_token: int = 0,
        binding: LeaseBinding | None = None,
        account_lease_token: str = "",
    ) -> None:
        job_id = str(task.get("id"))
        ref = str(account["account_ref"])
        current = asyncio.current_task()
        run_token: Any = current if current is not None else object()
        self._running_jobs.setdefault(job_id, set()).add(run_token)
        page_obj: Any = None
        muse_page: Any = None
        try:
            if self._use_hatch_transport():
                muse_page = HatchPage(
                    account,
                    self.config,
                    logger=self.logger,
                    binding=binding,
                )
            else:
                try:
                    if binding is not None:
                        page_obj = await self.browser.new_page(
                            account, binding=binding
                        )
                    else:
                        page_obj = await self.browser.new_page(account)
                except Exception as exc:
                    self.logger.error(
                        "page_open_failed",
                        account_ref=ref,
                        error_type=type(exc).__name__,
                    )
                    if isinstance(exc, BrowserSlotError):
                        self.accounts.mark_error(ref, "no_slot", status="disabled")
                    elif is_transport_error(exc):
                        self._record_egress_failure(
                            binding,
                            f"page_open_failed:{type(exc).__name__}",
                        )
                    self.accounts.cooldown(ref, 300.0)
                    await self._fail_task(
                        job_id,
                        lease_id,
                        "released",
                        retry_after=30,
                        message=(
                            "egress_transport_retry"
                            if is_transport_error(exc)
                            else "page_open_failed"
                        ),
                    )
                    return
                muse_page = MusePage(page_obj, self.config)
            setattr(muse_page, "logger", self.logger)
            ctx = TaskContext(
                task=task,
                lease_id=lease_id,
                account=account,
                page=muse_page,
                gov_lease_id=gov_lease_id,
                fencing_token=fencing_token,
                binding=binding,
            )
            state = self.heartbeat.start(
                job_id=job_id,
                lease_id=lease_id,
                account_ref=ref,
                prompt_sha256=str(task.get("prompt_sha256") or ""),
                stage="accepted",
                gov_lease_id=gov_lease_id,
                fencing_token=fencing_token,
            )
            await self.heartbeat.flush(job_id)
            try:
                await self._run_task(ctx, state)
            except MuseNotSent as exc:
                if ctx.main_sent:
                    # 主提示词早已发出，这次没发出去的只是补发的通道答复：整单仍按可能已发出上报，
                    # 保留续跑信息回原对话，绝不换号重发主提示词。
                    await self._mark_ctx_possibly_sent(ctx)
                    await self._fail_task(
                        job_id, lease_id, "unknown", message=str(exc)
                    )
                else:
                    # 主提示词的 MuseNotSent 只有两种来源：点击之前就失败；或点击后 60 秒铁证没发出
                    # （没有本单气泡、输入框仍是完整提示词、新对话地址仍是 /thread/new 或旧对话气泡数没变）。
                    # 两种都确定上游没收到，按 not_sent 换号重来（契约 O27⑤）。
                    # 点击后的其他异常不走这里，仍按"可能已发出"上报。
                    if is_transport_error(exc):
                        self._record_egress_failure(
                            binding,
                            f"muse_not_sent:{type(exc).__name__}",
                        )
                    self.accounts.cooldown(ref, 120.0)
                    self.ledger.mark_not_sent(job_id)
                    await self._fail_task(
                        job_id, lease_id, "not_sent", message=str(exc)
                    )
            except MuseSendUnconfirmed as exc:
                await self._mark_possibly_sent(
                    job_id,
                    lease_id,
                    ref,
                    exc.thread_ref or ctx.thread_ref,
                    ctx.sent_at,
                    (
                        ctx.main_user_bubble_count
                        if ctx.main_user_bubble_count is not None
                        else ctx.user_bubble_count
                    ),
                    ctx.attachment_count,
                )
                await self._fail_task(
                    job_id,
                    lease_id,
                    "unknown",
                    message="发送未确认，回原对话核对",
                )
            except MuseCancelled as exc:
                await self._handle_cancelled(job_id, lease_id, state, str(exc))
            except MuseAuthRedirect as exc:
                self._handle_auth_suspect(
                    account,
                    bad_node=binding.node_name if binding is not None else "",
                    http_status=401,
                    response_shape="auth_redirect",
                )
                self.ledger.mark_not_sent(job_id)
                await self._fail_task(
                    job_id, lease_id, "auth_redirect", message=str(exc)
                )
            except HatchBootstrapSchemaError as exc:
                self._record_bootstrap_schema_drift(
                    exc,
                    account_ref=ref,
                    binding=binding,
                )
                self.accounts.cooldown(ref, 120.0)
                self.ledger.mark_not_sent(job_id)
                await self._fail_task(
                    job_id,
                    lease_id,
                    "not_sent",
                    retry_after=60,
                    message="bootstrap_incomplete",
                )
            except MuseVmUnavailable as exc:
                self.logger.info(
                    "task_vm_unavailable",
                    job_id=job_id,
                    account_ref=ref,
                    error=str(exc),
                )
                self.accounts.cooldown(
                    ref, float(self._rule_constants()["vm_unavailable_s"])
                )
                self.ledger.mark_not_sent(job_id)
                self._record_egress_failure(
                    binding,
                    "hatch_vm_unavailable",
                    cooldown_seconds=float(
                        self._rule_constants()["egress_bad_node_s"]
                    ),
                )
                await self._fail_task(
                    job_id,
                    lease_id,
                    "upstream_busy",
                    retry_after=15,
                    message=str(exc),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                schema_exc: HatchBootstrapSchemaError | None = None
                current: BaseException | None = exc
                seen: set[int] = set()
                while current is not None and id(current) not in seen:
                    seen.add(id(current))
                    if isinstance(current, HatchBootstrapSchemaError):
                        schema_exc = current
                        break
                    current = current.__cause__ or current.__context__
                if schema_exc is not None:
                    self._record_bootstrap_schema_drift(
                        schema_exc,
                        account_ref=ref,
                        binding=binding,
                    )
                self.logger.error(
                    "task_error",
                    job_id=job_id,
                    account_ref=ref,
                    error=f"{type(exc).__name__}:{exc}",
                )
                transport = is_transport_error(exc)
                auth_redirect = (
                    isinstance(exc, (MuseAuthRedirect, MusePageError))
                    and (
                        "auth.meta.com" in str(exc)
                        or ('"visible": 0' in str(exc) and '"candidates": 0' in str(exc))
                    )
                    and not ctx.send_clicked
                    and not ctx.main_sent
                )
                row = self.ledger.get(job_id)
                possibly_sent = bool(
                    ctx.send_clicked
                    or ctx.main_sent
                    or (
                        row
                        and row.get("send_state") in ("pending", "submitted")
                    )
                )
                if transport:
                    self._record_egress_failure(
                        binding,
                        f"task_transport:{type(exc).__name__}",
                    )
                    self.accounts.cooldown(ref, 120.0)
                if auth_redirect:
                    self._handle_auth_suspect(
                        account,
                        bad_node=(
                            binding.node_name if binding is not None else ""
                        ),
                        http_status=401,
                        response_shape="auth_redirect",
                    )
                    self.ledger.mark_not_sent(job_id)
                    await self._fail_task(
                        job_id,
                        lease_id,
                        "auth_redirect",
                        message=str(exc),
                    )
                elif not possibly_sent:
                    self.accounts.cooldown(ref, 120.0)
                    self.ledger.mark_not_sent(job_id)
                    await self._fail_task(
                        job_id,
                        lease_id,
                        "not_sent",
                        message=(
                            f"egress_transport:{type(exc).__name__}:{exc}"
                            if transport
                            else f"pre_send:{type(exc).__name__}:{exc}"
                        ),
                    )
                else:
                    if isinstance(exc, MusePageError) and "timed out" in str(exc).lower():
                        self.accounts.cooldown(ref, 600.0)
                    if possibly_sent:
                        await self._mark_ctx_possibly_sent(
                            ctx,
                            thread_ref=normalize_thread_ref(
                                getattr(exc, "thread_ref", "")
                            ),
                        )
                    await self._fail_task(
                        job_id,
                        lease_id,
                        "unknown",
                        message=f"{type(exc).__name__}:{exc}",
                    )
        finally:
            await self.heartbeat.stop(job_id)
            if muse_page is not None and page_obj is None:
                try:
                    await muse_page.close()
                except Exception:
                    pass
            elif page_obj is not None:
                try:
                    await page_obj.close()
                except Exception:
                    pass
            await self._release_governance_binding(
                gov_lease_id, fencing_token, binding
            )
            self.accounts.release(ref, token=account_lease_token or None)
            runs = self._running_jobs.get(job_id)
            if runs is not None:
                runs.discard(run_token)
                if not runs:
                    self._running_jobs.pop(job_id, None)
            if self._active_tasks.get(job_id) is run_token:
                self._active_tasks.pop(job_id, None)
            self._active_kinds.pop(job_id, None)
            self._claim_meta.pop(job_id, None)
            if not self._running_jobs.get(job_id) and not self._active_tasks.get(job_id):
                self._cleanup_task_dirs(job_id)
            await self._report_pool_safely()

    async def _run_task(self, ctx: TaskContext, state: Any) -> None:
        task = ctx.task
        resume = task.get("resume") or {}
        if resume:
            await self._run_resume(ctx, state, resume)
            return
        previous = self.ledger.get(ctx.job_id)
        if previous and previous.get("send_state") in ("pending", "submitted"):
            prior_account = str(previous.get("account_ref") or "")
            prior_thread = normalize_thread_ref(str(previous.get("thread_ref") or ""))
            prior_sent_at = int(previous.get("sent_at") or 0)
            if (
                not prior_thread
                and (not prior_account or prior_account == ctx.ref)
                and hasattr(ctx.page, "find_pending_thread")
            ):
                recovered = await ctx.page.find_pending_thread(
                    self._task_prompt(task), since_at=prior_sent_at
                )
                prior_thread = normalize_thread_ref(recovered)
                if not prior_thread:
                    raise MuseNotSent("上次发送未落地，核对无对应对话")
            await self._mark_possibly_sent(
                ctx.job_id,
                ctx.lease_id,
                prior_account or ctx.ref,
                prior_thread,
                prior_sent_at,
                int(previous.get("user_bubble_count") or 0),
                int(previous.get("attachment_count") or 0),
            )
            await self._fail_task(
                ctx.job_id,
                ctx.lease_id,
                "unknown",
                message="上次发送未确认，回原对话核对",
            )
            return
        mode = str(task.get("mode") or "t2v")
        parent = task.get("parent") or {}
        input_items = list(task.get("inputs") or [])
        input_paths: list[Path] = []
        if input_items:
            dl_dir = self.config.state_dir / "downloads" / ctx.job_id
            dl_dir.mkdir(parents=True, exist_ok=True)
            for item in sorted(input_items, key=lambda x: int(x.get("idx") or 0)):
                url = str(item.get("url") or "")
                if not url:
                    continue
                ext = str(item.get("ext") or ".bin").lower()
                if not ext.startswith("."):
                    ext = "." + ext
                target_file = dl_dir / f"input-{int(item.get('idx') or 0)}{ext}"
                raw = await self.cloud.get_input_url(url, ctx.lease_id)
                target_file.write_bytes(raw)
                input_paths.append(target_file)
        elif mode == "i2v":
            input_url = str(task.get("input_url") or "")
            if not input_url:
                raise MusePageError("图生任务缺少 input_url")
            raw = await self.cloud.get_input_url(input_url, ctx.lease_id)
            single = (
                self.config.state_dir / "downloads" / ctx.job_id / "input-0.jpg"
            )
            single.parent.mkdir(parents=True, exist_ok=True)
            single.write_bytes(raw)
            input_paths.append(single)
        if self._uses_parent_thread(task):
            if not parent.get("account_ref") or not parent.get("thread_ref"):
                await self._fail_task(
                    ctx.job_id,
                    ctx.lease_id,
                    "released",
                    retry_after=30,
                    message="同对话续接/改片缺少父对话",
                )
                return
            if ctx.ref != str(parent.get("account_ref")):
                await self._fail_task(
                    ctx.job_id,
                    ctx.lease_id,
                    "released",
                    retry_after=30,
                    message="同对话续接/改片必须使用原账号",
                )
                return
            prompt = self._task_prompt(task)
            initial_thread = normalize_thread_ref(str(parent.get("thread_ref") or ""))
            ctx.exclude_media_names = [
                str(parent.get("media_name") or "")
            ] if parent.get("media_name") else []
        else:
            prompt = self._task_prompt(task)
            initial_thread = ""
        ctx.prompt = prompt
        prepared = await ctx.page.prepare_submission(
            prompt,
            thread_ref=initial_thread,
            input_path=input_paths[0] if len(input_paths) == 1 else None,
            input_paths=input_paths if len(input_paths) > 1 else None,
            existing_thread=bool(initial_thread),
        )
        ctx.prompt_sha256 = prepared.prompt_sha256
        ctx.user_bubble_count = prepared.user_bubble_count
        ctx.attachment_count = prepared.attachment_count
        ctx.baseline_media_names = list(prepared.baseline_media_names)
        ctx.baseline_attachment_count = prepared.attachment_count
        ctx.sent_at = int(prepared.prepared_at)
        self.ledger.begin_send(
            ctx.job_id,
            lease_id=ctx.lease_id,
            account_ref=ctx.ref,
            prompt_sha256=prepared.prompt_sha256,
            input_sha256=str(task.get("prompt_sha256") or ""),
            sent_at=prepared.prepared_at,
            user_bubble_count=prepared.user_bubble_count,
            attachment_count=prepared.attachment_count,
            thread_ref=initial_thread,
            baseline_media_names=prepared.baseline_media_names,
        )
        try:
            confirmed = await ctx.page.send_prepared(
                prepared,
                cancel_check=lambda: self._cancel_requested(ctx.job_id, state),
            )
            ctx.send_clicked = True
        except MuseNotSent:
            raise
        except MuseSendUnconfirmed as exc:
            await self._mark_possibly_sent(
                ctx.job_id,
                ctx.lease_id,
                ctx.ref,
                exc.thread_ref,
                prepared.prepared_at,
                prepared.user_bubble_count,
                prepared.attachment_count,
            )
            await self._fail_task(
                ctx.job_id,
                ctx.lease_id,
                "unknown",
                message="发送未确认，回原对话核对",
            )
            return
        except MuseChallenge:
            await self._handle_challenge(ctx)
            return
        except MuseCancelled:
            raise
        finally:
            if getattr(prepared, "clicked", False):
                ctx.send_clicked = True
        ctx.thread_ref = normalize_thread_ref(confirmed.thread_ref)
        ctx.sent_at = int(confirmed.sent_at)
        ctx.user_bubble_count = int(confirmed.user_bubble_count)
        ctx.attachment_count = int(confirmed.attachment_count)
        ctx.baseline_media_names = list(confirmed.baseline_media_names)
        ctx.main_sent = True
        ctx.main_user_bubble_count = ctx.user_bubble_count
        self.ledger.mark_submitted(ctx.job_id, ctx.thread_ref)
        self.heartbeat.update(
            ctx.job_id,
            stage="generating",
            account_ref=ctx.ref,
            thread_ref=ctx.thread_ref,
            submitted_at=ctx.sent_at,
            user_bubble_count=ctx.user_bubble_count,
            attachment_count=ctx.attachment_count,
        )
        await self.heartbeat.flush(ctx.job_id)
        await self._wait_and_finish(ctx, state, allow_question=True)

    async def _run_resume(
        self,
        ctx: TaskContext,
        state: Any,
        resume: dict[str, Any],
    ) -> None:
        parent = ctx.task.get("parent") or {}
        # 续跑就是主提示词已经发出过：这里绝不重发，任何"没发出"都不能让云端换号。
        ctx.main_sent = True
        ctx.thread_ref = normalize_thread_ref(str(resume.get("thread_ref") or ""))
        ctx.sent_at = int(resume.get("submitted_at") or 0)
        if not ctx.thread_ref or ctx.thread_ref.rstrip("/").endswith("/thread/new"):
            if hasattr(ctx.page, "find_pending_thread"):
                recovered = await ctx.page.find_pending_thread(
                    self._task_prompt(ctx.task), since_at=ctx.sent_at
                )
                ctx.thread_ref = normalize_thread_ref(recovered)
                if not ctx.thread_ref and self._use_hatch_transport():
                    ctx.main_sent = False
                    self.accounts.cooldown(ctx.ref, 120.0)
                    self.ledger.mark_not_sent(ctx.job_id)
                    await self._fail_task(
                        ctx.job_id,
                        ctx.lease_id,
                        "not_sent",
                        message="上次发送未落地，核对无对应对话",
                    )
                    return
        if not ctx.thread_ref or ctx.thread_ref.rstrip("/").endswith("/thread/new"):
            await self._fail_task(
                ctx.job_id,
                ctx.lease_id,
                "unknown",
                message="对话地址缺失，无法回看",
            )
            return
        raw_resume_count = resume.get("user_bubble_count")
        if isinstance(raw_resume_count, int) and not isinstance(
            raw_resume_count, bool
        ) and raw_resume_count >= 0:
            ctx.user_bubble_count = raw_resume_count
            ctx.user_bubble_known = True
        else:
            ctx.user_bubble_count = 0
            ctx.user_bubble_known = False
        raw_attachment_count = resume.get("attachment_count")
        if isinstance(raw_attachment_count, int) and not isinstance(
            raw_attachment_count, bool
        ) and raw_attachment_count >= 0:
            ctx.attachment_count = raw_attachment_count
        else:
            ctx.attachment_count = 0
        ctx.baseline_media_names = self.ledger.baseline_media_names(ctx.job_id)
        ledger_row = self.ledger.get(ctx.job_id)
        if ledger_row is not None and "user_bubble_count" in ledger_row:
            raw_bubble_count = ledger_row.get("user_bubble_count")
            if isinstance(raw_bubble_count, int) and not isinstance(
                raw_bubble_count, bool
            ) and raw_bubble_count >= 0:
                ctx.user_bubble_count = raw_bubble_count
                ctx.user_bubble_known = True
        if ctx.baseline_media_names:
            ctx.baseline_attachment_count = None
        elif isinstance(raw_attachment_count, int) and not isinstance(
            raw_attachment_count, bool
        ) and raw_attachment_count >= 0:
            ctx.baseline_attachment_count = raw_attachment_count
        else:
            await self._fail_task(
                ctx.job_id,
                ctx.lease_id,
                "fetch_failed",
                message="缺少发送前附件基线，不猜片",
            )
            return
        ctx.prompt = self._task_prompt(ctx.task)
        ctx.exclude_media_names = (
            [str(parent["media_name"])]
            if self._uses_parent_thread(ctx.task) and parent.get("media_name")
            else []
        )
        observation = await ctx.page.open_thread(ctx.thread_ref, wait_stable=True)
        # 序号已知就只认这个序号上的气泡，对不上直接 fetch_failed；
        # 只有序号缺失时才退回"全页恰好一个相符气泡"（O27①）。
        anchor_index = resolve_prompt_bubble_index(
            observation,
            ctx.prompt,
            ctx.user_bubble_count if ctx.user_bubble_known else None,
        )
        if anchor_index < 0:
            if (
                self._use_hatch_transport()
                and not observation.user_bubbles
                and not observation.attachments
            ):
                ctx.main_sent = False
                self.accounts.cooldown(ctx.ref, 120.0)
                self.ledger.mark_not_sent(ctx.job_id)
                await self._fail_task(
                    ctx.job_id,
                    ctx.lease_id,
                    "not_sent",
                    message="原对话为空，确认未发送",
                )
                return
            await self._fail_task(
                ctx.job_id,
                ctx.lease_id,
                "fetch_failed",
                message="原对话里定位不到本单气泡，不猜片",
            )
            return
        ctx.main_user_bubble_count = anchor_index
        ctx.user_bubble_count = anchor_index
        ctx.user_bubble_known = True
        reply = str(self.config.channel_question_reply or "")
        bubbles = observation.user_bubbles or []
        if (
            reply
            and anchor_index + 1 < len(bubbles)
            and user_bubble_matches_prompt(bubbles[anchor_index + 1], reply)
        ):
            # 本单回答过一次通道追问：锚仍是主提示词气泡，范围延到答复之后，
            # 主提示词到答复那段后冒出的拒绝和成片也算本单的。
            # 同一对话同时只有一单在途（O27②），紧跟本单的答复气泡只能是本单的。
            ctx.followup_prompt = reply
        if ledger_row is not None:
            self.ledger.update_progress(
                ctx.job_id, user_bubble_count=anchor_index
            )
        classification = self._classify_for_task(ctx, observation)
        if classification.reason == "challenge":
            await self._handle_challenge(ctx)
            return
        if classification.reason and classification.reason != "channel_question":
            await self._handle_classification(ctx, classification)
            return
        self.heartbeat.update(
            ctx.job_id,
            stage="generating",
            account_ref=ctx.ref,
            thread_ref=ctx.thread_ref,
            submitted_at=ctx.sent_at,
            user_bubble_count=anchor_index,
            attachment_count=ctx.attachment_count,
        )
        await self.heartbeat.flush(ctx.job_id)
        await self._wait_and_finish(ctx, state, allow_question=False, resumed=True)

    async def _wait_and_finish(
        self,
        ctx: TaskContext,
        state: Any,
        *,
        allow_question: bool,
        resumed: bool = False,
    ) -> None:
        while True:
            try:
                observation = await ctx.page.wait_generation(
                    baseline_media_names=ctx.baseline_media_names,
                    exclude_media_names=ctx.exclude_media_names,
                    prompt=ctx.prompt or None,
                    allow_question=allow_question,
                    baseline_attachment_count=ctx.baseline_attachment_count,
                    user_bubble_count=ctx.user_bubble_count,
                    followup=ctx.followup_prompt,
                    resumed=resumed,
                    cancel_check=lambda: self._cancel_requested(ctx.job_id, state),
                )
            except MuseCancelled:
                await self._handle_cancelled(ctx.job_id, ctx.lease_id, state)
                return
            except MuseChallenge:
                await self._handle_challenge(ctx)
                return
            except MuseRefused as refused:
                if (
                    refused.classification.reason == "channel_question"
                    and allow_question
                ):
                    answered = await ctx.page.answer_channel_question("")
                    reply_index = int(answered.user_bubble_count)
                    if reply_index == ctx.user_bubble_count + 1:
                        # 答复紧跟主提示词：锚不动，范围延到答复之后（O27①）。
                        ctx.followup_prompt = self.config.channel_question_reply
                    else:
                        # 兜底：中间夹了别的气泡，只认答复之后的范围；上报序号仍是主提示词的。
                        ctx.user_bubble_count = reply_index
                        ctx.prompt = self.config.channel_question_reply
                    ctx.user_bubble_known = True
                    allow_question = False
                    continue
                await self._handle_classification(ctx, refused.classification)
                return
            except MusePageError as exc:
                self.logger.error(
                    "task_error",
                    job_id=ctx.job_id,
                    account_ref=ctx.ref,
                    error=f"{type(exc).__name__}:{exc}",
                )
                if "timed out" in str(exc).lower():
                    self.accounts.cooldown(ctx.ref, 600.0)
                await self._fail_task(
                    ctx.job_id,
                    ctx.lease_id,
                    "unknown",
                    message=f"{type(exc).__name__}:{exc}",
                )
                return
            fresh = ctx.page.new_video_attachments(
                observation,
                ctx.baseline_media_names,
                ctx.exclude_media_names,
                baseline_attachment_count=ctx.baseline_attachment_count,
                prompt=ctx.prompt or None,
                user_bubble_count=ctx.user_bubble_count,
                followup=ctx.followup_prompt,
            )
            if not fresh:
                await self._fail_task(
                    ctx.job_id,
                    ctx.lease_id,
                    "fetch_failed",
                    message="生成结束后没有发现快照外的新视频",
                )
                return
            ctx.target_media_name = str(fresh[-1]["media_name"])
            self.logger.info(
                "video_visible",
                job_id=ctx.job_id,
                account_ref=ctx.ref,
                media_name=ctx.target_media_name,
                since_sent_s=(int(time.time()) - ctx.sent_at) if ctx.sent_at else None,
            )
            await self._finish_from_observation(ctx, state, observation)
            return

    async def _handle_challenge(self, ctx: TaskContext) -> None:
        self.accounts.mark_error(
            ctx.ref,
            "challenge",
            status="challenge",
            challenge={"blocked": True, "reason": "challenge", "at": int(time.time())},
        )
        self.governance.update_account_state(
            ctx.ref,
            auth_state="need_human",
            last_error_class="challenge",
        )
        await self._fail_task(
            ctx.job_id, ctx.lease_id, "challenge", message="challenge"
        )

    async def _handle_classification(
        self,
        ctx: TaskContext,
        classification: Classification,
    ) -> None:
        reason = classification.reason or "unknown"
        if reason not in FAIL_REASONS:
            reason = "unknown"
        report_reason = "not_sent" if reason == "rate_limited_hourly" else reason
        if reason in ("rate_limited_7d", "rate_limited_hourly", "region_blocked"):
            self.ledger.mark_not_sent(ctx.job_id)
        if reason == "rate_limited_7d":
            full_until = int(time.time()) + int(self.config.full_retry_seconds)
            self.accounts.mark_error(
                ctx.ref,
                "rate_limited_7d",
                status="full",
                full_until=full_until,
            )
            self.governance.update_account_state(
                ctx.ref,
                quota_state="full_weekly",
                full_until=float(full_until),
            )
        elif reason == "rate_limited_hourly":
            hourly_quota_s = float(self._rule_constants()["hourly_quota_s"])
            self.accounts.cooldown(ctx.ref, hourly_quota_s)
            self.governance.update_account_state(
                ctx.ref,
                quota_state="cooling_hourly",
                cooldown_until=time.time() + hourly_quota_s,
            )
        elif reason == "region_blocked":
            self.accounts.mark_error(
                ctx.ref,
                "region_blocked",
                status="paused",
                egress_retry_at=0,
                egress_prev_status="",
            )
        elif reason == "challenge":
            self.accounts.mark_error(
                ctx.ref,
                "challenge",
                status="challenge",
                challenge={
                    "blocked": True,
                    "reason": "challenge",
                    "at": int(time.time()),
                },
            )
        elif reason in ("content_policy", "upstream_busy", "unknown"):
            self.accounts.mark_error(ctx.ref, reason)
        await self._fail_task(
            ctx.job_id,
            ctx.lease_id,
            report_reason,
            retry_after=classification.retry_after,
            message=classification.reason or "",
        )

    async def _finish_from_observation(
        self,
        ctx: TaskContext,
        state: Any,
        observation: PageObservation,
    ) -> None:
        original_path = (
            self.config.state_dir
            / "downloads"
            / ctx.job_id
            / "original.mp4"
        )
        expected_s = int(ctx.task.get("seconds") or 5)
        accepted_s: list[float] | None = None
        if (
            str(ctx.task.get("mode") or "") == "extend"
            and str(ctx.task.get("extend_strategy") or "") == "thread"
        ):
            # 12-24 实测：Muse 同对话 extend 会返回“父片+延续段”的完整拼接 MP4（如 5+5=10s）。
            parent_info = ctx.task.get("parent") or {}
            parent_dur = float(
                ctx.task.get("parent_duration")
                or parent_info.get("duration")
                or 0.0
            )
            if parent_dur > 0:
                accepted_s = [float(expected_s), parent_dur + float(expected_s)]
        fetch_started = time.monotonic()
        try:
            generated = await ctx.page.fetch_original(
                observation,
                original_path,
                media_name=ctx.target_media_name,
                expected_seconds=expected_s,
                accepted_seconds=accepted_s,
                thread_ref=ctx.thread_ref,
                cancel_check=lambda: self._cancel_requested(ctx.job_id, state),
                on_event=lambda event, **fields: self.logger.info(
                    event, job_id=ctx.job_id, account_ref=ctx.ref, **fields
                ),
            )
        except MuseCancelled:
            await self._handle_cancelled(ctx.job_id, ctx.lease_id, state)
            return
        except MuseFetchError as exc:
            self.logger.error(
                "fetch_failed",
                job_id=ctx.job_id,
                account_ref=ctx.ref,
                error=str(exc)[:500],
            )
            self._record_egress_failure(ctx.binding, "fetch_failed")
            await self._fail_task(
                ctx.job_id,
                ctx.lease_id,
                "fetch_failed",
                message=str(exc)[:500],
            )
            return
        self.logger.info(
            "download_done",
            job_id=ctx.job_id,
            account_ref=ctx.ref,
            media_name=generated.media_name,
            bytes=generated.info.get("bytes"),
            elapsed_ms=int((time.monotonic() - fetch_started) * 1000),
        )
        transcode_started = time.monotonic()
        try:
            input_path = (
                self.config.state_dir
                / "downloads"
                / ctx.job_id
                / "input-0.jpg"
                if ctx.task.get("mode") in ("i2v", "fl2v")
                else None
            )
            info = validate_original(
                generated.original_path,
                expected_ratio=str(ctx.task.get("ratio") or ""),
                input_path=input_path,
            )
            out_dir = self.config.state_dir / "assets" / ctx.job_id
            assets = make_assets(generated.original_path, out_dir)
        except ValueError as exc:
            await self._fail_task(
                ctx.job_id,
                ctx.lease_id,
                "verify_failed",
                message=str(exc),
            )
            return
        except Exception as exc:
            await self._fail_task(
                ctx.job_id,
                ctx.lease_id,
                "verify_failed",
                message=f"{type(exc).__name__}:{exc}",
            )
            return
        self.logger.info(
            "transcode_done",
            job_id=ctx.job_id,
            account_ref=ctx.ref,
            elapsed_ms=int((time.monotonic() - transcode_started) * 1000),
        )
        preview = assets["paths"]["preview"]
        thumbnail = assets["paths"]["thumbnail"]
        last_frame_path = assets["paths"].get("last_frame")
        last_frame_meta = assets.get("last_frame")
        upload_started = time.monotonic()
        try:
            await self._upload_with_retry(
                ctx.job_id,
                "video",
                generated.original_path,
                ctx.lease_id,
                str(info["sha256"]),
            )
            await self._upload_with_retry(
                ctx.job_id,
                "preview",
                preview,
                ctx.lease_id,
                str(assets["preview"]["sha256"]),
            )
            await self._upload_with_retry(
                ctx.job_id,
                "thumbnail",
                thumbnail,
                ctx.lease_id,
                str(assets["thumbnail"]["sha256"]),
            )
            if last_frame_path and last_frame_meta:
                try:
                    await self._upload_with_retry(
                        ctx.job_id,
                        "last_frame",
                        last_frame_path,
                        ctx.lease_id,
                        str(last_frame_meta["sha256"]),
                        max_attempts=2,
                    )
                except CloudError as exc:
                    if exc.status == 409:
                        raise
                    self.logger.error(
                        "last_frame_upload_failed",
                        job_id=ctx.job_id,
                        error=f"{type(exc).__name__}:{exc}",
                    )
                    last_frame_meta = None
                except Exception as exc:
                    self.logger.error(
                        "last_frame_upload_failed",
                        job_id=ctx.job_id,
                        error=f"{type(exc).__name__}:{exc}",
                    )
                    last_frame_meta = None
        except Exception as exc:
            if isinstance(exc, CloudError) and exc.status == 409:
                self.logger.error(
                    "upload_lease_lost",
                    job_id=ctx.job_id,
                    error=f"{type(exc).__name__}:{exc}",
                )
                return
            await self._fail_task(
                ctx.job_id,
                ctx.lease_id,
                "upload_failed",
                message=f"{type(exc).__name__}:{exc}",
            )
            return
        self.logger.info(
            "upload_done",
            job_id=ctx.job_id,
            account_ref=ctx.ref,
            elapsed_ms=int((time.monotonic() - upload_started) * 1000),
        )
        complete_payload = {
            "lease_id": ctx.lease_id,
            "video": {
                "width": info["width"],
                "height": info["height"],
                "duration": info["duration"],
                "bytes": info["bytes"],
                "sha256": info["sha256"],
                "has_c2pa": bool(info["has_c2pa"]),
                "media_name": generated.media_name,
            },
            "preview": {
                "bytes": assets["preview"]["bytes"],
                "sha256": assets["preview"]["sha256"],
            },
            "thumbnail": {
                "bytes": assets["thumbnail"]["bytes"],
                "sha256": assets["thumbnail"]["sha256"],
            },
        }
        if last_frame_meta:
            complete_payload["last_frame"] = {
                "bytes": last_frame_meta["bytes"],
                "sha256": last_frame_meta["sha256"],
            }
        complete_meta = self._claim_meta.get(str(ctx.job_id)) or {}
        if complete_meta.get("fencing_token") is not None:
            complete_payload["fencing_token"] = int(complete_meta["fencing_token"])
        if complete_meta.get("state_version") is not None:
            complete_payload["expected_state_version"] = int(complete_meta["state_version"])
        try:
            await self.cloud.complete(ctx.job_id, complete_payload)
        except CloudError as exc:
            self.logger.error(
                "complete_error",
                job_id=ctx.job_id,
                error=f"{type(exc).__name__}:{exc}",
            )
            return
        self.accounts.record_success(
            ctx.ref, int(ctx.task.get("seconds") or 5)
        )
        await self._save_cookies_after_success(ctx)
        if ctx.binding is not None:
            self.governance.update_account_state(
                ctx.ref,
                last_active_at=time.time(),
                auth_state="valid",
                auth_fail_streak=0,
                verify_attempts=0,
            )
            self.governance.record_egress_result(
                "muse.ai", ctx.binding.node_name, ok=True
            )
            self._auto_pin_egress_if_unpinned(ctx.ref, ctx.binding)
        self._archive(ctx, generated.original_path, preview, thumbnail)
        self._cleanup_task_dirs(ctx.job_id)

    def _archive(
        self,
        ctx: TaskContext,
        original: Path,
        preview: Path,
        thumbnail: Path,
    ) -> None:
        now = time.localtime()
        target = (
            self.config.archive_dir
            / str(now.tm_year)
            / f"{now.tm_mon:02d}"
            / ctx.job_id
        )
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, target / "original.mp4")
        shutil.copy2(preview, target / "preview.mp4")
        shutil.copy2(thumbnail, target / "poster.jpg")
        (target / "meta.json").write_text(
            json.dumps(
                {
                    "job_id": ctx.job_id,
                    "account_ref": ctx.ref,
                    "thread_ref": ctx.thread_ref,
                    "prompt_sha256": ctx.prompt_sha256,
                    "media_name": ctx.target_media_name,
                    "archived_at": int(time.time()),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    @staticmethod
    def _task_forced_ref(task: dict[str, Any]) -> str:
        resume = task.get("resume") or {}
        parent = task.get("parent") or {}
        mode = str(task.get("mode") or "")
        uses_parent = (
            mode == "remix"
            or (mode == "edit" and bool(parent))
            or (
                mode == "extend"
                and str(task.get("extend_strategy") or "") == "thread"
            )
        )
        return str(
            resume.get("account_ref")
            or (parent.get("account_ref") if uses_parent else "")
            or ""
        )

    def _clear_claim_state(self, job_id: str) -> None:
        self._claim_meta.pop(str(job_id), None)
        self._active_kinds.pop(str(job_id), None)

    async def process_claimed(
        self,
        task: dict[str, Any],
        lease_id: str,
        *,
        claim_meta: dict[str, Any] | None = None,
    ) -> None:
        job_id = str(task.get("id") or "")
        meta = dict(claim_meta or {})
        if meta:
            if meta.get("fencing_token") is None and task.get("fencing_token") is not None:
                meta["fencing_token"] = task.get("fencing_token")
            if meta.get("state_version") is None and task.get("state_version") is not None:
                meta["state_version"] = task.get("state_version")
            if not meta.get("claim_kind"):
                meta["claim_kind"] = task.get("claim_kind") or (
                    "retrieval" if (task.get("resume") or task.get("parent")) else "generation"
                )
            self._claim_meta[job_id] = meta
        kind = str(meta.get("claim_kind") or task.get("claim_kind") or (
            "retrieval" if (task.get("resume") or task.get("parent")) else "generation"
        ))
        self._active_kinds[job_id] = "retrieval" if kind == "retrieval" else "generation"
        accounts = self.accounts.accounts()
        self.governance.sync_accounts(accounts)
        forced_ref = self._task_forced_ref(task)
        preferred_ref = str(task.get("account_ref") or "")
        acquired = self.governance.acquire_account_lease(
            consumer="video_worker",
            forced_ref=forced_ref,
            preferred_ref=preferred_ref,
            ttl_seconds=self.config.lease_seconds,
            allow_resume_full=bool(task.get("resume")),
            allow_same_consumer_concurrency=self.config.max_per_account,
        )
        if acquired is None:
            self._clear_claim_state(job_id)
            if bool(task.get("resume")):
                detail = "resume_account_unusable"
            elif forced_ref:
                detail = "account_unusable"
            elif not accounts:
                detail = "no_account"
            elif all(not self.accounts.available_for(item) for item in accounts):
                detail = "account_full"
            else:
                detail = "no_account"
            self._last_account_wait_reason = detail
            await self._fail_task(
                str(task.get("id") or ""),
                lease_id,
                "released",
                retry_after=30,
                message=detail,
            )
            return
        gov_row, gov_lease_id, fencing_token, _tier = acquired
        ref = str(gov_row.get("account_ref") or "")
        account = self.accounts.by_ref(ref)
        if account is None:
            self.governance.release_lease(gov_lease_id, fencing_token)
            self._clear_claim_state(job_id)
            await self._fail_task(
                str(task.get("id") or ""),
                lease_id,
                "released",
                retry_after=30,
                message="no_account",
            )
            return
        try:
            binding = await self.egress_arbiter.acquire_binding(
                gov_row,
                lease_id=gov_lease_id,
                consumer="video_worker",
                fencing_token=fencing_token,
                expires_at=time.time() + float(self.config.lease_seconds),
                candidate_nodes=self._node_list or None,
            )
        except Exception as exc:
            self.governance.release_lease(gov_lease_id, fencing_token)
            self._clear_claim_state(job_id)
            self._last_lane_wait_reason = f"egress_binding_failed:{type(exc).__name__}"
            self.logger.error(
                "task_egress_binding_failed",
                account_ref=ref,
                error_type=type(exc).__name__,
            )
            await self._fail_task(
                str(task.get("id") or ""),
                lease_id,
                "released",
                retry_after=30,
                message="egress_down",
            )
            return
        if not self.accounts.reserve(ref):
            await self._release_governance_binding(
                gov_lease_id, fencing_token, binding
            )
            self._clear_claim_state(job_id)
            await self._fail_task(
                str(task.get("id") or ""),
                lease_id,
                "released",
                retry_after=30,
                message="account_full",
            )
            return
        leases = self.accounts.inflight_leases(ref)
        account_lease_token = str(leases[-1].get("token") or "") if leases else ""
        if meta:
            meta["binding"] = binding
            meta["lease_acquired_at"] = time.time()
            if account_lease_token:
                meta["account_lease_token"] = account_lease_token
        try:
            runner = asyncio.create_task(
                self._process_task(
                    task,
                    lease_id,
                    account,
                    gov_lease_id=gov_lease_id,
                    fencing_token=fencing_token,
                    binding=binding,
                    account_lease_token=account_lease_token,
                )
            )
        except Exception:
            self.accounts.release(ref, token=account_lease_token or None)
            await self._release_governance_binding(
                gov_lease_id, fencing_token, binding
            )
            self._clear_claim_state(job_id)
            raise
        self._active_tasks[job_id] = runner

    def _inflight_kind_count(self, kind: str) -> int:
        total = 0
        for jid, task in list(self._active_tasks.items()):
            if task is None or task.done():
                continue
            if (self._active_kinds.get(jid) or "generation") == kind:
                total += 1
        for jid, task in list(self._pending_claim_tasks.items()):
            if task is None or task.done() or jid in self._active_tasks:
                continue
            if (self._active_kinds.get(jid) or "generation") == kind:
                total += 1
        return total

    def _memory_rss_bytes(self) -> int:
        try:
            status_path = Path("/proc/self/status")
            if status_path.is_file():
                for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return int(parts[1]) * 1024
        except Exception:
            pass
        try:
            for cg in (Path("/sys/fs/cgroup/memory.current"), Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")):
                if cg.is_file():
                    raw = cg.read_text(encoding="utf-8", errors="ignore").strip()
                    if raw.isdigit():
                        return int(raw)
        except Exception:
            pass
        return 0

    def _memory_limit_bytes(self) -> int:
        if int(self.config.memory_limit_bytes) > 0:
            return int(self.config.memory_limit_bytes)
        try:
            for cg in (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")):
                if cg.is_file():
                    raw = cg.read_text(encoding="utf-8", errors="ignore").strip()
                    if raw.isdigit() and 0 < int(raw) < (1 << 60):
                        return int(raw)
        except Exception:
            pass
        return 0

    def _memory_level_for(self, rss: int) -> str:
        if rss <= 0:
            return "normal"
        if rss >= int(self.config.memory_drain_bytes):
            return "drain"
        if rss >= int(self.config.memory_stop_generation_bytes):
            return "stop_generation"
        if rss >= int(self.config.memory_pause_expand_bytes):
            return "pause_expand"
        return "normal"

    def _memory_snapshot(self) -> dict[str, Any]:
        rss = int(self._memory_rss_bytes())
        limit = int(self._memory_limit_bytes())
        level = self._memory_level_for(rss)
        self._last_memory_rss = rss
        self._last_memory_level = level
        return {"rss_bytes": rss, "limit_bytes": limit, "level": level}

    def _compute_pool_revision(self, accounts: list[dict[str, Any]] | None = None) -> int:
        accounts = self.accounts.accounts() if accounts is None else accounts
        refs = sorted(str(a.get("account_ref") or "") for a in accounts)
        sig = "%d:%d:%d:%s" % (
            int(getattr(self.accounts, "revision", 0) or 0),
            int(getattr(self.governance, "accounts_revision", 0) or 0),
            len(refs),
            "|".join(refs),
        )
        if sig != getattr(self, "_pool_revision_sig", ""):
            self._pool_revision_sig = sig
            self._pool_revision = int(getattr(self, "_pool_revision", 0) or 0) + 1
            self._capacity_epoch = int(getattr(self, "_capacity_epoch", 0) or 0) + 1
        return int(getattr(self, "_pool_revision", 0) or 0)

    async def _check_pool_revision(self) -> bool:
        before_sig = getattr(self, "_pool_revision_sig", "")
        try:
            await self.poll_inbox_once()
        except Exception as exc:
            self.logger.error("inbox_scan_error", error=f"{type(exc).__name__}:{exc}")
        accounts = self.accounts.accounts()
        self._compute_pool_revision(accounts)
        if self._pool_revision_sig != before_sig:
            self.governance.sync_accounts(accounts)
            return True
        return False

    async def _revision_loop(self) -> None:
        interval = max(1.0, float(self.config.pool_revision_interval or 15.0))
        while not self._stop.is_set():
            try:
                changed = await self._check_pool_revision()
                if changed:
                    await self._report_pool_safely()
            except Exception as exc:
                self.logger.error("pool_revision_error", error=f"{type(exc).__name__}:{exc}")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    def _claim_slots(self) -> dict[str, Any] | None:
        self.governance.sync_accounts(self.accounts.accounts())
        gov_rows = (
            {
                str(row.get("account_ref") or ""): row
                for row in self.governance.list_accounts()
            }
            if not self.config.proxy_enabled
            else {}
        )
        memory = self._memory_snapshot()
        level = memory["level"]
        gen_inflight = self._inflight_kind_count("generation")
        if self._vm_draining or level in ("drain", "stop_generation"):
            gen_cap = 0
        elif level == "pause_expand":
            gen_cap = min(int(self.config.max_global), max(1, gen_inflight))
        else:
            gen_cap = int(self.config.max_global)
        accounts: list[dict[str, Any]] = []
        for account in self.accounts.accounts():
            ref = str(account.get("account_ref") or "")
            if (
                not self.config.proxy_enabled
                and str(gov_rows.get(ref, {}).get("egress_state") or "")
                == "no_egress"
            ):
                continue
            if not self.accounts.available_for(account):
                continue
            free = self.accounts.account_free(account)
            if free <= 0:
                continue
            accounts.append(
                {
                    "account_ref": ref,
                    "free": free,
                    "remaining": self.accounts.remaining(account),
                }
            )
        total = min(
            sum(item["free"] for item in accounts),
            max(0, gen_cap - gen_inflight),
        )
        if total <= 0 or not accounts:
            return None
        return {
            "muse": {
                "free": total,
                "accounts": accounts,
            }
        }

    def _resume_claim_accounts(self) -> list[dict[str, Any]]:
        if self._vm_draining:
            return []
        memory = self._memory_snapshot()
        if memory["level"] == "drain":
            return []
        self.governance.sync_accounts(self.accounts.accounts())
        gov_rows = (
            {
                str(row.get("account_ref") or ""): row
                for row in self.governance.list_accounts()
            }
            if not self.config.proxy_enabled
            else {}
        )
        items: list[dict[str, Any]] = []
        for account in self.accounts.accounts():
            ref = str(account.get("account_ref") or "")
            if (
                not self.config.proxy_enabled
                and str(gov_rows.get(ref, {}).get("egress_state") or "")
                == "no_egress"
            ):
                continue
            free = self.accounts.resume_free(account)
            if free > 0:
                items.append({"account_ref": ref, "free": free})
        return items

    async def _claim_and_dispatch(
        self,
        *,
        claim_kind: str,
        slots: dict[str, Any] | None,
        batch_size: int,
    ) -> int:
        payload: dict[str, Any] = {
            "worker_id": self.config.worker_id,
            "wait_seconds": 0,
            "slots": slots or {"muse": {"free": 0, "accounts": []}},
            "batch_size": max(1, int(batch_size)),
            "claim_kind": claim_kind,
            "capacity_epoch": int(self._capacity_epoch),
            "snapshot_id": str(self._last_snapshot_id or ""),
        }
        try:
            response = await self.cloud.claim(payload)
        except Exception as exc:
            self.logger.error("claim_error", error=f"{type(exc).__name__}:{exc}")
            return 0
        if not isinstance(response, dict):
            return 0
        if response.get("queue_snapshot_id"):
            self._last_snapshot_id = str(response.get("queue_snapshot_id") or "")
        if response.get("paused"):
            self._next_claim_at = time.monotonic() + max(0.5, float(response.get("retry_after") or 2))
            return 0
        claims = response.get("tasks")
        if not isinstance(claims, list) or not claims:
            claims = [response] if response.get("task") else []
        dispatched = 0
        for claim in claims:
            if not isinstance(claim, dict) or not claim.get("task"):
                continue
            self._spawn_claim(claim)
            dispatched += 1
        retry_after = max(0.0, float(response.get("retry_after") or 0))
        if dispatched == 0 and retry_after > 0 and response.get("paused"):
            self._next_claim_at = time.monotonic() + max(0.5, retry_after)
        elif dispatched:
            self._next_claim_at = 0.0
        return dispatched

    def _spawn_claim(self, claim: dict[str, Any]) -> None:
        task = claim.get("task") or {}
        job_id = str(task.get("id") or "")
        lease_id = str(claim.get("lease_id") or "")
        if not job_id or not lease_id:
            return
        meta = {
            "fencing_token": claim.get("fencing_token", task.get("fencing_token")),
            "state_version": claim.get("state_version", task.get("state_version")),
            "claim_kind": claim.get("claim_kind") or task.get("claim_kind") or (
                "retrieval" if (task.get("resume") or task.get("parent")) else "generation"
            ),
            "watchdog_deadline": claim.get("watchdog_deadline", task.get("watchdog_deadline")),
            "upstream_receipt_at": claim.get("upstream_receipt_at", task.get("upstream_receipt_at")),
        }
        self._claim_meta[job_id] = meta
        self._active_kinds[job_id] = "retrieval" if str(meta["claim_kind"]) == "retrieval" else "generation"

        async def _runner() -> None:
            try:
                await self.process_claimed(task, lease_id, claim_meta=meta)
            except Exception as exc:
                self.logger.error(
                    "claimed_task_error",
                    job_id=job_id,
                    error=f"{type(exc).__name__}:{exc}",
                )
            finally:
                self._pending_claim_tasks.pop(job_id, None)

        self._pending_claim_tasks[job_id] = asyncio.create_task(_runner())

    async def _dispatch_available(self) -> int:
        if not self.heartbeat.accepting_claims or self._vm_draining:
            return 0
        memory = self._memory_snapshot()
        level = memory["level"]
        dispatched = 0
        # 1) retrieval（已提交取片 + 父线程续拍）独立于 generation max_global，优先认领
        ret_inflight = self._inflight_kind_count("retrieval")
        ret_cap = max(0, int(self.config.max_retrieval_global) - ret_inflight)
        if ret_cap > 0 and level != "drain":
            resume_accounts = self._resume_claim_accounts()
            if resume_accounts:
                batch = max(1, min(int(self.config.claim_batch_size), ret_cap, len(resume_accounts)))
                slots = {"muse": {"free": 0, "accounts": [], "resume_accounts": resume_accounts}}
                dispatched += await self._claim_and_dispatch(
                    claim_kind="retrieval", slots=slots, batch_size=batch
                )
        # 2) generation：受 max_global 与内存红线约束
        gen_inflight = self._inflight_kind_count("generation")
        gen_cap = max(0, int(self.config.max_global) - gen_inflight)
        if level in ("stop_generation", "drain"):
            gen_cap = 0
        elif level == "pause_expand":
            gen_cap = min(gen_cap, 0 if gen_inflight > 0 else 1)
        if gen_cap > 0 and time.monotonic() >= self._next_claim_at:
            slots = self._claim_slots()
            if slots is not None:
                batch = max(1, min(int(self.config.claim_batch_size), gen_cap))
                dispatched += await self._claim_and_dispatch(
                    claim_kind="generation", slots=slots, batch_size=batch
                )
        return dispatched

    async def run_once(self) -> bool:
        if not self.heartbeat.accepting_claims:
            return False
        if time.monotonic() < self._next_claim_at:
            return False
        await self._probe_direct_egress_gate()
        await self._report_pool_safely()
        slots = self._claim_slots()
        resume_accounts = self._resume_claim_accounts()
        if slots is None and not resume_accounts:
            return False
        if slots is None:
            slots = {"muse": {"free": 0, "accounts": []}}
        if resume_accounts:
            slots["muse"]["resume_accounts"] = resume_accounts
        payload = {
            "worker_id": self.config.worker_id,
            "wait_seconds": int(self.config.claim_wait_seconds),
            "slots": slots,
        }
        try:
            response = await self.cloud.claim(payload)
        except Exception as exc:
            self.logger.error("claim_error", error=f"{type(exc).__name__}:{exc}")
            return False
        task = response.get("task")
        retry_after = max(0.0, float(response.get("retry_after") or 0))
        if response.get("paused") or not task:
            self._next_claim_at = time.monotonic() + max(0.2, retry_after)
            return False
        self._next_claim_at = 0.0
        await self.process_claimed(task, str(response.get("lease_id") or ""), claim_meta=response)
        return True

    async def run_forever(self) -> None:
        self._inbox_task = asyncio.create_task(self._inbox_loop())
        self._pool_task = asyncio.create_task(self._pool_loop())
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())
        self._governance_task = asyncio.create_task(self._governance_loop())
        self._revision_task = asyncio.create_task(self._revision_loop())
        try:
            while not self._stop.is_set():
                if (not self.heartbeat.accepting_claims) or self._vm_draining:
                    await asyncio.sleep(0.5)
                    continue
                now_mono = time.monotonic()
                if now_mono < self._next_claim_at:
                    await asyncio.sleep(min(max(0.05, self._next_claim_at - now_mono), 0.5))
                    continue
                dispatched = await self._dispatch_available()
                if dispatched > 0:
                    await asyncio.sleep(0.05)
                else:
                    delay = 0.5
                    if self._next_claim_at > time.monotonic():
                        delay = min(0.5, max(0.05, self._next_claim_at - time.monotonic()))
                    await asyncio.sleep(delay)
        finally:
            self._stop.set()
            if self._inbox_task:
                self._inbox_task.cancel()
            if self._pool_task:
                self._pool_task.cancel()
            if self._maintenance_task:
                self._maintenance_task.cancel()
            if self._governance_task:
                self._governance_task.cancel()
            if self._revision_task:
                self._revision_task.cancel()
            if self._verify_task:
                self._verify_task.cancel()
            await self.heartbeat.stop_all()
            for task in list(self._active_tasks.values()):
                task.cancel()
            for task in list(self._pending_claim_tasks.values()):
                task.cancel()
            await self.browser.close()

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        self.ledger.close()
        self.governance.close()
