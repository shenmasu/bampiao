"""视频公开文案、失败码与输入参数校验。"""

from __future__ import annotations

import hashlib
import math
import re
import time
from datetime import datetime, timedelta, timezone

from .calendar import SHANGHAI_TZ
from .retention import (
    AGENT_OUTPUT_TTL_DAYS,
    DAY_SECONDS,
    WEB_OUTPUT_TTL_DAYS,
    reference_ttl_seconds,
)

# 视频热存与图片热存口径一致：网页版 7 天，API / Agent 24 小时（1 天）。
WEB_VIDEO_TTL_DAYS = WEB_OUTPUT_TTL_DAYS
API_VIDEO_TTL_DAYS = AGENT_OUTPUT_TTL_DAYS

VIDEO_MODEL = "bampiao-video"
VIDEO_ASPECTS = {
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "4:3": (960, 720),
    "3:4": (720, 960),
    "1:1": (720, 720),
    "21:9": (1680, 720),
}
VIDEO_SIZE_TO_RATIO = {
    "1280x720": "16:9",
    "720x1280": "9:16",
    "960x720": "4:3",
    "720x960": "3:4",
    "720x720": "1:1",
    "1680x720": "21:9",
    "16:9": "16:9",
    "9:16": "9:16",
    "4:3": "4:3",
    "3:4": "3:4",
    "1:1": "1:1",
    "21:9": "21:9",
}
MIN_SECONDS = 4
MAX_SECONDS = 30
ALLOWED_SECONDS = tuple(range(MIN_SECONDS, MAX_SECONDS + 1))
ALLOWED_MODES = ("t2v", "i2v", "fl2v", "ref2v", "remix", "extend", "edit")
EXTEND_STRATEGIES = ("auto", "thread", "last_frame")
VIDEO_INPUT_ROLES = (
    "first_frame",
    "last_frame",
    "reference_image",
    "reference_video",
    "reference_audio",
    "reference_doc",
)
SUBMISSION_RE = re.compile(r"^[A-Za-z0-9_-]{22,64}$")
VIDEO_ID_RE = re.compile(r"^vid_[0-9a-f]{12}$")
JOB_ID_RE = re.compile(r"^(?:vid_)?[0-9a-f]{12,64}$")
IMAGE_REF_RE = re.compile(r"^([^/]+)/(\d+)$")
VIDEO_REF_RE = re.compile(r"^(vid_[0-9a-f]{12})/(last_frame|thumbnail)$")
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
ALLOWED_REF_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
ALLOWED_REF_VIDEO_TYPES = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/3gpp": ".3gp",
}
ALLOWED_REF_AUDIO_TYPES = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
    "audio/opus": ".opus",
}
ALLOWED_REF_DOC_TYPES = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}
MAX_ATTACHMENTS = 10
MAX_INPUT_BYTES = 10 * 1024 * 1024
MAX_REF_VIDEO_BYTES = 40 * 1024 * 1024
MAX_REF_AUDIO_BYTES = 20 * 1024 * 1024
MAX_REF_DOC_BYTES = 20 * 1024 * 1024
MAX_TOTAL_INPUT_BYTES = 60 * 1024 * 1024
MAX_ASSET_BYTES = 60 * 1024 * 1024
MAX_REQUEST_BYTES = 64 * 1024 * 1024
MAX_INPUT_BYTES_BY_KIND = {
    "image": MAX_INPUT_BYTES,
    "video": MAX_REF_VIDEO_BYTES,
    "audio": MAX_REF_AUDIO_BYTES,
    "doc": MAX_REF_DOC_BYTES,
}

FAILURE_TEXT = {
    "content_policy": "内容未通过审核",
    "generation_failed": "这次没生成出来",
    "fetch_failed": "取回失败",
    "video_capacity_timeout": "排队超时",
    "video_maintenance_timeout": "通道修复超时",
    "worker_lost": "生成中断",
    "parent_account_unavailable": "这条已不能继续改",
    "cancelled": "已停止",
    "not_cancellable": "任务已发出，不能停止",
    "upstream_full": "当前可用额度已满，请稍后再试",
    "account_unavailable": "当前通道暂时不可用，请稍后重试",
    "region_blocked": "当前地区暂不支持该请求，请稍后重试",
    "not_sent": "任务尚未发出即中断，请直接重试",
}


def sha256_hex(value: str | bytes) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def prompt_hash(prompt: str) -> str:
    return sha256_hex(prompt)


def usage_date(timestamp: float | None = None) -> str:
    value = time.time() if timestamp is None else float(timestamp)
    return datetime.fromtimestamp(value, tz=timezone.utc).astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")


def usage_day_bounds(timestamp: float | None = None) -> tuple[int, int]:
    value = time.time() if timestamp is None else float(timestamp)
    now = datetime.fromtimestamp(value, tz=timezone.utc).astimezone(SHANGHAI_TZ)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    return int(start.timestamp()), int(end.timestamp())


def seconds_until_usage_reset(timestamp: float | None = None) -> int:
    value = time.time() if timestamp is None else float(timestamp)
    _, end = usage_day_bounds(value)
    return max(1, int(end - value))


def video_expires_at(created_at: float, source: str) -> int:
    days = WEB_VIDEO_TTL_DAYS if str(source) == "web" else API_VIDEO_TTL_DAYS
    return int(created_at + days * DAY_SECONDS)


def input_expires_at(created_at: float) -> int:
    return int(created_at + reference_ttl_seconds())


def parse_size(value) -> tuple[str, str]:
    if value is None or value == "":
        return "1280x720", "16:9"
    text = str(value).strip()
    ratio = VIDEO_SIZE_TO_RATIO.get(text)
    if ratio is None:
        raise ValueError(
            "size 只支持 1280x720、720x1280、960x720、720x960、720x720、1680x720 "
            "或 16:9、9:16、4:3、3:4、1:1、21:9"
        )
    width, height = VIDEO_ASPECTS[ratio]
    return "%dx%d" % (width, height), ratio


def parse_seconds(value) -> int:
    if value is None or value == "":
        return 5
    if isinstance(value, bool):
        raise ValueError("seconds 必须是 4 到 30 的整数秒")
    text = str(value).strip()
    try:
        parsed = int(text)
    except (TypeError, ValueError) as exc:
        raise ValueError("seconds 必须是 4 到 30 的整数秒") from exc
    if str(parsed) != text or parsed < MIN_SECONDS or parsed > MAX_SECONDS:
        raise ValueError("seconds 必须是 4 到 30 的整数秒")
    return parsed


def parse_extend_strategy(value) -> str:
    if value is None or value == "":
        return "auto"
    text = str(value).strip().lower()
    if text not in EXTEND_STRATEGIES:
        raise ValueError("strategy 只支持 auto、thread 或 last_frame")
    return text


def parse_crop(value) -> tuple[float, float, float, float] | None:
    if value is None or value == "":
        return None
    parts = [part.strip() for part in str(value).split(",")]
    if len(parts) != 4:
        raise ValueError("crop 必须是 x,y,w,h")
    try:
        x, y, width, height = (float(part) for part in parts)
    except ValueError as exc:
        raise ValueError("crop 必须是 0 到 1 的小数") from exc
    if not all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in (x, y, width, height)):
        raise ValueError("crop 必须是 0 到 1 的小数")
    if width <= 0 or height <= 0 or x + width > 1.0 + 1e-9 or y + height > 1.0 + 1e-9:
        raise ValueError("crop 裁框超出原图")
    return x, y, width, height


def crop_box(width: int, height: int, target_ratio: str, crop=None) -> tuple[int, int, int, int]:
    """算出要裁的像素框 (x, y, 宽, 高)。没给裁框就居中裁到目标比例。

    crop 是相对原图的小数，所以宽高比要换算成像素再比。
    """
    target = VIDEO_ASPECTS[target_ratio][0] / VIDEO_ASPECTS[target_ratio][1]
    if crop is not None:
        x, y, crop_w, crop_h = crop
        if crop_w <= 0 or crop_h <= 0:
            raise ValueError("crop 裁框超出原图")
        left, top = min(int(round(x * width)), width - 1), min(int(round(y * height)), height - 1)
        want_w, want_h = max(1, int(round(crop_w * width))), max(1, int(round(crop_h * height)))
        box = (left, top, min(want_w, width - left), min(want_h, height - top))
        # 贴边时四舍五入可能差 1 像素，再多就是裁框伸出了原图，裁出来的比例会走样。
        if box[2] < want_w - 1 or box[3] < want_h - 1:
            raise ValueError("crop 裁框超出原图")
        if abs(crop_w * width / (crop_h * height) - target) / target > 0.02:
            raise ValueError("crop 裁框宽高比与目标比例相差超过 2%")
        return box
    if width / height > target:
        crop_h = height
        crop_w = max(1, int(round(height * target)))
    else:
        crop_w = width
        crop_h = max(1, int(round(width / target)))
    return (width - crop_w) // 2, (height - crop_h) // 2, crop_w, crop_h


def public_error(status: int, code: str, message: str = "", *, retry_after: int | None = None):
    from .http_response import ApiResponse

    text = message or FAILURE_TEXT.get(code, {
        "bad_request": "请求参数无效",
        "invalid_key": "密钥无效",
        "video_not_enabled": "视频功能未开通",
        "entitlement_unavailable": "权益服务暂时不可用，请稍后重试",
        "not_found": "任务不存在",
        "idempotency_conflict": "同一幂等键对应不同请求",
        "video_not_ready": "视频尚未生成完成",
        "video_expired": "视频已过期",
        "image_expired": "参考图已过期",
        "body_too_large": "请求体超过 64 MB 或单个附件超出上限",
        "video_daily_limit": "今日视频额度已用完",
        "video_capacity_full": "视频号池余量已满",
        "video_download_busy": "当前已有原片下载，请稍后再试",
        "video_channel_maintenance": "视频通道修复中",
        "video_channel_off": "视频暂不支持",
        "cold_origin_offline": "归档存储暂时离线，稍后再试下载原图",
    }.get(code, code))
    headers = ()
    if retry_after is not None:
        headers = (("Retry-After", str(max(0, int(retry_after)))),)
    import json

    recoverable = code not in {"video_channel_off", "video_not_enabled", "not_found", "invalid_key"}
    retry_later = code in {
        "video_capacity_full", "video_daily_limit", "video_channel_maintenance",
        "video_download_busy", "rate_limited_7d", "entitlement_unavailable",
        "cold_origin_offline",
    }
    error = {
        "message": text,
        "code": code,
        "recoverable": recoverable,
        "retry_later": retry_later,
    }
    body = json.dumps({"error": error}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return ApiResponse(status, body, "application/json; charset=utf-8", headers)


def public_failure(code: str) -> dict:
    code = str(code or "generation_failed")
    if code not in FAILURE_TEXT:
        code = "generation_failed"
    return {"code": code, "message": FAILURE_TEXT[code]}
