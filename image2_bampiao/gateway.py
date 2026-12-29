"""半瓢共享网关：把本机 HTTP 号池按 OpenAI 兼容接口借给局域网 / Tailscale 上的人。

设计（MVP）：
- 只借 HTTP 号池（vault 里的导入号），不碰浏览器 Plus 号。
- 只暴露 /v1/*（models、images/generations）；管理面板仍只绑 127.0.0.1，绝不对外。
- 调用方用 Authorization: Bearer <key>；每个 key 有「每日张数上限 + 并发上限」。
- 后端复用：httpgen.pool.ensure_token 取 token、httpgen.worker.run_image 出图、
  core.store 记录本地额度扣减；失败按号池顺序自动换下一个号。
"""
from __future__ import annotations

import concurrent.futures
import base64
import itertools
import json
import os
import random
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config as config_mod, locks, why
from .cloud import (
    api as cloud_api_mod,
    feedback as feedback_store,
    pool_monitor,
    runtime_pool,
    tasks as task_store,
    video_api as video_api_mod,
    video_policy,
    video_tasks,
    video_worker_api as video_worker_mod,
)
from .cloud.failures import (
    CONTENT_POLICY_ERROR_CODE, CONTENT_POLICY_MESSAGE, PolicyViolationError,
    TaskDeadlineExceeded, failure_fields, preferred_failure,
)
from .cloud.generated_images import InvalidImageError, normalize_b64_image, save_b64_image
from .cloud.generation_request import parse_generation_request, parse_quality
from .cloud.http_response import MAX_BODY_BYTES, daily_quota_response, ledger_unavailable_response
from .cloud.task_refs import persist_task_references
from .core import store as store_mod
from .httpgen import integration as hg
from .httpgen import pool, vault, worker
from .reference_images import (
    InpaintError,
    ReferenceImageError,
    blend_inpaint_result,
    prepare_inpaint_inputs,
    prepare_reference_images,
)

MODEL = "bampiao/image"
VIDEO_MODEL = "bampiao/video"
# GIF 动图走 gpt-image-2.6 系列（与 httpgen.integration.GIF_MODEL 同一模型）；PNG 仍用 gpt-image-2。
GIF_MODEL = "gpt-image-2.6"
GATEWAY_SKILL_URL = "https://hezhuzi.com/bp/skill/bampiao-skill.zip"
VALID_GROUPS = ("free", "plus", "pro")
GROUP_ORDER = {name: i for i, name in enumerate(VALID_GROUPS)}
_LOCK = threading.RLock()
# 超并发时请求排队等空位的最长时间（秒）。超过才返回 429。
# 一次出图 30-90 秒，排队给 15 分钟，足够消化一段突发（如一次发 40+ 条）。
QUEUE_WAIT = 900
# 活请求每 10 秒心跳续期一次；进程若崩溃，最后一份租约最多 60 秒后回收。
LEASE_TTL = 60.0
LEASE_HEARTBEAT_INTERVAL = 10.0
# cfg=None 的本地兼容路径仍用进程内集合；生产调用全部走 SQLite 共享租约。
_LOCAL_INUSE: set = set()
_INUSE_LOCK = threading.Lock()
_LIMIT_CACHE: dict[str, tuple[int, int]] = {}
_LEASE_WAIT_CONDITION = threading.Condition(threading.RLock())
_LEASE_WAITERS: dict[str, dict] = {}
_LEASE_WAITER_SEQUENCE = itertools.count(1)


class RenderQueueTimeoutError(RuntimeError):
    error_code = "server_busy"
    http_status = 503
    retryable_without_change = True

    def __init__(self):
        super().__init__("图片生成并发已满，排队超时；请稍后重试")


class UploadUnavailableError(RuntimeError):
    error_code = "upload_unavailable"
    http_status = 503
    retryable_without_change = True

    def __init__(self):
        super().__init__("参考图上传通道连续超时，已尝试多个账号；请稍后重新提交")


class _Lease:
    def __init__(self, cfg, table: str, token: str):
        self.cfg = cfg
        self.table = table
        self.token = token
        self._released = False
        self._stop = threading.Event()
        self._heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            name="bampiao-gateway-lease",
            daemon=True,
        )
        self._heartbeat.start()

    def _heartbeat_loop(self) -> None:
        while not self._stop.wait(float(LEASE_HEARTBEAT_INTERVAL)):
            _renew_lease(self.cfg, self.table, self.token)

    def release(self) -> None:
        if self._released:
            return
        self._stop.set()
        if self._heartbeat is not threading.current_thread():
            self._heartbeat.join(timeout=1.0)
        self._released = _remove_lease(self.cfg, self.table, self.token)
        if self.table == "request_leases":
            with _LEASE_WAIT_CONDITION:
                _LEASE_WAIT_CONDITION.notify_all()


class _AccountHold(str):
    """str 子类：保留账号 id 的旧调用方式，同时携带可释放的共享租约。"""

    def __new__(cls, account_id: str, lease: _Lease | None):
        obj = str.__new__(cls, account_id)
        obj.lease = lease
        return obj


@contextmanager
def _mutate_keys(cfg):
    """同一台机器上的 gateway/web/admin 进程串行执行密钥文件读改写。"""
    with _LOCK:
        with locks.exclusive(
            _keys_path(cfg).with_suffix(".lock"),
            timeout=15,
            what="共享网关密钥文件",
        ):
            yield


def _limits_path(cfg) -> Path:
    return Path(cfg.state_dir) / "gateway_limits.sqlite3"


def _limits_conn(cfg):
    p = _limits_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=0.25, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=250")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS request_leases ("
        "token TEXT PRIMARY KEY, key_id TEXT NOT NULL, "
        "acquired_at REAL NOT NULL, expires_at REAL NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS request_leases_key "
        "ON request_leases(key_id)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS account_leases ("
        "token TEXT PRIMARY KEY, account_id TEXT NOT NULL, "
        "acquired_at REAL NOT NULL, expires_at REAL NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS account_leases_account "
        "ON account_leases(account_id)"
    )
    return conn


def _remove_lease(cfg, table: str, token: str) -> bool:
    if table not in ("request_leases", "account_leases"):
        raise ValueError("unknown lease table")
    deadline = time.monotonic() + 2.0
    while True:
        conn = None
        try:
            conn = _limits_conn(cfg)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM %s WHERE token = ?" % table, (token,))
            conn.execute("COMMIT")
            return True
        except sqlite3.OperationalError:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.1, remaining))
        finally:
            if conn is not None:
                conn.close()


def _renew_lease(cfg, table: str, token: str) -> bool:
    """把仍在使用中的租约续到当前时间之后；失败留到下个心跳重试。"""
    if table not in ("request_leases", "account_leases"):
        raise ValueError("unknown lease table")
    conn = None
    try:
        conn = _limits_conn(cfg)
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "UPDATE %s SET expires_at = ? WHERE token = ?" % table,
            (time.time() + float(LEASE_TTL), token),
        )
        conn.execute("COMMIT")
        return cursor.rowcount > 0
    except sqlite3.OperationalError:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        return False
    finally:
        if conn is not None:
            conn.close()


def _try_request_lease(cfg, key_id: str, key_limit: int, global_limit: int):
    """原子检查全局 + 单密钥并发并插入租约；数据库忙时交给调用方重试。"""
    conn = None
    try:
        conn = _limits_conn(cfg)
        now = time.time()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM request_leases WHERE expires_at <= ?", (now,))
        total = conn.execute("SELECT COUNT(*) FROM request_leases").fetchone()[0]
        key_count = conn.execute(
            "SELECT COUNT(*) FROM request_leases WHERE key_id = ?", (key_id,)
        ).fetchone()[0]
        if total >= global_limit or (key_limit > 0 and key_count >= key_limit):
            conn.execute("COMMIT")
            return None
        token = "req-" + uuid.uuid4().hex
        conn.execute(
            "INSERT INTO request_leases(token, key_id, acquired_at, expires_at) "
            "VALUES (?, ?, ?, ?)",
            (token, key_id, now, now + LEASE_TTL),
        )
        conn.execute("COMMIT")
        return _Lease(cfg, "request_leases", token)
    except sqlite3.OperationalError:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        return None
    finally:
        if conn is not None:
            conn.close()


def _lease_active_counts(cfg) -> dict[str, int]:
    conn = None
    try:
        conn = _limits_conn(cfg)
        rows = conn.execute(
            "SELECT key_id, COUNT(*) FROM request_leases "
            "WHERE expires_at > ? GROUP BY key_id",
            (time.time(),),
        ).fetchall()
        return {str(key_id): int(count) for key_id, count in rows}
    except sqlite3.Error:
        return {}
    finally:
        if conn is not None:
            conn.close()


def _select_lease_waiter_locked(cfg, global_limit: int) -> str | None:
    scope = str(_limits_path(cfg).resolve())
    counts = _lease_active_counts(cfg)
    total = sum(counts.values())
    if global_limit > 0 and total >= global_limit:
        return None
    groups: dict[str, dict] = {}
    for waiter_id, waiter in _LEASE_WAITERS.items():
        if waiter["scope"] != scope or waiter["cancelled"]():
            continue
        key_id = waiter["key_id"]
        active = counts.get(key_id, 0)
        key_limit = waiter["key_limit"]
        if key_limit > 0 and active >= key_limit:
            continue
        group = groups.get(key_id)
        if group is None or waiter["sequence"] < group["sequence"]:
            groups[key_id] = {
                "waiter_id": waiter_id,
                "sequence": waiter["sequence"],
                "active": active,
            }
    if not groups:
        return None
    selected = min(
        groups.values(),
        key=lambda item: (item["active"], item["sequence"]),
    )
    return selected["waiter_id"]


def _wait_request_lease(
    cfg,
    key_id: str,
    key_limit: int,
    global_limit: int,
    cancelled=None,
):
    waiter_id = "wait-" + uuid.uuid4().hex
    waiter = {
        "scope": str(_limits_path(cfg).resolve()),
        "key_id": str(key_id),
        "key_limit": int(key_limit),
        "sequence": next(_LEASE_WAITER_SEQUENCE),
        "cancelled": cancelled or (lambda: False),
    }
    with _LEASE_WAIT_CONDITION:
        _LEASE_WAITERS[waiter_id] = waiter
        _LEASE_WAIT_CONDITION.notify_all()
    deadline = time.monotonic() + max(0.0, float(QUEUE_WAIT))
    try:
        while True:
            if cancelled is not None and cancelled():
                return None
            lease = None
            with _LEASE_WAIT_CONDITION:
                if _select_lease_waiter_locked(cfg, global_limit) == waiter_id:
                    lease = _try_request_lease(
                        cfg,
                        key_id,
                        key_limit,
                        global_limit,
                    )
            if lease is not None:
                return lease
            if cancelled is not None and cancelled():
                return None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            with _LEASE_WAIT_CONDITION:
                _LEASE_WAIT_CONDITION.wait(min(0.1, remaining))
    finally:
        with _LEASE_WAIT_CONDITION:
            _LEASE_WAITERS.pop(waiter_id, None)
            _LEASE_WAIT_CONDITION.notify_all()


def _try_account_hold(cfg, cands, skip: set, per_account_limit: int):
    conn = None
    try:
        conn = _limits_conn(cfg)
        now = time.time()
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM account_leases WHERE expires_at <= ?", (now,))
        for aid, _acc in cands:
            if aid in skip:
                continue
            count = conn.execute(
                "SELECT COUNT(*) FROM account_leases WHERE account_id = ?", (aid,)
            ).fetchone()[0]
            if count >= per_account_limit:
                continue
            token = "acc-" + uuid.uuid4().hex
            conn.execute(
                "INSERT INTO account_leases(token, account_id, acquired_at, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (token, aid, now, now + LEASE_TTL),
            )
            conn.execute("COMMIT")
            return _AccountHold(aid, _Lease(cfg, "account_leases", token))
        conn.execute("COMMIT")
        return None
    except sqlite3.OperationalError:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        return None
    finally:
        if conn is not None:
            conn.close()


def _acquire_account(
    cands,
    skip: set,
    cfg=None,
    cancelled=None,
    wait_timeout: float | None = None,
) -> str | None:
    """挑一个未占用账号。生产路径使用跨进程租约；cfg=None 保留进程内兼容。"""
    if cfg is None:
        if cancelled is not None and cancelled():
            return None
        with _INUSE_LOCK:
            for aid, _acc in cands:
                if aid in _LOCAL_INUSE or aid in skip:
                    continue
                _LOCAL_INUSE.add(aid)
                return _AccountHold(aid, None)
        return None

    per_account_limit = _gateway_limits(cfg)[1]
    deadline = time.monotonic() + max(
        0.0,
        float(QUEUE_WAIT if wait_timeout is None else wait_timeout),
    )
    while True:
        if cancelled is not None and cancelled():
            return None
        hold = _try_account_hold(cfg, cands, skip, per_account_limit)
        if hold is not None:
            return hold
        if cancelled is not None and cancelled():
            return None
        if all(aid in skip for aid, _acc in cands):
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(0.1, remaining))


def _release_account(hold) -> None:
    lease = getattr(hold, "lease", None)
    if lease is not None:
        lease.release()
        return
    with _INUSE_LOCK:
        _LOCAL_INUSE.discard(str(hold))


# ---------------------------------------------------------------- keys 管理
def _keys_path(cfg) -> Path:
    return Path(cfg.state_dir) / "gateway_keys.json"


def _user_groups_path(cfg) -> Path:
    return Path(cfg.state_dir) / "user_groups.json"


def _default_user_group() -> dict:
    return {
        "id": "free",
        "name": "免费",
        "is_default": True,
        "invite_code": "",
        "daily_limit": 100,
        "concurrency": 3,
        "pool_groups": ["free"],
        "enabled": True,
    }


def _read_json_strict(path: Path, default: dict, label: str) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("%s读取失败，已拒绝覆盖原文件" % label) from exc
    if not isinstance(value, dict):
        raise RuntimeError("%s格式无效，已拒绝覆盖原文件" % label)
    return value


def _mutate_user_groups(cfg):
    return locks.exclusive(
        _user_groups_path(cfg).with_suffix(".lock"),
        timeout=15,
        what="半瓢用户组配置",
    )


def _normalize_groups(groups) -> list[str]:
    """密钥分组去重并按免费优先的固定顺序保存。"""
    values = [groups] if isinstance(groups, str) else list(groups or [])
    seen = set()
    for value in values:
        group = str(value or "").strip().lower()
        if group not in VALID_GROUPS:
            raise ValueError("groups 只能包含 free、plus、pro")
        seen.add(group)
    return [group for group in VALID_GROUPS if group in seen]


def _normalize_accounts(accounts) -> list[str]:
    values = [accounts] if isinstance(accounts, str) else list(accounts or [])
    return list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))


def _limit_value(keyrec: dict, name: str, default: int) -> int:
    """读取密钥上限；0 或负数原样保留，由调用方解释为不限。"""
    try:
        return int(keyrec.get(name, default))
    except (TypeError, ValueError):
        return int(default)


def _gateway_limits(cfg) -> tuple[int, int]:
    """从 config.toml 读取全局/单账号保护值；每次调用重读，热改无等待窗口。"""
    path = getattr(cfg, "path", None)
    if path:
        try:
            fresh = config_mod.load(path)
            values = (
                int(fresh.gateway_global_concurrency),
                int(fresh.gateway_account_concurrency),
            )
            with _LOCK:
                _LIMIT_CACHE[str(path)] = values
            return values
        except Exception:
            # 编辑中的半截 TOML 不打断正在跑的请求；继续用最后一份有效值。
            with _LOCK:
                cached = _LIMIT_CACHE.get(str(path))
            if cached is not None:
                return cached
    return (
        int(getattr(cfg, "gateway_global_concurrency", 16)),
        int(getattr(cfg, "gateway_account_concurrency", 1)),
    )


def _reference_upload_settings(cfg) -> tuple[Path, int]:
    """Return the cross-process PUT lock directory and slot count."""
    path = getattr(cfg, "path", None)
    if path:
        try:
            fresh = config_mod.load(path)
            return (
                Path(fresh.state_dir) / "reference_upload_slots",
                max(0, int(fresh.gateway_reference_upload_concurrency)),
            )
        except Exception:
            pass
    return (
        Path(cfg.state_dir) / "reference_upload_slots",
        max(0, int(getattr(cfg, "gateway_reference_upload_concurrency", 4))),
    )


def _publish_render_limit(slot_dir: Path, slots: int, version_ns: int) -> None:
    slot_dir.mkdir(parents=True, exist_ok=True)
    limit_file = slot_dir / "render_limit"
    with locks.exclusive(
        slot_dir / "render_limit.lock",
        timeout=2,
        what="image render limit",
    ):
        current_version = -1
        current_limit = None
        try:
            current = json.loads(limit_file.read_text(encoding="ascii"))
            current_version = int(current.get("version_ns") or -1)
            current_limit = max(1, int(current.get("limit") or 0))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
        if current_version > int(version_ns):
            return
        if current_version == int(version_ns) and current_limit == int(slots):
            return
        temp_file = slot_dir / (
            "render_limit.%d.%s.tmp" % (os.getpid(), uuid.uuid4().hex)
        )
        temp_file.write_text(
            json.dumps(
                {"limit": int(slots), "version_ns": int(version_ns)},
                separators=(",", ":"),
            ),
            encoding="ascii",
        )
        os.replace(temp_file, limit_file)


def _render_settings(cfg) -> tuple[Path, int]:
    """Return the cross-process worker lock directory and image-slot count."""
    path = getattr(cfg, "path", None)
    if path:
        try:
            fresh = config_mod.load(path)
            slot_dir = Path(fresh.state_dir) / "render_slots"
            slots = max(1, int(fresh.gateway_render_concurrency))
            version_ns = path.stat().st_mtime_ns
            _publish_render_limit(slot_dir, slots, version_ns)
            return slot_dir, slots
        except Exception:
            pass
    slot_dir = Path(cfg.state_dir) / "render_slots"
    slots = max(1, int(getattr(cfg, "gateway_render_concurrency", 16)))
    _publish_render_limit(slot_dir, slots, 0)
    return slot_dir, slots


def _load(cfg) -> dict:
    p = _keys_path(cfg)
    d = _read_json_strict(p, {"keys": [], "usage": {}}, "网关密钥库")
    d.setdefault("keys", [])
    d.setdefault("usage", {})
    if not isinstance(d["keys"], list) or not isinstance(d["usage"], dict):
        raise RuntimeError("网关密钥库结构无效，已拒绝覆盖原文件")
    for keyrec in d["keys"]:
        if not isinstance(keyrec, dict):
            raise RuntimeError("网关密钥库含无效记录，已拒绝覆盖原文件")
        if "groups" in keyrec:
            keyrec["groups"] = _normalize_groups(keyrec.get("groups"))
        else:
            keyrec["groups"] = ["free"]
        keyrec["accounts"] = _normalize_accounts(keyrec.get("accounts"))
        keyrec.setdefault("user_group_id", "free")
        keyrec.setdefault("zhulin_user_id", "")
        keyrec.setdefault("zhulin_nickname", "")
        keyrec.setdefault("zhulin_avatar", "")
        keyrec.setdefault("note", "")
        keyrec.setdefault("custom_quota", False)
        keyrec.setdefault("source", "manual")
        keyrec.setdefault("created_at", 0)
    return d


def _save(cfg, d: dict) -> None:
    p = _keys_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def _normalize_user_group(raw: dict, *, existing_code: str = "") -> dict:
    if not isinstance(raw, dict):
        raise ValueError("用户组格式无效")
    group_id = str(raw.get("id") or "").strip().lower()
    if not group_id:
        group_id = "group-" + secrets.token_hex(4)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", group_id):
        raise ValueError("用户组 id 只能使用小写字母、数字、下划线或短横线")
    name = str(raw.get("name") or "").strip()[:40]
    if not name:
        raise ValueError("用户组名称不能为空")
    invite_code = str(raw.get("invite_code") or existing_code or "").strip()
    if invite_code and not re.fullmatch(r"[A-Za-z0-9_-]{6,16}", invite_code):
        raise ValueError("邀请码必须是 6-16 位字母、数字、下划线或短横线")
    try:
        daily_limit = int(raw.get("daily_limit", 100))
        concurrency = int(raw.get("concurrency", 3))
    except (TypeError, ValueError) as exc:
        raise ValueError("用户组额度与并发必须是整数") from exc
    return {
        "id": group_id,
        "name": name,
        "is_default": bool(raw.get("is_default", group_id == "free")),
        "invite_code": invite_code,
        "daily_limit": daily_limit,
        "concurrency": concurrency,
        "pool_groups": _normalize_groups(raw.get("pool_groups") or ["free"]),
        "enabled": bool(raw.get("enabled", True)),
    }


def _load_user_groups(cfg) -> dict:
    data = _read_json_strict(
        _user_groups_path(cfg),
        {"groups": [_default_user_group()]},
        "半瓢用户组配置",
    )
    raw_groups = data.get("groups")
    if not isinstance(raw_groups, list):
        raise RuntimeError("半瓢用户组配置结构无效，已拒绝覆盖原文件")
    groups = []
    ids = set()
    codes = set()
    for raw in raw_groups:
        group = _normalize_user_group(raw)
        if group["id"] in ids:
            raise RuntimeError("半瓢用户组 id 重复，已拒绝覆盖原文件")
        if group["invite_code"] and group["invite_code"] in codes:
            raise RuntimeError("半瓢用户组邀请码重复，已拒绝覆盖原文件")
        ids.add(group["id"])
        if group["invite_code"]:
            codes.add(group["invite_code"])
        groups.append(group)
    if "free" not in ids:
        groups.insert(0, _default_user_group())
    for group in groups:
        group["is_default"] = group["id"] == "free"
    return {"groups": groups}


def _save_user_groups(cfg, data: dict) -> None:
    p = _user_groups_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def list_user_groups(cfg) -> list[dict]:
    groups = list(_load_user_groups(cfg)["groups"])
    return sorted(groups, key=lambda group: (not group.get("is_default"), group["name"], group["id"]))


def _effective_entitlement(value: int) -> float:
    number = int(value)
    return float("inf") if number <= 0 else float(number)


def save_user_group(cfg, fields: dict) -> dict:
    """Create/update one user group and sync non-custom members atomically."""
    with _mutate_keys(cfg), _mutate_user_groups(cfg):
        group_data = _load_user_groups(cfg)
        groups = group_data["groups"]
        target_id = str(fields.get("id") or "").strip().lower()
        current = next((group for group in groups if group["id"] == target_id), None)
        if current is None and target_id and target_id != "free":
            raise ValueError("用户组不存在")
        normalized = _normalize_user_group(
            {**(current or {}), **fields, "id": target_id or ""},
            existing_code=(current or {}).get("invite_code", ""),
        )
        if not normalized["invite_code"]:
            codes = {group["invite_code"] for group in groups if group["invite_code"]}
            while True:
                candidate = secrets.token_urlsafe(7)[:10]
                if candidate not in codes:
                    normalized["invite_code"] = candidate
                    break
        if any(
            group["id"] != normalized["id"]
            and normalized["invite_code"]
            and group["invite_code"] == normalized["invite_code"]
            for group in groups
        ):
            raise ValueError("邀请码已存在")
        if current is None:
            groups.append(normalized)
        else:
            groups[groups.index(current)] = normalized

        if current is not None:
            keys_data = _load(cfg)
            for keyrec in keys_data["keys"]:
                if keyrec.get("user_group_id") != normalized["id"] or keyrec.get("custom_quota"):
                    continue
                keyrec["daily_limit"] = normalized["daily_limit"]
                keyrec["concurrency"] = normalized["concurrency"]
                keyrec["groups"] = list(normalized["pool_groups"])
            _save(cfg, keys_data)
        _save_user_groups(cfg, {"groups": groups})
        return normalized


def set_user_group_enabled(cfg, group_id: str, enabled: bool) -> dict:
    target = next(
        (group for group in list_user_groups(cfg) if group["id"] == str(group_id).strip().lower()),
        None,
    )
    if target is None:
        raise ValueError("用户组不存在")
    return save_user_group(cfg, {**target, "enabled": bool(enabled)})


class ZhulinKeyDisabledError(RuntimeError):
    pass


def ensure_zhulin_user_key(cfg, user: dict, *, invite: str = "") -> dict:
    """Return one durable Bampiao key for one Zhulin user, creating/upgrading atomically."""
    zhulin_user_id = str(user.get("user_id") or user.get("zhulin_user_id") or "").strip()
    if not zhulin_user_id:
        raise ValueError("竹林用户 ID 为空")
    nickname = str(user.get("nickname") or "").strip()[:40]
    avatar = str(user.get("avatar") or "").strip()[:1000]
    invite_code = str(invite or "").strip()
    with _mutate_keys(cfg), _mutate_user_groups(cfg):
        groups = list_user_groups(cfg)
        group_by_id = {group["id"]: group for group in groups}
        default_group = group_by_id.get("free") or _default_user_group()
        invite_group = next(
            (
                group for group in groups
                if invite_code and group.get("enabled") and group.get("invite_code") == invite_code
            ),
            None,
        )
        keys_data = _load(cfg)
        current = next(
            (keyrec for keyrec in keys_data["keys"] if str(keyrec.get("zhulin_user_id") or "") == zhulin_user_id),
            None,
        )
        if current is not None and not current.get("enabled", True):
            raise ZhulinKeyDisabledError("这个竹林账号的半瓢密钥已停用")
        now = time.time()
        if current is None:
            target = invite_group or default_group
            existing_keys = {str(keyrec.get("key") or "") for keyrec in keys_data["keys"]}
            while True:
                raw_key = "bp-" + secrets.token_hex(16)
                if raw_key not in existing_keys:
                    break
            current = {
                "id": uuid.uuid4().hex[:12],
                "name": nickname or "竹林用户",
                "key": raw_key,
                "enabled": True,
                "daily_limit": int(target["daily_limit"]),
                "concurrency": int(target["concurrency"]),
                "groups": list(target["pool_groups"]),
                "accounts": [],
                "user_group_id": target["id"],
                "zhulin_user_id": zhulin_user_id,
                "zhulin_nickname": nickname,
                "zhulin_avatar": avatar,
                "note": "",
                "custom_quota": False,
                "source": "zhulin_auto",
                "created_at": now,
            }
            keys_data["keys"].append(current)
            _save(cfg, keys_data)
            return {
                "keyrec": _with_effective_key_view(current, group_by_id.get(target["id"], target)),
                "is_new": True,
                "upgraded": False,
            }

        changed = False
        if nickname and current.get("zhulin_nickname") != nickname:
            current["zhulin_nickname"] = nickname
            current["name"] = nickname
            changed = True
        if avatar and current.get("zhulin_avatar") != avatar:
            current["zhulin_avatar"] = avatar
            changed = True
        upgraded = False
        if invite_group:
            current_daily = _limit_value(current, "daily_limit", default_group["daily_limit"])
            current_conc = _limit_value(current, "concurrency", default_group["concurrency"])
            target_daily = int(invite_group["daily_limit"])
            target_conc = int(invite_group["concurrency"])
            target_eff = (_effective_entitlement(target_daily), _effective_entitlement(target_conc))
            current_eff = (_effective_entitlement(current_daily), _effective_entitlement(current_conc))
            if (
                target_eff[0] >= current_eff[0]
                and target_eff[1] >= current_eff[1]
                and target_eff != current_eff
            ):
                current.update({
                    "user_group_id": invite_group["id"],
                    "daily_limit": target_daily,
                    "concurrency": target_conc,
                    "groups": list(invite_group["pool_groups"]),
                    "custom_quota": False,
                })
                upgraded = changed = True
        if changed:
            _save(cfg, keys_data)
        return {
            "keyrec": _with_effective_key_view(current, group_by_id.get(current.get("user_group_id"), default_group)),
            "is_new": False,
            "upgraded": upgraded,
        }


def _with_effective_key_view(keyrec: dict, group: dict) -> dict:
    result = dict(keyrec)
    result["user_group"] = {
        "id": group.get("id", "free"),
        "name": group.get("name", "免费"),
    }
    return result


def _apply_user_group(keyrec: dict, groups: dict, user_group_id: str) -> None:
        group_id = str(user_group_id).strip().lower()
        group = groups.get(group_id)
        if group is None:
            raise ValueError("用户组不存在")
        keyrec["user_group_id"] = group_id
        keyrec["daily_limit"] = int(group["daily_limit"])
        keyrec["concurrency"] = int(group["concurrency"])
        keyrec["groups"] = list(group["pool_groups"])
        keyrec["custom_quota"] = False


def update_key_member(
    cfg,
    key_id: str,
    *,
    user_group_id: str | None = None,
    note: str | None = None,
    daily_limit: int | None = None,
    concurrency: int | None = None,
) -> dict | None:
    with _mutate_keys(cfg), _mutate_user_groups(cfg):
        groups = {group["id"]: group for group in _load_user_groups(cfg)["groups"]}
        data = _load(cfg)
        keyrec = next((row for row in data["keys"] if row.get("id") == key_id), None)
        if keyrec is None:
            return None
        if user_group_id is not None:
            _apply_user_group(keyrec, groups, user_group_id)
        if note is not None:
            keyrec["note"] = str(note).strip()[:120]
        if daily_limit is not None:
            keyrec["daily_limit"] = int(daily_limit)
            keyrec["custom_quota"] = True
        if concurrency is not None:
            keyrec["concurrency"] = int(concurrency)
            keyrec["custom_quota"] = True
        _save(cfg, data)
        return _with_effective_key_view(
            keyrec,
            groups.get(keyrec.get("user_group_id"), groups.get("free", _default_user_group())),
        )
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def add_key(cfg, name: str, daily: int = 100, concurrency: int = 4, key: str | None = None,
            groups=None, accounts=None) -> dict:
    with _mutate_keys(cfg):
        d = _load(cfg)
        rec = {
            "id": uuid.uuid4().hex[:12],
            "name": (name or "friend").strip()[:30],
            "key": key or ("bp-" + secrets.token_hex(16)),
            "enabled": True,
            "daily_limit": int(daily),
            "concurrency": int(concurrency),
            "groups": _normalize_groups(["free"] if groups is None else groups),
            "accounts": _normalize_accounts(accounts),
            "user_group_id": "free",
            "zhulin_user_id": "",
            "zhulin_nickname": "",
            "zhulin_avatar": "",
            "note": "",
            "custom_quota": False,
            "source": "manual",
            "created_at": time.time(),
        }
        d["keys"].append(rec)
        _save(cfg, d)
        return rec


def list_keys(cfg) -> list:
    with _LOCK:
        return list(_load(cfg)["keys"])


def update_key_record(
    cfg,
    ident: str,
    *,
    name: str,
    daily: int,
    concurrency: int,
    groups: list[str],
    accounts: list[str],
    enabled: bool,
    user_group_id: str | None = None,
) -> dict:
    """Apply one key edit atomically so gateway workers see it immediately."""
    normalized_groups = _normalize_groups(groups)
    if not normalized_groups:
        raise ValueError("至少允许一个账号组")
    normalized_accounts = _normalize_accounts(accounts)
    group_lock = _mutate_user_groups(cfg) if user_group_id is not None else nullcontext()
    with _mutate_keys(cfg), group_lock:
        data = _load(cfg)
        record = next(
            (
                item
                for item in data.get("keys", [])
                if ident in (item.get("id"), item.get("name"))
            ),
            None,
        )
        if record is None:
            raise KeyError(ident)
        record["name"] = str(name or "").strip()[:30]
        if not record["name"]:
            raise ValueError("名字不能为空")
        quota_changed = (
            int(record.get("daily_limit") or 0) != int(daily)
            or int(record.get("concurrency") or 0) != int(concurrency)
        )
        record["daily_limit"] = int(daily)
        record["concurrency"] = int(concurrency)
        record["groups"] = normalized_groups
        record["accounts"] = normalized_accounts
        record["enabled"] = bool(enabled)
        if quota_changed:
            record["custom_quota"] = True
        if user_group_id is not None:
            user_groups = {group["id"]: group for group in _load_user_groups(cfg)["groups"]}
            _apply_user_group(record, user_groups, user_group_id)
            record["daily_limit"] = int(daily)
            record["concurrency"] = int(concurrency)
            record["custom_quota"] = True
        _save(cfg, data)
        return dict(record)


def rm_key(cfg, ident: str) -> int:
    with _mutate_keys(cfg):
        d = _load(cfg)
        before = len(d["keys"])
        d["keys"] = [k for k in d["keys"]
                     if ident not in (k.get("id"), k.get("name"), k.get("key"))]
        _save(cfg, d)
        return before - len(d["keys"])


def rename_key(cfg, ident: str, name: str) -> int:
    target = str(name or "").strip()[:30]
    if not target:
        raise ValueError("名字不能为空")
    with _mutate_keys(cfg):
        data = _load(cfg)
        changed = 0
        for keyrec in data.get("keys", []):
            if ident in (keyrec.get("id"), keyrec.get("name")):
                keyrec["name"] = target
                changed += 1
        if changed:
            _save(cfg, data)
        return changed


def set_limit(cfg, ident: str, daily=None, concurrency=None) -> int:
    with _mutate_keys(cfg):
        d = _load(cfg)
        n = 0
        for k in d["keys"]:
            if ident in (k.get("id"), k.get("name")):
                if daily is not None:
                    k["daily_limit"] = int(daily)
                    k["custom_quota"] = True
                if concurrency is not None:
                    k["concurrency"] = int(concurrency)
                    k["custom_quota"] = True
                n += 1
        _save(cfg, d)
        return n


def upgrade_enabled_key_concurrency(cfg, *, target: int = 4) -> int:
    """Raise legacy enabled-key limits to the v3 default; unlimited stays unlimited."""
    wanted = max(1, int(target))
    changed = 0
    with _mutate_keys(cfg):
        data = _load(cfg)
        for keyrec in data.get("keys", []):
            if not keyrec.get("enabled", True):
                continue
            try:
                current = int(keyrec.get("concurrency", 0))
            except (TypeError, ValueError):
                current = 0
            if 0 < current < wanted:
                keyrec["concurrency"] = wanted
                changed += 1
        if changed:
            _save(cfg, data)
    return changed


def set_groups(cfg, ident: str, groups) -> int:
    """设置密钥允许的账号组；老密钥缺失时按 free 读取。"""
    normalized = _normalize_groups(groups)
    with _mutate_keys(cfg):
        d = _load(cfg)
        n = 0
        for keyrec in d["keys"]:
            if ident in (keyrec.get("id"), keyrec.get("name")):
                keyrec["groups"] = normalized
                n += 1
        _save(cfg, d)
        return n


def set_accounts(cfg, ident: str, accounts) -> int:
    """设置 plus/pro 账号白名单；free 组永远忽略这个列表。"""
    normalized = _normalize_accounts(accounts)
    with _mutate_keys(cfg):
        d = _load(cfg)
        n = 0
        for keyrec in d["keys"]:
            if ident in (keyrec.get("id"), keyrec.get("name")):
                keyrec["accounts"] = normalized
                n += 1
        _save(cfg, d)
        return n


def set_enabled(cfg, ident: str, on: bool) -> int:
    """启用/停用一个分享 key。"""
    with _mutate_keys(cfg):
        d = _load(cfg)
        n = 0
        for k in d["keys"]:
            if ident in (k.get("id"), k.get("name")):
                k["enabled"] = bool(on)
                n += 1
        _save(cfg, d)
        return n


def _find_key(d: dict, token: str):
    for k in d.get("keys", []):
        if k.get("enabled", True) and secrets.compare_digest(str(k.get("key", "")), token):
            return k
    return None


def authenticate_key(cfg, token: str) -> dict | None:
    """Look up an enabled key by its bearer token."""
    return _find_key(_load(cfg), token)


def get_key_by_id(cfg, key_id: str, *, enabled_only: bool = True) -> dict | None:
    """Read the current key record; sessions require an enabled record."""
    return next(
        (
            key for key in _load(cfg).get("keys", [])
            if key.get("id") == key_id and (not enabled_only or key.get("enabled", True))
        ),
        None,
    )


def key_quota_limits(keyrec: dict) -> tuple[int, int]:
    """Return configured daily and request concurrency limits (0 means unlimited)."""
    return _limit_value(keyrec, "daily_limit", 100), _limit_value(keyrec, "concurrency", 4)


def _current_daily_limit(cfg, keyrec: dict) -> int:
    """Read the key's current daily image limit from the live key file."""
    current = get_key_by_id(cfg, keyrec.get("id"))
    if current is None:
        raise RuntimeError("密钥已停用或不存在")
    return _limit_value(current, "daily_limit", 100)


def _reserve(cfg, keyrec: dict, cancelled=None):
    """获取共享并发租约。每日额度已在任务受理事务中预占。

    2026-11-15：超并发不再立即 429，改成**排队等空位**（最多 QUEUE_WAIT 秒）。
    专业生图产品是"排队"体验：请求进来先等，有并发空位就出图，等太久才拒。
    2026-11-21：0/负数=不限；全局与单密钥并发使用 SQLite 共享租约，跨 gateway/web
    进程生效。每次 reserve 都重读密钥文件与 config.toml，修改无需重启。
    """
    kid = keyrec["id"]
    current = get_key_by_id(cfg, kid)
    if current is None:
        return False, "invalid_key", None

    key_limit = _limit_value(current, "concurrency", 4)
    global_limit, _account_limit = _gateway_limits(cfg)
    lease = _wait_request_lease(
        cfg,
        kid,
        key_limit,
        global_limit,
        cancelled=cancelled,
    )
    if lease is None:
        if cancelled is not None and cancelled():
            return False, "cancelled", None
        return False, "busy", None

    # 排队期间配置可能已热改；拿到租约后再用最新文件复核。
    if cancelled is not None and cancelled():
        lease.release()
        return False, "cancelled", None
    if get_key_by_id(cfg, kid) is None:
        lease.release()
        return False, "invalid_key", None
    return True, "", lease


# ---------------------------------------------------------------- 出图（复用 httpgen）
def _candidates(cfg, keyrec: dict | None = None):
    v = hg.get_vault(cfg)
    try:
        rows = v.load()
    except Exception:
        rows = []
    db_path = task_store.database_path(cfg)
    try:
        runtime_pool.sync_from_vault(cfg, rows)
    except Exception:
        pass
    runtime = runtime_pool.get_all(db_path)
    store = store_mod.Store(cfg)
    allowed_groups = set(
        _normalize_groups(keyrec.get("groups", ["free"])) if keyrec is not None else VALID_GROUPS
    )
    account_allowlist = set(_normalize_accounts(keyrec.get("accounts"))) if keyrec is not None else set()
    now = time.time()
    tiers: dict[int, list[tuple]] = {0: [], 1: [], 2: []}
    for a in rows:
        if not a.get("enabled", True):
            continue
        aid = a.get("id")
        group = vault.account_group(a)
        if group not in allowed_groups:
            continue
        if group in ("plus", "pro") and account_allowlist and aid not in account_allowlist:
            continue
        live = runtime.get(str(aid))
        if live is None:
            continue
        if live.get("state") in ("suspect_dead", "recovering", "disabled"):
            continue
        if float(live.get("cooldown_until") or 0) > now:
            continue
        if not a.get("access_token"):
            continue
        try:
            st = store.account(aid)
        except Exception:
            continue
        if not getattr(st, "enabled", True):
            continue
        cd = getattr(st, "cooldown_until", 0) or 0
        if cd and cd > now:
            continue
        # Runtime quota is authoritative after successful renders; static vault/store
        # values are only fallbacks for rows created before schema v3.
        vq = live.get("quota")
        if vq is None:
            vq = a.get("quota")
        sq = getattr(st, "image_quota", None)
        eff = vq if vq is not None else sq
        try:
            if eff is not None and int(eff) <= 0:
                continue
        except (TypeError, ValueError):
            pass
        health = float(live.get("health_score") or 70.0)
        fail_streak = int(live.get("fail_streak") or 0)
        state = str(live.get("state") or "stale")
        if health >= 55 and fail_streak == 0:
            tier = 0
        elif state in ("healthy", "stale", "cooling"):
            tier = 1
        else:
            tier = 2
        last_used = float(live.get("last_used_at") or 0.0)
        # A tiny jitter prevents concurrent requests from all choosing the same
        # handful of long-idle accounts while preserving least-recently-used order.
        spread = last_used + random.uniform(-10.0, 10.0)
        tiers[tier].append((GROUP_ORDER[group], spread, -health, aid, a))

    out = []
    for tier in (0, 1, 2):
        tiers[tier].sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        out.extend(tiers[tier])
    return [(aid, a) for _, _, _, aid, a in out]


def _classify_worker_failure(result: dict) -> dict:
    code = str(result.get("error_code") or "").strip().lower()
    status = int(result.get("http_status") or 0)
    text = str(result.get("error") or "")
    low = text.lower()
    try:
        why_cls = why.classify(text, code).cls
    except Exception:
        why_cls = "other"
    if code == "content_policy_violation" or why_cls == "policy":
        return {
            "error_class": "policy", "error_code": code or "content_policy_violation",
            "error": CONTENT_POLICY_MESSAGE,
            "fast": False, "cooldown": 0.0,
        }
    if code == "render_slot_timeout":
        return {
            "error_class": "capacity", "error_code": "server_busy",
            "error": "图片生成并发已满，排队超时；请稍后重试",
            "fast": False, "cooldown": 0.0,
        }
    if code in (
        "upload_control_network",
        "upload_transfer_network",
        "upload_confirm_network",
        "upload_budget_timeout",
    ):
        return {
            "error_class": "network",
            "error_code": code,
            "error": "参考图上传连接超时，已自动切换账号重试",
            "fast": True,
            "cooldown": 0.0,
            "upload_network": True,
        }
    if status == 401 or code in ("unauthorized", "token_invalidated", "token_revoked") or any(
        key in low for key in ("http 401", "unauthorized", "token_invalidated", "token_revoked")
    ):
        return {
            "error_class": "auth_401", "error_code": code or "unauthorized",
            "error": "账号登录状态失效", "fast": True, "cooldown": 0.0,
        }
    if code == "rate_limited" or why_cls == "quota":
        return {
            "error_class": "quota", "error_code": code or "rate_limited",
            "error": "这个账号的生成额度已用完", "fast": True,
            "cooldown": _cooldown_from_result(result, 6 * 60 * 60),
        }
    if code in ("handshake_timeout", "network_error") or why_cls == "network" or any(
        key in low for key in (
            "boringssl", "ssl_error", "curl: (35)", "curl: (56)",
            "connection closed", "connection reset", "proxy",
        )
    ):
        return {
            "error_class": "network", "error_code": code or "network_error",
            "error": "网络连接中断，已自动切换通道", "fast": True,
            "cooldown": 30.0,
        }
    if code in ("timeout", "stream_timeout"):
        return {
            "error_class": "timeout", "error_code": code,
            "error": "本次生成超时，已自动切换通道", "fast": False,
            "cooldown": 300.0,
        }
    if code == "invalid_image" or "不是有效图像" in text:
        return {
            "error_class": "invalid_image",
            "error_code": "invalid_image",
            "error": "上游返回内容不是有效图像，已自动切换通道",
            "fast": True,
            "cooldown": 30.0,
        }
    return {
        "error_class": "other", "error_code": code or "upstream_error",
        "error": why.explain(text, "") if text else "这次出图没有完成",
        "fast": False, "cooldown": 180.0,
    }


def _cooldown_from_result(result: dict, default: float) -> float:
    raw = result.get("retry_after") or result.get("restore_at") or result.get("reset_after")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return min(24 * 60 * 60, max(60.0, float(raw)))
    text = str(raw or "")
    match = re.search(r"(\d+(?:\.\d+)?)\s*(h|m|s|小时|分钟|秒)", text, re.I)
    if not match:
        return float(default)
    value = float(match.group(1))
    unit = match.group(2).lower()
    factor = 3600.0 if unit in ("h", "小时") else 60.0 if unit in ("m", "分钟") else 1.0
    return min(24 * 60 * 60, max(60.0, value * factor))


def _record_account_failure(cfg, store, aid: str, account: dict, failure: dict) -> None:
    cls = str(failure.get("error_class") or "other")
    message = str(failure.get("error") or "出图失败")
    cooldown = float(failure.get("cooldown") or 0.0)
    if failure.get("upload_network"):
        return
    db_path = task_store.database_path(cfg)
    if cls == "policy":
        try:
            runtime_pool.record_policy_neutral(db_path, aid)
        except Exception:
            pass
        return
    if cls == "capacity":
        return
    try:
        v = hg.get_vault(cfg)
        if cls == "auth_401":
            v.update(
                aid,
                access_token="",
                refresh_token="",
                last_error=message[:200],
            )
        elif cls == "quota":
            v.update(
                aid,
                quota=0,
                cooldown_until=time.time() + cooldown,
                last_error=message[:200],
            )
        else:
            v.update(
                aid,
                cooldown_until=time.time() + cooldown,
                last_error=message[:200],
            )
    except Exception:
        pass
    try:
        runtime_pool.record_failure(
            db_path,
            aid,
            err_class=cls,
            err_msg=message,
            cooldown_secs=cooldown,
            has_totp=bool(account.get("totp")),
        )
    except Exception:
        pass
    try:
        state = store.account(aid)
        state.cooldown_until = time.time() + max(1.0, cooldown or 30.0)
        if cls == "quota" and hasattr(state, "image_quota"):
            state.image_quota = 0
        store.save_account(state)
    except Exception:
        pass


def _emit_attempt(callback, attempt: int, aid: str, started_at: float, result: dict) -> None:
    if callback is None:
        return
    ok = bool(result.get("ok"))
    timings = result.get("timings") if isinstance(result.get("timings"), dict) else {}
    record = {
        "attempt": int(attempt),
        "account_id": str(aid),
        "stage": "generating" if ok else "retrying",
        "ok": ok,
        "error_class": str(result.get("error_class") or ""),
        "error_code": str(result.get("error_code") or ""),
        "error": "" if ok else str(result.get("error") or ""),
        "failure_stage": str(result.get("failure_stage") or ""),
        "elapsed_s": round(max(0.0, time.monotonic() - started_at), 3),
        "ts": time.time(),
    }
    for name in (
        "ref_count", "ref_unique_count", "ref_source_bytes", "ref_upload_bytes",
        "ref_prepare_ms", "ref_fallback_count", "upload_wait_ms", "upload_control_ms",
        "upload_put_ms", "upload_confirm_ms", "upload_count", "upload_bytes",
        "render_wait_ms", "render_slot_index", "render_concurrency_limit",
    ):
        value = timings.get(name, result.get(name))
        if value is not None:
            record[name] = value
    try:
        callback(record)
    except Exception:
        pass


def render_once(
    cfg,
    prompt: str,
    timeout: float = 180.0,
    *,
    size: str = "",
    quality: str | None = None,
    images: list | None = None,
    masks: list | None = None,
    keyrec: dict | None = None,
    cancel_requested=None,
    anim: bool = False,
    total_budget: float | None = None,
    handshake_timeout: float = 18.0,
    render_timeout: float = 115.0,
    on_attempt=None,
    policy_stop_path: str = "",
):
    """Run one image inside the global 16-slot render budget."""
    budget = float(total_budget if total_budget is not None else timeout or 300.0)
    budget = min(600.0, max(1.0, budget))
    deadline = time.monotonic() + budget
    if images and not getattr(images, "prepared", False):
        try:
            images = prepare_reference_images(images)
        except ValueError as exc:
            raise RuntimeError("参考图处理失败：%s" % exc) from exc

    remaining = max(1.0, deadline - time.monotonic())
    return _render_once_unlimited(
        cfg,
        prompt,
        timeout=remaining,
        size=size,
        quality=quality,
        images=images,
        masks=masks,
        keyrec=keyrec,
        cancel_requested=cancel_requested,
        anim=anim,
        total_budget=remaining,
        handshake_timeout=handshake_timeout,
        render_timeout=render_timeout,
        on_attempt=on_attempt,
        policy_stop_path=policy_stop_path,
    )


def _attempt_time_plan(current_remaining: float, render_timeout: float, reference_count: int):
    reference_count = max(0, int(reference_count))
    upload_reserve = 0.0
    if reference_count:
        upload_reserve = min(
            min(90.0, max(30.0, 20.0 * reference_count)),
            max(0.0, current_remaining - 10.0),
        )
    poll_timeout = min(
        float(render_timeout),
        max(5.0, current_remaining - upload_reserve - 2.0),
    )
    upload_available = max(5.0, current_remaining - poll_timeout - 5.0)
    per_upload_timeout = max(
        5.0,
        min(60.0, upload_available / max(1, reference_count)),
    )
    upload_control_timeout = max(10.0, min(30.0, per_upload_timeout))
    upload_budget = (
        min(upload_available, max(5.0, per_upload_timeout * reference_count))
        if reference_count
        else 0.0
    )
    return poll_timeout, per_upload_timeout, upload_control_timeout, upload_budget


def _render_once_unlimited(
    cfg,
    prompt: str,
    timeout: float = 180.0,
    *,
    size: str = "",
    quality: str | None = None,
    images: list | None = None,
    masks: list | None = None,
    keyrec: dict | None = None,
    cancel_requested=None,
    anim: bool = False,
    total_budget: float | None = None,
    handshake_timeout: float = 18.0,
    render_timeout: float = 115.0,
    on_attempt=None,
    policy_stop_path: str = "",
):
    """从 HTTP 号池挑号出图，返回 (b64, account_id)。失败抛异常。
    size: 如 "1024x1024"/"1024x1536"/"1536x1024"；images: 参考图列表（每项为 bytes 或 data URI）。
    anim=True 出 GIF 动图（走 gpt-image-2.6 系列，输出 format=gif）；否则出 PNG。"""
    quality = parse_quality(quality, gif=anim)
    store = store_mod.Store(cfg)
    cands = _candidates(cfg, keyrec)
    if not cands:
        raise RuntimeError("没有可用的导入号（都在冷却 / 停用 / 0 额度）")
    last = ""
    budget = float(total_budget if total_budget is not None else timeout or 300.0)
    budget = min(600.0, max(1.0, budget))
    deadline = time.monotonic() + budget
    if images and not getattr(images, "prepared", False):
        try:
            images = prepare_reference_images(images)
        except ValueError as exc:
            raise RuntimeError("参考图处理失败：%s" % exc) from exc
    ref_stats = dict(getattr(images, "stats", {}) or {})

    def _attempt_with_refs(payload: dict) -> dict:
        value = dict(payload)
        value.update(ref_stats)
        return value
    # 参考图规范化成 image_worker 要的 dict 列表 [{b64,filename,mime_type}]
    _imgs = None
    if images:
        import base64 as _b64
        _imgs = []
        for i, im in enumerate(images, 1):
            raw = None
            mime = "image/png"
            if isinstance(im, (bytes, bytearray)):
                raw = bytes(im)
            elif isinstance(im, str) and im.startswith("data:"):
                try:
                    head, b64part = im.split(",", 1)
                    raw = _b64.b64decode(b64part)
                    mime = head.split(";")[0].replace("data:", "") or "image/png"
                except Exception:
                    raw = None
            if raw:
                _imgs.append({"b64": _b64.b64encode(raw).decode("ascii"),
                              "filename": "ref%d.png" % i, "mime_type": mime})
        if not _imgs:
            _imgs = None
    _masks = None
    if masks:
        import base64 as _b64
        _masks = []
        for i, value in enumerate(masks, 1):
            raw = None
            if isinstance(value, (bytes, bytearray)):
                raw = bytes(value)
            elif isinstance(value, str) and value.startswith("data:"):
                try:
                    _head, b64part = value.split(",", 1)
                    raw = _b64.b64decode(b64part)
                except Exception:
                    raw = None
            if raw:
                _masks.append({
                    "b64": _b64.b64encode(raw).decode("ascii"),
                    "filename": "mask%d.png" % i,
                    "mime_type": "image/png",
                })
        if not _masks:
            _masks = None
    # Fast failures rotate immediately; slow generation failures get a smaller
    # budget so a dead route cannot consume the whole user request.
    tried = set()
    attempts = 0
    fast_failures = 0
    slow_failures = 0
    upload_failures = 0
    last_failure = None
    while attempts < 10:
        if cancel_requested is not None and cancel_requested():
            break
        remaining = deadline - time.monotonic()
        if remaining < 5.0:
            break
        attempts += 1
        aid = _acquire_account(
            cands,
            tried,
            cfg=cfg,
            cancelled=cancel_requested,
            wait_timeout=max(1.0, remaining - 2.0),
        )
        if aid is None:
            if cancel_requested is not None and cancel_requested():
                break
            if len(tried) >= len(cands):
                break
            if deadline - time.monotonic() < 20.0:
                break
            time.sleep(0.2)
            continue
        tried.add(aid)
        try:
            runtime_pool.mark_used(task_store.database_path(cfg), str(aid))
        except Exception:
            pass
        a = next((x[1] for x in cands if x[0] == aid), {})
        started_at = time.monotonic()
        try:
            remaining = deadline - time.monotonic()
            hs_timeout = min(
                float(handshake_timeout),
                max(3.0, remaining - 2.0),
            )
            ref_count = len(_imgs or [])
            upload_slot_dir, upload_slots = _reference_upload_settings(cfg)
            render_slot_dir, render_slots = _render_settings(cfg)
            (
                poll_timeout,
                per_upload_timeout,
                upload_control_timeout,
                upload_budget,
            ) = _attempt_time_plan(remaining, render_timeout, ref_count)
            tok = pool.ensure_token(hg.get_vault(cfg), aid, allow_login=False)
            if not tok.get("ok"):
                last = "登录失败：%s" % (tok.get("error") or "")
                failure = {"error_class": "auth_401", "error": "账号登录状态失效"}
                _record_account_failure(cfg, store, str(aid), a, failure)
                fast_failures += 1
                _emit_attempt(on_attempt, attempts, aid, started_at, _attempt_with_refs(failure))
                if fast_failures >= 8:
                    break
                continue
            _model = GIF_MODEL if anim else "gpt-image-2"
            _fmt = "gif" if anim else "png"
            r = worker.run_image(tok["access_token"], prompt, model=_model,
                                 size=size or "", quality=quality,
                                 images=_imgs, output_format=_fmt,
                                 masks=_masks,
                                 proxy=a.get("proxy") or "", timeout=poll_timeout,
                                 handshake_timeout=hs_timeout,
                                 upload_control_timeout=upload_control_timeout,
                                 upload_transfer_timeout=per_upload_timeout,
                                 upload_budget=upload_budget,
                                 upload_slot_dir=str(upload_slot_dir),
                                 upload_concurrency=upload_slots,
                                 render_slot_dir=str(render_slot_dir),
                                 render_concurrency=render_slots,
                                 render_wait_timeout=max(1.0, remaining - 5.0),
                                 policy_stop_path=policy_stop_path)
            if r.get("ok") and r.get("data"):
                try:
                    image = normalize_b64_image(
                        r["data"][0].get("b64_json") or "",
                        anim=anim,
                    )
                except InvalidImageError:
                    failure = _classify_worker_failure({
                        "error_code": "invalid_image",
                        "error": "上游返回内容不是有效图像",
                    })
                    last = failure["error"]
                    _record_account_failure(cfg, store, str(aid), a, failure)
                    _emit_attempt(on_attempt, attempts, aid, started_at, _attempt_with_refs(failure))
                    fast_failures += 1
                    if fast_failures >= 8:
                        break
                    continue
                b64 = image.b64_json
                try:
                    st = store.account(aid)
                    q = getattr(st, "image_quota", None)
                    if q is not None:
                        st.image_quota = max(0, int(q) - 1)
                        store.save_account(st)
                except Exception:
                    pass
                try:
                    runtime_pool.record_success(
                        task_store.database_path(cfg),
                        str(aid),
                        latency_s=max(
                            0.0,
                            time.monotonic()
                            - started_at
                            - float((r.get("timings") or {}).get("render_wait_ms") or 0.0) / 1000.0,
                        ),
                    )
                except Exception:
                    pass
                _emit_attempt(on_attempt, attempts, aid, started_at, _attempt_with_refs(r))
                return b64, str(aid)
            failure = _classify_worker_failure(r)
            failure["failure_stage"] = str(r.get("failure_stage") or failure.get("failure_stage") or "")
            failure["timings"] = r.get("timings") or {}
            last = failure["error"]
            last_failure = failure
            _emit_attempt(on_attempt, attempts, aid, started_at, _attempt_with_refs(failure))
            if failure["error_class"] == "capacity":
                raise RenderQueueTimeoutError()
            _record_account_failure(cfg, store, str(aid), a, failure)
            if failure["error_class"] == "policy":
                raise PolicyViolationError()
            if failure["fast"]:
                fast_failures += 1
            else:
                slow_failures += 1
            if failure.get("upload_network"):
                upload_failures += 1
            if fast_failures >= 8 or slow_failures >= 3 or upload_failures >= 5:
                break
        except PolicyViolationError:
            raise
        except RenderQueueTimeoutError:
            raise
        except Exception as exc:
            failure = _classify_worker_failure({"error": str(exc)})
            last = failure["error"]
            last_failure = failure
            _record_account_failure(cfg, store, str(aid), a, failure)
            _emit_attempt(on_attempt, attempts, aid, started_at, _attempt_with_refs(failure))
            if failure["fast"]:
                fast_failures += 1
            else:
                slow_failures += 1
            if fast_failures >= 8 or slow_failures >= 3:
                break
        finally:
            _release_account(aid)
    if last_failure and last_failure.get("upload_network"):
        raise UploadUnavailableError()
    if last:
        raise RuntimeError(last)
    raise RuntimeError("没有可用的导入号（都在冷却 / 停用 / 0 额度）")


# ---------------------------------------------------------------- 云端任务记账
def _job_start(
    cfg,
    keyrec,
    prompt: str,
    *,
    n: int = 1,
    size: str = "",
    edit_kind: str = "",
    parent_task_id: str = "",
    daily_limit: int | None = None,
):
    """Create a synchronous cloud task and return its public id."""
    task_id = task_store.create_task(
        task_store.database_path(cfg),
        key_id=str(keyrec.get("id") or ""),
        key_name=str(keyrec.get("name") or ""),
        prompt=prompt,
        n=n,
        size=size,
        status="running",
        source="sync",
        edit_kind=edit_kind,
        parent_task_id=parent_task_id,
        daily_limit=daily_limit,
    )
    task_store.update_task_progress(
        task_store.database_path(cfg),
        task_id,
        stage="connecting",
    )
    return task_id


def _job_finish(
    cfg,
    task_id: str | None,
    ok: bool,
    aid: str,
    saved: int,
    err: str,
    *,
    partial: bool = False,
    error_code: str = "GATEWAY_FAILED",
    failure_stage: str = "",
    requested: int = 0,
):
    if not task_id:
        return
    try:
        task_store.finish_task(
            task_store.database_path(cfg),
            task_id,
            ok=ok,
            account_id=str(aid or ""),
            error_code="" if ok and not partial else error_code,
            reason=str(err) if (not ok or partial) else "",
            image_count=saved if ok else 0,
            partial=partial,
            failure_stage=failure_stage,
        )
    except Exception as exc:
        print("gateway cloud task %r finish failed: %r" % (task_id, exc), flush=True)
    else:
        print(
            "gateway cloud task %r finished ok=%s account=%s images=%d/%d"
            % (task_id, ok, aid, saved, requested or saved),
            flush=True,
        )


# ---------------------------------------------------------------- HTTP 服务
class _Handler(BaseHTTPRequestHandler):
    server_version = "BampiaoGateway"
    cfg = None
    cloud_api = None
    video_api = None
    video_worker_api = None

    def log_message(self, *a):  # 安静
        pass

    def _send(self, code: int, obj: dict, headers=()):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        for name, value in headers:
            self.send_header(str(name), str(value))
        self.end_headers()
        try:
            self.wfile.write(b)
        except Exception:
            pass

    def _send_api(self, response, *, head_only: bool = False):
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        if not any(name.lower() == "content-length" for name, _value in response.headers):
            self.send_header("Content-Length", str(len(response.body)))
        for name, value in response.headers:
            self.send_header(name, value)
        self.end_headers()
        if head_only:
            return
        try:
            self.wfile.write(response.body)
        except Exception:
            pass

    def _read_body(self, max_bytes: int | None = None) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("bad content-length") from exc
        if length < 0:
            raise ValueError("bad content-length")
        if length > (MAX_BODY_BYTES if max_bytes is None else int(max_bytes)):
            raise OverflowError("body_too_large")
        return self.rfile.read(length)

    def _video_request(self, method: str) -> bool:
        path = self.path.split("?")[0]
        if path.startswith("/v1/_worker/video/"):
            api = self.video_worker_api
        elif path == "/v1/videos" or path.startswith("/v1/videos/"):
            api = self.video_api
        else:
            return False
        if api is None:
            return False
        self.connection.settimeout(60)
        try:
            if method == "PUT" and api is self.video_worker_api:
                response = api.dispatch(
                    method,
                    self.path,
                    self.headers,
                    stream=self.rfile,
                    content_length=int(self.headers.get("Content-Length") or 0),
                )
            else:
                body = (
                    self._read_body(max_bytes=video_policy.MAX_REQUEST_BYTES)
                    if method == "POST"
                    else b""
                )
                response = api.dispatch(method, self.path, self.headers, body)
        except OverflowError:
            response = video_policy.public_error(413, "body_too_large")
        except TimeoutError:
            response = video_policy.public_error(408, "bad_request", "上传超时")
        except ValueError:
            response = video_policy.public_error(400, "bad_request")
        except Exception as exc:  # noqa: BLE001
            print(
                "gateway video: %s %s %s" % (method, path, type(exc).__name__),
                flush=True,
            )
            response = video_policy.public_error(500, "internal_error", "服务暂时出错，请稍后重试")
        self._send_api(response, head_only=method == "HEAD")
        return True

    def _auth(self):
        h = self.headers.get("Authorization", "") or ""
        if not h.lower().startswith("bearer "):
            return None
        return authenticate_key(self.cfg, h[7:].strip())

    def _feedback_post(self):
        keyrec = self._auth()
        if not keyrec:
            return self._send(401, {"ok": False, "error": {"message": "invalid api key", "code": "invalid_key"}})
        try:
            body = self._read_body()
            payload = json.loads(body or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("feedback body must be a JSON object")
            raw_attachments = payload.get("attachments") or []
            if not isinstance(raw_attachments, list):
                raise ValueError("attachments must be a list")
            attachments = []
            for item in raw_attachments:
                if not isinstance(item, dict):
                    raise ValueError("each attachment must be an object")
                encoded = str(item.get("data_base64") or "").strip()
                try:
                    data = base64.b64decode(encoded, validate=True) if encoded else b""
                except Exception as exc:
                    raise ValueError("attachment data_base64 is invalid") from exc
                attachments.append({
                    "data": data,
                    "filename": str(item.get("name") or item.get("filename") or ""),
                    "content_type": str(item.get("content_type") or ""),
                })
            client_context = {
                "task_id": str(payload.get("task_id") or ""),
                "page_version": "v1-feedback-2026.12.03",
                "timezone": str(payload.get("timezone") or ""),
                "client_time": str(payload.get("client_time") or ""),
                "source": str(payload.get("source") or "agent")[:32],
                "viewport": {},
            }
            result = feedback_store.create_feedback(
                self.cfg,
                keyrec,
                message=str(payload.get("message") or ""),
                contact=str(payload.get("contact") or ""),
                client_context=client_context,
                attachments=attachments,
                user_agent=self.headers.get("User-Agent", ""),
            )
        except OverflowError:
            return self._send(413, {"ok": False, "error": {"message": "body too large", "code": "request_too_large"}})
        except feedback_store.FeedbackError as exc:
            headers = []
            if exc.retry_after is not None:
                headers.append(("Retry-After", max(1, int(exc.retry_after))))
            return self._send(
                exc.status,
                {"ok": False, "error": {"message": exc.message, "code": exc.code}},
                headers=headers,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            return self._send(400, {"ok": False, "error": {"message": str(exc), "code": "bad_request"}})
        return self._send(201, {
            "ok": True,
            "id": result["id"],
            "attachment_count": result.get("attachment_count", len(attachments)),
            "message": "feedback received",
        })

    def do_GET(self):
        if self._video_request("GET"):
            return
        if self.cloud_api is not None:
            response = self.cloud_api.dispatch(
                "GET",
                self.path,
                self.headers,
            )
            if response is not None:
                return self._send_api(response)
        p = self.path.split("?")[0]
        if p == "/v1/feedback":
            return self._send(200, {
                "ok": True,
                "endpoint": "/v1/feedback",
                "methods": ["GET", "POST"],
                "authentication": "Bearer API key",
                "max_attachments": feedback_store.MAX_ATTACHMENTS,
                "max_attachment_bytes": feedback_store.MAX_ATTACHMENT_BYTES,
                "max_request_bytes": feedback_store.MAX_REQUEST_BYTES,
                "attachment_types": ["png", "jpg", "webp", "gif", "pdf", "zip", "docx", "xlsx", "pptx", "gz", "txt", "log", "md", "csv", "json", "yaml", "xml"],
            })
        if p == "/v1/models":
            return self._send(200, {"object": "list",
                                    "data": [
                                        {"id": MODEL, "object": "model", "owned_by": "bampiao"},
                                        {"id": VIDEO_MODEL, "object": "model", "owned_by": "bampiao"},
                                    ]})
        if p in ("/", "/health"):
            return self._send(200, {"ok": True, "model": MODEL})
        return self._send(404, {"error": {"message": "not found"}})

    def do_POST(self):
        if self._video_request("POST"):
            return
        p = self.path.split("?")[0]
        if p == "/v1/feedback":
            return self._feedback_post()
        if p == "/v1/tasks" or p.startswith("/v1/tasks/"):
            try:
                body = self._read_body()
            except OverflowError:
                return self._send(
                    413,
                    {"error": {"message": "请求体不能超过 32MB", "code": "body_too_large"}},
                )
            except ValueError:
                return self._send(
                    400,
                    {"error": {"message": "bad content-length", "code": "bad_request"}},
                )
            response = self.cloud_api.dispatch(
                "POST",
                self.path,
                self.headers,
                body,
            )
            if response is None:
                return self._send(404, {"error": {"message": "not found"}})
            return self._send_api(response)
        if p != "/v1/images/generations":
            return self._send(404, {"error": {"message": "not found"}})
        keyrec = self._auth()
        if not keyrec:
            return self._send(401, {"error": {"message": "invalid api key"}})
        try:
            body = json.loads(self._read_body() or b"{}")
        except OverflowError:
            return self._send(
                413,
                {"error": {"message": "请求体不能超过 32MB", "code": "body_too_large"}},
            )
        except Exception:
            return self._send(400, {"error": {"message": "bad json"}})
        try:
            request = parse_generation_request(body, default_timeout=240)
        except ValueError as exc:
            error = {"message": str(exc)}
            if str(exc) != "prompt required":
                error["code"] = "bad_request"
            return self._send(400, {"error": error})
        prompt, cnt = request.prompt, request.n
        ref_images, want_gif, quality = request.ref_images, request.gif, request.quality
        prepared_refs = None
        prepared_inpaint = None
        try:
            if request.mask:
                prepared_inpaint = prepare_inpaint_inputs(
                    ref_images, request.mask, size=request.size
                )
                prepared_refs = prepared_inpaint.reference_images
            elif ref_images:
                prepared_refs = prepare_reference_images(ref_images)
        except ReferenceImageError as exc:
            return self._send(
                400,
                {"error": {"message": str(exc), "code": "invalid_image"}},
            )
        if request.parent_task_id:
            parent = task_store.get_task(
                task_store.database_path(self.cfg), request.parent_task_id
            )
            if parent is None or str(parent["key_id"]) != str(keyrec.get("id") or ""):
                return self._send(
                    400,
                    {"error": {"message": "parent_task_id 无效或不属于当前用户", "code": "bad_request"}},
                )
        requested_size = request.size or (
            prepared_inpaint.upstream_size if prepared_inpaint is not None else ""
        )
        request_timeout = min(240.0, request.timeout)
        try:
            task_id = _job_start(
                self.cfg,
                keyrec,
                prompt,
                n=cnt,
                size=requested_size,
                edit_kind=request.edit_kind,
                parent_task_id=request.parent_task_id,
                daily_limit=_current_daily_limit(self.cfg, keyrec),
            )
        except task_store.DailyLimitExceeded as exc:
            return self._send_api(daily_quota_response(exc))
        except (sqlite3.Error, OSError):
            return self._send_api(ledger_unavailable_response())
        try:
            persist_task_references(
                self.cfg,
                task_id,
                str(keyrec.get("id") or ""),
                list(prepared_refs or []),
            )
        except Exception as exc:  # noqa: BLE001
            print("sync task refs persist failed %r: %r" % (task_id, exc), flush=True)
        ok, reason, ctx = _reserve(self.cfg, keyrec)
        if not ok:
            msg = {
                "busy": "排队超过了 15 分钟还没轮到（并发一直满），请稍后再试",
            }.get(reason, reason)
            _job_finish(
                self.cfg,
                task_id,
                False,
                "",
                0,
                msg,
                error_code=reason or "reserve_failed",
                failure_stage="reserve",
                requested=cnt,
            )
            return self._send(429, {"error": {"message": msg, "code": reason}})
        try:
            last_aid = ""
            successes = []
            errors = []
            policy_stop = threading.Event()
            control_dir = Path(self.cfg.state_dir) / "task_controls"
            control_dir.mkdir(parents=True, exist_ok=True)
            policy_stop_path = control_dir / (str(task_id) + ".policy-stop")
            try:
                policy_stop_path.unlink(missing_ok=True)
            except OSError:
                pass

            def stop_for_policy():
                policy_stop.set()
                try:
                    policy_stop_path.write_text(
                        CONTENT_POLICY_ERROR_CODE,
                        encoding="ascii",
                    )
                except OSError:
                    pass

            sync_deadline = time.monotonic() + request_timeout
            key_conc = _limit_value(keyrec, "concurrency", 4)
            batch_workers = min(cnt, key_conc if key_conc > 0 else 4, 4)
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max(1, int(batch_workers)),
                thread_name_prefix="bampiao-sync-image",
            ) as pool_executor:
                def render_index(idx: int):
                    def on_attempt(record):
                        record = dict(record)
                        record["img_idx"] = idx
                        if str(record.get("error_code") or "") == CONTENT_POLICY_ERROR_CODE:
                            stop_for_policy()
                        if task_id:
                            task_store.update_task_progress(
                                task_store.database_path(self.cfg),
                                task_id,
                                stage=str(record.get("stage") or "retrying"),
                                attempt_record=record,
                            )

                    if policy_stop.is_set():
                        raise PolicyViolationError()
                    remaining = sync_deadline - time.monotonic()
                    if remaining < 5.0:
                        raise TaskDeadlineExceeded(
                            "任务总时限内没有剩余时间开始下一张"
                        )
                    return render_once(
                        self.cfg,
                        prompt,
                        timeout=remaining,
                        keyrec=keyrec,
                        size=requested_size,
                        images=prepared_refs or None,
                        masks=(
                            prepared_inpaint.mask_images
                            if prepared_inpaint is not None
                            else None
                        ),
                        quality=quality,
                        anim=want_gif,
                        total_budget=remaining,
                        cancel_requested=lambda: policy_stop.is_set(),
                        on_attempt=on_attempt,
                        policy_stop_path=str(policy_stop_path),
                    )

                futures = {
                    pool_executor.submit(render_index, idx): idx
                    for idx in range(cnt)
                }
                for future in concurrent.futures.as_completed(futures):
                    idx = futures[future]
                    try:
                        b64, account_id = future.result()
                        successes.append((idx, b64, account_id))
                        last_aid = account_id
                    except Exception as exc:  # noqa: BLE001
                        if (
                            isinstance(exc, PolicyViolationError)
                            or str(getattr(exc, "error_code", "")) == CONTENT_POLICY_ERROR_CODE
                        ):
                            stop_for_policy()
                        errors.append(exc)
            successes.sort(key=lambda row: row[0])
            stored = []
            store_errors = []
            align_errors = []
            for idx, b64_json, account_id in successes:
                try:
                    if prepared_inpaint is not None:
                        b64_json = blend_inpaint_result(b64_json, prepared_inpaint)
                    image = save_b64_image(
                        self.cfg,
                        task_id,
                        idx,
                        b64_json,
                    )
                    try:
                        task_store.add_task_images(
                            task_store.database_path(self.cfg),
                            task_id,
                            [image],
                        )
                    except Exception:
                        target = (
                            Path(self.cfg.data_dir) / str(image["path"])
                        ).resolve()
                        try:
                            target.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise
                    stored.append((idx, b64_json, account_id))
                    last_aid = account_id
                except Exception as exc:  # noqa: BLE001
                    if isinstance(exc, InpaintError):
                        align_errors.append(str(exc) or "局部重绘对齐失败")
                    else:
                        store_errors.append(str(exc) or "结果落盘失败")
            b64s = [row[1] for row in stored]
            data = [
                {"b64_json": b64, "revised_prompt": prompt}
                for b64 in b64s
            ]
            if not data:
                failure = preferred_failure(
                    [*align_errors, *store_errors, *errors],
                    "出图失败",
                    code=lambda item: str(getattr(item, "error_code", "") or ""),
                )
                if isinstance(failure, Exception):
                    raise failure
                raise RuntimeError(failure)
            partial = len(data) < cnt
            partial_reason = ""
            policy_error = None
            if partial:
                first_failure = preferred_failure(
                    [*align_errors, *store_errors, *errors],
                    "上游未返回",
                    code=lambda item: str(getattr(item, "error_code", "") or ""),
                )
                policy_error = next(
                    (item for item in errors if isinstance(item, PolicyViolationError)),
                    None,
                )
                partial_reason = "已生成 %d/%d 张，其余未完成：%s" % (
                    len(data),
                    cnt,
                    str(first_failure),
                )
            _job_finish(
                self.cfg,
                task_id,
                True,
                last_aid,
                len(stored),
                partial_reason,
                partial=partial,
                failure_stage=(
                    "policy" if policy_error is not None
                    else "inpaint_align" if align_errors
                    else "store" if store_errors
                    else "render" if errors
                    else ""
                ),
                error_code=(policy_error.error_code if policy_error is not None else ""),
                requested=cnt,
            )
            _resp = {"created": int(time.time()), "data": data, "model": MODEL}
            if partial:
                _resp.update({
                    "partial": True,
                    "requested": cnt,
                    "completed": len(data),
                    "reason": partial_reason,
                })
                if policy_error is not None:
                    _resp.update({
                        "error_code": policy_error.error_code,
                        "action_required": policy_error.action_required,
                        "retryable_without_change": policy_error.retryable_without_change,
                    })
            if want_gif:
                # 以实际返回数据的魔数为准：上游可能对 gif 请求仍返回 PNG。
                _first = b64s[0] if b64s else ""
                try:
                    import base64 as _b64
                    _head = _b64.b64decode(_first[:16] or "")[:6]
                except Exception:
                    _head = b""
                _resp["format"] = "gif" if _head in (b"GIF87a", b"GIF89a") else "png"
            return self._send(200, _resp)
        except Exception as e:  # noqa: BLE001
            error_code, reason = failure_fields(e)
            error_status = int(getattr(e, "http_status", 502) or 502)
            action_required = str(getattr(e, "action_required", "") or "")
            retryable = bool(getattr(e, "retryable_without_change", True))
            failure_stage = "policy" if error_code == CONTENT_POLICY_ERROR_CODE else "request"
            _job_finish(
                self.cfg,
                task_id,
                False,
                "",
                0,
                reason,
                error_code=error_code,
                failure_stage=failure_stage,
                requested=cnt,
            )
            return self._send(error_status, {
                "error": {
                    "message": reason,
                    "code": error_code,
                    "action_required": action_required,
                    "retryable_without_change": retryable,
                }
            })
        finally:
            try:
                policy_stop_path.unlink(missing_ok=True)
            except OSError:
                pass
            if ctx is not None:
                try:
                    ctx.release()
                except Exception:
                    pass

    def do_HEAD(self):
        if self._video_request("HEAD"):
            return
        self.do_GET()

    def do_DELETE(self):
        if self._video_request("DELETE"):
            return
        self._send(404, {"error": {"message": "not found"}})

    def do_PUT(self):
        if self._video_request("PUT"):
            return
        self._send(404, {"error": {"message": "not found"}})


def _video_image_ref(cfg, keyrec: dict, task_id: str, idx: int) -> dict | None:
    from .cloud.generated_images import read_generated_image
    from .cloud import tasks as image_tasks

    task = image_tasks.get_task(image_tasks.database_path(cfg), task_id)
    if task is None or str(task.get("key_id") or "") != str(keyrec.get("id") or ""):
        return None
    images = image_tasks.get_task_images(image_tasks.database_path(cfg), task_id)
    image = next((row for row in images if int(row.get("idx", -1)) == int(idx)), None)
    if image is None:
        return None
    expired = image_tasks.image_is_expired(
        image.get("is_cleaned"), image.get("expires_at"), now=time.time()
    )
    if expired:
        return {"expired": True}
    result = read_generated_image(cfg.data_dir, str(image.get("path") or ""))
    if result is None:
        return None
    data, ext = result
    return {"data": data, "mime": "image/" + ("jpeg" if ext in ("jpg", "jpeg") else ext)}


def serve(cfg, host: str = "0.0.0.0", port: int = 8788, block: bool = True):
    _Handler.cfg = cfg
    try:
        recovered = task_store.recover_interrupted_tasks(
            task_store.database_path(cfg)
        )
        if recovered:
            print("云端任务库恢复：%d 条未完成任务已标记失败" % recovered, flush=True)
    except Exception as exc:  # noqa: BLE001
        print("云端任务库恢复失败：%r" % (exc,), flush=True)
    _Handler.cloud_api = cloud_api_mod.CloudTaskAPI(
        cfg,
        authenticate=lambda token: authenticate_key(cfg, token),
        reserve=_reserve,
        render=render_once,
        daily_limit=lambda keyrec: _current_daily_limit(cfg, keyrec),
    )
    _Handler.video_api = video_api_mod.VideoAPI(
        cfg,
        authenticate=lambda token: authenticate_key(cfg, token),
        get_image_task=_video_image_ref,
        direct_media=os.environ.get("BAMPIAO_VIDEO_ACCEL", "") != "1",
    )
    _Handler.video_worker_api = video_worker_mod.VideoWorkerAPI(cfg)
    pool_monitor.start_pool_monitor(cfg)
    httpd = ThreadingHTTPServer((host, int(port)), _Handler)
    httpd.cloud_api = _Handler.cloud_api
    httpd.video_ticker = video_tasks.start_ticker(cfg)
    print(
        "共享网关已启动：http://%s:%d/v1   模型=%s + %s"
        % (host, int(port), MODEL, VIDEO_MODEL),
        flush=True,
    )
    if block:
        httpd.serve_forever()
    else:
        # 非阻塞：起后台线程真正开始服务，否则调用方拿到 httpd 却没人 serve
        import threading
        th = threading.Thread(target=httpd.serve_forever, daemon=True, name="bampiao-share-gw")
        th.start()
        httpd._serve_thread = th
    return httpd


# ---------------------------------------------------------------- 邀请 / 一段话
def best_host() -> str:
    """优先 Tailscale IPv4，其次本机对外网卡 IP。"""
    import socket
    import subprocess
    for exe in ("tailscale",
                r"C:\Program Files\Tailscale\tailscale.exe",
                "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        try:
            r = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=4)
            if r.returncode == 0 and (r.stdout or "").strip():
                ip = r.stdout.strip().splitlines()[0].strip()
                if ip:
                    return ip
        except Exception:
            pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def invite_paragraph(keyrec: dict, host: str, port: int = 8788,
                     download_url: str = GATEWAY_SKILL_URL) -> str:
    base = "http://%s:%d" % (host, int(port))
    key = keyrec["key"]
    name = keyrec.get("name", "")
    return "\n".join([
        "【半瓢共享网关 · 给 %s】" % name,
        "地址：%s" % base,
        "密钥：%s" % key,
        "模型：bampiao/image",
        "AI 技能包：%s" % download_url,
        "",
        "把下面这段直接发给对方的 AI 即可：",
        "————————————————",
        "请帮我永久安装「半瓢云端生图」技能：下载 %s，安装到全局 skills/bampiao；" % download_url,
        "把密钥 %s 保存到 ~/.bampiao/key；运行 scripts/bampiao_draw.py --check。" % key,
        "装好后以后我说“用半瓢生图”就直接调用。开发者兼容地址：%s/v1" % base,
        "————————————————",
    ])


def invite_file(cfg, text: str, name: str) -> Path:
    d = Path(cfg.data_dir) / "exports"
    d.mkdir(parents=True, exist_ok=True)
    safe = "".join(c for c in (name or "friend") if c.isalnum()) or "friend"
    p = d / ("gateway-%s.md" % safe)
    p.write_text(text, encoding="utf-8")
    return p
