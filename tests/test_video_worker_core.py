from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from video_worker.accounts import AccountManager
from video_worker.classify import classify
from video_worker.cloud import CloudClient
from video_worker.config import WorkerConfig
from video_worker.browser import BrowserManager
from video_worker.egress import EgressGate, parse_trace
from video_worker.heartbeat import HeartbeatManager
from video_worker.ledger import WorkerLedger
from video_worker.logging_utils import JsonLogger, Redactor
from video_worker.mihomo_control import MihomoControl
from video_worker.muse_page import (
    MuseCancelled,
    MuseNotSent,
    MusePage,
    MuseSendUnconfirmed,
    PageObservation,
    PreparedSubmission,
    sha256_text,
)
from video_worker.vault import Vault, create_test_key, derive_account_ref


def make_config(tmp_path: Path) -> WorkerConfig:
    cfg = WorkerConfig(
        base_dir=tmp_path,
        vault_dir=tmp_path / "vault",
        vault_key_file=tmp_path / "secrets" / "vault.key",
        inbox_dir=tmp_path / "inbox",
        state_dir=tmp_path / "state",
        archive_dir=tmp_path / "archive",
        log_dir=tmp_path / "logs",
        worker_token_file=tmp_path / "secrets" / "worker_token",
        muse_transport="browser",
        proxy_enabled=False,
        trace_url="",
        heartbeat_interval=0.05,
        heartbeat_timeout=0.05,
        max_per_account=2,
        max_global=8,
        send_confirm_seconds=0.2,
        send_giveup_seconds=0.5,
        attachment_settle_seconds=0.05,
        attachment_ready_grace_seconds=0.1,
        input_upload_settle_seconds=0.01,
        download_timeout_seconds=0.5,
        generation_timeout_seconds=3.0,
        viewer_timeout_seconds=2.0,
        refetch_delays=(0.05, 0.05, 0.05),
        upload_retry_delays=(0.05, 0.1, 0.2),
        upload_max_attempts=4,
        unknown_backoff_seconds=0.05,
    )
    cfg.ensure_dirs()
    create_test_key(cfg.vault_key_file)
    cfg.worker_token_file.write_text("test-worker-token", encoding="utf-8")
    return cfg


def test_classify_uses_text_and_page_state() -> None:
    assert classify("最近 7 天的视频生成额度已达上限", {}, 200).reason == "rate_limited_7d"
    assert classify("这段没生成出来。", {}, 200).reason == "unknown"
    assert (
        classify("内容违反安全政策，不允许生成", {}, 200).reason == "content_policy"
    )
    assert (
        classify("这段没生成出来：最近 7 天视频生成额度已达上限，违反安全政策", {}, 200).reason
        == "content_policy"
    )
    assert classify("not available in your country", {}, 200).reason == "region_blocked"
    assert classify("服务繁忙，请稍后再试", {}, 200).reason == "upstream_busy"
    assert classify("要不要使用内置通道？", {}, 200).reason == "channel_question"
    assert classify("正常回答里提到验证", {}, 200).reason is None
    assert classify("", {"url": "https://muse.ai/login"}, 200).reason == "challenge"
    assert classify("", {"challenge": True}, 200).reason == "challenge"
    assert classify("", {"session_403": True}, 403).reason == "challenge"
    assert classify("视频生成额度已达上限", {"challenge": True}, 200).reason == "challenge"
    assert classify("抱歉，不允许。", {}, 200).reason is None
    assert classify("not allowed here", {}, 200).reason is None
    assert classify("不允许生成，涉及违规内容", {}, 200).reason == "content_policy"
    assert classify("not allowed: unsafe content", {}, 200).reason == "content_policy"


def test_ledger_is_wal_and_recovers_after_restart(tmp_path: Path) -> None:
    path = tmp_path / "worker.db"
    ledger = WorkerLedger(path)
    assert ledger.journal_mode() == "wal"
    ledger.begin_send(
        "vid_1",
        lease_id="ls_1",
        account_ref="a_1",
        prompt_sha256="abc",
        sent_at=100,
        user_bubble_count=1,
        attachment_count=2,
        thread_ref="/thread/t1",
        baseline_media_names=["old-0-00000000-0000-0000-0000-000000000001.mp4"],
    )
    ledger.mark_submitted("vid_1", "/thread/t1")
    ledger.close()

    reopened = WorkerLedger(path)
    assert reopened.journal_mode() == "wal"
    row = reopened.get("vid_1")
    assert row is not None
    assert row["send_state"] == "submitted"
    assert row["thread_ref"] == "/thread/t1"
    assert row["user_bubble_count"] == 1
    assert row["attachment_count"] == 2
    assert row["baseline_media_json"].find("old-0-") >= 0
    assert reopened.baseline_media_names("vid_1") == [
        "old-0-00000000-0000-0000-0000-000000000001.mp4"
    ]
    assert [r["job_id"] for r in reopened.inflight()] == ["vid_1"]
    reopened.set_setting("country:a_1", "US")
    assert reopened.get_setting("country:a_1") == "US"
    reopened.close()


def test_vault_fernet_roundtrip_and_inbox_import(tmp_path: Path) -> None:
    key_file = tmp_path / "secrets" / "vault.key"
    create_test_key(key_file)
    vault = Vault(tmp_path / "vault" / "accounts.enc", key_file)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    item = {
        "version": 1,
        "vm_id": "vm-123",
        "label": "测试号",
        "email": "Owner@Example.com",
        "egress_node": "TW-Fixed-01",
        "cookies": {"hatch_session": "cookie-secret-123"},
        "cookies_exp": {"hatch_session": 1999999999},
        "seed_7d_count": 3,
        "seed_7d_at": 1000,
        "source": "login",
    }
    path = inbox / "vm-123-1.json"
    path.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
    imported = vault.import_inbox(inbox)
    assert len(imported) == 1
    assert not path.exists()
    data = vault.load()
    assert data["accounts"][0]["vm_id"] == "vm-123"
    assert data["accounts"][0]["email"] == "owner@example.com"
    assert data["accounts"][0]["cookies"]["hatch_session"] == "cookie-secret-123"
    raw = (tmp_path / "vault" / "accounts.enc").read_bytes()
    assert b"cookie-secret-123" not in raw
    assert Fernet(key_file.read_bytes().strip()).decrypt(raw)
    assert imported[0]["account_ref"] == derive_account_ref("vm-123")


def test_pool_accounts_keeps_email_for_admin_display(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    vault = Vault(cfg.vault_path, cfg.vault_key_file)
    vault.save(
        {
            "version": 1,
            "accounts": [
                {
                    "vm_id": "vm-owner",
                    "account_ref": "a_1234",
                    "email": "owner@example.com",
                    "status": "ready",
                    "slot": 0,
                    "cookies": {"hatch_session": "secret"},
                    "cookies_exp": {},
                }
            ],
        }
    )
    pool = AccountManager(cfg, vault).pool_accounts()
    assert pool[0]["account_ref"] == "a_1234"
    assert pool[0]["email"] == "owner@example.com"


def test_account_manager_enforces_per_account_and_global_limits(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    vault = Vault(cfg.vault_path, cfg.vault_key_file)
    accounts = []
    for i in range(6):
        ref = f"a_{i:04x}"
        accounts.append(
            {
                "vm_id": f"vm-{i}",
                "account_ref": ref,
                "slot": i,
                "status": "ready",
                "seed_7d_count": 0,
                "seed_7d_at": 0,
                "cookies": {"hatch_session": f"secret-{i}"},
                "cookies_exp": {},
                "estimated_limit": 20,
            }
        )
    vault.save({"version": 1, "accounts": accounts})
    manager = AccountManager(cfg, vault)
    for i in range(6):
        ref = f"a_{i:04x}"
        assert manager.reserve(ref)
        assert manager.reserve(ref)
        assert not manager.reserve(ref)
    assert manager.total_inflight() == 12
    assert manager.free_slots() == 0
    for i in range(5):
        manager.release(f"a_{i:04x}")
    assert manager.total_inflight() == 7
    assert manager.free_slots() == 1


def test_egress_gate_requires_tw_and_caches(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    calls = []

    async def fetch(slot: int) -> str:
        calls.append(slot)
        return "ip=1\nloc=TW\ncolo=Fake\n"

    gate = EgressGate(cfg, fetch)
    account = {"account_ref": "a_1", "slot": 0, "egress_node": "TW-Fixed-01"}

    async def run() -> None:
        first = await gate.check(account)
        second = await gate.check(account)
        assert first.ok and second.ok
        assert len(calls) == 1
        assert parse_trace("loc=TW\nip=x")["loc"] == "TW"
        cfg.egress_country = "US"
        bad = await gate.check(account, force=True, expected_country="US")
        assert not bad.ok and bad.country == "TW"

    asyncio.run(run())


def test_vault_serializes_concurrent_record_success(tmp_path: Path) -> None:
    import threading

    cfg = make_config(tmp_path)
    vault = Vault(cfg.vault_path, cfg.vault_key_file)
    vault.save(
        {
            "version": 1,
            "accounts": [
                {
                    "vm_id": "vm-0",
                    "account_ref": "a_0000",
                    "slot": 0,
                    "status": "ready",
                    "seed_7d_count": 0,
                    "seed_7d_at": 0,
                    "cookies": {},
                    "cookies_exp": {},
                    "estimated_limit": 20,
                }
            ],
        }
    )
    manager = AccountManager(cfg, vault)
    barrier = threading.Barrier(2)

    def worker() -> None:
        barrier.wait()
        manager.record_success("a_0000", seconds=5)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    account = manager.by_ref("a_0000")
    assert account is not None
    assert len(account.get("local_7d_events") or []) == 2


def test_mihomo_select_any_region_node_and_read_current(
    tmp_path: Path, monkeypatch
) -> None:
    """12-18 竹子定：节点不限地区；是否在订阅里由 mihomo 自己校验。"""
    secret = tmp_path / "ctrl.secret"
    secret.write_text("x" * 32, encoding="utf-8")
    control = MihomoControl("http://127.0.0.1:17990", secret)
    calls = []

    def fake_request(method, path, payload=None):
        calls.append((method, path, payload))
        return {"now": "JP-Fixed-01", "all": ["JP-Fixed-01", "TW-Fixed-01"]} if method == "GET" else {}

    monkeypatch.setattr(control, "_request", fake_request)
    with pytest.raises(ValueError):
        control.select_node("PIN-1", "")
    with pytest.raises(ValueError):
        control.select_node("", "TW-Fixed-01")
    for node in ("TW-Fixed-01", "US-Fixed-01", "JP-Fixed-01", "Fast-B1-01"):
        control.select_node("PIN-1", node)
    assert calls == [
        ("PUT", "/proxies/PIN-1", {"name": node})
        for node in ("TW-Fixed-01", "US-Fixed-01", "JP-Fixed-01", "Fast-B1-01")
    ]
    assert control.current_node("PIN-12") == "JP-Fixed-01"
    assert calls[-1] == ("GET", "/proxies/PIN-12", None)
    assert control.current_node("") == ""


def test_redactor_removes_cookie_values_and_names(tmp_path: Path) -> None:
    redactor = Redactor()
    redactor.add_cookie("hatch_session", "super-secret-cookie-value")
    log = JsonLogger(tmp_path / "worker.jsonl", redactor)
    log.info("test", cookie="abc", nested={"hatch_session": "x"}, text="value=super-secret-cookie-value")
    content = (tmp_path / "worker.jsonl").read_text(encoding="utf-8")
    assert "super-secret-cookie-value" not in content
    assert '"cookie":"[REDACTED]"' in content
    assert '"hatch_session":"[REDACTED]"' in content


def test_heartbeat_runs_independently_and_stops_claims_after_three_failures() -> None:
    calls = []

    async def send(job_id: str, payload: dict) -> dict:
        calls.append((job_id, payload))
        raise RuntimeError("down")

    async def run() -> None:
        manager = HeartbeatManager(send, interval=0.02, timeout=0.05)
        manager.start(
            job_id="vid_1",
            lease_id="ls_1",
            account_ref="a_1",
            prompt_sha256="x",
        )
        await asyncio.sleep(0.12)
        await manager.stop("vid_1")
        assert len(calls) >= 3
        assert manager.accepting_claims is False

    asyncio.run(run())


class _FakePage:
    def __init__(self, observations: list[PageObservation], prompt: str = "") -> None:
        self.observations = list(observations)
        self.prompt = prompt
        self.clicks = 0
        self.stop_clicks = 0

    async def evaluate(self, script: str, cfg: dict) -> dict:
        if (
            isinstance(cfg, dict)
            and "stopSelector" in cfg
            and "userBubbleSelector" not in cfg
        ):
            self.stop_clicks += 1
            return "clicked"
        obs = self.observations.pop(0) if len(self.observations) > 1 else self.observations[0]
        return {
            "url": obs.url,
            "path": obs.path,
            "user_bubbles": list(obs.user_bubbles),
            "agent_text": obs.agent_text,
            "stop_visible": obs.stop_visible,
            "attachments": list(obs.attachments),
            "notice": obs.notice,
            "signed_out": obs.signed_out,
            "challenge_visible": obs.challenge_visible,
            "textarea_empty": obs.textarea_empty,
            "textarea_text": obs.textarea_text,
            "send_enabled": obs.send_enabled,
        }

    def locator(self, selector: str):
        page = self

        class Locator:
            @property
            def first(self):
                return self

            async def input_value(self) -> str:
                return page.prompt

            async def fill(self, text: str) -> None:
                page.prompt = text

        return Locator()


def test_confirm_sent_clicks_once_more_when_first_send_is_swallowed(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    cfg.send_confirm_seconds = 0.05
    cfg.send_giveup_seconds = 0.6
    cfg.send_reclick = True
    prompt = "测试提示词"
    prepared = PreparedSubmission(
        prompt=prompt,
        prompt_sha256=sha256_text(prompt),
        thread_ref="",
        user_bubble_count=0,
        attachment_count=0,
        baseline_media_names=[],
        prepared_at=100,
    )
    page = _FakePage(
        [
            PageObservation(
                url="https://muse.ai/thread/new",
                path="/thread/new",
                textarea_text=prompt,
                send_enabled=True,
            )
        ],
        prompt=prompt,
    )

    async def run() -> None:
        muse = MusePage(page, cfg)

        async def click_send() -> str:
            page.clicks += 1
            if page.clicks == 2:
                page.prompt = ""
                page.observations = [
                    PageObservation(
                        url="https://muse.ai/thread/t1",
                        path="/thread/t1",
                        user_bubbles=[prompt],
                        textarea_text="",
                    )
                ]
            return "clicked"

        muse.click_send = click_send  # type: ignore[method-assign]
        result = await muse.send_prepared(prepared)
        assert result.sent is True
        assert result.thread_ref == "/thread/t1"
        assert page.clicks == 2

    asyncio.run(run())


def test_send_prepared_requires_prompt_and_button_before_click(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    prepared = PreparedSubmission(
        prompt="完整提示词",
        prompt_sha256=sha256_text("完整提示词"),
        thread_ref="",
        user_bubble_count=0,
        attachment_count=0,
        baseline_media_names=[],
        prepared_at=100,
    )
    page = _FakePage([PageObservation()], prompt="被截断")

    async def run() -> None:
        with pytest.raises(MuseNotSent):
            await MusePage(page, cfg).send_prepared(prepared)

    asyncio.run(run())


def test_confirm_sent_distinguishes_not_sent_and_unconfirmed(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    cfg.send_confirm_seconds = 0.05
    cfg.send_giveup_seconds = 0.15
    prompt = "确认超时"
    prepared = PreparedSubmission(
        prompt=prompt,
        prompt_sha256=sha256_text(prompt),
        thread_ref="",
        user_bubble_count=0,
        attachment_count=0,
        baseline_media_names=[],
        prepared_at=100,
    )

    async def run() -> None:
        clear_page = _FakePage(
            [
                PageObservation(
                    url="https://muse.ai/thread/new",
                    path="/thread/new",
                    textarea_text=prompt,
                    send_enabled=False,
                )
            ],
            prompt=prompt,
        )
        with pytest.raises(MuseNotSent):
            await MusePage(clear_page, cfg).confirm_sent(prepared)

        changed_page = _FakePage(
            [
                PageObservation(
                    url="https://muse.ai/thread/new",
                    path="/thread/new",
                    textarea_text="",
                    send_enabled=False,
                )
            ],
            prompt="",
        )
        with pytest.raises(MuseSendUnconfirmed) as exc:
            await MusePage(changed_page, cfg).confirm_sent(prepared)
        assert exc.value.thread_ref == ""

        bubble_page = _FakePage(
            [
                PageObservation(
                    url="https://muse.ai/thread/new",
                    path="/thread/new",
                    user_bubbles=[prompt],
                    textarea_text="",
                )
            ],
            prompt="",
        )
        with pytest.raises(MuseSendUnconfirmed) as exc:
            await MusePage(bubble_page, cfg).confirm_sent(prepared)
        assert exc.value.thread_ref == ""

    asyncio.run(run())


def test_new_video_attachments_supports_count_baseline_and_excludes_parent() -> None:
    obs = PageObservation(
        attachments=[
            {"idx": 0, "video": True, "media_name": "old-1.mp4"},
            {"idx": 1, "video": True, "media_name": "old-2.mp4"},
            {"idx": 2, "video": True, "media_name": "parent.mp4"},
            {"idx": 3, "video": True, "media_name": "new.mp4"},
        ]
    )
    page = MusePage(None, WorkerConfig())
    assert [
        item["media_name"]
        for item in page.new_video_attachments(
            obs,
            [],
            ["parent.mp4"],
            baseline_attachment_count=2,
        )
    ] == ["new.mp4"]


def test_wait_generation_checks_cancel_and_accepts_new_attachment_while_stopping(
    tmp_path: Path,
) -> None:
    cfg = make_config(tmp_path)
    fresh = PageObservation(
        stop_visible=True,
        attachments=[{"idx": 0, "video": True, "media_name": "new.mp4"}],
    )
    page = _FakePage([fresh])

    async def run() -> None:
        muse = MusePage(page, cfg)
        result = await muse.wait_generation(
            baseline_media_names=[],
            cancel_check=lambda: True,
            timeout=1.0,
        )
        assert result.attachments[0]["media_name"] == "new.mp4"
        assert page.stop_clicks == 0
        result = await muse.wait_generation(
            baseline_media_names=[],
            timeout=1.0,
        )
        assert result.attachments[0]["media_name"] == "new.mp4"

    asyncio.run(run())


def test_wait_generation_clicks_stop_when_cancelled_before_video(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    page = _FakePage([PageObservation(stop_visible=True)])

    async def run() -> None:
        muse = MusePage(page, cfg)
        with pytest.raises(MuseCancelled):
            await muse.wait_generation(
                baseline_media_names=[],
                cancel_check=lambda: True,
                timeout=1.0,
            )
        assert page.stop_clicks == 1

    asyncio.run(run())


def test_fetch_original_checks_cancel_before_download(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)

    async def run() -> None:
        with pytest.raises(MuseCancelled):
            await MusePage(None, cfg).fetch_original(
                PageObservation(),
                tmp_path / "original.mp4",
                media_name="new.mp4",
                expected_seconds=5,
                cancel_check=lambda: True,
            )

    asyncio.run(run())


def test_context_for_rejects_missing_or_out_of_range_slot(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    browser = BrowserManager(cfg)

    async def run() -> None:
        with pytest.raises(ValueError):
            await browser.context_for({"account_ref": "a_1"})
        with pytest.raises(ValueError):
            await browser.context_for({"account_ref": "a_1", "slot": 99})

    asyncio.run(run())


def test_heartbeat_logs_claims_paused_and_resumed(tmp_path: Path) -> None:
    log = JsonLogger(tmp_path / "worker.jsonl", Redactor())
    calls = {"fail": True}

    async def send(job_id: str, payload: dict) -> dict:
        if calls["fail"]:
            raise RuntimeError("down")
        return {"lease_id": "ls", "lease_until": 1}

    async def run() -> None:
        manager = HeartbeatManager(send, interval=10, timeout=0.05, logger=log)
        for _ in range(3):
            await manager._beat(
                type(
                    "State",
                    (),
                    {
                        "job_id": "vid_1",
                        "lease_id": "ls",
                        "stage": "accepted",
                        "account_ref": "a_1",
                        "thread_ref": "",
                        "submitted_at": 0,
                        "prompt_sha256": "x",
                        "user_bubble_count": 0,
                        "attachment_count": 0,
                        "consecutive_failures": 0,
                        "last_error": "",
                        "last_ok_at": 0.0,
                        "lock": asyncio.Lock(),
                    },
                )()
            )
        assert manager.accepting_claims is False
        calls["fail"] = False
        manager.note_pool_success()
        assert manager.accepting_claims is True

    asyncio.run(run())
    text = (tmp_path / "worker.jsonl").read_text(encoding="utf-8")
    assert "claims_paused" in text
    assert "claims_resumed" in text


def test_cloud_client_contract_roundtrip(tmp_path: Path) -> None:
    from tests.fixtures.video_worker.fake_cloud import FakeCloud, FakeCloudState, make_task

    state = FakeCloudState()
    state.tasks.append({**make_task("vid_abc"), "lease_id": "ls_1"})
    with FakeCloud(state) as cloud:
        client = CloudClient(cloud.url, tmp_path / "token")
        (tmp_path / "token").write_text(state.token, encoding="utf-8")

        async def run() -> None:
            body = await client.claim({"worker_id": "w", "slots": {}})
            assert body["task"]["id"] == "vid_abc"
            assert body["lease_id"] == "ls_1"
            hb = await client.heartbeat("vid_abc", {"lease_id": "ls_1", "stage": "generating"})
            assert hb["lease_id"] == "ls_1"
            asset = tmp_path / "a.bin"
            asset.write_bytes(b"abc")
            put = await client.put_asset(
                "vid_abc", "video", asset, "ls_1", hashlib.sha256(b"abc").hexdigest()
            )
            assert put["stored"] is True
            done = await client.complete("vid_abc", {"lease_id": "ls_1"})
            assert done["status"] == "completed"

        asyncio.run(run())
