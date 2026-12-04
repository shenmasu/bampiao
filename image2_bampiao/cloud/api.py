"""Asynchronous task API for the shared cloud gateway."""

from __future__ import annotations

import concurrent.futures
import json
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from operator import itemgetter
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit


from ..reference_images import (
    InpaintError,
    ReferenceImageError,
    blend_inpaint_result,
    prepare_inpaint_inputs,
    prepare_reference_images,
)
from . import tasks
from .http_response import (
    MAX_BODY_BYTES, ApiResponse, daily_quota_response, error_response, json_response, ledger_unavailable_response,
)
from .generated_images import read_generated_image, save_b64_image
from .generation_request import parse_generation_request, parse_quality
from .task_refs import persist_task_references, read_task_reference
from .failures import (
    CONTENT_POLICY_ACTION, CONTENT_POLICY_ERROR_CODE, CONTENT_POLICY_MESSAGE,
    PolicyViolationError, TaskDeadlineExceeded, failure_fields, preferred_failure,
)

_TASK_ITEM_RE = re.compile(r"^/v1/tasks/([^/]+)$")
_TASK_CANCEL_RE = re.compile(r"^/v1/tasks/([^/]+)/cancel$")
_TASK_IMAGE_RE = re.compile(r"^/v1/tasks/([^/]+)/images/(\d+)$")
_TASK_REFS_RE = re.compile(r"^/v1/tasks/([^/]+)/refs$")
_TASK_REF_RE = re.compile(r"^/v1/tasks/([^/]+)/refs/(\d+)$")

# GIF 动图占位：https://... 需 gpt-image-2.6 系列；写进 size 字段不会影响 PNG 任务（原来只存尺寸串）。
GIF_SIZE_MARKER = "gif"


@dataclass(frozen=True)
class _PendingTask:
    task_id: str
    key_id: str
    keyrec: dict
    prompt: str
    n: int
    size: str
    ref_images: list[str]
    timeout: float
    event: threading.Event
    anim: bool
    quality: str
    prepared_refs: object
    prepared_inpaint: object
    edit_kind: str
    parent_task_id: str
    created_at: float
    sequence: int
    concurrency_limit: int


class CloudTaskAPI:
    """Route the asynchronous task endpoints and run work off the HTTP threads."""

    def __init__(
        self,
        cfg,
        *,
        authenticate: Callable[[str], dict | None],
        reserve: Callable,
        render: Callable,
        workers: int | None = None,
        daily_limit: Callable[[dict], int | None] | None = None,
    ):
        self.cfg = cfg
        self._db = tasks.database_path(cfg)
        tasks.initialize(self._db)
        self._authenticate = authenticate
        self._reserve = reserve
        self._render = render
        self._daily_limit = daily_limit
        self._worker_count = max(
            1,
            int(
                workers
                or max(4, int(getattr(cfg, "gateway_global_concurrency", 8)))
            ),
        )
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._worker_count,
            thread_name_prefix="bampiao-cloud-task",
        )
        self._lock = threading.RLock()
        self._dispatch_condition = threading.Condition(self._lock)
        self._events: dict[str, threading.Event] = {}
        self._futures: dict[str, concurrent.futures.Future] = {}
        self._pending: list[_PendingTask] = []
        self._active_by_key: dict[str, int] = {}
        self._active_count = 0
        self._sequence = 0
        self._closed = False
        self._dispatcher = threading.Thread(
            target=self._dispatch_loop,
            name="bampiao-cloud-dispatch",
            daemon=True,
        )
        self._dispatcher.start()

    def dispatch(
        self,
        method: str,
        target: str,
        headers,
        body: bytes = b"",
    ) -> ApiResponse | None:
        parsed = urlsplit(target)
        path = parsed.path
        if not (path == "/v1/tasks" or path.startswith("/v1/tasks/")):
            return None
        if len(body) > MAX_BODY_BYTES:
            return error_response(413, "请求体不能超过 32MB", "body_too_large")

        keyrec = self._auth(headers)
        if keyrec is None:
            return error_response(401, "invalid api key", "invalid_key")

        if method == "POST" and path == "/v1/tasks":
            source = "web" if str(headers.get("X-Bampiao-Source") or "").lower() == "web" else "api"
            return self._submit(keyrec, body, source=source)
        if method == "GET" and path == "/v1/tasks":
            return self._list(keyrec, parsed.query)

        match = _TASK_ITEM_RE.match(path)
        if match and method == "GET":
            return self._detail(keyrec, match.group(1))
        match = _TASK_CANCEL_RE.match(path)
        if match and method == "POST":
            return self._cancel(keyrec, match.group(1))
        match = _TASK_REFS_RE.match(path)
        if match and method == "GET":
            return self._references(keyrec, match.group(1))
        match = _TASK_REF_RE.match(path)
        if match and method == "GET":
            return self._reference_image(keyrec, match.group(1), int(match.group(2)))
        match = _TASK_IMAGE_RE.match(path)
        if match and method == "GET":
            return self._image(keyrec, match.group(1), int(match.group(2)))
        return error_response(404, "not found")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            pending = list(self._pending)
            self._pending.clear()
            futures = list(self._futures.values())
            for request in pending:
                request.event.set()
                self._events.pop(request.task_id, None)
            for event in self._events.values():
                event.set()
            self._dispatch_condition.notify_all()
        for request in pending:
            tasks.finish_task(
                self._db,
                request.task_id,
                ok=False,
                error_code="executor_unavailable",
                reason="服务关闭，排队任务未执行",
                failure_stage="executor_closed",
            )
        for future in futures:
            future.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)
        if self._dispatcher is not threading.current_thread():
            self._dispatcher.join(timeout=2.0)

    def _auth(self, headers) -> dict | None:
        value = str(headers.get("Authorization", "") or "")
        if not value.lower().startswith("bearer "):
            return None
        token = value[7:].strip()
        if not token:
            return None
        try:
            return self._authenticate(token)
        except Exception:
            return None

    def _submit(self, keyrec: dict, body: bytes, *, source: str = "api") -> ApiResponse:
        try:
            payload = json.loads(body.decode("utf-8") if body else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return error_response(400, "bad json", "bad_request")
        try:
            generation = parse_generation_request(payload, default_timeout=300)
        except ValueError as exc:
            return error_response(400, str(exc), "bad_request")
        prompt, n = generation.prompt, generation.n
        ref_images, want_gif, quality = generation.ref_images, generation.gif, generation.quality
        # Client polling time does not limit the server's generation budget.
        timeout = max(300.0, generation.timeout)

        prepared_refs = None
        prepared_inpaint = None
        try:
            if generation.mask:
                prepared_inpaint = prepare_inpaint_inputs(
                    ref_images, generation.mask, size=generation.size
                )
                prepared_refs = prepared_inpaint.reference_images
            elif ref_images:
                prepared_refs = prepare_reference_images(ref_images)
        except ReferenceImageError as exc:
            return error_response(400, str(exc), "invalid_image")
        if generation.parent_task_id:
            parent = tasks.get_task(self._db, generation.parent_task_id)
            if parent is None or str(parent["key_id"]) != str(keyrec["id"]):
                return error_response(400, "parent_task_id 无效或不属于当前用户", "bad_request")
        task_size = generation.size or (
            prepared_inpaint.upstream_size if prepared_inpaint is not None else ""
        ) or (GIF_SIZE_MARKER if want_gif else "")
        submitted_at = time.time()
        try:
            task_id = tasks.create_task(
                self._db,
                key_id=str(keyrec["id"]),
                key_name=str(keyrec.get("name") or ""),
                prompt=prompt,
                n=n,
                size=task_size,
                source=source,
                edit_kind=generation.edit_kind,
                parent_task_id=generation.parent_task_id,
                created_at=submitted_at,
                daily_limit=(
                    self._daily_limit(keyrec)
                    if self._daily_limit is not None
                    else None
                ),
            )
        except tasks.DailyLimitExceeded as exc:
            return daily_quota_response(exc)
        except (sqlite3.Error, OSError):
            return ledger_unavailable_response()
        event = threading.Event()
        try:
            persist_task_references(
                self.cfg,
                task_id,
                str(keyrec["id"]),
                list(prepared_refs or []),
                created_at=submitted_at,
            )
        except Exception as exc:  # noqa: BLE001
            print("task refs persist failed %r: %r" % (task_id, exc), flush=True)
        try:
            concurrency = int(keyrec.get("concurrency", 4))
        except (TypeError, ValueError):
            concurrency = 4
        if concurrency <= 0:
            concurrency = self._worker_count
        rejected = None
        with self._lock:
            if self._closed:
                rejected = "服务正在关闭"
            else:
                self._sequence += 1
                request = _PendingTask(
                    task_id=task_id,
                    key_id=str(keyrec["id"]),
                    keyrec=dict(keyrec),
                    prompt=prompt,
                    n=n,
                    size=task_size,
                    ref_images=ref_images,
                    timeout=timeout,
                    event=event,
                    anim=want_gif,
                    quality=quality,
                    prepared_refs=prepared_refs,
                    prepared_inpaint=prepared_inpaint,
                    edit_kind=generation.edit_kind,
                    parent_task_id=generation.parent_task_id,
                    created_at=submitted_at,
                    sequence=self._sequence,
                    concurrency_limit=max(1, concurrency),
                )
                self._events[task_id] = event
                self._pending.append(request)
                self._dispatch_condition.notify_all()
        if rejected is not None:
            tasks.finish_task(
                self._db,
                task_id,
                ok=False,
                error_code="executor_unavailable",
                reason=rejected,
                failure_stage="executor_closed",
            )
            return error_response(503, "任务执行器暂时不可用", "executor_unavailable")
        return json_response(
            202,
            {
                "object": "task",
                "task_id": task_id,
                "status": "queued",
            },
        )

    def _run(
        self,
        task_id: str,
        keyrec: dict,
        prompt: str,
        n: int,
        size: str,
        ref_images: list[str],
        timeout: float,
        event: threading.Event,
        anim: bool = False,
        quality: str | None = None,
        prepared_refs=None,
        prepared_inpaint=None,
    ) -> None:
        quality = parse_quality(quality, gif=anim)
        prepared_ref_images = prepared_refs
        if prepared_ref_images is None and ref_images:
            try:
                prepared_ref_images = prepare_reference_images(ref_images)
            except ReferenceImageError as exc:
                tasks.finish_task(
                    self._db,
                    task_id,
                    ok=False,
                    error_code="invalid_image",
                    reason="参考图处理失败：%s" % exc,
                    failure_stage="prepare_refs",
                )
                return
        ref_stats = dict(getattr(prepared_ref_images, "stats", {}) or {})
        stop_dir = Path(self.cfg.state_dir) / "task_controls"
        stop_dir.mkdir(parents=True, exist_ok=True)
        policy_stop_path = stop_dir / (str(task_id) + ".policy-stop")
        try:
            policy_stop_path.unlink(missing_ok=True)
        except OSError:
            pass
        lease = None
        try:
            ok, reserve_reason, lease = self._reserve(
                self.cfg,
                keyrec,
                cancelled=event.is_set,
            )
            if not ok:
                if reserve_reason == "cancelled" or event.is_set():
                    return
                self._fail_reservation(task_id, reserve_reason)
                return
            if event.is_set() or not tasks.mark_running(self._db, task_id):
                return
            task_deadline = time.monotonic() + float(timeout)

            try:
                key_conc = int(keyrec.get("concurrency", 4))
            except (TypeError, ValueError):
                key_conc = 4
            batch_workers = min(n, key_conc if key_conc > 0 else 4, 4)
            successes: list[tuple[int, str, str]] = []
            errors: list[tuple[str, str, str]] = []
            policy_stop = threading.Event()

            def stop_for_policy():
                policy_stop.set()
                try:
                    policy_stop_path.write_text("content_policy_violation", encoding="ascii")
                except OSError:
                    pass

            def render_one(idx: int):
                def on_attempt(record):
                    record = dict(record)
                    record["img_idx"] = idx
                    record.update(ref_stats)
                    if str(record.get("error_code") or "") == CONTENT_POLICY_ERROR_CODE:
                        stop_for_policy()
                    tasks.update_task_progress(
                        self._db,
                        task_id,
                        stage=str(record.get("stage") or "retrying"),
                        attempt_record=record,
                    )

                if policy_stop.is_set():
                    raise PolicyViolationError()
                remaining = task_deadline - time.monotonic()
                if remaining < 5.0:
                    raise TaskDeadlineExceeded("任务总时限内没有剩余时间开始下一张")
                return self._render(
                    self.cfg,
                    prompt,
                    timeout=remaining,
                    size=size,
                    images=prepared_ref_images or None,
                    keyrec=keyrec,
                    masks=(
                        prepared_inpaint.mask_images
                        if prepared_inpaint is not None
                        else None
                    ),
                    cancel_requested=lambda: event.is_set() or policy_stop.is_set(),
                    policy_stop_path=str(policy_stop_path),
                    quality=quality,
                    anim=anim,
                    total_budget=remaining,
                    on_attempt=on_attempt,
                )

            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max(1, int(batch_workers)),
                thread_name_prefix="bampiao-task-image",
            ) as image_pool:
                future_map = {
                    image_pool.submit(render_one, idx): idx
                    for idx in range(n)
                }
                for future in concurrent.futures.as_completed(future_map):
                    idx = future_map[future]
                    if event.is_set():
                        continue
                    try:
                        b64_json, account_id = future.result()
                    except Exception as exc:  # noqa: BLE001
                        code, reason = failure_fields(exc)
                        if code == CONTENT_POLICY_ERROR_CODE:
                            stop_for_policy()
                        errors.append((
                            code,
                            reason,
                            "policy" if code == CONTENT_POLICY_ERROR_CODE else "render",
                        ))
                        continue
                    try:
                        if prepared_inpaint is not None:
                            b64_json = blend_inpaint_result(b64_json, prepared_inpaint)
                        image = save_b64_image(
                            self.cfg,
                            task_id,
                            idx,
                            b64_json,
                            anim=anim,
                        )
                        try:
                            tasks.add_task_images(self._db, task_id, [image])
                        except Exception:
                            target = (
                                Path(self.cfg.data_dir) / str(image["path"])
                            ).resolve()
                            try:
                                target.unlink(missing_ok=True)
                            except OSError:
                                pass
                            raise
                        successes.append((idx, account_id, b64_json))
                        tasks.update_task_progress(
                            self._db,
                            task_id,
                            stage="generating",
                        )
                    except Exception as exc:  # noqa: BLE001
                        code, reason = failure_fields(exc)
                        errors.append((
                            code,
                            reason,
                            "inpaint_align" if isinstance(exc, InpaintError) else "store",
                        ))

            if event.is_set():
                return
            saved = len(successes)
            if not saved:
                code, reason, failure_stage = preferred_failure(
                    errors,
                    ("other", "出图失败", "render"),
                    code=itemgetter(0),
                )
                tasks.finish_task(
                    self._db,
                    task_id,
                    ok=False,
                    error_code=code,
                    reason=reason,
                    failure_stage=failure_stage,
                )
                return
            successes.sort(key=lambda row: row[0])
            last_aid = successes[-1][1]
            partial = saved < n
            reason = ""
            failure_stage = ""
            if partial:
                _code, first_reason, failure_stage = preferred_failure(
                    errors,
                    ("other", "上游未返回", "render"),
                    code=itemgetter(0),
                )
                reason = "已生成 %d/%d 张，其余 %d 张未完成：%s" % (
                    saved,
                    n,
                    n - saved,
                    first_reason,
                )
            tasks.finish_task(
                self._db,
                task_id,
                ok=True,
                account_id=str(last_aid or ""),
                reason=reason,
                image_count=saved,
                partial=partial,
                failure_stage=failure_stage,
                error_code=_code if partial else "",
            )
        except Exception as exc:
            if not event.is_set():
                error_code, reason = failure_fields(exc)
                tasks.finish_task(
                    self._db,
                    task_id,
                    ok=False,
                    error_code=error_code,
                    reason=reason,
                    failure_stage="dispatch",
                )
        finally:
            try:
                policy_stop_path.unlink(missing_ok=True)
            except OSError:
                pass
            if lease is not None:
                try:
                    lease.release()
                except Exception:
                    pass

    def _fail_reservation(self, task_id: str, reason: str) -> None:
        code, message = {
            "daily_limit": ("daily_limit", "这个 key 今天的出图额度用完了"),
            "busy": (
                "busy",
                "排队超过了 15 分钟还没轮到（并发一直满），请稍后再试",
            ),
            "invalid_key": ("invalid_key", "密钥已停用或不存在"),
        }.get(reason, (reason or "reserve_failed", reason or "任务无法开始"))
        tasks.finish_task(
            self._db,
            task_id,
            ok=False,
            error_code=code,
            reason=message,
            failure_stage="reserve",
        )

    def _list(self, keyrec: dict, query: str) -> ApiResponse:
        try:
            values = parse_qs(query, keep_blank_values=True)
            limit = int((values.get("limit") or ["50"])[0])
            if limit < 1 or limit > 200:
                raise ValueError
            before_value = (values.get("before") or [None])[0]
            before = None if before_value in (None, "") else float(before_value)
        except (TypeError, ValueError):
            return error_response(
                400,
                "limit 必须是 1-200，before 必须是时间戳",
                "bad_request",
            )
        rows = tasks.list_tasks(
            self._db,
            key_id=str(keyrec["id"]),
            limit=limit,
            before=before,
        )
        return json_response(
            200,
            {
                "object": "list",
                "data": [self._task_view(row) for row in rows],
                "next_before": rows[-1]["created_at"] if len(rows) == limit else None,
            },
        )

    def _detail(self, keyrec: dict, task_id: str) -> ApiResponse:
        task = self._own_task(keyrec, task_id)
        if task is None:
            return error_response(404, "task not found", "not_found")
        return json_response(200, self._task_view(task))

    def _cancel(self, keyrec: dict, task_id: str) -> ApiResponse:
        result = tasks.cancel_task(
            self._db,
            task_id,
            key_id=str(keyrec["id"]),
        )
        if result is None:
            return error_response(404, "task not found", "not_found")
        with self._lock:
            event = self._events.get(task_id)
            future = self._futures.get(task_id)
            pending = next(
                (request for request in self._pending if request.task_id == task_id),
                None,
            )
            if pending is not None:
                self._pending.remove(pending)
                self._events.pop(task_id, None)
                self._dispatch_condition.notify_all()
        if event is not None:
            event.set()
        if future is not None:
            future.cancel()
        if not result["cancel_accepted"]:
            return error_response(
                409,
                "任务已经结束，不能再取消",
                "not_cancellable",
            )
        return json_response(
            200,
            {
                "object": "task",
                "task_id": task_id,
                "status": "cancelled",
                "cancel_accepted": True,
                "message": (
                    "正在尽力停止；已经发出的单张出图可能仍会完成"
                    if result.get("previous_status") == "running"
                    else "任务已取消"
                ),
            },
        )

    def _image(self, keyrec: dict, task_id: str, idx: int) -> ApiResponse:
        task = self._own_task(keyrec, task_id)
        if task is None:
            return error_response(404, "task not found", "not_found")
        image = next(
            (
                row
                for row in tasks.get_task_images(self._db, task_id)
                if int(row["idx"]) == int(idx)
            ),
            None,
        )
        if image is None:
            return error_response(404, "image not found", "not_found")
        now = time.time()
        if tasks.image_is_expired(image.get("is_cleaned"), image.get("expires_at"), now=now):
            retention_days = 7 if task.get("source") == "web" else 3
            return error_response(410, "图片已过期（保留 %d 天）" % retention_days, "image_expired")

        result = read_generated_image(self.cfg.data_dir, str(image["path"]))
        if result is None:
            return error_response(404, "image not found", "not_found")
        data, _ext = result
        _mime = "image/" + _ext
        filename = "%s_%d.%s" % (task_id, int(idx), _ext)
        max_age = max(0, int(float(image["expires_at"] or now) - now))
        return ApiResponse(
            200,
            data,
            _mime,
            (
                ("Content-Disposition", 'inline; filename="%s"' % filename),
                ("Cache-Control", "private, max-age=%d" % max_age),
                ("X-Content-Type-Options", "nosniff"),
            ),
        )

    def _references(self, keyrec: dict, task_id: str) -> ApiResponse:
        if self._own_task(keyrec, task_id) is None:
            return error_response(404, "task not found", "not_found")
        now = time.time()
        items = []
        for ref in tasks.get_task_references(self._db, task_id):
            items.append({
                "idx": int(ref["idx"]),
                "url": "/v1/tasks/%s/refs/%d" % (task_id, int(ref["idx"])),
                "width": ref.get("width"),
                "height": ref.get("height"),
                "bytes": ref.get("bytes"),
                "expires_at": ref.get("expires_at"),
                "expired": tasks.image_is_expired(
                    ref.get("is_cleaned"), ref.get("expires_at"), now=now
                ),
            })
        return json_response(200, {"object": "list", "data": items})

    def _reference_image(self, keyrec: dict, task_id: str, idx: int) -> ApiResponse:
        if self._own_task(keyrec, task_id) is None:
            return error_response(404, "task not found", "not_found")
        ref = tasks.get_task_reference(self._db, task_id, int(idx))
        if ref is None:
            return error_response(404, "reference not found", "not_found")
        now = time.time()
        if tasks.image_is_expired(ref.get("is_cleaned"), ref.get("expires_at"), now=now):
            return error_response(410, "参考图已过期", "reference_expired")
        result = read_task_reference(self.cfg.data_dir, str(ref["path"]))
        if result is None:
            return error_response(404, "reference not found", "not_found")
        data, ext = result
        mime = "image/" + ("jpeg" if ext in ("jpg", "jpeg") else ext)
        filename = "%s_ref_%d.%s" % (task_id, int(idx), ext)
        max_age = max(0, int(float(ref["expires_at"] or now) - now))
        return ApiResponse(
            200, data, mime,
            (
                ("Content-Disposition", 'inline; filename="%s"' % filename),
                ("Cache-Control", "private, max-age=%d" % max_age),
                ("X-Content-Type-Options", "nosniff"),
            ),
        )

    def _own_task(self, keyrec: dict, task_id: str) -> dict | None:
        task = tasks.get_task(self._db, task_id)
        if task is None or task["key_id"] != str(keyrec["id"]):
            return None
        return task

    def _task_view(self, task: dict) -> dict:
        images = tasks.get_task_images(self._db, str(task["id"]))
        attempts = [
            {key: value for key, value in attempt.items() if key != "account_id"}
            for attempt in tasks.get_task_attempts(self._db, str(task["id"]))
        ]
        now = time.time()
        started = task.get("started_at")
        finished = task.get("finished_at")
        if started is None:
            elapsed = 0.0
        else:
            elapsed = max(0.0, float(finished or time.time()) - float(started))
        image_items = [
            {
                "idx": int(image["idx"]),
                "url": "/v1/tasks/%s/images/%d"
                % (task["id"], int(image["idx"])),
                "width": image.get("width"),
                "height": image.get("height"),
                "bytes": image.get("bytes"),
                "expires_at": image.get("expires_at"),
                "is_cleaned": bool(image.get("is_cleaned")),
                "kind": ("gif" if str(image.get("path") or "").lower().endswith(".gif") else "png"),
                "expired": tasks.image_is_expired(
                    image.get("is_cleaned"), image.get("expires_at"), now=now
                ),
            }
            for image in images
        ]
        stage = str(task.get("stage") or "")
        if not stage:
            stage = "done" if task["status"] == "done" else (
                "failed" if task["status"] == "failed" else (
                    "cancelled" if task["status"] == "cancelled" else task["status"]
                )
            )
        queue_position = (
            tasks.count_queued_ahead(self._db, str(task["id"])) + 1
            if task["status"] == "queued"
            else 0
        )
        error_code = str(task["error_code"] or "")
        policy_context = bool(task.get("partial")) or task["status"] == "failed"
        if policy_context:
            if error_code == "policy" or any(
                str(attempt.get("error_code") or "") in (CONTENT_POLICY_ERROR_CODE, "policy")
                or str(attempt.get("error_class") or "") == "policy"
                or str(attempt.get("failure_stage") or "") == "policy"
                for attempt in attempts
            ) or str(task.get("failure_stage") or "") == "policy":
                error_code = CONTENT_POLICY_ERROR_CODE
        payload = {
            "object": "task",
            "task_id": task["id"],
            "prompt": task["prompt"],
            "n": int(task["n"]),
            "size": task["size"],
            # format 以实际落盘文件类型为准（上游对 GIF 请求可能仍返回 PNG）；
            # 没有图时才退回请求标记。
            "format": ("gif" if image_items and any(i["kind"] == "gif" for i in image_items)
                       else ("png" if image_items else
                             ("gif" if str(task["size"]) == GIF_SIZE_MARKER else "png"))),
            "status": task["status"],
            "stage": stage,
            "attempt_count": int(task.get("attempt_count") or 0),
            "attempts": attempts,
            "partial": bool(task.get("partial")),
            "queue_position": queue_position,
            "completed_count": len(images),
            "elapsed_seconds": round(elapsed, 3),
            "reason": task["reason"],
            "error_code": error_code,
            "failure_stage": (
                "policy"
                if error_code == CONTENT_POLICY_ERROR_CODE
                else task.get("failure_stage", "")
            ),
            "quota_day": task.get("quota_day", ""),
            "charged_n": int(task.get("charged_n") or 0),
            "source": task["source"],
            "edit_kind": str(task.get("edit_kind") or ""),
            "parent_task_id": str(task.get("parent_task_id") or ""),
            "created_at": task["created_at"],
            "started_at": task["started_at"],
            "finished_at": task["finished_at"],
            "image_urls": [image["url"] for image in image_items],
            "images": image_items,
        }
        if str(payload["error_code"] or "") == CONTENT_POLICY_ERROR_CODE:
            payload.update({
                "action_required": CONTENT_POLICY_ACTION,
                "retryable_without_change": False,
            })
        else:
            payload.update({
                "action_required": "",
                "retryable_without_change": True,
            })
        return payload

    def _dispatch_loop(self) -> None:
        while True:
            with self._dispatch_condition:
                while not self._closed:
                    request = self._next_pending_locked()
                    if request is not None:
                        break
                    self._dispatch_condition.wait()
                if self._closed:
                    return
            try:
                future = self._executor.submit(
                    self._run,
                    request.task_id,
                    request.keyrec,
                    request.prompt,
                    request.n,
                    request.size,
                    request.ref_images,
                    request.timeout,
                    request.event,
                    request.anim,
                    request.quality,
                    request.prepared_refs,
                    request.prepared_inpaint,
                )
            except Exception as exc:
                with self._dispatch_condition:
                    self._release_slot_locked(request.keyrec.get("id", ""))
                    self._events.pop(request.task_id, None)
                    self._dispatch_condition.notify_all()
                tasks.finish_task(
                    self._db,
                    request.task_id,
                    ok=False,
                    error_code="executor_unavailable",
                    reason=str(exc),
                    failure_stage="dispatch",
                )
                continue
            with self._dispatch_condition:
                self._futures[request.task_id] = future
                if self._closed:
                    request.event.set()
                    future.cancel()
                    self._dispatch_condition.notify_all()
            future.add_done_callback(
                lambda done, item=request: self._task_finished(item, done)
            )

    def _next_pending_locked(self) -> _PendingTask | None:
        if self._active_count >= self._worker_count:
            return None
        eligible = [
            request
            for request in self._pending
            if not request.event.is_set()
            and self._active_by_key.get(request.key_id, 0)
            < request.concurrency_limit
        ]
        if not eligible:
            return None
        least_active = min(
            self._active_by_key.get(request.key_id, 0) for request in eligible
        )
        candidates = [
            request
            for request in eligible
            if self._active_by_key.get(request.key_id, 0) == least_active
        ]
        request = min(candidates, key=lambda item: (item.created_at, item.sequence))
        self._pending.remove(request)
        key_id = request.key_id
        self._active_by_key[key_id] = self._active_by_key.get(key_id, 0) + 1
        self._active_count += 1
        return request

    def _release_slot_locked(self, key_id: str) -> None:
        key_id = str(key_id or "")
        count = self._active_by_key.get(key_id, 0)
        if count <= 1:
            self._active_by_key.pop(key_id, None)
        else:
            self._active_by_key[key_id] = count - 1
        self._active_count = max(0, self._active_count - 1)

    def _task_finished(
        self,
        request: _PendingTask,
        future: concurrent.futures.Future,
    ) -> None:
        with self._dispatch_condition:
            self._release_slot_locked(request.key_id)
            self._futures.pop(request.task_id, None)
            self._events.pop(request.task_id, None)
            self._dispatch_condition.notify_all()
        try:
            future.exception()
        except Exception:
            pass
