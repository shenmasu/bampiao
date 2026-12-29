from __future__ import annotations

import asyncio
import ipaddress
import time
from typing import Any
from urllib.parse import urlsplit

from .config import WorkerConfig


class BrowserSlotError(ValueError):
    """账号 slot 缺失、无效或越界，不能创建浏览器上下文。"""


def build_cookie_jar(
    cookies: dict[str, Any] | None,
    expires: dict[str, Any] | None,
    site: str,
) -> list[dict[str, Any]]:
    site = str(site or "").rstrip("/")
    # 主机名不带端口：本地假页面是 127.0.0.1:端口，带着端口既认不出是 IP，也当不了 cookie 域。
    host = urlsplit(site).hostname or site.split("://", 1)[-1].split("/", 1)[0]
    jar: list[dict[str, Any]] = []
    now = int(time.time())
    secure = site.startswith("https://")
    try:
        ipaddress.ip_address(host)
        host_is_ip = True
    except ValueError:
        host_is_ip = host == "localhost"
    for name, value in (cookies or {}).items():
        if not value:
            continue
        try:
            exp = int(float((expires or {}).get(name) or 0))
        except (TypeError, ValueError):
            exp = 0
        if exp <= now:
            # 到期未知或已过：按会话 cookie（-1）加，照样发给 Muse，但不编造到期时刻。
            # 编出来的"现在 + 7 天"会在交片写回时被当成真值存进号库，管理台显示假的会话到期。
            exp = -1
        name = str(name)
        value = str(value)
        if host_is_ip:
            jar.append(
                {
                    "name": name,
                    "value": value,
                    "url": site + "/",
                    "secure": False,
                    "expires": exp,
                }
            )
            continue
        if name.startswith("__Host-"):
            # __Host- 只能 host-only、path=/：用 url 定位即可。Playwright 规定 url 与 path/domain
            # 只能二选一，同时给会整批拒收。
            jar.append(
                {
                    "name": name,
                    "value": value,
                    "url": site + "/",
                    "secure": secure,
                    "expires": exp,
                }
            )
            continue
        for domain in ("." + host, host):
            jar.append(
                {
                    "name": name,
                    "value": value,
                    "domain": domain,
                    "path": "/",
                    "secure": secure,
                    "expires": exp,
                }
            )
    return jar


def _number(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _open_pages(context: Any) -> int:
    try:
        return len(getattr(context, "pages", None) or [])
    except Exception:  # noqa: BLE001 - 假上下文或已关闭的上下文
        return 0


class BrowserManager:
    """一个 Chromium，每个账号一个独立 BrowserContext，代理走它所在槽位的出口。

    一个槽位可以挂多个号，所以上下文按号分，不按槽位分：按槽位分会让同槽位的号共用 cookie。
    """

    def __init__(self, config: WorkerConfig, logger: Any = None) -> None:
        self.config = config
        self.logger = logger
        self._playwright: Any = None
        self._browser: Any = None
        self._contexts: dict[str, Any] = {}
        self._context_meta: dict[str, tuple[int, float, str]] = {}
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if self._browser is not None:
            return
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        launch_args = [
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--no-pings",
            "--disable-default-apps",
            "--no-first-run",
            "--no-default-browser-check",
            "--no-sandbox",
        ]
        kwargs: dict[str, Any] = {
            "headless": self.config.browser_headless,
            "args": launch_args,
        }
        if self.config.browser_channel:
            kwargs["channel"] = self.config.browser_channel
        try:
            self._browser = await self._playwright.chromium.launch(**kwargs)
        except Exception:
            if "channel" not in kwargs:
                raise
            kwargs.pop("channel")
            kwargs["channel"] = "msedge"
            self._browser = await self._playwright.chromium.launch(**kwargs)

    @staticmethod
    def _meta_parts(
        meta: Any,
        *,
        default_lane: int,
        default_proxy: str,
    ) -> tuple[int, float, str]:
        if isinstance(meta, (list, tuple)) and len(meta) >= 2:
            try:
                lane = int(meta[0])
                created = float(meta[1])
                proxy = str(meta[2] or "") if len(meta) >= 3 else default_proxy
                return lane, created, proxy
            except (TypeError, ValueError):
                pass
        return default_lane, 0.0, default_proxy

    async def context_for(
        self,
        account: dict[str, Any],
        *,
        binding: Any = None,
    ) -> Any:
        if binding is not None:
            try:
                slot = int(binding.lane_id)
            except (AttributeError, TypeError, ValueError) as exc:
                raise BrowserSlotError("binding lane_id 无效，拒绝复用浏览器上下文") from exc
            proxy_url = str(binding.proxy_url or "")
            if slot != -1 and (slot < 0 or slot >= self.config.pin_count):
                raise BrowserSlotError("binding lane_id 越界，拒绝复用浏览器上下文")
            proxy = {"server": proxy_url} if proxy_url else None
        else:
            raw_slot = account.get("slot")
            if raw_slot is None:
                raise BrowserSlotError("账号缺少 slot，拒绝复用浏览器上下文")
            try:
                slot = int(raw_slot)
            except (TypeError, ValueError) as exc:
                raise BrowserSlotError("账号 slot 无效，拒绝复用浏览器上下文") from exc
            if slot < 0 or slot >= self.config.pin_count:
                raise BrowserSlotError("账号 slot 越界，拒绝复用浏览器上下文")
            proxy_url = (
                self.config.proxy_url_for_slot(slot)
                if self.config.proxy_enabled
                else ""
            )
            proxy = {"server": proxy_url} if self.config.proxy_enabled else None
        key = self.context_key(account)
        async with self._lock:
            context = self._contexts.get(key)
            if context is not None:
                meta_lane, created, meta_proxy = self._meta_parts(
                    self._context_meta.get(key),
                    default_lane=slot,
                    default_proxy=proxy_url,
                )
                stale = (
                    meta_lane != slot
                    or meta_proxy != proxy_url
                    or _number(account.get("imported_at")) > created
                )
                if not stale or _open_pages(context):
                    # 有页面开着（正在出片）就先用旧的，等页面都关了下次再换，不打断任务。
                    return context
                self._contexts.pop(key, None)
                self._context_meta.pop(key, None)
                try:
                    await context.close()
                except Exception:  # noqa: BLE001 - 旧上下文关不掉也要换新的
                    pass
                if self.logger:
                    self.logger.info("context_retired", slot=slot, account_ref=account.get("account_ref"))
            await self.start()
            context = await self._browser.new_context(
                proxy=proxy,
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                viewport={"width": 1280, "height": 800},
            )
            cookies = account.get("cookies") or {}
            expires = account.get("cookies_exp") or {}
            site = self.config.muse_site
            jar = build_cookie_jar(cookies, expires, site)
            if jar:
                try:
                    await context.add_cookies(jar)
                except Exception as exc:
                    # 本地假页面用 HTTP，secure cookie 会被浏览器拒绝，改用普通 cookie。
                    # 退回后 cookie 都没了到期时间，必须留一行日志，不能静默。
                    if self.logger:
                        self.logger.error(
                            "cookie_jar_fallback",
                            slot=slot,
                            account_ref=account.get("account_ref"),
                            error=type(exc).__name__,
                        )
                    plain = [
                        {
                            "name": str(name),
                            "value": str(value),
                            "url": site + "/",
                        }
                        for name, value in cookies.items()
                        if value
                    ]
                    await context.add_cookies(plain)
            self._contexts[key] = context
            self._context_meta[key] = (slot, time.time(), proxy_url)
            if self.logger:
                self.logger.info("context_ready", slot=slot, account_ref=account.get("account_ref"))
            return context

    @staticmethod
    def context_key(account: dict[str, Any]) -> str:
        ref = str(account.get("account_ref") or "")
        return ref or f"slot-{account.get('slot')}"

    def context_created_at(self, account: dict[str, Any]) -> float:
        """这个号当前上下文是什么时候建的；没开过返回 0。"""
        meta = self._context_meta.get(self.context_key(account))
        return self._meta_parts(meta, default_lane=-1, default_proxy="")[1]

    def invalidate_slot(self, slot: int) -> None:
        """节点切换后让该槽位的上下文在空闲时重建，避免复用旧代理连接。"""
        target = int(slot)
        for key, meta in list(self._context_meta.items()):
            meta_lane, created, proxy_url = self._meta_parts(
                meta,
                default_lane=-1,
                default_proxy="",
            )
            if meta_lane == target:
                self._context_meta[key] = (-1, created, proxy_url)

    async def new_page(
        self,
        account: dict[str, Any],
        *,
        binding: Any = None,
    ) -> Any:
        context = await self.context_for(account, binding=binding)
        return await context.new_page()

    async def close_lane_contexts(self, lane_id: int) -> bool:
        target = int(lane_id)
        async with self._lock:
            matched: list[str] = []
            for key, meta in list(self._context_meta.items()):
                meta_lane, _, _ = self._meta_parts(
                    meta,
                    default_lane=-1,
                    default_proxy="",
                )
                if meta_lane != target:
                    continue
                context = self._contexts.get(key)
                if context is not None and _open_pages(context) > 0:
                    return False
                matched.append(key)
            for key in matched:
                context = self._contexts.pop(key, None)
                self._context_meta.pop(key, None)
                if context is not None:
                    try:
                        await context.close()
                    except Exception as exc:
                        if self.logger:
                            self.logger.error(
                                "context_close_failed",
                                lane_id=target,
                                error=type(exc).__name__,
                            )
            return True

    async def context_cookies(self, account: dict[str, Any]) -> list[dict[str, Any]]:
        """已开着的上下文里这个号当前的 cookie（含 Muse 刚续过的）；没开过就返回空表。"""
        context = self._contexts.get(self.context_key(account))
        if context is None:
            return []
        return list(await context.cookies())

    async def close_context(self, key: str) -> None:
        context = self._contexts.pop(str(key), None)
        self._context_meta.pop(str(key), None)
        if context is not None:
            await context.close()

    def active_context_count(self) -> int:
        return len(self._contexts)

    async def close(self) -> None:
        for key in list(self._contexts):
            await self.close_context(key)
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        if self._playwright is not None:
            await self._playwright.stop()
            self._playwright = None
