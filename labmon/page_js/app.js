let SWITCH_LOADING = false;
let SWITCH_TITLE = "";
let SWITCH_ERR = "";
let SWITCH_MSG = "";
let PENDING_RESTORE_SCROLL = null;
function setData(d) {
  const prevId = D?.id || "";
  const switched = !!(d?.id && prevId && d.id !== prevId);
  const nextKey = pgDataStructKey(d);
  const sameContent = !switched && !!D && !!d && !!nextKey && nextKey === PG_DATA_STRUCT_KEY;
  SWITCH_LOADING = false;
  SWITCH_TITLE = "";
  SWITCH_ERR = "";
  SWITCH_MSG = "";
  if (d?.id) {
    PROJ_ID = String(d.id).trim();
    if (PROJ_PREF_ID !== PROJ_ID || (!LEGACY_KEY && d.title)) {
      rebindProjectStores(PROJ_ID, d.title || "");
    }
  }
  if (switched) {
    resetResState(d.id);
    resetJobsNetState(d.id);
    resetTlFullHist(d.id);
    resetTlOccHist(d.id);
    etagClear("snapshot.json");
  } else if (d?.id) {
    RES_STATE.projectId = d.id;
    JDET_NET.projectId = d.id;
    TL_FULL_HIST.projectId = d.id;
    TL_OCC_HIST.projectId = d.id;
  }
  D = d; NOW = d.generated;
  if (sameContent) {
    // 仅心跳字段变化（content_rev 与结构指纹均未变）：复用 GROUPS、任务/尝试/结束时间索引与历史曲线索引
    const dJobs = d.jobs || [];
    const useTlMerge = !!(tlFullHistMatches(d) && TL_FULL_HIST.jobs.length && TL_JOBS_CACHE.out);
    if (useTlMerge) {
      TL_JOBS_CACHE.d = d; TL_JOBS_CACHE.jobs = dJobs; TL_JOBS_CACHE.len = dJobs.length;
    }
    const useOccMerge = !!(tlOccHistMatches(d) && TL_OCC_HIST.occ && TL_OCC_MERGE_CACHE.out);
    if (useOccMerge) {
      TL_OCC_MERGE_CACHE.d = d;
      TL_OCC_MERGE_CACHE.base = useTlMerge ? TL_JOBS_CACHE.out : dJobs;
      TL_OCC_MERGE_CACHE.baseLen = TL_OCC_MERGE_CACHE.base.length;
      TL_OCC_MERGE_CACHE.lanes = d.lanes || [];
    }
    const merged = useOccMerge ? TL_OCC_MERGE_CACHE.out.jobs : (useTlMerge ? TL_JOBS_CACHE.out : dJobs);
    REAL_JOBS_D = d; REAL_JOBS_ARR = merged; REAL_JOBS_LEN = merged.length;
    GROUP_FIN_D = d; GROUP_FIN_JOBS = merged; GROUP_FIN_LEN = merged.length;
    return;
  }
  PG_DATA_STRUCT_KEY = nextKey;
  PG_DATA_VER += 1;
  rebuildGroups(d);
  indexJobs(d);
  if (switched || !d?.lite || !RES_STATE.loaded) rebuildHist(d);
}
let lastDraw = Date.now(), lastPollOk = Date.now();
let FRAME_ACTIVE = (() => { try { return !window.frameElement?.hidden; } catch (e) { return true; } })();
let POLL_CTL = null;
const frameVisible = () => { try { return FRAME_ACTIVE && !window.frameElement?.hidden; } catch (e) { return FRAME_ACTIVE; } };
function applyPageLang(pref, resolved) {
  const next = langNormPref(pref);
  const eff = resolved === "en" || resolved === "zh-CN" ? resolved : langResolved(next);
  if (typeof ME !== "undefined" && ME && typeof ME === "object") {
    ME.lang = next;
    ME.resolved_lang = eff;
  }
  langSyncDom();
  if (typeof themeSyncUi === "function") themeSyncUi();
  syncPageTitle();
  if (typeof helpTipClose === "function") helpTipClose();
  clearSections();
  rerender();
}
function reloadPageLangData() {
  if (FRAME_DESTROYED || !LIVE) return;
  invalidateSnapshotPoll();
  PG_DATA_STRUCT_KEY = "";
  etagClear("events.json");
  EV_REQ += 1; EV_INFLIGHT = 0; EV_PROM = null; EVOK = false; EV_DAYS = 0;
  etagClear("snapshot_full.json");
  etagClear("jobs.json");
  etagClear("resources.json");
  if (typeof TL_OCC_HIST !== "undefined" && TL_OCC_HIST.projectId) {
    etagClear(tlOccEtagKey(TL_OCC_HIST.projectId, OCC_MAX_DAYS));
  }
  PENDING = true;
  if (D) {
    if (D.lite && (JDET_NET.loaded || document.querySelector?.("details.jobs")?.open || SS.get("jobsOpen", false))) {
      loadJobsPage({silent: true, forceRev: D.revisions?.jobs ?? ""});
    }
    if (typeof resAreaActive === "function" && resAreaActive() && RES_STATE.loaded) {
      loadResources({force: true});
    }
    if (typeof tlWantsFullHist === "function" && tlWantsFullHist() && TL_FULL_HIST.loaded) {
      resetTlFullHist(D.id);
      ensureTlFullHist();
    }
    if (typeof tlWantsOccHist === "function" && tlWantsOccHist() && TL_OCC_HIST.loaded) {
      resetTlOccHist(D.id);
      ensureTlOccHist();
    }
    loadEvents(evNeedDays(), {force: true}).then(onEventsLoaded);
  }
  poll();
}
function flushPendingSync(msg = {}) {
  const langMsg = msg.lang || PENDING_SYNC.lang;
  const needReload = !!msg.reload || PENDING_SYNC.reload;
  const needTheme = !!msg.theme || PENDING_SYNC.theme;
  PENDING_SYNC.lang = null;
  PENDING_SYNC.reload = false;
  PENDING_SYNC.theme = false;
  let langRedrew = false;
  if (needTheme && typeof themeSync === "function") {
    themeSync({force: true, skipFrames: true});
  }
  if (langMsg) {
    const nextPref = langNormPref(langMsg.pref);
    const nextEff = langMsg.eff === "en" || langMsg.eff === "zh-CN" ? langMsg.eff : langResolved(nextPref);
    const changed = (typeof ME !== "undefined" && ME && (ME.lang !== nextPref || ME.resolved_lang !== nextEff))
      || document.documentElement?.getAttribute?.("lang") !== nextEff;
    if (changed) {
      applyPageLang(nextPref, nextEff);
      langRedrew = true;
    }
  }
  if (needReload) reloadPageLangData();
  return {langRedrew, needReload};
}
function abortInflightReads({recreateAc = false} = {}) {
  try { FRAME_AC?.abort?.(); } catch (e) {}
  FRAME_AC = recreateAc && !FRAME_DESTROYED && typeof AbortController === "function" ? new AbortController() : (recreateAc ? null : FRAME_AC);
  stopAsyncCollect();
  SNAP_SEQ += 1; SNAP_APPLIED = SNAP_SEQ;
  EV_REQ += 1; EV_INFLIGHT = 0; EV_PROM = null; EVOK = false; EV_DAYS = 0;
  RES_STATE.reqSeq += 1; RES_STATE.loading = false; RES_STATE.inflightRev = null;
  JDET_NET.reqSeq += 1; JDET_NET.loading = false; JDET_NET.inflightRev = null;
  TL_FULL_HIST.reqSeq += 1; TL_FULL_HIST.loading = false; TL_FULL_HIST.inflightRev = null;
  TL_OCC_HIST.reqSeq += 1; TL_OCC_HIST.loading = false; TL_OCC_HIST.inflightDays = 0;
}
function resetPageProjectState(nextId = "") {
  clearPgTimers();
  clearTimeout(JQ_NET_T); JQ_NET_T = 0;
  if (JQ_T) { if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(JQ_T); JQ_T = 0; }
  pollNetReset();
  OFFLINE = null; BUSY = false; ACK_NW_ERR = "";
  ESC_ERR = ""; ESC_MSG = ""; ESC_BUSY_KEYS.clear(); clearTimeout(ESC_MSG_T); ESC_MSG_T = 0;
  GF_AUTO_ALL = false;
  GSQ.id = null; GSQ.t = 0;
  JTAP.id = null; JTAP.t = 0;
  logTailAbort(PG_LT); PG_LT = null;
  KPI_TRIGGER = null;
  if (KPI_OPEN) closeKpi(); else bindKpiViewport(false);
  KPI_MAP = {};
  FMENU = null; bindFilterMenuViewport(false);
  themePopClose(false);
  hideTip();
  if (typeof helpTipClose === "function") helpTipClose();
  tlResetView();
  TL.fw = 0; TL.last = null; TL.cur = null; TL.seen = null; TL.pb = null; TL.g = null; TL.dx = 0; TL.box = null;
  OC_LAST.clear(); OC_LK.clear();
  PG_TRACK_MEM.clear();
  resetResState(nextId);
  resetJobsNetState(nextId);
  resetTlFullHist(nextId);
  resetTlOccHist(nextId);
  tlResetCache(PG_TL_CACHE);
  PG_DATA_CACHE = null;
  PG_VP_CACHE = PG_TL_CACHE.vp;
  EV_SOLO_CACHE = null;
  PG_DATA_VER += 1;
  PG_DATA_STRUCT_KEY = "";
  HIST_MAP.clear();
  JOBS_BY_LANE.clear();
  ATT_BY_LANE.clear();
  EPH_GRP.clear();
  GROUP_FIN_MAP.clear();
  GROUPS = {};
  REAL_JOBS = []; REAL_JOBS_D = null; REAL_JOBS_ARR = null; REAL_JOBS_LEN = -1;
  JDET_OCC_SIG = null;
  EV = {events: {}, occ: {}, colors: {}, person_colors: {}};
  clearSections();
  for (const k of Object.keys(CH)) delete CH[k];
  TLH = {};
  DEPH.id = DEPH.ch = DEPH.pos = DEPH.edges = null;
  etagClear();
  SNAP_SIG = "";
  PENDING = false;
  SWITCH_LOADING = false;
  SWITCH_TITLE = "";
  SWITCH_ERR = "";
  SWITCH_MSG = "";
  PENDING_RESTORE_SCROLL = null;
}
function exportPageSnapshot() {
  if (FRAME_DESTROYED || !D || typeof D !== "object") return null;
  return {...D};
}
function switchPageFrame(msg) {
  if (FRAME_DESTROYED || !LIVE || !msg || typeof msg !== "object") return {ok: false};
  const nextId = String(msg.projectId || "").trim();
  if (!nextId) return {ok: false};
  const prevView = D ? (saveView(), {scrollY: window.scrollY || 0, tlMode: LS.get("tl", "near")}) : null;
  const prevSnap = exportPageSnapshot();
  POLL_CTL?.stop();
  FRAME_GEN += 1;
  abortInflightReads({recreateAc: true});
  const validSnap = msg.snap && typeof msg.snap === "object" && msg.snap.id === nextId ? msg.snap : null;
  PROJ_ID = nextId;
  PROJ_BASE = resolveProjectBase(nextId, msg.baseUrl);
  rebindProjectStores(nextId, validSnap?.title || msg.title || "");
  resetPageProjectState(nextId);
  PENDING_SYNC.lang = null;
  PENDING_SYNC.reload = false;
  PENDING_SYNC.theme = false;
  if (msg.theme && typeof themeSync === "function") {
    themeSync({force: true, skipFrames: true});
  }
  if (msg.lang) {
    const nextPref = langNormPref(msg.lang.pref);
    const nextEff = msg.lang.eff === "en" || msg.lang.eff === "zh-CN" ? msg.lang.eff : langResolved(nextPref);
    if (typeof ME !== "undefined" && ME && typeof ME === "object") {
      ME.lang = nextPref;
      ME.resolved_lang = nextEff;
    }
    langSyncDom();
    if (typeof themeSyncUi === "function") themeSyncUi();
  }
  FRAME_ACTIVE = msg.active !== false;
  const hasViewScroll = msg.view != null && Number.isFinite(Number(msg.view.scrollY));
  const wantScroll = hasViewScroll ? Math.max(0, Number(msg.view.scrollY) || 0) : Math.max(0, Number(SS.get("scroll", 0)) || 0);
  if (hasViewScroll) SS.set("scroll", wantScroll);
  if (msg.view?.tlMode && typeof msg.view.tlMode === "string" && !LS.get("tl", "")) {
    LS.set("tl", msg.view.tlMode);
  }
  lastPollOk = 0;
  if (validSnap) {
    setData(validSnap);
    syncPageTitle();
    render();
    lastDraw = Date.now();
    tellTop();
    if (FRAME_ACTIVE && frameVisible()) {
      window.scrollTo(0, wantScroll);
      POLL_CTL?.start();
      if (D?.lite && SS.get("jobsOpen", false)) loadJobsPage();
      poll();
    } else {
      PENDING_RESTORE_SCROLL = wantScroll;
    }
  } else {
    D = null;
    NOW = 0;
    SWITCH_LOADING = true;
    SWITCH_TITLE = String(msg.title || nextId);
    PENDING_RESTORE_SCROLL = wantScroll;
    syncPageTitle();
    render();
    window.scrollTo(0, 0);
    lastDraw = Date.now();
    tellTop();
    if (FRAME_ACTIVE && frameVisible()) {
      POLL_CTL?.start();
      poll();
    }
  }
  return {ok: true, prevView, prevSnap};
}
function destroyPageFrame(reason = "evict") {
  if (FRAME_DESTROYED) return null;
  const saved = reason === "evict" && D ? (saveView(), {scrollY: window.scrollY || 0, tlMode: LS.get("tl", "near")}) : null;
  FRAME_DESTROYED = true;
  FRAME_ACTIVE = false;
  FRAME_GEN += 1;
  PENDING_SYNC.lang = null;
  PENDING_SYNC.reload = false;
  PENDING_SYNC.theme = false;
  abortInflightReads();
  POLL_CTL?.dispose?.();
  POLL_CTL = null;
  if (typeof unmountProjectV2Island === "function") unmountProjectV2Island();
  PG_V2_PROM = null;
  PG_V2_ERR = false;
  resetPageProjectState("");
  if (typeof uiVerDispose === "function") uiVerDispose();
  if (typeof tipDispose === "function") tipDispose();
  if (typeof tlDispose === "function") tlDispose();
  if (typeof langDispose === "function") langDispose();
  if (typeof themeDispose === "function") themeDispose();
  announceBind(null);
  disposePageListeners();
  PG_DATA_VER = 0;
  D = null;
  NOW = 0;
  return saved;
}
window.projectFrameDefer = function projectFrameDefer(kind, payload) {
  if (!EMBED || frameVisible()) return false;
  if (kind === "lang" && payload) {
    PENDING_SYNC.lang = {pref: payload.pref, eff: payload.eff};
    if (payload.reload) PENDING_SYNC.reload = true;
  }
  if (kind === "theme") PENDING_SYNC.theme = true;
  return true;
};
window.projectFrame = function projectFrame(msg) {
  if (!msg || typeof msg !== "object") return undefined;
  const type = msg.type;
  if (type === "destroy") return destroyPageFrame(msg.reason || "evict");
  if (FRAME_DESTROYED) return undefined;
  if (type === "capabilities") return {hotSwitch: !!LIVE};
  if (type === "exportSnapshot") return exportPageSnapshot();
  if (type === "switch") return switchPageFrame(msg);
  if (type === "state") return embedState();
  if (type === "hideTip") { hideTip(); return true; }
  if (type === "collect") return collectNow(!!msg.fresh);
  if (type === "restore") {
    const sy = Math.max(0, Number(msg.state?.scrollY) || 0);
    if (sy > 0) { SS.set("scroll", sy); window.scrollTo(0, sy); }
    return true;
  }
  if (type === "sync") {
    if (!frameVisible()) {
      if (msg.lang) PENDING_SYNC.lang = {pref: msg.lang.pref, eff: msg.lang.eff};
      if (msg.reload) PENDING_SYNC.reload = true;
      if (msg.theme) PENDING_SYNC.theme = true;
      return false;
    }
    flushPendingSync(msg);
    return true;
  }
  if (type === "suspend") {
    if (!FRAME_ACTIVE) return true;
    FRAME_ACTIVE = false;
    tlResetView();
    stopAsyncCollect();
    disconnectResObserver();
    cancelTlResIdle();
    POLL_CTL?.stop();
    hideTip();
    if (KPI_OPEN) closeKpi(); else bindKpiViewport(false);
    if (FMENU) closeFilterMenu(false); else bindFilterMenuViewport(false);
    themePopClose(false);
    return true;
  }
  if (type === "activate") {
    const wasInactive = !FRAME_ACTIVE;
    FRAME_ACTIVE = true;
    if (msg.switched) {
      if (D) {
        drawTimeline();
        if (PENDING_RESTORE_SCROLL != null) {
          const sy = PENDING_RESTORE_SCROLL;
          PENDING_RESTORE_SCROLL = null;
          window.scrollTo(0, sy);
        }
        if (D?.lite && SS.get("jobsOpen", false)) loadJobsPage();
      }
      POLL_CTL?.start();
      syncResourcesObserver();
      poll();
      return true;
    }
    const {langRedrew, needReload} = flushPendingSync(msg);
    const shouldPoll = !needReload && Date.now() - lastPollOk >= 15000;
    let fullRedrew = langRedrew;
    if (!fullRedrew && PENDING) {
      redraw();
      fullRedrew = !PENDING;
    }
    // 激活时独立补画时间线，避免快照补拉走 304 未重画时画面与 suspend 清空后的内部视图错位
    if (!fullRedrew && (wasInactive || msg.needDraw)) drawTimeline();
    if (shouldPoll) poll();
    POLL_CTL?.start();
    syncResourcesObserver();
    return true;
  }
  return undefined;
};
window.setActive = function setActive(on) {
  window.projectFrame(on ? {type: "activate"} : {type: "suspend"});
};
// 不自动重试：首屏同步渲染不等它，后台按当前时间线窗口异步拉取；连不上就先用页面里的快照画，没取到（EVOK 为假）由下一轮定时取数补（#177、#509）
let SNAP_SEQ = 0, SNAP_APPLIED = 0, SNAP_SIG = "";
// 乐观更新后抬高水位并清 ETag，防在途旧 poll 回包把刚确认的告警刷回并倒退 ETag
function invalidateSnapshotPoll() {
  SNAP_SEQ = SNAP_APPLIED = Math.max(SNAP_SEQ, SNAP_APPLIED) + 1;
  SNAP_SIG = "";
  etagClear("snapshot.json");
}
let EVOK = false, EV_DAYS = 0, EV_INFLIGHT = 0, EV_REQ = 0, EV_PROM = null;
function evNeedDays() {
  if (!D) return 2;
  const r = tlRange();
  const back = Math.max(0, (NOW - r.t0) / 86400);
  if (back <= 1.5) return 2;
  if (back <= 7) return 7;
  if (back <= 14) return 14;
  return 30;
}
function loadEvents(days = evNeedDays(), {force = false} = {}) {
  if (FRAME_DESTROYED) return Promise.resolve(false);
  const reqDays = Math.max(2, Math.min(30, Math.ceil(days || 2)));
  // 合并同窗口（或已覆盖该窗口）的在途请求，避免事件响应慢于 15s 轮询时每轮被作废（#509）
  if (!force && EV_PROM && EV_INFLIGHT >= reqDays) return EV_PROM;
  if (reqDays !== EV_DAYS) etagClear("events.json");
  const seq = ++EV_REQ, gen = FRAME_GEN, reqAc = FRAME_AC;
  EV_INFLIGHT = reqDays;
  const p = (async () => {
    try {
      // 提交资格前置到 etagFetch：旧响应绝不推进 ETag，避免正文被丢弃却卡死在 304
      const res = await etagFetch(projUrl(`events.json?days=${reqDays}`), "events.json", reqAc ? {signal: reqAc.signal} : undefined, () => !FRAME_DESTROYED && gen === FRAME_GEN && seq === EV_REQ);
      if (FRAME_DESTROYED || gen !== FRAME_GEN || res.stale || seq !== EV_REQ) return false;
      if (!res.notModified) EV = res.body;
      EVOK = true;
      EV_DAYS = reqDays;
      return !res.notModified;
    } catch (e) {
      if (!FRAME_DESTROYED && gen === FRAME_GEN && !reqAc?.signal?.aborted && seq === EV_REQ) EVOK = false;
      return false; /* 取不到就不标空档原因 */
    } finally {
      if (gen === FRAME_GEN && seq === EV_REQ) { EV_INFLIGHT = 0; EV_PROM = null; }
    }
  })();
  EV_PROM = p;
  return p;
}
function onEventsLoaded(changed) {
  if (FRAME_DESTROYED || !D || !changed) return;
  if (FMENU === "tlhost" && filterMenuStillValid()) { PENDING = true; return; }
  drawTimeline();
  // 若已展开的任务明细依赖的在跑 occ ETA 发生变化，同步更新「推演待更新」等文案
  if (document.getElementById("jdet-body") && runOccSig(EV) !== JDET_OCC_SIG) {
    invalidateSectionName("jobs");
    if (TL.d || editing("jdet-body") || FMENU === "gfilt") PENDING = true;
    else patchJobDetails();
  }
}
function ensureEvents() {
  if (!LIVE || !D || (!EVOK && !EV_INFLIGHT)) return;     // 拖着往前看超出已取的天数时也马上去取、取到就画（#650），不等松手
  const need = evNeedDays();
  if (need > EV_DAYS && need > EV_INFLIGHT) {
    loadEvents(need).then(onEventsLoaded);
  }
}
const SNAP_POLL_URL = "snapshot.json?lite=1";
async function poll(signal) {
  if (FRAME_DESTROYED || !LIVE) return;
  if (!frameVisible()) {
    if (signal) lastPollOk = 0;                      // 隐藏期间主动采集完成：切回时立即补拉
    return;
  }
  const seq = ++SNAP_SEQ, gen = FRAME_GEN, reqAc = FRAME_AC, expectPid = PROJ_ID;
  const was = OFFLINE, genTs = NOW, wasNull = !D, annSnap = JSON.stringify(D?.announcements ?? null);
  const prevJobsRev = D?.revisions?.jobs, prevResRev = D?.revisions?.resources;
  let unchanged = false, bodyChanged = false;
  try {
    const reqOpt = signal || reqAc?.signal ? {signal: signal || reqAc.signal} : undefined;
    const res = await etagFetch(projUrl(SNAP_POLL_URL), "snapshot.json", reqOpt, () => !FRAME_DESTROYED && gen === FRAME_GEN && seq >= SNAP_APPLIED);
    if (FRAME_DESTROYED || gen !== FRAME_GEN || res.stale || seq < SNAP_APPLIED) return;
    if (!res.notModified && res.body?.id && expectPid && res.body.id !== expectPid) return;
    SNAP_APPLIED = seq;
    OFFLINE = pollNet(null);
    lastPollOk = Date.now();
    if (res.notModified) {
      unchanged = true;
    } else {
      const nextBody = res.body;
      const nextStruct = pgDataStructKey(nextBody);
      if (nextStruct && D && nextStruct === PG_DATA_STRUCT_KEY) {
        const spanEnd = d => { const sp = d?.spans; return sp?.length ? sp[sp.length - 1]?.[1] : null; };
        bodyChanged = nextBody.generated !== D.generated || spanEnd(nextBody) !== spanEnd(D);
        SNAP_SIG = "";
        if (bodyChanged) setData(nextBody);
      } else {
        const prevSig = SNAP_SIG || (D ? JSON.stringify(D) : "");
        const nextSig = JSON.stringify(nextBody);
        bodyChanged = nextSig !== prevSig;
        SNAP_SIG = nextSig;
        if (bodyChanged) setData(nextBody);
      }
    }
  } catch (e) {
    if (FRAME_DESTROYED || gen !== FRAME_GEN || signal?.aborted || reqAc?.signal?.aborted || seq < SNAP_APPLIED) return;
    const isInitial = !D && SWITCH_LOADING;
    OFFLINE = pollNet(e, poll, isInitial ? {initial: true} : undefined);
    if (isInitial) {
      if (NET_STATE === "soft") {
        SWITCH_ERR = "";
        SWITCH_MSG = OFFLINE || "";
      } else {
        SWITCH_MSG = "";
        SWITCH_ERR = OFFLINE || e?.message || String(e);
      }
      render();
      tellTop();
      return;
    }
  }
  if (FRAME_DESTROYED || gen !== FRAME_GEN) return;
  if (NOW !== genTs || OFFLINE !== was) tellTop();
  const hasNew = !unchanged && (NOW !== genTs || bodyChanged);
  const annChanged = !unchanged && JSON.stringify(D?.announcements ?? null) !== annSnap;
  const evMiss = !EVOK && !OFFLINE;                  // 上次事件没取到、这次连上了：补取
  const needDraw = hasNew || annChanged || OFFLINE !== was || PENDING || Date.now() - lastDraw > 60000;
  if (needDraw) {
    if (wasNull && D) {
      const sy = PENDING_RESTORE_SCROLL != null ? PENDING_RESTORE_SCROLL : SS.get("scroll", 0);
      PENDING_RESTORE_SCROLL = null;
      syncPageTitle();
      render();
      window.scrollTo(0, sy);
      lastDraw = Date.now();
      if (D?.lite && SS.get("jobsOpen", false)) loadJobsPage();
    } else if (TL.d) {
      PENDING = true;
    } else {
      redraw();
    }
  }
  if (!unchanged && bodyChanged && D?.lite && !wasNull) {
    const jobsRevChanged = prevJobsRev !== D.revisions?.jobs;
    const resRevChanged = prevResRev !== D.revisions?.resources;
    if (jobsRevChanged && JDET_NET.loaded && (document.querySelector?.("details.jobs")?.open || SS.get("jobsOpen", false))) {
      loadJobsPage({silent: true});
    }
    if (jobsRevChanged && tlWantsFullHist()) {
      ensureTlFullHist();
    }
    if (jobsRevChanged && tlWantsOccHist()) {
      ensureTlOccHist();
    }
    if (resRevChanged && resAreaActive()) {
      maybeLoadResources();
    }
  }
  // 异步刷新 events.json，到达后仅局部 drawTimeline()，不再串行 await 阻塞快照 UI 更新（#519）
  // occ 与独立事件存储不受本项目 content_rev 覆盖，始终沿用 ETag / 304 独立条件轮询；无变化返回 304 不重绘。
  if (signal) etagClear("events.json");
  if (D && (!OFFLINE || signal || evMiss)) loadEvents(evNeedDays(), {force: !!signal}).then(onEventsLoaded);
}
function collectNow(fresh) {
  const gen = FRAME_GEN;
  return triggerAsyncCollect(
    fresh,
    () => { if (FRAME_DESTROYED || gen !== FRAME_GEN) return; rerender(); lastDraw = Date.now(); tellTop(); },
    sig => (FRAME_DESTROYED || gen !== FRAME_GEN ? Promise.resolve() : poll(sig)),
    PROJ_BASE,
  );
}
// 嵌在看板里：看板顶栏显示这里的更新时间、采集中与连不上的提示（经 embedState 取），立即采集也由看板调 collectNow
function embedState() { return {now: NOW, offline: OFFLINE, offlineKind: NET_STATE, busy: BUSY}; }
function tellTop() { if (EMBED) try { parent.frameChanged?.(); } catch (e) {} }
function syncPageTitle() {
  if (typeof document === "undefined") return;
  const title = D?.title || (SWITCH_LOADING ? SWITCH_TITLE : "");
  document.title = (title ? `${title} · ` : "") + "labmon";
}
function onPageLangChange(pref, eff, opts) {
  if (FRAME_DESTROYED) return;
  const wantReload = !!(opts?.reload && LIVE);
  if (EMBED && !frameVisible()) {
    PENDING_SYNC.lang = {pref: pref ?? langPref(), eff: eff ?? langResolved()};
    if (wantReload) PENDING_SYNC.reload = true;
    return;
  }
  syncPageTitle();
  if (typeof helpTipClose === "function") helpTipClose();
  clearSections();
  rerender();
  if (wantReload) reloadPageLangData();
}
window.langSyncFromParent = (pref, resolved, reload = false) => {
  window.projectFrame({type: "sync", lang: {pref, eff: resolved}, reload: !!reload});
};
announceBind(() => { if (!FRAME_DESTROYED) { invalidateSectionName("ann"); rerender(); } });
langBind((pref, eff, opts) => onPageLangChange(pref, eff, opts));
function first() { syncPageTitle(); render(); window.scrollTo(0, SS.get("scroll", 0)); tellTop(); }
if (LIVE) { first(); POLL_CTL = visPoll(poll, 15000, frameVisible); loadEvents().then(onEventsLoaded); if (D?.lite && SS.get("jobsOpen", false)) loadJobsPage(); }      // 首屏同步渲染不等待 events.json（存储已在快照 storage 中，#509），到达后仅局部重绘时间线
else { first(); pgTimeout(() => { saveView(); location.reload(); }, (D?.refresh || 60) * 1000); }
