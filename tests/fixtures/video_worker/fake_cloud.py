from __future__ import annotations

import hashlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


class FakeCloudState:
    def __init__(self, token: str = "test-worker-token") -> None:
        self.token = token
        self.tasks: list[dict[str, Any]] = []
        self.claims: list[dict[str, Any]] = []
        self.heartbeats: list[dict[str, Any]] = []
        self.assets: dict[str, dict[str, bytes]] = {}
        self.completed: dict[str, dict[str, Any]] = {}
        self.failed: dict[str, dict[str, Any]] = {}
        self.inputs: dict[str, bytes] = {}
        self.pool_calls: list[dict[str, Any]] = []
        self.commands: list[dict[str, Any]] = []
        self.paused = False
        self.claim_wait_seconds = 0.0
        self.asset_failures: dict[str, int] = {}
        self.asset_attempts: dict[str, int] = {}
        self.asset_retry_times: dict[str, list[float]] = {}
        self.lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server_version = "FakeCloud/1"

    def log_message(self, fmt: str, *args) -> None:
        return

    @property
    def state(self) -> FakeCloudState:
        return self.server.state  # type: ignore[attr-defined]

    def _json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth(self) -> bool:
        if self.headers.get("Authorization") != f"Bearer {self.state.token}":
            self._json(401, {"error": "invalid_worker_token"})
            return False
        return True

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def do_GET(self) -> None:
        if not self._auth():
            return
        path = urlparse(self.path).path
        if "/inputs/" in path:
            job_id = path.split("/")[-3]
            idx = int(path.rsplit("/", 1)[-1])
            data = self.state.inputs.get(f"{job_id}/{idx}")
            if data is None:
                return self._json(404, {"error": "not_found"})
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        return self._json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if not self._auth():
            return
        path = urlparse(self.path).path
        prefix = "/v1/_worker/video"
        if not path.startswith(prefix):
            return self._json(404, {"error": "not_found"})
        path = path[len(prefix) :]
        body = self._read_json()
        if path == "/pool":
            with self.state.lock:
                self.state.pool_calls.append(body)
                commands = list(self.state.commands)
                self.state.commands = []
            return self._json(200, {"ok": True, "commands": commands})
        if path == "/claim":
            with self.state.lock:
                self.state.claims.append(body)
                task = None
                if self.state.tasks and not self.state.paused:
                    task = self.state.tasks.pop(0)
                paused = self.state.paused
            if not task:
                return self._json(
                    200,
                    {
                        "task": None,
                        "paused": paused,
                        "retry_after": 1,
                    },
                )
            return self._json(
                200,
                {
                    "lease_id": task.get("lease_id", "ls_test"),
                    "lease_seconds": 120,
                    "task": {k: v for k, v in task.items() if k != "lease_id"},
                },
            )
        parts = path.strip("/").split("/")
        if len(parts) == 2 and parts[1] == "heartbeat":
            job_id = parts[0]
            with self.state.lock:
                self.state.heartbeats.append({"job_id": job_id, **body})
            return self._json(
                200,
                {
                    "lease_id": body.get("lease_id"),
                    "lease_until": int(time.time()) + 120,
                    "cancel_requested": False,
                    "resume_ok": True,
                },
            )
        if len(parts) == 2 and parts[1] == "complete":
            job_id = parts[0]
            with self.state.lock:
                self.state.completed[job_id] = body
            return self._json(
                200,
                {"ok": True, "status": "completed", "completed_at": int(time.time())},
            )
        if len(parts) == 2 and parts[1] == "fail":
            job_id = parts[0]
            with self.state.lock:
                self.state.failed[job_id] = body
            return self._json(
                200,
                {
                    "ok": True,
                    "status": "queued" if body.get("resubmit_allowed") else "failed",
                    "resubmit_allowed": bool(body.get("resubmit_allowed")),
                },
            )
        return self._json(404, {"error": "not_found"})

    def do_PUT(self) -> None:
        if not self._auth():
            return
        path = urlparse(self.path).path
        prefix = "/v1/_worker/video"
        if not path.startswith(prefix):
            return self._json(404, {"error": "not_found"})
        rest = path[len(prefix) :].strip("/").split("/")
        if len(rest) != 3 or rest[1] != "assets":
            return self._json(404, {"error": "not_found"})
        job_id, _, kind = rest
        length = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(length)
        sha = self.headers.get("X-Sha256") or ""
        key = f"{job_id}/{kind}"
        with self.state.lock:
            self.state.asset_attempts[key] = self.state.asset_attempts.get(key, 0) + 1
            self.state.asset_retry_times.setdefault(key, []).append(time.time())
            remaining = self.state.asset_failures.get(key, 0)
            if remaining > 0:
                self.state.asset_failures[key] = remaining - 1
                return self._json(500, {"error": "temporary"})
            if hashlib.sha256(data).hexdigest() != sha:
                return self._json(400, {"error": "bad_digest"})
            self.state.assets.setdefault(job_id, {})[kind] = data
        return self._json(
            200,
            {
                "kind": kind,
                "bytes": len(data),
                "sha256": sha,
                "stored": True,
            },
        )


class FakeCloud:
    def __init__(self, state: FakeCloudState | None = None, port: int = 0) -> None:
        self.state = state or FakeCloudState()
        self.port = port
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self.server is not None
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "FakeCloud":
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.server.state = self.state  # type: ignore[attr-defined]
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.thread:
            self.thread.join(timeout=5)
            self.thread = None

    def __enter__(self) -> "FakeCloud":
        return self.start()

    def __exit__(self, *args) -> None:
        self.stop()


def make_task(
    job_id: str = "vid_0123456789abcdef",
    *,
    mode: str = "t2v",
    prompt: str = "一只猫在窗台看雨",
    ratio: str = "16:9",
    seconds: int = 5,
    parent_id: str | None = None,
    root_id: str | None = None,
    resume: dict[str, Any] | None = None,
    parent: dict[str, Any] | None = None,
    account_ref: str = "",
) -> dict[str, Any]:
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    return {
        "id": job_id,
        "mode": mode,
        "provider": "muse",
        "prompt": prompt,
        "ratio": ratio,
        "seconds": seconds,
        "prompt_sha256": prompt_hash,
        "parent_id": parent_id,
        "root_id": root_id or job_id,
        "input_url": f"/v1/_worker/video/{job_id}/inputs/0" if mode == "i2v" else None,
        "account_ref": account_ref,
        "parent": parent,
        "resume": resume,
    }
