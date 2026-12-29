from __future__ import annotations

import asyncio
from pathlib import Path

from tests.fixtures.video_worker.fake_cloud import (
    FakeCloud,
    FakeCloudState,
    make_task,
)
from tests.test_video_worker_core import make_config
from video_worker.accounts import AccountManager
from video_worker.vault import Vault


def _manager(tmp_path: Path, count: int = 6) -> AccountManager:
    cfg = make_config(tmp_path)
    vault = Vault(cfg.vault_path, cfg.vault_key_file)
    vault.save(
        {
            "version": 1,
            "accounts": [
                {
                    "vm_id": f"vm-{i}",
                    "account_ref": f"a_{i:04x}",
                    "slot": i,
                    "status": "ready",
                    "seed_7d_count": 0,
                    "seed_7d_at": 0,
                    "cookies": {},
                    "cookies_exp": {},
                    "estimated_limit": 20,
                }
                for i in range(count)
            ],
        }
    )
    return AccountManager(cfg, vault)


def test_selection_respects_per_account_two_and_global_eight(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    chosen = []
    for _ in range(8):
        account = manager.select_for_task(make_task())
        assert account is not None
        assert manager.reserve(account["account_ref"])
        chosen.append(account["account_ref"])
    assert max(chosen.count(ref) for ref in set(chosen)) <= 2
    assert len(chosen) == 8
    assert manager.total_inflight() == 8
    # 加权最少使用优先分摊到空闲账号，不再总是先把单个号打满
    assert 4 <= len(set(chosen)) <= 8
    assert manager.free_slots() == 0


def test_remix_only_uses_parent_account_and_waits_when_full(tmp_path: Path) -> None:
    manager = _manager(tmp_path, 2)
    parent = "a_0001"
    task = make_task(
        mode="remix",
        parent={
            "account_ref": parent,
            "thread_ref": "/thread/parent",
            "media_name": "parent-0-00000000-0000-0000-0000-000000000001.mp4",
        },
    )
    assert manager.select_for_task(task)["account_ref"] == parent
    assert manager.reserve(parent)
    assert manager.reserve(parent)
    assert manager.select_for_task(task) is None
    assert not manager.reserve(parent)
    manager.release(parent)
    assert manager.select_for_task(task)["account_ref"] == parent


def test_selection_skips_full_and_challenge_accounts(tmp_path: Path) -> None:
    manager = _manager(tmp_path, 3)
    data = manager.vault.load()
    data["accounts"][0]["status"] = "full"
    data["accounts"][0]["full_until"] = 9999999999
    data["accounts"][1]["status"] = "challenge"
    manager.vault.save(data)
    account = manager.select_for_task(make_task())
    assert account is not None
    assert account["account_ref"] == "a_0002"


def test_unknown_retry_same_account_then_fail(tmp_path: Path) -> None:
    manager = _manager(tmp_path, 1)
    account = manager.select_for_task(make_task())
    assert account is not None
    manager.mark_error(account["account_ref"], "unknown")
    assert manager.by_ref(account["account_ref"])["status"] == "ready"
    assert manager.select_for_task(make_task()) is not None


def test_seed_seven_day_count_expires_after_seven_days(tmp_path: Path) -> None:
    manager = _manager(tmp_path, 1)
    account = manager.by_ref("a_0000")
    now = 1_000_000
    assert manager.weighted_seven_day_count(
        {**account, "seed_7d_count": 3, "seed_7d_at": now - 100}, now=now
    ) == 3
    assert manager.weighted_seven_day_count(
        {**account, "seed_7d_count": 3, "seed_7d_at": now - 7 * 86400 - 1}, now=now
    ) == 0


def test_ten_second_job_weighs_two_in_seven_day_count(tmp_path: Path) -> None:
    manager = _manager(tmp_path, 1)
    manager.record_success("a_0000", seconds=10)
    account = manager.by_ref("a_0000")
    assert manager.weighted_seven_day_count(account) == 2
