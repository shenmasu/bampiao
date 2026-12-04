"""Normalize client reference images before they enter the HTTP image pool."""

from __future__ import annotations

import base64
import hashlib
import io
import threading
import time
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageChops, ImageFilter, ImageOps, UnidentifiedImageError

MAX_REFERENCE_IMAGES = 10
MAX_SOURCE_BYTES = 10 * 1024 * 1024
MAX_SOURCE_PIXELS = 80_000_000
MAX_EDGE = 1536
MIN_COMPRESS_EDGE = 1024
TARGET_BYTES = 500 * 1024
INPAINT_MAX_PNG_BYTES = 4 * 1024 * 1024
INPAINT_MAX_EDGE = 1536
INPAINT_MIN_EDGE = 1024
INPAINT_UPSTREAM_SIZES = (
    "1024x1024",
    "1536x1024",
    "1024x1536",
    "1792x1024",
    "1024x1792",
)
_PREPARE_SEMAPHORE = threading.BoundedSemaphore(4)


class ReferenceImageError(ValueError):
    """The reference image cannot be safely decoded or normalized."""


class PreparedReferenceImages(list):
    """List that tells gateway/render_once its data URIs are already normalized."""

    prepared = True

    def __init__(self, values: list[str], stats: dict[str, Any]):
        super().__init__(values)
        self.stats = dict(stats)


class InpaintError(ReferenceImageError):
    """A mask/base pair cannot be prepared or blended safely."""


@dataclass(frozen=True)
class InpaintPrepared:
    reference_images: PreparedReferenceImages
    mask_images: list[str]
    base_png: bytes
    mask_edit_png: bytes
    base_w: int
    base_h: int
    canvas_w: int
    canvas_h: int
    pad_x: int
    pad_y: int
    inner_w: int
    inner_h: int
    upstream_size: str
    stats: dict[str, Any]


def prepare_reference_images(images: list[Any] | None) -> PreparedReferenceImages:
    """Normalize reference images behind one bounded CPU gate."""
    if not _PREPARE_SEMAPHORE.acquire(timeout=10):
        raise InpaintError("服务器正在处理图片，请稍后再试")
    try:
        return normalize_reference_images(images)
    finally:
        _PREPARE_SEMAPHORE.release()


def _decode_reference(value: str | bytes | bytearray) -> tuple[bytes, str]:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value), "image/png"
    text = str(value or "")
    if not text.startswith("data:") or "," not in text:
        raise ReferenceImageError("参考图必须是 data URI")
    header, encoded = text.split(",", 1)
    mime = header[5:].split(";", 1)[0].lower()
    if not mime.startswith("image/"):
        raise ReferenceImageError("参考图类型无效")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception as exc:  # noqa: BLE001 - normalize to a stable public error
        raise ReferenceImageError("参考图 base64 无效") from exc
    return raw, mime


def _encode_data_uri(raw: bytes, mime: str) -> str:
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))


def _open_image(raw: bytes) -> tuple[Image.Image, int, str]:
    try:
        image = Image.open(io.BytesIO(raw))
        source_format = str(image.format or "").upper()
        width, height = image.size
        if width <= 0 or height <= 0 or width * height > MAX_SOURCE_PIXELS:
            raise ReferenceImageError("参考图像素尺寸无效")
        image.load()
        frames = int(getattr(image, "n_frames", 1) or 1)
        return ImageOps.exif_transpose(image), frames, Image.MIME.get(source_format, "")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ReferenceImageError("参考图无法解码") from exc


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA") or "transparency" in image.info


def _resize(image: Image.Image, edge: int) -> Image.Image:
    if max(image.size) <= edge:
        return image.copy()
    resized = image.copy()
    resized.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    return resized


def _save_webp(image: Image.Image, quality: int, *, lossless: bool = False) -> bytes:
    output = io.BytesIO()
    image.save(
        output,
        format="WEBP",
        quality=quality,
        method=6,
        lossless=lossless,
    )
    return output.getvalue()


def _compress(raw: bytes, image: Image.Image, source_mime: str) -> tuple[bytes, str, bool]:
    edge = max(image.size)
    working = _resize(image, min(MAX_EDGE, edge))
    if _has_alpha(image):
        working = working.convert("RGBA")
        try:
            candidate = _save_webp(working, 100, lossless=True)
        except OSError:
            candidate = b""
        if candidate and len(candidate) < len(raw):
            return candidate, "image/webp", True
        return raw, source_mime, False
    else:
        working = working.convert("RGB")
        qualities = (84, 80, 75, 68, 60)
    best = raw
    best_mime = source_mime
    current_edge = max(working.size)
    while True:
        for quality in qualities:
            try:
                candidate = _save_webp(working, quality)
            except OSError:
                candidate = b""
            if candidate and len(candidate) < len(best):
                best, best_mime = candidate, "image/webp"
            if candidate and len(candidate) < len(best) and len(candidate) <= TARGET_BYTES:
                return candidate, "image/webp", True
        if current_edge <= MIN_COMPRESS_EDGE:
            break
        next_edge = max(MIN_COMPRESS_EDGE, int(current_edge * 0.85))
        if next_edge >= current_edge:
            break
        working = _resize(working, next_edge)
        current_edge = max(working.size)
    return best, best_mime, best is not raw


def normalize_reference_images(images: list[Any] | None) -> PreparedReferenceImages:
    values = list(images or [])
    if len(values) > MAX_REFERENCE_IMAGES:
        raise ReferenceImageError("参考图最多 %d 张" % MAX_REFERENCE_IMAGES)
    encoded_by_hash: dict[str, str] = {}
    unique_bytes: dict[str, int] = {}
    ordered_hashes: list[str] = []
    source_bytes = 0
    prepared_ms = 0.0
    fallback_count = 0
    for position, value in enumerate(values, 1):
        raw, mime = _decode_reference(value)
        if not raw:
            raise ReferenceImageError("参考图为空")
        if len(raw) > MAX_SOURCE_BYTES:
            raise ReferenceImageError("单张参考图超过 10MB")
        source_bytes += len(raw)
        digest = hashlib.sha256(raw).hexdigest()
        ordered_hashes.append(digest)
        if digest in encoded_by_hash:
            continue
        image, frames, detected_mime = _open_image(raw)
        source_mime = detected_mime or mime
        start = time.monotonic()
        if frames > 1:
            encoded = _encode_data_uri(raw, source_mime)
            fallback_count += 1
        elif max(image.size) <= MAX_EDGE and len(raw) <= TARGET_BYTES:
            encoded = _encode_data_uri(raw, source_mime)
        else:
            compressed, output_mime, changed = _compress(raw, image, source_mime)
            encoded = _encode_data_uri(compressed, output_mime)
            unique_bytes[digest] = len(compressed)
            if not changed or len(compressed) >= len(raw):
                fallback_count += 1
            prepared_ms += (time.monotonic() - start) * 1000.0
        encoded_by_hash[digest] = encoded
        unique_bytes.setdefault(digest, len(raw))
    ordered = [encoded_by_hash[digest] for digest in ordered_hashes]
    stats = {
        "ref_count": len(values),
        "ref_unique_count": len(encoded_by_hash),
        "ref_source_bytes": source_bytes,
        "ref_upload_bytes": sum(unique_bytes.values()),
        "ref_prepare_ms": round(prepared_ms, 3),
        "ref_fallback_count": fallback_count,
    }
    return PreparedReferenceImages(ordered, stats)


def _encode_png(image: Image.Image) -> bytes:
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def _load_single_frame(raw: bytes, label: str) -> Image.Image:
    try:
        image = Image.open(io.BytesIO(raw))
        frames = int(getattr(image, "n_frames", 1) or 1)
        if frames != 1:
            raise InpaintError("%s不能是多帧动图" % label)
        width, height = image.size
        if width <= 0 or height <= 0 or width * height > MAX_SOURCE_PIXELS:
            raise InpaintError("%s像素尺寸无效" % label)
        image.load()
        return ImageOps.exif_transpose(image)
    except InpaintError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise InpaintError("%s无法解码" % label) from exc


def _mask_keep_channel(image: Image.Image) -> Image.Image:
    """Return an 8-bit keep mask: 255 keeps pixels, 0 marks edit pixels."""
    has_alpha = image.mode in ("RGBA", "LA") or "transparency" in image.info
    if has_alpha:
        alpha = image.convert("RGBA").getchannel("A")
        low = alpha.getextrema()[0]
        if low < 255:
            return alpha
    return image.convert("L")


def _ratio(width: int, height: int) -> float:
    return float(width) / float(height) if height else 0.0


def _ratio_deviation(value: float, target: float) -> float:
    if not value or not target:
        return 1.0
    return abs(value - target) / target


def _canvas_from_size(size: str) -> tuple[int, int] | None:
    text = str(size or "").strip().lower()
    if text not in INPAINT_UPSTREAM_SIZES:
        return None
    width, height = text.split("x", 1)
    return int(width), int(height)


def _auto_canvas_size(width: int, height: int) -> tuple[int, int]:
    ratio = _ratio(width, height)
    if ratio >= 1.15:
        return 1536, 1024
    if ratio <= 1.0 / 1.15:
        return 1024, 1536
    return 1024, 1024


def prepare_inpaint_inputs(
    ref_images: list[Any] | None,
    mask: str,
    *,
    size: str = "",
) -> InpaintPrepared:
    """Build the GPT canvas, mask and blend inputs for one masked edit."""
    if not _PREPARE_SEMAPHORE.acquire(timeout=10):
        raise InpaintError("服务器正在处理图片，请稍后再试")
    try:
        return _prepare_inpaint_inputs_locked(ref_images, mask, size=size)
    finally:
        _PREPARE_SEMAPHORE.release()


def _prepare_inpaint_inputs_locked(
    ref_images: list[Any] | None,
    mask: str,
    *,
    size: str,
) -> InpaintPrepared:
    values = list(ref_images or [])
    if len(values) != 1:
        raise InpaintError("局部重绘需要且仅需要 1 张参考图")
    base_raw, _base_mime = _decode_reference(values[0])
    if not base_raw:
        raise InpaintError("编辑底图为空")
    if len(base_raw) > MAX_SOURCE_BYTES:
        raise InpaintError("单张参考图超过 10MB")
    base = _load_single_frame(base_raw, "编辑底图")
    if max(base.size) > INPAINT_MAX_EDGE:
        base.thumbnail((INPAINT_MAX_EDGE, INPAINT_MAX_EDGE), Image.Resampling.LANCZOS)
    base = base.convert("RGBA")
    base_png = _encode_png(base)
    while len(base_png) > INPAINT_MAX_PNG_BYTES and max(base.size) > INPAINT_MIN_EDGE:
        width, height = base.size
        base = base.resize(
            (max(1, int(width * 0.85)), max(1, int(height * 0.85))),
            Image.Resampling.LANCZOS,
        )
        base_png = _encode_png(base)
    if len(base_png) > MAX_SOURCE_BYTES:
        raise InpaintError("编辑底图转 PNG 后超过 10MB")
    base_w, base_h = base.size

    mask_raw, _mask_mime = _decode_reference(mask)
    if not mask_raw:
        raise InpaintError("遮罩为空")
    if len(mask_raw) > MAX_SOURCE_BYTES:
        raise InpaintError("遮罩超过 10MB")
    mask_image = _load_single_frame(mask_raw, "遮罩")
    if mask_image.size != base.size and _ratio_deviation(
        _ratio(*mask_image.size), _ratio(base_w, base_h)
    ) > 0.05:
        raise InpaintError("遮罩比例与底图不一致")
    keep = _mask_keep_channel(mask_image).resize(
        (base_w, base_h), Image.Resampling.BILINEAR
    )
    edit = ImageOps.invert(keep)
    if int(edit.getextrema()[1] or 0) <= 0:
        raise InpaintError("遮罩未选中任何重绘区域")

    canvas_size = _canvas_from_size(size) or _auto_canvas_size(base_w, base_h)
    canvas_w, canvas_h = canvas_size
    deviation = _ratio_deviation(_ratio(base_w, base_h), _ratio(canvas_w, canvas_h))
    if deviation <= 0.03:
        inner_w, inner_h = canvas_w, canvas_h
        pad_x = pad_y = 0
    else:
        scale = min(canvas_w / float(base_w), canvas_h / float(base_h))
        inner_w = max(1, int(round(base_w * scale)))
        inner_h = max(1, int(round(base_h * scale)))
        pad_x = max(0, (canvas_w - inner_w) // 2)
        pad_y = max(0, (canvas_h - inner_h) // 2)

    inner_base = base.resize((inner_w, inner_h), Image.Resampling.LANCZOS)
    inner_keep = keep.resize((inner_w, inner_h), Image.Resampling.BILINEAR)
    canvas = Image.new("RGBA", (canvas_w, canvas_h), (32, 32, 32, 255))
    canvas.paste(inner_base, (pad_x, pad_y))
    canvas_keep = Image.new("L", (canvas_w, canvas_h), 255)
    canvas_keep.paste(inner_keep, (pad_x, pad_y))
    canvas_png = _encode_png(canvas)
    mask_png = _encode_png(canvas_keep)
    inner_edit = ImageOps.invert(inner_keep)

    stats = {
        "ref_count": 1,
        "ref_unique_count": 1,
        "ref_source_bytes": len(base_raw),
        "ref_upload_bytes": len(canvas_png),
        "ref_prepare_ms": 0.0,
        "ref_fallback_count": 0,
        "inpaint_canvas": "%dx%d" % (canvas_w, canvas_h),
        "inpaint_padding": "%d,%d" % (pad_x, pad_y),
        "inpaint_output": "%dx%d" % (base_w, base_h),
    }
    return InpaintPrepared(
        reference_images=PreparedReferenceImages(
            [_encode_data_uri(canvas_png, "image/png")], stats
        ),
        mask_images=[_encode_data_uri(mask_png, "image/png")],
        base_png=_encode_png(base),
        mask_edit_png=_encode_png(edit),
        base_w=base_w,
        base_h=base_h,
        canvas_w=canvas_w,
        canvas_h=canvas_h,
        pad_x=pad_x,
        pad_y=pad_y,
        inner_w=inner_w,
        inner_h=inner_h,
        upstream_size="%dx%d" % (canvas_w, canvas_h),
        stats=stats,
    )


def blend_inpaint_result(b64_json: str, prepared: InpaintPrepared) -> str:
    """Blend an upstream result back through the exact edit mask."""
    try:
        raw = base64.b64decode(str(b64_json or ""), validate=True)
    except Exception as exc:
        raise InpaintError("局部重绘结果不是合法 base64") from exc
    if not raw:
        raise InpaintError("局部重绘结果为空")
    generated = _load_single_frame(raw, "局部重绘结果").convert("RGBA")
    gen_w, gen_h = generated.size
    gen_ratio = _ratio(gen_w, gen_h)
    canvas_ratio = _ratio(prepared.canvas_w, prepared.canvas_h)
    base_ratio = _ratio(prepared.base_w, prepared.base_h)
    if _ratio_deviation(gen_ratio, canvas_ratio) <= 0.06:
        aligned = generated.resize(
            (prepared.canvas_w, prepared.canvas_h), Image.Resampling.LANCZOS
        )
        aligned = aligned.crop((
            prepared.pad_x,
            prepared.pad_y,
            prepared.pad_x + prepared.inner_w,
            prepared.pad_y + prepared.inner_h,
        ))
        if aligned.size != (prepared.base_w, prepared.base_h):
            aligned = aligned.resize(
                (prepared.base_w, prepared.base_h), Image.Resampling.LANCZOS
            )
    elif _ratio_deviation(gen_ratio, base_ratio) <= 0.06:
        aligned = generated.resize(
            (prepared.base_w, prepared.base_h), Image.Resampling.LANCZOS
        )
    else:
        raise InpaintError("局部重绘结果比例异常")

    base = Image.open(io.BytesIO(prepared.base_png)).convert("RGBA")
    if base.size != (prepared.base_w, prepared.base_h):
        base = base.resize((prepared.base_w, prepared.base_h), Image.Resampling.LANCZOS)
    edit = Image.open(io.BytesIO(prepared.mask_edit_png)).convert("L")
    if edit.size != base.size:
        edit = edit.resize(base.size, Image.Resampling.BILINEAR)
    feather = max(1.5, min(6.0, min(base.size) * 0.003))
    feathered = edit.filter(ImageFilter.GaussianBlur(radius=feather))
    clipped = ImageChops.darker(feathered, edit)
    layer = aligned.convert("RGBA")
    layer.putalpha(ImageChops.multiply(layer.getchannel("A"), clipped))
    result = Image.alpha_composite(base, layer)
    output = io.BytesIO()
    result.save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode("ascii")
