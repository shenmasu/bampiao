"""L2 后台自动复登适配器：串行复用现有 Muse 邮箱 OTP 登录流程。"""
from __future__ import annotations

import asyncio
import importlib
import ipaddress
import re
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qs, quote, quote_plus, unquote, unquote_plus, urlsplit

from .vault import SESSION_COOKIE, _normalize_cookies


_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_EMAIL_LOCAL_RE = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
)
_MANUAL_RE = re.compile(
    r"(?i)(?:"
    r"manualactionrequired|manual[ _-]?action|"
    r"captcha|recaptcha|hcaptcha|turnstile|"
    r"verify you are human|confirm you are human|prove you are human|human verification|"
    r"face verification|verify your face|face id|selfie|"
    r"add (?:a )?(?:card|payment method)|bind (?:a )?card|bank card|credit card|"
    r"人脸|人臉|刷脸|刷臉|绑卡|綁卡|(?:绑|綁)(?:定)?(?:银行|銀行|信用)?卡|"
    r"银行卡|銀行卡|信用卡|真人|人[机機][验驗][证證]|安全[验驗][证證]"
    r")"
)
_URL_RE = re.compile(r"(?i)\b(?:https?|wss?)://[^\s<>'\"]+")
_SCHEME_REL_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9:])//[A-Za-z0-9.-]+\.[A-Za-z]{2,}[^\s<>'\"]*"
)
_QUERY_RE = re.compile(r"\?[^\s<>'\"]+")
_EMAIL_IN_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])"
)
_HEADER_RE = re.compile(
    r"(?im)\b(set-cookie|cookie|authorization|proxy-authorization)\s*:\s*[^\r\n]+"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
_SENSITIVE_NAME = (
    r"(?:cookie|set[-_]?cookie|hatch_[a-z0-9_]+|__host-[a-z0-9_-]+|"
    r"authorization|proxy-authorization|session|auth|token|secret|password|passwd|pwd|otp|code|key|"
    r"[a-z0-9]+(?:[_-]?(?:cookie|session|auth|token|secret|password|passwd|pwd|otp|code|key)))"
)
_SENSITIVE_KV_RE = re.compile(
    rf"(?i)\b({_SENSITIVE_NAME})(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;，；]+)"
)
_CN_SECRET_RE = re.compile(
    r"(密码|密碼|验证码|驗證碼|安全码|安全碼|校验码|校驗碼)"
    r"\s*(?:[：:=]|为|為|是)?\s*([A-Za-z0-9_@!#$%^&*+=./-]{4,})"
)
_OPAQUE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9._~+/=-]{8,}(?![A-Za-z0-9])")
_DIGITS_RE = re.compile(r"\d{6,}")


@dataclass
class ReloginResult:
    ok: bool
    status: str
    cookies: dict[str, str]
    cookies_exp: dict[str, int]
    reason: str
    vm_id: str = ""


def _valid_host(host: Any) -> bool:
    candidate = str(host or "").strip().rstrip(".")
    if not candidate or len(candidate) > 253:
        return False
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        pass
    try:
        if not candidate.isascii():
            candidate = candidate.encode("idna").decode("ascii")
    except UnicodeError:
        return False
    if not candidate or len(candidate) > 253:
        return False
    return all(_HOST_LABEL_RE.fullmatch(label) for label in candidate.split("."))


def _valid_email(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    email = value.strip()
    if not email or len(email) > 254 or email.count("@") != 1:
        return False
    local, domain = email.rsplit("@", 1)
    if not local or len(local) > 64 or not _EMAIL_LOCAL_RE.fullmatch(local):
        return False
    if "." not in domain or not _valid_host(domain):
        return False
    try:
        ipaddress.ip_address(domain.rstrip("."))
        return False
    except ValueError:
        return True


def validate_relogin_source(source: Any) -> tuple[bool, str]:
    if not isinstance(source, dict):
        return False, "invalid_source_type"
    if source.get("kind") != "otp_url":
        return False, "unsupported_source_kind"
    email = source.get("email")
    if not isinstance(email, str) or not email.strip():
        return False, "missing_email"
    if not _valid_email(email):
        return False, "invalid_email"
    code_url = source.get("code_url")
    if not isinstance(code_url, str) or not code_url.strip():
        return False, "missing_code_url"
    value = code_url.strip()
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        return False, "invalid_code_url"
    if not value.lower().startswith("https://"):
        return False, "code_url_requires_https"
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False, "invalid_code_url"
    if parts.scheme.lower() != "https" or not parts.hostname or not _valid_host(parts.hostname):
        return False, "invalid_code_url"
    if port == 0:
        return False, "invalid_code_url"
    return True, ""


def _secret_forms(value: Any) -> list[str]:
    if not isinstance(value, str):
        return []
    raw = value
    stripped = value.strip()
    if not stripped:
        return []
    forms = {
        raw,
        stripped,
        quote(stripped, safe=""),
        quote_plus(stripped, safe=""),
        unquote(stripped),
        unquote_plus(stripped),
    }
    try:
        parts = urlsplit(stripped)
    except ValueError:
        parts = None
    if parts is not None:
        if parts.netloc:
            forms.add(parts.netloc)
        if parts.hostname:
            forms.add(parts.hostname)
        if parts.query:
            forms.add(parts.query)
            for values in parse_qs(parts.query, keep_blank_values=True).values():
                for item in values:
                    if len(item) >= 6:
                        forms.add(item)
                        forms.add(quote(item, safe=""))
                        forms.add(unquote(item))
        path = parts.path.strip("/")
        if len(path) >= 6:
            forms.add(parts.path)
            forms.add(path)
            if parts.netloc:
                forms.add(parts.netloc + parts.path)
    return sorted((item for item in forms if len(item) >= 6), key=len, reverse=True)


def _redact_opaque(match: re.Match[str]) -> str:
    token = match.group(0)
    if token.startswith("REDACTED") and token.upper() == token:
        return token
    if len(token) >= 16:
        return "[REDACTED_SECRET]"
    if len(token) >= 8 and any(ch.isdigit() for ch in token):
        return "[REDACTED_SECRET]"
    if len(token) >= 8 and any(ch in "-_+/=" for ch in token):
        return "[REDACTED_SECRET]"
    return token


def _sanitize(message: Any, code_url: Any) -> str:
    text = str(message or "")
    if not text:
        return ""
    for form in _secret_forms(code_url):
        text = text.replace(form, "[REDACTED_URL]")
    text = _URL_RE.sub("[REDACTED_URL]", text)
    text = _SCHEME_REL_RE.sub("[REDACTED_URL]", text)
    text = _QUERY_RE.sub("?[REDACTED]", text)
    text = _EMAIL_IN_TEXT_RE.sub("[REDACTED_EMAIL]", text)
    text = _HEADER_RE.sub(lambda match: f"{match.group(1)}: [REDACTED]", text)
    text = _BEARER_RE.sub(r"\1 [REDACTED]", text)
    text = _SENSITIVE_KV_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[REDACTED]", text
    )
    text = _CN_SECRET_RE.sub(lambda match: f"{match.group(1)} [REDACTED]", text)
    text = _DIGITS_RE.sub("[REDACTED_OTP]", text)
    text = _OPAQUE_RE.sub(_redact_opaque, text)
    return text


def _reason(code: str, exc: BaseException, code_url: str) -> str:
    detail = _sanitize(f"{type(exc).__name__}: {exc}", code_url).strip().rstrip(":")
    return f"{code}: {detail}" if detail else code


def _is_manual_exception(exc: BaseException, manual_cls: Any, code_url: str) -> bool:
    if isinstance(manual_cls, type) and isinstance(exc, manual_cls):
        return True
    if any(base.__name__ == "ManualActionRequired" for base in type(exc).__mro__):
        return True
    if _MANUAL_RE.search(type(exc).__name__):
        return True
    text = str(exc or "")
    for form in _secret_forms(code_url):
        text = text.replace(form, " ")
    text = _URL_RE.sub(" ", text)
    text = _SCHEME_REL_RE.sub(" ", text)
    text = _EMAIL_IN_TEXT_RE.sub(" ", text)
    return bool(_MANUAL_RE.search(text))


def _normalize_exp(raw: Any, inherited: dict[str, int]) -> dict[str, int]:
    normalized = dict(inherited)
    if isinstance(raw, dict):
        for name, value in raw.items():
            if value is None:
                continue
            try:
                normalized[str(name)] = int(float(value))
            except (TypeError, ValueError):
                continue
    elif isinstance(raw, list):
        _, from_cookies = _normalize_cookies(raw)
        normalized.update(from_cookies)
    return normalized


def _unpack_login_result(raw: Any) -> tuple[Any, Any, str]:
    if isinstance(raw, dict):
        return raw.get("cookies"), raw.get("cookies_exp"), str(raw.get("vm_id") or "").strip()
    if isinstance(raw, (tuple, list)):
        if len(raw) >= 3:
            return raw[0], raw[1], str(raw[2] or "").strip()
        raise ValueError("invalid_login_result")
    if hasattr(raw, "cookies"):
        return (
            getattr(raw, "cookies", None),
            getattr(raw, "cookies_exp", None),
            str(getattr(raw, "vm_id", "") or "").strip(),
        )
    raise ValueError("invalid_login_result")


def _normalize_login_result(raw: Any) -> tuple[dict[str, str], dict[str, int], str]:
    raw_cookies, raw_exp, vm_id = _unpack_login_result(raw)
    cookies, inherited_exp = _normalize_cookies(raw_cookies)
    cookies_exp = _normalize_exp(raw_exp, inherited_exp)
    return cookies, cookies_exp, vm_id


def _discard_status(_message: str) -> None:
    return None


class ReloginAdapter:
    def __init__(
        self,
        site: str = "https://muse.ai",
        login_fn: Callable[..., Any] | None = None,
        logger: Any = None,
        timeout_seconds: float = 240.0,
    ) -> None:
        self.site = site
        self.login_fn = login_fn
        self.logger = logger
        self.timeout_seconds = float(timeout_seconds)
        self._lock = asyncio.Lock()

    def _module_login(self, module: Any) -> Callable[..., Any]:
        def run_login(*, email: str, code_url: str, proxy_url: str, site: str) -> Any:
            return module.otp_playwright_login(
                browser="chromium",
                proxy=proxy_url,
                site=site,
                timeout=self.timeout_seconds,
                poll=2.0,
                email=email,
                code_url=code_url,
                headless=True,
                on_status=_discard_status,
            )

        return run_login

    def _log_result(self, account_ref: str, result: ReloginResult) -> None:
        if self.logger is None:
            return
        self.logger.info(
            "relogin_result",
            account_ref=_sanitize(str(account_ref or ""), ""),
            status=result.status,
            vm_id_len=len(result.vm_id),
        )

    async def relogin(
        self,
        account_ref: str,
        relogin_source: Any,
        *,
        proxy_url: str = "",
    ) -> ReloginResult:
        valid, reason = validate_relogin_source(relogin_source)
        if not valid:
            result = ReloginResult(False, "invalid_source", {}, {}, reason)
            self._log_result(account_ref, result)
            return result

        email = str(relogin_source["email"]).strip()
        code_url = str(relogin_source["code_url"]).strip()

        async with self._lock:
            manual_cls: Any = None
            try:
                if self.login_fn is None:
                    module = importlib.import_module("video_worker.otp_login")
                    manual_cls = getattr(module, "ManualActionRequired", None)
                    login_callable = self._module_login(module)
                else:
                    login_callable = self.login_fn
            except Exception as exc:
                result = ReloginResult(
                    False,
                    "retryable_error",
                    {},
                    {},
                    _reason("login_backend_unavailable", exc, code_url),
                )
                self._log_result(account_ref, result)
                return result

            try:
                raw_result = await asyncio.wait_for(
                    asyncio.to_thread(
                        login_callable,
                        email=email,
                        code_url=code_url,
                        proxy_url=proxy_url,
                        site=self.site,
                    ),
                    timeout=self.timeout_seconds,
                )
            except TimeoutError:
                result = ReloginResult(False, "retryable_error", {}, {}, "login_timeout")
                self._log_result(account_ref, result)
                return result
            except Exception as exc:
                if _is_manual_exception(exc, manual_cls, code_url):
                    result = ReloginResult(
                        False,
                        "need_human",
                        {},
                        {},
                        _reason("manual_action_required", exc, code_url),
                    )
                else:
                    result = ReloginResult(
                        False,
                        "retryable_error",
                        {},
                        {},
                        _reason("retryable_error", exc, code_url),
                    )
                self._log_result(account_ref, result)
                return result

            try:
                cookies, cookies_exp, vm_id = _normalize_login_result(raw_result)
            except Exception as exc:
                result = ReloginResult(
                    False,
                    "retryable_error",
                    {},
                    {},
                    _reason("invalid_login_result", exc, code_url),
                )
                self._log_result(account_ref, result)
                return result

            if not cookies.get(SESSION_COOKIE, "").strip():
                result = ReloginResult(
                    False,
                    "retryable_error",
                    {},
                    {},
                    "missing_session_cookie",
                )
                self._log_result(account_ref, result)
                return result

            result = ReloginResult(True, "ok", cookies, cookies_exp, "ok", vm_id)
            self._log_result(account_ref, result)
            return result
