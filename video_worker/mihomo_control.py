from __future__ import annotations

import json
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


class MihomoControl:
    def __init__(self, base_url: str, secret_file: Path) -> None:
        self.base_url = base_url.rstrip("/")
        self.secret_file = Path(secret_file)

    def _secret(self) -> str:
        return self.secret_file.read_text(encoding="utf-8").strip()

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = None
        headers = {"Authorization": f"Bearer {self._secret()}"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}

    def select_node(self, group: str, node: str) -> None:
        # 是否在订阅里由 mihomo 校验；选不存在的节点会报错。
        if not group or not node:
            raise ValueError("缺少分组或节点")
        quoted_group = urllib.parse.quote(group, safe="")
        self._request(
            "PUT",
            f"/proxies/{quoted_group}",
            {"name": node},
        )

    def list_nodes(self, group: str) -> list[str]:
        if not group:
            return []
        quoted_group = urllib.parse.quote(group, safe="")
        payload = self._request("GET", f"/proxies/{quoted_group}")
        values = payload.get("all") if isinstance(payload, dict) else None
        return [str(item) for item in values or [] if item]

    def current_node(self, group: str) -> str:
        """分组当前选中的节点名；读不到返回空串。"""
        if not group:
            return ""
        quoted_group = urllib.parse.quote(group, safe="")
        payload = self._request("GET", f"/proxies/{quoted_group}")
        now = payload.get("now") if isinstance(payload, dict) else None
        return str(now or "")

    def node_delays(self, provider: str = "PROXY") -> dict[str, int]:
        """返回节点最近一次健康检查延迟（ms）；0 表示上次探测失败或超时。"""
        quoted = urllib.parse.quote(provider, safe="")
        payload = self._request("GET", f"/providers/proxies/{quoted}")
        items = payload.get("proxies") if isinstance(payload, dict) else None
        delays: dict[str, int] = {}
        for item in items or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            history = item.get("history") or []
            if not name or not history:
                continue
            try:
                delay = int(history[-1].get("delay") or 0)
            except (AttributeError, TypeError, ValueError):
                delay = 0
            delays[name] = delay
        return delays

    def healthcheck(self) -> dict[str, Any]:
        return self._request("GET", "/version")
