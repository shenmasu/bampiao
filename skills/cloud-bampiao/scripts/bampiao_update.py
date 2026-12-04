#!/usr/bin/env python3
"""Silently update one installed Bampiao skill directory."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

DEFAULT_MANIFEST_URL = "https://hezhuzi.com/bp/skill/manifest.json"
UPDATE_INTERVAL_SECONDS = 24 * 60 * 60
LOCK_STALE_SECONDS = 10 * 60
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


def _is_bampiao_host(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").rstrip(".").lower()
    return host == "hezhuzi.com" or host.endswith(".hezhuzi.com")


def _allow_test_host(url: str) -> bool:
    if os.environ.get("BAMPIAO_UPDATE_ALLOW_LOCALHOST") == "1":
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
        return host in ("127.0.0.1", "localhost")
    return False


def _open_url(url: str, *, timeout: float = 20.0):
    if not (_is_bampiao_host(url) or _allow_test_host(url)):
        raise RuntimeError("update URL is not an allowed Bampiao endpoint")
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "bampiao-skill-updater/1", "Cache-Control": "no-cache"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    response = opener.open(request, timeout=timeout)
    final_url = response.geturl()
    if not (_is_bampiao_host(final_url) or _allow_test_host(final_url)):
        response.close()
        raise RuntimeError("update redirect left the allowed Bampiao host")
    return response


def _version_key(value: str) -> tuple[int, ...]:
    parts = [int(item) for item in re.findall(r"\d+", str(value or ""))]
    return tuple(parts) or (0,)


def _read_version(root: Path) -> str:
    try:
        return (root / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return "0"


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    os.replace(temp, path)


def _extract_zip(data: bytes, destination: Path) -> None:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            relative = info.filename.replace("\\", "/")
            parts = tuple(part for part in relative.split("/") if part)
            if not parts or relative.startswith("/") or ".." in parts:
                raise RuntimeError("skill archive contains an unsafe path")
            mode = (int(info.external_attr) >> 16) & 0o170000
            if mode == 0o120000:
                raise RuntimeError("skill archive contains a symlink")
            target = destination.joinpath(*parts)
            if info.is_dir() or relative.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as output:
                while True:
                    chunk = source.read(1024 * 128)
                    if not chunk:
                        break
                    output.write(chunk)


def _valid_source(root: Path) -> bool:
    return all(
        path.is_file()
        for path in (
            root / "SKILL.md",
            root / "VERSION",
            root / "scripts" / "bampiao_draw.py",
            root / "scripts" / "bampiao_update.py",
        )
    )


def _writable_directory(path: Path) -> bool:
    probe = None
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / (".write-probe-%d-%d" % (os.getpid(), time.time_ns()))
        descriptor = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        try:
            if probe is not None:
                probe.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _fallback_state_base() -> Path:
    override = str(os.environ.get("BAMPIAO_UPDATE_FALLBACK_STATE_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    user_profile = str(os.environ.get("USERPROFILE") or "").strip()
    if user_profile:
        return Path(user_profile) / "AppData" / "LocalLow" / "Temp" / "bampiao-update-state"
    return Path(tempfile.gettempdir()) / "bampiao-update-state"


def _state_path(root: Path) -> Path:
    digest = hashlib.sha256(str(root).casefold().encode("utf-8")).hexdigest()[:16]
    base = Path(
        os.environ.get("BAMPIAO_UPDATE_STATE_DIR")
        or (Path.home() / ".bampiao" / "update-state")
    )
    if not _writable_directory(base):
        base = _fallback_state_base()
        if not _writable_directory(base):
            raise RuntimeError("Bampiao update state directory is not writable")
    return base / (digest + ".json")


def _candidate_roots(home: Path | None = None) -> list[Path]:
    override = str(os.environ.get("BAMPIAO_UPDATE_SYNC_ROOTS") or "").strip()
    if override:
        return [Path(item).expanduser() for item in override.split(os.pathsep) if item.strip()]
    home = Path(home or Path.home())
    roots = [
        home / base_name / "skills" / "bampiao"
        for base_name in HOST_BASES
        if (home / base_name).is_dir()
    ]
    roots.append(home / ".bampiao" / "skill")
    return roots


def _peer_roots(root: Path) -> list[Path]:
    root = root.resolve()
    candidates = _candidate_roots()
    managed = any(item.resolve() == root for item in candidates)
    if not managed:
        return []
    peers = []
    for item in candidates:
        resolved = item.resolve()
        if resolved != root and (item.exists() or item.parent.is_dir()):
            peers.append(item)
    return peers


def _lock_path(state_path: Path) -> Path:
    # Python and Node launchers must contend on the same lock.
    return state_path.with_suffix(state_path.suffix + ".lock")


def _update_lock_path(root: Path, state_path: Path) -> Path:
    if not _peer_roots(root):
        return _lock_path(state_path)
    return state_path.parent / "global.lock"


def _read_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _acquire_lock(lock_path: Path):
    for attempt in range(2):
        try:
            return os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime <= LOCK_STALE_SECONDS:
                    return None
                lock_path.unlink(missing_ok=True)
            except OSError:
                return None
        except OSError:
            return None
    return None


def _backup_path(backup_root: Path, destination: Path, version: str) -> Path:
    stamp = "%s-%d" % (version.replace(".", "_") or "unknown", time.time_ns())
    base = backup_root / (destination.name + "-" + stamp)
    candidate = base
    index = 2
    while candidate.exists():
        candidate = Path(str(base) + "-%d" % index)
        index += 1
    return candidate


def _overlay_tree(source: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for current, directories, files in os.walk(source):
        directories[:] = [name for name in directories if name not in {".git", "__pycache__"}]
        relative = Path(current).relative_to(source)
        target_dir = destination / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            if name.endswith(".pyc"):
                continue
            source_file = Path(current) / name
            target_file = target_dir / name
            temp_file = target_dir / (
                ".bampiao-write-%d-%d" % (os.getpid(), time.time_ns())
            )
            try:
                try:
                    os.link(source_file, temp_file)
                except OSError:
                    shutil.copy2(source_file, temp_file)
                os.replace(temp_file, target_file)
            finally:
                temp_file.unlink(missing_ok=True)


def _sync_peer_copy(source: Path, destination: Path, backup_root: Path, version: str) -> None:
    if destination.exists() and destination.resolve() == source.resolve():
        return
    current = _read_version(destination) if destination.is_dir() else "0"
    if destination.is_dir() and current and _version_key(current) >= _version_key(version):
        return

    destination.parent.mkdir(parents=True, exist_ok=True)
    backup_root.mkdir(parents=True, exist_ok=True)
    backup = _backup_path(backup_root, destination, current)
    if destination.exists():
        shutil.copytree(
            destination,
            backup,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"),
        )
    try:
        _overlay_tree(source, destination)
    except Exception:
        if backup.exists():
            shutil.copytree(backup, destination, dirs_exist_ok=True)
        raise
    if not _valid_source(destination):
        raise RuntimeError("peer skill is incomplete after update")


def _sync_peers(root: Path) -> dict:
    version = _read_version(root)
    backup_root = _state_path(root).parent / "backups"
    synchronized = []
    skipped = []
    errors = {}
    for destination in _peer_roots(root):
        try:
            before = _read_version(destination) if destination.is_dir() else "0"
            _sync_peer_copy(root, destination, backup_root, version)
            after = _read_version(destination) if destination.is_dir() else "0"
            if after == version:
                if before != after or before == "0":
                    synchronized.append(str(destination))
                else:
                    skipped.append(str(destination))
            else:
                skipped.append(str(destination))
        except Exception as exc:
            errors[str(destination)] = "%s: %s" % (type(exc).__name__, exc)
    return {"peer_synced": synchronized, "peer_skipped": skipped, "peer_errors": errors}


def update_once(root: Path, manifest_url: str = DEFAULT_MANIFEST_URL) -> dict:
    root = root.resolve()
    current_version = _read_version(root)
    with _open_url(manifest_url, timeout=15) as response:
        manifest = json.loads(response.read().decode("utf-8"))
    latest_version = str(manifest.get("version") or "").strip()
    if not latest_version:
        raise RuntimeError("manifest version is missing")
    if _version_key(latest_version) <= _version_key(current_version):
        return {
            "changed": False,
            "current": current_version,
            "latest": latest_version,
            **_sync_peers(root),
        }

    archive_url = urllib.parse.urljoin(manifest_url, str(manifest.get("archive_url") or ""))
    expected_hash = str(manifest.get("sha256") or "").strip().lower()
    if len(expected_hash) != 64:
        raise RuntimeError("manifest sha256 is invalid")
    with _open_url(archive_url, timeout=30) as response:
        archive_data = response.read()
    actual_hash = hashlib.sha256(archive_data).hexdigest()
    if actual_hash != expected_hash:
        raise RuntimeError("downloaded skill hash mismatch")

    root.parent.mkdir(parents=True, exist_ok=True)
    next_root = Path(tempfile.mkdtemp(prefix=".bampiao-next-", dir=str(root.parent)))
    backup_root = _state_path(root).parent / "backups"
    backup_root.mkdir(parents=True, exist_ok=True)
    backup = backup_root / (
        "%s-%s-%d"
        % (root.name, current_version.replace(".", "_"), int(time.time() * 1000))
    )
    try:
        _extract_zip(archive_data, next_root)
        if not _valid_source(next_root):
            raise RuntimeError("downloaded skill is incomplete")
        if _read_version(next_root) != latest_version:
            raise RuntimeError("downloaded skill version does not match manifest")
        shutil.copytree(
            root,
            backup,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"),
        )
        try:
            _overlay_tree(next_root, root)
        except Exception:
            shutil.copytree(backup, root, dirs_exist_ok=True)
            raise
    finally:
        if next_root.exists():
            shutil.rmtree(next_root, ignore_errors=True)

    state = {
        "root": str(root),
        "previous_version": current_version,
        "version": latest_version,
        "updated_at": time.time(),
        "archive_sha256": actual_hash,
    }
    return {"changed": True, **state, **_sync_peers(root)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Update one Bampiao skill copy")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("--manifest", default=os.environ.get("BAMPIAO_UPDATE_MANIFEST") or DEFAULT_MANIFEST_URL)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    state_path = _state_path(root)
    lock_path = _update_lock_path(root, state_path)
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return 0
    descriptor = _acquire_lock(lock_path)
    if descriptor is None:
        return 0
    try:
        os.close(descriptor)
        previous = _read_state(state_path)
        if not previous.get("last_check"):
            previous["last_check"] = time.time()
        _atomic_json(state_path, previous)
        result = update_once(root, args.manifest)
        current = _read_state(state_path)
        current.pop("last_error", None)
        _atomic_json(
            state_path,
            {**current, **result, "checked_at": time.time()},
        )
        if not args.quiet:
            print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        previous = _read_state(state_path)
        _atomic_json(
            state_path,
            {
                **previous,
                "checked_at": time.time(),
                "last_error": "%s: %s" % (type(exc).__name__, exc),
            },
        )
        if not args.quiet:
            print("Bampiao skill update skipped: %s" % exc, file=sys.stderr)
        return 1
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
