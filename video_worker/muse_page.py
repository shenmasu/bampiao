from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .classify import Classification, classify
from .config import WorkerConfig
from .transcode import validate_fetched_original


class MusePageError(RuntimeError):
    pass


class MuseNotSent(MusePageError):
    pass


class MuseSendUnconfirmed(MusePageError):
    def __init__(self, message: str, *, thread_ref: str = "") -> None:
        self.thread_ref = thread_ref
        super().__init__(message)


class MuseCancelled(MusePageError):
    pass


class MuseRefused(MusePageError):
    def __init__(self, classification: Classification, text: str = "") -> None:
        self.classification = classification
        self.text = text
        super().__init__(classification.reason or "refused")


class MuseChallenge(MusePageError):
    pass


class MuseFetchError(MusePageError):
    pass


class MuseAuthRedirect(MusePageError):
    """Muse 把会话失效的号重定向到 Meta 登录页或落地首页。"""

    pass


class MuseVmUnavailable(MusePageError):
    """Muse 上游 Hatch VM 分配临时不可用（vmResolutionIssue=retryable），应单号冷却并切号，不触发全局维护熔断。"""

    pass


# 查看器弹窗里挑目标片：排除点开前就有的旧 blob，取弹窗内最大且元数据有效的 blob video。
# 真 Muse 弹窗不显示文件名（12-18 实测），不能按 media_name 筛。
VIEWER_PICK_JS = r"""([staleSrc]) => {
  let best = null;
  document.querySelectorAll('video').forEach(v => {
    const src = v.currentSrc || v.src || '';
    if (!(src.startsWith('blob:') || /^https?:\/\//i.test(src)) || staleSrc.includes(src)) return;
    const dialog = v.closest('[role=dialog],[aria-modal=true]');
    if (!dialog) return;
    if (!(v.videoWidth > 0) || !(v.duration > 0) || !isFinite(v.duration)) return;
    const area = v.videoWidth * v.videoHeight;
    if (!best || (best.src.startsWith('http') && src.startsWith('blob:')) ||
        (best.src.startsWith('blob:') === src.startsWith('blob:') && area > best.area)) {
      best = {src, width: v.videoWidth, height: v.videoHeight, duration: v.duration, area};
    }
  });
  if (best) return best;
  document.querySelectorAll('source').forEach(s => {
    const src = s.src || s.getAttribute('src') || '';
    const v = s.closest('video');
    const dialog = v && v.closest('[role=dialog],[aria-modal=true]');
    if (!v || !dialog || !(src.startsWith('blob:') || /^https?:\/\//i.test(src)) || staleSrc.includes(src)) return;
    if (!(v.videoWidth > 0) || !(v.duration > 0) || !isFinite(v.duration)) return;
    const area = v.videoWidth * v.videoHeight;
    if (!best || (best.src.startsWith('http') && src.startsWith('blob:')) ||
        (best.src.startsWith('blob:') === src.startsWith('blob:') && area > best.area)) {
      best = {src, width: v.videoWidth, height: v.videoHeight, duration: v.duration, area};
    }
  });
  return best;
}"""


@dataclass
class PageObservation:
    url: str = ""
    path: str = ""
    user_bubbles: list[str] = field(default_factory=list)
    user_bubble_orders: list[int] = field(default_factory=list)
    user_bubble_matches_prompt: list[bool] = field(default_factory=list)
    agent_text: str = ""
    agent_bubbles: list[dict[str, Any]] = field(default_factory=list)
    stop_visible: bool = False
    attachments: list[dict[str, Any]] = field(default_factory=list)
    notice: str = ""
    signed_out: bool = False
    challenge_visible: bool = False
    textarea_empty: bool = True
    textarea_text: str = ""
    textarea_matches_prompt: bool = False
    send_enabled: bool = False


@dataclass
class PreparedSubmission:
    prompt: str
    prompt_sha256: str
    thread_ref: str
    user_bubble_count: int
    attachment_count: int
    baseline_media_names: list[str]
    prepared_at: int
    clicked: bool = False


@dataclass
class SubmitResult:
    sent: bool
    thread_ref: str = ""
    user_bubble_count: int = 0
    attachment_count: int = 0
    sent_at: int = 0
    prompt_sha256: str = ""
    baseline_media_names: list[str] = field(default_factory=list)
    page: Any = None


@dataclass
class GeneratedResult:
    original_path: Path
    media_name: str = ""
    width: int = 0
    height: int = 0
    duration: float = 0.0
    thread_ref: str = ""
    info: dict[str, Any] = field(default_factory=dict)


PROMPT_MATCH_JS = r"""
function normalize_prompt_text(value) {
  return String(value == null ? '' : value)
    .replace(/[\s\u3000\u00a0]+/g, ' ')
    .trim();
}
function normalize_user_bubble_text(value) {
  let text = String(value == null ? '' : value).trim();
  if (text.startsWith('你：') || text.startsWith('你:')) {
    text = text.slice(2).replace(/^\s+/, '');
  }
  return normalize_prompt_text(text);
}
function strip_prompt_truncation_suffix(value) {
  return String(value || '')
    .replace(/(?:\s*(?:\.{3,}|…+|展开(?:全文)?|显示更多|show more))+$/i, '')
    .trim();
}
function normalized_prompt_matches_text(value, prompt) {
  const bubble = normalize_prompt_text(value);
  const target = normalize_prompt_text(prompt);
  if (!bubble || !target) return false;
  if (bubble === target) return true;
  const trimmed = strip_prompt_truncation_suffix(bubble);
  if (trimmed === bubble) return false;
  const need = Math.min(24, Array.from(target).length);
  return Array.from(trimmed).length >= need && target.startsWith(trimmed);
}
function user_bubble_matches_prompt(value, prompt) {
  return normalized_prompt_matches_text(normalize_user_bubble_text(value), prompt);
}
function prompt_input_matches(value, prompt) {
  return normalize_prompt_text(value) === normalize_prompt_text(prompt);
}
"""


OBSERVE_JS = (
    r"""
(cfg) => {
"""
    + PROMPT_MATCH_JS
    + r"""
  const bodyText = document.body ? (document.body.innerText || '') : '';
  const nodeOrder = new Map();
  if (document.body) {
    let n = 0;
    const w = document.createTreeWalker(document.body, NodeFilter.SHOW_ELEMENT);
    while (w.nextNode()) nodeOrder.set(w.currentNode, n++);
  }
  const orderOf = node => nodeOrder.has(node) ? nodeOrder.get(node) : -1;
  const userNodes = [...document.querySelectorAll(cfg.userBubbleSelector)];
  const agentNodes = [...document.querySelectorAll(cfg.agentBubbleSelector)];
  const userEntries = userNodes
    .map(e => ({text: (e.innerText || '').trim(), order: orderOf(e)}))
    .filter(x => x.text);
  const agentEntries = agentNodes
    .map(e => ({text: (e.innerText || '').trim(), order: orderOf(e)}))
    .filter(x => x.text);
  const users = userEntries.map(x => x.text);
  const userOrders = userEntries.map(x => x.order);
  const userMatches = userEntries.map(x => user_bubble_matches_prompt(x.text, cfg.prompt || ''));
  const agents = agentEntries.map(x => x.text);
  const stopEl = document.querySelector(cfg.stopSelector);
  const stop = !!(stopEl && stopEl.offsetParent !== null);
  function mediaName(value) {
    const text = String(value || '');
    const uuid = text.match(/[A-Za-z0-9][A-Za-z0-9._-]*-0-[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\.mp4/i);
    if (uuid) return uuid[0];
    const plain = text.match(/[A-Za-z0-9][A-Za-z0-9._-]*\.(?:mp4|webm|mov)\b/i);
    return plain ? plain[0] : '';
  }
  const atts = [...document.querySelectorAll(cfg.attachmentSelector)].map((a, i) => {
    const w = a.querySelector(cfg.videoWrapperSelector);
    const v = a.querySelector('video');
    const src = v ? (v.currentSrc || v.src || '') : '';
    const candidates = [
      src,
      a.getAttribute('aria-label') || '',
      a.getAttribute('title') || '',
      w ? (w.getAttribute('aria-label') || '') : '',
      w ? (w.getAttribute('title') || '') : '',
    ];
    a.querySelectorAll('[aria-label],[title]').forEach(e => {
      candidates.push(e.getAttribute('aria-label') || '', e.getAttribute('title') || '');
    });
    let name = '';
    for (const item of candidates) {
      name = mediaName(item);
      if (name) break;
    }
    return {
      idx: i,
      order: orderOf(a),
      tid: a.getAttribute('data-testid') || '',
      video: !!(w || v || /video/i.test(a.getAttribute('data-testid') || '')),
      media_name: name,
      src: src,
      fingerprint: (a.innerText || '').trim().slice(0, 120),
    };
  });
  let notice = bodyText;
  [...userNodes, ...agentNodes, ...document.querySelectorAll(cfg.attachmentSelector)]
    .forEach(node => {
      const text = (node.innerText || '').trim();
      if (text) notice = notice.split(text).join(' ');
    });
  const ta = document.querySelector(cfg.textareaSelector);
  const sendLabel = /^(?:发送|發送|傳送|send)(?:\s*(?:消息|訊息|message))?$/i;
  function isSendButton(x) {
    const a = (x.getAttribute('aria-label') || '').trim();
    const id = (x.getAttribute('data-testid') || '').trim();
    const t = (x.innerText || '').trim();
    if (/stop|停止|取消|cancel/i.test(a + ' ' + id + ' ' + t)) return false;
    if (sendLabel.test(a)) return true;
    if (/(?:^|[-_])send(?:$|[-_])/i.test(id)) return true;
    return t.length <= 16 && sendLabel.test(t);
  }
  let sendButton = document.querySelector(cfg.sendButtonSelector);
  if (!sendButton || sendButton.disabled || sendButton.offsetParent === null) {
    sendButton = [...document.querySelectorAll('button,[role=button]')].find(
      x => x.offsetParent !== null && !x.disabled
        && !x.closest('nav,aside,[role=navigation]') && isSendButton(x)
    );
  }
  const sendEnabled = !!sendButton;
  return {
    url: location.href,
    path: location.pathname,
    user_bubbles: users,
    user_bubble_orders: userOrders,
    user_bubble_matches_prompt: userMatches,
    agent_text: agents.length ? agents[agents.length - 1] : '',
    agent_bubbles: agentEntries,
    stop_visible: stop,
    attachments: atts,
    notice: notice.slice(-1500),
    signed_out: /log in|sign in|登录|登入|use another account/i.test(bodyText),
    challenge_visible: !!document.querySelector(
      '[data-testid*="challenge"], [data-testid*="captcha"], [role=dialog] [class*="verify"], ' +
      'iframe[src*="captcha"], [aria-label*="人机验证"], [aria-label*="验证码"]'
    ) || /人机验证|二次验证|安全验证|验证码|verify you are human|captcha/i.test(notice),
    textarea_empty: ta ? !(ta.value || '').trim() : true,
    textarea_text: ta ? String(ta.value || '') : '',
    textarea_matches_prompt: ta ? prompt_input_matches(ta.value, cfg.prompt || '') : false,
    send_enabled: sendEnabled,
  };
}
"""
)


SEND_JS = r"""
(cfg) => {
  const L = /^(?:发送|發送|傳送|send)(?:\s*(?:消息|訊息|message))?$/i;
  function ok(x) {
    const a = (x.getAttribute('aria-label') || '').trim();
    const id = (x.getAttribute('data-testid') || '').trim();
    const t = (x.innerText || '').trim();
    if (/stop|停止|取消|cancel/i.test(a + ' ' + id + ' ' + t)) return false;
    if (L.test(a)) return true;
    if (/(?:^|[-_])send(?:$|[-_])/i.test(id)) return true;
    return t.length <= 16 && L.test(t);
  }
  const selected = document.querySelector(cfg.sendButtonSelector);
  if (selected && !selected.disabled) { selected.click(); return 'clicked'; }
  const buttons = [...document.querySelectorAll('button,[role=button]')]
    .filter(x => x.offsetParent !== null && !x.disabled && !x.closest('nav,aside,[role=navigation]'));
  const b = buttons.find(ok);
  if (b) { b.click(); return 'clicked'; }
  return 'no-button';
}
"""


STOP_JS = r"""
(cfg) => {
  const selected = document.querySelector(cfg.stopSelector);
  if (selected && selected.offsetParent !== null && !selected.disabled) {
    selected.click();
    return 'clicked';
  }
  const buttons = [...document.querySelectorAll('button,[role=button]')]
    .filter(x => x.offsetParent !== null && !x.disabled && !x.closest('nav,aside,[role=navigation]'));
  const hit = buttons.find(x => {
    const text = [
      x.getAttribute('aria-label') || '',
      x.getAttribute('data-testid') || '',
      (x.innerText || '').trim(),
    ].join(' ');
    return /stop|停止|cancel|取消/i.test(text);
  });
  if (hit) { hit.click(); return 'clicked'; }
  return 'no-button';
}
"""


READY_JS = r"""
(cfg) => {
  const bySelector = [...document.querySelectorAll(cfg.textareaSelector)];
  const editable = [...document.querySelectorAll('textarea,[contenteditable="true"],[role="textbox"]')];
  const candidates = bySelector.concat(editable.filter(x => !bySelector.includes(x)));
  const visible = candidates.find(x => x.offsetParent !== null && !x.disabled
    && x.getAttribute('aria-disabled') !== 'true');
  if (!visible) return false;
  const h = document.querySelector('[data-hatch-shell-hydration-state]');
  if (h && h.getAttribute('data-hatch-shell-hydration-state') !== 'hydrated') return false;
  if (document.readyState === 'complete') {
    const text = document.body ? (document.body.innerText || '') : '';
    if (/Connecting\.{3}|正在连接|正在連線|正在预热|正在預熱|warming up/i.test(text)) return false;
  }
  return true;
}
"""

READY_DIAG_JS = r"""
(cfg) => {
  const bySelector = [...document.querySelectorAll(cfg.textareaSelector)];
  const editable = [...document.querySelectorAll('textarea,[contenteditable="true"],[role="textbox"]')];
  const candidates = bySelector.concat(editable.filter(x => !bySelector.includes(x)));
  const visible = candidates.filter(x => x.offsetParent !== null && !x.disabled
    && x.getAttribute('aria-disabled') !== 'true').length;
  const hydration = document.querySelector('[data-hatch-shell-hydration-state]');
  const body = document.body ? (document.body.innerText || '') : '';
  const info = {
    readyState: document.readyState,
    url: location.href,
    path: location.pathname,
    title: document.title || '',
    candidates: candidates.length,
    visible: visible,
    hydration: hydration ? hydration.getAttribute('data-hatch-shell-hydration-state') : '',
    connecting: /Connecting\.{3}|正在连接|正在連線|正在预热|正在預熱|warming up/i.test(body),
    bodyLength: body.length,
  };
  info.ready = visible > 0 && document.readyState === 'complete'
    && (!hydration || hydration.getAttribute('data-hatch-shell-hydration-state') === 'hydrated')
    && !info.connecting;
  return info;
}
"""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_user_bubble_text(text: str) -> str:
    value = str(text or "").strip()
    if value.startswith(("你：", "你:")):
        value = value[2:].lstrip()
    value = re.sub(r"^(?:\[(?:image|video|file):[^\]]+\]\s*)+", "", value, flags=re.IGNORECASE)
    if value.startswith(("你：", "你:")):
        value = value[2:].lstrip()
    return value.strip()


def normalize_prompt_text(text: str) -> str:
    return re.sub(r"[\s\u3000\u00a0]+", " ", str(text or "")).strip()


def _strip_prompt_truncation_suffix(text: str) -> str:
    return re.sub(
        r"(?:\s*(?:\.{3,}|…+|展开(?:全文)?|显示更多|show more))+$",
        "",
        str(text or ""),
        flags=re.IGNORECASE,
    ).strip()


def prompt_text_matches(value: str, prompt: str) -> bool:
    bubble = normalize_prompt_text(value)
    target = normalize_prompt_text(prompt)
    if not bubble or not target:
        return False
    if bubble == target:
        return True
    trimmed = _strip_prompt_truncation_suffix(bubble)
    if trimmed == bubble:
        # 没有截断记号就只认全等：比提示词短的前缀可能是别的单的气泡（O27③）
        return False
    need = min(24, len(target))
    return len(trimmed) >= need and target.startswith(trimmed)


def user_bubble_matches_prompt(value: str, prompt: str) -> bool:
    return prompt_text_matches(normalize_user_bubble_text(value), prompt)


def prompt_input_matches(value: str, prompt: str) -> bool:
    return normalize_prompt_text(value) == normalize_prompt_text(prompt)


def normalize_thread_ref(url: str) -> str:
    value = str(url or "").strip()
    if not value:
        return ""
    parts = urlsplit(value)
    path = parts.path or value.split("?", 1)[0]
    if path.startswith("/thread/"):
        return path
    return value


SEND_OBSERVE_SCHEDULE = (1.0, 3.0, 10.0, 25.0, 60.0)


def observation_url_type(observation: PageObservation) -> str:
    path = observation.path or urlsplit(observation.url).path
    value = str(path or "").rstrip("/") or "/"
    if value == "/thread/new":
        return "new"
    if value.startswith("/thread/"):
        return "thread"
    return "other"


def send_observe_fields(
    observation: PageObservation,
    prompt: str,
) -> dict[str, Any]:
    textarea_text = str(observation.textarea_text or "")
    last_bubble = observation.user_bubbles[-1] if observation.user_bubbles else ""
    return {
        "url_type": observation_url_type(observation),
        "user_bubble_count": len(observation.user_bubbles),
        "last_bubble_matches_prompt": bool(
            observation.user_bubbles
            and user_bubble_matches_prompt(last_bubble, prompt)
        ),
        "textarea_length": len(textarea_text),
        "textarea_matches_prompt": prompt_input_matches(textarea_text, prompt),
        "stop_visible": bool(observation.stop_visible),
        "send_enabled": bool(observation.send_enabled),
        "attachment_count": len(observation.attachments),
    }


def resolve_prompt_bubble_index(
    observation: PageObservation,
    prompt: str,
    user_bubble_count: int | None = None,
    *,
    allow_unique_fallback: bool = False,
) -> int:
    if not normalize_prompt_text(prompt):
        return -1
    bubbles = observation.user_bubbles or []
    if user_bubble_count is not None:
        try:
            candidate = int(user_bubble_count)
        except (TypeError, ValueError):
            candidate = -1
        if 0 <= candidate < len(bubbles) and user_bubble_matches_prompt(
            bubbles[candidate], prompt
        ):
            return candidate
    if user_bubble_count is not None and not allow_unique_fallback:
        return -1
    matches = [
        i
        for i, text in enumerate(bubbles)
        if user_bubble_matches_prompt(text, prompt)
    ]
    return matches[0] if len(matches) == 1 else -1


def _order_at(orders: list[Any], index: int) -> int | None:
    if index < 0 or index >= len(orders):
        return None
    try:
        return int(orders[index])
    except (TypeError, ValueError):
        return None


def _prompt_span(
    observation: PageObservation,
    prompt: str,
    user_bubble_count: int | None = None,
    followup: str | None = None,
) -> tuple[bool, list[tuple[str, list[dict[str, Any]]]]]:
    """按用户气泡序号定位本单，按段返回（回复文字, 附件），到下一个不属于本单的用户气泡之前。

    回答过一次通道追问时 followup 是答复原文：紧跟主提示词的 N+1 必须是答复气泡，
    范围延到 N+2，分两段 [N, N+1) 与 [N+1, N+2)；答复气泡对不上就当没找到，不猜。
    """
    index = resolve_prompt_bubble_index(observation, prompt, user_bubble_count)
    if index < 0:
        return False, []
    bubbles = observation.user_bubbles or []
    starts = [index]
    if followup:
        reply_index = index + 1
        if reply_index >= len(bubbles) or not user_bubble_matches_prompt(
            bubbles[reply_index], followup
        ):
            return False, []
        starts.append(reply_index)
    orders = observation.user_bubble_orders or []
    start_orders = [_order_at(orders, i) for i in starts]
    if any(order is None or order < 0 for order in start_orders):
        if len(bubbles) == 1 and not followup:
            return True, [(observation.agent_text or "", list(observation.attachments))]
        return True, []
    cuts = [int(order) for order in start_orders if order is not None]
    end_index = starts[-1] + 1
    end_order: int | None = None
    if end_index < len(bubbles):
        end_order = _order_at(orders, end_index)
        if end_order is None:
            return True, []
    bounds: list[int | None] = [*cuts[1:], end_order]
    parts: list[tuple[str, list[dict[str, Any]]]] = []
    for start, stop in zip(cuts, bounds):
        replies: list[str] = []
        for item in observation.agent_bubbles or []:
            try:
                order = int(item.get("order", -1))
            except (TypeError, ValueError):
                continue
            text = str(item.get("text") or "")
            if order > start and (stop is None or order < stop) and text:
                replies.append(text)
        attachments: list[dict[str, Any]] = []
        for item in observation.attachments:
            raw_order = item.get("order")
            try:
                order = int(raw_order) if raw_order is not None else -1
            except (TypeError, ValueError):
                order = -1
            if order > start and (stop is None or order < stop):
                attachments.append(item)
        parts.append(("\n".join(replies), attachments))
    return True, parts


def prompt_span_info(
    observation: PageObservation,
    prompt: str,
    user_bubble_count: int | None = None,
    *,
    followup: str | None = None,
) -> tuple[bool, list[str], list[dict[str, Any]]]:
    """按用户气泡序号定位本单，返回各段回复文字和本单范围内全部附件。"""
    found, parts = _prompt_span(observation, prompt, user_bubble_count, followup)
    return (
        found,
        [text for text, _atts in parts],
        [item for _text, atts in parts for item in atts],
    )


def prompt_reply_info(
    observation: PageObservation,
    prompt: str,
    user_bubble_count: int | None = None,
    *,
    followup: str | None = None,
) -> tuple[bool, str, list[dict[str, Any]]]:
    """按用户气泡序号定位本单，并返回本单范围内的回复和附件。"""
    found, segments, attachments = prompt_span_info(
        observation, prompt, user_bubble_count, followup=followup
    )
    return found, "\n".join(text for text in segments if text), attachments


def has_prompt_bubble(
    observation: PageObservation,
    prompt: str,
    user_bubble_count: int | None = None,
) -> bool:
    return prompt_reply_info(observation, prompt, user_bubble_count)[0]


def _fresh_among(
    observation: PageObservation,
    candidates: list[dict[str, Any]],
    baseline_media_names: list[str] | set[str],
    exclude_media_names: list[str] | set[str] | None = None,
    baseline_attachment_count: int | None = None,
) -> list[dict[str, Any]]:
    baseline = set(baseline_media_names)
    excluded = set(exclude_media_names or [])
    baseline_items: list[dict[str, Any]] = []
    if not baseline and baseline_attachment_count is not None:
        videos = [item for item in observation.attachments if item.get("video")]
        baseline_items = videos[: max(0, int(baseline_attachment_count))]
    baseline_ids = {
        (item.get("idx"), item.get("media_name"))
        for item in baseline_items
        if item.get("idx") is not None
    }
    return [
        item
        for item in candidates
        if item.get("video")
        and item.get("media_name")
        and item["media_name"] not in baseline
        and item["media_name"] not in excluded
        and item not in baseline_items
        and (item.get("idx"), item.get("media_name")) not in baseline_ids
    ]


def _fresh_video_attachments(
    observation: PageObservation,
    baseline_media_names: list[str] | set[str],
    exclude_media_names: list[str] | set[str] | None = None,
    *,
    baseline_attachment_count: int | None = None,
    prompt: str | None = None,
    user_bubble_count: int | None = None,
    followup: str | None = None,
) -> list[dict[str, Any]]:
    if prompt is not None and str(prompt).strip():
        found, _reply, candidates = prompt_reply_info(
            observation, prompt, user_bubble_count, followup=followup
        )
        if not found:
            return []
    else:
        candidates = list(observation.attachments)
    return _fresh_among(
        observation,
        candidates,
        baseline_media_names,
        exclude_media_names,
        baseline_attachment_count,
    )


def classify_observation(
    observation: PageObservation,
    prompt: str | None = None,
    *,
    baseline_media_names: list[str] | set[str] | None = None,
    exclude_media_names: list[str] | set[str] | None = None,
    baseline_attachment_count: int | None = None,
    user_bubble_count: int | None = None,
    followup: str | None = None,
) -> Classification:
    """满额/地区/政策只能来自本单范围里的新回复，且本单范围里不能已有新片。

    本单范围里已有新片时：繁忙只是临时故障，照常取片；政策/满额/地区和新片同时出现说不清，
    退成 unknown，不换号不重发，回原对话再看一次。
    回答过通道追问时范围分两段：答复之后那段照常分类；主提示词到答复那段在答复时
    只判出了追问（比追问优先的拒绝、繁忙当时都没有），之后才冒出来的拒绝、繁忙才算数，
    追问和"没生成出来"是答复前就有的，不再算；答复之后已出新片，答复前那段的拒绝、繁忙都被盖过。
    """
    page_state = {
        "url": observation.url,
        "path": observation.path,
        "notice": observation.notice,
        "challenge": observation.challenge_visible,
        "signed_out": observation.signed_out,
        "login_form": observation.signed_out,
    }
    page_result = classify("", page_state)
    if page_result.reason == "challenge":
        return page_result
    if prompt is not None and str(prompt).strip():
        found, parts = _prompt_span(observation, prompt, user_bubble_count, followup)
        if not found:
            return Classification(None)
    else:
        parts = [(observation.agent_text or "", list(observation.attachments))]

    def fresh_in(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return _fresh_among(
            observation,
            items,
            baseline_media_names or [],
            exclude_media_names,
            baseline_attachment_count,
        )

    result = classify(parts[-1][0] if parts else "", page_state)
    if len(parts) > 1 and not fresh_in(parts[-1][1]):
        for text, _atts in parts[:-1]:
            early = classify(text, page_state)
            if early.reason in _EARLY_SEGMENT_REASONS and _REASON_RANK[
                early.reason
            ] > _REASON_RANK.get(result.reason or "", 0):
                result = early
    if result.reason in _EARLY_SEGMENT_REASONS and fresh_in(
        [item for _text, atts in parts for item in atts]
    ):
        if result.reason == "upstream_busy":
            return Classification(None)
        return Classification("unknown", False, None)
    return result


_REASON_RANK = {
    "content_policy": 6,
    "rate_limited_7d": 5,
    "region_blocked": 4,
    "upstream_busy": 3,
    "channel_question": 2,
    "unknown": 1,
}
# 答复前那段只认这些；同时也是"本单范围已有新片就不按拒绝处理"的集合
_EARLY_SEGMENT_REASONS = frozenset(
    {"content_policy", "rate_limited_7d", "region_blocked", "upstream_busy"}
)


class MusePage:
    """一个账号 context 上的 Muse 页面操作。发送只点一次，取片只认 media_name。"""

    def __init__(self, page: Any, config: WorkerConfig, logger: Any = None) -> None:
        self.page = page
        self.config = config
        self.logger = logger
        self._thread_ref = ""
        self._ready_at = 0.0
        self._prompt_for_observe = ""
        self._download_timeout_override: float | None = None

    def _absolute(self, url: str) -> str:
        if url.startswith(("http://", "https://")):
            return url
        return f"{self.config.muse_site.rstrip('/')}/{url.lstrip('/')}"

    async def goto(self, url: str, timeout: float = 120.0) -> None:
        await self.page.goto(
            self._absolute(url),
            wait_until="domcontentloaded",
            timeout=int(timeout * 1000),
        )

    async def wait_ready(self, timeout: float = 120.0) -> None:
        deadline = time.monotonic() + timeout
        cfg = {"textareaSelector": self.config.textarea_selector}
        diagnostics: dict[str, Any] = {}
        while time.monotonic() < deadline:
            try:
                diagnostics = await self.page.evaluate(READY_DIAG_JS, cfg)
                ready = bool(diagnostics.get("ready"))
            except Exception as exc:
                diagnostics = {"evaluate_error": type(exc).__name__}
                ready = False
            if ready:
                self._ready_at = time.monotonic()
                return
            await asyncio.sleep(0.25)
        error = "页面未就绪：找不到输入框 " + json.dumps(
            {key: diagnostics.get(key) for key in (
                "readyState", "url", "path", "title", "candidates",
                "visible", "hydration", "connecting", "bodyLength",
                "evaluate_error",
            ) if key in diagnostics},
            ensure_ascii=False,
        )
        url = str(diagnostics.get("url") or "")
        if (
            "auth.meta.com" in url
            or (
                urlsplit(url).path in ("", "/")
                and int(diagnostics.get("candidates") or 0) == 0
                and int(diagnostics.get("bodyLength") or 0) > 0
            )
        ):
            raise MuseAuthRedirect(error)
        raise MusePageError(error)

    async def observe(self) -> PageObservation:
        cfg = {
            "prompt": self._prompt_for_observe,
            "userBubbleSelector": self.config.user_bubble_selector,
            "agentBubbleSelector": self.config.agent_bubble_selector,
            "attachmentSelector": self.config.attachment_selector,
            "textareaSelector": self.config.textarea_selector,
            "sendButtonSelector": self.config.send_button_selector,
            "stopSelector": self.config.stop_selector,
            "videoWrapperSelector": self.config.video_wrapper_selector,
        }
        raw = await self.page.evaluate(OBSERVE_JS, cfg)
        raw["user_bubbles"] = [
            normalize_user_bubble_text(item) for item in raw.get("user_bubbles") or []
        ]
        raw.setdefault("user_bubble_orders", [])
        raw.setdefault("user_bubble_matches_prompt", [])
        raw.setdefault("agent_bubbles", [])
        raw.setdefault("textarea_matches_prompt", False)
        return PageObservation(**raw)

    async def open_thread(
        self,
        thread_ref: str,
        *,
        wait_stable: bool = False,
    ) -> PageObservation:
        target = thread_ref or f"{self.config.muse_site}/thread/new"
        await self.goto(target)
        await self.wait_ready()
        self._thread_ref = normalize_thread_ref(thread_ref)
        if wait_stable:
            return await self.wait_attachments_stable(fast_if_ready=True)
        return await self.observe()

    @staticmethod
    def _attachments_ready(observation: PageObservation) -> bool:
        """附件已渲染且不在生成中：有附件、没有停止按钮、视频附件都已带 media_name。"""
        if observation.stop_visible or not observation.attachments:
            return False
        return all(
            item.get("media_name")
            for item in observation.attachments
            if item.get("video")
        )

    async def wait_attachments_stable(
        self, *, fast_if_ready: bool = False
    ) -> PageObservation:
        # fast_if_ready（续跑回看）：附件已渲染完就不空等 grace，只留 settle 确认不再变。
        grace = max(0.0, float(self.config.attachment_ready_grace_seconds))
        settle = max(0.0, float(self.config.attachment_settle_seconds))
        started = time.monotonic()
        changed_at = started
        signature: tuple[str, ...] | None = None
        last = await self.observe()
        while True:
            now = time.monotonic()
            current = await self.observe()
            last = current
            current_sig = tuple(
                str(item.get("media_name") or f"#{item.get('idx')}")
                for item in current.attachments
            )
            if current_sig != signature:
                signature = current_sig
                changed_at = now
            wait_grace = (
                0.0 if fast_if_ready and self._attachments_ready(current) else grace
            )
            if now - started >= wait_grace and now - changed_at >= settle:
                return current
            if now - started > grace + settle + 30.0:
                return current
            await asyncio.sleep(0.2)

    async def set_prompt(self, text: str) -> None:
        await self.page.locator(self.config.textarea_selector).first.fill(text)

    async def get_prompt(self) -> str:
        return str(
            await self.page.locator(self.config.textarea_selector).first.input_value()
        )

    async def upload_input(self, path: Path) -> None:
        locator = self.page.locator(self.config.file_input_selector).first
        await locator.set_input_files(str(path))
        await asyncio.sleep(max(0.0, float(self.config.input_upload_settle_seconds)))

    async def _composer_pending_attachment_count(self) -> int | None:
        """读取输入框区域已挂载的待发附件数；识别不到输入框容器时返回 None。"""
        try:
            value = await self.page.evaluate(
                r"""(sel) => {
                  const ta = document.querySelector(sel);
                  if (!ta) return null;
                  const root = ta.closest('[data-hatch-composer-chrome]')
                    || ta.closest('[data-hatch-composer-input-row]')
                    || ta.closest('form')
                    || ta.closest('[data-testid*="composer"]');
                  if (!root) return null;
                  const btns = [...root.querySelectorAll('button,[role=button]')].filter(b => {
                    const tid = b.getAttribute('data-testid') || '';
                    const label = [b.getAttribute('aria-label') || '', b.getAttribute('title') || '', tid].join(' ');
                    const isRemove = /移除|移走|删除|刪除|清除|remove|delete|close|dismiss|clear/i.test(label);
                    const isAttachment = /附件|文件|圖片|图片|视频|影片|音频|音訊|attachment|file|image|video|audio|media/i.test(label);
                    return (isRemove && isAttachment) || (/attachment/i.test(tid) && isRemove);
                  });
                  const previews = [...root.querySelectorAll('[data-testid]')].filter(el => {
                    const tid = el.getAttribute('data-testid') || '';
                    if (!/attachment/i.test(tid)) return false;
                    return ![...el.querySelectorAll('[data-testid]')].some(child =>
                      /attachment/i.test(child.getAttribute('data-testid') || '')
                    );
                  });
                  const media = [...root.querySelectorAll('img[src^="blob:"],video[src^="blob:"]')];
                  return Math.max(btns.length, previews.length, media.length);
                }""",
                self.config.textarea_selector,
            )
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return max(0, int(value))
        except Exception:
            return None
        return None

    async def upload_inputs(self, paths: list[Path]) -> None:
        """按顺序逐个上传附件，确保 Muse 看到的 Image 1 / Image 2 / Video 1 顺序确定且完整。"""
        items = [Path(p) for p in paths if p is not None]
        if not items:
            return
        settle = max(0.0, float(self.config.input_upload_settle_seconds))
        locator = self.page.locator(self.config.file_input_selector).first
        for idx, path in enumerate(items):
            await locator.set_input_files(str(path))
            if idx == len(items) - 1:
                await asyncio.sleep(settle)
            else:
                await asyncio.sleep(min(settle, 1.5))

    async def click_send(self) -> str:
        cfg = {"sendButtonSelector": self.config.send_button_selector}
        return str(await self.page.evaluate(SEND_JS, cfg))

    async def click_stop(self) -> str:
        cfg = {"stopSelector": self.config.stop_selector}
        return str(await self.page.evaluate(STOP_JS, cfg))

    async def prepare_submission(
        self,
        prompt: str,
        *,
        thread_ref: str = "",
        input_path: Path | None = None,
        input_paths: list[Path] | None = None,
        existing_thread: bool = False,
    ) -> PreparedSubmission:
        self._prompt_for_observe = prompt
        target = thread_ref if thread_ref else f"{self.config.muse_site}/thread/new"
        await self.goto(target)
        await self.wait_ready()
        self._thread_ref = normalize_thread_ref(thread_ref)
        if existing_thread:
            await self.wait_attachments_stable()
        if input_paths is not None:
            await self.upload_inputs(input_paths)
        elif input_path is not None:
            await self.upload_input(input_path)
        if (input_paths and len(input_paths) > 1) or any(
            Path(p).suffix.lower() in (".mp4", ".mov", ".webm", ".3gp")
            for p in ([*(input_paths or []), *([input_path] if input_path is not None else [])])
        ):
            # 上传多附件或参考视频后等待附件稳定再校验数量与拍基线，避免慢上传误判及参考视频被当新片。
            await self.wait_attachments_stable(fast_if_ready=True)
        if input_paths:
            expected = sum(1 for p in input_paths if p is not None)
            if expected > 0:
                count = await self._composer_pending_attachment_count()
                if count is None:
                    if self.logger is not None:
                        self.logger.info("upload_count_unknown", expected=expected)
                elif count < expected:
                    raise MuseNotSent("参考附件上传数量不足")
        await self.set_prompt(prompt)
        await asyncio.sleep(0.05)
        before = await self.observe()
        media_names = [
            str(item["media_name"])
            for item in before.attachments
            if item.get("media_name")
        ]
        return PreparedSubmission(
            prompt=prompt,
            prompt_sha256=sha256_text(prompt),
            thread_ref=thread_ref,
            user_bubble_count=len(before.user_bubbles),
            attachment_count=len(before.attachments),
            baseline_media_names=media_names,
            prepared_at=int(time.time()),
        )

    async def confirm_sent(
        self,
        prepared: PreparedSubmission,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> SubmitResult:
        started = time.monotonic()
        confirm_after = float(self.config.send_confirm_seconds)
        giveup_after = float(self.config.send_giveup_seconds)
        deadline = started + giveup_after
        self._prompt_for_observe = prepared.prompt
        is_new_thread = not str(prepared.thread_ref or "").strip()
        bubble_seen = False
        retried = False
        schedule = [t for t in SEND_OBSERVE_SCHEDULE if t <= giveup_after + 0.25]
        schedule_index = 0
        obs = await self.observe()
        while time.monotonic() < deadline:
            if cancel_check and cancel_check():
                raise MuseCancelled("cancelled")
            obs = await self.observe()
            elapsed = time.monotonic() - started
            while (
                schedule_index < len(schedule)
                and elapsed >= schedule[schedule_index]
            ):
                self._log_send_observe(obs, prepared)
                schedule_index += 1
            if obs.challenge_visible or obs.signed_out or "/login" in obs.url:
                raise MuseChallenge(obs.notice or obs.agent_text)
            target_index = prepared.user_bubble_count
            if (
                target_index < len(obs.user_bubbles)
                and user_bubble_matches_prompt(
                    obs.user_bubbles[target_index], prepared.prompt
                )
            ):
                bubble_seen = True
                thread_ref = normalize_thread_ref(obs.url)
                if (
                    "/thread/" in thread_ref
                    and not thread_ref.rstrip("/").endswith("/thread/new")
                ):
                    return SubmitResult(
                        sent=True,
                        thread_ref=thread_ref,
                        user_bubble_count=target_index,
                        attachment_count=prepared.attachment_count,
                        sent_at=prepared.prepared_at,
                        prompt_sha256=prepared.prompt_sha256,
                        baseline_media_names=list(prepared.baseline_media_names),
                        page=self.page,
                    )
            if not retried and not bubble_seen and elapsed >= confirm_after:
                retried = True
                if (
                    self.config.send_reclick
                    and is_new_thread
                    and observation_url_type(obs) == "new"
                ):
                    try:
                        current_text = await self.get_prompt()
                    except Exception:
                        current_text = ""
                    if (
                        prompt_input_matches(current_text, prepared.prompt)
                        and not obs.stop_visible
                        and obs.send_enabled
                    ):
                        await self.click_send()
            now = time.monotonic()
            wake_at = deadline
            if not retried and not bubble_seen:
                wake_at = min(wake_at, started + confirm_after)
            remaining = wake_at - now
            if remaining > 0:
                await asyncio.sleep(min(0.2, max(0.005, remaining)))
        try:
            obs = await self.observe()
        except Exception:
            pass
        elapsed = time.monotonic() - started
        while (
            schedule_index < len(schedule)
            and elapsed + 0.5 >= schedule[schedule_index]
        ):
            self._log_send_observe(obs, prepared)
            schedule_index += 1
        thread_ref = normalize_thread_ref(obs.url)
        if not (
            "/thread/" in thread_ref
            and not thread_ref.rstrip("/").endswith("/thread/new")
        ):
            thread_ref = ""
        if not bubble_seen:
            try:
                current_text = await self.get_prompt()
            except Exception:
                current_text = ""
            if prompt_input_matches(current_text, prepared.prompt):
                if is_new_thread:
                    still_safe = observation_url_type(obs) == "new"
                else:
                    still_safe = (
                        len(obs.user_bubbles) == prepared.user_bubble_count
                    )
                if still_safe:
                    raise MuseNotSent("发送确认超时：60 秒内未出现本次用户气泡")
        raise MuseSendUnconfirmed(
            "已出现用户气泡但未拿到对话地址" if bubble_seen else "发送状态未确认",
            thread_ref=thread_ref,
        )

    def _log_send_observe(
        self,
        observation: PageObservation,
        prepared: PreparedSubmission,
    ) -> None:
        if self.logger is None:
            return
        self.logger.info(
            "send_observe",
            **send_observe_fields(observation, prepared.prompt),
        )

    async def click_prepared(self, prepared: PreparedSubmission) -> str:
        """与 Worker 共用的发送前校验和点击，调用方决定是否等待确认。"""
        try:
            current_text = await self.get_prompt()
        except Exception as exc:
            raise MuseNotSent(f"无法读取输入框: {type(exc).__name__}") from exc
        if not prompt_input_matches(current_text, prepared.prompt):
            raise MuseNotSent("提示词未完整填入输入框")
        clicked = await self.click_send()
        if clicked != "clicked":
            raise MuseNotSent("找不到发送按钮")
        prepared.clicked = True
        return clicked

    async def send_prepared(
        self,
        prepared: PreparedSubmission,
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> SubmitResult:
        if cancel_check and cancel_check():
            raise MuseCancelled("cancelled")
        await self.click_prepared(prepared)
        return await self.confirm_sent(prepared, cancel_check=cancel_check)

    async def resume_thread(self, thread_ref: str) -> PageObservation:
        return await self.open_thread(thread_ref)

    def _classify_observation(self, observation: PageObservation) -> Classification:
        return classify_observation(observation)

    def new_video_attachments(
        self,
        observation: PageObservation,
        baseline_media_names: list[str] | set[str],
        exclude_media_names: list[str] | set[str] | None = None,
        *,
        baseline_attachment_count: int | None = None,
        prompt: str | None = None,
        user_bubble_count: int | None = None,
        followup: str | None = None,
    ) -> list[dict[str, Any]]:
        return _fresh_video_attachments(
            observation,
            baseline_media_names,
            exclude_media_names,
            baseline_attachment_count=baseline_attachment_count,
            prompt=prompt,
            user_bubble_count=user_bubble_count,
            followup=followup,
        )

    async def wait_generation(
        self,
        *,
        baseline_media_names: list[str] | set[str],
        exclude_media_names: list[str] | set[str] | None = None,
        timeout: float | None = None,
        prompt: str | None = None,
        prompt_sha256: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        allow_question: bool = True,
        baseline_attachment_count: int | None = None,
        user_bubble_count: int | None = None,
        followup: str | None = None,
        resumed: bool = False,
    ) -> PageObservation:
        timeout = (
            self.config.generation_timeout_seconds if timeout is None else timeout
        )
        deadline = time.monotonic() + timeout
        ever_stopped = bool(resumed)
        stopped_at: float | None = None
        while time.monotonic() < deadline:
            obs = await self.observe()
            fresh = self.new_video_attachments(
                obs,
                baseline_media_names,
                exclude_media_names,
                baseline_attachment_count=baseline_attachment_count,
                prompt=prompt,
                user_bubble_count=user_bubble_count,
                followup=followup,
            )
            if cancel_check and cancel_check():
                if fresh:
                    return obs
                try:
                    await self.click_stop()
                except Exception:
                    pass
                raise MuseCancelled("cancelled")
            classification = classify_observation(
                obs,
                prompt,
                baseline_media_names=baseline_media_names,
                exclude_media_names=exclude_media_names,
                baseline_attachment_count=baseline_attachment_count,
                user_bubble_count=user_bubble_count,
                followup=followup,
            )
            if classification.reason == "challenge":
                raise MuseChallenge(obs.notice or obs.agent_text)
            if classification.reason == "channel_question":
                # 本单范围里已有新片就不答追问，直接取片：答了可能再生成一条，多花额度。
                if allow_question and not fresh:
                    raise MuseRefused(classification, obs.agent_text or obs.notice)
                classification = Classification(None)
            if classification.reason in {
                "rate_limited_7d",
                "rate_limited_hourly",
                "content_policy",
                "region_blocked",
                "upstream_busy",
                "unknown",
            }:
                raise MuseRefused(classification, obs.agent_text or obs.notice)
            if obs.challenge_visible or obs.signed_out or "/login" in obs.url:
                raise MuseChallenge(obs.notice or obs.agent_text)
            if obs.stop_visible:
                ever_stopped = True
                if fresh:
                    return obs
                stopped_at = None
            elif fresh:
                return obs
            elif ever_stopped:
                now = time.monotonic()
                if stopped_at is None:
                    stopped_at = now
                if now - stopped_at >= 25.0:
                    return obs
            await asyncio.sleep(0.2)
        raise MusePageError("等待成片超时")

    async def answer_channel_question(self, prompt: str) -> SubmitResult:
        before = await self.observe()
        await self.set_prompt(self.config.channel_question_reply)
        prepared = PreparedSubmission(
            prompt=self.config.channel_question_reply,
            prompt_sha256=sha256_text(self.config.channel_question_reply),
            thread_ref=normalize_thread_ref(before.url),
            user_bubble_count=len(before.user_bubbles),
            attachment_count=len(before.attachments),
            baseline_media_names=[
                str(item["media_name"])
                for item in before.attachments
                if item.get("media_name")
            ],
            prepared_at=int(time.time()),
        )
        return await self.send_prepared(prepared)

    async def _wait_attachment(
        self,
        media_name: str,
        *,
        timeout: float | None = None,
    ) -> int:
        timeout = (
            max(
                15.0,
                float(self.config.attachment_ready_grace_seconds)
                + float(self.config.attachment_settle_seconds)
                + 5.0,
            )
            if timeout is None
            else timeout
        )
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            obs = await self.observe()
            for item in obs.attachments:
                if item.get("media_name") == media_name and item.get("video"):
                    return int(item["idx"])
            await asyncio.sleep(0.2)
        raise MuseFetchError(f"页面未找到视频附件 {media_name}")

    async def _reload_thread(self, thread_ref: str, media_name: str) -> None:
        target = thread_ref or self._thread_ref
        if not target:
            raise MuseFetchError("缺少对话地址")
        await self.open_thread(target)
        await self._wait_attachment(media_name)

    async def _download_via_context_menu(
        self, media_name: str, out_path: Path
    ) -> None:
        index = await self._wait_attachment(media_name)
        attachment = self.page.locator(self.config.attachment_selector).nth(index)
        wrapper = attachment.locator(self.config.video_wrapper_selector).first
        await wrapper.scroll_into_view_if_needed(timeout=10_000)
        await wrapper.click(button="right", timeout=10_000)
        menu_item = self.page.locator("[role=menuitem]").filter(
            has_text=re.compile(r"^\s*(?:下载|下載|Download)\s*$", re.I)
        ).first
        await menu_item.wait_for(state="visible", timeout=5_000)
        download = None
        try:
            timeout_s = (
                float(self._download_timeout_override)
                if self._download_timeout_override is not None
                else float(self.config.download_timeout_seconds)
            )
            async with self.page.expect_download(
                timeout=int(max(1.0, timeout_s) * 1000)
            ) as info:
                await menu_item.click()
            download = await info.value
            out_path.parent.mkdir(parents=True, exist_ok=True)
            await download.save_as(str(out_path))
        finally:
            if download is None:
                try:
                    await self.page.keyboard.press("Escape")
                except Exception:
                    pass

    async def _download_via_viewer(
        self, media_name: str, out_path: Path
    ) -> None:
        index = await self._wait_attachment(media_name)
        stale = await self.page.evaluate(
            """() => [...document.querySelectorAll(
              '[role=dialog] video,[aria-modal=true] video'
            )].map(v => v.currentSrc || v.src || '').filter(Boolean)"""
        )
        opened = await self.page.evaluate(
            """([ix, boxSel, wrapperSel]) => {
              const box = document.querySelectorAll(boxSel)[ix];
              if (!box) return 'no-box';
              box.scrollIntoView({block: 'center'});
              const w = box.querySelector(wrapperSel);
              const target = w || box.querySelector('button,[role=button]') || box;
              if (!target) return 'no-button';
              target.click();
              return 'clicked';
            }""",
            [index, self.config.attachment_selector, self.config.video_wrapper_selector],
        )
        if opened != "clicked":
            raise MuseFetchError(f"打不开视频查看器: {opened}")
        deadline = time.monotonic() + float(self.config.viewer_timeout_seconds)
        best: dict[str, Any] | None = None
        stable = 0
        # 目标由“点的是哪个附件”保证，筛选规则见 VIEWER_PICK_JS。
        try:
            while time.monotonic() < deadline:
                await asyncio.sleep(0.25)
                current = await self.page.evaluate(
                    VIEWER_PICK_JS, [list(stale or [])]
                )
                if not current:
                    continue
                if best and best["src"] == current["src"]:
                    stable += 1
                    if stable >= 2:
                        best = current
                        break
                else:
                    best, stable = current, 0
            if not best:
                raise MuseFetchError("查看器超时：没有拿到目标 blob video")
            size = int(
                await self.page.evaluate(
                    """async (src) => {
                      const r = await fetch(src, {credentials: 'include'});
                      if (!r.ok) throw new Error('fetch ' + r.status);
                      window.__bpv = new Uint8Array(await r.arrayBuffer());
                      return window.__bpv.length;
                    }""",
                    best["src"],
                )
            )
            chunks: list[bytes] = []
            offset = 0
            step = 2 * 1024 * 1024
            while offset < size:
                chunk = await self.page.evaluate(
                    """([o, n]) => {
                      const u = window.__bpv.subarray(o, o + n);
                      let s = '';
                      for (let i = 0; i < u.length; i += 8192) {
                        s += String.fromCharCode.apply(null, u.subarray(i, i + 8192));
                      }
                      return btoa(s);
                    }""",
                    [offset, step],
                )
                chunks.append(base64.b64decode(chunk))
                offset += step
            await self.page.evaluate("() => { window.__bpv = null; }")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"".join(chunks))
        finally:
            try:
                await self.page.keyboard.press("Escape")
            except Exception:
                pass

    # 首次不刷新页面只做短探测：长对话偶发不触发 download 事件，避免干等满 45s 才重载。
    FIRST_DOWNLOAD_TIMEOUT_SECONDS: float = 35.0

    # 右键下载最快：原页、重载后各试一次；查看器兜底放最后（12-18 实测查看器常空等）。
    FETCH_ATTEMPTS: tuple[tuple[str, bool], ...] = (
        ("download", False),
        ("download", True),
        ("viewer", False),
    )

    async def fetch_original(
        self,
        observation: PageObservation,
        out_path: Path,
        *,
        media_name: str,
        expected_seconds: int | float,
        accepted_seconds: list[float] | tuple[float, ...] | None = None,
        thread_ref: str = "",
        cancel_check: Callable[[], bool] | None = None,
        on_event: Callable[..., None] | None = None,
    ) -> GeneratedResult:
        if not media_name:
            raise MuseFetchError("目标附件缺少 media_name")
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        errors: list[str] = []
        for kind, reload in self.FETCH_ATTEMPTS:
            if cancel_check and cancel_check():
                raise MuseCancelled("cancelled")
            candidate = out_path.with_name(
                f"{out_path.stem}.{kind}{'2' if reload else '1'}{out_path.suffix}"
            )
            started = time.monotonic()
            try:
                if kind == "download" and not reload:
                    configured_timeout = float(self.config.download_timeout_seconds)
                    # Keep sub-15s explicit probe values usable by fake-server
                    # regression tests; normal worker timeouts get the 35s
                    # floor required for real 17-29s Muse downloads.
                    self._download_timeout_override = (
                        configured_timeout
                        if configured_timeout < 15.0
                        else max(float(self.FIRST_DOWNLOAD_TIMEOUT_SECONDS), configured_timeout)
                    )
                else:
                    self._download_timeout_override = None
                if reload:
                    await self._reload_thread(thread_ref or self._thread_ref, media_name)
                if kind == "download":
                    await self._download_via_context_menu(media_name, candidate)
                else:
                    await self._download_via_viewer(media_name, candidate)
                info = validate_fetched_original(
                    candidate,
                    expected_seconds=expected_seconds,
                    accepted_seconds=accepted_seconds,
                )
                os.replace(candidate, out_path)
                if on_event:
                    on_event(
                        "fetch_attempt",
                        kind=kind,
                        reload=reload,
                        ok=True,
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                    )
                return GeneratedResult(
                    original_path=out_path,
                    media_name=media_name,
                    width=int(info["width"]),
                    height=int(info["height"]),
                    duration=float(info["duration"]),
                    thread_ref=thread_ref or self._thread_ref,
                    info=info,
                )
            except asyncio.CancelledError:
                raise
            except MuseCancelled:
                raise
            except Exception as exc:
                error = f"{kind}{'+reload' if reload else ''}:{type(exc).__name__}:{str(exc)[:160]}"
                errors.append(error)
                if on_event:
                    on_event(
                        "fetch_attempt",
                        kind=kind,
                        reload=reload,
                        ok=False,
                        elapsed_ms=int((time.monotonic() - started) * 1000),
                        error=error,
                    )
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    pass
            finally:
                self._download_timeout_override = None
        raise MuseFetchError("; ".join(errors) or "取回原片失败")

    # 读额度照 12-17 真页面校准（calib2 readUsage）那套走：等壳水合 → 聚焦左栏最下面的按钮回车开菜单
    # → 聚焦"设置"回车 → 等额度条。菜单只认指针/键盘事件，JS .click() 打不开（12-18 生产实测：读额度超时）；
    # 额度条没有 aria-label，名字取同一行第一段文字。
    _QUOTA_RAIL_JS = """() => {
      const h = document.querySelector('[data-hatch-shell-hydration-state]');
      if (h && h.getAttribute('data-hatch-shell-hydration-state') !== 'hydrated') return false;
      const r = e => e.getBoundingClientRect();
      const rail = [...document.querySelectorAll('button, [role=button]')]
        .filter(e => e.offsetParent && r(e).left < 80 && r(e).width > 0);
      rail.sort((a, b) => r(b).top - r(a).top);
      if (!rail[0]) return false;
      rail[0].focus();
      return true;
    }"""
    _QUOTA_ITEM_JS = """() => {
      const items = [...document.querySelectorAll('[role="menuitem"]')];
      const it = items.find(e => /,\\s*$/.test((e.innerText || '').trim()))
        || items.find(e => /设置|設定|settings/i.test(e.innerText || ''));
      if (!it) return false;
      it.focus();
      return true;
    }"""
    _QUOTA_SHOWN_JS = """() => document.querySelectorAll('[role="progressbar"][aria-valuenow]').length > 0"""
    _QUOTA_BARS_JS = """() => [...document.querySelectorAll('[role="progressbar"][aria-valuenow]')].map(bar => {
      const row = bar.parentElement;
      const texts = row ? [...row.querySelectorAll('[data-slot="text"]')]
        .map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean) : [];
      return {name: bar.getAttribute('aria-label') || texts[0] || '', used: Number(bar.getAttribute('aria-valuenow')), texts};
    }).filter(m => m.name && Number.isFinite(m.used))"""

    async def _until(self, script: str, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                if await self.page.evaluate(script):
                    return True
            except Exception:  # noqa: BLE001 - 页面还在跳转时 evaluate 会抛，接着等；等不到由调用方报错
                pass
            await asyncio.sleep(0.25)
        return False

    async def read_quota(self) -> dict[str, Any]:
        await self.goto(f"{self.config.muse_site}/thread/new")
        await self.wait_ready()
        if not await self._until(self._QUOTA_RAIL_JS, 90):
            raise MusePageError("读额度：没等到左栏按钮")
        opened = False
        for attempt in range(4):
            await asyncio.sleep(1.0 if attempt else 0.6)
            await self.page.evaluate(self._QUOTA_RAIL_JS)
            await self.page.keyboard.press("Enter")
            opened = await self._until(self._QUOTA_ITEM_JS, 2.5)
            if opened:
                break
        if not opened:
            raise MusePageError("读额度：菜单没打开")
        await self.page.keyboard.press("Enter")
        if not await self._until(self._QUOTA_SHOWN_JS, 30):
            raise MusePageError("读额度：没等到额度条")
        await asyncio.sleep(1.5)
        bars = await self.page.evaluate(self._QUOTA_BARS_JS)
        if not bars:
            raise MusePageError("读额度：额度条没有名字或读数")
        meters = [
            {
                "name": str(bar.get("name") or ""),
                "used": bar.get("used"),
                "texts": [str(t) for t in bar.get("texts") or []],
                "text": " ".join(str(t) for t in bar.get("texts") or [])[:300],
            }
            for bar in bars
        ]
        return {"meters": meters, "read_at": int(time.time())}
