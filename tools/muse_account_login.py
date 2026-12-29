#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Muse 加号助手：弹出干净浏览器登录，校验会话后写入本地收件箱。

出口地区不限，只拦中国大陆和测不出地区的情况。Worker 导入后按登录国家安排出口。
日志和终端输出永远不包含 cookie 值。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import os
import re
import shutil
import struct
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import parse_qs, urlparse

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from _muse_inbox import (  # type: ignore
        ESSENTIAL_COOKIES,
        MuseInboxError,
        add_target_args,
        build_account_record,
        deliver_account,
        normalize_egress,
        redact,
        resolve_inbox,
    )
else:
    from ._muse_inbox import (
        ESSENTIAL_COOKIES,
        MuseInboxError,
        add_target_args,
        build_account_record,
        deliver_account,
        normalize_egress,
        redact,
        resolve_inbox,
    )


DEFAULT_SITE = "https://muse.ai"
DEFAULT_TIMEOUT = 15 * 60.0
DEFAULT_POLL = 2.0
TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
BLOCKED_LOC = ("CN",)
PROFILE_PREFIX = "muse-login-"
DEFAULT_PROXY = os.environ.get("MUSE_PROXY", "").strip()
ONE_TAP_COOKIE = "__Host-hatch_one_tap"
BATCH_SEP = "----"
TOTP_PERIOD = 30
TOTP_DIGITS = 6


class LoginTimeout(RuntimeError):
    pass


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def cookies_for_host(cookies: Iterable[Mapping[str, Any]], host: str) -> tuple[dict[str, str], dict[str, int]]:
    """把 context.cookies() 的列表过滤成 muse.ai 的名值表和到期秒表。

    同名 cookie 可能在 .muse.ai 和 muse.ai 各有一份：取到期更晚的，一样晚就取主机级那份。
    """
    host = host.lower()
    best: dict[str, tuple[tuple[float, bool], str]] = {}
    for cookie in cookies or []:
        raw_domain = str(cookie.get("domain") or "").lower()
        domain = raw_domain.lstrip(".")
        if not domain or (domain != host and not host.endswith("." + domain)):
            continue
        name = str(cookie.get("name") or "")
        value = cookie.get("value")
        if not name or value is None:
            continue
        try:
            expires = max(0.0, float(cookie.get("expires") or 0))
        except (TypeError, ValueError):
            expires = 0.0
        rank = (expires, raw_domain == host)
        if name not in best or rank > best[name][0]:
            best[name] = (rank, str(value))
    jar = {name: value for name, (_rank, value) in best.items()}
    exp = {name: int(rank[0]) for name, (rank, _value) in best.items() if rank[0] > 0}
    return jar, exp


def vm_id_from_session(body: Any) -> str:
    """会话正常（assigned）且带 vm_id 才算成功。"""
    if not isinstance(body, Mapping):
        return ""
    if body.get("status") != "assigned":
        return ""
    vm = body.get("vm_id")
    return vm.strip() if isinstance(vm, str) and vm.strip() else ""


def poll_and_verify(
    *,
    read_cookies: Callable[[], tuple[dict[str, str], dict[str, int]]],
    open_thread: Callable[[], None],
    verify_session: Callable[[], str],
    interval: float = DEFAULT_POLL,
    timeout: float = DEFAULT_TIMEOUT,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, str], dict[str, int], str]:
    """每 2 秒轮询 cookie；核心 cookie 齐全后打开 /thread/new 并校验会话。"""
    started = now()
    opened = False
    while True:
        cookies, exp = read_cookies()
        if cookies.get("hatch_sess") and not opened:
            try:
                open_thread()
                opened = True
            except Exception:  # noqa: BLE001 - 页面还没就绪时下轮再试
                opened = False
        if all(cookies.get(name) for name in ESSENTIAL_COOKIES):
            if not opened:
                try:
                    open_thread()
                    opened = True
                except Exception:  # noqa: BLE001
                    opened = False
                cookies, exp = read_cookies()
            try:
                vm_id = verify_session()
            except Exception:  # noqa: BLE001 - 会话接口暂不可用时继续轮询
                vm_id = ""
            if vm_id:
                cookies, exp = read_cookies()
                return cookies, exp, vm_id
        if now() - started >= timeout:
            raise LoginTimeout("登录超时（15 分钟），未等到有效的 Muse 会话")
        sleep(interval)


def _verify_session_with_context(context: Any, site: str) -> str:
    resp = context.request.get(f"{site}/api/session", timeout=12_000)
    if resp.status != 200:
        return ""
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 - 返回非 JSON 视为会话未确认
        return ""
    return vm_id_from_session(body)


def check_egress(context: Any) -> str:
    """登录前先看这个窗口从哪个国家出去，返回两位国家代码。地区不限；
    中国大陆（代理没生效）和测不出地区时不打开 Muse。"""
    text = context.request.get(TRACE_URL, timeout=20_000).text()
    match = re.search(r"^loc=([A-Za-z]{2})\s*$", text, re.M)
    loc = match.group(1).upper() if match else ""
    if not loc:
        raise MuseInboxError("测不出当前出口在哪个国家，没有打开 Muse；先确认代理开着")
    if loc in BLOCKED_LOC:
        raise MuseInboxError(f"当前出口在 {loc}，代理没生效，没有打开 Muse")
    return loc


def parse_account_line(line: str) -> tuple[str, str, str]:
    """解析一条批量账号行；错误信息不回显原行。"""
    text = str(line or "").strip()
    if not text or text.startswith("#"):
        raise MuseInboxError("账号行不能为空")
    email, sep1, rest = text.partition(BATCH_SEP)
    password, sep2, twofa = rest.partition(BATCH_SEP)
    if not (sep1 and sep2 and email.strip() and password and twofa.strip()):
        raise MuseInboxError("账号行格式应为 email----password----2fa_url")
    if "@" not in email:
        raise MuseInboxError("账号行里的邮箱不正确")
    return email.strip(), password, twofa.strip()


def read_account_file(path: str) -> list[tuple[str, str, str]]:
    if path == "-":
        text = sys.stdin.read()
    else:
        with open(path, encoding="utf-8-sig") as fh:
            text = fh.read()
    return [
        parse_account_line(line)
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def totp_secret(ref: str) -> str:
    text = str(ref or "").strip()
    parsed = urlparse(text)
    if parsed.scheme in ("http", "https"):
        parts = [part for part in parsed.path.split("/") if part]
        if not parts:
            raise MuseInboxError("2FA 链接里没有密钥")
        secret = parts[-1]
    elif parsed.scheme == "otpauth":
        secret = (parse_qs(parsed.query).get("secret") or [""])[0]
    else:
        secret = text
    secret = secret.strip().upper().replace(" ", "").rstrip("=")
    if not re.fullmatch(r"[A-Z2-7]+", secret or ""):
        raise MuseInboxError("2FA 链接不是可识别的 TOTP 密钥")
    return secret


def totp_code(ref: str, at: float | None = None, *, digits: int = TOTP_DIGITS, period: int = TOTP_PERIOD) -> str:
    secret = totp_secret(ref)
    try:
        key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    except Exception:  # noqa: BLE001
        raise MuseInboxError("2FA 密钥解码失败") from None
    counter = int((time.time() if at is None else at) // period)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10 ** digits)).zfill(digits)


def _extra_redact(text: str, extra: Iterable[str]) -> str:
    out = str(text)
    for value in sorted({str(v) for v in extra if v and len(str(v)) >= 4}, key=len, reverse=True):
        out = out.replace(value, "***")
    return out


def _body_text(page: Any) -> str:
    try:
        return page.locator("body").inner_text() or ""
    except Exception:  # noqa: BLE001
        return ""


def _first_visible(page: Any, selectors: Iterable[str]) -> Any:
    for selector in selectors:
        try:
            locator = page.locator(selector)
            if locator.count() and locator.first.is_visible():
                return locator.first
        except Exception:  # noqa: BLE001
            continue
    return None


def _click_first_visible(page: Any, selectors: Iterable[str]) -> bool:
    target = _first_visible(page, selectors)
    if target is None:
        return False
    try:
        target.click(timeout=10_000)
        return True
    except Exception:  # noqa: BLE001
        return False


def _find_password_switch(page: Any) -> Any:
    return _find_controls_by_text(page, is_password_switch_text)


PASSWORD_SWITCH_RE = re.compile(
    r"(改为使用密码|改用密码|使用密码登录|使用密码|密码登录|use password|password instead|"
    r"sign in with password|log in with password)",
    re.I,
)


def is_password_switch_text(text: str) -> bool:
    return bool(PASSWORD_SWITCH_RE.search(str(text or "")))


def _find_controls_by_text(page: Any, predicate: Callable[[str], bool]) -> Any:
    try:
        locator = page.locator('button, a, [role="button"]')
        count = min(locator.count(), 80)
    except Exception:  # noqa: BLE001
        return None
    for index in range(count):
        element = locator.nth(index)
        try:
            if not element.is_visible():
                continue
            text = (element.inner_text() or "").strip()
            if predicate(text):
                return element
        except Exception:  # noqa: BLE001
            continue
    return None


def auto_playwright_login(
    *,
    browser: str,
    proxy: str,
    site: str,
    timeout: float,
    poll: float,
    email: str,
    password: str,
    twofa: str,
    headless: bool = True,
    on_status: Callable[[str], None] = print,
) -> tuple[dict[str, str], dict[str, int], str, str]:
    """邮箱 → 改用密码 → 密码 → 本地 TOTP → 会话核验，返回 cookie、vm_id 和出口国家。"""
    from playwright.sync_api import sync_playwright

    sweep_stale_profiles()
    profile_dir = tempfile.mkdtemp(prefix=PROFILE_PREFIX)
    context = None
    seen: dict[str, str] = {}
    extra = [email, password, twofa]
    try:
        with sync_playwright() as pw:
            launch_args: dict[str, Any] = {
                "user_data_dir": profile_dir,
                "headless": bool(headless),
            }
            if proxy:
                launch_args["proxy"] = {"server": proxy}
            if browser == "msedge":
                launch_args["channel"] = "msedge"
            context = pw.chromium.launch_persistent_context(**launch_args)
            loc = check_egress(context)
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(10_000)
            page.goto(site, wait_until="domcontentloaded", timeout=45_000)
            page.wait_for_timeout(3500)
            on_status(f"当前出口在 {loc}，正在自动登录 Muse。")
            host = host_of(site)
            deadline = time.monotonic() + max(10.0, min(float(timeout), 300.0))

            email_input = _first_visible(page, (
                'input[autocomplete="username webauthn"]',
                'input[autocomplete="username"]',
                'input[type="email"]',
                'input[placeholder*="邮箱"]',
                'input[placeholder*="Email"]',
            ))
            if email_input is None:
                raise MuseInboxError("登录页没有出现邮箱输入框")
            email_input.fill(email)
            on_status("已填写邮箱，正在继续。")
            if not _click_first_visible(page, (
                'button[type="submit"]:visible',
                'button:has-text("继续"):visible',
                'button:has-text("Continue"):visible',
            )):
                raise MuseInboxError("登录页没有出现继续按钮")
            on_status("已提交邮箱，等待登录方式。")

            password_input = None
            switch_clicked = False
            no_switch_since: float | None = None
            while time.monotonic() < deadline:
                password_input = _first_visible(page, (
                    'input[autocomplete="current-password"]:visible',
                    'input[type="password"]:visible',
                ))
                if password_input is not None:
                    break
                switch = _find_password_switch(page)
                if switch is not None:
                    if not switch_clicked:
                        switch.click(timeout=10_000)
                        switch_clicked = True
                        on_status("已切换到密码登录。")
                    page.wait_for_timeout(1200)
                    continue
                if re.search(r"(输入验证码来注册|Sign up|create an account)", _body_text(page), re.I):
                    if no_switch_since is None:
                        no_switch_since = time.monotonic()
                    if time.monotonic() - no_switch_since >= 12.0:
                        raise MuseInboxError("该邮箱没有出现密码登录入口（可能未注册或 Muse 改了流程）")
                    page.wait_for_timeout(500)
                    continue
                no_switch_since = None
                page.wait_for_timeout(500)
            if password_input is None:
                raise MuseInboxError("没有出现密码登录入口（可能未注册或 Muse 改了流程）")
            on_status("已进入密码输入页。")
            password_input.fill(password)
            if not _click_first_visible(page, (
                'button[type="submit"]:visible',
                'button:has-text("继续"):visible',
                'button:has-text("登录"):visible',
                'button:has-text("Log in"):visible',
                'button:has-text("Continue"):visible',
            )):
                raise MuseInboxError("密码页没有出现提交按钮")
            on_status("已提交密码，等待 2FA。")

            otp_attempts = 0
            method_submitted = False
            while time.monotonic() < deadline:
                raw = context.cookies()
                for item in raw:
                    seen[f"{item.get('domain')}|{item.get('name')}"] = str(item.get("value") or "")
                jar, _exp = cookies_for_host(raw, host)
                if jar.get("hatch_sess") and jar.get("hatch_native_auth_device"):
                    break
                body = _body_text(page)
                if re.search(r"(密码错误|Incorrect password|wrong password)", body, re.I):
                    raise MuseInboxError("Muse 提示密码错误")
                otp_input = _first_visible(page, (
                    'input[autocomplete="one-time-code"]:visible',
                    'input[inputmode="numeric"]:visible',
                ))
                if otp_input is not None:
                    otp_input.fill(totp_code(twofa))
                    checkbox = page.locator('input[type="checkbox"]:visible')
                    if checkbox.count():
                        try:
                            if not checkbox.first.is_checked():
                                checkbox.first.check()
                        except Exception:  # noqa: BLE001
                            pass
                    if not _click_first_visible(page, (
                        'button[type="submit"]:visible',
                        'button:has-text("确认"):visible',
                        'button:has-text("Verify"):visible',
                        'button:has-text("Continue"):visible',
                    )):
                        raise MuseInboxError("2FA 页没有出现确认按钮")
                    on_status("已提交 2FA 验证码，等待会话确认。")
                    otp_attempts += 1
                    page.wait_for_timeout(3000)
                    still_otp = _first_visible(page, ('input[autocomplete="one-time-code"]:visible',))
                    if still_otp is not None:
                        if otp_attempts >= 2:
                            raise MuseInboxError("Muse 2FA 验证码未通过")
                        wait_for = TOTP_PERIOD - (time.time() % TOTP_PERIOD) + 1.0
                        time.sleep(min(wait_for, TOTP_PERIOD + 1.0))
                    continue
                if not method_submitted:
                    radios = page.locator('input[type="radio"]:visible')
                    if radios.count() and re.search(
                        r"(验证你的|选择验证方式|身份验证方式|Muse Auth|verification|two-factor|authenticator)",
                        body,
                        re.I,
                    ):
                        try:
                            radios.first.check()
                        except Exception:  # noqa: BLE001
                            try:
                                radios.first.click()
                            except Exception:  # noqa: BLE001
                                pass
                        if _click_first_visible(page, (
                            'button[type="submit"]:visible',
                            'button:has-text("下一步"):visible',
                            'button:has-text("Next"):visible',
                            'button:has-text("Continue"):visible',
                        )):
                            method_submitted = True
                            on_status("已选择 Muse Auth，等待验证码输入。")
                            page.wait_for_timeout(1500)
                            continue
                page.wait_for_timeout(700)
            else:
                raise MuseInboxError("登录超时：没有等到有效的 Muse 会话")

            opened = {"done": False}

            def read_cookies() -> tuple[dict[str, str], dict[str, int]]:
                current = context.cookies()
                for item in current:
                    seen[f"{item.get('domain')}|{item.get('name')}"] = str(item.get("value") or "")
                return cookies_for_host(current, host)

            def open_thread() -> None:
                if not opened["done"]:
                    opened["done"] = True
                    page.goto(f"{site}/thread/new", wait_until="domcontentloaded")

            def verify() -> str:
                return _verify_session_with_context(context, site)

            cookies, exp, vm_id = poll_and_verify(
                read_cookies=read_cookies,
                open_thread=open_thread,
                verify_session=verify,
                interval=poll,
                timeout=min(float(timeout), 120.0),
            )
            on_status(f"登录成功，出口 {loc}。")
            return cookies, exp, vm_id, loc
    except Exception as exc:  # noqa: BLE001
        text = redact(str(exc), seen)
        raise MuseInboxError(_extra_redact(text, extra)) from None
    finally:
        cleanup_profile(profile_dir)


def playwright_login(
    *,
    browser: str,
    proxy: str,
    site: str,
    timeout: float,
    poll: float,
    on_status: Callable[[str], None] = print,
) -> tuple[dict[str, str], dict[str, int], str, str]:
    """启动全新临时 profile 的可见浏览器，由人登录，返回 cookie、到期表、vm_id 和登录出口国家。"""
    from playwright.sync_api import sync_playwright

    sweep_stale_profiles()
    profile_dir = tempfile.mkdtemp(prefix=PROFILE_PREFIX)
    context = None
    seen: dict[str, str] = {}
    try:
        with sync_playwright() as pw:
            launch_args: dict[str, Any] = {
                "user_data_dir": profile_dir,
                "headless": False,
            }
            if proxy:
                launch_args["proxy"] = {"server": proxy}
            if browser == "msedge":
                launch_args["channel"] = "msedge"
            context = pw.chromium.launch_persistent_context(**launch_args)
            loc = check_egress(context)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(site, wait_until="domcontentloaded")
            on_status(f"当前出口在 {loc}。请在打开的浏览器窗口里登录 Muse，登录时勾选「保存账号」。")

            host = host_of(site)

            def read_cookies() -> tuple[dict[str, str], dict[str, int]]:
                raw = context.cookies()
                # 记下窗口里出现过的所有 cookie 值，后面任何报错都先用它脱敏。
                for item in raw:
                    seen[f"{item.get('domain')}|{item.get('name')}"] = str(item.get("value") or "")
                return cookies_for_host(raw, host)

            def open_thread() -> None:
                on_status("已检测到登录，正在确认会话。")
                page.goto(f"{site}/thread/new", wait_until="domcontentloaded")

            def verify() -> str:
                return _verify_session_with_context(context, site)

            cookies, exp, vm_id = poll_and_verify(
                read_cookies=read_cookies,
                open_thread=open_thread,
                verify_session=verify,
                interval=poll,
                timeout=timeout,
            )
            return cookies, exp, vm_id, loc
    except Exception as exc:  # noqa: BLE001 - 先脱敏再往外抛，原异常链不带出去
        raise MuseInboxError(redact(str(exc), seen)) from None
    finally:
        if context is not None:
            try:
                context.close()
            except Exception as exc:  # noqa: BLE001
                print(redact(f"关闭浏览器失败：{exc}", seen), file=sys.stderr)
        cleanup_profile(profile_dir)


def cleanup_profile(profile_dir: str) -> None:
    """递归删除临时 profile；失败必须报出来，不能静默吞掉。"""
    if not profile_dir:
        return
    try:
        shutil.rmtree(profile_dir)
    except FileNotFoundError:
        return
    except Exception as exc:  # noqa: BLE001
        print(f"删除临时 profile 失败：{profile_dir}（{type(exc).__name__}）", file=sys.stderr)
        raise


def sweep_stale_profiles(older_than: float = 3600.0, now: Callable[[], float] = time.time) -> int:
    """清掉以前被强行关闭时留下的临时 profile（里面有登录态）；一小时内的可能还在用，不动。"""
    removed = 0
    for path in Path(tempfile.gettempdir()).glob(PROFILE_PREFIX + "*"):
        try:
            if path.is_dir() and now() - path.stat().st_mtime > older_than:
                shutil.rmtree(path)
                removed += 1
        except OSError as exc:
            print(f"旧的临时 profile 没删掉：{path.name}（{type(exc).__name__}）", file=sys.stderr)
    return removed


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Muse 加号助手：弹窗登录并写入本地收件箱")
    ap.add_argument("--browser", choices=("msedge", "chromium"), default="chromium", help="浏览器，默认 Chromium；Windows 可加 --browser msedge")
    ap.add_argument("--proxy", default=DEFAULT_PROXY, help="登录代理，例如 http://127.0.0.1:7890；不填则直连")
    ap.add_argument("--site", default=DEFAULT_SITE, help="Muse 站点地址")
    ap.add_argument("--label", default="", help="号显示名")
    add_target_args(ap)
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="登录超时秒数，默认 900")
    ap.add_argument("--poll", type=float, default=DEFAULT_POLL, help="轮询间隔秒数，默认 2")
    ap.add_argument("--batch-file", default="", help="批量自动登录：每行 email----password----2fa_url；- 表示标准输入，不写日志")
    ap.add_argument("--headed", action="store_true", help="批量自动登录时显示浏览器窗口（默认无头）")
    ap.add_argument("--batch-delay", type=float, default=6.0, help="批量账号之间的间隔秒数，默认 6")
    return ap


def _run_batch(
    args: argparse.Namespace,
    inbox: str,
    egress: str,
    login_fn: Callable[..., tuple[Any, ...]],
    clock: Callable[[], float],
    out: Any,
    err: Any,
) -> int:
    accounts = read_account_file(args.batch_file)
    if not accounts:
        raise MuseInboxError("批量文件里没有账号")
    success = 0
    failed = 0
    for index, (email, password, twofa) in enumerate(accounts, 1):
        cookies: dict[str, str] = {}
        extra = (email, password, twofa)
        try:
            result = login_fn(
                browser=args.browser,
                proxy=args.proxy,
                site=args.site.rstrip("/"),
                timeout=args.timeout,
                poll=args.poll,
                headless=not args.headed,
                email=email,
                password=password,
                twofa=twofa,
            )
            cookies, exp, vm_id = result[:3]
            login_country = str(result[3]) if len(result) > 3 else ""
            record = build_account_record(
                vm_id=vm_id,
                label=args.label,
                email=email,
                egress_node=egress,
                cookies=cookies,
                cookies_exp=exp,
                seed_7d_count=args.seed_7d_count,
                seed_7d_at=args.seed_7d_at,
                source="login",
                login_country=login_country,
            )
            name = deliver_account(record, inbox=inbox, unix_ts=int(clock()) + index)
            success += 1
            where = f"，登录出口 {record['login_country']}" if record.get("login_country") else ""
            print(f"第 {index} 个：已投递收件箱：{name}（vm_id={record['vm_id']}{where}）", file=out)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            message = redact(str(exc), cookies)
            message = _extra_redact(message, extra)
            print(f"第 {index} 个失败：{message}", file=err)
        if index < len(accounts) and args.batch_delay > 0:
            time.sleep(args.batch_delay)
    print(f"批量完成：成功 {success}，失败 {failed}", file=out)
    return 0 if failed == 0 else 1


def run(
    argv: list[str] | None = None,
    *,
    login: Callable[..., tuple[Any, ...]] | None = None,
    clock: Callable[[], float] = time.time,
    stdout: Any = None,
    stderr: Any = None,
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    args = build_parser().parse_args(argv)
    cookies: dict[str, str] = {}
    try:
        inbox = resolve_inbox(args)
        egress = normalize_egress(args.egress_node)
        if args.batch_file:
            return _run_batch(
                args, inbox, egress, login or auto_playwright_login, clock, out, err,
            )
        result = (login or playwright_login)(
            browser=args.browser,
            proxy=args.proxy,
            site=args.site.rstrip("/"),
            timeout=args.timeout,
            poll=args.poll,
        )
        cookies, exp, vm_id = result[:3]
        login_country = str(result[3]) if len(result) > 3 else ""
        record = build_account_record(
            vm_id=vm_id,
            label=args.label,
            email="",
            egress_node=egress,
            cookies=cookies,
            cookies_exp=exp,
            seed_7d_count=args.seed_7d_count,
            seed_7d_at=args.seed_7d_at,
            source="login",
            login_country=login_country,
        )
        name = deliver_account(record, inbox=inbox, unix_ts=int(clock()))
        where = f"，登录出口 {record['login_country']}" if record.get("login_country") else ""
        print(f"已投递收件箱：{name}（vm_id={record['vm_id']}{where}）", file=out)
        if not cookies.get(ONE_TAP_COOKIE):
            print("这次没拿到「保存账号」凭据：登录态到期后要重新登录。", file=out)
        return 0
    except Exception as exc:  # noqa: BLE001 - 统一脱敏后输出
        print(redact(f"加号失败：{exc}", cookies), file=err)
        return 1


def main(argv: list[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
