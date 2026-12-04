"""HTTP responses shared by cloud generation endpoints."""

import json
from dataclasses import dataclass
from typing import Mapping

from . import tasks

MAX_BODY_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class ApiResponse:
    status: int
    body: bytes
    content_type: str
    headers: tuple[tuple[str, str], ...] = ()


def json_response(status: int, payload: Mapping) -> ApiResponse:
    body = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return ApiResponse(status, body, "application/json; charset=utf-8")


def error_response(
    status: int,
    message: str,
    code: str = "",
    *,
    headers: tuple[tuple[str, str], ...] = (),
) -> ApiResponse:
    error = {"message": message}
    if code:
        error["code"] = code
    body = json.dumps(
        {"error": error},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return ApiResponse(status, body, "application/json; charset=utf-8", headers)


def daily_quota_response(error: tasks.DailyLimitExceeded) -> ApiResponse:
    message = (
        "今天只剩 %d 张，本次需要 %d 张；请减少数量或明天再来"
        % (error.available, error.requested)
        if error.available > 0
        else "这个 key 今天的出图额度用完了"
    )
    return error_response(
        429,
        message,
        "daily_limit",
        headers=(("Retry-After", str(tasks.seconds_until_usage_reset())),),
    )


def ledger_unavailable_response() -> ApiResponse:
    return error_response(
        503,
        "额度账本暂时不可用，任务没有提交",
        "ledger_unavailable",
    )
