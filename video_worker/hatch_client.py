"""Muse Hatch/Noise transport used by the video worker.

The browser worker and this client share the same page-facing contract.  This
module owns only authentication, Noise RPC framing and file/media transport;
generation state remains in :mod:`hatch_page`.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import re
import time
import uuid
from dataclasses import dataclass, replace
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import parse_qsl, quote, urlencode, urlparse

try:
    import websockets
except ImportError:  # pragma: no cover - the production image installs requirements.txt
    websockets = None  # type: ignore[assignment]

from .hatch_noise import (
    ApplicationRequest,
    ApplicationResponse,
    CipherState,
    DecodedServiceFrame,
    EMPTY_AD,
    Header,
    NoiseReassembler,
    NoiseXXInitiator,
    SERVICE_DAEMON,
    decode_service_frame,
    decode_service_response,
    encode_service_frame_request,
    encode_service_request,
    make_message1_payload,
    split_noise_payload,
)

try:  # curl_cffi is present in the production image; tests may use httpx only.
    from curl_cffi.requests import AsyncSession as _CurlAsyncSession
except ImportError:  # pragma: no cover - exercised in minimal local environments
    _CurlAsyncSession = None

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore[assignment]


_LOGGER = logging.getLogger(__name__)


class HatchError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        self.status = status
        super().__init__(message)


class HatchBootstrapSchemaError(HatchError):
    def __init__(
        self,
        message: str,
        *,
        missing_field: str,
        candidate_keys: list[str] | None = None,
        status: int | None = None,
    ) -> None:
        self.missing_field = str(missing_field)
        self.candidate_keys = list(candidate_keys or [])
        super().__init__(message, status=status)


_BOOTSTRAP_SCHEMA_KEY_RE = re.compile(
    r'"([A-Za-z][A-Za-z0-9_]{2,47})"\s*:\s*'
)
_BOOTSTRAP_SCHEMA_HINT_RE = re.compile(
    r"(gateway|vm|auth|token|notary|locale|hatch|endpoint|session|quota|limit)",
    re.IGNORECASE,
)


def extract_bootstrap_schema_keys(html: str) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    for key in _BOOTSTRAP_SCHEMA_KEY_RE.findall(str(html or "")):
        if key in seen or not _BOOTSTRAP_SCHEMA_HINT_RE.search(key):
            continue
        seen.add(key)
        keys.append(key)
        if len(keys) >= 60:
            break
    return keys


class HatchSessionNotFound(HatchError):
    pass


class HatchVmUnavailableError(HatchError):
    """Muse SSR bootstrap returned vmAssignment=unavailable / vmResolutionIssue=retryable."""

    pass
    pass


@dataclass(slots=True)
class HatchBootstrap:
    gateway_url: str
    vm_name: str
    admission: str
    notary: str | None = None
    locale: str = "en-US"

    @property
    def vm_id(self) -> str:
        if self.vm_name:
            return self.vm_name
        return urlparse(self.gateway_url).hostname.split(".", 1)[0]

    def websocket_url(self) -> str:
        params = {
            "vm_id": self.vm_id,
            "auth_token": self.admission,
            "app_id": "hatch-web",
            "request_id": str(uuid.uuid4()),
        }
        if self.notary:
            params["notary_token"] = self.notary
        return "wss://hatch.metaaivm.com/v1/noise?" + urlencode(params)


def _cookie_header(cookies: dict[str, Any]) -> str:
    return "; ".join(
        f"{name}={value}" for name, value in cookies.items() if value is not None
    )


_DEFAULT_SSR_FIELDS: dict[str, tuple[str, ...]] = {
    "gateway_url": ("gatewayUrl",),
    "vm_name": ("vmName",),
    "auth_token": ("authToken",),
    "notary_token": ("notaryToken",),
    "viewer_locale": ("viewerLocale",),
}


def _ssr_field_aliases() -> dict[str, tuple[str, ...]]:
    aliases = dict(_DEFAULT_SSR_FIELDS)
    try:
        from .rule_engine import get_rule_engine

        raw_fields = getattr(get_rule_engine().current(), "ssr_fields", None)
    except Exception:
        return aliases
    if not isinstance(raw_fields, dict):
        return aliases
    for key in aliases:
        raw_aliases = raw_fields.get(key)
        if not isinstance(raw_aliases, (list, tuple)):
            continue
        parsed = tuple(
            item.strip()
            for item in raw_aliases
            if isinstance(item, str) and item.strip()
        )
        if parsed:
            aliases[key] = parsed
    return aliases


def _header_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("latin-1")
    return str(value)


def _header_values(raw: Any) -> list[str]:
    if raw is None:
        return []
    items = [raw] if isinstance(raw, (str, bytes)) else raw
    if not isinstance(items, (list, tuple)):
        text = _header_text(items)
        return [text] if text else []
    values: list[str] = []
    for item in items:
        if isinstance(item, (list, tuple)):
            values.extend(_header_values(item))
            continue
        if item is None:
            continue
        text = _header_text(item)
        if text:
            values.append(text)
    return values


def _set_cookie_from_pairs(pairs: Any) -> list[str]:
    if not isinstance(pairs, (list, tuple)):
        return []
    values: list[str] = []
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        name, value = pair
        if _header_text(name).strip().lower() == "set-cookie":
            values.extend(_header_values(value))
    return values


def extract_set_cookie_headers(response: Any) -> list[str]:
    headers = getattr(response, "headers", None)
    if headers is not None:
        get_list = getattr(headers, "get_list", None)
        if callable(get_list):
            try:
                values = _header_values(get_list("set-cookie"))
            except Exception:
                values = []
            if values:
                return values

    raw_headers = getattr(response, "raw_headers", None)
    if raw_headers is not None:
        values = _set_cookie_from_pairs(raw_headers)
        if values:
            return values

    if headers is None:
        return []
    if isinstance(headers, (list, tuple)):
        return _set_cookie_from_pairs(headers)
    items = getattr(headers, "items", None)
    if not callable(items):
        return []
    try:
        pairs = list(items())
    except Exception:
        return []
    values = []
    for pair in pairs:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        name, value = pair
        if _header_text(name).strip().lower() == "set-cookie":
            values.extend(_header_values(value))
    return values


def _normalized_site_host(site_host: str) -> str:
    host = str(site_host or "").strip().lower()
    if "://" in host:
        host = urlparse(host).hostname or ""
    return host.rstrip(".")


def _host_matches_site(host: str, site_host: str) -> bool:
    h = _normalized_site_host(host)
    s = _normalized_site_host(site_host)
    return bool(h and s and (h == s or h.endswith("." + s)))


def parse_set_cookie_line(
    line: str,
    *,
    site_host: str,
    now: float,
    request_host: str | None = None,
) -> tuple[str, str, int, bool] | None:
    try:
        parsed = SimpleCookie()
        parsed.load(str(line or ""))
    except (CookieError, TypeError, ValueError):
        return None
    if not parsed:
        return None
    name, morsel = next(iter(parsed.items()))
    if not name:
        return None

    domain = str(morsel["domain"] or "").strip().lower().lstrip(".").rstrip(".")
    host = _normalized_site_host(site_host)
    req_host = _normalized_site_host(request_host) if request_host is not None else None
    if req_host is not None and not _host_matches_site(req_host, host):
        return None
    if domain and not (host == domain or host.endswith("." + domain)):
        return None
    if domain and req_host is not None and not (req_host == domain or req_host.endswith("." + domain)):
        return None

    value = str(morsel.value)
    max_age_raw = str(morsel["max-age"] or "").strip()
    if max_age_raw:
        try:
            max_age = int(max_age_raw)
        except ValueError:
            max_age = None
        if max_age is not None:
            if max_age <= 0:
                return (name, "", 0, True)
            return (name, value, int(float(now) + max_age), False)

    expires_raw = str(morsel["expires"] or "").strip()
    if expires_raw:
        try:
            expires_at = parsedate_to_datetime(expires_raw)
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            expires_ts = expires_at.timestamp()
        except (TypeError, ValueError, OverflowError):
            expires_ts = None
        if expires_ts is not None:
            if expires_ts <= float(now):
                return (name, "", 0, True)
            return (name, value, int(expires_ts), False)

    return (name, value, -1, False)


class HatchAuthSession:
    """Cookie based Muse bootstrap without a Playwright context."""

    def __init__(
        self,
        cookies: dict[str, Any] | None = None,
        *,
        proxy_url: str | None = None,
        muse_site: str = "https://muse.ai",
        timeout: float = 30.0,
    ) -> None:
        self.cookies = {str(k): str(v) for k, v in (cookies or {}).items() if v}
        self.proxy_url = proxy_url
        self.muse_site = muse_site.rstrip("/")
        self.timeout = float(timeout)
        self._session: Any = None
        self._external_session: Any = None
        self._bootstrap: HatchBootstrap | None = None
        self._site_host = _normalized_site_host(muse_site)
        self._refreshed_cookies: dict[str, str] = dict(self.cookies)
        self._refreshed_exp: dict[str, int] = {}
        self._deleted_cookies: set[str] = set()
        self._cookies_dirty = False

    async def _ensure_session(self) -> Any:
        if self._session is not None:
            return self._session
        if _CurlAsyncSession is not None:
            kwargs: dict[str, Any] = {"impersonate": "chrome", "timeout": self.timeout}
            if self.proxy_url:
                kwargs["proxy"] = self.proxy_url
            try:
                self._session = _CurlAsyncSession(**kwargs)
            except TypeError:  # older curl_cffi spelling
                kwargs.pop("proxy", None)
                if self.proxy_url:
                    kwargs["proxies"] = {
                        "http": self.proxy_url,
                        "https": self.proxy_url,
                    }
                self._session = _CurlAsyncSession(**kwargs)
            self._session.cookies.update(self.cookies)
            return self._session
        if httpx is None:  # pragma: no cover
            raise HatchError("Hatch HTTP client dependency is missing")
        kwargs = {"cookies": self.cookies, "timeout": self.timeout, "follow_redirects": True}
        if self.proxy_url:
            kwargs["proxy"] = self.proxy_url
        self._session = httpx.AsyncClient(**kwargs)
        return self._session

    async def _ensure_external_session(self) -> Any:
        if self._external_session is not None:
            return self._external_session
        if _CurlAsyncSession is not None:
            kwargs: dict[str, Any] = {"impersonate": "chrome", "timeout": self.timeout}
            if self.proxy_url:
                kwargs["proxy"] = self.proxy_url
            try:
                self._external_session = _CurlAsyncSession(**kwargs)
            except TypeError:  # older curl_cffi spelling
                kwargs.pop("proxy", None)
                if self.proxy_url:
                    kwargs["proxies"] = {
                        "http": self.proxy_url,
                        "https": self.proxy_url,
                    }
                self._external_session = _CurlAsyncSession(**kwargs)
            return self._external_session
        if httpx is None:  # pragma: no cover
            raise HatchError("Hatch HTTP client dependency is missing")
        kwargs = {"timeout": self.timeout, "follow_redirects": True}
        if self.proxy_url:
            kwargs["proxy"] = self.proxy_url
        self._external_session = httpx.AsyncClient(**kwargs)
        return self._external_session

    def _is_site_url(self, url: str) -> bool:
        parsed = urlparse(str(url or "").strip())
        if not parsed.scheme and not parsed.netloc:
            return True
        return parsed.scheme.lower() in ("http", "https") and _host_matches_site(
            parsed.hostname or "", self._site_host
        )

    @staticmethod
    def _headers(referer: str) -> dict[str, str]:
        return {
            "Accept": "*/*",
            "Origin": "https://muse.ai",
            "Referer": referer,
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        session = await self._ensure_session()
        response = await getattr(session, method.lower())(
            self.muse_site + path,
            headers=kwargs.pop("headers", self._headers(self.muse_site + "/")),
            **kwargs,
        )
        self._capture_response_cookies(response, request_host=self._site_host)
        return response

    async def request_url(self, url: str, method: str = "GET", **kwargs: Any) -> Any:
        if self._is_site_url(url):
            session = await self._ensure_session()
            response = await getattr(session, method.lower())(
                url,
                headers=kwargs.pop("headers", {"Accept": "*/*", "Referer": self.muse_site + "/"}),
                **kwargs,
            )
            self._capture_response_cookies(
                response,
                request_host=_normalized_site_host(url) or self._site_host,
            )
            return response
        session = await self._ensure_external_session()
        response = await getattr(session, method.lower())(
            url,
            headers=kwargs.pop("headers", {"Accept": "*/*"}),
            **kwargs,
        )
        return response

    def _capture_response_cookies(
        self, response: Any, *, request_host: str | None = None
    ) -> None:
        raw_url = getattr(response, "url", None)
        final_host = _normalized_site_host(str(raw_url)) if raw_url is not None else ""
        if final_host and not _host_matches_site(final_host, self._site_host):
            return
        if (
            not final_host
            and request_host is not None
            and not _host_matches_site(request_host, self._site_host)
        ):
            return
        effective_host = final_host or (
            request_host if request_host is not None else self._site_host
        )
        try:
            headers = extract_set_cookie_headers(response)
        except Exception:
            return
        now = time.time()
        for line in headers:
            parsed = parse_set_cookie_line(
                line,
                site_host=self._site_host,
                now=now,
                request_host=effective_host,
            )
            if parsed is None:
                continue
            name, value, expires_at, deleted = parsed
            if deleted:
                self._refreshed_cookies.pop(name, None)
                self._refreshed_exp.pop(name, None)
                self._deleted_cookies.add(name)
                self._cookies_dirty = True
                continue

            self._deleted_cookies.discard(name)
            old_value = self._refreshed_cookies.get(name)
            old_exp = self._refreshed_exp.get(name)
            changed = old_value != value
            self._refreshed_cookies[name] = value
            if expires_at > 0:
                if old_exp is None or expires_at > old_exp:
                    self._refreshed_exp[name] = expires_at
                    changed = True
            elif old_exp is None:
                self._refreshed_exp[name] = expires_at
            if changed:
                self._cookies_dirty = True

    def export_refreshed_cookies(self) -> tuple[dict[str, str], dict[str, int], bool]:
        cookies = {
            name: value
            for name, value in self._refreshed_cookies.items()
            if name not in self._deleted_cookies
        }
        expires = {
            name: value
            for name, value in self._refreshed_exp.items()
            if name not in self._deleted_cookies
        }
        return cookies, expires, self._cookies_dirty

    @staticmethod
    def _is_login_redirect(response: Any, text: str = "") -> bool:
        final_url = str(getattr(response, "url", "") or "").lower()
        if "/login" in final_url or "auth.meta.com" in final_url:
            return True
        if text:
            lower = text[:4000].lower()
            if (
                "auth.meta.com" in lower
                or ("gatewayurl" not in lower and any(marker in lower for marker in ("/login", "use another account", "continue with email")))
            ):
                return True
        return False

    @staticmethod
    def _has_retryable_vm_issue(text: str) -> bool:
        if not text:
            return False
        return (
            bool(re.search(r'\\?"vmResolutionIssue\\?"\s*:\s*\{\s*\\?"kind\\?"\s*:\s*\\?"retryable\\?"', text))
            or bool(re.search(r'\\?"vmAssignment\\?"\s*:\s*\\?"unavailable\\?"', text))
        )

    async def bootstrap_page(self) -> HatchBootstrap:
        aliases = _ssr_field_aliases()

        def _extract(html: str) -> tuple[str | None, str | None, str | None, str | None, str]:
            def find(field: str) -> str | None:
                match = re.search(
                    rf'"{re.escape(field)}"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"',
                    html,
                )
                if not match:
                    return None
                try:
                    return json.loads('"' + match.group(1) + '"')
                except json.JSONDecodeError:
                    return match.group(1)

            def find_any(key: str) -> str | None:
                for field in aliases[key]:
                    value = find(field)
                    if value:
                        return value
                return None

            return (
                find_any("gateway_url"),
                find_any("vm_name"),
                find_any("auth_token"),
                find_any("notary_token"),
                (find_any("viewer_locale") or "en-US").replace("_", "-"),
            )

        last_text = ""
        for attempt in range(2):
            response = await self._request("GET", "/")
            status = int(getattr(response, "status_code", 0) or 0)
            text = str(getattr(response, "text", ""))
            last_text = text
            if status >= 400:
                raise HatchError(f"Muse bootstrap failed HTTP {status}", status=status)
            if self._is_login_redirect(response, text):
                raise HatchError("Muse bootstrap redirected to login", status=401)

            gw, vm, at, notary, locale = _extract(text)
            if gw and vm and at:
                value = HatchBootstrap(
                    gateway_url=gw,
                    vm_name=vm,
                    admission=at,
                    notary=notary,
                    locale=locale,
                )
                self._bootstrap = value
                return value

            if attempt == 0 and self._has_retryable_vm_issue(text):
                await asyncio.sleep(1.5)
                continue
            break

        # Disambiguate expired/403 session vs transient Hatch VM allocation issue
        try:
            check = await self.auth_check()
            check_status = int(check.get("status") or 200)
            if check_status in (401, 403) or check.get("ok") is False:
                raise HatchError(
                    f"Muse bootstrap auth invalid (HTTP {check_status})",
                    status=check_status if check_status in (401, 403) else 401,
                )
        except HatchError:
            raise
        except Exception:
            pass

        if self._has_retryable_vm_issue(last_text):
            raise HatchVmUnavailableError(
                "Muse VM assignment temporarily unavailable (retryable)",
                status=503,
            )

        missing = "gatewayUrl" if not gw else ("vmName" if not vm else "authToken")
        raise HatchBootstrapSchemaError(
            f"bootstrap field {missing!r} is missing",
            missing_field=missing,
            candidate_keys=extract_bootstrap_schema_keys(last_text),
        )

    async def wake_vm(self, bootstrap: HatchBootstrap, retry_count: int = 0) -> dict[str, Any]:
        response = await self._request(
            "POST",
            "/api/hatch/vm/wake",
            json={
                "vm_id": bootstrap.vm_id,
                "retry_count": int(retry_count),
                "connect_attempt_id": str(uuid.uuid4()),
            },
        )
        status = int(getattr(response, "status_code", 0) or 0)
        text = str(getattr(response, "text", ""))
        if self._is_login_redirect(response, text):
            raise HatchError("Muse VM wake redirected to login", status=401)
        if status >= 400:
            raise HatchError(f"Muse VM wake failed HTTP {status}", status=status)
        return response.json()

    async def refresh_hatch_token(self, bootstrap: HatchBootstrap) -> HatchBootstrap:
        response = await self._request(
            "POST",
            "/api/hatch/token",
            json={"vmAddress": bootstrap.gateway_url, "vmName": bootstrap.vm_name},
        )
        status = int(getattr(response, "status_code", 0) or 0)
        text = str(getattr(response, "text", ""))
        if self._is_login_redirect(response, text):
            raise HatchError("Muse Hatch token redirected to login", status=401)
        if status >= 400:
            raise HatchError(f"Muse Hatch token failed HTTP {status}", status=status)
        data = response.json()
        admission = data.get("token") or bootstrap.admission
        notary = data.get("notary_token") or bootstrap.notary
        if not admission:
            raise HatchError("Hatch admission credential is missing")
        self._bootstrap = replace(bootstrap, admission=admission, notary=notary)
        return self._bootstrap

    async def bootstrap_hatch(self) -> HatchBootstrap:
        bootstrap = await self.bootstrap_page()
        await self.wake_vm(bootstrap)
        return await self.refresh_hatch_token(bootstrap)

    async def auth_check(self) -> dict[str, Any]:
        response = await self._request("POST", "/api/auth/check")
        status = int(getattr(response, "status_code", 0) or 0)
        if status >= 400:
            out: dict[str, Any] = {"ok": False, "status": status}
            try:
                err_data = response.json()
            except ValueError:
                err_data = None
            if isinstance(err_data, dict):
                err_type = str(err_data.get("type") or "").strip()
                if err_type:
                    out["error_type"] = err_type[:64]
                    if "checkpoint" in err_type.lower():
                        out["checkpoint_required"] = True
            return out
        try:
            data = response.json()
        except ValueError:
            return {"ok": False, "status": status}
        if "ok" not in data:
            data["ok"] = True
        return data

    async def read_session_info(self) -> dict[str, Any]:
        response = await self._request("GET", "/api/session")
        status = int(getattr(response, "status_code", 0) or 0)
        text = str(getattr(response, "text", ""))
        if self._is_login_redirect(response, text):
            raise HatchError("Muse session redirected to login", status=401)
        if status >= 400:
            raise HatchError(f"Muse session failed HTTP {status}", status=status)
        data = response.json()
        if not isinstance(data, dict):
            raise HatchError("Muse session response is not an object")
        return data

    async def close(self) -> None:
        try:
            if self._session is not None:
                await self._session.close()
        except Exception:
            pass
        finally:
            self._session = None
        try:
            if self._external_session is not None:
                await self._external_session.close()
        except Exception:
            pass
        finally:
            self._external_session = None


@dataclass(slots=True)
class RpcResponse:
    status: int
    headers: list[Header]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8")) if self.body else None

    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def raise_for_status(self) -> "RpcResponse":
        if self.status >= 400:
            raise HatchError(f"Hatch RPC returned HTTP {self.status}: {self.text()[:300]}", status=self.status)
        return self


class _NoiseTransport:
    def __init__(self, tx: CipherState, rx: CipherState) -> None:
        self.tx = tx
        self.rx = rx
        self.next_stream_id = 1
        self.reassembler = NoiseReassembler()

    def encrypt_request(self, *, method: str, path: str, headers: list[Header], body: bytes) -> list[bytes]:
        stream_id = self.next_stream_id
        self.next_stream_id += 1
        request = ApplicationRequest(method, path, headers, body, True)
        service = encode_service_request(
            SERVICE_DAEMON, encode_service_frame_request(stream_id, request)
        )
        return [self.tx.encrypt_with_ad(EMPTY_AD, chunk) for chunk in split_noise_payload(service)]

    def decrypt_ws_frame(self, encrypted: bytes) -> DecodedServiceFrame | None:
        raw = self.rx.decrypt_with_ad(EMPTY_AD, encrypted)
        assembled = self.reassembler.feed(raw)
        if assembled is None:
            return None
        return decode_service_frame(decode_service_response(assembled))


class HatchConnection:
    def __init__(self, ws: Any, transport: _NoiseTransport, *, locale: str = "en-US") -> None:
        self.ws = ws
        self.transport = transport
        self.locale = locale
        self._streams: dict[int, asyncio.Queue] = {}
        self._send_lock = asyncio.Lock()
        self._closed = asyncio.Event()
        self._fatal: BaseException | None = None
        self._receiver_task = asyncio.create_task(self._receiver_loop())

    @classmethod
    async def connect(
        cls,
        ws_url: str,
        *,
        proxy_url: str | None = None,
        locale: str = "en-US",
        timeout: float = 30.0,
    ) -> "HatchConnection":
        if websockets is None:
            raise HatchError("websockets dependency is missing")
        ws = await websockets.connect(
            ws_url,
            proxy=proxy_url,
            max_size=None,
            open_timeout=timeout,
            ping_interval=30,
            ping_timeout=60,
        )
        try:
            noise = NoiseXXInitiator()
            _nonce, payload = make_message1_payload()
            await ws.send(noise.write_message1(payload))
            message2 = await asyncio.wait_for(ws.recv(), timeout)
            if not isinstance(message2, (bytes, bytearray)):
                raise HatchError("Noise handshake expected binary message2")
            noise.read_message2(bytes(message2))
            await ws.send(noise.write_message3(b""))
            tx, rx = noise.split()
        except BaseException:
            try:
                await ws.close()
            except Exception:
                pass
            raise
        return cls(ws, _NoiseTransport(tx, rx), locale=locale)

    def _headers(self, json_body: bool) -> list[Header]:
        headers = [Header("x-request-id", str(uuid.uuid4())), Header("x-app-id", "hatch-web"), Header("Accept-Language", self.locale)]
        if json_body:
            headers.insert(0, Header("Content-Type", "application/json"))
        return headers

    async def _receiver_loop(self) -> None:
        try:
            async for message in self.ws:
                if not isinstance(message, (bytes, bytearray)):
                    continue
                frame = self.transport.decrypt_ws_frame(bytes(message))
                if frame is not None and frame.stream_id in self._streams:
                    await self._streams[frame.stream_id].put(frame)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self._fatal = exc
        finally:
            self._closed.set()
            for queue in list(self._streams.values()):
                await queue.put(None)

    @staticmethod
    def _encode_request(method: str, path: str, params: dict[str, Any] | None) -> tuple[str, bytes, bool]:
        if method.upper() == "GET":
            query = urlencode(params or {}, doseq=True)
            return (path + ("&" if "?" in path else "?") + query if query else path), b"", False
        return path, json.dumps(params or {}, ensure_ascii=False, separators=(",", ":")).encode(), True

    async def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 60.0,
    ) -> RpcResponse:
        path, body, json_body = self._encode_request(method, path, params)
        if self._closed.is_set():
            raise HatchError("Noise connection is closed")
        async with self._send_lock:
            stream_id = self.transport.next_stream_id
            frames = self.transport.encrypt_request(
                method=method.upper(), path=path, headers=self._headers(json_body), body=body
            )
            queue: asyncio.Queue = asyncio.Queue()
            self._streams[stream_id] = queue
            try:
                for frame in frames:
                    await self.ws.send(frame)
            except BaseException:
                self._streams.pop(stream_id, None)
                raise
        status = 0
        headers: list[Header] = []
        chunks = bytearray()
        try:
            async with asyncio.timeout(timeout):
                while True:
                    frame = await queue.get()
                    if frame is None:
                        raise HatchError("Noise connection closed during RPC")
                    if frame.kind == "reset":
                        code, reason = frame.payload
                        raise HatchError(f"Hatch stream reset {code}: {reason}")
                    if frame.kind == "response":
                        response: ApplicationResponse = frame.payload
                        status, headers = response.status, response.headers or []
                        chunks.extend(response.body)
                        if response.end_body:
                            break
                    elif frame.kind == "body_chunk":
                        data, end_body = frame.payload
                        chunks.extend(data)
                        if end_body:
                            break
        finally:
            self._streams.pop(stream_id, None)
        return RpcResponse(status, headers, bytes(chunks))

    async def subscribe(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        path, body, json_body = self._encode_request(method, path, params)
        if self._closed.is_set():
            raise HatchError("Noise connection is closed")
        async with self._send_lock:
            stream_id = self.transport.next_stream_id
            frames = self.transport.encrypt_request(
                method=method.upper(), path=path, headers=self._headers(json_body), body=body
            )
            queue: asyncio.Queue = asyncio.Queue()
            self._streams[stream_id] = queue
            try:
                for frame in frames:
                    await self.ws.send(frame)
            except BaseException:
                self._streams.pop(stream_id, None)
                raise
        buffer = bytearray()
        try:
            while True:
                frame = await (queue.get() if timeout is None else asyncio.wait_for(queue.get(), timeout))
                if frame is None:
                    raise HatchError("Noise connection closed during subscription")
                if frame.kind == "reset":
                    code, reason = frame.payload
                    raise HatchError(f"Hatch subscription reset {code}: {reason}")
                end_body = False
                if frame.kind == "response":
                    response: ApplicationResponse = frame.payload
                    if response.status >= 400:
                        raise HatchError(f"Hatch subscription HTTP {response.status}", status=response.status)
                    buffer.extend(response.body)
                    end_body = response.end_body
                elif frame.kind == "body_chunk":
                    data, end_body = frame.payload
                    buffer.extend(data)
                while b"\n" in buffer:
                    line, _, rest = buffer.partition(b"\n")
                    buffer[:] = rest
                    if line.strip():
                        yield json.loads(line)
                if end_body:
                    if buffer.strip():
                        yield json.loads(buffer)
                    return
        finally:
            self._streams.pop(stream_id, None)

    async def close(self) -> None:
        try:
            if not self._closed.is_set():
                await self.ws.close()
        except Exception:
            pass
        finally:
            self._closed.set()
            if not self._receiver_task.done():
                self._receiver_task.cancel()
            try:
                await self._receiver_task
            except BaseException:
                pass


def normalize_remote_path(value: str) -> str:
    text = str(value or "").strip()
    parsed = urlparse(text)
    if parsed.scheme in {"sandbox", "file"}:
        text = f"{parsed.netloc}/{parsed.path.lstrip('/')}" if parsed.netloc else parsed.path
    text = text.split("?", 1)[0].split("#", 1)[0].replace("\\", "/")
    text = re.sub(r"/+", "/", text).lstrip("/")
    parts = [part for part in text.split("/") if part]
    if "workspace" in parts:
        parts = parts[parts.index("workspace") :]
    return "/".join(parts)


class HatchFilesystem:
    CHUNK_SIZE = 512 * 1024

    def __init__(self, connection: HatchConnection) -> None:
        self.connection = connection

    async def write_chunk(self, path: str, data: bytes, *, overwrite: bool, append: bool) -> dict[str, Any] | None:
        response = await self.connection.request(
            "POST",
            "/fs/write",
            {
                "path": normalize_remote_path(path),
                "data_base64": base64.b64encode(data).decode("ascii"),
                "overwrite": overwrite,
                "append": append,
                "create_parent": overwrite,
            },
            timeout=120,
        )
        response.raise_for_status()
        return response.json()

    async def upload_file(self, local_path: Path, remote_path: str) -> str:
        target = normalize_remote_path(remote_path)
        with Path(local_path).open("rb") as handle:
            index = 0
            while True:
                chunk = handle.read(self.CHUNK_SIZE)
                if not chunk:
                    break
                await self.write_chunk(target, chunk, overwrite=index == 0, append=index > 0)
                index += 1
        if index == 0:
            await self.write_chunk(target, b"", overwrite=True, append=False)
        return target

    async def raw(self, path: str, *, timeout: float = 300.0) -> bytes:
        response = await self.connection.request(
            "GET", "/fs/raw/" + quote(normalize_remote_path(path), safe="/"), timeout=timeout
        )
        response.raise_for_status()
        return response.body

    async def idea_media(self, handle: str, *, params: dict[str, str] | None = None, timeout: float = 300.0) -> bytes:
        response = await self.connection.request(
            "GET", "/api/idea-cards/media/" + quote(handle, safe=""), params or {}, timeout=timeout
        )
        response.raise_for_status()
        return response.body

    async def idea_media_from_url(self, value: str, *, timeout: float = 300.0) -> bytes:
        parsed = urlparse(value)
        marker = "/idea-cards/media/"
        if marker not in parsed.path:
            raise ValueError("not an idea-cards media URL")
        return await self.idea_media(
            parsed.path.split(marker, 1)[1].strip("/"),
            params=dict(parse_qsl(parsed.query, keep_blank_values=True)),
            timeout=timeout,
        )

    async def media_url(self, value: str, *, timeout: float = 300.0) -> bytes:
        parsed = urlparse(value)
        if not parsed.path:
            raise ValueError("missing media URL path")
        params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        response = await self.connection.request(
            "GET", parsed.path, params or None, timeout=timeout
        )
        response.raise_for_status()
        return response.body


_EXPLICIT_MIME_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".opus": "audio/opus",
    ".3gp": "video/3gpp",
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def _mime_for(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in _EXPLICIT_MIME_TYPES:
        return _EXPLICIT_MIME_TYPES[suffix]
    value = mimetypes.guess_type(path.name)[0]
    if value:
        return value
    return "application/octet-stream"


class HatchClient:
    INLINE_IMAGE_LIMIT = 3_500_000
    active_connections: int = 0

    def __init__(
        self,
        account: dict[str, Any],
        config: Any,
        *,
        logger: Any = None,
        proxy_url: str | None = None,
        binding: Any = None,
    ) -> None:
        self.account = account
        self.config = config
        self.logger = logger
        if binding is not None:
            resolved_proxy_url = str(getattr(binding, "proxy_url", "") or "")
        elif proxy_url is not None:
            resolved_proxy_url = proxy_url
        elif config.proxy_enabled:
            resolved_proxy_url = config.proxy_url_for_slot(
                int(account.get("slot") or 0)
            )
        else:
            resolved_proxy_url = None
        self.auth = HatchAuthSession(
            account.get("cookies") or {},
            proxy_url=resolved_proxy_url,
            muse_site=config.muse_site,
        )
        self.connection: HatchConnection | None = None
        self.fs: HatchFilesystem | None = None
        self.bootstrap: HatchBootstrap | None = None
        self.session_id: str | None = None
        self._active_counted: bool = False

    def export_refreshed_cookies(self) -> tuple[dict[str, str], dict[str, int], bool]:
        return self.auth.export_refreshed_cookies()

    @staticmethod
    def _is_retryable_ws_error(exc: BaseException) -> bool:
        if isinstance(exc, TimeoutError):
            return True
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (502, 503, 504):
            return True
        text = str(exc)
        return any(code in text for code in ("HTTP 502", "HTTP 503", "HTTP 504"))

    async def connect(self) -> None:
        if self.connection is not None and self.fs is not None:
            closed = getattr(self.connection, "_closed", None)
            try:
                already_closed = bool(closed.is_set()) if closed is not None else False
            except Exception:
                already_closed = False
            if not already_closed:
                return
        try:
            base_bootstrap = await self.auth.bootstrap_page()
            last_exc: BaseException | None = None
            for attempt in range(4):
                await self.auth.wake_vm(base_bootstrap, retry_count=attempt)
                self.bootstrap = await self.auth.refresh_hatch_token(base_bootstrap)
                try:
                    self.connection = await HatchConnection.connect(
                        self.bootstrap.websocket_url(),
                        proxy_url=self.auth.proxy_url,
                        locale=self.bootstrap.locale,
                    )
                    self.fs = HatchFilesystem(self.connection)
                    if not getattr(self, "_active_counted", False):
                        HatchClient.active_connections = int(HatchClient.active_connections) + 1
                        self._active_counted = True
                    return
                except BaseException as exc:
                    last_exc = exc
                    if attempt >= 3 or not self._is_retryable_ws_error(exc):
                        raise
                    await asyncio.sleep(min(4.0, 2.0 + attempt))
            if last_exc is not None:
                raise last_exc
        except BaseException:
            await self.close()
            raise

    async def reconnect(self) -> None:
        await self.close_connection()
        await self.connect()

    async def close_connection(self) -> None:
        counted = bool(getattr(self, "_active_counted", False))
        try:
            if self.connection is not None:
                await self.connection.close()
        finally:
            if counted:
                HatchClient.active_connections = max(0, int(HatchClient.active_connections) - 1)
                self._active_counted = False
            self.connection = None
            self.fs = None

    def _conn(self) -> HatchConnection:
        if self.connection is None:
            raise HatchError("Hatch connection is not open")
        return self.connection

    def _fs(self) -> HatchFilesystem:
        if self.fs is None:
            raise HatchError("Hatch filesystem is not open")
        return self.fs

    async def auth_check(self) -> dict[str, Any]:
        return await self.auth.auth_check()

    async def bootstrap_page(self) -> HatchBootstrap:
        return await self.auth.bootstrap_page()

    async def probe_health(self) -> dict[str, Any]:
        """Lightweight HTTP-only health check (zero Playwright, zero video quota)."""
        check = await self.auth.auth_check()
        auth_status = int(check.get("status") or 200)
        if auth_status in (401, 403) or check.get("ok") is False:
            return {"ok": False, "reason": "auth_failed", "auth_status": auth_status}
        response = await self.auth._request("GET", "/")
        status = int(getattr(response, "status_code", 0) or 0)
        text = str(getattr(response, "text", ""))
        if status in (401, 403) or self.auth._is_login_redirect(response, text):
            return {"ok": False, "reason": "auth_failed", "auth_status": status or 401}
        if status >= 400:
            return {"ok": False, "reason": "http_error", "auth_status": status}
        aliases = _ssr_field_aliases()

        def has_field(key: str) -> bool:
            return any(
                re.search(
                    rf'\\?"{re.escape(field)}\\?"\s*:\s*\\?"[^"\\]+',
                    text,
                )
                for field in aliases[key]
            )

        has_gw = has_field("gateway_url")
        has_at = has_field("auth_token")
        if has_gw and has_at:
            return {"ok": True, "reason": "ok", "auth_status": 200}
        if self.auth._has_retryable_vm_issue(text):
            return {"ok": False, "reason": "vm_unavailable", "auth_status": 200}
        return {"ok": False, "reason": "bootstrap_incomplete", "auth_status": 200}

    async def read_session_info(self) -> dict[str, Any]:
        return await self.auth.read_session_info()

    async def read_quota(self) -> dict[str, Any]:
        info = await self.read_session_info()
        for key in ("quota", "usage", "plan", "account"):
            value = info.get(key)
            if isinstance(value, dict) and ("meters" in value or "week_quota" in value):
                return value
        return info

    @staticmethod
    def _is_reconnectable_rpc_error(exc: BaseException) -> bool:
        if isinstance(exc, HatchSessionNotFound):
            return False
        if isinstance(exc, HatchError) and exc.status in (502, 503, 504):
            return True
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return True
        text = str(exc).lower()
        return any(
            token in text
            for token in (
                "connection is not open",
                "hatch connection closed",
                "http 502",
                "http 503",
                "http 504",
                "service unavailable",
                "bad gateway",
                "gateway timeout",
            )
        )

    async def _run_reconnectable(
        self,
        action: Callable[[], Awaitable[Any]],
        *,
        attempts: int = 3,
    ) -> Any:
        last_exc: BaseException | None = None
        for attempt in range(attempts):
            try:
                if self.connection is None or self.connection._closed.is_set():
                    await self.reconnect()
                return await action()
            except BaseException as exc:
                last_exc = exc
                if attempt + 1 >= attempts or not self._is_reconnectable_rpc_error(exc):
                    raise
                await asyncio.sleep(min(4.0, 1.0 + attempt))
                await self.reconnect()
        assert last_exc is not None
        raise last_exc

    async def sessions_list(self) -> dict[str, Any]:
        async def _call() -> dict[str, Any]:
            response = await self._conn().request("GET", "/api/session/list", {})
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, dict) else {"sessions": data}

        return await self._run_reconnectable(_call)

    async def history(self, *, session_id: str | None = None, limit: int = 80) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit), "transcript_mode": "messages"}
        if session_id:
            params["session_id"] = session_id

        async def _call() -> dict[str, Any]:
            response = await self._conn().request("GET", "/chat/history", params)
            if response.status == 404:
                raise HatchSessionNotFound(
                    f"Hatch RPC returned HTTP 404: {response.text()[:200]}", status=404
                )
            response.raise_for_status()
            data = response.json()
            return data if isinstance(data, dict) else {"chat_events": data}

        return await self._run_reconnectable(_call)

    async def download_raw(self, path: str, *, timeout: float = 300.0) -> bytes:
        return await self._run_reconnectable(lambda: self._fs().raw(path, timeout=timeout))

    async def download_idea_media(
        self, handle: str, *, params: dict[str, str] | None = None, timeout: float = 300.0
    ) -> bytes:
        return await self._run_reconnectable(
            lambda: self._fs().idea_media(handle, params=params, timeout=timeout)
        )

    async def download_idea_media_url(self, value: str, *, timeout: float = 300.0) -> bytes:
        return await self._run_reconnectable(lambda: self._fs().idea_media_from_url(value, timeout=timeout))

    async def download_media_url(self, value: str, *, timeout: float = 300.0) -> bytes:
        return await self._run_reconnectable(lambda: self._fs().media_url(value, timeout=timeout))

    async def _file_part(self, path: Path, index: int) -> dict[str, Any]:
        raw = path.read_bytes()
        mime = _mime_for(path)
        if mime.startswith("image/") and len(raw) <= self.INLINE_IMAGE_LIMIT:
            return {
                "type": "image",
                "mime_type": mime,
                "data_base64": base64.b64encode(raw).decode("ascii"),
                "filename": path.name,
            }
        remote = f"workspace/user/media_library/video-worker/{uuid.uuid4().hex}-{index}-{path.name}"
        await self._run_reconnectable(lambda: self._fs().upload_file(path, remote))
        return {
            "type": "file_ref",
            "path": remote,
            "mime_type": mime,
            "filename": path.name,
            "bytes_len": len(raw),
        }

    async def chat_stream(
        self,
        prompt: str,
        *,
        input_paths: list[Path] | None = None,
        session_id: str | None = None,
        timeout: float = 120.0,
    ) -> list[dict[str, Any]]:
        parts = [await self._file_part(path, index) for index, path in enumerate(input_paths or [])]
        has_file_ref = any(str(part.get("type") or "") == "file_ref" for part in parts)
        has_av_file_ref = any(
            str(part.get("type") or "") == "file_ref"
            and str(part.get("mime_type") or "").startswith(("video/", "audio/"))
            for part in parts
        )
        effective_timeout = float(timeout)
        if has_file_ref and effective_timeout < 120.0:
            effective_timeout = 120.0
        if has_av_file_ref and effective_timeout < 180.0:
            effective_timeout = 180.0
        parts.append({"type": "text", "text": prompt})
        payload: dict[str, Any] = {
            "items": parts,
            "node_id": str(self.account.get("account_ref") or uuid.uuid4()),
            "capabilities": ["chat_cancel", "delta_stream", "custom_reactions"],
        }
        if session_id:
            payload["session_id"] = session_id
        events: list[dict[str, Any]] = []
        started = time.monotonic()
        try:
            async with asyncio.timeout(effective_timeout):
                async for event in self._conn().subscribe("POST", "/chat/stream", payload):
                    if isinstance(event, dict):
                        events.append(event)
        except TimeoutError as exc:
            elapsed = max(0.0, time.monotonic() - started)
            msg = (
                f"Hatch chat_stream timed out after {elapsed:.2f}s "
                f"(events={len(events)}, has_file_ref={has_file_ref}, "
                f"has_av_file_ref={has_av_file_ref}, timeout={effective_timeout:.1f}s)"
            )
            _LOGGER.warning(msg)
            app_logger = getattr(self, "logger", None)
            if app_logger is not None:
                try:
                    warn_fn = getattr(app_logger, "warning", None)
                    if callable(warn_fn):
                        warn_fn(msg)
                    else:
                        log_fn = getattr(app_logger, "log", None)
                        if callable(log_fn):
                            log_fn(
                                "hatch_chat_stream_timeout",
                                level="warning",
                                message=msg,
                                events=len(events),
                                has_file_ref=has_file_ref,
                                has_av_file_ref=has_av_file_ref,
                                elapsed_seconds=round(elapsed, 3),
                            )
                except Exception:
                    pass
            if not events:
                raise TimeoutError(msg) from exc
        return events

    async def close(self) -> None:
        try:
            await self.close_connection()
        finally:
            await self.auth.close()
