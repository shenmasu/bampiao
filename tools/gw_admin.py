#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""半瓢云端网关 · 管理台（会员 key + 运营看板 + 号池管理）——浅色中文版。

- 运营看板：每笔任务谁调的、画了什么、出图缩略图（可点开看大图）、状态、耗时
- 会员 key：新建/改名/改额度/停用/删除/看接入话术
- 号池：每个号状态、可单独停用
鉴权：口令登录后使用 HttpOnly Cookie；只绑 127.0.0.1，nginx 反代 /bampiao-manage。
"""
from __future__ import annotations

import hashlib
import hmac
import html
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
import uuid
from datetime import datetime, time as datetime_time, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = os.environ.get("BAMPIAO_CLOUD_SRC", str(ROOT))
DATA = Path(os.environ.get("BAMPIAO_CLOUD_DATA", str(ROOT / "data")))
sys.path.insert(0, SRC)

from image2_bampiao.cloud.calendar import SHANGHAI_TZ
from image2_bampiao.cloud import tasks as task_store  # noqa: E402

KEYS = DATA / "state" / "gateway_keys.json"
JOBS = DATA / "jobs"
CLOUD_DB = DATA / "state" / "cloud.db"
CLOUD_IMAGES = DATA / "cloud_images"
CLEANUP_LOG = DATA / "logs" / "cloud-image-cleanup.log"
AUDIT_LOG = DATA / "logs" / "admin-audit.log"
ADMIN_REVOCATIONS = DATA / "state" / "admin_revoked_sessions.json"
ADMIN_KEY = os.environ.get("GW_ADMIN_KEY", "")
PUBLIC_BASE = os.environ.get("GW_PUBLIC_BASE", "http://127.0.0.1:8792")
PORT = int(os.environ.get("GW_ADMIN_PORT", "8791"))
ADMIN_HOST = os.environ.get("GW_ADMIN_HOST", "127.0.0.1").strip() or "127.0.0.1"
PHONE_CODE_API = os.environ.get(
    "ZHULIN_PHONE_MANUAL_URL",
    "http://127.0.0.1:3001/api/open/auth/phone/manual-codes",
)
PHONE_CODE_ENV_FILE = Path(
    os.environ.get(
        "ZHULIN_PHONE_ENV_FILE",
        "",
    )
)
PHONE_CODE_SECRET_KEYS = ("ADMIN_TOKEN_SECRET", "WECHAT_APP_SECRET", "WECHAT_APPSECRET")
LOCK = threading.RLock()
POOL_LOCK = threading.RLock()
ADMIN_COOKIE = "bampiao_admin_session"
SESSION_TTL = 7 * 24 * 60 * 60
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 10 * 60
_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict = {"at": 0.0, "value": None}
_LOGIN_ATTEMPTS_LOCK = threading.Lock()
_LOGIN_ATTEMPTS: dict[str, dict] = {}
_AUDIT_LOCK = threading.Lock()
_REVOCATION_LOCK = threading.Lock()
POOL_GROUPS = ("free", "plus", "pro")
_EDIT_ICON_SVG = (
    '<svg class="member-edit-icon" viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
    'stroke-linejoin="round" aria-hidden="true">'
    '<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L8 18l-4 1 1-4Z"/></svg>'
)


class _Handled(Exception):
    """内部：已设置好 msg，正常跳过后处理。"""
    pass


def _session_signature(payload: str) -> str:
    return hmac.new(
        ADMIN_KEY.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _new_session(now: float | None = None) -> str:
    issued = int(time.time() if now is None else now)
    payload = "1.%d.%s" % (issued, secrets.token_urlsafe(24))
    return payload + "." + _session_signature(payload)


def _session_nonce(token: str, now: float | None = None) -> str:
    if not ADMIN_KEY or not token:
        return ""
    parts = token.split(".")
    if len(parts) != 4 or parts[0] != "1" or not parts[2]:
        return ""
    try:
        issued = int(parts[1])
    except ValueError:
        return ""
    current = time.time() if now is None else now
    if issued > current + 60 or current - issued > SESSION_TTL:
        return ""
    payload = ".".join(parts[:3])
    if not hmac.compare_digest(parts[3], _session_signature(payload)):
        return ""
    return parts[2]


def _csrf_token(nonce: str) -> str:
    return hmac.new(
        ADMIN_KEY.encode("utf-8"),
        ("csrf:" + nonce).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _session_digest(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def _active_revocations(now: float | None = None) -> list[dict]:
    current = time.time() if now is None else now
    try:
        rows = json.loads(ADMIN_REVOCATIONS.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(rows, list):
        return []
    active = []
    for row in rows:
        try:
            digest = str(row.get("digest") or "")
            expires = float(row.get("expires") or 0)
        except (AttributeError, TypeError, ValueError):
            continue
        if len(digest) == 64 and expires > current:
            active.append({"digest": digest, "expires": expires})
    return active


def _session_revoked(nonce: str) -> bool:
    digest = _session_digest(nonce)
    with _REVOCATION_LOCK:
        rows = _active_revocations()
        if len(rows) != len(_load_raw_revocations()):
            _save_revocations(rows)
    return any(hmac.compare_digest(row["digest"], digest) for row in rows)


def _load_raw_revocations() -> list:
    try:
        rows = json.loads(ADMIN_REVOCATIONS.read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def _save_revocations(rows: list[dict]) -> None:
    ADMIN_REVOCATIONS.parent.mkdir(parents=True, exist_ok=True)
    temp = ADMIN_REVOCATIONS.with_suffix(".json.tmp")
    temp.write_text(
        json.dumps(rows, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    temp.replace(ADMIN_REVOCATIONS)
    try:
        ADMIN_REVOCATIONS.chmod(0o600)
    except OSError:
        pass


def _revoke_session(nonce: str) -> None:
    if not nonce:
        return
    digest = _session_digest(nonce)
    expires = time.time() + SESSION_TTL
    with _REVOCATION_LOCK:
        rows = _active_revocations()
        rows = [row for row in rows if not hmac.compare_digest(row["digest"], digest)]
        rows.append({"digest": digest, "expires": expires})
        _save_revocations(rows)


def _audit(action: str, object_id: str = "") -> None:
    now = datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
    row = {
        "time": now,
        "action": str(action or "")[:80],
        "object_id": str(object_id or "")[:160],
    }
    try:
        with _AUDIT_LOCK:
            AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
            with AUDIT_LOG.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")))
                stream.write("\n")
    except OSError:
        print("admin audit log write failed", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- keys
def _list_keys() -> list[dict]:
    from image2_bampiao import gateway

    return gateway.list_keys(_admin_cfg())


def _registered_keys(keys: list[dict]) -> list[dict]:
    """Return keys owned by a registered Zhulin account."""
    return [
        key for key in keys
        if str(key.get("zhulin_user_id") or "").strip()
    ]


def _invite(k: dict) -> str:
    name = k.get("name", "")
    key = k.get("key", "")
    base = PUBLIC_BASE
    web = base.rstrip("/") + "/bp/"
    return "\n".join([
        "【半瓢云端生图 · 给 %s】" % name,
        "",
        "① 网页画室：",
        "   打开 %s" % web,
        "   微信扫码登录后直接生图。",
        "",
        "② 把下面整段发给 WorkBuddy、Hermes、Claude Code、Codex、Cursor 或其他 Agent：",
        "   ————————————————",
        "   请帮我永久安装「半瓢云端生图」技能，装好以后我新开任何窗口只要说“用半瓢生图”就能直接调用：",
        "   1. 下载 https://hezhuzi.com/bp/skill/bampiao-skill.zip，安装到你当前环境的全局 skills/bampiao 目录。",
        "   2. 把我的半瓢密钥 %s 保存到 ~/.bampiao/key，仅当前用户可读，严禁写进项目代码或 Git。" % key,
        "   3. Windows 运行 powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1；也可运行 python install.py。",
        "   4. 运行 scripts/bampiao_draw.py --check；没有 Python 就运行 node scripts/bampiao_draw.mjs --check。",
        "   5. 验证成功后告诉我，以后我直接说“用半瓢生图”即可。",
        "   ————————————————",
    ])


def _dotenv_value(path: Path, names: tuple[str, ...]) -> str:
    for name in names:
        value = str(os.environ.get(name) or "").strip()
        if value:
            return value
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        item = line.strip()
        if not item or item.startswith("#") or "=" not in item:
            continue
        name, raw = item.split("=", 1)
        if name.strip() not in names:
            continue
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            quote = value[0]
            value = value[1:-1]
            if quote == '"':
                value = value.replace("\\n", "\n").replace('\\"', '"')
        value = value.strip()
        if value:
            return value
    return ""


def _list_phone_codes() -> list[dict]:
    secret = _dotenv_value(PHONE_CODE_ENV_FILE, PHONE_CODE_SECRET_KEYS)
    if not secret:
        raise RuntimeError("验证码服务尚未配置")
    body = b"{}"
    request = urllib.request.Request(
        PHONE_CODE_API,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Bampiao-Manual-Code-Key": secret,
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=15) as response:
            try:
                payload = json.loads(response.read().decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError("验证码返回无效") from exc
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = {}
        raise RuntimeError(str(payload.get("msg") or "验证码读取失败")) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("验证码服务暂时不可用") from exc
    if str(payload.get("code")) != "0":
        raise RuntimeError(str(payload.get("msg") or "验证码读取失败"))
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("验证码返回无效")
    rows = data.get("items")
    if not isinstance(rows, list):
        raise RuntimeError("验证码返回无效")
    now = datetime.now(timezone.utc)
    items = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "")
        if not re.fullmatch(r"\d{6}", code):
            continue
        seconds_left = 0
        try:
            expires = datetime.fromisoformat(str(row.get("expire_at") or "").replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            seconds_left = max(0, int((expires - now).total_seconds()))
        except ValueError:
            continue
        if seconds_left <= 0:
            continue
        items.append({
            "phone": str(row.get("phone") or ""),
            "code": code,
            "seconds_left": seconds_left,
        })
    return items


def _admin_cfg():
    """Build the same Config object the gateway/web processes use."""
    from image2_bampiao.config import Config

    return Config(
        path=DATA / "config.toml",
        data_dir=DATA,
        http_pool_enabled=True,
    )


def _mask_key(value: str) -> str:
    value = str(value or "")
    if not value:
        return "（未设置）"
    if len(value) <= 10:
        return value[:3] + "…" + value[-2:]
    return value[:6] + "…" + value[-4:]


def _key_account_choices(pool: list[dict]) -> list[dict]:
    """Only Plus/Pro accounts are selectable; free always stays group-wide."""
    return [
        item
        for item in pool
        if item.get("group") in ("plus", "pro")
    ]


def _key_record(ident: str) -> dict | None:
    return next(
        (
            item
            for item in _list_keys()
            if ident in (item.get("id"), item.get("name"))
        ),
        None,
    )


def _feedback_records(query: dict | None = None) -> list[dict]:
    from image2_bampiao.cloud import feedback

    query = query or {}
    try:
        limit = max(1, min(200, int((query.get("limit") or ["200"])[0])))
    except (TypeError, ValueError):
        limit = 200
    return feedback.list_feedback(
        _admin_cfg(),
        key=str((query.get("key") or [""])[0] or ""),
        status=str((query.get("status") or [""])[0] or ""),
        limit=limit,
    )


def _feedback_page_rows() -> list[dict]:
    rows = []
    for record in _feedback_records({"limit": ["200"]}):
        message = str(record.get("message") or "").strip()
        rows.append({
            "id": str(record.get("id") or ""),
            "key_id": str(record.get("key_id") or ""),
            "key_name": str(record.get("key_name") or "未知密钥"),
            "message": message,
            "summary": message[:100] + ("…" if len(message) > 100 else ""),
            "image_count": int(record.get("image_count") or 0),
            "attachment_count": int(record.get("image_count") or 0),
            "status": str(record.get("status") or "new"),
            "created_at": float(record.get("created_at") or 0),
            "updated_at": float(record.get("updated_at") or 0),
        })
    return rows


def _feedback_detail_payload(feedback_id: str) -> dict:
    from image2_bampiao.cloud import feedback

    cfg = _admin_cfg()
    record = feedback.get_feedback(cfg, feedback_id)
    if record is None:
        raise KeyError(feedback_id)
    try:
        context = json.loads(record.get("context_json") or "{}")
    except (TypeError, json.JSONDecodeError):
        context = {"parse_error": "context.json \u65e0\u6cd5\u89e3\u6790"}
    metadata = {
        str(item.get("name") or ""): item
        for item in (context.get("attachments") or [])
        if isinstance(item, dict)
    }
    attachments = []
    for index, path in enumerate(feedback.feedback_attachments(cfg, feedback_id), start=1):
        item = metadata.get(path.name) or {
            "name": path.name,
            "original_name": path.name,
            "kind": "image" if path.suffix.lower() in {".png", ".jpg", ".webp", ".gif"} else "file",
            "content_type": "",
        }
        attachments.append({
            "index": index,
            "name": str(item.get("original_name") or item.get("name") or path.name),
            "stored_name": path.name,
            "kind": str(item.get("kind") or "file"),
            "content_type": str(item.get("content_type") or ""),
            "bytes": int(item.get("bytes") or path.stat().st_size),
            "url": "/bampiao-manage/feedback_attachment?" + urllib.parse.urlencode({"id": feedback_id, "idx": index}),
        })
    task_id = ""
    if isinstance(context.get("task"), dict):
        task_id = str(context["task"].get("id") or "")
    client_task_id = ""
    if isinstance(context.get("client"), dict):
        client_task_id = str(context["client"].get("task_id") or "")
    return {
        "id": feedback_id,
        "key": {
            "id": str(record.get("key_id") or ""),
            "name": str(record.get("key_name") or "\u672a\u77e5\u5bc6\u94a5"),
        },
        "message": str(record.get("message") or ""),
        "contact": str(record.get("contact") or ""),
        "status": str(record.get("status") or "new"),
        "created_at": float(record.get("created_at") or 0),
        "updated_at": float(record.get("updated_at") or 0),
        "attachment_count": len(attachments),
        "attachments": attachments,
        "images": [item for item in attachments if item["kind"] == "image"],
        "context": context,
        "task_id": task_id,
        "client_task_id": client_task_id,
    }


def _serve_feedback_attachment(feedback_id: str, index: int) -> tuple[int, bytes, str, str]:
    from image2_bampiao.cloud import feedback

    try:
        attachment = feedback.read_feedback_attachment(_admin_cfg(), feedback_id, index)
    except (OSError, ValueError):
        attachment = None
    if attachment is None:
        return 404, b"feedback attachment not found", "text/plain; charset=utf-8", "not-found.txt"
    data, mime, filename = attachment
    if mime.startswith("image/"):
        try:
            from PIL import Image

            with Image.open(io.BytesIO(data)) as parsed:
                width, height = parsed.size
            if width * height > 50_000_000:
                return 413, b"feedback image too large", "text/plain; charset=utf-8", "too-large.txt"
        except Exception:
            return 415, b"feedback image invalid", "text/plain; charset=utf-8", "invalid.txt"
    return 200, data, mime, filename


# ---------------------------------------------------------------- jobs
def _status_cn(s: str) -> tuple[str, str]:
    """返回 (中文, css类)。"""
    return {
        "done": ("完成", "ok"), "ok": ("完成", "ok"),
        "failed": ("失败", "err"), "running": ("出图中", "run"),
        "queued": ("排队中", "wait"), "partial": ("部分完成", "wait"),
        "cancelled": ("已取消", "mute"),
    }.get(s or "", (s or "未知", "mute"))


# ---------------------------------------------------------------- 云端任务库
def _parse_epoch(day: str, *, end: bool = False) -> float:
    try:
        value = datetime.strptime(day, "%Y-%m-%d").date()
    except (TypeError, ValueError) as exc:
        raise ValueError("日期必须是 YYYY-MM-DD") from exc
    if end:
        value += timedelta(days=1)
        moment = datetime.combine(value, datetime_time.min, tzinfo=SHANGHAI_TZ)
        return moment.timestamp() - 0.000001
    moment = datetime.combine(value, datetime_time.min, tzinfo=SHANGHAI_TZ)
    return moment.timestamp()


def _task_source_meta(source: str) -> tuple[str, str]:
    value = str(source or "").strip().lower()
    if value == "web":
        return "网页", "web"
    if value == "sync":
        return "同步 API", "sync"
    if value == "api":
        return "API", "api"
    return value.upper() or "未知", "unknown"


def _task_filters(query: dict) -> dict:
    """Parse admin task filters and pagination."""
    key_id = str((query.get("key_id") or [""])[0] or "").strip()[:128]
    status = str((query.get("status") or [""])[0] or "").strip()
    keyword = str((query.get("q") or [""])[0] or "").strip()
    date_from = str((query.get("from") or [""])[0] or "").strip()
    date_to = str((query.get("to") or [""])[0] or "").strip()
    try:
        page = max(1, int((query.get("page") or ["1"])[0]))
        limit = max(1, min(200, int((query.get("limit") or ["50"])[0])))
    except (TypeError, ValueError) as exc:
        raise ValueError("page/limit 必须是整数") from exc
    if status and status not in task_store.TASK_STATUSES:
        raise ValueError("status 不支持")
    if len(keyword) > 200:
        raise ValueError("关键字最多 200 字")
    return {
        "key_id": key_id, "status": status, "keyword": keyword,
        "since": _parse_epoch(date_from) if date_from else None,
        "until": _parse_epoch(date_to, end=True) if date_to else None,
        "page": page, "limit": limit,
    }


def _task_payload(
    row: sqlite3.Row,
    now: float,
    *,
    include_prompt: bool = False,
    key_kind: str = "api",
) -> dict:
    expires_at = row["first_expires_at"]
    expired = task_store.image_is_expired(row["first_is_cleaned"], expires_at, now=now)
    image_path = ""
    if row["first_image_path"] and not expired:
        image_path = "/bampiao-manage/task_image?" + urllib.parse.urlencode(
            {
                "task_id": row["id"],
                "idx": int(row["first_image_idx"] or 0),
                "thumb": "1",
            }
        )
    elapsed = None
    if row["started_at"] is not None:
        stop = row["finished_at"] if row["finished_at"] is not None else now
        elapsed = max(0.0, float(stop) - float(row["started_at"]))
    status_label, status_class = _status_cn(row["status"])
    partial = bool(row["partial"]) if "partial" in row.keys() else False
    if partial:
        status_label, status_class = "部分完成", "wait"
    prompt = str(row["prompt"] or "")
    brief = " ".join(prompt.split())
    if len(brief) > 100:
        brief = brief[:100] + "…"
    source_label, source_class = _task_source_meta(row["source"])
    payload = {
        "id": row["id"],
        "key_id": row["key_id"],
        "key_name": row["key_name"] or "未知密钥",
        "key_kind": key_kind,
        "prompt_summary": brief,
        "n": int(row["n"]),
        "size": row["size"],
        "status": row["status"],
        "status_label": status_label,
        "status_class": status_class,
        "reason": row["reason"] or "",
        "error_code": row["error_code"] or "",
        "account": str(row["account_id"] or ""),
        "created_at": float(row["created_at"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "elapsed_seconds": round(elapsed, 3) if elapsed is not None else None,
        "source": row["source"],
        "source_label": source_label,
        "source_class": source_class,
        "stage": row["stage"] if "stage" in row.keys() else "",
        "attempt_count": int(row["attempt_count"] or 0)
        if "attempt_count" in row.keys() else 0,
        "partial": partial,
        "image_count": int(row["image_count"] or 0),
        "expired": expired,
        "thumbnail_path": image_path,
    }
    if include_prompt:
        payload["prompt"] = prompt
    return payload


def _list_cloud_tasks(query: dict) -> dict:
    options = _task_filters(query)
    page, limit = options["page"], options["limit"]
    result = task_store.list_admin_tasks(CLOUD_DB, **options)
    key_kinds = {
        str(key.get("id") or ""): "wechat" if key.get("zhulin_user_id") else "api"
        for key in _list_keys()
    }
    if result is None:
        return {
            "items": [], "page": page, "limit": limit, "total": 0,
            "pages": 0, "has_prev": False, "has_next": False,
        }
    rows, total = result
    now = time.time()
    pages = (total + limit - 1) // limit if total else 0
    return {
        "items": [
            _task_payload(row, now, key_kind=key_kinds.get(str(row["key_id"]), "unknown"))
            for row in rows
        ],
        "page": page,
        "limit": limit,
        "total": total,
        "pages": pages,
        "has_prev": page > 1,
        "has_next": page < pages,
    }



def _task_key_options() -> list[dict]:
    return [
        {"id": key_id, "name": name}
        for key_id, name in sorted(_usage_key_names().items(), key=lambda item: (item[1], item[0]))
    ]


def _task_detail(task_id: str) -> dict:
    result = task_store.get_admin_task(CLOUD_DB, task_id)
    if result is None:
        raise KeyError(task_id)
    row, images = result
    keys = {str(key.get("id") or ""): key for key in _list_keys()}
    key = keys.get(str(row["key_id"])) or {}
    payload = _task_payload(
        row,
        time.time(),
        include_prompt=True,
        key_kind="wechat" if key.get("zhulin_user_id") else "api",
    )
    now = time.time()
    payload["images"] = []
    for image in images:
        expired = task_store.image_is_expired(
            image["is_cleaned"], image["expires_at"], now=now
        )
        payload["images"].append({
            "idx": int(image["idx"]),
            "width": image["width"],
            "height": image["height"],
            "bytes": image["bytes"],
            "expires_at": image["expires_at"],
            "expired": expired,
            "url": "" if expired else (
                "/bampiao-manage/task_image?"
                + urllib.parse.urlencode({
                    "task_id": task_id,
                    "idx": int(image["idx"]),
                })
            ),
        })
    try:
        attempts = json.loads(str(row["attempts_json"] or "[]"))
    except (TypeError, ValueError):
        attempts = []
    payload["attempts"] = [
        {
            "attempt": item.get("attempt"),
            "img_idx": item.get("img_idx"),
            "account": str(item.get("account_id") or ""),
            "stage": item.get("stage") or "",
            "ok": bool(item.get("ok")),
            "error_class": item.get("error_class") or "",
            "error": item.get("error") or "",
            "elapsed_s": item.get("elapsed_s"),
            "ts": item.get("ts"),
        }
        for item in attempts[-32:]
        if isinstance(item, dict)
    ]
    payload["key"] = {
        "id": row["key_id"],
        "name": row["key_name"] or "未知密钥",
    }
    return payload



def _serve_task_image(
    task_id: str,
    idx: int,
    *,
    thumb: bool,
) -> tuple[int, bytes, str]:
    """Load one cloud task image after read-only ownership and TTL checks."""
    row = task_store.get_admin_task_image(CLOUD_DB, task_id, idx)
    if row is None:
        return 404, b"no img", "text/plain; charset=utf-8"
    if task_store.image_is_expired(row["is_cleaned"], row["expires_at"], now=time.time()):
        return 410, b"image expired", "text/plain; charset=utf-8"
    root = CLOUD_IMAGES.resolve()
    candidate = (DATA / str(row["path"])).resolve()
    if candidate != root and root not in candidate.parents:
        return 403, b"no", "text/plain; charset=utf-8"
    if not candidate.is_file():
        return 404, b"no img", "text/plain; charset=utf-8"
    data = candidate.read_bytes()
    ctype = "image/png"
    if thumb:
        try:
            from PIL import Image
            image = Image.open(io.BytesIO(data)).convert("RGB")
            image.thumbnail((320, 320))
            output = io.BytesIO()
            image.save(output, format="JPEG", quality=80, optimize=True)
            data = output.getvalue()
            ctype = "image/jpeg"
        except Exception:
            return 503, b"thumbnail unavailable", "text/plain; charset=utf-8"
    return 200, data, ctype


def _usage_key_names() -> dict[str, str]:
    names = {
        str(key.get("id") or ""): str(key.get("name") or "未命名密钥")
        for key in _list_keys()
        if key.get("id")
    }
    for key_id, name in task_store.latest_task_key_names(CLOUD_DB).items():
        names.setdefault(key_id, name or "????")
    return names


def _pool_usage_summary() -> dict:
    groups = {
        name: {"total": 0, "available": 0}
        for name in POOL_GROUPS
    }
    try:
        for item in _pool_state():
            group = str(item.get("group") or "free").lower()
            if group not in groups:
                continue
            groups[group]["total"] += 1
            available = bool(item.get("state") == "healthy")
            if available:
                groups[group]["available"] += 1
    except Exception:
        pass
    return groups


def _pool_group_counts(pool: list[dict]) -> dict[str, int]:
    counts = {group: 0 for group in POOL_GROUPS}
    for item in pool:
        group = str(item.get("group") or "free").lower()
        if group in counts:
            counts[group] += 1
    return counts


def _usage_payload(query: dict) -> dict:
    try:
        days = max(1, min(365, int((query.get("days") or ["30"])[0])))
    except (TypeError, ValueError) as exc:
        raise ValueError("days 必须是 1-365") from exc
    rows = task_store.list_daily_usage(CLOUD_DB, days=days)
    names = _usage_key_names()
    for row in rows:
        row["key_name"] = names.get(row["key_id"], "未知密钥")
        total = int(row["ok_count"]) + int(row["fail_count"])
        row["fail_rate"] = (
            round(int(row["fail_count"]) * 100.0 / total, 1) if total else 0.0
        )
        row["avg_elapsed"] = (
            round(float(row["avg_elapsed"]), 1)
            if row["avg_elapsed"] is not None else None
        )
    today = datetime.now(SHANGHAI_TZ).date().isoformat()
    today_rows = [row for row in rows if row["date"] == today]
    today_ok = sum(int(row["ok_count"]) for row in today_rows)
    today_fail = sum(int(row["fail_count"]) for row in today_rows)
    today_done = today_ok + today_fail
    today_images = sum(int(row["img_count"]) for row in today_rows)
    running, queued = task_store.count_active_tasks(CLOUD_DB)
    return {
        "days": days,
        "rows": rows,
        "overview": {
            "today_images": today_images,
            "today_fail_rate": (
                round(today_fail * 100.0 / today_done, 1)
                if today_done else 0.0
            ),
            "running": running,
            "queued": queued,
            "pool_groups": _pool_usage_summary(),
        },
    }


def _cloud_today_summary() -> dict | None:
    usage = task_store.summarize_today_usage(CLOUD_DB)
    if usage is None:
        return None
    ok_count, fail_count, image_count, running = usage
    done_denom = ok_count + fail_count
    return {
        "tasks": done_denom + running,
        "imgs": image_count,
        "succ": ok_count,
        "fail": fail_count,
        "manual": 0,
        "running": running,
        "rate": (
            "%d%%" % round(ok_count * 100 / done_denom)
            if done_denom else "—"
        ),
    }


def _directory_bytes(path: Path) -> int:
    total = 0
    try:
        for item in path.rglob("*"):
            try:
                if item.is_file():
                    total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return total


def _last_cleanup() -> dict | None:
    try:
        lines = CLEANUP_LOG.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            value = json.loads(line)
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(value, dict):
            return value
    return None


def _system_workload() -> dict:
    """Return a bounded, secret-free snapshot of running and queued tasks."""
    running = []
    queued = []
    now = time.time()
    rows = task_store.list_admin_workload(CLOUD_DB)

    queue_position = 0
    for row in rows:
        account = str(row["account_id"] or "")
        if len(account) > 16:
            account = account[:7] + "…" + account[-6:]
        item = {
            "id": str(row["id"] or ""),
            "key_name": str(row["key_name"] or "未命名密钥"),
            "n": max(1, int(row["n"] or 1)),
            "account": account or "等待分配",
            "created_at": float(row["created_at"] or 0),
            "started_at": float(row["started_at"] or 0),
        }
        if row["status"] == "running":
            item["elapsed_s"] = max(
                0.0,
                now - (item["started_at"] or item["created_at"] or now),
            )
            running.append(item)
        else:
            queue_position += 1
            item["position"] = queue_position
            item["waiting_s"] = max(
                0.0,
                now - (item["created_at"] or now),
            )
            queued.append(item)
    return {"running": running[:16], "queued": queued[:12]}


def _global_concurrency() -> tuple[int, int]:
    limit = 8
    try:
        from image2_bampiao.config import Config
        cfg = Config(
            path=DATA / "config.toml",
            data_dir=DATA,
            http_pool_enabled=True,
        )
        limit = max(1, int(cfg.gateway_global_concurrency))
    except Exception:
        pass
    used = 0
    limits_path = DATA / "state" / "gateway_limits.sqlite3"
    if limits_path.is_file():
        conn = None
        try:
            conn = sqlite3.connect(
                limits_path.resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=0.25,
            )
            row = conn.execute(
                "SELECT COUNT(*) FROM request_leases WHERE expires_at > ?",
                (time.time(),),
            ).fetchone()
            used = int(row[0] if row else 0)
        except (OSError, sqlite3.Error):
            used = 0
        finally:
            if conn is not None:
                conn.close()
    return used, limit


def _system_status_payload() -> dict:
    now = time.time()
    with _STATUS_CACHE_LOCK:
        cached = _STATUS_CACHE.get("value")
        if cached is not None and now - float(_STATUS_CACHE.get("at") or 0) < 30:
            return dict(cached)
    try:
        usage = shutil.disk_usage(DATA)
        free_ratio = round(
            float(usage.free) * 100.0 / float(usage.total),
            1,
        )
        disk = {
            "total": usage.total,
            "free": usage.free,
            "free_ratio": free_ratio,
        }
    except OSError:
        disk = {"total": 0, "free": 0, "free_ratio": None}
    try:
        from image2_bampiao import __version__ as version
    except Exception:
        version = "unknown"
    used, limit = _global_concurrency()
    images_bytes = _directory_bytes(CLOUD_IMAGES)
    archive_bytes = _directory_bytes(DATA / "state" / "archive")
    state_bytes = max(0, _directory_bytes(DATA / "state") - archive_bytes)
    workload = _system_workload()
    used = max(used, min(limit, len(workload["running"])))
    result = {
        "disk": disk,
        "images_bytes": images_bytes,
        "storage": {
            "cloud_images": images_bytes,
            "databases": state_bytes,
            "archives": archive_bytes,
            "total": images_bytes + state_bytes + archive_bytes,
        },
        "last_cleanup": _last_cleanup(),
        "versions": {
            "gateway": version,
            "admin": version,
            "web": version,
            "same_source": True,
        },
        "concurrency": {
            "used": used,
            "limit": limit,
            "slots": [index < used for index in range(limit)],
            "running": workload["running"],
            "queued": workload["queued"],
        },
        "generated_at": now,
    }
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE["at"] = now
        _STATUS_CACHE["value"] = result
    return dict(result)


def _recent_jobs(limit: int = 40) -> list[dict]:
    """看板任务明细与统计的数据源：**云端任务库 cloud.db**（05B 起云端所有出图都在这里）。
    2026-11-23 修复：原实现读旧桌面版 JOBS 目录（job.json），云端新图不进那份数据，
    导致「逐笔出图明细 / 平均耗时 / 今日无失败」停在桌面版停更那天。改为读 cloud.db；
    输出键名与旧结构保持一致，下游统计函数无需改动。

    状态映射：done→ok（出图成功）；failed/cancelled→failed；queued/running 原样（统计侧只算完成）。
    """
    out = []
    rows, img_map, ok_map = task_store.list_admin_recent_jobs(CLOUD_DB, limit=limit)
    for (tid, key_name, acc_id, prompt, status, reason, err_code,
         created, finished, n, size) in rows:
        mapped = {"done": "ok"}.get(status, status)
        out.append({
            "id": tid,
            "who": key_name or "",
            "ran_on": acc_id or "",
            "brief": prompt or "",
            "status": mapped,
            "created": created or 0,
            "finished": finished or 0,
            "img": img_map.get(tid, ""),
            "n": int(n or 1),
            "ok_n": ok_map.get(tid, 0),
            "err": reason or err_code or "",
            "err_code": err_code or "",
            "size": size or "",
        })
    return out


def _is_manual(j: dict) -> bool:
    """该失败是否为人工作废/标记（运维清理僵尸任务时打的码）。"""
    return (j.get("err_code") or "").upper().startswith("MANUAL_MARKED_FAILED")


def _duration_seconds(j: dict):
    """单条任务的合理耗时（完成-创建）。返回 None 表示不计入耗时统计。
    过滤异常：非 0、且 <= 3600 秒（>1 小时基本是服务重启补完成等边界脏数据，会严重拉高平均）。"""
    fin = j.get("finished") or 0
    cre = j.get("created") or 0
    if not fin or not cre:
        return None
    if j.get("status") not in ("done", "ok", "partial"):
        return None
    d = fin - cre
    if d <= 0 or d > 3600:
        return None
    return d


def _avg_duration(jobs: list[dict]) -> str:
    ts = [t for t in (_duration_seconds(j) for j in jobs) if t is not None]
    if not ts:
        return "—"
    return "%.0f 秒" % (sum(ts) / len(ts))


def _dur_histogram(jobs: list[dict]) -> str:
    """出图耗时分布柱状图（近7天或全部已完成的单）。返回 HTML。"""
    buckets = [("<30s", 0, 30), ("30-60s", 30, 60), ("60-90s", 60, 90),
               ("90-120s", 90, 120), ("120s+", 120, 10 ** 9)]
    ts = [t for t in (_duration_seconds(j) for j in jobs) if t is not None]
    if not ts:
        return "<div class=empty-state>还没有完成的出图记录，出图后这里显示耗时分布。</div>"
    cnt = [0] * len(buckets)
    for t in ts:
        for i, (_, lo, hi) in enumerate(buckets):
            if lo <= t < hi:
                cnt[i] += 1
                break
    mx = max(cnt) or 1
    cols = []
    for (lbl, lo, hi), c in zip(buckets, cnt):
        h = max(3, round(c * 100 / mx))
        cols.append("<div class=barcol><div class=barnum>%d</div>"
                    "<div class='bar' style='height:%d%%'></div><div class=barlbl>%s</div></div>" % (c, h, lbl))
    # 统计概要
    ts_sorted = sorted(ts)
    med = ts_sorted[len(ts_sorted) // 2]
    p90 = ts_sorted[min(len(ts_sorted) - 1, int(len(ts_sorted) * 0.9))]
    summ = "近 %d 单：中位 %.0fs · 90分位 %.0fs · 最长 %.0fs" % (len(ts), med, p90, ts_sorted[-1])
    return ("<div class=chart>%s</div><div class=boardmeta style='margin-top:8px'>%s</div>"
            % ("".join(cols), html.escape(summ)))


def _fail_reasons(jobs: list[dict]) -> list:
    """今日失败原因：归成一句人话，"原文"另存（看板折叠里能看到）。返回 [(人话, 次数, [原文...])]。"""
    from collections import Counter
    today = task_store.usage_date(time.time())

    def _humanize(j):
        code = (j.get("err_code") or "").upper()
        raw = j.get("err") or ""
        low = raw.lower()
        if "content_policy" in code.lower() or any(k in raw or k in low for k in
                ("内容政策", "防护限制", "违反了", "content policy", "moderation", "safety system", "被拒答")):
            return "内容被 ChatGPT 拒答（敏感/暴力内容）"
        if code == "TIMEOUT" or "超时" in raw or "timeout" in low:
            return "出图超时"
        if "quota" in code.lower() or "额度" in raw or "Free" in raw or "usage limit" in low:
            return "撞额度上限"
        if "auth" in code.lower() or "登录" in raw:
            return "账号掉登录"
        # 其余：用原文截短做人话
        return (raw[:60] or code or "未知原因")

    cnt = Counter()
    samples = {}
    for j in jobs:
        if j["status"] != "failed" or task_store.usage_date(j["created"] or 0) != today or _is_manual(j):
            continue
        h = _humanize(j)
        cnt[h] += 1
        samples.setdefault(h, [])
        raw = (j.get("err") or "").strip()
        if raw and raw not in samples[h] and len(samples[h]) < 3:
            samples[h].append(raw)
    return [(h, c, samples.get(h, [])) for h, c in cnt.most_common(8)]


def _fail_reason_html(jobs: list[dict]) -> str:
    """看板一行失败原因：只显示归类人话简摘×次数，不挂原文（用户要求页面别堆错误原文）。"""
    fr = _fail_reasons(jobs)
    if not fr:
        return " · 今日无失败"
    brief = "、".join("%s×%d" % (html.escape(h), c) for h, c, _ in fr)
    return " · 今日失败原因：" + brief


def _stuck_threshold() -> int:
    return 180   # 3 分钟还没完成 = 疑似卡住


def _is_stuck(j: dict) -> bool:
    return j["status"] == "running" and j["created"] and (time.time() - j["created"]) > _stuck_threshold()


def _fail_job(jid) -> str:
    """运维处置：把一个卡住的任务标记为失败。云端任务在 cloud.db（05B 起主数据源），
    旧桌面任务在 data/jobs/<零填>/job.json。两条都试，优先 cloud.db。"""
    try:
        if task_store.mark_manually_failed(CLOUD_DB, str(jid)):
            return "?? %s ??????" % jid
    except Exception as e:
        return "?????%s" % e
    # 2) 旧桌面 job.json（兼容历史）
    try:
        d = JOBS / ("%04d" % int(jid))
        jf = d / "job.json"
        if not jf.exists():
            return "任务不存在"
        j = json.loads(jf.read_text(encoding="utf-8"))
        j["status"] = "failed"
        j["error_code"] = "MANUAL_MARKED_FAILED"
        j["finished_at"] = time.time()
        for it in (j.get("items") or []):
            if it.get("status") in ("running", "queued"):
                it["status"] = "failed"
                it.setdefault("error_code", "MANUAL_MARKED_FAILED")
        jf.write_text(json.dumps(j, ensure_ascii=False, indent=1), encoding="utf-8")
        return "任务 #%s 已标记为失败" % jid
    except Exception as e:
        return "标记失败：%s" % e


# ---------------------------------------------------------------- 号池
def _pool_state() -> list[dict]:
    from image2_bampiao.cloud import runtime_pool
    from image2_bampiao.core import store as store_mod
    from image2_bampiao.httpgen.vault import Vault
    cfg = _admin_cfg()
    st = store_mod.Store(cfg)
    v = Vault(DATA / "state" / "http_accounts.json")
    rows = v.load()
    runtime_pool.sync_from_vault(cfg, rows)
    runtime = runtime_pool.get_all(task_store.database_path(cfg))
    out = []
    now = time.time()
    for a in rows:
        aid = a.get("id", "")
        email = a.get("email") or ""
        name = a.get("name") or _mask(email)
        if "@" in name:
            name = _mask(name)
        live = runtime.get(str(aid)) or {}
        state = str(live.get("state") or "stale")
        rec = {
            "id": aid,
            "name": name,
            "email": _mask(email),
            "group": a.get("group") or "free",
            "group_locked": bool(a.get("group_locked")),
            "enabled": a.get("enabled", True),
            "has_token": bool(a.get("access_token")),
            "has_totp": bool(a.get("totp")),
            "quota": live.get("quota") if live.get("quota") is not None else a.get("quota"),
            "state": state,
            "state_label": runtime_pool.STATE_LABELS.get(state, "未检测"),
            "cooling": state == "cooling" and float(live.get("cooldown_until") or 0) > now,
            "cooldown_until": float(live.get("cooldown_until") or 0),
            "health_score": float(live["health_score"]) if live.get("health_score") is not None else 70.0,
            "plan": a.get("plan") or "",
            "quota_at": a.get("quota_at") or 0,
            "last_err": live.get("last_error") or a.get("last_error") or "",
            "probe_failed": bool(a.get("probe_failed_at")),
            "fail_streak": int(live.get("fail_streak") or 0),
            "relogin_fail_streak": int(live.get("relogin_fail_streak") or 0),
            "last_used_at": float(live.get("last_used_at") or 0),
            "last_ok_at": float(live.get("last_ok_at") or a.get("last_ok_at") or 0),
            "last_probed_at": float(live.get("last_probed_at") or 0),
            "last_error_class": live.get("last_error_class") or "",
            "ok_total": int(live.get("ok_total") or 0),
            "fail_total": int(live.get("fail_total") or 0),
        }
        try:
            s = st.account(aid)
            rec["enabled"] = bool(getattr(s, "enabled", True)) and rec["enabled"]
            q = getattr(s, "image_quota", None)
            if rec["quota"] is None and q is not None:
                rec["quota"] = q
            if getattr(s, "login", "") == "required":
                rec["has_token"] = False
        except Exception:
            pass
        if not rec["enabled"]:
            rec["state"] = "disabled"
            rec["state_label"] = runtime_pool.STATE_LABELS["disabled"]
        elif state == "healthy" and not rec["has_token"]:
            rec["state"] = "stale"
            rec["state_label"] = runtime_pool.STATE_LABELS[rec["state"]]
        rec["invalid"] = rec["state"] in ("suspect_dead", "recovering")
        out.append(rec)
    group_order = {group: index for index, group in enumerate(POOL_GROUPS)}
    state_order = {
        "healthy": 0, "cooling": 1, "recovering": 2,
        "stale": 3, "suspect_dead": 4, "disabled": 5,
    }
    return sorted(
        out,
        key=lambda item: (
            state_order.get(item.get("state"), 9),
            group_order.get(item["group"], 99),
            -float(item.get("health_score") or 0),
            item["name"].lower(),
            item["id"],
        ),
    )


# ---- 探测全部：后台线程 + 进度，避免同步阻塞/跳首页
_PROBE = {
    "running": False, "done": 0, "total": 0, "cur": "",
    "ok": 0, "fail": 0, "auth_fail": 0, "quota_zero": 0,
    "network_fail": 0, "log": [], "run_id": "", "started_at": 0,
}
_PROBE_LOCK = threading.Lock()
# 单条探测结果：aid -> {ok, state, cls, quota, qtxt, plan, qat, logintxt, err, done:bool}
# 前端点「探测」后轮询 /probe_result?aid= 就地更新那一行，不刷新整页（不跳顶）。
_PROBE_RESULT = {}


def _probe_result_view(aid: str) -> dict:
    """读号池里 aid 这一号，算成前端就地更新需要的显示字段（与 _state_of 逻辑一致）。"""
    try:
        pool = _pool_state()
    except Exception:
        return {}
    p = next((x for x in pool if x["id"] == aid), None)
    if not p:
        return {}
    state_key, state, cls = _m_pool_state(p)
    gk = state_key
    if p["quota"] is None:
        qtxt = "<span class=muted>—</span>"
    elif int(p["quota"]) <= 0:
        qtxt = "<span class='qv err'>0 张</span>"
    else:
        qtxt = "<span class='qv ok'>剩 %s 张</span>" % p["quota"]
    plan = {"free": "免费", "plus": "Plus", "pro": "Pro"}.get((p["plan"] or "").lower(), p["plan"] or "—")
    logintxt = "已登录" if p["has_token"] else "<span class=muted>未登录</span>"
    qat = ("<span class=when>%s 探测</span>" % time.strftime("%m-%d %H:%M", time.localtime(p["quota_at"]))) if p["quota_at"] else ""
    err = ("<div class=rerr title='%s'>%s</div>" % (html.escape(p["last_err"]), html.escape(p["last_err"]))) if p["last_err"] else ""
    return {
        "state": state,
        "state_key": state_key,
        "cls": cls,
        "gk": gk,
        "qtxt": qtxt,
        "quota_text": "—" if p["quota"] is None else "%s 张" % p["quota"],
        "rate_text": _m_pool_rate(p),
        "last_probed_at": float(p.get("last_probed_at") or 0),
        "last_probed_text": _m_fmt_clock(p.get("last_probed_at") or 0),
        "last_err": p["last_err"] or "",
        "plan": html.escape(plan),
        "qat": qat,
        "logintxt": logintxt,
        "err": err,
    }


def _probe_status_payload() -> dict:
    """Return the persisted latest scan, falling back to in-memory startup state."""
    from image2_bampiao.cloud import runtime_pool

    db_path = task_store.database_path(_admin_cfg())
    latest = runtime_pool.latest_probe_run(
        db_path,
        exclude_modes=("wake_cooling", "daily_auto", "recovering"),
    ) or runtime_pool.latest_probe_run(db_path)
    if latest:
        return {
            "running": latest.get("status") == "running",
            "run_id": latest.get("id"),
            "mode": latest.get("mode"),
            "status": latest.get("status"),
            "done": int(latest.get("done") or 0),
            "total": int(latest.get("total") or 0),
            "cur": latest.get("current_account") or "",
            "ok": int(latest.get("ok_count") or 0),
            "fail": int(latest.get("fail_count") or 0),
            "auth_fail": int(latest.get("auth_fail_count") or 0),
            "quota_zero": int(latest.get("quota_zero_count") or 0),
            "network_fail": int(latest.get("network_fail_count") or 0),
            "started_at": latest.get("started_at"),
            "finished_at": latest.get("finished_at"),
            "log": latest.get("log") or [],
        }
    with _PROBE_LOCK:
        return {
            key: value for key, value in _PROBE.items()
            if key != "stop_event"
        }


def _probe_all_bg(only: str = "", account_ids: list[str] | None = None):
    """Run the persisted five-worker probe engine in the background."""
    global _PROBE
    from image2_bampiao.cloud import pool_monitor

    stop_event = threading.Event()
    with _PROBE_LOCK:
        if _PROBE.get("running"):
            return
        _PROBE = {
            "running": True, "done": 0, "total": 0, "cur": "",
            "ok": 0, "fail": 0, "auth_fail": 0, "quota_zero": 0,
            "network_fail": 0, "log": ["正在启动扫描"], "run_id": "",
            "started_at": time.time(), "stop_event": stop_event,
        }
    try:
        result = pool_monitor.run_probe_batch(
            _admin_cfg(),
            "manual_bulk" if not only else only,
            account_ids=account_ids,
            only=only or "all",
            workers=5,
            stop_event=stop_event,
        )
        with _PROBE_LOCK:
            _PROBE.update({
                "running": False,
                "done": int(result.get("done") or 0),
                "total": int(result.get("total") or 0),
                "ok": int(result.get("ok_count") or 0),
                "fail": int(result.get("fail_count") or 0),
                "auth_fail": int(result.get("auth_fail_count") or 0),
                "quota_zero": int(result.get("quota_zero_count") or 0),
                "network_fail": int(result.get("network_fail_count") or 0),
                "run_id": result.get("id") or "",
                "cur": "",
                "log": result.get("log") or [],
            })
            _PROBE.pop("stop_event", None)
    except Exception as exc:
        with _PROBE_LOCK:
            _PROBE["running"] = False
            _PROBE["log"] = (
                list(_PROBE.get("log") or [])
                + ["扫描失败：%s" % type(exc).__name__]
            )[-30:]
            _PROBE.pop("stop_event", None)


def _probe_one(rec: dict) -> dict:
    """Probe one account through the same persisted engine as bulk scans."""
    from image2_bampiao.cloud import pool_monitor

    result = pool_monitor.run_probe_batch(
        _admin_cfg(),
        "manual_one",
        account_ids=[str(rec.get("id") or "")],
        workers=1,
    )
    rows = result.get("results") or []
    if rows:
        item = dict(rows[0])
        item["why"] = item.get("error") or ""
        return item
    return {"ok": False, "why": "探测未返回结果"}


def _mask(email: str) -> str:
    e = (email or "").strip()
    if "@" not in e:
        return e
    n, dom = e.split("@", 1)
    return (n[:2] + "***@" + dom) if len(n) > 2 else ("*@" + dom)


def _looks_like_jwt(value: str) -> bool:
    token = str(value or "").strip()
    return token.startswith("ey") and token.count(".") >= 2


def _import_accounts(text: str, target_group: str = "") -> dict:
    """批量导入凭据。支持完整凭据、密码+2FA、密码或 token 单独更新。

    重复号按 email 归一的稳定 id 更新，不重复。整批只做一次原子写。
    """
    from image2_bampiao.httpgen import pool as pool_mod
    from image2_bampiao.httpgen import vault as vault_mod

    Vault = vault_mod.Vault
    v = Vault(DATA / "state" / "http_accounts.json")
    bad = 0
    changed_ids: list[str] = []
    records = []
    target_group = str(target_group or "").strip().lower()
    if target_group and target_group not in POOL_GROUPS:
        raise ValueError("目标分组必须是 free、plus 或 pro")
    for raw in (text or "").splitlines():
        row = raw.strip()
        if not row:
            continue
        segments = [part.strip() for part in re.split(r"-{3,}", row, maxsplit=3)]
        email = segments[0].strip().lower()
        password = ""
        totp = ""
        token = ""
        if len(segments) == 2:
            second = segments[1]
            if second.startswith("ey"):
                token = second
            else:
                password = second
        elif len(segments) >= 3:
            password = segments[1]
            third = segments[2]
            if _looks_like_jwt(third):
                token = third
            else:
                totp = third.replace(" ", "").replace("-", "").upper()
                if len(segments) >= 4:
                    token = segments[3]
        if (
            not email
            or "@" not in email
            or (not password and not token)
            or len(password) > 512
            or (token and not token.startswith("ey"))
        ):
            bad += 1
            continue
        if totp:
            if not pool_mod.BASE32_RE.fullmatch(totp) or len(totp.rstrip("=")) < 16:
                bad += 1
                continue
        aid = vault_mod.account_id_for(email)
        record = {
            "email": email,
            "name": vault_mod._mask_email(email),
            "proxy": "http://127.0.0.1:7890",
            "enabled": True,
        }
        if password:
            record["password"] = password
        if totp:
            record["totp"] = totp
        if token:
            record["access_token"] = token
        if target_group:
            record.update({"group": target_group, "group_locked": True})
        records.append(record)
        if aid not in changed_ids:
            changed_ids.append(aid)
    new, upd = v.bulk_upsert(records) if records else (0, 0)
    return {"new": new, "upd": upd, "bad": bad, "ids": changed_ids}


def _set_pool_enabled(aid: str, on: bool) -> None:
    from image2_bampiao.httpgen.vault import Vault
    with POOL_LOCK:
        Vault(DATA / "state" / "http_accounts.json").update(aid, enabled=on)


def _set_pool_enabled_many(account_ids: list[str], on: bool) -> int:
    from image2_bampiao.httpgen.vault import Vault

    wanted = {str(value) for value in account_ids if str(value)}
    if not wanted:
        return 0
    vault = Vault(DATA / "state" / "http_accounts.json")
    changed = 0
    with POOL_LOCK:
        for account_id in sorted(wanted):
            current = vault.get(account_id)
            if current is None or bool(current.get("enabled", True)) == bool(on):
                continue
            vault.update(account_id, enabled=bool(on))
            changed += 1
    return changed


def _set_pool_group(account_ids: list[str], group: str) -> int:
    from image2_bampiao.httpgen.vault import Vault

    with POOL_LOCK:
        return Vault(DATA / "state" / "http_accounts.json").set_group(
            account_ids,
            group,
        )


def _delete_pool_accounts(account_ids: list[str]) -> tuple[int, Path | None]:
    from image2_bampiao.cloud import runtime_pool
    from image2_bampiao.httpgen.vault import Vault

    wanted = [str(value) for value in account_ids if str(value)]
    if not wanted:
        return 0, None
    v = Vault(DATA / "state" / "http_accounts.json")
    with POOL_LOCK:
        removed, archive = v.bulk_delete(
            wanted,
            archive_dir=DATA / "state" / "archive",
        )
    runtime_pool.delete_many(task_store.database_path(_admin_cfg()), wanted)
    return removed, archive


def _queue_pool_relogin(account_ids: list[str]) -> int:
    from image2_bampiao.cloud import runtime_pool
    from image2_bampiao.httpgen.vault import Vault

    wanted = {str(value) for value in account_ids if str(value)}
    rows = Vault(DATA / "state" / "http_accounts.json").load()
    runtime_pool.sync_from_vault(_admin_cfg(), rows)
    queued = 0
    for row in rows:
        account_id = str(row.get("id") or "")
        if account_id not in wanted or not row.get("totp"):
            continue
        runtime_pool.set_state(
            task_store.database_path(_admin_cfg()),
            account_id,
            "recovering",
        )
        queued += 1
    return queued


def _export_pool_emails(state: str) -> str:
    from image2_bampiao.cloud import runtime_pool
    from image2_bampiao.httpgen.vault import Vault

    rows = Vault(DATA / "state" / "http_accounts.json").load()
    runtime_pool.sync_from_vault(_admin_cfg(), rows)
    live = runtime_pool.get_all(task_store.database_path(_admin_cfg()))
    wanted = str(state or "").strip()
    emails = []
    for row in rows:
        account_id = str(row.get("id") or "")
        current = live.get(account_id) or {}
        if wanted and wanted != "all" and current.get("state") != wanted:
            continue
        email = str(row.get("email") or "").strip()
        if email:
            emails.append(email)
    return "\n".join(sorted(set(emails))) + ("\n" if emails else "")


# ---------------------------------------------------------------- 页面
def _fmt_time(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "—"


def _cloud09_status_bar() -> str:
    return """
<div class=systembar id=systemStatusBar>
  <span class=sysloading>正在读取系统状态…</span>
</div>
"""


def _cloud09_panels(key_options: list[dict]) -> str:
    options = ['<option value="">全部密钥</option>']
    for key in key_options:
        options.append(
            "<option value='%s'>%s</option>"
            % (html.escape(key["id"], quote=True), html.escape(key["name"]))
        )
    return """
<div class=panel id=panel-tasks>
  <section>
    <h2>全部任务</h2>
    <p class=sec-hint>所有密钥的网页、异步和同步出图任务。页面只显示密钥名称与 id，不显示密钥值。</p>
    <div class=taskfilters>
      <select id=taskKeyFilter>%s</select>
      <select id=taskStatusFilter>
        <option value="">全部状态</option>
        <option value=queued>排队中</option>
        <option value=running>出图中</option>
        <option value=done>完成</option>
        <option value=failed>失败</option>
        <option value=cancelled>已取消</option>
      </select>
      <label>从 <input type=date id=taskFromFilter></label>
      <label>到 <input type=date id=taskToFilter></label>
      <input id=taskKeywordFilter placeholder="搜索提示词或密钥名">
      <button class=primary id=taskSearchBtn onclick="loadTasks(1)">筛选</button>
      <button id=onlyFailedBtn onclick="onlyFailedTasks()">只看失败</button>
      <button onclick="resetTaskFilters()">重置</button>
    </div>
    <div class=tablewrap tasktablewrap>
      <table class=tasktable>
        <thead><tr><th>图</th><th>时间</th><th>密钥</th><th>提示词</th><th>张数</th><th>状态</th><th>耗时</th><th>渠道</th><th>失败原因</th></tr></thead>
        <tbody id=taskRows><tr><td colspan=9 class=empty>加载中…</td></tr></tbody>
      </table>
    </div>
    <div class=pager id=taskPager></div>
  </section>
</div>

<div class=panel id=panel-usage>
  <section>
    <h2>用量</h2>
    <div class=usagecards>
      <div class=usagecard><b id=usageTodayImages>—</b><span>今日出图</span></div>
      <div class=usagecard><b id=usageFailRate>—</b><span>今日失败率</span></div>
      <div class=usagecard><b id=usageRunning>—</b><span>当前运行 / 排队</span></div>
    </div>
    <div class=poolgroups id=usagePoolGroups></div>
    <h2 style="margin-top:22px">按密钥 × 日期</h2>
    <p class=sec-hint>成功、失败、出图张数与平均耗时。任务和用量永久保留。</p>
    <div class=tablewrap>
      <table>
        <thead><tr><th>日期</th><th>密钥</th><th>成功任务</th><th>失败任务</th><th>出图张数</th><th>失败率</th><th>平均耗时</th></tr></thead>
        <tbody id=usageRows><tr><td colspan=7 class=empty>加载中…</td></tr></tbody>
      </table>
    </div>
  </section>
</div>

<div id=taskModal class=modal aria-hidden=true>
  <div class=modalcard role=dialog aria-modal=true aria-labelledby=taskModalTitle>
    <div class=modalhead>
      <h2 id=taskModalTitle>任务详情</h2>
      <button class=modalclose id=taskModalClose aria-label=关闭>×</button>
    </div>
    <div id=taskModalBody class=modalbody></div>
  </div>
</div>
""" % "".join(options)


def _cloud09_css() -> str:
    return """
<style>
.systembar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:10px 14px;margin:-8px 0 18px;font-size:12.5px;color:var(--muted)}
.sysitem{padding:3px 9px;border-radius:14px;background:var(--elev);border:1px solid var(--border);white-space:nowrap}
.sysitem b{color:var(--text);font-weight:650}.sysok{border-color:#b7e2c4;background:var(--okbg);color:var(--ok)}
.syswarn{border-color:#ecd6a8;background:var(--warnbg);color:var(--warn)}.sysloading{padding:3px}
.taskfilters{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
.taskfilters select,.taskfilters input{height:36px;border:1px solid var(--border2);border-radius:8px;background:#fff;color:var(--text);padding:6px 9px;font:inherit;font-size:13px}
.taskfilters label{font-size:12.5px;color:var(--muted);display:flex;align-items:center;gap:5px}
.taskfilters button{height:36px}.taskfilters #taskKeywordFilter{min-width:220px}
.tasktablewrap{overflow:auto}.tasktable{min-width:920px}.tasktable th,.tasktable td{white-space:nowrap}
.tasktable td.promptcell{white-space:normal;min-width:220px;max-width:330px}.taskprompt{font-weight:550;line-height:1.4}
.taskthumb{width:56px;height:56px;padding:0;border-radius:9px;overflow:hidden;background:#eef0f3;display:block}
.taskthumb img{width:100%;height:100%;object-fit:cover;display:block}.taskthumb.expired{background:repeating-linear-gradient(45deg,#eef0f3,#eef0f3 8px,#e7eaef 8px,#e7eaef 16px);font-size:10px;color:var(--muted);line-height:56px;text-align:center}
.taskreason{display:block;max-width:220px;overflow:hidden;text-overflow:ellipsis;color:var(--err);font-size:12px}
.taskid{font:11px/1.4 ui-monospace,Consolas,monospace;color:var(--muted)}
.usagecards{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:12px 0}
.usagecard{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:15px 17px;display:flex;flex-direction:column;gap:3px}
.usagecard b{font-size:25px;color:var(--text);font-variant-numeric:tabular-nums}.usagecard span{font-size:12.5px;color:var(--muted)}
.poolgroups{display:flex;gap:8px;flex-wrap:wrap}.poolgroup{border:1px solid var(--border);background:var(--surface);border-radius:18px;padding:5px 11px;font-size:12.5px;color:var(--muted)}.poolgroup b{color:var(--text)}
.modal{position:fixed;inset:0;background:rgba(18,24,32,.5);display:none;align-items:center;justify-content:center;padding:20px;z-index:80}
.modal.open{display:flex}.modalcard{background:var(--surface);border-radius:16px;box-shadow:0 24px 70px rgba(0,0,0,.25);width:min(940px,100%);max-height:90vh;overflow:auto}
.modalhead{position:sticky;top:0;background:var(--surface);border-bottom:1px solid var(--border);padding:14px 18px;display:flex;align-items:center;justify-content:space-between;z-index:2}
.modalhead h2{margin:0}.modalclose{font-size:24px;border:none;background:none;padding:0 6px;line-height:1}
.modalbody{padding:18px}.detailgrid{display:grid;grid-template-columns:minmax(0,1.08fr) minmax(280px,.92fr);gap:18px}
.detailblock{border:1px solid var(--border);border-radius:12px;padding:13px 15px;background:var(--elev);margin-bottom:12px}
.detailblock h3{font-size:13px;color:var(--muted);margin:0 0 7px}.detailprompt{white-space:pre-wrap;overflow-wrap:anywhere;line-height:1.65}
.detailimages{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:10px}
.detailimages img,.detailimages .expiredimg{width:100%;aspect-ratio:1/1;object-fit:cover;border-radius:10px;background:#eef0f3}.detailimages .expiredimg{display:grid;place-items:center;color:var(--muted);font-size:12px;background:repeating-linear-gradient(45deg,#eef0f3,#eef0f3 10px,#e7eaef 10px,#e7eaef 20px)}
.detailmeta{display:grid;grid-template-columns:auto 1fr;gap:6px 12px;font-size:13px}.detailmeta dt{color:var(--muted)}.detailmeta dd{margin:0;overflow-wrap:anywhere}
@media(max-width:820px){.systembar{gap:6px}.detailgrid{grid-template-columns:1fr}.usagecards{grid-template-columns:1fr}.taskfilters #taskKeywordFilter{min-width:0;flex:1 1 200px}}
@media(max-width:680px){.tasktablewrap{overflow:visible}.tasktable{min-width:0}.tasktable thead{display:none}.tasktable,.tasktable tbody,.tasktable tr,.tasktable td{display:block;width:100%}.tasktable tr{border:1px solid var(--border);border-radius:12px;padding:10px;margin-bottom:10px;background:#fff}.tasktable td{border:0;padding:6px 0;white-space:normal}.tasktable td:before{display:block;color:var(--muted);font-size:11px;margin-bottom:2px}.tasktable td:nth-child(1):before{content:'缩略图'}.tasktable td:nth-child(2):before{content:'时间'}.tasktable td:nth-child(3):before{content:'密钥'}.tasktable td:nth-child(4):before{content:'提示词'}.tasktable td:nth-child(5):before{content:'张数'}.tasktable td:nth-child(6):before{content:'状态'}.tasktable td:nth-child(7):before{content:'耗时'}.tasktable td:nth-child(8):before{content:'渠道'}.tasktable td:nth-child(9):before{content:'失败原因'}.tasktable td.promptcell{max-width:none}.modal{padding:8px}.modalbody{padding:13px}}
</style>
"""


def _dur(j: dict) -> str:
    if j["finished"] and j["created"]:
        return "%d 秒" % round(j["finished"] - j["created"])
    return "—"


def _key_group_controls(prefix: str, selected: list[str]) -> str:
    labels = {"free": "免费组", "plus": "Plus 组", "pro": "Pro 组"}
    return "".join(
        "<label class=check><input id='%s-%s' type=checkbox name=groups value='%s' %s> %s</label>"
        % (
            html.escape(prefix, quote=True),
            group,
            group,
            "checked" if group in selected else "",
            labels[group],
        )
        for group in POOL_GROUPS
    )


def _key_account_controls(
    prefix: str,
    choices: list[dict],
    selected: list[str],
) -> str:
    if not choices:
        return (
            "<div class=keywhitelist data-account-picker>"
            "<span class=hint>当前没有 Plus/Pro 账号可选；某组留空时使用该组全部账号。</span>"
            "</div>"
        )
    body = []
    for item in choices:
        aid = str(item.get("id") or "")
        label = "%s · %s · %s" % (
            "Plus" if item.get("group") == "plus" else "Pro",
            item.get("name") or item.get("email") or "未命名",
            item.get("id") or "",
        )
        body.append(
            "<label class=check><input type=checkbox name=accounts value='%s' %s> %s</label>"
            % (
                html.escape(aid, quote=True),
                "checked" if aid in selected else "",
                html.escape(label),
            )
        )
    return (
        "<div class=keywhitelist data-account-picker>"
        "<div class=keywhitelist-title>Plus/Pro 共用账号白名单</div>"
        "<div class=checkgrid>%s</div>"
        "<div class=hint>Plus 与 Pro 共用这一份名单；留空 = 两组全部。免费组不参与账号白名单。</div>"
        "</div>"
    ) % "".join(body)


def _cloud09_script() -> str:
    return """
<script>
var _CSRF='__CSRF_TOKEN__';
function _adminFetch(url,opts){
  opts=opts||{};
  opts.credentials='same-origin';
  var method=String(opts.method||'GET').toUpperCase();
  if(method!=='GET'){
    opts.headers=Object.assign({},opts.headers||{},{'X-CSRF-Token':_CSRF});
  }
  return fetch(url,opts);
}
var _taskPage=1;
function _esc(v){return String(v==null?'':v).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function _fmtTs(ts){if(!ts)return '—';var d=new Date(Number(ts)*1000);return d.toLocaleString('zh-CN',{hour12:false});}
function _fmtDur(sec){if(sec===null||sec===undefined)return '—';sec=Math.max(0,Number(sec));if(sec<60)return sec.toFixed(1)+' 秒';return Math.floor(sec/60)+' 分 '+Math.round(sec%60)+' 秒';}
function _fmtBytes(n){n=Number(n||0);if(n<1024)return n+' B';if(n<1048576)return (n/1024).toFixed(1)+' KB';if(n<1073741824)return (n/1048576).toFixed(1)+' MB';return (n/1073741824).toFixed(2)+' GB';}
function _api(path,params){
  var qs=new URLSearchParams(params||{});
  var url='/bampiao-manage/'+path+(qs.toString()?'?'+qs.toString():'');
  return _adminFetch(url).then(function(r){
    if(!r.ok)return r.text().then(function(t){throw new Error(t||('HTTP '+r.status));});
    return r.json();
  });
}
function loadTasks(page){
  _taskPage=page||1;
  var box=document.getElementById('taskRows');if(!box)return Promise.resolve();
  box.innerHTML='<tr><td colspan=9 class=empty>加载中…</td></tr>';
  var params={page:_taskPage,limit:30,key_id:document.getElementById('taskKeyFilter').value,
    status:document.getElementById('taskStatusFilter').value,
    from:document.getElementById('taskFromFilter').value,
    to:document.getElementById('taskToFilter').value,
    q:document.getElementById('taskKeywordFilter').value.trim()};
  return _api('tasks',params).then(function(d){
    if(!d.items.length){box.innerHTML='<tr><td colspan=9 class=empty>没有符合条件的任务</td></tr>';}
    else{
      box.innerHTML=d.items.map(function(t){
        var thumb=t.expired?'<span class="taskthumb expired">已过期</span>':(t.thumbnail_path?'<button class=taskthumb onclick="openTask(\''+_esc(t.id)+'\')"><img loading=lazy src="'+_esc(t.thumbnail_path)+'" alt="任务缩略图"></button>':'<span class="taskthumb expired">无图</span>');
        var reason=t.reason||(t.error_code||'');
        return '<tr data-task-id="'+_esc(t.id)+'">'+
          '<td>'+thumb+'</td><td>'+_esc(_fmtTs(t.created_at))+'<br><span class=taskid>'+_esc(t.id)+'</span></td>'+
          '<td><b>'+_esc(t.key_name)+'</b><br><span class=taskid>'+_esc(t.key_id)+'</span></td>'+
          '<td class=promptcell><button class=mini-link onclick="openTask(\''+_esc(t.id)+'\')">'+_esc(t.prompt_summary||'（空提示词）')+'</button></td>'+
          '<td>'+t.n+' 张<br><span class=taskid>已存 '+t.image_count+'</span></td>'+
          '<td><span class="pill '+_esc(t.status_class)+'">'+_esc(t.status_label)+'</span></td>'+
          '<td>'+_esc(_fmtDur(t.elapsed_seconds))+'</td>'+
          '<td><span class="task-channel is-'+_esc(t.source_class||'unknown')+'">'+_esc(t.source_label||t.source||'—')+'</span></td>'+
          '<td><span class=taskreason title="'+_esc(reason)+'">'+_esc(reason||'—')+'</span></td></tr>';
      }).join('');
    }
    var pg=document.getElementById('taskPager');
    pg.innerHTML='<span class=pginfo>共 '+d.total+' 条'+(d.pages?' · 第 '+d.page+'/'+d.pages+' 页':'')+'</span>'+
      '<button class=pgbtn '+(d.has_prev?'':'disabled')+' onclick="loadTasks('+(d.page-1)+')">‹ 上一页</button>'+
      '<button class=pgbtn '+(d.has_next?'':'disabled')+' onclick="loadTasks('+(d.page+1)+')">下一页 ›</button>';
  }).catch(function(e){box.innerHTML='<tr><td colspan=9 class=empty>加载失败：'+_esc(e.message)+'</td></tr>';});
}
function onlyFailedTasks(){document.getElementById('taskStatusFilter').value='failed';loadTasks(1);}
function resetTaskFilters(){
  document.getElementById('taskKeyFilter').value='';
  document.getElementById('taskStatusFilter').value='';
  document.getElementById('taskFromFilter').value='';
  document.getElementById('taskToFilter').value='';
  document.getElementById('taskKeywordFilter').value='';
  loadTasks(1);
}
function openTask(id){
  var modal=document.getElementById('taskModal'),body=document.getElementById('taskModalBody');
  modal.classList.add('open');modal.setAttribute('aria-hidden','false');body.innerHTML='<div class=empty-state>加载详情…</div>';
  _api('task_detail',{id:id}).then(function(t){
    var images=(t.images||[]).map(function(im){
      if(im.expired)return '<div class=expiredimg>图片已过期</div>';
      return '<a href="'+_esc(im.url)+'" target=_blank><img loading=lazy src="'+_esc(im.url)+'" alt="任务图片 '+(im.idx+1)+'"></a>';
    }).join('')||'<div class=expiredimg>无图片</div>';
    body.innerHTML='<div class=detailgrid><div>'+
      '<div class=detailblock><h3>完整提示词</h3><div class=detailprompt>'+_esc(t.prompt)+'</div></div>'+
      '<div class=detailblock><h3>时间线</h3><dl class=detailmeta>'+
      '<dt>创建</dt><dd>'+_esc(_fmtTs(t.created_at))+'</dd><dt>开始</dt><dd>'+_esc(_fmtTs(t.started_at))+'</dd>'+
      '<dt>完成</dt><dd>'+_esc(_fmtTs(t.finished_at))+'</dd><dt>耗时</dt><dd>'+_esc(_fmtDur(t.elapsed_seconds))+'</dd>'+
      '<dt>渠道</dt><dd><span class="task-channel is-'+_esc(t.source_class||'unknown')+'">'+_esc(t.source_label||t.source||'—')+'</span></dd><dt>账号</dt><dd class=mono>'+_esc(t.account||'—')+'</dd></dl></div>'+
      '<div class=detailblock><h3>失败原因 / 重试</h3><div>'+_esc(t.reason||'无失败')+'</div>'+
      '<div class=taskid style="margin-top:6px">error_code='+_esc(t.error_code||'—')+' · 任务库只记录网关最终结果，不记录上游内部重试次数。</div></div></div>'+
      '<div><div class=detailblock><h3>任务参数</h3><dl class=detailmeta>'+
      '<dt>任务号</dt><dd>'+_esc(t.id)+'</dd><dt>密钥</dt><dd>'+_esc(t.key.name)+' <span class=taskid>'+_esc(t.key.id)+'</span></dd>'+
      '<dt>状态</dt><dd><span class="pill '+_esc(t.status_class)+'">'+_esc(t.status_label)+'</span></dd>'+
      '<dt>张数</dt><dd>'+t.n+'（已存 '+t.image_count+'）</dd><dt>尺寸</dt><dd>'+_esc(t.size||'自动')+'</dd></dl></div>'+
      '<div class=detailblock><h3>图片</h3><div class=detailimages>'+images+'</div></div></div></div>';
  }).catch(function(e){body.innerHTML='<div class=empty-state>详情加载失败：'+_esc(e.message)+'</div>';});
}
function closeTaskModal(){var m=document.getElementById('taskModal');m.classList.remove('open');m.setAttribute('aria-hidden','true');}
document.getElementById('taskModalClose').onclick=closeTaskModal;
document.getElementById('taskModal').onclick=function(e){if(e.target===this)closeTaskModal();};
document.addEventListener('keydown',function(e){if(e.key==='Escape')closeTaskModal();});
function loadUsage(){
  _api('usage',{days:30}).then(function(d){
    document.getElementById('usageTodayImages').textContent=d.overview.today_images;
    document.getElementById('usageFailRate').textContent=d.overview.today_fail_rate.toFixed(1)+'%';
    document.getElementById('usageRunning').textContent=d.overview.running+' / '+d.overview.queued;
    var labels={free:'免费',plus:'Plus',pro:'Pro'};
    document.getElementById('usagePoolGroups').innerHTML=Object.keys(d.overview.pool_groups).map(function(g){
      var x=d.overview.pool_groups[g];return '<span class=poolgroup>'+labels[g]+' <b>'+x.available+'/'+x.total+'</b> 可用</span>';
    }).join('');
    var body=document.getElementById('usageRows');
    body.innerHTML=d.rows.length?d.rows.map(function(r){
      return '<tr><td>'+_esc(r.date)+'</td><td><b>'+_esc(r.key_name)+'</b><br><span class=taskid>'+_esc(r.key_id)+'</span></td>'+
        '<td>'+r.ok_count+'</td><td>'+r.fail_count+'</td><td>'+r.img_count+'</td><td>'+Number(r.fail_rate).toFixed(1)+'%</td><td>'+_esc(_fmtDur(r.avg_elapsed))+'</td></tr>';
    }).join(''):'<tr><td colspan=7 class=empty>还没有用量记录</td></tr>';
  }).catch(function(e){document.getElementById('usageRows').innerHTML='<tr><td colspan=7 class=empty>用量加载失败：'+_esc(e.message)+'</td></tr>';});
}
function loadSystemStatus(){
  _api('system_status',{}).then(function(s){
    var cleanup=s.last_cleanup;
    var cleanupText=cleanup?('最近清理 '+_fmtTs(new Date(cleanup.at).getTime()/1000)+' · 删 '+cleanup.deleted_files+' 个 / '+_fmtBytes(cleanup.deleted_bytes)+' · 错误 '+cleanup.errors):'暂无清理记录';
    var free=s.disk.free_ratio;
    var diskClass=(free!==null&&free<15)?'syswarn':'sysok';
    document.getElementById('systemStatusBar').innerHTML=
      '<span class="sysitem '+diskClass+'">磁盘剩余 <b>'+(free===null?'—':free+'%')+'</b> · '+_fmtBytes(s.disk.free)+'</span>'+
      '<span class=sysitem>图片目录 <b>'+_fmtBytes(s.images_bytes)+'</b></span>'+
      '<span class=sysitem>'+_esc(cleanupText)+'</span>'+
      '<span class=sysitem>同源版本 <b>'+_esc(s.versions.gateway)+'</b> · gw / admin / web</span>'+
      '<span class=sysitem>全局并发 <b>'+s.concurrency.used+'/'+s.concurrency.limit+'</b></span>';
  }).catch(function(e){document.getElementById('systemStatusBar').innerHTML='<span class="sysitem syswarn">系统状态读取失败：'+_esc(e.message)+'</span>';});
}
document.querySelectorAll('.tab').forEach(function(t){
  t.addEventListener('click',function(){
    if(t.dataset.tab==='tasks')loadTasks(1);
    if(t.dataset.tab==='usage'){loadUsage();loadSystemStatus();}
  });
});
loadSystemStatus();
(function(){
  var active=document.querySelector('.panel.active');
  if(active&&active.id==='panel-tasks')loadTasks(1);
  if(active&&active.id==='panel-usage')loadUsage();
})();
</script>
"""


# ============================================================
# 半瓢 · 云端中控台 页面渲染（2026-11-23 前端重构）
# 后端路由/鉴权/CSRF 均沿用原实现，这里只负责生成页面与只读统计。
# ============================================================
# 半瓢 · 云端中控台 页面渲染（2026-11-23 前端重构）
# 后端路由/鉴权/CSRF 均沿用原实现，这里只负责生成页面与只读统计。
# ============================================================
# 半瓢 · 云端中控台 页面渲染（2026-11-23 前端重构）
# 后端路由/鉴权/CSRF 均沿用原实现，这里只负责生成页面与只读统计。
# ============================================================
# 半瓢 · 云端中控台 页面渲染（2026-11-23 前端重构）
# 后端路由/鉴权/CSRF 均沿用原实现，这里只负责生成页面与只读统计。
# ============================================================
# 半瓢 · 云端中控台 页面渲染（2026-11-23 前端重构）
# 后端路由/鉴权/CSRF 均沿用原实现，这里只负责生成页面与只读统计。
# ============================================================
# 半瓢 · 云端中控台 页面渲染（2026-11-23 前端重构）
# 后端路由/鉴权/CSRF 均沿用原实现，这里只负责生成页面与只读统计。
# ============================================================
# 半瓢 · 云端中控台 页面渲染（2026-11-23 前端重构）
# 后端路由/鉴权/CSRF 均沿用原实现，这里只负责生成页面与只读统计。
# ============================================================
# 半瓢 · 云端中控台 页面渲染（2026-11-23 前端重构）
# 后端路由/鉴权/CSRF 均沿用原实现，这里只负责生成页面与只读统计。
# ============================================================

MANAGE_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>半瓢 · 云端中控台</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64' fill='none'%3E%3Crect x='2.5' y='2.5' width='59' height='59' rx='16' fill='%230b1915' stroke='%2310b981' stroke-opacity='0.55' stroke-width='2.5'/%3E%3Cpath d='M13 33 A19 19 0 0 0 51 33 Z' fill='%2310b981'/%3E%3Cpath d='M35 27 C36 16.5 44.5 12.5 52.5 13.5 C50.5 22 44.5 27 35 27 Z' fill='%23a7f3d0'/%3E%3Ccircle cx='22' cy='23' r='3' fill='%2334d399'/%3E%3C/svg%3E">
<style>

:root {
  color-scheme: dark;
  --bg: #07090d;
  --bg-elev: #0f131a;
  --bg-glass: rgba(13, 17, 23, 0.86);
  --bg-card: rgba(17, 21, 29, 0.92);
  --bg-subtle: rgba(255, 255, 255, 0.045);
  --bg-hover: rgba(255, 255, 255, 0.085);
  --border: rgba(255, 255, 255, 0.085);
  --border-strong: rgba(255, 255, 255, 0.17);
  --text: #f3f4f6;
  --text-2: #9ca3af;
  --text-3: #6b7280;
  --accent: #10b981;
  --accent-bright: #34d399;
  --accent-soft: rgba(16, 185, 129, 0.14);
  --accent-border: rgba(16, 185, 129, 0.36);
  --cyan: #38bdf8;
  --cyan-soft: rgba(56, 189, 248, 0.13);
  --purple: #a78bfa;
  --purple-soft: rgba(167, 139, 250, 0.14);
  --warn: #f59e0b;
  --warn-soft: rgba(245, 158, 11, 0.14);
  --danger: #f43f5e;
  --danger-soft: rgba(244, 63, 94, 0.14);
  --shadow: 0 24px 64px rgba(0, 0, 0, 0.56);
  --radius-lg: 18px;
  --radius-md: 13px;
  --ease-out-apple: cubic-bezier(0.22, 1, 0.36, 1);
  --ease-press: cubic-bezier(0.2, 0, 0, 1);
  --dur-press: 100ms;
  --dur-pop: 200ms;
  --dur-stage: 260ms;
  --dur-state: 340ms;
  --sans: "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", system-ui, -apple-system, sans-serif;
  --mono: "JetBrains Mono", "Cascadia Code", Consolas, monospace;
  --logo-bg: linear-gradient(145deg, #0d1f1a, #081310);
  --logo-border: rgba(52, 211, 153, 0.42);
  --logo-bowl-base: rgba(6, 78, 59, 0.62);
  --logo-bowl-rim: rgba(110, 231, 183, 0.55);
  --logo-leaf: #a7f3d0;
  --logo-dew: #34d399;
  --logo-wave-crest: rgba(167, 243, 208, 0.85);
}

[data-theme="light"] {
  color-scheme: light;
  --bg: #f4f5f7;
  --bg-elev: #ffffff;
  --bg-glass: rgba(255, 255, 255, 0.92);
  --bg-card: #ffffff;
  --bg-subtle: rgba(15, 23, 42, 0.04);
  --bg-hover: rgba(15, 23, 42, 0.075);
  --border: rgba(15, 23, 42, 0.085);
  --border-strong: rgba(15, 23, 42, 0.17);
  --text: #111827;
  --text-2: #4b5563;
  --text-3: #9ca3af;
  --accent: #059669;
  --accent-bright: #10b981;
  --accent-soft: rgba(5, 150, 105, 0.10);
  --accent-border: rgba(5, 150, 105, 0.32);
  --cyan: #0284c7;
  --cyan-soft: rgba(2, 132, 199, 0.10);
  --purple: #7c3aed;
  --purple-soft: rgba(124, 58, 237, 0.10);
  --warn: #d97706;
  --warn-soft: rgba(217, 119, 6, 0.10);
  --danger: #e11d48;
  --danger-soft: rgba(225, 29, 72, 0.10);
  --shadow: 0 20px 48px rgba(15, 23, 42, 0.08);
  --logo-bg: linear-gradient(145deg, #ffffff, #ecfdf5);
  --logo-border: rgba(5, 150, 105, 0.34);
  --logo-bowl-base: rgba(16, 185, 129, 0.16);
  --logo-bowl-rim: rgba(5, 150, 105, 0.42);
  --logo-leaf: #059669;
  --logo-dew: #10b981;
  --logo-wave-crest: rgba(255, 255, 255, 0.85);
}

* { box-sizing: border-box; }
html, body {
  margin: 0; min-height: 100%; overflow-x: hidden;
  background: var(--bg); color: var(--text); font: 13.5px/1.6 var(--sans);
  -webkit-font-smoothing: antialiased; transition: background .25s ease, color .25s ease;
}

.ambient-bg { position: fixed; inset: 0; pointer-events: none; z-index: 0; overflow: hidden; }
.ambient-bg::before, .ambient-bg::after {
  content: ""; position: absolute; width: 60vw; height: 44vh; border-radius: 50%; filter: blur(100px); opacity: 0.11;
  animation: drift 18s ease-in-out infinite alternate;
}
.ambient-bg::before { top: -15vh; left: -12vw; background: radial-gradient(circle, var(--accent-bright), transparent 70%); }
.ambient-bg::after { bottom: -18vh; right: -10vw; background: radial-gradient(circle, var(--cyan), transparent 70%); animation-delay: -9s; }
@keyframes drift { 0% { transform: translate(0,0) scale(1); } 100% { transform: translate(6vw, 4vh) scale(1.12); } }

button, input, select, textarea { font: inherit; color: inherit; }
button { cursor: pointer; border: 0; background: none; }
input[type="checkbox"] { accent-color: var(--accent); cursor: pointer; }
[hidden] { display: none !important; }
.mono { font-family: var(--mono); }
.num, .nowrap { font-variant-numeric: tabular-nums; white-space: nowrap; }

/* 顶部栏（桌面 + 手机统一只保留这 1 层顶栏 + 下方导航，不叠三栏） */
.topbar {
  position: sticky; top: 0; z-index: 40;
  border-bottom: 1px solid var(--border);
  background: var(--bg-glass);
  backdrop-filter: blur(20px); -webkit-backdrop-filter: blur(20px);
}
.topbar-inner {
  width: min(1360px, calc(100% - 24px));
  height: 56px; margin: 0 auto;
  display: flex; align-items: center; gap: 10px;
}
.brand { display: flex; align-items: center; gap: 8px; font-weight: 700; font-size: 15px; flex-shrink: 0; white-space: nowrap; }
.brand-mark {
  position: relative; width: 36px; height: 36px; border-radius: 11px; overflow: hidden;
  display: grid; place-items: center; background: var(--logo-bg); border: 1px solid var(--logo-border);
  flex-shrink: 0; transition: background .25s ease, border-color .25s ease;
}
.brand-svg { width: 100%; height: 100%; display: block; }
.brand-wave-level { transition: transform .4s ease; }
.brand-wave-front { animation: bpWaveFlow 2.8s linear infinite; }
.brand-wave-back { animation: bpWaveFlowRev 3.9s linear infinite; }
.brand-leaf { transform-origin: 35px 26px; animation: bpLeafSway 3.6s ease-in-out infinite; }
.brand-dew { transform-origin: 20.5px 21px; animation: bpDewBreath 2.6s ease-in-out infinite; }
.brand:hover .brand-wave-level { transform: translateY(-3.5px); }
.brand:hover .brand-wave-front { animation-duration: 1.3s; }
.brand:hover .brand-wave-back { animation-duration: 1.9s; }
@keyframes bpWaveFlow { 0% { transform: translateX(0); } 100% { transform: translateX(-28px); } }
@keyframes bpWaveFlowRev { 0% { transform: translateX(-28px); } 100% { transform: translateX(0); } }
@keyframes bpLeafSway { 0%, 100% { transform: rotate(0deg); } 50% { transform: rotate(6deg); } }
@keyframes bpDewBreath { 0%, 100% { transform: scale(1); opacity: 0.78; } 50% { transform: scale(1.22); opacity: 1; } }
.env-badge {
  font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px;
  background: var(--accent-soft); color: var(--accent-bright); border: 1px solid var(--accent-border); white-space: nowrap;
}

.cmd-trigger {
  display: flex; align-items: center; gap: 8px; padding: 6px 12px; border-radius: 10px;
  background: var(--bg-subtle); border: 1px solid var(--border); color: var(--text-3);
  font-size: 12.5px; margin-left: 8px; min-width: 200px; transition: color var(--dur-pop) var(--ease-out-apple), background-color var(--dur-pop) var(--ease-out-apple), border-color var(--dur-pop) var(--ease-out-apple), transform var(--dur-press) var(--ease-press); white-space: nowrap;
}
.cmd-trigger:hover { border-color: var(--border-strong); color: var(--text-2); background: var(--bg-hover); }
.kbd {
  margin-left: auto; font-family: var(--mono); font-size: 10.5px; padding: 1px 6px;
  border-radius: 5px; background: var(--bg-elev); border: 1px solid var(--border); color: var(--text-2);
}

.spacer { flex: 1; }

.telemetry-group { display: flex; align-items: center; gap: 8px; }
.tele-wrap { position: relative; }
.sys-pill {
  position: relative; display: inline-flex; align-items: center; gap: 6px;
  padding: 4px 10px; border-radius: 999px; background: var(--bg-subtle);
  border: 1px solid var(--border); font-size: 12px; color: var(--text-2); white-space: nowrap;
}
.sys-pill:hover, .sys-pill:focus-visible { border-color: var(--border-strong); color: var(--text); }
.dot-live { width: 7px; height: 7px; border-radius: 50%; background: var(--accent-bright); animation: pulse 2s infinite; flex-shrink: 0; }
@keyframes pulse { 0% { box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.7); } 70% { box-shadow: 0 0 0 7px rgba(52, 211, 153, 0); } 100% { box-shadow: 0 0 0 0 rgba(52, 211, 153, 0); } }
.sys-popover {
  position: absolute; top: calc(100% + 10px); right: 0; width: min(360px, calc(100vw - 24px)); padding: 14px;
  border-radius: 13px; background: var(--bg-elev); border: 1px solid var(--border-strong);
  box-shadow: var(--shadow); opacity: 0; transform: translateY(-6px); pointer-events: none; transition: opacity var(--dur-pop) var(--ease-out-apple), transform var(--dur-pop) var(--ease-out-apple); z-index: 60;
}
.tele-wrap.is-open .sys-popover { opacity: 1; transform: translateY(0); pointer-events: auto; }
@media (hover: hover) and (pointer: fine) {
  .tele-wrap:hover .sys-popover { opacity: 1; transform: translateY(0); pointer-events: auto; }
}
.sys-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding-bottom: 8px; border-bottom: 1px solid var(--border); margin-bottom: 8px; }
.sys-tag { padding: 2px 8px; border-radius: 999px; background: var(--accent-soft); color: var(--accent-bright); font-size: 11px; font-weight: 700; white-space: nowrap; }
.sys-close { width: 24px; height: 24px; border-radius: 50%; color: var(--text-2); background: var(--bg-subtle); margin-left: auto; }
.sys-row { display: flex; justify-content: space-between; gap: 10px; padding: 4px 0; font-size: 12px; }
.sys-row span { color: var(--text-2); }
.slot-bar { display: grid; grid-template-columns: repeat(16, minmax(0, 1fr)); gap: 3px; margin: 7px 0 10px; }
.slot-cell { height: 9px; border-radius: 3px; background: var(--bg-subtle); border: 1px solid var(--border); }
.slot-cell.busy { background: var(--accent-bright); border-color: var(--accent); }
.sys-task { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 6px 8px; border-radius: 8px; background: var(--bg-subtle); font-size: 12px; margin-bottom: 5px; }
.sys-task > div { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sys-task > span { color: var(--text-2); white-space: nowrap; }
.sys-label { display: flex; justify-content: space-between; gap: 8px; color: var(--text-3); font-size: 11.5px; font-weight: 700; margin: 10px 0 5px; }
.disk-bar { display: flex; height: 8px; border-radius: 999px; overflow: hidden; background: var(--bg-subtle); margin: 6px 0 10px; }
.disk-used-other { background: var(--border-strong); }
.disk-used-bp { background: var(--accent-bright); }

.mobile-mini-pill { display: none; }

.icon-btn, .ghost-btn, .primary-btn {
  height: 34px; border-radius: 10px; display: inline-flex; align-items: center; justify-content: center;
  gap: 5px; font-size: 12.5px; font-weight: 600; transition: color var(--dur-pop) var(--ease-out-apple), background-color var(--dur-pop) var(--ease-out-apple), border-color var(--dur-pop) var(--ease-out-apple), transform var(--dur-press) var(--ease-press); flex-shrink: 0; white-space: nowrap;
}
.icon-btn { width: 34px; border: 1px solid var(--border); background: var(--bg-subtle); color: var(--text-2); }
.ghost-btn { padding: 0 11px; border: 1px solid var(--border); background: var(--bg-subtle); color: var(--text-2); }
.icon-btn:hover, .ghost-btn:hover { background: var(--bg-hover); color: var(--text); border-color: var(--border-strong); }
.primary-btn { padding: 0 13px; background: linear-gradient(135deg, var(--accent), #059669); color: #fff; box-shadow: 0 6px 20px rgba(16, 185, 129, 0.28); }
.primary-btn:hover { transform: translateY(-1px); box-shadow: 0 10px 26px rgba(16, 185, 129, 0.38); }

/* 二级导航栏（桌面单排；手机端转为 3×2 宫格，全部按钮 100% 可见直点，零隐藏！） */
.subnav-wrap {
  border-bottom: 1px solid var(--border);
  background: rgba(13, 17, 23, 0.45);
  backdrop-filter: blur(12px);
  position: relative; z-index: 30;
}
[data-theme="light"] .subnav-wrap { background: rgba(255, 255, 255, 0.72); }
.subnav {
  width: min(1360px, calc(100% - 24px));
  margin: 0 auto; display: flex; align-items: center; gap: 6px; padding: 8px 0;
}
.nav-tab {
  display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  padding: 7px 14px; border-radius: 10px; font-size: 13px; font-weight: 600;
  color: var(--text-2); white-space: nowrap; transition: color var(--dur-pop) var(--ease-out-apple), background-color var(--dur-pop) var(--ease-out-apple), border-color var(--dur-pop) var(--ease-out-apple), transform var(--dur-press) var(--ease-press);
}
.nav-tab:hover { color: var(--text); background: var(--bg-subtle); }
.nav-tab.active { color: var(--text); background: var(--bg-elev); border: 1px solid var(--border-strong); box-shadow: 0 4px 14px rgba(0, 0, 0, 0.16); }
.badge-count { font-size: 11px; font-weight: 700; padding: 1px 6px; border-radius: 999px; background: var(--bg-subtle); color: var(--text-2); white-space: nowrap; }
.badge-count.warn { background: var(--warn-soft); color: var(--warn); }
.badge-count.err { background: var(--danger-soft); color: var(--danger); }

.main { position: relative; z-index: 1; width: min(1360px, calc(100% - 24px)); margin: 0 auto; padding: 18px 0 80px; }

.action-banner {
  display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  padding: 10px 14px; border-radius: var(--radius-md); background: var(--accent-soft);
  border: 1px solid var(--accent-border); margin-bottom: 16px; animation: slideIn .3s cubic-bezier(.22,1,.36,1);
}
@keyframes slideIn { from { opacity: 0; transform: translateY(-8px); } to { opacity: 1; transform: translateY(0); } }

.panel { display: none; animation: panelIn .26s cubic-bezier(.22,1,.36,1); }
.panel.active { display: block; }
@keyframes panelIn { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: translateY(0); } }

/* 4 张对称 KPI 卡片 */
.kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px; }
.kpi-card {
  position: relative; overflow: hidden; padding: 16px 18px; border-radius: var(--radius-md);
  border: 1px solid var(--border); background: var(--bg-card); backdrop-filter: blur(16px);
  transition: transform .18s ease, border-color .18s ease;
}
.kpi-card:hover { transform: translateY(-2px); border-color: var(--border-strong); }
.kpi-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 12px; color: var(--text-2); white-space: nowrap; }
.kpi-delta { font-size: 11px; font-weight: 600; padding: 1px 7px; border-radius: 999px; background: var(--accent-soft); color: var(--accent-bright); white-space: nowrap; }
.kpi-delta.warn { background: var(--warn-soft); color: var(--warn); }
.kpi-val { font-size: 28px; font-weight: 700; line-height: 1.2; margin: 8px 0 4px; letter-spacing: -0.02em; white-space: nowrap; }
.kpi-val small { font-size: 14px; color: var(--text-3); font-weight: 500; }
.kpi-sub { font-size: 11.5px; color: var(--text-3); display: flex; justify-content: space-between; align-items: center; gap: 6px; }
.spark { width: 64px; height: 22px; flex-shrink: 0; }

/* 图表区 */
.charts-row-1 { display: grid; grid-template-columns: 1.65fr 1fr; gap: 14px; margin-bottom: 14px; }
.charts-row-2 { display: grid; grid-template-columns: 1fr 1fr 1.15fr; gap: 14px; margin-bottom: 14px; }
.glass-card { padding: 18px 20px; border-radius: var(--radius-lg); border: 1px solid var(--border); background: var(--bg-card); backdrop-filter: blur(18px); min-width: 0; }
.card-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; margin-bottom: 14px; }
.card-title { font-size: 14.5px; font-weight: 700; margin: 0; }

.trend-wrap { position: relative; height: 220px; }
.trend-svg { width: 100%; height: 100%; overflow: visible; }
.chart-tooltip {
  position: absolute; top: 8px; right: auto; width: max-content; max-width: 180px; padding: 9px 12px; border-radius: 10px;
  background: var(--bg-elev); border: 1px solid var(--border-strong); box-shadow: var(--shadow);
  font-size: 12px; pointer-events: none; opacity: 0; transition: opacity .15s;
}
.chart-tooltip.show { opacity: 1; }
.bar-anim { transform-origin: bottom; animation: barRise .65s cubic-bezier(.22,1,.36,1) backwards; }
@keyframes barRise { from { transform: scaleY(0); } to { transform: scaleY(1); } }
.line-anim { stroke-dasharray: 1000; stroke-dashoffset: 1000; animation: drawLine 1.1s ease forwards; }
@keyframes drawLine { to { stroke-dashoffset: 0; } }

.donut-layout { display: grid; grid-template-columns: 146px 1fr; gap: 16px; align-items: center; }
.donut-box { position: relative; width: 146px; height: 146px; margin: 0 auto; }
.donut-center { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; pointer-events: none; }
.donut-center b { font-size: 24px; line-height: 1.1; }
.donut-center span { font-size: 11.5px; color: var(--text-3); }
.donut-seg { cursor: pointer; transition: opacity .18s, stroke-width .18s; }
.donut-seg:hover { stroke-width: 18; opacity: 0.9; }
.legend-list { display: grid; gap: 6px; }
.legend-item { display: flex; align-items: center; justify-content: space-between; padding: 4px 8px; border-radius: 8px; font-size: 12px; cursor: pointer; transition: background .14s; white-space: nowrap; }
.legend-item:hover { background: var(--bg-hover); }
.legend-dot { width: 8px; height: 8px; border-radius: 50%; margin-right: 7px; display: inline-block; flex-shrink: 0; }

.pool-metrics { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin-top: 14px; padding-top: 12px; border-top: 1px solid var(--border); }
.pool-metric { padding: 10px 12px; border-radius: 10px; background: var(--bg-subtle); }
.pool-metric span { display: block; color: var(--text-3); font-size: 11.5px; }
.pool-metric b { display: block; margin-top: 3px; font-size: 15px; }
.act-row { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.select-page { display: inline-flex; align-items: center; gap: 6px; }

.dist-list, .rank-list { display: grid; gap: 10px; }
.dist-row { display: grid; grid-template-columns: 64px 1fr 44px; align-items: center; gap: 8px; font-size: 12px; white-space: nowrap; }
.dist-bar { height: 8px; border-radius: 999px; background: var(--bg-subtle); overflow: hidden; }
.dist-fill { height: 100%; border-radius: inherit; background: linear-gradient(90deg, var(--cyan), var(--accent-bright)); }
.reason-stack { display: flex; height: 10px; border-radius: 999px; overflow: hidden; gap: 2px; margin-bottom: 12px; }
.reason-item { display: flex; align-items: center; justify-content: space-between; padding: 5px 8px; border-radius: 8px; font-size: 12px; cursor: pointer; gap: 8px; }
.reason-item:hover { background: var(--bg-hover); }
.rank-item { display: grid; grid-template-columns: 20px 1fr auto; align-items: center; gap: 8px; padding: 6px 8px; border-radius: 9px; background: var(--bg-subtle); }
.rank-no { font-size: 11px; font-weight: 700; color: var(--text-3); text-align: center; }

.quick-pulse-strip {
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  padding: 13px 18px; border-radius: var(--radius-md); border: 1px solid var(--border); background: var(--bg-card);
}

/* 筛选与分页 */
.filter-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; }
.pill-btn { padding: 5px 12px; border-radius: 999px; font-size: 12.5px; font-weight: 500; color: var(--text-2); border: 1px solid var(--border); background: var(--bg-subtle); transition: color var(--dur-pop) var(--ease-out-apple), background-color var(--dur-pop) var(--ease-out-apple), border-color var(--dur-pop) var(--ease-out-apple), transform var(--dur-press) var(--ease-press); white-space: nowrap; }
.pill-btn:hover { color: var(--text); background: var(--bg-hover); }
.pill-btn.active { background: var(--accent-soft); border-color: var(--accent-border); color: var(--accent-bright); font-weight: 600; }
.seg-group { display: inline-flex; padding: 3px; border-radius: 10px; background: var(--bg-subtle); border: 1px solid var(--border); gap: 3px; flex-shrink: 0; }
.seg-btn { padding: 4px 11px; border-radius: 7px; font-size: 12px; font-weight: 600; color: var(--text-2); white-space: nowrap; }
.seg-btn.active { background: var(--bg-elev); color: var(--text); box-shadow: 0 2px 6px rgba(0,0,0,0.2); }

.input-ctrl, .select-ctrl { height: 34px; padding: 0 10px; border-radius: 9px; border: 1px solid var(--border); background: var(--bg-elev); color: var(--text); font-size: 12.5px; outline: none; max-width: 100%; }
.input-ctrl:focus, .select-ctrl:focus { border-color: var(--accent-border); }

.pager-bar {
  display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  margin-top: 16px; padding-top: 14px; border-top: 1px solid var(--border); font-size: 12.5px; color: var(--text-2);
}
.pager-btns { display: flex; align-items: center; gap: 6px; }

/* 任务画廊卡片 */
.jobs-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 14px; align-items: stretch; }
.job-card {
  border-radius: var(--radius-md); border: 1px solid var(--border); background: var(--bg-card);
  overflow: hidden; cursor: pointer; display: flex; flex-direction: column;
  transition: transform .2s ease, border-color .2s ease, box-shadow .2s ease;
}
.job-card:hover { transform: translateY(-3px); border-color: var(--border-strong); box-shadow: 0 14px 34px rgba(0,0,0,0.24); }
.job-thumb { position: relative; aspect-ratio: 1; background: var(--bg-subtle); overflow: hidden; flex-shrink: 0; }
.job-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; transition: transform .35s ease; }
.job-card:hover .job-thumb img { transform: scale(1.04); }
.job-body { padding: 11px 13px; display: flex; flex-direction: column; flex: 1; }
.job-prompt { margin: 6px 0 8px; font-size: 12.5px; line-height: 1.45; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; min-height: 2.9em; }
.job-foot { font-size: 11.5px; color: var(--text-3); display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-top: auto; }
.job-foot span, .job-foot b { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.job-foot span { flex-shrink: 0; }
.task-user { display:flex;align-items:center;gap:6px;flex-wrap:wrap; }
.task-user .member-source { flex-shrink:0; }

.status-pill { display: inline-flex; align-items: center; gap: 5px; padding: 2px 9px; border-radius: 999px; font-size: 11.5px; font-weight: 600; white-space: nowrap; flex-shrink: 0; }
.status-pill::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
.st-ok { background: var(--accent-soft); color: var(--accent-bright); }
.st-err { background: var(--danger-soft); color: var(--danger); }
.st-warn { background: var(--warn-soft); color: var(--warn); }
.st-run { background: var(--cyan-soft); color: var(--cyan); }
.st-mute { background: var(--bg-subtle); color: var(--text-3); }
.st-wait { background: var(--bg-subtle); color: var(--text-2); }
.probe-console{border:1px solid var(--border);border-radius:12px;background:var(--bg-subtle);padding:10px 12px;margin:0 0 12px}
.probe-console .probe-line{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.probe-console progress{width:min(280px,100%);height:8px;accent-color:var(--accent)}

/* 用户与用量 */
.keys-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 340px), 1fr)); gap: 14px; }
.section-head-row { display:flex;align-items:center;justify-content:space-between;gap:10px;margin:16px 0 10px; }
.section-head-row h3 { margin:0;font-size:15px; }
.user-groups-grid { display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin-bottom:16px; }
.group-card { position:relative;display:flex;flex-direction:column;gap:10px;padding:14px;border:1px solid var(--border);border-radius:var(--radius-md);background:var(--bg-card);transition:border-color var(--dur-pop) var(--ease-out-apple),transform var(--dur-pop) var(--ease-out-apple),box-shadow var(--dur-pop) var(--ease-out-apple); }
.group-card:hover { border-color:var(--border-strong);transform:translateY(-1px); }
.group-card.is-disabled { opacity:.72; }
.group-card.is-filtered { border-color:var(--accent-bright);box-shadow:0 0 0 3px var(--accent-soft); }
.group-card-filter { position:absolute;inset:0;z-index:0;width:100%;height:100%;border:0;border-radius:inherit;background:transparent; }
.group-card-filter:focus-visible { outline:2px solid var(--accent-bright);outline-offset:2px; }
.group-card-content { position:relative;z-index:1;display:flex;flex-direction:column;gap:10px;pointer-events:none; }
.group-card-top,.group-card-stats,.group-card-actions,.group-card-tools { display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap; }
.group-card-tools { justify-content:flex-end;flex-wrap:nowrap;pointer-events:auto; }
.group-card-stats { justify-content:flex-start;color:var(--text-2);font-size:12.5px; }
.group-card-stats b { color:var(--text); }
.group-link { pointer-events:auto;display:block;width:100%;padding:7px 9px;border:1px solid transparent;border-radius:8px;background:var(--bg-subtle);color:var(--text-3);font:11px/1.4 ui-monospace,Consolas,monospace;text-align:left;white-space:nowrap;overflow:hidden;text-overflow:ellipsis; }
.group-link:hover:not(:disabled) { color:var(--text-2);border-color:var(--border); }
.member-icon-btn { width:30px;height:30px;padding:0;border:1px solid var(--border);border-radius:8px;background:var(--bg-subtle);color:var(--text-2);display:grid;place-items:center; }
.member-icon-btn:hover { color:var(--text);border-color:var(--border-strong);background:var(--bg-hover); }
.switch-control { position:relative;flex:0 0 auto;width:38px;height:22px;padding:0;border-radius:999px;background:var(--border-strong); }
.switch-control span { position:absolute;left:3px;top:3px;width:16px;height:16px;border-radius:50%;background:#fff;box-shadow:0 1px 4px rgba(0,0,0,.22);transition:transform var(--dur-pop) var(--ease-out-apple); }
.switch-control.is-on { background:var(--accent); }
.switch-control.is-on span { transform:translateX(16px); }
.switch-control:focus-visible { outline:2px solid var(--accent-bright);outline-offset:2px; }
.member-table-wrap { margin-top:4px; }
.member-cell { display:flex;align-items:center;gap:9px;min-width:160px; }
.member-main { display:grid;gap:2px;min-width:0; }
.member-main b { overflow:hidden;text-overflow:ellipsis;white-space:nowrap; }
.member-source { width:max-content;padding:1px 6px;border-radius:999px;font-size:10.5px;font-weight:650; }
.member-source.is-wechat { color:var(--accent-bright);background:var(--accent-soft); }
.member-source.is-api { color:var(--cyan);background:var(--cyan-soft); }
.task-channel { display:inline-flex;align-items:center;width:max-content;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:650;white-space:nowrap; }
.task-channel.is-web { color:var(--accent-bright);background:var(--accent-soft); }
.task-channel.is-api { color:var(--cyan);background:var(--cyan-soft); }
.task-channel.is-sync { color:var(--purple);background:var(--purple-soft); }
.task-channel.is-unknown { color:var(--text-2);background:var(--bg-subtle); }
.member-edit-icon { width:15px;height:15px;display:block; }
.member-actions { display:flex;align-items:center;justify-content:flex-end;gap:6px;flex-wrap:nowrap; }
.member-avatar { width:30px;height:30px;border-radius:50%;display:grid;place-items:center;overflow:hidden;background:var(--accent-soft);color:var(--accent-bright);font-weight:700;flex-shrink:0; }
.member-avatar img { width:100%;height:100%;object-fit:cover; }
.unbound-tag { display:inline-flex;margin-left:6px;padding:1px 6px;border-radius:999px;background:var(--danger-soft);color:var(--danger);font-size:10.5px; }
button { transition: color var(--dur-pop) var(--ease-out-apple), background-color var(--dur-pop) var(--ease-out-apple), border-color var(--dur-pop) var(--ease-out-apple), opacity var(--dur-pop) var(--ease-out-apple), transform var(--dur-press) var(--ease-press); }
button:active:not(:disabled) { transform: scale(.97); }
#pool-table-body tr { content-visibility: auto; contain-intrinsic-size: 58px; }
.key-card {
  padding: 16px 18px; border-radius: var(--radius-md); border: 1px solid var(--border); background: var(--bg-card);
  display: flex; flex-direction: column; gap: 12px; min-width: 0; transition: border-color .18s ease, transform .18s ease;
}
.key-card:hover { border-color: var(--border-strong); transform: translateY(-2px); }
.key-card.highlight-new { border-color: var(--accent-bright); box-shadow: 0 0 0 1px var(--accent-border), 0 14px 36px rgba(16,185,129,0.16); }
.key-top { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.key-metrics-row { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; padding: 10px; border-radius: 10px; background: var(--bg-subtle); font-size: 12px; }
.group-tag { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px; white-space: nowrap; }
.grp-free { background: var(--accent-soft); color: var(--accent-bright); }
.grp-plus { background: var(--cyan-soft); color: var(--cyan); }
.grp-pro { background: var(--purple-soft); color: var(--purple); }
.key-actions { display: flex; gap: 6px; flex-wrap: wrap; }
.mini-btn { padding: 5px 10px; border-radius: 8px; border: 1px solid var(--border); background: var(--bg-subtle); color: var(--text-2); font-size: 12px; font-weight: 500; transition: color var(--dur-pop) var(--ease-out-apple), background-color var(--dur-pop) var(--ease-out-apple), border-color var(--dur-pop) var(--ease-out-apple), transform var(--dur-press) var(--ease-press); white-space: nowrap; }
.mini-btn:hover:not(:disabled) { background: var(--bg-hover); color: var(--text); border-color: var(--border-strong); }
.mini-btn:disabled { opacity: 0.4; cursor: not-allowed; }
.mini-btn.accent { background: var(--accent-soft); color: var(--accent-bright); border-color: var(--accent-border); }

/* 表格 */
.table-wrap { border-radius: var(--radius-md); border: 1px solid var(--border); background: var(--bg-card); overflow-x: auto; }
table { width: 100%; border-collapse: collapse; }
th, td { padding: 11px 14px; text-align: left; border-bottom: 1px solid var(--border); font-size: 13px; }
th { font-size: 12px; color: var(--text-3); font-weight: 600; background: var(--bg-subtle); white-space: nowrap; }
tr:last-child td { border-bottom: 0; }
tbody tr { transition: background .15s; }
tbody tr:hover { background: var(--bg-subtle); }
tbody tr.probing-row td {
  background: linear-gradient(90deg, transparent, rgba(56, 189, 248, 0.16), transparent);
  background-size: 200% 100%; animation: probeScan 1s linear infinite;
}
@keyframes probeScan { 0% { background-position: 200% 0; } 100% { background-position: -200% 0; } }

/* 抽屉与命令面板 */
.drawer-backdrop { position: fixed; inset: 0; z-index: 80; background: rgba(5, 7, 10, 0.65); backdrop-filter: blur(8px); opacity: 0; pointer-events: none; transition: opacity .22s ease; }
.drawer-backdrop.open { opacity: 1; pointer-events: auto; }
.drawer {
  position: fixed; top: 12px; right: 12px; bottom: 12px; width: min(460px, calc(100vw - 24px)); z-index: 90;
  border-radius: var(--radius-lg); background: var(--bg-elev); border: 1px solid var(--border-strong);
  box-shadow: var(--shadow); display: flex; flex-direction: column; transform: translateX(108%); transition: transform .28s cubic-bezier(.22, 1, .36, 1);
}
.drawer.open { transform: translateX(0); }
.drawer-head { display: flex; align-items: center; justify-content: space-between; padding: 16px 18px; border-bottom: 1px solid var(--border); }
.drawer-body { padding: 16px 18px; overflow-y: auto; flex: 1; display: grid; gap: 14px; align-content: start; }
.drawer-foot { padding: 14px 18px; border-top: 1px solid var(--border); display: flex; justify-content: flex-end; gap: 8px; }
.field-grp { display: grid; gap: 6px; }
.field-grp label { font-size: 12px; color: var(--text-2); font-weight: 600; }

.cmd-modal { position: fixed; inset: 0; z-index: 95; background: rgba(5, 7, 10, 0.72); backdrop-filter: blur(10px); display: none; align-items: flex-start; justify-content: center; padding-top: 14vh; }
.cmd-modal.open { display: flex; }
.cmd-box { width: min(560px, calc(100vw - 28px)); border-radius: var(--radius-lg); background: var(--bg-elev); border: 1px solid var(--border-strong); box-shadow: var(--shadow); overflow: hidden; animation: slideIn .18s ease; }
.cmd-input { width: 100%; padding: 14px 18px; border: 0; border-bottom: 1px solid var(--border); background: transparent; outline: none; font-size: 14.5px; }
.cmd-list { max-height: 300px; overflow-y: auto; padding: 8px; display: grid; gap: 4px; }
.cmd-item { display: flex; align-items: center; justify-content: space-between; padding: 9px 12px; border-radius: 10px; text-align: left; font-size: 13px; }
.cmd-item:hover { background: var(--bg-hover); }

.toast { position: fixed; bottom: 24px; left: 50%; transform: translateX(-50%) translateY(16px); padding: 9px 18px; border-radius: 999px; background: var(--text); color: var(--bg); font-size: 13px; font-weight: 600; opacity: 0; pointer-events: none; transition: opacity var(--dur-pop) var(--ease-out-apple), transform var(--dur-pop) var(--ease-out-apple); z-index: 120; white-space: nowrap; }
.toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }

@media (max-width: 1024px) {
  .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .charts-row-1, .charts-row-2 { grid-template-columns: 1fr; }
  .cmd-trigger { display: none; }
  .mobile-mini-pill { display: inline-flex; }
}

/* 手机端深度适配（<= 640px：顶部仅 2 层、6 宫格全可见导航、表格卡片化、零隐藏按钮、零折行） */
@media (max-width: 640px) {
  .topbar-inner { height: 50px; gap: 6px; }
  .env-badge, .btn-label-hide-sm, #disk-wrap { display: none; }
  .telemetry-group { gap: 4px; }
  .sys-pill { padding: 4px 7px; font-size: 11px; }
  .sys-popover {
    position: fixed; top: 57px; left: 8px; right: 8px; width: auto;
    max-height: calc(100vh - 72px); overflow-y: auto;
  }
  .mobile-only-lbl { display: inline !important; }
  .subnav {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    padding: 8px 0;
  }
  .nav-tab {
    padding: 6px 10px;
    font-size: 12px;
    gap: 5px;
    border: 1px solid var(--border);
    background: var(--bg-subtle);
  }
  .nav-tab.active { background: var(--accent-soft); border-color: var(--accent-border); color: var(--accent-bright); }
  .nav-tab .badge-count { padding: 0 5px; font-size: 10px; }

  .main { padding: 14px 0 72px; }
  .kpi-grid { gap: 10px; }
  .kpi-card { padding: 13px 14px; }
  .kpi-val { font-size: 22px; }
  .spark { display: none; }
  .glass-card { padding: 14px; }
  .donut-layout { grid-template-columns: 1fr; }
  .key-metrics-row { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .jobs-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }

  table.mobile-cards, table.mobile-cards tbody, table.mobile-cards tr, table.mobile-cards td { display: block; width: 100%; }
  table.mobile-cards thead { display: none; }
  table.mobile-cards tr { padding: 12px 14px; border-bottom: 1px solid var(--border); display: grid; gap: 6px; }
  table.mobile-cards td { padding: 0; border: 0; display: flex; align-items: center; justify-content: space-between; gap: 10px; font-size: 12.5px; }
  table.mobile-cards td::before { content: attr(data-label); color: var(--text-3); font-size: 12px; flex-shrink: 0; }
  table.mobile-cards td[data-label=""]::before { display: none; }
  .pool-metrics { grid-template-columns: 1fr; }
  .act-row { gap: 4px; }
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { scroll-behavior: auto !important; animation-duration: .01ms !important; animation-iteration-count: 1 !important; transition-duration: .01ms !important; }
}

/* ============ 管理台生产补充 ============ */
.kpi-grid.five { grid-template-columns: repeat(5, minmax(0, 1fr)); }
.kpi-card.clickable { cursor: pointer; }
.legend-inline { display: flex; gap: 10px; font-size: 11.5px; color: var(--text-2); }
.panel-head-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin: 0 0 14px; }
.panel-head-row h2 { margin: 0; font-size: 17px; }
.head-tools { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.empty-hint { color: var(--text-3); font-size: 13px; padding: 14px 2px; }
.bulk-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin: 10px 0; color: var(--text-2); font-size: 12.5px; }
.bulk-bar .mini-btn { min-height: 32px; }
.form-grid { display: grid; gap: 12px; }
.form-row { display: grid; gap: 6px; }
.form-row > span { font-size: 12.5px; font-weight: 700; color: var(--text-2); }
.form-row .input-ctrl, .form-row .select-ctrl { width: 100%; }
.phone-code-search { width:100%;margin-bottom:12px; }
.phone-code-list { display:grid;gap:8px; }
.phone-code-item { display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;align-items:center;padding:12px;border:1px solid var(--border);border-radius:11px;background:var(--bg-subtle); }
.phone-code-main { display:grid;gap:5px;min-width:0; }
.phone-code-main strong { font:750 24px/1 var(--mono);letter-spacing:.14em;color:var(--text); }
.phone-code-meta { display:flex;align-items:center;gap:10px;flex-wrap:wrap;color:var(--text-2);font-size:12px; }
.phone-code-empty { padding:24px 8px;text-align:center;color:var(--text-3); }
@media (max-width: 640px) {
  .phone-code-item { grid-template-columns:1fr; }
  .phone-code-item .mini-btn { width:100%; }
}
.import-form { display: grid; gap: 12px; }
.import-form .import-textarea { width: 100%; height: auto; min-height: 280px; padding: 12px; resize: vertical; font: 12px/1.55 var(--mono); white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-all; }
.import-form .primary-btn { justify-self: end; }
.checkrow { display: flex; gap: 14px; flex-wrap: wrap; }
.checkline { display: flex; align-items: center; gap: 6px; font-size: 13px; color: var(--text-2); }
.checklist { display: grid; gap: 7px; max-height: 220px; overflow: auto; padding: 4px 2px; }
.drawer-block { display: grid; gap: 8px; }
.drawer-label { font-size: 12.5px; font-weight: 700; color: var(--text-2); }
.drawer-pre { padding: 12px; border-radius: 10px; border: 1px solid var(--border); background: var(--bg-subtle); font-size: 13px; line-height: 1.65; white-space: pre-wrap; overflow-wrap: anywhere; }
.drawer-pre.err { color: var(--danger); background: var(--danger-soft); border-color: var(--danger-border); }
.drawer-code { margin: 0; max-height: 220px; overflow: auto; padding: 12px; border-radius: 10px; border: 1px solid var(--border); background: var(--bg-subtle); font: 11.5px/1.55 var(--mono); white-space: pre-wrap; }
.drawer-imgs { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.drawer-img { display: block; aspect-ratio: 1; border-radius: 9px; overflow: hidden; border: 1px solid var(--border); background: var(--bg-subtle); }
.drawer-img img { width: 100%; height: 100%; object-fit: cover; display: block; }
.drawer-img.expired { display: grid; place-items: center; font-size: 12px; color: var(--text-3); }
.kv { display: flex; justify-content: space-between; gap: 10px; font-size: 13px; }
.kv span { color: var(--text-3); }
.status-row { display: flex; gap: 8px; flex-wrap: wrap; }
.taskthumb { width: 46px; height: 46px; padding: 0; border-radius: 8px; overflow: hidden; background: var(--bg-subtle); display: block; border: 0; }
.taskthumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.taskthumb.expired { display: grid; place-items: center; font-size: 10px; color: var(--text-3); }
.prompt-cell { max-width: 360px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mono { font-family: var(--mono); font-size: 11.5px; }
.job-card { display: flex; flex-direction: column; border: 1px solid var(--border); border-radius: var(--radius-md); overflow: hidden; background: var(--bg-card); }
.job-media { position: relative; width: 100%; aspect-ratio: 1; background: var(--bg-subtle); overflow: hidden; flex-shrink: 0; }
.job-media img { width: 100%; height: 100%; object-fit: cover; display: block; }
.job-body { padding: 11px 13px; display: flex; flex-direction: column; flex: 1; gap: 6px; min-width: 0; }
.job-prompt { margin: 0; font-size: 12.5px; line-height: 1.45; overflow-wrap: anywhere; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; min-height: 2.9em; }
.job-meta { display: flex; gap: 10px; flex-wrap: wrap; color: var(--text-3); font-size: 12px; }
.job-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
tr.row-probing { background: var(--accent-soft); animation: probePulse 1.2s ease-in-out infinite; }
@keyframes probePulse { 0%,100% { background: var(--accent-soft); } 50% { background: var(--bg-hover); } }
@media (max-width: 1100px) {
  .kpi-grid.five { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .user-groups-grid { grid-template-columns: repeat(2,minmax(0,1fr)); }
}
@media (max-width: 900px) {
  .kpi-grid.five { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .kpi-grid.five .kpi-card:last-child { grid-column: 1 / -1; }

}
@media (max-width: 640px) {
  .kpi-grid.five { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  .kpi-grid.five .kpi-card:last-child { grid-column: 1 / -1; }
  .drawer-imgs { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .user-groups-grid { grid-template-columns: 1fr; }
  .import-form .primary-btn { width: 100%; justify-self: stretch; }

}

.key-limits { font-size: 12px; color: var(--text-3); }

.meter-name { display: flex; align-items: baseline; gap: 6px; min-width: 96px; }

.key-metrics { display: flex; gap: 14px; flex-wrap: wrap; font-size: 12.5px; color: var(--text-2); }
.key-metrics b { color: var(--text); font-size: 14px; }
.key-tags { display: flex; gap: 6px; flex-wrap: wrap; }

.mobile-only-lbl { display: none; }
@media (max-width: 640px) { .mobile-only-lbl { display: inline !important; } }

</style>
</head>
<body>
<div class="ambient-bg" aria-hidden="true"></div>

<header class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <div class="brand-mark" aria-hidden="true"><svg class="brand-svg" viewBox="0 0 64 64" fill="none"><defs><clipPath id="adm-brand-bowl"><path d="M10 31 A22 22 0 0 0 54 31 Z"/></clipPath><linearGradient id="adm-brand-g1" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#34d399"/><stop offset="100%" stop-color="#059669"/></linearGradient><linearGradient id="adm-brand-g2" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#6ee7b7"/><stop offset="100%" stop-color="#10b981"/></linearGradient></defs><path d="M10 31 A22 22 0 0 0 54 31 Z" fill="var(--logo-bowl-base)"/><g clip-path="url(#adm-brand-bowl)"><g class="brand-wave-level"><g class="brand-wave-back" opacity="0.52"><path d="M-4 36 Q3 31 10 36 T24 36 T38 36 T52 36 T66 36 T80 36 L80 58 L-4 58 Z" fill="url(#adm-brand-g2)"/></g><g class="brand-wave-front"><path d="M-4 38.5 Q3 33.5 10 38.5 T24 38.5 T38 38.5 T52 38.5 T66 38.5 T80 38.5 L80 58 L-4 58 Z" fill="url(#adm-brand-g1)"/><path d="M-4 38.5 Q3 33.5 10 38.5 T24 38.5 T38 38.5 T52 38.5 T66 38.5 T80 38.5" stroke="var(--logo-wave-crest)" stroke-width="1.6" fill="none"/></g></g></g><path d="M10 31 A22 22 0 0 0 54 31" stroke="var(--logo-bowl-rim)" stroke-width="1.4" fill="none"/><path class="brand-leaf" d="M35 26 C36.5 14 45.5 9.5 54.5 11 C52 20.5 45.5 26 35 26 Z" fill="var(--logo-leaf)"/><circle class="brand-dew" cx="20.5" cy="21" r="3.4" fill="var(--logo-dew)"/></svg></div>
      <span>半瓢 · 中控台</span>
      <span class="env-badge">__VERSION__</span>
    </div>
    <button class="cmd-trigger" id="open-cmd" type="button">
      <span>⌕ 搜密钥、任务或跳转…</span>
      <span class="kbd">Ctrl K</span>
    </button>
    <div class="spacer"></div>
    <div class="telemetry-group">
      <div class="tele-wrap" id="conc-wrap">
        <button class="sys-pill" id="conc-pill" type="button" aria-expanded="false">
          <span class="dot-live"></span><span class="btn-label-hide-sm">并发</span><strong class="num" style="color:var(--cyan)">__CONC__</strong>
        </button>
        <div class="sys-popover" id="conc-popover">__CONC_POPOVER__</div>
      </div>
      <div class="tele-wrap" id="disk-wrap">
        <button class="sys-pill" id="disk-pill" type="button" aria-expanded="false">
          <span class="btn-label-hide-sm">磁盘剩</span><strong class="num" style="color:var(--accent-bright)">__DISK_FREE__</strong>
        </button>
        <div class="sys-popover" id="disk-popover">__DISK_POPOVER__</div>
      </div>
    </div>
    <button class="icon-btn" id="theme-toggle" title="切换深色/浅色">◐</button>
    <button class="icon-btn" id="refresh-btn" title="刷新">⟳</button>
  </div>
</header>

<div class="subnav-wrap">
  <nav class="subnav" id="main-tabs">
    <button class="nav-tab active" data-tab="board" type="button">运营看板</button>
    <button class="nav-tab" data-tab="tasks" type="button">任务监控 <span class="badge-count" id="badge-tasks"></span></button>
    <button class="nav-tab" data-tab="usage" type="button">用户与密钥 <span class="badge-count" id="badge-keys"></span></button>
    <button class="nav-tab" data-tab="pool" type="button">号池管理 <span class="badge-count warn" id="badge-pool"></span></button>
    <button class="nav-tab" data-tab="feedback" type="button">用户反馈 <span class="badge-count err" id="badge-feedback"></span></button>
  </nav>
</div>

<main class="main">
  <div class="action-banner" id="action-banner" __BANNER_HIDDEN__>
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
      <span class="status-pill st-ok">__MSG_KIND_LABEL__</span>
      <span>__MSG__</span>
    </div>
    <button class="mini-btn" type="button" id="banner-close">关闭</button>
  </div>

  <!-- 1. 运营看板 -->
  <section class="panel active" id="panel-board">
    <div class="kpi-grid five">
      <div class="kpi-card">
        <div class="kpi-top"><span>今日任务</span></div>
        <div class="kpi-val num"><span>__TODAY_TASKS__</span><small> 笔</small></div>
        <div class="kpi-sub"><span class="nowrap">运行 __RUNNING__ · 完成 __TODAY_SUCC__</span></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-top"><span>今日出图</span></div>
        <div class="kpi-val num"><span>__TODAY_IMGS__</span><small> 张</small></div>
        <div class="kpi-sub"><span class="nowrap">成功 __TODAY_SUCC__ · 失败 __TODAY_FAIL__</span></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-top"><span>今日成功率</span></div>
        <div class="kpi-val num"><span>__TODAY_RATE__</span><small>%</small></div>
        <div class="kpi-sub"><span class="nowrap">成功 __TODAY_SUCC__ · 失败 __TODAY_FAIL__</span></div>
      </div>
      <div class="kpi-card clickable" data-goto="pool">
        <div class="kpi-top"><span>号池可用</span><span class="kpi-delta warn">__POOL_COOL__ 冷却</span></div>
        <div class="kpi-val num"><span>__POOL_AVAIL__</span><small> / __POOL_TOTAL__</small></div>
        <div class="kpi-sub"><span class="nowrap">管理号池 →</span></div>
      </div>
      <div class="kpi-card">
        <div class="kpi-top"><span>平均耗时</span></div>
        <div class="kpi-val num"><span>__AVG_SEC__</span><small> 秒</small></div>
        <div class="kpi-sub"><span class="nowrap">P95 · __P95_SEC__ 秒</span></div>
      </div>
    </div>

    <div class="charts-row-1">
      <div class="glass-card">
        <div class="card-head">
          <h2 class="card-title">近 7 天出图 × 成功率</h2>
          <div class="legend-inline">
            <span><i class="legend-dot" style="background:var(--accent)"></i>成功</span>
            <span><i class="legend-dot" style="background:var(--danger)"></i>失败</span>
            <span><i class="legend-dot" style="background:var(--cyan)"></i>成功率</span>
          </div>
        </div>
        <div class="trend-wrap">
          <svg class="trend-svg" id="trend-svg" viewBox="0 0 680 210"></svg>
          <div class="chart-tooltip" id="trend-tip"></div>
        </div>
      </div>

      <div class="glass-card">
        <div class="card-head"><h2 class="card-title">号池状态分布</h2></div>
        <div class="donut-layout">
          <div class="donut-box">
            <svg viewBox="0 0 140 140" width="146" height="146" id="donut-svg"></svg>
            <div class="donut-center"><b class="num" id="donut-big">__POOL_AVAIL__</b><span id="donut-lbl">可用</span></div>
          </div>
          <div class="legend-list" id="donut-legend"></div>
        </div>
        <div class="pool-metrics">
          <div class="pool-metric"><span>池内预估剩余次数</span><b class="num">__POOL_REMAINING__</b></div>
          <div class="pool-metric"><span>最近批量体检</span><b>__LAST_BATCH_PROBE__</b></div>
        </div>
      </div>
    </div>

    <div class="charts-row-2">
      <div class="glass-card">
        <div class="card-head"><h2 class="card-title">耗时分布</h2></div>
        <div class="dist-list">__DURATION_ROWS__</div>
      </div>

      <div class="glass-card">
        <div class="card-head"><h2 class="card-title">失败归因</h2></div>
        <div class="reason-stack">__REASON_STACK__</div>
        <div class="reason-list">__REASON_ROWS__</div>
      </div>

      <div class="glass-card">
        <div class="card-head"><h2 class="card-title">今日消耗榜</h2></div>
        <div class="rank-list">__RANK_ROWS__</div>
      </div>
    </div>

    <div class="quick-pulse-strip">
      <div class="pulse-left">
        <span class="status-pill st-run">运行中 __RUNNING__</span>
        <span>最近完成：__LATEST_DONE__</span>
      </div>
      <button class="mini-btn accent" type="button" data-goto="tasks">查看全部任务 →</button>
    </div>
  </section>

  <!-- 2. 任务监控 -->
  <section class="panel" id=panel-tasks>
    <div class="glass-card">
      <div class="card-head">
        <h2 class="card-title">任务监控</h2>
        <div class="head-tools">
          <select class="select-ctrl" id="page-size-select" aria-label="每页显示">
            <option value="12" selected>12 条 / 页</option>
            <option value="20">20 条 / 页</option>
          </select>
          <div class="seg-group" id="task-view-switch">
            <button class="seg-btn" type="button" data-tview="gallery">画廊</button>
            <button class="seg-btn active" type="button" data-tview="table">列表</button>
          </div>
        </div>
      </div>

      <div class="filter-bar">
        <button class="pill-btn active" type="button" data-tf="all">全部</button>
        <button class="pill-btn" type="button" data-tf="done">完成</button>
        <button class="pill-btn" type="button" data-tf="running">出图中</button>
        <button class="pill-btn" type="button" data-tf="failed">失败</button>
        <select class="select-ctrl" id="task-key-filter"><option value="">全部会员</option>__TASK_KEY_OPTIONS__</select>
        <input class="input-ctrl" id="task-kw" placeholder="搜索提示词…">
      </div>

      <div class="jobs-grid" id="jobs-grid" hidden></div>
      <div class="table-wrap" id="tasks-table-wrap">
        <table class="mobile-cards">
          <thead><tr><th>图</th><th>时间</th><th>用户</th><th>提示词</th><th>张数</th><th>状态</th><th>耗时</th><th>渠道</th><th>操作</th></tr></thead>
          <tbody id="task-table-body"></tbody>
        </table>
      </div>

      <div class="pager-bar">
        <span id="pager-info" class="num">—</span>
        <div class="pager-btns">
          <button class="mini-btn" id="prev-page-btn" type="button">上一页</button>
          <button class="mini-btn" id="next-page-btn" type="button">下一页</button>
        </div>
      </div>
    </div>
  </section>

  <!-- 3. 用户用量 -->
  <section class="panel" id=panel-usage>
    <div class="panel-head-row">
      <h2>用户与用量</h2>
      <div class="head-tools">
        <div class="seg-group" id="user-sub-switch">
          <button class="seg-btn active" type="button" data-usub="keys">会员密钥</button>
          <button class="seg-btn" type="button" data-usub="usage">用量报表</button>
        </div>
      </div>
    </div>

    <div id="user-keys-pane">
      <div class="filter-bar">
        <input class="input-ctrl" placeholder="搜索会员名称…" id="key-search">
      </div>
      <div class="section-head-row"><h3>用户组与邀请</h3><div class="head-tools"><button class="mini-btn" id="phone-codes-open" type="button">验证码</button><button class="mini-btn accent" id="new-group-btn" type="button">＋ 新建用户组</button></div></div>
      <div class="user-groups-grid" id="user-groups-grid">__USER_GROUPS_HTML__</div>
      <div class="table-wrap member-table-wrap">
        <table class="mobile-cards"><thead><tr><th>成员</th><th>注册时间</th><th title="历史总生图数量">总计</th><th>备注</th><th>用户组</th><th>密钥</th><th>今日</th><th>每日上限</th><th>并发</th><th>操作</th></tr></thead>
        <tbody id="members-table-body">__MEMBERS_HTML__</tbody></table>
      </div>
      <div class="keys-grid" id="keys-grid" hidden>__KEYS_HTML__</div>
    </div>

    <div id="user-usage-pane" class="glass-card" hidden>
      <div class="card-head">
        <h2 class="card-title">会员 × 日期用量</h2>
        <select class="select-ctrl" id="usage-days"><option value="7">近 7 天</option><option value="30" selected>近 30 天</option></select>
      </div>
      <div class="table-wrap">
        <table class="mobile-cards">
          <thead><tr><th>日期</th><th>密钥</th><th>成功</th><th>失败</th><th>出图</th><th>失败率</th><th>均耗</th></tr></thead>
          <tbody id="usage-table-body"></tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- 4. 号池管理 -->
  <section class="panel" id="panel-pool">
    <div class="glass-card">
      <div class="card-head">
        <h2 class="card-title" id="pool-matrix-title">号池矩阵（__POOL_TOTAL__）</h2>
        <div class="head-tools">
          <button class="primary-btn" id="probe-bad-btn" type="button">检测异常账号</button>
          <button class="ghost-btn" id="import-btn" type="button">批量导号</button>
        </div>
      </div>
      <div class="probe-console" id="probe-console">
        <div class="probe-line">
          <b id="probe-state-label">尚未扫描</b>
          <progress id="probe-progress" max="1" value="0"></progress>
          <span class="num" id="probe-progress-text">0 / 0</span>
          <button class="mini-btn" id="probe-stop-btn" type="button">停止</button>
        </div>
        <div class="probe-line" style="margin-top:7px">
          <button class="mini-btn" data-probe-mode="all" type="button">全部体检</button>
          <button class="mini-btn" data-probe-mode="stale_failed" type="button">检测异常账号</button>
          <button class="mini-btn" data-probe-mode="suspect_dead" type="button">重测失效账号</button>
          <a class="mini-btn" href="/bampiao-manage/pool_export?state=suspect_dead">导出失效邮箱</a>
        </div>
      </div>
      <div class="filter-bar" id="pool-filters">
        <button class="pill-btn active" type="button" data-pf="all">全部 __POOL_TOTAL__</button>
        <button class="pill-btn" type="button" data-pf="healthy">正常 __POOL_AVAIL__</button>
        <button class="pill-btn" type="button" data-pf="cooling">冷却中 __POOL_COOL__</button>
        <button class="pill-btn" type="button" data-pf="recovering">自动重登中 __POOL_RECOVERING__</button>
        <button class="pill-btn" type="button" data-pf="suspect_dead">登录失效 __POOL_SUSPECT__</button>
        <button class="pill-btn" type="button" data-pf="stale">未检测 __POOL_STALE__</button>
        <button class="pill-btn" type="button" data-pf="disabled">人工停用 __POOL_DISABLED__</button>
      </div>
      <div class="filter-bar" id="pool-view-filters">
        <select class="select-ctrl" id="pool-2fa-filter"><option value="all">全部 2FA</option><option value="yes">有 2FA</option><option value="no">无 2FA</option></select>
        <select class="select-ctrl" id="pool-sort"><option value="health">可用优先</option><option value="quota">剩余额度</option><option value="probed">最近探测</option></select>
        <input class="input-ctrl" id="pool-kw" placeholder="搜索邮箱 / 账号 ID…">
      </div>
      <div class="bulk-bar">
        <span id="pool-selected">已选 0 个</span>
        <button class="mini-btn" type="button" id="pool-select-filtered-btn">全选当前筛选 (<span id="pool-filtered-count">__POOL_TOTAL__</span>)</button>
        <button class="mini-btn" type="button" id="pool-clear-selection-btn" hidden>取消全选</button>
        <button class="mini-btn accent" type="button" id="pool-probe-selected-btn">检测选中</button>
        <button class="mini-btn" type="button" id="pool-relogin-btn">自动重登(需2FA)</button>
        <button class="mini-btn" type="button" id="pool-enable-btn">启用选中</button>
        <button class="mini-btn" type="button" id="pool-disable-btn">停用选中</button>
        <button class="mini-btn danger" type="button" id="pool-delete-btn">归档删除</button>
      </div>
      <div class="table-wrap">
        <table class="mobile-cards">
          <thead><tr><th><label class="select-page"><input type="checkbox" id="pool-page-all"> 全选本页</label></th><th>账号</th><th>分组</th><th>状态</th><th>额度</th><th>可用率</th><th>上次探测</th><th>最近使用</th><th>计划</th><th>操作</th></tr></thead>
          <tbody id="pool-table-body">__POOL_HTML__</tbody>
        </table>
      </div>
      <div class="pager-bar">
        <span id="pool-pager-info" class="num">—</span>
        <div class="pager-btns">
          <button class="mini-btn" id="pool-prev-btn" type="button">上一页</button>
          <button class="mini-btn" id="pool-next-btn" type="button">下一页</button>
        </div>
      </div>
    </div>
  </section>

  <!-- 5. 用户反馈 -->
  <section class="panel" id="panel-feedback">
    <div class="glass-card">
      <div class="card-head"><h2 class="card-title">用户反馈</h2></div>
      <div class="filter-bar">
        <select class="select-ctrl" id="feedback-status-filter">
          <option value="">全部状态</option>
          <option value="new">新反馈</option>
          <option value="seen">已查看</option>
          <option value="fixed">已修复</option>
          <option value="ignored">已忽略</option>
        </select>
      </div>
      <div class="table-wrap">
        <table class="mobile-cards">
          <thead><tr><th>时间</th><th>密钥</th><th>留言</th><th>图</th><th>状态</th><th>操作</th></tr></thead>
          <tbody id="feedback-table-body">__FEEDBACK_HTML__</tbody>
        </table>
      </div>
    </div>
  </section>

</main>

<div class="drawer-backdrop" id="drawer-bg"></div>
<aside class="drawer" id="drawer" aria-hidden="true">
  <div class="drawer-head"><strong id="drawer-title">详情</strong><button class="icon-btn" id="drawer-close" type="button">×</button></div>
  <div class="drawer-body" id="drawer-body"></div>
  <div class="drawer-foot" id="drawer-foot"></div>
</aside>

<div class="cmd-modal" id="cmd-modal">
  <div class="cmd-box">
    <input class="cmd-input" id="cmd-input" placeholder="搜页面、会员名或操作…">
    <div class="cmd-list" id="cmd-list"></div>
  </div>
</div>

<div class="toast" id="toast"></div>
<input type=hidden name=_csrf value='__CSRF__'>
<script>
window.__BOOT__ = __BOOT_JSON__;
/* ============================================================
   半瓢 · 云端中控台 前端脚本
   设计基准：design/bampiao-manage-prototype.html
   后端：现有 /bampiao-manage/* 路由与 CSRF 契约不变
   ============================================================ */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const BOOT = window.__BOOT__ || {};
const CSRF = BOOT.csrf || ($('input[name="_csrf"]') || {}).value || '';
const REDUCED_MOTION = window.matchMedia('(prefers-reduced-motion: reduce)');
const state = {
  tab: 'board',
  taskPage: 1,
  taskLimit: 12,
  taskStatus: 'all',
  taskKey: '',
  taskKw: '',
  taskView: 'table',
  usageDays: 30,
  userSub: 'keys',
  memberGroup: '',
  poolFilter: 'all',
  pool2fa: 'all',
  poolSort: 'health',
  poolPage: 1,
  poolPageSize: 20,
  poolSelected: new Set(),
  feedbackStatus: '',
};

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function toast(msg) {
  const t = $('#toast');
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(window.__toastT);
  window.__toastT = setTimeout(() => t.classList.remove('show'), 2400);
}
function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(Number(ts) * 1000);
  const p = n => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function fmtDur(sec) {
  if (sec == null || sec === '') return '—';
  const n = Number(sec);
  if (!isFinite(n)) return '—';
  if (n < 60) return `${Math.round(n)} 秒`;
  return `${Math.floor(n / 60)} 分 ${String(Math.round(n % 60)).padStart(2, '0')} 秒`;
}
async function postForm(path, data) {
  const body = new URLSearchParams();
  body.set('_csrf', CSRF);
  Object.entries(data || {}).forEach(([k, v]) => {
    if (Array.isArray(v)) v.forEach(item => body.append(k, item));
    else body.append(k, v == null ? '' : String(v));
  });
  const resp = await fetch('/bampiao-manage/' + path, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
      'Accept': 'application/json',
      'X-CSRF-Token': CSRF,
    },
    body: body.toString(),
  });
  const text = await resp.text();
  let json = null;
  try { json = JSON.parse(text); } catch (e) {}
  return { ok: resp.ok, status: resp.status, text, json };
}
function nativePost(path, data) {
  const form = document.createElement('form');
  form.method = 'post';
  form.action = '/bampiao-manage/' + path;
  form.style.display = 'none';
  const add = (k, v) => {
    const i = document.createElement('input');
    i.type = 'hidden'; i.name = k; i.value = v == null ? '' : String(v);
    form.appendChild(i);
  };
  add('_csrf', CSRF);
  Object.entries({ tab: state.tab, ...(data || {}) }).forEach(([k, v]) => {
    if (Array.isArray(v)) v.forEach(item => add(k, item));
    else add(k, v);
  });
  document.body.appendChild(form);
  form.submit();
}

let PHONE_CODE_REFRESH_TIMER = null;
let PHONE_CODES_CACHE = [];
function phoneCodeRemaining(seconds) {
  const value = Math.max(0, Number(seconds) || 0);
  return value ? `${Math.floor(value / 60)}:${String(value % 60).padStart(2, '0')}` : '已失效';
}
function phoneCodeListHtml(items) {
  if (!items.length) return '<div class="phone-code-empty">当前没有待领取验证码</div>';
  return items.map((item, index) => `<article class="phone-code-item" data-phone-code-row data-search="${esc(`${item.phone || ''} ${item.code || ''}`.toLowerCase())}"><div class="phone-code-main"><strong>${esc(item.code || '')}</strong><div class="phone-code-meta"><span>${esc(item.phone || '')}</span><span>剩余 ${esc(phoneCodeRemaining(item.seconds_left))}</span></div></div><button class="mini-btn accent" type="button" data-phone-copy-index="${index}">复制</button></article>`).join('') + '<div class="phone-code-empty" id="phone-code-empty" hidden>没有匹配的验证码</div>';
}
function applyPhoneCodeSearch() {
  const query = String($('#phone-code-search')?.value || '').trim().toLowerCase();
  let visible = 0;
  $$('#phone-code-list [data-phone-code-row]').forEach(row => {
    const show = !query || String(row.dataset.search || '').includes(query);
    row.hidden = !show;
    if (show) visible += 1;
  });
  const empty = $('#phone-code-empty');
  if (empty) empty.hidden = visible > 0;
}
async function loadPhoneCodesDrawer(initial = false) {
  const response = await fetch('/bampiao-manage/phone_codes', { cache: 'no-store' });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok || !payload.ok) throw new Error(payload.msg || '验证码读取失败');
  PHONE_CODES_CACHE = Array.isArray(payload.items) ? payload.items : [];
  const html = `<input class="input-ctrl phone-code-search" id="phone-code-search" type="search" placeholder="搜索手机号或验证码" autocomplete="off"><div class="phone-code-list" id="phone-code-list">${phoneCodeListHtml(PHONE_CODES_CACHE)}</div>`;
  if (initial) {
    openDrawer('待领取验证码', html, [{ label: '刷新', action: () => loadPhoneCodesDrawer(false).catch(error => toast(error.message)) }]);
    $('#phone-code-search').addEventListener('input', applyPhoneCodeSearch);
  } else {
    const query = String($('#phone-code-search')?.value || '');
    $('#phone-code-list').innerHTML = phoneCodeListHtml(PHONE_CODES_CACHE);
    if ($('#phone-code-search')) $('#phone-code-search').value = query;
    applyPhoneCodeSearch();
  }
}
async function openPhoneCodesDrawer() {
  clearInterval(PHONE_CODE_REFRESH_TIMER); PHONE_CODE_REFRESH_TIMER = null;
  try { await loadPhoneCodesDrawer(true); }
  catch (error) {
    openDrawer('待领取验证码', `<div class="phone-code-empty">${esc(error.message || '验证码读取失败')}</div>`, [{ label: '刷新', action: () => openPhoneCodesDrawer() }]);
  }
  PHONE_CODE_REFRESH_TIMER = setInterval(() => {
    if (!$('#drawer').classList.contains('open')) {
      clearInterval(PHONE_CODE_REFRESH_TIMER); PHONE_CODE_REFRESH_TIMER = null;
      return;
    }
    loadPhoneCodesDrawer(false).catch(() => {});
  }, 15000);
}
$('#phone-codes-open').addEventListener('click', openPhoneCodesDrawer);
$('#drawer-body').addEventListener('click', async event => {
  const button = event.target.closest('[data-phone-copy-index]');
  if (!button) return;
  const item = PHONE_CODES_CACHE[Number(button.dataset.phoneCopyIndex)];
  if (!item?.code) return;
  await navigator.clipboard.writeText(item.code).catch(() => {});
  toast('验证码已复制');
});

/* ---------------- 导航 / 主题 ---------------- */
function switchTab(name, push = true) {
  name = normalizeTab(name);
  state.tab = name;
  $$('.nav-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  $$('.panel').forEach(p => p.classList.toggle('active', p.id === 'panel-' + name));
  if (push) {
    const url = new URL(location.href);
    url.searchParams.set('tab', name);
    url.hash = name;
    history.replaceState(null, '', url.pathname + url.search + url.hash);
  }
  if (name === 'tasks') loadTasks(1);
  if (name === 'usage' && state.userSub === 'usage') loadUsage();
  if (name === 'usage' && state.userSub === 'keys') refreshMemberRoster();
  window.scrollTo({ top: 0, behavior: REDUCED_MOTION.matches ? 'auto' : 'smooth' });
}
function normalizeTab(name) {
  if (name === 'keys') name = 'usage';
  return ['board', 'tasks', 'usage', 'pool', 'feedback'].includes(name) ? name : 'board';
}
$$('.nav-tab').forEach(b => b.addEventListener('click', () => switchTab(b.dataset.tab)));
$$('[data-goto]').forEach(el => el.addEventListener('click', () => switchTab(el.dataset.goto)));
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  localStorage.setItem('bmp_theme', theme);
}
(function initTheme() {
  const saved = localStorage.getItem('bmp_theme');
  applyTheme(saved === 'dark' ? 'dark' : 'light');
})();
$('#theme-toggle').addEventListener('click', () => {
  applyTheme(document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
});
['conc-pill', 'disk-pill'].forEach(id => {
  const button = $('#' + id);
  if (!button) return;
  button.addEventListener('click', event => {
    event.stopPropagation();
    const wrap = button.closest('.tele-wrap');
    const opening = !wrap.classList.contains('is-open');
    $$('.tele-wrap').forEach(item => {
      item.classList.remove('is-open');
      const trigger = item.querySelector('.sys-pill');
      if (trigger) trigger.setAttribute('aria-expanded', 'false');
    });
    wrap.classList.toggle('is-open', opening);
    button.setAttribute('aria-expanded', opening ? 'true' : 'false');
  });
});
document.addEventListener('click', event => {
  if (event.target.closest('[data-sys-close]')) {
    const wrap = event.target.closest('.tele-wrap');
    if (wrap) wrap.classList.remove('is-open');
    const trigger = wrap && wrap.querySelector('.sys-pill');
    if (trigger) trigger.setAttribute('aria-expanded', 'false');
    return;
  }
  if (event.target.closest('.tele-wrap')) return;
  $$('.tele-wrap').forEach(item => {
    item.classList.remove('is-open');
    const trigger = item.querySelector('.sys-pill');
    if (trigger) trigger.setAttribute('aria-expanded', 'false');
  });
});
$('#refresh-btn').addEventListener('click', () => location.reload());
$('#banner-close').addEventListener('click', () => { $('#action-banner').hidden = true; });

/* ---------------- 运营看板：图表 ---------------- */
function drawTrend() {
  const svg = $('#trend-svg');
  if (!svg) return;
  const tip = $('#trend-tip');
  const data = BOOT.trend || [];
  const W = 680, H = 200, padL = 34, padR = 24, padT = 18, padB = 28;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const maxVal = Math.max(10, ...data.map(d => Number(d.ok) + Number(d.fail))) * 1.15;
  const stepX = plotW / Math.max(1, data.length);
  const y = v => padT + plotH - (Number(v) / maxVal) * plotH;
  let html = '';
  for (let i = 0; i <= 4; i++) {
    const gy = padT + (plotH / 4) * i;
    html += `<line x1="${padL}" y1="${gy}" x2="${W - padR}" y2="${gy}" stroke="var(--border)" stroke-width="1"/>`;
  }
  html += `<line class="trend-guide" x1="0" y1="${padT}" x2="0" y2="${padT + plotH}" stroke="var(--border-strong)" stroke-width="1" stroke-dasharray="3 4" opacity="0"/>`;
  const linePts = [];
  data.forEach((d, i) => {
    const cx = padL + stepX * (i + 0.5);
    const bw = Math.min(26, stepX * 0.34);
    const okH = (Number(d.ok) / maxVal) * plotH;
    const failH = (Number(d.fail) / maxVal) * plotH;
    const okY = padT + plotH - okH;
    const failY = okY - failH;
    html += `<rect x="${cx - bw / 2}" y="${okY}" width="${bw}" height="${Math.max(1, okH)}" rx="3" fill="var(--accent)" opacity=".92"/>`;
    if (failH > 0) html += `<rect x="${cx - bw / 2}" y="${failY}" width="${bw}" height="${Math.max(1, failH)}" rx="3" fill="var(--danger)" opacity=".88"/>`;
    const rate = Number(d.rate || 0);
    linePts.push([cx, padT + plotH - (rate / 100) * plotH, rate, d]);
    html += `<text x="${cx}" y="${H - 8}" text-anchor="middle" fill="var(--text-3)" font-size="10">${esc(d.date)}</text>`;
  });
  html += `<polyline fill="none" stroke="var(--cyan)" stroke-width="2.2" stroke-linejoin="round" points="${linePts.map(p => p[0] + ',' + p[1]).join(' ')}"/>`;
  linePts.forEach(p => { html += `<circle cx="${p[0]}" cy="${p[1]}" r="3.2" fill="var(--bg-card)" stroke="var(--cyan)" stroke-width="2"/>`; });
  data.forEach((_d, i) => {
    html += `<rect class="trend-hit" data-idx="${i}" x="${padL + stepX * i}" y="${padT}" width="${stepX}" height="${plotH}" fill="transparent"/>`;
  });
  svg.innerHTML = html;
  const guide = svg.querySelector('.trend-guide');
  svg.querySelectorAll('.trend-hit').forEach(hit => {
    const i = Number(hit.dataset.idx || 0);
    hit.addEventListener('mouseenter', () => {
      const p = linePts[i];
      const d = p[3];
      guide.setAttribute('x1', p[0]);
      guide.setAttribute('x2', p[0]);
      guide.setAttribute('opacity', '1');
      tip.innerHTML = `<b>${esc(d.date)}</b><div>成功 <span class="num">${d.ok}</span></div><div>失败 <span class="num">${d.fail}</span></div><div>成功率 <span class="num">${d.rate}%</span></div>`;
      const box = svg.getBoundingClientRect();
      tip.style.left = Math.min(box.width - 120, Math.max(0, p[0] * box.width / W)) + 'px';
      tip.style.top = Math.max(0, p[1] * box.height / H - 10) + 'px';
      tip.classList.add('show');
    });
    hit.addEventListener('mouseleave', () => {
      guide.setAttribute('opacity', '0');
      tip.classList.remove('show');
    });
  });
}
function drawDonut() {
  const svg = $('#donut-svg');
  if (!svg) return;
  const all = BOOT.donut || [];
  const data = all.filter(d => Number(d.count) > 0);
  const total = data.reduce((s, d) => s + Number(d.count), 0);
  const r = 54, c = 2 * Math.PI * r;
  let offset = 0, html = '';
  data.forEach(d => {
    const len = (Number(d.count) / Math.max(1, total)) * c;
    html += `<circle cx="70" cy="70" r="${r}" fill="none" stroke="${d.color}" stroke-width="17" stroke-dasharray="${len} ${c - len}" stroke-dashoffset="${-offset}" transform="rotate(-90 70 70)" data-pf="${esc(d.key)}"/>`;
    offset += len;
  });
  svg.innerHTML = html;
  svg.querySelectorAll('circle').forEach(circ => circ.addEventListener('click', () => {
    state.poolFilter = circ.dataset.pf || 'all';
    syncPoolFilter();
    switchTab('pool');
  }));
  const legend = $('#donut-legend');
  if (legend) {
    legend.innerHTML = all.map(d => `<button class="legend-item" type="button" data-pf="${esc(d.key)}"><span><i class="legend-dot" style="background:${esc(d.color)}"></i>${esc(d.label)}</span><b class="num">${Number(d.count || 0)}</b></button>`).join('');
    legend.querySelectorAll('[data-pf]').forEach(btn => btn.addEventListener('click', () => {
      state.poolFilter = btn.dataset.pf || 'all';
      syncPoolFilter();
      switchTab('pool');
    }));
  }
}
function renderBoard() {
  drawTrend();
  drawDonut();
}

/* ---------------- 任务监控 ---------------- */
function taskQuery(page) {
  const p = new URLSearchParams();
  p.set('page', String(page));
  p.set('limit', String(state.taskLimit));
  if (state.taskStatus !== 'all') p.set('status', state.taskStatus);
  if (state.taskKey) p.set('key_id', state.taskKey);
  if (state.taskKw) p.set('q', state.taskKw);
  return p.toString();
}
async function loadTasks(page) {
  state.taskPage = Math.max(1, Number(page) || 1);
  const tbody = $('#task-table-body');
  const grid = $('#jobs-grid');
  try {
    const resp = await fetch('/bampiao-manage/tasks?' + taskQuery(state.taskPage));
    const data = await resp.json();
    renderTasks(data);
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="9">任务读取失败，请刷新</td></tr>`;
  }
}
function taskStatusPill(t) {
  const cls = t.status === 'done' ? 'st-ok' : t.status === 'failed' ? 'st-err' : t.status === 'running' ? 'st-run' : 'st-warn';
  return `<span class="status-pill ${cls}">${esc(t.status_label)}</span>`;
}
function taskUserKind(t) {
  const kind = String(t.key_kind || 'unknown');
  const label = kind === 'wechat' ? '微信用户' : kind === 'api' ? 'API 用户' : '历史用户';
  return `<span class="member-source ${kind === 'wechat' ? 'is-wechat' : 'is-api'}">${label}</span>`;
}
function taskSourceBadge(t) {
  const cls = String(t.source_class || 'unknown');
  return `<span class="task-channel is-${esc(cls)}">${esc(t.source_label || t.source || '—')}</span>`;
}
function renderTasks(data) {
  const items = data.items || [];
  const tbody = $('#task-table-body');
  const grid = $('#jobs-grid');
  const pager = $('#pager-info');
  if (state.taskView === 'table') {
    grid.hidden = true; $('#tasks-table-wrap').hidden = false;
    tbody.innerHTML = items.map(t => `<tr data-task-id="${esc(t.id)}">
      <td data-label="图">${t.thumbnail_path ? `<button class="taskthumb" data-action="task-detail"><img loading="lazy" src="${esc(t.thumbnail_path)}" alt=""></button>` : '<span class="taskthumb expired">无图</span>'}</td>
      <td data-label="时间" class="nowrap">${fmtTime(t.created_at)}</td>
      <td data-label="用户"><div class="task-user"><b>${esc(t.key_name)}</b>${taskUserKind(t)}</div></td>
      <td data-label="提示词" class="prompt-cell">${esc(t.prompt_summary)}</td>
      <td data-label="张数" class="num">${t.n}</td>
      <td data-label="状态">${taskStatusPill(t)}</td>
      <td data-label="耗时" class="num nowrap">${fmtDur(t.elapsed_seconds)}</td>
      <td data-label="渠道">${taskSourceBadge(t)}</td>
      <td data-label="操作"><button class="mini-btn accent" data-action="task-detail">详情</button></td>
    </tr>`).join('') || '<tr><td colspan="9">暂无任务</td></tr>';
  } else {
    $('#tasks-table-wrap').hidden = true; grid.hidden = false;
    grid.innerHTML = items.map(t => `<article class="job-card" data-task-id="${esc(t.id)}">
      <div class="job-media">${t.thumbnail_path ? `<img loading="lazy" src="${esc(t.thumbnail_path)}" alt="">` : '<span class="taskthumb expired">无图</span>'}</div>
      <div class="job-body"><p class="job-prompt">${esc(t.prompt_summary)}</p>
      <div class="job-meta"><span>${fmtTime(t.created_at)}</span><span>${esc(t.key_name)}</span>${taskUserKind(t)}${taskSourceBadge(t)}<span>${t.n} 张</span><span>${fmtDur(t.elapsed_seconds)}</span></div>
      <div class="job-foot">${taskStatusPill(t)}<button class="mini-btn accent" data-action="task-detail">详情</button></div></div>
    </article>`).join('') || '<div class="empty-hint">暂无任务</div>';
  }
  pager.textContent = data.total ? `第 ${data.page} / ${Math.max(1, data.pages)} 页（共 ${data.total} 条）` : '暂无任务';
  $('#prev-page-btn').disabled = !data.has_prev;
  $('#next-page-btn').disabled = !data.has_next;
  $$('[data-action="task-detail"]').forEach(btn => btn.addEventListener('click', ev => {
    const tr = ev.target.closest('[data-task-id]');
    if (tr) openTaskDrawer(tr.dataset.taskId);
  }));
}
async function openTaskDrawer(id) {
  try {
    const resp = await fetch('/bampiao-manage/task_detail?id=' + encodeURIComponent(id));
    const t = await resp.json();
    const images = (t.images || []).map(img => img.expired
      ? '<div class="drawer-img expired">已过期</div>'
      : `<a class="drawer-img" href="${esc(img.url)}" target="_blank"><img src="${esc(img.url)}" loading="lazy" alt=""></a>`).join('');
    const attempts = (t.attempts || []).map(a => `<div class="kv"><span>第 ${Number(a.attempt || 0)} 次${a.img_idx != null ? ' · 第 ' + (Number(a.img_idx) + 1) + ' 张' : ''}</span><b class="mono">${esc(a.account || '—')} · ${esc(a.stage || '—')} · ${a.elapsed_s == null ? '—' : Number(a.elapsed_s).toFixed(1) + 's'}</b>${a.error ? `<div class="drawer-pre err">${esc(a.error)}</div>` : ''}</div>`).join('');
    openDrawer('任务详情', `<div class="drawer-block"><div class="kv"><span>状态</span><b>${esc(t.status_label)}</b></div>
      <div class="kv"><span>用户</span><b>${esc(t.key.name)} ${taskUserKind(t)}</b></div>
      <div class="kv"><span>渠道</span><b>${taskSourceBadge(t)}</b></div>
      <div class="kv"><span>时间</span><b>${fmtTime(t.created_at)}</b></div>
      <div class="kv"><span>尺寸</span><b>${esc(t.size || '—')}</b></div>
      <div class="kv"><span>耗时</span><b>${fmtDur(t.elapsed_seconds)}</b></div>
      <div class="kv"><span>账号</span><b class="mono">${esc(t.account || '—')}</b></div></div>
      <div class="drawer-block"><div class="drawer-label">提示词</div><div class="drawer-pre">${esc(t.prompt || '')}</div></div>
      ${t.reason ? `<div class="drawer-block"><div class="drawer-label">失败原因</div><div class="drawer-pre err">${esc(t.reason)}</div></div>` : ''}
      ${attempts ? `<div class="drawer-block"><div class="drawer-label">调度轨迹</div>${attempts}</div>` : ''}
      ${images ? `<div class="drawer-block"><div class="drawer-label">图片</div><div class="drawer-imgs">${images}</div></div>` : ''}`,
      [{ label: '复制提示词', action: () => navigator.clipboard.writeText(t.prompt || '').then(() => toast('已复制')) },
       ...(t.status === 'running' || t.status === 'queued' ? [{ label: '标为失败', danger: true, action: () => { nativePost('job_fail', { id: t.id }); } }] : [])]);
  } catch (e) { toast('任务详情读取失败'); }
}

/* ---------------- 用户用量 ---------------- */
function setUserSub(sub) {
  state.userSub = sub;
  $$('#user-sub-switch .seg-btn').forEach(b => b.classList.toggle('active', b.dataset.usub === sub));
  $('#user-keys-pane').hidden = sub !== 'keys';
  $('#user-usage-pane').hidden = sub !== 'usage';
  if (sub === 'usage') loadUsage();
  if (sub === 'keys') refreshMemberRoster();
}
$$('#user-sub-switch .seg-btn').forEach(b => b.addEventListener('click', () => setUserSub(b.dataset.usub)));
async function loadUsage() {
  const tbody = $('#usage-table-body');
  try {
    const resp = await fetch('/bampiao-manage/usage?days=' + state.usageDays);
    const data = await resp.json();
    tbody.innerHTML = (data.rows || []).map(r => `<tr>
      <td data-label="日期" class="nowrap">${esc(r.date)}</td>
      <td data-label="密钥"><b>${esc(r.key_name)}</b></td>
      <td data-label="成功" class="num">${r.ok_count}</td>
      <td data-label="失败" class="num">${r.fail_count}</td>
      <td data-label="出图" class="num">${r.img_count} 张</td>
      <td data-label="失败率"><span class="status-pill ${Number(r.fail_rate) > 5 ? 'st-warn' : 'st-ok'}">${Number(r.fail_rate).toFixed(1)}%</span></td>
      <td data-label="均耗" class="num">${r.avg_elapsed == null ? '—' : Number(r.avg_elapsed).toFixed(1) + 's'}</td>
    </tr>`).join('') || '<tr><td colspan="7">暂无用量记录</td></tr>';
  } catch (e) { tbody.innerHTML = '<tr><td colspan="7">用量读取失败</td></tr>'; }
}

/* ---------------- 密钥抽屉 ---------------- */
function accountOptions(selected) {
  const rows = BOOT.accounts || [];
  if (!rows.length) return '<span class="empty-hint">暂无 Plus / Pro 账号</span>';
  return rows.map(a => `<label class="checkline"><input type="checkbox" name="accounts" value="${esc(a.id)}" ${selected.includes(a.id) ? 'checked' : ''}> ${esc(a.name)} <span class="group-tag grp-${esc(a.group)}">${esc(a.group)}</span></label>`).join('');
}
function formPayload(form) {
  const data = {};
  new FormData(form).forEach((value, key) => {
    if (key === '_csrf') return;
    if (Object.prototype.hasOwnProperty.call(data, key)) {
      if (!Array.isArray(data[key])) data[key] = [data[key]];
      data[key].push(value);
    } else {
      data[key] = value;
    }
  });
  return data;
}
function replaceKeyCards(result) {
  if (!result || !result.html) return;
  $('#keys-grid').innerHTML = result.html;
  BOOT.keys = result.keys || BOOT.keys || [];
  const badge = $('#badge-keys');
  if (badge) badge.textContent = String((result.keys || []).length);
  $('#key-search').dispatchEvent(new Event('input'));
}
function openKeyDrawer(key) {
  if (!key) return;
  const k = key;
  const groups = k.groups || ['free'];
  const userGroupId = k.user_group_id || 'free';
  const userGroupOptions = (BOOT.groups || []).map(group => `<option value="${esc(group.id)}" ${userGroupId === group.id ? 'selected' : ''}>${esc(group.name)}</option>`).join('');
  const body = `<form id="key-form" method="post" action="/bampiao-manage/key_update">
    <input type="hidden" name="_csrf" value="${esc(CSRF)}">
    <input type="hidden" name="tab" value="usage">
    <input type="hidden" name="id" value="${esc(k.id)}">
    <div class="form-grid">
      <label class="form-row"><span>名称</span><input class="input-ctrl" name="name" maxlength="30" value="${esc(k.name || '')}" required></label>
      <label class="form-row"><span>用户组</span><select class="select-ctrl" name="user_group_id">${userGroupOptions}</select></label>
      <label class="form-row"><span>每日额度（0=不限）</span><input class="input-ctrl" type="number" name="daily" min="0" value="${Number(k.daily_limit || 0)}"></label>
      <label class="form-row"><span>并发上限（0=不限）</span><input class="input-ctrl" type="number" name="concurrency" min="0" value="${Number(k.concurrency || 0)}"></label>
    </div>
    <div class="drawer-block"><div class="drawer-label">允许账号组</div>
      <div class="checkrow">
        <label class="checkline"><input type="checkbox" name="groups" value="free" ${groups.includes('free') ? 'checked' : ''}> Free</label>
        <label class="checkline"><input type="checkbox" name="groups" value="plus" ${groups.includes('plus') ? 'checked' : ''}> Plus</label>
        <label class="checkline"><input type="checkbox" name="groups" value="pro" ${groups.includes('pro') ? 'checked' : ''}> Pro</label>
      </div></div>
    <div class="drawer-block"><div class="drawer-label">Plus / Pro 指定账号（不选=全组）</div>
      <div class="checklist">${accountOptions(k.accounts || [])}</div></div>
    <label class="checkline"><input type="checkbox" name="enabled" value="1" ${k.enabled ? 'checked' : ''}> 启用</label>
    <button class="primary-btn" type="submit">保存生效</button>
  </form>`;
  const foot = [
    { label: '显示/复制密钥', action: async () => { const r = await postForm('key_reveal', { id: k.id }); if (r.json && r.json.key) { await navigator.clipboard.writeText(r.json.key).catch(() => {}); toast('密钥已复制'); } } },
    { label: '复制接入话术', action: async () => { const r = await postForm('invite_text', { id: k.id }); if (r.ok) { await navigator.clipboard.writeText(r.text).catch(() => {}); toast('接入话术已复制'); } } },
    { label: '删除密钥', danger: true, action: async () => {
      if (!confirm('删除后使用该密钥的人会立即失效，确定？')) return;
      const r = await postForm('rm', { id: k.id, tab: 'usage' });
      if (r.json && r.json.ok) {
        replaceKeyCards(r.json);
        closeDrawer();
        toast(r.json.msg);
      } else toast((r.json && r.json.msg) || '删除失败');
    } },
  ];
  openDrawer('密钥配置', body, foot);
  const form = $('#key-form');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const action = 'key_update';
    const submit = form.querySelector('button[type="submit"]');
    submit.disabled = true;
    const r = await postForm(action, formPayload(form));
    submit.disabled = false;
    if (r.json && r.json.ok) {
      replaceKeyCards(r.json);
      closeDrawer();
      toast(r.json.msg || '已保存');
    } else {
      toast((r.json && r.json.msg) || '保存失败');
    }
  });
}
function openGroupDrawer(group) {
  const g = group || { name: '', daily_limit: 100, concurrency: 3, pool_groups: ['free'], enabled: true };
  const poolGroups = g.pool_groups || ['free'];
  const body = `<form id="group-form" method="post" action="/bampiao-manage/user_group_save">
    <input type="hidden" name="_csrf" value="${esc(CSRF)}"><input type="hidden" name="tab" value="usage">
    ${group ? `<input type="hidden" name="id" value="${esc(g.id)}">` : ''}
    <div class="form-grid">
      <label class="form-row"><span>名称</span><input class="input-ctrl" name="name" maxlength="40" value="${esc(g.name || '')}" required></label>
      <label class="form-row"><span>每日额度（0=不限）</span><input class="input-ctrl" type="number" name="daily_limit" value="${Number(g.daily_limit || 0)}"></label>
      <label class="form-row"><span>并发（0=不限）</span><input class="input-ctrl" type="number" name="concurrency" value="${Number(g.concurrency || 0)}"></label>
    </div>
    <div class="drawer-block"><div class="drawer-label">号池范围</div><div class="checkrow">
      ${['free','plus','pro'].map(name => `<label class="checkline"><input type="checkbox" name="pool_groups" value="${name}" ${poolGroups.includes(name) ? 'checked' : ''}> ${name.toUpperCase()}</label>`).join('')}
    </div></div>
    <label class="checkline"><input type="checkbox" name="enabled" value="1" ${g.enabled !== false ? 'checked' : ''}> 启用邀请</label>
    <button class="primary-btn" type="submit">${group ? '保存用户组' : '创建用户组'}</button></form>`;
  openDrawer(group ? '编辑用户组' : '新建用户组', body);
  const form = $('#group-form');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const payload = formPayload(form);
    if (!Array.isArray(payload.pool_groups)) payload.pool_groups = payload.pool_groups ? [payload.pool_groups] : ['free'];
    const r = await postForm('user_group_save', payload);
    if (r.json && r.json.ok) { toast('用户组已保存'); location.reload(); }
    else toast((r.json && r.json.msg) || '保存失败');
  });
}
function openMemberDrawer(key) {
  const groupOptions = (BOOT.groups || []).map(group => `<option value="${esc(group.id)}" ${key.user_group_id === group.id ? 'selected' : ''}>${esc(group.name)}</option>`).join('');
  const body = `<form id="member-form" method="post" action="/bampiao-manage/member_update" data-original-group="${esc(key.user_group_id || 'free')}" data-original-daily="${Number(key.daily_limit || 0)}" data-original-concurrency="${Number(key.concurrency || 0)}">
    <input type="hidden" name="_csrf" value="${esc(CSRF)}"><input type="hidden" name="tab" value="usage"><input type="hidden" name="id" value="${esc(key.id)}">
    <div class="form-grid"><label class="form-row"><span>用户组</span><select class="select-ctrl" name="user_group_id">${groupOptions}</select></label>
    <label class="form-row"><span>备注</span><input class="input-ctrl" name="note" maxlength="120" value="${esc(key.note || '')}" placeholder="${esc(key.zhulin_user_id ? '可填写备注' : `原 API 名字：${key.name || key.id}`)}"></label>
    <label class="form-row"><span>每日额度（0=不限）</span><input class="input-ctrl" type="number" name="daily_limit" value="${Number(key.daily_limit || 0)}"></label>
    <label class="form-row"><span>并发（0=不限）</span><input class="input-ctrl" type="number" name="concurrency" value="${Number(key.concurrency || 0)}"></label></div>
    <button class="primary-btn" type="submit">保存成员</button></form>`;
  openDrawer(key.zhulin_nickname || key.name || '成员配置', body);
  const form = $('#member-form');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const payload = formPayload(form);
    if (payload.user_group_id === form.dataset.originalGroup) delete payload.user_group_id;
    const daily = String(payload.daily_limit ?? '');
    const concurrency = String(payload.concurrency ?? '');
    if (daily === form.dataset.originalDaily && concurrency === form.dataset.originalConcurrency) {
      delete payload.daily_limit;
      delete payload.concurrency;
    }
    const r = await postForm('member_update', payload);
    if (r.json && r.json.ok) {
      closeDrawer();
      toast('成员配置已保存');
      await refreshMemberRoster();
    }
    else toast((r.json && r.json.msg) || '保存失败');
  });
}
function openDrawer(title, html, actions = []) {
  $('#drawer-title').textContent = title;
  $('#drawer-body').innerHTML = html;
  const foot = $('#drawer-foot');
  foot.innerHTML = '';
  actions.forEach(a => {
    const b = document.createElement('button');
    b.className = 'mini-btn' + (a.danger ? ' danger' : ' accent');
    b.type = 'button';
    b.textContent = a.label;
    b.addEventListener('click', a.action);
    foot.appendChild(b);
  });
  $('#drawer-bg').classList.add('open');
  $('#drawer').classList.add('open');
  $('#drawer').setAttribute('aria-hidden', 'false');
  document.body.style.overflow = 'hidden';
}
function closeDrawer() {
  clearInterval(PHONE_CODE_REFRESH_TIMER); PHONE_CODE_REFRESH_TIMER = null;
  if ($('#phone-code-list')) {
    PHONE_CODES_CACHE = [];
    $('#drawer-body').innerHTML = '';
    $('#drawer-foot').innerHTML = '';
  }
  $('#drawer-bg').classList.remove('open');
  $('#drawer').classList.remove('open');
  $('#drawer').setAttribute('aria-hidden', 'true');
  document.body.style.overflow = '';
}
$('#drawer-bg').addEventListener('click', closeDrawer);
$('#drawer-close').addEventListener('click', closeDrawer);

/* ---------------- 号池 ---------------- */
const POOL_STATE_ORDER = { healthy: 0, cooling: 1, recovering: 2, stale: 3, suspect_dead: 4, disabled: 5 };
function poolRows() {
  return $$('#pool-table-body tr[data-state]');
}
function filteredPoolRows() {
  const keyword = String(state.poolKw || '').trim().toLowerCase();
  return poolRows().filter(tr =>
    (state.poolFilter === 'all' || tr.dataset.state === state.poolFilter)
    && (state.pool2fa === 'all' || tr.dataset['2fa'] === state.pool2fa)
    && (!keyword || String(tr.dataset.email || '').toLowerCase().includes(keyword) || String(tr.dataset.id || '').toLowerCase().includes(keyword))
  );
}
function updatePoolSelectionUi(filtered = filteredPoolRows()) {
  const validIds = new Set(poolRows().map(tr => tr.dataset.id));
  Array.from(state.poolSelected).forEach(id => { if (!validIds.has(id)) state.poolSelected.delete(id); });
  const n = state.poolSelected.size;
  $('#pool-selected').textContent = `已选 ${n} 个`;
  $('#pool-clear-selection-btn').hidden = n === 0;
  $('#pool-filtered-count').textContent = String(filtered.length);
  const visibleRows = poolRows().filter(tr => !tr.hidden);
  const checked = visibleRows.filter(tr => state.poolSelected.has(tr.dataset.id)).length;
  const all = $('#pool-page-all');
  all.checked = visibleRows.length > 0 && checked === visibleRows.length;
  all.indeterminate = checked > 0 && checked < visibleRows.length;
  poolRows().forEach(tr => {
    const box = tr.querySelector('input[name="account_id"]');
    if (box) box.checked = state.poolSelected.has(tr.dataset.id);
  });
}
function applyPoolFilters() {
  $$('#pool-filters .pill-btn').forEach(b => b.classList.toggle('active', b.dataset.pf === state.poolFilter));
  const rows = poolRows();
  const filtered = filteredPoolRows();
  filtered.slice().sort((a, b) => {
    if (state.poolSort === 'quota') return Number(b.dataset.quota || 0) - Number(a.dataset.quota || 0);
    if (state.poolSort === 'probed') return Number(b.dataset.probed || 0) - Number(a.dataset.probed || 0);
    const order = (POOL_STATE_ORDER[a.dataset.state] ?? 9) - (POOL_STATE_ORDER[b.dataset.state] ?? 9);
    if (order) return order;
    return Number(b.dataset.health || 0) - Number(a.dataset.health || 0);
  }).forEach(tr => $('#pool-table-body').appendChild(tr));
  const pages = Math.max(1, Math.ceil(filtered.length / state.poolPageSize));
  if (state.poolPage > pages) state.poolPage = pages;
  const start = (state.poolPage - 1) * state.poolPageSize;
  rows.forEach(tr => { tr.hidden = true; });
  filtered.slice(start, start + state.poolPageSize).forEach(tr => { tr.hidden = false; });
  const info = $('#pool-pager-info');
  if (info) info.textContent = filtered.length ? `第 ${state.poolPage} / ${pages} 页（共 ${filtered.length} 个）` : '暂无账号';
  const prev = $('#pool-prev-btn'), next = $('#pool-next-btn');
  if (prev) prev.disabled = state.poolPage <= 1;
  if (next) next.disabled = state.poolPage >= pages;
  updatePoolSelectionUi(filtered);
}
function syncPoolFilter() {
  state.poolPage = 1;
  applyPoolFilters();
}
function syncPoolCounts() {
  const rows = poolRows();
  const counts = { all: rows.length, healthy: 0, cooling: 0, recovering: 0, suspect_dead: 0, stale: 0, disabled: 0 };
  rows.forEach(tr => {
    const key = tr.dataset.state || 'stale';
    counts[key] = (counts[key] || 0) + 1;
  });
  const labels = {
    all: '全部',
    healthy: '正常',
    cooling: '冷却中',
    recovering: '自动重登中',
    suspect_dead: '登录失效',
    stale: '未检测',
    disabled: '人工停用',
  };
  $$('#pool-filters .pill-btn').forEach(btn => {
    const pf = btn.dataset.pf;
    if (labels[pf]) btn.textContent = `${labels[pf]} ${counts[pf] ?? 0}`;
  });
  const title = $('#pool-matrix-title');
  if (title) title.textContent = `号池矩阵（${counts.all}）`;
  const badge = $('#badge-pool');
  if (badge) badge.textContent = String((counts.recovering || 0) + (counts.suspect_dead || 0) + (counts.stale || 0));
}
function replacePoolRows(result) {
  if (!result || !result.html) return;
  $('#pool-table-body').innerHTML = result.html;
  syncPoolCounts();
  applyPoolFilters();
}
$$('#pool-filters .pill-btn').forEach(b => b.addEventListener('click', () => {
  state.poolFilter = b.dataset.pf;
  syncPoolFilter();
}));
$('#pool-2fa-filter').addEventListener('change', e => { state.pool2fa = e.target.value; syncPoolFilter(); });
$('#pool-sort').addEventListener('change', e => { state.poolSort = e.target.value; syncPoolFilter(); });
$('#pool-kw').addEventListener('input', e => { state.poolKw = e.target.value; syncPoolFilter(); });
$('#pool-prev-btn').addEventListener('click', () => { state.poolPage -= 1; applyPoolFilters(); });
$('#pool-next-btn').addEventListener('click', () => { state.poolPage += 1; applyPoolFilters(); });
function selectedPoolIds() { return Array.from(state.poolSelected); }
$('#pool-table-body').addEventListener('change', ev => {
  if (ev.target.name !== 'account_id') return;
  const row = ev.target.closest('tr');
  if (!row) return;
  if (ev.target.checked) state.poolSelected.add(row.dataset.id);
  else state.poolSelected.delete(row.dataset.id);
  applyPoolFilters();
});
$('#pool-page-all').addEventListener('change', event => {
  poolRows().filter(tr => !tr.hidden).forEach(tr => {
    if (event.target.checked) state.poolSelected.add(tr.dataset.id);
    else state.poolSelected.delete(tr.dataset.id);
  });
  updatePoolSelectionUi();
});
$('#pool-select-filtered-btn').addEventListener('click', () => {
  filteredPoolRows().forEach(tr => state.poolSelected.add(tr.dataset.id));
  updatePoolSelectionUi();
  toast(`已选择当前筛选的 ${state.poolSelected.size} 个账号`);
});
$('#pool-clear-selection-btn').addEventListener('click', () => {
  state.poolSelected.clear();
  updatePoolSelectionUi();
});
async function probeOne(id, row) {
  row.classList.add('row-probing');
  const r = await postForm('probe', { id, tab: 'pool' });
  if (!r.json || !r.json.ok) {
    row.classList.remove('row-probing');
    toast((r.json && r.json.msg) || '检测启动失败');
    return;
  }
  for (let i = 0; i < 60; i++) {
    await new Promise(res => setTimeout(res, 1500));
    try {
      const rr = await fetch('/bampiao-manage/probe_result?aid=' + encodeURIComponent(id));
      const d = await rr.json();
      if (!d || !d.done) continue;
      row.classList.remove('row-probing');
      row.dataset.state = d.state_key || row.dataset.state;
      row.dataset.probed = String(d.last_probed_at || Date.now() / 1000);
      const st = row.querySelector('[data-role="state"]');
      if (st) { st.textContent = d.state || '已探测'; st.className = 'status-pill ' + (d.cls || 'st-ok'); }
      const quota = row.querySelector('[data-role="quota"]');
      if (quota) quota.textContent = d.quota_text || '—';
      const rate = row.querySelector('[data-role="rate"]');
      if (rate) rate.textContent = d.rate_text || '—';
      const probed = row.querySelector('[data-role="probed"]');
      if (probed) { probed.textContent = d.last_probed_text || '刚刚'; probed.title = d.last_err || ''; }
      const toggle = row.querySelector('[data-action="toggle"]');
      if (toggle) toggle.textContent = d.state_key === 'disabled' ? '启用' : '停用';
      syncPoolCounts();
      applyPoolFilters();
      toast(`${row.dataset.email || id} 检测完成`);
      return;
    } catch (e) {}
  }
  row.classList.remove('row-probing');
  toast('检测超时，请稍后重试');
}
$('#pool-table-body').addEventListener('click', async event => {
  const probe = event.target.closest('[data-action="probe"]');
  if (probe) {
    const row = probe.closest('tr');
    probeOne(row.dataset.id, row);
    return;
  }
  const toggle = event.target.closest('[data-action="toggle"]');
  if (!toggle) return;
  const r = await postForm('pool_toggle', { id: toggle.closest('tr').dataset.id, tab: 'pool' });
  if (r.json && r.json.ok) { replacePoolRows(r.json); toast(r.json.msg); }
  else toast((r.json && r.json.msg) || '状态切换失败');
});
async function startPoolProbe(data, successMessage) {
  const r = await postForm(data.path, data.form);
  if (r.json && r.json.ok) { toast(successMessage); refreshProbeStatus(); }
  else toast((r.json && r.json.msg) || '扫描启动失败');
}
$('#probe-bad-btn').addEventListener('click', () => startPoolProbe({ path: 'probe_all', form: { only: 'stale_failed', tab: 'pool' } }, '已开始检测异常账号'));
$('#pool-probe-selected-btn').addEventListener('click', () => {
  const ids = selectedPoolIds();
  if (!ids.length) return toast('先勾选账号');
  startPoolProbe({ path: 'pool_probe_selected', form: { account_id: ids, tab: 'pool' } }, `已开始检测 ${ids.length} 个账号`);
});
async function refreshProbeStatus() {
  try {
    const resp = await fetch('/bampiao-manage/probe_status');
    const d = await resp.json();
    const done = Number(d.done || 0), total = Number(d.total || 0);
    const label = d.running ? '扫描进行中' : total ? '上次扫描完成' : '尚未扫描';
    $('#probe-state-label').textContent = label;
    $('#probe-progress').max = Math.max(1, total);
    $('#probe-progress').value = done;
    $('#probe-progress-text').textContent = `${done} / ${total} · 正常 ${Number(d.ok || 0)} · 失败 ${Number(d.fail || 0)}`;
    $('#probe-stop-btn').disabled = !d.running;
  } catch (e) {}
}
$$('[data-probe-mode]').forEach(btn => btn.addEventListener('click', async () => {
  const r = await postForm('probe_all', { only: btn.dataset.probeMode });
  if (r.json && r.json.ok) { toast('扫描已开始'); refreshProbeStatus(); }
  else toast((r.json && r.json.msg) || '扫描启动失败');
}));
$('#probe-stop-btn').addEventListener('click', async () => {
  const r = await postForm('probe_stop', {});
  toast((r.json && r.json.msg) || '正在停止扫描');
});
$('#pool-relogin-btn').addEventListener('click', async () => {
  const ids = selectedPoolIds();
  if (!ids.length) return toast('先勾选账号');
  const r = await postForm('pool_relogin', { account_id: ids, tab: 'pool' });
  if (r.json && r.json.ok) { replacePoolRows(r.json); toast(r.json.msg); }
  else toast((r.json && r.json.msg) || '排入自救失败');
});
async function setSelectedPoolEnabled(enabled) {
  const ids = selectedPoolIds();
  if (!ids.length) return toast('先勾选账号');
  const r = await postForm('pool_enable', { account_id: ids, enabled: enabled ? '1' : '0', tab: 'pool' });
  if (r.json && r.json.ok) { replacePoolRows(r.json); toast(r.json.msg); }
  else toast((r.json && r.json.msg) || '批量状态更新失败');
}
$('#pool-enable-btn').addEventListener('click', () => setSelectedPoolEnabled(true));
$('#pool-disable-btn').addEventListener('click', () => setSelectedPoolEnabled(false));
$('#pool-delete-btn').addEventListener('click', async () => {
  const ids = selectedPoolIds();
  if (!ids.length) return toast('先勾选账号');
  if (!confirm(`确定归档并删除 ${ids.length} 个账号？删除前会先写加密备份。`)) return;
  const r = await postForm('pool_delete', { account_id: ids, tab: 'pool' });
  if (r.json && r.json.ok) {
    state.poolSelected.clear();
    replacePoolRows(r.json);
    toast(r.json.msg);
  } else toast((r.json && r.json.msg) || '删除失败');
});
$('#import-btn').addEventListener('click', () => {
  openDrawer('批量导号', `<form class="import-form" id="import-form" method="post" action="/bampiao-manage/import_accounts">
    <input type="hidden" name="_csrf" value="${esc(CSRF)}">
    <input type="hidden" name="tab" value="pool">
    <div class="form-row"><span>目标分组</span><select class="select-ctrl" name="target_group"><option value="">按导入内容推断</option><option value="free">Free</option><option value="plus">Plus</option><option value="pro">Pro</option></select></div>
    <textarea class="input-ctrl import-textarea" name="text" rows="12" spellcheck="false" autocomplete="off" placeholder="每行：邮箱----密码----2FA----JWT（也支持 邮箱----token）"></textarea>
    <button class="primary-btn" type="submit">开始导入</button></form>`);
});

refreshProbeStatus();
setInterval(refreshProbeStatus, 3000);

/* ---------------- 反馈 ---------------- */
function feedbackRows() {
  return $$('#feedback-table-body tr[data-feedback-id]');
}
function filterFeedback() {
  feedbackRows().forEach(tr => {
    tr.hidden = state.feedbackStatus && tr.dataset.status !== state.feedbackStatus;
  });
}
$('#feedback-status-filter').addEventListener('change', e => { state.feedbackStatus = e.target.value; filterFeedback(); });
async function openFeedbackDrawer(id) {
  try {
    const resp = await fetch('/bampiao-manage/feedback_detail?id=' + encodeURIComponent(id));
    const f = await resp.json();
    const attachments = f.attachments || f.images || [];
    const attachmentHtml = attachments.map(item => {
      const name = esc(item.name || item.stored_name || '??');
      const url = esc(item.url || item.legacy_url || '#');
      if (String(item.kind || '').toLowerCase() === 'image') {
        return `<a class="drawer-img" href="${url}" target="_blank"><img src="${url}" loading="lazy" alt="${name}"></a>`;
      }
      const bytes = Number(item.bytes || 0);
      const size = bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`;
      return `<a class="mini-btn" href="${url}" target="_blank" rel="noopener">?? ? ${name} ? ${size}</a>`;
    }).join('');
    const context = JSON.stringify(f.context || {}, null, 2);
    const statusPills = [['new', '???'], ['seen', '???'], ['fixed', '???'], ['ignored', '???']]
      .map(([v, l]) => `<button class="mini-btn ${f.status === v ? 'accent' : ''}" data-fstatus="${v}" type="button">${l}</button>`).join('');
    openDrawer('????', `<div class="drawer-block"><div class="kv"><span>??</span><b>${esc(f.key_name || '????')}</b></div>
      <div class="kv"><span>??</span><b>${fmtTime(f.created_at)}</b></div>
      <div class="drawer-block"><div class="drawer-label">??</div><div class="drawer-pre">${esc(f.message || '')}</div></div>
      ${attachmentHtml ? `<div class="drawer-block"><div class="drawer-label">??</div><div class="drawer-imgs">${attachmentHtml}</div></div>` : ''}
      <div class="drawer-block"><div class="drawer-label">context.json</div><pre class="drawer-code">${esc(context)}</pre></div>
      <div class="drawer-block"><div class="drawer-label">??</div><div class="status-row">${statusPills}</div></div>`,
      [{ label: '?????', action: () => copyFeedbackPack(f) }]);
    $$('[data-fstatus]').forEach(btn => btn.addEventListener('click', async () => {
      const nextStatus = btn.dataset.fstatus;
      const r = await postForm('feedback_status', { id: f.id, status: nextStatus, tab: 'feedback' });
      if (r.json && r.json.ok) {
        const row = $(`#feedback-table-body tr[data-feedback-id="${CSS.escape(String(f.id))}"]`);
        if (row) {
          const labels = { new: ['???', 'st-err'], seen: ['???', 'st-warn'], fixed: ['???', 'st-ok'], ignored: ['???', 'st-warn'] };
          const pill = row.querySelector('[data-label="??"] .status-pill');
          const pair = labels[nextStatus] || labels.seen;
          row.dataset.status = nextStatus;
          if (pill) { pill.textContent = pair[0]; pill.className = 'status-pill ' + pair[1]; }
          filterFeedback();
        }
        closeDrawer();
        toast(r.json.msg || '?????');
      } else {
        toast((r.json && r.json.msg) || '??????');
      }
    }));
  } catch (e) { toast('????????'); }
}
function copyFeedbackPack(f) {
  const lines = ['留言：', f.message || '', '', '联系方式：', f.contact || '未填写', '', 'context.json：', JSON.stringify(f.context || {}, null, 2)];
  navigator.clipboard.writeText(lines.join('\n')).then(() => toast('定位包已复制'));
}
$$('#feedback-table-body [data-action="feedback-detail"]').forEach(btn => btn.addEventListener('click', () => {
  openFeedbackDrawer(btn.closest('[data-feedback-id]').dataset.feedbackId);
}));
$$('#feedback-table-body [data-action="feedback-pack"]').forEach(btn => btn.addEventListener('click', async () => {
  const id = btn.closest('[data-feedback-id]').dataset.feedbackId;
  try { const resp = await fetch('/bampiao-manage/feedback_detail?id=' + encodeURIComponent(id)); copyFeedbackPack(await resp.json()); } catch (e) { toast('复制失败'); }
}));

/* ---------------- 命令面板 ---------------- */
const CMD_PAGES = [
  ['运营看板', 'board'], ['任务监控', 'tasks'], ['用户与密钥', 'usage'],
  ['号池管理', 'pool'], ['用户反馈', 'feedback'],
];
function openCmd() {
  $('#cmd-modal').classList.add('open');
  $('#cmd-input').value = '';
  renderCmd('');
  setTimeout(() => $('#cmd-input').focus(), 30);
}
function closeCmd() { $('#cmd-modal').classList.remove('open'); }
function renderCmd(q) {
  const kw = q.trim().toLowerCase();
  const items = [];
  CMD_PAGES.forEach(([label, tab]) => { if (!kw || label.includes(kw)) items.push({ label: '前往 · ' + label, act: () => { closeCmd(); switchTab(tab); } }); });
  (BOOT.keys || []).forEach(k => { if (!kw || String(k.name).toLowerCase().includes(kw)) items.push({ label: '密钥 · ' + k.name, act: () => { closeCmd(); switchTab('usage'); openKeyDrawer(k); } }); });
  if (!kw || '检测异常账号'.includes(kw)) items.push({ label: '检测异常账号', act: () => { closeCmd(); switchTab('pool'); postForm('probe_all', { only: 'stale_failed', tab: 'pool' }).then(() => toast('已开始检测')); } });
  $('#cmd-list').innerHTML = items.slice(0, 12).map((it, i) => `<button class="cmd-item" type="button" data-i="${i}"><span>${esc(it.label)}</span><span>↵</span></button>`).join('') || '<div class="empty-hint">没有匹配项</div>';
  $$('#cmd-list .cmd-item').forEach(btn => btn.addEventListener('click', () => items[Number(btn.dataset.i)].act()));
}
$('#open-cmd').addEventListener('click', openCmd);
$('#cmd-modal').addEventListener('click', e => { if (e.target === $('#cmd-modal')) closeCmd(); });
$('#cmd-input').addEventListener('input', e => renderCmd(e.target.value));
document.addEventListener('keydown', e => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); openCmd(); }
  if (e.key === 'Escape') { closeCmd(); closeDrawer(); }
});

/* ---------------- 搜索 / 筛选绑定 ---------------- */
function applyMemberFilter() {
  const kw = $('#key-search').value.trim().toLowerCase();
  $$('#keys-grid .key-card').forEach(card => {
    card.hidden = kw && !String(card.dataset.keyName || '').toLowerCase().includes(kw);
  });
  $$('#members-table-body tr[data-key-id]').forEach(row => {
    const groupMatch = !state.memberGroup || row.dataset.memberGroup === state.memberGroup;
    const keywordMatch = !kw || row.innerText.toLowerCase().includes(kw);
    row.hidden = !groupMatch || !keywordMatch;
  });
  $$('#user-groups-grid .group-card').forEach(card => {
    const active = Boolean(state.memberGroup && card.dataset.groupId === state.memberGroup);
    card.classList.toggle('is-filtered', active);
    const filter = card.querySelector('[data-group-action="filter"]');
    if (filter) filter.setAttribute('aria-pressed', String(active));
  });
}
async function refreshMemberRoster() {
  if (document.hidden || state.tab !== 'usage' || $('#drawer').classList.contains('open')) return;
  try {
    const response = await fetch('/bampiao-manage/roster', { cache: 'no-store' });
    if (!response.ok) return;
    const data = await response.json();
    if (!data || !data.ok) return;
    BOOT.groups = data.groups || [];
    BOOT.keys = data.keys || [];
    if (state.memberGroup && !BOOT.groups.some(group => group.id === state.memberGroup)) state.memberGroup = '';
    $('#user-groups-grid').innerHTML = data.groups_html || '';
    $('#members-table-body').innerHTML = data.members_html || '';
    applyMemberFilter();
  } catch (e) {}
}
$('#key-search').addEventListener('input', applyMemberFilter);
$('#page-size-select').addEventListener('change', e => { state.taskLimit = Number(e.target.value); loadTasks(1); });
$$('#task-view-switch .seg-btn').forEach(b => b.addEventListener('click', () => {
  state.taskView = b.dataset.tview;
  $$('#task-view-switch .seg-btn').forEach(x => x.classList.toggle('active', x === b));
  loadTasks(state.taskPage);
}));
$$('#panel-tasks .pill-btn').forEach(b => b.addEventListener('click', () => {
  state.taskStatus = b.dataset.tf;
  $$('#panel-tasks .pill-btn').forEach(x => x.classList.toggle('active', x === b));
  loadTasks(1);
}));
$('#task-key-filter').addEventListener('change', e => { state.taskKey = e.target.value; loadTasks(1); });
$('#task-kw').addEventListener('input', e => { state.taskKw = e.target.value.trim(); clearTimeout(window.__kwT); window.__kwT = setTimeout(() => loadTasks(1), 300); });
$('#prev-page-btn').addEventListener('click', () => loadTasks(state.taskPage - 1));
$('#next-page-btn').addEventListener('click', () => loadTasks(state.taskPage + 1));
$('#usage-days').addEventListener('change', e => { state.usageDays = Number(e.target.value); loadUsage(); });

/* 密钥卡片操作 */
$('#new-group-btn').addEventListener('click', () => openGroupDrawer(null));
$('#user-groups-grid').addEventListener('click', async event => {
  const btn = event.target.closest('[data-group-action]');
  if (!btn) return;
  event.stopPropagation();
  const card = btn.closest('[data-group-id]');
  const group = JSON.parse(card.dataset.group || '{}');
  const action = btn.dataset.groupAction;
  if (action === 'copy' && group.invite_url) {
    await navigator.clipboard.writeText(group.invite_url).catch(() => {});
    toast('邀请链接已复制');
  }
  if (action === 'edit') openGroupDrawer(group);
  if (action === 'filter') {
    state.memberGroup = state.memberGroup === group.id ? '' : group.id;
    applyMemberFilter();
    toast(state.memberGroup ? '已筛选：' + group.name : '已显示全部成员');
  }
  if (action === 'toggle') {
    const enabled = btn.getAttribute('aria-checked') !== 'true';
    const result = await postForm('user_group_toggle', { id: group.id, enabled: enabled ? '1' : '0', tab: 'usage' });
    if (result.json && result.json.ok) {
      toast(result.json.msg || (enabled ? '邀请已启用' : '邀请已停用'));
      await refreshMemberRoster();
    } else toast((result.json && result.json.msg) || '状态切换失败');
  }
});
$('#members-table-body').addEventListener('click', async event => {
  const btn = event.target.closest('[data-member-action]');
  if (!btn) return;
  const row = btn.closest('[data-key-id]');
  const key = JSON.parse(row.dataset.key || '{}');
  const action = btn.dataset.memberAction;
  if (action === 'edit') openMemberDrawer(key);
  if (action === 'invite') {
    const r = await postForm('invite_text', { id: key.id });
    if (r.ok) { await navigator.clipboard.writeText(r.text).catch(() => {}); toast('接入话术已复制'); }
  }
  if (action === 'toggle') {
    const r = await postForm('toggle', { id: key.id, tab: 'usage' });
    if (r.json && r.json.ok) { toast(r.json.msg); await refreshMemberRoster(); }
    else toast((r.json && r.json.msg) || '状态切换失败');
  }
});
$('#keys-grid').addEventListener('click', async event => {
  const btn = event.target.closest('[data-action]');
  if (!btn) return;
  const card = btn.closest('.key-card');
  if (!card) return;
  const key = JSON.parse(card.dataset.key || '{}');
  const action = btn.dataset.action;
  if (action === 'key-detail') openKeyDrawer(key);
  if (action === 'key-reveal') { const r = await postForm('key_reveal', { id: key.id }); if (r.json && r.json.key) { await navigator.clipboard.writeText(r.json.key).catch(() => {}); toast('密钥已复制'); } }
  if (action === 'key-invite') { const r = await postForm('invite_text', { id: key.id }); if (r.ok) { await navigator.clipboard.writeText(r.text).catch(() => {}); toast('接入话术已复制'); } }
  if (action === 'key-toggle') {
    const r = await postForm('toggle', { id: key.id, tab: 'usage' });
    if (r.json && r.json.ok) { replaceKeyCards(r.json); toast(r.json.msg); }
    else toast((r.json && r.json.msg) || '状态切换失败');
  }
});
/* ---------------- 初始化 ---------------- */
(function init() {
  const hash = (location.hash || '').replace('#', '');
  const queryTab = new URLSearchParams(location.search).get('tab') || '';
  const active = normalizeTab(hash || queryTab || 'board');
  switchTab(active, false);
  const url = new URL(location.href);
  url.searchParams.set('tab', active);
  url.hash = active;
  history.replaceState(null, '', url.pathname + url.search + url.hash);
  renderBoard();
  syncPoolFilter();
  setUserSub('keys');
  if (state.tab === 'tasks') loadTasks(1);
  const counts = BOOT.counts || {};
  if (counts.tasks != null) $('#badge-tasks').textContent = counts.tasks;
  if (counts.keys != null) $('#badge-keys').textContent = counts.keys;
  if (counts.poolBad != null) $('#badge-pool').textContent = counts.poolBad;
  if (counts.feedback != null) $('#badge-feedback').textContent = counts.feedback;
  setInterval(() => {
    if (state.tab === 'usage' && state.userSub === 'keys') refreshMemberRoster();
  }, 15000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && state.tab === 'usage' && state.userSub === 'keys') refreshMemberRoster();
  });
})();

</script>
</body>
</html>
"""


def _m_esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _form_bool(value, default: bool = False) -> bool:
    if value is None:
        return bool(default)
    text = str(value).strip().lower()
    if not text:
        return False
    if text in ("0", "false", "no", "off", "disabled"):
        return False
    return text in ("1", "true", "yes", "on", "enabled")


def _m_fmt_bytes(n) -> str:
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return "—"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "—"


def _m_fmt_time(ts) -> str:
    try:
        ts = float(ts or 0)
    except (TypeError, ValueError):
        return "—"
    if not ts:
        return "—"
    from datetime import datetime as _dt
    d = _dt.fromtimestamp(ts, SHANGHAI_TZ)
    return d.strftime("%m-%d %H:%M")


def _m_fmt_full_time(ts) -> str:
    try:
        ts = float(ts or 0)
    except (TypeError, ValueError):
        return "—"
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M")


def _m_fmt_clock(ts) -> str:
    try:
        ts = float(ts or 0)
    except (TypeError, ValueError):
        return "—"
    if not ts:
        return "—"
    return datetime.fromtimestamp(ts, SHANGHAI_TZ).strftime("%H:%M")


def _m_relative_time(ts) -> str:
    try:
        delta = max(0.0, time.time() - float(ts or 0))
    except (TypeError, ValueError):
        return ""
    if delta < 60:
        return "不到 1 分钟前"
    if delta < 3600:
        return "%d 分钟前" % int(delta // 60)
    if delta < 86400:
        return "%d 小时前" % int(delta // 3600)
    return "%d 天前" % int(delta // 86400)


def _m_duration(j) -> float | None:
    try:
        t = _duration_seconds(j)
    except Exception:
        t = None
    return t


def _m_pool_state(rec: dict) -> tuple[str, str, str]:
    """Map one account to the six user-facing pool states."""
    state = str(rec.get("state") or "stale")
    mapping = {
        "healthy": ("healthy", "正常", "st-ok"),
        "cooling": ("cooling", "冷却中", "st-warn"),
        "recovering": ("recovering", "自动重登中", "st-run"),
        "suspect_dead": ("suspect_dead", "登录失效", "st-err"),
        "stale": ("stale", "未检测", "st-wait"),
        "disabled": ("disabled", "人工停用", "st-mute"),
    }
    return mapping.get(state, mapping["stale"])


def _m_pool_rate(rec: dict) -> str:
    state, _label, _cls = _m_pool_state(rec)
    if state == "suspect_dead":
        return "失效"
    if state == "disabled":
        return "停用"
    if state == "recovering":
        return "重登中"
    if state == "stale":
        return "—"
    ok_total = max(0, int(rec.get("ok_total") or 0))
    fail_total = max(0, int(rec.get("fail_total") or 0))
    attempts = ok_total + fail_total
    if attempts:
        return "%d%%" % round(ok_total * 100.0 / attempts)
    score = max(0.0, min(100.0, float(rec.get("health_score") or 0.0)))
    return "%d%%" % round(score)


def _m_pool_counts(pool: list[dict]) -> dict:
    counts = {
        "all": len(pool), "healthy": 0, "cooling": 0, "recovering": 0,
        "suspect_dead": 0, "stale": 0, "disabled": 0,
    }
    for rec in pool:
        key, _label, _cls = _m_pool_state(rec)
        counts[key] = counts.get(key, 0) + 1
    return counts


def _user_group_views() -> list[dict]:
    from image2_bampiao import gateway

    groups = gateway.list_user_groups(_admin_cfg())
    keys = _registered_keys(_list_keys())
    counts: dict[str, int] = {}
    for key in keys:
        group_id = str(key.get("user_group_id") or "free")
        counts[group_id] = counts.get(group_id, 0) + 1
    result = []
    for group in groups:
        item = dict(group)
        item["member_count"] = counts.get(group["id"], 0)
        if group.get("invite_code"):
            item["invite_url"] = (
                PUBLIC_BASE.rstrip("/") + "/bp/?"
                + urllib.parse.urlencode({"invite": group.get("invite_code")})
            )
        elif group.get("is_default"):
            item["invite_url"] = PUBLIC_BASE.rstrip("/") + "/bp/"
        else:
            item["invite_url"] = ""
        result.append(item)
    return result


def _m_render_user_groups(groups: list[dict]) -> str:
    cards = []
    for group in groups:
        group_json = json.dumps(group, ensure_ascii=False)
        invite = str(group.get("invite_url") or "")
        invite_text = invite if len(invite) <= 54 else invite[:48] + "…" + invite[-6:]
        enabled = bool(group.get("enabled", True))
        group_id = str(group.get("id") or "")
        group_name = str(group.get("name") or "")
        cards.append(
            '<article class="group-card %s" data-group-id="%s" data-group="%s">'
            '<button class="group-card-filter" type="button" data-group-action="filter" aria-label="筛选%s成员" aria-pressed="false"></button>'
            '<div class="group-card-content">'
            '<div class="group-card-top"><b>%s</b><div class="group-card-tools">'
            '<button class="switch-control %s" type="button" data-group-action="toggle" role="switch" aria-checked="%s" aria-label="%s"><span></span></button>'
            '<button class="member-icon-btn" type="button" data-group-action="edit" aria-label="编辑用户组" title="编辑用户组">%s</button>'
            '</div></div>'
            '<div class="group-card-stats"><span>成员 <b class="num">%d</b></span><span>每日 <b>%s</b></span><span>并发 <b>%s</b></span></div>'
            '%s</div></article>' % (
                "" if enabled else "is-disabled",
                _m_esc(group_id),
                _m_esc(group_json),
                _m_esc(group_name),
                _m_esc(group_name),
                "is-on" if enabled else "",
                "true" if enabled else "false",
                "停用邀请" if enabled else "启用邀请",
                '' + _EDIT_ICON_SVG + '',
                int(group.get("member_count") or 0),
                "不限" if int(group.get("daily_limit") or 0) <= 0 else "%d 张" % int(group["daily_limit"]),
                "不限" if int(group.get("concurrency") or 0) <= 0 else str(int(group["concurrency"])),
                '<button class="group-link" type="button" data-group-action="copy" title="%s" %s>%s</button>' % (
                    _m_esc(invite),
                    "" if invite else "disabled",
                    _m_esc(invite_text or "暂无邀请链接"),
                ),
            )
        )
    return "".join(cards) or '<div class="empty-hint">暂无用户组</div>'


def _m_render_members(keys: list[dict], usage: dict, groups: list[dict]) -> str:
    group_names = {group["id"]: group["name"] for group in groups}
    rows = []
    for key in sorted(_registered_keys(keys), key=lambda item: (str(item.get("zhulin_nickname") or item.get("name") or ""), str(item.get("id") or ""))):
        kid = str(key.get("id") or "")
        used = usage.get(kid) or {}
        bound = bool(str(key.get("zhulin_user_id") or "").strip())
        api_name = str(key.get("name") or "").strip()
        nickname = str(key.get("zhulin_nickname") or api_name or "API 用户")
        avatar = str(key.get("zhulin_avatar") or "")
        group_id = str(key.get("user_group_id") or "free")
        enabled = bool(key.get("enabled", True))
        note = str(key.get("note") or "").strip()
        note_text = note or (api_name if not bound else "—")
        source_label = "微信" if bound else "API"
        registered_at = _m_fmt_full_time(key.get("created_at"))
        total_count = int(used.get("total") or 0)
        key_json = json.dumps({
            "id": kid,
            "name": api_name,
            "daily_limit": int(key.get("daily_limit") or 0),
            "concurrency": int(key.get("concurrency") or 0),
            "groups": list(key.get("groups") or ["free"]),
            "accounts": list(key.get("accounts") or []),
            "enabled": enabled,
            "user_group_id": group_id,
            "zhulin_user_id": str(key.get("zhulin_user_id") or ""),
            "zhulin_nickname": str(key.get("zhulin_nickname") or ""),
            "zhulin_avatar": avatar,
            "note": str(key.get("note") or ""),
            "custom_quota": bool(key.get("custom_quota")),
        }, ensure_ascii=False)
        initial = html.escape(nickname[:1] or "半")
        avatar_html = (
            '<img src="%s" alt="">' % _m_esc(avatar)
            if avatar else '<span>%s</span>' % initial
        )
        rows.append(
            '<tr data-member-group="%s" data-key-id="%s" data-key="%s">'
            '<td data-label="成员"><div class="member-cell"><span class="member-avatar">%s</span><div class="member-main"><b>%s</b><span class="member-source %s">%s</span></div></div></td>'
            '<td data-label="注册时间" class="nowrap">%s</td><td data-label="总计" class="num" title="历史总生图数量">%d</td>'
            '<td data-label="备注">%s</td><td data-label="用户组"><span class="group-tag">%s</span></td>'
            '<td data-label="密钥" class="key-mono">%s</td><td data-label="今日" class="num">%d</td>'
            '<td data-label="每日上限" class="num">%s</td><td data-label="并发" class="num">%s</td>'
            '<td data-label="操作"><div class="member-actions">'
            '<button class="mini-btn" type="button" data-member-action="invite">话术</button>'
            '<button class="member-icon-btn" type="button" data-member-action="edit" aria-label="编辑成员" title="编辑成员">%s</button>'
            '<button class="switch-control %s" type="button" data-member-action="toggle" role="switch" aria-checked="%s" aria-label="%s"><span></span></button>'
            '</div></td></tr>' % (
                _m_esc(group_id), _m_esc(kid), _m_esc(key_json), avatar_html,
                _m_esc(nickname),
                "is-wechat" if bound else "is-api",
                source_label,
                _m_esc(registered_at),
                total_count,
                _m_esc(note_text),
                _m_esc(group_names.get(group_id, group_id)),
                _m_esc(_mask_key(key.get("key") or "")),
                int(used.get("today") or 0),
                "不限" if int(key.get("daily_limit") or 0) <= 0 else "%d" % int(key["daily_limit"]),
                "不限" if int(key.get("concurrency") or 0) <= 0 else str(int(key["concurrency"])),
                _EDIT_ICON_SVG,
                "is-on" if enabled else "",
                "true" if enabled else "false",
                "停用成员" if enabled else "启用成员",
            )
        )
    return "".join(rows) or '<tr><td colspan="10">暂无成员</td></tr>'


def _member_roster_payload() -> dict:
    keys = _registered_keys(_list_keys())
    usage = task_store.summarize_key_usage(CLOUD_DB)
    groups = _user_group_views()
    return {
        "ok": True,
        "groups": groups,
        "groups_html": _m_render_user_groups(groups),
        "members_html": _m_render_members(keys, usage, groups),
        "keys": [
            {
                "id": str(key.get("id") or ""),
                "name": str(key.get("name") or ""),
                "nickname": str(key.get("zhulin_nickname") or ""),
                "avatar": str(key.get("zhulin_avatar") or ""),
                "user_group_id": str(key.get("user_group_id") or "free"),
                "kind": "wechat" if key.get("zhulin_user_id") else "api",
            }
            for key in keys
        ],
    }


def _m_render_keys(keys: list[dict], usage: dict, pool: list[dict]) -> str:
    keys = _registered_keys(keys)
    if not keys:
        return '<div class="empty-hint">还没有密钥</div>'
    try:
        _used, _global_limit = _global_concurrency()
    except Exception:
        _global_limit = 8
    cards = []
    for k in keys:
        kid = str(k.get("id") or "")
        u = usage.get(kid) or {}
        groups = [g for g in (k.get("groups") or ["free"])]
        accounts = [a for a in (k.get("accounts") or [])]
        data = {
            "id": kid,
            "name": str(k.get("name") or ""),
            "daily_limit": int(k.get("daily_limit") or 0),
            "concurrency": int(k.get("concurrency") or 0),
            "groups": groups,
            "accounts": accounts,
            "enabled": bool(k.get("enabled", True)),
            "user_group_id": str(k.get("user_group_id") or "free"),
            "note": str(k.get("note") or ""),
            "zhulin_user_id": str(k.get("zhulin_user_id") or ""),
            "zhulin_nickname": str(k.get("zhulin_nickname") or ""),
            "zhulin_avatar": str(k.get("zhulin_avatar") or ""),
            "custom_quota": bool(k.get("custom_quota")),
        }
        group_tags = "".join(
            '<span class="group-tag grp-%s">%s</span>' % (g, {"free": "Free", "plus": "Plus", "pro": "Pro"}.get(g, g))
            for g in groups
        )
        enabled = bool(k.get("enabled", True))
        _daily = int(k.get("daily_limit") or 0)
        _conc = int(k.get("concurrency") or 0)
        limit_text = "日上限 %s · 并发 %s" % (
            "不限" if _daily == 0 else ("%d 张" % _daily),
            "单密钥不限（全局 %d）" % _global_limit if _conc == 0 else ("%d（全局 %d）" % (_conc, _global_limit)),
        )
        cards.append(
            '<article class="key-card" data-key-id="%s" data-key-name="%s" data-key="%s">'
            '<div class="key-top"><div><b>%s</b><div class="key-code">%s</div></div>'
            '<span class="status-pill %s">%s</span></div>'
            '<div class="key-tags">%s</div>'
            '<div class="key-metrics"><span>今日 <b class="num">%d</b></span><span>累计 <b class="num">%d</b></span><span>失败 <b class="num">%d</b></span></div>'
            '<div class="key-limits">%s</div>'
            '<div class="key-actions">'
            '<button class="mini-btn" type="button" data-action="key-detail">详情</button>'
            '<button class="mini-btn accent" type="button" data-action="key-reveal">显示/复制密钥</button>'
            '<button class="mini-btn" type="button" data-action="key-invite">复制接入话术</button>'
            '<button class="mini-btn" type="button" data-action="key-toggle">%s</button>'
            '</div></article>'
            % (
                _m_esc(kid),
                _m_esc(k.get("name") or ""),
                _m_esc(json.dumps(data, ensure_ascii=False)),
                _m_esc(k.get("name") or ""),
                _m_esc(_mask_key(k.get("key") or "")),
                "st-ok" if enabled else "st-warn",
                "启用" if enabled else "停用",
                group_tags,
                int(u.get("today") or 0),
                int(u.get("total") or 0),
                int(u.get("fail") or 0),
                _m_esc(limit_text),
                "停用" if enabled else "启用",
            )
        )
    return "".join(cards)


def _m_render_pool(pool: list[dict]) -> str:
    rows = []
    for rec in pool:
        state, label, cls = _m_pool_state(rec)
        quota = rec.get("quota")
        qtxt = "—" if quota is None else ("%s 张" % quota)
        enabled = bool(rec.get("enabled", True))
        plan = str(rec.get("plan") or "")
        health = "%.1f" % float(rec.get("health_score") or 0)
        rate = _m_pool_rate(rec)
        probed_at = float(rec.get("last_probed_at") or 0)
        probed_text = _m_fmt_clock(probed_at)
        last_err = str(rec.get("last_err") or "")
        rows.append(
            '<tr data-id="%s" data-state="%s" data-group="%s" data-name="%s" data-email="%s" '
            'data-2fa="%s" data-health="%s" data-quota="%s" data-probed="%s">'
            '<td data-label="选"><input type="checkbox" name="account_id" value="%s"></td>'
            '<td data-label="账号" class="mono">%s</td>'
            '<td data-label="分组"><span class="group-tag grp-%s">%s</span></td>'
            '<td data-label="状态"><span class="status-pill %s" data-role="state">%s</span></td>'
            '<td data-label="额度" class="num" data-role="quota">%s</td>'
            '<td data-label="可用率" class="num" data-role="rate">%s</td>'
            '<td data-label="上次探测" class="num nowrap" data-role="probed" title="%s">%s</td>'
            '<td data-label="最近使用" class="nowrap">%s</td>'
            '<td data-label="计划">%s</td>'
            '<td data-label="操作"><div class="act-row">'
            '<button class="mini-btn accent" type="button" data-action="probe">检测</button>'
            '<button class="mini-btn" type="button" data-action="toggle">%s</button>'
            '</div></td></tr>'
            % (
                _m_esc(rec.get("id")), state, _m_esc(rec.get("group")), _m_esc(rec.get("name")),
                _m_esc(rec.get("email")), "yes" if rec.get("has_totp") else "no",
                health, quota if quota is not None else 0, probed_at,
                _m_esc(rec.get("id")), _m_esc(rec.get("email")),
                _m_esc(rec.get("group")), {"free": "Free", "plus": "Plus", "pro": "Pro"}.get(rec.get("group"), rec.get("group")),
                cls, label, qtxt, rate, _m_esc(last_err), probed_text,
                _m_fmt_time(rec.get("last_used_at") or 0),
                _m_esc(plan or "—"),
                "停用" if enabled else "启用",
            )
        )
    return "".join(rows) or '<tr><td colspan="10">号池为空</td></tr>'


def _m_render_feedback(rows: list[dict]) -> str:
    out = []
    status_map = {"new": ("新反馈", "st-err"), "seen": ("已查看", "st-warn"), "fixed": ("已修复", "st-ok"), "ignored": ("已忽略", "st-warn")}
    for row in rows:
        label, cls = status_map.get(str(row.get("status")), ("新反馈", "st-err"))
        out.append(
            '<tr data-feedback-id="%s" data-status="%s">'
            '<td data-label="时间" class="nowrap">%s</td>'
            '<td data-label="密钥"><b>%s</b></td>'
            '<td data-label="留言">%s</td>'
            '<td data-label="图" class="num">%d 张</td>'
            '<td data-label="状态"><span class="status-pill %s">%s</span></td>'
            '<td data-label="操作"><button class="mini-btn accent" type="button" data-action="feedback-detail">详情</button>'
            '<button class="mini-btn" type="button" data-action="feedback-pack">复制定位包</button></td></tr>'
            % (
                _m_esc(row.get("id")), _m_esc(row.get("status")), _m_fmt_time(row.get("created_at")),
                _m_esc(row.get("key_name")), _m_esc(row.get("summary")), int(row.get("attachment_count") or row.get("image_count") or 0),
                cls, label,
            )
        )
    return "".join(out) or '<tr><td colspan="6">还没有反馈</td></tr>'


def _m_render_durations(jobs: list[dict]) -> str:
    buckets = [("< 30 秒", 0, 30), ("30~60 秒", 30, 60), ("60~90 秒", 60, 90), ("90~120 秒", 90, 120), ("120 秒+", 120, 10 ** 9)]
    vals = [t for t in (_m_duration(j) for j in jobs) if t is not None]
    total = len(vals) or 1
    out = []
    for label, lo, hi in buckets:
        n = sum(1 for v in vals if lo <= v < hi)
        pct = int(round(n * 100 / total))
        out.append('<div class="dist-row"><span>%s</span><div class="dist-bar"><div class="dist-fill" style="width:%d%%"></div></div><span class="num">%d%%</span></div>' % (label, pct, pct))
    return "".join(out)


def _m_render_reasons(jobs: list[dict]) -> tuple[str, str]:
    reasons = _fail_reasons(jobs)
    total = sum(int(item[1]) for item in reasons) or 1
    colors = ["var(--warn)", "var(--danger)", "var(--purple)", "var(--cyan)"]
    stack = []
    rows = []
    for idx, (label, count, _raw) in enumerate(reasons[:4]):
        pct = int(round(int(count) * 100 / total))
        color = colors[idx % len(colors)]
        stack.append('<div style="width:%d%%;background:%s"></div>' % (pct, color))
        jump = "pool" if ("额度" in label or "账号" in label) else "tasks"
        rows.append('<div class="reason-item" data-goto="%s"><span><i class="legend-dot" style="background:%s"></i>%s</span><strong class="num">%d · %d%%</strong></div>' % (jump, color, _m_esc(label), int(count), pct))
    if not rows:
        stack = ['<div style="width:100%;background:var(--border-strong)"></div>']
        rows = ['<div class="reason-item"><span>暂无失败</span><strong class="num">0</strong></div>']
    return "".join(stack), "".join(rows)


def _m_render_rank(keys: list[dict], usage: dict) -> str:
    names = {str(k.get("id")): k for k in keys}
    items = []
    for kid, u in usage.items():
        k = names.get(str(kid))
        if not k:
            continue
        today = int(u.get("today") or 0)
        if today <= 0:
            continue
        items.append((
            today,
            str(k.get("name") or "未知密钥"),
            (k.get("groups") or ["free"])[0],
            int(u.get("total") or 0),
            int(u.get("fail") or 0),
            "wechat" if k.get("zhulin_user_id") else "api",
        ))
    items.sort(key=lambda x: -x[0])
    out = []
    for idx, (today, name, group, total, fail, kind) in enumerate(items[:5], 1):
        rate = int(round((total - fail) * 100 / total)) if total else 0
        out.append('<div class="rank-item"><span class="rank-no">%d</span><div><b>%s</b> <span class="member-source %s">%s</span> <span class="group-tag grp-%s">%s</span></div><span class="num">%d 张 · <b style="color:var(--accent-bright)">%d%%</b></span></div>'
                   % (idx, _m_esc(name), "is-wechat" if kind == "wechat" else "is-api", "微信" if kind == "wechat" else "API", _m_esc(group), {"free": "Free", "plus": "Plus", "pro": "Pro"}.get(group, group), today, rate))
    return "".join(out) or '<div class="empty-hint">今天还没有出图</div>'


def _m_collect() -> dict:
    keys = _registered_keys(_list_keys())
    usage = task_store.summarize_key_usage(CLOUD_DB)
    try:
        pool = _pool_state()
    except Exception:
        pool = []
    today = _cloud_today_summary() or {"tasks": 0, "imgs": 0, "succ": 0, "fail": 0, "running": 0, "rate": "—"}
    jobs = _recent_jobs(0)
    # 近 7 天趋势
    rows7 = task_store.list_daily_usage(CLOUD_DB, days=7)
    by_date = {}
    for row in rows7:
        d = str(row.get("date") or "")
        slot = by_date.setdefault(d, {"ok": 0, "fail": 0})
        slot["ok"] += int(row.get("ok_count") or 0)
        slot["fail"] += int(row.get("fail_count") or 0)
    from datetime import date as _date, timedelta as _td
    today_date = datetime.now(SHANGHAI_TZ).date()
    trend = []
    for offset in range(6, -1, -1):
        day = today_date - _td(days=offset)
        key = day.isoformat()
        slot = by_date.get(key, {"ok": 0, "fail": 0})
        denom = slot["ok"] + slot["fail"]
        trend.append({
            "date": day.strftime("%m-%d"),
            "ok": slot["ok"],
            "fail": slot["fail"],
            "rate": round(slot["ok"] * 100.0 / denom, 1) if denom else 0,
        })
    counts = _m_pool_counts(pool)
    donut = [
        {"key": "healthy", "label": "正常", "count": counts["healthy"], "color": "var(--accent)"},
        {"key": "cooling", "label": "冷却中", "count": counts["cooling"], "color": "var(--cyan)"},
        {"key": "recovering", "label": "自动重登中", "count": counts["recovering"], "color": "var(--warn)"},
        {"key": "suspect_dead", "label": "登录失效", "count": counts["suspect_dead"], "color": "var(--danger)"},
        {"key": "stale", "label": "未检测", "count": counts["stale"], "color": "var(--purple)"},
        {"key": "disabled", "label": "人工停用", "count": counts["disabled"], "color": "var(--text-3)"},
    ]
    durs = [t for t in (_m_duration(j) for j in jobs) if t is not None]
    avg = sum(durs) / len(durs) if durs else 0
    p95 = sorted(durs)[max(0, int(len(durs) * 0.95) - 1)] if durs else 0
    latest = next((j for j in jobs if j.get("status") in ("ok", "done")), None)
    latest_text = "—"
    if latest:
        finished = float(latest.get("finished") or 0)
        latest_text = "%s 完成（%s） · %s · 用时 %s" % (
            _m_fmt_clock(finished),
            _m_relative_time(finished),
            latest.get("who") or "—",
            _fmt_duration_short(finished - latest.get("created", 0)),
        )
    status = _system_status_payload()
    feedback = _feedback_page_rows()
    remaining = sum(
        int(p.get("quota"))
        for p in pool
        if p.get("enabled", True)
        and p.get("state") in ("healthy", "cooling")
        and p.get("quota") is not None
    )
    probe_status = _probe_status_payload()
    probe_at = float(probe_status.get("finished_at") or probe_status.get("started_at") or 0)
    if probe_status.get("running"):
        last_probe_text = "运行中 %d / %d" % (
            int(probe_status.get("done") or 0),
            int(probe_status.get("total") or 0),
        )
    elif probe_at:
        last_probe_text = "%s · %d 个" % (_m_fmt_clock(probe_at), int(probe_status.get("total") or 0))
    else:
        last_probe_text = "—"
    reason_stack, reason_rows = _m_render_reasons(jobs)
    return {
        "keys": keys, "usage": usage, "pool": pool, "today": today, "jobs": jobs,
        "trend": trend, "counts": counts, "donut": donut, "avg": avg, "p95": p95,
        "latest_text": latest_text, "status": status, "feedback": feedback,
        "pool_remaining": remaining,
        "last_probe_text": last_probe_text,
        "reason_stack": reason_stack, "reason_rows": reason_rows,
    }


def _fmt_duration_short(seconds) -> str:
    try:
        s = float(seconds or 0)
    except (TypeError, ValueError):
        return "—"
    if s < 60:
        return "%d 秒" % round(s)
    return "%d 分 %02d 秒" % (int(s // 60), int(round(s % 60)))


def _m_render_concurrency(conc: dict) -> str:
    used = int(conc.get("used") or 0)
    limit = max(1, int(conc.get("limit") or 1))
    slots = list(conc.get("slots") or [])
    if len(slots) != limit:
        slots = [index < used for index in range(limit)]
    slot_html = "".join(
        '<i class="slot-cell%s"></i>' % (" busy" if busy else "")
        for busy in slots
    )
    running = list(conc.get("running") or [])
    queued = list(conc.get("queued") or [])
    running_html = "".join(
        '<div class="sys-task"><div><b>%s</b> · %d 张</div><span class="mono">%s · %s</span></div>'
        % (
            _m_esc(item.get("key_name") or "未命名密钥"),
            int(item.get("n") or 1),
            _m_esc(item.get("account") or "等待分配"),
            _fmt_duration_short(item.get("elapsed_s") or 0),
        )
        for item in running
    ) or '<div class="empty-hint">当前无运行任务</div>'
    queued_html = "".join(
        '<div class="sys-task"><div><b>%s</b> · %d 张</div><span>第 %d 位 · %s</span></div>'
        % (
            _m_esc(item.get("key_name") or "未命名密钥"),
            int(item.get("n") or 1),
            int(item.get("position") or 0),
            _fmt_duration_short(item.get("waiting_s") or 0),
        )
        for item in queued
    ) or '<div class="empty-hint">当前无排队任务</div>'
    return (
        '<div class="sys-head"><b>并发与排队详情</b><span class="sys-tag">公平轮转排队</span><button class="sys-close" type="button" data-sys-close aria-label="关闭">×</button></div>'
        '<div class="sys-row"><span>全局槽位</span><b class="num">%d / %d 占用</b></div>'
        '<div class="sys-row"><span>排队等待</span><b class="num">%d 笔</b></div>'
        '<div class="slot-bar">%s</div>'
        '<div class="sys-label"><span>正在运行（%d）</span><span>占用号 / 耗时</span></div>%s'
        '<div class="sys-label"><span>排队中（%d）</span><span>当前顺位</span></div>%s'
        % (used, limit, len(queued), slot_html, len(running), running_html, len(queued), queued_html)
    )


def _m_render_disk(status: dict, cleanup_text: str) -> str:
    disk = status.get("disk") or {}
    storage = status.get("storage") or {}
    total = float(disk.get("total") or 0)
    free = float(disk.get("free") or 0)
    free_ratio = disk.get("free_ratio")
    used_ratio = max(0.0, min(100.0, 100.0 - float(free_ratio or 0)))
    bp_ratio = max(0.0, min(used_ratio, float(storage.get("total") or 0) * 100.0 / total)) if total else 0.0
    other_ratio = max(0.0, used_ratio - bp_ratio)
    return (
        '<div class="sys-head"><b>服务器存储明细</b><span class="sys-tag">可用 %s%%</span><button class="sys-close" type="button" data-sys-close aria-label="关闭">×</button></div>'
        '<div class="disk-bar"><i class="disk-used-other" style="width:%.2f%%"></i><i class="disk-used-bp" style="width:%.2f%%"></i></div>'
        '<div class="sys-row"><span>系统总容量</span><b class="num">%s</b></div>'
        '<div class="sys-row"><span>当前剩余可用</span><b class="num">%s</b></div>'
        '<div class="sys-label"><span>半瓢目录总占用</span><strong class="num">%s</strong></div>'
        '<div class="sys-row"><span>7 天生图缓存</span><span class="num">%s</span></div>'
        '<div class="sys-row"><span>数据库与状态</span><span class="num">%s</span></div>'
        '<div class="sys-row"><span>归档账号备份</span><span class="num">%s</span></div>'
        '<div class="sys-row"><span>最近自动清理</span><span>%s</span></div>'
        % (
            "%s" % ("—" if free_ratio is None else "%.1f" % float(free_ratio)),
            other_ratio,
            bp_ratio,
            _m_fmt_bytes(total),
            _m_fmt_bytes(free),
            _m_fmt_bytes(storage.get("total") or 0),
            _m_fmt_bytes(storage.get("cloud_images") or 0),
            _m_fmt_bytes(storage.get("databases") or 0),
            _m_fmt_bytes(storage.get("archives") or 0),
            cleanup_text,
        )
    )


def _manage_render(msg: str = "", msg_kind: str = "ok", csrf_token: str = "") -> str:
    data = _m_collect()
    user_groups = _user_group_views()
    try:
        from image2_bampiao import __version__ as _version
    except Exception:
        _version = "unknown"
    today = data["today"]
    counts = data["counts"]
    status = data["status"] or {}
    try:
        rate = str(today.get("rate") or "—").replace("%", "")
    except Exception:
        rate = "—"
    disk = status.get("disk") or {}
    cleanup = status.get("last_cleanup") or {}
    cleanup_text = "—"
    if cleanup:
        cleanup_text = "%s · 删 %s 个" % (_m_fmt_time(cleanup.get("at")), cleanup.get("deleted_files", 0))
    conc = status.get("concurrency") or {}
    conc_text = "%s / %s" % (conc.get("used", 0), conc.get("limit", 0))
    disk_free_text = _m_fmt_bytes(disk.get("free") or 0)
    boot = {
        "csrf": csrf_token,
        "trend": data["trend"],
        "donut": data["donut"],
        "accounts": [
            {"id": p.get("id"), "name": p.get("name"), "group": p.get("group")}
            for p in data["pool"] if p.get("group") in ("plus", "pro")
        ],
        "keys": [
            {
                "id": k.get("id"),
                "name": k.get("name"),
                "nickname": k.get("zhulin_nickname") or "",
                "avatar": k.get("zhulin_avatar") or "",
                "user_group_id": k.get("user_group_id") or "free",
                "kind": "wechat" if k.get("zhulin_user_id") else "api",
            }
            for k in data["keys"]
        ],
        "groups": user_groups,
        "counts": {
            "tasks": today.get("tasks", 0),
            "keys": len(data["keys"]),
            "poolBad": counts["recovering"] + counts["suspect_dead"] + counts["stale"],
            "feedback": sum(1 for f in data["feedback"] if str(f.get("status")) == "new"),
        },
    }
    replacements = {
        "__VERSION__": _m_esc(_version),
        "__IMG_MB__": _m_esc(_m_fmt_bytes(status.get("images_bytes") or 0)),
        "__LAST_CLEAN__": _m_esc(cleanup_text),
        "__CONC__": _m_esc(conc_text),
        "__DISK__": _m_esc(("%s%%" % disk.get("free_ratio")) if disk.get("free_ratio") is not None else "—"),
        "__DISK_FREE__": _m_esc(disk_free_text),
        "__CONC_POPOVER__": _m_render_concurrency(conc),
        "__DISK_POPOVER__": _m_render_disk(status, cleanup_text),
        "__TODAY_TASKS__": _m_esc(today.get("tasks", 0)),
        "__TODAY_IMGS__": _m_esc(today.get("imgs", 0)),
        "__TODAY_SUCC__": _m_esc(today.get("succ", 0)),
        "__TODAY_FAIL__": _m_esc(today.get("fail", 0)),
        "__TODAY_RATE__": _m_esc(rate),
        "__RUNNING__": _m_esc(today.get("running", 0)),
        "__POOL_AVAIL__": _m_esc(counts["healthy"]),
        "__POOL_TOTAL__": _m_esc(counts["all"]),
        "__POOL_COOL__": _m_esc(counts["cooling"]),
        "__POOL_RECOVERING__": _m_esc(counts["recovering"]),
        "__POOL_SUSPECT__": _m_esc(counts["suspect_dead"]),
        "__POOL_STALE__": _m_esc(counts["stale"]),
        "__POOL_DISABLED__": _m_esc(counts["disabled"]),
        "__AVG_SEC__": _m_esc("%.0f" % data["avg"]),
        "__P95_SEC__": _m_esc("%.0f" % data["p95"]),
        "__LATEST_DONE__": _m_esc(data["latest_text"]),
        "__POOL_REMAINING__": _m_esc("%d 次" % int(data["pool_remaining"])),
        "__LAST_BATCH_PROBE__": _m_esc(data["last_probe_text"]),
        "__DURATION_ROWS__": _m_render_durations(data["jobs"]),
        "__REASON_STACK__": data["reason_stack"],
        "__REASON_ROWS__": data["reason_rows"],
        "__RANK_ROWS__": _m_render_rank(data["keys"], data["usage"]),
        "__KEYS_HTML__": _m_render_keys(data["keys"], data["usage"], data["pool"]),
        "__USER_GROUPS_HTML__": _m_render_user_groups(user_groups),
        "__MEMBERS_HTML__": _m_render_members(data["keys"], data["usage"], user_groups),
        "__POOL_HTML__": _m_render_pool(data["pool"]),
        "__FEEDBACK_HTML__": _m_render_feedback(data["feedback"]),
        "__TASK_KEY_OPTIONS__": "".join(
            '<option value="%s">%s%s</option>' % (
                _m_esc(k.get("id")),
                _m_esc(k.get("name") or "未命名"),
                "（API）" if not k.get("zhulin_user_id") else "",
            )
            for k in data["keys"]
        ),
        "__MSG__": _m_esc(msg),
        "__MSG_KIND_LABEL__": {"ok": "已完成", "err": "出错了", "warn": "需注意"}.get(msg_kind, "提示"),
        "__BANNER_HIDDEN__": "" if msg else "hidden",
        "__CSRF__": _m_esc(csrf_token),
        "__BOOT_JSON__": json.dumps(boot, ensure_ascii=False).replace("</", "<\\/"),
    }
    page = MANAGE_TEMPLATE
    for key, value in replacements.items():
        page = page.replace(key, str(value))
    # 表单里的 CSRF 占位（服务器端渲染的卡片/表格）
    page = page.replace("__CSRF_TOKEN__", _m_esc(csrf_token))
    return page


def _page(msg: str = "", msg_kind: str = "ok", csrf_token: str = "") -> str:
    return _manage_render(msg, msg_kind, csrf_token)

def _strip_prefix(path: str) -> str:
    """nginx 反代保留 /bampiao-manage 前缀，这里剥掉，统一按根路径处理。"""
    for pre in ("/bampiao-manage", "/bampiao-manage/"):
        if path == pre:
            return "/"
        if path.startswith(pre):
            return path[len("/bampiao-manage"):]
    return path


def _canonical_tab(value: str) -> str:
    tab = str(value or "").strip().lower()
    if tab == "keys":
        tab = "usage"
    return tab if tab in ("board", "tasks", "usage", "pool", "feedback") else "board"


def _login_page(message: str = "", *, status: int = 200) -> tuple[int, str]:
    notice = (
        "<p class=notice role=alert>%s</p>" % html.escape(message)
        if message
        else ""
    )
    return status, """<!doctype html>
<html lang=zh><head><meta charset=utf-8>
<meta name=viewport content='width=device-width,initial-scale=1'>
<title>半瓢 · 管理登录</title>
<link rel=icon href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Ccircle cx='32' cy='32' r='30' fill='%2316a36a'/%3E%3Cpath d='M20 40c8-18 19-22 28-18-1 10-9 20-24 24z' fill='white'/%3E%3C/svg%3E">
<style>
:root{--bg:#f4f6f9;--surface:#fff;--border:#e1e5eb;--text:#1f2329;--muted:#6b7280;--primary:#2563eb;--err:#b42318;--errbg:#fff1f0}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--text);font:14.5px/1.6 -apple-system,'Segoe UI','Microsoft YaHei',system-ui,sans-serif;padding:24px}
.card{width:min(390px,100%);background:var(--surface);border:1px solid var(--border);border-radius:16px;padding:28px;box-shadow:0 16px 44px rgba(16,24,40,.08)}
.mark{width:42px;height:42px;border-radius:12px;background:#edf2ff;color:var(--primary);display:grid;place-items:center;font-weight:750;font-size:18px;margin-bottom:18px}
h1{font-size:22px;line-height:1.3;margin:0 0 6px}.hint,.notice{font-size:13px;color:var(--muted);margin:0 0 20px}.notice{color:var(--err);background:var(--errbg);border-radius:9px;padding:9px 11px}
label{display:block;font-size:13px;font-weight:600;margin-bottom:7px}input{width:100%;height:44px;border:1px solid #cfd5df;border-radius:10px;padding:0 12px;font:inherit;outline:none}
input:focus{border-color:var(--primary);box-shadow:0 0 0 3px rgba(37,99,235,.12)}button{width:100%;height:44px;margin-top:14px;border:0;border-radius:10px;background:var(--primary);color:#fff;font:600 14.5px inherit;cursor:pointer}button:focus-visible{outline:2px solid #1d4ed8;outline-offset:2px}
.foot{font-size:12px;color:var(--muted);text-align:center;margin-top:18px}
</style></head><body><main class=card>
<div class=mark>半</div><h1>管理台登录</h1>__NOTICE__
<form method=post action='/bampiao-manage/login'>
<label for=password>管理口令</label>
<input id=password name=password type=password autocomplete=current-password required autofocus>
<button type=submit>进入管理台</button>
</form><p class=foot>会话有效期 7 天，可随时退出。</p>
</main></body></html>""".replace("__NOTICE__", notice)

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _cookie_token(self) -> str:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return ""
        try:
            jar = SimpleCookie()
            jar.load(raw)
            morsel = jar.get(ADMIN_COOKIE)
            return morsel.value if morsel is not None else ""
        except Exception:
            return ""

    def _admin_nonce(self) -> str:
        nonce = _session_nonce(self._cookie_token())
        if nonce and _session_revoked(nonce):
            return ""
        return nonce

    def _csrf(self) -> str:
        nonce = self._admin_nonce()
        return _csrf_token(nonce) if nonce else ""

    def _origin_ok(self) -> bool:
        supplied = self.headers.get("Origin", "").strip()
        if not supplied:
            return False
        try:
            got = urllib.parse.urlsplit(supplied)
            expected = urllib.parse.urlsplit(PUBLIC_BASE.rstrip("/"))
        except ValueError:
            return False
        return bool(
            got.scheme
            and got.netloc
            and got.scheme.lower() == expected.scheme.lower()
            and got.netloc.lower() == expected.netloc.lower()
        )

    def _csrf_ok(self, form: dict) -> bool:
        supplied = (
            self.headers.get("X-CSRF-Token", "")
            or (form.get("_csrf") or [""])[0]
        )
        expected = self._csrf()
        return bool(
            supplied
            and expected
            and self._origin_ok()
            and hmac.compare_digest(supplied, expected)
        )

    def _wants_json(self, form: dict) -> bool:
        accept = self.headers.get("Accept", "").lower()
        marker = (form.get("_json") or [""])[0]
        return "application/json" in accept or marker == "1"

    def _client_ip(self) -> str:
        remote = str(self.client_address[0])
        if remote in ("127.0.0.1", "::1"):
            forwarded = self.headers.get("X-Real-IP", "").strip()
            if forwarded and len(forwarded) <= 64:
                return forwarded
        return remote

    def _login_lock_remaining(self, now: float | None = None) -> int:
        current = time.time() if now is None else now
        ip = self._client_ip()
        with _LOGIN_ATTEMPTS_LOCK:
            entry = _LOGIN_ATTEMPTS.get(ip)
            if not entry:
                return 0
            locked_until = float(entry.get("locked_until", 0))
            if locked_until > current:
                return max(1, int(locked_until - current + 0.999))
            if locked_until or current - float(entry.get("last", 0)) > LOGIN_LOCK_SECONDS:
                _LOGIN_ATTEMPTS.pop(ip, None)
            return 0

    def _note_login_failure(self, now: float | None = None) -> int:
        current = time.time() if now is None else now
        ip = self._client_ip()
        with _LOGIN_ATTEMPTS_LOCK:
            entry = _LOGIN_ATTEMPTS.get(ip) or {"failures": 0, "last": current}
            if current - float(entry.get("last", current)) > LOGIN_LOCK_SECONDS:
                entry["failures"] = 0
            entry["failures"] = int(entry.get("failures", 0)) + 1
            entry["last"] = current
            if entry["failures"] >= LOGIN_MAX_FAILURES:
                entry["locked_until"] = current + LOGIN_LOCK_SECONDS
            _LOGIN_ATTEMPTS[ip] = entry
            locked_until = float(entry.get("locked_until", 0))
            return max(0, int(locked_until - current + 0.999))

    def _note_login_success(self) -> None:
        with _LOGIN_ATTEMPTS_LOCK:
            _LOGIN_ATTEMPTS.pop(self._client_ip(), None)

    def _read_form(self) -> dict:
        try:
            length = max(0, int(self.headers.get("Content-Length") or 0))
        except ValueError:
            length = 0
        if length > 2 * 1024 * 1024:
            raise ValueError("request body too large")
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        return urllib.parse.parse_qs(raw, keep_blank_values=True)

    def _redirect(
        self,
        location: str,
        *,
        cookie_token: str | None = None,
        clear_cookie: bool = False,
    ) -> None:
        self.send_response(302 if cookie_token else 303)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        if cookie_token:
            self.send_header(
                "Set-Cookie",
                "%s=%s; Path=/bampiao-manage; Max-Age=%d; HttpOnly; "
                "Secure; SameSite=Lax"
                % (ADMIN_COOKIE, cookie_token, SESSION_TTL),
            )
        if clear_cookie:
            self.send_header(
                "Set-Cookie",
                "%s=; Path=/bampiao-manage; Max-Age=0; Expires=Thu, "
                "01 Jan 1970 00:00:00 GMT; HttpOnly; Secure; SameSite=Lax"
                % ADMIN_COOKIE,
            )
        self.end_headers()

    def _send_login(self, message: str = "", status: int = 200) -> None:
        code, page = _login_page(message, status=status)
        self._send(code, page)

    def _send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(str(key), str(value))
        self.end_headers()
        try:
            self.wfile.write(b)
        except Exception:
            pass

    def _send_img(self, rel: str, thumb: bool = False):
        # 防目录穿越。根为 DATA（云端图片在 DATA/cloud_images/...；旧桌面图在 DATA/jobs/...，两者都在 DATA 下）。
        rel = rel.replace("..", "").replace("\\", "/").lstrip("/")
        p = (DATA / rel).resolve()
        try:
            if not str(p).startswith(str(DATA.resolve())):
                return self._send(403, "no")
        except Exception:
            return self._send(403, "no")
        if not p.is_file():
            return self._send(404, "no img")
        data = p.read_bytes()
        ctype = "image/png"
        if p.suffix.lower() == ".gif":
            ctype = "image/gif"
        if thumb:
            # 缩略图：缩小到 320px，显著降带宽（服务器无 PIL 则退回原图）
            try:
                from PIL import Image
                import io
                im = Image.open(io.BytesIO(data)).convert("RGB")
                im.thumbnail((320, 320))
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=80, optimize=True)
                data = buf.getvalue()
                ctype = "image/jpeg"
            except Exception:
                pass
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=3600")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def do_GET(self):
        p = urllib.parse.urlparse(self.path)
        path = _strip_prefix(p.path)
        q = urllib.parse.parse_qs(p.query)
        if path == "/pending":
            return self._send(404, "not found", "text/plain; charset=utf-8")
        nonce = self._admin_nonce()
        if path in ("/", "/login"):
            legacy = (q.get("k") or [""])[0]
            if legacy:
                remaining = self._login_lock_remaining()
                if remaining:
                    _audit("auth.login_locked", "legacy")
                    minutes = max(1, (remaining + 59) // 60)
                    return self._send_login(
                        "尝试次数过多，请 %d 分钟后再试。" % minutes,
                        429,
                    )
                if ADMIN_KEY and hmac.compare_digest(legacy, ADMIN_KEY):
                    self._note_login_success()
                    _audit("auth.legacy_login", "admin")
                    return self._redirect(
                        "/bampiao-manage/",
                        cookie_token=_new_session(),
                    )
                remaining = self._note_login_failure()
                _audit("auth.login_failed", "legacy")
                if remaining:
                    minutes = max(1, (remaining + 59) // 60)
                    return self._send_login(
                        "尝试次数过多，请 %d 分钟后再试。" % minutes,
                        429,
                    )
                return self._send_login("口令不正确", 401)
            if not nonce:
                return self._send_login()
            if path == "/login":
                return self._redirect("/bampiao-manage/")
        elif not nonce:
            return self._send(
                401,
                json.dumps({"error": "login_required"}, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path == "/tasks":
            try:
                payload = _list_cloud_tasks(q)
            except ValueError as exc:
                return self._send(
                    400,
                    json.dumps({"error": str(exc)}, ensure_ascii=False),
                    "application/json; charset=utf-8",
                )
            return self._send(
                200,
                json.dumps(payload, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path == "/user_groups":
            groups = _user_group_views()
            return self._send(
                200,
                json.dumps({"ok": True, "groups": groups}, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path == "/roster":
            return self._send(
                200,
                json.dumps(_member_roster_payload(), ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path == "/phone_codes":
            try:
                items = _list_phone_codes()
            except RuntimeError as exc:
                _audit("phone_code.list_failed", "list")
                return self._send(
                    200,
                    json.dumps({"ok": False, "msg": str(exc)}, ensure_ascii=False),
                    "application/json; charset=utf-8",
                )
            _audit("phone_code.list", str(len(items)))
            return self._send(
                200,
                json.dumps({"ok": True, "items": items}, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path == "/pool_export":
            state = str((q.get("state") or ["suspect_dead"])[0] or "")
            if state not in ("all", "healthy", "cooling", "recovering", "suspect_dead", "stale", "disabled"):
                return self._send(400, "bad state", "text/plain; charset=utf-8")
            body = _export_pool_emails(state)
            _audit("pool.export", state)
            return self._send(
                200,
                body,
                "text/plain; charset=utf-8",
                {"Content-Disposition": 'attachment; filename="bampiao-pool-%s.txt"' % state},
            )
        if path == "/task_detail":
            task_id = (q.get("id") or [""])[0]
            try:
                payload = _task_detail(task_id)
            except KeyError:
                return self._send(
                    404,
                    json.dumps({"error": "任务不存在"}, ensure_ascii=False),
                    "application/json; charset=utf-8",
                )
            return self._send(
                200,
                json.dumps(payload, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path == "/task_image":
            task_id = (q.get("task_id") or [""])[0]
            try:
                idx = int((q.get("idx") or ["0"])[0])
            except ValueError:
                return self._send(400, "bad idx")
            code, data, ctype = _serve_task_image(
                task_id,
                idx,
                thumb=(q.get("thumb") or [""])[0] == "1",
            )
            return self._send(code, data, ctype)
        if path == "/usage":
            try:
                payload = _usage_payload(q)
            except ValueError as exc:
                return self._send(
                    400,
                    json.dumps({"error": str(exc)}, ensure_ascii=False),
                    "application/json; charset=utf-8",
                )
            return self._send(
                200,
                json.dumps(payload, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path == "/system_status":
            return self._send(
                200,
                json.dumps(_system_status_payload(), ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path == "/feedback_detail":
            feedback_id = (q.get("id") or [""])[0]
            try:
                payload = _feedback_detail_payload(feedback_id)
            except KeyError:
                return self._send(
                    404,
                    json.dumps({"error": "反馈不存在"}, ensure_ascii=False),
                    "application/json; charset=utf-8",
                )
            except Exception:
                return self._send(
                    500,
                    json.dumps({"error": "反馈详情读取失败"}, ensure_ascii=False),
                    "application/json; charset=utf-8",
                )
            return self._send(
                200,
                json.dumps(payload, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path in ("/feedback_image", "/feedback_attachment"):
            feedback_id = (q.get("id") or [""])[0]
            try:
                index = int((q.get("idx") or ["0"])[0])
            except ValueError:
                return self._send(400, "bad image index")
            code, data, ctype, filename = _serve_feedback_attachment(feedback_id, index)
            headers = {}
            if not ctype.startswith("image/"):
                headers["Content-Disposition"] = 'attachment; filename="%s"' % filename.replace('"', "")
            return self._send(code, data, ctype, headers=headers)
        if path == "/invite":
            return self._send(
                405,
                "请从会员密钥页点“显示/复制”或“接入话术”。",
                "text/plain; charset=utf-8",
            )
        if path in ("/probe_progress", "/probe_status"):
            return self._send(
                200,
                json.dumps(_probe_status_payload(), ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if path == "/probe_result":
            aid = (q.get("aid") or [""])[0]
            with _PROBE_LOCK:
                view = _PROBE_RESULT.get(aid)
            status = _probe_status_payload()
            running = bool(status.get("running") and status.get("cur") == aid)
            if view and view.get("done"):
                payload = dict(view)
                payload["ok"] = True
                return self._send(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")
            return self._send(200, json.dumps({"ok": False, "running": running}, ensure_ascii=False), "application/json; charset=utf-8")
        if path == "/probe_stop":
            return self._send(
                405,
                json.dumps(
                    {"ok": False, "msg": "停止探测必须使用 POST"},
                    ensure_ascii=False,
                ),
                "application/json; charset=utf-8",
            )
        if (q.get("img") or [""])[0]:
            return self._send_img((q.get("img") or [""])[0], thumb=(q.get("thumb") or [""])[0] == "1")
        if path not in ("", "/"):
            return self._send(404, "not found", "text/plain; charset=utf-8")
        return self._send(
            200,
            _page(
                (q.get("m") or [""])[0],
                (q.get("mk") or ["ok"])[0],
                self._csrf(),
            ),
        )

    def do_POST(self):
        p = urllib.parse.urlparse(self.path)
        path = _strip_prefix(p.path)
        try:
            form = self._read_form()
        except ValueError as exc:
            return self._send(
                413,
                json.dumps({"error": str(exc)}, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        g = lambda name, default="": (form.get(name) or [default])[0]

        if path == "/login":
            remaining = self._login_lock_remaining()
            if remaining:
                _audit("auth.login_locked", "admin")
                minutes = max(1, (remaining + 59) // 60)
                return self._send_login("尝试次数过多，请 %d 分钟后再试。" % minutes, 429)
            supplied = g("password")
            if ADMIN_KEY and hmac.compare_digest(supplied, ADMIN_KEY):
                self._note_login_success()
                _audit("auth.login", "admin")
                return self._redirect(
                    "/bampiao-manage/",
                    cookie_token=_new_session(),
                )
            remaining = self._note_login_failure()
            _audit("auth.login_failed", "admin")
            if remaining:
                minutes = max(1, (remaining + 59) // 60)
                return self._send_login("尝试次数过多，请 %d 分钟后再试。" % minutes, 429)
            return self._send_login("口令不正确", 401)

        if not self._admin_nonce():
            _audit("auth.rejected", path.strip("/") or "root")
            return self._send(
                401,
                json.dumps({"error": "login_required"}, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        if not self._csrf_ok(form):
            _audit("csrf.rejected", path.strip("/") or "root")
            return self._send(
                403,
                json.dumps({"error": "csrf_rejected"}, ensure_ascii=False),
                "application/json; charset=utf-8",
            )

        msg = ""
        tab = _canonical_tab(g("tab") or "board")
        ok = True
        if path == "/logout":
            try:
                _revoke_session(self._admin_nonce())
            except OSError:
                return self._send(
                    503,
                    json.dumps({"error": "logout_unavailable"}, ensure_ascii=False),
                    "application/json; charset=utf-8",
                )
            _audit("auth.logout", "admin")
            return self._redirect("/bampiao-manage/", clear_cookie=True)

        try:
            if path == "/job_fail":
                jid = g("id")
                msg = _fail_job(jid)
                tab = "tasks"
                _audit("job.fail", jid)
            elif path == "/key_reveal":
                ident = g("id")
                record = _key_record(ident)
                if not record:
                    _audit("key.reveal", "missing")
                    return self._send(
                        404,
                        json.dumps({"error": "密钥不存在"}, ensure_ascii=False),
                        "application/json; charset=utf-8",
                    )
                _audit("key.reveal", str(record.get("id") or ""))
                return self._send(
                    200,
                    json.dumps({"key": str(record.get("key") or "")}, ensure_ascii=False),
                    "application/json; charset=utf-8",
                )
            elif path == "/invite_text":
                ident = g("id") or g("name")
                rec = _key_record(ident)
                if not rec:
                    _audit("key.invite_text", "missing")
                    return self._send(404, "密钥不存在", "text/plain; charset=utf-8")
                _audit("key.invite_text", str(rec.get("id") or ""))
                return self._send(200, _invite(rec), "text/plain; charset=utf-8")
            elif path == "/pool_group":
                account_ids = form.get("account_id") or []
                group = g("group")
                if not account_ids:
                    ok = False
                    msg = "请先勾选至少一个账号"
                else:
                    changed = _set_pool_group(account_ids, group)
                    msg = "已把 %d 个账号设为 %s，探测不会再覆盖手动分组" % (
                        changed,
                        {"free": "免费组", "plus": "Plus 组", "pro": "Pro 组"}.get(
                            group,
                            group,
                        ),
                    )
                tab = "pool"
                _audit("pool.set_group", ",".join(account_ids)[:160])
            elif path == "/probe_stop":
                with _PROBE_LOCK:
                    if _PROBE.get("running"):
                        stop_event = _PROBE.get("stop_event")
                        if stop_event is not None:
                            stop_event.set()
                        _PROBE["stop"] = True
                        msg = "正在停止探测…"
                    else:
                        msg = "当前没有在探测"
                _audit("pool.probe_stop", "probe")
                return self._send(
                    200,
                    json.dumps({"ok": True, "msg": msg}, ensure_ascii=False),
                    "application/json; charset=utf-8",
                )
            elif path == "/pool_toggle":
                aid = g("id")
                cur = next((x for x in _pool_state() if x["id"] == aid), None)
                if cur:
                    _set_pool_enabled(aid, not cur["enabled"])
                msg = "号池状态已切换"
                tab = "pool"
                _audit("pool.toggle", aid)
            elif path == "/probe":
                aid = g("id")
                cur = next((x for x in _pool_state() if x["id"] == aid), None)
                if not cur:
                    _audit("pool.probe", aid)
                    return self._send(
                        404,
                        json.dumps({"ok": False, "msg": "没有这个账号"}, ensure_ascii=False),
                        "application/json; charset=utf-8",
                    )

                with _PROBE_LOCK:
                    _PROBE_RESULT.pop(aid, None)

                def _bg_one(rec):
                    global _PROBE
                    with _PROBE_LOCK:
                        _PROBE = {
                            "running": True,
                            "done": 0,
                            "total": 1,
                            "cur": rec.get("name") or rec.get("id", ""),
                            "ok": 0,
                            "fail": 0,
                            "cur_id": rec.get("id", ""),
                            "stop": False,
                            "log": [],
                        }
                    try:
                        result = _probe_one(rec)
                        ok = bool(result.get("ok"))
                    except Exception:
                        ok = False
                    view = _probe_result_view(rec.get("id", ""))
                    view["done"] = True
                    with _PROBE_LOCK:
                        _PROBE_RESULT[rec.get("id", "")] = view
                        _PROBE["done"] = 1
                        _PROBE["ok"] = 1 if ok else 0
                        _PROBE["fail"] = 0 if ok else 1
                        _PROBE["running"] = False
                        _PROBE["cur"] = ""
                        _PROBE["cur_id"] = ""

                threading.Thread(target=_bg_one, args=(cur,), daemon=True).start()
                _audit("pool.probe", aid)
                return self._send(
                    200,
                    json.dumps({"ok": True, "started": True}, ensure_ascii=False),
                    "application/json; charset=utf-8",
                )
            elif path == "/probe_all":
                only = g("only") or "all"
                if only == "unprobed_failed":
                    only = "stale_failed"
                if only not in ("all", "stale_failed", "wake_cooling", "suspect_dead"):
                    ok = False
                    msg = "不支持的扫描范围"
                elif _PROBE.get("running"):
                    msg = "探测正在进行中（%d/%d），请稍候" % (
                        _PROBE.get("done", 0),
                        _PROBE.get("total", 0),
                    )
                else:
                    threading.Thread(target=_probe_all_bg, args=(only,), daemon=True).start()
                    msg = "扫描已开始，进度会自动刷新"
                tab = "pool"
                _audit("pool.probe_all", only or "all")
            elif path == "/pool_probe_selected":
                account_ids = [
                    str(value)
                    for value in (form.get("account_id") or [])
                    if str(value)
                ]
                tab = "pool"
                if not account_ids:
                    ok = False
                    msg = "请先勾选至少一个账号"
                elif _PROBE.get("running"):
                    ok = False
                    msg = "检测正在进行中，请稍候"
                else:
                    threading.Thread(
                        target=_probe_all_bg,
                        kwargs={"account_ids": account_ids},
                        daemon=True,
                    ).start()
                    msg = "已开始检测 %d 个账号" % len(account_ids)
                _audit("pool.probe_selected", str(len(account_ids)))
            elif path == "/pool_enable":
                account_ids = [
                    str(value)
                    for value in (form.get("account_id") or [])
                    if str(value)
                ]
                raw_enabled = str(g("enabled") or "").strip().lower()
                enabled = raw_enabled in ("1", "true", "yes")
                tab = "pool"
                if not account_ids:
                    ok = False
                    msg = "请先勾选至少一个账号"
                elif raw_enabled not in ("1", "0", "true", "false", "yes", "no"):
                    ok = False
                    msg = "启用状态无效"
                else:
                    changed = _set_pool_enabled_many(account_ids, enabled)
                    msg = "已%s %d 个账号" % ("启用" if enabled else "停用", changed)
                _audit(
                    "pool.enable" if enabled else "pool.disable",
                    str(len(account_ids)),
                )
            elif path == "/import_accounts":
                txt = g("text") or ""
                imported = _import_accounts(txt, g("target_group"))
                msg = "导入完成：新建 %d，更新 %d，坏行 %d" % (
                    imported["new"],
                    imported["upd"],
                    imported["bad"],
                )
                tab = "pool"
                _audit("pool.import_accounts", "bulk")
                if imported.get("ids"):
                    threading.Thread(
                        target=_probe_all_bg,
                        args=("all", list(imported["ids"])),
                        daemon=True,
                    ).start()
            elif path == "/pool_delete":
                account_ids = form.get("account_id") or []
                if not account_ids:
                    ok = False
                    msg = "请先勾选至少一个账号"
                else:
                    removed, archive = _delete_pool_accounts(account_ids)
                    msg = "已归档并删除 %d 个账号" % removed
                    tab = "pool"
                    _audit("pool.delete", "%s:%s" % (removed, archive.name if archive else "no-archive"))
            elif path == "/pool_relogin":
                account_ids = form.get("account_id") or []
                queued = _queue_pool_relogin(account_ids)
                msg = "已加入自救队列 %d 个账号" % queued
                tab = "pool"
                _audit("pool.relogin", "%d" % queued)
            elif path == "/user_group_save":
                from image2_bampiao import gateway

                saved = gateway.save_user_group(
                    _admin_cfg(),
                    {
                        "id": g("id"),
                        "name": g("name"),
                        "daily_limit": int(g("daily_limit") or 0),
                        "concurrency": int(g("concurrency") or 0),
                        "pool_groups": form.get("pool_groups") or ["free"],
                        "enabled": _form_bool(g("enabled"), False),
                    },
                )
                msg = "用户组已保存"
                tab = "usage"
                _audit("user_group.save", saved["id"])
            elif path == "/user_group_toggle":
                from image2_bampiao import gateway

                group = gateway.set_user_group_enabled(
                    _admin_cfg(),
                    g("id"),
                    _form_bool(g("enabled"), False),
                )
                msg = "用户组已%s" % ("启用" if group["enabled"] else "停用")
                tab = "usage"
                _audit("user_group.toggle", group["id"])
            elif path == "/member_update":
                from image2_bampiao import gateway

                key_id = g("id")
                record = gateway.update_key_member(
                    _admin_cfg(),
                    key_id,
                    user_group_id=g("user_group_id") or None,
                    note=g("note"),
                    daily_limit=int(g("daily_limit")) if "daily_limit" in form else None,
                    concurrency=int(g("concurrency")) if "concurrency" in form else None,
                )
                if record is None:
                    raise KeyError(key_id)
                msg = "成员配置已保存"
                tab = "usage"
                _audit("member.update", key_id)
            elif path == "/feedback_status":
                from image2_bampiao.cloud import feedback

                feedback_id = g("id")
                status = g("status")
                record = feedback.update_feedback_status(
                    _admin_cfg(),
                    feedback_id,
                    status,
                )
                if record is None:
                    ok = False
                    msg = "反馈不存在"
                else:
                    msg = "反馈状态已保存"
                    tab = "feedback"
                _audit("feedback.status", "%s:%s" % (feedback_id, status))
            else:
                with LOCK:
                    if path == "/add":
                        ok = False
                        msg = "请让用户通过竹林扫码登录，系统会自动创建密钥"
                        _audit("key.add", "disabled_manual_creation")
                        raise _Handled()
                    elif path == "/key_update":
                        key_id = g("id")
                        groups = form.get("groups") or []
                        accounts = form.get("accounts") or []
                        from image2_bampiao import gateway

                        gateway.update_key_record(
                            _admin_cfg(),
                            key_id,
                            name=g("name"),
                            daily=int(g("daily")),
                            concurrency=int(g("concurrency")),
                            groups=groups,
                            accounts=accounts,
                            enabled=_form_bool(g("enabled"), False),
                            user_group_id=g("user_group_id") or None,
                        )
                        msg = "已保存并生效"
                        tab = "usage"
                        _audit("key.update", key_id)
                    elif path == "/rename":
                        key_id = g("id")
                        if not g("name").strip():
                            ok = False
                            msg = "名字不能为空"
                            _audit("key.rename", key_id)
                            raise _Handled()
                        from image2_bampiao import gateway

                        gateway.rename_key(_admin_cfg(), key_id, g("name"))
                        msg = "已改名"
                        tab = "usage"
                        _audit("key.rename", key_id)
                    elif path == "/rm":
                        key_id = g("id")
                        from image2_bampiao import gateway

                        gateway.rm_key(_admin_cfg(), key_id)
                        msg = "已删除"
                        tab = "usage"
                        _audit("key.remove", key_id)
                    elif path == "/limit":
                        key_id = g("id")
                        from image2_bampiao import gateway

                        gateway.set_limit(
                            _admin_cfg(),
                            key_id,
                            daily=int(g("daily")) if "daily" in form else None,
                            concurrency=int(g("concurrency")) if "concurrency" in form else None,
                        )
                        msg = "已改额度，新请求立即生效"
                        tab = "usage"
                        _audit("key.limit", key_id)
                    elif path == "/toggle":
                        key_id = g("id")
                        from image2_bampiao import gateway

                        current = gateway.get_key_by_id(_admin_cfg(), key_id, enabled_only=False)
                        if current is not None:
                            gateway.set_enabled(
                                _admin_cfg(),
                                key_id,
                                not current.get("enabled", True),
                            )
                        msg = "已切换"
                        tab = "usage"
                        _audit("key.toggle", key_id)
                    else:
                        return self._send(404, "not found", "text/plain; charset=utf-8")
        except _Handled:
            pass
        except Exception as exc:
            ok = False
            msg = "操作失败：%s" % str(exc)[:160]

        mkind = "ok" if ok else "err"
        if self._wants_json(form):
            payload = {"ok": ok, "msg": msg, "tab": tab}
            if ok and tab == "usage":
                keys = _registered_keys(_list_keys())
                payload["html"] = _m_render_keys(
                    keys,
                    task_store.summarize_key_usage(CLOUD_DB),
                    _pool_state(),
                ).replace("__CSRF_TOKEN__", self._csrf())
                payload["keys"] = [
                    {"id": key.get("id"), "name": key.get("name")}
                    for key in keys
                ]
            if ok and tab == "pool" and path != "/pool_probe_selected":
                payload["html"] = _m_render_pool(_pool_state()).replace(
                    "__CSRF_TOKEN__",
                    self._csrf(),
                )
            return self._send(
                200 if ok else 400,
                json.dumps(payload, ensure_ascii=False),
                "application/json; charset=utf-8",
            )
        self._redirect(
            "/bampiao-manage/?m=%s&mk=%s&tab=%s" % (
                urllib.parse.quote(msg),
                mkind,
                urllib.parse.quote(tab),
            )
        )


def main():
    if not ADMIN_KEY:
        print("!! 必须设置 GW_ADMIN_KEY", file=sys.stderr)
        return 2
    srv = ThreadingHTTPServer((ADMIN_HOST, PORT), H)
    print("管理台 http://127.0.0.1:%d/" % PORT, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    raise SystemExit(main())
