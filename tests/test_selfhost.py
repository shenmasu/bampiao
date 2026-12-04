from __future__ import annotations

import importlib.util
import json
import sys
import threading
import uuid
from pathlib import Path

from image2_bampiao import config as cfg_mod, gateway


ROOT = Path(__file__).resolve().parent.parent


def _mkcfg(tmp_path):
    path, _ = cfg_mod.init(tmp_path / "config.toml")
    return cfg_mod.load(path)


def _load_web(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMPIAO_CLOUD_DATA", str(tmp_path))
    monkeypatch.setenv("BAMPIAO_CLOUD_SRC", str(ROOT))
    monkeypatch.setenv("BAMPIAO_VAULT_KEY", str(tmp_path / "state" / "vault.key"))
    monkeypatch.setenv("BAMPIAO_SELFHOST_MODE", "1")
    spec = importlib.util.spec_from_file_location(
        "web_selfhost_%s" % uuid.uuid4().hex,
        ROOT / "tools" / "web_serve.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.DATA = tmp_path
    return module


def test_selfhost_page_and_key_login(tmp_path, monkeypatch):
    module = _load_web(tmp_path, monkeypatch)
    cfg = _mkcfg(tmp_path)
    record = gateway.add_key(cfg, "Self-host tenant", daily=20, concurrency=2)
    server = module.ThreadingHTTPServer(("127.0.0.1", 0), module.H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        import http.client

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        conn.request("GET", "/bp/")
        response = conn.getresponse()
        page = response.read().decode("utf-8")
        assert response.status == 200
        assert '<meta name="selfhost-mode" content="1">' in page
        assert 'id="local-login-panel"' in page
        conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        body = json.dumps({"key": record["key"]}).encode("utf-8")
        conn.request(
            "POST",
            "/bp/auth/local/login",
            body=body,
            headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
        )
        response = conn.getresponse()
        payload = json.loads(response.read().decode("utf-8"))
        cookie = response.getheader("Set-Cookie", "").split(";", 1)[0]
        assert response.status == 200 and payload["authenticated"] is True
        assert cookie.startswith("bp_session=")
        conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        conn.request("GET", "/bp/auth/me", headers={"Cookie": cookie})
        response = conn.getresponse()
        me = json.loads(response.read().decode("utf-8"))
        assert response.status == 200 and me["authenticated"] is True
        assert me["user"]["nickname"] == "Self-host tenant"
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_selfhost_bootstrap_creates_config_vault_and_first_key(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMPIAO_CLOUD_DATA", str(tmp_path))
    monkeypatch.setenv("BAMPIAO_VAULT_KEY", str(tmp_path / "state" / "vault.key"))
    monkeypatch.setenv("BAMPIAO_BOOTSTRAP_KEY", "bp-selfhost-bootstrap-test-key")
    monkeypatch.setenv("BAMPIAO_TENANT_NAME", "First Studio")
    spec = importlib.util.spec_from_file_location(
        "selfhost_run_%s" % uuid.uuid4().hex,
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
    assert module.CONFIG.is_file()
    assert module.VAULT_KEY.is_file()
    keys = gateway.list_keys(cfg)
    assert len(keys) == 1
    assert keys[0]["name"] == "First Studio"
