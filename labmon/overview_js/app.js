/* ---------- 渲染 ---------- */
// 本机不在内网：各页顶上一条说明（数据停在离开前，不探测、不报掉线，平台操作做不了）
const lanBar = () => LANOFF() ? `<div class="lanbar"><b>${esc(t("common.app_lan_off_title"))}</b><span>${D.lan.since ? t("common.app_lan_off_since", {ts: ts(D.lan.since)}) : ""}${esc(t("common.app_lan_off_body"))}</span></div>` : "";
// 这台看板服务是备用（服务租约，#163）：各页顶上一条，说主是谁、何时能接管；数据停在当主时的最后一轮，写操作回 409
const standbyBar = () => D.server?.role === "standby" ? `<div class="lanbar"><b>${esc(t("common.app_standby"))}</b><span>${esc(D.server.say || "")}</span></div>` : "";
// 首页平台登录态与自动续登状态汇总（#319、#750、#917、#934）：复用 common.js 唯一 reloginState / reloginBackoffText，全页任意时刻至多渲染 1 处 #home-reconnect
function sessionMeta() {
  if (!canOps() || !D.fleet?.ops?.session) return null;
  const o = fops(), s = o.session || {}, ar = o.auto_renew || {}, rec = o.auto_recover || {}, st = s.state;
  const renewOn = typeof ar.any_enabled === "boolean"
    ? ar.any_enabled
    : !!(ar.enabled || (D.pool?.pools || []).some(p => poolAutoRenewOn(p.id) && (p.hosts || []).some(ph => {
        if (ph.returned) return false;
        const h = (D.hosts || []).find(item => item.id === ph.id);
        return !!(h && (h.platform_kind === "scm" || h.platform));
      })));
  const gc = o.grab?.counts || {};
  const grabOn = Number(gc.waiting || 0) > 0 || Number(gc.running || 0) > 0;
  const autoOn = !!(renewOn || rec.enabled || grabOn);
  const autoKey = renewOn && rec.enabled && grabOn ? "common.app_auto_all"
    : renewOn && rec.enabled ? "common.app_auto_both"
    : renewOn && grabOn ? "common.app_auto_renew_grab"
    : rec.enabled && grabOn ? "common.app_auto_recover_grab"
    : grabOn ? "common.app_auto_grab"
    : rec.enabled ? "common.app_auto_recover"
    : "common.app_auto_renew";
  const autoLabel = t(autoKey);
  const autoReloginOn = s.auto_relogin !== false;
  const rlState = reloginState(s, autoReloginOn);
  const tripped = rlState === "tripped", backoff = rlState === "backoff", cool = rlState === "cooldown", manualOut = rlState === "manual_logout";
  const expiring = st === "expiring";
  const lost = st === "expired" || (st === "none" && autoOn);
  const barOn = tripped || backoff || cool || ((!autoReloginOn || manualOut) && (expiring || lost));
  return {o, s, st, rlState, autoReloginOn, tripped, backoff, cool, manualOut, autoOn, autoLabel, expiring, lost, barOn};
}
function reconnectBtn(label = t("common.app_reconnect"), {pri = false, id = "home-reconnect", hint = t("common.app_reconnect_tip")} = {}) {
  const o = fops(), dis = o.op?.active || RCONN_BUSY ? "disabled" : "";
  return `<button type="button" class="btn mini-btn${pri ? " pri" : ""}"${id ? ` id="${esc(id)}"` : ""} data-fop="reconnect" ${dis} ${tip(hint)}>${esc(RCONN_BUSY ? t("common.app_reconnecting") : label)}</button>`;
}
// 首页与主机页顶部平台异常/退避/熔断紧凑提示条（#319/#917/#934）：仅在熔断、瞬态退避、防互踢冷却或关闭自动续登/手动退出且需关注时展示；正常不占版面
function sessionBar() {
  const m = sessionMeta();
  if (!m || !m.barOn) return "";
  const {s, tripped, backoff, cool, manualOut, autoOn, autoLabel, expiring, lost} = m;
  let cls = "lanbar", msg = "", act = reconnectBtn(t("common.app_reconnect"), {pri: tripped || (!backoff && !cool && lost)});
  if (tripped) {
    cls = "lanbar bad";
    msg = `<b>${esc(t("common.app_relogin_paused"))}</b><span>${esc(t("common.app_relogin_paused_msg", {why: s.tripped_why || t("common.app_auto_login_failed")}))}</span>`;
  } else if (backoff) {
    msg = `<b>${esc(t("common.app_relogin_wait"))}</b><span>${esc(t("common.app_relogin_wait_msg", {msg: reloginBackoffText(s)}))}</span>`;
  } else if (cool) {
    const coolTs = safeTs(s.cooldown_until);
    const untilTxt = coolTs ? t("common.app_until_paren", {ts: coolTs}) : "";
    msg = `<b>${esc(t("common.app_relogin_cool"))}</b><span>${esc(s.cooldown_why || t("common.app_kicked_other"))}${esc(untilTxt)}</span>`;
    act = reconnectBtn(t("common.app_reconnect_now"));
  } else if (expiring) {
    const untilN = finiteNum(s.until), untilTs = safeTs(untilN);
    const whenTxt = untilTs ? t("common.app_expiring_when", {ts: untilTs, rem: dur(Math.max(0, untilN - D.generated))}) : "";
    msg = `<b>${esc(t("common.app_sess_expiring"))}</b><span>${esc(t("common.app_sess_expiring_msg", {when: whenTxt, auto: autoLabel}))}</span>`;
  } else {
    cls = "lanbar bad";
    const why = manualOut ? t("common.app_sess_manual_out") : (s.lost_why || t("common.app_sess_none"));
    msg = `<b>${esc(t("common.app_sess_expired"))}</b><span>${esc(autoOn ? t("common.app_sess_expired_auto", {why, auto: autoLabel}) : why)}</span>`;
  }
  return `<div class="${cls}" id="sessbar">${msg}<span class="sp"></span>${act}${FERR ? `<div class="rn-err" role="alert" style="flex-basis:100%">${esc(FERR)}</div>` : ""}</div>`;
}
// 总览顶栏与全部主机页标题行常驻平台登录态与自动续登胶囊（#750/#917/#934/#1111）：下方 #sessbar 展开时隐藏防双份重复；正常在线窄屏隐藏防顶栏折行
function homeSessionPill() {
  const m = sessionMeta();
  if (!m || m.barOn) return "";
  const {s, st, rlState, autoReloginOn, tripped, backoff, cool, manualOut, barOn} = m;
  const bo = backoff ? reloginBackoffInfo(s) : null;
  const untilN = finiteNum(s.until), untilTs = safeTs(untilN);
  const rem = untilTs ? Math.max(0, untilN - D.generated) : null;
  const cls = tripped || (!backoff && (st === "expired" || (st === "none" && !manualOut && !cool))) ? " bad"
    : backoff || cool || manualOut || st === "expiring" ? " warn" : " psess-ok";
  const txt = tripped ? t("common.app_pill_paused")
    : backoff ? (bo ? t("common.app_pill_retry_n", {n: bo.attempts, max: bo.max}) : t("common.app_pill_retry"))
    : cool ? t("common.app_pill_cool")
    : manualOut ? t("common.app_pill_out")
    : st === "ok" ? t("common.app_pill_ok_rem", {rem: rem != null ? dur(rem) : t("common.app_pill_ok")})
    : st === "expiring" ? t("common.app_pill_ok_rem", {rem: rem != null ? dur(rem) : t("common.app_pill_expiring")})
    : st === "expired" ? t("common.app_pill_expired")
    : t("common.app_pill_none");
  const tips = [];
  if (tripped) tips.push(t("common.app_tip_paused", {why: s.tripped_why || t("common.app_auto_login_failed")}));
  else if (backoff) tips.push(t("common.app_tip_wait", {msg: reloginBackoffText(s)}));
  else if (cool) {
    const coolTs = safeTs(s.cooldown_until);
    tips.push(t("common.app_tip_cool", {until: coolTs ? t("common.app_until_paren", {ts: coolTs}) : "", why: s.cooldown_why || t("common.app_kicked_again")}));
  }
  else if (manualOut) tips.push(t("common.app_tip_manual_out"));
  else if (untilTs && (st === "ok" || st === "expiring")) tips.push(t("common.app_tip_expires", {ts: untilTs, rem: dur(rem)}));
  else if (st === "expired") tips.push(s.lost_why ? t("common.app_tip_expired_why", {why: s.lost_why}) : t("common.app_sess_expired"));
  else if (st === "none") tips.push(t("common.app_sess_none"));
  const atTs = safeTs(s.at), lostTs = safeTs(s.lost_at), probeTs = safeTs(s.probe_t), reloginTs = safeTs(s.relogin_at);
  if (atTs && (st === "ok" || st === "expiring")) tips.push(t("common.app_tip_signed_in_at", {ts: atTs}));
  if (lostTs && st === "expired") tips.push(t("common.app_tip_expired_at", {ts: lostTs}));
  if (probeTs) tips.push(s.probe_err ? t("common.app_tip_checked_err", {ts: probeTs, err: s.probe_err}) : t("common.app_tip_checked_ok", {ts: probeTs}));
  tips.push(autoReloginOn ? t("common.app_tip_autorelogin_on", {h: s.lead_h ?? 12}) : t("common.app_tip_autorelogin_off"));
  const rTxt = reloginReasonText(s.relogin_reason);
  if (reloginTs) tips.push(rTxt ? t("common.app_tip_relogin_at_why", {ts: reloginTs, why: rTxt}) : t("common.app_tip_relogin_at", {ts: reloginTs}));
  const needAct = !barOn && (tripped || backoff || cool || manualOut || (!autoReloginOn && st !== "ok") || (st === "none" && rlState === "off"));
  const act = needAct ? reconnectBtn(t("common.app_reconnect_short")) : "";
  const errHtml = !barOn && FERR ? `<span class="rn-err" role="alert">${esc(FERR)}</span>` : "";
  return `<span class="psess${cls}" id="home-psess"><span class="psess-txt" ${tip(tips.join("\n"))}>${esc(txt)}</span>${act}${errHtml}</span>`;
}
const NONET = new Set(["sync", "renewone", "renewgo", "renew1", "mergego", "offpick", "offgo", "wiz", "wizgo", "ka", "bgo", "bretgo", "bkeep", "reconnect", "skiprenew", "skiprecover", "pools-refresh", "adopt-go"]);
const noNet = (e, el) => flashTip(e, t("common.app_no_net_flash"), el);
// 项目页用 iframe 嵌入：采用有界 LRU 缓存（最多保留 1 个当前 + 1 个最近访问可热复用，切第 3+ 项目优先原地热切复用并配合有界内存快照缓存 0ms 出画面）。FRAME 是正显示的那个项目
const MAX_PROJ_FRAMES = 2;
const MAX_FRAME_VIEW_CACHE = 32;
const MAX_FRAME_SNAP_CACHE = 16;
let FRAME = null;
const FRAME_LRU = [];
const FRAME_VIEW = new Map();
const FRAME_SNAP = new Map();
let FRAME_ME = typeof ME !== "undefined" ? (ME?.name || null) : null;
let FRAME_ADMIN = typeof ME !== "undefined" ? !!ME?.admin : false;
function frameNodes() {
  const out = [], seen = new Set();
  const push = el => {
    if (!el || el._destroying || seen.has(el)) return;
    seen.add(el);
    out.push(el);
  };
  try { for (const f of document.querySelectorAll?.("#frames iframe") || []) push(f); } catch (e) {}
  try { for (const f of document.getElementById("frames")?.children || []) push(f); } catch (e) {}
  return out;
}
const frameEl = id => frameNodes().find(f => f.dataset?.p === id);
function sendFrame(f, msg, {allowDestroying = false} = {}) {
  if (!f || (f._destroying && !allowDestroying) || !msg) return undefined;
  let w = null;
  try { w = f.contentWindow || null; } catch (e) { return undefined; }
  if (!w) return undefined;
  try {
    if (typeof w.projectFrame === "function") return w.projectFrame(msg);
    if (msg.type === "activate") {
      themeSyncFrame(f);
      w.setActive?.(true);
      if (msg.needDraw) w.drawTimeline?.();
      return true;
    }
    if (msg.type === "suspend") { w.setActive?.(false); return true; }
    if (msg.type === "sync") {
      if (msg.lang) w.langSyncFromParent?.(msg.lang.pref, msg.lang.eff, !!msg.reload);
      if (msg.theme) themeSyncFrame(f);
      return true;
    }
    if (msg.type === "collect") { w.collectNow?.(msg.fresh); return true; }
    if (msg.type === "state") return w.embedState?.() || null;
    if (msg.type === "hideTip") { w.hideTip?.(); return true; }
  } catch (e) {}
  return undefined;
}
const frameWin = (id = FRAME) => { try { return id ? frameEl(id)?.contentWindow || null : null; } catch (e) { return null; } };
const frameState = (id = FRAME) => { const f = id ? frameEl(id) : null; return f ? (sendFrame(f, {type: "state"}) || null) : null; };
function frameTouch(id) {
  if (!id) return;
  const idx = FRAME_LRU.indexOf(id);
  if (idx >= 0) FRAME_LRU.splice(idx, 1);
  FRAME_LRU.push(id);
}
function frameAllowed(id) {
  if (!id) return false;
  if (ME && D.access && !(D.access.own || []).includes(id)) return false;
  if ((D.archived || []).some(p => p.id === id)) return false;
  return visibleProject(id);
}
function saveFrameViewState(id, st) {
  if (!id || !st || typeof st !== "object") return;
  FRAME_VIEW.delete(id);
  FRAME_VIEW.set(id, {scrollY: Math.max(0, Number(st.scrollY) || 0), tlMode: typeof st.tlMode === "string" ? st.tlMode : "", savedAt: Date.now()});
  while (FRAME_VIEW.size > MAX_FRAME_VIEW_CACHE) {
    const oldest = FRAME_VIEW.keys().next().value;
    if (oldest === undefined) break;
    FRAME_VIEW.delete(oldest);
  }
}
// 在父窗口 realm 克隆快照对象，切断子 iframe Window 原型链引用防止销毁帧后内存滞留
function cloneFrameSnapshot(snap) {
  if (!snap || typeof snap !== "object") return null;
  try {
    if (typeof structuredClone === "function") return structuredClone(snap);
  } catch (e) {}
  try { return JSON.parse(JSON.stringify(snap)); } catch (e) { return null; }
}
function saveFrameSnapshot(id, snap) {
  if (!id || !snap || typeof snap !== "object" || snap.id !== id || !frameAllowed(id)) return false;
  const cloned = cloneFrameSnapshot(snap);
  if (!cloned) return false;
  FRAME_SNAP.delete(id);
  FRAME_SNAP.set(id, {snap: cloned, savedAt: Date.now()});
  while (FRAME_SNAP.size > MAX_FRAME_SNAP_CACHE) {
    const oldest = FRAME_SNAP.keys().next().value;
    if (oldest === undefined) break;
    FRAME_SNAP.delete(oldest);
  }
  return true;
}
function getFrameSnapshot(id) {
  if (!id) return null;
  const entry = FRAME_SNAP.get(id);
  if (!entry || entry.snap?.id !== id) {
    if (entry) FRAME_SNAP.delete(id);
    return null;
  }
  FRAME_SNAP.delete(id);
  FRAME_SNAP.set(id, entry);
  return entry.snap;
}
function captureFrameSnapshot(f, id = f?.dataset?.p || "") {
  if (!f || !id || f._destroying) return false;
  const snap = sendFrame(f, {type: "exportSnapshot"});
  return saveFrameSnapshot(id, snap);
}
function projectBaseUrl(id) {
  const rel = `p/${encodeURIComponent(id)}/`;
  try {
    if (typeof location !== "undefined" && location.href && /^https?:/i.test(location.protocol || "")) {
      const u = new URL(rel, location.href);
      return u.pathname.endsWith("/") ? u.pathname : u.pathname + "/";
    }
  } catch (e) {}
  return `../../${rel}`;
}
function canHotSwitchFrame(f) {
  if (!LIVE || !f || f._destroying || !f._loaded) return false;
  const caps = sendFrame(f, {type: "capabilities"});
  return !!(caps && typeof caps === "object" && caps.hotSwitch === true);
}
function hotSwitchFrame(targetId) {
  if (!LIVE || !targetId) return null;
  const nodes = frameNodes();
  if (nodes.length < MAX_PROJ_FRAMES) return null;
  for (const f of nodes) {
    const pid = f?.dataset?.p || "";
    if (pid && !FRAME_LRU.includes(pid)) FRAME_LRU.unshift(pid);
  }
  const candidates = [...FRAME_LRU];
  let cand = null, oldId = "";
  for (const pid of candidates) {
    if (!pid || pid === targetId || pid === FRAME) continue;
    const f = frameEl(pid);
    if (f && canHotSwitchFrame(f)) { cand = f; oldId = pid; break; }
  }
  if (!cand) return null;
  const cachedSnap = getFrameSnapshot(targetId);
  const savedView = FRAME_VIEW.get(targetId) || null;
  const res = sendFrame(cand, {
    type: "switch",
    projectId: targetId,
    baseUrl: projectBaseUrl(targetId),
    title: pname(targetId) || targetId,
    snap: cachedSnap,
    view: savedView,
    lang: {pref: langPref(), eff: langResolved()},
    theme: true,
    active: false,
  });
  if (!res || res.ok !== true) return null;
  if (res.prevView) saveFrameViewState(oldId, res.prevView);
  if (res.prevSnap) saveFrameSnapshot(oldId, res.prevSnap);
  if (savedView) FRAME_VIEW.delete(targetId);
  cand.dataset.p = targetId;
  cand.title = pname(targetId) || targetId;
  const oldIdx = FRAME_LRU.indexOf(oldId);
  if (oldIdx >= 0) FRAME_LRU.splice(oldIdx, 1);
  frameTouch(targetId);
  return cand;
}
function destroyFrame(target, {keepView = false} = {}) {
  const f = typeof target === "string" ? frameEl(target) : target;
  const id = typeof target === "string" ? target : (f?.dataset?.p || "");
  if (f && f._destroying) return false;
  if (f) {
    if (keepView && id) captureFrameSnapshot(f, id);
    f._destroying = true;
    f._loaded = false;
    try { f._clearLoadTimer?.(); } catch (e) {}
    if (FIT?.f === f) {
      try { FIT.ro?.disconnect?.(); } catch (e) {}
      try { FIT.f.style.height = ""; } catch (e) {}
      FIT = null;
    }
    const saved = sendFrame(f, {type: "destroy", reason: keepView ? "evict" : "invalidate"}, {allowDestroying: true});
    if (keepView) saveFrameViewState(id, saved);
    try { f.remove?.(); } catch (e) {}
  }
  if (id) {
    const idx = FRAME_LRU.indexOf(id);
    if (idx >= 0) FRAME_LRU.splice(idx, 1);
    if (FRAME === id) FRAME = null;
    if (!keepView) {
      FRAME_VIEW.delete(id);
      FRAME_SNAP.delete(id);
    }
  }
  return !!(f || id);
}
function destroyAllFrames({keepView = false} = {}) {
  for (const f of [...frameNodes()]) destroyFrame(f, {keepView});
  FRAME_LRU.length = 0;
  FRAME = null;
  if (!keepView) {
    FRAME_VIEW.clear();
    FRAME_SNAP.clear();
  }
}
function evictOverflowFrames(keepId = "", reserveSlot = 0) {
  const nodes = frameNodes();
  for (const f of nodes) {
    const pid = f?.dataset?.p || "";
    if (pid && !FRAME_LRU.includes(pid)) FRAME_LRU.unshift(pid);
  }
  if (keepId) frameTouch(keepId);
  const limit = Math.max(0, MAX_PROJ_FRAMES - reserveSlot);
  const total = nodes.length;
  if (total <= limit) return 0;
  let need = total - limit, evicted = 0;
  const candidates = [...FRAME_LRU];
  for (const pid of candidates) {
    if (need <= 0) break;
    if (pid === keepId) continue;
    const f = frameEl(pid);
    if (!f) {
      const idx = FRAME_LRU.indexOf(pid);
      if (idx >= 0) FRAME_LRU.splice(idx, 1);
      continue;
    }
    if (destroyFrame(f, {keepView: true})) { need--; evicted++; }
  }
  if (need > 0) {
    for (const f of frameNodes()) {
      if (need <= 0) break;
      if (f.dataset?.p === keepId) continue;
      if (destroyFrame(f, {keepView: true})) { need--; evicted++; }
    }
  }
  return evicted;
}
function pruneProjectFrames() {
  let removed = 0;
  for (const f of [...frameNodes()]) {
    const pid = f?.dataset?.p || "";
    if (!frameAllowed(pid)) {
      if (destroyFrame(f, {keepView: false})) removed++;
    }
  }
  for (const pid of [...FRAME_LRU]) {
    if (!frameAllowed(pid)) {
      const idx = FRAME_LRU.indexOf(pid);
      if (idx >= 0) FRAME_LRU.splice(idx, 1);
      FRAME_VIEW.delete(pid);
    }
  }
  for (const pid of [...FRAME_VIEW.keys()]) {
    if (!frameAllowed(pid)) FRAME_VIEW.delete(pid);
  }
  for (const pid of [...FRAME_SNAP.keys()]) {
    if (!frameAllowed(pid)) FRAME_SNAP.delete(pid);
  }
  return removed;
}
function syncFrameOwner() {
  const nextMe = typeof ME !== "undefined" ? (ME?.name || null) : null;
  const nextAdmin = typeof ME !== "undefined" ? !!ME?.admin : false;
  if (nextMe !== FRAME_ME || nextAdmin !== FRAME_ADMIN) {
    destroyAllFrames({keepView: false});
    FRAME_ME = nextMe;
    FRAME_ADMIN = nextAdmin;
    return true;
  }
  return false;
}
// 项目页数据变了（它每 15 秒取一次）：顶栏上的更新时间、连不上的提示跟着它
let LAST = "", SIDE_LAST = "", TAB_LAST = "", TOP_LAST = "", PENDING = false;
function syncTopHeight() {
  const el = document.getElementById("top");
  if (el) document.documentElement.style.setProperty("--toph", el.offsetHeight + "px");     // 记录页的日期标题吸在顶栏下面
}
function setTop(html) {
  if (html === TOP_LAST) return false;
  const top = document.getElementById("top");
  if (!top) return false;
  // 用差异更新保留顶栏悬停、焦点与提示状态，避免每分钟随时间字样整块重写
  morphHtml(top, html);
  TOP_LAST = html;
  syncTopHeight();
  return true;
}
function frameChanged() { if (FRAME) setTop(topbar(route())); }
// 窄屏项目页的 iframe 跟内容一样高，整页只剩窗口一个竖向滚动容器（#660）。iframe 自己滚时，在它里面起手的一次滑动只滚它；
// 外层又因 100vh 比手机的可视区高（工具栏展开时）、顶栏折行而能多滚一截：滑到头要再起一次手才动，iOS 上底下一截压在底栏下面滑不出来。
// 用 iframe 自己的 ResizeObserver 量它的 body（内容变高变矮都跟着）；宽屏 #main 自己滚，iframe 照旧由 CSS 定高、自己滚
let FIT = null;
function setFramesVisible(frames, show) {
  if (!frames) return;
  frames.hidden = !show;
  frames.inert = !show;
  if (show) frames.removeAttribute("aria-hidden");
  else frames.setAttribute("aria-hidden", "true");
}
function setFrameHidden(f, hide) {
  f.hidden = hide;
  f.inert = hide;
  if (hide) { f.setAttribute("aria-hidden", "true"); f.tabIndex = -1; }
  else { f.removeAttribute("aria-hidden"); f.removeAttribute("tabindex"); }
}
// 触发一次轻量同步布局读取，确保 Safari 在显隐或加载完成当帧对齐缩放上下文
function syncFrameLayout(f) {
  try { void f.offsetHeight; void f.contentDocument?.documentElement?.offsetHeight; } catch (e) {}
}
function frameFit() {
  const f = FRAME ? frameEl(FRAME) : null;
  let doc = null;
  try { if (f && pageScroller() !== document.getElementById("main") && f.contentWindow?.ResizeObserver && f.contentWindow.location.href !== "about:blank") doc = f.contentDocument; } catch (e) {}
  if (FIT && (FIT.f !== f || FIT.doc !== doc)) { FIT.ro.disconnect(); FIT.f.style.height = ""; FIT = null; }
  if (FIT) { FIT.fit?.(); return; }
  if (!doc?.body) return;
  const b = doc.body, fit = () => { if (!f.hidden) f.style.height = Math.ceil(b.getBoundingClientRect().height) + "px"; };
  FIT = {f, doc, fit, ro: new f.contentWindow.ResizeObserver(fit)};
  FIT.ro.observe(b); fit();
}
// 新建和子页整页重载时遮住空白画布。切回缓存的项目不重新遮挡。
function frameBindLoad(f) {
  let timer = 0;
  const clearTimer = () => { if (timer) { clearTimeout(timer); timer = 0; } };
  f._clearLoadTimer = clearTimer;
  const show = () => {
    clearTimer();
    f.classList.remove("frame-loading");
    if (!f.hidden) syncFrameLayout(f);
  };
  const hide = () => {
    if (f._destroying) return;
    f.classList.add("frame-loading");
    clearTimer();
    timer = setTimeout(show, 2500);
  };
  hide();
  f.addEventListener("error", show);
  f.addEventListener("load", () => {
    if (f._destroying) { clearTimer(); return; }
    f._loaded = true;
    const pid = f.dataset?.p || "";
    const isVis = !f.hidden && FRAME === pid;
    if (isVis) {
      sendFrame(f, {type: "sync", theme: true, lang: {pref: langPref(), eff: langResolved()}});
    } else {
      sendFrame(f, {type: "suspend"});
    }
    const saved = pid ? FRAME_VIEW.get(pid) : null;
    if (saved) {
      FRAME_VIEW.delete(pid);
      sendFrame(f, {type: "restore", state: saved});
    }
    // 进入浏览器前进后退缓存时文档仍保留，恢复时不会再触发 load。
    try { f.contentWindow?.addEventListener("pagehide", e => { if (!e.persisted && !f._destroying) hide(); }); } catch (e) {}
    try { frameFit(); } finally { show(); }
  });
}
function syncFrameActive(activeFrame, {justSwitched = false} = {}) {
  const frames = document.getElementById("frames");
  if (!frames) return;
  const nodes = frameNodes();
  // 第一阶段：先快照并隐藏所有非活跃帧，避免激活排在 DOM 前面的帧并同步重绘时间线时两个 flex: 1 iframe 并存占半宽
  for (const x of nodes) {
    if (x === activeFrame) continue;
    const wasHidden = !!x.hidden;
    if (!wasHidden && x.dataset?.p) captureFrameSnapshot(x, x.dataset.p);
    setFrameHidden(x, true);
    sendFrame(x, {type: "suspend"});
  }
  // 第二阶段：再显现并激活目标帧，保证重绘期间 #frames 中仅目标帧可见
  if (activeFrame && nodes.includes(activeFrame)) {
    const wasHidden = !!activeFrame.hidden;
    setFrameHidden(activeFrame, false);
    if (wasHidden) syncFrameLayout(activeFrame);
    if (justSwitched) {
      sendFrame(activeFrame, {type: "activate", switched: true});
    } else {
      sendFrame(activeFrame, {type: "activate", lang: {pref: langPref(), eff: langResolved()}, theme: true, needDraw: wasHidden});
    }
  }
}
const selecting = () => editing("main", "drw");          // 正在操作：输入框里，或正文、抽屉里选着文字（common.js）
function withLazyMods(names, fn) {
  const miss = overviewMissingModules(names);
  if (!miss.length) return fn();
  return ensureOverviewModules(miss).then(fn, () => render(false));
}
function lazyWaitHtml(names, how) {
  const failed = names.filter(n => OV_LAZY_ERR.has(n) && !OV_LAZY_PROM.has(n));
  if (failed.length) {
    return `<div class="card empty">${esc(t("common.loading").replace(/[…\.]+$/, ""))} <button type="button" class="btn mini-btn" data-ov-retry="${esc(names.join(","))}" data-ov-how="${how === true ? "1" : how === "keep" ? "keep" : ""}">${esc(t("common.retry"))}</button></div>`;
  }
  return `<div class="card empty">${esc(t("common.loading"))}</div>`;
}
function requestLazyMods(names, how, targetKey) {
  const failed = names.filter(n => OV_LAZY_ERR.has(n) && !OV_LAZY_PROM.has(n));
  if (failed.length) return;
  ensureOverviewModules(names).then(() => {
    if (rkey(route()) === targetKey || (route().drw && targetKey.startsWith("drw:"))) render(how);
  }, () => {
    if (rkey(route()) === targetKey || (route().drw && targetKey.startsWith("drw:"))) render(false);
  });
}
// V2 Vue 3 岛托管句柄（仅当前页处于在线 #/、#/log、#/people、#/disk、#/hosts、#/host/<id> 或 #/pool 且对应岛已加载时非空，避免筛选/轮询重建 Vue 实例）。
let V2_ACTIVE = null;
let V2_FOCUS_SEQ = 0;
let PENDING_HJUMP = "";
function applyHomeJump(jumpId) {
  const target = jumpId ? document.getElementById(jumpId) : null;
  if (!target) return false;
  target.scrollIntoView?.({behavior: "smooth", block: "start"});
  target.classList?.remove("jump-hi");
  void target.offsetWidth;
  target.classList?.add("jump-hi");
  setTimeout(() => target.classList?.remove("jump-hi"), 950);
  return true;
}
function unmountV2Island() {
  if (!V2_ACTIVE) return;
  try { V2_ACTIVE.handle.unmount(); } catch {}
  V2_ACTIVE = null;
  PENDING_HJUMP = "";
}
function v2MountFn(kind) {
  const reg = window.__LABMON_V2__;
  if (!reg) return null;
  if (kind === "home") return reg.mountOverview || null;
  if (kind === "log") return reg.mountLog || null;
  if (kind === "people") return reg.mountPeople || null;
  if (kind === "disk") return reg.mountDisk || null;
  if (kind === "hosts") return reg.mountHosts || null;
  if (kind === "host") return reg.mountHost || null;
  if (kind === "pool") return reg.mountPool || null;
  if (kind === "me") return reg.mountMe || null;
  if (kind === "colab") return reg.mountColab || null;
  return null;
}
function flushV2FocusAndPops(kind) {
  if (!V2_ACTIVE || (kind && V2_ACTIVE.kind !== kind)) return;
  if (FFOCUS) { const f = document.getElementById(FFOCUS); if (f) { f.focus({preventScroll: true}); FFOCUS = null; } }
  if (FSCROLL) { const el = document.getElementById(FSCROLL); FSCROLL = null; el?.scrollIntoView({block: "nearest"}); }
  if (kind === "pool" || kind === "colab") syncEntitySwitcherScroll();
  if (kind === "colab" && typeof colabTimelineResize === "function" && typeof requestAnimationFrame === "function") requestAnimationFrame(() => colabTimelineResize());
  tipCheck();
  fitPops();
  if (kind === "home") {
    drawTimeline();
    if (PENDING_HJUMP) {
      const id = PENDING_HJUMP;
      PENDING_HJUMP = "";
      applyHomeJump(id);
    }
  }
}
function mountOrUpdateV2Island(kind, r, view, bannersHtml, how = false, getKpi = null, colabBase = null) {
  const mountFn = v2MountFn(kind);
  const mountId = `v2-mount-${kind}`;
  const nextProps = kind === "log"
    ? {lang: langResolved(), filter: r.f || {}, context: buildOverviewV2Context()}
    : kind === "people"
      ? {lang: langResolved(), context: buildOverviewPeopleContext()}
      : kind === "home"
        ? {lang: langResolved(), context: homeOverviewContext({}, getKpi)}
        : kind === "hosts"
          ? {lang: langResolved(), context: buildOverviewHostsContext(r)}
          : kind === "host"
            ? {lang: langResolved(), context: buildOverviewHostContext(r.id)}
            : kind === "pool"
              ? {lang: langResolved(), context: buildOverviewPoolContext()}
              : kind === "me"
                ? {lang: langResolved(), context: buildOverviewMeContext(r.tab, r)}
                : kind === "colab"
                  ? {lang: langResolved(), context: buildOverviewColabContext(r, colabBase || colabPageModel())}
                  : {lang: langResolved(), context: {...buildOverviewDiskContext(r), focusToken: how === true ? ++V2_FOCUS_SEQ : V2_FOCUS_SEQ}};
  const nextKey = kind === "log"
    ? new URLSearchParams(Object.entries(nextProps.filter).filter(([, v]) => v).sort()).toString()
    : kind === "disk" ? `${r.tab || "all"}:${r.id || ""}`
    : kind === "hosts" ? `hosts:${r.tab || "all"}`
    : kind === "host" ? `host:${r.id || ""}`
    : kind === "pool" ? `pool:${r.tab || "all"}:${r.item || ""}`
    : kind === "me" ? `me:${r.tab || "profile"}`
    : kind === "colab" ? `colab:${r.tab || ""}:${r.item || ""}` : kind;
  if (V2_ACTIVE && V2_ACTIVE.kind === kind && V2_ACTIVE.el?.isConnected && V2_ACTIVE.view === view) {
    const bEl = V2_ACTIVE.bEl;
    if (bEl && bEl._html !== bannersHtml) { morphHtml(bEl, bannersHtml); bEl._html = bannersHtml; }
    if (how === true || V2_ACTIVE.filterKey !== nextKey) {
      pageScroller().scrollTop = 0;
      V2_ACTIVE.filterKey = nextKey;
    }
    V2_ACTIVE.handle.update(nextProps);
    return true;
  }
  const keepScroll = kind === "home" && how !== true;
  const prevScroll = keepScroll ? pageScroller().scrollTop : 0;
  unmountV2Island();
  // 用真实 DOM 节点挂载（兼顾浏览器与 dom.js 最小桩：innerHTML 不解析子节点的 id，必须保留元素引用并 appendChild）。
  const bEl = document.createElement("div");
  bEl.id = "v2-banners";
  bEl.innerHTML = bannersHtml;
  bEl._html = bannersHtml;
  const el = document.createElement("div");
  el.id = mountId;
  el.setAttribute("data-own", "");
  view.innerHTML = "";
  view.appendChild(bEl);
  view.appendChild(el);
  LAST = "";
  if (mountFn) {
    const bridge = kind === "log" ? buildOverviewV2Bridge()
      : kind === "people" ? buildOverviewPeopleBridge()
      : kind === "home" ? buildOverviewHomeBridge()
      : (kind === "hosts" || kind === "host" || kind === "pool" || kind === "me") ? buildOverviewOpsBridge()
      : kind === "colab" ? buildOverviewColabBridge()
      : buildOverviewDiskBridge();
    V2_ACTIVE = {kind, view, bEl, el, filterKey: nextKey, handle: mountFn(el, bridge, nextProps)};
  }
  pageScroller().scrollTop = keepScroll ? prevScroll : 0;
  return false;
}
function buildOverviewV2Context() {
  const fl = D.fleet || null;
  const hostLabels = {}, hostHolders = {}, serverIds = [];
  for (const h of D.hosts || []) if (h?.id && !(h.id in hostLabels)) hostLabels[h.id] = h.label;
  if (fl) {
    for (const x of [...(fl.mine || []), ...(fl.servers || [])]) {
      if (!x?.id) continue;
      if (!(x.id in hostHolders)) hostHolders[x.id] = x.holder || "";
    }
    for (const s of fl.servers || []) if (s?.id) serverIds.push(s.id);
  }
  const projMap = new Map();
  for (const p of D.projects || []) if (p?.id && !projMap.has(p.id)) projMap.set(p.id, p.title || p.id);
  if (canUseFullScope()) {
    for (const [id, m] of Object.entries(D.proj_meta || {})) if (id && !projMap.has(id)) projMap.set(id, m?.title || id);
    for (const op of (typeof OTHER_PROJS !== "undefined" ? OTHER_PROJS.items : []) || []) if (op?.id && !projMap.has(op.id)) projMap.set(op.id, op.title || op.id);
  }
  const visibleProjectIds = [...new Set([...(D.projects || []).map(p => p?.id), ...(ME?.admin ? [...Object.keys(D.proj_meta || {}), ...(((typeof OTHER_PROJS !== "undefined" ? OTHER_PROJS.items : []) || []).map(op => op?.id))] : [])].filter(Boolean))];
  const rawAccs = (D.accounts || ((typeof ACC !== "undefined" ? ACC?.users?.users : null) || []).map(u => ({name: u.name, person: u.fleet_person}))).filter(a => a && a.name);
  return {
    live: !!LIVE,
    isAdmin: !!ME?.admin,
    canFullScope: !!canUseFullScope(),
    generated: D.generated || 0,
    currentHash: location.hash || "#/log",
    reportsSummary: D.reports_summary ?? null,
    hosts: (D.hosts || []).filter(h => h?.id).map(h => ({id: h.id, label: h.label})),
    hostIds: (D.hosts || []).filter(h => h?.id).map(h => h.id),
    serverIds,
    hostLabels,
    hostHolders,
    eventCats: Array.isArray(D.event_cats) ? D.event_cats : [],
    projects: [...projMap.entries()].map(([id, title]) => ({id, title})),
    visibleProjectIds,
    projectColors: D.colors && typeof D.colors === "object" ? D.colors : {},
    accounts: rawAccs.map(a => ({name: a.name, person: a.person || ""})),
    people: Object.keys(fops().people || {}),
    opNames: fops().names && typeof fops().names === "object" ? fops().names : {},
  };
}
function buildOverviewColabBridge() {
  return {
    t,
    lang: langResolved,
    nav,
    morphHtml,
    syncTopHeight: () => { if (typeof syncTopHeight === "function") syncTopHeight(); },
    fitPops: () => { if (typeof fitPops === "function") fitPops(); },
    hideTip: () => { if (typeof hideTip === "function") hideTip(); },
    onFlush: () => {
      if (typeof tipCheck === "function") tipCheck();
      if (typeof fitPops === "function") fitPops();
    },
    syncColabSwitcherScroll: () => {
      if (typeof syncEntitySwitcherScroll === "function") syncEntitySwitcherScroll();
    },
  };
}
function buildOverviewV2Bridge() {
  return {
    t: (k, p) => t(k, p),
    lang: () => langResolved(),
    nav: href => nav(href),
    selecting: () => selecting(),
    fitPops: () => fitPops(),
    hideTip: () => { if (typeof hideTip === "function") hideTip(); },
    syncTopHeight: () => syncTopHeight(),
    groupRecords: (rows, catOf) => recGroup(rows, catOf, rowKey),
    rowKey: e => rowKey(e),
    hostsOf: e => hostsOf(e),
    logPending: f => logPending(f),
    logHref: f => logHref(f),
    recName: (id, e) => recName(id, e),
    recText: e => recText(e),
    recDest: e => recDest(e),
    splitNotifyDetail: body => splitNotifyDetail(body),
    iconSvg: name => icon(name),
    helpTipHtml: key => helpTip(key),
    ts: sec => ts(sec),
    tsHM: sec => tsHM(sec),
    tsMD: sec => tsMD(sec),
    eventKind: kind => { const [label, tone, cat] = eventKindMeta(kind); return {label, tone, cat}; },
    eventCatLabel: (cat, fb) => eventCatLabel(cat, fb),
    fleetOpLabel: (name, names) => fleetOpLabelByName(name, names),
    pushCats: isAdmin => pushCatsFor(!!isAdmin, {includeExtra: true}),
    pushCatLabel: id => pushCatLabel(id),
    notifyChanLabel: ch => NOTIFY_CHAN_LABEL[ch] || ch,
    notifyResEntries: () => notifyResEntries(),
    notifyResLabel: id => notifyResLabel(id),
    notifyCategoryOf: row => notifyCategoryOf(row),
    notifyResultMeta: row => notifyResultMeta(row),
    notifySummaryText: row => notifySummaryText(row),
    notifyReasonText: row => notifyReasonText(row),
    reportKindMeta: k => { const m = reportKindMeta(k); return m ? {label: m[0], tone: m[1]} : null; },
    reportTriageMeta: st => { const m = reportTriageMeta(st); return m ? {label: m[0], tone: m[1]} : null; },
    reportTriageLabel: st => reportTriageLabel(st),
    reportTriagePendingLabel: () => reportTriagePendingLabel(),
    reportTriageEntries: () => reportTriageEntries(),
    maintenanceMeta: row => maintenanceEventMeta(row),
    maintenanceText: row => maintenanceEventText(row),
    maintenanceDetail: row => maintenanceEventDetail(row),
    patchReportsSummary: summary => {
      if (summary && typeof summary === "object") {
        D.reports_summary = summary;
        render(false);
      }
    },
    patchReportTriage: (rid, triage, summary) => {
      if (typeof _patchReportTriage === "function") _patchReportTriage(rid, triage);
      if (summary && typeof summary === "object") D.reports_summary = summary;
      render(false);
    },
    onUnauthorized: () => { if (typeof labmonToLogin === "function") labmonToLogin(); },
  };
}
function render(how, _kpiMemo = null) {
  // how：true 是换了页（滚回顶上），"keep" 是只开关了抽屉，false 是定时刷新。
  // 定时刷新时：用户正选着文字就先不重画，选区一取消再补；内容没变就不动页面
  if (!how && selecting()) {
    PENDING = true;
    if (DKEY === "auto:" && typeof autoSyncSave === "function") autoSyncSave();
    if (DKEY?.startsWith("grab:")) {
      if (typeof grabSyncCfgUi === "function") grabSyncCfgUi();
      if (typeof grabSyncEditUi === "function") grabSyncEditUi();
    }
    return;
  }
  PENDING = false;
  srvMoved();
  syncFrameOwner();
  const r = route(), view = document.getElementById("view"), frames = document.getElementById("frames");
  if (V2_ACTIVE && ((r.kind !== V2_ACTIVE.kind) || !LIVE || !v2MountFn(r.kind))) unmountV2Island();
  const pageNeed = overviewMissingModules(overviewModulesForPage(r));
  if (pageNeed.length) {
    const nm = navModel(r);
    const sideHtml = side(r, nm);
    if (sideHtml !== SIDE_LAST) document.getElementById("side").innerHTML = SIDE_LAST = sideHtml;
    drawNav(r, nm);
    setTop(`<span class="sm mut">${esc(t("common.loading"))}</span><span class="sp"></span>`);
    syncFrameActive(null);
    FRAME = null; frameFit(); view.hidden = false; setFramesVisible(frames, false); TLH = null;
    const html = standbyBar() + lanBar() + lazyWaitHtml(pageNeed, how);
    view.innerHTML = LAST = html;
    if (how === true) pageScroller().scrollTop = 0;
    requestLazyMods(pageNeed, how, rkey(r));
    return;
  }
  if (r.kind !== "colab" && r.drw?.k !== "colabgrab" && typeof colabGrabClockStop === "function") colabGrabClockStop();
  if (r.oldAccount !== undefined && (!LIVE || ME)) {
    const L = r.oldAccount && r.oldAccount !== "+" && typeof directoryUsers === "function" ? directoryUsers() : null;
    if (L || !r.oldAccount || r.oldAccount === "+" || !ME?.scopes.includes("admin")) {
      const oldLow = String(r.oldAccount || "").toLowerCase();
      const u = L?.users.find(u => String(u.name).toLowerCase() === oldLow);
      const person = typeof directoryPeople === "function" && directoryPeople(L).has(u?.fleet_person) ? u.fleet_person : null;
      history.replaceState(history.state, "", person ? DH.person(person) + (r.oldUsage ? "" : "/account") : "#/people");
      return render(how);
    }
  }
  const drwNeed = overviewMissingModules(overviewModulesForDrawer(r.drw));
  const getKpi = typeof _kpiMemo === "function" ? _kpiMemo : createHomeKpiMemo();
  if (!drwNeed.length && ["kpi", "colaboauth"].includes(r.drw?.k) && !canOpenDrawer(r, getKpi)) {
    const target = pageHref(r);
    dStackPrune();
    history.replaceState(withBg(history.state || {}, parsePage(target)), "", target);
    RHASH = location.hash;
    return render(how, getKpi);
  }
  if (r.redirectFrom) {
    history.replaceState(withBg(history.state || {}, {kind: "colab"}), "", "#/colab");
    RHASH = "#/colab";
  }
  const prevRKey = RKEY;
  RKEY = rkey(r); BG = baseRoute(r);
  if (prevRKey && RKEY !== prevRKey) tlResetView();     // 切换主页面路由时复位时间线拖拽偏移，开关抽屉不触发（#1118）
  if (r.kind === "hosts") LAST_HOSTS_TAB = r.tab || "all";
  if (how === true && PROJ_POP) PROJ_POP = false;
  accLeave(r);
  standaloneLeave(r);
  clearNewWizIfLeaving(!drwNeed.length && canOpenDrawer(r, getKpi) ? r.drw : null);
  if (r.kind !== "pool" && typeof poolHistClear === "function") poolHistClear(true);
  if (r.kind !== "colab" && typeof colabHistClear === "function") colabHistClear(true);
  const nm = navModel(r);
  const sideHtml = side(r, nm);
  const sideChanged = sideHtml !== SIDE_LAST;
  if (sideChanged) document.getElementById("side").innerHTML = SIDE_LAST = sideHtml;
  drawNav(r, nm);
  const colab = r.kind === "colab" ? colabPageModel() : null;
  const topChanged = setTop(topbar(r, colab));
  if (sideChanged || topChanged) tipCheck();            // 侧边栏、顶栏实际重画后：悬停着的元素没了就收起提示
  document.title = (r.kind === "home" ? t("common.overview_title") : (document.querySelector(".bar-top h1")?.textContent || TOP_TITLE)) + " · labmon";
  setIcon(nm.alN + nm.flN + nm.dkN + (nm.cbN || 0) + D.projects.reduce((k, p) => k + (p.alerts || 0), 0));
  if (r.kind === "p" && !frameAllowed(r.id)) {
    destroyFrame(r.id, {keepView: false});
    syncFrameActive(null);
    view.hidden = false; setFramesVisible(frames, false); FRAME = null; frameFit();
    view.innerHTML = LAST = `<div class="card empty">${esc(t("common.app_proj_missing"))}</div>`;
    if (how === true) pageScroller().scrollTop = 0;
    return drawer(r);
  }
  if (r.kind === "p") {
    pruneProjectFrames();
    const wasFramesHidden = !!frames.hidden;
    let f = frameEl(r.id);
    let justSwitched = false;
    let created = false;
    if (!f) {
      f = hotSwitchFrame(r.id);
      if (f) {
        justSwitched = true;
      } else {
        frameTouch(r.id);
        evictOverflowFrames(r.id, 1);
        f = document.createElement("iframe");
        frameBindLoad(f);
        f.src = `p/${encodeURIComponent(r.id)}/`; f.title = pname(r.id) || r.id; f.dataset.p = r.id;
        created = true;
      }
    } else {
      frameTouch(r.id);
      evictOverflowFrames(r.id, 0);
    }
    const back = f.hidden || wasFramesHidden;
    view.hidden = true; setFramesVisible(frames, true); FRAME = r.id; LAST = "";
    // 新建 iframe 必须挂进已显现且尺寸确定的 #frames，避免 Safari 在隐藏容器内初始化缩放上下文
    if (created) frames.append(f);
    syncFrameActive(f, {justSwitched}); frameFit();
    if (justSwitched) frameChanged();
    if (how === true) pageScroller().scrollTop = 0;
    if (back && !justSwitched) try { if (typeof f.contentWindow?.projectFrame !== "function") f.contentWindow?.drawTimeline?.(); } catch (e) {}       // 兼容旧测试桩
    drawer(r, getKpi);
    scheduleOverviewPreheat();
    return fitPops();                                   // 项目页的「管理」抽屉里也有弹窗（#143：以前这条路不量，靠右的伸出屏幕）
  }
  syncFrameActive(null);
  FRAME = null; frameFit(); view.hidden = false; setFramesVisible(frames, false); TLH = null;
  if (r.kind === "home" && LIVE && v2MountFn("home")) {
    const updated = mountOrUpdateV2Island("home", r, view, standbyBar() + lanBar() + sessionBar(), how, getKpi);
    drawer(r, getKpi);
    if (updated) {
      Promise.resolve().then(() => Promise.resolve()).then(() => flushV2FocusAndPops("home"));
    } else {
      const keepScroll = how !== true;
      const prevScroll = keepScroll ? pageScroller().scrollTop : 0;
      flushV2FocusAndPops("home");
      if (keepScroll) pageScroller().scrollTop = prevScroll;
    }
    scheduleOverviewPreheat();
    const homeNeed = overviewMissingModules([
      ...(homeHostMode() === "card" ? ["ov-storage"] : []),
      ...(!homePrefs().hidden.includes("rec") ? ["ov-sched"] : []),
    ]);
    if (homeNeed.length) ensureOverviewModules(homeNeed, {silent: true}).then(() => { if (route().kind === "home") render(false); }, () => {});
    return;
  }
  if ((r.kind === "hosts" || r.kind === "host" || r.kind === "pool" || r.kind === "me" || r.kind === "colab") && LIVE && v2MountFn(r.kind)) {
    const bannersHtml = standbyBar() + lanBar() + (r.kind === "hosts" ? sessionBar() : "");
    const updated = mountOrUpdateV2Island(r.kind, r, view, bannersHtml, how, getKpi, colab);
    drawer(r, getKpi);
    if (updated) {
      const wantKind = r.kind;
      Promise.resolve().then(() => Promise.resolve()).then(() => flushV2FocusAndPops(wantKind));
    } else {
      flushV2FocusAndPops(r.kind);
    }
    return;
  }
  if (r.kind === "log" || r.kind === "people" || (r.kind === "disk" && LIVE && (!!v2MountFn("disk") || !!overviewLazyManifest()))) {
    const bannersHtml = standbyBar() + lanBar();
    const mountFn = LIVE ? v2MountFn(r.kind) : null;
    if (mountFn) {
      const updated = mountOrUpdateV2Island(r.kind, r, view, bannersHtml, how);
      drawer(r, getKpi);
      if (updated) {
        const wantKind = r.kind;
        Promise.resolve().then(() => Promise.resolve()).then(() => flushV2FocusAndPops(wantKind));
      } else {
        flushV2FocusAndPops(r.kind);
      }
      return;
    }
    const modName = r.kind === "log" ? "v2-log" : r.kind === "people" ? "v2-people" : "v2-disk";
    const needKey = r.kind === "log" ? "member.home_log_need_serve" : "admin.people_need_serve";
    const bodyHtml = LIVE ? lazyWaitHtml(["v2-runtime", modName], how) : `<div class="card"><div class="empty">${esc(t(needKey))}</div></div>`;
    const html = bannersHtml + bodyHtml;
    if (how === true || !LAST) { view.innerHTML = LAST = html; pageScroller().scrollTop = 0; }
    else if (html !== LAST) { morphHtml(view, html); LAST = html; }
    drawer(r, getKpi);
    tipCheck();
    fitPops();
    return;
  }
  const html = standbyBar() + lanBar() + (r.kind === "home" || r.kind === "hosts" ? sessionBar() : "") + (r.kind === "hosts" ? hostsPage() : r.kind === "host" ? hostPage(r.id) : r.kind === "pool" ? poolPage() : r.kind === "colab" ? colabPage(colab) : r.kind === "disk" ? diskPage(r) : r.kind === "people" ? `<div class="card"><div class="empty">${esc(t("admin.people_need_serve"))}</div></div>`
    : r.kind === "me" ? `<div class="account-content">${mePage(r.tab, r)}</div>` : home({}, getKpi));
  if (how === true || !LAST) {                          // 换了页：整块换、滚回顶上
    view.innerHTML = LAST = html;
    pageScroller().scrollTop = 0;
  } else if (html !== LAST) {                           // 同一页内容变了：只改变了的节点（#601），滚动位置、焦点、展开的都不动
    morphHtml(view, html); LAST = html;
  }
  drawer(r, getKpi);
  if (FFOCUS) { const el = document.getElementById(FFOCUS); el?.focus({preventScroll: true}); if (el?.type === "search") el.selectionStart = el.selectionEnd = el.value.length; FFOCUS = null; }
  if (FSCROLL) { const el = document.getElementById(FSCROLL); FSCROLL = null; el?.scrollIntoView({block: "nearest"}); }      // 不用平滑滚动：预览回来再重画会把它打断
  if (r.kind === "pool" || r.kind === "colab") syncEntitySwitcherScroll();
  if (how === true && r.kind === "disk" && r.tab === "drive" && r.id) {
    const escId = typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(r.id) : String(r.id).replace(/["\\]/g, "\\$&");
    const target = view.querySelector?.(`[data-drive-pool="${escId}"]`);
    if (target) {
      target.scrollIntoView?.({block: "start"});
      target.classList?.remove("jump-hi");
      void target.offsetWidth;
      target.classList?.add("jump-hi");
      setTimeout(() => target.classList?.remove("jump-hi"), 950);
    }
  }
  tipCheck();
  fitPops();
  drawTimeline();
  if (r.kind === "home") {
    scheduleOverviewPreheat();
    const homeNeed = overviewMissingModules([
      ...(homeHostMode() === "card" ? ["ov-storage"] : []),
      ...(!homePrefs().hidden.includes("rec") ? ["ov-sched"] : []),
    ]);
    if (homeNeed.length) ensureOverviewModules(homeNeed, {silent: true}).then(() => { if (route().kind === "home") render(false); }, () => {});
  }
}
// 窄屏的底栏、多项目浮层与「更多」面板：开关面板只重画这三处
function drawNav(r = route(), nm = navModel(r)) {
  const m = document.getElementById("more"), open = MORE && !m.hidden;
  const tabHtml = tabbar(r, nm);
  if (tabHtml !== TAB_LAST) document.getElementById("tabbar").innerHTML = TAB_LAST = tabHtml;
  const pp = document.getElementById("projpop");
  if (pp) { const ph = projPop(r); pp.hidden = !ph; pp.innerHTML = ph; }
  m.hidden = !MORE;
  document.body.classList.toggle("more-open", MORE);
  if (MORE) { document.getElementById("morep").innerHTML = morePanel(r, nm); if (!open) document.getElementById("morep").focus({preventScroll: true}); }
}
// 统一收起窄屏专属弹层（#projpop 与 #more），并清理编辑态、body.more-open 与 aria-expanded（#1125）
function closeMobileNav() {
  if (!PROJ_POP && !MORE) return false;
  PROJ_POP = false; MORE = false; MORE_EDIT = false; MORE_ERR = "";
  if (THEME_POP?.variant === "more") themePopClose(false);
  drawNav();
  return true;
}
// 抽屉只有一个，开关时加减 class 做滑入滑出；内容按 key 重画，同一个抽屉重画时保留它的滚动位置
function renewLeave() { if (typeof RPICK !== "undefined") RPICK = null; }     // 离开续租抽屉：清掉勾选
function clearNewWizIfLeaving(nextDrw) {
  if (DKEY?.startsWith("new:") && (!nextDrw || nextDrw.k !== "new") && FWIZ?.kind === "open" && !FWIZ.sid) FWIZ = null;
}
function canOpenDrawer(r, getKpi = null) {
  if (!r.drw) return false;
  const k = r.drw.k;
  if (k === "colaboauth") return ME?.role === "admin";
  if (k === "colabedit") return colabPoolVisible(r.drw.id) || colabCanEdit(r.drw.id);
  if (k === "colabgrab" || k === "colabcu" || k === "colabdrive" || k === "colabevents") return colabPoolVisible(r.drw.id);
  if (k === "logtail") return logTailVisible(logTailNorm(Object.fromEntries(new URLSearchParams(r.drw.id))));
  if (k === "kpi") return canOpenKpiDrawer(r.drw.id, getKpi ? getKpi() : undefined);
  if (k === "proj" || k === "arch" || k === "newproj" || k === "homecust" || k === "ext" || k === "host" || k === "help") return true;
  if (k === "maint") return canOpenMaintenance(r.drw.id);
  if (k === "otherproj") return canUseFullScope();
  if (k === "announce") return canAnnounceManage();
  if (k === "shared") return !!ME?.admin && canOps();
  if (k === "pool") return LIVE && !!ME?.admin;
  if (k === "srv") return !LIVE || ME?.admin ? !!(D.fleet && !D.fleet.error) : !!(D.fleet && !D.fleet.error && srvById(r.drw.id));
  if (k === "disk") return !!(D.disk?.df || D.disk?.domains?.length) && (!LIVE || !!ME?.admin || (r.drw.id === ME?.fleet_person || r.drw.id === ME?.name || r.drw.id === "公共" || !!diskOf(r.drw.id)));
  if (k === "person") return (!LIVE || ME?.admin) && (!!(D.fleet && !D.fleet.error) || !!ME?.scopes.includes("admin"));
  if (k === "auto" || k === "recover" || k === "grab" || k === "renew" || k === "merge" || k === "new") return (!LIVE || ME?.admin) && !!(D.fleet && !D.fleet.error);
  return false;
}
function leaveDrawer(nextDrw, nextKey, {closing = false} = {}) {
  clearNewWizIfLeaving(nextDrw);
  // 切入尚未加载的抽屉或帮助抽屉前也须先清理敏感草稿（如 colaboauth 的 clientSecret/rawJson）
  if (DKEY === "colaboauth:" && nextDrw?.k !== "colaboauth" && typeof colabDriveOauthLeave === "function") colabDriveOauthLeave();
  if (!DKEY && closing) return;
  const k = DKEY || "";
  if (closing) {
    if (k.startsWith("person:") || k.startsWith("disk:")) { if (typeof FPED !== "undefined") FPED = null; FDK = {}; }
    if (k.startsWith("renew:")) renewLeave();
    if (k.startsWith("merge:") && typeof mergeLeave === "function") mergeLeave();
    if (k === "auto:" && typeof autoOpsLeave === "function") autoOpsLeave();
    if (k.startsWith("recover:") && typeof recoverLeave === "function") recoverLeave();
    if (k.startsWith("grab:") && typeof grabLeave === "function") grabLeave();
    if ((k.startsWith("ext:") || (typeof EXT !== "undefined" && EXT)) && typeof extLeave === "function") extLeave();
    if ((k.startsWith("pool:") || (typeof PM !== "undefined" && PM)) && typeof poolLeave === "function") poolLeave();
    if ((k.startsWith("colabedit:") || (typeof CED !== "undefined" && CED)) && typeof colabEditLeave === "function") colabEditLeave();
    if ((k.startsWith("colabgrab:") || (typeof CGRAB !== "undefined" && CGRAB)) && typeof colabGrabLeave === "function") colabGrabLeave();
    if ((k.startsWith("logtail:") || (typeof WLT !== "undefined" && WLT)) && typeof logTailLeave === "function") logTailLeave();
    if (k === "arch:" && typeof archLeave === "function") archLeave();
    if (k === "otherproj:" && typeof otherProjsLeave === "function") otherProjsLeave();
    if ((k.startsWith("maint:") || (typeof MAINT !== "undefined" && MAINT)) && typeof maintLeave === "function") maintLeave();
    if ((k === "announce:" || (typeof ANN_DRW !== "undefined" && ANN_DRW)) && typeof announceLeave === "function") announceLeave();
    return;
  }
  const nk = nextDrw?.k || "", nid = nextDrw?.id;
  if (k && k !== nextKey && (k.startsWith("person:") || k.startsWith("disk:"))) { FDK = {}; if (typeof FPED !== "undefined" && FPED && !FPED.isNew) FPED = null; }
  if (k.startsWith("renew:") && nk !== "renew") renewLeave();     // 切到别的抽屉也算离开续租
  if (k.startsWith("merge:") && nk !== "merge" && typeof mergeLeave === "function") mergeLeave();
  if (k === "auto:" && nk !== "auto" && typeof autoOpsLeave === "function") autoOpsLeave();
  const keepDraft = nk === "help" && DSTACK.length > 0;                // 从表单抽屉去看帮助时不丢草稿，点返回继续填写（#769）
  if (!keepDraft && k.startsWith("recover:") && (nk !== "recover" || k !== nextKey) && typeof recoverLeave === "function") recoverLeave();
  if (!keepDraft && k.startsWith("grab:") && nk !== "grab" && typeof grabLeave === "function") grabLeave();
  if (!keepDraft && typeof EXT !== "undefined" && EXT && (nk !== (EXT.team ? "shared" : "ext") || nid !== (EXT.origNew ? "" : EXT.id)) && typeof extLeave === "function") extLeave();
  if (!keepDraft && ((k.startsWith("pool:") && (nk !== "pool" || k !== nextKey)) || (typeof PM !== "undefined" && PM && nk !== "pool")) && typeof poolLeave === "function") poolLeave();
  if (!keepDraft && ((k.startsWith("colabedit:") && (nk !== "colabedit" || k !== nextKey)) || (typeof CED !== "undefined" && CED && nk !== "colabedit")) && typeof colabEditLeave === "function") colabEditLeave();
  if (!keepDraft && ((k.startsWith("colabgrab:") && (nk !== "colabgrab" || k !== nextKey)) || (typeof CGRAB !== "undefined" && CGRAB && nk !== "colabgrab")) && typeof colabGrabLeave === "function") colabGrabLeave();
  if (!keepDraft && ((k.startsWith("logtail:") && (nk !== "logtail" || k !== nextKey)) || (typeof WLT !== "undefined" && WLT && nk !== "logtail")) && typeof logTailLeave === "function") logTailLeave();
  if (!keepDraft && k === "arch:" && nk !== "arch" && typeof archLeave === "function") archLeave();
  if (!keepDraft && k === "otherproj:" && nk !== "otherproj" && typeof otherProjsLeave === "function") otherProjsLeave();
  if (((k.startsWith("maint:") && (nk !== "maint" || k !== nextKey)) || (typeof MAINT !== "undefined" && MAINT && (nk !== "maint" || MAINT.project !== nid))) && typeof maintLeave === "function") maintLeave();
  if (!keepDraft && (k === "announce:" || (typeof ANN_DRW !== "undefined" && ANN_DRW)) && nk !== "announce" && typeof announceLeave === "function") announceLeave();
}
function drawer(r, getKpi = null) {
  const el = document.getElementById("drw"), pane = document.getElementById("drwp");
  const drwNeed = overviewMissingModules(overviewModulesForDrawer(r.drw));
  if (r.drw && drwNeed.length) {
    const key = `loading:${r.drw.k}:${r.drw.id || ""}`;
    leaveDrawer(r.drw, key);
    pane.querySelector(".secret")?.remove();
    el.dataset.dk = r.drw.k;
    pane.innerHTML = DLAST = lazyWaitHtml(drwNeed, "keep");
    if (!DKEY) {
      void pane.offsetWidth;
      el.classList.add("on"); el.setAttribute("aria-hidden", "false"); document.documentElement.classList.add("drw-on");
      pane.focus({preventScroll: true}); hideTip(); helpTipClose();
    }
    DKEY = key;
    requestLazyMods(drwNeed, "keep", "drw:" + r.drw.k);
    return;
  }
  const d = canOpenDrawer(r, getKpi) ? r.drw : null;
  if (!d) {
    if (!DKEY) { leaveDrawer(null, null, {closing: true}); return; }
    const k = DKEY, prevSec = pane.dataset.section || "", back = pane.contains(document.activeElement) || document.activeElement === document.body;
    leaveDrawer(null, null, {closing: true});
    pane.querySelector(".secret")?.remove();
    DKEY = null; DLAST = ""; DSTACK = [];
    hideTip(); helpTipClose();
    delete el.dataset.dk;
    el.classList.remove("on"); el.setAttribute("aria-hidden", "true"); document.documentElement.classList.remove("drw-on");
    setTimeout(() => { if (!DKEY) { pane.innerHTML = ""; if (typeof helpPruneShadows === "function") helpPruneShadows(); } }, 320);
    const i = k.indexOf(":"), dk = k.slice(0, i), dhMap = {homecust: DH.homeCustom, colabedit: DH.colabEdit, colabgrab: DH.colabGrab, colabcu: DH.colabCu, colabdrive: DH.colabDrive, colabevents: DH.colabEvents, logtail: DH.logtail, maint: DH.maint};
    const rawId = k.slice(i + 1);
    const id = dk === "colabedit" && prevSec && rawId.endsWith(":" + prevSec) ? rawId.slice(0, -(prevSec.length + 1)) : rawId;
    const h = dk === "colabedit" && prevSec ? DH.colabEdit(id, prevSec) : (dhMap[dk] ? dhMap[dk](id) : (DH[dk] ? DH[dk](id) : "#/"));
    if (back) document.querySelector(`#view [data-drw="${CSS.escape(h)}"], #view [data-go="${CSS.escape(h)}"], #top [data-drw="${CSS.escape(h)}"]`)?.focus({preventScroll: true});    // 光标回到点开它的卡片（项目的「管理」在顶栏）
    return;
  }
  const key = d.k === "colabedit" && d.section ? `${d.k}:${d.id}:${d.section}` : d.k === "disk" ? `disk:${d.domain || ""}:${d.id}:${d.nodeId || ""}` : `${d.k}:${d.id}`;
  leaveDrawer(d, key);
  const html = d.k === "srv" ? srvDrawer(d.id) : d.k === "new" ? newDrawer(d.id) : d.k === "renew" ? renewDrawer(d.id) : d.k === "merge" ? mergeDrawer(d.id) : d.k === "auto" ? autoOpsDrawer() : d.k === "recover" ? recoverDrawer(d.id) : d.k === "grab" ? grabDrawer(d.id) : d.k === "proj" ? projDrawer(d.id) : d.k === "maint" ? maintDrawer(d.id)
    : d.k === "arch" ? archDrawer() : d.k === "otherproj" ? otherProjsDrawer() : d.k === "announce" ? announceDrawer() : d.k === "newproj" ? newProjectDrawer() : d.k === "homecust" ? homeCustomDrawer() : d.k === "kpi" ? homeKpiDrawer(d.id, getKpi ? getKpi() : undefined) : d.k === "colaboauth" ? colabDriveOauthDrawer() : d.k === "colabedit" ? colabEditDrawer(d.id, d.section) : d.k === "colabgrab" ? colabGrabDrawer(d.id) : d.k === "colabcu" ? colabCuDrawer(d.id) : d.k === "colabdrive" ? colabDriveDrawer(d.id) : d.k === "colabevents" ? colabEventsDrawer(d.id) : d.k === "logtail" ? logTailDrawer(d.id) : d.k === "shared" ? sharedDrawer(d.id) : d.k === "ext" ? extHostDrawer(d.id, d.mode) : d.k === "host" ? hostDrawer(d.id) : d.k === "pool" ? poolDrawer(d.id) : d.k === "disk" ? diskDrawer(d) : d.k === "help" ? helpDrawer(d.id) : directoryDrawer(d);
  el.dataset.dk = d.k;
  const section = d.section || "";
  const previous = pane.dataset.section;
  const oldLtPre = d.k === "logtail" ? (pane.querySelector?.("#logtail-pre") || document.getElementById?.("logtail-pre")) : null;
  const prevLtTop = oldLtPre ? oldLtPre.scrollTop : null;
  if (key !== DKEY || section !== previous) {           // 换了抽屉或抽屉里的选项卡：整块换，从顶上看
    const focus = key === DKEY && pane.contains(document.activeElement);
    pane.dataset.section = section;
    pane.innerHTML = DLAST = html;
    if (focus) pane.querySelector('.drawer-tabs [aria-current="page"]')?.focus({preventScroll: true});
  } else if (html !== DLAST) {                          // 同一个抽屉内容变了：只改变了的节点（#601），滚动位置留着
    morphHtml(pane, html); DLAST = html;
  }
  if (!DKEY) {
    void pane.offsetWidth;                                       // 先排一次版，滑入动画才有起点
    el.classList.add("on"); el.setAttribute("aria-hidden", "false"); document.documentElement.classList.add("drw-on");
    pane.focus({preventScroll: true}); hideTip(); helpTipClose();
  }
  if (d.k === "help" && typeof helpDrawerSync === "function") helpDrawerSync(pane);
  if (d.k === "logtail" && typeof logTailFillPre === "function" && WLT?.data?.text) {
    logTailFillPre(WLT.data.text, WLT.autoScroll !== false, pane, prevLtTop);
  }
  DKEY = key;
}
document.addEventListener("dragover", e => { if (typeof colabDriveOauthDrop === "function") colabDriveOauthDrop(e); });
document.addEventListener("drop", e => { if (typeof colabDriveOauthDrop === "function") colabDriveOauthDrop(e); });
document.addEventListener("selectionchange", () => { if (PENDING && !selecting()) render(false); });
document.addEventListener("focusout", e => {
  if (e.target?.dataset?.win && WED?.pid === e.target.dataset.win) {
    const pid = e.target.dataset.win, val = e.target.value;
    setTimeout(() => { if (WED?.pid === pid) schedWCommit(pid, val); }, 0);
  }
  if (e.target?.dataset?.plwin && typeof PM !== "undefined" && PM?.form?.editW?.user === e.target.dataset.plwin) {
    const u = e.target.dataset.plwin, val = e.target.value;
    setTimeout(() => { if (typeof PM !== "undefined" && PM?.form?.editW?.user === u) poolWCommit(u, val); }, 0);
  }
  if (e.target?.dataset?.pmwin && typeof PMW_EDIT !== "undefined" && PMW_EDIT?.pid === e.target.dataset.pid && PMW_EDIT?.user === e.target.dataset.pmwin) {
    const pid = e.target.dataset.pid, u = e.target.dataset.pmwin, val = e.target.value;
    setTimeout(() => { if (typeof PMW_EDIT !== "undefined" && PMW_EDIT?.pid === pid && PMW_EDIT?.user === u) poolMemWCommit(pid, u, val); }, 0);
  }
  if (e.target?.dataset?.cedwin && typeof CED !== "undefined" && CED?.form?.editW?.user === e.target.dataset.cedwin.toLowerCase()) {
    const u = e.target.dataset.cedwin, val = e.target.value;
    setTimeout(() => { if (typeof CED !== "undefined" && CED?.form?.editW?.user === u.toLowerCase()) colabWeightCommit(u, val); }, 0);
  }
  if (e.target?.dataset?.extwin && typeof EXT !== "undefined" && EXT?.form?.editW?.user === e.target.dataset.extwin) {
    const u = e.target.dataset.extwin, val = e.target.value;
    setTimeout(() => { if (typeof EXT !== "undefined" && EXT?.form?.editW?.user === u) extWCommit(u, val); }, 0);
  }
  setTimeout(() => { if (PENDING && !selecting()) render(false); });
});
document.addEventListener("change", e => {               // 批量续租的勾选、弹窗里的「可以中断」与借用表单、向导里的勾选与镜像、共享盘目录归属、保活守护的开关
  const t = e.target, d = t.dataset || {};
  if (t.classList?.contains("when-in")) return whenInput(t);      // 时刻的下拉：有的浏览器只发 change
  if ("cf" in d) return cfgInput(t, "change");                      // 项目配置表单：开关、取色选定、日期框
  if ("gd" in d) return gdSet({id: d.gd, on: t.checked});
  if ("acsw" in d && canOps()) { autoEnsureDraft(); ACFG.draft[d.acsw] = t.checked; return autoSyncSave(); }
  if ("gw" in d || "ge" in d || "grabCfg" in d) return grabInput(t, "change");
  if ("recp" in d) return recoverInput(t, "change");
  if ("pack" in d && POP) { POP.ack = t.checked; return render(false); }
  if ("wack" in d && FWIZ) { FWIZ.ack = t.checked; return render(false); }
  if (t.id === "fwgpus" && FWIZ) {
    FWIZ.gpus = t.value;
    if (/^\d+$/.test(t.value.trim()) && Number(t.value.trim()) >= 1) wizPreview();
    else render(false);
    return;
  }
  if ("bok" in d && POP) { POP.ok = t.checked; return render(false); }
  if ("baway" in d && POP) { POP.away = t.checked; return borrowSync(); }
  if ("blight" in d && POP) { POP.light = t.checked; return render(false); }
  if ("bfor" in d && POP?.sel) { t.checked ? POP.sel.add(d.bfor) : POP.sel.delete(d.bfor); return; }
  if ("owner" in d && POP?.k === "owner") { POP.owner = t.value; return; }
  if ("hmaintAct" in d && POP) { POP.hmAction = t.value; POP.err = null; return; }
  if ("achost" in d && POP?.k === "acc-hosts") { t.checked ? POP.sel.add(d.achost) : POP.sel.delete(d.achost); return; }
  if ("pushcat" in d) return pushCatToggle(d.pushcat, t.checked);
  if (d.pushdnd === "enabled") return pushDndToggle(t.checked);
  if (d.pushdnd === "start" || d.pushdnd === "end") return pushDndTime(d.pushdnd, t.value);
  if ("pushclear" in d && POP?.k === "acc-push") { pushDraft().clear = t.checked; ACC.err = null; return render(false); }
  if ("popField" in d && POP?.draft && (t.type === "radio" || t.tagName === "SELECT" || t.type === "checkbox")) {
    POP.draft[d.popField] = t.type === "checkbox" ? !!t.checked : t.value;
    if (d.popField === "toks") tokAdminOptSync(t.value);
    return;
  }
  if ("regto" in d && POP) { POP.to = d.regto; POP.err = null; return render(false); }   // 换到哪台
  if ("csmode" in d) return csAct("mode:" + t.value, d.p);                             // 项目可用算力：不限 / 指定范围
  if ("csel" in d) return csInput(t);                                                  // 项目可用算力：勾选主机或算力池
  if ("qnSel" in d || "qnDrive" in d) return qnInput(t);                               // 同盘联合清单选盘/选池
  if ("adopt" in d && typeof ADOPT !== "undefined" && ADOPT) { ADOPT.sel[d.adopt] = t.checked; return render(false); }    // 接上卡的勾选
  if ("extf" in d) return extInput(t, "change");
  if ("annf" in d) return announceInput(t, "change");
  if ("plf" in d) return poolInput(t, "change");
  if (d.maintf === "confirmed" && typeof maintInput === "function") return maintInput(t);
  if ("cedf" in d) return colabEditInput(t);
  if ("cedw" in d) return colabEditWeightInput(t, true);
  if ("cgrabf" in d) return colabGrabInput(t);
  if (d.ltAct === "autoscroll" && typeof WLT !== "undefined" && WLT) {
    WLT.autoScroll = !!t.checked;
    if (WLT.autoScroll) { const pre = document.getElementById("logtail-pre"); if (pre) pre.scrollTop = pre.scrollHeight; }
    return;
  }
  if (d.hcm === "vis" && d.id) return homeCustomAct("vis", {id: d.id, on: t.checked});
  if (d.hcm === "tl" || d.hcm === "task-list") return homeCustomAct(d.hcm, {on: t.checked});
  if ("avfile" in d) { const f = t.files?.[0]; t.value = ""; if (f) avatarPickFile(f); return; }
  if ("coauthFile" in d) { const f = t.files?.[0]; t.value = ""; if (f) colabDriveOauthPickFile(f); return; }
  if (d.msel || d.mack || "mfb" in d || "mfg" in d) return mergeInput(t, d);
  const sel = d.rsel, ack = d.rack;
  if (typeof RPICK === "undefined" || !RPICK || (!sel && !ack) || RPICK.busy) return;      // 提交中不改（同 renewDrawer 的 lock）
  const set = sel ? RPICK.sel : RPICK.ack, id = sel || ack;
  t.checked ? set.add(id) : set.delete(id);
  render(false);
});
let FDK = {};              // 人员抽屉里还没保存的共享盘提醒线（limit → 输入框里的字）
const FIN = {fwnew: ["W", "newp"], fwgpus: ["W", "gpus"], fpname: ["P", "name"], fpimg: ["P", "image"], fpcmd: ["P", "run_cmd"], fpnote: ["P", "note"],
             dklim: ["K", "limit"]};
const finOf = f => ({W: FWIZ, P: ["pdef", "pedit"].includes(POP?.k) ? POP.draft : (typeof FPED !== "undefined" ? FPED : null), K: FDK})[f[0]];     // 输入框的值记在哪个状态里
document.addEventListener("input", e => {               // 输入框的值先记下：重画后照样填回去
  if (e.target?.closest?.("#v2-mount-log")) return;
  const id = e.target.id, f = FIN[id], o = f && finOf(f);
  if (id === "arch-q" || "archq" in (e.target.dataset || {})) return archInput(e.target);
  if (id === "otherp-q" || "otherpq" in (e.target.dataset || {})) return otherProjsInput(e.target);
  if (e.target.dataset?.maintf === "reason" && typeof maintInput === "function") return maintInput(e.target);
  if (id === "dkclean-reason" && typeof STG_CLEAN_DRAFT !== "undefined" && STG_CLEAN_DRAFT) { STG_CLEAN_DRAFT.reason = e.target.value; }
  if (e.target.dataset?.stgQ) { STG_PUB_Q = e.target.value; return render("keep"); }
  if (e.target.dataset?.fmq) return filterMenuSearch(e.target);
  if (o) o[f[1]] = e.target.value;
  if ((id === "gdidle" || id === "gdwatch") && canOps()) { gdEnsureDraft(); GDDRAFT[id === "gdidle" ? "idle_min" : "watch_min"] = e.target.value; autoSyncSave(); }
  if (e.target.dataset?.acnum && canOps()) { autoEnsureDraft(); ACFG.draft[e.target.dataset.acnum] = e.target.value; autoSyncSave(); }
  if (e.target.dataset?.grabCfg || e.target.dataset?.gw || e.target.dataset?.ge) grabInput(e.target, "input");
  if (e.target.dataset?.recp) return recoverInput(e.target, "input");
  if (e.target.classList?.contains("when-in")) whenInput(e.target);
  if (e.target.dataset?.cf && e.target.type !== "checkbox") cfgInput(e.target, "input");
  if (e.target.dataset?.qnf) return qnInput(e.target);
  if (e.target.dataset?.regpar && POP?.k === "rpar") { POP[e.target.dataset.regpar] = e.target.value; POP.err = null; return; }
  if (e.target.dataset?.extf && e.target.type !== "checkbox") extInput(e.target, "input");
  if (e.target.dataset?.upickQ) userPickerSearch(e.target);
  if (e.target.dataset?.plf && e.target.type !== "checkbox") poolInput(e.target, "input");
  if (e.target.dataset?.annf && e.target.type !== "checkbox") announceInput(e.target, "input");
  if (e.target.dataset?.cedf && e.target.type !== "checkbox") colabEditInput(e.target);
  if (e.target.dataset?.cedwin && typeof CED !== "undefined" && CED?.form?.editW?.user === e.target.dataset.cedwin.toLowerCase()) colabEditWeightInput(e.target, false);
  if (e.target.dataset?.cgrabf) colabGrabInput(e.target);
  if (e.target.dataset?.colabGeIn) colabGuideEmailInput(e.target);
  if (e.target.dataset?.coauth) colabDriveOauthInput(e.target);
  if (e.target.dataset?.pushf && POP?.k === "acc-push") pushDraftInput(e.target);
  if (e.target.dataset?.popField && POP?.draft) {
    POP.draft[e.target.dataset.popField] = e.target.value;
    if (POP.k === "colab-inv-accept" || POP.k === "acc-gemail") { POP.touched = true; POP.err = null; }
  }
  if (e.target.dataset?.win && WED?.pid === e.target.dataset.win) WED.val = e.target.value;
  if (e.target.dataset?.plwin && typeof PM !== "undefined" && PM?.form?.editW?.user === e.target.dataset.plwin) PM.form.editW.val = e.target.value;
  if (e.target.dataset?.pmwin && typeof PMW_EDIT !== "undefined" && PMW_EDIT?.pid === e.target.dataset.pid && PMW_EDIT?.user === e.target.dataset.pmwin) PMW_EDIT.val = e.target.value;
  if (e.target.dataset?.extwin && typeof EXT !== "undefined" && EXT?.form?.editW?.user === e.target.dataset.extwin) EXT.form.editW.val = e.target.value;
  if (e.target.dataset?.extq) extSearchInput(e.target);
});

// 悬停提示的外壳在 common.js（tipBind）；这里只管小曲线的十字线（XH：正画着十字线的组）与嵌着的项目页
const frameTip = () => { const f = FRAME ? frameEl(FRAME) : null; if (f) sendFrame(f, {type: "hideTip"}); };   // 项目页同源：替它收起留下的提示
let XH = null, PH_XH = null;
const xhHide = () => {
  if (XH) { document.querySelectorAll("svg.spark .xh").forEach(l => l.setAttribute("visibility", "hidden")); XH = null; }
  if (PH_XH) {
    document.querySelectorAll("svg.ph-svg .ph-xh").forEach(l => l.setAttribute("visibility", "hidden"));
    document.querySelectorAll(".ph-plot .ph-dot").forEach(d => { /** @type {HTMLElement} */ (d).hidden = true; });
    PH_XH = null;
  }
};
tipBind({
  hover(e) {
    if (FRAME) frameTip();                         // 光标在本页：项目页（iframe）里留下的提示一定过时了
    const phSv = e.target.closest?.("svg.ph-svg"), pg = phSv && PHKG[phSv.dataset.phg];
    if (pg) {
      if (XH) xhHide();
      if (PH_XH && PH_XH !== phSv.dataset.phg) xhHide();
      const r = phSv.getBoundingClientRect();
      if (!(r.width > 0)) return;
      const frac = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
      const idx = pg.bar
        ? Math.min(pg.n - 1, Math.max(0, Math.floor(frac * pg.n)))
        : (pg.n > 1 ? Math.round(frac * (pg.n - 1)) : 0);
      const sx = pg.xOf(idx);
      const xl = phSv.querySelector(".ph-xh");
      if (xl) { xl.setAttribute("x1", sx); xl.setAttribute("x2", sx); xl.setAttribute("visibility", "visible"); }
      const dl = /** @type {HTMLElement | null} */ (phSv.parentElement?.querySelector?.(".ph-dot") || null);
      if (dl) {
        const yp = pg.yPct ? pg.yPct(idx) : null;
        if (yp != null) { dl.style.left = `${pg.xPct(idx)}%`; dl.style.top = `${yp}%`; dl.hidden = false; }
        else dl.hidden = true;
      }
      PH_XH = phSv.dataset.phg;
      return [pg.at(idx), phSv];
    }
    const sv = e.target.closest?.("svg.spark"), g = sv && SPKG[sv.dataset.grp];
    if (XH !== sv?.dataset.grp || PH_XH) xhHide();
    if (!g) return;
    const r = sv.getBoundingClientRect(), f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));     // 小曲线：同组一起画十字线
    for (const l of document.querySelectorAll(`svg.spark[data-grp="${CSS.escape(sv.dataset.grp)}"] .xh`)) {
      l.setAttribute("x1", 200 * f); l.setAttribute("x2", 200 * f); l.setAttribute("visibility", "visible");
    }
    XH = sv.dataset.grp;
    return [g.at(g.t0 + f * (g.t1 - g.t0)), sv];
  },
  hide: xhHide,
});
document.addEventListener("toggle", e => {
  if (e.target.matches?.("details.agal")) ST.set("agal", e.target.open);        // 主机页「给实验会话的提示」的开合（common.js 的 alertBox）
  if (e.target.matches?.("details[data-aorec]") && typeof AO_REC_OPEN !== "undefined") { if (AO_REC_OPEN !== e.target.open) { AO_REC_OPEN = e.target.open; render(false); } }
  if (e.target.matches?.("details[data-aofold]") && typeof AO_FOLDS !== "undefined") { const k = e.target.dataset.aofold; if (k) AO_FOLDS[k] = e.target.open; }
  if (e.target.matches?.("details[data-grabhist]")) { if (GRAB.histOpen !== e.target.open) { GRAB.histOpen = e.target.open; render(false); } }
  if (e.target.matches?.("details[data-grabcfgfold]")) GRAB.cfgOpen = e.target.open;
  if (e.target.id === "ann-adv" && typeof ANN_DRW !== "undefined" && ANN_DRW) ANN_DRW.form.advOpen = e.target.open;
  if (e.target.matches?.("details[data-gwadv]") && typeof GWIZ !== "undefined" && GWIZ) GWIZ.advOpen = e.target.open;
  if (e.target.matches?.("details[data-geadv]") && GRAB.edit) GRAB.edit.advOpen = e.target.open;
  if (e.target.matches?.("details.rk-more") && POP) POP.more = e.target.open;          // 弹窗里「细节」的开合（riskMore）
  if (e.target.matches?.("details[data-extadv]") && typeof EXT !== "undefined" && EXT) EXT.advOpen = e.target.open;  // 外部主机抽屉「高级选项」开合
  if (e.target.matches?.("details[data-extshare]") && typeof EXT !== "undefined" && EXT) EXT.shareOpen = e.target.open;  // 外部主机抽屉「归属与共享成员」开合
  if (e.target.matches?.("details[data-extkey]") && typeof EXT !== "undefined" && EXT) EXT.keyOpen = e.target.open;  // 外部主机抽屉「安装命令 / 公钥授权」开合
  if (e.target.matches?.("details[data-extagdl]") && typeof EXT !== "undefined" && EXT) EXT.agDlOpen = e.target.open;  // Agent 引导「未装 CLI 下载安装」开合
  if (e.target.matches?.("details[data-extagrun]") && typeof EXT !== "undefined" && EXT) EXT.agRunOpen = e.target.open;  // Agent 引导「前台运行」开合
  if (e.target.matches?.("details[data-extmanual]") && typeof EXT !== "undefined" && EXT) EXT.manualOpen = e.target.open;  // 接入主机抽屉「手动填写主机配置」开合
  if (e.target.matches?.("details[data-qn-fold]")) {
    const pid = e.target.dataset.qnFold;
    if (pid && typeof QN !== "undefined" && QN[pid]) QN[pid].open = e.target.open;
    return;
  }
  if (e.target.matches?.("details[data-rgfold]") && typeof RG_OPEN !== "undefined") {
    const k = e.target.dataset.rgfold;
    if (k) { if (e.target.open) RG_OPEN.add(k); else RG_OPEN.delete(k); }
    return;
  }
  if (e.target.matches?.("details[data-pfold]")) {
    const k = e.target.dataset.pfold;
    if (k) {
      if (k.startsWith("racks:")) { if (typeof poolRacksSetOpen === "function") poolRacksSetOpen(k.slice(6), e.target.open); }
      else if (typeof POOL_FOLDS !== "undefined") {
        if (e.target.open) POOL_FOLDS.add(k);
        else POOL_FOLDS.delete(k);
      }
    }
  }
  if (e.target.matches?.("details[data-plfold]") && typeof PM !== "undefined" && PM) {
    const k = e.target.dataset.plfold;
    if (k === "adv") PM.advOpen = e.target.open;
    else if (k === "fleet") PM.fleetOpen = e.target.open;
  }
  if (e.target.matches?.("details[data-cfadv]") && typeof CF_ADV_OPEN !== "undefined") {
    const pid = e.target.dataset.cfadv;
    if (pid) { if (e.target.open) CF_ADV_OPEN.add(pid); else CF_ADV_OPEN.delete(pid); }
  }
  if (e.target.matches?.("details[data-tokfold]")) ACC.tokOpen = e.target.open;               // 「安全与令牌」手动脚本令牌区开合
  if (e.target.matches?.("details.fold")) {
    const f = ST.get("cardOpen", {}), k = e.target.dataset.fold;
    if (!!f[k] === e.target.open) return;
    f[k] = e.target.open; ST.set("cardOpen", f);
    if (k.startsWith("rec:")) render(false);           // 记录卡只渲染打开的那一项
  }
}, true);
document.addEventListener("keydown", e => {
  // 仅跳过 Vue 接管的菜单键盘事件，保留岛内遗留 filterMenu（如 dkcleanrepl:*）的宿主方向键/回车/Esc 处理。
  const inVueLogMenu = e.target?.closest?.("#v2-mount-log") && (e.target.closest?.("[data-fmenu], [data-fmpop], [data-fmq], [data-rtriage], [data-pop-field]") || (e.key === "Escape" && document.querySelector("#v2-mount-log .pop")));
  const inVueDiskDomainMenu = e.target?.closest?.("#v2-mount-disk") && (e.target.closest?.('[data-fmenu="stg:domain"], [data-fmpop="stg:domain"], [data-fmq="stg:domain"]') || (e.key === "Escape" && document.querySelector('#v2-mount-disk [data-fmpop="stg:domain"]')));
  if (inVueLogMenu || inVueDiskDomainMenu) return;
  if (filterMenuKey(e, () => closePop())) return;
  if (e.key === "[" && !e.metaKey && !e.ctrlKey && !e.altKey && !e.target.closest?.("input,textarea,select,[contenteditable]")) {
    e.preventDefault(); return document.querySelector("[data-side]")?.click();
  }
  if (e.key === "Enter" && e.target?.id === "cbinv-ge") {
    const cf = e.target.closest?.("[data-cbinvf='accept']");
    if (cf && typeof colabInvAcceptSubmit === "function") {
      e.preventDefault();
      colabInvAcceptSubmit(cf.dataset.cpid, cf.dataset.iid);
      return;
    }
  }
  if (e.target?.dataset?.colabGeIn) {
    const k = e.target.dataset.colabGeIn;
    if (e.key === "Enter" && !e.isComposing && typeof colabGuideEmailSave === "function") {
      e.preventDefault();
      colabGuideEmailSave(k, e.target);
      return;
    }
    if (e.key === "Escape" && typeof colabPoolAct === "function") {
      e.preventDefault();
      colabPoolAct("ge-cancel", {geKey: k});
      return;
    }
  }
  if (e.target.dataset?.win) {
    if (e.key === "Enter") { e.preventDefault(); return schedWCommit(e.target.dataset.win, e.target.value); }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); return schedWCancel(); }
  }
  if (e.target.dataset?.plwin) {
    if (e.key === "Enter") { e.preventDefault(); return poolWCommit(e.target.dataset.plwin, e.target.value); }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); return poolWCancel(); }
  }
  if (e.target.dataset?.pmwin) {
    if (e.key === "Enter") { e.preventDefault(); return poolMemWCommit(e.target.dataset.pid, e.target.dataset.pmwin, e.target.value); }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); return poolMemWCancel(); }
  }
  if (e.target.dataset?.cedwin) {
    if (e.key === "Enter") { e.preventDefault(); return colabWeightCommit(e.target.dataset.cedwin, e.target.value); }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); return colabWeightCancel(); }
  }
  if (e.target.dataset?.extwin) {
    if (e.key === "Enter") { e.preventDefault(); return extWCommit(e.target.dataset.extwin, e.target.value); }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); return extWCancel(); }
  }
  if (e.key === "Enter" && !e.isComposing && (e.target.id === "gdidle" || e.target.id === "gdwatch")) { e.preventDefault(); return autoSave(); }
  if (e.key === "Enter" && !e.isComposing && e.target.dataset?.acnum) { e.preventDefault(); return autoSave(); }
  if (e.key === "Enter" && !e.isComposing && e.target.dataset?.grabCfg) { e.preventDefault(); return grabAct("cfg-save"); }
  if (e.key === "Enter" && !e.isComposing && e.target.dataset?.ge) { e.preventDefault(); return grabAct("edit-save"); }
  if (e.key === "Enter" && !e.isComposing && e.target.dataset?.recp === "wait_s") { e.preventDefault(); return recoverSave(); }
  if (e.key === "Enter" && ["schu", "schp"].includes(e.target.id) && POP) { e.preventDefault(); return schedAct({schu: "fgo", schp: "pgo"}[e.target.id], POP.id); }
  if (e.key === "Enter" && e.target.id === "dklim") { e.preventDefault(); return fopAct("dklim"); }
  if (e.key === "Enter" && e.target.id === "dkclean-reason" && typeof STG_CLEAN_DRAFT !== "undefined" && STG_CLEAN_DRAFT) { e.preventDefault(); return diskCleanupAct("mark", {dom: STG_CLEAN_DRAFT.dom, rel: STG_CLEAN_DRAFT.rel}); }
  if (e.key === "Escape" && HTIP) { e.preventDefault(); return helpTipClose(); }
  if (e.key === "Escape" && (POP?.k?.startsWith("menu:") || document.querySelector(".pop:not([data-stg-clean-pop])"))) { e.preventDefault(); closePop(); return; }     // 先关弹窗/菜单（有输入的也关），不连带关抽屉
  if (e.key === "Escape" && typeof STG_CLEAN_DRAFT !== "undefined" && STG_CLEAN_DRAFT && !STG_CLEAN_DRAFT.busy) { e.preventDefault(); STG_CLEAN_DRAFT = null; return render(false); }
  if (e.key === "Escape" && PROJ_POP) { e.preventDefault(); PROJ_POP = false; return drawNav(); }
  if (e.key === "Escape" && MORE) { e.preventDefault(); MORE = false; MORE_EDIT = false; MORE_ERR = ""; return drawNav(); }
  if (e.key === "Escape" && e.target.id === "arch-q" && e.target.value) { e.preventDefault(); return archAct("clear", {}); }
  if (e.key === "Enter" && e.target.id === "fwnew" && FWIZ) { e.preventDefault(); return fopAct("wiznew"); }
  if (e.key === "Enter" && e.target.id === "fwgpus" && FWIZ) { e.preventDefault(); return /^\d+$/.test(e.target.value.trim()) && Number(e.target.value.trim()) >= 1 ? wizPreview() : render(false); }
  if (e.key === "Enter" && !e.isComposing && (POP?.k === "adopt" || POP?.k === "register") && e.target.dataset?.popField) { e.preventDefault(); return fopAct(POP.k === "register" ? "register-go" : "adopt-go", {ids: [POP.id]}); }
  if (e.key === "Enter" && FIN[e.target.id]?.[0] === "P" && finOf(FIN[e.target.id])) {
    e.preventDefault(); return fopAct(["pedit", "pdef"].includes(POP?.k) ? "person-pop-save" : "psave");
  }
  if (DKEY && !e.metaKey && !e.ctrlKey && !e.altKey) {         // 抽屉开着：Esc 关（在输入框里先退出输入框），← → 上一个、下一个
    const inp = e.target.closest?.("input,textarea,select,[contenteditable]");
    if (e.key === "Escape") { e.preventDefault(); return inp ? e.target.blur() : closeDrw(); }
    if (!inp && (e.key === "ArrowLeft" || e.key === "ArrowRight")) { e.preventDefault(); return stepDrw(e.key === "ArrowLeft" ? -1 : 1); }
  }
  if (e.key === "Escape" && !e.metaKey && !e.ctrlKey && !e.altKey && TL_FOCUS.locked && !typingEl(e.target)) {
    e.preventDefault();
    return tlClearFocus();
  }
  if (e.key === "Escape" && !e.metaKey && !e.ctrlKey && !e.altKey && typeof STG_TM_SEL !== "undefined" && STG_TM_SEL && !typingEl(e.target)) {
    e.preventDefault();
    STG_TM_SEL = "";
    return render("keep");
  }
  if ((e.key === "Enter" || e.key === " ") && e.target.matches?.("[tabindex][data-go],[tabindex][data-job],[tabindex][data-drw],[tabindex][data-hjump],[data-sec],[tabindex][data-pfold],[tabindex][data-drive-exp],[tabindex][data-tm-sel],[tabindex][data-tm-zoom],[tabindex][data-tm-more]")) { e.preventDefault(); e.target.click(); }
});
document.addEventListener("click", e => {
  if (POP_LOCK) setTimeout(() => popTapUnlock(0), 0);    // 点击已命中：本轮事件链结束后立即解除底栏/--kb 锁定并重新量位（#750）
  const fromBar = !!e.target.closest?.("#side, #tabbar, #more, #projpop");
  const ovRetry = e.target.closest?.("[data-ov-retry]");
  if (ovRetry) {
    e.preventDefault();
    const names = (ovRetry.dataset.ovRetry || "").split(",").filter(Boolean);
    const how = ovRetry.dataset.ovHow === "1" ? true : ovRetry.dataset.ovHow === "keep" ? "keep" : false;
    retryOverviewLazyModules(names).then(() => render(how), () => render(false));
    return render(false);
  }
  const hb = e.target.closest?.("[data-help]");
  if (hb) { e.preventDefault(); e.stopPropagation(); return withLazyMods(["ov-help"], () => helpTipToggle(hb)); }
  if (e.target.closest?.("[data-help-close]")) { e.preventDefault(); return helpTipClose(); }
  const hgo = e.target.closest?.("[data-help-go]");
  if (hgo) { if (hgo.dataset?.helpDeep) HELP_AUTO_DEEP = hgo.dataset.helpDeep; helpTipClose(); if (POP) closePop(false); }
  else if (HTIP && !e.target.closest?.("#htip")) helpTipClose();
  const hrt = e.target.closest?.("[data-help-deep-retry]");
  if (hrt) { e.preventDefault(); return helpDeepLoad(hrt.closest?.("details.help-deep"), {retry: true}); }
  if (!e.target.closest?.(".popw")) closePop(false);     // 点弹窗外面：等于取消（里面有输入的不关）
  if (e.target.closest?.("[data-now]")) return collectNow();
  const tz = e.target.closest?.("#tlbox [data-tz], #tlbar [data-tl], #tlbar [data-tz], #tlkey [data-tlkey], #tlkey [data-tz]");
  if (tz) return tlClick(tz);
  if (e.target.closest?.("[data-tlidle]")) { ST.set("tlIdle", !ST.get("tlIdle", true)); if (POP?.k === "menu:home-tasks-disp") popClose(); return render(false); }
  const tp = e.target.closest?.("[data-tlpool]");
  if (tp) { TL_POOL = tp.dataset.tlpool || ""; render(false); if (PENDING) drawTimeline(); return; }
  const tf = e.target.closest?.("[data-tl-far-mode]");
  if (tf) { TL_FAR = tf.dataset.tlFarMode === "detail" ? "detail" : "agg"; drawTimeline(); return; }
  const tlf = e.target.closest?.("#tllegend [data-tlf], [data-tlf]");
  if (tlf) return tlToggleFocus(tlf.dataset.tlf || "");
  if (TL_FOCUS.locked && !e.target.closest?.("#tllegend, #tlbar, #tlctl, #tlkey, .popw, #htip, [data-tlidle], [data-tlpool], [data-tl-far-mode], [data-hact]")) {
    tlClearFocus();
  }
  const phTab = e.target.closest?.("[data-ph-tab]");
  if (phTab) return poolHistAct("tab", phTab.dataset.pid, phTab.dataset.phTab);
  const phRng = e.target.closest?.("[data-ph-range]");
  if (phRng) return poolHistAct("range", phRng.dataset.pid, phRng.dataset.phRange);
  const phMet = e.target.closest?.("[data-ph-metric]");
  if (phMet) return poolHistAct("metric", phMet.dataset.pid, phMet.dataset.phMetric);
  const phFoc = e.target.closest?.("[data-ph-focus]");
  if (phFoc) return poolHistAct("focus", phFoc.dataset.pid, phFoc.dataset.phFocus);
  const phRetry = e.target.closest?.("[data-ph-retry]");
  if (phRetry) return poolHistAct("retry", phRetry.dataset.pid, "1");
  const pgf = e.target.closest?.("[data-pool-gf]");
  if (pgf) return poolSetGpuFilter(pgf.dataset.pid, pgf.dataset.poolGf || "");
  const pqf = e.target.closest?.("[data-pqf]");
  if (pqf) return poolQueueFilterSet(pqf.dataset.pid, pqf.dataset.pqf || "all");
  const chTab = e.target.closest?.("[data-ch-tab]");
  if (chTab) return colabHistAct("tab", chTab.dataset.cpid, chTab.dataset.chTab);
  const chRng = e.target.closest?.("[data-ch-range]");
  if (chRng) return colabHistAct("range", chRng.dataset.cpid, chRng.dataset.chRange);
  const chMet = e.target.closest?.("[data-ch-metric]");
  if (chMet) return colabHistAct("metric", chMet.dataset.cpid, chMet.dataset.chMetric);
  const chFoc = e.target.closest?.("[data-ch-focus]");
  if (chFoc) return colabHistAct("focus", chFoc.dataset.cpid, chFoc.dataset.chFocus);
  const chRetry = e.target.closest?.("[data-ch-retry]");
  if (chRetry) return colabHistAct("retry", chRetry.dataset.cpid, "1");
  const ltOpen = e.target.closest?.("[data-logtail]");
  if (ltOpen) {
    e.preventDefault();
    e.stopPropagation();
    const q = logTailFromEl(ltOpen);
    if (q) nav(logTailOpenHash(q));
    return;
  }
  const ltActEl = e.target.closest?.("[data-lt-act]");
  if (ltActEl && WLT) {
    const act = ltActEl.dataset.ltAct;
    if (act === "refresh") { logTailRefreshWork(); return; }
    if (act === "copy" && WLT.data?.text) {
      copyText(WLT.data.text).then(ok => { if (ok) flashTip(e, t("common.app_copied_log"), ltActEl); });
      return;
    }
  }
  const cpAct = e.target.closest?.("[data-cp-act]");
  if (cpAct && !cpAct.disabled) { e.preventDefault(); e.stopPropagation(); return withLazyMods(["ov-colab"], () => colabPoolAct(cpAct.dataset.cpAct, cpAct.dataset)); }
  const cedAct = e.target.closest?.("[data-ced]");
  if (cedAct && !cedAct.disabled) { e.preventDefault(); return colabEditAct(cedAct.dataset.ced, cedAct.dataset); }
  const cgrAct = e.target.closest?.("[data-cgrab]");
  if (cgrAct && !cgrAct.disabled) {
    if (cgrAct.type !== "checkbox") e.preventDefault();
    return colabGrabAct(cgrAct.dataset.cgrab, cgrAct.dataset.tid, cgrAct.dataset.cpYes);
  }
  // 仅拦截可点 div 标题行的 tbl: 折叠开关；<details data-pfold> 交浏览器原生 <summary> 与 toggle 监听器处理，绝不吞掉展开内容区内的 [data-go]/[data-drw]/按钮点击
  const pf = e.target.closest?.("[data-pfold]");
  if (pf && !e.target.closest?.("a, button[data-help]")) {
    const v = pf.dataset.pfold || "";
    if (v.startsWith("tbl:")) {
      poolFold(pf.dataset.fscope, v.slice(4));
      return render("keep");
    }
  }
  if (LP_FIRED && e.target.closest?.("#tabbar")) { LP_FIRED = false; e.preventDefault(); return; }
  const tb = e.target.closest?.("[data-tb]");
  if (tb) { e.preventDefault(); if (!tb.disabled) tabbarEditAct(tb.dataset.tb, tb.dataset.id); return; }
  const tbp = e.target.closest?.("[data-tbproj]");
  if (tbp) {
    e.preventDefault();
    if (tbp.dataset.tbproj === "close") { PROJ_POP = false; return drawNav(); }
    const ps = ownProjects();
    if (ps.length === 1) { closeMobileNav(); return nav(`#/p/${encodeURIComponent(ps[0].id)}`, true); }
    MORE = false; MORE_EDIT = false; MORE_ERR = ""; PROJ_POP = !PROJ_POP; return drawNav();
  }
  if (PROJ_POP && e.target.closest?.("#projpop a")) { PROJ_POP = false; drawNav(); }
  if (e.target.closest?.("[data-more]")) { e.preventDefault(); PROJ_POP = false; MORE = !MORE; if (!MORE) { MORE_EDIT = false; MORE_ERR = ""; if (THEME_POP?.variant === "more") themePopClose(false); } return drawNav(); }      // 窄屏底栏的「更多」
  if (MORE && e.target.closest?.("#tabbar a, #more a")) { MORE = false; MORE_EDIT = false; MORE_ERR = ""; drawNav(); }                  // 点了一项：收起面板（同一页不触发换页，这里先收）
  if (PROJ_POP && !e.target.closest?.("#projpop, [data-tbproj]")) { PROJ_POP = false; drawNav(); }
  if (e.target.closest?.("[data-dback]")) { dStackPrune(); const h = DSTACK.pop(); return h ? nav(h, false, {back: true}) : closeDrw(); }
  if (e.target.closest?.("[data-dclose]")) return closeDrw();
  const wq = e.target.closest?.("[data-when]");
  if (wq) { if (POP) { whenTap(wq.dataset); render(false); } return; }     // 时刻的小签
  const hmp = e.target.closest?.("[data-hmaint-pop]");
  if (hmp && !hmp.disabled) {
    const k = hmp.dataset.hmaintPop, hid = hmp.dataset.hid;
    const extra = k === "hm-sched" ? {...whenInit(null), hmDur: 5, hmAction: "manual"} : {hmAction: "manual"};
    popToggle(k, hid, extra);
    return render(false);
  }
  const hmd = e.target.closest?.("[data-hmaint-dur]");
  if (hmd && POP) { POP.hmDur = Number(hmd.dataset.hmaintDur) || 5; POP.err = null; return render(false); }
  const hmg = e.target.closest?.("[data-hmaint-go]");
  if (hmg && !hmg.disabled) return hostMaintAct(hmg.dataset.hid, hmg.dataset.hmaintGo);
  if (e.target.closest?.("#v2-mount-log") && e.target.closest?.("[data-fmenu], [data-fmopt], [data-rtriage], [data-rtst], [data-rexp]")) return;
  const fmb = e.target.closest?.("[data-fmenu]");
  if (fmb) {
    if (fmb.disabled) return;
    const key = fmb.dataset.fmenu;
    const wasOpen = popIs("menu:fm:" + key, "");
    popToggle("menu:fm:" + key, "", {route: location.hash, trigger: fmb.id || filterMenuDomId(key)});
    render("keep");
    if (!wasOpen) filterMenuFocusOpen(key);
    return;
  }
  const fmo = e.target.closest?.("[data-fmopt]");
  if (fmo) {
    if (fmo.disabled) return;
    const key = fmo.dataset.fmopt || "", val = fmo.dataset.fmval ?? "";
    const trig = POP?.trigger || filterMenuDomId(key);
    popClose();
    if (key.startsWith("qn:grp:")) {
      FFOCUS = trig;
      return qnAct("grp:" + val, key.slice(7));
    }
    if (key.startsWith("qn:drive:")) {
      FFOCUS = trig;
      return qnAct("drive:" + val, key.slice(9));
    }
    if (key === "ann:scope") {
      FFOCUS = trig;
      return announceAct("scope", {v: val});
    }
    if (key === "ext:weight_pool") {
      FFOCUS = trig;
      return extSegAct("weight_pool", val);
    }
    if (key === "ext:shared_host") {
      FFOCUS = trig;
      return extSegAct("shared_host", val);
    }
    if (key === "pool:share_group") {
      FFOCUS = trig;
      return poolAct("share_pick", {v: val});
    }
    if (key === "stg:domain") {
      FFOCUS = trig;
      diskSelectDomain(val);
      return render("keep");
    }
    if (key.startsWith("dkcleanrepl:")) {
      FFOCUS = trig;
      if (STG_CLEAN_DRAFT) STG_CLEAN_DRAFT.replacement = val;
      return render("keep");
    }
    if (key === "merge:person" || key === "merge:group") {
      FFOCUS = trig;
      return mergeMenuSelect(key, val);
    }
    if (key.startsWith("rec:")) {
      FFOCUS = trig;
      return recoverMenuSelect(key, val);
    }
    if (key.startsWith("dkown:")) {
      FFOCUS = trig;
      return diskSet({dir: key.slice(6), owner: val || null});
    }
    if (key === "maint:queue" && typeof maintSelectQueue === "function") {
      FFOCUS = trig;
      return maintSelectQueue(val);
    }
    if (key === "maint:job" && typeof maintSelectJob === "function") {
      FFOCUS = trig;
      return maintSelectJob(val);
    }
    if (key.startsWith("poolgf:")) {
      FFOCUS = trig;
      return poolSetGpuFilter(key.slice(7), val);
    }
    FFOCUS = trig;
    return render("keep");
  }
  const dks = e.target.closest?.("[data-dksort]");
  if (dks) {
    const col = dks.dataset.dksort;
    if (col) {
      DK_SORT = DK_SORT.col === col ? {col, dir: -DK_SORT.dir} : {col, dir: -1};
      return render("keep");
    }
  }
  const dkm = e.target.closest?.("[data-dkmanage]");
  if (dkm) { FDK.manage = !FDK.manage; return render("keep"); }
  const stgDom = e.target.closest?.("button[data-stg-domain]");
  if (stgDom) { diskSelectDomain(stgDom.dataset.stgDomain); return render("keep"); }
  const stgPf = e.target.closest?.("button[data-stg-pfilter]");
  if (stgPf) { STG_PUB_FILTER = stgPf.dataset.stgPfilter || "all"; return render("keep"); }
  const stgPexp = e.target.closest?.("button[data-stg-pexp]");
  if (stgPexp) {
    const cat = stgPexp.dataset.stgPexp || "";
    if (cat in STG_PUB_EXP) STG_PUB_EXP[cat] = !STG_PUB_EXP[cat];
    return render("keep");
  }
  const stgTd = e.target.closest?.("button[data-stg-tdepth]");
  if (stgTd) {
    STG_TM_DEPTH = diskTreeDepthNorm(stgTd.dataset.stgTdepth);
    if (LIVE && D.disk) {
      const domId = diskActiveDomainId(D.disk);
      const curZoom = STG_TM_ZOOM.length ? STG_TM_ZOOM[STG_TM_ZOOM.length - 1].node_id : "";
      ensureDiskTree(domId, curZoom, STG_TM_DEPTH);
    }
    return render("keep");
  }
  const stgTm = e.target.closest?.("button[data-stg-tmode]");
  if (stgTm) { STG_TM_MODE = stgTm.dataset.stgTmode || "owner"; return render("keep"); }
  const stgTv = e.target.closest?.("button[data-stg-tview]");
  if (stgTv) {
    const v = stgTv.dataset.stgTview;
    STG_TM_VIEW = v === "map" || v === "table" ? v : "split";
    return render("keep");
  }
  const stgCl = e.target.closest?.("[data-stg-clean]");
  if (stgCl) { return diskCleanupAct(stgCl.dataset.stgClean, stgCl.dataset); }
  const stgMore = e.target.closest?.("[data-stg-more]");
  if (stgMore && !stgMore.disabled) {
    const domId = stgMore.dataset.dom || diskActiveDomainId(D.disk);
    if (stgMore.dataset.stgMore === "pub") return loadDiskPublic(domId, {append: true});
    if (stgMore.dataset.stgMore === "tree") return loadDiskTree(domId, stgMore.dataset.nid || "", {depth: STG_TM_DEPTH, append: true});
    return;
  }
  const stgRetry = e.target.closest?.("[data-stg-retry]");
  if (stgRetry) {
    const domId = stgRetry.dataset.dom || diskActiveDomainId(D.disk);
    if (stgRetry.dataset.stgRetry === "pub") return loadDiskPublic(domId, {force: true});
    if (stgRetry.dataset.stgRetry === "tree") return loadDiskTree(domId, stgRetry.dataset.nid || "", {depth: STG_TM_DEPTH, force: true});
    if (stgRetry.dataset.stgRetry === "detail") {
      diskInvalidateLiveCaches(domId);
      return loadDiskDetail(domId);
    }
    return;
  }
  const tmCrumb = e.target.closest?.("button[data-tm-crumb]");
  if (tmCrumb) {
    const dep = Number(tmCrumb.dataset.tmCrumb);
    STG_TM_ZOOM = dep < 0 ? [] : STG_TM_ZOOM.slice(0, dep + 1);
    STG_TM_SEL = "";
    STG_TM_HI = "";
    if (LIVE && D.disk) ensureDiskTree(diskActiveDomainId(D.disk), STG_TM_ZOOM.length ? STG_TM_ZOOM[STG_TM_ZOOM.length - 1].node_id : "", STG_TM_DEPTH);
    return render("keep");
  }
  const tmTgl = e.target.closest?.("[data-tm-toggle]");
  if (tmTgl) {
    e.stopPropagation();
    const nid = tmTgl.dataset.tmToggle || "";
    const domId = tmTgl.dataset.dom || diskActiveDomainId(D.disk);
    diskToggleTreeNode(nid, domId);
    return render("keep");
  }
  const tmZoom = e.target.closest?.("[data-tm-zoom]");
  if (tmZoom) {
    e.stopPropagation();
    const nid = tmZoom.dataset.tmZoom || "";
    const domId = tmZoom.dataset.dom || diskActiveDomainId(D.disk);
    diskZoomToNode(nid, tmZoom.dataset.tmName || nid, tmZoom.dataset.tmKind || "", domId, tmZoom.dataset.tmOwn || "");
    return render("keep");
  }
  const tmMore = e.target.closest?.("[data-tm-more]");
  if (tmMore) {
    const ancs = (tmMore.dataset.tmAnc || "").split(",").filter(Boolean);
    for (const a of ancs) STG_TM_OPEN.add(a);
    if (STG_TM_VIEW === "map") STG_TM_VIEW = "split";
    return render("keep");
  }
  const tmSel = e.target.closest?.("[data-tm-sel]");
  if (tmSel && !e.target.closest("a, button, input, .popw, [data-tm-zoom], [data-tm-toggle]")) {
    const nid = tmSel.dataset.tmSel || "";
    const hasSub = tmSel.dataset.tmHas === "1";
    const domId = tmSel.dataset.dom || diskActiveDomainId(D.disk);
    const ancestors = (tmSel.dataset.tmAnc || "").split(",").filter(Boolean);
    const fromRow = !!tmSel.dataset.tmRow;
    if (fromRow && STG_TM_SEL === nid && hasSub) {
      diskToggleTreeNode(nid, domId);
    } else {
      diskSelectTreeNode(nid, domId, {ancestors, hasSub});
    }
    render("keep");
    if (!fromRow && nid && typeof document.querySelector === "function") {
      const escN = typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(nid) : nid.replace(/["\\]/g, "\\$&");
      document.querySelector(`[data-tm-row="${escN}"]`)?.scrollIntoView?.({block: "nearest", behavior: "smooth"});
    }
    return;
  }
  const dre = e.target.closest?.("[data-drive-exp]");
  if (dre && !e.target.closest("a, button, input, .popw") && !selecting()) {
    const k = dre.dataset.driveExp;
    if (k) { driveDirToggle(k); return render("keep"); }
  }
  const rts = e.target.closest?.("[data-rtst]");
  if (rts && POP?.k === "rtriage" && POP.draft) { POP.draft.status = rts.dataset.rtst; return render("keep"); }
  const rtr = e.target.closest?.("[data-rtriage]");
  if (rtr) { if (!rtr.disabled) reportTriageAct(rtr.dataset.rtriage, rtr.dataset.rid); return; }
  const rx = e.target.closest?.("[data-rexp]");
  if (rx) { const k = rx.dataset.rexp; REXP.has(k) ? REXP.delete(k) : REXP.add(k); return render("keep"); }     // 合并的记录：展开、收起
  const rf = e.target.closest?.("[data-rf]");
  if (rf && !rf.closest?.("#v2-mount-log")) return nav(logHref({host: rf.dataset.rf}));   // 宿主渲染的服务器小签（含记录页上打开的抽屉）：跳去记录页看它的
  const rto = e.target.closest?.("[data-rto]");
  if (rto && !rto.closest?.("#v2-mount-log")) return nav(logHref({cat: "notify", to: rto.dataset.rto}));   // 宿主渲染的推送目标小签
  const dn = e.target.closest?.("[data-dnav]");
  if (dn) return stepDrw(+dn.dataset.dnav);
  const rt = e.target.closest?.("[data-rtab]");
  if (rt) {                                      // 记录卡标题里的一项：展开它；已展开的再点收起
    e.preventDefault();
    const k = rt.dataset.rkey, f = ST.get("cardOpen", {}), tabs = ST.get("recTab", {}), on = rt.classList.contains("on");
    f["rec:" + k] = !on; tabs[k] = rt.dataset.rtab; ST.set("cardOpen", f); ST.set("recTab", tabs);
    return render(false);
  }
  const rb = e.target.closest?.("[data-renew]");
  if (rb && LANOFF()) return noNet(e, rb);
  if (rb) { if (rb.disabled) return; rb.disabled = true; POP = null; return withLazyMods(["ov-sched", "ov-fleetops"], () => renewAct(rb.dataset.renew, rb.dataset.host, rb.dataset.t)); }
  if (e.target.closest?.("[data-side]")) {
    document.body.classList.toggle("mini"); ST.set("mini", document.body.classList.contains("mini")); hideTip();
    render(false);
    if (THEME_POP?.variant === "side") themePopPlace();
    return;
  }
  const sec = e.target.closest?.("[data-sec]");
  if (sec && !document.body.classList.contains("mini")) {
    const f = ST.get("fold", {}); f[sec.dataset.sec] = !f[sec.dataset.sec]; ST.set("fold", f); sec.classList.toggle("fold"); sec.setAttribute("aria-expanded", !f[sec.dataset.sec]); return;
  }
  if (e.target.closest?.("[data-acsave]")) return autoSave();
  if (e.target.closest?.("[data-acreset]")) return autoReset();
  const cp = e.target.closest?.("[data-copy]");
  if (cp) {                                      // 复制连接命令 / 上手指令（复用 common.js copyText 唯一实现）
    const orig = cp.dataset.copyLabel || cp.textContent;
    cp.dataset.copyLabel = orig;
    copyText(cp.dataset.copy).then(ok => {
      if (ok) { cp.textContent = t("common.copied"); setTimeout(() => { cp.textContent = orig; }, 1500); }
    });
    return;
  }
  const phd = e.target.closest?.("[data-personal-hint-dismiss]");
  if (phd) {
    dismissPersonalHostHint();
    phd.closest?.("[data-personal-host-hint]")?.remove?.();
    render(false);
    return;
  }
  const wp = e.target.closest?.("[data-wp]");
  if (wp && FWIZ) { FWIZ = {...FWIZ, person: wp.dataset.wp, err: null}; wizPreview(); return; }
  const ws = e.target.closest?.("[data-ws]");
  if (ws && FWIZ && !ws.disabled) {
    const next = {...FWIZ, spec: ws.dataset.ws, err: null};
    if (next.kind === "open") {
      const specs = (next.pv?.specs?.length ? next.pv.specs : poolSpecs(next.pool)) || [];
      const sp = specs.find(s => s.specificationId === ws.dataset.ws);
      const lim = Number(sp?.specificationAmount) || 0;
      if (lim > 0 && Number(next.gpus) > lim) next.gpus = lim;
    }
    FWIZ = next; wizPreview(); return;
  }
  const wg = e.target.closest?.("[data-wg]");
  if (wg && FWIZ && !wg.disabled) { FWIZ = {...FWIZ, gpus: Number(wg.dataset.wg), err: null}; wizPreview(); return; }
  const ac = e.target.closest?.("[data-acc]");
  if (ac) { if (!ac.disabled && !ACC.busy) accAct(ac.dataset.acc, ac.dataset); return; }
  const sc = e.target.closest?.("[data-sch]");
  if (sc) { if (!sc.disabled) withLazyMods(["ov-sched", "ov-fleet"], () => schedAct(sc.dataset.sch, sc.dataset.p)); return; }
  const sg = e.target.closest?.("[data-sch-grp]");
  if (sg && (sg.tagName === "BUTTON" || (!e.target.closest("a, button, input, .popw, .wcap") && !selecting()))) {
    withLazyMods(["ov-sched"], () => schedGrpToggle(sg.dataset.schGrp));
    return;
  }
  const ov = e.target.closest?.("[data-ovr]");
  if (ov) { if (!ov.disabled) withLazyMods(["ov-sched", "ov-fleet"], () => ovrUndoAct(ov.dataset.ovr, ov.dataset)); return; }
  const wc = e.target.closest?.("[data-wclean]");
  if (wc) { if (!wc.disabled) withLazyMods(["ov-storage"], () => wcleanAct(wc.dataset.wclean, wc.dataset)); return; }
  const wst = e.target.closest?.("button[data-wstart]");
  if (wst) { if (!wst.disabled) withLazyMods(["ov-storage"], () => startWorkerAct(wst.dataset.wstart)); return; }
  const ep = e.target.closest?.("[data-ephstop]");
  if (ep) { if (!ep.disabled) withLazyMods(["ov-storage"], () => ephStopAct(ep.dataset.ephstop, ep.dataset)); return; }
  const ec = e.target.closest?.("[data-ephclean]");
  if (ec) { e.stopPropagation(); if (!ec.disabled) withLazyMods(["ov-storage"], () => ephCleanAct(ec.dataset.ephclean, ec.dataset)); return; }
  const pj = e.target.closest?.("[data-pj]");
  if (pj) { if (!pj.disabled) pjAct(pj.dataset.pj, pj.dataset.p); return; }
  const arch = e.target.closest?.("[data-arch]");
  if (arch) { if (!arch.disabled) archAct(arch.dataset.arch, arch.dataset); return; }
  const othp = e.target.closest?.("[data-otherp]");
  if (othp) { if (!othp.disabled) otherProjsAct(othp.dataset.otherp, othp.dataset); return; }
  const mnt = e.target.closest?.("[data-maint]");
  if (mnt) { if (!mnt.disabled) maintAct(mnt.dataset.maint); return; }
  const vsc = e.target.closest?.("[data-vscope]");
  if (vsc) { if (!vsc.disabled) setViewScope(vsc.dataset.vscope); return; }
  const annTpl = e.target.closest?.("[data-ann-tpl]");
  if (annTpl) { if (!annTpl.disabled) announceApplyTemplate(annTpl.dataset.annTpl); return; }
  const annAct = e.target.closest?.("[data-ann-act]");
  if (annAct) { if (!annAct.disabled) announceAct(annAct.dataset.annAct, annAct.dataset); return; }
  const cfb = e.target.closest?.("[data-cfb]");
  if (cfb) { if (!cfb.disabled) cfgAct(cfb.dataset.cfb, cfb.dataset.p); return; }
  const cfs = e.target.closest?.("button[data-cfsel]");
  if (cfs) { if (!cfs.disabled) cfgSelChange(cfs); return; }
  const rgb = e.target.closest?.("[data-reg]");
  if (rgb && LANOFF() && rgb.dataset.reg !== "mv" && rgb.dataset.reg !== "rm") return noNet(e, rgb);
  if (rgb) { if (!rgb.disabled) regAct(rgb.dataset.reg, rgb.dataset); return; }
  const csb = e.target.closest?.("[data-cs]");
  if (csb) { if (!csb.disabled) csAct(csb.dataset.cs, csb.dataset.p); return; }
  const qnb = e.target.closest?.("[data-qn-act]");
  if (qnb) { if (!qnb.disabled) qnAct(qnb.dataset.qnAct, qnb.dataset.p); return; }
  const exb = e.target.closest?.("[data-ext]");
  if (exb) { if (!exb.disabled) extAct(exb.dataset.ext, exb.dataset); return; }
  const swk = e.target.closest?.("[data-swk]");
  if (swk) { if (!swk.disabled) standaloneWkAct(swk.dataset.swk, swk.dataset.id); return; }
  const pk = e.target.closest?.("button[data-pushkind]");
  if (pk && POP?.k === "acc-push") { POP.kind = pk.dataset.pushkind; ACC.err = null; return render(false); }
  const pif = e.target.closest?.("button[data-pushinfo]");
  if (pif && !pif.disabled) return pushInfoToggle(pif.dataset.pushinfo === "1");
  const pes = e.target.closest?.("button[data-pushesc]");
  if (pes && !pes.disabled) return pushEscalateToggle(pes.dataset.pushesc === "1");
  const upk = e.target.closest?.("button[data-upick]");
  if (upk && !upk.disabled) { userPickerToggle(upk.dataset.upick, upk.dataset.u, upk.dataset.upickMode); return; }
  const upa = e.target.closest?.("[data-upick-act]");
  if (upa && !upa.disabled) { userPickerAct(upa.dataset.upickAct, upa.dataset.upickKey); return; }
  const es = e.target.closest?.("button[data-extseg]");
  if (es && EXT && !es.disabled) { extSegAct(es.dataset.extseg, es.dataset.val); return; }
  const ps = e.target.closest?.("button[data-pop-seg]");
  if (ps && POP?.draft && !ps.disabled) { POP.draft[ps.dataset.popSeg] = ps.dataset.val; return render(false); }
  if (e.target.closest?.("[data-alexp]")) { AL_EXP = !AL_EXP; return render(false); }
  const ackNw = e.target.closest?.("[data-ack-nw]");
  if (ackNw) { if (!ackNw.disabled) ackNoWorkClick(ackNw); return; }
  const hpin = e.target.closest?.("button[data-hpin]");
  if (hpin) { e.preventDefault(); e.stopPropagation(); return toggleHomePin(hpin.dataset.hpin, hpin.dataset.pinId); }
  const hcm = e.target.closest?.("button[data-hcm]");
  if (hcm && !hcm.disabled) return homeCustomAct(hcm.dataset.hcm, hcm.dataset);
  const ha = e.target.closest?.("[data-hact]");
  if (ha) {
    const act = ha.dataset.hact;
    if (act === "tl-toggle" || act === "tasklist-toggle") {
      const isTl = act === "tl-toggle";
      (isTl ? setHomeTlOpen : setHomeTaskListOpen)(!(isTl ? homeTlOpen() : homeTaskListOpen()));
      if (POP?.k === "menu:home-tasks-disp") popClose();
      return render(false);
    }
    if (act === "host-mode") {
      const v = ha.dataset.v === "card" ? "card" : "compact";
      if (homeHostMode() === v) return;
      setHomeHostMode(v);
      return render(false);
    }
    if (act === "hosts-more") { HOME_HOSTS_ALL = !HOME_HOSTS_ALL; return render(false); }
    if (act === "svc-show") return homeCustomAct("vis", {id: "svc", on: true});
    if (act === "reset-prefs") return homeCustomAct("reset", {});
    return;
  }
  const hj = e.target.closest?.("[data-hjump]");
  const hjIn = hj ? e.target.closest("a, button, input, .popw") : null;
  if (hj && (!hjIn || hjIn === hj || !hj.contains(hjIn)) && !selecting()) {
    const jumpId = hj.dataset.hjump || "";
    if (route().drw) closeDrw();
    if (jumpId.startsWith("hmod-")) {
      const modId = jumpId.slice(5);
      if (HOME_MOD_IDS.includes(modId)) {
        const curP = homePrefs();
        if (curP.hidden.includes(modId) || (modId === "tasks" && !curP.tlOpen && !curP.taskListOpen)) {
          homeCustomAct("vis", {id: modId, on: true});
        }
      }
    }
    if (V2_ACTIVE?.kind === "home" && route().kind === "home") {
      PENDING_HJUMP = jumpId;
      Promise.resolve().then(() => Promise.resolve()).then(() => {
        if (PENDING_HJUMP === jumpId) { PENDING_HJUMP = ""; applyHomeJump(jumpId); }
      });
      return;
    }
    applyHomeJump(jumpId);
    return;
  }
  const tko = e.target.closest?.("[data-tkopen]");
  if (tko) { const f = ST.get("cardOpen", {}), k = "tk:" + tko.dataset.tkopen; f[k] = !f[k]; ST.set("cardOpen", f); return render(false); }   // 总览任务卡折起的行（#605）
  const pqm = e.target.closest?.("[data-pqmore]");
  if (pqm) {
    const pqId = pqm.dataset.pqmore || "";
    if (pqId.startsWith("colab:")) withLazyMods(["ov-colab"], () => loadColabQueueMore(pqId, {foldKey: pqm.dataset.pqkey || ""}));
    else withLazyMods(["ov-sched"], () => loadPoolQueueMore(pqId, {foldKey: pqm.dataset.pqkey || ""}));
    return;
  }   // 共有池与 Colab 池等待表按需分页加载更多（#1253/#1646）
  const plb = e.target.closest?.("[data-pl]");
  if (plb) { if (!plb.disabled) poolAct(plb.dataset.pl, plb.dataset); return; }
  const pmwb = e.target.closest?.("[data-pmw]");
  if (pmwb) { if (!pmwb.disabled) poolMemWAct(pmwb.dataset.pmw, pmwb.dataset); return; }
  const dm = e.target.closest?.("[data-dem]");
  if (dm && LANOFF() && dm.dataset.dem === "go") return noNet(e, dm);
  if (dm) { if (!dm.disabled) fleetDemoteAct(dm.dataset.dem, dm.dataset); return; }
  const fm = e.target.closest?.("[data-fman]");
  if (fm && LANOFF() && fm.dataset.fman === "go") return noNet(e, fm);
  if (fm) { if (!fm.disabled) manageAct(fm.dataset.fman, fm.dataset); return; }
  const fo = e.target.closest?.("[data-fop]");
  if (fo && LANOFF() && NONET.has(fo.dataset.fop)) { if (fo.type === "submit") e.preventDefault(); return noNet(e, fo); }
  if (fo) {
    if (fo.disabled) return;
    const d = fo.dataset, body = d.id || d.kind || d.pool || d.name || d.place ? {ids: d.id ? [d.id] : undefined, kind: d.kind, pool: d.pool, name: d.name, place: d.place} : undefined;
    fo.disabled = true; withLazyMods(["ov-fleetops", "ov-fleet"], () => fopAct(d.fop, body)); return;
  }
  const mgr = e.target.closest?.("[data-mgrp]");
  if (mgr && !mgr.disabled) { mergeSelectGroupKey(mgr.dataset.mgrp); return; }
  const gr = e.target.closest?.("[data-grab]");
  if (gr && LANOFF() && ["wiz-submit", "cfg-save", "edit-save", "pause", "resume", "cancel", "reconcile", "resolve", "pause-all", "resume-all", "refresh"].includes(gr.dataset.grab)) {
    return noNet(e, gr);
  }
  if (gr) { if (!gr.disabled) grabAct(gr.dataset.grab, gr.dataset); return; }
  const rcp = e.target.closest?.("[data-recp]");
  if (rcp && LANOFF() && rcp.dataset.recp === "save") return noNet(e, rcp);
  if (rcp) { if (!rcp.disabled) recoverAct(rcp.dataset.recp, rcp.dataset); return; }
  const pb = e.target.closest?.("[data-probe]");
  if (pb && LANOFF()) return noNet(e, pb);
  if (pb) { if (!pb.disabled && !PROBING) probeNow(pb.dataset.probe); return; }
  const pm = e.target.closest?.("[data-popmenu]");
  if (pm) {
    if (pm.disabled) return;
    const k = "menu:" + pm.dataset.popmenu, id = pm.dataset.id || "";
    withLazyMods(["ov-fleet"], () => { popToggle(k, id, {route: location.hash, trigger: pm.id || ""}); render(false); });
    return;
  }
  const dw = e.target.closest?.("[data-drw]");
  if (dw && (!e.target.closest?.(".pop") || dw.closest?.(".pop-menu"))) {       // 卡片、服务器行、人名与动作菜单项：打开详情抽屉
    const inner = e.target.closest("button,a,input,label,summary");
    if ((!inner || inner === dw || !dw.contains(inner)) && !selecting()) {
      if (dw.closest?.(".pop-menu")) popClose();
      e.preventDefault();
      return nav(dw.dataset.drw, fromBar);
    }
  }
  const fr = e.target.closest?.("[data-frange]");
  if (fr) { FRANGE = +fr.dataset.frange; ST.set("frange", FRANGE); render(false); return; }
  const rg = e.target.closest?.("[data-range]");
  if (rg) { RANGE = +rg.dataset.range; ST.set("range", RANGE); render(false); return; }
  const jr = e.target.closest?.("tr[data-job]");
  if (jr && !e.target.closest("a, button") && !selecting()) {
    const k = jr.dataset.job;
    OPEN.has(k) ? OPEN.delete(k) : OPEN.add(k);
    ST.set("open", [...OPEN].slice(-20)); render(false); return;
  }
  const go = e.target.closest?.("tr[data-go], .rr[data-go], .hc-main[data-go], .hc[data-go], .hrow-main[data-go], .prow[data-go], .kpi[data-go], .prc[data-go]");
  if (go && !e.target.closest("a, button, input, .popw") && !selecting()) return nav(go.dataset.go);
  const a = e.target.closest?.('a[href^="#/"]');          // 页内链接都经 nav；⌘、Ctrl、Shift 点照常在新标签页、新窗口打开
  if (a && !e.defaultPrevented && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey) {
    if (a.closest?.(".pop-menu")) popClose();
    const href = a.getAttribute("href");
    e.preventDefault(); nav(href, fromBar, {push: Boolean(a.dataset?.entSw) && href !== location.hash});
  }
});
// 手机端 .pop 输入聚焦时按下弹窗内按钮：mousedown 阻止提前抢焦，pointerdown 起短时锁定底栏与 --kb，确保第一下 click 不因位移被吞（#750）
document.addEventListener("mousedown", e => {
  if (isPopTapAct(e.target)) e.preventDefault();
});
// 手机端长按底栏任意项（500ms）直接打开「更多」并进入底栏编辑态
let LP_T = 0, LP_X = 0, LP_Y = 0, LP_FIRED = false;
const lpClear = () => { if (LP_T) { clearTimeout(LP_T); LP_T = 0; } };
document.addEventListener("pointerdown", e => {
  if (isPopTapAct(e.target)) popTapLock();
  const tb = e.target.closest?.("#tabbar .tb");
  if (!tb || (e.button != null && e.button !== 0)) return;
  lpClear(); LP_FIRED = false; LP_X = e.clientX || 0; LP_Y = e.clientY || 0;
  LP_T = setTimeout(() => { LP_T = 0; LP_FIRED = true; tabbarEditAct("edit"); }, 500);
});
document.addEventListener("pointermove", e => {
  if (LP_T && (Math.abs((e.clientX || 0) - LP_X) > 10 || Math.abs((e.clientY || 0) - LP_Y) > 10)) lpClear();
});
document.addEventListener("pointerup", () => { lpClear(); popTapUnlock(350); });
document.addEventListener("pointercancel", () => { lpClear(); popTapUnlock(350); });
document.addEventListener("error", e => {
  const img = e.target;
  if (!img || img.tagName !== "IMG" || !img.classList?.contains("av-img")) return;
  const p = img.parentElement;
  if (!p) return;
  p.classList.remove("has-av");
  img.replaceWith(document.createTextNode(img.dataset.avfb || "?"));
}, true);
document.addEventListener("submit", e => {                // 账号表单：回车提交、口令管理认得出来，都改走 postJSON
  const f = e.target.closest?.("[data-accf]");
  if (!f) return;
  e.preventDefault();
  if (!ACC.busy) accAct(f.dataset.accf);
});

const BLANK_COLAB = {balance: null, rate: null, active: null, updated: null, expire_at: null, subscription: null, last_ended_at: null, drive: null};
// 将快照里的 D.my_colab 同步回 ME.colab / ACC.me.colab（#364、#468）：my_colab 消失时同步清空缓存防残留旧日期
function syncColabFromSnap() {
  if (!ME) return;
  const nextC = D.my_colab || BLANK_COLAB;
  if (JSON.stringify(ME.colab ?? null) !== JSON.stringify(nextC)) {
    ME = {...ME, colab: nextC};
    if (ACC.me) ACC.me = {...ACC.me, colab: nextC};
  }
}
// 将快照里的 D.avatars 同步回本人 ME.avatar_v / ACC.me.avatar_v（#458）：多标签页或换设备更新/清除头像后，轮询即自动生效
function syncAvatarFromSnap() {
  if (!ME) return;
  const uk = _ciKey(D.avatars?.users, ME.name);
  const nextV = (uk && D.avatars.users[uk]) || null;
  if ((ME.avatar_v || null) !== nextV) {
    ME = {...ME, avatar_v: nextV};
    if (ACC.me) ACC.me = {...ACC.me, avatar_v: nextV};
  }
}
let overviewReads = 0, overviewSeq = 0, overviewApplied = 0, grabPollPending = false, overviewForceRender = false;
// 乐观更新后抬高水位并清 ETag，防在途旧 poll 回包把刚移出的项目刷回
function invalidateOverviewPoll() {
  overviewSeq = overviewApplied = Math.max(overviewSeq, overviewApplied) + 1;
  etagClear("overview.json");
  etagClear("overview:default");
  etagClear("overview:all");
}
async function poll(signal, grabOnly = false) {
  if (TL.d && !signal) return;                            // 拖动期间跳过定时刷新，立即采集仍取回新数据
  const seq = ++overviewSeq, reqScope = viewScope();
  const gen = D.generated, was = OFFLINE, me = ME, archived = JSON.stringify(D.archived), projects = JSON.stringify(D.projects);
  const myColab = JSON.stringify(D.my_colab ?? null), colabPools = JSON.stringify(D.colab_pools ?? null), avatars = JSON.stringify(D.avatars ?? null);
  const colabInvCnt = typeof D.colab_invitation_count === "number" ? D.colab_invitation_count : null;
  const repSum = JSON.stringify(D.reports_summary ?? null);
  const annSnap = JSON.stringify([D.announcements ?? null, D.announcements_all ?? null]);
  const occMetaSnap = JSON.stringify(D.occ_meta ?? null);
  const drawerProgress = typeof colabDrawerProgress === "function" ? colabDrawerProgress() : "";
  let unchanged = false;
  const deadline = grabOnly ? grabReadDeadline() : null;
  if (deadline) {
    signal = deadline.signal;
    grabPollPending = true;
  }
  overviewReads++;
  try {
    const etagKey = reqScope === "all" ? "overview:all" : "overview.json";
    const res = await etagFetch(withScope("overview.json", reqScope), etagKey, {signal}, () => seq >= overviewApplied && reqScope === viewScope());
    if (res.stale || seq < overviewApplied || reqScope !== viewScope()) return;
    overviewApplied = seq;
    OFFLINE = pollNet(null);
    if (res.notModified) {
      unchanged = true;
    } else {
      D = res.body;
      const a = D.access;                                 // 普通用户的授权与概览由同一次请求取得
      if (ME && (ME.admin ? !!a : !a)) { destroyAllFrames({keepView: false}); return location.reload(); }   // 角色变了，先销毁全部 iframe 再重载
      if (ME && a) {
        const pools = a.pools || [];
        if (JSON.stringify(ME.own) !== JSON.stringify(a.own) || JSON.stringify(ME.hosts) !== JSON.stringify(a.hosts)
            || JSON.stringify(ME.pools || []) !== JSON.stringify(pools)) {
          ME = {...ME, own: a.own, hosts: a.hosts, pools, pool_member: pools.length > 0};
          if (ACC.me) ACC.me = {...ACC.me, own: a.own, hosts: a.hosts, pools, pool_member: pools.length > 0};
          pruneProjectFrames();
          const cur = route();
          if (cur.kind === "p" && !a.own.includes(cur.id)) return nav("#/");
        }
      }
      syncFrameOwner();
      pruneProjectFrames();
      if (typeof colabPruneAccess === "function") colabPruneAccess();
      syncColabFromSnap();
      syncAvatarFromSnap();
      if (typeof FKEEP !== "undefined" && FKEEP) { if (D.generated < FKEEP.t) D.fleet = FKEEP.fleet; else FKEEP = null; }
    }
  } catch (e) { if (signal?.aborted || seq < overviewApplied) return; OFFLINE = pollNet(e, poll); }
  finally {
    deadline?.clear();
    overviewReads--;
    if (grabOnly) grabPollPending = false;
  }
  if (typeof CGRAB !== "undefined" && CGRAB && !OFFLINE && typeof colabDrawerProgress === "function" && drawerProgress !== colabDrawerProgress()) colabGrabLoad(CGRAB.pid, true);
  if (!grabOnly) {
    if (typeof mePushRefreshIfDue === "function") mePushRefreshIfDue();
    if (typeof grabPollIfDue === "function") grabPollIfDue();
    if (typeof recoverClockSync === "function") recoverClockSync();
  }
  if (unchanged) {
    if (OFFLINE !== was || PENDING) render(false);
    return;
  }
  const wantForceRender = overviewForceRender;
  overviewForceRender = false;
  const nextInvCnt = typeof D.colab_invitation_count === "number" ? D.colab_invitation_count : null;
  const invChanged = nextInvCnt !== colabInvCnt;
  if (typeof colabSyncInvitationsFromSnap === "function") colabSyncInvitationsFromSnap(colabInvCnt);
  const annChanged = JSON.stringify([D.announcements ?? null, D.announcements_all ?? null]) !== annSnap;
  const occMetaChanged = JSON.stringify(D.occ_meta ?? null) !== occMetaSnap;
  if (wantForceRender || D.generated !== gen || JSON.stringify(D.archived) !== archived || JSON.stringify(D.projects) !== projects || JSON.stringify(D.my_colab ?? null) !== myColab || JSON.stringify(D.colab_pools ?? null) !== colabPools || invChanged || JSON.stringify(D.avatars ?? null) !== avatars || JSON.stringify(D.reports_summary ?? null) !== repSum || annChanged || occMetaChanged || OFFLINE !== was || ME !== me || PENDING) render(false);     // PENDING：上一次被挡住没画（选区放久了也照画，见 editing）
}
async function ackNoWorkClick(btn) {
  const pid = btn?.dataset?.pid || "", key = btn?.dataset?.key || "";
  if (!pid || !key || btn.disabled) return;
  btn.disabled = true;
  ACK_NW_ERR = "";
  try {
    await ackNoWorkRequest(pid, key);
    for (const p of D.projects || []) {
      if (p.id !== pid) continue;
      const items = Array.isArray(p.alert_items) ? p.alert_items : [];
      const msgs = Array.isArray(p.alert_msgs) ? p.alert_msgs : [];
      const idx = items.findIndex((it, i) => it && it.key === key && msgs[i] === it.msg);
      if (idx >= 0) {
        p.alert_items = items.filter((_, i) => i !== idx);
        p.alert_msgs = msgs.filter((_, i) => i !== idx);
        p.alerts = Math.max(0, (p.alerts || 0) - 1);
      } else {
        p.alert_items = items.filter(it => !(it && it.key === key));
      }
    }
    etagClear("overview.json");
    etagClear("overview:default");
    etagClear("overview:all");
    render(false);
    poll();
  } catch (e) {
    btn.disabled = false;
    ACK_NW_ERR = e?.message || String(e);
    render(false);
  }
}
// fresh：刚改了配置或状态（保活守护、共享盘归属、预备续租），跳过两次立即采集的最短间隔，免得拿回改之前的快照
async function collectNow(fresh, targetPid) {
  // targetPid 指定目标项目（如配置保存后切走了页面），只定向唤醒目标项目采集，绝不误采当前显示的项目
  const pid = targetPid === undefined ? FRAME : targetPid;
  const f = pid && canWrite(pid) ? frameEl(pid) : null;
  if (f && !f._destroying) {
    sendFrame(f, {type: "collect", fresh});
  }
  if (!canWrite()) {
    if (pid && !frameWin(pid)?.collectNow && canWrite(pid)) {
      postJSON(`p/${encodeURIComponent(pid)}/collect?async=1${fresh ? "&fresh=1" : ""}`, {}, {retry: true}).catch(() => {});
    }
    if (fresh) await poll();
    return;
  }
  return triggerAsyncCollect(fresh, () => render(false), signal => {
    TIMELINE_STORE.error.fullGen = null; TIMELINE_STORE.error.planGen = null; if (typeof DISK_DET !== "undefined" && DISK_DET) DISK_DET.errGen = null;
    for (const v of Object.values(POOL_Q_MORE)) { v.err = null; v.syncErrGen = null; }
    for (const v of Object.values(HSER)) v.errGen = null;
    if (typeof PSER !== "undefined" && PSER) for (const v of Object.values(PSER)) v.errGen = null;
    if (typeof colabTimelineResetErrs === "function") colabTimelineResetErrs();
    return poll(signal);
  });
}
announceBind(() => { if (setTop(topbar(route()))) tipCheck(); });
langBind((pref, eff, opts) => {
  SIDE_LAST = ""; TAB_LAST = ""; TOP_LAST = ""; LAST = "";
  FRAME_SNAP.clear();
  if (typeof helpTipClose === "function") helpTipClose();
  const wantReload = !!(opts?.reload && LIVE);
  for (const f of frameNodes()) {
    sendFrame(f, {type: "sync", lang: {pref, eff}, ...(wantReload ? {reload: true} : {})});
  }
  if (wantReload) {
    invalidateOverviewPoll();
    overviewForceRender = true;
    if (typeof RECS !== "undefined" && RECS) {
      for (const k of Object.keys(RECS)) { delete RECS[k]; etagClear("recs:" + k); }
    }
    if (typeof ETAGS !== "undefined" && ETAGS) {
      for (const k of Object.keys(ETAGS)) {
        if (k.startsWith("log:") || k.startsWith("logc:")) delete ETAGS[k];
      }
    }
    if (V2_ACTIVE?.handle.onLangChange) V2_ACTIVE.handle.onLangChange(eff, true);
    poll();
  } else if (V2_ACTIVE?.handle.onLangChange) {
    V2_ACTIVE.handle.onLangChange(eff, false);
  }
  render(false);
  if (typeof helpRefreshMountedIntros === "function") helpRefreshMountedIntros(eff);
});
if (history.state?.bg) BG = parsePage(history.state.bg);
RHASH = location.hash; render(true);
if (LIVE && (fops().op?.active || D.fleet?.ops?.op?.active)) withLazyMods(["ov-fleetops", "ov-fleet"], () => pollOps());                                  // 平台操作途中刷新了页面：接着看进度
// 补读在途时跳过重叠的定时概览请求，保留用户操作后的主动刷新。
if (LIVE) {
  visPoll(() => { if (!grabPollPending) poll(); }, 15000);
  if (canUseFullScope()) {
    requestAnimationFrame(() => otherProjsNeed());
    setInterval(() => { if (!document.hidden && canUseFullScope()) otherProjsNeed(); }, 30000);
  }
}
else setTimeout(() => location.reload(), 60000);
let LAST_VP = homeViewportKind();
window.addEventListener("resize", () => {
  if (HTIP) helpTipPlace();
  syncTopHeight(); frameFit(); tlResize();
  if (typeof colabTimelineResize === "function") colabTimelineResize();
  const vp = homeViewportKind();
  if (vp !== LAST_VP) {
    LAST_VP = vp;
    if (vp === "d") closeMobileNav();
    if (route().kind === "home") render(false);
  }
});     // 时间线随窗口宽度每帧跟着画（#650）；跨过窄屏断点时项目页 iframe 定不定高、移动端专属弹层收口与总览端形态默认折叠跟着变（#660、#789、#1125）
document.addEventListener("scroll", e => { if (HTIP && e.target?.id !== "htip" && !e.target?.closest?.("#htip")) helpTipClose(); }, true);
document.addEventListener("toggle", e => {
  if (e.target?.matches?.("details.help-deep") && typeof helpDeepOnToggle === "function") helpDeepOnToggle(e.target);
  const cf = e.target?.dataset?.cfold;
  if (cf) {
    const f = ST.get("cardOpen", {});
    const nextOpen = !!e.target.open;
    if (!!f[cf] === nextOpen) return;
    f[cf] = nextOpen;
    ST.set("cardOpen", f);
  }
  if (e.target?.dataset?.cedfold === "adv" && typeof CED !== "undefined" && CED) CED.advOpen = !!e.target.open;
  if (e.target?.dataset?.cedfold === "cu_guard" && typeof CED !== "undefined" && CED) CED.cuGuardOpen = !!e.target.open;
}, true);
// 算力池多卡任务同组卡槽悬停联动高亮（#889，仅精确指针桌面端启用）
let HI_GRP = "";
function setSlotGroupHi(grp) {
  if (grp === HI_GRP) return;
  if (HI_GRP) document.querySelectorAll(`.pslot.grp-hi`).forEach(el => el.classList.remove("grp-hi"));
  HI_GRP = grp || "";
  if (HI_GRP) {
    const escGrp = typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(HI_GRP) : HI_GRP.replace(/["\\]/g, "\\$&");
    document.querySelectorAll(`.pslot[data-jgrp="${escGrp}"]`).forEach(el => el.classList.add("grp-hi"));
  }
}
if (typeof matchMedia === "function" && matchMedia("(hover: hover) and (pointer: fine)").matches) {
  document.addEventListener("pointerover", e => {
    if (e.pointerType === "touch") return;
    const slot = e.target?.closest?.(".pslot[data-jgrp]");
    setSlotGroupHi(slot ? slot.dataset.jgrp : "");
    const tmEl = e.target?.closest?.("[data-tm-hl]");
    setTmHi(tmEl ? tmEl.dataset.tmHl : "");
  });
  document.addEventListener("pointerout", e => {
    if (e.pointerType === "touch") return;
    if (HI_GRP) {
      const to = e.relatedTarget?.closest?.(".pslot[data-jgrp]");
      if (!to || to.dataset.jgrp !== HI_GRP) setSlotGroupHi("");
    }
    if (typeof STG_TM_HI !== "undefined" && STG_TM_HI) {
      const toTm = e.relatedTarget?.closest?.("[data-tm-hl]");
      if (!toTm || toTm.dataset.tmHl !== STG_TM_HI) setTmHi("");
    }
  });
}
function setTmHi(key) {
  if (typeof STG_TM_HI === "undefined") return;
  if (key === STG_TM_HI) return;
  if (STG_TM_HI) document.querySelectorAll?.(`[data-tm-hl].is-hl`).forEach(el => el.classList.remove("is-hl"));
  STG_TM_HI = key || "";
  if (STG_TM_HI) {
    const escK = typeof CSS !== "undefined" && typeof CSS.escape === "function" ? CSS.escape(STG_TM_HI) : STG_TM_HI.replace(/["\\]/g, "\\$&");
    document.querySelectorAll?.(`[data-tm-hl="${escK}"]`).forEach(el => el.classList.add("is-hl"));
  }
}
document.addEventListener("dblclick", e => {
  const el = e.target?.closest?.(".tm-canvas [data-tm-sel][data-tm-has='1']");
  if (!el || e.target.closest?.("[data-tm-zoom]")) return;
  const nid = el.dataset.tmSel || "";
  const domId = el.dataset.dom || diskActiveDomainId(D.disk);
  diskZoomToNode(nid, el.dataset.tmName || nid, el.dataset.tmKind || "", domId, el.dataset.tmOwn || "");
  render("keep");
});
let vvF = 0; const vvFit = () => { if (!vvF) vvF = requestAnimationFrame(() => { vvF = 0; fitPops(); }); };    // 软键盘弹出、收起：贴底的弹窗跟着让（scroll 很密，一帧量一次）
window.visualViewport?.addEventListener("resize", vvFit);
window.visualViewport?.addEventListener("scroll", vvFit);
window.addEventListener("pagehide", () => {
  if (POP?.k?.startsWith("menu:fm:")) { popClose(); render("keep"); }
  else FMENU_VP = filterMenuViewportBind(FMENU_VP, false, () => {});
});
window.addEventListener("beforeunload", () => { FMENU_VP = filterMenuViewportBind(FMENU_VP, false, () => {}); });
