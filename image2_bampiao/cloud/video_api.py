"""视频公开 API：/v1/videos 与 /bp/v1/videos 的 JSON 路由。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import video_policy as policy, video_storage as storage, video_tasks
from .http_response import ApiResponse

_VIDEO_RE = re.compile(r"^/v1/videos/([^/]+)$")
_VIDEO_REMIX_RE = re.compile(r"^/v1/videos/([^/]+)/remix$")
_VIDEO_EXTEND_RE = re.compile(r"^/v1/videos/([^/]+)/extend$")
_VIDEO_EDIT_RE = re.compile(r"^/v1/videos/([^/]+)/edit$")
_VIDEO_CANCEL_RE = re.compile(r"^/v1/videos/([^/]+)/cancel$")
_VIDEO_CONTENT_RE = re.compile(r"^/v1/videos/([^/]+)/content$")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

# 首帧/尾帧/参考图统一控到 1920px 长边，像素太大的直接挡掉，免得解码吃光内存。
FIRST_FRAME_LONG_SIDE = 1920
FIRST_FRAME_MAX_PIXELS = 50_000_000

_EXT_TO_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".3gp": "video/3gpp",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".opus": "audio/opus",
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


class VideoAPI:
    def __init__(self, cfg, *, authenticate, get_image_task, direct_media: bool = True):
        self.cfg = cfg
        video_tasks.initialize(video_tasks.database_path(cfg))
        self._authenticate = authenticate
        self._get_image_task = get_image_task
        # True：自己发视频字节（本机、测试）；False：只回 X-Accel 头，由 nginx 发文件并限速。
        self.direct_media = direct_media

    def dispatch(self, method: str, target: str, headers, body: bytes = b"") -> ApiResponse:
        parsed = urlsplit(target)
        path = parsed.path
        match = _VIDEO_CONTENT_RE.match(path)
        if match and method in ("GET", "HEAD"):
            return self._content(method, match.group(1), parsed.query, headers)
        keyrec, denied = self._member(headers, readonly=method == "GET")
        if denied is not None:
            return denied
        try:
            if path == "/v1/videos" and method == "POST":
                return self._create(keyrec, headers, body)
            if path == "/v1/videos" and method == "GET":
                return self._list(keyrec, parsed.query)
            if path == "/v1/videos/status" and method == "GET":
                return _json(200, video_tasks.channel_status(self.cfg))
            match = _VIDEO_REMIX_RE.match(path)
            if match and method == "POST":
                return self._remix(keyrec, headers, match.group(1), body)
            match = _VIDEO_EXTEND_RE.match(path)
            if match and method == "POST":
                return self._extend(keyrec, headers, match.group(1), body)
            match = _VIDEO_EDIT_RE.match(path)
            if match and method == "POST":
                return self._edit(keyrec, headers, match.group(1), body)
            match = _VIDEO_CANCEL_RE.match(path)
            if match and method == "POST":
                return self._cancel(keyrec, match.group(1))
            match = _VIDEO_RE.match(path)
            if match and method == "GET":
                return self._detail(keyrec, match.group(1))
            if match and method == "DELETE":
                return self._delete(keyrec, match.group(1))
        except video_tasks.VideoTaskError as exc:
            return policy.public_error(exc.status, exc.code, exc.message, retry_after=exc.retry_after)
        except storage.VideoStorageError as exc:  # 是 ValueError 的子类，要排在前面
            return policy.public_error(exc.status, exc.code, str(exc))
        except ValueError as exc:
            return policy.public_error(400, "bad_request", str(exc))
        return policy.public_error(404, "not_found")

    # ---------- 身份 ----------

    def _auth(self, headers, *, readonly: bool) -> dict | None:
        value = str(headers.get("Authorization", "") or "")
        if not value.lower().startswith("bearer "):
            return None
        return self._authenticate(value[7:].strip())

    def _member(self, headers, *, readonly: bool) -> tuple[dict | None, ApiResponse | None]:
        """每个启用视频的实例密钥都是独立租户，任务和额度按密钥隔离。"""
        keyrec = self._auth(headers, readonly=readonly)
        if keyrec is None:
            return None, policy.public_error(401, "invalid_key")
        if not bool(keyrec.get("video_enabled", True)):
            return None, policy.public_error(403, "video_not_enabled")
        return dict(
            keyrec,
            owner_id=str(keyrec["id"]),
            video_daily_seconds=max(0, int(keyrec.get("video_daily_seconds") or 0)),
        ), None

    def _own(self, keyrec: dict, job_id: str) -> dict:
        job = video_tasks.get_job(self.cfg, job_id, key_id=str(keyrec["id"]))
        if job is None:
            raise video_tasks.VideoTaskError(404, "not_found", "任务不存在")
        return job

    # ---------- 提交 ----------

    def _require_open_channel(self) -> None:
        channel = video_tasks.channel_status(self.cfg)
        retry = max(1, int(channel["eta"]) - int(time.time())) if channel.get("eta") else None
        if channel["status"] == "off":
            raise video_tasks.VideoTaskError(503, "video_channel_off", "视频暂不支持")
        if channel["status"] == "maintenance":
            raise video_tasks.VideoTaskError(503, "video_channel_maintenance", "视频通道修复中", retry_after=retry)
        if channel["status"] == "full":
            raise video_tasks.VideoTaskError(429, "video_capacity_full", "视频号池余量已满", retry_after=retry or 600)

    def _submit(self, keyrec: dict, headers, payload: dict, *, prompt: str, ratio: str, seconds: int,
                mode: str, fingerprint: dict, first_frame: bytes | None = None,
                inputs: list[dict] | None = None, extend_strategy: str = "",
                parent: dict | None = None) -> ApiResponse:
        source = "web" if str(headers.get("X-Bampiao-Source") or "").lower() == "web" else "api"
        submission_id = payload.get("submission_id") or None
        if (source == "web" or submission_id is not None) and (
                not isinstance(submission_id, str) or not policy.SUBMISSION_RE.fullmatch(submission_id)):
            raise ValueError("submission_id 格式无效")
        style_anchor = str(payload.get("style_anchor") or "").strip()[:1000]
        camera_motion = str(payload.get("camera_motion") or "").strip()[:1000]
        audio_prompt = str(payload.get("audio_prompt") or "").strip()[:1000]
        fp_data = dict(fingerprint)
        if style_anchor:
            fp_data["style_anchor"] = style_anchor
        if camera_motion:
            fp_data["camera_motion"] = camera_motion
        if audio_prompt:
            fp_data["audio_prompt"] = audio_prompt
        identity = {
            "key_id": str(keyrec["id"]),
            "submission_id": submission_id,
            "idempotency_key": str(headers.get("Idempotency-Key") or "").strip() or None,
            "request_fingerprint": policy.sha256_hex(json.dumps(fp_data, sort_keys=True, ensure_ascii=False)),
        }
        # 已经受理过的重发直接还原任务，哪怕渠道这会儿满了或在修。
        existing = video_tasks.find_submission(self.cfg, **identity)
        if existing is not None:
            return _json(202, video_tasks.job_view(self.cfg, existing))
        self._require_open_channel()
        job_id = video_tasks.new_job_id()
        created = False
        pending_inputs = list(inputs) if inputs is not None else (
            [{
                "data": first_frame,
                "role": "first_frame",
                "kind": "image",
                "mime": "image/jpeg",
                "filename": "first_frame.jpg",
                "ext": ".jpg",
            }]
            if first_frame
            else []
        )
        try:
            # 附件先落盘，再和任务一起入库：任务一出现就能被认领，不能让 Worker 扑空。
            stored_list = storage.write_inputs(self.cfg, job_id, pending_inputs) if pending_inputs else []
            job, created = video_tasks.create_job(
                self.cfg, owner_id=keyrec["owner_id"], source=source, prompt=prompt, ratio=ratio,
                seconds=seconds, mode=mode, parent_id=parent["id"] if parent else None,
                root_id=(parent.get("root_id") or parent["id"]) if parent else None,
                extend_strategy=extend_strategy,
                style_anchor=style_anchor,
                camera_motion=camera_motion,
                audio_prompt=audio_prompt,
                job_id=job_id,
                inputs_meta=stored_list or None,
                **identity,
                video_allowed=True,
                allow_daily_seconds=keyrec["video_daily_seconds"],
            )
        finally:
            if pending_inputs and not created:
                storage.delete_job_files(self.cfg, job_id)
        return _json(202, video_tasks.job_view(self.cfg, job))

    def _create(self, keyrec: dict, headers, body: bytes) -> ApiResponse:
        parsed = _parse_submission(headers, body)
        payload = parsed["fields"]
        upload = parsed["input_reference"]
        prompt = _prompt(payload)
        size, ratio = policy.parse_size(payload.get("size"))
        seconds = policy.parse_seconds(payload.get("seconds"))
        crop = policy.parse_crop(payload.get("crop"))
        image_ref = payload.get("image_ref") or None
        if image_ref and upload is not None:
            raise ValueError("input_reference 与 image_ref 只能二选一")
        if image_ref:
            upload = self._referenced_image(keyrec, str(image_ref))
        if crop is not None and upload is None:
            raise ValueError("crop 只能在带首帧时使用")

        last_upload = parsed["last_frame"]
        last_ref = payload.get("last_frame_ref") or None
        if last_ref and last_upload is not None:
            raise ValueError("last_frame 与 last_frame_ref 只能二选一")
        if last_ref:
            last_upload = self._referenced_image(keyrec, str(last_ref))
        if last_upload is not None and upload is None:
            raise ValueError("last_frame 需要同时提供首帧 input_reference 或 image_ref")

        raw_ref_count = (
            len(parsed["reference_images"])
            + len(parsed["reference_videos"])
            + len(parsed["reference_audios"])
            + len(parsed["reference_docs"])
        )
        planned_count = (1 if upload is not None else 0) + (1 if last_upload is not None else 0) + raw_ref_count
        if planned_count > policy.MAX_ATTACHMENTS:
            raise ValueError("附件最多 %d 个" % policy.MAX_ATTACHMENTS)

        inputs: list[dict] = []
        fp_attachments: list[dict] = []
        if upload is not None:
            prepared_first = prepare_first_frame(upload, ratio, crop)
            inputs.append({
                "data": prepared_first,
                "role": "first_frame",
                "kind": "image",
                "mime": "image/jpeg",
                "filename": "first_frame.jpg",
                "ext": ".jpg",
            })
            fp_attachments.append({"role": "first_frame", "sha256": hashlib.sha256(upload).hexdigest()})
        if last_upload is not None:
            prepared_last = prepare_first_frame(last_upload, ratio, None)
            inputs.append({
                "data": prepared_last,
                "role": "last_frame",
                "kind": "image",
                "mime": "image/jpeg",
                "filename": "last_frame.jpg",
                "ext": ".jpg",
            })
            fp_attachments.append({"role": "last_frame", "sha256": hashlib.sha256(last_upload).hexdigest()})

        ref_items = self._collect_references(keyrec, parsed)
        inputs.extend(ref_items)
        for item in ref_items:
            fp_attachments.append({"role": item["role"], "sha256": hashlib.sha256(item["data"]).hexdigest()})
        if ref_items:
            mode = "ref2v"
        elif last_upload is not None:
            mode = "fl2v"
        elif upload is not None:
            mode = "i2v"
        else:
            mode = "t2v"

        return self._submit(
            keyrec, headers, payload, prompt=prompt, ratio=ratio, seconds=seconds,
            mode=mode, inputs=inputs,
            fingerprint={
                "mode": mode,
                "prompt": prompt,
                "size": size,
                "seconds": seconds,
                "crop": crop,
                "image": hashlib.sha256(upload).hexdigest() if upload is not None else "",
                "attachments": fp_attachments,
            },
        )

    def _collect_references(self, keyrec: dict, parsed: dict) -> list[dict]:
        items: list[dict] = []
        for idx, raw_item in enumerate(parsed["reference_images"]):
            if raw_item.get("image_ref"):
                data = self._referenced_image(keyrec, str(raw_item["image_ref"]))
                mime = ""
                filename = f"ref-image-{idx + 1}"
            else:
                data = raw_item["data"]
                mime = str(raw_item.get("mime") or "")
                filename = str(raw_item.get("filename") or f"ref-image-{idx + 1}")
            prepared, out_mime, out_ext = prepare_reference_image(data, mime_hint=mime)
            items.append({
                "data": prepared,
                "role": "reference_image",
                "kind": "image",
                "mime": out_mime,
                "filename": _safe_filename(filename, out_ext, f"ref-image-{idx + 1}"),
                "ext": out_ext,
            })
        for idx, raw_item in enumerate(parsed["reference_videos"]):
            data, out_mime, out_ext = validate_reference_binary(
                raw_item["data"], "video",
                mime_hint=str(raw_item.get("mime") or ""),
                filename=str(raw_item.get("filename") or ""),
            )
            items.append({
                "data": data,
                "role": "reference_video",
                "kind": "video",
                "mime": out_mime,
                "filename": _safe_filename(str(raw_item.get("filename") or ""), out_ext, f"ref-video-{idx + 1}"),
                "ext": out_ext,
            })
        for idx, raw_item in enumerate(parsed["reference_audios"]):
            data, out_mime, out_ext = validate_reference_binary(
                raw_item["data"], "audio",
                mime_hint=str(raw_item.get("mime") or ""),
                filename=str(raw_item.get("filename") or ""),
            )
            items.append({
                "data": data,
                "role": "reference_audio",
                "kind": "audio",
                "mime": out_mime,
                "filename": _safe_filename(str(raw_item.get("filename") or ""), out_ext, f"ref-audio-{idx + 1}"),
                "ext": out_ext,
            })
        for idx, raw_item in enumerate(parsed["reference_docs"]):
            data, out_mime, out_ext = validate_reference_binary(
                raw_item["data"], "doc",
                mime_hint=str(raw_item.get("mime") or ""),
                filename=str(raw_item.get("filename") or ""),
            )
            items.append({
                "data": data,
                "role": "reference_doc",
                "kind": "doc",
                "mime": out_mime,
                "filename": _safe_filename(str(raw_item.get("filename") or ""), out_ext, f"ref-doc-{idx + 1}"),
                "ext": out_ext,
            })
        return items

    def _referenced_image(self, keyrec: dict, image_ref: str) -> bytes:
        video_match = policy.VIDEO_REF_RE.fullmatch(image_ref)
        if video_match:
            return self._video_frame_bytes(keyrec, video_match.group(1), video_match.group(2))
        match = policy.IMAGE_REF_RE.fullmatch(image_ref)
        if not match:
            raise ValueError("image_ref 格式无效")
        image = self._get_image_task(self.cfg, keyrec, match.group(1), int(match.group(2)))
        if image is not None and image.get("expired"):
            raise video_tasks.VideoTaskError(410, "image_expired", "参考图已过期")
        if image is None or not image.get("data"):
            raise video_tasks.VideoTaskError(404, "not_found", "参考图片不存在")
        return image["data"]

    def _video_frame_bytes(self, keyrec: dict, job_id: str, variant: str) -> bytes:
        job = self._own(keyrec, job_id)
        if job["status"] != "completed":
            raise video_tasks.VideoTaskError(409, "video_not_ready", "视频尚未生成完成")
        asset = video_tasks.get_asset(self.cfg, job_id, variant)
        path = storage.asset_path(self.cfg, job_id, variant)
        if asset is None or int(asset["is_cleaned"]) or int(asset["expires_at"]) < time.time() or not path.is_file():
            raise video_tasks.VideoTaskError(410, "video_expired", "视频帧已过期或不存在")
        return path.read_bytes()

    def _require_ready_parent(self, keyrec: dict, job_id: str) -> dict:
        parent = self._own(keyrec, job_id)
        if parent["status"] != "completed":
            raise video_tasks.VideoTaskError(409, "video_not_ready", "视频尚未生成完成")
        now = time.time()
        expires_at = int(parent.get("expires_at") or 0)
        if parent.get("deleted_at") or (expires_at and expires_at <= now):
            raise video_tasks.VideoTaskError(410, "video_expired", "视频已过期，不能再继续操作")
        return parent

    def _remix(self, keyrec: dict, headers, job_id: str, body: bytes) -> ApiResponse:
        parent = self._require_ready_parent(keyrec, job_id)
        payload = _json_body(body)
        prompt = _prompt(payload)
        seconds = policy.parse_seconds(payload.get("seconds", parent["seconds"]))
        if not video_tasks.parent_available(self.cfg, parent):
            raise video_tasks.VideoTaskError(409, "parent_account_unavailable", "这条已不能继续改")
        return self._submit(
            keyrec, headers, payload, prompt=prompt, ratio=str(parent["ratio"]), seconds=seconds,
            mode="remix", parent=parent,
            fingerprint={"remix": job_id, "prompt": prompt, "seconds": seconds},
        )

    def _extend(self, keyrec: dict, headers, job_id: str, body: bytes) -> ApiResponse:
        parent = self._require_ready_parent(keyrec, job_id)
        parsed = _parse_submission(headers, body)
        payload = parsed["fields"]
        prompt = _prompt(payload)
        seconds = policy.parse_seconds(payload.get("seconds", parent["seconds"]))
        requested = policy.parse_extend_strategy(payload.get("strategy"))
        thread_ok = video_tasks.parent_available(self.cfg, parent)
        last_frame_bytes: bytes | None = None
        if requested == "thread":
            if not thread_ok:
                raise video_tasks.VideoTaskError(409, "parent_account_unavailable", "原账号暂不可用，无法同对话续接")
            strategy = "thread"
        elif requested == "last_frame":
            last_frame_bytes = self._video_frame_bytes(keyrec, job_id, "last_frame")
            strategy = "last_frame"
        else:
            if thread_ok:
                strategy = "thread"
            else:
                try:
                    last_frame_bytes = self._video_frame_bytes(keyrec, job_id, "last_frame")
                except video_tasks.VideoTaskError:
                    raise video_tasks.VideoTaskError(409, "parent_account_unavailable", "这条已不能继续延长")
                strategy = "last_frame"
        inputs: list[dict] = []
        if strategy == "last_frame" and last_frame_bytes is not None:
            prepared_first = prepare_first_frame(last_frame_bytes, str(parent["ratio"]), None)
            inputs.append({
                "data": prepared_first,
                "role": "first_frame",
                "kind": "image",
                "mime": "image/jpeg",
                "filename": "last_frame.jpg",
                "ext": ".jpg",
            })
        ref_items = self._collect_references(keyrec, parsed)
        if len(inputs) + len(ref_items) > policy.MAX_ATTACHMENTS:
            raise ValueError("附件最多 %d 个" % policy.MAX_ATTACHMENTS)
        inputs.extend(ref_items)
        return self._submit(
            keyrec, headers, payload, prompt=prompt, ratio=str(parent["ratio"]), seconds=seconds,
            mode="extend", extend_strategy=strategy, parent=parent, inputs=inputs,
            fingerprint={
                "extend": job_id,
                "strategy": strategy,
                "prompt": prompt,
                "seconds": seconds,
                "attachments": [{"role": i["role"], "sha256": hashlib.sha256(i["data"]).hexdigest()} for i in inputs],
            },
        )

    def _edit(self, keyrec: dict, headers, job_id: str, body: bytes) -> ApiResponse:
        parent = self._require_ready_parent(keyrec, job_id)
        parsed = _parse_submission(headers, body)
        payload = parsed["fields"]
        prompt = _prompt(payload)
        seconds = policy.parse_seconds(payload.get("seconds", parent["seconds"]))
        if not video_tasks.parent_available(self.cfg, parent):
            raise video_tasks.VideoTaskError(409, "parent_account_unavailable", "这条已不能继续编辑")
        inputs = self._collect_references(keyrec, parsed)
        if len(inputs) > policy.MAX_ATTACHMENTS:
            raise ValueError("附件最多 %d 个" % policy.MAX_ATTACHMENTS)
        return self._submit(
            keyrec, headers, payload, prompt=prompt, ratio=str(parent["ratio"]), seconds=seconds,
            mode="edit", parent=parent, inputs=inputs,
            fingerprint={
                "edit": job_id,
                "prompt": prompt,
                "seconds": seconds,
                "attachments": [{"role": i["role"], "sha256": hashlib.sha256(i["data"]).hexdigest()} for i in inputs],
            },
        )

    # ---------- 查询与操作 ----------

    def _list(self, keyrec: dict, query: str) -> ApiResponse:
        params = parse_qs(query or "")
        try:
            limit = int((params.get("limit") or ["20"])[0])
        except ValueError:
            limit = 0
        if not 1 <= limit <= 100:
            raise ValueError("limit 必须在 1 到 100 之间")
        source_raw = str((params.get("source") or [""])[0] or "").strip().lower()
        if source_raw not in ("", "all", "web", "api"):
            raise ValueError("source 必须是 web、api 或 all")
        expired_raw = str((params.get("expired") or ["all"])[0] or "all").strip().lower()
        if expired_raw not in ("all", "exclude", "only"):
            raise ValueError("expired 必须是 exclude、only 或 all")
        rows, has_more, first_id, last_id = video_tasks.list_jobs(
            self.cfg, key_id=str(keyrec["id"]), limit=limit,
            after=(params.get("after") or [None])[0], order=(params.get("order") or ["desc"])[0],
            source=source_raw, expired=expired_raw,
        )
        return _json(200, {
            "object": "list",
            "data": video_tasks.job_views(self.cfg, rows),
            "first_id": first_id,
            "last_id": last_id,
            "has_more": has_more,
            "quota": video_tasks.quota_snapshot(
                self.cfg, keyrec["owner_id"], limit=keyrec["video_daily_seconds"]),
        })

    def _detail(self, keyrec: dict, job_id: str) -> ApiResponse:
        view = video_tasks.job_view(self.cfg, self._own(keyrec, job_id))
        pending = view["status"] in ("queued", "in_progress")
        return _json(200, view, (("openai-poll-after-ms", "5000"),) if pending else ())

    def _cancel(self, keyrec: dict, job_id: str) -> ApiResponse:
        result = video_tasks.cancel_job(self.cfg, job_id, key_id=str(keyrec["id"]))
        return _json(200, result) if result else policy.public_error(404, "not_found")

    def _delete(self, keyrec: dict, job_id: str) -> ApiResponse:
        result = video_tasks.delete_job(self.cfg, job_id, key_id=str(keyrec["id"]))
        if result is None:
            return policy.public_error(404, "not_found")
        storage.delete_job_files(self.cfg, job_id)
        return _json(200, result)

    # ---------- 取文件 ----------

    def _content(self, method: str, job_id: str, query: str, headers) -> ApiResponse:
        params = {name: values[0] for name, values in parse_qs(query or "").items()}
        variant = params.get("variant", "video")
        if variant not in storage.VIDEO_KINDS:
            return policy.public_error(400, "bad_request", "variant 无效")
        job = video_tasks.get_job(self.cfg, job_id) if policy.VIDEO_ID_RE.fullmatch(job_id) else None
        if params.get("sig"):
            if job is None or not storage.verify_signature(
                    self.cfg, job_id, variant, str(job["key_id"]), params.get("expires", ""), params["sig"]):
                return policy.public_error(403, "bad_request", "签名无效或已过期")
        else:
            keyrec, denied = self._member(headers, readonly=True)
            if denied is not None:
                return denied
            if job is None or str(job["key_id"]) != str(keyrec["id"]):
                return policy.public_error(404, "not_found")
        if job["status"] != "completed":
            return policy.public_error(409, "video_not_ready")
        now = time.time()
        asset = video_tasks.get_asset(self.cfg, job_id, variant)
        path = storage.asset_path(self.cfg, job_id, variant)
        hot_valid = (
            asset is not None
            and not int(asset["is_cleaned"])
            and int(asset["expires_at"]) >= now
            and path.is_file()
        )
        if hot_valid:
            return self._serve_hot_asset(method, job_id, variant, path, headers)
        source = str(job.get("source") or "api")
        message = (
            "视频已过期（网页作品云端保留 90 天）"
            if source == "web"
            else "API 视频已过期（保留 24 小时）"
        )
        return policy.public_error(410, "video_expired", message)

    def _serve_hot_asset(self, method: str, job_id: str, variant: str, path: Path, headers) -> ApiResponse:
        mime = storage.ASSET_MIMES[variant]
        base = [("Cache-Control", storage.CACHE_CONTROL[variant])]
        if variant == "video":
            base.append(("Content-Disposition", 'attachment; filename="bampiao-%s.mp4"' % job_id))
        if not self.direct_media:
            return ApiResponse(200, b"", mime, tuple(base + storage.accel_headers(job_id, variant)))
        base.append(("Accept-Ranges", "bytes"))
        size = path.stat().st_size
        if method == "HEAD":
            return ApiResponse(200, b"", mime, tuple(base + [("Content-Length", str(size))]))
        start, end = _byte_range(headers.get("Range"), size)
        if start is None:
            return ApiResponse(200, path.read_bytes(), mime, tuple(base))
        if start < 0:
            return ApiResponse(416, b"", mime, tuple(base + [("Content-Range", "bytes */%d" % size)]))
        with open(path, "rb") as handle:
            handle.seek(start)
            data = handle.read(end - start + 1)
        return ApiResponse(206, data, mime, tuple(base + [("Content-Range", "bytes %d-%d/%d" % (start, end, size))]))

def _byte_range(value, size: int) -> tuple[int | None, int | None]:
    """单段 Range。看不懂、多段或前后颠倒就当没带，整份返回；
    起点越过文件尾、或要最后 0 字节，返回 (-1, -1)，调用方回 416。"""
    match = _RANGE_RE.match(str(value or "").strip())
    if not match or match.group(1) == match.group(2) == "":
        return None, None
    first, last = match.groups()
    if first == "":
        suffix = int(last)
        if suffix == 0 or size == 0:
            return -1, -1
        return max(0, size - suffix), size - 1
    start = int(first)
    if last and int(last) < start:
        return None, None
    if start >= size:
        return -1, -1
    return start, min(int(last), size - 1) if last else size - 1


def _prompt(payload: dict) -> str:
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt 不能为空")
    return prompt


def _json_body(body: bytes) -> dict:
    try:
        payload = json.loads(body.decode("utf-8") if body else "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("请求体不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    return payload


def _data_url(value, *, prefix: str = "data:image/", field_name: str = "input_reference") -> tuple[bytes, str]:
    """只收 data:<mime>;base64,… 形式的数据，不替用户去抓外部网址。"""
    head, _, encoded = str(value or "").partition(",")
    if not (head.startswith(prefix) and head.endswith(";base64")):
        raise ValueError("%s 请上传文件，或使用 %s…;base64 数据地址" % (field_name, prefix))
    mime = head[5:-7].strip().lower()
    try:
        return base64.b64decode(encoded, validate=True), mime
    except (binascii.Error, ValueError) as exc:
        raise ValueError("%s 的 base64 无法解析" % field_name) from exc


def _parse_json_ref_list(raw, *, field_name: str, data_prefix: str, url_keys: tuple[str, ...]) -> list[dict]:
    if raw is None or raw == "":
        return []
    if not isinstance(raw, list):
        raise ValueError("%s 必须是数组" % field_name)
    out: list[dict] = []
    for item in raw:
        if isinstance(item, dict):
            if item.get("image_ref") and field_name == "reference_images":
                out.append({"image_ref": str(item["image_ref"]), "filename": str(item.get("filename") or "")})
                continue
            url = next((item.get(k) for k in url_keys if item.get(k)), None)
            if url is None:
                raise ValueError("%s 缺少 data URL 或引用" % field_name)
            data, mime = _data_url(url, prefix=data_prefix, field_name=field_name)
            out.append({"data": data, "mime": mime, "filename": str(item.get("filename") or "")})
        elif isinstance(item, str):
            if field_name == "reference_images" and (
                policy.VIDEO_REF_RE.fullmatch(item) or policy.IMAGE_REF_RE.fullmatch(item)
            ):
                out.append({"image_ref": item, "filename": ""})
            else:
                data, mime = _data_url(item, prefix=data_prefix, field_name=field_name)
                out.append({"data": data, "mime": mime, "filename": ""})
        else:
            raise ValueError("%s 元素格式无效" % field_name)
    return out


def _safe_filename(raw: str, ext: str, fallback: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+", "_", str(raw or "").strip()).strip("._")
    if not name:
        return fallback + ext
    if not name.lower().endswith(ext):
        name = name[:80] + ext
    return name[:120]


def _parse_submission(headers, body: bytes) -> dict:
    """取出字段、首尾帧及多模态参考附件。不替用户抓外部网址。"""
    result: dict = {
        "fields": {},
        "input_reference": None,
        "last_frame": None,
        "reference_images": [],
        "reference_videos": [],
        "reference_audios": [],
        "reference_docs": [],
    }
    ctype = str(headers.get("Content-Type") or "")
    if not ctype.lower().startswith("multipart/form-data"):
        payload = _json_body(body)
        result["fields"] = payload
        reference = payload.get("input_reference")
        if reference is not None:
            raw_val = reference.get("image_url") if isinstance(reference, dict) else reference
            data, _ = _data_url(raw_val, prefix="data:image/", field_name="input_reference")
            result["input_reference"] = data
        last_ref = payload.get("last_frame")
        if last_ref is not None:
            raw_val = last_ref.get("image_url") if isinstance(last_ref, dict) else last_ref
            data, _ = _data_url(raw_val, prefix="data:image/", field_name="last_frame")
            result["last_frame"] = data
        result["reference_images"] = _parse_json_ref_list(
            payload.get("reference_images"),
            field_name="reference_images",
            data_prefix="data:image/",
            url_keys=("image_url", "url", "data_url"),
        )
        result["reference_videos"] = _parse_json_ref_list(
            payload.get("reference_videos"),
            field_name="reference_videos",
            data_prefix="data:video/",
            url_keys=("video_url", "url", "data_url"),
        )
        result["reference_audios"] = _parse_json_ref_list(
            payload.get("reference_audios"),
            field_name="reference_audios",
            data_prefix="data:audio/",
            url_keys=("audio_url", "url", "data_url"),
        )
        result["reference_docs"] = _parse_json_ref_list(
            payload.get("reference_docs"),
            field_name="reference_docs",
            data_prefix="data:",
            url_keys=("doc_url", "file_url", "url", "data_url"),
        )
        return result
    from email import policy as email_policy
    from email.parser import BytesParser

    prefix = ("Content-Type: %s\r\nMIME-Version: 1.0\r\n\r\n" % ctype).encode("ascii", "ignore")
    message = BytesParser(policy=email_policy.default).parsebytes(prefix + body)
    if not message.is_multipart():
        raise ValueError("multipart 请求不完整")
    fields: dict = {}
    for part in message.iter_parts():
        name = str(part.get_param("name", header="content-disposition") or "")
        filename = str(part.get_filename() or "")
        part_ctype = str(part.get_content_type() or "").lower()
        data = part.get_payload(decode=True) or b""
        if name == "input_reference":
            result["input_reference"] = data
        elif name == "last_frame":
            result["last_frame"] = data
        elif name in ("reference_images", "reference_images[]"):
            if data:
                result["reference_images"].append({"data": data, "mime": part_ctype, "filename": filename})
        elif name in ("reference_videos", "reference_videos[]"):
            if data:
                result["reference_videos"].append({"data": data, "mime": part_ctype, "filename": filename})
        elif name in ("reference_audios", "reference_audios[]"):
            if data:
                result["reference_audios"].append({"data": data, "mime": part_ctype, "filename": filename})
        elif name in ("reference_docs", "reference_docs[]"):
            if data:
                result["reference_docs"].append({"data": data, "mime": part_ctype, "filename": filename})
        elif name and data:
            try:
                fields[name] = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("表单文字必须使用 UTF-8") from exc
    if result["input_reference"] is None and "input_reference[image_url]" in fields:
        data, _ = _data_url(fields["input_reference[image_url]"], prefix="data:image/", field_name="input_reference")
        result["input_reference"] = data
    if result["last_frame"] is None and "last_frame[image_url]" in fields:
        data, _ = _data_url(fields["last_frame[image_url]"], prefix="data:image/", field_name="last_frame")
        result["last_frame"] = data
    result["fields"] = fields
    return result


def prepare_reference_image(data: bytes, *, mime_hint: str = "") -> tuple[bytes, str, str]:
    """参考图保持原画幅比例：GIF 原样透传（保留动图），其余摆正方向、缩到长边 1920、输出 JPEG/PNG。"""
    from PIL import Image, ImageOps

    if len(data) > policy.MAX_INPUT_BYTES:
        raise storage.VideoStorageError("body_too_large", "单张参考图不能超过 10 MB", 413)
    try:
        with Image.open(io.BytesIO(data)) as source:
            detected_mime = str(Image.MIME.get(source.format or "") or "").lower()
            if detected_mime not in policy.ALLOWED_REF_IMAGE_TYPES:
                raise ValueError("参考图只支持 JPEG、PNG、WebP、GIF")
            if source.width * source.height > FIRST_FRAME_MAX_PIXELS:
                raise ValueError("参考图像素太大，请先缩小再传")
            if detected_mime == "image/gif":
                return data, "image/gif", ".gif"
            image = ImageOps.exif_transpose(source)
            keep_png = detected_mime == "image/png" and (
                image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
            )
            if keep_png:
                image = image.convert("RGBA")
                image.thumbnail((FIRST_FRAME_LONG_SIDE, FIRST_FRAME_LONG_SIDE), Image.LANCZOS)
                out = io.BytesIO()
                image.save(out, format="PNG")
                return out.getvalue(), "image/png", ".png"
            if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
                layer = image.convert("RGBA")
                image = Image.new("RGB", layer.size, (255, 255, 255))
                image.paste(layer, mask=layer.getchannel("A"))
            else:
                image = image.convert("RGB")
            image.thumbnail((FIRST_FRAME_LONG_SIDE, FIRST_FRAME_LONG_SIDE), Image.LANCZOS)
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=92)
            return out.getvalue(), "image/jpeg", ".jpg"
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("参考图不是有效图片") from exc


def validate_reference_binary(data: bytes, kind: str, *, mime_hint: str = "", filename: str = "") -> tuple[bytes, str, str]:
    limit = policy.MAX_INPUT_BYTES_BY_KIND[kind]
    if not data:
        raise ValueError("参考附件内容为空")
    if len(data) > limit:
        raise storage.VideoStorageError(
            "body_too_large",
            "参考附件不能超过 %d MB" % (limit // (1024 * 1024)),
            413,
        )
    allowed_map = {
        "video": policy.ALLOWED_REF_VIDEO_TYPES,
        "audio": policy.ALLOWED_REF_AUDIO_TYPES,
        "doc": policy.ALLOWED_REF_DOC_TYPES,
    }[kind]
    mime = str(mime_hint or "").split(";", 1)[0].strip().lower()
    ext = allowed_map.get(mime)
    if not ext and filename:
        guess = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if guess in allowed_map.values():
            ext = guess
            mime = _EXT_TO_MIME.get(guess, mime)
    if not ext:
        label = {"video": "视频", "audio": "音频", "doc": "文档"}[kind]
        raise ValueError("不支持的参考%s格式" % label)
    if kind == "video" and ext in (".mp4", ".mov", ".3gp") and (len(data) < 12 or data[4:8] != b"ftyp"):
        raise ValueError("参考视频不是有效的 MP4/MOV/3GP 文件")
    if kind == "doc" and ext == ".pdf" and not data.startswith(b"%PDF-"):
        raise ValueError("参考文档不是有效的 PDF 文件")
    return data, mime, ext


def prepare_first_frame(data: bytes, ratio: str, crop=None) -> bytes:
    """把用户给的图变成可以直接交给上游的首帧：摆正方向、裁到目标比例、缩到够用的大小、存成 JPEG。"""
    from PIL import Image, ImageOps

    if len(data) > policy.MAX_INPUT_BYTES:
        raise storage.VideoStorageError("body_too_large", "首帧不能超过 10 MB", 413)
    try:
        with Image.open(io.BytesIO(data)) as source:
            if str(Image.MIME.get(source.format or "") or "").lower() not in policy.ALLOWED_IMAGE_TYPES:
                raise ValueError("首帧只支持 JPEG、PNG、WebP")
            if source.width * source.height > FIRST_FRAME_MAX_PIXELS:
                raise ValueError("首帧像素太大，请先缩小再传")
            image = ImageOps.exif_transpose(source)
            if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
                layer = image.convert("RGBA")
                image = Image.new("RGB", layer.size, (255, 255, 255))
                image.paste(layer, mask=layer.getchannel("A"))
            image = image.convert("RGB")
    except ValueError:
        raise
    except Exception as exc:  # 坏图、截断、解码炸弹，Pillow 各有各的异常
        raise ValueError("首帧不是有效图片") from exc
    x, y, width, height = policy.crop_box(image.width, image.height, ratio, crop)
    image = image.crop((x, y, x + width, y + height))
    image.thumbnail((FIRST_FRAME_LONG_SIDE, FIRST_FRAME_LONG_SIDE), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=92)
    return out.getvalue()


def _json(status: int, payload: dict, headers=()) -> ApiResponse:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return ApiResponse(status, body, "application/json; charset=utf-8", tuple(headers))
