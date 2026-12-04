"""Cloud 10B: account groups, key permissions, and admin feedback UI."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
import threading
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from image2_bampiao import config as cfg_mod, gateway
from image2_bampiao.cloud import feedback, tasks
from image2_bampiao.httpgen import worker
from image2_bampiao.httpgen import vault as vault_mod

ROOT = Path(__file__).resolve().parent.parent
ADMIN_KEY = "admin-cloud10b-secret"
GATEWAY_KEY = "bp-cloud10b-key-must-not-render"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _account(account_id, email, plan, *, token="fake-token", error=""):
    return {
        "id": account_id,
        "email": email,
        "name": "",
        "password": "",
        "totp": "",
        "access_token": token,
        "refresh_token": "",
        "proxy": "http://127.0.0.1:7890",
        "plan": plan,
        "group": plan if plan in ("plus", "pro") else "free",
        "group_locked": False,
        "quota": 10,
        "enabled": True,
        "last_error": error,
        "probe_failed_at": time.time() if error else 0,
    }


def _admin_module(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "state").mkdir(parents=True, exist_ok=True)
    cfg_path, _ = cfg_mod.init(data / "config.toml")
    cfg = cfg_mod.load(cfg_path)

    key_path = data / "state" / "vault.key"
    key_path.write_bytes(Fernet.generate_key())
    monkeypatch.setenv("BAMPIAO_VAULT_KEY", str(key_path))
    monkeypatch.setenv("BAMPIAO_VAULT_USE_MK", "1")
    vault = vault_mod.Vault(data / "state" / "http_accounts.json")
    vault._write_all(
        [
            _account(
                "http:freebad",
                "broken@example.test",
                "free",
                token="",
                error="登录失败：token 已失效",
            ),
            _account("http:freeok", "free@example.test", "free"),
            _account("http:plus1", "plus-one@example.test", "plus"),
            _account("http:plus2", "plus-two@example.test", "plus"),
        ]
    )

    (data / "state" / "gateway_keys.json").write_text(
        json.dumps(
            {
                "keys": [
                    {
                        "id": "key-a",
                        "name": "竹林朋友",
                        "key": GATEWAY_KEY,
                        "enabled": True,
                        "daily_limit": 10,
                        "concurrency": 1,
                        "groups": ["free"],
                        "accounts": [],
                        "zhulin_user_id": "u-cloud10b",
                        "zhulin_nickname": "竹林朋友",
                        "zhulin_avatar": "",
                        "created_at": time.time() - 3600,
                    }
                ],
                "usage": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    tasks.initialize(tasks.database_path(cfg))

    monkeypatch.setenv("BAMPIAO_CLOUD_DATA", str(data))
    monkeypatch.setenv("BAMPIAO_CLOUD_SRC", str(ROOT))
    monkeypatch.setenv("GW_ADMIN_KEY", ADMIN_KEY)
    spec = importlib.util.spec_from_file_location(
        "gw_admin_cloud10b_%s" % uuid.uuid4().hex,
        ROOT / "tools" / "gw_admin.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.DATA = data
    module.KEYS = data / "state" / "gateway_keys.json"
    module.JOBS = data / "jobs"
    module.CLOUD_DB = data / "state" / "cloud.db"
    module.CLOUD_IMAGES = data / "cloud_images"
    module.CLEANUP_LOG = data / "logs" / "cloud-image-cleanup.log"
    module.AUDIT_LOG = data / "logs" / "admin-audit.log"
    module.ADMIN_REVOCATIONS = data / "state" / "admin_revoked_sessions.json"
    module.ADMIN_KEY = ADMIN_KEY
    module.PUBLIC_BASE = "https://hezhuzi.com"
    return module, cfg, vault


@contextmanager
def _server(admin):
    server = admin.ThreadingHTTPServer(("127.0.0.1", 0), admin.H)
    import threading

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _session(admin):
    token = admin._new_session()
    nonce = admin._session_nonce(token)
    return (
        {"Cookie": "%s=%s" % (admin.ADMIN_COOKIE, token)},
        admin._csrf_token(nonce),
    )


def _request(
    server,
    method,
    path,
    *,
    headers=None,
    form=None,
):
    import http.client

    body = None
    request_headers = dict(headers or {})
    if form is not None:
        body = urllib.parse.urlencode(form, doseq=True)
        request_headers["Content-Type"] = "application/x-www-form-urlencoded"
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    conn.request(method, path, body=body, headers=request_headers)
    response = conn.getresponse()
    raw = response.read()
    response_headers = {
        key.lower(): value for key, value in response.getheaders()
    }
    status = response.status
    conn.close()
    return status, response_headers, raw


def _post(server, auth_headers, path, csrf, form, *, extra_headers=None):
    return _request(
        server,
        "POST",
        path,
        headers={
            **auth_headers,
            "Origin": "https://hezhuzi.com",
            **(extra_headers or {}),
        },
        form={**form, "_csrf": csrf},
    )


def test_account_page_groups_batch_and_invalid_priority(tmp_path, monkeypatch):
    from image2_bampiao.cloud import runtime_pool

    admin, cfg, vault = _admin_module(tmp_path, monkeypatch)
    runtime_pool.sync_from_vault(cfg, vault.load())
    runtime_pool.set_state(
        tasks.database_path(cfg),
        "http:freebad",
        "suspect_dead",
    )
    auth_headers, csrf = _session(admin)
    with _server(admin) as server:
        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/?tab=pool",
            headers=auth_headers,
        )
        assert status == 200
        page = raw.decode("utf-8")
        assert "groupfilter-free" not in page
        assert "groupfilter-plus" not in page
        assert "groupfilter-pro" not in page
        assert "池内预估剩余次数" in page
        assert "最近批量体检" in page
        assert "broken@example.test" not in page
        assert "br***@example.test" in page
        assert page.index("fr***@example.test") < page.index("br***@example.test")
        assert "登录失效" in page and "人工停用" in page

        status, headers, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/pool_group",
            csrf,
            {
                "account_id": ["http:freeok", "http:plus1"],
                "group": "free",
                "tab": "pool",
            },
        )
        assert status == 303
        assert "tab=pool" in headers["location"]

    stored = {
        item["id"]: item
        for item in vault.load()
    }
    assert stored["http:freeok"]["group"] == "free"
    assert stored["http:plus1"]["group"] == "free"
    assert stored["http:plus1"]["group_locked"] is True
    vault.update("http:plus1", plan="pro")
    again = {
        item["id"]: item
        for item in vault.load()
    }
    assert again["http:plus1"]["group"] == "free"

    imported = admin._import_accounts(
        "new-pro@example.test----eyJfake-token",
        "pro",
    )
    assert {key: imported[key] for key in ("new", "upd", "bad")} == {
        "new": 1, "upd": 0, "bad": 0,
    }
    assert len(imported["ids"]) == 1
    imported_rows = {
        item["email"]: item
        for item in vault.load()
    }
    assert imported_rows["new-pro@example.test"]["group"] == "pro"
    assert imported_rows["new-pro@example.test"]["group_locked"] is True

    vault.update(
        "http:plus1",
        group="plus",
        group_locked=True,
        plan="<img src=x onerror=alert(1)>",
    )
    page = admin._page(csrf_token=csrf).encode("utf-8")
    assert b"<img src=x onerror=alert(1)>" not in page
    assert b"&lt;img src=x onerror=alert(1)&gt;" in page
    # 新版号池页：不再暴露分组操作，筛选与批量选择都在前端原地执行。
    assert b"data-setgroup" not in page
    assert b"pool-probe-selected-btn" in page
    assert b"syncPoolFilter" in page


def test_admin_import_updates_full_credentials_without_duplicate(tmp_path, monkeypatch):
    admin, _cfg, vault = _admin_module(tmp_path, monkeypatch)
    first_totp = "JBSWY3DPEHPK3PXPJBSWY3DP"
    first = admin._import_accounts(
        "full@example.test---first-password---%s---eyJfirst.header.sig"
        % first_totp,
        "free",
    )
    assert {key: first[key] for key in ("new", "upd", "bad")} == {
        "new": 1,
        "upd": 0,
        "bad": 0,
    }
    row = vault.find_by_email("full@example.test")
    assert row["password"] == "first-password"
    assert row["totp"] == first_totp
    assert row["access_token"] == "eyJfirst.header.sig"

    second_totp = "KRUGS4ZANFZSAYJAKRUGS4ZA"
    second = admin._import_accounts(
        "full@example.test----second-password----%s----eyJsecond.header.sig"
        % second_totp,
        "",
    )
    assert {key: second[key] for key in ("new", "upd", "bad")} == {
        "new": 0,
        "upd": 1,
        "bad": 0,
    }
    row = vault.find_by_email("full@example.test")
    assert row["password"] == "second-password"
    assert row["totp"] == second_totp
    assert row["access_token"] == "eyJsecond.header.sig"

    admin._import_accounts("full@example.test----eyJthird.header.sig", "")
    row = vault.find_by_email("full@example.test")
    assert row["password"] == "second-password"
    assert row["totp"] == second_totp
    assert row["access_token"] == "eyJthird.header.sig"

    page = admin._page(csrf_token="csrf")
    assert ".import-form .import-textarea" in page
    assert "min-height: 280px" in page
    assert "邮箱----密码----2FA----JWT" in page


def test_manual_group_survives_probe_update_race(tmp_path, monkeypatch):
    admin, _cfg, vault = _admin_module(tmp_path, monkeypatch)
    started = threading.Event()
    release = threading.Event()

    def delayed_quota(*_args, **_kwargs):
        started.set()
        assert release.wait(3)
        return {
            "ok": True,
            "remaining": 9,
            "plan_type": "pro",
        }

    monkeypatch.setattr(worker, "run_quota", delayed_quota)
    row = next(item for item in admin._pool_state() if item["id"] == "http:plus1")
    result = {}

    thread = threading.Thread(
        target=lambda: result.update(admin._probe_one(row)),
        daemon=True,
    )
    thread.start()
    assert started.wait(2)
    admin._set_pool_group(["http:plus1"], "pro")
    release.set()
    thread.join(timeout=3)
    assert result["ok"] is True

    stored = next(item for item in vault.load() if item["id"] == "http:plus1")
    assert stored["group"] == "pro"
    assert stored["group_locked"] is True


def test_key_page_masks_secret_and_update_is_immediate(tmp_path, monkeypatch):
    admin, cfg, _vault = _admin_module(tmp_path, monkeypatch)
    auth_headers, csrf = _session(admin)
    pool = admin._pool_state()
    key_picker = admin._key_account_controls(
        "key-a",
        admin._key_account_choices(pool),
        [],
    )
    assert "http:plus1" in key_picker
    assert "http:plus2" in key_picker
    assert "http:freeok" not in key_picker
    assert "http:freebad" not in key_picker
    keys_doc = json.loads(admin.KEYS.read_text(encoding="utf-8"))
    keys_doc["keys"][0]["name"] = "O'Brien"
    admin.KEYS.write_text(
        json.dumps(keys_doc, ensure_ascii=False),
        encoding="utf-8",
    )

    with _server(admin) as server:
        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/?tab=keys",
            headers=auth_headers,
        )
        assert status == 200
        page = raw.decode("utf-8")
        assert GATEWAY_KEY not in page
        assert "bp-clo…nder" in page
        assert "显示/复制密钥" in page
        assert "复制接入话术" in page
        assert 'data-key-name="O&#x27;Brien"' in page

        status, headers, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/key_update",
            csrf,
            {
                "id": "key-a",
                "name": "新朋友",
                "daily": "0",
                "concurrency": "0",
                "groups": ["free", "plus"],
                "accounts": ["http:plus1"],
                "enabled": "1",
                "tab": "keys",
            },
        )
        assert status == 303
        assert "tab=usage" in headers["location"]
        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/?tab=keys",
            headers=auth_headers,
        )
        assert status == 200
        assert "日上限 不限 · 并发 单密钥不限（全局" in raw.decode("utf-8")

        status, _, raw = _post(
            server,
            auth_headers,
            "/bampiao-manage/key_update",
            csrf,
            {
                "id": "key-a",
                "name": "JSON 新朋友",
                "daily": "3",
                "concurrency": "2",
                "groups": ["free"],
                "enabled": "1",
                "tab": "keys",
            },
            extra_headers={"Accept": "application/json"},
        )
        payload = json.loads(raw.decode("utf-8"))
        assert status == 200 and payload["ok"] is True and payload["tab"] == "usage"
        assert "key-card" in payload["html"] and "JSON 新朋友" in payload["html"]
        assert GATEWAY_KEY not in raw.decode("utf-8")

        before = admin.KEYS.read_bytes()
        status, _, raw = _post(
            server, auth_headers, "/bampiao-manage/key_update", csrf,
            {
                "id": "key-a", "name": "must not be saved", "daily": "9",
                "concurrency": "3", "groups": ["free"], "user_group_id": "missing-group",
            },
            extra_headers={"Accept": "application/json"},
        )
        assert json.loads(raw)["ok"] is False
        assert admin.KEYS.read_bytes() == before

        status, _, raw = _post(
            server,
            auth_headers,
            "/bampiao-manage/key_reveal",
            csrf,
            {"id": "key-a", "tab": "keys"},
        )
        assert status == 200
        assert json.loads(raw.decode("utf-8"))["key"] == GATEWAY_KEY

        status, _, _ = _request(
            server,
            "GET",
            "/bampiao-manage/invite?id=key-a",
            headers=auth_headers,
        )
        assert status == 405

    saved = gateway._load(cfg)
    record = next(item for item in saved["keys"] if item["id"] == "key-a")
    assert record["name"] == "JSON 新朋友"
    assert record["daily_limit"] == 3
    assert record["concurrency"] == 2
    assert record["groups"] == ["free"]
    assert record["accounts"] == []
    monkeypatch.setattr(gateway, "QUEUE_WAIT", 0.05)
    ok, reason, lease = gateway._reserve(cfg, record)
    try:
        assert ok, reason
    finally:
        if lease is not None:
            lease.release()

    audit = admin.AUDIT_LOG.read_text(encoding="utf-8")
    assert '"action":"key.update","object_id":"key-a"' in audit
    assert GATEWAY_KEY not in audit


def test_feedback_detail_images_status_and_csrf(tmp_path, monkeypatch):
    admin, cfg, _vault = _admin_module(tmp_path, monkeypatch)
    auth_headers, csrf = _session(admin)
    keyrec = gateway._find_key(gateway._load(cfg), GATEWAY_KEY)
    assert keyrec
    task_id = tasks.create_task(
        tasks.database_path(cfg),
        key_id=keyrec["id"],
        key_name=keyrec["name"],
        prompt="反馈关联任务",
        status="failed",
        source="web",
        reason="测试失败",
    )
    feedback_id = feedback.create_feedback(
        cfg,
        keyrec,
        message='<script>alert("反馈")</script>',
        contact="tester@example.test",
        client_context={"task_id": task_id, "page_version": "cloud10b-test"},
        images=[PNG],
    )["id"]
    other = gateway.add_key(cfg, "其他密钥", daily=10, concurrency=1)
    spoof_id = feedback.create_feedback(
        cfg,
        other,
        message="页面伪造了别人的任务号",
        contact="",
        client_context={"task_id": task_id},
        images=[],
    )["id"]

    with _server(admin) as server:
        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/?tab=feedback",
            headers=auth_headers,
        )
        assert status == 200
        page = raw.decode("utf-8")
        assert "&lt;script&gt;alert" in page
        assert GATEWAY_KEY not in page
        assert "复制定位包" in page

        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/feedback_detail?id=" + feedback_id,
            headers=auth_headers,
        )
        assert status == 200
        detail = json.loads(raw.decode("utf-8"))
        assert detail["task_id"] == task_id
        assert detail["context"]["task"]["id"] == task_id
        assert detail["images"][0]["url"].startswith(
            "/bampiao-manage/feedback_attachment?"
        )
        assert GATEWAY_KEY not in raw.decode("utf-8")

        status, image_headers, image = _request(
            server,
            "GET",
            detail["images"][0]["url"],
            headers=auth_headers,
        )
        assert status == 200
        assert image_headers["x-content-type-options"] == "nosniff"
        assert image == PNG

        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/feedback_detail?id=" + spoof_id,
            headers=auth_headers,
        )
        assert status == 200
        spoofed = json.loads(raw.decode("utf-8"))
        assert spoofed["task_id"] == ""
        assert spoofed["client_task_id"] == task_id

        status, _, _ = _request(
            server,
            "POST",
            "/bampiao-manage/feedback_status",
            headers=auth_headers,
            form={"id": feedback_id, "status": "seen"},
        )
        assert status == 403
        assert feedback.get_feedback(cfg, feedback_id)["status"] == "new"

        status, _, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/feedback_status",
            csrf,
            {"id": feedback_id, "status": "seen", "tab": "feedback"},
        )
        assert status == 303

    assert feedback.get_feedback(cfg, feedback_id)["status"] == "seen"
    audit = admin.AUDIT_LOG.read_text(encoding="utf-8")
    assert feedback_id in audit
    assert GATEWAY_KEY not in audit
    assert csrf not in audit


def test_probe_stop_is_post_only_and_requires_csrf(tmp_path, monkeypatch):
    admin, _cfg, _vault = _admin_module(tmp_path, monkeypatch)
    auth_headers, csrf = _session(admin)
    admin._PROBE = {
        "running": True,
        "done": 1,
        "total": 3,
        "cur": "测试号",
        "ok": 0,
        "fail": 0,
        "cur_id": "http:plus1",
        "stop": False,
        "log": [],
    }
    with _server(admin) as server:
        status, _, _ = _request(
            server,
            "GET",
            "/bampiao-manage/probe_stop",
            headers=auth_headers,
        )
        assert status == 405
        assert admin._PROBE["stop"] is False

        status, _, _ = _request(
            server,
            "POST",
            "/bampiao-manage/probe_stop",
            headers=auth_headers,
            form={},
        )
        assert status == 403
        assert admin._PROBE["stop"] is False

        status, _, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/probe_stop",
            csrf,
            {},
        )
        assert status == 200
        assert admin._PROBE["stop"] is True


def test_pool_v3_status_export_relogin_archive_delete_and_csrf(tmp_path, monkeypatch):
    from image2_bampiao.cloud import runtime_pool

    admin, cfg, vault = _admin_module(tmp_path, monkeypatch)
    auth_headers, csrf = _session(admin)
    db = tasks.database_path(cfg)
    runtime_pool.sync_from_vault(cfg, vault.load())
    runtime_pool.set_state(db, "http:freebad", "suspect_dead")
    vault.update("http:plus1", totp="JBSWY3DPEHPK3PXP")

    with _server(admin) as server:
        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/?tab=pool",
            headers=auth_headers,
        )
        page = raw.decode("utf-8")
        assert status == 200
        assert "登录失效" in page and "正常" in page
        assert "probe-console" in page and "全部体检" in page
        assert "检测异常账号" in page and "重测失效账号" in page
        assert "设为 Free" not in page and "设为 Plus" not in page
        assert "全选本页" in page and "全选当前筛选" in page
        assert "死亡" not in page and "死号" not in page

        status, headers, raw = _request(
            server,
            "GET",
            "/bampiao-manage/pool_export?state=suspect_dead",
            headers=auth_headers,
        )
        exported = raw.decode("utf-8")
        assert status == 200
        assert "broken@example.test" in exported
        assert "fake-token" not in exported and "JBSWY3DPEHPK3PXP" not in exported
        assert "attachment" in headers["content-disposition"]

        status, _, _ = _request(
            server,
            "POST",
            "/bampiao-manage/pool_delete",
            headers={**auth_headers, "Origin": "https://hezhuzi.com"},
            form={"account_id": ["http:freeok"]},
        )
        assert status == 403
        assert vault.get("http:freeok") is not None

        status, headers, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/pool_relogin",
            csrf,
            {"account_id": ["http:plus1"]},
        )
        assert status == 303 and "tab=pool" in headers["location"]
        assert runtime_pool.get_one(db, "http:plus1")["state"] == "recovering"

        status, headers, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/pool_delete",
            csrf,
            {"account_id": ["http:freeok"]},
        )
        assert status == 303 and "tab=pool" in headers["location"]

    assert vault.get("http:freeok") is None
    assert runtime_pool.get_one(db, "http:freeok") is None
    archives = list((admin.DATA / "state" / "archive").glob("removed-*.json"))
    assert len(archives) == 1
    audit = admin.AUDIT_LOG.read_text(encoding="utf-8")
    assert "pool.delete" in audit and "pool.relogin" in audit and "csrf.rejected" in audit
    assert GATEWAY_KEY not in audit


def test_user_groups_invite_management_and_member_update(tmp_path, monkeypatch):
    admin, cfg, _vault = _admin_module(tmp_path, monkeypatch)
    tasks.record_usage(tasks.database_path(cfg), key_id="key-a", ok_delta=2, img_delta=5)
    legacy = gateway.add_key(cfg, "Legacy API Hidden")
    auth_headers, csrf = _session(admin)
    admin_source = Path(admin.__file__).read_text(encoding="utf-8")
    assert "transition: all" not in admin_source
    assert "grid-template-rows" in admin_source or "--dur-pop" in admin_source
    with _server(admin) as server:
        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/?tab=usage",
            headers=auth_headers,
        )
        page = raw.decode("utf-8")
        assert status == 200
        assert "用户组与邀请" in page and "新建用户组" in page
        assert "members-table-body" in page and "member-source is-wechat" in page
        assert "注册时间" in page and "历史总生图数量" in page and "member-edit-icon" in page
        assert "Legacy API Hidden" not in page and "new-key-btn" not in page
        assert "group-card-filter" in page and "switch-control" in page
        assert "data-group-action=\"copy\"" in page

        status, headers, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/user_group_save",
            csrf,
            {
                "name": "邀请测试组",
                "daily_limit": "180",
                "concurrency": "4",
                "pool_groups": ["free", "plus"],
                "enabled": "1",
                "tab": "usage",
            },
        )
        assert status == 303 and "tab=usage" in headers["location"]
        group = next(item for item in admin._user_group_views() if item["name"] == "邀请测试组")
        assert group["invite_url"].endswith(group["invite_code"])
        assert group["pool_groups"] == ["free", "plus"]

        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/roster",
            headers=auth_headers,
        )
        roster = json.loads(raw.decode("utf-8"))
        assert status == 200 and roster["ok"] is True
        assert "group-card-filter" in roster["groups_html"]
        assert "微信" in roster["members_html"] and "竹林朋友" in roster["members_html"]
        assert 'data-label="注册时间"' in roster["members_html"]
        assert 'data-label="总计"' in roster["members_html"] and ">5</td>" in roster["members_html"]
        assert "member-edit-icon" in roster["members_html"]
        assert "Legacy API Hidden" not in roster["members_html"]
        assert all(item["id"] != legacy["id"] for item in roster["keys"])

        before = len(gateway.list_keys(cfg))
        status, _, raw = _post(
            server,
            auth_headers,
            "/bampiao-manage/add",
            csrf,
            {"name": "manual API must fail", "daily": "5", "concurrency": "1", "groups": ["free"]},
            extra_headers={"Accept": "application/json"},
        )
        assert status == 400
        assert json.loads(raw)["ok"] is False
        assert len(gateway.list_keys(cfg)) == before

        status, _, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/member_update",
            csrf,
            {
                "id": "key-a",
                "user_group_id": group["id"],
                "note": "重点朋友",
                "daily_limit": "7",
                "concurrency": "2",
                "tab": "usage",
            },
        )
        assert status == 303
        member = next(record for record in gateway.list_keys(cfg) if record["id"] == "key-a")
        assert member["user_group_id"] == group["id"]
        assert member["note"] == "重点朋友"
        assert member["daily_limit"] == 7
        assert member["concurrency"] == 2
        assert member["custom_quota"] is True

        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/user_groups",
            headers=auth_headers,
        )
        payload = json.loads(raw.decode("utf-8"))
        assert status == 200 and any(item["id"] == group["id"] for item in payload["groups"])

        status, _, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/user_group_toggle",
            csrf,
            {"id": group["id"], "tab": "usage"},
        )
        assert status == 303
        disabled = next(item for item in gateway.list_user_groups(cfg) if item["id"] == group["id"])
        assert disabled["enabled"] is False

        status, _, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/user_group_toggle",
            csrf,
            {"id": group["id"], "enabled": "1", "tab": "usage"},
        )
        assert status == 303
        enabled = next(item for item in gateway.list_user_groups(cfg) if item["id"] == group["id"])
        assert enabled["enabled"] is True

        status, _, _ = _post(
            server,
            auth_headers,
            "/bampiao-manage/user_group_toggle",
            csrf,
            {"id": group["id"], "enabled": "0", "tab": "usage"},
        )
        assert status == 303
        disabled = next(item for item in gateway.list_user_groups(cfg) if item["id"] == group["id"])
        assert disabled["enabled"] is False
    audit = admin.AUDIT_LOG.read_text(encoding="utf-8")
    assert "user_group.save" in audit and "member.update" in audit and "user_group.toggle" in audit
    assert GATEWAY_KEY not in audit


def test_phone_code_list_is_searchable_in_drawer_and_never_logs_codes(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    secret = "phone-code-test-secret-not-for-output"
    codes = ["654321", "112233"]
    captured = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_POST(self):
            captured["key"] = self.headers.get("X-Bampiao-Manual-Code-Key", "")
            captured["path"] = self.path
            payload = {
                "code": 0,
                "msg": "ok",
                "data": {
                    "items": [
                        {
                            "phone": "139****9000",
                            "code": codes[0],
                            "expire_at": "2099-01-01T00:05:00Z",
                        },
                        {
                            "phone": "138****8000",
                            "code": codes[1],
                            "expire_at": "2099-01-01T00:04:00Z",
                        },
                    ],
                    "total": 2,
                },
            }
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("ADMIN_TOKEN_SECRET", secret)
    monkeypatch.setenv(
        "ZHULIN_PHONE_MANUAL_URL",
        "http://127.0.0.1:%d/api/open/auth/phone/manual-codes" % upstream.server_port,
    )
    admin, _cfg, _vault = _admin_module(tmp_path, monkeypatch)
    auth_headers, csrf = _session(admin)
    try:
        page = admin._page(csrf_token=csrf)
        assert 'id="phone-codes-open"' in page
        assert 'id="phone-code-input"' not in page
        source = Path(admin.__file__).read_text(encoding="utf-8")
        assert "phone_codes" in source and "phone-code-search" in source
        assert "PHONE_CODES_CACHE = [];" in source
        with _server(admin) as server:
            status, _headers, raw = _request(
                server,
                "GET",
                "/bampiao-manage/phone_codes",
            )
            assert status == 401
            assert not captured

            status, headers, raw = _request(
                server,
                "GET",
                "/bampiao-manage/phone_codes",
                headers=auth_headers,
            )
            payload = json.loads(raw.decode("utf-8"))
            assert status == 200 and payload["ok"] is True
            assert [item["phone"] for item in payload["items"]] == ["139****9000", "138****8000"]
            assert [item["code"] for item in payload["items"]] == codes
            assert all(item["seconds_left"] > 0 for item in payload["items"])
            assert headers["cache-control"] == "no-store"
            assert captured == {
                "key": secret,
                "path": "/api/open/auth/phone/manual-codes",
            }
    finally:
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=2)

    audit = admin.AUDIT_LOG.read_text(encoding="utf-8")
    assert "phone_code.list" in audit
    assert all(code not in audit for code in codes) and secret not in audit


def test_pool_batch_enable_and_probe_selected_use_csrf_and_json(tmp_path, monkeypatch):
    admin, _cfg, vault = _admin_module(tmp_path, monkeypatch)
    auth_headers, csrf = _session(admin)
    admin._PROBE = {"running": False}
    called = threading.Event()
    captured = {}

    def fake_probe(*_args, **kwargs):
        captured.update(kwargs)
        called.set()

    monkeypatch.setattr(admin, "_probe_all_bg", fake_probe)
    with _server(admin) as server:
        status, _, raw = _post(
            server,
            auth_headers,
            "/bampiao-manage/pool_enable",
            csrf,
            {
                "account_id": ["http:freeok", "http:freebad"],
                "enabled": "0",
                "tab": "pool",
            },
            extra_headers={"Accept": "application/json"},
        )
        payload = json.loads(raw.decode("utf-8"))
        assert status == 200 and payload["ok"] is True
        assert payload["tab"] == "pool" and "act-row" in payload["html"]

        status, _, raw = _post(
            server,
            auth_headers,
            "/bampiao-manage/pool_probe_selected",
            csrf,
            {
                "account_id": ["http:freebad", "http:plus1"],
                "tab": "pool",
            },
            extra_headers={"Accept": "application/json"},
        )
        payload = json.loads(raw.decode("utf-8"))
        assert status == 200 and payload["ok"] is True
        assert called.wait(2)

    assert vault.get("http:freeok")["enabled"] is False
    assert vault.get("http:freebad")["enabled"] is False
    assert set(captured["account_ids"]) == {"http:freebad", "http:plus1"}
    audit = admin.AUDIT_LOG.read_text(encoding="utf-8")
    assert "pool.disable" in audit and "pool.probe_selected" in audit
    assert GATEWAY_KEY not in audit and csrf not in audit


def test_zero_counts_and_zero_health_score_render_explicit_zeros(tmp_path, monkeypatch):
    from image2_bampiao.cloud import runtime_pool

    admin, cfg, vault = _admin_module(tmp_path, monkeypatch)
    auth_headers, _csrf = _session(admin)
    db = tasks.database_path(cfg)
    for row in vault.load():
        vault.update(row["id"], enabled=False)
    runtime_pool.sync_from_vault(cfg, vault.load())
    runtime_pool.record_probe_result(
        db, "http:freebad", ok=False, err_class="auth_401", err_msg="401", has_totp=False,
    )
    pool = admin._pool_state()
    bad_row = next(item for item in pool if item["id"] == "http:freebad")
    assert bad_row["health_score"] == 0.0
    assert admin._m_esc(0) == "0"
    assert admin._m_esc(None) == ""

    with _server(admin) as server:
        status, _, raw = _request(
            server,
            "GET",
            "/bampiao-manage/?tab=board",
            headers=auth_headers,
        )
    assert status == 200
    page = raw.decode("utf-8")
    assert '<span class="kpi-delta warn">0 冷却</span>' in page
    assert "<span>0</span><small> / 4</small>" in page
    assert "正常 0" in page
    assert "冷却中 0" in page
    assert "自动重登中 0" in page
    assert "登录失效 0" in page
    assert "未检测 0" in page
    assert "人工停用 4" in page
    assert "<span>0</span><small> 笔</small>" in page
