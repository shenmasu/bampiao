from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .cloud import CloudError


@dataclass
class HeartbeatState:
    job_id: str
    lease_id: str
    account_ref: str
    prompt_sha256: str
    submitted_at: int = 0
    thread_ref: str = ""
    user_bubble_count: int = 0
    attachment_count: int = 0
    stage: str = "accepted"
    cancel_requested: bool = False
    lease_lost: bool = False
    consecutive_failures: int = 0
    stopped: bool = False
    task: asyncio.Task[Any] | None = None
    last_ok_at: float = 0.0
    last_error: str = ""
    gov_lease_id: str = ""
    fencing_token: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class HeartbeatManager:
    """每个在途任务一条独立心跳协程，绝不等待浏览器操作。"""

    def __init__(
        self,
        send: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
        *,
        interval: float = 20.0,
        timeout: float = 10.0,
        logger: Any = None,
        on_beat_ok: Callable[[HeartbeatState], Any] | None = None,
        on_lease_lost: Callable[[HeartbeatState], Any] | None = None,
        lease_seconds: float = 0.0,
    ) -> None:
        self.send = send
        self.interval = interval
        self.timeout = timeout
        self.logger = logger
        self.on_beat_ok = on_beat_ok
        self.on_lease_lost = on_lease_lost
        self.lease_seconds = float(lease_seconds or 0.0)
        self.states: dict[str, HeartbeatState] = {}
        self.consecutive_failures = 0
        self.accepting_claims = True
        self._lock = asyncio.Lock()

    def start(
        self,
        *,
        job_id: str,
        lease_id: str,
        account_ref: str,
        prompt_sha256: str,
        submitted_at: int = 0,
        thread_ref: str = "",
        user_bubble_count: int = 0,
        attachment_count: int = 0,
        stage: str = "accepted",
        gov_lease_id: str = "",
        fencing_token: int = 0,
    ) -> HeartbeatState:
        previous = self.states.get(job_id)
        if previous is not None:
            previous.stopped = True
            if previous.task is not None and not previous.task.done():
                previous.task.cancel()
        state = HeartbeatState(
            job_id=job_id,
            lease_id=lease_id,
            account_ref=account_ref,
            prompt_sha256=prompt_sha256,
            submitted_at=submitted_at,
            thread_ref=thread_ref,
            user_bubble_count=user_bubble_count,
            attachment_count=attachment_count,
            stage=stage,
            last_ok_at=time.time(),
            gov_lease_id=str(gov_lease_id or ""),
            fencing_token=int(fencing_token or 0),
        )
        self.states[job_id] = state
        state.task = asyncio.create_task(self._run(state))
        return state

    def update(self, job_id: str, **fields: Any) -> None:
        state = self.states.get(job_id)
        if state is None:
            return
        for key, value in fields.items():
            if hasattr(state, key) and value is not None:
                setattr(state, key, value)

    async def stop(self, job_id: str) -> None:
        state = self.states.pop(job_id, None)
        if state is None:
            return
        state.stopped = True
        if state.task is not None:
            state.task.cancel()
            try:
                await state.task
            except (asyncio.CancelledError, Exception):
                pass

    async def stop_all(self) -> None:
        for job_id in list(self.states):
            await self.stop(job_id)

    def note_pool_success(self) -> None:
        self.consecutive_failures = 0
        if not self.accepting_claims:
            self.accepting_claims = True
            if self.logger:
                self.logger.info("claims_resumed")

    async def flush(self, job_id: str) -> None:
        state = self.states.get(job_id)
        if state is not None and not state.stopped:
            await self._beat(state)

    async def _run(self, state: HeartbeatState) -> None:
        while not state.stopped:
            await self._beat(state)
            if state.stopped:
                break
            await asyncio.sleep(self.interval)

    async def _beat(self, state: HeartbeatState) -> None:
        async with state.lock:
            await self._beat_locked(state)

    async def _beat_locked(self, state: HeartbeatState) -> None:
        payload = {
            "lease_id": state.lease_id,
            "stage": state.stage,
            "account_ref": state.account_ref,
            "thread_ref": state.thread_ref,
            "submitted_at": state.submitted_at,
            "prompt_sha256": state.prompt_sha256,
            "user_bubble_count": state.user_bubble_count,
            "attachment_count": state.attachment_count,
        }
        try:
            body = await asyncio.wait_for(
                self.send(state.job_id, payload), timeout=self.timeout
            )
            state.consecutive_failures = 0
            self.consecutive_failures = 0
            if not self.accepting_claims:
                self.accepting_claims = True
                if self.logger:
                    self.logger.info("claims_resumed")
            state.last_ok_at = time.time()
            state.last_error = ""
            if body.get("cancel_requested"):
                state.cancel_requested = True
            if body.get("lease_id"):
                state.lease_id = str(body["lease_id"])
            if self.on_beat_ok is not None:
                await self._invoke_callback(
                    self.on_beat_ok, state, event="heartbeat_callback_error"
                )
            if self.logger:
                self.logger.info(
                    "heartbeat_ok",
                    job_id=state.job_id,
                    stage=state.stage,
                    lease_until=body.get("lease_until"),
                )
        except Exception as exc:
            state.last_error = f"{type(exc).__name__}:{exc}"
            if isinstance(exc, CloudError) and exc.status == 409:
                state.stopped = True
                state.lease_lost = True
                if self.logger:
                    self.logger.error(
                        "heartbeat_lease_lost",
                        job_id=state.job_id,
                        error=state.last_error,
                    )
                if self.on_lease_lost is not None:
                    await self._invoke_callback(
                        self.on_lease_lost,
                        state,
                        event="heartbeat_lease_lost_callback_error",
                    )
                return
            state.consecutive_failures += 1
            self.consecutive_failures += 1
            if (
                getattr(state, "gov_lease_id", "")
                and self.lease_seconds > 0
                and (time.time() - float(getattr(state, "last_ok_at", 0.0)))
                >= self.lease_seconds
            ):
                state.stopped = True
                state.lease_lost = True
                if self.logger:
                    self.logger.error(
                        "heartbeat_lease_expired_local",
                        job_id=state.job_id,
                        gov_lease_id=state.gov_lease_id,
                    )
                if self.on_lease_lost is not None:
                    await self._invoke_callback(
                        self.on_lease_lost,
                        state,
                        event="heartbeat_lease_lost_callback_error",
                    )
                return
            if self.consecutive_failures >= 3:
                was_accepting = self.accepting_claims
                self.accepting_claims = False
                if was_accepting and self.logger:
                    self.logger.error(
                        "claims_paused",
                        consecutive=self.consecutive_failures,
                        error=state.last_error,
                    )
            if self.logger:
                self.logger.error(
                    "heartbeat_failed",
                    job_id=state.job_id,
                    consecutive=self.consecutive_failures,
                    error=state.last_error,
                )

    async def _invoke_callback(
        self,
        callback: Callable[[HeartbeatState], Any],
        state: HeartbeatState,
        *,
        event: str,
    ) -> None:
        try:
            result = callback(state)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 - 回调故障不能打断心跳
            if self.logger:
                self.logger.error(
                    event,
                    job_id=state.job_id,
                    error_type=type(exc).__name__,
                )
