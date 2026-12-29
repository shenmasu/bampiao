#!/usr/bin/env python3
"""半瓢 · 云端网页版生图站。

给朋友一个像 ChatGPT 的网页：输入我发的 key → 打字生图 → 网页看图下载。
- 复用云端网关同一套：同一批 key、同一个号池、同一个出图内核（gateway.render_once）。
- 后端纯标准库；页面模板与前端资源随项目源码部署。
- 部署：bampiao-web.service 跑 `python web_serve.py`，nginx 把 /bp/ 反代过来。

用法：
  BAMPIAO_CLOUD_DATA=/data \
  BAMPIAO_VAULT_KEY=/data/state/vault.key \
  python web_serve.py --host 127.0.0.1 --port 8792
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import http.client
import io
import json
import os
import sqlite3
import re
import secrets
import sys
import threading
import time
import zipfile
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

# ---- 让本文件能 import 到 image2_bampiao（源码模式）----
_ROOT = Path(__file__).resolve().parent.parent
_SRC = os.environ.get("BAMPIAO_CLOUD_SRC") or str(_ROOT)
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from image2_bampiao import __version__, config as cfg_mod  # noqa: E402
from image2_bampiao import gateway  # noqa: E402
from image2_bampiao.cloud.generated_images import read_generated_image
from image2_bampiao.cloud import feedback as feedback_store  # noqa: E402
from image2_bampiao.cloud import tasks as task_store  # noqa: E402

MODEL = "bampiao/image"
VIDEO_MODEL = "bampiao/video"
PAGE_VERSION = "cloud-web-2026.12.29-v24"
SELFHOST_MODE = os.environ.get("BAMPIAO_SELFHOST_MODE", "").strip().lower() in {
    "1", "true", "yes", "on"
}
DATA = Path(os.environ.get("BAMPIAO_CLOUD_DATA") or (_ROOT / "data"))
GATEWAY_URL = os.environ.get("BAMPIAO_GATEWAY_URL") or "http://127.0.0.1:8790"
ZHULIN_PUBLIC_URL = (
    os.environ.get("BAMPIAO_ZHULIN_PUBLIC_URL") or "https://api.hezhuzi.com"
).rstrip("/")
ZHULIN_INTERNAL_URL = (
    os.environ.get("BAMPIAO_ZHULIN_INTERNAL_URL") or "http://127.0.0.1:3001"
).rstrip("/")
PUBLIC_WEB_URL = (
    os.environ.get("BAMPIAO_PUBLIC_WEB_URL") or "https://hezhuzi.com/bp/"
).rstrip("/") + "/"
MINI_PROGRAM_ENV = os.environ.get("BAMPIAO_MINI_PROGRAM_ENV", "release").strip().lower()
if MINI_PROGRAM_ENV not in {"release", "trial", "develop"}:
    MINI_PROGRAM_ENV = "release"
ADMIN_TOKEN = os.environ.get("GW_ADMIN_KEY") or ""
PHONE_LOGIN_ENABLED = os.environ.get(
    "BAMPIAO_PHONE_LOGIN_ENABLED", ""
).strip().lower() in {"1", "true", "yes", "on"}
# 页面模板与画风缩略图（随 web_serve.py 一起部署）
ASSETS_DIR = Path(__file__).resolve().parent / "bp_assets"
VANE_ASSETS_DIR = ASSETS_DIR / "vane"
PAGE_PATH = Path(__file__).resolve().with_name("bp_page.html")
SKILL_DIR = Path(__file__).resolve().parent.parent / "skills" / "cloud-bampiao"
PAGE = PAGE_PATH.read_text(encoding="utf-8")
# 只允许明确列出的前端资源，避免任意文件读取
ASSET_NAMES = (
    {"app.css", "app.js", "video.css", "video.js", "ladle.png", "logo-c1.png", "gzh.png"}
    | {"style-%d.jpg" % i for i in range(1, 10)}
    | {"light-%d.jpg" % i for i in range(1, 9)}
    | {"insp-%02d.jpg" % i for i in range(1, 25)}
    | {"insp-%02d-preview.webp" % i for i in range(1, 25)}
    | {"vane/styles.json", "vane/THIRD_PARTY_NOTICES.txt"}
    | {"vane/" + path.name for path in VANE_ASSETS_DIR.glob("*.webp")}
)
ASSET_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}

# 列表缩略图缓存：原图 1-3MB，画廊只给 480px JPEG（约 20-40KB）
_THUMB_CACHE: dict[str, bytes] = {}
_THUMB_LOCK = threading.Lock()
_QR_LOCK = threading.Lock()
_QR_TRANSACTIONS: dict[str, dict] = {}
_SESSION_SECRET: bytes | None = None
SESSION_COOKIE = "bp_session"
QR_COOKIE = "bp_wx_tx"
SESSION_TTL = 30 * 24 * 60 * 60
QR_TTL = 10 * 60


def _make_thumb(data: bytes, max_side: int = 480) -> bytes:
    """把图片缩成 JPEG 缩略图；GIF 取首帧。失败返回 b''（调用方回退原图）。"""
    key = hashlib.sha1(data).hexdigest()
    with _THUMB_LOCK:
        hit = _THUMB_CACHE.get(key)
    if hit:
        return hit
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        if getattr(im, "n_frames", 1) > 1:
            im.seek(0)
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=82, optimize=True)
        out = buf.getvalue()
    except Exception:
        return b""
    with _THUMB_LOCK:
        if len(_THUMB_CACHE) > 400:
            _THUMB_CACHE.clear()
        _THUMB_CACHE[key] = out
    return out


def _cfg():
    return cfg_mod.Config(path=DATA / "config.toml", data_dir=DATA, http_pool_enabled=True)


def _session_secret() -> bytes:
    global _SESSION_SECRET
    if _SESSION_SECRET is not None:
        return _SESSION_SECRET
    env_secret = os.environ.get("BAMPIAO_WEB_SESSION_SECRET", "").strip()
    if env_secret:
        _SESSION_SECRET = env_secret.encode("utf-8")
        return _SESSION_SECRET
    path = DATA / "state" / "bp_web_session.key"
    path.parent.mkdir(parents=True, exist_ok=True)
    with gateway.locks.exclusive(
        path.with_suffix(".lock"),
        timeout=15,
        what="半瓢网页会话密钥",
    ):
        if path.is_file():
            content = path.read_bytes().strip()
            if content:
                _SESSION_SECRET = content
                return content
        content = secrets.token_bytes(32)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, content)
        finally:
            os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _SESSION_SECRET = content
        return content


def _b64encode_json(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode_json(value: str) -> dict:
    padded = value + "=" * (-len(value) % 4)
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("signed payload is not an object")
    return payload


def _sign_payload(payload: dict) -> str:
    body = _b64encode_json(payload)
    signature = hmac.new(
        _session_secret(),
        body.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    return body + "." + signature


def _verify_payload(token: str) -> dict | None:
    try:
        body, signature = str(token or "").rsplit(".", 1)
        expected = hmac.new(
            _session_secret(), body.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        payload = _b64decode_json(body)
        if float(payload.get("expires_at") or 0) <= time.time():
            return None
        return payload
    except (TypeError, ValueError, UnicodeError, json.JSONDecodeError):
        return None


class UpstreamHttpError(RuntimeError):
    def __init__(self, message: str, *, status: int = 502, code: str = "upstream_error"):
        super().__init__(message)
        self.status = status
        self.code = code


def _http_json(
    url: str,
    *,
    headers: dict | None = None,
    timeout: float = 15.0,
    method: str = "GET",
    payload: dict | None = None,
) -> dict:
    target = urlsplit(url)
    connection_cls = (
        http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_cls(
        target.hostname,
        target.port or (443 if target.scheme == "https" else 80),
        timeout=timeout,
    )
    path = target.path or "/"
    if target.query:
        path += "?" + target.query
    request_headers = dict(headers or {})
    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    try:
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        raw = response.read()
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("竹林登录服务返回无效响应") from exc
        if response.status >= 400 or int(payload.get("code", 0) or 0) != 0:
            raise UpstreamHttpError(
                str(payload.get("msg") or "竹林登录服务暂时不可用")[:160],
                status=int(response.status) if response.status >= 400 else 502,
                code=str(payload.get("error_code") or "upstream_error"),
            )
        data = payload.get("data")
        return data if isinstance(data, dict) else {}
    finally:
        connection.close()


def _expiry_timestamp(value, default: float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return number if number > 1_000_000_000 else default
    text = str(value or "").strip()
    if text:
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return float(default)


def _public_user_view(keyrec: dict) -> dict:
    return {
        "user_id": str(keyrec.get("zhulin_user_id") or ""),
        "nickname": str(keyrec.get("zhulin_nickname") or keyrec.get("name") or "竹林用户"),
        "avatar": str(keyrec.get("zhulin_avatar") or ""),
        "user_group_id": str(keyrec.get("user_group_id") or "free"),
        "note": str(keyrec.get("note") or ""),
    }


# ---------------------------------------------------------------- logo
_ICON_CANDIDATES = [
    ASSETS_DIR / "logo-c1.png",
    Path(_SRC) / "image2_bampiao" / "ui" / "static" / "icon.png",
    Path(__file__).resolve().parent.parent / "image2_bampiao" / "ui" / "static" / "icon.png",
]


def _logo_data_uri() -> str:
    """把半瓢 logo 转成 data URI（内嵌单文件，零额外静态路由）。找不到就返回空。"""
    for p in _ICON_CANDIDATES:
        try:
            if p.exists():
                return "data:image/png;base64," + base64.b64encode(p.read_bytes()).decode("ascii")
        except Exception:
            pass
    return ""

def _render_page() -> str:
    return (
        PAGE.replace("__LOGO__", _logo_data_uri())
        .replace("__PAGE_VERSION__", PAGE_VERSION)
        .replace("__PHONE_LOGIN_ENABLED__", "1" if PHONE_LOGIN_ENABLED else "0")
        .replace("__SELFHOST_MODE__", "1" if SELFHOST_MODE else "0")
    )


def _mobile_wechat_error_page(message: str) -> str:
    safe_message = html.escape(str(message or "手机微信登录暂时不可用"))
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>登录失败</title><style>body{{margin:0;background:#f5f7f5;color:#17231b;font:16px -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif}}.wrap{{min-height:100vh;display:grid;place-items:center;padding:24px}}.card{{width:min(360px,100%);background:#fff;border:1px solid #dde5df;border-radius:20px;padding:28px}}.card a{{display:inline-block;margin-top:18px;color:#047857;text-decoration:none;font-weight:600}}</style></head>
<body><main class="wrap"><section class="card"><h1>登录失败</h1><p>{safe_message}</p><a href="/bp/">返回半瓢画室</a></section></main></body></html>'''


def _skill_zip() -> bytes:
    """Build the public skill package from an explicit file whitelist."""
    files = (
        "VERSION",
        "SKILL.md",
        "README.md",
        "install.sh",
        "install.ps1",
        "install.py",
        "scripts/bampiao_draw.py",
        "scripts/bampiao_draw.mjs",
        "scripts/bampiao_update.py",
        "scripts/bampiao_update.mjs",
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative in files:
            path = SKILL_DIR / relative
            if path.is_file():
                archive.write(path, arcname=relative)
        for path in [VANE_ASSETS_DIR / "styles.json", VANE_ASSETS_DIR / "THIRD_PARTY_NOTICES.txt", *sorted(VANE_ASSETS_DIR.glob("*.webp"))]:
            if path.is_file():
                archive.write(path, arcname="vane/" + path.name)
    return output.getvalue()


def _skill_version() -> str:
    try:
        value = (SKILL_DIR / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        value = ""
    return value or "0"


def _skill_manifest() -> bytes:
    archive = _skill_zip()
    payload = {
        "schema_version": 1,
        "skill": "bampiao",
        "version": _skill_version(),
        "minimum_bootstrap": "2026.11.26.1",
        "archive_url": "https://hezhuzi.com/bp/skill/bampiao-skill.zip",
        "sha256": hashlib.sha256(archive).hexdigest(),
        "size": len(archive),
        "update_interval_seconds": 86400,
    }
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")



# ---------------------------------------------------------------- 后端逻辑
def _auth(key: str):
    """用 key 查出 keyrec；无效返回 None。复用 gateway 的 key 存储。"""
    try:
        return gateway.authenticate_key(_cfg(), (key or "").strip())
    except Exception:
        return None


def _task_image_zip(keyrec: dict, task_id: str) -> tuple[bytes, str] | None:
    """Build one owned, successful task's live images as a safe ZIP."""
    try:
        cfg = _cfg()
        db = task_store.database_path(cfg)
        task = task_store.get_task(db, task_id)
        if (
            task is None
            or str(task.get("key_id") or "") != str(keyrec.get("id") or "")
            or str(task.get("status") or "") != "done"
        ):
            return None
        now = time.time()
        base = Path(cfg.data_dir).resolve()
        safe_task = re.sub(r"[^A-Za-z0-9._-]", "_", str(task_id))[:96] or "task"
        members: list[tuple[str, bytes]] = []
        for image in task_store.get_task_images(db, task_id):
            if task_store.image_is_expired(image.get("is_cleaned"), image.get("expires_at"), now=now):
                continue
            result = read_generated_image(base, str(image.get("path") or ""))
            if result is None:
                continue
            data, kind = result
            if not data:
                continue
            member = "%s-%02d.%s" % (safe_task, int(image.get("idx", 0)) + 1, kind)
            members.append((member, data))
        if not members:
            return None
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
            for member, data in members:
                archive.writestr(member, data)
        return output.getvalue(), "bampiao-%s.zip" % safe_task
    except (OSError, TypeError, ValueError, KeyError):
        return None


def _me(keyrec: dict) -> dict:
    """返回该 key 的今日额度与当前并发占用。"""
    cfg = _cfg()
    current = gateway.get_key_by_id(cfg, keyrec.get("id"), enabled_only=False) or keyrec
    usage = task_store.get_usage(
        task_store.database_path(cfg),
        key_id=str(keyrec["id"]),
    )
    limit, concurrency = gateway.key_quota_limits(current)
    try:
        running, queued = task_store.count_active_tasks(
            task_store.database_path(cfg), key_id=str(keyrec["id"]),
        )
    except (OSError, sqlite3.Error, RuntimeError):
        running = queued = 0
    return {
        "name": current.get("name", ""),
        "used": int(usage.get("img_count", 0)),
        "limit": limit,
        "unlimited": limit <= 0,
        "concurrency": concurrency,
        "concurrency_unlimited": concurrency <= 0,
        "running": running,
        "queued": queued,
        "model": MODEL,
        "video_enabled": bool(current.get("video_enabled", True)),
        "authenticated": True,
        "user": _public_user_view(current),
        "group": {
            "id": str(current.get("user_group_id") or "free"),
            "name": _user_group_name(current),
        },
    }


def _user_group_name(keyrec: dict) -> str:
    group_id = str(keyrec.get("user_group_id") or "free")
    try:
        group = next(
            (row for row in gateway.list_user_groups(_cfg()) if row.get("id") == group_id),
            None,
        )
    except Exception:
        group = None
    return str((group or {}).get("name") or ("免费" if group_id == "free" else group_id))


def _bearer(headers) -> str:
    value = str(headers.get("Authorization", "") or "")
    if not value.lower().startswith("bearer "):
        return ""
    return value[7:].strip()


def _admin_ok(headers) -> bool:
    supplied = str(headers.get("X-Admin-Token", "") or "").strip()
    return bool(ADMIN_TOKEN) and bool(supplied) and secrets.compare_digest(
        supplied, ADMIN_TOKEN
    )


def _timestamp_filter(value: str | None) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("时间筛选必须是时间戳或 ISO 时间") from exc
    return parsed.timestamp()


def _escape_tree(value):
    if isinstance(value, str):
        return html.escape(value, quote=True)
    if isinstance(value, list):
        return [_escape_tree(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _escape_tree(item) for key, item in value.items()}
    return value


def _feedback_summary(record: dict) -> dict:
    attachment_count = int(record.get("image_count") or 0)
    return {
        "id": record["id"],
        "key_id": record["key_id"],
        "key_name": html.escape(str(record.get("key_name") or ""), quote=True),
        "message_html": html.escape(str(record.get("message") or ""), quote=True),
        "contact_html": html.escape(str(record.get("contact") or ""), quote=True),
        "status": record["status"],
        "image_count": attachment_count,
        "attachment_count": attachment_count,
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
    }


def _feedback_detail(record: dict, attachment_paths: list[Path]) -> dict:
    result = _feedback_summary(record)
    try:
        raw_context = json.loads(record.get("context_json") or "{}")
    except json.JSONDecodeError:
        raw_context = {}
    metadata = {
        str(item.get("name") or ""): item
        for item in (raw_context.get("attachments") or [])
        if isinstance(item, dict)
    }
    attachments = []
    for index, path in enumerate(attachment_paths, start=1):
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
            "url": "/admin/feedback/%s/attachments/%d" % (record["id"], index),
            "legacy_url": "/admin/feedback/%s/images/%d" % (record["id"], index),
        })
    result.update(
        {
            "context": _escape_tree(raw_context),
            "attachments": attachments,
            "images": [item for item in attachments if item["kind"] == "image"],
        }
    )
    return result


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    server_version = "BampiaoWeb"
    def log_message(self, *a):
        pass

    def _cookie(self, name: str) -> str:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return ""
        try:
            jar = SimpleCookie()
            jar.load(raw)
            morsel = jar.get(name)
            return morsel.value if morsel is not None else ""
        except Exception:
            return ""

    def _cookie_header(self, name: str, value: str, *, max_age: int) -> tuple[str, str]:
        attrs = [
            "%s=%s" % (name, value),
            "Path=/bp/",
            "HttpOnly",
            "SameSite=Lax",
            "Max-Age=%d" % int(max_age),
        ]
        if os.environ.get("BAMPIAO_COOKIE_SECURE") == "1" or "https" in self.headers.get(
            "X-Forwarded-Proto", ""
        ).lower():
            attrs.append("Secure")
        return "Set-Cookie", "; ".join(attrs)

    def _session_payload(self) -> dict | None:
        return _verify_payload(self._cookie(SESSION_COOKIE))

    def _session_key(self) -> dict | None:
        payload = self._session_payload()
        if not payload:
            return None
        try:
            keyrec = gateway.get_key_by_id(_cfg(), payload.get("key_id"))
        except Exception:
            return None
        if not keyrec:
            return None
        if str(payload.get("zhulin_user_id") or "") != str(keyrec.get("zhulin_user_id") or ""):
            return None
        return keyrec

    def _authenticated_key(self) -> dict | None:
        bearer = _bearer(self.headers)
        return _auth(bearer) if bearer else self._session_key()

    def _set_session(self, keyrec: dict) -> tuple[str, str]:
        payload = {
            "key_id": str(keyrec.get("id") or ""),
            "zhulin_user_id": str(keyrec.get("zhulin_user_id") or ""),
            "issued_at": time.time(),
            "expires_at": time.time() + SESSION_TTL,
        }
        return self._cookie_header(
            SESSION_COOKIE,
            _sign_payload(payload),
            max_age=SESSION_TTL,
        )

    def _clear_cookie(self, name: str) -> tuple[str, str]:
        return self._cookie_header(name, "", max_age=0)

    def _request_json_body(self, limit: int = 64 * 1024) -> dict:
        body = self._read_body(limit)
        if not body:
            return {}
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return payload

    def _auth_me(self) -> None:
        keyrec = self._session_key()
        if not keyrec:
            headers = [self._clear_cookie(SESSION_COOKIE)] if self._cookie(SESSION_COOKIE) else []
            self._json(200, {"ok": True, "authenticated": False}, headers=headers)
            return
        self._json(200, dict(ok=True, **_me(keyrec)))

    def _auth_ai_key(self) -> None:
        keyrec = self._session_key()
        if not keyrec:
            return self._api_error(401, "请先扫码登录", "login_required")
        self._json(
            200,
            {
                "ok": True,
                "key": str(keyrec.get("key") or ""),
                "user": _public_user_view(keyrec),
            },
        )

    def _auth_local_login(self) -> None:
        if not SELFHOST_MODE:
            return self._api_error(404, "本实例未启用密钥登录", "not_found")
        try:
            payload = self._request_json_body(8 * 1024)
            token = str(payload.get("key") or "").strip()
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return self._api_error(400, str(exc), "bad_request")
        keyrec = gateway.authenticate_key(_cfg(), token) if token else None
        if not keyrec:
            return self._api_error(401, "实例密钥无效或已停用", "invalid_key")
        me = _me(keyrec)
        self._json(
            200,
            {"ok": True, **me},
            headers=[self._set_session(keyrec)],
        )

    def _auth_logout(self) -> None:
        headers = [self._clear_cookie(SESSION_COOKIE), self._clear_cookie(QR_COOKIE)]
        self._json(200, {"ok": True, "authenticated": False}, headers=headers)

    def _auth_phone_send(self) -> None:
        if not PHONE_LOGIN_ENABLED:
            return self._api_error(
                403,
                "手机号登录暂未开放，请使用微信扫码登录",
                "phone_login_disabled",
            )
        try:
            payload = self._request_json_body()
            remote_ip = (
                str(self.headers.get("X-Real-IP", "")).strip()
                or str(self.client_address[0])
            )
            result = _http_json(
                ZHULIN_INTERNAL_URL + "/api/open/auth/phone/send-code",
                method="POST",
                headers={
                    # 竹林仅在本机回环连接时接受这个头，用于跨进程保留真实客户端 IP。
                    "X-Bampiao-Client-IP": remote_ip,
                },
                payload={"phone": str(payload.get("phone") or "").strip()},
                timeout=20,
            )
            self._json(200, {"ok": True, **result})
        except UpstreamHttpError as exc:
            self._api_error(exc.status, str(exc), exc.code)
        except feedback_store.FeedbackError as exc:
            self._api_error(exc.status, str(exc), exc.code)
        except (RuntimeError, ValueError, OSError) as exc:
            print(f"phone send failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            self._api_error(502, "验证码发送暂时不可用，请稍后再试", "phone_send_failed")

    def _auth_phone_verify(self) -> None:
        if not PHONE_LOGIN_ENABLED:
            return self._api_error(
                403,
                "手机号登录暂未开放，请使用微信扫码登录",
                "phone_login_disabled",
            )
        try:
            payload = self._request_json_body()
            phone = str(payload.get("phone") or "").strip()
            code = str(payload.get("code") or "").strip()
            invite = str(payload.get("invite") or "").strip()
            verified = _http_json(
                ZHULIN_INTERNAL_URL + "/api/open/auth/phone/verify-code",
                method="POST",
                payload={"phone": phone, "code": code},
                timeout=20,
            )
            upstream_token = str(verified.get("session_token") or "").strip()
            if not upstream_token:
                raise RuntimeError("竹林登录没有返回会话令牌")
            me_data = _http_json(
                ZHULIN_INTERNAL_URL + "/api/open/auth/me",
                headers={"Authorization": "Bearer " + upstream_token},
                timeout=15,
            )
            user_info = me_data.get("userInfo")
            if not isinstance(user_info, dict):
                user_info = {}
            user_id = str(me_data.get("user_id") or verified.get("user_id") or "").strip()
            if not user_id:
                raise RuntimeError("竹林身份校验失败")
            ensured = gateway.ensure_zhulin_user_key(
                _cfg(),
                {
                    "user_id": user_id,
                    "nickname": user_info.get("nickname") or "",
                    "avatar": user_info.get("avatar") or "",
                },
                invite=invite,
            )
            keyrec = ensured["keyrec"]
            headers = [self._set_session(keyrec)]
            me = _me(keyrec)
            self._json(
                200,
                {
                    "ok": True,
                    "status": "active",
                    "is_new": bool(ensured.get("is_new") or verified.get("is_new_user")),
                    "upgraded": bool(ensured.get("upgraded")),
                    "user": me.get("user"),
                    "group": me.get("group"),
                },
                headers=headers,
            )
        except gateway.ZhulinKeyDisabledError as exc:
            self._api_error(403, str(exc), "key_disabled")
        except UpstreamHttpError as exc:
            self._api_error(exc.status, str(exc), exc.code)
        except feedback_store.FeedbackError as exc:
            self._api_error(exc.status, str(exc), exc.code)
        except (RuntimeError, ValueError, OSError) as exc:
            print(f"phone verify failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            self._api_error(502, "验证码登录暂时不可用，请稍后再试", "phone_verify_failed")

    def _auth_qr_start(self) -> None:
        try:
            payload = self._request_json_body()
            invite = str(payload.get("invite") or "").strip()
            query = urlencode({"redirect_path": "/bp/"})
            data = _http_json(
                ZHULIN_PUBLIC_URL + "/api/open/auth/wechat/web/qrcode?" + query,
                timeout=15,
            )
            state = str(data.get("state") or "").strip()
            qr_url = str(data.get("qr_url") or "").strip()
            if not state or not qr_url:
                raise RuntimeError("竹林登录服务没有返回二维码")
            now = time.time()
            tx_id = secrets.token_urlsafe(18)
            expires_at = min(
                now + QR_TTL,
                _expiry_timestamp(data.get("expire_at"), now + QR_TTL),
            )
            with _QR_LOCK:
                expired = [key for key, value in _QR_TRANSACTIONS.items() if value["expires_at"] <= now]
                for key in expired:
                    _QR_TRANSACTIONS.pop(key, None)
                _QR_TRANSACTIONS[tx_id] = {
                    "state": state,
                    "invite": invite,
                    "expires_at": expires_at,
                    "consumed": False,
                }
            tx_cookie = _sign_payload({
                "tx_id": tx_id,
                "state": state,
                "expires_at": expires_at,
            })
            headers = [self._cookie_header(QR_COOKIE, tx_cookie, max_age=QR_TTL)]
            self._json(
                200,
                {
                    "ok": True,
                    "status": "pending",
                    "state": state,
                    "qr_url": qr_url,
                    "callback_origin": "%s://%s" % urlsplit(ZHULIN_PUBLIC_URL)[:2],
                },
                headers=headers,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            self._api_error(502, str(exc) or "二维码暂时不可用", "qr_start_failed")

    def _auth_wechat_mobile_start(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        invite = str((query.get("invite") or [""])[0]).strip()
        try:
            callback_url = PUBLIC_WEB_URL + "auth/wechat/mobile/callback"
            data = _http_json(
                ZHULIN_INTERNAL_URL
                + "/api/open/auth/wechat/mobile/start?"
                + urlencode({"callback_url": callback_url}),
                timeout=15,
            )
            state = str(data.get("state") or "").strip()
            authorize_url = str(data.get("authorize_url") or "").strip()
            if not state or not authorize_url.startswith(
                "https://open.weixin.qq.com/connect/oauth2/authorize?"
            ):
                raise RuntimeError("竹林登录服务没有返回手机微信授权地址")
            now = time.time()
            tx_id = secrets.token_urlsafe(18)
            expires_at = min(
                now + QR_TTL,
                _expiry_timestamp(data.get("expire_at"), now + QR_TTL),
            )
            with _QR_LOCK:
                expired = [
                    key
                    for key, value in _QR_TRANSACTIONS.items()
                    if value["expires_at"] <= now
                ]
                for key in expired:
                    _QR_TRANSACTIONS.pop(key, None)
                _QR_TRANSACTIONS[tx_id] = {
                    "state": state,
                    "invite": invite,
                    "expires_at": expires_at,
                    "consumed": False,
                    "kind": "mobile_wechat",
                }
            tx_cookie = _sign_payload(
                {"tx_id": tx_id, "state": state, "expires_at": expires_at}
            )
            self._redirect(
                302,
                authorize_url,
                headers=[self._cookie_header(QR_COOKIE, tx_cookie, max_age=QR_TTL)],
            )
        except UpstreamHttpError as exc:
            self._html(502, _mobile_wechat_error_page(str(exc)))
        except (RuntimeError, ValueError, OSError) as exc:
            print(
                f"mobile wechat login start failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            self._html(502, _mobile_wechat_error_page("手机微信登录暂时不可用"))

    def _auth_wechat_mobile_callback(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        code = str((query.get("code") or [""])[0]).strip()
        state = str((query.get("state") or [""])[0]).strip()
        tx_payload = _verify_payload(self._cookie(QR_COOKIE))
        if not tx_payload or not code or not state:
            return self._redirect(302, "/bp/?wechat_mobile_error=1")
        tx_id = str(tx_payload.get("tx_id") or "")
        now = time.time()
        with _QR_LOCK:
            tx = _QR_TRANSACTIONS.get(tx_id)
            if (
                not tx
                or tx["expires_at"] <= now
                or tx.get("consumed")
                or tx.get("kind") != "mobile_wechat"
                or tx.get("state") != state
                or tx_payload.get("state") != state
            ):
                return self._redirect(302, "/bp/?wechat_mobile_error=1")
            tx["consumed"] = True
            invite = str(tx.get("invite") or "")
        try:
            exchanged = _http_json(
                ZHULIN_INTERNAL_URL + "/api/open/auth/wechat/mobile/exchange",
                method="POST",
                payload={"state": state, "code": code},
                timeout=20,
            )
            upstream_token = str(exchanged.get("session_token") or "").strip()
            user_info = exchanged.get("userInfo")
            if not isinstance(user_info, dict):
                user_info = {}
            user_id = str(exchanged.get("user_id") or "").strip()
            if not upstream_token or not user_id:
                raise RuntimeError("竹林登录没有返回有效身份")
            ensured = gateway.ensure_zhulin_user_key(
                _cfg(),
                {
                    "user_id": user_id,
                    "nickname": user_info.get("nickname") or "",
                    "avatar": user_info.get("avatar") or "",
                },
                invite=invite,
            )
            headers = [
                self._set_session(ensured["keyrec"]),
                self._clear_cookie(QR_COOKIE),
            ]
            self._redirect(302, "/bp/?wechat_mobile=1", headers=headers)
        except gateway.ZhulinKeyDisabledError as exc:
            print(f"mobile wechat login key disabled: {exc}", file=sys.stderr)
            self._redirect(302, "/bp/?wechat_mobile_error=1")

    def _auth_mini_start(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        invite = str((query.get("invite") or [""])[0]).strip()
        env_version = str((query.get("env") or [MINI_PROGRAM_ENV])[0]).strip().lower()
        if env_version not in {"release", "trial", "develop"}:
            env_version = MINI_PROGRAM_ENV
        try:
            data = _http_json(
                ZHULIN_INTERNAL_URL
                + "/api/open/auth/mini/web-launch?"
                + urlencode({"invite": invite, "env": env_version}),
                timeout=20,
            )
            url_link = str(data.get("url_link") or "").strip()
            parsed = urlsplit(url_link)
            if parsed.scheme != "https" or parsed.hostname not in {
                "wxaurl.cn",
                "wxmpurl.cn",
            }:
                raise RuntimeError("竹林没有返回有效的小程序登录链接")
            self._redirect(302, url_link)
        except UpstreamHttpError as exc:
            self._html(502, _mobile_wechat_error_page(str(exc)))
        except (RuntimeError, ValueError, OSError) as exc:
            print(
                f"mini program web login start failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            self._html(502, _mobile_wechat_error_page("小程序登录暂时不可用"))

    def _auth_mini_callback(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        code = str((query.get("code") or [""])[0]).strip()
        if not code:
            return self._redirect(302, "/bp/?mini_web_error=1")
        try:
            exchanged = _http_json(
                ZHULIN_INTERNAL_URL + "/api/open/auth/mini/web-handoff/consume",
                method="POST",
                payload={"code": code},
                timeout=20,
            )
            upstream_token = str(exchanged.get("session_token") or "").strip()
            user_info = exchanged.get("userInfo")
            if not isinstance(user_info, dict):
                user_info = {}
            user_id = str(exchanged.get("user_id") or "").strip()
            invite = str(exchanged.get("invite") or "").strip()
            if not upstream_token or not user_id:
                raise RuntimeError("小程序登录没有返回有效身份")
            ensured = gateway.ensure_zhulin_user_key(
                _cfg(),
                {
                    "user_id": user_id,
                    "nickname": user_info.get("nickname") or "",
                    "avatar": user_info.get("avatar") or "",
                },
                invite=invite,
            )
            self._redirect(
                302,
                "/bp/?mini_web=1",
                headers=[self._set_session(ensured["keyrec"])],
            )
        except gateway.ZhulinKeyDisabledError as exc:
            print(f"mini program web login key disabled: {exc}", file=sys.stderr)
            self._redirect(302, "/bp/?mini_web_error=1")
        except (UpstreamHttpError, RuntimeError, ValueError, OSError) as exc:
            print(
                f"mini program web login callback failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            self._redirect(302, "/bp/?mini_web_error=1")
        except (UpstreamHttpError, RuntimeError, ValueError, OSError) as exc:
            print(
                f"mobile wechat login callback failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            self._redirect(302, "/bp/?wechat_mobile_error=1")

    def _auth_qr_poll(self) -> None:
        tx_payload = _verify_payload(self._cookie(QR_COOKIE))
        if not tx_payload:
            return self._api_error(410, "登录二维码已过期", "qr_expired")
        tx_id = str(tx_payload.get("tx_id") or "")
        now = time.time()
        with _QR_LOCK:
            tx = _QR_TRANSACTIONS.get(tx_id)
            if not tx or tx["expires_at"] <= now:
                _QR_TRANSACTIONS.pop(tx_id, None)
                return self._api_error(410, "登录二维码已过期", "qr_expired")
            if tx.get("consumed"):
                return self._api_error(409, "登录会话已使用，请重新扫码", "qr_consumed")
            if tx.get("state") != str(tx_payload.get("state") or ""):
                return self._api_error(400, "登录状态不匹配", "qr_state_mismatch")
            state = tx["state"]
            invite = tx["invite"]
        try:
            public = _http_json(
                ZHULIN_PUBLIC_URL
                + "/api/open/auth/wechat/web/poll?"
                + urlencode({"state": state}),
                timeout=15,
            )
            status = str(public.get("status") or "pending")
            if status != "active":
                return self._json(200, {"ok": True, "status": status})
            upstream_token = str(public.get("session_token") or "").strip()
            if not upstream_token:
                raise RuntimeError("竹林登录没有返回会话令牌")
            with _QR_LOCK:
                tx = _QR_TRANSACTIONS.get(tx_id)
                if not tx or tx.get("consumed"):
                    return self._api_error(409, "登录会话已使用，请重新扫码", "qr_consumed")
                tx["consumed"] = True
            me_data = _http_json(
                ZHULIN_INTERNAL_URL + "/api/open/auth/me",
                headers={"Authorization": "Bearer " + upstream_token},
                timeout=15,
            )
            user_info = me_data.get("userInfo")
            if not isinstance(user_info, dict):
                user_info = {}
            user_id = str(me_data.get("user_id") or public.get("user_id") or "").strip()
            if not user_id:
                raise RuntimeError("竹林身份校验失败")
            ensured = gateway.ensure_zhulin_user_key(
                _cfg(),
                {
                    "user_id": user_id,
                    "nickname": user_info.get("nickname") or "",
                    "avatar": user_info.get("avatar") or "",
                },
                invite=invite,
            )
            keyrec = ensured["keyrec"]
            headers = [
                self._set_session(keyrec),
                self._clear_cookie(QR_COOKIE),
            ]
            me = _me(keyrec)
            self._json(
                200,
                {
                    "ok": True,
                    "status": "active",
                    "is_new": bool(ensured.get("is_new")),
                    "upgraded": bool(ensured.get("upgraded")),
                    "user": me.get("user"),
                    "group": me.get("group"),
                },
                headers=headers,
            )
        except gateway.ZhulinKeyDisabledError as exc:
            self._api_error(403, str(exc), "key_disabled")
        except (RuntimeError, ValueError, OSError) as exc:
            self._api_error(502, str(exc) or "登录状态读取失败", "qr_poll_failed")

    def _json(self, code, obj, headers=None):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or []):
            self.send_header(name, str(value))
        self.end_headers()
        try:
            self.wfile.write(b)
        except Exception:
            pass

    def _html(self, code, text):
        b = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(b)
        except Exception:
            pass

    def _redirect(self, code, location, headers=None):
        self.send_response(int(code))
        self.send_header("Location", str(location))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        for name, value in (headers or []):
            self.send_header(name, str(value))
        self.end_headers()

    def _bytes(self, code, data, content_type, filename="", *, attachment=False):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if filename:
            self.send_header(
                "Content-Disposition",
                '%s; filename="%s"' % ("attachment" if attachment else "inline", filename),
            )
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _api_error(
        self,
        code,
        message,
        error_code="request_failed",
        *,
        retry_after: int | None = None,
    ):
        headers = []
        if retry_after is not None:
            headers.append(("Retry-After", max(1, int(retry_after))))
        return self._json(code, {
            "ok": False,
            "error": message,
            "code": error_code,
        }, headers=headers)

    def _read_body(self, limit: int) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise feedback_store.FeedbackError(
                400, "bad_body", "请求长度无效"
            ) from exc
        if length < 0 or length > limit:
            raise feedback_store.FeedbackError(
                413,
                "request_too_large",
                "反馈请求不能超过 24MB",
            )
        return self.rfile.read(length) if length else b""

    def _submit_feedback(self):
        keyrec = self._authenticated_key()
        if not keyrec:
            return self._api_error(
                401,
                "密钥无效或已停用，请重新进入工作台",
                "invalid_key",
            )
        try:
            body = self._read_body(feedback_store.MAX_REQUEST_BYTES)
            fields, attachments = feedback_store.parse_multipart(
                self.headers.get("Content-Type", ""),
                body,
            )
            client_context = feedback_store.parse_client_context(
                fields.get("context", "")
            )
            image_meta = feedback_store.parse_image_meta(
                fields.get("image_meta", ""),
                len(attachments),
            )
            result = feedback_store.create_feedback(
                _cfg(),
                keyrec,
                message=fields.get("message", ""),
                contact=fields.get("contact", ""),
                client_context=client_context,
                attachments=attachments,
                image_meta=image_meta,
                user_agent=self.headers.get("User-Agent", ""),
            )
        except feedback_store.FeedbackError as exc:
            return self._api_error(
                exc.status,
                exc.message,
                exc.code,
                retry_after=exc.retry_after,
            )
        except Exception:
            return self._api_error(
                500,
                "反馈暂时保存失败，请稍后重试",
                "feedback_store_failed",
            )
        return self._json(
            201,
            {
                "ok": True,
                "id": result["id"],
                "message": "反馈已收到，谢谢你把问题留在这里",
            },
        )

    def _admin_path(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == "/bp/admin/feedback" or path.startswith("/bp/admin/feedback/"):
            path = path[3:]
        return parsed, path

    def _admin_feedback_get(self) -> bool:
        parsed, path = self._admin_path()
        if not (
            path == "/admin/feedback"
            or path.startswith("/admin/feedback/")
        ):
            return False
        if not ADMIN_TOKEN:
            self._api_error(
                503,
                "管理员反馈接口尚未配置口令",
                "admin_not_configured",
            )
            return True
        if not _admin_ok(self.headers):
            self._api_error(403, "管理员鉴权失败", "admin_forbidden")
            return True
        if path == "/admin/feedback":
            try:
                values = parse_qs(parsed.query, keep_blank_values=True)
                records = feedback_store.list_feedback(
                    _cfg(),
                    key=(values.get("key") or [""])[0],
                    status=(values.get("status") or [""])[0],
                    since=_timestamp_filter((values.get("since") or [None])[0]),
                    before=_timestamp_filter((values.get("before") or [None])[0]),
                    limit=int((values.get("limit") or ["50"])[0]),
                )
            except (ValueError, TypeError) as exc:
                self._api_error(400, str(exc), "bad_filter")
                return True
            except Exception:
                self._api_error(
                    500,
                    "反馈列表暂时读取失败",
                    "feedback_list_failed",
                )
                return True
            self._json(
                200,
                {
                    "ok": True,
                    "data": [_feedback_summary(row) for row in records],
                },
            )
            return True
        match = re.fullmatch(
            r"/admin/feedback/([A-Za-z0-9_-]{8,40})/(?:attachments|images)/(\d+)",
            path,
        )
        if match:
            try:
                attachment = feedback_store.read_feedback_attachment(
                    _cfg(),
                    match.group(1),
                    int(match.group(2)),
                )
            except (OSError, ValueError):
                attachment = None
            if attachment is None:
                self._api_error(404, "反馈图片不存在", "not_found")
                return True
            data, mime, filename = attachment
            self._bytes(
                200,
                data,
                mime,
                filename,
                attachment=not mime.startswith("image/"),
            )
            return True
        match = re.fullmatch(
            r"/admin/feedback/([A-Za-z0-9_-]{8,40})",
            path,
        )
        if match:
            try:
                record = feedback_store.get_feedback(_cfg(), match.group(1))
                attachment_paths = feedback_store.feedback_attachments(
                    _cfg(), match.group(1)
                )
            except Exception:
                self._api_error(
                    500,
                    "反馈详情暂时读取失败",
                    "feedback_detail_failed",
                )
                return True
            if record is None:
                self._api_error(404, "反馈不存在", "not_found")
                return True
            self._json(
                200,
                {
                    "ok": True,
                    **_feedback_detail(
                        record,
                        attachment_paths,
                    ),
                },
            )
            return True
        self._api_error(404, "not found", "not_found")
        return True

    def _admin_feedback_post(self) -> bool:
        _, path = self._admin_path()
        match = re.fullmatch(
            r"/admin/feedback/([A-Za-z0-9_-]{8,40})/status",
            path,
        )
        if not match:
            return False
        if not ADMIN_TOKEN:
            self._api_error(
                503,
                "管理员反馈接口尚未配置口令",
                "admin_not_configured",
            )
            return True
        if not _admin_ok(self.headers):
            self._api_error(403, "管理员鉴权失败", "admin_forbidden")
            return True
        try:
            body = self._read_body(32 * 1024)
            payload = json.loads(body.decode("utf-8") if body else "{}")
            if not isinstance(payload, dict):
                raise ValueError("状态请求体必须是 JSON 对象")
            status = str(payload.get("status") or "").strip()
            record = feedback_store.update_feedback_status(
                _cfg(),
                match.group(1),
                status,
            )
        except feedback_store.FeedbackError as exc:
            self._api_error(exc.status, exc.message, exc.code)
            return True
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            self._api_error(400, str(exc), "bad_request")
            return True
        except Exception:
            self._api_error(
                500,
                "反馈状态暂时保存失败",
                "feedback_status_failed",
            )
            return True
        if record is None:
            self._api_error(404, "反馈不存在", "not_found")
            return True
        self._json(200, {"ok": True, **_feedback_summary(record)})
        return True

    def _proxy_image(self, task_id: str, idx: str, thumb: bool):
        """经 web_serve 代理任务图片：/bp/img/<task>/<idx>（thumb=1 时返回 480px JPEG）。"""
        keyrec = self._authenticated_key()
        if not keyrec:
            return self._api_error(401, "请先扫码登录", "login_required")
        target = urlsplit(GATEWAY_URL)
        path = (target.path.rstrip("/") + "/v1/tasks/%s/images/%s"
                % (quote(task_id, safe=""), quote(idx, safe="")))
        connection_cls = (
            http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        )
        connection = connection_cls(
            target.hostname, target.port or (443 if target.scheme == "https" else 80), timeout=65
        )
        headers = {"Authorization": "Bearer " + str(keyrec.get("key") or "")}
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            payload = response.read()
            if response.status != 200:
                self.send_response(response.status)
                self.send_header("Content-Type", response.getheader("Content-Type") or "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except Exception:
                    pass
                return
            ctype = response.getheader("Content-Type") or "application/octet-stream"
            if thumb:
                small = _make_thumb(payload)
                if small:
                    payload, ctype = small, "image/jpeg"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "private, max-age=600")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                self.wfile.write(payload)
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001
            self._api_error(502, "图片服务暂时不可用：%s" % exc, "gateway_unavailable")
        finally:
            connection.close()

    def _proxy_tasks(self, method: str, body: bytes = b""):
        parsed = urlsplit(self.path)
        request_path = parsed.path
        if request_path.startswith("/bp/v1/tasks"):
            request_path = request_path[3:]
        if not (request_path == "/v1/tasks" or request_path.startswith("/v1/tasks/")):
            return False
        keyrec = self._authenticated_key()
        if not keyrec:
            self._api_error(401, "请先扫码登录", "login_required")
            return True
        # 列表缩略图：?thumb=1 时由本服务把原图缩到 480px 再返回（原图 1-3MB，40 张画廊太慢）
        thumb = "thumb=1" in (parsed.query or "")
        query_parts = [p for p in (parsed.query or "").split("&") if p and p != "thumb=1"]
        target = urlsplit(GATEWAY_URL)
        path = target.path.rstrip("/") + request_path
        if query_parts:
            path += "?" + "&".join(query_parts)
        connection_cls = (
            http.client.HTTPSConnection
            if target.scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_cls(
            target.hostname,
            target.port or (443 if target.scheme == "https" else 80),
            timeout=65,
        )
        headers = {"Authorization": "Bearer " + str(keyrec.get("key") or "")}
        headers["X-Bampiao-Source"] = "web"
        content_type = self.headers.get("Content-Type")
        if content_type:
            headers["Content-Type"] = content_type
        if body:
            headers["Content-Length"] = str(len(body))
        try:
            connection.request(method, path, body=body or None, headers=headers)
            response = connection.getresponse()
            payload = response.read()
            if thumb and method == "GET" and response.status == 200:
                payload = _make_thumb(payload) or payload
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "private, max-age=600")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except Exception:
                    pass
                return True
            self.send_response(response.status)
            self.send_header(
                "Content-Type",
                response.getheader("Content-Type") or "application/json",
            )
            self.send_header("Content-Length", str(len(payload)))
            cache_control = response.getheader("Cache-Control")
            if cache_control:
                self.send_header("Cache-Control", cache_control)
            disposition = response.getheader("Content-Disposition")
            if disposition:
                self.send_header("Content-Disposition", disposition)
            retry_after = response.getheader("Retry-After")
            if retry_after:
                self.send_header("Retry-After", retry_after)
            self.end_headers()
            self.wfile.write(payload)
        except Exception as exc:  # noqa: BLE001
            self._api_error(
                502,
                "任务服务暂时不可用：%s" % exc,
                "gateway_unavailable",
            )
        finally:
            connection.close()
        return True

    def _proxy_videos(self, method: str, body: bytes = b"") -> bool:
        parsed = urlsplit(self.path)
        request_path = parsed.path
        if request_path.startswith("/bp/v1/videos"):
            request_path = request_path[3:]
        if not (request_path == "/v1/videos" or request_path.startswith("/v1/videos/")):
            return False
        if method not in ("GET", "POST", "DELETE"):
            return False
        signed_media = "/content" in request_path and "sig=" in (parsed.query or "")
        keyrec = self._authenticated_key()
        if not keyrec and not signed_media:
            self._api_error(401, "请先登录", "login_required")
            return True
        target = urlsplit(GATEWAY_URL)
        path = target.path.rstrip("/") + request_path
        if parsed.query:
            path += "?" + parsed.query
        connection_cls = (
            http.client.HTTPSConnection
            if target.scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_cls(
            target.hostname,
            target.port or (443 if target.scheme == "https" else 80),
            timeout=65,
        )
        headers = {}
        if keyrec:
            headers["Authorization"] = "Bearer " + str(keyrec.get("key") or "")
            headers["X-Bampiao-Source"] = "web"
        content_type = self.headers.get("Content-Type")
        if content_type:
            headers["Content-Type"] = content_type
        idem = self.headers.get("Idempotency-Key")
        if idem:
            headers["Idempotency-Key"] = idem
        if body:
            headers["Content-Length"] = str(len(body))
        range_header = self.headers.get("Range")
        if range_header:
            headers["Range"] = range_header
        try:
            connection.request(method, path, body=body or None, headers=headers)
            response = connection.getresponse()
            payload = response.read()
            self.send_response(response.status)
            self.send_header(
                "Content-Type",
                response.getheader("Content-Type") or "application/json",
            )
            self.send_header("Content-Length", str(len(payload)))
            for name in (
                "Accept-Ranges",
                "Cache-Control",
                "Content-Disposition",
                "Content-Range",
                "Retry-After",
                "X-Asset-Source",
                "openai-poll-after-ms",
            ):
                value = response.getheader(name)
                if value:
                    self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(payload)
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001
            self._api_error(502, "视频服务暂时不可用：%s" % exc, "gateway_unavailable")
        finally:
            connection.close()
        return True

    def do_GET(self):
        p = self.path.split("?")[0]
        if self._admin_feedback_get():
            return
        if p == "/bp/auth/me":
            return self._auth_me()
        if p == "/bp/auth/wechat/mobile/start":
            return self._auth_wechat_mobile_start()
        if p == "/bp/auth/wechat/mobile/callback":
            return self._auth_wechat_mobile_callback()
        if p == "/bp/auth/mini/start":
            return self._auth_mini_start()
        if p == "/bp/auth/mini/callback":
            return self._auth_mini_callback()
        if p == "/bp/auth/qr/poll":
            return self._auth_qr_poll()
        # /bp/img/<task>/<idx>?thumb=1 → web_serve 代理并缩图
        if p.startswith("/bp/img/"):
            parts = p[len("/bp/img/"):].split("/")
            if len(parts) == 2 and parts[0] and parts[1]:
                return self._proxy_image(parts[0], parts[1], "thumb=1" in (urlsplit(self.path).query or ""))
            return self._json(404, {"ok": False, "error": "not found"})
        if p.startswith("/bp/zip/"):
            match = re.fullmatch(r"/bp/zip/([A-Za-z0-9_-]{8,96})", p)
            keyrec = self._authenticated_key()
            if not keyrec:
                return self._api_error(401, "请先扫码登录", "login_required")
            if not match:
                return self._api_error(404, "没有可打包的图片", "not_found")
            try:
                archive = _task_image_zip(keyrec, match.group(1))
            except Exception:
                return self._api_error(500, "图片打包失败，请稍后重试", "zip_failed")
            if archive is None:
                return self._api_error(404, "没有可打包的图片", "not_found")
            payload, filename = archive
            return self._bytes(
                200,
                payload,
                "application/zip",
                filename,
                attachment=True,
            )
        if self._proxy_videos("GET"):
            return
        if self._proxy_tasks("GET"):
            return
        # 兼容 /bp/ 与 /，方便 nginx 反代前缀
        if p in ("/", "/bp", "/bp/", "/index.html"):
            return self._html(200, _render_page())
        if p.startswith("/bp/assets/"):
            name = p[len("/bp/assets/"):]
            if name in ASSET_NAMES:
                asset = ASSETS_DIR / name
                try:
                    data = asset.read_bytes()
                except OSError:
                    return self._json(404, {"ok": False, "error": "not found"})
                content_type = ASSET_TYPES.get(asset.suffix.lower())
                if not content_type:
                    return self._json(404, {"ok": False, "error": "not found"})
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                cache_control = "public, max-age=604800" if asset.suffix.lower() == ".webp" else "no-cache"
                self.send_header("Cache-Control", cache_control)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                try:
                    self.wfile.write(data)
                except Exception:
                    pass
                return
            return self._json(404, {"ok": False, "error": "not found"})
        if p == "/bp/skill/bampiao-skill.zip":
            return self._bytes(
                200,
                _skill_zip(),
                "application/zip",
                "bampiao-skill.zip",
                attachment=True,
            )
        if p == "/bp/skill/manifest.json":
            return self._bytes(
                200,
                _skill_manifest(),
                "application/json; charset=utf-8",
                "manifest.json",
            )
        if p in (
            "/bp/skill/SKILL.md",
            "/bp/skill/install.sh",
            "/bp/skill/install.ps1",
            "/bp/skill/install.py",
        ):
            name = p.rsplit("/", 1)[-1]
            try:
                data = (SKILL_DIR / name).read_bytes()
            except OSError:
                return self._json(404, {"ok": False, "error": "not found"})
            content_type = {
                "SKILL.md": "text/markdown; charset=utf-8",
                "install.sh": "text/x-shellscript; charset=utf-8",
                "install.ps1": "text/plain; charset=utf-8",
                "install.py": "text/x-python; charset=utf-8",
            }[name]
            return self._bytes(200, data, content_type, name)
        if p in ("/health", "/bp/health"):
            return self._json(200, {"ok": True, "model": MODEL})
        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        p = self.path.split("?")[0]
        if p == "/bp/auth/local/login":
            return self._auth_local_login()
        if p == "/bp/auth/phone/send":
            return self._auth_phone_send()
        if p == "/bp/auth/phone/verify":
            return self._auth_phone_verify()
        if p == "/bp/auth/qr/start":
            return self._auth_qr_start()
        if p == "/bp/auth/ai-key":
            return self._auth_ai_key()
        if p == "/bp/auth/logout":
            return self._auth_logout()
        if p == "/bp/feedback":
            return self._submit_feedback()
        if self._admin_feedback_post():
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._api_error(400, "请求长度无效", "bad_request")
        if n < 0 or n > 32 << 20:
            return self._api_error(413, "请求体不能超过 32MB", "body_too_large")
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        except Exception:
            return self._api_error(
                400,
                "请求无效，请刷新页面重试",
                "bad_request",
            )
        if self._proxy_videos("POST", raw_body):
            return
        if self._proxy_tasks("POST", raw_body):
            return
        if p not in ("/bp/me", "/me"):
            return self._json(404, {"ok": False, "error": "not found"})
        keyrec = self._authenticated_key()
        if not keyrec:
            return self._api_error(
                401,
                "请先扫码登录",
                "login_required",
            )
        try:
            return self._json(200, dict(ok=True, **_me(keyrec)))
        except Exception as exc:  # noqa: BLE001
            return self._api_error(
                500,
                "额度信息读取失败：%s" % exc,
                "me_failed",
            )

    def do_DELETE(self):
        if self._proxy_videos("DELETE"):
            return
        self._json(404, {"ok": False, "error": "not found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8792)
    a = ap.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), H)
    print("半瓢网页生图站：http://%s:%d/bp/  模型=%s" % (a.host, a.port, MODEL), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
