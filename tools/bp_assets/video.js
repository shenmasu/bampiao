/* 半瓢视频：公开状态映射表、纯函数与 /bp/v1/videos 接口封装；浏览器端附带视频模式界面。 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.BampiaoVideo = factory();
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  const STATUS = Object.freeze({
    open: { label: "正常", tone: "ok" },
    busy: { label: "排队中", tone: "warn" },
    full: { label: "已满", tone: "warn" },
    maintenance: { label: "视频通道修复中", tone: "error" },
    off: { label: "视频暂不支持", tone: "off" },
  });

  const FAILURE_TEXT = Object.freeze({
    content_policy: "内容未通过审核",
    generation_failed: "这次没生成出来",
    fetch_failed: "取回失败",
    video_capacity_timeout: "排队超时",
    video_maintenance_timeout: "通道修复超时",
    worker_lost: "生成中断",
    parent_account_unavailable: "这条已不能继续改",
    cancelled: "已停止",
    not_cancellable: "任务已发出，不能停止",
    upstream_full: "当前可用额度已满，请稍后再试",
    account_unavailable: "当前通道暂时不可用，请稍后重试",
    region_blocked: "当前地区暂不支持该请求，请稍后重试",
    not_sent: "任务尚未发出即中断，请直接重试",
  });

  const FAILURE_ACTION = Object.freeze({
    content_policy: "修改提示词",
    generation_failed: "重新生成",
    fetch_failed: "重新生成",
    video_capacity_timeout: "重新生成",
    video_maintenance_timeout: "重新生成",
    worker_lost: "重新生成",
    parent_account_unavailable: "用首帧重做",
    cancelled: "",
    not_cancellable: "重新生成",
    upstream_full: "重新生成",
    account_unavailable: "重新生成",
    region_blocked: "重新生成",
    not_sent: "重新生成",
  });

  const CARD = Object.freeze({
    queued_position: "排队第 N 位",
    queued_parent: "排队中",
    queued_maintenance: "等待恢复",
    running: "正在生成",
    running_fetch: "正在取回视频",
    done: "完成",
    cancelled: "已停止",
  });

  const RATIOS = Object.freeze(["16:9", "9:16", "1:1"]);
  const SIZES = Object.freeze({ "16:9": "1280x720", "9:16": "720x1280", "1:1": "720x720" });
  const AR = Object.freeze({ "16:9": 16 / 9, "9:16": 9 / 16, "1:1": 1 });
  const ALLOWED_IMAGE_TYPES = Object.freeze(["image/jpeg", "image/png", "image/webp"]);
  const MAX_INPUT_BYTES = 10 * 1024 * 1024;
  const MAX_FRAME_EDGE = 2560;

  function mapStatus(video, channel) {
    const status = String(video && video.status || "");
    if (status === "completed") return { key: "done", text: CARD.done };
    if (status === "in_progress") {
      return {
        key: "running",
        text: String(video.stage || "").indexOf("fetch") >= 0 ? CARD.running_fetch : CARD.running,
      };
    }
    if (status === "failed") {
      const code = String(video.error && video.error.code || "generation_failed");
      return {
        key: code === "cancelled" ? "cancelled" : "failed",
        text: code === "cancelled" && channel && channel.status === "off"
          ? "已停止 · 视频暂不支持"
          : (FAILURE_TEXT[code] || FAILURE_TEXT.generation_failed),
        action: code === "cancelled"
          ? ""
          : (FAILURE_ACTION[code] || FAILURE_ACTION.generation_failed),
      };
    }
    if (channel && channel.status === "maintenance") {
      return { key: "queued", text: CARD.queued_maintenance };
    }
    if (video.waiting_for === "parent" || video.queue_position == null) {
      return { key: "queued", text: CARD.queued_parent };
    }
    return { key: "queued", text: CARD.queued_position };
  }

  function channelLabel(channel) {
    const item = STATUS[String(channel && channel.status || "")];
    return item ? item.label : "";
  }

  function ratioOf(video) {
    const size = String(video && video.size || "");
    for (const ratio of RATIOS) {
      if (SIZES[ratio] === size) return ratio;
    }
    return "16:9";
  }

  function pad2(n) {
    return String(Math.floor(Number(n) || 0)).padStart(2, "0");
  }

  function hhmm(unixSeconds) {
    if (unixSeconds == null || !isFinite(Number(unixSeconds))) return "";
    const d = new Date(Number(unixSeconds) * 1000);
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes());
  }

  function clockText(startedAt, now) {
    const start = Number(startedAt) || 0;
    if (start <= 0) return "00:00";
    const current = now == null ? Date.now() / 1000 : Number(now);
    const secs = Math.max(0, Math.floor(current - start));
    return pad2(Math.floor(secs / 60)) + ":" + pad2(secs % 60);
  }

  function durationText(startedAt, completedAt) {
    const start = Number(startedAt) || 0;
    const completed = Number(completedAt) || 0;
    if (start <= 0 || completed <= start) return "";
    const secs = Math.max(0, Math.floor(completed - start));
    return "用时 " + Math.floor(secs / 60) + " 分 " + pad2(secs % 60) + " 秒";
  }

  function etaText(etaSeconds, now) {
    const eta = Math.max(0, Number(etaSeconds) || 0);
    if (eta <= 240) return "约 1–4 分钟";
    if (eta <= 3600) return "约 " + Math.max(1, Math.ceil(eta / 60)) + " 分钟";
    const current = now == null ? Date.now() / 1000 : Number(now);
    return "约 " + hhmm(current + eta) + " 开始";
  }

  function effectiveStatus(video, channel) {
    if (video && video.status === "failed"
        && video.error && video.error.code === "cancelled") return "cancelled";
    if (video && (video.status === "queued" || video.status === "in_progress")
        && channel && channel.status === "off") return "cancelled";
    return String(video && video.status || "");
  }

  /* 成片过了保留期：卡片、大图、左右翻页都按这一个判定。 */
  function isExpired(video, channel, now) {
    if (effectiveStatus(video, channel) !== "completed") return false;
    const tier = String(video && video.storage_tier || "").trim().toLowerCase();
    const current = now == null ? Date.now() / 1000 : Number(now);
    if (tier === "cold") {
      const coldExpiresAt = Number(video && video.cold_expires_at) || 0;
      return coldExpiresAt > 0 && coldExpiresAt <= current;
    }
    if (tier === "hot") return false;
    if (tier === "expired") return true;
    const expiresAt = Number(video && video.expires_at) || 0;
    return expiresAt > 0 && expiresAt <= current;
  }

  /* 作品区排序：进行中的在前，其余按创建时间新的在前（与图片的 sortedTasks 同一规则）。 */
  function compareCardKeys(a, b) {
    const aa = a && a.active ? 1 : 0;
    const bb = b && b.active ? 1 : 0;
    if (aa !== bb) return bb - aa;
    return (Number(b && b.created) || 0) - (Number(a && a.created) || 0);
  }

  function videoAllowed(me, embed) {
    return !embed && !!(me && me.authenticated !== false && me.video_enabled);
  }

  function describeCard(video, channel, now) {
    const st = effectiveStatus(video, channel);
    const ch = channel || {};
    if (st === "cancelled") {
      return {
        key: "cancelled",
        title: "已停止",
        sub: ch.status === "off" ? "视频暂不支持" : "",
        action: "",
      };
    }
    if (st === "failed") {
      const code = String(video.error && video.error.code || "generation_failed");
      return {
        key: "failed",
        title: "生成失败",
        sub: FAILURE_TEXT[code] || FAILURE_TEXT.generation_failed,
        action: FAILURE_ACTION[code] == null ? FAILURE_ACTION.generation_failed : FAILURE_ACTION[code],
      };
    }
    if (st === "completed") return { key: "done", title: "完成", sub: "", action: "" };
    if (st === "in_progress") {
      const fetching = /fetch|collect|retriev|refetch|upload/i.test(String(video.stage || ""));
      return {
        key: "running",
        title: fetching ? CARD.running_fetch : CARD.running,
        sub: "",
        timer: true,
        startedAt: Number(video.started_at) || 0,
      };
    }
    if (ch.status === "maintenance") {
      return {
        key: "queued",
        title: CARD.queued_maintenance,
        sub: ch.eta ? "预计 " + hhmm(ch.eta) : "",
        action: "",
      };
    }
    if (video.waiting_for === "parent" || video.queue_position == null) {
      let sub = "";
      if (video.waiting_for === "parent" && video.eta_seconds != null) {
        const current = now == null ? Date.now() / 1000 : Number(now);
        sub = "约 " + hhmm(current + Math.max(0, Number(video.eta_seconds) || 0)) + " 开始";
      } else if (ch.status === "full" && ch.eta) {
        sub = "约 " + hhmm(ch.eta) + " 开始";
      } else if (video.eta_seconds != null) {
        const current = now == null ? Date.now() / 1000 : Number(now);
        sub = "约 " + hhmm(current + Math.max(0, Number(video.eta_seconds) || 0)) + " 开始";
      }
      return {
        key: "queued",
        title: CARD.queued_parent,
        sub: sub,
        action: "",
      };
    }
    return {
      key: "queued",
      title: "排队第 " + Number(video.queue_position || 1) + " 位",
      sub: video.eta_seconds != null ? etaText(video.eta_seconds, now) : "",
      action: "",
    };
  }

  function quotaView(quota, seconds) {
    const hasQuota = !!quota && typeof quota === "object"
      && Object.prototype.hasOwnProperty.call(quota, "limit");
    if (!hasQuota) {
      return {
        loaded: false,
        total: 0,
        used: 0,
        inFlight: 0,
        limit: 0,
        unlimited: false,
        remaining: null,
        percent: 0,
        limitText: "—",
        text: "— / —",
        gate: { ok: true, label: "", reason: "" },
      };
    }
    const q = quota;
    const limit = Math.max(0, Number(q.limit) || 0);
    const used = Math.max(0, Number(q.used) || 0);
    const inFlight = Math.max(0, Number(q.in_flight) || 0);
    const total = used + inFlight;
    const unlimited = limit === 0;
    const remaining = unlimited ? null : Math.max(0, Number(q.remaining == null ? limit - total : q.remaining));
    const want = Math.max(0, Number(seconds) || 5);
    let gate = { ok: true, label: "", reason: "" };
    if (!unlimited && remaining < want) {
      gate = remaining <= 0
        ? { ok: false, label: "今日已用完", reason: "quota_empty" }
        : { ok: false, label: "今日还剩 " + remaining + " 秒", reason: "quota_short" };
    }
    return {
      loaded: true,
      total: total,
      used: used,
      inFlight: inFlight,
      limit: limit,
      unlimited: unlimited,
      remaining: remaining,
      percent: unlimited ? 1 : Math.max(0, Math.min(1, limit > 0 ? total / limit : 0)),
      limitText: unlimited ? "不限" : String(limit) + " 秒",
      text: String(total) + " / " + (unlimited ? "不限" : String(limit) + " 秒"),
      gate: gate,
    };
  }

  function gateState(opts) {
    const quota = opts && opts.quota || {};
    const seconds = opts && opts.seconds != null ? Number(opts.seconds) : 5;
    const channel = opts && opts.channel || {};
    const qv = quotaView(quota, seconds);
    const status = String(channel.status || "open");
    const result = {
      ok: true,
      label: "",
      reason: "",
      waitText: "",
      blocked: false,
      blockKind: "",
      blockTitle: "",
      blockSub: "",
      off: status === "off",
      full: status === "full",
      maintenance: status === "maintenance",
      busy: status === "busy",
      quota: qv,
    };
    if (status === "maintenance") {
      result.blocked = true;
      result.blockKind = "maintenance";
      result.blockTitle = "视频通道修复中";
      result.blockSub = channel.eta ? "预计 " + hhmm(channel.eta) + " 恢复" : "";
    } else if (status === "off") {
      result.blocked = true;
      result.blockKind = "off";
      result.blockTitle = "视频暂不支持";
    }
    if (!qv.gate.ok) {
      result.ok = false;
      result.label = qv.gate.label;
      result.reason = qv.gate.reason;
      return result;
    }
    if (status === "full") {
      result.ok = false;
      result.label = channel.eta ? hhmm(channel.eta) + " 后可用" : "通道已满";
      result.reason = "channel_full";
      return result;
    }
    if (status === "maintenance") {
      result.ok = false;
      result.label = "修复中";
      result.reason = "channel_maintenance";
      return result;
    }
    if (status === "off") {
      result.ok = false;
      result.label = "暂不支持";
      result.reason = "channel_off";
      return result;
    }
    if (status === "busy") {
      const wait = Math.max(0, Number(channel.wait_seconds) || 0);
      result.waitText = "排队约 " + Math.max(1, Math.ceil(wait / 60)) + " 分钟";
    }
    return result;
  }

  const ERROR_TEXT = Object.freeze({
    video_not_enabled: "视频功能未开通",
    video_daily_limit: "今日视频额度已用完",
    video_capacity_full: "视频通道已满，请稍后再试",
    video_channel_maintenance: "视频通道修复中，请稍后再试",
    video_channel_off: "视频暂不支持",
    idempotency_conflict: "提交内容有变化，请重新点击生成",
    body_too_large: "首帧不能超过 10 MB",
    image_expired: "参考图已过期，请重新选择",
    video_expired: "视频已过期",
    cold_origin_offline: "归档存储暂时离线，稍后再试下载原图",
    video_not_ready: "视频尚未生成完成",
    video_download_busy: "有人正在下载原片，请稍后再试",
    parent_account_unavailable: "这条已不能继续改",
    not_found: "视频不存在或已删除",
    invalid_key: "登录已失效，请重新登录",
    not_cancellable: "任务已发出，不能停止",
  });

  function errorText(code, message) {
    const key = String(code || "");
    if (key === "video_daily_limit") return message || ERROR_TEXT.video_daily_limit;
    if (key === "cold_origin_offline") return message || ERROR_TEXT.cold_origin_offline;
    if (key === "bad_request") return message || "请求参数无效";
    return ERROR_TEXT[key] || message || "请求失败，请稍后重试";
  }

  function cropRect(naturalWidth, naturalHeight, ratio, u, v) {
    const iw = Number(naturalWidth) || 0;
    const ih = Number(naturalHeight) || 0;
    const tr = AR[ratio] || AR["16:9"];
    if (iw <= 0 || ih <= 0) return { x: 0, y: 0, w: 1, h: 1 };
    let w, h;
    if (iw / ih > tr) {
      h = 1;
      w = (ih * tr) / iw;
    } else {
      w = 1;
      h = iw / tr / ih;
    }
    const uu = Math.min(1, Math.max(0, Number(u) || 0));
    const vv = Math.min(1, Math.max(0, Number(v) || 0));
    const x = Math.max(0, Math.min(1 - w, (1 - w) * uu));
    const y = Math.max(0, Math.min(1 - h, (1 - h) * vv));
    return { x: x, y: y, w: w, h: h };
  }

  function round6(value) {
    return Math.round(Number(value) * 1e6) / 1e6;
  }

  function formatCrop(rect) {
    if (!rect) return "";
    return [rect.x, rect.y, rect.w, rect.h].map(round6).join(",");
  }

  function layoutCropGeometry(opts) {
    const cw = Number(opts.boxWidth) || 0;
    const chh = Number(opts.boxHeight) || 0;
    const iw0 = Number(opts.naturalWidth) || 0;
    const ih0 = Number(opts.naturalHeight) || 0;
    if (!cw || !chh || !iw0 || !ih0) return null;
    const ir = iw0 / ih0;
    let iw, ih;
    if (cw / chh > ir) {
      ih = chh;
      iw = ih * ir;
    } else {
      iw = cw;
      ih = iw / ir;
    }
    const ix = (cw - iw) / 2;
    const iy = (chh - ih) / 2;
    const tr = AR[opts.ratio] || AR["16:9"];
    let fw, fh;
    if (iw / ih > tr) {
      fh = ih;
      fw = fh * tr;
    } else {
      fw = iw;
      fh = fw / tr;
    }
    const u = Math.min(1, Math.max(0, Number(opts.u) || 0));
    const v = Math.min(1, Math.max(0, Number(opts.v) || 0));
    return {
      ix: ix,
      iy: iy,
      iw: iw,
      ih: ih,
      fx: ix + (iw - fw) * u,
      fy: iy + (ih - fh) * v,
      fw: fw,
      fh: fh,
      freeX: iw - fw,
      freeY: ih - fh,
    };
  }

  function versionChain(videos, id) {
    const list = Array.isArray(videos) ? videos.filter(Boolean) : [];
    const byId = new Map(list.map(function (v) { return [v.id, v]; }));
    const target = byId.get(id);
    if (!target) return [];
    let root = target;
    const seen = new Set([root.id]);
    while (root && root.remixed_from_video_id && byId.has(root.remixed_from_video_id) && !seen.has(root.remixed_from_video_id)) {
      root = byId.get(root.remixed_from_video_id);
      seen.add(root.id);
    }
    const members = list.filter(function (v) {
      let cur = v;
      const guard = new Set();
      while (cur && cur.remixed_from_video_id && byId.has(cur.remixed_from_video_id) && !guard.has(cur.id)) {
        guard.add(cur.id);
        cur = byId.get(cur.remixed_from_video_id);
      }
      return cur && cur.id === root.id;
    });
    return sortChain(members, byId, root.id);
  }

  function sortChain(members, byId, rootId) {
    const depth = new Map();
    function depthOf(v, guard) {
      if (depth.has(v.id)) return depth.get(v.id);
      const parent = v.remixed_from_video_id && byId.get(v.remixed_from_video_id);
      if (!parent || (guard && guard.has(parent.id)) || v.id === rootId) {
        depth.set(v.id, 0);
        return 0;
      }
      const next = new Set(guard || []);
      next.add(v.id);
      const d = depthOf(parent, next) + 1;
      depth.set(v.id, d);
      return d;
    }
    const seen = new Set();
    const unique = members.filter(function (v) {
      if (seen.has(v.id)) return false;
      seen.add(v.id);
      return true;
    });
    return unique.map(function (v) {
      const d = depthOf(v, new Set());
      return { id: v.id, video: v, version: d + 1 };
    }).sort(function (a, b) {
      if (a.version !== b.version) return a.version - b.version;
      return (Number(a.video.created_at) || 0) - (Number(b.video.created_at) || 0);
    });
  }

  function deriveVersion(videos, id) {
    const chain = versionChain(videos, id);
    const hit = chain.find(function (item) { return item.id === id; });
    return { chain: chain, version: hit ? hit.version : 1 };
  }

  async function requestJson(url, options) {
    const opts = Object.assign({ credentials: "same-origin" }, options || {});
    const headers = Object.assign({}, opts.headers || {});
    if (opts.body && !(typeof FormData !== "undefined" && opts.body instanceof FormData) && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    opts.headers = headers;
    const response = await fetch(url, opts);
    const data = await response.json().catch(function () { return {}; });
    if (!response.ok) {
      const errorObj = data && typeof data.error === "object" && data.error ? data.error : {};
      const errorStr = data && typeof data.error === "string" ? data.error : "";
      const err = new Error(errorObj.message || errorStr || "请求失败");
      err.code = errorObj.code || (data && (data.error_code || data.code)) || "request_failed";
      err.status = response.status;
      err.retryAfter = response.headers.get("Retry-After");
      throw err;
    }
    return data;
  }

  function absoluteUrl(url, origin) {
    const raw = String(url || "").trim();
    if (!raw) return "";
    const base = String(origin || (typeof location !== "undefined" ? location.origin : "") || "").trim();
    if (!base) return "";
    try {
      return new URL(raw, base).href;
    } catch (error) {
      return "";
    }
  }

  function signedDownloadUrl(video, origin) {
    const url = absoluteUrl(video && video.urls && video.urls.video, origin);
    if (!url) return "";
    try {
      const parsed = new URL(url);
      if (parsed.pathname.indexOf("/v1/videos/") !== 0) return "";
      if (parsed.searchParams.get("variant") !== "video") return "";
      if (!parsed.searchParams.get("expires") || !parsed.searchParams.get("sig")) return "";
      return parsed.href;
    } catch (error) {
      return "";
    }
  }

  const api = {
    status: function () { return requestJson("/bp/v1/videos/status"); },
    list: function (query) { return requestJson("/bp/v1/videos" + (query ? "?" + query : "")); },
    get: function (id) { return requestJson("/bp/v1/videos/" + encodeURIComponent(id)); },
    create: function (payload, idempotencyKey) {
      return requestJson("/bp/v1/videos", {
        method: "POST",
        headers: Object.assign(
          { "Content-Type": "application/json" },
          idempotencyKey ? { "Idempotency-Key": idempotencyKey } : {}
        ),
        body: JSON.stringify(payload || {}),
      });
    },
    createForm: function (formData, idempotencyKey) {
      return requestJson("/bp/v1/videos", {
        method: "POST",
        headers: idempotencyKey ? { "Idempotency-Key": idempotencyKey } : {},
        body: formData,
      });
    },
    remix: function (id, prompt, seconds, submissionId) {
      const payload = { prompt: prompt };
      if (seconds) payload.seconds = seconds;
      if (submissionId) payload.submission_id = submissionId;
      return requestJson("/bp/v1/videos/" + encodeURIComponent(id) + "/remix", {
        method: "POST",
        headers: Object.assign(
          { "Content-Type": "application/json" },
          submissionId ? { "Idempotency-Key": submissionId } : {}
        ),
        body: JSON.stringify(payload),
      });
    },
    cancel: function (id) {
      return requestJson("/bp/v1/videos/" + encodeURIComponent(id) + "/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
    },
    remove: function (id) {
      return requestJson("/bp/v1/videos/" + encodeURIComponent(id), { method: "DELETE" });
    },
  };

  const pure = {
    STATUS: STATUS,
    FAILURE_TEXT: FAILURE_TEXT,
    FAILURE_ACTION: FAILURE_ACTION,
    CARD: CARD,
    RATIOS: RATIOS,
    SIZES: SIZES,
    AR: AR,
    mapStatus: mapStatus,
    channelLabel: channelLabel,
    ratioOf: ratioOf,
    hhmm: hhmm,
    clockText: clockText,
    durationText: durationText,
    etaText: etaText,
    effectiveStatus: effectiveStatus,
    isExpired: isExpired,
    compareCardKeys: compareCardKeys,
    describeCard: describeCard,
    videoAllowed: videoAllowed,
    quotaView: quotaView,
    gateState: gateState,
    errorText: errorText,
    cropRect: cropRect,
    formatCrop: formatCrop,
    layoutCropGeometry: layoutCropGeometry,
    versionChain: versionChain,
    deriveVersion: deriveVersion,
    absoluteUrl: absoluteUrl,
    signedDownloadUrl: signedDownloadUrl,
    api: api,
  };

  if (typeof window === "undefined" || typeof document === "undefined") return pure;

  /* ======================= 浏览器界面 ======================= */
  const SVG = {
    play: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5v15l12.5-7.5z" fill="currentColor"/></svg>',
    clock: '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
    wrench: '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/></svg>',
    off: '<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M5.6 5.6l12.8 12.8"/></svg>',
    more: '<svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor"><circle cx="3" cy="8" r="1.4"/><circle cx="8" cy="8" r="1.4"/><circle cx="13" cy="8" r="1.4"/></svg>',
    refresh: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 7v5h-5"/><path d="M4 17v-5h5"/><path d="M6.1 8a7 7 0 0 1 11.7-1L20 9M4 15l2.2 2a7 7 0 0 0 11.7-1"/></svg>',
    copy: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="8" y="8" width="11" height="11" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg>',
    stop: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="2"/></svg>',
    copyInline: '<svg class="icon icon-sm" viewBox="0 0 24 24" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>',
  };

  const UI = {
    mounted: false,
    hooks: null,
    enabled: false,
    embed: false,
    mode: "image",
    channel: null,
    quota: null,
    videos: new Map(),
    source: "web",
    onlyVid: false,
    ratio: "16:9",
    secs: 5,
    ff: { kind: "", blob: null, name: "", imageRef: "", previewUrl: "", naturalWidth: 0, naturalHeight: 0, u: 0.5, v: 0.5 },
    submitting: false,
    pending: new Map(),
    pollTimer: null,
    statusTimer: null,
    clockTimer: null,
    fullLoaded: false,
    lastFullAt: 0,
    epoch: 0,
    cropGeo: null,
    lb: { id: "", reloaded: false, tclick: 0, token: 0, html: "", htmlId: "", composing: false, deferred: false },
    promptOriginalPlaceholder: "",
    originalSubmitHtml: "",
  };

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.from((root || document).querySelectorAll(sel)); }
  function esc(value) { return UI.hooks ? UI.hooks.escapeHtml(value) : String(value == null ? "" : value); }
  function toast(msg) { if (UI.hooks) UI.hooks.showToast(msg); }
  function isWechat() { return /MicroMessenger/i.test(navigator.userAgent || ""); }
  function isEmbed() { return UI.embed || /[?&]embed=1(?:&|$)/.test(location.search || ""); }
  function debugVideo() { return /[?&]debug=video(?:&|$)/.test(location.search || ""); }

  function randomId() {
    if (typeof crypto !== "undefined" && crypto.randomUUID) return crypto.randomUUID();
    const bytes = new Uint8Array(24);
    if (typeof crypto !== "undefined" && crypto.getRandomValues) crypto.getRandomValues(bytes);
    else for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    return Array.from(bytes).map(function (b) { return b.toString(16).padStart(2, "0"); }).join("");
  }

  function upsertVideo(video) {
    if (!video || !video.id) return;
    UI.videos.set(video.id, video);
  }

  /* ---------- 注入 DOM（仅当 me.video_enabled 为真时） ---------- */
  function ensureDom() {
    if ($("#vm-mode")) return;
    const firstGroup = $(".prompt-top .prompt-tool-group");
    if (!firstGroup) return;
    UI.promptOriginalPlaceholder = $("#prompt-input") ? ($("#prompt-input").getAttribute("placeholder") || "") : "";
    UI.originalSubmitHtml = $("#submit-btn") ? $("#submit-btn").innerHTML : "";
    const mode = document.createElement("div");
    mode.className = "vm-mode";
    mode.id = "vm-mode";
    mode.setAttribute("role", "tablist");
    mode.setAttribute("aria-label", "生成类型");
    mode.innerHTML = '<button type="button" role="tab" data-mode="image">图片</button><button type="button" role="tab" data-mode="video">视频</button>';
    firstGroup.insertBefore(mode, firstGroup.firstChild);

    const promptPane = $(".prompt-pane");
    const block = document.createElement("div");
    block.className = "vm-block";
    block.id = "vm-block";
    block.hidden = true;
    block.innerHTML = '<span class="vm-block-icon" id="vm-block-icon"></span><strong id="vm-block-title"></strong><span id="vm-block-sub"></span>';
    if (promptPane) promptPane.appendChild(block);

    const refDock = $("#ref-dock");
    if (refDock) {
      const pane = document.createElement("div");
      pane.className = "vm-pane";
      pane.id = "ref-video-pane";
      pane.hidden = true;
      pane.innerHTML =
        '<div class="ref-pane-head"><span>首帧</span><div class="ref-pane-head-actions"><button class="ref-mini-link" id="ff-clear" type="button" hidden>移除</button></div></div>' +
        '<div class="vm-ff-empty" id="ff-empty">' +
          '<button class="vm-ff-btn" id="ff-upload" type="button"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg><span>上传图片</span></button>' +
          '<button class="vm-ff-btn" id="ff-pick" type="button"><svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg><span>从作品选</span></button>' +
        '</div>' +
        '<div class="vm-crop" id="ff-crop" hidden><img id="ff-img" alt="首帧"><div class="vm-crop-box" id="ff-box" role="slider" aria-label="首帧裁切位置" tabindex="0"></div></div>' +
        '<div class="vm-ff-fallback" id="ff-fallback" hidden>首帧暂时无法预览</div>' +
        '<input type="file" id="ff-file" accept="image/*" hidden>';
      refDock.appendChild(pane);
    }

    const controlBar = $(".control-bar");
    if (controlBar) {
      const pills = document.createElement("div");
      pills.className = "pill-group";
      pills.id = "vid-pills";
      pills.hidden = true;
      pills.innerHTML =
        '<div class="vm-seg" id="vm-ratio" role="radiogroup" aria-label="比例">' +
          '<button type="button" role="radio" data-ratio="16:9"><i class="vm-shape r169"></i>16:9</button>' +
          '<button type="button" role="radio" data-ratio="9:16"><i class="vm-shape r916"></i>9:16</button>' +
          '<button type="button" role="radio" data-ratio="1:1"><i class="vm-shape r11"></i>1:1</button>' +
        '</div>' +
        '<div class="vm-seg" id="vm-secs" role="radiogroup" aria-label="时长">' +
          '<button type="button" role="radio" data-secs="5">5 秒</button>' +
          '<button type="button" role="radio" data-secs="10">10 秒</button>' +
        '</div>';
      const submit = $("#submit-btn");
      const wait = document.createElement("span");
      wait.className = "vm-wait";
      wait.id = "vm-wait";
      wait.hidden = true;
      controlBar.insertBefore(pills, submit || null);
      controlBar.insertBefore(wait, submit || null);
    }

    const filterLeft = $(".filter-left");
    if (filterLeft) {
      const btn = document.createElement("button");
      btn.className = "gif-filter-check";
      btn.id = "vid-filter-btn";
      btn.type = "button";
      btn.setAttribute("aria-pressed", "false");
      btn.textContent = "▶ 仅看视频";
      filterLeft.appendChild(btn);
    }

    const stage = $("#lb-stage");
    if (stage) {
      const wrap = document.createElement("div");
      wrap.className = "vm-lb-video";
      wrap.id = "lb-video-wrap";
      wrap.hidden = true;
      wrap.innerHTML = '<video id="lb-video" controls controlslist="nodownload" playsinline webkit-playsinline x5-playsinline x5-video-player-type="h5-page" preload="metadata"></video><button class="vm-bigplay" id="lb-bigplay" type="button" aria-label="播放" hidden>' + SVG.play + '</button>';
      const wait = document.createElement("div");
      wait.className = "vm-lb-wait";
      wait.id = "lb-wait";
      wait.hidden = true;
      stage.insertBefore(wrap, $("#lb-next"));
      stage.insertBefore(wait, $("#lb-next"));
    }

    const modal = $(".lb-modal");
    if (modal) {
      const inspector = document.createElement("aside");
      inspector.className = "lb-inspector";
      inspector.id = "lb-video-inspector";
      inspector.hidden = true;
      /* 中文输入法组字期间不重建面板，组字结束（或输入框失焦）再补一次 */
      const releaseComposition = function () {
        UI.lb.composing = false;
        if (!UI.lb.deferred) return;
        UI.lb.deferred = false;
        setTimeout(function () { if (UI.lb.id && !UI.lb.composing) renderVideoLightbox(); }, 0);
      };
      inspector.addEventListener("compositionstart", function () { UI.lb.composing = true; });
      inspector.addEventListener("compositionend", releaseComposition);
      inspector.addEventListener("focusout", function (event) {
        if (UI.lb.composing && event.target && event.target.id === "vm-edit-input") releaseComposition();
      });
      modal.appendChild(inspector);
    }

    const actionsRow3 = $("#lb-actions-row3");
    if (actionsRow3) {
      const make = document.createElement("button");
      make.className = "lb-btn sm vm-make";
      make.id = "lb-make-video";
      make.type = "button";
      make.textContent = "做成视频";
      make.hidden = true;
      actionsRow3.appendChild(make);
    }

    const app = $("#app");
    if (app) {
      const pick = document.createElement("div");
      pick.className = "modal-wrap";
      pick.id = "pick-modal";
      pick.setAttribute("role", "dialog");
      pick.setAttribute("aria-modal", "true");
      pick.setAttribute("aria-labelledby", "pick-title");
      pick.hidden = true;
      pick.innerHTML =
        '<div class="modal-backdrop" data-pick-close></div>' +
        '<section class="modal-dialog"><header class="modal-head"><h2 id="pick-title">选一张作品做首帧</h2><button class="modal-close" type="button" data-pick-close aria-label="关闭">×</button></header>' +
        '<div class="modal-body"><div class="vm-pick-grid" id="pick-grid"></div></div></section>';
      app.appendChild(pick);
    }
    bindDom();
  }

  function removeDom() {
    ["#vm-mode", "#vm-block", "#ref-video-pane", "#vid-pills", "#vm-wait", "#vid-filter-btn", "#lb-video-wrap", "#lb-wait", "#lb-video-inspector", "#lb-make-video", "#pick-modal", "#vm-debug"].forEach(function (sel) {
      const node = $(sel);
      if (node) node.remove();
    });
    const app = $("#app");
    if (app) app.classList.remove("vm-active");
    const card = $("#composer-card");
    if (card) card.classList.remove("vm-blocked");
    const dock = $("#ref-dock");
    if (dock) dock.classList.remove("vm-ref-video");
    const imagePills = $(".control-bar .pill-group");
    if (imagePills) imagePills.hidden = false;
    const prompt = $("#prompt-input");
    if (prompt && UI.promptOriginalPlaceholder) prompt.setAttribute("placeholder", UI.promptOriginalPlaceholder);
    const submit = $("#submit-btn");
    if (submit && UI.originalSubmitHtml) {
      submit.innerHTML = UI.originalSubmitHtml;
      submit.disabled = false;
      submit.classList.remove("vm-full");
    }
    ["#prompt-library-btn", "#random-insp-btn"].forEach(function (sel) {
      const node = $(sel);
      if (node) node.hidden = false;
    });
    restoreQuotaPill();
    if (UI.hooks && UI.hooks.updatePromptTools) UI.hooks.updatePromptTools();
    if (UI.lb.id) leaveVideoLightbox();
    UI.mounted = false;
    UI.lb.id = "";
  }

  function restoreQuotaPill() {
    const label = $(".quota-pill .stat-label-mobile-hide");
    if (label) label.textContent = "额度";
    if (UI.hooks && UI.hooks.renderImageQuota) UI.hooks.renderImageQuota();
  }

  /* ---------- 绑定 ---------- */
  function bindDom() {
    const mode = $("#vm-mode");
    if (mode) mode.addEventListener("click", function (event) {
      const btn = event.target.closest("button[data-mode]");
      if (!btn) return;
      setMode(btn.dataset.mode === "video" ? "video" : "image");
    });
    const ratio = $("#vm-ratio");
    if (ratio) ratio.addEventListener("click", function (event) {
      const btn = event.target.closest("button[data-ratio]");
      if (!btn || !RATIOS.includes(btn.dataset.ratio)) return;
      UI.ratio = btn.dataset.ratio;
      renderVideoControls();
      layoutCrop();
    });
    const secs = $("#vm-secs");
    if (secs) secs.addEventListener("click", function (event) {
      const btn = event.target.closest("button[data-secs]");
      if (!btn) return;
      UI.secs = Number(btn.dataset.secs) === 10 ? 10 : 5;
      renderVideoControls();
    });
    const upload = $("#ff-upload");
    if (upload) upload.onclick = function () { const input = $("#ff-file"); if (input) input.click(); };
    const file = $("#ff-file");
    if (file) file.onchange = async function (event) {
      const picked = event.target.files && event.target.files[0];
      event.target.value = "";
      if (!picked) return;
      try {
        const blob = await normalizeFirstFrame(picked);
        if (!UI.mounted) return;
        setUploadedFirstFrame(blob, blob.name || "first-frame.jpg");
      } catch (error) {
        toast(error && error.message ? error.message : "首帧图片无法读取");
      }
    };
    const pick = $("#ff-pick");
    if (pick) pick.onclick = openPicker;
    const clear = $("#ff-clear");
    if (clear) clear.onclick = function () { clearFirstFrame(); renderVideoControls(); };
    const box = $("#ff-box");
    if (box) {
      let start = null;
      box.addEventListener("pointerdown", function (event) {
        if (!UI.cropGeo) return;
        event.preventDefault();
        try { box.setPointerCapture(event.pointerId); } catch (error) { /* noop */ }
        box.classList.add("dragging");
        start = { x: event.clientX, y: event.clientY, u: UI.ff.u, v: UI.ff.v };
      });
      box.addEventListener("pointermove", function (event) {
        if (!start || !UI.cropGeo) return;
        if (UI.cropGeo.freeX > 0.5) UI.ff.u = Math.min(1, Math.max(0, start.u + (event.clientX - start.x) / UI.cropGeo.freeX));
        if (UI.cropGeo.freeY > 0.5) UI.ff.v = Math.min(1, Math.max(0, start.v + (event.clientY - start.y) / UI.cropGeo.freeY));
        layoutCrop();
      });
      const end = function () { start = null; box.classList.remove("dragging"); };
      box.addEventListener("pointerup", end);
      box.addEventListener("pointercancel", end);
      box.addEventListener("keydown", function (event) {
        const step = event.shiftKey ? 0.1 : 0.03;
        const map = { ArrowLeft: ["u", -step], ArrowRight: ["u", step], ArrowUp: ["v", -step], ArrowDown: ["v", step] };
        if (!map[event.key]) return;
        event.preventDefault();
        UI.ff[map[event.key][0]] = Math.min(1, Math.max(0, UI.ff[map[event.key][0]] + map[event.key][1]));
        layoutCrop();
      });
      if (typeof ResizeObserver !== "undefined") {
        try { new ResizeObserver(function () { layoutCrop(); }).observe($("#ff-crop")); } catch (error) { /* noop */ }
      }
    }
    const filter = $("#vid-filter-btn");
    if (filter) filter.onclick = function () {
      UI.onlyVid = !UI.onlyVid;
      if (UI.onlyVid && UI.hooks) UI.hooks.setOnlyGif(false);
      renderVideoControls();
      renderVideoCards();
      if (UI.hooks) UI.hooks.rerenderTasks();
    };
    const grid = $("#task-grid");
    if (grid && !UI.gridBound) {
      grid.addEventListener("click", onGridClick);
      UI.gridBound = true;
    }
    const pickModal = $("#pick-modal");
    if (pickModal) pickModal.addEventListener("click", function (event) {
      if (event.target.closest("[data-pick-close]")) { pickModal.hidden = true; return; }
      const item = event.target.closest("[data-pick-ref]");
      if (!item) return;
      pickModal.hidden = true;
      setImageRefFirstFrame(item.dataset.pickRef);
    });
    const lightbox = $("#lightbox");
    if (lightbox && !UI.lightboxBound) {
      lightbox.addEventListener("click", onLightboxClick);
      UI.lightboxBound = true;
    }
    const bigplay = $("#lb-bigplay");
    if (bigplay) bigplay.onclick = function () {
      UI.lb.tclick = performance.now();
      bigplay.hidden = true;
      const video = $("#lb-video");
      const p = video && video.play();
      if (p && p.catch) p.catch(function () { if (bigplay) bigplay.hidden = false; });
    };
    const videoEl = $("#lb-video");
    if (videoEl) {
      videoEl.addEventListener("playing", function () {
        if (!debugVideo() || !UI.lb.tclick) return;
        let el = $("#vm-debug");
        if (!el) {
          el = document.createElement("div");
          el.id = "vm-debug";
          el.className = "vm-debug";
          document.body.appendChild(el);
        }
        el.textContent = "点击→出画面 " + Math.round(performance.now() - UI.lb.tclick) + " ms";
        UI.lb.tclick = 0;
      });
      videoEl.addEventListener("loadedmetadata", function () {
        if (videoEl.videoWidth && videoEl.videoHeight) {
          const wrap = $("#lb-video-wrap");
          if (wrap) wrap.style.setProperty("--ar", String(videoEl.videoWidth / videoEl.videoHeight));
        }
      });
      videoEl.addEventListener("error", function () { onVideoError(); });
    }
    const make = $("#lb-make-video");
    if (make) make.onclick = function () {
      const active = UI.hooks && UI.hooks.getActiveImage ? UI.hooks.getActiveImage() : null;
      if (!active || !active.task) return;
      const idx = Number(active.index);
      const img = (active.task.images || [])[idx];
      const imageIdx = img && img.idx != null ? img.idx : idx;
      if (UI.hooks && UI.hooks.closeLightbox) UI.hooks.closeLightbox();
      setImageRefFirstFrame(encodeURIComponent(active.task.task_id) + "/" + imageIdx);
    };
    const prompt = $("#prompt-input");
    if (prompt && !UI.promptBound) {
      prompt.addEventListener("input", onPromptInput);
      UI.promptBound = true;
    }
    if (!UI.visibilityBound) {
      document.addEventListener("visibilitychange", onVisibility);
      UI.visibilityBound = true;
    }
  }

  /* ---------- 模式与顶栏 ---------- */
  function setMode(next) {
    const mode = next === "video" ? "video" : "image";
    if (mode === "video" && UI.hooks && UI.hooks.closeDrawers) UI.hooks.closeDrawers();
    UI.mode = mode;
    renderMode();
    if (mode === "video") {
      fetchStatus();
      startStatusTimer();
      scheduleVideoPoll();
    } else {
      stopStatusTimer();
    }
  }

  function renderMode() {
    if (!UI.mounted) return;
    const app = $("#app");
    const videoMode = UI.mode === "video";
    if (app) app.classList.toggle("vm-active", videoMode);
    $$("#vm-mode button").forEach(function (btn) {
      const on = (btn.dataset.mode === "video") === videoMode;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", String(on));
      if (btn.dataset.mode === "video") btn.classList.toggle("is-off", !!(UI.channel && UI.channel.status === "off"));
    });
    const library = $("#prompt-library-btn");
    const random = $("#random-insp-btn");
    if (library) library.hidden = videoMode;
    if (random) random.hidden = videoMode;
    const prompt = $("#prompt-input");
    if (prompt) {
      prompt.setAttribute("placeholder", videoMode
        ? "描述画面和镜头运动，如主体、动作、运镜与光线……"
        : UI.promptOriginalPlaceholder);
    }
    if (videoMode) {
      const count = $("#char-count");
      if (prompt && count) count.textContent = String(prompt.value.trim().length);
    } else if (UI.hooks && UI.hooks.updatePromptTools) {
      UI.hooks.updatePromptTools();
    }
    renderVideoControls();
    renderQuotaPill();
  }

  function renderQuotaPill() {
    const label = $(".quota-pill .stat-label-mobile-hide");
    const text = $("#quota-text");
    const fill = $("#quota-fill");
    if (UI.mode !== "video") {
      if (label) label.textContent = "额度";
      if (UI.hooks && UI.hooks.renderImageQuota) UI.hooks.renderImageQuota();
      return;
    }
    if (label) label.textContent = "视频";
    const qv = quotaView(UI.quota, UI.secs);
    if (text) text.textContent = qv.text;
    if (fill) {
      fill.classList.toggle("unlimited", qv.unlimited);
      fill.style.transform = "scaleX(" + Math.max(0, Math.min(1, qv.percent)) + ")";
      const pill = fill.closest(".quota-pill");
      if (pill) pill.classList.toggle("unlimited", qv.unlimited);
    }
  }

  function renderVideoControls() {
    if (!UI.mounted) return;
    const videoMode = UI.mode === "video";
    const pane = $("#ref-video-pane");
    if (pane) pane.hidden = !videoMode;
    const dock = $("#ref-dock");
    if (dock) dock.classList.toggle("vm-ref-video", videoMode);
    const imgPills = $(".control-bar .pill-group:not(#vid-pills)");
    if (imgPills) imgPills.hidden = videoMode;
    const vidPills = $("#vid-pills");
    if (vidPills) vidPills.hidden = !videoMode;
    $$("#vm-ratio button").forEach(function (btn) {
      const on = btn.dataset.ratio === UI.ratio;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-checked", String(on));
    });
    $$("#vm-secs button").forEach(function (btn) {
      const on = Number(btn.dataset.secs) === UI.secs;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-checked", String(on));
    });
    const filter = $("#vid-filter-btn");
    if (filter) {
      filter.classList.toggle("active", UI.onlyVid);
      filter.setAttribute("aria-pressed", String(UI.onlyVid));
    }
    const gate = gateState({ quota: UI.quota, seconds: UI.secs, channel: UI.channel });
    const card = $("#composer-card");
    if (card) card.classList.toggle("vm-blocked", videoMode && gate.blocked);
    const block = $("#vm-block");
    if (block) {
      block.hidden = !(videoMode && gate.blocked);
      block.classList.toggle("is-off", gate.blockKind === "off");
      if (videoMode && gate.blocked) {
        const icon = $("#vm-block-icon");
        if (icon) icon.innerHTML = gate.blockKind === "maintenance" ? SVG.wrench : SVG.off;
        const title = $("#vm-block-title");
        if (title) title.textContent = gate.blockTitle;
        const sub = $("#vm-block-sub");
        if (sub) { sub.textContent = gate.blockSub; sub.hidden = !gate.blockSub; }
      }
    }
    const wait = $("#vm-wait");
    if (wait) {
      const showWait = videoMode && gate.ok && gate.busy && gate.waitText;
      wait.hidden = !showWait;
      if (showWait) wait.innerHTML = SVG.clock + "<span>" + esc(gate.waitText) + "</span>";
    }
    const submit = $("#submit-btn");
    if (submit) {
      if (!videoMode) {
        if (UI.originalSubmitHtml) submit.innerHTML = UI.originalSubmitHtml;
        submit.disabled = false;
        submit.classList.remove("vm-full");
        submit.removeAttribute("aria-busy");
      } else {
        const full = !gate.ok;
        submit.classList.toggle("vm-full", full);
        submit.disabled = full || UI.submitting;
        if (full) {
          submit.innerHTML = SVG.clock + "<span>" + esc(gate.label) + "</span>";
        } else {
          submit.innerHTML = "<span>✦</span><span>" + (UI.submitting ? "提交中…" : "生成视频") + '</span><span class="kbd">Ctrl ↵</span>';
        }
      }
    }
    renderFirstFrame();
  }

  function renderFirstFrame() {
    const ff = UI.ff;
    const has = UI.mode === "video" && (ff.kind === "upload" || ff.kind === "ref");
    const empty = $("#ff-empty");
    if (empty) empty.hidden = !!has;
    const crop = $("#ff-crop");
    if (crop) crop.hidden = !(has && ff.previewUrl);
    const cropBox = $("#ff-box");
    if (cropBox) {
      const movable = has && (ff.kind === "upload" || ff.kind === "ref") && !!ff.previewUrl;
      cropBox.classList.toggle("is-disabled", !movable);
      cropBox.setAttribute("aria-disabled", String(!movable));
      cropBox.tabIndex = movable ? 0 : -1;
    }
    const fallback = $("#ff-fallback");
    if (fallback) fallback.hidden = !(has && !ff.previewUrl);
    const clear = $("#ff-clear");
    if (clear) clear.hidden = !has;
    if (has && ff.previewUrl) {
      const img = $("#ff-img");
      if (img) {
        if (img.getAttribute("src") !== ff.previewUrl) {
          img.onload = function () {
            ff.naturalWidth = img.naturalWidth;
            ff.naturalHeight = img.naturalHeight;
            layoutCrop();
          };
          img.onerror = function () {
            if (ff.previewUrl && /^blob:/.test(ff.previewUrl)) {
              try { URL.revokeObjectURL(ff.previewUrl); } catch (error) { /* noop */ }
            }
            ff.previewUrl = "";
            ff.naturalWidth = 0;
            ff.naturalHeight = 0;
            renderFirstFrame();
          };
          img.src = ff.previewUrl;
        } else if (img.naturalWidth) {
          ff.naturalWidth = img.naturalWidth;
          ff.naturalHeight = img.naturalHeight;
          layoutCrop();
        }
      }
    } else {
      UI.cropGeo = null;
    }
  }

  function layoutCrop() {
    const box = $("#ff-crop");
    const img = $("#ff-img");
    const frame = $("#ff-box");
    if (!box || !img || !frame || box.hidden) return;
    const ff = UI.ff;
    const geo = layoutCropGeometry({
      boxWidth: box.clientWidth,
      boxHeight: box.clientHeight,
      naturalWidth: img.naturalWidth || ff.naturalWidth,
      naturalHeight: img.naturalHeight || ff.naturalHeight,
      ratio: UI.ratio,
      u: ff.u,
      v: ff.v,
    });
    if (!geo) return;
    UI.cropGeo = geo;
    img.style.left = geo.ix + "px";
    img.style.top = geo.iy + "px";
    img.style.width = geo.iw + "px";
    img.style.height = geo.ih + "px";
    frame.style.left = geo.fx + "px";
    frame.style.top = geo.fy + "px";
    frame.style.width = geo.fw + "px";
    frame.style.height = geo.fh + "px";
  }

  function currentCropString() {
    const ff = UI.ff;
    if (ff.kind !== "upload" && ff.kind !== "ref") return "";
    if (!ff.naturalWidth || !ff.naturalHeight) return "";
    return formatCrop(cropRect(ff.naturalWidth, ff.naturalHeight, UI.ratio, ff.u, ff.v));
  }

  /* ---------- 首帧 ---------- */
  function revokeFirstFrame() {
    if (UI.ff.previewUrl && /^blob:/.test(UI.ff.previewUrl)) {
      try { URL.revokeObjectURL(UI.ff.previewUrl); } catch (error) { /* noop */ }
    }
  }

  function clearFirstFrame() {
    revokeFirstFrame();
    UI.ff = { kind: "", blob: null, name: "", imageRef: "", previewUrl: "", naturalWidth: 0, naturalHeight: 0, u: 0.5, v: 0.5 };
    UI.cropGeo = null;
  }

  function setUploadedFirstFrame(blob, name) {
    revokeFirstFrame();
    const url = URL.createObjectURL(blob);
    UI.ff = { kind: "upload", blob: blob, name: name || "first-frame.jpg", imageRef: "", previewUrl: url, naturalWidth: 0, naturalHeight: 0, u: 0.5, v: 0.5 };
    renderFirstFrame();
  }

  function setImageRefFirstFrame(ref) {
    const clean = String(ref || "");
    if (!clean) return;
    if (UI.mode !== "video") setMode("video");
    revokeFirstFrame();
    const parts = clean.split("/");
    const taskId = decodeURIComponent(parts[0] || "");
    const idx = parts[1] || "0";
    UI.ff = {
      kind: "ref", blob: null, name: "", imageRef: taskId + "/" + idx,
      previewUrl: "/bp/img/" + encodeURIComponent(taskId) + "/" + encodeURIComponent(idx),
      naturalWidth: 0, naturalHeight: 0, u: 0.5, v: 0.5,
    };
    renderFirstFrame();
    if (UI.hooks && UI.hooks.scrollTop) UI.hooks.scrollTop();
    const prompt = $("#prompt-input");
    if (prompt) setTimeout(function () { try { prompt.focus({ preventScroll: true }); } catch (error) { /* noop */ } }, 50);
  }

  async function hasAllowedFrameSignature(blob) {
    try {
      const bytes = new Uint8Array(await blob.slice(0, 12).arrayBuffer());
      const jpeg = bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff;
      const png = bytes.length >= 8
        && bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47
        && bytes[4] === 0x0d && bytes[5] === 0x0a && bytes[6] === 0x1a && bytes[7] === 0x0a;
      const webp = bytes.length >= 12
        && bytes[0] === 0x52 && bytes[1] === 0x49 && bytes[2] === 0x46 && bytes[3] === 0x46
        && bytes[8] === 0x57 && bytes[9] === 0x45 && bytes[10] === 0x42 && bytes[11] === 0x50;
      return jpeg || png || webp;
    } catch (error) {
      return false;
    }
  }

  async function normalizeFirstFrame(blob) {
    const type = String(blob && blob.type || "").toLowerCase();
    if (ALLOWED_IMAGE_TYPES.includes(type) && blob.size <= MAX_INPUT_BYTES
        && await hasAllowedFrameSignature(blob)) return blob;
    let bitmap;
    try {
      bitmap = typeof createImageBitmap === "function" ? await createImageBitmap(blob).catch(function () { return null; }) : null;
      if (!bitmap) bitmap = await loadImageBlob(blob);
    } catch (error) {
      throw new Error("首帧图片无法读取");
    }
    const sw = bitmap.width || bitmap.naturalWidth || 0;
    const sh = bitmap.height || bitmap.naturalHeight || 0;
    if (!sw || !sh) throw new Error("首帧图片无法读取");
    const scale = Math.min(1, MAX_FRAME_EDGE / Math.max(sw, sh));
    const w = Math.max(1, Math.round(sw * scale));
    const h = Math.max(1, Math.round(sh * scale));
    const canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("首帧图片无法读取");
    ctx.fillStyle = "#000";
    ctx.fillRect(0, 0, w, h);
    ctx.drawImage(bitmap, 0, 0, w, h);
    if (bitmap.close) bitmap.close();
    let out = await new Promise(function (resolve) { canvas.toBlob(resolve, "image/jpeg", 0.92); });
    if (out && out.size > MAX_INPUT_BYTES) out = await new Promise(function (resolve) { canvas.toBlob(resolve, "image/jpeg", 0.8); });
    if (!out) throw new Error("首帧图片无法读取");
    if (out.size > MAX_INPUT_BYTES) throw new Error("首帧不能超过 10 MB");
    if (typeof File === "function") return new File([out], "first-frame.jpg", { type: "image/jpeg" });
    return out;
  }

  function loadImageBlob(blob) {
    return new Promise(function (resolve, reject) {
      const url = URL.createObjectURL(blob);
      const img = new Image();
      img.onload = function () { URL.revokeObjectURL(url); resolve(img); };
      img.onerror = function () { URL.revokeObjectURL(url); reject(new Error("首帧图片无法读取")); };
      img.src = url;
    });
  }

  /* 视频模式下拖进来或粘贴的图片当首帧用，不进图片模式的参考图列表 */
  async function acceptFrameFiles(fileList) {
    if (!UI.mounted || UI.mode !== "video") return false;
    const all = Array.from(fileList || []);
    if (!all.length) return true;
    const images = all.filter(function (f) { return f && String(f.type || "").startsWith("image/"); });
    if (!images.length) { toast("首帧只支持图片"); return true; }
    try {
      const blob = await normalizeFirstFrame(images[0]);
      if (!UI.mounted || UI.mode !== "video") return true;
      setUploadedFirstFrame(blob, blob.name || "first-frame.jpg");
      if (UI.hooks && UI.hooks.updatePromptTools) UI.hooks.updatePromptTools();
      toast(images.length > 1 ? "已用第一张图做首帧" : "已设为首帧");
    } catch (error) {
      toast(error && error.message ? error.message : "首帧图片无法读取");
    }
    return true;
  }

  function openPicker() {
    const grid = $("#pick-grid");
    const modal = $("#pick-modal");
    if (!grid || !modal) return;
    const tasks = (UI.hooks && UI.hooks.getTasks ? UI.hooks.getTasks() : []).filter(function (task) {
      return task && task.status === "done" && (task.images || []).some(function (img) { return img && !img.expired && !img.is_cleaned; });
    });
    const cells = [];
    tasks.forEach(function (task) {
      (task.images || []).forEach(function (img, index) {
        if (!img || img.expired || img.is_cleaned || cells.length >= 60) return;
        const idx = img.idx != null ? img.idx : index;
        cells.push('<button class="vm-pick" type="button" data-pick-ref="' + esc(encodeURIComponent(task.task_id) + "/" + idx) + '" aria-label="' + esc(task.prompt || "图片作品") + '"><img src="/bp/img/' + encodeURIComponent(task.task_id) + "/" + encodeURIComponent(idx) + '?thumb=1" alt="" loading="lazy"></button>');
      });
    });
    if (!cells.length) { toast("还没有可用的图片作品"); return; }
    grid.innerHTML = cells.join("");
    modal.hidden = false;
  }

  /* ---------- 提交 ---------- */
  function snapshotFingerprint(text) {
    const ff = UI.ff;
    const ffKey = ff.kind === "upload"
      ? "u:" + (ff.blob && ff.blob.size) + ":" + ff.name + ":" + (ff.previewUrl || "")
      : (ff.kind === "ref" ? "r:" + ff.imageRef : "none");
    return JSON.stringify([text, UI.ratio, UI.secs, ffKey, currentCropString()]);
  }

  function isDefinitiveError(error) {
    const status = Number(error && error.status) || 0;
    return [400, 403, 404, 409, 410, 413].includes(status);
  }

  async function submitVideo() {
    if (UI.mode !== "video" || UI.submitting) return true;
    const promptEl = $("#prompt-input");
    const text = promptEl ? promptEl.value.trim() : "";
    if (!text) {
      if (promptEl) promptEl.focus();
      toast("请先输入提示词");
      return true;
    }
    const gate = gateState({ quota: UI.quota, seconds: UI.secs, channel: UI.channel });
    if (!gate.ok) { toast(gate.label); return true; }
    const ff = UI.ff;
    if (ff.kind === "upload" && !ff.blob) { toast("首帧还没准备好，请重新选择"); return true; }
    const fingerprint = snapshotFingerprint(text);
    let record = UI.pending.get(fingerprint);
    if (!record || record.expiresAt < Date.now()) {
      record = { id: randomId(), fingerprint: fingerprint, expiresAt: Date.now() + 15 * 60 * 1000 };
      UI.pending.set(fingerprint, record);
    }
    const crop = currentCropString();
    const epoch = UI.epoch;
    UI.submitting = true;
    renderVideoControls();
    try {
      let result;
      if (ff.kind === "upload" && ff.blob) {
        const fd = new FormData();
        fd.append("prompt", text);
        fd.append("size", SIZES[UI.ratio]);
        fd.append("seconds", String(UI.secs));
        fd.append("submission_id", record.id);
        if (crop) fd.append("crop", crop);
        fd.append("input_reference", ff.blob, ff.name || "first-frame.jpg");
        result = await api.createForm(fd, record.id);
      } else {
        const payload = { prompt: text, size: SIZES[UI.ratio], seconds: String(UI.secs), submission_id: record.id };
        if (ff.kind === "ref" && ff.imageRef) {
          payload.image_ref = ff.imageRef;
          if (crop) payload.crop = crop;
        }
        result = await api.create(payload, record.id);
      }
      UI.pending.delete(fingerprint);
      if (epoch !== UI.epoch || !UI.mounted) return true;
      upsertVideo(result);
      toast("已加入队列");
      renderVideoCards();
      if (UI.hooks) UI.hooks.rerenderTasks();
      refreshQuota();
      scheduleVideoPoll();
    } catch (error) {
      if (isDefinitiveError(error)) UI.pending.delete(fingerprint);
      if (epoch === UI.epoch && UI.mounted) toast(errorText(error && error.code, error && error.message));
      if (error && error.status === 403 && error.code === "video_not_enabled" && UI.hooks && UI.hooks.onVideoDisabled) {
        UI.hooks.onVideoDisabled();
      }
    } finally {
      UI.submitting = false;
      if (UI.mounted) renderVideoControls();
    }
    return true;
  }

  function interceptSubmit() {
    if (!UI.mounted || UI.mode !== "video") return false;
    void submitVideo();
    return true;
  }

  async function remixVideo(id, text, seconds) {
    const gate = gateState({ quota: UI.quota, seconds: seconds || 5, channel: UI.channel });
    if (!gate.ok) { toast(gate.label); return false; }
    const fingerprint = JSON.stringify(["remix", id, text, seconds || 0]);
    let record = UI.pending.get(fingerprint);
    if (!record || record.expiresAt < Date.now()) {
      record = { id: randomId(), fingerprint: fingerprint, expiresAt: Date.now() + 15 * 60 * 1000 };
      UI.pending.set(fingerprint, record);
    }
    try {
      const result = await api.remix(id, text, seconds, record.id);
      UI.pending.delete(fingerprint);
      upsertVideo(result);
      toast("已加入队列");
      renderVideoCards();
      if (UI.hooks) UI.hooks.rerenderTasks();
      refreshQuota();
      scheduleVideoPoll();
      return true;
    } catch (error) {
      if (isDefinitiveError(error)) UI.pending.delete(fingerprint);
      toast(errorText(error && error.code, error && error.message));
      return false;
    }
  }

  async function resubmitVideo(video) {
    const seconds = Number(video.seconds) || 5;
    const gate = gateState({ quota: UI.quota, seconds: seconds, channel: UI.channel });
    if (!gate.ok) { toast(gate.label); return; }
    const ratio = ratioOf(video);
    const text = String(video.prompt || "").trim();
    if (!text) { toast("提示词为空"); return; }
    const parentId = String(video.remixed_from_video_id || "");
    const fingerprint = JSON.stringify(["again", parentId, text, ratio, seconds]);
    let record = UI.pending.get(fingerprint);
    if (!record || record.expiresAt < Date.now()) {
      record = { id: randomId(), fingerprint: fingerprint, expiresAt: Date.now() + 15 * 60 * 1000 };
      UI.pending.set(fingerprint, record);
    }
    try {
      let result;
      if (parentId) {
        result = await api.remix(parentId, text, seconds, record.id);
      } else {
        const payload = { prompt: text, size: SIZES[ratio], seconds: String(seconds), submission_id: record.id };
        result = await api.create(payload, record.id);
      }
      UI.pending.delete(fingerprint);
      upsertVideo(result);
      toast("已重新加入队列");
      renderVideoCards();
      if (UI.hooks) UI.hooks.rerenderTasks();
      refreshQuota();
      scheduleVideoPoll();
    } catch (error) {
      if (isDefinitiveError(error)) UI.pending.delete(fingerprint);
      toast(errorText(error && error.code, error && error.message));
    }
  }

  async function cancelVideo(id, button) {
    if (button) button.disabled = true;
    try {
      await api.cancel(id);
      const current = UI.videos.get(id);
      if (current) {
        current.status = "failed";
        current.error = { code: "cancelled", message: "已停止" };
      }
      toast("已停止");
      renderVideoCards();
      if (UI.hooks) UI.hooks.rerenderTasks();
      refreshQuota();
      scheduleVideoPoll();
      if (UI.lb.id === id) renderVideoLightbox();
    } catch (error) {
      toast(errorText(error && error.code, error && error.message));
      if (button) button.disabled = false;
    }
  }

  /* ---------- 拉取与轮询 ---------- */
  async function fetchStatus() {
    if (!UI.mounted || UI.mode !== "video") return;
    const epoch = UI.epoch;
    try {
      const data = await api.status();
      if (epoch !== UI.epoch || !UI.mounted) return;
      UI.channel = data || { status: "open" };
      renderMode();
      renderVideoCards();
    } catch (error) {
      if (epoch !== UI.epoch || !UI.mounted) return;
      if (error && error.status === 403 && error.code === "video_not_enabled" && UI.hooks && UI.hooks.onVideoDisabled) {
        toast(errorText(error.code, error.message));
        UI.hooks.onVideoDisabled();
      }
    }
  }

  async function loadVideos(options) {
    if (!UI.mounted) return;
    const epoch = UI.epoch;
    const limit = options && options.limit ? options.limit : 100;
    const source = (options && options.source) || (UI.hooks && UI.hooks.getSource ? UI.hooks.getSource() : UI.source) || "web";
    UI.source = source;
    const full = limit >= 100;
    try {
      const data = await api.list("limit=" + limit + "&source=" + encodeURIComponent(source) + "&expired=exclude");
      if (epoch !== UI.epoch || !UI.mounted || source !== UI.source) return;
      const rows = Array.isArray(data && data.data) ? data.data : [];
      if (full) {
        UI.videos = new Map(rows.map(function (row) { return [row.id, row]; }));
        UI.fullLoaded = true;
        UI.lastFullAt = Date.now();
      } else {
        rows.forEach(upsertVideo);
      }
      if (data && data.quota) UI.quota = data.quota;
      if (UI.mode === "video") {
        renderVideoControls();
        renderQuotaPill();
      }
      renderVideoCards();
      if (UI.hooks) UI.hooks.rerenderTasks();
      if (UI.lb.id) renderVideoLightbox();
    } catch (error) {
      if (epoch !== UI.epoch || !UI.mounted) return;
      if (error && error.status === 403 && error.code === "video_not_enabled" && UI.hooks && UI.hooks.onVideoDisabled) {
        toast(errorText(error.code, error.message));
        UI.hooks.onVideoDisabled();
      }
    }
  }

  function refreshQuota() {
    if (!UI.mounted) return;
    const source = (UI.hooks && UI.hooks.getSource ? UI.hooks.getSource() : UI.source) || "web";
    api.list("limit=20&source=" + encodeURIComponent(source) + "&expired=exclude").then(function (data) {
      if (!UI.mounted || source !== UI.source) return;
      (Array.isArray(data && data.data) ? data.data : []).forEach(upsertVideo);
      if (data && data.quota) UI.quota = data.quota;
      if (UI.mode === "video") {
        renderVideoControls();
        renderQuotaPill();
      }
      renderVideoCards();
      if (UI.hooks) UI.hooks.rerenderTasks();
    }).catch(function () { /* 下次轮询再取 */ });
  }

  function hasActiveVideos() {
    for (const video of UI.videos.values()) {
      if (video.status === "queued" || video.status === "in_progress") return true;
    }
    return false;
  }

  function scheduleVideoPoll() {
    if (UI.pollTimer) { clearTimeout(UI.pollTimer); UI.pollTimer = null; }
    if (!UI.mounted || document.hidden || !hasActiveVideos()) return;
    UI.pollTimer = setTimeout(async function () {
      UI.pollTimer = null;
      if (!UI.mounted || document.hidden) return;
      await loadVideos({ limit: 20 });
      scheduleVideoPoll();
    }, 5000);
  }

  function startStatusTimer() {
    stopStatusTimer();
    if (!UI.mounted) return;
    UI.statusTimer = setInterval(function () {
      if (!UI.mounted || document.hidden || UI.mode !== "video") return;
      fetchStatus();
    }, 60000);
  }

  function stopStatusTimer() {
    if (UI.statusTimer) { clearInterval(UI.statusTimer); UI.statusTimer = null; }
  }

  function onVisibility() {
    if (!UI.mounted) return;
    if (document.hidden) {
      if (UI.pollTimer) { clearTimeout(UI.pollTimer); UI.pollTimer = null; }
      return;
    }
    if (UI.mode === "video") fetchStatus();
    if (!UI.fullLoaded || Date.now() - UI.lastFullAt > 30 * 60 * 1000) loadVideos({ limit: 100 });
    else if (hasActiveVideos()) loadVideos({ limit: 20 });
    scheduleVideoPoll();
  }

  /* ---------- 作品区 ---------- */
  function effStatus(video) {
    return effectiveStatus(video, UI.channel);
  }

  function expiredNow(video) {
    return isExpired(video, UI.channel);
  }

  /* 同款重做对改片要走原片 remix；过期改片的原片一定更早过期，点了只会 410，不给按钮 */
  function canRedo(video) {
    return !(expiredNow(video) && video.remixed_from_video_id);
  }

  /* 大图左右翻页只在还能播的成片之间走，跳过过期的 */
  function navVideos() {
    return Array.from(UI.videos.values()).filter(function (v) {
      return effStatus(v) === "completed" && !expiredNow(v);
    });
  }

  function filterCounts() {
    const list = Array.from(UI.videos.values());
    const counts = { all: list.length, running: 0, done: 0, failed: 0 };
    list.forEach(function (video) {
      const st = effStatus(video);
      if (st === "queued" || st === "in_progress") counts.running += 1;
      else if (st === "completed") counts.done += 1;
      else counts.failed += 1;
    });
    return counts;
  }

  function videoMatches(video) {
    const st = effStatus(video);
    const state = UI.hooks && UI.hooks.getState ? UI.hooks.getState() : {};
    const filter = state.filter || "all";
    if (filter === "running" && !(st === "queued" || st === "in_progress")) return false;
    if (filter === "done" && st !== "completed") return false;
    if (filter === "failed" && !(st === "failed" || st === "cancelled")) return false;
    if (state.onlyGif) return false;
    const search = String(state.search || "").trim().toLowerCase();
    if (search && !String(video.prompt || "").toLowerCase().includes(search)) return false;
    return true;
  }

  function visibleVideos() {
    return Array.from(UI.videos.values()).filter(videoMatches);
  }

  function coldDateLabel(epochSec, withYear) {
    const ts = Number(epochSec) || 0;
    if (!isFinite(ts) || ts <= 0) return "";
    const d = new Date(ts * 1000);
    const mmdd = pad2(d.getMonth() + 1) + "-" + pad2(d.getDate());
    return withYear ? d.getFullYear() + "-" + mmdd : mmdd;
  }

  function cardSignature(video) {
    const st = effStatus(video);
    const chain = deriveVersion(Array.from(UI.videos.values()), video.id);
    return JSON.stringify([
      st, video.status, video.stage, video.queue_position, video.eta_seconds, video.waiting_for,
      video.prompt, video.seconds, video.size, video.started_at, video.completed_at, video.created_at, video.expires_at,
      video.storage_tier || "", video.cold_expires_at || 0, video.source || "",
      video.urls || null, video.error || null, chain.version, chain.chain.length,
      UI.channel && UI.channel.status, UI.channel && UI.channel.eta, video.remixed_from_video_id || "",
      expiredNow(video),
    ]);
  }

  function rippleSvg(uid) {
    return '<div class="ripple-stage"><div class="bp-state-wrap" aria-hidden="true"><span class="bp-state-halo"></span><span class="bp-state-halo r2"></span><div class="bp-state-box">' +
      '<svg class="brand-svg" viewBox="0 0 64 64" fill="none"><defs><clipPath id="bp-vrun-' + uid + '"><path d="M10 31 A22 22 0 0 0 54 31 Z"/></clipPath>' +
      '<linearGradient id="bp-vrga-' + uid + '" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#34d399"/><stop offset="100%" stop-color="#059669"/></linearGradient>' +
      '<linearGradient id="bp-vrgb-' + uid + '" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#6ee7b7"/><stop offset="100%" stop-color="#10b981"/></linearGradient></defs>' +
      '<path d="M10 31 A22 22 0 0 0 54 31 Z" fill="var(--logo-bowl-base)"/><g clip-path="url(#bp-vrun-' + uid + ')"><g class="bp-state-level">' +
      '<g class="bp-state-wb" opacity="0.55"><path d="M-4 35 Q3 29.5 10 35 T24 35 T38 35 T52 35 T66 35 T80 35 L80 60 L-4 60 Z" fill="url(#bp-vrgb-' + uid + ')"/></g>' +
      '<g class="bp-state-wf"><path d="M-4 37.5 Q3 32 10 37.5 T24 37.5 T38 37.5 T52 37.5 T66 37.5 T80 37.5 L80 60 L-4 60 Z" fill="url(#bp-vrga-' + uid + ')"/>' +
      '<path d="M-4 37.5 Q3 32 10 37.5 T24 37.5 T38 37.5 T52 37.5 T66 37.5 T80 37.5" stroke="var(--logo-wave-crest)" stroke-width="1.6" fill="none"/></g></g></g>' +
      '<path d="M10 31 A22 22 0 0 0 54 31" stroke="var(--logo-bowl-rim)" stroke-width="1.4" fill="none"/><path class="bp-state-leaf" d="M35 26 C36.5 14 45.5 9.5 54.5 11 C52 20.5 45.5 26 35 26 Z" fill="var(--logo-leaf)"/>' +
      '<circle class="bp-state-dew" cx="20.5" cy="20" r="3.2" fill="var(--logo-dew)"/></svg></div></div>';
  }

  function failedSvg(uid) {
    return '<div class="bp-state-wrap" aria-hidden="true"><div class="bp-state-box is-fail"><svg class="brand-svg" viewBox="0 0 64 64" fill="none">' +
      '<defs><clipPath id="bp-vfail-' + uid + '"><path d="M10 31 A22 22 0 0 0 54 31 Z"/></clipPath></defs><g class="bp-fail-tilt">' +
      '<path d="M10 31 A22 22 0 0 0 54 31 Z" fill="var(--logo-fail-bowl)"/><g clip-path="url(#bp-vfail-' + uid + ')"><path d="M8 45 Q20 43.5 32 45.5 T56 44.5 L56 60 L8 60 Z" fill="var(--logo-fail-wave)" opacity="0.88"/></g>' +
      '<path d="M10 31 A22 22 0 0 0 54 31" stroke="var(--logo-fail-rim)" stroke-width="1.4" fill="none"/></g>' +
      '<path class="bp-fail-leaf" d="M35 26 C36.5 14 45.5 9.5 54.5 11 C52 20.5 45.5 26 35 26 Z" fill="var(--logo-fail-leaf)"/>' +
      '<g class="bp-fail-drop"><rect x="19" y="15.5" width="3" height="7.5" rx="1.5" fill="var(--logo-fail-wave)"/><circle cx="20.5" cy="26" r="1.6" fill="var(--logo-fail-wave)"/></g></svg></div></div>';
  }

  function buildVideoCard(video) {
    const uid = String(video.id || "").replace(/[^a-zA-Z0-9_-]/g, "");
    const st = effStatus(video);
    const now = Date.now() / 1000;
    const info = describeCard(video, UI.channel, now);
    const chain = deriveVersion(Array.from(UI.videos.values()), video.id);
    const version = chain.version;
    const multi = chain.chain.length > 1;
    const card = document.createElement("article");
    const active = st === "queued" || st === "in_progress";
    const failed = st === "failed" || st === "cancelled";
    const expired = isExpired(video, UI.channel, now);
    card.className = "art-card vm-card" + (active ? " running-card" : "") + (failed ? " failed-card" : "");
    card.dataset.videoId = video.id;
    card.dataset.sig = cardSignature(video);
    const media = document.createElement("div");
    media.className = "media-wrap";
    if (active) {
      const timer = info.timer
        ? '<span class="live-timer" data-v-clock="' + esc(video.id) + '">' + clockText(info.startedAt, Date.now() / 1000) + "</span>"
        : (info.sub ? '<span class="live-timer">' + esc(info.sub) + "</span>" : "");
      media.innerHTML = '<div class="ripple-stage">' + rippleSvg(uid) + "<strong>" + esc(info.title) + "</strong>" + timer + "</div>" +
        (multi ? '<span class="vm-badges"><span class="vm-chip ver">v' + version + "</span></span>" : "");
      media.onclick = function () { openVideoLightbox(video.id, true); };
    } else if (failed) {
      media.innerHTML = '<div class="failed-stage">' + failedSvg(uid) + "<strong>" + esc(info.title) + "</strong>" +
        (info.sub ? "<p>" + esc(info.sub) + "</p>" : "") +
        (info.action ? '<button class="failed-action-btn" type="button" data-v-act="recover">' + esc(info.action) + "</button>" : "") +
        "</div>";
      if (info.action) {
        const btn = media.querySelector("[data-v-act]");
        if (btn) btn.addEventListener("click", function (event) { event.stopPropagation(); recoverVideo(video, info.action); });
      }
    } else if (expired) {
      media.innerHTML = '<div class="failed-stage" style="color:var(--text-2);background:none"><strong>视频已过期</strong></div>';
    } else {
      const urls = video.urls || {};
      const coldBadge = video.storage_tier === "cold"
        ? (function () {
          const mmdd = coldDateLabel(video.cold_expires_at, false);
          const tip = mmdd ? "存档 · 保留至 " + mmdd : "云端存档";
          return '<span class="badge-cold" title="' + esc(tip) + '">存档</span>';
        })()
        : "";
      if (urls.thumbnail) {
        media.innerHTML = '<img src="' + esc(urls.thumbnail) + '" alt="视频封面" loading="lazy">' +
          '<span class="vm-badges"><span class="vm-chip">' + SVG.play + "0:" + pad2(Number(video.seconds) || 5) + "</span>" +
          (multi ? '<span class="vm-chip ver">v' + version + "</span>" : "") + "</span>" +
          coldBadge +
          '<span class="vm-play" aria-hidden="true">' + SVG.play + "</span>";
      } else {
        media.innerHTML = '<div class="failed-stage" style="color:var(--text-2);background:none"><strong>视频封面暂时无法显示</strong></div>';
      }
      media.addEventListener("click", function () { openVideoLightbox(video.id, true); });
    }
    const body = document.createElement("div");
    body.className = "card-body";
    let meta;
    if (active) {
      meta = st === "queued"
        ? info.title
        : (info.title === CARD.running_fetch ? "取回中" : "生成中");
    } else if (expired) {
      meta = "已过期";
    } else if (st === "completed") {
      meta = durationText(video.started_at, video.completed_at) || "已完成";
    } else if (st === "cancelled") {
      meta = "已停止";
    } else {
      meta = "未完成";
    }
    const canStop = st === "queued";
    const primary = canStop
      ? '<button class="icon-action danger vm-stop-btn" type="button" data-v-act="stop" title="停止任务" aria-label="停止任务">' + SVG.stop + "<span>停止</span></button>"
      : (canRedo(video) ? '<button class="icon-action" type="button" data-v-act="redo" title="同款重做" aria-label="同款重做">' + SVG.refresh + "</button>" : "") +
        '<button class="icon-action" type="button" data-v-act="copy" title="复制提示词" aria-label="复制提示词">' + SVG.copy + "</button>";
    const done = st === "completed" && !expired;
    const menu = done
      ? '<button type="button" data-v-menu="dl">' + (isWechat() ? "复制下载链接" : "下载原片") + '</button><button type="button" data-v-menu="edit">继续改</button>'
      : "";
    body.innerHTML = '<p class="card-prompt" title="' + esc(video.prompt) + '">' + esc(video.prompt) + "</p>" +
      '<div class="card-meta"><span>' + esc(meta) + '</span><div class="card-actions">' + primary +
      '<button class="more-icon-btn" type="button" title="更多操作" aria-label="更多操作">' + SVG.more + "</button>" +
      '<div class="card-menu" hidden><button type="button" class="menu-accent" data-v-menu="fb">反馈</button>' + menu + "</div></div></div>";
    card.appendChild(media);
    card.appendChild(body);
    card.hidden = !videoMatches(video);
    return card;
  }

  function sortKey(card, tasksById) {
    if (card.dataset.videoId) {
      const video = UI.videos.get(card.dataset.videoId);
      const st = video ? effStatus(video) : "";
      return { active: st === "queued" || st === "in_progress", created: Number(video && video.created_at) || 0 };
    }
    const task = tasksById.get(card.dataset.taskId || "");
    const active = !!(task && UI.hooks && UI.hooks.isTaskActive && UI.hooks.isTaskActive(task));
    return { active: active, created: Number(task && task.created_at) || 0 };
  }

  function orderCards() {
    const grid = $("#task-grid");
    if (!grid || !UI.mounted) return;
    const children = Array.from(grid.children).filter(function (node) {
      return node.matches && node.matches("[data-video-id],[data-task-id]");
    });
    if (!children.length) return;
    const tasksById = new Map((UI.hooks && UI.hooks.getTasks ? UI.hooks.getTasks() : []).map(function (t) { return [t.task_id, t]; }));
    const keys = new Map(children.map(function (node) { return [node, sortKey(node, tasksById)]; }));
    const sorted = children.slice().sort(function (a, b) {
      return compareCardKeys(keys.get(a), keys.get(b));
    });
    let cursor = grid.firstChild;
    sorted.forEach(function (node) {
      if (node === cursor) { cursor = cursor.nextSibling; return; }
      grid.insertBefore(node, cursor || null);
    });
  }

  function renderVideoCards() {
    if (!UI.mounted) return;
    const grid = $("#task-grid");
    if (!grid) return;
    const existing = new Map($$("[data-video-id]", grid).map(function (node) { return [node.dataset.videoId, node]; }));
    const list = Array.from(UI.videos.values());
    if (list.some(videoMatches)) {
      $$(".empty-art,.empty-gallery", grid).forEach(function (node) { node.remove(); });
    }
    const wanted = new Set(list.map(function (video) { return video.id; }));
    existing.forEach(function (node, id) {
      if (!wanted.has(id)) node.remove();
    });
    list.forEach(function (video) {
      const sig = cardSignature(video);
      let card = existing.get(video.id);
      if (!card || card.dataset.sig !== sig) {
        const fresh = buildVideoCard(video);
        if (card) card.replaceWith(fresh);
        else grid.appendChild(fresh);
        card = fresh;
      }
      card.hidden = !videoMatches(video);
    });
    orderCards();
  }

  function hasVisibleRows() {
    return UI.mounted && visibleVideos().length > 0;
  }

  function emptyText() {
    if (UI.onlyVid) return "还没有视频作品";
    return "";
  }

  function onGridClick(event) {
    const card = event.target.closest("[data-video-id]");
    if (!card) return;
    const video = UI.videos.get(card.dataset.videoId);
    if (!video) return;
    const more = event.target.closest(".more-icon-btn");
    if (more) {
      const menu = card.querySelector(".card-menu");
      const willOpen = menu.hidden;
      $$(".card-menu").forEach(function (item) { item.hidden = true; });
      menu.hidden = !willOpen;
      event.stopPropagation();
      return;
    }
    const menuBtn = event.target.closest("[data-v-menu]");
    if (menuBtn) {
      card.querySelector(".card-menu").hidden = true;
      const action = menuBtn.dataset.vMenu;
      if (action === "dl") downloadOriginal(video);
      else if (action === "edit") openVideoLightbox(video.id, true, true);
      else if (action === "fb") {
        if (UI.hooks && UI.hooks.openFeedback) UI.hooks.openFeedback({ task_id: video.id, source: "task" });
      }
      return;
    }
    const act = event.target.closest("[data-v-act]");
    if (act) {
      const action = act.dataset.vAct;
      if (action === "stop") cancelVideo(video.id, act);
      else if (action === "redo") resubmitVideo(video);
      else if (action === "copy") { if (UI.hooks && UI.hooks.copyText) UI.hooks.copyText(video.prompt, "提示词已复制"); }
      return;
    }
  }

  async function recoverVideo(video, action) {
    if (UI.lb.id) closeVideoLightbox();
    if (action === "修改提示词") {
      if (UI.mode !== "video") setMode("video");
      const prompt = $("#prompt-input");
      if (prompt) {
        prompt.value = String(video.prompt || "");
        if (UI.hooks && UI.hooks.updatePromptTools) UI.hooks.updatePromptTools();
        if (UI.hooks && UI.hooks.scrollTop) UI.hooks.scrollTop();
        prompt.focus({ preventScroll: true });
      }
      return;
    }
    if (action === "用首帧重做") {
      const parentId = video.remixed_from_video_id;
      let parent = parentId ? UI.videos.get(parentId) : null;
      try {
        if (!parent && parentId) parent = await api.get(parentId);
        const thumb = (parent && parent.urls && parent.urls.thumbnail)
          || (video.urls && video.urls.thumbnail);
        if (!thumb) { toast("找不到原视频封面，请重新上传首帧"); return; }
        const response = await fetch(thumb, { credentials: "same-origin", cache: "no-store" });
        if (!response.ok) throw new Error("thumbnail");
        const blob = await normalizeFirstFrame(await response.blob());
        if (UI.mode !== "video") setMode("video");
        setUploadedFirstFrame(blob, "first-frame.jpg");
        const prompt = $("#prompt-input");
        if (prompt) {
          prompt.value = String(video.prompt || "");
          if (UI.hooks && UI.hooks.updatePromptTools) UI.hooks.updatePromptTools();
        }
        UI.secs = Number(video.seconds) === 10 ? 10 : 5;
        UI.ratio = ratioOf(parent) || UI.ratio;
        renderVideoControls();
        if (UI.hooks && UI.hooks.scrollTop) UI.hooks.scrollTop();
      } catch (error) {
        toast("首帧封面读取失败，请重新上传");
      }
      return;
    }
    resubmitVideo(video);
  }

  /* ---------- 大图预览 ---------- */
  function findVideo(id) {
    return UI.videos.get(id) || null;
  }

  function stopVideoElement() {
    const video = $("#lb-video");
    if (!video) return;
    try { video.pause(); } catch (error) { /* noop */ }
    video.removeAttribute("src");
    video.removeAttribute("poster");
    delete video.dataset.key;
    try { video.load(); } catch (error) { /* noop */ }
    const big = $("#lb-bigplay");
    if (big) big.hidden = true;
  }

  function leaveVideoLightbox() {
    UI.lb.id = "";
    UI.lb.reloaded = false;
    UI.lb.html = "";
    UI.lb.composing = false;
    UI.lb.deferred = false;
    stopVideoElement();
    const wrap = $("#lb-video-wrap");
    if (wrap) wrap.hidden = true;
    const wait = $("#lb-wait");
    if (wait) wait.hidden = true;
    const inspector = $("#lb-video-inspector");
    if (inspector) inspector.hidden = true;
    const imageInspector = $(".lb-modal .lb-inspector:not(#lb-video-inspector)");
    if (imageInspector) imageInspector.hidden = false;
    const viewport = $("#lb-viewport");
    if (viewport) viewport.hidden = false;
    const tools = $("#lb-tools");
    if (tools) tools.hidden = false;
  }

  function openVideoLightbox(id, gesture, focusEdit) {
    const video = findVideo(id);
    if (!video) return;
    const lb = $("#lightbox");
    if (!lb) return;
    const wasOpen = lb.classList.contains("open");
    if (gesture) UI.lb.tclick = performance.now();
    UI.lb.id = id;
    UI.lb.reloaded = false;
    UI.lb.token += 1;
    if (UI.hooks && UI.hooks.clearActiveLightbox) UI.hooks.clearActiveLightbox();
    const viewport = $("#lb-viewport");
    if (viewport) viewport.hidden = true;
    const tools = $("#lb-tools");
    if (tools) tools.hidden = true;
    const loading = $("#lb-loading");
    if (loading) loading.hidden = true;
    const counter = $("#lb-counter");
    if (counter) counter.hidden = true;
    const imageInspector = $(".lb-modal .lb-inspector:not(#lb-video-inspector)");
    if (imageInspector) imageInspector.hidden = true;
    const inspector = $("#lb-video-inspector");
    if (inspector) inspector.hidden = false;
    renderVideoLightbox();
    if (!wasOpen) {
      lb.classList.add("open");
      if (UI.hooks && UI.hooks.syncBodyLock) UI.hooks.syncBodyLock();
    }
    if (focusEdit) {
      setTimeout(function () {
        const input = $("#vm-edit-input");
        if (input) input.focus();
      }, 60);
    }
  }

  function videoInspectorHtml(video) {
    const st = effStatus(video);
    const expired = expiredNow(video);
    const done = st === "completed" && !expired;
    const chain = versionChain(Array.from(UI.videos.values()), video.id);
    const multi = chain.length > 1;
    const wx = isWechat();
    const seconds = Number(video.seconds) || 5;
    const ratio = ratioOf(video);
    const gate = gateState({ quota: UI.quota, seconds: seconds, channel: UI.channel });
    const info = describeCard(video, UI.channel, Date.now() / 1000);
    const dl = done
      ? '<button class="lb-dl-pill is-primary vm-dl" type="button" data-v-lb="dl">' + (wx ? "复制下载链接" : "下载原片") + "</button>"
      : "";
    const versions = multi
      ? '<div class="vm-vers">' + chain.map(function (item) {
        const v = item.video;
        const active = v.id === video.id ? " active" : "";
        const label = "v" + item.version;
        if (effStatus(v) === "completed" && !expiredNow(v) && v.urls && v.urls.thumbnail) {
          return '<button class="vm-ver' + active + '" type="button" data-v-ver="' + esc(v.id) + '" aria-label="' + label + '"><img src="' + esc(v.urls.thumbnail) + '" alt=""><b>' + label + "</b></button>";
        }
        const failed = effStatus(v) === "failed" || effStatus(v) === "cancelled" || expiredNow(v);
        return '<button class="vm-ver ' + (failed ? "failed" : "pending") + active + '" type="button" data-v-ver="' + esc(v.id) + '" aria-label="' + label + '">' +
          (failed ? "" : '<span class="vm-dots"><i></i><i></i><i></i></span>') + "<b>" + label + "</b></button>";
      }).join("") + "</div>"
      : "";
    const coldDate = video.storage_tier === "cold" ? coldDateLabel(video.cold_expires_at, false) : "";
    const coldSpec = video.storage_tier === "cold"
      ? (coldDate ? "存档 · 保留至 " + coldDate : "云端存档")
      : "";
    const specs = done
      ? [ratio, String(video.size || "").replace("x", "×"), seconds + " 秒", "MP4", coldSpec]
      : [ratio, seconds + " 秒", info.sub];
    const goLabel = gate.ok ? "继续改" : gate.label;
    const edit = done
      ? '<div class="edit-field vm-edit"><textarea id="vm-edit-input" aria-label="继续改" placeholder="想怎么改，比如：镜头拉远"></textarea></div>' +
        '<div class="vm-lb-actions"><button class="lb-btn primary" type="button" data-v-lb="edit-go"' + (gate.ok ? "" : " disabled") + ">" + esc(goLabel) + "</button>" +
        '<button class="lb-btn" type="button" data-v-lb="redo"' + (gate.ok ? "" : " disabled") + ">同款重做</button></div>"
      : expired
        ? (canRedo(video)
          ? '<div class="vm-lb-actions"><button class="lb-btn" type="button" data-v-lb="redo"' + (gate.ok ? "" : " disabled") + ">同款重做</button></div>"
          : "")
      : (st === "queued"
        ? '<div class="vm-lb-actions"><button class="lb-btn" type="button" data-v-lb="stop">停止</button></div>'
        : (info.action
          ? '<div class="vm-lb-actions"><button class="lb-btn" type="button" data-v-lb="recover">' + esc(info.action) + "</button></div>"
          : ""));
    return '<header class="lb-head"><h2>视频详情</h2><div class="lb-head-actions"><button class="lb-icon-btn" type="button" data-v-lb="close" aria-label="关闭">×</button></div></header>' +
      '<section class="lb-media-section"><div class="lb-media-head"><span class="lb-media-label">' + (multi ? "版本" : "原片") + '</span><div class="lb-media-dl-group">' + dl + "</div></div>" + versions + "</section>" +
      '<div class="lb-prompt-box"><div class="lb-prompt-head"><span>' + (multi ? "改动说明" : "提示词") +
      '</span><button class="lb-copy-inline" type="button" data-v-lb="copy">' + SVG.copyInline + "复制</button></div><p class=\"lb-prompt-text\">" + esc(video.prompt) + "</p></div>" +
      '<div class="lb-specs">' + specs.filter(Boolean).map(function (s) { return '<span class="lb-spec">' + esc(s) + "</span>"; }).join("") + "</div>" +
      '<div class="vm-lb-panel">' + edit + "</div>";
  }

  /* 面板内容没变就不动 DOM：轮询每 5 秒会来一次，重建会把「继续改」的光标和输入法组字打断 */
  function renderVideoInspector(inspector, video) {
    const html = videoInspectorHtml(video);
    if (html === UI.lb.html && inspector.firstChild) return;
    const previousInput = $("#vm-edit-input", inspector);
    /* 草稿只跟着同一条视频走；换到别的视频不带过去，也不再等上一条的组字 */
    const sameVideo = UI.lb.htmlId === video.id;
    if (previousInput && sameVideo && UI.lb.composing) { UI.lb.deferred = true; return; }
    const keep = previousInput && sameVideo ? previousInput : null;
    const draft = keep ? keep.value : "";
    const focused = !!keep && document.activeElement === keep;
    const selStart = keep ? keep.selectionStart : 0;
    const selEnd = keep ? keep.selectionEnd : 0;
    inspector.innerHTML = html;
    UI.lb.html = html;
    UI.lb.htmlId = video.id;
    UI.lb.deferred = false;
    if (!sameVideo) UI.lb.composing = false;
    const nextInput = $("#vm-edit-input", inspector);
    if (!nextInput) return;
    if (draft) nextInput.value = draft;
    if (focused) {
      nextInput.focus();
      try { nextInput.setSelectionRange(selStart, selEnd); } catch (error) { /* noop */ }
    }
  }

  function renderVideoLightbox() {
    const video = findVideo(UI.lb.id);
    if (!video) return;
    const st = effStatus(video);
    const expired = expiredNow(video);
    const done = st === "completed" && !expired;
    const wrap = $("#lb-video-wrap");
    const wait = $("#lb-wait");
    const inspector = $("#lb-video-inspector");
    if (wrap) wrap.hidden = !done;
    if (wait) wait.hidden = done;
    if (wait && expired) {
      wait.innerHTML = "<strong>视频已过期</strong>";
    } else if (wait && !done) {
      const info = describeCard(video, UI.channel, Date.now() / 1000);
      const timer = info.timer
        ? '<span class="live-timer" data-v-clock="' + esc(video.id) + '">' + clockText(info.startedAt, Date.now() / 1000) + "</span>"
        : (info.sub ? '<span class="live-timer">' + esc(info.sub) + "</span>" : "");
      wait.innerHTML = '<span class="vm-dots"><i></i><i></i><i></i></span><strong>' + esc(info.title) + "</strong>" + timer;
    }
    if (inspector) renderVideoInspector(inspector, video);
    const nav = navVideos();
    const multi = nav.length > 1 && done;
    const prev = $("#lb-prev"), next = $("#lb-next");
    if (prev) prev.hidden = !multi;
    if (next) next.hidden = !multi;
    if (done) playVideoSync(video);
    else stopVideoElement();
  }

  function playVideoSync(video) {
    const el = $("#lb-video");
    const wrap = $("#lb-video-wrap");
    const big = $("#lb-bigplay");
    if (!el) return;
    const urls = video.urls || {};
    const src = urls.preview || urls.video || "";
    if (!src) {
      if (big) big.hidden = false;
      return;
    }
    if (wrap) wrap.style.setProperty("--ar", String(AR[ratioOf(video)] || AR["16:9"]));
    const key = video.id + ":" + src;
    if (el.dataset.key === key) return;
    el.dataset.key = key;
    if (urls.thumbnail) el.setAttribute("poster", urls.thumbnail);
    else el.removeAttribute("poster");
    el.src = src;
    try { el.currentTime = 0; } catch (error) { /* noop */ }
    if (big) big.hidden = true;
    let played;
    try { played = el.play(); } catch (error) {
      played = null;
      if (big) big.hidden = false;
    }
    if (played && played.catch) {
      played.catch(function () { if (big) big.hidden = false; });
    }
  }

  async function onVideoError() {
    const id = UI.lb.id;
    if (!id) return;
    const video = findVideo(id);
    if (!video) return;
    const el = $("#lb-video");
    const big = $("#lb-bigplay");
    if (!UI.lb.reloaded) {
      UI.lb.reloaded = true;
      try {
        const fresh = await api.get(id);
        if (UI.lb.id !== id) return;
        upsertVideo(fresh);
        if (el) delete el.dataset.key;
        playVideoSync(fresh);
        return;
      } catch (error) {
        if (UI.lb.id !== id) return;
        if (error && (error.status === 503 || error.code === "cold_origin_offline")) {
          if (big) big.hidden = false;
          toast(errorText("cold_origin_offline", error.message));
          return;
        }
      }
    }
    if (video.storage_tier === "cold") {
      try {
        const urls = video.urls || {};
        const src = urls.preview || urls.video || "";
        if (src) {
          const probe = await fetch(src, { method: "HEAD", credentials: "same-origin", cache: "no-store" });
          if (probe.status === 503) {
            if (big) big.hidden = false;
            toast(ERROR_TEXT.cold_origin_offline);
            return;
          }
        }
      } catch (e) { /* ignore */ }
    }
    if (big) big.hidden = false;
    toast("视频加载失败，请稍后再试");
  }

  async function downloadOriginal(video) {
    try {
      const fresh = await api.get(video.id);
      upsertVideo(fresh);
      const url = signedDownloadUrl(fresh, location.origin);
      if (!url) { toast("原片地址暂时不可用"); return; }
      if (isWechat()) {
        if (UI.hooks && UI.hooks.copyText) await UI.hooks.copyText(url, "链接已复制，到浏览器里打开即可下载");
        return;
      }
      const response = await fetch(url, { method: "HEAD", credentials: "omit", cache: "no-store" });
      if (response.status === 429) { toast("有人正在下载原片，请稍后再试"); return; }
      if (response.status === 410) { toast("视频已过期"); return; }
      if (response.status === 503) { toast(ERROR_TEXT.cold_origin_offline); return; }
      if (!response.ok) { toast("下载失败，请稍后再试"); return; }
      const a = document.createElement("a");
      a.href = url;
      a.download = "bampiao-" + video.id + ".mp4";
      a.rel = "noopener";
      a.style.display = "none";
      document.body.appendChild(a);
      try { a.click(); } finally { a.remove(); }
      toast("开始下载原片");
    } catch (error) {
      toast(errorText(error && error.code, error && error.message));
    }
  }

  function onLightboxClick(event) {
    if (!UI.lb.id) return;
    const lb = $("#lightbox");
    if (event.target === lb) { closeVideoLightbox(); return; }
    const action = event.target.closest("[data-v-lb]");
    if (action) {
      const kind = action.dataset.vLb;
      const video = findVideo(UI.lb.id);
      if (kind === "close") { closeVideoLightbox(); return; }
      if (!video) return;
      if (kind === "dl") { downloadOriginal(video); return; }
      if (kind === "copy") { if (UI.hooks && UI.hooks.copyText) UI.hooks.copyText(video.prompt, "提示词已复制"); return; }
      if (kind === "redo") { resubmitVideo(video); return; }
      if (kind === "recover") { recoverVideo(video, describeCard(video, UI.channel, Date.now() / 1000).action); return; }
      if (kind === "stop") { cancelVideo(video.id, action); return; }
      if (kind === "edit-go") {
        const input = $("#vm-edit-input");
        const text = input ? input.value.trim() : "";
        if (!text) { if (input) input.focus(); toast("写一句想怎么改"); return; }
        action.disabled = true;
        remixVideo(video.id, text, Number(video.seconds) || 5).then(function (ok) {
          action.disabled = false;
          if (ok) {
            if (input) input.value = "";
            renderVideoLightbox();
          }
        });
        return;
      }
      return;
    }
    const ver = event.target.closest("[data-v-ver]");
    if (ver) {
      const target = findVideo(ver.dataset.vVer);
      if (!target) return;
      openVideoLightbox(target.id, true);
    }
  }

  function closeVideoLightbox() {
    leaveVideoLightbox();
    if (UI.hooks && UI.hooks.closeLightbox) UI.hooks.closeLightbox();
    renderVideoCards();
  }

  function stepVideo(delta) {
    if (!UI.lb.id) return false;
    const nav = navVideos();
    const idx = nav.findIndex(function (v) { return v.id === UI.lb.id; });
    if (idx < 0 || nav.length < 2) return true;
    const target = nav[(idx + delta + nav.length) % nav.length];
    openVideoLightbox(target.id, true);
    return true;
  }

  /* ---------- 生命周期 ---------- */
  function onAuth(me) {
    if (!videoAllowed(me, isEmbed())) { teardown(); return; }
    if (!UI.mounted) mountUI();
    UI.enabled = true;
  }

  function mountUI() {
    UI.epoch += 1;
    UI.embed = isEmbed();
    UI.mounted = true;
    UI.mode = "image";
    UI.source = (UI.hooks && UI.hooks.getSource ? UI.hooks.getSource() : UI.source) || "web";
    UI.videos = new Map();
    UI.fullLoaded = false;
    UI.lastFullAt = 0;
    UI.channel = null;
    UI.quota = null;
    UI.onlyVid = false;
    ensureDom();
    startClock();
    loadVideos({ limit: 100, source: UI.source }).then(function () { scheduleVideoPoll(); });
  }

  function setSource(source) {
    const next = source === "all" ? "all" : "web";
    if (UI.source === next && UI.fullLoaded) return;
    UI.source = next;
    if (!UI.mounted) return;
    UI.videos = new Map();
    UI.fullLoaded = false;
    renderVideoCards();
    if (UI.hooks) UI.hooks.rerenderTasks();
    loadVideos({ limit: 100, source: next }).then(function () { scheduleVideoPoll(); });
  }

  function teardown() {
    UI.epoch += 1;
    if (UI.pollTimer) { clearTimeout(UI.pollTimer); UI.pollTimer = null; }
    stopStatusTimer();
    if (UI.clockTimer) { clearInterval(UI.clockTimer); UI.clockTimer = null; }
    UI.enabled = false;
    UI.mode = "image";
    UI.videos = new Map();
    UI.quota = null;
    UI.channel = null;
    UI.fullLoaded = false;
    UI.onlyVid = false;
    UI.pending.clear();
    clearFirstFrame();
    if (UI.mounted) {
      $$("[data-video-id]").forEach(function (node) { node.remove(); });
      removeDom();
    }
  }

  function startClock() {
    if (UI.clockTimer) clearInterval(UI.clockTimer);
    UI.clockTimer = setInterval(function () {
      if (!UI.mounted || document.hidden) return;
      $$("[data-v-clock]").forEach(function (el) {
        const video = UI.videos.get(el.dataset.vClock);
        if (video) el.textContent = clockText(Number(video.started_at) || 0, Date.now() / 1000);
      });
    }, 1000);
  }

  function onMe() {
    if (!UI.mounted) return;
    if (UI.mode === "video") renderQuotaPill();
  }

  function onPromptInput() {
    if (!UI.mounted || UI.mode !== "video") return;
    const prompt = $("#prompt-input");
    const count = $("#char-count");
    if (prompt && count) count.textContent = String(prompt.value.trim().length);
  }

  function composerHasContent() {
    const prompt = $("#prompt-input");
    const ff = UI.ff;
    return Boolean((prompt && prompt.value.trim()) || ff.kind === "upload" || ff.kind === "ref");
  }

  function clearComposer() {
    const prompt = $("#prompt-input");
    if (prompt) prompt.value = "";
    clearFirstFrame();
    renderVideoControls();
    if (UI.hooks && UI.hooks.updatePromptTools) UI.hooks.updatePromptTools();
  }

  function afterTasksRender() {
    if (!UI.mounted) return;
    renderVideoCards();
  }

  function onGifFilter() {
    if (!UI.mounted) return;
    UI.onlyVid = false;
    renderVideoControls();
  }

  function resetFilters() {
    if (!UI.mounted) return;
    UI.onlyVid = false;
    renderVideoControls();
  }

  function onImageLightboxOpen() {
    if (!UI.mounted) return;
    if (UI.lb.id) leaveVideoLightbox();
    const make = $("#lb-make-video");
    if (make) make.hidden = false;
  }

  function onLightboxClosed() {
    if (!UI.mounted) return;
    if (UI.lb.id) leaveVideoLightbox();
    const make = $("#lb-make-video");
    if (make) make.hidden = true;
  }

  function handleNav(delta) {
    if (!UI.lb.id) return false;
    stepVideo(delta);
    return true;
  }

  function onKeydown(event) {
    if (!UI.mounted || !UI.lb.id) return;
    const tag = (event.target && event.target.tagName || "").toLowerCase();
    if (tag === "textarea" || tag === "input") return;
    if (event.key === "ArrowLeft") { event.preventDefault(); stepVideo(-1); }
    if (event.key === "ArrowRight") { event.preventDefault(); stepVideo(1); }
  }

  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("keydown", onKeydown);
  }

  function bindHooks(hooks) {
    UI.hooks = hooks || null;
  }

  return Object.assign({}, pure, {
    UI: UI,
    bindHooks: bindHooks,
    onAuth: onAuth,
    onMe: onMe,
    onPromptInput: onPromptInput,
    afterTasksRender: afterTasksRender,
    onGifFilter: onGifFilter,
    resetFilters: resetFilters,
    onImageLightboxOpen: onImageLightboxOpen,
    onLightboxClosed: onLightboxClosed,
    handleNav: handleNav,
    interceptSubmit: interceptSubmit,
    isMounted: function () { return !!UI.mounted; },
    isVideoMode: function () { return !!(UI.mounted && UI.mode === "video"); },
    composerHasContent: composerHasContent,
    clearComposer: clearComposer,
    acceptFrameFiles: acceptFrameFiles,
    isOnlyVideo: function () { return !!(UI.mounted && UI.onlyVid); },
    setSource: setSource,
    hasVisibleRows: hasVisibleRows,
    filterCounts: function () { return UI.mounted ? filterCounts() : null; },
    emptyText: function () { return UI.mounted ? emptyText() : ""; },
    teardown: teardown,
  });
});
