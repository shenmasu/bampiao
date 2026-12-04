"""Cloud 08: feedback upload, permanent storage, limits, and admin access."""

from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import sqlite3
import sys
import socket
import threading
import uuid
import urllib.request
from contextlib import closing
from contextlib import contextmanager
from pathlib import Path

import pytest

from image2_bampiao import config as cfg_mod
from image2_bampiao import gateway
from image2_bampiao.cloud import feedback, tasks

PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
    "/x8AAusB9Y9Zl9sAAAAASUVORK5CYII="
)
PNG = base64.b64decode(PNG_B64)
ROOT = Path(__file__).resolve().parent.parent


def _mkcfg(tmp_path):
    path, _ = cfg_mod.init(tmp_path / "config.toml")
    return cfg_mod.load(path)


def _multipart(fields: dict[str, str], files: list[bytes | dict], boundary: str):
    lines = []
    for name, value in fields.items():
        lines.extend(
            [
                ("--" + boundary).encode(),
                ('Content-Disposition: form-data; name="%s"' % name).encode(),
                b"",
                value.encode("utf-8"),
            ]
        )
    for index, file_item in enumerate(files):
        if isinstance(file_item, dict):
            data = file_item.get("data") or b""
            filename = file_item.get("filename") or "attachment-%d" % index
            content_type = file_item.get("content_type") or "application/octet-stream"
        else:
            data = file_item
            filename = "untrusted-%d.svg" % index
            content_type = "image/svg+xml"
        lines.extend(
            [
                ("--" + boundary).encode(),
                (
                    'Content-Disposition: form-data; name="attachments"; '
                    'filename="%s"' % filename
                ).encode(),
                ("Content-Type: %s" % content_type).encode(),
                b"",
                data,
            ]
        )
    lines.append(("--" + boundary + "--").encode())
    lines.append(b"")
    body = b"\r\n".join(lines)
    return body, "multipart/form-data; boundary=" + boundary


def _web_module(tmp_path, monkeypatch, admin_token=""):
    (tmp_path / "state").mkdir(exist_ok=True)
    monkeypatch.setenv("BAMPIAO_CLOUD_DATA", str(tmp_path))
    monkeypatch.setenv("BAMPIAO_VAULT_KEY", str(tmp_path / "state" / "vault.key"))
    spec = importlib.util.spec_from_file_location(
        "web_serve_cloud08_%s" % uuid.uuid4().hex,
        ROOT / "tools" / "web_serve.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.DATA = tmp_path
    module.ADMIN_TOKEN = admin_token
    return module


def _request(server, method, path, *, headers=None, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    connection.request(method, path, body=body, headers=headers or {})
    response = connection.getresponse()
    raw = response.read()
    result = (response.status, dict(response.getheaders()), raw)
    connection.close()
    return result


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def test_schema_v2_migration_keeps_existing_tasks(tmp_path):
    db = tmp_path / "state" / "cloud.db"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn:
        tasks._migration_1(conn)
        conn.execute("PRAGMA user_version=1")
        conn.execute(
            """
            INSERT INTO tasks(
                id, key_id, key_name, prompt, n, size, status, reason,
                error_code, account_id, created_at, source
            ) VALUES ('old-task', 'old-key', '旧朋友', '旧任务', 1, '',
                      'done', '', '', '', 100, 'web')
            """
        )
        conn.commit()

    assert tasks.initialize(db) == tasks.SCHEMA_VERSION == 6
    with closing(tasks.connect(db)) as conn:
        assert conn.execute(
            "SELECT prompt FROM tasks WHERE id = 'old-task'"
        ).fetchone()[0] == "旧任务"
        assert conn.execute(
            "SELECT COUNT(*) FROM feedback"
        ).fetchone()[0] == 0
        old = conn.execute(
            "SELECT stage, attempt_count, attempts_json, partial FROM tasks WHERE id = 'old-task'"
        ).fetchone()
        assert tuple(old) == ("", 0, "[]", 0)
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"account_runtime", "probe_runs"} <= tables


def test_nine_images_are_saved_and_ten_are_rejected(tmp_path):
    cfg = _mkcfg(tmp_path)
    rec = gateway.add_key(cfg, "反馈九图", daily=10, concurrency=1)
    result = feedback.create_feedback(
        cfg,
        rec,
        message="测试，可忽略",
        contact="",
        client_context={
            "task_id": "",
            "page_version": "test",
            "timezone": "Asia/Shanghai",
            "client_time": "2026-11-21T14:00:00+08:00",
            "source": "topbar",
            "viewport": {"width": 1280, "height": 720},
        },
        images=[PNG] * 9,
        now=1_800_000_000,
    )
    folder = tmp_path / "feedback" / result["id"]
    assert len(list(folder.glob("[0-9][0-9].png"))) == 9
    assert (folder / "context.json").is_file()

    with pytest.raises(feedback.FeedbackError) as caught:
        feedback.create_feedback(
            cfg,
            rec,
            message="十张",
            contact="",
            client_context={},
            images=[PNG] * 10,
            now=1_800_000_020,
        )
    assert caught.value.status == 400
    assert caught.value.code == "too_many_attachments"


def test_fake_extension_and_too_large_image_are_rejected(tmp_path):
    cfg = _mkcfg(tmp_path)
    rec = gateway.add_key(cfg, "坏图", daily=10, concurrency=1)
    with pytest.raises(feedback.FeedbackError) as caught:
        feedback.create_feedback(
            cfg,
            rec,
            message="伪造图片",
            contact="",
            client_context={},
            images=[b"<svg onload=alert(1)>"],
            now=1_800_000_000,
        )
    assert caught.value.code == "unsupported_attachment"

    oversized_png = PNG + b"x" * (feedback.MAX_IMAGE_BYTES - len(PNG) + 1)
    with pytest.raises(feedback.FeedbackError) as caught:
        feedback.create_feedback(
            cfg,
            rec,
            message="大图",
            contact="",
            client_context={},
            images=[oversized_png],
            now=1_800_000_020,
        )
    assert caught.value.status == 413
    assert caught.value.code == "attachment_too_large"


def test_text_pdf_and_office_attachments_are_stored_with_original_names(tmp_path):
    cfg = _mkcfg(tmp_path)
    rec = gateway.add_key(cfg, "generic attachments", daily=10, concurrency=1)
    result = feedback.create_feedback(
        cfg,
        rec,
        message="agent feedback",
        contact="debug@example.test",
        client_context={"source": "agent"},
        attachments=[
            {"data": b"line one\nline two\n", "filename": "debug.log", "content_type": "text/plain"},
            {"data": b"%PDF-1.4\nfeedback", "filename": "report.pdf", "content_type": "application/pdf"},
            {"data": b"PK\x03\x04fake-docx", "filename": "notes.docx", "content_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
        ],
        now=1_800_000_000,
    )
    folder = tmp_path / "feedback" / result["id"]
    assert (folder / "01.log").read_bytes().startswith(b"line one")
    assert (folder / "02.pdf").read_bytes().startswith(b"%PDF-")
    assert (folder / "03.docx").read_bytes().startswith(b"PK")
    context = json.loads((folder / "context.json").read_text(encoding="utf-8"))
    assert [row["original_name"] for row in context["attachments"]] == [
        "debug.log", "report.pdf", "notes.docx"
    ]
    assert [row["kind"] for row in context["attachments"]] == ["text", "document", "archive"]
    assert result["attachment_count"] == 3


def test_unsafe_binary_attachment_is_rejected(tmp_path):
    cfg = _mkcfg(tmp_path)
    rec = gateway.add_key(cfg, "unsafe attachment", daily=10, concurrency=1)
    with pytest.raises(feedback.FeedbackError) as caught:
        feedback.create_feedback(
            cfg,
            rec,
            message="unsafe",
            contact="",
            client_context={},
            attachments=[{"data": b"MZ\x00\x00", "filename": "tool.exe", "content_type": "application/octet-stream"}],
            now=1_800_000_000,
        )
    assert caught.value.code == "unsupported_attachment"


def test_request_total_limit_is_24mb(tmp_path):
    with pytest.raises(feedback.FeedbackError) as caught:
        feedback.parse_multipart(
            "multipart/form-data; boundary=x",
            b"x" * (feedback.MAX_REQUEST_BYTES + 1),
        )
    assert caught.value.status == 413
    assert caught.value.code == "request_too_large"


def test_rate_limit_is_three_per_minute(tmp_path):
    cfg = _mkcfg(tmp_path)
    rec = gateway.add_key(cfg, "限频", daily=10, concurrency=1)
    for index in range(3):
        feedback.create_feedback(
            cfg,
            rec,
            message="第 %d 条" % (index + 1),
            contact="",
            client_context={},
            images=[],
            now=1_800_000_000 + index,
        )
    with pytest.raises(feedback.FeedbackError) as caught:
        feedback.create_feedback(
            cfg,
            rec,
            message="第 4 条",
            contact="",
            client_context={},
            images=[],
            now=1_800_000_004,
        )
    assert caught.value.status == 429
    assert caught.value.code == "feedback_rate_limited_minute"
    assert caught.value.retry_after == 60
    assert len(feedback.list_feedback(cfg, key=rec["id"])) == 3


def test_rate_limit_is_thirty_per_day(tmp_path):
    cfg = _mkcfg(tmp_path)
    rec = gateway.add_key(cfg, "日限频", daily=10, concurrency=1)
    base = 1_800_000_000
    for index in range(30):
        feedback.create_feedback(
            cfg,
            rec,
            message="日限第 %d 条" % (index + 1),
            contact="",
            client_context={},
            images=[],
            now=base + index * 61,
        )
    with pytest.raises(feedback.FeedbackError) as caught:
        feedback.create_feedback(
            cfg,
            rec,
            message="第 31 条",
            contact="",
            client_context={},
            images=[],
            now=base + 30 * 61,
        )
    assert caught.value.status == 429
    assert caught.value.code == "feedback_rate_limited_day"
    assert len(feedback.list_feedback(cfg, key=rec["id"])) == 30


def test_context_contains_task_fields_but_never_key_value(tmp_path):
    cfg = _mkcfg(tmp_path)
    owner = gateway.add_key(cfg, "上下文朋友", daily=10, concurrency=1)
    task_id = tasks.create_task(
        tasks.database_path(cfg),
        key_id=owner["id"],
        key_name=owner["name"],
        prompt="画一张会暴露给管理员的相关任务",
        status="failed",
        reason="上游暂时不可用",
        error_code="GATEWAY_FAILED",
        account_id="http:1234567890abcdef",
        source="web",
        created_at=1_799_999_900,
    )
    result = feedback.create_feedback(
        cfg,
        owner,
        message="任务失败",
        contact="",
        client_context={
            "task_id": task_id,
            "page_version": "cloud-web-test",
            "timezone": "Asia/Shanghai",
            "client_time": "2026-11-21T14:10:00+08:00",
            "source": "task",
            "viewport": {"width": 390, "height": 844},
        },
        images=[PNG],
        image_meta=[{"original_bytes": len(PNG) * 3, "compression": "WebP"}],
        user_agent="Cloud08 Test Browser",
        now=1_800_000_000,
    )
    raw = (tmp_path / "feedback" / result["id"] / "context.json").read_text(
        encoding="utf-8"
    )
    context = json.loads(raw)
    assert owner["key"] not in raw
    assert context["key"]["name"] == "上下文朋友"
    assert context["task"]["id"] == task_id
    assert context["task"]["prompt"].startswith("画一张")
    assert context["task"]["account"] == "http:…cdef"
    assert context["client"]["user_agent"] == "Cloud08 Test Browser"
    assert context["client"]["viewport"] == {"width": 390, "height": 844}
    assert context["server"]["version"]
    assert context["images"][0]["original_bytes"] == len(PNG) * 3


def test_task_from_another_key_is_not_copied_into_context(tmp_path):
    cfg = _mkcfg(tmp_path)
    owner = gateway.add_key(cfg, "owner", daily=10, concurrency=1)
    other = gateway.add_key(cfg, "other", daily=10, concurrency=1)
    task_id = tasks.create_task(
        tasks.database_path(cfg),
        key_id=owner["id"],
        prompt="别人不能拿到这段提示词",
        source="web",
    )
    result = feedback.create_feedback(
        cfg,
        other,
        message="借用任务号",
        contact="",
        client_context={"task_id": task_id},
        images=[],
        now=1_800_000_000,
    )
    raw = (tmp_path / "feedback" / result["id"] / "context.json").read_text(
        encoding="utf-8"
    )
    assert "别人不能拿到这段提示词" not in raw
    assert json.loads(raw)["task"] is None


def test_http_upload_uses_bearer_and_magic_not_filename(tmp_path, monkeypatch):
    module = _web_module(tmp_path, monkeypatch)
    cfg = _mkcfg(tmp_path)
    rec = gateway.add_key(cfg, "HTTP 反馈", daily=10, concurrency=1)
    boundary = "cloud08-boundary"
    body, content_type = _multipart(
        {
            "message": "线上接口测试",
            "contact": "",
            "context": json.dumps(
                {
                    "page_version": "test",
                    "timezone": "Asia/Shanghai",
                    "viewport": {"width": 800, "height": 600},
                }
            ),
        },
        [PNG],
        boundary,
    )
    server = module.ThreadingHTTPServer(("127.0.0.1", 0), module.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, _, raw = _request(
            server,
            "POST",
            "/bp/feedback",
            headers={
                "Authorization": "Bearer " + rec["key"],
                "Content-Type": content_type,
                "Content-Length": str(len(body)),
            },
            body=body,
        )
        assert status == 201, raw
        payload = json.loads(raw.decode("utf-8"))
        assert payload["ok"] is True
        stored = tmp_path / "feedback" / payload["id"] / "01.png"
        assert stored.read_bytes() == PNG

        status, _, raw = _request(
            server,
            "POST",
            "/bp/feedback",
            headers={"Content-Type": content_type, "Content-Length": str(len(body))},
            body=body,
        )
        assert status == 401
        assert json.loads(raw.decode("utf-8"))["code"] == "invalid_key"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_http_upload_accepts_text_attachment_and_admin_can_download_it(tmp_path, monkeypatch):
    admin_token = "admin-" + uuid.uuid4().hex
    module = _web_module(tmp_path, monkeypatch, admin_token=admin_token)
    cfg = _mkcfg(tmp_path)
    rec = gateway.add_key(cfg, "HTTP attachment", daily=10, concurrency=1)
    boundary = "cloud08-attachment-boundary"
    body, content_type = _multipart(
        {"message": "attachment upload", "contact": "", "context": "{}"},
        [{"data": b"trace line\n", "filename": "trace.log", "content_type": "text/plain"}],
        boundary,
    )
    server = module.ThreadingHTTPServer(("127.0.0.1", 0), module.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, _, raw = _request(
            server,
            "POST",
            "/bp/feedback",
            headers={
                "Authorization": "Bearer " + rec["key"],
                "Content-Type": content_type,
                "Content-Length": str(len(body)),
            },
            body=body,
        )
        assert status == 201, raw
        feedback_id = json.loads(raw.decode("utf-8"))["id"]
        assert (tmp_path / "feedback" / feedback_id / "01.log").read_bytes() == b"trace line\n"

        status, _, raw = _request(
            server,
            "GET",
            "/admin/feedback/" + feedback_id,
            headers={"X-Admin-Token": admin_token},
        )
        assert status == 200
        detail = json.loads(raw.decode("utf-8"))
        assert detail["attachments"][0]["name"] == "trace.log"
        assert detail["attachments"][0]["kind"] == "text"

        status, headers, data = _request(
            server,
            "GET",
            "/admin/feedback/%s/attachments/1" % feedback_id,
            headers={"X-Admin-Token": admin_token},
        )
        assert status == 200 and data == b"trace line\n"
        assert headers["Content-Type"].startswith("text/plain")
        assert "attachment" in headers["Content-Disposition"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_admin_api_uses_header_xss_escapes_and_serves_images(tmp_path, monkeypatch):
    admin_token = "admin-" + uuid.uuid4().hex
    module = _web_module(tmp_path, monkeypatch, admin_token=admin_token)
    cfg = _mkcfg(tmp_path)
    rec = gateway.add_key(cfg, "管理员检查", daily=10, concurrency=1)
    result = feedback.create_feedback(
        cfg,
        rec,
        message='<script>alert("x")</script>',
        contact='<img src=x onerror=alert(1)>',
        client_context={},
        images=[PNG],
        now=1_800_000_000,
    )
    server = module.ThreadingHTTPServer(("127.0.0.1", 0), module.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, _, _ = _request(server, "GET", "/admin/feedback/" + result["id"])
        assert status == 403

        status, _, raw = _request(
            server,
            "GET",
            "/admin/feedback/" + result["id"],
            headers={"X-Admin-Token": admin_token},
        )
        assert status == 200
        text = raw.decode("utf-8")
        assert "&lt;script&gt;" in text
        assert "<script>" not in text
        detail = json.loads(text)
        assert detail["contact_html"].startswith("&lt;img")

        status, _, image = _request(
            server,
            "GET",
            "/admin/feedback/%s/images/1" % result["id"],
            headers={"X-Admin-Token": admin_token},
        )
        assert status == 200
        assert image == PNG

        status, _, raw = _request(
            server,
            "POST",
            "/admin/feedback/%s/status" % result["id"],
            headers={
                "X-Admin-Token": admin_token,
                "Content-Type": "application/json",
            },
            body=b'{"status":"seen"}',
        )
        assert status == 200
        assert json.loads(raw.decode("utf-8"))["status"] == "seen"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_agent_feedback_api_is_discoverable_and_accepts_attachment(tmp_path):
    cfg = _mkcfg(tmp_path)
    rec = gateway.add_key(cfg, "Agent feedback", daily=10, concurrency=1)
    port = _free_port()
    httpd = gateway.serve(cfg, host="127.0.0.1", port=port, block=False)
    base = "http://127.0.0.1:%d" % port
    try:
        capability = json.loads(urllib.request.urlopen(base + "/v1/feedback", timeout=10).read())
        assert capability["ok"] is True
        assert capability["max_attachments"] == 9

        payload = {
            "message": "agent reports a bug",
            "contact": "agent@example.test",
            "source": "agent",
            "attachments": [
                {
                    "name": "debug.log",
                    "content_type": "text/plain",
                    "data_base64": base64.b64encode(b"agent trace\n").decode("ascii"),
                }
            ],
        }
        request = urllib.request.Request(
            base + "/v1/feedback",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": "Bearer " + rec["key"],
                "Content-Type": "application/json",
            },
        )
        response = json.loads(urllib.request.urlopen(request, timeout=15).read())
        assert response["ok"] is True
        assert response["attachment_count"] == 1
        folder = tmp_path / "feedback" / response["id"]
        assert (folder / "01.log").read_bytes() == b"agent trace\n"
    finally:
        httpd.shutdown()
        httpd.server_close()
        httpd.cloud_api.close()
