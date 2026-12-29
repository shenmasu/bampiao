/* ============================================================
   半瓢画室 · 生产前端脚本
   设计基准：design/bp-redesign-v3-prototype.html
   后端契约：/bp/me、/v1/tasks、/bp/feedback
   ============================================================ */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const VIDEO_UI = window.BampiaoVideo || null;
const ACTIVE_STATUSES = new Set(['queued', 'running']);
const PAGE_VERSION = $('meta[name="page-version"]')?.content || '__PAGE_VERSION__';
const LEGACY_ASSET_PROMPT_PREFIXES = [
  '16:9，自然柔光静物摄影：',
  '16:9，柔和晨光室内摄影：',
  '16:9，逆光剪影摄影：',
  '16:9，金色逆光摄影：',
  '16:9，电影级丁达尔光束：',
  '16:9，微距浅景深摄影：',
  '16:9，广角低机位建筑摄影：',
  '16:9，黄金时刻暖光静物摄影：',
  '16:9，长焦虚化摄影：',
  '16:9，冷青与玫瑰红双色轮廓光：',
];

/* 画风预设：真图缩略图来自 /bp/assets/style-N.jpg（生成自半瓢云端） */
const BASE_STYLE_PRESETS = [
  { id: '极简建筑摄影', name: '极简建筑', img: '/bp/assets/style-1.jpg' },
  { id: '35毫米胶片纪实', name: '胶片纪实', img: '/bp/assets/style-2.jpg' },
  { id: '现代水墨留白', name: '现代水墨', img: '/bp/assets/style-3.jpg' },
  { id: '磨砂立体质感', name: '磨砂立体', img: '/bp/assets/style-4.jpg' },
  { id: '杂志时尚大片', name: '杂志大片', img: '/bp/assets/style-5.jpg' },
  { id: '日系清透插画', name: '日系清透', img: '/bp/assets/style-6.jpg' },
  { id: '赛博霓虹夜景', name: '赛博光影', img: '/bp/assets/style-7.jpg' },
  { id: '新中式工笔水墨', name: '工笔水墨', img: '/bp/assets/style-8.jpg' },
  { id: '暮色自然写实', name: '暮色写实', img: '/bp/assets/style-9.jpg' },
];
let STYLE_PRESETS = BASE_STYLE_PRESETS.slice();
let VANE_STYLE_PRESETS = [];
const LIGHT_PRESETS = [
  { id: '自然柔光', name: '自然柔光', img: '/bp/assets/light-1.jpg', fallback: '/bp/assets/style-9.jpg' },
  { id: '逆光剪影', name: '逆光剪影', img: '/bp/assets/light-2.jpg', fallback: '/bp/assets/style-9.jpg' },
  { id: '电影级丁达尔光', name: '电影光束', img: '/bp/assets/light-3.jpg', fallback: '/bp/assets/style-1.jpg' },
  { id: '微距浅景深', name: '微距景深', img: '/bp/assets/light-4.jpg', fallback: '/bp/assets/style-3.jpg' },
  { id: '广角低机位', name: '广角仰拍', img: '/bp/assets/light-5.jpg', fallback: '/bp/assets/style-1.jpg' },
  { id: '黄金时刻暖光', name: '黄金时刻', img: '/bp/assets/light-6.jpg', fallback: '/bp/assets/style-9.jpg' },
  { id: '长焦虚化', name: '长焦虚化', img: '/bp/assets/light-7.jpg', fallback: '/bp/assets/style-2.jpg' },
  { id: '冷暖双色轮廓光', name: '双色轮廓', img: '/bp/assets/light-8.jpg', fallback: '/bp/assets/style-7.jpg' },
];
const GUEST_SAMPLE_INDICES = [0, 2, 4, 8, 12, 15, 17, 18];
const INSPIRATIONS = [
  { cat: '光影建筑', label: '几何斜阳', ratio: '16:9', text: '极简清水混凝土美术馆，午后斜阳穿透百叶窗在墙面投下几何光影，建筑摄影，主体偏右，无文字' },
  { cat: '光影建筑', label: '暮色庭院', ratio: '1:1', text: '石砌庭院与静止水池，橄榄树在夕照里投下长影，暖金暮色与清水混凝土，极简构图，无文字' },
  { cat: '光影建筑', label: '雨后天井', ratio: '2:3', text: '细雨中安静的白色天井，薄雾浮在石阶之上，清晨冷光穿过木格窗，克制建筑摄影，无文字' },
  { cat: '光影建筑', label: '天井光束', ratio: '3:4', text: '老宅天井里一束斜光穿过薄雾照亮石桌，深木与青灰石材，电影级丁达尔光，无文字' },
  { cat: '东方意境', label: '白狐竹影', ratio: '3:4', text: '雨后竹林里一只白狐回头望向远山，现代水墨，大面积宣纸留白，墨色通透，无文字' },
  { cat: '东方意境', label: '雨夜灯笼', ratio: '16:9', text: '青瓦飞檐下细雨成线，一盏暖黄纸灯笼映亮湿润石阶，冷青夜色与一点暖光，无文字' },
  { cat: '东方意境', label: '一叶木瓢', ratio: '1:1', text: '清晨湖面漂浮一叶木瓢，微波荡开细碎金光，远山只余淡墨，现代东方留白，无文字' },
  { cat: '东方意境', label: '茶烟竹帘', ratio: '4:3', text: '透明琉璃茶杯里茶烟袅袅，午后斜阳穿过竹帘形成柔光条纹，胶片纪实质感，无文字' },
  { cat: '商业静物', label: '琉璃净水', ratio: '3:4', text: '磨砂玻璃水瓶置于黑色玄武岩台面，冷白顶光穿过水纹形成焦散，高级商业静物，无文字' },
  { cat: '商业静物', label: '青瓷晨光', ratio: '1:1', text: '青瓷茶盏与一枝绿枝摆在亚麻布上，晨光侧照，柔和长影与细腻釉面，杂志静物，无文字' },
  { cat: '商业静物', label: '香水冷雾', ratio: '2:3', text: '透明香水瓶悬浮在冷雾中，青绿与玫瑰色轮廓光勾勒玻璃边缘，极简高级产品摄影，无文字' },
  { cat: '商业静物', label: '金属晨露', ratio: '16:9', text: '哑光银色器物与透明水珠放在深灰石面，清晨侧逆光，微距质感与克制反光，无文字' },
  { cat: '人物肖像', label: '窗边侧影', ratio: '3:4', text: '年轻女性坐在窗边侧身沉思，柔和自然窗光勾勒面部轮廓，中画幅胶片肖像，深色背景，无文字' },
  { cat: '人物肖像', label: '海边回眸', ratio: '9:16', text: '白衣女孩站在海边无人车站回头微笑，夏日微风与浅蓝晚霞，电影感人物摄影，无文字' },
  { cat: '人物肖像', label: '古城独行', ratio: '4:3', text: '黄昏古城青砖小路上独行的人，梧桐叶影落在肩头，暖色胶片纪实，背影构图，无文字' },
  { cat: '人物肖像', label: '雨夜霓虹', ratio: '9:16', text: '撑透明伞的人走过雨夜街道，青蓝霓虹倒映在湿润路面，电影感人物摄影，无文字' },
  { cat: '二次元插画', label: '竹影幻想', ratio: '3:4', text: '竹林深处的少女侧脸，漂浮的萤火与半透明丝带，清透水彩二次元插画，柔和光影，无文字' },
  { cat: '二次元插画', label: '云上木舟', ratio: '16:9', text: '漂浮在云海上的木质小船，远处风车与白鸟，温暖手绘动画感，层次丰富，无文字' },
  { cat: '二次元插画', label: '森林微光', ratio: '1:1', text: '苔藓与蕨叶围成的小小空间，发光的露珠和一只白猫，清新童话插画，柔和绿色，无文字' },
  { cat: '二次元插画', label: '琉璃房间', ratio: '1:1', text: '半透明玻璃与薄纱构成的清透房间，晨光折射成浅绿色光斑，3D 绘本感，无文字' },
  { cat: 'GIF 动效', label: '水墨涟漪', ratio: 'GIF', gif: true, text: '湖面一叶木瓢轻轻摇晃，水纹向外缓慢扩散，远山淡墨呼吸，循环 GIF 动图，无文字' },
  { cat: 'GIF 动效', label: '露珠滑落', ratio: 'GIF', gif: true, text: '晨光里荷叶上的露珠滑落，荡开一圈圈细微涟漪，绿色叶片微微摆动，循环 GIF 动图，无文字' },
  { cat: 'GIF 动效', label: '霓虹雨丝', ratio: 'GIF', gif: true, text: '雨夜街角霓虹轻轻闪烁，细密雨丝斜落，水面倒影缓慢晃动，循环 GIF 动图，无文字' },
  { cat: 'GIF 动效', label: '烛光浮尘', ratio: 'GIF', gif: true, text: '暗室里烛火轻晃，细小尘埃在暖光中漂浮，光晕缓慢呼吸，循环 GIF 动图，无文字' },
];
INSPIRATIONS.forEach((item, index) => {
  const assetName = `insp-${String(index + 1).padStart(2, '0')}`;
  item.img = `/bp/assets/${assetName}.jpg`;
  item.preview = `/bp/assets/${assetName}-preview.webp`;
  item.fallback = {
    '光影建筑': '/bp/assets/light-1.jpg',
    '东方意境': '/bp/assets/style-3.jpg',
    '商业静物': '/bp/assets/light-6.jpg',
    '人物肖像': '/bp/assets/style-5.jpg',
    '二次元插画': '/bp/assets/style-6.jpg',
    'GIF 动效': '/bp/assets/light-8.jpg',
  }[item.cat];
  item.style = {
    '光影建筑': '极简建筑摄影',
    '东方意境': '现代水墨留白',
    '商业静物': '磨砂立体质感',
    '人物肖像': '35毫米胶片纪实',
    '二次元插画': '日系清透插画',
    'GIF 动效': '现代水墨留白',
  }[item.cat];
});
const SIZE_TO_RATIO = {
  '1024x1024': '1:1', '960x1280': '3:4', '1280x960': '4:3',
  '1024x1792': '9:16', '1792x1024': '16:9', '1024x1536': '2:3', '1536x1024': '3:2',
};
const RATIO_TO_SIZE = Object.fromEntries(Object.entries(SIZE_TO_RATIO).map(([size, ratio]) => [ratio, size]));
const RATIOS = [
  { ratio: '1:1', size: '1024x1024', width: 20, height: 20 },
  { ratio: '3:4', size: '960x1280', width: 17, height: 22 },
  { ratio: '4:3', size: '1280x960', width: 22, height: 17 },
  { ratio: '9:16', size: '1024x1792', width: 14, height: 24 },
  { ratio: '16:9', size: '1792x1024', width: 24, height: 14 },
  { ratio: '2:3', size: '1024x1536', width: 16, height: 23 },
  { ratio: '3:2', size: '1536x1024', width: 23, height: 16 },
];
/* 上游可接受的标准档位（自定义尺寸按比例吸附到最接近的一档） */
const STANDARD_SIZES = [
  [1024, 1024], [960, 1280], [1280, 960], [1024, 1792], [1792, 1024], [1024, 1536], [1536, 1024],
];

let STATE = {
  invite: new URLSearchParams(location.search).get('invite') || '',
  size: '1024x1024',
  customMode: false,
  n: 1,
  gif: false,
  styles: new Set(),
  styleFamily: 'base',
  styleCategory: '全部',
  styleQuery: '',
  blocks: new Set(),
  refs: [],
  filter: 'all',
  onlyGif: false,
  view: 'masonry',
  search: '',
  tplOffset: 0,
  inspCat: '全部',
  libraryTab: 'insp',
  activeDrawer: null,
  gifSnapshot: null,
  keyVisible: false,
  favs: (() => {
    try {
      const saved = JSON.parse(localStorage.getItem('bp_favorites') || '[]');
      return Array.isArray(saved)
        ? saved.map(item => typeof item === 'string'
          ? { name: item.length > 12 ? item.slice(0, 12) + '…' : item, text: item }
          : item).filter(item => item && item.text)
        : [];
    }
    catch (e) { return []; }
  })(),
  tasks: [],
  me: null,
  remixSourceTaskId: null,
  hiddenTaskIds: (() => {
    try {
      const saved = JSON.parse(localStorage.getItem('bp_hidden_tasks') || '[]');
      return new Set(Array.isArray(saved) ? saved : []);
    } catch (e) {
      return new Set();
    }
  })(),
};
let KEY = '';
let AUTHENTICATED = false;
let NEXT_BEFORE = null;
let POLL_TIMER = null;
let QR_TIMER = null;
let QR_LINK = '';
let QR_STATE = '';
let QR_CALLBACK_ORIGIN = '';
let PHONE_TIMER = null;
let PHONE_SEND_SEQ = 0;
let PHONE_VERIFY_SEQ = 0;
let LOGIN_METHOD = '';
let IMAGE_CACHE = new Map();
let LAST_RENDER_SIG = '';
/* 图片懒加载：只拉进入视口附近的任务图，避免一次下载几十张原图 */
const REDUCED_MOTION = window.matchMedia('(prefers-reduced-motion: reduce)');
const PHONE_LOGIN_ENABLED = document.querySelector('meta[name="phone-login-enabled"]')?.content === '1';
const SELFHOST_MODE = document.querySelector('meta[name="selfhost-mode"]')?.content === '1';
const MOBILE_LOGIN = PHONE_LOGIN_ENABLED && window.matchMedia('(max-width: 720px)').matches;
const MOBILE_WECHAT_LOGIN = /MicroMessenger/i.test(navigator.userAgent)
  && /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent)
  && window.matchMedia('(max-width: 720px)').matches;
const MOBILE_MINI_WEB_LOGIN = !MOBILE_WECHAT_LOGIN && window.matchMedia('(max-width: 720px)').matches;
const IMG_OBSERVER = new IntersectionObserver(entries => {
  entries.forEach(entry => {
    if (!entry.isIntersecting) return;
    IMG_OBSERVER.unobserve(entry.target);
    const payload = entry.target.__bpImage;
    if (payload) loadTaskImage(payload.task, payload.image, entry.target);
  });
}, { rootMargin: '320px' });
let ACTIVE_LB = { task: null, index: 0, isRef: false };
let LIGHTBOX_LOAD_TOKEN = 0;
let LIGHTBOX_VIEW = { scale: 1, x: 0, y: 0, rotation: 0, flip: 1 };
const LIGHTBOX_POINTERS = new Map();
let LIGHTBOX_GESTURE = null;
let LIGHTBOX_MOVED = false;
let FEEDBACK_CONTEXT = {};
let FEEDBACK_ITEMS = [];
let FEEDBACK_SEQ = 0;
let FEEDBACK_LAST_FOCUS = null;
let FEEDBACK_SUBMITTING = false;

/* ---------------- 基础工具 ---------------- */
function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
}
function motionBehavior() { return REDUCED_MOTION.matches ? 'auto' : 'smooth'; }
function showToast(msg) {
  const t = $('#toast');
  if (!t) return;
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(window.__tt);
  window.__tt = setTimeout(() => t.classList.remove('show'), 2600);
}
function syncBodyLock() {
  const open = ['#feedback-modal', '#insp-modal', '#gzh-modal', '#qr-modal', '#welcome-modal'].some(selector => {
    const node = $(selector);
    return node && !node.hidden;
  }) || $('#lightbox').classList.contains('open');
  document.body.style.overflow = open ? 'hidden' : '';
}
function formatBytes(bytes) {
  const size = Math.max(0, Number(bytes) || 0);
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(size < 10 * 1024 ? 1 : 0)} KB`;
  return `${(size / 1024 / 1024).toFixed(size < 10 * 1024 * 1024 ? 1 : 0)} MB`;
}
function formatDuration(seconds) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  const m = Math.floor(total / 60), s = total % 60;
  return m ? `${m} 分 ${String(s).padStart(2, '0')} 秒` : `${s} 秒`;
}
function relativeTime(ts) {
  const sec = Math.max(0, Date.now() / 1000 - Number(ts || 0));
  if (sec < 60) return '刚刚';
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
  return `${Math.floor(sec / 86400)} 天前`;
}
function taskElapsed(t) {
  const start = Number(t.started_at || t.created_at || Date.now() / 1000);
  const end = Number(t.finished_at || Date.now() / 1000);
  return Math.max(0, end - start);
}
function authHeaders(extra = {}) { return KEY ? { Authorization: `Bearer ${KEY}`, ...extra } : { ...extra }; }
function errorMessage(payload, fallback) {
  if (payload && payload.error) {
    if (typeof payload.error === 'string') return payload.error;
    if (payload.error.message) return payload.error.message;
  }
  return (payload && payload.message) || fallback;
}
async function apiJson(path, { method = 'GET', body = null } = {}) {
  if (path.startsWith('/v1/tasks')) path = '/bp' + path;
  const headers = authHeaders();
  if (body !== null) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, { method, headers, body: body === null ? undefined : JSON.stringify(body) });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(errorMessage(payload, `请求失败（${response.status}）`));
    error.status = response.status;
    error.code = payload && payload.code;
    throw error;
  }
  return payload;
}
async function verifyKey(candidate) {
  const response = await fetch('/bp/me', { method: 'POST', headers: { Authorization: `Bearer ${candidate}` } });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(errorMessage(payload, '密钥无效或已停用'));
    error.status = response.status;
    throw error;
  }
  return payload;
}
async function sessionMe() {
  const response = await fetch('/bp/me', { method: 'POST', headers: KEY ? authHeaders() : {} });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(errorMessage(payload, '登录状态读取失败'));
    error.status = response.status;
    throw error;
  }
  return payload;
}
async function copyText(text, message = '已复制') {
  try { await navigator.clipboard.writeText(text); showToast(message); }
  catch (e) { showToast('浏览器没有允许复制，请手动选择文字'); }
}

/* ---------------- 登录 / 额度 ---------------- */
function updateMe(me, { notifyVideo = true } = {}) {
  STATE.me = me;
  const used = Number(me.used || 0), limit = Number(me.limit || 0);
  $('#quota-text').textContent = me.unlimited ? `${used} / 不限` : `${used} / ${limit}`;
  const fill = $('#quota-fill');
  fill.classList.toggle('unlimited', !!me.unlimited);
  const quotaPill = fill.closest('.quota-pill');
  if (quotaPill) quotaPill.classList.toggle('unlimited', !!me.unlimited);
  const percent = me.unlimited ? 100 : (limit > 0 ? Math.min(100, Math.max(0, used / limit * 100)) : 0);
  fill.style.transform = `scaleX(${Math.max(0, Math.min(1, percent / 100))})`;
  const current = Number(me.running || 0);
  const queued = Number(me.queued || 0);
  const unlimitedConc = !!me.concurrency_unlimited;
  const cap = Math.max(0, Number(me.concurrency || 0));
  $('#conc-label').textContent = `${current} / ${unlimitedConc ? '不限' : cap}`;
  $('#conc-q-tag').hidden = queued <= 0;
  $('#conc-q-tag').textContent = `排队 ${queued}`;
  $('#pool-cap-text').textContent = unlimitedConc ? '不限 · 全局调度' : `上限 ${cap}`;
  $('#ps-run').textContent = String(current);
  $('#ps-queue').textContent = String(queued);
  $('#ps-free').textContent = unlimitedConc ? '∞' : String(Math.max(0, cap - current));
  const visual = $('#pool-visual');
  if (!unlimitedConc && cap > 0 && cap <= 8) {
    visual.innerHTML = `<div class="pool-slots" style="grid-template-columns:repeat(${cap},1fr)">${Array.from(
      { length: cap },
      (_, i) => `<span class="pool-slot ${i < current ? 'active' : ''}"></span>`,
    ).join('')}</div>`;
  } else {
    const pct = unlimitedConc
      ? Math.min(92, Math.max(16, current * 14 + queued * 6))
      : (cap > 0 ? Math.min(100, Math.round(current / cap * 100)) : 0);
    visual.innerHTML = `<div class="pool-meter"><div class="pool-meter-fill" style="transform:scaleX(${Math.max(0, Math.min(1, pct / 100))})"></div></div>`;
  }
  document.body.classList.toggle('is-busy', current > 0);
  if (notifyVideo && VIDEO_UI) VIDEO_UI.onMe(me);
}
async function refreshMe(showError = false) {
  try { const me = await sessionMe(); updateMe(me); updateAuthUI(me); return me; }
  catch (error) {
    if (showError) showToast(error.message || '额度信息暂时读取失败');
    if (error.status === 401) await logout(false);
    return null;
  }
}
function enterApp() {
  $('#app').hidden = false;
  document.body.classList.remove('is-guest');
}
function updateAuthUI(me = null) {
  const user = me?.user || {};
  const group = me?.group || {};
  AUTHENTICATED = !!me?.authenticated;
  document.body.classList.toggle('is-authenticated', AUTHENTICATED);
  document.body.classList.toggle('is-guest', !AUTHENTICATED);
  $('#wx-login-btn').hidden = AUTHENTICATED;
  $('#user-chip').hidden = !AUTHENTICATED;
  $$('.auth-user').forEach(node => { node.hidden = !AUTHENTICATED; });
  $$('.auth-guest').forEach(node => { node.hidden = AUTHENTICATED; });
  $('#guest-showcase').hidden = AUTHENTICATED;
  const toolbar = document.querySelector('.toolbar');
  if (toolbar) toolbar.hidden = !AUTHENTICATED;
  if (AUTHENTICATED) {
    const nickname = user.nickname || me?.name || '竹林用户';
    $('#user-nickname').textContent = nickname;
    $('#user-group-badge').textContent = group.name || '免费';
    const avatar = $('#user-avatar');
    avatar.innerHTML = '';
    if (user.avatar) {
      const image = document.createElement('img');
      image.src = user.avatar;
      image.alt = '';
      avatar.appendChild(image);
    } else avatar.textContent = nickname.slice(0, 1) || '竹';
  }
  document.body.classList.remove('is-booting');
  if (VIDEO_UI) VIDEO_UI.onAuth(me);
}
function closeQrLogin() {
  clearTimeout(QR_TIMER); QR_TIMER = null;
  resetPhoneLoginState(true);
  $('#qr-modal').hidden = true;
  $('#wx-qr-frame').src = 'about:blank';
  syncBodyLock();
}

function embeddedWechatLoginUrl(value) {
  let url;
  try { url = new URL(value); } catch (e) { throw new Error('微信登录地址无效，请刷新后重试'); }
  if (url.origin !== 'https://open.weixin.qq.com' || url.pathname !== '/connect/qrconnect') {
    throw new Error('微信登录地址无效，请刷新后重试');
  }
  url.searchParams.set('login_type', 'jssdk');
  url.searchParams.set('self_redirect', 'true');
  return url.toString();
}

const AUTH_DRAFT_DB = 'bampiao-auth-draft';
const AUTH_DRAFT_STORE = 'draft';
const AUTH_DRAFT_KEY = 'pending-login';

function openAuthDraftDb() {
  return new Promise((resolve, reject) => {
    if (!window.indexedDB) return reject(new Error('indexeddb unavailable'));
    const request = indexedDB.open(AUTH_DRAFT_DB, 1);
    request.onupgradeneeded = () => {
      if (!request.result.objectStoreNames.contains(AUTH_DRAFT_STORE)) {
        request.result.createObjectStore(AUTH_DRAFT_STORE);
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error || new Error('draft db failed'));
  });
}

async function saveLoginDraft() {
  const draft = {
    prompt: $('#prompt-input').value,
    refs: STATE.refs.map(item => ({ ...item })),
    styles: Array.from(STATE.styles),
    blocks: Array.from(STATE.blocks),
    size: STATE.size,
    customMode: STATE.customMode,
    customWidth: Number($('#custom-w').value) || 1024,
    customHeight: Number($('#custom-h').value) || 1024,
    n: STATE.n,
    gif: STATE.gif,
    created_at: Date.now(),
  };
  try {
    const db = await openAuthDraftDb();
    await new Promise((resolve, reject) => {
      const tx = db.transaction(AUTH_DRAFT_STORE, 'readwrite');
      tx.objectStore(AUTH_DRAFT_STORE).put(draft, AUTH_DRAFT_KEY);
      tx.oncomplete = resolve;
      tx.onerror = () => reject(tx.error || new Error('draft save failed'));
    });
    db.close();
  } catch (e) {}
}

async function restoreLoginDraft() {
  try {
    const db = await openAuthDraftDb();
    const draft = await new Promise((resolve, reject) => {
      const tx = db.transaction(AUTH_DRAFT_STORE, 'readonly');
      const request = tx.objectStore(AUTH_DRAFT_STORE).get(AUTH_DRAFT_KEY);
      request.onsuccess = () => resolve(request.result || null);
      request.onerror = () => reject(request.error || new Error('draft read failed'));
    });
    await new Promise((resolve, reject) => {
      const tx = db.transaction(AUTH_DRAFT_STORE, 'readwrite');
      tx.objectStore(AUTH_DRAFT_STORE).delete(AUTH_DRAFT_KEY);
      tx.oncomplete = resolve;
      tx.onerror = () => reject(tx.error || new Error('draft delete failed'));
    });
    db.close();
    if (!draft || Date.now() - Number(draft.created_at || 0) > 30 * 60 * 1000) return false;
    $('#prompt-input').value = String(draft.prompt || '');
    STATE.refs = Array.isArray(draft.refs) ? draft.refs : [];
    STATE.styles = new Set((draft.styles || []).filter(id => STYLE_PRESETS.some(item => item.id === id) || String(id).startsWith('vane-')));
    const restoredStyle = STYLE_PRESETS.find(item => STATE.styles.has(item.id));
    STATE.styleFamily = restoredStyle?.family || 'base';
    STATE.styleCategory = '全部';
    STATE.styleQuery = '';
    STATE.blocks = new Set((draft.blocks || []).filter(id => LIGHT_PRESETS.some(item => item.id === id)));
    STATE.size = String(draft.size || '1024x1024');
    STATE.customMode = Boolean(draft.customMode);
    STATE.n = Math.max(1, Math.min(4, Number(draft.n) || 1));
    STATE.gif = Boolean(draft.gif);
    $('#custom-w').value = String(Number(draft.customWidth) || 1024);
    $('#custom-h').value = String(Number(draft.customHeight) || 1024);
    renderRefs();
    renderVisualPresets();
    syncControls();
    updatePromptTools();
    return true;
  } catch (e) {
    return false;
  }
}

function resetPhoneLoginState(clearFields = false) {
  PHONE_SEND_SEQ += 1;
  PHONE_VERIFY_SEQ += 1;
  clearInterval(PHONE_TIMER); PHONE_TIMER = null;
  const send = $('#phone-code-send');
  const submit = $('#phone-login-submit');
  if (send) { send.disabled = false; send.textContent = '获取验证码'; }
  if (submit) submit.disabled = false;
  if (clearFields) {
    if ($('#phone-input')) $('#phone-input').value = '';
    if ($('#phone-code-input')) $('#phone-code-input').value = '';
    if ($('#phone-login-status')) {
      $('#phone-login-status').textContent = '';
      $('#phone-login-status').classList.remove('is-error', 'is-success');
    }
  }
  if (clearFields && $('#local-login-status')) {
    $('#local-login-status').textContent = '';
    $('#local-login-status').classList.remove('is-error', 'is-success');
  }
}

async function startWechatLogin() {
  $('#qr-status').textContent = '正在生成二维码';
  $('#wx-qr-frame').src = 'about:blank';
  try {
    const response = await fetch('/bp/auth/qr/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ invite: STATE.invite || '' }),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok || !payload.qr_url) throw new Error(errorMessage(payload, '二维码暂时不可用'));
    QR_LINK = payload.qr_url;
    QR_STATE = String(payload.state || '');
    QR_CALLBACK_ORIGIN = String(payload.callback_origin || '');
    $('#wx-qr-frame').src = embeddedWechatLoginUrl(payload.qr_url);
    $('#qr-status').textContent = '等待扫码';
    pollQrLogin();
  } catch (error) {
    $('#qr-status').textContent = error.message || '二维码暂时不可用';
  }
}

function setLoginMethod(method) {
  const localMode = SELFHOST_MODE && method === 'local';
  const phoneMode = PHONE_LOGIN_ENABLED && method === 'phone';
  LOGIN_METHOD = localMode ? 'local' : (phoneMode ? 'phone' : 'wechat');
  $('#wechat-login-panel').hidden = phoneMode || localMode;
  $('#phone-login-panel').hidden = !phoneMode;
  $('#local-login-panel').hidden = !localMode;
  $('#qr-title').textContent = localMode ? '实例密钥登录' : (phoneMode ? '手机号登录' : '微信扫码登录');
  $('#login-method-toggle').hidden = SELFHOST_MODE || !PHONE_LOGIN_ENABLED;
  $('#login-method-toggle').textContent = phoneMode ? '微信扫码登录' : '手机号登录';
  resetPhoneLoginState(true);
  if (localMode) {
    clearTimeout(QR_TIMER); QR_TIMER = null;
    $('#wx-qr-frame').src = 'about:blank';
    $('#qr-status').textContent = '';
    setTimeout(() => $('#local-login-key').focus(), 30);
    return;
  }
  if (phoneMode) {
    clearTimeout(QR_TIMER); QR_TIMER = null;
    $('#wx-qr-frame').src = 'about:blank';
    $('#qr-status').textContent = '';
    $('#phone-input').focus();
    return;
  }
  startWechatLogin();
}

async function openQrLogin() {
  if (AUTHENTICATED) return;
  await saveLoginDraft();
  if (SELFHOST_MODE) {
    $('#qr-modal').hidden = false;
    syncBodyLock();
    setLoginMethod('local');
    return;
  }
  if (MOBILE_WECHAT_LOGIN) {
    const query = new URLSearchParams();
    if (STATE.invite) query.set('invite', STATE.invite);
    const queryText = query.toString();
    window.location.assign(`/bp/auth/wechat/mobile/start${queryText ? `?${queryText}` : ''}`);
    return;
  }
  if (MOBILE_MINI_WEB_LOGIN) {
    const query = new URLSearchParams();
    if (STATE.invite) query.set('invite', STATE.invite);
    const miniEnv = new URLSearchParams(location.search).get('mini_env');
    if (['release', 'trial', 'develop'].includes(miniEnv)) query.set('env', miniEnv);
    const queryText = query.toString();
    window.location.assign(`/bp/auth/mini/start${queryText ? `?${queryText}` : ''}`);
    return;
  }
  $('#qr-modal').hidden = false;
  syncBodyLock();
  setLoginMethod(MOBILE_LOGIN ? 'phone' : 'wechat');
}

async function verifyLocalLogin(event) {
  event.preventDefault();
  const key = $('#local-login-key').value.trim();
  const status = $('#local-login-status');
  const button = $('#local-login-submit');
  if (!key) {
    status.textContent = '请输入实例密钥';
    status.className = 'phone-login-status is-error';
    return;
  }
  button.disabled = true;
  status.textContent = '正在验证';
  status.className = 'phone-login-status';
  try {
    const response = await fetch('/bp/auth/local/login', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({key}),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok || !payload.ok) throw new Error(errorMessage(payload, '密钥无效或实例不可用'));
    status.textContent = '登录成功';
    status.className = 'phone-login-status is-success';
    window.location.reload();
  } catch (error) {
    status.textContent = error.message || '登录失败';
    status.className = 'phone-login-status is-error';
  } finally {
    button.disabled = false;
  }
}

function phoneDigits(value) {
  let digits = String(value || '').replace(/\D/g, '');
  if (digits.startsWith('86') && digits.length > 11) digits = digits.slice(2);
  return digits.slice(0, 11);
}

function startPhoneCountdown(seconds = 60) {
  clearInterval(PHONE_TIMER);
  let remaining = Math.max(0, Number(seconds) || 0);
  const button = $('#phone-code-send');
  const render = () => {
    button.disabled = remaining > 0;
    button.textContent = remaining > 0 ? `${remaining} 秒后重发` : '获取验证码';
  };
  render();
  if (!remaining) return;
  PHONE_TIMER = setInterval(() => {
    remaining -= 1;
    render();
    if (remaining <= 0) {
      clearInterval(PHONE_TIMER);
      PHONE_TIMER = null;
    }
  }, 1000);
}

async function sendPhoneCode() {
  const phone = phoneDigits($('#phone-input').value);
  $('#phone-input').value = phone;
  const status = $('#phone-login-status');
  if (!/^1[3-9]\d{9}$/.test(phone)) {
    status.textContent = '请输入有效手机号';
    status.className = 'phone-login-status is-error';
    $('#phone-input').focus();
    return false;
  }
  $('#phone-code-send').disabled = true;
  status.textContent = '正在发送';
  status.className = 'phone-login-status';
  const requestSeq = ++PHONE_SEND_SEQ;
  try {
    const response = await fetch('/bp/auth/phone/send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ phone }),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok || payload.ok === false) throw new Error(errorMessage(payload, '验证码发送失败'));
    if (requestSeq !== PHONE_SEND_SEQ || $('#qr-modal').hidden) return false;
    status.textContent = payload.delivery === 'manual' ? '验证码已生成，请向管理员获取' : '验证码已发送';
    status.className = 'phone-login-status is-success';
    startPhoneCountdown(payload.resend_after || 60);
    $('#phone-code-input').focus();
    return true;
  } catch (error) {
    if (requestSeq !== PHONE_SEND_SEQ) return false;
    status.textContent = error.message || '验证码发送失败';
    status.className = 'phone-login-status is-error';
    resetPhoneLoginState(false);
    return false;
  }
}

async function verifyPhoneLogin(event) {
  event.preventDefault();
  const phone = phoneDigits($('#phone-input').value);
  const code = String($('#phone-code-input').value || '').replace(/\D/g, '').slice(0, 6);
  $('#phone-code-input').value = code;
  const status = $('#phone-login-status');
  if (!/^1[3-9]\d{9}$/.test(phone) || !/^\d{6}$/.test(code)) {
    status.textContent = '请输入手机号和 6 位验证码';
    status.className = 'phone-login-status is-error';
    return;
  }
  const button = $('#phone-login-submit');
  button.disabled = true;
  status.textContent = '正在登录';
  status.className = 'phone-login-status';
  const requestSeq = ++PHONE_VERIFY_SEQ;
  try {
    const response = await fetch('/bp/auth/phone/verify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ phone, code, invite: STATE.invite || '' }),
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok || payload.status !== 'active') throw new Error(errorMessage(payload, '登录失败'));
    if (requestSeq !== PHONE_VERIFY_SEQ || $('#qr-modal').hidden) return;
    clearInterval(PHONE_TIMER); PHONE_TIMER = null;
    closeQrLogin();
    await finishLogin(payload);
  } catch (error) {
    if (requestSeq !== PHONE_VERIFY_SEQ) return;
    status.textContent = error.message || '登录失败';
    status.className = 'phone-login-status is-error';
    button.disabled = false;
  }
}
async function pollQrLogin() {
  clearTimeout(QR_TIMER);
  if ($('#qr-modal').hidden) return;
  try {
    const response = await fetch('/bp/auth/qr/poll', { cache: 'no-store' });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(errorMessage(payload, '登录状态读取失败'));
    if (payload.status === 'active') {
      closeQrLogin();
      await finishLogin(payload);
      return;
    }
    if (payload.status === 'expired') throw new Error('二维码已过期');
    $('#qr-status').textContent = payload.status === 'scanned' ? '已扫码，请在手机确认' : '等待扫码';
    QR_TIMER = setTimeout(pollQrLogin, 1800);
  } catch (error) {
    $('#qr-status').textContent = error.message || '二维码已过期';
  }
}
async function finishLogin(payload) {
  KEY = '';
  const me = await refreshMe(true);
  if (!me) return;
  enterApp();
  await loadTasks({ reset: true });
  await restoreLoginDraft();
  if (payload.is_new) showWelcome(me);
  else showToast(payload.upgraded ? '邀请权益已升级' : '已登录');
}
function showWelcome(me) {
  const user = me.user || {};
  const group = me.group || {};
  $('#welcome-name').textContent = user.nickname || me.name || '竹林用户';
  $('#welcome-group').textContent = group.name || '免费';
  $('#welcome-daily').textContent = me.unlimited ? '不限' : String(me.limit ?? 0);
  $('#welcome-concurrency').textContent = me.concurrency_unlimited ? '不限' : String(me.concurrency ?? 0);
  const avatar = $('#welcome-avatar');
  avatar.innerHTML = '';
  if (user.avatar) {
    const image = document.createElement('img'); image.src = user.avatar; image.alt = ''; avatar.appendChild(image);
  } else avatar.textContent = String(user.nickname || '竹').slice(0, 1);
  $('#welcome-modal').hidden = false;
  syncBodyLock();
}
async function logout(showMessage = true) {
  clearTimeout(POLL_TIMER); POLL_TIMER = null;
  clearTimeout(QR_TIMER); QR_TIMER = null;
  clearInterval(PHONE_TIMER); PHONE_TIMER = null;
  try { await fetch('/bp/auth/logout', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }); } catch (e) {}
  KEY = ''; STATE.tasks = []; NEXT_BEFORE = null; STATE.refs = [];
  STATE.remixSourceTaskId = null;
  AUTHENTICATED = false;
  LAST_RENDER_SIG = '';
  IMAGE_CACHE.forEach(url => URL.revokeObjectURL(url)); IMAGE_CACHE.clear();
  if ($('#feedback-modal') && !$('#feedback-modal').hidden) closeFeedback(true);
  $('#lightbox').classList.remove('open');
  $('#insp-modal').hidden = true;
  $('#gzh-modal').hidden = true;
  $('#qr-modal').hidden = true;
  $('#welcome-modal').hidden = true;
  $('#settings-menu').hidden = true;
  $('#settings-button').setAttribute('aria-expanded', 'false');
  syncBodyLock();
  resetFeedback();
  $('#app').hidden = false;
  resetComposer({ silent: true });
  $('#task-grid').innerHTML = ''; $('#ref-dock').querySelectorAll('.ref-thumb').forEach(n => n.remove());
  updateAuthUI(null);
  renderGuestExamples();
  renderTasks();
  if (showMessage) showToast('已退出画室');
}
async function enterAppData() {
  try { await refreshMe(true); await loadTasks({ reset: true }); }
  catch (error) {
    if (error.status === 401) return;
    $('#task-grid').innerHTML = `<div class="empty-art"><strong>任务暂时没有载入</strong><p style="color:var(--text-2)">${escapeHtml(error.message || '请稍后刷新页面')}</p></div>`;
  }
}

/* ---------------- 任务加载 / 渲染 ---------------- */
async function loadTasks({ reset = false, append = false, poll = false } = {}) {
  if (reset) { NEXT_BEFORE = null; if (!append) STATE.tasks = []; }
  let path = '/v1/tasks?limit=24';
  if (append && NEXT_BEFORE !== null) path += `&before=${encodeURIComponent(NEXT_BEFORE)}`;
  const data = await apiJson(path);
  const rows = data.data || [];
  if (append) {
    const known = new Set(STATE.tasks.map(t => t.task_id));
    STATE.tasks = STATE.tasks.concat(rows.filter(r => !known.has(r.task_id)));
    NEXT_BEFORE = data.next_before ?? null;
  } else if (poll) {
    const latest = new Map(rows.map(row => [row.task_id, row]));
    STATE.tasks = rows.concat(STATE.tasks.filter(row => !latest.has(row.task_id)));
  } else {
    STATE.tasks = rows;
    NEXT_BEFORE = data.next_before ?? null;
  }
  const more = $('#load-more');
  if (more) more.hidden = NEXT_BEFORE === null;
  renderTasks();
  schedulePolling();
}
function schedulePolling() {
  clearTimeout(POLL_TIMER); POLL_TIMER = null;
  if (STATE.tasks.some(t => ACTIVE_STATUSES.has(t.status))) {
    POLL_TIMER = setTimeout(async () => {
      try { await loadTasks({ poll: true }); await refreshMe(); }
      catch (error) { if (error.status !== 401) schedulePolling(); }
    }, 1500);
  }
}
function sortedTasks() {
  return visibleTasks().slice().sort((a, b) => {
    const aa = ACTIVE_STATUSES.has(a.status) ? 1 : 0, bb = ACTIVE_STATUSES.has(b.status) ? 1 : 0;
    if (aa !== bb) return bb - aa;
    return Number(b.created_at || 0) - Number(a.created_at || 0);
  });
}
function taskIsGif(t) {
  return t.format === 'gif' || t.size === 'gif' || (t.images || []).some(i => i.kind === 'gif');
}
function isInternalAssetTask(task) {
  const prompt = String(task.prompt || '').trimStart();
  return prompt.startsWith('[半瓢素材]')
    || LEGACY_ASSET_PROMPT_PREFIXES.some(prefix => prompt.startsWith(prefix));
}
function visibleTasks() {
  return STATE.tasks.filter(task => !STATE.hiddenTaskIds.has(task.task_id) && !isInternalAssetTask(task));
}
function persistHiddenTasks() {
  const ids = Array.from(STATE.hiddenTaskIds).slice(-200);
  localStorage.setItem('bp_hidden_tasks', JSON.stringify(ids));
}
function hideTask(taskId) {
  if (!taskId) return;
  STATE.hiddenTaskIds.add(taskId);
  persistHiddenTasks();
  LAST_RENDER_SIG = '';
}
function failureSummary(task) {
  if (task.status === 'cancelled') return '任务已停止，可以继续调整后重画。';
  const code = String(task.error_code || '').toUpperCase();
  const reason = String(task.reason || '');
  if (code === 'CONTENT_POLICY_VIOLATION' || task.action_required === 'revise_prompt') {
    return '提示词被内容安全策略拒绝，请修改提示词后重新发送；换账号或原样重试不会解决。';
  }
  if (reason && !/[A-Za-z]{4,}/.test(reason)) return reason;
  if (/SSL|BORINGSSL|CHATGPT\.COM|CONNECTION CLOSED|SSL_ERROR/i.test(reason + ' ' + code)) {
    return '云端连接暂时中断，请稍后重画。';
  }
  if (/TIMEOUT|TIMED OUT|超时/i.test(reason + ' ' + code)) {
    return '这次生成等待过久，可以稍后重画。';
  }
  if (/QUOTA|LIMIT|额度|上限|COOLDOWN/i.test(reason + ' ' + code)) {
    return '当前出图额度或并发已满，请稍后重画。';
  }
  if (/AUTH|LOGIN|登录|密钥/i.test(reason + ' ' + code)) {
    return '云端账号暂时不可用，请稍后重画。';
  }
  if (/NO_LANE|NO AVAILABLE|没有可用|无可用账号/i.test(reason + ' ' + code)) {
    return '当前没有可用的云端账号，请稍后重画。';
  }
  if (/CANCEL|停止|取消/i.test(reason + ' ' + code)) return '任务已停止，可以调整后重画。';
  return '这次没有生成成功，可以调整提示词后重画。';
}
function sizeToRatioLabel(size) {
  if (!size) return '1:1';
  if (SIZE_TO_RATIO[size]) return SIZE_TO_RATIO[size];
  const [w, h] = String(size).split('x').map(Number);
  if (!w || !h) return size;
  const gcd = (a, b) => b ? gcd(b, a % b) : a;
  const divisor = gcd(w, h);
  return `${w / divisor}:${h / divisor}`;
}
function taskSizeLabel(t) {
  if (taskIsGif(t)) return 'GIF';
  const first = (t.images || []).find(item => Number(item.width) > 0 && Number(item.height) > 0);
  if (first) return sizeToRatioLabel(`${first.width}x${first.height}`);
  return sizeToRatioLabel(t.size && t.size !== 'gif' ? t.size : '1024x1024');
}
async function hydrateTaskImage(task, image, holder) {
  const cacheKey = `thumb:${task.task_id}:${image.idx}`;
  const cached = IMAGE_CACHE.get(cacheKey);
  if (cached) { insertTaskImage(holder, cached); return; }
  holder.__bpImage = { task, image };
  IMG_OBSERVER.observe(holder);
}
function insertTaskImage(holder, url) {
  if (!holder.isConnected) return;
  const placeholder = holder.querySelector('.dots');
  if (placeholder) placeholder.remove();
  let img = holder.querySelector('img');
  if (!img) {
    img = document.createElement('img');
    img.alt = '生成作品';
    img.loading = 'lazy';
    holder.insertBefore(img, holder.firstChild);
  }
  img.classList.add('image-fading');
  img.onload = async () => {
    try { await img.decode(); } catch (e) {}
    requestAnimationFrame(() => img.classList.remove('image-fading'));
  };
  img.src = url;
}
async function loadTaskImage(task, image, holder) {
  const cacheKey = `thumb:${task.task_id}:${image.idx}`;
  let url = IMAGE_CACHE.get(cacheKey);
  if (!url) {
    try {
      const thumbUrl = `/bp/img/${encodeURIComponent(task.task_id)}/${image.idx}?thumb=1`;
      const response = await fetch(thumbUrl, { headers: authHeaders() });
      if (response.status === 410) { if (holder.isConnected) holder.innerHTML = expiredMarkup(); return; }
      if (!response.ok) throw new Error('图片读取失败');
      url = URL.createObjectURL(await response.blob());
      IMAGE_CACHE.set(cacheKey, url);
    } catch (e) {
      if (holder.isConnected) holder.innerHTML = '<div class="failed-stage" style="min-height:180px"><strong>图片暂时读取失败</strong><p>刷新页面后重试</p></div>';
      return;
    }
  }
  insertTaskImage(holder, url);
}
function expiredMarkup() {
  return '<div class="failed-stage" style="min-height:180px"><strong>图片已过期</strong><p>服务器保留 7 天，任务记录仍在</p></div>';
}
const SVG_MORE = '<svg width="14" height="14" viewBox="0 0 16 16" fill="currentColor"><circle cx="3" cy="8" r="1.4"/><circle cx="8" cy="8" r="1.4"/><circle cx="13" cy="8" r="1.4"/></svg>';
const SVG_REFRESH = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 7v5h-5"/><path d="M4 17v-5h5"/><path d="M6.1 8a7 7 0 0 1 11.7-1L20 9M4 15l2.2 2a7 7 0 0 0 11.7-1"/></svg>';
const SVG_COPY = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="8" y="8" width="11" height="11" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg>';
const SVG_STOP = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="2"/></svg>';

function renderFilterTabs() {
  const tasks = visibleTasks();
  const counts = {
    all: tasks.length,
    running: tasks.filter(t => ACTIVE_STATUSES.has(t.status)).length,
    done: tasks.filter(t => t.status === 'done').length,
    failed: tasks.filter(t => ['failed', 'cancelled'].includes(t.status)).length,
  };
  const videoCounts = VIDEO_UI && VIDEO_UI.filterCounts ? VIDEO_UI.filterCounts() : null;
  if (videoCounts) {
    counts.all += videoCounts.all;
    counts.running += videoCounts.running;
    counts.done += videoCounts.done;
    counts.failed += videoCounts.failed;
  }
  const defs = [['all', '全部'], ['running', '进行中'], ['done', '已完成'], ['failed', '失败']];
  $('#filter-tabs').innerHTML = defs.map(([key, label]) => `
    <button class="filter-tab ${STATE.filter === key ? 'active' : ''}" type="button" data-filter="${key}" aria-pressed="${STATE.filter === key}">
      ${key === 'running' && counts.running ? '<span class="live-dot"></span>' : ''}
      <span>${label}</span><span class="tab-cnt">${counts[key]}</span>
    </button>`).join('');
  $$('#filter-tabs .filter-tab').forEach(btn => {
    btn.onclick = () => { STATE.filter = btn.dataset.filter; renderTasks(); };
  });
}

function guestSamples() {
  return GUEST_SAMPLE_INDICES.map(index => INSPIRATIONS[index]).filter(Boolean);
}

function guestExamplesMarkup() {
  return guestSamples().map((item, index) => `<button class="demo-card" type="button" data-sample-index="${index}">
    <img src="${item.preview}" data-fallback="${item.fallback}" alt="${escapeHtml(item.label)}" loading="${index < 2 ? 'eager' : 'lazy'}" fetchpriority="${index < 2 ? 'high' : 'low'}" decoding="async" onerror="this.onerror=null;this.src=this.dataset.fallback">
    <span class="demo-overlay"><span class="demo-tag">${escapeHtml(item.ratio)}</span><span class="demo-prompt">${escapeHtml(item.text)}</span><span class="demo-try">画同款</span></span>
  </button>`).join('');
}

function bindGuestExamples(root) {
  $$('[data-sample-index]', root).forEach(button => {
    button.onclick = () => {
      const item = guestSamples()[Number(button.dataset.sampleIndex)];
      applyInspiration(item);
      if (!AUTHENTICATED) openQrLogin();
    };
  });
}

function renderGuestExamples() {
  const examples = $('#guest-examples');
  if (!examples) return;
  examples.innerHTML = guestExamplesMarkup();
  bindGuestExamples(examples);
}

function taskCardSignature(task) {
  return JSON.stringify([
    task.status, task.stage, task.queue_position, task.attempt_count,
    task.partial, task.completed_count, task.reason, task.finished_at,
    (task.images || []).map(image => [image.idx, image.expired, image.is_cleaned]),
  ]);
}

function renderTasks() {
  const grid = $('#task-grid');
  if (!grid) return;
  const videoReady = !!(VIDEO_UI && VIDEO_UI.isMounted && VIDEO_UI.isMounted());
  const onlyVideo = !!(videoReady && VIDEO_UI.isOnlyVideo && VIDEO_UI.isOnlyVideo());
  const videoCounts = videoReady && VIDEO_UI.filterCounts ? VIDEO_UI.filterCounts() : null;
  const sig = JSON.stringify([
    STATE.filter, STATE.onlyGif, STATE.search, STATE.view, onlyVideo, videoCounts,
    STATE.tasks.map(t => [t.task_id, t.status, t.stage, t.queue_position, t.attempt_count, t.partial, t.completed_count, t.reason, t.finished_at]),
  ]);
  if (sig === LAST_RENDER_SIG) {
    if (videoReady) VIDEO_UI.afterTasksRender();
    return;
  }
  LAST_RENDER_SIG = sig;
  grid.className = `task-grid view-${STATE.view}`;
  renderFilterTabs();
  if (!AUTHENTICATED) {
    grid.innerHTML = '';
    grid.hidden = true;
    renderGuestExamples();
    return;
  }
  grid.hidden = false;
  const rows = sortedTasks().filter(t => {
    if (onlyVideo) return false;
    if (STATE.filter === 'running' && !ACTIVE_STATUSES.has(t.status)) return false;
    if (STATE.filter === 'done' && t.status !== 'done') return false;
    if (STATE.filter === 'failed' && !['failed', 'cancelled'].includes(t.status)) return false;
    if (STATE.onlyGif && !taskIsGif(t)) return false;
    if (STATE.search && !String(t.prompt || '').toLowerCase().includes(STATE.search)) return false;
    return true;
  });
  if (!rows.length) {
    grid.innerHTML = '';
    if (videoReady && VIDEO_UI.hasVisibleRows && VIDEO_UI.hasVisibleRows()) {
      VIDEO_UI.afterTasksRender();
      return;
    }
    const videoEmpty = videoReady && VIDEO_UI.emptyText ? VIDEO_UI.emptyText() : '';
    const pristine = !videoEmpty && !STATE.search && STATE.filter === 'all' && !STATE.onlyGif;
    if (pristine && STATE.tasks.length === 0) {
      grid.innerHTML = `<div class="empty-gallery">
        <div class="showcase-head"><h2 class="showcase-title">灵感示例</h2></div>
        <div class="demo-grid">${guestExamplesMarkup()}</div>
      </div>`;
      bindGuestExamples(grid);
    } else {
      grid.innerHTML = `<div class="empty-art">
        <svg viewBox="0 0 180 120" fill="none" aria-hidden="true"><ellipse cx="90" cy="94" rx="54" ry="10" stroke="#34d399" stroke-opacity="0.4" stroke-width="1.5"/><path d="M56 64 C56 80, 92 80, 92 64 Z" fill="#10b981" fill-opacity="0.25" stroke="#34d399" stroke-width="2"/><path d="M90 64 L128 38" stroke="#e5e7eb" stroke-width="3" stroke-linecap="round"/></svg>
        <strong>${videoEmpty || (STATE.onlyGif ? '还没有 GIF 作品' : '这里还没有符合条件的画作')}</strong>
        <button class="tpl-btn" type="button" id="reset-filters">清除筛选</button>
      </div>`;
      $('#reset-filters').onclick = resetFilters;
    }
    return;
  }
  const existing = new Map(
    $$('[data-task-id]', grid).map(card => [card.dataset.taskId, card]),
  );
  if (!existing.size) grid.innerHTML = '';
  const wanted = new Set(rows.map(task => task.task_id));
  existing.forEach((card, id) => { if (!wanted.has(id)) card.remove(); });
  rows.forEach(task => {
    const signature = taskCardSignature(task);
    let card = existing.get(task.task_id);
    let needsHydration = false;
    if (!card || card.dataset.renderSignature !== signature) {
      const fresh = buildTaskCard(task);
      fresh.dataset.renderSignature = signature;
      if (card) card.replaceWith(fresh);
      card = fresh;
      needsHydration = true;
    }
    grid.appendChild(card);
    if (needsHydration) hydrateTaskCard(task, card);
  });
  if (videoReady) VIDEO_UI.afterTasksRender();
}

function buildTaskCard(t) {
  const active = ACTIVE_STATUSES.has(t.status);
  const card = document.createElement('article');
  card.className = `art-card ${t.status === 'running' ? 'running-card' : ''} ${['failed', 'cancelled'].includes(t.status) ? 'failed-card' : ''}`;
  card.dataset.taskId = t.task_id;

  const media = document.createElement('div');
  media.className = 'media-wrap';
  const images = t.images || [];
  if (active) {
    const queuedAhead = t.status === 'queued' ? Math.max(0, Number(t.queue_position || 1) - 1) : 0;
    const runningLabel = t.stage === 'retrying'
      ? `切换通道重试${t.attempt_count ? ` · 第 ${t.attempt_count} 次` : ''}`
      : t.stage === 'downloading' ? '正在取回图片' : '正在生成';
    const progress = t.status === 'running' ? `${Number(t.completed_count || 0)} / ${Number(t.n || 1)}` : '';
    if (images.length) {
      const visible = images.slice(0, 4);
      if (visible.length === 1) {
        media.dataset.imageIndex = '0';
        media.innerHTML = `<span class="dots" aria-hidden="true"><i></i><i></i><i></i></span><span class="badge-float">${progress}</span>`;
        media.onclick = () => openLightbox(t, 0);
      } else {
        media.innerHTML = `<div class="${visible.length >= 4 ? 'media-grid-4' : 'media-grid-2'}">${visible.map((image, index) =>
          image.expired || image.is_cleaned
            ? `<div class="media-cell expired-cell" data-image-index="${index}"></div>`
            : `<div class="media-cell" data-image-index="${index}"><span class="dots"><i></i><i></i><i></i></span></div>`,
        ).join('')}</div><span class="badge-float">${progress}</span>`;
        $$('.media-cell', media).forEach(cell => {
          if (!cell.classList.contains('expired-cell')) cell.onclick = () => openLightbox(t, Number(cell.dataset.imageIndex));
        });
      }
    } else {
      const uid = String(t.task_id || Math.random()).replace(/[^a-zA-Z0-9_-]/g, '');
      media.innerHTML = `<div class="ripple-stage">
        <div class="bp-state-wrap" aria-hidden="true">
          <span class="bp-state-halo"></span><span class="bp-state-halo r2"></span>
          <div class="bp-state-box">
            <svg class="brand-svg" viewBox="0 0 64 64" fill="none">
              <defs>
                <clipPath id="bp-run-${uid}"><path d="M10 31 A22 22 0 0 0 54 31 Z"/></clipPath>
                <linearGradient id="bp-rga-${uid}" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#34d399"/><stop offset="100%" stop-color="#059669"/></linearGradient>
                <linearGradient id="bp-rgb-${uid}" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#6ee7b7"/><stop offset="100%" stop-color="#10b981"/></linearGradient>
              </defs>
              <path d="M10 31 A22 22 0 0 0 54 31 Z" fill="var(--logo-bowl-base)"/>
              <g clip-path="url(#bp-run-${uid})">
                <g class="bp-state-level">
                  <g class="bp-state-wb" opacity="0.55"><path d="M-4 35 Q3 29.5 10 35 T24 35 T38 35 T52 35 T66 35 T80 35 L80 60 L-4 60 Z" fill="url(#bp-rgb-${uid})"/></g>
                  <g class="bp-state-wf">
                    <path d="M-4 37.5 Q3 32 10 37.5 T24 37.5 T38 37.5 T52 37.5 T66 37.5 T80 37.5 L80 60 L-4 60 Z" fill="url(#bp-rga-${uid})"/>
                    <path d="M-4 37.5 Q3 32 10 37.5 T24 37.5 T38 37.5 T52 37.5 T66 37.5 T80 37.5" stroke="var(--logo-wave-crest)" stroke-width="1.6" fill="none"/>
                  </g>
                </g>
              </g>
              <path d="M10 31 A22 22 0 0 0 54 31" stroke="var(--logo-bowl-rim)" stroke-width="1.4" fill="none"/>
              <path class="bp-state-leaf" d="M35 26 C36.5 14 45.5 9.5 54.5 11 C52 20.5 45.5 26 35 26 Z" fill="var(--logo-leaf)"/>
              <circle class="bp-state-dew" cx="20.5" cy="20" r="3.2" fill="var(--logo-dew)"/>
            </svg>
          </div>
        </div>
        <strong>${t.status === 'queued' ? `排队第 ${Number(t.queue_position || 1)} 位` : runningLabel}</strong>
        ${progress ? `<span>${progress}</span>` : ''}
        <span class="live-timer" data-live-clock="${escapeHtml(t.task_id)}">${t.status === 'queued' ? `前面 ${queuedAhead} 个` : '刚刚开始'}</span>
      </div>`;
    }
  } else if (['failed', 'cancelled'].includes(t.status)) {
    const uid = String(t.task_id || Math.random()).replace(/[^a-zA-Z0-9_-]/g, '');
    media.innerHTML = `<div class="failed-stage">
      <div class="bp-state-wrap" aria-hidden="true">
        <div class="bp-state-box is-fail">
          <svg class="brand-svg" viewBox="0 0 64 64" fill="none">
            <defs><clipPath id="bp-fail-${uid}"><path d="M10 31 A22 22 0 0 0 54 31 Z"/></clipPath></defs>
            <g class="bp-fail-tilt">
              <path d="M10 31 A22 22 0 0 0 54 31 Z" fill="var(--logo-fail-bowl)"/>
              <g clip-path="url(#bp-fail-${uid})">
                <path d="M8 45 Q20 43.5 32 45.5 T56 44.5 L56 60 L8 60 Z" fill="var(--logo-fail-wave)" opacity="0.88"/>
              </g>
              <path d="M10 31 A22 22 0 0 0 54 31" stroke="var(--logo-fail-rim)" stroke-width="1.4" fill="none"/>
            </g>
            <path class="bp-fail-leaf" d="M35 26 C36.5 14 45.5 9.5 54.5 11 C52 20.5 45.5 26 35 26 Z" fill="var(--logo-fail-leaf)"/>
            <g class="bp-fail-drop">
              <rect x="19" y="15.5" width="3" height="7.5" rx="1.5" fill="var(--logo-fail-wave)"/>
              <circle cx="20.5" cy="26" r="1.6" fill="var(--logo-fail-wave)"/>
            </g>
          </svg>
        </div>
      </div>
      <strong>${t.status === 'cancelled' ? '已停止' : '生成失败'}</strong>
      <p>${escapeHtml(failureSummary(t))}</p>
    </div>`;
  } else if (!images.length) {
    media.innerHTML = expiredMarkup();
  } else {
    const visible = images.slice(0, 4);
    if (visible.length === 1) {
      media.dataset.imageIndex = '0';
      media.innerHTML = '<span class="dots" aria-hidden="true"><i></i><i></i><i></i></span>';
      media.onclick = () => openLightbox(t, 0);
    } else {
      media.innerHTML = `<div class="${visible.length >= 4 ? 'media-grid-4' : 'media-grid-2'}">${visible.map((image, index) =>
        image.expired || image.is_cleaned
          ? `<div class="media-cell expired-cell" data-image-index="${index}"></div>`
          : `<div class="media-cell" data-image-index="${index}"><span class="dots"><i></i><i></i><i></i></span></div>`,
      ).join('')}</div>`;
      $$('.media-cell', media).forEach(cell => {
        if (!cell.classList.contains('expired-cell')) cell.onclick = () => openLightbox(t, Number(cell.dataset.imageIndex));
      });
    }

    const badge = document.createElement('span');
    badge.className = `badge-float ${taskIsGif(t) ? 'badge-gif' : ''}`;
    badge.textContent = taskIsGif(t)
      ? 'GIF'
      : `${taskSizeLabel(t)}${images.length > 1 ? ` · ${images.length} 张` : ''}`;
    media.appendChild(badge);

  }

  const body = document.createElement('div');
  body.className = 'card-body';
  const statusMeta = active
    ? (t.status === 'queued' ? `排队第 ${Number(t.queue_position || 1)} 位` : `生成中 ${Number(t.completed_count || 0)}/${Number(t.n || 1)}`)
    : (t.status === 'done'
      ? (t.partial ? `部分完成 ${Number(t.completed_count || 0)}/${Number(t.n || 1)}` : `用时 ${formatDuration(t.elapsed_seconds)}`)
      : (t.status === 'cancelled' ? '已停止' : '未完成'));
  const primary = active
    ? `<button class="icon-action danger" type="button" data-act="stop" title="停止任务" aria-label="停止任务">${SVG_STOP}</button>`
    : `<button class="icon-action" type="button" data-act="remix" title="同款重画" aria-label="同款重画">${SVG_REFRESH}</button><button class="icon-action" type="button" data-act="copy" title="复制提示词" aria-label="复制提示词">${SVG_COPY}</button>`;
  const availableImages = images.filter(image => !image.expired && !image.is_cleaned);
  const zipAction = t.status === 'done' && availableImages.length >= 2
    ? `<button type="button" data-menu="zip">下载全部 (${availableImages.length} 张)</button>`
    : '';
  body.innerHTML = `<p class="card-prompt" title="${escapeHtml(t.prompt)}">${escapeHtml(t.prompt)}</p>
    <div class="card-meta">
      <span>${statusMeta}</span>
      <div class="card-actions">${primary}<button class="more-icon-btn" type="button" title="更多操作" aria-label="更多操作">${SVG_MORE}</button>
        <div class="card-menu" hidden>
          <button type="button" class="menu-accent" data-menu="fb">反馈</button>
          ${zipAction}${images.length ? '<button type="button" data-menu="dl">下载原图</button><button type="button" data-menu="ref">设为参考图</button>' : ''}
        </div>
      </div>
    </div>`;
  card.appendChild(media);
  card.appendChild(body);

  card.querySelectorAll('[data-act]').forEach(btn => {
    btn.addEventListener('click', event => {
      event.stopPropagation();
      handleCardAction(t, btn.dataset.act);
    });
  });
  const menu = $('.card-menu', body);
  const more = $('.more-icon-btn', body);
  more.onclick = event => {
    event.stopPropagation();
    const willOpen = menu.hidden;
    $$('.card-menu').forEach(item => { item.hidden = true; });
    menu.hidden = !willOpen;
  };
  $$('[data-menu]', menu).forEach(btn => {
    btn.onclick = event => {
      event.stopPropagation();
      menu.hidden = true;
      handleCardAction(t, btn.dataset.menu);
    };
  });
  return card;
}

function hydrateTaskCard(task, card) {
  const media = card.querySelector('.media-wrap');
  const holders = [
    ...(media?.matches('[data-image-index]') ? [media] : []),
    ...$$('[data-image-index]', media),
  ];
  if (!holders.length) return;
  holders.forEach(holder => {
    const index = Number(holder.dataset.imageIndex);
    const image = (task.images || [])[index];
    if (!image) return;
    if (image.expired || image.is_cleaned || holder.classList.contains('expired-cell')) {
      holder.innerHTML = '<div class="failed-stage"><strong>图片已过期</strong></div>';
      return;
    }
    hydrateTaskImage(task, image, holder);
  });
}

async function loadTaskReferences(task) {
  if (!task?.task_id) return 0;
  let payload;
  try {
    payload = await apiJson(`/v1/tasks/${encodeURIComponent(task.task_id)}/refs`);
  } catch (error) {
    return 0;
  }
  const rows = (payload?.data || []).filter(row => !row.expired).slice(0, 6);
  let loaded = 0;
  for (const row of rows) {
    try {
      const refUrl = String(row.url || '').startsWith('/v1/tasks') ? '/bp' + row.url : row.url;
      const response = await fetch(refUrl, { headers: authHeaders() });
      if (!response.ok) continue;
      const dataUrl = await blobToDataUrl(await response.blob());
      if (await addRef(dataUrl, false, { originalTaskRef: task.task_id })) loaded += 1;
    } catch (error) { /* 单张参考图失败不阻塞重画 */ }
  }
  renderRefs();
  return loaded;
}

async function applyRemix(task, { count = null } = {}) {
  const replacesFailure = ['failed', 'cancelled'].includes(task.status);
  STATE.remixSourceTaskId = replacesFailure ? task.task_id : null;
  STATE.refs = [];
  STATE.styles.clear();
  STATE.blocks.clear();
  $('#prompt-input').value = task.prompt || '';
  const gif = taskIsGif(task);
  setGif(gif, { silent: true, snapshot: false });
  STATE.n = gif ? 1 : Math.max(1, Math.min(4, Number(count ?? task.n ?? 1)));
  if (!gif) {
    const size = task.size && task.size !== 'gif' ? task.size : '1024x1024';
    if (SIZE_TO_RATIO[size]) {
      STATE.customMode = false;
      STATE.size = size;
    } else {
      const [width, height] = String(size).split('x').map(Number);
      STATE.customMode = true;
      $('#custom-w').value = width || 1024;
      $('#custom-h').value = height || 1024;
      updateCustomSize();
    }
  }
  renderRefs();
  renderVisualPresets();
  syncControls();
  updatePromptTools();
  const restoredRefs = await loadTaskReferences(task);
  window.scrollTo({ top: 0, behavior: motionBehavior() });
  setTimeout(() => $('#prompt-input').focus(), 180);
  const scope = gif ? '' : (Number(count ?? task.n ?? 1) === 1 ? '当前这张' : '这批');
  const refText = restoredRefs ? `，已恢复 ${restoredRefs} 张原参考图` : '';
  showToast(replacesFailure ? '已恢复原条件，重新提交后旧失败任务会从画廊隐藏' : `已恢复提示词与原参数${scope ? '（' + scope + '）' : ''}${refText}`);
}

async function handleCardAction(t, act) {
  if (act === 'open') openLightbox(t, 0);
  if (act === 'ref') await useAsReference(t, 0);
  if (act === 'dl') await downloadTaskImage(t, 0);
  if (act === 'zip') await downloadTaskZip(t);
  if (act === 'remix') { await applyRemix(t); return; }
  if (act === 'copy') { await copyText(t.prompt, '提示词已复制'); return; }
  if (act === 'stop') { await cancelTask(t.task_id); return; }
  if (act === 'fb') openFeedback({ task_id: t.task_id, source: 'task', imageIndex: 0 });
}
async function cancelTask(taskId) {
  try {
    await apiJson(`/v1/tasks/${encodeURIComponent(taskId)}/cancel`, { method: 'POST' });
    showToast('已发送停止请求');
    await loadTasks({ reset: true }); await refreshMe();
  } catch (error) { showToast(error.message || '停止失败'); }
}
async function imageBlobUrl(task, index) {
  const img = (task.images || [])[index];
  if (!img) return '';
  const imageIdx = Number(img.idx ?? index);
  const key = `${task.task_id}:${imageIdx}`;
  if (IMAGE_CACHE.has(key)) return IMAGE_CACHE.get(key);
  const response = await fetch(`/bp/img/${encodeURIComponent(task.task_id)}/${imageIdx}`, { headers: authHeaders() });
  if (!response.ok) throw new Error(response.status === 410 ? '图片已过期（保留 7 天）' : '图片读取失败');
  const url = URL.createObjectURL(await response.blob());
  IMAGE_CACHE.set(key, url);
  return url;
}
async function downloadTaskImage(task, index) {
  try {
    const url = await imageBlobUrl(task, index);
    const a = document.createElement('a');
    a.href = url;
    a.download = `bampiao-${task.task_id}-${index}.${taskIsGif(task) ? 'gif' : 'png'}`;
    document.body.appendChild(a); a.click(); a.remove();
    showToast('已开始下载原图');
  } catch (error) { showToast(error.message || '下载失败'); }
}
async function downloadTaskZip(task) {
  try {
    const response = await fetch(`/bp/zip/${encodeURIComponent(task.task_id)}`, { headers: authHeaders() });
    if (!response.ok) {
      const payload = await response.json().catch(() => ({}));
      throw new Error(errorMessage(payload, response.status === 404 ? '没有可打包的图片' : '打包下载失败'));
    }
    const url = URL.createObjectURL(await response.blob());
    const a = document.createElement('a');
    a.href = url;
    a.download = `bampiao-${task.task_id}.zip`;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast('已开始下载全部图片');
  } catch (error) {
    showToast(error.message || '打包下载失败');
  }
}
async function useAsReference(task, index, { keepLightbox = false } = {}) {
  try {
    if (STATE.refs.some(ref => ref.taskId === task.task_id && Number(ref.imageIndex) === Number(index))) {
      if (keepLightbox) updateLightboxReferenceState();
      showToast('这张图已在参考图中');
      return true;
    }
    const url = await imageBlobUrl(task, index);
    const blob = await (await fetch(url)).blob();
    const dataUrl = await blobToDataUrl(blob);
    const added = await addRef(dataUrl, false, { taskId: task.task_id, imageIndex: Number(index) });
    if (!added) return false;
    if (keepLightbox) updateLightboxReferenceState();
    showToast('已加入参考图');
    return true;
  } catch (error) {
    showToast(error.message || '设为参考图失败');
    return false;
  }
}

/* ---------------- 灯箱 ---------------- */
function openLightbox(t, index = 0) {
  if (VIDEO_UI) VIDEO_UI.onImageLightboxOpen();
  ACTIVE_LB = { task: t, index, isRef: false };
  resetLightboxView();
  drawLightbox();
  $('#lightbox').classList.add('open');
  syncBodyLock();
}
function openRefLightbox(src, index = 0) {
  ACTIVE_LB = { task: null, index, isRef: true, refSrc: src };
  resetLightboxView();
  drawLightbox();
  $('#lightbox').classList.add('open');
  syncBodyLock();
}
function resetLightboxView() {
  LIGHTBOX_VIEW = { scale: 1, x: 0, y: 0, rotation: 0, flip: 1 };
  applyLightboxView();
}
function applyLightboxView() {
  const image = $('#lb-img');
  if (!image) return;
  const zoomed = LIGHTBOX_VIEW.scale > 1.01;
  image.classList.toggle('is-zoomed', zoomed);
  $('#lb-viewport').classList.toggle('is-zoomed', zoomed);
  image.style.transform = `translate3d(${LIGHTBOX_VIEW.x}px, ${LIGHTBOX_VIEW.y}px, 0) scale(${LIGHTBOX_VIEW.scale}) rotate(${LIGHTBOX_VIEW.rotation}deg) scaleX(${LIGHTBOX_VIEW.flip})`;
  $('#lb-zoom-label').textContent = `${Math.round(LIGHTBOX_VIEW.scale * 100)}%`;
}
function zoomLightbox(factor) {
  LIGHTBOX_VIEW.scale = Math.max(0.5, Math.min(5, LIGHTBOX_VIEW.scale * factor));
  applyLightboxView();
}
function rotateLightbox() {
  LIGHTBOX_VIEW.rotation = (LIGHTBOX_VIEW.rotation + 90) % 360;
  applyLightboxView();
}
function flipLightbox() {
  LIGHTBOX_VIEW.flip *= -1;
  applyLightboxView();
}

/* ---------------- 局部重绘 / 智能改图 ---------------- */
const INPAINT_TEMPLATES = {
  inpaint: '',
  erase: '移除选中区域的物体，用周围背景自然填补，保持画面其他部分不变，无残留痕迹。',
  repair: '修复选中区域的瑕疵、畸变或模糊，保持原有画风、构图与光影不变。',
  edit: '',
};
let INPAINT = null;
let INPAINT_SPACE = false;

function inpaintSource() {
  if (!ACTIVE_LB) return null;
  if (ACTIVE_LB.isRef) return { isRef: true, src: ACTIVE_LB.refSrc };
  const task = ACTIVE_LB.task;
  const image = (task?.images || [])[ACTIVE_LB.index];
  if (!task || !image || image.expired || image.is_cleaned) return null;
  return { isRef: false, task, image, index: ACTIVE_LB.index };
}

function loadInpaintImage(url) {
  return new Promise((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = () => reject(new Error('图片载入失败'));
    image.src = url;
  });
}

function inpaintApplyTransform() {
  if (!INPAINT) return;
  $('#inpaint-transform').style.transform =
    `translate3d(${INPAINT.x}px, ${INPAINT.y}px, 0) scale(${INPAINT.zoom})`;
  $('#inpaint-zoom-label').textContent = `${Math.round(INPAINT.zoom * 100)}%`;
  inpaintRefreshCursor();
}

function inpaintHideCursor() {
  $('#inpaint-cursor')?.classList.remove('is-visible', 'is-eraser');
  if (INPAINT?.cursor) INPAINT.cursor.visible = false;
}

function inpaintRefreshCursor() {
  const cursor = $('#inpaint-cursor');
  if (!INPAINT?.cursor || !cursor) return;
  const state = INPAINT.cursor;
  const toolAllowsCursor = INPAINT.tool === 'brush' || INPAINT.tool === 'eraser';
  if (!state.inside || state.pointerType === 'touch' || !toolAllowsCursor || INPAINT_SPACE) {
    inpaintHideCursor();
    return;
  }
  const canvas = $('#inpaint-mask-canvas');
  const canvasRect = canvas.getBoundingClientRect();
  const stageRect = $('#inpaint-stage').getBoundingClientRect();
  const diameter = Math.max(1,
    (Number($('#inpaint-brush-size').value) || INPAINT.brush) * canvasRect.width / Math.max(1, canvas.width));
  cursor.style.width = cursor.style.height = `${diameter}px`;
  cursor.style.left = `${state.clientX - stageRect.left}px`;
  cursor.style.top = `${state.clientY - stageRect.top}px`;
  cursor.classList.toggle('is-eraser', INPAINT.tool === 'eraser');
  cursor.classList.add('is-visible');
  state.visible = true;
}

function inpaintUpdateCursor(event) {
  if (!INPAINT || !event) return;
  const previous = INPAINT.cursor || {};
  INPAINT.cursor = {
    ...previous,
    clientX: event.clientX,
    clientY: event.clientY,
    pointerType: event.pointerType || previous.pointerType || 'mouse',
    inside: true,
  };
  inpaintRefreshCursor();
}

function inpaintPointerLeave(event) {
  if (!INPAINT) return;
  if (!INPAINT.cursor) INPAINT.cursor = {};
  INPAINT.cursor.inside = false;
  INPAINT.cursor.pointerType = event.pointerType || INPAINT.cursor.pointerType || 'mouse';
  inpaintHideCursor();
}

function inpaintUpdateHistory() {
  if (!INPAINT) return;
  $('#inpaint-undo').disabled = !INPAINT.paths.length;
  $('#inpaint-redo').disabled = !INPAINT.redo.length;
}

function inpaintDrawPath(ctx, path, scale = 1) {
  if (!path.points.length) return;
  ctx.save();
  ctx.globalCompositeOperation = path.erase ? 'destination-out' : 'source-over';
  ctx.strokeStyle = path.erase ? 'rgba(0,0,0,1)' : 'rgba(251,113,133,.92)';
  ctx.fillStyle = ctx.strokeStyle;
  ctx.lineWidth = path.width;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.beginPath();
  const first = path.points[0];
  ctx.moveTo(first.x, first.y);
  if (path.points.length === 1) {
    ctx.arc(first.x, first.y, Math.max(1, path.width / 2), 0, Math.PI * 2);
    ctx.fill();
  } else {
    for (let i = 1; i < path.points.length; i++) {
      ctx.lineTo(path.points[i].x, path.points[i].y);
    }
    ctx.stroke();
  }
  ctx.restore();
}

function inpaintRedraw() {
  if (!INPAINT) return;
  const canvas = $('#inpaint-mask-canvas');
  const ctx = canvas.getContext('2d');
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  INPAINT.paths.forEach(path => inpaintDrawPath(ctx, path));
  inpaintUpdateHistory();
  inpaintUpdateMaskStatus();
}

function inpaintPointFromEvent(event) {
  const canvas = $('#inpaint-mask-canvas');
  const rect = canvas.getBoundingClientRect();
  return {
    x: (event.clientX - rect.left) / Math.max(1, rect.width) * canvas.width,
    y: (event.clientY - rect.top) / Math.max(1, rect.height) * canvas.height,
  };
}

function inpaintMaskDataUrl() {
  const source = $('#inpaint-mask-canvas');
  const output = document.createElement('canvas');
  output.width = source.width;
  output.height = source.height;
  const ctx = output.getContext('2d');
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, output.width, output.height);
  ctx.strokeStyle = '#000000';
  ctx.fillStyle = '#000000';
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  for (const path of INPAINT?.paths || []) {
    if (path.erase) {
      ctx.strokeStyle = '#ffffff';
      ctx.fillStyle = '#ffffff';
    } else {
      ctx.strokeStyle = '#000000';
      ctx.fillStyle = '#000000';
    }
    ctx.lineWidth = path.width;
    ctx.beginPath();
    const first = path.points[0];
    if (!first) continue;
    ctx.moveTo(first.x, first.y);
    if (path.points.length === 1) {
      ctx.arc(first.x, first.y, Math.max(1, path.width / 2), 0, Math.PI * 2);
      ctx.fill();
    } else {
      for (let i = 1; i < path.points.length; i++) {
        ctx.lineTo(path.points[i].x, path.points[i].y);
      }
      ctx.stroke();
    }
  }
  return output.toDataURL('image/png');
}

function inpaintHasMark() {
  const canvas = $('#inpaint-mask-canvas');
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
  for (let i = 3; i < data.length; i += 4) {
    if (data[i] > 24) return true;
  }
  return false;
}

function inpaintUpdateMaskStatus() {
  if (!INPAINT) return;
  const marked = INPAINT.mode !== 'edit' && inpaintHasMark();
  $('#inpaint-mask-dot').classList.toggle('ready', marked);
  $('#inpaint-mask-status').textContent = INPAINT.mode === 'edit'
    ? '当前图片将作为参考图'
    : (marked ? '已选中局部区域' : '请涂抹要修改的区域');
}

function inpaintApplyMode(mode) {
  if (!INPAINT) return;
  INPAINT.mode = mode;
  document.querySelectorAll('[data-inpaint-mode]').forEach(button => {
    button.classList.toggle('active', button.dataset.inpaintMode === mode);
  });
  const smart = mode === 'edit';
  $('#inpaint-mode-seg').hidden = smart;
  $('.mask-status').hidden = smart;
  $('#inpaint-tools').classList.toggle('is-smart', smart);
  $('[data-inpaint-tool="brush"]').classList.toggle('active', !smart);
  $('[data-inpaint-tool="hand"]').classList.toggle('active', smart);
  INPAINT.tool = smart ? 'hand' : 'brush';
  $('#inpaint-mask-canvas').style.cursor = smart ? 'grab' : 'none';
  inpaintHideCursor();
  $('#lb-inpaint-title').textContent = smart ? '智能改图' : '局部重绘';
  $('#inpaint-submit').textContent = smart ? '提交改图' : '开始重绘';
  const prompt = $('#inpaint-prompt');
  if (!INPAINT.promptDirty) {
    prompt.value = INPAINT_TEMPLATES[mode] || '';
    inpaintUpdateCount();
  }
  inpaintUpdateMaskStatus();
}

function inpaintUpdateCount() {
  const prompt = $('#inpaint-prompt');
  if (!prompt) return;
  $('#inpaint-count').textContent = `${prompt.value.trim().length} 字`;
}

function inpaintRefit() {
  if (!INPAINT) return;
  const stage = $('#inpaint-stage');
  const canvas = $('#inpaint-mask-canvas');
  const maxW = Math.max(80, stage.clientWidth - 28);
  const maxH = Math.max(80, stage.clientHeight - 28);
  const fit = Math.min(maxW / canvas.width, maxH / canvas.height);
  const box = $('#inpaint-transform');
  box.style.width = `${Math.max(1, Math.round(canvas.width * fit))}px`;
  box.style.height = `${Math.max(1, Math.round(canvas.height * fit))}px`;
  inpaintRefreshCursor();
}

async function enterInpaintMode(mode = 'inpaint') {
  const source = inpaintSource();
  if (!source) {
    showToast('图片尚未载入或已过期');
    return;
  }
  let url = source.src;
  if (!source.isRef) {
    try {
      url = await imageBlobUrl(source.task, source.index);
    } catch (error) {
      showToast(error.message || '图片读取失败');
      return;
    }
  }
  let image;
  try {
    image = await loadInpaintImage(url);
  } catch (error) {
    showToast(error.message || '图片载入失败');
    return;
  }
  $('#lb-viewport').hidden = true;
  $('#lb-loading').hidden = true;
  $('#lb-tools').hidden = true;
  $('#lb-thumbs').hidden = true;
  $('#lb-prev').hidden = true;
  $('#lb-next').hidden = true;
  $('#lb-counter').hidden = true;
  $('#lb-media-section').hidden = true;
  $('.lb-prompt-box').hidden = true;
  $('.lb-specs').hidden = true;
  $('#lb-actions').hidden = true;
  $('.lb-head').hidden = true;
  $('#inpaint-stage').hidden = false;
  $('#inpaint-tools').hidden = false;
  $('#lb-inpaint-panel').hidden = false;
  $('#inpaint-image').src = url;
  const canvas = $('#inpaint-mask-canvas');
  canvas.width = image.naturalWidth;
  canvas.height = image.naturalHeight;
  const baseCanvas = document.createElement('canvas');
  baseCanvas.width = canvas.width;
  baseCanvas.height = canvas.height;
  baseCanvas.getContext('2d').drawImage(image, 0, 0);
  INPAINT = {
    source, url, natW: canvas.width, natH: canvas.height,
    paths: [], redo: [], current: null, tool: 'brush', brush: 28,
    zoom: 1, x: 0, y: 0, panning: null, pointers: new Map(),
    promptDirty: false, mode: 'inpaint',
    cursor: { clientX: 0, clientY: 0, pointerType: 'mouse', inside: false, visible: false },
    baseDataUrl: baseCanvas.toDataURL('image/png'),
  };
  inpaintApplyTransform();
  inpaintApplyMode(mode);
  inpaintRedraw();
  inpaintUpdateCount();
  $('#inpaint-prompt').placeholder = mode === 'edit'
    ? '描述要怎么改这张图'
    : '描述要修改的内容';
  inpaintRefit();
  if (!window.matchMedia('(max-width: 600px)').matches) {
    setTimeout(() => $('#inpaint-prompt').focus(), 120);
  }
}

function exitInpaintMode() {
  inpaintHideCursor();
  INPAINT = null;
  INPAINT_SPACE = false;
  $('#inpaint-stage').hidden = true;
  $('#inpaint-tools').hidden = true;
  $('#lb-inpaint-panel').hidden = true;
  $('#inpaint-stage').classList.remove('comparing', 'panning');
  $('#inpaint-mask-canvas').getContext('2d').clearRect(0, 0, 99999, 99999);
  $('#lb-viewport').hidden = false;
  $('#lb-tools').hidden = false;
  $('.lb-prompt-box').hidden = false;
  $('.lb-specs').hidden = false;
  $('.lb-head').hidden = false;
  drawLightbox();
}

function inpaintSetTool(tool) {
  if (!INPAINT) return;
  INPAINT.tool = tool;
  document.querySelectorAll('[data-inpaint-tool]').forEach(button => {
    button.classList.toggle('active', button.dataset.inpaintTool === tool);
  });
  const canvas = $('#inpaint-mask-canvas');
  canvas.style.cursor = tool === 'hand' ? 'grab' : 'none';
  inpaintRefreshCursor();
}

function inpaintFinishPath() {
  if (!INPAINT?.current) return;
  const path = INPAINT.current;
  INPAINT.current = null;
  if (path.points.length) {
    INPAINT.paths.push(path);
    INPAINT.redo = [];
  }
  inpaintUpdateHistory();
  inpaintUpdateMaskStatus();
}

function inpaintPointerDown(event) {
  if (!INPAINT) return;
  event.preventDefault();
  const canvas = $('#inpaint-mask-canvas');
  inpaintUpdateCursor(event);
  try { canvas.setPointerCapture(event.pointerId); } catch (error) { /* noop */ }
  INPAINT.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  if (INPAINT.pointers.size === 2) {
    INPAINT.current = null;
    inpaintRedraw();
    const points = Array.from(INPAINT.pointers.values());
    INPAINT.pinch = {
      distance: Math.hypot(points[0].x - points[1].x, points[0].y - points[1].y),
      zoom: INPAINT.zoom,
    };
    return;
  }
  const hand = INPAINT.tool === 'hand' || INPAINT_SPACE;
  if (hand) {
    INPAINT.panning = { x: event.clientX, y: event.clientY, baseX: INPAINT.x, baseY: INPAINT.y };
    $('#inpaint-stage').classList.add('panning');
    canvas.style.cursor = 'grabbing';
    return;
  }
  const point = inpaintPointFromEvent(event);
  INPAINT.current = {
    erase: INPAINT.tool === 'eraser',
    width: Number($('#inpaint-brush-size').value) || INPAINT.brush,
    points: [point],
  };
  const ctx = canvas.getContext('2d');
  inpaintDrawPath(ctx, INPAINT.current);
}

function inpaintPointerMove(event) {
  if (!INPAINT) return;
  event.preventDefault();
  inpaintUpdateCursor(event);
  if (INPAINT.pointers.has(event.pointerId)) {
    INPAINT.pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
  }
  if (INPAINT.pinch && INPAINT.pointers.size >= 2) {
    const points = Array.from(INPAINT.pointers.values());
    const distance = Math.max(1, Math.hypot(points[0].x - points[1].x, points[0].y - points[1].y));
    INPAINT.zoom = Math.max(1, Math.min(4, INPAINT.pinch.zoom * distance / Math.max(1, INPAINT.pinch.distance)));
    inpaintApplyTransform();
    return;
  }
  if (INPAINT.panning) {
    INPAINT.x = INPAINT.panning.baseX + event.clientX - INPAINT.panning.x;
    INPAINT.y = INPAINT.panning.baseY + event.clientY - INPAINT.panning.y;
    inpaintApplyTransform();
    return;
  }
  if (!INPAINT.current) return;
  const point = inpaintPointFromEvent(event);
  const previous = INPAINT.current.points[INPAINT.current.points.length - 1];
  INPAINT.current.points.push(point);
  const ctx = $('#inpaint-mask-canvas').getContext('2d');
  ctx.save();
  ctx.globalCompositeOperation = INPAINT.current.erase ? 'destination-out' : 'source-over';
  ctx.strokeStyle = INPAINT.current.erase ? 'rgba(0,0,0,1)' : 'rgba(251,113,133,.92)';
  ctx.lineWidth = INPAINT.current.width;
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.beginPath();
  ctx.moveTo(previous.x, previous.y);
  ctx.lineTo(point.x, point.y);
  ctx.stroke();
  ctx.restore();
}

function inpaintPointerUp(event) {
  if (!INPAINT) return;
  if (event.pointerType === 'touch') inpaintHideCursor();
  INPAINT.pointers.delete(event.pointerId);
  if (INPAINT.pointers.size < 2) INPAINT.pinch = null;
  if (INPAINT.panning) {
    INPAINT.panning = null;
    $('#inpaint-stage').classList.remove('panning');
    $('#inpaint-mask-canvas').style.cursor = 'grab';
    return;
  }
  inpaintFinishPath();
}

function inpaintUndo() {
  if (!INPAINT?.paths.length) return;
  INPAINT.redo.push(INPAINT.paths.pop());
  inpaintRedraw();
}

function inpaintRedoAction() {
  if (!INPAINT?.redo.length) return;
  INPAINT.paths.push(INPAINT.redo.pop());
  inpaintRedraw();
}

function inpaintClear() {
  if (!INPAINT) return;
  INPAINT.paths = [];
  INPAINT.redo = [];
  INPAINT.current = null;
  inpaintRedraw();
}

function inpaintZoom(factor) {
  if (!INPAINT) return;
  INPAINT.zoom = Math.max(1, Math.min(4, INPAINT.zoom * factor));
  if (INPAINT.zoom === 1) { INPAINT.x = 0; INPAINT.y = 0; }
  inpaintApplyTransform();
}

async function submitInpaint() {
  if (!INPAINT) return;
  const mode = INPAINT.mode;
  const prompt = $('#inpaint-prompt').value.trim() || INPAINT_TEMPLATES[mode];
  if (!prompt) { showToast('请描述要修改的内容'); return; }
  if (mode !== 'edit' && !inpaintHasMark()) { showToast('请先涂抹要修改的区域'); return; }
  const button = $('#inpaint-submit');
  button.disabled = true;
  try {
    const payload = {
      prompt,
      n: 1,
      ref_images: [INPAINT.baseDataUrl],
      edit_kind: mode,
    };
    if (mode !== 'edit') {
      payload.mask = inpaintMaskDataUrl();
      if (INPAINT.source.task?.size && INPAINT.source.task.size !== 'gif') {
        payload.size = INPAINT.source.task.size;
      }
    }
    if (INPAINT.source.task) payload.parent_task_id = INPAINT.source.task.task_id;
    const result = await apiJson('/v1/tasks', { method: 'POST', body: payload });
    closeLightbox();
    showToast(mode === 'edit' ? '智能改图任务已提交' : '局部重绘任务已提交');
    await loadTasks({ reset: true });
    await refreshMe();
    const card = document.querySelector(`[data-task-id="${result.task_id}"]`);
    if (card) card.scrollIntoView({ behavior: REDUCED_MOTION.matches ? 'auto' : 'smooth', block: 'center' });
  } catch (error) {
    showToast(error.message || '提交失败，请重试');
  } finally {
    button.disabled = false;
  }
}


function refreshLightboxGesture() {
  const points = Array.from(LIGHTBOX_POINTERS.values());
  if (!points.length) {
    LIGHTBOX_GESTURE = null;
    return;
  }
  if (points.length === 1) {
    LIGHTBOX_GESTURE = { type: 'drag', x: points[0].x, y: points[0].y };
    return;
  }
  const a = points[0], b = points[1];
  LIGHTBOX_GESTURE = {
    type: 'pinch',
    distance: Math.hypot(b.x - a.x, b.y - a.y),
    x: (a.x + b.x) / 2,
    y: (a.y + b.y) / 2,
  };
}
function setLightboxImageSource(url) {
  const holder = $('#lb-img');
  const loading = $('#lb-loading');
  const ring = $('.lb-loading-ring', loading);
  const token = ++LIGHTBOX_LOAD_TOKEN;
  holder.classList.add('loading');
  loading.hidden = false;
  ring.hidden = false;
  $('strong', loading).textContent = '正在载入';
  holder.onload = () => {
    if (token !== LIGHTBOX_LOAD_TOKEN) return;
    resetLightboxView();
    holder.classList.remove('loading');
    loading.hidden = true;
  };
  holder.onerror = () => {
    if (token !== LIGHTBOX_LOAD_TOKEN) return;
    holder.removeAttribute('src');
    ring.hidden = true;
    $('strong', loading).textContent = '图片载入失败';
  };
  holder.src = url;
}
function drawLightbox() {
  const { task, index, isRef } = ACTIVE_LB;
  $('#lb-more-menu').hidden = true;
  $('#lb-more-btn').setAttribute('aria-expanded', 'false');
  $('.lb-head').hidden = false;
  if (isRef) {
    setLightboxImageSource(ACTIVE_LB.refSrc);
    $('#lb-img').alt = '参考图预览';
    $('#lb-title').textContent = `参考图 ${index + 1}`;
    $('#lb-prompt').textContent = `参考图 #${index + 1}`;
    $('#lb-ratio').textContent = '参考图';
    $('#lb-px').textContent = '';
    $('#lb-time').textContent = '—';
    $('#lb-fmt').textContent = '原图';
    $('#lb-expire').textContent = '—';
    $('#lb-expire').removeAttribute('title');
    $('#lb-expire').removeAttribute('aria-label');
    $('#lb-media-section').hidden = true;
    $('#lb-copy-inline').hidden = true;
    $('#lb-more-btn').hidden = true;
    $('.lb-prompt-box').hidden = false;
    $('.lb-specs').hidden = false;
    $('#lb-inpaint-panel').hidden = true;
    $('#inpaint-stage').hidden = true;
    $('#inpaint-tools').hidden = true;
    $('#lb-actions').hidden = false;
    $('#lb-actions-row2').hidden = false;
    $('#lb-actions-row3').hidden = true;
    $('#lb-inpaint').hidden = false;
    $('#lb-smart-edit').hidden = false;
    $('#lb-thumbs').hidden = true;
    $('#lb-prev').hidden = true;
    $('#lb-next').hidden = true;
    $('#lb-counter').hidden = true;
    return;
  }
  if (!task) return;
  $('#lb-inpaint-panel').hidden = true;
  $('#inpaint-stage').hidden = true;
  $('#inpaint-tools').hidden = true;
  const imgs = task.images || [];
  const img = imgs[index];
  const multi = imgs.length > 1;
  const liveCount = imgs.filter(item => !item.expired && !item.is_cleaned).length;
  const holder = $('#lb-img');
  const loading = $('#lb-loading');
  holder.removeAttribute('src');
  holder.classList.add('loading');
  loading.hidden = false;
  $('strong', loading).textContent = '正在载入';
  const token = ++LIGHTBOX_LOAD_TOKEN;
  holder.alt = task.prompt || '大图预览';
  if (img) {
    imageBlobUrl(task, index).then(url => {
      if (token === LIGHTBOX_LOAD_TOKEN && ACTIVE_LB.task === task && ACTIVE_LB.index === index) {
        setLightboxImageSource(url);
      }
    }).catch(() => {
      if (token === LIGHTBOX_LOAD_TOKEN) $('strong', loading).textContent = '图片载入失败';
    });
  }
  $('#lb-title').textContent = taskIsGif(task) ? 'GIF 动图作品' : '作品详情';
  $('#lb-prompt').textContent = task.prompt || '';
  $('#lb-ratio').textContent = taskIsGif(task) ? '自适应' : taskSizeLabel(task);
  $('#lb-px').textContent = taskIsGif(task) ? '' : String(task.size || '').replace('x', '×');
  $('#lb-time').textContent = formatDuration(task.elapsed_seconds);
  $('#lb-fmt').textContent = taskIsGif(task) ? 'GIF' : 'PNG';
  const remainDays = img && img.expires_at ? Math.max(0, Math.ceil((Number(img.expires_at) - Date.now() / 1000) / 86400)) : 0;
  $('#lb-expire').textContent = img ? `剩余 ${remainDays} 天` : '—';
  const expireText = img ? `服务器为您保存 ${remainDays} 天，请及时下载` : '';
  if (expireText) $('#lb-expire').title = expireText;
  else $('#lb-expire').removeAttribute('title');
  if (expireText) $('#lb-expire').setAttribute('aria-label', expireText);
  else $('#lb-expire').removeAttribute('aria-label');
  const thumbs = $('#lb-thumbs');
  thumbs.innerHTML = '';
  if (multi) {
    imgs.forEach((it, i) => {
      const b = document.createElement('button');
      b.className = 'lb-thumb' + (i === index ? ' active' : '');
      b.type = 'button';
      b.innerHTML = '<span class="dots"><i></i><i></i><i></i></span>';
      b.onclick = () => { ACTIVE_LB.index = i; drawLightbox(); };
      thumbs.appendChild(b);
      imageBlobUrl(task, i).then(url => { const im = document.createElement('img'); im.src = url; im.alt = `第 ${i + 1} 张`; b.replaceChildren(im); }).catch(() => {});
    });
    thumbs.hidden = false;
  } else {
    thumbs.hidden = true;
  }
  $('#lb-media-section').hidden = false;
  $('.lb-prompt-box').hidden = false;
  $('.lb-specs').hidden = false;
  $('#lb-media-label').textContent = multi ? `第 ${index + 1} / ${imgs.length} 张` : '单图成品';
  $('#lb-download-label').textContent = multi ? '下载当前' : '下载原图';
  $('#lb-download').hidden = false;
  $('#lb-download-all').hidden = liveCount < 2;
  $('#lb-download-all-label').textContent = `全部 ${liveCount} 张`;
  $('#lb-copy-inline').hidden = false;
  $('#lb-more-btn').hidden = false;
  $('#lb-actions').hidden = false;
  $('#lb-actions-row2').hidden = taskIsGif(task);
  $('#lb-actions-row3').hidden = false;
  $('#lb-inpaint').hidden = taskIsGif(task);
  $('#lb-smart-edit').hidden = taskIsGif(task);
  $('#lb-use-ref').hidden = false;
  $('#lb-remix').hidden = false;
  $('#lb-remix').textContent = taskIsGif(task) ? '重画 GIF' : '同款重画';
  $('#lb-prev').hidden = !multi; $('#lb-next').hidden = !multi;
  $('#lb-counter').hidden = !multi;
  if (multi) $('#lb-counter').textContent = `${index + 1} / ${imgs.length}`;
  updateLightboxReferenceState();
}
function updateLightboxReferenceState() {
  const { task, index, isRef } = ACTIVE_LB;
  const button = $('#lb-use-ref');
  if (!button || isRef || !task) return;
  const added = STATE.refs.some(ref => ref.taskId === task.task_id && Number(ref.imageIndex) === Number(index));
  button.classList.toggle('is-added', added);
  button.textContent = added ? '✓ 已加参考图' : '设为参考图';
}
function closeLightbox() {
  if (INPAINT) exitInpaintMode();
  $('#lightbox').classList.remove('open');
  $('#lb-more-menu').hidden = true;
  $('#lb-more-btn').setAttribute('aria-expanded', 'false');
  LIGHTBOX_POINTERS.clear();
  LIGHTBOX_GESTURE = null;
  if (VIDEO_UI) VIDEO_UI.onLightboxClosed();
  syncBodyLock();
}

/* ---------------- 参考图 ---------------- */
function blobToDataUrl(blob) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(String(r.result));
    r.onerror = () => reject(new Error('图片读取失败'));
    r.readAsDataURL(blob);
  });
}
async function compressRef(file) {
  // 参考图统一压到长边 1536 / JPEG 0.86，控制请求体大小（后端 32MB 上限）
  if (/^image\/gif$/i.test(file.type || '')) return await blobToDataUrl(file);
  try {
    const bitmap = window.createImageBitmap ? await createImageBitmap(file) : await loadImageElement(file);
    const sw = bitmap.width || bitmap.naturalWidth, sh = bitmap.height || bitmap.naturalHeight;
    const scale = Math.min(1, 1536 / Math.max(sw, sh));
    const w = Math.max(1, Math.round(sw * scale)), h = Math.max(1, Math.round(sh * scale));
    const canvas = document.createElement('canvas');
    canvas.width = w; canvas.height = h;
    canvas.getContext('2d').drawImage(bitmap, 0, 0, w, h);
    if (bitmap.close) bitmap.close();
    const keepAlpha = /^image\/(png|webp)$/i.test(file.type || '');
    const blob = await new Promise(res => keepAlpha
      ? canvas.toBlob(res, 'image/png')
      : canvas.toBlob(res, 'image/jpeg', 0.86));
    if (blob && blob.size < file.size) return await blobToDataUrl(blob);
  } catch (e) { /* 压缩失败原样传 */ }
  return await blobToDataUrl(file);
}
function loadImageElement(file) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => { URL.revokeObjectURL(url); resolve(img); };
    img.onerror = () => { URL.revokeObjectURL(url); reject(new Error('图片无法读取')); };
    img.src = url;
  });
}
async function addRef(src, isSample = false, meta = {}) {
  if (STATE.refs.length >= 6) { showToast('最多支持 6 张参考图'); return false; }
  STATE.refs.push({ src, isSample, ...meta });
  renderRefs();
  return true;
}
async function addRefFiles(files) {
  const list = Array.from(files || []).filter(f => f && /^image\//.test(f.type || ''));
  const room = Math.max(0, 6 - STATE.refs.length);
  if (list.length > room) showToast(`最多 6 张参考图，已取前 ${room} 张`);
  for (const f of list.slice(0, room)) {
    const dataUrl = await compressRef(f);
    await addRef(dataUrl, false);
  }
}
function renderRefs() {
  const empty = $('#ref-pick');
  const grid = $('#ref-grid');
  const countEl = $('#ref-count');
  const clearBtn = $('#ref-clear');
  if (!empty || !grid || !countEl || !clearBtn) return;
  empty.hidden = STATE.refs.length > 0;
  grid.hidden = STATE.refs.length === 0;
  grid.innerHTML = '';
  STATE.refs.forEach((item, i) => {
    const div = document.createElement('div');
    div.className = 'ref-thumb';
    div.innerHTML = `<img src="${item.src}" alt="参考图 ${i + 1}">
      ${item.isSample ? '<span class="ref-tag">示例</span>' : ''}
      <div class="ref-tools">
        <button class="ref-tool-btn" type="button" data-op="left" title="前移">‹</button>
        <button class="ref-tool-btn del" type="button" data-op="del" title="移除">×</button>
      </div>`;
    div.querySelector('img').onclick = () => openRefLightbox(item.src, i);
    div.querySelector('[data-op="left"]').onclick = () => { if (i > 0) { [STATE.refs[i - 1], STATE.refs[i]] = [STATE.refs[i], STATE.refs[i - 1]]; renderRefs(); } };
    div.querySelector('[data-op="del"]').onclick = () => { STATE.refs.splice(i, 1); renderRefs(); };
    grid.appendChild(div);
  });
  if (STATE.refs.length > 0 && STATE.refs.length < 6) {
    const add = document.createElement('button');
    add.type = 'button';
    add.className = 'ref-add-tile';
    add.innerHTML = '<span aria-hidden="true">＋</span><span>添加</span>';
    add.onclick = () => $('#ref-file').click();
    grid.appendChild(add);
  }
  countEl.textContent = `${STATE.refs.length} / 6`;
  clearBtn.hidden = STATE.refs.length === 0;
  updatePromptTools();
}

/* ---------------- 灵感 / 常用 / 画风与光影 ---------------- */
function applyInspiration(item) {
  if (!item) return;
  STATE.remixSourceTaskId = null;
  $('#prompt-input').value = item.text;
  if (item.style) {
    STATE.styles.clear();
    STATE.styles.add(item.style);
  }
  if (item.gif) {
    setGif(true);
  } else if (item.ratio && RATIO_TO_SIZE[item.ratio]) {
    setGif(false);
    STATE.customMode = false;
    STATE.size = RATIO_TO_SIZE[item.ratio];
  }
  syncControls();
  updatePromptTools();
  $('#prompt-input').focus();
  showToast(`已填入「${item.label}」`);
}

function randomInspiration() {
  const pick = INSPIRATIONS[Math.floor(Math.random() * INSPIRATIONS.length)];
  applyInspiration(pick);
}

function renderPromptLibraryTabs() {
  $$('[data-library-tab]').forEach(button => {
    const active = button.dataset.libraryTab === STATE.libraryTab;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', String(active));
  });
  $('#lib-pane-insp').hidden = STATE.libraryTab !== 'insp';
  $('#lib-pane-fav').hidden = STATE.libraryTab !== 'fav';
}

function openInspirationModal(tab = STATE.libraryTab) {
  STATE.libraryTab = tab === 'fav' ? 'fav' : 'insp';
  const categories = ['全部', ...Array.from(new Set(INSPIRATIONS.map(item => item.cat)))];
  $('#insp-cats').innerHTML = categories.map(category =>
    `<button class="filter-tab ${STATE.inspCat === category ? 'active' : ''}" type="button" data-insp-cat="${escapeHtml(category)}">${escapeHtml(category)}</button>`,
  ).join('');
  $$('#insp-cats [data-insp-cat]').forEach(button => {
    button.onclick = () => { STATE.inspCat = button.dataset.inspCat; openInspirationModal(); };
  });
  const rows = STATE.inspCat === '全部' ? INSPIRATIONS : INSPIRATIONS.filter(item => item.cat === STATE.inspCat);
  $('#insp-grid').innerHTML = rows.map((item, index) => `
    <button class="insp-card" type="button" data-insp-index="${index}">
      <img class="insp-thumb" src="${item.img}" data-fallback="${item.fallback}" alt="${escapeHtml(item.label)}" loading="lazy" onerror="this.onerror=null;this.src=this.dataset.fallback">
      <span class="insp-card-body">
        <span class="insp-card-top"><strong>${escapeHtml(item.label)}</strong><span class="insp-badge">${escapeHtml(item.ratio)}</span></span>
        <p>${escapeHtml(item.text)}</p>
      </span>
    </button>`).join('');
  $$('#insp-grid [data-insp-index]').forEach(button => {
    button.onclick = () => {
      applyInspiration(rows[Number(button.dataset.inspIndex)]);
      closeInspirationModal();
      if (!AUTHENTICATED) openQrLogin();
    };
  });
  renderFavorites();
  renderPromptLibraryTabs();
  $('#insp-modal').hidden = false;
  syncBodyLock();
}
function closeInspirationModal() { $('#insp-modal').hidden = true; syncBodyLock(); }

function persistFavorites() {
  localStorage.setItem('bp_favorites', JSON.stringify(STATE.favs.slice(0, 20)));
}
function renderFavorites() {
  const count = $('#fav-tab-count');
  const list = $('#fav-list');
  if (!count || !list) return;
  count.textContent = String(STATE.favs.length);
  if (!STATE.favs.length) {
    list.innerHTML = '<div class="fav-empty">还没有常用提示词</div>';
    return;
  }
  list.innerHTML = STATE.favs.map((item, index) => `<div class="fav-item" data-fav-index="${index}"><span title="${escapeHtml(item.text)}">${escapeHtml(item.text)}</span><div class="footer-links"><button class="fav-remove" type="button" data-fav-remove="${index}" aria-label="删除常用提示词">×</button><button class="ghost-btn is-primary" type="button" data-fav-use="${index}">填入画板</button></div></div>`).join('');
  $$('[data-fav-use]', list).forEach(button => {
    button.onclick = () => {
      const item = STATE.favs[Number(button.dataset.favUse)];
      STATE.remixSourceTaskId = null;
      $('#prompt-input').value = item.text;
      closeInspirationModal();
      updatePromptTools();
      syncControls();
      $('#prompt-input').focus();
      showToast(`已填入常用「${item.name}」`);
      if (!AUTHENTICATED) openQrLogin();
    };
  });
  $$('[data-fav-remove]', list).forEach(button => {
    button.onclick = () => {
      STATE.favs.splice(Number(button.dataset.favRemove), 1);
      persistFavorites();
      renderFavorites();
    };
  });
}
function saveCurrentFavorite() {
  const text = $('#prompt-input').value.trim();
  if (!text) { showToast('请先输入提示词'); $('#prompt-input').focus(); return; }
  const name = text.length > 12 ? text.slice(0, 12) + '…' : text;
  STATE.favs = STATE.favs.filter(item => item.text !== text);
  STATE.favs.unshift({ name, text });
  persistFavorites();
  renderFavorites();
  showToast('已存入我的常用');
}

function renderVisualPresets() {
  const grid = $('#style-strip');
  const family = STATE.styleFamily || 'base';
  const query = String(STATE.styleQuery || '').trim().toLowerCase();
  const familyStyles = family === 'base'
    ? BASE_STYLE_PRESETS
    : VANE_STYLE_PRESETS.filter(style => style.family === family);
  const styles = familyStyles.filter(style => {
    if (STATE.styleCategory && STATE.styleCategory !== '全部' && style.category !== STATE.styleCategory) return false;
    if (!query) return true;
    return `${style.name} ${style.category || ''} ${style.id}`.toLowerCase().includes(query);
  });
  $$('[data-style-family]').forEach(button => {
    const selected = button.dataset.styleFamily === family;
    button.classList.toggle('is-selected', selected);
    button.setAttribute('aria-selected', String(selected));
  });
  const search = $('#style-search');
  const categories = $('#style-category-strip');
  if (search) search.hidden = family === 'base';
  if (categories) {
    categories.hidden = family === 'base';
    const values = ['全部', ...new Set(familyStyles.map(style => style.category).filter(Boolean))];
    categories.innerHTML = values.map(value => `<button class="style-category-chip ${STATE.styleCategory === value ? 'is-selected' : ''}" type="button" data-style-category="${escapeHtml(value)}" aria-pressed="${STATE.styleCategory === value}">${escapeHtml(value)}</button>`).join('');
    $$('#style-category-strip [data-style-category]').forEach(button => {
      button.onclick = () => { STATE.styleCategory = button.dataset.styleCategory; renderVisualPresets(); };
    });
  }
  grid.classList.toggle('is-vane', family !== 'base');
  grid.innerHTML = styles.map(style => `<button class="preset-card ${style.family ? `is-${escapeHtml(style.family)}` : ''} ${STATE.styles.has(style.id) ? 'is-selected' : ''}" type="button" data-style-id="${escapeHtml(style.id)}" aria-label="${escapeHtml(style.name)}" aria-pressed="${STATE.styles.has(style.id)}">
    <img src="${style.img}" alt="${escapeHtml(style.name)}" loading="lazy"><span class="preset-name">${escapeHtml(style.name)}</span><span class="preset-check">✓</span>
  </button>`).join('') || '<div class="preset-empty">没有匹配风格</div>';
  $('#light-strip').innerHTML = LIGHT_PRESETS.map(light => `<button class="preset-card ${STATE.blocks.has(light.id) ? 'is-selected' : ''}" type="button" data-light-id="${escapeHtml(light.id)}" aria-label="${escapeHtml(light.name)}" aria-pressed="${STATE.blocks.has(light.id)}">
    <img src="${light.img}" data-fallback="${light.fallback}" alt="${escapeHtml(light.name)}" loading="lazy" onerror="this.onerror=null;this.src=this.dataset.fallback"><span class="preset-name">${escapeHtml(light.name)}</span><span class="preset-check">✓</span>
  </button>`).join('');
  $$('#style-strip [data-style-id]').forEach(button => {
    button.onclick = () => {
      const id = button.dataset.styleId;
      const selected = STATE.styles.has(id);
      STATE.styles.clear();
      if (!selected) {
        STATE.styles.add(id);
        const style = STYLE_PRESETS.find(item => item.id === id);
        if (style?.gif) {
          setGif(true, { silent: true });
        } else if (style?.ratio && !STATE.gif) {
          STATE.customMode = false;
          STATE.size = RATIO_TO_SIZE[style.ratio] || STATE.size;
        }
      }
      renderVisualPresets();
      syncControls();
      if (!selected) setDrawer(null);
    };
  });
  $$('#light-strip [data-light-id]').forEach(button => {
    button.onclick = () => {
      const id = button.dataset.lightId;
      const selected = STATE.blocks.has(id);
      STATE.blocks.clear();
      if (!selected) STATE.blocks.add(id);
      renderVisualPresets();
      syncControls();
      if (!selected) setDrawer(null);
    };
  });
  $('#clear-style-btn').hidden = STATE.styles.size === 0;
  $('#clear-light-btn').hidden = STATE.blocks.size === 0;
  syncControlLabels();
}

async function loadVaneStyleCatalog() {
  try {
    const response = await fetch('/bp/assets/vane/styles.json', { cache: 'force-cache' });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const payload = await response.json();
    VANE_STYLE_PRESETS = (payload.styles || []).map(style => ({
      ...style,
      img: '/bp/assets/' + style.image,
    }));
    STYLE_PRESETS = [...BASE_STYLE_PRESETS, ...VANE_STYLE_PRESETS];
    const selected = Array.from(STATE.styles)[0];
    if (selected && !STYLE_PRESETS.some(style => style.id === selected)) STATE.styles.clear();
    renderVisualPresets();
  } catch (error) {
    console.warn('Vane style catalog unavailable', error);
  }
}

/* ---------------- 尺寸 / 张数 / GIF ---------------- */
const DRAWER_MAP = {
  style: ['#style-drawer', '#style-pill'],
  light: ['#light-drawer', '#light-pill'],
  ratio: ['#ratio-drawer', '#ratio-pill'],
  count: ['#count-drawer', '#count-pill'],
};
function setDrawer(name) {
  STATE.activeDrawer = name && DRAWER_MAP[name] ? name : null;
  Object.entries(DRAWER_MAP).forEach(([key, [panelSelector, pillSelector]]) => {
    const panel = $(panelSelector);
    const pill = $(pillSelector);
    const open = STATE.activeDrawer === key;
    if (panel) {
      panel.classList.toggle('is-open', open);
      panel.setAttribute('aria-hidden', String(!open));
      panel.inert = !open;
    }
    if (pill) {
      pill.classList.toggle('is-open', open);
      pill.setAttribute('aria-expanded', String(open));
    }
  });
}

function setCustomRatio(w, h) {
  $('#custom-w').value = w; $('#custom-h').value = h;
  STATE.customMode = true;
  updateCustomSize();
  syncControls();
  showToast(`已填入自定义尺寸 ${w}×${h}`);
}
function nearestStandard(w, h) {
  const ratio = w / h;
  let best = STANDARD_SIZES[0], bestScore = Infinity;
  for (const [sw, sh] of STANDARD_SIZES) {
    const score = Math.abs(Math.log(ratio) - Math.log(sw / sh));
    if (score < bestScore) { bestScore = score; best = [sw, sh]; }
  }
  return best;
}
function updateCustomSize() {
  const w = Math.max(256, Math.min(2048, Number($('#custom-w').value) || 1024));
  const h = Math.max(256, Math.min(2048, Number($('#custom-h').value) || 1024));
  const [sw, sh] = nearestStandard(w, h);
  STATE.customMode = true;
  STATE.size = `${sw}x${sh}`;
  $('#snap-badge').textContent = `匹配 ${sizeToRatioLabel(STATE.size)}`;
  syncControlLabels();
  updatePromptTools();
}

function renderRatioOptions() {
  const grid = $('#ratio-grid');
  if (!grid) return;
  grid.innerHTML = RATIOS.map(ratio => {
    const selected = !STATE.customMode && ratio.size === STATE.size;
    return `<button class="ratio-card ${selected ? 'is-selected' : ''}" type="button" data-ratio-value="${ratio.ratio}" aria-pressed="${selected}" ${STATE.gif ? 'disabled' : ''}>
      <span class="ratio-shape" style="width:${ratio.width}px;height:${ratio.height}px"></span><strong>${ratio.ratio}</strong>
    </button>`;
  }).join('');
  $$('#ratio-grid [data-ratio-value]').forEach(button => {
    button.onclick = () => {
      if (STATE.gif) return;
      const ratio = RATIOS.find(item => item.ratio === button.dataset.ratioValue);
      if (!ratio) return;
      STATE.customMode = false;
      STATE.size = ratio.size;
      syncControls();
      setDrawer(null);
    };
  });
}

function renderCountOptions() {
  const grid = $('#count-grid');
  if (!grid) return;
  grid.innerHTML = [1, 2, 3, 4].map(n => {
    const selected = STATE.n === n;
    return `<button class="count-card ${selected ? 'is-selected' : ''}" type="button" data-count-value="${n}" aria-pressed="${selected}" ${STATE.gif ? 'disabled' : ''}><span class="count-glyph g-${n}">${'<span></span>'.repeat(n)}</span><span>${n} 张</span></button>`;
  }).join('');
  $$('#count-grid [data-count-value]').forEach(button => {
    button.onclick = () => {
      if (STATE.gif) return;
      STATE.n = Number(button.dataset.countValue);
      syncControls();
      setDrawer(null);
    };
  });
}

function syncControlLabels() {
  const styleId = Array.from(STATE.styles)[0];
  const lightId = Array.from(STATE.blocks)[0];
  const style = STYLE_PRESETS.find(item => item.id === styleId);
  const light = LIGHT_PRESETS.find(item => item.id === lightId);
  $('#style-pill-text').textContent = style ? style.name : '画风';
  $('#light-pill-text').textContent = light ? light.name : '光影镜头';
  $('#style-pill-clear').hidden = !style;
  $('#light-pill-clear').hidden = !light;
  $('#ratio-pill-text').textContent = STATE.gif ? '方图' : (STATE.customMode ? '自定义' : sizeToRatioLabel(STATE.size));
  $('#count-pill-text').textContent = `${STATE.n} 张`;
  $('#style-pill').classList.toggle('is-selected', !!style);
  $('#light-pill').classList.toggle('is-selected', !!light);
  $('#ratio-pill').classList.toggle('is-selected', STATE.customMode || STATE.size !== '1024x1024' || STATE.gif);
  $('#count-pill').classList.toggle('is-selected', STATE.n !== 1 || STATE.gif);
  $('#ratio-pill').disabled = STATE.gif;
  $('#count-pill').disabled = STATE.gif;
}

function syncControls() {
  $('#gif-ratio-badge').hidden = !STATE.gif;
  $('#custom-ratio-bar').hidden = STATE.gif;
  $('#custom-w').disabled = STATE.gif;
  $('#custom-h').disabled = STATE.gif;
  $('#ratio-drawer-tag').textContent = STATE.gif ? 'GIF 锁定方图' : '单选';
  $('#count-lock-badge').textContent = STATE.gif ? 'GIF 锁定 1 张' : '最多 4 路并行';
  $('#gif-btn').classList.toggle('active', STATE.gif);
  $('#gif-btn').setAttribute('aria-pressed', String(STATE.gif));
  renderRatioOptions();
  renderCountOptions();
  syncControlLabels();
  updatePromptTools();
}

function setGif(on, { silent = false, snapshot = true } = {}) {
  const next = !!on;
  if (next && !STATE.gif && snapshot) {
    STATE.gifSnapshot = { size: STATE.size, customMode: STATE.customMode, n: STATE.n };
  }
  if (next) {
    STATE.size = '1024x1024';
    STATE.customMode = false;
    STATE.n = 1;
  } else if (STATE.gif && STATE.gifSnapshot) {
    STATE.size = STATE.gifSnapshot.size;
    STATE.customMode = STATE.gifSnapshot.customMode;
    STATE.n = STATE.gifSnapshot.n;
  }
  if (!next) STATE.gifSnapshot = null;
  STATE.gif = next;
  if (STATE.gif && ['ratio', 'count'].includes(STATE.activeDrawer)) setDrawer(null);
  syncControls();
  if (!silent) showToast(STATE.gif ? '已开启 GIF 动图' : '已切回静态图片');
}
function composerHasContent() {
  if (VIDEO_UI && VIDEO_UI.isVideoMode && VIDEO_UI.isVideoMode()) return VIDEO_UI.composerHasContent();
  return Boolean(
    $('#prompt-input').value.trim()
    || STATE.refs.length
    || STATE.styles.size
    || STATE.blocks.size
    || STATE.gif
    || STATE.n !== 1
    || STATE.size !== '1024x1024'
    || STATE.customMode
  );
}
function updatePromptTools() {
  const prompt = $('#prompt-input');
  if (!prompt) return;
  $('#char-count').textContent = `${prompt.value.trim().length} 字`;
  $('#clear-prompt-btn').hidden = !composerHasContent();
  if (VIDEO_UI) VIDEO_UI.onPromptInput();
}
function resetComposer({ silent = false } = {}) {
  $('#prompt-input').value = '';
  STATE.refs = [];
  STATE.styles.clear();
  STATE.blocks.clear();
  STATE.size = '1024x1024';
  STATE.customMode = false;
  STATE.n = 1;
  STATE.gif = false;
  STATE.gifSnapshot = null;
  STATE.remixSourceTaskId = null;
  $('#custom-w').value = '1024';
  $('#custom-h').value = '1024';
  setDrawer(null);
  renderRefs();
  renderVisualPresets();
  syncControls();
  if (!silent) showToast('创作条件已全部清空');
}

/* ---------------- 提交 ---------------- */
function spawnRipple(btn, e) {
  if (REDUCED_MOTION.matches) return;
  const rect = btn.getBoundingClientRect();
  const circle = document.createElement('span');
  const d = Math.max(rect.width, rect.height);
  circle.className = 'ripple';
  circle.style.width = circle.style.height = `${d}px`;
  circle.style.left = `${(e?.clientX ? e.clientX - rect.left : rect.width / 2) - d / 2}px`;
  circle.style.top = `${(e?.clientY ? e.clientY - rect.top : rect.height / 2) - d / 2}px`;
  btn.appendChild(circle);
  setTimeout(() => circle.remove(), 600);
}
async function submitPrompt(e) {
  const btn = $('#submit-btn');
  spawnRipple(btn, e);
  if (!AUTHENTICATED) { openQrLogin(); return; }
  if (VIDEO_UI && VIDEO_UI.interceptSubmit && VIDEO_UI.interceptSubmit()) return;
  const raw = $('#prompt-input').value.trim();
  if (!raw) {
    $('#prompt-input').focus();
    if (!REDUCED_MOTION.matches) {
      const pane = $('.composer-card');
      pane.classList.remove('form-shake');
      requestAnimationFrame(() => pane.classList.add('form-shake'));
      setTimeout(() => pane.classList.remove('form-shake'), 280);
    }
    return showToast('请先输入提示词');
  }
  const styleId = Array.from(STATE.styles)[0];
  const selectedStyle = STYLE_PRESETS.find(item => item.id === styleId);
  const userRefs = STATE.refs.map(r => r.src);
  const styleRefs = [];
  if (selectedStyle?.use_image_as_reference) {
    try {
      const response = await fetch(selectedStyle.img, { cache: 'force-cache' });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      styleRefs.push(await blobToDataUrl(await response.blob()));
    } catch (error) {
      return showToast('风格参考图加载失败，请刷新后重试');
    }
  }
  const refRole = styleRefs.length
    ? (userRefs.length
      ? `参考图顺序：前 ${userRefs.length} 张是内容参考，最后 1 张只作为画风、构图和版式参考；不要复刻最后一张里的主体与文字。`
      : '唯一一张参考图只作为画风、构图和版式参考；主体以提示词为准，不要复刻参考图里的主体与文字。')
    : '';
  const parts = [raw, selectedStyle?.prompt || styleId, ...Array.from(STATE.blocks), refRole].filter(Boolean);
  const prompt = parts.join('，');
  const replaceTaskId = STATE.remixSourceTaskId;
  const submittingGif = STATE.gif;
  const autoCoverSize = selectedStyle?.family === 'cover'
    && !STATE.gif
    && !STATE.customMode
    && STATE.size === RATIO_TO_SIZE['3:4'];
  if (STATE.customMode) updateCustomSize();
  btn.disabled = true;
  let data;
  try {
    const body = {
      prompt,
      n: STATE.gif ? 1 : STATE.n,
      ref_images: [...userRefs, ...styleRefs].length ? [...userRefs, ...styleRefs] : undefined,
    };
    if (STATE.gif) body.gif = true;
    else if (!autoCoverSize) body.size = STATE.size;
    data = await apiJson('/v1/tasks', { method: 'POST', body });
  } catch (error) {
    showToast(error.message || '提交失败，请重试');
    return;
  } finally {
    btn.disabled = false;
  }
  if (replaceTaskId) {
    hideTask(replaceTaskId);
    STATE.filter = 'all';
  }
  resetComposer({ silent: true });
  showToast(submittingGif ? 'GIF 任务已加入队列，输入条件已清空' : '已加入云端出图队列，输入条件已清空');
  try {
    await loadTasks({ reset: true });
    await refreshMe();
    const card = document.querySelector(`[data-task-id="${data.task_id}"]`);
    if (card) card.scrollIntoView({ behavior: REDUCED_MOTION.matches ? 'auto' : 'smooth', block: 'center' });
  } catch (error) {
    if (error.status !== 401) showToast('任务已提交，画作列表稍后刷新');
  }
}

/* ---------------- 反馈（沿用旧版实现） ---------------- */
function updateFeedbackCount() {
  $('#feedback-count').textContent = `${$('#feedback-message').value.length} / 2000`;
  $('#feedback-total').textContent = `${FEEDBACK_ITEMS.length} / 9`;
  const busy = FEEDBACK_ITEMS.some(i => i.status === 'compressing' || i.status === 'retrying');
  const blocked = FEEDBACK_ITEMS.some(i => i.status === 'error');
  $('#feedback-submit').disabled = FEEDBACK_SUBMITTING || busy || blocked;
}
function feedbackItemIsImage(item) {
  const type = String(item?.file?.type || '').toLowerCase();
  const name = String(item?.file?.name || '').toLowerCase();
  return type.startsWith('image/') || /\.(png|jpe?g|webp|gif)$/.test(name);
}
function renderFeedbackItems() {
  const gallery = $('#feedback-gallery');
  gallery.innerHTML = '';
  FEEDBACK_ITEMS.forEach((item, index) => {
    const card = document.createElement('article'); card.className = 'feedback-item';
    if (feedbackItemIsImage(item)) {
      const img = document.createElement('img'); img.src = item.previewUrl; img.alt = `???? ${index + 1}`; card.appendChild(img);
    } else {
      const preview = document.createElement('div'); preview.className = 'feedback-file-preview';
      const icon = document.createElement('span'); icon.className = 'feedback-file-icon';
      const ext = String(item.file.name || '').split('.').pop().slice(0, 4).toUpperCase() || 'FILE'; icon.textContent = ext;
      const name = document.createElement('span'); name.className = 'feedback-file-name'; name.textContent = item.file.name || '??';
      preview.appendChild(icon); preview.appendChild(name); card.appendChild(preview);
    }
    const state = document.createElement('div'); state.className = 'feedback-item-state';
    const label = document.createElement('span'); label.textContent = item.status === 'ready' ? '???' : (item.status === 'error' ? '????' : '???'); state.appendChild(label);
    if (item.status === 'error' && feedbackItemIsImage(item)) { const retry = document.createElement('button'); retry.type = 'button'; retry.className = 'feedback-retry'; retry.textContent = '??'; retry.onclick = () => processFeedbackItem(item, true); state.appendChild(retry); }
    card.appendChild(state);
    const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'feedback-remove'; remove.setAttribute('aria-label', `??? ${index + 1} ???`); remove.textContent = '?';
    remove.onclick = () => { if (item.previewUrl) URL.revokeObjectURL(item.previewUrl); FEEDBACK_ITEMS = FEEDBACK_ITEMS.filter(row => row !== item); renderFeedbackItems(); };
    card.appendChild(remove);
    gallery.appendChild(card);
  });
  updateFeedbackCount();
}
function loadFeedbackBitmap(file) {
  if (window.createImageBitmap) return createImageBitmap(file).catch(() => loadImageElement(file));
  return loadImageElement(file);
}
function canvasBlob(canvas, type, quality) { return new Promise(resolve => canvas.toBlob(resolve, type, quality)); }
async function encodeFeedback(file, maxSide, quality) {
  const source = await loadFeedbackBitmap(file);
  const sw = Number(source.width) || source.naturalWidth, sh = Number(source.height) || source.naturalHeight;
  if (!sw || !sh) throw new Error('图片尺寸无法读取');
  const scale = Math.min(1, maxSide / Math.max(sw, sh));
  const width = Math.max(1, Math.round(sw * scale)), height = Math.max(1, Math.round(sh * scale));
  const canvas = document.createElement('canvas'); canvas.width = width; canvas.height = height;
  const ctx = canvas.getContext('2d', { alpha: true });
  if (!ctx) throw new Error('浏览器无法压缩这张图片');
  ctx.drawImage(source, 0, 0, width, height);
  if (source.close) source.close();
  let blob = await canvasBlob(canvas, 'image/webp', quality), compression = 'WebP';
  if (!blob) { blob = await canvasBlob(canvas, 'image/jpeg', quality); compression = 'JPEG'; }
  if (!blob) throw new Error('浏览器无法压缩这张图片');
  return { blob, width, height, compression };
}
async function processFeedbackItem(item, forced = false) {
  item.status = 'compressing'; item.error = ''; renderFeedbackItems();
  try {
    if (!feedbackItemIsImage(item)) {
      item.blob = item.file; item.compression = '???';
    } else if (item.file.type === 'image/gif' || /\.gif$/i.test(item.file.name || '')) {
      item.blob = item.file; item.compression = 'GIF ??';
    } else if (!forced && item.file.size < 300 * 1024) {
      item.blob = item.file; item.compression = '?? 300KB???';
    } else {
      let encoded = await encodeFeedback(item.file, forced ? 1600 : 2048, forced ? 0.7 : 0.8);
      if (!forced && encoded.blob.size > 5 * 1024 * 1024) encoded = await encodeFeedback(item.file, 1600, 0.7);
      if (!forced && encoded.blob.size >= item.file.size) { item.blob = item.file; item.compression = '????'; }
      else { item.blob = encoded.blob; item.compression = encoded.compression; item.width = encoded.width; item.height = encoded.height; }
    }
  } catch (e) { item.blob = item.file; item.compression = '????????'; }
  const maxBytes = feedbackItemIsImage(item) ? 5 * 1024 * 1024 : 10 * 1024 * 1024;
  if (item.blob.size > maxBytes) { item.status = 'error'; item.error = feedbackItemIsImage(item) ? '??? 5MB???????' : '???? 10MB???????'; }
  else { item.status = 'ready'; item.error = ''; }
  renderFeedbackItems();
}
async function addFeedbackFiles(fileList, sourceKey = '') {
  const allowed = /\.(png|jpe?g|webp|gif|pdf|txt|log|md|csv|json|ya?ml|xml|zip|gz|docx|xlsx|pptx)$/i;
  const incoming = Array.from(fileList || []).filter(f => f && (allowed.test(f.name || '') || /^image\//.test(f.type || '')));
  const room = Math.max(0, 9 - FEEDBACK_ITEMS.length);
  if (incoming.length > room) showToast('?????? 9 ???');
  if (!incoming.length && fileList?.length) showToast('??????????????');
  for (const file of incoming.slice(0, room)) {
    const item = { id: ++FEEDBACK_SEQ, file, previewUrl: feedbackFileNameIsImage(file) ? URL.createObjectURL(file) : '', blob: null, compression: '', status: 'compressing', error: '', sourceKey };
    FEEDBACK_ITEMS.push(item); renderFeedbackItems(); await processFeedbackItem(item, false);
  }
}
function feedbackFileNameIsImage(file) {
  return String(file?.type || '').startsWith('image/') || /\.(png|jpe?g|webp|gif)$/i.test(String(file?.name || ''));
}
function clearFeedbackProgress() { $('#feedback-progress').hidden = true; $('#feedback-progress-fill').style.transform = 'scaleX(0)'; $('#feedback-progress-text').textContent = '准备中…'; }
function setFeedbackProgress(percent, text) { $('#feedback-progress').hidden = false; $('#feedback-progress-fill').style.transform = `scaleX(${Math.max(0, Math.min(100, percent)) / 100})`; $('#feedback-progress-text').textContent = text; }
function sendFeedbackRequest() {
  return new Promise((resolve, reject) => {
    const form = new FormData();
    form.append('message', $('#feedback-message').value.trim());
    form.append('contact', $('#feedback-contact').value.trim());
    form.append('context', JSON.stringify({
      task_id: FEEDBACK_CONTEXT.task_id || '',
      source: FEEDBACK_CONTEXT.source || 'topbar',
      page_version: PAGE_VERSION,
      timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || '',
      client_time: new Date().toISOString(),
      viewport: { width: window.innerWidth, height: window.innerHeight },
    }));
    form.append('image_meta', JSON.stringify(FEEDBACK_ITEMS.map(i => ({ original_bytes: i.file.size, compression: i.compression || '' }))));
    FEEDBACK_ITEMS.forEach(i => form.append('images', i.blob || i.file, i.file.name || 'feedback-image'));
    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/bp/feedback');
      if (KEY) xhr.setRequestHeader('Authorization', `Bearer ${KEY}`);
    xhr.timeout = 120000;
    xhr.upload.onprogress = ev => { if (ev.lengthComputable) setFeedbackProgress(Math.max(5, ev.loaded / ev.total * 92), `正在上传 ${Math.round(ev.loaded / ev.total * 100)}%`); };
    xhr.onload = () => {
      let payload = {};
      try { payload = JSON.parse(xhr.responseText || '{}'); } catch (e) {}
      if (xhr.status >= 200 && xhr.status < 300) resolve(payload);
      else { const err = new Error(errorMessage(payload, `反馈提交失败（${xhr.status}）`)); err.status = xhr.status; err.code = payload.code || ''; reject(err); }
    };
    xhr.onerror = () => reject(new Error('网络中断，反馈没有发出去'));
    xhr.ontimeout = () => reject(new Error('上传超时，请稍后重试'));
    xhr.send(form);
  });
}
async function submitFeedback(event) {
  event.preventDefault();
  if (FEEDBACK_SUBMITTING) return;
  const message = $('#feedback-message').value.trim();
  if (!message) { $('#feedback-error').textContent = '请先写下遇到的问题或建议'; $('#feedback-message').focus(); return; }
  if (FEEDBACK_ITEMS.some(i => i.status !== 'ready')) { showToast('还有附件正在处理或需要重试'); return; }
  FEEDBACK_SUBMITTING = true; $('#feedback-error').textContent = ''; updateFeedbackCount(); setFeedbackProgress(2, '准备上传…');
  try {
    try { await sendFeedbackRequest(); }
    catch (error) {
      if (error.status === 413 && FEEDBACK_ITEMS.some(i => feedbackItemIsImage(i) && i.blob === i.file && i.file.type !== 'image/gif')) {
        setFeedbackProgress(4, '图片偏大，正在进一步压缩…');
        for (const item of FEEDBACK_ITEMS) await processFeedbackItem(item, true);
        if (FEEDBACK_ITEMS.some(i => i.status !== 'ready')) throw error;
        await sendFeedbackRequest();
      } else throw error;
    }
    setFeedbackProgress(100, '已发送');
    FEEDBACK_SUBMITTING = false; updateFeedbackCount();
    showToast('反馈已收到，谢谢');
    resetFeedback(); closeFeedback(true);
  } catch (error) {
    $('#feedback-error').textContent = error.message || '反馈提交失败，请稍后重试';
    clearFeedbackProgress(); FEEDBACK_SUBMITTING = false; updateFeedbackCount();
  }
}
function resetFeedback() {
  FEEDBACK_ITEMS.forEach(i => { if (i.previewUrl) URL.revokeObjectURL(i.previewUrl); });
  FEEDBACK_ITEMS = [];
  if ($('#feedback-form')) $('#feedback-form').reset();
  renderFeedbackItems(); clearFeedbackProgress();
  if ($('#feedback-error')) $('#feedback-error').textContent = '';
}
async function taskImageFile(task, index = 0) {
  const url = await imageBlobUrl(task, index);
  if (!url) throw new Error('任务图片不存在');
  const blob = await (await fetch(url)).blob();
  const ext = taskIsGif(task) ? 'gif' : 'png';
  return new File([blob], `task-${task.task_id}-${index + 1}.${ext}`, { type: blob.type || (ext === 'gif' ? 'image/gif' : 'image/png') });
}
async function openFeedback(context = {}) {
  if (!AUTHENTICATED) { openQrLogin(); return; }
  FEEDBACK_CONTEXT = { ...context };
  FEEDBACK_LAST_FOCUS = document.activeElement;
  const task = STATE.tasks.find(item => item.task_id === FEEDBACK_CONTEXT.task_id);
  const chip = $('#feedback-task-chip');
  if (task) {
    chip.hidden = false;
    chip.textContent = `关联任务 · ${taskIsGif(task) ? 'GIF' : taskSizeLabel(task)} · ${task.status === 'done' ? '已完成' : '未完成'}`;
  } else {
    chip.hidden = true;
  }
  $('#feedback-modal').hidden = false;
  syncBodyLock();
  updateFeedbackCount();
  setTimeout(() => $('#feedback-message').focus(), 30);
  if (task && (task.images || [])[Number(context.imageIndex || 0)]) {
    const sourceKey = `task:${task.task_id}:${Number(context.imageIndex || 0)}`;
    if (!FEEDBACK_ITEMS.some(item => item.sourceKey === sourceKey)) {
      try {
        const file = await taskImageFile(task, Number(context.imageIndex || 0));
        await addFeedbackFiles([file], sourceKey);
      } catch (error) {
        showToast('图片没有自动带入，可在反馈窗重新选择');
      }
    }
  }
}
function closeFeedback(force = false) {
  if (FEEDBACK_SUBMITTING && !force) { showToast('正在发送，请稍等'); return; }
  $('#feedback-modal').hidden = true;
  syncBodyLock();
  FEEDBACK_CONTEXT = {};
  clearFeedbackProgress();
  if (FEEDBACK_LAST_FOCUS && FEEDBACK_LAST_FOCUS.focus) FEEDBACK_LAST_FOCUS.focus();
}

/* ---------------- 界面事件绑定 ---------------- */
function updateBackTop() {
  const y = window.scrollY || 0;
  $('#back-top-btn').classList.toggle('visible', y > 240);
  const max = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
  const progress = Math.min(1, Math.max(0, y / max));
  $('#scroll-ring').setAttribute('stroke-dashoffset', String(128.8 * (1 - progress)));
}

function maskGuideKey() {
  const key = String(KEY || '');
  if (key.length <= 10) return key ? '••••••' : '未登录';
  return `${key.slice(0, 6)}…${key.slice(-4)}`;
}

function renderGuideKey() {
  const key = String(KEY || '');
  $('#guide-key-value').textContent = STATE.keyVisible && key ? key : maskGuideKey();
  $('#guide-key-toggle-label').textContent = STATE.keyVisible ? '隐藏密钥' : '显示密钥';
  $('#guide-key-toggle').setAttribute('aria-pressed', String(STATE.keyVisible));
}

async function ensurePrivateKey() {
  if (KEY) return KEY;
  const response = await fetch('/bp/auth/ai-key', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok || !payload.key) throw new Error(errorMessage(payload, '密钥暂不可用'));
  KEY = String(payload.key);
  return KEY;
}

async function prepareGuide() {
  if (!AUTHENTICATED) { openQrLogin(); return false; }
  try { await ensurePrivateKey(); } catch (error) { showToast(error.message || '密钥暂不可用'); return false; }
  STATE.keyVisible = false;
  renderGuideKey();
  $$('#tab-guide pre').forEach(pre => {
    if (!pre.dataset.template) pre.dataset.template = pre.textContent;
    pre.textContent = pre.dataset.template.replaceAll('__BAMPIAO_KEY__', String(KEY || ''));
  });
  setGuideTab('ai');
  return true;
}

function guideCommand(pre) {
  const template = pre.dataset.template || pre.textContent;
  return template.replaceAll('__BAMPIAO_KEY__', String(KEY || ''));
}

function setGuideTab(tab) {
  $$('#guide-tabs [data-guide-tab]').forEach(btn => btn.classList.toggle('active', btn.dataset.guideTab === tab));
  $$('[data-guide-panel]').forEach(panel => { panel.hidden = panel.dataset.guidePanel !== tab; });
}

function bindUI() {
  const savedTheme = localStorage.getItem('bp_theme');
  if (savedTheme === 'light' || savedTheme === 'dark') document.documentElement.dataset.theme = savedTheme;
  const updateThemeLabel = () => {
    $('#theme-menu-label').textContent = document.documentElement.dataset.theme === 'dark' ? '切换浅色外观' : '切换深色外观';
  };
  updateThemeLabel();
  $('#theme-toggle').onclick = () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    localStorage.setItem('bp_theme', next);
    updateThemeLabel();
    showToast(next === 'dark' ? '已切换深色外观' : '已切换浅色外观');
  };

  document.addEventListener('click', event => {
    if (!event.target.closest('.card-actions')) $$('.card-menu').forEach(menu => { menu.hidden = true; });
    if (!event.target.closest('.conc-shell')) {
      $('.conc-shell').classList.remove('open');
      $('#conc-pill').setAttribute('aria-expanded', 'false');
    }
    if (!event.target.closest('#settings-button, #settings-menu')) {
      $('#settings-menu').hidden = true;
      $('#settings-button').setAttribute('aria-expanded', 'false');
    }
    if (!event.target.closest('#lb-more-btn, #lb-more-menu')) {
      $('#lb-more-menu').hidden = true;
      $('#lb-more-btn').setAttribute('aria-expanded', 'false');
    }
  });
  $('#settings-button').onclick = event => {
    event.stopPropagation();
    const willOpen = $('#settings-menu').hidden;
    $('#settings-menu').hidden = !willOpen;
    $('#settings-button').setAttribute('aria-expanded', String(willOpen));
  };
  $('#guide-button').onclick = async () => {
    $('#settings-menu').hidden = true;
    $('#settings-button').setAttribute('aria-expanded', 'false');
    if (!(await prepareGuide())) return;
    $('#tab-studio').hidden = true;
    $('#tab-guide').hidden = false;
    window.scrollTo({ top: 0, behavior: motionBehavior() });
  };
  $('#guide-back-btn').onclick = () => {
    $('#tab-guide').hidden = true;
    $('#tab-studio').hidden = false;
    window.scrollTo({ top: 0, behavior: motionBehavior() });
  };
  $$('#guide-tabs [data-guide-tab]').forEach(btn => btn.addEventListener('click', () => setGuideTab(btn.dataset.guideTab)));
  $('#conc-pill').onclick = event => {
    event.stopPropagation();
    const shell = $('.conc-shell');
    const open = !shell.classList.contains('open');
    shell.classList.toggle('open', open);
    $('#conc-pill').setAttribute('aria-expanded', String(open));
  };
  $('#guide-key-toggle').onclick = () => { STATE.keyVisible = !STATE.keyVisible; renderGuideKey(); };
  $('#guide-copy-key').onclick = () => copyText(KEY, '密钥已复制');

  const promptEl = $('#prompt-input');
  promptEl.addEventListener('input', updatePromptTools);
  $('#clear-prompt-btn').onclick = () => {
    if (VIDEO_UI && VIDEO_UI.isVideoMode && VIDEO_UI.isVideoMode()) VIDEO_UI.clearComposer();
    else resetComposer();
    promptEl.focus();
  };
  $('#prompt-library-btn').onclick = () => openInspirationModal('insp');
  $('#random-insp-btn').onclick = randomInspiration;
  $('#save-fav-btn').onclick = saveCurrentFavorite;
  $$('[data-library-tab]').forEach(button => {
    button.onclick = () => { STATE.libraryTab = button.dataset.libraryTab; renderPromptLibraryTabs(); };
  });

  $('#style-pill').onclick = () => setDrawer(STATE.activeDrawer === 'style' ? null : 'style');
  $('#light-pill').onclick = () => setDrawer(STATE.activeDrawer === 'light' ? null : 'light');
  $('#ratio-pill').onclick = () => { if (!STATE.gif) setDrawer(STATE.activeDrawer === 'ratio' ? null : 'ratio'); };
  $('#count-pill').onclick = () => { if (!STATE.gif) setDrawer(STATE.activeDrawer === 'count' ? null : 'count'); };
  $$('[data-style-family]').forEach(button => button.addEventListener('click', () => {
    STATE.styleFamily = button.dataset.styleFamily || 'base';
    STATE.styleCategory = '全部';
    STATE.styleQuery = '';
    const search = $('#style-search');
    if (search) search.value = '';
    renderVisualPresets();
  }));
  $('#style-search').addEventListener('input', event => {
    STATE.styleQuery = event.target.value;
    renderVisualPresets();
  });
  $$('[data-close-drawer]').forEach(button => { button.onclick = () => setDrawer(null); });
  $('#style-pill-clear').onclick = event => { event.stopPropagation(); STATE.styles.clear(); renderVisualPresets(); syncControls(); };
  $('#light-pill-clear').onclick = event => { event.stopPropagation(); STATE.blocks.clear(); renderVisualPresets(); syncControls(); };
  $('#clear-style-btn').onclick = () => { STATE.styles.clear(); renderVisualPresets(); syncControls(); setDrawer(null); };
  $('#clear-light-btn').onclick = () => { STATE.blocks.clear(); renderVisualPresets(); syncControls(); setDrawer(null); };
  const updateCustomFromInputs = () => { if (STATE.gif) return; updateCustomSize(); renderRatioOptions(); updatePromptTools(); };
  $('#custom-w').oninput = updateCustomFromInputs;
  $('#custom-h').oninput = updateCustomFromInputs;
  $('#gif-btn').onclick = () => setGif(!STATE.gif);

  $('#ref-clear').onclick = () => { STATE.refs = []; renderRefs(); showToast('已清空全部参考图'); };
  $('#ref-pick').onclick = () => $('#ref-file').click();
  $('#ref-file').onchange = async e => { await addRefFiles(e.target.files); e.target.value = ''; };
  const wrap = $('#composer-wrap');
  ['dragenter', 'dragover'].forEach(ev => wrap.addEventListener(ev, e => { e.preventDefault(); wrap.classList.add('drag-over'); }));
  ['dragleave', 'drop'].forEach(ev => wrap.addEventListener(ev, e => { e.preventDefault(); wrap.classList.remove('drag-over'); }));
  wrap.addEventListener('drop', async e => {
    const dropped = e.dataTransfer && e.dataTransfer.files;
    if (VIDEO_UI && VIDEO_UI.isVideoMode && VIDEO_UI.isVideoMode() && VIDEO_UI.acceptFrameFiles) {
      await VIDEO_UI.acceptFrameFiles(dropped);
      return;
    }
    await addRefFiles(dropped);
  });
  document.addEventListener('paste', async e => {
    if ($('#feedback-modal') && !$('#feedback-modal').hidden) return;
    const files = Array.from(e.clipboardData?.files || []).filter(f => f.type.startsWith('image/'));
    if (files.length) {
      e.preventDefault();
      if (VIDEO_UI && VIDEO_UI.isVideoMode && VIDEO_UI.isVideoMode() && VIDEO_UI.acceptFrameFiles) {
        await VIDEO_UI.acceptFrameFiles(files);
      } else {
        await addRefFiles(files);
        showToast(`已从剪贴板粘贴 ${files.length} 张参考图`);
      }
    }
  });
  $('#submit-btn').onclick = submitPrompt;
  promptEl.addEventListener('keydown', e => { if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); submitPrompt(); } });
  setInterval(() => {
    $$('[data-live-clock]').forEach(el => {
      const t = STATE.tasks.find(x => x.task_id === el.dataset.liveClock);
      if (t && t.status === 'running') el.textContent = `已耗时 ${String(Math.floor(taskElapsed(t))).padStart(2, '0')} 秒`;
    });
  }, 500);
  $('#gif-filter-btn').onclick = function () {
    STATE.onlyGif = !STATE.onlyGif;
    this.classList.toggle('active', STATE.onlyGif);
    this.setAttribute('aria-pressed', String(STATE.onlyGif));
    if (VIDEO_UI) VIDEO_UI.onGifFilter();
    renderTasks();
  };
  $('#search-input').oninput = e => { STATE.search = e.target.value.trim().toLowerCase(); renderTasks(); };
  $$('#view-group .seg-btn').forEach(b => {
    b.onclick = () => {
      $$('#view-group .seg-btn').forEach(x => x.classList.remove('active'));
      b.classList.add('active');
      STATE.view = b.dataset.view;
      renderTasks();
    };
  });
  $('#load-more').onclick = async () => { try { await loadTasks({ append: true }); } catch (e) { showToast(e.message || '加载失败'); } };

  $('#lb-close').onclick = closeLightbox;
  const viewport = $('#lb-viewport');
  viewport.addEventListener('pointerdown', event => {
    if (!ACTIVE_LB.task && !ACTIVE_LB.isRef) return;
    event.preventDefault();
    try { viewport.setPointerCapture(event.pointerId); } catch (error) { /* noop */ }
    LIGHTBOX_POINTERS.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (LIGHTBOX_POINTERS.size === 1) LIGHTBOX_MOVED = false;
    refreshLightboxGesture();
    viewport.classList.add('dragging');
  });
  viewport.addEventListener('pointermove', event => {
    const previous = LIGHTBOX_POINTERS.get(event.pointerId);
    if (!previous || !LIGHTBOX_GESTURE) return;
    LIGHTBOX_POINTERS.set(event.pointerId, { x: event.clientX, y: event.clientY });
    const points = Array.from(LIGHTBOX_POINTERS.values());
    if (points.length === 1 && LIGHTBOX_GESTURE.type === 'drag') {
      const dx = points[0].x - LIGHTBOX_GESTURE.x;
      const dy = points[0].y - LIGHTBOX_GESTURE.y;
      LIGHTBOX_VIEW.x += dx;
      LIGHTBOX_VIEW.y += dy;
      if (Math.hypot(dx, dy) > 3) LIGHTBOX_MOVED = true;
    } else if (points.length >= 2 && LIGHTBOX_GESTURE.type === 'pinch') {
      const [a, b] = points;
      const distance = Math.max(1, Math.hypot(b.x - a.x, b.y - a.y));
      const centerX = (a.x + b.x) / 2;
      const centerY = (a.y + b.y) / 2;
      LIGHTBOX_VIEW.scale = Math.max(0.5, Math.min(5, LIGHTBOX_VIEW.scale * distance / Math.max(1, LIGHTBOX_GESTURE.distance)));
      LIGHTBOX_VIEW.x += centerX - LIGHTBOX_GESTURE.x;
      LIGHTBOX_VIEW.y += centerY - LIGHTBOX_GESTURE.y;
      LIGHTBOX_MOVED = true;
    }
    refreshLightboxGesture();
    applyLightboxView();
  });
  const finishLightboxGesture = event => {
    LIGHTBOX_POINTERS.delete(event.pointerId);
    refreshLightboxGesture();
    if (!LIGHTBOX_POINTERS.size) viewport.classList.remove('dragging');
  };
  viewport.addEventListener('pointerup', finishLightboxGesture);
  viewport.addEventListener('pointercancel', finishLightboxGesture);
  viewport.addEventListener('wheel', event => {
    if (!ACTIVE_LB.task && !ACTIVE_LB.isRef) return;
    event.preventDefault();
    zoomLightbox(event.deltaY < 0 ? 1.12 : 0.89);
  }, { passive: false });
  viewport.addEventListener('click', event => {
    if (event.target === viewport && !LIGHTBOX_MOVED) closeLightbox();
  });
  viewport.addEventListener('dblclick', event => {
    if (event.target !== $('#lb-img')) return;
    event.preventDefault();
    LIGHTBOX_VIEW.scale = LIGHTBOX_VIEW.scale > 1.05 ? 1 : 2;
    LIGHTBOX_VIEW.x = 0;
    LIGHTBOX_VIEW.y = 0;
    applyLightboxView();
  });
  $('#lb-img').draggable = false;
  $('#lb-zoom-out').onclick = () => zoomLightbox(0.8);
  $('#lb-zoom-in').onclick = () => zoomLightbox(1.25);
  $('#lb-reset-view').onclick = resetLightboxView;
  $('#lb-rotate').onclick = rotateLightbox;
  $('#lb-flip').onclick = flipLightbox;
  $('#lb-prev').onclick = () => { const n = (ACTIVE_LB.task?.images || []).length; if (n) { ACTIVE_LB.index = (ACTIVE_LB.index - 1 + n) % n; drawLightbox(); } };
  $('#lb-next').onclick = () => { const n = (ACTIVE_LB.task?.images || []).length; if (n) { ACTIVE_LB.index = (ACTIVE_LB.index + 1) % n; drawLightbox(); } };
  $('#lb-copy-inline').onclick = () => { if (ACTIVE_LB.task) copyText(ACTIVE_LB.task.prompt, '提示词已复制'); };
  $('#lb-use-ref').onclick = () => { if (ACTIVE_LB.task) useAsReference(ACTIVE_LB.task, ACTIVE_LB.index, { keepLightbox: true }); };
  $('#lb-remix').onclick = async () => { if (!ACTIVE_LB.task) return; const task = ACTIVE_LB.task; closeLightbox(); await applyRemix(task, { count: 1 }); };
  $('#lb-inpaint').onclick = () => enterInpaintMode('inpaint');
  $('#lb-smart-edit').onclick = () => enterInpaintMode('edit');
  $('#lb-inpaint-back').onclick = exitInpaintMode;
  $('#lb-inpaint-close').onclick = closeLightbox;
  $('#inpaint-submit').onclick = submitInpaint;
  $$('[data-inpaint-mode]').forEach(button => {
    button.onclick = () => inpaintApplyMode(button.dataset.inpaintMode);
  });
  $$('[data-inpaint-tool]').forEach(button => {
    button.onclick = () => inpaintSetTool(button.dataset.inpaintTool);
  });
  $('#inpaint-brush-size').oninput = event => {
    const size = Number(event.target.value) || 28;
    $('#inpaint-brush-num').textContent = String(size);
    $('#inpaint-brush-dot').style.width = $('#inpaint-brush-dot').style.height = `${Math.max(8, Math.min(28, size / 4 + 6))}px`;
    if (INPAINT) INPAINT.brush = size;
    inpaintRefreshCursor();
  };
  $('#inpaint-undo').onclick = inpaintUndo;
  $('#inpaint-redo').onclick = inpaintRedoAction;
  $('#inpaint-clear').onclick = inpaintClear;
  $('#inpaint-zoom-in').onclick = () => inpaintZoom(1.2);
  $('#inpaint-zoom-out').onclick = () => inpaintZoom(0.84);
  $('#inpaint-reset-view').onclick = () => { if (!INPAINT) return; INPAINT.zoom = 1; INPAINT.x = 0; INPAINT.y = 0; inpaintApplyTransform(); };
  const compare = $('#inpaint-compare');
  compare.onpointerdown = () => $('#inpaint-stage').classList.add('comparing');
  compare.onpointerup = compare.onpointercancel = compare.onpointerleave = () => $('#inpaint-stage').classList.remove('comparing');
  $('#inpaint-prompt').oninput = () => { if (INPAINT) INPAINT.promptDirty = true; inpaintUpdateCount(); };
  const inpaintCanvas = $('#inpaint-mask-canvas');
  inpaintCanvas.addEventListener('pointerenter', inpaintUpdateCursor);
  inpaintCanvas.addEventListener('pointerdown', inpaintPointerDown);
  inpaintCanvas.addEventListener('pointermove', inpaintPointerMove);
  inpaintCanvas.addEventListener('pointerup', inpaintPointerUp);
  inpaintCanvas.addEventListener('pointercancel', inpaintPointerUp);
  inpaintCanvas.addEventListener('pointerleave', inpaintPointerLeave);
  inpaintCanvas.addEventListener('wheel', event => {
    if (!INPAINT) return;
    event.preventDefault();
    inpaintZoom(event.deltaY < 0 ? 1.12 : 0.9);
  }, { passive: false });
  document.addEventListener('keydown', event => {
    if (!INPAINT) return;
    const tag = (event.target?.tagName || '').toLowerCase();
    if (tag === 'textarea' || tag === 'input') return;
    if (event.key === ' ') { event.preventDefault(); INPAINT_SPACE = true; inpaintSetTool('hand'); }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'z') { event.preventDefault(); event.shiftKey ? inpaintRedoAction() : inpaintUndo(); }
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'y') { event.preventDefault(); inpaintRedoAction(); }
  });
  document.addEventListener('keyup', event => {
    if (event.key !== ' ' || !INPAINT) return;
    INPAINT_SPACE = false;
    inpaintSetTool(INPAINT.mode === 'edit' ? 'hand' : 'brush');
  });
  window.addEventListener('resize', inpaintRefit);
  $('#lb-download').onclick = () => { if (ACTIVE_LB.task) downloadTaskImage(ACTIVE_LB.task, ACTIVE_LB.index); };
  $('#lb-download-all').onclick = () => { if (ACTIVE_LB.task) downloadTaskZip(ACTIVE_LB.task); };
  $('#lb-more-btn').onclick = event => {
    event.stopPropagation();
    const open = $('#lb-more-menu').hidden;
    $('#lb-more-menu').hidden = !open;
    $('#lb-more-btn').setAttribute('aria-expanded', String(open));
  };
  $('#lb-feedback').onclick = () => {
    if (!ACTIVE_LB.task) return;
    const { task, index } = ACTIVE_LB;
    $('#lb-more-menu').hidden = true;
    $('#lb-more-btn').setAttribute('aria-expanded', 'false');
    closeLightbox();
    openFeedback({ task_id: task.task_id, source: 'lightbox', imageIndex: index });
  };

  $('#feedback-button').onclick = () => {
    $('#settings-menu').hidden = true;
    $('#settings-button').setAttribute('aria-expanded', 'false');
    if (AUTHENTICATED) openFeedback({ source: 'settings' });
    else openQrLogin();
  };
  $('#feedback-form').addEventListener('submit', submitFeedback);
  $('#feedback-message').addEventListener('input', () => { updateFeedbackCount(); $('#feedback-error').textContent = ''; });
  $('#feedback-pick').onclick = () => $('#feedback-files').click();
  $('#feedback-files').addEventListener('change', async e => { await addFeedbackFiles(e.target.files); e.target.value = ''; });
  $$('[data-feedback-close]').forEach(b => b.addEventListener('click', () => closeFeedback()));
  const drop = $('#feedback-drop');
  ['dragenter', 'dragover'].forEach(name => drop.addEventListener(name, e => { e.preventDefault(); drop.classList.add('dragging'); }));
  ['dragleave', 'drop'].forEach(name => drop.addEventListener(name, e => { e.preventDefault(); drop.classList.remove('dragging'); }));
  drop.addEventListener('drop', async e => { await addFeedbackFiles(e.dataTransfer && e.dataTransfer.files); });
  document.addEventListener('paste', async e => {
    if (!$('#feedback-modal') || $('#feedback-modal').hidden || !e.clipboardData) return;
    const files = e.clipboardData.files;
    if (files && files.length) { e.preventDefault(); await addFeedbackFiles(files); }
  });
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    if ($('#feedback-modal') && !$('#feedback-modal').hidden) closeFeedback();
    else if (!$('#welcome-modal').hidden) { $('#welcome-modal').hidden = true; syncBodyLock(); }
    else if (!$('#qr-modal').hidden) closeQrLogin();
    else if ($('#lightbox').classList.contains('open')) closeLightbox();
    else if (!$('#insp-modal').hidden) closeInspirationModal();
    else if (!$('#gzh-modal').hidden) { $('#gzh-modal').hidden = true; syncBodyLock(); }
    else if (!$('#settings-menu').hidden) {
      $('#settings-menu').hidden = true;
      $('#settings-button').setAttribute('aria-expanded', 'false');
    }
  });
  $('#gzh-open-btn').onclick = () => { $('#gzh-modal').hidden = false; syncBodyLock(); };
  $$('[data-gzh-close]').forEach(button => {
    button.onclick = () => { $('#gzh-modal').hidden = true; syncBodyLock(); };
  });
  window.addEventListener('scroll', updateBackTop, { passive: true });
  $('#back-top-btn').onclick = () => window.scrollTo({ top: 0, behavior: motionBehavior() });

  $('#wx-login-btn').onclick = openQrLogin;
  const loginLabel = $('#wx-login-btn span');
  if (loginLabel) loginLabel.textContent = SELFHOST_MODE
    ? '实例密钥登录'
    : (MOBILE_WECHAT_LOGIN
    ? '微信授权登录'
    : (MOBILE_MINI_WEB_LOGIN ? '微信快捷登录' : (MOBILE_LOGIN ? '手机登录' : '微信扫码登录')));
  if (SELFHOST_MODE && $('#logout-button')) $('#logout-button').hidden = true;
  if (SELFHOST_MODE) $('#local-login-panel').addEventListener('submit', verifyLocalLogin);
  $('#login-method-toggle').hidden = !PHONE_LOGIN_ENABLED;
  if (PHONE_LOGIN_ENABLED) {
    $('#phone-code-send').onclick = sendPhoneCode;
    $('#phone-login-panel').addEventListener('submit', verifyPhoneLogin);
    $('#login-method-toggle').onclick = () => setLoginMethod(LOGIN_METHOD === 'phone' ? 'wechat' : 'phone');
    $('#phone-input').addEventListener('input', event => { event.target.value = phoneDigits(event.target.value); });
    $('#phone-code-input').addEventListener('input', event => { event.target.value = phoneDigits(event.target.value).slice(0, 6); });
  }
  $('#user-chip').onclick = async () => {
    if (!(await prepareGuide())) return;
    $('#tab-studio').hidden = true;
    $('#tab-guide').hidden = false;
    window.scrollTo({ top: 0, behavior: motionBehavior() });
  };
  $$('[data-qr-close]').forEach(button => { button.onclick = closeQrLogin; });
  $$('[data-welcome-close]').forEach(button => { button.onclick = () => { $('#welcome-modal').hidden = true; syncBodyLock(); }; });
  $('#welcome-start-btn').onclick = () => { $('#welcome-modal').hidden = true; syncBodyLock(); $('#prompt-input').focus(); };
  $('#welcome-guide-btn').onclick = async () => {
    $('#welcome-modal').hidden = true;
    syncBodyLock();
    if (await prepareGuide()) { $('#tab-studio').hidden = true; $('#tab-guide').hidden = false; }
  };
  window.addEventListener('message', event => {
    if (event.origin !== QR_CALLBACK_ORIGIN) return;
    if (event.data && event.data.type === 'wechat-web-login' && event.data.state === QR_STATE) pollQrLogin();
  });
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && !$('#qr-modal').hidden && !$('#wechat-login-panel').hidden) pollQrLogin();
  });
  $('#logout-button').onclick = () => {
    $('#settings-menu').hidden = true;
    $('#settings-button').setAttribute('aria-expanded', 'false');
    logout(true);
  };
  $$('.copy-code-btn').forEach(btn => { btn.addEventListener('click', () => {
    const pre = btn.id === 'copy-ai-install' ? $('#guide-ai-command') : btn.parentElement.querySelector('pre');
    copyText(btn.id === 'copy-ai-install' || pre.closest('#tab-guide') ? guideCommand(pre) : pre.textContent, btn.id === 'copy-ai-install' ? '已复制，直接发给你的 AI 即可' : '示例代码已复制');
  }); });
  // 反馈挂点契约
  window.BampiaoFeedback = {
    root: $('#feedback-mount'),
    mount(element) { this.root.hidden = false; if (element) this.root.appendChild(element); },
    open(context = {}) { openFeedback(context); document.dispatchEvent(new CustomEvent('bampiao:feedback-open', { detail: context })); },
  };
  document.dispatchEvent(new CustomEvent('bampiao:feedback-mount', { detail: window.BampiaoFeedback }));
}
function resetFilters() {
  STATE.filter = 'all'; STATE.onlyGif = false; STATE.search = '';
  $('#gif-filter-btn').classList.remove('active');
  $('#search-input').value = '';
  if (VIDEO_UI) VIDEO_UI.resetFilters();
  renderTasks();
}

function installVideoHooks() {
  if (!VIDEO_UI || !VIDEO_UI.bindHooks) return;
  VIDEO_UI.bindHooks({
    escapeHtml,
    showToast,
    renderImageQuota() {
      if (STATE.me) updateMe(STATE.me, { notifyVideo: false });
    },
    getState() { return STATE; },
    getSource() { return 'web'; },
    getTasks() { return visibleTasks(); },
    isTaskActive(task) { return ACTIVE_STATUSES.has(task && task.status); },
    setOnlyGif(on) {
      STATE.onlyGif = Boolean(on);
      const button = $('#gif-filter-btn');
      if (button) {
        button.classList.toggle('active', STATE.onlyGif);
        button.setAttribute('aria-pressed', String(STATE.onlyGif));
      }
    },
    rerenderTasks() { renderTasks(); },
    closeDrawers() { setDrawer(null); },
    updatePromptTools() { updatePromptTools(); },
    scrollTop() { window.scrollTo({ top: 0, behavior: motionBehavior() }); },
    onVideoDisabled() {
      if (STATE.me) STATE.me.video_enabled = false;
      if ($('#lightbox').classList.contains('open')) closeLightbox();
      if (VIDEO_UI) VIDEO_UI.teardown();
      LAST_RENDER_SIG = '';
      renderTasks();
    },
    closeLightbox() { closeLightbox(); },
    getActiveImage() {
      if (!ACTIVE_LB.task || ACTIVE_LB.isRef) return null;
      return { task: ACTIVE_LB.task, index: ACTIVE_LB.index };
    },
    syncBodyLock() { syncBodyLock(); },
    clearActiveLightbox() {
      ACTIVE_LB = { task: null, index: 0, isRef: false };
      LIGHTBOX_POINTERS.clear();
      LIGHTBOX_GESTURE = null;
    },
    copyText(text, message) { return copyText(text, message); },
    openFeedback(context) { openFeedback(context); },
  });
}

/* ---------------- 启动 ---------------- */
installVideoHooks();
bindUI();
renderFavorites();
renderVisualPresets();
loadVaneStyleCatalog();
renderRefs();
syncControls();
renderGuestExamples();
localStorage.removeItem('bp_key');
(async function bootAuth() {
  const pageUrl = new URL(window.location.href);
  const mobileLoginResult = pageUrl.searchParams.get('wechat_mobile');
  const mobileLoginError = pageUrl.searchParams.get('wechat_mobile_error');
  const miniWebLoginResult = pageUrl.searchParams.get('mini_web');
  const miniWebLoginError = pageUrl.searchParams.get('mini_web_error');
  if (mobileLoginResult || mobileLoginError || miniWebLoginResult || miniWebLoginError) {
    pageUrl.searchParams.delete('wechat_mobile');
    pageUrl.searchParams.delete('wechat_mobile_error');
    pageUrl.searchParams.delete('mini_web');
    pageUrl.searchParams.delete('mini_web_error');
    history.replaceState({}, '', `${pageUrl.pathname}${pageUrl.search}${pageUrl.hash}`);
  }
  enterApp();
  try {
    const response = await fetch('/bp/auth/me', { cache: 'no-store' });
    const payload = await response.json().catch(() => ({}));
    if (payload.authenticated) {
      updateMe(payload);
      updateAuthUI(payload);
      await loadTasks({ reset: true });
      if (mobileLoginResult === '1') {
        await restoreLoginDraft();
        showToast('微信登录成功');
      }
      if (miniWebLoginResult === '1') {
        await restoreLoginDraft();
        showToast('微信登录成功');
      }
      return;
    }
  } catch (error) {}
  updateAuthUI(null);
  renderTasks();
  if (mobileLoginError === '1') showToast('微信授权失败，请重试');
  if (miniWebLoginError === '1') showToast('小程序登录失败，请重试');
  if (STATE.invite && mobileLoginError !== '1' && miniWebLoginError !== '1') await openQrLogin();
})();
