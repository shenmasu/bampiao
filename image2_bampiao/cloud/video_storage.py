"""视频产物的流式落盘、校验、签名与分发头。"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

from .video_policy import (
    JOB_ID_RE,
    MAX_ATTACHMENTS,
    MAX_INPUT_BYTES,
    MAX_INPUT_BYTES_BY_KIND,
    MAX_TOTAL_INPUT_BYTES,
)

VIDEO_KINDS = ("video", "preview", "thumbnail", "last_frame")
REQUIRED_ASSET_KINDS = ("video", "preview", "thumbnail")
ASSET_FILENAMES = {
    "video": "video.mp4",
    "preview": "preview.mp4",
    "thumbnail": "thumbnail.jpg",
    "last_frame": "last_frame.jpg",
}
ASSET_MIMES = {
    "video": "video/mp4",
    "preview": "video/mp4",
    "thumbnail": "image/jpeg",
    "last_frame": "image/jpeg",
}
SIGN_TTL = {"video": 900, "preview": 7200, "thumbnail": 7200, "last_frame": 7200}
# 封面、尾帧和预览的地址半小时内保持不变，列表刷新时浏览器能直接用缓存，不闪也不重复下载。
SIGN_STEP = {"video": 1, "preview": 1800, "thumbnail": 1800, "last_frame": 1800}
# 浏览器缓存不超过签名有效期，过期地址不会还从缓存里出片。
CACHE_CONTROL = {
    "video": "private",
    "preview": "private, max-age=7200",
    "thumbnail": "private, max-age=7200",
    "last_frame": "private, max-age=7200",
}
ORIGINAL_LIMIT_RATE = 250000
_SIGN_KEY_NAME = "video_url_hmac.key"
_SIGN_KEYS: dict[str, bytes] = {}
_SIGN_LOCK = threading.Lock()


class VideoStorageError(ValueError):
    def __init__(self, code: str, message: str = "", status: int = 400):
        self.code = code
        self.status = int(status)
        super().__init__(message or code)


def video_root(cfg) -> Path:
    return (Path(cfg.data_dir) / "cloud_videos").resolve()


def _inside(root: Path, target: Path) -> bool:
    try:
        resolved = target.resolve(strict=False)
    except OSError:
        return False
    return resolved == root or root in resolved.parents


def _safe_job_dir(cfg, job_id: str) -> Path:
    text = str(job_id or "")
    if not JOB_ID_RE.fullmatch(text):
        raise VideoStorageError("bad_request", "任务 ID 无效", 400)
    root = video_root(cfg)
    target = root / text
    if not _inside(root, target):
        raise VideoStorageError("bad_request", "视频路径越界", 400)
    return target


def asset_path(cfg, job_id: str, kind: str) -> Path:
    if kind not in VIDEO_KINDS:
        raise VideoStorageError("unsupported_kind", "不支持的视频文件类型", 400)
    return _safe_job_dir(cfg, job_id) / ASSET_FILENAMES[kind]


_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")


def input_path(cfg, job_id: str, idx: int = 0, ext: str = ".jpg") -> Path:
    index = int(idx)
    if index < 0 or index >= MAX_ATTACHMENTS:
        raise VideoStorageError("bad_request", "附件序号无效", 400)
    suffix = str(ext or ".jpg").strip().lower()
    if not suffix.startswith("."):
        suffix = "." + suffix
    if not _SAFE_EXT_RE.fullmatch(suffix):
        raise VideoStorageError("bad_request", "附件扩展名无效", 400)
    return _safe_job_dir(cfg, job_id) / "inputs" / ("%d%s" % (index, suffix))


def input_file_from_record(cfg, record: dict) -> Path:
    rel = str((record or {}).get("path") or "")
    root = Path(cfg.data_dir).resolve()
    target = (root / rel).resolve(strict=False)
    job_dir = _safe_job_dir(cfg, str((record or {}).get("job_id") or ""))
    if not _inside(job_dir / "inputs", target):
        raise VideoStorageError("bad_request", "附件路径越界", 400)
    return target


def signed_key_path(cfg) -> Path:
    return Path(cfg.state_dir) / _SIGN_KEY_NAME


def signing_key(cfg) -> bytes:
    """签名密钥，没有就生成一把。进程内只读一次文件。"""
    path = signed_key_path(cfg)
    with _SIGN_LOCK:
        cached = _SIGN_KEYS.get(str(path))
        if cached:
            return cached
        try:
            key = path.read_bytes().strip() if path.is_file() else b""
            if len(key) < 32:
                key = secrets.token_hex(32).encode("ascii")
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name("%s.%s.tmp" % (path.name, secrets.token_hex(4)))
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    os.write(fd, key)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.replace(tmp, path)
        except OSError as exc:
            raise VideoStorageError("storage_unavailable", "视频签名密钥不可用", 503) from exc
        _SIGN_KEYS[str(path)] = key
        return key


def _signature(cfg, job_id: str, kind: str, key_id: str, expires: int) -> str:
    message = ("%s\n%s\n%s\n%d" % (job_id, kind, key_id, expires)).encode("utf-8")
    return hmac.new(signing_key(cfg), message, hashlib.sha256).hexdigest()


def sign(cfg, job_id: str, kind: str, key_id: str, *, now: int | None = None, ttl: int | None = None) -> tuple[str, int]:
    issued = int(time.time() if now is None else now)
    step = SIGN_STEP[kind] if ttl is None else 1
    expires = issued - issued % step + max(1, int(SIGN_TTL[kind] if ttl is None else ttl))
    query = urlencode({"expires": expires, "sig": _signature(cfg, job_id, kind, key_id, expires)})
    return "/v1/videos/%s/content?variant=%s&%s" % (job_id, kind, query), expires


def verify_signature(cfg, job_id: str, kind: str, key_id: str, expires: str, signature: str, *, now: int | None = None) -> bool:
    try:
        exp = int(str(expires))
    except (TypeError, ValueError):
        return False
    current = int(time.time() if now is None else now)
    if exp < current or exp > current + 86400 * 30:
        return False
    return hmac.compare_digest(_signature(cfg, job_id, kind, key_id, exp), str(signature or ""))


def accel_headers(job_id: str, kind: str) -> list[tuple[str, str]]:
    """交给 nginx 发文件：原片走限速、限连接数的口，封面和预览走普通口。"""
    if kind == "video":
        return [("X-Accel-Redirect", "/internal/video-original/%s/%s" % (job_id, ASSET_FILENAMES[kind])),
                ("X-Accel-Limit-Rate", str(ORIGINAL_LIMIT_RATE))]
    return [("X-Accel-Redirect", "/internal/video-media/%s/%s" % (job_id, ASSET_FILENAMES[kind]))]


def delete_job_files(cfg, job_id: str) -> None:
    shutil.rmtree(_safe_job_dir(cfg, job_id), ignore_errors=True)


def _make_dir(path: Path, mode: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def write_input(
    cfg,
    job_id: str,
    data: bytes,
    *,
    idx: int = 0,
    role: str = "first_frame",
    kind: str = "image",
    mime: str = "image/jpeg",
    filename: str = "",
    ext: str = ".jpg",
    width: int = 0,
    height: int = 0,
) -> dict:
    limit = MAX_INPUT_BYTES_BY_KIND.get(kind, MAX_INPUT_BYTES)
    if len(data) > limit:
        raise VideoStorageError(
            "body_too_large",
            "附件 %s 不能超过 %d MB" % (role, limit // (1024 * 1024)),
            413,
        )
    target = input_path(cfg, job_id, idx, ext=ext)
    _make_dir(target.parent, 0o700)
    target.write_bytes(data)
    return {
        "idx": int(idx),
        "role": str(role or "first_frame"),
        "kind": str(kind or "image"),
        "mime": str(mime or "application/octet-stream"),
        "filename": str(filename or target.name)[:120],
        "ext": target.suffix.lower(),
        "width": int(width or 0),
        "height": int(height or 0),
        "path": str(target.relative_to(Path(cfg.data_dir).resolve())),
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def write_inputs(cfg, job_id: str, items: list[dict]) -> list[dict]:
    if len(items) > MAX_ATTACHMENTS:
        raise VideoStorageError("bad_request", "附件最多 %d 个" % MAX_ATTACHMENTS, 400)
    total = sum(len(item.get("data") or b"") for item in items)
    if total > MAX_TOTAL_INPUT_BYTES:
        raise VideoStorageError(
            "body_too_large",
            "附件总大小不能超过 %d MB" % (MAX_TOTAL_INPUT_BYTES // (1024 * 1024)),
            413,
        )
    written: list[dict] = []
    try:
        for idx, item in enumerate(items):
            written.append(
                write_input(
                    cfg,
                    job_id,
                    item["data"],
                    idx=idx,
                    role=str(item.get("role") or "reference_image"),
                    kind=str(item.get("kind") or "image"),
                    mime=str(item.get("mime") or "application/octet-stream"),
                    filename=str(item.get("filename") or ""),
                    ext=str(item.get("ext") or ".bin"),
                    width=int(item.get("width") or 0),
                    height=int(item.get("height") or 0),
                )
            )
    except Exception:
        delete_job_files(cfg, job_id)
        raise
    return written


def receive_asset(stream, length: int, target: Path, *, chunk_size: int = 64 * 1024) -> tuple[Path, str]:
    """把上传流写进同目录的临时文件，返回 (临时文件, sha256)。没收全或中途断开就不留残片。"""
    _make_dir(target.parent, 0o711)  # nginx 要能进来读成品，但不能列目录
    part = target.with_name("%s.%s.part" % (target.name, secrets.token_hex(4)))
    digest = hashlib.sha256()
    written = 0
    try:
        with open(part, "wb") as handle:
            while written < length:
                chunk = stream.read(min(chunk_size, length - written))
                if not chunk:
                    raise VideoStorageError("bad_request", "上传长度与 Content-Length 不一致", 400)
                handle.write(chunk)
                digest.update(chunk)
                written += len(chunk)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return part, digest.hexdigest()
