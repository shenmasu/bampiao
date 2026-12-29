from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken


STATUSES = {"ready", "full", "challenge", "relogin", "paused", "disabled"}
# 重新登录后可以解开的状态：登录态问题。full（额度）、paused（管理员或出口）、disabled 不因重登而变。
RELOGIN_CLEARS = {"relogin", "challenge"}
_COUNTRY = re.compile(r"[A-Z]{2}")
_PIN = re.compile(r"PIN-(\d+)")


def node_country(node: Any) -> str:
    """节点名前缀的国家代码：TW-Fixed-01 → TW；Fast-B2-2 这类看不出地区的返回空串。"""
    match = re.match(r"([A-Za-z]{2})-", str(node or ""))
    return match.group(1).upper() if match else ""


def clean_country(value: Any) -> str:
    country = str(value or "").strip().upper()
    return country if _COUNTRY.fullmatch(country) else ""


SESSION_COOKIE = "hatch_sess"
RENEW_COOKIE = "__Host-hatch_one_tap"


def session_expiry(cookies_exp: Any) -> int:
    """会话到期取 hatch_sess 的到期时刻；会话 cookie（-1）或缺失记 0，表示不知道。"""
    try:
        value = int(float((cookies_exp or {}).get(SESSION_COOKIE) or 0))
    except (AttributeError, TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def has_renew_credential(cookies: Any) -> bool:
    """带一键续登凭据的号会话到期后还能续；没有的号到期要人重新登录。"""
    try:
        return bool((cookies or {}).get(RENEW_COOKIE))
    except AttributeError:
        return False


def derive_account_ref(vm_id: str) -> str:
    digest = hashlib.sha256(str(vm_id).encode("utf-8")).hexdigest()
    return "a_" + digest[:4]


def _normalize_cookies(raw: Any) -> tuple[dict[str, str], dict[str, int]]:
    cookies: dict[str, str] = {}
    expires: dict[str, int] = {}
    if isinstance(raw, dict):
        for name, value in raw.items():
            if isinstance(value, dict):
                if value.get("value") is not None:
                    cookies[str(name)] = str(value.get("value"))
                if value.get("expires") is not None:
                    try:
                        expires[str(name)] = int(float(value["expires"]))
                    except (TypeError, ValueError):
                        pass
            elif value is not None:
                cookies[str(name)] = str(value)
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            name = str(item["name"])
            cookies[name] = str(item.get("value") or "")
            if item.get("expires") is not None:
                try:
                    expires[name] = int(float(item["expires"]))
                except (TypeError, ValueError):
                    pass
    return cookies, expires


def _expiry_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


class Vault:
    _global_lock = threading.RLock()

    def __init__(
        self,
        path: Path,
        key_file: Path,
        *,
        inbox_stale_seconds: int = 600,
    ) -> None:
        self.path = Path(path)
        self.key_file = Path(key_file)
        self.inbox_stale_seconds = int(inbox_stale_seconds)
        self._lock = Vault._global_lock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.key_file.parent.mkdir(parents=True, exist_ok=True)

    def _fernet(self) -> Fernet:
        key = self.key_file.read_bytes().strip()
        return Fernet(key)

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "accounts": []}
        try:
            plain = self._fernet().decrypt(self.path.read_bytes())
        except InvalidToken as exc:
            raise ValueError("号库解密失败") from exc
        data = json.loads(plain.decode("utf-8"))
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("号库版本不正确")
        data.setdefault("accounts", [])
        return data

    def save(self, data: dict[str, Any]) -> None:
        payload = json.dumps(
            data, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        token = self._fernet().encrypt(payload)
        tmp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(token)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def accounts(self) -> list[dict[str, Any]]:
        return list(self.load().get("accounts", []))

    def find(self, account_ref: str) -> dict[str, Any] | None:
        for account in self.accounts():
            if account.get("account_ref") == account_ref:
                return account
        return None

    def update(self, account_ref: str, **changes: Any) -> dict[str, Any]:
        with self._lock:
            data = self.load()
            found = None
            for account in data.get("accounts", []):
                if account.get("account_ref") == account_ref:
                    account.update(changes)
                    account["updated_at"] = int(time.time())
                    found = account
                    break
            if found is None:
                raise KeyError(account_ref)
            self.save(data)
            return found

    def update_cookies_if_fresh(
        self,
        account_ref: str,
        *,
        expected_imported_at: float,
        cookies: dict[str, str],
        cookies_exp: dict[str, int],
        extra: dict[str, Any] | None = None,
    ) -> bool:
        with self._lock:
            data = self.load()
            account = next(
                (
                    item
                    for item in data.get("accounts", [])
                    if item.get("account_ref") == account_ref
                ),
                None,
            )
            if account is None:
                return False
            if not isinstance(cookies, dict):
                return False
            fresh_cookies = {
                str(name): str(value)
                for name, value in cookies.items()
                if value is not None
            }
            if not fresh_cookies.get(SESSION_COOKIE, "").strip():
                return False
            try:
                current_imported_at = float(account.get("imported_at") or 0.0)
                expected = float(expected_imported_at or 0.0)
            except (TypeError, ValueError):
                return False
            if not abs(current_imported_at - expected) < 1e-6:
                return False

            incoming_exp = cookies_exp if isinstance(cookies_exp, dict) else {}
            existing_exp = (
                account.get("cookies_exp")
                if isinstance(account.get("cookies_exp"), dict)
                else {}
            )
            merged_exp: dict[str, int] = {}
            for name in fresh_cookies:
                old_value = _expiry_int(existing_exp.get(name))
                new_value = _expiry_int(incoming_exp.get(name))
                if (
                    new_value is not None
                    and new_value > 0
                    and (old_value is None or new_value > old_value)
                ):
                    merged_exp[name] = new_value
                elif old_value is not None:
                    merged_exp[name] = old_value
                elif new_value is not None:
                    merged_exp[name] = new_value

            if isinstance(extra, dict):
                for key, value in extra.items():
                    if key in {"imported_at", "account_ref", "vm_id"}:
                        continue
                    account[key] = value
            account["cookies"] = fresh_cookies
            account["cookies_exp"] = merged_exp
            account["session_expires"] = session_expiry(merged_exp)
            account["renewable"] = has_renew_credential(fresh_cookies)
            account["updated_at"] = int(time.time())
            self.save(data)
            return True

    def mutate(self, fn: Any) -> Any:
        with self._lock:
            data = self.load()
            result = fn(data)
            self.save(data)
            return result

    def import_inbox(self, inbox_dir: Path, now: int | None = None) -> list[dict[str, Any]]:
        with self._lock:
            inbox = Path(inbox_dir)
            if not inbox.exists():
                return []
            now = int(now if now is not None else time.time())
            imported: list[dict[str, Any]] = []
            data = self.load()
            by_vm = {
                str(account.get("vm_id")): account
                for account in data.get("accounts", [])
                if account.get("vm_id")
            }
            changed = False
            for path in sorted(inbox.glob("*.json")):
                if not path.is_file():
                    continue
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(raw, dict) or raw.get("version") != 1:
                    continue
                vm_id = str(raw.get("vm_id") or "")
                egress_node = str(raw.get("egress_node") or "").strip()
                if not vm_id or not egress_node:
                    continue
                cookies, exp = _normalize_cookies(raw.get("cookies"))
                raw_exp = raw.get("cookies_exp")
                if isinstance(raw_exp, dict):
                    cookies_exp: dict[str, int] = {}
                    for name, value in raw_exp.items():
                        if value is None:
                            continue
                        try:
                            cookies_exp[str(name)] = int(float(value))
                        except (TypeError, ValueError):
                            continue
                else:
                    _, cookies_exp = _normalize_cookies(raw_exp or [])
                existing = by_vm.get(vm_id)
                # 重登同一个号不改 account_ref：云端的任务、号池、指令都按它对号。
                account_ref = str(
                    (existing or {}).get("account_ref")
                    or raw.get("account_ref")
                    or derive_account_ref(vm_id)
                )
                record = dict(existing or {})
                try:
                    raw_seed = int(raw.get("seed_7d_count") or 0)
                    raw_seed_at = int(raw.get("seed_7d_at") or 0)
                except (TypeError, ValueError):
                    raw_seed, raw_seed_at = 0, 0
                if existing is None:
                    seed, seed_at = raw_seed, raw_seed_at
                    # 新号的出口：PIN-n 直接进第 n 个槽位；指定了节点就按节点的国家，否则按登录时测到的国家。
                    pin = _PIN.fullmatch(egress_node)
                    if pin and int(pin.group(1)) >= 1:
                        record["slot"] = int(pin.group(1)) - 1
                    country = node_country(egress_node) or clean_country(raw.get("login_country"))
                    if country:
                        record["egress_country"] = country
                    record["egress_node"] = egress_node
                else:
                    # 重登同一个号：槽位和出口都不动；投递里的 0 不覆盖已知的 7 天计数。
                    if raw_seed > 0:
                        seed, seed_at = raw_seed, raw_seed_at
                    else:
                        seed = int(record.get("seed_7d_count", 0) or 0)
                        seed_at = int(record.get("seed_7d_at", 0) or 0)
                status = str(record.get("status") or "ready")
                challenge = record.get("challenge") or {"blocked": False, "reason": "", "at": 0}
                last_error = str(record.get("last_error") or "")
                if status in RELOGIN_CLEARS:
                    # 新 cookie 就是重新登录的结果：解开登录态类的停用，由 Worker 导入后马上验活。
                    status = "ready"
                    challenge = {"blocked": False, "reason": "", "at": 0}
                    last_error = ""
                record.update(
                    {
                        "vm_id": vm_id,
                        "account_ref": account_ref,
                        "label": str(raw.get("label") or record.get("label") or account_ref),
                        "email": str(raw.get("email") or record.get("email") or "").strip().lower(),
                        "status": status,
                        "seed_7d_count": seed,
                        "seed_7d_at": seed_at,
                        "challenge": challenge,
                        "cookies": cookies,
                        "cookies_exp": cookies_exp,
                        # 收件箱记录不带这两项时，按 cookie 推出来。
                        "session_expires": int(
                            raw.get("session_expires")
                            or session_expiry(cookies_exp)
                            or record.get("session_expires", 0)
                            or 0
                        ),
                        "renewable": bool(
                            raw["renewable"]
                            if "renewable" in raw
                            else has_renew_credential(cookies)
                        ),
                        "last_success": int(record.get("last_success", 0) or 0),
                        "last_error": last_error,
                        "created_at": int(record.get("created_at", now) or now),
                        "updated_at": now,
                        # Worker 据此换掉还拿着旧 cookie 的浏览器上下文，并且不拿旧 cookie 覆盖新的。
                        "imported_at": time.time(),
                        "source": str(raw.get("source") or record.get("source") or ""),
                    }
                )
                if isinstance(raw.get("relogin_source"), dict):
                    record["relogin_source"] = dict(raw["relogin_source"])
                if record["status"] not in STATUSES:
                    record["status"] = "ready"
                if existing is not None:
                    existing.clear()
                    existing.update(record)
                else:
                    data.setdefault("accounts", []).append(record)
                    by_vm[vm_id] = record
                changed = True
                imported.append(record)
                try:
                    path.unlink()
                except OSError:
                    pass
            if changed:
                self.save(data)
            return imported

    def cleanup_inbox(
        self,
        inbox_dir: Path,
        now: int | None = None,
        *,
        stale_seconds: int | None = None,
    ) -> int:
        inbox = Path(inbox_dir)
        if not inbox.exists():
            return 0
        now = int(now if now is not None else time.time())
        stale = (
            self.inbox_stale_seconds
            if stale_seconds is None
            else int(stale_seconds)
        )
        removed = 0
        for path in list(inbox.glob("*.json")) + list(inbox.glob("*.json.tmp")):
            try:
                if path.is_file() and now - int(path.stat().st_mtime) > stale:
                    path.unlink()
                    removed += 1
            except OSError:
                pass
        return removed


def create_test_key(path: Path) -> bytes:
    key = Fernet.generate_key()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(key)
    try:
        Path(path).chmod(0o600)
    except OSError:
        pass
    return key
