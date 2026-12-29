from __future__ import annotations

import hashlib
import json
import logging
import subprocess
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)


PREVIEW_ARGS = [
    "-c:v",
    "libx264",
    "-preset",
    "veryfast",
    "-crf",
    "26",
    "-maxrate",
    "1500k",
    "-bufsize",
    "3000k",
    "-pix_fmt",
    "yuv420p",
    "-c:a",
    "aac",
    "-b:a",
    "96k",
    "-movflags",
    "+faststart",
]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def has_c2pa(path: Path) -> bool:
    data = Path(path).read_bytes()
    return b"c2pa" in data or b"jumb" in data


def probe_video(path: Path) -> dict[str, Any]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise ValueError("ffprobe 失败: " + (result.stderr or "").strip())
    info = json.loads(result.stdout or "{}")
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        raise ValueError("没有视频流")
    duration = float((info.get("format") or {}).get("duration") or 0)
    if duration <= 0:
        raise ValueError("视频时长无效")
    width = int(video.get("width") or 0)
    height = int(video.get("height") or 0)
    if width <= 0 or height <= 0:
        raise ValueError("视频宽高无效")
    return {
        "width": width,
        "height": height,
        "duration": duration,
        "bytes": Path(path).stat().st_size,
        "sha256": sha256_file(path),
        "has_c2pa": has_c2pa(path),
    }


def validate_original(
    path: Path,
    *,
    expected_ratio: str | None = None,
    input_path: Path | None = None,
) -> dict[str, Any]:
    info = probe_video(path)
    if input_path is not None and Path(input_path).exists():
        if sha256_file(input_path) == info["sha256"]:
            raise ValueError("原片与首帧相同")
    if expected_ratio:
        ratio = info["width"] / info["height"]
        expected = {
            "16:9": 16 / 9,
            "9:16": 9 / 16,
            "4:3": 4 / 3,
            "3:4": 3 / 4,
            "1:1": 1.0,
            "21:9": 21 / 9,
        }.get(expected_ratio)
        if expected is None:
            raise ValueError(f"不支持的视频比例: {expected_ratio}")
        if abs(ratio - expected) / expected > 0.05:
            raise ValueError(f"视频比例不符: {expected_ratio}")
    return info


def validate_fetched_original(
    path: Path,
    *,
    expected_seconds: int | float,
    accepted_seconds: list[float] | tuple[float, ...] | None = None,
    min_bytes: int = 100 * 1024,
) -> dict[str, Any]:
    target = Path(path)
    if not target.is_file() or target.stat().st_size <= min_bytes:
        raise ValueError("原片小于 100 KB")
    with target.open("rb") as handle:
        header = handle.read(16)
    if header[4:8] != b"ftyp":
        raise ValueError("原片不是有效的 MP4")
    info = probe_video(target)
    actual = float(info["duration"])
    candidates = [float(x) for x in (accepted_seconds or [expected_seconds]) if float(x) > 0]
    if not candidates:
        candidates = [float(expected_seconds)]
    matched = any(
        abs(actual - exp) <= (max(1.5, exp * 0.15) if exp > 10 else 1.5)
        for exp in candidates
    )
    if not matched:
        wants = "/".join(f"{exp:.1f}s" for exp in candidates)
        raise ValueError(f"原片时长与请求不符: 实测 {actual:.2f}s，期望 {wants}")
    return info


def make_preview(original: Path, preview: Path) -> dict[str, Any]:
    preview = Path(preview)
    preview.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", str(original), *PREVIEW_ARGS, str(preview)],
        capture_output=True,
        text=True,
        timeout=600,
    )
    if result.returncode != 0:
        raise RuntimeError("预览转码失败: " + (result.stderr or "").strip())
    return {
        "bytes": preview.stat().st_size,
        "sha256": sha256_file(preview),
    }


def make_thumbnail(original: Path, thumbnail: Path) -> dict[str, Any]:
    thumbnail = Path(thumbnail)
    thumbnail.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-ss",
            "1",
            "-i",
            str(original),
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(thumbnail),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError("封面生成失败: " + (result.stderr or "").strip())
    return {
        "bytes": thumbnail.stat().st_size,
        "sha256": sha256_file(thumbnail),
    }


def make_last_frame(original: Path, last_frame: Path) -> dict[str, Any]:
    """抽取视频最后一帧（高质量 JPEG），供尾帧接力 / 自动延长直接复用。

    使用 -sseof -1 + -update 1（不加 -frames:v 1），让 ffmpeg 持续覆盖直到解码完最后一帧，
    避免 -frames:v 1 只取到跳转后第一帧（提前数帧导致接力跳变）。
    """
    last_frame = Path(last_frame)
    last_frame.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-sseof",
            "-1",
            "-i",
            str(original),
            "-update",
            "1",
            "-q:v",
            "2",
            str(last_frame),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0 or not last_frame.is_file() or last_frame.stat().st_size == 0:
        # 极短视频或容器不支持 sseof 负偏移时退回到完整解码末尾帧。
        duration = 0.0
        try:
            duration = float(probe_video(original).get("duration") or 0.0)
        except Exception:
            duration = 0.0
        seek = max(0.0, duration - 1.0)
        fallback = subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-ss",
                f"{seek:.3f}",
                "-i",
                str(original),
                "-update",
                "1",
                "-q:v",
                "2",
                str(last_frame),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if fallback.returncode != 0 or not last_frame.is_file() or last_frame.stat().st_size == 0:
            raise RuntimeError("尾帧提取失败: " + ((fallback.stderr or result.stderr) or "").strip())
    return {
        "bytes": last_frame.stat().st_size,
        "sha256": sha256_file(last_frame),
    }


def make_assets(original: Path, out_dir: Path) -> dict[str, Any]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    preview = out_dir / "preview.mp4"
    thumbnail = out_dir / "thumbnail.jpg"
    last_frame = out_dir / "last_frame.jpg"
    result: dict[str, Any] = {
        "preview": make_preview(original, preview),
        "thumbnail": make_thumbnail(original, thumbnail),
        "paths": {"preview": preview, "thumbnail": thumbnail},
    }
    try:
        result["last_frame"] = make_last_frame(original, last_frame)
        result["paths"]["last_frame"] = last_frame
    except Exception as exc:
        # 尾帧抽取是增强能力，不能因极端视频封装问题把已完成的成片判失败，但必须记告警日志。
        LOGGER.warning("last_frame_extract_failed: %s: %s", type(exc).__name__, exc)
        last_frame.unlink(missing_ok=True)
    return result


def moov_before_mdat(path: Path) -> bool:
    data = Path(path).read_bytes()
    moov = data.find(b"moov")
    mdat = data.find(b"mdat")
    return moov != -1 and (mdat == -1 or moov < mdat)
