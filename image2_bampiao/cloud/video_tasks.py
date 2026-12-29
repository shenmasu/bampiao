"""Muse 视频任务独立账本（video_tasks.db）与渠道状态计算。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import statistics
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from . import video_policy as policy
from . import video_storage as storage

BUSY_TIMEOUT_MS = 5000
LEASE_SECONDS = 120
SUBMIT_LEASE_SECONDS = 180
RETRIEVAL_LEASE_SECONDS = 240
WATCHDOG_SECONDS = 300
STALE_HEARTBEAT_SECONDS = 90
MAX_LEASE_RECLAIMS = 5
MAX_NOT_SENT = 3
MAX_REFETCH = 3
MAX_BUSY_RETRIES = 3  # 还没发出去就遇到上游繁忙，最多再排 3 次
MAX_FULL_SWITCHES = 12
MAX_PAGE_NOT_READY = 2
MAX_AUTH_REDIRECT = 5
MAX_PAGE_NOT_READY_ACCOUNT = 1
RELEASED_MANY_THRESHOLD = 20
RELEASED_MAX_ATTEMPTS = 60
MAX_ACCOUNT_ACTIVE = 2
MAX_GLOBAL_ACTIVE = 8
MAX_FETCH_GLOBAL = 2
MAX_RETRIEVAL_GLOBAL = 6
TICKER_INTERVAL_SECONDS = 5.0
DEFAULT_DAILY_SECONDS = 15
DEFAULT_CONCURRENCY_LIMIT = 2
WORKER_OFFLINE_SECONDS = 180
POOL_STALE_SECONDS = 600
REFETCH_DELAYS = (10, 120, 600)
FULL_WAIT_LIMIT = 24 * 3600
MAINTENANCE_WAIT_LIMIT = 6 * 3600
RESUME_ACCOUNT_GRACE = 1800
RESUME_WAIT_LIMIT = 6 * 3600
PARENT_RETRIEVAL_DEADLINE = 24 * 3600
REQUEUE_CLAIM_GRACE = 120
UPSTREAM_SUSPECT_WINDOW = 1800

# 内部调度状态机（对外 status 仍保持 queued/in_progress/completed/failed/cancelled）
DISPATCH_GENERATION_WAITING = "generation_waiting"
DISPATCH_RETRIEVAL_READY = "retrieval_ready"
DISPATCH_BLOCKED_PARENT = "blocked_parent"
DISPATCH_BLOCKED_ACCOUNT = "blocked_account"
DISPATCH_BLOCKED_LANE = "blocked_lane"
DISPATCH_IN_PROGRESS_GENERATION = "in_progress_generation"
DISPATCH_IN_PROGRESS_RETRIEVAL = "in_progress_retrieval"
DISPATCH_COMPLETED = "completed"
DISPATCH_FAILED = "failed"
DISPATCH_CANCELLED = "cancelled"
DISPATCH_STATES = (
    DISPATCH_GENERATION_WAITING,
    DISPATCH_RETRIEVAL_READY,
    DISPATCH_BLOCKED_PARENT,
    DISPATCH_BLOCKED_ACCOUNT,
    DISPATCH_BLOCKED_LANE,
    DISPATCH_IN_PROGRESS_GENERATION,
    DISPATCH_IN_PROGRESS_RETRIEVAL,
    DISPATCH_COMPLETED,
    DISPATCH_FAILED,
    DISPATCH_CANCELLED,
)
BLOCKED_DISPATCH_STATES = (
    DISPATCH_BLOCKED_PARENT,
    DISPATCH_BLOCKED_ACCOUNT,
    DISPATCH_BLOCKED_LANE,
)
ADMIN_ACTION_WHITELIST = frozenset({
    "reassign_account",
    "requeue_retrieval",
    "clear_lease",
    "cancel",
    "kick_worker",
    "wake_parent",
})

# 这些状态的号不能再用：要人处理，或者被停用。
ACCOUNT_BLOCKED = ("challenge", "relogin", "paused", "disabled")
FETCH_REASONS = ("fetch_failed", "viewer_timeout", "verify_failed", "upload_failed")
# 任务终态错误码：把 Worker/上游原因收敛成用户能行动的中文提示，未知原因仍落 generation_failed。
FAILURE_CODES = {
    "rate_limited_7d": "upstream_full",
    "auth_redirect": "account_unavailable",
    "page_not_ready": "account_unavailable",
    "relogin": "account_unavailable",
    "challenge": "account_unavailable",
    "region_blocked": "region_blocked",
    "not_sent": "not_sent",
}
NODE_QUARANTINE_SECONDS = 6 * 3600
# Worker 在发送前就撞上本机/出口网络或 TLS 层异常（例如 SSLError 握手被断），这是网络抖动而非上游改版，
# 不能计入渠道级上游故障判定（否则三次换号重试就会把全渠道锁进 30 分钟 maintenance）。
_LOCAL_TRANSPORT_MARKERS = ("ssl", "timeout", "connect", "network", "proxy", "dns", "resolve")


def _is_local_transport_failure(message: str) -> bool:
    text = str(message or "").strip()
    if text.startswith("egress_transport:"):
        return True
    if not text.startswith("pre_send:"):
        return False
    kind = text[len("pre_send:"):].split(":", 1)[0].lower()
    return any(marker in kind for marker in _LOCAL_TRANSPORT_MARKERS)

WORK_KIND_GENERATION = "generation"
WORK_KIND_RETRIEVAL = "retrieval"
# 已经发出去、正在等回原对话取片的任务，库里是 queued，对外仍是“正在取回视频”。
RESUME_SQL = "submitted_at IS NOT NULL AND submitted_at>0"
PARENT_THREAD_SQL = (
    "(mode='remix' OR (mode='edit' AND parent_id IS NOT NULL) OR (mode='extend' AND extend_strategy='thread'))"
)
PARENT_THREAD_JOIN_SQL = (
    "(j.mode='remix' OR (j.mode='edit' AND j.parent_id IS NOT NULL) OR (j.mode='extend' AND j.extend_strategy='thread'))"
)
ADVANCED_VIDEO_MODES = frozenset({"fl2v", "ref2v", "extend", "edit"})
MIN_ADVANCED_WORKER_VERSION = (1, 0, 24)


def _parse_version_tuple(version: str | None) -> tuple[int, int, int]:
    parts = re.findall(r"\d+", str(version or ""))
    nums = [int(x) for x in parts[:3]]
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def _worker_supports_job(worker_version: str | None, job: dict) -> bool:
    """新模式（首尾帧/多参考/延长/编辑）只派给 >=1.0.24 的 Worker，防止旧 Worker 静默当纯文生跑。"""
    if str(job.get("mode") or "") not in ADVANCED_VIDEO_MODES:
        return True
    return _parse_version_tuple(worker_version) >= MIN_ADVANCED_WORKER_VERSION


def _uses_parent_thread(job: dict) -> bool:
    mode = str(job.get("mode") or "")
    if mode == "remix":
        return True
    if mode == "edit":
        return bool(job.get("parent_id"))
    if mode == "extend":
        return str(job.get("extend_strategy") or "") == "thread"
    return False


_VIDEO_JOBS_DDL = """CREATE TABLE IF NOT EXISTS video_jobs (id TEXT PRIMARY KEY,key_id TEXT NOT NULL,owner_id TEXT NOT NULL,source TEXT NOT NULL CHECK(source IN ('web','api')),provider TEXT NOT NULL DEFAULT 'muse',provider_ref TEXT NOT NULL DEFAULT '',mode TEXT NOT NULL CHECK(mode IN ('t2v','i2v','fl2v','ref2v','remix','extend','edit')),prompt TEXT NOT NULL,prompt_sha256 TEXT NOT NULL,ratio TEXT NOT NULL CHECK(ratio IN ('16:9','9:16','4:3','3:4','1:1','21:9')),seconds INTEGER NOT NULL CHECK(seconds>=4 AND seconds<=30),parent_id TEXT,root_id TEXT,extend_strategy TEXT NOT NULL DEFAULT '',style_anchor TEXT NOT NULL DEFAULT '',camera_motion TEXT NOT NULL DEFAULT '',audio_prompt TEXT NOT NULL DEFAULT '',status TEXT NOT NULL CHECK(status IN ('queued','in_progress','completed','failed','cancelled')),stage TEXT NOT NULL DEFAULT 'queued',attempt INTEGER NOT NULL DEFAULT 0,lease_id TEXT,lease_until INTEGER,lease_reclaim_count INTEGER NOT NULL DEFAULT 0,refetch_count INTEGER NOT NULL DEFAULT 0,not_sent_count INTEGER NOT NULL DEFAULT 0,cancel_requested INTEGER NOT NULL DEFAULT 0,error_code TEXT NOT NULL DEFAULT '',error_message TEXT NOT NULL DEFAULT '',account_ref TEXT NOT NULL DEFAULT '',thread_ref TEXT NOT NULL DEFAULT '',submitted_at INTEGER,upstream_receipt_at INTEGER NOT NULL DEFAULT 0,created_at INTEGER NOT NULL,started_at INTEGER,completed_at INTEGER,failed_at INTEGER,expires_at INTEGER,width INTEGER,height INTEGER,duration REAL,bytes INTEGER,sha256 TEXT NOT NULL DEFAULT '',has_c2pa INTEGER NOT NULL DEFAULT 0,upstream_spent INTEGER NOT NULL DEFAULT 0,user_charged INTEGER NOT NULL DEFAULT 0,user_bubble_count INTEGER,attachment_count INTEGER,retry_count NOT NULL DEFAULT 0,not_before INTEGER NOT NULL DEFAULT 0,claimed_by TEXT NOT NULL DEFAULT '',dispatch_state TEXT NOT NULL DEFAULT '',blocked_reason TEXT NOT NULL DEFAULT '',blocked_since INTEGER NOT NULL DEFAULT 0,blocked_reason_since INTEGER NOT NULL DEFAULT 0,next_eligible_at INTEGER NOT NULL DEFAULT 0,last_progress_at INTEGER NOT NULL DEFAULT 0,watchdog_deadline INTEGER NOT NULL DEFAULT 0,state_version INTEGER NOT NULL DEFAULT 1,queue_snapshot_id TEXT NOT NULL DEFAULT '',fencing_token INTEGER NOT NULL DEFAULT 0,claim_kind TEXT NOT NULL DEFAULT '',claim_epoch INTEGER NOT NULL DEFAULT 0,lease_claimed_at INTEGER NOT NULL DEFAULT 0,requeued_at INTEGER NOT NULL DEFAULT 0,deleted_at INTEGER,submission_id TEXT,idempotency_key TEXT,request_fingerprint TEXT NOT NULL DEFAULT '',asset_id TEXT NOT NULL DEFAULT '',work_kind TEXT NOT NULL DEFAULT 'generation',cold_archive_ref TEXT NOT NULL DEFAULT '',cold_archived_at REAL,cold_thumb_path TEXT NOT NULL DEFAULT '',cold_purged_at REAL,UNIQUE(key_id,id))"""

_VIDEO_JOBS_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_video_jobs_owner ON video_jobs(owner_id,created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_video_jobs_queue ON video_jobs(status,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_video_jobs_lease ON video_jobs(status,lease_until)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_video_jobs_submission ON video_jobs(key_id,submission_id) WHERE submission_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_video_jobs_idem ON video_jobs(key_id,idempotency_key) WHERE idempotency_key IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_video_jobs_fingerprint ON video_jobs(key_id,request_fingerprint,created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_video_jobs_dispatch ON video_jobs(dispatch_state,status,created_at)",
)

_VIDEO_ASSETS_DDL = """CREATE TABLE IF NOT EXISTS video_assets (job_id TEXT NOT NULL REFERENCES video_jobs(id) ON DELETE CASCADE,kind TEXT NOT NULL CHECK(kind IN ('video','preview','thumbnail','last_frame')),path TEXT NOT NULL,bytes INTEGER NOT NULL,sha256 TEXT NOT NULL,width INTEGER,height INTEGER,duration REAL,is_cleaned INTEGER NOT NULL DEFAULT 0,created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,PRIMARY KEY(job_id,kind))"""

DDL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS video_jobs (id TEXT PRIMARY KEY,key_id TEXT NOT NULL,owner_id TEXT NOT NULL,source TEXT NOT NULL CHECK(source IN ('web','api')),provider TEXT NOT NULL DEFAULT 'muse',provider_ref TEXT NOT NULL DEFAULT '',mode TEXT NOT NULL CHECK(mode IN ('t2v','i2v','fl2v','ref2v','remix','extend','edit')),prompt TEXT NOT NULL,prompt_sha256 TEXT NOT NULL,ratio TEXT NOT NULL CHECK(ratio IN ('16:9','9:16','4:3','3:4','1:1','21:9')),seconds INTEGER NOT NULL CHECK(seconds>=4 AND seconds<=30),parent_id TEXT,root_id TEXT,extend_strategy TEXT NOT NULL DEFAULT '',status TEXT NOT NULL CHECK(status IN ('queued','in_progress','completed','failed','cancelled')),stage TEXT NOT NULL DEFAULT 'queued',attempt INTEGER NOT NULL DEFAULT 0,lease_id TEXT,lease_until INTEGER,lease_reclaim_count INTEGER NOT NULL DEFAULT 0,refetch_count INTEGER NOT NULL DEFAULT 0,not_sent_count INTEGER NOT NULL DEFAULT 0,cancel_requested INTEGER NOT NULL DEFAULT 0,error_code TEXT NOT NULL DEFAULT '',error_message TEXT NOT NULL DEFAULT '',account_ref TEXT NOT NULL DEFAULT '',thread_ref TEXT NOT NULL DEFAULT '',submitted_at INTEGER,created_at INTEGER NOT NULL,started_at INTEGER,completed_at INTEGER,failed_at INTEGER,expires_at INTEGER,width INTEGER,height INTEGER,duration REAL,bytes INTEGER,sha256 TEXT NOT NULL DEFAULT '',has_c2pa INTEGER NOT NULL DEFAULT 0,upstream_spent INTEGER NOT NULL DEFAULT 0,user_charged INTEGER NOT NULL DEFAULT 0,user_bubble_count INTEGER,attachment_count INTEGER,retry_count INTEGER NOT NULL DEFAULT 0,not_before INTEGER NOT NULL DEFAULT 0,claimed_by TEXT NOT NULL DEFAULT '',deleted_at INTEGER,submission_id TEXT,idempotency_key TEXT,request_fingerprint TEXT NOT NULL DEFAULT '',asset_id TEXT NOT NULL DEFAULT '',work_kind TEXT NOT NULL DEFAULT 'generation',cold_archive_ref TEXT NOT NULL DEFAULT '',cold_archived_at REAL,cold_thumb_path TEXT NOT NULL DEFAULT '',cold_purged_at REAL,UNIQUE(key_id,id));
CREATE INDEX IF NOT EXISTS idx_video_jobs_owner ON video_jobs(owner_id,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_video_jobs_queue ON video_jobs(status,created_at);
CREATE INDEX IF NOT EXISTS idx_video_jobs_lease ON video_jobs(status,lease_until);
CREATE UNIQUE INDEX IF NOT EXISTS idx_video_jobs_submission ON video_jobs(key_id,submission_id) WHERE submission_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_video_jobs_idem ON video_jobs(key_id,idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_video_jobs_fingerprint ON video_jobs(key_id,request_fingerprint,created_at DESC);
CREATE TABLE IF NOT EXISTS video_inputs (job_id TEXT NOT NULL REFERENCES video_jobs(id) ON DELETE CASCADE,idx INTEGER NOT NULL,role TEXT NOT NULL DEFAULT 'first_frame',kind TEXT NOT NULL DEFAULT 'image',mime TEXT NOT NULL DEFAULT 'image/jpeg',filename TEXT NOT NULL DEFAULT '',ext TEXT NOT NULL DEFAULT '.jpg',path TEXT NOT NULL,sha256 TEXT NOT NULL,width INTEGER,height INTEGER,bytes INTEGER,expires_at INTEGER NOT NULL,PRIMARY KEY(job_id,idx));
CREATE TABLE IF NOT EXISTS video_assets (job_id TEXT NOT NULL REFERENCES video_jobs(id) ON DELETE CASCADE,kind TEXT NOT NULL CHECK(kind IN ('video','preview','thumbnail','last_frame')),path TEXT NOT NULL,bytes INTEGER NOT NULL,sha256 TEXT NOT NULL,width INTEGER,height INTEGER,duration REAL,is_cleaned INTEGER NOT NULL DEFAULT 0,created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,PRIMARY KEY(job_id,kind));
CREATE TABLE IF NOT EXISTS video_allowlist (owner_id TEXT PRIMARY KEY,daily_seconds INTEGER NOT NULL DEFAULT 15,concurrency_limit INTEGER NOT NULL DEFAULT 2,enabled INTEGER NOT NULL DEFAULT 1,note TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS video_pool (account_ref TEXT PRIMARY KEY,provider TEXT NOT NULL DEFAULT 'muse',email TEXT NOT NULL DEFAULT '',status TEXT NOT NULL,egress TEXT NOT NULL DEFAULT '',week_quota REAL,extra_quota TEXT NOT NULL DEFAULT '',seven_day_count INTEGER NOT NULL DEFAULT 0,estimated_limit INTEGER NOT NULL DEFAULT 0,full_until INTEGER,session_expires INTEGER,renewable INTEGER NOT NULL DEFAULT 0,last_success INTEGER,last_error TEXT NOT NULL DEFAULT '',updated_at INTEGER NOT NULL,worker_id TEXT NOT NULL DEFAULT '',slot INTEGER NOT NULL DEFAULT -1,node TEXT NOT NULL DEFAULT '',remaining_seconds REAL);
CREATE TABLE IF NOT EXISTS video_workers (worker_id TEXT PRIMARY KEY,version TEXT NOT NULL,last_heartbeat INTEGER NOT NULL,free_slots INTEGER NOT NULL DEFAULT 0,max_slots INTEGER NOT NULL DEFAULT 0,egress_ok INTEGER NOT NULL DEFAULT 1,updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS video_slots (worker_id TEXT NOT NULL,slot INTEGER NOT NULL,node TEXT NOT NULL DEFAULT '',country TEXT NOT NULL DEFAULT '',status TEXT NOT NULL DEFAULT 'unknown',bad_until INTEGER NOT NULL DEFAULT 0,last_error TEXT NOT NULL DEFAULT '',free INTEGER NOT NULL DEFAULT 0,updated_at INTEGER NOT NULL,PRIMARY KEY(worker_id,slot));
CREATE TABLE IF NOT EXISTS video_events (id INTEGER PRIMARY KEY AUTOINCREMENT,job_id TEXT,event TEXT NOT NULL,detail TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_video_events_job ON video_events(job_id,created_at);
CREATE TABLE IF NOT EXISTS video_commands (id TEXT PRIMARY KEY,action TEXT NOT NULL,account_ref TEXT NOT NULL DEFAULT '',payload TEXT NOT NULL DEFAULT '',status TEXT NOT NULL CHECK(status IN ('pending','sent','acked')),result TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL,acked_at INTEGER);
CREATE TABLE IF NOT EXISTS video_settings (key TEXT PRIMARY KEY,value TEXT NOT NULL DEFAULT '',updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS video_admin_audit (audit_id TEXT PRIMARY KEY,operation_id TEXT NOT NULL,actor_id TEXT NOT NULL DEFAULT '',actor_role TEXT NOT NULL DEFAULT '',source TEXT NOT NULL DEFAULT '',action TEXT NOT NULL,job_id TEXT NOT NULL DEFAULT '',before_state TEXT NOT NULL DEFAULT '',after_state TEXT NOT NULL DEFAULT '',reason_code TEXT NOT NULL DEFAULT '',note TEXT NOT NULL DEFAULT '',payload_hash TEXT NOT NULL DEFAULT '',result_code TEXT NOT NULL DEFAULT '',correlation_id TEXT NOT NULL DEFAULT '',result_json TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS idx_video_admin_audit_op ON video_admin_audit(operation_id);
"""

_STATE_LOCK = threading.RLock()
_CHANNEL_DEBOUNCE: dict[str, dict] = {}
_INIT_LOCK = threading.Lock()
_INITIALIZED: set[str] = set()


def database_path(cfg) -> Path:
    return Path(cfg.state_dir) / "video_tasks.db"


def connect(path: str | Path) -> sqlite3.Connection:
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(db_path.parent, 0o700)
    except OSError:
        pass
    conn = sqlite3.connect(str(db_path), timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=%d" % BUSY_TIMEOUT_MS)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _rebuild_table_if_needed(conn: sqlite3.Connection) -> None:
    """放宽旧库上的 CHECK 约束（mode / ratio / seconds / asset kind），原地保留所有数据。"""
    jobs_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='video_jobs'"
    ).fetchone()
    assets_sql_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='video_assets'"
    ).fetchone()
    jobs_sql = str(jobs_sql_row[0] or "") if jobs_sql_row else ""
    assets_sql = str(assets_sql_row[0] or "") if assets_sql_row else ""
    need_jobs = bool(
        jobs_sql
        and ("fl2v" not in jobs_sql or "21:9" not in jobs_sql or "seconds>=4" not in jobs_sql)
    )
    need_assets = bool(assets_sql and "last_frame" not in assets_sql)
    if not need_jobs and not need_assets:
        return
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        with _immediate(conn):
            if need_jobs:
                existing_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(video_jobs)").fetchall()
                }
                conn.execute(
                    _VIDEO_JOBS_DDL.replace(
                        "CREATE TABLE IF NOT EXISTS video_jobs ",
                        "CREATE TABLE video_jobs_v2 ",
                        1,
                    )
                )
                target_cols = [
                    row[1] for row in conn.execute("PRAGMA table_info(video_jobs_v2)").fetchall()
                ]
                common = [col for col in target_cols if col in existing_cols]
                col_list = ",".join(common)
                conn.execute(
                    f"INSERT INTO video_jobs_v2({col_list}) SELECT {col_list} FROM video_jobs"
                )
                conn.execute("DROP TABLE video_jobs")
                conn.execute("ALTER TABLE video_jobs_v2 RENAME TO video_jobs")
                for idx_sql in _VIDEO_JOBS_INDEXES:
                    conn.execute(idx_sql)
            if need_assets:
                existing_cols = {
                    row[1] for row in conn.execute("PRAGMA table_info(video_assets)").fetchall()
                }
                conn.execute(
                    _VIDEO_ASSETS_DDL.replace(
                        "CREATE TABLE IF NOT EXISTS video_assets ",
                        "CREATE TABLE video_assets_v2 ",
                        1,
                    )
                )
                target_cols = [
                    row[1] for row in conn.execute("PRAGMA table_info(video_assets_v2)").fetchall()
                ]
                common = [col for col in target_cols if col in existing_cols]
                col_list = ",".join(common)
                conn.execute(
                    f"INSERT INTO video_assets_v2({col_list}) SELECT {col_list} FROM video_assets"
                )
                conn.execute("DROP TABLE video_assets")
                conn.execute("ALTER TABLE video_assets_v2 RENAME TO video_assets")
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def initialize(path: str | Path) -> None:
    """建表。同一进程里同一个库只做一次，认领轮询不用每次都跑一遍 DDL。"""
    key = str(Path(path).resolve())
    with _INIT_LOCK:
        if key in _INITIALIZED and Path(path).exists():
            return
        conn = connect(path)
        try:
            with _immediate(conn):
                for statement in DDL.split(";"):
                    if statement.strip() and not statement.strip().upper().startswith("PRAGMA"):
                        conn.execute(statement)
                _migrate(conn)
            _rebuild_table_if_needed(conn)
        finally:
            conn.close()
        _INITIALIZED.add(key)


def _migrate(conn: sqlite3.Connection) -> None:
    """旧库只补列不重建；已有视频行一条不丢。"""
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(video_jobs)").fetchall()
    }
    if "asset_id" not in columns:
        conn.execute(
            "ALTER TABLE video_jobs ADD COLUMN asset_id TEXT NOT NULL DEFAULT ''"
        )
    if "work_kind" not in columns:
        conn.execute(
            "ALTER TABLE video_jobs ADD COLUMN work_kind TEXT NOT NULL DEFAULT 'generation'"
        )
    if "extend_strategy" not in columns:
        conn.execute(
            "ALTER TABLE video_jobs ADD COLUMN extend_strategy TEXT NOT NULL DEFAULT ''"
        )
    for col in ("style_anchor", "camera_motion", "audio_prompt"):
        if col not in columns:
            conn.execute(
                "ALTER TABLE video_jobs ADD COLUMN %s TEXT NOT NULL DEFAULT ''" % col
            )
    for name, ddl in (
        ("upstream_receipt_at", "INTEGER NOT NULL DEFAULT 0"),
        ("dispatch_state", "TEXT NOT NULL DEFAULT ''"),
        ("blocked_reason", "TEXT NOT NULL DEFAULT ''"),
        ("blocked_since", "INTEGER NOT NULL DEFAULT 0"),
        ("blocked_reason_since", "INTEGER NOT NULL DEFAULT 0"),
        ("next_eligible_at", "INTEGER NOT NULL DEFAULT 0"),
        ("last_progress_at", "INTEGER NOT NULL DEFAULT 0"),
        ("watchdog_deadline", "INTEGER NOT NULL DEFAULT 0"),
        ("state_version", "INTEGER NOT NULL DEFAULT 1"),
        ("queue_snapshot_id", "TEXT NOT NULL DEFAULT ''"),
        ("fencing_token", "INTEGER NOT NULL DEFAULT 0"),
        ("claim_kind", "TEXT NOT NULL DEFAULT ''"),
        ("claim_epoch", "INTEGER NOT NULL DEFAULT 0"),
        ("lease_claimed_at", "INTEGER NOT NULL DEFAULT 0"),
        ("requeued_at", "INTEGER NOT NULL DEFAULT 0"),
        ("cold_archive_ref", "TEXT NOT NULL DEFAULT ''"),
        ("cold_archived_at", "REAL"),
        ("cold_thumb_path", "TEXT NOT NULL DEFAULT ''"),
        ("cold_purged_at", "REAL"),
    ):
        if name not in columns:
            conn.execute("ALTER TABLE video_jobs ADD COLUMN %s %s" % (name, ddl))
    conn.execute(
        "UPDATE video_jobs SET upstream_receipt_at=COALESCE(submitted_at,0) "
        "WHERE COALESCE(submitted_at,0)>0 AND COALESCE(upstream_receipt_at,0)=0"
    )
    conn.execute(
        "UPDATE video_jobs SET work_kind='retrieval' WHERE COALESCE(submitted_at,0)>0"
    )
    conn.execute(
        "UPDATE video_jobs SET claim_kind=CASE WHEN COALESCE(submitted_at,0)>0 "
        "OR (" + PARENT_THREAD_SQL + ") THEN 'retrieval' ELSE 'generation' END "
        "WHERE dispatch_state='' AND status IN ('queued','in_progress')"
    )
    conn.execute(
        "UPDATE video_jobs SET dispatch_state=CASE "
        "WHEN status='queued' THEN CASE WHEN COALESCE(submitted_at,0)>0 OR (" + PARENT_THREAD_SQL + ") "
        "THEN 'retrieval_ready' ELSE 'generation_waiting' END "
        "WHEN status='in_progress' THEN CASE WHEN COALESCE(submitted_at,0)>0 "
        "OR (" + PARENT_THREAD_SQL + ") THEN 'in_progress_retrieval' ELSE 'in_progress_generation' END "
        "WHEN status='completed' THEN 'completed' WHEN status='failed' THEN 'failed' "
        "WHEN status='cancelled' THEN 'cancelled' ELSE dispatch_state END "
        "WHERE dispatch_state=''"
    )
    conn.execute(
        "UPDATE video_jobs SET state_version=MAX(1,COALESCE(state_version,1)) WHERE state_version IS NULL OR state_version<1"
    )
    conn.execute(
        "UPDATE video_jobs SET blocked_reason_since=COALESCE(blocked_since,0) WHERE COALESCE(blocked_reason_since,0)=0 AND COALESCE(blocked_since,0)>0"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_video_jobs_dispatch ON video_jobs(dispatch_state,status,created_at)"
    )
    worker_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(video_workers)").fetchall()
    }
    for name, ddl in (
        ("hatch_connections_active", "INTEGER NOT NULL DEFAULT 0"),
        ("playwright_contexts_active", "INTEGER NOT NULL DEFAULT 0"),
        ("memory_rss_bytes", "INTEGER NOT NULL DEFAULT 0"),
        ("memory_limit_bytes", "INTEGER NOT NULL DEFAULT 0"),
        ("pin_lanes_total", "INTEGER NOT NULL DEFAULT 0"),
        ("pin_lanes_free", "INTEGER NOT NULL DEFAULT 0"),
        ("max_global", "INTEGER NOT NULL DEFAULT 0"),
        ("max_retrieval_global", "INTEGER NOT NULL DEFAULT 0"),
        ("pool_revision", "INTEGER NOT NULL DEFAULT 0"),
        ("capacity_epoch", "INTEGER NOT NULL DEFAULT 0"),
        ("drain_epoch", "INTEGER NOT NULL DEFAULT 0"),
        ("memory_level", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in worker_columns:
            conn.execute("ALTER TABLE video_workers ADD COLUMN %s %s" % (name, ddl))
    input_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(video_inputs)").fetchall()
    }
    for name, ddl in (
        ("role", "TEXT NOT NULL DEFAULT 'first_frame'"),
        ("kind", "TEXT NOT NULL DEFAULT 'image'"),
        ("mime", "TEXT NOT NULL DEFAULT 'image/jpeg'"),
        ("filename", "TEXT NOT NULL DEFAULT ''"),
        ("ext", "TEXT NOT NULL DEFAULT '.jpg'"),
    ):
        if name not in input_columns:
            conn.execute("ALTER TABLE video_inputs ADD COLUMN %s %s" % (name, ddl))
    pool_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(video_pool)").fetchall()
    }
    if "email" not in pool_columns:
        conn.execute(
            "ALTER TABLE video_pool ADD COLUMN email TEXT NOT NULL DEFAULT ''"
        )
    for name, ddl in (
        ("worker_id", "TEXT NOT NULL DEFAULT ''"),
        ("slot", "INTEGER NOT NULL DEFAULT -1"),
        ("node", "TEXT NOT NULL DEFAULT ''"),
        ("remaining_seconds", "REAL"),
    ):
        if name not in pool_columns:
            conn.execute("ALTER TABLE video_pool ADD COLUMN %s %s" % (name, ddl))


@contextmanager
def _open(cfg, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    db = database_path(cfg)
    initialize(db)
    conn = connect(db)
    try:
        if write:
            with _immediate(conn):
                yield conn
        else:
            yield conn
    finally:
        conn.close()


@contextmanager
def _immediate(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _row(row) -> dict | None:
    return dict(row) if row is not None else None


def _get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM video_settings WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row is not None else default


def _set_setting(conn: sqlite3.Connection, key: str, value: str, now: int) -> None:
    conn.execute(
        "INSERT INTO video_settings(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
        (key, str(value), int(now)),
    )


def set_setting(cfg, key: str, value: str) -> None:
    with _open(cfg, write=True) as conn:
        _set_setting(conn, key, str(value), int(time.time()))


def set_channel_override(cfg, override: str, eta: str = "") -> None:
    """管理台切渠道。切回自动就当人工确认上游没事了，清掉疑似改版的判断，不用再等 30 分钟试跑。"""
    if override not in ("none", "maintenance", "off"):
        raise ValueError("通道状态无效")
    now = int(time.time())
    with _open(cfg, write=True) as conn:
        _set_setting(conn, "channel_override", override, now)
        _set_setting(conn, "maintenance_eta", str(eta or "") if override == "maintenance" else "", now)
        if override == "none":
            _set_setting(conn, "upstream_clear_at", str(now), now)
            _set_setting(conn, "channel_state", "open", now)
            _set_setting(conn, "channel_state_since", str(now), now)
        _refresh_queue_states(conn, now, bump=True)
        _bump_snapshot(conn, now)


def get_setting(cfg, key: str, default: str = "") -> str:
    with _open(cfg) as conn:
        return _get_setting(conn, key, default)


def get_allowlist(cfg, owner_id: str) -> dict | None:
    with _open(cfg) as conn:
        return _row(conn.execute(
            "SELECT * FROM video_allowlist WHERE owner_id=?", (str(owner_id),)
        ).fetchone())


def list_allowlist(cfg) -> list[dict]:
    with _open(cfg) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM video_allowlist ORDER BY created_at").fetchall()]


def upsert_allowlist(cfg, owner_id: str, *, daily_seconds: int | None = None,
                     concurrency_limit: int | None = None, enabled: bool | None = None,
                     note: str | None = None) -> dict:
    now = int(time.time())
    with _open(cfg, write=True) as conn:
        current = _row(conn.execute(
            "SELECT * FROM video_allowlist WHERE owner_id=?", (owner_id,)
        ).fetchone()) or {
            "owner_id": owner_id, "daily_seconds": DEFAULT_DAILY_SECONDS,
            "concurrency_limit": 2, "enabled": 1, "note": "", "created_at": now,
        }
        if daily_seconds is not None:
            current["daily_seconds"] = max(0, int(daily_seconds))
        if concurrency_limit is not None:
            current["concurrency_limit"] = max(0, int(concurrency_limit))
        if enabled is not None:
            current["enabled"] = 1 if enabled else 0
        if note is not None:
            current["note"] = str(note)
        current["updated_at"] = now
        conn.execute(
            "INSERT INTO video_allowlist(owner_id,daily_seconds,concurrency_limit,enabled,note,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner_id) DO UPDATE SET "
            "daily_seconds=excluded.daily_seconds,concurrency_limit=excluded.concurrency_limit,"
            "enabled=excluded.enabled,note=excluded.note,updated_at=excluded.updated_at",
            (owner_id, current["daily_seconds"], current["concurrency_limit"],
             current["enabled"], current["note"], current["created_at"], now),
        )
        return current


def _usage_seconds(conn: sqlite3.Connection, owner_id: str, now: float) -> dict:
    """这个人今日已完成与在途的视频秒数。按人算，同一个人的多把密钥共用一份额度。

    删除的任务也算在内，不然删掉成片就能把额度刷回来；点了停止的不算在途。
    """
    start, end = policy.usage_day_bounds(now)
    row = conn.execute(
        "SELECT "
        "SUM(CASE WHEN status='completed' AND user_charged=1 AND COALESCE(completed_at,created_at)>=? AND COALESCE(completed_at,created_at)<? THEN seconds ELSE 0 END) AS used, "
        "SUM(CASE WHEN status IN ('queued','in_progress') AND cancel_requested=0 THEN seconds ELSE 0 END) AS in_flight "
        "FROM video_jobs WHERE owner_id=?",
        (start, end, str(owner_id)),
    ).fetchone()
    return {"used": int(row["used"] or 0), "in_flight": int(row["in_flight"] or 0)}


def quota_snapshot(cfg, owner_id: str, limit: int = 0, now: float | None = None) -> dict:
    current = time.time() if now is None else float(now)
    limit = max(0, int(limit or 0))
    with _open(cfg) as conn:
        usage = _usage_seconds(conn, str(owner_id), current)
    return {
        "unit": "seconds",
        "used": usage["used"],
        "in_flight": usage["in_flight"],
        "limit": limit,
        "remaining": max(0, limit - usage["used"] - usage["in_flight"]) if limit > 0 else None,
        "resets_at": policy.usage_day_bounds(current)[1],
    }


def _event(conn: sqlite3.Connection, job_id: str | None, event: str, detail: str = "", now: int | None = None) -> None:
    conn.execute(
        "INSERT INTO video_events(job_id,event,detail,created_at) VALUES(?,?,?,?)",
        (job_id, event, str(detail), int(time.time() if now is None else now)),
    )


def _job_by_id(conn: sqlite3.Connection, job_id: str) -> dict | None:
    return _row(conn.execute("SELECT * FROM video_jobs WHERE id=?", (job_id,)).fetchone())


class VideoTaskError(RuntimeError):
    def __init__(
        self,
        status: int,
        code: str,
        message: str = "",
        *,
        retry_after: int | None = None,
        extra: dict | None = None,
    ):
        self.status = int(status)
        self.code = str(code)
        self.message = message
        self.retry_after = retry_after
        self.extra = dict(extra or {})
        super().__init__(message or code)


def new_job_id() -> str:
    return "vid_" + secrets.token_hex(6)


def _existing_submission(conn: sqlite3.Connection, key_id: str, submission_id: str | None,
                         idempotency_key: str | None, fingerprint: str, now: int) -> dict | None:
    for column, value in (("submission_id", submission_id), ("idempotency_key", idempotency_key)):
        if value is None:
            continue
        existing = _row(conn.execute(
            "SELECT * FROM video_jobs WHERE key_id=? AND %s=?" % column, (key_id, value)
        ).fetchone())
        if existing:
            saved = existing.get("request_fingerprint")
            if saved and fingerprint and saved != fingerprint:
                raise VideoTaskError(409, "idempotency_conflict", "同一幂等键对应不同请求")
            return existing
    if submission_id is None and idempotency_key is None and fingerprint:
        return _row(conn.execute(
            "SELECT * FROM video_jobs WHERE key_id=? AND request_fingerprint=? AND created_at>=? "
            "AND status IN ('queued','in_progress','completed') AND cancel_requested=0 AND deleted_at IS NULL "
            "ORDER BY created_at DESC LIMIT 1",
            (key_id, fingerprint, now - 60),
        ).fetchone())
    return None


def find_submission(cfg, *, key_id: str, submission_id: str | None, idempotency_key: str | None,
                    request_fingerprint: str) -> dict | None:
    """这次提交以前受理过就返回原任务。"""
    with _open(cfg) as conn:
        return _existing_submission(conn, key_id, submission_id, idempotency_key, request_fingerprint, int(time.time()))


def create_job(cfg, *, key_id: str, owner_id: str, source: str, prompt: str,
               ratio: str, seconds: int, mode: str, parent_id: str | None = None,
               root_id: str | None = None, extend_strategy: str = "",
               style_anchor: str = "", camera_motion: str = "", audio_prompt: str = "",
               submission_id: str | None = None,
               idempotency_key: str | None = None, request_fingerprint: str = "",
               job_id: str | None = None, input_meta: dict | None = None,
               inputs_meta: list[dict] | None = None,
               now: float | None = None, video_allowed: bool | None = None,
               allow_daily_seconds: int | None = None) -> tuple[dict, bool]:
    """受理一单。附件先落盘、再连同登记信息一起入库，任务一出现就带着附件，不会被提前认领走。"""
    current = time.time() if now is None else float(now)
    now_i = int(current)
    with _open(cfg, write=True) as conn:
        existing = _existing_submission(conn, key_id, submission_id, idempotency_key, request_fingerprint, now_i)
        if existing:
            return existing, False
        allow = _row(conn.execute(
            "SELECT * FROM video_allowlist WHERE owner_id=?", (owner_id,)
        ).fetchone())
        if video_allowed is not True and (not allow or not int(allow["enabled"])):
            raise VideoTaskError(403, "video_not_enabled", "视频功能未开通")
        if allow_daily_seconds is not None:
            limit = max(0, int(allow_daily_seconds or 0))
        elif allow is not None:
            limit = max(0, int(allow["daily_seconds"] or 0))
        else:
            limit = max(0, int(DEFAULT_DAILY_SECONDS))
        usage = _usage_seconds(conn, owner_id, current)
        left = limit - usage["used"] - usage["in_flight"]
        if limit > 0 and int(seconds) > left:
            message = "今日还剩 %d 秒，不够生成 %d 秒" % (left, int(seconds)) if left > 0 else "今日视频额度已用完"
            raise VideoTaskError(429, "video_daily_limit", message,
                                 retry_after=policy.seconds_until_usage_reset(current))
        job_id = job_id or new_job_id()
        conn.execute(
            "INSERT INTO video_jobs(id,key_id,owner_id,source,provider,mode,prompt,prompt_sha256,ratio,seconds,parent_id,root_id,extend_strategy,style_anchor,camera_motion,audio_prompt,status,stage,created_at,expires_at,submission_id,idempotency_key,request_fingerprint,last_progress_at,state_version) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, key_id, owner_id, source, "muse", mode, prompt, policy.prompt_hash(prompt),
             ratio, int(seconds), parent_id, root_id or job_id, str(extend_strategy or ""),
             str(style_anchor or ""), str(camera_motion or ""), str(audio_prompt or ""),
             "queued", "queued", now_i,
             policy.video_expires_at(current, source), submission_id, idempotency_key, request_fingerprint,
             now_i, 1),
        )
        rows = list(inputs_meta) if inputs_meta is not None else ([input_meta] if input_meta else [])
        input_exp = policy.input_expires_at(current)
        for fallback_idx, meta in enumerate(rows):
            conn.execute(
                "INSERT INTO video_inputs(job_id,idx,role,kind,mime,filename,ext,path,sha256,width,height,bytes,expires_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    int(meta.get("idx", fallback_idx)),
                    str(meta.get("role") or "first_frame"),
                    str(meta.get("kind") or "image"),
                    str(meta.get("mime") or "image/jpeg"),
                    str(meta.get("filename") or "")[:120],
                    str(meta.get("ext") or ".jpg"),
                    meta["path"],
                    meta["sha256"],
                    int(meta.get("width") or 0),
                    int(meta.get("height") or 0),
                    int(meta["bytes"]),
                    input_exp,
                ),
            )
        _event(conn, job_id, "created", mode, now_i)
        changed_ids = _refresh_queue_states(conn, now_i, bump=False)
        sid = _bump_snapshot(conn, now_i)
        touch_ids = list(dict.fromkeys([*changed_ids, job_id]))
        conn.execute(
            "UPDATE video_jobs SET queue_snapshot_id=? WHERE id IN (%s)" % ",".join("?" * len(touch_ids)),
            [sid, *touch_ids],
        )
        return _job_by_id(conn, job_id), True


def get_job(cfg, job_id: str, *, key_id: str | None = None) -> dict | None:
    with _open(cfg) as conn:
        job = _job_by_id(conn, str(job_id))
    if job is None or job.get("deleted_at"):
        return None
    if key_id is not None and str(job["key_id"]) != str(key_id):
        return None
    return job


def video_storage_state(
    job: dict | None,
    now: float,
    *,
    retention_days: int = 90,
) -> tuple[str, bool, int | None]:
    """Return ``(storage_tier, expired, cold_expires_at)`` for one video job."""
    if not isinstance(job, dict):
        return ("expired", True, None)
    raw_expires = job.get("expires_at")
    try:
        hot_valid = raw_expires is None or float(raw_expires) > float(now)
    except (TypeError, ValueError):
        hot_valid = False
    if hot_valid:
        return ("hot", False, None)
    return ("expired", True, None)


def list_jobs(cfg, *, key_id: str, limit: int = 20, after: str | None = None,
              order: str = "desc", source: str = "", expired: str = "all",
              now: float | None = None) -> tuple[list[dict], bool, str | None, str | None]:
    limit = max(1, min(100, int(limit)))
    current = time.time() if now is None else float(now)
    order_sql = "ASC" if str(order).lower() == "asc" else "DESC"
    source_filter = str(source or "").strip().lower()
    expired_filter = str(expired or "all").strip().lower()
    if expired_filter not in ("all", "exclude", "only"):
        raise VideoTaskError(400, "bad_request", "expired 必须是 exclude、only 或 all")
    params: list = [key_id]
    where = "key_id=? AND deleted_at IS NULL"
    if source_filter in ("", "all"):
        pass
    elif source_filter == "web":
        where += " AND source='web'"
    elif source_filter == "api":
        where += " AND source='api'"
    else:
        raise VideoTaskError(400, "bad_request", "source 必须是 web、api 或 all")
    with _open(cfg) as conn:
        if after:
            cursor = _row(conn.execute("SELECT id,created_at FROM video_jobs WHERE id=? AND key_id=?", (after, key_id)).fetchone())
            if cursor is None:
                raise VideoTaskError(400, "bad_request", "after 对应的任务不存在")
            cmp_op = ">" if order_sql == "ASC" else "<"
            where += " AND (created_at {op} ? OR (created_at = ? AND id {op} ?))".format(op=cmp_op)
            params.extend([cursor["created_at"], cursor["created_at"], cursor["id"]])
        fetch_limit = limit + 1 if expired_filter == "all" else -1
        sql = "SELECT * FROM video_jobs WHERE %s ORDER BY created_at %s,id %s" % (
            where, order_sql, order_sql,
        )
        if fetch_limit > 0:
            sql += " LIMIT ?"
            params = params + [fetch_limit]
        all_rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
    if expired_filter == "all":
        has_more = len(all_rows) > limit
        rows = all_rows[:limit]
    else:
        filtered = []
        for job in all_rows:
            _tier, is_expired_flag, _cold_exp = video_storage_state(job, current)
            is_expired_job = str(job.get("status") or "") == "completed" and is_expired_flag
            if expired_filter == "exclude" and is_expired_job:
                continue
            if expired_filter == "only" and not is_expired_job:
                continue
            filtered.append(job)
        has_more = len(filtered) > limit
        rows = filtered[:limit]
    return rows, has_more, rows[0]["id"] if rows else None, rows[-1]["id"] if rows else None


def parent_available(cfg, parent: dict) -> bool:
    """改片只能回原来的号和对话，还得知道是哪一条片子；号不在了或要人处理就没法改。"""
    if not parent.get("account_ref") or not parent.get("thread_ref") or not parent.get("provider_ref"):
        return False
    with _open(cfg) as conn:
        row = conn.execute("SELECT status FROM video_pool WHERE account_ref=?", (parent["account_ref"],)).fetchone()
    return row is not None and str(row["status"]) not in ACCOUNT_BLOCKED


# ---------- 号池 ----------

def _pool_rows(conn: sqlite3.Connection, now: int) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT * FROM video_pool WHERE updated_at>=? ORDER BY account_ref", (int(now) - POOL_STALE_SECONDS,)
    ).fetchall()]


def _online_worker_ids(conn: sqlite3.Connection, now: int) -> set[str]:
    return {
        str(row["worker_id"])
        for row in conn.execute(
            "SELECT worker_id FROM video_workers WHERE last_heartbeat>=?",
            (int(now) - WORKER_OFFLINE_SECONDS,),
        ).fetchall()
    }


def _worker_online_id(conn: sqlite3.Connection, worker_id: str, now: int) -> bool:
    if not worker_id:
        return False
    row = conn.execute(
        "SELECT 1 FROM video_workers WHERE worker_id=? AND last_heartbeat>=?",
        (str(worker_id), int(now) - WORKER_OFFLINE_SECONDS),
    ).fetchone()
    return row is not None


def _slot_health_map(conn: sqlite3.Connection, now: int) -> dict[tuple[str, int], dict]:
    result: dict[tuple[str, int], dict] = {}
    for row in conn.execute(
        "SELECT * FROM video_slots WHERE updated_at>=?",
        (int(now) - POOL_STALE_SECONDS,),
    ).fetchall():
        item = dict(row)
        result[(str(item.get("worker_id") or ""), int(item.get("slot") or 0))] = item
    return result


def _slot_usable(slot: dict | None, now: int) -> bool:
    if not slot:
        return True
    status = str(slot.get("status") or "unknown")
    if status == "down":
        bad_until = int(slot.get("bad_until") or 0)
        return bool(bad_until and bad_until <= now)
    return status in ("healthy", "unknown", "")


def _account_usable(
    item: dict,
    slot: dict | None,
    online_workers: set[str],
    now: int,
    blocked_nodes: set[str],
) -> bool:
    if not _worker_online_for(item, online_workers):
        return False
    if not _slot_usable(slot, now):
        return False
    node = str(item.get("node") or item.get("egress") or "")
    if node and node in blocked_nodes:
        return False
    return True


def _capacity(item: dict, now: int) -> int:
    """这个号现在最多同时接几条。满额的号到点后只放 1 条试探，成功了 Worker 会把它改回 ready。"""
    status = str(item.get("status") or "")
    full_until = int(item.get("full_until") or 0)
    if status == "full":
        return 1 if full_until <= now else 0
    if status != "ready" or full_until > now:
        return 0
    return MAX_ACCOUNT_ACTIVE


def _remaining(item: dict) -> int:
    return int(item.get("estimated_limit") or 0) - int(item.get("seven_day_count") or 0)


def _remaining_seconds(item: dict) -> float:
    raw = item.get("remaining_seconds")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except (TypeError, ValueError):
            pass
    return max(0.0, float(_remaining(item))) * 5.0


def _worker_online_for(item: dict, online_workers: set[str]) -> bool:
    owner = str(item.get("worker_id") or "")
    return not owner or owner in online_workers


def _slot_for(item: dict, slots: dict[tuple[str, int], dict]) -> dict | None:
    owner = str(item.get("worker_id") or "")
    try:
        slot = int(item.get("slot"))
    except (TypeError, ValueError):
        return None
    if not owner or slot < 0:
        return None
    return slots.get((owner, slot))


def _account_score(
    item: dict,
    active: dict[str, int],
    slot: dict | None,
    now: int,
) -> float:
    capacity = max(1, _capacity(item, now))
    load = min(1.0, float(active.get(str(item.get("account_ref") or ""), 0)) / capacity)
    last_success = int(item.get("last_success") or 0)
    recency = 1.0 if last_success and now - last_success < 86400 else (
        0.45 if last_success and now - last_success < 7 * 86400 else 0.0
    )
    health_bonus = 25.0 if slot and str(slot.get("status") or "") == "healthy" else 10.0
    return _remaining_seconds(item) + recency * 40.0 + health_bonus - load * 80.0


def _eligible_accounts(
    conn: sqlite3.Connection,
    now: int,
    worker_free: dict[str, int] | None = None,
) -> list[dict]:
    """能接新单的号：节点可用、主 Worker 在线、剩余秒数和近期成功率综合排序。"""
    online = _online_worker_ids(conn, now)
    slots = _slot_health_map(conn, now)
    blocked_nodes = set(_blocked_nodes(conn, now))
    rows = [
        item
        for item in _pool_rows(conn, now)
        if _capacity(item, now) > 0
        and (worker_free is None or str(item["account_ref"]) in worker_free)
        and _account_usable(
            item, _slot_for(item, slots), online, now, blocked_nodes
        )
    ]
    active = _active_counts(conn, "account_ref")
    rows.sort(
        key=lambda item: (
            -_account_score(item, active, _slot_for(item, slots), now),
            item["status"] != "ready",
            -_remaining_seconds(item),
            item["account_ref"],
        )
    )
    return rows


def _blocked_nodes(conn: sqlite3.Connection, now: int) -> list[str]:
    return [
        str(row["node"])
        for row in conn.execute(
            "SELECT DISTINCT node FROM video_slots "
            "WHERE status='down' AND bad_until>? AND node<>''",
            (now,),
        ).fetchall()
    ]


def _latest_worker(conn: sqlite3.Connection) -> dict | None:
    return _row(conn.execute("SELECT * FROM video_workers ORDER BY last_heartbeat DESC LIMIT 1").fetchone())


def _online_workers(conn: sqlite3.Connection, now: int) -> list[dict]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM video_workers WHERE last_heartbeat>=? ORDER BY worker_id",
            (int(now) - WORKER_OFFLINE_SECONDS,),
        ).fetchall()
    ]


def _global_active_limit(conn: sqlite3.Connection, now: int, slots=None) -> int:
    return _generation_active_limit(conn, now)


def _total_slots(
    conn: sqlite3.Connection,
    now: int,
    worker_free: dict[str, int] | None = None,
) -> int:
    limit = _global_active_limit(conn, now)
    return min(
        limit,
        sum(_capacity(item, now) for item in _eligible_accounts(conn, now, worker_free)),
    )


def _active_counts(conn: sqlite3.Connection, column: str) -> dict[str, int]:
    return {str(row["k"]): int(row["n"]) for row in conn.execute(
        "SELECT %s AS k,COUNT(*) AS n FROM video_jobs WHERE status='in_progress' GROUP BY %s" % (column, column)
    ).fetchall()}


def _worker_free(slots) -> tuple[int | None, dict[str, int] | None]:
    """Worker 报的空位：总数，以及每个号还能接几条。没报就不按它过滤。"""
    muse = slots.get("muse") if isinstance(slots, dict) and isinstance(slots.get("muse"), dict) else None
    if muse is None:
        return None, None
    total = int(muse.get("free") or 0) if "free" in muse else None
    accounts = muse.get("accounts")
    if not isinstance(accounts, list):
        return total, None
    # 只收 free>0 的号：Worker 的账号表是权威剩余量，云端的 estimated_limit 只是估算。
    free_by_ref = {
        str(a.get("account_ref")): int(a.get("free") or 0)
        for a in accounts
        if isinstance(a, dict) and int(a.get("free") or 0) > 0
    }
    return total, free_by_ref


def _worker_resume_free(slots) -> dict[str, int] | None:
    """Worker 报的续跑取片空位：号满额时仍可取回已提交成片。"""
    muse = slots.get("muse") if isinstance(slots, dict) and isinstance(slots.get("muse"), dict) else None
    if muse is None:
        return None
    accounts = muse.get("resume_accounts")
    if not isinstance(accounts, list):
        return None
    return {
        str(a.get("account_ref")): int(a.get("free") or 0)
        for a in accounts
        if isinstance(a, dict) and int(a.get("free") or 0) > 0
    }


def _job_resume(job: dict) -> dict | None:
    """已经发给上游的任务：只许回原对话接着等、接着取，不许再发一次。"""
    if not int(job.get("submitted_at") or 0):
        return None
    return {
        "account_ref": job.get("account_ref") or "",
        "thread_ref": job.get("thread_ref") or "",
        "submitted_at": int(job["submitted_at"]),
        "prompt_sha256": job.get("prompt_sha256") or "",
        "user_bubble_count": job.get("user_bubble_count"),
        "attachment_count": job.get("attachment_count"),
    }


def _current_snapshot_id(conn: sqlite3.Connection) -> str:
    raw = _get_setting(conn, "queue_snapshot_seq", "0")
    try:
        seq = int(raw or 0)
    except (TypeError, ValueError):
        seq = 0
    return "qs_%d" % max(0, seq)


def _snapshot_seq(conn: sqlite3.Connection) -> int:
    raw = _get_setting(conn, "queue_snapshot_seq", "0")
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _bump_snapshot(conn: sqlite3.Connection, now: int) -> str:
    seq = _snapshot_seq(conn) + 1
    _set_setting(conn, "queue_snapshot_seq", str(seq), int(now))
    _set_setting(conn, "queue_snapshot_at", str(int(now)), int(now))
    return "qs_%d" % seq


def _hash_ref(value: str) -> str:
    text = str(value or "")
    if not text:
        return ""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


_COOKIE_HEADER_RE = re.compile(
    r"(?i)((?:[\w-]*cookie(?:s)?))\s*[:：=＝]\s*[^;\n\r]+(?:\s*;\s*[^=;,\s]+\s*[:：=＝]\s*[^;\n\r]+)*"
)
_SECRET_PAIR_RE = re.compile(
    r"(?i)(cookie|token|secret|password|authorization|email|thread_ref|thread_id|raw_thread|prompt)\s*[:：=＝]\s*[^\s,;，；]+"
)
_PATH_RE = re.compile(r"(?:/(?:opt|var|home|root|tmp|etc|usr)/[^\s'\",;)]+)|(?:[A-Za-z]:\\[^\s'\",;)]+)")


def _redact_text(value, limit: int = 240) -> str:
    text = str(value or "")
    text = _COOKIE_HEADER_RE.sub(lambda m: m.group(1) + "=[redacted]", text)
    text = _SECRET_PAIR_RE.sub(lambda m: m.group(1) + "=[redacted]", text)
    text = _PATH_RE.sub("[path]", text)
    return text[: max(1, int(limit))]


def _scrub_job_text(value, job: dict, limit: int = 200) -> str:
    text = _redact_text(value, max(int(limit) * 3, 600))
    prompt = str(job.get("prompt") or "").strip()
    if len(prompt) >= 4:
        text = text.replace(prompt, "[prompt]")
    thread = str(job.get("thread_ref") or "").strip()
    if len(thread) >= 4:
        text = text.replace(thread, "[thread]")
    return text[: max(1, int(limit))]


def _prompt_fingerprint(prompt) -> str:
    text = str(prompt or "")
    if not text:
        return ""
    return "[prompt sha256:%s len=%d]" % (
        hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
        len(text),
    )


def _fail_row(conn: sqlite3.Connection, job_id: str, code: str, now: int, detail: str = "", *, bump: bool = True) -> None:
    sid = _bump_snapshot(conn, now) if bump else _current_snapshot_id(conn)
    conn.execute(
        "UPDATE video_jobs SET status='failed',stage='failed',failed_at=?,lease_id=NULL,lease_until=NULL,"
        "claimed_by='',dispatch_state='failed',blocked_reason='',blocked_since=0,next_eligible_at=0,"
        "watchdog_deadline=0,last_progress_at=?,state_version=state_version+1,queue_snapshot_id=?,"
        "error_code=?,error_message=? WHERE id=?",
        (
            now,
            now,
            sid,
            code,
            policy.FAILURE_TEXT.get(code, policy.FAILURE_TEXT["generation_failed"]),
            job_id,
        ),
    )
    _event(conn, job_id, "failed", detail or code, now)


def _cancel_row(conn: sqlite3.Connection, job_id: str, now: int, detail: str, *, bump: bool = True) -> None:
    sid = _bump_snapshot(conn, now) if bump else _current_snapshot_id(conn)
    conn.execute(
        "UPDATE video_jobs SET status='cancelled',stage='cancelled',failed_at=NULL,lease_id=NULL,lease_until=NULL,"
        "claimed_by='',dispatch_state='cancelled',blocked_reason='',blocked_since=0,next_eligible_at=0,"
        "watchdog_deadline=0,last_progress_at=?,state_version=state_version+1,queue_snapshot_id=?,"
        "error_code='cancelled',error_message=? WHERE id=?",
        (now, sid, policy.FAILURE_TEXT["cancelled"], job_id),
    )
    _event(conn, job_id, "cancelled", detail, now)


def _requeue_row(
    conn: sqlite3.Connection,
    job: dict,
    *,
    keep_resume: bool,
    not_before: int,
    reason: str = "",
    extra: str = "",
    params: tuple = (),
    now: int | None = None,
    bump: bool = True,
    discard_submission: bool = False,
) -> str:
    """退回队列，not_before 之后才能再派（续跑单也从这一刻起算等了多久）。

    已提交任务（upstream receipt 已到达）绝不回退为 generation：保留号、对话、提交回执，只替换执行 Worker。
    未提交任务换号重来时把上一个号、对话和发送痕迹都清掉，免得下一个号拿着别人的对话去续。
    """
    ts = int(time.time() if now is None else now)
    sid = _bump_snapshot(conn, ts) if bump else _current_snapshot_id(conn)
    already_submitted = bool(int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0))
    effective_keep = bool(keep_resume or already_submitted) and not bool(discard_submission)
    if effective_keep:
        clear = (
            "work_kind='retrieval',claim_kind='retrieval',dispatch_state='retrieval_ready',"
            "blocked_reason='',blocked_since=0,"
            "upstream_receipt_at=CASE WHEN COALESCE(upstream_receipt_at,0)=0 "
            "THEN COALESCE(submitted_at,0) ELSE upstream_receipt_at END,"
        )
    else:
        clear = (
            "thread_ref='',submitted_at=NULL,upstream_receipt_at=0,user_bubble_count=NULL,"
            "attachment_count=NULL,account_ref='',work_kind='generation',"
            "claim_kind=CASE WHEN (" + PARENT_THREAD_SQL + ") THEN 'retrieval' ELSE 'generation' END,"
            "dispatch_state=CASE WHEN (" + PARENT_THREAD_SQL + ") THEN 'retrieval_ready' "
            "ELSE 'generation_waiting' END,blocked_reason='',blocked_since=0,"
        )
    conn.execute(
        "UPDATE video_jobs SET status='queued',stage='queued',lease_id=NULL,lease_until=NULL,claimed_by='',"
        "failed_at=NULL,fencing_token=fencing_token+1,state_version=state_version+1,"
        "watchdog_deadline=0,lease_claimed_at=0,requeued_at=?,next_eligible_at=?,queue_snapshot_id=?,"
        + clear + extra + "not_before=?,error_code=?,error_message='' WHERE id=?",
        (int(ts), int(not_before), sid, *tuple(params), int(not_before), reason, job["id"]),
    )
    return sid


def _reclaim_expired(conn: sqlite3.Connection, now: int) -> int:
    rows = conn.execute(
        "SELECT * FROM video_jobs WHERE status='in_progress' AND lease_until IS NOT NULL AND lease_until<?",
        (now,),
    ).fetchall()
    for row in rows:
        job = dict(row)
        submitted = bool(int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0))
        if int(job.get("cancel_requested") or 0):
            _cancel_row(conn, job["id"], now, "lease_expired")
        elif not submitted and int(job.get("lease_reclaim_count") or 0) >= MAX_LEASE_RECLAIMS:
            _fail_row(conn, job["id"], "worker_lost", now)
        else:
            # 已发出的任务永远保留原号/对话/提交回执，只替换执行 Worker 进入 retrieval；
            # 未发出的任务清干净绑定，回 generation 重新排队。
            _requeue_row(
                conn,
                job,
                keep_resume=submitted,
                not_before=now,
                now=now,
                extra="lease_reclaim_count=lease_reclaim_count+1,",
            )
            _event(conn, job["id"], "lease_reclaimed", str(int(job.get("lease_reclaim_count") or 0) + 1), now)
            if submitted:
                _event(conn, job["id"], "worker_reassigned", str(job.get("claimed_by") or ""), now)
    if rows:
        _refresh_queue_states(conn, now, bump=True)
    return len(rows)


def recover_expired_leases(cfg, *, now: float | None = None) -> int:
    current = int(time.time() if now is None else now)
    with _open(cfg, write=True) as conn:
        return _reclaim_expired(conn, current)


def _generation_active_limit(conn: sqlite3.Connection, now: int) -> int:
    workers = _online_workers(conn, now)
    reported = [int(item.get("max_global") or 0) for item in workers if int(item.get("max_global") or 0) > 0]
    if reported:
        return max(1, sum(reported))
    return max(1, int(MAX_GLOBAL_ACTIVE))


def _retrieval_active_limit(conn: sqlite3.Connection, now: int) -> int:
    workers = _online_workers(conn, now)
    reported = [
        int(item.get("max_retrieval_global") or 0)
        for item in workers
        if int(item.get("max_retrieval_global") or 0) > 0
    ]
    if reported:
        return max(1, sum(reported))
    return max(1, int(MAX_FETCH_GLOBAL))


def _active_kind_counts(conn: sqlite3.Connection) -> tuple[int, int]:
    gen = ret = 0
    for row in conn.execute(
        "SELECT submitted_at,upstream_receipt_at,claim_kind,mode,parent_id,extend_strategy "
        "FROM video_jobs WHERE status='in_progress'"
    ).fetchall():
        item = dict(row)
        if (
            str(item.get("claim_kind") or "") == "retrieval"
            or int(item.get("submitted_at") or 0) > 0
            or int(item.get("upstream_receipt_at") or 0) > 0
            or _uses_parent_thread(item)
        ):
            ret += 1
        else:
            gen += 1
    return gen, ret


def _busy_thread_sets(conn: sqlite3.Connection) -> tuple[set[str], set[str]]:
    busy: set[str] = set()
    for row in conn.execute(
        "SELECT j.thread_ref AS t1, p.thread_ref AS t2 FROM video_jobs j "
        "LEFT JOIN video_jobs p ON p.id=j.parent_id WHERE j.status='in_progress'"
    ).fetchall():
        if row["t1"]:
            busy.add(str(row["t1"]))
        if row["t2"]:
            busy.add(str(row["t2"]))
    queued_submitted: set[str] = set()
    for row in conn.execute(
        "SELECT j.thread_ref AS t1, p.thread_ref AS t2 FROM video_jobs j "
        "LEFT JOIN video_jobs p ON p.id=j.parent_id "
        "WHERE j.status='queued' AND COALESCE(j.submitted_at,0)>0 AND COALESCE(j.deleted_at,0)=0"
    ).fetchall():
        if row["t1"]:
            queued_submitted.add(str(row["t1"]))
        if row["t2"]:
            queued_submitted.add(str(row["t2"]))
    return busy, queued_submitted


def _build_sched_ctx(
    conn: sqlite3.Connection,
    now: int,
    slots=None,
    *,
    buffer_jobs: list[dict] | None = None,
) -> dict:
    pool_rows = _pool_rows(conn, now)
    pool = {str(item["account_ref"]): item for item in pool_rows}
    online = _online_worker_ids(conn, now)
    slot_health = _slot_health_map(conn, now)
    blocked_nodes = set(_blocked_nodes(conn, now))
    active_by_account = _active_counts(conn, "account_ref")
    active_by_user = _active_counts(conn, "owner_id")
    active_generation, active_retrieval = _active_kind_counts(conn)
    limits_by_user = {
        str(row["owner_id"]): int(row["concurrency_limit"] or 0)
        for row in conn.execute("SELECT owner_id,concurrency_limit FROM video_allowlist").fetchall()
    }
    worker_free_total, worker_free = _worker_free(slots)
    worker_resume = _worker_resume_free(slots)
    busy_threads, queued_submitted_threads = _busy_thread_sets(conn)
    job_cache: dict[str, dict] = {}
    if buffer_jobs:
        for item in buffer_jobs:
            if item.get("id"):
                job_cache[str(item["id"])] = item
    return {
        "channel": _compute_channel(conn, now),
        "pool": pool,
        "online_workers": online,
        "slot_health": slot_health,
        "blocked_nodes": blocked_nodes,
        "active_by_account": active_by_account,
        "active_by_user": active_by_user,
        "active_generation": active_generation,
        "active_retrieval": active_retrieval,
        "limits_by_user": limits_by_user,
        "generation_limit": _generation_active_limit(conn, now),
        "retrieval_limit": _retrieval_active_limit(conn, now),
        "worker_free_total": worker_free_total,
        "worker_free": worker_free,
        "worker_resume": worker_resume,
        "eligible_accounts": _eligible_accounts(conn, now, worker_free),
        "busy_threads": busy_threads,
        "queued_submitted_threads": queued_submitted_threads,
        "job_cache": job_cache,
    }


def _evaluate_queued(
    conn: sqlite3.Connection,
    job: dict,
    now: int,
    ctx: dict,
    *,
    ready_parent_threads: set[str] | None = None,
) -> tuple[str, str, int]:
    """纯计算一条 queued 任务的调度态、阻塞原因与下一次资格时间。"""
    if str(job.get("status") or "") != "queued":
        return "", "", 0
    channel = ctx["channel"]
    channel_status = str(channel.get("status") or "")
    channel_reason = str(channel.get("reason") or "")
    pool = ctx["pool"]
    submitted = bool(int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0))
    parent_thread = _uses_parent_thread(job)
    not_before = int(job.get("not_before") or 0)
    if not_before > now:
        state = DISPATCH_RETRIEVAL_READY if (submitted or parent_thread) else DISPATCH_GENERATION_WAITING
        return state, "backoff", not_before
    if submitted:
        ref = str(job.get("account_ref") or "")
        item = pool.get(ref)
        if not ref or item is None:
            if not ctx["online_workers"]:
                return DISPATCH_BLOCKED_LANE, "worker_offline", 0
            return DISPATCH_BLOCKED_ACCOUNT, "account_missing", 0
        pstatus = str(item.get("status") or "")
        if pstatus in ACCOUNT_BLOCKED:
            return DISPATCH_BLOCKED_ACCOUNT, "account_%s" % (pstatus or "blocked"), 0
        if not _account_usable(item, _slot_for(item, ctx["slot_health"]), ctx["online_workers"], now, ctx["blocked_nodes"]):
            return DISPATCH_BLOCKED_LANE, "lane_unavailable", 0
        conv = str(job.get("thread_ref") or "")
        if parent_thread:
            pid = str(job.get("parent_id") or "")
            parent = ctx["job_cache"].get(pid) or _job_by_id(conn, pid) or {}
            if pid:
                ctx["job_cache"][pid] = parent
            conv = str(parent.get("thread_ref") or conv)
        if conv and conv in ctx["busy_threads"]:
            return DISPATCH_BLOCKED_PARENT, "thread_busy", 0
        if ctx["active_retrieval"] >= ctx["retrieval_limit"]:
            return DISPATCH_BLOCKED_LANE, "retrieval_capacity_full", 0
        free_map = ctx["worker_resume"] if ctx["worker_resume"] is not None else ctx["worker_free"]
        if free_map is not None and free_map.get(ref, 0) <= 0:
            return DISPATCH_BLOCKED_ACCOUNT, "account_busy", 0
        if ctx["active_by_account"].get(ref, 0) >= MAX_ACCOUNT_ACTIVE:
            return DISPATCH_BLOCKED_ACCOUNT, "account_busy", 0
        return DISPATCH_RETRIEVAL_READY, "", 0
    if parent_thread:
        pid = str(job.get("parent_id") or "")
        parent = ctx["job_cache"].get(pid) or _job_by_id(conn, pid) or {}
        if pid:
            ctx["job_cache"][pid] = parent
        if not parent.get("account_ref") or not parent.get("thread_ref") or not parent.get("provider_ref"):
            return DISPATCH_BLOCKED_PARENT, "parent_account_unavailable", 0
        ref = str(parent.get("account_ref") or "")
        item = pool.get(ref)
        if not ctx["online_workers"]:
            return DISPATCH_BLOCKED_LANE, "worker_offline", 0
        if item is not None and str(item.get("status") or "") in ACCOUNT_BLOCKED:
            return DISPATCH_BLOCKED_PARENT, "parent_account_blocked", 0
        if channel_status in ("maintenance", "off"):
            return DISPATCH_BLOCKED_LANE, channel_reason or channel_status, 0
        if item is None:
            return DISPATCH_BLOCKED_PARENT, "parent_account_busy", 0
        if _capacity(item, now) <= 0:
            full_until = int(item.get("full_until") or 0)
            return DISPATCH_BLOCKED_PARENT, "parent_account_busy", full_until if full_until > now else 0
        if not _account_usable(item, _slot_for(item, ctx["slot_health"]), ctx["online_workers"], now, ctx["blocked_nodes"]):
            return DISPATCH_BLOCKED_LANE, "lane_unavailable", 0
        pconv = str(parent.get("thread_ref") or "")
        if pconv in ctx["busy_threads"] or pconv in ctx["queued_submitted_threads"]:
            return DISPATCH_BLOCKED_PARENT, "thread_busy", 0
        if ready_parent_threads is not None:
            if pconv in ready_parent_threads:
                return DISPATCH_BLOCKED_PARENT, "thread_busy", 0
            ready_parent_threads.add(pconv)
        if ctx["active_retrieval"] >= ctx["retrieval_limit"]:
            return DISPATCH_BLOCKED_LANE, "retrieval_capacity_full", 0
        free_map = ctx["worker_resume"] if ctx["worker_resume"] is not None else ctx["worker_free"]
        if free_map is not None and free_map.get(ref, 0) <= 0:
            return DISPATCH_BLOCKED_PARENT, "parent_account_busy", 0
        if ctx["active_by_account"].get(ref, 0) >= max(1, _capacity(item, now)):
            return DISPATCH_BLOCKED_PARENT, "parent_account_busy", 0
        return DISPATCH_RETRIEVAL_READY, "", 0
    # 普通生成任务
    if not ctx["online_workers"]:
        return DISPATCH_BLOCKED_LANE, "worker_offline", 0
    if channel_status in ("maintenance", "off"):
        return DISPATCH_BLOCKED_LANE, channel_reason or channel_status, 0
    if ctx["active_generation"] >= ctx["generation_limit"]:
        return DISPATCH_BLOCKED_ACCOUNT, "capacity_full", 0
    if ctx["worker_free_total"] is not None and ctx["worker_free_total"] <= 0:
        return DISPATCH_BLOCKED_ACCOUNT, "capacity_full", 0
    uid = str(job.get("owner_id") or "")
    user_limit = ctx["limits_by_user"].get(uid, DEFAULT_CONCURRENCY_LIMIT)
    if user_limit > 0 and ctx["active_by_user"].get(uid, 0) >= user_limit:
        return DISPATCH_BLOCKED_ACCOUNT, "user_concurrency_limit", 0
    if not ctx["eligible_accounts"]:
        full_etas = [
            int(it.get("full_until") or 0)
            for it in ctx["pool"].values()
            if str(it.get("status") or "") == "full" and int(it.get("full_until") or 0) > now
        ]
        if full_etas:
            return DISPATCH_BLOCKED_ACCOUNT, "account_full", min(full_etas)
        return DISPATCH_BLOCKED_ACCOUNT, "no_ready_account", 0
    return DISPATCH_GENERATION_WAITING, "", 0


def _refresh_queue_states(conn: sqlite3.Connection, now: int, *, bump: bool = True) -> list[str]:
    """重算所有 queued 任务的 dispatch_state / blocked_reason / blocked_since，并清理可恢复阻塞。"""
    queued = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM video_jobs WHERE status='queued' AND COALESCE(deleted_at,0)=0 "
            "ORDER BY created_at,id"
        ).fetchall()
    ]
    if not queued:
        return []
    ctx = _build_sched_ctx(conn, now, buffer_jobs=queued)
    ready_parent_threads: set[str] = set()
    # 已提交任务先处理（retrieval 优先），再父线程续拍，最后普通生成
    ordered = sorted(
        queued,
        key=lambda j: (
            0 if int(j.get("submitted_at") or 0) > 0 else (1 if _uses_parent_thread(j) else 2),
            int(j.get("created_at") or 0),
            str(j.get("id") or ""),
        ),
    )
    changed_ids: list[str] = []
    for job in ordered:
        state, reason, next_at = _evaluate_queued(
            conn, job, now, ctx, ready_parent_threads=ready_parent_threads
        )
        old_state = str(job.get("dispatch_state") or "")
        old_reason = str(job.get("blocked_reason") or "")
        old_since = int(job.get("blocked_since") or 0)
        old_reason_since = int(job.get("blocked_reason_since") or 0)
        old_next = int(job.get("next_eligible_at") or 0)
        kind = "retrieval" if (int(job.get("submitted_at") or 0) > 0 or _uses_parent_thread(job)) else "generation"
        old_kind = str(job.get("claim_kind") or "")
        old_blocked = old_state in BLOCKED_DISPATCH_STATES
        new_blocked = state in BLOCKED_DISPATCH_STATES
        if new_blocked:
            # blocked_since 只在非阻塞→阻塞时置位；阻塞期内原因/子态变化严禁重置，防止抖动无限续命
            blocked_since = old_since if (old_blocked and old_since > 0) else now
            if old_blocked and old_reason == reason and old_reason_since > 0:
                blocked_reason_since = old_reason_since
            else:
                blocked_reason_since = now
        else:
            blocked_since = 0
            blocked_reason_since = 0
        if (
            old_state == state
            and old_reason == reason
            and old_since == blocked_since
            and old_reason_since == blocked_reason_since
            and old_next == next_at
            and old_kind == kind
        ):
            continue
        changed_ids.append(str(job["id"]))
        conn.execute(
            "UPDATE video_jobs SET dispatch_state=?,blocked_reason=?,blocked_since=?,blocked_reason_since=?,"
            "next_eligible_at=?,claim_kind=?,state_version=state_version+1,last_progress_at=? WHERE id=?",
            (state, reason, blocked_since, blocked_reason_since, int(next_at or 0), kind, now, job["id"]),
        )
        if old_state in BLOCKED_DISPATCH_STATES and state == DISPATCH_RETRIEVAL_READY and (
            int(job.get("submitted_at") or 0) > 0 or _uses_parent_thread(job)
        ):
            _event(conn, str(job["id"]), "wake_parent", old_reason or "ready", now)
        elif old_state == DISPATCH_BLOCKED_PARENT and state == DISPATCH_RETRIEVAL_READY:
            _event(conn, str(job["id"]), "wake_parent", old_reason or "ready", now)
        elif state == DISPATCH_BLOCKED_PARENT and old_reason != reason:
            if reason == "thread_busy" and old_state != DISPATCH_BLOCKED_PARENT:
                _event(conn, str(job["id"]), "blocked", "thread_busy", now)
        if state in (DISPATCH_RETRIEVAL_READY, DISPATCH_GENERATION_WAITING) and old_state in BLOCKED_DISPATCH_STATES:
            _event(conn, str(job["id"]), "unblocked", state, now)
    if changed_ids and bump:
        sid = _bump_snapshot(conn, now)
        conn.execute(
            "UPDATE video_jobs SET queue_snapshot_id=? WHERE id IN (%s)" % ",".join("?" * len(changed_ids)),
            [sid, *changed_ids],
        )
    return changed_ids


def _check_generation_room(
    item: dict,
    ctx: dict,
    worker_id: str,
    now: int,
) -> bool:
    ref = str(item.get("account_ref") or "")
    if ctx["active_by_account"].get(ref, 0) >= _capacity(item, now):
        return False
    worker_free = ctx["worker_free"]
    if worker_free is not None and worker_free.get(ref, 0) <= 0:
        return False
    owner = str(item.get("worker_id") or "")
    if owner and owner != str(worker_id):
        return False
    if not _account_usable(item, _slot_for(item, ctx["slot_health"]), ctx["online_workers"], now, ctx["blocked_nodes"]):
        return False
    return True


def _pick_one(
    conn: sqlite3.Connection,
    now: int,
    ctx: dict,
    worker_id: str,
    *,
    claim_kind: str | None = None,
    resume_only: bool = False,
) -> tuple[str, dict, str, dict | None] | None:
    """按 retrieval（已提交/父线程续拍）优先于 generation 挑一单。"""
    worker_row = conn.execute(
        "SELECT version FROM video_workers WHERE worker_id=?", (str(worker_id),)
    ).fetchone()
    worker_version = str(worker_row["version"] or "") if worker_row is not None else ""
    queued = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM video_jobs WHERE status='queued' AND COALESCE(deleted_at,0)=0 "
            "AND not_before<=? ORDER BY created_at,id",
            (now,),
        ).fetchall()
    ]
    submitted_rows = [j for j in queued if int(j.get("submitted_at") or 0) > 0]
    parent_rows = [j for j in queued if int(j.get("submitted_at") or 0) <= 0 and _uses_parent_thread(j)]
    gen_rows = [j for j in queued if int(j.get("submitted_at") or 0) <= 0 and not _uses_parent_thread(j)]
    if claim_kind == "retrieval":
        phases = ["submitted", "parent"]
    elif claim_kind == "generation":
        phases = ["generation"]
    else:
        phases = ["submitted", "parent", "generation"]
    pool = ctx["pool"]
    for phase in phases:
        rows = submitted_rows if phase == "submitted" else (parent_rows if phase == "parent" else gen_rows)
        for job in rows:
            if not _worker_supports_job(worker_version, job):
                continue
            if phase == "submitted":
                ref = str(job.get("account_ref") or "")
                item = pool.get(ref)
                if item is None or str(item.get("status") or "") in ACCOUNT_BLOCKED:
                    continue
                owner = str(item.get("worker_id") or "")
                if owner and owner != str(worker_id):
                    continue
                free_map = ctx["worker_resume"] if ctx["worker_resume"] is not None else ctx["worker_free"]
                if free_map is not None and free_map.get(ref, 0) <= 0:
                    continue
                if not _account_usable(item, _slot_for(item, ctx["slot_health"]), ctx["online_workers"], now, ctx["blocked_nodes"]):
                    continue
                if ctx["active_retrieval"] >= ctx["retrieval_limit"]:
                    continue
                if ctx["active_by_account"].get(ref, 0) >= MAX_ACCOUNT_ACTIVE:
                    continue
                conv = str(job.get("thread_ref") or "")
                if _uses_parent_thread(job):
                    parent_row = ctx["job_cache"].get(str(job.get("parent_id") or "")) or _job_by_id(conn, str(job.get("parent_id") or "")) or {}
                    conv = str(parent_row.get("thread_ref") or conv)
                if conv and conv in ctx["busy_threads"]:
                    continue
                return "retrieval", job, ref, None
            if phase == "parent":
                if resume_only:
                    continue
                pid = str(job.get("parent_id") or "")
                parent = ctx["job_cache"].get(pid) or _job_by_id(conn, pid) or {}
                if not parent.get("account_ref") or not parent.get("thread_ref") or not parent.get("provider_ref"):
                    # 与只读侧一致：父绑定缺失属于可恢复软阻塞，交给 tick 独立超时判死，不在认领时硬杀
                    continue
                ref = str(parent.get("account_ref") or "")
                item = pool.get(ref)
                if item is None or str(item.get("status") or "") in ACCOUNT_BLOCKED:
                    continue
                if _capacity(item, now) <= 0:
                    continue
                if not _account_usable(item, _slot_for(item, ctx["slot_health"]), ctx["online_workers"], now, ctx["blocked_nodes"]):
                    continue
                pconv = str(parent.get("thread_ref") or "")
                if pconv in ctx["busy_threads"] or pconv in ctx["queued_submitted_threads"]:
                    continue
                if ctx["active_retrieval"] >= ctx["retrieval_limit"]:
                    continue
                free_map = ctx["worker_resume"] if ctx["worker_resume"] is not None else ctx["worker_free"]
                if free_map is not None and free_map.get(ref, 0) <= 0:
                    continue
                if ctx["active_by_account"].get(ref, 0) >= max(1, _capacity(item, now)):
                    continue
                return "retrieval", job, ref, parent
            # generation
            if resume_only:
                continue
            if str(ctx["channel"].get("status") or "") in ("maintenance", "off"):
                continue
            if ctx["active_generation"] >= ctx["generation_limit"]:
                continue
            if ctx["worker_free_total"] is not None and ctx["worker_free_total"] <= 0:
                continue
            uid = str(job.get("owner_id") or "")
            user_limit = ctx["limits_by_user"].get(uid, DEFAULT_CONCURRENCY_LIMIT)
            if user_limit > 0 and ctx["active_by_user"].get(uid, 0) >= user_limit:
                continue
            for item in ctx["eligible_accounts"]:
                if _check_generation_room(item, ctx, worker_id, now):
                    return "generation", job, str(item["account_ref"]), None
    return None


def _apply_claim(
    conn: sqlite3.Connection,
    picked: tuple[str, dict, str, dict | None],
    worker_id: str,
    now: int,
) -> dict | None:
    claim_kind, chosen, account_ref, parent = picked
    submitted = bool(int(chosen.get("submitted_at") or 0) or int(chosen.get("upstream_receipt_at") or 0))
    lease_ttl = RETRIEVAL_LEASE_SECONDS if claim_kind == "retrieval" else LEASE_SECONDS
    lease_id = "ls_" + secrets.token_urlsafe(18)
    lease_until = now + lease_ttl
    watchdog_deadline = now + WATCHDOG_SECONDS
    new_fence = int(chosen.get("fencing_token") or 0) + 1
    new_version = int(chosen.get("state_version") or 1) + 1
    dispatch_state = DISPATCH_IN_PROGRESS_RETRIEVAL if claim_kind == "retrieval" else DISPATCH_IN_PROGRESS_GENERATION
    work_kind = WORK_KIND_RETRIEVAL if submitted else WORK_KIND_GENERATION
    cur = conn.execute(
        "UPDATE video_jobs SET status='in_progress',stage=?,lease_id=?,lease_until=?,account_ref=?,claimed_by=?,"
        "work_kind=?,claim_kind=?,fencing_token=?,claim_epoch=claim_epoch+1,state_version=?,"
        "dispatch_state=?,blocked_reason='',blocked_since=0,next_eligible_at=0,last_progress_at=?,"
        "watchdog_deadline=?,lease_claimed_at=?,requeued_at=0,started_at=COALESCE(started_at,?),not_before=0,"
        "upstream_receipt_at=CASE WHEN COALESCE(submitted_at,0)>0 AND COALESCE(upstream_receipt_at,0)=0 "
        "THEN submitted_at ELSE upstream_receipt_at END "
        "WHERE id=? AND status='queued'",
        (
            "fetching" if submitted else "claimed",
            lease_id,
            lease_until,
            account_ref,
            str(worker_id),
            work_kind,
            claim_kind,
            new_fence,
            new_version,
            dispatch_state,
            now,
            watchdog_deadline,
            now,
            now,
            chosen["id"],
        ),
    )
    if cur.rowcount <= 0:
        return None
    _event(conn, chosen["id"], "claimed", account_ref, now)
    job = _job_by_id(conn, chosen["id"])
    input_rows = [
        dict(row)
        for row in conn.execute(
            "SELECT idx,role,kind,mime,filename,ext,sha256,width,height,bytes "
            "FROM video_inputs WHERE job_id=? ORDER BY idx",
            (job["id"],),
        ).fetchall()
    ]
    inputs = [
        {
            "idx": int(item["idx"]),
            "role": str(item.get("role") or "first_frame"),
            "kind": str(item.get("kind") or "image"),
            "mime": str(item.get("mime") or "image/jpeg"),
            "filename": str(item.get("filename") or ""),
            "ext": str(item.get("ext") or ".jpg"),
            "sha256": str(item.get("sha256") or ""),
            "width": int(item.get("width") or 0),
            "height": int(item.get("height") or 0),
            "bytes": int(item.get("bytes") or 0),
            "url": "/v1/_worker/video/%s/inputs/%d" % (job["id"], int(item["idx"])),
        }
        for item in input_rows
    ]
    first_input_url = (
        inputs[0]["url"]
        if inputs and inputs[0]["role"] == "first_frame"
        else ("/v1/_worker/video/%s/inputs/0" % job["id"] if job["mode"] == "i2v" else None)
    )
    parent_row_for_dur = parent if parent else (
        _job_by_id(conn, str(job["parent_id"])) if job.get("parent_id") else None
    )
    parent_duration = (
        float(parent_row_for_dur["duration"])
        if parent_row_for_dur and float(parent_row_for_dur.get("duration") or 0) > 0
        else None
    )
    return {
        "lease_id": lease_id,
        "lease_seconds": lease_ttl,
        "lease_until": lease_until,
        "claim_kind": claim_kind,
        "fencing_token": new_fence,
        "state_version": new_version,
        "queue_snapshot_id": _current_snapshot_id(conn),
        "dispatch_state": dispatch_state,
        "upstream_receipt_at": int(job.get("upstream_receipt_at") or 0),
        "watchdog_seconds": WATCHDOG_SECONDS,
        "watchdog_deadline": watchdog_deadline,
        "task": {
            "id": job["id"],
            "mode": job["mode"],
            "provider": job["provider"],
            "prompt": job["prompt"],
            "ratio": job["ratio"],
            "seconds": int(job["seconds"]),
            "prompt_sha256": job["prompt_sha256"],
            "parent_id": job.get("parent_id"),
            "root_id": job.get("root_id"),
            "parent_duration": parent_duration,
            "extend_strategy": str(job.get("extend_strategy") or ""),
            "style_anchor": str(job.get("style_anchor") or ""),
            "camera_motion": str(job.get("camera_motion") or ""),
            "audio_prompt": str(job.get("audio_prompt") or ""),
            "input_url": first_input_url,
            "inputs": inputs,
            "account_ref": account_ref,
            "work_kind": work_kind,
            "claim_kind": claim_kind,
            "dispatch_state": dispatch_state,
            "fencing_token": new_fence,
            "state_version": new_version,
            "queue_snapshot_id": _current_snapshot_id(conn),
            "upstream_receipt_at": int(job.get("upstream_receipt_at") or 0),
            "watchdog_deadline": watchdog_deadline,
            "parent": {
                "account_ref": parent["account_ref"],
                "thread_ref": parent["thread_ref"],
                "media_name": parent.get("provider_ref") or "",
                "duration": float(parent.get("duration") or 0),
            } if parent else None,
            "resume": _job_resume(job),
        },
    }


def claim_jobs(
    cfg,
    worker_id: str,
    *,
    slots: dict | None = None,
    now: float | None = None,
    limit: int = 1,
    claim_kind: str | None = None,
    capacity_epoch: int | None = None,
    snapshot_id: str | None = None,
) -> list[dict]:
    """单事务批量认领：retrieval（已提交/父线程续拍）优先，再 generation。"""
    current = int(time.time() if now is None else now)
    limit = max(1, min(32, int(limit or 1)))
    with _open(cfg, write=True) as conn:
        if _get_setting(conn, "claim_paused", "0") in ("1", "true", "True"):
            return []
        if capacity_epoch is not None:
            try:
                epoch_val = int(capacity_epoch)
            except (TypeError, ValueError):
                epoch_val = 0
            if epoch_val > 0:
                conn.execute(
                    "UPDATE video_workers SET capacity_epoch=MAX(capacity_epoch,?) WHERE worker_id=?",
                    (epoch_val, str(worker_id)),
                )
        _reclaim_expired(conn, current)
        channel = _compute_channel(conn, current)
        if channel["status"] == "off":
            return []
        resume_only = channel["status"] == "maintenance"
        claims: list[dict] = []
        claimed_ids: list[str] = []
        for _ in range(limit):
            ctx = _build_sched_ctx(conn, current, slots)
            picked = _pick_one(
                conn, current, ctx, worker_id,
                claim_kind=claim_kind, resume_only=resume_only,
            )
            if picked is None:
                break
            claim = _apply_claim(conn, picked, worker_id, current)
            if claim is None:
                break
            claims.append(claim)
            claimed_ids.append(str(claim["task"]["id"]))
        if claims:
            changed_ids = _refresh_queue_states(conn, current, bump=False)
            sid = _bump_snapshot(conn, current)
            touch_ids = list(dict.fromkeys([*claimed_ids, *changed_ids]))
            if touch_ids:
                conn.execute(
                    "UPDATE video_jobs SET queue_snapshot_id=? WHERE id IN (%s)" % ",".join("?" * len(touch_ids)),
                    [sid, *touch_ids],
                )
            for item in claims:
                item["queue_snapshot_id"] = sid
                item["task"]["queue_snapshot_id"] = sid
        return claims


def claim_job(
    cfg,
    worker_id: str,
    *,
    slots: dict | None = None,
    now: float | None = None,
    claim_kind: str | None = None,
    capacity_epoch: int | None = None,
    snapshot_id: str | None = None,
) -> dict | None:
    claims = claim_jobs(
        cfg, worker_id, slots=slots, now=now, limit=1, claim_kind=claim_kind,
        capacity_epoch=capacity_epoch, snapshot_id=snapshot_id,
    )
    return claims[0] if claims else None


def has_claimable(cfg, *, now: float | None = None) -> bool:
    """长轮询时的轻量判断：没有到点的排队单或可回收租约，就不必去抢写锁。"""
    current = int(time.time() if now is None else now)
    with _open(cfg) as conn:
        return conn.execute(
            "SELECT 1 FROM video_jobs WHERE "
            "(status='queued' AND COALESCE(deleted_at,0)=0 AND not_before<=?) "
            "OR (status='in_progress' AND lease_until IS NOT NULL AND lease_until<?) LIMIT 1",
            (current, current),
        ).fetchone() is not None


def check_lease(
    conn: sqlite3.Connection,
    job_id: str,
    lease_id: str,
    now: int,
    *,
    fencing_token: int | None = None,
    expected_state_version: int | None = None,
) -> dict:
    job = _job_by_id(conn, job_id)
    if job is None:
        raise VideoTaskError(404, "task_not_found", "任务不存在")
    if job["status"] != "in_progress" or not job.get("lease_id") or not job.get("lease_until"):
        raise VideoTaskError(409, "invalid_lease", "租约无效")
    if str(job["lease_id"]) != str(lease_id):
        raise VideoTaskError(409, "invalid_lease", "租约无效")
    if fencing_token is not None:
        try:
            supplied_fence = int(fencing_token)
        except (TypeError, ValueError):
            raise VideoTaskError(409, "stale_fencing_token", "租约围栏令牌无效")
        if supplied_fence != int(job.get("fencing_token") or 0):
            raise VideoTaskError(409, "stale_fencing_token", "旧 Worker 写入已拒绝")
    if expected_state_version is not None:
        try:
            supplied_version = int(expected_state_version)
        except (TypeError, ValueError):
            raise VideoTaskError(409, "state_version_stale", "状态版本无效")
        if supplied_version != int(job.get("state_version") or 0):
            raise VideoTaskError(409, "state_version_stale", "任务状态版本已变更")
    if int(job["lease_until"]) < int(now):
        raise VideoTaskError(409, "lease_expired", "租约已过期")
    return job


def require_lease(
    cfg,
    job_id: str,
    lease_id: str,
    *,
    fencing_token: int | None = None,
    expected_state_version: int | None = None,
) -> dict:
    with _open(cfg) as conn:
        return check_lease(
            conn, job_id, lease_id, int(time.time()),
            fencing_token=fencing_token, expected_state_version=expected_state_version,
        )


def heartbeat_job(
    cfg,
    job_id: str,
    lease_id: str,
    *,
    stage: str | None = None,
    account_ref: str | None = None,
    thread_ref: str | None = None,
    submitted_at: int | None = None,
    upstream_receipt_at: int | None = None,
    user_bubble_count: int | None = None,
    attachment_count: int | None = None,
    dispatch_state: str | None = None,
    watchdog_deadline: int | None = None,
    fencing_token: int | None = None,
    expected_state_version: int | None = None,
    worker_build: str | None = None,
    now: float | None = None,
) -> dict:
    current = int(time.time() if now is None else now)
    with _open(cfg, write=True) as conn:
        job = check_lease(
            conn, job_id, lease_id, current,
            fencing_token=fencing_token, expected_state_version=expected_state_version,
        )
        state_changed = False
        old_stage = str(job.get("stage") or "")
        effective_stage = str(stage or old_stage)
        submitted_now = bool(int(submitted_at or 0) or int(job.get("submitted_at") or 0))
        lease_ttl = (
            RETRIEVAL_LEASE_SECONDS
            if submitted_now
            else (SUBMIT_LEASE_SECONDS if effective_stage in ("preparing", "sending", "generating") else LEASE_SECONDS)
        )
        new_watchdog = (
            int(watchdog_deadline)
            if watchdog_deadline and current < int(watchdog_deadline) <= current + WATCHDOG_SECONDS * 2
            else current + WATCHDOG_SECONDS
        )
        updates = [
            "lease_until=?", "last_progress_at=?", "watchdog_deadline=?",
            "fencing_token=CASE WHEN COALESCE(fencing_token,0)=0 THEN 1 ELSE fencing_token END",
        ]
        params: list = [current + lease_ttl, current, new_watchdog]
        if stage:
            updates.append("stage=?")
            params.append(str(stage))
            if str(stage) != old_stage:
                state_changed = True
            if stage == "generating" and not int(job.get("upstream_spent") or 0):
                updates.append("upstream_spent=1")
        receipt_ts = int(upstream_receipt_at or submitted_at or 0)
        prior_receipt = int(job.get("upstream_receipt_at") or 0)
        if submitted_at:
            if int(job.get("submitted_at") or 0) != int(submitted_at):
                updates.append("attempt=attempt+1")
                updates.append("retry_count=0")
                state_changed = True
            updates.append("submitted_at=?")
            params.append(int(submitted_at))
        if receipt_ts > 0 and prior_receipt == 0:
            updates.append("upstream_receipt_at=?")
            params.append(receipt_ts)
            state_changed = True
            _event(conn, job_id, "upstream_receipt", str(account_ref or job.get("account_ref") or ""), current)
        if receipt_ts > 0:
            updates.append("work_kind='retrieval',claim_kind='retrieval',dispatch_state='in_progress_retrieval'")
        elif dispatch_state in (DISPATCH_IN_PROGRESS_GENERATION, DISPATCH_IN_PROGRESS_RETRIEVAL):
            updates.append("dispatch_state=?")
            params.append(str(dispatch_state))
        if old_stage != effective_stage or (stage and effective_stage != old_stage):
            state_changed = True
        if str(job.get("dispatch_state") or "") and receipt_ts > 0 and str(job.get("dispatch_state") or "") != DISPATCH_IN_PROGRESS_RETRIEVAL:
            state_changed = True
        if state_changed:
            updates.append("state_version=state_version+1")
        # 已经发给上游的任务，号和对话就钉死了：Worker 再报别的号或对话只记一笔，不改库。
        locked = int(job.get("submitted_at") or 0) > 0 or prior_receipt > 0
        resume_ok = True
        for column, value in (("account_ref", account_ref), ("thread_ref", thread_ref)):
            if not value:
                continue
            stored = str(job.get(column) or "")
            if locked and stored and str(value) != stored:
                resume_ok = False
                _event(conn, job_id, "heartbeat_mismatch", column, current)
                continue
            updates.append(column + "=?")
            params.append(str(value))
        for column, value in (("user_bubble_count", user_bubble_count), ("attachment_count", attachment_count)):
            if value is not None:
                updates.append(column + "=?")
                params.append(int(value))
        sid = _bump_snapshot(conn, current)
        updates.append("queue_snapshot_id=?")
        params.append(sid)
        params.append(job_id)
        conn.execute("UPDATE video_jobs SET %s WHERE id=?" % ",".join(updates), params)
        if stage and str(stage) != old_stage:
            _event(conn, job_id, "heartbeat", str(stage), current)
        updated = _job_by_id(conn, job_id) or {}
        return {
            "lease_id": lease_id,
            "lease_seconds": lease_ttl,
            "lease_until": current + lease_ttl,
            "watchdog_deadline": new_watchdog,
            "dispatch_state": str(updated.get("dispatch_state") or ""),
            "upstream_receipt_at": int(updated.get("upstream_receipt_at") or 0),
            "state_version": int(updated.get("state_version") or 0),
            "fencing_token": int(updated.get("fencing_token") or 0),
            "queue_snapshot_id": sid,
            "cancel_requested": bool(int(job.get("cancel_requested") or 0) or job.get("deleted_at")),
            "resume_ok": resume_ok,
        }


def cancel_job(cfg, job_id: str, *, key_id: str, now: float | None = None) -> dict | None:
    current = int(time.time() if now is None else now)
    with _open(cfg, write=True) as conn:
        job = _job_by_id(conn, job_id)
        if job is None or str(job["key_id"]) != str(key_id) or job.get("deleted_at"):
            return None
        if job["status"] in ("completed", "failed", "cancelled"):
            return {"id": job_id, "status": str(job["status"])}
        if job["status"] == "queued" and not int(job.get("submitted_at") or 0) and not int(job.get("upstream_receipt_at") or 0):
            _cancel_row(conn, job_id, current, "queued")
        elif job["status"] == "in_progress" or int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0):
            # 请求已经发给上游，不再提供停止。中断任务无法撤回上游消耗，也容易丢片。
            raise VideoTaskError(409, "not_cancellable", "任务已发出，不能停止")
        else:
            return {"id": job_id, "status": str(job["status"])}
        return {"id": job_id, "status": "cancelled"}


def admin_cancel_job(
    cfg,
    job_id: str,
    *,
    now: float | None = None,
    operation_id: str | None = None,
) -> dict | None:
    """统一后台取消入口：按任务自身归属校验，不接受外部传入 key_id；写入脱敏审计。"""
    current = int(time.time() if now is None else now)
    job = get_job(cfg, job_id)
    if job is None:
        return None
    before: dict = {}
    try:
        with _open(cfg, write=False) as conn:
            conn.execute("PRAGMA query_only=ON")
            before = _safe_job_state(conn, job, current)
    except Exception:
        before = {}
    base_op = str(operation_id or "").strip() or (
        "legacy_cancel_%s_%s" % (job_id, secrets.token_hex(4))
    )

    def _audit(result_code: str, after_state: dict) -> str:
        audit_id = "aud_" + secrets.token_hex(8)
        with _open(cfg, write=True) as conn:
            op_id = base_op
            if conn.execute(
                "SELECT 1 FROM video_admin_audit WHERE operation_id=?", (op_id,)
            ).fetchone() is not None:
                op_id = base_op[:100] + ":" + secrets.token_hex(4)
            conn.execute(
                "INSERT INTO video_admin_audit(audit_id,operation_id,actor_id,actor_role,source,action,job_id,"
                "before_state,after_state,reason_code,note,payload_hash,result_code,correlation_id,result_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    audit_id, op_id, "legacy_admin", "admin", "legacy_video_tasks_cancel",
                    "cancel", str(job_id), json.dumps(before, ensure_ascii=False),
                    json.dumps(after_state, ensure_ascii=False), "legacy_cancel", "",
                    hashlib.sha256((base_op + str(job_id)).encode("utf-8")).hexdigest(),
                    result_code, "", "", current,
                ),
            )
        return audit_id

    try:
        result = cancel_job(cfg, job_id, key_id=str(job["key_id"]), now=current)
    except VideoTaskError as exc:
        _audit(exc.code, before)
        raise
    after_job = get_job(cfg, job_id) or job
    try:
        with _open(cfg, write=False) as conn:
            conn.execute("PRAGMA query_only=ON")
            after = _safe_job_state(conn, after_job, current)
    except Exception:
        after = before
    _audit(str(result.get("status") or "ok") if isinstance(result, dict) else "ok", after)
    return result


def set_job_asset_id(cfg, job_id: str, asset_id: str) -> bool:
    """只写一次：已有 asset_id 不覆盖，空值时允许失败后重试。"""
    value = str(asset_id or "").strip()
    if not value:
        return False
    with _open(cfg, write=True) as conn:
        cursor = conn.execute(
            "UPDATE video_jobs SET asset_id=? WHERE id=? AND asset_id=''",
            (value, str(job_id)),
        )
        if cursor.rowcount:
            return True
        row = conn.execute(
            "SELECT asset_id FROM video_jobs WHERE id=?", (str(job_id),)
        ).fetchone()
        return bool(row and str(row["asset_id"] or "") == value)


def delete_job(cfg, job_id: str, *, key_id: str, now: float | None = None) -> dict | None:
    """删除只是对用户隐藏并清掉文件；已经发给上游的任务不能靠删除来停止。"""
    current = int(time.time() if now is None else now)
    with _open(cfg, write=True) as conn:
        job = _job_by_id(conn, job_id)
        if job is None or str(job["key_id"]) != str(key_id) or job.get("deleted_at"):
            return None
        if job["status"] == "in_progress" or (
            job["status"] == "queued" and (int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0))
        ):
            raise VideoTaskError(409, "not_cancellable", "任务已发出，不能停止")
        if job["status"] == "queued":
            _cancel_row(conn, job_id, current, "deleted")
        conn.execute("UPDATE video_jobs SET deleted_at=? WHERE id=?", (current, job_id))
        conn.execute("UPDATE video_assets SET is_cleaned=1 WHERE job_id=?", (job_id,))
        conn.execute("DELETE FROM video_inputs WHERE job_id=?", (job_id,))
        _event(conn, job_id, "deleted", "", current)
        return {"id": job_id, "object": "video.deleted", "deleted": True}


def record_asset(cfg, job_id: str, kind: str, *, path: str, bytes_count: int,
                 sha256: str, lease_id: str, now: float | None = None) -> dict:
    """登记一件成品。没完成前，持有当前租约的一方可以覆盖旧文件（重取后预览会重新转）；完成后只读。"""
    current = int(time.time() if now is None else now)
    with _open(cfg, write=True) as conn:
        job = check_lease(conn, job_id, lease_id, current)
        conn.execute(
            "INSERT INTO video_assets(job_id,kind,path,bytes,sha256,created_at,expires_at) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(job_id,kind) DO UPDATE SET path=excluded.path,bytes=excluded.bytes,sha256=excluded.sha256,"
            "is_cleaned=0,created_at=excluded.created_at",
            (job_id, kind, path, int(bytes_count), sha256, current, int(job.get("expires_at") or policy.video_expires_at(current, str(job.get("source") or "api")))),
        )
        _event(conn, job_id, "asset_stored", kind, current)
        return {"kind": kind, "bytes": int(bytes_count), "sha256": sha256, "stored": True}


def complete_job(
    cfg,
    job_id: str,
    lease_id: str,
    video: dict,
    preview: dict,
    thumbnail: dict,
    last_frame: dict | None = None,
    now: float | None = None,
    *,
    fencing_token: int | None = None,
    expected_state_version: int | None = None,
) -> dict:
    current = int(time.time() if now is None else now)
    with _open(cfg, write=True) as conn:
        job = _job_by_id(conn, job_id)
        if job and job["status"] == "completed" and video.get("sha256") and job["sha256"] == video["sha256"]:
            return {"ok": True, "status": "completed", "completed_at": int(job["completed_at"])}
        job = check_lease(
            conn, job_id, lease_id, current,
            fencing_token=fencing_token, expected_state_version=expected_state_version,
        )
        if job.get("deleted_at"):
            _cancel_row(conn, job_id, current, "completed_after_cancel")
            return {"ok": True, "status": "cancelled", "completed_at": None}
        kept_after_cancel = bool(int(job.get("cancel_requested") or 0))
        if not str(video.get("media_name") or "").strip():
            # 改片要靠它在原对话里认出是哪一条，缺了以后就改不了（O24）。
            raise VideoTaskError(400, "bad_request", "缺少 video.media_name")
        assets = {row["kind"]: dict(row) for row in conn.execute(
            "SELECT * FROM video_assets WHERE job_id=? AND is_cleaned=0", (job_id,)
        ).fetchall()}
        required = set(storage.REQUIRED_ASSET_KINDS)
        if not required.issubset(set(assets)):
            raise VideoTaskError(409, "assets_incomplete", "三件套尚未上传完整")
        checks = [("video", video), ("preview", preview), ("thumbnail", thumbnail)]
        if last_frame and "last_frame" in assets:
            checks.append(("last_frame", last_frame))
        for kind, meta in checks:
            if meta.get("sha256") and str(meta["sha256"]) != str(assets[kind]["sha256"]):
                raise VideoTaskError(409, "conflict", "文件摘要不一致")
        size = (int(video.get("width") or 0), int(video.get("height") or 0), float(video.get("duration") or 0))
        sid = _bump_snapshot(conn, current)
        conn.execute(
            "UPDATE video_jobs SET status='completed',stage='done',completed_at=?,failed_at=NULL,"
            "error_code='',error_message='',width=?,height=?,duration=?,bytes=?,sha256=?,has_c2pa=?,provider_ref=?,"
            "user_charged=1,lease_id=NULL,lease_until=NULL,claimed_by='',dispatch_state='completed',"
            "blocked_reason='',blocked_since=0,next_eligible_at=0,watchdog_deadline=0,last_progress_at=?,"
            "state_version=state_version+1,queue_snapshot_id=? WHERE id=?",
            (current, *size, int(assets["video"]["bytes"]), str(assets["video"]["sha256"]),
             1 if video.get("has_c2pa") else 0, str(video.get("media_name") or "")[:200],
             current, sid, job_id),
        )
        conn.execute("UPDATE video_assets SET width=?,height=?,duration=? WHERE job_id=? AND kind='video'", (*size, job_id))
        if kept_after_cancel:
            _event(conn, job_id, "completed_after_cancel", str(job.get("account_ref") or ""), current)
        _event(conn, job_id, "completed", str(job.get("account_ref") or ""), current)
        return {"ok": True, "status": "completed", "completed_at": current}


def fail_job(cfg, job_id: str, lease_id: str, reason: str, *, retry_after: int | None = None,
             message: str = "", now: float | None = None,
             fencing_token: int | None = None, expected_state_version: int | None = None) -> dict:
    """Worker 报告没做成。该重来、该回原对话取、还是直接判失败，都在这里按原因定。"""
    current = int(time.time() if now is None else now)
    reason = str(reason or "unknown")
    with _open(cfg, write=True) as conn:
        job = check_lease(
            conn, job_id, lease_id, current,
            fencing_token=fencing_token, expected_state_version=expected_state_version,
        )
        ref = str(job.get("account_ref") or "")
        sent = int(job.get("submitted_at") or 0) > 0 or int(job.get("upstream_receipt_at") or 0) > 0
        wait = max(0, int(retry_after or 0))
        if message:
            _event(conn, job_id, "worker_note", "%s: %s" % (reason, str(message)[:300]), current)

        def pause_account(blocked_reason: str, *, keep_resume: bool = False) -> None:
            if not ref:
                return
            row = conn.execute(
                "SELECT status,last_error FROM video_pool WHERE account_ref=?",
                (ref,),
            ).fetchone()
            if row is None or str(row["status"]) not in ("ready", "full"):
                return
            conn.execute(
                "UPDATE video_pool SET status='paused',last_error=?,"
                "full_until=CASE WHEN ? THEN full_until ELSE NULL END,updated_at=? "
                "WHERE account_ref=?",
                (blocked_reason, 1 if keep_resume else 0, current, ref),
            )
            _event(conn, job_id, "account_auto_paused", blocked_reason, current)

        if reason == "page_not_ready" and ref:
            count = int(conn.execute(
                "SELECT COUNT(*) FROM video_events WHERE job_id=? AND event='account_auto_paused'",
                (job_id,),
            ).fetchone()[0])
            if count >= MAX_PAGE_NOT_READY_ACCOUNT:
                pause_account("page_not_ready", keep_resume=sent)
        if reason == "auth_redirect" and ref:
            pause_account("relogin", keep_resume=sent)

        def done(status: str) -> dict:
            return {"ok": True, "status": status}

        def requeue(
            *, keep_resume: bool = False, after: int = 0, extra: str = "",
            params: tuple = (), discard_submission: bool = False,
        ) -> dict:
            _requeue_row(
                conn, job, keep_resume=bool(keep_resume or sent), not_before=current + after,
                reason=reason, extra=extra, params=params, now=current,
                discard_submission=discard_submission,
            )
            _event(conn, job_id, "requeued", reason, current)
            _refresh_queue_states(conn, current, bump=True)
            return done("queued")

        if reason == "cancelled" or int(job.get("cancel_requested") or 0) or job.get("deleted_at"):
            _cancel_row(conn, job_id, current, "worker")
            return done("cancelled")
        if reason == "content_policy":
            _fail_row(conn, job_id, "content_policy", current)
            return done("failed")
        if reason == "rate_limited_7d":
            # 上游明确说满额，没有出片：不算一次尝试，也不算上游消耗，换个号重来。
            if ref:
                _event(conn, job_id, "full_switch", ref, current)
            else:
                # 号为空时也算换过一个号，免得 COUNT(DISTINCT detail) 永远停在 1、无限换号
                prior = int(conn.execute(
                    "SELECT COUNT(*) FROM video_events WHERE job_id=? AND event='full_switch'",
                    (job_id,),
                ).fetchone()[0])
                _event(conn, job_id, "full_switch", f"no-account-{prior}", current)
            switches = int(conn.execute(
                "SELECT COUNT(DISTINCT detail) FROM video_events "
                "WHERE job_id=? AND event='full_switch'",
                (job_id,),
            ).fetchone()[0])
            if switches >= MAX_FULL_SWITCHES:
                _fail_row(conn, job_id, FAILURE_CODES[reason], current, "rate_limited_7d")
                return done("failed")
            return requeue(
                keep_resume=False,
                discard_submission=True,
                extra="attempt=MAX(0,attempt-?),upstream_spent=0,",
                params=(1 if sent else 0,),
            )
        if reason == "released":
            # Worker 手上没有能用的号、或正在收工：原样还回来，不计任何次数。
            # 真正的隔离由 Worker 心跳 _egress_ok 完成，不在 released 时误杀号。
            released_count = int(conn.execute(
                "SELECT COUNT(*) FROM video_events "
                "WHERE job_id=? AND event='requeued' AND detail='released'",
                (job_id,),
            ).fetchone()[0])
            if not sent and released_count >= RELEASED_MAX_ATTEMPTS:
                _fail_row(conn, job_id, "account_unavailable", current, reason)
                return done("failed")
            result = requeue(keep_resume=sent, after=wait or 30)
            if released_count + 1 >= RELEASED_MANY_THRESHOLD and not conn.execute(
                "SELECT 1 FROM video_events "
                "WHERE job_id=? AND event='released_many' LIMIT 1",
                (job_id,),
            ).fetchone():
                _event(conn, job_id, "released_many", "", current)
            return result
        if reason == "auth_redirect":
            if ref:
                _event(conn, job_id, "auth_redirect_switch", ref, current)
            else:
                # 号为空时也算换过一个号，防止空号无限换号、COUNT(DISTINCT detail) 永远停在 1
                prior = int(conn.execute(
                    "SELECT COUNT(*) FROM video_events WHERE job_id=? AND event='auth_redirect_switch'",
                    (job_id,),
                ).fetchone()[0])
                _event(conn, job_id, "auth_redirect_switch", f"no-account-{prior}", current)
            switches = int(conn.execute(
                "SELECT COUNT(DISTINCT detail) FROM video_events "
                "WHERE job_id=? AND event='auth_redirect_switch'",
                (job_id,),
            ).fetchone()[0])
            if switches >= MAX_AUTH_REDIRECT or sent:
                _fail_row(conn, job_id, FAILURE_CODES[reason], current, reason)
                return done("failed")
            # 未发出且未达上限：上方已把坏号 pause_account("relogin")，立刻换池中其余健康号重排
            return requeue(
                keep_resume=False,
                discard_submission=True,
                after=wait or 3,
                extra="attempt=MAX(0,attempt-?),upstream_spent=0,",
                params=(1 if sent else 0,),
            )
        if reason == "page_not_ready":
            pause_account("page_not_ready")
            count = int(job.get("not_sent_count") or 0) + 1
            conn.execute(
                "UPDATE video_jobs SET not_sent_count=? WHERE id=?",
                (count, job_id),
            )
            if ref:
                _event(conn, job_id, "upstream_trouble", ref, current)
            if count >= MAX_PAGE_NOT_READY:
                _fail_row(conn, job_id, FAILURE_CODES[reason], current, reason)
                return done("failed")
            return requeue(after=wait or 20)
        if reason in FETCH_REASONS or (reason == "challenge" and sent):
            # 片子已经在上游生成了，只回原对话取，10 秒、2 分钟、10 分钟各试一次。
            count = int(job.get("refetch_count") or 0) + 1
            conn.execute("UPDATE video_jobs SET refetch_count=? WHERE id=?", (count, job_id))
            if reason != "upload_failed":
                _event(conn, job_id, "upstream_trouble", ref, current)
            if count > MAX_REFETCH:
                _fail_row(conn, job_id, "fetch_failed", current, reason)
                return done("failed")
            return requeue(keep_resume=True, after=REFETCH_DELAYS[min(count, len(REFETCH_DELAYS)) - 1])
        if reason in ("not_sent", "region_blocked", "relogin"):
            # 没发出去，或者被地区拦下：换个号再试，满 3 次算失败。
            count = int(job.get("not_sent_count") or 0) + 1
            conn.execute("UPDATE video_jobs SET not_sent_count=?,attempt=MAX(0,attempt-?),upstream_spent=0 WHERE id=?",
                         (count, 1 if sent else 0, job_id))
            if reason in ("not_sent", "relogin"):
                if _is_local_transport_failure(message):
                    _event(conn, job_id, "transport_trouble", ref, current)
                else:
                    _event(conn, job_id, "upstream_trouble", ref, current)
            if count >= MAX_NOT_SENT:
                _fail_row(conn, job_id, FAILURE_CODES[reason], current, reason)
                return done("failed")
            return requeue(
                after=wait or 20,
                discard_submission=(reason == "not_sent"),
            )
        if reason == "challenge":
            count = int(job.get("not_sent_count") or 0) + 1
            conn.execute(
                "UPDATE video_jobs SET not_sent_count=? WHERE id=?",
                (count, job_id),
            )
            if count >= MAX_NOT_SENT:
                _fail_row(conn, job_id, FAILURE_CODES[reason], current, reason)
                return done("failed")
            return requeue(after=wait or 60)
        retried = int(job.get("retry_count") or 0)
        if reason in ("upstream_busy", "unknown") and sent:
            # 已经发给上游：不换号、不重发，只回原对话再看一次。没认出的提示可能只是进度话术，
            # 等成片超时也可能片子还在路上；重发就是第二次消耗（O24）。再不行判失败。
            if not retried:
                return requeue(keep_resume=True, after=wait or (60 if reason == "upstream_busy" else 20),
                               extra="retry_count=1,")
        elif reason == "upstream_busy" and retried < MAX_BUSY_RETRIES:
            return requeue(after=wait or 60, extra="retry_count=retry_count+1,")
        elif reason == "unknown" and not retried:
            return requeue(after=wait or 20, extra="retry_count=1,")
        _fail_row(conn, job_id, FAILURE_CODES.get(reason, "generation_failed"), current, reason)
        return done("failed")


def retry_fetch_job(
    cfg,
    job_id: str,
    *,
    key_id: str | None = None,
    now: float | None = None,
) -> dict | None:
    """视频已在上游生成，只重新取片：保留账号、对话和发送时刻，绝不重新提交。"""
    current = int(time.time() if now is None else now)
    with _open(cfg, write=True) as conn:
        job = _job_by_id(conn, job_id)
        if job is None or job.get("deleted_at"):
            return None
        if key_id is not None and str(job.get("key_id") or "") != str(key_id):
            return None
        if (
            job.get("status") != "failed"
            or job.get("error_code") != "fetch_failed"
            or not int(job.get("submitted_at") or 0)
            or not str(job.get("thread_ref") or "")
        ):
            raise VideoTaskError(409, "not_retryable", "这条任务不能重新取片")
        _requeue_row(
            conn,
            job,
            keep_resume=True,
            not_before=current,
            reason="fetch_failed",
            extra="refetch_count=0,retry_count=0,",
            now=current,
        )
        _event(conn, job_id, "retry_fetch", "", current)
        _refresh_queue_states(conn, current, bump=True)
    return get_job(cfg, job_id)


def get_asset(cfg, job_id: str, kind: str) -> dict | None:
    with _open(cfg) as conn:
        return _row(conn.execute(
            "SELECT * FROM video_assets WHERE job_id=? AND kind=?", (job_id, kind)
        ).fetchone())


def get_input(cfg, job_id: str, idx: int = 0) -> dict | None:
    with _open(cfg) as conn:
        return _row(conn.execute("SELECT * FROM video_inputs WHERE job_id=? AND idx=?", (job_id, int(idx))).fetchone())


def list_inputs(cfg, job_id: str) -> list[dict]:
    with _open(cfg) as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM video_inputs WHERE job_id=? ORDER BY idx", (job_id,)
            ).fetchall()
        ]


def cleanup_plan(cfg, *, now: float) -> tuple[list[dict], set[str]]:
    """(到期该删的文件, 还要留着的文件路径)。kind 为 input 的是首帧；正在跑的任务不动。"""
    files = ("SELECT a.job_id,a.kind,a.path,a.expires_at,j.status FROM video_assets a "
             "JOIN video_jobs j ON j.id=a.job_id WHERE a.is_cleaned=0 "
             "UNION ALL SELECT i.job_id,'input',i.path,i.expires_at,j.status FROM video_inputs i "
             "JOIN video_jobs j ON j.id=i.job_id")
    with _open(cfg) as conn:
        rows = [dict(row) for row in conn.execute(files).fetchall()]
    expired = [row for row in rows if row["expires_at"] < now and row["status"] != "in_progress"]
    gone = {(row["job_id"], row["kind"]) for row in expired}
    return expired, {Path(row["path"]).as_posix() for row in rows if (row["job_id"], row["kind"]) not in gone}


def mark_cleaned(cfg, job_id: str, kind: str) -> None:
    with _open(cfg, write=True) as conn:
        if kind == "input":
            conn.execute("DELETE FROM video_inputs WHERE job_id=?", (job_id,))
        else:
            conn.execute("UPDATE video_assets SET is_cleaned=1 WHERE job_id=? AND kind=?", (job_id, kind))


def _number(value, default=None):
    """Worker 报上来的数字。给错类型就当没有，不让一条坏数据把整次上报打成 500。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return int(number) if number == int(number) else number


def touch_worker(cfg, worker_id: str, *, now: float | None = None) -> None:
    current = int(time.time() if now is None else now)
    with _open(cfg, write=True) as conn:
        conn.execute("UPDATE video_workers SET last_heartbeat=? WHERE worker_id=?", (current, str(worker_id)))


# 节点名：订阅里的名字，地区不限（12-18 竹子定）；PIN-n 是槽位不是节点。
_NODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_COUNTRY_RE = re.compile(r"[A-Z]{2}")


def _clean_node(value) -> str:
    node = str(value or "").strip()
    if not _NODE_RE.fullmatch(node) or node.upper().startswith("PIN-"):
        return ""
    return node


def worker_nodes(cfg) -> list[str]:
    """Worker 上报的订阅节点名（管理台换节点用）。"""
    try:
        nodes = json.loads(get_setting(cfg, "worker_nodes", "[]") or "[]")
    except ValueError:
        return []
    if not isinstance(nodes, list):
        return []
    return [node for node in (_clean_node(item) for item in nodes if isinstance(item, str)) if node]


def get_pool_account(cfg, account_ref: str) -> dict | None:
    with _open(cfg) as conn:
        return _row(
            conn.execute(
                "SELECT * FROM video_pool WHERE account_ref=?",
                (str(account_ref),),
            ).fetchone()
        )


def record_pool(cfg, payload: dict, *, now: float | None = None) -> dict:
    """号池快照。每次上报都是全量：这次没出现的号就是已经移出号库，跟着删掉。"""
    current = int(time.time() if now is None else now)
    worker = payload.get("worker") if isinstance(payload.get("worker"), dict) else {}
    accounts = payload.get("accounts") if isinstance(payload.get("accounts"), list) else None
    nodes = worker.get("nodes") if isinstance(worker.get("nodes"), list) else []
    nodes = list(dict.fromkeys(
        node for node in (_clean_node(item) for item in nodes[:300] if isinstance(item, str)) if node
    ))
    with _open(cfg, write=True) as conn:
        if nodes:  # 空表不覆盖：mihomo 一时读不到不该把管理台的节点清空
            _set_setting(conn, "worker_nodes", json.dumps(nodes[:200], ensure_ascii=False), current)
        pub_key = str(worker.get("import_public_key") or "").strip()
        if pub_key and "BEGIN PUBLIC KEY" in pub_key and "END PUBLIC KEY" in pub_key and len(pub_key) <= 4096:
            _set_setting(conn, "import_public_key", pub_key, current)
        worker_id = str(payload.get("worker_id") or worker.get("worker_id") or "worker")
        conn.execute(
            "INSERT INTO video_workers(worker_id,version,last_heartbeat,free_slots,max_slots,egress_ok,updated_at,"
            "hatch_connections_active,playwright_contexts_active,memory_rss_bytes,memory_limit_bytes,pin_lanes_total,"
            "pin_lanes_free,max_global,max_retrieval_global,pool_revision,capacity_epoch,memory_level) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(worker_id) DO UPDATE SET version=excluded.version,last_heartbeat=excluded.last_heartbeat,"
            "free_slots=excluded.free_slots,max_slots=excluded.max_slots,egress_ok=excluded.egress_ok,updated_at=excluded.updated_at,"
            "hatch_connections_active=excluded.hatch_connections_active,"
            "playwright_contexts_active=excluded.playwright_contexts_active,"
            "memory_rss_bytes=excluded.memory_rss_bytes,memory_limit_bytes=excluded.memory_limit_bytes,"
            "pin_lanes_total=excluded.pin_lanes_total,pin_lanes_free=excluded.pin_lanes_free,"
            "max_global=excluded.max_global,max_retrieval_global=excluded.max_retrieval_global,"
            "pool_revision=excluded.pool_revision,capacity_epoch=excluded.capacity_epoch,memory_level=excluded.memory_level",
            (
                worker_id,
                str(worker.get("version") or ""),
                current,
                int(_number(worker.get("free_slots"), 0)),
                int(_number(worker.get("max_slots"), 0)),
                1 if worker.get("egress_ok", True) else 0,
                current,
                int(_number(worker.get("hatch_connections_active"), 0)),
                int(_number(worker.get("playwright_contexts_active"), 0)),
                int(_number(worker.get("memory_rss_bytes"), 0)),
                int(_number(worker.get("memory_limit_bytes"), 0)),
                int(_number(worker.get("pin_lanes_total"), 0)),
                int(_number(worker.get("pin_lanes_free"), 0)),
                int(_number(worker.get("max_global"), 0)),
                int(_number(worker.get("max_retrieval_global"), 0)),
                int(_number(worker.get("pool_revision"), 0)),
                int(_number(worker.get("capacity_epoch"), 0)),
                str(worker.get("memory_level") or "")[:24],
            ),
        )
        raw_slots = worker.get("slots")
        if isinstance(raw_slots, list):
            slot_seen: list[int] = []
            for raw in raw_slots[:128]:
                if not isinstance(raw, dict):
                    continue
                try:
                    slot = int(raw.get("slot"))
                except (TypeError, ValueError):
                    continue
                if slot < 0 or slot >= 128 or slot in slot_seen:
                    continue
                slot_seen.append(slot)
                node = str(raw.get("node") or "").strip()[:80]
                country = str(raw.get("country") or "").strip().upper()
                if not _COUNTRY_RE.fullmatch(country):
                    country = ""
                status = str(raw.get("status") or "unknown").lower()
                if status not in ("healthy", "down", "unknown"):
                    status = "unknown"
                previous = conn.execute(
                    "SELECT status,bad_until FROM video_slots WHERE worker_id=? AND slot=?",
                    (worker_id, slot),
                ).fetchone()
                if previous is not None and str(previous["status"]) == "down":
                    previous_until = int(previous["bad_until"] or 0)
                    if previous_until > current:
                        status = "down"
                        bad_until = previous_until
                    else:
                        status = "healthy"
                        bad_until = 0
                else:
                    bad_until = int(_number(raw.get("bad_until"), 0))
                conn.execute(
                    "INSERT INTO video_slots(worker_id,slot,node,country,status,bad_until,last_error,free,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(worker_id,slot) DO UPDATE SET node=excluded.node,"
                    "country=excluded.country,status=excluded.status,bad_until=excluded.bad_until,"
                    "last_error=excluded.last_error,free=excluded.free,updated_at=excluded.updated_at",
                    (
                        worker_id,
                        slot,
                        node,
                        country,
                        status,
                        bad_until,
                        str(raw.get("last_error") or "")[:160],
                        int(_number(raw.get("free"), 0)),
                        current,
                    ),
                )
            if slot_seen:
                conn.execute(
                    "DELETE FROM video_slots WHERE worker_id=? AND slot NOT IN (%s)"
                    % ",".join("?" * len(slot_seen)),
                    [worker_id, *slot_seen],
                )
            else:
                conn.execute("DELETE FROM video_slots WHERE worker_id=?", (worker_id,))
        # 旧库没有 worker_id：第一次新 Worker 上报时把这些号归给当前 Worker。
        conn.execute("UPDATE video_pool SET worker_id=? WHERE worker_id=''", (worker_id,))
        seen = []
        for item in accounts or []:
            if not isinstance(item, dict) or not item.get("account_ref"):
                continue
            ref = str(item["account_ref"])
            existing = conn.execute(
                    "SELECT worker_id,status,last_error FROM video_pool WHERE account_ref=?",
                (ref,),
            ).fetchone()
            owner = str(existing["worker_id"] or "") if existing else ""
            if (
                owner
                and owner != worker_id
                and _worker_online_id(conn, owner, current)
            ):
                continue
            # paused/relogin/challenge/disabled 只能由 resume 或重登导入解除；
            # Worker 定期池报里的 ready 不能把云端暂停状态冲掉。
            if existing is not None:
                previous_status = str(existing["status"] or "")
                if previous_status in ACCOUNT_BLOCKED:
                    status = previous_status
                    last_error = str(existing["last_error"] or "")
                else:
                    status = str(item.get("status") or "ready")
                    last_error = str(item.get("last_error") or "")
            else:
                status = str(item.get("status") or "ready")
                last_error = str(item.get("last_error") or "")
            seen.append(ref)
            slot = int(_number(item.get("slot"), -1))
            node = str(item.get("node") or item.get("egress") or "").strip()[:80]
            conn.execute(
                "INSERT INTO video_pool(account_ref,provider,email,status,egress,week_quota,extra_quota,seven_day_count,estimated_limit,full_until,session_expires,renewable,last_success,last_error,updated_at,worker_id,slot,node,remaining_seconds) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(account_ref) DO UPDATE SET provider=excluded.provider,email=CASE WHEN excluded.email<>'' THEN excluded.email ELSE video_pool.email END,status=excluded.status,egress=excluded.egress,week_quota=excluded.week_quota,extra_quota=excluded.extra_quota,seven_day_count=excluded.seven_day_count,estimated_limit=excluded.estimated_limit,full_until=excluded.full_until,session_expires=excluded.session_expires,renewable=excluded.renewable,last_success=excluded.last_success,last_error=excluded.last_error,updated_at=excluded.updated_at,worker_id=excluded.worker_id,slot=excluded.slot,node=excluded.node,remaining_seconds=excluded.remaining_seconds",
                (seen[-1], "muse", str(item.get("email") or ""), status, str(item.get("egress") or ""),
                 _number(item.get("week_quota")), str(item.get("extra_quota") or ""), int(_number(item.get("seven_day_count"), 0)),
                 int(_number(item.get("estimated_limit"), 0)), _number(item.get("full_until")), _number(item.get("session_expires")),
                 1 if item.get("renewable") else 0, _number(item.get("last_success")), last_error[:200],
                 current, worker_id, slot, node, _number(item.get("remaining_seconds"))),
            )
        if accounts is not None:
            if seen:
                conn.execute(
                    "DELETE FROM video_pool WHERE provider='muse' AND worker_id=? AND account_ref NOT IN (%s)"
                    % ",".join("?" * len(seen)),
                    [worker_id, *seen],
                )
            else:
                conn.execute(
                    "DELETE FROM video_pool WHERE provider='muse' AND worker_id=?",
                    (worker_id,),
                )
        for ack in payload.get("command_acks") or []:
            if isinstance(ack, dict) and ack.get("id"):
                cmd_id = str(ack["id"])
                result_text = (
                    (str(ack.get("message") or "").strip()[:200] or "ok")
                    if ack.get("ok", True)
                    else "失败：" + str(ack.get("message") or "")[:200]
                )
                # 加密导入指令 ack 后立即抹空密文 payload（阅后即焚）
                conn.execute(
                    "UPDATE video_commands SET status='acked',acked_at=?,result=?,"
                    "payload=CASE WHEN action='import_account' THEN '' ELSE payload END WHERE id=?",
                    (current, result_text, cmd_id),
                )
                if ack.get("ok", True):
                    cmd_row = conn.execute(
                        "SELECT action, account_ref FROM video_commands WHERE id=?",
                        (cmd_id,),
                    ).fetchone()
                    if cmd_row and cmd_row["account_ref"]:
                        if cmd_row["action"] == "resume":
                            conn.execute(
                                "UPDATE video_pool SET status='ready',last_error='',updated_at=? WHERE account_ref=?",
                                (current, str(cmd_row["account_ref"])),
                            )
                        elif cmd_row["action"] == "pause":
                            conn.execute(
                                "UPDATE video_pool SET status='paused',last_error='admin_paused',updated_at=? WHERE account_ref=?",
                                (current, str(cmd_row["account_ref"])),
                            )
        commands = [dict(row) for row in conn.execute(
            "SELECT id,action,account_ref,payload,created_at AS requested_at FROM video_commands "
            "WHERE status IN ('pending','sent') ORDER BY created_at"
        ).fetchall()]
        conn.execute("UPDATE video_commands SET status='sent' WHERE status='pending'")
        _refresh_queue_states(conn, current, bump=True)
        snap_id = _bump_snapshot(conn, current)
        drain_row = conn.execute(
            "SELECT drain_epoch FROM video_workers WHERE worker_id=?", (worker_id,)
        ).fetchone()
        drain_epoch = int((drain_row["drain_epoch"] if drain_row is not None else 0) or 0)
    for command in commands:
        try:
            extra = json.loads(command.pop("payload") or "{}")
        except ValueError:
            extra = {}
        command.update({key: value for key, value in extra.items() if key not in command})
    return {"ok": True, "commands": commands, "queue_snapshot_id": snap_id, "drain_epoch": drain_epoch}


def set_node_status(
    cfg,
    *,
    worker_id: str,
    slot: int,
    node: str,
    status: str,
    bad_until: int = 0,
    last_error: str = "",
    now: float | None = None,
) -> dict:
    current = int(time.time() if now is None else now)
    if status not in ("healthy", "down", "unknown"):
        raise ValueError("节点状态无效")
    with _open(cfg, write=True) as conn:
        conn.execute(
            "INSERT INTO video_slots(worker_id,slot,node,country,status,bad_until,last_error,free,updated_at) "
            "VALUES(?,?,?,'',?,?,?,?,?) ON CONFLICT(worker_id,slot) DO UPDATE SET "
            "status=excluded.status,bad_until=excluded.bad_until,last_error=excluded.last_error,"
            "updated_at=excluded.updated_at",
            (str(worker_id), int(slot), str(node), status, int(bad_until),
             str(last_error)[:160], current, current),
        )
    return {"worker_id": worker_id, "slot": slot, "node": node,
            "status": status, "bad_until": bad_until}


def queue_command(cfg, action: str, account_ref: str = "", payload: dict | None = None) -> dict:
    if action not in ("pause", "resume", "read_quota", "renew", "repin", "import_account",
                      "node_down", "node_up"):
        raise ValueError("不支持的指令")
    if action == "import_account":
        envelope = (payload or {}).get("envelope")
        if (
            not isinstance(envelope, dict)
            or envelope.get("v") != 1
            or envelope.get("alg") != "RSA-OAEP-256+A256GCM"
            or not all(isinstance(envelope.get(k), str) and envelope.get(k) for k in ("ek", "iv", "ct"))
        ):
            raise ValueError("加密信封格式无效")
        if len(json.dumps(envelope, ensure_ascii=False)) > 65536:
            raise ValueError("加密信封过大")
        payload = {"envelope": {k: envelope[k] for k in ("v", "alg", "ek", "iv", "ct")}}
    if action == "repin":
        node = str((payload or {}).get("node") or "").strip()
        country = str((payload or {}).get("country") or "").strip().upper()
        # 节点、国家都不限地区（12-18 竹子定）：给节点就换到这个节点；只给国家由 Worker 在这个国家里挑节点。
        if node:
            if not _clean_node(node):
                raise ValueError("repin 节点名不对")
            payload = {"node": node}
        elif _COUNTRY_RE.fullmatch(country):
            payload = {"country": country}
        else:
            raise ValueError("repin 要给节点名，或两位国家代码")
    if action in ("node_down", "node_up"):
        node = str((payload or {}).get("node") or "").strip()
        if not _clean_node(node):
            raise ValueError("节点名不对")
        worker_id = str((payload or {}).get("worker_id") or "").strip()
        if not worker_id:
            raise ValueError("缺少 worker_id")
        try:
            slot = int((payload or {}).get("slot"))
        except (TypeError, ValueError):
            raise ValueError("slot 无效")
        hours = max(1, min(168, int((payload or {}).get("hours") or 6)))
        if action == "node_down":
            status = "down"
            bad_until = int(time.time()) + hours * 3600
        else:
            status = "healthy"
            bad_until = 0
        set_node_status(
            cfg,
            worker_id=worker_id,
            slot=slot,
            node=node,
            status=status,
            bad_until=bad_until,
            last_error="admin",
        )
        payload = {"worker_id": worker_id, "slot": slot, "node": node,
                   "status": status, "bad_until": bad_until}
    now = int(time.time())
    command_id = "cmd_" + secrets.token_hex(6)
    with _open(cfg, write=True) as conn:
        conn.execute(
            "INSERT INTO video_commands(id,action,account_ref,payload,status,created_at) VALUES(?,?,?,?,?,?)",
            (command_id, action, account_ref, json.dumps(payload or {}, ensure_ascii=False), "pending", now),
        )
    return {"id": command_id, "action": action, "account_ref": account_ref,
            "payload": payload or {}, "status": "pending", "created_at": now}


def list_commands(cfg) -> list[dict]:
    with _open(cfg) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM video_commands ORDER BY created_at").fetchall()]


def recent_import_commands(cfg, limit: int = 8) -> list[dict]:
    with _open(cfg) as conn:
        rows = conn.execute(
            "SELECT id,status,result,created_at,acked_at FROM video_commands "
            "WHERE action='import_account' ORDER BY created_at DESC LIMIT ?",
            (max(1, min(20, int(limit))),),
        ).fetchall()
        return [dict(row) for row in rows]


def list_events(cfg, job_id: str | None = None) -> list[dict]:
    with _open(cfg) as conn:
        if job_id:
            return [dict(row) for row in conn.execute("SELECT * FROM video_events WHERE job_id=? ORDER BY id", (job_id,)).fetchall()]
        return [dict(row) for row in conn.execute("SELECT * FROM video_events ORDER BY id DESC LIMIT 200").fetchall()]


# ---------- 渠道状态 ----------

def _median_success_seconds(conn: sqlite3.Connection) -> float:
    """最近 20 条成功任务从开工到完成的中位数；样本不够先按 90 秒。"""
    values = [float(row["elapsed"]) for row in conn.execute(
        "SELECT completed_at-started_at AS elapsed FROM video_jobs WHERE status='completed' "
        "AND started_at>0 AND completed_at>started_at ORDER BY completed_at DESC LIMIT 20"
    ).fetchall()]
    return statistics.median(values) if len(values) >= 5 else 90.0


def _wait_seconds(position: int, slots: int, median: float) -> int:
    return int(-(-int(position) // slots) * median) if slots > 0 else 0


def _trouble_since(conn: sqlite3.Connection) -> int | None:
    """最近 3 次结果全是发不出或取不回，而且涉及两个以上独立出口槽位（而非共槽位单节点抖动），多半是上游改版了。"""
    clear_at = _get_setting(conn, "upstream_clear_at", "0")
    rows = conn.execute(
        "SELECT event,detail,created_at FROM video_events WHERE event IN ('completed','upstream_trouble') "
        "AND created_at>? ORDER BY id DESC LIMIT 3", (int(clear_at) if clear_at.isdigit() else 0,)
    ).fetchall()
    if len(rows) < 3 or any(row["event"] == "completed" for row in rows):
        return None
    refs = {str(row["detail"] or "") for row in rows if str(row["detail"] or "")}
    if len(refs) < 2:
        return None
    domains: set[str] = set()
    for ref in refs:
        pool_row = conn.execute(
            "SELECT worker_id,slot FROM video_pool WHERE account_ref=?", (ref,)
        ).fetchone()
        if pool_row is not None and int(pool_row["slot"]) >= 0:
            domains.add(f"slot:{pool_row['worker_id']}:{int(pool_row['slot'])}")
        else:
            domains.add(f"acc:{ref}")
    if len(domains) < 2:
        return None
    return int(rows[0]["created_at"])


def _queue_blocked_counts(conn: sqlite3.Connection, now: int) -> dict[str, int]:
    counts = {
        DISPATCH_BLOCKED_PARENT: 0,
        DISPATCH_BLOCKED_ACCOUNT: 0,
        DISPATCH_BLOCKED_LANE: 0,
        "stale_heartbeat": 0,
        "expired_lease": 0,
        "thread_busy": 0,
        "blocked_queued": 0,
        "unhealthy_inflight": 0,
        "total_blocked": 0,
        "retrieval_ready": 0,
        "generation_ready": 0,
        "active_generation": 0,
        "active_retrieval": 0,
    }
    for row in conn.execute(
        "SELECT status,dispatch_state,blocked_reason,submitted_at,upstream_receipt_at,claim_kind,"
        "mode,parent_id,extend_strategy,lease_until,lease_claimed_at,started_at,last_progress_at "
        "FROM video_jobs WHERE COALESCE(deleted_at,0)=0 AND status IN ('queued','in_progress')"
    ).fetchall():
        item = dict(row)
        status = str(item.get("status") or "")
        if status == "queued":
            state = str(item.get("dispatch_state") or "")
            reason = str(item.get("blocked_reason") or "")
            if state in counts:
                counts[state] += 1
            if reason == "thread_busy":
                counts["thread_busy"] += 1
            if state in BLOCKED_DISPATCH_STATES:
                counts["blocked_queued"] += 1
            if state == DISPATCH_RETRIEVAL_READY:
                counts["retrieval_ready"] += 1
            elif state == DISPATCH_GENERATION_WAITING:
                counts["generation_ready"] += 1
        elif status == "in_progress":
            if (
                str(item.get("claim_kind") or "") == "retrieval"
                or int(item.get("submitted_at") or 0) > 0
                or int(item.get("upstream_receipt_at") or 0) > 0
                or _uses_parent_thread(item)
            ):
                counts["active_retrieval"] += 1
            else:
                counts["active_generation"] += 1
            last_progress = int(item.get("last_progress_at") or item.get("lease_claimed_at") or item.get("started_at") or 0)
            unhealthy = False
            if last_progress and now - last_progress > STALE_HEARTBEAT_SECONDS:
                counts["stale_heartbeat"] += 1
                unhealthy = True
            lease_until = int(item.get("lease_until") or 0)
            if lease_until and lease_until < now:
                counts["expired_lease"] += 1
                unhealthy = True
            if unhealthy:
                counts["unhealthy_inflight"] += 1
    counts["total_blocked"] = counts["blocked_queued"] + counts["unhealthy_inflight"]
    return counts


def _compute_channel(conn: sqlite3.Connection, now: int) -> dict:
    """纯只读计算渠道状态；绝不写库、绝不结算任务。"""
    counts = conn.execute(
        "SELECT COUNT(*) AS total, "
        "SUM(CASE WHEN COALESCE(submitted_at,0)=0 AND NOT (%s) THEN 1 ELSE 0 END) AS waiting, "
        "SUM(CASE WHEN COALESCE(submitted_at,0)>0 OR COALESCE(upstream_receipt_at,0)>0 THEN 1 ELSE 0 END) AS retrieval, "
        "SUM(CASE WHEN COALESCE(submitted_at,0)=0 AND COALESCE(upstream_receipt_at,0)=0 AND (%s) THEN 1 ELSE 0 END) AS parent "
        "FROM video_jobs WHERE status='queued' AND COALESCE(deleted_at,0)=0" % (PARENT_THREAD_SQL, PARENT_THREAD_SQL)
    ).fetchone()
    total_queued = int(counts["total"] or 0)
    blocked_counts = _queue_blocked_counts(conn, now)
    status, reason, eta, wait_seconds = "open", None, None, None
    override = _get_setting(conn, "channel_override", "none")
    workers = _online_workers(conn, now)
    trouble = _trouble_since(conn)
    if override == "off":
        status, reason = "off", "admin"
    elif override == "maintenance":
        text = _get_setting(conn, "maintenance_eta", "")
        status, reason = "maintenance", "admin"
        eta = int(text) if text.isdigit() and int(text) > now else None
    elif not workers:
        status, reason = "maintenance", "worker_offline"
    elif not any(int(item.get("egress_ok") or 0) for item in workers):
        status, reason = "maintenance", "network"
    elif trouble is not None and now - trouble < UPSTREAM_SUSPECT_WINDOW:
        status, reason = "maintenance", "upstream_changed"
    else:
        slots = _total_slots(conn, now)
        if slots > 0:
            wait_seconds = _wait_seconds(total_queued, slots, _median_success_seconds(conn))
            if wait_seconds > 300:
                status = "busy"
        else:
            full = [int(item["full_until"]) for item in _pool_rows(conn, now)
                    if str(item["status"]) not in ACCOUNT_BLOCKED and int(item["full_until"] or 0) > now]
            if full:
                status, reason, eta = "full", "capacity", min(full)
            else:
                status, reason = "maintenance", "accounts"
    inflight = int(conn.execute(
        "SELECT COUNT(*) FROM video_jobs WHERE status='in_progress' AND COALESCE(deleted_at,0)=0"
    ).fetchone()[0] or 0)
    return {
        "object": "video.channel_status",
        "status": status,
        "reason": reason,
        "eta": eta,
        "wait_seconds": wait_seconds,
        "queue_length": total_queued,
        "blocked_count": blocked_counts["total_blocked"],
        "blocked_counts": blocked_counts,
        "retrieval_count": int(counts["retrieval"] or 0),
        "parent_count": int(counts["parent"] or 0),
        "inflight": inflight,
        "updated_at": now,
        "queue_snapshot_id": _current_snapshot_id(conn),
    }


def _debounce(db_key: str, channel: dict, now: int) -> dict:
    """纯只读状态平滑：仅 open -> busy 保持 30s；maintenance 恢复立即生效，绝不掩盖真实恢复。"""
    key = str(db_key or "")
    with _STATE_LOCK:
        state = dict(_CHANNEL_DEBOUNCE.get(key) or {})
        previous = str(state.get("status") or "open")
        candidate = str(state.get("candidate") or "")
        candidate_since = int(state.get("candidate_since") or 0)
        status = str(channel.get("status") or "open")
        if previous == "maintenance" and status in ("open", "busy"):
            previous = status
        if previous == "open" and status == "busy":
            if candidate != "busy" or candidate_since <= 0 or now < candidate_since:
                candidate = "busy"
                candidate_since = now
            if now - candidate_since < 30:
                _CHANNEL_DEBOUNCE[key] = {
                    "status": previous, "candidate": candidate, "candidate_since": candidate_since,
                }
                out = dict(channel)
                out["status"] = "open"
                out["reason"] = None
                out["wait_seconds"] = None
                return out
        state["status"] = status
        state["candidate"] = ""
        state["candidate_since"] = 0
        _CHANNEL_DEBOUNCE[key] = state
        return dict(channel)


def _settle_queue(conn: sqlite3.Connection, channel: dict, now: int) -> int:
    """只在 tick 写事务里结算：渠道关闭取消未提交任务；超时严格按 blocked_since 累计；已提交与父线程绝不被 video_capacity_timeout 误杀。"""
    changed = 0
    if channel["status"] == "off":
        cancelled_ids: list[str] = []
        for row in conn.execute(
            "SELECT id FROM video_jobs WHERE status='queued' AND COALESCE(submitted_at,0)=0 "
            "AND COALESCE(upstream_receipt_at,0)=0 AND COALESCE(deleted_at,0)=0"
        ).fetchall():
            _cancel_row(conn, str(row["id"]), now, "channel_off", bump=False)
            cancelled_ids.append(str(row["id"]))
            changed += 1
        if changed:
            sid = _bump_snapshot(conn, now)
            conn.execute(
                "UPDATE video_jobs SET queue_snapshot_id=? WHERE id IN (%s)" % ",".join("?" * len(cancelled_ids)),
                [sid, *cancelled_ids],
            )
        return changed
    online = bool(_online_workers(conn, now))
    pool = {item["account_ref"]: str(item["status"]) for item in _pool_rows(conn, now)}
    retry_fetch_ats = {
        str(r["job_id"]): int(r["ts"] or 0)
        for r in conn.execute(
            "SELECT e.job_id, MAX(e.created_at) AS ts FROM video_events e "
            "JOIN video_jobs j ON j.id=e.job_id "
            "WHERE j.status='queued' AND (COALESCE(j.submitted_at,0)>0 OR COALESCE(j.upstream_receipt_at,0)>0) "
            "AND e.event='retry_fetch' GROUP BY e.job_id"
        ).fetchall()
    }
    for row in conn.execute(
        "SELECT * FROM video_jobs WHERE status='queued' AND COALESCE(deleted_at,0)=0"
    ).fetchall():
        job = dict(row)
        job_id = str(job["id"])
        submitted = bool(int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0))
        if submitted:
            blocked = online and pool.get(str(job.get("account_ref") or ""), "disabled") in ACCOUNT_BLOCKED
            anchor = max(
                int(job.get("submitted_at") or 0),
                int(job.get("upstream_receipt_at") or 0),
                retry_fetch_ats.get(job_id, 0),
            )
            if anchor > 0 and now - anchor > (RESUME_ACCOUNT_GRACE if blocked else RESUME_WAIT_LIMIT):
                _fail_row(conn, job_id, "fetch_failed", now, "resume_timeout", bump=False)
                changed += 1
            continue
        state = str(job.get("dispatch_state") or "")
        reason = str(job.get("blocked_reason") or "")
        blocked_since = int(job.get("blocked_since") or 0)
        created_at = int(job.get("created_at") or 0)
        if _uses_parent_thread(job):
            # 父线程续拍：只用独立 retrieval 超时窗口，绝不落入 video_capacity_timeout
            if blocked_since > 0 and state in BLOCKED_DISPATCH_STATES:
                waited = now - blocked_since
                if state == DISPATCH_BLOCKED_LANE and reason in ("maintenance", "upstream_changed", "worker_offline", "network", "admin") and waited > MAINTENANCE_WAIT_LIMIT:
                    _fail_row(conn, job_id, "video_maintenance_timeout", now, "parent_lane_timeout", bump=False)
                    changed += 1
                elif waited > PARENT_RETRIEVAL_DEADLINE:
                    _fail_row(conn, job_id, "parent_account_unavailable", now, "parent_retrieval_timeout", bump=False)
                    changed += 1
            continue
        # 普通生成：锚点固定 created_at，不得被状态重算滑动；刚回队任务给固定认领宽限窗
        if state == DISPATCH_GENERATION_WAITING:
            requeued_at = int(job.get("requeued_at") or 0)
            not_before = int(job.get("not_before") or 0)
            grace_until = (max(requeued_at, not_before) + REQUEUE_CLAIM_GRACE) if requeued_at > 0 else 0
            if grace_until and now < grace_until:
                continue
            if created_at > 0 and now - created_at > FULL_WAIT_LIMIT:
                _fail_row(conn, job_id, "video_capacity_timeout", now, "capacity_timeout", bump=False)
                changed += 1
        elif state in BLOCKED_DISPATCH_STATES and blocked_since > 0:
            waited = now - blocked_since
            if state == DISPATCH_BLOCKED_LANE:
                maint_reason = reason in ("maintenance", "upstream_changed", "worker_offline", "network", "admin")
                limit = MAINTENANCE_WAIT_LIMIT if maint_reason else FULL_WAIT_LIMIT
                if waited > limit:
                    code = "video_maintenance_timeout" if maint_reason else "video_capacity_timeout"
                    _fail_row(conn, job_id, code, now, "lane_timeout", bump=False)
                    changed += 1
            elif state == DISPATCH_BLOCKED_ACCOUNT and waited > FULL_WAIT_LIMIT:
                _fail_row(conn, job_id, "video_capacity_timeout", now, "capacity_timeout", bump=False)
                changed += 1
    if changed:
        sid = _bump_snapshot(conn, now)
        conn.execute(
            "UPDATE video_jobs SET queue_snapshot_id=? WHERE status IN ('failed','cancelled') AND COALESCE(queue_snapshot_id,'')<>'' AND failed_at=?",
            (sid, now),
        )
    return changed


def settle_queue_tick(cfg, *, now: float | None = None) -> dict:
    """显式写入式结算（只由 tick / start_ticker 调用）：回收租约 → 刷新状态 → 状态平滑 → 结算超时。"""
    current = int(time.time() if now is None else now)
    db_key = str(database_path(cfg).resolve())
    with _open(cfg, write=True) as conn:
        _reclaim_expired(conn, current)
        _refresh_queue_states(conn, current, bump=True)
        raw = _compute_channel(conn, current)
        channel = _debounce(db_key, raw, current)
        prev_state = _get_setting(conn, "channel_state", "")
        prev_reason = _get_setting(conn, "channel_reason", "")
        if prev_state != channel["status"] or prev_reason != str(channel.get("reason") or ""):
            _set_setting(conn, "channel_state", str(channel["status"]), current)
            _set_setting(conn, "channel_state_since", str(current), current)
            _set_setting(conn, "channel_reason", str(channel.get("reason") or ""), current)
            _event(conn, None, "channel_state", "%s %s" % (channel["status"], channel.get("reason") or ""), current)
        _settle_queue(conn, channel, current)
        _refresh_queue_states(conn, current, bump=True)
        # 结算后再以最终快照返回一致视图
        raw_after = _compute_channel(conn, current)
        channel_after = _debounce(db_key, raw_after, current)
        channel_after["queue_snapshot_id"] = _current_snapshot_id(conn)
        return channel_after


def channel_status(cfg, *, now: float | None = None, force: bool = False) -> dict:
    """公开渠道状态：纯只读，不写库、不结算任务。"""
    current = int(time.time() if now is None else now)
    db_key = str(database_path(cfg).resolve())
    with _open(cfg, write=False) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        try:
            raw = _compute_channel(conn, current)
            channel = _debounce(db_key, raw, current)
            channel["queue_snapshot_id"] = _current_snapshot_id(conn)
            return channel
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass


def purge_terminal_files(cfg) -> list[str]:
    """失败、取消的任务不留文件。Worker 报失败时当场删；云端自己收尾的（租约过期、渠道关闭、
    排队超时）在这里补删，并把登记记成已清。返回删掉的任务 ID。"""
    with _open(cfg) as conn:
        ids = [str(row["job_id"]) for row in conn.execute(
            "SELECT a.job_id FROM video_assets a JOIN video_jobs j ON j.id=a.job_id "
            "WHERE a.is_cleaned=0 AND j.status IN ('failed','cancelled') "
            "UNION SELECT i.job_id FROM video_inputs i JOIN video_jobs j ON j.id=i.job_id "
            "WHERE j.status IN ('failed','cancelled')"
        ).fetchall()]
    for job_id in ids:
        storage.delete_job_files(cfg, job_id)
        with _open(cfg, write=True) as conn:
            conn.execute("UPDATE video_assets SET is_cleaned=1 WHERE job_id=?", (job_id,))
            conn.execute("DELETE FROM video_inputs WHERE job_id=?", (job_id,))
    return ids


def tick(cfg, *, now: float | None = None) -> dict:
    """定时往前推：回收过期租约 → 刷新阻塞态 → 状态平滑 → 结算超时 → 清理失败残留文件。"""
    channel = settle_queue_tick(cfg, now=now)
    purge_terminal_files(cfg)
    return channel


def start_ticker(cfg, interval: float = TICKER_INTERVAL_SECONDS) -> threading.Event:
    """网关里的后台线程，每 5 秒 tick 一次，保证维护恢复后 5 秒内唤醒阻塞任务。"""
    stop = threading.Event()

    def loop() -> None:
        while not stop.wait(interval):
            try:
                tick(cfg)
            except Exception:
                logging.getLogger(__name__).exception("视频定时任务出错")

    threading.Thread(target=loop, name="video-ticker", daemon=True).start()
    return stop


# ---------- 对外字段 ----------

_PROGRESS = {"claimed": 5, "preparing": 10, "sending": 20, "generating": 40,
             "fetching": 80, "transcoding": 90, "uploading": 95}


def _public_state(job: dict) -> tuple[str, str, int]:
    """(状态, 阶段, 进度)。阶段对外只有 queued / generating / fetching / done / failed / cancelled。"""
    status = str(job["status"])
    if status in ("queued", "in_progress") and int(job.get("cancel_requested") or 0):
        return "cancelled", "cancelled", 0
    if status == "completed":
        return status, "done", 100
    if status == "queued":
        return ("in_progress", "fetching", 80) if int(job.get("submitted_at") or 0) else ("queued", "queued", 0)
    if status == "in_progress":
        progress = _PROGRESS.get(str(job.get("stage") or ""), 5)
        return status, "fetching" if progress >= 80 else "generating", progress
    return status, status, 0


def _queue_context(cfg, now: int) -> dict:
    db_key = str(database_path(cfg).resolve())
    with _open(cfg, write=False) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        try:
            sid = _current_snapshot_id(conn)
            raw = _compute_channel(conn, now)
            channel = _debounce(db_key, raw, now)
            channel["queue_snapshot_id"] = sid
            waiting = conn.execute(
                "SELECT id FROM video_jobs WHERE status='queued' AND COALESCE(deleted_at,0)=0 "
                "AND COALESCE(submitted_at,0)=0 AND NOT (%s) ORDER BY created_at,id" % PARENT_THREAD_SQL
            ).fetchall()
            retrieval = conn.execute(
                "SELECT id FROM video_jobs WHERE status='queued' AND COALESCE(deleted_at,0)=0 "
                "AND dispatch_state='retrieval_ready' ORDER BY created_at,id"
            ).fetchall()
            return {
                "snapshot_id": sid,
                "channel": channel,
                "slots": _total_slots(conn, now),
                "median": _median_success_seconds(conn),
                "positions": {row["id"]: index for index, row in enumerate(waiting, 1)},
                "retrieval_positions": {row["id"]: index for index, row in enumerate(retrieval, 1)},
                "blocked_counts": _queue_blocked_counts(conn, now),
                "parent_full": {row["id"]: int(row["full_until"] or 0) for row in conn.execute(
                    "SELECT j.id,a.full_until FROM video_jobs j JOIN video_jobs p ON p.id=j.parent_id "
                    "JOIN video_pool a ON a.account_ref=p.account_ref WHERE j.status='queued' AND (%s)"
                    % PARENT_THREAD_JOIN_SQL
                ).fetchall()},
            }
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass


def _queue_view(job: dict, context: dict, now: int) -> tuple[int | None, int | None, str | None]:
    """排队单的位次、预计还要等几秒、在等什么。同对话改片/延长只能回原号，所以不给位次。"""
    if _uses_parent_thread(job):
        until = context["parent_full"].get(job["id"], 0)
        next_at = int(job.get("next_eligible_at") or 0)
        if next_at > now:
            until = max(until, next_at)
        return None, until - now if until > now else None, "parent"
    if int(job.get("submitted_at") or 0) > 0 or int(job.get("upstream_receipt_at") or 0) > 0:
        state = str(job.get("dispatch_state") or "")
        if state == DISPATCH_RETRIEVAL_READY:
            return None, None, "retrieval"
        if state == DISPATCH_BLOCKED_PARENT:
            return None, None, "parent"
        return None, None, None
    channel = context["channel"]
    position = context["positions"].get(job["id"])
    if channel["status"] in ("open", "busy") and context["slots"] > 0 and position:
        return position, _wait_seconds(position, context["slots"], context["median"]), None
    return None, max(0, int(channel["eta"]) - now) if channel.get("eta") else None, None


def _failure_action(job: dict) -> str:
    code = str(job.get("error_code") or "")
    if str(job.get("status") or "") == "failed":
        if code == "fetch_failed" and int(job.get("submitted_at") or 0):
            return "retry_fetch"
        if code in ("upstream_full", "account_unavailable", "region_blocked", "not_sent"):
            return "switch_account"
        return "manual_retry"
    if int(job.get("submitted_at") or 0):
        return "retry_fetch"
    if code in ("not_sent", "region_blocked", "rate_limited_7d", "relogin"):
        return "switch_account"
    if code in ("challenge", "disabled", "paused"):
        return "account_hold"
    if code in ("upstream_busy", "unknown", "released"):
        return "retry"
    return ""


def _waiting_reason(job: dict, now: int) -> str:
    status = str(job.get("status") or "")
    if status == "queued":
        if int(job.get("not_before") or 0) > now:
            return "backoff"
        state = str(job.get("dispatch_state") or "")
        if state in BLOCKED_DISPATCH_STATES:
            return str(job.get("blocked_reason") or state)
        if int(job.get("submitted_at") or 0) > 0 or int(job.get("upstream_receipt_at") or 0) > 0:
            return "resume"
        if _uses_parent_thread(job):
            return "parent"
        return "queue"
    if status == "in_progress":
        return str(job.get("stage") or "claimed")
    return ""


def job_views(cfg, jobs: list[dict], *, now: float | None = None) -> list[dict]:
    """把任务转成对外字段。排队要用的公共数据一次取齐，列表再长也只算一遍。"""
    current = int(time.time() if now is None else now)
    context = None
    job_ids = [str(job["id"]) for job in jobs]
    assets_by_job: dict[str, set[str]] = {}
    inputs_by_job: dict[str, list[dict]] = {}
    if job_ids:
        placeholders = ",".join("?" * len(job_ids))
        with _open(cfg) as conn:
            for row in conn.execute(
                f"SELECT job_id,kind FROM video_assets WHERE job_id IN ({placeholders}) "
                "AND is_cleaned=0 AND expires_at>=?",
                [*job_ids, current],
            ).fetchall():
                assets_by_job.setdefault(str(row["job_id"]), set()).add(str(row["kind"]))
            for row in conn.execute(
                f"SELECT job_id,idx,role,kind,mime,filename,bytes FROM video_inputs "
                f"WHERE job_id IN ({placeholders}) ORDER BY idx",
                job_ids,
            ).fetchall():
                inputs_by_job.setdefault(str(row["job_id"]), []).append(
                    {
                        "idx": int(row["idx"]),
                        "role": str(row["role"] or "first_frame"),
                        "kind": str(row["kind"] or "image"),
                        "mime": str(row["mime"] or "image/jpeg"),
                        "filename": str(row["filename"] or ""),
                        "bytes": int(row["bytes"] or 0),
                    }
                )
    views = []
    snapshot_id = None
    for job in jobs:
        status, stage, progress = _public_state(job)
        position = eta_seconds = waiting_for = None
        if status == "queued":
            context = context or _queue_context(cfg, current)
            snapshot_id = context["snapshot_id"]
            position, eta_seconds, waiting_for = _queue_view(job, context, current)
        error = None
        if status == "cancelled":
            error = policy.public_failure("cancelled")
        elif status == "failed":
            error = policy.public_failure(job.get("error_code"))
        job_assets = assets_by_job.get(str(job["id"]), set())
        tier, is_expired_flag, cold_expires = video_storage_state(job, current)
        urls = {}
        last_frame_ref = None
        if status == "completed" and tier in ("hot", "cold"):
            for kind in storage.VIDEO_KINDS:
                if kind == "last_frame" and "last_frame" not in job_assets:
                    continue
                urls[kind] = storage.sign(cfg, job["id"], kind, str(job["key_id"]), now=current)[0]
            if "last_frame" in job_assets:
                last_frame_ref = "%s/last_frame" % job["id"]
        width, height = policy.VIDEO_ASPECTS[str(job["ratio"])]
        retry_at = int(job.get("not_before") or 0) or None
        if retry_at is not None and retry_at <= current:
            retry_at = None
        input_summary = inputs_by_job.get(str(job["id"]), [])
        views.append({
            "id": job["id"],
            "object": "video",
            "source": str(job.get("source") or "api"),
            "storage_tier": tier,
            "cold_expires_at": cold_expires,
            "expired": bool(status == "completed" and tier == "expired"),
            "created_at": int(job["created_at"]),
            "started_at": int(job["started_at"]) if job.get("started_at") else None,
            "completed_at": int(job["completed_at"]) if job.get("completed_at") else None,
            "expires_at": int(job["expires_at"]) if job.get("expires_at") else None,
            "error": error,
            "model": policy.VIDEO_MODEL,
            "mode": str(job.get("mode") or "t2v"),
            "ratio": str(job.get("ratio") or "16:9"),
            "extend_strategy": str(job.get("extend_strategy") or "") or None,
            "style_anchor": str(job.get("style_anchor") or "") or None,
            "camera_motion": str(job.get("camera_motion") or "") or None,
            "audio_prompt": str(job.get("audio_prompt") or "") or None,
            "progress": progress,
            "prompt": job["prompt"],
            "remixed_from_video_id": job.get("parent_id"),
            "last_frame_ref": last_frame_ref,
            "inputs": input_summary,
            "seconds": str(int(job["seconds"])),
            "size": "%dx%d" % (int(job.get("width") or width), int(job.get("height") or height)),
            # OpenAI 的状态里没有 cancelled，停止的任务对外是 failed，看 error.code 区分。
            "status": "failed" if status == "cancelled" else status,
            "stage": stage,
            "queue_position": position,
            "eta_seconds": eta_seconds,
            "waiting_for": waiting_for,
            "waiting_reason": _waiting_reason(job, current),
            "work_kind": str(job.get("work_kind") or WORK_KIND_GENERATION),
            "claim_kind": str(job.get("claim_kind") or ""),
            "dispatch_state": str(job.get("dispatch_state") or ""),
            "blocked_reason": str(job.get("blocked_reason") or ""),
            "blocked_since": int(job.get("blocked_since") or 0) or None,
            "next_eligible_at": int(job.get("next_eligible_at") or 0) or None,
            "upstream_receipt_at": int(job.get("upstream_receipt_at") or 0) or None,
            "last_progress_at": int(job.get("last_progress_at") or 0) or None,
            "watchdog_deadline": int(job.get("watchdog_deadline") or 0) or None,
            "state_version": int(job.get("state_version") or 1),
            "queue_snapshot_id": snapshot_id or str(job.get("queue_snapshot_id") or ""),
            "retry_at": retry_at,
            "failure_action": _failure_action(job),
            "can_cancel": status == "queued" and str(job.get("status") or "") == "queued",
            "urls": urls,
        })
    return views


def job_view(cfg, job: dict, *, now: float | None = None) -> dict:
    return job_views(cfg, [job], now=now)[0]


# ---------- 管理台实时队列与救援动作 ----------

def _admin_job_item(
    job: dict,
    now: int,
    *,
    parent: dict | None = None,
    pool_map: dict[str, dict] | None = None,
    slots_map: dict[tuple[str, int], dict] | None = None,
) -> dict:
    status = str(job.get("status") or "")
    submitted = bool(int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0))
    parent_thread = _uses_parent_thread(job)
    parent = parent or {}
    bound_ref = str(job.get("account_ref") or "")
    if not bound_ref and parent_thread:
        bound_ref = str(parent.get("account_ref") or "")
    thread_ref = str(job.get("thread_ref") or "")
    if not thread_ref and parent_thread:
        thread_ref = str(parent.get("thread_ref") or "")
    pool_row = (pool_map or {}).get(bound_ref) or {}
    egress = str(pool_row.get("egress") or "")
    node = str(pool_row.get("node") or "")
    slot_idx = int(pool_row.get("slot") if pool_row.get("slot") is not None else -1)
    worker_id = str(job.get("claimed_by") or pool_row.get("worker_id") or "")
    slot_row = (slots_map or {}).get((str(pool_row.get("worker_id") or ""), slot_idx)) or {}
    lease_claimed_at = int(job.get("lease_claimed_at") or job.get("started_at") or 0)
    lease_age = max(0, now - lease_claimed_at) if status == "in_progress" and lease_claimed_at else None
    last_progress = int(job.get("last_progress_at") or job.get("started_at") or 0)
    stale = bool(status == "in_progress" and last_progress and now - last_progress > STALE_HEARTBEAT_SECONDS)
    lease_until = int(job.get("lease_until") or 0)
    lease_expired = bool(status == "in_progress" and lease_until and lease_until < now)
    error_code = str(job.get("error_code") or "")
    error_safe = ""
    if code_text := policy.FAILURE_TEXT.get(error_code):
        error_safe = str(code_text)
    elif job.get("error_message"):
        error_safe = _scrub_job_text(job.get("error_message"), job, 200)
    claim_kind = str(job.get("claim_kind") or ("retrieval" if submitted or parent_thread else "generation"))
    return {
        "job_id": str(job.get("id") or ""),
        "status": status,
        "stage": str(job.get("stage") or ""),
        "dispatch_state": str(job.get("dispatch_state") or ""),
        "blocked_reason": str(job.get("blocked_reason") or ""),
        "created_at": int(job.get("created_at") or 0),
        "blocked_since": int(job.get("blocked_since") or 0),
        "blocked_reason_since": int(job.get("blocked_reason_since") or 0),
        "next_eligible_at": int(job.get("next_eligible_at") or 0),
        "attempt": int(job.get("attempt") or 0),
        "lease_reclaim_count": int(job.get("lease_reclaim_count") or 0),
        "parent_id": job.get("parent_id"),
        "root_id": job.get("root_id"),
        "account_ref": str(job.get("account_ref") or ""),
        "bound_account_ref": bound_ref,
        "thread_ref_hash": _hash_ref(thread_ref),
        "worker_id": worker_id,
        "claimed_by": str(job.get("claimed_by") or ""),
        "claim_kind": claim_kind,
        "work_kind": str(job.get("work_kind") or "generation"),
        "last_progress_at": int(job.get("last_progress_at") or 0),
        "watchdog_deadline": int(job.get("watchdog_deadline") or 0),
        "lease_until": lease_until,
        "lease_age_seconds": lease_age,
        "stale_heartbeat": stale,
        "lease_expired": lease_expired,
        "upstream_receipt_at": int(job.get("upstream_receipt_at") or 0),
        "submitted_at": int(job.get("submitted_at") or 0),
        "error_code": error_code,
        "error_message_safe": error_safe,
        "egress_lane": {
            "egress": egress,
            "node": node,
            "slot": slot_idx,
            "worker_id": str(pool_row.get("worker_id") or ""),
            "lane_status": str(slot_row.get("status") or ""),
            "country": str(slot_row.get("country") or ""),
        },
        "state_version": int(job.get("state_version") or 1),
        "mode": str(job.get("mode") or ""),
        "ratio": str(job.get("ratio") or ""),
        "seconds": int(job.get("seconds") or 0),
        "user_id": str(job.get("owner_id") or ""),
        "prompt_summary": _prompt_fingerprint(job.get("prompt")),
    }


def admin_queue_list(
    cfg,
    *,
    status: str = "",
    dispatch_state: str = "",
    blocked_reason: str = "",
    account_ref: str = "",
    worker_id: str = "",
    age_gte: int = 0,
    cursor: str = "",
    limit: int = 50,
    now: float | None = None,
    include_metrics: bool = False,
) -> dict:
    current = int(time.time() if now is None else now)
    limit = max(1, min(200, int(limit or 50)))
    status_filter = str(status or "").strip().lower()
    if status_filter in ("", "active"):
        status_sql = " IN ('queued','in_progress')"
        status_params: list = []
    elif status_filter == "all":
        status_sql = ""
        status_params = []
    else:
        status_filter = {"running": "in_progress", "done": "completed"}.get(status_filter, status_filter)
        if status_filter not in ("queued", "in_progress", "completed", "failed", "cancelled"):
            raise VideoTaskError(400, "invalid_status", "任务状态筛选无效")
        status_sql = "=?"
        status_params = [status_filter]
    state_filter = str(dispatch_state or "").strip()
    boolean_state_filter = ""
    if state_filter in ("stale_heartbeat", "expired_lease"):
        boolean_state_filter = state_filter
    elif state_filter and state_filter not in DISPATCH_STATES:
        raise VideoTaskError(400, "invalid_dispatch_state", "调度状态筛选无效")
    reason_filter = str(blocked_reason or "").strip()
    account_filter = str(account_ref or "").strip()
    worker_filter = str(worker_id or "").strip()
    cursor_value = str(cursor or "").strip()
    where: list[str] = ["COALESCE(j.deleted_at,0)=0"]
    params: list = []
    if status_sql:
        where.append("j.status" + status_sql)
        params.extend(status_params)
    if boolean_state_filter == "stale_heartbeat":
        where.append(
            "j.status='in_progress' AND COALESCE(j.last_progress_at,j.lease_claimed_at,j.started_at,0)>0 "
            "AND (? - COALESCE(j.last_progress_at,j.lease_claimed_at,j.started_at,0))>?"
        )
        params.extend([current, STALE_HEARTBEAT_SECONDS])
    elif boolean_state_filter == "expired_lease":
        where.append("j.status='in_progress' AND j.lease_until IS NOT NULL AND j.lease_until<?")
        params.append(current)
    elif state_filter:
        where.append("j.dispatch_state=?")
        params.append(state_filter)
    if reason_filter:
        where.append("(j.blocked_reason=? OR j.blocked_reason LIKE ?)")
        params.extend([reason_filter, "%" + reason_filter + "%"])
    if account_filter:
        where.append("(j.account_ref=? OR j.claimed_by=? OR COALESCE(NULLIF(j.account_ref,''),p.account_ref,'')=?)")
        params.extend([account_filter, account_filter, account_filter])
    if worker_filter:
        where.append("(j.claimed_by=? OR COALESCE(p.worker_id,'')=?)")
        params.extend([worker_filter, worker_filter])
    if age_gte and int(age_gte) > 0:
        where.append("(? - j.created_at)>=?")
        params.extend([current, int(age_gte)])
    with _open(cfg, write=False) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        try:
            sid = _current_snapshot_id(conn)
            blocked_counts = _queue_blocked_counts(conn, current)
            pool_map = {str(r["account_ref"]): dict(r) for r in conn.execute("SELECT * FROM video_pool").fetchall()}
            slots_map = {
                (str(r["worker_id"] or ""), int(r["slot"] or 0)): dict(r)
                for r in conn.execute("SELECT * FROM video_slots").fetchall()
            }
            page_where = list(where)
            page_params = list(params)
            if cursor_value:
                anchor = conn.execute(
                    "SELECT created_at FROM video_jobs WHERE id=?", (cursor_value,)
                ).fetchone()
                if anchor is None:
                    raise VideoTaskError(400, "invalid_cursor", "cursor 无效")
                page_where.append("(j.created_at<? OR (j.created_at=? AND j.id<?))")
                page_params.extend([int(anchor["created_at"]), int(anchor["created_at"]), cursor_value])
            sql = (
                "SELECT j.*, p.account_ref AS parent_account_ref FROM video_jobs j "
                "LEFT JOIN video_jobs p ON p.id=j.parent_id WHERE " + " AND ".join(page_where) +
                " ORDER BY j.created_at DESC, j.id DESC LIMIT ?"
            )
            rows = [dict(r) for r in conn.execute(sql, tuple(page_params + [limit + 1])).fetchall()]
            has_more = len(rows) > limit
            rows = rows[:limit]
            items = []
            for row in rows:
                parent = None
                if row.get("parent_id"):
                    parent = conn.execute(
                        "SELECT id,account_ref,thread_ref,provider_ref,status,dispatch_state,created_at FROM video_jobs WHERE id=?",
                        (str(row["parent_id"]),),
                    ).fetchone()
                    parent = dict(parent) if parent is not None else None
                items.append(_admin_job_item(row, current, parent=parent, pool_map=pool_map, slots_map=slots_map))
            result = {
                "snapshot_id": sid,
                "generated_at": current,
                "state_version": max((int(i.get("state_version") or 0) for i in items), default=0),
                "items": items,
                "blocked_counts": blocked_counts,
                "next_cursor": str(items[-1]["job_id"]) if has_more and items else None,
            }
            if include_metrics:
                result["metrics"] = _admin_queue_metrics_conn(conn, current, sid)
            return result
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass


def admin_queue_detail(cfg, job_id: str, *, events_limit: int = 100, now: float | None = None) -> dict:
    current = int(time.time() if now is None else now)
    events_limit = max(1, min(100, int(events_limit or 100)))
    with _open(cfg, write=False) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        try:
            sid = _current_snapshot_id(conn)
            row = conn.execute("SELECT * FROM video_jobs WHERE id=?", (str(job_id),)).fetchone()
            if row is None or (row["deleted_at"] if "deleted_at" in row.keys() else None):
                raise VideoTaskError(404, "task_not_found", "任务不存在")
            job = dict(row)
            pool_map = {str(r["account_ref"]): dict(r) for r in conn.execute("SELECT * FROM video_pool").fetchall()}
            slots_map = {
                (str(r["worker_id"] or ""), int(r["slot"] or 0)): dict(r)
                for r in conn.execute("SELECT * FROM video_slots").fetchall()
            }
            parent = None
            if job.get("parent_id"):
                prow = conn.execute(
                    "SELECT id,account_ref,thread_ref,provider_ref,status,dispatch_state,created_at FROM video_jobs WHERE id=?",
                    (str(job["parent_id"]),),
                ).fetchone()
                parent = dict(prow) if prow is not None else None
            item = _admin_job_item(job, current, parent=parent, pool_map=pool_map, slots_map=slots_map)
            parent_chain: list[dict] = []
            seen: set[str] = {str(job_id)}
            walk = str(job.get("parent_id") or "")
            while walk and walk not in seen and len(parent_chain) < 10:
                seen.add(walk)
                prow = conn.execute("SELECT * FROM video_jobs WHERE id=?", (walk,)).fetchone()
                if prow is None:
                    break
                pjob = dict(prow)
                parent_chain.append({
                    "job_id": str(pjob.get("id") or ""),
                    "status": str(pjob.get("status") or ""),
                    "dispatch_state": str(pjob.get("dispatch_state") or ""),
                    "account_ref": str(pjob.get("account_ref") or ""),
                    "thread_ref_hash": _hash_ref(str(pjob.get("thread_ref") or "")),
                    "provider_ref": str(pjob.get("provider_ref") or ""),
                    "created_at": int(pjob.get("created_at") or 0),
                })
                walk = str(pjob.get("parent_id") or "")
            ev_rows = conn.execute(
                "SELECT id,event,detail,created_at FROM video_events WHERE job_id=? ORDER BY id DESC LIMIT ?",
                (str(job_id), events_limit),
            ).fetchall()
            events = [
                {
                    "id": int(ev["id"] or 0),
                    "event": str(ev["event"] or ""),
                    "detail": _scrub_job_text(ev["detail"], job, 240),
                    "created_at": int(ev["created_at"] or 0),
                }
                for ev in reversed(ev_rows)
            ]
            lease_claimed_at = int(job.get("lease_claimed_at") or job.get("started_at") or 0)
            active = str(job.get("status") or "") == "in_progress" and bool(job.get("lease_id"))
            lease = {
                "active": active,
                "lease_id": str(job.get("lease_id") or "")[:8] if job.get("lease_id") else "",
                "worker_id": str(job.get("claimed_by") or ""),
                "lease_until": int(job.get("lease_until") or 0),
                "lease_age_seconds": max(0, current - lease_claimed_at) if active and lease_claimed_at else None,
                "watchdog_deadline": int(job.get("watchdog_deadline") or 0),
                "fencing_token": int(job.get("fencing_token") or 0),
                "stale_heartbeat": item["stale_heartbeat"],
                "expired_lease": item["lease_expired"],
            }
            job_safe = {
                "id": item["job_id"],
                "status": item["status"],
                "stage": item["stage"],
                "dispatch_state": item["dispatch_state"],
                "blocked_reason": item["blocked_reason"],
                "mode": item["mode"],
                "ratio": item["ratio"],
                "seconds": item["seconds"],
                "source": str(job.get("source") or ""),
                "work_kind": item["work_kind"],
                "claim_kind": item["claim_kind"],
                "attempt": item["attempt"],
                "lease_reclaim_count": item["lease_reclaim_count"],
                "refetch_count": int(job.get("refetch_count") or 0),
                "cancel_requested": bool(int(job.get("cancel_requested") or 0)),
                "upstream_spent": int(job.get("upstream_spent") or 0),
                "user_charged": int(job.get("user_charged") or 0),
                "parent_id": job.get("parent_id"),
                "root_id": job.get("root_id"),
                "account_ref": item["account_ref"],
                "bound_account_ref": item["bound_account_ref"],
                "thread_ref_hash": item["thread_ref_hash"],
                "provider_ref": str(job.get("provider_ref") or ""),
                "prompt_sha256": str(job.get("prompt_sha256") or ""),
                "prompt_summary": item["prompt_summary"],
                "created_at": int(job.get("created_at") or 0),
                "started_at": int(job.get("started_at") or 0) or None,
                "completed_at": int(job.get("completed_at") or 0) or None,
                "failed_at": int(job.get("failed_at") or 0) or None,
                "submitted_at": int(job.get("submitted_at") or 0) or None,
                "upstream_receipt_at": int(job.get("upstream_receipt_at") or 0) or None,
                "last_progress_at": int(job.get("last_progress_at") or 0) or None,
                "watchdog_deadline": int(job.get("watchdog_deadline") or 0) or None,
                "lease_claimed_at": lease_claimed_at or None,
                "state_version": int(job.get("state_version") or 1),
                "queue_snapshot_id": sid,
                "error_code": item["error_code"],
                "error_message_safe": item["error_message_safe"],
            }
            return {
                **item,
                "snapshot_id": sid,
                "generated_at": current,
                "state_version": int(job.get("state_version") or 1),
                "job": job_safe,
                "parent_chain": parent_chain,
                "lease": lease,
                "events": events,
            }
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass


_MEMORY_LEVEL_SEVERITY = {
    "drain": 3,
    "stop_generation": 2,
    "pause_expand": 1,
    "normal": 0,
}


def _aggregate_memory_level(active_workers: list[dict]) -> str:
    level = "normal"
    rank = 0
    for worker in active_workers:
        candidate = str(worker.get("memory_level") or "").strip().lower()
        candidate_rank = _MEMORY_LEVEL_SEVERITY.get(candidate, 0)
        if candidate_rank > rank:
            level = candidate
            rank = candidate_rank
    return level


def _admin_queue_metrics_conn(conn: sqlite3.Connection, current: int, sid: str) -> dict:
    counts = _queue_blocked_counts(conn, current)
    pool_rows = [dict(r) for r in conn.execute("SELECT * FROM video_pool").fetchall()]
    accounts_total = len(pool_rows)
    accounts_ready = 0
    accounts_blocked = 0
    for item in pool_rows:
        status = str(item.get("status") or "")
        if status in ACCOUNT_BLOCKED:
            accounts_blocked += 1
        full_until = int(item.get("full_until") or 0)
        if status in ("ready", "ok", "idle") and (not full_until or full_until <= current):
            accounts_ready += 1
    workers = [dict(r) for r in conn.execute("SELECT * FROM video_workers ORDER BY last_heartbeat DESC").fetchall()]
    online_ids = _online_worker_ids(conn, current)
    online_workers = [w for w in workers if str(w.get("worker_id") or "") in online_ids]
    active_workers = online_workers or (workers[:1] if workers else [])
    hatch_active = sum(int(w.get("hatch_connections_active") or 0) for w in active_workers)
    playwright_active = sum(int(w.get("playwright_contexts_active") or 0) for w in active_workers)
    memory_rss = sum(int(w.get("memory_rss_bytes") or 0) for w in active_workers)
    memory_limit = sum(int(w.get("memory_limit_bytes") or 0) for w in active_workers)
    if memory_limit <= 0:
        try:
            memory_limit = int(os.environ.get("BAMPIAO_MEMORY_LIMIT_BYTES", "0") or 0)
        except ValueError:
            memory_limit = 0
    pin_total = sum(int(w.get("pin_lanes_total") or 0) for w in active_workers)
    pin_free = sum(int(w.get("pin_lanes_free") or 0) for w in active_workers)
    if pin_total <= 0:
        distinct_slots = conn.execute("SELECT COUNT(DISTINCT worker_id || ':' || slot) FROM video_slots").fetchone()[0]
        pin_total = int(distinct_slots or 12)
    memory_level = _aggregate_memory_level(active_workers)
    return {
        "snapshot_id": sid,
        "generated_at": current,
        "generation_active": counts["active_generation"],
        "retrieval_active": counts["active_retrieval"],
        "blocked_parent": counts[DISPATCH_BLOCKED_PARENT],
        "blocked_account": counts[DISPATCH_BLOCKED_ACCOUNT],
        "blocked_lane": counts[DISPATCH_BLOCKED_LANE],
        "stale_heartbeat": counts["stale_heartbeat"],
        "expired_lease": counts["expired_lease"],
        "accounts_ready": accounts_ready,
        "accounts_total": accounts_total,
        "accounts_blocked": accounts_blocked,
        "pin_lanes_total": pin_total,
        "pin_lanes_free": pin_free,
        "hatch_connections_active": hatch_active,
        "playwright_contexts_active": playwright_active,
        "memory_rss_bytes": memory_rss,
        "memory_limit_bytes": memory_limit,
        "memory_level": memory_level,
        "workers_online": len(online_workers),
        "blocked_counts": counts,
    }


def _admin_queue_workers_conn(conn: sqlite3.Connection, current: int) -> list[dict]:
    online_ids = _online_worker_ids(conn, current)
    rows = [dict(r) for r in conn.execute("SELECT * FROM video_workers ORDER BY last_heartbeat DESC").fetchall()]
    result: list[dict] = []
    for w in rows:
        worker_id = str(w.get("worker_id") or "")
        result.append({
            "worker_id": worker_id,
            "version": str(w.get("version") or ""),
            "last_heartbeat": int(w.get("last_heartbeat") or 0),
            "online": worker_id in online_ids,
            "free_slots": int(w.get("free_slots") or 0),
            "max_slots": int(w.get("max_slots") or 0),
            "max_global": int(w.get("max_global") or 0),
            "max_retrieval_global": int(w.get("max_retrieval_global") or 0),
            "egress_ok": bool(w.get("egress_ok", 0)),
            "hatch_connections_active": int(w.get("hatch_connections_active") or 0),
            "playwright_contexts_active": int(w.get("playwright_contexts_active") or 0),
            "memory_rss_bytes": int(w.get("memory_rss_bytes") or 0),
            "memory_limit_bytes": int(w.get("memory_limit_bytes") or 0),
            "memory_level": str(w.get("memory_level") or "normal").strip().lower() or "normal",
            "pin_lanes_total": int(w.get("pin_lanes_total") or 0),
            "pin_lanes_free": int(w.get("pin_lanes_free") or 0),
            "drain_epoch": int(w.get("drain_epoch") or 0),
        })
    return result


def admin_queue_metrics(cfg, now: float | None = None, *, include_workers: bool = False) -> dict:
    current = int(time.time() if now is None else now)
    with _open(cfg, write=False) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        try:
            sid = _current_snapshot_id(conn)
            data = _admin_queue_metrics_conn(conn, current, sid)
            if include_workers:
                data["workers"] = _admin_queue_workers_conn(conn, current)
            return data
        finally:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass


def _safe_job_state(conn: sqlite3.Connection, job: dict, now: int) -> dict:
    parent = None
    if job.get("parent_id"):
        prow = conn.execute(
            "SELECT id,account_ref,thread_ref,provider_ref,status,dispatch_state,created_at FROM video_jobs WHERE id=?",
            (str(job["parent_id"]),),
        ).fetchone()
        parent = dict(prow) if prow is not None else None
    pool_map = {str(r["account_ref"]): dict(r) for r in conn.execute("SELECT * FROM video_pool").fetchall()}
    slots_map = {
        (str(r["worker_id"] or ""), int(r["slot"] or 0)): dict(r)
        for r in conn.execute("SELECT * FROM video_slots").fetchall()
    }
    item = _admin_job_item(job, now, parent=parent, pool_map=pool_map, slots_map=slots_map)
    return {
        "job_id": item["job_id"],
        "status": item["status"],
        "stage": item["stage"],
        "dispatch_state": item["dispatch_state"],
        "blocked_reason": item["blocked_reason"],
        "blocked_since": item["blocked_since"],
        "blocked_reason_since": item["blocked_reason_since"],
        "next_eligible_at": item["next_eligible_at"],
        "account_ref": item["account_ref"],
        "bound_account_ref": item["bound_account_ref"],
        "claim_kind": item["claim_kind"],
        "work_kind": item["work_kind"],
        "worker_id": item["worker_id"],
        "claimed_by": item["claimed_by"],
        "submitted_at": item["submitted_at"],
        "upstream_receipt_at": item["upstream_receipt_at"],
        "lease_until": item["lease_until"],
        "watchdog_deadline": item["watchdog_deadline"],
        "last_progress_at": item["last_progress_at"],
        "state_version": item["state_version"],
        "fence": int(job.get("fencing_token") or 0),
        "cancel_requested": bool(int(job.get("cancel_requested") or 0)),
        "upstream_spent": int(job.get("upstream_spent") or 0),
        "lease_reclaim_count": int(job.get("lease_reclaim_count") or 0),
        "error_code": item["error_code"],
        "error_message_safe": item["error_message_safe"],
        "queue_snapshot_id": str(job.get("queue_snapshot_id") or _current_snapshot_id(conn)),
    }


def _pool_account_eligible(conn: sqlite3.Connection, account_ref: str, now: int) -> tuple[bool, str]:
    ref = str(account_ref or "").strip()
    if not ref:
        return False, "account_ref_required"
    row = conn.execute("SELECT * FROM video_pool WHERE account_ref=?", (ref,)).fetchone()
    if row is None:
        return False, "account_not_found"
    item = dict(row)
    status = str(item.get("status") or "")
    if status in ACCOUNT_BLOCKED:
        return False, "account_blocked"
    if status != "ready":
        return False, "account_not_ready"
    full_until = int(item.get("full_until") or 0)
    if full_until > now:
        return False, "account_full"
    online = _online_worker_ids(conn, now)
    slot_health = _slot_health_map(conn, now)
    blocked_nodes = set(_blocked_nodes(conn, now))
    if not _account_usable(item, _slot_for(item, slot_health), online, now, blocked_nodes):
        return False, "account_lane_unavailable"
    return True, ""


def _record_admin_conflict_audit(
    cfg,
    *,
    job_id: str,
    action: str,
    original_operation_id: str,
    actor_id: str,
    actor_role: str,
    source: str,
    correlation_id: str,
    reason_code: str,
    note: str,
    payload_hash: str,
    exc: VideoTaskError,
    now: int,
) -> str:
    audit_id = "aud_conflict_" + secrets.token_hex(6)
    conflict_operation_id = f"conflict:{original_operation_id}:{secrets.token_hex(4)}"
    safe_message = _redact_text(exc.message, 240)
    result_payload = {
        "original_operation_id": original_operation_id,
        "http_status": 409,
        "error_code": str(exc.code or ""),
        "message": safe_message,
        "action": action,
        "job_id": str(job_id),
    }
    if isinstance(exc.extra, dict) and exc.extra:
        result_payload["extra"] = exc.extra
    with _open(cfg, write=True) as conn:
        conn.execute(
            "INSERT INTO video_admin_audit(audit_id,operation_id,actor_id,actor_role,source,action,job_id,"
            "before_state,after_state,reason_code,note,payload_hash,result_code,correlation_id,result_json,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                audit_id,
                conflict_operation_id,
                actor_id,
                actor_role,
                source,
                action,
                str(job_id),
                "",
                "",
                reason_code,
                note,
                payload_hash,
                str(exc.code or "conflict"),
                correlation_id,
                json.dumps(result_payload, ensure_ascii=False),
                int(now),
            ),
        )
    return audit_id


@contextmanager
def _admin_action_conn(
    cfg,
    *,
    job_id: str,
    action: str,
    operation_id: str,
    dry_run: bool,
    actor_id: str,
    actor_role: str,
    source: str,
    correlation_id: str,
    reason_code: str,
    note: str,
    payload_hash: str,
    now: int,
) -> Iterator[sqlite3.Connection]:
    try:
        with _open(cfg, write=True) as conn:
            yield conn
    except VideoTaskError as exc:
        if exc.status == 409 and not dry_run:
            try:
                _record_admin_conflict_audit(
                    cfg,
                    job_id=str(job_id),
                    action=action,
                    original_operation_id=operation_id,
                    actor_id=actor_id,
                    actor_role=actor_role,
                    source=source,
                    correlation_id=correlation_id,
                    reason_code=reason_code,
                    note=note,
                    payload_hash=payload_hash,
                    exc=exc,
                    now=now,
                )
            except Exception as audit_exc:
                logging.getLogger(__name__).warning("409 冲突审计落库失败 job_id=%s action=%s err=%s", job_id, action, audit_exc)
        raise


def admin_queue_action(
    cfg,
    job_id: str,
    payload: dict,
    *,
    actor_id: str = "",
    actor_role: str = "platform_admin",
    source: str = "admin_api",
    correlation_id: str = "",
    now: float | None = None,
) -> dict:
    current = int(time.time() if now is None else now)
    data = dict(payload or {})
    action = str(data.get("action") or "").strip()
    if action not in ADMIN_ACTION_WHITELIST:
        raise VideoTaskError(400, "invalid_action", "不支持的救援动作")
    operation_id = str(data.get("operation_id") or "").strip()
    if not operation_id or len(operation_id) > 128:
        raise VideoTaskError(400, "missing_operation_id", "缺少 operation_id")
    expected_snapshot_id = str(data.get("expected_snapshot_id") or "").strip()
    if len(expected_snapshot_id) > 64:
        raise VideoTaskError(400, "invalid_expected_snapshot", "expected_snapshot_id 无效")
    raw_version = data.get("expected_state_version")
    if isinstance(raw_version, bool) or raw_version in (None, ""):
        raise VideoTaskError(400, "missing_expected_state_version", "缺少 expected_state_version")
    try:
        expected_version = int(raw_version)
    except (TypeError, ValueError):
        raise VideoTaskError(400, "invalid_expected_state_version", "expected_state_version 无效")
    reason_code = str(data.get("reason_code") or "")[:80]
    note = _redact_text(data.get("note"), 240)
    dry_run = bool(data.get("dry_run", False))
    hash_source = {
        "job_id": str(job_id),
        "action": action,
        "dry_run": dry_run,
        "expected_snapshot_id": expected_snapshot_id,
        "expected_state_version": expected_version,
        "account_ref": str(data.get("account_ref") or ""),
        "worker_id": str(data.get("worker_id") or ""),
        "lease_id": str(data.get("lease_id") or ""),
        "fencing_token": data.get("fencing_token"),
        "reason_code": reason_code,
        "note": note,
    }
    payload_hash = hashlib.sha256(
        json.dumps(hash_source, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    with _admin_action_conn(
        cfg,
        job_id=str(job_id),
        action=action,
        operation_id=operation_id,
        dry_run=dry_run,
        actor_id=actor_id,
        actor_role=actor_role,
        source=source,
        correlation_id=correlation_id,
        reason_code=reason_code,
        note=note,
        payload_hash=payload_hash,
        now=current,
    ) as conn:
        if not dry_run:
            existing = conn.execute(
                "SELECT * FROM video_admin_audit WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if existing is not None:
                if str(existing["payload_hash"] or "") != payload_hash:
                    raise VideoTaskError(409, "operation_id_conflict", "同一 operation_id 对应不同请求")
                try:
                    saved = json.loads(str(existing["result_json"] or "{}"))
                except ValueError:
                    saved = {}
                saved["idempotent_replay"] = True
                return saved
        current_sid = _current_snapshot_id(conn)
        # P0-1：全局 qs_ 仅作观测回传，不阻断无关心跳；任务域乐观锁以 expected_state_version 为核心。
        row = conn.execute("SELECT * FROM video_jobs WHERE id=?", (str(job_id),)).fetchone()
        if row is None or row["deleted_at"]:
            raise VideoTaskError(404, "task_not_found", "任务不存在")
        job = dict(row)
        if int(job.get("state_version") or 1) != expected_version:
            raise VideoTaskError(
                409, "state_version_stale", "任务状态版本已变化，请刷新后重试",
                extra={"state_version": int(job.get("state_version") or 1), "snapshot_id": current_sid},
            )
        before = _safe_job_state(conn, job, current)
        target_worker = ""
        plan_detail = ""
        if action == "reassign_account":
            target_ref = str(data.get("account_ref") or "").strip()
            if bool(int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0)):
                raise VideoTaskError(409, "invalid_action_state", "已提交任务账号与对话已绑定，不可换号")
            if _uses_parent_thread(job):
                raise VideoTaskError(409, "invalid_action_state", "父线程续拍绑定父账号，不可换号")
            if str(job.get("status") or "") in ("completed", "failed", "cancelled"):
                raise VideoTaskError(409, "invalid_action_state", "终态任务不可换号")
            ok, why = _pool_account_eligible(conn, target_ref, current)
            if not ok:
                raise VideoTaskError(409, why, "目标账号不可用：%s" % why)
            plan_detail = "%s->%s" % (str(job.get("account_ref") or "-"), target_ref)
            if not dry_run:
                if str(job.get("status") or "") == "in_progress":
                    conn.execute(
                        "UPDATE video_jobs SET status='queued',stage='queued',account_ref=?,lease_id=NULL,lease_until=NULL,"
                        "claimed_by='',not_before=0,blocked_reason='',blocked_since=0,next_eligible_at=0,"
                        "watchdog_deadline=0,lease_claimed_at=0,work_kind='generation',claim_kind='generation',"
                        "dispatch_state='generation_waiting',fencing_token=fencing_token+1,claim_epoch=claim_epoch+1,"
                        "state_version=state_version+1,last_progress_at=?,requeued_at=? WHERE id=?",
                        (target_ref, current, current, job_id),
                    )
                else:
                    conn.execute(
                        "UPDATE video_jobs SET account_ref=?,not_before=0,blocked_reason='',blocked_since=0,"
                        "next_eligible_at=0,dispatch_state='generation_waiting',state_version=state_version+1,"
                        "last_progress_at=?,requeued_at=? WHERE id=?",
                        (target_ref, current, current, job_id),
                    )
                _event(conn, job_id, "admin_reassign_account", plan_detail, current)
        elif action == "requeue_retrieval":
            if not bool(int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0)):
                raise VideoTaskError(409, "not_submitted", "尚未提交到上游的任务不能重派取片")
            if str(job.get("status") or "") == "completed":
                raise VideoTaskError(409, "invalid_action_state", "已完成任务不可重派取片")
            if str(job.get("status") or "") == "cancelled":
                raise VideoTaskError(409, "invalid_action_state", "已取消任务不可重派取片")
            plan_detail = "account=%s epoch=%d" % (str(job.get("account_ref") or ""), int(job.get("claim_epoch") or 0) + 1)
            if not dry_run:
                conn.execute(
                    "UPDATE video_jobs SET status='queued',stage='queued',lease_id=NULL,lease_until=NULL,claimed_by='',"
                    "not_before=0,error_code='',error_message='',failed_at=NULL,work_kind='retrieval',claim_kind='retrieval',"
                    "dispatch_state='retrieval_ready',blocked_reason='',blocked_since=0,next_eligible_at=0,"
                    "watchdog_deadline=0,lease_claimed_at=0,refetch_count=0,retry_count=0,"
                    "fencing_token=fencing_token+1,claim_epoch=claim_epoch+1,state_version=state_version+1,"
                    "upstream_receipt_at=CASE WHEN COALESCE(upstream_receipt_at,0)=0 THEN submitted_at ELSE upstream_receipt_at END,"
                    "last_progress_at=? WHERE id=?",
                    (current, job_id),
                )
                _event(conn, job_id, "admin_requeue_retrieval", plan_detail, current)
        elif action == "clear_lease":
            if str(job.get("status") or "") != "in_progress" or not job.get("lease_id"):
                raise VideoTaskError(409, "invalid_action_state", "任务当前没有执行租约")
            lease_until = int(job.get("lease_until") or 0)
            watchdog_deadline = int(job.get("watchdog_deadline") or 0)
            last_progress = int(job.get("last_progress_at") or job.get("started_at") or 0)
            expired = (lease_until and lease_until < current) or (watchdog_deadline and watchdog_deadline < current) or (
                last_progress and current - last_progress > STALE_HEARTBEAT_SECONDS
            )
            if not expired:
                raise VideoTaskError(409, "lease_not_expired", "租约尚未过期且心跳正常，不能清锁")
            if data.get("fencing_token") is not None and int(data.get("fencing_token")) != int(job.get("fencing_token") or 0):
                raise VideoTaskError(409, "stale_fencing_token", "fencing_token 不匹配")
            if data.get("lease_id") and str(data.get("lease_id")) != str(job.get("lease_id") or ""):
                raise VideoTaskError(409, "lease_mismatch", "lease_id 不匹配当前租约")
            if data.get("worker_id") and str(data.get("worker_id")) != str(job.get("claimed_by") or ""):
                raise VideoTaskError(409, "lease_mismatch", "worker_id 不匹配当前租约")
            submitted = bool(int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0))
            parent_thread = _uses_parent_thread(job)
            next_state = DISPATCH_RETRIEVAL_READY if (submitted or parent_thread) else DISPATCH_GENERATION_WAITING
            plan_detail = "worker=%s" % str(job.get("claimed_by") or "")
            if not dry_run:
                conn.execute(
                    "UPDATE video_jobs SET status='queued',stage='queued',lease_id=NULL,lease_until=NULL,claimed_by='',"
                    "not_before=0,blocked_reason='',blocked_since=0,next_eligible_at=0,watchdog_deadline=0,"
                    "lease_claimed_at=0,dispatch_state=?,work_kind=CASE WHEN ? THEN 'retrieval' ELSE work_kind END,"
                    "claim_kind=CASE WHEN ? THEN 'retrieval' ELSE claim_kind END,"
                    "fencing_token=fencing_token+1,claim_epoch=claim_epoch+1,state_version=state_version+1,"
                    "upstream_receipt_at=CASE WHEN COALESCE(upstream_receipt_at,0)=0 AND COALESCE(submitted_at,0)>0 "
                    "THEN submitted_at ELSE upstream_receipt_at END,last_progress_at=?,requeued_at=? WHERE id=?",
                    (next_state, 1 if submitted else 0, 1 if submitted else 0, current, current, job_id),
                )
                _event(conn, job_id, "admin_clear_lease", plan_detail, current)
        elif action == "cancel":
            status_now = str(job.get("status") or "")
            if status_now == "completed":
                raise VideoTaskError(409, "job_terminal", "已完成任务不能取消")
            if status_now == "failed":
                raise VideoTaskError(409, "job_terminal", "已失败任务不能取消")
            submitted = bool(int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0))
            upstream_spent = int(job.get("upstream_spent") or 0) or (1 if submitted else 0)
            plan_detail = "submitted=%d upstream_spent=%d" % (1 if submitted else 0, upstream_spent)
            if not dry_run:
                if status_now == "cancelled":
                    pass
                elif status_now == "queued" and not job.get("lease_id"):
                    if submitted and not int(job.get("upstream_spent") or 0):
                        conn.execute("UPDATE video_jobs SET upstream_spent=1 WHERE id=?", (job_id,))
                    _event(conn, job_id, "admin_cancel", plan_detail, current)
                    _cancel_row(conn, job_id, current, "admin_cancel")
                else:
                    conn.execute(
                        "UPDATE video_jobs SET cancel_requested=1,state_version=state_version+1,last_progress_at=? WHERE id=?",
                        (current, job_id),
                    )
                    _event(conn, job_id, "cancel_requested", plan_detail, current)
        elif action == "kick_worker":
            target_worker = str(data.get("worker_id") or job.get("claimed_by") or "").strip()
            if not target_worker:
                for w in conn.execute("SELECT worker_id,last_heartbeat FROM video_workers ORDER BY last_heartbeat ASC").fetchall():
                    if current - int(w["last_heartbeat"] or 0) > STALE_HEARTBEAT_SECONDS:
                        target_worker = str(w["worker_id"] or "")
                        break
            if not target_worker:
                raise VideoTaskError(409, "worker_not_found", "找不到失联 Worker")
            wrow = conn.execute("SELECT * FROM video_workers WHERE worker_id=?", (target_worker,)).fetchone()
            if wrow is None:
                raise VideoTaskError(404, "worker_not_found", "Worker 不存在")
            wlast = int(wrow["last_heartbeat"] or 0)
            if current - wlast <= STALE_HEARTBEAT_SECONDS:
                raise VideoTaskError(409, "worker_still_alive", "Worker 心跳仍正常，禁止踢活")
            new_drain = int(wrow["drain_epoch"] or 0) + 1
            plan_detail = "worker=%s drain_epoch=%d" % (target_worker, new_drain)
            if not dry_run:
                conn.execute(
                    "UPDATE video_workers SET drain_epoch=? WHERE worker_id=?", (new_drain, target_worker)
                )
                worker_jobs = conn.execute(
                    "SELECT * FROM video_jobs WHERE status='in_progress' AND claimed_by=?", (target_worker,)
                ).fetchall()
                for wj in worker_jobs:
                    wjob = dict(wj)
                    wsubmitted = bool(int(wjob.get("submitted_at") or 0) or int(wjob.get("upstream_receipt_at") or 0))
                    _requeue_row(
                        conn, wjob, keep_resume=wsubmitted, not_before=current, reason="worker_kicked",
                        extra="lease_reclaim_count=lease_reclaim_count+1,", now=current,
                    )
                    _event(conn, str(wjob["id"]), "worker_kicked", target_worker, current)
                _event(conn, job_id, "admin_kick_worker", plan_detail, current)
        elif action == "wake_parent":
            parent_id = str(job.get("parent_id") or "")
            submitted = bool(int(job.get("submitted_at") or 0) or int(job.get("upstream_receipt_at") or 0))
            if not parent_id and not submitted:
                raise VideoTaskError(409, "no_parent_binding", "该任务没有父链绑定")
            plan_detail = "parent=%s" % (parent_id or str(job.get("account_ref") or ""))
            if not dry_run:
                conn.execute(
                    "UPDATE video_jobs SET next_eligible_at=0,"
                    "not_before=CASE WHEN not_before>0 THEN 0 ELSE not_before END,"
                    "state_version=state_version+1,last_progress_at=? WHERE id=?",
                    (current, job_id),
                )
                _event(conn, job_id, "wake_parent", "manual:%s" % (reason_code or "admin"), current)
        if dry_run:
            audit_id = "dryrun_" + secrets.token_hex(6)
            after_preview = dict(before)
            if action == "reassign_account":
                after_preview["account_ref"] = str(data.get("account_ref") or "")
                after_preview["blocked_reason"] = ""
                after_preview["dispatch_state"] = DISPATCH_GENERATION_WAITING
            elif action == "requeue_retrieval":
                after_preview["status"] = "queued"
                after_preview["dispatch_state"] = DISPATCH_RETRIEVAL_READY
                after_preview["blocked_reason"] = ""
            elif action == "clear_lease":
                after_preview["status"] = "queued"
                after_preview["dispatch_state"] = DISPATCH_RETRIEVAL_READY if (
                    int(job.get("submitted_at") or 0) > 0 or int(job.get("upstream_receipt_at") or 0) > 0 or _uses_parent_thread(job)
                ) else DISPATCH_GENERATION_WAITING
                after_preview["claimed_by"] = ""
                after_preview["worker_id"] = ""
            elif action == "cancel":
                after_preview["cancel_requested"] = True
                after_preview["upstream_spent"] = int(job.get("upstream_spent") or 0) or (1 if int(job.get("submitted_at") or 0) > 0 else 0)
            elif action == "kick_worker":
                after_preview["worker_id"] = target_worker
            elif action == "wake_parent":
                after_preview["blocked_reason"] = ""
                # 不得清除 blocked_since，避免人工重复唤醒无限续命
            conn.execute(
                "INSERT INTO video_admin_audit(audit_id,operation_id,actor_id,actor_role,source,action,job_id,"
                "before_state,after_state,reason_code,note,payload_hash,result_code,correlation_id,result_json,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    audit_id, "dryrun:" + operation_id + ":" + secrets.token_hex(4), actor_id, actor_role, source,
                    action, str(job_id), json.dumps(before, ensure_ascii=False), json.dumps(after_preview, ensure_ascii=False),
                    reason_code, note, payload_hash, "dry_run", correlation_id, "", current,
                ),
            )
            return {
                "operation_id": operation_id,
                "accepted": True,
                "idempotent_replay": False,
                "dry_run": True,
                "action": action,
                "detail": plan_detail,
                "before": before,
                "after": after_preview,
                "audit_id": audit_id,
                "snapshot_id": current_sid,
            }
        changed_ids = _refresh_queue_states(conn, current, bump=False)
        sid = _bump_snapshot(conn, current)
        touch_ids = list(dict.fromkeys([*changed_ids, str(job_id)]))
        conn.execute(
            "UPDATE video_jobs SET queue_snapshot_id=? WHERE id IN (%s)" % ",".join("?" * len(touch_ids)),
            [sid, *touch_ids],
        )
        updated = _job_by_id(conn, job_id) or job
        after = _safe_job_state(conn, updated, current)
        audit_id = "aud_" + secrets.token_hex(8)
        result = {
            "operation_id": operation_id,
            "accepted": True,
            "idempotent_replay": False,
            "dry_run": False,
            "action": action,
            "detail": plan_detail,
            "before": before,
            "after": after,
            "audit_id": audit_id,
            "snapshot_id": sid,
        }
        conn.execute(
            "INSERT INTO video_admin_audit(audit_id,operation_id,actor_id,actor_role,source,action,job_id,"
            "before_state,after_state,reason_code,note,payload_hash,result_code,correlation_id,result_json,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                audit_id, operation_id, actor_id, actor_role, source, action, str(job_id),
                json.dumps(before, ensure_ascii=False), json.dumps(after, ensure_ascii=False),
                reason_code, note, payload_hash, "ok", correlation_id,
                json.dumps(result, ensure_ascii=False), current,
            ),
        )
        return result


def list_admin_audit(cfg, *, job_id: str | None = None, limit: int = 50) -> list[dict]:
    limit = max(1, min(200, int(limit or 50)))
    with _open(cfg, write=False) as conn:
        conn.execute("PRAGMA query_only=ON")
        if job_id:
            rows = conn.execute(
                "SELECT * FROM video_admin_audit WHERE job_id=? ORDER BY created_at DESC LIMIT ?",
                (str(job_id), limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM video_admin_audit ORDER BY created_at DESC LIMIT ?", (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
