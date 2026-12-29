#!/usr/bin/env python3
"""Start the API, web studio and admin panel for a self-hosted instance."""
from __future__ import annotations

import os
import hashlib
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from cryptography.fernet import Fernet


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from image2_bampiao import config as cfg_mod, gateway  # noqa: E402
from image2_bampiao.cloud import tasks, video_worker_api  # noqa: E402


DATA = Path(os.environ.get("BAMPIAO_CLOUD_DATA") or "/data").resolve()
CONFIG = DATA / "config.toml"
VAULT_KEY = Path(os.environ.get("BAMPIAO_VAULT_KEY") or DATA / "state" / "vault.key").resolve()


def _write_default_config() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    if CONFIG.exists():
        return
    CONFIG.write_text(
        """schema_version = 1
data_dir = "."
concurrency = 4
idle_recycle_min = 10
account_strategy = "balance"
account_fixed_id = ""

[ui]
port = 0

[notify]
desktop = false
webhook_enabled = false

[gateway]
global_concurrency = 16
account_concurrency = 1
render_concurrency = 16
reference_upload_concurrency = 4

[http_pool]
enabled = true
""",
        encoding="utf-8",
        newline="\n",
    )


def _init_data() -> cfg_mod.Config:
    _write_default_config()
    VAULT_KEY.parent.mkdir(parents=True, exist_ok=True)
    if not VAULT_KEY.exists():
        VAULT_KEY.write_bytes(Fernet.generate_key())
        os.chmod(VAULT_KEY, 0o600)
    cfg = cfg_mod.load(CONFIG)
    tasks.initialize(tasks.database_path(cfg))
    return cfg


def _bootstrap_key(cfg) -> None:
    keys = gateway.list_keys(cfg)
    if keys:
        return
    token = str(os.environ.get("BAMPIAO_BOOTSTRAP_KEY") or "").strip()
    if not token:
        raise RuntimeError("没有实例密钥：请在 .env 设置 BAMPIAO_BOOTSTRAP_KEY")
    name = str(os.environ.get("BAMPIAO_TENANT_NAME") or "My Studio").strip()[:80]
    daily = max(0, int(os.environ.get("BAMPIAO_TENANT_DAILY_LIMIT") or 100))
    concurrency = max(0, int(os.environ.get("BAMPIAO_TENANT_CONCURRENCY") or 2))
    gateway.add_key(cfg, name, daily=daily, concurrency=concurrency, key=token)


def _init_video(cfg) -> None:
    state = DATA / "state"
    state.mkdir(parents=True, exist_ok=True)
    video_root = DATA / "video"
    for name in ("vault", "inbox", "state", "archive", "logs"):
        (video_root / name).mkdir(parents=True, exist_ok=True)
    token_path = state / "video_worker_token"
    if token_path.is_file():
        token = token_path.read_text(encoding="utf-8").strip()
    else:
        token = ""
    if not token:
        token = "bpv_" + secrets.token_urlsafe(32)
        token_path.write_text(token, encoding="utf-8")
    try:
        os.chmod(token_path, 0o600)
    except OSError:
        pass
    if token:
        video_worker_api.add_token(
            cfg,
            hashlib.sha256(token.encode("utf-8")).hexdigest(),
            label="selfhost-worker",
        )
    vault_key = state / "video_vault.key"
    if not vault_key.exists():
        vault_key.write_bytes(Fernet.generate_key())
        try:
            os.chmod(vault_key, 0o600)
        except OSError:
            pass


def main() -> int:
    cfg = _init_data()
    _bootstrap_key(cfg)
    _init_video(cfg)
    env = dict(os.environ)
    env.update({
        "BAMPIAO_CLOUD_DATA": str(DATA),
        "BAMPIAO_CLOUD_SRC": str(ROOT),
        "BAMPIAO_VAULT_KEY": str(VAULT_KEY),
        "BAMPIAO_SELFHOST_MODE": "1",
        "GW_ADMIN_HOST": "0.0.0.0",
    })
    children: list[subprocess.Popen] = []
    stopping = threading.Event()

    def stop(_signum=None, _frame=None) -> None:
        if stopping.is_set():
            return
        stopping.set()
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    httpd = gateway.serve(cfg, host="0.0.0.0", port=8790, block=False)
    children.append(subprocess.Popen(
        [sys.executable, str(ROOT / "tools" / "gw_admin.py")],
        cwd=str(ROOT),
        env=env,
    ))
    children.append(subprocess.Popen(
        [sys.executable, str(ROOT / "tools" / "web_serve.py"), "--host", "0.0.0.0", "--port", "8792"],
        cwd=str(ROOT),
        env=env,
    ))
    print("Bampiao self-host started: web http://127.0.0.1:8792/bp/  api http://127.0.0.1:8790/v1  admin http://127.0.0.1:8791/bampiao-manage", flush=True)
    try:
        while not stopping.wait(1.0):
            for child in children:
                code = child.poll()
                if code is not None:
                    raise RuntimeError("子服务退出：pid=%s code=%s" % (child.pid, code))
    finally:
        stop()
        httpd.shutdown()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
