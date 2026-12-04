#!/usr/bin/env python3
"""Zero-dependency installer for the Bampiao cloud image skill."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

SKILL_URL = "https://hezhuzi.com/bp/skill/bampiao-skill.zip"
HOST_BASES = (
    ".workbuddy",
    ".hermes",
    ".claude",
    ".codex",
    ".cursor",
    ".openclaw",
    ".windsurf",
    ".trae",
    ".gemini/antigravity",
    ".agents",
    ".dsh",
)


class InstallError(RuntimeError):
    pass


def _is_bampiao_host(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").rstrip(".").lower()
    return host == "hezhuzi.com" or host.endswith(".hezhuzi.com")


def _download(url: str, target: Path) -> None:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "bampiao-skill-installer/1"},
    )
    if _is_bampiao_host(url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        response = opener.open(request, timeout=60)
    else:
        response = urllib.request.urlopen(request, timeout=60)
    with response:
        target.write_bytes(response.read())


def _extract_zip(archive_path: Path, target_dir: Path) -> None:
    try:
        archive = zipfile.ZipFile(archive_path)
    except zipfile.BadZipFile as exc:
        raise InstallError("下载的 Skill 压缩包无效") from exc
    with archive:
        for member in archive.infolist():
            relative = member.filename.replace("\\", "/")
            parts = tuple(part for part in relative.split("/") if part)
            if not parts or relative.startswith("/") or ".." in parts:
                raise InstallError("Skill 压缩包包含不安全路径")
            destination = target_dir.joinpath(*parts).resolve()
            try:
                destination.relative_to(target_dir.resolve())
            except ValueError as exc:
                raise InstallError("Skill 压缩包包含越界路径") from exc
            if member.is_dir() or relative.endswith("/"):
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, destination.open("wb") as output:
                shutil.copyfileobj(source, output)


def _valid_source(source: Path) -> bool:
    return (
        (source / "SKILL.md").is_file()
        and (source / "scripts").is_dir()
        and (source / "scripts" / "bampiao_draw.py").is_file()
        and (source / "scripts" / "bampiao_update.py").is_file()
        and (source / "VERSION").is_file()
    )


def _previous_path(destination: Path, stamp: str) -> Path:
    base = destination.with_name(destination.name + ".previous-" + stamp)
    candidate = base
    index = 2
    while candidate.exists():
        candidate = Path(str(base) + "-%d" % index)
        index += 1
    return candidate


def _install_copy(source: Path, destination: Path, stamp: str) -> bool:
    if source.resolve() == destination.resolve():
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if destination.exists():
        backup = _previous_path(destination, stamp)
        destination.rename(backup)
    try:
        shutil.copytree(
            source,
            destination,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"),
        )
    except Exception:
        if backup is not None and not destination.exists():
            backup.rename(destination)
        raise
    if not _valid_source(destination):
        raise InstallError("复制后的 Skill 不完整：%s" % destination)
    return True


def _current_username() -> str:
    for name in ("USERNAME", "USER"):
        value = str(os.environ.get(name) or "").strip()
        if value:
            return value
    try:
        completed = subprocess.run(
            ["whoami"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""


def _write_key(key: str) -> Path:
    key_path = Path.home() / ".bampiao" / "key"
    key_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        key_path.parent.chmod(0o700)
    except OSError:
        pass
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    descriptor = os.open(key_path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
        handle.write(key + "\n")
    try:
        key_path.chmod(0o600)
    except OSError:
        pass
    if os.name == "nt":
        username = _current_username()
        if not username:
            raise InstallError("无法确定当前 Windows 用户名")
        completed = subprocess.run(
            [
                "icacls",
                str(key_path),
                "/inheritance:r",
                "/grant:r",
                username + ":(R,W)",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if completed.returncode != 0:
            raise InstallError("无法设置密钥文件私有权限")
    return key_path


def _stored_key() -> str:
    key_path = Path.home() / ".bampiao" / "key"
    try:
        return key_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _redact(text: str, key: str) -> str:
    return str(text or "").replace(key, "***")


def _self_check(skill_dir: Path, key: str) -> None:
    env = os.environ.copy()
    env.pop("BAMPIAO_KEY", None)
    completed = subprocess.run(
        [sys.executable, str(skill_dir / "scripts" / "bampiao_draw.py"), "--check"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        env=env,
    )
    stdout = _redact(completed.stdout, key)
    stderr = _redact(completed.stderr, key)
    if completed.returncode != 0:
        detail = (stderr.strip() or stdout.strip() or "退出码 %d" % completed.returncode)
        raise InstallError("安装完成，但自检失败：%s" % detail[-500:])
    if stdout.strip():
        print(stdout.strip())


def _install(source: Path) -> list[Path]:
    if not _valid_source(source):
        raise InstallError("安装源缺少 SKILL.md 或 scripts/")
    home = Path.home()
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    installed = []
    for base_name in HOST_BASES:
        base = home / base_name
        if not base.is_dir():
            continue
        destination = base / "skills" / "bampiao"
        _install_copy(source, destination, stamp)
        installed.append(destination)
    home_skill = home / ".bampiao" / "skill"
    _install_copy(source, home_skill, stamp)
    installed.append(home_skill)
    return installed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="安装半瓢云端生图 Skill")
    parser.add_argument("key", nargs="?", help="半瓢个人密钥；也可以使用 BAMPIAO_KEY")
    args = parser.parse_args(argv)
    key = str(args.key or os.environ.get("BAMPIAO_KEY") or _stored_key()).strip()
    if not key:
        print("缺少半瓢密钥。请通过参数、BAMPIAO_KEY 或 ~/.bampiao/key 提供。", file=sys.stderr)
        return 1
    try:
        local_source = Path(__file__).resolve().parent
        if _valid_source(local_source):
            source = local_source
            installed = _install(source)
        else:
            with tempfile.TemporaryDirectory(prefix="bampiao-skill-") as temp:
                root = Path(temp)
                archive = root / "bampiao-skill.zip"
                source = root / "src"
                _download(SKILL_URL, archive)
                _extract_zip(archive, source)
                installed = _install(source)
        key_path = _write_key(key)
        _self_check(Path.home() / ".bampiao" / "skill", key)
    except (InstallError, OSError, subprocess.SubprocessError, urllib.error.URLError) as exc:
        print("半瓢 Skill 安装失败：%s" % _redact(str(exc), key), file=sys.stderr)
        return 1
    print("密钥已保存到 %s" % key_path)
    print(
        "安装完成 %d 处。已同步现有宿主；以后从任一宿主更新时会同步其它副本。"
        "当前已打开的 Agent 请执行“Restart agent session”或新开会话，不用重复安装。"
        % len(installed)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
