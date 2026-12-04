"""SQLite task ledger shared by the cloud gateway, web, and admin processes."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import date as date_type
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Mapping

from .calendar import SHANGHAI_TZ

SCHEMA_VERSION = 6
BUSY_TIMEOUT_MS = 5000
TASK_STATUSES = ("queued", "running", "done", "failed", "cancelled")
TASK_SOURCES = ("api", "sync", "web")
TERMINAL_STATUSES = ("done", "failed", "cancelled")


class DailyLimitExceeded(RuntimeError):
    """The task cannot be admitted without exceeding the key's daily quota."""

    def __init__(
        self,
        *,
        limit: int,
        used: int,
        reserved: int,
        requested: int,
    ) -> None:
        self.limit = max(0, int(limit))
        self.used = max(0, int(used))
        self.reserved = max(0, int(reserved))
        self.requested = max(0, int(requested))
        self.available = max(0, self.limit - self.used - self.reserved)
        super().__init__("daily image quota exceeded")


def database_path(cfg) -> Path:
    """Return the cloud task database path for a Config-like object."""
    return Path(cfg.state_dir) / "cloud.db"


def usage_date(timestamp: float | None = None) -> str:
    """Return the Asia/Shanghai calendar date for a Unix timestamp."""
    value = time.time() if timestamp is None else float(timestamp)
    return datetime.fromtimestamp(value, tz=timezone.utc).astimezone(
        SHANGHAI_TZ
    ).strftime("%Y-%m-%d")


def seconds_until_usage_reset(timestamp: float | None = None) -> int:
    """Return seconds remaining until the next Shanghai daily quota reset."""
    value = time.time() if timestamp is None else float(timestamp)
    now = datetime.fromtimestamp(value, tz=timezone.utc).astimezone(SHANGHAI_TZ)
    tomorrow = (now + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return max(1, int((tomorrow - now).total_seconds()))


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the task database with WAL and migrate it to the current schema."""
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(db_path.parent, 0o700)
    except OSError:
        pass
    conn = sqlite3.connect(
        str(db_path),
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=%d" % BUSY_TIMEOUT_MS)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        _migrate(conn)
        return conn
    except Exception:
        conn.close()
        raise


def _check_readable_schema(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            "cloud.db schema version %d is newer than supported %d"
            % (version, SCHEMA_VERSION)
        )


def connect_readonly(path: str | Path) -> sqlite3.Connection | None:
    """Open cloud.db read-only; never migrate or create the task database."""
    db_path = Path(path)

    if not db_path.is_file():
        return None
    conn = sqlite3.connect(
        db_path.resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=0.75,
    )
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=750")
        conn.execute("PRAGMA query_only=ON")
        _check_readable_schema(conn)
    except Exception:
        conn.close()
        raise
    return conn


def initialize(path: str | Path) -> int:
    """Create or migrate the database and return the resulting schema version."""
    conn = connect(path)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Serialize a cloud database write, committing or rolling back as a unit."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _migrate(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            "cloud.db schema version %d is newer than supported version %d"
            % (version, SCHEMA_VERSION)
        )
    while version < SCHEMA_VERSION:
        with write_transaction(conn):
            # Another process may have migrated while we waited for the write
            # lock, so version is deliberately re-read under BEGIN IMMEDIATE.
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version >= SCHEMA_VERSION:
                continue
            next_version = version + 1
            if next_version == 1:
                _migration_1(conn)
            elif next_version == 2:
                _migration_2(conn)
            elif next_version == 3:
                _migration_3(conn)
            elif next_version == 4:
                _migration_4(conn)
            elif next_version == 5:
                _migration_5(conn)
            elif next_version == 6:
                _migration_6(conn)
            conn.execute("PRAGMA user_version=%d" % next_version)
            version = next_version


def _migration_1(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            key_id TEXT NOT NULL,
            key_name TEXT NOT NULL DEFAULT '',
            prompt TEXT NOT NULL,
            n INTEGER NOT NULL CHECK (n BETWEEN 1 AND 4),
            size TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL
                CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
            reason TEXT NOT NULL DEFAULT '',
            error_code TEXT NOT NULL DEFAULT '',
            account_id TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            started_at REAL,
            finished_at REAL,
            source TEXT NOT NULL
                CHECK (source IN ('api', 'sync', 'web'))
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS tasks_key_created ON tasks(key_id, created_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS tasks_status_created ON tasks(status, created_at DESC)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_images (
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            idx INTEGER NOT NULL,
            path TEXT NOT NULL,
            width INTEGER,
            height INTEGER,
            bytes INTEGER,
            expires_at REAL,
            is_cleaned INTEGER NOT NULL DEFAULT 0
                CHECK (is_cleaned IN (0, 1)),
            PRIMARY KEY (task_id, idx)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS task_images_expiry ON task_images(is_cleaned, expires_at)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS usage_daily (
            key_id TEXT NOT NULL,
            date TEXT NOT NULL,
            ok_count INTEGER NOT NULL DEFAULT 0 CHECK (ok_count >= 0),
            fail_count INTEGER NOT NULL DEFAULT 0 CHECK (fail_count >= 0),
            img_count INTEGER NOT NULL DEFAULT 0 CHECK (img_count >= 0),
            PRIMARY KEY (key_id, date)
        )
        """
    )


def _migration_2(conn: sqlite3.Connection) -> None:
    """Add permanent feedback records without coupling them to image cleanup."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS feedback (
            id TEXT PRIMARY KEY,
            key_id TEXT NOT NULL,
            key_name TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL,
            contact TEXT NOT NULL DEFAULT '',
            context_json TEXT NOT NULL DEFAULT '{}',
            image_count INTEGER NOT NULL DEFAULT 0
                CHECK (image_count BETWEEN 0 AND 9),
            status TEXT NOT NULL DEFAULT 'new'
                CHECK (status IN ('new', 'seen', 'fixed', 'ignored')),
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS feedback_key_created
        ON feedback(key_id, created_at DESC)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS feedback_status_created
        ON feedback(status, created_at DESC)
        """
    )


def _migration_3(conn: sqlite3.Connection) -> None:
    """Add live scheduling state without rebuilding historical task tables."""
    columns = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
    }
    additions = (
        ("stage", "TEXT NOT NULL DEFAULT ''"),
        ("attempt_count", "INTEGER NOT NULL DEFAULT 0"),
        ("attempts_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("partial", "INTEGER NOT NULL DEFAULT 0 CHECK (partial IN (0, 1))"),
    )
    for name, definition in additions:
        if name not in columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN %s %s" % (name, definition))

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_runtime (
            account_id TEXT PRIMARY KEY,
            state TEXT NOT NULL DEFAULT 'stale'
                CHECK (state IN (
                    'healthy', 'cooling', 'recovering',
                    'suspect_dead', 'stale', 'disabled'
                )),
            quota INTEGER,
            quota_at REAL NOT NULL DEFAULT 0,
            cooldown_until REAL NOT NULL DEFAULT 0,
            fail_streak INTEGER NOT NULL DEFAULT 0,
            relogin_fail_streak INTEGER NOT NULL DEFAULT 0,
            ok_total INTEGER NOT NULL DEFAULT 0,
            fail_total INTEGER NOT NULL DEFAULT 0,
            avg_latency REAL NOT NULL DEFAULT 0,
            health_score REAL NOT NULL DEFAULT 70.0,
            last_used_at REAL NOT NULL DEFAULT 0,
            last_ok_at REAL NOT NULL DEFAULT 0,
            last_probed_at REAL NOT NULL DEFAULT 0,
            last_error_class TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS account_runtime_state "
        "ON account_runtime(state, health_score DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS account_runtime_cool "
        "ON account_runtime(state, cooldown_until)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS probe_runs (
            id TEXT PRIMARY KEY,
            mode TEXT NOT NULL,
            status TEXT NOT NULL
                CHECK (status IN ('running', 'done', 'stopped', 'failed')),
            total INTEGER NOT NULL DEFAULT 0,
            done INTEGER NOT NULL DEFAULT 0,
            ok_count INTEGER NOT NULL DEFAULT 0,
            fail_count INTEGER NOT NULL DEFAULT 0,
            auth_fail_count INTEGER NOT NULL DEFAULT 0,
            quota_zero_count INTEGER NOT NULL DEFAULT 0,
            network_fail_count INTEGER NOT NULL DEFAULT 0,
            current_account TEXT NOT NULL DEFAULT '',
            started_at REAL NOT NULL,
            finished_at REAL,
            log_json TEXT NOT NULL DEFAULT '[]'
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS probe_runs_started "
        "ON probe_runs(started_at DESC)"
    )


def _migration_4(conn: sqlite3.Connection) -> None:
    """Make each active task reserve its own daily image allowance."""
    columns = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
    }
    additions = (
        ("quota_day", "TEXT NOT NULL DEFAULT ''"),
        ("charged_n", "INTEGER NOT NULL DEFAULT 0 CHECK (charged_n >= 0)"),
        ("failure_stage", "TEXT NOT NULL DEFAULT ''"),
    )
    for name, definition in additions:
        if name not in columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN %s %s" % (name, definition))

    conn.execute(
        "CREATE INDEX IF NOT EXISTS tasks_active_quota "
        "ON tasks(quota_day, status, key_id)"
    )
    rows = conn.execute(
        """
        SELECT t.id, t.key_id, t.n, t.status, t.created_at,
               COALESCE(COUNT(i.idx), 0) AS image_count
        FROM tasks t
        LEFT JOIN task_images i ON i.task_id = t.id
        GROUP BY t.id
        """
    ).fetchall()
    for row in rows:
        quota_day = usage_date(float(row["created_at"]))
        charged_n = min(int(row["n"]), max(0, int(row["image_count"])))
        conn.execute(
            "UPDATE tasks SET quota_day = ?, charged_n = ? WHERE id = ?",
            (quota_day, charged_n, row["id"]),
        )
        if row["status"] in ("queued", "running") and charged_n:
            _record_usage(
                conn,
                key_id=str(row["key_id"]),
                date=quota_day,
                img_delta=charged_n,
            )


def _migration_5(conn: sqlite3.Connection) -> None:
    """Record the edit intent and parent task for image editing requests."""
    columns = {
        str(row["name"])
        for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
    }
    additions = (
        ("edit_kind", "TEXT NOT NULL DEFAULT ''"),
        ("parent_task_id", "TEXT NOT NULL DEFAULT ''"),
    )
    for name, definition in additions:
        if name not in columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN %s %s" % (name, definition))


def _migration_6(conn: sqlite3.Connection) -> None:
    """Persist original reference images so a task can be rerun faithfully."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_refs (
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            idx INTEGER NOT NULL,
            path TEXT NOT NULL,
            width INTEGER,
            height INTEGER,
            bytes INTEGER,
            expires_at REAL,
            is_cleaned INTEGER NOT NULL DEFAULT 0
                CHECK (is_cleaned IN (0, 1)),
            PRIMARY KEY (task_id, idx)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS task_refs_expiry "
        "ON task_refs(is_cleaned, expires_at)"
    )


def create_task(
    path: str | Path,
    *,
    key_id: str,
    key_name: str = "",
    prompt: str,
    n: int = 1,
    size: str = "",
    status: str = "queued",
    reason: str = "",
    error_code: str = "",
    account_id: str = "",
    source: str = "api",
    edit_kind: str = "",
    parent_task_id: str = "",
    created_at: float | None = None,
    daily_limit: int | None = None,
) -> str:
    """Create one task and optionally reserve its daily image allowance."""
    key_id = str(key_id or "").strip()
    if not key_id:
        raise ValueError("key_id is required")
    if status not in TASK_STATUSES:
        raise ValueError("invalid task status: %s" % status)
    if source not in TASK_SOURCES:
        raise ValueError("invalid task source: %s" % source)
    if edit_kind not in ("", "inpaint", "erase", "repair", "edit"):
        raise ValueError("invalid edit kind: %s" % edit_kind)
    image_count = int(n)
    if image_count < 1 or image_count > 4:
        raise ValueError("n must be between 1 and 4")

    created = time.time() if created_at is None else float(created_at)
    quota_day = usage_date(created)
    started = created if status == "running" else None
    task_id = secrets.token_urlsafe(12)
    conn = connect(path)
    try:
        with write_transaction(conn):
            if status in ("queued", "running") and daily_limit is not None:
                limit = max(0, int(daily_limit))
                if limit > 0:
                    used_row = conn.execute(
                        "SELECT img_count FROM usage_daily WHERE key_id = ? AND date = ?",
                        (key_id, quota_day),
                    ).fetchone()
                    used = int(used_row["img_count"] or 0) if used_row else 0
                    reserved_row = conn.execute(
                        """
                        SELECT COALESCE(SUM(
                            CASE WHEN n > charged_n THEN n - charged_n ELSE 0 END
                        ), 0) AS reserved
                        FROM tasks
                        WHERE key_id = ? AND quota_day = ?
                          AND status IN ('queued', 'running')
                        """,
                        (key_id, quota_day),
                    ).fetchone()
                    reserved = int(reserved_row["reserved"] or 0)
                    if used + reserved + image_count > limit:
                        raise DailyLimitExceeded(
                            limit=limit,
                            used=used,
                            reserved=reserved,
                            requested=image_count,
                        )
            conn.execute(
                """
                INSERT INTO tasks (
                    id, key_id, key_name, prompt, n, size, status, reason,
                    error_code, account_id, created_at, started_at, source,
                    quota_day, charged_n, edit_kind, parent_task_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    task_id,
                    key_id,
                    str(key_name or ""),
                    str(prompt or ""),
                    image_count,
                    str(size or ""),
                    status,
                    _short_text(reason),
                    _short_text(error_code),
                    str(account_id or ""),
                    created,
                    started,
                    source,
                    quota_day,
                    str(edit_kind or ""),
                    str(parent_task_id or ""),
                ),
            )
        return task_id
    finally:
        conn.close()


def mark_running(
    path: str | Path,
    task_id: str,
    *,
    account_id: str = "",
    started_at: float | None = None,
) -> bool:
    """Move a queued task to running without overwriting an earlier start time."""
    started = time.time() if started_at is None else float(started_at)
    conn = connect(path)
    try:
        with write_transaction(conn):
            cursor = conn.execute(
                """
                UPDATE tasks
                SET status = 'running',
                    started_at = COALESCE(started_at, ?),
                    stage = CASE WHEN stage = '' THEN 'connecting' ELSE stage END,
                    account_id = CASE WHEN ? = '' THEN account_id ELSE ? END
                WHERE id = ? AND status = 'queued'
                """,
                (started, str(account_id or ""), str(account_id or ""), task_id),
            )
            return cursor.rowcount > 0
    finally:
        conn.close()


def cancel_task(
    path: str | Path,
    task_id: str,
    *,
    key_id: str,
    finished_at: float | None = None,
) -> dict | None:
    """Request cancellation without allowing another key to see the task."""
    finished = time.time() if finished_at is None else float(finished_at)
    conn = connect(path)
    try:
        with write_transaction(conn):
            row = conn.execute(
                "SELECT key_id, status FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None or row["key_id"] != str(key_id or ""):
                return None
            if row["status"] in TERMINAL_STATUSES:
                return {
                    "status": row["status"],
                    "cancel_accepted": False,
                    "previous_status": row["status"],
                }
            previous_status = row["status"]
            message = (
                "正在停止任务；已经发出的单张出图会尽快结束"
                if previous_status == "running"
                else "任务已取消"
            )
            conn.execute(
                """
                UPDATE tasks
                SET status = 'cancelled', finished_at = ?,
                    error_code = 'CANCELLED', reason = ?, stage = 'cancelled',
                    failure_stage = 'cancelled'
                WHERE id = ? AND status IN ('queued', 'running')
                """,
                (finished, message, task_id),
            )
            return {
                "status": "cancelled",
                "cancel_accepted": True,
                "previous_status": previous_status,
            }
    finally:
        conn.close()


def mark_manually_failed(path: str | Path, task_id: str) -> bool:
    """Return whether the task exists; only active tasks change, without usage accounting."""
    db_path = Path(path)
    if not db_path.is_file():
        return False
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)
    try:
        _check_readable_schema(conn)
        with write_transaction(conn):
            if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
                return False
            conn.execute(
                "UPDATE tasks SET status='failed', error_code='MANUAL_MARKED_FAILED', "
                "reason='???????', finished_at=? WHERE id=? AND status IN ('queued','running')",
                (time.time(), task_id),
            )
            return True
    finally:
        conn.close()


def finish_task(
    path: str | Path,
    task_id: str,
    *,
    ok: bool,
    account_id: str = "",
    error_code: str = "",
    reason: str = "",
    image_count: int = 0,
    partial: bool = False,
    failure_stage: str = "",
    date: str | None = None,
    finished_at: float | None = None,
) -> bool:
    """Finish a task and update its daily usage in the same transaction.

    Repeating a finish is idempotent and will not count the task twice.
    """
    finished = time.time() if finished_at is None else float(finished_at)
    usage_day = _validated_date(date) if date else usage_date(finished)
    count = max(0, int(image_count))
    conn = connect(path)
    try:
        with write_transaction(conn):
            row = conn.execute(
                "SELECT key_id, status FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise KeyError(task_id)
            if row["status"] in TERMINAL_STATUSES:
                return False
            status = "done" if ok else "failed"
            cursor = conn.execute(
                """
                UPDATE tasks
                SET status = ?, finished_at = ?, account_id = ?,
                    error_code = ?, reason = ?, stage = ?, partial = ?,
                    failure_stage = ?
                WHERE id = ? AND status IN ('queued', 'running')
                """,
                (
                    status,
                    finished,
                    str(account_id or ""),
                    (
                        "" if ok and not partial
                        else _short_text(error_code or ("" if ok else "TASK_FAILED"))
                    ),
                    _short_text(reason) if (not ok or partial) else "",
                    status,
                    int(bool(partial and ok)),
                    _short_text(failure_stage or ("render" if not ok else "")),
                    task_id,
                ),
            )
            if cursor.rowcount == 0:
                return False
            if ok:
                _record_usage(
                    conn,
                    key_id=row["key_id"],
                    date=usage_day,
                    ok_delta=1,
                )
            else:
                _record_usage(
                    conn,
                    key_id=row["key_id"],
                    date=usage_day,
                    fail_delta=1,
                )
        return True
    finally:
        conn.close()


def update_task_progress(
    path: str | Path,
    task_id: str,
    *,
    stage: str | None = None,
    attempt_record: Mapping | None = None,
) -> bool:
    """Atomically expose the current stage and one sanitized retry record."""
    allowed_stages = {
        "queued", "connecting", "generating", "retrying",
        "downloading", "done", "failed", "cancelled",
    }
    normalized_stage = None if stage is None else str(stage).strip().lower()
    if normalized_stage and normalized_stage not in allowed_stages:
        raise ValueError("invalid task stage: %s" % normalized_stage)

    conn = connect(path)
    try:
        with write_transaction(conn):
            row = conn.execute(
                "SELECT status, attempt_count, attempts_json FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if row is None or row["status"] not in ("queued", "running"):
                return False
            attempts = _load_attempts(row["attempts_json"])
            attempt_count = int(row["attempt_count"] or 0)
            if attempt_record is not None:
                attempts.append(_sanitize_attempt(attempt_record))
                attempts = attempts[-32:]
                attempt_count += 1
            conn.execute(
                """
                UPDATE tasks
                SET stage = COALESCE(?, stage),
                    attempt_count = ?,
                    attempts_json = ?
                WHERE id = ? AND status IN ('queued', 'running')
                """,
                (
                    normalized_stage,
                    attempt_count,
                    json.dumps(attempts, ensure_ascii=False, separators=(",", ":")),
                    task_id,
                ),
            )
        return True
    finally:
        conn.close()


def count_queued_ahead(path: str | Path, task_id: str) -> int:
    """Return how many queued tasks are ahead of this queued task."""
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT status, created_at, id FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is None or row["status"] != "queued":
            return 0
        ahead = conn.execute(
            """
            SELECT COUNT(*) FROM tasks
            WHERE status = 'queued'
              AND (created_at < ? OR (created_at = ? AND id < ?))
            """,
            (row["created_at"], row["created_at"], row["id"]),
        ).fetchone()[0]
        return int(ahead or 0)
    finally:
        conn.close()


_TASK_COLUMNS = """
    t.id, t.key_id, t.key_name, t.prompt, t.n, t.size, t.status,
    t.reason, t.error_code, t.account_id, t.created_at, t.started_at,
    t.finished_at, t.source, t.stage, t.attempt_count, t.attempts_json,
    t.partial, t.edit_kind, t.parent_task_id,
    (SELECT COUNT(*) FROM task_images ti WHERE ti.task_id = t.id)
        AS image_count,
    (SELECT ti.path FROM task_images ti
        WHERE ti.task_id = t.id ORDER BY ti.idx LIMIT 1)
        AS first_image_path,
    (SELECT ti.idx FROM task_images ti
        WHERE ti.task_id = t.id ORDER BY ti.idx LIMIT 1)
        AS first_image_idx,
    (SELECT ti.expires_at FROM task_images ti
        WHERE ti.task_id = t.id ORDER BY ti.idx LIMIT 1)
        AS first_expires_at,
    (SELECT ti.is_cleaned FROM task_images ti
        WHERE ti.task_id = t.id ORDER BY ti.idx LIMIT 1)
        AS first_is_cleaned
"""
_TASK_LIST_COLUMNS = _TASK_COLUMNS.replace(
    "t.id, t.key_id, t.key_name, t.prompt, t.n, t.size, t.status,",
    "t.id, t.key_id, t.key_name, substr(t.prompt, 1, 240) AS prompt, "
    "t.n, t.size, t.status,",
)


def _like_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def count_active_tasks(path: str | Path, *, key_id: str | None = None) -> tuple[int, int]:
    """Count running and queued tasks, optionally for one key, without paging."""
    conn = connect_readonly(path)
    if conn is None:
        return 0, 0
    try:
        sql = "SELECT status, COUNT(*) FROM tasks WHERE status IN ('running', 'queued')"
        params = ()
        if key_id is not None:
            sql += " AND key_id = ?"
            params = (key_id,)
        counts = dict(conn.execute(sql + " GROUP BY status", params).fetchall())
        return counts.get("running", 0), counts.get("queued", 0)
    finally:
        conn.close()


def list_admin_workload(path: str | Path) -> list[sqlite3.Row]:
    conn = connect_readonly(path)
    if conn is None:
        return []
    try:
        return conn.execute(
            """
            SELECT id, key_name, n, account_id, created_at, started_at, status
            FROM tasks
            WHERE status IN ('running', 'queued')
            ORDER BY CASE status WHEN 'running' THEN 0 ELSE 1 END,
                     COALESCE(started_at, created_at), created_at, id
            LIMIT 50
            """
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()

def list_admin_recent_jobs(path: str | Path, *, limit: int) -> tuple[list[sqlite3.Row], dict[str, str], dict[str, int]]:
    conn = connect_readonly(path)
    if conn is None:
        return [], {}, {}
    try:
        sql = (
            "SELECT id, key_name, account_id, prompt, status, reason, error_code, "
            "created_at, finished_at, n, size FROM tasks ORDER BY created_at DESC"
        )
        params = ()
        if limit > 0:
            sql += " LIMIT ?"
            params = (int(limit),)
        rows = conn.execute(sql, params).fetchall()
        # 每任务的图片：首图路径 + 成功张数（一次查回，避免 N+1）
        img_map = {}
        ok_map = {}
        try:
            for tid, path, cleaned in conn.execute(
                "SELECT task_id, path, is_cleaned FROM task_images ORDER BY task_id, idx"
            ):
                if tid not in img_map:
                    img_map[tid] = "" if cleaned else str(path)
                if not cleaned:
                    ok_map[tid] = ok_map.get(tid, 0) + 1
        except Exception:
            pass
    except Exception:
        return [], {}, {}
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return rows, img_map, ok_map


def list_admin_tasks(
    path: str | Path, *, key_id: str, status: str, keyword: str,
    since: float | None, until: float | None, page: int, limit: int,
) -> tuple[list[sqlite3.Row], int] | None:
    """Read the admin page and its total; return None when the ledger is absent."""
    conn = connect_readonly(path)
    if conn is None:
        return None
    where = ["1=1"]
    params: list = []
    if key_id:
        where.append("t.key_id = ?")
        params.append(key_id)
    if status:
        where.append("t.status = ?")
        params.append(status)
    if since is not None:
        where.append("t.created_at >= ?")
        params.append(since)
    if until is not None:
        where.append("t.created_at <= ?")
        params.append(until)
    if keyword:
        needle = "%" + _like_value(keyword) + "%"
        where.append(
            "(t.prompt LIKE ? ESCAPE '\\' OR t.key_name LIKE ? ESCAPE '\\')"
        )
        params.extend([needle, needle])
    try:
        where_sql = " AND ".join(where)
        total = int(conn.execute(
            "SELECT COUNT(*) FROM tasks t WHERE " + where_sql,
            tuple(params),
        ).fetchone()[0])
        rows = conn.execute(
            "SELECT " + _TASK_LIST_COLUMNS + " FROM tasks t WHERE " + where_sql
            + " ORDER BY t.created_at DESC, t.id DESC LIMIT ? OFFSET ?",
            tuple(params + [limit, (page - 1) * limit]),
        ).fetchall()
        return rows, total
    finally:
        conn.close()


def latest_task_key_names(path: str | Path) -> dict[str, str | None]:
    """Return historical names from the newest task for each key."""
    conn = connect_readonly(path)
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            """
            SELECT key_id, key_name, MAX(created_at) AS latest_at
            FROM tasks GROUP BY key_id ORDER BY latest_at DESC
            """
        )
        return {row["key_id"]: row["key_name"] for row in rows}
    finally:
        conn.close()


def get_admin_task(
    path: str | Path, task_id: str,
) -> tuple[sqlite3.Row, list[sqlite3.Row]] | None:
    """Read full task details and its images without migrating the ledger."""
    conn = connect_readonly(path)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT " + _TASK_COLUMNS + " FROM tasks t WHERE t.id = ?",
            (task_id,),
        ).fetchone()
        if row is None:
            return None
        images = conn.execute(
            """
            SELECT idx, width, height, bytes, expires_at, is_cleaned
            FROM task_images WHERE task_id = ? ORDER BY idx
            """,
            (task_id,),
        ).fetchall()
        return row, images
    finally:
        conn.close()


def get_admin_task_image(path: str | Path, task_id: str, idx: int) -> sqlite3.Row | None:
    """Read only the file metadata needed by an administrator download."""
    conn = connect_readonly(path)
    if conn is None:
        return None
    try:
        return conn.execute(
            """
            SELECT path, expires_at, is_cleaned
            FROM task_images WHERE task_id = ? AND idx = ?
            """,
            (task_id, int(idx)),
        ).fetchone()
    finally:
        conn.close()


def get_task(path: str | Path, task_id: str) -> dict | None:
    conn = connect(path)
    try:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def get_task_attempts(path: str | Path, task_id: str) -> list[dict]:
    """Return only sanitized scheduling attempts for an owned task."""
    task = get_task(path, task_id)
    return [] if task is None else _load_attempts(task.get("attempts_json"))


def list_tasks(
    path: str | Path,
    *,
    key_id: str,
    limit: int = 50,
    before: float | None = None,
) -> list[dict]:
    """Return one key's latest tasks, optionally before a created-at cursor."""
    page_size = max(1, min(200, int(limit)))
    conn = connect(path)
    try:
        if before is None:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE key_id = ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (key_id, page_size),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE key_id = ? AND created_at < ?
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                (key_id, float(before), page_size),
            ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def add_task_images(
    path: str | Path,
    task_id: str,
    images: Iterable[Mapping],
) -> int:
    """Register images and charge each newly deliverable image exactly once."""
    rows = list(images)
    conn = connect(path)
    try:
        with write_transaction(conn):
            task = conn.execute(
                "SELECT key_id, status, n, charged_n, quota_day, created_at "
                "FROM tasks WHERE id = ?",
                (task_id,),
            ).fetchone()
            if task is None:
                raise KeyError(task_id)
            charged = int(task["charged_n"] or 0)
            for image in rows:
                relative_path = Path(str(image["path"]))
                if (
                    relative_path.is_absolute()
                    or not relative_path.parts
                    or ".." in relative_path.parts
                ):
                    raise ValueError("image path must be relative and stay in storage")
                idx = int(image["idx"])
                exists = conn.execute(
                    "SELECT 1 FROM task_images WHERE task_id = ? AND idx = ?",
                    (task_id, idx),
                ).fetchone()
                if exists:
                    conn.execute(
                        """
                        UPDATE task_images
                        SET path = ?, width = ?, height = ?, bytes = ?,
                            expires_at = ?, is_cleaned = ?
                        WHERE task_id = ? AND idx = ?
                        """,
                        (
                            relative_path.as_posix(),
                            image.get("width"),
                            image.get("height"),
                            image.get("bytes"),
                            image.get("expires_at"),
                            int(bool(image.get("is_cleaned", False))),
                            task_id,
                            idx,
                        ),
                    )
                    continue
                status = str(task["status"])
                if status in ("failed", "cancelled"):
                    raise ValueError("task is no longer accepting images")
                if status in ("queued", "running"):
                    if charged >= int(task["n"]):
                        raise ValueError("task image charge exceeds requested count")
                conn.execute(
                    """
                    INSERT INTO task_images (
                        task_id, idx, path, width, height, bytes,
                        expires_at, is_cleaned
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        idx,
                        relative_path.as_posix(),
                        image.get("width"),
                        image.get("height"),
                        image.get("bytes"),
                        image.get("expires_at"),
                        int(bool(image.get("is_cleaned", False))),
                    ),
                )
                if status in ("queued", "running"):
                    charged += 1
                    conn.execute(
                        "UPDATE tasks SET charged_n = ? WHERE id = ?",
                        (charged, task_id),
                    )
                    quota_day = str(task["quota_day"] or "") or usage_date(
                        float(task["created_at"])
                    )
                    _record_usage(
                        conn,
                        key_id=str(task["key_id"]),
                        date=quota_day,
                        img_delta=1,
                    )
        return len(rows)
    finally:
        conn.close()


def image_is_expired(is_cleaned: bool | int | None, expires_at: float | None, *, now: float) -> bool:
    """Return whether a task image is no longer available to download."""
    return bool(is_cleaned) or (expires_at is not None and float(expires_at) <= now)


def get_task_images(path: str | Path, task_id: str) -> list[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM task_images WHERE task_id = ? ORDER BY idx",
            (task_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def add_task_references(
    path: str | Path,
    task_id: str,
    refs: Iterable[Mapping],
) -> int:
    """Persist normalized original reference images for a task."""
    rows = list(refs)
    conn = connect(path)
    try:
        with write_transaction(conn):
            task = conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if task is None:
                raise KeyError(task_id)
            for ref in rows:
                relative = Path(str(ref["path"]))
                if relative.is_absolute() or not relative.parts or ".." in relative.parts:
                    raise ValueError("reference path must be relative and stay in storage")
                idx = int(ref["idx"])
                exists = conn.execute(
                    "SELECT 1 FROM task_refs WHERE task_id = ? AND idx = ?",
                    (task_id, idx),
                ).fetchone()
                values = (
                    relative.as_posix(),
                    ref.get("width"),
                    ref.get("height"),
                    ref.get("bytes"),
                    ref.get("expires_at"),
                    int(bool(ref.get("is_cleaned", False))),
                )
                if exists:
                    conn.execute(
                        """
                        UPDATE task_refs
                        SET path = ?, width = ?, height = ?, bytes = ?,
                            expires_at = ?, is_cleaned = ?
                        WHERE task_id = ? AND idx = ?
                        """,
                        values + (task_id, idx),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO task_refs
                            (task_id, idx, path, width, height, bytes, expires_at, is_cleaned)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (task_id, idx) + values,
                    )
        return len(rows)
    finally:
        conn.close()


def get_task_references(path: str | Path, task_id: str) -> list[dict]:
    conn = connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM task_refs WHERE task_id = ? ORDER BY idx",
            (task_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_task_reference(path: str | Path, task_id: str, idx: int) -> dict | None:
    conn = connect_readonly(path)
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT * FROM task_refs WHERE task_id = ? AND idx = ?",
            (task_id, int(idx)),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def list_expired_references(path: str | Path, *, before: float) -> list[dict]:
    """Return expired task reference rows that still need file cleanup."""
    conn = connect(path)
    try:
        rows = conn.execute(
            """
            SELECT task_id, idx, path, bytes, expires_at
            FROM task_refs
            WHERE is_cleaned = 0
              AND expires_at IS NOT NULL
              AND expires_at < ?
            ORDER BY expires_at, task_id, idx
            """,
            (float(before),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def mark_references_cleaned(
    path: str | Path,
    refs: Iterable[Mapping],
) -> int:
    """Mark scanned expired reference rows cleaned without deleting task rows."""
    rows = list(refs)
    conn = connect(path)
    try:
        with write_transaction(conn):
            changed = 0
            for ref in rows:
                cursor = conn.execute(
                    """
                    UPDATE task_refs
                    SET is_cleaned = 1
                    WHERE task_id = ?
                      AND idx = ?
                      AND path = ?
                      AND is_cleaned = 0
                    """,
                    (str(ref["task_id"]), int(ref["idx"]), str(ref["path"])),
                )
                changed += cursor.rowcount
        return changed
    finally:
        conn.close()


def list_expired_images(path: str | Path, *, before: float) -> list[dict]:
    """Return not-yet-cleaned image rows whose TTL ended before *before*."""
    conn = connect(path)
    try:
        rows = conn.execute(
            """
            SELECT task_id, idx, path, bytes, expires_at
            FROM task_images
            WHERE is_cleaned = 0
              AND expires_at IS NOT NULL
              AND expires_at < ?
            ORDER BY expires_at, task_id, idx
            """,
            (float(before),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def mark_images_cleaned(
    path: str | Path,
    images: Iterable[Mapping],
) -> int:
    """Mark scanned expired image rows cleaned without deleting task rows."""
    rows = list(images)
    conn = connect(path)
    try:
        with write_transaction(conn):
            changed = 0
            for image in rows:
                cursor = conn.execute(
                    """
                    UPDATE task_images
                    SET is_cleaned = 1
                    WHERE task_id = ?
                      AND idx = ?
                      AND path = ?
                      AND is_cleaned = 0
                    """,
                    (
                        str(image["task_id"]),
                        int(image["idx"]),
                        str(image["path"]),
                    ),
                )
                changed += cursor.rowcount
        return changed
    finally:
        conn.close()


def record_usage(
    path: str | Path,
    *,
    key_id: str,
    date: str | None = None,
    ok_delta: int = 0,
    fail_delta: int = 0,
    img_delta: int = 0,
) -> None:
    """Atomically add counters to one key's daily usage row."""
    usage_day = _validated_date(date) if date else usage_date()
    conn = connect(path)
    try:
        with write_transaction(conn):
            _record_usage(
                conn,
                key_id=str(key_id or "").strip(),
                date=usage_day,
                ok_delta=ok_delta,
                fail_delta=fail_delta,
                img_delta=img_delta,
            )
    finally:
        conn.close()


def summarize_key_usage(path: str | Path) -> dict[str, dict]:
    """Permanent per-key usage with today's image count and latest finish."""
    today = usage_date()
    conn = connect_readonly(path)
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            """
            SELECT key_id,
                   SUM(img_count) AS total_images,
                   SUM(fail_count) AS total_failures,
                   SUM(CASE WHEN date = ? THEN img_count ELSE 0 END) AS today_images
            FROM usage_daily
            GROUP BY key_id
            """,
            (today,),
        ).fetchall()
        latest = {
            row["key_id"]: row["last_finished"]
            for row in conn.execute(
                """
                SELECT key_id, MAX(finished_at) AS last_finished
                FROM tasks
                WHERE status = 'done' AND finished_at IS NOT NULL
                GROUP BY key_id
                """
            ).fetchall()
        }
        return {
            str(row["key_id"]): {
                "today": int(row["today_images"] or 0),
                "total": int(row["total_images"] or 0),
                "fail": int(row["total_failures"] or 0),
                "last": float(latest.get(row["key_id"]) or 0),
            }
            for row in rows
        }
    finally:
        conn.close()


def summarize_today_usage(path: str | Path) -> tuple[int, int, int, int] | None:
    """Return today's successful tasks, failed tasks, images, and all running tasks."""
    today = usage_date()
    conn = connect_readonly(path)
    if conn is None:
        return None
    try:
        usage = conn.execute(
            """
            SELECT COALESCE(SUM(ok_count), 0),
                   COALESCE(SUM(fail_count), 0),
                   COALESCE(SUM(img_count), 0)
            FROM usage_daily WHERE date = ?
            """,
            (today,),
        ).fetchone()
        running = int(conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE status = 'running'"
        ).fetchone()[0])
        return int(usage[0] or 0), int(usage[1] or 0), int(usage[2] or 0), running
    finally:
        conn.close()


def list_daily_usage(path: str | Path, *, days: int) -> list[dict]:
    """Read Shanghai-day ledger totals with history fallback for missing counters."""
    today = date_type.fromisoformat(usage_date())
    first_day = today - timedelta(days=days - 1)
    start = first_day.isoformat()
    end = today.isoformat()
    conn = connect_readonly(path)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            WITH task_daily AS (
                SELECT
                    key_id,
                    substr(datetime(created_at, 'unixepoch', '+8 hours'), 1, 10)
                        AS date,
                    SUM(CASE WHEN status = 'done' THEN 1 ELSE 0 END)
                        AS task_ok,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END)
                        AS task_fail,
                    AVG(CASE
                        WHEN status = 'done' AND finished_at IS NOT NULL
                        THEN finished_at - created_at
                    END) AS avg_elapsed
                FROM tasks
                WHERE created_at >= ?
                GROUP BY key_id,
                    substr(datetime(created_at, 'unixepoch', '+8 hours'), 1, 10)
            ),
            source_days AS (
                SELECT key_id, date FROM usage_daily
                WHERE date BETWEEN ? AND ?
                UNION
                SELECT key_id, date FROM task_daily
                WHERE date BETWEEN ? AND ?
            )
            SELECT
                d.key_id, d.date,
                COALESCE(u.ok_count, td.task_ok, 0) AS ok_count,
                COALESCE(u.fail_count, td.task_fail, 0) AS fail_count,
                COALESCE(u.img_count, 0) AS img_count,
                td.avg_elapsed
            FROM source_days d
            LEFT JOIN usage_daily u
                ON u.key_id = d.key_id AND u.date = d.date
            LEFT JOIN task_daily td
                ON td.key_id = d.key_id AND td.date = d.date
            ORDER BY d.date DESC, d.key_id
            """,
            (
                datetime.combine(first_day, datetime.min.time(), tzinfo=SHANGHAI_TZ).timestamp(),
                start,
                end,
                start,
                end,
            ),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def get_usage(path: str | Path, *, key_id: str, date: str | None = None) -> dict:
    usage_day = _validated_date(date) if date else usage_date()
    conn = connect(path)
    try:
        row = conn.execute(
            "SELECT key_id, date, ok_count, fail_count, img_count "
            "FROM usage_daily WHERE key_id = ? AND date = ?",
            (key_id, usage_day),
        ).fetchone()
        if row is not None:
            return dict(row)
        return {
            "key_id": key_id,
            "date": usage_day,
            "ok_count": 0,
            "fail_count": 0,
            "img_count": 0,
        }
    finally:
        conn.close()


def recover_interrupted_tasks(
    path: str | Path,
    *,
    reason: str = "服务重启，请重新提交",
    finished_at: float | None = None,
) -> int:
    """Fail queued/running tasks left by a previous service process."""
    finished = time.time() if finished_at is None else float(finished_at)
    usage_day = usage_date(finished)
    conn = connect(path)
    try:
        with write_transaction(conn):
            rows = conn.execute(
                "SELECT id, key_id FROM tasks "
                "WHERE status IN ('queued', 'running') ORDER BY created_at"
            ).fetchall()
            if not rows:
                return 0
            conn.execute(
                """
                UPDATE tasks
                SET status = 'failed', finished_at = ?,
                    error_code = 'SERVICE_RESTART', reason = ?, stage = 'failed',
                    failure_stage = 'service_restart'
                WHERE status IN ('queued', 'running')
                """,
                (finished, _short_text(reason)),
            )
            by_key: dict[str, int] = {}
            for row in rows:
                by_key[row["key_id"]] = by_key.get(row["key_id"], 0) + 1
            for key_id, count in by_key.items():
                _record_usage(
                    conn,
                    key_id=key_id,
                    date=usage_day,
                    fail_delta=count,
                )
            return len(rows)
    finally:
        conn.close()


def _record_usage(
    conn: sqlite3.Connection,
    *,
    key_id: str,
    date: str,
    ok_delta: int = 0,
    fail_delta: int = 0,
    img_delta: int = 0,
) -> None:
    key_id = str(key_id or "").strip()
    if not key_id:
        raise ValueError("key_id is required")
    ok_count = max(0, int(ok_delta))
    fail_count = max(0, int(fail_delta))
    img_count = max(0, int(img_delta))
    conn.execute(
        """
        INSERT INTO usage_daily (
            key_id, date, ok_count, fail_count, img_count
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(key_id, date) DO UPDATE SET
            ok_count = usage_daily.ok_count + excluded.ok_count,
            fail_count = usage_daily.fail_count + excluded.fail_count,
            img_count = usage_daily.img_count + excluded.img_count
        """,
        (key_id, date, ok_count, fail_count, img_count),
    )


def _validated_date(value: str) -> str:
    try:
        return date_type.fromisoformat(str(value)).isoformat()
    except ValueError as exc:
        raise ValueError("date must be YYYY-MM-DD") from exc


def _load_attempts(value) -> list[dict]:
    try:
        rows = json.loads(str(value or "[]"))
    except (TypeError, ValueError):
        return []
    return [row for row in rows if isinstance(row, dict)][-32:]


def _sanitize_attempt(record: Mapping) -> dict:
    allowed = (
        "attempt", "img_idx", "account_id", "stage", "ok",
        "error_class", "error_code", "error", "failure_stage", "elapsed_s", "ts",
        "ref_count", "ref_unique_count", "ref_source_bytes", "ref_upload_bytes",
        "ref_prepare_ms", "ref_fallback_count", "upload_wait_ms", "upload_control_ms",
        "upload_put_ms", "upload_confirm_ms", "upload_count", "upload_bytes",
        "render_wait_ms", "render_slot_index", "render_concurrency_limit",
    )
    result = {}
    for key in allowed:
        if key not in record:
            continue
        value = record.get(key)
        result[key] = _short_text(value)[:300] if isinstance(value, str) else value
    return result


def _short_text(value) -> str:
    return str(value or "")[:1000]
