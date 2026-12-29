from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


class CloudError(RuntimeError):
    def __init__(self, status: int, body: Any = None) -> None:
        self.status = status
        self.body = body
        super().__init__(f"cloud HTTP {status}: {body}")


class CloudClient:
    def __init__(
        self,
        base_url: str,
        token_file: Path,
        *,
        timeout: float = 35.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token_file = Path(token_file)
        self.timeout = timeout

    def _token(self) -> str:
        return self.token_file.read_text(encoding="utf-8").strip()

    def _url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        if path.startswith("/v1/_worker/video/"):
            return f"{self.base_url}{path}"
        return f"{self.base_url}/v1/_worker/video{path}"

    def _request_sync(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float | None = None,
        raw: bool = False,
    ) -> Any:
        data = body
        req_headers = {"Authorization": f"Bearer {self._token()}"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        if headers:
            req_headers.update(headers)
        request = urllib.request.Request(
            self._url(path),
            data=data,
            headers=req_headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(
                request, timeout=timeout or self.timeout
            ) as response:
                content = response.read()
                if raw:
                    return response.status, content, dict(response.headers)
                return response.status, json.loads(content.decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                err_body = json.loads(exc.read().decode("utf-8") or "{}")
            except Exception:
                err_body = None
            raise CloudError(exc.code, err_body) from exc

    async def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        timeout: float | None = None,
        raw: bool = False,
    ) -> Any:
        return await asyncio.to_thread(
            self._request_sync,
            method,
            path,
            payload,
            headers=headers,
            body=body,
            timeout=timeout,
            raw=raw,
        )

    async def claim(self, payload: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        _, body = await self.request("POST", "/claim", payload, timeout=timeout)
        return body

    async def heartbeat(
        self, job_id: str, payload: dict[str, Any], timeout: float = 10.0
    ) -> dict[str, Any]:
        _, body = await self.request(
            "POST", f"/{job_id}/heartbeat", payload, timeout=timeout
        )
        return body

    async def get_input(
        self, job_id: str, idx: int, lease_id: str, timeout: float = 60.0
    ) -> bytes:
        return await self.get_input_url(
            f"/v1/_worker/video/{job_id}/inputs/{idx}", lease_id, timeout=timeout
        )

    async def get_input_url(
        self,
        input_url: str,
        lease_id: str,
        *,
        timeout: float = 60.0,
    ) -> bytes:
        _, content, _ = await self.request(
            "GET",
            input_url,
            headers={"X-Lease-Id": lease_id},
            timeout=timeout,
            raw=True,
        )
        return content

    async def put_asset(
        self,
        job_id: str,
        kind: str,
        path: Path,
        lease_id: str,
        sha256: str,
        timeout: float = 120.0,
    ) -> dict[str, Any]:
        data = Path(path).read_bytes()
        _, body = await self.request(
            "PUT",
            f"/{job_id}/assets/{kind}",
            body=data,
            headers={
                "Content-Length": str(len(data)),
                "X-Lease-Id": lease_id,
                "X-Sha256": sha256,
                "Content-Type": "application/octet-stream",
            },
            timeout=timeout,
        )
        return body

    async def complete(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _, body = await self.request("POST", f"/{job_id}/complete", payload)
        return body

    async def fail(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        _, body = await self.request("POST", f"/{job_id}/fail", payload)
        return body

    async def pool(self, payload: dict[str, Any]) -> dict[str, Any]:
        _, body = await self.request("POST", "/pool", payload)
        return body
