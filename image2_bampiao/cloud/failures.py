"""Failure semantics shared by synchronous and asynchronous generation."""

from .. import why

CONTENT_POLICY_ERROR_CODE = "content_policy_violation"
CONTENT_POLICY_ACTION = "revise_prompt"
CONTENT_POLICY_MESSAGE = (
    "提示词被内容安全策略拒绝，请修改提示词后重新提交；"
    "换账号或原样重试不会解决。"
)


class PolicyViolationError(RuntimeError):
    """The prompt was refused upstream; retrying with another account is wasteful."""

    error_code = CONTENT_POLICY_ERROR_CODE
    http_status = 400
    action_required = CONTENT_POLICY_ACTION
    retryable_without_change = False

    def __init__(self, message: str | None = None):
        super().__init__(message or CONTENT_POLICY_MESSAGE)


def preferred_failure(items, default, *, code):
    """Prefer a confirmed policy refusal; otherwise retain the first failure."""
    return next(
        (item for item in items if code(item) == CONTENT_POLICY_ERROR_CODE),
        items[0] if items else default,
    )


class TaskDeadlineExceeded(RuntimeError):
    """The task-wide generation deadline expired before another image could start."""


def failure_fields(exc: Exception) -> tuple[str, str]:
    code = str(getattr(exc, "error_code", "") or "").strip()
    if code == "upload_unavailable":
        return "network", str(exc) or "参考图上传通道超时，请稍后重试"
    if code == CONTENT_POLICY_ERROR_CODE:
        return code, str(exc) or CONTENT_POLICY_MESSAGE
    if code == "server_busy":
        return code, str(exc) or "图片生成并发已满，请稍后重试"
    text = str(exc or "").strip()
    info = why.classify(text, "")
    reason = info.detail
    if info.cls == "other" and text:
        reason = why.explain(text)
    return info.cls, reason
