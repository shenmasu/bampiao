from __future__ import annotations

import asyncio
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .config import WorkerConfig
from .vault import clean_country, node_country


_TRANSPORT_MARKERS = (
    "err_connection_closed",
    "err_connection_reset",
    "err_connection_refused",
    "err_connection_timed_out",
    "err_timed_out",
    "err_proxy_connection_failed",
    "err_tunnel_connection_failed",
    "err_socks_connection_failed",
    "err_ssl_protocol_error",
    "err_ssl_version_or_cipher_mismatch",
    "err_empty_response",
    "err_name_not_resolved",
    "err_internet_disconnected",
    "err_network_changed",
    "tls/ssl connection has been closed",
    "ssl connection has been closed",
    "connection reset by peer",
    "connection aborted",
    "tls handshake",
)


def is_transport_error(exc: BaseException) -> bool:
    """浏览器导航或代理连接层失败，不是 Muse 业务拒绝。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    for _ in range(4):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        text = f"{type(current).__name__}: {current}".lower()
        if any(marker in text for marker in _TRANSPORT_MARKERS):
            return True
        if isinstance(current, (ConnectionError, ConnectionResetError, ConnectionRefusedError, ConnectionAbortedError)):
            return True
        current = current.__cause__ or current.__context__
    return False


@dataclass
class EgressResult:
    ok: bool
    country: str = ""
    ip: str = ""
    node: str = ""
    checked_at: float = 0.0
    error: str = ""


def parse_trace(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in (text or "").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key.strip()] = value.strip()
    return result


class EgressGate:
    def __init__(
        self,
        config: WorkerConfig,
        fetch_trace: Callable[[int], Awaitable[str]],
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.fetch_trace = fetch_trace
        self.clock = clock
        self._cache: dict[tuple[int, str, str], tuple[float, EgressResult]] = {}

    def expected_country(self, account: dict[str, Any]) -> str:
        """这个号应该从哪个国家出去：号库记的槽位国家 → 节点名前缀 → 配置默认值。"""
        return (
            clean_country(account.get("egress_country"))
            or node_country(account.get("egress_node"))
            or str(self.config.egress_country or "").upper()
        )

    async def check(
        self,
        account: dict[str, Any],
        *,
        force: bool = False,
        expected_country: str | None = None,
        lane_id: int | None = None,
        node_name: str | None = None,
    ) -> EgressResult:
        """expected_country 传空串表示不限国家（换到看不出地区的节点时用实测国家当准）。"""
        raw_slot = lane_id if lane_id is not None else account.get("slot")
        try:
            slot = int(raw_slot or 0)
        except (TypeError, ValueError):
            slot = 0
        raw_node = node_name if node_name is not None else account.get("egress_node")
        if expected_country is None:
            expected = (
                clean_country(account.get("egress_country"))
                or node_country(raw_node)
                or str(self.config.egress_country or "").upper()
            )
        else:
            expected = str(expected_country).upper()
        node = str(
            raw_node
            or (f"PIN-{slot + 1}" if slot >= 0 else "direct")
        )
        cache_key = (slot, expected, node)
        now = self.clock()
        cached = self._cache.get(cache_key)
        if (
            cached
            and not force
            and now - cached[0] < self.config.egress_cache_seconds
        ):
            return cached[1]
        try:
            text = await self.fetch_trace(slot)
            parsed = parse_trace(text)
            country = parsed.get("loc", "")
            ip = parsed.get("ip", "")
            ok = bool(country) and (not expected or country.upper() == expected)
            result = EgressResult(
                ok=ok,
                country=country,
                ip=ip,
                node=node,
                checked_at=now,
                error="" if ok else "country_mismatch",
            )
        except Exception as exc:
            result = EgressResult(
                ok=False,
                node=node,
                checked_at=now,
                error=(
                    f"trace_transport:{type(exc).__name__}"
                    if is_transport_error(exc)
                    else f"trace_error:{type(exc).__name__}"
                ),
            )
        self._cache[cache_key] = (now, result)
        return result

    async def require(
        self,
        account: dict[str, Any],
        *,
        force: bool = False,
        expected_country: str | None = None,
        lane_id: int | None = None,
        node_name: str | None = None,
    ) -> EgressResult:
        result = await self.check(
            account,
            force=force,
            expected_country=expected_country,
            lane_id=lane_id,
            node_name=node_name,
        )
        if not result.ok:
            raise EgressError(result)
        return result

    def invalidate(self, slot: int) -> None:
        for key in [key for key in self._cache if key[0] == int(slot)]:
            self._cache.pop(key, None)


class EgressError(RuntimeError):
    def __init__(self, result: EgressResult) -> None:
        self.result = result
        super().__init__(f"出口校验失败: {result.error} ({result.country})")


class ProxyTraceFetcher:
    """每次核验新开一条到 trace 的短连接，杜绝切节点后复用旧代理隧道。"""

    def __init__(
        self,
        proxy_url_for_slot: Callable[[int], str] | None,
        trace_url: str,
        *,
        timeout: float = 12.0,
    ) -> None:
        self.proxy_url_for_slot = proxy_url_for_slot
        self.trace_url = trace_url
        self.timeout = timeout

    async def __call__(self, slot: int) -> str:
        return await asyncio.to_thread(self._fetch, slot)

    def _fetch(self, slot: int) -> str:
        proxy = self.proxy_url_for_slot(slot) if self.proxy_url_for_slot else ""
        handlers = []
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        request = urllib.request.Request(
            self.trace_url,
            headers={
                "Accept": "text/plain",
                "Cache-Control": "no-cache",
                "Connection": "close",
                "User-Agent": "bampiao-video-worker-egress-probe",
            },
        )
        with opener.open(request, timeout=self.timeout) as response:
            raw = response.read(65536)
        return raw.decode("utf-8", "replace")


async def wait_for_egress(
    gate: EgressGate,
    account: dict[str, Any],
    *,
    attempts: int = 3,
    delay: float = 0.5,
) -> EgressResult:
    last: EgressResult | None = None
    for index in range(max(1, attempts)):
        last = await gate.check(account, force=index > 0)
        if last.ok:
            return last
        if index + 1 < attempts:
            await asyncio.sleep(delay)
    assert last is not None
    return last
