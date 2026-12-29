from __future__ import annotations

import asyncio
import inspect
import time
from typing import Any, Awaitable, Callable

from .egress import parse_trace
from .governance_store import (
    ALLOWED_COUNTRIES,
    GovernanceStore,
    LaneReservation,
    LeaseBinding,
    NoLaneAvailable,
)
from .vault import node_country


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _call_maybe_async(fn: Callable[..., Any], *args: Any) -> Any:
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    result = await asyncio.to_thread(fn, *args)
    return await _maybe_await(result)


class EgressArbiter:
    def __init__(
        self,
        store: GovernanceStore,
        mihomo: Any,
        trace_fetcher: Any,
        *,
        drain_lane_cb: Callable[[int], Awaitable[bool]] | None = None,
        proxy_enabled: bool = True,
        allowed_countries: tuple[str, ...] = ALLOWED_COUNTRIES,
        switching_ttl: float = 30.0,
        cache_seconds: float = 60.0,
        retry_seconds: float = 60.0,
        default_country: str = "",
    ) -> None:
        self.store = store
        self.mihomo = mihomo
        self.trace_fetcher = trace_fetcher
        self.drain_lane_cb = drain_lane_cb
        self.proxy_enabled = bool(proxy_enabled)
        self.allowed_countries = tuple(
            str(item).upper() for item in allowed_countries
        )
        self.switching_ttl = float(switching_ttl)
        self.cache_seconds = float(cache_seconds)
        self.retry_seconds = float(retry_seconds)
        self.default_country = str(default_country or "").strip().upper()
        self._direct_trace_cache: tuple[float, bool, str, str] | None = None
        self.last_lane_wait_reason: str = ""
        self.last_lane_wait_at: float = 0.0

    def _country_allowed(self, country: str) -> bool:
        value = str(country or "").strip().upper()
        if not value or value in ("CN", "HK"):
            return False
        return "*" in self.allowed_countries or value in self.allowed_countries

    async def _resolve_candidates(
        self,
        account_gov: dict[str, Any],
        candidate_nodes: list[str] | None,
    ) -> list[str]:
        if candidate_nodes is not None:
            nodes: list[str] = []
            for item in candidate_nodes:
                name = str(item or "").strip()
                if name and name not in nodes:
                    nodes.append(name)
            return nodes
        nodes = []
        preferred = str(account_gov.get("preferred_node") or "").strip()
        if preferred:
            nodes.append(preferred)
        lister = getattr(self.mihomo, "list_nodes", None)
        if callable(lister):
            try:
                listed = await _call_maybe_async(lister, "PROBE")
            except Exception:
                listed = []
            for item in listed or []:
                name = str(item or "").strip()
                if name and name not in nodes:
                    nodes.append(name)
        return nodes

    def _lane_country(self, lane_id: int) -> str:
        for lane in self.store.list_lanes():
            if int(lane.get("lane_id", -1)) == int(lane_id):
                return str(lane.get("country") or "").strip().upper()
        return ""

    @staticmethod
    def _backoff(attempt: int) -> float:
        return min(0.5, 0.1 * max(1, int(attempt)))

    def _direct_trace_active(self) -> bool:
        if self.trace_fetcher is None:
            return False
        if hasattr(self.trace_fetcher, "trace_url"):
            return bool(
                str(getattr(self.trace_fetcher, "trace_url") or "").strip()
            )
        return True

    def _set_account_egress_state(
        self, account_ref: str, egress_state: str
    ) -> None:
        if account_ref:
            self.store.update_account_state(
                account_ref, egress_state=egress_state
            )

    async def check_direct_egress(
        self,
        account_gov: dict[str, Any],
        *,
        force: bool = False,
    ) -> tuple[bool, str, str]:
        account_ref = str(account_gov.get("account_ref") or "")
        expected = str(
            account_gov.get("preferred_country")
            or account_gov.get("egress_country")
            or self.default_country
            or ""
        ).strip().upper()
        if not self._direct_trace_active():
            self._set_account_egress_state(account_ref, "healthy")
            return True, expected, ""

        now = time.time()
        cached = self._direct_trace_cache
        ok = False
        country = ""
        err = ""
        reused = False
        if not force and cached is not None:
            cached_ts, cached_ok, cached_country, cached_err = cached
            effective_cached_ok = cached_ok and (
                not expected or cached_country == expected
            )
            ttl = (
                float(self.cache_seconds)
                if effective_cached_ok
                else min(
                    float(self.cache_seconds),
                    max(0.05, float(self.retry_seconds)),
                )
            )
            if now - cached_ts < ttl:
                ok = cached_ok
                country = cached_country
                err = cached_err
                reused = True

        if not reused:
            try:
                raw = await _maybe_await(self.trace_fetcher(-1))
                parsed = parse_trace(str(raw or ""))
                country = str(
                    parsed.get("loc") or parsed.get("country") or ""
                ).strip().upper()
                if not country:
                    raw_ok = False
                    raw_err = "country_unknown"
                elif not self._country_allowed(country):
                    raw_ok = False
                    raw_err = f"country_not_allowed:{country}"
                else:
                    raw_ok = True
                    raw_err = ""
            except Exception as exc:
                country = ""
                raw_ok = False
                raw_err = f"{type(exc).__name__}:{exc}"[:160]
            self._direct_trace_cache = (now, raw_ok, country, raw_err)
            ok = raw_ok
            err = raw_err

        if ok and expected and country != expected:
            ok = False
            err = f"country_mismatch:{country}!={expected}"

        self._set_account_egress_state(
            account_ref, "healthy" if ok else "no_egress"
        )
        return ok, country, err

    async def _wait_or_raise(
        self, deadline: float, attempt: int, reason: str
    ) -> None:
        self.last_lane_wait_reason = str(reason or "")
        self.last_lane_wait_at = time.time()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NoLaneAvailable(reason)
        await asyncio.sleep(min(remaining, self._backoff(attempt)))

    def _binding(
        self,
        *,
        account_ref: str,
        lease_id: str,
        consumer: str,
        fencing_token: int,
        expires_at: float,
        lane_id: int,
        proxy_url: str,
        node_name: str,
        country: str,
    ) -> LeaseBinding:
        return LeaseBinding(
            lease_id=lease_id,
            account_ref=account_ref,
            consumer=consumer,
            lane_id=lane_id,
            proxy_url=proxy_url,
            node_name=node_name,
            country=country,
            fencing_token=fencing_token,
            expires_at=expires_at,
        )

    async def acquire_binding(
        self,
        account_gov: dict[str, Any],
        *,
        lease_id: str,
        consumer: str,
        fencing_token: int,
        expires_at: float,
        target_domain: str = "muse.ai",
        candidate_nodes: list[str] | None = None,
        exclude_nodes: set[str] | None = None,
        wait_deadline_s: float = 5.0,
    ) -> LeaseBinding:
        account_ref = str(account_gov.get("account_ref") or "")
        if not self.proxy_enabled:
            node_name = ""
            country = ""
            if self._direct_trace_active():
                ok, country, err = await self.check_direct_egress(account_gov)
                if not ok:
                    raise NoLaneAvailable(f"直连出口不可用: {err}")
                node_name = "direct"
            else:
                self._set_account_egress_state(account_ref, "healthy")
            return self._binding(
                account_ref=account_ref,
                lease_id=lease_id,
                consumer=consumer,
                fencing_token=fencing_token,
                expires_at=expires_at,
                lane_id=-1,
                proxy_url="",
                node_name=node_name,
                country=country,
            )
        egress_mode = str(account_gov.get("egress_mode") or "pool").strip()
        static_proxy = str(account_gov.get("static_proxy_url") or "").strip()
        if egress_mode == "static_residential" and static_proxy:
            self._set_account_egress_state(account_ref, "healthy")
            return self._binding(
                account_ref=account_ref,
                lease_id=lease_id,
                consumer=consumer,
                fencing_token=fencing_token,
                expires_at=expires_at,
                lane_id=-1,
                proxy_url=static_proxy,
                node_name=str(
                    account_gov.get("preferred_node") or "static_residential"
                ),
                country=str(account_gov.get("preferred_country") or "").upper(),
            )

        nodes = await self._resolve_candidates(account_gov, candidate_nodes)
        if not nodes:
            self._set_account_egress_state(account_ref, "no_egress")
            raise NoLaneAvailable("没有候选出口节点")
        preferred_country = str(
            account_gov.get("preferred_country") or ""
        ).strip().upper()
        if not self._country_allowed(preferred_country):
            preferred_country = ""
        excluded = set(exclude_nodes or ())
        failed_nodes: set[str] = set()
        deadline = time.monotonic() + max(0.0, float(wait_deadline_s))
        backoff_attempt = 0
        last_reason = "无可用出口节点"

        while True:
            ranked = self.store.rank_nodes(
                target_domain,
                nodes,
                preferred_country=preferred_country,
                exclude_nodes=excluded | failed_nodes,
                allowed_countries=self.allowed_countries,
            )
            if not ranked:
                self._set_account_egress_state(account_ref, "no_egress")
                raise NoLaneAvailable(last_reason)
            for node in ranked:
                country_hint = node_country(node)
                try:
                    res: LaneReservation = self.store.reserve_lane(
                        node,
                        country_hint,
                        switching_ttl=self.switching_ttl,
                    )
                except NoLaneAvailable:
                    last_reason = "无空闲出口槽位"
                    backoff_attempt += 1
                    await self._wait_or_raise(
                        deadline, backoff_attempt, last_reason
                    )
                    break

                if res.reusing:
                    lane_country = self._lane_country(res.lane_id) or country_hint
                    if lane_country and not self._country_allowed(lane_country):
                        self.store.release_lane_ref(res.lane_id)
                        failed_nodes.add(node)
                        last_reason = f"复用槽位地区不可用: {node}/{lane_country}"
                        continue
                    if not self.store.bind_lease_lane(
                        lease_id, fencing_token, res.lane_id, node, lane_country
                    ):
                        self.store.release_lane_ref(res.lane_id)
                        raise RuntimeError(f"租约已失效，无法绑定出口槽位: {lease_id}")
                    self.store.record_egress_result(
                        target_domain,
                        node,
                        ok=True,
                        country=lane_country,
                        latency_ms=0,
                    )
                    self._set_account_egress_state(account_ref, "healthy")
                    return self._binding(
                        account_ref=account_ref,
                        lease_id=lease_id,
                        consumer=consumer,
                        fencing_token=fencing_token,
                        expires_at=expires_at,
                        lane_id=res.lane_id,
                        proxy_url=res.proxy_url,
                        node_name=node,
                        country=lane_country,
                    )

                if self.drain_lane_cb is not None:
                    try:
                        drained = bool(
                            await _call_maybe_async(
                                self.drain_lane_cb, res.lane_id
                            )
                        )
                    except Exception:
                        drained = False
                    if not drained:
                        self.store.rollback_lane_switch(
                            res.lane_id, res.reservation_token
                        )
                        last_reason = f"槽位 {res.lane_id} 排空失败"
                        backoff_attempt += 1
                        await self._wait_or_raise(
                            deadline, backoff_attempt, last_reason
                        )
                        break

                started = time.monotonic()
                country = country_hint
                group = f"PIN-{res.lane_id + 1}"
                try:
                    await _call_maybe_async(self.mihomo.select_node, group, node)
                    raw_trace = await _maybe_await(self.trace_fetcher(res.lane_id))
                    parsed = parse_trace(str(raw_trace or ""))
                    country = str(
                        parsed.get("loc") or parsed.get("country") or ""
                    ).strip().upper()
                    if not country:
                        raise ValueError("country_unknown")
                    if not self._country_allowed(country):
                        raise ValueError(f"country_not_allowed:{country}")
                except Exception as exc:
                    elapsed = int((time.monotonic() - started) * 1000)
                    text = str(exc) or type(exc).__name__
                    error = f"{type(exc).__name__}:{text}"
                    self.store.rollback_lane_switch(
                        res.lane_id, res.reservation_token
                    )
                    self.store.record_egress_result(
                        target_domain,
                        node,
                        ok=False,
                        country=country or country_hint,
                        latency_ms=elapsed,
                        error=error[:300],
                    )
                    failed_nodes.add(node)
                    last_reason = f"切槽失败 {node}: {error[:120]}"
                    continue

                if not self.store.commit_lane_switch(
                    res.lane_id, res.reservation_token, node, country
                ):
                    self.store.rollback_lane_switch(
                        res.lane_id, res.reservation_token
                    )
                    last_reason = f"槽位 {res.lane_id} 预留已过期"
                    backoff_attempt += 1
                    await self._wait_or_raise(
                        deadline, backoff_attempt, last_reason
                    )
                    break

                if not self.store.bind_lease_lane(
                    lease_id, fencing_token, res.lane_id, node, country
                ):
                    self.store.release_lane_ref(res.lane_id)
                    raise RuntimeError(f"租约已失效，无法绑定出口槽位: {lease_id}")

                elapsed = int((time.monotonic() - started) * 1000)
                self.store.record_egress_result(
                    target_domain,
                    node,
                    ok=True,
                    country=country,
                    latency_ms=elapsed,
                )
                self._set_account_egress_state(account_ref, "healthy")
                return self._binding(
                    account_ref=account_ref,
                    lease_id=lease_id,
                    consumer=consumer,
                    fencing_token=fencing_token,
                    expires_at=expires_at,
                    lane_id=res.lane_id,
                    proxy_url=res.proxy_url,
                    node_name=node,
                    country=country,
                )
            else:
                self._set_account_egress_state(account_ref, "no_egress")
                raise NoLaneAvailable(last_reason)

    def has_healthy_egress(
        self,
        target_domain: str = "muse.ai",
        candidate_nodes: list[str] | None = None,
        *,
        now: float | None = None,
    ) -> bool:
        if not self.proxy_enabled:
            rows = self.store.list_accounts()
            if not rows:
                return True
            return any(
                str(row.get("egress_state") or "") == "healthy"
                for row in rows
            )
        if candidate_nodes is not None and candidate_nodes:
            return bool(
                self.store.rank_nodes(
                    target_domain,
                    candidate_nodes,
                    allowed_countries=self.allowed_countries,
                    now=now,
                )
            )
        return self.store.has_uncooled_egress_node(target_domain, now=now)

    async def release_binding(self, binding: LeaseBinding) -> None:
        if int(binding.lane_id) < 0:
            return
        lease = self.store.get_lease(binding.lease_id)
        if lease is None:
            return
        if int(lease.get("released_at") or 0) != 0:
            return
        if int(lease.get("fencing_token") or 0) != int(binding.fencing_token):
            return
        if int(lease.get("lane_id") or -1) != int(binding.lane_id):
            return
        self.store.release_lane_ref(binding.lane_id)

    def renew_binding(self, binding: LeaseBinding | None, ttl_seconds: float) -> bool:
        """出口 lane 租约独立续期，与账号治理租约解耦。"""
        if binding is None:
            return True
        if int(binding.lane_id) < 0:
            binding.expires_at = time.time() + max(0.0, float(ttl_seconds))
            return True
        lease = self.store.get_lease(binding.lease_id)
        if lease is None or int(lease.get("released_at") or 0) != 0:
            return False
        if int(lease.get("fencing_token") or 0) != int(binding.fencing_token):
            return False
        if int(lease.get("lane_id") or -1) != int(binding.lane_id):
            return False
        binding.expires_at = time.time() + max(0.0, float(ttl_seconds))
        self.last_lane_wait_reason = ""
        return True

    def wait_diagnostics(self) -> dict[str, Any]:
        return {
            "lane_wait_reason": str(getattr(self, "last_lane_wait_reason", "") or ""),
            "lane_wait_at": float(getattr(self, "last_lane_wait_at", 0.0) or 0.0),
        }
