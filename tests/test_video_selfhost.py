from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import sys
import threading
import time
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path

from image2_bampiao import config as cfg_mod, gateway
from image2_bampiao.cloud import video_api, video_tasks, video_worker_api


ROOT = Path(__file__).resolve().parent.parent


def _cfg(tmp_path):
    path, _ = cfg_mod.init(tmp_path / "config.toml")
    return cfg_mod.load(path)


def _record_pool(cfg, worker_id="worker-1"):
    video_tasks.record_pool(
        cfg,
        {
            "worker_id": worker_id,
            "worker": {
                "worker_id": worker_id,
                "version": "1.0.42",
                "free_slots": 2,
                "max_slots": 2,
                "egress_ok": True,
                "slots": [
                    {
                        "slot": 0,
                        "node": "direct",
                        "country": "US",
                        "status": "healthy",
                        "free": 1,
                    }
                ],
            },
            "accounts": [
                {
                    "account_ref": "a_selfhost",
                    "status": "ready",
                    "slot": 0,
                    "node": "direct",
                    "remaining_seconds": 600,
                }
            ],
        },
        now=int(time.time()),
    )


class _Cloud:
    def __init__(self, cfg):
        self.cfg = cfg
        self.handler = gateway._Handler
        self.handler.cfg = cfg
        self.handler.cloud_api = None
        self.handler.video_api = video_api.VideoAPI(
            cfg,
            authenticate=lambda token: gateway.authenticate_key(cfg, token),
            get_image_task=lambda *_args: None,
        )
        self.handler.video_worker_api = video_worker_api.VideoWorkerAPI(cfg)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def call(self, method: str, path: str, token: str = "", payload=None, headers=None):
        import http.client

        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        merged = dict(headers or {})
        if token:
            merged["Authorization"] = "Bearer " + token
        if body is not None:
            merged["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=merged)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception:
            parsed = None
        return response.status, parsed, raw


def test_selfhost_video_uses_instance_key_without_zhulin_identity(tmp_path):
    cfg = _cfg(tmp_path)
    record = gateway.add_key(cfg, "Owner", daily=20, concurrency=2)
    _record_pool(cfg)
    cloud = _Cloud(cfg)
    try:
        status, created, _ = cloud.call(
            "POST",
            "/v1/videos",
            record["key"],
            {"prompt": "雨后竹林", "size": "16:9", "seconds": "5"},
        )
        assert status == 202 and created["id"].startswith("vid_")
        assert created["model"] == "bampiao-video"

        status, listing, _ = cloud.call("GET", "/v1/videos", record["key"])
        assert status == 200 and listing["quota"]["limit"] == 0
        assert [item["id"] for item in listing["data"]] == [created["id"]]

        other = gateway.add_key(cfg, "Other")
        status, detail, _ = cloud.call("GET", "/v1/videos/" + created["id"], other["key"])
        assert status == 404 and detail["error"]["code"] == "not_found"
    finally:
        cloud.close()


def test_worker_token_and_pool_roundtrip(tmp_path):
    cfg = _cfg(tmp_path)
    token = "bpv-" + uuid.uuid4().hex
    video_worker_api.add_token(cfg, hashlib.sha256(token.encode()).hexdigest(), "test")
    key = gateway.add_key(cfg, "Owner")["key"]
    cloud = _Cloud(cfg)
    try:
        status, payload, _ = cloud.call(
            "POST",
            "/v1/_worker/video/pool",
            token,
            {
                "worker_id": "worker-1",
                "worker": {
                    "worker_id": "worker-1",
                    "version": "1.0.42",
                    "free_slots": 1,
                    "max_slots": 1,
                    "egress_ok": True,
                },
                "accounts": [{"account_ref": "a_1", "status": "ready", "slot": 0}],
            },
        )
        assert status == 200 and payload["ok"] is True
        assert video_tasks.get_pool_account(cfg, "a_1")["status"] == "ready"

        status, created, _ = cloud.call(
            "POST",
            "/v1/videos",
            key,
            {"prompt": "worker claim"},
        )
        assert status == 202
        status, claim, _ = cloud.call(
            "POST",
            "/v1/_worker/video/claim",
            token,
            {"worker_id": "worker-1", "wait_seconds": 0},
        )
        assert status == 200 and claim["task"]["id"] == created["id"]
    finally:
        cloud.close()


def test_selfhost_bootstrap_creates_video_worker_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMPIAO_CLOUD_DATA", str(tmp_path))
    monkeypatch.setenv("BAMPIAO_VAULT_KEY", str(tmp_path / "state" / "vault.key"))
    monkeypatch.setenv("BAMPIAO_BOOTSTRAP_KEY", "bp-selfhost-bootstrap-video")
    spec = importlib.util.spec_from_file_location(
        "selfhost_video_%s" % uuid.uuid4().hex,
        ROOT / "deploy" / "selfhost" / "run_stack.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.DATA = tmp_path
    module.CONFIG = tmp_path / "config.toml"
    module.VAULT_KEY = tmp_path / "state" / "vault.key"
    cfg = module._init_data()
    module._bootstrap_key(cfg)
    module._init_video(cfg)
    module._init_video(cfg)

    token_file = tmp_path / "state" / "video_worker_token"
    vault_key = tmp_path / "state" / "video_vault.key"
    assert token_file.is_file() and vault_key.is_file()
    assert len(video_worker_api.list_tokens(cfg)) == 1
    token = token_file.read_text(encoding="utf-8").strip()
    assert video_worker_api._authorized(
        cfg, {"Authorization": "Bearer " + token}
    )


def test_local_video_account_inbox_delivery(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "muse_inbox_local_%s" % uuid.uuid4().hex,
        ROOT / "tools" / "_muse_inbox.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    record = module.build_account_record(
        vm_id="vm_selfhost",
        label="demo",
        email="demo@example.com",
        egress_node="auto",
        cookies={"hatch_sess": "secret-session", "hatch_native_auth_device": "device"},
        cookies_exp={},
        seed_7d_count=0,
        seed_7d_at=0,
        source="login",
        login_country="US",
    )
    name = module.deliver_account(record, inbox=tmp_path, unix_ts=1700000000)
    target = tmp_path / name
    assert target.is_file()
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert saved["vm_id"] == "vm_selfhost"
    assert saved["login_country"] == "US"
    assert not list(tmp_path.glob("*.tmp"))


def test_web_video_proxy_forwards_session_and_signed_media(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler

    seen = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_GET(self):
            seen.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization", ""),
                    "range": self.headers.get("Range", ""),
                }
            )
            if self.headers.get("Range") == "bytes=0-3":
                body = b"1234"
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Range", "bytes 0-3/8")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b'{"data":[]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    upstream_thread.start()

    monkeypatch.setenv("BAMPIAO_CLOUD_DATA", str(tmp_path))
    monkeypatch.setenv("BAMPIAO_CLOUD_SRC", str(ROOT))
    monkeypatch.setenv("BAMPIAO_VAULT_KEY", str(tmp_path / "state" / "vault.key"))
    spec = importlib.util.spec_from_file_location(
        "web_video_proxy_%s" % uuid.uuid4().hex,
        ROOT / "tools" / "web_serve.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.GATEWAY_URL = "http://127.0.0.1:%d" % upstream.server_port

    server = ThreadingHTTPServer(("127.0.0.1", 0), module.H)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        module.H._authenticated_key = lambda _self: {"key": "bp-session-key"}
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        conn.request("GET", "/bp/v1/videos?limit=1")
        response = conn.getresponse()
        response.read()
        conn.close()
        assert response.status == 200
        assert seen[-1]["path"] == "/v1/videos?limit=1"
        assert seen[-1]["authorization"] == "Bearer bp-session-key"

        module.H._authenticated_key = lambda _self: None
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        conn.request(
            "GET",
            "/v1/videos/vid_x/content?variant=video&sig=ok",
            headers={"Range": "bytes=0-3"},
        )
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        assert response.status == 206 and raw == b"1234"
        assert response.getheader("Content-Range") == "bytes 0-3/8"
        assert seen[-1]["authorization"] == ""
        assert seen[-1]["range"] == "bytes=0-3"
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
        upstream.shutdown()
        upstream.server_close()
        upstream_thread.join(timeout=2)
