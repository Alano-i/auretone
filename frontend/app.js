/**
 * Auretone Apple Music-style WebUI SPA controller.
 */

import { DETAIL_VIEWS, NavTrail, viewLabel } from "/static/nav.js?v=0.8.7";
import { AuretonePlayer, fmtDurationMs } from "/static/player.js?v=0.8.7";

const state = {
  user: null,
  view: "home",
  viewParam: null,
  favorites: new Set(),
  settings: {},
  health: null,
  jobsTimer: null,
  activeJobsCount: 0,
  libSearchOpen: false,
  libSearchQuery: "",
  mobileLibSearchBridge: null,
  beforeLeaveView: null,
  onSameViewParam: null,
};

function bindTablistArrows(tablist) {
  if (!tablist) return;
  tablist.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
    if (tabs.length < 2) return;
    const curIdx = tabs.indexOf(document.activeElement);
    if (curIdx < 0) return;
    e.preventDefault();
    const nextIdx = (curIdx + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
    tabs[nextIdx].focus();
    tabs[nextIdx].click();
  });
}

let activeActionMenu = null;

function closeActionMenu({ returnFocus = false } = {}) {
  if (!activeActionMenu) return;
  const { el, trigger, onDocDown, onDocKey, onScroll, onResize } = activeActionMenu;
  activeActionMenu = null;
  document.removeEventListener("pointerdown", onDocDown, true);
  document.removeEventListener("keydown", onDocKey, true);
  window.removeEventListener("scroll", onScroll, true);
  window.removeEventListener("resize", onResize);
  const canvas = $("mainCanvas");
  if (canvas) canvas.removeEventListener("scroll", onScroll);
  el.remove();
  if (trigger) {
    trigger.setAttribute("aria-expanded", "false");
    trigger.classList.remove("is-open");
    if (returnFocus && trigger.isConnected) trigger.focus();
  }
}

function openActionMenu(trigger, items, { align = "right", ariaLabel = "更多操作" } = {}) {
  if (!trigger) return;
  if (activeActionMenu && activeActionMenu.trigger === trigger) {
    closeActionMenu({ returnFocus: true });
    return;
  }
  closeActionMenu();

  const el = document.createElement("div");
  el.className = "action-menu";
  el.setAttribute("role", "menu");
  el.setAttribute("aria-label", ariaLabel);
  el.style.visibility = "hidden";
  el.style.top = "0px";
  el.style.left = "0px";

  items.forEach((item) => {
    if (!item) return;
    if (item.type === "divider") {
      const hr = document.createElement("hr");
      hr.className = "action-menu-sep";
      hr.setAttribute("role", "separator");
      el.appendChild(hr);
      return;
    }
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `action-menu-item${item.danger ? " danger" : ""}`;
    if (item.disabled) btn.disabled = true;
    if (item.type === "checkbox") {
      btn.setAttribute("role", "menuitemcheckbox");
      btn.setAttribute("aria-checked", item.checked ? "true" : "false");
      btn.innerHTML = `<span>${esc(item.label)}</span><span class="action-menu-check" aria-hidden="true">${item.checked ? "✓" : ""}</span>`;
    } else {
      btn.setAttribute("role", "menuitem");
      btn.innerHTML = `<span>${esc(item.label)}</span>`;
    }
    if (item.actionId) btn.dataset.menuAction = item.actionId;
    btn.addEventListener("click", () => {
      closeActionMenu({ returnFocus: false });
      if (item.onSelect) item.onSelect();
    });
    el.appendChild(btn);
  });

  document.body.appendChild(el);

  const safeTop = 8;
  let safeBottom = window.innerHeight - 8;
  for (const sel of [".player-bar", ".m-mini-player", ".mobile-tabbar-wrap"]) {
    const chrome = document.querySelector(sel);
    if (!chrome || chrome.classList.contains("hidden")) continue;
    const cs = getComputedStyle(chrome);
    if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") continue;
    const r = chrome.getBoundingClientRect();
    if (r.height > 0 && r.top > safeTop && r.top < safeBottom) {
      safeBottom = Math.min(safeBottom, r.top - 8);
    }
  }
  const maxH = Math.max(120, safeBottom - safeTop);
  el.style.maxHeight = `${Math.floor(maxH)}px`;

  const triggerRect = trigger.getBoundingClientRect();
  const menuW = el.offsetWidth;
  const menuH = Math.min(el.scrollHeight, maxH);
  let left = align === "left" ? triggerRect.left : triggerRect.right - menuW;
  left = Math.max(8, Math.min(left, window.innerWidth - menuW - 8));
  let top = triggerRect.bottom + 6;
  if (top + menuH > safeBottom) {
    top = triggerRect.top - menuH - 6;
  }
  top = Math.max(safeTop, Math.min(top, safeBottom - menuH));

  el.style.left = `${Math.round(left)}px`;
  el.style.top = `${Math.round(top)}px`;
  el.style.visibility = "";

  trigger.setAttribute("aria-expanded", "true");
  trigger.classList.add("is-open");

  const enabledItems = () => Array.from(el.querySelectorAll('[role="menuitem"]:not(:disabled), [role="menuitemcheckbox"]:not(:disabled)'));
  const onDocDown = (e) => {
    if (!el.contains(e.target) && !trigger.contains(e.target)) {
      closeActionMenu({ returnFocus: false });
    }
  };
  const onDocKey = (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      closeActionMenu({ returnFocus: true });
      return;
    }
    if (e.key === "Tab") {
      closeActionMenu({ returnFocus: false });
      return;
    }
    const list = enabledItems();
    if (!list.length) return;
    const cur = list.indexOf(document.activeElement);
    if (e.key === "ArrowDown") {
      e.preventDefault();
      list[(cur + 1 + list.length) % list.length].focus();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      list[(cur - 1 + list.length) % list.length].focus();
    } else if (e.key === "Home") {
      e.preventDefault();
      list[0].focus();
    } else if (e.key === "End") {
      e.preventDefault();
      list[list.length - 1].focus();
    }
  };
  const onScroll = (e) => {
    if (e.target instanceof Node && el.contains(e.target)) return; // a long menu scrolls inside itself
    closeActionMenu({ returnFocus: false });
  };
  const onResize = () => closeActionMenu({ returnFocus: false });

  document.addEventListener("pointerdown", onDocDown, true);
  document.addEventListener("keydown", onDocKey, true);
  window.addEventListener("scroll", onScroll, true);
  window.addEventListener("resize", onResize);
  const canvas = $("mainCanvas");
  if (canvas) canvas.addEventListener("scroll", onScroll, { passive: true });

  activeActionMenu = { el, trigger, onDocDown, onDocKey, onScroll, onResize };
  const first = enabledItems()[0];
  if (first) first.focus();
}

const MOBILE_ICONS = {
  home: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 10.5 12 3l9 7.5"/><path d="M5 9.5V19a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V9.5"/></svg>',
  library: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="4" height="16" rx="1"/><rect x="10" y="4" width="4" height="16" rx="1"/><path d="m17 4 4 16"/></svg>',
  discover: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><polygon points="16.24 7.76 14.12 14.12 7.76 16.24 9.88 9.88 16.24 7.76"/></svg>',
  subs: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg>',
  more: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="2"/><rect x="14" y="3" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/></svg>',
  user: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="8" r="4"/><path d="M5 20a7 7 0 0 1 14 0"/></svg>',
  search: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>',
  audit: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>',
  jobs: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>',
  apple: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>',
  sliders: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg>',
  theme: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>',
  scan: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-6.22-8.56"/><polyline points="21 3 21 9 15 9"/></svg>',
  close: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg>',
  clearFill: '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20Zm3.54 12.12a1 1 0 0 1-1.42 1.42L12 13.41l-2.12 2.13a1 1 0 0 1-1.42-1.42L10.59 12 8.46 9.88a1 1 0 0 1 1.42-1.42L12 10.59l2.12-2.13a1 1 0 0 1 1.42 1.42L13.41 12l2.13 2.12Z"/></svg>',
  chevronRight: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="m9 18 6-6-6-6"/></svg>',
};

const LIBRARY_VIEWS = new Set(["albums", "artists", "tracks", "favorites"]);
const PWA_RESTORABLE_VIEWS = new Set(["home", "albums", "artists", "tracks", "favorites", "discover", "subscriptions", "more"]);
const PWA_VIEW_STORAGE_KEY = "auretone_pwa_view";
const navTrail = new NavTrail();
const viewScrollPositions = new Map(); // of the main pages, taken when they are left
let renderSeq = 0;
let viewReady = false; // false while a page is loading, when its scroll position means nothing

function isMobileViewport() {
  return typeof window !== "undefined" && typeof window.matchMedia === "function"
    ? window.matchMedia("(max-width: 860px)").matches
    : false;
}

function isStandalonePwa() {
  if (typeof window === "undefined") return false;
  return Boolean(
    (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches)
    || window.navigator.standalone
  );
}

function rememberPwaView(view) {
  if (!isStandalonePwa() || !PWA_RESTORABLE_VIEWS.has(view)) return;
  try { localStorage.setItem(PWA_VIEW_STORAGE_KEY, view); } catch (_) {}
}

function resolveInitialView() {
  if (!isStandalonePwa()) return "home";
  try {
    const saved = localStorage.getItem(PWA_VIEW_STORAGE_KEY) || "";
    if (!PWA_RESTORABLE_VIEWS.has(saved)) return "home";
    if (saved === "subscriptions" && !isAdminUser()) return "home";
    if (saved === "discover" && !canOndemand()) return "home";
    return saved;
  } catch (_) {
    return "home";
  }
}

/**
 * PodSuite-dev dual-edge spring SegmentedTabs physics (LEAD [620, 40], TRAIL [170, 19]).
 * Drives --seg-left and --seg-right without triggering DOM layout reflows.
 */
const _segSprings = new WeakMap();
function bindSegmentedSprings(container, activeIdx) {
  if (!container) return;
  const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  let rec = _segSprings.get(container);
  if (!rec || reduced) {
    if (rec && rec.raf) cancelAnimationFrame(rec.raf);
    rec = {
      left: { x: activeIdx, v: 0, target: activeIdx, k: 620, c: 40 },
      right: { x: activeIdx + 1, v: 0, target: activeIdx + 1, k: 170, c: 19 },
      lastIdx: activeIdx,
      raf: 0,
    };
    _segSprings.set(container, rec);
    container.style.setProperty("--seg-left", String(activeIdx));
    container.style.setProperty("--seg-right", String(activeIdx + 1));
    return;
  }
  if (rec.lastIdx === activeIdx) return;
  const forward = activeIdx > rec.lastIdx;
  rec.lastIdx = activeIdx;
  if (forward) {
    rec.right.k = 620; rec.right.c = 40;
    rec.left.k = 170; rec.left.c = 19;
  } else {
    rec.left.k = 620; rec.left.c = 40;
    rec.right.k = 170; rec.right.c = 19;
  }
  rec.left.target = activeIdx;
  rec.right.target = activeIdx + 1;

  if (rec.raf) cancelAnimationFrame(rec.raf);
  let lastTs = performance.now();
  const tick = (now) => {
    const dt = Math.min(Math.max(0, now - lastTs) / 1000, 1 / 30) / 4;
    lastTs = now;
    for (let step = 0; step < 4; step += 1) {
      rec.left.v += (-rec.left.k * (rec.left.x - rec.left.target) - rec.left.c * rec.left.v) * dt;
      rec.left.x += rec.left.v * dt;
      rec.right.v += (-rec.right.k * (rec.right.x - rec.right.target) - rec.right.c * rec.right.v) * dt;
      rec.right.x += rec.right.v * dt;
    }
    container.style.setProperty("--seg-left", rec.left.x.toFixed(4));
    container.style.setProperty("--seg-right", Math.max(rec.left.x + 0.12, rec.right.x).toFixed(4));
    const settledL = Math.abs(rec.left.x - rec.left.target) < 0.002 && Math.abs(rec.left.v) < 0.02;
    const settledR = Math.abs(rec.right.x - rec.right.target) < 0.002 && Math.abs(rec.right.v) < 0.02;
    if (settledL && settledR) {
      rec.left.x = rec.left.target; rec.left.v = 0;
      rec.right.x = rec.right.target; rec.right.v = 0;
      rec.raf = 0;
      container.style.setProperty("--seg-left", String(rec.left.x));
      container.style.setProperty("--seg-right", String(rec.right.x));
      return;
    }
    rec.raf = requestAnimationFrame(tick);
  };
  rec.raf = requestAnimationFrame(tick);
}

/**
 * PodSuite-dev visualViewport keyboard detector: hides bottom floating chrome when soft keyboard
 * shrinks the viewport by >= 100px while ignoring pinch-zoom (>1.05) and overscroll bounce.
 */
function installMobileKeyboardGuard() {
  const vv = typeof window !== "undefined" ? window.visualViewport : null;
  if (!vv) return;
  const update = () => {
    const layoutH = window.innerHeight || document.documentElement.clientHeight || 0;
    const scale = Number.isFinite(vv.scale) && vv.scale > 0 ? vv.scale : 1;
    const visibleH = vv.height * scale;
    const diff = Math.max(0, layoutH - visibleH);
    const keyboardOpen = isMobileViewport() && scale <= 1.05 && diff >= 100;
    document.documentElement.classList.toggle("mobile-keyboard-open", keyboardOpen);
  };
  vv.addEventListener("resize", update);
  vv.addEventListener("scroll", update);
  window.addEventListener("focusout", () => setTimeout(update, 80));
}

function $(id) { return document.getElementById(id); }

function esc(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function fmtBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(2)} GB`;
}

function toast(text, kind = "ok") {
  const stack = $("toastStack");
  const node = document.createElement("div");
  node.className = `toast ${kind}`;
  node.textContent = text;
  stack.appendChild(node);
  setTimeout(() => node.remove(), 3600);
}

async function apiFetch(url, opts = {}) {
  const o = { credentials: "same-origin", headers: { Accept: "application/json" }, ...opts };
  if (o.body && typeof o.body === "object") {
    o.headers["Content-Type"] = "application/json";
    o.body = JSON.stringify(o.body);
  }
  const resp = await fetch(url, o);
  let data = {};
  try { data = await resp.json(); } catch (_) { data = {}; }
  if (!resp.ok || data.ok === false) {
    const errCode = data.error && data.error.code;
    if (resp.status === 401 && !url.startsWith("/api/auth/") && errCode !== "invalid_credentials") {
      showAuthGate(false);
    }
    const msg = (data.error && data.error.message) || data.detail || data.message || `HTTP ${resp.status}`;
    const err = new Error(msg);
    err.status = resp.status;
    throw err;
  }
  return data;
}

const player = new AuretonePlayer({
  apiFetch,
  isFavorite: (id) => state.favorites.has(id),
  onToggleFavorite: (id) => toggleFavorite(id),
  onStateChange: () => highlightPlayingRow(),
  onAutoplayBlocked: () => toast("浏览器阻止了自动播放，请点击底部播放键开始", "warn"),
});

const ONDEMAND_DENIED = "仅管理员或已授权成员可点播库外歌曲";

function isAdminUser() {
  return Boolean(state.user && state.user.role === "admin");
}

/** May this user play songs from outside the library (which downloads them into it)? */
function canOndemand() {
  return Boolean(state.user && state.user.effective_can_ondemand_download);
}

/** Copy text; navigator.clipboard only exists on HTTPS or localhost, and a NAS is usually opened over plain HTTP. */
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.cssText = "position:fixed;top:0;left:0;opacity:0;";
    document.body.appendChild(area);
    area.select();
    const copied = document.execCommand("copy");
    area.remove();
    return copied;
  }
}

function highlightPlayingRow() {
  const curId = player.currentTrack ? player.currentTrack.id : "";
  document.querySelectorAll(".track-row[data-track-id]").forEach((row) => {
    row.classList.toggle("playing", row.dataset.trackId === curId);
  });
}

async function loadFavorites() {
  try {
    const res = await apiFetch("/api/me/favorites");
    state.favorites = new Set(res.ids || []);
    player.refreshFavoriteUI();
  } catch (_) {}
}

async function toggleFavorite(trackId) {
  const loved = state.favorites.has(trackId);
  try {
    if (loved) {
      await apiFetch(`/api/me/favorites/${encodeURIComponent(trackId)}`, { method: "DELETE" });
      state.favorites.delete(trackId);
      toast("已取消收藏", "ok");
    } else {
      await apiFetch(`/api/me/favorites/${encodeURIComponent(trackId)}`, { method: "POST" });
      state.favorites.add(trackId);
      toast("已加入我的收藏", "ok");
    }
    player.refreshFavoriteUI();
    document.querySelectorAll(`[data-fav-id="${CSS.escape(trackId)}"]`).forEach((btn) => {
      const nowLoved = state.favorites.has(trackId);
      btn.textContent = nowLoved ? "♥" : "♡";
      btn.classList.toggle("loved", nowLoved);
    });
    if (state.view === "favorites") renderView({ scrollTop: $("mainCanvas").scrollTop });
  } catch (err) {
    toast(err.message, "err");
  }
}

function qualityPillHtml(t) {
  if (t.quality_tier === "HIRES") {
    const sr = t.sample_rate ? `${(t.sample_rate / 1000).toFixed(t.sample_rate % 1000 ? 1 : 0)}kHz` : "";
    const bd = t.bit_depth ? `${t.bit_depth}bit` : "";
    return `<span class="pill hires">Hi-Res<span class="pill-spec"> ${esc([bd, sr].filter(Boolean).join("/"))}</span></span>`;
  }
  if (t.quality_tier === "LOSSLESS") {
    return `<span class="pill lossless">${esc((t.codec || "FLAC").toUpperCase())}</span>`;
  }
  return t.codec ? `<span class="pill neutral">${esc(t.codec.toUpperCase())}</span>` : "";
}

let _activeTrackMenu = null;
function closeTrackMoreMenu() {
  if (_activeTrackMenu) {
    _activeTrackMenu.remove();
    _activeTrackMenu = null;
  }
}
document.addEventListener("click", (ev) => {
  if (_activeTrackMenu && !_activeTrackMenu.contains(ev.target)) closeTrackMoreMenu();
});
window.addEventListener("resize", closeTrackMoreMenu);

function openTrackMoreMenu(anchorBtn, track, onDelete) {
  closeTrackMoreMenu();
  const menu = document.createElement("div");
  menu.className = "track-more-menu";
  menu.setAttribute("role", "menu");
  menu.innerHTML = `
    <button type="button" role="menuitem" data-more-edit>编辑标签与路径</button>
    <button type="button" role="menuitem" class="danger" data-more-delete>删除曲目</button>
  `;
  document.body.appendChild(menu);
  const rect = anchorBtn.getBoundingClientRect();
  const menuW = Math.max(menu.offsetWidth, 136);
  const left = Math.max(8, Math.min(window.innerWidth - menuW - 8, rect.right - menuW));
  const top = Math.min(window.innerHeight - menu.offsetHeight - 8, rect.bottom + 4);
  menu.style.left = `${left}px`;
  menu.style.top = `${Math.max(8, top)}px`;
  menu.querySelector("[data-more-edit]").addEventListener("click", (ev) => {
    ev.stopPropagation();
    closeTrackMoreMenu();
    openTrackEditModal(track);
  });
  menu.querySelector("[data-more-delete]").addEventListener("click", (ev) => {
    ev.stopPropagation();
    closeTrackMoreMenu();
    onDelete();
  });
  _activeTrackMenu = menu;
}

let _pendingDeleteCtx = null;

function openTrackDeleteModal(track, { container = null, tracks = null } = {}) {
  _pendingDeleteCtx = { track, container, tracks };
  $("delTrackTitle").textContent = track.title || "";
  $("delTrackArtist").textContent = [track.artist, track.album].filter(Boolean).join(" · ");
  const noteEl = $("delTrackRedownloadNote");
  noteEl.classList.toggle("hidden", !track.album);
  $("trackDeleteMsg").textContent = "";
  $("trackDeleteConfirm").disabled = false;
  $("trackDeleteConfirm").textContent = "确认删除";
  $("trackDeleteModal").classList.remove("hidden");

  apiFetch(`/api/library/tracks/${encodeURIComponent(track.id)}/delete-info`)
    .then((info) => {
      if (!_pendingDeleteCtx || _pendingDeleteCtx.track.id !== track.id) return;
      noteEl.classList.toggle("hidden", !info.suppresses_redownload);
    })
    .catch(() => {});
}

function openMobileTrackActionSheet(track, onDelete) {
  const backdrop = $("mobileTrackSheet");
  const card = $("mobileTrackSheetCard");
  if (!backdrop || !card) return;
  const isAdmin = isAdminUser();
  const loved = state.favorites.has(track.id);
  const subParts = [track.artist, track.album].filter(Boolean).join(" · ");
  card.innerHTML = `
    <div class="m-action-head">
      <div class="m-action-cover">${track.cover_url ? `<img src="${esc(track.cover_url)}" alt="" />` : "♫"}</div>
      <div class="m-action-meta">
        <div class="m-action-title">${esc(track.title)}</div>
        <div class="m-action-sub">${esc(subParts || "无损曲库")}</div>
      </div>
      ${qualityPillHtml(track)}
    </div>
    <div class="m-action-list">
      <button type="button" class="m-action-item" data-mt-act="play"><span>立即播放并展开播放器</span><span>▶</span></button>
      <button type="button" class="m-action-item" data-mt-act="next"><span>下一首播放</span><span>⇪</span></button>
      <button type="button" class="m-action-item" data-mt-act="fav"><span>${loved ? "取消我的收藏" : "加入我的收藏"}</span><span>${loved ? "♡" : "♥"}</span></button>
      ${track.album ? `<button type="button" class="m-action-item" data-mt-act="album"><span>前往专辑「${esc(track.album)}」</span><span>◉</span></button>` : ""}
      ${(track.album_artist || track.artist) ? `<button type="button" class="m-action-item" data-mt-act="artist"><span>前往艺人「${esc(track.album_artist || track.artist)}」</span><span>♪</span></button>` : ""}
      ${isAdmin ? `
        <button type="button" class="m-action-item" data-mt-act="edit"><span>编辑标签与路径</span><span>✎</span></button>
        <button type="button" class="m-action-item danger" data-mt-act="delete"><span>删除曲目（移入回收站）</span><span>🗑</span></button>
      ` : ""}
    </div>
  `;
  backdrop.classList.remove("hidden");
  const close = () => backdrop.classList.add("hidden");
  card.querySelectorAll("[data-mt-act]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const act = btn.dataset.mtAct;
      close();
      if (act === "play") {
        player.playNow(track);
        player.openMobilePlayerSheet("cover");
      } else if (act === "next") {
        player.playNext(track);
        toast(`已排至下一首：${track.title}`, "ok");
      } else if (act === "fav") {
        toggleFavorite(track.id);
      } else if (act === "album") {
        navigate("albumDetail", {
          album: track.album,
          album_artist: track.album_artist || track.artist || "",
          cover_url: track.cover_url || "",
          release_date: track.release_date || "",
        });
      } else if (act === "artist") {
        navigate("artistDetail", {
          name: track.album_artist || track.artist,
          cover_url: track.cover_url || "",
        });
      } else if (act === "edit") {
        openTrackEditModal(track);
      } else if (act === "delete") {
        onDelete();
      }
    });
  });
}

function renderTrackList(container, tracks, { showAlbum = true, context = "playlist" } = {}) {
  container.innerHTML = "";
  if (!tracks.length) {
    container.innerHTML = `<div class="empty-state">暂无曲目</div>`;
    return;
  }
  const curId = player.currentTrack ? player.currentTrack.id : "";
  const isAdmin = state.user && state.user.role === "admin";
  tracks.forEach((t, idx) => {
    const row = document.createElement("div");
    row.className = "track-row" + (t.id === curId ? " playing" : "");
    row.dataset.trackId = t.id;
    const loved = state.favorites.has(t.id);
    row.innerHTML = `
      <div class="tr-idx">${t.track_no || idx + 1}</div>
      <div class="tr-main">
        <div class="tr-thumb">${t.cover_url ? `<img src="${t.cover_url}" loading="lazy" alt="" />` : "♫"}</div>
        <div class="tr-text">
          <span class="tr-title">${esc(t.title)}</span>
          <span class="tr-artist">${esc(t.artist)}${t.source_storefront ? ` · ${esc(t.source_storefront)}` : ""}</span>
        </div>
      </div>
      <div class="tr-album">${showAlbum ? esc(t.album) : ""}</div>
      <div>${qualityPillHtml(t)}</div>
      <div class="tr-actions">
        <button class="icon-btn fav-btn ${loved ? "loved" : ""}" data-fav-id="${esc(t.id)}" type="button" title="收藏">${loved ? "♥" : "♡"}</button>
        ${isAdmin ? `
          <button class="icon-btn tr-admin-inline" data-edit-track type="button" title="编辑标签与路径" aria-label="编辑标签与路径">✎</button>
          <button class="icon-btn tr-admin-inline tr-del-btn" data-delete-track type="button" title="删除曲目" aria-label="删除曲目">🗑</button>
        ` : ""}
        <button class="icon-btn tr-more-btn" data-track-more type="button" title="更多操作" aria-label="更多操作">⋯</button>
      </div>
      <div class="tr-dur">${fmtDurationMs(t.duration_ms)}</div>
    `;
    const triggerDelete = () => openTrackDeleteModal(t, { container, tracks });
    row.addEventListener("click", (ev) => {
      if (ev.target.closest("[data-fav-id]")) {
        ev.stopPropagation();
        toggleFavorite(t.id);
        return;
      }
      if (ev.target.closest("[data-edit-track]")) {
        ev.stopPropagation();
        openTrackEditModal(t);
        return;
      }
      if (ev.target.closest("[data-delete-track]")) {
        ev.stopPropagation();
        triggerDelete();
        return;
      }
      const moreBtn = ev.target.closest("[data-track-more]");
      if (moreBtn) {
        ev.stopPropagation();
        if (isMobileViewport()) openMobileTrackActionSheet(t, triggerDelete);
        else openTrackMoreMenu(moreBtn, t, triggerDelete);
        return;
      }
      const liveIdx = tracks.findIndex((x) => x.id === t.id);
      player.playList(tracks, liveIdx >= 0 ? liveIdx : idx, context);
    });
    container.appendChild(row);
  });
}

function openTrackEditModal(track) {
  $("editTrackId").value = track.id;
  $("editTitle").value = track.title || "";
  $("editArtist").value = track.artist || "";
  $("editAlbum").value = track.album || "";
  $("editAlbumArtist").value = track.album_artist || "";
  $("editGenre").value = track.genre || "";
  $("editDate").value = track.release_date || "";
  $("editTrackNo").value = String(track.track_no || 0);
  $("editNormPath").checked = true;
  $("trackEditMsg").textContent = "";
  $("trackEditMsg").className = "form-msg";
  $("trackEditModal").classList.remove("hidden");
}

// ---------------------------------------------------------------------------
// Version Info (best effort: must never block login or page rendering)
// ---------------------------------------------------------------------------

function setInfoValue(id, text, muted) {
  const node = $(id);
  if (!node) return;
  node.textContent = text;
  node.classList.toggle("muted", muted);
}

function applyVersionInfo(placeholder) {
  const h = state.health;
  const version = h && h.version ? `v${h.version}` : "";
  const hiroOk = Boolean(h && h.hiro_available && h.hiro_version && h.hiro_version !== "unavailable");

  $("sidebarVersion").textContent = version;
  $("sidebarVersion").classList.toggle("hidden", !version);
  $("authVersion").textContent = version ? `Auretone ${version}` : "Auretone";

  // Only present while the settings view is mounted.
  setInfoValue("sysAuretoneVersion", version || placeholder, !version);
  setInfoValue("sysHiroVersion", hiroOk ? h.hiro_version : h ? "不可用（未检测到可运行的 Hiro）" : placeholder, !hiroOk);
  if (state.user) syncMobileTopChrome();
}

async function loadVersionInfo() {
  applyVersionInfo("获取中…");
  try {
    state.health = await apiFetch("/api/health");
  } catch (_) {
    // Keep the last known values, if any.
  }
  applyVersionInfo("暂时无法获取");
}

async function loadTrashInfo() {
  setInfoValue("sysTrashPath", "获取中…", true);
  setInfoValue("sysTrashUsage", "获取中…", true);
  const emptyBtn = $("emptyTrashBtn");
  if (emptyBtn) emptyBtn.disabled = true;
  try {
    const info = await apiFetch("/api/system/trash");
    state.trashInfo = info;
    const pathText = info.writable === false ? `${info.path}（目录不可写）` : info.path;
    setInfoValue("sysTrashPath", pathText || "未知", !info.path || info.writable === false);
    let usageText = "0 B（空）";
    if (info.truncated) {
      usageText = `≥ ${fmtBytes(info.total_bytes || 0)}（已统计前 ${Number(info.file_count || 0)} 个文件）`;
    } else if (Number(info.file_count || 0) > 0) {
      usageText = `${fmtBytes(info.total_bytes || 0)}（${Number(info.file_count)} 个文件）`;
    }
    setInfoValue("sysTrashUsage", usageText, false);
    if (emptyBtn) emptyBtn.disabled = Number(info.clearable_count || 0) <= 0;
  } catch (_) {
    state.trashInfo = null;
    setInfoValue("sysTrashPath", "暂时无法获取", true);
    setInfoValue("sysTrashUsage", "暂时无法获取", true);
  }
}

// ---------------------------------------------------------------------------
// Auth & User Shell
// ---------------------------------------------------------------------------

function applyTheme(mode) {
  if (mode === "light" || mode === "dark") {
    document.documentElement.setAttribute("data-theme", mode);
    document.documentElement.style.colorScheme = mode;
    localStorage.setItem("auretone_theme", mode);
  } else {
    document.documentElement.removeAttribute("data-theme");
    document.documentElement.style.colorScheme = "";
    localStorage.removeItem("auretone_theme");
  }
}

function isEffectiveDarkTheme() {
  const attr = document.documentElement.getAttribute("data-theme");
  if (attr === "dark") return true;
  if (attr === "light") return false;
  return Boolean(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
}

function toggleQuickTheme() {
  const next = isEffectiveDarkTheme() ? "light" : "dark";
  applyTheme(next);
  toast(`已切换为${next === "dark" ? "深色" : "浅色"}主题`, "ok");
  if (state.view === "more") renderView({ scrollTop: $("mainCanvas").scrollTop });
}

function openAccountModal() {
  if (!state.user) return;
  $("meUsername").value = state.user.username;
  $("meDisplayName").value = state.user.display_name || "";
  $("meCurrentPass").value = "";
  $("meNewPass").value = "";
  $("meMsg").textContent = "";
  $("accountModal").classList.remove("hidden");
  loadSubsonicCredential();
}

// ---------------------------------------------------------------------------
// Mobile Liquid-Glass TabBar & Persistent Library Segmented Header
// ---------------------------------------------------------------------------

let _prevMobileTabIdx = 0;
let _prevMobileTabLayout = "";

function getMobileVisibleTabs() {
  const tabs = [
    { id: "home", label: "首页", icon: MOBILE_ICONS.home, match: ["home"] },
    { id: "albums", label: "曲库", icon: MOBILE_ICONS.library, match: ["albums", "artists", "tracks", "favorites", "albumDetail", "artistDetail"] },
  ];
  if (canOndemand()) {
    tabs.push({ id: "discover", label: "发现", icon: MOBILE_ICONS.discover, match: ["discover"] });
  }
  if (isAdminUser()) {
    tabs.push({ id: "subscriptions", label: "订阅", icon: MOBILE_ICONS.subs, match: ["subscriptions"] });
    tabs.push({
      id: "more",
      label: "更多",
      icon: MOBILE_ICONS.more,
      match: ["more", "audit", "jobs", "settings"],
      badge: state.activeJobsCount,
    });
  } else {
    tabs.push({ id: "more", label: "我的", icon: MOBILE_ICONS.user, match: ["more"] });
  }
  return tabs;
}

function createMobileTabButton(tab) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "m-tab-btn";
  btn.dataset.mTab = tab.id;
  btn.innerHTML = `
    <span class="m-tab-ico" aria-hidden="true">${tab.icon}<span class="m-tab-badge hidden"></span></span>
    <span class="m-tab-lbl">${esc(tab.label)}</span>
  `;
  btn.addEventListener("click", () => {
    const targetView = tab.id === "albums" && LIBRARY_VIEWS.has(state.view) ? state.view : tab.id;
    if (state.view === targetView) $("mainCanvas").scrollTo({ top: 0, behavior: "smooth" });
    else navigate(tab.id);
  });
  return btn;
}

function renderMobileTabBar({ animate = true } = {}) {
  const wrap = $("mobileTabBar");
  const grid = $("mobileTabbarGrid");
  const pill = $("mobileActivePill");
  const pillFill = $("mobileActivePillFill");
  if (!wrap || !grid || !pill || !pillFill || !state.user) return;

  const tabs = getMobileVisibleTabs();
  const layoutKey = tabs.map((t) => t.id).join("|");
  grid.style.setProperty("--tab-count", String(tabs.length));

  let activeIdx = tabs.findIndex((t) => t.match.includes(state.view));
  if (activeIdx < 0) activeIdx = 0;

  // Buttons are only rebuilt when the tabs change: the badge is refreshed every 2 seconds during downloads,
  // and replacing a button between touch and release would swallow the tap.
  if (_prevMobileTabLayout !== layoutKey) {
    grid.querySelectorAll(".m-tab-btn").forEach((el) => el.remove());
    tabs.forEach((tab) => grid.appendChild(createMobileTabButton(tab)));
    pillFill.classList.remove("stretching"); // or it would play again as soon as the hidden bar is shown
  }
  grid.querySelectorAll(".m-tab-btn").forEach((btn, idx) => {
    const isActive = idx === activeIdx;
    btn.classList.toggle("active", isActive);
    if (isActive) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
    if (animate) {
      btn.classList.toggle("bouncing", isActive && _prevMobileTabIdx !== activeIdx && _prevMobileTabLayout === layoutKey);
    }
    const badge = btn.querySelector(".m-tab-badge");
    const count = tabs[idx].badge || 0;
    badge.textContent = String(count);
    badge.classList.toggle("hidden", count === 0);
  });

  if (!animate || _prevMobileTabLayout !== layoutKey) {
    pill.style.transition = "none";
    grid.style.setProperty("--active-tab-index", String(activeIdx));
    void pill.offsetWidth;
    pill.style.transition = "";
  } else {
    const dist = Math.max(1, Math.abs(activeIdx - _prevMobileTabIdx));
    const cellW = pill.offsetWidth || 68;
    const ratio = Math.min(1, 67 / (dist * cellW));
    pill.style.transitionTimingFunction = `cubic-bezier(0.34, ${(1 + 0.4 * ratio).toFixed(3)}, 0.64, 1)`;
    grid.style.setProperty("--active-tab-index", String(activeIdx));
    if (activeIdx !== _prevMobileTabIdx) {
      pillFill.classList.remove("stretching");
      void pillFill.offsetWidth;
      pillFill.classList.add("stretching");
    }
  }
  _prevMobileTabIdx = activeIdx;
  _prevMobileTabLayout = layoutKey;
}

function userInitial() {
  if (!state.user) return "U";
  return (state.user.display_name || state.user.username || "U").slice(0, 1).toUpperCase();
}

function syncMobileLibHeader() {
  const libHead = $("mobileLibHead");
  const canvas = $("mainCanvas");
  if (!libHead || !canvas) return;
  const inLib = LIBRARY_VIEWS.has(state.view);
  canvas.classList.toggle("is-lib-view", inLib);
  libHead.classList.toggle("hidden", !inLib);
  if (!inLib) return;

  const segDefs = [
    ["albums", "专辑"],
    ["artists", "艺人"],
    ["tracks", "歌曲"],
    ["favorites", "收藏"],
  ];
  const activeIdx = Math.max(0, segDefs.findIndex(([id]) => id === state.view));

  if (!libHead.querySelector("#mLibSegTabs")) {
    libHead.innerHTML = `
      <div id="mLibTopSlot"></div>
      <div id="mLibSegTabs" class="seg-tabs" style="--seg-count:4;" role="tablist" aria-label="资料库分区">
        <span class="seg-pill" aria-hidden="true"></span>
        ${segDefs.map(([id, lbl]) => `<button class="seg-btn" data-m-lib-seg="${id}" role="tab" type="button">${lbl}</button>`).join("")}
      </div>
    `;
    libHead.querySelectorAll("[data-m-lib-seg]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const nextView = btn.dataset.mLibSeg;
        if (nextView !== state.view) navigate(nextView);
      });
    });
  }

  const segContainer = $("mLibSegTabs");
  segContainer.querySelectorAll("[data-m-lib-seg]").forEach((btn, idx) => {
    const active = idx === activeIdx;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", String(active));
  });
  bindSegmentedSprings(segContainer, activeIdx);

  const topSlot = $("mLibTopSlot");
  const placeholders = {
    albums: "搜索专辑或艺人（支持拼音）…",
    artists: "筛选艺人（支持拼音如 zjl）…",
    tracks: "搜歌名、艺人或拼音首字母（如 qhc）…",
    favorites: "在我的收藏中搜索…",
  };
  if (state.libSearchOpen) {
    const existingInput = $("mLibSearchInput");
    if (!existingInput) {
      topSlot.innerHTML = `
        <div class="mobile-lib-topbar is-searching">
          <label class="m-capsule-input">
            <span class="m-search-prefix" aria-hidden="true">${MOBILE_ICONS.search}</span>
            <input id="mLibSearchInput" type="search" autocomplete="off" value="${esc(state.libSearchQuery)}" placeholder="${esc(placeholders[state.view] || "搜索曲库…")}" />
            <button id="mLibClearBtn" class="m-capsule-clear ${state.libSearchQuery ? "" : "hidden"}" type="button" aria-label="清空搜索">${MOBILE_ICONS.clearFill}</button>
          </label>
          <button id="mLibCloseSearchBtn" class="m-circle-btn" type="button" aria-label="关闭搜索">${MOBILE_ICONS.close}</button>
        </div>
      `;
      const inp = $("mLibSearchInput");
      const clr = $("mLibClearBtn");
      inp.addEventListener("input", () => {
        state.libSearchQuery = inp.value;
        clr.classList.toggle("hidden", !inp.value);
        if (state.mobileLibSearchBridge) state.mobileLibSearchBridge(inp.value);
      });
      clr.addEventListener("click", () => {
        state.libSearchQuery = "";
        inp.value = "";
        clr.classList.add("hidden");
        if (state.mobileLibSearchBridge) state.mobileLibSearchBridge("");
        inp.focus();
      });
      $("mLibCloseSearchBtn").addEventListener("click", () => {
        state.libSearchOpen = false;
        state.libSearchQuery = "";
        if (state.mobileLibSearchBridge) state.mobileLibSearchBridge("");
        syncMobileLibHeader();
      });
    } else {
      existingInput.placeholder = placeholders[state.view] || "搜索曲库…";
    }
  } else {
    topSlot.innerHTML = `
      <div class="mobile-lib-topbar">
        <h1 class="mobile-lib-title">资料库</h1>
        <div class="mobile-chrome-actions">
          <button id="mLibOpenSearchBtn" class="m-circle-btn" type="button" aria-label="搜索资料库" title="搜索">${MOBILE_ICONS.search}</button>
        </div>
      </div>
    `;
    $("mLibOpenSearchBtn").addEventListener("click", () => {
      state.libSearchOpen = true;
      syncMobileLibHeader();
      setTimeout(() => $("mLibSearchInput")?.focus(), 20);
    });
  }
}

function syncMobileTopChrome() {
  const bar = $("mobileTopChrome");
  if (!bar || !state.user) return;

  const target = navTrail.target(state.view);
  if (!target) {
    bar.classList.add("hidden");
    bar.innerHTML = "";
    return;
  }

  bar.classList.remove("hidden");
  bar.innerHTML = `<button id="mSubBackBtn" class="m-back-pill" type="button">‹ ${esc(viewLabel(target.view))}</button>`;
  $("mSubBackBtn").addEventListener("click", () => {
    const prevView = state.view;
    const page = navTrail.target(prevView);
    if (!page) return;
    if (navigate(page.view, page.param, { isBack: true, scrollTop: page.scrollTop }) && DETAIL_VIEWS.has(prevView)) {
      navTrail.back(prevView);
    }
  });
}

/** Stop what the open page still has running: its poll timer and whatever it registered itself. */
function stopView() {
  closeActionMenu();
  state.beforeLeaveView = null;
  state.onSameViewParam = null;
  if (state.jobsTimer) {
    clearTimeout(state.jobsTimer);
    state.jobsTimer = null;
  }
  if (state.viewCleanup) {
    try { state.viewCleanup(); } catch (_) {}
    state.viewCleanup = null;
  }
}

/** On the way in and out, so that nothing of one account is left running or visible for the next one. */
function resetSessionState() {
  stopView();
  renderSeq += 1; // a page that is still loading must not finish
  viewReady = false;
  $("viewRoot").replaceWith($("viewRoot").cloneNode(false));
  state.view = "home";
  state.viewParam = null;
  state.favorites = new Set();
  discoverCache.clear();
  discoverQueued.clear();
  chartsIndexCache = null;
  chartDetailCache.clear();
  chartImportIds.clear();
  selectedChartIds.clear();
  discoverSource = "apple";
  activeImportId = null;
  importUnchecked.clear();
  importExpandedReview.clear();
  importPlaylistNameDrafts.clear();
  importCreatePlaylistDrafts.clear();
  accountChecks.clear();
  latestAccountsCache = [];
  _prevMobileTabIdx = 0;
  _prevMobileTabLayout = "";
  state.activeJobsCount = 0;
  state.libSearchOpen = false;
  state.libSearchQuery = "";
  state.mobileLibSearchBridge = null;
  navTrail.clear();
  viewScrollPositions.clear();
  auditCount = null;
  if ($("mobileLibHead")) $("mobileLibHead").innerHTML = "";
  if ($("mobileTopChrome")) $("mobileTopChrome").innerHTML = "";
  $("mobileTrackSheet")?.classList.add("hidden");
}

function showAuthGate(needsSetup) {
  resetSessionState();
  $("appShell").classList.add("hidden");
  $("safeTopScrim")?.classList.add("hidden");
  $("mobileMiniPlayer")?.classList.add("hidden");
  $("mobileTabBar")?.classList.add("hidden");
  player.closeMobilePlayerSheet();
  $("authGate").classList.remove("hidden");
  $("setupForm").classList.toggle("hidden", !needsSetup);
  $("loginForm").classList.toggle("hidden", needsSetup);
  $("authSubtitle").textContent = needsSetup ? "首次启动 · 初始化管理员账号" : "登录你的多区无损音乐站";
}

function enterApp(user) {
  resetSessionState();
  state.user = user;
  $("authGate").classList.add("hidden");
  $("appShell").classList.remove("hidden");
  $("safeTopScrim")?.classList.remove("hidden");
  $("mobileMiniPlayer")?.classList.remove("hidden");
  $("mobileTabBar")?.classList.remove("hidden");
  $("userDisplayName").textContent = user.display_name || user.username;
  $("userRoleLabel").textContent = user.role === "admin" ? "管理员" : "成员";
  $("userAvatar").textContent = userInitial();
  const badge = $("jobsBadge");
  if (badge) {
    badge.textContent = "0";
    badge.classList.add("hidden");
  }

  const isAdmin = user.role === "admin";
  document.querySelectorAll(".admin-only").forEach((el) => el.classList.toggle("hidden", !isAdmin));
  document.querySelectorAll(".ondemand-only").forEach((el) => el.classList.toggle("hidden", !canOndemand()));

  loadFavorites();
  if (isAdmin) pollJobBadge();
  navigate(resolveInitialView());
}

async function pollJobBadge() {
  if (!state.user || state.user.role !== "admin") return;
  try {
    const res = await apiFetch("/api/jobs/summary");
    const active = (res.summary.queued || 0) + (res.summary.running || 0);
    state.activeJobsCount = active;
    const badge = $("jobsBadge");
    badge.textContent = String(active);
    badge.classList.toggle("hidden", active === 0);
    renderMobileTabBar({ animate: false });
  } catch (_) {}
}

function navigate(view, param = null, { isBack = false, scrollTop = null } = {}) {
  if (view === state.view && state.onSameViewParam) {
    state.onSameViewParam(param);
    return true;
  }
  if (view !== state.view && state.beforeLeaveView && !state.beforeLeaveView()) {
    return false;
  }
  const left = { view: state.view, param: state.viewParam, scrollTop: viewReady ? $("mainCanvas").scrollTop : 0 };
  if (viewReady && !DETAIL_VIEWS.has(left.view)) viewScrollPositions.set(left.view, left.scrollTop);
  if (!isBack) navTrail.leave(left, { view, param });
  state.view = view;
  state.viewParam = param;
  state.mobileLibSearchBridge = null;
  rememberPwaView(view);

  stopView();
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view || (view === "albumDetail" && b.dataset.view === "albums") || (view === "artistDetail" && b.dataset.view === "artists"));
  });
  renderMobileTabBar({ animate: true });
  syncMobileLibHeader();
  syncMobileTopChrome();
  const remembered = isBack || LIBRARY_VIEWS.has(view) ? viewScrollPositions.get(view) : 0;
  renderView({ scrollTop: scrollTop ?? remembered ?? 0 });
  return true;
}

async function renderView({ scrollTop = 0 } = {}) {
  const seq = ++renderSeq;
  viewReady = false;
  // A page that is still loading keeps the old element, so it cannot overwrite the one opened after it.
  const root = $("viewRoot").cloneNode(false);
  $("viewRoot").replaceWith(root);
  const canvas = $("mainCanvas");
  root.innerHTML = `<div class="empty-state">加载中…</div>`;
  try {
    if (state.view === "home") await renderHome(root);
    else if (state.view === "artists") await renderArtists(root);
    else if (state.view === "artistDetail") await renderArtistDetail(root, state.viewParam);
    else if (state.view === "albums") await renderAlbums(root);
    else if (state.view === "albumDetail") await renderAlbumDetail(root, state.viewParam);
    else if (state.view === "tracks") await renderTracks(root);
    else if (state.view === "favorites") await renderFavorites(root);
    else if (state.view === "discover") await renderDiscover(root);
    else if (state.view === "subscriptions") await renderSubscriptions(root);
    else if (state.view === "audit") await renderAudit(root);
    else if (state.view === "jobs") await renderJobs(root);
    else if (state.view === "settings") await renderSettings(root);
    else if (state.view === "more") await renderMore(root);
  } catch (err) {
    root.innerHTML = `<div class="card"><div class="callout">${esc(err.message)}</div></div>`;
  }
  if (seq !== renderSeq) return;
  canvas.scrollTop = scrollTop;
  requestAnimationFrame(() => {
    if (seq !== renderSeq) return;
    canvas.scrollTop = scrollTop;
    viewReady = true;
  });
}

// ---------------------------------------------------------------------------
// Views: Home / Library
// ---------------------------------------------------------------------------

async function renderHome(root) {
  const [statsRes, albumsRes, histRes] = await Promise.all([
    apiFetch("/api/library/stats"),
    apiFetch("/api/library/albums?limit=12"),
    apiFetch("/api/me/history?limit=8"),
  ]);
  if (!root.isConnected) return; // another page was opened meanwhile
  const s = statsRes.stats;
  const hires = (s.quality_tiers && s.quality_tiers.HIRES) || 0;
  const lossless = (s.quality_tiers && s.quality_tiers.LOSSLESS) || 0;
  const isAdmin = state.user.role === "admin";

  root.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">欢迎回来，${esc(state.user.display_name || state.user.username)}</h1>
        <p class="page-sub">多区 Apple Music 无损个人曲库 · 原生高解析直听</p>
      </div>
      ${isAdmin ? `<div class="row-actions">
        <button class="btn" id="homeScanBtn" type="button">增量扫描曲库</button>
        <button class="btn btn-primary" id="homeSubBtn" type="button">+ 订阅新歌手</button>
      </div>` : ""}
    </div>
    <div class="stats-grid">
      <div class="stat-card"><div class="stat-label">曲库总曲目</div><div class="stat-value">${s.tracks}</div><div class="stat-delta">${s.artists} 位艺人 · ${s.albums} 张专辑</div></div>
      <div class="stat-card"><div class="stat-label">24-bit Hi-Res</div><div class="stat-value">${hires}</div><div class="stat-delta">${s.tracks ? Math.round((hires / s.tracks) * 100) : 0}% 高解析母带</div></div>
      <div class="stat-card"><div class="stat-label">16-bit 无损</div><div class="stat-value">${lossless}</div><div class="stat-delta">FLAC / ALAC</div></div>
      <div class="stat-card"><div class="stat-label">曲库总容量</div><div class="stat-value">${fmtBytes(s.total_bytes)}</div><div class="stat-delta">${Object.entries(s.storefronts || {}).map(([k, v]) => `${k}:${v}`).join(" · ") || "本地曲库"}</div></div>
    </div>
    <section id="homeHistorySec" class="${histRes.items.length ? "" : "hidden"}">
      <div class="section-head"><h2 class="section-title">最近播放</h2></div>
      <div class="card m-flat-card"><div id="homeHistoryList" class="track-list"></div></div>
    </section>
    <section>
      <div class="section-head">
        <h2 class="section-title">最新专辑</h2>
        <button class="btn btn-sm" id="seeAllAlbums" type="button">查看全部</button>
      </div>
      <div id="homeAlbumGrid" class="album-grid"></div>
    </section>
  `;

  if (isAdmin) {
    bindLibraryScanButton($("homeScanBtn"), {
      idleLabel: "增量扫描曲库",
      onDone: () => {
        if (root.isConnected && state.view === "home") renderHome(root);
      },
    });
    $("homeSubBtn").addEventListener("click", () => navigate("subscriptions"));
  }
  $("seeAllAlbums").addEventListener("click", () => navigate("albums"));

  if (histRes.items.length) {
    renderTrackList($("homeHistoryList"), histRes.items);
  }
  renderAlbumCards($("homeAlbumGrid"), albumsRes.items);
}

function renderAlbumCards(container, albums) {
  container.innerHTML = "";
  if (!albums.length) {
    container.innerHTML = `<div class="empty-state">曲库暂无专辑，去「设置」扫描 /music 或去「发现」下载第一张专辑吧。</div>`;
    return;
  }
  albums.forEach((a) => {
    const card = document.createElement("div");
    card.className = "album-card";
    card.innerHTML = `
      <div class="album-art">${a.cover_url ? `<img src="${a.cover_url}" loading="lazy" alt="" />` : "♫"}</div>
      <div class="album-title">${esc(a.album)}</div>
      <div class="album-meta">${esc(a.album_artist)} · ${a.track_count} 首${a.hires_count ? " · Hi-Res" : ""}</div>
    `;
    card.addEventListener("click", () => navigate("albumDetail", { album: a.album, album_artist: a.album_artist, cover_url: a.cover_url, release_date: a.release_date }));
    container.appendChild(card);
  });
}

function bindDebouncedSearch(inputEl, onSearch, { onImmediateInput = null, delayMs = 150 } = {}) {
  let timer = null;
  const flush = (val) => {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
    if (!inputEl.isConnected) return;
    onSearch(val);
  };
  inputEl.addEventListener("input", (e) => {
    const val = e.target.value;
    if (onImmediateInput) onImmediateInput(val);
    if (timer) clearTimeout(timer);
    if (!val.trim()) {
      flush(val);
      return;
    }
    timer = setTimeout(() => flush(val), delayMs);
  });
  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing) {
      e.preventDefault();
      if (onImmediateInput) onImmediateInput(inputEl.value);
      flush(inputEl.value);
    }
  });
  return () => {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  };
}

async function renderArtists(root) {
  root.innerHTML = `
    <div class="page-head">
      <h1 class="page-title">艺人</h1>
      <div class="toolbar"><input type="text" id="artistSearchInput" placeholder="筛选艺人（支持拼音如 zjl）…" style="width:240px;" /></div>
    </div>
    <div id="artistGrid" class="album-grid"></div>
  `;
  let reqSeq = 0;
  const load = async (q = "") => {
    const curReq = ++reqSeq;
    const res = await apiFetch(`/api/library/artists?limit=200&q=${encodeURIComponent(q)}`);
    if (curReq !== reqSeq || !root.isConnected) return;
    const box = $("artistGrid");
    box.innerHTML = "";
    if (!res.items.length) {
      box.innerHTML = `<div class="empty-state">未找到匹配艺人</div>`;
      return;
    }
    res.items.forEach((ar) => {
      const card = document.createElement("div");
      card.className = "album-card";
      card.innerHTML = `
        <div class="album-art round">${ar.cover_url ? `<img src="${ar.cover_url}" loading="lazy" alt="" />` : esc((ar.name || "?").slice(0, 1))}</div>
        <div class="album-title" style="text-align:center;">${esc(ar.name)}</div>
        <div class="album-meta" style="text-align:center;">${ar.album_count} 张专辑 · ${ar.track_count} 首</div>
      `;
      card.addEventListener("click", () => navigate("artistDetail", ar));
      box.appendChild(card);
    });
  };
  const cancelArtistDebounce = bindDebouncedSearch($("artistSearchInput"), load);
  state.mobileLibSearchBridge = (val) => {
    cancelArtistDebounce();
    const inp = $("artistSearchInput");
    if (inp) inp.value = val;
    load(val);
  };
  const initQ = state.libSearchOpen ? state.libSearchQuery : "";
  if (initQ && $("artistSearchInput")) $("artistSearchInput").value = initQ;
  await load(initQ);
}

async function renderArtistDetail(root, artist) {
  const [albRes, trkRes] = await Promise.all([
    apiFetch(`/api/library/albums?album_artist=${encodeURIComponent(artist.name)}&limit=100`),
    apiFetch(`/api/library/tracks?album_artist=${encodeURIComponent(artist.name)}&limit=200`),
  ]);
  if (!root.isConnected) return; // another page was opened meanwhile
  root.innerHTML = `
    <div class="hero">
      <div class="hero-cover" style="border-radius:50%;">${artist.cover_url ? `<img src="${artist.cover_url}" alt="" />` : esc(artist.name.slice(0, 1))}</div>
      <div class="hero-info">
        <button class="btn btn-sm" id="backArtists" type="button" style="align-self:flex-start;">← 返回艺人</button>
        <h2>${esc(artist.name)}</h2>
        <div class="hero-sub">${albRes.items.length} 张专辑 · ${trkRes.total} 首曲目</div>
        <div class="hero-actions"><button class="btn btn-primary" id="playArtistAll" type="button">▶ 播放全部</button></div>
      </div>
    </div>
    <section>
      <div class="section-head"><h2 class="section-title">专辑</h2></div>
      <div id="artistAlbumGrid" class="album-grid"></div>
    </section>
    <section>
      <div class="section-head"><h2 class="section-title">全部曲目</h2></div>
      <div class="card"><div id="artistTrackList" class="track-list"></div></div>
    </section>
  `;
  $("backArtists").addEventListener("click", () => navigate("artists"));
  $("playArtistAll").addEventListener("click", () => player.playList(trkRes.items, 0));
  renderAlbumCards($("artistAlbumGrid"), albRes.items);
  renderTrackList($("artistTrackList"), trkRes.items);
}

async function renderAlbums(root) {
  root.innerHTML = `
    <div class="page-head">
      <h1 class="page-title">专辑</h1>
      <div class="toolbar"><input type="text" id="albumSearchInput" placeholder="搜索专辑或艺人（支持拼音）…" style="width:240px;" /></div>
    </div>
    <div id="albumGrid" class="album-grid"></div>
  `;
  let reqSeq = 0;
  const load = async (q = "") => {
    const curReq = ++reqSeq;
    const res = await apiFetch(`/api/library/albums?limit=200&q=${encodeURIComponent(q)}`);
    if (curReq !== reqSeq || !root.isConnected) return;
    renderAlbumCards($("albumGrid"), res.items);
  };
  const cancelAlbumDebounce = bindDebouncedSearch($("albumSearchInput"), load);
  state.mobileLibSearchBridge = (val) => {
    cancelAlbumDebounce();
    const inp = $("albumSearchInput");
    if (inp) inp.value = val;
    load(val);
  };
  const initQ = state.libSearchOpen ? state.libSearchQuery : "";
  if (initQ && $("albumSearchInput")) $("albumSearchInput").value = initQ;
  await load(initQ);
}

async function renderAlbumDetail(root, alb) {
  const res = await apiFetch(`/api/library/tracks?album_artist=${encodeURIComponent(alb.album_artist)}&album=${encodeURIComponent(alb.album)}&limit=200`);
  if (!root.isConnected) return; // another page was opened meanwhile
  const tracks = res.items;
  const hasHires = tracks.some((t) => t.quality_tier === "HIRES");
  root.innerHTML = `
    <div class="hero">
      <div class="hero-cover">${alb.cover_url ? `<img src="${alb.cover_url}" alt="" />` : "♫"}</div>
      <div class="hero-info">
        <button class="btn btn-sm" id="backAlbums" type="button" style="align-self:flex-start;">← 返回专辑</button>
        <h2>${esc(alb.album)}</h2>
        <div class="hero-sub">${esc(alb.album_artist)}${alb.release_date ? ` · ${esc(alb.release_date)}` : ""} · ${tracks.length} 首</div>
        <div>${hasHires ? `<span class="pill hires">Hi-Res Lossless</span>` : `<span class="pill lossless">Lossless</span>`}</div>
        <div class="hero-actions"><button class="btn btn-primary" id="playAlbumAll" type="button">▶ 播放专辑</button></div>
      </div>
    </div>
    <div class="card"><div id="albumTracks" class="track-list"></div></div>
  `;
  $("backAlbums").addEventListener("click", () => navigate("albums"));
  $("playAlbumAll").addEventListener("click", () => player.playList(tracks, 0, "album"));
  renderTrackList($("albumTracks"), tracks, { showAlbum: false, context: "album" });
}

async function renderTracks(root) {
  let tier = "";
  let q = state.libSearchOpen ? state.libSearchQuery : "";
  root.innerHTML = `
    <div class="page-head">
      <h1 class="page-title">全部歌曲</h1>
      <div class="toolbar">
        <input type="text" id="trackSearch" value="${esc(q)}" placeholder="搜索歌名 / 艺人 / 专辑（支持拼音如 qhc）…" style="width:280px;" />
        <button class="btn btn-sm btn-primary" data-tier="" type="button">全部</button>
        <button class="btn btn-sm" data-tier="HIRES" type="button">24-bit Hi-Res</button>
        <button class="btn btn-sm" data-tier="LOSSLESS" type="button">无损</button>
      </div>
    </div>
    <div class="card m-flat-card">
      <div class="card-head">
        <span class="page-sub" id="trackCountLabel">—</span>
        <button class="btn btn-sm btn-primary" id="playFilteredBtn" type="button">▶ 播放当前列表</button>
      </div>
      <div id="allTracksList" class="track-list"></div>
    </div>
  `;
  let currentItems = [];
  let reqSeq = 0;
  const load = async () => {
    const curReq = ++reqSeq;
    const res = await apiFetch(`/api/library/tracks?limit=200&q=${encodeURIComponent(q)}&quality_tier=${encodeURIComponent(tier)}`);
    if (curReq !== reqSeq || !root.isConnected) return;
    currentItems = res.items;
    $("trackCountLabel").textContent = `共 ${res.total} 首（当前显示 ${res.items.length} 首）`;
    renderTrackList($("allTracksList"), res.items);
  };
  const cancelTrackDebounce = bindDebouncedSearch($("trackSearch"), () => load(), {
    onImmediateInput: (val) => { q = val; },
  });
  state.mobileLibSearchBridge = (val) => {
    cancelTrackDebounce();
    q = val;
    const inp = $("trackSearch");
    if (inp) inp.value = val;
    load();
  };
  root.querySelectorAll("[data-tier]").forEach((btn) => {
    btn.addEventListener("click", () => {
      cancelTrackDebounce();
      q = state.libSearchOpen ? state.libSearchQuery : $("trackSearch").value;
      tier = btn.dataset.tier;
      root.querySelectorAll("[data-tier]").forEach((b) => b.classList.toggle("btn-primary", b === btn));
      load();
    });
  });
  $("playFilteredBtn").addEventListener("click", () => player.playList(currentItems, 0));
  await load();
}

async function renderFavorites(root) {
  const res = await apiFetch("/api/me/favorites");
  if (!root.isConnected) return; // another page was opened meanwhile
  const allFavs = res.items || [];
  root.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">我的收藏</h1>
        <p class="page-sub" id="favSubCount">当前账号（${esc(state.user.display_name)}）专属收藏 · 共 ${allFavs.length} 首</p>
      </div>
      ${allFavs.length ? `<button class="btn btn-primary" id="playFavAll" type="button">▶ 播放全部收藏</button>` : ""}
    </div>
    <div class="card m-flat-card"><div id="favTrackList" class="track-list"></div></div>
  `;
  let filteredFavs = allFavs;
  const applyFavFilter = (rawQ) => {
    const kw = String(rawQ || "").trim().toLowerCase();
    filteredFavs = !kw
      ? allFavs
      : allFavs.filter((t) => [t.title, t.artist, t.album, t.search_pinyin].some((f) => String(f || "").toLowerCase().includes(kw)));
    const box = $("favTrackList");
    if (box) renderTrackList(box, filteredFavs);
  };
  state.mobileLibSearchBridge = applyFavFilter;
  if (allFavs.length) $("playFavAll").addEventListener("click", () => player.playList(filteredFavs.length ? filteredFavs : allFavs, 0));
  applyFavFilter(state.libSearchOpen ? state.libSearchQuery : "");
}

// ---------------------------------------------------------------------------
// Views: Discover & URL Import (Admin, or members allowed to play on demand)
// ---------------------------------------------------------------------------

const DISCOVER_CATEGORIES = [
  ["featured", "热门榜单"],
  ["mandopop", "华语金曲"],
  ["cantopop", "粤语港乐"],
  ["western", "欧美流行"],
  ["jpop_kpop", "日韩精选"],
  ["mood", "场景与原声"],
];
const DISCOVER_STOREFRONTS = [["US", "美区 US"], ["TW", "台区 TW"], ["HK", "港区 HK"], ["CN", "国区 CN"], ["JP", "日区 JP"]];
const SF_LABELS = new Map(DISCOVER_STOREFRONTS);
const DISCOVER_SF_KEY = "auretone_discover_storefront";
const DISCOVER_CACHE_MS = 10 * 60 * 1000;
const DISCOVER_FEATURED_PLAYLISTS = 12; // fills whole rows of the 6/4/3/2-column .catalog-grid
const IMPORT_POLL_MS = 3500; // >= 3s polling interval when visible and active
const IMPORT_LIST_POLL_MS = 5500; // >= 5s polling interval for collapsed import status line
const CHART_POLL_MS = 5500; // >= 5s polling interval while chart has pending/queued items
const IMPORT_MAX_LINES = 1000;
const NETEASE_IMPORT_HOSTS = new Set(["music.163.com", "y.music.163.com", "163cn.tv"]);
const QQ_IMPORT_HOSTS = new Set(["y.qq.com", "i.y.qq.com", "i2.y.qq.com", "c.y.qq.com", "c6.y.qq.com", "u.y.qq.com"]);
const APPLE_IMPORT_HOSTS = new Set(["music.apple.com", "itunes.apple.com"]);
const DISCOVER_SOURCES = [
  ["apple", "Apple Music"],
  ["netease", "网易云"],
  ["qq", "QQ 音乐"],
];
const discoverCache = new Map();
const discoverQueued = new Set(); // ref_ids queued in this session, so a cached page cannot queue them twice
let chartsIndexCache = null; // { at, providers }
const chartDetailCache = new Map(); // `${provider}|${chart_id}` -> { at, data }
const chartImportIds = new Map(); // `${provider}|${chart_id}` -> import_id
const selectedChartIds = new Map(); // provider -> chart_id
let discoverCategory = "featured";
let discoverSource = "apple";
let activeImportId = null;
const importUnchecked = new Map(); // importId -> Set<position>
const importExpandedReview = new Map(); // importId -> Set<position>
const importPlaylistNameDrafts = new Map(); // importId -> string
const importCreatePlaylistDrafts = new Map(); // importId -> boolean

/** Replace any broken external cover image with a clean musical-note fallback. */
function bindCoverImageFallbacks(container) {
  if (!container) return;
  container.querySelectorAll("img[data-cover-fallback]").forEach((img) => {
    img.addEventListener("error", () => {
      const parent = img.parentElement;
      if (parent) parent.textContent = "♫";
    }, { once: true });
  });
}
/** Strict external image URL guard: only allows https:// URLs. */
function safeHttpsImgUrl(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  try {
    const u = new URL(s);
    if (u.protocol !== "https:") return "";
    return u.href;
  } catch (_) {
    return "";
  }
}

/** Extract the first http/https URL from pasted text (including Netease/QQ share copy). */
function extractUrlFromPaste(raw) {
  const text = String(raw || "").trim();
  if (!text) return "";
  const m = text.match(/https?:\/\/[A-Za-z0-9._~:/?#[\]@!$&'()*+,;=%-]+/i);
  if (!m) return "";
  let url = m[0];
  while (url.length > 8 && /[)\]}>,.;!?'"]$/.test(url)) {
    url = url.slice(0, -1);
  }
  return url;
}

/** Classify user input in the paste box into Apple Music, Netease/QQ playlist import, or unknown. */
function classifyPasteInput(raw) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return { kind: "empty", url: "" };
  const url = extractUrlFromPaste(trimmed);
  if (!url) return { kind: "no_url", url: "" };
  try {
    const host = new URL(url).hostname.toLowerCase();
    if (APPLE_IMPORT_HOSTS.has(host)) return { kind: "apple", url };
    if (NETEASE_IMPORT_HOSTS.has(host)) return { kind: "playlist_import", provider: "netease", url };
    if (QQ_IMPORT_HOSTS.has(host)) return { kind: "playlist_import", provider: "qq", url };
    return { kind: "unknown_url", url };
  } catch (_) {
    return { kind: "no_url", url: "" };
  }
}

/** Classify user input in the unified Discover omnibox (search, link, or song list). */
function classifyDiscoverInput(raw, isAdmin = true) {
  const text = String(raw || "");
  const trimmed = text.trim();
  if (!trimmed) {
    return {
      mode: "empty",
      buttonLabel: "搜索",
      enterKeyHint: "search",
      hint: "",
      hintTone: "",
      disabled: false,
      lineCount: 0,
      overLimit: false,
    };
  }
  const parsed = classifyPasteInput(trimmed);
  if (parsed.kind === "apple") {
    return {
      mode: "link",
      linkKind: "apple",
      url: parsed.url,
      buttonLabel: isAdmin ? "导入" : "打开",
      enterKeyHint: "go",
      hint: isAdmin
        ? "Apple Music 链接 · 打开预览后可选歌入库或播放"
        : "Apple Music 链接 · 打开预览后可直接播放",
      hintTone: "",
      disabled: false,
      lineCount: countTextImportLines(trimmed),
      overLimit: false,
    };
  }
  if (parsed.kind === "playlist_import") {
    if (!isAdmin) {
      return {
        mode: "link_forbidden",
        linkKind: "playlist_import",
        provider: parsed.provider,
        url: parsed.url,
        buttonLabel: "打开",
        enterKeyHint: "go",
        hint: "仅管理员可导入歌单",
        hintTone: "warn",
        disabled: false,
        lineCount: countTextImportLines(trimmed),
        overLimit: false,
      };
    }
    const provName = parsed.provider === "netease" ? "网易云" : "QQ 音乐";
    return {
      mode: "link",
      linkKind: "playlist_import",
      provider: parsed.provider,
      url: parsed.url,
      buttonLabel: "导入",
      enterKeyHint: "go",
      hint: `${provName}歌单链接 · 先匹配，你确认后才下载`,
      hintTone: "",
      disabled: false,
      lineCount: countTextImportLines(trimmed),
      overLimit: false,
    };
  }
  if (parsed.kind === "unknown_url") {
    if (!isAdmin) {
      return {
        mode: "link_unsupported",
        linkKind: "unknown_url",
        url: parsed.url,
        buttonLabel: "打开",
        enterKeyHint: "go",
        hint: "仅支持粘贴 Apple Music 链接播放",
        hintTone: "warn",
        disabled: false,
        lineCount: countTextImportLines(trimmed),
        overLimit: false,
      };
    }
    return {
      mode: "link",
      linkKind: "unknown_url",
      url: parsed.url,
      buttonLabel: "导入",
      enterKeyHint: "go",
      hint: "识别到链接 · 将尝试解析歌单",
      hintTone: "",
      disabled: false,
      lineCount: countTextImportLines(trimmed),
      overLimit: false,
    };
  }
  const lineCount = countTextImportLines(trimmed);
  if (isAdmin && lineCount >= 2) {
    const overLimit = lineCount > IMPORT_MAX_LINES;
    return {
      mode: "songlist",
      text: trimmed,
      buttonLabel: "导入",
      enterKeyHint: "enter",
      hint: "",
      hintTone: "",
      disabled: overLimit,
      lineCount,
      overLimit,
    };
  }
  return {
    mode: "search",
    query: trimmed.replace(/\s+/g, " "),
    buttonLabel: "搜索",
    enterKeyHint: "search",
    hint: "",
    hintTone: "",
    disabled: false,
    lineCount,
    overLimit: false,
  };
}

function importProviderLabel(provider) {
  if (provider === "netease") return "网易云音乐";
  if (provider === "qq") return "QQ 音乐";
  if (provider === "text") return "歌名列表";
  return "歌单导入";
}

function importStatusMeta(status) {
  switch (status) {
    case "matching": return { label: "匹配中", pillClass: "neutral", busy: true };
    case "paused": return { label: "已暂停", pillClass: "warn", busy: false };
    case "ready": return { label: "可确认", pillClass: "ok", busy: false };
    case "downloading": return { label: "下载中", pillClass: "sub-sup-pill", busy: true };
    case "done": return { label: "已完成", pillClass: "ok", busy: false };
    default: return { label: "处理中", pillClass: "neutral", busy: false };
  }
}

function importItemStateMeta(itemState) {
  switch (itemState) {
    case "pending": return { label: "匹配中", pillClass: "neutral" };
    case "in_library": return { label: "已在库", pillClass: "ok" };
    case "matched": return { label: "可下载", pillClass: "ok" };
    case "review": return { label: "需确认", pillClass: "warn" };
    case "not_found": return { label: "没找到", pillClass: "danger" };
    case "queued": return { label: "已入队", pillClass: "sub-sup-pill" };
    case "downloaded": return { label: "已下载", pillClass: "ok" };
    case "failed": return { label: "下载失败", pillClass: "danger" };
    case "skipped": return { label: "已跳过", pillClass: "neutral" };
    default: return { label: "未知", pillClass: "neutral" };
  }
}

function chartDownloadStateMeta(downloadState) {
  switch (downloadState) {
    case "pending": return { label: "匹配中", pillClass: "neutral" };
    case "review": return { label: "需确认", pillClass: "warn" };
    case "queued": return { label: "已入队", pillClass: "sub-sup-pill" };
    case "downloaded": return { label: "已下载", pillClass: "ok" };
    case "not_found": return { label: "没找到", pillClass: "danger" };
    default: return null;
  }
}

function shouldPollImport(imp) {
  return Boolean(imp && (imp.status === "matching" || imp.status === "paused" || imp.status === "downloading"));
}

function hasActiveImports(list) {
  return Array.isArray(list) && list.some((imp) => shouldPollImport(imp));
}

function pickHeadlineImport(list) {
  if (!Array.isArray(list) || !list.length) return null;
  const running = list.find((imp) => imp && (imp.status === "matching" || imp.status === "downloading"));
  if (running) return running;
  const paused = list.find((imp) => imp && imp.status === "paused");
  if (paused) return paused;
  const ready = list.find((imp) => imp && imp.status === "ready");
  if (ready) return ready;
  return null;
}

function shouldPollChartSongs(songs) {
  return Array.isArray(songs) && songs.some((s) => s && !s.in_library && (s.download_state === "pending" || s.download_state === "queued"));
}

function formatExistingImportNotice(res) {
  if (!res || !res.existing) return "";
  const added = Number(res.added);
  if (Number.isFinite(added) && added > 0) {
    return `歌单已更新，新增 ${added} 首`;
  }
  return "没有新增歌曲";
}

function importConfirmState(imp, selectedCount, createPlaylist, inLibraryCount) {
  const n = Number(selectedCount) || 0;
  const owned = Number(inLibraryCount) || 0;
  const status = imp && imp.status;
  if (n > 0) {
    const label = (status === "matching" || status === "paused")
      ? `先下载已匹配的 ${n} 首`
      : `确认下载 ${n} 首`;
    return { enabled: true, label, playlistOnly: false };
  }
  if (imp && !imp.playlist_id && createPlaylist && owned > 0) {
    return { enabled: true, label: `用已有的 ${owned} 首建歌单`, playlistOnly: true };
  }
  return { enabled: false, label: "确认下载 0 首", playlistOnly: false };
}

function importItemSignature(it) {
  const s = (it && it.song) || {};
  const m = (it && it.match) || null;
  const cands = Array.isArray(it && it.candidates) ? it.candidates : [];
  return JSON.stringify([
    it && it.position,
    it && it.state,
    it && it.reason,
    it && it.error,
    it && it.track_id,
    s.title,
    s.artist,
    s.album,
    s.duration_ms,
    s.cover_url,
    m ? [m.ref_id, m.apple_song_id, m.title, m.artist, m.album, m.duration_ms, m.storefront, m.cover_url, m.audio_traits] : null,
    cands.map((c) => [c.ref_id, c.apple_song_id, c.title, c.artist, c.album, c.duration_ms, c.storefront, c.cover_url, c.audio_traits]),
  ]);
}

function chartSongSignature(song, importId = "") {
  return JSON.stringify([
    song && song.ref_id,
    song && song.rank,
    song && song.title,
    song && song.artist,
    song && song.album,
    song && song.duration_ms,
    song && song.cover_url,
    Boolean(song && song.in_library),
    song && song.track_id,
    song && song.download_state,
    (song && song.download_state === "review") ? (importId || "") : "",
  ]);
}

function formatEtaText(seconds) {
  const n = Number(seconds);
  if (!Number.isFinite(n) || n <= 0) return "";
  if (n < 60) return "约剩不到 1 分钟";
  const mins = Math.ceil(n / 60);
  if (mins < 60) return `约剩 ${mins} 分钟`;
  const h = Math.floor(mins / 60);
  const rem = mins % 60;
  return rem ? `约剩 ${h} 小时 ${rem} 分钟` : `约剩 ${h} 小时`;
}

function formatImportProgress(imp) {
  if (!imp) return "";
  const total = Number(imp.total) || 0;
  const processed = Number(imp.processed) || 0;
  const counts = imp.counts || {};
  const eta = formatEtaText(imp.eta_seconds);
  if (imp.status === "matching") {
    return `已匹配 ${processed} / ${total} 首${eta ? `，${eta}` : ""}`;
  }
  if (imp.status === "paused") {
    return `匹配已暂停 · 已完成 ${processed} / ${total} 首`;
  }
  if (imp.status === "downloading") {
    const queued = Number(counts.queued) || 0;
    const downloaded = Number(counts.downloaded) || 0;
    const failed = Number(counts.failed) || 0;
    const parts = [`下载中 · 已下载 ${downloaded} 首`];
    if (queued > 0) parts.push(`排队 ${queued} 首`);
    if (failed > 0) parts.push(`失败 ${failed} 首`);
    return parts.join("，");
  }
  if (imp.status === "done") {
    const owned = (Number(counts.in_library) || 0) + (Number(counts.downloaded) || 0);
    const failed = Number(counts.failed) || 0;
    return `导入完成 · 共 ${total} 首，已有或已下载 ${owned} 首${failed ? `（失败 ${failed} 首）` : ""}`;
  }
  return `匹配完成 · 共 ${total} 首`;
}

function formatChartUpdatedAt(raw) {
  if (raw === null || raw === undefined || raw === "") return "";
  let ts = 0;
  if (typeof raw === "number" && Number.isFinite(raw)) {
    ts = raw > 1e12 ? raw : raw * 1000;
  } else {
    const asNum = Number(raw);
    if (Number.isFinite(asNum) && asNum > 0) ts = asNum > 1e12 ? asNum : asNum * 1000;
    else ts = Date.parse(String(raw));
  }
  if (!Number.isFinite(ts) || ts <= 0) return "";
  const d = new Date(ts);
  const diffSec = Math.floor((Date.now() - ts) / 1000);
  if (diffSec >= 0 && diffSec < 60) return "更新于 刚刚";
  if (diffSec >= 60 && diffSec < 3600) return `更新于 ${Math.floor(diffSec / 60)} 分钟前`;
  const pad = (v) => String(v).padStart(2, "0");
  const now = new Date();
  if (d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()) {
    return `更新于 今天 ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  return `更新于 ${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function countTextImportLines(text) {
  return String(text || "")
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean).length;
}

async function playLibraryTrackById(trackId) {
  if (!trackId) return false;
  try {
    const res = await apiFetch(`/api/library/tracks/${encodeURIComponent(trackId)}`);
    if (res && res.track) {
      player.playNow(res.track);
      return true;
    }
    toast("曲库中未找到这首歌", "warn");
    return false;
  } catch (err) {
    toast(err.message, "err");
    return false;
  }
}

function storefrontOptions(selected, { compact = false } = {}) {
  const known = DISCOVER_STOREFRONTS.some(([id]) => id === selected);
  const list = known || !selected ? DISCOVER_STOREFRONTS : [...DISCOVER_STOREFRONTS, [selected, `${selected} 区`]];
  return list.map(([id, label]) => {
    const text = compact ? (subStorefrontName(id) || label) : label;
    return `<option value="${esc(id)}" ${id === selected ? "selected" : ""}>${esc(text)}</option>`;
  }).join("");
}

/** Catalog artwork is served at any size; lists only need a small thumbnail. */
function thumbUrl(url, size = 120) {
  return String(url || "").replace(/\/\d+x\d+(?=[A-Za-z.\d]*\.(?:jpe?g|png|webp)(?:\?|$))/i, `/${size}x${size}`);
}

function traitPillHtml(traits) {
  const list = traits || [];
  if (list.includes("hi-res-lossless")) return `<span class="pill hires">Hi-Res</span>`;
  return list.includes("lossless") ? `<span class="pill lossless">无损</span>` : "";
}

function isNewSong(it) {
  return !it.in_library && !discoverQueued.has(it.ref_id);
}

/** Queue catalog songs for download. Returns true on success; errors are shown as a toast. */
async function enqueueCatalogSongs(items) {
  if (!items.length) return false;
  try {
    const payload = items.map(({ rank, in_library, ...song }) => song);
    const res = await apiFetch("/api/jobs/download", { method: "POST", body: { items: payload } });
    items.forEach((it) => discoverQueued.add(it.ref_id));
    const skipped = res.skipped ? `（跳过已存在 ${res.skipped} 首）` : "";
    toast(res.queued ? `已后台入队 ${res.queued} 首${skipped}` : "所选曲目均已在曲库中", "ok");
    pollJobBadge();
    return true;
  } catch (err) {
    toast(err.message, "err");
    return false;
  }
}

/** Tell the server which list is being viewed or played, so it can prepare track 1 or prefetch the next songs. */
async function sendPlayContext(songs, context, { prepareFirst = false } = {}) {
  try {
    await apiFetch("/api/me/play-context", {
      method: "POST",
      body: {
        ...context,
        prepare_first: prepareFirst,
        songs: songs.slice(0, 500).map((s) => ({ id: `am-song-${s.apple_song_id}`, isrc: s.isrc || "" })),
      },
    });
  } catch (_) {} // only costs the prefetching
}

/** Wait until a song that is already playing has been archived. Resolves to whether it made it into the library. */
async function followArchive(track) {
  const url = `/api/apple/ondemand/${encodeURIComponent(track.apple_song_id)}`;
  const deadline = Date.now() + 6 * 60 * 1000;
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    let res;
    try {
      res = await apiFetch(url);
    } catch (err) {
      if (err.status === 401) return false;
      continue;
    }
    if (res.state === "archiving") continue;
    if (res.track) player.adoptTrack(track, res.track);
    else {
      track.archiving = false;
      toast(`「${track.title}」入库失败，原因见「后台任务」`, "warn");
    }
    pollJobBadge();
    return Boolean(res.track);
  }
  return false;
}

/**
 * Play a catalog song in full, fetching it into the library on the way if needed. Playback starts before the song is
 * archived. Returns null on failure, else { archived }: a promise of whether the song is in the library.
 */
async function playCatalogSong(it, songs, context) {
  if (!it.in_library && !canOndemand()) {
    toast(ONDEMAND_DENIED, "warn");
    return null;
  }
  if (!it.in_library) toast("正在获取无损音频并入库…", "ok");
  player.listRequests += 1;
  const request = player.listRequests;
  const kind = context ? context.kind : "search";
  try {
    if (context) await sendPlayContext(songs, context, { prepareFirst: false });
    const params = new URLSearchParams({ storefront: it.storefront || "", context: kind });
    const res = await apiFetch(`/api/apple/ondemand/${encodeURIComponent(it.apple_song_id)}?${params}`, { method: "POST" });
    if (res.fetched) pollJobBadge();
    res.track.play_context = kind;
    let archived = Promise.resolve(true);
    if (res.stream_url.startsWith("/api/apple/")) { // not in the library yet
      Object.assign(res.track, { stream_url: res.stream_url, archiving: res.archiving });
      archived = res.archiving ? followArchive(res.track) : Promise.resolve(false);
    }
    // Fetching takes a while: do not interrupt what the user picked in the meantime.
    if (player.listRequests === request) player.playNow(res.track);
    else archived.then((ok) => { if (ok) toast(`「${res.track.title}」已入库`, "ok"); });
    return { archived };
  } catch (err) {
    toast(err.message, "err");
    return null;
  }
}

/**
 * Render catalog songs as rows. `selectable` adds a checkbox per song, otherwise the chart rank is shown.
 * `context` describes the album or playlist the songs are: { kind, key, storefront, album_id }.
 * Returns { selected(), select(predicate), refresh() }.
 */
function renderCatalogSongs(container, songs, { selectable = false, context = null, onChange = () => {} } = {}) {
  container.innerHTML = "";
  const rows = songs.map((it, i) => {
    const row = document.createElement("div");
    row.className = "catalog-row";
    const safeThumb = safeHttpsImgUrl(thumbUrl(it.cover_url));
    row.innerHTML = `
      ${selectable
        ? `<input type="checkbox" aria-label="选择 ${esc(it.title)}" />`
        : `<span class="catalog-rank">${it.rank || i + 1}</span>`}
      <div class="tr-main">
        <div class="tr-thumb">${safeThumb ? `<img src="${esc(safeThumb)}" loading="lazy" alt="" />` : "♫"}</div>
        <div class="tr-text">
          <div class="tr-title">${esc(it.title)}</div>
          <div class="tr-artist">${esc(it.artist)}</div>
        </div>
      </div>
      <div class="tr-album">${esc(it.album)}</div>
      <div class="catalog-badges">${traitPillHtml(it.audio_traits)}<span class="pill ok" data-owned>已在库</span></div>
      <div class="tr-dur">${fmtDurationMs(it.duration_ms)}</div>
      <div class="catalog-actions">
        <button class="icon-btn catalog-play" data-play type="button"></button>
        ${isAdminUser() ? `<button class="btn btn-sm" data-dl type="button"></button>` : ""}
      </div>
    `;
    const box = row.querySelector("input");
    const dl = row.querySelector("[data-dl]");
    const play = row.querySelector("[data-play]");
    let fetching = false;
    const refresh = () => {
      row.querySelector("[data-owned]").classList.toggle("hidden", !it.in_library || Boolean(dl));
      play.disabled = fetching;
      play.innerHTML = fetching ? `<span class="spinner sm" aria-hidden="true"></span>` : "▶";
      play.title = fetching ? "正在获取无损音频并入库…" : (it.in_library ? "播放" : "完整无损播放（自动入库）");
      play.setAttribute("aria-label", `${play.title}：${it.title}`);
      play.setAttribute("aria-busy", String(fetching));
      if (dl) {
        dl.disabled = fetching || !isNewSong(it);
        dl.textContent = it.in_library ? "已在库" : (discoverQueued.has(it.ref_id) ? "已入队" : "入库");
      }
      if (box && discoverQueued.has(it.ref_id)) box.checked = false;
      if (box) box.disabled = discoverQueued.has(it.ref_id);
    };
    if (box) {
      box.checked = isNewSong(it);
      box.addEventListener("change", onChange);
    }
    play.addEventListener("click", async () => {
      fetching = true;
      refresh();
      const wasNew = !it.in_library;
      const played = await playCatalogSong(it, songs, context);
      fetching = false;
      refresh();
      if (!played || !wasNew) return;
      if (box) box.checked = false;
      onChange();
      if (await played.archived) {
        it.in_library = true;
        refresh();
        onChange();
      }
    });
    if (dl) dl.addEventListener("click", async () => {
      dl.disabled = true;
      await enqueueCatalogSongs([it]);
      refresh();
      onChange();
    });
    refresh();
    container.appendChild(row);
    return { it, box, refresh };
  });
  return {
    selected: () => rows.filter((r) => r.box && r.box.checked).map((r) => r.it),
    select: (predicate) => rows.forEach((r) => { if (r.box && !r.box.disabled) r.box.checked = predicate(r.it); }),
    refresh: () => rows.forEach((r) => r.refresh()),
  };
}

function catalogCardHtml({ cover_url, title, badge = "", sub = "", note = "" }) {
  const safeCover = safeHttpsImgUrl(cover_url);
  return `
    <span class="album-art">${safeCover ? `<img src="${esc(safeCover)}" loading="lazy" alt="" />` : "♫"}</span>
    <span class="album-title">${esc(title)}</span>
    ${badge}
    ${sub ? `<span class="album-meta">${esc(sub)}</span>` : ""}
    ${note ? `<span class="album-meta">${esc(note)}</span>` : ""}
  `;
}

function appendCatalogCards(container, items, toHtml, onOpen) {
  items.forEach((item) => {
    const card = document.createElement("button");
    card.type = "button";
    card.className = "album-card catalog-card";
    card.innerHTML = toHtml(item);
    card.title = item.description || item.name;
    card.addEventListener("click", () => onOpen(item));
    container.appendChild(card);
  });
}

function playlistCardHtml(pl) {
  const curator = pl.curator_name || "Apple Music";
  return catalogCardHtml({
    cover_url: pl.cover_url,
    title: pl.name,
    badge: `<span class="pill ${pl.is_apple_music ? "curator" : "neutral"}">${esc(curator)}</span>`,
    note: pl.description,
  });
}

function albumCardHtml(alb) {
  const facts = [(alb.release_date || "").slice(0, 4), alb.track_count ? `${alb.track_count} 首` : ""].filter(Boolean);
  return catalogCardHtml({ cover_url: alb.cover_url, title: alb.name, sub: alb.artist_name, note: facts.join(" · ") });
}

async function renderDiscover(root) {
  const isAdmin = isAdminUser();
  const lensIcon = `<svg class="discover-omnibox-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.8-3.8"/></svg>`;
  root.innerHTML = `
    <div class="page-head discover-page-head">
      <h1 class="page-title">发现</h1>
    </div>

    <div class="discover-omnibox-wrap">
      <div class="discover-omnibox" id="discoverOmnibox">
        ${lensIcon}
        <textarea id="urlInput" class="discover-input" rows="1" enterkeyhint="search" autocomplete="off" spellcheck="false" aria-label="${isAdmin ? "搜歌名、歌手，或粘贴歌单链接、歌名列表" : "搜歌名、歌手，或粘贴 Apple Music 链接"}"></textarea>
        <button class="btn btn-primary discover-submit-btn" id="parseUrlBtn" type="button" aria-live="polite">搜索</button>
      </div>
      <div class="discover-input-hint hidden" id="discoverInputHint" aria-live="polite"></div>
      ${isAdmin ? `
        <div class="discover-songlist-bar hidden" id="discoverSongListBar">
          <input type="text" id="textImportName" class="discover-songlist-name" maxlength="120" placeholder="歌单名称（选填）" aria-label="歌单名称（选填）" />
          <div class="discover-songlist-meta">
            <span class="discover-songlist-count" id="textImportCount" aria-live="polite">已输入 0 / ${IMPORT_MAX_LINES} 首</span>
            <button class="btn btn-sm" id="textImportCancelBtn" type="button">取消</button>
          </div>
        </div>
        <div id="importTasksBar" class="import-tasks-bar hidden" aria-label="导入进度与最近记录"></div>
      ` : ""}
    </div>

    <div id="urlPreviewBox" class="discover-preview-slot"></div>

    <section id="discoverSearchBox" class="discover-search-box hidden" aria-label="搜索结果">
      <div class="discover-search-head">
        <h2 class="discover-search-title" id="discoverSearchTitle">搜索结果</h2>
        <div class="discover-search-controls">
          <select id="appleKindSelect" class="discover-search-select" aria-label="搜索类型">
            <option value="songs">单曲</option>
            <option value="playlists">歌单</option>
          </select>
          <select id="appleSfSelect" class="discover-search-select" aria-label="搜索地区">
            <option value="">自动选地区</option>
            ${storefrontOptions("")}
          </select>
          <button class="btn btn-sm" id="searchCloseBtn" type="button" aria-label="收起搜索结果">收起</button>
        </div>
      </div>
      <div id="appleSearchResults"></div>
    </section>

    <section class="discover-hub" id="discoverHub" aria-label="榜单与精选">
      <div class="discover-hub-bar">
        <div class="discover-source-tabs" id="discoverSourceTabs" role="tablist" aria-label="榜单来源">
          ${DISCOVER_SOURCES.map(([id, label]) => `<button class="discover-source-btn" data-source="${id}" role="tab" aria-selected="false" type="button">${esc(label)}</button>`).join("")}
        </div>
        <div class="discover-hub-right">
          <span class="discover-region" id="discoverAppleRegion">
            <select id="discoverSfSelect" class="discover-region-select" aria-label="逛榜地区"></select>
          </span>
          <span class="discover-chart-updated hidden" id="discoverChartUpdated"></span>
        </div>
      </div>
      <div class="discover-subtabs" id="discoverChips" role="tablist" aria-label="榜单分类">
        ${DISCOVER_CATEGORIES.map(([id, label]) => `<button class="discover-chip" data-cat="${id}" role="tab" aria-selected="false" type="button">${esc(label)}</button>`).join("")}
      </div>
      <div class="discover-subtabs hidden" id="discoverChartChips" role="tablist" aria-label="榜单列表"></div>
      <div class="discover-body" id="discoverBody"></div>
    </section>
  `;

  // ---- Shared view lifecycle & cleanup (strict root.isConnected + stopView + visibilitychange) ----
  const previewBox = $("urlPreviewBox");
  const searchBox = $("discoverSearchBox");
  const searchResultsEl = $("appleSearchResults");
  const canvas = root.closest(".main-canvas");
  let previewSeq = 0;
  let hubSeq = 0;
  let searchSeq = 0;
  let importPollTimer = null;
  let importListPollTimer = null;
  let chartPollTimer = null;
  let openImportState = null; // { id, imp, items, filter, returnTo, deleteConfirming, manualSearchPos, rowMap, panelEl }
  let openChartState = null; // { provider, chartId, data, providerWarning, importId, headerEl, bannerEl, listEl, rowMap }
  let recentImports = [];
  let importsExpanded = false;
  let lastSearchQuery = "";

  const clearImportPoll = () => {
    if (importPollTimer) {
      clearTimeout(importPollTimer);
      importPollTimer = null;
    }
  };

  const clearImportListPoll = () => {
    if (importListPollTimer) {
      clearTimeout(importListPollTimer);
      importListPollTimer = null;
    }
  };

  const clearChartPoll = () => {
    if (chartPollTimer) {
      clearTimeout(chartPollTimer);
      chartPollTimer = null;
    }
  };

  const needsSummaryListPoll = () => recentImports.some(
    (imp) => shouldPollImport(imp) && !(openImportState && openImportState.id === imp.id),
  );

  const scheduleImportPoll = () => {
    clearImportPoll();
    if (!root.isConnected || !previewBox.isConnected) return;
    if (!openImportState || !shouldPollImport(openImportState.imp)) return;
    if (typeof document !== "undefined" && document.visibilityState !== "visible") return;
    const targetId = openImportState.id;
    const seq = previewSeq;
    importPollTimer = setTimeout(async () => {
      importPollTimer = null;
      if (!root.isConnected || !previewBox.isConnected || seq !== previewSeq) return;
      if (!openImportState || openImportState.id !== targetId) return;
      if (typeof document !== "undefined" && document.visibilityState !== "visible") return;
      await refreshOpenImport({ silent: true });
    }, IMPORT_POLL_MS);
  };

  const scheduleImportListPoll = () => {
    clearImportListPoll();
    if (!isAdmin || !root.isConnected) return;
    if (!needsSummaryListPoll()) return;
    if (typeof document !== "undefined" && document.visibilityState !== "visible") return;
    importListPollTimer = setTimeout(async () => {
      importListPollTimer = null;
      if (!isAdmin || !root.isConnected) return;
      if (!needsSummaryListPoll()) return;
      if (typeof document !== "undefined" && document.visibilityState !== "visible") return;
      await loadImportsList({ fromPoll: true });
    }, IMPORT_LIST_POLL_MS);
  };

  const scheduleChartPoll = () => {
    clearChartPoll();
    if (!root.isConnected) return;
    if (!openChartState || !openChartState.listEl || !openChartState.listEl.isConnected) return;
    if (discoverSource !== openChartState.provider) return;
    if (!shouldPollChartSongs(openChartState.data && openChartState.data.songs)) return;
    if (typeof document !== "undefined" && document.visibilityState !== "visible") return;
    const targetProvider = openChartState.provider;
    const targetChartId = openChartState.chartId;
    const seq = hubSeq;
    chartPollTimer = setTimeout(async () => {
      chartPollTimer = null;
      if (!root.isConnected || seq !== hubSeq) return;
      if (!openChartState || openChartState.provider !== targetProvider || openChartState.chartId !== targetChartId) return;
      if (discoverSource !== targetProvider) return;
      if (typeof document !== "undefined" && document.visibilityState !== "visible") return;
      await refreshOpenChart();
    }, CHART_POLL_MS);
  };

  const onVisibilityChange = () => {
    if (!root.isConnected) {
      clearImportPoll();
      clearImportListPoll();
      clearChartPoll();
      return;
    }
    if (document.visibilityState === "visible") {
      if (openImportState && shouldPollImport(openImportState.imp)) {
        scheduleImportPoll();
      }
      if (needsSummaryListPoll()) {
        scheduleImportListPoll();
      }
      if (openChartState && shouldPollChartSongs(openChartState.data && openChartState.data.songs)) {
        scheduleChartPoll();
      }
    } else {
      clearImportPoll();
      clearImportListPoll();
      clearChartPoll();
    }
  };
  document.addEventListener("visibilitychange", onVisibilityChange);

  const phoneMedia = typeof window !== "undefined" && window.matchMedia ? window.matchMedia("(max-width: 700px)") : null;
  const updateOmniboxPlaceholder = () => {
    const inp = $("urlInput");
    if (!inp) return;
    const compact = Boolean(phoneMedia && phoneMedia.matches);
    inp.placeholder = isAdmin
      ? (compact ? "搜歌，或粘贴链接、歌名列表" : "搜歌名、歌手，或粘贴歌单链接、歌名列表")
      : (compact ? "搜歌，或粘贴 Apple Music 链接" : "搜歌名、歌手，或粘贴 Apple Music 链接");
  };
  if (phoneMedia) {
    if (phoneMedia.addEventListener) phoneMedia.addEventListener("change", updateOmniboxPlaceholder);
    else if (phoneMedia.addListener) phoneMedia.addListener(updateOmniboxPlaceholder);
  }

  state.viewCleanup = () => {
    previewSeq += 1;
    hubSeq += 1;
    searchSeq += 1;
    clearImportPoll();
    clearImportListPoll();
    clearChartPoll();
    openChartState = null;
    document.removeEventListener("visibilitychange", onVisibilityChange);
    if (phoneMedia) {
      if (phoneMedia.removeEventListener) phoneMedia.removeEventListener("change", updateOmniboxPlaceholder);
      else if (phoneMedia.removeListener) phoneMedia.removeListener(updateOmniboxPlaceholder);
    }
  };

  // ---- Ongoing / Recent Imports One-Line Bar + Expandable List (Admin only) ----
  const renderImportsBar = () => {
    const bar = $("importTasksBar");
    if (!bar || !isAdmin) return;
    if (!recentImports.length) {
      bar.classList.add("hidden");
      bar.innerHTML = "";
      return;
    }
    bar.classList.remove("hidden");

    // Preserve keyboard focus inside the bar across background poll refreshes.
    const activeEl = document.activeElement;
    let restoreFocusSel = "";
    if (activeEl && bar.contains(activeEl)) {
      if (activeEl.id === "importTasksToggleBtn") restoreFocusSel = "#importTasksToggleBtn";
      else if (activeEl.dataset && activeEl.dataset.importId) restoreFocusSel = `.import-task-pill[data-import-id="${CSS.escape(activeEl.dataset.importId)}"]`;
      else if (activeEl.classList.contains("import-summary-main")) restoreFocusSel = ".import-summary-main";
    }

    const headline = pickHeadlineImport(recentImports);
    let summaryHtml = "";
    if (headline && shouldPollImport(headline)) {
      const counts = headline.counts || {};
      const total = Number(headline.total) || 0;
      let done = Number(headline.processed) || 0;
      if (headline.status === "downloading") {
        done = (Number(counts.downloaded) || 0) + (Number(counts.in_library) || 0);
      }
      const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
      const prefix = headline.status === "paused" ? "已暂停" : "正在导入";
      summaryHtml = `
        <button type="button" class="import-summary-main" data-summary-open="${esc(headline.id)}">
          <span class="import-summary-label">${esc(prefix)}</span>
          <strong class="import-summary-name">${esc(headline.name || "未命名歌单")}</strong>
          <span class="import-summary-track" aria-hidden="true"><span class="import-summary-fill is-${esc(headline.status)}" style="width:${pct}%"></span></span>
          <span class="import-summary-ratio">${esc(`${done}/${total}`)}</span>
        </button>
      `;
    } else if (headline && headline.status === "ready") {
      summaryHtml = `
        <button type="button" class="import-summary-main is-ready" data-summary-open="${esc(headline.id)}">
          <span class="import-summary-dot" aria-hidden="true"></span>
          <strong class="import-summary-name">${esc(headline.name || "未命名歌单")}</strong>
          <span class="import-summary-note">已匹配完，等你确认</span>
        </button>
      `;
    } else {
      summaryHtml = `
        <button type="button" class="import-summary-main is-idle" data-summary-toggle>
          <span class="import-summary-idle">最近导入 ${recentImports.length} 个</span>
        </button>
      `;
    }

    const chevSvg = `<svg class="import-summary-chev" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4.5 6.25 8 9.75l3.5-3.5"/></svg>`;
    bar.innerHTML = `
      <div class="import-summary-row">
        ${summaryHtml}
        <button type="button" class="import-summary-toggle${importsExpanded ? " is-expanded" : ""}" id="importTasksToggleBtn" aria-expanded="${importsExpanded}" aria-controls="importTasksList">
          <span>${importsExpanded ? "收起" : "全部"}</span>
          ${chevSvg}
        </button>
      </div>
      <div class="import-tasks-list${importsExpanded ? "" : " hidden"}" id="importTasksList"></div>
    `;

    const summaryOpenBtn = bar.querySelector("[data-summary-open]");
    if (summaryOpenBtn) {
      summaryOpenBtn.addEventListener("click", () => openImportPreview(summaryOpenBtn.dataset.summaryOpen));
    }
    const toggleExpand = () => {
      importsExpanded = !importsExpanded;
      renderImportsBar();
    };
    const summaryToggleBtn = bar.querySelector("[data-summary-toggle]");
    if (summaryToggleBtn) summaryToggleBtn.addEventListener("click", toggleExpand);
    $("importTasksToggleBtn").addEventListener("click", toggleExpand);

    const listEl = $("importTasksList");
    recentImports.forEach((imp) => {
      const meta = importStatusMeta(imp.status);
      const isCurrent = openImportState && openImportState.id === imp.id;
      const counts = imp.counts || {};
      const subParts = [importProviderLabel(imp.provider)];
      if (imp.status === "matching" || imp.status === "paused") {
        subParts.push(`${Number(imp.processed) || 0}/${Number(imp.total) || 0}`);
      } else if (imp.status === "downloading") {
        const dlDone = (Number(counts.downloaded) || 0) + (Number(counts.in_library) || 0);
        subParts.push(`${dlDone}/${Number(imp.total) || 0}`);
      } else if (Number(counts.review) > 0 && imp.status !== "done") {
        subParts.push(`需确认 ${counts.review} 首`);
      } else if (Number(imp.total) > 0) {
        subParts.push(`${imp.total} 首`);
      }
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `import-task-pill${isCurrent ? " active" : ""}`;
      btn.dataset.importId = imp.id;
      btn.setAttribute("aria-pressed", String(Boolean(isCurrent)));
      btn.innerHTML = `
        <span class="import-task-name">${esc(imp.name || "未命名歌单")}</span>
        <span class="pill ${meta.pillClass}">${esc(meta.label)}</span>
        <span class="import-task-sub">${esc(subParts.join(" · "))}</span>
      `;
      btn.addEventListener("click", () => openImportPreview(imp.id));
      listEl.appendChild(btn);
    });

    if (restoreFocusSel) {
      bar.querySelector(restoreFocusSel)?.focus();
    }
  };

  const loadImportsList = async ({ fromPoll = false } = {}) => {
    if (!isAdmin) return;
    try {
      const res = await apiFetch("/api/playlist-imports");
      if (!root.isConnected) return;
      recentImports = Array.isArray(res.items) ? res.items : [];
      renderImportsBar();
      if (!fromPoll && activeImportId && !openImportState && recentImports.some((it) => it.id === activeImportId)) {
        openImportPreview(activeImportId, { scrollIntoView: false });
      }
      scheduleImportListPoll();
    } catch (_) {
      // Best-effort strip; do not block Discover if unavailable.
      if (fromPoll && root.isConnected) scheduleImportListPoll();
    }
  };

  const syncImportInList = (imp) => {
    if (!imp || !imp.id) return;
    const idx = recentImports.findIndex((x) => x.id === imp.id);
    if (idx >= 0) recentImports[idx] = imp;
    else recentImports.unshift(imp);
    renderImportsBar();
    scheduleImportListPoll();
  };

  const closePreview = ({ restoreScroll = false } = {}) => {
    clearImportPoll();
    const backScroll = restoreScroll && openImportState ? openImportState.returnTo : null;
    openImportState = null;
    activeImportId = null;
    previewSeq += 1;
    previewBox.innerHTML = "";
    renderImportsBar();
    scheduleImportListPoll();
    if (backScroll !== null && canvas) canvas.scrollTop = backScroll;
  };

  const closeSearchResults = () => {
    searchSeq += 1;
    lastSearchQuery = "";
    searchBox.classList.add("hidden");
    searchResultsEl.innerHTML = "";
  };

  // ---- Playlist Import Preview Panel (Admin only) ----
  const getUncheckedSet = (importId) => {
    if (!importUnchecked.has(importId)) importUnchecked.set(importId, new Set());
    return importUnchecked.get(importId);
  };

  const getExpandedReviewSet = (importId) => {
    if (!importExpandedReview.has(importId)) importExpandedReview.set(importId, new Set());
    return importExpandedReview.get(importId);
  };

  const selectedMatchedPositions = (st) => {
    const unchecked = getUncheckedSet(st.id);
    return (st.items || [])
      .filter((it) => it.state === "matched" && !unchecked.has(it.position))
      .map((it) => it.position);
  };

  const computeImportCounts = (imp, items) => {
    const c = (imp && imp.counts) || {};
    const byItems = { in_library: 0, matched: 0, review: 0, not_found: 0, pending: 0, queued: 0, downloaded: 0, failed: 0, skipped: 0 };
    (items || []).forEach((it) => {
      if (it && Object.prototype.hasOwnProperty.call(byItems, it.state)) byItems[it.state] += 1;
    });
    const pick = (k) => (typeof c[k] === "number" ? c[k] : byItems[k]);
    return {
      total: Number(imp && imp.total) || (items || []).length,
      in_library: pick("in_library"),
      matched: pick("matched"),
      review: pick("review"),
      not_found: pick("not_found"),
      pending: pick("pending"),
      queued: pick("queued"),
      downloaded: pick("downloaded"),
      failed: pick("failed"),
      skipped: byItems.skipped,
    };
  };

  const filterImportItems = (items, filter) => {
    if (filter === "all") return items;
    if (filter === "submitted") return items.filter((it) => it.state === "queued" || it.state === "downloaded" || it.state === "failed");
    return items.filter((it) => it.state === filter);
  };

  const renderImportPreview = ({ fromPoll = false } = {}) => {
    if (!openImportState || !previewBox.isConnected) return;
    const st = openImportState;
    const imp = st.imp;
    const items = st.items || [];
    const counts = computeImportCounts(imp, items);
    const unchecked = getUncheckedSet(st.id);
    const expanded = getExpandedReviewSet(st.id);
    const statusMeta = importStatusMeta(imp.status);
    const safeCover = safeHttpsImgUrl(imp.cover_url);
    const progressTotal = Math.max(1, Number(imp.total) || items.length || 1);
    const progressPct = imp.status === "done"
      ? 100
      : imp.status === "downloading"
        ? Math.min(100, Math.round(((counts.downloaded + counts.in_library) / progressTotal) * 100))
        : Math.min(100, Math.round(((Number(imp.processed) || 0) / progressTotal) * 100));

    // Preserve user edits to create-playlist toggle and name across background polls.
    if (!importCreatePlaylistDrafts.has(st.id)) {
      importCreatePlaylistDrafts.set(st.id, imp.kind !== "chart");
    }
    if (!importPlaylistNameDrafts.has(st.id)) {
      importPlaylistNameDrafts.set(st.id, imp.name || "");
    }
    const createPlChecked = importCreatePlaylistDrafts.get(st.id);
    const playlistNameVal = importPlaylistNameDrafts.get(st.id);

    const tabs = [
      { id: "all", label: "全部", count: counts.total },
      { id: "matched", label: "可下载", count: counts.matched },
      { id: "review", label: "需确认", count: counts.review },
      { id: "not_found", label: "没找到", count: counts.not_found },
      { id: "in_library", label: "库里已有", count: counts.in_library },
    ];
    const submittedCount = counts.queued + counts.downloaded + counts.failed;
    if (submittedCount > 0) tabs.push({ id: "submitted", label: "下载进度", count: submittedCount });
    if (counts.pending > 0) tabs.push({ id: "pending", label: "等待匹配", count: counts.pending });
    if (counts.skipped > 0) tabs.push({ id: "skipped", label: "已跳过", count: counts.skipped });

    if (!tabs.some((t) => t.id === st.filter)) st.filter = "all";

    const syncConfirmBar = () => {
      if (!openImportState || openImportState.id !== st.id) return;
      const curCounts = computeImportCounts(st.imp, st.items);
      const n = selectedMatchedPositions(st).length;
      const summaryEl = $("importSelSummary");
      if (summaryEl) summaryEl.textContent = `已勾选 ${n} / ${curCounts.matched} 首可下载`;
      const createCheckEl = $("importCreatePlaylistCheck");
      const createPl = createCheckEl ? Boolean(createCheckEl.checked) : Boolean(importCreatePlaylistDrafts.get(st.id));
      const cState = importConfirmState(st.imp, n, createPl, curCounts.in_library);
      const btn = $("importConfirmBtn");
      if (btn) {
        btn.disabled = !cState.enabled;
        btn.textContent = cState.label;
      }
    };

    // Build panel shell once per importId; subsequent updates patch in place without tearing down controls or rows.
    let panel = st.panelEl && st.panelEl.isConnected && st.panelEl.dataset.importId === st.id ? st.panelEl : null;
    if (!panel) {
      st.rowMap = new Map();
      st.headerActionsSig = "";
      st.coverSig = safeCover;
      previewBox.innerHTML = `
        <div class="preview-panel import-preview" data-import-id="${esc(st.id)}" data-import-status="${esc(imp.status)}">
          <div class="preview-head import-head">
            <div class="preview-cover" data-import-cover>${safeCover ? `<img src="${esc(safeCover)}" data-cover-fallback alt="" />` : "♫"}</div>
            <div class="row-item-main import-head-main">
              <div class="row-item-title">
                <span class="import-title-text">${esc(imp.name || "未命名歌单")}</span>
                <span class="pill neutral" data-import-provider-pill>${esc(importProviderLabel(imp.provider))}</span>
                <span class="pill ${statusMeta.pillClass}" data-import-status-pill>${statusMeta.busy ? `<span class="spinner sm" aria-hidden="true"></span>` : ""}${esc(statusMeta.label)}</span>
                <span class="pill ok${imp.playlist_id ? "" : " hidden"}" data-import-playlist-pill>已建歌单</span>
              </div>
              <div class="import-progress-text" role="status">${esc(formatImportProgress(imp))}</div>
              <div class="import-progress-track" aria-hidden="true">
                <div class="import-progress-fill is-${esc(imp.status)}" style="width:${progressPct}%"></div>
              </div>
            </div>
            <div class="row-actions import-head-actions" data-import-head-actions></div>
          </div>

          <div class="callout warn import-warning${imp.warning ? "" : " hidden"}" role="alert" data-import-warning>${esc(imp.warning || "")}</div>

          <div class="import-controls">
            <div class="discover-chips import-filter-chips" data-import-tabs role="tablist" aria-label="导入曲目分类筛选"></div>
            <div class="import-sel-bar hidden" data-import-sel-bar>
              <span class="import-sel-summary" id="importSelSummary"></span>
              <div class="row-actions">
                <button class="btn btn-sm" id="importSelectAllBtn" type="button">全选可下载</button>
                <button class="btn btn-sm" id="importSelectNoneBtn" type="button">全不选</button>
              </div>
            </div>
          </div>

          <div class="import-items-list" id="importItemsList"></div>

          <div class="import-footer">
            <div class="import-playlist-opts">
              <label class="import-playlist-toggle">
                <input type="checkbox" id="importCreatePlaylistCheck" ${createPlChecked ? "checked" : ""} />
                <span>同时建同名歌单</span>
              </label>
              <input type="text" id="importPlaylistNameInput" class="import-playlist-name" value="${esc(playlistNameVal)}" maxlength="120" placeholder="歌单名称" aria-label="歌单名称" ${createPlChecked ? "" : "disabled"} />
            </div>
            <div class="import-footer-actions">
              <button class="btn btn-primary" id="importConfirmBtn" type="button"></button>
            </div>
          </div>
        </div>
      `;
      panel = previewBox.querySelector(".import-preview");
      st.panelEl = panel;
      bindCoverImageFallbacks(panel.querySelector("[data-import-cover]"));

      $("importSelectAllBtn").addEventListener("click", () => {
        unchecked.clear();
        panel.querySelectorAll("[data-import-check]").forEach((cb) => { cb.checked = true; });
        syncConfirmBar();
      });
      $("importSelectNoneBtn").addEventListener("click", () => {
        st.items.filter((it) => it.state === "matched").forEach((it) => unchecked.add(it.position));
        panel.querySelectorAll("[data-import-check]").forEach((cb) => { cb.checked = false; });
        syncConfirmBar();
      });

      const createCheck = $("importCreatePlaylistCheck");
      const nameInput = $("importPlaylistNameInput");
      createCheck.addEventListener("change", () => {
        importCreatePlaylistDrafts.set(st.id, createCheck.checked);
        nameInput.disabled = !createCheck.checked;
        syncConfirmBar();
      });
      nameInput.addEventListener("input", () => {
        importPlaylistNameDrafts.set(st.id, nameInput.value);
      });

      $("importConfirmBtn").addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        const positions = selectedMatchedPositions(st);
        const curCounts = computeImportCounts(st.imp, st.items);
        const createPl = Boolean(createCheck.checked);
        const cState = importConfirmState(st.imp, positions.length, createPl, curCounts.in_library);
        if (!cState.enabled) return;
        const plName = nameInput.value.trim() || st.imp.name || "导入歌单";
        btn.disabled = true;
        btn.textContent = "正在提交…";
        try {
          const res = await apiFetch(`/api/playlist-imports/${encodeURIComponent(st.id)}/confirm`, {
            method: "POST",
            body: {
              positions,
              create_playlist: createPl,
              playlist_name: plName,
            },
          });
          if (!root.isConnected || !openImportState || openImportState.id !== st.id) return;
          const skippedNote = res.skipped ? `（跳过 ${res.skipped} 首）` : "";
          const plNote = createPl && res.playlist_id ? `，已同步歌单「${plName}」` : "";
          if (res.queued) {
            toast(`已提交下载 ${res.queued} 首${skippedNote}${plNote}`, "ok");
          } else if (cState.playlistOnly && res.playlist_id) {
            toast(`已用库里已有的 ${curCounts.in_library} 首创建歌单「${plName}」`, "ok");
          } else {
            toast(`已确认${skippedNote}${plNote}`, "ok");
          }
          pollJobBadge();
          if (res.import) {
            st.imp = res.import;
            syncImportInList(res.import);
          }
          await refreshOpenImport({ silent: false });
        } catch (err) {
          toast(err.message, "err");
          syncConfirmBar();
        }
      });
    }

    // ---- Patch header, warning, tabs, selection bar & footer in place ----
    panel.dataset.importStatus = imp.status || "";
    const titleEl = panel.querySelector(".import-title-text");
    const wantTitle = imp.name || "未命名歌单";
    if (titleEl && titleEl.textContent !== wantTitle) titleEl.textContent = wantTitle;

    if (st.coverSig !== safeCover) {
      st.coverSig = safeCover;
      const covBox = panel.querySelector("[data-import-cover]");
      if (covBox) {
        covBox.innerHTML = safeCover ? `<img src="${esc(safeCover)}" data-cover-fallback alt="" />` : "♫";
        bindCoverImageFallbacks(covBox);
      }
    }

    const statusPill = panel.querySelector("[data-import-status-pill]");
    if (statusPill && statusPill.dataset.statusKey !== `${imp.status}|${statusMeta.busy}`) {
      statusPill.dataset.statusKey = `${imp.status}|${statusMeta.busy}`;
      statusPill.className = `pill ${statusMeta.pillClass}`;
      statusPill.innerHTML = `${statusMeta.busy ? `<span class="spinner sm" aria-hidden="true"></span>` : ""}${esc(statusMeta.label)}`;
    }
    const plPill = panel.querySelector("[data-import-playlist-pill]");
    if (plPill) plPill.classList.toggle("hidden", !imp.playlist_id);

    const progTxt = panel.querySelector(".import-progress-text");
    const wantProg = formatImportProgress(imp);
    if (progTxt && progTxt.textContent !== wantProg) progTxt.textContent = wantProg;
    const progFill = panel.querySelector(".import-progress-fill");
    if (progFill) {
      progFill.className = `import-progress-fill is-${imp.status || "matching"}`;
      progFill.style.width = `${progressPct}%`;
    }

    const warnEl = panel.querySelector("[data-import-warning]");
    if (warnEl) {
      const wantWarn = imp.warning || "";
      if (warnEl.textContent !== wantWarn) warnEl.textContent = wantWarn;
      warnEl.classList.toggle("hidden", !wantWarn);
    }

    const canRematch = (counts.not_found + counts.failed) > 0 && imp.status !== "matching";
    const headActionsSig = `${canRematch}|${Boolean(st.deleteConfirming)}`;
    if (st.headerActionsSig !== headActionsSig) {
      st.headerActionsSig = headActionsSig;
      const headActions = panel.querySelector("[data-import-head-actions]");
      headActions.innerHTML = `
        ${canRematch ? `<button class="btn btn-sm" id="importRematchBtn" type="button">重新匹配</button>` : ""}
        ${st.deleteConfirming
          ? `<button class="btn btn-sm btn-danger" id="importDeleteConfirmBtn" type="button">确认删除</button>
             <button class="btn btn-sm" id="importDeleteCancelBtn" type="button">取消</button>`
          : `<button class="btn btn-sm btn-danger-ghost" id="importDeleteBtn" type="button">删除记录</button>`}
        <button class="icon-btn" id="importCloseBtn" type="button" title="收起" aria-label="收起导入预览">✕</button>
      `;
      $("importCloseBtn").addEventListener("click", () => closePreview({ restoreScroll: true }));
      if ($("importRematchBtn")) {
        $("importRematchBtn").addEventListener("click", async (e) => {
          const btn = e.currentTarget;
          btn.disabled = true;
          try {
            const res = await apiFetch(`/api/playlist-imports/${encodeURIComponent(st.id)}/rematch`, { method: "POST" });
            if (!root.isConnected || !openImportState || openImportState.id !== st.id) return;
            if (res.import) {
              st.imp = res.import;
              syncImportInList(res.import);
            }
            toast("已开始重新匹配未找到和失败的曲目", "ok");
            await refreshOpenImport({ silent: false });
          } catch (err) {
            btn.disabled = false;
            toast(err.message, "err");
          }
        });
      }
      if ($("importDeleteBtn")) {
        $("importDeleteBtn").addEventListener("click", () => {
          st.deleteConfirming = true;
          renderImportPreview();
        });
      }
      if ($("importDeleteCancelBtn")) {
        $("importDeleteCancelBtn").addEventListener("click", () => {
          st.deleteConfirming = false;
          renderImportPreview();
        });
      }
      if ($("importDeleteConfirmBtn")) {
        $("importDeleteConfirmBtn").addEventListener("click", async (e) => {
          const btn = e.currentTarget;
          btn.disabled = true;
          try {
            await apiFetch(`/api/playlist-imports/${encodeURIComponent(st.id)}`, { method: "DELETE" });
            clearImportPoll();
            const deletedId = st.id;
            openImportState = null;
            activeImportId = null;
            recentImports = recentImports.filter((x) => x.id !== deletedId);
            importUnchecked.delete(deletedId);
            importExpandedReview.delete(deletedId);
            importPlaylistNameDrafts.delete(deletedId);
            importCreatePlaylistDrafts.delete(deletedId);
            previewBox.innerHTML = "";
            renderImportsBar();
            scheduleImportListPoll();
            toast("已删除导入记录（不影响已有歌曲和歌单）", "ok");
          } catch (err) {
            btn.disabled = false;
            toast(err.message, "err");
          }
        });
      }
    }

    // Reconcile filter chips in place without destroying existing chip buttons
    const tabsEl = panel.querySelector("[data-import-tabs]");
    const tabIdSet = new Set(tabs.map((t) => t.id));
    Array.from(tabsEl.querySelectorAll("[data-import-filter]")).forEach((el) => {
      if (!tabIdSet.has(el.dataset.importFilter)) el.remove();
    });
    tabs.forEach((t, idx) => {
      let chip = tabsEl.querySelector(`[data-import-filter="${t.id}"]`);
      if (!chip) {
        chip = document.createElement("button");
        chip.type = "button";
        chip.className = "discover-chip";
        chip.dataset.importFilter = t.id;
        chip.setAttribute("role", "tab");
        chip.addEventListener("click", () => {
          st.filter = t.id;
          if (st.filter === "review" && expanded.size === 0) {
            const firstReview = st.items.find((it) => it.state === "review");
            if (firstReview) expanded.add(firstReview.position);
          }
          renderImportPreview();
        });
        const refNode = tabsEl.children[idx] || null;
        tabsEl.insertBefore(chip, refNode);
      }
      const isAct = st.filter === t.id;
      chip.classList.toggle("active", isAct);
      chip.setAttribute("aria-selected", String(isAct));
      const lbl = `${t.label} (${t.count})`;
      if (chip.textContent !== lbl) chip.textContent = lbl;
    });

    const visibleItems = filterImportItems(items, st.filter);
    const hasVisibleMatched = visibleItems.some((it) => it.state === "matched");
    const selBar = panel.querySelector("[data-import-sel-bar]");
    if (selBar) selBar.classList.toggle("hidden", !hasVisibleMatched);
    syncConfirmBar();

    // ---- Helper: build a single ImportItem DOM node ----
    const buildImportItemNode = (it) => {
      const song = it.song || {};
      const match = it.match || null;
      const candidates = Array.isArray(it.candidates) ? it.candidates : [];
      const sMeta = importItemStateMeta(it.state);
      const cover = safeHttpsImgUrl((match && match.cover_url) || song.cover_url);
      const isMatched = it.state === "matched";
      const isReview = it.state === "review";
      const isNotFound = it.state === "not_found";
      const isSkipped = it.state === "skipped";
      const isInLib = it.state === "in_library";
      const isExpanded = isReview && expanded.has(it.position);
      const isSearchOpen = st.manualSearchPos === it.position;

      const card = document.createElement("div");
      card.className = `import-item${isSkipped ? " is-skipped" : ""}${isExpanded ? " is-expanded" : ""}`;
      card.dataset.position = String(it.position);
      card.dataset.itemState = it.state || "";

      const matchSubParts = [];
      if (match) {
        if (match.album) matchSubParts.push(match.album);
        if (match.duration_ms) matchSubParts.push(fmtDurationMs(match.duration_ms));
      }
      const sourceSubParts = [song.artist || "未知歌手"];
      if (song.album) sourceSubParts.push(song.album);
      if (song.duration_ms) sourceSubParts.push(fmtDurationMs(song.duration_ms));

      card.innerHTML = `
        <div class="import-item-main-row">
          <div class="import-item-lead">
            ${isMatched
              ? `<label class="check-hit"><input type="checkbox" data-import-check="${it.position}" aria-label="勾选下载 ${esc(song.title)}" ${unchecked.has(it.position) ? "" : "checked"} /></label>`
              : `<span class="import-item-pos">${Number(it.position) + 1}</span>`}
          </div>
          <div class="tr-main import-item-song">
            <div class="tr-thumb">${cover ? `<img src="${esc(cover)}" data-cover-fallback loading="lazy" alt="" />` : "♫"}</div>
            <div class="tr-text">
              <div class="tr-title">${esc(song.title || "未知歌曲")}</div>
              <div class="tr-artist">${esc(sourceSubParts.join(" · "))}</div>
              ${match && (isMatched || it.state === "queued" || it.state === "downloaded")
                ? `<div class="import-match-line">匹配：${esc(match.title)} — ${esc(match.artist)}${matchSubParts.length ? ` · ${esc(matchSubParts.join(" · "))}` : ""}</div>`
                : ""}
              ${it.reason ? `<div class="import-reason-line">${esc(it.reason)}</div>` : ""}
              ${it.error ? `<div class="import-error-line">${esc(it.error)}</div>` : ""}
            </div>
          </div>
          <div class="import-item-badges">
            ${match && match.storefront ? `<span class="pill neutral">${esc(subStorefrontName(match.storefront))}</span>` : ""}
            ${match ? traitPillHtml(match.audio_traits) : ""}
            <span class="pill ${sMeta.pillClass}">${esc(sMeta.label)}</span>
          </div>
          <div class="import-item-actions">
            ${isInLib && it.track_id ? `<button class="icon-btn import-play-btn" data-act="play" type="button" title="播放" aria-label="播放：${esc(song.title)}">▶</button>` : ""}
            ${isReview ? `<button class="btn btn-sm${isExpanded ? " btn-primary" : ""}" data-act="toggle-review" type="button" aria-expanded="${isExpanded}">${isExpanded ? "收起候选" : `查看候选${candidates.length ? ` (${candidates.length})` : ""}`}</button>` : ""}
            ${(isNotFound || isReview) ? `<button class="btn btn-sm" data-act="search" type="button" aria-expanded="${isSearchOpen}">${isSearchOpen ? "关闭搜索" : "手动搜索"}</button>` : ""}
            ${(isNotFound || isReview || isMatched) ? `<button class="btn btn-sm" data-act="skip" type="button">跳过</button>` : ""}
            ${isSkipped ? `<button class="btn btn-sm" data-act="restore" type="button">恢复</button>` : ""}
          </div>
        </div>
        ${isExpanded ? `<div class="import-candidates" data-candidates-box></div>` : ""}
        ${isSearchOpen ? `<div class="import-manual-search" data-manual-search-box></div>` : ""}
      `;

      const cb = card.querySelector("[data-import-check]");
      if (cb) {
        cb.addEventListener("change", () => {
          if (cb.checked) unchecked.delete(it.position);
          else unchecked.add(it.position);
          syncConfirmBar();
        });
      }

      const playBtn = card.querySelector('[data-act="play"]');
      if (playBtn) playBtn.addEventListener("click", () => playLibraryTrackById(it.track_id));

      const reviewBtn = card.querySelector('[data-act="toggle-review"]');
      if (reviewBtn) {
        reviewBtn.addEventListener("click", () => {
          if (expanded.has(it.position)) expanded.delete(it.position);
          else expanded.add(it.position);
          renderImportPreview();
        });
      }

      const searchToggleBtn = card.querySelector('[data-act="search"]');
      if (searchToggleBtn) {
        searchToggleBtn.addEventListener("click", () => {
          st.manualSearchPos = isSearchOpen ? null : it.position;
          renderImportPreview();
          if (!isSearchOpen) {
            setTimeout(() => {
              panel.querySelector(`.import-item[data-position="${it.position}"] .import-manual-input`)?.focus();
            }, 20);
          }
        });
      }

      const patchItem = async (btn, payload, okMsg) => {
        btn.disabled = true;
        try {
          const res = await apiFetch(
            `/api/playlist-imports/${encodeURIComponent(st.id)}/items/${encodeURIComponent(it.position)}`,
            { method: "PATCH", body: payload },
          );
          if (!root.isConnected || !openImportState || openImportState.id !== st.id) return;
          if (res.import) {
            st.imp = res.import;
            syncImportInList(res.import);
          }
          if (res.item) {
            const idx = st.items.findIndex((x) => x.position === res.item.position);
            if (idx >= 0) st.items[idx] = res.item;
            if (res.item.state === "matched") {
              unchecked.delete(res.item.position);
              expanded.delete(res.item.position);
              if (st.manualSearchPos === res.item.position) st.manualSearchPos = null;
            }
          }
          if (okMsg) toast(okMsg, "ok");
          renderImportPreview();
          scheduleImportPoll();
        } catch (err) {
          btn.disabled = false;
          toast(err.message, "err");
        }
      };

      const skipBtn = card.querySelector('[data-act="skip"]');
      if (skipBtn) {
        skipBtn.addEventListener("click", () => {
          patchItem(skipBtn, { skip: true }, `已跳过「${song.title || "曲目"}」`);
        });
      }
      const restoreBtn = card.querySelector('[data-act="restore"]');
      if (restoreBtn) {
        restoreBtn.addEventListener("click", () => {
          patchItem(restoreBtn, { skip: false }, `已恢复「${song.title || "曲目"}」`);
        });
      }

      if (isExpanded) {
        const candBox = card.querySelector("[data-candidates-box]");
        candBox.innerHTML = `
          <div class="import-candidates-head">
            <span>请选择最匹配的版本${it.reason ? `（${esc(it.reason)}）` : ""}</span>
          </div>
          <div class="import-candidates-list"></div>
        `;
        const candList = candBox.querySelector(".import-candidates-list");
        if (!candidates.length) {
          candList.innerHTML = `<div class="empty-state sm">暂无自动候选，可点击上方「手动搜索」查找或「跳过」。</div>`;
        } else {
          candidates.slice(0, 5).forEach((cand) => {
            const cCover = safeHttpsImgUrl(cand.cover_url);
            const metaBits = [];
            if (cand.album) metaBits.push(`专辑：${cand.album}`);
            if (cand.duration_ms) metaBits.push(fmtDurationMs(cand.duration_ms));
            if (cand.release_date) metaBits.push(String(cand.release_date).slice(0, 4));
            const cRow = document.createElement("div");
            cRow.className = "import-cand-row";
            cRow.innerHTML = `
              <div class="tr-main">
                <div class="tr-thumb">${cCover ? `<img src="${esc(cCover)}" data-cover-fallback loading="lazy" alt="" />` : "♫"}</div>
                <div class="tr-text">
                  <div class="tr-title">${esc(cand.title)} — ${esc(cand.artist)}</div>
                  <div class="tr-artist">${esc(metaBits.join(" · "))}</div>
                </div>
              </div>
              <div class="import-cand-right">
                ${cand.storefront ? `<span class="pill neutral">${esc(subStorefrontName(cand.storefront))}</span>` : ""}
                ${traitPillHtml(cand.audio_traits)}
                <button class="btn btn-sm btn-primary" type="button">选定这首</button>
              </div>
            `;
            cRow.querySelector("button").addEventListener("click", (e) => {
              patchItem(e.currentTarget, { song: cand }, `已选定「${cand.title}」`);
            });
            candList.appendChild(cRow);
          });
        }
      }

      if (isSearchOpen) {
        const msBox = card.querySelector("[data-manual-search-box]");
        const defaultQuery = [song.title, song.artist].filter(Boolean).join(" ");
        msBox.innerHTML = `
          <div class="toolbar import-manual-bar">
            <input type="text" class="grow import-manual-input" value="${esc(defaultQuery)}" placeholder="输入歌名或歌手搜索" aria-label="手动搜索曲目" />
            <select class="import-manual-sf" aria-label="搜索区服">
              <option value="">自动区服</option>
              ${storefrontOptions("")}
            </select>
            <button class="btn btn-sm btn-primary" data-ms-go type="button">搜索</button>
          </div>
          <div class="import-manual-results"></div>
        `;
        const qInp = msBox.querySelector(".import-manual-input");
        const sfSel = msBox.querySelector(".import-manual-sf");
        const goBtn = msBox.querySelector("[data-ms-go]");
        const resBox = msBox.querySelector(".import-manual-results");
        let msSeq = 0;

        const doManualSearch = async () => {
          const q = qInp.value.trim();
          if (!q) return;
          const seq = ++msSeq;
          resBox.innerHTML = `<div class="empty-state sm">正在搜索…</div>`;
          try {
            const r = await apiFetch(`/api/apple/search?q=${encodeURIComponent(q)}&kind=songs&storefront=${encodeURIComponent(sfSel.value)}&limit=8`);
            if (seq !== msSeq || !resBox.isConnected) return;
            const hits = Array.isArray(r.items) ? r.items : [];
            if (!hits.length) {
              resBox.innerHTML = `<div class="empty-state sm">没有找到相关歌曲，试试换个关键词。</div>`;
              return;
            }
            resBox.innerHTML = "";
            hits.forEach((cand) => {
              const cCover = safeHttpsImgUrl(cand.cover_url);
              const bits = [cand.album, cand.duration_ms ? fmtDurationMs(cand.duration_ms) : ""].filter(Boolean);
              const row = document.createElement("div");
              row.className = "import-cand-row";
              row.innerHTML = `
                <div class="tr-main">
                  <div class="tr-thumb">${cCover ? `<img src="${esc(cCover)}" data-cover-fallback loading="lazy" alt="" />` : "♫"}</div>
                  <div class="tr-text">
                    <div class="tr-title">${esc(cand.title)} — ${esc(cand.artist)}</div>
                    <div class="tr-artist">${esc(bits.join(" · "))}</div>
                  </div>
                </div>
                <div class="import-cand-right">
                  ${cand.storefront ? `<span class="pill neutral">${esc(subStorefrontName(cand.storefront))}</span>` : ""}
                  ${traitPillHtml(cand.audio_traits)}
                  <button class="btn btn-sm btn-primary" type="button">选定这首</button>
                </div>
              `;
              row.querySelector("button").addEventListener("click", (e) => {
                patchItem(e.currentTarget, { song: cand }, `已选定「${cand.title}」`);
              });
              resBox.appendChild(row);
            });
            bindCoverImageFallbacks(resBox);
          } catch (err) {
            if (seq === msSeq && resBox.isConnected) {
              resBox.innerHTML = `<div class="callout">${esc(err.message)}</div>`;
            }
          }
        };
        goBtn.addEventListener("click", doManualSearch);
        qInp.addEventListener("keydown", (e) => { if (e.key === "Enter") doManualSearch(); });
      }

      bindCoverImageFallbacks(card);
      return card;
    };

    // ---- Per-position incremental reconciliation (no full list rebuild on poll) ----
    const listBox = $("importItemsList");
    const prevScrollTop = listBox.scrollTop;
    const rowMap = st.rowMap || (st.rowMap = new Map());

    if (!visibleItems.length) {
      rowMap.clear();
      const emptyHints = {
        matched: "当前没有待勾选下载的曲目。",
        review: "当前没有需要手动确认的曲目。",
        not_found: "没有未找到的曲目。",
        in_library: "歌单中暂时没有曲库已有的曲目。",
        submitted: "还没有已提交下载的曲目。",
        pending: "所有曲目都已处理完成。",
        skipped: "没有已跳过的曲目。",
        all: "这份歌单里没有曲目。",
      };
      const emptyText = emptyHints[st.filter] || "暂无曲目";
      const existingEmpty = listBox.querySelector(":scope > .empty-state");
      if (!existingEmpty || listBox.children.length !== 1 || existingEmpty.textContent !== emptyText) {
        listBox.innerHTML = `<div class="empty-state">${esc(emptyText)}</div>`;
      }
      return;
    }

    // Clear empty placeholder if present
    listBox.querySelectorAll(":scope > .empty-state").forEach((el) => el.remove());

    // Remove rows that are no longer visible under the active filter
    const visiblePosSet = new Set(visibleItems.map((it) => it.position));
    Array.from(rowMap.entries()).forEach(([pos, rec]) => {
      if (!visiblePosSet.has(pos)) {
        rec.el.remove();
        rowMap.delete(pos);
      }
    });

    // Diff visible items in order
    visibleItems.forEach((it, idx) => {
      const pos = it.position;
      const sig = importItemSignature(it);
      const wantExpanded = it.state === "review" && expanded.has(pos);
      const wantSearchOpen = st.manualSearchPos === pos;
      const existing = rowMap.get(pos);

      if (existing && existing.el.parentElement === listBox) {
        // Protect rows actively in manual search or with expanded candidates from rebuild
        // unless their state or toggle state actually changed.
        const preserveInteractiveRow = (existing.searchOpen || existing.expanded)
          && existing.state === it.state
          && existing.expanded === wantExpanded
          && existing.searchOpen === wantSearchOpen;

        if (preserveInteractiveRow) {
          // Leave DOM node untouched (keeps manual search input/results & expanded candidates intact).
        } else if (existing.sig === sig && existing.expanded === wantExpanded && existing.searchOpen === wantSearchOpen) {
          // Data & UI toggles unchanged: keep exact DOM node; sync checkbox if matched.
          if (it.state === "matched") {
            const cb = existing.el.querySelector("[data-import-check]");
            if (cb) cb.checked = !unchecked.has(pos);
          }
        } else {
          // Rebuild ONLY this single row, preserving focus if it was inside this row.
          const activeEl = document.activeElement;
          const hadFocus = Boolean(activeEl && existing.el.contains(activeEl));
          const focusAct = hadFocus ? (activeEl.dataset && activeEl.dataset.act) : "";
          const focusWasCheck = Boolean(hadFocus && activeEl.hasAttribute && activeEl.hasAttribute("data-import-check"));
          const newEl = buildImportItemNode(it);
          existing.el.replaceWith(newEl);
          rowMap.set(pos, { el: newEl, sig, state: it.state, expanded: wantExpanded, searchOpen: wantSearchOpen });
          if (hadFocus) {
            const restoreTarget = focusWasCheck
              ? newEl.querySelector("[data-import-check]")
              : (focusAct ? newEl.querySelector(`[data-act="${focusAct}"]`) : null);
            restoreTarget?.focus();
          }
        }
        // Keep DOM order aligned without moving rows that are already in place
        const curEl = rowMap.get(pos).el;
        const expectedAtIdx = listBox.children[idx];
        if (expectedAtIdx !== curEl) {
          listBox.insertBefore(curEl, expectedAtIdx || null);
        }
      } else {
        const newEl = buildImportItemNode(it);
        const refNode = listBox.children[idx] || null;
        listBox.insertBefore(newEl, refNode);
        rowMap.set(pos, { el: newEl, sig, state: it.state, expanded: wantExpanded, searchOpen: wantSearchOpen });
      }
    });

    if (prevScrollTop > 0 && listBox.scrollTop !== prevScrollTop) {
      listBox.scrollTop = prevScrollTop;
    }
  };

  const refreshOpenImport = async ({ silent = false } = {}) => {
    if (!openImportState) return;
    const targetId = openImportState.id;
    const seq = previewSeq;
    try {
      const res = await apiFetch(`/api/playlist-imports/${encodeURIComponent(targetId)}`);
      if (seq !== previewSeq || !root.isConnected || !previewBox.isConnected) return;
      if (!openImportState || openImportState.id !== targetId) return;
      openImportState.imp = res.import;
      openImportState.items = Array.isArray(res.items) ? res.items : [];
      syncImportInList(res.import);
      renderImportPreview({ fromPoll: silent });
      scheduleImportPoll();
    } catch (err) {
      if (seq !== previewSeq || !root.isConnected) return;
      if (!silent) previewBox.innerHTML = `<div class="callout">${esc(err.message)}</div>`;
      else scheduleImportPoll();
    }
  };

  const openImportPreview = async (importId, { initialTab = null, scrollIntoView = true, returnTo = null } = {}) => {
    if (!isAdmin || !importId) return;
    clearImportPoll();
    const seq = ++previewSeq;
    activeImportId = importId;
    if (scrollIntoView) previewBox.scrollIntoView({ block: "start", behavior: "smooth" });
    previewBox.innerHTML = `<div class="empty-state">正在加载导入预览…</div>`;
    try {
      const res = await apiFetch(`/api/playlist-imports/${encodeURIComponent(importId)}`);
      if (seq !== previewSeq || !root.isConnected || !previewBox.isConnected) return;
      const imp = res.import;
      const items = Array.isArray(res.items) ? res.items : [];
      const defaultTab = initialTab || "all";
      openImportState = {
        id: imp.id,
        imp,
        items,
        filter: defaultTab,
        returnTo,
        deleteConfirming: false,
        manualSearchPos: null,
        rowMap: new Map(),
        panelEl: null,
        headerActionsSig: "",
        coverSig: "",
      };
      if (defaultTab === "review") {
        const exp = getExpandedReviewSet(imp.id);
        const firstRev = items.find((it) => it.state === "review");
        if (firstRev) exp.add(firstRev.position);
      }
      syncImportInList(imp);
      renderImportPreview();
      scheduleImportPoll();
    } catch (err) {
      if (seq === previewSeq && previewBox.isConnected) {
        previewBox.innerHTML = `<div class="callout">${esc(err.message)}</div>`;
      }
    }
  };

  const startPlaylistImport = async (body, loadingText) => {
    if (!isAdmin) return false;
    closePreview(); // the previous import goes back to the one-line progress, also when this request fails
    const seq = previewSeq;
    previewBox.innerHTML = `<div class="empty-state">${esc(loadingText || "正在读取歌单…")}</div>`;
    try {
      const res = await apiFetch("/api/playlist-imports", { method: "POST", body });
      if (seq !== previewSeq || !root.isConnected || !previewBox.isConnected) return false;
      if (res.existing) {
        toast(formatExistingImportNotice(res), "ok");
      }
      if (res.import && res.import.id) {
        syncImportInList(res.import);
        await openImportPreview(res.import.id, { scrollIntoView: true });
      }
      return true;
    } catch (err) {
      if (seq === previewSeq && previewBox.isConnected) {
        previewBox.innerHTML = `<div class="callout" role="alert">${esc(err.message)}</div>`;
      }
      return false;
    }
  };

  // ---- Apple Music link preview (shared by pasted links, playlist search and Apple hub) ----
  const openAppleUrl = async (url, { label = "", fromCard = false } = {}) => {
    clearImportPoll();
    openImportState = null;
    activeImportId = null;
    renderImportsBar();
    scheduleImportListPoll();
    const seq = ++previewSeq;
    const returnTo = fromCard && canvas ? canvas.scrollTop : null;
    previewBox.innerHTML = `<div class="empty-state">正在展开${label ? `「${esc(label)}」` : " Apple Music 链接"}…</div>`;
    if (fromCard) previewBox.scrollIntoView({ block: "start" });
    let res;
    try {
      res = await apiFetch("/api/apple/parse-url", { method: "POST", body: { url } });
    } catch (err) {
      if (seq === previewSeq && previewBox.isConnected) {
        previewBox.innerHTML = `<div class="callout" role="alert">${esc(err.message)}</div>`;
      }
      return false;
    }
    if (seq !== previewSeq || !previewBox.isConnected) return false;
    if (res.kind === "artist") {
      let alreadySubscribed = false;
      if (isAdmin) {
        try {
          const subRes = await apiFetch("/api/subscriptions");
          const list = Array.isArray(subRes.items) ? subRes.items : [];
          alreadySubscribed = list.some((s) => String(s.artist_id) === String(res.artist_id));
        } catch (_err) {
          alreadySubscribed = false;
        }
        if (seq !== previewSeq || !previewBox.isConnected) return false;
      }
      renderArtistPreview(res, alreadySubscribed, returnTo);
    } else {
      renderSongsPreview(res, returnTo);
    }
    return true;
  };

  const renderArtistPreview = (res, alreadySubscribed = false, returnTo = null) => {
    previewBox.innerHTML = `
      <div class="preview-panel artist-preview">
        <div class="row-item">
          <div class="row-item-main">
            <div class="row-item-title">${esc(res.title)} <span class="pill neutral">${esc(res.storefront)}</span></div>
            <div class="row-item-sub">${esc(res.subtitle)} · 艺人 ID: ${esc(res.artist_id)}</div>
          </div>
          <div class="row-actions">
            ${isAdmin ? `<button class="btn ${alreadySubscribed ? "btn-subscribed" : "btn-primary"} btn-sm" id="subFromUrlBtn" type="button" ${alreadySubscribed ? "disabled" : ""}>${alreadySubscribed ? "已订阅" : "直接订阅该歌手"}</button>` : ""}
            <button class="icon-btn" data-act="close" type="button" title="收起" aria-label="收起艺人预览">✕</button>
          </div>
        </div>
      </div>
    `;
    previewBox.querySelector('[data-act="close"]').addEventListener("click", () => {
      previewSeq += 1;
      previewBox.innerHTML = "";
      if (returnTo !== null && canvas) canvas.scrollTop = returnTo;
    });
    if (isAdmin && !alreadySubscribed) $("subFromUrlBtn").addEventListener("click", async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      btn.textContent = "同步中（首次约需 1 分钟）…";
      try {
        await apiFetch("/api/subscriptions", { method: "POST", body: { artist_id: res.artist_id, name: res.title, preferred_storefront: res.storefront } });
        toast(`已订阅「${res.title}」`, "ok");
        navigate("subscriptions");
      } catch (err) {
        btn.disabled = false;
        btn.textContent = "直接订阅该歌手";
        toast(err.message, "err");
      }
    });
  };

  const renderSongsPreview = (res, returnTo) => {
    const items = res.items || [];
    const canQueue = isAdmin; // bulk downloads stay with the admin; authorized members play song by song
    const safeCover = safeHttpsImgUrl(thumbUrl(res.cover_url, 240));
    previewBox.innerHTML = `
      <div class="preview-panel">
        <div class="preview-head">
          <div class="preview-cover">${safeCover ? `<img src="${esc(safeCover)}" alt="" />` : "♫"}</div>
          <div class="row-item-main">
            <div class="row-item-title">${esc(res.title)} <span class="pill neutral">${esc(res.storefront)}</span></div>
            <div class="row-item-sub">${esc(res.subtitle)}</div>
            <div class="preview-summary"></div>
          </div>
          <div class="row-actions">
            ${canQueue ? `<button class="btn btn-sm" data-act="new" type="button">全选未入库</button>
            <button class="btn btn-sm" data-act="none" type="button">全不选</button>
            <button class="btn btn-sm btn-primary" data-act="go" type="button"></button>` : ""}
            <button class="icon-btn" data-act="close" type="button" title="收起" aria-label="收起曲目预览">✕</button>
          </div>
        </div>
        <div class="preview-rows"></div>
      </div>
    `;
    const act = (name) => previewBox.querySelector(`[data-act="${name}"]`);
    const go = act("go");
    const sync = () => {
      const owned = items.filter((it) => it.in_library).length;
      previewBox.querySelector(".preview-summary").textContent = `已在库 ${owned} 首 · 可新增 ${items.length - owned} 首`;
      if (!canQueue) return;
      const n = list.selected().length;
      go.textContent = `立即入队 (${n})`;
      go.disabled = n === 0;
    };
    const isList = res.kind === "album" || res.kind === "playlist";
    const context = isList ? {
      kind: res.kind,
      key: `${res.storefront}-${res.resource_id}`,
      storefront: res.storefront,
      album_id: res.kind === "album" ? res.resource_id : "",
    } : null;
    if (res.kind === "album" && items.length && canOndemand()) {
      void sendPlayContext(items, context, { prepareFirst: true });
    }
    const list = renderCatalogSongs(previewBox.querySelector(".preview-rows"), items, { selectable: canQueue, context, onChange: () => sync() });
    act("close").addEventListener("click", () => {
      previewSeq += 1;
      previewBox.innerHTML = "";
      if (returnTo !== null && canvas) canvas.scrollTop = returnTo;
    });
    if (canQueue) {
      act("new").addEventListener("click", () => { list.select(isNewSong); sync(); });
      act("none").addEventListener("click", () => { list.select(() => false); sync(); });
      go.addEventListener("click", async () => {
        go.disabled = true;
        await enqueueCatalogSongs(list.selected());
        list.refresh();
        sync();
      });
    }
    sync();
  };

  // ---- Unified Omnibox & Catalog Search ----
  const openCard = (item) => openAppleUrl(item.url, { label: item.name, fromCard: true });

  const runSearch = async (queryOverride) => {
    const q = String(queryOverride !== undefined ? queryOverride : lastSearchQuery).trim();
    if (!q) return;
    lastSearchQuery = q;
    const seq = ++searchSeq;
    const kind = $("appleKindSelect").value;
    const sf = $("appleSfSelect").value;
    searchBox.classList.remove("hidden");
    $("discoverSearchTitle").textContent = `搜索「${q}」`;
    searchResultsEl.innerHTML = `<div class="empty-state" role="status">正在搜索 Apple Music…</div>`;
    try {
      const res = await apiFetch(`/api/apple/search?q=${encodeURIComponent(q)}&kind=${kind}&storefront=${encodeURIComponent(sf)}&limit=20`);
      if (seq !== searchSeq || !root.isConnected || !searchResultsEl.isConnected) return;
      searchResultsEl.innerHTML = "";
      if (!res.items || !res.items.length) {
        searchResultsEl.innerHTML = `<div class="empty-state">没有找到匹配${kind === "playlists" ? "歌单" : "曲目"}</div>`;
      } else if (kind === "playlists") {
        const grid = document.createElement("div");
        grid.className = "album-grid catalog-grid";
        appendCatalogCards(grid, res.items, playlistCardHtml, openCard);
        searchResultsEl.appendChild(grid);
      } else {
        renderCatalogSongs(searchResultsEl, res.items);
      }
    } catch (err) {
      if (seq === searchSeq && searchResultsEl.isConnected) {
        searchResultsEl.innerHTML = `<div class="callout" role="alert">${esc(err.message)}</div>`;
      }
    }
  };

  $("appleKindSelect").addEventListener("change", () => {
    if (lastSearchQuery) runSearch(lastSearchQuery);
  });
  $("appleSfSelect").addEventListener("change", () => {
    if (lastSearchQuery) runSearch(lastSearchQuery);
  });
  $("searchCloseBtn").addEventListener("click", closeSearchResults);

  const omniboxEl = $("discoverOmnibox");
  const inputEl = $("urlInput");
  const submitBtn = $("parseUrlBtn");
  const hintEl = $("discoverInputHint");
  const songListBar = $("discoverSongListBar");
  const nameEl = $("textImportName");
  const countEl = $("textImportCount");
  const cancelListBtn = $("textImportCancelBtn");
  let submittingImport = false;
  let imeComposing = false;

  const resizeInput = () => {
    inputEl.style.height = "auto";
    const maxH = 220;
    const scrollH = inputEl.scrollHeight;
    const h = Math.min(scrollH, maxH);
    inputEl.style.height = h ? `${h}px` : "";
    inputEl.style.overflowY = scrollH > maxH ? "auto" : "hidden";
    omniboxEl.classList.toggle("is-multiline", inputEl.value.includes("\n") || h > 40);
  };

  const syncOmniboxState = () => {
    const info = classifyDiscoverInput(inputEl.value, isAdmin);
    if (!submittingImport) submitBtn.textContent = info.buttonLabel;
    submitBtn.disabled = submittingImport || info.disabled;
    inputEl.setAttribute("enterkeyhint", info.enterKeyHint);
    if (info.hint) {
      hintEl.textContent = info.hint;
      hintEl.classList.toggle("is-warn", info.hintTone === "warn");
      hintEl.classList.remove("hidden");
    } else {
      hintEl.textContent = "";
      hintEl.classList.remove("is-warn");
      hintEl.classList.add("hidden");
    }
    if (isAdmin && songListBar) {
      const isList = info.mode === "songlist";
      songListBar.classList.toggle("hidden", !isList);
      if (isList && countEl) {
        countEl.textContent = info.overLimit
          ? `已输入 ${info.lineCount} / ${IMPORT_MAX_LINES} 首（已超出上限，请精简后再试）`
          : `已输入 ${info.lineCount} / ${IMPORT_MAX_LINES} 首`;
        countEl.classList.toggle("is-over-limit", info.overLimit);
      }
    }
    resizeInput();
    return info;
  };

  const clearOmnibox = () => {
    inputEl.value = "";
    if (nameEl) nameEl.value = "";
    syncOmniboxState();
  };

  const submitOmnibox = async () => {
    const submittedRaw = inputEl.value;
    const info = syncOmniboxState();
    if (info.mode === "empty" || info.disabled) return;
    if (info.mode === "link_forbidden") {
      closeSearchResults();
      previewBox.innerHTML = `<div class="callout" role="alert">仅管理员可导入歌单。</div>`;
      return;
    }
    if (info.mode === "link_unsupported") {
      closeSearchResults();
      previewBox.innerHTML = `<div class="callout" role="alert">仅支持粘贴 Apple Music 链接。</div>`;
      return;
    }
    if (info.mode === "search") {
      closePreview();
      await runSearch(info.query);
      return;
    }
    if (submittingImport) return;
    submittingImport = true;
    syncOmniboxState();
    closeSearchResults();
    try {
      let ok = false;
      if (info.mode === "link") {
        if (info.linkKind === "apple") {
          ok = await openAppleUrl(info.url);
        } else if (info.linkKind === "playlist_import") {
          ok = await startPlaylistImport({ url: info.url }, `正在读取${importProviderLabel(info.provider)}歌单…`);
        } else {
          ok = await startPlaylistImport({ url: info.url }, "正在识别链接…");
        }
      } else if (info.mode === "songlist") {
        const name = (nameEl && nameEl.value.trim()) || "手动粘贴歌单";
        ok = await startPlaylistImport({ text: info.text, name }, "正在整理歌名列表并开始匹配…");
      }
      if (ok && root.isConnected && inputEl.value === submittedRaw) {
        clearOmnibox();
      }
    } finally {
      submittingImport = false;
      if (root.isConnected) syncOmniboxState();
    }
  };

  submitBtn.addEventListener("click", submitOmnibox);
  inputEl.addEventListener("compositionstart", () => { imeComposing = true; });
  inputEl.addEventListener("compositionend", () => { imeComposing = false; syncOmniboxState(); });
  inputEl.addEventListener("input", syncOmniboxState);
  inputEl.addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    if (e.isComposing || imeComposing || e.keyCode === 229) return;
    if (e.shiftKey) return;
    const info = classifyDiscoverInput(inputEl.value, isAdmin);
    if (info.mode === "songlist") return;
    e.preventDefault();
    submitOmnibox();
  });
  if (cancelListBtn) {
    cancelListBtn.addEventListener("click", () => {
      clearOmnibox();
      inputEl.focus();
    });
  }
  updateOmniboxPlaceholder();
  syncOmniboxState();
  if (isAdmin) loadImportsList();

  // ---- Charts & curated playlists hub (Apple Music / Netease / QQ Music) ----
  const hubBody = $("discoverBody");
  const sfSelect = $("discoverSfSelect");
  const appleRegionEl = $("discoverAppleRegion");
  const appleChipsEl = $("discoverChips");
  const chartChipsEl = $("discoverChartChips");
  const chartUpdatedEl = $("discoverChartUpdated");
  let hubSf = localStorage.getItem(DISCOVER_SF_KEY) || "";
  sfSelect.innerHTML = storefrontOptions(hubSf, { compact: true });

  const hubSection = (title, extra = "") => {
    const sec = document.createElement("div");
    sec.innerHTML = `<div class="section-head"><h4 class="section-title">${esc(title)}</h4>${extra}</div>`;
    hubBody.appendChild(sec);
    return sec;
  };

  const renderAppleHub = (page) => {
    hubBody.innerHTML = "";
    if (page.warning) {
      const note = document.createElement("div");
      note.className = "callout discover-warning";
      note.innerHTML = `<span>${esc(page.warning)}</span><button class="btn btn-sm" type="button">重试</button>`;
      note.querySelector("button").addEventListener("click", () => loadAppleHub());
      hubBody.appendChild(note);
    }
    const { playlists = [], albums = [], songs = [] } = page;
    if (playlists.length) {
      const collapsed = page.category === "featured" && playlists.length > DISCOVER_FEATURED_PLAYLISTS;
      const sec = hubSection("精选歌单", collapsed ? `<button class="btn btn-sm" type="button">展开全部 ${playlists.length} 张</button>` : "");
      const grid = document.createElement("div");
      grid.className = "album-grid catalog-grid";
      appendCatalogCards(grid, collapsed ? playlists.slice(0, DISCOVER_FEATURED_PLAYLISTS) : playlists, playlistCardHtml, openCard);
      sec.appendChild(grid);
      if (collapsed) {
        sec.querySelector(".section-head button").addEventListener("click", (e) => {
          e.target.remove();
          appendCatalogCards(grid, playlists.slice(DISCOVER_FEATURED_PLAYLISTS), playlistCardHtml, openCard);
        });
      }
    }
    if (albums.length) {
      const grid = document.createElement("div");
      grid.className = "album-grid catalog-grid";
      appendCatalogCards(grid, albums, albumCardHtml, openCard);
      hubSection("热门专辑").appendChild(grid);
    }
    if (songs.length) {
      const sec = hubSection(`热门单曲 Top ${songs.length}`, isAdmin ? `<button class="btn btn-sm btn-primary" type="button"></button>` : "");
      const allBtn = sec.querySelector("button");
      const sync = () => {
        if (!allBtn) return;
        const n = songs.filter(isNewSong).length;
        allBtn.textContent = n ? `一键入队全部未入库曲目 (${n})` : "榜单曲目均已入库或入队";
        allBtn.disabled = n === 0;
      };
      const rows = document.createElement("div");
      sec.appendChild(rows);
      const context = { kind: "playlist", key: `chart-${page.storefront}-${page.category}`, storefront: page.storefront };
      const list = renderCatalogSongs(rows, songs, { context, onChange: sync });
      if (allBtn) allBtn.addEventListener("click", async () => {
        allBtn.disabled = true;
        await enqueueCatalogSongs(songs.filter(isNewSong));
        list.refresh();
        sync();
      });
      sync();
    }
    if (!playlists.length && !albums.length && !songs.length && !page.warning) {
      hubBody.innerHTML = `<div class="empty-state">该地区暂无此分类内容，换个地区或分类看看吧。</div>`;
    }
  };

  const loadAppleHub = async () => {
    const seq = ++hubSeq;
    const category = discoverCategory;
    root.querySelectorAll("#discoverChips .discover-chip").forEach((chip) => {
      const active = chip.dataset.cat === category;
      chip.classList.toggle("active", active);
      chip.setAttribute("aria-selected", String(active));
    });
    const hit = discoverCache.get(`${hubSf}|${category}`);
    if (hit && Date.now() - hit.at < DISCOVER_CACHE_MS) {
      renderAppleHub(hit.page);
      return;
    }
    hubBody.innerHTML = `<div class="album-grid catalog-grid" role="status" aria-label="正在加载榜单与歌单">${
      `<div class="album-card discover-skeleton"><span class="album-art"></span><span></span><span></span></div>`.repeat(12)}</div>`;
    try {
      const page = await apiFetch(`/api/apple/discover?category=${category}&storefront=${encodeURIComponent(hubSf)}`);
      if (!page.warning) discoverCache.set(`${page.storefront}|${category}`, { at: Date.now(), page });
      if (seq !== hubSeq || !hubBody.isConnected) return;
      if (!hubSf) { // first visit: the server picked the storefront of the preferred account
        hubSf = page.storefront;
        sfSelect.innerHTML = storefrontOptions(hubSf, { compact: true });
      }
      renderAppleHub(page);
    } catch (err) {
      if (seq === hubSeq) renderAppleHub({ warning: err.message });
    }
  };

  // ---- External Charts (Netease & QQ Music) ----
  const isChartSongDownloadable = (song) => !song.in_library && !["pending", "queued", "downloaded"].includes(song.download_state || "");

  const resolveChartImportId = (provider, chartId, data) => {
    const key = `${provider}|${chartId}`;
    if (data && Object.prototype.hasOwnProperty.call(data, "import_id")) {
      if (data.import_id) {
        chartImportIds.set(key, String(data.import_id));
        return String(data.import_id);
      }
      chartImportIds.delete(key);
      return "";
    }
    return chartImportIds.get(key) || "";
  };

  const jumpToChartImportReview = async (importId) => {
    if (!isAdmin || !importId) return;
    const returnTo = canvas ? canvas.scrollTop : null;
    await openImportPreview(importId, { initialTab: "review", scrollIntoView: true, returnTo });
  };

  const triggerChartDownload = async (provider, chartId, refIds, onDone) => {
    if (!isAdmin || !refIds.length) return;
    try {
      const res = await apiFetch(`/api/charts/${encodeURIComponent(provider)}/${encodeURIComponent(chartId)}/download`, {
        method: "POST",
        body: { ref_ids: refIds },
      });
      if (!root.isConnected) return;
      const imp = res.import;
      if (imp && imp.id) {
        chartImportIds.set(`${provider}|${chartId}`, String(imp.id));
        if (openChartState && openChartState.provider === provider && openChartState.chartId === chartId) {
          openChartState.importId = String(imp.id);
        }
        syncImportInList(imp);
        const rev = Number(imp.counts && imp.counts.review) || 0;
        const q = Number(imp.counts && imp.counts.queued) || 0;
        if (rev > 0) toast(`已提交榜单下载，有 ${rev} 首需确认`, "warn");
        else if (q > 0) toast(`已提交下载 ${q} 首`, "ok");
        else toast(`已发起榜单匹配下载（共 ${refIds.length} 首）`, "ok");
      } else {
        toast(`已提交下载 ${refIds.length} 首`, "ok");
      }
      pollJobBadge();
      chartDetailCache.delete(`${provider}|${chartId}`);
      if (onDone) await onDone();
      return true;
    } catch (err) {
      toast(err.message, "err");
      return false;
    }
  };

  const chartRowKey = (song, idx) => (song && song.ref_id ? String(song.ref_id) : `idx:${idx}`);

  const buildChartSongRow = (song, idx, { provider, chartId, importId, checked = false, onCheckChange, onAfterDownload }) => {
    const sCover = safeHttpsImgUrl(song.cover_url);
    const dlMeta = !song.in_library ? chartDownloadStateMeta(song.download_state) : null;
    const canDownload = isAdmin && isChartSongDownloadable(song);
    const row = document.createElement("div");
    row.className = `chart-song-row${isAdmin ? " is-admin" : " is-member"}`;
    row.dataset.refId = song.ref_id || "";

    let actionHtml = "";
    if (song.in_library && song.track_id) {
      actionHtml += `<button class="icon-btn catalog-play" data-act="play" type="button" title="播放" aria-label="播放：${esc(song.title)}">▶</button>`;
    }
    if (isAdmin && !song.in_library) {
      if (song.download_state === "review") {
        actionHtml += importId
          ? `<button class="btn btn-sm btn-warn-ghost" data-act="review" type="button">去确认</button>`
          : `<button class="btn btn-sm" type="button" disabled>需确认</button>`;
      } else if (song.download_state === "pending" || song.download_state === "queued" || song.download_state === "downloaded") {
        actionHtml += `<button class="btn btn-sm" type="button" disabled>${esc(dlMeta ? dlMeta.label : "处理中")}</button>`;
      } else {
        actionHtml += `<button class="btn btn-sm" data-act="dl" type="button">下载</button>`;
      }
    }

    row.innerHTML = `
      ${isAdmin
        ? `<label class="check-hit"><input type="checkbox" aria-label="选择 ${esc(song.title)}" ${canDownload ? (checked ? "checked" : "") : "disabled"} /></label>`
        : ""}
      <span class="catalog-rank">${Number(song.rank) || idx + 1}</span>
      <div class="tr-main">
        <div class="tr-thumb">${sCover ? `<img src="${esc(sCover)}" data-cover-fallback loading="lazy" alt="" />` : "♫"}</div>
        <div class="tr-text">
          <div class="tr-title">${esc(song.title)}</div>
          <div class="tr-artist">${esc(song.artist || (Array.isArray(song.artists) ? song.artists.join(" / ") : ""))}</div>
        </div>
      </div>
      <div class="tr-album">${esc(song.album || "")}</div>
      <div class="catalog-badges">
        ${song.in_library ? `<span class="pill ok">已在库</span>` : (dlMeta ? `<span class="pill ${dlMeta.pillClass}">${esc(dlMeta.label)}</span>` : "")}
      </div>
      <div class="tr-dur">${fmtDurationMs(song.duration_ms)}</div>
      <div class="catalog-actions">${actionHtml}</div>
    `;

    const box = row.querySelector('input[type="checkbox"]');
    if (box) box.addEventListener("change", onCheckChange);

    const playBtn = row.querySelector('[data-act="play"]');
    if (playBtn) playBtn.addEventListener("click", () => playLibraryTrackById(song.track_id));

    const dlBtn = row.querySelector('[data-act="dl"]');
    if (dlBtn) {
      dlBtn.addEventListener("click", async () => {
        dlBtn.disabled = true;
        dlBtn.textContent = "提交中…";
        if (await triggerChartDownload(provider, chartId, [song.ref_id], onAfterDownload) === false) {
          dlBtn.disabled = false;
          dlBtn.textContent = "下载";
        }
      });
    }

    const revBtn = row.querySelector('[data-act="review"]');
    if (revBtn && importId) {
      revBtn.addEventListener("click", () => jumpToChartImportReview(importId));
    }

    bindCoverImageFallbacks(row);
    return { el: row, box };
  };

  const syncOpenChartSelection = () => {
    if (!isAdmin || !openChartState || !openChartState.headerEl) return;
    const sel = [];
    openChartState.rowMap.forEach((rec) => {
      if (rec.box && rec.box.checked) sel.push(rec.song);
    });
    const selBtn = openChartState.headerEl.querySelector('[data-chart-act="dl-selected"]');
    if (selBtn) {
      selBtn.textContent = `下载已选 (${sel.length})`;
      selBtn.disabled = sel.length === 0;
    }
  };

  const updateChartBanner = (st) => {
    if (!st || !st.bannerSlot) return;
    const songs = (st.data && Array.isArray(st.data.songs)) ? st.data.songs : [];
    const hasReviewSong = songs.some((s) => !s.in_library && s.download_state === "review");
    const importId = st.importId;
    if (!isAdmin || !importId) {
      st.bannerSlot.innerHTML = "";
      delete st.bannerSlot.dataset.bannerMode;
      st.bannerSlot.classList.add("hidden");
      return;
    }
    st.bannerSlot.classList.remove("hidden");
    const mode = hasReviewSong ? "review" : "progress";
    if (st.bannerSlot.dataset.bannerMode === `${mode}|${importId}`) return;
    st.bannerSlot.dataset.bannerMode = `${mode}|${importId}`;
    st.bannerSlot.innerHTML = `
      <div class="callout info discover-warning chart-import-banner">
        <span>${hasReviewSong ? "该榜单有歌曲需要确认匹配版本。" : "已为该榜单创建匹配下载任务。"}</span>
        <button class="btn btn-sm btn-primary" type="button">${hasReviewSong ? "去确认候选" : "查看导入进度"}</button>
      </div>
    `;
    st.bannerSlot.querySelector("button").addEventListener("click", () => {
      if (hasReviewSong) {
        jumpToChartImportReview(importId);
      } else {
        openImportPreview(importId, { scrollIntoView: true, returnTo: canvas ? canvas.scrollTop : null });
      }
    });
  };

  const patchExternalChartDetail = (data) => {
    const st = openChartState;
    if (!st || !st.listEl || !st.listEl.isConnected) return;
    const { provider, chartId } = st;
    const chart = (data && data.chart) || (st.data && st.data.chart) || { id: chartId, name: "", provider, cover_url: "", updated_at: "" };
    const songs = Array.isArray(data && data.songs) ? data.songs : [];
    const importId = resolveChartImportId(provider, chartId, data);
    st.data = data;
    st.importId = importId;

    const updatedText = formatChartUpdatedAt(chart.updated_at);
    chartUpdatedEl.textContent = updatedText;
    chartUpdatedEl.classList.toggle("hidden", !updatedText);

    const ownedCount = songs.filter((s) => s.in_library).length;
    const downloadableSongs = songs.filter(isChartSongDownloadable);
    const subEl = st.headerEl.querySelector("[data-chart-sub]");
    if (subEl) {
      const wantSub = `共 ${songs.length} 首 · 库里已有 ${ownedCount} 首${updatedText ? ` · ${updatedText}` : ""}`;
      if (subEl.textContent !== wantSub) subEl.textContent = wantSub;
    }
    const dlAllBtn = st.headerEl.querySelector('[data-chart-act="dl-all"]');
    if (dlAllBtn) {
      dlAllBtn.textContent = downloadableSongs.length ? `整榜下载 (${downloadableSongs.length})` : "均已入库或处理中";
      dlAllBtn.disabled = downloadableSongs.length === 0;
    }

    updateChartBanner(st);

    const rowMap = st.rowMap;
    const newKeys = new Set(songs.map((s, i) => chartRowKey(s, i)));
    Array.from(rowMap.entries()).forEach(([k, rec]) => {
      if (!newKeys.has(k)) {
        rec.el.remove();
        rowMap.delete(k);
      }
    });

    songs.forEach((song, idx) => {
      const key = chartRowKey(song, idx);
      const sig = chartSongSignature(song, importId);
      const existing = rowMap.get(key);
      if (existing && existing.el.parentElement === st.listEl) {
        if (existing.sig !== sig) {
          const wasChecked = Boolean(existing.box && existing.box.checked);
          const built = buildChartSongRow(song, idx, {
            provider,
            chartId,
            importId,
            checked: wasChecked && isChartSongDownloadable(song),
            onCheckChange: syncOpenChartSelection,
            onAfterDownload: () => refreshOpenChart(),
          });
          existing.el.replaceWith(built.el);
          rowMap.set(key, { el: built.el, box: built.box, sig, song });
        } else {
          existing.song = song;
        }
        const curEl = rowMap.get(key).el;
        const expectedAtIdx = st.listEl.children[idx];
        if (expectedAtIdx !== curEl) st.listEl.insertBefore(curEl, expectedAtIdx || null);
      } else {
        const built = buildChartSongRow(song, idx, {
          provider,
          chartId,
          importId,
          checked: false,
          onCheckChange: syncOpenChartSelection,
          onAfterDownload: () => refreshOpenChart(),
        });
        const refNode = st.listEl.children[idx] || null;
        st.listEl.insertBefore(built.el, refNode);
        rowMap.set(key, { el: built.el, box: built.box, sig, song });
      }
    });

    syncOpenChartSelection();
    if (!data.warning && !shouldPollChartSongs(songs)) {
      chartDetailCache.set(`${provider}|${chartId}`, { at: Date.now(), data });
    }
    scheduleChartPoll();
  };

  const refreshOpenChart = async () => {
    const st = openChartState;
    if (!st || !root.isConnected || !st.listEl || !st.listEl.isConnected) return;
    const { provider, chartId } = st;
    const seq = hubSeq;
    try {
      const data = await apiFetch(`/api/charts/${encodeURIComponent(provider)}/${encodeURIComponent(chartId)}`);
      if (seq !== hubSeq || !root.isConnected) return;
      if (!openChartState || openChartState.provider !== provider || openChartState.chartId !== chartId) return;
      patchExternalChartDetail(data);
    } catch (_) {
      if (seq === hubSeq && root.isConnected && openChartState && openChartState.provider === provider && openChartState.chartId === chartId) {
        scheduleChartPoll();
      }
    }
  };

  const renderExternalChartDetail = (provider, chartId, data, { providerWarning = "" } = {}) => {
    clearChartPoll();
    openChartState = null;
    hubBody.innerHTML = "";
    const chart = (data && data.chart) || { id: chartId, name: "", provider, cover_url: "", updated_at: "" };
    const songs = Array.isArray(data && data.songs) ? data.songs : [];
    const importId = resolveChartImportId(provider, chartId, data);
    const updatedText = formatChartUpdatedAt(chart.updated_at);
    chartUpdatedEl.textContent = updatedText;
    chartUpdatedEl.classList.toggle("hidden", !updatedText);

    const warnText = (data && data.warning) || providerWarning;
    if (warnText) {
      const note = document.createElement("div");
      note.className = "callout warn discover-warning";
      note.setAttribute("role", "alert");
      note.innerHTML = `<span>${esc(warnText)}</span><button class="btn btn-sm" type="button">重试</button>`;
      note.querySelector("button").addEventListener("click", () => {
        chartsIndexCache = null;
        chartDetailCache.delete(`${provider}|${chartId}`);
        loadExternalCharts(provider, { force: true });
      });
      hubBody.appendChild(note);
    }

    const safeCover = safeHttpsImgUrl(chart.cover_url);
    const ownedCount = songs.filter((s) => s.in_library).length;
    const downloadableSongs = songs.filter(isChartSongDownloadable);

    const header = document.createElement("div");
    header.className = "chart-detail-head";
    header.innerHTML = `
      <div class="chart-detail-info">
        <div class="chart-detail-cover">${safeCover ? `<img src="${esc(safeCover)}" data-cover-fallback alt="" />` : "♫"}</div>
        <div class="row-item-main">
          <div class="row-item-title">${esc(chart.name || "榜单详情")}</div>
          <div class="row-item-sub" data-chart-sub>共 ${songs.length} 首 · 库里已有 ${ownedCount} 首${updatedText ? ` · ${esc(updatedText)}` : ""}</div>
        </div>
      </div>
      ${isAdmin && songs.length ? `
        <div class="row-actions chart-detail-actions">
          <button class="btn btn-sm" data-chart-act="sel-new" type="button">全选未入库</button>
          <button class="btn btn-sm" data-chart-act="sel-none" type="button">全不选</button>
          <button class="btn btn-sm" data-chart-act="dl-selected" type="button" disabled>下载已选 (0)</button>
          <button class="btn btn-sm btn-primary" data-chart-act="dl-all" type="button" ${downloadableSongs.length ? "" : "disabled"}>${downloadableSongs.length ? `整榜下载 (${downloadableSongs.length})` : "均已入库或处理中"}</button>
        </div>
      ` : ""}
    `;
    hubBody.appendChild(header);
    bindCoverImageFallbacks(header);

    const bannerSlot = document.createElement("div");
    bannerSlot.className = "hidden";
    hubBody.appendChild(bannerSlot);

    if (!songs.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "该榜单暂时没有歌曲，请稍后再试或切换其他榜单。";
      hubBody.appendChild(empty);
      return;
    }

    const listEl = document.createElement("div");
    listEl.className = "chart-song-list";
    const rowMap = new Map();

    openChartState = {
      provider,
      chartId,
      data,
      providerWarning,
      importId,
      headerEl: header,
      bannerSlot,
      listEl,
      rowMap,
    };

    updateChartBanner(openChartState);

    songs.forEach((song, idx) => {
      const key = chartRowKey(song, idx);
      const sig = chartSongSignature(song, importId);
      const built = buildChartSongRow(song, idx, {
        provider,
        chartId,
        importId,
        checked: false,
        onCheckChange: syncOpenChartSelection,
        onAfterDownload: () => refreshOpenChart(),
      });
      rowMap.set(key, { el: built.el, box: built.box, sig, song });
      listEl.appendChild(built.el);
    });
    hubBody.appendChild(listEl);

    if (isAdmin && songs.length) {
      header.querySelector('[data-chart-act="sel-new"]')?.addEventListener("click", () => {
        rowMap.forEach((r) => { if (r.box && !r.box.disabled) r.box.checked = true; });
        syncOpenChartSelection();
      });
      header.querySelector('[data-chart-act="sel-none"]')?.addEventListener("click", () => {
        rowMap.forEach((r) => { if (r.box) r.box.checked = false; });
        syncOpenChartSelection();
      });
      header.querySelector('[data-chart-act="dl-selected"]')?.addEventListener("click", async (e) => {
        const refIds = [];
        rowMap.forEach((r) => {
          if (r.box && r.box.checked && r.song.ref_id) refIds.push(r.song.ref_id);
        });
        if (!refIds.length) return;
        const btn = e.currentTarget;
        btn.disabled = true;
        if (await triggerChartDownload(provider, chartId, refIds, () => refreshOpenChart()) === false) btn.disabled = false;
      });
      header.querySelector('[data-chart-act="dl-all"]')?.addEventListener("click", async (e) => {
        const curSongs = (openChartState && openChartState.data && Array.isArray(openChartState.data.songs))
          ? openChartState.data.songs
          : songs;
        const refIds = curSongs.filter(isChartSongDownloadable).map((s) => s.ref_id).filter(Boolean);
        if (!refIds.length) return;
        const btn = e.currentTarget;
        btn.disabled = true;
        if (await triggerChartDownload(provider, chartId, refIds, () => refreshOpenChart()) === false) btn.disabled = false;
      });
      syncOpenChartSelection();
    }

    scheduleChartPoll();
  };

  const loadExternalChartDetail = async (provider, chartId, { force = false, providerWarning = "" } = {}) => {
    clearChartPoll();
    openChartState = null;
    const seq = ++hubSeq;
    const key = `${provider}|${chartId}`;
    chartChipsEl.querySelectorAll("[data-chart-id]").forEach((chip) => {
      const active = chip.dataset.chartId === String(chartId);
      chip.classList.toggle("active", active);
      chip.setAttribute("aria-selected", String(active));
    });
    if (!force) {
      const hit = chartDetailCache.get(key);
      if (hit && Date.now() - hit.at < DISCOVER_CACHE_MS) {
        renderExternalChartDetail(provider, chartId, hit.data, { providerWarning });
        return;
      }
    }
    hubBody.innerHTML = `<div class="empty-state" role="status">正在加载榜单歌曲…</div>`;
    try {
      const data = await apiFetch(`/api/charts/${encodeURIComponent(provider)}/${encodeURIComponent(chartId)}`);
      if (seq !== hubSeq || !hubBody.isConnected) return;
      if (!data.warning && !shouldPollChartSongs(data.songs)) {
        chartDetailCache.set(key, { at: Date.now(), data });
      }
      renderExternalChartDetail(provider, chartId, data, { providerWarning });
    } catch (err) {
      if (seq !== hubSeq || !hubBody.isConnected) return;
      hubBody.innerHTML = "";
      const note = document.createElement("div");
      note.className = "callout discover-warning";
      note.setAttribute("role", "alert");
      note.innerHTML = `<span>${esc(err.message)}</span><button class="btn btn-sm" type="button">重试</button>`;
      note.querySelector("button").addEventListener("click", () => loadExternalChartDetail(provider, chartId, { force: true, providerWarning }));
      hubBody.appendChild(note);
    }
  };

  const loadExternalCharts = async (provider, { force = false } = {}) => {
    clearChartPoll();
    openChartState = null;
    const seq = ++hubSeq;
    chartUpdatedEl.classList.add("hidden");
    chartUpdatedEl.textContent = "";
    chartChipsEl.innerHTML = "";

    let providers = null;
    if (!force && chartsIndexCache && Date.now() - chartsIndexCache.at < DISCOVER_CACHE_MS) {
      providers = chartsIndexCache.providers;
    } else {
      hubBody.innerHTML = `<div class="empty-state" role="status">正在加载${esc(importProviderLabel(provider))}榜单…</div>`;
      try {
        const res = await apiFetch("/api/charts");
        if (seq !== hubSeq || !hubBody.isConnected) return;
        providers = Array.isArray(res.providers) ? res.providers : [];
        const anyWarn = providers.some((p) => p && p.warning);
        if (!anyWarn && providers.length) chartsIndexCache = { at: Date.now(), providers };
      } catch (err) {
        if (seq !== hubSeq || !hubBody.isConnected) return;
        hubBody.innerHTML = "";
        const note = document.createElement("div");
        note.className = "callout discover-warning";
        note.setAttribute("role", "alert");
        note.innerHTML = `<span>${esc(err.message)}</span><button class="btn btn-sm" type="button">重试</button>`;
        note.querySelector("button").addEventListener("click", () => loadExternalCharts(provider, { force: true }));
        hubBody.appendChild(note);
        return;
      }
    }

    const entry = providers.find((p) => p.id === provider);
    const charts = entry && Array.isArray(entry.charts) ? entry.charts : [];
    const providerWarning = (entry && entry.warning) || "";

    if (!charts.length) {
      hubBody.innerHTML = "";
      if (providerWarning) {
        const note = document.createElement("div");
        note.className = "callout warn discover-warning";
        note.setAttribute("role", "alert");
        note.innerHTML = `<span>${esc(providerWarning)}</span><button class="btn btn-sm" type="button">重试</button>`;
        note.querySelector("button").addEventListener("click", () => {
          chartsIndexCache = null;
          loadExternalCharts(provider, { force: true });
        });
        hubBody.appendChild(note);
      }
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = `暂无可用的${importProviderLabel(provider)}榜单，请稍后再试。`;
      hubBody.appendChild(empty);
      return;
    }

    const remembered = selectedChartIds.get(provider);
    const activeChart = charts.find((c) => String(c.id) === String(remembered)) || charts[0];
    selectedChartIds.set(provider, String(activeChart.id));

    chartChipsEl.innerHTML = charts.map((c) => {
      const isAct = String(c.id) === String(activeChart.id);
      return `<button class="discover-chip${isAct ? " active" : ""}" data-chart-id="${esc(c.id)}" role="tab" aria-selected="${isAct}" type="button">${esc(c.name)}</button>`;
    }).join("");
    chartChipsEl.querySelectorAll("[data-chart-id]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const cid = btn.dataset.chartId;
        selectedChartIds.set(provider, cid);
        loadExternalChartDetail(provider, cid, { providerWarning });
      });
    });

    await loadExternalChartDetail(provider, activeChart.id, { providerWarning });
  };

  const switchDiscoverSource = (source) => {
    clearChartPoll();
    openChartState = null;
    discoverSource = source;
    const isApple = source === "apple";
    root.querySelectorAll("#discoverSourceTabs [data-source]").forEach((btn) => {
      const active = btn.dataset.source === source;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
    });
    appleRegionEl.classList.toggle("hidden", !isApple);
    appleChipsEl.classList.toggle("hidden", !isApple);
    chartChipsEl.classList.toggle("hidden", isApple);
    if (isApple) {
      chartUpdatedEl.classList.add("hidden");
      loadAppleHub();
    } else {
      loadExternalCharts(source);
    }
  };

  bindTablistArrows($("discoverSourceTabs"));
  bindTablistArrows(appleChipsEl);
  bindTablistArrows(chartChipsEl);

  $("discoverSourceTabs").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-source]");
    if (!btn) return;
    switchDiscoverSource(btn.dataset.source);
  });
  $("discoverChips").addEventListener("click", (e) => {
    const chip = e.target.closest("[data-cat]");
    if (!chip) return;
    discoverCategory = chip.dataset.cat;
    loadAppleHub();
  });
  sfSelect.addEventListener("change", () => {
    hubSf = sfSelect.value;
    localStorage.setItem(DISCOVER_SF_KEY, hubSf);
    loadAppleHub();
  });
  switchDiscoverSource(discoverSource);
}

// ---------------------------------------------------------------------------
// Views: Artist Subscriptions (Admin)
// ---------------------------------------------------------------------------

const SUB_FILTER_CATEGORIES = [
  { key: "live", label: "现场 / 巡演", defaultOn: false },
  { key: "instrumental", label: "伴奏 / 纯音乐", defaultOn: false },
  { key: "demo", label: "Demo / 翻唱", defaultOn: false },
  { key: "remix", label: "Remix / DJ 版", defaultOn: false },
  { key: "ost", label: "原声带 OST", defaultOn: false },
  { key: "compilation", label: "合辑", defaultOn: false },
  { key: "single", label: "单曲", defaultOn: true },
  { key: "other_artist", label: "非本歌手", defaultOn: false },
];

const SUB_CATEGORY_LABELS = Object.fromEntries(SUB_FILTER_CATEGORIES.map((c) => [c.key, c.label]));
const SUB_STOREFRONT_NAMES = {
  US: "美区",
  TW: "台区",
  HK: "港区",
  CN: "国区",
  JP: "日区",
  GB: "英区",
  KR: "韩区",
  SG: "新加坡区",
  CA: "加区",
  AU: "澳区",
};
const SUB_STOREFRONT_OPTIONS = [
  { value: "", label: "自动（多区合并）" },
  { value: "US", label: "只用美区 US" },
  { value: "TW", label: "只用台区 TW" },
  { value: "HK", label: "只用港区 HK" },
  { value: "CN", label: "只用国区 CN" },
  { value: "JP", label: "只用日区 JP" },
];

function subStorefrontName(code) {
  const sf = String(code || "").trim().toUpperCase();
  return SUB_STOREFRONT_NAMES[sf] || (sf ? `${sf}区` : "");
}

function formatAutoStorefrontsSummary(storefronts) {
  const list = Array.isArray(storefronts) ? storefronts.map((x) => String(x || "").toUpperCase()).filter(Boolean) : [];
  if (!list.length) return "美区为主";
  const primary = `${subStorefrontName(list[0])}为主`;
  if (list.length === 1) return `${primary}（当前仅 1 个已登录区服）`;
  const sups = list.slice(1).map((c) => `${subStorefrontName(c)}补充`).join("、");
  return `${primary}，${sups}`;
}

function formatSupplementStatsText(sub) {
  if (!sub || sub.preferred_storefront) return "";
  const supTotal = Number(sub.supplement_total || 0);
  if (supTotal <= 0) return "";
  const counts = sub.supplement_counts && typeof sub.supplement_counts === "object" ? sub.supplement_counts : null;
  if (counts) {
    const order = Array.isArray(sub.storefronts) ? sub.storefronts.slice(1) : [];
    const seen = new Set();
    const parts = [];
    order.forEach((sf) => {
      const n = Number(counts[sf] || 0);
      if (n > 0) {
        seen.add(sf);
        parts.push(`${subStorefrontName(sf)}补充 ${n} 首`);
      }
    });
    Object.keys(counts).forEach((sf) => {
      if (seen.has(sf)) return;
      const n = Number(counts[sf] || 0);
      if (n > 0) parts.push(`${subStorefrontName(sf)}补充 ${n} 首`);
    });
    if (parts.length) return `含${parts.join("、")}`;
  }
  return `含补充区 ${supTotal} 首`;
}

function safeImgUrl(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  if (s.startsWith("https://") || s.startsWith("http://") || s.startsWith("/")) return s;
  return "";
}

function defaultSubRules() {
  const out = {};
  SUB_FILTER_CATEGORIES.forEach((c) => { out[c.key] = c.defaultOn; });
  return out;
}

function effectiveSubRules(sub) {
  const base = defaultSubRules();
  const src = (sub && sub.filter_rules) || {};
  SUB_FILTER_CATEGORIES.forEach((c) => {
    if (typeof src[c.key] === "boolean") base[c.key] = src[c.key];
  });
  return base;
}

async function fetchAllSubscriptionItems(artistId) {
  const all = [];
  let offset = 0;
  const pageSize = 1000;
  for (;;) {
    const r = await apiFetch(`/api/subscriptions/${encodeURIComponent(artistId)}/items?limit=${pageSize}&offset=${offset}`);
    const batch = Array.isArray(r.items) ? r.items : [];
    all.push(...batch);
    if (!r.has_more || !batch.length) break;
    offset += batch.length;
  }
  return all;
}

function groupItemsByAlbum(items) {
  const map = new Map();
  items.forEach((it) => {
    const sf = String(it.storefront || "").toUpperCase();
    const isSup = Boolean(it.is_supplement);
    const supSuffix = isSup ? `|sup:${sf}` : "";
    const key = (it.album_id ? `id:${it.album_id}` : `name:${it.album || "未知专辑"}`) + supSuffix;
    if (!map.has(key)) {
      map.set(key, {
        key,
        album_id: it.album_id || "",
        album: it.album || "未知专辑",
        release_date: it.release_date || "",
        cover_url: it.cover_url || "",
        is_single: Boolean(it.is_single),
        is_compilation: Boolean(it.is_compilation),
        storefront: sf,
        is_supplement: isSup,
        tracks: [],
      });
    }
    const g = map.get(key);
    if (!g.cover_url && it.cover_url) g.cover_url = it.cover_url;
    if (!g.release_date && it.release_date) g.release_date = it.release_date;
    g.tracks.push(it);
  });
  return Array.from(map.values());
}

async function renderSubscriptions(root) {
  const res = await apiFetch("/api/subscriptions");
  if (!root.isConnected) return; // another page was opened meanwhile
  let subs = Array.isArray(res.items) ? res.items : [];
  let autoStorefronts = Array.isArray(res.auto_storefronts) && res.auto_storefronts.length ? res.auto_storefronts : ["US"];
  const subTimers = [];
  const clearSubTimers = () => {
    while (subTimers.length) clearTimeout(subTimers.pop());
  };
  state.viewCleanup = clearSubTimers;

  // Per-artist UI state preserved across in-place re-renders
  const expandedSubs = new Set();
  const syncingSubs = new Set(); // artist_ids currently running a catalog sync
  const drafts = new Map(); // artist_id -> { preferred_storefront, enabled, filter_rules }
  const itemsCache = new Map(); // artist_id -> { loading, error, items }
  const activeTabs = new Map(); // artist_id -> "pending" | "skipped" | "imported" | "queued"
  const collapsedCats = new Set(); // `${artist_id}|${catKey}`
  const expandedAlbums = new Set(); // `${artist_id}|${tab}|${catKey}|${albumKey}`
  const saveFeedback = new Map(); // artist_id -> { text, isErr }

  const getDraft = (sub) => {
    if (!drafts.has(sub.artist_id)) {
      drafts.set(sub.artist_id, {
        preferred_storefront: sub.preferred_storefront || "",
        enabled: Boolean(sub.enabled),
        filter_rules: effectiveSubRules(sub),
      });
    }
    return drafts.get(sub.artist_id);
  };

  const sfOptionsHtml = (selected) => {
    const sel = String(selected || "").toUpperCase();
    const opts = SUB_STOREFRONT_OPTIONS.slice();
    if (sel && !opts.some((o) => o.value === sel)) {
      opts.push({ value: sel, label: `只用${subStorefrontName(sel)} ${sel}` });
    }
    return opts
      .map((opt) => `<option value="${esc(opt.value)}" ${opt.value === sel ? "selected" : ""}>${esc(opt.label)}</option>`)
      .join("");
  };

  root.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">歌手订阅</h1>
        <p class="page-sub">默认自动合并所有已登录区服目录（主区为主、其他区自动补缺），按歌手自定义收录规则并可单独放行或跳过</p>
      </div>
      <button class="btn btn-primary" id="enqAllSubsBtn" type="button">全部待下载后台入队</button>
    </div>

    <div class="card m-flat-card">
      <div class="card-head"><h3 class="card-title">新增歌手订阅</h3></div>
      <div class="toolbar">
        <input type="text" id="subArtistQuery" class="grow" placeholder="搜索歌手，例如 周杰伦 / 林俊杰 / 陈奕迅" />
        <button class="btn btn-primary" id="subArtistSearchBtn" type="button">搜索歌手</button>
      </div>
      <div class="sub-editor-section">
        <span class="sub-section-label">收录种类（打开 = 收录，默认仅收录正规专辑与单曲）</span>
        <div class="sub-rules-grid" id="subCreateRules">
          ${SUB_FILTER_CATEGORIES.map((c) => `
            <label class="sub-rule-chip ${c.defaultOn ? "is-on" : ""}">
              <span class="switch"><input type="checkbox" role="switch" data-create-rule="${esc(c.key)}" ${c.defaultOn ? "checked" : ""} /></span>
              <span class="sub-rule-name">${esc(c.label)}</span>
            </label>
          `).join("")}
        </div>
      </div>
      <details class="sub-advanced" id="subCreateAdvanced">
        <summary class="sub-advanced-toggle">高级选项</summary>
        <div class="sub-advanced-body">
          <label class="field">
            <span>区服设置</span>
            <select id="subPreferredSf" aria-label="新增订阅区服">
              ${sfOptionsHtml("")}
            </select>
          </label>
          <span class="field-hint">默认自动合并所有已登录账号所在区，一般不用改（当前：${esc(formatAutoStorefrontsSummary(autoStorefronts))}）</span>
        </div>
      </details>
      <div id="subSearchResults" style="display:flex;flex-direction:column;gap:6px;"></div>
    </div>

    <div class="card m-flat-card">
      <div class="card-head"><h3 class="card-title" id="subListHeading">已订阅歌手（${subs.length}）</h3></div>
      <div id="subListBox" style="display:flex;flex-direction:column;gap:10px;"></div>
    </div>
  `;

  root.querySelectorAll("#subCreateRules input[data-create-rule]").forEach((cb) => {
    cb.addEventListener("change", () => {
      cb.closest(".sub-rule-chip").classList.toggle("is-on", cb.checked);
    });
  });

  const readCreateRules = () => {
    const out = defaultSubRules();
    root.querySelectorAll("#subCreateRules input[data-create-rule]").forEach((cb) => {
      out[cb.dataset.createRule] = Boolean(cb.checked);
    });
    return out;
  };

  $("enqAllSubsBtn").addEventListener("click", async () => {
    try {
      const r = await apiFetch("/api/subscriptions/enqueue-all", { method: "POST" });
      toast(`全部后台入队：新入队 ${r.queued} 首，跳过已在库 ${r.skipped} 首`, "ok");
      pollJobBadge();
      const fresh = await apiFetch("/api/subscriptions");
      subs = fresh.items || [];
      itemsCache.clear();
      renderSubList();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  const subscribedArtistIds = () => new Set(subs.map((s) => String(s.artist_id)));

  const applySearchArtistBtnState = (btn, isSubscribed) => {
    if (!btn || btn.dataset.syncing === "1") return;
    btn.disabled = isSubscribed;
    btn.classList.toggle("btn-primary", !isSubscribed);
    btn.classList.toggle("btn-subscribed", isSubscribed);
    btn.textContent = isSubscribed ? "已订阅" : "订阅并同步目录";
  };

  const syncSearchResultButtons = () => {
    const box = $("subSearchResults");
    if (!box) return;
    const known = subscribedArtistIds();
    box.querySelectorAll("button[data-sub-search-btn]").forEach((btn) => {
      applySearchArtistBtnState(btn, known.has(btn.dataset.subSearchBtn));
    });
  };

  let artistSearchSeq = 0;
  const doArtistSearch = async () => {
    const q = $("subArtistQuery").value.trim();
    if (!q) return;
    const seq = ++artistSearchSeq;
    const sf = $("subPreferredSf").value;
    const box = $("subSearchResults");
    box.innerHTML = `<div class="empty-state">搜索中…</div>`;
    try {
      const r = await apiFetch(`/api/apple/search?q=${encodeURIComponent(q)}&type=artists&storefront=${encodeURIComponent(sf)}&limit=12`);
      if (seq !== artistSearchSeq || !box.isConnected) return;
      box.innerHTML = "";
      if (!r.items.length) { box.innerHTML = `<div class="empty-state">未找到匹配歌手</div>`; return; }
      const known = subscribedArtistIds();
      r.items.forEach((ar) => {
        const aid = String(ar.artist_id);
        const already = known.has(aid);
        const row = document.createElement("div");
        row.className = "row-item";
        row.innerHTML = `
          <div class="row-item-main">
            <div class="row-item-title">${esc(ar.name)} <span class="pill neutral">${esc(ar.storefront)} · ID ${esc(ar.artist_id)}</span></div>
            <div class="row-item-sub">${esc(ar.genre || "Apple Music 艺人")}</div>
          </div>
          <button class="btn ${already ? "btn-subscribed" : "btn-primary"} btn-sm" data-sub-search-btn="${esc(aid)}" type="button" ${already ? "disabled" : ""}>${already ? "已订阅" : "订阅并同步目录"}</button>
        `;
        const btn = row.querySelector("button");
        btn.addEventListener("click", async () => {
          if (subscribedArtistIds().has(aid)) {
            applySearchArtistBtnState(btn, true);
            return;
          }
          btn.dataset.syncing = "1";
          btn.disabled = true;
          btn.textContent = "同步中（首次约需 1 分钟）…";
          try {
            const added = await apiFetch("/api/subscriptions", {
              method: "POST",
              body: {
                artist_id: ar.artist_id,
                name: ar.name,
                preferred_storefront: $("subPreferredSf").value,
                filter_rules: readCreateRules(),
              },
            });
            const subAdded = added.subscription || {};
            const warnSuffix = subAdded.sync_warning ? `（${subAdded.sync_warning}）` : "";
            toast(`已订阅「${ar.name}」：共 ${subAdded.total} 首（待下载 ${subAdded.pending}，已过滤 ${subAdded.skipped || 0}）${warnSuffix}`, "ok");
            const fresh = await apiFetch("/api/subscriptions");
            subs = fresh.items || [];
            if (Array.isArray(fresh.auto_storefronts) && fresh.auto_storefronts.length) autoStorefronts = fresh.auto_storefronts;
            itemsCache.delete(ar.artist_id);
            delete btn.dataset.syncing;
            if (box.isConnected) renderSubList();
          } catch (err) {
            toast(err.message, "err");
            delete btn.dataset.syncing;
            if (btn.isConnected) applySearchArtistBtnState(btn, subscribedArtistIds().has(aid));
          }
        });
        box.appendChild(row);
      });
    } catch (err) {
      if (seq === artistSearchSeq && box.isConnected) {
        box.innerHTML = `<div class="callout">${esc(err.message)}</div>`;
      }
    }
  };
  $("subArtistSearchBtn").addEventListener("click", doArtistSearch);
  $("subArtistQuery").addEventListener("keydown", (e) => { if (e.key === "Enter") doArtistSearch(); });

  const loadItemsForArtist = async (artistId, { force = false } = {}) => {
    const existing = itemsCache.get(artistId);
    if (!force && existing && (existing.loading || existing.items)) return;
    itemsCache.set(artistId, { loading: true, error: "", items: null });
    renderSubList();
    try {
      const items = await fetchAllSubscriptionItems(artistId);
      itemsCache.set(artistId, { loading: false, error: "", items });
    } catch (err) {
      itemsCache.set(artistId, { loading: false, error: err.message || "加载曲目失败", items: null });
    }
    renderSubList();
  };

  const replaceSubInList = (updated) => {
    const idx = subs.findIndex((x) => x.artist_id === updated.artist_id);
    if (idx >= 0) subs[idx] = updated;
    else subs.unshift(updated);
  };

  const applyOverrides = async (artistId, payloadItems, successLabel) => {
    const beforeSub = subs.find((x) => x.artist_id === artistId);
    const beforePending = beforeSub ? Number(beforeSub.pending || 0) : 0;
    try {
      const r = await apiFetch(`/api/subscriptions/${encodeURIComponent(artistId)}/overrides`, {
        method: "POST",
        body: { items: payloadItems },
      });
      if (r.subscription) replaceSubInList(r.subscription);
      const afterPending = r.subscription ? Number(r.subscription.pending || 0) : beforePending;
      const delta = afterPending - beforePending;
      let msg = successLabel;
      if (delta > 0) msg += `，新增 ${delta} 首待下载，尚未开始下载`;
      else if (delta < 0) msg += `，减少 ${Math.abs(delta)} 首待下载`;
      toast(msg, "ok");
      saveFeedback.set(artistId, { text: msg, isErr: false });
      await loadItemsForArtist(artistId, { force: true });
    } catch (err) {
      toast(err.message, "err");
      saveFeedback.set(artistId, { text: err.message, isErr: true });
      renderSubList();
    }
  };

  const buildAlbumListEl = (sub, tab, catKey, tracks, allArtistItems = []) => {
    const albums = groupItemsByAlbum(tracks);
    const list = document.createElement("div");
    list.className = "sub-album-list";
    if (!albums.length) {
      list.innerHTML = `<div class="empty-state" style="padding:18px;">暂无曲目</div>`;
      return list;
    }

    albums.forEach((alb) => {
      const albStateKey = `${sub.artist_id}|${tab}|${catKey}|${alb.key}`;
      const isOpen = expandedAlbums.has(albStateKey);
      const box = document.createElement("div");
      box.className = "sub-album-box";
      const year = alb.release_date ? alb.release_date.slice(0, 4) : "";
      const imgUrl = safeImgUrl(alb.cover_url);
      const hasManualAllow = alb.tracks.some((t) => t.manual_override === "allow");
      const hasManualSkip = alb.tracks.some((t) => t.manual_override === "skip");
      const isDupGroup = catKey === "duplicate";
      const totalInAlbum = alb.album_id
        ? allArtistItems.filter((x) => x.album_id === alb.album_id).length
        : 0;
      const useWholeAlbumId = Boolean(alb.album_id) && totalInAlbum > 0 && totalInAlbum === alb.tracks.length;

      const albumTargetPayload = (overrideVal) =>
        useWholeAlbumId
          ? [{ album_id: alb.album_id, override: overrideVal }]
          : alb.tracks.map((t) => ({ ref_id: t.ref_id, override: overrideVal }));

      const allowLabel = useWholeAlbumId ? "收录整张" : `收录这 ${alb.tracks.length} 首`;
      const skipLabel = useWholeAlbumId ? "跳过整张" : `跳过这 ${alb.tracks.length} 首`;
      const allowMsg = useWholeAlbumId ? `已收录整张《${alb.album}》` : `已收录《${alb.album}》的这 ${alb.tracks.length} 首`;
      const skipMsg = useWholeAlbumId ? `已跳过整张《${alb.album}》` : `已跳过《${alb.album}》的这 ${alb.tracks.length} 首`;

      const head = document.createElement("div");
      head.className = "sub-album-head";
      head.innerHTML = `
        <button class="sub-album-toggle" type="button" aria-expanded="${isOpen ? "true" : "false"}">
          <span class="sub-chevron" aria-hidden="true">${isOpen ? "▾" : "▸"}</span>
          <span class="sub-album-cover">${imgUrl ? `<img src="${esc(imgUrl)}" alt="" loading="lazy" />` : "♫"}</span>
          <span class="sub-album-meta">
            <span class="sub-album-name">${esc(alb.album)}</span>
            <span class="sub-album-sub">
              ${year ? `<span>${esc(year)}</span><span>·</span>` : ""}
              <span>${alb.tracks.length} 首</span>
              ${alb.is_supplement ? `<span class="pill sub-sup-pill">${esc(subStorefrontName(alb.storefront))}补充</span>` : ""}
              ${alb.is_compilation ? `<span class="pill neutral">合辑</span>` : ""}
              ${alb.is_single ? `<span class="pill neutral">单曲</span>` : ""}
              ${hasManualAllow ? `<span class="pill ok">含手动收录</span>` : ""}
              ${hasManualSkip ? `<span class="pill warn">含手动跳过</span>` : ""}
            </span>
          </span>
        </button>
        <div class="sub-album-actions">
          ${tab === "skipped" && !isDupGroup ? `<button class="btn btn-sm btn-primary" data-alb-allow type="button">${esc(allowLabel)}</button>` : ""}
          ${tab === "skipped" && !isDupGroup && hasManualSkip ? `<button class="btn btn-sm" data-alb-reset type="button">恢复默认</button>` : ""}
          ${tab === "pending" ? `<button class="btn btn-sm" data-alb-skip type="button">${esc(skipLabel)}</button>` : ""}
          ${tab === "pending" && hasManualAllow ? `<button class="btn btn-sm" data-alb-reset type="button">恢复默认</button>` : ""}
        </div>
      `;

      head.querySelector(".sub-album-toggle").addEventListener("click", () => {
        if (expandedAlbums.has(albStateKey)) expandedAlbums.delete(albStateKey);
        else expandedAlbums.add(albStateKey);
        renderSubList();
      });

      const allowBtn = head.querySelector("[data-alb-allow]");
      if (allowBtn) {
        allowBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          allowBtn.disabled = true;
          applyOverrides(sub.artist_id, albumTargetPayload("allow"), allowMsg);
        });
      }
      const skipBtn = head.querySelector("[data-alb-skip]");
      if (skipBtn) {
        skipBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          skipBtn.disabled = true;
          applyOverrides(sub.artist_id, albumTargetPayload("skip"), skipMsg);
        });
      }
      const resetBtn = head.querySelector("[data-alb-reset]");
      if (resetBtn) {
        resetBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          resetBtn.disabled = true;
          applyOverrides(sub.artist_id, albumTargetPayload("default"), `已恢复《${alb.album}》跟随规则`);
        });
      }

      box.appendChild(head);

      if (isOpen) {
        const tracksWrap = document.createElement("div");
        tracksWrap.className = "sub-album-tracks";
        alb.tracks.forEach((tr) => {
          const row = document.createElement("div");
          row.className = "sub-track-row";
          const trackNoStr = tr.disc_no > 1 ? `${tr.disc_no}-${tr.track_no || "?"}` : String(tr.track_no || "—");
          const blocking = Array.isArray(tr.blocking_categories) ? tr.blocking_categories : [];
          const matched = Array.isArray(tr.filter_categories) ? tr.filter_categories : [];

          const reasonPills = [];
          if (tr.is_duplicate) {
            reasonPills.push(`<span class="pill neutral">重复收录</span>`);
            if (tr.duplicate_of_album) {
              reasonPills.push(`<span class="field-hint">已收录于《${esc(tr.duplicate_of_album)}》</span>`);
            }
          } else {
            if (tr.manual_override === "allow") {
              reasonPills.push(`<span class="pill ok">手动收录</span>`);
            } else if (tr.manual_override === "skip") {
              reasonPills.push(`<span class="pill warn">手动跳过</span>`);
            }
            if (tab === "skipped" && tr.manual_override !== "skip" && blocking.length) {
              blocking.forEach((c) => {
                reasonPills.push(`<span class="pill danger">${esc(SUB_CATEGORY_LABELS[c] || c)}</span>`);
              });
              if (blocking.length > 1) {
                const names = blocking.map((c) => `「${SUB_CATEGORY_LABELS[c] || c}」`).join("、");
                reasonPills.push(`<span class="field-hint">同时被 ${esc(names)} 挡住，全部放开才会收录</span>`);
              } else if (matched.length > blocking.length) {
                const names = blocking.map((c) => `「${SUB_CATEGORY_LABELS[c] || c}」`).join("、");
                reasonPills.push(`<span class="field-hint">还被 ${esc(names)} 挡住</span>`);
              }
            } else if (matched.length && tab !== "skipped") {
              matched.forEach((c) => {
                reasonPills.push(`<span class="pill neutral">${esc(SUB_CATEGORY_LABELS[c] || c)}</span>`);
              });
            }
          }

          const actionBtns = [];
          if (tab === "skipped" && !tr.is_duplicate) {
            actionBtns.push(`<button class="btn btn-sm btn-primary" data-tr-allow type="button">收录</button>`);
            if (tr.manual_override === "skip") {
              actionBtns.push(`<button class="btn btn-sm" data-tr-reset type="button">恢复默认</button>`);
            }
          } else if (tab === "pending") {
            actionBtns.push(`<button class="btn btn-sm" data-tr-skip type="button">跳过</button>`);
            if (tr.manual_override === "allow") {
              actionBtns.push(`<button class="btn btn-sm" data-tr-reset type="button">恢复默认</button>`);
            }
          }

          row.innerHTML = `
            <div class="sub-track-main">
              <span class="sub-track-no">${esc(trackNoStr)}</span>
              <div class="sub-track-info">
                <div class="sub-track-title">${esc(tr.title)}</div>
                <div class="sub-track-sub">
                  <span>${esc(tr.artist)}</span>
                  ${tr.is_supplement ? `<span class="pill sub-sup-pill">${esc(subStorefrontName(tr.storefront))}补充</span>` : ""}
                </div>
                ${reasonPills.length ? `<div class="sub-track-reasons">${reasonPills.join("")}</div>` : ""}
              </div>
            </div>
            <div class="sub-track-right">
              <span class="sub-track-dur">${tr.duration_ms ? esc(fmtDurationMs(tr.duration_ms)) : ""}</span>
              ${actionBtns.join("")}
            </div>
          `;

          const trAllow = row.querySelector("[data-tr-allow]");
          if (trAllow) {
            trAllow.addEventListener("click", () => {
              trAllow.disabled = true;
              applyOverrides(sub.artist_id, [{ ref_id: tr.ref_id, override: "allow" }], `已收录《${tr.title}》`);
            });
          }
          const trSkip = row.querySelector("[data-tr-skip]");
          if (trSkip) {
            trSkip.addEventListener("click", () => {
              trSkip.disabled = true;
              applyOverrides(sub.artist_id, [{ ref_id: tr.ref_id, override: "skip" }], `已跳过《${tr.title}》`);
            });
          }
          const trReset = row.querySelector("[data-tr-reset]");
          if (trReset) {
            trReset.addEventListener("click", () => {
              trReset.disabled = true;
              applyOverrides(sub.artist_id, [{ ref_id: tr.ref_id, override: "default" }], `已恢复《${tr.title}》跟随规则`);
            });
          }
          tracksWrap.appendChild(row);
        });
        box.appendChild(tracksWrap);
      }

      list.appendChild(box);
    });

    return list;
  };

  const buildFilteredSection = (sub, skippedItems, allArtistItems = []) => {
    const wrap = document.createElement("div");
    wrap.style.display = "flex";
    wrap.style.flexDirection = "column";
    wrap.style.gap = "10px";

    if (!skippedItems.length) {
      wrap.innerHTML = `<div class="empty-state" style="padding:18px;">暂无已过滤曲目</div>`;
      return wrap;
    }

    const groups = [];
    SUB_FILTER_CATEGORIES.forEach((c) => {
      const matched = skippedItems.filter(
        (it) => !it.is_duplicate && it.manual_override !== "skip" && Array.isArray(it.blocking_categories) && it.blocking_categories.includes(c.key)
      );
      if (matched.length) groups.push({ key: c.key, label: c.label, items: matched });
    });
    const manualSkipped = skippedItems.filter((it) => !it.is_duplicate && it.manual_override === "skip");
    if (manualSkipped.length) groups.push({ key: "manual_skip", label: "手动跳过", items: manualSkipped });
    const duplicates = skippedItems.filter((it) => Boolean(it.is_duplicate));
    if (duplicates.length) groups.push({ key: "duplicate", label: "重复收录", items: duplicates });

    groups.forEach((g) => {
      const catStateKey = `${sub.artist_id}|${g.key}`;
      const isCatOpen = !collapsedCats.has(catStateKey);
      const sec = document.createElement("div");
      sec.className = "sub-cat-group";
      const headBtn = document.createElement("button");
      headBtn.type = "button";
      headBtn.className = "sub-cat-head";
      headBtn.setAttribute("aria-expanded", isCatOpen ? "true" : "false");
      headBtn.innerHTML = `
        <span class="sub-chevron" aria-hidden="true">${isCatOpen ? "▾" : "▸"}</span>
        <span>${esc(g.label)}</span>
        <span class="sub-cat-count">${g.items.length} 首</span>
      `;
      headBtn.addEventListener("click", () => {
        if (collapsedCats.has(catStateKey)) collapsedCats.delete(catStateKey);
        else collapsedCats.add(catStateKey);
        renderSubList();
      });
      sec.appendChild(headBtn);
      if (isCatOpen) {
        sec.appendChild(buildAlbumListEl(sub, "skipped", g.key, g.items, allArtistItems));
      }
      wrap.appendChild(sec);
    });

    return wrap;
  };

  function renderSubList() {
    clearSubTimers();
    if (!root.isConnected) return; // a slow sync may finish after another page was opened
    syncSearchResultButtons();
    const heading = $("subListHeading");
    if (heading) heading.textContent = `已订阅歌手（${subs.length}）`;
    const listBox = $("subListBox");
    if (!listBox) return;
    listBox.innerHTML = "";
    if (!subs.length) {
      listBox.innerHTML = `<div class="empty-state">尚未订阅任何歌手，从上方搜索开始吧。</div>`;
      return;
    }

    subs.forEach((s) => {
      const isExpanded = expandedSubs.has(s.artist_id);
      const rules = effectiveSubRules(s);
      const fCounts = s.filtered_counts || {};
      const cCounts = s.category_counts || {};
      const card = document.createElement("div");
      card.className = `sub-card${isExpanded ? " is-expanded" : ""}`;
      card.dataset.subArtist = s.artist_id;

      const enabledCats = SUB_FILTER_CATEGORIES.filter((c) => rules[c.key] && c.key !== "single").map((c) => c.label);
      const pills = [];
      if (s.preferred_storefront) pills.push(`<span class="pill neutral">${esc(s.preferred_storefront)}</span>`);
      if (!s.enabled) pills.push(`<span class="pill warn">已暂停自动同步</span>`);
      if (!rules.single) pills.push(`<span class="pill neutral">跳过单曲</span>`);
      enabledCats.forEach((lbl) => pills.push(`<span class="pill ok">含${esc(lbl)}</span>`));
      const supSummary = formatSupplementStatsText(s);

      const isSyncing = syncingSubs.has(s.artist_id);
      const top = document.createElement("div");
      top.className = "sub-row-top";
      top.innerHTML = `
        <div class="row-item-main">
          <div class="row-item-title">${esc(s.name)} ${pills.join(" ")}</div>
          <div class="row-item-sub">共 ${s.total} 首${supSummary ? ` · ${esc(supSummary)}` : ""} · 待下载 ${s.pending} · 已入队 ${s.queued} · 已入库 ${s.imported}${s.skipped ? ` · 已过滤 ${s.skipped}` : ""}${s.last_error ? ` · 上次同步失败：${esc(s.last_error)}` : ""}</div>
          ${s.sync_warning ? `<div class="sub-sync-warning">同步提示：${esc(s.sync_warning)}</div>` : ""}
        </div>
        <div class="row-actions">
          <button class="btn btn-primary btn-sm" data-enq type="button" ${s.pending ? "" : "disabled"}>后台入队 (${s.pending})</button>
          <button class="btn btn-sm" data-sync type="button" ${isSyncing ? "disabled" : ""}>${isSyncing ? "同步中（首次约需 1 分钟）…" : "同步新歌"}</button>
          <button class="btn btn-sm ${isExpanded ? "btn-primary" : ""}" data-edit type="button" aria-expanded="${isExpanded ? "true" : "false"}">${isExpanded ? "收起" : "编辑"}</button>
          <button class="btn btn-sm btn-danger-ghost" data-del type="button">取消订阅</button>
        </div>
      `;

      top.querySelector("[data-enq]").addEventListener("click", async (e) => {
        e.target.disabled = true;
        try {
          const r = await apiFetch(`/api/subscriptions/${encodeURIComponent(s.artist_id)}/enqueue`, { method: "POST" });
          toast(`「${s.name}」后台入队 ${r.queued} 首（跳过已在库 ${r.skipped} 首）`, "ok");
          pollJobBadge();
          const fresh = await apiFetch("/api/subscriptions");
          subs = fresh.items || [];
          itemsCache.delete(s.artist_id);
          if (expandedSubs.has(s.artist_id)) await loadItemsForArtist(s.artist_id, { force: true });
          else renderSubList();
        } catch (err) {
          toast(err.message, "err");
          e.target.disabled = false;
        }
      });

      top.querySelector("[data-sync]").addEventListener("click", async (e) => {
        if (syncingSubs.has(s.artist_id)) return;
        syncingSubs.add(s.artist_id);
        e.target.disabled = true;
        e.target.textContent = "同步中（首次约需 1 分钟）…";
        try {
          const r = await apiFetch(`/api/subscriptions/${encodeURIComponent(s.artist_id)}/sync`, { method: "POST" });
          if (r.subscription) replaceSubInList(r.subscription);
          const syncWarn = r.subscription && r.subscription.sync_warning ? `（${r.subscription.sync_warning}）` : "";
          toast(`同步完成：新增 ${r.subscription.new_tracks || 0} 首${syncWarn}`, "ok");
          itemsCache.delete(s.artist_id);
          syncingSubs.delete(s.artist_id);
          if (expandedSubs.has(s.artist_id)) await loadItemsForArtist(s.artist_id, { force: true });
          else renderSubList();
        } catch (err) {
          syncingSubs.delete(s.artist_id);
          toast(err.message, "err");
          renderSubList();
        }
      });

      top.querySelector("[data-edit]").addEventListener("click", () => {
        if (expandedSubs.has(s.artist_id)) {
          expandedSubs.delete(s.artist_id);
          drafts.delete(s.artist_id);
          renderSubList();
        } else {
          expandedSubs.add(s.artist_id);
          drafts.delete(s.artist_id);
          if (!activeTabs.has(s.artist_id)) {
            activeTabs.set(s.artist_id, s.skipped > 0 && s.pending === 0 ? "skipped" : "pending");
          }
          renderSubList();
          loadItemsForArtist(s.artist_id);
        }
      });

      const dBtn = top.querySelector("[data-del]");
      let armTimer = null;
      const disarmDelete = () => {
        if (armTimer) {
          clearTimeout(armTimer);
          armTimer = null;
        }
        dBtn.textContent = "取消订阅";
        dBtn.classList.remove("btn-danger-armed");
        dBtn.classList.add("btn-danger-ghost");
      };
      dBtn.addEventListener("click", async () => {
        if (!armTimer) {
          dBtn.textContent = "确认取消？";
          dBtn.classList.remove("btn-danger-ghost");
          dBtn.classList.add("btn-danger-armed");
          armTimer = setTimeout(disarmDelete, 5000);
          subTimers.push(armTimer);
          return;
        }
        disarmDelete();
        dBtn.disabled = true;
        try {
          await apiFetch(`/api/subscriptions/${encodeURIComponent(s.artist_id)}`, { method: "DELETE" });
          expandedSubs.delete(s.artist_id);
          itemsCache.delete(s.artist_id);
          subs = subs.filter((x) => x.artist_id !== s.artist_id);
          toast(`已取消订阅「${s.name}」`, "ok");
          renderSubList();
        } catch (err) {
          toast(err.message, "err");
          dBtn.disabled = false;
        }
      });

      card.appendChild(top);

      if (isExpanded) {
        const editor = document.createElement("div");
        editor.className = "sub-editor";
        const fb = saveFeedback.get(s.artist_id);
        const draft = getDraft(s);
        const draftSfChanged = draft.preferred_storefront !== (s.preferred_storefront || "");
        const effectiveAutoSfs = (!s.preferred_storefront && Array.isArray(s.storefronts) && s.storefronts.length)
          ? s.storefronts
          : autoStorefronts;
        const sfHintText = (val) =>
          val ? `仅同步${subStorefrontName(val)}目录` : formatAutoStorefrontsSummary(effectiveAutoSfs);

        editor.innerHTML = `
          ${s.needs_backfill ? `<div class="callout info">该订阅包含旧版本数据，点击上方「同步新歌」将自动补全被过滤专辑与曲目明细（不影响已入库和已入队歌曲）。</div>` : ""}
          ${s.sync_warning ? `<div class="callout warn">${esc(s.sync_warning)}</div>` : ""}
          <div class="sub-editor-section">
            <span class="sub-section-label">基础设置</span>
            <div class="sub-editor-grid">
              <label class="field">
                <span>偏好区服</span>
                <select data-ed-sf>${sfOptionsHtml(draft.preferred_storefront)}</select>
                <span class="field-hint" data-ed-sf-hint>${esc(sfHintText(draft.preferred_storefront))}</span>
              </label>
              <label class="switch" style="margin-top:16px;">
                <input type="checkbox" role="switch" data-ed-enabled ${draft.enabled ? "checked" : ""} />
                <span class="switch-title">参与定时自动同步</span>
              </label>
            </div>
            <div class="callout warn ${draftSfChanged ? "" : "hidden"}" data-sf-warn>更改区服后，保存时会按新设置重新读取完整目录：未下载的旧条目会更新，已入库和已入队的歌曲会保留，手动设置将尽量按 ISRC 或专辑迁移。</div>
          </div>

          <div class="sub-editor-section">
            <span class="sub-section-label">收录种类开关（打开 = 收录；修改后仅更新待下载列表，不会自动开始下载）</span>
            <div class="sub-rules-grid">
              ${SUB_FILTER_CATEGORIES.map((c) => {
                const on = Boolean(draft.filter_rules[c.key]);
                const savedOn = Boolean(rules[c.key]);
                const cnt = savedOn ? Number(cCounts[c.key] || 0) : Number(fCounts[c.key] || 0);
                return `
                  <label class="sub-rule-chip ${on ? "is-on" : ""}">
                    <span class="switch"><input type="checkbox" role="switch" data-ed-rule="${esc(c.key)}" ${on ? "checked" : ""} /></span>
                    <span class="sub-rule-name">${esc(c.label)} <span class="sub-rule-count">· ${cnt} 首</span></span>
                  </label>
                `;
              }).join("")}
            </div>
          </div>

          <div class="sub-editor-actions">
            <button class="btn btn-primary btn-sm" data-ed-save type="button">保存</button>
            <span class="sub-save-msg ${fb && fb.isErr ? "err" : ""}" data-ed-msg role="status">${fb ? esc(fb.text) : ""}</span>
          </div>
        `;

        const sfSel = editor.querySelector("[data-ed-sf]");
        const sfWarn = editor.querySelector("[data-sf-warn]");
        const sfHint = editor.querySelector("[data-ed-sf-hint]");
        const syncSfWarn = () => {
          draft.preferred_storefront = sfSel.value;
          sfWarn.classList.toggle("hidden", sfSel.value === (s.preferred_storefront || ""));
          if (sfHint) sfHint.textContent = sfHintText(sfSel.value);
        };
        sfSel.addEventListener("change", syncSfWarn);

        editor.querySelector("[data-ed-enabled]").addEventListener("change", (ev) => {
          draft.enabled = Boolean(ev.target.checked);
        });

        editor.querySelectorAll("input[data-ed-rule]").forEach((cb) => {
          cb.addEventListener("change", () => {
            draft.filter_rules[cb.dataset.edRule] = Boolean(cb.checked);
            cb.closest(".sub-rule-chip").classList.toggle("is-on", cb.checked);
          });
        });

        editor.querySelector("[data-ed-save]").addEventListener("click", async (e) => {
          const btn = e.target;
          const nextSf = sfSel.value;
          const nextEnabled = editor.querySelector("[data-ed-enabled]").checked;
          const nextRules = {};
          editor.querySelectorAll("input[data-ed-rule]").forEach((cb) => {
            nextRules[cb.dataset.edRule] = Boolean(cb.checked);
          });

          const turnedOn = SUB_FILTER_CATEGORIES.filter((c) => nextRules[c.key] && !rules[c.key]).map((c) => c.label);
          const turnedOff = SUB_FILTER_CATEGORIES.filter((c) => !nextRules[c.key] && rules[c.key]).map((c) => c.label);
          const sfChanged = nextSf !== (s.preferred_storefront || "");
          const beforePending = Number(s.pending || 0);

          btn.disabled = true;
          btn.textContent = sfChanged ? "切换区服并同步中（首次约需 1 分钟）…" : "保存中…";
          try {
            const r = await apiFetch(`/api/subscriptions/${encodeURIComponent(s.artist_id)}`, {
              method: "PATCH",
              body: {
                preferred_storefront: nextSf,
                enabled: nextEnabled,
                filter_rules: nextRules,
              },
            });
            const updated = r.subscription;
            replaceSubInList(updated);
            drafts.delete(s.artist_id);
            const delta = Number(updated.pending || 0) - beforePending;
            let msg = "";
            if (updated.storefront_changed || sfChanged) {
              const sfLabel = nextSf ? `只用${subStorefrontName(nextSf)} ${nextSf}` : "自动（多区合并）";
              msg = `已切换区服为 ${sfLabel} 并重新同步，当前待下载 ${updated.pending} 首，尚未开始下载`;
              if (updated.sync_warning) msg += `（${updated.sync_warning}）`;
            } else if (turnedOn.length && !turnedOff.length) {
              msg = delta > 0
                ? `已收录${turnedOn.join("、")}，新增 ${delta} 首待下载，尚未开始下载`
                : `已收录${turnedOn.join("、")}，待下载数无变化，尚未开始下载`;
            } else if (turnedOff.length && !turnedOn.length) {
              msg = delta < 0
                ? `已跳过${turnedOff.join("、")}，减少 ${Math.abs(delta)} 首待下载`
                : `已跳过${turnedOff.join("、")}，待下载数无变化`;
            } else if (delta > 0) {
              msg = `已保存规则，新增 ${delta} 首待下载，尚未开始下载`;
            } else if (delta < 0) {
              msg = `已保存规则，减少 ${Math.abs(delta)} 首待下载`;
            } else {
              msg = "已保存订阅设置";
            }
            toast(msg, "ok");
            saveFeedback.set(s.artist_id, { text: msg, isErr: false });
            await loadItemsForArtist(s.artist_id, { force: true });
          } catch (err) {
            toast(err.message, "err");
            saveFeedback.set(s.artist_id, { text: err.message, isErr: true });
            btn.disabled = false;
            btn.textContent = "保存";
            const msgEl = editor.querySelector("[data-ed-msg]");
            if (msgEl) {
              msgEl.textContent = err.message;
              msgEl.classList.add("err");
            }
          }
        });

        // Items section (lazy loaded)
        const itemsSec = document.createElement("div");
        itemsSec.className = "sub-items-section";
        const curTab = activeTabs.get(s.artist_id) || "pending";
        const tabDefs = [
          { key: "pending", label: `待下载 (${s.pending})` },
          { key: "skipped", label: `已过滤 (${s.skipped})` },
          { key: "imported", label: `已入库 (${s.imported})` },
        ];
        if (s.queued > 0) tabDefs.push({ key: "queued", label: `已入队 (${s.queued})` });

        const tabsBar = document.createElement("div");
        tabsBar.className = "tabs-bar";
        tabsBar.setAttribute("role", "tablist");
        tabDefs.forEach((td) => {
          const tb = document.createElement("button");
          tb.type = "button";
          tb.className = `btn btn-sm ${curTab === td.key ? "btn-primary" : ""}`;
          tb.setAttribute("role", "tab");
          tb.setAttribute("aria-selected", curTab === td.key ? "true" : "false");
          tb.dataset.subTab = td.key;
          tb.textContent = td.label;
          tb.addEventListener("click", () => {
            activeTabs.set(s.artist_id, td.key);
            renderSubList();
          });
          tabsBar.appendChild(tb);
        });
        itemsSec.appendChild(tabsBar);

        const cached = itemsCache.get(s.artist_id);
        if (!cached || cached.loading) {
          const ld = document.createElement("div");
          ld.className = "empty-state";
          ld.style.padding = "20px";
          ld.textContent = "加载曲目明细中…";
          itemsSec.appendChild(ld);
        } else if (cached.error) {
          const er = document.createElement("div");
          er.className = "callout";
          er.textContent = cached.error;
          itemsSec.appendChild(er);
        } else {
          const allItems = cached.items || [];
          const tabItems = allItems.filter((it) => it.state === curTab);
          if (curTab === "skipped") {
            itemsSec.appendChild(buildFilteredSection(s, tabItems, allItems));
          } else {
            itemsSec.appendChild(buildAlbumListEl(s, curTab, curTab, tabItems, allItems));
          }
        }

        editor.appendChild(itemsSec);
        card.appendChild(editor);
      }

      listBox.appendChild(card);
    });
  }

  renderSubList();
}

// ---------------------------------------------------------------------------
// Views: Library Audit Center (Apple Upgrade / Duplicates / Path Cleanup)
// ---------------------------------------------------------------------------

// The server converts on its own thread. The page only starts it and shows how far it is, so it can be closed.
const simplifyLyricsTask = {
  running: false,
  watching: false,
  label: "转换中…",
  note: "",
  buttons: new Set(),
};

function syncSimplifyLyricsButtons() {
  const task = simplifyLyricsTask;
  for (const entry of [...task.buttons]) {
    if (!entry.btn.isConnected) {
      task.buttons.delete(entry);
      continue;
    }
    entry.btn.disabled = task.running;
    entry.btn.textContent = task.running ? task.label : entry.idleLabel;
    if (entry.noteEl) {
      entry.noteEl.textContent = task.running ? "正在服务器后台转换歌词，可以关掉页面" : task.note;
      entry.noteEl.classList.toggle("hidden", !entry.noteEl.textContent);
    }
  }
}

function bindSimplifyLyricsButton(btn, { idleLabel = null, noteEl = null, onDone = null } = {}) {
  if (!btn) return;
  simplifyLyricsTask.buttons.add({ btn, noteEl, onDone, idleLabel: idleLabel || btn.textContent });
  syncSimplifyLyricsButtons();
  btn.addEventListener("click", runBulkSimplifyLyrics);
  loadSimplifyLyricsStatus();
}

function simplifyLyricsNote(st) {
  if (!st.finished_at) return "";
  const at = new Date(st.finished_at * 1000).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false });
  if (st.error) return `上次转换歌词（${at}）中断：${st.error}`;
  return `上次转换歌词（${at}）：检查 ${st.scanned} 首，转成简体 ${st.converted} 首${st.failed ? `，${st.failed} 首没转成` : ""}`;
}

async function loadSimplifyLyricsStatus() {
  const task = simplifyLyricsTask;
  if (task.running) return;
  try {
    const { simplify } = await apiFetch("/api/audit/simplify-lyrics/status");
    if (task.running) return; // started from this page meanwhile
    if (simplify.running) {
      await watchSimplifyLyrics(simplify);
    } else {
      task.note = simplifyLyricsNote(simplify);
      syncSimplifyLyricsButtons();
    }
  } catch (_) { /* only the progress display is missing */ }
}

async function runBulkSimplifyLyrics() {
  const task = simplifyLyricsTask;
  if (task.running) return;
  if (!confirm("确认把曲库里已有的繁体中文歌词转成简体吗？这会直接改写歌曲文件和 .lrc 文件里的歌词，不留备份，不能撤销。（已是简体、英文、韩文或日语原词会保持原样）\n\n转换在服务器后台进行，开始后可以关掉页面。")) return;
  if (task.running) return;
  task.running = true;
  task.label = "转换中…";
  syncSimplifyLyricsButtons();
  try {
    const { simplify } = await apiFetch("/api/audit/simplify-lyrics/start", { method: "POST" });
    await watchSimplifyLyrics(simplify);
  } catch (err) {
    task.running = false;
    syncSimplifyLyricsButtons();
    toast(err.message, "err");
  }
}

async function watchSimplifyLyrics(st) {
  const task = simplifyLyricsTask;
  if (task.watching) return;
  task.watching = true;
  task.running = true;
  let misses = 0;
  try {
    while (st.running) {
      task.label = `转换中 ${st.scanned}/${st.total}`;
      syncSimplifyLyricsButtons();
      await new Promise((resolve) => setTimeout(resolve, 2000));
      try {
        st = (await apiFetch("/api/audit/simplify-lyrics/status")).simplify;
        misses = 0;
      } catch (err) {
        misses += 1; // a short network gap or a restart; the conversion itself does not depend on this page
        if (err.status === 401 || misses >= 15) throw err;
      }
    }
  } finally {
    task.watching = false;
    task.running = false;
    task.note = simplifyLyricsNote(st);
    syncSimplifyLyricsButtons();
  }
  if (!st.finished_at) toast("服务重启过，歌词转换没有做完，请再点一次", "warn");
  else if (st.error) toast(`歌词转换中断：${st.error}`, "err");
  else toast(`歌词繁转简完成：检查 ${st.scanned} 首，转成简体 ${st.converted} 首${st.failed ? `，${st.failed} 首没转成` : ""}`, st.failed ? "warn" : "ok");
  for (const entry of [...task.buttons]) if (entry.onDone) await entry.onDone();
}

const libraryScanTask = {
  running: false,
  label: "扫描中…",
  buttons: new Set(),
};

function syncLibraryScanButtons() {
  for (const entry of [...libraryScanTask.buttons]) {
    if (!entry.btn.isConnected) {
      libraryScanTask.buttons.delete(entry);
      continue;
    }
    entry.btn.disabled = libraryScanTask.running;
    const target = entry.labelEl || entry.btn;
    target.textContent = libraryScanTask.running ? libraryScanTask.label : entry.idleLabel;
  }
}

function bindLibraryScanButton(btn, { idleLabel = null, labelEl = null, onDone = null } = {}) {
  if (!btn) return;
  const target = labelEl || btn;
  const entry = { btn, labelEl, idleLabel: idleLabel || target.textContent };
  libraryScanTask.buttons.add(entry);
  syncLibraryScanButtons();
  btn.addEventListener("click", () => runLibraryScan(onDone));
}

async function runLibraryScan(onDone) {
  if (libraryScanTask.running) return;
  libraryScanTask.running = true;
  libraryScanTask.label = "扫描中…";
  syncLibraryScanButtons();
  toast("正在扫描音乐目录…", "ok");
  try {
    const r = await apiFetch("/api/library/scan", { method: "POST" });
    toast(`扫描完成：共 ${r.scan.scanned} 首，新增/更新 ${r.scan.added_or_updated} 首`, "ok");
    if (onDone) await onDone(r);
  } catch (err) {
    toast(err.message, "err");
  } finally {
    libraryScanTask.running = false;
    libraryScanTask.label = "扫描中…";
    syncLibraryScanButtons();
  }
}

async function renderAudit(root) {
  let activeTab = "upgrade"; // upgrade | duplicates | paths | metadata
  let metaFilter = "all"; // all | cover | lyrics | tags
  let metaPage = 0;
  const META_PAGE_SIZE = 50; // also the most tracks one backfill request accepts
  const fetchAuditReport = async () => {
    const flt = metaFilter === "all" ? "" : metaFilter;
    const load = () => apiFetch(`/api/audit/report?limit=250&meta_filter=${flt}&meta_limit=${META_PAGE_SIZE}&meta_offset=${metaPage * META_PAGE_SIZE}`);
    const res = await load();
    if (res.incomplete_items.length || !metaPage) return res;
    metaPage = Math.max(0, Math.ceil(res.incomplete_total / META_PAGE_SIZE) - 1); // the last page was just completed
    return load();
  };
  let report = await fetchAuditReport();
  let matchMap = new Map();
  let appleNoLyricsIds = new Set();
  let lyricsUpgradeMap = new Map();
  let metaResult = ""; // outcome of the last backfill, kept visible after the toast is gone

  const draw = () => {
    if (!root.isConnected) return; // another page was opened meanwhile
    const sm = report.summary;
    rememberAuditCount(sm);
    const sc = sm.source_counts || {};
    const appleCnt = (sc.apple_native || 0) + (sc.apple_like || 0);
    const ru = report.region_upgrade || {};
    const ruCounts = ru.counts || {};
    const ruRecent = ru.recent_upgrades || [];
    const ruStatusPill = !ru.enabled
      ? `<span class="pill neutral">已关闭</span>`
      : (ru.primary_storefront
          ? `<span class="pill ok">已开启 · 主区 ${esc(ru.primary_storefront)}</span>`
          : `<span class="pill warn">未配置可用主区账号</span>`);

    root.innerHTML = `
      <div class="page-head">
        <div>
          <h1 class="page-title">曲库体检中心</h1>
          <p class="page-sub">老库 Apple 原版洗版 · 同曲去重留高配 · 路径归正 · 缺失封面/内嵌歌词/标签统计与回填（旧文件均安全移入回收站）</p>
          <p class="page-sub hidden" id="auditSimplifyLyricsNote"></p>
        </div>
        <div class="row-actions">
          <button class="btn btn-sm" id="auditSimplifyLyricsBtn" type="button">存量歌词繁转简</button>
          <button class="btn btn-sm" id="auditRefreshBtn" type="button">重新体检</button>
        </div>
      </div>

      <div class="stats-grid">
        <div class="stat-card"><div class="stat-label">Apple 规范来源</div><div class="stat-value">${appleCnt}</div><div class="stat-delta">共 ${sm.total_tracks} 首 · ${sm.hires_count} 首 Hi-Res</div></div>
        <div class="stat-card"><div class="stat-label">可洗版老库 / 换源</div><div class="stat-value">${sm.upgrade_candidates_count}</div><div class="stat-delta">换源 ${sc.rerouted_suspected || 0} · 老库 ${sc.legacy_other || 0}</div></div>
        <div class="stat-card"><div class="stat-label">重复曲目组</div><div class="stat-value">${sm.duplicate_groups_count}</div><div class="stat-delta">多出 ${sm.duplicate_extra_tracks} 首 · 可省 ${fmtBytes(sm.duplicate_reclaimable_bytes)}</div></div>
        <div class="stat-card"><div class="stat-label">路径待归正</div><div class="stat-value">${sm.path_mismatch_count}</div><div class="stat-delta">支持一键批量挪正目录</div></div>
        <div class="stat-card"><div class="stat-label">元数据待补齐</div><div class="stat-value">${sm.missing_metadata_count}</div><div class="stat-delta">缺封面 ${sm.missing_cover_count} · 缺内嵌词 ${sm.missing_lyrics_count} · 缺标签 ${sm.missing_tags_count}</div></div>
      </div>

      <div class="card region-upgrade-card" id="regionUpgradeCard">
        <div class="card-head">
          <h3 class="card-title">跨区音质自动升级 ${ruStatusPill}</h3>
          <span class="field-hint">仅检查非主区曲目，只有主区实测规格更高才会替换</span>
        </div>
        <div class="region-upgrade-grid">
          <div class="region-upgrade-stat"><span class="ru-label">待检查</span><strong class="ru-val">${Number(ruCounts.pending || 0)}</strong></div>
          <div class="region-upgrade-stat"><span class="ru-label">等待升级</span><strong class="ru-val">${Number(ruCounts.waiting || 0)}</strong></div>
          <div class="region-upgrade-stat"><span class="ru-label">已升级</span><strong class="ru-val">${Number(ruCounts.upgraded || 0)}</strong></div>
          <div class="region-upgrade-stat"><span class="ru-label">不用换</span><strong class="ru-val">${Number(ruCounts.no_upgrade || 0)}</strong></div>
          <div class="region-upgrade-stat"><span class="ru-label">主区没有</span><strong class="ru-val">${Number(ruCounts.not_in_primary || 0)}</strong></div>
        </div>
        ${ruRecent.length ? `
          <div class="region-upgrade-recent">
            <div class="ru-recent-title">最近升级</div>
            ${ruRecent.map((item) => `
              <div class="region-upgrade-row">
                <div class="ru-song">
                  <strong>${esc(item.title)}</strong>
                  <span class="page-sub">· ${esc(item.artist)}</span>
                </div>
                <div class="ru-badges">
                  ${item.target_storefront ? `<span class="pill neutral">${esc(item.prev_storefront || "未知")} → ${esc(item.target_storefront)}</span>` : ""}
                  <span class="pill hires">${esc(item.prev_spec)} → ${esc(item.new_spec)}</span>
                </div>
              </div>
            `).join("")}
          </div>
        ` : ""}
      </div>

      <div class="tabs-bar d-only">
        <button class="btn btn-sm ${activeTab === "upgrade" ? "btn-primary" : ""}" data-atab="upgrade" type="button">① 来源体检与 Apple 洗版 (${sm.upgrade_candidates_count})</button>
        <button class="btn btn-sm ${activeTab === "duplicates" ? "btn-primary" : ""}" data-atab="duplicates" type="button">② 同曲去重留高配 (${sm.duplicate_groups_count})</button>
        <button class="btn btn-sm ${activeTab === "paths" ? "btn-primary" : ""}" data-atab="paths" type="button">③ 路径待归正 (${sm.path_mismatch_count})</button>
        <button class="btn btn-sm ${activeTab === "metadata" ? "btn-primary" : ""}" data-atab="metadata" type="button">④ 元数据缺失 (${sm.missing_metadata_count})</button>
      </div>

      <div id="auditMobileSeg" class="seg-tabs m-only" style="--seg-count:4;" role="tablist" aria-label="体检分类">
        <span class="seg-pill" aria-hidden="true"></span>
        <button class="seg-btn ${activeTab === "upgrade" ? "active" : ""}" data-atab="upgrade" role="tab" type="button">洗版 (${sm.upgrade_candidates_count})</button>
        <button class="seg-btn ${activeTab === "duplicates" ? "active" : ""}" data-atab="duplicates" role="tab" type="button">去重 (${sm.duplicate_groups_count})</button>
        <button class="seg-btn ${activeTab === "paths" ? "active" : ""}" data-atab="paths" role="tab" type="button">归正 (${sm.path_mismatch_count})</button>
        <button class="seg-btn ${activeTab === "metadata" ? "active" : ""}" data-atab="metadata" role="tab" type="button">缺项 (${sm.missing_metadata_count})</button>
      </div>

      <div id="auditTabBody"></div>
    `;

    $("auditRefreshBtn").addEventListener("click", async () => {
      report = await fetchAuditReport();
      toast("曲库体检已刷新", "ok");
      draw();
    });
    bindSimplifyLyricsButton($("auditSimplifyLyricsBtn"), {
      idleLabel: "存量歌词繁转简",
      noteEl: $("auditSimplifyLyricsNote"),
      onDone: async () => {
        if (!root.isConnected || state.view !== "audit") return;
        report = await fetchAuditReport();
        draw();
      },
    });
    const auditTabsOrder = ["upgrade", "duplicates", "paths", "metadata"];
    bindSegmentedSprings($("auditMobileSeg"), Math.max(0, auditTabsOrder.indexOf(activeTab)));
    root.querySelectorAll("[data-atab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeTab = btn.dataset.atab;
        draw();
      });
    });

    const body = $("auditTabBody");
    if (activeTab === "upgrade") renderAuditUpgradeTab(body);
    else if (activeTab === "duplicates") renderAuditDuplicatesTab(body);
    else if (activeTab === "paths") renderAuditPathsTab(body);
    else renderAuditMetadataTab(body);
  };

  function renderAuditUpgradeTab(box) {
    const items = report.non_apple_items || [];
    if (!items.length) {
      box.innerHTML = `<div class="card"><div class="empty-state">太棒了！全库均已符合 Apple Music 规范来源，暂无待洗版曲目。</div></div>`;
      return;
    }
    const isDurationMismatch = (m) => {
      if (!m || m.duration_diff_ms == null) return false;
      const tol = Number(m.duration_tolerance_ms || 1500);
      return Math.abs(Number(m.duration_diff_ms)) > tol;
    };
    const defaultSelected = items
      .map((it) => matchMap.get(it.id))
      .filter((m) => m && m.matched && m.is_higher && !isDurationMismatch(m));
    const initialBtnLabel = defaultSelected.length
      ? `一键后台洗版可升级 (${defaultSelected.length})`
      : "一键后台洗版已选 (0)";
    box.innerHTML = `
      <div class="card">
        <div class="card-head">
          <h3 class="card-title">非 Apple 来源 / 疑似被换源降级曲目（显示前 ${items.length} 首）</h3>
          <div class="row-actions">
            <button class="btn btn-sm" id="selectTop20Btn" type="button">勾选前 20 首</button>
            <button class="btn btn-sm btn-primary" id="matchAppleBtn" type="button">匹配 Apple 原版（查规格）</button>
            <button class="btn btn-sm btn-primary" id="enqueueUpgradeBtn" type="button" ${defaultSelected.length ? "" : "disabled"}>${initialBtnLabel}</button>
          </div>
        </div>
        <div id="auditUpgradeList" style="display:flex;flex-direction:column;gap:6px;"></div>
      </div>
    `;

    const listEl = $("auditUpgradeList");
    items.forEach((it) => {
      const m = matchMap.get(it.id);
      const srcBadge = it.source_kind === "rerouted_suspected"
        ? `<span class="pill warn">疑似换源降级</span>`
        : `<span class="pill neutral">其他音源老库</span>`;
      let matchBadge = "";
      let durWarnBadge = "";
      const durMismatch = Boolean(m && m.matched && isDurationMismatch(m));
      if (m) {
        if (!m.matched) {
          matchBadge = `<span class="pill danger">${esc(m.target_storefront || "主区")}未匹配</span>`;
        } else if (m.is_higher) {
          const comp = m.spec_comparison || (m.current_spec && m.target_spec ? `${m.current_spec} → ${m.target_spec}` : "主区规格更高");
          matchBadge = `<span class="pill ${m.target_hi_res || m.apple_hires ? "hires" : "ok"}">${esc(comp)}</span>`;
        } else {
          const sameSpec = m.target_spec ? `（${esc(m.target_spec)}）` : "";
          matchBadge = `<span class="pill neutral">已是最高${sameSpec}</span>`;
        }
        if (durMismatch) {
          const diffSecs = (Math.abs(Number(m.duration_diff_ms)) / 1000).toFixed(1);
          durWarnBadge = `<span class="pill warn">时长相差 ${esc(diffSecs)} 秒，可能是不同版本</span>`;
        }
      }
      const defaultChecked = Boolean(m && m.matched && m.is_higher && !durMismatch);
      const row = document.createElement("div");
      row.className = "row-item";
      row.innerHTML = `
        <label style="display:flex;align-items:center;gap:10px;flex:1;min-width:0;cursor:pointer;">
          <input type="checkbox" class="audit-upg-chk" value="${esc(it.id)}" ${defaultChecked ? "checked" : ""} />
          <div class="row-item-main">
            <div class="row-item-title">${esc(it.title)} ${srcBadge} ${qualityPillHtml(it)} ${matchBadge} ${durWarnBadge}</div>
            <div class="row-item-sub">${esc(it.artist)} · ${esc(it.album)} · ${fmtBytes(it.file_size)}</div>
          </div>
        </label>
        <button class="btn btn-sm" data-edit-one type="button">编辑标签</button>
      `;
      row.querySelector("[data-edit-one]").addEventListener("click", () => openTrackEditModal(it));
      listEl.appendChild(row);
    });

    const syncUpgradeBtn = () => {
      const checkedMatched = Array.from(box.querySelectorAll(".audit-upg-chk:checked"))
        .map((c) => matchMap.get(c.value))
        .filter((m) => m && m.matched && m.candidate);
      const btn = $("enqueueUpgradeBtn");
      if (btn) {
        const allHigher = checkedMatched.length > 0 && checkedMatched.every((m) => m.is_higher);
        btn.textContent = allHigher
          ? `一键后台洗版可升级 (${checkedMatched.length})`
          : `一键后台洗版已选 (${checkedMatched.length})`;
        btn.disabled = checkedMatched.length === 0;
      }
    };
    box.querySelectorAll(".audit-upg-chk").forEach((c) => c.addEventListener("change", syncUpgradeBtn));

    $("selectTop20Btn").addEventListener("click", () => {
      const chks = Array.from(box.querySelectorAll(".audit-upg-chk"));
      chks.forEach((c, i) => { c.checked = i < 20; });
      syncUpgradeBtn();
    });

    $("matchAppleBtn").addEventListener("click", async (e) => {
      const ids = Array.from(box.querySelectorAll(".audit-upg-chk:checked")).map((c) => c.value).slice(0, 30);
      if (!ids.length) { toast("请先勾选要匹配 Apple 原版的曲目（每次最多 30 首）", "warn"); return; }
      e.target.disabled = true;
      e.target.textContent = "匹配中…";
      try {
        const res = await apiFetch("/api/audit/upgrade-match", { method: "POST", body: { track_ids: ids } });
        (res.items || []).forEach((m) => matchMap.set(m.track_id, m));
        const okCnt = (res.items || []).filter((m) => m.matched).length;
        const higherCnt = (res.items || []).filter((m) => m.matched && m.is_higher).length;
        toast(`匹配完成：命中 ${okCnt}/${ids.length} 首（其中 ${higherCnt} 首可升级）`, "ok");
        draw();
      } catch (err) {
        toast(err.message, "err");
        e.target.disabled = false;
        e.target.textContent = "匹配 Apple 原版（查规格）";
      }
    });

    $("enqueueUpgradeBtn").addEventListener("click", async () => {
      const checkedIds = new Set(Array.from(box.querySelectorAll(".audit-upg-chk:checked")).map((c) => c.value));
      const payloadItems = [];
      matchMap.forEach((m, tid) => {
        if (m && m.matched && m.candidate && checkedIds.has(tid)) {
          payloadItems.push({ replace_track_id: tid, candidate: m.candidate });
        }
      });
      if (!payloadItems.length) { toast("请勾选要洗版的已匹配曲目", "warn"); return; }
      const r = await apiFetch("/api/audit/upgrade-enqueue", { method: "POST", body: { items: payloadItems } });
      toast(`已入队 ${r.queued} 首后台洗版（旧文件将自动备份进回收站）`, "ok");
      pollJobBadge();
      navigate("jobs");
    });
  }

  function renderAuditDuplicatesTab(box) {
    const groups = report.duplicate_groups || [];
    if (!groups.length) {
      box.innerHTML = `<div class="card"><div class="empty-state">曲库非常干净，没有检测到重复曲目！</div></div>`;
      return;
    }
    const allTrashIds = [];
    groups.forEach((g) => g.items.filter((i) => i.recommended_trash).forEach((i) => allTrashIds.push(i.id)));

    box.innerHTML = `
      <div class="card">
        <div class="card-head">
          <h3 class="card-title">重复曲目分组（${groups.length} 组 · 预计释放 ${fmtBytes(report.summary.duplicate_reclaimable_bytes)}）</h3>
          <button class="btn btn-sm btn-primary" id="resolveAllDupBtn" type="button">一键全部组保留最高配（移 ${allTrashIds.length} 首入回收站）</button>
        </div>
        <div id="dupGroupsBox" style="display:flex;flex-direction:column;gap:12px;"></div>
      </div>
    `;

    $("resolveAllDupBtn").addEventListener("click", async () => {
      if (!confirm(`确认将全部 ${groups.length} 组中推荐淘汰的 ${allTrashIds.length} 首低配副本安全移入回收站？`)) return;
      const r = await apiFetch("/api/audit/trash", { method: "POST", body: { track_ids: allTrashIds } });
      toast(`已安全移入回收站 ${r.trashed} 首，释放 ${fmtBytes(r.freed_bytes)}`, "ok");
      report = await apiFetch("/api/audit/report?limit=250");
      draw();
    });

    const gBox = $("dupGroupsBox");
    groups.forEach((g) => {
      const grpTrashIds = g.items.filter((i) => i.recommended_trash).map((i) => i.id);
      const card = document.createElement("div");
      card.className = "dup-group";
      card.innerHTML = `
        <div class="dup-group-head">
          <div>
            <strong>${esc(g.title)}</strong> <span class="page-sub">· ${esc(g.artist)} · ${g.count} 份</span>
          </div>
          <button class="btn btn-sm btn-primary" data-resolve-grp type="button">保留高配，移出 ${grpTrashIds.length} 首低配</button>
        </div>
      `;
      g.items.forEach((it) => {
        const row = document.createElement("div");
        row.className = "row-item";
        row.innerHTML = `
          <div class="row-item-main">
            <div class="row-item-title">
              ${it.recommended_keep ? `<span class="pill ok">推荐保留</span>` : `<span class="pill warn">建议移入回收站</span>`}
              ${qualityPillHtml(it)}
              <span class="pill neutral">${fmtBytes(it.file_size)}</span>
              ${it.source_storefront ? `<span class="pill neutral">${esc(it.source_storefront)}</span>` : ""}
            </div>
            <div class="row-item-sub">${esc(it.album)} · <span class="code-inline">${esc(it.file_path)}</span></div>
          </div>
          ${it.recommended_trash ? `<button class="btn btn-sm btn-danger-ghost" data-trash-one type="button">移入回收站</button>` : ""}
        `;
        const oneBtn = row.querySelector("[data-trash-one]");
        if (oneBtn) {
          oneBtn.addEventListener("click", async () => {
            await apiFetch("/api/audit/trash", { method: "POST", body: { track_ids: [it.id] } });
            toast(`已移入回收站：${it.title}`, "ok");
            report = await apiFetch("/api/audit/report?limit=250");
            draw();
          });
        }
        card.appendChild(row);
      });
      card.querySelector("[data-resolve-grp]").addEventListener("click", async () => {
        const r = await apiFetch("/api/audit/trash", { method: "POST", body: { track_ids: grpTrashIds } });
        toast(`「${g.title}」已留高配，移入回收站 ${r.trashed} 首`, "ok");
        report = await apiFetch("/api/audit/report?limit=250");
        draw();
      });
      gBox.appendChild(card);
    });
  }

  function renderAuditPathsTab(box) {
    const items = report.path_mismatches || [];
    if (!items.length) {
      box.innerHTML = `<div class="card"><div class="empty-state">所有曲目的磁盘目录与文件名均已完全规范！</div></div>`;
      return;
    }
    box.innerHTML = `
      <div class="card">
        <div class="card-head">
          <h3 class="card-title">磁盘路径与标准模板不一致（${items.length} 首）</h3>
          <div class="row-actions">
            <button class="btn btn-sm" id="toggleAllPathsBtn" type="button">全选 / 取消全选</button>
            <button class="btn btn-sm btn-primary" id="batchFixPathsBtn" type="button">一键批量归正已选 (${items.length})</button>
          </div>
        </div>
        <div id="pathMismatchList" style="display:flex;flex-direction:column;gap:8px;"></div>
      </div>
    `;
    const listEl = $("pathMismatchList");
    items.forEach((it) => {
      const row = document.createElement("div");
      row.className = "row-item";
      row.innerHTML = `
        <label style="display:flex;align-items:flex-start;gap:10px;flex:1;min-width:220px;cursor:pointer;">
          <input type="checkbox" class="audit-path-chk" value="${esc(it.id)}" checked style="margin-top:4px;" />
          <div class="row-item-main">
            <div class="row-item-title">${esc(it.title)} <span class="page-sub">· ${esc(it.artist)}</span></div>
            <div class="row-item-sub">当前：<span class="code-inline">${esc(it.current_path)}</span><br/>规范：<span class="code-inline">${esc(it.expected_path)}</span></div>
          </div>
        </label>
        <button class="btn btn-sm" data-fix-path type="button">单条归正</button>
      `;
      row.querySelector("[data-fix-path]").addEventListener("click", async (e) => {
        e.target.disabled = true;
        try {
          await apiFetch(`/api/library/tracks/${encodeURIComponent(it.id)}`, { method: "PATCH", body: { normalize_path: true } });
          toast(`路径已归正：${it.title}`, "ok");
          report = await apiFetch("/api/audit/report?limit=250");
          draw();
        } catch (err) {
          toast(err.message, "err");
          e.target.disabled = false;
        }
      });
      listEl.appendChild(row);
    });

    const syncBatchLabel = () => {
      const n = box.querySelectorAll(".audit-path-chk:checked").length;
      $("batchFixPathsBtn").textContent = `一键批量归正已选 (${n})`;
      $("batchFixPathsBtn").disabled = n === 0;
    };
    box.querySelectorAll(".audit-path-chk").forEach((c) => c.addEventListener("change", syncBatchLabel));

    $("toggleAllPathsBtn").addEventListener("click", () => {
      const chks = Array.from(box.querySelectorAll(".audit-path-chk"));
      const allChecked = chks.every((c) => c.checked);
      chks.forEach((c) => { c.checked = !allChecked; });
      syncBatchLabel();
    });

    $("batchFixPathsBtn").addEventListener("click", async (e) => {
      const ids = Array.from(box.querySelectorAll(".audit-path-chk:checked")).map((c) => c.value);
      if (!ids.length) return;
      if (!confirm(`确认批量归正这 ${ids.length} 首曲目的磁盘路径并清理空目录？（遇同名冲突会自动跳过）`)) return;
      e.target.disabled = true;
      e.target.textContent = "批量归正中…";
      try {
        const res = await apiFetch("/api/audit/normalize-paths", { method: "POST", body: { track_ids: ids } });
        const cCnt = (res.conflicts || []).length;
        const eCnt = (res.errors || []).length;
        let msg = `批量归正完成：成功挪正 ${res.moved} 首`;
        if (cCnt) msg += `，跳过目标冲突 ${cCnt} 首（可先在「同曲去重」留高配）`;
        if (eCnt) msg += `，失败 ${eCnt} 首`;
        toast(msg, cCnt || eCnt ? "warn" : "ok");
        report = await apiFetch("/api/audit/report?limit=250");
        draw();
      } catch (err) {
        toast(err.message, "err");
        syncBatchLabel();
      }
    });
  }

  function renderAuditMetadataTab(box) {
    const sm = report.summary || {};
    const items = report.incomplete_items;
    if (!sm.missing_metadata_count) {
      box.innerHTML = `<div class="card"><div class="empty-state">全库曲目的高清封面、内嵌歌词与核心标签均已完整！</div></div>`;
      return;
    }
    const total = report.incomplete_total;
    const pages = Math.max(1, Math.ceil(total / META_PAGE_SIZE));
    const tabBtn = (id, label, count) =>
      `<button class="btn btn-sm ${metaFilter === id ? "btn-primary" : ""}" data-mflt="${id}" type="button">${label} (${count})</button>`;

    box.innerHTML = `
      <div class="card">
        <div class="card-head">
          <h3 class="card-title">缺失封面、内嵌歌词或核心标签的曲目（共 ${total} 首）</h3>
          <div class="row-actions">
            <button class="btn btn-sm" id="selectTopMetaBtn" type="button">勾选前 30 首</button>
            <button class="btn btn-sm btn-primary" id="enrichMetaBtn" type="button">一键在线回填封面与标签（含外置.lrc转内嵌）</button>
            ${lyricsUpgradeMap.size ? `<button class="btn btn-sm btn-primary" id="regrabLyricsBtn" type="button">一键后台重抓内嵌歌词 (${lyricsUpgradeMap.size})</button>` : ""}
          </div>
        </div>
        <div class="tabs-bar">
          ${tabBtn("all", "全部缺失", sm.missing_metadata_count)}
          ${tabBtn("cover", "缺封面", sm.missing_cover_count)}
          ${tabBtn("lyrics", "缺内嵌歌词", sm.missing_lyrics_count)}
          ${tabBtn("tags", "缺流派/日期/轨号/ISRC", sm.missing_tags_count)}
        </div>
        ${metaResult ? `<div class="callout info" id="auditMetaResult" role="status">${esc(metaResult)}</div>` : ""}
        <div id="auditMetaList" style="display:flex;flex-direction:column;gap:6px;"></div>
        ${pages > 1 ? `<div class="row-actions" style="justify-content:center;">
          <button class="btn btn-sm" data-mpage="-1" type="button" ${metaPage === 0 ? "disabled" : ""}>上一页</button>
          <span class="field-hint">第 ${metaPage + 1} / ${pages} 页</span>
          <button class="btn btn-sm" data-mpage="1" type="button" ${metaPage + 1 >= pages ? "disabled" : ""}>下一页</button>
        </div>` : ""}
      </div>
    `;

    box.querySelectorAll("[data-mflt]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        metaFilter = btn.dataset.mflt;
        metaPage = 0;
        report = await fetchAuditReport();
        draw();
      });
    });
    box.querySelectorAll("[data-mpage]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        metaPage += Number(btn.dataset.mpage);
        report = await fetchAuditReport();
        draw();
      });
    });

    const tagLabelMap = { genre: "缺流派", release_date: "缺日期", track_no: "缺轨号", isrc: "缺ISRC" };
    const listEl = $("auditMetaList");
    if (!items.length) {
      listEl.innerHTML = `<div class="empty-state">当前筛选分类下暂无缺失曲目</div>`;
    }
    items.forEach((it) => {
      const mf = it.missing_fields;
      const badges = [];
      if (mf.includes("cover")) badges.push(`<span class="pill danger">缺封面</span>`);
      if (mf.includes("lyrics")) {
        if (it.sidecar_lrc_available) badges.push(`<span class="pill ok">有外置.lrc可内嵌</span>`);
        else if (appleNoLyricsIds.has(it.id)) badges.push(`<span class="pill neutral">Apple官方无歌词</span>`);
        else if (lyricsUpgradeMap.has(it.id)) badges.push(`<span class="pill hires">Apple有词·可后台重抓</span>`);
        else badges.push(`<span class="pill warn">缺内嵌歌词</span>`);
      }
      mf.forEach((k) => {
        if (tagLabelMap[k]) badges.push(`<span class="pill neutral">${tagLabelMap[k]}</span>`);
      });

      const row = document.createElement("div");
      row.className = "row-item";
      row.innerHTML = `
        <label style="display:flex;align-items:center;gap:10px;flex:1;min-width:220px;cursor:pointer;">
          <input type="checkbox" class="audit-meta-chk" value="${esc(it.id)}" ${lyricsUpgradeMap.has(it.id) ? "checked" : ""} />
          <div class="row-item-main">
            <div class="row-item-title">${esc(it.title)} ${qualityPillHtml(it)} ${badges.join(" ")}</div>
            <div class="row-item-sub">${esc(it.artist)} · ${esc(it.album)} · <span class="code-inline">${esc(it.file_path)}</span></div>
          </div>
        </label>
        <button class="btn btn-sm" data-edit-meta type="button">编辑标签</button>
      `;
      row.querySelector("[data-edit-meta]").addEventListener("click", () => openTrackEditModal(it));
      listEl.appendChild(row);
    });

    $("selectTopMetaBtn").addEventListener("click", () => {
      const chks = Array.from(box.querySelectorAll(".audit-meta-chk"));
      chks.forEach((c, i) => { c.checked = i < 30; });
    });

    $("enrichMetaBtn").addEventListener("click", async (e) => {
      const ids = Array.from(box.querySelectorAll(".audit-meta-chk:checked")).map((c) => c.value);
      if (!ids.length) { toast("请先勾选要在线回填的曲目（单次最多 50 首）", "warn"); return; }
      e.target.disabled = true;
      e.target.textContent = "在线匹配回填中…";
      try {
        const res = await apiFetch("/api/audit/enrich-metadata", { method: "POST", body: { track_ids: ids } });
        res.apple_no_lyrics_ids.forEach((id) => appleNoLyricsIds.add(id));
        res.lyrics_upgrade_candidates.forEach((item) => lyricsUpgradeMap.set(item.track_id, item.candidate));
        const parts = [`更新 ${res.updated} 首`];
        if (res.covers_filled) parts.push(`补封面 ${res.covers_filled}`);
        if (res.lyrics_embedded_from_lrc) parts.push(`外置.lrc转内嵌 ${res.lyrics_embedded_from_lrc}`);
        if (res.tags_filled) parts.push(`补标签 ${res.tags_filled}`);
        if (res.lyrics_upgrade_candidates.length) parts.push(`发现 ${res.lyrics_upgrade_candidates.length} 首 Apple 官方有歌词可重抓`);
        if (res.apple_no_lyrics_ids.length) parts.push(`${res.apple_no_lyrics_ids.length} 首官方无歌词`);
        if (res.unmatched_ids.length) parts.push(`${res.unmatched_ids.length} 首未在 Apple 目录匹配到`);
        if (res.lookup_failed_ids.length) parts.push(`${res.lookup_failed_ids.length} 首因 Apple 目录暂时不可达未能查询，请稍后重试`);
        if (res.errors.length) parts.push(`${res.errors.length} 首未能写入（${res.errors[0].reason}）`);
        metaResult = `回填完成：${parts.join("，")}`;
        toast(metaResult, res.errors.length || res.lookup_failed_ids.length ? "warn" : "ok");
        report = await fetchAuditReport();
        draw();
      } catch (err) {
        toast(err.message, "err");
        e.target.disabled = false;
        e.target.textContent = "一键在线回填封面与标签（含外置.lrc转内嵌）";
      }
    });

    const regrabBtn = $("regrabLyricsBtn");
    if (regrabBtn) {
      regrabBtn.addEventListener("click", async () => {
        const checkedIds = new Set(Array.from(box.querySelectorAll(".audit-meta-chk:checked")).map((c) => c.value));
        const payloadItems = Array.from(lyricsUpgradeMap)
          .filter(([id]) => !checkedIds.size || checkedIds.has(id))
          .map(([id, candidate]) => ({ replace_track_id: id, candidate, reason: "lyrics" }));
        if (!payloadItems.length) { toast("请勾选可重抓内嵌歌词的曲目", "warn"); return; }
        const r = await apiFetch("/api/audit/upgrade-enqueue", { method: "POST", body: { items: payloadItems } });
        toast(`已送入后台队列重抓内嵌歌词 ${r.queued} 首（原文件自动备份至回收站）`, "ok");
        pollJobBadge();
        navigate("jobs");
      });
    }
  }

  draw();
}

// ---------------------------------------------------------------------------
// Views: Background Jobs Queue (Admin)
// ---------------------------------------------------------------------------

async function renderJobs(root) {
  let pollDelay = 4000;
  const scheduleNext = () => {
    if (state.jobsTimer) { clearTimeout(state.jobsTimer); state.jobsTimer = null; }
    if (state.view === "jobs") {
      state.jobsTimer = setTimeout(() => { if (state.view === "jobs") draw(); }, pollDelay);
    }
  };
  const draw = async () => {
    const [sumRes, listRes] = await Promise.all([apiFetch("/api/jobs/summary"), apiFetch("/api/jobs?limit=120")]);
    if (!root.isConnected) return; // another page was opened meanwhile
    const sm = sumRes.summary;
    const active = sm.queued + sm.running;
    state.activeJobsCount = active;
    pollDelay = active > 0 ? 2000 : 8000;
    $("jobsBadge").textContent = String(active);
    $("jobsBadge").classList.toggle("hidden", active === 0);
    renderMobileTabBar({ animate: false });

    root.innerHTML = `
      <div class="page-head">
        <div>
          <h1 class="page-title">后台任务队列</h1>
          <p class="page-sub">持久化运行在服务端，切换页面或关闭浏览器均不中断（有活跃任务时每 2 秒实时刷新进度）</p>
        </div>
        <div class="row-actions">
          <button class="btn btn-sm" id="jobsRefreshBtn" type="button">刷新</button>
          <button class="btn btn-sm" id="jobsClearBtn" type="button">清理已完成</button>
        </div>
      </div>
      <div class="stats-grid">
        <div class="stat-card"><div class="stat-label">下载中</div><div class="stat-value">${sm.running}</div></div>
        <div class="stat-card"><div class="stat-label">排队中</div><div class="stat-value">${sm.queued}</div></div>
        <div class="stat-card"><div class="stat-label">已完成</div><div class="stat-value">${sm.succeeded}</div></div>
        <div class="stat-card"><div class="stat-label">失败</div><div class="stat-value">${sm.failed}</div></div>
      </div>
      <div class="card"><div id="jobsListBox" style="display:flex;flex-direction:column;gap:8px;"></div></div>
    `;
    $("jobsRefreshBtn").addEventListener("click", draw);
    $("jobsClearBtn").addEventListener("click", async () => {
      const r = await apiFetch("/api/jobs/finished", { method: "DELETE" });
      toast(`已清理 ${r.removed} 条记录`, "ok");
      draw();
    });

    const box = $("jobsListBox");
    if (!listRes.items.length) {
      box.innerHTML = `<div class="empty-state">暂无后台任务</div>`;
      scheduleNext();
      return;
    }
    listRes.items.forEach((j) => {
      const p = j.payload || {};
      const r = j.result || {};
      const live = j.live || null;
      const stCls = j.status === "succeeded" ? "ok" : (j.status === "failed" ? "danger" : (j.status === "running" ? "warn" : "neutral"));
      const stLabel = j.status === "running" ? "下载中" : (j.status === "queued" ? "排队中" : (j.status === "succeeded" ? "已完成" : (j.status === "failed" ? "失败" : "已取消")));
      const sfTag = r.source_storefront
        ? `<span class="pill ${r.cross_region_fallback ? "warn" : "neutral"}">${esc(r.source_storefront)}${r.cross_region_fallback ? " 跨区补缺" : ""}</span>`
        : (live && live.storefront ? `<span class="pill neutral">${esc(live.storefront)}</span>` : "");
      const specTag = r.quality_tier === "HIRES"
        ? `<span class="pill hires">Hi-Res ${r.bit_depth || 24}bit/${r.sample_rate ? `${(r.sample_rate / 1000).toFixed(r.sample_rate % 1000 ? 1 : 0)}kHz` : ""}</span>`
        : (r.quality_tier === "LOSSLESS" ? `<span class="pill lossless">${esc((r.codec || "FLAC").toUpperCase())}</span>` : "");
      const sizeTag = r.file_size ? `<span class="pill neutral">${esc(fmtBytes(r.file_size))}</span>` : "";
      const kindLabel =
        { prefetch: "智能预取", album_open: "打开专辑", album_autocomplete: "专辑补齐", auto_region_upgrade: "音质升级" }[p.source]
        || (p.replace_track_id && p.reason !== "lyrics" && j.kind !== "ondemand" ? "音质升级" : (j.kind === "ondemand" ? "在线点播" : ""));
      const kindTag = kindLabel ? `<span class="pill neutral">${kindLabel}</span>` : "";
      const timeTag = r.elapsed_secs ? `<span class="pill neutral">${esc(r.elapsed_secs)}s</span>` : "";
      const skipNote = r.action === "skipped_not_higher"
        ? `实测规格未更高（${r.new_spec || ""} ≤ ${r.old_spec || ""}），已保留原文件`
        : (r.action === "skipped_lower_quality"
            ? `实测规格低于原文件（${r.new_spec || ""} < ${r.old_spec || ""}），已保留原文件`
            : (r.action === "aborted_missing_target" || r.action === "aborted_target_changed"
                ? "原曲目已变动，已安全跳过"
                : (r.action === "aborted_already_upgraded" ? "已是主区版本，已跳过" : "")));
      const metaGapTags = (j.status === "succeeded" && (r.action === "imported" || r.action === "upgraded"))
        ? `${r.has_cover === false ? `<span class="pill warn">缺封面</span>` : ""}${r.has_embedded_lyrics === false ? `<span class="pill neutral">无内嵌词</span>` : ""}`
        : "";

      let liveHtml = "";
      if (j.status === "running" && live) {
        const pct = Math.max(5, Math.min(100, Number(live.percent || 15)));
        const dlBytes = Number(live.bytes_downloaded || 0);
        liveHtml = `
          <div class="job-progress-wrap">
            <div class="job-progress-bar"><div class="job-progress-fill" style="width:${pct}%"></div></div>
            <div class="job-progress-meta">
              <span>${esc(live.stage_label || "处理中")} (${pct}%)</span>
              ${dlBytes > 0 ? `<span>当前体积：${esc(fmtBytes(dlBytes))}</span>` : ""}
              <span>已耗时 ${esc(live.elapsed_secs || 0)}s</span>
            </div>
          </div>
        `;
      }

      const row = document.createElement("div");
      row.className = "row-item";
      row.innerHTML = `
        <div class="row-item-main">
          <div class="row-item-title">
            ${esc(p.title || j.id)}
            <span class="pill ${stCls}">${stLabel}</span>
            ${sfTag}
            ${specTag}
            ${sizeTag}
            ${timeTag}
            ${kindTag}
            ${metaGapTags}
          </div>
          <div class="row-item-sub">${esc([p.artist, p.album].filter(Boolean).join(" · "))}${j.error ? ` — ${esc(j.error)}` : (skipNote ? ` · ${esc(skipNote)}` : (r.file_path ? ` · ${esc(r.file_path)}` : ""))}</div>
          ${liveHtml}
        </div>
        <div class="row-actions">
          ${j.status === "failed" || j.status === "cancelled" ? `<button class="btn btn-sm" data-retry type="button">重试</button>` : ""}
          ${j.status === "queued" ? `<button class="btn btn-sm btn-danger-ghost" data-cancel type="button">取消</button>` : ""}
        </div>
      `;
      const retryBtn = row.querySelector("[data-retry]");
      if (retryBtn) retryBtn.addEventListener("click", async () => { await apiFetch(`/api/jobs/${j.id}/retry`, { method: "POST" }); toast("已重新入队", "ok"); draw(); });
      const cancelBtn = row.querySelector("[data-cancel]");
      if (cancelBtn) cancelBtn.addEventListener("click", async () => { await apiFetch(`/api/jobs/${j.id}/cancel`, { method: "POST" }); toast("已取消", "ok"); draw(); });
      box.appendChild(row);
    });
    scheduleNext();
  };
  await draw();
}

// ---------------------------------------------------------------------------
// Views: Multi-Region Accounts, Global Settings & Multi-User Admin
// ---------------------------------------------------------------------------

const CHECK_PILLS = { valid: ["ok", "登录有效"], expired: ["danger", "登录已失效"], not_ready: ["warn", "未登录"], unknown: ["warn", "无法确认"] };
const SF_SHORT = new Map([["US", "美区"], ["TW", "台区"], ["HK", "港区"], ["CN", "国区"], ["JP", "日区"]]);
const accountChecks = new Map(); // account id -> last check result, kept across list re-renders
let latestAccountsCache = [];

function sfShortLabel(code) {
  const sf = String(code || "").trim().toUpperCase();
  if (!sf) return "地区待识别";
  return SF_SHORT.get(sf) || sf;
}

async function withToast(fn) {
  try { return await fn(); } catch (err) { toast(err.message, "err"); return undefined; }
}

async function reloadAccounts() {
  const res = await apiFetch("/api/accounts");
  renderAccountList(res.accounts);
}

function patchAccount(id, body) {
  return apiFetch(`/api/accounts/${encodeURIComponent(id)}`, { method: "PATCH", body });
}

function renderAccountList(accounts) {
  latestAccountsCache = accounts;
  const box = $("accListBox");
  if (!box) return; // the user already left the accounts tab or settings page
  closeActionMenu();
  if ($("accCount")) $("accCount").textContent = String(accounts.length);
  box.innerHTML = accounts.length
    ? ""
    : `<div class="set-row"><div class="set-copy"><span class="set-desc">还没有 Apple Music 账号，点击「+ 登录 Apple 账号」开始。</span></div></div>`;
  accounts.forEach((a, idx) => box.appendChild(buildAccountCard(a, idx, accounts)));

  const savedOrder = accounts.map((a) => a.id).join();
  const currentOrder = () => [...box.querySelectorAll(".set-acc-row")].map((el) => el.dataset.accId);
  let dropped = false;
  box.ondragover = (e) => {
    const dragged = box.querySelector(".set-acc-row.dragging");
    if (!dragged) return;
    e.preventDefault();
    const next = [...box.querySelectorAll(".set-acc-row")].find((el) => {
      const r = el.getBoundingClientRect();
      return el !== dragged && e.clientY < r.top + r.height / 2;
    });
    if (next !== dragged.nextElementSibling) box.insertBefore(dragged, next || null);
  };
  box.ondrop = (e) => { e.preventDefault(); dropped = true; };
  box.ondragend = () => {
    if (currentOrder().join() === savedOrder) box.querySelector(".dragging")?.classList.remove("dragging");
    else if (dropped) saveAccountOrder(currentOrder());
    else renderAccountList(accounts);
    dropped = false;
  };
}

async function saveAccountOrder(ids, focusId = null) {
  const box = $("accListBox");
  if (box) box.inert = true;
  try {
    const res = await apiFetch("/api/accounts/reorder", { method: "POST", body: { account_ids: ids } });
    renderAccountList(res.accounts);
    toast("账号顺序已更新", "ok");
  } catch (err) {
    toast(err.message, "err");
    await withToast(reloadAccounts);
  } finally {
    if ($("accListBox")) $("accListBox").inert = false;
  }
  if (focusId) {
    const row = document.querySelector(`[data-acc-id="${CSS.escape(focusId)}"]`);
    const btn = row && row.querySelector("[data-acc-menu]");
    if (btn) btn.focus();
  }
}

function checkPillHtml(id) {
  const res = accountChecks.get(id);
  if (!res) return "";
  const [cls, text] = CHECK_PILLS[res.status] || CHECK_PILLS.unknown;
  return `<span class="set-tag ${cls}" title="${esc(res.summary)}">${text} · ${new Date(res.checked_at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</span>`;
}

function buildAccountCard(a, idx, accounts) {
  const last = accounts.length - 1;
  const pct = a.daily_limit > 0 ? Math.min(100, Math.max(0, (a.daily_used / a.daily_limit) * 100)) : 0;
  const checkRes = accountChecks.get(a.id);
  const row = document.createElement("div");
  row.className = `set-row set-acc-row${a.enabled ? "" : " disabled"}`;
  row.dataset.accId = a.id;
  row.innerHTML = `
    <div class="set-acc-grip" draggable="true" title="拖动调整顺序" aria-hidden="true">
      <span class="set-acc-dots">⠿</span>
      <span class="set-acc-rank">${idx + 1}</span>
    </div>
    <div class="set-copy">
      <div class="set-title">
        <span>${esc(a.label)}</span>
        <span class="set-tag">${esc(sfShortLabel(a.storefront))}</span>
        ${checkRes ? checkPillHtml(a.id) : `<span class="set-tag ${a.state_ready ? "ok" : "warn"}">${a.state_ready ? "已登录" : "未登录"}</span>`}
        ${a.enabled ? "" : `<span class="set-tag">已停用</span>`}
        ${a.in_cooldown ? `<span class="set-tag danger">冷却中 ${a.cooldown_remaining_secs}s</span>` : ""}
        ${(a.region_tags || []).map((t) => `<span class="set-tag lossless">${esc(t)}</span>`).join("")}
      </div>
      <span class="set-desc">今天已用 ${a.daily_used} / ${a.daily_limit} 首</span>
      ${checkRes && checkRes.summary ? `<span class="set-desc">检测结果：${esc(checkRes.summary)}</span>` : ""}
      ${a.last_error ? `<span class="set-desc set-desc-err">最近错误：${esc(a.last_error)}</span>` : ""}
      <div class="set-quota-bar" aria-hidden="true"><span style="width:${pct.toFixed(1)}%"></span></div>
    </div>
    <div class="set-ctrl">
      ${!a.state_ready ? `<button class="btn btn-sm btn-primary" data-act="login" type="button">登录</button>` : ""}
      <button class="set-more-btn" data-acc-menu type="button" aria-haspopup="menu" aria-expanded="false" aria-label="账号「${esc(a.label)}」更多操作">⋯</button>
    </div>
  `;

  row.querySelector(".set-acc-grip").addEventListener("dragstart", (e) => {
    if (isMobileViewport()) {
      e.preventDefault();
      return;
    }
    closeActionMenu();
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", a.id);
    e.dataTransfer.setDragImage(row, 20, 20);
    setTimeout(() => row.classList.add("dragging"), 0);
  });

  const loginBtn = row.querySelector('[data-act="login"]');
  if (loginBtn) {
    loginBtn.addEventListener("click", () => openAppleLogin(a));
  }

  const moveAccount = (targetIdx) => {
    const ids = accounts.map((x) => x.id);
    ids.splice(idx, 1);
    ids.splice(targetIdx, 0, a.id);
    saveAccountOrder(ids, a.id);
  };

  const menuBtn = row.querySelector("[data-acc-menu]");
  menuBtn.addEventListener("click", () => {
    const items = [
      { label: "编辑", actionId: "edit", onSelect: () => openAccountEditor(a) },
      {
        label: "检测登录状态",
        actionId: "check",
        onSelect: () => withToast(async () => {
          toast(`正在检测「${a.label}」的登录状态…`, "ok");
          const res = await apiFetch(`/api/accounts/${encodeURIComponent(a.id)}/check-session`, { method: "POST" });
          accountChecks.set(a.id, res);
          toast(`「${a.label}」${res.summary}`, res.valid ? "ok" : "warn");
          await reloadAccounts();
        }),
      },
    ];
    if (a.state_ready) {
      items.push({ label: "重新登录", actionId: "relogin", onSelect: () => openAppleLogin(a) });
    }
    if (idx > 0) {
      items.push({ label: "置顶", actionId: "top", onSelect: () => moveAccount(0) });
      items.push({ label: "上移", actionId: "up", onSelect: () => moveAccount(idx - 1) });
    }
    if (idx < last) {
      items.push({ label: "下移", actionId: "down", onSelect: () => moveAccount(idx + 1) });
    }
    if (a.in_cooldown) {
      items.push({
        label: "清除冷却",
        actionId: "cooldown",
        onSelect: () => withToast(async () => {
          await patchAccount(a.id, { clear_cooldown: true });
          toast("已清除冷却", "ok");
          await reloadAccounts();
        }),
      });
    }
    items.push({ type: "divider" });
    items.push({
      label: a.enabled ? "停用" : "启用",
      actionId: "toggle",
      onSelect: () => withToast(async () => {
        await patchAccount(a.id, { enabled: !a.enabled });
        toast(a.enabled ? `已停用「${a.label}」` : `已启用「${a.label}」`, "ok");
        await reloadAccounts();
      }),
    });
    items.push({
      label: "删除",
      actionId: "delete",
      danger: true,
      onSelect: () => withToast(async () => {
        if (!window.confirm(`删除账号「${a.label}」？\n\n账号会从列表移除；位于账号目录内的会话文件会改名为 .removed_* 保留。`)) return;
        await apiFetch(`/api/accounts/${encodeURIComponent(a.id)}`, { method: "DELETE" });
        accountChecks.delete(a.id);
        toast("已删除账号", "ok");
        await reloadAccounts();
      }),
    });
    openActionMenu(menuBtn, items, { align: "right", ariaLabel: `账号「${a.label}」操作` });
  });
  return row;
}

// ---- Account editor ---------------------------------------------------------

let editingAccount = null;

function openAccountEditor(a) {
  editingAccount = a;
  $("accEditLabel").value = a.label;
  $("accEditTags").value = a.region_tags.join(", ");
  $("accEditLimit").value = a.daily_limit;
  $("accEditSf").innerHTML = `${a.storefront ? "" : `<option value="">待识别</option>`}${storefrontOptions(a.storefront)}`;
  $("accEditSf").disabled = Boolean(a.detected_storefront);
  $("accEditSfHint").textContent = a.detected_storefront
    ? "区服由登录会话自动识别，无需手动设置"
    : "会话中没有区服信息时，以此处设置为准";
  $("accEditMsg").textContent = "";
  $("accEditModal").classList.remove("hidden");
  $("accEditLabel").focus();
}

function closeAccountEditor() {
  $("accEditModal").classList.add("hidden");
  editingAccount = null;
}

async function submitAccountEditor(e) {
  e.preventDefault();
  const btn = e.submitter;
  if (btn) btn.disabled = true;
  try {
    const body = {
      label: $("accEditLabel").value.trim(),
      region_tags: $("accEditTags").value.split(/[,，]/).map((t) => t.trim()).filter(Boolean),
      daily_limit: Number($("accEditLimit").value),
    };
    if (!body.label) throw new Error("请填写账号别名");
    if (!$("accEditSf").disabled && $("accEditSf").value) body.storefront = $("accEditSf").value;
    await patchAccount(editingAccount.id, body);
    closeAccountEditor();
    toast("账号信息已保存", "ok");
    await withToast(reloadAccounts);
  } catch (err) {
    $("accEditMsg").textContent = err.message;
  } finally {
    if (btn) btn.disabled = false;
  }
}

// ---- Interactive Apple login --------------------------------------------------

const LOGIN_SESSIONS_URL = "/api/accounts/login-sessions";
let appleLogin = null; // { account, sessionId, timer, deadline } while the modal is open

function showAppleLoginStep(step, busyText = "") {
  $("appleLoginForm").classList.toggle("hidden", step !== "form");
  $("appleLoginBusy").classList.toggle("hidden", step !== "busy");
  $("appleCodeForm").classList.toggle("hidden", step !== "code");
  $("appleLoginBusyText").textContent = busyText;
}

function openAppleLogin(account = null) {
  appleLogin = { account, sessionId: null, timer: null, deadline: 0 };
  $("appleLoginTitle").textContent = !account ? "登录 Apple 账号" : (account.state_ready ? "重新登录 Apple 账号" : "登录已绑定的账号");
  $("appleLoginForm").reset();
  $("appleLoginLabel").value = account ? account.label : "";
  $("appleLoginLabel").readOnly = Boolean(account);
  $("appleLoginNote").classList.toggle("hidden", !account);
  $("appleLoginNote").textContent = account ? "登录成功后将保留原有别名、优先级、每日配额和标签，并清除冷却与错误记录。" : "";
  $("appleLoginMsg").textContent = "";
  showAppleLoginStep("form");
  $("appleLoginModal").classList.remove("hidden");
  $(account ? "appleLoginEmail" : "appleLoginLabel").focus();
}

function hideAppleLogin() {
  if (appleLogin) clearTimeout(appleLogin.timer);
  appleLogin = null;
  $("appleLoginPass").value = $("appleCodeInput").value = "";
  $("appleLoginModal").classList.add("hidden");
}

function appleLoginSucceeded(flow, sess) {
  if (appleLogin === flow) hideAppleLogin();
  accountChecks.delete(sess.account.id);
  toast(`「${sess.account.label}」登录成功${sess.account.storefront ? `（${sess.account.storefront}）` : ""}`, "ok");
  withToast(reloadAccounts);
}

async function cancelAppleLogin() {
  const flow = appleLogin;
  hideAppleLogin();
  if (!flow || !flow.sessionId) return;
  await withToast(async () => {
    const { session } = await apiFetch(`${LOGIN_SESSIONS_URL}/${flow.sessionId}`, { method: "DELETE" });
    if (session.status === "succeeded") appleLoginSucceeded(flow, session); // finished just before the cancel
    else toast("已取消登录", "warn");
  });
}

function appleLoginFailed(message) {
  appleLogin.sessionId = null;
  $("appleLoginMsg").textContent = message;
  showAppleLoginStep("form");
  $("appleLoginPass").focus();
}

function handleAppleLoginSession(flow, sess) {
  if (appleLogin !== flow) return;
  if (sess.status === "succeeded") { appleLoginSucceeded(flow, sess); return; }
  if (sess.status === "awaiting_2fa") {
    if ($("appleCodeForm").classList.contains("hidden")) {
      $("appleCodeInput").value = "";
      $("appleCodeMsg").textContent = "";
      showAppleLoginStep("code");
      $("appleCodeInput").focus();
    }
    const left = Math.max(0, Math.round((flow.deadline - Date.now()) / 1000));
    $("appleCodeTimer").textContent = `剩余 ${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
  } else if (sess.status === "starting") {
    showAppleLoginStep("busy", "正在连接 Apple 并验证账号…");
  } else if (sess.status === "verifying") {
    showAppleLoginStep("busy", "正在验证双重认证码…");
  } else {
    const detail = sess.error_detail ? `\n${sess.error_detail}` : "";
    appleLoginFailed(sess.status === "cancelled" ? "登录已取消" : `${sess.error || "登录失败，请重试"}${detail}`);
    return;
  }
  clearTimeout(flow.timer);
  flow.timer = setTimeout(() => pollAppleLogin(flow), 1000);
}

async function pollAppleLogin(flow) {
  try {
    const { session } = await apiFetch(`${LOGIN_SESSIONS_URL}/${flow.sessionId}`);
    handleAppleLoginSession(flow, session);
  } catch (err) {
    if (appleLogin !== flow) return;
    // Transient network trouble: keep polling until the server-side session must have ended.
    if (!err.status && Date.now() < flow.deadline) flow.timer = setTimeout(() => pollAppleLogin(flow), 2000);
    else appleLoginFailed(err.message);
  }
}

async function submitAppleLogin(e) {
  e.preventDefault();
  const flow = appleLogin;
  const body = {
    label: $("appleLoginLabel").value.trim(),
    email: $("appleLoginEmail").value.trim(),
    password: $("appleLoginPass").value,
    account_id: flow.account ? flow.account.id : null,
    no_library_init: $("appleLoginNoLib").checked,
  };
  $("appleLoginPass").value = "";
  $("appleLoginMsg").textContent = "";
  showAppleLoginStep("busy", "正在连接 Apple 并验证账号…");
  try {
    const { session } = await apiFetch(LOGIN_SESSIONS_URL, { method: "POST", body });
    flow.sessionId = session.id;
    flow.deadline = Date.now() + (session.expires_at - session.created_at) * 1000;
    if (appleLogin !== flow) { // closed while the request was in flight
      await apiFetch(`${LOGIN_SESSIONS_URL}/${session.id}`, { method: "DELETE" });
      return;
    }
    handleAppleLoginSession(flow, session);
  } catch (err) {
    if (appleLogin === flow) appleLoginFailed(err.message);
  }
}

async function submitAppleCode(e) {
  e.preventDefault();
  const flow = appleLogin;
  const code = $("appleCodeInput").value;
  clearTimeout(flow.timer);
  showAppleLoginStep("busy", "正在验证双重认证码…");
  try {
    const { session } = await apiFetch(`${LOGIN_SESSIONS_URL}/${flow.sessionId}/2fa`, { method: "POST", body: { code } });
    handleAppleLoginSession(flow, session);
  } catch (err) {
    if (appleLogin !== flow) return;
    toast(err.message, "err");
    pollAppleLogin(flow); // the server knows whether it still wants a code
  }
}

function bindAccountModals() {
  $("appleLoginForm").addEventListener("submit", submitAppleLogin);
  $("appleCodeForm").addEventListener("submit", submitAppleCode);
  $("appleCodeInput").addEventListener("input", (e) => { e.target.value = e.target.value.replace(/[^0-9]/g, ""); });
  ["appleLoginClose", "appleLoginCancel", "appleCodeCancel"].forEach((id) => $(id).addEventListener("click", cancelAppleLogin));
  $("accEditForm").addEventListener("submit", submitAccountEditor);
  ["accEditClose", "accEditCancel"].forEach((id) => $(id).addEventListener("click", closeAccountEditor));
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape" || e.isComposing) return;
    if (appleLogin) cancelAppleLogin();
    else if (editingAccount) closeAccountEditor();
  });
  window.addEventListener("pagehide", () => { // closing the tab must not leave a login waiting on the server
    if (appleLogin && appleLogin.sessionId) {
      fetch(`${LOGIN_SESSIONS_URL}/${appleLogin.sessionId}`, { method: "DELETE", credentials: "same-origin", keepalive: true });
    }
  });
}

const SUBSONIC_SFS = ["TW", "US", "HK", "CN", "JP"]; // storefronts offered for OpenSubsonic clients

function isLanHostname(host) {
  const h = String(host || "").trim().toLowerCase().replace(/^\[|\]$/g, "").replace(/\.$/, "");
  if (!h) return false;
  if (h === "localhost" || h === "::1" || h.endsWith(".local") || h.endsWith(".lan") || h.endsWith(".internal") || h.endsWith(".home.arpa")) {
    return true;
  }
  const m = h.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (m) {
    const [a, b] = [Number(m[1]), Number(m[2])];
    if (a === 127 || a === 10 || a === 0) return true;
    if (a === 192 && b === 168) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 169 && b === 254) return true;
    if (a === 100 && b >= 64 && b <= 127) return true;
    return false;
  }
  if (h.includes(":")) {
    return h.startsWith("fc") || h.startsWith("fd") || h.startsWith("fe80:");
  }
  return false;
}

function isPlainHttpNonLanUrl(raw) {
  const s = String(raw || "").trim();
  if (!s) return false;
  try {
    const u = new URL(s);
    return u.protocol === "http:" && !isLanHostname(u.hostname);
  } catch (_) {
    return false;
  }
}

const SETTINGS_TABS = [
  ["accounts", "账号"],
  ["download", "下载"],
  ["playback", "播放"],
  ["members", "成员"],
  ["system", "系统"],
];

function normalizeSettingsSection(raw) {
  const sec = String(raw || "").trim().toLowerCase();
  if (sec === "policy" || sec === "download") return "download";
  if (sec === "playback") return "playback";
  if (sec === "users" || sec === "members") return "members";
  if (sec === "system") return "system";
  return "accounts";
}

const SETTINGS_FIELDS = [
  { key: "output_format", tab: "download", type: "string", inputId: "cfgFormat" },
  { key: "metadata_lang", tab: "download", type: "string", inputId: "cfgLang" },
  { key: "simplify_lyrics", tab: "download", type: "bool", inputId: "cfgSimplifyLyrics" },
  { key: "write_lrc", tab: "download", type: "bool", inputId: "cfgWriteLrc" },
  { key: "auto_sync_subscriptions", tab: "download", type: "bool", inputId: "cfgAutoSync" },
  { key: "auto_sync_interval_hours", tab: "download", type: "int", inputId: "cfgAutoSyncHours", min: 6, max: 168, label: "检查间隔" },
  { key: "auto_enqueue_synced", tab: "download", type: "bool", inputId: "cfgAutoEnqueue" },
  { key: "auto_region_upgrade", tab: "download", type: "bool", inputId: "cfgAutoRegionUpgrade" },
  { key: "auto_region_upgrade_unknown_source", tab: "download", type: "bool", inputId: "cfgAutoRegionUpgradeUnknown" },
  { key: "delete_replaced_files", tab: "download", type: "bool", inputId: "cfgDeleteReplacedFiles" },
  { key: "concurrency", tab: "download", advanced: true, type: "int", inputId: "cfgConc", min: 1, max: 4, label: "同时下载几首" },
  { key: "throttle_min_secs", tab: "download", advanced: true, type: "float", inputId: "cfgTMin", min: 0, max: 60, label: "最短间隔" },
  { key: "throttle_max_secs", tab: "download", advanced: true, type: "float", inputId: "cfgTMax", min: 0, max: 120, label: "最长间隔" },
  { key: "ondemand_prefetch_album_first", tab: "playback", type: "bool", inputId: "cfgAlbumFirst" },
  { key: "ondemand_prefetch_count", tab: "playback", type: "select_int", inputId: "cfgPrefetch" },
  { key: "auto_complete_album_mode", tab: "playback", type: "string", inputId: "cfgAlbumMode" },
  { key: "auto_complete_album_max_tracks", tab: "playback", type: "int", inputId: "cfgAlbumMax", min: 1, max: 50, label: "不补齐的专辑曲目数" },
  { key: "auto_quota_reserve", tab: "playback", type: "int", inputId: "cfgQuotaReserve", min: 0, max: 400, label: "留给手动下载的额度" },
  { key: "subsonic_storefront", tab: "playback", type: "string", inputId: "cfgSubsonicSf" },
  { key: "subsonic_chart_storefronts", tab: "playback", type: "sf_list", inputId: "cfgChartSfs" },
];

function extractSettingsSnapshot(raw) {
  const s = raw || {};
  return {
    output_format: String(s.output_format || "flac"),
    metadata_lang: String(s.metadata_lang || "zh-Hans-CN"),
    simplify_lyrics: Boolean(s.simplify_lyrics),
    write_lrc: Boolean(s.write_lrc),
    auto_sync_subscriptions: Boolean(s.auto_sync_subscriptions),
    auto_sync_interval_hours: Number(s.auto_sync_interval_hours ?? 24),
    auto_enqueue_synced: Boolean(s.auto_enqueue_synced),
    auto_region_upgrade: s.auto_region_upgrade !== false,
    auto_region_upgrade_unknown_source: Boolean(s.auto_region_upgrade_unknown_source),
    delete_replaced_files: Boolean(s.delete_replaced_files),
    concurrency: Number(s.concurrency ?? 3),
    throttle_min_secs: Number(s.throttle_min_secs ?? 0),
    throttle_max_secs: Number(s.throttle_max_secs ?? 0),
    ondemand_prefetch_album_first: Boolean(s.ondemand_prefetch_album_first),
    ondemand_prefetch_count: Number(s.ondemand_prefetch_count ?? 1),
    auto_complete_album_mode: String(s.auto_complete_album_mode || "off"),
    auto_complete_album_max_tracks: Number(s.auto_complete_album_max_tracks ?? 20),
    auto_quota_reserve: Number(s.auto_quota_reserve ?? 50),
    subsonic_storefront: String(s.subsonic_storefront || ""),
    subsonic_chart_storefronts: Array.isArray(s.subsonic_chart_storefronts)
      ? s.subsonic_chart_storefronts.map((c) => String(c || "").trim().toUpperCase()).filter(Boolean)
      : [],
  };
}

function makeDraftFromSnapshot(snap) {
  const d = {};
  for (const spec of SETTINGS_FIELDS) {
    if (spec.type === "int" || spec.type === "float") d[spec.key] = String(snap[spec.key]);
    else if (spec.type === "sf_list") d[spec.key] = [...snap[spec.key]];
    else d[spec.key] = snap[spec.key];
  }
  return d;
}

function formatChartSfsSummary(list) {
  const ordered = SUBSONIC_SFS.filter((id) => (list || []).includes(id));
  if (!ordered.length) return "跟随上面的区";
  return ordered.map((id) => sfShortLabel(id)).join("、");
}

async function renderSettings(root) {
  const [accRes, setRes, usrRes, tokRes] = await Promise.all([
    apiFetch("/api/accounts"),
    apiFetch("/api/settings"),
    apiFetch("/api/users"),
    apiFetch("/api/api-tokens"),
  ]);
  if (!root.isConnected) return; // another page was opened meanwhile

  latestAccountsCache = accRes.accounts || [];
  state.settings = setRes.settings;
  let usersList = usrRes.users || [];
  let tokensList = tokRes.tokens || [];

  let activeTab = normalizeSettingsSection(state.viewParam && state.viewParam.section);
  let manualBindOpen = false;
  let advancedExpanded = false;
  let chartPickerOpen = false;
  let createUserOpen = false;
  let publicUrlOpen = false;
  let createTokOpen = false;
  let revokedExpanded = false;
  let activeShare = null;
  let lastCreatedToken = null; // { raw, scopeLabel }
  let openResetUserId = null;

  let saved = extractSettingsSnapshot(setRes.settings);
  let draft = makeDraftFromSnapshot(saved);
  const editVersion = Object.fromEntries(SETTINGS_FIELDS.map((f) => [f.key, 0]));
  const fieldErrors = {};
  let saveError = "";
  let saving = false;

  const isFieldDirty = (spec) => {
    const k = spec.key;
    if (spec.type === "bool") return Boolean(draft[k]) !== Boolean(saved[k]);
    if (spec.type === "string") return String(draft[k] ?? "") !== String(saved[k] ?? "");
    if (spec.type === "select_int") return Number(draft[k]) !== Number(saved[k]);
    if (spec.type === "sf_list") {
      const a = new Set((draft[k] || []).map((x) => String(x).toUpperCase()));
      const b = new Set((saved[k] || []).map((x) => String(x).toUpperCase()));
      if (a.size !== b.size) return true;
      for (const x of a) if (!b.has(x)) return true;
      return false;
    }
    const raw = String(draft[k] ?? "").trim();
    if (!raw) return true;
    const n = Number(raw);
    if (!Number.isFinite(n)) return true;
    if (spec.type === "int" && !Number.isInteger(n)) return true;
    return n !== Number(saved[k]);
  };

  const hasUnsavedChanges = () => SETTINGS_FIELDS.some(isFieldDirty);

  const validateNumericField = (spec) => {
    const raw = String(draft[spec.key] ?? "").trim();
    if (!raw) return `请填写${spec.label}`;
    const n = Number(raw);
    if (!Number.isFinite(n)) return `${spec.label}必须是有效数字`;
    if (spec.type === "int" && !Number.isInteger(n)) return `${spec.label}必须是 ${spec.min}–${spec.max} 的整数`;
    if (n < spec.min || n > spec.max) {
      return spec.type === "int"
        ? `${spec.label}必须是 ${spec.min}–${spec.max} 的整数`
        : `${spec.label}必须在 ${spec.min}–${spec.max} 之间`;
    }
    return "";
  };

  const computePatchAndErrors = () => {
    const patch = {};
    const invalid = [];
    for (const spec of SETTINGS_FIELDS) {
      if (!isFieldDirty(spec)) continue;
      if (spec.type === "int" || spec.type === "float") {
        const msg = validateNumericField(spec);
        if (msg) {
          invalid.push({ spec, message: msg });
        } else {
          patch[spec.key] = Number(String(draft[spec.key]).trim());
        }
      } else if (spec.type === "select_int") {
        patch[spec.key] = Number(draft[spec.key]);
      } else if (spec.type === "bool") {
        patch[spec.key] = Boolean(draft[spec.key]);
      } else if (spec.type === "sf_list") {
        patch[spec.key] = SUBSONIC_SFS.filter((id) => (draft[spec.key] || []).includes(id));
      } else {
        patch[spec.key] = String(draft[spec.key] ?? "");
      }
    }
    return { patch, invalid };
  };

  const onBeforeUnload = (e) => {
    if (!hasUnsavedChanges()) return;
    e.preventDefault();
    e.returnValue = "";
  };
  window.addEventListener("beforeunload", onBeforeUnload);
  state.beforeLeaveView = () => {
    if (!hasUnsavedChanges()) return true;
    return window.confirm("下载或播放设置还有改动没保存，确定要离开吗？");
  };
  state.onSameViewParam = (param) => {
    if (param && param.section) switchTab(normalizeSettingsSection(param.section));
  };
  let saveBarResizeObs = null;
  state.viewCleanup = () => {
    window.removeEventListener("beforeunload", onBeforeUnload);
    if (saveBarResizeObs) {
      saveBarResizeObs.disconnect();
      saveBarResizeObs = null;
    }
    closeActionMenu();
  };

  root.innerHTML = `
    <div class="settings-shell" id="settingsShell">
      <div class="page-head settings-head"><h1 class="page-title">设置</h1></div>
      <div class="settings-tabs-bar">
        <div class="discover-source-tabs" id="settingsTabs" role="tablist" aria-label="设置分类">
          ${SETTINGS_TABS.map(([id, label]) => `
            <button
              class="discover-source-btn${activeTab === id ? " active" : ""}"
              data-settings-tab="${id}"
              role="tab"
              aria-selected="${activeTab === id ? "true" : "false"}"
              type="button"
            >${esc(label)}</button>
          `).join("")}
        </div>
      </div>
      <div id="settingsTabPanel" class="settings-panel" role="tabpanel"></div>
      <div id="settingsSaveDock" class="settings-save-dock hidden">
        <div class="settings-save-dock-inner">
          <div id="settingsSaveBar" class="settings-save-bar hidden" role="region" aria-label="未保存的改动">
            <div class="settings-save-main">
              <span class="settings-save-text" id="settingsSaveText">有改动还没保存</span>
              <div class="settings-save-actions">
                <button class="btn btn-sm" id="discardSettingsBtn" type="button">放弃</button>
                <button class="btn btn-sm btn-primary" id="saveSettingsBtn" type="button">保存</button>
              </div>
            </div>
            <div class="settings-save-err hidden" id="settingsSaveErr" role="alert"></div>
          </div>
        </div>
      </div>
    </div>
  `;

  const shellEl = $("settingsShell");
  const tabsEl = $("settingsTabs");
  const panelEl = $("settingsTabPanel");
  const saveDockEl = $("settingsSaveDock");
  const saveBarEl = $("settingsSaveBar");
  const saveTextEl = $("settingsSaveText");
  const saveErrEl = $("settingsSaveErr");
  const discardBtn = $("discardSettingsBtn");
  const saveBtn = $("saveSettingsBtn");

  function syncFieldErrorsUi() {
    for (const spec of SETTINGS_FIELDS) {
      if (spec.type !== "int" && spec.type !== "float") continue;
      const errEl = $(`err_${spec.key}`);
      const inp = $(spec.inputId);
      const msg = fieldErrors[spec.key] || "";
      if (errEl) {
        errEl.textContent = msg;
        errEl.classList.toggle("hidden", !msg);
      }
      if (inp) {
        inp.classList.toggle("is-invalid", Boolean(msg));
        if (msg) inp.setAttribute("aria-invalid", "true");
        else inp.removeAttribute("aria-invalid");
      }
    }
  }

  const syncSaveBarReserve = () => {
    if (!root.isConnected) return;
    if (saveBarEl.classList.contains("hidden")) {
      shellEl.style.removeProperty("--save-bar-reserve");
      return;
    }
    const h = Math.ceil(saveBarEl.getBoundingClientRect().height || saveBarEl.offsetHeight || 56);
    shellEl.style.setProperty("--save-bar-reserve", `${h + 16}px`);
  };
  if (typeof ResizeObserver === "function") {
    saveBarResizeObs = new ResizeObserver(syncSaveBarReserve);
    saveBarResizeObs.observe(saveBarEl);
  }

  function updateSaveBar() {
    if (!root.isConnected) return;
    const visible = hasUnsavedChanges() || saving;
    saveDockEl.classList.toggle("hidden", !visible);
    saveBarEl.classList.toggle("hidden", !visible);
    shellEl.classList.toggle("has-save-bar", visible);
    saveBtn.disabled = saving;
    discardBtn.disabled = saving;
    saveBtn.textContent = saving ? "保存中…" : "保存";
    saveTextEl.textContent = saving ? "正在保存改动…" : "有改动还没保存";
    saveErrEl.textContent = saveError;
    saveErrEl.classList.toggle("hidden", !saveError);
    syncSaveBarReserve();
  }

  function markDraftEdited(key, value) {
    draft[key] = value;
    editVersion[key] += 1;
    if (fieldErrors[key]) {
      fieldErrors[key] = "";
      syncFieldErrorsUi();
    }
    if (saveError) saveError = "";
    updateSaveBar();
  }

  function syncMountedControl(spec) {
    const el = $(spec.inputId);
    if (!el) return;
    if (spec.type === "bool") {
      el.checked = Boolean(draft[spec.key]);
      if (spec.key === "auto_region_upgrade") {
        const sub = $("cfgAutoRegionUpgradeUnknown");
        if (sub) {
          sub.disabled = !draft.auto_region_upgrade;
          sub.closest(".set-row")?.classList.toggle("is-disabled", !draft.auto_region_upgrade);
        }
      }
    } else if (spec.type === "sf_list") {
      const selected = new Set(draft[spec.key] || []);
      el.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
        cb.checked = selected.has(cb.value);
      });
      if ($("chartSfsSummary")) $("chartSfsSummary").textContent = formatChartSfsSummary(draft[spec.key]);
    } else {
      el.value = String(draft[spec.key] ?? "");
      if (spec.key === "concurrency" && $("advSummaryVal")) {
        const num = Number(String(draft.concurrency).trim());
        $("advSummaryVal").textContent = `${Number.isFinite(num) && String(draft.concurrency).trim() !== "" ? num : saved.concurrency} 首`;
      }
    }
  }

  discardBtn.addEventListener("click", () => {
    if (saving) return;
    draft = makeDraftFromSnapshot(saved);
    for (const k of Object.keys(fieldErrors)) fieldErrors[k] = "";
    saveError = "";
    for (const spec of SETTINGS_FIELDS) syncMountedControl(spec);
    syncFieldErrorsUi();
    updateSaveBar();
  });

  saveBtn.addEventListener("click", async () => {
    if (saving) return;
    for (const k of Object.keys(fieldErrors)) fieldErrors[k] = "";
    saveError = "";
    const { patch, invalid } = computePatchAndErrors();
    if (invalid.length) {
      invalid.forEach(({ spec, message }) => { fieldErrors[spec.key] = message; });
      const first = invalid[0].spec;
      if (activeTab !== first.tab) {
        switchTab(first.tab);
      }
      if (first.advanced && !advancedExpanded) {
        advancedExpanded = true;
        renderActivePanel();
      }
      syncFieldErrorsUi();
      const targetInput = $(first.inputId);
      if (targetInput) {
        targetInput.scrollIntoView({ behavior: "smooth", block: "center" });
        targetInput.focus();
      }
      updateSaveBar();
      return;
    }
    if (!Object.keys(patch).length) {
      updateSaveBar();
      return;
    }

    saving = true;
    const sentVersions = { ...editVersion };
    updateSaveBar();
    try {
      const res = await apiFetch("/api/settings", { method: "PATCH", body: patch });
      if (!root.isConnected) return;
      state.settings = res.settings;
      saved = extractSettingsSnapshot(res.settings);
      for (const spec of SETTINGS_FIELDS) {
        if (editVersion[spec.key] === sentVersions[spec.key]) {
          if (spec.type === "int" || spec.type === "float") draft[spec.key] = String(saved[spec.key]);
          else if (spec.type === "sf_list") draft[spec.key] = [...saved[spec.key]];
          else draft[spec.key] = saved[spec.key];
          syncMountedControl(spec);
        }
      }
      toast("设置已保存", "ok");
    } catch (err) {
      if (!root.isConnected) return;
      saveError = err.message || "保存失败，请重试";
      toast(saveError, "err");
    } finally {
      saving = false;
      if (root.isConnected) updateSaveBar();
    }
  });

  // ---- Tab 1: Accounts ----
  function renderAccountsTab() {
    panelEl.innerHTML = `
      <p class="settings-note">排在前面的先用；一个区没有的歌，自动去其他区找。<span class="d-only">拖动左侧可调整顺序。</span></p>
      <div class="set-group">
        <div id="accListBox" class="set-list"></div>
      </div>
      <div class="set-actions-bar">
        <button class="btn btn-primary" id="loginAppleBtn" type="button">+ 登录 Apple 账号</button>
        <button class="btn" id="fromDirMenuBtn" type="button" aria-haspopup="menu" aria-expanded="false">从目录添加 ⌄</button>
      </div>
      <div class="manual-bind${manualBindOpen ? "" : " hidden"}" id="manualBindBox">
        <div class="field-hint">如果已在别处登录好 Hiro，可在这里填写目录路径。放在 <span class="code-inline">/data/accounts/&lt;目录名&gt;</span> 且含 <span class="code-inline">session.json</span> 的目录可直接选「自动扫描」。</div>
        <div class="toolbar">
          <input type="text" id="newAccLabel" placeholder="账号别名，例如 美区主号" style="flex:1;min-width:170px;" />
          <select id="newAccSf" style="width:128px;" aria-label="地区">
            <option value="">自动识别</option>
            ${storefrontOptions("")}
          </select>
          <input type="text" id="newAccStateDir" placeholder="会话目录，如 /data/accounts/us-main" style="flex:1;min-width:210px;" />
          <input type="number" id="newAccLimit" value="500" min="1" max="5000" style="width:100px;" title="每日额度" aria-label="每日额度" />
          <button class="btn btn-primary" id="addAccBtn" type="button">添加</button>
          <button class="btn" id="manualBindCancelBtn" type="button">取消</button>
        </div>
      </div>
    `;

    renderAccountList(latestAccountsCache);

    $("loginAppleBtn").addEventListener("click", () => openAppleLogin());
    $("fromDirMenuBtn").addEventListener("click", (e) => {
      openActionMenu(
        e.currentTarget,
        [
          {
            label: "自动扫描",
            actionId: "discover",
            onSelect: () => withToast(async () => {
              const r = await apiFetch("/api/accounts/discover", { method: "POST" });
              const n = (r.discovered || []).length;
              toast(n ? `自动发现并添加了 ${n} 个已有账号` : "没有发现新的未添加目录", "ok");
              renderAccountList(r.accounts);
            }),
          },
          {
            label: "手动填写",
            actionId: "manual",
            onSelect: () => {
              manualBindOpen = true;
              $("manualBindBox")?.classList.remove("hidden");
              $("newAccLabel")?.focus();
            },
          },
        ],
        { align: "left", ariaLabel: "从目录添加账号" },
      );
    });

    $("manualBindCancelBtn").addEventListener("click", () => {
      manualBindOpen = false;
      $("manualBindBox")?.classList.add("hidden");
    });

    $("addAccBtn").addEventListener("click", () => withToast(async () => {
      const label = $("newAccLabel").value.trim();
      if (!label) {
        toast("请填写账号别名", "warn");
        $("newAccLabel").focus();
        return;
      }
      await apiFetch("/api/accounts", {
        method: "POST",
        body: {
          label,
          storefront: $("newAccSf").value,
          daily_limit: Number($("newAccLimit").value || 500),
          state_dir: $("newAccStateDir").value.trim() || null,
        },
      });
      toast(`已添加账号「${label}」`, "ok");
      manualBindOpen = false;
      if (isTabOpen("accounts")) {
        $("newAccLabel").value = "";
        $("newAccStateDir").value = "";
        $("manualBindBox").classList.add("hidden");
      }
      await reloadAccounts();
    }));
  }

  // ---- Tab 2: Download ----
  function renderDownloadTab() {
    const lastSyncText = state.settings.last_auto_sync_at
      ? `上次检查：${new Date(state.settings.last_auto_sync_at * 1000).toLocaleString()}`
      : "还没自动检查过";
    const advConcDisplay = (() => {
      const raw = String(draft.concurrency ?? "").trim();
      const n = Number(raw);
      return raw && Number.isFinite(n) ? n : saved.concurrency;
    })();

    panelEl.innerHTML = `
      <section class="set-group">
        <div class="set-group-head"><h2 class="set-group-title">格式</h2></div>
        <div class="set-list">
          <div class="set-row">
            <label class="set-copy" for="cfgFormat">
              <span class="set-title">音频格式</span>
              <span class="set-desc">FLAC 通用无损，ALAC 为苹果原盘 M4A</span>
            </label>
            <div class="set-ctrl">
              <span class="set-select-wrap">
                <select class="set-select" id="cfgFormat">
                  <option value="flac" ${draft.output_format === "flac" ? "selected" : ""}>FLAC</option>
                  <option value="alac" ${draft.output_format === "alac" ? "selected" : ""}>ALAC</option>
                </select>
              </span>
            </div>
          </div>
          <div class="set-row">
            <label class="set-copy" for="cfgLang">
              <span class="set-title">歌名和专辑名用什么语言</span>
              <span class="set-desc">不论从哪个区下载，统一按这个语言写入歌名和专辑名</span>
            </label>
            <div class="set-ctrl">
              <span class="set-select-wrap">
                <select class="set-select" id="cfgLang">
                  <option value="zh-Hans-CN" ${draft.metadata_lang === "zh-Hans-CN" ? "selected" : ""}>简体中文</option>
                  <option value="zh-Hant-TW" ${draft.metadata_lang === "zh-Hant-TW" ? "selected" : ""}>繁體中文</option>
                  <option value="en-US" ${draft.metadata_lang === "en-US" ? "selected" : ""}>English</option>
                  <option value="ja-JP" ${draft.metadata_lang === "ja-JP" ? "selected" : ""}>日本語</option>
                </select>
              </span>
            </div>
          </div>
        </div>
      </section>

      <section class="set-group">
        <div class="set-group-head"><h2 class="set-group-title">歌词</h2></div>
        <div class="set-list">
          <div class="set-row">
            <label class="set-copy" for="cfgSimplifyLyrics">
              <span class="set-title">繁体转简体</span>
              <span class="set-desc">写入歌词时自动把繁体中文转成简体，日语原词保持不变</span>
            </label>
            <div class="set-ctrl">
              <label class="set-switch">
                <input type="checkbox" role="switch" id="cfgSimplifyLyrics" ${draft.simplify_lyrics ? "checked" : ""} />
              </label>
            </div>
          </div>
          <div class="set-row">
            <label class="set-copy" for="cfgWriteLrc">
              <span class="set-title">另存一份 .lrc 歌词文件</span>
              <span class="set-desc">歌词本来就写在歌曲文件里，一般不用开</span>
            </label>
            <div class="set-ctrl">
              <label class="set-switch">
                <input type="checkbox" role="switch" id="cfgWriteLrc" ${draft.write_lrc ? "checked" : ""} />
              </label>
            </div>
          </div>
        </div>
      </section>

      <section class="set-group">
        <div class="set-group-head"><h2 class="set-group-title">歌手订阅</h2></div>
        <div class="set-list">
          <div class="set-row">
            <label class="set-copy" for="cfgAutoSync">
              <span class="set-title">自动检查新歌</span>
              <span class="set-desc">${esc(lastSyncText)}</span>
            </label>
            <div class="set-ctrl">
              <label class="set-switch">
                <input type="checkbox" role="switch" id="cfgAutoSync" ${draft.auto_sync_subscriptions ? "checked" : ""} />
              </label>
            </div>
          </div>
          <div class="set-row sub">
            <label class="set-copy" for="cfgAutoSyncHours">
              <span class="set-title">多久检查一次</span>
              <span class="set-desc">可设 6–168 小时</span>
              <span class="set-row-error hidden" id="err_auto_sync_interval_hours" role="alert"></span>
            </label>
            <div class="set-ctrl">
              <span class="set-num-wrap">
                <input type="number" class="set-num" id="cfgAutoSyncHours" value="${esc(draft.auto_sync_interval_hours)}" min="6" max="168" step="1" inputmode="numeric" />
                <span class="set-unit">小时</span>
              </span>
            </div>
          </div>
          <div class="set-row sub">
            <label class="set-copy" for="cfgAutoEnqueue">
              <span class="set-title">查到的新歌自动下载</span>
              <span class="set-desc">检查到未入库的新歌后，直接排进下载列表</span>
            </label>
            <div class="set-ctrl">
              <label class="set-switch">
                <input type="checkbox" role="switch" id="cfgAutoEnqueue" ${draft.auto_enqueue_synced ? "checked" : ""} />
              </label>
            </div>
          </div>
        </div>
      </section>

      <section class="set-group">
        <div class="set-group-head"><h2 class="set-group-title">音质升级</h2></div>
        <div class="set-list">
          <div class="set-row">
            <label class="set-copy" for="cfgAutoRegionUpgrade">
              <span class="set-title">有更高音质时自动替换</span>
              <span class="set-desc">额度恢复后，只换歌名和时长都对得上、音质更高的同一录音</span>
            </label>
            <div class="set-ctrl">
              <label class="set-switch">
                <input type="checkbox" role="switch" id="cfgAutoRegionUpgrade" ${draft.auto_region_upgrade ? "checked" : ""} />
              </label>
            </div>
          </div>
          <div class="set-row sub${draft.auto_region_upgrade ? "" : " is-disabled"}">
            <label class="set-copy" for="cfgAutoRegionUpgradeUnknown">
              <span class="set-title">也检查来源不明的旧歌</span>
              <span class="set-desc">开启后会一起检查没有来源记录的旧歌；上面关闭时不可用</span>
            </label>
            <div class="set-ctrl">
              <label class="set-switch">
                <input type="checkbox" role="switch" id="cfgAutoRegionUpgradeUnknown" ${draft.auto_region_upgrade_unknown_source ? "checked" : ""} ${draft.auto_region_upgrade ? "" : "disabled"} />
              </label>
            </div>
          </div>
          <div class="set-row">
            <label class="set-copy" for="cfgDeleteReplacedFiles">
              <span class="set-title">换好后立刻删除旧文件</span>
              <span class="set-desc">对自动升级、手动洗版和重抓歌词都生效；核对无误后立刻删掉旧文件，删了找不回来，没通过核对的会留在回收站，关闭时也会留在回收站</span>
            </label>
            <div class="set-ctrl">
              <label class="set-switch">
                <input type="checkbox" role="switch" id="cfgDeleteReplacedFiles" ${draft.delete_replaced_files ? "checked" : ""} />
              </label>
            </div>
          </div>
        </div>
      </section>

      <section class="set-group">
        <div class="set-list">
          <button class="set-row set-row-btn" id="settingsAdvToggle" type="button" aria-expanded="${advancedExpanded ? "true" : "false"}" aria-controls="settingsAdvBody">
            <span class="set-copy">
              <span class="set-title">高级</span>
              <span class="set-desc">同时下载几首、每首之间隔多久</span>
            </span>
            <span class="set-ctrl">
              <span class="set-val"><span id="advSummaryVal">${esc(String(advConcDisplay))} 首</span><i class="set-chev" aria-hidden="true">›</i></span>
            </span>
          </button>
          <div id="settingsAdvBody" class="${advancedExpanded ? "" : "hidden"}">
            <div class="set-row sub">
              <label class="set-copy" for="cfgConc">
                <span class="set-title">同时下载几首</span>
                <span class="set-desc">可设 1–4 首</span>
                <span class="set-row-error hidden" id="err_concurrency" role="alert"></span>
              </label>
              <div class="set-ctrl">
                <span class="set-num-wrap">
                  <input type="number" class="set-num" id="cfgConc" value="${esc(draft.concurrency)}" min="1" max="4" step="1" inputmode="numeric" />
                  <span class="set-unit">首</span>
                </span>
              </div>
            </div>
            <div class="set-row sub">
              <label class="set-copy" for="cfgTMin">
                <span class="set-title">最短间隔</span>
                <span class="set-desc">每首歌之间至少停几秒，0–60 秒</span>
                <span class="set-row-error hidden" id="err_throttle_min_secs" role="alert"></span>
              </label>
              <div class="set-ctrl">
                <span class="set-num-wrap">
                  <input type="number" class="set-num" id="cfgTMin" value="${esc(draft.throttle_min_secs)}" min="0" max="60" step="0.5" inputmode="decimal" />
                  <span class="set-unit">秒</span>
                </span>
              </div>
            </div>
            <div class="set-row sub">
              <label class="set-copy" for="cfgTMax">
                <span class="set-title">最长间隔</span>
                <span class="set-desc">每首歌之间最多停几秒，0–120 秒，不能小于最短间隔</span>
                <span class="set-row-error hidden" id="err_throttle_max_secs" role="alert"></span>
              </label>
              <div class="set-ctrl">
                <span class="set-num-wrap">
                  <input type="number" class="set-num" id="cfgTMax" value="${esc(draft.throttle_max_secs)}" min="0" max="120" step="0.5" inputmode="decimal" />
                  <span class="set-unit">秒</span>
                </span>
              </div>
            </div>
          </div>
        </div>
      </section>
    `;

    $("cfgFormat").addEventListener("change", (e) => markDraftEdited("output_format", e.target.value));
    $("cfgLang").addEventListener("change", (e) => markDraftEdited("metadata_lang", e.target.value));
    $("cfgSimplifyLyrics").addEventListener("change", (e) => markDraftEdited("simplify_lyrics", e.target.checked));
    $("cfgWriteLrc").addEventListener("change", (e) => markDraftEdited("write_lrc", e.target.checked));
    $("cfgAutoSync").addEventListener("change", (e) => markDraftEdited("auto_sync_subscriptions", e.target.checked));
    $("cfgAutoSyncHours").addEventListener("input", (e) => markDraftEdited("auto_sync_interval_hours", e.target.value));
    $("cfgAutoEnqueue").addEventListener("change", (e) => markDraftEdited("auto_enqueue_synced", e.target.checked));
    $("cfgAutoRegionUpgrade").addEventListener("change", (e) => {
      const on = e.target.checked;
      markDraftEdited("auto_region_upgrade", on);
      const sub = $("cfgAutoRegionUpgradeUnknown");
      if (sub) {
        sub.disabled = !on;
        sub.closest(".set-row")?.classList.toggle("is-disabled", !on);
      }
    });
    $("cfgAutoRegionUpgradeUnknown").addEventListener("change", (e) => markDraftEdited("auto_region_upgrade_unknown_source", e.target.checked));
    $("cfgDeleteReplacedFiles").addEventListener("change", (e) => markDraftEdited("delete_replaced_files", e.target.checked));
    $("settingsAdvToggle").addEventListener("click", () => {
      advancedExpanded = !advancedExpanded;
      $("settingsAdvToggle").setAttribute("aria-expanded", String(advancedExpanded));
      $("settingsAdvBody").classList.toggle("hidden", !advancedExpanded);
    });
    $("cfgConc").addEventListener("input", (e) => {
      markDraftEdited("concurrency", e.target.value);
      const raw = e.target.value.trim();
      const n = Number(raw);
      if ($("advSummaryVal")) $("advSummaryVal").textContent = `${raw && Number.isFinite(n) ? n : saved.concurrency} 首`;
    });
    $("cfgTMin").addEventListener("input", (e) => markDraftEdited("throttle_min_secs", e.target.value));
    $("cfgTMax").addEventListener("input", (e) => markDraftEdited("throttle_max_secs", e.target.value));
    syncFieldErrorsUi();
  }

  // ---- Tab 3: Playback ----
  function renderPlaybackTab() {
    panelEl.innerHTML = `
      <section class="set-group">
        <div class="set-group-head"><h2 class="set-group-title">点播</h2></div>
        <div class="set-list">
          <div class="set-row">
            <label class="set-copy" for="cfgAlbumFirst">
              <span class="set-title">打开专辑时先备好第 1 首</span>
              <span class="set-desc">点开就能响；第 1 首不在库里时用掉 1 首额度</span>
            </label>
            <div class="set-ctrl">
              <label class="set-switch">
                <input type="checkbox" role="switch" id="cfgAlbumFirst" ${draft.ondemand_prefetch_album_first ? "checked" : ""} />
              </label>
            </div>
          </div>
          <div class="set-row">
            <label class="set-copy" for="cfgPrefetch">
              <span class="set-title">提前备好后面几首</span>
              <span class="set-desc">听在线专辑、榜单或歌单时，提前备好后面还没入库的歌</span>
            </label>
            <div class="set-ctrl">
              <span class="set-select-wrap">
                <select class="set-select" id="cfgPrefetch">
                  <option value="0" ${Number(draft.ondemand_prefetch_count) === 0 ? "selected" : ""}>关闭</option>
                  <option value="1" ${Number(draft.ondemand_prefetch_count) === 1 ? "selected" : ""}>1 首</option>
                  <option value="2" ${Number(draft.ondemand_prefetch_count) === 2 ? "selected" : ""}>2 首</option>
                </select>
              </span>
            </div>
          </div>
          <div class="set-row">
            <label class="set-copy" for="cfgAlbumMode">
              <span class="set-title">听过后补齐整张专辑</span>
              <span class="set-desc">只有管理员点播会补齐，群星合辑自动跳过</span>
            </label>
            <div class="set-ctrl">
              <span class="set-select-wrap">
                <select class="set-select" id="cfgAlbumMode">
                  <option value="off" ${draft.auto_complete_album_mode === "off" ? "selected" : ""}>关闭</option>
                  <option value="album_only" ${draft.auto_complete_album_mode === "album_only" ? "selected" : ""}>仅从专辑页点播</option>
                  <option value="all" ${draft.auto_complete_album_mode === "all" ? "selected" : ""}>所有管理员点播</option>
                </select>
              </span>
            </div>
          </div>
          <div class="set-row sub">
            <label class="set-copy" for="cfgAlbumMax">
              <span class="set-title">多大的专辑不补</span>
              <span class="set-desc">超过这个数的精选集、豪华版不补（1–50 首）</span>
              <span class="set-row-error hidden" id="err_auto_complete_album_max_tracks" role="alert"></span>
            </label>
            <div class="set-ctrl">
              <span class="set-num-wrap">
                <input type="number" class="set-num" id="cfgAlbumMax" value="${esc(draft.auto_complete_album_max_tracks)}" min="1" max="50" step="1" inputmode="numeric" />
                <span class="set-unit">首</span>
              </span>
            </div>
          </div>
          <div class="set-row">
            <label class="set-copy" for="cfgQuotaReserve">
              <span class="set-title">给手动下载留多少额度</span>
              <span class="set-desc">剩余额度低于这个数，自动任务先停（0–400 首）</span>
              <span class="set-row-error hidden" id="err_auto_quota_reserve" role="alert"></span>
            </label>
            <div class="set-ctrl">
              <span class="set-num-wrap">
                <input type="number" class="set-num" id="cfgQuotaReserve" value="${esc(draft.auto_quota_reserve)}" min="0" max="400" step="1" inputmode="numeric" />
                <span class="set-unit">首</span>
              </span>
            </div>
          </div>
        </div>
      </section>

      <section class="set-group">
        <div class="set-group-head"><h2 class="set-group-title">手机播放器里的榜单</h2></div>
        <div class="set-list">
          <div class="set-row">
            <label class="set-copy" for="cfgSubsonicSf">
              <span class="set-title">榜单和搜索用哪个区</span>
              <span class="set-desc">决定手机播放器里的精选歌单、在线搜索和默认榜单来自哪个区</span>
            </label>
            <div class="set-ctrl">
              <span class="set-select-wrap">
                <select class="set-select" id="cfgSubsonicSf">
                  <option value="" ${draft.subsonic_storefront === "" ? "selected" : ""}>跟随第一个账号</option>
                  ${SUBSONIC_SFS.map((id) => `<option value="${id}" ${draft.subsonic_storefront === id ? "selected" : ""}>${esc(sfShortLabel(id))}</option>`).join("")}
                </select>
              </span>
            </div>
          </div>
          <button class="set-row set-row-btn" id="cfgChartSfsToggle" type="button" aria-expanded="${chartPickerOpen ? "true" : "false"}" aria-controls="cfgChartSfs">
            <span class="set-copy">
              <span class="set-title">显示哪些区的热门 50 首</span>
              <span class="set-desc">可多选；都不选时只显示上面那个区的榜单</span>
            </span>
            <span class="set-ctrl">
              <span class="set-val"><span id="chartSfsSummary">${esc(formatChartSfsSummary(draft.subsonic_chart_storefronts))}</span><i class="set-chev" aria-hidden="true">›</i></span>
            </span>
          </button>
          <div id="cfgChartSfs" class="set-chart-picker${chartPickerOpen ? "" : " hidden"}">
            ${SUBSONIC_SFS.map((id) => `
              <label class="set-chart-chip">
                <input type="checkbox" value="${id}" ${(draft.subsonic_chart_storefronts || []).includes(id) ? "checked" : ""} />
                <span>${esc(sfShortLabel(id))}</span>
              </label>
            `).join("")}
            <p class="set-chart-hint">勾选后，手机播放器歌单页顶部会依次显示这些区的热门 50 首。</p>
          </div>
        </div>
      </section>
    `;

    $("cfgAlbumFirst").addEventListener("change", (e) => markDraftEdited("ondemand_prefetch_album_first", e.target.checked));
    $("cfgPrefetch").addEventListener("change", (e) => markDraftEdited("ondemand_prefetch_count", Number(e.target.value)));
    $("cfgAlbumMode").addEventListener("change", (e) => markDraftEdited("auto_complete_album_mode", e.target.value));
    $("cfgAlbumMax").addEventListener("input", (e) => markDraftEdited("auto_complete_album_max_tracks", e.target.value));
    $("cfgQuotaReserve").addEventListener("input", (e) => markDraftEdited("auto_quota_reserve", e.target.value));
    $("cfgSubsonicSf").addEventListener("change", (e) => markDraftEdited("subsonic_storefront", e.target.value));
    $("cfgChartSfsToggle").addEventListener("click", () => {
      chartPickerOpen = !chartPickerOpen;
      $("cfgChartSfsToggle").setAttribute("aria-expanded", String(chartPickerOpen));
      $("cfgChartSfs").classList.toggle("hidden", !chartPickerOpen);
    });
    $("cfgChartSfs").addEventListener("change", () => {
      const checked = Array.from($("cfgChartSfs").querySelectorAll('input[type="checkbox"]:checked'), (c) => c.value);
      markDraftEdited("subsonic_chart_storefronts", checked);
      if ($("chartSfsSummary")) $("chartSfsSummary").textContent = formatChartSfsSummary(checked);
    });
    syncFieldErrorsUi();
  }

  // ---- Tab 4: Members ----
  const MEMBER_CREATE_HINT =
    "成员密码会同时作为播放器密码，以可还原的形式保存在服务器上，请不要使用常用密码。升级前的已有成员需重置一次密码才能直接用该密码登录播放器。";
  const ADMIN_CREATE_HINT =
    "管理员账号必须允许登录网页，新建时不会把网页密码明文存库；如需连接播放器请在左下角账号弹窗单独配置。";

  function subsonicStatusTag(status) {
    if (status === "synced") return `<span class="set-tag ok">播放器：与登录密码相同</span>`;
    if (status === "dedicated") return `<span class="set-tag">播放器：独立口令</span>`;
    return `<span class="set-tag warn">播放器：未设置</span>`;
  }

  function renderShareCard() {
    const box = $("shareCredBox");
    if (!box) return;
    if (!activeShare) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    const { action, displayName, username, password, canWebLogin } = activeShare;
    const publicUrl = (state.settings.public_base_url || "").trim();
    const serverUrl = publicUrl || window.location.origin;
    const isPublic = Boolean(publicUrl);
    const plainHttpWarn = isPublic && isPlainHttpNonLanUrl(serverUrl);
    const heading = action === "reset"
      ? `密码已重置 · 发给「${displayName}」`
      : `已开通播放器账号 · 发给「${displayName}」`;
    const accessLine = canWebLogin ? "该账号可登录播放器与网页。" : "该账号仅限播放器使用，不能登录网页。";
    const addrHint = !isPublic
      ? "现在显示的是当前访问地址，对方必须能访问到这个地址；如果是局域网地址，对方在外面打不开（可在下方填写「外网访问地址」）。"
      : (plainHttpWarn
        ? "当前外网访问地址使用 HTTP 明文协议，外网访问时密码会明文传输，建议改用 HTTPS。"
        : "已使用下方设置的外网访问地址；请确认对方网络可访问此地址。");
    const copyPayload = [
      "Auretone 播放器登录信息（Arpeggi / Subsonic）",
      `服务器地址：${serverUrl}`,
      `用户名：${username}`,
      `密码：${password}`,
      canWebLogin ? "说明：该账号可同时用于播放器与网页登录" : "说明：该账号仅限播放器使用",
    ].join("\n");

    box.classList.remove("hidden");
    box.innerHTML = `
      <div class="share-card" role="region" aria-label="发给对方的播放器登录信息">
        <div class="share-card-head">
          <div class="share-card-title">
            <span>${esc(heading)}</span>
            <span class="set-tag ok">仅此一次展示</span>
          </div>
          <button class="btn btn-sm" id="closeShareCredBtn" type="button">关闭</button>
        </div>
        <dl class="info-list">
          <div class="info-row">
            <dt>服务器地址 <span class="addr-tag ${isPublic ? "ok" : ""}">${isPublic ? "外网" : "当前"}</span></dt>
            <dd id="shareServerUrl">${esc(serverUrl)}</dd>
          </div>
          <div class="info-row">
            <dt>用户名</dt>
            <dd id="shareUsername">${esc(username)}</dd>
          </div>
          <div class="info-row">
            <dt>密码</dt>
            <dd id="sharePassword" class="share-secret">${esc(password)}</dd>
          </div>
        </dl>
        <p class="field-hint">${esc(accessLine)} 密码仅来自刚才的输入，关闭或刷新页面后不会再次显示。</p>
        <p class="field-hint ${(!isPublic || plainHttpWarn) ? "addr-note warn" : ""}">${esc(addrHint)}</p>
        <div class="share-actions">
          <button class="btn btn-sm btn-primary" id="copyShareCredBtn" type="button">一键复制发给对方</button>
        </div>
      </div>
    `;
    $("copyShareCredBtn").addEventListener("click", async () => {
      if (await copyText(copyPayload)) toast("已复制登录信息，可直接粘贴发给对方", "ok");
      else toast("复制失败，请手动选中上方内容复制", "warn");
    });
    $("closeShareCredBtn").addEventListener("click", () => {
      activeShare = null;
      renderShareCard();
    });
  }

  function renderTokenRevealBox() {
    const box = $("newTokRevealBox");
    if (!box) return;
    if (!lastCreatedToken) {
      box.classList.add("hidden");
      box.innerHTML = "";
      return;
    }
    const { raw, scopeLabel } = lastCreatedToken;
    box.classList.remove("hidden");
    box.innerHTML = `
      <div class="callout info">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;flex-wrap:wrap;">
          <strong>新创建的「${esc(scopeLabel)}」令牌（只显示这一次，关闭或刷新后无法再看）：</strong>
          <button class="btn btn-sm" id="closeRawTokBtn" type="button">关闭</button>
        </div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
          <span class="code-inline" id="rawTokValue" style="word-break:break-all;padding:6px 10px;">${esc(raw)}</span>
          <button class="btn btn-sm btn-primary" id="copyRawTokBtn" type="button">复制令牌</button>
        </div>
      </div>
    `;
    $("copyRawTokBtn").addEventListener("click", async () => {
      if (await copyText(raw)) toast("已复制令牌到剪贴板", "ok");
      else toast("请手动选中上方令牌复制", "warn");
    });
    $("closeRawTokBtn").addEventListener("click", () => {
      lastCreatedToken = null;
      renderTokenRevealBox();
    });
  }

  // A request may finish after its tab was left: keep the result, but leave the page alone.
  const isTabOpen = (tab) => root.isConnected && activeTab === tab;

  async function reloadUsers() {
    const res = await apiFetch("/api/users");
    usersList = res.users || [];
    if (isTabOpen("members")) renderUserList();
  }

  async function reloadTokens() {
    const res = await apiFetch("/api/api-tokens");
    tokensList = res.tokens || [];
    if (isTabOpen("members")) renderTokenList();
  }

  function renderUserList() {
    const uBox = $("userListBox");
    if (!uBox) return;
    closeActionMenu();
    uBox.innerHTML = "";
    usersList.forEach((u) => {
      const isSelf = u.id === state.user.id;
      const isAdmin = u.role === "admin";
      const subStatus = u.subsonic_status || "unset";
      const lockedOutBoth = !isAdmin && u.is_active && !u.can_web_login && subStatus === "unset";
      const legacyUnsetHint = !isAdmin && u.is_active && u.can_web_login && subStatus === "unset";
      const permLine = isAdmin
        ? "可登录网页 · 可点播库外歌曲"
        : `${u.can_web_login ? "可登录网页" : "不能登录网页"} · ${u.can_ondemand_download ? "可点播库外歌曲" : "不能点播库外歌曲"}`;

      const row = document.createElement("div");
      row.className = "set-row set-row-stack";
      row.dataset.userId = u.id;
      row.innerHTML = `
        <div class="set-row-top">
          <div class="set-copy">
            <div class="set-title">
              <span>${esc(u.display_name)}</span>
              <span class="code-inline">@${esc(u.username)}</span>
              <span class="set-tag ${isAdmin ? "hires" : ""}">${isAdmin ? "管理员" : "成员"}</span>
              ${subsonicStatusTag(subStatus)}
              ${!u.is_active ? `<span class="set-tag danger">已停用</span>` : ""}
              ${isSelf ? `<span class="set-tag ok">当前账号</span>` : ""}
            </div>
            <span class="set-desc">${esc(permLine)}</span>
            ${legacyUnsetHint ? `<span class="user-warn-sub">还没设置播放器密码；如需直接用登录密码听歌，请在「⋯」里点「重置密码」。</span>` : ""}
          </div>
          ${!isSelf ? `
            <div class="set-ctrl">
              <button class="set-more-btn" data-user-menu type="button" aria-haspopup="menu" aria-expanded="false" aria-label="成员「${esc(u.display_name)}」更多操作">⋯</button>
            </div>
          ` : ""}
        </div>
        ${lockedOutBoth ? `<div class="user-warn" role="alert">该成员还没设置播放器密码，又不能登录网页，目前两边都登不上。请在「⋯」里点「重置密码」开通播放器账号。</div>` : ""}
        ${!isSelf ? `
          <form class="user-reset-panel${openResetUserId === u.id ? "" : " hidden"}" data-reset-form autocomplete="off">
            <div class="user-reset-row">
              <input type="password" data-reset-input minlength="6" autocomplete="new-password" placeholder="输入新密码（至少 6 位）" aria-label="为 ${esc(u.display_name)} 设置新密码" required />
              <button class="btn btn-sm" data-reset-cancel type="button">取消</button>
              <button class="btn btn-sm btn-primary" data-reset-submit type="submit">确认重置</button>
            </div>
            <p class="field-hint">${isAdmin
              ? "重置后该管理员现有网页登录状态会立即失效；不会把网页密码明文存库。"
              : "重置后新密码会同时用于播放器，并以可还原的形式保存在服务器上，请不要使用常用密码。"}</p>
            <div class="form-msg" data-reset-msg role="alert"></div>
          </form>
        ` : ""}
      `;

      const resetForm = row.querySelector("[data-reset-form]");
      const menuBtn = row.querySelector("[data-user-menu]");
      if (resetForm) {
        const resetInput = row.querySelector("[data-reset-input]");
        const resetCancel = row.querySelector("[data-reset-cancel]");
        const resetSubmit = row.querySelector("[data-reset-submit]");
        const resetMsg = row.querySelector("[data-reset-msg]");
        const closeReset = (focusBtn = false) => {
          openResetUserId = null;
          resetForm.classList.add("hidden");
          resetInput.value = "";
          resetMsg.textContent = "";
          if (focusBtn && menuBtn) menuBtn.focus();
        };
        resetCancel.addEventListener("click", () => closeReset(true));
        resetForm.addEventListener("keydown", (ev) => {
          if (ev.key === "Escape") {
            ev.preventDefault();
            closeReset(true);
          }
        });
        resetForm.addEventListener("submit", async (ev) => {
          ev.preventDefault();
          resetMsg.textContent = "";
          const newPass = resetInput.value;
          if (!newPass || newPass.length < 6) {
            resetMsg.textContent = "新密码长度至少为 6 个字符";
            resetInput.focus();
            return;
          }
          resetSubmit.disabled = true;
          try {
            const updated = (await apiFetch(`/api/users/${u.id}`, {
              method: "PATCH",
              body: { reset_password: newPass },
            })).user;
            closeReset(false);
            if (updated.role === "member") {
              activeShare = {
                action: "reset",
                displayName: updated.display_name || updated.username,
                username: updated.username,
                password: newPass,
                canWebLogin: Boolean(updated.can_web_login),
              };
              renderShareCard();
              $("shareCredBox")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
              toast(`已重置「${updated.display_name}」的密码，新密码可直接用于播放器`, "ok");
            } else {
              toast(`已重置管理员「${updated.display_name}」的密码`, "ok");
            }
            await reloadUsers();
          } catch (err) {
            resetMsg.textContent = err.message;
            resetInput.focus();
          } finally {
            resetSubmit.disabled = false;
          }
        });
      }

      if (menuBtn) {
        menuBtn.addEventListener("click", () => {
          const items = [];
          if (!isAdmin) {
            items.push({
              type: "checkbox",
              label: "允许登录网页",
              actionId: "web_login",
              checked: Boolean(u.can_web_login),
              onSelect: () => withToast(async () => {
                const allowed = !u.can_web_login;
                const updated = (await apiFetch(`/api/users/${u.id}`, { method: "PATCH", body: { can_web_login: allowed } })).user;
                if (activeShare && activeShare.username === updated.username) {
                  activeShare.canWebLogin = Boolean(updated.can_web_login);
                  renderShareCard();
                }
                toast(
                  allowed
                    ? `已允许「${u.display_name}」登录网页`
                    : `已禁止「${u.display_name}」登录网页，现有网页登录已失效`,
                  "ok",
                );
                await reloadUsers();
              }),
            });
            items.push({
              type: "checkbox",
              label: "允许点播库外歌曲",
              actionId: "ondemand",
              checked: Boolean(u.can_ondemand_download),
              onSelect: () => withToast(async () => {
                const allowed = !u.can_ondemand_download;
                await apiFetch(`/api/users/${u.id}`, { method: "PATCH", body: { can_ondemand_download: allowed } });
                toast(`已${allowed ? "允许" : "禁止"}「${u.display_name}」点播库外歌曲`, "ok");
                await reloadUsers();
              }),
            });
            items.push({ type: "divider" });
          }
          items.push({
            label: "重置密码",
            actionId: "reset",
            onSelect: () => {
              openResetUserId = u.id;
              renderUserList();
              const form = document.querySelector(`[data-user-id="${CSS.escape(u.id)}"] [data-reset-input]`);
              if (form) form.focus();
            },
          });
          items.push({
            label: u.is_active ? "停用" : "启用",
            actionId: "toggle",
            onSelect: () => withToast(async () => {
              await apiFetch(`/api/users/${u.id}`, { method: "PATCH", body: { is_active: !u.is_active } });
              toast(u.is_active ? `已停用「${u.display_name}」` : `已启用「${u.display_name}」`, "ok");
              await reloadUsers();
            }),
          });
          items.push({
            label: "删除",
            actionId: "delete",
            danger: true,
            onSelect: () => withToast(async () => {
              if (!window.confirm(`确认删除成员「${u.display_name}」（@${u.username}）？删除后无法恢复。`)) return;
              await apiFetch(`/api/users/${u.id}`, { method: "DELETE" });
              if (activeShare && activeShare.username === u.username) {
                activeShare = null;
                renderShareCard();
              }
              if (openResetUserId === u.id) openResetUserId = null;
              toast(`已删除成员「${u.display_name}」`, "ok");
              await reloadUsers();
            }),
          });
          openActionMenu(menuBtn, items, { align: "right", ariaLabel: `成员「${u.display_name}」操作` });
        });
      }
      uBox.appendChild(row);
    });
  }

  function renderTokenList() {
    const tBox = $("tokListBox");
    if (!tBox) return;
    closeActionMenu();
    tBox.innerHTML = "";
    const activeTokens = tokensList.filter((t) => !t.is_revoked);
    const revokedTokens = tokensList.filter((t) => t.is_revoked);

    if (!activeTokens.length && !revokedTokens.length) {
      tBox.innerHTML = `<div class="set-row"><div class="set-copy"><span class="set-desc">还没有外部程序令牌。</span></div></div>`;
      return;
    }

    if (!activeTokens.length) {
      const empty = document.createElement("div");
      empty.className = "set-row";
      empty.innerHTML = `<div class="set-copy"><span class="set-desc">当前没有有效令牌。</span></div>`;
      tBox.appendChild(empty);
    }

    activeTokens.forEach((t) => {
      const isRw = t.scope === "library_write";
      const row = document.createElement("div");
      row.className = "set-row";
      row.dataset.tokenId = t.id;
      row.innerHTML = `
        <div class="set-copy">
          <div class="set-title">
            <span>${esc(t.label)}</span>
            <span class="set-tag ${isRw ? "hires" : "ok"}">${isRw ? "可下载" : "只读查看"}</span>
            <span class="code-inline">${esc(t.token_prefix)}</span>
          </div>
          <span class="set-desc">${isRw ? "不能改账号、成员和设置" : "只能查看，不能改动"} · ${t.last_used_at ? `最近使用：${new Date(t.last_used_at * 1000).toLocaleString()}` : "还没用过"}</span>
        </div>
        <div class="set-ctrl">
          <button class="set-more-btn" data-tok-menu type="button" aria-haspopup="menu" aria-expanded="false" aria-label="令牌「${esc(t.label)}」更多操作">⋯</button>
        </div>
      `;
      const menuBtn = row.querySelector("[data-tok-menu]");
      menuBtn.addEventListener("click", () => {
        openActionMenu(
          menuBtn,
          [
            {
              label: "吊销",
              actionId: "revoke",
              danger: true,
              onSelect: () => withToast(async () => {
                if (!window.confirm(`确认吊销令牌「${t.label}」？吊销后外部程序将立即无法使用。`)) return;
                await apiFetch(`/api/api-tokens/${t.id}`, { method: "DELETE" });
                toast(`已吊销令牌「${t.label}」`, "ok");
                await reloadTokens();
              }),
            },
          ],
          { align: "right", ariaLabel: `令牌「${t.label}」操作` },
        );
      });
      tBox.appendChild(row);
    });

    if (revokedTokens.length) {
      const toggleBtn = document.createElement("button");
      toggleBtn.type = "button";
      toggleBtn.id = "revokedTokToggle";
      toggleBtn.className = "set-row set-row-btn";
      toggleBtn.setAttribute("aria-expanded", revokedExpanded ? "true" : "false");
      toggleBtn.setAttribute("aria-controls", "revokedTokList");
      toggleBtn.innerHTML = `
        <span class="set-copy"><span class="set-desc">已吊销 ${revokedTokens.length} 个</span></span>
        <span class="set-ctrl"><span class="set-val"><i class="set-chev" aria-hidden="true">›</i></span></span>
      `;
      const revList = document.createElement("div");
      revList.id = "revokedTokList";
      revList.className = `set-revoked-list${revokedExpanded ? "" : " hidden"}`;
      revokedTokens.forEach((t) => {
        const isRw = t.scope === "library_write";
        const rRow = document.createElement("div");
        rRow.className = "set-row";
        rRow.dataset.tokenId = t.id;
        rRow.innerHTML = `
          <div class="set-copy">
            <div class="set-title">
              <span>${esc(t.label)}</span>
              <span class="set-tag">${isRw ? "可下载" : "只读查看"}</span>
              <span class="code-inline">${esc(t.token_prefix)}</span>
              <span class="set-tag danger">已吊销</span>
            </div>
            <span class="set-desc">${t.last_used_at ? `最近使用：${new Date(t.last_used_at * 1000).toLocaleString()}` : "从未使用"}</span>
          </div>
        `;
        revList.appendChild(rRow);
      });
      toggleBtn.addEventListener("click", () => {
        revokedExpanded = !revokedExpanded;
        toggleBtn.setAttribute("aria-expanded", String(revokedExpanded));
        revList.classList.toggle("hidden", !revokedExpanded);
      });
      tBox.appendChild(toggleBtn);
      tBox.appendChild(revList);
    }
  }

  function renderMembersTab() {
    const pubUrl = (state.settings.public_base_url || "").trim();
    const showClosedHttpWarn = !publicUrlOpen && isPlainHttpNonLanUrl(pubUrl);

    panelEl.innerHTML = `
      <section class="set-group" id="usersManageCard">
        <div class="set-group-head">
          <h2 class="set-group-title">家庭成员</h2>
          <button class="set-group-action" id="toggleCreateUserBtn" type="button" aria-expanded="${createUserOpen ? "true" : "false"}" aria-controls="createUserForm">+ 新增成员</button>
        </div>
        <div class="set-list${createUserOpen ? "" : " hidden"}" id="createUserWrap">
          <form id="createUserForm" class="set-subpanel user-create-form" autocomplete="off">
            <div class="user-create-grid">
              <label class="field">
                <span>用户名</span>
                <input type="text" id="newUsrName" placeholder="例如 alice" required />
              </label>
              <label class="field">
                <span>显示名（可选）</span>
                <input type="text" id="newUsrDisp" placeholder="例如 朋友小王" />
              </label>
              <label class="field">
                <span>初始密码（≥6位）</span>
                <input type="password" id="newUsrPass" autocomplete="new-password" minlength="6" placeholder="至少 6 位" required />
              </label>
              <label class="field">
                <span>角色</span>
                <select id="newUsrRole">
                  <option value="member">普通成员</option>
                  <option value="admin">管理员</option>
                </select>
              </label>
              <label class="field" id="newUsrAccessWrap">
                <span>访问范围</span>
                <select id="newUsrAccess">
                  <option value="player_only" selected>仅播放器（默认）</option>
                  <option value="web_and_player">播放器和网页</option>
                </select>
              </label>
            </div>
            <p class="field-hint" id="newUsrHint"></p>
            <div class="form-msg" id="createUserMsg" role="alert"></div>
            <div class="set-inline-actions">
              <button class="btn btn-sm" id="cancelCreateUserBtn" type="button">取消</button>
              <button class="btn btn-sm btn-primary" id="createUserBtn" type="submit">创建成员</button>
            </div>
          </form>
        </div>
        <div id="shareCredBox" class="hidden" aria-live="polite"></div>
        <div id="userListBox" class="set-list"></div>
      </section>

      <section class="set-group" id="publicUrlCard">
        <div class="set-group-head"><h2 class="set-group-title">外网访问地址</h2></div>
        <div class="set-list">
          <button class="set-row set-row-btn" id="publicUrlToggle" type="button" aria-expanded="${publicUrlOpen ? "true" : "false"}" aria-controls="publicUrlForm">
            <span class="set-copy">
              <span class="set-title">发给家人的服务器地址</span>
              <span class="set-desc">不填就用当前打开的地址，局域网地址在外面打不开</span>
            </span>
            <span class="set-ctrl">
              <span class="set-val"><span id="publicUrlVal">${esc(pubUrl || "未填写")}</span><i class="set-chev" aria-hidden="true">›</i></span>
            </span>
          </button>
          <div class="callout warn${showClosedHttpWarn ? "" : " hidden"}" id="publicUrlClosedWarn" style="margin:0 14px 12px;" role="status">当前使用 HTTP 明文协议，外网访问时密码会明文传输，建议改用 HTTPS。</div>
          <form id="publicUrlForm" class="set-subpanel${publicUrlOpen ? "" : " hidden"}" autocomplete="off">
            <label class="field">
              <span>外网访问地址（可留空，如反向代理域名）</span>
              <input type="text" id="cfgPublicBaseUrl" inputmode="url" value="${esc(pubUrl)}" placeholder="例如 https://music.example.com" />
              <span class="field-hint">填写后，「发给对方」和账号弹窗里的服务器地址都会优先用这个地址。仅支持 http:// 或 https://，会自动去掉末尾斜杠。</span>
            </label>
            <div class="callout warn hidden" id="publicUrlWarn" role="status"></div>
            <div class="form-msg" id="publicUrlMsg" role="alert"></div>
            <div class="set-inline-actions">
              <button class="btn btn-sm" id="cancelPublicUrlBtn" type="button">取消</button>
              <button class="btn btn-sm btn-primary" id="savePublicUrlBtn" type="submit">保存地址</button>
            </div>
          </form>
        </div>
      </section>

      <section class="set-group">
        <div class="set-group-head">
          <h2 class="set-group-title">外部程序令牌</h2>
          <button class="set-group-action" id="toggleCreateTokBtn" type="button" aria-expanded="${createTokOpen ? "true" : "false"}" aria-controls="createTokForm">+ 新建令牌</button>
        </div>
        <div class="set-list${createTokOpen ? "" : " hidden"}" id="createTokWrap">
          <form id="createTokForm" class="set-subpanel" autocomplete="off">
            <p class="field-hint">分为「只读查看」（只能看状态，不能改动）和「可下载」（能搜歌、订阅、下载和扫盘，但不能改账号、成员和设置）。令牌内容只显示这一次。</p>
            <div class="toolbar">
              <input type="text" id="newTokLabel" placeholder="令牌用途，例如 音乐管家" style="flex:1;min-width:180px;" />
              <select id="newTokScope" style="width:170px;" aria-label="令牌权限">
                <option value="read_only">只读查看</option>
                <option value="library_write">可下载</option>
              </select>
            </div>
            <div class="set-inline-actions">
              <button class="btn btn-sm" id="cancelCreateTokBtn" type="button">取消</button>
              <button class="btn btn-sm btn-primary" id="createTokBtn" type="submit">新建令牌</button>
            </div>
          </form>
        </div>
        <div id="newTokRevealBox" class="hidden"></div>
        <div id="tokListBox" class="set-list"></div>
      </section>
    `;

    // Bind create user toggle & form
    const syncNewUserRoleUi = () => {
      const isAdmin = $("newUsrRole").value === "admin";
      $("newUsrAccess").disabled = isAdmin;
      $("newUsrAccessWrap").classList.toggle("hidden", isAdmin);
      $("newUsrHint").textContent = isAdmin ? ADMIN_CREATE_HINT : MEMBER_CREATE_HINT;
    };
    syncNewUserRoleUi();
    $("newUsrRole").addEventListener("change", syncNewUserRoleUi);

    $("toggleCreateUserBtn").addEventListener("click", () => {
      createUserOpen = !createUserOpen;
      $("toggleCreateUserBtn").setAttribute("aria-expanded", String(createUserOpen));
      $("createUserWrap").classList.toggle("hidden", !createUserOpen);
      if (createUserOpen) $("newUsrName").focus();
    });
    $("cancelCreateUserBtn").addEventListener("click", () => {
      createUserOpen = false;
      $("toggleCreateUserBtn").setAttribute("aria-expanded", "false");
      $("createUserWrap").classList.add("hidden");
      $("createUserMsg").textContent = "";
    });

    $("createUserForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const msg = $("createUserMsg");
      msg.textContent = "";
      const username = $("newUsrName").value.trim();
      const displayName = $("newUsrDisp").value.trim();
      const password = $("newUsrPass").value;
      const role = $("newUsrRole").value;
      const canWebLogin = role === "admin" ? true : $("newUsrAccess").value === "web_and_player";
      const btn = $("createUserBtn");
      btn.disabled = true;
      try {
        const res = await apiFetch("/api/users", {
          method: "POST",
          body: { username, display_name: displayName, password, role, can_web_login: canWebLogin },
        });
        const created = res.user;
        createUserOpen = false;
        if (isTabOpen("members")) {
          $("newUsrName").value = "";
          $("newUsrDisp").value = "";
          $("newUsrPass").value = "";
          $("toggleCreateUserBtn").setAttribute("aria-expanded", "false");
          $("createUserWrap").classList.add("hidden");
        }
        if (created.role === "member") {
          activeShare = {
            action: "create",
            displayName: created.display_name || created.username,
            username: created.username,
            password,
            canWebLogin: Boolean(created.can_web_login),
          };
          renderShareCard();
          toast(`成员「${created.display_name}」已开通播放器账号`, "ok");
        } else {
          activeShare = null;
          renderShareCard();
          toast(`管理员「${created.display_name}」创建成功`, "ok");
        }
        await reloadUsers();
      } catch (err) {
        msg.textContent = err.message;
        if (!msg.isConnected) toast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    // Bind public URL toggle & form
    const syncPublicUrlWarn = (raw, serverWarnings = null) => {
      const warnEl = $("publicUrlWarn");
      if (!warnEl) return;
      if (serverWarnings && serverWarnings.length) {
        warnEl.textContent = serverWarnings.join(" ");
        warnEl.classList.remove("hidden");
        return;
      }
      if (isPlainHttpNonLanUrl(raw)) {
        warnEl.textContent = "当前使用 HTTP 明文协议，外网访问时密码会明文传输，建议改用 HTTPS（不影响保存）。";
        warnEl.classList.remove("hidden");
      } else {
        warnEl.textContent = "";
        warnEl.classList.add("hidden");
      }
    };
    syncPublicUrlWarn(pubUrl);
    $("publicUrlToggle").addEventListener("click", () => {
      publicUrlOpen = !publicUrlOpen;
      $("publicUrlToggle").setAttribute("aria-expanded", String(publicUrlOpen));
      $("publicUrlForm").classList.toggle("hidden", !publicUrlOpen);
      const savedNow = (state.settings.public_base_url || "").trim();
      $("publicUrlClosedWarn").classList.toggle("hidden", publicUrlOpen || !isPlainHttpNonLanUrl(savedNow));
      if (publicUrlOpen) {
        $("cfgPublicBaseUrl").value = savedNow;
        syncPublicUrlWarn(savedNow);
        $("publicUrlMsg").textContent = "";
        $("cfgPublicBaseUrl").focus();
      }
    });
    $("cancelPublicUrlBtn").addEventListener("click", () => {
      publicUrlOpen = false;
      $("publicUrlToggle").setAttribute("aria-expanded", "false");
      $("publicUrlForm").classList.add("hidden");
      const savedNow = (state.settings.public_base_url || "").trim();
      $("cfgPublicBaseUrl").value = savedNow;
      $("publicUrlMsg").textContent = "";
      $("publicUrlClosedWarn").classList.toggle("hidden", !isPlainHttpNonLanUrl(savedNow));
    });
    $("cfgPublicBaseUrl").addEventListener("input", () => {
      $("publicUrlMsg").textContent = "";
      syncPublicUrlWarn($("cfgPublicBaseUrl").value);
    });
    $("publicUrlForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const msg = $("publicUrlMsg");
      msg.textContent = "";
      const btn = $("savePublicUrlBtn");
      btn.disabled = true;
      try {
        const res = await apiFetch("/api/settings", {
          method: "PATCH",
          body: { public_base_url: $("cfgPublicBaseUrl").value.trim() },
        });
        state.settings = res.settings;
        const nextUrl = (res.settings.public_base_url || "").trim();
        publicUrlOpen = false;
        if (isTabOpen("members")) {
          $("cfgPublicBaseUrl").value = nextUrl;
          $("publicUrlVal").textContent = nextUrl || "未填写";
          syncPublicUrlWarn(nextUrl, res.warnings || []);
          $("publicUrlToggle").setAttribute("aria-expanded", "false");
          $("publicUrlForm").classList.add("hidden");
          $("publicUrlClosedWarn").classList.toggle("hidden", !isPlainHttpNonLanUrl(nextUrl));
          if (activeShare) renderShareCard();
        }
        if (res.warnings && res.warnings.length) {
          toast("外网访问地址已保存（提示：外网 HTTP 会明文传输密码，建议改用 HTTPS）", "warn");
        } else {
          toast(nextUrl ? "外网访问地址已保存" : "已清空外网访问地址，将使用当前访问地址", "ok");
        }
      } catch (err) {
        msg.textContent = err.message;
        if (!msg.isConnected) toast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    // Bind create token toggle & form
    $("toggleCreateTokBtn").addEventListener("click", () => {
      createTokOpen = !createTokOpen;
      $("toggleCreateTokBtn").setAttribute("aria-expanded", String(createTokOpen));
      $("createTokWrap").classList.toggle("hidden", !createTokOpen);
      if (createTokOpen) $("newTokLabel").focus();
    });
    $("cancelCreateTokBtn").addEventListener("click", () => {
      createTokOpen = false;
      $("toggleCreateTokBtn").setAttribute("aria-expanded", "false");
      $("createTokWrap").classList.add("hidden");
    });
    $("createTokForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const scope = $("newTokScope").value || "read_only";
      const label = $("newTokLabel").value.trim() || (scope === "library_write" ? "可下载令牌" : "只读查看令牌");
      const btn = $("createTokBtn");
      btn.disabled = true;
      try {
        const res = await apiFetch("/api/api-tokens", { method: "POST", body: { label, scope } });
        lastCreatedToken = {
          raw: res.raw_token || "",
          scopeLabel: scope === "library_write" ? "可下载" : "只读查看",
        };
        createTokOpen = false;
        if (isTabOpen("members")) {
          $("newTokLabel").value = "";
          $("toggleCreateTokBtn").setAttribute("aria-expanded", "false");
          $("createTokWrap").classList.add("hidden");
          renderTokenRevealBox();
        }
        if (root.isConnected) toast(activeTab === "members" ? "令牌已创建" : "令牌已创建，回到「成员」页可以看到", "ok");
        else toast("令牌已创建，但离开设置页后不再显示；要用请吊销后重新建一个", "warn");
        await reloadTokens();
      } catch (err) {
        toast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    renderShareCard();
    renderUserList();
    renderTokenRevealBox();
    renderTokenList();
  }

  // ---- Tab 5: System ----
  function renderSystemTab() {
    panelEl.innerHTML = `
      <section class="set-group">
        <div class="set-group-head"><h2 class="set-group-title">曲库维护</h2></div>
        <div class="set-list">
          <div class="set-row">
            <div class="set-copy">
              <span class="set-title">扫描音乐目录</span>
              <span class="set-desc">自己拷进来的歌，扫描后才会出现</span>
            </div>
            <div class="set-ctrl">
              <button class="btn btn-sm" id="setScanBtn" type="button">扫描</button>
            </div>
          </div>
          <div class="set-row">
            <div class="set-copy">
              <span class="set-title">把已有歌词转成简体</span>
              <span class="set-desc">直接改写歌曲和 .lrc 文件里的繁体中文歌词，日语原词保持不变</span>
              <span class="set-desc hidden" id="setSimplifyLyricsNote"></span>
            </div>
            <div class="set-ctrl">
              <button class="btn btn-sm" id="setSimplifyLyricsBtn" type="button">转换</button>
            </div>
          </div>
          <div class="set-row">
            <div class="set-copy">
              <span class="set-title">回收站</span>
              <span class="set-desc">占用 <span id="sysTrashUsage">获取中…</span> · 目录 <span id="sysTrashPath">获取中…</span></span>
            </div>
            <div class="set-ctrl">
              <button class="btn btn-sm btn-danger-ghost" id="emptyTrashBtn" type="button" disabled>清空</button>
            </div>
          </div>
        </div>
      </section>

      <section class="set-group">
        <div class="set-group-head"><h2 class="set-group-title">版本</h2></div>
        <div class="set-list">
          <div class="set-row">
            <div class="set-copy"><span class="set-title">Auretone</span></div>
            <div class="set-ctrl"><span class="set-val" id="sysAuretoneVersion"></span></div>
          </div>
          <div class="set-row">
            <div class="set-copy"><span class="set-title">下载引擎 Hiro</span></div>
            <div class="set-ctrl"><span class="set-val" id="sysHiroVersion"></span></div>
          </div>
        </div>
      </section>
    `;

    bindLibraryScanButton($("setScanBtn"), { idleLabel: "扫描" });
    bindSimplifyLyricsButton($("setSimplifyLyricsBtn"), { idleLabel: "转换", noteEl: $("setSimplifyLyricsNote") });

    $("emptyTrashBtn").addEventListener("click", () => {
      const info = state.trashInfo;
      if (!info || Number(info.clearable_count || 0) <= 0) return;
      const countLabel = info.truncated ? `至少 ${Number(info.clearable_count)}` : String(Number(info.clearable_count));
      const sizeLabel = info.truncated ? `≥ ${fmtBytes(info.clearable_bytes || 0)}` : fmtBytes(info.clearable_bytes || 0);
      $("emptyTrashSummary").textContent = `确认永久删除回收站中的 ${countLabel} 个文件（共 ${sizeLabel}）？`;
      $("emptyTrashMsg").textContent = "";
      $("emptyTrashConfirm").disabled = false;
      $("emptyTrashConfirm").textContent = "确认清空";
      $("emptyTrashModal").classList.remove("hidden");
    });

    loadVersionInfo();
    loadTrashInfo();
  }

  function renderActivePanel() {
    closeActionMenu();
    if (activeTab === "accounts") renderAccountsTab();
    else if (activeTab === "download") renderDownloadTab();
    else if (activeTab === "playback") renderPlaybackTab();
    else if (activeTab === "members") renderMembersTab();
    else if (activeTab === "system") renderSystemTab();
    updateSaveBar();
  }

  function switchTab(nextTab) {
    const normalized = normalizeSettingsSection(nextTab);
    activeTab = normalized;
    tabsEl.querySelectorAll("[data-settings-tab]").forEach((btn) => {
      const on = btn.dataset.settingsTab === activeTab;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", String(on));
    });
    renderActivePanel();
  }

  bindTablistArrows(tabsEl);
  tabsEl.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-settings-tab]");
    if (!btn) return;
    switchTab(btn.dataset.settingsTab);
  });

  renderActivePanel();
}

// ---------------------------------------------------------------------------
// Views: Mobile "More / My" Hub (PodSuite-dev Grouped Entry Style)
// ---------------------------------------------------------------------------

async function renderMore(root) {
  const isAdmin = isAdminUser();
  const darkNow = isEffectiveDarkTheme();
  const ver = state.health && state.health.version ? `v${state.health.version}` : "";
  const disp = state.user ? (state.user.display_name || state.user.username) : "用户";
  const uname = state.user ? state.user.username : "";

  root.innerHTML = `
    <div class="page-head">
      <div>
        <h1 class="page-title">${isAdmin ? "更多" : "我的"}</h1>
        <p class="page-sub">${isAdmin ? "曲库体检、后台任务、设置与个人安全" : "个人账号安全与 OpenSubsonic 播放器接入"}</p>
      </div>
    </div>

    <div class="more-page">
      <div class="more-group-card">
        <button class="more-item" id="moreAccountBtn" type="button">
          <span class="more-ico" aria-hidden="true">${MOBILE_ICONS.user}</span>
          <span class="more-copy">
            <span class="more-title">
              <span>${esc(disp)}</span>
              <span class="code-inline">@${esc(uname)}</span>
              <span class="pill ${isAdmin ? "hires" : "neutral"}">${isAdmin ? "管理员" : "成员"}</span>
            </span>
            <span class="more-desc">修改密码 · 查看 OpenSubsonic / Arpeggi 专用口令</span>
          </span>
          <span class="more-chev" aria-hidden="true">${MOBILE_ICONS.chevronRight}</span>
        </button>

        <button class="more-item" id="moreThemeBtn" type="button">
          <span class="more-ico" aria-hidden="true">${MOBILE_ICONS.theme}</span>
          <span class="more-copy">
            <span class="more-title">外观主题</span>
            <span class="more-desc">当前：${darkNow ? "深色模式（OLED 暗黑毛玻璃）" : "浅色模式（Apple Music 雾白）"}</span>
          </span>
          <span class="more-chev" aria-hidden="true">${MOBILE_ICONS.chevronRight}</span>
        </button>
      </div>

      ${isAdmin ? `
        <div class="more-group-card">
          <button class="more-item" data-more-nav="audit" type="button">
            <span class="more-ico" aria-hidden="true">${MOBILE_ICONS.audit}</span>
            <span class="more-copy">
              <span class="more-title">
                <span>曲库体检中心</span>
                <span id="moreAuditBadge" class="pill warn hidden"></span>
              </span>
              <span class="more-desc">Apple 原版洗版 · 同曲去重 · 路径归正 · 缺失封面歌词回填</span>
            </span>
            <span class="more-chev" aria-hidden="true">${MOBILE_ICONS.chevronRight}</span>
          </button>

          <button class="more-item" data-more-nav="jobs" type="button">
            <span class="more-ico" aria-hidden="true">${MOBILE_ICONS.jobs}</span>
            <span class="more-copy">
              <span class="more-title">
                <span>后台下载任务</span>
                ${state.activeJobsCount > 0 ? `<span class="pill ok">${state.activeJobsCount} 活跃</span>` : `<span class="pill neutral">空闲</span>`}
              </span>
              <span class="more-desc">查看实时下载封装进度、失败重试与已完成队列</span>
            </span>
            <span class="more-chev" aria-hidden="true">${MOBILE_ICONS.chevronRight}</span>
          </button>

          <button class="more-item" id="moreQuickScanBtn" type="button">
            <span class="more-ico" aria-hidden="true">${MOBILE_ICONS.scan}</span>
            <span class="more-copy">
              <span class="more-title">增量扫描 /music 曲库</span>
              <span class="more-desc">立即扫描新拷入的无损音频并刷新拼音检索索引</span>
            </span>
            <span class="more-chev" aria-hidden="true">${MOBILE_ICONS.chevronRight}</span>
          </button>
        </div>

        <div class="more-group-card">
          <button class="more-item" id="moreSettingsBtn" type="button">
            <span class="more-ico" aria-hidden="true">${MOBILE_ICONS.sliders}</span>
            <span class="more-copy">
              <span class="more-title">设置</span>
              <span class="more-desc">账号、下载、播放、成员、系统</span>
            </span>
            <span class="more-chev" aria-hidden="true">${MOBILE_ICONS.chevronRight}</span>
          </button>
        </div>
      ` : ""}

      <div class="more-footer">Auretone ${esc(ver)} · Multi-Region Lossless Music</div>
    </div>
  `;

  $("moreAccountBtn").addEventListener("click", openAccountModal);
  $("moreThemeBtn").addEventListener("click", toggleQuickTheme);

  if (isAdmin) {
    root.querySelectorAll("[data-more-nav]").forEach((btn) => {
      btn.addEventListener("click", () => navigate(btn.dataset.moreNav));
    });
    $("moreSettingsBtn").addEventListener("click", () => navigate("settings"));
    const quickScanBtn = $("moreQuickScanBtn");
    bindLibraryScanButton(quickScanBtn, {
      idleLabel: "增量扫描 /music 曲库",
      labelEl: quickScanBtn.querySelector(".more-title"),
    });
    showAuditBadge();
  }
}

const AUDIT_COUNT_TTL_MS = 10 * 60 * 1000;
let auditCount = null; // { total, at }: counting goes through the whole library, so not on every visit

function rememberAuditCount(summary) {
  const total = ["upgrade_candidates_count", "duplicate_groups_count", "path_mismatch_count", "missing_metadata_count"]
    .reduce((sum, key) => sum + Number(summary[key] || 0), 0);
  auditCount = { total, at: Date.now() };
}

async function showAuditBadge() {
  if (!auditCount || Date.now() - auditCount.at > AUDIT_COUNT_TTL_MS) {
    try {
      rememberAuditCount((await apiFetch("/api/audit/report?limit=1&meta_limit=1")).summary);
    } catch (_) {
      return;
    }
  }
  const badge = $("moreAuditBadge");
  if (!badge || !auditCount) return;
  badge.textContent = `${auditCount.total} 项可优化`;
  badge.classList.toggle("hidden", auditCount.total === 0);
}

// ---------------------------------------------------------------------------
// OpenSubsonic Client Access (account modal)
// ---------------------------------------------------------------------------

let subsonicPassword = "";
let subsonicSynced = false;
let subsonicResetTimer = null;
let subsonicDisableTimer = null;

const SUBSONIC_HINT_DEDICATED =
  "在 Arpeggi 等 Subsonic / OpenSubsonic 客户端中依次填入以上三项即可接入。默认使用独立专用口令，与网页登录密码互不相通。";
const SUBSONIC_HINT_SYNCED =
  "在 Arpeggi 等 Subsonic / OpenSubsonic 客户端中填入服务器地址、用户名与网页登录密码即可接入。修改网页密码时，客户端口令会自动同步更新。";

function renderSubsonicPassword(visible) {
  $("subPass").textContent = visible ? subsonicPassword : "•".repeat(subsonicPassword.length);
  $("subPassToggle").textContent = visible ? "隐藏" : "显示";
  $("subPassToggle").setAttribute("aria-pressed", String(visible));
}

function disarmSubsonicReset() {
  clearTimeout(subsonicResetTimer);
  subsonicResetTimer = null;
  $("subReset").textContent = "重新生成口令";
}

function disarmSubsonicDisable() {
  clearTimeout(subsonicDisableTimer);
  subsonicDisableTimer = null;
  $("subDisableConfirm").classList.add("hidden");
}

function hideSubsonicSyncForm() {
  $("subSyncForm").classList.add("hidden");
  $("subSyncPass").value = "";
  $("subSyncMsg").textContent = "";
  $("subSyncConfirm").disabled = false;
}

function renderSubsonicState({ revealPassword = false } = {}) {
  $("subSyncToggle").checked = subsonicSynced;
  if (subsonicSynced) {
    $("subPass").textContent = "与网页登录密码相同";
    $("subPass").classList.remove("secret");
    $("subPass").classList.add("sync-badge");
    $("subPassToggle").classList.add("hidden");
    $("subPassCopy").classList.add("hidden");
    $("subReset").classList.add("hidden");
    $("subHint").textContent = SUBSONIC_HINT_SYNCED;
    disarmSubsonicReset();
    hideSubsonicSyncForm();
  } else {
    $("subPass").classList.add("secret");
    $("subPass").classList.remove("sync-badge");
    $("subPassToggle").classList.remove("hidden");
    $("subPassCopy").classList.remove("hidden");
    $("subReset").classList.remove("hidden");
    $("subHint").textContent = SUBSONIC_HINT_DEDICATED;
    disarmSubsonicDisable();
    renderSubsonicPassword(revealPassword);
  }
}

function applySubsonicCredential(credential, { revealPassword = false } = {}) {
  $("subUser").textContent = credential.username;
  subsonicSynced = Boolean(credential.sync_web_password);
  subsonicPassword = subsonicSynced ? "" : (credential.password || "");
  renderSubsonicState({ revealPassword });
}

function renderSubsonicServerAddresses() {
  const publicUrl = String((state.settings && state.settings.public_base_url) || "").trim();
  const currentUrl = window.location.origin;
  const noteEl = $("subServerNote");
  if (publicUrl) {
    $("subServerDt").innerHTML = '服务器地址 <span class="addr-tag ok">外网</span>';
    $("subServer").textContent = publicUrl;
    $("subServerLocal").textContent = currentUrl;
    $("subServerLocalRow").classList.remove("hidden");
    if (isPlainHttpNonLanUrl(publicUrl)) {
      noteEl.textContent = "外网地址当前使用 HTTP 明文协议，密码会明文传输，建议改用 HTTPS。";
      noteEl.className = "field-hint addr-note warn";
    } else {
      noteEl.textContent = "";
      noteEl.className = "field-hint addr-note hidden";
    }
  } else {
    $("subServerDt").textContent = "服务器地址";
    $("subServer").textContent = currentUrl;
    $("subServerLocal").textContent = "";
    $("subServerLocalRow").classList.add("hidden");
    noteEl.textContent = "现在显示的是当前访问地址，如果是局域网地址，对方在外面打不开。";
    noteEl.className = "field-hint addr-note";
  }
}

async function loadSubsonicCredential({ reset = false } = {}) {
  renderSubsonicServerAddresses();
  $("subMsg").textContent = "";
  try {
    const [credRes, setRes] = await Promise.all([
      apiFetch(`/api/me/subsonic${reset ? "/reset" : ""}`, { method: reset ? "POST" : "GET" }),
      reset ? Promise.resolve(null) : apiFetch("/api/settings").catch(() => null),
    ]);
    if (setRes && setRes.settings) {
      state.settings = setRes.settings;
      renderSubsonicServerAddresses();
    }
    applySubsonicCredential(credRes.credential, { revealPassword: reset });
    if (reset) toast("已生成新口令，请在客户端里更新", "ok");
  } catch (err) {
    $("subMsg").textContent = err.message;
  }
}

async function disableSubsonicSync() {
  $("subMsg").textContent = "";
  $("subSyncToggle").disabled = true;
  try {
    const { credential } = await apiFetch("/api/me/subsonic", {
      method: "PATCH",
      body: { sync_web_password: false },
    });
    applySubsonicCredential(credential, { revealPassword: true });
    toast("已关闭同步并生成新的独立口令，请在客户端里更新", "ok");
  } catch (err) {
    $("subMsg").textContent = err.message;
    renderSubsonicState();
  } finally {
    $("subSyncToggle").disabled = false;
  }
}

function closeAccountModal() {
  $("accountModal").classList.add("hidden");
  subsonicPassword = "";
  subsonicSynced = false;
  hideSubsonicSyncForm();
  disarmSubsonicReset();
  disarmSubsonicDisable();
  renderSubsonicPassword(false);
  $("subMsg").textContent = "";
}

function bindSubsonicPanel() {
  $("subPassToggle").addEventListener("click", () => renderSubsonicPassword($("subPassToggle").getAttribute("aria-pressed") !== "true"));
  [["subServerCopy", "服务器地址", () => $("subServer").textContent],
    ["subServerLocalCopy", "当前访问地址", () => $("subServerLocal").textContent],
    ["subUserCopy", "用户名", () => $("subUser").textContent],
    ["subPassCopy", "专用口令", () => subsonicPassword]].forEach(([id, label, value]) => {
    $(id).addEventListener("click", async () => {
      if (await copyText(value())) toast(`已复制${label}`, "ok");
      else toast("复制失败，请手动选中复制", "warn");
    });
  });
  $("subReset").addEventListener("click", () => { // a second click confirms: connected clients stop working
    if (subsonicResetTimer) {
      disarmSubsonicReset();
      loadSubsonicCredential({ reset: true });
      return;
    }
    $("subReset").textContent = "确认重新生成？旧口令将立即失效";
    subsonicResetTimer = setTimeout(disarmSubsonicReset, 5000);
  });
  $("subSyncToggle").addEventListener("change", () => {
    $("subMsg").textContent = "";
    $("subSyncMsg").textContent = "";
    if (!subsonicSynced) {
      if ($("subSyncToggle").checked) {
        $("subSyncForm").classList.remove("hidden");
        $("subSyncPass").value = "";
        $("subSyncPass").focus();
      } else {
        hideSubsonicSyncForm();
      }
      return;
    }
    // Turning off sync requires a second click (either on the confirm button or the switch again).
    if (subsonicDisableTimer) {
      disarmSubsonicDisable();
      disableSubsonicSync();
      return;
    }
    $("subSyncToggle").checked = true;
    $("subDisableConfirm").classList.remove("hidden");
    subsonicDisableTimer = setTimeout(disarmSubsonicDisable, 8000);
  });
  $("subDisableConfirm").addEventListener("click", () => {
    disarmSubsonicDisable();
    disableSubsonicSync();
  });
  $("subSyncCancel").addEventListener("click", () => {
    hideSubsonicSyncForm();
    $("subSyncToggle").checked = false;
    $("subMsg").textContent = "";
    $("subSyncToggle").focus();
  });
  $("subSyncForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("subMsg").textContent = "";
    $("subSyncMsg").textContent = "";
    const pass = $("subSyncPass").value;
    if (!pass) {
      $("subSyncMsg").textContent = "请输入当前网页登录密码";
      $("subSyncPass").focus();
      return;
    }
    $("subSyncConfirm").disabled = true;
    $("subSyncToggle").disabled = true;
    try {
      const { credential } = await apiFetch("/api/me/subsonic", {
        method: "PATCH",
        body: { sync_web_password: true, current_password: pass },
      });
      hideSubsonicSyncForm();
      applySubsonicCredential(credential);
      toast("已开启同步：客户端现在可使用网页登录密码", "ok");
    } catch (err) {
      $("subSyncMsg").textContent = err.message;
      $("subSyncPass").focus();
      $("subSyncPass").select();
    } finally {
      $("subSyncConfirm").disabled = false;
      $("subSyncToggle").disabled = false;
    }
  });
}

// ---------------------------------------------------------------------------
// Global Event Wiring & Boot
// ---------------------------------------------------------------------------

function bindGlobalEvents() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => navigate(btn.dataset.view));
  });

  $("themeToggleBtn").addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme");
    const next = cur === "dark" ? "light" : (cur === "light" ? "" : "dark");
    applyTheme(next);
    toast(next ? `已切换为${next === "dark" ? "深色" : "浅色"}主题` : "已恢复跟随系统主题", "ok");
  });

  $("setupForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const msg = $("setupMsg");
    msg.textContent = "";
    const p1 = $("setupPass").value;
    const p2 = $("setupPass2").value;
    if (p1 !== p2) { msg.textContent = "两次输入的密码不一致"; return; }
    try {
      const res = await apiFetch("/api/auth/setup", {
        method: "POST",
        body: { username: $("setupUser").value.trim(), display_name: $("setupDisplay").value.trim(), password: p1 },
      });
      toast("管理员初始化成功，欢迎使用 Auretone！", "ok");
      enterApp(res.user);
    } catch (err) {
      msg.textContent = err.message;
    }
  });

  $("loginForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const msg = $("loginMsg");
    msg.textContent = "";
    try {
      const res = await apiFetch("/api/auth/login", {
        method: "POST",
        body: { username: $("loginUser").value.trim(), password: $("loginPass").value },
      });
      enterApp(res.user);
    } catch (err) {
      msg.textContent = err.message;
    }
  });

  // Self-service account/username/password modal
  $("accountModalBtn").addEventListener("click", openAccountModal);
  $("accountModalClose").addEventListener("click", closeAccountModal);
  bindSubsonicPanel();
  $("logoutBtn").addEventListener("click", async () => {
    await apiFetch("/api/auth/logout", { method: "POST" });
    closeAccountModal();
    state.user = null;
    showAuthGate(false);
  });
  $("selfUpdateForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const msg = $("meMsg");
    msg.textContent = "";
    msg.className = "form-msg";
    const passwordChanged = Boolean($("meNewPass").value);
    try {
      const res = await apiFetch("/api/auth/me", {
        method: "PATCH",
        body: {
          username: $("meUsername").value.trim(),
          display_name: $("meDisplayName").value.trim(),
          current_password: $("meCurrentPass").value || null,
          new_password: $("meNewPass").value || null,
        },
      });
      state.user = res.user;
      $("accountModal").dispatchEvent(new Event("saved"));
      $("subUser").textContent = res.user.username;
      $("userDisplayName").textContent = res.user.display_name || res.user.username;
      $("userAvatar").textContent = userInitial();
      syncMobileTopChrome();
      syncMobileLibHeader();
      if (passwordChanged && subsonicSynced) {
        $("meCurrentPass").value = "";
        $("meNewPass").value = "";
        msg.textContent = "密码已更新，客户端口令已同步变更，请到播放器里也换成新密码";
        msg.className = "form-msg ok";
        toast("密码已更新，请到播放器里也换成新密码", "warn");
      } else {
        msg.textContent = "账号信息已更新";
        msg.className = "form-msg ok";
        toast("用户名/密码更新成功", "ok");
        setTimeout(closeAccountModal, 600);
      }
    } catch (err) {
      msg.textContent = err.message;
    }
  });

  bindAccountModals();

  // Track light metadata editor modal
  $("trackEditClose").addEventListener("click", () => $("trackEditModal").classList.add("hidden"));
  $("trackEditCancel").addEventListener("click", () => $("trackEditModal").classList.add("hidden"));
  $("trackEditForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const tid = $("editTrackId").value;
    const msg = $("trackEditMsg");
    msg.textContent = "";
    msg.className = "form-msg";
    $("trackEditSave").disabled = true;
    try {
      const res = await apiFetch(`/api/library/tracks/${encodeURIComponent(tid)}`, {
        method: "PATCH",
        body: {
          title: $("editTitle").value.trim(),
          artist: $("editArtist").value.trim(),
          album: $("editAlbum").value.trim(),
          album_artist: $("editAlbumArtist").value.trim(),
          genre: $("editGenre").value.trim(),
          release_date: $("editDate").value.trim(),
          track_no: Number($("editTrackNo").value || 0),
          normalize_path: $("editNormPath").checked,
        },
      });
      toast(res.moved ? "标签已写回源文件并同步归正磁盘目录" : "标签已原位写回源文件", "ok");
      $("trackEditModal").classList.add("hidden");
      renderView({ scrollTop: $("mainCanvas").scrollTop });
    } catch (err) {
      msg.textContent = err.message;
    } finally {
      $("trackEditSave").disabled = false;
    }
  });

  // Single-track delete confirmation modal
  const closeDeleteModal = () => {
    $("trackDeleteModal").classList.add("hidden");
    _pendingDeleteCtx = null;
  };
  $("trackDeleteClose").addEventListener("click", closeDeleteModal);
  $("trackDeleteCancel").addEventListener("click", closeDeleteModal);
  $("trackDeleteConfirm").addEventListener("click", async () => {
    if (!_pendingDeleteCtx) return;
    const { track, container, tracks } = _pendingDeleteCtx;
    const msg = $("trackDeleteMsg");
    const btn = $("trackDeleteConfirm");
    msg.textContent = "";
    btn.disabled = true;
    btn.textContent = "删除中…";
    try {
      await apiFetch(`/api/library/tracks/${encodeURIComponent(track.id)}`, { method: "DELETE" });
      player.removeTrack(track.id);
      state.favorites.delete(track.id);
      if (Array.isArray(tracks)) {
        const idx = tracks.findIndex((x) => x.id === track.id);
        if (idx >= 0) tracks.splice(idx, 1);
      }
      if (container) {
        const row = container.querySelector(`.track-row[data-track-id="${CSS.escape(track.id)}"]`);
        if (row) row.remove();
        if (!container.querySelector(".track-row")) {
          container.innerHTML = `<div class="empty-state">暂无曲目</div>`;
        }
      }
      closeDeleteModal();
      toast(`已删除「${track.title}」，文件已移入回收站`, "ok");
    } catch (err) {
      msg.textContent = err.message;
      btn.disabled = false;
      btn.textContent = "确认删除";
    }
  });

  // Empty trash confirmation modal
  const closeEmptyTrashModal = () => $("emptyTrashModal").classList.add("hidden");
  $("emptyTrashClose").addEventListener("click", closeEmptyTrashModal);
  $("emptyTrashCancel").addEventListener("click", closeEmptyTrashModal);
  $("emptyTrashConfirm").addEventListener("click", async () => {
    const msg = $("emptyTrashMsg");
    const btn = $("emptyTrashConfirm");
    msg.textContent = "";
    btn.disabled = true;
    btn.textContent = "清空中…";
    try {
      const r = await apiFetch("/api/system/trash/empty", { method: "POST" });
      closeEmptyTrashModal();
      toast(`已清空回收站：删除 ${Number(r.deleted_files || 0)} 个文件，释放 ${fmtBytes(r.freed_bytes || 0)}`, "ok");
      loadTrashInfo();
    } catch (err) {
      msg.textContent = err.message;
      btn.disabled = false;
      btn.textContent = "确认清空";
    }
  });

  // Phones: tapping beside a bottom sheet dismisses it, unless that would lose something typed into it.
  [
    ["accountModal", closeAccountModal],
    ["trackEditModal", () => $("trackEditModal").classList.add("hidden")],
    ["trackDeleteModal", closeDeleteModal],
    ["emptyTrashModal", closeEmptyTrashModal],
    ["accEditModal", closeAccountEditor],
    ["mobileTrackSheet", () => $("mobileTrackSheet").classList.add("hidden")],
  ].forEach(([id, closer]) => bindBackdropDismiss($(id), closer));
}

/** The press must begin on the backdrop too: selecting text in a field may well end outside the sheet. */
function bindBackdropDismiss(el, closer) {
  let pressedOutside = false;
  const edited = new Set(); // fields; those of a form that was folded away again do not count
  el.addEventListener("pointerdown", (ev) => { pressedOutside = ev.target === el; });
  el.addEventListener("input", (ev) => {
    if (ev.target.getAttribute("role") !== "switch") edited.add(ev.target); // a switch takes effect by itself
  });
  el.addEventListener("saved", () => edited.clear());
  el.addEventListener("click", (ev) => {
    if (ev.target !== el || !pressedOutside || !isMobileViewport()) return;
    if ([...edited].some((field) => !field.closest(".hidden"))) toast("有未保存的修改，要放弃请点右上角「✕」", "warn");
    else closer();
  });
  new MutationObserver(() => {
    if (el.classList.contains("hidden")) edited.clear();
  }).observe(el, { attributes: true, attributeFilter: ["class"] });
}

async function boot() {
  const savedTheme = localStorage.getItem("auretone_theme");
  if (savedTheme) applyTheme(savedTheme);
  installMobileKeyboardGuard();
  bindGlobalEvents();
  loadVersionInfo();
  try {
    const st = await apiFetch("/api/auth/status");
    if (st.needs_setup) showAuthGate(true);
    else if (st.authenticated && st.user) enterApp(st.user);
    else showAuthGate(false);
  } catch (err) {
    showAuthGate(false);
    $("loginMsg").textContent = "无法连接 Auretone 服务：" + err.message;
  }
}

boot();

export { navigate, normalizeSettingsSection };
