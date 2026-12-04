"""Validate and persist image results shared by cloud generation routes."""

import base64
import binascii
import io
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePath, PureWindowsPath

from PIL import Image, UnidentifiedImageError

from . import tasks
from .retention import output_ttl_seconds

IMAGE_TTL_SECONDS = 7 * 24 * 60 * 60


class InvalidImageError(ValueError):
    """The upstream payload is not a complete, decodable raster image."""


@dataclass(frozen=True)
class NormalizedImage:
    b64_json: str
    data: bytes
    format: str
    width: int
    height: int


def normalize_b64_image(b64_json: str, *, anim: bool = False) -> NormalizedImage:
    """Validate one image payload and normalize non-PNG/GIF rasters to PNG.

    PNG and GIF bytes are kept unchanged. This also validates their structure,
    so a valid magic prefix followed by truncated bytes cannot be recorded as a
    successful generation. anim remains part of the public call contract;
    a PNG returned for a GIF request is still accepted because upstream models
    may fall back to a static image.
    """
    del anim
    try:
        raw = base64.b64decode(str(b64_json or ""), validate=True)
    except (ValueError, binascii.Error) as exc:
        raise InvalidImageError("出图结果不是合法 base64") from exc
    if not raw:
        raise InvalidImageError("出图结果为空")

    try:
        with Image.open(io.BytesIO(raw)) as image:
            source_format = str(image.format or "").upper()
            image.verify()
        with Image.open(io.BytesIO(raw)) as image:
            image.load()
            width, height = image.size
            if source_format in ("PNG", "GIF"):
                normalized = raw
                output_format = source_format.lower()
            else:
                rgba = image.convert("RGBA")
                out = io.BytesIO()
                rgba.save(out, format="PNG")
                normalized = out.getvalue()
                output_format = "png"
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise InvalidImageError("出图结果不是有效图像") from exc

    if int(width) <= 0 or int(height) <= 0:
        raise InvalidImageError("出图结果图像尺寸无效")
    return NormalizedImage(
        b64_json=base64.b64encode(normalized).decode("ascii"),
        data=normalized,
        format=output_format,
        width=int(width),
        height=int(height),
    )


def _comparison_path(path: PurePath) -> PurePath:
    if not isinstance(path, PureWindowsPath):
        return path
    # Windows can return an extended path prefix on only one of the resolved paths.
    raw = str(path)
    if raw[:8].upper() == "\\\\?\\UNC\\":
        return PureWindowsPath("\\\\" + raw[8:])
    if re.match(r"^\\\\\?\\[A-Za-z]:\\", raw):
        return PureWindowsPath(raw[4:])
    return path


def _is_under_data_dir(base: PurePath, target: PurePath) -> bool:
    return _comparison_path(target).is_relative_to(_comparison_path(base))


def save_b64_image(
    cfg,
    task_id: str,
    idx: int,
    b64_json: str,
    *,
    anim: bool = False,
) -> dict:
    """Validate one generated image, normalize it to PNG/GIF, and save it."""
    task = tasks.get_task(tasks.database_path(cfg), task_id)
    if task is None:
        raise KeyError(task_id)
    image = normalize_b64_image(b64_json, anim=anim)
    raw = image.data
    ext = image.format
    width, height = image.width, image.height

    day = tasks.usage_date(float(task["created_at"])).replace("-", "")
    safe_key = re.sub(r"[^A-Za-z0-9._-]", "_", str(task["key_id"]))[:64] or "key"
    safe_task = re.sub(r"[^A-Za-z0-9._-]", "_", str(task_id))[:96] or "task"
    relative = (
        Path("cloud_images")
        / safe_key
        / day
        / ("%s_%d.%s" % (safe_task, int(idx), ext))
    )
    base = Path(cfg.data_dir).resolve()
    target = (base / relative).resolve()
    if not _is_under_data_dir(base, target):
        raise ValueError("图片路径越界")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:
        pass

    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_bytes(raw)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, target)
    return {
        "idx": int(idx),
        "path": relative.as_posix(),
        "width": width,
        "height": height,
        "bytes": len(raw),
        "expires_at": float(task["created_at"]) + output_ttl_seconds(str(task.get("source") or "api")),
    }


def read_generated_image(data_dir: str | Path, stored_path: str) -> tuple[bytes, str] | None:
    """Return archived bytes and their download extension, or None if unavailable."""
    try:
        base = Path(data_dir).resolve()
        source = (base / stored_path).resolve()
        if not _is_under_data_dir(base, source) or not source.is_file():
            return None
        data = source.read_bytes()
    except (OSError, RuntimeError, ValueError):
        return None
    kind = "gif" if source.suffix.lower() == ".gif" or data[:6] in (b"GIF87a", b"GIF89a") else "png"
    return data, kind
