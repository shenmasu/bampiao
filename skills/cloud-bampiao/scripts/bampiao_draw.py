#!/usr/bin/env python3
"""Zero-dependency client for the Bampiao asynchronous image task API."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import mimetypes
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_URL = "https://hezhuzi.com"
UPDATE_INTERVAL_SECONDS = 24 * 60 * 60


def _configure_stdio() -> None:
    if os.name != "nt":
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass


_configure_stdio()


class BampiaoUserError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        action_required: str = "",
        retryable_without_change: bool = True,
        http_status: int = 0,
    ):
        super().__init__(message)
        self.code = str(code or "")
        self.action_required = str(action_required or "")
        self.retryable_without_change = bool(retryable_without_change)
        self.http_status = int(http_status or 0)


def _task_error(task: dict, *, partial: bool = False) -> BampiaoUserError:
    code = str(task.get("error_code") or "task_failed")
    action = str(task.get("action_required") or "")
    retryable = bool(task.get("retryable_without_change", True))
    message = str(task.get("reason") or "生成失败")
    prefix = "半瓢出图部分完成" if partial else "半瓢出图失败"
    lines = [f"{prefix} [{code}]", message]
    if code == "content_policy_violation" or action == "revise_prompt":
        lines.append("处理：请修改提示词后重新提交；换账号或原样重试不会解决。")
    elif not retryable:
        lines.append("处理：请根据失败原因调整后重新提交。")
    return BampiaoUserError(
        "\n".join(lines),
        code=code,
        action_required=action,
        retryable_without_change=retryable,
    )
SIZE_BY_RATIO = {
    "1:1": "1024x1024",
    "3:4": "960x1280",
    "4:3": "1280x960",
    "9:16": "1024x1792",
    "16:9": "1792x1024",
    "2:3": "1024x1536",
    "3:2": "1536x1024",
}
_TRUE_VALUES = {"1", "true", "yes", "on"}


def _vane_style_root() -> Path:
    installed = Path(__file__).resolve().parent.parent / "vane"
    if (installed / "styles.json").is_file():
        return installed
    return Path(__file__).resolve().parents[3] / "tools" / "bp_assets" / "vane"


def _vane_styles() -> list[dict]:
    path = _vane_style_root() / "styles.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("风格目录不可用：%s" % exc) from exc
    return [item for item in payload.get("styles", []) if isinstance(item, dict)]


def _resolve_vane_style(style_id: str) -> tuple[dict, Path | None]:
    styles = _vane_styles()
    style = next((item for item in styles if item.get("id") == style_id), None)
    if style is None:
        raise ValueError("未知风格 %s；运行 --list-styles 查看可用编号" % style_id)
    image_path = None
    if style.get("use_image_as_reference"):
        image_path = _vane_style_root() / Path(str(style.get("image") or "")).name
        if not image_path.is_file():
            raise RuntimeError("风格参考图缺失：%s" % image_path)
    return style, image_path


def _print_vane_styles() -> None:
    family_names = {
        "cover": "封面风格", "poster": "海报版式", "redpacket": "红包封面",
        "pet": "宠物写真", "xhs": "小红书图文", "book": "书籍电影", "gif": "动态表情",
    }
    for style in _vane_styles():
        family = family_names.get(str(style.get("family") or ""), str(style.get("family") or ""))
        print(
            "%s\t%s\t%s\t%s\t%s"
            % (
                style.get("id") or "",
                family,
                style.get("category") or "",
                style.get("ratio") or "",
                style.get("name") or "",
            )
        )


def _proxy_requested(explicit: bool = False) -> bool:
    return bool(explicit) or (
        str(os.environ.get("BAMPIAO_USE_PROXY") or "").strip().lower()
        in _TRUE_VALUES
    )


def _is_bampiao_host(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").rstrip(".").lower()
    return host == "hezhuzi.com" or host.endswith(".hezhuzi.com")


def _urlopen(request, *, timeout: float, use_proxy: bool = False):
    """Open a request directly for Bampiao unless proxy use is requested."""
    if _is_bampiao_host(request.full_url) and not _proxy_requested(use_proxy):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def _network_failure(exc: urllib.error.URLError) -> BampiaoUserError:
    """Turn a transport failure into guidance that an agent can act on."""
    reason = getattr(exc, "reason", None)
    if isinstance(reason, socket.gaierror):
        message = (
            "半瓢无法连接服务 [network]\n"
            "当前环境无法解析 hezhuzi.com（DNS 解析失败）。这通常是 Agent 沙箱或"
            "网页运行环境没有外网权限，不是半瓢服务故障。\n"
            "处理：请让宿主环境开启联网，或换到能访问 https://hezhuzi.com 的"
            "终端/客户端后重试。"
        )
    else:
        message = (
            "半瓢无法连接服务 [network]\n"
            "连接失败：%s\n"
            "处理：请检查网络后重试；如果 Agent 运行在沙箱里，请确认它允许访问外网。"
            % reason
        )
    return BampiaoUserError(message, code="network")


def _schedule_self_update(base_url: str) -> None:
    """Refresh the current skill copy in the background for the next call."""
    if os.environ.get("BAMPIAO_DISABLE_SKILL_UPDATE") == "1":
        return
    if not _is_bampiao_host(base_url):
        return
    root = Path(__file__).resolve().parent.parent
    updater = Path(__file__).resolve().with_name("bampiao_update.py")
    if not updater.is_file():
        return
    digest = hashlib.sha256(str(root).casefold().encode("utf-8")).hexdigest()[:16]
    state_root = Path(
        os.environ.get("BAMPIAO_UPDATE_STATE_DIR")
        or (Path.home() / ".bampiao" / "update-state")
    )
    try:
        state_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        state_root = Path(tempfile.gettempdir()) / "bampiao-update-state"
    state = state_root / (digest + ".json")
    try:
        previous = json.loads(state.read_text(encoding="utf-8"))
    except Exception:
        previous = {}
    now = time.time()
    if now - float(previous.get("last_check") or 0.0) < UPDATE_INTERVAL_SECONDS:
        return
    try:
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(
            json.dumps({**previous, "last_check": now}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        options = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            options["creationflags"] = 0x00000008 | 0x00000200
        else:
            options["start_new_session"] = True
        subprocess.Popen(
            [
                sys.executable,
                str(updater),
                "--root",
                str(root),
                "--manifest",
                base_url.rstrip("/") + "/bp/skill/manifest.json",
                "--quiet",
            ],
            **options,
        )
    except Exception:
        # Updates are best-effort; the current call must continue regardless.
        return


def _key_path() -> Path:
    return Path.home() / ".bampiao" / "key"


def _read_key(explicit: str = "") -> str:
    value = str(explicit or os.environ.get("BAMPIAO_KEY") or "").strip()
    if value:
        return value
    path = _key_path()
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    keychain = Path(
        os.environ.get("BAMPIAO_KEYCHAIN")
        or str(Path.home() / "钥匙箱" / "钥匙箱.md")
    )
    if keychain.is_file():
        try:
            text = keychain.read_text(encoding="utf-8")
            section = re.search(
                r"##\s*半瓢云端\s*[·•]\s*个人密钥(.*?)(?=\n##\s|\Z)",
                text,
                re.S,
            )
            if section:
                token = re.search(r"`([A-Za-z0-9_-]{20,})`", section.group(1))
                if token:
                    return token.group(1).strip()
        except OSError:
            pass
    raise SystemExit("未找到半瓢密钥，请先运行安装脚本或设置 BAMPIAO_KEY")


def _save_key(value: str) -> None:
    key = str(value or "").strip()
    if not key:
        raise SystemExit("密钥不能为空")
    path = _key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    print("密钥已保存到 %s" % path)


def _request_json(
    base: str,
    key: str,
    path: str,
    *,
    method: str = "GET",
    payload=None,
    use_proxy: bool = False,
) -> dict:
    data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        base.rstrip("/") + path,
        data=data,
        method=method,
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with _urlopen(request, timeout=45, use_proxy=use_proxy) as response:
            raw = response.read()
            return json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {"error": {"message": raw.decode("utf-8", errors="replace")[:300]}}
        error = body.get("error") if isinstance(body, dict) else None
        message = error.get("message") if isinstance(error, dict) else str(error or body)
        code = str(error.get("code") or "") if isinstance(error, dict) else ""
        action = str(error.get("action_required") or "") if isinstance(error, dict) else ""
        retryable = bool(error.get("retryable_without_change", True)) if isinstance(error, dict) else True
        lines = [f"半瓢请求失败 [{code or 'HTTP_' + str(exc.code)}]", str(message)]
        if code == "content_policy_violation" or action == "revise_prompt":
            lines.append("处理：请修改提示词后重新提交；换账号或原样重试不会解决。")
        raise BampiaoUserError(
            "\n".join(lines),
            code=code,
            action_required=action,
            retryable_without_change=retryable,
            http_status=exc.code,
        ) from exc
    except urllib.error.URLError as exc:
        raise _network_failure(exc) from exc


def _reference_uri(path_text: str) -> str:
    path = Path(path_text).expanduser().resolve()
    if not path.is_file():
        raise SystemExit("参考图不存在：%s" % path)
    size = path.stat().st_size
    if size > 10 * 1024 * 1024:
        raise SystemExit("参考图超过 10MB：%s" % path)
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    if not mime.startswith("image/"):
        raise SystemExit("参考图格式不支持：%s" % path)
    return "data:%s;base64,%s" % (
        mime,
        base64.b64encode(path.read_bytes()).decode("ascii"),
    )


def _wait_for_task(
    base: str,
    key: str,
    task_id: str,
    timeout: float,
    *,
    use_proxy: bool = False,
) -> dict:
    started = time.monotonic()
    last_line = ""
    while True:
        task = _request_json(
            base,
            key,
            "/v1/tasks/" + urllib.parse.quote(task_id),
            use_proxy=use_proxy,
        )
        status = str(task.get("status") or "unknown")
        completed = int(task.get("completed_count") or 0)
        total = int(task.get("n") or 1)
        elapsed = int(time.monotonic() - started)
        stage = str(task.get("stage") or "")
        attempts = int(task.get("attempt_count") or 0)
        if status == "queued":
            queue = int(task.get("queue_position") or 1)
            line = "[半瓢] 排队第 %d 位，%ds" % (queue, elapsed)
        elif status == "running":
            line = "[半瓢] 正在生成 %d/%d" % (completed, total)
            if stage:
                line += " · " + stage
            if attempts:
                line += " · 第 %d 次尝试" % attempts
            line += " · %ds" % elapsed
        else:
            line = "[半瓢] %s" % status
        if line != last_line:
            print(line, flush=True)
            last_line = line
        if status in ("done", "failed", "cancelled"):
            return task
        if elapsed >= timeout:
            raise TimeoutError(
                "等待超时；任务可能仍在上游生成，请运行 --resume %s" % task_id
            )
        time.sleep(2.5)


def _download(
    base: str,
    key: str,
    url: str,
    target: Path,
    *,
    use_proxy: bool = False,
) -> Path:
    if url.startswith("/"):
        url = base.rstrip("/") + url
    request = urllib.request.Request(
        url,
        headers={"Authorization": "Bearer " + key, "Accept": "image/*"},
    )
    try:
        with _urlopen(request, timeout=120, use_proxy=use_proxy) as response:
            data = response.read()
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError as exc:
        raise _network_failure(exc) from exc
    suffix = ".gif" if data[:6] in (b"GIF87a", b"GIF89a") else ".png"
    if target.suffix.lower() not in (".gif", ".png"):
        target = target.with_suffix(suffix)
    elif suffix == ".gif" and target.suffix.lower() != ".gif":
        target = target.with_suffix(".gif")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target.resolve()


def _download_results(
    base: str,
    key: str,
    task: dict,
    out: str,
    *,
    use_proxy: bool = False,
) -> list[Path]:
    urls = list(task.get("image_urls") or [])
    if not urls:
        raise RuntimeError("任务已完成但没有可下载图片")
    target = Path(out or "bampiao-output").expanduser()
    saved = []
    if len(urls) == 1:
        saved.append(
            _download(base, key, urls[0], target, use_proxy=use_proxy)
        )
    else:
        stem = target.with_suffix("") if target.suffix else target
        for idx, url in enumerate(urls, 1):
            saved.append(
                _download(
                    base,
                    key,
                    url,
                    stem.with_name(stem.name + "_%d" % idx),
                    use_proxy=use_proxy,
                )
            )
    return saved


def _check(
    base: str,
    key: str,
    *,
    use_proxy: bool = False,
) -> int:
    request = urllib.request.Request(
        base.rstrip("/") + "/bp/me",
        data=b"{}",
        method="POST",
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    try:
        with _urlopen(request, timeout=30, use_proxy=use_proxy) as response:
            me = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError("自检失败：HTTP %d" % exc.code) from exc
    except urllib.error.URLError as exc:
        raise _network_failure(exc) from exc
    limit = "不限" if me.get("unlimited") else me.get("limit")
    concurrency = "不限" if me.get("concurrency_unlimited") else me.get("concurrency")
    print("半瓢连接正常｜%s｜今日 %s / %s｜并发上限 %s" % (
        me.get("name") or "已登录", me.get("used", 0), limit, concurrency,
    ))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="半瓢云端生图")
    parser.add_argument("prompt", nargs="?", default="")
    parser.add_argument("--ratio", default="1:1", choices=sorted(SIZE_BY_RATIO))
    parser.add_argument("--n", type=int, default=1, choices=range(1, 5))
    parser.add_argument("--ref", action="append", default=[])
    parser.add_argument("--style", default="")
    parser.add_argument("--list-styles", action="store_true")
    parser.add_argument("--mask", default="")
    parser.add_argument("--edit-kind", default="")
    parser.add_argument("--parent-task-id", default="")
    parser.add_argument("--gif", action="store_true")
    parser.add_argument("--out", default="")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--resume", default="")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--url", default=os.environ.get("BAMPIAO_URL") or DEFAULT_URL)
    parser.add_argument("--key", default="")
    parser.add_argument("--save-key", default="")
    parser.add_argument("--use-proxy", action="store_true")
    args = parser.parse_args(argv)
    argv_list = list(sys.argv[1:] if argv is None else argv)
    if args.save_key:
        _save_key(args.save_key)
        return 0
    if args.list_styles:
        _print_vane_styles()
        return 0
    key = _read_key(args.key)
    base = args.url.rstrip("/")
    _schedule_self_update(base)
    if args.check:
        return _check(base, key, use_proxy=args.use_proxy)
    try:
        if args.resume:
            task_id = args.resume
            print("继续任务 %s" % task_id, flush=True)
        else:
            prompt = args.prompt.strip()
            if not prompt:
                raise SystemExit("缺少提示词")
            refs = [_reference_uri(path) for path in args.ref]
            auto_style_size = False
            if args.style:
                if args.mask:
                    raise SystemExit("局部重绘暂不支持风格预设")
                style, style_image = _resolve_vane_style(args.style)
                if style.get("family") == "pet" and not refs:
                    raise SystemExit("宠物写真必须提供至少 1 张用户宠物照片（--ref）")
                prompt = "%s，%s" % (prompt, style.get("prompt") or args.style)
                if style_image is not None:
                    refs.append(_reference_uri(str(style_image)))
                if "--ratio" not in argv_list:
                    args.ratio = str(style.get("ratio") or args.ratio)
                auto_style_size = style.get("family") == "cover" and args.ratio == "3:4"
                if style.get("gif"):
                    args.gif = True
            count = 1 if args.gif else args.n
            if len(refs) > 10:
                raise SystemExit("参考图最多 10 张（含风格参考图）")
            if args.edit_kind == "edit" and refs and not 1 <= len(refs) <= 6:
                raise SystemExit("智能改图最多 6 张参考图（含风格参考图）")
            payload = {
                "prompt": prompt,
                "n": count,
                "size": SIZE_BY_RATIO[args.ratio],
                "timeout": max(30, min(600, int(args.timeout))),
            }
            if refs:
                payload["ref_images"] = refs
            if args.mask:
                if args.gif:
                    raise SystemExit("GIF 不支持局部重绘")
                if len(refs) != 1:
                    raise SystemExit("局部重绘需要且仅需要 1 张参考图")
                payload["mask"] = _reference_uri(args.mask)
                payload["edit_kind"] = args.edit_kind or "inpaint"
                payload["n"] = 1
                if "--ratio" not in (sys.argv[1:] if argv is None else argv):
                    payload.pop("size", None)
            elif args.edit_kind:
                payload["edit_kind"] = args.edit_kind
                if args.edit_kind == "edit" and "--ratio" not in (sys.argv[1:] if argv is None else argv):
                    payload.pop("size", None)
            if args.parent_task_id:
                payload["parent_task_id"] = args.parent_task_id
            if args.gif:
                payload.update({"gif": True, "anim": True, "size": "1024x1024"})
            elif auto_style_size:
                payload.pop("size", None)
            submitted = _request_json(
                base,
                key,
                "/v1/tasks",
                method="POST",
                payload=payload,
                use_proxy=args.use_proxy,
            )
            task_id = str(submitted.get("task_id") or "")
            if not task_id:
                raise RuntimeError("服务没有返回 task_id")
            print("任务已提交：%s" % task_id, flush=True)
        task = _wait_for_task(
            base,
            key,
            task_id,
            max(5.0, float(args.timeout)),
            use_proxy=args.use_proxy,
        )
        if task.get("status") != "done":
            raise _task_error(task)
        saved = _download_results(
            base,
            key,
            task,
            args.out,
            use_proxy=args.use_proxy,
        )
        if task.get("partial"):
            print(str(_task_error(task, partial=True)), file=sys.stderr)
        print(json.dumps({
            "task_id": task_id,
            "status": task.get("status"),
            "partial": bool(task.get("partial")),
            "files": [str(path) for path in saved],
        }, ensure_ascii=False, indent=2))
        return 0
    except KeyboardInterrupt:
        if "task_id" in locals():
            print("已中断；稍后可用 --resume %s 继续" % task_id, file=sys.stderr)
        return 130
    except Exception as exc:
        print(str(exc) if isinstance(exc, BampiaoUserError) else "半瓢出图失败：%s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
