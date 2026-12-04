"""Persist and read normalized original reference images for tasks."""

from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import time
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from . import tasks
from .retention import reference_ttl_seconds

_EXT_BY_MIME = {
    "image/png": "png",
    "image/webp": "webp",
    "image/jpeg": "jpg",
    "image/gif": "gif",
}


def _decode_data_uri(value: str) -> tuple[bytes, str]:
    text = str(value or "")
    if not text.startswith("data:") or "," not in text:
        raise ValueError("参考图不是 data URI")
    header, encoded = text.split(",", 1)
    mime = header[5:].split(";", 1)[0].lower()
    if mime not in _EXT_BY_MIME:
        raise ValueError("参考图类型不支持")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise ValueError("参考图 base64 无效") from exc
    if not raw:
        raise ValueError("参考图为空")
    return raw, mime


def persist_task_references(
    cfg,
    task_id: str,
    key_id: str,
    refs: list[str] | None,
    *,
    created_at: float | None = None,
) -> int:
    """Save normalized refs under cloud_refs and register rows.

    Persistence is intentionally best-effort at call sites: a storage error
    must not turn an otherwise valid generation into a failed task.
    """
    values = list(refs or [])
    if not values:
        return 0
    timestamp = time.time() if created_at is None else float(created_at)
    day = tasks.usage_date(timestamp).replace("-", "")
    safe_key = re.sub(r"[^A-Za-z0-9._-]", "_", str(key_id))[:64] or "key"
    safe_task = re.sub(r"[^A-Za-z0-9._-]", "_", str(task_id))[:96] or "task"
    base = Path(cfg.data_dir).resolve()
    root = (base / "cloud_refs").resolve()
    seen: dict[str, str] = {}
    rows = []
    expires_at = timestamp + reference_ttl_seconds()
    for idx, data_uri in enumerate(values, 1):
        raw, mime = _decode_data_uri(data_uri)
        try:
            with Image.open(io.BytesIO(raw)) as image:
                width, height = image.size
                image.verify()
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise ValueError("参考图无法解码") from exc
        if width <= 0 or height <= 0:
            raise ValueError("参考图尺寸无效")
        digest = hashlib.sha256(raw).hexdigest()
        relative = seen.get(digest)
        if relative is None:
            ext = _EXT_BY_MIME[mime]
            rel = Path("cloud_refs") / safe_key / day / ("%s_ref_%d.%s" % (safe_task, idx, ext))
            target = (base / rel).resolve()
            if root not in target.parents:
                raise ValueError("参考图路径越界")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(target.parent, 0o700)
            except OSError:
                pass
            temp = target.with_suffix(target.suffix + ".tmp")
            temp.write_bytes(raw)
            try:
                os.chmod(temp, 0o600)
            except OSError:
                pass
            os.replace(temp, target)
            relative = rel.as_posix()
            seen[digest] = relative
        rows.append({
            "idx": idx,
            "path": relative,
            "width": width,
            "height": height,
            "bytes": len(raw),
            "expires_at": expires_at,
        })
    tasks.add_task_references(tasks.database_path(cfg), task_id, rows)
    return len(rows)


def read_task_reference(data_dir: str | Path, stored_path: str) -> tuple[bytes, str] | None:
    try:
        base = Path(data_dir).resolve()
        root = (base / "cloud_refs").resolve()
        target = (base / str(stored_path)).resolve()
        if root not in target.parents or not target.is_file():
            return None
        data = target.read_bytes()
        return data, target.suffix.lower().lstrip(".")
    except (OSError, ValueError):
        return None
