const PC_LAYOUT_STORAGE_KEY = "acc_pc_layout_v1";
const PC_SLOTS_STORAGE_KEY = "acc_pc_slots_v1";
const ACTIVE_CHANNEL_STORAGE_KEY = "acc_active_channel_v1";
const PC_FOCUSED_SLOT_STORAGE_KEY = "acc_pc_focused_slot_v1";
const PC_WORKSPACES_STORAGE_KEY = "acc_pc_workspaces_v1";
const PC_ACTIVE_WS_STORAGE_KEY = "acc_pc_active_ws_v1";
const SOUND_STORAGE_KEY = "acc_sound_enabled_v1";
const READ_SCALE_STORAGE_KEY = "acc_read_scale_v1";
const BASE_DOC_TITLE = "지휘실 — Agent Command Center";
const MSG_COLLAPSE_THRESHOLD_PX = 360;
const _msgExpandState = new Map();
const _codeExpandState = new Map();
const MAX_TOGGLE_STATE_CACHE = 500;

function _rememberToggleState(map, key, val) {
  if (!key) return;
  if (map.has(key)) map.delete(key);
  map.set(key, Boolean(val));
  if (map.size > MAX_TOGGLE_STATE_CACHE) {
    map.delete(map.keys().next().value);
  }
}

function _hashMsgText(str) {
  const s = String(str ?? "");
  let h = 2166136261;
  const step = s.length > 512 ? Math.ceil(s.length / 256) : 1;
  for (let i = 0; i < s.length; i += step) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return `${s.length}:${(h >>> 0).toString(36)}`;
}

function getMsgCollapseKey(m, channelKey, visibleIdx) {
  const scope = String(m?.channel_id || channelKey || "");
  if (m?.id !== undefined && m?.id !== null && String(m.id) !== "") {
    return `id:${scope}:${String(m.id)}`;
  }
  const ts = m?.created_at ? String(m.created_at) : `i${visibleIdx}`;
  return `hash:${scope}:${ts}:${_hashMsgText(m?.content || "")}`;
}

function loadSavedReadScale() {
  try {
    return localStorage.getItem(READ_SCALE_STORAGE_KEY) === "large" ? "large" : "normal";
  } catch {
    return "normal";
  }
}

function applyReadScale(scale, { persist = false, remeasure = false } = {}) {
  const next = scale === "large" ? "large" : "normal";
  document.body.dataset.readScale = next;
  const btn = $("#btn-read-scale");
  if (btn) {
    const isLarge = next === "large";
    btn.setAttribute("aria-pressed", String(isLarge));
    btn.classList.toggle("is-large", isLarge);
    btn.title = isLarge
      ? "글자 크기 전환 (현재: 크게 → 보통)"
      : "글자 크기 전환 (현재: 보통 → 크게)";
    const glyph = btn.querySelector(".read-scale-glyph");
    if (glyph) glyph.textContent = isLarge ? "가+" : "가";
  }
  if (persist) {
    try {
      localStorage.setItem(READ_SCALE_STORAGE_KEY, next);
    } catch {
      // Ignore storage quota / privacy mode errors
    }
  }
  if (remeasure) {
    remeasureVisibleFeedsCollapse();
  }
}

let soundEnabled = (() => {
  try {
    return localStorage.getItem(SOUND_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
})();
let _accAudioCtx = null;
let _prevAttentionPaneIds = new Set();
let _prevWorkingPaneIds = new Set();
let _attentionCycleIdx = 0;
let _hasInitializedSoundBaseline = false;
let _relayState = null;
let _wsSaveTimer = null;
let _lastSentWsSig = "";

function loadSavedWorkspaces() {
  try {
    const raw = JSON.parse(localStorage.getItem(PC_WORKSPACES_STORAGE_KEY) || "[]");
    return Array.isArray(raw) ? raw.filter((x) => x && typeof x === "object") : [];
  } catch {
    return [];
  }
}

function loadSavedActiveWorkspaceId() {
  try {
    return String(localStorage.getItem(PC_ACTIVE_WS_STORAGE_KEY) || "").trim();
  } catch {
    return "";
  }
}

function loadSavedPcLayout() {
  try {
    const v = localStorage.getItem(PC_LAYOUT_STORAGE_KEY);
    if (v === "2x2") return "4";
    return ["1", "2", "3", "4"].includes(v) ? v : "1";
  } catch {
    return "1";
  }
}

function loadSavedPcSlots() {
  try {
    const raw = JSON.parse(localStorage.getItem(PC_SLOTS_STORAGE_KEY) || "[]");
    return Array.isArray(raw) ? raw.filter((x) => typeof x === "string" && x && x !== "all") : [];
  } catch {
    return [];
  }
}

function loadSavedActiveChannel() {
  try {
    const v = localStorage.getItem(ACTIVE_CHANNEL_STORAGE_KEY);
    return typeof v === "string" ? v.trim() : "";
  } catch {
    return "";
  }
}

function saveActiveChannel(ch) {
  if (typeof ch !== "string" || !ch) return;
  try {
    localStorage.setItem(ACTIVE_CHANNEL_STORAGE_KEY, ch);
  } catch {
    // Ignore storage quota / privacy mode errors
  }
}

function loadSavedFocusedSlot() {
  try {
    const raw = localStorage.getItem(PC_FOCUSED_SLOT_STORAGE_KEY);
    if (raw === null) return 0;
    const n = Number.parseInt(raw, 10);
    return Number.isInteger(n) && n >= 0 && n < 4 ? n : 0;
  } catch {
    return 0;
  }
}

const state = {
  activeView: "hub", // "hub" | "cockpit"
  pcLayout: loadSavedPcLayout(), // "1" | "2" | "3" | "4"
  splitSlots: loadSavedPcSlots(),
  focusedSlot: loadSavedFocusedSlot(),
  workspaces: loadSavedWorkspaces(),
  activeWorkspaceId: loadSavedActiveWorkspaceId(),
  overviewMode: "wall", // "wall" | "timeline"
  overviewFilter: "all", // "all" | "active" | "attention" | "idle"
  splitDrafts: {},
  splitSending: {},
  splitShowAll: {},
  splitAttachments: {},
  splitUploading: {},
  settings: {},
  cockpit: null,
  novelStatus: null,
  flowMusicStatus: null,
  cockpitSubTab: "accounts",
  cockpitFilter: "all", // "all" | "ready_5h" | "has_flow" | "paid"
  cockpitSort: "current_first",
  cockpitQuery: "",
  cockpitLoading: false,
  agents: [],
  herdrPanes: [],
  rooms: [],
  roomStatuses: {},
  pickleSessions: {},
  pickleQrAgentId: "",
  agentStatus: {},
  inbox: { items: [], counts: {} },
  commits: [],
  messages: [],
  wakeLogs: [],
  activeChannel: "all", // "all" | "agent:<id>" | "herdr:<pane_id>"
  editingAgentId: null,
  inboxFilter: "open",
  drawerOpen: false,
  conversations: {},
  pendingAttachments: [],
  uploadingAttachments: [],
  fileRoots: [],
  currentFileDir: "",
  fileViewer: { rawMode: false, gallery: [], galleryIndex: -1, data: null },
  liveStreams: {},
  herdrHistory: {},
  herdrQuestions: {},
  herdrSteps: {},
  herdrStepsExpanded: {},
  questionDrafts: {},
  terminalLive: { timer: null, paneId: "", paused: false, busy: false },
  dismissedConvThresholds: {},
};

const MODE_LABELS = {
  direct: "직접 실행",
  git_only: "Git 전달함",
};

const DRIVER_LABELS = {
  git_poll: "Git",
  local_agy: "로컬",
  muse_ws: "뮤즈 WS",
  pickle_sse: "피클 SSE",
};

const QUICK_PROMPTS = {
  herdr: ["현재 작업 상태랑 다음 할 일 3줄로 정리해줘", "방금 수정한 파일이랑 테스트 결과 알려줘"],
  shell: ["agy -c", "ls -la", "git status"],
  all: ["왼쪽에서 에이전트나 Herdr 터미널을 골라 대화를 시작하세요", "상단 숫자(1/2/3/4)로 멀티 분할 화면도 쓸 수 있습니다"],
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];

function safeShowModal(dlg) {
  if (!dlg || !dlg.isConnected || typeof dlg.showModal !== "function" || dlg.open) return;
  try {
    if (dlg.matches?.(":popover-open")) return;
  } catch {}
  try {
    dlg.showModal();
  } catch {}
}

// Polyfill fallback for popover attribute if missing
if (!Object.hasOwn(HTMLElement.prototype, "popover")) {
  import("https://unpkg.com/@oddbird/popover-polyfill@latest/dist/popover.min.js").catch(() => {});
}

// Fallback for browsers without native <dialog closedby="any"> (e.g. Safari)
if (!("closedBy" in HTMLDialogElement.prototype)) {
  const outside = (e, dialog) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  for (const dialog of $$('dialog[closedby="any"]')) {
    let pressedOutside = false;
    dialog.addEventListener("pointerdown", (e) => {
      pressedOutside = outside(e, dialog);
    });
    dialog.addEventListener("pointerup", (e) => {
      if (pressedOutside && outside(e, dialog)) dialog.close();
    });
  }
}

for (const dialog of $$("dialog")) {
  dialog.addEventListener("close", () => {
    dialog.returnValue = "";
  });
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || data.error || `HTTP ${res.status}`);
  }
  return data;
}

function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const yy = String(d.getFullYear()).slice(-2);
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const timeStr = d.toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit" });
  return `${yy}년 ${mm}월 ${dd}일 ${timeStr}`;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function _unescapeBasicHtml(str) {
  return String(str ?? "")
    .replaceAll("&lt;", "<")
    .replaceAll("&gt;", ">")
    .replaceAll("&quot;", '"')
    .replaceAll("&#39;", "'")
    .replaceAll("&amp;", "&");
}

function safeHttpUrl(raw) {
  const s = String(raw ?? "").trim();
  if (!s || /[\x00-\x1f\x7f\\"'<>]/.test(s)) return "";
  if (s.startsWith("/")) {
    if (s.startsWith("//") || s.startsWith("/\\")) return "";
    try {
      const u = new URL(s, "http://ACC_ORIGIN.invalid");
      return u.hostname === "acc_origin.invalid" ? `${u.pathname}${u.search}${u.hash}` : "";
    } catch {
      return "";
    }
  }
  if (/^https?:\/\//i.test(s)) {
    try {
      const u = new URL(s);
      return u.protocol === "http:" || u.protocol === "https:" ? u.href : "";
    } catch {
      return "";
    }
  }
  return "";
}

const VIEWABLE_PATH_RE = /^(\/home\/|\/Users\/|\/mnt\/|\/tmp\/|\/var\/|\/opt\/)[^\s"'<>\\]+?\.(md|markdown|mdx|png|jpe?g|webp|gif|svg|pdf|mp4|webm|mov|m4a|mp3|wav|txt|json|jsonl|ya?ml|py|js|ts|css|html|sh|log|sql|apk|aab|zip|tgz|gz|7z|dmg|pkg|ipa|xlsx|xls|docx|pptx|csv)(#[^\s"'<>\\]*)?$/i;
const DIRECT_DOWNLOAD_EXT_RE = /\.(apk|aab|zip|tgz|tar\.gz|gz|7z|rar|dmg|pkg|ipa|exe|msi|bin|xlsx|xls|docx|pptx)$/i;
const PICKLE_ATTACHMENT_PATH_RE = /^\/api\/pickle\/[a-zA-Z0-9_-]+\/attachment\?[^\s"'<>\\]+$/;

function triggerFileDownload(url, filename = "") {
  const a = document.createElement("a");
  a.href = url;
  if (filename) a.download = filename;
  a.rel = "noopener noreferrer";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function isLocalViewablePath(raw) {
  let s = String(raw ?? "").trim();
  if (s.startsWith("file://")) s = s.slice(7);
  if (!s || /[\x00-\x1f\x7f\\]/.test(s)) return false;
  const pathOnly = s.split("#")[0];
  if (/(^|\/)\.\.(\/|$)/.test(pathOnly)) return false;
  return VIEWABLE_PATH_RE.test(s);
}

function cleanLocalPathAttr(raw) {
  let s = String(raw ?? "").trim();
  if (s.startsWith("file://")) s = s.slice(7);
  return s.split("#")[0];
}

function formatInlineMd(escapedLine) {
  let s = escapedLine;
  const tokens = [];
  const tokPrefix = `\u0002MDT_${Math.random().toString(36).slice(2, 10)}_`;
  const pushToken = (html) => {
    const idx = tokens.length;
    tokens.push(html);
    return `${tokPrefix}${idx}\u0003`;
  };

  // Inline code (clickable chip if it's a viewable whitelisted path)
  s = s.replace(/`([^`]+)`/g, (_, code) => {
    const rawCode = _unescapeBasicHtml(code);
    if (isLocalViewablePath(rawCode)) {
      const clean = cleanLocalPathAttr(rawCode);
      const isDl = DIRECT_DOWNLOAD_EXT_RE.test(clean);
      const label = isDl ? `⬇️ ${code}` : code;
      const tip = isDl ? `클릭하여 바로 다운로드: ${clean}` : clean;
      return pushToken(
        `<button type="button" class="file-link-chip" data-file-path="${escapeHtml(clean)}" title="${escapeHtml(tip)}">${label}</button>`
      );
    }
    return pushToken(`<code>${code}</code>`);
  });

  // Markdown images ![alt](path)
  s = s.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, (_, alt, src) => {
    const cleanSrc = _unescapeBasicHtml(src);
    if (PICKLE_ATTACHMENT_PATH_RE.test(cleanSrc) && !cleanSrc.includes("..")) {
      const thumbUrl = cleanSrc.includes("thumb=") ? cleanSrc : `${cleanSrc}&thumb=1`;
      const altText = _unescapeBasicHtml(alt) || "이미지";
      return pushToken(
        `<button type="button" class="inline-img-btn" data-remote-img-url="${escapeHtml(cleanSrc)}" data-remote-img-alt="${escapeHtml(altText)}" title="${escapeHtml(altText || "클릭하여 원본 보기")}"><img src="${escapeHtml(thumbUrl)}" alt="${escapeHtml(altText)}" loading="lazy"></button>`
      );
    }
    if (isLocalViewablePath(cleanSrc)) {
      const clean = cleanLocalPathAttr(cleanSrc);
      const rawUrl = `/api/files/raw?path=${encodeURIComponent(clean)}`;
      const altText = _unescapeBasicHtml(alt);
      return pushToken(
        `<button type="button" class="inline-img-btn" data-file-path="${escapeHtml(clean)}" title="${escapeHtml(altText || clean)}"><img src="${escapeHtml(rawUrl)}" alt="${escapeHtml(altText)}" loading="lazy"></button>`
      );
    }
    return pushToken(`<span class="file-link-chip">${alt || escapeHtml(cleanSrc)}</span>`);
  });

  // Local file:// markdown links -> clickable chip opening #file-dialog or direct download
  s = s.replace(/\[([^\]]+)\]\((file:\/\/\/[^\s)]+)\)/g, (_, label, path) => {
    const rawPath = _unescapeBasicHtml(path);
    const decodedLabel = _unescapeBasicHtml(label);
    const renderedLabel = label.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    if (!isLocalViewablePath(rawPath)) {
      return pushToken(`<span class="file-link-chip">${renderedLabel}</span>`);
    }
    const clean = cleanLocalPathAttr(rawPath);
    const isDl = DIRECT_DOWNLOAD_EXT_RE.test(clean);
    const text = isDl && !decodedLabel.startsWith("⬇") ? `⬇️ ${label}` : label;
    const tip = isDl ? `클릭하여 바로 다운로드: ${clean}` : clean;
    return pushToken(
      `<button type="button" class="file-link-chip" data-file-path="${escapeHtml(clean)}" title="${escapeHtml(tip)}">${text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")}</button>`
    );
  });

  // Safe https/http links
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, url) => {
    const safeUrl = safeHttpUrl(_unescapeBasicHtml(url));
    const renderedLabel = label.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    if (!safeUrl) return renderedLabel;
    return pushToken(`<a href="${escapeHtml(safeUrl)}" target="_blank" rel="noopener noreferrer">${renderedLabel}</a>`);
  });

  // Bold on prose only (outside tokenized attributes/tags)
  s = s.replace(/\*\*((?:[^*]|\*(?!\*))+?)\*\*/g, "<strong>$1</strong>");
  const tokRe = new RegExp(`${tokPrefix}(\\d+)\\u0003`, "g");
  s = s.replace(tokRe, (_, idx) => tokens[Number(idx)] ?? "");
  return s;
}

const _mdCache = new Map();
const MAX_MD_CACHE = 350;
const SUPPORTS_FIELD_SIZING = typeof CSS !== "undefined" && Boolean(CSS.supports?.("field-sizing", "content"));

let lastTypingAt = 0;
function markUserTyping() {
  lastTypingAt = performance.now();
}

const _deferredWhileTyping = new Map();
let _typingIdleTimer = 0;

function _drainDeferredWhileTyping() {
  _typingIdleTimer = 0;
  const remain = 260 - (performance.now() - lastTypingAt);
  if (remain > 0) {
    _typingIdleTimer = setTimeout(_drainDeferredWhileTyping, remain);
    return;
  }
  const tasks = [..._deferredWhileTyping.values()];
  _deferredWhileTyping.clear();
  for (const taskFn of tasks) taskFn();
}

function deferWhileTyping(key, fn) {
  const remain = 260 - (performance.now() - lastTypingAt);
  if (remain <= 0) {
    fn();
    return;
  }
  _deferredWhileTyping.set(key, fn);
  if (!_typingIdleTimer) {
    _typingIdleTimer = setTimeout(_drainDeferredWhileTyping, remain);
  }
}

function scheduleTextareaResize(ta, maxPx = 160) {
  if (!ta || SUPPORTS_FIELD_SIZING) return;
  const val = ta.value || "";
  if (!val.includes("\n") && val.length < 24 && (!ta._lastAutoHeight || ta._lastAutoHeight === "auto")) {
    return;
  }
  if (ta._resizeRaf) return;
  ta._resizeRaf = requestAnimationFrame(() => {
    ta._resizeRaf = 0;
    if (!ta.isConnected) return;
    if (!ta.value) {
      if (ta._lastAutoHeight && ta._lastAutoHeight !== "auto") {
        ta.style.height = "auto";
        ta._lastAutoHeight = "auto";
      }
      return;
    }
    const prevLen = ta._prevLen || 0;
    const curLen = ta.value.length;
    ta._prevLen = curLen;
    if (curLen >= prevLen && ta.scrollHeight <= ta.clientHeight + 2) {
      return;
    }
    ta.style.height = "auto";
    const nextH = `${Math.min(ta.scrollHeight, maxPx)}px`;
    if (ta._lastAutoHeight !== nextH) {
      ta.style.height = nextH;
      ta._lastAutoHeight = nextH;
    } else {
      ta.style.height = nextH;
    }
  });
}

function resetTextareaHeight(ta) {
  if (!ta || SUPPORTS_FIELD_SIZING) return;
  if (ta._resizeRaf) {
    cancelAnimationFrame(ta._resizeRaf);
    ta._resizeRaf = 0;
  }
  ta._prevLen = 0;
  if (ta._lastAutoHeight !== "auto") {
    ta.style.height = "auto";
    ta._lastAutoHeight = "auto";
  }
}

function measureMdIndent(line) {
  let n = 0;
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (ch === " ") n += 1;
    else if (ch === "\t") n += 4;
    else break;
  }
  return n;
}

function renderEscapedMdLines(lines, blocks, { bqDepth = 0 } = {}) {
  const html = [];
  const listStack = [];
  let bqLines = [];

  const closeLists = () => {
    while (listStack.length) {
      const top = listStack.pop();
      if (top.liOpen) html.push("</li>");
      html.push(`</${top.tag}>`);
    }
  };

  const flushBlockquote = () => {
    if (!bqLines.length) return;
    const inner = renderEscapedMdLines(bqLines, blocks, { bqDepth: bqDepth + 1 });
    bqLines = [];
    if (inner) html.push(`<blockquote>${inner}</blockquote>`);
  };

  const closeAll = () => {
    flushBlockquote();
    closeLists();
  };

  const pushListItem = (tag, indent, contentEscaped, num = 1) => {
    while (listStack.length && indent < listStack[listStack.length - 1].indent) {
      const top = listStack.pop();
      if (top.liOpen) html.push("</li>");
      html.push(`</${top.tag}>`);
    }
    const top = listStack[listStack.length - 1];
    if (!top || indent >= top.indent + 2) {
      const startAttr = tag === "ol" && num !== 1 ? ` start="${num}"` : "";
      html.push(`<${tag}${startAttr}><li>${formatInlineMd(contentEscaped)}`);
      listStack.push({ tag, indent, liOpen: true, nextNum: num + 1 });
      return;
    }
    if (top.tag !== tag) {
      const popped = listStack.pop();
      if (popped.liOpen) html.push("</li>");
      html.push(`</${popped.tag}>`);
      const startAttr = tag === "ol" && num !== 1 ? ` start="${num}"` : "";
      html.push(`<${tag}${startAttr}><li>${formatInlineMd(contentEscaped)}`);
      listStack.push({ tag, indent, liOpen: true, nextNum: num + 1 });
      return;
    }
    if (top.liOpen) html.push("</li>");
    const valAttr = tag === "ol" && num !== top.nextNum ? ` value="${num}"` : "";
    html.push(`<li${valAttr}>${formatInlineMd(contentEscaped)}`);
    top.liOpen = true;
    top.nextNum = num + 1;
  };

  for (const line of lines) {
    const trimmed = line.trim();
    const blockMatch = trimmed.match(/^@@ACC_BLOCK_(\d+)@@$/);
    if (blockMatch) {
      closeAll();
      html.push(blocks[Number(blockMatch[1])] || "");
      continue;
    }

    if (bqDepth < 2) {
      const bqMatch = trimmed.match(/^&gt;(?:[ \t]+(.*)|$)$/);
      if (bqMatch) {
        closeLists();
        bqLines.push(bqMatch[1] ?? "");
        continue;
      }
    }
    flushBlockquote();

    if (!trimmed) {
      closeLists();
      continue;
    }
    if (/^[-*_]{3,}$/.test(trimmed)) {
      closeLists();
      html.push("<hr>");
      continue;
    }
    const hMatch = trimmed.match(/^(#{1,6})\s+(.+)$/);
    if (hMatch) {
      closeLists();
      const tag = hMatch[1].length >= 3 ? "h4" : "h3";
      html.push(`<${tag}>${formatInlineMd(hMatch[2])}</${tag}>`);
      continue;
    }
    const ulMatch = trimmed.match(/^[-*•]\s+(.+)$/);
    if (ulMatch) {
      pushListItem("ul", measureMdIndent(line), ulMatch[1]);
      continue;
    }
    const olMatch = trimmed.match(/^(\d+)\.\s+(.+)$/);
    if (olMatch) {
      const num = Number.parseInt(olMatch[1], 10);
      pushListItem("ol", measureMdIndent(line), olMatch[2], Number.isFinite(num) ? num : 1);
      continue;
    }
    closeLists();
    if (bqDepth === 0 && /^\*\*[^*]+\*\*:?$/.test(trimmed)) {
      html.push(`<p class="md-subheading">${formatInlineMd(trimmed)}</p>`);
    } else {
      html.push(`<p>${formatInlineMd(trimmed)}</p>`);
    }
  }
  closeAll();
  return html.join("");
}

function renderMarkdown(raw) {
  const text = String(raw ?? "").replace(/\r\n/g, "\n");
  if (!text.trim()) return "";
  const cached = _mdCache.get(text);
  if (cached !== undefined) return cached;

  // Extract fenced code blocks before escaping
  const blocks = [];
  const withPlaceholders = text.replace(/```([a-zA-Z0-9_.+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const idx = blocks.length;
    const cleanCode = code.replace(/\n$/, "");
    const lineCount = cleanCode ? cleanCode.split("\n").length : 0;
    const preHtml = `<pre><code>${escapeHtml(cleanCode)}</code></pre>`;
    if (lineCount > 12) {
      const metaLabel = lang ? `${escapeHtml(lang)} · ${lineCount}줄` : `${lineCount}줄`;
      blocks.push(
        `<div class="md-code-wrap is-collapsible is-collapsed" data-code-lines="${lineCount}" data-code-idx="${idx}">`
        + `<div class="md-code-head">`
        + `<span class="md-code-lang">${metaLabel}</span>`
        + `<button type="button" class="md-code-copy-btn" title="코드 복사">복사</button>`
        + `</div>`
        + `<div class="md-code-body">${preHtml}<div class="md-code-fade" aria-hidden="true"></div></div>`
        + `<button type="button" class="md-code-toggle-btn" aria-expanded="false">코드 전체 보기 (${lineCount}줄)</button>`
        + `</div>`
      );
    } else {
      blocks.push(preHtml);
    }
    return `\n@@ACC_BLOCK_${idx}@@\n`;
  });

  const lines = escapeHtml(withPlaceholders).split("\n");
  const out = renderEscapedMdLines(lines, blocks);
  if (_mdCache.size >= MAX_MD_CACHE) {
    _mdCache.delete(_mdCache.keys().next().value);
  }
  _mdCache.set(text, out);
  return out;
}

function parseChannel(ch) {
  if (!ch || ch === "all") return { kind: "all", id: "all" };
  if (ch.startsWith("room:")) return { kind: "room", id: ch.slice(5), channelId: ch };
  if (ch.startsWith("herdr:")) return { kind: "herdr", id: ch.slice(6), channelId: ch };
  if (ch.startsWith("agent:")) return { kind: "agent", id: ch.slice(6), channelId: ch.slice(6) };
  return { kind: "agent", id: ch, channelId: ch };
}

function getActiveAgent(channelKey = state.activeChannel) {
  const cur = parseChannel(channelKey);
  if (cur.kind !== "agent") return null;
  return state.agents.find((a) => a.id === cur.id) || null;
}

function getActiveHerdrPane(channelKey = state.activeChannel) {
  const cur = parseChannel(channelKey);
  if (cur.kind !== "herdr") return null;
  return state.herdrPanes.find((p) => p.pane_id === cur.id) || null;
}

function isDesktopViewport() {
  return window.innerWidth >= 1025;
}

function slotCountForLayout(layout = state.pcLayout) {
  if (layout === "2") return 2;
  if (layout === "3") return 3;
  if (layout === "4") return 4;
  return 1;
}

function isMultiSplitActive() {
  return isDesktopViewport() && state.activeView === "hub" && state.pcLayout !== "1";
}

function isOverviewWallActive() {
  return (
    isDesktopViewport()
    && state.activeView === "hub"
    && state.pcLayout === "1"
    && state.activeChannel === "all"
    && state.overviewMode === "wall"
  );
}

function normalizeWorkspaceTab(raw, idx = 0) {
  const layoutRaw = String(raw?.layout || "1").trim();
  const layout = layoutRaw === "2x2" ? "4" : (["1", "2", "3", "4"].includes(layoutRaw) ? layoutRaw : "1");
  const slots = Array.isArray(raw?.slots)
    ? raw.slots.map((s) => String(s || "").trim()).filter(Boolean).slice(0, 4)
    : [];
  const fRaw = Number.parseInt(raw?.focused_slot ?? 0, 10);
  const focused_slot = Number.isInteger(fRaw) ? Math.max(0, Math.min(3, fRaw)) : 0;
  return {
    id: String(raw?.id || `ws-${idx + 1}`).trim() || `ws-${idx + 1}`,
    name: String(raw?.name || "").trim().slice(0, 24) || `${idx + 1}번탭`,
    layout,
    slots,
    focused_slot,
  };
}

function normalizeWorkspacesPayload(raw) {
  const tabs = Array.isArray(raw?.tabs)
    ? raw.tabs.slice(0, 12).map((t, i) => normalizeWorkspaceTab(t, i))
    : [];
  const seen = new Set(tabs.map((t) => t.id));
  let active_id = String(raw?.active_id || "").trim();
  if (tabs.length && !seen.has(active_id)) active_id = tabs[0].id;
  if (!tabs.length) active_id = "";
  return { tabs, active_id };
}

function getActiveWorkspace() {
  if (!state.workspaces.length) return null;
  return state.workspaces.find((w) => w.id === state.activeWorkspaceId) || state.workspaces[0];
}

function persistWorkspacesLocal() {
  try {
    localStorage.setItem(PC_WORKSPACES_STORAGE_KEY, JSON.stringify(state.workspaces));
    localStorage.setItem(PC_ACTIVE_WS_STORAGE_KEY, state.activeWorkspaceId || "");
  } catch {
    // Ignore storage error
  }
}

function syncCurrentStateIntoActiveWorkspace() {
  if (!isDesktopViewport()) return;
  const ws = getActiveWorkspace();
  if (!ws) return;
  ws.layout = state.pcLayout;
  const slots = state.splitSlots.map((s) => String(s || "").trim()).filter(Boolean).slice(0, 4);
  const fIdx = Math.max(0, Math.min(3, Number(state.focusedSlot || 0)));
  if (ws.layout === "1" && state.activeChannel && state.activeChannel !== "all") {
    if (slots.length <= 1) {
      slots[0] = state.activeChannel;
    } else if (!slots.includes(state.activeChannel)) {
      slots[Math.min(fIdx, slots.length - 1)] = state.activeChannel;
    }
  }
  ws.slots = slots;
  ws.focused_slot = fIdx;
}

async function pushWorkspacesToServerNow() {
  if (!isDesktopViewport()) return;
  if (!state.workspaces.length) return;
  const payload = normalizeWorkspacesPayload({
    tabs: state.workspaces,
    active_id: state.activeWorkspaceId,
  });
  const sig = JSON.stringify(payload);
  if (sig === _lastSentWsSig) return;
  _lastSentWsSig = sig;
  try {
    await api("/api/workspaces", {
      method: "PUT",
      body: sig,
      keepalive: true,
    });
  } catch {
    _lastSentWsSig = "";
  }
}

window.addEventListener("pagehide", () => {
  if (_wsSaveTimer) {
    clearTimeout(_wsSaveTimer);
    _wsSaveTimer = null;
    pushWorkspacesToServerNow();
  }
});

function scheduleSaveWorkspacesToServer({ immediate = false } = {}) {
  if (_wsSaveTimer) {
    clearTimeout(_wsSaveTimer);
    _wsSaveTimer = null;
  }
  if (!isDesktopViewport()) return;
  if (immediate) {
    pushWorkspacesToServerNow();
    return;
  }
  _wsSaveTimer = setTimeout(() => {
    _wsSaveTimer = null;
    pushWorkspacesToServerNow();
  }, 350);
}

function buildDefaultWorkspaceFromLegacy() {
  const layout = ["1", "2", "3", "4"].includes(state.pcLayout) ? state.pcLayout : "1";
  const slots = state.splitSlots.map((s) => String(s || "").trim()).filter(Boolean).slice(0, 4);
  if (layout === "1" && state.activeChannel && state.activeChannel !== "all" && !slots.length) {
    slots.push(state.activeChannel);
  }
  return {
    id: "ws-1",
    name: "1번탭",
    layout,
    slots,
    focused_slot: Math.max(0, Math.min(3, Number(state.focusedSlot || 0))),
  };
}

function ensureWorkspacesInitialized(serverWorkspaces = null, { applyActiveTab = false } = {}) {
  const srvNorm = normalizeWorkspacesPayload(serverWorkspaces);
  let shouldPush = false;
  if (srvNorm.tabs.length > 0) {
    state.workspaces = srvNorm.tabs;
    const localId = state.activeWorkspaceId;
    state.activeWorkspaceId = srvNorm.tabs.some((t) => t.id === localId) ? localId : srvNorm.active_id;
    persistWorkspacesLocal();
  } else if (state.workspaces.length > 0) {
    const locNorm = normalizeWorkspacesPayload({
      tabs: state.workspaces,
      active_id: state.activeWorkspaceId,
    });
    state.workspaces = locNorm.tabs;
    state.activeWorkspaceId = locNorm.active_id;
    persistWorkspacesLocal();
    shouldPush = true;
  } else {
    const first = buildDefaultWorkspaceFromLegacy();
    state.workspaces = [first];
    state.activeWorkspaceId = first.id;
    persistWorkspacesLocal();
    shouldPush = true;
  }

  if (applyActiveTab && isDesktopViewport()) {
    const activeTab = getActiveWorkspace();
    if (activeTab) {
      state.pcLayout = activeTab.layout;
      state.splitSlots = [...activeTab.slots];
      state.focusedSlot = Math.max(0, Math.min(slotCountForLayout(activeTab.layout) - 1, activeTab.focused_slot || 0));
      try {
        localStorage.setItem(PC_LAYOUT_STORAGE_KEY, state.pcLayout);
        localStorage.setItem(PC_SLOTS_STORAGE_KEY, JSON.stringify(state.splitSlots.slice(0, 4)));
        localStorage.setItem(PC_FOCUSED_SLOT_STORAGE_KEY, String(state.focusedSlot));
      } catch {
        // Ignore storage error
      }
    }
  }
  if (shouldPush && isDesktopViewport()) {
    scheduleSaveWorkspacesToServer({ immediate: false });
  }
}

function getWorkspaceTabDotClass(tab) {
  const count = slotCountForLayout(tab.layout);
  const slotList = (tab.slots || []).slice(0, count);
  let hasWarn = false;
  for (const chKey of slotList) {
    const parsed = parseChannel(chKey);
    if (parsed.kind !== "herdr") continue;
    const p = state.herdrPanes.find((it) => it.pane_id === parsed.id);
    if (!p) continue;
    if (isHerdrPaneAttention(p)) return "is-err";
    if (String(p.agent_status || "").toLowerCase() === "working") hasWarn = true;
  }
  return hasWarn ? "is-warn" : "";
}

function renderWorkspaceTabsBar() {
  const bar = $("#workspace-tabs-bar");
  if (!bar) return;
  const visible = isDesktopViewport() && state.activeView === "hub" && state.workspaces.length > 0;
  bar.hidden = !visible;
  if (!visible) return;

  const canDelete = state.workspaces.length > 1;
  const tabsHtml = state.workspaces
    .map((tab) => {
      const isActive = tab.id === state.activeWorkspaceId;
      const dotCls = getWorkspaceTabDotClass(tab);
      const dotHtml = dotCls ? `<span class="ws-tab-dot ${dotCls}" aria-hidden="true"></span>` : "";
      const cnt = slotCountForLayout(tab.layout);
      const delHtml = canDelete
        ? `<button type="button" class="ws-tab-act ws-tab-del" data-ws-del="${escapeHtml(tab.id)}" title="탭 삭제" aria-label="탭 삭제">×</button>`
        : "";
      return `
        <div class="ws-tab ${isActive ? "is-active" : ""}" data-ws-tab="${escapeHtml(tab.id)}" role="tab" aria-selected="${isActive ? "true" : "false"}" title="클릭: 전환 · 더블클릭: 이름 변경">
          ${dotHtml}
          <span class="ws-tab-name">${escapeHtml(tab.name)}</span>
          <span class="ws-tab-count">${cnt}</span>
          <button type="button" class="ws-tab-act ws-tab-rename" data-ws-rename="${escapeHtml(tab.id)}" title="이름 변경" aria-label="이름 변경">✎</button>
          ${delHtml}
        </div>
      `;
    })
    .join("");
  const addHtml = state.workspaces.length < 12
    ? `<button type="button" id="btn-ws-add" class="ws-tab-add" title="새 작업 공간(탭) 추가">+ 탭 추가</button>`
    : "";
  const nextHtml = tabsHtml + addHtml;
  if (bar._lastHtml === nextHtml) return;
  bar._lastHtml = nextHtml;
  bar.innerHTML = nextHtml;

  for (const el of bar.querySelectorAll(".ws-tab[data-ws-tab]")) {
    el.addEventListener("click", (e) => {
      if (e.target.closest("[data-ws-rename], [data-ws-del]")) return;
      switchWorkspaceTab(el.dataset.wsTab);
    });
    el.addEventListener("dblclick", (e) => {
      if (e.target.closest("[data-ws-rename], [data-ws-del]")) return;
      renameWorkspaceTab(el.dataset.wsTab);
    });
  }
  for (const btn of bar.querySelectorAll("[data-ws-rename]")) {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      renameWorkspaceTab(btn.dataset.wsRename);
    });
  }
  for (const btn of bar.querySelectorAll("[data-ws-del]")) {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      deleteWorkspaceTab(btn.dataset.wsDel);
    });
  }
  bar.querySelector("#btn-ws-add")?.addEventListener("click", () => addWorkspaceTab());
}

function switchWorkspaceTab(wsId) {
  const target = state.workspaces.find((w) => w.id === wsId);
  if (!target) return;
  syncCurrentStateIntoActiveWorkspace();

  state.activeWorkspaceId = target.id;
  state.pcLayout = target.layout;
  state.splitSlots = [...target.slots];
  const count = slotCountForLayout(target.layout);
  state.focusedSlot = Math.max(0, Math.min(count - 1, Number(target.focused_slot || 0)));

  if (state.pcLayout === "1") {
    const ch = state.splitSlots[target.focused_slot || 0] || state.splitSlots[0];
    state.activeChannel = ch && (ch === "all" || isValidChannelKey(ch)) ? ch : pickInitialHerdrChannel();
  } else {
    ensureSplitSlotsFilled(count);
    target.slots = [...state.splitSlots];
    state.activeChannel = state.splitSlots[state.focusedSlot] || state.splitSlots[0] || pickInitialHerdrChannel();
  }
  saveActiveChannel(state.activeChannel);
  try {
    localStorage.setItem(PC_LAYOUT_STORAGE_KEY, state.pcLayout);
    localStorage.setItem(PC_SLOTS_STORAGE_KEY, JSON.stringify(state.splitSlots.slice(0, 4)));
    localStorage.setItem(PC_FOCUSED_SLOT_STORAGE_KEY, String(state.focusedSlot));
  } catch {
    // Ignore storage error
  }
  persistWorkspacesLocal();
  scheduleSaveWorkspacesToServer({ immediate: true });
  syncWorkspaceLayout({ forceScroll: true });
  renderSidebar();
  renderWorkspaceTabsBar();

  if (isMultiSplitActive()) {
    for (const chKey of state.splitSlots.slice(0, count)) {
      const p = parseChannel(chKey);
      if (p.kind === "herdr") loadHerdrHistory(p.id);
    }
  } else {
    const p = parseChannel(state.activeChannel);
    if (p.kind === "herdr") loadHerdrHistory(p.id);
  }
  focusActiveComposer();
}

function addWorkspaceTab() {
  if (state.workspaces.length >= 12) {
    alert("작업 공간 탭은 최대 12개까지 만들 수 있습니다.");
    return;
  }
  syncCurrentStateIntoActiveWorkspace();

  const usedNumbers = new Set();
  for (const w of state.workspaces) {
    const m = /^(\d+)번탭$/.exec(String(w.name || "").trim());
    if (m) usedNumbers.add(Number(m[1]));
  }
  let nextNum = 1;
  while (usedNumbers.has(nextNum)) nextNum += 1;

  const activeTab = getActiveWorkspace();
  const activeUsed = new Set(activeTab?.slots || []);
  const allCandidates = listOrderedSplitCandidates();
  const freshCandidates = allCandidates.filter((k) => !activeUsed.has(k));
  const pickedSlots = [...freshCandidates, ...allCandidates].filter((k, idx, arr) => arr.indexOf(k) === idx).slice(0, 2);

  const newTab = {
    id: `ws-${Date.now().toString(36)}`,
    name: `${nextNum}번탭`,
    layout: "2",
    slots: pickedSlots,
    focused_slot: 0,
  };
  state.workspaces.push(newTab);
  switchWorkspaceTab(newTab.id);
}

function renameWorkspaceTab(wsId) {
  const tab = state.workspaces.find((w) => w.id === wsId);
  if (!tab) return;
  const next = window.prompt("작업 공간(탭) 이름을 입력하세요 (최대 24자)", tab.name);
  if (next === null) return;
  const cleaned = next.trim().slice(0, 24);
  if (!cleaned) return;
  tab.name = cleaned;
  persistWorkspacesLocal();
  scheduleSaveWorkspacesToServer({ immediate: true });
  renderWorkspaceTabsBar();
}

function deleteWorkspaceTab(wsId) {
  if (state.workspaces.length <= 1) return;
  const idx = state.workspaces.findIndex((w) => w.id === wsId);
  if (idx < 0) return;
  const wasActive = state.workspaces[idx].id === state.activeWorkspaceId;
  state.workspaces.splice(idx, 1);
  if (wasActive) {
    const fallback = state.workspaces[Math.max(0, idx - 1)] || state.workspaces[0];
    switchWorkspaceTab(fallback.id);
    return;
  }
  persistWorkspacesLocal();
  scheduleSaveWorkspacesToServer({ immediate: true });
  renderWorkspaceTabsBar();
}

function savePcLayoutPrefs() {
  if (!isDesktopViewport()) return;
  try {
    localStorage.setItem(PC_LAYOUT_STORAGE_KEY, state.pcLayout);
    localStorage.setItem(PC_SLOTS_STORAGE_KEY, JSON.stringify(state.splitSlots.slice(0, 4)));
    localStorage.setItem(PC_FOCUSED_SLOT_STORAGE_KEY, String(state.focusedSlot));
  } catch {
    // Ignore storage quota / privacy mode errors
  }
  syncCurrentStateIntoActiveWorkspace();
  persistWorkspacesLocal();
  scheduleSaveWorkspacesToServer({ immediate: false });
  renderWorkspaceTabsBar();
}

function isValidChannelKey(chKey) {
  if (!chKey || chKey === "all") return false;
  const parsed = parseChannel(chKey);
  if (parsed.kind === "herdr") {
    return state.herdrPanes.some((p) => p.pane_id === parsed.id);
  }
  if (parsed.kind === "room") {
    return (state.rooms || []).some((r) => r.id === parsed.id);
  }
  return state.agents.some((a) => a.enabled && a.id === parsed.id);
}

function listOrderedSplitCandidates() {
  const ordered = [];
  const seen = new Set();
  const push = (k) => {
    if (!k || k === "all" || seen.has(k) || !isValidChannelKey(k)) return;
    seen.add(k);
    ordered.push(k);
  };
  if (state.activeChannel && state.activeChannel !== "all") {
    push(state.activeChannel);
  }
  const sorted = [...sortHerdrPanes(state.herdrPanes)].sort((a, b) => {
    const ar = herdrStatusMeta(a).rank;
    const br = herdrStatusMeta(b).rank;
    if (ar !== br) return ar - br;
    return 0;
  });
  for (const p of sorted) {
    push(`herdr:${p.pane_id}`);
  }
  for (const a of state.agents.filter((ag) => ag.enabled)) {
    push(`agent:${a.id}`);
  }
  return ordered;
}

function ensureSplitSlotsFilled(count = slotCountForLayout()) {
  const valid = [];
  const used = new Set();
  for (const k of state.splitSlots) {
    if (isValidChannelKey(k) && !used.has(k)) {
      used.add(k);
      valid.push(k);
    }
    if (valid.length >= count) break;
  }
  if (valid.length < count) {
    for (const cand of listOrderedSplitCandidates()) {
      if (!used.has(cand)) {
        used.add(cand);
        valid.push(cand);
      }
      if (valid.length >= count) break;
    }
  }
  while (valid.length < count) {
    valid.push("all");
  }
  state.splitSlots = valid;
  if (state.focusedSlot >= count || state.focusedSlot < 0) {
    state.focusedSlot = 0;
  }
  return valid;
}

function shortAgentLabel(ag) {
  return ag.name.split(" (")[0];
}

function monogramForAgent(ag) {
  const label = shortAgentLabel(ag);
  return label ? label.slice(0, 1) : "A";
}

function playAccTone(kind = "done") {
  if (typeof window === "undefined") return;
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    if (!_accAudioCtx) _accAudioCtx = new Ctx();
    if (_accAudioCtx.state === "suspended") _accAudioCtx.resume().catch(() => {});
    const now = _accAudioCtx.currentTime;
    const notes = kind === "attention" ? [880, 660] : kind === "test" ? [587.33, 880] : [523.25, 659.25];
    notes.forEach((freq, idx) => {
      const osc = _accAudioCtx.createOscillator();
      const gain = _accAudioCtx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + idx * 0.11);
      gain.gain.setValueAtTime(0.0001, now + idx * 0.11);
      gain.gain.exponentialRampToValueAtTime(0.06, now + idx * 0.11 + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + idx * 0.11 + 0.14);
      osc.connect(gain);
      gain.connect(_accAudioCtx.destination);
      osc.start(now + idx * 0.11);
      osc.stop(now + idx * 0.11 + 0.15);
    });
  } catch {
    // Ignore blocked Web Audio errors
  }
}

function syncSoundToggleBtn() {
  const btn = $("#btn-toggle-sound");
  if (!btn) return;
  btn.classList.toggle("is-on", soundEnabled);
  btn.setAttribute("aria-pressed", soundEnabled ? "true" : "false");
  btn.title = soundEnabled ? "완료·승인 알림음 (켜짐)" : "완료·승인 알림음 (꺼짐)";
}

function isHerdrPaneAttention(p) {
  if (!p) return false;
  const raw = String(p.agent_status || "").toLowerCase();
  return ["needs_input", "waiting", "approval", "blocked", "error"].includes(raw) || Boolean(state.herdrQuestions[p.pane_id]);
}

function getAttentionHerdrPanes() {
  return sortHerdrPanes(state.herdrPanes).filter((p) => isHerdrPaneAttention(p));
}

function syncAttentionAndTitle({ notify = false } = {}) {
  const attentionPanes = getAttentionHerdrPanes();
  const workingPanes = state.herdrPanes.filter((p) => String(p.agent_status || "").toLowerCase() === "working");
  const curAttIds = new Set(attentionPanes.map((p) => p.pane_id));
  const curWorkIds = new Set(workingPanes.map((p) => p.pane_id));

  const chip = $("#btn-attention-jump");
  if (chip) {
    if (!attentionPanes.length) {
      chip.hidden = true;
      chip.textContent = "";
    } else {
      const first = splitHerdrLabel(attentionPanes[0]).name;
      chip.hidden = false;
      chip.textContent = attentionPanes.length === 1
        ? `⚠️ 확인 1 · ${first}`
        : `⚠️ 확인 ${attentionPanes.length} · ${first} 외 ${attentionPanes.length - 1}`;
      chip.title = `확인 필요: ${attentionPanes.map((p) => splitHerdrLabel(p).name).join(", ")}`;
    }
  }

  if (attentionPanes.length > 0) {
    document.title = `(${attentionPanes.length} 확인필요) ${BASE_DOC_TITLE}`;
  } else if (workingPanes.length > 0) {
    document.title = `[${workingPanes.length} 작업중] ${BASE_DOC_TITLE}`;
  } else {
    document.title = BASE_DOC_TITLE;
  }

  if (notify && _hasInitializedSoundBaseline) {
    const newAtt = attentionPanes.filter((p) => !_prevAttentionPaneIds.has(p.pane_id));
    if (newAtt.length > 0) {
      if (soundEnabled) playAccTone("attention");
      if (document.hidden && typeof Notification !== "undefined" && Notification.permission === "granted") {
        const names = newAtt.map((p) => splitHerdrLabel(p).name).join(", ");
        try {
          new Notification("지휘실 확인 필요", { body: `${names} 터미널이 승인 또는 응답을 기다리고 있습니다.` });
        } catch {
          // Ignore notification constructor error
        }
      }
    } else {
      const newlyDone = [..._prevWorkingPaneIds].some((pid) => {
        if (curWorkIds.has(pid)) return false;
        const p = state.herdrPanes.find((it) => it.pane_id === pid);
        return p && ["done", "idle"].includes(String(p.agent_status || "").toLowerCase());
      });
      if (newlyDone && soundEnabled) {
        playAccTone("done");
      }
    }
  }

  _prevAttentionPaneIds = curAttIds;
  _prevWorkingPaneIds = curWorkIds;
  _hasInitializedSoundBaseline = true;
}

function findCockpitAccountForPane(pane) {
  const accounts = state.cockpit?.accounts;
  if (!Array.isArray(accounts) || !accounts.length || !pane) return null;
  const exactEmail = String(pane.account_email || "").trim().toLowerCase();
  if (exactEmail) {
    const hit = accounts.find((acc) => String(acc?.email || "").trim().toLowerCase() === exactEmail);
    if (hit) return hit;
  }
  const explicitPrefix = String(pane.account || "").trim().toLowerCase();
  if (explicitPrefix) {
    const hit = accounts.find((acc) => String(acc?.email || "").split("@")[0].toLowerCase() === explicitPrefix);
    if (hit) return hit;
  }
  const { name } = splitHerdrLabel(pane);
  const rawToken = String(name || pane.display_name || "")
    .trim()
    .split(/\s+/)[0]
    .toLowerCase();
  if (!rawToken) return null;
  return accounts.find((acc) => String(acc?.email || "").split("@")[0].toLowerCase() === rawToken) || null;
}

function getTranscriptUsageMeta(pane) {
  const u = pane?.transcript_usage;
  if (!u || typeof u !== "object") return null;
  const turns = Number(u.user_turns || 0);
  const steps = Number(u.steps || 0);
  const fullKb = Number(u.full_kb || 0);
  const pct = Number(u.pct || 0);
  const level = String(u.level || "ok");
  const action = String(u.recommended_action || "");
  const cls = level === "critical" ? "is-crit" : level === "warn" ? "is-warn" : "";
  const pillText = level === "critical"
    ? `새 대화 권장 · ${turns}턴 (${pct}%)`
    : level === "warn"
    ? `압축 권장 · ${turns}턴 (${pct}%)`
    : `대화 ${turns}턴 · ${pct}%`;
  const tooltip = `대화량 ${turns}턴 · ${steps}스텝 · ${fullKb}KB (임계치 ${pct}%)`;
  return { turns, steps, fullKb, pct, level, action, cls, pillText, tooltip };
}

function getSidebarConvBadgeHtml(pane) {
  const meta = getTranscriptUsageMeta(pane);
  if (!meta || meta.level === "ok") return "";
  const label = meta.level === "critical" ? "새대화" : "압축";
  return `<span class="sidebar-conv-badge ${meta.cls}" title="${escapeHtml(meta.tooltip)}">${label}</span>`;
}

function renderConvThresholdBanner(pane) {
  const banner = $("#conv-threshold-banner");
  if (!banner) return;
  const meta = getTranscriptUsageMeta(pane);
  if (!pane || !meta || meta.level === "ok") {
    banner.hidden = true;
    return;
  }
  const dismissKey = `${pane.pane_id}:${pane.session_id || ""}:${meta.level}`;
  if (state.dismissedConvThresholds[dismissKey]) {
    banner.hidden = true;
    return;
  }
  banner.classList.toggle("is-crit", meta.level === "critical");
  const badge = $("#conv-threshold-badge");
  const text = $("#conv-threshold-text");
  const compactBtn = $("#btn-conv-compact");
  const newBtn = $("#btn-conv-new");
  if (badge) {
    badge.textContent = meta.level === "critical" ? "새 대화 권장" : "대화 압축 권장";
  }
  if (text) {
    text.textContent = meta.level === "critical"
      ? `대화량 ${meta.turns}턴 (${meta.steps}스텝 · ${meta.fullKb}KB) — 크레딧 절감을 위해 작업 마무리 후 새 대화(/new)를 권장합니다.`
      : `대화량 ${meta.turns}턴 (${meta.steps}스텝 · ${meta.fullKb}KB) — 대화가 길어지고 있습니다. 진행 중이면 /compact를 권장합니다.`;
  }
  if (compactBtn) compactBtn.hidden = meta.level === "critical" ? false : false;
  if (newBtn) newBtn.hidden = false;
  banner.dataset.dismissKey = dismissKey;
  banner.hidden = false;
}

function getSidebarQuotaBadgeHtml(pane) {
  const acc = findCockpitAccountForPane(pane);
  if (!acc) return "";
  const isClaude = /claude|sonnet|opus/i.test(String(pane.model || ""));
  const weeklyMetric = getCockpitMetric(acc, isClaude ? "claude:weekly" : "gemini:weekly") || getCockpitMetric(acc, "gemini:weekly");
  const shortMetric = getCockpitMetric(acc, isClaude ? "claude:5h" : "gemini:5h");
  const wkPct = weeklyMetric ? getCockpitUsablePct(acc, weeklyMetric.key) : -1;
  const h5Pct = shortMetric ? getCockpitUsablePct(acc, shortMetric.key) : -1;

  let text = "";
  let cls = "is-ok";
  if (weeklyMetric) {
    if (wkPct <= 0 || weeklyMetric.summary_exhausted) {
      text = "한도";
      cls = "is-zero";
    } else if (h5Pct === 0) {
      text = "5h대기";
      cls = "is-low";
    } else {
      text = `${wkPct}%`;
      cls = wkPct <= 20 ? "is-low" : wkPct <= 50 ? "is-mid" : "is-ok";
    }
  } else if (shortMetric && h5Pct >= 0) {
    text = h5Pct <= 0 ? "한도" : `${h5Pct}%`;
    cls = h5Pct <= 0 ? "is-zero" : h5Pct <= 20 ? "is-low" : h5Pct <= 50 ? "is-mid" : "is-ok";
  } else {
    return "";
  }

  const fmtPct = (v) => (v >= 0 ? `${v}%` : "-");
  const gemWk = getCockpitUsablePct(acc, "gemini:weekly");
  const gem5h = getCockpitUsablePct(acc, "gemini:5h");
  const cWk = getCockpitUsablePct(acc, "claude:weekly");
  const c5h = getCockpitUsablePct(acc, "claude:5h");
  const tip = `${acc.email} · Gemini 주간 ${fmtPct(gemWk)} (5h ${fmtPct(gem5h)}) · Claude 주간 ${fmtPct(cWk)} (5h ${fmtPct(c5h)})`;
  return `<span class="sidebar-quota-pill ${cls}" title="${escapeHtml(tip)}">${escapeHtml(text)}</span>`;
}

function navigateToChannel(nextCh) {
  if (!nextCh) return;
  if (state.activeView !== "hub") {
    switchMainView("hub");
  }
  if (nextCh === "all") {
    state.activeChannel = "all";
    saveActiveChannel(state.activeChannel);
    if (isDesktopViewport()) {
      state.pcLayout = "1";
      state.overviewMode = "wall";
      savePcLayoutPrefs();
    }
    if (queuedSubmitState && queuedSubmitState.channelSnapshot !== state.activeChannel) {
      cancelQueuedSubmit();
    }
    syncWorkspaceLayout();
    renderSidebar();
    closeMobileSidebar();
    return;
  }

  if (isMultiSplitActive()) {
    const curSlots = state.splitSlots.slice(0, slotCountForLayout());
    const existingIdx = curSlots.indexOf(nextCh);
    if (existingIdx >= 0) {
      state.focusedSlot = existingIdx;
      state.activeChannel = nextCh;
      saveActiveChannel(state.activeChannel);
      savePcLayoutPrefs();
      updateSplitFocusClasses();
      renderSidebar();
    } else {
      state.splitSlots[state.focusedSlot] = nextCh;
      state.activeChannel = nextCh;
      saveActiveChannel(state.activeChannel);
      savePcLayoutPrefs();
      renderSidebar();
      renderSplitSlot(state.focusedSlot, { forceScroll: true });
      const parsed = parseChannel(nextCh);
      if (parsed.kind === "herdr") {
        loadHerdrHistory(parsed.id);
      }
    }
    closeMobileSidebar();
    focusActiveComposer();
    return;
  }

  state.activeChannel = nextCh;
  saveActiveChannel(state.activeChannel);
  savePcLayoutPrefs();
  if (queuedSubmitState && queuedSubmitState.channelSnapshot !== state.activeChannel) {
    cancelQueuedSubmit();
  }
  syncWorkspaceLayout();
  renderSidebar();
  renderMessages({ forceScroll: true });
  closeMobileSidebar();
  focusActiveComposer();
  const parsed = parseChannel(state.activeChannel);
  if (parsed.kind === "herdr") {
    loadHerdrHistory(parsed.id);
  }
}

function herdrStatusMeta(pane) {
  const raw = String(pane?.agent_status || "idle").toLowerCase();
  if (pane?.agent === "shell" || raw === "shell") {
    return { label: "터미널", headLabel: "일반 터미널", cls: "is-shell", rank: 4, color: "#64748b" };
  }
  if (raw === "working") {
    return { label: "작업중", headLabel: "작업 중", cls: "is-warn", rank: 0, color: "var(--warn)" };
  }
  if (["needs_input", "waiting", "approval", "blocked", "error"].includes(raw)) {
    return {
      label: raw === "error" ? "오류" : "확인필요",
      headLabel: raw === "error" ? "오류" : "확인 필요",
      cls: "is-err",
      rank: 1,
      color: "var(--danger)",
    };
  }
  if (raw === "done") {
    return {
      label: "완료",
      headLabel: "완료",
      cls: "is-ok",
      rank: 2,
      color: pane?.agent === "pi" ? "#a855f7" : "var(--ok)",
    };
  }
  return {
    label: "대기",
    headLabel: "대기",
    cls: "",
    rank: 3,
    color: pane?.agent === "pi" ? "#a855f7" : "#34d399",
  };
}

function sortHerdrPanes(panes) {
  return [...panes].sort((a, b) => {
    const tDiff = (a.tab_order ?? 999) - (b.tab_order ?? 999);
    if (tDiff !== 0) return tDiff;
    return (a.pane_order ?? 999) - (b.pane_order ?? 999);
  });
}

function splitHerdrLabel(pane) {
  const rawTitle = (pane.title || "").trim();
  const m = rawTitle.match(/^\[([^\]]+)\]\s*agy$/i);
  const terminalName = String(pane.terminal_name || pane.pane_label || pane.workspace_label || "").trim();
  const accountPrefix = String(pane.account || "").trim();
  const name = m
    ? m[1]
    : terminalName
    ? (pane.machine ? `${pane.machine} · ${terminalName}` : terminalName)
    : pane.machine
    ? (accountPrefix ? `${pane.machine} · ${accountPrefix}` : pane.machine)
    : accountPrefix
    ? accountPrefix
    : pane.agent === "pi"
    ? "OmO"
    : rawTitle || pane.agent;
  const model = (pane.model || "").trim();
  const task = (pane.task_title || "").trim();
  const sub = model && task ? `${model} · ${task}` : model || task;
  return { name, model, task, sub };
}

function safeCssColor(color, fallback = "#6366f1") {
  const c = String(color ?? "").trim();
  if (/^#[0-9a-fA-F]{3,8}$/.test(c) || /^var\(--[a-zA-Z0-9_-]+\)$/.test(c)) return c;
  return fallback;
}

function avatarStyle(color) {
  const safe = safeCssColor(color);
  return `background: color-mix(in srgb, ${safe} 18%, transparent); color: ${safe};`;
}

function renderSidebar() {
  const activeAgents = state.agents.filter((a) => a.enabled);
  const disabledAgents = state.agents.filter((a) => !a.enabled);
  const multiActive = isMultiSplitActive();
  const visibleSlots = multiActive ? state.splitSlots.slice(0, slotCountForLayout()) : [];
  const slotMap = new Map();
  visibleSlots.forEach((ch, idx) => {
    if (ch && ch !== "all" && !slotMap.has(ch)) slotMap.set(ch, idx);
  });
  const focusedKey = multiActive ? visibleSlots[state.focusedSlot] : state.activeChannel;

  const rightMetaHtml = (chKey, tagCls, tagText) => {
    const slotIdx = slotMap.get(chKey);
    const badgeHtml = slotIdx !== undefined ? `<span class="slot-badge" title="${slotIdx + 1}번 분할 창">${slotIdx + 1}</span>` : "";
    const addHtml = chKey !== "all"
      ? `<span role="button" tabindex="0" class="sidebar-split-add-btn" data-split-add="${escapeHtml(chKey)}" title="분할 화면에 추가" aria-label="분할 화면에 추가">+</span>`
      : "";
    return `<span class="sidebar-right-meta">${badgeHtml}<span class="agent-tag ${tagCls}">${escapeHtml(tagText)}</span>${addHtml}</span>`;
  };

  const allSelected = !multiActive && state.activeChannel === "all";
  const allHtml = `
    <button type="button" class="agent-item ${allSelected ? "is-selected" : ""}" data-channel="all">
      <span class="agent-left">
        <span class="avatar-chip" style="${avatarStyle("var(--brand)")}">✦</span>
        <span class="agent-text"><span class="agent-name">전체</span></span>
      </span>
      <span class="agent-tag">${activeAgents.length + state.herdrPanes.length}</span>
    </button>
  `;

  const rowHtml = (ag) => {
    const chKey = `agent:${ag.id}`;
    const st = state.agentStatus[ag.id];
    const tagClass =
      st?.status === "ok"
        ? "is-ok"
        : st?.status === "auth_required"
        ? "is-warn"
        : st?.status === "error"
        ? "is-err"
        : "";
    const tagText =
      st?.status === "auth_required"
        ? "로그인"
        : st?.status === "error"
        ? "오류"
        : DRIVER_LABELS[ag.driver] || ag.driver;
    const color = ag.color || "#d97757";
    const inSplit = slotMap.has(chKey);
    const isSel = focusedKey === chKey;

    return `
      <button type="button" class="agent-item ${inSplit ? "is-in-split" : ""} ${isSel ? "is-selected" : ""}" data-channel="${escapeHtml(chKey)}">
        <span class="agent-left">
          <span class="avatar-chip" style="${avatarStyle(color)}">${escapeHtml(monogramForAgent(ag))}</span>
          <span class="agent-text"><span class="agent-name">${escapeHtml(shortAgentLabel(ag))}</span></span>
        </span>
        ${rightMetaHtml(chKey, tagClass, tagText)}
      </button>
    `;
  };

  const bindListHandlers = (container) => {
    if (!container) return;
    for (const addBtn of container.querySelectorAll(".sidebar-split-add-btn[data-split-add]")) {
      const triggerAdd = (e) => {
        e.preventDefault();
        e.stopPropagation();
        addChannelToSplit(addBtn.dataset.splitAdd);
      };
      addBtn.addEventListener("click", triggerAdd);
      addBtn.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") triggerAdd(e);
      });
    }

    for (const btn of container.querySelectorAll(".agent-item[data-channel]")) {
      btn.addEventListener("click", () => {
        navigateToChannel(btn.dataset.channel);
      });
    }
  };

  const agentListEl = $("#agent-list");
  const nextAgentHtml = allHtml + activeAgents.map(rowHtml).join("");
  if (agentListEl && agentListEl._lastHtml !== nextAgentHtml) {
    agentListEl._lastHtml = nextAgentHtml;
    agentListEl.innerHTML = nextAgentHtml;
    bindListHandlers(agentListEl);
  }

  const waitGroup = $("#disabled-agents-group");
  const disabledListEl = $("#disabled-agent-list");
  if (disabledAgents.length) {
    waitGroup.hidden = false;
    $("#disabled-agents-summary").textContent = `대기 중 (${disabledAgents.length})`;
    const nextDisHtml = disabledAgents.map(rowHtml).join("");
    if (disabledListEl && disabledListEl._lastHtml !== nextDisHtml) {
      disabledListEl._lastHtml = nextDisHtml;
      disabledListEl.innerHTML = nextDisHtml;
      bindListHandlers(disabledListEl);
    }
  } else {
    waitGroup.hidden = true;
  }

  // Render Herdr panes in exact workspace -> tab -> pane order, grouped by tab
  const sortedPanes = sortHerdrPanes(state.herdrPanes);
  $("#herdr-count").textContent = String(sortedPanes.length);

  const tabGroups = [];
  const groupIndex = new Map();
  for (const p of sortedPanes) {
    const tKey = p.tab_id || "__default__";
    if (!groupIndex.has(tKey)) {
      groupIndex.set(tKey, tabGroups.length);
      tabGroups.push({ tabId: tKey, label: p.tab_label || "", panes: [] });
    }
    tabGroups[groupIndex.get(tKey)].panes.push(p);
  }

  const herdrHtml = tabGroups
    .map((grp) => {
      const head = grp.label
        ? `<div class="herdr-tab-group-head"><span>${escapeHtml(grp.label)}</span><span>${grp.panes.length}</span></div>`
        : "";
      const rows = grp.panes
        .map((p) => {
          const chKey = `herdr:${p.pane_id}`;
          const st = herdrStatusMeta(p);
          const isOmo = p.agent === "pi";
          const isShell = p.agent === "shell";
          const glyph = isOmo ? "Om" : isShell ? "$_" : ">_";
          const { name, model, task, sub } = splitHerdrLabel(p);
          const subHtml = model && task
            ? `<span class="agent-subline"><span class="agent-model-label">${escapeHtml(model)}</span><span class="agent-task-sep"> · ${escapeHtml(task)}</span></span>`
            : model
            ? `<span class="agent-subline"><span class="agent-model-label">${escapeHtml(model)}</span></span>`
            : task
            ? `<span class="agent-subline">${escapeHtml(task)}</span>`
            : "";
          const inSplit = slotMap.has(chKey);
          const isSel = focusedKey === chKey;
          return `
            <button type="button" class="agent-item ${inSplit ? "is-in-split" : ""} ${isSel ? "is-selected" : ""}" data-channel="${escapeHtml(chKey)}" title="${escapeHtml(p.title)} (${escapeHtml(p.pane_id)}) · ${escapeHtml(st.headLabel)}${sub ? ` · ${escapeHtml(sub)}` : ""}">
              <span class="agent-left">
                <span class="avatar-chip" style="${avatarStyle(st.color)}">${glyph}</span>
                <span class="agent-text">
                  <span class="agent-name-row">
                    <span class="agent-name">${escapeHtml(name)}</span>
                    ${getSidebarQuotaBadgeHtml(p)}
                    ${getSidebarConvBadgeHtml(p)}
                  </span>
                  ${subHtml}
                </span>
              </span>
              ${rightMetaHtml(chKey, st.cls, st.label)}
            </button>
          `;
        })
        .join("");
      return head + rows;
    })
    .join("");
  const herdrListEl = $("#herdr-list");
  const nextHerdrHtml = herdrHtml || `<div class="agent-subline" style="padding:8px 10px;">실행 중인 Herdr 팬 없음</div>`;
  if (herdrListEl && herdrListEl._lastHtml !== nextHerdrHtml) {
    const prevHerdrScroll = herdrListEl.scrollTop;
    herdrListEl._lastHtml = nextHerdrHtml;
    herdrListEl.innerHTML = nextHerdrHtml;
    herdrListEl.scrollTop = prevHerdrScroll;
    bindListHandlers(herdrListEl);
  }

  renderGroupRoomsSidebar();
  renderBroadcastBar();
  if (typeof syncComposerEffortBar === "function") syncComposerEffortBar();
}

function renderBroadcastBar() {
  const activeOnes = state.agents.filter((a) => a.enabled);
  const cur = parseChannel(state.activeChannel);
  $("#broadcast-bar").innerHTML = activeOnes
    .map(
      (a) => `
      <label class="checkbox-inline">
        <input type="checkbox" class="bc-target" value="${escapeHtml(a.id)}" ${cur.kind === "agent" && cur.id === a.id ? "checked" : ""}>
        <span>${escapeHtml(shortAgentLabel(a))}</span>
      </label>
    `
    )
    .join("");
}

function syncComposerTargetBar() {
  const input = $("#prompt-input");
  if (!input) return;
  const cur = parseChannel(state.activeChannel);

  if (cur.kind === "all") {
    input.placeholder = "지시나 질문 입력…";
  } else if (cur.kind === "room") {
    const room = (state.rooms || []).find((r) => r.id === cur.id);
    input.placeholder = room ? `${room.name} 단톡방에 메시지 입력 (@멘션 또는 @all)…` : "단톡방에 메시지 입력…";
  } else if (cur.kind === "herdr") {
    const pane = getActiveHerdrPane();
    const { name } = pane ? splitHerdrLabel(pane) : { name: cur.id };
    input.placeholder = pane?.agent === "shell"
      ? `${name} 터미널에 명령 입력 (예: agy -c, ls)…`
      : `${name} 에게 지시 입력…`;
  } else {
    const ag = getActiveAgent();
    input.placeholder = ag ? `${ag.name} 에게 지시 입력…` : "지시나 질문 입력…";
  }
  if (typeof syncComposerEffortBar === "function") syncComposerEffortBar();
  if (typeof renderRoomMentionBar === "function") renderRoomMentionBar();
}

function isHerdrPaneBusy(pane, channelId) {
  if (!pane) return false;
  if (pane.agent_status === "working") return true;
  if (!channelId) return false;
  return state.messages.some((m) => m.channel_id === channelId && m.status === "streaming");
}

async function interruptHerdrPane(paneId, triggerBtn = null) {
  if (!paneId) return;
  const prevText = triggerBtn ? triggerBtn.textContent : "";
  if (triggerBtn) {
    triggerBtn.disabled = true;
    triggerBtn.textContent = "중단 중…";
  }
  try {
    await api(`/api/herdr/panes/${encodeURIComponent(paneId)}/interrupt`, { method: "POST" });
  } catch (err) {
    alert(`작업 중단 실패: ${err.message}`);
  } finally {
    if (triggerBtn) {
      triggerBtn.disabled = false;
      triggerBtn.textContent = prevText || "중단";
    }
  }
}

const SLASH_COMMANDS_BY_AGENT = {
  agy: ["/usage", "/model", "/compact", "/new", "/clear"],
  pi: ["/model", "/efforts", "/compact", "/new"],
};

const EFFORT_LEVEL_DESC = {
  minimal: "매우 짧은 추론 (~1k 토큰)",
  low: "가벼운 추론 (~2k 토큰)",
  medium: "보통 추론 (~8k 토큰)",
  high: "깊은 추론 (~16k 토큰)",
  xhigh: "확장 추론 (~32k 토큰)",
  max: "최대 추론",
  off: "추론 끄기",
};

function getAllowedSlashCommandsForPane(pane) {
  return SLASH_COMMANDS_BY_AGENT[pane?.agent] || [];
}

function parseHerdrSlashInput(raw) {
  const text = String(raw || "").trim();
  if (!text.startsWith("/")) return { base: "", full: "" };
  const parts = text.split(/\s+/);
  const base = (parts[0] || "").toLowerCase();
  if (base === "/efforts") {
    const arg = parts.slice(1).join(" ").trim().toLowerCase();
    return { base, full: arg ? `${base} ${arg}` : base };
  }
  if (parts.length === 1 && ["/usage", "/model", "/new", "/clear", "/compact"].includes(base)) {
    return { base, full: base };
  }
  return { base: "", full: "" };
}

function syncStageHeader() {
  const cur = parseChannel(state.activeChannel);
  const avatar = $("#active-agent-avatar");

  const activePane = cur.kind === "herdr" ? getActiveHerdrPane() : null;
  const allowedSlash = cur.kind === "herdr" ? getAllowedSlashCommandsForPane(activePane) : [];
  const showHerdrSlash = allowedSlash.length > 0;
  $("#broadcast-bar").hidden = cur.kind !== "all";
  const convPill = $("#conv-usage-pill");
  if (convPill) convPill.hidden = true;
  const convBanner = $("#conv-threshold-banner");
  if (convBanner && cur.kind !== "herdr") convBanner.hidden = true;
  const pickleQrBtn = $("#btn-pickle-qr");
  if (pickleQrBtn) {
    const ag = cur.kind === "agent" ? getActiveAgent() : null;
    const isPickleAgent = Boolean(ag && (["cherry", "macaron", "jelly"].includes(ag.id) || ag.driver === "pickle_sse"));
    pickleQrBtn.hidden = !isPickleAgent;
    if (isPickleAgent && ag) {
      const pSess = state.pickleSessions?.[ag.id];
      pickleQrBtn.textContent = pSess?.connected ? "🔑 피클 연결됨" : "🔑 피클 QR 연결";
    }
  }
  const clearRoomBtn = $("#btn-clear-room");
  if (clearRoomBtn) clearRoomBtn.hidden = cur.kind !== "room";
  const editRoomBtn = $("#btn-edit-room");
  if (editRoomBtn) editRoomBtn.hidden = cur.kind !== "room";
  const stopRoomBtn = $("#btn-stop-room");
  if (stopRoomBtn) {
    const rSt = cur.kind === "room" ? state.roomStatuses?.[cur.id] : null;
    stopRoomBtn.hidden = !(cur.kind === "room" && rSt?.running);
  }
  const swBtn = $("#btn-switch-account");
  if (swBtn) swBtn.hidden = !(cur.kind === "herdr" && activePane?.agent === "agy");
  const stopBtn = $("#btn-stop-herdr");
  if (stopBtn) {
    stopBtn.hidden = !(cur.kind === "herdr" && isHerdrPaneBusy(activePane, state.activeChannel));
  }
  $("#btn-view-terminal").hidden = cur.kind !== "herdr";
  const slashMenuBtn = $("#btn-slash-menu");
  slashMenuBtn.hidden = !showHerdrSlash;
  if (showHerdrSlash) {
    slashMenuBtn.title = activePane?.agent === "pi"
      ? "터미널 명령 (/model, /efforts, /compact, /new)"
      : "터미널 명령 (/usage, /model, /compact, /new)";
    const usageCmdBtn = $("#btn-cmd-usage");
    const modelCmdBtn = $("#btn-cmd-model");
    const effortsCmdBtn = $("#btn-cmd-efforts");
    const compactCmdBtn = $("#btn-cmd-compact");
    const newCmdBtn = $("#btn-cmd-new");
    if (usageCmdBtn) usageCmdBtn.hidden = !allowedSlash.includes("/usage");
    if (modelCmdBtn) modelCmdBtn.hidden = !allowedSlash.includes("/model");
    if (effortsCmdBtn) effortsCmdBtn.hidden = !allowedSlash.includes("/efforts");
    if (compactCmdBtn) compactCmdBtn.hidden = !allowedSlash.includes("/compact");
    if (newCmdBtn) newCmdBtn.hidden = !allowedSlash.includes("/new");
  } else {
    $("#slash-cmd-popover").hidePopover?.();
  }
  $("#btn-new-conv").hidden = true;
  const ovModeBtn = $("#btn-overview-mode");
  if (ovModeBtn) {
    ovModeBtn.hidden = !(isDesktopViewport() && state.pcLayout === "1" && cur.kind === "all");
    ovModeBtn.textContent = state.overviewMode === "wall" ? "타임라인 보기" : "카드 월 보기";
  }

  if (cur.kind === "all") {
    avatar.textContent = "✦";
    avatar.setAttribute("style", avatarStyle("var(--brand)"));
    $("#active-agent-name").textContent = isOverviewWallActive() ? "전체 · PC 실시간 관제" : "전체";
    $("#active-agent-meta").textContent = isOverviewWallActive()
      ? `Herdr ${state.herdrPanes.length}개 터미널 · 모델/상태/최근 출력 한눈에 보기`
      : "에이전트 또는 Herdr 터미널을 선택하세요";
    $("#btn-health-check").disabled = true;
    $("#btn-edit-active").disabled = true;
    $("#auth-banner").hidden = true;
    const convMeta = getTranscriptUsageMeta(activePane);
    const convPill = $("#conv-usage-pill");
    if (convPill) {
      if (convMeta) {
        convPill.className = `conv-usage-pill ${convMeta.cls}`.trim();
        convPill.textContent = convMeta.pillText;
        convPill.title = convMeta.tooltip;
        convPill.hidden = false;
      } else {
        convPill.hidden = true;
      }
    }
    renderConvThresholdBanner(activePane);
    renderQuestionCard();
    renderStepsBar();
    syncComposerTargetBar();
    return;
  }

  if (cur.kind === "herdr") {
    const pane = getActiveHerdrPane();
    const st = herdrStatusMeta(pane);
    const isOmo = pane?.agent === "pi";
    const isShell = pane?.agent === "shell";
    avatar.textContent = isOmo ? "Om" : isShell ? "$_" : ">_";
    avatar.setAttribute("style", avatarStyle(st.color));

    const { name, sub } = pane ? splitHerdrLabel(pane) : { name: cur.id, sub: "" };
    $("#active-agent-name").textContent = name;
    $("#active-agent-meta").textContent = pane
      ? `${pane.pane_id} · ${st.headLabel}${sub ? ` · ${sub}` : ""}`
      : cur.id;
    $("#btn-health-check").disabled = true;
    $("#btn-edit-active").disabled = true;
    $("#auth-banner").hidden = true;
    const convMeta = getTranscriptUsageMeta(activePane);
    const convPill = $("#conv-usage-pill");
    if (convPill) {
      if (convMeta) {
        convPill.className = `conv-usage-pill ${convMeta.cls}`.trim();
        convPill.textContent = convMeta.pillText;
        convPill.title = convMeta.tooltip;
        convPill.hidden = false;
      } else {
        convPill.hidden = true;
      }
    }
    renderConvThresholdBanner(activePane);
    renderQuestionCard();
    renderStepsBar();
    syncComposerTargetBar();
    return;
  }

  if (cur.kind === "room") {
    const room = (state.rooms || []).find((r) => r.id === cur.id);
    const rSt = state.roomStatuses?.[cur.id];
    avatar.textContent = "💬";
    avatar.setAttribute("style", avatarStyle("#6366f1"));
    $("#active-agent-name").textContent = room ? room.name : "단톡방";
    const modeLabel = room?.mode === "debate" ? `토론(최대 ${room?.max_rounds || 2}바퀴)` : "지목형";
    $("#active-agent-meta").textContent = rSt?.running
      ? `진행 중 (${rSt.round}/${rSt.max_rounds}바퀴) · ${rSt.current_speaker || "응답 대기"}`
      : `${room?.members?.length || 0}명 참여 · ${modeLabel}${room?.topic ? ` · ${room.topic}` : ""}`;
    $("#btn-health-check").disabled = true;
    $("#btn-edit-active").disabled = true;
    $("#auth-banner").hidden = true;
    renderQuestionCard();
    renderStepsBar();
    syncComposerTargetBar();
    return;
  }

  const ag = getActiveAgent();
  if (!ag) {
    renderQuestionCard();
    renderStepsBar();
    syncComposerTargetBar();
    return;
  }

  const color = ag.color || "#d97757";
  avatar.textContent = monogramForAgent(ag);
  avatar.setAttribute("style", avatarStyle(color));

  $("#active-agent-name").textContent = ag.name;
  const st = state.agentStatus[ag.id];
  const convId = state.conversations[ag.id];
  let metaText = ag.driver === "git_poll"
    ? `Git ${ag.poll_interval_min || 5}분 주기 감시`
    : ag.herdr_match
    ? `Herdr ${ag.herdr_match} 직결`
    : `로컬 실행`;
  if (st?.status === "ok") metaText += " · 정상";
  if (st?.status === "auth_required") metaText += " · 로그인 필요";

  $("#active-agent-meta").textContent = metaText;

  $("#btn-new-conv").hidden = !(ag.driver === "local_agy" && convId);
  $("#btn-health-check").disabled = false;
  $("#btn-edit-active").disabled = false;

  if (st?.status === "auth_required") {
    $("#auth-banner-agent").textContent = ag.name;
    $("#auth-banner").hidden = false;
  } else {
    $("#auth-banner").hidden = true;
  }
  syncComposerTargetBar();
  renderStepsBar();
}

function renderWelcomeStage(cur, channelKey = state.activeChannel) {
  const ag = getActiveAgent(channelKey);
  const pane = getActiveHerdrPane(channelKey);
  let glyph = "✦";
  let color = "var(--brand)";
  let title = "지휘실";
  let desc = "좌측에서 에이전트나 Herdr 터미널을 골라 대화를 시작하세요.";
  let prompts = QUICK_PROMPTS.all;

  if (cur.kind === "agent" && ag) {
    glyph = monogramForAgent(ag);
    color = ag.color || "#d97757";
    title = ag.name;
    desc = ag.description || "메시지를 보내 바로 대화를 시작하세요.";
    prompts = QUICK_PROMPTS[ag.id] || QUICK_PROMPTS.muse;
  } else if (cur.kind === "herdr" && pane) {
    const isOmo = pane.agent === "pi";
    const isShell = pane.agent === "shell";
    glyph = isOmo ? "Om" : isShell ? "$_" : ">_";
    color = isOmo ? "#a855f7" : isShell ? "#64748b" : "#34d399";
    const { name, sub } = splitHerdrLabel(pane);
    title = name;
    desc = sub || `${pane.pane_id} · ${pane.cwd || "터미널 세션"}`;
    prompts = isShell ? QUICK_PROMPTS.shell : QUICK_PROMPTS.herdr;
  }

  const chipsHtml =
    cur.kind === "all"
      ? ""
      : `<div class="quick-prompts">${prompts
          .map((p) => `<button type="button" class="quick-chip" data-quick="${escapeHtml(p)}">${escapeHtml(p)}</button>`)
          .join("")}</div>`;

  return `
    <section class="welcome-stage">
      <span class="avatar-chip is-lg" style="${avatarStyle(color)}">${escapeHtml(glyph)}</span>
      <h3>${escapeHtml(title)}</h3>
      <p class="welcome-desc">${escapeHtml(desc)}</p>
      ${chipsHtml}
    </section>
  `;
}

function resolveSenderBadge(sender, meta = null) {
  if (meta && meta.sender_label) {
    const lbl = String(meta.sender_label);
    const clr = String(meta.sender_color || "#6366f1");
    let glyph = lbl.slice(0, 1) || "🤖";
    if (sender === "relay") glyph = "🧭";
    else if (sender.startsWith("agent:")) {
      const ag = state.agents.find((a) => a.id === sender.slice(6));
      if (ag) glyph = monogramForAgent(ag);
    } else if (sender.startsWith("herdr:")) {
      glyph = ">_";
    }
    return { label: lbl, glyph, color: clr };
  }
  if (sender === "relay") return { label: "재미", glyph: "🧭", color: "#3b82f6" };
  const agId = sender.startsWith("agent:") ? sender.slice(6) : sender;
  const ag = state.agents.find((a) => a.id === agId);
  if (ag) return { label: shortAgentLabel(ag), glyph: monogramForAgent(ag), color: ag.color || "#d97757" };
  if (sender.startsWith("herdr:")) {
    const pid = sender.slice(6);
    const pane = state.herdrPanes.find((p) => p.pane_id === pid);
    return { label: pane?.display_name || pid, glyph: ">_", color: "#34d399" };
  }
  if (sender === "OmO" || sender.startsWith("OmO")) return { label: sender, glyph: "Om", color: "#a855f7" };
  return { label: sender, glyph: ">_", color: "#34d399" };
}

async function loadHerdrHistory(paneId, { limit = 30 } = {}) {
  const hadHistoryBefore = Boolean(state.herdrHistory[paneId]);
  try {
    const res = await api(`/api/herdr/panes/${encodeURIComponent(paneId)}/history?limit=${limit}`);
    state.herdrHistory[paneId] = res;
    state.herdrQuestions[paneId] = res.pending_question || null;
    if ("task_steps" in res) {
      state.herdrSteps[paneId] = res.task_steps || null;
    }
    const chKey = `herdr:${paneId}`;
    deferWhileTyping(`hist:${paneId}`, () => {
      const cur = parseChannel(state.activeChannel);
      if (cur.kind === "herdr" && cur.id === paneId && !isMultiSplitActive() && !isOverviewWallActive()) {
        renderMessages({ forceScroll: !hadHistoryBefore });
        renderQuestionCard();
        renderStepsBar();
      }
      if (isMultiSplitActive()) {
        refreshSplitSlotsByChannel(chKey, { forceScroll: !hadHistoryBefore });
      }
      if (isOverviewWallActive()) {
        renderOverviewWall();
      }
    });
  } catch {
    // Ignore transient pane errors
  }
}

function _getQuestionDraft(paneId, pq) {
  const key = `${paneId}:${pq.step_index ?? 0}`;
  if (!state.questionDrafts[key]) {
    state.questionDrafts[key] = pq.questions.map(() => ({ selected: [], otherText: "" }));
  }
  return state.questionDrafts[key];
}

function openTerminalDialogForPane(paneId, titleSuffix = "") {
  const pane = state.herdrPanes.find((p) => p.pane_id === paneId);
  if (!pane) return;
  $("#terminal-dialog-title").textContent = `${splitHerdrLabel(pane).name} (${pane.pane_id})${titleSuffix}`;
  const dlg = $("#terminal-dialog");
  dlg.showModal();
  dlg.focus({ preventScroll: true });
  loadTerminalScreen(pane.pane_id);
  startTerminalLive(pane.pane_id);
}

function openTerminalDialogForActivePane(titleSuffix = "") {
  const pane = getActiveHerdrPane();
  if (!pane) return;
  openTerminalDialogForPane(pane.pane_id, titleSuffix);
}

function renderStepsBarInto(bar, channelKey) {
  if (!bar) return;
  const cur = parseChannel(channelKey);
  if (cur.kind !== "herdr") {
    if (bar.dataset.stepsSig !== "none") {
      bar.dataset.stepsSig = "none";
      bar.hidden = true;
      bar.classList.remove("is-expanded");
      bar.innerHTML = "";
    }
    return;
  }

  const pane = getActiveHerdrPane(channelKey);
  if (pane && (pane.agent_status === "idle" || pane.agent_status === "done")) {
    if (bar.dataset.stepsSig !== "none") {
      bar.dataset.stepsSig = "none";
      bar.hidden = true;
      bar.classList.remove("is-expanded");
      bar.innerHTML = "";
    }
    return;
  }

  const data = state.herdrSteps[cur.id];
  const steps = Array.isArray(data?.steps) ? data.steps : [];
  if (!steps.length) {
    if (bar.dataset.stepsSig !== "none") {
      bar.dataset.stepsSig = "none";
      bar.hidden = true;
      bar.classList.remove("is-expanded");
      bar.innerHTML = "";
    }
    return;
  }

  const doneCount = Number(data.done ?? steps.filter((s) => s.status === "done").length);
  const totalCount = Number(data.total ?? steps.length);
  const pct = totalCount > 0 ? Math.min(100, Math.round((doneCount / totalCount) * 100)) : 0;
  const fallbackStep = [...steps].reverse().find((s) => s.status === "done") || steps[0];
  const summaryTitle = data.current || fallbackStep?.title || "단계 진행 중";
  const expanded = Boolean(state.herdrStepsExpanded[cur.id]);
  const nextSig = `${cur.id}|${doneCount}/${totalCount}|${summaryTitle}|${expanded ? 1 : 0}|${steps.map((s) => s.status).join("")}`;
  if (bar.dataset.stepsSig === nextSig) return;
  bar.dataset.stepsSig = nextSig;

  bar.hidden = false;
  bar.classList.toggle("is-expanded", expanded);

  const listHtml = expanded
    ? `
      <ul class="steps-list scroller">
        ${steps
          .map((s) => {
            const cls = s.status === "done" ? "is-done" : s.status === "in_progress" ? "is-in-progress" : "is-pending";
            const icon = s.status === "done" ? "✓" : s.status === "in_progress" ? "●" : "○";
            return `<li class="step-item ${cls}"><span class="step-item-icon" aria-hidden="true">${icon}</span><span class="step-item-title">${escapeHtml(s.title)}</span></li>`;
          })
          .join("")}
      </ul>
    `
    : "";

  bar.innerHTML = `
    <button type="button" class="steps-summary-btn" aria-expanded="${expanded ? "true" : "false"}">
      <span class="steps-dot" aria-hidden="true"></span>
      <span class="steps-count-pill">${doneCount}/${totalCount}</span>
      <span class="steps-current-title">${escapeHtml(summaryTitle)}</span>
      <span class="steps-chevron" aria-hidden="true">▾</span>
    </button>
    <div class="steps-progress-track"><div class="steps-progress-fill" style="width:${pct}%"></div></div>
    ${listHtml}
  `;

  bar.querySelector(".steps-summary-btn")?.addEventListener("click", () => {
    state.herdrStepsExpanded[cur.id] = !expanded;
    renderStepsBarInto(bar, channelKey);
  });
}

function renderStepsBar() {
  renderStepsBarInto($("#herdr-steps-bar"), state.activeChannel);
}

function renderQuestionCardInto(box, channelKey) {
  if (!box) return;
  const cur = parseChannel(channelKey);
  const pq = cur.kind === "herdr" ? state.herdrQuestions[cur.id] : null;
  if (!pq || !Array.isArray(pq.questions) || !pq.questions.length) {
    if (box.dataset.qSig !== "none") {
      box.dataset.qSig = "none";
      box.hidden = true;
      box.innerHTML = "";
    }
    return;
  }

  const paneId = cur.id;
  const draft = pq.kind === "approval" ? null : _getQuestionDraft(paneId, pq);
  const qSig = `${paneId}|${pq.kind || "q"}|${pq.prompt_id || ""}|${pq.step_index ?? ""}|${pq.title || ""}|${JSON.stringify(draft || [])}`;
  if (box.dataset.qSig === qSig) return;
  box.dataset.qSig = qSig;

  if (pq.kind === "approval") {
    box.hidden = false;
    const opts = pq.questions?.[0]?.options || [];
    const btnsHtml = opts
      .map((opt, oi) => {
        const isReject = /\b(no|cancel|deny)\b|거절|취소/i.test(opt);
        const btnCls = oi === 0 ? "btn-primary" : isReject ? "btn-danger-quiet" : "btn-quiet";
        return `<button type="button" class="btn btn-sm approval-opt-btn ${btnCls}" data-opt-idx="${oi}">${oi + 1}. ${escapeHtml(opt)}</button>`;
      })
      .join("");

    box.innerHTML = `
      <div class="question-card-head">
        <span class="question-card-title">⚠️ 실행 승인 필요</span>
        <button type="button" class="btn btn-quiet btn-sm btn-q-open-term">터미널 보기</button>
      </div>
      ${pq.detail ? `<pre class="approval-detail-pre scroller">${escapeHtml(pq.detail)}</pre>` : ""}
      <div class="question-title">${escapeHtml(pq.title || pq.questions?.[0]?.question || "실행 승인")}</div>
      <div class="approval-actions">${btnsHtml}</div>
    `;

    box.querySelector(".btn-q-open-term")?.addEventListener("click", () => openTerminalDialogForPane(paneId, " · 실행 승인"));

    for (const btn of box.querySelectorAll(".approval-opt-btn")) {
      btn.addEventListener("click", async () => {
        const oi = Number(btn.dataset.optIdx);
        const allBtns = [...box.querySelectorAll(".approval-opt-btn")];
        allBtns.forEach((b) => {
          b.disabled = true;
        });
        btn.textContent = "전송 중…";
        try {
          const res = await api(`/api/herdr/panes/${encodeURIComponent(paneId)}/answer-question`, {
            method: "POST",
            body: JSON.stringify({
              kind: "approval",
              selected_index: oi,
              default_index: pq.default_index ?? 0,
            }),
          });
          if (res.pending_question) {
            state.herdrQuestions[paneId] = res.pending_question;
          } else {
            state.herdrQuestions[paneId] = null;
            setTimeout(() => loadHerdrHistory(paneId), 500);
          }
          renderQuestionCardInto(box, channelKey);
          refreshSplitSlotsByChannel(channelKey);
        } catch (err) {
          alert(`승인 응답 전송 실패: ${err.message}`);
          renderQuestionCardInto(box, channelKey);
        }
      });
    }
    return;
  }

  box.hidden = false;

  const blocksHtml = pq.questions
    .map((q, qi) => {
      const d = draft[qi] || { selected: [], otherText: "" };
      const isMulti = Boolean(q.is_multi_select);
      const optsHtml = (q.options || [])
        .map((opt, oi) => {
          const selected = d.selected.includes(oi);
          const mark = isMulti ? (selected ? "[✓]" : "[ ]") : selected ? "●" : "○";
          return `
            <button type="button" class="q-opt-btn ${selected ? "is-selected" : ""}" data-qi="${qi}" data-oi="${oi}">
              <span class="q-opt-mark">${mark}</span>
              <span>${escapeHtml(opt)}</span>
            </button>
          `;
        })
        .join("");
      return `
        <div class="question-block">
          <div class="question-title">${pq.questions.length > 1 ? `${qi + 1}. ` : ""}${escapeHtml(q.question)}</div>
          <div class="question-mode-hint">${isMulti ? "복수 선택 가능 · 선택 후 아래 전송 클릭" : "하나 선택"}</div>
          <div class="q-options-list">${optsHtml}</div>
          <input type="text" class="q-other-input" data-qi="${qi}" placeholder="직접 입력 (Other — 선택사항)" value="${escapeHtml(d.otherText || "")}">
        </div>
      `;
    })
    .join("");

  box.innerHTML = `
    <div class="question-card-head">
      <span class="question-card-title">⚡ 선택 필요 (${pq.questions.length}개 질문)</span>
      <button type="button" class="btn btn-quiet btn-sm btn-q-open-term">터미널에서 직접 조작</button>
    </div>
    ${blocksHtml}
    <div class="question-card-foot">
      <button type="button" class="btn btn-primary btn-sm btn-q-submit">선택 전송</button>
      <button type="button" class="btn btn-quiet btn-sm btn-q-cancel">취소 (Esc)</button>
    </div>
  `;

  for (const btn of box.querySelectorAll(".q-opt-btn")) {
    btn.addEventListener("click", () => {
      const qi = Number(btn.dataset.qi);
      const oi = Number(btn.dataset.oi);
      const q = pq.questions[qi];
      const d = draft[qi];
      d.otherText = "";
      if (q.is_multi_select) {
        if (d.selected.includes(oi)) d.selected = d.selected.filter((x) => x !== oi);
        else d.selected = [...d.selected, oi].sort((a, b) => a - b);
      } else {
        d.selected = [oi];
      }
      renderQuestionCardInto(box, channelKey);
    });
  }

  for (const inp of box.querySelectorAll(".q-other-input")) {
    inp.addEventListener("input", () => {
      const qi = Number(inp.dataset.qi);
      draft[qi].otherText = inp.value;
      if (inp.value.trim()) {
        draft[qi].selected = [];
        for (const ob of box.querySelectorAll(`.q-opt-btn[data-qi="${qi}"]`)) {
          ob.classList.remove("is-selected");
        }
      }
    });
  }

  box.querySelector(".btn-q-open-term")?.addEventListener("click", () => openTerminalDialogForPane(paneId, " · 선택 조작"));

  box.querySelector(".btn-q-cancel")?.addEventListener("click", async () => {
    await api(`/api/herdr/panes/${encodeURIComponent(paneId)}/keys`, {
      method: "POST",
      body: JSON.stringify({ keys: ["Escape"] }),
    }).catch(() => {});
    state.herdrQuestions[paneId] = null;
    renderQuestionCardInto(box, channelKey);
    refreshSplitSlotsByChannel(channelKey);
  });

  const submitBtn = box.querySelector(".btn-q-submit");
  submitBtn?.addEventListener("click", async () => {
    const missing = pq.questions.findIndex((_q, qi) => !draft[qi].selected.length && !draft[qi].otherText.trim());
    if (missing >= 0) {
      alert(`${missing + 1}번 질문에서 보기를 고르거나 직접 입력해 주세요.`);
      return;
    }
    submitBtn.disabled = true;
    submitBtn.textContent = "전송 중…";
    try {
      const res = await api(`/api/herdr/panes/${encodeURIComponent(paneId)}/answer-question`, {
        method: "POST",
        body: JSON.stringify({
          questions: pq.questions,
          answers: draft.map((d) => ({ selected_indices: d.selected, other_text: d.otherText.trim() })),
        }),
      });
      if (res.still_pending) {
        state.herdrQuestions[paneId] = res.pending_question || pq;
        openTerminalDialogForPane(paneId, " · 확인 필요");
      } else {
        state.herdrQuestions[paneId] = null;
        renderQuestionCardInto(box, channelKey);
        refreshSplitSlotsByChannel(channelKey);
        loadHerdrHistory(paneId);
      }
    } catch (err) {
      alert(`선택 전송 실패: ${err.message}`);
    } finally {
      if (submitBtn.isConnected) {
        submitBtn.disabled = false;
        submitBtn.textContent = "선택 전송";
      }
    }
  });
}

function renderQuestionCard() {
  renderQuestionCardInto($("#herdr-question-card"), state.activeChannel);
}

function mergeHerdrWithHistory(dbMsgs, histMsgs) {
  if (!histMsgs?.length) return dbMsgs;
  if (!dbMsgs?.length) return histMsgs;

  const convIdOf = (msg) => String(msg?.meta?.conversation_id || "").trim();
  const stepKeyOf = (msg) => {
    const st = msg?.meta?.step_index;
    if (!Number.isInteger(st) || st < 0) return "";
    const conv = convIdOf(msg);
    return conv ? `${conv}:${st}` : "";
  };

  const seenSteps = new Set();
  const seenTextByConv = new Map();
  const histTimeByStep = new Map();
  for (const h of histMsgs) {
    const sk = stepKeyOf(h);
    if (sk && Number(h.created_at || 0) > 0) {
      histTimeByStep.set(sk, Number(h.created_at));
    }
  }
  const dedupeKey = (msg) => {
    const prefix = msg.sender === "user" ? "u" : "a";
    const norm = String(msg.content || "")
      .replace(/^\s*(?:[▸▶▼▾]\s*)?Thought for[^\n]*(?:\n+|$)/i, "")
      .replace(/(^|\n)\s*#{1,6}\s+/g, "$1")
      .replace(/[`*_~]/g, "")
      .replace(/\s*\[첨부 파일:[^\]]*\]\s*$/g, "")
      .replace(/\s+/g, " ")
      .trim()
      .slice(0, 120);
    return `${prefix}:${norm}`;
  };
  for (const m of dbMsgs) {
    const sk = stepKeyOf(m);
    if (sk) seenSteps.add(sk);
    const dk = dedupeKey(m);
    let convs = seenTextByConv.get(dk);
    if (!convs) {
      convs = new Set();
      seenTextByConv.set(dk, convs);
    }
    convs.add(convIdOf(m));
  }
  const extraHist = histMsgs.filter((h) => {
    const sk = stepKeyOf(h);
    if (sk && seenSteps.has(sk)) return false;
    const convs = seenTextByConv.get(dedupeKey(h));
    if (convs) {
      const hConv = convIdOf(h);
      if (!hConv || convs.has("") || convs.has(hConv)) return false;
    }
    return true;
  });
  const effectiveTs = (m) => {
    let ts = Number(m.created_at || 0);
    if (m.sender !== "user" && m.status !== "streaming") {
      const sk = stepKeyOf(m);
      if (sk && histTimeByStep.has(sk)) {
        ts = Math.max(ts, histTimeByStep.get(sk));
      } else if (Number(m.meta?.duration_ms || 0) > 0 && ts > 0) {
        ts += Number(m.meta.duration_ms) / 1000;
      }
    }
    return ts;
  };
  return [...extraHist.map((m, idx) => ({ m, idx, src: 0 })), ...dbMsgs.map((m, idx) => ({ m, idx, src: 1 }))]
    .sort((a, b) => {
      const ta = effectiveTs(a.m);
      const tb = effectiveTs(b.m);
      if (ta > 0 && tb > 0 && Math.abs(ta - tb) >= 0.001) {
        return ta - tb;
      }
      if (a.src !== b.src) return a.src - b.src;
      return a.idx - b.idx;
    })
    .map((entry) => entry.m);
}

const TERMINAL_SCREEN_LINES = 500;
const TERM_PURE_RULE_RE = /^\s*[╭╰┌└├]?[─━═┄┅┈┉╌╍⎯\-_=]{10,}[╮╯┐┘┤]?\s*$/;
const TERM_INLINE_RULE_RE = /([─━═┄┅┈┉╌╍⎯])\1{7,}/g;

function renderTerminalHtml(text) {
  const lines = String(text || "").split("\n");
  const chunks = [];
  let prevWasRule = false;
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    if (TERM_PURE_RULE_RE.test(line)) {
      chunks.push(`<span class="term-rule" aria-hidden="true"></span>`);
      prevWasRule = true;
      continue;
    }
    if (i > 0 && !prevWasRule) {
      chunks.push("\n");
    }
    const compactLine = line.replace(TERM_INLINE_RULE_RE, "$1$1$1$1");
    chunks.push(escapeHtml(compactLine));
    prevWasRule = false;
  }
  return chunks.join("");
}

function setTerminalPreContent(pre, rawText) {
  if (!pre) return false;
  const next = String(rawText ?? "");
  if (pre.dataset.rawText === next) return false;
  pre.dataset.rawText = next;
  pre.innerHTML = renderTerminalHtml(next);
  return true;
}

function renderLiveCardHtml(liveData, fallbackText = "") {
  const toolLabel = liveData?.tool_label || fallbackText || "작업 진행 중…";
  const elapsed = Number(liveData?.elapsed_sec || 0);
  const elapsedStr = elapsed > 0 ? `${Math.floor(elapsed / 60)}분 ${elapsed % 60}초` : "실시간";
  return `
    <div class="live-card">
      <div class="live-status-row">
        <span class="live-dot" aria-hidden="true"></span>
        <span class="live-tool-label">${escapeHtml(toolLabel)}</span>
        <span class="live-elapsed">${escapeHtml(elapsedStr)}</span>
      </div>
    </div>
  `;
}

function isMessageVisibleInActiveChannel(channelId) {
  const cur = parseChannel(state.activeChannel);
  return cur.kind === "all" || cur.channelId === channelId;
}

const _pendingLivePatches = new Map();
let _livePatchTimer = 0;
let _livePatchRaf = 0;
let _herdrRenderedStatusMap = new Map();

function _flushPendingLivePatches() {
  _livePatchRaf = 0;
  if (!_pendingLivePatches.size) return;
  const remainingMs = 175 - (performance.now() - lastTypingAt);
  if (remainingMs > 0) {
    if (!_livePatchTimer) {
      _livePatchTimer = setTimeout(() => {
        _livePatchTimer = 0;
        if (!_livePatchRaf) _livePatchRaf = requestAnimationFrame(_flushPendingLivePatches);
      }, remainingMs);
    }
    return;
  }

  const entries = [..._pendingLivePatches.entries()];
  _pendingLivePatches.clear();

  for (const [messageId, liveData] of entries) {
    const msg = state.messages.find((m) => String(m.id) === String(messageId));
    if (!state.liveStreams[messageId] || (msg && msg.status !== "streaming")) {
      continue;
    }
    const escId = CSS.escape(String(messageId));
    const rows = [
      ...document.querySelectorAll(`#chat-inner .msg-row[data-msg-id="${escId}"]`),
      ...document.querySelectorAll(`#multi-stage .split-chat-inner .msg-row[data-msg-id="${escId}"]`),
    ];
    if (!rows.length) continue;

    const toolLabel = liveData?.tool_label || "작업 진행 중…";
    const elapsed = Number(liveData?.elapsed_sec || 0);
    const elapsedStr = elapsed > 0 ? `${Math.floor(elapsed / 60)}분 ${elapsed % 60}초` : "실시간";

    for (const row of rows) {
      const docEl = row.querySelector(".msg-doc");
      if (!docEl) continue;
      const feed = row.closest(".chat-feed, .split-chat-feed");
      const wasNearBottom = feed ? (feed.scrollHeight - feed.scrollTop - feed.clientHeight < 90) : false;

      const card = docEl.querySelector(".live-card");
      if (card) {
        card.querySelector(".live-tail-pre")?.remove();
        const labelEl = card.querySelector(".live-tool-label");
        const elapsedEl = card.querySelector(".live-elapsed");
        if (labelEl) labelEl.textContent = toolLabel;
        if (elapsedEl) elapsedEl.textContent = elapsedStr;
      } else {
        docEl.innerHTML = renderLiveCardHtml(liveData);
      }
      const parentInner = row.closest("#chat-inner, .split-chat-inner");
      if (parentInner) parentInner._lastRenderHtml = "";
      if (feed && wasNearBottom) {
        feed.scrollTop = feed.scrollHeight;
      }
    }
  }
}

function patchLiveMessage(messageId, liveData) {
  const escId = CSS.escape(String(messageId));
  const exists = Boolean(
    document.querySelector(`#chat-inner .msg-row[data-msg-id="${escId}"]`)
    || document.querySelector(`#multi-stage .split-chat-inner .msg-row[data-msg-id="${escId}"]`)
  );
  if (!exists) return false;
  _pendingLivePatches.set(String(messageId), liveData);
  if (!_livePatchRaf && !_livePatchTimer) {
    _livePatchRaf = requestAnimationFrame(_flushPendingLivePatches);
  }
  return true;
}

function buildChannelMessagesHtml(channelKey, { maxMessages = 0 } = {}) {
  const cur = parseChannel(channelKey);
  const dbVisible =
    cur.kind === "all"
      ? state.messages
      : state.messages.filter((m) => m.channel_id === cur.channelId);

  const histInfo = cur.kind === "herdr" ? state.herdrHistory[cur.id] : null;
  const allVisible =
    cur.kind === "herdr" && histInfo?.messages?.length
      ? mergeHerdrWithHistory(dbVisible, histInfo.messages)
      : dbVisible;

  let visible = allVisible;
  let hiddenCount = 0;
  if (maxMessages > 0 && allVisible.length > maxMessages && !state.splitShowAll[channelKey]) {
    hiddenCount = allVisible.length - maxMessages;
    visible = allVisible.slice(-maxMessages);
  }

  if (!visible.length) {
    if (cur.kind === "herdr" && histInfo?.kind === "screen" && histInfo.screen_text?.trim()) {
      return `
        <section class="terminal-inline-card">
          <div class="terminal-inline-head">
            <span>현재 터미널 화면 (${escapeHtml(cur.id)})</span>
            <button type="button" class="btn btn-quiet btn-sm btn-refresh-inline-screen">새로고침</button>
          </div>
          <pre class="file-pre terminal-pre scroller" data-raw-text="${escapeHtml(histInfo.screen_text)}">${renderTerminalHtml(histInfo.screen_text)}</pre>
        </section>
      `;
    }
    return renderWelcomeStage(cur, channelKey);
  }

  const hasTranscriptHistory = cur.kind === "herdr" && visible.some((m) => m.meta?.from_transcript);
  const dividerHtml = hiddenCount > 0
    ? `<button type="button" class="history-divider-pill btn-split-show-more" data-show-more="${escapeHtml(channelKey)}">이전 대화 ${hiddenCount}건 더 보기</button>`
    : hasTranscriptHistory
    ? `<div class="history-divider-pill">터미널 기존 대화 최근 ${visible.filter((m) => m.meta?.from_transcript).length}건 불러옴</div>`
    : "";

  let lastAgentIdx = -1;
  for (let i = visible.length - 1; i >= 0; i -= 1) {
    const vm = visible[i];
    if (vm && vm.sender !== "system" && vm.sender !== "user") {
      lastAgentIdx = i;
      break;
    }
  }

  const rowsHtml = visible
    .map((m, idx) => {
      if (m.sender === "system") {
        return `
          <div class="msg-row is-system" data-msg-id="${m.id}">
            <div class="msg-system-pill">${formatInlineMd(escapeHtml(m.content))} · ${fmtTime(m.created_at)}</div>
          </div>
        `;
      }
      if (m.sender === "user") {
        const meta = cur.kind === "all" ? `나 → ${m.target_agent} · ${fmtTime(m.created_at)}` : fmtTime(m.created_at);
        const atts = Array.isArray(m.meta?.attachments) ? m.meta.attachments : [];
        const attHtml = atts.length
          ? `<div class="msg-attachments">${atts
              .map((a) =>
                a.kind === "image" && a.raw_url
                  ? `<button type="button" class="msg-att-thumb" data-file-path="${escapeHtml(a.path)}" title="${escapeHtml(a.name)}"><img src="${escapeHtml(a.raw_url)}" alt="${escapeHtml(a.name)}" loading="lazy"></button>`
                  : `<button type="button" class="msg-att-chip" data-file-path="${escapeHtml(a.path)}">📎 ${escapeHtml(a.name)}</button>`
              )
              .join("")}</div>`
          : "";
        return `
          <article class="msg-row is-user" data-msg-id="${m.id}">
            <div class="msg-header"><span>${escapeHtml(meta)}</span></div>
            <div class="msg-bubble-user">${escapeHtml(m.content)}${attHtml}</div>
          </article>
        `;
      }
      const badge = resolveSenderBadge(m.sender, m.meta);
      const errCls = m.status === "error" ? "is-error" : "";
      const liveInfo = m.status === "streaming" ? state.liveStreams[m.id] : null;
      const isStreaming = Boolean(liveInfo) || m.status === "streaming";
      const bodyHtml = liveInfo
        ? renderLiveCardHtml(liveInfo, m.content)
        : renderMarkdown(m.content);
      const collapseKey = getMsgCollapseKey(m, channelKey, idx);
      const isLatestAgent = idx === lastAgentIdx;
      const roomBadgeHtml = cur.kind === "room"
        ? (m.meta?.round
          ? `<span class="msg-room-round">${escapeHtml(String(m.meta.round))}바퀴</span>`
          : m.meta?.posted_by === "member_post"
            ? `<span class="msg-room-round">공유됨</span>`
            : "")
        : "";
      const relayBtnHtml = (m.status !== "streaming" && String(m.content || "").trim())
        ? `<button type="button" class="msg-relay-btn" data-relay-msg-id="${escapeHtml(String(m.id))}" data-relay-ch="${escapeHtml(channelKey)}" title="다른 팬·에이전트로 전달">전달</button>`
        : "";
      const roomShareBtnHtml = (cur.kind !== "room" && (state.rooms || []).length > 0 && m.status !== "streaming" && String(m.content || "").trim())
        ? `<button type="button" class="msg-relay-btn msg-room-share-btn" data-share-room-msg-id="${escapeHtml(String(m.id))}" data-share-room-ch="${escapeHtml(channelKey)}" title="이 답변을 단톡방에 올리기">단톡방</button>`
        : "";
      return `
        <article class="msg-row is-agent ${errCls}" data-msg-id="${escapeHtml(String(m.id ?? ""))}" data-msg-collapse-key="${escapeHtml(collapseKey)}"${isLatestAgent ? ' data-is-latest-agent="1"' : ""}${isStreaming ? ' data-is-streaming="1"' : ""}>
          <div class="msg-header">
            <span class="avatar-chip is-sm" style="${avatarStyle(badge.color)}">${escapeHtml(badge.glyph)}</span>
            <strong>${escapeHtml(badge.label)}</strong>
            ${roomBadgeHtml}
            <span>${fmtTime(m.created_at)}</span>
            ${relayBtnHtml}
            ${roomShareBtnHtml}
          </div>
          <div class="msg-doc"><div class="msg-doc-body">${bodyHtml}</div></div>
        </article>
      `;
    })
    .join("");

  let activeMacTailHtml = "";
  if (
    cur.kind === "herdr" &&
    histInfo?.agent_status === "working" &&
    histInfo?.live_tail &&
    !visible.some((m) => m.status === "streaming")
  ) {
    const pane = getActiveHerdrPane(channelKey);
    const badge = resolveSenderBadge(pane?.display_name || cur.id);
    activeMacTailHtml = `
      <article class="msg-row is-agent" data-is-streaming="1">
        <div class="msg-header">
          <span class="avatar-chip is-sm" style="${avatarStyle("var(--warn)")}">${escapeHtml(badge.glyph)}</span>
          <strong>${escapeHtml(badge.label)}</strong>
          <span>실시간 작업 중</span>
        </div>
        <div class="msg-doc"><div class="msg-doc-body">${renderLiveCardHtml({ tool_label: "터미널에서 직접 작업 중…", live_tail: histInfo.live_tail })}</div></div>
      </article>
    `;
  }

  return dividerHtml + rowsHtml + activeMacTailHtml;
}

function restoreCodeWrapStates(rootEl) {
  if (!rootEl) return;
  const wraps = [...rootEl.querySelectorAll(".md-code-wrap.is-collapsible")];
  wraps.forEach((wrap, fallbackIdx) => {
    const row = wrap.closest(".msg-row");
    const scope = row?.dataset.msgCollapseKey || rootEl.dataset.codeScopeKey || rootEl.id || "md";
    const codeIdx = wrap.dataset.codeIdx || String(fallbackIdx);
    const key = `${scope}:code:${codeIdx}`;
    wrap.dataset.codeStateKey = key;
    const expanded = Boolean(_codeExpandState.get(key));
    wrap.classList.toggle("is-collapsed", !expanded);
    const toggleBtn = wrap.querySelector(".md-code-toggle-btn");
    if (toggleBtn) {
      const lines = wrap.dataset.codeLines || "";
      toggleBtn.setAttribute("aria-expanded", String(expanded));
      toggleBtn.textContent = expanded ? `코드 접기 (${lines}줄)` : `코드 전체 보기 (${lines}줄)`;
    }
  });
}

function applySmartMessageCollapse(inner, { remeasure = false } = {}) {
  if (!inner) return;
  restoreCodeWrapStates(inner);

  if (inner.clientWidth <= 0) {
    inner.dataset.collapseMeasured = "0";
    return;
  }
  inner.dataset.collapseMeasured = "1";

  const rows = [...inner.querySelectorAll("article.msg-row.is-agent")].filter(
    (row) => row.dataset.isStreaming !== "1" && !row.querySelector(".live-card")
  );
  if (!rows.length) return;

  if (remeasure) {
    for (const row of rows) {
      row.querySelector(":scope > .msg-doc > .msg-doc-body")?.classList.remove("is-collapsed");
    }
  }

  const measurements = rows.map((row) => {
    const docEl = row.querySelector(":scope > .msg-doc");
    const bodyEl = docEl?.querySelector(":scope > .msg-doc-body");
    return {
      row,
      docEl,
      bodyEl,
      height: bodyEl ? bodyEl.scrollHeight : 0,
    };
  });

  for (const { row, docEl, bodyEl, height } of measurements) {
    if (!docEl || !bodyEl) continue;
    const existingBtn = docEl.querySelector(":scope > .msg-collapse-toggle");
    if (height <= MSG_COLLAPSE_THRESHOLD_PX) {
      bodyEl.classList.remove("is-collapsible", "is-collapsed");
      if (existingBtn) existingBtn.remove();
      continue;
    }

    const key = row.dataset.msgCollapseKey || "";
    const isLatest = row.dataset.isLatestAgent === "1";
    const hasManual = key && _msgExpandState.has(key);
    const isExpanded = hasManual ? Boolean(_msgExpandState.get(key)) : isLatest;

    bodyEl.classList.add("is-collapsible");
    bodyEl.classList.toggle("is-collapsed", !isExpanded);

    let toggleBtn = existingBtn;
    if (!toggleBtn) {
      toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.className = "msg-collapse-toggle";
      bodyEl.insertAdjacentElement("afterend", toggleBtn);
    }
    toggleBtn.setAttribute("aria-expanded", String(isExpanded));
    toggleBtn.textContent = isExpanded ? "간략히 접기" : "전체 펼치기";
  }
}

function remeasureVisibleFeedsCollapse() {
  const candidates = [$("#chat-inner"), ...$$("#multi-stage .split-chat-inner")];
  for (const inner of candidates) {
    if (!inner) continue;
    if (inner.isConnected && inner.clientWidth > 0) {
      applySmartMessageCollapse(inner, { remeasure: true });
    } else {
      inner.dataset.collapseMeasured = "0";
    }
  }
}

function bindChatInteractiveHandlers(inner, channelKey, targetTextarea) {
  const cur = parseChannel(channelKey);
  if (cur.kind === "herdr") {
    inner.querySelector(".btn-refresh-inline-screen")?.addEventListener("click", () => loadHerdrHistory(cur.id));
  }
  inner.querySelector(".btn-split-show-more")?.addEventListener("click", (e) => {
    e.stopPropagation();
    state.splitShowAll[channelKey] = true;
    if (isMultiSplitActive()) refreshSplitSlotsByChannel(channelKey);
    else renderMessages();
  });
  for (const chip of inner.querySelectorAll(".quick-chip")) {
    chip.addEventListener("click", () => {
      if (!targetTextarea) return;
      targetTextarea.value = chip.dataset.quick || "";
      targetTextarea.dispatchEvent(new Event("input"));
      targetTextarea.focus();
    });
  }
}

function renderChannelFeedInto(inner, feed, channelKey, targetTextarea, { forceScroll = false, maxMessages = 0 } = {}) {
  if (!inner || !feed) return;
  const nextHtml = buildChannelMessagesHtml(channelKey, { maxMessages });
  if (inner._lastRenderHtml === nextHtml) {
    const wasNearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 90;
    if (feed.clientWidth > 0 && inner.dataset.collapseMeasured !== "1") {
      applySmartMessageCollapse(inner);
      if (forceScroll || wasNearBottom) feed.scrollTop = feed.scrollHeight;
    } else if (forceScroll) {
      feed.scrollTop = feed.scrollHeight;
    }
    return;
  }

  const prevScrollTop = feed.scrollTop;
  const wasNearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 90;

  inner._lastRenderHtml = nextHtml;
  inner.innerHTML = nextHtml;
  applySmartMessageCollapse(inner);
  bindChatInteractiveHandlers(inner, channelKey, targetTextarea);

  for (const pre of inner.querySelectorAll(".live-tail-pre")) {
    pre.scrollTop = pre.scrollHeight;
  }
  if (forceScroll || wasNearBottom) {
    feed.scrollTop = feed.scrollHeight;
  } else {
    feed.scrollTop = prevScrollTop;
  }
}

function renderMessages({ forceScroll = false } = {}) {
  if (isOverviewWallActive()) {
    renderOverviewWall();
    return;
  }
  if (isMultiSplitActive()) {
    return;
  }
  renderChannelFeedInto($("#chat-inner"), $("#chat-feed"), state.activeChannel, $("#prompt-input"), { forceScroll });
}

function renderInbox() {
  const items = state.inbox?.items || [];
  const openCount = state.inbox?.counts?.open || 0;

  const badge = $("#open-count-badge");
  badge.textContent = String(openCount);
  badge.classList.toggle("has-open", openCount > 0);
  $("#count-open").textContent = String(openCount);
  $("#count-all").textContent = String(items.length);

  const filtered = state.inboxFilter === "open" ? items.filter((i) => i.state === "open") : items;
  const box = $("#inbox-list");
  if (!filtered.length) {
    box.innerHTML = `<div class="drawer-item">표시할 전달함 항목이 없습니다.</div>`;
    return;
  }

  box.innerHTML = filtered
    .map(
      (it) => `
      <button type="button" class="drawer-item" data-rel-path="${escapeHtml(it.rel_path)}">
        <div class="drawer-item-top">
          <strong>${escapeHtml(it.from)} → ${escapeHtml(it.to)} · ${escapeHtml(it.title)}</strong>
          <span class="state-tag ${it.state === "open" ? "is-open" : it.state === "done" ? "is-done" : ""}">${escapeHtml(it.state)}</span>
        </div>
        <div class="drawer-item-preview">${escapeHtml(it.preview)}</div>
      </button>
    `
    )
    .join("");

  for (const btn of box.querySelectorAll("button[data-rel-path]")) {
    btn.addEventListener("click", () => openFileViewer(btn.dataset.relPath));
  }
}

function renderWakeLogs() {
  const box = $("#wake-log-list");
  if (!state.wakeLogs.length) {
    box.innerHTML = `<div class="drawer-item">초인종 기록이 없습니다.</div>`;
    return;
  }
  box.innerHTML = state.wakeLogs
    .map(
      (w) => `
      <div class="drawer-item">
        <div class="drawer-item-top">
          <strong>${escapeHtml(w.agent_id)} (${escapeHtml(w.trigger_source)})</strong>
          <span class="state-tag ${w.status === "ok" ? "is-done" : "is-err"}">${escapeHtml(w.status)} · ${w.duration_ms}ms</span>
        </div>
        <div class="drawer-item-preview">${escapeHtml(w.file_path || w.detail)}</div>
      </div>
    `
    )
    .join("");
}

function renderCommits() {
  const box = $("#commit-list");
  if (!state.commits.length) {
    box.innerHTML = `<div class="drawer-item">커밋 내역 없음</div>`;
    return;
  }
  box.innerHTML = state.commits
    .map(
      (c) => `
      <div class="drawer-item">
        <div class="drawer-item-top">
          <code>${escapeHtml(c.sha)}</code>
          <span class="state-tag">${escapeHtml(c.date.slice(5, 16))}</span>
        </div>
        <div class="drawer-item-preview">${escapeHtml(c.subject)}</div>
      </div>
    `
    )
    .join("");
}

function setDrawerOpen(open) {
  state.drawerOpen = open;
  $("#board-drawer").hidden = !open;
  $("#drawer-backdrop").hidden = !open;
}

function closeMobileSidebar() {
  $("#sidebar").classList.remove("is-open");
  $("#sidebar-backdrop").hidden = true;
}

function fmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n}B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)}KB`;
  return `${(n / (1024 * 1024)).toFixed(1)}MB`;
}

function renderFileDialogBody() {
  const data = state.fileViewer.data;
  if (!data) return;
  const mdEl = $("#file-dialog-md");
  const mediaEl = $("#file-dialog-media");
  const preEl = $("#file-dialog-content");
  const toggleBtn = $("#btn-file-raw-toggle");
  const dlBtn = $("#btn-file-download");
  const openRaw = $("#btn-file-open-raw");

  mdEl.hidden = true;
  mediaEl.hidden = true;
  mediaEl.innerHTML = "";
  preEl.hidden = true;
  toggleBtn.hidden = data.kind !== "markdown";
  toggleBtn.textContent = state.fileViewer.rawMode ? "렌더링" : "원문";

  if (data.raw_url) {
    const dlUrl = data.download_url || `${data.raw_url}${data.raw_url.includes("?") ? "&" : "?"}download=1`;
    dlBtn.hidden = false;
    dlBtn.href = dlUrl;
    dlBtn.setAttribute("download", data.name || "download");
    openRaw.hidden = false;
    openRaw.href = data.raw_url;
  } else {
    dlBtn.hidden = true;
    openRaw.hidden = true;
  }

  const sizePart = data.size ? ` · ${fmtBytes(data.size)}` : "";
  const truncPart = data.truncated ? " · (300KB 이후 생략)" : "";
  $("#file-dialog-meta").textContent = `${data.path || data.rel_path || ""}${sizePart}${truncPart}`;

  if (data.kind === "image" && data.raw_url) {
    const g = Array.isArray(state.fileViewer?.gallery) ? state.fileViewer.gallery : [];
    const idx = Number(state.fileViewer?.galleryIndex ?? -1);
    if (g.length > 1 && idx >= 0) {
      mediaEl.innerHTML = `
        <div class="file-media-stage">
          <button type="button" class="gallery-nav-btn is-prev" data-gallery-step="-1" aria-label="이전 사진" title="이전 사진 (←)">‹</button>
          <img src="${escapeHtml(data.raw_url)}" alt="${escapeHtml(data.name || "image")}" draggable="false">
          <button type="button" class="gallery-nav-btn is-next" data-gallery-step="1" aria-label="다음 사진" title="다음 사진 (→)">›</button>
          <div class="gallery-counter">${idx + 1} / ${g.length}</div>
        </div>
      `;
    } else {
      mediaEl.innerHTML = `<img src="${escapeHtml(data.raw_url)}" alt="${escapeHtml(data.name || "image")}" draggable="false">`;
    }
    mediaEl.hidden = false;
    return;
  }
  if (data.kind === "pdf" && data.raw_url) {
    mediaEl.innerHTML = `<iframe class="file-pdf-frame" src="${escapeHtml(data.raw_url)}" title="${escapeHtml(data.name || "PDF")}"></iframe>`;
    mediaEl.hidden = false;
    return;
  }
  if (data.kind === "media" && data.raw_url) {
    const ext = (data.ext || "").toLowerCase();
    const tag = [".mp3", ".m4a", ".wav", ".ogg"].includes(ext) ? "audio" : "video";
    mediaEl.innerHTML = `<${tag} controls src="${escapeHtml(data.raw_url)}"></${tag}>`;
    mediaEl.hidden = false;
    return;
  }
  if (data.kind === "markdown" && !state.fileViewer.rawMode) {
    mdEl.dataset.codeScopeKey = `file:${data.path || data.rel_path || ""}`;
    mdEl.innerHTML = renderMarkdown(data.content || "");
    restoreCodeWrapStates(mdEl);
    mdEl.hidden = false;
    return;
  }
  preEl.textContent = data.content || "(미리보기를 지원하지 않는 바이너리 형식입니다. 상단 '새 탭'으로 열어주세요.)";
  preEl.hidden = false;
}

async function openFileViewer(relPath) {
  const data = await api(`/api/git/file?path=${encodeURIComponent(relPath)}`);
  const isMd = (data.rel_path || "").toLowerCase().endsWith(".md");
  state.fileViewer = {
    rawMode: false,
    gallery: [],
    galleryIndex: -1,
    data: {
      name: data.rel_path,
      path: data.rel_path,
      kind: isMd ? "markdown" : "text",
      content: data.content,
      raw_url: "",
      size: 0,
    },
  };
  $("#file-dialog-title").textContent = data.rel_path;
  renderFileDialogBody();
  safeShowModal($("#file-dialog"));
}

const IMAGE_FILE_PATH_RE = /\.(?:png|jpe?g|webp|gif|bmp|avif|heic|heif|svg)(?:$|[?#])/i;

function collectChatGallery(triggerEl) {
  const container = triggerEl?.closest?.("#chat-inner, .split-chat-inner, #file-dialog-md");
  if (!container) return { gallery: [], galleryIndex: -1 };
  const nodes = [
    ...container.querySelectorAll(
      "[data-remote-img-url], .inline-img-btn[data-file-path], .msg-att-thumb[data-file-path], .file-link-chip[data-file-path]"
    ),
  ].filter((node) => {
    if (node.classList.contains("file-link-chip")) {
      return IMAGE_FILE_PATH_RE.test(node.dataset.filePath || "");
    }
    return true;
  });
  const gallery = nodes.map((node) => {
    if (node.dataset.remoteImgUrl) {
      const url = String(node.dataset.remoteImgUrl).replace(/&amp;/g, "&");
      return {
        url,
        name: node.dataset.remoteImgAlt || node.getAttribute("title") || "피클 이미지",
        path: url,
        download_url: url,
      };
    }
    const clean = node.dataset.filePath || "";
    const url = `/api/files/raw?path=${encodeURIComponent(clean)}`;
    const fileName = clean.split("/").pop() || "이미지";
    const titleAttr = node.getAttribute("title") || "";
    const displayName = node.classList.contains("file-link-chip")
      ? fileName
      : (titleAttr && titleAttr !== clean ? titleAttr : fileName);
    return {
      url,
      name: displayName,
      path: clean,
      download_url: `${url}&download=1`,
    };
  });
  return { gallery, galleryIndex: nodes.indexOf(triggerEl) };
}

function preloadGalleryNeighbors(gallery, idx) {
  if (!Array.isArray(gallery) || gallery.length <= 1 || idx < 0) return;
  for (const offset of [-1, 1]) {
    const target = gallery[(idx + offset + gallery.length) % gallery.length];
    if (target?.url) {
      const im = new Image();
      im.src = target.url;
    }
  }
}

function stepFileViewerGallery(delta) {
  const g = state.fileViewer?.gallery;
  if (!Array.isArray(g) || g.length <= 1) return;
  const nextIdx = (Number(state.fileViewer.galleryIndex || 0) + delta + g.length) % g.length;
  const item = g[nextIdx];
  if (!item) return;
  state.fileViewer.galleryIndex = nextIdx;
  state.fileViewer.data = {
    kind: "image",
    name: item.name,
    path: item.path,
    raw_url: item.url,
    download_url: item.download_url,
    size: item.size || 0,
  };
  $("#file-dialog-title").textContent = item.name || "이미지";
  renderFileDialogBody();
  preloadGalleryNeighbors(g, nextIdx);
}

function openRemoteImageViewer(url, title = "피클 이미지", triggerEl = null) {
  if (!url) return;
  const cleanUrl = String(url).replace(/&amp;/g, "&");
  const { gallery, galleryIndex } = triggerEl ? collectChatGallery(triggerEl) : { gallery: [], galleryIndex: -1 };
  state.fileViewer = {
    rawMode: false,
    gallery,
    galleryIndex,
    data: {
      kind: "image",
      name: title || "피클 이미지",
      path: cleanUrl,
      raw_url: cleanUrl,
      download_url: cleanUrl,
    },
  };
  $("#file-dialog-title").textContent = title || "피클 이미지";
  renderFileDialogBody();
  preloadGalleryNeighbors(gallery, galleryIndex);
  safeShowModal($("#file-dialog"));
}

async function openLocalFileViewer(absPath, triggerEl = null, presetGallery = null) {
  try {
    const data = await api(`/api/files/view?path=${encodeURIComponent(absPath)}`);
    if (data.raw_url && (data.kind === "binary" || DIRECT_DOWNLOAD_EXT_RE.test(data.name || absPath))) {
      const dlUrl = data.download_url || `${data.raw_url}${data.raw_url.includes("?") ? "&" : "?"}download=1`;
      triggerFileDownload(dlUrl, data.name || "");
      return;
    }
    let gallery = [];
    let galleryIndex = -1;
    if (data.kind === "image") {
      if (Array.isArray(presetGallery?.gallery) && presetGallery.gallery.length > 0) {
        gallery = presetGallery.gallery;
        const rawIdx = Number(presetGallery.galleryIndex ?? -1);
        galleryIndex = rawIdx >= 0 && rawIdx < gallery.length
          ? rawIdx
          : gallery.findIndex((g) => g.path === absPath || g.url === data.raw_url);
      } else if (triggerEl) {
        ({ gallery, galleryIndex } = collectChatGallery(triggerEl));
      }
    }
    state.fileViewer = { rawMode: false, gallery, galleryIndex, data };
    $("#file-dialog-title").textContent = data.name || "파일 보기";
    renderFileDialogBody();
    preloadGalleryNeighbors(gallery, galleryIndex);
    safeShowModal($("#file-dialog"));
  } catch (err) {
    alert(`파일 열기 실패: ${err.message}`);
  }
}

const UPLOAD_CONCURRENCY = 3;
let uploadSeq = 0;
let uploadBatchTotal = 0;
let uploadBatchDone = 0;
let uploadBatchHadError = false;
let queuedSubmitState = null;

function computeUploadProgress() {
  const activeItems = state.uploadingAttachments.filter((u) => !u.aborted);
  const totalCount = Math.max(uploadBatchTotal, uploadBatchDone + activeItems.length);
  if (totalCount <= 0) {
    return { activeCount: 0, doneCount: 0, totalCount: 0, overallPct: 100 };
  }
  const activePctSum = activeItems.reduce((sum, item) => sum + (Number(item.percent) || 0), 0);
  const overallPct = Math.min(
    100,
    Math.max(0, Math.round(((uploadBatchDone * 100 + activePctSum) / (totalCount * 100)) * 100))
  );
  return {
    activeCount: activeItems.length,
    doneCount: uploadBatchDone,
    totalCount,
    overallPct,
  };
}

function buildUploadProgressLabel(prog) {
  return queuedSubmitState
    ? `업로드 완료 후 자동 전송 대기 중 (${prog.doneCount}/${prog.totalCount} · ${prog.overallPct}%)`
    : `파일 업로드 중 (${prog.doneCount}/${prog.totalCount} · ${prog.overallPct}%)`;
}

function syncSendButtonState() {
  const btn = $("#btn-send");
  if (!btn) return;
  const activeUploads = state.uploadingAttachments.filter((u) => !u.aborted).length;
  btn.classList.toggle("is-queued", Boolean(queuedSubmitState));
  if (queuedSubmitState) {
    btn.title = "업로드 완료 후 자동 전송 대기 중";
    btn.setAttribute("aria-label", "업로드 완료 후 자동 전송 대기 중");
  } else if (activeUploads > 0) {
    btn.title = "업로드 중 — 누르면 완료 후 자동 전송";
    btn.setAttribute("aria-label", "업로드 중 — 누르면 완료 후 자동 전송");
  } else {
    btn.title = "전송 (Enter 두 번)";
    btn.setAttribute("aria-label", "전송");
  }
}

function cancelQueuedSubmit() {
  if (!queuedSubmitState) return;
  queuedSubmitState = null;
  syncSendButtonState();
  renderPendingAttachments();
}

function updateUploadProgressUI() {
  const prog = computeUploadProgress();
  const labelEl = $("#upload-progress-text");
  if (labelEl) {
    labelEl.textContent = buildUploadProgressLabel(prog);
  }
  const fillEl = $("#upload-progress-fill");
  if (fillEl) {
    fillEl.style.width = `${prog.overallPct}%`;
  }
  for (const item of state.uploadingAttachments) {
    if (item.aborted) continue;
    const pctEl = document.querySelector(`.att-pill[data-upload-id="${CSS.escape(item.id)}"] .att-pill-pct`);
    if (pctEl) {
      pctEl.textContent = `${item.percent}%`;
    }
  }
}

const ATT_THUMB_FALLBACK_SVG = `<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="3"/><circle cx="8.5" cy="9.5" r="1.5"/><path d="M21 15l-4.5-4.5L7 20"/></svg>`;

function revokeAttachmentPreview(att) {
  if (att?.previewUrl && String(att.previewUrl).startsWith("blob:")) {
    URL.revokeObjectURL(att.previewUrl);
  }
  if (att && "previewUrl" in att) {
    att.previewUrl = "";
  }
}

function buildAttachmentPillHtml(item, { isUploading = false, idx = -1, attrPrefix = "" } = {}) {
  const isImage = isUploading ? Boolean(item.isImage) : item.kind === "image";
  const labelTitle = isUploading ? (item.name || "") : (item.path || item.name || "");
  const removeAttr = isUploading
    ? `data-${attrPrefix}upload-cancel="${escapeHtml(item.id)}" aria-label="업로드 취소"`
    : `data-${attrPrefix}att-idx="${idx}" aria-label="첨부 제거"`;
  const uploadAttr = isUploading ? ` data-${attrPrefix}upload-id="${escapeHtml(item.id)}"` : "";

  if (isImage) {
    const fallbackPathUrl = !isUploading && item.path ? `/api/files/raw?path=${encodeURIComponent(item.path)}` : "";
    const primarySrc = item.previewUrl || item.raw_url || fallbackPathUrl;
    const fallbackSrc = item.previewUrl && item.raw_url && item.previewUrl !== item.raw_url ? item.raw_url : "";
    const loadingAttr = primarySrc && !String(primarySrc).startsWith("blob:") && !String(primarySrc).startsWith("data:")
      ? ' loading="lazy"'
      : "";
    const fallbackAttr = fallbackSrc ? ` data-fallback-src="${escapeHtml(fallbackSrc)}"` : "";
    const attKey = isUploading ? `up:${item.id}` : `ready:${idx}`;
    const previewAttrs = primarySrc
      ? ` data-att-key="${escapeHtml(attKey)}" role="button" tabindex="0"`
      : "";
    const imgHtml = primarySrc
      ? `<img src="${escapeHtml(primarySrc)}" alt="" decoding="async"${loadingAttr}${fallbackAttr}>`
      : "";
    return `
      <span class="att-pill is-image${isUploading ? " is-uploading" : ""}"${uploadAttr}${previewAttrs} title="${escapeHtml(labelTitle)}">
        <span class="att-thumb-fallback" aria-hidden="true">${ATT_THUMB_FALLBACK_SVG}</span>
        ${imgHtml}
        ${isUploading ? `<span class="att-pill-pct">${item.percent}%</span>` : ""}
        <button type="button" class="att-pill-remove" ${removeAttr}>×</button>
      </span>
    `;
  }

  return `
    <span class="att-pill${isUploading ? " is-uploading" : ""}"${uploadAttr}>
      ${isUploading ? "⏳" : "📎"}
      <span class="att-pill-name" title="${escapeHtml(labelTitle)}">${escapeHtml(item.name || "")}</span>
      ${isUploading ? `<span class="att-pill-pct">${item.percent}%</span>` : ""}
      <button type="button" class="att-pill-remove" ${removeAttr}>×</button>
    </span>
  `;
}

function bindAttachmentImageFallbacks(strip) {
  if (!strip) return;
  for (const img of strip.querySelectorAll(".att-pill.is-image img")) {
    const pill = img.closest(".att-pill.is-image");
    const markLoaded = () => {
      if (pill) pill.classList.add("is-img-loaded");
    };
    const handleErr = () => {
      if (img.dataset.fallbackSrc && !img.dataset.fallbackTried) {
        img.dataset.fallbackTried = "1";
        img.src = img.dataset.fallbackSrc;
        return;
      }
      img.hidden = true;
      if (pill) {
        pill.classList.remove("is-img-loaded");
        pill.classList.add("is-img-error");
      }
    };
    img.addEventListener("load", markLoaded);
    img.addEventListener("error", handleErr);
    if (img.complete) {
      if (img.naturalWidth > 0) {
        markLoaded();
      } else if (img.getAttribute("src")) {
        handleErr();
      }
    }
  }
}

function buildAttachmentPreviewGallery(readyItems = [], uploadingItems = []) {
  const gallery = [];
  readyItems.forEach((item, idx) => {
    if (!item || item.kind !== "image") return;
    const fallbackUrl = item.path ? `/api/files/raw?path=${encodeURIComponent(item.path)}` : "";
    const url = item.previewUrl || item.raw_url || fallbackUrl;
    if (!url) return;
    const rawUrl = item.raw_url || fallbackUrl;
    const dlUrl = item.download_url || (rawUrl ? `${rawUrl}${rawUrl.includes("?") ? "&" : "?"}download=1` : url);
    gallery.push({
      _attKey: `ready:${idx}`,
      url,
      name: item.name || item.path?.split("/").pop() || "첨부 이미지",
      path: item.path || item.name || "",
      download_url: dlUrl,
      size: Number(item.size || 0),
    });
  });
  uploadingItems.forEach((item) => {
    if (!item || item.aborted || !item.isImage || !item.previewUrl) return;
    gallery.push({
      _attKey: `up:${item.id}`,
      url: item.previewUrl,
      name: item.name || "업로드 중 이미지",
      path: item.name ? `${item.name} (업로드 중 ${item.percent || 0}%)` : "업로드 중",
      download_url: item.previewUrl,
      size: Number(item.size || 0),
    });
  });
  return gallery;
}

function openAttachmentGalleryPreview(attKey, readyItems, uploadingItems) {
  const gallery = buildAttachmentPreviewGallery(readyItems, uploadingItems);
  if (!gallery.length) return;
  let galleryIndex = gallery.findIndex((g) => g._attKey === attKey);
  if (galleryIndex < 0) galleryIndex = 0;
  const item = gallery[galleryIndex];
  state.fileViewer = {
    rawMode: false,
    gallery,
    galleryIndex,
    data: {
      kind: "image",
      name: item.name,
      path: item.path,
      raw_url: item.url,
      download_url: item.download_url,
      size: item.size || 0,
    },
  };
  $("#file-dialog-title").textContent = item.name || "이미지";
  renderFileDialogBody();
  preloadGalleryNeighbors(gallery, galleryIndex);
  safeShowModal($("#file-dialog"));
}

function bindAttachmentStripInteractions(
  strip,
  { attrPrefix = "", readyItems = [], uploadingItems = [], onRemoveReady, onCancelUpload } = {}
) {
  if (!strip) return;
  bindAttachmentImageFallbacks(strip);
  for (const pill of strip.querySelectorAll(".att-pill.is-image[data-att-key]")) {
    const openPreview = (e) => {
      if (e.target.closest(".att-pill-remove")) return;
      e.stopPropagation();
      openAttachmentGalleryPreview(pill.dataset.attKey, readyItems, uploadingItems);
    };
    pill.addEventListener("click", openPreview);
    pill.addEventListener("keydown", (e) => {
      if (e.target.closest(".att-pill-remove")) return;
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        openPreview(e);
      }
    });
  }
  for (const btn of strip.querySelectorAll(`.att-pill-remove[data-${attrPrefix}att-idx]`)) {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      onRemoveReady?.(Number(btn.getAttribute(`data-${attrPrefix}att-idx`)));
    });
  }
  for (const btn of strip.querySelectorAll(`.att-pill-remove[data-${attrPrefix}upload-cancel]`)) {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      onCancelUpload?.(btn.getAttribute(`data-${attrPrefix}upload-cancel`));
    });
  }
}

function renderPendingAttachments() {
  const strip = $("#attachment-strip");
  const activeUploads = state.uploadingAttachments.filter((u) => !u.aborted);
  if (!state.pendingAttachments.length && !activeUploads.length) {
    strip.hidden = true;
    strip.innerHTML = "";
    syncSendButtonState();
    return;
  }
  strip.hidden = false;
  const prevItemsScroll = strip.querySelector(".attachment-items")?.scrollTop || 0;
  const prog = computeUploadProgress();
  const progressBannerHtml = activeUploads.length
    ? `
      <div class="upload-progress-bar ${queuedSubmitState ? "is-queued" : ""}">
        <div class="upload-progress-head">
          <span class="upload-progress-text">
            <span class="upload-spinner" aria-hidden="true"></span>
            <span id="upload-progress-text">${escapeHtml(buildUploadProgressLabel(prog))}</span>
          </span>
          ${queuedSubmitState ? `<button type="button" id="btn-cancel-queued-send" class="upload-cancel-queue-btn">예약 취소</button>` : ""}
        </div>
        <div class="upload-progress-track">
          <div id="upload-progress-fill" class="upload-progress-fill" style="width:${prog.overallPct}%"></div>
        </div>
      </div>
    `
    : "";

  const readyPillsHtml = state.pendingAttachments
    .map((a, idx) => buildAttachmentPillHtml(a, { isUploading: false, idx }))
    .join("");

  const uploadingPillsHtml = activeUploads
    .map((u) => buildAttachmentPillHtml(u, { isUploading: true }))
    .join("");

  const itemsHtml = readyPillsHtml + uploadingPillsHtml;
  strip.innerHTML = `${progressBannerHtml}${itemsHtml ? `<div class="attachment-items scroller">${itemsHtml}</div>` : ""}`;
  const itemsEl = strip.querySelector(".attachment-items");
  if (itemsEl && prevItemsScroll) {
    itemsEl.scrollTop = prevItemsScroll;
  }

  const cancelQueueBtn = $("#btn-cancel-queued-send");
  if (cancelQueueBtn) {
    cancelQueueBtn.addEventListener("click", () => cancelQueuedSubmit());
  }
  bindAttachmentStripInteractions(strip, {
    readyItems: state.pendingAttachments,
    uploadingItems: activeUploads,
    onRemoveReady: (idx) => {
      const [removed] = state.pendingAttachments.splice(idx, 1);
      revokeAttachmentPreview(removed);
      renderPendingAttachments();
    },
    onCancelUpload: (targetId) => {
      const item = state.uploadingAttachments.find((u) => u.id === targetId);
      if (!item || item.aborted) return;
      item.aborted = true;
      if (item.status === "uploading" && item.xhr) {
        item.xhr.abort();
      }
      renderPendingAttachments();
    },
  });
  syncSendButtonState();
}

function addPendingAttachment(fileInfo) {
  if (!fileInfo?.path) return false;
  if (!state.pendingAttachments.some((a) => a.path === fileInfo.path)) {
    const ordered = { ...fileInfo, _uploadOrder: fileInfo._uploadOrder ?? ++uploadSeq };
    state.pendingAttachments.push(ordered);
    state.pendingAttachments.sort((a, b) => (a._uploadOrder ?? 0) - (b._uploadOrder ?? 0));
    renderPendingAttachments();
    return true;
  }
  return false;
}

function uploadSingleFileWithProgress(item, file, onProgress = updateUploadProgressUI) {
  return new Promise((resolve, reject) => {
    const fallbackName = item.name || `clipboard_${Date.now()}.png`;
    const xhr = new XMLHttpRequest();
    item.xhr = xhr;
    xhr.open("POST", `/api/files/upload?filename=${encodeURIComponent(fallbackName)}`);
    xhr.setRequestHeader("Content-Type", file.type || "application/octet-stream");
    xhr.setRequestHeader("X-Filename", encodeURIComponent(fallbackName));

    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && e.total > 0) {
        item.percent = Math.min(99, Math.round((e.loaded / e.total) * 100));
        if (onProgress) onProgress(item);
      }
    };

    xhr.onload = () => {
      let data = {};
      try {
        data = JSON.parse(xhr.responseText || "{}");
      } catch {
        data = {};
      }
      if (xhr.status >= 200 && xhr.status < 300 && data.file) {
        item.percent = 100;
        resolve(data.file);
      } else {
        reject(new Error(data.detail || `업로드 실패 (${xhr.status})`));
      }
    };

    xhr.onerror = () => reject(new Error("네트워크 오류로 업로드 실패"));
    xhr.onabort = () => resolve(null);
    xhr.send(file);
  });
}

async function uploadFiles(fileList) {
  const files = [...(fileList || [])].filter((f) => f && f.size > 0);
  if (!files.length) return;

  if (state.uploadingAttachments.length === 0) {
    uploadBatchTotal = 0;
    uploadBatchDone = 0;
    uploadBatchHadError = false;
  }
  uploadBatchTotal += files.length;

  const jobs = files.map((file) => {
    const isImage = (file.type || "").startsWith("image/");
    const order = ++uploadSeq;
    const entry = {
      id: `up_${order}_${Math.random().toString(36).slice(2, 7)}`,
      name: file.name || `clipboard_${Date.now()}.png`,
      size: file.size,
      isImage,
      previewUrl: isImage ? URL.createObjectURL(file) : "",
      percent: 0,
      status: "queued",
      aborted: false,
      xhr: null,
      order,
    };
    state.uploadingAttachments.push(entry);
    return { entry, file };
  });
  renderPendingAttachments();

  const errors = [];
  let nextIdx = 0;
  const workerCount = Math.min(UPLOAD_CONCURRENCY, jobs.length);

  async function runWorker() {
    while (nextIdx < jobs.length) {
      const { entry, file } = jobs[nextIdx++];
      try {
        if (entry.aborted) {
          uploadBatchTotal = Math.max(0, uploadBatchTotal - 1);
          continue;
        }
        entry.status = "uploading";
        const fileInfo = await uploadSingleFileWithProgress(entry, file);
        if (entry.aborted || !fileInfo) {
          uploadBatchTotal = Math.max(0, uploadBatchTotal - 1);
          continue;
        }
        uploadBatchDone += 1;
        const added = addPendingAttachment({
          ...fileInfo,
          previewUrl: entry.previewUrl || "",
          _uploadOrder: entry.order,
        });
        if (added) {
          entry.previewUrl = "";
        }
      } catch (err) {
        uploadBatchHadError = true;
        errors.push(`${entry.name}: ${err.message}`);
      } finally {
        revokeAttachmentPreview(entry);
        const rmIdx = state.uploadingAttachments.indexOf(entry);
        if (rmIdx >= 0) {
          state.uploadingAttachments.splice(rmIdx, 1);
        }
        renderPendingAttachments();
      }
    }
  }

  await Promise.all(Array.from({ length: workerCount }, () => runWorker()));

  const uploadsRoot = state.fileRoots.find((r) => r.key === "uploads");
  if (uploadsRoot && state.currentFileDir && state.currentFileDir.startsWith(uploadsRoot.path)) {
    await loadDirectory(state.currentFileDir);
  }

  if (state.uploadingAttachments.length === 0) {
    const hadErr = uploadBatchHadError;
    const queued = queuedSubmitState;
    uploadBatchTotal = 0;
    uploadBatchDone = 0;
    uploadBatchHadError = false;
    queuedSubmitState = null;
    syncSendButtonState();
    renderPendingAttachments();

    if (hadErr) {
      throw new Error(errors.join("\n") || "일부 파일 업로드에 실패해 자동 전송을 취소했습니다.");
    }
    if (queued && state.activeChannel === queued.channelSnapshot && hasComposerPayload()) {
      submitComposerSafe();
    }
  } else if (errors.length) {
    queuedSubmitState = null;
    syncSendButtonState();
    renderPendingAttachments();
    throw new Error(errors.join("\n"));
  }
}

async function loadFileRoots() {
  const res = await api("/api/files/roots");
  state.fileRoots = res.roots || [];
  const bar = $("#file-roots-bar");
  bar.innerHTML = state.fileRoots
    .map(
      (r) => `<button type="button" class="filter-chip" data-root-path="${escapeHtml(r.path)}">${escapeHtml(r.label)}</button>`
    )
    .join("");
  for (const btn of bar.querySelectorAll("button[data-root-path]")) {
    btn.addEventListener("click", () => loadDirectory(btn.dataset.rootPath));
  }
  if (!state.currentFileDir && state.fileRoots.length) {
    await loadDirectory(state.fileRoots[0].path);
  } else if (state.currentFileDir) {
    await loadDirectory(state.currentFileDir);
  }
}

let _fileDirSeq = 0;

async function loadDirectory(dirPath) {
  const seq = ++_fileDirSeq;
  const res = await api(`/api/files/list?path=${encodeURIComponent(dirPath)}`);
  if (seq !== _fileDirSeq) return;
  state.currentFileDir = res.path;
  $("#file-cur-path").textContent = res.path;
  $("#file-cur-path").title = res.path;
  const upBtn = $("#btn-file-up");
  upBtn.hidden = !res.parent;
  upBtn.dataset.parent = res.parent || "";

  for (const btn of $$("#file-roots-bar .filter-chip")) {
    btn.classList.toggle("is-active", res.path.startsWith(btn.dataset.rootPath));
  }

  const list = $("#file-browser-list");
  if (!res.items?.length) {
    list.innerHTML = `<div class="drawer-item">비어 있는 폴더입니다.</div>`;
    return;
  }
  list.innerHTML = res.items
    .map((it) => {
      const icon = it.is_dir ? "📁" : it.kind === "image" ? "🖼️" : it.kind === "markdown" ? "📝" : "📄";
      const meta = it.is_dir ? "폴더" : `${fmtBytes(it.size)} · ${it.kind}`;
      return `
        <div class="file-row">
          <button type="button" class="file-row-open" data-entry-path="${escapeHtml(it.path)}" data-is-dir="${it.is_dir ? "1" : "0"}">
            <span class="file-row-icon">${icon}</span>
            <span class="file-row-text">
              <span class="file-row-name">${escapeHtml(it.name)}</span>
              <span class="file-row-meta">${escapeHtml(meta)}</span>
            </span>
          </button>
          ${it.is_dir ? "" : `<button type="button" class="btn btn-quiet btn-sm file-attach-btn" data-attach-path="${escapeHtml(it.path)}">첨부</button>`}
        </div>
      `;
    })
    .join("");

  const itemMap = new Map(res.items.map((it) => [it.path, it]));
  const dirImageGallery = res.items
    .filter((it) => !it.is_dir && it.kind === "image" && it.path)
    .map((it) => {
      const rawUrl = it.raw_url || `/api/files/raw?path=${encodeURIComponent(it.path)}`;
      const sep = rawUrl.includes("?") ? "&" : "?";
      return {
        url: rawUrl,
        name: it.name || it.path.split("/").pop() || "이미지",
        path: it.path,
        download_url: it.download_url || `${rawUrl}${sep}download=1`,
        size: Number(it.size || 0),
      };
    });
  for (const btn of list.querySelectorAll(".file-row-open")) {
    btn.addEventListener("click", () => {
      const p = btn.dataset.entryPath;
      if (btn.dataset.isDir === "1") {
        loadDirectory(p);
      } else {
        const idx = dirImageGallery.findIndex((g) => g.path === p);
        if (idx >= 0) {
          openLocalFileViewer(p, btn, { gallery: dirImageGallery, galleryIndex: idx });
        } else {
          openLocalFileViewer(p, btn);
        }
      }
    });
  }
  for (const btn of list.querySelectorAll(".file-attach-btn")) {
    btn.addEventListener("click", () => {
      const info = itemMap.get(btn.dataset.attachPath);
      if (info) addPendingAttachment(info);
    });
  }
}

function scrollTerminalToBottom(pre = $("#terminal-screen-pre")) {
  if (!pre) return;
  pre.scrollTop = pre.scrollHeight;
  requestAnimationFrame(() => {
    pre.scrollTop = pre.scrollHeight;
  });
}

async function refreshTerminalScreenNow(paneId, { forceBottom = false } = {}) {
  const pre = $("#terminal-screen-pre");
  if (!pre || !paneId) return;
  const prevScrollTop = pre.scrollTop;
  const nearBottom = forceBottom || pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
  const res = await api(`/api/herdr/panes/${encodeURIComponent(paneId)}/screen?lines=${TERMINAL_SCREEN_LINES}`);
  const nextText = res.text || "(화면 출력 없음)";
  const changed = setTerminalPreContent(pre, nextText);
  if (nearBottom) {
    scrollTerminalToBottom(pre);
  } else if (changed) {
    pre.scrollTop = prevScrollTop;
  }
}

async function loadTerminalScreen(paneId) {
  const pre = $("#terminal-screen-pre");
  pre.dataset.rawText = "";
  pre.textContent = "터미널 화면 불러오는 중…";
  const res = await api(`/api/herdr/panes/${encodeURIComponent(paneId)}/screen?lines=${TERMINAL_SCREEN_LINES}`);
  setTerminalPreContent(pre, res.text || "(화면 출력 없음)");
  scrollTerminalToBottom(pre);
}

function toggleDriverFields() {
  const drv = $("#f-driver").value;
  const agyFields = $("#agy-fields");
  if (agyFields) agyFields.hidden = drv !== "local_agy";
}

function openAgentModal(agent = null) {
  state.editingAgentId = agent ? agent.id : null;
  $("#agent-dialog-title").textContent = agent ? `${agent.name} 편집` : "새 에이전트 추가";
  $("#f-id").value = agent?.id || "";
  $("#f-id").disabled = Boolean(agent);
  $("#f-name").value = agent?.name || "";
  $("#f-driver").value = agent?.driver || "local_agy";
  $("#f-default-mode").value = agent?.default_mode || "direct";
  $("#f-inbox-id").value = agent?.inbox_id || "";
  $("#f-color").value = agent?.color || "#8b5cf6";
  $("#f-herdr-match").value = agent?.herdr_match || "";
  $("#f-cwd").value = agent?.cwd || "";
  $("#f-model").value = agent?.model || "";
  $("#f-desc").value = agent?.description || "";
  $("#f-enabled").checked = agent ? Boolean(agent.enabled) : true;
  $("#btn-delete-agent").hidden = !agent;
  toggleDriverFields();
  $("#agent-dialog").showModal();
}

function extractConversationsFromMessages() {
  for (const m of state.messages) {
    if (m.meta?.conversation_id && m.channel_id) {
      state.conversations[m.channel_id] = m.meta.conversation_id;
    }
  }
}

function pickInitialHerdrChannel() {
  if (!state.herdrPanes.length) return "all";
  const latestByChannel = new Map();
  for (const m of state.messages) {
    if (!m.channel_id || !m.channel_id.startsWith("herdr:")) continue;
    const t = Number(m.created_at || 0);
    if (t > (latestByChannel.get(m.channel_id) || 0)) {
      latestByChannel.set(m.channel_id, t);
    }
  }
  const finished = state.herdrPanes.filter((p) => p.agent_status !== "working");
  const pool = finished.length ? finished : state.herdrPanes;
  const activityTs = (p) => Math.max(Number(p.last_activity_at || 0), latestByChannel.get(`herdr:${p.pane_id}`) || 0);

  const sorted = [...pool].sort((a, b) => {
    const diff = activityTs(b) - activityTs(a);
    if (diff !== 0) return diff;
    const aDone = a.agent_status === "done" ? 1 : 0;
    const bDone = b.agent_status === "done" ? 1 : 0;
    return bDone - aDone;
  });
  return sorted.length ? `herdr:${sorted[0].pane_id}` : "all";
}

let isStateSyncing = false;
let lastStateSyncAt = 0;
const MIN_RESUME_SYNC_GAP_MS = 1200;

let activeWs = null;
let wsReconnectTimer = null;
let wsHeartbeatTimer = null;
let wsPongTimeout = null;
let wsHasConnectedOnce = false;
let wsReconnectAttempt = 0;
const WS_HEARTBEAT_MS = 20000;
const WS_PONG_TIMEOUT_MS = 3500;

function clearWsTimers() {
  if (wsReconnectTimer) {
    clearTimeout(wsReconnectTimer);
    wsReconnectTimer = null;
  }
  if (wsHeartbeatTimer) {
    clearInterval(wsHeartbeatTimer);
    wsHeartbeatTimer = null;
  }
  if (wsPongTimeout) {
    clearTimeout(wsPongTimeout);
    wsPongTimeout = null;
  }
}

function sendWsPing() {
  if (!activeWs || activeWs.readyState !== WebSocket.OPEN) {
    connectWS({ force: true });
    return;
  }
  if (wsPongTimeout) return;
  try {
    activeWs.send(JSON.stringify({ type: "ping" }));
  } catch {
    connectWS({ force: true });
    return;
  }
  wsPongTimeout = setTimeout(() => {
    wsPongTimeout = null;
    connectWS({ force: true });
  }, WS_PONG_TIMEOUT_MS);
}

function applyBootstrapData(data, { preserveChannel = false } = {}) {
  state.settings = data.settings;
  state.agents = data.agents;
  state.herdrPanes = data.herdr_panes || [];
  state.rooms = data.rooms || [];
  state.roomStatuses = data.room_statuses || {};
  state.pickleSessions = data.pickle_sessions || {};
  const nextQuestions = {};
  const nextSteps = {};
  for (const p of state.herdrPanes) {
    if ("pending_question" in p) {
      nextQuestions[p.pane_id] = p.pending_question || null;
    }
    if ("task_steps" in p) {
      nextSteps[p.pane_id] = p.task_steps || null;
    }
  }
  state.herdrQuestions = nextQuestions;
  state.herdrSteps = nextSteps;
  state.agentStatus = data.agent_status || {};
  state.inbox = data.inbox;
  state.commits = data.commits;
  state.messages = data.messages;
  state.wakeLogs = data.wake_logs;

  const msgById = new Map(state.messages.map((m) => [m.id, m]));
  for (const [mid] of Object.entries(state.liveStreams)) {
    const m = msgById.get(Number(mid)) || msgById.get(mid);
    if (!m || m.status !== "streaming") {
      delete state.liveStreams[mid];
      _pendingLivePatches.delete(String(mid));
    }
  }
  _herdrRenderedStatusMap = new Map(state.herdrPanes.map((p) => [p.pane_id, p.agent_status]));

  extractConversationsFromMessages();
  ensureWorkspacesInitialized(data.workspaces, { applyActiveTab: !preserveChannel });

  if (!preserveChannel) {
    const activeWs = getActiveWorkspace();
    const wsCh = activeWs?.slots?.[activeWs.focused_slot || 0] || activeWs?.slots?.[0];
    if (isDesktopViewport() && activeWs) {
      if (state.pcLayout !== "1") {
        ensureSplitSlotsFilled(slotCountForLayout());
        const focusedCh = state.splitSlots[state.focusedSlot] || state.splitSlots[0];
        state.activeChannel = focusedCh && isValidChannelKey(focusedCh) ? focusedCh : pickInitialHerdrChannel();
      } else if (wsCh && (wsCh === "all" || isValidChannelKey(wsCh))) {
        state.activeChannel = wsCh;
      } else {
        const savedCh = loadSavedActiveChannel();
        state.activeChannel = savedCh && (savedCh === "all" || isValidChannelKey(savedCh)) ? savedCh : pickInitialHerdrChannel();
      }
      saveActiveChannel(state.activeChannel);
    } else {
      const savedCh = loadSavedActiveChannel();
      if (savedCh && (savedCh === "all" || isValidChannelKey(savedCh))) {
        state.activeChannel = savedCh;
      } else {
        state.activeChannel = pickInitialHerdrChannel();
        saveActiveChannel(state.activeChannel);
      }
    }
  } else {
    const cur = parseChannel(state.activeChannel);
    if (
      (cur.kind === "herdr" && !state.herdrPanes.some((p) => p.pane_id === cur.id))
      || (cur.kind === "agent" && !isValidChannelKey(state.activeChannel))
    ) {
      state.activeChannel = pickInitialHerdrChannel();
      saveActiveChannel(state.activeChannel);
    }
  }

  renderSidebar();
  syncAttentionAndTitle({ notify: false });
  syncWorkspaceLayout({ forceScroll: !preserveChannel });
  renderInbox();
  renderWakeLogs();
  renderCommits();
}

async function syncAppState({ force = false, preserveChannel = true } = {}) {
  if (isStateSyncing) return;
  const now = Date.now();
  if (!force && now - lastStateSyncAt < MIN_RESUME_SYNC_GAP_MS) return;

  isStateSyncing = true;
  lastStateSyncAt = now;
  try {
    const data = await api("/api/bootstrap");
    applyBootstrapData(data, { preserveChannel });
    if (isMultiSplitActive()) {
      for (const chKey of state.splitSlots.slice(0, slotCountForLayout())) {
        const p = parseChannel(chKey);
        if (p.kind === "herdr") loadHerdrHistory(p.id);
      }
    } else {
      const cur = parseChannel(state.activeChannel);
      if (cur.kind === "herdr") {
        await loadHerdrHistory(cur.id);
      }
    }
    const dlg = $("#terminal-dialog");
    if (dlg?.open && !state.terminalLive.paused && state.terminalLive.paneId) {
      await loadTerminalScreen(state.terminalLive.paneId);
    }
    if (state.activeView === "cockpit") {
      await loadCockpitState();
    }
  } catch {
    // Ignore transient network failures right after resume
  } finally {
    isStateSyncing = false;
  }
}

async function bootstrap() {
  const data = await api("/api/bootstrap");
  lastStateSyncAt = Date.now();
  applyBootstrapData(data, { preserveChannel: false });
  if (isMultiSplitActive()) {
    for (const chKey of state.splitSlots.slice(0, slotCountForLayout())) {
      const p = parseChannel(chKey);
      if (p.kind === "herdr") loadHerdrHistory(p.id);
    }
  } else {
    const cur = parseChannel(state.activeChannel);
    if (cur.kind === "herdr") {
      loadHerdrHistory(cur.id);
    }
  }
}

function connectWS({ force = false } = {}) {
  if (!force && activeWs && (activeWs.readyState === WebSocket.OPEN || activeWs.readyState === WebSocket.CONNECTING)) {
    return;
  }
  clearWsTimers();
  if (activeWs) {
    const prev = activeWs;
    activeWs = null;
    prev.onopen = null;
    prev.onclose = null;
    prev.onerror = null;
    prev.onmessage = null;
    try {
      prev.close();
    } catch {
      // Ignore close error on stale socket
    }
  }

  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws`);
  activeWs = ws;
  const pill = $("#ws-pill");
  const text = $("#ws-text");

  ws.onopen = () => {
    if (ws !== activeWs) return;
    wsReconnectAttempt = 0;
    pill.classList.add("is-ok");
    text.textContent = "연결됨";
    wsHeartbeatTimer = setInterval(sendWsPing, WS_HEARTBEAT_MS);
    if (wsHasConnectedOnce) {
      syncAppState({ force: true, preserveChannel: true });
    }
    wsHasConnectedOnce = true;
  };
  ws.onerror = () => {
    if (ws !== activeWs) return;
    try {
      ws.close();
    } catch {
      // Ignore
    }
  };
  ws.onclose = () => {
    if (ws !== activeWs) return;
    clearWsTimers();
    pill.classList.remove("is-ok");
    text.textContent = "재연결 중";
    const delays = [800, 1500, 2500, 4000, 5000];
    const delay = delays[Math.min(wsReconnectAttempt++, delays.length - 1)];
    wsReconnectTimer = setTimeout(() => connectWS({ force: true }), delay);
  };
  ws.onmessage = (ev) => {
    if (ws !== activeWs) return;
    const msg = JSON.parse(ev.data);
    const { type, data } = msg;
    if (type === "pong") {
      if (wsPongTimeout) {
        clearTimeout(wsPongTimeout);
        wsPongTimeout = null;
      }
      return;
    }
    if (type === "message_created") {
      state.messages.push(data);
      if (data.channel_id === state.activeChannel) syncStageHeader();
      if (isOverviewWallActive()) {
        renderOverviewWall();
      } else if (isMultiSplitActive()) {
        refreshSplitSlotsByChannel(data.channel_id, { forceScroll: data.sender === "user" });
      } else if (isMessageVisibleInActiveChannel(data.channel_id)) {
        renderMessages({ forceScroll: data.sender === "user" });
      }
    } else if (type === "message_updated") {
      if (data.status !== "streaming") {
        delete state.liveStreams[data.id];
        _pendingLivePatches.delete(String(data.id));
      }
      const idx = state.messages.findIndex((m) => m.id === data.id);
      if (idx >= 0) state.messages[idx] = data;
      else state.messages.push(data);
      if (data.meta?.conversation_id && data.channel_id) {
        state.conversations[data.channel_id] = data.meta.conversation_id;
      }
      if (data.channel_id === state.activeChannel) {
        syncStageHeader();
      }
      if (isOverviewWallActive()) {
        renderOverviewWall();
      } else if (isMultiSplitActive()) {
        refreshSplitSlotsByChannel(data.channel_id);
      } else if (isMessageVisibleInActiveChannel(data.channel_id)) {
        renderMessages();
      }
    } else if (type === "agy_stream") {
      const idx = state.messages.findIndex((m) => m.id === data.message_id);
      const existingMsg = idx >= 0 ? state.messages[idx] : null;
      const chId = data.channel_id || existingMsg?.channel_id;
      if (data.kind === "live") {
        if (existingMsg && existingMsg.status !== "streaming") {
          delete state.liveStreams[data.message_id];
          _pendingLivePatches.delete(String(data.message_id));
        } else {
          state.liveStreams[data.message_id] = data;
          if (!patchLiveMessage(data.message_id, data)) {
            if (isMultiSplitActive()) {
              refreshSplitSlotsByChannel(chId);
            } else if (isMessageVisibleInActiveChannel(chId)) {
              renderMessages();
            }
          }
          if (isOverviewWallActive()) {
            renderOverviewWall();
          }
        }
      } else {
        delete state.liveStreams[data.message_id];
        _pendingLivePatches.delete(String(data.message_id));
        if (idx >= 0 && data.text) {
          state.messages[idx].content = data.text;
          if (isOverviewWallActive()) {
            renderOverviewWall();
          } else if (isMultiSplitActive()) {
            refreshSplitSlotsByChannel(chId);
          } else if (isMessageVisibleInActiveChannel(chId)) {
            renderMessages();
          }
        }
      }
    } else if (type === "rooms_updated") {
      state.rooms = data.rooms || [];
      renderGroupRoomsSidebar();
      syncStageHeader();
      renderRoomMentionBar();
      if (isMultiSplitActive()) renderMultiStage();
    } else if (type === "group_room_status") {
      if (data?.room_id) {
        state.roomStatuses[data.room_id] = data;
        syncStageHeader();
        renderRoomMentionBar();
        if (isMultiSplitActive()) {
          for (let i = 0; i < slotCountForLayout(); i += 1) {
            if (state.splitSlots[i] === `room:${data.room_id}`) {
              renderSplitSlot(i, { metaOnly: true });
            }
          }
        }
      }
    } else if (type === "room_cleared") {
      if (data?.channel_id) {
        state.messages = state.messages.filter((m) => m.channel_id !== data.channel_id);
        if (isMultiSplitActive()) renderMultiStage({ forceScroll: true });
        else renderMessages({ forceScroll: true });
      }
    } else if (type === "pickle_login_updated") {
      if (data?.agent_id && data?.session) {
        state.pickleSessions[data.agent_id] = data.session;
      }
      if (data?.agent_id === state.pickleQrAgentId && data?.passkey) {
        renderPickleQrState(data.passkey, data.session);
      }
      renderSidebar();
      syncStageHeader();
    } else if (type === "herdr_updated") {
      state.herdrPanes = data.panes || [];
      for (const p of state.herdrPanes) {
        if ("pending_question" in p) {
          state.herdrQuestions[p.pane_id] = p.pending_question || null;
        }
        if ("task_steps" in p) {
          state.herdrSteps[p.pane_id] = p.task_steps || null;
        }
      }
      renderQuestionCard();
      renderStepsBar();
      deferWhileTyping("herdr_updated", () => {
        const baselineMap = _herdrRenderedStatusMap;
        _herdrRenderedStatusMap = new Map(state.herdrPanes.map((p) => [p.pane_id, p.agent_status]));
        renderSidebar();
        syncAttentionAndTitle({ notify: true });
        renderWorkspaceTabsBar();
        syncStageHeader();
        if (isOverviewWallActive()) {
          renderOverviewWall();
        } else if (isMultiSplitActive()) {
          refreshAllSplitMetaAndChangedHistories(baselineMap);
        } else {
          const cur = parseChannel(state.activeChannel);
          if (cur.kind === "herdr") {
            const curPane = state.herdrPanes.find((p) => p.pane_id === cur.id);
            if (curPane && baselineMap.get(cur.id) !== curPane.agent_status) {
              loadHerdrHistory(cur.id);
            }
          }
        }
      });
    } else if (type === "herdr_steps") {
      if (data?.pane_id) {
        state.herdrSteps[data.pane_id] = data.task_steps || null;
        renderStepsBar();
        if (isMultiSplitActive()) refreshSplitSlotsByChannel(`herdr:${data.pane_id}`, { metaOnly: true });
        if (isOverviewWallActive()) renderOverviewWall();
      }
    } else if (type === "herdr_question") {
      if (data?.pane_id) {
        state.herdrQuestions[data.pane_id] = data.pending_question || null;
        renderQuestionCard();
        syncAttentionAndTitle({ notify: true });
        renderWorkspaceTabsBar();
        if (isMultiSplitActive()) refreshSplitSlotsByChannel(`herdr:${data.pane_id}`, { metaOnly: true });
        if (isOverviewWallActive()) renderOverviewWall();
      }
    } else if (type === "herdr_question_cleared") {
      if (data?.pane_id) {
        state.herdrQuestions[data.pane_id] = null;
        renderQuestionCard();
        syncAttentionAndTitle({ notify: false });
        renderWorkspaceTabsBar();
        if (isMultiSplitActive()) refreshSplitSlotsByChannel(`herdr:${data.pane_id}`, { metaOnly: true });
        if (isOverviewWallActive()) renderOverviewWall();
      }
    } else if (type === "inbox_updated") {
      state.inbox = data.inbox;
      state.commits = data.commits;
      renderInbox();
      renderCommits();
    } else if (type === "wake_event") {
      state.wakeLogs.unshift(data);
      renderWakeLogs();
    } else if (type === "agents_updated") {
      if (Array.isArray(data?.agents)) {
        state.agents = data.agents;
        renderSidebar();
        syncStageHeader();
        if (isOverviewWallActive()) renderOverviewWall();
        if (isMultiSplitActive()) renderMultiStage();
      }
    } else if (type === "auth_required") {
      state.agentStatus[data.agent_id] = { status: "auth_required" };
      renderSidebar();
      syncStageHeader();
      if (isOverviewWallActive()) renderOverviewWall();
      if (isMultiSplitActive()) renderMultiStage();
    } else if (type === "workspaces_updated") {
      const norm = normalizeWorkspacesPayload(data);
      const sig = JSON.stringify(norm);
      if (norm.tabs.length > 0 && sig !== _lastSentWsSig) {
        state.workspaces = norm.tabs;
        if (!state.workspaces.some((w) => w.id === state.activeWorkspaceId)) {
          state.activeWorkspaceId = norm.active_id;
        }
        persistWorkspacesLocal();
        renderWorkspaceTabsBar();
      }
    } else if (type === "cockpit_updated") {
      if (state.activeView === "cockpit") {
        loadCockpitState();
      } else {
        loadCockpitState({ silent: true });
      }
    }
  };
}

// Drawer & Sidebar wiring
$("#btn-toggle-drawer")?.addEventListener("click", () => {
  const settingsDlg = $("#settings-dialog");
  if (settingsDlg?.open) settingsDlg.close();
  if (state.activeView !== "hub") switchMainView("hub");
  setDrawerOpen(true);
});
$("#btn-close-drawer").addEventListener("click", () => setDrawerOpen(false));
$("#drawer-backdrop").addEventListener("click", () => setDrawerOpen(false));

$("#btn-mobile-sidebar").addEventListener("click", () => {
  const sb = $("#sidebar");
  const open = !sb.classList.contains("is-open");
  sb.classList.toggle("is-open", open);
  $("#sidebar-backdrop").hidden = !open;
});
$("#sidebar-backdrop").addEventListener("click", closeMobileSidebar);

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (state.drawerOpen) setDrawerOpen(false);
    closeMobileSidebar();
  }
});

for (const btn of $$(".drawer-tab")) {
  btn.addEventListener("click", async () => {
    const tab = btn.dataset.rightTab;
    for (const b of $$(".drawer-tab")) b.classList.toggle("is-active", b === btn);
    $("#right-inbox").hidden = tab !== "inbox";
    $("#right-files").hidden = tab !== "files";
    $("#right-wakes").hidden = tab !== "wakes";
    $("#right-commits").hidden = tab !== "commits";
    if (tab === "files") {
      try {
        await loadFileRoots();
      } catch (err) {
        alert(`파일 목록 조회 실패: ${err.message}`);
      }
    }
  });
}

$("#btn-file-up").addEventListener("click", () => {
  const p = $("#btn-file-up").dataset.parent;
  if (p) loadDirectory(p);
});
$("#btn-drawer-upload").addEventListener("click", () => $("#file-upload-input").click());
$("#btn-file-raw-toggle").addEventListener("click", () => {
  state.fileViewer.rawMode = !state.fileViewer.rawMode;
  renderFileDialogBody();
});
$("#chat-inner").addEventListener("click", (e) => {
  const relayBtn = e.target.closest("[data-relay-msg-id]");
  if (relayBtn) {
    e.stopPropagation();
    openRelayDialog(relayBtn.dataset.relayCh, relayBtn.dataset.relayMsgId);
    return;
  }
  const shareRoomBtn = e.target.closest("[data-share-room-msg-id]");
  if (shareRoomBtn) {
    e.stopPropagation();
    openRelayDialog(shareRoomBtn.dataset.shareRoomCh, shareRoomBtn.dataset.shareRoomMsgId, { preferRoom: true });
    return;
  }
  const remoteImgBtn = e.target.closest("[data-remote-img-url]");
  if (remoteImgBtn) {
    e.stopPropagation();
    openRemoteImageViewer(remoteImgBtn.dataset.remoteImgUrl, remoteImgBtn.dataset.remoteImgAlt, remoteImgBtn);
    return;
  }
  const target = e.target.closest("[data-file-path]");
  if (target) openLocalFileViewer(target.dataset.filePath, target);
});
$("#file-dialog-md").addEventListener("click", (e) => {
  const remoteImgBtn = e.target.closest("[data-remote-img-url]");
  if (remoteImgBtn) {
    e.stopPropagation();
    openRemoteImageViewer(remoteImgBtn.dataset.remoteImgUrl, remoteImgBtn.dataset.remoteImgAlt, remoteImgBtn);
    return;
  }
  const target = e.target.closest("[data-file-path]");
  if (target) openLocalFileViewer(target.dataset.filePath, target);
});
$("#file-dialog-media")?.addEventListener("click", (e) => {
  const stepBtn = e.target.closest("[data-gallery-step]");
  if (stepBtn) {
    e.stopPropagation();
    stepFileViewerGallery(Number(stepBtn.dataset.galleryStep || 0));
  }
});
let _galleryTouchStartX = 0;
let _galleryTouchStartY = 0;
$("#file-dialog-media")?.addEventListener("touchstart", (e) => {
  if (e.touches.length === 1) {
    _galleryTouchStartX = e.touches[0].clientX;
    _galleryTouchStartY = e.touches[0].clientY;
  }
}, { passive: true });
$("#file-dialog-media")?.addEventListener("touchend", (e) => {
  if (e.changedTouches.length !== 1 || !state.fileViewer?.gallery?.length) return;
  const dx = e.changedTouches[0].clientX - _galleryTouchStartX;
  const dy = e.changedTouches[0].clientY - _galleryTouchStartY;
  if (Math.abs(dx) >= 42 && Math.abs(dx) > Math.abs(dy) * 1.2) {
    stepFileViewerGallery(dx < 0 ? 1 : -1);
  }
}, { passive: true });
document.addEventListener("keydown", (e) => {
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  const fd = $("#file-dialog");
  if (fd?.open && state.fileViewer?.data?.kind === "image" && state.fileViewer?.gallery?.length > 1) {
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      stepFileViewerGallery(-1);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      stepFileViewerGallery(1);
    }
  }
});

for (const btn of $$(".filter-chip")) {
  btn.addEventListener("click", () => {
    state.inboxFilter = btn.dataset.inboxFilter;
    for (const b of $$(".filter-chip")) b.classList.toggle("is-active", b === btn);
    renderInbox();
  });
}

const textarea = $("#prompt-input");
const DOUBLE_ENTER_MS = 600;
const SUBMIT_DEDUPE_MS = 5000;
const PROMPT_HISTORY_STORAGE_KEY = "acc_prompt_history_v1";
const PROMPT_HISTORY_MAX_PER_CHANNEL = 50;
const promptHistoryNav = Object.create(null);

function loadPromptHistoryStore() {
  try {
    const raw = localStorage.getItem(PROMPT_HISTORY_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : null;
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

function savePromptHistoryStore(store) {
  try {
    localStorage.setItem(PROMPT_HISTORY_STORAGE_KEY, JSON.stringify(store));
  } catch {
    // Ignore quota or storage unavailability
  }
}

let promptHistoryStore = loadPromptHistoryStore();

function getChannelPromptHistory(channelKey) {
  if (!channelKey) return [];
  const cur = parseChannel(channelKey);
  const dbVisible = cur.kind === "all"
    ? state.messages
    : state.messages.filter((m) => m.channel_id === cur.channelId);
  const histInfo = cur.kind === "herdr" ? state.herdrHistory[cur.id] : null;
  const allVisible = cur.kind === "herdr" && histInfo?.messages?.length
    ? mergeHerdrWithHistory(dbVisible, histInfo.messages)
    : dbVisible;

  const combined = [];
  const pushUniqueLatest = (raw) => {
    const t = String(raw || "").trim();
    if (!t) return;
    const idx = combined.indexOf(t);
    if (idx >= 0) combined.splice(idx, 1);
    combined.push(t);
  };
  for (const m of allVisible) {
    if (m && m.sender === "user") pushUniqueLatest(m.content);
  }
  const seenInVisible = new Set(combined);
  const stored = Array.isArray(promptHistoryStore[channelKey]) ? promptHistoryStore[channelKey] : [];
  for (const item of stored) {
    const t = String(item || "").trim();
    if (t && !seenInVisible.has(t)) pushUniqueLatest(t);
  }
  return combined.slice(-PROMPT_HISTORY_MAX_PER_CHANNEL);
}

function recordChannelPromptHistory(channelKey, text) {
  const t = String(text || "").trim();
  if (!channelKey || !t) return;
  const list = Array.isArray(promptHistoryStore[channelKey]) ? [...promptHistoryStore[channelKey]] : [];
  const prevIdx = list.indexOf(t);
  if (prevIdx >= 0) list.splice(prevIdx, 1);
  list.push(t);
  promptHistoryStore[channelKey] = list.slice(-PROMPT_HISTORY_MAX_PER_CHANNEL);
  savePromptHistoryStore(promptHistoryStore);
  for (const k of Object.keys(promptHistoryNav)) {
    if (k.endsWith(`:${channelKey}`)) {
      delete promptHistoryNav[k];
    }
  }
}

function resetPromptHistoryNav(navKey) {
  if (navKey) delete promptHistoryNav[navKey];
}

function handlePromptHistoryKeydown(e, ta, channelKey, navKey, { maxHeight = 160, onUpdate = null } = {}) {
  if (!ta || !channelKey || !navKey) return false;
  if (e.isComposing || e.keyCode === 229 || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return false;
  if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return false;

  const val = ta.value;
  const selStart = ta.selectionStart ?? 0;
  const selEnd = ta.selectionEnd ?? 0;
  const collapsed = selStart === selEnd;
  const onFirstLine = collapsed && !val.slice(0, selStart).includes("\n");
  const onLastLine = collapsed && !val.slice(selEnd).includes("\n");

  if (e.key === "ArrowUp") {
    if (val !== "" && !onFirstLine) return false;
    let nav = promptHistoryNav[navKey];
    if (!nav) {
      const snapshot = getChannelPromptHistory(channelKey);
      if (!snapshot.length) return false;
      nav = { index: snapshot.length - 1, draft: val, snapshot };
      promptHistoryNav[navKey] = nav;
    } else if (nav.index > 0) {
      nav.index -= 1;
    } else {
      e.preventDefault();
      return true;
    }
    ta.value = nav.snapshot[nav.index];
    scheduleTextareaResize(ta, maxHeight);
    ta.setSelectionRange(ta.value.length, ta.value.length);
    if (typeof onUpdate === "function") onUpdate(ta.value);
    e.preventDefault();
    return true;
  }

  const nav = promptHistoryNav[navKey];
  if (!nav || !onLastLine) return false;
  if (nav.index < nav.snapshot.length - 1) {
    nav.index += 1;
    ta.value = nav.snapshot[nav.index];
  } else {
    ta.value = nav.draft;
    delete promptHistoryNav[navKey];
  }
  scheduleTextareaResize(ta, maxHeight);
  ta.setSelectionRange(ta.value.length, ta.value.length);
  if (typeof onUpdate === "function") onUpdate(ta.value);
  e.preventDefault();
  return true;
}

let lastLineBreakAt = 0;
let handledBeforeInputAt = 0;
let shiftHeldForEnter = false;
let pendingDoubleEnterSubmit = false;
let isComposerSubmitting = false;
let lastSubmitSig = { key: "", at: 0 };

function submitComposerSafe() {
  if (!isComposerSubmitting) {
    $("#composer-form").requestSubmit();
  }
}

function hasComposerPayload() {
  return Boolean(
    textarea.value.trim()
    || state.pendingAttachments.length
    || state.uploadingAttachments.some((u) => !u.aborted)
  );
}

function stripPrecedingNewline() {
  const pos = textarea.selectionStart;
  if (pos !== textarea.selectionEnd || pos <= 0 || textarea.value[pos - 1] !== "\n") {
    return false;
  }
  textarea.value = textarea.value.slice(0, pos - 1) + textarea.value.slice(pos);
  textarea.setSelectionRange(pos - 1, pos - 1);
  return true;
}

textarea.addEventListener("keydown", (e) => {
  markUserTyping();
  if (handlePromptHistoryKeydown(e, textarea, state.activeChannel, `main:${state.activeChannel}`, { maxHeight: 160 })) {
    lastLineBreakAt = 0;
    return;
  }
  if (e.key === "Enter") {
    if ((e.metaKey || e.ctrlKey) && !e.isComposing) {
      e.preventDefault();
      lastLineBreakAt = 0;
      submitComposerSafe();
      return;
    }
    if (e.shiftKey) {
      shiftHeldForEnter = true;
      lastLineBreakAt = 0;
      return;
    }
    shiftHeldForEnter = false;
    return;
  }
  if (!["Shift", "Control", "Meta", "Alt", "Process", "Unidentified"].includes(e.key)) {
    lastLineBreakAt = 0;
  }
});

textarea.addEventListener("beforeinput", (e) => {
  if (e.inputType !== "insertLineBreak") return;
  if (shiftHeldForEnter) {
    shiftHeldForEnter = false;
    lastLineBreakAt = 0;
    return;
  }
  const now = Date.now();
  handledBeforeInputAt = now;
  if (lastLineBreakAt > 0 && now - lastLineBreakAt <= DOUBLE_ENTER_MS && hasComposerPayload()) {
    lastLineBreakAt = 0;
    if (e.cancelable) {
      e.preventDefault();
      stripPrecedingNewline();
      submitComposerSafe();
    } else {
      pendingDoubleEnterSubmit = true;
    }
    return;
  }
  lastLineBreakAt = now;
});

textarea.addEventListener("input", (e) => {
  markUserTyping();
  resetPromptHistoryNav(`main:${state.activeChannel}`);
  scheduleTextareaResize(textarea, 160);
  if (e.inputType === "insertLineBreak") {
    if (pendingDoubleEnterSubmit) {
      pendingDoubleEnterSubmit = false;
      lastLineBreakAt = 0;
      stripPrecedingNewline();
      stripPrecedingNewline();
      submitComposerSafe();
      return;
    }
    const now = Date.now();
    if (now - handledBeforeInputAt > 50) {
      if (lastLineBreakAt > 0 && now - lastLineBreakAt <= DOUBLE_ENTER_MS && hasComposerPayload()) {
        lastLineBreakAt = 0;
        stripPrecedingNewline();
        stripPrecedingNewline();
        submitComposerSafe();
      } else {
        lastLineBreakAt = now;
      }
    }
    return;
  }
  lastLineBreakAt = 0;
  pendingDoubleEnterSubmit = false;
});

$("#btn-attach-file").addEventListener("click", () => $("#file-upload-input").click());

// ── 음성 입력: 녹음 → /api/voice/transcribe → 입력창에 텍스트만 채움 (단일/분할 공용 + 중복 녹음 가드) ──
const voiceController = (() => {
  const micSupported = () => !!navigator.mediaDevices?.getUserMedia && typeof MediaRecorder !== "undefined";
  const MAX_RECORD_MS = 120000;
  let recorder = null;
  let stream = null;
  let chunks = [];
  let autoStopTimer = null;
  let busy = false;
  let starting = false;
  let activeSession = null;

  function pickMime() {
    return ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"].find((m) =>
      MediaRecorder.isTypeSupported(m),
    );
  }

  function setButtonState(session, recording, disabled = null) {
    const btn = session?.getBtn?.();
    if (!btn) return;
    btn.classList.toggle("is-recording", recording);
    btn.setAttribute("aria-pressed", String(recording));
    if (disabled !== null) btn.disabled = disabled;
  }

  function releaseStream() {
    stream?.getTracks().forEach((t) => t.stop());
    stream = null;
  }

  function blobToBase64(blob) {
    return new Promise((resolve, reject) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result).split(",")[1] || "");
      fr.onerror = () => reject(fr.error);
      fr.readAsDataURL(blob);
    });
  }

  function insertIntoTarget(session, text) {
    const ta = session?.getTextarea?.();
    if (!ta) return false;
    const cur = ta.value;
    const start = ta.selectionStart ?? cur.length;
    const end = ta.selectionEnd ?? cur.length;
    const before = cur.slice(0, start);
    const sep = before && !/\s$/.test(before) ? " " : "";
    ta.value = before + sep + text + cur.slice(end);
    const pos = (before + sep + text).length;
    ta.setSelectionRange(pos, pos);
    ta.dispatchEvent(new Event("input", { bubbles: true }));
    ta.focus();
    return true;
  }

  async function finish(session, mime) {
    busy = true;
    setButtonState(session, false, true);
    session.showToast("받아쓰는 중…", "info", 0);
    try {
      const blob = new Blob(chunks, { type: mime });
      chunks = [];
      if (blob.size < 1000) {
        session.showToast("녹음이 너무 짧아", "error");
        return;
      }
      const audio_base64 = await blobToBase64(blob);
      const res = await api("/api/voice/transcribe", {
        method: "POST",
        body: JSON.stringify({ mime_type: mime.split(";")[0], audio_base64 }),
      });
      const text = String(res.text || "").trim();
      if (!text) {
        session.showToast("음성을 알아듣지 못했어", "error");
        return;
      }
      if (insertIntoTarget(session, text)) {
        session.showToast("입력창에 채웠어. 확인 후 전송을 눌러", "info");
      }
    } catch (err) {
      session.showToast(`음성 전사 실패: ${err.message}`, "error", 5000);
    } finally {
      busy = false;
      starting = false;
      setButtonState(session, false, false);
      if (activeSession === session) activeSession = null;
    }
  }

  async function startRecording(session) {
    activeSession = session;
    starting = true;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch {
      starting = false;
      if (activeSession === session) activeSession = null;
      session.showToast("마이크 권한이 필요해 (HTTPS 접속 여부도 확인)", "error", 5000);
      return;
    }

    const mime = pickMime() || "";
    try {
      recorder = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    } catch (err) {
      releaseStream();
      recorder = null;
      starting = false;
      if (activeSession === session) activeSession = null;
      session.showToast(`녹음을 시작할 수 없어: ${err.message}`, "error", 5000);
      return;
    }

    chunks = [];
    recorder.ondataavailable = (e) => e.data.size && chunks.push(e.data);
    recorder.onstop = () => {
      clearTimeout(autoStopTimer);
      autoStopTimer = null;
      const recordedMime = recorder?.mimeType || mime || "audio/webm";
      recorder = null;
      releaseStream();
      setButtonState(session, false);
      finish(session, recordedMime);
    };

    try {
      recorder.start();
    } catch (err) {
      releaseStream();
      recorder = null;
      starting = false;
      if (activeSession === session) activeSession = null;
      session.showToast(`녹음 시작 실패: ${err.message}`, "error", 5000);
      return;
    }

    starting = false;
    setButtonState(session, true);
    session.showToast("녹음 중… 다시 누르면 받아쓰기", "info", 0);
    autoStopTimer = setTimeout(() => recorder?.state === "recording" && recorder.stop(), MAX_RECORD_MS);
  }

  function trigger(target) {
    if (!target) return;
    if (busy || starting) {
      if (activeSession && activeSession.key !== target.key) {
        target.showToast("다른 창에서 음성을 처리 중이야. 잠시만 기다려 줘", "info", 2600);
      }
      return;
    }
    if (recorder?.state === "recording") {
      if (activeSession && activeSession.key === target.key) {
        recorder.stop();
      } else {
        target.showToast("다른 창에서 이미 녹음 중이야. 먼저 녹음을 마쳐 줘", "info", 3000);
      }
      return;
    }
    if (!micSupported()) {
      target.showToast("이 주소(http)에서는 마이크를 사용할 수 없습니다. HTTPS 또는 localhost로 접속해 주세요.", "error", 7000);
      return;
    }
    startRecording(target);
  }

  function onSlotsSwapped(fromIdx, toIdx) {
    if (!activeSession || !Number.isInteger(activeSession.slotIdx)) return;
    if (activeSession.slotIdx === fromIdx) {
      activeSession.slotIdx = toIdx;
      activeSession.key = `split:${toIdx}`;
    } else if (activeSession.slotIdx === toIdx) {
      activeSession.slotIdx = fromIdx;
      activeSession.key = `split:${fromIdx}`;
    }
  }

  return { trigger, onSlotsSwapped };
})();

(function initSingleVoiceInput() {
  const btn = $("#btn-voice");
  if (!btn) return;
  btn.hidden = false;
  btn.addEventListener("click", () => {
    voiceController.trigger({
      key: "single",
      slotIdx: null,
      getBtn: () => $("#btn-voice"),
      getTextarea: () => $("#prompt-input"),
      showToast: (text, kind, durationMs) => showComposerToast(text, kind, durationMs),
    });
  });
})();

$("#file-upload-input").addEventListener("change", async (e) => {
  const input = e.target;
  try {
    await uploadFiles(input.files);
  } catch (err) {
    alert(`파일 업로드 실패: ${err.message}`);
  } finally {
    input.value = "";
  }
});

textarea.addEventListener("paste", async (e) => {
  const files = [...(e.clipboardData?.files || [])];
  if (!files.length) return;
  e.preventDefault();
  try {
    await uploadFiles(files);
  } catch (err) {
    alert(`이미지 붙여넣기 실패: ${err.message}`);
  }
});

const composerForm = $("#composer-form");
composerForm.addEventListener("dragover", (e) => {
  if (e.dataTransfer?.types?.includes("Files")) {
    e.preventDefault();
    composerForm.classList.add("is-dragover");
  }
});
composerForm.addEventListener("dragleave", () => {
  composerForm.classList.remove("is-dragover");
});
composerForm.addEventListener("drop", async (e) => {
  const files = [...(e.dataTransfer?.files || [])];
  composerForm.classList.remove("is-dragover");
  if (!files.length) return;
  e.preventDefault();
  try {
    await uploadFiles(files);
  } catch (err) {
    alert(`드롭 업로드 실패: ${err.message}`);
  }
});

composerForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (isComposerSubmitting) return;

  if (state.uploadingAttachments.some((u) => !u.aborted)) {
    const cur = parseChannel(state.activeChannel);
    const bcTargets = cur.kind === "all" ? $$(".bc-target:checked").map((el) => el.value) : [];
    if (!bcTargets.length && cur.kind === "all") {
      alert("좌측에서 에이전트나 Herdr 터미널을 선택하거나 아래 동시 지시 대상을 체크해 주세요.");
      return;
    }
    if (!queuedSubmitState) {
      queuedSubmitState = {
        channelSnapshot: state.activeChannel,
        bcTargetsSnapshot: bcTargets,
      };
      syncSendButtonState();
      renderPendingAttachments();
    }
    return;
  }

  const prevText = textarea.value;
  const content = prevText.trim();
  const prevAttachments = [...state.pendingAttachments];
  const attachments = prevAttachments.map((a) => ({ path: a.path, name: a.name, kind: a.kind, raw_url: a.raw_url, size: a.size }));
  if (!content && !attachments.length) return;

  const cur = parseChannel(state.activeChannel);
  const bcTargets = cur.kind === "all" ? $$(".bc-target:checked").map((el) => el.value) : [];

  if (!bcTargets.length && cur.kind === "all") {
    alert("좌측에서 에이전트나 Herdr 터미널을 선택하거나 아래 동시 지시 대상을 체크해 주세요.");
    return;
  }
  if (content) recordChannelPromptHistory(state.activeChannel, content);

  const submitKey = `${state.activeChannel}|${content}|${attachments.map((a) => a.path).join(",")}`;
  const now = Date.now();
  if (lastSubmitSig.key === submitKey && now - lastSubmitSig.at <= SUBMIT_DEDUPE_MS) {
    textarea.value = "";
    resetTextareaHeight(textarea);
    lastLineBreakAt = 0;
    pendingDoubleEnterSubmit = false;
    return;
  }

  isComposerSubmitting = true;
  lastSubmitSig = { key: submitKey, at: now };
  $("#btn-send").disabled = true;

  // Clear immediately before awaiting network so mobile rapid retries cannot re-submit
  textarea.value = "";
  resetTextareaHeight(textarea);
  lastLineBreakAt = 0;
  pendingDoubleEnterSubmit = false;
  state.pendingAttachments = [];
  renderPendingAttachments();

  try {
    if (!bcTargets.length && cur.kind === "room") {
      await api(`/api/rooms/${encodeURIComponent(cur.id)}/send`, {
        method: "POST",
        body: JSON.stringify({ content, attachments }),
      });
    } else if (!bcTargets.length && cur.kind === "herdr") {
      const parsedSlash = !attachments.length ? parseHerdrSlashInput(content) : { base: "", full: "" };
      if (parsedSlash.base) {
        await runHerdrSlash(parsedSlash.full);
      } else {
        await api(`/api/herdr/panes/${encodeURIComponent(cur.id)}/send`, {
          method: "POST",
          body: JSON.stringify({ content, attachments }),
        });
      }
    } else {
      const ag = getActiveAgent();
      const convId = ag && !bcTargets.length ? state.conversations[ag.id] || "" : "";
      await api("/api/send", {
        method: "POST",
        body: JSON.stringify({
          target_agent: cur.id,
          broadcast_targets: bcTargets,
          mode: ag?.default_mode || "",
          title: "",
          content,
          attachments,
          conversation_id: convId,
        }),
      });
    }
    prevAttachments.forEach(revokeAttachmentPreview);
  } catch (err) {
    lastSubmitSig = { key: "", at: 0 };
    if (!textarea.value && prevText) {
      textarea.value = prevText;
      textarea.style.height = "auto";
      textarea.style.height = `${Math.min(textarea.scrollHeight, 160)}px`;
    }
    if (!state.pendingAttachments.length && prevAttachments.length) {
      state.pendingAttachments = prevAttachments;
      renderPendingAttachments();
    } else {
      prevAttachments.forEach(revokeAttachmentPreview);
    }
    alert(`전송 실패: ${err.message}`);
  } finally {
    isComposerSubmitting = false;
    $("#btn-send").disabled = false;
  }
});

// Terminal Screen Dialog (with 500ms LIVE auto-refresh)
function stopTerminalLive() {
  if (state.terminalLive.timer) {
    clearInterval(state.terminalLive.timer);
    state.terminalLive.timer = null;
  }
  state.terminalLive.paneId = "";
  state.terminalLive.busy = false;
}

function syncTerminalLiveControls() {
  const paused = state.terminalLive.paused;
  $("#term-live-badge").textContent = paused ? "PAUSED" : "LIVE";
  $("#term-live-badge").classList.toggle("is-paused", paused);
  $("#btn-toggle-term-live").textContent = paused ? "실시간 재개" : "일시정지";
}

function startTerminalLive(paneId) {
  stopTerminalLive();
  state.terminalLive.paneId = paneId;
  state.terminalLive.paused = false;
  syncTerminalLiveControls();
  state.terminalLive.timer = setInterval(async () => {
    const dlg = $("#terminal-dialog");
    if (!dlg.open || state.terminalLive.paused || state.terminalLive.busy) return;
    state.terminalLive.busy = true;
    try {
      const pre = $("#terminal-screen-pre");
      const prevScrollTop = pre.scrollTop;
      const nearBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
      const res = await api(`/api/herdr/panes/${encodeURIComponent(paneId)}/screen?lines=${TERMINAL_SCREEN_LINES}`);
      const nextText = res.text || "(화면 출력 없음)";
      if (setTerminalPreContent(pre, nextText)) {
        if (nearBottom) {
          pre.scrollTop = pre.scrollHeight;
        } else {
          pre.scrollTop = prevScrollTop;
        }
      }
    } catch {
      // Ignore transient poll errors
    } finally {
      state.terminalLive.busy = false;
    }
  }, 500);
}

$("#terminal-dialog").addEventListener("close", () => {
  stopTerminalLive();
  const inp = $("#term-text-input");
  if (inp) inp.value = "";
});

$("#btn-toggle-term-live").addEventListener("click", () => {
  state.terminalLive.paused = !state.terminalLive.paused;
  syncTerminalLiveControls();
});

function openAccountSwitchDialog(targetPane = null) {
  const pane = targetPane || getActiveHerdrPane();
  if (!pane || pane.agent !== "agy") return;
  const dlg = $("#account-switch-dialog");
  const list = $("#acc-switch-list");
  const status = $("#acc-switch-status");
  const cur = findCockpitAccountForPane(pane);
  const curPrefix = cur ? String(cur.email).split("@")[0] : String(pane.account || "").trim();
  $("#acc-switch-pane").textContent = `· ${pane.machine ? `${pane.machine} · ` : ""}${curPrefix || pane.pane_id}`;
  status.textContent = "";
  const busy = isHerdrPaneBusy(pane, `herdr:${pane.pane_id}`);
  const rows = (state.cockpit?.accounts || [])
    .filter((acc) => acc && !acc.disabled)
    .map((acc) => {
      const prefix = String(acc.email).split("@")[0];
      const wk = getCockpitUsablePct(acc, "gemini:weekly");
      const h5 = getCockpitUsablePct(acc, "gemini:5h");
      const hasNeon = (acc.models || []).some((m) => /neon/i.test(String(m?.name || "")));
      return { acc, prefix, wk, h5, hasNeon };
    })
    .sort((x, y) => (y.wk < 0 ? -1 : y.wk) - (x.wk < 0 ? -1 : x.wk));
  const bestPrefix = rows.find((r) => r.prefix !== curPrefix && r.wk > 0)?.prefix || "";
  list.innerHTML = "";
  for (const r of rows) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "btn btn-ghost btn-sm";
    b.style.cssText = "display:flex;justify-content:space-between;text-align:left";
    const isCur = r.prefix === curPrefix;
    const f = (v) => (v >= 0 ? `${v}%` : "-");
    const neonTag = r.hasNeon ? " ⚡Neon" : "";
    b.innerHTML = `<span>${escapeHtml(r.prefix)}${neonTag}${isCur ? " (현재)" : ""}${r.prefix === bestPrefix ? " ⭐추천" : ""}</span><span>주간 ${f(r.wk)} · 5h ${f(r.h5)}</span>`;
    b.disabled = isCur || busy;
    b.addEventListener("click", async () => {
      list.querySelectorAll("button").forEach((x) => (x.disabled = true));
      status.textContent = `${r.prefix}(으)로 전환 중… 약 10~30초 걸려요.`;
      try {
        await api(`/api/herdr/panes/${encodeURIComponent(pane.pane_id)}/switch-account`, {
          method: "POST",
          body: JSON.stringify({ account: r.prefix }),
        });
        status.textContent = "전환 완료!";
        setTimeout(() => dlg.close(), 900);
      } catch (err) {
        status.textContent = `전환 실패: ${err.message}`;
        list.querySelectorAll("button").forEach((x, i) => (x.disabled = rows[i]?.prefix === curPrefix));
      }
    });
    list.appendChild(b);
  }
  if (busy) status.textContent = "작업 중에는 전환할 수 없어요. 끝나거나 중단한 뒤 눌러주세요.";
  dlg.showModal();
}

$("#btn-switch-account")?.addEventListener("click", () => openAccountSwitchDialog());

$("#btn-stop-herdr")?.addEventListener("click", () => {
  const pane = getActiveHerdrPane();
  if (pane) interruptHerdrPane(pane.pane_id, $("#btn-stop-herdr"));
});

$("#btn-view-terminal").addEventListener("click", async () => {
  const pane = getActiveHerdrPane();
  if (pane) openTerminalDialogForPane(pane.pane_id);
});

function getActiveTerminalPaneId() {
  return state.terminalLive.paneId || getActiveHerdrPane()?.pane_id || "";
}

async function sendTerminalKey(key) {
  const paneId = getActiveTerminalPaneId();
  if (!paneId || !key) return;
  try {
    await api(`/api/herdr/panes/${encodeURIComponent(paneId)}/keys`, {
      method: "POST",
      body: JSON.stringify({ keys: [key] }),
    });
    setTimeout(() => refreshTerminalScreenNow(paneId, { forceBottom: true }).catch(() => {}), 180);
  } catch (err) {
    alert(`키 전송 실패: ${err.message}`);
  }
}

async function sendTerminalText(submit) {
  const paneId = getActiveTerminalPaneId();
  if (!paneId) return;
  const input = $("#term-text-input");
  const typeBtn = $("#btn-term-type-only");
  const sendBtn = $("#btn-term-send-text");
  const val = input ? input.value : "";
  if (!val && !submit) {
    input?.focus();
    return;
  }
  if (!val && submit) {
    await sendTerminalKey("Enter");
    return;
  }
  if (typeBtn) typeBtn.disabled = true;
  if (sendBtn) sendBtn.disabled = true;
  try {
    await api(`/api/herdr/panes/${encodeURIComponent(paneId)}/text`, {
      method: "POST",
      body: JSON.stringify({ text: val, submit: Boolean(submit) }),
    });
    if (input) input.value = "";
    setTimeout(() => refreshTerminalScreenNow(paneId, { forceBottom: true }).catch(() => {}), 180);
  } catch (err) {
    alert(`텍스트 전송 실패: ${err.message}`);
  } finally {
    if (typeBtn) typeBtn.disabled = false;
    if (sendBtn) sendBtn.disabled = false;
  }
}

$("#btn-refresh-terminal").addEventListener("click", async () => {
  const paneId = getActiveTerminalPaneId();
  if (paneId) await refreshTerminalScreenNow(paneId, { forceBottom: true });
});

for (const btn of $$(".term-key-btn")) {
  btn.addEventListener("click", () => {
    sendTerminalKey(btn.dataset.key);
  });
}

$("#term-input-form")?.addEventListener("submit", (e) => {
  e.preventDefault();
  sendTerminalText(true);
});

$("#btn-term-type-only")?.addEventListener("click", () => {
  sendTerminalText(false);
});

$("#terminal-dialog").addEventListener("keydown", (e) => {
  const dlg = $("#terminal-dialog");
  if (!dlg?.open || e.isComposing || e.keyCode === 229) return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === "Escape") return;

  const input = $("#term-text-input");
  const inInput = input && (e.target === input || document.activeElement === input);
  const keyMap = {
    ArrowUp: "Up",
    ArrowDown: "Down",
    ArrowLeft: "Left",
    ArrowRight: "Right",
  };

  if (inInput) {
    if (e.key === "Enter") {
      e.preventDefault();
      sendTerminalText(!e.shiftKey);
      return;
    }
    if (!input.value) {
      if (e.key === "ArrowUp" || e.key === "ArrowDown") {
        e.preventDefault();
        sendTerminalKey(keyMap[e.key]);
        return;
      }
      if (e.key === "Tab") {
        e.preventDefault();
        sendTerminalKey(e.shiftKey ? "Shift+Tab" : "Tab");
        return;
      }
      if (e.key === "Backspace") {
        e.preventDefault();
        sendTerminalKey("Backspace");
        return;
      }
    }
    return;
  }

  if (keyMap[e.key]) {
    e.preventDefault();
    sendTerminalKey(keyMap[e.key]);
    return;
  }
  if (e.key === "Tab") {
    e.preventDefault();
    sendTerminalKey(e.shiftKey ? "Shift+Tab" : "Tab");
    return;
  }
  if (e.key === "Backspace") {
    e.preventDefault();
    sendTerminalKey("Backspace");
    return;
  }
  const onControl = e.target && e.target.closest("button, a, input, textarea, select");
  if (e.key === "Enter" && !onControl) {
    e.preventDefault();
    sendTerminalKey("Enter");
    return;
  }
  if (e.key === " " && !onControl) {
    e.preventDefault();
    sendTerminalKey("Space");
    return;
  }
  if (e.key.length === 1 && e.key !== " " && !onControl && input) {
    input.focus();
  }
});

function openEffortDialog(pane, res) {
  const dlg = $("#effort-dialog");
  const titleEl = $("#effort-dialog-title");
  const metaEl = $("#effort-dialog-meta");
  const listEl = $("#effort-options-list");
  if (!dlg || !metaEl || !listEl) return;

  const { name } = splitHerdrLabel(pane);
  const modelLabel = res.model || pane.model || "현재 모델";
  const current = String(res.current_effort || "").toLowerCase();
  const levels = Array.isArray(res.available_efforts) ? res.available_efforts : [];

  if (titleEl) titleEl.textContent = `${name} (${pane.pane_id}) · /efforts`;
  metaEl.textContent = `모델: ${modelLabel}${current ? ` · 현재: ${current}` : ""}`;
  listEl.innerHTML = levels
    .map((lv) => {
      const isCur = lv === current;
      const desc = EFFORT_LEVEL_DESC[lv] || "추론 강도 설정";
      return `
        <button type="button" class="effort-option-btn ${isCur ? "is-current" : ""}" data-effort-level="${escapeHtml(lv)}">
          <span class="effort-option-main">
            <span class="effort-option-name">${escapeHtml(lv)}</span>
            <span class="effort-option-desc">${escapeHtml(desc)}</span>
          </span>
          ${isCur ? `<span class="effort-current-badge">현재</span>` : ""}
        </button>
      `;
    })
    .join("");

  for (const btn of listEl.querySelectorAll(".effort-option-btn")) {
    btn.addEventListener("click", async () => {
      const level = btn.dataset.effortLevel;
      if (!level) return;
      dlg.close();
      await runHerdrSlash(`/efforts ${level}`, pane.pane_id);
    });
  }
  dlg.showModal();
}

$("#btn-effort-cancel")?.addEventListener("click", () => $("#effort-dialog")?.close());

async function runHerdrSlash(command, targetPaneId = null, { slotIdx = null } = {}) {
  $("#slash-cmd-popover")?.hidePopover?.();
  if (Number.isInteger(slotIdx)) {
    getSplitPaneEl(slotIdx)?.querySelector(".split-slash-popover")?.hidePopover?.();
  }
  const paneId = targetPaneId || (() => {
    const cur = parseChannel(state.activeChannel);
    return cur.kind === "herdr" ? cur.id : null;
  })();
  const pane = paneId ? state.herdrPanes.find((p) => p.pane_id === paneId) : null;
  const allowedSlash = getAllowedSlashCommandsForPane(pane);
  if (!pane || !allowedSlash.length) {
    alert("슬래시 명령은 agy 또는 OmO 터미널 채널에서만 사용할 수 있습니다.");
    return;
  }
  const { base: baseCmd, full: normalizedCmd } = parseHerdrSlashInput(command);
  if (!baseCmd || !allowedSlash.includes(baseCmd)) {
    alert(
      pane.agent === "pi"
        ? "OmO 터미널에서는 /model, /efforts, /compact, /new 명령만 사용할 수 있습니다."
        : `지원하지 않는 슬래시 명령입니다: ${command}`,
    );
    return;
  }

  const slashMenuBtn = $("#btn-slash-menu");
  const usageBtn = $("#btn-cmd-usage");
  const modelBtn = $("#btn-cmd-model");
  const effortsBtn = $("#btn-cmd-efforts");
  const compactBtn = $("#btn-cmd-compact");
  const newCmdBtn = $("#btn-cmd-new");
  const sendBtn = $("#btn-send");
  const singleBtns = [slashMenuBtn, usageBtn, modelBtn, effortsBtn, compactBtn, newCmdBtn, sendBtn].filter(Boolean);
  const splitPaneEl = Number.isInteger(slotIdx) ? getSplitPaneEl(slotIdx) : null;
  const splitBtns = splitPaneEl
    ? [
        splitPaneEl.querySelector(".split-slash-trigger"),
        splitPaneEl.querySelector(".split-send-btn"),
        ...splitPaneEl.querySelectorAll(".split-slash-btn"),
      ].filter(Boolean)
    : [];
  for (const b of [...singleBtns, ...splitBtns]) b.disabled = true;
  try {
    const res = await api(`/api/herdr/panes/${encodeURIComponent(pane.pane_id)}/slash`, {
      method: "POST",
      body: JSON.stringify({ command: normalizedCmd }),
    });
    if (res.interactive) {
      if (res.picker === "efforts") {
        openEffortDialog(pane, res);
      } else {
        $("#terminal-dialog-title").textContent = `${splitHerdrLabel(pane).name} (${pane.pane_id}) · ${normalizedCmd}`;
        const pre = $("#terminal-screen-pre");
        pre.dataset.rawText = "";
        setTerminalPreContent(pre, res.screen_text || res.text || "(화면 출력 없음)");
        const dlg = $("#terminal-dialog");
        safeShowModal(dlg);
        dlg.focus({ preventScroll: true });
        scrollTerminalToBottom(pre);
        startTerminalLive(pane.pane_id);
      }
    } else {
      if (baseCmd === "/new" || baseCmd === "/clear") {
        pane.transcript_usage = { user_turns: 0, steps: 0, full_kb: 0, pct: 0, level: "ok", recommended_action: "" };
        syncStageHeader();
        renderSidebar();
        renderOverviewWall();
        await loadHerdrHistory(pane.pane_id);
      }
      if (Number.isInteger(slotIdx)) {
        const sFeed = getSplitPaneEl(slotIdx)?.querySelector(".split-chat-feed");
        if (sFeed) sFeed.scrollTop = sFeed.scrollHeight;
      } else {
        const feed = $("#chat-feed");
        if (feed && !feed.hidden) feed.scrollTop = feed.scrollHeight;
      }
    }
  } catch (err) {
    alert(`${normalizedCmd} 실행 실패: ${err.message}`);
  } finally {
    for (const b of [...singleBtns, ...splitBtns]) b.disabled = false;
    if (Number.isInteger(slotIdx)) renderSplitAttachments(slotIdx);
  }
}

$("#slash-cmd-popover").addEventListener("toggle", (e) => {
  const trigger = $("#btn-slash-menu");
  const isOpen = e.newState === "open";
  trigger.setAttribute("aria-expanded", isOpen ? "true" : "false");
  if (isOpen && !CSS.supports("position-area: block-start")) {
    const pop = $("#slash-cmd-popover");
    const rect = trigger.getBoundingClientRect();
    pop.style.bottom = `${Math.max(8, window.innerHeight - rect.top + 8)}px`;
    pop.style.right = `${Math.max(8, window.innerWidth - rect.right)}px`;
    pop.style.left = "auto";
    pop.style.top = "auto";
  }
});

$("#btn-cmd-usage").addEventListener("click", () => runHerdrSlash("/usage"));
$("#btn-cmd-model").addEventListener("click", () => runHerdrSlash("/model"));
$("#btn-cmd-efforts")?.addEventListener("click", () => runHerdrSlash("/efforts"));
$("#btn-cmd-compact")?.addEventListener("click", () => runHerdrSlash("/compact"));
$("#btn-cmd-new")?.addEventListener("click", () => runHerdrSlash("/new"));
$("#btn-conv-compact")?.addEventListener("click", () => runHerdrSlash("/compact"));
$("#btn-conv-new")?.addEventListener("click", () => runHerdrSlash("/new"));
$("#btn-conv-dismiss")?.addEventListener("click", () => {
  const banner = $("#conv-threshold-banner");
  const key = banner?.dataset?.dismissKey;
  if (key) state.dismissedConvThresholds[key] = true;
  if (banner) banner.hidden = true;
});

$("#btn-new-conv").addEventListener("click", () => {
  const cur = parseChannel(state.activeChannel);
  if (cur.kind === "agent") {
    delete state.conversations[cur.id];
    syncStageHeader();
  }
});

async function runSync() {
  await api("/api/git/sync", { method: "POST" });
}
$("#btn-sync-git").addEventListener("click", runSync);
$("#btn-sync-git-menu").addEventListener("click", async () => {
  $("#stage-more-menu").hidePopover?.();
  await runSync();
});

$("#btn-health-check").addEventListener("click", async () => {
  $("#stage-more-menu").hidePopover?.();
  const ag = getActiveAgent();
  if (!ag) return;
  const res = await api(`/api/agents/${ag.id}/health`, { method: "POST" });
  state.agentStatus[ag.id] = {
    status: res.auth_required ? "auth_required" : res.ok ? "ok" : "error",
    detail: res.error || "정상",
  };
  renderSidebar();
  syncStageHeader();
});

$("#btn-add-agent").addEventListener("click", () => openAgentModal(null));
$("#btn-edit-active").addEventListener("click", () => {
  $("#stage-more-menu").hidePopover?.();
  const ag = getActiveAgent();
  if (ag) openAgentModal(ag);
});
$("#f-driver").addEventListener("change", toggleDriverFields);
$("#btn-cancel-agent").addEventListener("click", () => $("#agent-dialog").close());
$("#btn-delete-agent").addEventListener("click", async () => {
  if (!state.editingAgentId || !confirm(`${state.editingAgentId} 에이전트를 삭제할까요?`)) return;
  await api(`/api/agents/${state.editingAgentId}`, { method: "DELETE" });
  state.activeChannel = "all";
  saveActiveChannel(state.activeChannel);
  cancelQueuedSubmit();
  $("#agent-dialog").close();
});

$("#agent-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const payload = {
    id: $("#f-id").value.trim(),
    name: $("#f-name").value.trim(),
    driver: $("#f-driver").value,
    default_mode: $("#f-default-mode").value,
    inbox_id: $("#f-inbox-id").value.trim() || $("#f-id").value.trim(),
    color: $("#f-color").value,
    herdr_match: $("#f-herdr-match").value.trim(),
    cwd: $("#f-cwd").value.trim(),
    model: $("#f-model").value.trim(),
    description: $("#f-desc").value.trim(),
    enabled: $("#f-enabled").checked,
  };
  try {
    if (state.editingAgentId) {
      await api(`/api/agents/${state.editingAgentId}`, { method: "PUT", body: JSON.stringify(payload) });
    } else {
      await api("/api/agents", { method: "POST", body: JSON.stringify(payload) });
    }
    $("#agent-dialog").close();
  } catch (err) {
    alert(`저장 실패: ${err.message}`);
  }
});

$("#btn-open-settings").addEventListener("click", () => {
  $("#s-repo").value = state.settings.shared_git_repo || "";
  $("#s-poll").value = state.settings.git_poll_seconds || 8;
  $("#s-relay").checked = Boolean(state.settings.auto_relay_wake);
  $("#s-macos").checked = Boolean(state.settings.macos_notify);
  $("#s-discord").value = state.settings.discord_webhook_url || "";
  $("#s-slack").value = state.settings.slack_webhook_url || "";
  $("#settings-dialog").showModal();
});
$("#btn-cancel-settings").addEventListener("click", () => $("#settings-dialog").close());
$("#settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = await api("/api/settings", {
    method: "PUT",
    body: JSON.stringify({
      shared_git_repo: $("#s-repo").value.trim(),
      git_poll_seconds: Number($("#s-poll").value),
      auto_relay_wake: $("#s-relay").checked,
      macos_notify: $("#s-macos").checked,
      discord_webhook_url: $("#s-discord").value.trim(),
      slack_webhook_url: $("#s-slack").value.trim(),
    }),
  });
  state.settings = res.settings;
  $("#settings-dialog").close();
});

function initVisualViewportSync() {
  let rafId = 0;

  const syncVisualViewport = () => {
    rafId = 0;
    const vv = window.visualViewport;
    if (!vv) return;

    const feed = $("#chat-feed");
    const wasNearBottom = feed ? (feed.scrollHeight - feed.scrollTop - feed.clientHeight) < 90 : false;

    const isMobile = window.matchMedia("(max-width: 820px)").matches;
    const heightDiff = window.innerHeight - vv.height;
    const keyboardOpen = heightDiff > 120;
    const shouldPin = vv.height > 150 && (keyboardOpen || vv.offsetTop > 0 || isMobile);

    if (shouldPin) {
      document.documentElement.style.setProperty("--app-height", `${Math.round(vv.height)}px`);
      document.documentElement.style.setProperty("--app-offset-top", `${Math.max(0, Math.round(vv.offsetTop))}px`);
    } else {
      document.documentElement.style.setProperty("--app-height", "100dvh");
      document.documentElement.style.setProperty("--app-offset-top", "0px");
    }

    const wasOpen = document.body.classList.contains("is-kbd-open");
    document.body.classList.toggle("is-kbd-open", keyboardOpen);

    if (!wasOpen && keyboardOpen && feed && wasNearBottom) {
      requestAnimationFrame(() => {
        feed.scrollTop = feed.scrollHeight;
      });
    }
  };

  const scheduleSync = () => {
    if (rafId) return;
    rafId = requestAnimationFrame(syncVisualViewport);
  };

  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", scheduleSync);
    window.visualViewport.addEventListener("scroll", scheduleSync);
  }
  window.addEventListener("resize", scheduleSync);
  window.addEventListener("orientationchange", () => setTimeout(scheduleSync, 150));

  const promptEl = $("#prompt-input");
  if (promptEl) {
    promptEl.addEventListener("focus", () => {
      setTimeout(syncVisualViewport, 120);
      setTimeout(syncVisualViewport, 320);
    });
    promptEl.addEventListener("blur", () => {
      setTimeout(() => {
        if (window.scrollY > 0) {
          window.scrollTo(0, 0);
        }
        syncVisualViewport();
      }, 120);
    });
  }

  syncVisualViewport();
}

function parseCockpitResetMs(val) {
  if (!val) return Number.POSITIVE_INFINITY;
  const ms = typeof val === "number" ? (val > 1e12 ? val : val * 1000) : Date.parse(val);
  return Number.isFinite(ms) && ms > 0 ? ms : Number.POSITIVE_INFINITY;
}

function formatCockpitCountdown(val) {
  const ms = parseCockpitResetMs(val);
  if (!Number.isFinite(ms)) return "-";
  const diffSec = Math.floor((ms - Date.now()) / 1000);
  if (diffSec <= 0) return "리셋 가능";
  const d = Math.floor(diffSec / 86400);
  const h = Math.floor((diffSec % 86400) / 3600);
  const m = Math.floor((diffSec % 3600) / 60);
  if (d > 0) return `${d}일 ${h}시간 후`;
  if (h > 0) return `${h}시간 ${m}분 후`;
  return `${m}분 후`;
}

function formatCockpitTime(ts) {
  if (!ts) return "-";
  const d = typeof ts === "number" ? new Date(ts > 1e12 ? ts : ts * 1000) : new Date(ts);
  if (Number.isNaN(d.getTime())) return String(ts);
  return d.toLocaleString("ko-KR", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function getCockpitClaudeVersion(acc) {
  const candidates = [];
  const groups = Array.isArray(acc?.summary_groups) ? acc.summary_groups : [];
  for (const g of groups) {
    for (const m of g?.models || []) {
      candidates.push(String(m || ""));
    }
  }
  const models = Array.isArray(acc?.models) ? acc.models : [];
  for (const m of models) {
    candidates.push(String(m?.display_name || m?.name || ""));
  }
  for (const raw of candidates) {
    const low = raw.toLowerCase();
    if (!low.includes("claude") && !low.includes("opus") && !low.includes("sonnet")) continue;
    const match = low.match(/(?:claude|opus|sonnet)[\s_-]*(\d+)[._-](\d+)/);
    if (match) return `${match[1]}.${match[2]}`;
  }
  return "";
}

function getCockpitDisplayModels(acc) {
  const models = Array.isArray(acc.models) ? acc.models : [];
  const groups = Array.isArray(acc.summary_groups) ? acc.summary_groups : [];
  const windowMap = new Map();
  for (const g of groups) {
    for (const w of g.windows || []) {
      if (w?.id) windowMap.set(w.id, w);
    }
  }
  const byName = new Map(models.map((m) => [String(m.name || "").toLowerCase(), m]));
  const tier = String(acc.subscription_tier || "").toUpperCase();
  const isFree = tier === "FREE";
  const isNonArgonGemini = (raw) => {
    const n = String(raw || "").toLowerCase();
    return n.includes("gemini") && !n.includes("argon");
  };

  let gem5h;
  let gemWk;
  let claude5h;
  let claudeWk;
  if (isFree) {
    gemWk = windowMap.get("gemini-weekly")
      || byName.get("gemini-weekly")
      || models.find((m) => isNonArgonGemini(m.name));
    claudeWk = windowMap.get("3p-weekly")
      || byName.get("3p-weekly")
      || models.find((m) => String(m.name).toLowerCase().includes("claude"));
  } else {
    gem5h = windowMap.get("gemini-5h")
      || byName.get("gemini-5h")
      || models.find((m) => isNonArgonGemini(m.name) && String(m.name).toLowerCase().includes("high"))
      || models.find((m) => isNonArgonGemini(m.name));
    gemWk = windowMap.get("gemini-weekly")
      || byName.get("gemini-weekly")
      || models.find((m) => isNonArgonGemini(m.name) && String(m.name).toLowerCase().includes("low"));
    claude5h = windowMap.get("3p-5h")
      || byName.get("3p-5h")
      || models.find((m) => String(m.name).toLowerCase().includes("claude") && !String(m.name).toLowerCase().includes("low"));
    claudeWk = windowMap.get("3p-weekly")
      || byName.get("3p-weekly")
      || models.find((m) => String(m.name).toLowerCase().includes("claude") && String(m.name).toLowerCase().includes("low"));
  }
  const argonWk = [...windowMap.entries()].find(([id]) => id.includes("argon"))?.[1]
    || byName.get("gemini-argon-wtu-weekly");

  const claudeVer = getCockpitClaudeVersion(acc);
  const claudePrefix = claudeVer ? `Claude ${claudeVer}` : "Claude";
  const gemWkExhausted = Boolean(gemWk && (gemWk.summary_exhausted || Number(gemWk.percentage ?? 100) <= 0));
  const claudeWkExhausted = Boolean(claudeWk && (claudeWk.summary_exhausted || Number(claudeWk.percentage ?? 100) <= 0));

  const out = [];
  if (gem5h) out.push({ key: "gemini:5h", label: "Gemini · 5h", weeklyExhausted: gemWkExhausted, ...gem5h });
  if (gemWk) out.push({ key: "gemini:weekly", label: "Gemini · 주간", ...gemWk });
  if (claude5h) out.push({ key: "claude:5h", label: `${claudePrefix} · 5h`, weeklyExhausted: claudeWkExhausted, ...claude5h });
  if (claudeWk) out.push({ key: "claude:weekly", label: `${claudePrefix} · 주간`, ...claudeWk });
  if (argonWk) out.push({ key: "argon:weekly", label: "Argon · 주간", ...argonWk });
  return out;
}

function hasCockpitNeonCarbon(acc) {
  const models = Array.isArray(acc.models) ? acc.models : [];
  for (const m of models) {
    const label = `${m?.name || ""} ${m?.display_name || ""}`.toLowerCase();
    if (label.includes("neon") || label.includes("carbon")) {
      return true;
    }
  }
  const groups = Array.isArray(acc.summary_groups) ? acc.summary_groups : [];
  for (const g of groups) {
    const names = (g.models || []).map((m) => String(m).toLowerCase());
    if (names.some((n) => n.includes("neon") || n.includes("carbon"))) {
      return true;
    }
  }
  return false;
}

function getCockpitMetric(acc, key) {
  return getCockpitDisplayModels(acc).find((it) => it.key === key);
}

function getCockpitUsablePct(acc, key) {
  const m = getCockpitMetric(acc, key);
  if (!m) return -1;
  if (m.weeklyExhausted) return 0;
  return typeof m.percentage === "number" ? m.percentage : -1;
}

async function loadCockpitState({ silent = false, refresh = false } = {}) {
  if (!silent) {
    state.cockpitLoading = true;
    if (state.activeView === "cockpit") {
      renderCockpitView();
    }
  }
  try {
    const ckUrl = refresh ? "/api/cockpit/state?refresh=1" : "/api/cockpit/state";
    const [ckResult, novelResult, musicResult] = await Promise.allSettled([
      api(ckUrl),
      api("/api/novel/status"),
      api("/api/flow-music/status"),
    ]);
    if (ckResult.status === "fulfilled") {
      state.cockpit = ckResult.value;
    } else {
      state.cockpit = state.cockpit || { ok: false, error: ckResult.reason?.message || "load failed", meta: {}, accounts: [] };
    }
    if (novelResult.status === "fulfilled") {
      state.novelStatus = novelResult.value;
    }
    if (musicResult.status === "fulfilled") {
      state.flowMusicStatus = musicResult.value;
    }
    renderSidebar();
  } catch (err) {
    state.cockpit = state.cockpit || { ok: false, error: err.message, meta: {}, accounts: [] };
  } finally {
    if (!silent) {
      state.cockpitLoading = false;
      if (state.activeView === "cockpit") {
        renderCockpitView();
      }
    }
  }
}

function filterAndSortCockpitAccounts(accounts, { filterKey = "all", sortKey = "current_first", query = "" } = {}) {
  const q = String(query || "").trim().toLowerCase();
  const filtered = [...(accounts || [])].filter((acc) => {
    if (q) {
      const hit = String(acc.email || "").toLowerCase().includes(q)
        || String(acc.name || "").toLowerCase().includes(q);
      if (!hit) return false;
    }
    if (filterKey === "neon_carbon") {
      if (!hasCockpitNeonCarbon(acc)) return false;
    } else if (filterKey === "ready_5h") {
      const gPct = getCockpitUsablePct(acc, "gemini:5h");
      const cPct = getCockpitUsablePct(acc, "claude:5h");
      if (gPct < 50 && cPct < 50) return false;
    } else if (filterKey === "has_flow") {
      if (!(acc.flow && Number(acc.flow.total) > 0)) return false;
    } else if (filterKey === "flow_music") {
      if (!(acc.flow_music && typeof acc.flow_music.total === "number")) return false;
    } else if (filterKey === "paid") {
      const tier = String(acc.subscription_tier || "").toUpperCase();
      if (tier !== "PRO" && tier !== "ULTRA") return false;
    }
    return true;
  });

  const metricPct = (acc, key) => getCockpitUsablePct(acc, key);
  const metricReset = (acc, key) => {
    const m = getCockpitMetric(acc, key);
    return parseCockpitResetMs(m?.reset_time);
  };

  filtered.sort((a, b) => {
    if (sortKey === "current_first") {
      const aMain = hasCockpitNeonCarbon(a);
      const bMain = hasCockpitNeonCarbon(b);
      if (aMain !== bMain) return aMain ? -1 : 1;
      if (a.is_current !== b.is_current) return a.is_current ? -1 : 1;
      return String(a.email || "").localeCompare(String(b.email || ""));
    }
    if (sortKey === "flow_total_desc") {
      return Number(b.flow?.total ?? -1) - Number(a.flow?.total ?? -1);
    }
    if (sortKey === "flow_music_desc") {
      return Number(b.flow_music?.total ?? -1) - Number(a.flow_music?.total ?? -1);
    }
    if (sortKey === "flow_reset_asc") {
      return parseCockpitResetMs(a.flow?.reset_ts) - parseCockpitResetMs(b.flow?.reset_ts);
    }
    if (sortKey === "claude_5h_desc") {
      return metricPct(b, "claude:5h") - metricPct(a, "claude:5h");
    }
    if (sortKey === "gemini_5h_desc") {
      return metricPct(b, "gemini:5h") - metricPct(a, "gemini:5h");
    }
    if (sortKey === "claude_5h_reset_asc") {
      return metricReset(a, "claude:5h") - metricReset(b, "claude:5h");
    }
    if (sortKey === "gemini_5h_reset_asc") {
      return metricReset(a, "gemini:5h") - metricReset(b, "gemini:5h");
    }
    return String(a.email || "").localeCompare(String(b.email || ""));
  });
  return filtered;
}

function buildCockpitAccountCardHtml(acc) {
  const cls = `ck-card${acc.is_current ? " is-current" : ""}${acc.disabled ? " is-disabled" : ""}`;
  const tier = String(acc.subscription_tier || "").toUpperCase();
  const tierCls = tier === "PRO" ? "is-pro" : tier === "ULTRA" ? "is-ultra" : "";
  const badges = [
    acc.is_current ? `<span class="ck-pill is-current">현재 활성</span>` : "",
    hasCockpitNeonCarbon(acc) ? `<span class="ck-pill is-argon">Neon·Carbon</span>` : "",
    tier ? `<span class="ck-pill ${tierCls}">${escapeHtml(tier)}</span>` : "",
    acc.disabled ? `<span class="ck-pill is-off">비활성</span>` : "",
  ].join("");

  const flow = acc.flow;
  const hasFlow = Boolean(flow && typeof flow.total === "number");
  let flowHtml = "";
  if (hasFlow) {
    const flowTitle = typeof flow.daily === "number" && typeof flow.base === "number"
      ? `Daily ${flow.daily.toLocaleString("ko-KR")}C · Base ${flow.base.toLocaleString("ko-KR")}C`
      : "";
    const flowResetText = flow.reset_ts ? formatCockpitCountdown(flow.reset_ts) : "";
    flowHtml = `
      <div class="ck-flow-box is-compact"${flowTitle ? ` title="${escapeHtml(flowTitle)}"` : ""}>
        <span class="ck-flow-label">Flow <span class="ck-flow-plan">${escapeHtml(flow.plan || "FREE")}</span></span>
        <span class="ck-flow-right">
          <span class="ck-flow-total">${flow.total.toLocaleString("ko-KR")} C</span>
          ${flowResetText ? `<span class="ck-flow-reset">${escapeHtml(flowResetText)}</span>` : ""}
        </span>
      </div>
    `;
  } else {
    flowHtml = `
      <div class="ck-flow-box is-compact is-empty">
        <span class="ck-flow-label">Google Flow</span>
        <span class="ck-flow-reset">스냅샷 없음</span>
      </div>
    `;
  }

  const fMusic = acc.flow_music;
  const hasMusic = Boolean(fMusic && typeof fMusic.total === "number");
  const musicTip = hasMusic && fMusic.scanned_at ? `Flow Music 스캔 ${formatCockpitTime(fMusic.scanned_at)}` : "";
  const flowMusicHtml = hasMusic
    ? `
      <div class="ck-flow-box is-compact is-music"${musicTip ? ` title="${escapeHtml(musicTip)}"` : ""}>
        <span class="ck-flow-label">🎵 Flow Music <span class="ck-flow-plan is-music">${escapeHtml(fMusic.plan || "FREE")}</span></span>
        <span class="ck-flow-right">
          <span class="ck-flow-total is-music">${fMusic.total.toLocaleString("ko-KR")} C</span>
          ${fMusic.aside_profile ? `<span class="ck-flow-reset">${escapeHtml(fMusic.aside_profile)}</span>` : ""}
        </span>
      </div>
    `
    : "";

  const items = getCockpitDisplayModels(acc);
  const modelsHtml = items.length
    ? items
        .map((it) => {
          const isExh = Boolean(it.weeklyExhausted);
          const hasPct = typeof it.percentage === "number" && Number.isFinite(it.percentage);
          const pct = isExh || !hasPct ? 0 : Math.max(0, Math.min(100, Number(it.percentage)));
          const stateCls = isExh || !hasPct ? "is-muted" : pct <= 20 ? "is-danger" : pct <= 50 ? "is-warn" : "";
          const pctText = isExh || !hasPct ? "—" : `${pct}%`;
          const subText = isExh ? "주간 한도 도달" : formatCockpitCountdown(it.reset_time);
          return `
            <div class="ck-tile${isExh ? " is-exhausted" : ""}">
              <div class="ck-tile-top">
                <span class="ck-tile-name">${escapeHtml(it.label)}</span>
                <span class="ck-pct-txt ${stateCls}">${pctText}</span>
              </div>
              <div class="ck-bar-track"><div class="ck-bar-fill ${isExh ? "" : stateCls}" style="width:${pct}%"></div></div>
              <div class="ck-tile-sub">${escapeHtml(subText)}</div>
            </div>
          `;
        })
        .join("")
    : `<div class="ck-empty-models">${escapeHtml(acc.quota_error?.message || "모델 쿼터 정보 없음")}</div>`;

  const hasErr = Boolean(acc.quota_error?.message);
  const footStatus = hasErr ? `오류: ${acc.quota_error.message}` : "정상";
  return `
    <article class="${cls}">
      <div class="ck-head">
        <div class="ck-email">${escapeHtml(acc.email)}</div>
        <div class="ck-badges">${badges}</div>
      </div>
      ${flowHtml}${flowMusicHtml}
      <div class="ck-models">${modelsHtml}</div>
      <div class="ck-foot">
        <span class="ck-foot-status"><span class="ck-status-dot${hasErr ? " is-err" : ""}" aria-hidden="true"></span>${escapeHtml(footStatus)}</span>
        <span>갱신 ${escapeHtml(formatCockpitTime(acc.usage_updated_at))}</span>
      </div>
    </article>
  `;
}

function renderCockpitGridOnly() {
  const grid = $("#cockpit-grid");
  const countEl = $("#cockpit-count-info");
  if (!grid || !state.cockpit) return;
  const accounts = state.cockpit.accounts || [];
  const filterKey = state.cockpitFilter || "all";
  const filtered = filterAndSortCockpitAccounts(accounts, {
    filterKey,
    sortKey: state.cockpitSort,
    query: state.cockpitQuery,
  });

  if (countEl) {
    const extra = Array.isArray(state.cockpit?.meta?.flow_music_extra_accounts)
      ? state.cockpit.meta.flow_music_extra_accounts
      : [];
    const extraSuffix = (filterKey === "all" || filterKey === "flow_music") && extra.length
      ? ` · 🎵 외 ${extra.map((x) => `${x.email.split("@")[0]} ${Number(x.total || 0).toLocaleString("ko-KR")}C`).join(", ")}`
      : "";
    countEl.textContent = `${filtered.length} / ${accounts.length}개 표시${extraSuffix}`;
  }

  if (!filtered.length) {
    grid.innerHTML = `<div class="ck-empty-box" style="grid-column:1/-1;">조건에 맞는 계정이 없습니다.</div>`;
    return;
  }

  grid.innerHTML = filtered.map((acc) => buildCockpitAccountCardHtml(acc)).join("");
}

function mountCockpitShell(host) {
  if ($("#cockpit-shell")) return;
  host.innerHTML = `
    <div id="cockpit-shell" class="cockpit-inner">
      <header class="ck-header-card">
        <div class="ck-header-left">
          <div class="ck-title-row">
            <h2>현황판 · Antigravity &amp; Flow</h2>
            <span class="ck-live-pill"><span class="ck-live-dot" aria-hidden="true"></span>로컬 실시간</span>
          </div>
          <div id="ck-submeta" class="ck-submeta">현황판 데이터 동기화 중…</div>
        </div>
        <div class="ck-header-actions">
          <button type="button" id="btn-cockpit-refresh" class="ck-btn">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M21 12a9 9 0 1 1-2.64-6.36"/><polyline points="21 3 21 9 15 9"/>
            </svg>
            <span>새로고침</span>
          </button>
        </div>
      </header>

      <section id="ck-panel-accounts" class="ck-panel" role="tabpanel">
        <div id="ck-accounts-kpis" class="cockpit-kpis"></div>
        <div id="ck-projects-row" class="ck-projects-row" hidden>
          <div id="ck-novel-card" class="ck-novel-section" hidden></div>
          <div id="ck-music-card" class="ck-music-section" hidden></div>
        </div>

        <div class="ck-filter-row">
          <div class="ck-chip-group" role="group" aria-label="계정 빠른 필터">
            <button type="button" class="ck-chip is-active" data-ck-filter="all">전체</button>
            <button type="button" class="ck-chip" data-ck-filter="neon_carbon">Neon·Carbon</button>
            <button type="button" class="ck-chip" data-ck-filter="ready_5h">5h 가용</button>
            <button type="button" class="ck-chip" data-ck-filter="has_flow">Flow 보유</button>
            <button type="button" class="ck-chip" data-ck-filter="flow_music">🎵 Flow Music</button>
            <button type="button" class="ck-chip" data-ck-filter="paid">PRO/ULTRA</button>
          </div>
          <span id="cockpit-count-info" class="ck-count-info">0 / 0개 표시</span>
        </div>

        <div class="cockpit-toolbar">
          <div class="ck-search-wrap">
            <svg class="ck-search-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>
            </svg>
            <input type="search" id="cockpit-search-input" class="cockpit-search" enterkeyhint="search" placeholder="이메일 / 이름 검색…">
          </div>
          <select id="cockpit-sort-select" class="cockpit-sort" aria-label="정렬 기준">
            <option value="current_first">메인(Neon·Carbon) 우선</option>
            <option value="flow_total_desc">Flow 잔여 많은 순</option>
            <option value="flow_music_desc">Flow Music 많은 순</option>
            <option value="flow_reset_asc">Flow 리셋 빠른 순</option>
            <option value="claude_5h_desc">Claude 5h 많은 순</option>
            <option value="gemini_5h_desc">Gemini 5h 많은 순</option>
            <option value="claude_5h_reset_asc">Claude 리셋 빠른 순</option>
            <option value="gemini_5h_reset_asc">Gemini 리셋 빠른 순</option>
          </select>
        </div>

        <div id="cockpit-grid" class="cockpit-grid"></div>
      </section>
    </div>
  `;

  $("#btn-cockpit-refresh")?.addEventListener("click", () => {
    loadCockpitState({ refresh: true });
  });

  for (const chip of $$("#cockpit-shell [data-ck-filter]")) {
    chip.addEventListener("click", () => {
      state.cockpitFilter = chip.dataset.ckFilter || "all";
      for (const c of $$("#cockpit-shell [data-ck-filter]")) {
        c.classList.toggle("is-active", c === chip);
      }
      renderCockpitGridOnly();
    });
  }

  $("#cockpit-search-input")?.addEventListener("input", (e) => {
    state.cockpitQuery = e.target.value;
    renderCockpitGridOnly();
  });
  $("#cockpit-sort-select")?.addEventListener("change", (e) => {
    state.cockpitSort = e.target.value;
    renderCockpitGridOnly();
  });
}

function renderCockpitView() {
  const host = $("#cockpit-view");
  if (!host) return;
  mountCockpitShell(host);

  const cockpitData = state.cockpit || { meta: {}, accounts: [] };
  const meta = cockpitData.meta || {};
  const accounts = cockpitData.accounts || [];

  const submetaEl = $("#ck-submeta");
  if (submetaEl) {
    submetaEl.textContent = state.cockpit
      ? `Cockpit v${meta.cockpit_version || "-"} · 쿼터 갱신 ${formatCockpitTime(meta.latest_updated_at)}`
      : "현황판 로컬 상태 불러오는 중…";
  }

  const refreshBtn = $("#btn-cockpit-refresh");
  if (refreshBtn) {
    refreshBtn.disabled = Boolean(state.cockpitLoading);
  }

  const kpisHost = $("#ck-accounts-kpis");
  if (kpisHost) {
    if (!state.cockpit) {
      kpisHost.innerHTML = `<div class="ck-empty-box" style="grid-column:1/-1;">현황판 쿼터 정보를 불러오는 중…</div>`;
    } else {
      const currentAcc = accounts.find((a) => a.is_current);
      const flowTotal = typeof meta.flow_total === "number" ? `${meta.flow_total.toLocaleString("ko-KR")} C` : "-";
      const hasSplit = Boolean(meta.flow_daily || meta.flow_base);
      const flowSub = hasSplit
        ? `Daily ${(meta.flow_daily || 0).toLocaleString("ko-KR")} / Base ${(meta.flow_base || 0).toLocaleString("ko-KR")}`
        : (meta.flow_scanned_at ? `스캔 ${formatCockpitTime(meta.flow_scanned_at)}` : "로컬 스냅샷");
      const musicLinked = Number(meta.flow_music_linked_count || 0);
      const musicTotalStr = musicLinked > 0 ? `${Number(meta.flow_music_total || 0).toLocaleString("ko-KR")} C` : "-";
      const extraMusic = Array.isArray(meta.flow_music_extra_accounts) ? meta.flow_music_extra_accounts : [];
      const extraTip = extraMusic.length
        ? `기타 연동: ${extraMusic.map((x) => `${x.email.split("@")[0]} ${Number(x.total || 0).toLocaleString("ko-KR")}C`).join(", ")}`
        : "";
      const claudeReady = accounts.filter((a) => getCockpitUsablePct(a, "claude:5h") >= 50).length;
      const geminiReady = accounts.filter((a) => getCockpitUsablePct(a, "gemini:5h") >= 50).length;

      kpisHost.innerHTML = `
        <div class="ck-kpi-card">
          <div class="ck-kpi-top">
            <span class="ck-kpi-label">전체 계정</span>
            <span class="ck-kpi-dot" aria-hidden="true"></span>
          </div>
          <div class="ck-kpi-value">${meta.active_accounts ?? accounts.length} / ${meta.total_accounts ?? accounts.length}</div>
          <div class="ck-kpi-sub">활성: ${escapeHtml(currentAcc ? currentAcc.email : "-")}</div>
        </div>
        <div class="ck-kpi-card is-flow">
          <div class="ck-kpi-top">
            <span class="ck-kpi-label">Google Flow · Music</span>
            <span class="ck-kpi-dot is-flow" aria-hidden="true"></span>
          </div>
          <div class="ck-kpi-value">${flowTotal}</div>
          <div class="ck-kpi-music"${extraTip ? ` title="${escapeHtml(extraTip)}"` : ""}>🎵 Music ${escapeHtml(musicTotalStr)}${musicLinked > 0 ? ` (${musicLinked}계정)` : ""}</div>
          <div class="ck-kpi-sub">${escapeHtml(flowSub)}</div>
        </div>
        <div class="ck-kpi-card">
          <div class="ck-kpi-top">
            <span class="ck-kpi-label">Claude 5h 가용</span>
            <span class="ck-kpi-dot is-warn" aria-hidden="true"></span>
          </div>
          <div class="ck-kpi-value">${claudeReady} / ${accounts.length}</div>
          <div class="ck-kpi-sub">잔여 50% 이상 계정</div>
        </div>
        <div class="ck-kpi-card">
          <div class="ck-kpi-top">
            <span class="ck-kpi-label">Gemini 5h 가용</span>
            <span class="ck-kpi-dot is-ok" aria-hidden="true"></span>
          </div>
          <div class="ck-kpi-value">${geminiReady} / ${accounts.length}</div>
          <div class="ck-kpi-sub">잔여 50% 이상 계정</div>
        </div>
      `;
    }
  }

  const searchInput = $("#cockpit-search-input");
  if (searchInput && document.activeElement !== searchInput && searchInput.value !== state.cockpitQuery) {
    searchInput.value = state.cockpitQuery;
  }
  const sortSelect = $("#cockpit-sort-select");
  if (sortSelect && sortSelect.value !== state.cockpitSort) {
    sortSelect.value = state.cockpitSort;
  }
  for (const c of $$("#cockpit-shell [data-ck-filter]")) {
    c.classList.toggle("is-active", (c.dataset.ckFilter || "all") === state.cockpitFilter);
  }

  renderNovelStatusCard();
  renderFlowMusicCard();
  updateProjectsRowVisibility();
  renderCockpitGridOnly();
}

function updateProjectsRowVisibility() {
  const row = $("#ck-projects-row");
  if (!row) return;
  const novelHost = $("#ck-novel-card");
  const musicHost = $("#ck-music-card");
  const visibleCount = [novelHost, musicHost].filter((el) => el && !el.hidden).length;
  row.hidden = visibleCount === 0;
  row.classList.toggle("is-single", visibleCount === 1);
}

function renderNovelStatusCard() {
  const host = $("#ck-novel-card");
  if (!host) return;
  const novel = state.novelStatus;
  if (!novel || !novel.available) {
    host.hidden = true;
    host.innerHTML = "";
    return;
  }

  host.hidden = false;
  const latest = novel.latest_chapter;
  const snap = novel.snapshot || {};
  const recent = Array.isArray(novel.recent_chapters) ? novel.recent_chapters : [];
  const recentUpdates = Array.isArray(novel.recent_updates) ? novel.recent_updates : [];
  const totalCharsStr = Number(novel.total_chars || 0).toLocaleString("ko-KR");
  const latestTitle = latest ? `${latest.number}화 · ${latest.title}` : "-";
  const latestChars = latest ? `${Number(latest.char_count || 0).toLocaleString("ko-KR")}자` : "-";
  const updatedStr = novel.updated_at ? formatCockpitTime(novel.updated_at) : "-";

  const snapEntries = ["위치", "동행", "소지금"]
    .filter((k) => snap[k])
    .map((k) => `<div class="ck-novel-snap-item"><span class="ck-novel-snap-key">${escapeHtml(k)}</span><span class="ck-novel-snap-val">${escapeHtml(snap[k])}</span></div>`)
    .join("");

  const recentChips = recent
    .map((ch) => `<span class="ck-novel-ch-chip" title="${escapeHtml(`${ch.number}화 ${ch.title} (${Number(ch.char_count || 0).toLocaleString("ko-KR")}자)`)}">${escapeHtml(`${ch.number}화`)} <small>${Number(ch.char_count || 0).toLocaleString("ko-KR")}자</small></span>`)
    .join("");

  const updateRows = recentUpdates
    .slice(0, 4)
    .map((u) => `
      <div class="ck-novel-update-item" title="${escapeHtml(u.summary || u.title || "")}">
        <span class="ck-novel-update-date">${escapeHtml(u.date || "")}</span>
        <span class="ck-novel-update-title">${escapeHtml(u.title || "")}</span>
      </div>
    `)
    .join("");

  host.innerHTML = `
    <article class="ck-novel-card">
      <div class="ck-novel-head">
        <div class="ck-novel-title-wrap">
          <span class="ck-novel-badge">집필 프로젝트 · ${escapeHtml(novel.version || "v4")}</span>
          <h3 class="ck-novel-title">📖 《${escapeHtml(novel.title || "소설")}》</h3>
        </div>
        <div class="ck-novel-stats">
          <span class="ck-novel-stat"><strong>${Number(novel.chapter_count || 0)}</strong>화 완료</span>
          <span class="ck-novel-stat">누적 <strong>${totalCharsStr}</strong>자</span>
          <span class="ck-novel-stat muted">갱신 ${escapeHtml(updatedStr)}</span>
        </div>
      </div>
      <div class="ck-novel-latest">
        <span class="ck-novel-latest-label">최신 회차</span>
        <strong class="ck-novel-latest-title">${escapeHtml(latestTitle)}</strong>
        <span class="ck-novel-latest-chars">(${escapeHtml(latestChars)})</span>
      </div>
      ${snapEntries ? `<div class="ck-novel-snap-list">${snapEntries}</div>` : ""}
      ${recentChips ? `<div class="ck-novel-recent"><span class="ck-novel-recent-label">최근 작업</span>${recentChips}</div>` : ""}
      ${updateRows ? `<div class="ck-novel-updates"><span class="ck-novel-recent-label">최근 설정·수정</span><div class="ck-novel-update-list">${updateRows}</div></div>` : ""}
    </article>
  `;
}

function renderFlowMusicCard() {
  const host = $("#ck-music-card");
  if (!host) return;
  const music = state.flowMusicStatus;
  if (!music || !music.available) {
    host.hidden = true;
    host.innerHTML = "";
    return;
  }

  host.hidden = false;
  const totalTracks = Number(music.total_tracks || 0);
  const todayCount = Number(music.today_count || 0);
  const updatedStr = music.updated_at ? formatCockpitTime(music.updated_at) : "-";
  const byPreset = Array.isArray(music.by_preset) ? music.by_preset : [];
  const byDate = Array.isArray(music.by_date) ? music.by_date : [];

  const presetChips = byPreset
    .map((p) => `<span class="ck-music-preset-chip" title="${escapeHtml(p.preset)}">${escapeHtml(p.label)} <strong>${Number(p.count || 0)}</strong></span>`)
    .join("");

  const dateRows = byDate
    .slice(0, 7)
    .map((d) => {
      const breakdown = (d.presets || [])
        .map((p) => `${p.label} ${Number(p.count || 0)}`)
        .join(" · ");
      return `
        <div class="ck-music-date-item">
          <span class="ck-music-date-label">${escapeHtml(d.date)}</span>
          <strong class="ck-music-date-count">${Number(d.count || 0)}곡</strong>
          <span class="ck-music-date-presets">${escapeHtml(breakdown)}</span>
        </div>
      `;
    })
    .join("");

  host.innerHTML = `
    <article class="ck-music-card">
      <div class="ck-music-head">
        <div class="ck-music-title-wrap">
          <span class="ck-music-badge">플로우 뮤직 · flow-music</span>
          <h3 class="ck-music-title">🎵 생성 음악 현황</h3>
        </div>
        <div class="ck-music-stats">
          <span class="ck-music-stat">누적 <strong>${totalTracks}</strong>곡</span>
          <span class="ck-music-stat">오늘 <strong>${todayCount}</strong>곡</span>
          <span class="ck-music-stat muted">갱신 ${escapeHtml(updatedStr)}</span>
        </div>
      </div>
      ${presetChips ? `<div class="ck-music-presets"><span class="ck-music-section-label">프리셋별</span><div class="ck-music-preset-list">${presetChips}</div></div>` : ""}
      ${dateRows ? `<div class="ck-music-dates"><span class="ck-music-section-label">일별 생성</span><div class="ck-music-date-list">${dateRows}</div></div>` : `<div class="ck-music-empty">생성된 음악이 아직 없습니다.</div>`}
    </article>
  `;
}

function switchMainView(view) {
  const next = view === "cockpit" ? "cockpit" : view === "memory" ? "memory" : "hub";
  state.activeView = next;
  const mainLayout = $(".main-layout");
  const cockpitView = $("#cockpit-view");
  const memoryView = $("#memory-view");
  const navHub = $("#btn-nav-hub");
  const navCockpit = $("#btn-nav-cockpit");
  const navMemory = $("#btn-nav-memory");

  if (mainLayout) mainLayout.hidden = next !== "hub";
  if (cockpitView) cockpitView.hidden = next !== "cockpit";
  if (memoryView) memoryView.hidden = next !== "memory";

  const navButtons = [
    [navHub, "hub"],
    [navCockpit, "cockpit"],
    [navMemory, "memory"],
  ];
  for (const [btn, key] of navButtons) {
    if (!btn) continue;
    btn.classList.toggle("is-active", next === key);
    if (next === key) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  }

  if (next === "cockpit") {
    closeMobileSidebar();
    syncWorkspaceLayout();
    renderCockpitView();
    loadCockpitState();
  } else if (next === "memory") {
    closeMobileSidebar();
    syncWorkspaceLayout();
    const frame = $("#memory-iframe");
    if (frame && !frame.getAttribute("src")) {
      frame.setAttribute("src", "/memory/");
    }
  } else {
    syncWorkspaceLayout();
    renderSidebar();
  }
  renderWorkspaceTabsBar();
}

$("#btn-nav-hub")?.addEventListener("click", () => switchMainView("hub"));
$("#btn-nav-cockpit")?.addEventListener("click", () => switchMainView("cockpit"));
$("#btn-nav-memory")?.addEventListener("click", () => switchMainView("memory"));
$("#btn-mobile-sidebar")?.addEventListener("click", () => {
  if (state.activeView !== "hub") switchMainView("hub");
});

function initAppResumeSync() {
  const handleAppResume = () => {
    if (document.visibilityState === "hidden") return;
    if (!activeWs || activeWs.readyState !== WebSocket.OPEN) {
      connectWS({ force: true });
    } else {
      sendWsPing();
    }
    syncAppState({ force: false, preserveChannel: true });
  };

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      handleAppResume();
    }
  });
  window.addEventListener("pageshow", (e) => {
    if (e.persisted || document.visibilityState === "visible") {
      handleAppResume();
    }
  });
  window.addEventListener("online", handleAppResume);
  window.addEventListener("focus", handleAppResume);
}

// =========================================================================
// PC Live Overview Card Wall & Multi-Split View Engine (Mobile Unaffected)
// =========================================================================
const _overviewWarmInFlight = new Set();

function getHerdrPreviewText(pane) {
  const chKey = `herdr:${pane.pane_id}`;
  const streamingMsg = [...state.messages].reverse().find(
    (m) => m.channel_id === chKey && m.status === "streaming"
  );
  if (streamingMsg) {
    const live = state.liveStreams[streamingMsg.id];
    const tail = (live?.live_tail || live?.tool_label || streamingMsg.content || "").trim();
    if (tail) return { text: tail, muted: false };
  }
  const hist = state.herdrHistory[pane.pane_id];
  if (hist?.live_tail && pane.agent_status === "working") {
    return { text: hist.live_tail.trim(), muted: false };
  }
  const dbMsgs = state.messages.filter((m) => m.channel_id === chKey);
  const combined = hist?.messages?.length ? mergeHerdrWithHistory(dbMsgs, hist.messages) : dbMsgs;
  const lastMsg = [...combined].reverse().find((m) => (m.content || "").trim());
  if (lastMsg) {
    return { text: lastMsg.content.replace(/\s+/g, " ").trim(), muted: false };
  }
  if (hist?.kind === "screen" && hist.screen_text?.trim()) {
    const tailLines = hist.screen_text.trim().splitlines?.() || hist.screen_text.trim().split("\n");
    return { text: tailLines.slice(-3).join(" · "), muted: true };
  }
  if (pane.task_title) {
    return { text: pane.task_title, muted: false };
  }
  return { text: pane.cwd || "최근 대화 없음", muted: true };
}

async function warmOverviewHistories() {
  if (!isOverviewWallActive()) return;
  const missing = state.herdrPanes
    .map((p) => p.pane_id)
    .filter((id) => !state.herdrHistory[id] && !_overviewWarmInFlight.has(id));
  if (!missing.length) return;
  const batch = missing.slice(0, 4);
  for (const id of batch) _overviewWarmInFlight.add(id);
  await Promise.allSettled(
    batch.map(async (id) => {
      try {
        await loadHerdrHistory(id, { limit: 6 });
      } finally {
        _overviewWarmInFlight.delete(id);
      }
    })
  );
  if (isOverviewWallActive() && missing.length > batch.length) {
    setTimeout(warmOverviewHistories, 80);
  }
}

function renderOverviewWall() {
  const host = $("#overview-wall");
  if (!host || !isOverviewWallActive()) return;

  const panes = sortHerdrPanes(state.herdrPanes);
  const isAttention = (p) => Boolean(state.herdrQuestions[p.pane_id])
    || ["needs_input", "waiting", "approval", "blocked", "error"].includes(String(p.agent_status || "").toLowerCase());
  const isWorking = (p) => String(p.agent_status || "").toLowerCase() === "working";

  const workingCount = panes.filter(isWorking).length;
  const attentionCount = panes.filter(isAttention).length;
  const idleCount = Math.max(0, panes.length - workingCount - attentionCount);

  const filtered = panes.filter((p) => {
    if (state.overviewFilter === "active") return isWorking(p);
    if (state.overviewFilter === "attention") return isAttention(p);
    if (state.overviewFilter === "idle") return !isWorking(p) && !isAttention(p);
    return true;
  });

  const cardsHtml = filtered.map((p) => {
    const chKey = `herdr:${p.pane_id}`;
    const st = herdrStatusMeta(p);
    const isOmo = p.agent === "pi";
    const isShell = p.agent === "shell";
    const glyph = isOmo ? "Om" : isShell ? "$_" : ">_";
    const { name, model, task } = splitHerdrLabel(p);
    const pq = state.herdrQuestions[p.pane_id];
    const stepData = state.herdrSteps[p.pane_id];
    const preview = getHerdrPreviewText(p);
    const cardToneCls = isAttention(p) ? "is-attention" : isWorking(p) ? "is-working" : p.agent_status === "done" ? "is-done" : "";

    const convMeta = getTranscriptUsageMeta(p);
    const alertHtml = pq
      ? `<div class="ov-alert-pill">${pq.kind === "approval" ? "⚠️ 실행 승인 대기 중" : "⚡ 선택 질문 대기 중"}</div>`
      : convMeta && convMeta.level !== "ok"
      ? `<div class="ov-alert-pill ${convMeta.cls}" title="${escapeHtml(convMeta.tooltip)}">${convMeta.level === "critical" ? "🔥" : "💬"} ${escapeHtml(convMeta.pillText)}</div>`
      : "";
    const stepHtml = !pq && isWorking(p) && stepData?.steps?.length
      ? `<div class="ov-step-row">● ${Number(stepData.done ?? 0)}/${Number(stepData.total ?? stepData.steps.length)} · ${escapeHtml(stepData.current || "진행 중")}</div>`
      : "";
    const modelLine = model || (isShell ? (p.cwd || "일반 셸 터미널") : p.pane_id);

    return `
      <article class="ov-card ${cardToneCls}" data-pane-id="${escapeHtml(p.pane_id)}">
        <div class="ov-card-top">
          <div class="ov-card-id">
            <span class="avatar-chip" style="${avatarStyle(st.color)}">${glyph}</span>
            <div class="ov-card-titles">
              <div class="ov-card-name-row">
                <span class="ov-card-name">${escapeHtml(name)}</span>
                ${p.tab_label ? `<span class="ov-tab-pill">${escapeHtml(p.tab_label)}</span>` : ""}
              </div>
              <div class="ov-model-line" title="${escapeHtml(modelLine)}${task ? ` · ${escapeHtml(task)}` : ""}">${escapeHtml(modelLine)}${task ? ` · ${escapeHtml(task)}` : ""}</div>
            </div>
          </div>
          <span class="agent-tag ${st.cls}">${escapeHtml(st.label)}</span>
        </div>
        ${alertHtml}
        ${stepHtml}
        <div class="ov-preview ${preview.muted ? "is-muted" : ""}">${escapeHtml(preview.text)}</div>
        <div class="ov-actions">
          <button type="button" class="btn btn-quiet btn-sm ov-open-btn" data-ch="${escapeHtml(chKey)}">열기</button>
          <button type="button" class="btn btn-quiet btn-sm ov-add-split-btn" data-ch="${escapeHtml(chKey)}">+ 분할</button>
          <button type="button" class="btn btn-quiet btn-sm ov-term-btn" data-pane="${escapeHtml(p.pane_id)}">터미널</button>
        </div>
      </article>
    `;
  }).join("");

  const enabledWeb = state.agents.filter((a) => a.enabled);
  const webStripHtml = enabledWeb.length
    ? `
      <div class="ov-web-strip">
        <span class="sidebar-label" style="margin-right:4px;">에이전트:</span>
        ${enabledWeb.map((ag) => {
          const chKey = `agent:${ag.id}`;
          return `<button type="button" class="ov-web-chip" data-ch="${escapeHtml(chKey)}"><span class="avatar-chip is-sm" style="${avatarStyle(ag.color || "#d97757")}">${escapeHtml(monogramForAgent(ag))}</span><span>${escapeHtml(shortAgentLabel(ag))}</span></button>`;
        }).join("")}
      </div>
    `
    : "";

  const prevScroll = host.scrollTop;
  host.innerHTML = `
    <div class="ov-toolbar">
      <div class="ov-filter-group" role="group" aria-label="상태 필터">
        <button type="button" class="ov-chip ${state.overviewFilter === "all" ? "is-active" : ""}" data-ov-filter="all">전체 ${panes.length}</button>
        <button type="button" class="ov-chip ${state.overviewFilter === "active" ? "is-active" : ""}" data-ov-filter="active">작업중 ${workingCount}</button>
        <button type="button" class="ov-chip ${state.overviewFilter === "attention" ? "is-active" : ""}" data-ov-filter="attention">확인필요 ${attentionCount}</button>
        <button type="button" class="ov-chip ${state.overviewFilter === "idle" ? "is-active" : ""}" data-ov-filter="idle">완료·대기 ${idleCount}</button>
      </div>
      <div class="ov-right-actions">
        <button type="button" class="btn btn-quiet btn-sm" data-ov-layout="2">2열</button>
        <button type="button" class="btn btn-quiet btn-sm" data-ov-layout="3">3열</button>
        <button type="button" class="btn btn-quiet btn-sm" data-ov-layout="4">4열</button>
        <button type="button" class="btn btn-quiet btn-sm" id="ov-timeline-btn">타임라인</button>
      </div>
    </div>
    <div class="ov-grid">${cardsHtml || `<div class="ck-empty-box" style="grid-column:1/-1;">조건에 맞는 터미널이 없습니다.</div>`}</div>
    ${webStripHtml}
  `;
  host.scrollTop = prevScroll;

  for (const btn of host.querySelectorAll("[data-ov-filter]")) {
    btn.addEventListener("click", () => {
      state.overviewFilter = btn.dataset.ovFilter || "all";
      renderOverviewWall();
    });
  }
  for (const btn of host.querySelectorAll("[data-ov-layout]")) {
    btn.addEventListener("click", () => {
      state.pcLayout = btn.dataset.ovLayout;
      savePcLayoutPrefs();
      syncWorkspaceLayout({ forceScroll: true });
      renderSidebar();
    });
  }
  host.querySelector("#ov-timeline-btn")?.addEventListener("click", () => {
    state.overviewMode = "timeline";
    syncWorkspaceLayout({ forceScroll: true });
  });
  for (const btn of host.querySelectorAll(".ov-open-btn, .ov-web-chip")) {
    btn.addEventListener("click", () => {
      state.activeChannel = btn.dataset.ch;
      saveActiveChannel(state.activeChannel);
      syncWorkspaceLayout({ forceScroll: true });
      renderSidebar();
      const parsed = parseChannel(state.activeChannel);
      if (parsed.kind === "herdr") loadHerdrHistory(parsed.id);
    });
  }
  for (const btn of host.querySelectorAll(".ov-add-split-btn")) {
    btn.addEventListener("click", () => addChannelToSplit(btn.dataset.ch));
  }
  for (const btn of host.querySelectorAll(".ov-term-btn")) {
    btn.addEventListener("click", () => openTerminalDialogForPane(btn.dataset.pane));
  }
}

function buildChannelSelectOptionsHtml(selectedKey) {
  const sortedPanes = sortHerdrPanes(state.herdrPanes);
  const groups = new Map();
  for (const p of sortedPanes) {
    const lbl = p.tab_label || "Herdr";
    if (!groups.has(lbl)) groups.set(lbl, []);
    groups.get(lbl).push(p);
  }
  let html = "";
  for (const [tabLabel, list] of groups.entries()) {
    html += `<optgroup label="${escapeHtml(tabLabel)}">`;
    for (const p of list) {
      const ch = `herdr:${p.pane_id}`;
      const { name, model } = splitHerdrLabel(p);
      const label = model ? `${name} · ${model}` : name;
      html += `<option value="${escapeHtml(ch)}" ${selectedKey === ch ? "selected" : ""}>${escapeHtml(label)}</option>`;
    }
    html += `</optgroup>`;
  }
  const activeAgents = state.agents.filter((a) => a.enabled);
  if (activeAgents.length) {
    html += `<optgroup label="에이전트">`;
    for (const ag of activeAgents) {
      const ch = `agent:${ag.id}`;
      html += `<option value="${escapeHtml(ch)}" ${selectedKey === ch ? "selected" : ""}>${escapeHtml(ag.name)}</option>`;
    }
    html += `</optgroup>`;
  }
  const rooms = Array.isArray(state.rooms) ? state.rooms : [];
  if (rooms.length) {
    html += `<optgroup label="단톡방">`;
    for (const r of rooms) {
      const ch = `room:${r.id}`;
      html += `<option value="${escapeHtml(ch)}" ${selectedKey === ch ? "selected" : ""}>💬 ${escapeHtml(r.name)}</option>`;
    }
    html += `</optgroup>`;
  }
  return html;
}

function getSplitPaneEl(slotIdx) {
  return document.querySelector(`#multi-stage .split-pane[data-slot-idx="${slotIdx}"]`);
}

function updateSplitFocusClasses() {
  for (const el of $$("#multi-stage .split-pane")) {
    const idx = Number(el.dataset.slotIdx);
    el.classList.toggle("is-focused", idx === state.focusedSlot);
  }
}

function focusSplitSlot(slotIdx) {
  const count = slotCountForLayout();
  if (slotIdx < 0 || slotIdx >= count) return;
  if (state.focusedSlot === slotIdx) return;
  state.focusedSlot = slotIdx;
  const ch = state.splitSlots[slotIdx];
  if (ch) {
    state.activeChannel = ch;
    saveActiveChannel(ch);
  }
  savePcLayoutPrefs();
  updateSplitFocusClasses();
  renderSidebar();
}

function getSplitAttachments(slotIdx) {
  if (!Array.isArray(state.splitAttachments[slotIdx])) {
    state.splitAttachments[slotIdx] = [];
  }
  return state.splitAttachments[slotIdx];
}

function getSplitUploading(slotIdx) {
  if (!Array.isArray(state.splitUploading[slotIdx])) {
    state.splitUploading[slotIdx] = [];
  }
  return state.splitUploading[slotIdx];
}

function updateSplitUploadPct(slotIdx, item) {
  const paneEl = getSplitPaneEl(slotIdx);
  if (!paneEl || !item?.id) return;
  const pctEl = paneEl.querySelector(`.att-pill[data-split-upload-id="${CSS.escape(item.id)}"] .att-pill-pct`);
  if (pctEl) pctEl.textContent = `${item.percent}%`;
}

function renderSplitAttachments(slotIdx) {
  const paneEl = getSplitPaneEl(slotIdx);
  if (!paneEl) return;
  const strip = paneEl.querySelector(".split-attachment-strip");
  const sendBtn = paneEl.querySelector(".split-send-btn");
  const ready = getSplitAttachments(slotIdx);
  const activeUploads = getSplitUploading(slotIdx).filter((u) => !u.aborted);

  if (sendBtn && sendBtn.isConnected) {
    sendBtn.disabled = activeUploads.length > 0 || Boolean(state.splitSending[slotIdx]);
    sendBtn.title = activeUploads.length > 0 ? "업로드 완료 후 전송 가능" : "전송";
  }
  if (!strip) return;

  if (!ready.length && !activeUploads.length) {
    strip.hidden = true;
    strip.innerHTML = "";
    return;
  }
  strip.hidden = false;
  const prevItemsScroll = strip.querySelector(".attachment-items")?.scrollTop || 0;

  const readyPillsHtml = ready
    .map((a, idx) => buildAttachmentPillHtml(a, { isUploading: false, idx, attrPrefix: "split-" }))
    .join("");

  const uploadingPillsHtml = activeUploads
    .map((u) => buildAttachmentPillHtml(u, { isUploading: true, attrPrefix: "split-" }))
    .join("");

  const itemsHtml = readyPillsHtml + uploadingPillsHtml;
  strip.innerHTML = itemsHtml ? `<div class="attachment-items scroller">${itemsHtml}</div>` : "";
  const itemsEl = strip.querySelector(".attachment-items");
  if (itemsEl && prevItemsScroll) {
    itemsEl.scrollTop = prevItemsScroll;
  }
  bindAttachmentStripInteractions(strip, {
    attrPrefix: "split-",
    readyItems: ready,
    uploadingItems: activeUploads,
    onRemoveReady: (idx) => {
      const [removed] = getSplitAttachments(slotIdx).splice(idx, 1);
      revokeAttachmentPreview(removed);
      renderSplitAttachments(slotIdx);
    },
    onCancelUpload: (targetId) => {
      const item = getSplitUploading(slotIdx).find((u) => u.id === targetId);
      if (!item || item.aborted) return;
      item.aborted = true;
      if (item.status === "uploading" && item.xhr) {
        item.xhr.abort();
      }
      renderSplitAttachments(slotIdx);
    },
  });
}

async function uploadSplitFiles(slotIdx, fileList) {
  const files = [...(fileList || [])].filter((f) => f && f.size > 0);
  if (!files.length) return;

  const uploading = getSplitUploading(slotIdx);
  const jobs = files.map((file) => {
    const isImage = (file.type || "").startsWith("image/");
    const order = ++uploadSeq;
    const entry = {
      id: `up_${order}_${Math.random().toString(36).slice(2, 7)}`,
      name: file.name || `clipboard_${Date.now()}.png`,
      size: file.size,
      isImage,
      previewUrl: isImage ? URL.createObjectURL(file) : "",
      percent: 0,
      status: "queued",
      aborted: false,
      xhr: null,
      order,
    };
    uploading.push(entry);
    return { entry, file };
  });
  renderSplitAttachments(slotIdx);

  const errors = [];
  let nextIdx = 0;
  const workerCount = Math.min(UPLOAD_CONCURRENCY, jobs.length);

  async function runWorker() {
    while (nextIdx < jobs.length) {
      const { entry, file } = jobs[nextIdx++];
      try {
        if (entry.aborted) continue;
        entry.status = "uploading";
        const fileInfo = await uploadSingleFileWithProgress(entry, file, (it) => updateSplitUploadPct(slotIdx, it));
        if (entry.aborted || !fileInfo?.path) continue;
        const ready = getSplitAttachments(slotIdx);
        if (!ready.some((a) => a.path === fileInfo.path)) {
          ready.push({
            ...fileInfo,
            previewUrl: entry.previewUrl || "",
            _uploadOrder: entry.order,
          });
          ready.sort((a, b) => (a._uploadOrder ?? 0) - (b._uploadOrder ?? 0));
          entry.previewUrl = "";
        }
      } catch (err) {
        errors.push(`${entry.name}: ${err.message}`);
      } finally {
        revokeAttachmentPreview(entry);
        const rmIdx = uploading.indexOf(entry);
        if (rmIdx >= 0) {
          uploading.splice(rmIdx, 1);
        }
        renderSplitAttachments(slotIdx);
      }
    }
  }

  await Promise.all(Array.from({ length: workerCount }, () => runWorker()));

  const uploadsRoot = state.fileRoots.find((r) => r.key === "uploads");
  if (uploadsRoot && state.currentFileDir && state.currentFileDir.startsWith(uploadsRoot.path)) {
    await loadDirectory(state.currentFileDir);
  }
  renderSplitAttachments(slotIdx);
  if (errors.length) {
    throw new Error(errors.join("\n"));
  }
}

let _openSketchModalImpl = null;
function openSketchModalForSlot(slotIdx = null) {
  _openSketchModalImpl?.(slotIdx);
}

function makeSplitVoiceTarget(slotIdx) {
  return {
    key: `split:${slotIdx}`,
    slotIdx,
    getBtn() {
      return getSplitPaneEl(this.slotIdx)?.querySelector(".split-voice-btn");
    },
    getTextarea() {
      return getSplitPaneEl(this.slotIdx)?.querySelector(".split-prompt-input");
    },
    showToast(text, kind, durationMs) {
      showSplitComposerToast(this.slotIdx, text, kind, durationMs);
    },
  };
}

function mountMultiStage() {
  const host = $("#multi-stage");
  if (!host) return;
  const count = slotCountForLayout();
  host.dataset.layout = state.pcLayout;
  const existing = [...host.querySelectorAll(".split-pane")];
  if (existing.length === count) return;

  host.innerHTML = Array.from({ length: count }, (_, idx) => `
    <section class="split-pane ${idx === state.focusedSlot ? "is-focused" : ""}" data-slot-idx="${idx}" aria-label="${idx + 1}번 분할 창">
      <header class="split-pane-head">
        <div class="split-pane-id">
          <span class="split-slot-num">${idx + 1}</span>
          <span class="avatar-chip is-sm split-avatar" aria-hidden="true">✦</span>
          <div class="split-pane-select-wrap">
            <select class="split-channel-select" aria-label="${idx + 1}번 창 채널 선택"></select>
            <span class="split-pane-model"></span>
          </div>
        </div>
        <div class="split-pane-actions">
          <span class="agent-tag split-status-tag"></span>
          <button type="button" class="split-mini-btn split-switch-btn" title="계정 전환 (대화 유지)" hidden>계정</button>
          <button type="button" class="split-mini-btn split-room-new-btn" title="단톡방 대화 초기화 (/new)" hidden>새 대화</button>
          <button type="button" class="split-mini-btn split-room-edit-btn" title="단톡방 설정 · 삭제" hidden>방 설정</button>
          <button type="button" class="split-mini-btn is-danger split-stop-btn" title="작업 중단 (Esc 1회 전송)" hidden>중단</button>
          <button type="button" class="split-mini-btn split-term-btn" hidden>터미널</button>
          <button type="button" class="split-mini-btn split-zoom-btn" title="1화면으로 크게 보기">확대</button>
        </div>
      </header>
      <section class="steps-bar split-steps-bar" hidden></section>
      <div class="split-chat-feed scroller"><div class="split-chat-inner"></div></div>
      <section class="question-card split-question-card" hidden></section>
      <footer class="split-composer-wrap">
        <div class="composer-toast split-composer-toast" role="status" aria-live="polite" hidden></div>
        <form class="split-composer split-composer-card">
          <div class="split-attachment-strip attachment-strip" hidden></div>
          <div class="split-composer-main">
            <textarea class="split-prompt-input" rows="1" enterkeyhint="enter" placeholder="지시 입력…" aria-label="${idx + 1}번 창 지시 입력"></textarea>
            <button type="button" class="icon-btn sketch-trigger-btn split-sketch-btn" aria-label="스케치 및 사진 위 덧그리기" title="스케치 / 사진 위 덧그리기">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="M12 20h9"/>
                <path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/>
              </svg>
            </button>
          </div>
          <div class="split-composer-footer">
            <div class="split-model-foot" hidden>
              <span class="composer-model-name split-model-name"></span>
              <span class="composer-model-sep split-model-sep" aria-hidden="true">·</span>
              <button type="button" class="effort-inline-trigger split-effort-trigger" popovertarget="split-effort-popover-${idx}" aria-label="추론 강도(Effort) 변경" aria-expanded="false" title="추론 강도(Effort) 변경">
                <span class="effort-trigger-label split-effort-label">high</span>
                <svg class="effort-trigger-caret" width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M18 15l-6-6-6 6"/>
                </svg>
              </button>
              <div id="split-effort-popover-${idx}" popover="auto" class="popover-menu effort-popover split-effort-popover" role="menu" aria-label="추론 강도(Effort) 선택">
                <div class="effort-popover-head split-effort-popover-head"></div>
                <div class="effort-popover-list split-effort-popover-list"></div>
              </div>
            </div>
            <div class="split-composer-actions">
              <button type="button" class="icon-btn voice-btn split-voice-btn" aria-label="음성 입력" aria-pressed="false" title="음성 입력 (누르면 녹음, 다시 누르면 입력창에 받아쓰기)">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <rect x="9" y="2" width="6" height="12" rx="3"/>
                  <path d="M5 11a7 7 0 0 0 14 0"/>
                  <path d="M12 18v4"/>
                </svg>
              </button>
              <input type="file" class="split-file-input" multiple hidden>
              <button type="button" class="icon-btn split-attach-btn" aria-label="파일 첨부" title="이미지·MD·파일 첨부 (붙여넣기·드래그 지원)">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/>
                </svg>
              </button>
              <button type="button" class="icon-btn slash-menu-trigger split-slash-trigger" popovertarget="split-slash-popover-${idx}" aria-label="터미널 명령" title="터미널 명령 (/usage, /model, /compact, /new)" aria-expanded="false" hidden>
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M18 15l-6-6-6 6"/>
                </svg>
              </button>
              <div id="split-slash-popover-${idx}" popover="auto" class="popover-menu slash-cmd-popover split-slash-popover">
                <button type="button" class="slash-popover-item split-slash-btn" data-slash="/usage">
                  <span class="slash-cmd-name">/usage</span>
                  <span class="slash-cmd-desc">사용량·쿼터</span>
                </button>
                <button type="button" class="slash-popover-item split-slash-btn" data-slash="/model">
                  <span class="slash-cmd-name">/model</span>
                  <span class="slash-cmd-desc">모델 변경</span>
                </button>
                <button type="button" class="slash-popover-item split-slash-btn" data-slash="/efforts" hidden>
                  <span class="slash-cmd-name">/efforts</span>
                  <span class="slash-cmd-desc">추론 강도</span>
                </button>
                <button type="button" class="slash-popover-item split-slash-btn" data-slash="/compact">
                  <span class="slash-cmd-name">/compact</span>
                  <span class="slash-cmd-desc">대화 압축</span>
                </button>
                <button type="button" class="slash-popover-item split-slash-btn" data-slash="/new">
                  <span class="slash-cmd-name">/new</span>
                  <span class="slash-cmd-desc">새 대화</span>
                </button>
              </div>
              <button type="submit" class="send-circle-btn split-send-btn" aria-label="전송" title="전송">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M9 10l-5 5 5 5"/><path d="M20 4v7a4 4 0 0 1-4 4H4"/>
                </svg>
              </button>
            </div>
          </div>
        </form>
      </footer>
    </section>
  `).join("");

  for (let i = 0; i < count; i += 1) {
    const paneEl = getSplitPaneEl(i);
    if (!paneEl) continue;

    paneEl.addEventListener("pointerdown", () => focusSplitSlot(i));
    paneEl.addEventListener("click", (e) => {
      if (!isDesktopViewport()) return;
      if (e.target.closest("button, a, select, input, textarea, [data-file-path], label, .popover-menu, .att-pill")) return;
      if (window.getSelection()?.toString()) return;
      const inputEl = paneEl.querySelector(".split-prompt-input");
      if (inputEl && !inputEl.disabled) {
        inputEl.focus({ preventScroll: true });
      }
    });

    const sel = paneEl.querySelector(".split-channel-select");
    sel.addEventListener("change", () => {
      const nextCh = sel.value;
      state.splitSlots[i] = nextCh;
      state.focusedSlot = i;
      state.activeChannel = nextCh;
      saveActiveChannel(state.activeChannel);
      savePcLayoutPrefs();
      updateSplitFocusClasses();
      renderSidebar();
      renderSplitSlot(i, { forceScroll: true });
      const parsed = parseChannel(nextCh);
      if (parsed.kind === "herdr") loadHerdrHistory(parsed.id);
      paneEl.querySelector(".split-prompt-input")?.focus({ preventScroll: true });
    });

    paneEl.querySelector(".split-switch-btn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      const parsed = parseChannel(state.splitSlots[i]);
      if (parsed.kind !== "herdr") return;
      const p = state.herdrPanes.find((x) => x.pane_id === parsed.id);
      if (p) openAccountSwitchDialog(p);
    });
    paneEl.querySelector(".split-stop-btn")?.addEventListener("click", async (e) => {
      e.stopPropagation();
      const parsed = parseChannel(state.splitSlots[i]);
      if (parsed.kind === "herdr") interruptHerdrPane(parsed.id, e.currentTarget);
      else if (parsed.kind === "room") await api(`/api/rooms/${encodeURIComponent(parsed.id)}/stop`, { method: "POST" });
    });
    paneEl.querySelector(".split-room-new-btn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      const parsed = parseChannel(state.splitSlots[i]);
      if (parsed.kind === "room") clearGroupRoom(parsed.id);
    });
    paneEl.querySelector(".split-room-edit-btn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      const parsed = parseChannel(state.splitSlots[i]);
      if (parsed.kind === "room") openGroupRoomDialog(parsed.id);
    });

    paneEl.querySelector(".split-term-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      const parsed = parseChannel(state.splitSlots[i]);
      if (parsed.kind === "herdr") openTerminalDialogForPane(parsed.id);
    });

    paneEl.querySelector(".split-zoom-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      const chKey = state.splitSlots[i] || "all";
      state.activeChannel = chKey;
      state.pcLayout = "1";
      saveActiveChannel(state.activeChannel);
      savePcLayoutPrefs();
      syncWorkspaceLayout({ forceScroll: true });
      renderSidebar();
      const parsed = parseChannel(chKey);
      if (parsed.kind === "herdr") loadHerdrHistory(parsed.id);
    });

    paneEl.querySelector(".split-chat-inner").addEventListener("click", (e) => {
      const relayBtn = e.target.closest("[data-relay-msg-id]");
      if (relayBtn) {
        e.stopPropagation();
        openRelayDialog(relayBtn.dataset.relayCh, relayBtn.dataset.relayMsgId);
        return;
      }
      const shareRoomBtn = e.target.closest("[data-share-room-msg-id]");
      if (shareRoomBtn) {
        e.stopPropagation();
        openRelayDialog(shareRoomBtn.dataset.shareRoomCh, shareRoomBtn.dataset.shareRoomMsgId, { preferRoom: true });
        return;
      }
      const remoteImgBtn = e.target.closest("[data-remote-img-url]");
      if (remoteImgBtn) {
        e.stopPropagation();
        openRemoteImageViewer(remoteImgBtn.dataset.remoteImgUrl, remoteImgBtn.dataset.remoteImgAlt, remoteImgBtn);
        return;
      }
      const target = e.target.closest("[data-file-path]");
      if (target) openLocalFileViewer(target.dataset.filePath, target);
    });

    const slashTrigger = paneEl.querySelector(".split-slash-trigger");
    const slashPop = paneEl.querySelector(".split-slash-popover");
    if (slashPop && slashTrigger) {
      slashPop.addEventListener("toggle", (e) => {
        const isOpen = e.newState === "open";
        slashTrigger.setAttribute("aria-expanded", isOpen ? "true" : "false");
        if (isOpen) {
          focusSplitSlot(i);
          positionPopoverFallback(slashPop, slashTrigger, "right");
        }
      });
    }

    for (const sBtn of paneEl.querySelectorAll(".split-slash-btn")) {
      sBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        slashPop?.hidePopover?.();
        const parsed = parseChannel(state.splitSlots[i]);
        if (parsed.kind === "herdr") runHerdrSlash(sBtn.dataset.slash, parsed.id, { slotIdx: i });
      });
    }

    const effortTrigger = paneEl.querySelector(".split-effort-trigger");
    const effortPop = paneEl.querySelector(".split-effort-popover");
    const effortList = paneEl.querySelector(".split-effort-popover-list");
    if (effortPop && effortTrigger) {
      effortPop.addEventListener("toggle", (e) => {
        const isOpen = e.newState === "open";
        effortTrigger.setAttribute("aria-expanded", isOpen ? "true" : "false");
        if (isOpen) {
          focusSplitSlot(i);
          positionPopoverFallback(effortPop, effortTrigger, "left");
        }
      });
    }
    if (effortList) {
      effortList.addEventListener("click", (e) => {
        e.stopPropagation();
        const btn = e.target.closest("[data-effort-level]");
        if (!btn) return;
        const lv = btn.dataset.effortLevel || "";
        const chKey = state.splitSlots[i];
        const parsed = parseChannel(chKey);
        const pane = parsed.kind === "herdr" ? getActiveHerdrPane(chKey) : null;
        if (!lv || !pane) return;
        effortPop?.hidePopover?.();
        applyHerdrEffortChange(pane, lv, {
          trigger: paneEl.querySelector(".split-effort-trigger"),
          labelEl: paneEl.querySelector(".split-effort-label"),
          flashKey: `split:${i}`,
          showToast: (text, kind, durationMs) => showSplitComposerToast(i, text, kind, durationMs),
        });
      });
    }

    const form = paneEl.querySelector(".split-composer");
    const ta = paneEl.querySelector(".split-prompt-input");
    const sketchBtn = paneEl.querySelector(".split-sketch-btn");
    const voiceBtn = paneEl.querySelector(".split-voice-btn");
    const attachBtn = paneEl.querySelector(".split-attach-btn");
    const fileInput = paneEl.querySelector(".split-file-input");
    ta.value = state.splitDrafts[i] || "";
    if (ta.value) scheduleTextareaResize(ta, 110);

    sketchBtn?.addEventListener("click", (e) => {
      e.stopPropagation();
      focusSplitSlot(i);
      openSketchModalForSlot(i);
    });
    if (voiceBtn) {
      voiceBtn.hidden = false;
      voiceBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        focusSplitSlot(i);
        voiceController.trigger(makeSplitVoiceTarget(i));
      });
    }

    attachBtn?.addEventListener("click", (e) => {
      e.stopPropagation();
      focusSplitSlot(i);
      fileInput?.click();
    });
    fileInput?.addEventListener("change", async (e) => {
      const input = e.target;
      try {
        await uploadSplitFiles(i, input.files);
      } catch (err) {
        alert(`파일 업로드 실패: ${err.message}`);
      } finally {
        input.value = "";
      }
    });

    let dragDepth = 0;
    paneEl.addEventListener("dragenter", (e) => {
      if (e.dataTransfer?.types?.includes("Files")) {
        e.preventDefault();
        dragDepth += 1;
        paneEl.classList.add("is-dragover");
      }
    });
    paneEl.addEventListener("dragover", (e) => {
      if (e.dataTransfer?.types?.includes("Files")) {
        e.preventDefault();
        paneEl.classList.add("is-dragover");
      }
    });
    paneEl.addEventListener("dragleave", () => {
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) {
        paneEl.classList.remove("is-dragover");
      }
    });
    paneEl.addEventListener("drop", async (e) => {
      const files = [...(e.dataTransfer?.files || [])];
      dragDepth = 0;
      paneEl.classList.remove("is-dragover");
      if (!files.length) return;
      e.preventDefault();
      focusSplitSlot(i);
      try {
        await uploadSplitFiles(i, files);
      } catch (err) {
        alert(`드롭 업로드 실패: ${err.message}`);
      }
    });

    ta.addEventListener("paste", async (e) => {
      const files = [...(e.clipboardData?.files || [])];
      if (!files.length) return;
      e.preventDefault();
      try {
        await uploadSplitFiles(i, files);
      } catch (err) {
        alert(`이미지 붙여넣기 실패: ${err.message}`);
      }
    });

    let slotLastBreakAt = 0;
    let slotShiftHeld = false;
    let slotPendingDouble = false;

    ta.addEventListener("focus", () => focusSplitSlot(i));
    ta.addEventListener("keydown", (e) => {
      markUserTyping();
      const chKey = state.splitSlots[i] || "";
      if (
        chKey
        && handlePromptHistoryKeydown(e, ta, chKey, `split:${i}:${chKey}`, {
          maxHeight: 110,
          onUpdate: (v) => {
            state.splitDrafts[i] = v;
          },
        })
      ) {
        slotLastBreakAt = 0;
        return;
      }
      if (e.key === "Enter") {
        if ((e.metaKey || e.ctrlKey) && !e.isComposing) {
          e.preventDefault();
          slotLastBreakAt = 0;
          form.requestSubmit();
          return;
        }
        if (e.shiftKey) {
          slotShiftHeld = true;
          slotLastBreakAt = 0;
          return;
        }
        slotShiftHeld = false;
        return;
      }
      if (!["Shift", "Control", "Meta", "Alt", "Process", "Unidentified"].includes(e.key)) {
        slotLastBreakAt = 0;
      }
    });
    ta.addEventListener("beforeinput", (e) => {
      if (e.inputType !== "insertLineBreak") return;
      if (slotShiftHeld) {
        slotShiftHeld = false;
        slotLastBreakAt = 0;
        return;
      }
      const now = Date.now();
      if (slotLastBreakAt > 0 && now - slotLastBreakAt <= 600 && (ta.value.trim() || getSplitAttachments(i).length > 0)) {
        slotLastBreakAt = 0;
        if (e.cancelable) {
          e.preventDefault();
          if (ta.selectionStart === ta.selectionEnd && ta.selectionStart > 0 && ta.value[ta.selectionStart - 1] === "\n") {
            const p = ta.selectionStart;
            ta.value = ta.value.slice(0, p - 1) + ta.value.slice(p);
            ta.setSelectionRange(p - 1, p - 1);
          }
          form.requestSubmit();
        } else {
          slotPendingDouble = true;
        }
        return;
      }
      slotLastBreakAt = now;
    });
    ta.addEventListener("input", (e) => {
      markUserTyping();
      resetPromptHistoryNav(`split:${i}:${state.splitSlots[i] || ""}`);
      state.splitDrafts[i] = ta.value;
      scheduleTextareaResize(ta, 110);
      if (e.inputType === "insertLineBreak" && slotPendingDouble) {
        slotPendingDouble = false;
        slotLastBreakAt = 0;
        ta.value = ta.value.replace(/\n+$/, "");
        state.splitDrafts[i] = ta.value;
        form.requestSubmit();
      }
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      await submitSplitComposer(i);
    });
    renderSplitAttachments(i);
  }
}

async function submitSplitComposer(slotIdx) {
  if (state.splitSending[slotIdx]) return;
  if (getSplitUploading(slotIdx).some((u) => !u.aborted)) return;
  const paneEl = getSplitPaneEl(slotIdx);
  const ta = paneEl?.querySelector(".split-prompt-input");
  const sendBtn = paneEl?.querySelector(".split-send-btn");
  if (!paneEl || !ta) return;

  const chKey = state.splitSlots[slotIdx];
  const cur = parseChannel(chKey);
  if (!chKey || cur.kind === "all") return;

  const prevText = ta.value;
  const content = prevText.trim();
  const prevAttachments = [...getSplitAttachments(slotIdx)];
  const attachments = prevAttachments.map((a) => ({
    path: a.path,
    name: a.name,
    kind: a.kind,
    raw_url: a.raw_url,
    size: a.size,
  }));
  if (!content && !attachments.length) return;
  if (content) recordChannelPromptHistory(chKey, content);

  state.splitSending[slotIdx] = true;
  if (sendBtn) sendBtn.disabled = true;
  ta.value = "";
  resetTextareaHeight(ta);
  state.splitDrafts[slotIdx] = "";
  state.splitAttachments[slotIdx] = [];
  renderSplitAttachments(slotIdx);

  try {
    if (cur.kind === "room") {
      await api(`/api/rooms/${encodeURIComponent(cur.id)}/send`, {
        method: "POST",
        body: JSON.stringify({ content, attachments }),
      });
    } else if (cur.kind === "herdr") {
      const parsedSlash = !attachments.length ? parseHerdrSlashInput(content) : { base: "", full: "" };
      if (parsedSlash.base) {
        await runHerdrSlash(parsedSlash.full, cur.id, { slotIdx });
      } else {
        await api(`/api/herdr/panes/${encodeURIComponent(cur.id)}/send`, {
          method: "POST",
          body: JSON.stringify({ content, attachments }),
        });
      }
    } else {
      const ag = getActiveAgent(chKey);
      const convId = ag ? state.conversations[ag.id] || "" : "";
      await api("/api/send", {
        method: "POST",
        body: JSON.stringify({
          target_agent: cur.id,
          broadcast_targets: [],
          mode: ag?.default_mode || "",
          title: "",
          content,
          attachments,
          conversation_id: convId,
        }),
      });
    }
    prevAttachments.forEach(revokeAttachmentPreview);
  } catch (err) {
    ta.value = prevText;
    state.splitDrafts[slotIdx] = prevText;
    state.splitAttachments[slotIdx] = prevAttachments;
    ta.style.height = "auto";
    ta.style.height = `${Math.min(ta.scrollHeight, 110)}px`;
    alert(`전송 실패: ${err.message}`);
  } finally {
    state.splitSending[slotIdx] = false;
    renderSplitAttachments(slotIdx);
  }
}

function renderSplitSlot(slotIdx, { forceScroll = false, metaOnly = false } = {}) {
  const paneEl = getSplitPaneEl(slotIdx);
  if (!paneEl) return;
  const chKey = state.splitSlots[slotIdx];
  const cur = parseChannel(chKey);
  const avatarEl = paneEl.querySelector(".split-avatar");
  const selectEl = paneEl.querySelector(".split-channel-select");
  const modelEl = paneEl.querySelector(".split-pane-model");
  const tagEl = paneEl.querySelector(".split-status-tag");
  const stopBtn = paneEl.querySelector(".split-stop-btn");
  const switchBtn = paneEl.querySelector(".split-switch-btn");
  const roomNewBtn = paneEl.querySelector(".split-room-new-btn");
  const roomEditBtn = paneEl.querySelector(".split-room-edit-btn");
  const termBtn = paneEl.querySelector(".split-term-btn");
  const slashTrigger = paneEl.querySelector(".split-slash-trigger");
  const slashPop = paneEl.querySelector(".split-slash-popover");
  const ta = paneEl.querySelector(".split-prompt-input");

  const optsSig = `${chKey}|${state.herdrPanes.map((p) => `${p.pane_id}:${p.terminal_name || ""}:${p.account || ""}:${p.model || ""}`).join(",")}|${state.agents.filter((a) => a.enabled).map((a) => a.id).join(",")}|${(state.rooms || []).map((r) => `${r.id}:${r.name}`).join(",")}`;
  if (document.activeElement !== selectEl && selectEl.dataset.sig !== optsSig) {
    selectEl.dataset.sig = optsSig;
    selectEl.innerHTML = buildChannelSelectOptionsHtml(chKey);
    selectEl.value = chKey;
  }

  let herdrPane = null;
  if (cur.kind === "herdr") {
    herdrPane = getActiveHerdrPane(chKey);
    const pane = herdrPane;
    const st = herdrStatusMeta(pane);
    const isOmo = pane?.agent === "pi";
    const isShell = pane?.agent === "shell";
    avatarEl.textContent = isOmo ? "Om" : isShell ? "$_" : ">_";
    avatarEl.setAttribute("style", avatarStyle(st.color));
    const { name, model, task } = pane ? splitHerdrLabel(pane) : { name: cur.id, model: "", task: "" };
    const hasBottomModelFoot = Boolean(pane && ["agy", "pi"].includes(String(pane.agent || "")));
    const convMeta = getTranscriptUsageMeta(pane);
    const convSuffix = convMeta ? ` · ${convMeta.turns}턴(${convMeta.pct}%)` : "";
    const baseModelText = hasBottomModelFoot
      ? (task || pane?.pane_id || cur.id)
      : (model && task ? `${model} · ${task}` : model || task || (pane?.pane_id || cur.id));
    modelEl.textContent = `${baseModelText}${convSuffix}`;
    modelEl.title = convMeta ? `${baseModelText} · ${convMeta.tooltip}` : baseModelText;
    tagEl.className = `agent-tag split-status-tag ${st.cls}`;
    tagEl.textContent = st.label;
    if (stopBtn) stopBtn.hidden = !isHerdrPaneBusy(pane, chKey);
    if (switchBtn) switchBtn.hidden = pane?.agent !== "agy";
    if (roomNewBtn) roomNewBtn.hidden = true;
    if (roomEditBtn) roomEditBtn.hidden = true;
    termBtn.hidden = !pane;
    ta.placeholder = pane?.agent === "shell"
      ? `${name} 명령 입력 (예: agy -c)…`
      : `${name} 에게 지시 입력…`;
  } else if (cur.kind === "agent") {
    const ag = getActiveAgent(chKey);
    const st = ag ? state.agentStatus[ag.id] : null;
    avatarEl.textContent = ag ? monogramForAgent(ag) : "A";
    avatarEl.setAttribute("style", avatarStyle(ag?.color || "#d97757"));
    modelEl.textContent = ag ? (DRIVER_LABELS[ag.driver] || ag.driver) : "";
    tagEl.className = `agent-tag split-status-tag ${st?.status === "ok" ? "is-ok" : st?.status === "error" ? "is-err" : ""}`;
    tagEl.textContent = st?.status === "auth_required" ? "로그인" : ag ? (DRIVER_LABELS[ag.driver] || ag.driver) : "";
    if (stopBtn) stopBtn.hidden = true;
    if (switchBtn) switchBtn.hidden = true;
    if (roomNewBtn) roomNewBtn.hidden = true;
    if (roomEditBtn) roomEditBtn.hidden = true;
    termBtn.hidden = true;
    ta.placeholder = ag ? `${shortAgentLabel(ag)} 에게 지시 입력…` : "지시 입력…";
  } else if (cur.kind === "room") {
    const room = (state.rooms || []).find((r) => r.id === cur.id);
    const rSt = state.roomStatuses?.[cur.id];
    avatarEl.classList.remove("is-code");
    avatarEl.textContent = "💬";
    avatarEl.setAttribute("style", avatarStyle("#6366f1"));
    const modeLbl = room?.mode === "debate" ? `토론(${room?.max_rounds || 2}바퀴)` : "지목형";
    modelEl.textContent = rSt?.running
      ? `진행 중 (${rSt.round}/${rSt.max_rounds}) · ${rSt.current_speaker || "응답 대기"}`
      : `${room?.members?.length || 0}명 · ${modeLbl}${room?.topic ? ` · ${room.topic}` : ""}`;
    tagEl.className = `agent-tag split-status-tag ${rSt?.running ? "is-warn" : ""}`;
    tagEl.textContent = rSt?.running ? `${rSt.round}/${rSt.max_rounds}` : "단톡방";
    if (stopBtn) {
      stopBtn.hidden = !rSt?.running;
      stopBtn.title = "단톡방 토론 중단";
    }
    if (switchBtn) switchBtn.hidden = true;
    if (roomNewBtn) roomNewBtn.hidden = !room;
    if (roomEditBtn) roomEditBtn.hidden = !room;
    termBtn.hidden = true;
    ta.placeholder = "단톡방 메시지 입력 (@멘션 · /new로 새 대화)…";
  }

  const allowedSlash = cur.kind === "herdr" ? getAllowedSlashCommandsForPane(herdrPane) : [];
  if (slashTrigger) {
    slashTrigger.hidden = allowedSlash.length === 0;
    if (allowedSlash.length > 0) {
      slashTrigger.title = herdrPane?.agent === "pi"
        ? "터미널 명령 (/model, /efforts, /compact, /new)"
        : "터미널 명령 (/usage, /model, /compact, /new)";
    } else {
      slashPop?.hidePopover?.();
    }
  }
  if (slashPop) {
    for (const sBtn of slashPop.querySelectorAll(".split-slash-btn")) {
      sBtn.hidden = !allowedSlash.includes(sBtn.dataset.slash);
    }
  }

  syncEffortFootUi({
    pane: cur.kind === "herdr" ? herdrPane : null,
    foot: paneEl.querySelector(".split-model-foot"),
    modelNameEl: paneEl.querySelector(".split-model-name"),
    trigger: paneEl.querySelector(".split-effort-trigger"),
    labelEl: paneEl.querySelector(".split-effort-label"),
    pop: paneEl.querySelector(".split-effort-popover"),
    headEl: paneEl.querySelector(".split-effort-popover-head"),
    listEl: paneEl.querySelector(".split-effort-popover-list"),
  });

  renderStepsBarInto(paneEl.querySelector(".split-steps-bar"), chKey);
  renderQuestionCardInto(paneEl.querySelector(".split-question-card"), chKey);

  if (!metaOnly) {
    renderChannelFeedInto(
      paneEl.querySelector(".split-chat-inner"),
      paneEl.querySelector(".split-chat-feed"),
      chKey,
      ta,
      { forceScroll, maxMessages: 16 }
    );
  }
}

function renderMultiStage({ forceScroll = false } = {}) {
  if (!isMultiSplitActive()) return;
  const count = slotCountForLayout();
  ensureSplitSlotsFilled(count);
  mountMultiStage();
  for (let i = 0; i < count; i += 1) {
    renderSplitSlot(i, { forceScroll });
  }
  updateSplitFocusClasses();
}

function refreshSplitSlotsByChannel(channelId, opts = {}) {
  if (!isMultiSplitActive()) return;
  const count = slotCountForLayout();
  for (let i = 0; i < count; i += 1) {
    const slotCh = state.splitSlots[i];
    const parsed = parseChannel(slotCh);
    if (slotCh === channelId || parsed.channelId === channelId) {
      renderSplitSlot(i, opts);
    }
  }
}

function refreshAllSplitMetaAndChangedHistories(prevMap) {
  if (!isMultiSplitActive()) return;
  const count = slotCountForLayout();
  for (let i = 0; i < count; i += 1) {
    renderSplitSlot(i, { metaOnly: true });
    const parsed = parseChannel(state.splitSlots[i]);
    if (parsed.kind === "herdr") {
      const curPane = state.herdrPanes.find((p) => p.pane_id === parsed.id);
      if (curPane && prevMap.get(parsed.id) !== curPane.agent_status) {
        loadHerdrHistory(parsed.id);
      }
    }
  }
}

function addChannelToSplit(channelKey) {
  if (!channelKey || channelKey === "all") return;
  const count = slotCountForLayout();
  if (!isMultiSplitActive()) {
    const first = state.activeChannel && state.activeChannel !== "all" && state.activeChannel !== channelKey
      ? state.activeChannel
      : listOrderedSplitCandidates().find((k) => k !== channelKey) || channelKey;
    state.pcLayout = "2";
    state.splitSlots = first === channelKey ? [channelKey] : [first, channelKey];
    ensureSplitSlotsFilled(2);
    state.focusedSlot = state.splitSlots.slice(0, 2).indexOf(channelKey);
    if (state.focusedSlot < 0) state.focusedSlot = 1;
  } else {
    const visible = state.splitSlots.slice(0, count);
    const existingIdx = visible.indexOf(channelKey);
    if (existingIdx >= 0) {
      state.focusedSlot = existingIdx;
    } else if (state.pcLayout === "2") {
      state.pcLayout = "3";
      state.splitSlots = [...visible, channelKey];
      ensureSplitSlotsFilled(3);
      state.focusedSlot = 2;
    } else if (state.pcLayout === "3") {
      state.pcLayout = "4";
      state.splitSlots = [...visible, channelKey];
      ensureSplitSlotsFilled(4);
      state.focusedSlot = 3;
    } else {
      state.splitSlots[state.focusedSlot] = channelKey;
    }
  }
  state.activeChannel = channelKey;
  saveActiveChannel(state.activeChannel);
  savePcLayoutPrefs();
  syncWorkspaceLayout({ forceScroll: true });
  renderSidebar();
  const parsed = parseChannel(channelKey);
  if (parsed.kind === "herdr") loadHerdrHistory(parsed.id);
}

function syncWorkspaceLayout({ forceScroll = false } = {}) {
  renderWorkspaceTabsBar();
  const switcher = $("#pc-layout-switcher");
  if (switcher) {
    switcher.hidden = !(isDesktopViewport() && state.activeView === "hub");
    for (const btn of switcher.querySelectorAll(".pc-layout-btn")) {
      btn.classList.toggle("is-active", btn.dataset.pcLayout === state.pcLayout);
    }
  }

  const singleStage = $("#single-stage");
  const multiStage = $("#multi-stage");
  const overviewWall = $("#overview-wall");
  const chatFeed = $("#chat-feed");
  const composerWrap = singleStage?.querySelector(".composer-wrap");
  const qCard = $("#herdr-question-card");

  const multi = isMultiSplitActive();
  if (singleStage) singleStage.hidden = multi;
  if (multiStage) multiStage.hidden = !multi;

  if (multi) {
    renderMultiStage({ forceScroll });
    for (const chKey of state.splitSlots.slice(0, slotCountForLayout())) {
      const parsed = parseChannel(chKey);
      if (parsed.kind === "herdr" && !state.herdrHistory[parsed.id]) {
        loadHerdrHistory(parsed.id);
      }
    }
    return;
  }

  const ovWall = isOverviewWallActive();
  if (overviewWall) overviewWall.hidden = !ovWall;
  if (chatFeed) chatFeed.hidden = ovWall;
  if (composerWrap) composerWrap.hidden = ovWall;
  if (qCard && ovWall) qCard.hidden = true;

  syncStageHeader();
  if (ovWall) {
    renderOverviewWall();
    warmOverviewHistories();
  } else {
    renderMessages({ forceScroll });
    renderQuestionCard();
    renderStepsBar();
  }
}

function getFocusedComposerTextarea() {
  if (state.activeView !== "hub") return null;
  if (document.querySelector("dialog[open]")) return null;
  if (isOverviewWallActive()) return null;
  if (isMultiSplitActive()) {
    return getSplitPaneEl(state.focusedSlot)?.querySelector(".split-prompt-input") || null;
  }
  const ta = $("#prompt-input");
  const wrap = $("#single-stage .composer-wrap");
  if (!ta || (wrap && wrap.hidden)) return null;
  return ta;
}

function focusActiveComposer({ onlyDesktop = true } = {}) {
  if (onlyDesktop && !isDesktopViewport()) return;
  const ta = getFocusedComposerTextarea();
  if (ta && !ta.disabled) {
    ta.focus({ preventScroll: true });
  }
}

$("#chat-feed")?.addEventListener("click", (e) => {
  if (!isDesktopViewport() || isMultiSplitActive() || isOverviewWallActive()) return;
  if (e.target.closest("button, a, select, input, textarea, [data-file-path], label")) return;
  if (window.getSelection()?.toString()) return;
  focusActiveComposer();
});

document.addEventListener("keydown", (e) => {
  if (!isDesktopViewport()) return;
  if (state.activeView !== "hub") return;
  if (document.querySelector("dialog[open]")) return;

  if (e.altKey && !e.ctrlKey && !e.metaKey && ["1", "2", "3", "4"].includes(e.key) && isMultiSplitActive()) {
    const idx = Number(e.key) - 1;
    if (idx < slotCountForLayout()) {
      e.preventDefault();
      focusSplitSlot(idx);
      focusActiveComposer();
    }
    return;
  }

  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const ae = document.activeElement;
  if (ae && ae.matches("input, textarea, select, [contenteditable='true']")) return;
  if (ae && ae.matches("button, a, summary, [role='button']") && e.key === " ") return;

  const isPrintableOrIme = e.key.length === 1 || e.key === "Process" || e.key === "Unidentified";
  if (!isPrintableOrIme) return;

  const ta = getFocusedComposerTextarea();
  if (ta && !ta.disabled) {
    markUserTyping();
    ta.focus({ preventScroll: true });
  }
}, true);

document.addEventListener("paste", async (e) => {
  if (!isDesktopViewport() || state.activeView !== "hub") return;
  if (document.querySelector("dialog[open]") || isOverviewWallActive()) return;
  const ae = document.activeElement;
  if (ae && ae.matches("input, textarea, select, [contenteditable='true']")) return;
  const files = [...(e.clipboardData?.files || [])];
  if (!files.length) return;
  e.preventDefault();
  try {
    if (isMultiSplitActive()) {
      await uploadSplitFiles(state.focusedSlot, files);
    } else {
      await uploadFiles(files);
    }
    focusActiveComposer();
  } catch (err) {
    alert(`이미지 붙여넣기 실패: ${err.message}`);
  }
});

for (const btn of $$("#pc-layout-switcher .pc-layout-btn")) {
  btn.addEventListener("click", () => {
    const nextLayout = btn.dataset.pcLayout || "1";
    if (nextLayout === state.pcLayout) return;
    if (nextLayout === "1") {
      const focusedCh = state.splitSlots[state.focusedSlot];
      if (focusedCh && focusedCh !== "all") {
        state.activeChannel = focusedCh;
        saveActiveChannel(state.activeChannel);
      }
    }
    state.pcLayout = nextLayout;
    savePcLayoutPrefs();
    syncWorkspaceLayout({ forceScroll: true });
    renderSidebar();
    focusActiveComposer();
  });
}

$("#btn-overview-mode")?.addEventListener("click", () => {
  state.overviewMode = state.overviewMode === "wall" ? "timeline" : "wall";
  syncWorkspaceLayout({ forceScroll: true });
});

let _lastDesktopState = isDesktopViewport();
let _lastResizeWidth = window.innerWidth;
let _collapseResizeTimer = 0;
window.addEventListener("resize", () => {
  const nowDesktop = isDesktopViewport();
  if (nowDesktop !== _lastDesktopState) {
    _lastDesktopState = nowDesktop;
    syncWorkspaceLayout({ forceScroll: true });
    renderSidebar();
  }
  if (window.innerWidth !== _lastResizeWidth) {
    _lastResizeWidth = window.innerWidth;
    if (_collapseResizeTimer) clearTimeout(_collapseResizeTimer);
    _collapseResizeTimer = setTimeout(() => {
      _collapseResizeTimer = 0;
      remeasureVisibleFeedsCollapse();
    }, 180);
  }
});

function findRelayMessage(channelKey, msgId) {
  const targetId = String(msgId || "");
  if (!targetId) return null;
  const fromDb = state.messages.find((m) => String(m.id) === targetId);
  if (fromDb) return fromDb;
  const cur = parseChannel(channelKey);
  if (cur.kind === "herdr") {
    const hist = state.herdrHistory[cur.id]?.messages || [];
    const fromHist = hist.find((m) => String(m.id) === targetId);
    if (fromHist) return fromHist;
  }
  return null;
}

function syncRelayRoomOptions() {
  const targetCh = $("#relay-target-select")?.value || "";
  const roomOpts = $("#relay-room-options");
  if (!roomOpts) return;
  const isRoom = targetCh.startsWith("room:");
  roomOpts.hidden = !isRoom;
  if (isRoom) {
    const triggerChk = $("#relay-room-trigger-chk");
    const selRoom = (state.rooms || []).find((r) => `room:${r.id}` === targetCh);
    if (triggerChk && selRoom) {
      triggerChk.checked = selRoom.mode === "debate";
    }
  }
}

function openRelayDialog(channelKey, msgId, { preferRoom = false } = {}) {
  const msg = findRelayMessage(channelKey, msgId);
  if (!msg) return;
  const dlg = $("#relay-dialog");
  const select = $("#relay-target-select");
  if (!dlg || !select) return;

  const badge = resolveSenderBadge(msg.sender, msg.meta);
  const senderLabel = badge.label;
  const content = String(msg.content || "").trim();
  if (!content) return;
  const cur = parseChannel(channelKey);
  let senderKey = msg.meta?.sender_key || "";
  if (!senderKey) {
    if (cur.kind === "agent") senderKey = `agent:${cur.id}`;
    else if (cur.kind === "herdr") senderKey = `herdr:${cur.id}`;
    else senderKey = String(msg.sender || "");
  }
  _relayState = {
    sourceCh: channelKey,
    senderKey,
    senderLabel,
    senderColor: badge.color || "#6366f1",
    content,
  };

  const previewMeta = $("#relay-preview-meta");
  if (previewMeta) {
    previewMeta.textContent = `${senderLabel} · ${content.length.toLocaleString("ko-KR")}자`;
  }
  const previewEl = $("#relay-preview-text");
  if (previewEl) {
    previewEl.textContent = content.length > 450 ? `${content.slice(0, 450)}\n… (전체 ${content.length.toLocaleString("ko-KR")}자 전달됨)` : content;
  }

  const roomTargets = (state.rooms || []).map((r) => ({
    ch: `room:${r.id}`,
    label: `[단톡방] ${r.name}`,
    group: "단톡방",
  }));
  const directTargets = [
    ...sortHerdrPanes(state.herdrPanes).map((p) => {
      const ch = `herdr:${p.pane_id}`;
      const { name, model } = splitHerdrLabel(p);
      return { ch, label: `[터미널] ${name}${model ? ` · ${model}` : ""}`, group: p.tab_label || "Herdr" };
    }),
    ...state.agents.filter((a) => a.enabled).map((ag) => ({
      ch: `agent:${ag.id}`,
      label: `[에이전트] ${ag.name}`,
      group: "에이전트",
    })),
  ];
  const allTargets = (preferRoom ? [...roomTargets, ...directTargets] : [...directTargets, ...roomTargets])
    .filter((t) => t.ch !== channelKey);

  select.innerHTML = allTargets
    .map((t) => `<option value="${escapeHtml(t.ch)}">${escapeHtml(t.label)}</option>`)
    .join("");
  if (!allTargets.length) {
    alert("전달할 다른 대상 팬이나 에이전트, 단톡방이 없습니다.");
    return;
  }

  const noteInput = $("#relay-note-input");
  if (noteInput) noteInput.value = "";
  const triggerChk = $("#relay-room-trigger-chk");
  if (triggerChk) triggerChk.checked = false;
  syncRelayRoomOptions();
  dlg.showModal();
  noteInput?.focus({ preventScroll: true });
}

$("#relay-target-select")?.addEventListener("change", syncRelayRoomOptions);

function buildRelayPayloadText(relayInfo, note) {
  const header = `[전달 · ${relayInfo.senderLabel}]`;
  const cleanNote = String(note || "").trim();
  return cleanNote
    ? `${header}\n${relayInfo.content}\n\n---\n${cleanNote}`
    : `${header}\n${relayInfo.content}`;
}

$("#btn-relay-cancel")?.addEventListener("click", () => {
  $("#relay-dialog")?.close();
});

$("#btn-relay-insert")?.addEventListener("click", () => {
  if (!_relayState) return;
  const targetCh = $("#relay-target-select")?.value;
  if (!targetCh) return;
  const payload = buildRelayPayloadText(_relayState, $("#relay-note-input")?.value || "");
  $("#relay-dialog")?.close();
  navigateToChannel(targetCh);

  if (isMultiSplitActive()) {
    const paneEl = getSplitPaneEl(state.focusedSlot);
    const ta = paneEl?.querySelector(".split-prompt-input");
    if (ta) {
      state.splitDrafts[state.focusedSlot] = payload;
      ta.value = payload;
      scheduleTextareaResize(ta, 110);
      ta.focus({ preventScroll: true });
    }
  } else {
    const ta = $("#prompt-input");
    if (ta) {
      ta.value = payload;
      scheduleTextareaResize(ta, 160);
      ta.focus({ preventScroll: true });
    }
  }
});

$("#btn-relay-send")?.addEventListener("click", async () => {
  if (!_relayState) return;
  const targetCh = $("#relay-target-select")?.value;
  if (!targetCh) return;
  const sendBtn = $("#btn-relay-send");
  const payload = buildRelayPayloadText(_relayState, $("#relay-note-input")?.value || "");
  if (sendBtn) {
    sendBtn.disabled = true;
    sendBtn.textContent = "전송 중…";
  }
  try {
    const parsed = parseChannel(targetCh);
    if (parsed.kind === "room") {
      const note = ($("#relay-note-input")?.value || "").trim();
      const postContent = note ? `${_relayState.content}\n\n---\n${note}` : _relayState.content;
      const triggerReplies = Boolean($("#relay-room-trigger-chk")?.checked);
      await api(`/api/rooms/${encodeURIComponent(parsed.id)}/post`, {
        method: "POST",
        body: JSON.stringify({
          content: postContent,
          sender_key: _relayState.senderKey,
          sender_label: _relayState.senderLabel,
          sender_color: _relayState.senderColor,
          trigger_replies: triggerReplies,
          source_channel: _relayState.sourceCh,
        }),
      });
    } else if (parsed.kind === "herdr") {
      await api(`/api/herdr/panes/${encodeURIComponent(parsed.id)}/send`, {
        method: "POST",
        body: JSON.stringify({ content: payload, attachments: [] }),
      });
    } else if (parsed.kind === "agent") {
      const ag = getActiveAgent(targetCh);
      const convId = ag ? state.conversations[ag.id] || "" : "";
      await api("/api/send", {
        method: "POST",
        body: JSON.stringify({
          target_agent: parsed.id,
          broadcast_targets: [],
          mode: ag?.default_mode || "",
          title: "",
          content: payload,
          attachments: [],
          conversation_id: convId,
        }),
      });
    }
    $("#relay-dialog")?.close();
    navigateToChannel(targetCh);
  } catch (err) {
    alert(`전달 전송 실패: ${err.message}`);
  } finally {
    if (sendBtn) {
      sendBtn.disabled = false;
      sendBtn.textContent = "바로 전송";
    }
  }
});

$("#btn-attention-jump")?.addEventListener("click", () => {
  const list = getAttentionHerdrPanes();
  if (!list.length) return;
  const target = list[_attentionCycleIdx % list.length];
  _attentionCycleIdx += 1;
  navigateToChannel(`herdr:${target.pane_id}`);
});

syncSoundToggleBtn();
$("#btn-toggle-sound")?.addEventListener("click", () => {
  soundEnabled = !soundEnabled;
  try {
    localStorage.setItem(SOUND_STORAGE_KEY, soundEnabled ? "1" : "0");
  } catch {
    // Ignore storage error
  }
  syncSoundToggleBtn();
  if (soundEnabled) {
    playAccTone("test");
  }
});

initVisualViewportSync();
initAppResumeSync();

let deferredInstallPrompt = null;
const installPwaBtn = $("#btn-install-pwa");
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault();
  deferredInstallPrompt = e;
  if (installPwaBtn) installPwaBtn.hidden = false;
});
window.addEventListener("appinstalled", () => {
  deferredInstallPrompt = null;
  if (installPwaBtn) installPwaBtn.hidden = true;
});
installPwaBtn?.addEventListener("click", async () => {
  if (!deferredInstallPrompt) return;
  deferredInstallPrompt.prompt();
  try {
    await deferredInstallPrompt.userChoice;
  } finally {
    deferredInstallPrompt = null;
    installPwaBtn.hidden = true;
  }
});
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

bootstrap().then(() => {
  connectWS();
  loadCockpitState({ silent: true });
  setInterval(() => {
    if (!document.hidden) loadCockpitState({ silent: true });
  }, 120000);
});


// === Effort Popover, Toast, Readability Controls & Sketch Modal ===
let composerToastTimer = null;
const splitToastTimers = new Map();
let effortChangingPaneId = "";
const effortBadgeFlashTimers = new Map();
let effortPopoverBound = false;

const EFFORT_SHORT_LABEL = {
  minimal: "min",
  low: "low",
  medium: "med",
  high: "high",
  xhigh: "xhigh",
  max: "max",
  off: "off",
};

const EFFORT_BRIEF_DESC = {
  minimal: "최소 추론",
  low: "빠름",
  medium: "균형",
  high: "깊은 추론",
  xhigh: "최대 추론",
  max: "최고 한계",
};

function showComposerToastInto(el, prevTimer, setTimer, baseClass, text, kind = "info", durationMs = 3400) {
  if (!el) return;
  if (prevTimer) {
    clearTimeout(prevTimer);
    setTimer(null);
  }
  el.textContent = String(text || "");
  el.className = `${baseClass} is-${kind}`;
  el.hidden = !text;
  if (text && durationMs > 0) {
    const tid = setTimeout(() => {
      el.hidden = true;
      setTimer(null);
    }, durationMs);
    setTimer(tid);
  }
}

function showComposerToast(text, kind = "info", durationMs = 3400) {
  showComposerToastInto(
    $("#composer-toast"),
    composerToastTimer,
    (tid) => { composerToastTimer = tid; },
    "composer-toast",
    text,
    kind,
    durationMs,
  );
}

function showSplitComposerToast(slotIdx, text, kind = "info", durationMs = 3400) {
  const el = getSplitPaneEl(slotIdx)?.querySelector(".split-composer-toast");
  if (!el) return;
  showComposerToastInto(
    el,
    splitToastTimers.get(slotIdx) || null,
    (tid) => {
      if (tid) splitToastTimers.set(slotIdx, tid);
      else splitToastTimers.delete(slotIdx);
    },
    "composer-toast split-composer-toast",
    text,
    kind,
    durationMs,
  );
}

function flashEffortTriggerEl(trigger, key, kind) {
  if (!trigger) return;
  const prev = effortBadgeFlashTimers.get(key);
  if (prev) {
    clearTimeout(prev);
    effortBadgeFlashTimers.delete(key);
  }
  trigger.classList.remove("is-confirmed", "is-error");
  if (kind === "confirmed") trigger.classList.add("is-confirmed");
  if (kind === "error") trigger.classList.add("is-error");
  const tid = setTimeout(() => {
    trigger.classList.remove("is-confirmed", "is-error");
    effortBadgeFlashTimers.delete(key);
  }, 2200);
  effortBadgeFlashTimers.set(key, tid);
}

function positionPopoverFallback(pop, trigger, align = "left") {
  if (!pop || !trigger || CSS.supports("position-area: block-start")) return;
  const rect = trigger.getBoundingClientRect();
  pop.style.bottom = `${Math.max(8, window.innerHeight - rect.top + 8)}px`;
  pop.style.top = "auto";
  if (align === "right") {
    pop.style.right = `${Math.max(8, window.innerWidth - rect.right)}px`;
    pop.style.left = "auto";
  } else {
    pop.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - 220))}px`;
    pop.style.right = "auto";
  }
}

function extractBaseModelName(pane) {
  if (!pane) return "";
  const raw = String(pane.model || "").trim();
  if (!raw) return pane.agent === "pi" ? "OmO" : "agy";
  const cleaned = raw
    .replace(/\s*[·:]\s*(minimal|low|medium|high|xhigh|max|off)\s*$/i, "")
    .replace(/\s*\((minimal|low|medium|high|xhigh|max|off)\)\s*$/i, "")
    .trim();
  return cleaned || raw;
}

function extractEffortFromPane(pane) {
  if (!pane) return "";
  const explicit = String(pane.effort || "").trim().toLowerCase();
  if (explicit) return explicit;
  const m = String(pane.model || "").match(/\b(minimal|low|medium|high|xhigh|max|off)\b/gi);
  return m && m.length ? m[m.length - 1].toLowerCase() : "";
}

async function applyHerdrEffortChange(pane, lv, { trigger, labelEl, flashKey, showToast }) {
  if (!lv || !pane) return;
  const busy = isHerdrPaneBusy(pane, `herdr:${pane.pane_id}`);
  const curEffort = extractEffortFromPane(pane);
  if (busy || effortChangingPaneId === pane.pane_id) return;
  if (lv === curEffort) {
    showToast(`이미 ${lv} 상태입니다.`, "info", 2000);
    return;
  }

  effortChangingPaneId = pane.pane_id;
  if (trigger) trigger.disabled = true;
  if (labelEl) labelEl.textContent = "…";
  showToast(`⚡ Effort를 ${lv}(으)로 변경 중…`, "info", 10000);

  try {
    const res = await api(`/api/herdr/panes/${encodeURIComponent(pane.pane_id)}/effort`, {
      method: "POST",
      body: JSON.stringify({ effort: lv }),
    });
    effortChangingPaneId = "";
    if (Array.isArray(res.panes)) {
      state.herdrPanes = res.panes;
      renderSidebar();
      syncStageHeader();
    }
    syncComposerEffortBar();
    refreshSplitSlotsByChannel(`herdr:${pane.pane_id}`, { metaOnly: true });
    flashEffortTriggerEl(trigger, flashKey, "confirmed");
    const prev = res.previous_effort || curEffort || "?";
    const next = res.effort || lv;
    const modelTag = res.model ? ` (${res.model})` : "";
    showToast(`✓ Effort 변경 확인: ${prev} → ${next}${modelTag}`, "success", 3800);
  } catch (err) {
    effortChangingPaneId = "";
    syncComposerEffortBar();
    refreshSplitSlotsByChannel(`herdr:${pane.pane_id}`, { metaOnly: true });
    flashEffortTriggerEl(trigger, flashKey, "error");
    showToast(`⚠️ ${err.message}`, "error", 4800);
  }
}

function syncEffortFootUi({ pane, foot, modelNameEl, trigger, labelEl, pop, headEl, listEl }) {
  if (!foot || !trigger || !labelEl) return;
  const agent = String(pane?.agent || "");
  if (!pane || !["agy", "pi"].includes(agent)) {
    foot.hidden = true;
    pop?.hidePopover?.();
    return;
  }

  foot.hidden = false;
  if (modelNameEl) {
    const baseName = extractBaseModelName(pane);
    modelNameEl.textContent = baseName;
    modelNameEl.title = pane.model || baseName;
  }
  const busy = isHerdrPaneBusy(pane, `herdr:${pane.pane_id}`);
  const changing = effortChangingPaneId === pane.pane_id;
  const curEffort = extractEffortFromPane(pane);

  trigger.disabled = busy || changing;
  labelEl.textContent = changing ? "변경 중…" : (EFFORT_SHORT_LABEL[curEffort] || curEffort || "effort");
  trigger.title = busy
    ? "작업 중에는 Effort를 변경할 수 없습니다"
    : `추론 강도(Effort): ${curEffort || "미확인"} (클릭해서 변경)`;

  if (!pop || !listEl) return;
  const sig = `${pane.pane_id}|${agent}|${curEffort}|${busy}|${pane.model || ""}`;
  if (pop.dataset.renderSig === sig) return;
  pop.dataset.renderSig = sig;

  if (headEl) {
    headEl.textContent = `${pane.model || agent} · 현재 ${curEffort || "미확인"}`;
  }

  const choices = agent === "pi"
    ? ["minimal", "low", "medium", "high", "xhigh", "max"]
    : ["low", "medium", "high", "xhigh"];

  listEl.innerHTML = choices
    .map((lv) => {
      const isCur = lv === curEffort;
      const desc = EFFORT_BRIEF_DESC[lv] || "";
      return `
        <button type="button" class="effort-popover-item ${isCur ? "is-current" : ""}" data-effort-level="${lv}" role="menuitem" ${busy ? "disabled" : ""}>
          <span class="effort-popover-main">
            <span class="effort-popover-name">${lv}</span>
            <span class="effort-popover-desc">${desc}</span>
          </span>
          ${isCur ? `<span class="effort-popover-badge">✓ 현재</span>` : ""}
        </button>
      `;
    })
    .join("");
}

function bindEffortPopoverEvents() {
  if (effortPopoverBound) return;
  effortPopoverBound = true;
  const pop = $("#effort-popover");
  const listEl = $("#effort-popover-list");
  const trigger = $("#btn-effort-trigger");

  if (pop && trigger) {
    pop.addEventListener("toggle", (e) => {
      const isOpen = e.newState === "open";
      trigger.setAttribute("aria-expanded", isOpen ? "true" : "false");
      if (isOpen) positionPopoverFallback(pop, trigger, "left");
    });
  }

  if (listEl) {
    listEl.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-effort-level]");
      if (!btn) return;
      const lv = btn.dataset.effortLevel || "";
      const pane = getActiveHerdrPane();
      if (!lv || !pane) return;
      pop?.hidePopover?.();
      applyHerdrEffortChange(pane, lv, {
        trigger,
        labelEl: $("#effort-trigger-label"),
        flashKey: "single",
        showToast: showComposerToast,
      });
    });
  }
}

function syncComposerEffortBar() {
  bindEffortPopoverEvents();
  const cur = parseChannel(state.activeChannel);
  syncEffortFootUi({
    pane: cur.kind === "herdr" ? getActiveHerdrPane() : null,
    foot: $("#composer-model-foot"),
    modelNameEl: $("#composer-model-name"),
    trigger: $("#btn-effort-trigger"),
    labelEl: $("#effort-trigger-label"),
    pop: $("#effort-popover"),
    headEl: $("#effort-popover-head"),
    listEl: $("#effort-popover-list"),
  });
}

applyReadScale(loadSavedReadScale());

$("#btn-read-scale")?.addEventListener("click", () => {
  const cur = document.body.dataset.readScale === "large" ? "large" : "normal";
  applyReadScale(cur === "large" ? "normal" : "large", { persist: true, remeasure: true });
});

function copyTextFallback(text) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand("copy");
  } catch {
    // Ignore unsupported fallback
  } finally {
    ta.remove();
  }
}

document.addEventListener("click", async (e) => {
  const msgToggle = e.target.closest(".msg-collapse-toggle");
  if (msgToggle) {
    e.stopPropagation();
    const row = msgToggle.closest(".msg-row.is-agent");
    const bodyEl = row?.querySelector(":scope > .msg-doc > .msg-doc-body");
    if (!row || !bodyEl) return;
    const willExpand = bodyEl.classList.contains("is-collapsed");
    const key = row.dataset.msgCollapseKey || "";
    _rememberToggleState(_msgExpandState, key, willExpand);
    bodyEl.classList.toggle("is-collapsed", !willExpand);
    msgToggle.setAttribute("aria-expanded", String(willExpand));
    msgToggle.textContent = willExpand ? "간략히 접기" : "전체 펼치기";
    const feed = row.closest(".chat-feed, .split-chat-feed");
    feed?._updateMinimapActive?.();
    if (!willExpand && feed) {
      const fRect = feed.getBoundingClientRect();
      const rRect = row.getBoundingClientRect();
      if (rRect.top < fRect.top) {
        row.scrollIntoView({ block: "nearest" });
      }
    }
    return;
  }

  const codeToggle = e.target.closest(".md-code-toggle-btn");
  if (codeToggle) {
    e.stopPropagation();
    const wrap = codeToggle.closest(".md-code-wrap.is-collapsible");
    if (!wrap) return;
    const willExpand = wrap.classList.contains("is-collapsed");
    const stateKey = wrap.dataset.codeStateKey || "";
    _rememberToggleState(_codeExpandState, stateKey, willExpand);
    wrap.classList.toggle("is-collapsed", !willExpand);
    codeToggle.setAttribute("aria-expanded", String(willExpand));
    const lines = wrap.dataset.codeLines || "";
    codeToggle.textContent = willExpand ? `코드 접기 (${lines}줄)` : `코드 전체 보기 (${lines}줄)`;
    const feed = wrap.closest(".chat-feed, .split-chat-feed");
    feed?._updateMinimapActive?.();
    return;
  }

  const copyBtn = e.target.closest(".md-code-copy-btn");
  if (copyBtn) {
    e.stopPropagation();
    const wrap = copyBtn.closest(".md-code-wrap");
    const codeText = wrap?.querySelector("pre code")?.textContent ?? "";
    if (navigator.clipboard?.writeText) {
      try {
        await navigator.clipboard.writeText(codeText);
      } catch {
        copyTextFallback(codeText);
      }
    } else {
      copyTextFallback(codeText);
    }
    copyBtn.textContent = "복사됨";
    copyBtn.classList.add("is-copied");
    if (copyBtn._copiedTimer) clearTimeout(copyBtn._copiedTimer);
    copyBtn._copiedTimer = setTimeout(() => {
      copyBtn._copiedTimer = 0;
      copyBtn.textContent = "복사";
      copyBtn.classList.remove("is-copied");
    }, 1500);
  }
});

function renderGroupRoomsSidebar() {
  const listEl = $("#room-list");
  const countEl = $("#room-count");
  if (!listEl) return;
  const rooms = Array.isArray(state.rooms) ? state.rooms : [];
  if (countEl) countEl.textContent = String(rooms.length);
  if (!rooms.length) {
    listEl.innerHTML = `<div class="agent-subline" style="padding:4px 10px 6px;">+ 눌러서 단톡방 만들기</div>`;
    return;
  }
  const curMulti = isMultiSplitActive();
  const focusedKey = curMulti ? (state.splitSlots[state.focusedSlot] || state.activeChannel) : state.activeChannel;
  listEl.innerHTML = rooms
    .map((r) => {
      const chKey = `room:${r.id}`;
      const isSel = focusedKey === chKey;
      const st = state.roomStatuses?.[r.id];
      const badge = st?.running ? `${st.round}/${st.max_rounds}` : `${(r.members || []).length}명`;
      return `
        <div class="room-sidebar-row ${isSel ? "is-selected" : ""}">
          <button type="button" class="agent-item ${isSel ? "is-selected" : ""}" data-channel="${escapeHtml(chKey)}">
            <span class="agent-left">
              <span class="avatar-chip" style="${avatarStyle("#6366f1")}">💬</span>
              <span class="agent-text"><span class="agent-name">${escapeHtml(r.name)}</span></span>
            </span>
            <span class="agent-tag ${st?.running ? "is-warn" : ""}">${escapeHtml(badge)}</span>
          </button>
          <button type="button" class="room-gear-btn" data-edit-room-id="${escapeHtml(r.id)}" title="방 설정 · 삭제" aria-label="방 설정">⚙</button>
        </div>
      `;
    })
    .join("");
  for (const btn of listEl.querySelectorAll(".agent-item[data-channel]")) {
    btn.addEventListener("click", () => navigateToChannel(btn.dataset.channel));
  }
  for (const gBtn of listEl.querySelectorAll(".room-gear-btn[data-edit-room-id]")) {
    gBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      openGroupRoomDialog(gBtn.dataset.editRoomId);
    });
  }
}

function renderRoomMentionBar() {
  const bar = $("#room-mention-bar");
  if (!bar) return;
  const cur = parseChannel(state.activeChannel);
  if (cur.kind !== "room") {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  const room = (state.rooms || []).find((r) => r.id === cur.id);
  if (!room) {
    bar.hidden = true;
    return;
  }
  const members = Array.isArray(room.members) ? room.members : [];
  const rSt = state.roomStatuses?.[cur.id];
  const turnHtml = rSt?.running
    ? `<span class="room-turn-pill">💬 ${escapeHtml(rSt.current_speaker || "진행 중")} (${rSt.round}/${rSt.max_rounds})</span>`
    : "";
  bar.hidden = false;
  bar.innerHTML =
    `<button type="button" class="room-mention-chip" data-mention="@all">@all</button>` +
    members
      .map(
        (m) =>
          `<button type="button" class="room-mention-chip" data-mention="@${escapeHtml(m.alias || m.label)}"><span class="room-member-dot" style="background:${escapeHtml(m.color || "#6366f1")}"></span>@${escapeHtml(m.alias || m.label)}</button>`
      )
      .join("") +
    turnHtml;
  for (const chip of bar.querySelectorAll("[data-mention]")) {
    chip.addEventListener("click", () => {
      const ta = $("#prompt-input");
      if (!ta) return;
      const ins = `${chip.dataset.mention} `;
      ta.value = ta.value ? `${ta.value.trimEnd()} ${ins}` : ins;
      ta.focus({ preventScroll: true });
    });
  }
}

let editingGroupRoomId = "";

function buildAvailableRoomMembers() {
  const agentItems = (state.agents || [])
    .filter((a) => a.enabled)
    .map((a) => ({
      key: `agent:${a.id}`,
      alias: a.name.split("(")[0].trim().replace(/\s+/g, ""),
      label: a.name,
      color: a.color || "#d97757",
    }));
  const paneItems = sortHerdrPanes(state.herdrPanes || []).map((p) => {
    const { code, name } = splitHerdrLabel(p);
    return {
      key: `herdr:${p.pane_id}`,
      alias: code || name.replace(/\s+/g, ""),
      label: code ? `[${code}] ${name}` : name,
      color: "#10b981",
    };
  });
  const groups = [];
  if (agentItems.length) groups.push({ title: "에이전트 (피클 · 뮤즈)", items: agentItems });
  if (paneItems.length) groups.push({ title: "Herdr 터미널", items: paneItems });
  return groups;
}

function openGroupRoomDialog(roomId = "") {
  const dlg = $("#group-room-dialog");
  const titleEl = $("#group-room-title");
  const nameEl = $("#room-name-input");
  const topicEl = $("#room-topic-input");
  const modeEl = $("#room-mode-select");
  const roundsField = $("#room-rounds-field");
  const roundsEl = $("#room-rounds-select");
  const pickerEl = $("#room-members-picker");
  const delBtn = $("#btn-room-delete");
  if (!dlg || !pickerEl) return;

  editingGroupRoomId = roomId || "";
  const room = roomId ? (state.rooms || []).find((r) => r.id === roomId) : null;
  if (titleEl) titleEl.textContent = room ? "단톡방 설정" : "새 단톡방";
  if (nameEl) nameEl.value = room?.name || "";
  if (topicEl) topicEl.value = room?.topic || "";
  if (modeEl) modeEl.value = room?.mode || "mention";
  if (roundsEl) roundsEl.value = String(room?.max_rounds || 2);
  if (roundsField) roundsField.hidden = (modeEl?.value || "mention") !== "debate";
  if (delBtn) delBtn.hidden = !room;

  const selectedKeys = new Set((room?.members || []).map((m) => m.key));
  const groups = buildAvailableRoomMembers();
  pickerEl.innerHTML = groups
    .map(
      (g) => `
      <div class="room-member-group">
        <div class="room-member-group-title">${escapeHtml(g.title)}</div>
        <div class="room-member-group-list">
          ${g.items
            .map(
              (m) => `
            <label class="room-member-opt">
              <input type="checkbox" class="room-member-chk" value="${escapeHtml(m.key)}"
                data-alias="${escapeHtml(m.alias)}" data-label="${escapeHtml(m.label)}" data-color="${escapeHtml(m.color)}"
                ${selectedKeys.has(m.key) ? "checked" : ""}>
              <span class="room-member-dot" style="background:${escapeHtml(m.color)}"></span>
              <span>${escapeHtml(m.label)}</span>
            </label>
          `
            )
            .join("")}
        </div>
      </div>
    `
    )
    .join("");
  dlg.showModal();
}

async function clearGroupRoom(roomId) {
  if (!roomId) return;
  if (!confirm("이 단톡방의 대화 기록만 비우고 새로 시작할까요?\n(방 멤버와 설정은 유지됩니다)")) return;
  await api(`/api/rooms/${encodeURIComponent(roomId)}/clear`, { method: "POST" });
}

$("#room-mode-select")?.addEventListener("change", (e) => {
  const roundsField = $("#room-rounds-field");
  if (roundsField) roundsField.hidden = e.target.value !== "debate";
});
$("#btn-add-room")?.addEventListener("click", () => openGroupRoomDialog(""));
$("#btn-clear-room")?.addEventListener("click", () => {
  const cur = parseChannel(state.activeChannel);
  if (cur.kind === "room") clearGroupRoom(cur.id);
});
$("#btn-edit-room")?.addEventListener("click", () => {
  const cur = parseChannel(state.activeChannel);
  if (cur.kind === "room") openGroupRoomDialog(cur.id);
});
$("#btn-stop-room")?.addEventListener("click", async () => {
  const cur = parseChannel(state.activeChannel);
  if (cur.kind === "room") {
    await api(`/api/rooms/${encodeURIComponent(cur.id)}/stop`, { method: "POST" });
  }
});
$("#btn-room-cancel")?.addEventListener("click", () => $("#group-room-dialog")?.close());
$("#btn-room-delete")?.addEventListener("click", async () => {
  if (!editingGroupRoomId || !confirm("이 단톡방과 대화 기록을 삭제할까요?")) return;
  const delId = editingGroupRoomId;
  await api(`/api/rooms/${encodeURIComponent(delId)}`, { method: "DELETE" });
  $("#group-room-dialog")?.close();
  if (Array.isArray(state.splitSlots)) {
    let changed = false;
    state.splitSlots = state.splitSlots.map((s) => {
      if (s === `room:${delId}`) {
        changed = true;
        return state.herdrPanes[0] ? `herdr:${state.herdrPanes[0].pane_id}` : "all";
      }
      return s;
    });
    if (changed) {
      savePcLayoutPrefs();
      if (isMultiSplitActive()) renderMultiStage({ forceScroll: true });
    }
  }
  if (state.activeChannel === `room:${delId}`) {
    navigateToChannel("all");
  }
});
$("#group-room-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = $("#room-name-input")?.value.trim() || "";
  const topic = $("#room-topic-input")?.value.trim() || "";
  const mode = $("#room-mode-select")?.value || "mention";
  const max_rounds = Number($("#room-rounds-select")?.value || 2);
  const members = $$(".room-member-chk:checked").map((el) => ({
    key: el.value,
    alias: el.dataset.alias || "",
    label: el.dataset.label || "",
    color: el.dataset.color || "#6366f1",
  }));
  if (!members.length) {
    alert("최소 1명 이상의 봇을 선택해 주세요.");
    return;
  }
  const payload = { name, topic, mode, max_rounds, members };
  const res = editingGroupRoomId
    ? await api(`/api/rooms/${encodeURIComponent(editingGroupRoomId)}`, { method: "PATCH", body: JSON.stringify(payload) })
    : await api("/api/rooms", { method: "POST", body: JSON.stringify(payload) });
  $("#group-room-dialog")?.close();
  if (res.room?.id) {
    navigateToChannel(`room:${res.room.id}`);
  }
});

function renderPickleQrState(passkey, session) {
  const box = $("#pickle-qr-box");
  const statusEl = $("#pickle-qr-status");
  const metaEl = $("#pickle-qr-meta");
  const logoutBtn = $("#btn-pickle-qr-logout");
  if (!box || !statusEl) return;

  if (session?.connected) {
    box.innerHTML = `<div class="pickle-qr-placeholder" style="color:#10b981;font-weight:700;">✅ 피클 실시간 연결됨</div>`;
    statusEl.textContent = "연결 완료";
    statusEl.className = "pickle-qr-status is-done";
    if (metaEl) {
      metaEl.textContent = `${session.character_name || "피클"} · room ${session.room_id || "-"}`;
      metaEl.hidden = false;
    }
    if (logoutBtn) logoutBtn.hidden = false;
    return;
  }

  if (logoutBtn) logoutBtn.hidden = true;
  if (metaEl) metaEl.hidden = true;

  if (passkey?.qr_svg) {
    box.innerHTML = passkey.qr_svg;
  } else {
    box.innerHTML = `<span class="pickle-qr-placeholder">${escapeHtml(passkey?.message || "QR 발급 버튼을 눌러 주세요")}</span>`;
  }
  statusEl.textContent = passkey?.message || "대기 중";
  statusEl.className = `pickle-qr-status ${passkey?.status === "error" ? "is-error" : passkey?.status === "done" ? "is-done" : ""}`;
}

async function openPickleQrDialog(agentId) {
  state.pickleQrAgentId = agentId;
  const dlg = $("#pickle-qr-dialog");
  const titleEl = $("#pickle-qr-title");
  const ag = state.agents.find((a) => a.id === agentId);
  if (titleEl) titleEl.textContent = `${ag?.name || agentId} · 피클 패스키 QR`;
  dlg?.showModal();
  const res = await api(`/api/pickle/${encodeURIComponent(agentId)}/status`);
  renderPickleQrState(res.passkey, res.session);
}

$("#btn-pickle-qr")?.addEventListener("click", () => {
  const cur = parseChannel(state.activeChannel);
  if (cur.kind === "agent") openPickleQrDialog(cur.id);
});
$("#btn-pickle-qr-start")?.addEventListener("click", async () => {
  if (!state.pickleQrAgentId) return;
  const res = await api(`/api/pickle/${encodeURIComponent(state.pickleQrAgentId)}/passkey/start`, { method: "POST" });
  renderPickleQrState(res.passkey, res.session);
});
$("#btn-pickle-qr-logout")?.addEventListener("click", async () => {
  if (!state.pickleQrAgentId || !confirm("이 에이전트의 피클 연결을 해제할까요?")) return;
  const res = await api(`/api/pickle/${encodeURIComponent(state.pickleQrAgentId)}/logout`, { method: "POST" });
  renderPickleQrState(null, res.session);
});
$("#btn-pickle-qr-close")?.addEventListener("click", () => $("#pickle-qr-dialog")?.close());

// ── 내장 초경량 HTML5 Canvas 그림판 모달 (스케치 + 사진 위 덧그리기) ──
(function initSketchModal() {
  const triggerBtn = $("#btn-sketch");
  const dlg = $("#sketch-dialog");
  const canvasWrap = $("#sketch-canvas-wrap");
  const bgCanvas = $("#sketch-bg-canvas");
  const drawCanvas = $("#sketch-draw-canvas");
  const previewCanvas = $("#sketch-preview-canvas");
  const bgInput = $("#sketch-bg-input");
  const bgBtn = $("#btn-sketch-bg");
  const bgClearBtn = $("#btn-sketch-bg-clear");
  const cancelBtn = $("#btn-sketch-cancel");
  const attachBtn = $("#btn-sketch-attach");
  const undoBtn = $("#btn-sketch-undo");
  const clearBtn = $("#btn-sketch-clear");
  const toastEl = $("#sketch-toast");
  if (!triggerBtn || !dlg || !canvasWrap || !bgCanvas || !drawCanvas || !previewCanvas) return;

  const bgCtx = bgCanvas.getContext("2d");
  const drawCtx = drawCanvas.getContext("2d", { willReadFrequently: true });
  const previewCtx = previewCanvas.getContext("2d");
  if (!bgCtx || !drawCtx || !previewCtx) return;

  const toolBtns = $$("[data-sketch-tool]");
  const colorBtns = $$("[data-sketch-color]");
  const widthBtns = $$("[data-sketch-width]");

  const MAX_UNDO = 30;
  const DEFAULT_COLOR = "#e11d48";
  const DEFAULT_WIDTH = 5;

  let tool = "pen";
  let lastDrawTool = "pen";
  let color = DEFAULT_COLOR;
  let strokeWidth = DEFAULT_WIDTH;
  let bgImage = null;
  let bgObjectUrl = "";
  let undoStack = [];
  let logicalW = 0;
  let logicalH = 0;
  let dpr = 1;
  let activePointerId = null;
  let startPt = null;
  let lastPt = null;
  let midPt = null;
  let toastTimer = null;
  let exporting = false;
  let targetSlotIdx = null;

  function showSketchToast(text, kind = "info", durationMs = 2800) {
    if (!toastEl) return;
    if (toastTimer) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
    toastEl.textContent = String(text || "");
    toastEl.className = `sketch-toast${kind === "error" ? " is-error" : ""}`;
    toastEl.hidden = !text;
    if (text && durationMs > 0) {
      toastTimer = setTimeout(() => {
        toastEl.hidden = true;
        toastTimer = null;
      }, durationMs);
    }
  }

  function clearBgObjectUrl() {
    if (bgObjectUrl) {
      URL.revokeObjectURL(bgObjectUrl);
      bgObjectUrl = "";
    }
  }

  function captureCanvas(src) {
    const snap = document.createElement("canvas");
    snap.width = src.width;
    snap.height = src.height;
    const ctx = snap.getContext("2d");
    if (ctx && src.width > 0 && src.height > 0) {
      ctx.drawImage(src, 0, 0);
    }
    return snap;
  }

  function releaseSnapshot(snap) {
    if (snap) {
      snap.width = 0;
      snap.height = 0;
    }
  }

  function canvasHasInk(canvas) {
    if (!canvas.width || !canvas.height) return false;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return false;
    const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    for (let i = 3; i < data.length; i += 4) {
      if (data[i] !== 0) return true;
    }
    return false;
  }

  function setCtxTransform(ctx) {
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  function clearPreview() {
    if (!previewCanvas.width || !previewCanvas.height) return;
    previewCtx.save();
    previewCtx.setTransform(1, 0, 0, 1, 0, 0);
    previewCtx.clearRect(0, 0, previewCanvas.width, previewCanvas.height);
    previewCtx.restore();
  }

  function clearDrawLayer() {
    if (!drawCanvas.width || !drawCanvas.height) return;
    drawCtx.save();
    drawCtx.setTransform(1, 0, 0, 1, 0, 0);
    drawCtx.clearRect(0, 0, drawCanvas.width, drawCanvas.height);
    drawCtx.restore();
  }

  function renderBgCanvas() {
    if (!bgCanvas.width || !bgCanvas.height) return;
    bgCtx.save();
    bgCtx.setTransform(1, 0, 0, 1, 0, 0);
    bgCtx.fillStyle = "#ffffff";
    bgCtx.fillRect(0, 0, bgCanvas.width, bgCanvas.height);
    if (bgImage && bgImage.naturalWidth > 0 && bgImage.naturalHeight > 0) {
      bgCtx.imageSmoothingEnabled = true;
      bgCtx.imageSmoothingQuality = "high";
      const scale = Math.min(bgCanvas.width / bgImage.naturalWidth, bgCanvas.height / bgImage.naturalHeight);
      const w = bgImage.naturalWidth * scale;
      const h = bgImage.naturalHeight * scale;
      const x = (bgCanvas.width - w) / 2;
      const y = (bgCanvas.height - h) / 2;
      bgCtx.drawImage(bgImage, x, y, w, h);
    }
    bgCtx.restore();
  }

  function syncToolbarUi() {
    for (const btn of toolBtns) {
      const active = btn.dataset.sketchTool === tool;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", String(active));
    }
    for (const btn of colorBtns) {
      const active = btn.dataset.sketchColor === color;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", String(active));
    }
    for (const btn of widthBtns) {
      const active = Number(btn.dataset.sketchWidth) === strokeWidth;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-pressed", String(active));
    }
  }

  function syncActionButtons() {
    if (undoBtn) undoBtn.disabled = undoStack.length === 0;
    if (clearBtn) clearBtn.disabled = !canvasHasInk(drawCanvas);
    if (bgClearBtn) bgClearBtn.hidden = !bgImage;
  }

  function pushUndoSnapshot() {
    if (!drawCanvas.width || !drawCanvas.height) return;
    undoStack.push(captureCanvas(drawCanvas));
    while (undoStack.length > MAX_UNDO) {
      releaseSnapshot(undoStack.shift());
    }
    syncActionButtons();
  }

  function undoSketch() {
    if (!undoStack.length || !drawCanvas.width || !drawCanvas.height) return;
    const snap = undoStack.pop();
    drawCtx.save();
    drawCtx.setTransform(1, 0, 0, 1, 0, 0);
    drawCtx.clearRect(0, 0, drawCanvas.width, drawCanvas.height);
    if (snap && snap.width > 0 && snap.height > 0) {
      drawCtx.imageSmoothingEnabled = true;
      drawCtx.imageSmoothingQuality = "high";
      drawCtx.drawImage(snap, 0, 0, drawCanvas.width, drawCanvas.height);
    }
    drawCtx.restore();
    releaseSnapshot(snap);
    clearPreview();
    syncActionButtons();
  }

  function resizeCanvases({ force = false } = {}) {
    if (!dlg.open) return;
    const rect = drawCanvas.getBoundingClientRect();
    const nextW = Math.max(1, Math.round(rect.width || canvasWrap.clientWidth));
    const nextH = Math.max(1, Math.round(rect.height || canvasWrap.clientHeight));
    const nextDpr = Math.min(window.devicePixelRatio || 1, 2);
    const nextPxW = Math.max(1, Math.round(nextW * nextDpr));
    const nextPxH = Math.max(1, Math.round(nextH * nextDpr));
    if (
      !force
      && drawCanvas.width === nextPxW
      && drawCanvas.height === nextPxH
      && dpr === nextDpr
      && logicalW === nextW
      && logicalH === nextH
    ) {
      return;
    }

    let prevDrawSnap = null;
    if (drawCanvas.width > 0 && drawCanvas.height > 0 && canvasHasInk(drawCanvas)) {
      prevDrawSnap = captureCanvas(drawCanvas);
    }

    logicalW = nextW;
    logicalH = nextH;
    dpr = nextDpr;
    for (const c of [bgCanvas, drawCanvas, previewCanvas]) {
      c.width = nextPxW;
      c.height = nextPxH;
    }
    setCtxTransform(drawCtx);
    setCtxTransform(previewCtx);
    renderBgCanvas();

    if (prevDrawSnap) {
      drawCtx.save();
      drawCtx.setTransform(1, 0, 0, 1, 0, 0);
      drawCtx.imageSmoothingEnabled = true;
      drawCtx.imageSmoothingQuality = "high";
      drawCtx.drawImage(prevDrawSnap, 0, 0, nextPxW, nextPxH);
      drawCtx.restore();
      releaseSnapshot(prevDrawSnap);
    }
    syncActionButtons();
  }

  function resetSketchState() {
    while (undoStack.length) {
      releaseSnapshot(undoStack.pop());
    }
    bgImage = null;
    clearBgObjectUrl();
    activePointerId = null;
    startPt = null;
    lastPt = null;
    midPt = null;
    tool = "pen";
    lastDrawTool = "pen";
    color = DEFAULT_COLOR;
    strokeWidth = DEFAULT_WIDTH;
    targetSlotIdx = null;
    clearPreview();
    clearDrawLayer();
    renderBgCanvas();
    showSketchToast("");
    syncToolbarUi();
    syncActionButtons();
  }

  function getCanvasPoint(e) {
    const rect = drawCanvas.getBoundingClientRect();
    const w = rect.width || logicalW || 1;
    const h = rect.height || logicalH || 1;
    return {
      x: ((e.clientX - rect.left) / w) * logicalW,
      y: ((e.clientY - rect.top) / h) * logicalH,
    };
  }

  function effectiveWidth(activeTool, width) {
    return activeTool === "eraser" ? Math.max(width * 2.5, 10) : width;
  }

  function applyFreehandStyle(ctx, activeTool, strokeColor, width) {
    const w = effectiveWidth(activeTool, width);
    if (activeTool === "eraser") {
      ctx.globalCompositeOperation = "destination-out";
      ctx.strokeStyle = "rgba(0,0,0,1)";
      ctx.fillStyle = "rgba(0,0,0,1)";
    } else {
      ctx.globalCompositeOperation = "source-over";
      ctx.strokeStyle = strokeColor;
      ctx.fillStyle = strokeColor;
    }
    ctx.lineWidth = w;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    return w;
  }

  function drawArrowShape(ctx, x1, y1, x2, y2, strokeColor, width) {
    const dist = Math.hypot(x2 - x1, y2 - y1);
    if (dist < 2) return false;
    const angle = Math.atan2(y2 - y1, x2 - x1);
    const headLen = Math.min(Math.max(12, width * 3.2), dist * 0.65);
    const spread = Math.PI / 6;

    ctx.save();
    ctx.globalCompositeOperation = "source-over";
    ctx.strokeStyle = strokeColor;
    ctx.lineWidth = width;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.beginPath();
    ctx.moveTo(x1, y1);
    ctx.lineTo(x2, y2);
    ctx.moveTo(x2 - headLen * Math.cos(angle - spread), y2 - headLen * Math.sin(angle - spread));
    ctx.lineTo(x2, y2);
    ctx.lineTo(x2 - headLen * Math.cos(angle + spread), y2 - headLen * Math.sin(angle + spread));
    ctx.stroke();
    ctx.restore();
    return true;
  }

  function drawRectShape(ctx, x1, y1, x2, y2, strokeColor, width) {
    const w = Math.abs(x2 - x1);
    const h = Math.abs(y2 - y1);
    if (Math.hypot(w, h) < 2) return false;
    ctx.save();
    ctx.globalCompositeOperation = "source-over";
    ctx.strokeStyle = strokeColor;
    ctx.lineWidth = width;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.strokeRect(Math.min(x1, x2), Math.min(y1, y2), w, h);
    ctx.restore();
    return true;
  }

  function drawShapePreview(pt) {
    clearPreview();
    if (!startPt) return;
    if (tool === "arrow") {
      drawArrowShape(previewCtx, startPt.x, startPt.y, pt.x, pt.y, color, strokeWidth);
    } else if (tool === "rect") {
      drawRectShape(previewCtx, startPt.x, startPt.y, pt.x, pt.y, color, strokeWidth);
    }
  }

  function loadBackgroundFromFile(file, { sourceLabel = "사진" } = {}) {
    if (!file) return;
    if (file.type && !file.type.startsWith("image/")) {
      showSketchToast("이미지 파일만 불러올 수 있어요.", "error");
      return;
    }
    const nextUrl = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      clearBgObjectUrl();
      bgObjectUrl = nextUrl;
      bgImage = img;
      renderBgCanvas();
      syncActionButtons();
      showSketchToast(`${sourceLabel}을 배경으로 불러왔어요.`);
    };
    img.onerror = () => {
      URL.revokeObjectURL(nextUrl);
      showSketchToast("이미지를 불러오지 못했어요.", "error");
    };
    img.src = nextUrl;
  }

  drawCanvas.addEventListener("pointerdown", (e) => {
    if (e.pointerType === "mouse" && e.button !== 0) return;
    if (activePointerId !== null) return;
    e.preventDefault();
    if (!logicalW || !logicalH) resizeCanvases({ force: true });

    activePointerId = e.pointerId;
    try {
      drawCanvas.setPointerCapture(e.pointerId);
    } catch {}

    const pt = getCanvasPoint(e);
    startPt = pt;
    lastPt = pt;
    midPt = pt;

    if (tool === "pen" || tool === "eraser") {
      pushUndoSnapshot();
      drawCtx.save();
      const w = applyFreehandStyle(drawCtx, tool, color, strokeWidth);
      drawCtx.beginPath();
      drawCtx.arc(pt.x, pt.y, w / 2, 0, Math.PI * 2);
      drawCtx.fill();
      drawCtx.restore();
    }
  });

  drawCanvas.addEventListener("pointermove", (e) => {
    if (activePointerId !== e.pointerId) return;
    e.preventDefault();
    const pt = getCanvasPoint(e);

    if (tool === "pen" || tool === "eraser") {
      const nextMid = { x: (lastPt.x + pt.x) / 2, y: (lastPt.y + pt.y) / 2 };
      drawCtx.save();
      applyFreehandStyle(drawCtx, tool, color, strokeWidth);
      drawCtx.beginPath();
      drawCtx.moveTo(midPt.x, midPt.y);
      drawCtx.quadraticCurveTo(lastPt.x, lastPt.y, nextMid.x, nextMid.y);
      drawCtx.stroke();
      drawCtx.restore();
      lastPt = pt;
      midPt = nextMid;
    } else if (tool === "arrow" || tool === "rect") {
      drawShapePreview(pt);
      lastPt = pt;
    }
  });

  function finishPointerStroke(e, cancelled = false) {
    if (activePointerId !== e.pointerId) return;
    try {
      if (drawCanvas.hasPointerCapture?.(e.pointerId)) {
        drawCanvas.releasePointerCapture(e.pointerId);
      }
    } catch {}
    const pt = getCanvasPoint(e);
    if (!cancelled) {
      if (tool === "pen" || tool === "eraser") {
        drawCtx.save();
        applyFreehandStyle(drawCtx, tool, color, strokeWidth);
        drawCtx.beginPath();
        drawCtx.moveTo(midPt.x, midPt.y);
        drawCtx.lineTo(pt.x, pt.y);
        drawCtx.stroke();
        drawCtx.restore();
      } else if (tool === "arrow" && startPt) {
        clearPreview();
        if (Math.hypot(pt.x - startPt.x, pt.y - startPt.y) >= 2) {
          pushUndoSnapshot();
          drawArrowShape(drawCtx, startPt.x, startPt.y, pt.x, pt.y, color, strokeWidth);
        }
      } else if (tool === "rect" && startPt) {
        clearPreview();
        if (Math.hypot(pt.x - startPt.x, pt.y - startPt.y) >= 2) {
          pushUndoSnapshot();
          drawRectShape(drawCtx, startPt.x, startPt.y, pt.x, pt.y, color, strokeWidth);
        }
      }
    } else {
      clearPreview();
    }

    activePointerId = null;
    startPt = null;
    lastPt = null;
    midPt = null;
    syncActionButtons();
  }

  drawCanvas.addEventListener("pointerup", (e) => finishPointerStroke(e, false));
  drawCanvas.addEventListener("pointercancel", (e) => finishPointerStroke(e, true));

  for (const btn of toolBtns) {
    btn.addEventListener("click", () => {
      const nextTool = btn.dataset.sketchTool || "pen";
      tool = nextTool;
      if (nextTool !== "eraser") lastDrawTool = nextTool;
      syncToolbarUi();
    });
  }

  for (const btn of colorBtns) {
    btn.addEventListener("click", () => {
      color = btn.dataset.sketchColor || DEFAULT_COLOR;
      if (tool === "eraser") tool = lastDrawTool;
      syncToolbarUi();
    });
  }

  for (const btn of widthBtns) {
    btn.addEventListener("click", () => {
      const w = Number(btn.dataset.sketchWidth);
      if (w > 0) strokeWidth = w;
      syncToolbarUi();
    });
  }

  undoBtn?.addEventListener("click", () => undoSketch());

  clearBtn?.addEventListener("click", () => {
    if (!canvasHasInk(drawCanvas)) return;
    pushUndoSnapshot();
    clearPreview();
    clearDrawLayer();
    syncActionButtons();
  });

  bgBtn?.addEventListener("click", () => bgInput?.click());
  bgInput?.addEventListener("change", () => {
    const file = bgInput.files?.[0];
    bgInput.value = "";
    if (file) loadBackgroundFromFile(file, { sourceLabel: "사진" });
  });

  bgClearBtn?.addEventListener("click", () => {
    if (!bgImage) return;
    bgImage = null;
    clearBgObjectUrl();
    renderBgCanvas();
    syncActionButtons();
    showSketchToast("배경 사진만 지웠어요.");
  });

  _openSketchModalImpl = (slotIdx = null) => {
    resetSketchState();
    targetSlotIdx = Number.isInteger(slotIdx) ? slotIdx : null;
    safeShowModal(dlg);
    resizeCanvases({ force: true });
  };

  triggerBtn.addEventListener("click", () => openSketchModalForSlot(null));

  cancelBtn?.addEventListener("click", () => dlg.close());

  dlg.addEventListener("close", () => {
    resetSketchState();
  });

  attachBtn?.addEventListener("click", async () => {
    if (exporting) return;
    const hasInk = canvasHasInk(drawCanvas);
    const hasBg = Boolean(bgImage);
    if (!hasInk && !hasBg) {
      showSketchToast("먼저 그림을 그리거나 사진을 불러와 줘", "error");
      return;
    }

    exporting = true;
    attachBtn.disabled = true;
    try {
      const out = document.createElement("canvas");
      out.width = Math.max(1, drawCanvas.width);
      out.height = Math.max(1, drawCanvas.height);
      const outCtx = out.getContext("2d");
      outCtx.fillStyle = "#ffffff";
      outCtx.fillRect(0, 0, out.width, out.height);
      if (hasBg && bgCanvas.width > 0 && bgCanvas.height > 0) {
        outCtx.drawImage(bgCanvas, 0, 0, out.width, out.height);
      }
      if (drawCanvas.width > 0 && drawCanvas.height > 0) {
        outCtx.drawImage(drawCanvas, 0, 0, out.width, out.height);
      }
      const blob = await new Promise((resolve) => out.toBlob(resolve, "image/png"));
      releaseSnapshot(out);
      if (!blob) {
        showSketchToast("PNG 이미지 생성에 실패했어요.", "error");
        return;
      }

      const now = new Date();
      const pad = (n) => String(n).padStart(2, "0");
      const fname = `sketch_${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}.png`;
      const file = new File([blob], fname, { type: "image/png" });
      const slotIdx = targetSlotIdx;
      const uploadPromise = Number.isInteger(slotIdx)
        ? uploadSplitFiles(slotIdx, [file])
        : uploadFiles([file]);
      dlg.close();
      uploadPromise.catch((err) => {
        if (Number.isInteger(slotIdx)) {
          showSplitComposerToast(slotIdx, `스케치 업로드 실패: ${err.message}`, "error", 5000);
        } else {
          showComposerToast(`스케치 업로드 실패: ${err.message}`, "error", 5000);
        }
      });
    } finally {
      exporting = false;
      attachBtn.disabled = false;
    }
  });

  dlg.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key.toLowerCase() === "z") {
      e.preventDefault();
      undoSketch();
    }
  });

  document.addEventListener("paste", (e) => {
    if (!dlg.open) return;
    const files = [...(e.clipboardData?.files || [])];
    let imgFile = files.find((f) => (f.type || "").startsWith("image/")) || null;
    if (!imgFile && e.clipboardData?.items) {
      for (const item of e.clipboardData.items) {
        if (item.kind === "file" && (item.type || "").startsWith("image/")) {
          imgFile = item.getAsFile();
          if (imgFile) break;
        }
      }
    }
    if (!imgFile) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    loadBackgroundFromFile(imgFile, { sourceLabel: "클립보드 이미지" });
  });

  if (typeof ResizeObserver !== "undefined") {
    const ro = new ResizeObserver(() => {
      if (dlg.open) resizeCanvases();
    });
    ro.observe(canvasWrap);
  }
  window.addEventListener("resize", () => {
    if (dlg.open) resizeCanvases();
  });
})();
