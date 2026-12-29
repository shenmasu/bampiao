from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .vault import node_country


ALLOWED_COUNTRIES = ("TW", "JP", "US", "SG")
AUTH_STATES = ("valid", "verifying", "recovering", "need_human", "disabled")
QUOTA_STATES = ("ready", "cooling_hourly", "full_weekly")
EGRESS_STATES = ("healthy", "degraded", "no_egress")
EGRESS_MODES = ("pool", "static_residential")
LANE_STATES = ("free", "switching", "active")
POOL_MODES = ("normal", "frozen_drift")

_EPOCH_24H = 86400.0
_FENCING_KEY = "fencing_token"
_IMPORTED_AT_PREFIX = "account_imported_at:"

SCHEMA = """
CREATE TABLE IF NOT EXISTS account_governance (
  account_ref TEXT PRIMARY KEY,
  auth_state TEXT NOT NULL DEFAULT 'valid'
    CHECK(auth_state IN ('valid','verifying','recovering','need_human','disabled')),
  quota_state TEXT NOT NULL DEFAULT 'ready'
    CHECK(quota_state IN ('ready','cooling_hourly','full_weekly')),
  egress_state TEXT NOT NULL DEFAULT 'healthy'
    CHECK(egress_state IN ('healthy','degraded','no_egress')),
  preferred_node TEXT NOT NULL DEFAULT '',
  preferred_country TEXT NOT NULL DEFAULT '',
  egress_mode TEXT NOT NULL DEFAULT 'pool'
    CHECK(egress_mode IN ('pool','static_residential')),
  static_proxy_url TEXT NOT NULL DEFAULT '',
  health_score REAL NOT NULL DEFAULT 80.0,
  auth_fail_streak INTEGER NOT NULL DEFAULT 0,
  verify_attempts INTEGER NOT NULL DEFAULT 0,
  relogin_attempts_24h INTEGER NOT NULL DEFAULT 0,
  last_relogin_attempt_at REAL NOT NULL DEFAULT 0,
  cooldown_until REAL NOT NULL DEFAULT 0,
  full_until REAL NOT NULL DEFAULT 0,
  reset_at REAL NOT NULL DEFAULT 0,
  session_expires REAL NOT NULL DEFAULT 0,
  last_active_at REAL NOT NULL DEFAULT 0,
  last_keepalive_at REAL NOT NULL DEFAULT 0,
  last_error_class TEXT NOT NULL DEFAULT '',
  last_error_msg TEXT NOT NULL DEFAULT '',
  updated_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS account_leases (
  lease_id TEXT PRIMARY KEY,
  account_ref TEXT NOT NULL,
  consumer TEXT NOT NULL,
  lane_id INTEGER NOT NULL DEFAULT -1,
  node_name TEXT NOT NULL DEFAULT '',
  fencing_token INTEGER NOT NULL,
  acquired_at REAL NOT NULL,
  heartbeat_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  released_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_leases_active
  ON account_leases(account_ref, released_at, expires_at);
CREATE INDEX IF NOT EXISTS idx_leases_lane
  ON account_leases(lane_id, released_at, expires_at);
CREATE TABLE IF NOT EXISTS lane_allocations (
  lane_id INTEGER PRIMARY KEY,
  node_name TEXT NOT NULL DEFAULT '',
  country TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'free'
    CHECK(state IN ('free','switching','active')),
  ref_count INTEGER NOT NULL DEFAULT 0,
  reservation_token TEXT NOT NULL DEFAULT '',
  switching_expires_at REAL NOT NULL DEFAULT 0,
  pinned_at REAL NOT NULL DEFAULT 0,
  last_used_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS egress_health (
  target_domain TEXT NOT NULL,
  node_name TEXT NOT NULL,
  provider TEXT NOT NULL DEFAULT '',
  country TEXT NOT NULL DEFAULT '',
  score REAL NOT NULL DEFAULT 80.0,
  ok_count INTEGER NOT NULL DEFAULT 0,
  fail_streak INTEGER NOT NULL DEFAULT 0,
  cooldown_until REAL NOT NULL DEFAULT 0,
  last_latency_ms INTEGER NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  last_checked_at REAL NOT NULL DEFAULT 0,
  PRIMARY KEY (target_domain, node_name)
);
CREATE TABLE IF NOT EXISTS pool_guard_state (
  pool_key TEXT PRIMARY KEY,
  mode TEXT NOT NULL DEFAULT 'normal'
    CHECK(mode IN ('normal','frozen_drift')),
  freeze_epoch INTEGER NOT NULL DEFAULT 0,
  frozen_at REAL NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '',
  evidence_path TEXT NOT NULL DEFAULT '',
  last_drift_at REAL NOT NULL DEFAULT 0,
  canary_ok_nodes_json TEXT NOT NULL DEFAULT '[]',
  consecutive_canary_ok INTEGER NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS drift_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  account_ref TEXT NOT NULL DEFAULT '',
  node_name TEXT NOT NULL DEFAULT '',
  error_sig TEXT NOT NULL DEFAULT '',
  http_status INTEGER NOT NULL DEFAULT 0,
  detail_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_drift_events_sig_ts
  ON drift_events(error_sig, ts);
CREATE TABLE IF NOT EXISTS cookie_refresh_hints (
  account_ref TEXT PRIMARY KEY,
  reason TEXT NOT NULL DEFAULT '',
  observed_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta_counters (
  key TEXT PRIMARY KEY,
  value INTEGER NOT NULL DEFAULT 0
);
"""


@dataclass
class LeaseBinding:
    lease_id: str
    account_ref: str
    consumer: str
    lane_id: int
    proxy_url: str
    node_name: str
    country: str
    fencing_token: int
    expires_at: float


@dataclass
class LaneReservation:
    lane_id: int
    node_name: str
    reservation_token: str
    proxy_url: str
    reusing: bool


class NoLaneAvailable(RuntimeError):
    pass


def _as_now(now: float | None) -> float:
    return time.time() if now is None else float(now)


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_preferred_country(value: Any) -> str:
    country = str(value or "").strip().upper()
    return country if country in ALLOWED_COUNTRIES else ""


def _clean_country(value: Any) -> str:
    country = str(value or "").strip().upper()
    return country if len(country) == 2 and country.isalpha() else ""


_EGRESS_URL_RE = re.compile(r"(?i)\b(?:https?|wss?)://\S+")
_EGRESS_QUERY_RE = re.compile(r"\?[^\s]*")
_EGRESS_HEADER_RE = re.compile(
    r"(?i)\b(set-cookie|cookie|authorization)(\s*[:=]\s*)[^\r\n]+"
)
_EGRESS_BEARER_RE = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_EGRESS_KV_RE = re.compile(
    r"(?i)([a-z0-9_-]*(?:hatch_sess|token|secret))(\s*=\s*)[^\s&,;]+"
)


def _sanitize_egress_error(error: Any) -> str:
    text = str(error or "")
    text = _EGRESS_URL_RE.sub("[url]", text)
    text = _EGRESS_QUERY_RE.sub("", text)
    text = _EGRESS_HEADER_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[redacted]", text
    )
    text = _EGRESS_BEARER_RE.sub("Bearer [redacted]", text)
    text = _EGRESS_KV_RE.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[redacted]", text
    )
    return text[:300]


def _map_vault_status(status: str) -> tuple[str, str]:
    value = str(status or "ready").strip().lower()
    if value == "full":
        return "valid", "full_weekly"
    if value in ("relogin", "challenge"):
        return "need_human", "ready"
    if value in ("paused", "disabled"):
        return "disabled", "ready"
    return "valid", "ready"


class GovernanceStore:
    def __init__(
        self,
        db_path: Path,
        pin_base_port: int = 17881,
        pin_count: int = 12,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.pin_base_port = int(pin_base_port)
        self.pin_count = int(pin_count)
        if self.pin_count <= 0:
            raise ValueError("pin_count 必须大于 0")
        self._lock = threading.RLock()
        self.accounts_revision: int = 0
        self._last_synced_digest: str = ""
        self._conn: sqlite3.Connection | None = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        with self._tx() as conn:
            for lane_id in range(self.pin_count):
                conn.execute(
                    "INSERT OR IGNORE INTO lane_allocations(lane_id) VALUES (?)",
                    (lane_id,),
                )
            conn.execute(
                "INSERT OR IGNORE INTO pool_guard_state(pool_key) VALUES ('muse')"
            )

    # ------------------------------------------------------------------ 基础连接/事务
    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("GovernanceStore 已关闭")
        return self._conn

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._require_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                conn.execute("COMMIT")

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._require_conn()

    def close(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
            if conn is not None:
                conn.close()

    def proxy_url_for_lane(self, lane_id: int) -> str:
        index = int(lane_id)
        if index < 0 or index >= self.pin_count:
            raise ValueError(f"lane_id 越界: {lane_id}")
        return f"http://127.0.0.1:{self.pin_base_port + index}"

    # ------------------------------------------------------------------ 内部事务助手
    @staticmethod
    def _meta_get(conn: sqlite3.Connection, key: str) -> float:
        row = conn.execute(
            "SELECT value FROM meta_counters WHERE key = ?", (key,)
        ).fetchone()
        return _as_float(row["value"]) if row else 0.0

    @staticmethod
    def _meta_set(conn: sqlite3.Connection, key: str, value: float | int) -> None:
        conn.execute(
            """
            INSERT INTO meta_counters(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )

    @staticmethod
    def _next_fencing_token_tx(conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT value FROM meta_counters WHERE key = ?", (_FENCING_KEY,)
        ).fetchone()
        token = _as_int(row["value"]) + 1 if row else 1
        conn.execute(
            """
            INSERT INTO meta_counters(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (_FENCING_KEY, token),
        )
        return token

    @staticmethod
    def _active_lease_count_tx(
        conn: sqlite3.Connection, account_ref: str, now: float
    ) -> int:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n FROM account_leases
            WHERE account_ref = ? AND released_at = 0 AND expires_at > ?
            """,
            (account_ref, now),
        ).fetchone()
        return _as_int(row["n"])

    @staticmethod
    def _lease_available_tx(
        conn: sqlite3.Connection,
        account_ref: str,
        consumer: str,
        allow_same_consumer_concurrency: int,
        now: float,
    ) -> bool:
        rows = conn.execute(
            """
            SELECT consumer FROM account_leases
            WHERE account_ref = ? AND released_at = 0 AND expires_at > ?
            """,
            (account_ref, now),
        ).fetchall()
        same = sum(1 for row in rows if str(row["consumer"]) == consumer)
        other = len(rows) - same
        return other == 0 and same < max(0, int(allow_same_consumer_concurrency))

    @staticmethod
    def _recompute_lane_tx(
        conn: sqlite3.Connection, lane_id: int, now: float
    ) -> None:
        row = conn.execute(
            "SELECT state FROM lane_allocations WHERE lane_id = ?", (lane_id,)
        ).fetchone()
        if row is None:
            return
        active = conn.execute(
            """
            SELECT COUNT(*) AS n FROM account_leases
            WHERE lane_id = ? AND released_at = 0 AND expires_at > ?
            """,
            (lane_id, now),
        ).fetchone()
        count = _as_int(active["n"])
        if count == 0 and str(row["state"]) == "active":
            conn.execute(
                """
                UPDATE lane_allocations
                SET ref_count = 0, state = 'free', last_used_at = ?
                WHERE lane_id = ?
                """,
                (now, lane_id),
            )
        else:
            conn.execute(
                "UPDATE lane_allocations SET ref_count = ? WHERE lane_id = ?",
                (count, lane_id),
            )

    def _reclaim_expired_tx(self, conn: sqlite3.Connection, now: float) -> int:
        expired = conn.execute(
            """
            SELECT lease_id, lane_id FROM account_leases
            WHERE released_at = 0 AND expires_at <= ?
            """,
            (now,),
        ).fetchall()
        if expired:
            conn.execute(
                """
                UPDATE account_leases SET released_at = ?
                WHERE released_at = 0 AND expires_at <= ?
                """,
                (now, now),
            )
            lane_ids = sorted(
                {_as_int(row["lane_id"]) for row in expired if _as_int(row["lane_id"]) >= 0}
            )
            for lane_id in lane_ids:
                self._recompute_lane_tx(conn, lane_id, now)
        conn.execute(
            """
            UPDATE lane_allocations
            SET state = 'free', node_name = '', country = '',
                reservation_token = '', switching_expires_at = 0,
                last_used_at = ?
            WHERE state = 'switching' AND switching_expires_at <= ?
            """,
            (now, now),
        )
        return len(expired)

    def _issue_lease_tx(
        self,
        conn: sqlite3.Connection,
        account: dict[str, Any],
        consumer: str,
        ttl_seconds: float,
        now: float,
        tier: str,
    ) -> tuple[dict[str, Any], str, int, str]:
        fencing_token = self._next_fencing_token_tx(conn)
        lease_id = f"lease-{uuid.uuid4().hex}"
        expires_at = now + float(ttl_seconds)
        conn.execute(
            """
            INSERT INTO account_leases(
              lease_id, account_ref, consumer, lane_id, node_name,
              fencing_token, acquired_at, heartbeat_at, expires_at, released_at
            ) VALUES (?, ?, ?, -1, '', ?, ?, ?, ?, 0)
            """,
            (
                lease_id,
                account["account_ref"],
                consumer,
                fencing_token,
                now,
                now,
                expires_at,
            ),
        )
        return account, lease_id, fencing_token, tier

    @staticmethod
    def _get_pool_state_tx(
        conn: sqlite3.Connection, pool_key: str
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM pool_guard_state WHERE pool_key = ?", (pool_key,)
        ).fetchone()
        return dict(row) if row else None

    def _get_or_create_pool_state_tx(
        self, conn: sqlite3.Connection, pool_key: str, now: float
    ) -> dict[str, Any]:
        conn.execute(
            """
            INSERT OR IGNORE INTO pool_guard_state(pool_key, updated_at)
            VALUES (?, ?)
            """,
            (pool_key, now),
        )
        state = self._get_pool_state_tx(conn, pool_key)
        assert state is not None
        return state

    # ------------------------------------------------------------------ 账号同步与查询
    def sync_accounts(
        self, accounts: list[dict[str, Any]], now: float | None = None
    ) -> int:
        ts = _as_now(now)
        summary_parts: list[str] = []
        with self._tx() as conn:
            for raw in accounts or []:
                if not isinstance(raw, dict):
                    continue
                account_ref = str(raw.get("account_ref") or "").strip()
                if not account_ref:
                    continue
                status = str(raw.get("status") or "ready").strip().lower()
                mapped_auth, mapped_quota = _map_vault_status(status)
                imported_at = _as_float(raw.get("imported_at"))
                meta_key = _IMPORTED_AT_PREFIX + account_ref
                prev_imported = self._meta_get(conn, meta_key)
                imported_updated = imported_at > 0 and imported_at > prev_imported

                raw_has_node = "preferred_node" in raw or "egress_node" in raw
                raw_node_val = str(
                    raw.get("preferred_node", raw.get("egress_node")) or ""
                ).strip()
                is_unpinned_placeholder = (
                    raw_node_val.lower() == "auto"
                    or raw_node_val.upper().startswith("PIN-")
                )
                has_node = raw_has_node and not is_unpinned_placeholder
                node_value = "" if is_unpinned_placeholder else raw_node_val
                has_country = (
                    "preferred_country" in raw
                    or "egress_country" in raw
                    or "login_country" in raw
                )
                country_value = _clean_preferred_country(
                    raw.get("preferred_country")
                    or raw.get("egress_country")
                    or raw.get("login_country")
                    or node_country(node_value)
                )
                has_mode = "egress_mode" in raw
                mode_value = (
                    str(raw.get("egress_mode") or "pool").strip().lower()
                    if has_mode
                    else "pool"
                )
                if mode_value not in EGRESS_MODES:
                    mode_value = "pool"
                has_static = "static_proxy_url" in raw
                static_value = str(raw.get("static_proxy_url") or "")
                session_expires = _as_float(raw.get("session_expires"))
                reset_at = _as_float(raw.get("reset_at"))
                full_until = _as_float(raw.get("full_until"))

                existing = conn.execute(
                    "SELECT * FROM account_governance WHERE account_ref = ?",
                    (account_ref,),
                ).fetchone()
                guard = self._get_or_create_pool_state_tx(conn, "muse", ts)
                drift_frozen = str(guard.get("mode") or "normal") == "frozen_drift"

                if existing is None:
                    auth_state, quota_state = mapped_auth, mapped_quota
                    conn.execute(
                        """
                        INSERT INTO account_governance(
                          account_ref, auth_state, quota_state, egress_state,
                          preferred_node, preferred_country, egress_mode,
                          static_proxy_url, health_score, session_expires,
                          reset_at, full_until, updated_at
                        ) VALUES (?, ?, ?, 'healthy', ?, ?, ?, ?, 80.0, ?, ?, ?, ?)
                        """,
                        (
                            account_ref,
                            auth_state,
                            quota_state,
                            node_value,
                            country_value,
                            mode_value,
                            static_value,
                            session_expires,
                            reset_at,
                            full_until,
                            ts,
                        ),
                    )
                else:
                    row = dict(existing)
                    auth_state = str(row["auth_state"])
                    quota_state = str(row["quota_state"])
                    fail_streak = _as_int(row["auth_fail_streak"])
                    verify_attempts = _as_int(row["verify_attempts"])
                    relogin_attempts = _as_int(row["relogin_attempts_24h"])
                    cooldown_until = _as_float(row["cooldown_until"])
                    current_full_until = _as_float(row["full_until"])
                    current_reset_at = _as_float(row["reset_at"])
                    current_session = _as_float(row["session_expires"])

                    if imported_updated:
                        auth_state = "valid"
                        fail_streak = 0
                        verify_attempts = 0
                        relogin_attempts = 0

                    if status == "ready":
                        if auth_state == "disabled":
                            auth_state = "valid"
                        if quota_state == "cooling_hourly" and 0 < cooldown_until <= ts:
                            quota_state = "ready"
                            cooldown_until = 0.0
                        if quota_state == "full_weekly" and 0 < current_full_until <= ts:
                            quota_state = "ready"
                            current_full_until = 0.0
                    elif status == "full":
                        if auth_state in ("valid", "disabled"):
                            auth_state = "valid"
                        quota_state = "full_weekly"
                        if full_until > 0:
                            current_full_until = full_until
                    elif status in ("relogin", "challenge"):
                        if not (drift_frozen and auth_state == "valid"):
                            auth_state = "need_human"
                    elif status in ("paused", "disabled"):
                        auth_state = "disabled"

                    conn.execute(
                        """
                        UPDATE account_governance SET
                          auth_state = ?, quota_state = ?,
                          preferred_node = ?, preferred_country = ?,
                          egress_mode = ?, static_proxy_url = ?,
                          auth_fail_streak = ?, verify_attempts = ?,
                          relogin_attempts_24h = ?, cooldown_until = ?,
                          full_until = ?, reset_at = ?, session_expires = ?,
                          updated_at = ?
                        WHERE account_ref = ?
                        """,
                        (
                            auth_state,
                            quota_state,
                            node_value if has_node else str(row["preferred_node"]),
                            country_value if has_country else str(row["preferred_country"]),
                            mode_value if has_mode else str(row["egress_mode"]),
                            static_value if has_static else str(row["static_proxy_url"]),
                            fail_streak,
                            verify_attempts,
                            relogin_attempts,
                            cooldown_until,
                            current_full_until,
                            reset_at if reset_at > 0 else current_reset_at,
                            session_expires if session_expires > 0 else current_session,
                            ts,
                            account_ref,
                        ),
                    )
                if imported_at > 0:
                    self._meta_set(conn, meta_key, imported_at)
                summary_parts.append(
                    "%s:%s:%s:%s" % (account_ref, auth_state, quota_state, status)
                )
            digest = "|".join(sorted(summary_parts))
            if digest != self._last_synced_digest:
                self._last_synced_digest = digest
                self.accounts_revision += 1
                self._meta_set(conn, "accounts_revision", self.accounts_revision)
            return self.accounts_revision

    def get_account(self, account_ref: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM account_governance WHERE account_ref = ?",
                (str(account_ref),),
            ).fetchone()
            return dict(row) if row else None

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM account_governance ORDER BY account_ref"
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------ 租约
    def reclaim_expired(self, now: float | None = None) -> int:
        ts = _as_now(now)
        with self._tx() as conn:
            return self._reclaim_expired_tx(conn, ts)

    def acquire_account_lease(
        self,
        *,
        consumer: str,
        preferred_ref: str = "",
        forced_ref: str = "",
        full_only: bool = False,
        reserve_ready: int = 4,
        exclude_refs: set[str] | None = None,
        ttl_seconds: float = 120.0,
        allow_resume_full: bool = False,
        allow_same_consumer_concurrency: int = 1,
        now: float | None = None,
    ) -> tuple[dict[str, Any], str, int, str] | None:
        ts = _as_now(now)
        excluded = set(exclude_refs or ())
        consumer = str(consumer or "").strip()
        if not consumer:
            raise ValueError("consumer 不能为空")
        reserve_floor = max(0, int(reserve_ready))
        allow_same = max(0, int(allow_same_consumer_concurrency))

        with self._tx() as conn:
            self._reclaim_expired_tx(conn, ts)
            conn.execute(
                """
                UPDATE account_governance
                SET quota_state = 'ready', cooldown_until = 0, updated_at = ?
                WHERE quota_state = 'cooling_hourly'
                  AND cooldown_until > 0 AND cooldown_until <= ?
                """,
                (ts, ts),
            )
            conn.execute(
                """
                UPDATE account_governance
                SET quota_state = 'ready', full_until = 0, updated_at = ?
                WHERE quota_state = 'full_weekly'
                  AND full_until > 0 AND full_until <= ?
                """,
                (ts, ts),
            )

            def free_ready_count() -> int:
                rows = conn.execute(
                    """
                    SELECT account_ref FROM account_governance
                    WHERE auth_state = 'valid' AND quota_state = 'ready'
                    """
                ).fetchall()
                return sum(
                    1
                    for row in rows
                    if self._active_lease_count_tx(conn, str(row["account_ref"]), ts) == 0
                )

            forced = str(forced_ref or "").strip()
            if forced:
                row = conn.execute(
                    "SELECT * FROM account_governance WHERE account_ref = ?",
                    (forced,),
                ).fetchone()
                if row is None or forced in excluded:
                    return None
                account = dict(row)
                if account["auth_state"] != "valid":
                    return None
                quota = str(account["quota_state"])
                if quota not in ("ready", "full_weekly"):
                    return None
                if full_only and quota != "full_weekly":
                    return None
                if (
                    quota == "full_weekly"
                    and not allow_resume_full
                    and not full_only
                    and not consumer.startswith("chat_bridge")
                ):
                    return None
                if not self._lease_available_tx(conn, forced, consumer, allow_same, ts):
                    return None
                if (
                    consumer.startswith("chat_bridge")
                    and quota == "ready"
                    and not full_only
                    and free_ready_count() <= reserve_floor
                ):
                    return None
                tier = "full" if quota == "full_weekly" else "ready"
                return self._issue_lease_tx(
                    conn, account, consumer, ttl_seconds, ts, tier
                )

            if consumer.startswith("chat_bridge"):
                full_rows = conn.execute(
                    """
                    SELECT * FROM account_governance
                    WHERE auth_state = 'valid' AND quota_state = 'full_weekly'
                    """
                ).fetchall()
                full_candidates = [
                    dict(row)
                    for row in full_rows
                    if str(row["account_ref"]) not in excluded
                    and self._active_lease_count_tx(conn, str(row["account_ref"]), ts) == 0
                ]
                if full_candidates:
                    full_candidates.sort(
                        key=lambda acc: (
                            _as_float(acc.get("last_active_at")),
                            -_as_float(acc.get("health_score"), 80.0),
                            str(acc["account_ref"]),
                        )
                    )
                    return self._issue_lease_tx(
                        conn, full_candidates[0], consumer, ttl_seconds, ts, "full"
                    )
                if full_only:
                    return None
                if free_ready_count() <= reserve_floor:
                    return None
                ready_rows = conn.execute(
                    """
                    SELECT * FROM account_governance
                    WHERE auth_state = 'valid' AND quota_state = 'ready'
                    """
                ).fetchall()
                ready_candidates = [
                    dict(row)
                    for row in ready_rows
                    if str(row["account_ref"]) not in excluded
                    and self._active_lease_count_tx(conn, str(row["account_ref"]), ts) == 0
                ]
                if not ready_candidates:
                    return None
                ready_candidates.sort(
                    key=lambda acc: (
                        -_as_float(acc.get("health_score"), 80.0),
                        _as_float(acc.get("last_active_at")),
                        str(acc["account_ref"]),
                    )
                )
                return self._issue_lease_tx(
                    conn, ready_candidates[0], consumer, ttl_seconds, ts, "ready"
                )

            quota_filter = "full_weekly" if full_only else "ready"
            rows = conn.execute(
                """
                SELECT * FROM account_governance
                WHERE auth_state = 'valid' AND quota_state = ?
                """,
                (quota_filter,),
            ).fetchall()
            candidates = [
                dict(row)
                for row in rows
                if str(row["account_ref"]) not in excluded
                and self._lease_available_tx(
                    conn, str(row["account_ref"]), consumer, allow_same, ts
                )
            ]
            if not candidates:
                return None
            preferred = str(preferred_ref or "").strip()

            def main_key(acc: dict[str, Any]) -> tuple[Any, ...]:
                reset_at = _as_float(acc.get("reset_at"))
                has_future_reset = reset_at > ts
                return (
                    0 if preferred and str(acc["account_ref"]) == preferred else 1,
                    0 if has_future_reset else 1,
                    reset_at if has_future_reset else float("inf"),
                    -_as_float(acc.get("health_score"), 80.0),
                    _as_float(acc.get("last_active_at")),
                    str(acc["account_ref"]),
                )

            candidates.sort(key=main_key)
            chosen = candidates[0]
            tier = "full" if chosen["quota_state"] == "full_weekly" else "ready"
            return self._issue_lease_tx(
                conn, chosen, consumer, ttl_seconds, ts, tier
            )

    def get_lease(self, lease_id: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM account_leases WHERE lease_id = ?", (str(lease_id),)
            ).fetchone()
            return dict(row) if row else None

    def bind_lease_lane(
        self,
        lease_id: str,
        fencing_token: int,
        lane_id: int,
        node_name: str,
        country: str = "",
    ) -> bool:
        ts = _as_now(None)
        with self._tx() as conn:
            row = conn.execute(
                """
                SELECT lease_id FROM account_leases
                WHERE lease_id = ? AND fencing_token = ?
                  AND released_at = 0 AND expires_at > ?
                """,
                (str(lease_id), int(fencing_token), ts),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                """
                UPDATE account_leases SET lane_id = ?, node_name = ?
                WHERE lease_id = ? AND fencing_token = ?
                """,
                (int(lane_id), str(node_name or ""), str(lease_id), int(fencing_token)),
            )
            if int(lane_id) >= 0 and str(country or "").strip():
                conn.execute(
                    "UPDATE lane_allocations SET country = ? WHERE lane_id = ?",
                    (_clean_country(country), int(lane_id)),
                )
            if int(lane_id) >= 0 and str(node_name or "").strip():
                conn.execute(
                    "UPDATE lane_allocations SET node_name = ? WHERE lane_id = ?",
                    (str(node_name), int(lane_id)),
                )
            return True

    def renew_lease(
        self,
        lease_id: str,
        fencing_token: int,
        ttl_seconds: float,
        now: float | None = None,
    ) -> bool:
        ts = _as_now(now)
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE account_leases
                SET heartbeat_at = ?, expires_at = ?
                WHERE lease_id = ? AND fencing_token = ?
                  AND released_at = 0 AND expires_at > ?
                """,
                (
                    ts,
                    ts + float(ttl_seconds),
                    str(lease_id),
                    int(fencing_token),
                    ts,
                ),
            )
            return cur.rowcount > 0

    def release_lease(
        self,
        lease_id: str,
        fencing_token: int,
        now: float | None = None,
    ) -> bool:
        ts = _as_now(now)
        with self._tx() as conn:
            row = conn.execute(
                """
                SELECT * FROM account_leases
                WHERE lease_id = ? AND fencing_token = ?
                  AND released_at = 0 AND expires_at > ?
                """,
                (str(lease_id), int(fencing_token), ts),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "UPDATE account_leases SET released_at = ? WHERE lease_id = ?",
                (ts, str(lease_id)),
            )
            lane_id = _as_int(row["lane_id"], -1)
            if lane_id >= 0:
                lane = conn.execute(
                    "SELECT lane_id FROM lane_allocations WHERE lane_id = ?",
                    (lane_id,),
                ).fetchone()
                if lane is not None:
                    active = conn.execute(
                        """
                        SELECT COUNT(*) AS n FROM account_leases
                        WHERE lane_id = ? AND released_at = 0 AND expires_at > ?
                        """,
                        (lane_id, ts),
                    ).fetchone()
                    active_count = _as_int(active["n"])
                    if active_count <= 0:
                        conn.execute(
                            """
                            UPDATE lane_allocations
                            SET ref_count = 0,
                                state = CASE WHEN state = 'active' THEN 'free' ELSE state END,
                                last_used_at = ?
                            WHERE lane_id = ?
                            """,
                            (ts, lane_id),
                        )
                    else:
                        conn.execute(
                            """
                            UPDATE lane_allocations
                            SET ref_count = ?, last_used_at = ?
                            WHERE lane_id = ?
                            """,
                            (active_count, ts, lane_id),
                        )
            return True

    # ------------------------------------------------------------------ 动态槽位
    def reserve_lane(
        self,
        wanted_node: str,
        country: str = "",
        *,
        switching_ttl: float = 30.0,
        now: float | None = None,
    ) -> LaneReservation:
        ts = _as_now(now)
        wanted = str(wanted_node or "").strip()
        with self._tx() as conn:
            self._reclaim_expired_tx(conn, ts)
            if wanted:
                row = conn.execute(
                    """
                    SELECT * FROM lane_allocations
                    WHERE node_name = ? AND state IN ('active','free')
                    ORDER BY CASE state WHEN 'active' THEN 0 ELSE 1 END, lane_id ASC
                    LIMIT 1
                    """,
                    (wanted,),
                ).fetchone()
                if row is not None:
                    lane_id = _as_int(row["lane_id"])
                    conn.execute(
                        """
                        UPDATE lane_allocations
                        SET ref_count = ref_count + 1, state = 'active', last_used_at = ?
                        WHERE lane_id = ?
                        """,
                        (ts, lane_id),
                    )
                    return LaneReservation(
                        lane_id=lane_id,
                        node_name=wanted,
                        reservation_token="",
                        proxy_url=self.proxy_url_for_lane(lane_id),
                        reusing=True,
                    )
            free = conn.execute(
                """
                SELECT * FROM lane_allocations
                WHERE state = 'free' AND ref_count = 0
                ORDER BY last_used_at ASC, lane_id ASC
                LIMIT 1
                """
            ).fetchone()
            if free is None:
                raise NoLaneAvailable(
                    f"无空闲出口槽位（wanted_node={wanted or '-'}）"
                )
            lane_id = _as_int(free["lane_id"])
            token = uuid.uuid4().hex
            conn.execute(
                """
                UPDATE lane_allocations
                SET state = 'switching', reservation_token = ?,
                    switching_expires_at = ?
                WHERE lane_id = ? AND state = 'free' AND ref_count = 0
                """,
                (token, ts + float(switching_ttl), lane_id),
            )
            return LaneReservation(
                lane_id=lane_id,
                node_name=wanted,
                reservation_token=token,
                proxy_url=self.proxy_url_for_lane(lane_id),
                reusing=False,
            )

    def commit_lane_switch(
        self,
        lane_id: int,
        reservation_token: str,
        node_name: str,
        country: str,
        now: float | None = None,
    ) -> bool:
        ts = _as_now(now)
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE lane_allocations
                SET state = 'active', ref_count = 1, node_name = ?, country = ?,
                    pinned_at = ?, last_used_at = ?,
                    reservation_token = '', switching_expires_at = 0
                WHERE lane_id = ? AND state = 'switching'
                  AND reservation_token = ? AND switching_expires_at > ?
                """,
                (
                    str(node_name or ""),
                    _clean_country(country),
                    ts,
                    ts,
                    int(lane_id),
                    str(reservation_token or ""),
                    ts,
                ),
            )
            return cur.rowcount > 0

    def rollback_lane_switch(
        self,
        lane_id: int,
        reservation_token: str,
        now: float | None = None,
    ) -> None:
        ts = _as_now(now)
        with self._tx() as conn:
            conn.execute(
                """
                UPDATE lane_allocations
                SET state = 'free', ref_count = 0, reservation_token = '',
                    switching_expires_at = 0, node_name = '', country = '',
                    last_used_at = ?
                WHERE lane_id = ? AND state = 'switching'
                  AND reservation_token = ?
                """,
                (ts, int(lane_id), str(reservation_token or "")),
            )

    def release_lane_ref(self, lane_id: int, now: float | None = None) -> None:
        ts = _as_now(now)
        with self._tx() as conn:
            row = conn.execute(
                "SELECT ref_count, state FROM lane_allocations WHERE lane_id = ?",
                (int(lane_id),),
            ).fetchone()
            if row is None:
                return
            ref_count = max(0, _as_int(row["ref_count"]) - 1)
            state = "free" if ref_count == 0 else str(row["state"])
            conn.execute(
                """
                UPDATE lane_allocations
                SET ref_count = ?, state = ?, last_used_at = ?
                WHERE lane_id = ?
                """,
                (ref_count, state, ts, int(lane_id)),
            )

    def list_lanes(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM lane_allocations ORDER BY lane_id"
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------ 出口健康
    def record_egress_result(
        self,
        target_domain: str,
        node_name: str,
        *,
        ok: bool,
        provider: str = "",
        country: str = "",
        latency_ms: int = 0,
        error: str = "",
        cooldown_seconds: float = 0.0,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = _as_now(now)
        domain = str(target_domain or "").strip().lower()
        node = str(node_name or "").strip()
        with self._tx() as conn:
            row = conn.execute(
                """
                SELECT * FROM egress_health
                WHERE target_domain = ? AND node_name = ?
                """,
                (domain, node),
            ).fetchone()
            current = dict(row) if row else {
                "target_domain": domain,
                "node_name": node,
                "provider": "",
                "country": "",
                "score": 80.0,
                "ok_count": 0,
                "fail_streak": 0,
                "cooldown_until": 0.0,
                "last_latency_ms": 0,
                "last_error": "",
                "last_checked_at": 0.0,
            }
            score = _as_float(current["score"], 80.0)
            ok_count = _as_int(current["ok_count"])
            fail_streak = _as_int(current["fail_streak"])
            cooldown_until = _as_float(current["cooldown_until"])
            last_error = str(current["last_error"] or "")
            merged_provider = str(provider or current["provider"] or "")
            merged_country = (
                _clean_country(country)
                if str(country or "").strip()
                else str(current["country"] or "")
            )
            if ok:
                score = min(100.0, score + 5.0)
                ok_count += 1
                fail_streak = 0
                cooldown_until = 0.0
                last_error = ""
            else:
                fail_streak += 1
                score = max(0.0, score - min(40.0, 20.0 * fail_streak))
                if float(cooldown_seconds or 0.0) > 0:
                    cooldown = float(cooldown_seconds)
                else:
                    cooldown = min(
                        600.0, 30.0 * (2 ** min(fail_streak - 1, 5))
                    )
                cooldown_until = ts + cooldown
                last_error = _sanitize_egress_error(error)
            conn.execute(
                """
                INSERT INTO egress_health(
                  target_domain, node_name, provider, country, score, ok_count,
                  fail_streak, cooldown_until, last_latency_ms, last_error,
                  last_checked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_domain, node_name) DO UPDATE SET
                  provider = excluded.provider,
                  country = excluded.country,
                  score = excluded.score,
                  ok_count = excluded.ok_count,
                  fail_streak = excluded.fail_streak,
                  cooldown_until = excluded.cooldown_until,
                  last_latency_ms = excluded.last_latency_ms,
                  last_error = excluded.last_error,
                  last_checked_at = excluded.last_checked_at
                """,
                (
                    domain,
                    node,
                    merged_provider,
                    merged_country,
                    score,
                    ok_count,
                    fail_streak,
                    cooldown_until,
                    max(0, int(latency_ms or 0)),
                    last_error,
                    ts,
                ),
            )
            updated = conn.execute(
                """
                SELECT * FROM egress_health
                WHERE target_domain = ? AND node_name = ?
                """,
                (domain, node),
            ).fetchone()
            return dict(updated) if updated else {}

    def rank_nodes(
        self,
        target_domain: str,
        candidate_nodes: list[str],
        *,
        preferred_country: str = "",
        exclude_nodes: set[str] | None = None,
        allowed_countries: tuple[str, ...] = ALLOWED_COUNTRIES,
        now: float | None = None,
    ) -> list[str]:
        ts = _as_now(now)
        domain = str(target_domain or "").strip().lower()
        allowed = {str(item).upper() for item in allowed_countries}
        allow_any_country = "*" in allowed
        preferred = str(preferred_country or "").strip().upper()
        excluded = set(exclude_nodes or ())
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM egress_health WHERE target_domain = ?", (domain,)
            ).fetchall()
            health = {str(row["node_name"]): dict(row) for row in rows}
            lane_rows = conn.execute(
                """
                SELECT node_name, COUNT(*) AS n FROM lane_allocations
                WHERE state = 'active' GROUP BY node_name
                """
            ).fetchall()
            lane_use = {str(row["node_name"]): _as_int(row["n"]) for row in lane_rows}

        scored: list[tuple[tuple[Any, ...], str]] = []
        seen: set[str] = set()
        for raw_node in candidate_nodes or []:
            node = str(raw_node or "").strip()
            if not node or node in seen or node in excluded:
                continue
            seen.add(node)
            row = health.get(node)
            if row is not None and _as_float(row.get("cooldown_until")) > ts:
                continue
            country = (
                str(row.get("country") or "").strip().upper()
                if row is not None
                else ""
            ) or node_country(node)
            if country:
                if country in ("CN", "HK") or (
                    not allow_any_country and country not in allowed
                ):
                    continue
            score = _as_float(row.get("score"), 80.0) if row is not None else 80.0
            if preferred:
                same_region = 0 if country == preferred else 1
            else:
                same_region = 0 if allow_any_country or country in allowed else 1
            is_dynamic = 0 if "fixed" in node.lower() else 1
            key = (same_region, -score, is_dynamic, lane_use.get(node, 0))
            scored.append((key, node))
        scored.sort(key=lambda item: item[0])
        return [node for _, node in scored]

    def has_uncooled_egress_node(
        self, target_domain: str, *, now: float | None = None
    ) -> bool:
        ts = _as_now(now)
        domain = str(target_domain or "").strip().lower()
        with self._read() as conn:
            rows = conn.execute(
                "SELECT cooldown_until FROM egress_health WHERE target_domain = ?",
                (domain,),
            ).fetchall()
        if not rows:
            return True
        return any(_as_float(row["cooldown_until"]) <= ts for row in rows)

    # ------------------------------------------------------------------ 账号状态
    def update_account_state(
        self,
        account_ref: str,
        *,
        auth_state: str | None = None,
        quota_state: str | None = None,
        egress_state: str | None = None,
        preferred_node: str | None = None,
        preferred_country: str | None = None,
        health_score: float | None = None,
        auth_fail_streak: int | None = None,
        verify_attempts: int | None = None,
        relogin_attempts_24h: int | None = None,
        last_relogin_attempt_at: float | None = None,
        cooldown_until: float | None = None,
        full_until: float | None = None,
        reset_at: float | None = None,
        session_expires: float | None = None,
        last_active_at: float | None = None,
        last_keepalive_at: float | None = None,
        last_error_class: str | None = None,
        last_error_msg: str | None = None,
        respect_drift_freeze: bool = True,
        now: float | None = None,
    ) -> bool:
        ts = _as_now(now)
        with self._tx() as conn:
            if respect_drift_freeze and auth_state == "need_human":
                guard = self._get_pool_state_tx(conn, "muse")
                if (
                    guard is not None
                    and str(guard.get("mode") or "normal") == "frozen_drift"
                ):
                    return False
            exists = conn.execute(
                "SELECT 1 FROM account_governance WHERE account_ref = ?",
                (str(account_ref),),
            ).fetchone()
            if exists is None:
                return False
            fields: dict[str, Any] = {}

            def put(name: str, value: Any) -> None:
                if value is not None:
                    fields[name] = value

            put("auth_state", auth_state)
            put("quota_state", quota_state)
            put("egress_state", egress_state)
            put("preferred_node", preferred_node)
            if preferred_country is not None:
                fields["preferred_country"] = _clean_preferred_country(
                    preferred_country
                )
            if health_score is not None:
                fields["health_score"] = max(0.0, min(100.0, float(health_score)))
            put("auth_fail_streak", auth_fail_streak)
            put("verify_attempts", verify_attempts)
            put("relogin_attempts_24h", relogin_attempts_24h)
            put("last_relogin_attempt_at", last_relogin_attempt_at)
            put("cooldown_until", cooldown_until)
            put("full_until", full_until)
            put("reset_at", reset_at)
            put("session_expires", session_expires)
            put("last_active_at", last_active_at)
            put("last_keepalive_at", last_keepalive_at)
            put("last_error_class", last_error_class)
            put("last_error_msg", last_error_msg)
            fields["updated_at"] = ts

            assignments = ", ".join(f"{name} = ?" for name in fields)
            values = list(fields.values()) + [str(account_ref)]
            cur = conn.execute(
                f"UPDATE account_governance SET {assignments} WHERE account_ref = ?",
                values,
            )
            return cur.rowcount > 0

    def record_cookie_refresh_hint(
        self, account_ref: str, reason: str, now: float | None = None
    ) -> None:
        ts = _as_now(now)
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO cookie_refresh_hints(account_ref, reason, observed_at)
                VALUES (?, ?, ?)
                ON CONFLICT(account_ref) DO UPDATE SET
                  reason = excluded.reason,
                  observed_at = excluded.observed_at
                """,
                (str(account_ref), str(reason or "")[:300], ts),
            )

    def pop_cookie_refresh_hints(self, limit: int = 10) -> list[dict[str, Any]]:
        take = max(0, int(limit))
        if take == 0:
            return []
        with self._tx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM cookie_refresh_hints
                ORDER BY observed_at ASC, account_ref ASC
                LIMIT ?
                """,
                (take,),
            ).fetchall()
            result = [dict(row) for row in rows]
            for row in result:
                conn.execute(
                    "DELETE FROM cookie_refresh_hints WHERE account_ref = ?",
                    (row["account_ref"],),
                )
            return result

    # ------------------------------------------------------------------ 候选清单
    def list_keepalive_candidates(
        self,
        *,
        expire_ahead_seconds: float = 86400.0,
        idle_seconds: float = 21600.0,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = _as_now(now)
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT * FROM account_governance
                WHERE auth_state = 'valid'
                  AND (
                    (session_expires > 0 AND session_expires - ? < ?)
                    OR (? - MAX(last_active_at, last_keepalive_at) > ?)
                  )
                ORDER BY
                  CASE
                    WHEN session_expires > 0 AND session_expires - ? < ? THEN 0
                    ELSE 1
                  END,
                  session_expires ASC, last_keepalive_at ASC, account_ref ASC
                """,
                (
                    ts,
                    float(expire_ahead_seconds),
                    ts,
                    float(idle_seconds),
                    ts,
                    float(expire_ahead_seconds),
                ),
            ).fetchall()
            return [dict(row) for row in rows]

    def list_recovering_candidates(
        self,
        *,
        max_attempts_24h: int = 2,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = _as_now(now)
        cutoff = ts - _EPOCH_24H
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT * FROM account_governance
                WHERE auth_state = 'recovering'
                  AND (
                    (last_relogin_attempt_at > 0 AND last_relogin_attempt_at <= ?)
                    OR (
                      (last_relogin_attempt_at = 0 OR last_relogin_attempt_at > ?)
                      AND relogin_attempts_24h < ?
                    )
                  )
                ORDER BY last_relogin_attempt_at ASC, account_ref ASC
                """,
                (cutoff, cutoff, int(max_attempts_24h)),
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------ 池级熔断状态
    def get_pool_guard_state(self, pool_key: str = "muse") -> dict[str, Any]:
        ts = _as_now(None)
        with self._tx() as conn:
            return self._get_or_create_pool_state_tx(conn, str(pool_key), ts)

    # ------------------------------------------------------------------ 漂移熔断事务接口（供 FleetDriftGuard 调用）
    def append_drift_event(
        self,
        *,
        pool_key: str,
        account_ref: str,
        node_name: str,
        error_sig: str,
        http_status: int,
        detail: dict[str, Any],
        window_seconds: float,
        min_accounts: int,
        min_nodes: int,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = _as_now(now)
        detail_json = json.dumps(
            detail, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM drift_events WHERE ts < ?",
                (ts - _EPOCH_24H,),
            )
            cur = conn.execute(
                """
                INSERT INTO drift_events(
                  ts, account_ref, node_name, error_sig, http_status, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    str(account_ref or ""),
                    str(node_name or ""),
                    str(error_sig),
                    int(http_status or 0),
                    detail_json,
                ),
            )
            inserted_id = int(cur.lastrowid or 0)
            state = self._get_or_create_pool_state_tx(conn, pool_key, ts)
            counts = conn.execute(
                """
                SELECT
                  COUNT(DISTINCT CASE WHEN account_ref != '' THEN account_ref END) AS accounts,
                  COUNT(DISTINCT CASE WHEN node_name != '' THEN node_name END) AS nodes
                FROM drift_events
                WHERE error_sig = ? AND ts >= ? AND ts <= ?
                """,
                (str(error_sig), ts - float(window_seconds), ts),
            ).fetchone()
            distinct_accounts = _as_int(counts["accounts"])
            distinct_nodes = _as_int(counts["nodes"])
            triggered = (
                distinct_accounts >= int(min_accounts)
                and distinct_nodes >= int(min_nodes)
            )
            mode = str(state.get("mode") or "normal")
            epoch = _as_int(state.get("freeze_epoch"))
            frozen_now = False
            if triggered:
                reason = f"drift:{error_sig}"[:300]
                if mode != "frozen_drift":
                    epoch += 1
                    conn.execute(
                        """
                        UPDATE pool_guard_state
                        SET mode = 'frozen_drift', freeze_epoch = ?, frozen_at = ?,
                            reason = ?, last_drift_at = ?, canary_ok_nodes_json = '[]',
                            consecutive_canary_ok = 0, updated_at = ?
                        WHERE pool_key = ? AND mode = ?
                        """,
                        (epoch, ts, reason, ts, ts, pool_key, mode),
                    )
                    frozen_now = True
                    mode = "frozen_drift"
                else:
                    # 已在本次冻结触发窗口或冻结期内上报过的账号重复失败，不再刷新 last_drift_at，
                    # 防止已坏账号把静默窗口永久清零导致全池死锁。
                    frozen_at = _as_float(state.get("frozen_at"))
                    already_reported = False
                    if account_ref and frozen_at > 0:
                        since_ts = max(0.0, frozen_at - float(window_seconds))
                        prev = conn.execute(
                            """
                            SELECT 1 FROM drift_events
                            WHERE error_sig = ? AND account_ref = ?
                              AND ts >= ? AND id < ?
                            LIMIT 1
                            """,
                            (
                                str(error_sig),
                                str(account_ref),
                                since_ts,
                                inserted_id,
                            ),
                        ).fetchone()
                        already_reported = prev is not None
                    if not already_reported:
                        conn.execute(
                            """
                            UPDATE pool_guard_state
                            SET last_drift_at = ?, reason = ?, updated_at = ?
                            WHERE pool_key = ? AND mode = 'frozen_drift'
                              AND freeze_epoch = ?
                            """,
                            (ts, reason, ts, pool_key, epoch),
                        )
            return {
                "triggered": triggered,
                "frozen_now": frozen_now,
                "frozen": mode == "frozen_drift",
                "freeze_epoch": epoch,
                "distinct_accounts": distinct_accounts,
                "distinct_nodes": distinct_nodes,
            }

    def recent_drift_events(
        self,
        error_sig: str,
        *,
        since: float,
        until: float,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        take = max(1, int(limit))
        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT * FROM drift_events
                WHERE error_sig = ? AND ts >= ? AND ts <= ?
                ORDER BY ts ASC, id ASC LIMIT ?
                """,
                (str(error_sig), float(since), float(until), take),
            ).fetchall()
            events: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row)
                try:
                    item["detail"] = json.loads(item.pop("detail_json", "{}") or "{}")
                except (TypeError, ValueError):
                    item["detail"] = {}
                events.append(item)
            return events

    def set_pool_evidence_path(
        self,
        pool_key: str,
        freeze_epoch: int,
        evidence_path: str,
        now: float | None = None,
    ) -> bool:
        ts = _as_now(now)
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE pool_guard_state
                SET evidence_path = ?, updated_at = ?
                WHERE pool_key = ? AND mode = 'frozen_drift' AND freeze_epoch = ?
                """,
                (str(evidence_path), ts, str(pool_key), int(freeze_epoch)),
            )
            return cur.rowcount > 0

    def record_canary_success(
        self,
        pool_key: str,
        node_name: str,
        freeze_epoch: int,
        *,
        quiet_seconds: float,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = _as_now(now)
        node = str(node_name or "").strip()
        with self._tx() as conn:
            state = self._get_pool_state_tx(conn, str(pool_key))
            if (
                state is None
                or str(state.get("mode") or "normal") != "frozen_drift"
                or _as_int(state.get("freeze_epoch")) != int(freeze_epoch)
                or not node
            ):
                return {
                    "accepted": False,
                    "unfrozen": False,
                    "state": state,
                }
            try:
                parsed = json.loads(
                    str(state.get("canary_ok_nodes_json") or "[]")
                )
            except (TypeError, ValueError):
                parsed = []
            nodes = (
                sorted({str(item) for item in parsed if str(item).strip()})
                if isinstance(parsed, list)
                else []
            )
            if node not in nodes:
                nodes.append(node)
                nodes.sort()
            last_drift_at = _as_float(state.get("last_drift_at"))
            can_unfreeze = (
                len(nodes) >= 2
                and (ts - last_drift_at) >= float(quiet_seconds)
            )
            unfrozen = False
            if can_unfreeze:
                cur = conn.execute(
                    """
                    UPDATE pool_guard_state
                    SET mode = 'normal', frozen_at = 0, reason = '',
                        canary_ok_nodes_json = '[]',
                        consecutive_canary_ok = 0, updated_at = ?
                    WHERE pool_key = ? AND mode = 'frozen_drift'
                      AND freeze_epoch = ?
                    """,
                    (ts, str(pool_key), int(freeze_epoch)),
                )
                unfrozen = cur.rowcount > 0
            if not unfrozen:
                conn.execute(
                    """
                    UPDATE pool_guard_state
                    SET canary_ok_nodes_json = ?, consecutive_canary_ok = ?,
                        updated_at = ?
                    WHERE pool_key = ? AND mode = 'frozen_drift'
                      AND freeze_epoch = ?
                    """,
                    (
                        json.dumps(nodes, ensure_ascii=False),
                        len(nodes),
                        ts,
                        str(pool_key),
                        int(freeze_epoch),
                    ),
                )
            after = self._get_pool_state_tx(conn, str(pool_key))
            return {
                "accepted": True,
                "unfrozen": unfrozen,
                "canary_ok_nodes": [] if unfrozen else nodes,
                "consecutive_canary_ok": 0 if unfrozen else len(nodes),
                "state": after,
            }

    def unfreeze_pool_manual(
        self,
        pool_key: str,
        *,
        expected_epoch: int | None = None,
        force: bool = False,
        reason: str = "",
        now: float | None = None,
    ) -> bool:
        ts = _as_now(now)
        with self._tx() as conn:
            state = self._get_pool_state_tx(conn, str(pool_key))
            if (
                state is None
                or str(state.get("mode") or "normal") != "frozen_drift"
            ):
                return False
            epoch = _as_int(state.get("freeze_epoch"))
            if expected_epoch is not None and not force and int(expected_epoch) != epoch:
                return False
            cur = conn.execute(
                """
                UPDATE pool_guard_state
                SET mode = 'normal', frozen_at = 0, reason = ?,
                    canary_ok_nodes_json = '[]',
                    consecutive_canary_ok = 0, updated_at = ?
                WHERE pool_key = ? AND mode = 'frozen_drift'
                  AND freeze_epoch = ?
                """,
                (
                    str(reason or "manual_unfreeze")[:300],
                    ts,
                    str(pool_key),
                    epoch,
                ),
            )
            return cur.rowcount > 0
