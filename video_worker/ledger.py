from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY,
  lease_id TEXT NOT NULL DEFAULT '',
  account_ref TEXT NOT NULL DEFAULT '',
  thread_ref TEXT NOT NULL DEFAULT '',
  prompt_sha256 TEXT NOT NULL DEFAULT '',
  input_sha256 TEXT NOT NULL DEFAULT '',
  baseline_media_json TEXT NOT NULL DEFAULT '[]',
  sent_at INTEGER NOT NULL DEFAULT 0,
  user_bubble_count INTEGER NOT NULL DEFAULT 0,
  attachment_count INTEGER NOT NULL DEFAULT 0,
  send_state TEXT NOT NULL DEFAULT 'pending'
    CHECK(send_state IN ('pending','submitted','not_sent','failed')),
  resume_until INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_worker_jobs_state ON jobs(send_state, updated_at);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL DEFAULT ''
);
"""


class WorkerLedger:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        columns = {
            str(row["name"])
            for row in self.conn.execute("PRAGMA table_info(jobs)").fetchall()
        }
        if "baseline_media_json" not in columns:
            self.conn.execute(
                "ALTER TABLE jobs ADD COLUMN baseline_media_json TEXT NOT NULL DEFAULT '[]'"
            )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get(self, job_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return dict(row) if row else None

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key = ?", (str(key),)
        ).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            """
            INSERT INTO settings(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (str(key), str(value)),
        )
        self.conn.commit()

    def begin_send(
        self,
        job_id: str,
        *,
        lease_id: str,
        account_ref: str,
        prompt_sha256: str,
        input_sha256: str = "",
        sent_at: int | None = None,
        user_bubble_count: int = 0,
        attachment_count: int = 0,
        thread_ref: str = "",
        baseline_media_names: list[str] | None = None,
    ) -> None:
        now = int(time.time())
        sent_at = int(sent_at if sent_at is not None else now)
        self.conn.execute(
            """
            INSERT INTO jobs(
              job_id, lease_id, account_ref, thread_ref, prompt_sha256,
              input_sha256, baseline_media_json, sent_at, user_bubble_count,
              attachment_count, send_state, resume_until, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
              lease_id=excluded.lease_id,
              account_ref=excluded.account_ref,
              thread_ref=CASE WHEN excluded.thread_ref != '' THEN excluded.thread_ref ELSE jobs.thread_ref END,
              prompt_sha256=excluded.prompt_sha256,
              input_sha256=excluded.input_sha256,
              baseline_media_json=excluded.baseline_media_json,
              sent_at=excluded.sent_at,
              user_bubble_count=excluded.user_bubble_count,
              attachment_count=excluded.attachment_count,
              send_state='pending',
              updated_at=excluded.updated_at
            """,
            (
                job_id,
                lease_id,
                account_ref,
                thread_ref,
                prompt_sha256,
                input_sha256,
                json.dumps(
                    sorted(str(name) for name in (baseline_media_names or []) if name),
                    ensure_ascii=False,
                ),
                sent_at,
                user_bubble_count,
                attachment_count,
                sent_at + 7 * 86400,
                now,
                now,
            ),
        )
        self.conn.commit()

    def baseline_media_names(self, job_id: str) -> list[str]:
        row = self.get(job_id)
        if not row:
            return []
        try:
            value = json.loads(row.get("baseline_media_json") or "[]")
        except (TypeError, ValueError):
            return []
        return [str(item) for item in value if item] if isinstance(value, list) else []

    def mark_submitted(self, job_id: str, thread_ref: str) -> None:
        cursor = self.conn.execute(
            """
            UPDATE jobs SET send_state='submitted',
              thread_ref=CASE WHEN ? != '' THEN ? ELSE thread_ref END,
              updated_at=?
            WHERE job_id=?
            """,
            (thread_ref, thread_ref, int(time.time()), job_id),
        )
        if cursor.rowcount == 0:
            self.conn.rollback()
            raise RuntimeError(f"任务账本缺少记录，拒绝标记已发送: {job_id}")
        self.conn.commit()

    def mark_not_sent(self, job_id: str) -> None:
        self.conn.execute(
            "UPDATE jobs SET send_state='not_sent', updated_at=? WHERE job_id=?",
            (int(time.time()), job_id),
        )
        self.conn.commit()

    def mark_failed(self, job_id: str) -> None:
        self.conn.execute(
            "UPDATE jobs SET send_state='failed', updated_at=? WHERE job_id=?",
            (int(time.time()), job_id),
        )
        self.conn.commit()

    def update_progress(
        self,
        job_id: str,
        *,
        thread_ref: str | None = None,
        user_bubble_count: int | None = None,
        attachment_count: int | None = None,
    ) -> None:
        fields = ["updated_at=?"]
        values: list[Any] = [int(time.time())]
        if thread_ref is not None:
            fields.append("thread_ref=?")
            values.append(thread_ref)
        if user_bubble_count is not None:
            fields.append("user_bubble_count=?")
            values.append(user_bubble_count)
        if attachment_count is not None:
            fields.append("attachment_count=?")
            values.append(attachment_count)
        values.append(job_id)
        self.conn.execute(
            f"UPDATE jobs SET {', '.join(fields)} WHERE job_id=?", values
        )
        self.conn.commit()

    def inflight(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM jobs WHERE send_state IN ('pending','submitted')"
        ).fetchall()
        return [dict(row) for row in rows]

    def journal_mode(self) -> str:
        row = self.conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() if row else ""
