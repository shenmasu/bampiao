"""Muse page contract backed by Hatch Noise RPC."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .classify import classify
from .hatch_client import (
    HatchClient,
    HatchError,
    HatchSessionNotFound,
    HatchVmUnavailableError,
)
from .muse_page import (
    GeneratedResult,
    MuseAuthRedirect,
    MuseCancelled,
    MuseChallenge,
    MuseFetchError,
    MuseNotSent,
    MusePage,
    MusePageError,
    MuseRefused,
    MuseSendUnconfirmed,
    MuseVmUnavailable,
    PageObservation,
    PreparedSubmission,
    SubmitResult,
    classify_observation,
    normalize_thread_ref,
    sha256_text,
    user_bubble_matches_prompt,
)
from .transcode import validate_fetched_original


def _text_from(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    for key in ("text", "content", "value", "message"):
        item = value.get(key)
        if isinstance(item, str):
            return item
    return ""


def _parts_text(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, str):
        if value:
            found.append(value)
    elif isinstance(value, dict):
        text_val = value.get("text")
        if isinstance(text_val, str) and text_val:
            found.append(text_val)
        for key in ("parts", "content", "user", "assistant", "model", "payload"):
            if key in value and key != "text":
                found.extend(_parts_text(value[key]))
    elif isinstance(value, list):
        for item in value:
            found.extend(_parts_text(item))
    return [item for item in found if item]


def _walk(value: Any):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


def _media_name(value: str, fallback: str) -> str:
    parsed = urlparse(value)
    name = Path(parsed.path or value).name
    return name if "." in name else fallback


def _video_attachment(node: dict[str, Any], index: int) -> dict[str, Any] | None:
    mime = str(
        node.get("mime_type")
        or node.get("mimeType")
        or node.get("mime")
        or node.get("content_type")
        or ""
    )
    kind = str(node.get("kind") or node.get("type") or "")
    variants = node.get("variants") if isinstance(node.get("variants"), dict) else {}
    original = variants.get("original")
    url = node.get("url") or (original if isinstance(original, str) else "")
    path = node.get("path") or ""
    handle = node.get("media_handle") or node.get("mediaHandle") or ""
    video = (
        kind == "video"
        or mime.lower().startswith("video/")
        or any(str(item).lower().split("?", 1)[0].endswith((".mp4", ".mov", ".webm", ".m4v")) for item in (url, path, original) if item)
    )
    if not video or not (url or path or handle):
        return None
    source = str(url or path or handle)
    return {
        "idx": index,
        "order": node.get("order", index),
        "video": True,
        "media_name": str(node.get("filename") or _media_name(source, f"muse-video-{index}.mp4")),
        "url": str(url) if url else "",
        "path": str(path) if path else "",
        "media_handle": str(handle) if handle else "",
        "mime_type": mime or "video/mp4",
    }


class HatchPage(MusePage):
    """Drop-in page implementation that keeps ``VideoWorker``'s state machine."""

    def __init__(
        self,
        account: dict[str, Any],
        config: Any,
        logger: Any = None,
        *,
        binding: Any = None,
    ) -> None:
        super().__init__(page=None, config=config, logger=logger)
        self.account = account
        self.client = HatchClient(account, config, logger=logger, binding=binding)
        self._history: dict[str, Any] = {}
        self._events: list[dict[str, Any]] = []
        self._last_stream_events: list[dict[str, Any]] = []
        self._input_paths: list[Path] = []
        self._sessions_before: set[str] = set()
        self._connected = False
        self._thread_ref = ""

    def export_refreshed_cookies(self) -> tuple[dict[str, str], dict[str, int], bool]:
        return self.client.export_refreshed_cookies()

    async def _ensure_connected(self) -> None:
        if not self._connected:
            try:
                await self.client.connect()
            except HatchVmUnavailableError as exc:
                raise MuseVmUnavailable(str(exc)) from exc
            except HatchError as exc:
                if exc.status in (401, 403):
                    raise MuseAuthRedirect(str(exc)) from exc
                raise MusePageError(str(exc)) from exc
            self._connected = True

    @staticmethod
    def _event_list(history: Any) -> list[dict[str, Any]]:
        if not isinstance(history, dict):
            return []
        result = history.get("result")
        container = result if isinstance(result, dict) else history
        for key in ("chat_events", "events", "messages"):
            value = container.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        found: list[dict[str, Any]] = []
        for item in _walk(history):
            if item is history:
                continue
            if "event_name" in item or "message" in item:
                found.append(item)
        return found

    def _observation_from_history(self, history: dict[str, Any]) -> PageObservation:
        events = self._event_list(history)
        users: list[str] = []
        user_orders: list[int] = []
        agents: list[dict[str, Any]] = []
        attachments: list[dict[str, Any]] = []
        agent_texts: list[str] = []
        notice_parts: list[str] = []
        session_id = ""
        generating = False
        for event_index, event in enumerate(events):
            for candidate in _walk(event):
                for key in ("session_id", "sessionId", "thread_id", "threadId"):
                    if isinstance(candidate.get(key), str) and candidate[key]:
                        session_id = candidate[key]
                attachment = _video_attachment(candidate, len(attachments))
                if attachment is not None:
                    attachment["order"] = event_index
                    if not any(
                        attachment["media_name"] == old.get("media_name")
                        for old in attachments
                    ):
                        attachments.append(attachment)
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            name = str(event.get("event_name") or event.get("name") or payload.get("event_name") or "")
            if name in {"delta.presentation", "presentation", "delta"}:
                generating = False
            elif name in {"generation.started", "generation.pending", "chat.started"}:
                generating = True
            elif str(payload.get("status") or "").lower() in {"pending", "in_progress", "running", "streaming"}:
                generating = True

            role = str(event.get("role") or payload.get("role") or event.get("author") or "").lower()
            message = event.get("message")
            text = ""
            if isinstance(message, dict):
                role = str(message.get("role") or message.get("author") or role).lower()
                if isinstance(message.get("user"), (dict, list, str)):
                    role = "user"
                    text = "\n".join(_parts_text(message["user"]))
                elif isinstance(message.get("assistant"), (dict, list, str)):
                    role = "assistant"
                    text = "\n".join(_parts_text(message["assistant"]))
                elif message.get("parts") is not None:
                    text = "\n".join(_parts_text(message["parts"]))
                else:
                    text = _text_from(message)
            if not text:
                raw_display = event.get("display_text") or payload.get("display_text") or payload.get("content")
                if isinstance(raw_display, str) and raw_display:
                    text = raw_display
                elif payload.get("metadata") and isinstance(payload["metadata"], dict) and payload["metadata"].get("parts"):
                    text = "\n".join(_parts_text(payload["metadata"]["parts"]))
                else:
                    text = _text_from(payload) or _text_from(event)
            if not role:
                if name.endswith(".user") or name == "message.user":
                    role = "user"
                elif name.endswith(".assistant") or name == "message.assistant" or "presentation" in name:
                    role = "assistant"
            if text:
                if role in {"user", "human"}:
                    users.append(text)
                    user_orders.append(event_index)
                elif role in {"assistant", "agent", "model"} or "presentation" in name:
                    agents.append({"order": event_index, "text": text})
                    agent_texts.append(text)
                notice_parts.append(text)
        if session_id:
            self._thread_ref = session_id if session_id.startswith("http") else f"{self.config.muse_site}/thread/{session_id}"
        notice = "\n".join(notice_parts[-3:])
        lower = notice.lower()
        challenge = any(term in lower for term in ("captcha", "verify you are human", "人机验证", "二次验证"))
        signed_out = "/login" in str(history.get("url") or "") or "signed_out" in lower
        return PageObservation(
            url=self._thread_ref,
            path=urlparse(self._thread_ref).path,
            user_bubbles=users,
            user_bubble_orders=user_orders,
            user_bubble_matches_prompt=[False] * len(users),
            agent_text="\n".join(agent_texts),
            agent_bubbles=agents,
            stop_visible=generating,
            attachments=attachments,
            notice=notice,
            signed_out=signed_out,
            challenge_visible=challenge,
            textarea_empty=True,
            textarea_matches_prompt=True,
            send_enabled=True,
        )

    async def observe(self) -> PageObservation:
        await self._ensure_connected()
        for attempt in range(2):
            try:
                self._history = await self.client.history(session_id=self.client.session_id)
                break
            except HatchSessionNotFound:
                raise
            except HatchError as exc:
                if exc.status in (401, 403):
                    raise MuseAuthRedirect(str(exc)) from exc
                if exc.status in (502, 503, 504) and attempt == 0:
                    self._connected = False
                    await asyncio.sleep(2.0)
                    await self._ensure_connected()
                    continue
                raise MusePageError(str(exc)) from exc
        self._events = self._event_list(self._history)
        return self._observation_from_history(self._history)

    async def open_thread(self, thread_ref: str, *, wait_stable: bool = False) -> PageObservation:
        await self._ensure_connected()
        self._thread_ref = normalize_thread_ref(thread_ref)
        self.client.session_id = self._thread_ref.rstrip("/").rsplit("/", 1)[-1] if "/thread/" in self._thread_ref else thread_ref
        try:
            observation = await self.observe()
        except HatchSessionNotFound as exc:
            raise MusePageError(str(exc)) from exc
        return observation

    @staticmethod
    def _extract_session_ids(value: Any) -> list[str]:
        found: list[str] = []
        for node in _walk(value):
            for key in ("session_id", "sessionId", "thread_id", "threadId"):
                item = node.get(key)
                if isinstance(item, str) and item and item not in found:
                    found.append(item)
        return found

    async def prepare_submission(
        self,
        prompt: str,
        *,
        thread_ref: str = "",
        input_path: Path | None = None,
        input_paths: list[Path] | None = None,
        existing_thread: bool = False,
    ) -> PreparedSubmission:
        self._sessions_before = set()
        if thread_ref:
            observation = await self.open_thread(thread_ref)
        else:
            await self._ensure_connected()
            fresh_sid = str(uuid.uuid4())
            self.client.session_id = fresh_sid
            self._thread_ref = f"{self.config.muse_site}/thread/{fresh_sid}"
            thread_ref = f"/thread/{fresh_sid}"
            if hasattr(self.client, "sessions_list"):
                try:
                    self._sessions_before = set(self._extract_session_ids(await self.client.sessions_list()))
                except Exception:
                    pass
            observation = PageObservation()
        self._input_paths = [
            Path(path)
            for path in (input_paths if input_paths is not None else ([input_path] if input_path is not None else []))
            if path is not None
        ]
        return PreparedSubmission(
            prompt=prompt,
            prompt_sha256=sha256_text(prompt),
            thread_ref=thread_ref,
            user_bubble_count=len(observation.user_bubbles),
            attachment_count=len(observation.attachments),
            baseline_media_names=[str(item["media_name"]) for item in observation.attachments if item.get("media_name")],
            prepared_at=int(time.time()),
        )

    def _matched_bubble_index(self, observation: PageObservation, prepared: PreparedSubmission) -> int:
        start = max(0, int(prepared.user_bubble_count))
        for idx in range(start, len(observation.user_bubbles)):
            if user_bubble_matches_prompt(observation.user_bubbles[idx], prepared.prompt):
                return idx
        if len(observation.user_bubbles) > start:
            return len(observation.user_bubbles) - 1
        return start

    async def send_prepared(self, prepared: PreparedSubmission, *, cancel_check=None) -> SubmitResult:
        if cancel_check and cancel_check():
            raise MuseCancelled("cancelled")
        target_sid = (
            prepared.thread_ref.rstrip("/").rsplit("/", 1)[-1]
            if "/thread/" in str(prepared.thread_ref or "")
            else ""
        )
        if target_sid and not getattr(self.client, "session_id", None):
            self.client.session_id = target_sid
        self._last_stream_events = await self.client.chat_stream(
            prepared.prompt,
            input_paths=self._input_paths,
            session_id=self.client.session_id or None,
        )
        prepared.clicked = True
        if not self.client.session_id:
            discovered = self._extract_session_id(self._last_stream_events)
            if not discovered and hasattr(self.client, "sessions_list"):
                try:
                    current_ids = self._extract_session_ids(await self.client.sessions_list())
                    fresh_ids = [sid for sid in current_ids if sid not in self._sessions_before]
                    discovered = fresh_ids[0] if fresh_ids else ""
                except Exception:
                    discovered = ""
            if discovered:
                self.client.session_id = discovered
        if not self.client.session_id:
            raise MuseSendUnconfirmed("Hatch 未返回对话 session", thread_ref="")
        observation: PageObservation | None = None
        for attempt in range(4):
            try:
                observation = await self.observe()
                break
            except HatchSessionNotFound as exc:
                if attempt >= 3:
                    if not self._last_stream_events:
                        prepared.clicked = False
                        raise MuseNotSent("Hatch 对话未创建") from exc
                    raise MuseSendUnconfirmed("Hatch 新对话历史暂未可见", thread_ref="") from exc
                await asyncio.sleep(1.0)
        assert observation is not None
        if observation.signed_out or observation.challenge_visible:
            raise MuseChallenge(observation.notice)
        sid = str(self.client.session_id or "").strip()
        raw_thread = f"{self.config.muse_site}/thread/{sid}" if sid else self._thread_ref
        thread = normalize_thread_ref(raw_thread)
        if not thread or "/thread/" not in thread:
            raise MuseSendUnconfirmed("Hatch 未返回对话 session", thread_ref="")
        return SubmitResult(
            sent=True,
            thread_ref=thread,
            user_bubble_count=self._matched_bubble_index(observation, prepared),
            attachment_count=len(observation.attachments),
            sent_at=prepared.prepared_at,
            prompt_sha256=prepared.prompt_sha256,
            baseline_media_names=list(prepared.baseline_media_names),
            page=self,
        )

    async def answer_channel_question(self, prompt: str = "") -> SubmitResult:
        reply = str(prompt or self.config.channel_question_reply)
        before = await self.observe()
        prepared = PreparedSubmission(
            prompt=reply,
            prompt_sha256=sha256_text(reply),
            thread_ref=normalize_thread_ref(before.url or self._thread_ref),
            user_bubble_count=len(before.user_bubbles),
            attachment_count=len(before.attachments),
            baseline_media_names=[
                str(item["media_name"]) for item in before.attachments if item.get("media_name")
            ],
            prepared_at=int(time.time()),
        )
        prev_inputs = self._input_paths
        self._input_paths = []
        try:
            return await self.send_prepared(prepared)
        finally:
            self._input_paths = prev_inputs

    async def find_pending_thread(self, prompt: str, *, since_at: int = 0) -> str:
        await self._ensure_connected()
        sessions = await self.client.sessions_list()
        raw_list = (
            (sessions.get("result") or {}).get("sessions")
            if isinstance(sessions.get("result"), dict)
            else sessions.get("sessions")
        )
        candidates = raw_list if isinstance(raw_list, list) else []
        for entry in candidates[:8]:
            if not isinstance(entry, dict):
                continue
            sid = str(entry.get("session_id") or entry.get("id") or "").strip()
            if not sid:
                continue
            updated_ms = int(entry.get("updated_at_ms") or entry.get("created_at_ms") or 0)
            if since_at and updated_ms and updated_ms < (since_at - 120) * 1000:
                continue
            try:
                hist = await self.client.history(session_id=sid)
            except HatchSessionNotFound:
                continue
            obs = self._observation_from_history(hist)
            if any(user_bubble_matches_prompt(bubble, prompt) for bubble in obs.user_bubbles):
                return f"/thread/{sid}"
        return ""

    @staticmethod
    def _extract_session_id(events: list[dict[str, Any]]) -> str:
        for node in _walk(events):
            for key in ("session_id", "sessionId", "thread_id", "threadId"):
                value = node.get(key)
                if isinstance(value, str) and value:
                    return value
        return ""

    async def wait_generation(self, *, baseline_media_names, exclude_media_names=None, timeout=None, prompt=None, prompt_sha256=None, cancel_check=None, allow_question=True, baseline_attachment_count=None, user_bubble_count=None, followup=None, resumed=False) -> PageObservation:
        deadline = time.monotonic() + (timeout or self.config.generation_timeout_seconds)
        while time.monotonic() < deadline:
            if cancel_check and cancel_check():
                raise MuseCancelled("cancelled")
            observation = await self.observe()
            fresh = self.new_video_attachments(
                observation,
                baseline_media_names,
                exclude_media_names,
                baseline_attachment_count=baseline_attachment_count,
                prompt=prompt,
                user_bubble_count=user_bubble_count,
                followup=followup,
            )
            classification = classify_observation(
                observation,
                prompt,
                baseline_media_names=baseline_media_names,
                exclude_media_names=exclude_media_names,
                baseline_attachment_count=baseline_attachment_count,
                user_bubble_count=user_bubble_count,
                followup=followup,
            )
            if classification.reason == "challenge":
                raise MuseChallenge(observation.notice or observation.agent_text)
            if classification.reason == "channel_question" and allow_question and not fresh:
                raise MuseRefused(classification, observation.agent_text)
            if classification.reason and classification.reason != "channel_question":
                raise MuseRefused(classification, observation.agent_text or observation.notice)
            if fresh:
                return observation
            await asyncio.sleep(2.5)
        raise MusePageError("Hatch generation timed out")

    async def fetch_original(self, observation: PageObservation, out_path: Path, *, media_name: str, expected_seconds: float | None = None, accepted_seconds=None, thread_ref: str = "", cancel_check=None, on_event=None) -> GeneratedResult:
        target = next((item for item in observation.attachments if item.get("media_name") == media_name), None)
        if target is None:
            raise MuseFetchError(f"Hatch media not found: {media_name}")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        attempts: list[str] = []
        sources = []
        url = str(target.get("url") or "")
        handle = str(target.get("media_handle") or "")
        path = str(target.get("path") or "")
        if handle:
            sources.append(("idea_media", lambda: self.client.download_idea_media(handle) if hasattr(self.client, "download_idea_media") else self.client._fs().idea_media(handle)))
        if "/idea-cards/media/" in url:
            sources.append(("idea_media_url", lambda: self.client.download_idea_media_url(url) if hasattr(self.client, "download_idea_media_url") else self.client._fs().idea_media_from_url(url)))
        if url.startswith(("http://", "https://")) and ".metaaivm.com" in url.lower():
            sources.append(("media_raw", lambda: self.client.download_media_url(url) if hasattr(self.client, "download_media_url") else self.client._fs().media_url(url)))
        if path:
            sources.append(("fs_raw", lambda: self.client.download_raw(path) if hasattr(self.client, "download_raw") else self.client._fs().raw(path)))
        if url.startswith("sandbox://"):
            sources.append(("fs_raw_url", lambda: self.client.download_raw(url) if hasattr(self.client, "download_raw") else self.client._fs().raw(url)))
        if url.startswith(("http://", "https://")) and ".metaaivm.com" not in url.lower():
            sources.append(("external_url", lambda: self.client.auth.request_url(url)))
        for kind, fetch in sources:
            if cancel_check and cancel_check():
                raise MuseCancelled("cancelled")
            started = time.monotonic()
            try:
                raw = await fetch()
                if hasattr(raw, "content"):
                    raw = raw.content
                out_path.write_bytes(bytes(raw))
                info = validate_fetched_original(out_path, expected_seconds=expected_seconds, accepted_seconds=accepted_seconds)
                if on_event:
                    on_event("fetch_attempt", kind=kind, reload=False, ok=True, elapsed_ms=int((time.monotonic() - started) * 1000))
                return GeneratedResult(out_path, media_name=media_name, width=int(info["width"]), height=int(info["height"]), duration=float(info["duration"]), thread_ref=thread_ref or self._thread_ref, info=info)
            except Exception as exc:
                attempts.append(f"{kind}:{type(exc).__name__}:{str(exc)[:160]}")
                if on_event:
                    on_event("fetch_attempt", kind=kind, reload=False, ok=False, elapsed_ms=int((time.monotonic() - started) * 1000), error=attempts[-1])
                try:
                    out_path.unlink(missing_ok=True)
                except OSError:
                    pass
                if kind != sources[-1][0]:
                    try:
                        await self.client.reconnect()
                    except Exception:
                        pass
        raise MuseFetchError("Hatch fetch failed: " + "; ".join(attempts))

    async def close(self) -> None:
        await self.client.close()
        self._connected = False
