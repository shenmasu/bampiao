"""Shared input contract for cloud image generation."""

import re
from dataclasses import dataclass

VALID_QUALITY_VALUES = ("auto", "low", "medium", "high")
VALID_EDIT_KINDS = ("", "inpaint", "erase", "repair", "edit")
MASK_EDIT_KINDS = ("inpaint", "erase", "repair")
_PARENT_TASK_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


@dataclass(frozen=True)
class GenerationRequest:
    prompt: str
    n: int
    ref_images: list[str]
    timeout: float
    gif: bool
    quality: str
    size: str
    mask: str = ""
    edit_kind: str = ""
    parent_task_id: str = ""


def parse_generation_request(payload: object, *, default_timeout: float) -> GenerationRequest:
    if not isinstance(payload, dict):
        raise ValueError("JSON 请求体必须是对象")
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt required")
    n = _parse_n(payload.get("n", 1))
    refs = _parse_ref_images(payload.get("ref_images"))
    timeout = _parse_timeout(payload.get("timeout", default_timeout))
    gif = bool(payload.get("gif") or payload.get("anim"))
    quality = parse_quality(payload.get("quality"), gif=gif)
    size = str(payload.get("size") or "").strip()
    if size.lower() in ("", "auto"):
        size = ""
    mask = _parse_mask(payload.get("mask"))
    edit_kind = _parse_edit_kind(payload.get("edit_kind"))
    parent_task_id = _parse_parent_task_id(payload.get("parent_task_id"))
    if gif and (mask or edit_kind):
        raise ValueError("GIF 不支持局部重绘或智能改图")
    if mask:
        if len(refs) != 1:
            raise ValueError("局部重绘需要且仅需要 1 张参考图")
        if n != 1:
            raise ValueError("局部重绘首期只支持生成 1 张")
        if not edit_kind:
            edit_kind = "inpaint"
        elif edit_kind not in MASK_EDIT_KINDS:
            raise ValueError("带 mask 时 edit_kind 只能是 inpaint、erase 或 repair")
    else:
        if edit_kind in MASK_EDIT_KINDS:
            raise ValueError("局部重绘缺少 mask")
        if edit_kind == "edit" and not 1 <= len(refs) <= 6:
            raise ValueError("智能改图需要 1-6 张参考图")
    return GenerationRequest(
        prompt, n, refs, timeout, gif, quality, size,
        mask, edit_kind, parent_task_id,
    )


def parse_quality(value, *, gif: bool = False) -> str:
    if value is None:
        return "auto" if gif else "high"
    if not isinstance(value, str):
        raise ValueError("quality 必须是 auto、low、medium 或 high")
    quality = value.strip().lower()
    if quality not in VALID_QUALITY_VALUES:
        raise ValueError("quality 必须是 auto、low、medium 或 high")
    return quality


def _parse_n(value) -> int:
    if isinstance(value, bool):
        raise ValueError("n 必须是 1-4 的整数")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("n 必须是 1-4 的整数") from exc
    if number < 1 or number > 4:
        raise ValueError("n 必须是 1-4 的整数")
    return number


def _parse_ref_images(value) -> list[str]:
    if value in (None, ""):
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError("ref_images 必须是 data URI 字符串数组")
    return list(value)


def _parse_mask(value) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        raise ValueError("mask 必须是 PNG data URI 字符串")
    text = value.strip()
    if not text.startswith("data:image/") or ";base64," not in text:
        raise ValueError("mask 必须是 PNG data URI 字符串")
    return text


def _parse_edit_kind(value) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        raise ValueError("edit_kind 无效")
    kind = value.strip().lower()
    if kind not in VALID_EDIT_KINDS:
        raise ValueError("edit_kind 无效")
    return kind


def _parse_parent_task_id(value) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        raise ValueError("parent_task_id 无效")
    task_id = value.strip()
    if task_id and not _PARENT_TASK_RE.match(task_id):
        raise ValueError("parent_task_id 无效")
    return task_id


def _parse_timeout(value) -> float:
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("timeout 必须是 1-600 秒") from exc
    if not 1 <= timeout <= 600:
        raise ValueError("timeout 必须是 1-600 秒")
    return timeout
