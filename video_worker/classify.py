from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .rule_engine import get_rule_engine


@dataclass(frozen=True)
class Classification:
    reason: str | None
    resubmit_allowed: bool | None = None
    account_status: str | None = None
    retry_after: int | None = None


_INITIAL_PATTERNS = get_rule_engine().current().patterns
QUOTA_RE = _INITIAL_PATTERNS["quota"]
ACTUAL_QUOTA_RE = _INITIAL_PATTERNS["actual_quota"]
HOURLY_QUOTA_RE = _INITIAL_PATTERNS["hourly_quota"]
POLICY_RE = _INITIAL_PATTERNS["policy"]
REGION_RE = _INITIAL_PATTERNS["region"]
BUSY_RE = _INITIAL_PATTERNS["busy"]
QUESTION_RE = _INITIAL_PATTERNS["question"]
UNKNOWN_RE = _INITIAL_PATTERNS["unknown"]
CHALLENGE_TEXT_RE = _INITIAL_PATTERNS["challenge_text"]


def _page_state_flag(page_state: Any, key: str) -> bool:
    return isinstance(page_state, dict) and bool(page_state.get(key))


def _is_login_page(page_state: Any) -> bool:
    if not isinstance(page_state, dict):
        return False
    url = str(page_state.get("url") or "")
    path = str(page_state.get("path") or "")
    return (
        "/login" in url
        or path.rstrip("/").endswith("/login")
        or bool(page_state.get("login_page"))
        or bool(page_state.get("signed_out"))
    )


def _has_challenge_ui(
    page_state: Any, challenge_text_re: re.Pattern[str] | None = None
) -> bool:
    if not isinstance(page_state, dict):
        return False
    if any(
        _page_state_flag(page_state, key)
        for key in (
            "challenge",
            "verify_wall",
            "human_verify",
            "second_factor",
            "captcha",
            "login_form",
        )
    ):
        return True
    notice = str(page_state.get("notice") or "")
    pattern = challenge_text_re or get_rule_engine().current().patterns[
        "challenge_text"
    ]
    return bool(pattern.search(notice))


def classify(
    text: str | None,
    page_state: dict[str, Any] | None = None,
    http_status: int | None = None,
) -> Classification:
    """按契约第 9 节分类；页面状态与 HTTP 状态参与验证墙判断。"""
    text = text or ""
    state = page_state or {}
    rules = get_rule_engine().current()
    patterns = rules.patterns

    if _is_login_page(state) or _has_challenge_ui(state, patterns["challenge_text"]):
        return Classification("challenge", False, "challenge")
    if http_status == 403 and (
        state.get("one_tap_attempted")
        or state.get("session_403_after_one_tap")
        or state.get("session_403")
    ):
        return Classification("challenge", False, "challenge")

    if patterns["policy"].search(text):
        return Classification("content_policy", False, None)
    if patterns["quota"].search(text) or patterns["actual_quota"].search(text):
        if patterns["hourly_quota"].search(text):
            return Classification(
                "rate_limited_hourly",
                True,
                "cooldown",
                int(rules.constants["hourly_quota_s"]),
            )
        return Classification("rate_limited_7d", True, "full")
    if patterns["region"].search(text):
        return Classification("region_blocked", True, "paused")
    if patterns["busy"].search(text):
        return Classification("upstream_busy", True, None)
    if patterns["question"].search(text):
        return Classification("channel_question", None, None)
    if patterns["unknown"].search(text):
        return Classification("unknown", False, None)
    return Classification(None, None, None)


def classify_no_send() -> Classification:
    return Classification("not_sent", True, None)
