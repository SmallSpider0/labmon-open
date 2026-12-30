// 「计划项 / 运行中」两栏是否切全宽上下堆叠（#758）：单侧无内容、在跑任务 ≥ 8、或可见计划项 ≤ 2 且在跑 ≥ 4 时上下排布，避免不等高留白与半宽拥挤
function colsStack(doneList = null) {
  if (!D.groups.length || !D.lanes.length) return true;
  const runN = D.jobs.filter(j => !j.dep_ref && j.status === "running").length;
  if (runN >= 8) return true;
  const {old, done} = doneList || groupsDoneList();
  const visG = D.groups.filter(g => !old(g)).length + (done.length ? (SS.get("gdone", false) ? done.length : 1) : 0);
  return visG <= 2 && runN >= 4;
}
const EMBED = (() => { try { return window.top !== window.self; } catch (e) { return true; } })();
// 分区直接沿用原来的根节点，顶栏还可能带告警与会话提示。只缓存每区上次写入的 HTML。
const sections = new Map();
// 渲染计算前分区失效缓存（P2-05）：键未变时直接复用 HTML 与注册的图表 id，跳过重计算与字符串拼接。
const PG_SEC_CACHE = new Map();
function clearSections() {
  sections.clear();
  PG_SEC_CACHE.clear();
}
function invalidateSectionName(name) {
  if (!name) return;
  const sec = sections.get(name);
  if (sec) sec.html = null;     // 懒展开、搜任务等直接修改了区内内容，下次不能按旧串跳过
  PG_SEC_CACHE.delete(name);
}
function invalidateSection(el) {
  invalidateSectionName(el.closest?.("[data-sec]")?.dataset.sec);
}
function cachedSec(name, key, build, extra = null) {
  if (key !== null) {
    const hit = PG_SEC_CACHE.get(name);
    if (hit && hit.key === key) {
      PG_PERF_STATS.secHits[name] = (PG_PERF_STATS.secHits[name] || 0) + 1;
      for (const id of hit.chartIds) chartIds.add(id);
      return hit.html;
    }
  }
  PG_PERF_STATS.secBuilds[name] = (PG_PERF_STATS.secBuilds[name] || 0) + 1;
  const before = chartIds.size ? new Set(chartIds) : null;
  const html = build();
  const added = [];
  if (chartIds.size) {
    for (const id of chartIds) if (!before || !before.has(id)) added.push(id);
  }
  if (key !== null) {
    PG_SEC_CACHE.set(name, {key, html, chartIds: added, ...(extra || {})});
  }
  return html;
}
function patchSections(app, parts) {
  if (!MORPH_OK) { morphHtml(app, Object.values(parts).join("")); return; }
  if (!sections.size) app.textContent = "";
  let last = null;
  for (const [name, html] of Object.entries(parts)) {
    const prev = sections.get(name);
    if (prev?.html === html) {
      if (prev.nodes.length) last = prev.nodes[prev.nodes.length - 1];
      continue;
    }
    const t = document.createElement("template");
    t.innerHTML = html;
    // 组与卡片可增减、重排。按业务键对齐，避免把旧焦点和滚动位置交给另一组。
    if (name === "cols") {
      const cards = t.content.querySelectorAll(".cols > .card");
      cards.forEach((card, i) => { card.dataset.mk = !i && D.groups.length ? "groups" : "running"; });
      for (const d of t.content.querySelectorAll("details.rgrp")) d.dataset.mk = "rg:" + d.dataset.rg;
      for (const d of t.content.querySelectorAll("details.gdone")) d.dataset.mk = "gdone";
    }
    if (name === "kpi") for (const k of t.content.querySelectorAll("[data-kpi]")) k.dataset.mk = k.dataset.kpi;
    const nodes = [], old = prev ? [...prev.nodes] : [];
    for (const fresh of [...t.content.children]) {
      fresh.dataset.sec = name;
      // 顶栏中间的告警框可增减，后面的会话提示仍沿用原 details。
      const index = old.findIndex(n => n.nodeName === fresh.nodeName);
      const expect = last ? last.nextSibling : app.firstChild;
      if (index >= 0) {
        const [node] = old.splice(index, 1);
        if (node !== expect) app.insertBefore(node, expect);
        morphNode(node, fresh);
        last = node;
      } else {
        app.insertBefore(fresh, expect);
        last = fresh;
      }
      nodes.push(last);
    }
    for (const node of old) node.remove();
    sections.set(name, {html, nodes});
  }
}
// 保留下来的图表节点可能已换采样或时间窗，按原悬停点重新显示十字线和读数。
function refreshProjectTip() {
  tipCheck();
  const el = TIPS.el;
  if (el?._chAt && !TIPS.pin) {
    const text = chartHover(el, el._chAt);
    if (text) showTip(el._chAt, text, el);
    else hideTip();
  } else if (el?.dataset?.tip != null && el.dataset.tip !== TIPS.txt) hideTip();
}
// V2 项目页 Vue 3 岛托管句柄（仅在线模式且 __LABMON_LAZY_MODULES__ 含 v2-runtime/v2-project 时挂载；离线单文件保持薄 HTML 渲染零请求）。
let V2_PG_ACTIVE = null;
let LAST_PG_CTX = null;
let PG_V2_PROM = null;
let PG_V2_ERR = false;
let PG_V2_FLUSH_QUEUED = false;
const PG_V2_AFTER_FLUSH = [];
function syncProjectV2Jobs() {
  if (!V2_PG_ACTIVE || !LAST_PG_CTX || !D) return;
  const lang = typeof langResolved === "function" ? langResolved() : "zh-CN";
  LAST_PG_CTX = {...LAST_PG_CTX, groups: D.groups.length ? projectGroupsCardModel() : null, jobs: projectJobsShellModel(null)};
  V2_PG_ACTIVE.handle.update({lang, context: LAST_PG_CTX});
}
function pgLazyManifest() {
  const m = typeof window !== "undefined" ? window.__LABMON_LAZY_MODULES__ : null;
  return m && typeof m === "object" ? m : null;
}
function pgMountFn() {
  const fn = typeof window !== "undefined" ? window.__LABMON_V2__?.mountProject : null;
  return typeof fn === "function" ? fn : null;
}
function unmountProjectV2Island() {
  PG_V2_FLUSH_QUEUED = false;
  PG_V2_AFTER_FLUSH.length = 0;
  LAST_PG_CTX = null;
  if (!V2_PG_ACTIVE) return;
  const prev = V2_PG_ACTIVE;
  V2_PG_ACTIVE = null;
  try { prev.handle.unmount(); } catch (e) {}
}
function runProjectV2Flush() {
  if (FRAME_DESTROYED || !V2_PG_ACTIVE) {
    PG_V2_AFTER_FLUSH.length = 0;
    return;
  }
  if (KPI_OPEN) renderKpiModal(true);
  drawTimeline();
  refreshProjectTip();
  syncResourcesObserver();
  const fns = PG_V2_AFTER_FLUSH.splice(0);
  for (const fn of fns) {
    if (FRAME_DESTROYED || !V2_PG_ACTIVE) break;
    try { fn(); } catch (e) {}
  }
}
function flushProjectV2() {
  if (FRAME_DESTROYED || !V2_PG_ACTIVE || PG_V2_FLUSH_QUEUED) return;
  PG_V2_FLUSH_QUEUED = true;
  Promise.resolve().then(() => {
    Promise.resolve().then(() => {
      PG_V2_FLUSH_QUEUED = false;
      runProjectV2Flush();
    });
  });
}
function afterProjectV2Flush(fn) {
  if (typeof V2_PG_ACTIVE !== "undefined" && V2_PG_ACTIVE) {
    PG_V2_AFTER_FLUSH.push(fn);
    flushProjectV2();
  } else {
    fn();
  }
}
function ensureProjectV2Island() {
  if (FRAME_DESTROYED || !LIVE || pgMountFn() || PG_V2_PROM || PG_V2_ERR) return;
  const m = pgLazyManifest();
  if (!m || !m["v2-runtime"] || !m["v2-project"]) return;
  const head = document.head || document.getElementsByTagName?.("head")?.[0] || document.documentElement;
  if (!head || typeof document.createElement !== "function") return;
  const loadOne = name => new Promise((resolve, reject) => {
    const el = document.createElement("script");
    el.src = m[name];
    el.async = false;
    el.dataset.pgLazy = name;
    const clear = () => { el.onload = el.onerror = null; };
    el.onload = () => { clear(); resolve(); };
    el.onerror = () => { clear(); try { el.remove?.(); } catch (e) {} reject(new Error(name)); };
    head.appendChild(el);
  });
  PG_V2_PROM = loadOne("v2-runtime").then(() => loadOne("v2-project")).then(() => {
    PG_V2_PROM = null;
    if (FRAME_DESTROYED || !pgMountFn()) return;
    if (editing("app", "kpi-modal") || FMENU || TL.d) { PENDING = true; return; }
    const y = window.scrollY || 0;
    render();
    window.scrollTo(0, y);
  }, () => {
    PG_V2_PROM = null;
    PG_V2_ERR = true;
  });
}
function buildProjectPageBridge() {
  return {
    t: (k, p) => t(k, p),
    lang: () => (typeof langResolved === "function" ? langResolved() : "zh-CN"),
    morphHtml: (el, html) => morphHtml(el, html),
    onToggleDetails(kind, open, key) {
      if (kind === "res") {
        SS.set("resOpen", !!open);
        if (open && D?.lite && LIVE) { RES_STATE.active = true; maybeLoadResources(); }
        render();
      } else if (kind === "jobs") {
        SS.set("jobsOpen", !!open);
        if (open && D?.lite && LIVE && jdetNeedsLoad()) loadJobsPage();
        render();
      } else if (kind === "gdone") {
        SS.set("gdone", !!open);
        render();
      } else if (kind === "rgrp" && key != null) {
        const cur = new Set(SS.get("rclosed", []));
        if (open) cur.delete(key); else cur.add(key);
        SS.set("rclosed", [...cur]);
      }
    },
    onJobFilter(kind, val) {
      GF_AUTO_ALL = false;
      if (kind === "lane") {
        JDET_NET.lane = val || "";
        JDET_NET.offset = 0;
        JDET_NET.focusNote = "";
        JDET_NET.focusHlKey = "";
        JDET_NET.focusIdx = null;
        loadJobsPage();
      } else if (kind === "group") {
        LS.set("gfilter", val || "");
        if (D?.lite && LIVE) {
          JDET_NET.group = val || "";
          JDET_NET.offset = 0;
          JDET_NET.focusNote = "";
          JDET_NET.focusHlKey = "";
          JDET_NET.focusIdx = null;
          loadJobsPage();
        } else {
          syncProjectV2Jobs();
        }
      }
    },
    onFitMenu: key => filterMenuPlace(document.getElementById(filterMenuDomId(key) + "-panel")),
    onMenuState(key) {
      const cur = key === "jlane" || key === "gfilt" ? key : null;
      if (cur) {
        FMENU = cur;
        bindFilterMenuViewport(true);
      } else if (FMENU === "jlane" || FMENU === "gfilt") {
        FMENU = null;
        bindFilterMenuViewport(false);
        if (PENDING && !FRAME_DESTROYED && V2_PG_ACTIVE) redraw();
      }
    },
    hideTip: () => hideTip(),
    onFlush: () => flushProjectV2(),
  };
}
function projectEmptyContext() {
  if (typeof SWITCH_LOADING !== "undefined" && SWITCH_LOADING) {
    if (typeof SWITCH_ERR === "string" && SWITCH_ERR) {
      return {mode: "error", switchTitle: String(SWITCH_TITLE || ""), switchMsg: "", switchErr: SWITCH_ERR,
        annHtml: "", topline: null, pushHtml: "", kpis: null, timeline: null, colsStack: false, groups: null, running: null, resources: null, jobs: null, footText: ""};
    }
    return {mode: "loading", switchTitle: String(SWITCH_TITLE || ""), switchMsg: String(SWITCH_MSG || ""), switchErr: "",
      annHtml: "", topline: null, pushHtml: "", kpis: null, timeline: null, colsStack: false, groups: null, running: null, resources: null, jobs: null, footText: ""};
  }
  return {mode: "empty", switchTitle: "", switchMsg: "", switchErr: "",
    annHtml: "", topline: null, pushHtml: "", kpis: null, timeline: null, colsStack: false, groups: null, running: null, resources: null, jobs: null, footText: ""};
}
function projectPageContext() {
  if (!D) return projectEmptyContext();
  if (!D.lanes.length) {
    DEPH.id = DEPH.ch = DEPH.pos = DEPH.edges = null;
  }
  const lanes = D.lanes.length > 0;
  const doneList = D.groups.length ? groupsDoneList() : null;
  const groups = D.groups.length ? projectGroupsCardModel(doneList) : null;
  const running = lanes ? chartSection("run", projectRunningCardModel) : null;
  return {
    mode: "ready",
    switchTitle: "",
    switchMsg: "",
    switchErr: "",
    annHtml: EMBED ? "" : announceBannerHtml(D.announcements, {snap: D, inProjectPage: true}),
    topline: projectToplineModel(),
    pushHtml: projectPushBanner(),
    kpis: chartSection("", projectKpisModel),
    timeline: {helpHtml: helpTip("p_tl")},
    colsStack: colsStack(doneList),
    groups,
    running,
    resources: chartSection("res", projectResourcesShellModel),
    jobs: projectJobsShellModel(null),
    footText: t(LIVE ? "member.page_foot_live" : "member.page_foot_offline", {refresh: D.refresh, interval: D.interval}),
  };
}
function render() {
  if (FRAME_DESTROYED) return;
  const app = document.getElementById("app");
  chartIds.clear();
  const lang = typeof langResolved === "function" ? langResolved() : "zh-CN";
  const mountFn = LIVE ? pgMountFn() : null;
  if (mountFn) {
    if (!D) {
      disconnectResObserver();
      TL.box = null; TL.pb = null; TLH = {};
      DEPH.id = DEPH.ch = DEPH.pos = DEPH.edges = null;
      clearSections();
      if (KPI_OPEN) closeKpi();
      hideTip();
      for (const id of Object.keys(CH)) delete CH[id];
    }
    const nextCtx = projectPageContext();
    const nextProps = {lang, context: nextCtx};
    for (const id of Object.keys(CH)) if (!chartIds.has(id)) delete CH[id];
    if (V2_PG_ACTIVE && V2_PG_ACTIVE.el === app) {
      LAST_PG_CTX = nextCtx;
      V2_PG_ACTIVE.handle.update(nextProps);
      flushProjectV2();
    } else {
      unmountProjectV2Island();
      clearSections();
      app.textContent = "";
      LAST_PG_CTX = nextCtx;
      V2_PG_ACTIVE = {el: app, handle: mountFn(app, buildProjectPageBridge(), nextProps)};
      runProjectV2Flush();
    }
    return;
  }
  if (V2_PG_ACTIVE) unmountProjectV2Island();
  if (!D) {
    disconnectResObserver();
    TL.box = null; TL.pb = null; TLH = {};
    DEPH.id = DEPH.ch = DEPH.pos = DEPH.edges = null;
    clearSections();
    if (KPI_OPEN) closeKpi();
    hideTip();
    for (const id of Object.keys(CH)) delete CH[id];
    if (typeof SWITCH_LOADING !== "undefined" && SWITCH_LOADING) {
      const title = typeof SWITCH_TITLE === "string" && SWITCH_TITLE ? `<b class="ell">${esc(SWITCH_TITLE)}</b>` : "";
      const msg = typeof SWITCH_MSG === "string" && SWITCH_MSG ? SWITCH_MSG : t("member.page_switch_loading");
      const errHtml = typeof SWITCH_ERR === "string" && SWITCH_ERR
        ? `<div class="pg-loading-hd" role="alert"><span class="jdet-err">${esc(t("member.page_switch_err", {msg: SWITCH_ERR}))}</span><button type="button" class="btn" data-switch-retry>${esc(t("member.page_retry"))}</button></div>`
        : `<div class="pg-loading-hd" role="status" aria-live="polite">${title}<span>${esc(msg)}</span></div><div class="pg-loading-bars" aria-hidden="true"><span></span><span></span><span></span></div>`;
      app.innerHTML = `<div class="card pg-loading">${errHtml}</div>`;
      ensureProjectV2Island();
      return;
    }
    app.textContent = t("member.page_no_data");
    ensureProjectV2Island();
    return;
  }
  if (!D.lanes.length) {
    DEPH.id = DEPH.ch = DEPH.pos = DEPH.edges = null;
  }
  const canCache = pgCanUseContentCache(D);
  const rev = D.revisions || {};
  const theme = typeof document !== "undefined" ? (document.documentElement?.dataset?.theme || "") : "";
  const nowMin = Math.floor((NOW || 0) / 60);
  const wallMin = Math.floor(Date.now() / 60000);
  const dayKey = typeof tsMD === "function" ? tsMD(NOW || 0) : String(Math.floor((NOW || 0) / 86400));
  const lanes = D.lanes.length > 0, tables = MORPH_OK ? new Map() : null;
  const age = Date.now() / 1000 - NOW, stale = age > (D.thresholds?.stale_s ?? 420);
  const resOpen = !!SS.get("resOpen", false), resFolded = resCardFolded();
  const jobsOpen = !!SS.get("jobsOpen", false);
  const prevCols = PG_SEC_CACHE.get("cols");
  const colsFlip = prevCols && prevCols.nextFlipTs != null && NOW >= prevCols.nextFlipTs ? 1 : 0;
  let colsMeta = null;
  const annKey = canCache ? `${EMBED ? 1 : 0}|${D.id || ""}|${PG_DATA_VER}|${lang}|${wallMin}` : null;
  const escKey = `${pgEscalationsKey(D)}|${SS.get("escFoldSig", "")}|${ESC_ERR}|${ESC_MSG}|${[...ESC_BUSY_KEYS].sort().join(",")}`;
  const topKey = canCache ? `${EMBED ? 1 : 0}|${LIVE ? 1 : 0}|${D.id || ""}|${PG_DATA_VER}|${rev.summary || ""}|${rev.jobs || ""}|${nowMin}|${wallMin}|${stale ? 1 : 0}|${OFFLINE || ""}|${NET_STATE}|${BUSY ? 1 : 0}|${ACK_NW_ERR}|${escKey}|${SS.get("agal", false) ? 1 : 0}|${ME?.account || ""}|${ME?.name || ""}|${lang}|${theme}` : null;
  const pushDismissed = typeof pushRecommendDismissed === "function" ? (pushRecommendDismissed("project_push") ? 1 : 0) : 0;
  const pushKey = canCache ? `${EMBED ? 1 : 0}|${LIVE ? 1 : 0}|${D.id || ""}|${PG_DATA_VER}|${ME?.account || ""}|${ME?.name || ""}|${D.owner || ""}|${lang}|${wallMin}|${pushDismissed}` : null;
  const kpiKey = canCache ? `${D.id || ""}|${PG_DATA_VER}|${rev.summary || ""}|${rev.jobs || ""}|${rev.resources || ""}|${resStateKey()}|${KPI_OPEN || ""}|${lang}|${nowMin}|${pgNoWorkKey(D)}|${D.all_done_ts ?? ""}` : null;
  const tlKey = canCache ? lang : null;
  const colsKey = canCache ? `${D.id || ""}|${PG_DATA_VER}|${rev.jobs || ""}|${rev.summary || ""}|${LS.get("gfilter", "")}|${LS.get("runview", "compact")}|${SS.get("gdone", false) ? 1 : 0}|${JSON.stringify(SS.get("rclosed", []))}|${lang}|${dayKey}|${colsFlip}` : null;
  const resKey = canCache
    ? (resFolded && !resOpen
      ? `${D.id || ""}|${PG_DATA_VER}|${rev.summary || ""}|${rev.jobs || ""}|${EMBED ? 1 : 0}|${lang}|1|0`
      : `${D.id || ""}|${PG_DATA_VER}|${rev.summary || ""}|${rev.jobs || ""}|${rev.resources || ""}|${resStateKey()}|${EMBED ? 1 : 0}|${LIVE ? 1 : 0}|${ME?.admin ? 1 : 0}|${LS.get("rw", 6)}|${lang}|${nowMin}|${resFolded ? 1 : 0}|${resOpen ? 1 : 0}`)
    : null;
  const jobsKey = canCache
    ? (!jobsOpen
      ? `${D.id || ""}|${PG_DATA_VER}|${rev.jobs || ""}|${rev.summary || ""}|${D.lite ? 1 : 0}|${D.lite_meta?.jobs_total ?? ""}|${lang}|0`
      : `${D.id || ""}|${PG_DATA_VER}|${rev.jobs || ""}|${rev.summary || ""}|${D.lite ? 1 : 0}|${LIVE ? 1 : 0}|${MORPH_OK ? 1 : 0}|1|${SS.get("dlaneOpen", false) ? 1 : 0}|${JSON.stringify(SS.get("open", null))}|${JSON.stringify(SS.get("more", {}))}|${SS.get("jq", "")}|${LS.get("filter", "open")}|${LS.get("gfilter", "")}|${GF_AUTO_ALL ? 1 : 0}|${FMENU === "gfilt" || FMENU === "jlane" ? FMENU : ""}|${jdetNetKey()}|${JDET_OCC_SIG ?? ""}|${lang}|${dayKey}`)
    : null;
  const footKey = canCache ? `${LIVE ? 1 : 0}|${D.refresh ?? ""}|${D.interval ?? ""}|${lang}` : null;
  const colsHtml = cachedSec("cols", colsKey, () => {
    if (!D.groups.length && !lanes) return "";
    const doneList = D.groups.length ? groupsDoneList() : null;
    colsMeta = {nextFlipTs: doneList?.nextFlipTs ?? Infinity};
    return `<div class="cols${colsStack(doneList) ? " stack" : ""}">${groupsCard(doneList)}${lanes ? chartSection("run", runningCard) : ""}</div>`;
  });
  if (colsMeta && colsKey !== null && PG_SEC_CACHE.has("cols")) PG_SEC_CACHE.get("cols").nextFlipTs = colsMeta.nextFlipTs;
  patchSections(app, {
    ann: cachedSec("ann", annKey, () => EMBED ? "" : announceBannerHtml(D.announcements, {snap: D, inProjectPage: true})),
    top: cachedSec("top", topKey, topline),
    push: cachedSec("push", pushKey, projectPushBanner),
    kpi: cachedSec("kpi", kpiKey, () => chartSection("", kpis)),
    tl: cachedSec("tl", tlKey, timelineCard),
    cols: colsHtml,
    res: cachedSec("res", resKey, () => chartSection("res", resourcesCard)),
    jobs: cachedSec("jobs", jobsKey, () => jobDetails(tables)),
    foot: cachedSec("foot", footKey, () => `<p class="sm mut" style="margin-top:14px">${esc(t(LIVE ? "member.page_foot_live" : "member.page_foot_offline", {refresh: D.refresh, interval: D.interval}))}</p>`),
  });
  if (tables?.size) patchJobTables(document.getElementById("jdet-body"), tables);
  for (const id of Object.keys(CH)) if (!chartIds.has(id)) delete CH[id];
  if (KPI_OPEN) renderKpiModal(true);
  drawTimeline();
  refreshProjectTip();
  syncResourcesObserver();
  ensureProjectV2Island();
}

/* ---------- 交互 ---------- */
// KPI 抽屉标题栏 ? 口径按钮：支持悬停（tipBind）与点击钉住/再点收起（先于 tipBind 对 button 的 hideTip）
onPage(document, "click", e => {
  const hbtn = e.target?.closest?.(".kpop-help[data-tip]");
  if (!hbtn) return;
  e.stopImmediatePropagation?.();
  if (TIPS.pin && TIPS.el === hbtn) { hideTip(); return; }
  let pt = e;
  if (!e.clientX && !e.clientY && hbtn.getBoundingClientRect) {
    const r = hbtn.getBoundingClientRect();
    pt = {clientX: r.left + r.width / 2, clientY: r.bottom};
  }
  pinTip(pt, hbtn.dataset.tip, hbtn);
});
// 悬停提示的外壳在 common.js（tipBind）；这里只管曲线的十字线。嵌在看板里时看板会调本页的 hideTip
const xhHide = () => document.querySelectorAll("svg.ch .xh").forEach(x => x.setAttribute("visibility", "hidden"));
tipBind({
  hover(e) {
    try { if (parent !== window) parent.hideTip?.(); } catch (err) {}   // 嵌在看板里：看板上留下的提示过时了
    const svg = e.target.closest?.("svg.ch");
    document.querySelectorAll("svg.ch .xh").forEach(x => { if (!svg || !svg.contains(x)) x.setAttribute("visibility", "hidden"); });
    if (svg) { const t = chartHover(svg, e); if (t) return [t, svg]; }
    const th = e.target.closest?.("rect.tl-h");
    if (th) { const t = tlHostHover(th, e); if (t) return [t, th]; }
  },
  hide: xhHide,
  avoid: depAvoid,
});
function saveView() {
  if (!D) return;
  SS.set("scroll", window.scrollY);
  const j = document.querySelector("details.jobs"); if (j) SS.set("jobsOpen", j.open);
  const dl = document.querySelector("details.dlane-more"); if (dl) SS.set("dlaneOpen", dl.open);
  const r = document.querySelector("details.res"); if (r) SS.set("resOpen", r.open);
  const gd = document.querySelector("details.gdone"); if (gd) SS.set("gdone", gd.open);
  const ag = document.querySelector("details.agal"); if (ag) SS.set("agal", ag.open);
  const ls = document.querySelectorAll("details.lane");
  if (ls.length) {
    const prev = SS.get("open", null), cur = new Set(prev || D.lanes.map(l => l.id));
    for (const d of ls) { if (d.open) cur.add(d.dataset.lane); else cur.delete(d.dataset.lane); }
    SS.set("open", [...cur]);
  }
  const rg = document.querySelectorAll("details.rgrp"); if (rg.length) SS.set("rclosed", [...rg].filter(d => !d.open).map(d => d.dataset.rg));
}
function rerender() { const y = window.scrollY; saveView(); render(); window.scrollTo(0, y); }
let FMENU = null, FMENU_VP = null;           // 当前展开的轻量单选筛选浮层（"tlhost" | "gfilt" | null）及嵌入父窗口视口同步句柄
function placeOpenFilterMenu() {
  if (!FMENU) return;
  filterMenuPlace(document.getElementById(filterMenuDomId(FMENU) + "-panel"));
}
function bindFilterMenuViewport(on) {
  FMENU_VP = filterMenuViewportBind(FMENU_VP, on, () => { if (FMENU) placeOpenFilterMenu(); });
}
function clearStaleFilterMenu() {
  if (!FMENU) return;
  FMENU = null;
  bindFilterMenuViewport(false);
  if (PENDING) pgTimeout(() => { if (PENDING) redraw(); }, 0);
}
function syncFilterMenu(key) {
  if (key === "tlhost") drawTimeline();
  else if (key === "gfilt" || key === "jlane") patchJobDetails();
}
function closeFilterMenu(refocus = false) {
  if (!FMENU) return;
  const key = FMENU;
  FMENU = null;
  bindFilterMenuViewport(false);
  syncFilterMenu(key);
  if (refocus) document.getElementById(filterMenuDomId(key))?.focus?.();
  if (PENDING) redraw();
}
function filterMenuStillValid() {
  if (!FMENU) return true;
  if (!document.getElementById(filterMenuDomId(FMENU) + "-panel")) return false;
  if (FMENU === "gfilt") return !!(D?.lite && D.lite_meta ? D.lite_meta.jobs_total : D?.jobs?.length) && (D?.groups?.length || 0) > 5;
  if (FMENU === "jlane") return !!(D?.lite && LIVE) && (D?.lanes?.length || 0) > 5;
  if (FMENU === "tlhost") {
    if (!D?.lanes?.length) return false;
    const B = tlBuf();
    const foldDone = D.lanes.some(l => !l.done_lane && l.unfinished) || D.lanes.filter(l => l.done_lane).length > 6;
    const {allShown} = timelineShownHosts(B.t0, B.t1, {mode: tlMode(), showAll: LS.get("tlall", false), foldDone});
    return allShown.length > 5;
  }
  return true;
}
// 新数据来了的重画：正在操作（选着日志、弹层文字、曲线上的字、搜索框打字、展开单选筛选）就先不画，选区取消或失焦再补
let PENDING = false;
function redraw() {
  if (FMENU && !filterMenuStillValid()) {
    FMENU = null;
    bindFilterMenuViewport(false);
  }
  if (editing("app", "kpi-modal") || FMENU || TL.d) { PENDING = true; return; }
  PENDING = false; rerender(); lastDraw = Date.now();
}
onPage(document, "selectionchange", () => { if (PENDING) redraw(); });
onPage(document, "focusout", () => pgTimeout(() => { if (PENDING) redraw(); }));
let JQ_T = 0;
onPage(document, "input", e => {
  if (e.target?.dataset?.fmq) { filterMenuSearch(e.target); return; }
  const t = e.target?.closest?.("[data-jq]");
  if (!t) return;
  SS.set("jq", t.value);
  if (D?.lite && LIVE) {
    JDET_NET.q = t.value;
    JDET_NET.offset = 0;
    JDET_NET.focusNote = "";
    JDET_NET.focusHlKey = "";
    JDET_NET.focusIdx = null;
    const clr = document.querySelector("[data-jq-clear]");
    if (clr) clr.style.display = t.value ? "" : "none";
    clearTimeout(JQ_NET_T);
    JQ_NET_T = pgTimeout(() => { JQ_NET_T = 0; loadJobsPage(); }, 150);
    return;
  }
  if (!JQ_T) JQ_T = requestAnimationFrame(() => { JQ_T = 0; patchJobDetails(); });     // 敲一个字下一帧就筛（同一帧里连敲的合成一次），不等停手（#650）
});
onPage(document, "change", e => {
  const ltAct = e.target?.dataset?.ltAct;
  if (ltAct === "autoscroll" && PG_LT) {
    PG_LT.autoScroll = !!e.target.checked;
    if (PG_LT.autoScroll) {
      const pre = document.getElementById("logtail-pre");
      if (pre) pre.scrollTop = pre.scrollHeight;
    }
  }
});
onPage(document, "click", e => {
  if (e.target.id === "kpi-modal" || e.target.closest?.("[data-kpi-close]")) { closeKpi(); return; }
  const ltOpen = e.target.closest?.("[data-logtail]");
  if (ltOpen) {
    e.preventDefault();
    e.stopPropagation();
    const q = logTailFromEl(ltOpen);
    if (q) openPageLogTail(q, ltOpen);
    return;
  }
  const cpEl = e.target.closest?.("[data-copy]");
  if (cpEl) {
    const orig = cpEl.dataset.copyLabel || cpEl.textContent;
    cpEl.dataset.copyLabel = orig;
    copyText(cpEl.dataset.copy).then(ok => {
      if (ok) {
        cpEl.textContent = t("common.copied");
        flashTip(e, t("member.page_copied_clip"), cpEl);
        pgTimeout(() => { cpEl.textContent = orig; }, 1500);
      }
    });
    return;
  }
  const ltActEl = e.target.closest?.("[data-lt-act]");
  if (ltActEl && PG_LT) {
    const act = ltActEl.dataset.ltAct;
    if (act === "refresh") { refreshPageLogTail(); return; }
    if (act === "copy" && PG_LT.data?.text) {
      copyText(PG_LT.data.text).then(ok => {
        if (ok) flashTip(e, t("member.page_copied_log"), ltActEl);
      });
      return;
    }
  }
  const kpiEl = e.target.closest?.("[data-kpi]");
  if (kpiEl) {
    openKpi(kpiEl.dataset.kpi, kpiEl);
    return;
  }
  const fm = e.target.closest?.("[data-fmenu]");
  if (fm) {
    if (fm.disabled) return;
    const key = fm.dataset.fmenu, prev = FMENU;
    FMENU = prev === key ? null : key;
    bindFilterMenuViewport(!!FMENU);
    if (prev && prev !== key) syncFilterMenu(prev);
    syncFilterMenu(key);
    if (FMENU === key) filterMenuFocusOpen(key);
    else if (PENDING) redraw();
    return;
  }
  const fmo = e.target.closest?.("[data-fmopt]");
  if (fmo) {
    if (fmo.disabled) return;
    const key = fmo.dataset.fmopt, val = fmo.dataset.fmval ?? "";
    FMENU = null;
    bindFilterMenuViewport(false);
    if (key === "tlhost") { LS.set("tlhost", val || "all"); drawTimeline(); }
    else if (key === "gfilt") {
      GF_AUTO_ALL = false; LS.set("gfilter", val || "");
      if (D?.lite && LIVE) { JDET_NET.group = val || ""; JDET_NET.offset = 0; JDET_NET.focusNote = ""; JDET_NET.focusHlKey = ""; JDET_NET.focusIdx = null; loadJobsPage(); }
      else patchJobDetails();
    }
    else if (key === "jlane") {
      JDET_NET.lane = val || ""; JDET_NET.offset = 0; JDET_NET.focusNote = ""; JDET_NET.focusHlKey = ""; JDET_NET.focusIdx = null;
      loadJobsPage();
    }
    if (PENDING) redraw();
    return;
  }
  if (FMENU && !e.target.closest?.(".fmw")) closeFilterMenu(false);
  const t = e.target.closest("[data-tl],[data-tz],[data-tlall],[data-tldep],[data-tlhf],[data-tlmode],[data-rw],[data-rv],[data-f],[data-g],[data-jstatus],[data-jlane],[data-jpage],[data-jretry],[data-res-retry],[data-switch-retry],[data-gid],[data-more],[data-less],[data-jq-clear],[data-pool-jump],[data-now],[data-ack-nw],[data-esc-toggle],[data-esc-resolve],[data-tlkey],[data-gsq],rect.j");
  if (!t) { if (e.target.closest?.("#tlbox")) depHover(null); return; }      // 点时间线空白处：取消依赖高亮（触屏）
  if (t.matches("[data-switch-retry]")) { SWITCH_ERR = ""; SWITCH_MSG = ""; pollNetReset(); render(); poll(); return; }
  if (t.matches("[data-ack-nw]")) { ackNoWorkClick(t); return; }
  if (t.matches("[data-esc-toggle]")) { toggleEscalationsFold(); return; }
  if (t.matches("[data-esc-resolve]")) { resolveEscalationClick(t); return; }
  else if (t.matches("[data-gsq]")) { e.preventDefault(); gsqClick(t.dataset.gsq); }      // 不让外面的 <details> 自己开合
  else if (t.matches("[data-gid]")) selectGroupFilter(t.dataset.gid);
  else if (t.matches("[data-now]")) collectNow();
  else if (t.matches("[data-res-retry]")) { RES_STATE.active = true; loadResources({force: true}); }
  else if (t.matches("[data-jretry]")) { loadJobsPage({focus: JDET_NET.focus, allowRelax: !!JDET_NET.focus}); }
  else if (t.matches("[data-jstatus]")) {
    GF_AUTO_ALL = false;
    const st = t.dataset.jstatus || "active";
    JDET_NET.status = st;
    JDET_NET.offset = 0;
    JDET_NET.focusNote = "";
    JDET_NET.focusHlKey = "";
    JDET_NET.focusIdx = null;
    LS.set("filter", st === "active" ? "open" : st);
    loadJobsPage();
  }
  else if (t.matches("[data-jlane]")) {
    JDET_NET.lane = t.dataset.jlane || "";
    JDET_NET.offset = 0;
    JDET_NET.focusNote = "";
    JDET_NET.focusHlKey = "";
    JDET_NET.focusIdx = null;
    loadJobsPage();
  }
  else if (t.matches("[data-jpage]")) {
    if (t.disabled || JDET_NET.loading) return;
    JDET_NET.focusNote = "";
    JDET_NET.focusHlKey = "";
    JDET_NET.focusIdx = null;
    if (t.dataset.jpage === "prev") JDET_NET.offset = Math.max(0, JDET_NET.offset - JDET_NET.limit);
    else if (t.dataset.jpage === "next" && JDET_NET.hasMore) JDET_NET.offset += JDET_NET.limit;
    loadJobsPage();
  }
  else if (t.matches("[data-pool-jump]")) {
    const poolName = t.dataset.poolJump;
    if (typeof V2_PG_ACTIVE !== "undefined" && V2_PG_ACTIVE) {
      SS.set("resOpen", true);
      if (D?.lite && LIVE) RES_STATE.active = true;
      render();
      afterProjectV2Flush(() => {
        if (D?.lite && LIVE) maybeLoadResources();
        const target = (poolName && [...document.querySelectorAll("#res-sec .hgrp")].find(x => x.dataset.pool === poolName)) || document.querySelector("details.res") || document.getElementById("res-sec");
        target?.scrollIntoView?.({behavior: "smooth", block: "start"});
      });
      return;
    }
    const res = document.querySelector("details.res");
    if (res) { res.open = true; SS.set("resOpen", true); if (D?.lite && LIVE) RES_STATE.active = true; hydrateLazy(res); if (D?.lite && LIVE) maybeLoadResources(); }
    const target = (poolName && [...document.querySelectorAll("#res-sec .hgrp")].find(x => x.dataset.pool === poolName)) || res || document.getElementById("res-sec");
    target?.scrollIntoView?.({behavior: "smooth", block: "start"});
  }
  else if (t.matches("[data-tl],[data-tz],[data-tlkey]")) {
    if (t.dataset.tl === "week" || t.dataset.tl === "month" || t.dataset.tl === "all") {
      if (!TL_FULL_HIST.loading && TL_FULL_HIST.errRev) {
        TL_FULL_HIST.errRev = null;
        TL_FULL_HIST.errAt = 0;
      }
      if (!TL_OCC_HIST.loading && TL_OCC_HIST.errKey) {
        TL_OCC_HIST.errKey = "";
        TL_OCC_HIST.errAt = 0;
      }
    }
    tlClick(t);
  }
  else if (t.dataset.tlall) { LS.set("tlall", !LS.get("tlall", false)); drawTimeline(); }
  else if (t.matches("[data-tldep]")) { LS.set("tldep", !LS.get("tldep", true)); drawTimeline(); }
  else if (t.dataset.tlhf) { LS.set("tlhost", t.dataset.tlhf); drawTimeline(); }
  else if (t.dataset.tlmode) { LS.set("tlmode", t.dataset.tlmode); drawTimeline(); }
  else if (t.dataset.rw) { LS.set("rw", +t.dataset.rw); if (D?.lite && LIVE) { RES_STATE.active = true; maybeLoadResources(); } rerender(); }
  else if (t.dataset.rv) { LS.set("runview", t.dataset.rv); rerender(); }
  else if (t.dataset.f) { GF_AUTO_ALL = false; LS.set("filter", t.dataset.f); patchJobDetails(); }
  else if (t.matches("[data-g]")) {
    GF_AUTO_ALL = false;
    LS.set("gfilter", t.dataset.g);
    if (D?.lite && LIVE) { JDET_NET.group = t.dataset.g || ""; JDET_NET.offset = 0; JDET_NET.focusNote = ""; JDET_NET.focusHlKey = ""; JDET_NET.focusIdx = null; loadJobsPage(); }
    else patchJobDetails();
  }
  else if (t.dataset.more) { const m = SS.get("more", {}); m[t.dataset.more] = Math.max(JDET_INIT, Number(m[t.dataset.more]) || JDET_INIT) + JDET_STEP; SS.set("more", m); patchJobDetails(); }
  else if (t.dataset.less) { const m = SS.get("more", {}); delete m[t.dataset.less]; SS.set("more", m); patchJobDetails(); }
  else if (t.matches("[data-jq-clear]")) {
    cancelAnimationFrame(JQ_T); JQ_T = 0;
    clearTimeout(JQ_NET_T); JQ_NET_T = 0;
    SS.set("jq", "");
    const inp = document.querySelector("[data-jq]");
    if (inp) inp.value = "";
    if (D?.lite && LIVE) { JDET_NET.q = ""; JDET_NET.offset = 0; JDET_NET.focusNote = ""; JDET_NET.focusHlKey = ""; JDET_NET.focusIdx = null; loadJobsPage(); }
    else patchJobDetails();
  }
  else if (t.matches("rect.j")) {
    const id = t.dataset.id, lane = t.dataset.lane || "";
    const j = (lane ? tlJobsOf(D).find(x => x.lane === lane && x.id === id && !x.dep_ref) : null) || tlJobsOf(D).find(x => x.id === id && !x.dep_ref);
    if (!j) return;
    if (!tapTwice(JTAP, id)) return depHover(id);      // 触屏第一次点：高亮它的上下游，再点才跳到任务明细
    if (j._fromOcc && !D.jobs.some(x => x.lane === j.lane && x.id === j.id && !x.dep_ref)) return;
    focusJob(j.lane, j.id);
  }
});
onPage(document, "toggle", e => {
  if (e.target.matches?.("details")) {
    if (e.target.open) {
      const hydrated = hydrateLazy(e.target);
      if (!hydrated && D?.lite && LIVE) {
        if (e.target.matches?.("details.res")) { RES_STATE.active = true; maybeLoadResources(); }
        else if (e.target.matches?.("details.jobs") && jdetNeedsLoad()) loadJobsPage();
      }
    }
    saveView();
  }
}, true);
// 鼠标悬停任务条高亮它的上下游（depHover）；触屏、触控笔由点击（tapTwice）管，拖动平移时不换
onPage(document, "pointerover", e => {
  if (e.pointerType !== "mouse" || TL.d?.moved) return;
  const g = e.target.closest?.("#tlbox [data-j]");
  depHover(g ? g.dataset.j : null);
});
onPage(document.documentElement, "mouseleave", () => depHover(null));
onPage(window, "blur", () => depHover(null));
onPage(document, "keydown", e => {
  if (KPI_OPEN) {
    if (e.key === "Escape") { closeKpi(); return; }
    if (e.key === "Tab") {
      const bg = document.getElementById("kpi-modal"), bd = document.getElementById("kpi-modal-bd");
      const helpBtn = bg?.querySelector?.(".kpop-help");
      const closeBtn = bg?.querySelector?.("[data-kpi-close]");
      const focusables = [helpBtn, closeBtn, bd].filter(Boolean);
      if (focusables.length) {
        e.preventDefault();
        const idx = focusables.indexOf(document.activeElement);
        const next = idx < 0 ? 0 : (idx + (e.shiftKey ? -1 : 1) + focusables.length) % focusables.length;
        focusables[next].focus?.();
      }
      return;
    }
  }
  if (filterMenuKey(e, () => closeFilterMenu(true))) return;
  if (e.key === "Escape" && FMENU) { e.preventDefault(); closeFilterMenu(true); return; }
  if ((e.key === "Enter" || e.key === " ") && e.target?.matches?.("[data-kpi]")) { e.preventDefault(); openKpi(e.target.dataset.kpi, e.target); }
  if ((e.key === "Enter" || e.key === " ") && e.target?.matches?.(".grow[data-gid]")) { e.preventDefault(); selectGroupFilter(e.target.dataset.gid); }
});
onPage(window, "beforeunload", () => { bindKpiViewport(false); bindFilterMenuViewport(false); saveView(); });
onPage(window, "pagehide", () => { bindKpiViewport(false); closeFilterMenu(false); themePopClose(false); });
onPage(window, "resize", () => { tlResize(); placeKpiModal(); placeOpenFilterMenu(); });     // 窗口宽度变着时时间线每帧跟着画（#650），同步校正 KPI 弹层与筛选浮层位置
