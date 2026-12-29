"""Worker 1.0.6 回归测试：普通 mp4 文件名识别、续跑停播快退与英文下载菜单。"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from unittest.mock import patch

import video_worker
from video_worker.config import WorkerConfig
from video_worker.muse_page import MusePage, OBSERVE_JS, PageObservation


def _extract_media_name_py(value: str) -> str:
    """镜像 OBSERVE_JS 中 mediaName() 的两条匹配规则。"""
    assert r"\.(?:mp4|webm|mov)\b" in OBSERVE_JS
    uuid_match = re.search(
        r"[A-Za-z0-9][A-Za-z0-9._-]*-0-[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\.mp4",
        value,
        re.I,
    )
    if uuid_match:
        return uuid_match.group(0)
    plain_match = re.search(
        r"[A-Za-z0-9][A-Za-z0-9._-]*\.(?:mp4|webm|mov)\b",
        value,
        re.I,
    )
    return plain_match.group(0) if plain_match else ""


def test_media_name_matches_plain_and_uuid_mp4_without_matching_blob() -> None:
    assert (
        _extract_media_name_py("Open animated video flying-pig-eight-leg-table-final.mp4")
        == "flying-pig-eight-leg-table-final.mp4"
    )
    assert (
        _extract_media_name_py(
            "media-generation-bamboo-0-c0ca51c2-ed90-4cf1-b3bf-f4b833b3f578.mp4"
        )
        == "media-generation-bamboo-0-c0ca51c2-ed90-4cf1-b3bf-f4b833b3f578.mp4"
    )
    assert (
        _extract_media_name_py(
            "打开动画视频flying-pig-eight-leg-table-final.mp4"
        )
        == "flying-pig-eight-leg-table-final.mp4"
    )
    assert (
        _extract_media_name_py("blob:https://muse.ai/0070f649-82da-4262-aae0-097091eacf7a")
        == ""
    )


def test_wait_generation_resumed_exits_after_grace_without_full_timeout(tmp_path: Path) -> None:
    cfg = WorkerConfig(base_dir=tmp_path, generation_timeout_seconds=420.0)
    mp = MusePage(page=None, config=cfg)

    async def fake_observe() -> PageObservation:
        return PageObservation(
            url="https://muse.ai/thread/t-1",
            stop_visible=False,
            user_bubbles=["p"],
            attachments=[],
        )

    mp.observe = fake_observe  # type: ignore[method-assign]
    clock = [0.0]

    async def fast_sleep(_delay: float) -> None:
        clock[0] += 5.0

    with patch("video_worker.muse_page.time.monotonic", side_effect=lambda: clock[0]), patch(
        "video_worker.muse_page.asyncio.sleep", side_effect=fast_sleep
    ):
        obs = asyncio.run(
            mp.wait_generation(
                baseline_media_names=[],
                timeout=420.0,
                resumed=True,
            )
        )
    assert obs.url == "https://muse.ai/thread/t-1"
    assert clock[0] < 60.0


def test_context_menu_regex_supports_english_download() -> None:
    source = (
        Path(video_worker.__file__).resolve().parent / "muse_page.py"
    ).read_text(encoding="utf-8")
    assert r"^\s*(?:下载|下載|Download)\s*$" in source
