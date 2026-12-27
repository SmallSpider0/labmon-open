/* ---------- 时间线（GPU 利用率、主机事件带、车道；可拖动、缩放） ---------- */
const GAP_S = 600;
const EPH_NEW_INST_RE = /(?:新实例上线|已注册)/;
const EV_WAIT_SHORT_SPAN = 3600;
let EV = {events: {}, occ: {}, colors: {}, person_colors: {}};   // 经 serve 打开时取 events.json：主机时间线事件（可选顶层 global_events 放项目级全局指令）、同机别的项目的占用、项目色与脱敏无碰撞人员色（本项目的存储在快照的 storage）；二分与区间索引原语复用 common.js 的 IV_SHORT_SPAN / lbNum / ubNum / buildIvIndex / queryIvIndex
function evMaxWaitDt(e) {
  if (!Array.isArray(e.dt) || !e.dt.length) return Number.isFinite(e.first_t) ? Math.max(0, e.t - e.first_t) : 0;
  let mx = 0;
  for (let i = 0; i < e.dt.length; i++) {
    const d = e.dt[i];
    if (typeof d === "number" && Number.isFinite(d) && d > mx) mx = d;
  }
  return mx;
}
// 一次性为合并后的主机事件列表建立时间升序与按车道/种类分桶预索引
function buildEvIndex(raw) {
  PG_PERF_STATS.evIndexBuilds += 1;
  const src = Array.isArray(raw) ? raw : [];
  let sorted = true;
  for (let i = 1; i < src.length; i++) {
    if ((src[i]?.t || 0) < (src[i - 1]?.t || 0)) { sorted = false; break; }
  }
  const events = sorted ? src : [...src].sort((a, b) => (a.t || 0) - (b.t || 0));
  const times = new Array(events.length);
  const qendByLane = new Map(), waitRawByLane = new Map();
  const ephUps = [], ephUpTimes = [];
  const borrowAsks = [], borrowAskTimes = [];
  const borrowReturnTs = new Set();
  for (let i = 0; i < events.length; i++) {
    const e = events[i];
    const et = e.t || 0;
    times[i] = et;
    if (e.kind === "host_up" && (e.same_inst === false || (e.same_inst == null && EPH_NEW_INST_RE.test(e.msg || "")))) {
      ephUps.push(e);
      ephUpTimes.push(et);
    } else if (e.kind === "borrow" && e.act === "return") {
      borrowAsks.push(e);
      borrowAskTimes.push(et);
    } else if (e.kind === "borrow_return") {
      borrowReturnTs.add(et);
    } else if (e.root && e.queue) {
      const lk = e.root + "\0" + e.queue;
      if (e.kind === "qend") {
        let q = qendByLane.get(lk);
        if (!q) qendByLane.set(lk, q = {events: [], times: []});
        q.events.push(e);
        q.times.push(et);
      } else if (e.kind === "wait") {
        let w = waitRawByLane.get(lk);
        if (!w) waitRawByLane.set(lk, w = {events: [], times: [], maxSpan: 0, longItems: []});
        const span = evMaxWaitDt(e);
        if (span <= EV_WAIT_SHORT_SPAN) {
          w.events.push(e);
          w.times.push(et);
          if (span > w.maxSpan) w.maxSpan = span;
        } else {
          w.longItems.push({t0: et - span, t1: et, e});
        }
      }
    }
  }
  const waitByLane = new Map();
  for (const [lk, w] of waitRawByLane) {
    waitByLane.set(lk, {
      events: w.events,
      times: w.times,
      maxSpan: w.maxSpan,
      longIdx: w.longItems.length ? buildIvIndex(w.longItems, Infinity) : null,
    });
  }
  return {events, times, qendByLane, waitByLane, ephUps, ephUpTimes, borrowAsks, borrowAskTimes, borrowReturnTs};
}
let EV_SOLO_CACHE = null;
function getEvIndex(h, dcArg = null) {
  if (dcArg?.evIdxByHost) {
    let idx = dcArg.evIdxByHost.get(h);
    if (!idx) {
      const local = EV.events?.[h] || [], glob = EV.global_events;
      const merged = !glob || !glob.length ? local : !local.length ? glob : [...local, ...glob];
      idx = buildEvIndex(merged);
      dcArg.evIdxByHost.set(h, idx);
    }
    return idx;
  }
  const local = EV.events?.[h] || [], glob = EV.global_events || [];
  const ll = local.length, gl = glob.length;
  const lf = ll ? local[0] : null, llast = ll ? local[ll - 1] : null;
  const gf = gl ? glob[0] : null, glast = gl ? glob[gl - 1] : null;
  if (!EV_SOLO_CACHE || EV_SOLO_CACHE.evRef !== EV) EV_SOLO_CACHE = {evRef: EV, byHost: new Map()};
  let cached = EV_SOLO_CACHE.byHost.get(h);
  if (cached && cached.local === local && cached.ll === ll && cached.lf === lf && cached.llast === llast
      && cached.glob === glob && cached.gl === gl && cached.gf === gf && cached.glast === glast) {
    return cached.idx;
  }
  const merged = !gl ? local : !ll ? glob : [...local, ...glob];
  const idx = buildEvIndex(merged);
  EV_SOLO_CACHE.byHost.set(h, {local, ll, lf, llast, glob, gl, gf, glast, idx});
  return idx;
}
const evs = (h, dcArg = null) => getEvIndex(h, dcArg).events;
tlInit({get: (k, d) => LS.get(k, d), set: (k, v) => LS.set(k, v), now: () => NOW, draw: () => drawTimeline(),
  onDragEnd: () => { if (PENDING && frameVisible()) redraw(); },
  all: () => { const js = realJobsOf(D), t0s = [...js.map(jobT0).filter(Boolean), ...(D.attempts || []).map(x => x.t0)]; return tlSpan(t0s, t0s.length ? [...js.map(barT1).filter(Boolean), ...(D.hosts || []).map(h => expiryOf(h, NOW)?.t).filter(Boolean)] : []); },
  near: () => realJobsOf(D).map(j => [jobT0(j), barT1(j), j.status === "running" || j.status === "queued"])});

// 临时指令事件 → {act, okind, target, until, at, glob}：worker 记事件时就带这些字段；glob 是项目级的（所有主机，serve.proj_events 标的），
// 与这台单独下的同种指令各自配对增撤
const GLOB_KEY = "|__all__";
const AUTO_RET_S = 900;      // 到了约定时间，borrow.check 在之后那一轮工作台采集里下 drain：约定归还开始后这么久内起的 drain 算它
function ovrOf(e) {
  return e.act ? {act: e.act, okind: e.okind, target: e.target || null, until: e.until, at: e.at, glob: !!e.glob} : null;
}
// 项目页两层缓存与跨刷新分道记忆（#1625、#1744）：两层缓存内核复用 common.js 的 createTlCache / tlEnsureDataCache / tlEnsureVpCache
// 1) PG_DATA_CACHE（数据变化层）：仅在快照/事件/语言/视图模式变化时重建，平移与缩放直接命中；
// 2) PG_VP_CACHE（视口变化层）：缓存像素坐标、tlBuildRowLayout 聚合簇与裁剪结果，仅随 dataRev 或视口几何重算；
// 3) PG_TRACK_MEM：跨快照刷新记忆稳定任务键对应的视觉分道，供 tlPack 粘性复用。
const PG_TRACK_MEM = new Map();
const PG_TL_CACHE = createTlCache();
let PG_DATA_CACHE = null;
let PG_VP_CACHE = PG_TL_CACHE.vp;
function pgEvSig(ev) {
  if (!ev || typeof ev !== "object") return [];
  const snap = [];
  const glob = Array.isArray(ev.global_events) ? ev.global_events : null;
  snap.push(["__g", glob, glob ? glob.length : -1, glob && glob.length ? glob[0] : null, glob && glob.length ? glob[glob.length - 1] : null]);
  const evsMap = ev.events || {};
  for (const k of Object.keys(evsMap).sort()) {
    const arr = evsMap[k];
    if (!Array.isArray(arr)) continue;
    snap.push(["e:" + k, arr, arr.length, arr.length ? arr[0] : null, arr.length ? arr[arr.length - 1] : null]);
  }
  const occMap = ev.occ || {};
  for (const k of Object.keys(occMap).sort()) {
    const arr = occMap[k];
    if (!Array.isArray(arr)) continue;
    snap.push(["o:" + k, arr, arr.length, arr.length ? arr[0] : null, arr.length ? arr[arr.length - 1] : null]);
  }
  return snap;
}
function pgEvSigSame(a, b) {
  if (!a || !b || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i++) {
    if (a[i][0] !== b[i][0] || a[i][1] !== b[i][1] || a[i][2] !== b[i][2] || a[i][3] !== b[i][3] || a[i][4] !== b[i][4]) return false;
  }
  return true;
}
function pgLaneSig(d) {
  const ls = typeof tlLanesOf === "function" ? tlLanesOf(d) : (d?.lanes || []);
  let s = `${ls.length}`;
  for (let i = 0; i < ls.length; i++) {
    const l = ls[i];
    s += `|${l.id}:${l.host || ""}:${l.away || ""}:${l.paused || ""}:${l.waiting || ""}:${l.stuck || ""}:${l.dep || ""}:${l.alive ? 1 : 0}:${l.managed ? 1 : 0}:${l.unfinished || 0}`;
  }
  return s;
}
function pgReuseDataCacheNow(dc, spTail) {
  if (dc.now === NOW && dc.dRef === D) return;
  const nowChanged = dc.now !== NOW;
  dc.dRef = D;
  dc.now = NOW;
  dc.spTail = spTail;
  if (!nowChanged) return;
  const dirtyHosts = new Set();
  for (const [hid, hb] of dc.hostBands) {
    if (hb.hasOpenEnd) { dc.hostBands.delete(hid); dirtyHosts.add(hid); }
  }
  for (const [cKey, entry] of dc.gapsMetaByLane) {
    const hitDirty = dirtyHosts.size > 0 && entry.hosts.some(id => dirtyHosts.has(id));
    const hitNextGap = entry.nextGapAt != null && NOW >= entry.nextGapAt;
    if (entry.hasNowOrFuture || hitNextGap || hitDirty) {
      dc.gapsByLane.delete(cKey);
      dc.gapsMetaByLane.delete(cKey);
    }
  }
}
function ensurePgDataCache() {
  const mode = typeof tlMode === "function" ? tlMode() : "lane";
  const lang = typeof langResolved === "function" ? langResolved() : "zh-CN";
  const evSig = pgEvSig(EV);
  const laneSig = pgLaneSig(D);
  const structKey = pgDataStructKey(D);
  const jLen = tlJobsOf(D).length, lLen = D?.lanes?.length || 0, aLen = D?.attempts?.length || 0;
  const tlHistVer = TL_FULL_HIST.ver;
  const tlOccHistVer = typeof TL_OCC_HIST !== "undefined" ? TL_OCC_HIST.ver : 0;
  const spLen = D?.spans?.length || 0, spTail = spLen ? (D.spans[spLen - 1]?.[1] ?? 0) : 0;
  let evSame = false;
  const dc = tlEnsureDataCache(
    PG_TL_CACHE,
    cur => {
      evSame = cur.evRef === EV && pgEvSigSame(cur.evSig, evSig);
      const fullSame = evSame && cur.mode === mode && cur.lang === lang
        && cur.tlHistVer === tlHistVer && cur.tlOccHistVer === tlOccHistVer && cur.laneSig === laneSig
        && cur.jLen === jLen && cur.lLen === lLen && cur.aLen === aLen && cur.spLen === spLen;
      const heartbeatHit = fullSame && !!structKey && cur.structKey === structKey;
      return fullSame && (heartbeatHit || (cur.dRef === D && cur.now === NOW && cur.spTail === spTail));
    },
    (rev, prev) => {
      PG_PERF_STATS.depEdgeBuilds++;
      const hostById = new Map((D?.hosts || []).map(h => [h.id, h]));
      const lanesByHost = new Map();
      for (const l of (typeof tlLanesOf === "function" ? tlLanesOf(D) : (D?.lanes || []))) {
        let arr = lanesByHost.get(l.host);
        if (!arr) lanesByHost.set(l.host, arr = []);
        arr.push(l);
      }
      const jobIds = new Set(), failedJobIds = new Set(), jobsById = new Map();
      for (const j of D?.jobs || []) {
        if (!j || !j.id) continue;
        jobIds.add(j.id);
        if (!jobsById.has(j.id)) jobsById.set(j.id, j);
        if (j.status === "failed") failedJobIds.add(j.id);
      }
      const edges = depEdges(D);
      const depFwd = depNext(edges);
      const depRev = depNext(edges.map(([a, b]) => [b, a]));
      const runEtaIdx = buildRunEtaIndex();
      return {
        rev,
        dRef: D, evRef: EV, now: NOW, mode, lang, structKey, dataVer: PG_DATA_VER,
        evSig, laneSig, tlHistVer, tlOccHistVer, jLen, lLen, aLen, spLen, spTail,
        hostById, lanesByHost, awayLanesByHost: null, extraHosts: null,
        rowSplit: new Map(),
        jobIds, failedJobIds, jobsById,
        edges, depFwd, depRev,
        runEtaIdx,
        evIdxByHost: evSame && prev?.evIdxByHost ? prev.evIdxByHost : new Map(),
        hostBands: new Map(),
        tasksByLaneHost: new Map(),
        packsByLaneHost: new Map(),
        gapsByLane: new Map(),
        gapsMetaByLane: new Map(),
        gapPlans: new WeakMap(),
      };
    },
    cur => pgReuseDataCacheNow(cur, spTail),
  );
  PG_DATA_CACHE = dc;
  PG_VP_CACHE = PG_TL_CACHE.vp;
  return dc;
}
function ensurePgVpCache(c, dataRev) {
  const vp = tlEnsureVpCache(PG_TL_CACHE, dataRev, c);
  PG_VP_CACHE = vp;
  return vp;
}
const tlGetCacheStats = () => ({
  dataRev: PG_TL_CACHE.dataRev,
  vpRev: PG_TL_CACHE.vpRev,
  dataHits: PG_TL_CACHE.dataHits,
  vpHits: PG_TL_CACHE.vpHits,
  sigChecks: PG_TL_CACHE.sigChecks,
});

// ① 主机事件区间纯数据函数（无 DOM/SVG、无全局 D/EV/NOW 耦合，#1625）：
// 还原掉线、临时主机空窗、暂停/恢复、drain、软/硬截止、借用归还合并与未采集区间，严格分离 deadline_soft 与硬停摆。
function buildHostEventBands({events, evIdx = null, host = null, spans = [], now = 0, returningEta = null}) {
  const iv = [], ticks = [], E = Array.isArray(events) ? events : (evIdx?.events || []);
  const isEph = !!(host && isEphemeralHost(host)) || E.some(ev => !!ev["ephemeral"]);
  const isSameEphUp = (d, u) => {
    if (u.same_inst != null) return !!u.same_inst;
    if (d.instance_id && u.instance_id) return d.instance_id === u.instance_id;
    return (u.msg || "").includes("恢复");
  };
  let down = null, closed = null;
  const pushEphOff = (t0, t1, text) => { if (t1 > t0) iv.push({k: "ephoff", t0, t1, p: 1.5, short: t("member.page_ev_ephoff"), text}); };
  for (const e of E) {
    if (e.kind === "host_down" && !down) {
      if (closed) { pushEphOff(closed.t, e.t, t("member.page_ev_ephoff_rng_msg", {t0: ts(closed.t), t1: ts(e.t), msg: closed.msg})); closed = null; }
      down = e;
    } else if (e.kind === "ephemeral_closed") {
      if (down) {
        if (isEph) {
          ticks.push({k: "eph_down", t: down.t, p: 2, short: t("member.page_ev_eph_down"), text: `${ts(down.t)} ${down.msg}`});
          pushEphOff(down.t, e.t, t("member.page_ev_ephoff_lost", {t0: ts(down.t), t1: ts(e.t), msg: down.msg}));
        } else {
          iv.push({k: "down", t0: down.t, t1: e.t, p: 0, short: t("member.page_ev_down"), text: t("member.page_ev_down_rng", {t0: ts(down.t), t1: ts(e.t), msg: down.msg})});
        }
        down = null;
      }
      closed = e;
    } else if (e.kind === "host_up") {
      if (down) {
        if (!isEph || isSameEphUp(down, e)) {
          iv.push({k: "down", t0: down.t, t1: e.t, p: 0, short: t("member.page_ev_down"), text: t("member.page_ev_down_rng", {t0: ts(down.t), t1: ts(e.t), msg: down.msg})});
        } else {
          ticks.push({k: "eph_down", t: down.t, p: 2, short: t("member.page_ev_eph_down"), text: `${ts(down.t)} ${down.msg}`});
          pushEphOff(down.t, e.t, t("member.page_ev_ephoff_new", {t0: ts(down.t), t1: ts(e.t)}));
        }
        down = null;
      } else if (closed) {
        pushEphOff(closed.t, e.t, t("member.page_ev_ephoff_rng_msg", {t0: ts(closed.t), t1: ts(e.t), msg: closed.msg}));
        closed = null;
      }
    } else if (e.kind === "container_new" && e.started)           // 本机发现时才记，按事件带的容器启动时刻 started 放；没有这个字段的旧事件不画
      ticks.push({k: "restart", t: e.started, p: 2, short: t("member.page_ev_restart"), text: `${ts(e.started)} ${e.msg}`});
    else if (e.kind === "renew" || e.kind === "relaunch" || e.kind === "interrupt" || e.kind === "void" || e.kind === "squeeze")
      ticks.push({k: "renew", t: e.t, p: 3, short: t({interrupt: "member.page_ev_interrupt", void: "member.page_ev_void", squeeze: "member.page_ev_squeeze"}[e.kind] || "member.page_ev_renew"), text: `${ts(e.t)} ${e.msg}`});
  }
  if (down) {
    if (isEph) {
      const upT = host && host.ok && host.started_at ? Math.min(now, host.started_at) : 0;
      const endT = upT > down.t ? upT : now;
      ticks.push({k: "eph_down", t: down.t, p: 2, short: t("member.page_ev_eph_down"), text: `${ts(down.t)} ${down.msg}`});
      pushEphOff(down.t, endT, upT > down.t
        ? t("member.page_ev_ephoff_new", {t0: ts(down.t), t1: ts(upT)})
        : t("member.page_ev_ephoff_since_lost", {t0: ts(down.t), msg: down.msg}));
    } else {
      iv.push({k: "down", t0: down.t, t1: now, p: 0, short: t("member.page_ev_down"), text: t("member.page_ev_down_since", {t0: ts(down.t), msg: down.msg})});
    }
  }
  if (closed) {
    const upT = host && host.ok && host.started_at ? Math.min(now, host.started_at) : 0;
    const endT = upT > closed.t ? upT : now;
    pushEphOff(closed.t, endT, upT > closed.t
      ? t("member.page_ev_ephoff_rng_msg", {t0: ts(closed.t), t1: ts(upT), msg: closed.msg})
      : t("member.page_ev_ephoff_since_msg", {t0: ts(closed.t), msg: closed.msg}));
  }
  const open = {};
  const emitOverride = (a, tsEnd, isOpen) => {
    const end = Math.min(tsEnd, a.until || tsEnd);
    if (a.k === "deadline") {
      if (a.at == null) {
        if (end > a.issueT) iv.push({k: "deadline_soft", p: 5.2, t0: a.issueT, t1: end, open: isOpen, noAt: true, borrow: false, lease: a.lease, maint: a.maint,
          short: a.softShort, text: `${ts(a.issueT)} → ${ts(end)} ${a.msg}\n${t("member.page_ev_deadline_noat_tip")}`});
        return;
      }
      if (!a.skipSoft && a.at > a.issueT) {
        const softEnd = Math.min(end, a.at);
        if (softEnd > a.issueT) iv.push({k: "deadline_soft", p: 5.2, t0: a.issueT, t1: softEnd, open: isOpen && end <= a.at, at: a.at, borrow: false, lease: a.lease, maint: a.maint,
          short: a.softShort, text: `${ts(a.issueT)} → ${ts(softEnd)} ${a.msg}\n${t("member.page_ev_deadline_soft_tip", {at: ts(a.at)})}`});
      }
      const hardT0 = Math.max(a.issueT, a.at);
      if (end > hardT0) iv.push({k: "deadline", p: 4, t0: hardT0, t1: end, open: isOpen, borrow: a.borrow, lease: a.lease, maint: a.maint, at: a.at,
        short: a.short, text: `${ts(hardT0)} → ${ts(end)} ${a.msg}` + (a.issueT < a.at ? `\n${t("member.page_ev_deadline_hard_tip", {at: ts(a.issueT)})}` : "")});
      return;
    }
    if (end > a.t0) iv.push({...a, t1: end, ...(isOpen ? {open: true} : {})});
  };
  const close = (key, tsEnd) => { emitOverride(open[key], tsEnd, false); delete open[key]; };
  for (const e of E.filter(e => e.kind === "override" || e.kind === "borrow_return")) {
    // 归还时 finish 直接删掉这台的临时指令文件，不记撤销：这台的指令到这里；项目级的（所有主机）不在那个文件里，照旧开着
    if (e.kind === "borrow_return") { Object.keys(open).filter(k => !k.endsWith(GLOB_KEY)).forEach(k => close(k, e.t)); continue; }
    const o = ovrOf(e); if (!o || o.okind === "focus" || o.okind === "guest") continue;     // 借来的主机只限项目，不挡放行
    const key = o.okind + "|" + (o.target || "") + (o.glob ? GLOB_KEY : "");
    if (open[key]) close(key, e.t);             // 同一指令被撤销、到期或被新的同类指令替换：区间到这里
    const borrow = o.okind === "deadline" && o.target === "borrow";      // 约定归还：到点以后才挡新任务（之前只挡跑不完的）
    const lease = o.okind === "deadline" && o.target === "lease";        // 外租短租机租期截止（提前 15 分钟安全缓冲）
    const maint = o.okind === "deadline" && String(o.target || "").startsWith("maint-");
    const at = o.okind === "deadline" && typeof o.at === "number" && Number.isFinite(o.at) && o.at > 0 ? o.at : null;
    if (o.act === "add") open[key] = o.okind === "deadline"
      ? {k: "deadline", issueT: e.t, until: o.until, at, borrow, lease, maint, skipSoft: borrow || lease, msg: e.msg,
          softShort: borrow ? t("member.page_ev_borrow_due") : lease ? t("member.page_ev_lease_due") : maint ? t("member.page_ev_maint_soft") : t("member.page_ev_renew_soft"),
          short: borrow ? t("member.page_ev_borrow_due") : lease ? t("member.page_ev_lease_due") : maint ? t("member.page_ev_maint_due") : t("member.page_ev_renew_due")}
      : {k: o.okind, t0: e.t, until: o.until, p: 4, borrow: false,
          short: o.okind === "drain" ? "drain" : o.okind === "pause" ? t("member.page_ev_pause_tgt", {tgt: o.target || ""}) : o.okind, text: `${ts(e.t)} ${e.msg}`};
  }
  const hasOpenEnd = !!(down || closed || Object.keys(open).length > 0);
  for (const a of Object.values(open)) emitOverride(a, now, true);
  // 借来的主机上要还时下的 drain：与约定归还区间重叠时合并为一条，避免标签叠字（#103）
  const hb = host?.borrow, who = hb?.holder || t("member.page_other_owner");
  const dls = iv.filter(x => x.borrow), meets = (a, b) => a.t0 <= b.t1 && b.t0 <= a.t1;
  const findBorrowAsk = (loT, hiT) => {
    if (evIdx) {
      const i = lbNum(evIdx.borrowAskTimes, loT);
      return i < evIdx.borrowAsks.length && evIdx.borrowAskTimes[i] <= hiT ? evIdx.borrowAsks[i] : null;
    }
    return E.find(e => e.kind === "borrow" && e.act === "return" && e.t >= loT && e.t <= hiT) || null;
  };
  const hasBorrowReturnAt = tsVal => evIdx ? evIdx.borrowReturnTs.has(tsVal) : E.some(e => e.kind === "borrow_return" && e.t === tsVal);
  for (const x of iv.filter(x => x.k === "drain")) {
    const ask = findBorrowAsk(x.t0 - 5, x.t0 + 120);
    const auto = !ask && dls.find(d => x.t0 >= d.t0 - 5 && x.t0 <= d.t0 + AUTO_RET_S);
    if (!ask && !auto) continue;
    const isNow = !!ask?.now;
    const end = x.open && hb?.returning && returningEta != null ? Math.max(now, returningEta) : null;
    const retHead = auto ? t("member.page_ev_ret_auto", {at: ts(x.t0)}) : t(isNow ? "member.page_ev_ret_stop_ask" : "member.page_ev_ret_drain_ask", {at: ts(x.t0)});
    const retTail = end && end > now ? "\n" + t("member.page_ev_ret_eta", {at: ts(end)}) : x.open ? "" : "\n" + t(hasBorrowReturnAt(x.t1) ? "member.page_ev_ret_done" : "member.page_ev_ret_end", {at: ts(x.t1)});
    Object.assign(x, {k: "ret", t1: end ?? x.t1, short: t(isNow ? "member.page_ev_ret_stop" : "member.page_ev_ret_drain"),
      text: retHead + t(isNow ? "member.page_ev_ret_stop_body" : "member.page_ev_ret_drain_body", {who}) + retTail});
    const d = dls.find(d => !d.merged && meets(d, x));
    if (!d) continue;
    d.merged = true;
    const first = d.t0 <= x.t0 + AUTO_RET_S;
    Object.assign(x, {t0: Math.min(x.t0, d.t0), t1: Math.max(x.t1, d.t1), short: first ? t("member.page_ev_ret_merge_first", {short: x.short}) : t("member.page_ev_ret_merge_later", {short: x.short, hm: tsHM(d.t0)}),
      text: t("member.page_ev_ret_merge_text", {at: ts(d.t0), who}) + "\n" + x.text});
  }
  iv.splice(0, iv.length, ...iv.filter(x => !x.merged));
  const sp = spans || [];
  for (let i = 1; i < sp.length; i++) if (sp[i][0] - sp[i - 1][1] > GAP_S)
    iv.push({k: "nospan", t0: sp[i - 1][1], t1: sp[i][0], p: 1, short: t("member.page_ev_nospan"), text: t("member.page_ev_nospan_tip", {t0: ts(sp[i - 1][1]), t1: ts(sp[i][0])})});
  for (const x of iv) if (x.k !== "ret") x.text = x.text.replace(/^(\S+ \S+)( 临时指令)/, (s, a, b) => `${a} → ${ts(x.t1)}${b}`);
  ticks.sort((a, b) => a.t - b.t);
  const tickTimes = ticks.map(x => x.t);
  const ivIdx = buildIvIndex(iv);
  return {iv, ticks, hasOpenEnd, ivIdx, tickTimes};
}
function hostBands(hid, dcArg = null) {
  const dc = dcArg || ensurePgDataCache();
  let hit = dc.hostBands.get(hid);
  if (hit) return hit;
  const host = dc.hostById.get(hid) || null;
  const hostLanes = dc.lanesByHost ? (dc.lanesByHost.get(hid) || []) : (D.lanes || []).filter(l => l.host === hid);
  const returningEta = host?.borrow?.returning
    ? Math.max(NOW, ...hostLanes.flatMap(l => jobsOf(l.id))
      .filter(j => j.status === "running" && j.eta_ts).map(j => j.eta_ts))
    : null;
  const evIdx = getEvIndex(hid, dc);
  hit = buildHostEventBands({events: evIdx.events, evIdx, host, spans: D.spans || [], now: NOW, returningEta});
  dc.hostBands.set(hid, hit);
  return hit;
}
// 精简等待/依赖单条原因中的长前置任务名列表与过长补充说明（复用 common.js 的 clipNames）
const GAP_TIP_MAX = 5;
function clipWaitWhy(s) {
  if (!s) return "";
  let txt = String(s).replace(/(等(?:的)?\s*)([^，；：\n（()）]+?)(?=\s*(?:跑完|跑失败|已失败|没跑|（|\(|；|$))/g, (_, pre, list) => {
    const items = list.split("、").map(x => x.trim()).filter(Boolean);
    return items.length > 3 ? pre + clipNames(items) : _;
  });
  txt = txt.replace(/([^、，；：\s（()）]+(?:、[^、，；：\s（()）]+){3,})/g, m => clipNames(m.split("、")));
  const ps = txt.split("；");
  if (ps.length > 3) txt = ps.slice(0, 2).join("；") + t("member.page_gap_why_more", {n: ps.length - 2});
  return txt.length > 160 ? txt.slice(0, 159) + "…" : txt;
}
function gapTip(g) {
  const head = t(g.future ? "member.page_gap_head_fut" : "member.page_gap_head", {t0: ts(g.a), t1: g.now ? t("member.page_now") : ts(g.b), dur: dur(g.b - g.a)});
  if (!g.why.length) return head + "\n" + t("member.page_gap_no_why");
  const lines = g.why.slice(0, GAP_TIP_MAX).map(x => x.text);
  if (g.why.length > GAP_TIP_MAX) lines.push(t("member.page_gap_more", {n: g.why.length - GAP_TIP_MAX}));
  return head + "\n" + lines.join("\n");
}
// 算力池/同盘共享车道停摆与软限流扫描线归因（#875/#1613）：按起止点、借入时刻（borrow.since）与归还时刻（returned）切分原子子区间，
// 仅当子区间内存在活跃消费机（joinAt <= s0 < leaveAt）且全员命中时才归因；软截止未到点（deadline_soft）绝不进入 POOL_OUTAGE_K，单消费机命中明确显示主机名
const POOL_OUTAGE_K = new Set(["down", "ephoff", "drain", "pause", "deadline", "ret"]);
const SOFT_LIMIT_K = new Set(["deadline_soft"]);
const DEAD_DEPS = new Set(["cycle", "failed", "missing"]);   // 与 worker.pure.DEAD_DEPS 同值
// ② 消费机可用性纯数据函数（无 DOM/SVG、无全局耦合，#875/#1613/#1625）：
// 计算各消费机参与窗口与停摆/软限流全员交集；软截止（deadline_soft）绝不进入 POOL_OUTAGE_K，单消费机命中保留主机名语义。
function computeConsumerAvailability({lane, hosts, getHostBands, a, b, hostById = new Map(), kindSet = POOL_OUTAGE_K, soft = false}) {
  if (!hosts?.length || b <= a) return {windows: {}, segments: []};
  const getH = id => hostById.get(id) || {id, label: id};
  const perHost = new Map(), joinAt = new Map(), leaveAt = new Map(), ptSet = new Set([a, b]);
  const windows = {};
  for (const id of hosts) {
    const h = getH(id);
    const sp = lane?.consumer_spans?.[id];
    const bs = sp?.[0] ?? h.borrow?.since;
    const jt = typeof bs === "number" && Number.isFinite(bs) ? bs : -Infinity;
    const r = sp?.[1] ?? (h.returned ?? h.borrow?.returned);
    const lt = typeof r === "number" && Number.isFinite(r) ? r : r ? -Infinity : Infinity;
    joinAt.set(id, jt);
    leaveAt.set(id, lt);
    windows[id] = [jt, lt];
    if (jt > a && jt < b) ptSet.add(jt);
    if (lt > a && lt < b) ptSet.add(lt);
    const bands = getHostBands(id) || {iv: []};
    const candIv = bands.ivIdx ? queryIvIndex(bands.ivIdx, a, b) : (bands.iv || []).filter(x => x.t0 < b && x.t1 > a);
    const raw = candIv.filter(x => kindSet.has(x.k))
      .map(x => ({t0: Math.max(a, x.t0), t1: Math.min(b, x.t1), k: x.k, p: x.p, short: x.short, borrow: x.borrow, lease: x.lease, maint: x.maint, noAt: x.noAt}))
      .sort((x, y) => (x.t0 - y.t0) || (x.p - y.p));
    perHost.set(id, raw);
    for (const x of raw) { ptSet.add(x.t0); ptSet.add(x.t1); }
  }
  const pts = [...ptSet].sort((x, y) => x - y);
  const scope = t(lane?.shared === DOMAIN_ID ? "member.page_out_scope_dom" : "member.page_out_scope_pool");
  const kLab = {down: t("member.page_ev_down"), ephoff: t("member.page_out_no_inst"), drain: "drain", pause: t("member.page_out_pause"), deadline: t("member.page_out_deadline"), ret: t("member.page_out_ret"), deadline_soft: t("member.page_out_soft")};
  const segs = [];
  for (let i = 0; i + 1 < pts.length; i++) {
    const s0 = pts[i], s1 = pts[i + 1];
    if (s1 <= s0) continue;
    const live = hosts.filter(id => joinAt.get(id) <= s0 && leaveAt.get(id) > s0);
    if (!live.length) continue;
    const ks = new Set(), parts = [], hits = [];
    let p = soft ? 5.2 : 4, okAll = true;
    for (const id of live) {
      const hit = perHost.get(id).filter(x => x.t0 <= s0 && x.t1 >= s1);
      if (!hit.length) { okAll = false; break; }
      const best = hit.sort((x, y) => x.p - y.p)[0];
      hits.push([id, best]);
      ks.add(best.k);
      p = Math.min(p, best.p);
      parts.push(`${hostShort(getH(id))} ${best.short}`);
    }
    if (!okAll) continue;
    const k = soft ? "deadline_soft" : ks.size === 1 ? [...ks][0] : "down";
    const noAt = soft && hits.every(([, h]) => !!h.noAt);
    const short = live.length === 1
      ? singleOutageShort(hits[0][0], hits[0][1], hostById)
      : t("member.page_out_short", {scope, kind: ks.size === 1 ? (kLab[k] || t("member.page_out_down")) : t("member.page_out_down")});
    const sig = `${k}\0${short}\0${live.length}\0${noAt ? 1 : 0}\0${parts.join("\0")}`;
    const prev = segs[segs.length - 1];
    if (prev && prev.t1 === s0 && prev.sig === sig) prev.t1 = s1;
    else segs.push({k, p, soft, noAt, t0: s0, t1: s1, short, sig, n: live.length, parts});
  }
  const segments = segs.map(s => ({k: s.k, p: s.p, ...(s.soft ? {soft: true} : {}), ...(s.noAt ? {noAt: true} : {}), t0: s.t0, t1: s.t1, short: s.short,
    text: s.n === 1
      ? t(s.soft ? (s.noAt ? "member.page_out_text_one" : "member.page_out_soft_text_one") : "member.page_out_text_one", {t0: ts(s.t0), t1: ts(s.t1), short: s.short})
        + (s.noAt ? `\n${t("member.page_ev_deadline_noat_tip")}` : "")
      : t(s.soft ? "member.page_out_soft_text" : "member.page_out_text", {t0: ts(s.t0), t1: ts(s.t1), short: s.short, n: s.n, parts: s.parts.join(t("member.page_list_sep"))})}));
  return {windows, segments};
}
function singleOutageShort(hid, item, hostById = null) {
  const hn = hostShort(hostById?.get(hid) || hostOf(hid));
  if (item.k === "deadline") {
    if (item.borrow) return t("member.page_out_host_borrow_due", {host: hn});
    if (item.lease) return t("member.page_out_host_lease_due", {host: hn});
    if (item.maint) return t("member.page_out_host_maint_due", {host: hn});
    return t("member.page_out_host_stopped", {host: hn});
  }
  if (item.k === "drain") return t("member.page_out_host_stopped", {host: hn});
  return t("member.page_out_host_any", {host: hn, kind: item.short});
}
function sharedBandSweep(hosts, a, b, l, hbCache, kindSet, soft = false, dcArg = null) {
  const dc = dcArg || ensurePgDataCache();
  const getHb = id => {
    if (hbCache?.has(id)) return hbCache.get(id);
    const r = hostBands(id, dc);
    hbCache?.set(id, r);
    return r;
  };
  return computeConsumerAvailability({lane: l, hosts, getHostBands: getHb, a, b, hostById: dc.hostById, kindSet, soft}).segments;
}
const sharedPoolOutages = (hosts, a, b, l, hbCache, dcArg = null) => sharedBandSweep(hosts, a, b, l, hbCache, POOL_OUTAGE_K, false, dcArg);
const sharedSoftLimits = (hosts, a, b, l, hbCache, dcArg = null) => sharedBandSweep(hosts, a, b, l, hbCache, SOFT_LIMIT_K, true, dcArg);
function deadDepJobs(l, kind, ctx = null) {
  const names = [], add = s => { const x = String(s || "").trim(); if (x && !names.includes(x)) names.push(x); };
  const allJobs = ctx?.allJobs || D?.jobs || [];
  const projId = ctx?.projectId ?? D?.id;
  const badSet = new Set(Object.keys(l.bad || {}));
  if (l.head) badSet.add(l.head);
  const blocked = (ctx?.laneJobs || jobsOf(l.id)).filter(j => badSet.has(j.id));
  for (const j of blocked) {
    const edges = Array.isArray(j.wait) && j.wait.length ? j.wait : Array.isArray(j.deps) ? j.deps : [];
    for (const d of edges) {
      if (!Array.isArray(d) || d.length < 2 || d[2] === "any") continue;
      const [proj, nm] = d;
      if (proj !== projId) continue;
      if (kind === "failed" && (ctx?.failedJobIds ? ctx.failedJobIds.has(nm) : allJobs.some(x => x.id === nm && x.status === "failed"))) add(nm);
      else if (kind === "missing" && !(ctx?.jobIds ? ctx.jobIds.has(nm) : allJobs.some(x => x.id === nm))) add(nm);
    }
  }
  if (!names.length && l.waiting) {
    const w = String(l.waiting);
    // 匹配 worker/deps.py 固定协议文本：「上游 <job> 跑失败」「等的 <job> 跑失败」「找不到(等的)? <job>」（用 Unicode 转义，中英界面均匹配后端中文协议）
    const m = kind === "failed"
      ? /\u4e0a\u6e38\s*(.+?)\s*\u8dd1\u5931\u8d25/.exec(w) || /\u7b49\u7684\s*(.+?)\s*\u8dd1\u5931\u8d25/.exec(w)
      : /\u627e\u4e0d\u5230(?:\u7b49\u7684)?\s*(.+?)(?:（|\(|；|，|$)/.exec(w);
    if (m) for (const part of m[1].split("、")) add(part);
  }
  return names;
}
function deadDepWhy(l, ctx = null) {
  const dep = l.dep, text = l.waiting ? clipWaitWhy(l.waiting) : "";
  if (dep === "failed") {
    const ups = deadDepJobs(l, "failed", ctx);
    const short = ups.length ? t("member.page_gap_dep_failed_job", {job: clipNames(ups, 2)}) : t("member.page_gap_dep_failed");
    return {k: "dep_failed", p: -1, short, text: text || short};
  }
  if (dep === "missing") {
    const ups = deadDepJobs(l, "missing", ctx);
    const short = ups.length ? t("member.page_gap_dep_missing_job", {job: clipNames(ups, 2)}) : t("member.page_gap_dep_missing");
    return {k: "dep_missing", p: -1, short, text: text || short};
  }
  const cyc = Array.isArray(l.cycles) ? l.cycles.filter(Boolean) : [];
  const short = l.win_deadlock ? t("member.page_gap_dep_win_dl")
    : cyc.length ? t("member.page_gap_dep_cycle_job", {job: clipNames(cyc, 2)})
    : t("member.page_gap_dep_cycle");
  return {k: "dep_cycle", p: -1, short, text: text || short};
}
// ③ 车道阻塞解释纯数据管线（无 DOM/SVG、无全局耦合，#1613/#1625）：
// 严格分离当前等待（explainCurrentWait）、历史事件解释（explainHistoricalGap）与分段渲染计划（buildGapVisualPlan）。
function explainCurrentWait(l, a, b, hb, histOutages, ctx = {}) {
  if (l.dep && DEAD_DEPS.has(l.dep)) return deadDepWhy(l, ctx);
  if (l.paused) {
    const pw = clipWaitWhy(l.paused), txt = t("member.page_lane_paused", {why: pw});
    return {k: "cur_paused", p: -0.5, short: txt, text: txt};
  }
  if (l.waiting || l.stuck) {
    const ww = clipWaitWhy(l.waiting || ""), sw = clipWaitWhy(l.stuck || "");
    const short = ww ? t("member.page_gap_wait_short", {why: ww}) : t("member.page_gap_stuck_short", {why: sw});
    const text = ww
      ? t("member.page_lane_waiting", {why: ww}) + (sw ? t(isHorizonStuckReason(l.stuck) ? "member.page_lane_horizon_turn" : "member.page_lane_stuck_turn", {why: sw}) : "")
      : sw;
    return {k: "cur_wait", p: -0.2, short, text};
  }
  const activePool = l.shared ? (histOutages || []).filter(x => !x.soft && x.t1 >= b) : [];
  if (activePool.length) {
    const best = [...activePool].sort((x, y) => (x.p - y.p) || (y.t1 - x.t1))[0];
    return {...best, p: -0.1};
  }
  const activeHost = (hb?.iv || []).filter(x => POOL_OUTAGE_K.has(x.k) && x.t0 < b && x.t1 >= b)
    .sort((x, y) => (x.p - y.p) || (y.t1 - x.t1))[0];
  if (activeHost) return {...activeHost, p: -0.1};
  if (l.alive || l.managed) {
    return {k: "cur_sched", p: 10, short: t("member.page_gap_wait_sched"), text: t("member.page_gap_wait_sched_tip")};
  }
  return {k: "cur_unknown", p: 10, short: t("member.page_gap_unknown"), text: t("member.page_gap_no_why_cur")};
}
const currentGapWhy = (l, a, b, hb, histOutages) => explainCurrentWait(l, a, b, hb, histOutages);
function explainHistoricalGap({lane, a, b, hostBands: hb, histOutages = [], softLimits = [], eventsByHost = {}, evIdxByHost = null, eventHosts = [], failedAttempts = [], faIdx = null, isEph = false, hostById = new Map()}) {
  PG_PERF_STATS.evGapScans += 1;
  const visit = () => { PG_PERF_STATS.evGapVisits += 1; };
  const out = [], waits = new Map(), lo = a - 120;
  const laneKey = lane.root && lane.queue ? lane.root + "\0" + lane.queue : "";
  const localEvCache = evIdxByHost ? null : new Map();
  const getIdx = id => {
    if (evIdxByHost && evIdxByHost[id]) return evIdxByHost[id];
    let idx = localEvCache.get(id);
    if (!idx) localEvCache.set(id, idx = buildEvIndex(eventsByHost[id] || []));
    return idx;
  };
  const getH = id => hostById.get(id) || {id, label: id};
  if (hb?.ivIdx) {
    for (const x of queryIvIndex(hb.ivIdx, a, b, visit)) out.push(x);
  } else {
    for (const x of hb?.iv || []) { visit(); if (x.t0 < b && x.t1 > a) out.push(x); }
  }
  if (hb?.tickTimes && hb?.ticks) {
    const tLo = lbNum(hb.tickTimes, a - 60), tHi = ubNum(hb.tickTimes, b);
    for (let i = tLo; i < tHi; i++) { visit(); const x = hb.ticks[i]; if (x.short) out.push(x); }
  } else {
    for (const x of hb?.ticks || []) { visit(); if (x.short && x.t >= a - 60 && x.t <= b) out.push(x); }
  }
  if (isEph && !out.some(x => x.k === "down" || x.k === "ephoff")) {
    const idx = getIdx(lane.host);
    const uLo = ubNum(idx.ephUpTimes, a), uHi = ubNum(idx.ephUpTimes, b + 60);
    if (uLo < uHi) {
      visit();
      const up = idx.ephUps[uLo];
      out.push({k: "ephoff", p: 1.5, t: up.t, short: t("member.page_ev_ephoff"), text: t("member.page_gap_eph_up", {at: ts(up.t), msg: up.msg})});
    }
  }
  const addWaitEvt = (e, hid) => {
    const hit = waitHitsIn(e, lo, b);
    if (!hit) return;
    const [cnt, latest, earliest] = hit;
    const why = clipWaitWhy(e.why || e.msg), key = e.reason_code || why, prev = waits.get(key);
    const name = e.sample_name || e.name || "";
    const approx = Number.isFinite(e.first_t) && (earliest > e.first_t || latest < e.t);
    if (prev) {
      if (latest >= prev.t) { prev.name = name; prev.why = why; }
      prev.approx ||= approx;
      prev.t = Math.max(prev.t, latest); prev.first = Math.min(prev.first, earliest); prev.n += cnt;
      if (hid) prev.hosts.add(hid);
    } else waits.set(key, {t: latest, first: earliest, name, why, approx, n: cnt, ...(hid ? {hosts: new Set([hid])} : {})});
  };
  const scanWaitLane = (idx, hid) => {
    const w = idx.waitByLane.get(laneKey);
    if (!w) return;
    const wLo = lbNum(w.times, lo), wHi = ubNum(w.times, b + w.maxSpan);
    for (let i = wLo; i < wHi; i++) { visit(); addWaitEvt(w.events[i], hid); }
    if (w.longIdx) {
      for (const item of queryIvIndex(w.longIdx, lo - 1e-6, b + 1e-6, visit)) addWaitEvt(item.e, hid);
    }
  };
  if (lane.shared) {
    for (const x of histOutages) out.push(x);
    for (const x of softLimits) out.push(x);
    let qend = null;
    if (laneKey) {
      for (const hid of eventHosts) {
        const idx = getIdx(hid);
        const q = idx.qendByLane.get(laneKey);
        if (q) {
          const qi = lbNum(q.times, lo);
          if (qi < q.events.length && q.times[qi] <= b) {
            visit();
            const qt = q.times[qi];
            if (!qend) qend = {t: qt, hosts: new Set([hid])};
            else { qend.t = Math.min(qend.t, qt); qend.hosts.add(hid); }
          }
        }
        scanWaitLane(idx, hid);
      }
    }
    if (qend) {
      const hs = [...qend.hosts].map(id => hostShort(getH(id)));
      out.push({p: 6, t: qend.t, short: t("member.page_gap_qend"), text: t("member.page_gap_qend_shared", {at: ts(qend.t), hosts: clipNames(hs, 3, t("member.page_unit_host"))})});
    }
    for (const w of waits.values()) {
      const hs = [...w.hosts].map(id => hostShort(getH(id)));
      const meta = [clipNames(hs, 3, t("member.page_unit_host")), w.n > 1 ? t("member.page_gap_wait_cnt", {n: w.approx ? "≈" + w.n : w.n}) : ""].filter(Boolean).join(" · ");
      out.push({p: 5, t: w.t, first: w.first, short: t("member.page_gap_wait_short", {why: w.why}), text: t("member.page_gap_wait_text", {at: ts(w.t), name: w.name ? " " + w.name : "", why: w.why}) + (meta ? t("member.page_paren", {text: meta}) : "")});
    }
  } else {
    if (laneKey) {
      const idx = getIdx(lane.host);
      const q = idx.qendByLane.get(laneKey);
      if (q) {
        const qLo = lbNum(q.times, lo), qHi = ubNum(q.times, b);
        for (let i = qLo; i < qHi; i++) {
          visit();
          out.push({p: 6, t: q.times[i], short: t("member.page_gap_qend"), text: t("member.page_gap_qend_one", {at: ts(q.times[i])})});
        }
      }
      scanWaitLane(idx, "");
    }
    for (const w of waits.values()) {
      out.push({p: 5, t: w.t, first: w.first, short: t("member.page_gap_wait_short", {why: w.why}), text: t("member.page_gap_wait_text", {at: ts(w.t), name: w.name ? " " + w.name : "", why: w.why}) + (w.n > 1 ? t("member.page_paren", {text: t("member.page_gap_wait_cnt", {n: w.approx ? "≈" + w.n : w.n})}) : "")});
    }
  }
  const fa = faIdx ? queryIvIndex(faIdx, a, b, visit) : (failedAttempts || []).filter(x => { visit(); return x.t1 > a && x.t0 < b; });
  if (fa.length) {
    let maxFaT = -Infinity;
    for (let i = 0; i < fa.length; i++) { const t1 = fa[i].t1 || 0; if (t1 > maxFaT) maxFaT = t1; }
    out.push({p: 5.5, t: maxFaT, short: t("member.page_gap_fail_short", {n: fa.length}), text: t("member.page_gap_fail_text", {n: fa.length, list: [...new Set(fa.map(x => x.name))].slice(0, 4).join(t("member.page_list_sep")) + (fa.length > 4 ? t("member.page_etc") : "")})});
  }
  const seen = new Set();
  return out.sort((x, y) => (x.p - y.p) || ((y.t ?? y.t1 ?? 0) - (x.t ?? x.t1 ?? 0))).filter(x => !seen.has(x.text) && seen.add(x.text));
}
function explainLaneGap(input) {
  const hist = explainHistoricalGap(input);
  if (input.nowFlag) {
    const cur = explainCurrentWait(input.lane, input.a, input.b, input.hostBands, input.histOutages, input.deadDepCtx);
    return [cur, ...hist.filter(x => x.text !== cur.text)];
  }
  return hist;
}
// 纯数据分段展示计划（把 segNonIvEvents 软截止段内非区间等待事件优先等归因规则彻底移出 laneRow SVG 绘制，#1625）：
// 数据层保留全部未覆盖分段与其候选解释 event，视口层再按当前裁剪宽度选取最宽可见未覆盖分段放标签（#1625 R1）。
function buildGapVisualPlan(g) {
  const top1 = g.why?.[0] || null;
  if (g.now || g.future) return {mode: "single", item: top1, segments: []};
  const segs = gapSegs(g);
  if (!segs.length) return {mode: "single", item: top1, segments: []};
  const fb = (g.why || []).find(x => !(x.t0 != null && x.t1 != null && x.t1 > x.t0) && !["restart", "renew", "eph_down"].includes(x.k)) || null;
  const segments = [];
  for (const seg of segs) {
    if (!seg.item) {
      const event = segNonIvEvents(g, seg.t0, seg.t1, Infinity)[0] || fb;
      segments.push({t0: seg.t0, t1: seg.t1, item: null, isSoft: false, events: [], label: "", tipItems: [], event});
      continue;
    }
    const k = seg.item.k, isSoft = !!(seg.item.soft || k === "deadline_soft");
    const segEvs = isSoft ? segNonIvEvents(g, seg.t0, seg.t1, seg.item.p) : [];
    const label = segEvs.length ? segEvs[0].short : seg.item.short;
    const tipSeen = new Set();
    const tipItems = [...segEvs, seg.item].filter(x => !tipSeen.has(x.text) && tipSeen.add(x.text));
    segments.push({t0: seg.t0, t1: seg.t1, item: seg.item, isSoft, events: segEvs, label, tipItems, event: null});
  }
  return {mode: "segments", item: top1, segments};
}
function pickVisibleWidestGap(plan, c, xa, xb, usedEv) {
  let best = null;
  for (const seg of plan.segments) {
    if (seg.item) continue;
    const sx0 = Math.max(xa, c.cl(seg.t0)), sx1 = Math.min(xb, c.cl(seg.t1)), sw = sx1 - sx0;
    if (sw <= 0) continue;
    if (!best || sw > best.sw) best = {sx0, sx1, sw, event: seg.event || null};
  }
  if (!best || best.sw <= 34) return null;
  if (best.event && usedEv.has(best.event)) return null;
  return best;
}
function gapSegs(g) {
  const ivs = g.why.filter(x => x.t0 != null && x.t1 != null && x.t1 > x.t0 && x.t0 < g.b && x.t1 > g.a);
  if (!ivs.length) return [];
  const ptSet = new Set([g.a, g.b]);
  for (const x of ivs) { ptSet.add(Math.max(g.a, x.t0)); ptSet.add(Math.min(g.b, x.t1)); }
  const pts = [...ptSet].sort((x, y) => x - y);
  const segs = [];
  for (let i = 0; i + 1 < pts.length; i++) {
    const s0 = pts[i], s1 = pts[i + 1];
    if (s1 <= s0) continue;
    const hit = ivs.filter(x => x.t0 <= s0 && x.t1 >= s1).sort((x, y) => (x.p - y.p) || (y.t1 - x.t1));
    const best = hit[0] || null;
    const sig = best ? `${best.k || ""}\0${best.short || ""}` : "";
    const prev = segs[segs.length - 1];
    if (prev && prev.t1 === s0 && prev.sig === sig) prev.t1 = s1;
    else segs.push({t0: s0, t1: s1, item: best, sig});
  }
  return segs;
}
function segNonIvEvents(g, s0, s1, maxP) {
  const clamp = v => Math.max(g.a, Math.min(g.b, v));
  return g.why.filter(x => {
    if ((x.t0 != null && x.t1 != null && x.t1 > x.t0) || ["restart", "renew", "eph_down"].includes(x.k)) return false;
    if (x.p >= maxP) return false;
    const e0 = clamp(x.first ?? x.t ?? g.a), e1 = clamp(x.t ?? x.first ?? g.b);
    return e0 <= s1 && e1 >= s0;
  });
}
// 闭区间返回次数、末时刻与首时刻。旧 dt 数据和备份滚出 30 天窗口后可删逐点分支。
function waitHitsIn(e, lo, hi) {
  if (Array.isArray(e.dt) && e.dt.length) {
    let n = 0, latest = -Infinity, earliest = Infinity;
    for (const d of e.dt) {
      if (typeof d !== "number" || !Number.isFinite(d) || d < 0) continue;
      const ti = e.t - d;
      if (ti >= lo && ti <= hi) { n++; if (ti > latest) latest = ti; if (ti < earliest) earliest = ti; }
    }
    return n ? [n, latest, earliest] : null;
  }
  const start = Number.isFinite(e.first_t) ? Math.min(e.t, e.first_t) : e.t;
  const a = Math.max(start, lo), b = Math.min(e.t, hi);
  if (a > b) return null;
  const n = Number.isFinite(e.n) && e.n > 1 ? e.n : 1;
  if (a === start && b === e.t) return [n, b, a];
  // 压缩后只知道首末命中点，局部窗口按重叠时长估算。
  return [Math.round((n - 1) * (b - a) / (e.t - start)) + 1, b, a];
}
// 车道上相邻两次运行之间超过 10 分钟的空档，找能解释它的事件；委托三层纯数据管线（#1613/#1625）
function gapWhy(l, a, b, hb, hbCache, opts, dcArg = null) {
  const dc = dcArg || ensurePgDataCache();
  let histOutages = [], softLimits = [], eventHosts = [];
  const evIdxByHost = Object.create(null);
  if (l.shared) {
    const outHosts = opts?.outHosts || sharedOutageHosts(l);
    histOutages = sharedPoolOutages(outHosts, a, b, l, hbCache, dc);
    softLimits = sharedSoftLimits(outHosts, a, b, l, hbCache, dc);
    if (opts?.eventHosts) eventHosts = opts.eventHosts;
    else {
      const evBase = sharedEventHosts(l);
      eventHosts = evBase.length ? evBase : Object.keys(EV.events || {}).filter(id => !isPoolId(id) && id !== DOMAIN_ID);
    }
    for (const hid of eventHosts) evIdxByHost[hid] = getEvIndex(hid, dc);
  } else if (l.host) {
    evIdxByHost[l.host] = getEvIndex(l.host, dc);
  }
  const att = opts?.faIdx ? null : rowAtt(l, l.host, "lane", dc);
  return explainLaneGap({
    lane: l, a, b, nowFlag: !!opts?.now,
    hostBands: hb, histOutages, softLimits,
    evIdxByHost, eventHosts,
    failedAttempts: att || [],
    faIdx: opts?.faIdx || null,
    isEph: isEphLane(l), hostById: dc.hostById,
    deadDepCtx: {jobIds: dc.jobIds, failedJobIds: dc.failedJobIds, allJobs: D?.jobs || [], projectId: D?.id},
  });
}
function ensureGapExplained(l, g, hb, hbCache, dcArg = null) {
  if (!g || g._explained) return g;
  const dc = dcArg || ensurePgDataCache();
  const cKey = `${l.id}\0${l.away || l.host || ""}`;
  const meta = dc.gapsMetaByLane.get(cKey);
  g.why = gapWhy(l, g.a, g.b, hb, hbCache || meta?.hbCache || null, {
    now: !!g.now,
    faIdx: meta?.faIdx || null,
    outHosts: meta?.outHosts || null,
    eventHosts: meta?.eventHosts || null,
  }, dc);
  dc.gapPlans.set(g, buildGapVisualPlan(g));
  g._explained = true;
  return g;
}
function laneGaps(l, js, hb, dcArg = null, vp = null) {
  if (l._hist) return [];
  const dc = dcArg || ensurePgDataCache();
  const cKey = `${l.id}\0${l.away || l.host || ""}`;
  let cached = dc.gapsByLane.get(cKey);
  if (cached) {
    if (vp) {
      const meta = dc.gapsMetaByLane.get(cKey);
      for (const g of cached) {
        if (!g._explained && g.b > vp.t0 && g.a < vp.t1) ensureGapExplained(l, g, hb, meta?.hbCache || null, dc);
      }
    }
    return cached;
  }
  const att = rowAtt(l, l.host, "lane", dc);
  const run = [...js.filter(j => j.status !== "queued" && j.start_ts).map(j => [j.start_ts, j.status === "running" ? NOW : j.end_ts || NOW]),
    ...att.map(x => [x.t0, x.t1])].sort((x, y) => x[0] - y[0]);
  const truncSince = tlHistTruncatedSince(D);
  const gaps = [];
  let end = null;
  for (const [a, b] of run) {
    // 轻投影截断水位之前的历史区间可能夹杂被省略的已完成任务，不跨截断边界伪造历史空档
    if (end != null && a - end > GAP_S && (truncSince == null || end >= truncSince)) gaps.push([end, a, false]);
    end = Math.max(end ?? b, b);
  }
  // 还有排队任务、却没有在跑的：从上一个结束到现在超过 600s 为当前空档；尚不足 600s 时记下失效时刻（#1726）
  const idleTail = end != null && !!l.unfinished && !js.some(j => j.status === "running");
  const hasNowGap = idleTail && NOW - end > GAP_S;
  if (hasNowGap) gaps.push([end, NOW, true]);
  const nextGapAt = idleTail && !hasNowGap ? end + GAP_S : null;
  const outHosts = l.shared && gaps.length ? sharedOutageHosts(l) : null;
  const evBase = l.shared && gaps.length ? sharedEventHosts(l) : null;
  const eventHosts = l.shared && gaps.length ? (evBase.length ? evBase : Object.keys(EV.events || {}).filter(id => !isPoolId(id) && id !== DOMAIN_ID)) : null;
  const hbCache = l.shared && gaps.length ? new Map() : null;
  const faIdx = att.length ? buildIvIndex(att) : buildIvIndex([]);
  const metaHosts = l.shared ? [...new Set([...(outHosts || []), ...(eventHosts || []), l.host].filter(Boolean))] : (l.host ? [l.host] : []);
  const out = gaps.map(([a, b, now]) => ({a, b, now: !!now, why: [], _explained: false}));
  // 往后的空档：worker 推演里排队任务要等别的任务跑完才轮到（after），从前一个预计结束（或现在）到它的预计开始
  let prev = Math.max(NOW, ...js.filter(j => j.status === "running" && j.eta_ts).map(j => j.eta_ts));
  let hasFuture = false;
  for (const j of js.filter(j => j.status === "queued" && j.plan_start_ts).sort((a, b) => a.plan_start_ts - b.plan_start_ts)) {
    if (j.plan_start_ts - prev > GAP_S) {
      const g = {a: prev, b: j.plan_start_ts, future: true, _explained: true, why: [{p: 5, short: j.after ? afterShort(j.after) : t("member.page_gap_wait_res"),
        text: t("member.page_gap_turn_text", {at: ts(j.plan_start_ts), job: j.id, why: j.after ? t("member.page_gap_wait_after", {list: afterText(j.after, D.id)}) : t("member.page_gap_wait_host")})}]};
      dc.gapPlans.set(g, buildGapVisualPlan(g));
      out.push(g);
      hasFuture = true;
    }
    prev = Math.max(prev, j.eta_ts || j.plan_start_ts);
  }
  dc.gapsMetaByLane.set(cKey, {faIdx, hbCache, outHosts, eventHosts, hosts: metaHosts, hasNowOrFuture: hasNowGap || hasFuture, nextGapAt});
  dc.gapsByLane.set(cKey, out);
  for (const g of out) {
    if (!g._explained && (!vp || (g.b > vp.t0 && g.a < vp.t1))) ensureGapExplained(l, g, hb, hbCache, dc);
  }
  return out;
}
// 项目级运维代操作单点标记（直接读 EV.global_events，按操作编号去重，避免按主机重复绘制）
function projectMaintenanceMarks(ev = EV) {
  const glob = Array.isArray(ev?.global_events) ? ev.global_events : [];
  const seen = new Set(), out = [];
  for (const e of glob) {
    if (!e || e.kind !== "project_maintenance" || !Number.isFinite(e.t)) continue;
    const key = e.operation_id ? String(e.operation_id) : `${e.t}|${e.queue || ""}|${e.job || ""}|${e.result || ""}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const meta = maintenanceResultMeta(e.result);
    const title = t("common.evk_project_maintenance");
    const head = `${title} · ${meta.label}${e.job ? ` · ${e.job}` : ""}`;
    const det = maintenanceEventDetail(e);
    out.push({
      ts: e.t,
      key,
      tone: meta.tone,
      label: head,
      tip: [ts(e.t) + " · " + head, maintenanceEventText(e), det].filter(Boolean).join("\n"),
    });
  }
  out.sort((a, b) => a.ts - b.ts);
  return out;
}
