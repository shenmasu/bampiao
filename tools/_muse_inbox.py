# -*- coding: utf-8 -*-
"""Muse 号收件箱工具：组装记录、原子写入本地收件箱并脱敏。"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import quote, quote_plus


ESSENTIAL_COOKIES = ("hatch_sess", "hatch_native_auth_device")
# 出口写法：auto = 由 Worker 安排槽位；PIN-n = 指定槽位；其余 = 指定节点名。
EGRESS_AUTO = "auto"
EGRESS_RE = re.compile(r"^(?:auto|PIN-[1-9]\d?|[A-Za-z][A-Za-z0-9_.-]{0,60})$")
PIN_RE = re.compile(r"^PIN-[1-9]\d?$")
COUNTRY_RE = re.compile(r"^[A-Za-z]{2}$")


class MuseInboxError(RuntimeError):
    """收件箱工具的可读错误；消息里永远不含 cookie 值。"""


def redact(text: str, cookies: Mapping[str, Any] | None = None) -> str:
    """把已知 cookie 值（含 URL 编码、JSON 转义后的写法）替换成 ***，用于任何可能外显的文本。"""
    out = str(text)
    for value in _secret_forms(_cookie_values(cookies)):
        out = out.replace(value, "***")
    out = re.sub(r"(?i)(hatch_[a-z_]+|__Host-[A-Za-z0-9_-]+)=([^;\s]+)", r"\1=***", out)
    return out


def _cookie_values(cookies: Any) -> list[str]:
    values: list[str] = []
    if isinstance(cookies, Mapping):
        for value in cookies.values():
            if isinstance(value, str) and value:
                values.append(value)
    elif isinstance(cookies, list):
        for item in cookies:
            if isinstance(item, Mapping):
                value = item.get("value")
                if isinstance(value, str) and value:
                    values.append(value)
    return sorted(set(values), key=len, reverse=True)


def _secret_forms(values: Iterable[str]) -> list[str]:
    forms: set[str] = set()
    for value in values:
        # 太短的值（如 "1"）替换会把正常文字打花，也谈不上是密钥。
        if len(value) < 6:
            continue
        forms.update((
            value, quote(value, safe=""), quote(value), quote_plus(value),
            json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1],
        ))
    return sorted(forms, key=len, reverse=True)


def normalize_egress(node: Any) -> str:
    """出口必须写明；拼错或留空直接拒绝，不让号带着不明出口进池。"""
    text = str(node or "").strip()
    if text.lower() == "auto":
        return EGRESS_AUTO
    # pin-1、PIN-0 这类多半是手误，不能当成节点名放过去。
    if not EGRESS_RE.match(text) or (text.lower().startswith("pin-") and not PIN_RE.match(text)):
        raise MuseInboxError("出口只能写 auto、PIN-n 或节点名")
    return text


def normalize_cookies(cookies: Mapping[str, Any]) -> dict[str, str]:
    return {str(name): str(value) for name, value in (cookies or {}).items() if str(name) and value}


def normalize_exp(cookies_exp: Mapping[str, Any] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for name, value in (cookies_exp or {}).items():
        try:
            at = int(value)
        except (TypeError, ValueError):
            continue
        if at > 0:
            out[str(name)] = at
    return out


def build_account_record(
    *,
    vm_id: str,
    label: str,
    email: str = "",
    egress_node: str,
    cookies: Mapping[str, Any],
    cookies_exp: Mapping[str, Any] | None,
    seed_7d_count: int,
    seed_7d_at: int,
    source: str,
    login_country: str = "",
) -> dict[str, Any]:
    """按契约第 8 节组装一条收件箱记录。login_country 是登录时实测的出口国家（两位代码），
    Worker 按它给新号安排同国家的出口。"""
    if source != "login":
        raise MuseInboxError(f"source 只能是 login，收到：{source!r}")
    vm = str(vm_id or "").strip()
    if not vm:
        raise MuseInboxError("缺少 vm_id，无法投递收件箱")
    clean = normalize_cookies(cookies)
    if not clean.get("hatch_sess"):
        raise MuseInboxError("cookie 里缺少 hatch_sess，拒绝投递")
    record: dict[str, Any] = {
        "version": 1,
        "vm_id": vm,
        "label": str(label or ""),
        "email": str(email or "").strip().lower(),
        "egress_node": normalize_egress(egress_node),
        "cookies": clean,
        "cookies_exp": normalize_exp(cookies_exp),
        "seed_7d_count": int(seed_7d_count),
        "seed_7d_at": int(seed_7d_at),
        "source": source,
    }
    country = str(login_country or "").strip()
    if COUNTRY_RE.match(country):
        record["login_country"] = country.upper()
    return record


def inbox_file_name(vm_id: str, unix_ts: int | None = None) -> str:
    ts = int(time.time() if unix_ts is None else unix_ts)
    vm = str(vm_id).strip()
    if not vm or "/" in vm or "\\" in vm or vm.startswith("."):
        raise MuseInboxError("vm_id 不合法，不能用作文件名")
    return f"{vm}-{ts}.json"


def load_config(path: str) -> dict[str, Any]:
    """读可选的本地 JSON 配置；没指定且默认文件不存在时返回空表。"""
    target = (
        os.path.expanduser(path)
        if path
        else os.path.join(os.path.expanduser("~"), ".bampiao", "video.json")
    )
    if not path and not os.path.exists(target):
        return {}
    with open(target, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise MuseInboxError("配置文件必须是 JSON 对象")
    return data


def resolve_inbox(args: Any) -> str:
    """本地收件箱：命令行 > 环境变量 > 本机配置文件 > 仓库默认目录。"""
    config = load_config(args.config)
    default_inbox = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "deploy",
        "selfhost",
        "video-inbox",
    )
    return (
        args.inbox
        or os.environ.get("MUSE_INBOX", "").strip()
        or str(config.get("inbox") or "")
        or default_inbox
    )


def add_target_args(ap: Any) -> None:
    """两个工具共用的参数。"""
    ap.add_argument("--config", default="", help="JSON 配置，提供 inbox，默认 ~/.bampiao/video.json")
    ap.add_argument("--inbox", default="", help="本地收件箱目录（也可用环境变量 MUSE_INBOX）")
    ap.add_argument("--egress-node", default=EGRESS_AUTO, help="固定出口：auto（默认）、PIN-n 或节点名，地区不限")
    ap.add_argument("--seed-7d-count", type=int, default=0, help="已知的最近 7 天视频份数（5 秒算 1 份）")
    ap.add_argument("--seed-7d-at", type=int, default=0, help="种子产生时刻（Unix 秒）")


def deliver_account(
    record: Mapping[str, Any],
    *,
    inbox: str,
    unix_ts: int | None = None,
) -> str:
    """把一条号记录原子写入本地收件箱，返回最终文件名。"""
    final_name = inbox_file_name(str(record["vm_id"]), unix_ts)
    tmp_name = final_name + ".tmp"
    payload = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        root = Path(inbox).expanduser()
        root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        tmp = root / tmp_name
        final = root / final_name
        tmp.write_bytes(payload)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, final)
    except MuseInboxError as exc:
        raise MuseInboxError(redact(str(exc), record.get("cookies"))) from None
    except Exception as exc:  # noqa: BLE001 - 统一脱敏后抛出
        raise MuseInboxError(redact(f"写入收件箱失败：{exc}", record.get("cookies"))) from None
    return final_name
