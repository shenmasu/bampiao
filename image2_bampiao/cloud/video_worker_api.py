"""Worker 专用视频接口：/v1/_worker/video/。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from . import video_policy as policy, video_storage as storage, video_tasks
from .http_response import ApiResponse

LOGGER = logging.getLogger(__name__)

_PREFIX = "/v1/_worker/video/"
_ACTION_RE = re.compile(r"^/v1/_worker/video/(vid_[0-9a-f]{12})/(heartbeat|complete|fail)$")
_INPUT_RE = re.compile(r"^/v1/_worker/video/(vid_[0-9a-f]{12})/inputs/(\d+)$")
_ASSET_RE = re.compile(r"^/v1/_worker/video/(vid_[0-9a-f]{12})/assets/([a-z_]+)$")
# 换文件和记账要连在一起做：两份同名上传交错时，库里的摘要必须和磁盘上留下的那份一致。
_FINALIZE_LOCK = threading.Lock()
_TOKEN_FILE = "video_worker_tokens.json"


def token_path(cfg) -> Path:
    return Path(cfg.state_dir) / _TOKEN_FILE


def _read_tokens(cfg) -> dict:
    path = token_path(cfg)
    if not path.is_file():
        return {"tokens": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("tokens"), list):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"tokens": []}


def _write_tokens(cfg, data: dict) -> None:
    path = token_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def add_token(cfg, token_hash: str, label: str = "") -> dict:
    digest = str(token_hash or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("令牌哈希无效")
    data = _read_tokens(cfg)
    for item in data["tokens"]:
        if str(item.get("sha256") or "") == digest:
            return item
    record = {
        "id": "wvt_" + secrets.token_hex(6),
        "sha256": digest,
        "label": str(label or "")[:80],
        "created_at": int(time.time()),
    }
    data["tokens"].append(record)
    _write_tokens(cfg, data)
    return record


def list_tokens(cfg) -> list[dict]:
    return list(_read_tokens(cfg).get("tokens") or [])


def delete_token(cfg, ident: str) -> bool:
    data = _read_tokens(cfg)
    before = len(data["tokens"])
    data["tokens"] = [
        item for item in data["tokens"]
        if str(item.get("id") or "") != str(ident)
        and str(item.get("sha256") or "")[:8] != str(ident).lower()
        and str(item.get("sha256") or "") != str(ident).lower()
    ]
    if len(data["tokens"]) == before:
        return False
    _write_tokens(cfg, data)
    return True


def _authorized(cfg, headers) -> bool:
    value = str(headers.get("Authorization", "") or "")
    if not value.lower().startswith("bearer "):
        return False
    token = value[7:].strip()
    if not token:
        return False
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return any(
        secrets.compare_digest(str(item.get("sha256") or ""), digest)
        for item in _read_tokens(cfg)["tokens"]
    )


class _Upload:
    """记着还剩多少没读的上传流。提前回错误时把剩下的读掉，对方才收得到回包。"""

    def __init__(self, stream, length: int):
        self._stream = stream
        self.left = int(length)

    def read(self, size: int) -> bytes:
        data = self._stream.read(min(int(size), self.left)) if self.left > 0 else b""
        self.left = self.left - len(data) if data else 0
        return data

    def drain(self) -> None:
        if self.left <= policy.MAX_ASSET_BYTES:
            while self.read(64 * 1024):
                pass


class VideoWorkerAPI:
    def __init__(self, cfg):
        self.cfg = cfg
        video_tasks.initialize(video_tasks.database_path(cfg))

    def dispatch(self, method: str, target: str, headers, body: bytes = b"",
                 *, stream=None, content_length: int = 0) -> ApiResponse:
        upload = _Upload(stream, content_length) if stream is not None else None
        try:
            return self._dispatch(method, urlsplit(target).path, headers, body, upload)
        except video_tasks.VideoTaskError as exc:
            return _error(exc.status, exc.code, exc.message)
        except storage.VideoStorageError as exc:  # 是 ValueError 的子类，要排在前面
            return _error(exc.status, exc.code, str(exc))
        except (ValueError, TypeError, AttributeError) as exc:
            return _error(400, "bad_request", "请求体无效：%s" % type(exc).__name__)
        finally:
            if upload is not None:
                try:
                    upload.drain()
                except OSError:
                    pass

    def _dispatch(self, method: str, path: str, headers, body: bytes, upload) -> ApiResponse:
        if not _authorized(self.cfg, headers):
            return _error(401, "invalid_worker_token", "Worker 令牌无效")
        match = _ASSET_RE.match(path)
        if match and method == "PUT" and upload is not None:
            return self._asset(match.group(1), match.group(2), headers, upload)
        match = _INPUT_RE.match(path)
        if match and method == "GET":
            return self._input(match.group(1), int(match.group(2)), headers)
        if method == "POST":
            payload = json.loads(body.decode("utf-8") if body else "{}")
            if path == _PREFIX + "claim":
                return self._claim(payload)
            if path == _PREFIX + "pool":
                return _json(200, video_tasks.record_pool(self.cfg, payload))
            match = _ACTION_RE.match(path)
            if match:
                lease_id = str(payload.get("lease_id") or _lease(headers))
                return getattr(self, "_" + match.group(2))(match.group(1), lease_id, payload)
        return _error(404, "task_not_found", "任务不存在")

    def _claim(self, payload: dict) -> ApiResponse:
        deadline = time.monotonic() + min(25, max(0, int(payload.get("wait_seconds") or 0)))
        worker_id = str(payload.get("worker_id") or "worker")
        try:
            batch_size = max(1, min(16, int(payload.get("batch_size") or 1)))
        except (TypeError, ValueError):
            batch_size = 1
        raw_kind = str(payload.get("claim_kind") or "").strip().lower()
        claim_kind = raw_kind if raw_kind in ("retrieval", "generation") else None
        video_tasks.touch_worker(self.cfg, worker_id)
        while True:
            if video_tasks.get_setting(self.cfg, "claim_paused", "0") == "1":
                return _json(200, {"task": None, "paused": True, "retry_after": 5})
            if video_tasks.has_claimable(self.cfg):
                claims = video_tasks.claim_jobs(
                    self.cfg, worker_id, slots=payload.get("slots"),
                    limit=batch_size, claim_kind=claim_kind,
                    capacity_epoch=payload.get("capacity_epoch"),
                    snapshot_id=payload.get("snapshot_id"),
                )
                if claims:
                    if batch_size == 1 and len(claims) == 1:
                        out = dict(claims[0])
                        out.setdefault("tasks", claims)
                        return _json(200, out)
                    first = claims[0]
                    return _json(200, {
                        "task": first.get("task"),
                        "lease_id": first.get("lease_id"),
                        "fencing_token": first.get("fencing_token"),
                        "claim_kind": first.get("claim_kind"),
                        "queue_snapshot_id": first.get("queue_snapshot_id"),
                        "tasks": claims,
                        "count": len(claims),
                        "paused": False,
                    })
            if time.monotonic() >= deadline:
                return _json(200, {"task": None, "paused": False, "retry_after": 1})
            time.sleep(0.25)

    def _heartbeat(self, job_id: str, lease_id: str, payload: dict) -> ApiResponse:
        fields = (
            "stage", "account_ref", "thread_ref", "submitted_at", "upstream_receipt_at",
            "user_bubble_count", "attachment_count", "dispatch_state", "watchdog_deadline",
            "fencing_token", "expected_state_version", "worker_build",
        )
        return _json(200, video_tasks.heartbeat_job(
            self.cfg, job_id, lease_id, **{name: payload.get(name) for name in fields}))

    def _input(self, job_id: str, idx: int, headers) -> ApiResponse:
        video_tasks.require_lease(self.cfg, job_id, _lease(headers))
        record = video_tasks.get_input(self.cfg, job_id, idx)
        if record is None:
            return _error(404, "task_not_found", "附件不存在")
        path = storage.input_file_from_record(self.cfg, record)
        if not path.is_file():
            return _error(404, "task_not_found", "附件不存在")
        mime = str(record.get("mime") or "application/octet-stream")
        return ApiResponse(200, path.read_bytes(), mime)

    def _asset(self, job_id: str, kind: str, headers, upload: _Upload) -> ApiResponse:
        target = storage.asset_path(self.cfg, job_id, kind)
        expected = str(headers.get("X-Sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            return _error(400, "bad_digest", "缺少有效摘要")
        if upload.left <= 0:
            return _error(400, "bad_request", "缺少 Content-Length")
        if upload.left > policy.MAX_ASSET_BYTES:
            return _error(413, "asset_too_large", "单个视频文件不能超过 60 MB")
        lease_id = _lease(headers)
        video_tasks.require_lease(self.cfg, job_id, lease_id)
        existing = video_tasks.get_asset(self.cfg, job_id, kind)
        if existing and existing["sha256"] == expected and not existing["is_cleaned"] and target.is_file():
            return _json(200, {"kind": kind, "bytes": int(existing["bytes"]), "sha256": expected, "stored": True})
        size = upload.left
        part, digest = storage.receive_asset(upload, size, target)
        try:
            if digest != expected:
                return _error(400, "bad_digest", "文件摘要不一致")
            with _FINALIZE_LOCK:
                # 传输可能要几十秒，落盘前再认一次租约，别让过期的一方盖掉新文件。
                video_tasks.require_lease(self.cfg, job_id, lease_id)
                os.replace(part, target)
                recorded = video_tasks.record_asset(
                    self.cfg, job_id, kind,
                    path=str(target.relative_to(Path(self.cfg.data_dir).resolve())),
                    bytes_count=size, sha256=digest, lease_id=lease_id,
                )
        finally:
            part.unlink(missing_ok=True)
        return _json(200, recorded)

    def _complete(self, job_id: str, lease_id: str, payload: dict) -> ApiResponse:
        result = video_tasks.complete_job(
            self.cfg, job_id, lease_id,
            payload.get("video") or {}, payload.get("preview") or {}, payload.get("thumbnail") or {},
            last_frame=payload.get("last_frame") or None,
            fencing_token=payload.get("fencing_token"),
            expected_state_version=payload.get("expected_state_version"),
        )
        if result.get("status") == "completed":
            self._register_asset(job_id)
        return self._finished(job_id, result)

    def _register_asset(self, job_id: str) -> None:
        """资产登记失败只告警，不能影响已完成的视频任务。"""
        try:
            job = video_tasks.get_job(self.cfg, job_id)
            if job is None:
                return
            from .asset_library import register_video_asset

            register_video_asset(
                self.cfg,
                {"owner_id": job.get("owner_id")},
                job_id,
            )
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(
                "Unified video asset registration skipped for task %s (%s)",
                job_id,
                type(exc).__name__,
            )

    def _fail(self, job_id: str, lease_id: str, payload: dict) -> ApiResponse:
        result = video_tasks.fail_job(
            self.cfg, job_id, lease_id, str(payload.get("reason") or "unknown"),
            retry_after=payload.get("retry_after"), message=str(payload.get("message") or ""),
            fencing_token=payload.get("fencing_token"),
            expected_state_version=payload.get("expected_state_version"),
        )
        return self._finished(job_id, result)

    def _finished(self, job_id: str, result: dict) -> ApiResponse:
        if result["status"] in ("cancelled", "failed"):
            storage.delete_job_files(self.cfg, job_id)
        return _json(200, result)


def _lease(headers) -> str:
    return str(headers.get("X-Lease-Id") or "").strip()


def _json(status: int, payload: dict) -> ApiResponse:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return ApiResponse(status, body, "application/json; charset=utf-8")


def _error(status: int, code: str, message: str) -> ApiResponse:
    return _json(status, {"error": {"message": message, "code": code}})
