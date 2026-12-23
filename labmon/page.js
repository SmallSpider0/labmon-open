// 项目页就地 ? 微提示（#769，复用 common.js 唯一引擎）
const PAGE_HELP_TIPS = {
  p_tl: {
    get title() { return t("member.page_help_tl_title"); },
    get def() { return t("member.page_help_tl_def"); },
    get pts() { return [t("member.page_help_tl_p1"), t("member.page_help_tl_p2"), t("member.page_help_tl_p3")]; },
  },
  p_groups: {
    get title() { return t("member.page_help_grp_title"); },
    get def() { return t("member.page_help_grp_def"); },
    get pts() { return [t("member.page_help_grp_p1")]; },
  },
  p_running: {
    get title() { return t("member.page_help_run_title"); },
    get def() { return t("member.page_help_run_def"); },
    get pts() { return [t("member.page_help_run_p1")]; },
  },
  p_resources: {
    get title() { return t("member.page_help_res_title"); },
    get def() { return t("member.page_help_res_def"); },
    get pts() { return [t("member.page_help_res_p1"), t("member.page_help_res_p2")]; },
  },
};
helpTipConfig({tips: PAGE_HELP_TIPS});
helpTipBind();
// 本机存的设置（复用 common.js 的 mkStore）：优先按稳定项目 ID（D.id 或 URL /p/<id>/）+ 查看者作用域隔离，避免同名项目与多账号串偏好；
// 新键不存在时温和一次性回退读旧标题键（labmon:<标题>）并写入新键（不删旧键以防影响尚未迁移的同名项目）。
function projectUrlId() {
  try {
    const m = /(?:^|\/)p\/([^/]+)(?:\/|$)/.exec(String(location?.pathname || ""));
    if (!m) return "";
    try { return decodeURIComponent(m[1]).trim(); } catch (e) { return m[1].trim(); }
  } catch (e) { return ""; }
}
function projectViewerKey() {
  try {
    if (!LIVE || !ME || !ME.account || !ME.name) return "";
    return String(ME.name).trim().toLowerCase();
  } catch (e) { return ""; }
}
function mkProjectStore(prefix, legacyPrefix, sto) {
  const cur = mkStore(prefix, sto);
  if (!legacyPrefix || legacyPrefix === prefix) return cur;
  const old = mkStore(legacyPrefix, sto);
  const migrated = new Set();
  return {
    get(k, d) {
      const v = cur.get(k, undefined);
      if (v !== undefined) return v;
      const lv = old.get(k, undefined);
      if (lv === undefined) return d;
      if (!migrated.has(k)) {
        migrated.add(k);
        cur.set(k, lv);
      }
      return lv;
    },
    set(k, v) { migrated.add(k); cur.set(k, v); },
    del(k) { migrated.add(k); cur.del(k); },
  };
}
const LEGACY_KEY = D && D.title ? "labmon:" + D.title : "";
const PROJ_PREF_ID = String(D?.id || "").trim() || projectUrlId();
const PROJ_VIEWER = projectViewerKey();
const KEY = PROJ_PREF_ID
  ? "labmon:p:" + encodeURIComponent(PROJ_PREF_ID) + (PROJ_VIEWER ? ":u:" + encodeURIComponent(PROJ_VIEWER) : "") + ":"
  : (PROJ_VIEWER ? "labmon:" + (D && D.title || "") + ":u:" + encodeURIComponent(PROJ_VIEWER) + ":" : LEGACY_KEY);
const SS = mkProjectStore(KEY, LEGACY_KEY, sessionStorage), LS = mkProjectStore(KEY, LEGACY_KEY, localStorage);
/* ---------- iframe 统一生命周期资源登记（激活 / 挂起 / 延迟同步 / 销毁清理） ---------- */
let FRAME_DESTROYED = false;
let FRAME_AC = typeof AbortController === "function" ? new AbortController() : null;
const PENDING_SYNC = {lang: null, theme: false};
const PG_LISTENERS = [];
const PG_TIMERS = new Set();
function onPage(target, type, fn, opt) {
  if (!target?.addEventListener) return;
  target.addEventListener(type, fn, opt);
  PG_LISTENERS.push([target, type, fn, opt]);
}
function pgTimeout(fn, ms) {
  if (FRAME_DESTROYED) return 0;
  let id = 0;
  id = setTimeout(() => {
    PG_TIMERS.delete(id);
    if (!FRAME_DESTROYED) fn();
  }, ms);
  PG_TIMERS.add(id);
  return id;
}
function clearPgTimers() {
  for (const id of PG_TIMERS) clearTimeout(id);
  PG_TIMERS.clear();
}
function disposePageListeners() {
  while (PG_LISTENERS.length) {
    const [target, type, fn, opt] = PG_LISTENERS.pop();
    try { target?.removeEventListener?.(type, fn, opt); } catch (e) {}
  }
}
const f1 = (x, d = 1) => x == null || isNaN(x) ? "—" : Number(x).toFixed(d);
let NOW = D ? D.generated : 0;
const avg = a => { const v = (a || []).filter(x => x != null); return v.length ? v.reduce((s, x) => s + x, 0) / v.length : null; };
const sum = a => (a || []).reduce((s, x) => s + (x || 0), 0);
const ST = {done: ["member.page_st_done", "b-ok"], failed: ["member.page_st_failed", "b-bad"], running: ["member.page_st_running", "b-warn"], queued: ["member.page_st_queued", "b-mute"], unknown: ["member.page_st_unknown", "b-mute"]};
// 任务的显示状态：暂停任务（清单里等条件放行的占位任务）与被信号终止的失败单独标出
const stOf = j => j.verify && j.status === "queued" ? [t("member.page_st_verify"), "b-warn"] : j.frozen && j.status === "running" ? [t("member.page_st_frozen"), "b-warn"] : j.suspended && j.status === "running" ? [t("member.page_st_suspended"), "b-warn"] : j.hold ? ({running: [t("member.page_st_hold_run"), "b-warn"], queued: [t("member.page_st_hold_q"), "b-mute"], done: [t("member.page_st_hold_done"), "b-mute"], failed: [t("member.page_st_hold_fail"), "b-bad"], unknown: [t("member.page_st_unknown"), "b-mute"]})[j.status] || [t("member.page_st_unknown"), "b-mute"]
  : j.status === "failed" && j.killed ? [t("member.page_st_killed"), "b-warn"] : (() => { const m = ST[j.status] || ST.unknown; return [t(m[0]), m[1]]; })();
const retShown = h => D.lanes.some(l => l.host === h.id && l.unfinished);     // 已归还的主机还单列：它上面还有任务没跑完
// 算力池的清单只在共享队列里（#581、#671）：池内各台逐行认领，整条清单在池那一组下画成一条稳定的逻辑车道（lane.shared）
// 车道此刻的状态类别：判断顺序只在这一处，laneState 的整句与紧凑视图“没在跑”那一行的计数都按它（#86）
const laneKind = l => l.returned ? "returned" : l.paused ? "paused" : l.holding ? "holding" : l.alive ? "alive" : l.waiting ? "waiting"
  : l.started === false ? "unstarted" : l.unfinished ? (l.managed ? "managed" : "gone") : "done";
const laneState = l => ({
  returned: () => t("member.page_lane_ret", {at: ts(l.returned)}) + (l.read_via ? t("member.page_lane_ret_via", {via: l.read_via}) : l.frozen_at ? t("member.page_lane_ret_frozen", {at: ts(l.frozen_at)}) : "") + (l.unfinished ? t("member.page_lane_ret_left", {n: l.unfinished}) : ""),
  paused: () => t("member.page_lane_paused", {why: l.paused}),
  holding: () => D.jobs.some(j => j.lane === l.id && j.suspended) ? t("member.page_lane_suspended") : t("member.page_lane_holding"),
  alive: () => t("member.page_lane_alive", {pid: l.pid}),
  waiting: () => t("member.page_lane_waiting", {why: l.waiting}) + (l.stuck ? t(isHorizonStuckReason(l.stuck) ? "member.page_lane_horizon_turn" : "member.page_lane_stuck_turn", {why: l.stuck}) : ""),
  unstarted: () => t("member.page_lane_unstarted"),
  managed: () => t("member.page_lane_managed") + (l.stuck ? t(isHorizonStuckReason(l.stuck) ? "member.page_lane_horizon_done" : "member.page_lane_stuck_done", {why: l.stuck}) : ""),
  gone: () => t("member.page_lane_gone"),
  done: () => t("member.page_lane_done")})[laneKind(l)]();
let GROUPS = Object.fromEntries((D?.groups || []).map(g => [g.id, g]));
const gcolor = id => GROUPS[id]?.color || D.project_color || MEMBER_PALETTE[0];
const badge = (t, c) => `<span class="badge ${c}">${esc(t)}</span>`;
let JOBS_BY_LANE = new Map(), ATT_BY_LANE = new Map();
const byLane = xs => {
  const m = new Map();
  for (const x of xs || []) {
    if (x?.dep_ref) continue;
    let a = m.get(x.lane);
    if (!a) m.set(x.lane, a = []);
    a.push(x);
  }
  return m;
};
function laneCounts(l) {
  const lc = D?.lite && D.lite_meta?.lane_job_counts?.[l?.id];
  if (lc) return {total: lc.total ?? 0, done: lc.done ?? 0, active: lc.active ?? 0};
  const total = l?.total ?? 0, done = l?.done ?? 0;
  return {total, done, active: l?.unfinished ?? Math.max(0, total - done)};
}
const hasPreAggFin = d => Array.isArray(d?.groups) && d.groups.length > 0 && d.groups.every(g => typeof g?.fin_ts === "number" && Number.isFinite(g.fin_ts) && g.fin_ts >= 0);
// 已关闭的临时实例（#674）：时间线上不各占一个空主机行，按规格（common.js 的 ephemeralSpec）归组，一组是一个表头（eph_spec）加一条「历史任务」车道。
// 组里的任务与失败的尝试照原样（车道 id 不改），按组车道的 id 另记一份索引，rowJobs / rowAtt / onRow 不用改；inst 记任务原来的车道 → 实例名，悬停里写
let EPH_GRP = new Map();
function ephGroups(d) {
  const by = new Map();
  for (const h of d?.hosts || []) {
    if (!ephemeralClosed(h)) continue;
    const name = ephemeralSpec(h), key = name.toUpperCase(), id = "ephspec:" + key;     // 规格名由后端给（common.js），分组不分大小写
    let g = by.get(id);
    if (!g) by.set(id, g = {host: {id, label: t("member.page_eph_grp_label", {spec: name}), eph_spec: key, members: []},
      lane: {id, host: id, label: t("member.page_eph_grp_lane"), eph_spec: key, type: "ephemeral", par: 1, total: 0, done: 0, failed: 0, unfinished: 0, started: true, members: [], inst: new Map()}});
    g.host.members.push(h);
    for (const l of d.lanes || []) {
      if (l.host !== h.id) continue;
      g.lane.members.push(l.id);
      g.lane.inst.set(l.id, h.label || h.id);
      for (const k of ["total", "done", "failed", "unfinished"]) g.lane[k] += l[k] || 0;
    }
  }
  return new Map([...by].filter(([, g]) => g.lane.members.length));
}
let GROUP_FIN_MAP = new Map(), GROUP_FIN_D = null, GROUP_FIN_JOBS = null, GROUP_FIN_LEN = -1;
function buildGroupFinMap(jobs) {
  const m = new Map();
  for (const j of jobs || []) {
    const gid = j.group;
    if (gid == null) continue;
    const end = Number(j.end_ts) || 0;
    if (end > 0) {
      const prev = m.get(gid);
      if (prev === undefined || end > prev) m.set(gid, end);
    }
  }
  return m;
}
function getGroupFinMap(d = D) {
  if (hasPreAggFin(d)) return GROUP_FIN_MAP;
  const jobs = d?.jobs || null, len = jobs ? jobs.length : 0;
  if (GROUP_FIN_D !== d || GROUP_FIN_JOBS !== jobs || GROUP_FIN_LEN !== len) {
    GROUP_FIN_MAP = buildGroupFinMap(jobs);
    GROUP_FIN_D = d;
    GROUP_FIN_JOBS = jobs;
    GROUP_FIN_LEN = len;
  }
  return GROUP_FIN_MAP;
}
// 在线轻投影下若时间线查看超出 48h 窗口的历史，按需补拉完整 snapshot.json 并仅合并已完成的非 dep_ref 历史任务（不改动 D.jobs 与 JDET_NET）。
const TL_HIST_MARGIN_S = 46 * 3600;
const TL_HIST_RETRY_MS = 30000;
let TL_FULL_HIST = {
  projectId: D?.id || "",
  loaded: false,
  loading: false,
  forRev: null,
  errRev: null,
  errAt: 0,
  reqSeq: 0,
  inflightRev: null,
  ver: 0,
  jobs: [],
};
let TL_JOBS_CACHE = {d: null, jobs: null, len: -1, ver: -1, pid: "", out: null};
const tlJobKey = j => `${j.lane || ""}\0${j.id || ""}`;
function resetTlFullHist(pid = "") {
  TL_FULL_HIST.projectId = pid;
  TL_FULL_HIST.loaded = false;
  TL_FULL_HIST.loading = false;
  TL_FULL_HIST.forRev = null;
  TL_FULL_HIST.errRev = null;
  TL_FULL_HIST.errAt = 0;
  TL_FULL_HIST.reqSeq += 1;
  TL_FULL_HIST.inflightRev = null;
  TL_FULL_HIST.ver += 1;
  TL_FULL_HIST.jobs = [];
  TL_JOBS_CACHE = {d: null, jobs: null, len: -1, ver: -1, pid: "", out: null};
  etagClear("snapshot_full.json");
}
function tlJobsOf(d = D) {
  const base = d?.jobs || [];
  if (!d || d !== D || !d.lite || !LIVE || TL_FULL_HIST.projectId !== d.id || !TL_FULL_HIST.jobs.length) return base;
  if (TL_JOBS_CACHE.d === d && TL_JOBS_CACHE.jobs === base && TL_JOBS_CACHE.len === base.length
      && TL_JOBS_CACHE.ver === TL_FULL_HIST.ver && TL_JOBS_CACHE.pid === TL_FULL_HIST.projectId) {
    return TL_JOBS_CACHE.out;
  }
  const liteRealKeys = new Set();
  for (let i = 0; i < base.length; i++) {
    const j = base[i];
    if (j && !j.dep_ref) liteRealKeys.add(tlJobKey(j));
  }
  const extra = [];
  for (let i = 0; i < TL_FULL_HIST.jobs.length; i++) {
    const j = TL_FULL_HIST.jobs[i];
    if (!liteRealKeys.has(tlJobKey(j))) extra.push(j);
  }
  const out = extra.length ? [...base, ...extra] : base;
  TL_JOBS_CACHE = {d, jobs: base, len: base.length, ver: TL_FULL_HIST.ver, pid: TL_FULL_HIST.projectId, out};
  return out;
}
function tlWantsFullHist(range) {
  if (!LIVE || !D?.lite || !((D.lite_meta?.jobs_omitted || 0) > 0)) return false;
  if (!TL.v) {
    const m = LS.get("tl", "near");
    if (m === "7d" || m === "all") return true;
  }
  const r = range || (typeof tlRange === "function" ? tlRange() : null);
  if (!r || !Number.isFinite(r.t0)) return false;
  const anchor = Number.isFinite(D.generated) ? D.generated : (NOW || Date.now() / 1000);
  return r.t0 < anchor - TL_HIST_MARGIN_S;
}
function shouldFetchTlFullHist(range, opts = {}) {
  if (FRAME_DESTROYED || !tlWantsFullHist(range)) return false;
  const curRev = D.revisions?.jobs || "";
  if (TL_FULL_HIST.loaded && (!curRev || TL_FULL_HIST.forRev === curRev)) return false;
  const errKey = curRev || "__norev__";
  if (TL_FULL_HIST.errRev === errKey) {
    const backedOff = TL_FULL_HIST.errAt > 0 && (Date.now() - TL_FULL_HIST.errAt >= TL_HIST_RETRY_MS);
    if (!opts?.retry && !backedOff) return false;
    TL_FULL_HIST.errRev = null;
    TL_FULL_HIST.errAt = 0;
  }
  if (TL_FULL_HIST.loading && TL_FULL_HIST.inflightRev === curRev) return false;
  return true;
}
async function loadTlFullHist(range, opts = {}) {
  if (!shouldFetchTlFullHist(range, opts)) return false;
  const projId = D.id, reqRev = D.revisions?.jobs || "";
  const seq = ++TL_FULL_HIST.reqSeq;
  TL_FULL_HIST.loading = true;
  TL_FULL_HIST.inflightRev = reqRev;
  try {
    const res = await etagFetch("snapshot.json", "snapshot_full.json", FRAME_AC ? {signal: FRAME_AC.signal} : undefined, () => !FRAME_DESTROYED && seq === TL_FULL_HIST.reqSeq && D?.id === projId);
    if (FRAME_DESTROYED || res.stale || seq !== TL_FULL_HIST.reqSeq || D?.id !== projId) return false;
    TL_FULL_HIST.loading = false;
    TL_FULL_HIST.inflightRev = null;
    TL_FULL_HIST.errRev = null;
    TL_FULL_HIST.errAt = 0;
    if (res.notModified) {
      TL_FULL_HIST.loaded = true;
      TL_FULL_HIST.forRev = reqRev || null;
      return false;
    }
    const body = res.body || {};
    if (body.id && body.id !== projId) {
      TL_FULL_HIST.errRev = reqRev || "__norev__";
      TL_FULL_HIST.errAt = Date.now();
      return false;
    }
    const seen = new Set();
    const done = [];
    for (const j of Array.isArray(body.jobs) ? body.jobs : []) {
      if (!j || j.dep_ref || j.status !== "done") continue;
      const k = tlJobKey(j);
      if (seen.has(k)) continue;
      seen.add(k);
      done.push(j);
    }
    TL_FULL_HIST.jobs = done;
    TL_FULL_HIST.forRev = body.revisions?.jobs || reqRev || null;
    TL_FULL_HIST.loaded = true;
    TL_FULL_HIST.ver += 1;
    indexJobs(D);
    if (FMENU === "tlhost" && filterMenuStillValid()) PENDING = true;
    else drawTimeline();
    return true;
  } catch (e) {
    if (FRAME_DESTROYED || FRAME_AC?.signal?.aborted || seq !== TL_FULL_HIST.reqSeq || D?.id !== projId) return false;
    TL_FULL_HIST.loading = false;
    TL_FULL_HIST.inflightRev = null;
    TL_FULL_HIST.errRev = reqRev || "__norev__";
    TL_FULL_HIST.errAt = Date.now();
    if (!TL_FULL_HIST.loaded) etagClear("snapshot_full.json");
    return false;
  }
}
function ensureTlFullHist(range, opts = {}) {
  if (!shouldFetchTlFullHist(range, opts)) return;
  loadTlFullHist(range, opts);
}
let REAL_JOBS = [], REAL_JOBS_D = null, REAL_JOBS_ARR = null, REAL_JOBS_LEN = -1;
function realJobsOf(d = D) {
  const jobs = tlJobsOf(d);
  if (REAL_JOBS_D === d && REAL_JOBS_ARR === jobs && REAL_JOBS_LEN === jobs.length) return REAL_JOBS;
  let hasRef = false;
  for (let i = 0; i < jobs.length; i++) if (jobs[i]?.dep_ref) { hasRef = true; break; }
  REAL_JOBS = hasRef ? jobs.filter(x => !x?.dep_ref) : jobs;
  REAL_JOBS_D = d; REAL_JOBS_ARR = jobs; REAL_JOBS_LEN = jobs.length;
  return REAL_JOBS;
}
function indexJobs(d) {     // 任务与失败的尝试（collect._attempts）按车道索引，同步预聚合各计划项最晚结束时刻
  const merged = tlJobsOf(d);
  JOBS_BY_LANE = byLane(merged); ATT_BY_LANE = byLane(d?.attempts); EPH_GRP = ephGroups(d);
  for (const [id, g] of EPH_GRP) {
    JOBS_BY_LANE.set(id, g.lane.members.flatMap(x => JOBS_BY_LANE.get(x) || []));
    ATT_BY_LANE.set(id, g.lane.members.flatMap(x => ATT_BY_LANE.get(x) || []));
  }
  let hasRef = false;
  for (let i = 0; i < merged.length; i++) if (merged[i]?.dep_ref) { hasRef = true; break; }
  REAL_JOBS = hasRef ? merged.filter(x => !x?.dep_ref) : merged;
  REAL_JOBS_D = d; REAL_JOBS_ARR = merged; REAL_JOBS_LEN = merged.length;
  GROUP_FIN_MAP = hasPreAggFin(d) ? new Map() : buildGroupFinMap(merged);
  GROUP_FIN_D = d;
  GROUP_FIN_JOBS = merged;
  GROUP_FIN_LEN = merged.length;
}
indexJobs(D);
const jobsOf = lane => JOBS_BY_LANE.get(lane) || [];
// 运行中、在车道之外的主机上跑的那一格（#100：清单搬走前那台放行的，在那台跑完，任务的 host 是那台）：时间线按格子实际在哪台分行（rowJobs），
// 车道名后面标「在 X 上跑完」（jobLane）；主机不在本项目的主机表里的（那台已没有本项目的登记）只写 id
const hostOf = id => D.hosts.find(h => h.id === id) || EPH_GRP.get(id)?.host || {id, label: id};     // 已关闭临时实例的规格组（#674）也认
// 时间线视图模式（#732）：仅项目存在共享清单时生效，持久化到项目级 LS（"lane" 按车道默认 / "host" 按物理主机展开）
// Colab 临时实例随租约切换，物理主机只用于任务详情，两种模式都在逻辑池车道画任务。
const splitByHost = l => l.shared && l.type !== "colab_pool";
const tlMode = () => D.lanes.some(splitByHost) && LS.get("tlmode", "lane") === "host" ? "host" : "lane";
// 一条任务或失败的尝试画在时间线的哪一行（唯一判断，#649、#732）：
// 「按车道」（默认）：共享清单（#581、#671）画在伪主机那一行；「按主机」：共享清单已认领（带 x.host）归入实际执行物理机行，未认领留在伪主机待认领行；
// 其余车道均按实际跑的那台（x.host，#99、#100），没有就是车道所在主机
const onRow = (l, hid, x, mode = tlMode()) => l.shared && (mode !== "host" || !splitByHost(l)) ? hid === l.host : (x.host || l.host) === hid;
const rowJobs = (l, hid, mode = tlMode()) => jobsOf(l.id).filter(j => onRow(l, hid, j, mode));
const rowAtt = (l, hid, mode = tlMode()) => (ATT_BY_LANE.get(l.id) || []).filter(x => onRow(l, hid, x, mode));
// 共享清单伪主机/车道的池 id 解析（唯一实现，#732、#875）：domain 返回 DOMAIN_ID，其余取 pool_id / shared / 去掉 pool: 前缀
function sharedPoolId(poolHost, lane) {
  const id = poolHost?.id || lane?.host || "";
  if (id === DOMAIN_ID || lane?.shared === DOMAIN_ID) return DOMAIN_ID;
  return poolHost?.pool_id || lane?.shared || (String(id).startsWith("pool:") ? String(id).slice(5) : id);
}
// 共享车道当前有效的整池停摆参与主机列表（唯一实现，#875）：
// 优先严格使用后端经 pool.shared_consumer_view（pool.claim_sources / worker.pure.consumes）下发的 lane.consumers，绝不混入已出池的历史认领机；
// 可删（2026-12-22）：仅对缺 consumers 字段的历史旧快照回退到 D.hosts 中现存的池成员/同盘域主机（部署后活跃项目采过一轮即不再产生）
function sharedOutageHosts(l) {
  if (!l?.shared) return l?.host ? [l.host] : [];
  const ids = [], add = id => { if (id && !isPoolId(id) && id !== DOMAIN_ID && !ids.includes(id)) ids.push(id); };
  if (Array.isArray(l.consumers)) {
    for (const id of l.consumers) add(id);
    return ids;
  }
  const ph = hostOf(l.host), pid = sharedPoolId(ph, l), isDom = pid === DOMAIN_ID;
  if (!isDom) {
    for (const h of D.hosts || []) if (!h.pool && !h.eph_spec && (hostCaps(h).pool === pid || h.pool_id === pid)) add(h.id);
  } else {
    const claimIds = [];
    for (const j of jobsOf(l.id)) if (j.host && !claimIds.includes(j.host)) claimIds.push(j.host);
    for (const a of ATT_BY_LANE.get(l.id) || []) if (a.host && !claimIds.includes(a.host)) claimIds.push(a.host);
    const homes = new Set(claimIds.map(id => { const c = hostCaps(hostOf(id)).home; return c?.[0] === "shared" ? JSON.stringify(c) : ""; }).filter(Boolean));
    for (const h of D.hosts || []) {
      if (h.pool || h.eph_spec || isEphemeralHost(h) || isLocalDiskHost(h)) continue;
      if (homes.size) { const c = hostCaps(h).home; if (c?.[0] === "shared" && homes.has(JSON.stringify(c))) add(h.id); }
      else add(h.id);
    }
  }
  return ids;
}
// 共享车道历史事件来源主机列表（唯一实现，#875）：在有效消费机基础上并入历史认领过该车道任务或尝试的物理机，仅用于查找 qend / wait
function sharedEventHosts(l) {
  const ids = [...sharedOutageHosts(l)], add = id => { if (id && !isPoolId(id) && id !== DOMAIN_ID && !ids.includes(id)) ids.push(id); };
  for (const j of jobsOf(l.id)) if (j.host) add(j.host);
  for (const a of ATT_BY_LANE.get(l.id) || []) if (a.host) add(a.host);
  return ids;
}
// 统计某共享清单伪主机（pool:<id> 或 domain）下实际参与认领的真实物理机（唯一实现，#732、#906）：
// 区分三类认领机：当前池内成员、现役/借用池外主机、已归还或已退租下线历史主机（正常收尾 running === 0 时绝不误标池外或计入 +N外部）
function sharedClaimers(poolHost) {
  const isDom = poolHost.id === DOMAIN_ID;
  const shLanes = D.lanes.filter(l => l.shared && l.host === poolHost.id);
  const pid = sharedPoolId(poolHost, shLanes[0]);
  const hostsById = new Map((D.hosts || []).map(h => [h.id, h]));
  const by = new Map();
  const slot = hid => {
    let rec = by.get(hid);
    if (!rec) {
      const h = hostsById.get(hid) || hostOf(hid);
      rec = {hid, host: h, running: 0, done: 0, failed: 0, total: 0, kind: "member", external: false, historical: false, tag: ""};
      by.set(hid, rec);
    }
    return rec;
  };
  for (const l of shLanes) {
    for (const j of jobsOf(l.id)) {
      if (!j.host) continue;
      const r = slot(j.host);
      r.total++;
      if (j.status === "running") r.running++;
      else if (j.status === "done") r.done++;
      else if (j.status === "failed") r.failed++;
    }
    for (const a of ATT_BY_LANE.get(l.id) || []) if (a.host) slot(a.host);
  }
  for (const r of by.values()) {
    const h = r.host;
    const inHosts = hostsById.has(r.hid);
    const isReturned = !!(h.returned || h.borrow?.returned);
    const isBorrow = !!h.borrow;
    const closedEph = ephemeralClosed(h) || !!h.eph_spec;
    const samePool = isDom || hostCaps(h).pool === pid || h.pool_id === pid || h.colab_pool === pid;
    if (inHosts && !isReturned && !closedEph) {
      if (samePool) {
        r.kind = "member";
        r.external = false;
        r.historical = false;
        r.tag = "";
      } else {
        r.kind = isBorrow ? "borrow" : "external";
        r.external = true;
        r.historical = false;
        r.tag = isBorrow ? t("member.page_claim_borrow") : t("member.page_claim_ext");
      }
    } else if (r.running === 0) {
      r.kind = isReturned ? (isBorrow ? "returned_borrow" : "returned") : "history";
      r.external = false;
      r.historical = true;
      r.tag = isReturned ? (isBorrow ? t("member.page_claim_ret_borrow") : t("member.page_claim_ret")) : t("member.page_claim_hist");
    } else {
      // 异常收尾态（此刻仍有在跑任务）：非 domain 保持 external=true 避免表头隐藏在跑的非池成员机，并保留已归还提示
      r.external = !isDom;
      r.historical = false;
      if (isReturned) {
        r.kind = isBorrow ? "returned_borrow" : "returned";
        r.tag = isBorrow ? t("member.page_claim_ret_borrow") : t("member.page_claim_ret");
      } else if (!isDom) {
        r.kind = isBorrow ? "borrow" : "external";
        r.tag = isBorrow ? t("member.page_claim_borrow") : t("member.page_claim_ext");
      } else {
        r.kind = "member";
        r.tag = "";
      }
    }
  }
  return [...by.values()].sort((a, b) => (b.running - a.running) || (Number(a.historical) - Number(b.historical)) || (b.total - a.total) || (Number(b.external) - Number(a.external)) || hostShort(a.host).localeCompare(hostShort(b.host)));
}
// 共享清单伪主机在时间线左栏的表头文字（hostLab 与 lw 估算共用，#732）
function poolHeadText(host) {
  if (tlMode() === "host") return t("member.page_pool_head_wait", {name: hostShort(host)});
  const ext = sharedClaimers(host).filter(x => x.external);
  if (!ext.length) return hostShort(host);
  if (ext.length === 1) return `${hostShort(host)} +${hostShort(ext[0].host)}`;
  return t("member.page_pool_head_ext", {name: hostShort(host), n: ext.length});
}
// 共享车道（#581）的运行行写认领它的那台；那台失联（frozen）时所有权冻结，项目方可强制收回重跑或作废移除
const awayText = j => !j.host ? "" : D.lanes.find(l => l.id === j.lane)?.shared
  ? t("member.page_away_claimed", {host: hostShort(hostOf(j.host))}) + (j.frozen ? t("member.page_away_frozen") : "") : t("member.page_away_done", {host: hostShort(hostOf(j.host))});
const jobLane = (j, l) => laneName(l, D.hosts) + (j.host ? t("member.page_paren", {text: awayText(j)}) : "");
// 车道跑的计划项（按开始先后）：车道不绑定实验，跑什么从任务得出；gshort 是计划项的简称（自动分组去掉结尾的 _）
const holdDepEta = j => !!(j.deps && j.dur_src && j.dur_src !== "清单估时");
const holdGuess = js => js.some(j => j.hold && !holdDepEta(j) && (j.status === "running" || j.status === "queued"));   // 有没写 after= 或无推演的占位任务：时长按估时猜
const laneGroups = js => [...new Set(js.filter(j => j.group && !j.hold).sort((a, b) => (jobT0(a) ?? Infinity) - (jobT0(b) ?? Infinity)).map(j => j.group))];
const gshort = id => id.replace(/[_-]+$/, "");
// 时间线条上写的任务名：自动分组的去掉计划项前缀（id 就是前缀；颜色与标题旁已表明计划项），占位任务去掉开头的 hold_ / pause_（条上写了“暂停”）；悬停里是全名
const barName = j => {
  const g = GROUPS[j.group], p = j.hold ? /^(hold|pause)[_-]+/i.exec(j.id)?.[0] : g?.auto ? g.id : null;
  return p && j.id.length > p.length && j.id.startsWith(p) ? j.id.slice(p.length) : j.id;
};
const jobT1 = j => j.status === "done" || j.status === "failed" ? j.end_ts : j.eta_ts;
// 只给时间线画占用条用：临时主机准备阶段（#576）不推演 eta_ts，在跑的条画到“现在”、不消失；明细表的“结束 / 预计”仍用 jobT1，保持未知
const barT1 = j => jobT1(j) ?? (j.status === "running" ? NOW : null);
const jobT0 = j => j.status === "queued" ? j.plan_start_ts : j.start_ts ?? (j.end_ts && j.est_min ? j.end_ts - j.est_min * 60 : null);
// 项目页快照条目 → 统一 TimelineTask 薄适配器（#1624）：显式分离 actualEnd/estimatedEnd/plannedStart/plannedEnd、deps/after 与 lane/host
function jobToTimelineTask(j, opts = {}) {
  const isQ = j.status === "queued";
  const isDone = j.status === "done" || j.status === "failed";
  const isRun = j.status === "running";
  const state = j.status === "failed" && j.killed ? "stopped" : (j.status || "done");
  const lane = String(j.lane || "");
  const host = String(j.host || opts.host || "");
  const id = String(j.id || "");
  const estKind = estKindOf({st: isRun ? "run" : isQ ? "plan" : j.status, est_kind: j.est_kind, ph: j.phase});
  return makeTimelineTask({
    key: `${D?.id || ""}\0${lane}\0${id}\0${host}`,
    id,
    project: D?.id || null,
    lane,
    host,
    name: id,
    state,
    start: isQ ? null : jobT0(j),
    actualEnd: isDone ? tlNum(j.end_ts) : null,
    estimatedEnd: isRun ? tlNum(j.eta_ts) : null,
    plannedStart: isQ ? tlNum(j.plan_start_ts) : null,
    plannedEnd: isQ ? tlNum(j.eta_ts) : null,
    gpus: j.gpus,
    dependencies: j.deps,
    after: j.after,
    estKind,
    source: "project_job",
    generatedAt: opts.generatedAt !== undefined ? opts.generatedAt : D?.generated,
    item: j,
  });
}
const jobFrac = j => j.progress ? j.progress[0] / j.progress[1] : j.dur_min ? Math.min(1, j.elapsed_min / j.dur_min) : 0;
// 时间线上运行中的条写的百分比：现在线在条上的位置（开始 → 预计结束），与填色同一口径。步数进度只是当前这段的（多段任务、开头加载不打进度时与它差得远），写在悬停里。
// 没有进度行也没有估时的（collect 写的 eta_source “无估时”，预计结束就是现在）不算百分比，条上写“无估时”
const jPrep = j => { const ph = ephemeralPhase(j); return ph && ph.key !== "running" ? ph : null; };   // 临时主机非 running 阶段（#576）：条上写阶段，不写百分比
const runFrac = j => { const a = jobT0(j), e = jobT1(j); return a != null && e > a ? Math.max(0, Math.min(1, (NOW - a) / (e - a))) : 0; };
// 各类任务的 实际/估时（worker 的 duration 给的依据；依据里没写比值的补上）
const ratioText = x => t("member.page_ratio_text", {cls: x.cls, src: x.src}) + (x.src.includes("×") ? "" : t("member.page_ratio_k", {k: f1(x.k, 2)}));
// 多主机/多卡调色板（唯一实现，#259）：GPU、显存、CPU 与单机资源小图共用
const CC = ["var(--accent)", ...MEMBER_PALETTE.slice(1, 8)];
// 在线轻投影下资源曲线（history / util_hourly / cpu_hourly）经 resources.json 按需加载并独立维护；离线单文件直接读 D 内嵌字段。
let RES_STATE = {
  projectId: D?.id || "",
  rev: null,
  fetchedForRev: null,
  loaded: false,
  loading: false,
  err: null,
  errRev: null,
  active: false,
  tlVisible: false,
  tlIdle: 0,
  tlIdleKind: "",
  tlIdleQueued: false,
  reqSeq: 0,
  inflightRev: null,
  history: null,
  history_step: null,
  util_hourly: null,
  cpu_hourly: null,
  io: null,
  ioEl: null,
};
const resHistory = (d = D) => (d?.lite ? (RES_STATE.history || []) : (d?.history || []));
const resHistoryStep = (d = D) => (d?.lite ? (RES_STATE.history_step ?? d?.history_step ?? 0) : (d?.history_step || 0));
const resUtilHourly = hid => (D?.lite ? RES_STATE.util_hourly?.[hid] : D?.util_hourly?.[hid]);
const resCpuHourly = hid => (D?.lite ? RES_STATE.cpu_hourly?.[hid] : D?.cpu_hourly?.[hid]);
function cancelTlResIdle() {
  if (RES_STATE.tlIdle) {
    try {
      if (RES_STATE.tlIdleKind === "ric" && typeof cancelIdleCallback === "function") cancelIdleCallback(RES_STATE.tlIdle);
      else clearTimeout(RES_STATE.tlIdle);
    } catch (e) {}
  }
  RES_STATE.tlIdle = 0;
  RES_STATE.tlIdleKind = "";
  RES_STATE.tlIdleQueued = false;
}
function disconnectResObserver() {
  try { RES_STATE.io?.disconnect?.(); } catch (e) {}
  RES_STATE.io = null;
  RES_STATE.ioEl = null;
}
function resetResState(pid = "") {
  cancelTlResIdle();
  disconnectResObserver();
  RES_STATE.projectId = pid;
  RES_STATE.rev = null;
  RES_STATE.fetchedForRev = null;
  RES_STATE.loaded = false;
  RES_STATE.loading = false;
  RES_STATE.err = null;
  RES_STATE.errRev = null;
  RES_STATE.active = false;
  RES_STATE.tlVisible = false;
  RES_STATE.reqSeq += 1;
  RES_STATE.inflightRev = null;
  RES_STATE.history = null;
  RES_STATE.history_step = null;
  RES_STATE.util_hourly = null;
  RES_STATE.cpu_hourly = null;
  etagClear("resources.json");
}
// 按 host 预建历史索引（#259）：初始化与 setData 时重建，消除重复全表扫描 D.history
let HIST_MAP = new Map();
function rebuildHist(d) {
  HIST_MAP = new Map();
  for (const r of resHistory(d)) {
    if (r.ok === false) continue;
    let a = HIST_MAP.get(r.host);
    if (!a) { a = []; HIST_MAP.set(r.host, a); }
    a.push(r);
  }
}
rebuildHist(D);
const HIST = host => HIST_MAP.get(host) || [];
// 主机 CPU 实时占用格式化（唯一实现，#208）：
// 对无 h.cpu 的旧快照回退读 h.cpu_pct / cgroup.cpu_quota（#208 于 2026-11-27 部署后活跃项目采过一轮即不再产生，2026-12-27 后可删，见 docs/concepts.md「现有的兼容代码」）
const CPU_HIGH_PCT = 85;
function cpuView(h) {
  const c = h?.cpu, cg = h?.cgroup || {};
  const used = c?.used ?? null, quota = c?.quota ?? (c ? null : cg.cpu_quota ?? null), cpus = c?.cpus ?? null;
  const pct = c?.pct ?? (h?.cpu_pct != null ? Math.min(100, Math.max(0, h.cpu_pct)) : null);
  const thr = c?.thr ?? null, throttled = !!c?.throttled, alert = !!c?.throttle_alert;
  const high = pct != null && pct >= CPU_HIGH_PCT;
  const level = alert ? "bad" : throttled || high ? "warn" : "";
  const fmtN = x => Number.isInteger(x) ? String(x) : f1(x, 1);
  const core = used != null ? (quota ? t("member.page_cpu_core_q", {used: f1(used, 1), quota: fmtN(quota)}) : t("member.page_cpu_core", {used: f1(used, 1)}))
    : quota ? t("member.page_cpu_quota", {quota: fmtN(quota)}) : "";
  const pctStr = pct != null ? `${f1(pct, 0)}%` : "";
  const short = core && pctStr ? `${core}${t("member.page_paren", {text: pctStr})}` : core || pctStr || "—";
  const thrStr = thr != null && (throttled || thr >= 1) ? t("member.page_cpu_thr", {pct: f1(thr, 0)}) : throttled ? t("member.page_cpu_thr_on") : "";
  const has = used != null || pct != null || quota != null || thr != null;
  const tipLines = [
    t("member.page_cpu_tip_head", {host: h.label, short}) + (quota ? "" : cpus ? t("member.page_cpu_tip_nocg", {cpus}) : ""),
    thr != null ? t("member.page_cpu_tip_thr", {pct: f1(thr, 1)}) + (throttled && c?.throttle_for != null ? t("member.page_cpu_tip_thr_for", {dur: dur(c.throttle_for)}) : "") : "",
    (h.loadavg || []).length ? t("member.page_cpu_tip_load", {load: (h.loadavg || []).map(v => f1(v)).join(" / ")}) : ""
  ].filter(Boolean);
  return {has, used, quota, cpus, pct, thr, throttled, alert, high, level, core, pctStr, short, thrStr, tip: tipLines.join("\n")};
}

/* ---------- 折线小图与悬停收敛：悬停显示十字线与数值 ---------- */
const CH = {};
// 三处小图独立编号。即使路径舍入后没变，悬停仍用这轮的原始采样和时间窗。
let chN = 0, chPrefix = "";
const chartIds = new Set();
function chartSection(prefix, build) {
  chPrefix = prefix; chN = 0;
  return build();
}
// 超长悬停收敛（#259）：超 8 项按关注度排序，超 12 行截断并提示其余见下方资源区
const TIP_SORT_N = 8, TIP_MAX_N = 12;
function clipTipLines(items, {sortKey = null, unit = t("member.page_unit_item"), max = TIP_MAX_N} = {}) {
  const arr = items.length > TIP_SORT_N && sortKey ? [...items].sort((a, b) => sortKey(b) - sortKey(a)) : items;
  if (arr.length <= max) return arr.map(x => typeof x === "string" ? x : x.text);
  return [...arr.slice(0, max).map(x => typeof x === "string" ? x : x.text), t("member.page_tip_more", {n: arr.length - max, unit})];
}
const histStep = () => Math.max(D.interval || 120, resHistoryStep(D));
// 单条曲线的面积用渐变：贴着曲线最深、往下淡到透明（数据平稳时不会成一块实心方块）；底部一条淡的基线；mean 画这段的平均虚线；band 画多机最小/最大半透明包络带
function chart({series, t0, t1, ymax, ymin = 0, fmt = v => f1(v), H = 46, thr = null, area = true, mean = false, band = null, hoverSeries = null}) {
  const W = 300, id = "ch" + chPrefix + chN++, gap = histStep() * 3.5;
  ymax = Math.max(ymax ?? 0, ...series.flatMap(s => s.pts.map(p => p[1])), ...(band?.pts || []).map(p => p[2]), thr ?? 0, ymin + 1e-9);
  const X = t => (t - t0) / (t1 - t0) * W, Y = v => H - 2 - (H - 6) * (v - ymin) / (ymax - ymin);
  let s = "";
  if (band?.pts?.length) {
    const bpts = band.pts.filter(p => p[0] >= t0 && p[1] != null && p[2] != null);
    let bsegs = [], bcur = [];
    bpts.forEach((p, i) => { if (i && p[0] - bpts[i - 1][0] > gap) { bsegs.push(bcur); bcur = []; } bcur.push(p); });
    if (bcur.length) bsegs.push(bcur);
    for (const sg of bsegs) {
      if (sg.length < 2) continue;
      const top = sg.map((p, i) => (i ? "L" : "M") + X(p[0]).toFixed(1) + "," + Y(p[2]).toFixed(1)).join("");
      const bot = [...sg].reverse().map(p => "L" + X(p[0]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join("");
      s += `<path class="ch-band" d="${top}${bot}Z" fill="${band.color}" fill-opacity=".18"/>`;
    }
  }
  for (const se of series) {
    const pts = se.pts.filter(p => p[0] >= t0 && p[1] != null);
    if (!pts.length) continue;
    let d = "", segs = [], cur = [];
    pts.forEach((p, i) => { if (i && p[0] - pts[i - 1][0] > gap) { segs.push(cur); cur = []; } cur.push(p); });
    segs.push(cur);
    for (const sg of segs) {
      const l = sg.map((p, i) => (i ? "L" : "M") + X(p[0]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join("");
      if (area && series.length === 1) s += `<path d="${l}L${X(sg[sg.length - 1][0]).toFixed(1)},${H}L${X(sg[0][0]).toFixed(1)},${H}Z" fill="url(#${id}g)"/>`;
      d += l;
    }
    s += `<path d="${d}" fill="none" stroke="${se.color}" stroke-width="${se.w || 1.5}" vector-effect="non-scaling-stroke" stroke-linejoin="round"/>`;
    if (mean) { const m = avg(pts.map(p => p[1])); s += `<line x1="0" x2="${W}" y1="${Y(m)}" y2="${Y(m)}" stroke="var(--muted)" stroke-opacity=".7" stroke-dasharray="3 3" vector-effect="non-scaling-stroke"/>`; }
  }
  s = `<line x1="0" x2="${W}" y1="${Y(ymin)}" y2="${Y(ymin)}" stroke="var(--faint)" stroke-opacity=".5" vector-effect="non-scaling-stroke"/>` + s;
  if (area && series.length === 1) s = `<defs><linearGradient id="${id}g" x1="0" y1="0" x2="0" y2="1"><stop offset="0" style="stop-color:${series[0].color};stop-opacity:.28"/>`
    + `<stop offset="1" style="stop-color:${series[0].color};stop-opacity:0"/></linearGradient></defs>` + s;
  if (thr != null) s += `<line x1="0" x2="${W}" y1="${Y(thr)}" y2="${Y(thr)}" stroke="var(--bad)" stroke-dasharray="4 3" vector-effect="non-scaling-stroke"/>`;
  chartIds.add(id);
  CH[id] = {series: hoverSeries || series, band, t0, t1, fmt};
  return `<svg class="ch" id="${id}" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="height:${H}px">${s}
    <line class="xh" x1="0" x2="0" y1="0" y2="${H}" stroke="var(--muted)" vector-effect="non-scaling-stroke" visibility="hidden"/></svg>`;
}
// 多机摘要折线图（GPU 与 CPU 共用唯一实现，#259）：按时间桶聚合为 最小/最大包络带 + 平均线，异常时额外叠画最多 2 条异常线
function summaryChart(allSeries, {t0, t1, ymax = 100, H = 22, fmt = v => f1(v, 0) + "%", color = "var(--accent)", extras = []} = {}) {
  const step = Math.max(histStep(), Math.floor((t1 - t0) / 60));
  const buckets = new Map();
  for (let i = 0; i < allSeries.length; i++) {
    for (const p of allSeries[i].pts) {
      if (p[0] < t0 || p[0] > t1 || p[1] == null) continue;
      const b = Math.floor((p[0] - t0) / step);
      let m = buckets.get(b);
      if (!m) { m = new Map(); buckets.set(b, m); }
      let a = m.get(i);
      if (!a) { a = [0, 0]; m.set(i, a); }
      a[0] += p[1]; a[1] += 1;
    }
  }
  const keys = [...buckets.keys()].sort((a, b) => a - b);
  const bandPts = [], avgPts = [];
  for (const b of keys) {
    const vals = [...buckets.get(b).values()].map(([s, n]) => s / n);
    if (!vals.length) continue;
    const t = Math.min(t1, t0 + (b + 0.5) * step);
    bandPts.push([t, Math.min(...vals), Math.max(...vals)]);
    avgPts.push([t, vals.reduce((a, x) => a + x, 0) / vals.length]);
  }
  const drawSeries = [{name: t("member.page_avg"), color, w: 1.6, pts: avgPts}, ...extras.slice(0, 2)];
  return chart({series: drawSeries, band: {color, pts: bandPts}, hoverSeries: allSeries, t0, t1, ymax, H, area: false, fmt});
}
function chartHover(svg, e) {
  const c = CH[svg.id]; if (!c) return null;
  svg._chAt = {clientX: e.clientX, clientY: e.clientY};
  const r = svg.getBoundingClientRect(), f = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)), at = c.t0 + f * (c.t1 - c.t0);
  const xh = svg.querySelector(".xh"); xh.setAttribute("x1", f * 300); xh.setAttribute("x2", f * 300); xh.setAttribute("visibility", "visible");
  const tol = (c.t1 - c.t0) / 40, hits = [];
  for (const se of c.series) {
    let best = null; for (const p of se.pts) if (p[1] != null && (!best || Math.abs(p[0] - at) < Math.abs(best[0] - at))) best = p;
    if (best && Math.abs(best[0] - at) < tol) hits.push({val: best[1], prio: se.prio || 0, text: `${se.name ? se.name + "  " : ""}${c.fmt(best[1])}`});
  }
  const lines = [];
  if (c.band && hits.length > 1) {
    const vs = hits.map(x => x.val);
    lines.push(t("member.page_chart_band", {avg: c.fmt(avg(vs)), min: c.fmt(Math.min(...vs)), max: c.fmt(Math.max(...vs))}));
  }
  lines.push(...clipTipLines(hits, {sortKey: x => x.prio * 1000 + x.val}));
  return ts(at) + "\n" + (lines.length ? lines.join("\n") : t("member.page_no_data"));
}

/* ---------- 顶栏与告警 ---------- */
// 范围外但仍有活跃任务的边界主机徽章（#417，顶栏与资源卡共用唯一实现）
const outOfScopeBadge = h => h.out_of_scope && !h.returned
  ? ` <span class="badge b-warn" ${tip(t("member.page_oos_tip"))}>${esc(t("member.page_oos"))}</span>` : "";

// 告警按受众分（#142，common.js 的 forUser、alertBox）：给用户的算条数、进红框，只给实验会话的折在下面一行
function topline() {
  const al = forUser(D.alerts);
  const age = Date.now() / 1000 - NOW, stale = age > (D.thresholds?.stale_s ?? 420);   // 与 labmon wait 的 collector_stale 同一门槛（config.stale_limit，缺省配置是 7 分钟）
  const shl = D.lanes.filter(l => l.shared && l.unfinished);
  // 已关闭的临时实例不列（#674）：开不回来，历史任务在时间线上按规格归组；意外离线的另有告警
  const visibleHosts = D.hosts.filter(h => !ephemeralClosed(h) && (!h.returned || retShown(h)) && (!h.pool || shl.some(l => l.host === h.id) || !h.ok));
  // 同池且正常在线、无借用、无严重 CPU 限流告警、在可用算力范围内的主机 >= 2 台时聚合为紧凑药丸，异常/离线/借用/范围外/已归还主机单独前置（#259、#417、#473）
  const isPoolNorm = h => !h.pool && !h.returned && !isEphemeralHost(h) && !h.out_of_scope && h.ok && !h.stale && !h.borrow && !!h.pool_label && !cpuView(h).alert;
  const poolNorm = new Map();
  for (const h of visibleHosts) if (isPoolNorm(h)) {
    let a = poolNorm.get(h.pool_label);
    if (!a) { a = []; poolNorm.set(h.pool_label, a); }
    a.push(h);
  }
  const aggPools = new Set([...poolNorm.entries()].filter(([, a]) => a.length >= 2).map(([k]) => k));
  const renderHost = h => {
    if (h.pool) {
      const sh = shl.filter(l => l.host === h.id), dom = h.id === DOMAIN_ID;   // 域（#671 B4）：同一共享盘上项目可用的几台一起领
      const bad = h.ok ? "" : "\n" + (h.error || t("member.page_pool_read_err")), sty = h.ok ? "" : ` style="color:var(--bad)"`;
      const W = sharedWhat(h.id), what = t("member.page_pool_what", {name: W.name, who: W.who, scope: dom ? W.all : t("member.page_pool_scope_all")});
      return `<span class="nw ${h.ok ? "mut" : ""}"${sty} ${tip(what + "\n" + sh.map(l => t("member.page_pool_par", {lane: laneName(l, D.hosts), par: l.par || 1})).join("\n") + bad)}>${esc(t("member.page_pool_shared_n", {who: dom ? t("member.page_same_drive") : (h.label || t("member.page_pool_fallback")), n: sh.length}))}</span>`;
    }
    const shortName = hostShort(h, {top: true}), fullLine = h.label && h.label !== shortName ? h.label + "\n" : "";
    if (h.returned) return `<span class="nw mut" ${tip(t("member.page_top_ret_tip", {full: fullLine, at: ts(h.returned)}))}><span class="cdot" style="background:var(--faint)"></span> ${esc(t("member.page_top_ret", {name: shortName}))}</span>`;
    const st = hostState(h, NOW), cv = h.ok ? cpuView(h) : null, ex = expiryOf(h, NOW);
    const bad = st.code === "down" || (!!h.stale && st.code !== "prep") || !!cv?.alert;
    const dotCol = st.code === "prep" || st.code === "draining" ? "var(--warn)" : bad ? "var(--bad)" : st.dot;
    const topTip = [fullLine.trim(), st.tip, cv?.has ? cv.tip : "", ex ? ex.tip : ""].filter(Boolean).join("\n");
    const tagsHtml = hostTags(h, {now: NOW, compact: true});
    const stBadge = st.code !== "running" && st.code !== "idle" ? " " + hostStateBadge(h, NOW, {compact: true}) : "";
    return `<span class="nw" ${tip(topTip)}><span class="cdot" style="background:${dotCol}"></span> ${esc(shortName)}</span>${stBadge}${tagsHtml ? " " + tagsHtml : ""}${outOfScopeBadge(h)}`;
  };
  const renderPoolAgg = label => {
    const list = poolNorm.get(label);
    const lines = list.map(h => {
      const cv = cpuView(h);
      return t("member.page_pool_agg_line", {host: h.label}) + (cv.has ? " · CPU " + cv.short + (cv.thrStr ? " " + cv.thrStr : "") : "");
    });
    return `<button type="button" class="top-agg nw" data-pool-jump="${esc(label)}" ${tip(t("member.page_pool_agg_hdr", {label, n: list.length}) + "\n" + lines.join("\n") + "\n" + t("member.page_pool_agg_ft"))}><span class="cdot" style="background:var(--ok)"></span> ${hostTags(list[0], {only: ["tenancy"], compact: true})} · ${esc(t("member.page_n_hosts", {n: list.length}))}</button>`;
  };
  let hostParts;
  if (aggPools.size) {
    const isTopFirst = h => h.pool || h.returned || h.out_of_scope || !h.ok || h.stale || !!h.borrow || !!cpuView(h).alert;
    const singles = visibleHosts.filter(h => !(isPoolNorm(h) && aggPools.has(h.pool_label)));
    const first = singles.filter(isTopFirst), rest = singles.filter(h => !isTopFirst(h));
    hostParts = [...first.map(renderHost), ...rest.map(renderHost), ...[...aggPools].map(renderPoolAgg)];
  } else {
    hostParts = visibleHosts.map(renderHost);
  }
  const hosts = hostParts.length ? hostParts.join(" ")
    : `<span class="nw mut" ${tip(t("member.page_no_hosts_tip"))}>${esc(t("member.page_no_hosts"))}</span>`;
  // 嵌在看板里：标题、更新时间、立即采集与连不上的提示都在看板顶栏上（看板经 embedState 取），这里只留主机与告警
  const title = `<div class="project-title">${LIVE ? `<a class="sm" href="../../" style="color:var(--accent);text-decoration:none">${esc(t("member.page_back_overview"))}</a>` : ""}${projectColorDot(D.project_color)}<h1 ${tip(D.title)}>${esc(D.title)}</h1></div>`;
  const actions = `<div class="project-actions">${themeToggleBtn({variant: "bar"})}${LIVE && canWrite(D.id) ? `<button class="btn" data-now ${BUSY ? "disabled" : ""}>${esc(t("member.page_collect_now"))}</button>` : ""}${LIVE ? `
    <a class="btn" href="../../#/p/${encodeURIComponent(D.id)}/manage" style="text-decoration:none" ${tip(t("member.page_manage_tip"))}>${esc(t("member.page_manage"))}</a>` : ""}</div>`;
  const update = `<span class="mut sm" style="${stale ? "color:var(--bad);font-weight:600" : ""}">${esc(t("member.page_updated", {at: tsNear(NOW)}))}${stale ? esc(t("member.page_stale_min", {n: Math.round(age / 60)})) : ""}</span>`;
  const alerts = al.length ? `<span class="sm" style="color:var(--bad);font-weight:600">⚠ ${esc(t("member.page_alerts_n", {n: al.length}))}</span>` : `<span class="sm" style="color:var(--ok)">✓ ${esc(t("member.page_alerts_ok"))}</span>`;
  const meta = `<span class="sm">${hosts}</span> ${noWorkBadge(D.no_work_since)} ${waitGoneBadge(D.wait_gone_since, al.length > 0 || !!D.no_work_since)} ${alerts}`;
  const feedback = offBadge(OFFLINE, t("member.page_offline_at", {at: tsNear(NOW)})) || (BUSY ? `<span class="sm mut">${esc(t("member.page_collecting"))}</span>` : "");
  const s = `<div class="top">${EMBED ? meta : `${title}${actions}<div class="project-meta">${update} ${meta}</div>
    <div class="project-feedback" role="status">${feedback}</div>`}</div>`;
  return s + alertBox(D.alerts, SS.get("agal", false), {itemSuffix: pageAlertSuffix})
    + (ACK_NW_ERR ? `<div class="rn-err al-ack-err" role="alert">${esc(ACK_NW_ERR)}</div>` : "")
    + platformFaultNotes(D.hosts);
}

// 判定当前登录浏览器用户是否为本项目主人（优先 D.owner 大小写无关匹配，其次普通用户 ME.own；管理员巡检无 owner 字段的快照保守返回 false）。
function isMyProjectPage() {
  if (!LIVE || !ME || !ME.account || !D?.id) return false;
  const meLow = String(ME.name || "").trim().toLowerCase();
  if (D.owner) return !!meLow && String(D.owner).trim().toLowerCase() === meLow;
  if (Array.isArray(ME.own)) return ME.own.includes(D.id);
  return false;
}
function projectPushBanner() {
  if (!isMyProjectPage()) return "";
  return pushRecommendBanner({
    scene: "project_push",
    reason: t("member.page_push_reason"),
    ttlMs: 86400000,
    href: "../../#/me/push",
    target: EMBED ? "_top" : "",
    dismissLabel: t("member.page_push_dismiss"),
  });
}

/* ---------- 指标块与点击详情抽屉（唯一数据构造 KPI_MAP，#733） ---------- */
let KPI_MAP = {}, KPI_OPEN = null, KPI_TRIGGER = null, KPI_VP = null;
const kpiTipText = (...parts) => [...parts.filter(Boolean), t("member.page_kpi_more_tip")].join("\n");
const kpiCardHtml = (id, titleHtml, valHtml, midHtml, subHtml, hoverText, valStyle = "") =>
  `<div class="kpi${KPI_OPEN === id ? " on" : ""}" data-kpi="${id}" role="button" tabindex="0" aria-haspopup="dialog" aria-expanded="${KPI_OPEN === id ? "true" : "false"}" ${tip(hoverText)}>`
  + `<div class="k"><span class="kt">${titleHtml}</span><span class="kh">${esc(t("member.page_kpi_detail"))}</span></div>`
  + `<div class="v"${valStyle ? ` style="${valStyle}"` : ""}>${valHtml}</div>${midHtml}${subHtml ? `<div class="s">${subHtml}</div>` : ""}</div>`;
const kpiSecHtml = (title, itemsHtml, count = null) =>
  `<div class="kpop-sec"><div class="kpop-sh">${esc(title)}${count != null ? ` <span class="badge b-mute">${count}</span>` : ""}</div><div class="kpop-list">${itemsHtml}</div></div>`;
const kpiItemHtml = ({main, val = "", valCls = "", sub = "", cmd = "", level = "", meter = ""}) =>
  `<div class="kpop-item${level ? " " + level : ""}"><div class="kpop-row"><span class="kpop-main">${main}</span>${val ? `<span class="kpop-val"${valCls ? ` style="color:var(--${valCls})"` : ""}>${val}</span>` : ""}</div>${meter}${sub ? `<div class="kpop-sub">${sub}</div>` : ""}${cmd ? `<div class="kpop-cmd">${cmd}</div>` : ""}</div>`;
function kpiOvHtml({stats = [], tags = [], viz = "", foot = ""} = {}) {
  const parts = [];
  const xs = stats.filter(Boolean);
  if (xs.length) {
    const colCls = xs.length === 1 ? " c1" : xs.length === 3 ? " c3" : xs.length >= 4 ? " c4" : "";
    parts.push(`<div class="kpop-stats${colCls}">${xs.map(s =>
      `<div class="kpop-stat${s.cls ? " " + s.cls : ""}"${s.tip ? " " + tip(s.tip) : ""}>`
      + `<div class="kl">${esc(s.label)}</div>`
      + `<div class="kv"${s.valCls ? ` style="color:var(--${s.valCls})"` : ""}>${s.val}</div>`
      + `${s.sub ? `<div class="ks">${esc(s.sub)}</div>` : ""}</div>`).join("")}</div>`);
  }
  const tsList = tags.filter(Boolean);
  if (tsList.length) {
    parts.push(`<div class="kpop-tags">${tsList.map(t =>
      `<span class="badge ${t.cls || "b-mute"}"${t.tip ? " " + tip(t.tip) : ""}>${esc(t.text)}</span>`).join("")}</div>`);
  }
  if (viz) parts.push(`<div class="kpop-viz">${viz}</div>`);
  if (foot) parts.push(`<div class="kpop-foot">${esc(foot)}</div>`);
  return parts.length ? `<div class="kpop-ov">${parts.join("")}</div>` : "";
}

const laneEtaHi = l => (!l || l.paused || l.prep || !l.unfinished) ? null : l.eta_hi;

const kpiCntVal = n => { const s = t("member.page_cnt_items", {n}), p = String(n); return s.startsWith(p + " ") ? `${esc(p)}<small>${esc(s.slice(p.length))}</small>` : esc(s); };
function kpiUsageCard(map) {
  if (!D.totals || typeof D.totals !== "object") return "";
  const u = projTotalsSummary(D.totals);
  const {gh, ch, jobs, byGpu, gpuDay, cpuDay} = u;
  const valHtml = u.mainUnit ? `${esc(u.mainVal)}<small> ${u.mainUnit}</small>` : "—";
  const gpuSum = byGpu.reduce((a, x) => a + x.gpu_h, 0) || gh;
  const barTip = byGpu.map(x => t("member.page_usage_gpu_h", {gpu: x.gpu, h: fmtUsageHrs(x.gpu_h)})).join(" · ");
  const multiBar = byGpu.length > 1 && gh > 0
    ? segBar(byGpu.map((x, i) => ({w: Math.max(0, x.gpu_h / gpuSum * 100), bg: CC[i % CC.length]})), {cls: "meter", tip: barTip})
    : "";
  let subHtml;
  if (gh > 0) {
    const cpuPart = u.hasCpu ? t("member.page_usage_cpu_h", {h: fmtUsageHrs(ch)}) : t("member.page_usage_cpu_na");
    const baseSub = t("member.page_usage_sub_jobs", {cpu: cpuPart, n: jobs});
    subHtml = byGpu.length === 1 ? `${esc(baseSub)}<br>${esc(byGpu[0].gpu)}` : esc(baseSub);
  } else if (ch > 0) {
    subHtml = esc(u.hasGpu ? t("member.page_usage_n_jobs", {n: jobs}) : t("member.page_usage_no_gpu", {n: jobs}));
  } else {
    subHtml = esc(jobs > 0 ? t("member.page_usage_no_dur", {n: jobs}) : t("member.page_usage_empty"));
  }
  const foot = gpuDay && cpuDay
    ? (gpuDay === cpuDay ? t("member.page_usage_since_both", {day: gpuDay}) : t("member.page_usage_since_diff", {gday: gpuDay, cday: cpuDay}))
    : gpuDay ? t("member.page_usage_since_gpu", {day: gpuDay}) : cpuDay ? t("member.page_usage_since_cpu", {day: cpuDay}) : "";
  const ovHtml = kpiOvHtml({
    stats: [
      {label: t("member.page_usage_gpu_lbl"), val: `${esc(fmtUsageHrs(gh))}<small> ${esc(t("member.page_unit_gh"))}</small>`},
      {label: t("member.page_usage_cpu_lbl"), val: u.hasCpu ? `${esc(fmtUsageHrs(ch))}<small> ${esc(t("member.page_unit_ch"))}</small>` : `<span class="mut">${esc(t("member.page_usage_pending"))}</span>`},
      {label: t("member.page_usage_jobs_lbl"), val: kpiCntVal(jobs)},
    ],
    viz: multiBar,
    foot,
  });
  const detailHtml = byGpu.length
    ? kpiSecHtml(t("member.page_usage_by_gpu"), byGpu.map((x, i) => {
      const pct = gpuSum > 0 ? x.gpu_h / gpuSum * 100 : 0;
      const col = byGpu.length > 1 ? CC[i % CC.length] : "var(--accent)";
      const dotHtml = byGpu.length > 1 ? `<span class="cdot" style="background:${col};margin-right:5px"></span>` : "";
      return kpiItemHtml({
        main: `${dotHtml}${esc(x.gpu)}`,
        val: esc(t("member.page_val_gh", {h: fmtUsageHrs(x.gpu_h)})),
        meter: segBar([{w: Math.min(100, pct), bg: col}], {cls: "meter"}),
        sub: esc(t("member.page_share_pct", {pct: f1(pct, 0)})),
      });
    }).join(""), byGpu.length)
    : (!u.has ? `<div class="kpop-note" style="margin:0">${esc(t("member.page_usage_empty"))}</div>` : "");
  map.usage = {
    id: "usage",
    title: t("member.page_usage_title"),
    help: usageAccountingText() + t("member.page_usage_help_sfx"),
    body: ovHtml + detailHtml,
  };
  return kpiCardHtml("usage", esc(t("member.page_usage_title")), valHtml, multiBar, subHtml, kpiTipText(projTotalsTip(D.totals)));
}

function kpiDoneCard(map) {
  const next = (D.markers || []).filter(m => m.ts > NOW).sort((a, b) => a.ts - b.ts)[0];
  const end = D.all_done_ts;
  const prepping = D.lanes.some(l => l.prep && l.unfinished && !l.paused);   // 临时主机还在准备（#576）：完成时刻未知
  const busy = D.lanes.filter(l => l.unfinished && l.eta_ts).sort((a, b) => b.eta_ts - a.eta_ts);
  const endHi = prepping || !end ? null
    : (etaHiValid(end, D.eta_hi) ?? busy.reduce((mx, l) => { const h = etaHiValid(end, laneEtaHi(l)); return h != null && (mx == null || h > mx) ? h : mx; }, null));
  const endParts = end ? etaRangeParts(end, endHi) : {base: "—", hi: ""};
  const endDur = end ? etaDurRangeText(end, endHi, NOW) : "";
  let meter = "", sub = end ? esc(endDur) : prepping ? esc(t("member.page_done_prep")) : D.no_work_since ? `<span ${tip(noWorkTip(D.no_work_since))}>${esc(noWorkLabel())}</span>` : esc(t("member.page_done_none"));
  let mileNote = "", mileViz = "";
  if (next && end) {
    const f = (end - NOW) / (next.ts - NOW), late = f > 1;
    meter = segBar([{w: Math.min(100, f * 100), bg: late ? "var(--bad)" : "var(--accent)"}], {cls: "meter", tip: t("member.page_done_mile_tip", {eta: etaRangeText(end, endHi), label: next.label, at: ts(next.ts)})});
    sub = late ? `<span style="color:var(--bad)">${esc(t("member.page_done_late", {label: next.label, dur: dur(end - next.ts)}))}</span>` : esc(t("member.page_done_left", {label: next.label, dur: dur(next.ts - end)}));
    if (endParts.hi) sub += ` · ${esc(t("member.page_done_cons", {hi: endParts.hi}))}`;
    mileNote = (late ? t("member.page_done_mile_late", {label: next.label, at: ts(next.ts), dur: dur(end - next.ts)}) : t("member.page_done_mile_left", {label: next.label, at: ts(next.ts), dur: dur(next.ts - end)})) + (endParts.hi ? t("member.page_done_mile_hi", {at: ts(endHi)}) : "");
    mileViz = `<div class="kpop-viz-hd"><span>${esc(t("member.page_done_mile_hd", {label: next.label, at: ts(next.ts)}))}</span><span style="color:${late ? "var(--bad)" : "var(--muted)"};font-weight:${late ? 600 : 400}">${esc(late ? t("member.page_done_mile_late_s", {dur: dur(end - next.ts)}) : t("member.page_done_mile_left_s", {dur: dur(next.ts - end)}))}</span></div>`
      + segBar([{w: Math.min(100, Math.max(0, f * 100)), bg: late ? "var(--bad)" : "var(--accent)"}], {cls: "meter", tip: mileNote});
  }
  const paused = D.lanes.filter(l => l.paused), holding = D.lanes.some(l => l.has_hold && l.unfinished);
  const over = busy.filter(l => l.overrun);
  if (over.length) sub += ` · <span style="color:var(--warn)">${esc(t("member.page_done_over"))}</span>`;
  if (paused.length) sub += ` · <span style="color:var(--warn)">${esc(t("member.page_done_paused_sub", {n: paused.length}))}</span>`;
  else if (holding) sub += ` · ${esc(t("member.page_done_has_hold"))}`;
  const holdNote = holding ? t("member.page_done_hold_note", {how: t(holdGuess(D.jobs) ? "member.page_done_hold_guess" : "member.page_done_hold_dep")}) : "";
  const rawProjReasons = prepping || (!end && !busy.length) ? []
    : (Array.isArray(D.eta_reasons) && D.eta_reasons.length ? D.eta_reasons
      : (Array.isArray(busy[0]?.eta_reasons) ? busy[0].eta_reasons : []));
  const projReasons = rawProjReasons.map(r => ({r, text: etaReasonText(r)})).filter(x => x.text);
  const doneNotes = [
    end ? t("member.page_done_note_eta", {eta: etaRangeText(end, endHi)}) + (endDur ? t("member.page_paren", {text: endDur}) : "") : prepping ? t("member.page_done_prep") : D.no_work_since ? noWorkTip(D.no_work_since) : t("member.page_done_note_none"),
    endParts.hi ? t("member.page_done_hi_note") : "",
    mileNote,
    busy.length ? t("member.page_done_busy_n", {n: busy.length}) + (busy.length > 1 ? t("member.page_done_busy_last", {lane: laneName(busy[0], D.hosts), eta: etaRangeText(busy[0].eta_ts, prepping ? null : laneEtaHi(busy[0]))}) : "") : "",
    projReasons.length ? t("member.page_done_reasons_note", {list: projReasons.map(x => x.text).join(t("member.page_semi_sep"))}) : "",
    paused.length ? t("member.page_done_paused_note", {n: paused.length}) : "",
    holdNote,
  ].filter(Boolean);
  const doneSections = [];
  if (projReasons.length) {
    doneSections.push(kpiSecHtml(t("member.page_done_reasons_h"), projReasons.map(({r, text}) => kpiItemHtml({
      main: esc(etaReasonShort(r) || t("member.page_done_reason_fb")),
      sub: esc(text),
      level: r.k === "ext_busy" || r.k === "host_cut" || r.k === "unknown_run" ? "warn" : "",
    })).join(""), projReasons.length));
  }
  if (busy.length) {
    doneSections.push(kpiSecHtml(t("member.page_done_lanes_h"), busy.map(l => {
      const lHi = prepping ? null : laneEtaHi(l);
      const topWhy = Array.isArray(l.eta_reasons) ? (l.eta_reasons.map(etaReasonShort).find(Boolean) || "") : "";
      const tags = [
        l.started === false ? t("member.page_done_unstarted") : "",
        l.has_hold ? t("member.page_done_has_hold") : "",
        l.overrun ? t("member.page_done_lane_over") : "",
        topWhy,
      ].filter(Boolean);
      return kpiItemHtml({
        main: esc(laneName(l, D.hosts)),
        val: esc(etaRangeText(l.eta_ts, lHi)),
        valCls: l.overrun ? "warn" : "",
        sub: esc([etaDurRangeText(l.eta_ts, lHi, NOW), ...tags].filter(Boolean).join(" · ")),
        level: l.overrun ? "warn" : "",
      });
    }).join(""), busy.length));
  }
  if (paused.length) {
    doneSections.push(kpiSecHtml(t("member.page_done_paused_h"), paused.map(l => kpiItemHtml({
      main: esc(laneName(l, D.hosts)),
      val: esc(t("member.page_paused")),
      valCls: "warn",
      sub: esc(laneState(l)),
      level: "warn",
    })).join(""), paused.length));
  }
  const doneStats = end
    ? [
      {label: t("member.page_done_eta_lbl"), val: endParts.hi ? `${esc(endParts.base)}<small> ~ ${esc(endParts.hi)}</small>` : esc(endParts.base)},
      {label: t("member.page_done_rem_lbl"), val: esc(endDur || "—"), sub: busy.length ? t("member.page_done_busy_sub", {n: busy.length}) : ""},
    ]
    : [
      {label: t("member.page_done_cur_lbl"), val: esc(prepping ? t("member.page_done_cur_prep") : D.no_work_since ? noWorkLabel() : t("member.page_done_title")),
        sub: prepping ? t("member.page_done_prep") : D.no_work_since ? t("member.page_done_nowork_sub", {at: ts(D.no_work_since)}) : t("member.page_done_none")},
      paused.length ? {label: t("member.page_done_paused_stat"), val: esc(t("member.page_cnt_lanes", {n: paused.length})), cls: "warn", valCls: "warn"} : null,
    ];
  const doneTags = [
    over.length ? {text: t("member.page_done_over_tag", {n: over.length}), cls: "b-warn"} : null,
    paused.length ? {text: t("member.page_done_paused_tag", {n: paused.length}), cls: "b-warn"} : null,
    holding ? {text: t("member.page_done_has_hold"), cls: "b-mute", tip: holdNote} : null,
    endParts.hi ? {text: t("member.page_done_cons", {hi: endParts.hi}), cls: "b-info"} : null,
  ];
  const doneHelp = [
    endParts.hi ? t("member.page_done_hi_help") : "",
    holdNote,
  ].filter(Boolean).join("\n");
  const title = t("member.page_done_title") + (busy.length > 1 ? t("member.page_done_title_last", {lane: laneName(busy[0], D.hosts)}) : "");
  map.done = {
    id: "done",
    title,
    help: doneHelp,
    body: kpiOvHtml({stats: doneStats, tags: doneTags, viz: mileViz}) + doneSections.join(""),
  };
  const endValHtml = endParts.hi ? `<span class="kpi-eta"><span>${esc(endParts.base)}</span><span class="kpi-hi"> ~ ${esc(endParts.hi)}</span></span>` : esc(endParts.base);
  return kpiCardHtml("done", esc(title), endValHtml, meter, sub, kpiTipText(doneNotes.join("\n")));
}

function kpiGpuCard(map, gl, {multi, gpuSum, gname, dot, runN, since}) {
  const series = gl.map((g, k) => ({name: gl.length > 1 ? gname(g) : "", color: CC[k % CC.length],
    pts: HIST(g.host.id).filter(r => r.busy && r.busy[g._gi] != null).map(r => [r.t, r.busy[g._gi]])}));
  const avgBusy = utilAvg(gl.map(g => gpuBusy(g.host, g.index)), gl.map(g => g.util));
  const ut = g => utilText(gpuBusy(g.host, g.index), g.util), U = utilText(avgBusy);
  const mine = utilMine(D.gpu_mine);
  const whole = t("member.page_whole_host", {n: runN});
  const notMine = !runN && (avg(gl.map(g => gpuBusy(g.host, g.index)?.now ?? g.util)) || 0) > 5;
  const gRows = gl.map((g, k) => ({g, k, t: ut(g)}));
  const gRanked = [...gRows].sort((a, b) => (b.t.v ?? -1) - (a.t.v ?? -1));
  let gSub;
  if (gpuSum) {
    const ranked = gRanked.filter(x => x.t.v != null);
    const hi = ranked[0], lo = ranked[ranked.length - 1];
    const ext = hi && lo ? (hi.g === lo.g || Math.round(hi.t.v) === Math.round(lo.t.v)
      ? esc(t("member.page_gpu_all", {val: hi.t.big})) : esc(t("member.page_gpu_hl", {hiName: gname(hi.g), hi: hi.t.big, loName: gname(lo.g), lo: lo.t.big}))) : "";
    gSub = notMine
      ? [`<span style="color:var(--warn)">${esc(t("member.page_gpu_not_mine"))}</span>`, mine ? esc(mine.sub) : ext].filter(Boolean)
      : [ext, mine ? esc(mine.sub) : ""].filter(Boolean);
  } else {
    gSub = [gl.length > 1 ? gRows.map(({g, k, t: utv}) => dot(k, `${esc(gname(g))} ${utv.big}`)).join(" · ") : esc(U.sub), mine ? esc(mine.sub) : "",
      notMine ? esc(t("member.page_gpu_not_mine")) : ""].filter(Boolean);
  }
  const drawChart = H => gpuSum
    ? summaryChart(series, {t0: since, t1: NOW, ymax: 100, H, color: "var(--accent)", fmt: v => f1(v, 0) + "%"})
    : chart({series, t0: since, t1: NOW, ymax: 100, H, area: gl.length === 1, fmt: v => f1(v, 0) + "%"});
  const gChart = drawChart(22), gPopChart = drawChart(56);
  const gpuStats = avgBusy && !avgBusy.probe
    ? [
      {label: t("member.page_now"), val: esc(pctText(avgBusy.now))},
      {label: avgBusy.m10 != null && avgBusy.cov > 0 && avgBusy.cov < 570 ? t("member.page_recent_dur", {dur: dur(avgBusy.cov)}) : t("member.page_recent_10m"), val: esc(pctText(avgBusy.m10))},
      {label: avgBusy.h1 != null && avgBusy.cov >= 570 && avgBusy.cov < 3300 ? t("member.page_recent_dur", {dur: dur(avgBusy.cov)}) : t("member.page_recent_1h"), val: esc(pctText(avgBusy.cov >= 570 || avgBusy.m10 == null ? avgBusy.h1 : null))},
      {label: avgBusy.d1 != null && avgBusy.d1cov > 0 && avgBusy.d1cov < 82800 ? t("member.page_recent_dur", {dur: dur(avgBusy.d1cov)}) : t("member.page_recent_24h"), val: esc(pctText(avgBusy.d1))},
    ]
    : [
      {label: t("member.page_now"), val: esc(pctText(avgBusy?.now)), sub: avgBusy?.probe ? t("member.page_live_sample") : ""},
      {label: t("member.page_online_gpus"), val: `${gl.length}<small> ${esc(t("member.page_unit_gpu_sfx"))}</small>`},
    ];
  const gpuTags = [
    {text: t("member.page_proj_running_n", {n: runN}), cls: runN > 0 ? "b-ok" : "b-mute"},
    avgBusy?.ka != null ? {text: t("member.page_gpu_ka_all", {pct: pctText(avgBusy.ka)}), cls: "b-mute"}
      : avgBusy?.nka ? {text: t("member.page_gpu_ka_n", {n: avgBusy.nka}), cls: "b-mute"} : null,
    notMine ? {text: t("member.page_gpu_not_mine_tag"), cls: "b-warn", tip: t("member.page_gpu_not_mine")} : null,
    mine ? {text: mine.sub, cls: "b-info", tip: mine.tip} : null,
    avgBusy?.nprobe ? {text: t("member.page_gpu_no_worker", {n: avgBusy.nprobe}), cls: "b-mute"} : null,
  ];
  const gpuHelp = [
    t("member.page_gpu_help"),
    avgBusy?.how || utilHow(),
    avgBusy?.nprobe ? t("member.page_gpu_help_probe", {n: avgBusy.nprobe}) : "",
  ].filter(Boolean).join("\n");
  const gpuNotes = [whole, U.tip, mine ? mine.tip : "", notMine ? t("member.page_gpu_not_mine") : ""].filter(Boolean);
  map.gpu = {
    id: "gpu",
    title: t("member.page_gpu_title", {n: gl.length}),
    help: gpuHelp,
    body: kpiOvHtml({
      stats: gpuStats,
      tags: gpuTags,
      viz: `<div class="kpop-viz-hd"><span>${esc(t("member.page_gpu_6h"))}</span><span>${esc(t(gpuSum ? "member.page_viz_env" : gl.length > 1 ? "member.page_viz_per_gpu" : "member.page_viz_one_gpu"))}</span></div>${gPopChart}`,
    }) + kpiSecHtml(t("member.page_gpu_sec"), gRanked.map(({g, t: utv}) => kpiItemHtml({
      main: `${esc(g.host.label)} · GPU${g.index} <span class="mut sm">${esc(g.name || "")}</span>`,
      val: `${esc(utv.big)} <span class="mut sm">(${esc(utv.span)})</span>`,
      sub: [utv.sub ? esc(utv.sub) : "", esc(t("member.page_gpu_temp", {v: f1(g.temp, 0)})), esc(t("member.page_gpu_pwr", {v: f1(g.power, 0), lim: f1(g.power_limit, 0)}))].filter(Boolean).join(" · "),
    })).join(""), gRanked.length),
  };
  return kpiCardHtml("gpu", esc(t("member.page_gpu_title", {n: gl.length})),
    `${U.big.replace("%", "")}<small>%${U.span && U.span !== t("common.util_now") ? " " + esc(U.span) : ""}${gl.length > 1 ? " " + esc(t("member.page_avg")) : ""}</small>`,
    gChart, gSub.join("<br>"), kpiTipText(gpuNotes.join("\n")));
}

function kpiMemCard(map, gl, {multi, gpuSum, gname, dot, runN}) {
  const used = sum(gl.map(g => g.mem_used)) / 1024, tot = sum(gl.map(g => g.mem_total)) / 1024;     // 显存探针给的是 MiB
  const procs = D.hosts.flatMap(h => (h.gpu_procs || []).map(p => ({...p, host: h})));
  let memFull = 0, memUse = 0, memIdle = 0;
  for (const g of gl) {
    const f = g.mem_total ? g.mem_used / g.mem_total : 0;
    if (f > 0.9) memFull++; else if (f > 0.1) memUse++; else memIdle++;
  }
  const memSum = gl.length > 4;
  const fullUsed = sum(gl.filter(g => g.mem_total && g.mem_used / g.mem_total > 0.9).map(g => g.mem_used)) / 1024;
  const normUsed = Math.max(0, used - fullUsed);
  const totBar = segBar(tot > 0 ? [{w: fullUsed / tot * 100, bg: "var(--bad)"}, {w: normUsed / tot * 100, bg: "var(--accent)"}] : [], {
    cls: "meter", tip: t("member.page_mem_bar_tip", {used: f1(used), tot: f1(tot, 0), free: f1(Math.max(0, tot - used))}),
  });
  const memBar = memSum ? totBar
    : `<div class="segs">${gl.map((g, k) => {
      const f = g.mem_used / g.mem_total, c = f > 0.9 ? "var(--bad)" : CC[k % CC.length];
      return `<span class="sg" style="flex:${g.mem_total}"><i style="width:${f * 100}%;background:${c}"></i></span>`;
    }).join("")}</div>`;
  let memSub;
  if (gpuSum) {
    const byFree = [...gl].sort((a, b) => (a.mem_total - a.mem_used) - (b.mem_total - b.mem_used));
    const tight = byFree[0], loose = byFree[byFree.length - 1];
    const ext = t("member.page_mem_ext", {tName: gname(tight), tFree: f1((tight.mem_total - tight.mem_used) / 1024, 0), lName: gname(loose), lFree: f1((loose.mem_total - loose.mem_used) / 1024, 0)});
    memSub = memSum
      ? `${memFull ? `<span style="color:var(--bad);font-weight:600">${esc(t("member.page_mem_full_n", {n: memFull}))}</span>` : esc(t("member.page_mem_full_n", {n: 0}))} · ${esc(t("member.page_mem_use_n", {n: memUse}))} · ${esc(t("member.page_mem_idle_n", {n: memIdle}))}<br>${esc(ext)}`
      : `${memFull ? `<span style="color:var(--bad);font-weight:600">${esc(t("member.page_mem_hi_n", {n: memFull}))}</span> · ` : ""}${esc(ext)}`;
  } else {
    memSub = gl.length > 1 ? gl.map((g, k) => dot(k, esc(t("member.page_mem_dot_free", {name: gname(g), free: f1((g.mem_total - g.mem_used) / 1024, 0)})))).join(" · ")
      : esc(t("member.page_mem_one_sub", {n: procs.length, free: f1(tot - used, 0)}));
  }
  const mCards = [...gl].sort((a, b) => (b.mem_total ? b.mem_used / b.mem_total : 0) - (a.mem_total ? a.mem_used / a.mem_total : 0));
  const mProcs = [...procs].sort((a, b) => (b.mem || 0) - (a.mem || 0));
  const whole = t("member.page_whole_host", {n: runN});
  const memNotes = [whole, t("member.page_mem_bar_tip", {used: f1(used), tot: f1(tot, 0), free: f1(tot - used)}),
    memSum ? t("member.page_mem_sum_note", {full: memFull, use: memUse, idle: memIdle}) : "", t("member.page_mem_cnt_note", {gpus: gl.length, procs: mProcs.length})].filter(Boolean);
  const memTitle = t(memSum ? "member.page_mem_title_n" : gl.length > 1 ? "member.page_mem_title_multi" : "member.page_mem_title_one", {n: gl.length});
  map.mem = {
    id: "mem",
    title: memTitle,
    help: t("member.page_mem_help"),
    body: kpiOvHtml({
      stats: [
        {label: t("member.page_mem_used_lbl"), val: `${f1(used)}<small> / ${f1(tot, 0)} GiB</small>`, sub: tot > 0 ? t("member.page_share_pct", {pct: f1(used / tot * 100, 0)}) : ""},
        {label: t("member.page_mem_free_lbl"), val: `${f1(Math.max(0, tot - used))}<small> GiB</small>`},
        {label: t("member.page_mem_procs_lbl"), val: kpiCntVal(mProcs.length)},
      ],
      tags: [
        {text: t("member.page_mem_full_n", {n: memFull}), cls: memFull > 0 ? "b-bad" : "b-mute", tip: t("member.page_mem_full_tip")},
        {text: t("member.page_mem_use_n", {n: memUse}), cls: memUse > 0 ? "b-info" : "b-mute", tip: t("member.page_mem_use_tip")},
        {text: t("member.page_mem_idle_n", {n: memIdle}), cls: memIdle > 0 ? "b-ok" : "b-mute", tip: t("member.page_mem_idle_tip")},
        {text: t("member.page_proj_running_n", {n: runN}), cls: runN > 0 ? "b-ok" : "b-mute"},
      ],
      viz: totBar,
    }) + kpiSecHtml(t("member.page_mem_sec"), mCards.map(g => {
      const frac = g.mem_total ? g.mem_used / g.mem_total : 0, hi = frac > 0.9;
      const uInfo = gpuUnacctInfo(null, g);
      const barSeg = (uInfo.isUnsplit || uInfo.isUnavailable) && !hi
        ? [{w: Math.min(100, frac * 100), bg: uInfo.segBg, cls: uInfo.segCls}]
        : [{w: Math.min(100, frac * 100), bg: hi ? "var(--bad)" : (uInfo.isExternal && uInfo.paused ? "var(--warn)" : "var(--accent)")}];
      const uSub = uInfo.short ? ` · ${uInfo.short}` : "";
      return kpiItemHtml({
        main: `${esc(g.host.label)} · GPU${g.index}`,
        val: `${f1(g.mem_used / 1024)} / ${f1(g.mem_total / 1024, 0)} GiB`,
        valCls: hi ? "bad" : "",
        meter: segBar(barSeg, {cls: "meter"}),
        sub: esc(t("member.page_mem_card_sub", {free: f1((g.mem_total - g.mem_used) / 1024), pct: f1(frac * 100, 0)}) + (hi ? t("member.page_mem_full_sfx") : "") + uSub),
        level: hi ? "bad" : "",
      });
    }).join(""), mCards.length)
      + kpiSecHtml(t("member.page_mem_procs_lbl"), mProcs.length ? mProcs.map(p => kpiItemHtml({
        main: `${multi ? esc(hostShort(p.host)) + " · " : ""}${esc(gpuProcName(p))}`,
        val: `${f1((p.mem || 0) / 1024)} GiB`,
        cmd: esc(p.cmd || "—"),
      })).join("") : `<div class="kpop-note" style="margin:0">${esc(t("member.page_no_gpu_proc"))}</div>`, mProcs.length),
  };
  return kpiCardHtml("mem", esc(memTitle),
    `${f1(used, 0)}<small> / ${f1(tot, 0)} GiB</small>`, memBar, memSub, kpiTipText(memNotes.join("\n")));
}

function kpiCpuCard(map, hostColorIdx, since) {
  const cl = D.hosts.filter(h => h.ok && !h.pool && !h.returned).map(h => ({h, c: cpuView(h)})).filter(x => x.c.has);
  if (!cl.length) return "";
  const cpuSum = cl.length >= 4;
  const cpuColor = (h, k) => cl.length === 1 ? "var(--cpu)" : CC[(hostColorIdx.get(h.id) ?? k) % CC.length];
  const dot = (h, k, txt) => `<span class="nw"><span class="cdot" style="background:${cpuColor(h, k)}"></span> ${txt}</span>`;
  const series = cl.map(({h, c}, k) => ({
    name: cl.length > 1 ? hostShort(h) : "",
    color: cpuColor(h, k),
    prio: c.alert ? 3 : c.throttled ? 2 : c.high ? 1 : 0,
    pts: HIST(h.id).filter(r => r.cpu_pct != null).map(r => [r.t, Math.min(100, Math.max(0, r.cpu_pct))]),
  }));
  const pcts = cl.map(x => x.c.pct).filter(v => v != null);
  const avgPct = pcts.length ? avg(pcts) : null;
  const worst = cl.some(x => x.c.level === "bad") ? "bad" : cl.some(x => x.c.level === "warn") ? "warn" : "";
  const big = cl.length === 1
    ? (cl[0].c.pct != null ? `${f1(cl[0].c.pct, 0)}<small>%${cl[0].c.core ? " · " + esc(cl[0].c.core) : ""}</small>` : `${esc(cl[0].c.core || "—")}`)
    : (avgPct != null ? `${f1(avgPct, 0)}<small>% ${esc(t("member.page_avg"))}</small>` : "—");
  const item = ({h, c}, k) => {
    const tag = c.thrStr ? ` <span style="color:var(--${c.level || "warn"});font-weight:600">${esc(c.thrStr)}</span>`
      : c.high ? ` <span style="color:var(--warn);font-weight:600">${esc(t("member.page_cpu_high"))}</span>` : "";
    const val = cl.length > 1 ? (c.pctStr || c.core || "—") : c.short;
    const txt = `${cl.length > 1 ? esc(hostShort(h)) + " " : "CPU "}<span style="${c.level ? `color:var(--${c.level})` : ""}">${esc(val)}</span>${tag}`;
    return cl.length > 1 ? dot(h, k, txt) : txt;
  };
  const thrH = cl.filter(x => x.c.alert || x.c.throttled).sort((a, b) => (b.c.alert - a.c.alert) || ((b.c.thr ?? 0) - (a.c.thr ?? 0)));
  const hiH = cl.filter(x => !x.c.alert && !x.c.throttled && x.c.high).sort((a, b) => (b.c.pct ?? 0) - (a.c.pct ?? 0));
  const extras = cpuSum ? cl.map((x, k) => ({x, se: series[k]}))
    .filter(({x}) => x.c.alert || x.c.throttled || x.c.high)
    .sort((a, b) => (b.se.prio - a.se.prio) || ((b.x.c.thr ?? 0) - (a.x.c.thr ?? 0)) || ((b.x.c.pct ?? 0) - (a.x.c.pct ?? 0)))
    .slice(0, 2)
    .map(({x, se}) => ({...se, color: x.c.alert ? "var(--bad)" : "var(--warn)", w: 1.6})) : [];
  const drawChart = H => cpuSum
    ? summaryChart(series, {t0: since, t1: NOW, ymax: 100, H, color: "var(--cpu)", extras, fmt: v => f1(v, 0) + "%"})
    : chart({series, t0: since, t1: NOW, ymax: 100, H, area: cl.length === 1, fmt: v => f1(v, 0) + "%"});
  const cChart = drawChart(22), cPopChart = drawChart(56);
  let cSub;
  if (cpuSum) {
    const fmtNames = xs => xs.slice(0, 2).map(x => esc(hostShort(x.h))).join(t("member.page_list_sep")) + (xs.length > 2 ? t("member.page_etc") : "");
    const warnParts = [];
    if (thrH.length) warnParts.push(`<span style="color:${thrH.some(x => x.c.alert) ? "var(--bad)" : "var(--warn)"};font-weight:600">${esc(t("member.page_cpu_thr_hosts", {n: thrH.length, names: fmtNames(thrH)}))}</span>`);
    if (hiH.length) warnParts.push(`<span style="color:var(--warn);font-weight:600">${esc(t("member.page_cpu_hi_hosts", {n: hiH.length, names: fmtNames(hiH)}))}</span>`);
    const byPct = cl.filter(x => x.c.pct != null).sort((a, b) => b.c.pct - a.c.pct);
    const ext = byPct.length >= 2
      ? t("member.page_cpu_hl", {hiName: hostShort(byPct[0].h), hi: f1(byPct[0].c.pct, 0), loName: hostShort(byPct[byPct.length - 1].h), lo: f1(byPct[byPct.length - 1].c.pct, 0)})
      : byPct.length === 1 ? t("member.page_cpu_h_one", {hiName: hostShort(byPct[0].h), hi: f1(byPct[0].c.pct, 0)}) : "";
    cSub = warnParts.length ? [warnParts.join(" · "), esc(ext)].filter(Boolean).join("<br>") : esc(ext);
  } else {
    cSub = cl.map(item).join(" · ");
  }
  const cRanked = [...cl].sort((a, b) => {
    const pa = a.c.alert ? 3 : a.c.throttled ? 2 : a.c.high ? 1 : 0;
    const pb = b.c.alert ? 3 : b.c.throttled ? 2 : b.c.high ? 1 : 0;
    return (pb - pa) || ((b.c.pct ?? -1) - (a.c.pct ?? -1));
  });
  const thrLvl = thrH.some(x => x.c.alert) ? "bad" : thrH.length ? "warn" : "";
  const cpuNotes = [
    t("member.page_cpu_note"),
    [t("member.page_n_hosts_tot", {n: cl.length}), avgPct != null ? t("member.page_cpu_avg_n", {pct: f1(avgPct, 0)}) : "", thrH.length ? t("member.page_cpu_thr_n", {n: thrH.length}) : "", hiH.length ? t("member.page_cpu_hi_n", {n: hiH.length}) : ""].filter(Boolean).join(" · "),
  ];
  const cpuTitle = t(cl.length > 1 ? "member.page_cpu_title_n" : "member.page_cpu_title_one", {n: cl.length});
  map.cpu = {
    id: "cpu",
    title: cpuTitle,
    help: t("member.page_cpu_help"),
    body: kpiOvHtml({
      stats: [
        {label: t("member.page_cpu_hosts_lbl"), val: esc(t("member.page_cnt_hosts", {n: cl.length}))},
        {label: t("member.page_cpu_avg_lbl"), val: avgPct != null ? `${f1(avgPct, 0)}<small>%</small>` : "—", sub: cl.length === 1 && cl[0].c.core ? cl[0].c.core : ""},
        {label: t("member.page_cpu_thr_lbl"), val: esc(t("member.page_cnt_hosts", {n: thrH.length})), cls: thrLvl, valCls: thrLvl},
        {label: t("member.page_cpu_high"), val: esc(t("member.page_cnt_hosts", {n: hiH.length})), cls: hiH.length ? "warn" : "", valCls: hiH.length ? "warn" : ""},
      ],
      viz: `<div class="kpop-viz-hd"><span>${esc(t("member.page_cpu_6h"))}</span><span>${esc(t(cpuSum ? "member.page_viz_env" : cl.length > 1 ? "member.page_viz_per_host" : "member.page_viz_one_host"))}</span></div>${cPopChart}`,
    }) + kpiSecHtml(t("member.page_cpu_sec"), cRanked.map(({h, c}) => {
      const details = c.tip.split("\n").slice(1);
      const extraNote = !c.quota && c.cpus ? t("member.page_cpu_nocg", {cpus: c.cpus}) : "";
      return kpiItemHtml({
        main: esc(h.label),
        val: esc(c.short),
        valCls: c.level || "",
        sub: [extraNote, ...details].filter(Boolean).map(esc).join(" · "),
        level: c.level || "",
      });
    }).join(""), cRanked.length),
  };
  return kpiCardHtml("cpu", esc(cpuTitle),
    big, cChart, cSub, kpiTipText(cpuNotes.join("\n")), worst ? `color:var(--${worst})` : "");
}

function kpiJobsCard(map) {
  const km = D.lite && D.lite_meta?.kpi_jobs ? D.lite_meta.kpi_jobs : null;
  const real = km ? null : D.jobs.filter(j => !j.dep_ref && !j.hold);
  const n = s => km ? (Number(km[s]) || 0) : real.filter(j => j.status === s).length;
  const total = km ? (Number(km.total) || 0) : real.length;
  if (!total) return "";
  const actL = D.lanes.filter(l => !l.done_lane), doneL = D.lanes.filter(l => l.done_lane);
  const jobsNotes = [
    t("member.page_jobs_note", {total, done: n("done"), run: n("running"), q: n("queued")}) + (n("failed") ? t("member.page_jobs_failed_sfx", {n: n("failed")}) : ""),
    t("member.page_jobs_lanes_note", {n: actL.length}) + (doneL.length ? t("member.page_jobs_done_lanes_note", {n: doneL.length, jobs: sum(doneL.map(l => laneCounts(l).total))}) : ""),
  ];
  const bar = segBar([["done", "var(--ok)"], ["running", "var(--accent)"], ["failed", "var(--bad)"]].map(([k, bg]) => ({w: n(k) / total * 100, bg})), {cls: "meter", tip: jobsNotes[0]});
  const laneRow = l => {
    const k = laneKind(l), lc = laneCounts(l);
    const lvl = k === "gone" || k === "returned" ? "bad" : k === "paused" || k === "holding" || k === "waiting" ? "warn" : "";
    return kpiItemHtml({
      main: esc(laneName(l, D.hosts)),
      val: `${lc.done} / ${lc.total}`,
      valCls: lvl,
      sub: esc(laneState(l)),
      level: lvl,
    });
  };
  const jobSecs = [];
  if (actL.length) jobSecs.push(kpiSecHtml(t("member.page_jobs_act_h"), actL.map(laneRow).join(""), actL.length));
  if (doneL.length) jobSecs.push(kpiSecHtml(t("member.page_jobs_done_h"), doneL.map(laneRow).join(""), doneL.length));
  const title = t("member.page_jobs_title", {n: actL.length || D.lanes.length}) + (actL.length && doneL.length ? t("member.page_jobs_title_done", {n: doneL.length}) : "");
  map.jobs = {
    id: "jobs",
    title,
    help: "",
    body: kpiOvHtml({
      stats: [
        {label: t("member.page_st_done"), val: `${n("done")}`, valCls: n("done") ? "ok" : "", sub: `${f1(n("done") / total * 100, 0)}%`},
        {label: t("member.page_jobs_run_s"), val: `${n("running")}`, valCls: n("running") ? "accent" : ""},
        {label: t("member.page_st_queued"), val: `${n("queued")}`},
        {label: t("member.page_st_failed"), val: `${n("failed")}`, cls: n("failed") ? "bad" : "", valCls: n("failed") ? "bad" : ""},
      ],
      viz: bar,
      foot: t("member.page_jobs_foot", {total, act: actL.length}) + (doneL.length ? t("member.page_jobs_foot_done", {n: doneL.length}) : ""),
    }) + jobSecs.join(""),
  };
  return kpiCardHtml("jobs", esc(title), `${n("done")}<small> / ${total} ${esc(t("member.page_st_done"))}</small>`, bar,
    `${esc(t("member.page_jobs_sub", {run: n("running"), q: n("queued")}))}${n("failed") ? ` · <span style="color:var(--bad)">${esc(t("member.page_jobs_failed_n", {n: n("failed")}))}</span>` : ""}`,
    kpiTipText(jobsNotes.join("\n")));
}

function kpiDiskCard(map) {
  const ms = D.hosts.flatMap(h => (h.mounts || []).map(m => ({label: m.label, avail: m.avail_gb, total: m.total_gb, used_pct: m.used_pct, min: m.min_gb != null ? m.min_gb : null, host: h}))), sd = D.storage || {};
  if (sd.total) ms.push({label: t("member.page_shared_drive"), avail: sd.free / GIB, total: sd.total / GIB, used_pct: 100 * (1 - sd.free / sd.total), min: sd.warn_gb ?? null, host: null});
  if (!ms.length) return "";
  ms.sort((a, b) => (a.avail - (a.min || 0)) - (b.avail - (b.min || 0)));
  const m = ms[0], low = m.min != null && m.avail < m.min;
  const lowCnt = ms.filter(x => x.min != null && x.avail < x.min).length;
  const diskNotes = [
    t("member.page_disk_note_cnt", {n: ms.length}) + (lowCnt ? t("member.page_disk_note_low", {n: lowCnt}) : ""),
    t("member.page_disk_note_tight", {name: (m.host ? m.host.label + " " : "") + m.label, free: f1(m.avail), tot: f1(m.total, 0)}) + (m.min != null ? t("member.page_disk_note_min", {min: f1(m.min, 0)}) : ""),
  ];
  map.disk = {
    id: "disk",
    title: t("member.page_disk_pop_title", {n: ms.length}),
    help: t("member.page_disk_help"),
    body: kpiOvHtml({
      stats: [
        {label: t("member.page_disk_tight_lbl"), val: `${f1(m.avail)}<small> GiB</small>`, cls: low ? "bad" : "", valCls: low ? "bad" : "", sub: `${m.host ? hostShort(m.host) + " " : ""}${m.label}`},
        {label: t("member.page_disk_mnt_lbl"), val: kpiCntVal(ms.length)},
        {label: t("member.page_disk_low_lbl"), val: kpiCntVal(lowCnt), cls: lowCnt ? "bad" : "", valCls: lowCnt ? "bad" : ""},
      ],
      foot: m.min != null ? t("member.page_disk_foot_min", {min: f1(m.min, 0), tot: f1(m.total, 0)}) : t("member.page_disk_foot", {tot: f1(m.total, 0)}),
    }) + kpiSecHtml(t("member.page_disk_sec"), ms.map(x => {
      const xLow = x.min != null && x.avail < x.min;
      return kpiItemHtml({
        main: esc(`${x.host ? x.host.label + " " : ""}${x.label}`),
        val: esc(t("member.page_disk_free_val", {free: f1(x.avail), tot: f1(x.total, 0)})),
        valCls: xLow ? "bad" : "",
        meter: segBar([{w: Math.min(100, x.used_pct || 0), bg: xLow ? "var(--bad)" : "var(--muted)"}], {
          cls: "meter",
          marks: x.min != null && x.total ? `<b style="left:${Math.max(0, Math.min(100, (1 - x.min / x.total) * 100))}%"></b>` : "",
        }),
        sub: [t("member.page_disk_used_pct", {pct: f1(x.used_pct, 0)}), x.min != null ? t("member.page_disk_line_sub", {min: f1(x.min, 0)}) + (xLow ? t("member.page_disk_below_sfx") : "") : ""].filter(Boolean).join(" · "),
        level: xLow ? "bad" : "",
      });
    }).join(""), ms.length),
  };
  return kpiCardHtml("disk", esc(t("member.page_disk_title")), `${f1(m.avail)}<small> GiB</small>`,
    segBar([{w: m.used_pct, bg: low ? "var(--bad)" : "var(--muted)"}], {cls: "meter", marks: m.min != null && m.total ? `<b style="left:${Math.max(0, Math.min(100, (1 - m.min / m.total) * 100))}%"></b>` : ""}),
    `${D.hosts.filter(h => !h.pool).length > 1 && m.host ? esc(hostShort(m.host)) + " " : ""}${esc(m.label)}${m.min != null ? esc(t("member.page_disk_line_short", {min: f1(m.min, 0)})) : ""}`,
    kpiTipText(diskNotes.join("\n")), low ? "color:var(--bad)" : "");
}

function kpis() {
  const out = [], map = {}, since = NOW - 6 * 3600;
  out.push(kpiDoneCard(map));
  // 2) GPU 与 3) 显存：≤ 3 卡逐卡显示，≥ 4 卡自动切换多机摘要模式（#259）；使用顶层唯一调色板 CC，同台主机三卡同色
  // 保留每张卡在所属主机 h.gpus 内的位置下标 _gi，修复非连续卡号下按物理编号索引错位取值的 Bug（#889）
  const gl = D.hosts.flatMap(h => h.ok ? (h.gpus || []).map((g, gi) => ({...g, _gi: gi, host: h})) : []);
  const hostColorIdx = new Map();
  gl.forEach((g, k) => { if (!hostColorIdx.has(g.host.id)) hostColorIdx.set(g.host.id, k); });
  if (gl.length) {
    const multi = D.hosts.filter(h => (h.gpus || []).length).length > 1;
    const gpuSum = gl.length >= 4;
    const gname = g => multi ? hostShort(g.host) + ((g.host.gpus || []).length > 1 ? "·" + g.index : "") : "GPU" + g.index;
    const dot = (k, txt) => `<span class="nw"><span class="cdot" style="background:${CC[k % CC.length]}"></span> ${txt}</span>`;
    const runN = D.lite && D.lite_meta?.kpi_jobs ? (Number(D.lite_meta.kpi_jobs.running) || 0) : D.jobs.filter(j => !j.dep_ref && j.status === "running" && !j.hold).length;
    const ctx = {multi, gpuSum, gname, dot, runN, since};
    out.push(kpiGpuCard(map, gl, ctx));
    out.push(kpiMemCard(map, gl, ctx));
  }
  for (const html of [kpiCpuCard(map, hostColorIdx, since), kpiJobsCard(map), kpiDiskCard(map), kpiUsageCard(map)]) {
    if (html) out.push(html);
  }
  KPI_MAP = map;
  return `<div class="kpis">${out.join("")}</div>`;
}

function placeKpiModal() {
  const bg = document.getElementById("kpi-modal");
  if (!bg || bg.hidden) return;
  const [vt, vh] = visualViewBand();
  const bandH = vh > vt ? Math.round(vh - vt) : (window.innerHeight || 0);
  bg.style.top = Math.round(vt) + "px";
  bg.style.height = bandH > 0 ? bandH + "px" : "";
  const box = bg.querySelector?.(".kpop");
  if (box) {
    if (innerWidth <= 760) {
      const maxH = bandH > 0 ? Math.min(bandH, Math.max(240, Math.round(bandH * 0.82))) : 0;
      box.style.maxHeight = maxH > 0 ? maxH + "px" : "82%";
    } else box.style.maxHeight = "100%";
  }
}
function syncKpiCardState() {
  for (const el of document.querySelectorAll?.(".kpi[data-kpi]") || []) {
    const on = el.dataset.kpi === KPI_OPEN;
    el.classList.toggle("on", on);
    el.setAttribute("aria-expanded", on ? "true" : "false");
  }
}
function setAppInert(on) {
  const app = document.getElementById("app");
  if (!app) return;
  app.inert = !!on;
  if (on) app.setAttribute("aria-hidden", "true");
  else app.removeAttribute("aria-hidden");
}
function bindKpiViewport(on) {
  if (on) {
    if (KPI_VP) return;
    const saved = {body: document.body?.style?.overflow ?? "", pWin: null, pHtml: "", pBody: "", vp: null, modal: null, onTouchMove: null};
    if (document.body?.style) document.body.style.overflow = "hidden";
    try {
      if (parent && parent !== window) {
        const pd = parent.document;
        if (pd?.documentElement?.style) { saved.pHtml = pd.documentElement.style.overflow ?? ""; pd.documentElement.style.overflow = "hidden"; }
        if (pd?.body?.style) { saved.pBody = pd.body.style.overflow ?? ""; pd.body.style.overflow = "hidden"; }
        saved.pWin = parent;
      }
    } catch (e) {}
    saved.vp = filterMenuViewportBind(null, true, () => { if (KPI_OPEN) placeKpiModal(); });
    const modal = document.getElementById("kpi-modal");
    if (modal?.addEventListener) {
      // 仅拦截遮罩空白与标题栏拖拽穿透，绝不阻断 .kpop-bd 及其子滚动容器（如日志终端）原生触摸滚动
      saved.onTouchMove = e => {
        if (e.cancelable && !e.target?.closest?.(".kpop-bd")) e.preventDefault();
      };
      modal.addEventListener("touchmove", saved.onTouchMove, {passive: false});
      saved.modal = modal;
    }
    KPI_VP = saved;
    return;
  }
  const s = KPI_VP;
  if (!s) return;
  KPI_VP = null;
  if (s.vp) filterMenuViewportBind(s.vp, false, () => {});
  if (s.modal && s.onTouchMove) s.modal.removeEventListener?.("touchmove", s.onTouchMove);
  if (document.body?.style) document.body.style.overflow = s.body;
  try {
    if (s.pWin) {
      const pd = s.pWin.document;
      if (pd?.documentElement?.style) pd.documentElement.style.overflow = s.pHtml;
      if (pd?.body?.style) pd.body.style.overflow = s.pBody;
    }
  } catch (e) {}
}
let PG_LT = null;
// 项目页统一构造任务日志终端图标按钮（运行中紧凑/详细视图、顶部告警项与任务明细表共用唯一实现，#1303）
function pageJobLogTailBtn(j, l = null, opts = {}) {
  if (!j) return "";
  const lane = l || (D.lanes || []).find(x => x.id === j.lane) || {};
  const host = lane.colab_pool || lane.host || j.host || "";
  const ltHost = logTailHostForJob({...lane, host, shared: lane.shared || (!host && lane.pool_id)}, hostOf(host), []);
  return logTailBtn({
    project: D.id || D.project,
    host: ltHost,
    jobs: lane.queue || lane.jobs || j.queue || "",
    job: j.id || j.name,
    attempt_id: j.attempt_id || "",
    root: lane.root || j.root || "",
    artifact_dir: j.artifact_dir || "",
  }, opts);
}
function pageAlertSuffix(a) {
  return [pageAlertLogTailBtn(a), ackNoWorkBtnHtml(D?.id || "", a)].filter(Boolean).join(" ");
}
let ACK_NW_ERR = "";
async function ackNoWorkClick(btn) {
  const pid = btn?.dataset?.pid || D?.id || "", key = btn?.dataset?.key || "";
  if (!pid || !key || btn.disabled) return;
  btn.disabled = true;
  ACK_NW_ERR = "";
  try {
    await ackNoWorkRequest(pid, key);
    if (Array.isArray(D?.alerts)) D.alerts = D.alerts.filter(a => !(a && a.key === key));
    invalidateSnapshotPoll();
    rerender();
    poll();
  } catch (e) {
    btn.disabled = false;
    ACK_NW_ERR = e?.message || String(e);
    rerender();
  }
}
// 项目页顶部告警项关联具体任务时附直达日志图标按钮（失败 / 无进度 / 日志静默 / 核验告警，#1303）
// 严格按 start_ts、attempt_id、laneId 与告警消息中的车道/重试目标消歧；候选不唯一时绝不盲选第一个。
function pageAlertLogTailBtn(a) {
  if (!a || typeof a !== "object") return "";
  if (a.job && (a.queue || a.jobs) && a.host) {
    return logTailBtn({
      project: a.project || D.id || D.project,
      host: a.host,
      jobs: a.jobs || a.queue,
      job: a.job,
      attempt_id: a.attempt_id || "",
      root: a.root || "",
      artifact_dir: a.artifact_dir || "",
    }, {cls: "al-lt"});
  }
  const key = String(a.key || "");
  const jobs = Array.isArray(D.jobs) ? D.jobs.filter(j => !j?.dep_ref) : [];
  if (!key || !jobs.length) return "";
  const lanes = Array.isArray(D.lanes) ? D.lanes : [];
  const laneById = id => lanes.find(x => x.id === id) || null;
  const msg = String(a.page ?? a.msg ?? "");
  const aAttempt = String(a.attempt_id || "").trim();
  const aLane = String(a.lane || "").trim();
  const aStart = a.start_ts != null && a.start_ts !== "" && Number.isFinite(Number(a.start_ts)) ? Math.trunc(Number(a.start_ts)) : null;

  const matchMsgLane = j => {
    if (!msg) return false;
    const ln = laneById(j.lane) || {id: j.lane, host: j.host, label: ""};
    const h = hostOf(ln.host || j.host);
    const whereFull = h?.label && ln.label ? `${h.label} ${ln.label}` : "";
    if (whereFull && msg.includes(`（${whereFull}）`)) return true;
    const dispName = laneName(ln, D.hosts);
    if (dispName && msg.includes(`（${dispName}）`)) return true;
    const qHost = ln.host || j.host || "";
    const qFile = ln.queue || ln.jobs || j.queue || "";
    if (qHost && qFile && msg.includes(`labmon queue retry ${qHost} ${qFile} `)) return true;
    return false;
  };

  const pickUnique = (jobId, {wantStatus = "", laneId = "", startTs = null} = {}) => {
    if (!jobId) return null;
    const effLane = laneId || aLane;
    const effStart = startTs != null ? startTs : aStart;
    let cands = jobs.filter(j => j.id === jobId && (!effLane || j.lane === effLane));
    if (wantStatus) cands = cands.filter(j => j.status === wantStatus);
    if (aAttempt) cands = cands.filter(j => String(j.attempt_id || "") === aAttempt);
    if (effStart != null) cands = cands.filter(j => j.start_ts != null && Math.trunc(Number(j.start_ts)) === effStart);
    if (cands.length === 1) return cands[0];
    if (cands.length <= 1) return null;
    const byMsg = cands.filter(matchMsgLane);
    return byMsg.length === 1 ? byMsg[0] : null;
  };

  let hit = null;
  if (key.startsWith("failed:")) {
    hit = pickUnique(key.slice(7), {wantStatus: "failed"});
  } else if (key.startsWith("noprogress:") || key.startsWith("log_silent:")) {
    const rest = key.slice(key.indexOf(":") + 1);
    const noTier = rest.replace(/:(?:1h|2h|4h|8h)$/, "");
    const mTs = noTier.match(/:(\d{9,})$/);
    if (mTs) {
      hit = pickUnique(noTier.slice(0, mTs.index), {wantStatus: "running", startTs: Number(mTs[1])});
    }
    if (!hit) {
      hit = pickUnique(noTier, {wantStatus: "running"});
    }
  } else if (key.startsWith("verify:")) {
    const projId = String(D.id || D.project || "");
    const prefix = projId ? `verify:${projId}:` : "";
    const tail = prefix && key.startsWith(prefix) ? key.slice(prefix.length) : key.split(":").slice(2).join(":");
    // 按已知车道 ID 前缀匹配，兼容含冒号的 lane.id（如 ephemeral:colab-t4-01 / pool:a100:q1）
    const laneHits = lanes
      .filter(ln => ln?.id && tail.startsWith(`${ln.id}:`))
      .sort((x, y) => y.id.length - x.id.length);
    for (const ln of laneHits) {
      const h = pickUnique(tail.slice(ln.id.length + 1), {laneId: ln.id});
      if (h) { hit = h; break; }
    }
    if (!hit && !laneHits.length) {
      const parts = key.split(":");
      if (parts.length === 4) hit = pickUnique(parts[3], {laneId: parts[2]});
    }
  }
  return hit ? pageJobLogTailBtn(hit, null, {cls: "al-lt"}) : "";
}
function openPageLogTail(q, triggerEl = null) {
  const n = logTailNorm(q);
  if (!n.project || !n.host || !n.jobs || !n.job) return;
  hideTip();
  logTailAbort(PG_LT);
  PG_LT = {q: n, loading: true, data: null, err: null, autoScroll: true, fetchedAt: null, reqId: (PG_LT?.reqId || 0) + 1, _ac: null};
  KPI_OPEN = "__logtail__";
  KPI_TRIGGER = triggerEl || document.activeElement;
  renderKpiModal(false);
  document.getElementById("kpi-modal-bd")?.focus?.({preventScroll: true});
  refreshPageLogTail();
}
async function refreshPageLogTail() {
  if (!PG_LT || KPI_OPEN !== "__logtail__") return;
  const st = PG_LT;
  await logTailRefresh(st, () => PG_LT === st, () => renderKpiModal(true), "../../");
}
function renderKpiModal(keepScroll = false) {
  const bg = document.getElementById("kpi-modal"), titleEl = document.getElementById("kpi-modal-t"),
    helpEl = document.getElementById("kpi-modal-help"), bd = document.getElementById("kpi-modal-bd");
  if (!bg || !titleEl || !bd) return;
  const isLt = KPI_OPEN === "__logtail__";
  const item = isLt
    ? (PG_LT ? {title: t("member.page_lt_title", {job: PG_LT.q.job}), help: t("member.page_lt_help"), body: logTailRenderBody(PG_LT)} : null)
    : (KPI_OPEN ? KPI_MAP[KPI_OPEN] : null);
  if (!item) { closeKpi(); return; }
  const prevTop = keepScroll ? bd.scrollTop : 0;
  const oldPre = keepScroll && isLt ? (bd.querySelector?.("#logtail-pre") || document.getElementById?.("logtail-pre")) : null;
  const prevPreTop = oldPre ? oldPre.scrollTop : null;
  bg.dataset.mode = isLt ? "logtail" : "kpi";
  titleEl.textContent = item.title;
  if (helpEl) {
    const helpText = item.help || "";
    if (helpEl.dataset.help !== helpText) {
      helpEl.dataset.help = helpText;
      helpEl.innerHTML = helpText ? `<button type="button" class="kpop-help" aria-label="${esc(t("member.page_stat_help_aria"))}" ${tip(helpText)}>?</button>` : "";
    }
  }
  bd.innerHTML = item.body;
  if (isLt && PG_LT?.data?.text) logTailFillPre(PG_LT.data.text, PG_LT.autoScroll !== false, bd, prevPreTop);
  bg.hidden = false;
  setAppInert(true);
  bindKpiViewport(true);
  placeKpiModal();
  bd.scrollTop = keepScroll ? prevTop : 0;
  syncKpiCardState();
}
function openKpi(id, triggerEl = null) {
  if (!KPI_MAP[id]) return;
  hideTip();
  if (KPI_OPEN === id) { closeKpi(); return; }
  logTailAbort(PG_LT);
  PG_LT = null;
  KPI_OPEN = id;
  KPI_TRIGGER = triggerEl || document.querySelector?.(`.kpi[data-kpi="${id}"]`) || document.activeElement;
  renderKpiModal(false);
  document.getElementById("kpi-modal-bd")?.focus?.({preventScroll: true});
  if ((id === "gpu" || id === "cpu") && D?.lite && LIVE) {
    RES_STATE.active = true;
    maybeLoadResources();
  }
}
function closeKpi() {
  hideTip();
  const prev = KPI_OPEN, trig = KPI_TRIGGER;
  KPI_OPEN = null;
  KPI_TRIGGER = null;
  logTailAbort(PG_LT);
  PG_LT = null;
  setAppInert(false);
  bindKpiViewport(false);
  const bg = document.getElementById("kpi-modal"), helpEl = document.getElementById("kpi-modal-help");
  if (helpEl) { helpEl.dataset.help = ""; helpEl.innerHTML = ""; }
  if (bg) { bg.hidden = true; bg.style.top = ""; bg.style.height = ""; }
  syncKpiCardState();
  const ret = (trig && trig.isConnected ? trig : null) || (prev ? document.querySelector?.(`.kpi[data-kpi="${prev}"]`) : null);
  ret?.focus?.({preventScroll: true});
}

/* ---------- 时间线（GPU 利用率、主机事件带、车道；可拖动、缩放） ---------- */
const GAP_S = 600;
let EV = {events: {}, occ: {}, colors: {}, person_colors: {}};   // 经 serve 打开时取 events.json：主机时间线事件（可选顶层 global_events 放项目级全局指令）、同机别的项目的占用、项目色与脱敏无碰撞人员色（本项目的存储在快照的 storage）
const evs = h => {
  const local = EV.events?.[h] || [], glob = EV.global_events;
  if (!glob || !glob.length) return local;
  if (!local.length) return glob;
  return [...local, ...glob].sort((a, b) => (a.t || 0) - (b.t || 0));
};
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
// 项目页两层缓存与跨刷新分道记忆（#1625）：
// 1) PG_DATA_CACHE（数据变化层）：仅在快照/事件/语言/视图模式变化时重建，平移与缩放直接命中；
// 2) PG_VP_CACHE（视口变化层）：缓存像素坐标、tlBuildRowLayout 聚合簇与裁剪结果，仅随 dataRev 或视口几何重算；
// 3) PG_TRACK_MEM：跨快照刷新记忆稳定任务键对应的视觉分道，供 tlPack 粘性复用。
const PG_TRACK_MEM = new Map();
const PG_CACHE_STATS = {dataRev: 0, vpRev: 0, dataHits: 0, vpHits: 0, sigChecks: 0};
let PG_DATA_CACHE = null;
let PG_VP_CACHE = {key: "", rows: new Map()};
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
  const ls = d?.lanes || [];
  let s = `${ls.length}`;
  for (let i = 0; i < ls.length; i++) {
    const l = ls[i];
    s += `|${l.id}:${l.host || ""}:${l.away || ""}:${l.paused || ""}:${l.waiting || ""}:${l.stuck || ""}:${l.dep || ""}:${l.alive ? 1 : 0}:${l.managed ? 1 : 0}:${l.unfinished || 0}`;
  }
  return s;
}
function ensurePgDataCache() {
  PG_CACHE_STATS.sigChecks++;
  const mode = typeof tlMode === "function" ? tlMode() : "lane";
  const lang = typeof langResolved === "function" ? langResolved() : "zh-CN";
  const evSig = pgEvSig(EV);
  const laneSig = pgLaneSig(D);
  const jLen = tlJobsOf(D).length, lLen = D?.lanes?.length || 0, aLen = D?.attempts?.length || 0;
  const tlHistVer = TL_FULL_HIST.ver;
  const spLen = D?.spans?.length || 0, spTail = spLen ? (D.spans[spLen - 1]?.[1] ?? 0) : 0;
  if (PG_DATA_CACHE && PG_DATA_CACHE.dRef === D && PG_DATA_CACHE.evRef === EV && PG_DATA_CACHE.now === NOW
      && PG_DATA_CACHE.mode === mode && PG_DATA_CACHE.lang === lang && pgEvSigSame(PG_DATA_CACHE.evSig, evSig)
      && PG_DATA_CACHE.laneSig === laneSig && PG_DATA_CACHE.tlHistVer === tlHistVer
      && PG_DATA_CACHE.jLen === jLen && PG_DATA_CACHE.lLen === lLen && PG_DATA_CACHE.aLen === aLen
      && PG_DATA_CACHE.spLen === spLen && PG_DATA_CACHE.spTail === spTail) {
    PG_CACHE_STATS.dataHits++;
    return PG_DATA_CACHE;
  }
  PG_CACHE_STATS.dataRev++;
  const hostById = new Map((D?.hosts || []).map(h => [h.id, h]));
  const edges = depEdges(D);
  const runEtaIdx = buildRunEtaIndex();
  PG_DATA_CACHE = {
    rev: PG_CACHE_STATS.dataRev,
    dRef: D, evRef: EV, now: NOW, mode, lang, evSig, laneSig, tlHistVer, jLen, lLen, aLen, spLen, spTail,
    hostById,
    edges,
    runEtaIdx,
    hostBands: new Map(),
    tasksByLaneHost: new Map(),
    packsByLaneHost: new Map(),
    gapsByLane: new Map(),
    gapPlans: new WeakMap(),
  };
  PG_VP_CACHE = {key: "", rows: new Map()};
  return PG_DATA_CACHE;
}
function ensurePgVpCache(c, dataRev) {
  const key = `${dataRev}|${c.t0}|${c.t1}|${c.vt0}|${c.vt1}|${c.L}|${c.PW}`;
  if (PG_VP_CACHE.key === key) {
    PG_CACHE_STATS.vpHits++;
    return PG_VP_CACHE;
  }
  PG_CACHE_STATS.vpRev++;
  PG_VP_CACHE = {key, rows: new Map()};
  return PG_VP_CACHE;
}
const tlGetCacheStats = () => ({...PG_CACHE_STATS});

// ① 主机事件区间纯数据函数（无 DOM/SVG、无全局 D/EV/NOW 耦合，#1625）：
// 还原掉线、临时主机空窗、暂停/恢复、drain、软/硬截止、借用归还合并与未采集区间，严格分离 deadline_soft 与硬停摆。
function buildHostEventBands({events, host = null, spans = [], now = 0, returningEta = null}) {
  const iv = [], ticks = [], E = Array.isArray(events) ? events : [];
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
  for (const a of Object.values(open)) emitOverride(a, now, true);
  // 借来的主机上要还时下的 drain：与约定归还区间重叠时合并为一条，避免标签叠字（#103）
  const hb = host?.borrow, who = hb?.holder || t("member.page_other_owner");
  const dls = iv.filter(x => x.borrow), meets = (a, b) => a.t0 <= b.t1 && b.t0 <= a.t1;
  for (const x of iv.filter(x => x.k === "drain")) {
    const ask = E.find(e => e.kind === "borrow" && e.act === "return" && e.t >= x.t0 - 5 && e.t <= x.t0 + 120);
    const auto = !ask && dls.find(d => x.t0 >= d.t0 - 5 && x.t0 <= d.t0 + AUTO_RET_S);
    if (!ask && !auto) continue;
    const isNow = !!ask?.now;
    const end = x.open && hb?.returning && returningEta != null ? Math.max(now, returningEta) : null;
    const retHead = auto ? t("member.page_ev_ret_auto", {at: ts(x.t0)}) : t(isNow ? "member.page_ev_ret_stop_ask" : "member.page_ev_ret_drain_ask", {at: ts(x.t0)});
    const retTail = end && end > now ? "\n" + t("member.page_ev_ret_eta", {at: ts(end)}) : x.open ? "" : "\n" + t(E.some(e => e.kind === "borrow_return" && e.t === x.t1) ? "member.page_ev_ret_done" : "member.page_ev_ret_end", {at: ts(x.t1)});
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
  return {iv, ticks};
}
function hostBands(hid, dcArg = null) {
  const dc = dcArg || ensurePgDataCache();
  let hit = dc.hostBands.get(hid);
  if (hit) return hit;
  const host = dc.hostById.get(hid) || null;
  const returningEta = host?.borrow?.returning
    ? Math.max(NOW, ...(D.lanes || []).filter(l => l.host === hid).flatMap(l => jobsOf(l.id))
      .filter(j => j.status === "running" && j.eta_ts).map(j => j.eta_ts))
    : null;
  hit = buildHostEventBands({events: evs(hid), host, spans: D.spans || [], now: NOW, returningEta});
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
    const raw = (bands.iv || []).filter(x => kindSet.has(x.k) && x.t0 < b && x.t1 > a)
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
      if (kind === "failed" && allJobs.some(x => x.id === nm && x.status === "failed")) add(nm);
      else if (kind === "missing" && !allJobs.some(x => x.id === nm)) add(nm);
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
function explainHistoricalGap({lane, a, b, hostBands: hb, histOutages = [], softLimits = [], eventsByHost = {}, eventHosts = [], failedAttempts = [], isEph = false, hostById = new Map()}) {
  const out = [], waits = new Map(), mine = e => e.root && e.root === lane.root && e.queue === lane.queue, lo = a - 120;
  const getE = id => eventsByHost[id] || [];
  const getH = id => hostById.get(id) || {id, label: id};
  for (const x of hb?.iv || []) if (x.t0 < b && x.t1 > a) out.push(x);
  for (const x of hb?.ticks || []) if (x.short && x.t >= a - 60 && x.t <= b) out.push(x);
  if (isEph && !out.some(x => x.k === "down" || x.k === "ephoff")) {
    const up = getE(lane.host).find(e => e.kind === "host_up" && e.t > a && e.t <= b + 60 && (e.same_inst === false || (e.same_inst == null && /(?:新实例上线|已注册)/.test(e.msg || ""))));
    if (up) out.push({k: "ephoff", p: 1.5, t: up.t, short: t("member.page_ev_ephoff"), text: t("member.page_gap_eph_up", {at: ts(up.t), msg: up.msg})});
  }
  if (lane.shared) {
    for (const x of histOutages) out.push(x);
    for (const x of softLimits) out.push(x);
    let qend = null;
    for (const hid of eventHosts) {
      for (const e of getE(hid)) {
        if (!mine(e) || e.t < lo) continue;
        if (e.kind === "qend" && e.t <= b) {
          if (!qend) qend = {t: e.t, hosts: new Set([hid])};
          else { qend.t = Math.min(qend.t, e.t); qend.hosts.add(hid); }
        } else if (e.kind === "wait") {
          const hit = waitHitsIn(e, lo, b);
          if (!hit) continue;
          const [cnt, latest, earliest] = hit;
          const why = clipWaitWhy(e.why), key = (e.name || "") + "\0" + why, prev = waits.get(key);
          if (prev) { prev.t = Math.max(prev.t, latest); prev.first = Math.min(prev.first, earliest); prev.n += cnt; prev.hosts.add(hid); }
          else waits.set(key, {t: latest, first: earliest, name: e.name || "", why, n: cnt, hosts: new Set([hid])});
        }
      }
    }
    if (qend) {
      const hs = [...qend.hosts].map(id => hostShort(getH(id)));
      out.push({p: 6, t: qend.t, short: t("member.page_gap_qend"), text: t("member.page_gap_qend_shared", {at: ts(qend.t), hosts: clipNames(hs, 3, t("member.page_unit_host"))})});
    }
    for (const w of waits.values()) {
      const hs = [...w.hosts].map(id => hostShort(getH(id)));
      const meta = [clipNames(hs, 3, t("member.page_unit_host")), w.n > 1 ? t("member.page_gap_wait_cnt", {n: w.n}) : ""].filter(Boolean).join(" · ");
      out.push({p: 5, t: w.t, first: w.first, short: t("member.page_gap_wait_short", {why: w.why}), text: t("member.page_gap_wait_text", {at: ts(w.t), name: w.name ? " " + w.name : "", why: w.why}) + (meta ? t("member.page_paren", {text: meta}) : "")});
    }
  } else {
    for (const e of getE(lane.host)) {
      if (!mine(e) || e.t < lo) continue;
      if (e.kind === "qend" && e.t <= b) out.push({p: 6, t: e.t, short: t("member.page_gap_qend"), text: t("member.page_gap_qend_one", {at: ts(e.t)})});
      else if (e.kind === "wait") {
        const hit = waitHitsIn(e, lo, b);
        if (!hit) continue;
        const [cnt, latest, earliest] = hit;
        const why = clipWaitWhy(e.why), key = (e.name || "") + "\0" + why, prev = waits.get(key);
        if (prev) { prev.t = Math.max(prev.t, latest); prev.first = Math.min(prev.first, earliest); prev.n += cnt; }
        else waits.set(key, {t: latest, first: earliest, name: e.name || "", why, n: cnt});
      }
    }
    for (const w of waits.values()) {
      out.push({p: 5, t: w.t, first: w.first, short: t("member.page_gap_wait_short", {why: w.why}), text: t("member.page_gap_wait_text", {at: ts(w.t), name: w.name ? " " + w.name : "", why: w.why}) + (w.n > 1 ? t("member.page_paren", {text: t("member.page_gap_wait_cnt", {n: w.n})}) : "")});
    }
  }
  const fa = (failedAttempts || []).filter(x => x.t1 > a && x.t0 < b);
  if (fa.length) out.push({p: 5.5, t: Math.max(...fa.map(x => x.t1 || 0)), short: t("member.page_gap_fail_short", {n: fa.length}), text: t("member.page_gap_fail_text", {n: fa.length, list: [...new Set(fa.map(x => x.name))].slice(0, 4).join(t("member.page_list_sep")) + (fa.length > 4 ? t("member.page_etc") : "")})});
  const seen = new Set();
  return out.sort((x, y) => (x.p - y.p) || ((y.t ?? y.t1 ?? 0) - (x.t ?? x.t1 ?? 0))).filter(x => !seen.has(x.text) && seen.add(x.text));
}
function explainLaneGap(input) {
  const hist = explainHistoricalGap(input);
  if (input.nowFlag) {
    const cur = explainCurrentWait(input.lane, input.a, input.b, input.hostBands, input.histOutages);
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
// 还原服务端 wait 桶聚合的紧凑秒偏移 dt（向后兼容旧 n 字段），精确计算落入 [lo, hi] 的 (次数, 最新时刻, 最早时刻)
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
  if (e.t < lo || e.t > hi) return null;
  return [Number.isFinite(e.n) && e.n > 1 ? e.n : 1, e.t, e.t];
}
// 车道上相邻两次运行之间超过 10 分钟的空档，找能解释它的事件；委托三层纯数据管线（#1613/#1625）
function gapWhy(l, a, b, hb, hbCache, opts, dcArg = null) {
  const dc = dcArg || ensurePgDataCache();
  let histOutages = [], softLimits = [], eventHosts = [];
  const eventsByHost = {};
  if (l.shared) {
    const outHosts = sharedOutageHosts(l);
    histOutages = sharedPoolOutages(outHosts, a, b, l, hbCache, dc);
    softLimits = sharedSoftLimits(outHosts, a, b, l, hbCache, dc);
    const evBase = sharedEventHosts(l);
    eventHosts = evBase.length ? evBase : Object.keys(EV.events || {}).filter(id => !isPoolId(id) && id !== DOMAIN_ID);
    for (const hid of eventHosts) eventsByHost[hid] = evs(hid);
  } else if (l.host) {
    eventsByHost[l.host] = evs(l.host);
  }
  return explainLaneGap({
    lane: l, a, b, nowFlag: !!opts?.now,
    hostBands: hb, histOutages, softLimits,
    eventsByHost, eventHosts,
    failedAttempts: rowAtt(l, l.host, "lane"),
    isEph: isEphLane(l), hostById: dc.hostById,
  });
}
function laneGaps(l, js, hb, dcArg = null) {
  const dc = dcArg || ensurePgDataCache();
  const cKey = `${l.id}\0${l.away || l.host || ""}`;
  let cached = dc.gapsByLane.get(cKey);
  if (cached) return cached;
  const run = [...js.filter(j => j.status !== "queued" && j.start_ts).map(j => [j.start_ts, j.status === "running" ? NOW : j.end_ts || NOW]),
    ...rowAtt(l, l.host, "lane").map(x => [x.t0, x.t1])].sort((x, y) => x[0] - y[0]);
  const gaps = [];
  let end = null;
  for (const [a, b] of run) {
    if (end != null && a - end > GAP_S) gaps.push([end, a]);
    end = Math.max(end ?? b, b);
  }
  // 还有排队任务、却没有在跑的：从上一个结束到现在也是空档（多半正在等）
  if (end != null && l.unfinished && !js.some(j => j.status === "running") && NOW - end > GAP_S) gaps.push([end, NOW, true]);
  const hbCache = l.shared && gaps.length ? new Map() : null;
  const out = gaps.map(([a, b, now]) => {
    const g = {a, b, now: !!now, why: gapWhy(l, a, b, hb, hbCache, {now: !!now}, dc)};
    dc.gapPlans.set(g, buildGapVisualPlan(g));
    return g;
  });
  // 往后的空档：worker 推演里排队任务要等别的任务跑完才轮到（after），从前一个预计结束（或现在）到它的预计开始
  let prev = Math.max(NOW, ...js.filter(j => j.status === "running" && j.eta_ts).map(j => j.eta_ts));
  for (const j of js.filter(j => j.status === "queued" && j.plan_start_ts).sort((a, b) => a.plan_start_ts - b.plan_start_ts)) {
    if (j.plan_start_ts - prev > GAP_S) {
      const g = {a: prev, b: j.plan_start_ts, future: true, why: [{p: 5, short: j.after ? afterShort(j.after) : t("member.page_gap_wait_res"),
        text: t("member.page_gap_turn_text", {at: ts(j.plan_start_ts), job: j.id, why: j.after ? t("member.page_gap_wait_after", {list: afterText(j.after, D.id)}) : t("member.page_gap_wait_host")})}]};
      dc.gapPlans.set(g, buildGapVisualPlan(g));
      out.push(g);
    }
    prev = Math.max(prev, j.eta_ts || j.plan_start_ts);
  }
  dc.gapsByLane.set(cKey, out);
  return out;
}
// worker 推演里“等谁跑完才轮到”（[[项目, 任务]]）：本项目的写任务名，别的项目写“项目 的 任务”；空档上的短标签别的项目写“让位 项目”
const afterShort = af => { const o = [...new Set(af.filter(([p]) => p !== D.id).map(([p]) => p))]; return o.length ? t("member.page_after_yield", {list: o.join(t("member.page_list_sep"))}) : t("member.page_after_wait", {list: af.map(x => x[1]).join(t("member.page_list_sep"))}); };
const bandRect = (k, x, y, w, h, a = "") => `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="2" ${k === "down" ? `fill="var(--bad)" fill-opacity=".8"` : k === "ephoff" ? `fill="var(--faint)" fill-opacity=".32" stroke="var(--faint)" stroke-opacity=".55"` : k === "nospan" ? `fill="var(--faint)" fill-opacity=".45"`
  : k === "ret" ? `fill="var(--accent)" fill-opacity=".12" stroke="var(--accent)" stroke-dasharray="3 2"` : k === "deadline_soft" ? `fill="var(--warn)" fill-opacity=".14" stroke="var(--warn)" stroke-opacity=".65" stroke-dasharray="3 2"` : `fill="url(#hatchw)" stroke="var(--warn)" stroke-opacity=".7"`} ${a}/>`;
const tickLine = (x, y, h, k = "") => `<line x1="${x}" x2="${x}" y1="${y}" y2="${y + h}" stroke="${k === "eph_down" ? "var(--bad)" : "var(--warn)"}" stroke-width="2"/>`;
// 失败的尝试：常常只跑几秒，长度看不出来，所以底边细红条之外再画一个红色圆标（挨在一起的几次合成一个，写次数）
const attemptMark = (x, y, n, a = "") => `<g ${a}><circle cx="${x}" cy="${y}" r="6" fill="var(--bad)" stroke="var(--card)" stroke-width="1.5"/>`
  + `<text x="${x}" y="${y + 3.5}" text-anchor="middle" style="font-size:${n > 9 ? 8 : 9.5}px;font-weight:700;fill:#fff;pointer-events:none">${n > 1 ? n : "!"}</text></g>`;
// 时间线下方图例的条目（tlShow 只列图上出现了的；样例用图上第一个组的颜色；第 4 项详述放入悬停）
function tlItems(c, occCol = "var(--faint)") {
  const sw = tlSw;
  return [
    ["done", t("member.page_st_done"), sw(jobBar("done", false, 0, 1, 22, 10, c))],
    ["running", t("member.page_st_running"), sw(jobBar("running", false, 0, 1, 22, 10, c, .45)), t("member.page_tl_leg_run")],
    ["queued", t("member.page_st_queued"), sw(jobBar("queued", false, 0, 1, 22, 10, c)), t("member.page_tl_leg_q")],
    ["hold", t("member.page_tl_leg_hold"), sw(jobBar("done", true, 0, 1, 22, 10, c))],
    ["failed", t("member.page_st_failed"), sw(jobBar("failed", false, 0, 1, 22, 10, "var(--bad)"))],
    ["killed", t("member.page_tl_leg_killed"), sw(jobBar("stopped", false, 0, 1, 22, 10, "var(--warn)"))],
    ["attempt", t("member.page_tl_leg_att"), sw(`<rect x="0" y="8" width="22" height="3" rx="1" fill="var(--bad)"/>` + attemptMark(11, 6, 1), 22), t("member.page_tl_leg_att_tip")],
    ["dep", t("member.page_tl_leg_dep"), sw(`<path d="M1 2H5V7H16V9" fill="none" stroke="var(--fg)" stroke-opacity=".4" stroke-dasharray="2 2"/><path d="M13 8L16 12L19 8Z" fill="var(--fg)" fill-opacity=".5"/>`),
      t("member.page_tl_leg_dep_tip")],
    ["gap", t("member.page_tl_leg_gap"), sw(`<line x1="0" x2="22" y1="6" y2="6" stroke="var(--faint)" stroke-dasharray="2 3"/>`), t("member.page_tl_leg_gap_tip")],
    ...occItems(occCol, t("member.page_tl_leg_oth")),
    ["util", t("member.page_tl_leg_util"), sw(`<path d="M0 11L5 4L10 6L15 2L22 7L22 12L0 12Z" fill="var(--accent)" fill-opacity=".13"/><path d="M0 11L5 4L10 6L15 2L22 7" fill="none" stroke="var(--accent)" stroke-opacity=".7"/>`),
      t("member.page_tl_leg_util_tip")],
    ["cpu", t("member.page_tl_leg_cpu"), sw(`<path d="M0 9L5 6L10 7L15 3L22 5" fill="none" stroke="var(--cpu)" stroke-width="1.5"/>`),
      t("member.page_tl_leg_cpu_tip")],
    ["down", t("member.page_tl_leg_down"), sw(bandRect("down", 0, 2, 22, 8))],
    ["ephoff", t("member.page_ev_ephoff"), sw(bandRect("ephoff", 0, 2, 22, 8)), t("member.page_tl_leg_ephoff_tip")],
    ["warn", t("member.page_tl_leg_warn"), sw(bandRect("warn", 0, 2, 22, 8)), t("member.page_tl_leg_warn_tip")],
    ["ret", t("member.page_ev_ret_drain"), sw(bandRect("ret", 0, 2, 22, 8)), t("member.page_tl_leg_ret_tip")],
    ["nospan", t("member.page_ev_nospan"), sw(bandRect("nospan", 0, 2, 22, 8)), t("member.page_tl_leg_nospan_tip")],
    ["restart", t("member.page_tl_leg_restart"), sw(tickLine(6, 0, 12), 12), t("member.page_tl_leg_restart_tip")],
    expiryLegend()];
}
function timelineCard() {
  return `<div class="card" style="margin-top:10px"><div class="row" style="flex-wrap:wrap"><span class="hd">${esc(t("member.page_tl_title"))}</span>${helpTip("p_tl")}<span class="sm mut" id="tllegend" data-own></span><span class="sp"></span>
    <span id="tlbar" data-own class="row" style="gap:6px"></span></div>
    <div id="tlbox" data-own style="margin-top:6px"></div><div id="tlkey" data-own class="tlkey"></div></div>`;
}
let TLH = {};      // 时间线主机表头折线的悬停采样数据（hostRow 填充，tlHostHover 读）
const OC_LAST = new Map(), OC_LK = new Map();     // 「别的项目」行拖动期间的分道锁（#247）：保留已见任务道号与最大道数，松手后按可见任务收紧
const occKey = x => `${x.p}\0${x.lane || ""}\0${x.n}\0${x.t0}\0${x.t1}`;
function ocPack(hid, visOc) {
  if (!TL.lk) {
    // 非拖动时按当前可见任务紧凑分道（#247：松手后收紧回可见道数），拖动锁期间走 OC_LK 防跳
    const n = visOc.length ? tlPack(visOc) : 1;
    OC_LAST.set(hid, {n, ks: new Map(visOc.map(x => [occKey(x), {k: x.k, t0: x.t0, t1: x.t1}]))});
    return tlRowLayout(n, OCC_OTHER_LAY);
  }
  let lk = OC_LK.get(hid);
  if (!lk) {
    const prev = OC_LAST.get(hid);
    lk = prev ? {n: prev.n, ks: new Map(prev.ks)} : {n: 1, ks: new Map()};
    OC_LK.set(hid, lk);
  }
  const taken = [...lk.ks.values()], fresh = [];
  for (const x of visOc) {
    const hit = lk.ks.get(occKey(x));
    if (hit) x.k = hit.k; else fresh.push(x);
  }
  fresh.sort((a, b) => (a.t0 - b.t0) || (a.t1 - b.t1) || String(a.n ?? "").localeCompare(String(b.n ?? "")));
  for (const x of fresh) {
    let k = 0;
    while (taken.some(a => a.k === k && a.t1 > x.t0 + 1 && x.t1 > a.t0 + 1)) k++;
    const rec = {k, t0: x.t0, t1: x.t1};
    x.k = k; lk.ks.set(occKey(x), rec); taken.push(rec);
  }
  lk.n = Math.max(lk.n, ...visOc.map(x => (x.k || 0) + 1));
  return tlRowLayout(lk.n, OCC_OTHER_LAY);
}
// 计算时间线当前可见的主机及车道列表（drawTimeline 与 redraw 校验 FMENU 有效性共用唯一实现，#1162）
function timelineShownHosts(t0, t1, {mode, showAll, foldDone}) {
  const win = (a, b) => a != null && b != null && b > t0 && a < t1;
  let hidden = 0;
  const hiddenDoneIds = new Set();
  const extra = [...new Set([
    ...D.lanes.filter(l => !l.pool).map(l => l.host),
    ...realJobsOf(D).map(j => j.host),
    ...(D.attempts || []).map(j => j.host),
  ].filter(id => id && !D.hosts.some(h => h.id === id)))].map(hostOf);
  // 算力池伪主机那一组只放共享清单（#581、#671）；「按主机」视图下伪主机只保留未认领排队任务，已认领任务按 x.host 展开到对应物理机行（#732）
  // 已关闭的临时实例按规格归组画（EPH_GRP，#674），不各占一行
  const allShown = [...D.hosts.filter(h => !ephemeralClosed(h) && (!h.pool || D.lanes.some(l => l.shared && l.host === h.id))), ...[...EPH_GRP.values()].map(g => g.host), ...extra].map(h => {
    const lanes = h.eph_spec ? [EPH_GRP.get(h.id).lane] : D.lanes.filter(l => l.host === h.id && !l.missing && (!h.pool || l.shared)), ran = (l, hid) => rowAtt(l, hid).some(x => win(x.t0, x.t1));
    const vis = [];
    for (const l of lanes) {
      if (mode === "host" && h.pool && splitByHost(l)) {
        const rj = rowJobs(l, h.id), ra = rowAtt(l, h.id);
        if (!rj.length && !ra.length) continue;
        const inWin = rj.some(j => j.status === "queued" || win(jobT0(j), barT1(j))) || ran(l, h.id);
        if (showAll) vis.push(l);
        else if (foldDone && l.done_lane) hiddenDoneIds.add(l.id);
        else if (tlLockFlag(`lane:${h.id}:${l.id}`, inWin)) vis.push(l);
        else hidden++;
        continue;
      }
      const inWin = l.unfinished || rowJobs(l, h.id).some(j => win(jobT0(j), barT1(j))) || ran(l, h.id);
      if (showAll) vis.push(l);
      else if (foldDone && l.done_lane) hiddenDoneIds.add(l.id);
      else if (tlLockFlag(`lane:${h.id}:${l.id}`, inWin)) vis.push(l);
      else hidden++;
    }
    // 清单已搬到别的主机、这台还在跑完手上那一格（#100），或「按主机」视图下物理机认领的共享清单任务（#732）：挂在这台物理机下面
    const left = D.lanes.filter(l => l.host !== h.id && (rowJobs(l, h.id).length || rowAtt(l, h.id).length));
    const away = [];
    for (const l of left) {
      const rj = rowJobs(l, h.id), hasRun = rj.some(j => j.status === "running");
      if (showAll) away.push(l);
      else if (foldDone && l.done_lane && !hasRun) hiddenDoneIds.add(l.id);
      else if (tlLockFlag(`away:${h.id}:${l.id}`, hasRun || rj.some(j => win(jobT0(j), barT1(j))) || ran(l, h.id))) away.push(l);
      else hidden++;
    }
    return [h, [...vis, ...away.map(l => ({...l, away: h.id}))]];
  }).filter(([, vis]) => vis.length);
  return {allShown, hidden, hiddenDoneIds};
}
function drawTimeline() {
  const box = document.getElementById("tlbox"); if (!D || !box?.clientWidth) return;     // 嵌在看板里又被隐藏了：再显示时看板会调它重画
  TLH = {};
  if (!TL.lk) OC_LK.clear();
  tlBind(box); tlFrame();
  const dc = ensurePgDataCache();
  const edges = dc.edges;
  DEPH.ch = depChain(DEPH.id, edges); box.classList.toggle("dh", !!DEPH.ch);     // 悬停着的那格的上下游：重画时照样高亮（laneRow、depLines 读 DEPH.ch）
  const depShow = LS.get("tldep", true);
  box.classList.toggle("nodep", !depShow);
  const B = tlBuf(), {t0, t1} = B, win = (a, b) => a != null && b != null && b > t0 && a < t1;     // B.bt0、B.bt1：这一帧画的范围（拖着平移时左右多画，#650）
  const hasShared = D.lanes.some(splitByHost), mode = tlMode();
  const showAll = LS.get("tlall", false), rows = [], used = new Set(), usedOcc = new Set();
  const foldDone = D.lanes.some(l => !l.done_lane && l.unfinished) || D.lanes.filter(l => l.done_lane).length > 6;   // 有未完成车道或已跑完超过 6 条时默认折起已跑完的无编号车道（#164）
  const {allShown, hidden, hiddenDoneIds} = timelineShownHosts(t0, t1, {mode, showAll, foldDone});
  // 主机数 ≥ 3 台时提供轻量主机筛选（3–5 台直接内联胶囊，≥ 6 台切自绘单选弹出面板，#259、#1162）
  const hostFilterOn = allShown.length >= 3;
  if (FMENU === "tlhost" && allShown.length <= 5) clearStaleFilterMenu();
  const hostRunning = ([, vis]) => vis.some(l => rowJobs(l, l.away || l.host).some(j => j.status === "running"));
  let hf = hostFilterOn ? LS.get("tlhost", "all") : "all";
  if (hf.startsWith("h:") && !allShown.some(([h]) => h.id === hf.slice(2))) hf = "all";
  const shown = !hostFilterOn || hf === "all" ? allShown
    : hf === "run" ? allShown.filter(hostRunning)
    : allShown.filter(([h]) => h.id === hf.slice(2));
  // 车道名右边用计划项配色的圆点标出这段时间里它跑的计划项：图上不止一个计划项时才画（只有一个时标题旁已列出）
  const gsOf = l => laneGroups(rowJobs(l, l.away || l.host).filter(j => win(jobT0(j), barT1(j))));
  const multi = tlLockFlag("multi", new Set(shown.flatMap(([, vis]) => vis.flatMap(gsOf))).size > 1);
  const pks = new Map(), runIdx = dc.runEtaIdx;
  // 每台主机一组：表头一行（主机名、利用率、事件），同机别的项目占了卡时一行，下面是这台的车道
  for (const [h, vis] of shown) {
    const hb = hostBands(h.id, dc), allOc = (EV.occ?.[h.id] || []).map(x => ({...x}));
    const visOc = allOc.filter(x => win(x.t0, occEnd(x, NOW)));     // 按当前窗口可见任务重排分道与行高（#247），拖动中由 tlLockFlag/tlLockRow 防跳动
    const ocHas = tlLockFlag(`occ:${h.id}`, visOc.length > 0), bufOc = B.k ? allOc.filter(x => occEnd(x, NOW) > B.bt0 && x.t0 < B.bt1) : visOc;     // 多画的那段里的也分道、画上
    const ev = tlLockFlag(`ev:${h.id}`, hb.iv.some(x => win(x.t0, x.t1)) || hb.ticks.some(x => x.t >= t0 && x.t <= t1));     // 看的这段有事件：表头底边加一条色带
    rows.push({key: `host:${h.id}`, h: ev ? 36 : 22, sep: true, draw: (y, hh, c) => hostRow(h, hb, ev, y, hh, c), lab: (y, hh, c) => hostLab(h, ev, y, hh, c)});
    if (ocHas) {
      for (const x of visOc) {
        if (ocOth(x)) {
          const pn = otherPersonName(x);
          usedOcc.add(pn ? `__person__:${pn}` : "__other__");
        } else if (x.p) {
          usedOcc.add(x.p);
        }
      }
      const ocLay = ocPack(h.id, bufOc);
      rows.push({key: `occ:${h.id}`, h: ocLay.h, draw: (y, hh, c) => othersRow(h, bufOc, ocLay, y, hh, c), lab: (y, hh, c) => othersLab(h, visOc, allOc, y, hh, c)});
    }
    vis.forEach(l => {
      const js = rowJobs(l, l.away || l.host, mode), pk = parPack(l, js, dc);
      pks.set(l, pk);
      rows.push({key: `lane:${l.away || l.host}:${l.id}`, h: pk.h,
        measure: (y, hh, c, visible) => laneMeasure(l, js, pk, y, hh, c, used, visible, dc),
        draw: (y, hh, c, layout) => laneRow(l, hb, y, hh, c, layout, runIdx, dc),
        lab: (y, hh, c) => laneLab(l, multi ? gsOf(l) : [], y, hh, c, pk, dc)});
    });
  }
  const hiddenDone = hiddenDoneIds.size;
  const hideMsg = [hiddenDone ? t("member.page_tl_hid_done", {n: hiddenDone}) : "", hidden ? t("member.page_tl_hid_idle", {n: hidden}) : ""].filter(Boolean).join(t("member.page_list_sep"));
  const hasDone = foldDone && D.lanes.some(l => l.done_lane);
  const emptyHf = hostFilterOn && !shown.length ? `<div class="sm mut" style="margin-top:4px">${t("member.page_tl_hf_empty", {link: `<span class="more" data-tlhf="all">${esc(t("member.page_tl_hf_show_all", {n: allShown.length}))}</span>`})}</div>` : "";
  const more = emptyHf + (hideMsg || showAll ? `<div class="sm mut" style="margin-top:2px"><span class="more" data-tlall="1">${esc(showAll ? t(hasDone ? "member.page_tl_fold_both" : "member.page_tl_fold_idle") : t("member.page_tl_show_more", {msg: hideMsg}))}</span></div>` : "");
  // 左栏要多宽（#108）：主机短名（入池主机留出角标宽、共享清单伪主机含池外提示）、车道名（从 x=18 起，右边留计划项圆点）都写得下；tlSvg 再按上限截
  const lw = Math.max(0, ...shown.flatMap(([h, vis]) => [textW(h.pool ? poolHeadText(h) : hostShort(h)) + (h.pool_label ? POOL_BADGE_W + 4 : 0) + 8,
    ...vis.map(l => {
      const two = pks.get(l).n > 1 && !!parTag(l);
      return 26 + 7 * Math.min(4, multi ? gsOf(l).length : 0) + Math.max(textW(laneLabel(l) + laneTail(l, two)), two ? textW(parTag(l)) * 0.85 : 0);
    })]));
  const pre = timelineControls({hasShared, mode, hostFilterOn, allShown, hostRunning, hf, depShow, edges});
  const hasAnyHistory = ((D.lite_meta?.jobs_total ?? D.jobs?.length) || 0) > 0 || (D.attempts?.length || 0) > 0 || (D.lanes?.length || 0) > 0;
  const emptyText = !rows.length
    ? (!hasAnyHistory && !(hostFilterOn && !shown.length) && !hideMsg ? t("member.page_tl_empty_none") : t("common.tl_empty_window"))
    : "";
  const firstOccKey = [...usedOcc].find(k => k !== "__other__");
  const firstOccCol = !firstOccKey ? "var(--faint)"
    : firstOccKey.startsWith("__person__:") ? personColor(firstOccKey.slice("__person__:".length))
    : (EV.colors?.[firstOccKey] || "var(--faint)");
  tlShow(box, rows, {markers: D.markers, more, emptyText, under: (c, band) => depLines(c, band, edges), lw, pre, items: () => tlItems(gcolor([...used][0]), firstOccCol)});
  if (FMENU === "tlhost") placeOpenFilterMenu();
  const lg = document.getElementById("tllegend");
  if (lg) {
    const grpParts = D.groups.filter(g => used.has(g.id)).map(g => `<span class="nw"><span class="dot" style="background:${g.color}"></span> ${esc(g.label)}</span>`);
    const occParts = [...usedOcc].map(k => {
      if (k === "__other__") return `<span class="nw tl-oth-leg">${tlSw(jobBar("done", false, 0, 1, 22, 10, "var(--muted)", 0, "", true))} ${esc(t("member.page_tl_other_occ"))}</span>`;
      if (k.startsWith("__person__:")) {
        const nm = k.slice("__person__:".length);
        return `<span class="nw tl-person-leg"><span class="dot" style="background:${personColor(nm)}"></span> ${esc(nm)}</span>`;
      }
      return `<span class="nw"><span class="dot" style="background:${EV.colors?.[k] || "var(--faint)"}"></span> ${esc(k)}</span>`;
    });
    const h = [...grpParts, ...occParts].join(" &nbsp;");
    if (lg._tlh !== h) lg.innerHTML = lg._tlh = h;
  }   // 只列这段时间图上有的；拖着时每帧都调，没变不写
  ensureEvents();
  ensureTlFullHist();
}
function timelineControls({hasShared, mode, hostFilterOn, allShown, hostRunning, hf, depShow, edges}) {
  let pre = "";
  if (hasShared) {
    pre += `<div class="seg" role="group" aria-label="${esc(t("member.page_tl_view_aria"))}">`
      + `<button data-tlmode="lane" class="${mode === "lane" ? "on" : ""}" ${tip(t("member.page_tl_mode_lane_tip"))}>${esc(t("member.page_tl_mode_lane"))}</button>`
      + `<button data-tlmode="host" class="${mode === "host" ? "on" : ""}" ${tip(t("member.page_tl_mode_host_tip"))}>${esc(t("member.page_tl_mode_host"))}</button>`
      + `</div>`;
  }
  if (hostFilterOn) {
    const runN = allShown.filter(hostRunning).length;
    if (allShown.length <= 5) {
      pre += `<div class="gfilt tl-hfilt" role="group" aria-label="${esc(t("member.page_tl_hf_aria"))}">`
        + `<button type="button" data-tlhf="all" class="${hf === "all" ? "on" : ""}" aria-pressed="${hf === "all"}">${esc(t("member.page_tl_hf_all", {n: allShown.length}))}</button>`
        + `<button type="button" data-tlhf="run" class="${hf === "run" ? "on" : ""}" aria-pressed="${hf === "run"}">${esc(t("member.page_tl_hf_run", {n: runN}))}</button>`
        + allShown.map(([h]) => {
            const v = `h:${h.id}`;
            return `<button type="button" data-tlhf="${esc(v)}" class="${hf === v ? "on" : ""}" aria-pressed="${hf === v}">${esc(hostShort(h))}</button>`;
          }).join("")
        + `</div>`;
    } else {
      const hOpts = [
        {value: "all", label: t("member.page_tl_hf_all_hosts", {n: allShown.length}), display: t("member.page_tl_hf_all", {n: allShown.length})},
        {value: "run", label: t("member.page_tl_hf_run", {n: runN}), display: t("member.page_tl_hf_run", {n: runN})},
        ...allShown.map(([h]) => ({value: `h:${h.id}`, label: hostShort(h), search: `${h.id} ${hostShort(h)} ${h.label || ""}`})),
      ];
      pre += filterMenu({
        key: "tlhost",
        prefix: t("member.page_tl_hf_pfx"),
        allLabel: t("member.page_tl_hf_all", {n: allShown.length}),
        value: hf,
        active: hf !== "all",
        options: hOpts,
        open: FMENU === "tlhost",
        ariaLabel: t("member.page_tl_hf_aria"),
        searchPlaceholder: t("member.page_tl_hf_search"),
      });
    }
  }
  if (edges.length) pre += `<button class="btn${depShow ? " on" : ""}" data-tldep aria-pressed="${depShow}" ${tip(t(depShow ? "member.page_tl_dep_on_tip" : "member.page_tl_dep_off_tip"))}>${esc(t("member.page_tl_dep_btn"))}</button>`;
  return pre;
}
// 依赖连线（#111）：任务写了 after= / afterany=（worker 推演的 deps）、等的是本项目图上画出来的任务时连线；等别的项目的、等的不在图上的只写在悬停里，
// 早于依赖结束就开始的不连（改成依赖之前起的占位任务，自己在等）。条的位置、行号 r 与行的上下沿 yt、yb 是 laneMeasure 记进 c.pos 的。
// 平时只画关键的（类 k）：同一行的不画（车道里清单顺序已说明先后；并行清单等依赖的行同样占窗口里的一格），能经别的依赖或车道顺序推出来的（传递边）不画；
// 悬停一格（触屏点一下，depHover）时它的整条上下游（depChain）上的条与线高亮（类 on，#tlbox 加 dh），链上在依赖里也是传递边的（类 t）仍不画。
// 线压在条下面（tlSvg 的 under），直角折线：从结束处往右一点竖到等它的那格靠这边的行缝，沿行缝横走，从那格开头的上沿（或下沿）进去；
// 同一格的几条依赖共用最后那根竖干、自然成束
const DEPH = {id: null, ch: null, pos: null, edges: null};      // 高亮的是哪一格、它的上下游，以及当前时间线的块/折线几何（depLines 填，depAvoid 读）
const JTAP = {id: null, t: 0};          // 触屏点任务条：第一次高亮，再点才跳到任务明细（tapTwice）
const depEdges = (d = D) => realJobsOf(d).flatMap(j => (j.deps || []).filter(([p]) => p === d.id).map(([, n]) => [n, j.id]));
const depNext = es => { const m = new Map(); for (const [a, b] of es) (m.get(a) || m.set(a, []).get(a)).push(b); return m; };
// 一格的整条上下游（只沿依赖，车道顺序不算）：它自己、祖先与子孙；没有上下游的给 null（不淡出别的）
function depChain(id, edges) {
  if (!id) return null;
  const es = edges || depEdges(), out = new Set([id]);
  for (const g of [depNext(es.map(([a, b]) => [b, a])), depNext(es)]) {
    const st = [id];
    while (st.length) for (const x of g.get(st.pop()) || []) if (!out.has(x)) { out.add(x); st.push(x); }
  }
  return out.size > 1 ? out : null;
}
const depOn = (ch, a, b, t) => !!ch && !t && ch.has(a) && ch.has(b);
// 去掉 a→b 这一条以后，a 沿 g 还走得到 b 吗（传递边）
function depVia(g, a, b) {
  const st = (g.get(a) || []).filter(x => x !== b), seen = new Set(st);
  while (st.length) { const x = st.pop(); if (x === b) return true; for (const y of g.get(x) || []) if (!seen.has(y)) { seen.add(y); st.push(y); } }
  return false;
}
// 一条依赖折线的顶点与末端方向（depRoute 画线与 depAvoid 避让共用）。mid：同一子轨、中间隔着别的格（#1624）
function depPts(A, B, mid) {
  const sameTrack = A.r === B.r && (A.track ?? 0) === (B.track ?? 0);
  if (sameTrack && !mid) return {pts: [[A.x1, A.y], [B.x0, B.y]], right: true};     // 同一子轨紧挨着：直连，箭头朝右
  const up = sameTrack || B.y < A.y, sx = A.x1 + 3;
  const rawEx = Math.min(B.x0 + 4, (B.x0 + B.x1) / 2);
  const ex = (A.cluster || B.cluster) && B.x0 < A.x1 ? rawEx : Math.max(sx, rawEx);
  // 缝隙中心：子轨之间最小净空为 TL_BAR_GAP(3px)，箭头高 3px 精准停在目标子轨/簇矩形边缘，不被条本体遮挡或穿入邻轨
  const cy = sameTrack ? A.yb + 1.5 : up ? B.yb + 1.5 : B.yt - 1.5;
  const ey = up ? B.yb : B.yt;
  return {pts: [[A.x1, A.y], [sx, A.y], [sx, cy], [ex, cy], [ex, ey]], up};
}
// 一条线怎么走：[折线, 箭头]
function depRoute(A, B, g) {
  if (g.right) return [`M${A.x1},${A.y}H${B.x0}`, `M${B.x0 - 4},${B.y - 3}L${B.x0},${B.y}L${B.x0 - 4},${B.y + 3}Z`];
  const [, [sx], , [ex, cy], [, ey]] = g.pts, k = g.up ? 3 : -3;
  return [`M${A.x1},${A.y}H${sx}V${cy}H${ex}V${ey}`, `M${ex - 2.5},${ey + k}L${ex},${ey}L${ex + 2.5},${ey + k}Z`];
}
function depLines(c, band, edges) {
  const P = c.pos || {}, key = new Set();
  DEPH.pos = P; DEPH.edges = [];
  const E = edges.filter(([a, b]) => P[a] && P[b]
    && !(P[a].cluster && P[b].cluster && P[a].barKey === P[b].barKey)
    && (P[b].rawX0 ?? P[b].x0) >= (P[a].rawX1 ?? P[a].x1) - 2
    && !key.has(a + "\n" + b) && key.add(a + "\n" + b));
  if (!E.length) return "";
  if (E.some(([a, b]) => P[a].vis && P[b].vis)) c.seen.add("dep");
  const rows = {};
  for (const [id, p] of Object.entries(P)) {
    const rk = `${p.r}\0${p.track ?? 0}`;
    (rows[rk] ||= []).push([p.x0, id]);
  }
  const lane = Object.values(rows).flatMap(xs => xs.sort((u, v) => u[0] - v[0]).slice(1).map((x, i) => [xs[i][1], x[1]]));     // 车道顺序：同一子轨相邻的两格
  const gE = depNext(E), gEL = depNext([...E, ...lane]);
  let s = "";
  for (const [a, b] of E) {
    const A = P[a], B = P[b];
    const sameTrack = A.r === B.r && (A.track ?? 0) === (B.track ?? 0);
    const rk = `${A.r}\0${A.track ?? 0}`;
    const mid = sameTrack && rows[rk].some(([x, id]) => id !== a && id !== b && P[id].barKey !== A.barKey && P[id].barKey !== B.barKey && x > A.x0 + 1e-3 && x < B.x0 - 1e-3);      // 同一子轨、中间隔着别的格：走这一子轨下沿缝隙
    const route = depPts(A, B, mid);
    // 折线从 A 中心高度出发，箭头停在 B 边缘。两端中心、行缝及箭头都在带外同侧才跳过。
    if (band && ((B.y < band[0] && route.pts.every(([, y]) => y + 4 < band[0]))
      || (B.y > band[1] && route.pts.every(([, y]) => y - 4 > band[1])))) continue;
    const t = depVia(gE, a, b), k = !sameTrack && !depVia(gEL, a, b);
    const [d, ar] = depRoute(A, B, route);
    DEPH.edges.push({a, b, t, pts: route.pts});
    s += `<g class="dl${k ? " k" : ""}${t ? " t" : ""}${depOn(DEPH.ch, a, b, t) ? " on" : ""}" data-a="${esc(a)}" data-b="${esc(b)}"><path d="${d}"/><path class="ar" d="${ar}"/></g>`;
  }
  return `<g style="pointer-events:none">${s}</g>`;     // 裁剪与平移由 tlSvg 的 un 层统一套
}
// 悬停时间线有依赖链的任务条时，返回高亮折线段与关联任务块的视口矩形供 placeTip 避让
function depAvoid(e, el) {
  const jg = el?.closest?.("#tlbox [data-j]");
  if (!jg || !DEPH.pos) return null;
  const id = jg.dataset.j, ch = DEPH.id === id ? DEPH.ch : depChain(id);
  if (!ch) return null;
  const r = document.querySelector("#tlbox svg")?.getBoundingClientRect?.();
  if (!r) return null;
  const ox = r.left + (TL.dx || 0), oy = r.top, out = [];
  for (const cid of ch) {
    const p = DEPH.pos[cid];
    if (p) out.push({x0: ox + p.x0 - 2, y0: oy + p.yt, x1: ox + p.x1 + 2, y1: oy + p.yb, w: cid === id ? 1 : 1.5});
  }
  for (const ed of DEPH.edges || []) {
    if (!depOn(ch, ed.a, ed.b, ed.t)) continue;
    for (let i = 1; i < ed.pts.length; i++) {
      const [x0, y0] = ed.pts[i - 1], [x1, y1] = ed.pts[i];
      out.push({x0: ox + Math.min(x0, x1) - 5, y0: oy + Math.min(y0, y1) - 5, x1: ox + Math.max(x0, x1) + 5, y1: oy + Math.max(y0, y1) + 5, w: 2});
    }
  }
  return out;
}
// 悬停（触屏点一下）一格：只换类名，不整张重画；离开任务条给 null
function depHover(id) {
  if (id === DEPH.id) return;
  DEPH.id = id; DEPH.ch = depChain(id);
  const box = document.getElementById("tlbox"), ch = DEPH.ch; if (!box) return;
  box.classList.toggle("dh", !!ch);
  box.querySelectorAll("[data-j]").forEach(g => g.classList.toggle("on", !!ch?.has(g.dataset.j)));
  box.querySelectorAll(".dl").forEach(g => g.classList.toggle("on", depOn(ch, g.dataset.a, g.dataset.b, g.classList.contains("t"))));
}
// 主机表头折线的采样拼接（GPU 与 CPU 共用，#208）：24 小时内取逐次采样，更早或长窗口取每小时平均，按最大间隔分段
function hostSeries(hs, hourly, valFn, c, long) {
  const first = hs.length ? hs[0].t : Infinity;
  const hr = (hourly || []).filter(p => long || p[0] + 3600 <= first).map(p => [p[0] + 1800, p[1], 5400]);
  const pts = [...hr, ...(long ? [] : hs.map(p => [p.t, valFn(p), histStep() * 3.5]))]
    .filter(p => p[0] >= c.t0 - 3600 && p[0] <= c.t1 + 3600 && p[1] != null)
    .map(p => [p[0], Math.min(100, Math.max(0, p[1])), p[2]]);
  const segs = []; let cur = [];
  pts.forEach((p, i) => { if (i && p[0] - pts[i - 1][0] > Math.max(p[2], pts[i - 1][2])) { segs.push(cur); cur = []; } cur.push(p); });
  segs.push(cur);
  return {pts, segs: segs.filter(x => x.length > 1)};
}
function tlHostHover(rect, e) {
  const info = TLH[rect.dataset.thost], g = TL.g, box = document.getElementById("tlbox");
  if (!info || !g || !box) return null;
  const br = box.getBoundingClientRect(), at = tlAt(box, Math.min(br.left + g.L + g.PW, Math.max(br.left + g.L, e.clientX)));
  // 按样本自身的有效间隔（p[2]/2：逐次采样约 1.75×interval，每小时平均 45 分钟）匹配最近点，不随视窗跨度放宽，避免填充采集中断空白区
  const near = pts => { let b = null; for (const p of pts) if (!b || Math.abs(p[0] - at) < Math.abs(b[0] - at)) b = p; return b && Math.abs(b[0] - at) <= b[2] / 2 ? b : null; };
  const gp = near(info.gpuPts), cp = near(info.cpuPts), cv = cpuView(info.host);
  const lines = [`${info.host.label}${info.host.pool_label ? t("member.page_tl_host_pool", {pool: info.host.pool_label}) : ""} · ${ts(at)}`];
  if (gp) lines.push(t("member.page_tl_host_gpu", {pct: f1(gp[1], 0), span: t(info.long ? "member.page_tl_hourly" : "member.page_recent_10m_avg")}));
  if (cp) lines.push(t("member.page_tl_host_cpu", {pct: f1(cp[1], 0), span: info.long ? t("member.page_paren", {text: t("member.page_tl_hourly")}) : ""}));
  if (!gp && !cp) lines.push(t("member.page_tl_host_none"));
  if (cv.has) lines.push(t("member.page_tl_host_cpu_now", {short: cv.short}) + (cv.thrStr ? " · " + cv.thrStr : ""));
  return lines.join("\n");
}
// 主机表头一行（上面有分隔线，这台的车道缩进挂在下面）：主机短名；整机 GPU 利用率画成浅蓝底，同轴叠加青绿色 CPU 占用折线（0–100%，#208）；
// ev 时底边一条事件色带（连不上、drain、暂停、续租截止、没在采集），竖线是换容器、续租与作废重排
const hostLong = c => c.vt1 - c.vt0 > 36 * 3600;     // 看的区间超过一天半：逐次采样换每小时平均（按看得见的窗口算，拖着平移多画的那段不改它）
// 主机表头的行名（左栏，不随平移动）
function hostLab(host, ev, y, h, c) {
  const long = hostLong(c), ub = y + (ev ? h - 15 : h - 2), cv = cpuView(host), cy = y + (ub - y) / 2, bw = host.pool_label ? POOL_BADGE_W + 4 : 0;
  const htxt = fit(host.pool ? poolHeadText(host) : hostShort(host), Math.max(24, c.L - 6 - bw));
  const bx = Math.min(c.L - 4 - POOL_BADGE_W, textW(htxt) + 4);
  if (host.eph_spec) return `<text class="lab" x="0" y="${cy + 5}" style="font-weight:600;fill:var(--muted)" ${tip(t("member.page_tl_eph_tip", {host: host.label}) + "\n"
    + host.members.map(m => `${m.label || m.id}${t("member.page_colon")}${hostState(m, NOW).detail || hostState(m, NOW).label}${m.instance_id ? t("member.page_tl_inst_id", {id: m.instance_id}) : ""}`).join("\n"))}>${esc(htxt)}</text>`;
  if (host.pool) {
    const W = sharedWhat(host.id), cl = sharedClaimers(host);
    const clLines = cl.map(x => {
      const st = [x.running ? t("member.page_tl_cl_run", {n: x.running}) : "", x.done ? t("member.page_tl_cl_done", {n: x.done}) : "", x.failed ? t("member.page_tl_cl_fail", {n: x.failed}) : ""].filter(Boolean).join(" · ") || t("member.page_tl_cl_att");
      return `  ${hostShort(x.host)}${x.tag}${t("member.page_colon")}${st}`;
    });
    const pt = tlMode() === "host"
      ? t("member.page_tl_pool_wait_tip", {host: host.label, name: W.name})
      : t("member.page_tl_pool_tip", {host: host.label, name: W.name, who: W.who})
        + "\n" + (clLines.length ? t("member.page_tl_pool_claimers", {n: clLines.length}) + "\n" + clLines.join("\n") : t("member.page_tl_pool_no_claim"))
        + "\n" + t("member.page_tl_pool_switch_tip");
    return `<text class="lab" x="0" y="${cy + 5}" style="font-weight:600" ${tip(pt)}>${esc(htxt)}</text>`;
  }
  return `<text class="lab" x="0" y="${cy + 5}" style="font-weight:600" ${tip(`${host.label}`
    + (host.pool_label ? "\n" + poolBadgeTip(host) : "")
    + (host.borrow ? "\n" + borrowText(host.borrow, NOW, (host.gpus || []).length || 1) : "")
    + "\n" + t("member.page_tl_host_gpu_tip", {hourly: long ? t("member.page_tl_hourly_sfx") : ""})
    + "\n" + t("member.page_tl_host_cpu_tip")
    + (cv.has ? "\n" + t("member.page_tl_host_cpu_now", {short: cv.short}) + (cv.thrStr ? " · " + cv.thrStr : "") : "")
    + (ev ? "\n" + t("member.page_tl_host_ev_tip") : ""))}>${esc(htxt)}</text>`
    + poolBadgeSvg(host, {x: bx, y: cy + 0.5});
}
function hostRow(host, hb, ev, y, h, c) {
  // 逐次采样只留 24 小时：更早的、或看的区间超过一天半时用每小时平均（保留 30 天）
  const H = HIST(host.id), long = hostLong(c);
  const gpuS = hostSeries(H.filter(p => p.busy), resUtilHourly(host.id), p => avg(p.busy), c, long);
  const cpuS = hostSeries(H.filter(p => p.cpu_pct != null), resCpuHourly(host.id), p => p.cpu_pct, c, long);
  const ub = y + (ev ? h - 15 : h - 2), Y = v => ub - (ub - y - 3) * v / 100;     // 利用率的底边与高度（GPU 与 CPU 同轴 0–100%；ev 时底边事件带下方留 4px 呼吸间距，#247）
  let s = "";
  for (const sg of gpuS.segs) {
    const l = sg.map((p, i) => (i ? "L" : "M") + c.X(p[0]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join("");
    if (c.vwin(sg[0][0], sg[sg.length - 1][0])) c.seen.add("util");
    s += `<path d="${l}L${c.X(sg[sg.length - 1][0])},${ub}L${c.X(sg[0][0])},${ub}Z" fill="var(--accent)" fill-opacity=".13"/><path d="${l}" fill="none" stroke="var(--accent)" stroke-width="1" stroke-opacity=".7"/>`;
  }
  for (const sg of cpuS.segs) {
    const l = sg.map((p, i) => (i ? "L" : "M") + c.X(p[0]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join("");
    if (c.vwin(sg[0][0], sg[sg.length - 1][0])) c.seen.add("cpu");
    s += `<path d="${l}" fill="none" stroke="var(--cpu)" stroke-width="1.25" stroke-opacity=".9"/>`;
  }
  if (gpuS.pts.length || cpuS.pts.length) {
    TLH[host.id] = {host, gpuPts: gpuS.pts, cpuPts: cpuS.pts, long};
    s += `<rect class="tl-h" data-thost="${esc(host.id)}" x="${c.L}" y="${y}" width="${c.PW}" height="${Math.max(4, ub - y)}" fill="transparent"/>`;
  }
  // 底边色带按起点排；标签只写到后面那条能写标签的带的起点，起点被前一个标签盖住的不写（悬停照旧），重叠的带不叠字（#103）
  const bs = ev ? hb.iv.filter(x => c.win(x.t0, x.t1)).map(x => ({x, xa: c.cl(x.t0), w: Math.max(2, c.cl(x.t1) - c.cl(x.t0))})).sort((a, b) => a.xa - b.xa) : [];
  let free = -Infinity;
  bs.forEach(({x, xa, w}, i) => {
    if (c.vwin(x.t0, x.t1)) c.seen.add(["down", "nospan", "ret", "ephoff"].includes(x.k) ? x.k : "warn");
    s += bandRect(x.k, xa, y + h - 13, w, 8, tip(x.text));
    const room = Math.min(w, (bs.slice(i + 1).find(b => b.xa > xa + 40)?.xa ?? Infinity) - xa);     // 挨得很近的后一条本来也写不下标签
    if (room <= 40 || xa < free) return;
    const lbl = fit(x.short, room - 8);
    free = xa + 4 + textW(lbl) + 4;
    s += `<text x="${xa + 4}" y="${y + h - 6}" style="font-size:9.5px;pointer-events:none;fill:${x.k === "down" ? "#fff" : "var(--fg)"}">${esc(lbl)}</text>`;
  });
  const th = ev ? h - 4 : h;
  for (const x of hb.ticks) {
    if (x.t < c.t0 || x.t > c.t1) continue;
    if (x.t >= c.vt0 && x.t <= c.vt1) c.seen.add("restart");
    s += tickLine(c.X(x.t), y, th, x.k) + `<rect x="${c.X(x.t) - 4}" y="${y}" width="8" height="${th}" fill="transparent" ${tip(x.text)}/>`;
  }
  s += expiryLine(host, y, h, c, NOW);
  return s;
}
// 同机别的项目的占用情况（工作台 occupancy：已跑的、在跑的、worker 推演的排队，含 GPU 与纯 CPU 任务，#244），重叠的分道；本项目的车道空着时看这一行就知道资源被谁占着
const ocOth = x => !!(x.other || !x.p);
// 行名：悬停列出看得见的窗口里有哪些项目（一个都没有时列全部）
function othersLab(host, vis, all, y, h, c) {
  const who = [...new Set((vis.length ? vis : all).map(x => ocOth(x) ? otherJobLabel(x) : x.p))];
  return `<text x="10" y="${y + h / 2 + 4}" style="font-size:10.5px" ${tip(t("member.page_tl_others_tip", {host: host.label, who: who.join(t("member.page_list_sep"))}))}>${esc(fit(t("member.page_tl_others"), c.L - 16))}</text>`;
}
function othersRow(host, oc, lay, y, h, c) {
  const isOth = ocOth;
  const tasks = oc.map(x => occToTimelineTask(x, {rowKey: `occ:${host.id}`, host: host.id, generatedAt: NOW, track: x.k}));
  const s = `<rect x="${c.L}" y="${y + h / 2 - .5}" width="${c.PW}" height="1" fill="var(--line)"/>`;
  return s + occBars(tasks, y, h, c, {rowKey: `occ:${host.id}`, layout: lay, color: p => (p && EV.colors?.[p]) || "var(--faint)",
    label: x => isOth(x) ? otherJobLabel(x) : x.n,
    pre: x => (isOth(x) ? "" : x.p + " ") + (x.g?.length ? "" : "[CPU] "),
    text: x => (isOth(x) ? otherJobLabel(x) : `${x.p}${x.lane ? " " + x.lane : ""} · ${x.n}`) + `\n${occState(x)} · ${occTimeText(x, NOW)}· ${x.g?.length ? t("member.page_tl_gpus", {gpus: x.g.join(",")}) : t("member.page_tl_cpu_only")}`
      + (x.after ? "\n" + t("member.page_tl_after_turn", {list: afterText(x.after, D.id)}) : "")});
}
// 一条车道：任务条、空档（标原因）、失败的尝试。gs 是车道名右边画圆点的计划项 id（图上只有一个计划项时为空）
// 并行清单（#147）的「并行 k/N」：行分了几道时写在车道名下面一行（窄屏车道名截短也看得见），只有一道时接在车道名后面
const isEphLane = l => l.type === "ephemeral" || !!l.eph_spec || isEphemeralHost(hostOf(l.away || l.host));
const isSharedWait = l => !!splitByHost(l) && !l.away && tlMode() === "host";
// 「按车道」模式下统计共享车道当前在跑任务分布的物理机（按 j.host 去重计数，降序排列，#760）
function sharedRunHosts(l) {
  if (!l.shared || l.away || isSharedWait(l)) return [];
  const by = new Map();
  for (const j of jobsOf(l.id)) {
    if (j.status !== "running" || !j.host) continue;
    by.set(j.host, (by.get(j.host) || 0) + 1);
  }
  return [...by.entries()].sort((a, b) => (b[1] - a[1]) || hostShort(hostOf(a[0])).localeCompare(hostShort(hostOf(b[0]))));
}
const parTag = l => {
  if (isSharedWait(l)) { const n = rowJobs(l, l.host).length; return n ? t("member.page_par_wait_n", {n}) : t("member.page_par_wait"); }
  if (l.par > 1 && !l.away) {
    const sh = l.shared ? sharedRunHosts(l) : [];
    return t("member.page_par_n", {run: l.running_n || 0, par: l.par}) + (sh.length >= 2 ? t("member.page_par_hosts", {n: sh.length}) : "");
  }
  return isEphLane(l) && l.running_n > 1 ? t("member.page_par_eph", {n: l.running_n}) : "";
};
const laneTail = (l, two) => l.shared && l.away ? ""
  : (parTag(l) && !two ? t("member.page_paren", {text: parTag(l)}) : "") + (l.away ? t("member.page_lane_away_tail") : l.returned ? t("member.page_lane_ret_tail") : "");
// 并发车道与并行清单（#147、#178、#143、#1614）：统一按真实时间区间走 tlPack 稳定分道（上限 10 道），
// par 仅用于车道标签与调度提示，不再决定是否跳过分道（即使 par=1 出现多条并发任务也诚实分道展示）。
// 4–5 道 66px，超 4 道步长 12px（条高 9px、几何间距 3px，扣 1.3px 运行描边净空 1.7px）且条上不写字；
// 仍超 10 道上限时多出来的在最后一道经 tlOverflow 合成「+N 个」聚合条。
const PAR_LAY = {base: 24, step: 14, hi: 4, softH: 66, maxH: 126, pad: 6, minStep: 12, cap: 10, barGap: TL_BAR_GAP, singleGap: 0, barGapX: TL_BAR_GAP_X, minLabelW: 56, minLabelTh: 13};
// 分道按「原车道 + 任务名」认：已关闭实例按规格归成一行时，几台实例里可能有同名任务（#674）
const parKey = j => j.lane + "\0" + j.id;
function parPack(l, js, dcArg = null) {
  const dc = dcArg || ensurePgDataCache();
  const hid = l.away || l.host || "";
  const cKey = `${l.id}\0${hid}`;
  const hit = dc.packsByLaneHost.get(cKey);
  if (hit) return hit;
  const xs = laneTasksOf(l, js, hid, dc).filter(task => {
    const r = tlTaskRange(task, NOW);
    return r.t0 != null && r.t1 != null;
  });
  const prevTracks = PG_TRACK_MEM.get(cKey) || null;
  const nextTracks = new Map();
  const total = xs.length ? tlPack(xs, {prevTracks, outTracks: nextTracks, keyOf: task => parKey(task.item)}) : 1;
  PG_TRACK_MEM.set(cKey, nextTracks);
  const k = new Map();
  xs.forEach(task => k.set(parKey(task.item), task.k));
  const res = {...tlRowLayout(total, PAR_LAY), k, tracksByKey: nextTracks};
  dc.packsByLaneHost.set(cKey, res);
  return res;
}
function laneTasksOf(l, js, hid = l.away || l.host || "", dcArg = null) {
  const dc = dcArg || ensurePgDataCache();
  const cKey = `${l.id}\0${hid}`;
  let list = dc.tasksByLaneHost.get(cKey);
  if (!list) {
    list = (js || []).map(j => jobToTimelineTask(j, {host: hid}));
    dc.tasksByLaneHost.set(cKey, list);
  }
  return list;
}
const jobSeenKey = j => j.hold ? "hold" : j.status === "failed" ? (j.killed ? "killed" : "failed") : j.status;
// 汇总在跑任务预计结束时间，用于检测排队任务 after 指向的运行任务 ETA 是否晚于推演排队起点（仅提示，不本地重排程，#1614）
function buildRunEtaIndex() {
  const idx = new Map();
  const put = (p, id, eta) => {
    if (!p || !id || !Number.isFinite(eta)) return;
    const k = p + "\0" + id, prev = idx.get(k);
    if (prev == null || eta > prev) idx.set(k, eta);
  };
  for (const j of D?.jobs || []) {
    if (j.status === "running" && Number.isFinite(j.eta_ts)) put(D.id, j.id, j.eta_ts);
  }
  for (const list of Object.values(EV?.occ || {})) {
    for (const x of list || []) {
      if (x.p && x.n && x.st === "run" && Number.isFinite(x.t1)) put(x.p, x.n, x.t1);
    }
  }
  return idx;
}
function afterStaleInfo(j, runIdx) {
  if (!j || j.status !== "queued" || !runIdx || !Number.isFinite(j.plan_start_ts) || !Array.isArray(j.after) || !j.after.length) return null;
  const late = [];
  for (const pair of j.after) {
    if (!Array.isArray(pair) || pair.length < 2) continue;
    const [p, id] = pair, eta = runIdx.get(p + "\0" + id);
    if (Number.isFinite(eta) && eta > j.plan_start_ts + 1) late.push({p, id, eta});
  }
  return late.length ? late.sort((a, b) => b.eta - a.eta) : null;
}
function afterStaleTip(stale, startTs) {
  if (!stale?.length) return "";
  return t("member.page_job_after_stale", {
    list: afterText(stale.map(x => [x.p, x.id]), D.id),
    eta: ts(stale[0].eta),
    start: ts(startTs),
  });
}
// 车道的行名（左栏）与右边距里的「⏸ 已暂停」「→ 窗口外的结束时刻」：按看得见的窗口算，不随平移动
function laneLab(l, gs, y, h, c, pk, dcArg = null) {
  let s = "";
  const js = rowJobs(l, l.away || l.host);
  pk ||= parPack(l, js, dcArg);
  const runHosts = l.shared && !l.away && !isSharedWait(l) ? sharedRunHosts(l) : [];
  const laneWhy = !l.done_lane && Array.isArray(l.eta_reasons) && l.eta_reasons.length ? l.eta_reasons.map(etaReasonText).filter(Boolean).join(t("member.page_semi_sep")) : "";
  const lc = laneCounts(l);
  const lt = l.eph_spec ? t("member.page_lane_eph_tip", {host: hostOf(l.host).label || l.host, inst: [...new Set(l.inst.values())].join(t("member.page_list_sep")), done: lc.done, total: lc.total}) + (l.failed ? t("member.page_tl_cl_fail_sfx", {n: l.failed}) : "")
    : l.shared && l.away ? (() => {
        const rn = js.filter(j => j.status === "running").length, dn = js.filter(j => j.status === "done").length, fn = js.filter(j => j.status === "failed").length;
        const W = sharedWhat(l.shared);
        return t("member.page_lane_sh_away_tip", {lane: laneName(l, D.hosts), name: W.name, host: hostOf(l.away).label || l.away, groups: laneGroups(js).map(g => GROUPS[g]?.label || g).join(t("member.page_list_sep")) || "—", rn, dn, fn: fn ? t("member.page_tl_cl_fail_sfx", {n: fn}) : "", done: lc.done, total: lc.total, all: W.all, par: l.par || 1});
      })()
    : isSharedWait(l) ? t("member.page_lane_sh_wait_tip", {lane: laneName(l, D.hosts), n: js.length, state: laneState(l)}) + (l.eta_ts ? "\n" + t("member.page_lane_sh_eta", {eta: etaRangeText(l.eta_ts, laneEtaHi(l))}) : "") + (laneWhy ? "\n" + t("member.page_done_reasons_note", {list: laneWhy}) : "")
    : l.away ? t("member.page_lane_away_tip", {lane: laneName(l, D.hosts), id: l.id, q: l.queue ? " · " + l.queue : "", to: hostOf(l.host).label || l.host, from: hostOf(l.away).label || l.away})
    : t("member.page_lane_tip_hdr", {lane: laneName(l, D.hosts), id: l.id, q: l.queue ? " · " + l.queue : "", groups: laneGroups(js).map(g => GROUPS[g]?.label || g).join(t("member.page_list_sep")) || "—", done: lc.done, total: lc.total, queued: js.filter(j => j.status === "queued").length}) + (l.failed ? t("member.page_tl_cl_fail_sfx", {n: l.failed}) : "") + "\n"
      + (l.shared ? t("member.page_lane_sh_desc", {name: sharedWhat(l.shared).name, who: sharedWhat(l.shared).who, all: sharedWhat(l.shared).all, par: l.par || 1, run: l.running_n || 0}) + (runHosts.length ? "\n" + t("member.page_lane_sh_dist", {list: runHosts.map(([hid, cnt]) => `${hostShort(hostOf(hid))} ${cnt}`).join(t("member.page_list_sep"))}) : "") + t("member.page_lane_sh_order") + "\n"
        : l.par > 1 ? t("member.page_lane_par_desc", {par: l.par, run: l.running_n || 0}) + "\n" : "")
      + laneState(l)
      + (l.eta_ts ? "\n" + t("member.page_lane_eta", {eta: etaRangeText(l.eta_ts, laneEtaHi(l))}) + (l.has_hold ? t(holdGuess(js) ? "member.page_lane_hold_guess" : "member.page_lane_hold_dep") : "") + (l.overrun ? t("member.page_lane_over_sfx") : "") : "")
      + (laneWhy ? "\n" + t("member.page_done_reasons_note", {list: laneWhy}) : "")
      + (l.fs_skew ? "\n" + t(l.fs_skew > 0 ? "member.page_lane_skew_fast" : "member.page_lane_skew_slow", {min: f1(Math.abs(l.fs_skew) / 60)}) : "");
  const hasRun = (l.running_n || 0) > 0 || js.some(j => j.status === "running" && !j.hold);
  const dc = l.shared && l.away ? (js.some(j => j.status === "running") ? "var(--ok)" : "var(--faint)") : l.away ? "var(--ok)" : l.eph_spec || l.returned ? "var(--faint)" : l.paused || l.holding ? "var(--warn)" : hasRun ? "var(--ok)" : l.waiting ? "var(--warn)" : l.alive || l.managed && l.unfinished ? "var(--ok)" : l.unfinished && l.started !== false ? "var(--bad)" : "var(--faint)";
  // 车道名缩进挂在主机表头下面，一行；跑的计划项是标签栏右端的小圆点（各车道对齐，最多 4 个），名字见悬停。
  // 车道名放不下时圆点收成一个点加个数，车道名按 laneFit 截（留住「车道 N · 」与清单名的头尾，#108）
  const two = pk.n > 1 && !!parTag(l), ly = y + 12 + 4, tail = laneTail(l, two), full = laneLabel(l) + tail;
  const fold = gs.length > 1 && textW(full) > c.L - 24 - 7 * Math.min(4, gs.length), ds = fold ? gs.slice(0, 1) : gs.slice(0, 4);
  const room = c.L - 24 - (fold ? 7 + 6.6 * String(gs.length).length : 7 * ds.length);
  s += `<g ${tip(lt)}><circle cx="10" cy="${ly - 4}" r="3.5" fill="${dc}"/>
    <text class="lab" x="18" y="${ly}">${esc(laneFit(l, room, tail))}</text>${two ? `<text x="18" y="${ly + 14}" style="font-size:10px;fill:var(--muted)">${esc(parTag(l))}</text>` : ""}
    ${fold ? `<circle cx="${room + 25}" cy="${ly - 4}" r="2.5" fill="${gcolor(gs[0])}"/><text x="${room + 29}" y="${ly}" style="font-size:9.5px;fill:var(--muted)">${gs.length}</text>`
      : ds.map((g, k) => `<circle cx="${c.L - 8 - 7 * (ds.length - 1 - k)}" cy="${ly - 4}" r="2.5" fill="${gcolor(g)}"/>`).join("")}</g>`;
  if ((l.away && !l.shared) || c.R <= 20) return s;
  if (l.paused) return s + `<text x="${c.W - c.R + 6}" y="${y + h / 2 + 4}" style="fill:var(--warn)">${esc("⏸ " + t("member.page_paused"))}</text>`;
  let beyond = null;
  for (const j of js) { const e0 = barT1(j); if (e0 != null && e0 > c.t1 && j.status !== "done" && jobT0(j) != null) beyond = Math.max(beyond || 0, e0); }
  return beyond ? s + `<text x="${c.W - c.R + 6}" y="${y + h / 2 + 4}" style="fill:var(--fg)">→ ${ts(beyond)}</text>` : s;
}
// 依赖线消费视口层缓存的统一布局矩形坐标（#1624/#1625）：平移缩放只重算视口层，数据层（任务规范化、轨道与事件区间）保持命中
function laneMeasure(l, js, pk, y, h, c, used, visible, dcArg = null) {
  const r = c.nrow = (c.nrow || 0) + 1, pos = c.pos ||= Object.create(null);
  const hid = l.away || l.host;
  const dc = dcArg || ensurePgDataCache();
  const vpc = ensurePgVpCache(c, dc.rev);
  const rowKey = `lane:${hid}:${l.id}`;
  const vpKey = `${rowKey}|${y}|${h}|${pk.n}|${pk.over ? 1 : 0}`;
  let rowLay = vpc.rows.get(vpKey);
  if (!rowLay) {
    const tasks = laneTasksOf(l, js, hid, dc);
    rowLay = tlBuildRowLayout({
      rowKey,
      tasks,
      y, h, layout: pk, c, now: NOW,
      trackOf: task => pk.n === 1 ? 0 : (pk.k.get(parKey(task.item)) || 0),
    });
    vpc.rows.set(vpKey, rowLay);
  }
  for (const bar of rowLay.bars) {
    for (const task of bar.members) {
      const j = task.item, {t0, t1} = tlTaskRange(task, NOW);
      if (t0 == null || t1 == null) continue;
      if (t1 > c.vt0 && t0 < c.vt1) used.add(j.group);
      const rawX0 = c.X(t0), rawX1 = c.X(t1);
      pos[j.id] = {
        x0: bar.cluster ? bar.x : rawX0,
        x1: bar.cluster ? bar.x + bar.width : rawX1,
        rawX0, rawX1,
        y: bar.y + bar.height / 2,
        yt: bar.y, yb: bar.y + bar.height,
        rowYt: y, rowYb: y + h,
        r, track: bar.track,
        barKey: bar.key,
        cluster: bar.cluster,
        vis: c.vwin(t0, t1),
        bx: bar.x, bx1: bar.x + bar.width,
      };
    }
  }
  return {js, rowLay, visible};
}
function laneRow(l, hb, y, h, c, {js, rowLay}, runIdx, dcArg = null) {
  let s = "";
  const dc = dcArg || ensurePgDataCache();
  // 空档只消费 buildGapVisualPlan 产出的纯数据计划，不在 SVG 绘制阶段做归因推理（#1625）
  for (const g of l.away || l.eph_spec || isSharedWait(l) ? [] : laneGaps(l, js, hb, dc)) {     // 已关闭实例的归组车道、物理机共享认领行与待认领行不画车道空档
    if (!c.win(g.a, g.b)) continue;
    const xa = c.cl(g.a), xb = c.cl(g.b), gw = xb - xa;
    if (c.vwin(g.a, g.b)) c.seen.add("gap");
    const plan = dc.gapPlans.get(g) || buildGapVisualPlan(g);
    const drawPill = (sx0, sx1, lab, muted = true) => {
      const sw = sx1 - sx0;
      const lbl = fit(lab, Math.min(sw - 10, 220)), tw = Math.min(sw - 6, [...lbl].reduce((a, ch) => a + (ch.charCodeAt(0) > 0x2e80 ? 10.5 : 5.8), 0) + 8);
      return `<rect x="${(sx0 + sx1) / 2 - tw / 2}" y="${y + h / 2 - 7}" width="${tw}" height="14" rx="3" fill="var(--card)" style="pointer-events:none"/>
        <text x="${(sx0 + sx1) / 2}" y="${y + h / 2 + 3.5}" text-anchor="middle" style="font-size:10.5px;pointer-events:none;fill:${muted ? "var(--muted)" : "var(--faint)"}">${esc(lbl)}</text>`;
    };
    s += `<line x1="${xa}" x2="${xb}" y1="${y + h / 2}" y2="${y + h / 2}" stroke="var(--faint)" stroke-dasharray="2 3"/>`;
    s += `<rect x="${xa}" y="${y + 4}" width="${Math.max(4, gw)}" height="${h - 8}" fill="transparent" ${tip(gapTip(g))}/>`;
    if (plan.mode === "single") {
      if (gw > 34) s += drawPill(xa, xb, plan.item ? plan.item.short : t("member.page_gap_unknown"), !!plan.item);
    } else {
      const usedEv = new Set();
      for (const seg of plan.segments) {
        if (!seg.item) continue;
        const sx0 = Math.max(xa, c.cl(seg.t0)), sx1 = Math.min(xb, c.cl(seg.t1)), sw = sx1 - sx0;
        if (sx1 <= xa || sx0 >= xb || sw <= 0) continue;
        if (seg.events.length) usedEv.add(seg.events[0]);
        const k = seg.item.k;
        const col = k === "down" ? "var(--bad)" : k === "ephoff" || k === "nospan" ? "var(--faint)" : k === "ret" ? "var(--accent)" : "var(--warn)";
        const dash = k === "deadline_soft" ? ` stroke-dasharray="3 2"` : "";
        s += `<line x1="${sx0}" x2="${sx1}" y1="${y + h / 2}" y2="${y + h / 2}" stroke="${col}" stroke-width="${k === "deadline_soft" ? 1.5 : 2}" stroke-opacity=".85"${dash} style="pointer-events:none"/>`;
        s += sw > 34 ? drawPill(sx0, sx1, seg.label, true)
          : `<rect class="gap-mk" x="${(sx0 + sx1) / 2 - 2}" y="${y + h / 2 - 3}" width="4" height="6" rx="1" fill="${col}" stroke="var(--card)" stroke-width="1" style="pointer-events:none"/>`;
        const tipLines = seg.tipItems.slice(0, GAP_TIP_MAX).map(x => x.text);
        if (seg.tipItems.length > GAP_TIP_MAX) tipLines.push(t("member.page_gap_more", {n: seg.tipItems.length - GAP_TIP_MAX}));
        const segTip = `${t("member.page_gap_head", {t0: ts(seg.t0), t1: ts(seg.t1), dur: dur(seg.t1 - seg.t0)})}\n${tipLines.join("\n")}`;
        s += `<rect x="${sx0}" y="${y + 4}" width="${Math.max(4, sw)}" height="${h - 8}" fill="transparent" ${tip(segTip)}/>`;
      }
      const widest = pickVisibleWidestGap(plan, c, xa, xb, usedEv);
      if (widest) {
        s += drawPill(widest.sx0, widest.sx1, widest.event ? widest.event.short : t("member.page_gap_unknown"), !!widest.event);
      }
    }
  }
  const drawJob = bar => {
    const task = bar.item, j = task.item;
    const {t0: a0, t1: e0} = tlTaskRange(task, NOW);
    const xa = bar.x, yy = bar.y, w = bar.width, bh = bar.height;
    const col = j.status === "failed" ? (j.killed ? "var(--warn)" : "var(--bad)") : gcolor(j.group);
    const jHostGpus = hostOf(j.host || l.host)?.gpus || [];
    const jGpuTxt = (j.gpus?.length || (j.gpu_n != null && j.gpu_n !== 1)) ? gpuIndexText(j, jHostGpus) : "";
    const jVd = vramDistInfo(j, jHostGpus);
    const stale = afterStaleInfo(j, runIdx);
    const tt = `${j.id}\n${stOf(j)[0]} · ${ts(a0)} → ${ts(e0)}` + (j.hold && j.status !== "done" ? t("member.page_paren", {text: holdDepEta(j) ? clipWaitWhy(j.dur_src) : t("member.page_job_hold_guess")}) : "")
      + (jGpuTxt ? "\n" + t("member.page_job_gpu_slot", {gpus: jGpuTxt}) : "")
      + (jVd?.tip ? `\n${jVd.tip}` : "")
      + (j.deps && !j.hold ? "\n" + (j.status === "queued" && j.wait ? t("member.page_job_wait_after", {list: afterText(j.wait, D.id)}) : t("member.page_job_deps", {list: afterText(j.deps, D.id)})) : "")
      + (stale ? "\n" + afterStaleTip(stale, j.plan_start_ts) : "")
      + (j.progress ? "\n" + t("member.page_job_prog", {cur: j.progress[0], tot: j.progress[1]}) : "")
      + (j.dur_min ? "\n" + t("member.page_job_est", {dur: dur(j.dur_min * 60)}) : "") + (j.overrun_min ? t("member.page_job_ovr_sfx", {dur: dur(j.overrun_min * 60)}) : "") + (j.actual_min != null ? t("member.page_job_act_sfx", {dur: dur(j.actual_min * 60)}) : "")
      + (j.status === "running" && !j.hold && j.eta_source ? "\n" + t("member.page_job_eta_src", {src: j.eta_source}) : "") + (j.host ? "\n" + awayText(j) + t("member.page_paren", {text: l.shared ? t("member.page_lane_sh_by", {name: sharedWhat(l.shared).name, who: sharedWhat(l.shared).who}) : t("member.page_job_moved_to", {host: hostShort(hostOf(l.host))})}) : "")
      + (j.verify ? "\n" + t("member.page_job_verify_tip") : "")
      + (l.eph_spec ? "\n" + t("member.page_job_eph_inst", {inst: l.inst.get(j.lane) || j.lane}) : "")
      + (j.artifact_dir ? "\n" + t("member.page_job_art", {dir: j.artifact_dir}) : "")
      + (j.last_line ? "\n" + j.last_line.slice(0, 90) : "");
    if (bar.vis) c.seen.add(jobSeenKey(j));
    const barSt = j.status === "failed" && j.killed ? "stopped" : j.status;
    // 运行中的填色到“现在”：条从开始画到预计结束，条上的百分比也是现在线在条上的位置（runFrac）；按步数比例会因启动、加载那段没有步数、多段任务只报当前这段而对不上（Issue #33），步数进度写在悬停里
    let out = `<g class="jg${DEPH.ch?.has(j.id) ? " on" : ""}" data-j="${esc(j.id)}">` + jobBar(barSt, j.hold, xa, yy, w, bh, col, j.status === "running" ? (c.cl(NOW) - xa) / w : 0, `class="j" data-id="${esc(j.id)}" data-lane="${esc(j.lane)}" ${tip(tt)}`);
    if (bar.showLabel) {     // 超 4 道压细后不写字，悬停照给完整信息（#178）
      // 占位任务的斜纹已表明暂停，只加 ⏸；挂起的是在跑的任务被 SIGSTOP，写明；失败/被终止加 ✕/⊘ 避开左侧强调边
      const lab = barName(j) + (stale ? ` · ${t("member.page_job_after_stale_tag")}` : j.status !== "running" || j.hold || j.suspended ? "" : j.overrun_min ? " · " + t("member.page_overrun") : j.eta_source === "无估时" ? " · " + t("member.page_no_est") : jPrep(j) ? ` · ${jPrep(j).label}` : ` · ${Math.round(runFrac(j) * 100)}%`);
      const padL = !j.hold && j.status === "failed" ? 6 : 5;
      const pre = j.hold ? "⏸ " : j.suspended ? t("member.page_bar_suspended_pre") : j.status === "failed" ? (j.killed ? "⊘ " : "✕ ") : true;
      out += `<text x="${xa + padL}" y="${yy + bh / 2 + 4}" style="pointer-events:none;fill:${j.status === "done" && !j.hold ? "#fff" : "var(--fg)"}">${esc(fit(lab, w - padL - 5, pre))}</text>`;
    }
    return out + "</g>";
  };
  for (const bar of rowLay.bars) {
    if (!bar.cluster) { s += drawJob(bar); continue; }
    for (const task of bar.members) {
      const {t0, t1} = tlTaskRange(task, NOW);
      if (t0 != null && t1 != null && c.vwin(t0, t1)) c.seen.add(jobSeenKey(task.item));
    }
    s += tlMoreBar(bar.x, bar.y, bar.width, bar.height, bar.members.map(task => {
      const j = task.item, {t0, t1} = tlTaskRange(task, NOW);
      const stale = afterStaleInfo(j, runIdx);
      const sfx = stale ? ` · ${t("member.page_job_after_stale_tag")}` : "";
      return `${j.id}${t("member.page_paren", {text: `${stOf(j)[0]} · ${ts(t0)}→${ts(t1)}${sfx}`})}`;
    }));
  }
  // 失败的尝试（后来重跑成功的也留着）：车道底部细红条＋圆标，横向相距不到 14px 的合成一个标
  const fa = rowAtt(l, l.away || l.host).filter(x => c.win(x.t0, x.t1)).sort((a, b) => a.t0 - b.t0), cs = [];
  for (const x of fa) {
    const xa = c.cl(x.t0);
    s += `<rect x="${xa}" y="${y + h - 4}" width="${Math.max(2.5, c.cl(x.t1) - xa)}" height="3" rx="1" fill="var(--bad)"/>`;
    const m = cs[cs.length - 1];
    if (m && xa - m.x1 < 14) { m.xs.push(x); m.x1 = Math.max(m.x1, c.cl(x.t1)); } else cs.push({x0: xa, x1: c.cl(x.t1), xs: [x]});
  }
  for (const m of cs) {
    if (m.xs.some(x => c.vwin(x.t0, x.t1))) c.seen.add("attempt");
    const n = m.xs.length, list = m.xs.slice(0, 8).map(x => `${ts(x.t0)} ${x.name}${t("member.page_paren", {text: dur(x.t1 - x.t0) + (l.shared && !l.away && x.host ? ` · ${hostShort(hostOf(x.host))}` : "")})}`).join("\n");     // 时长按起止算（collect._attempts 只给 t0、t1）；共享清单的尝试画在池那一行时写是哪台
    s += attemptMark((m.x0 + m.x1) / 2, y + h - 6, n, `style="cursor:default" ${tip(t(n > 1 ? "member.page_att_tip_n" : "member.page_att_tip", {n}) + "\n" + list + (n > 8 ? "\n" + t("member.page_att_more", {n: n - 8}) : ""))}`);
  }
  return s + expiryLine(hostOf(l.away || l.host), y, h, c, NOW);
}
/* ---------- 计划项 ---------- */
// 大量小规模并行时的紧凑视图（Issue #69）：计划项多于 groups 个时完成的全收进一行；在跑的多于 run 个时运行中卡按计划项分组、一个任务一行
// sq：收起行最多画几个小方块（#115）
const COMPACT = {groups: 8, run: 6, sq: 48};
// 点收起行的小方块（#115）：展开列表、滚到那一项那一行并闪一下。触屏没有悬停：第一次点只显示这一格的悬停（common.js 的 flashTip），3 秒内再点同一格才定位
const GSQ = {id: null, t: 0};
// 触屏没有悬停：同一格第一次点只看（悬停文字由 common.js 的 flashTip 显示），3 秒内再点同一格才动作；st 是各处自己的 {id, t}。鼠标总是动作
function tapTwice(st, id) {
  if (matchMedia("(hover: none)").matches && (st.id !== id || Date.now() - st.t > 3000)) { st.id = id; st.t = Date.now(); return false; }
  st.id = null; return true;
}
function gsqClick(id) {
  if (!tapTwice(GSQ, id)) return false;
  const d = document.querySelector("details.gdone"); if (!d) return false;
  d.open = true; SS.set("gdone", true);
  hydrateLazy(d);
  const row = d.querySelector(`[data-gid="${CSS.escape(id)}"]`); if (!row) return false;
  row.classList.add("hl"); row.scrollIntoView({block: "center"}); pgTimeout(() => row.classList.remove("hl"), 2500);
  return true;
}
function groupRowHtml(g) {
  const gf = LS.get("gfilter", ""), active = gf === g.id;
  const gBar = segBar([[g.done, 1], [g.running, .5], [g.failed, 1, "var(--bad)"], [g.queued, .16]].map(([cnt, op, c]) => ({w: g.total ? cnt / g.total * 100 : 0, bg: c || g.color, op})), {cls: "meter", style: "margin:0;height:8px"});
  const st = g.status === "有失败" ? badge(t("member.page_grp_st_fail"), "b-bad") : g.status === "跑完待汇总" ? badge(t("member.page_grp_st_sum"), "b-warn") : g.status === "完成" ? badge(t("member.page_st_done"), "b-ok")
    : g.status === "未排队" ? `<span class="mut sm">${esc(t("member.page_grp_st_unq"))}</span>` : `<span class="sm num">${tsNear(g.eta_ts)}</span>`;
  return `<div class="grow${active ? " on" : ""}" data-gid="${esc(g.id)}" role="button" tabindex="0" aria-pressed="${active ? "true" : "false"}" ${tip(t("member.page_grp_tip", {label: g.label, done: g.done, run: g.running, q: g.queued, fail: g.failed}) + (g.eta_ts ? "\n" + t("member.page_grp_eta", {at: ts(g.eta_ts)}) : "") + (g.ratios.length ? "\n" + t("member.page_grp_ratios") + "\n" + g.ratios.map(ratioText).join("\n") : "")
    + (g.status === "跑完待汇总" && g.done_when ? "\n" + t("member.page_grp_done_when", {file: g.done_when.file, pat: g.done_when.pattern}) : "") + "\n" + t(active ? "member.page_grp_unfilt" : "member.page_grp_filt"))}>
    <span class="row" style="gap:6px"><span class="dot" style="background:${g.color}"></span><span class="ell">${esc(g.label)}</span></span>
    ${gBar}
    <span class="mono num nw" style="text-align:right">${g.done}/${g.total}</span><span class="nw" style="text-align:right">${st}</span></div>`;
}
let GF_AUTO_ALL = false;   // 点全已完成计划项时临时展示全部，不覆盖用户持久化「未完成」偏好
function effectiveJobFilter(gf, q) {
  const saved = LS.get("filter", "open");
  if (GF_AUTO_ALL && gf && saved === "open" && jobDetailsCounts(gf, q).open === 0) return "all";
  return saved;
}
function syncGroupRowState() {
  const gf = LS.get("gfilter", "");
  for (const r of document.querySelectorAll?.(".grow[data-gid]") || []) {
    const on = (r.dataset.gid || "") === gf;
    r.classList.toggle("on", on);
    r.setAttribute("aria-pressed", on ? "true" : "false");
  }
}
function selectGroupFilter(gid) {
  const cur = LS.get("gfilter", ""), next = cur === gid ? "" : gid;
  LS.set("gfilter", next);
  if (D?.lite && LIVE) {
    // 切换或取消计划项前先恢复临时放宽前的「未完成」筛选，确保「已完成 → 运行中 → 取消」不丢失原偏好
    if (GF_AUTO_ALL) { JDET_NET.status = "active"; GF_AUTO_ALL = false; }
    if (next) {
      const g = (D.groups || []).find(x => x.id === next);
      const gOpen = g ? (g.running || 0) + (g.queued || 0) + (g.failed || 0) + (g.unknown || 0) : 1;
      GF_AUTO_ALL = JDET_NET.status === "active" && g && gOpen === 0 && (g.total || 0) > 0;
      if (GF_AUTO_ALL) JDET_NET.status = "all";
      JDET_NET.group = next;
      JDET_NET.offset = 0;
      JDET_NET.focusNote = "";
      JDET_NET.focusHlKey = "";
      JDET_NET.focusIdx = null;
      const det = document.querySelector("details.jobs");
      if (det) {
        det.open = true;
        SS.set("jobsOpen", true);
        hydrateLazy(det, true);
        det.scrollIntoView?.({behavior: "smooth", block: "start"});
      }
      loadJobsPage();
    } else {
      JDET_NET.group = "";
      JDET_NET.offset = 0;
      JDET_NET.focusNote = "";
      JDET_NET.focusHlKey = "";
      JDET_NET.focusIdx = null;
      if (JDET_NET.loaded) loadJobsPage();
      else patchJobDetails();
    }
    syncGroupRowState();
    return;
  }
  if (next) {
    const q = SS.get("jq", "").trim().toLowerCase(), cnt = jobDetailsCounts(next, q);
    // 依据实际 jobDetailsCounts().open（含失败任务）判断，仅在无未完成项且有任务时临时放开，不覆盖持久化偏好
    GF_AUTO_ALL = LS.get("filter", "open") === "open" && cnt.open === 0 && cnt.all > 0;
    const det = document.querySelector("details.jobs");
    if (det) {
      det.open = true;
      SS.set("jobsOpen", true);
      hydrateLazy(det);
      patchJobDetails();
      det.scrollIntoView?.({behavior: "smooth", block: "start"});
    } else {
      patchJobDetails();
    }
  } else {
    GF_AUTO_ALL = false;
    patchJobDetails();
  }
  syncGroupRowState();
}
function groupsDoneList() {
  const finMap = getGroupFinMap(D);
  const fin = g => (typeof g?.fin_ts === "number" && Number.isFinite(g.fin_ts) && g.fin_ts >= 0) ? g.fin_ts : (finMap.get(g.id) || 0);
  const many = D.groups.length > COMPACT.groups;
  const old = g => g.status === "完成" && (many || fin(g) < NOW - 86400);
  return {fin, many, old, done: D.groups.filter(old).sort((a, b) => fin(a) - fin(b))};
}
const groupsDoneRowsHtml = () => groupsDoneList().done.map(groupRowHtml).join("");
function groupsCard(doneList = null) {
  if (!D.groups.length) return "";
  const order = {"运行中": 0, "排队中": 1, "有失败": 2, "跑完待汇总": 3, "未排队": 4, "完成": 5};   // 未完成的在上，完成的沉到下面
  const {fin, many, old, done} = doneList || groupsDoneList();
  const gs = [...D.groups].sort((a, b) => (order[a.status] ?? 4) - (order[b.status] ?? 4));
  // 收起的那一行（#115）：每项一个配色小方块，按跑完时刻从早到晚、与展开的列表同序；每格自己的悬停，点一格定位到列表里那一行（gsqClick）
  // 多于 COMPACT.sq 项时只画最近跑完的那些，最前面一个“…”
  const hov = !matchMedia("(hover: none)").matches, cut = Math.max(0, done.length - COMPACT.sq);
  const sq = (cut ? `<span class="mut" ${tip(t("member.page_grp_sq_more", {n: cut}))}>…</span>` : "")
    + done.slice(cut).map(g => `<span class="gsq" data-gsq="${esc(g.id)}" style="background:${g.color}" ${tip(t("member.page_grp_sq_tip", {label: g.label, done: g.done, total: g.total}) + (fin(g) ? t("member.page_grp_sq_fin", {at: ts(fin(g))}) : "") + "\n" + t(hov ? "member.page_grp_sq_click" : "member.page_grp_sq_tap"))}></span>`).join("");
  const dtip = t(many ? "member.page_grp_dtip_many" : "member.page_grp_dtip_old", {n: COMPACT.groups}) + t(hov ? "member.page_grp_dtip_hov" : "member.page_grp_dtip_tap");
  const gdoneOpen = !!SS.get("gdone", false);
  const rows = gs.filter(g => !old(g)).map(groupRowHtml).join("") + (done.length ? `<details class="gdone" ${gdoneOpen ? "open" : 'data-lazy="gdone"'}>
    <summary class="sm mut" style="cursor:pointer;padding:4px 0" ${tip(dtip)}>${esc(t("member.page_grp_done_sum", {n: done.length, jobs: sum(done.map(g => g.total))}) + (many ? "" : t("member.page_grp_done_old")))}<span class="sqs">${sq}</span></summary><div class="gdl">${gdoneOpen ? done.map(groupRowHtml).join("") : ""}</div></details>` : "");
  const ks = g => (g.ratios.some(x => x.open) ? g.ratios.filter(x => x.open) : g.ratios).map(x => x.k);   // 范围只算还有任务没跑完的类
  const span = g => Math.min(...ks(g)) === Math.max(...ks(g)) ? f1(ks(g)[0], 2) : `${f1(Math.min(...ks(g)), 2)}–${f1(Math.max(...ks(g)), 2)}`;
  const withR = D.groups.filter(g => g.ratios.length && !old(g));
  const cal = withR.map(g => `${esc(g.label)} ×${span(g)}`).join(" · ");
  const calTip = t("member.page_grp_cal_tip") + "\n"
    + withR.map(g => g.label + "\n" + g.ratios.map(x => "  " + ratioText(x) + (x.open ? "" : t("member.page_grp_cal_done"))).join("\n")).join("\n");
  const maxCnt = Math.max(5, ...D.groups.map(g => `${g.done}/${g.total}`.length));
  return `<div class="card" style="--gcnt-w:max(46px, calc(${maxCnt}ch + 4px))"><div class="row"><span class="hd">${esc(t("member.page_grp_title"))}</span>${helpTip("p_groups")}<span class="sp"></span><span class="sm mut">${esc(t("member.page_grp_hdr"))}</span></div>${rows}
    ${cal ? `<div class="sm mut" style="margin-top:4px" ${tip(calTip)}>${esc(t("member.page_grp_cal_lbl"))}${cal}</div>` : ""}</div>`;
}

/* ---------- 运行中 ---------- */
function runningCard() {
  // 一条车道里在跑的每一条都列（并行清单、同一临时实例上同时跑的几条，#674）
  const run = D.jobs.filter(j => !j.dep_ref && j.status === "running"), many = run.length > COMPACT.run, compact = many && LS.get("runview", "compact") === "compact";
  const items = compact ? "" : D.lanes.map(l => {
    const rs = jobsOf(l.id).filter(x => x.status === "running");
    if (!rs.length) return l.unfinished ? `<div class="job sm" style="color:${l.paused ? "var(--warn)" : l.alive || l.managed || l.started === false ? "var(--muted)" : "var(--bad)"}">${esc(laneName(l, D.hosts))}${t("member.page_colon")}${l.paused ? "⏸ " + esc(laneState(l)) : l.alive ? esc(t("member.page_run_wait_next")) : esc(laneState(l))}</div>` : "";
    return rs.map(j => runItem(j, l)).join("");
  }).join("");
  const sw = many ? `<div class="seg">${[["compact", t("member.page_run_compact")], ["full", t("member.page_run_full")]].map(([k, v]) => `<button data-rv="${k}" class="${(compact ? "compact" : "full") === k ? "on" : ""}">${esc(v)}</button>`).join("")}</div>` : "";
  return `<div class="card"><div class="row"><span class="hd">${esc(t("member.page_st_running"))}</span>${helpTip("p_running")}${many ? `<span class="sm mut">${esc(t("member.page_n_items", {n: run.length}))}</span>` : ""}<span class="sp"></span>${sw || `<span class="sm mut">${esc(t("member.page_run_hdr"))}</span>`}</div>
    ${compact ? runCompact(run) : items ? `<div class="rfull">${items}</div>` : `<div class="sm mut">${esc(t("member.page_run_empty"))}</div>`}</div>`;
}
// 运行中卡详细视图的一条在跑任务
function runItem(j, l) {
  const ltBtn = pageJobLogTailBtn(j, l, {cls: "ri-lt"});
  if (j.suspended) return `<div class="job" ${tip(`${j.id}${t("member.page_paren", {text: jobLane(j, l)})}\n${t("member.page_run_susp_tip")}\n${t("member.page_run_log_at", {at: ts(j.log_mtime)})}` + (j.last_line ? "\n" + j.last_line : ""))}>
    <div class="row"><span class="sm nw" style="color:var(--warn);font-weight:600">⏸ ${esc(t("member.page_st_suspended"))}</span><span class="mono ell">${esc(j.id)}</span><span class="sm mut ell hide-sm">${esc(jobLane(j, l))}</span><span class="sp"></span>
      <span class="sm nw">${j.progress ? j.progress[0] + "/" + j.progress[1] : ""} · ${esc(t("member.page_run_stopped_at", {at: tsNear(j.log_mtime)}))}</span>${ltBtn}</div>
    ${segBar([{w: jobFrac(j) * 100, bg: "var(--muted)"}], {cls: "meter", style: "margin:4px 0 0"})}</div>`;
  if (j.hold) return `<div class="job" ${tip(`${j.id}${t("member.page_paren", {text: jobLane(j, l)})}\n${t("member.page_run_hold_tip", {at: ts(j.start_ts), dur: dur(j.elapsed_min * 60)})}${holdLine(j)}` + (j.last_line ? "\n" + j.last_line : ""))}>
    <div class="row"><span class="sm nw" style="color:var(--warn);font-weight:600">⏸ ${esc(t("member.page_st_hold_run"))}</span><span class="mono ell">${esc(j.id)}</span><span class="sm mut ell hide-sm">${esc(jobLane(j, l))}</span><span class="sp"></span>
      <span class="sm nw">${t("member.page_run_waited", {dur: `<b>${dur(j.elapsed_min * 60)}</b>`})}${holdDepEta(j) && j.eta_ts ? " · " + esc(t("member.page_run_rel_eta", {at: tsNear(j.eta_ts)})) : ""}</span>${ltBtn}</div>
    <div class="sm mut ell" style="margin-top:3px">${esc(j.last_line || t("member.page_run_hold_def"))}</div></div>`;
  const ph = ephemeralPhase(j);
  if (ph && ph.key !== "running") return `<div class="job" ${tip(`${j.id}${t("member.page_paren", {text: jobLane(j, l)})}\n${t("member.page_run_prep_tip", {at: ts(j.start_ts), phase: ph.label})}` + (j.artifact_dir ? "\n" + t("member.page_job_art", {dir: j.artifact_dir}) : "") + (j.last_line ? "\n" + j.last_line : ""))}>
    <div class="row">${ephemeralPhaseBadge(j)}<span class="mono ell">${esc(j.id)}</span><span class="sm mut ell hide-sm">${esc(jobLane(j, l))}</span><span class="sp"></span>
      <span class="sm nw mut">${esc(t("member.page_run_no_eta"))}</span>${ltBtn}</div>
    <div class="sm mut ell" style="margin-top:3px">${esc(j.last_line || t("member.page_run_prep_def", {phase: ph.label}))}</div></div>`;
  const f = jobFrac(j), sp = (j.speed || []).filter(p => p[0] >= NOW - 6 * 3600);
  const jHostGpus = hostOf(j.host || l.host)?.gpus || [];
  const multiGpu = (jobGpuCount(j) || 0) > 1;
  const gpuTag = (j.gpus?.length || (j.gpu_n != null && j.gpu_n !== 1))
    ? `<span class="badge b-mute tag-sm num">${esc(gpuIndexText(j, jHostGpus))}</span>` : "";
  const vd = multiGpu ? vramDistInfo(j, jHostGpus) : null;
  const vdHtml = multiGpu ? vramDistHtml(j, jHostGpus) : "";
  const mgRow = vdHtml ? `<div class="j-mg-row">${vdHtml}</div>` : "";
  const drMeta = typeof colabDriveResultMeta === "function" ? colabDriveResultMeta(j.drive_result) : null;
  const drRunBadge = drMeta && drMeta.state !== "running" && drMeta.state !== "off"
    ? ` <span class="badge b-${drMeta.level} tag-sm" data-cdr-state="${esc(drMeta.state)}" ${tip(drMeta.errorText ? `${drMeta.text}\n${t("member.page_reason", {err: drMeta.errorText})}` : drMeta.text)}>${esc(drMeta.badge)}</span>` : "";
  return `<div class="job" ${tip(`${j.id}${t("member.page_paren", {text: jobLane(j, l)})}\n${t("member.page_run_started_used", {at: ts(j.start_ts), dur: dur(j.elapsed_min * 60)})}\n${t("member.page_job_eta_src", {src: j.eta_source})}` + (j.gpus?.length ? "\n" + t("member.page_run_gpu_occ", {gpus: gpuIndexText(j, jHostGpus)}) : "") + (vd?.tip ? `\n${vd.tip}` : "") + (drMeta ? "\n" + t("member.page_run_drive", {badge: drMeta.badge, text: drMeta.text}) : "") + (j.artifact_dir ? "\n" + t("member.page_job_art", {dir: j.artifact_dir}) : "") + (j.last_line ? "\n" + j.last_line : ""))}>
    <div class="row"><span class="dot" style="background:${gcolor(j.group)}"></span><span class="mono ell">${esc(j.id)}</span>${gpuTag}${drRunBadge}<span class="sm mut ell hide-sm">${esc(jobLane(j, l))}</span><span class="sp"></span>
      <span class="sm nw">${j.overrun_min ? `<span style="color:var(--warn)">${t("member.page_run_ovr", {dur: `<b>+${dur(j.overrun_min * 60)}</b>`})}</span> · ${esc(t("member.page_run_est_s", {dur: dur(j.dur_min * 60)}))}` : `${t("member.page_run_left", {dur: `<b>${dur(j.remaining_min * 60)}</b>`})} · ${tsNear(j.eta_ts)}`}</span>${ltBtn}</div>
    <div class="row" style="margin-top:4px">${segBar([{w: f * 100, bg: gcolor(j.group), cls: j.overrun_min ? "ovr" : ""}], {cls: "meter", style: "flex:1;min-width:40px;margin:0"})}
      <span class="sm num nw" style="min-width:92px;flex:none;text-align:right">${j.progress ? `${j.progress[0]}/${j.progress[1]}` : j.overrun_min ? esc(t("member.page_overrun")) : esc(t("member.page_run_pct_est", {pct: Math.round(f * 100)}))}</span></div>
    ${mgRow}
    ${sp.length >= 2 ? speedTile(j, sp)
      : `<div class="sm mut" style="margin-top:2px">${esc(t(j.progress ? "member.page_run_spd_need2" : j.overrun_min ? "member.page_run_spd_ovr" : "member.page_run_spd_est"))}</div>`}</div>`;
}
// 运行中占位任务悬停里放行的那一句（详细视图与紧凑行共用）：写了依赖的是推演的放行时刻，没写的给估时
const holdLine = j => holdDepEta(j) && j.eta_ts ? "\n" + t("member.page_hold_line_dep", {at: ts(j.eta_ts), src: clipWaitWhy(j.dur_src)}) : j.est_min ? "\n" + t("member.page_hold_line_est", {dur: dur(j.est_min * 60)}) : "";
// 紧凑视图：按计划项分组（组按最早结束排，没分组的归「未分组」），组头一行汇总、可收起；组内一个任务一行，速度与依据放悬停；没在跑的车道合成一行
function runCompact(run) {
  const by = new Map();
  for (const j of [...run].sort((a, b) => (a.eta_ts ?? Infinity) - (b.eta_ts ?? Infinity))) {
    const k = j.group || "";
    if (!by.has(k)) by.set(k, []);
    by.get(k).push(j);
  }
  const closed = SS.get("rclosed", []), lane = j => D.lanes.find(l => l.id === j.lane) || {id: j.lane, label: j.lane, host: ""};
  const row = j => {
    const l = lane(j), ln = jobLane(j, l), f = jobFrac(j), c = gcolor(j.group), ph = ephemeralPhase(j), inPrep = !!(ph && ph.key !== "running");
    const sp = (j.speed || []).filter(p => p[0] >= NOW - 6 * 3600);
    const jHostGpus = hostOf(j.host || l.host)?.gpus || [];
    const jGpuTxt = (j.gpus?.length || (j.gpu_n != null && j.gpu_n !== 1)) ? gpuIndexText(j, jHostGpus) : "";
    const jVd = vramDistInfo(j, jHostGpus);
    const tt = `${j.id}${t("member.page_paren", {text: ln})}\n` + (inPrep ? t("member.page_run_prep_tip", {at: ts(j.start_ts), phase: ph.label}) : t("member.page_run_started_used", {at: ts(j.start_ts), dur: dur(j.elapsed_min * 60)}))
      + (jGpuTxt ? "\n" + t("member.page_run_gpu_occ", {gpus: jGpuTxt}) : "")
      + (jVd?.tip ? `\n${jVd.tip}` : "")
      + (!inPrep && j.progress ? "\n" + t("member.page_job_prog", {cur: j.progress[0], tot: j.progress[1]}) : "")
      + (!inPrep && sp.length >= 2 ? "\n" + t("member.page_run_spd_tip_line", {now: f1(j.rate_per_min, 1), dur: dur(NOW - sp[0][0]), mean: f1(avg(sp.map(p => p[1])), 1)}) : "")
      + (inPrep ? "" : j.hold ? holdLine(j) || "\n" + t("member.page_run_hold_def") : j.suspended ? "\n" + t("member.page_run_susp_tip") : j.eta_source ? "\n" + t("member.page_run_eta_tip", {at: ts(j.eta_ts), src: j.eta_source}) : "")
      + (j.artifact_dir ? "\n" + t("member.page_job_art", {dir: j.artifact_dir}) : "")
      + (j.last_line ? "\n" + j.last_line : "");
    const right = inPrep ? `<span style="color:var(--warn)">${esc(t("member.page_run_prep_r", {phase: ph.label}))}</span>` : j.hold ? `<span style="color:var(--warn)">⏸ ${esc(t("member.page_run_waited_plain", {dur: dur(j.elapsed_min * 60)}))}</span>` : j.suspended ? `<span style="color:var(--warn)">⏸ ${esc(t("member.page_run_susp_r", {at: tsNear(j.log_mtime)}))}</span>`
      : j.overrun_min ? `<span style="color:var(--warn)">${esc(t("member.page_run_ovr_plain", {dur: dur(j.overrun_min * 60)}))}</span>` : `${t("member.page_run_left", {dur: `<b>${dur(j.remaining_min * 60)}</b>`})} · ${tsNear(j.eta_ts)}`;
    const mgTag = jGpuTxt ? ` <span class="sm mut num">[${esc(jGpuTxt)}]</span>` : "";
    const unbalTag = jVd?.unbalanced ? ` <span class="badge b-warn tag-sm">${esc(t("member.page_unbalanced"))}</span>` : "";
    const ltBtn = pageJobLogTailBtn(j, l, {cls: "jr-lt"});
    return `<div class="jr" ${tip(tt)}><span class="mono ell">${esc(barName(j))}${mgTag}${unbalTag}</span><span class="sm mut ell hide-sm">${esc(ln)}</span>
      ${segBar([{w: (j.hold || inPrep ? 0 : f) * 100, bg: j.suspended ? "var(--muted)" : c, cls: j.overrun_min ? "ovr" : ""}], {cls: "meter", style: "margin:0"})}
      <span class="sm num ell" style="text-align:right">${right}</span>${ltBtn}</div>`;
  };
  let s = "";
  for (const [k, js] of by) {
    const g = GROUPS[k], ends = js.filter(j => !j.hold).map(j => j.eta_ts).filter(Boolean), first = ends.length ? Math.min(...ends) : null;   // 占位任务的放行不算“结束”
    const gt = t("member.page_rgrp_tip", {name: g ? g.label : t("member.page_ungrouped_tip"), n: js.length}) + (ends.length ? "\n" + t("member.page_rgrp_ends", {first: ts(first), last: ts(Math.max(...ends))}) : "")
      + "\n" + t("member.page_rgrp_lanes", {list: [...new Set(js.map(lane).map(l => laneName(l, D.hosts)))].join(t("member.page_list_sep"))});
    s += `<details class="rgrp" data-rg="${esc(k)}" ${closed.includes(k) ? "" : "open"}><summary ${tip(gt)}><span class="dot" style="background:${g ? g.color : "var(--faint)"}"></span>
      <b class="ell">${esc(g ? g.label : t("member.page_ungrouped"))}</b><span class="sm mut nw">${esc(t("member.page_rgrp_run_n", {n: js.length}) + (first ? t("member.page_rgrp_first", {at: tsNear(first)}) : ""))}</span></summary><div class="rjobs">${js.map(row).join("")}</div></details>`;
  }
  const idle = D.lanes.filter(l => l.unfinished && !run.some(j => j.lane === l.id));
  if (idle.length) {
    const KN = {returned: t("member.page_kn_ret"), paused: t("member.page_kn_paused"), holding: t("member.page_st_hold_run"), alive: t("member.page_st_queued"), waiting: t("member.page_kn_wait"), unstarted: t("member.page_kn_unstart"), managed: t("member.page_st_queued"), gone: t("member.page_kn_gone"), done: t("member.page_kn_done")};
    const cnt = {}; for (const l of idle) cnt[KN[laneKind(l)]] = (cnt[KN[laneKind(l)]] || 0) + 1;
    const bad = idle.some(l => laneKind(l) === "gone");
    s += `<div class="sm" style="margin-top:6px;color:${bad ? "var(--bad)" : "var(--muted)"}" ${tip(idle.map(l => `${laneName(l, D.hosts)}${t("member.page_colon")}${laneState(l)}`).join("\n"))}>${esc(t("member.page_idle_lanes", {n: idle.length, detail: Object.entries(cnt).map(([k, n]) => `${k} ${n}`).join(" · ")}))}</div>`;
  }
  return s;
}

// 运行中任务的速度小图：浅底、计划项颜色的面积，标题写明是什么、看的哪段时间，右边是现在与这段的平均
function speedTile(j, sp) {
  const t0 = sp[0][0], mean = avg(sp.map(p => p[1])), unit = t("member.page_spd_unit");
  return `<div class="mini" style="margin-top:5px;padding:4px 9px 3px" ${tip(t("member.page_spd_tip", {dur: dur(NOW - t0), mean: f1(mean, 1), min: f1(Math.min(...sp.map(p => p[1])), 1), max: f1(Math.max(...sp.map(p => p[1])), 1)}))}>
    <div class="row sm"><span class="mut nw">${esc(t("member.page_spd_hdr", {dur: dur(NOW - t0)}))}</span><span class="sp"></span>
      <span class="num nw">${t("member.page_spd_now", {val: `<b>${f1(j.rate_per_min, 1)}</b>`})} <span class="mut">${esc(t("member.page_spd_mean", {val: f1(mean, 1)}))}</span></span></div>
    ${chart({series: [{name: "", color: gcolor(j.group), pts: sp}], t0, t1: NOW, H: 26, mean: true, fmt: v => f1(v, 1) + " " + unit})}</div>`;
}

/* ---------- 资源小图 ---------- */
function resourcesCardInner() {
  const hrs = LS.get("rw", 6), t0 = NOW - hrs * 3600;
  const tile = (label, val, ch, tt) => `<div class="mini" ${tt ? tip(tt) : ""}><div class="row sm"><span class="mut ell">${label}</span><span class="sp"></span><b class="num nw">${val}</b></div>${ch}</div>`;
  const line = (pts, ymax, fmt, o = {}) => chart({series: [{name: "", color: o.color || "var(--accent)", pts}], t0, t1: NOW, ymax, fmt, thr: o.thr});
  const block = (head, chips, tiles, pool = "") => `<div class="hgrp"${pool ? ` data-pool="${esc(pool)}"` : ""}><div class="row hhd"><b class="nw">${head}</b><span class="chips">${chips.join("")}</span></div><div class="minis">${tiles.join("")}</div></div>`;
  const out = [];
  // 每台主机一组：组头放状态与小标签（温度功耗、检查、本项目存储），组内小图不再重复主机名
  for (const h of D.hosts) {
    if (h.pool) continue;                              // 算力池（#24）：没有 GPU 与挂载点，车道在下面照常列
    if (h.returned) {
      if (!retShown(h)) continue;                      // 已还、任务都跑完了：顶栏收成「已还 N 台」
      const ls = D.lanes.filter(l => l.host === h.id), via = ls.find(l => l.read_via)?.read_via;
      out.push(`<div class="hgrp"><div class="row hhd mut"><b class="nw"><span class="cdot" style="background:var(--faint)"></span> ${esc(h.label)}</b>
        <span class="sm">${esc(t("member.page_res_ret", {at: ts(h.returned)}) + (ls.length ? (via ? t("member.page_res_ret_via", {via}) : t("member.page_res_ret_frozen")) : ""))}</span></div></div>`);
      continue;
    }
    const H = HIST(h.id), cg = h.cgroup || {}, gp = h.gpus || [], tiles = [], chips = [];
    if (gp.length) {
      const series = gp.map((g, k) => ({name: gp.length > 1 ? "GPU" + g.index : "", color: CC[k % CC.length], pts: H.filter(r => r.busy && r.busy[k] != null).map(r => [r.t, r.busy[k]])}));
      const U = utilText(utilAvg(gp.map(g => gpuBusy(h, g.index)), gp.map(g => g.util)));
      tiles.push(tile(t(gp.length > 1 ? "member.page_res_gpu_n" : "member.page_res_gpu", {n: gp.length}), `${U.big}${U.span ? `<span class="mut" style="font-weight:400"> ${esc(U.span)}</span>` : ""}`, chart({series, t0, t1: NOW, ymax: 100, fmt: v => f1(v, 0) + "%"}),
        U.tip + "\n" + t("member.page_res_gpu_curve") + "\n\n" + gp.map(g => g.backend === "mps"
          ? t("member.page_res_mps_tip", {idx: g.index, name: g.name || "Apple Silicon (MPS)"})
          : `GPU${g.index} ${g.name}  ${utilText(gpuBusy(h, g.index), g.util).big}  ${f1(g.temp, 0)}°C  ${f1(g.power, 0)}/${f1(g.power_limit, 0)} W`).join("\n")));
      const tot = sum(gp.map(g => g.mem_total)) / 1024;     // 显存探针给的是 MiB
      const uInfos = gp.map(g => ({g, u: gpuUnacctInfo(null, g)}));
      const unacctG = uInfos.filter(x => x.u.active);
      const anyExtPaused = unacctG.some(x => x.u.isExternal && x.u.paused);
      const anyUnavailPaused = unacctG.some(x => x.u.isUnavailable && x.u.paused);
      const unsplitBadges = gpuUnsplitBadges(unacctG.map(x => x.u), t("member.page_res_proc_hidden"));
      const anyUnavail = unacctG.some(x => x.u.isUnavailable);
      const unacctTip = unacctG.map(x => `GPU${x.g.index} ${x.u.tip.split("\n")[0] || x.u.line}`).join("\n");
      const procTip = (h.gpu_procs || []).map(p => {
        const mem = f1((p.mem || 0) / 1024);
        return p.pid != null ? `PID ${p.pid}  ${mem} GiB  ${(p.cmd || "").slice(0, 60)}` : `${gpuProcName(p)}  ${mem} GiB`;
      }).join("\n");
      const vBadge = anyExtPaused
        ? ` <span class="badge b-warn">${esc(t("member.page_res_ext_gpu"))}</span>`
        : anyUnavailPaused
          ? ` <span class="badge b-mute">${esc(t("member.page_res_qfail_paused"))}</span>`
          : unsplitBadges || (anyUnavail
              ? ` <span class="badge b-mute">${esc(t("member.page_res_qfail"))}</span>`
              : "");
      const memVal = f1(sum(gp.map(g => g.mem_used)) / 1024, 1) + " GiB" + vBadge;
      const mpsOnly = gp.every(g => g.backend === "mps");
      tiles.push(tile(`${t(mpsOnly ? "member.page_res_mps_vram" : "member.page_res_vram")} · ${f1(tot, 0)} GiB`, memVal,
        line(H.filter(r => r.mem).map(r => [r.t, sum(r.mem) / 1024]), tot, v => f1(v) + " GiB"),
        [unacctTip, procTip || (mpsOnly ? t("member.page_res_mps_mem_note") : unacctTip ? "" : t("member.page_no_gpu_proc"))].filter(Boolean).join("\n")));
      // 8 卡等高密主机（> 4 卡）收拢温度/功耗为单个汇总芯片，防 .hhd .chips 平铺撑爆标题行（#889）；悬停列出全卡明细
      if (gp.length > 4 && !mpsOnly) {
        const temps = gp.map(g => finiteNum(g.temp)).filter(v => v != null);
        const pwrs = gp.map(g => finiteNum(g.power)).filter(v => v != null);
        const tRng = temps.length ? (Math.round(Math.min(...temps)) === Math.round(Math.max(...temps)) ? `${f1(temps[0], 0)}°C` : `${f1(Math.min(...temps), 0)}–${f1(Math.max(...temps), 0)}°C`) : "—";
        const pRng = pwrs.length ? (Math.round(Math.min(...pwrs)) === Math.round(Math.max(...pwrs)) ? `${f1(pwrs[0], 0)}W` : `${f1(Math.min(...pwrs), 0)}–${f1(Math.max(...pwrs), 0)}W`) : "—";
        const gModel = gpuModelSummary(gp, {singleCount: true});
        const allTip = gp.map(g => t("member.page_res_gpu_all_tip", {idx: g.index, name: g.name || "", temp: f1(g.temp, 0), pwr: f1(g.power, 0), plim: f1(g.power_limit, 0), used: f1((g.mem_used || 0) / 1024, 1), tot: f1((g.mem_total || 0) / 1024, 0)})).join("\n");
        chips.push(`<span class="chip num" ${tip(allTip)}>${esc(t("member.page_res_gpu_sum_chip", {model: gModel || t("member.page_n_gpus_compact", {n: gp.length}), temp: tRng, pwr: pRng}))}</span>`);
      } else {
        for (const g of gp) {
          if (g.backend === "mps") chips.push(`<span class="chip">${esc(g.name || "Apple Silicon (MPS)")}</span>`);
          else chips.push(`<span class="chip">${gp.length > 1 ? "GPU" + g.index + " " : ""}${f1(g.temp, 0)}°C · ${f1(g.power, 0)} W</span>`);
        }
      }
    }
    const cv = cpuView(h);
    if (cv.has) tiles.push(tile(cv.quota ? t("member.page_res_cpu_q", {q: Number.isInteger(cv.quota) ? cv.quota : f1(cv.quota, 1)}) : "CPU",
      `<span style="${cv.level ? `color:var(--${cv.level})` : ""}">${esc(cv.short)}${cv.thrStr ? ` · ${esc(cv.thrStr)}` : ""}</span>`,
      line(H.filter(r => r.cpu_pct != null).map(r => [r.t, Math.min(100, Math.max(0, r.cpu_pct))]), 100, v => f1(v, 0) + "%", {color: "var(--cpu)"}), cv.tip));
    if (cg.mem_rss || cg.mem_used) tiles.push(tile(t("member.page_res_ram") + (cg.mem_limit ? " · " + f1(cg.mem_limit / GIB, 0) + " GiB" : ""), f1((cg.mem_rss || 0) / GIB, 1) + " GiB",
      line(H.filter(r => r.ram).map(r => [r.t, r.ram / GIB]), 0, v => f1(v) + " GiB"), t("member.page_res_ram_tip", {rss: f1((cg.mem_rss || 0) / GIB), used: f1((cg.mem_used || 0) / GIB)})));
    const isEph = isEphemeralHost(h);
    for (const m of h.mounts || []) {     // 采集给的是 GB（历史曲线也是），换成 GiB
      const low = m.min_gb != null && m.avail_gb < m.min_gb;
      const kindNote = m.kind === "cloud" ? "\n" + t("member.page_res_mnt_cloud_tip") : m.kind === "local" ? "\n" + t("member.page_res_mnt_local_tip") : "";
      const mLabel = esc(m.label) + (m.kind === "cloud" ? esc(t("member.page_res_mnt_cloud")) : m.kind === "local" && isEph ? esc(t("member.page_res_mnt_local")) : "");
      tiles.push(tile(mLabel, `<span style="${low ? "color:var(--bad)" : ""}">${esc(t("member.page_res_free_gib", {free: f1(m.avail_gb)}))}</span>`,
        line(H.filter(r => r.disk && r.disk[m.path] != null).map(r => [r.t, r.disk[m.path]]), 0, v => t("member.page_res_free_gib", {free: f1(v)}), {color: low ? "var(--bad)" : "var(--muted)", thr: m.min_gb != null ? m.min_gb : null}),
        `${m.path}\n${t("member.page_res_mnt_tip", {tot: f1(m.total_gb, 0), pct: f1(m.used_pct, 1)})}${m.min_gb != null ? t("member.page_res_mnt_min", {min: f1(m.min_gb, 0)}) : ""}${kindNote}`));
    }
    for (const c of h.checks || []) {
      const col = c.state === "ok" ? "var(--ok)" : c.state === "fail" ? "var(--faint)" : "var(--line)";
      chips.push(`<span class="chip" ${tip([c.out, ...(c.detail || [])].filter(Boolean).join("\n") || t("member.page_res_no_out"))}><span class="cdot" style="background:${col}"></span> ${esc(c.label)}${t("member.page_colon")}${esc(t(c.state === "ok" ? "member.page_yes" : c.state === "fail" ? "member.page_no" : "member.page_na"))}</span>`);
    }
    // 共享盘各服务器挂的是同一块，只在第一台非临时非独立主机上写一次；独立主机按各自本地工作盘显示；本地临时按主机
    const sg = D.storage || {}, wd = isEph ? null : sg.standalone?.[h.id];
    const firstShared = D.hosts.find(x => !x.pool && !isEphemeralHost(x) && !sg.standalone?.[x.id]);
    const sh = !isEph && !wd && h === firstShared ? sg.dirs || [] : [], loc = isEph ? null : sg.local?.[h.id], lb = loc ? (loc.cache || 0) + (loc.scratch || 0) : 0;
    if (wd || sh.length || loc) chips.push(storageChip(sg, sh, loc, lb, wd));
    const st = hostState(h, NOW), opL = !h.ok && !isEph ? hostOpLabel(h) : "";
    const tagsHtml = hostTags(h, {now: NOW}), exHtml = expiryHtml(h, NOW);
    const head = `<span class="cdot" style="background:${st.dot}" ${tip(st.tip)}></span> ${esc(h.label)} ${hostStateBadge(h, NOW)}${tagsHtml ? " " + tagsHtml : ""}${outOfScopeBadge(h)}${exHtml ? ` <span class="sm mut">· ${exHtml}</span>` : ""}${h.stale ? ` <span class="sm${opL ? " mut" : ""}"${opL ? "" : ' style="color:var(--bad)"'}>${esc(t("member.page_res_stale", {at: ts(h.last_ok)}))}</span>` : ""}`;
    out.push(block(head, chips, tiles.length ? tiles : [`<div class="sm mut">${esc(t("member.page_no_data"))}</div>`], h.pool_label || ""));
  }
  const resBanner = D.lite && D.lite_meta?.history_omitted
    ? (RES_STATE.err
      ? `<div class="res-loading sm" role="alert"><span class="jdet-err">${esc(t("member.page_res_load_err", {msg: RES_STATE.err}))}</span><button type="button" class="btn" data-res-retry>${esc(t("member.page_retry"))}</button></div>`
      : !RES_STATE.loaded ? `<div class="res-loading sm mut" role="status">${esc(t("member.page_res_loading"))}</div>` : "")
    : (D.lite && RES_STATE.err
      ? `<div class="res-loading sm" role="alert"><span class="jdet-err">${esc(t("member.page_res_load_err", {msg: RES_STATE.err}))}</span><button type="button" class="btn" data-res-retry>${esc(t("member.page_retry"))}</button></div>` : "");
  return `<div class="card" id="res-sec" style="margin-top:10px"><div class="row"><span class="hd">${esc(t("member.page_res_title"))}</span>${helpTip("p_resources")}<span class="sm mut hide-sm">${esc(t("member.page_res_sub"))}</span><span class="sp"></span>
    <div class="seg">${[6, 24].map(v => `<button data-rw="${v}" class="${v === hrs ? "on" : ""}">${esc(t("member.page_res_hrs", {n: v}))}</button>`).join("")}</div></div>
    ${resBanner}${out.length ? out.join("") : `<div class="sm mut" style="margin-top:8px">${esc(t("member.page_res_empty"))}</div>`}</div>`;
}
function resourcesCard() {
  const open = !!SS.get("resOpen", false);
  // 嵌在工作台里时主机资源与主机页重复，默认收起；独立项目页主机数 ≥ 4 时也默认折叠，并提示告警台数（#259）；折叠态懒渲染跳过重型 SVG 构建（#519）
  if (EMBED) return `<details class="res" ${open ? "open" : 'data-lazy="res"'}><summary>${esc(t("member.page_res_fold_embed"))}</summary><div class="lazy-body">${open ? resourcesCardInner() : ""}</div></details>`;
  const activeHosts = D.hosts.filter(h => !h.pool && (!h.returned || retShown(h)));
  if (activeHosts.length >= 4) {
    const hostWarn = h => ((!h.ok || !!h.stale) && !hostOpLabel(h)) || !!cpuView(h).level
      || (h.mounts || []).some(m => m.min_gb != null && m.avail_gb < m.min_gb)
      || (h.gpus || []).some(g => { const u = gpuUnacctInfo(null, g); return u.isExternal && u.paused; });
    const warnHosts = activeHosts.filter(h => !h.returned && hostWarn(h));
    const wtxt = warnHosts.length
      ? ` · <span style="color:var(--bad)">${esc(t("member.page_res_fold_warn", {n: warnHosts.length, names: warnHosts.slice(0, 3).map(h => hostShort(h)).join(t("member.page_list_sep")) + (warnHosts.length > 3 ? t("member.page_etc") : "")}))}</span>`
      : "";
    return `<details class="res" ${open ? "open" : 'data-lazy="res"'}><summary>${t("member.page_res_fold_n", {n: activeHosts.length})}${wtxt}${esc(t("member.page_res_fold_hint"))}</summary><div class="lazy-body">${open ? resourcesCardInner() : ""}</div></details>`;
  }
  return resourcesCardInner();
}

// 项目根下一个目录的叫法（storage.dirs 的 name）：「.」是项目根本层的文件，空串是还没拆开时的整个项目目录（collect.dir_name 同一口径）
const dirName = n => n === "." ? t("member.page_dir_root") : n || t("member.page_dir_all");
// 「资源」里本项目的存储一格（项目快照的 storage，disk.project_storage，#53）：共享盘上本项目的合计与近 24 小时增量（涨得快时标色，同 disk: 告警），
// 悬停按项目根下的一级目录列占用与增量，再列近来写得多的任务（跑的期间本项目目录净增，同期本项目别的任务也算在内）；本地盘这台的缓存与单格临时
function storageChip(sg, sh, loc, lb, wd) {
  if (wd) {
    const gOn = !!wd.disk_gate?.on;
    const lines = [t("member.page_st_wd_hdr", {root: wd.root}),
      t("member.page_st_wd_used", {b: GB(wd.b), d24: dGB(wd.d24)}),
      t("member.page_st_wd_free", {free: GB(wd.free), tot: GB(wd.total), warn: wd.warn_gb, stop: wd.stop_gb})];
    if (gOn) lines.push(t("member.page_st_wd_gate", {why: wd.disk_gate.why || t("member.page_st_wd_gate_def")}));
    if (wd.reclaimable?.length) lines.push(t("member.page_st_wd_recl", {list: wd.reclaimable.map(x => `${x.u || x.path} ${GB(x.b)} GiB`).join(t("member.page_list_sep"))}));
    if (loc) lines.push(t("member.page_st_wd_loc", {cache: f1((loc.cache || 0) / GIB, 2), scratch: f1((loc.scratch || 0) / GIB, 2)}));
    const label = t("member.page_st_wd_chip", {b: GB(wd.b), free: Math.round((wd.free || 0) / GIB)}) + (gOn ? t("member.page_st_wd_gate_sfx") : "");
    return `<span class="chip" ${tip(lines.join("\n"))}${gOn || wd.low ? ` style="color:var(--bad);font-weight:600"` : ""}>${esc(label)}</span>`;
  }
  const dirs = [...sh].sort((a, b) => (b.b || 0) - (a.b || 0)), jobs = (sg.jobs || []).filter(j => j.wait || Math.abs(j.b) >= GIB).slice(0, 6);
  const lines = [];
  if (sh.length) {
    lines.push(t("member.page_st_sh_hdr", {roots: (sg.roots || []).join(t("member.page_list_sep")) || t("member.page_st_proj_dir")}),
      ...dirs.map(d => t("member.page_st_sh_dir", {name: dirName(d.name), b: GB(d.b), d24: dGB(d.d24), d7: dGB(d.d7), at: ts(d.t)})),
      ...(sg.gone || []).filter(g => g.d7).map(g => t("member.page_st_sh_gone", {name: dirName(g.name), d7: dGB(g.d7)})));
    if (sg.pending) lines.push(t("member.page_st_sh_pending", {n: sg.pending}));
    if (jobs.length) lines.push("", t("member.page_st_sh_jobs_hdr"),
      ...jobs.map(j => t("member.page_st_sh_job", {name: j.name, b: dGB(j.b)}) + (j.top?.[0] && j.top[0][1] > 0 ? t("member.page_paren", {text: `${dirName(j.top[0][0])} ${dGB(j.top[0][1])}`}) : "") + (j.wait ? t("member.page_st_sh_wait") : "") + t("member.page_st_sh_end", {at: ts(j.t1)})));
    if (sg.free != null) lines.push("", t("member.page_st_sh_free", {free: GB(sg.free)}) + (sg.eta != null ? t("member.page_st_sh_eta", {days: sg.eta}) : "") + t("member.page_st_sh_where", {where: t(ME && !ME.admin ? "member.page_my_servers" : "member.page_team_servers")}));
  }
  if (loc) lines.push(t("member.page_st_loc_tip", {cache: f1((loc.cache || 0) / GIB, 2), scratch: f1((loc.scratch || 0) / GIB, 2)}));
  const d24 = sg.d24 && Math.abs(sg.d24) >= GIB ? t("member.page_st_d24", {d24: dGB(sg.d24)}) : "";
  const label = sh.length ? t("member.page_st_sh_chip", {b: GB(sg.b)}) + d24 + (lb >= GIB ? t("member.page_st_loc_sfx", {lb: f1(lb / GIB, 1)}) : "") : t("member.page_st_loc_chip", {lb: f1(lb / GIB, 1)});
  return `<span class="chip" ${tip(lines.join("\n"))}${sg.burst ? ` style="color:var(--warn);font-weight:600"` : ""}>${esc(label)}</span>`;
}

function resCardFolded() {
  if (!D) return false;
  if (EMBED) return true;
  return D.hosts.filter(h => !h.pool && (!h.returned || retShown(h))).length >= 4;
}
function resAreaActive() {
  if (FRAME_DESTROYED || !LIVE || !D?.lite || !frameVisible()) return false;
  if (KPI_OPEN === "gpu" || KPI_OPEN === "cpu") return true;
  if (RES_STATE.tlVisible) return true;
  const det = document.querySelector?.("details.res");
  if (det) return !!det.open && RES_STATE.active;
  if (resCardFolded()) return !!SS.get("resOpen", false) && RES_STATE.active;
  return RES_STATE.active;
}
function shouldFetchResources(force = false) {
  if (FRAME_DESTROYED || !LIVE || !D?.lite || !D?.revisions?.resources) return false;
  if (!force && !resAreaActive()) return false;
  if (!force && !RES_STATE.loaded && !D.lite_meta?.history_omitted) return false;
  if (!force && RES_STATE.loaded && (RES_STATE.rev === D.revisions.resources || RES_STATE.fetchedForRev === D.revisions.resources)) return false;
  if (!force && RES_STATE.errRev === D.revisions.resources) return false;
  if (RES_STATE.loading && RES_STATE.inflightRev === D.revisions.resources) return false;
  return true;
}
async function loadResources({force = false} = {}) {
  if (!shouldFetchResources(force)) return false;
  const projId = D.id, reqRev = D.revisions.resources;
  const seq = ++RES_STATE.reqSeq;
  RES_STATE.loading = true;
  RES_STATE.inflightRev = reqRev;
  if (!RES_STATE.loaded) etagClear("resources.json");
  try {
    const res = await etagFetch("resources.json", "resources.json", FRAME_AC ? {signal: FRAME_AC.signal} : undefined, () => !FRAME_DESTROYED && seq === RES_STATE.reqSeq && D?.id === projId);
    if (FRAME_DESTROYED || res.stale || seq !== RES_STATE.reqSeq || D?.id !== projId) return false;
    RES_STATE.loading = false;
    RES_STATE.inflightRev = null;
    RES_STATE.err = null;
    RES_STATE.errRev = null;
    if (res.notModified) {
      RES_STATE.loaded = true;
      RES_STATE.rev = reqRev;
      RES_STATE.fetchedForRev = reqRev;
      return false;
    }
    const body = res.body || {};
    if (body.id && body.id !== projId) { RES_STATE.errRev = reqRev; return false; }
    RES_STATE.history = Array.isArray(body.history) ? body.history : [];
    RES_STATE.history_step = body.history_step ?? null;
    RES_STATE.util_hourly = body.util_hourly || {};
    RES_STATE.cpu_hourly = body.cpu_hourly || {};
    RES_STATE.rev = body.resources_rev || reqRev;
    RES_STATE.fetchedForRev = reqRev;
    RES_STATE.loaded = true;
    rebuildHist(D);
    if (TL.d) PENDING = true;
    else if (RES_STATE.active || KPI_OPEN === "gpu" || KPI_OPEN === "cpu") redraw();
    else drawTimeline();
    return true;
  } catch (e) {
    if (FRAME_DESTROYED || FRAME_AC?.signal?.aborted || seq !== RES_STATE.reqSeq || D?.id !== projId) return false;
    RES_STATE.loading = false;
    RES_STATE.inflightRev = null;
    RES_STATE.err = e?.message || String(e);
    RES_STATE.errRev = reqRev;
    if (!RES_STATE.loaded) etagClear("resources.json");
    if (TL.d) PENDING = true;
    else if (RES_STATE.active || KPI_OPEN === "gpu" || KPI_OPEN === "cpu") redraw();
    return false;
  }
}
function maybeLoadResources(opts) {
  if (FRAME_DESTROYED || !LIVE || !D?.lite) return;
  if (shouldFetchResources(!!opts?.force)) loadResources(opts);
}
function scheduleTlResLoad() {
  if (FRAME_DESTROYED || !LIVE || !D?.lite || !D?.revisions?.resources || !frameVisible()) return;
  if (!D.lite_meta?.history_omitted && !RES_STATE.loaded) return;
  if (RES_STATE.tlIdleQueued || RES_STATE.loading) return;
  const run = () => {
    RES_STATE.tlIdle = 0;
    RES_STATE.tlIdleKind = "";
    RES_STATE.tlIdleQueued = false;
    if (FRAME_DESTROYED || !LIVE || !D?.lite || !frameVisible()) return;
    RES_STATE.tlVisible = true;
    maybeLoadResources();
  };
  RES_STATE.tlIdleQueued = true;
  if (typeof requestIdleCallback === "function") {
    RES_STATE.tlIdleKind = "ric";
    RES_STATE.tlIdle = requestIdleCallback(run, {timeout: 300});
  } else {
    RES_STATE.tlIdleKind = "micro";
    Promise.resolve().then(run);
  }
}
function syncResourcesObserver() {
  if (FRAME_DESTROYED || !LIVE || !D?.lite || !D?.revisions?.resources || !frameVisible()) {
    disconnectResObserver();
    cancelTlResIdle();
    return;
  }
  const folded = resCardFolded() && !SS.get("resOpen", false);
  if (folded) {
    if (RES_STATE.tlVisible) { disconnectResObserver(); maybeLoadResources(); return; }
    if (!D.lite_meta?.history_omitted && !RES_STATE.loaded) { disconnectResObserver(); return; }
    const tlEl = document.getElementById("tlbox");
    if (!tlEl) { disconnectResObserver(); return; }
    if (typeof IntersectionObserver !== "function") {
      // 无 IntersectionObserver 时仅内嵌可见时间线走微任务补拉，避免抢跑独立页 >=4 机折叠测试契约
      if (EMBED && tlEl.clientWidth > 0) scheduleTlResLoad();
      return;
    }
    if (RES_STATE.io && RES_STATE.ioEl === tlEl) return;
    disconnectResObserver();
    RES_STATE.ioEl = tlEl;
    RES_STATE.io = new IntersectionObserver(entries => {
      if (!entries.some(x => x.isIntersecting) || FRAME_DESTROYED || !frameVisible()) return;
      disconnectResObserver();
      RES_STATE.tlVisible = true;
      scheduleTlResLoad();
    });
    RES_STATE.io.observe(tlEl);
    return;
  }
  cancelTlResIdle();
  if (RES_STATE.active) { disconnectResObserver(); maybeLoadResources(); return; }
  if (!D.lite_meta?.history_omitted && !RES_STATE.loaded) return;
  if (typeof IntersectionObserver !== "function") {
    Promise.resolve().then(() => {
      if (FRAME_DESTROYED || !LIVE || !D?.lite || !frameVisible() || RES_STATE.active) return;
      if (resCardFolded() && !SS.get("resOpen", false)) return;
      RES_STATE.active = true;
      maybeLoadResources();
    });
    return;
  }
  const el = document.getElementById("res-sec");
  if (!el) return;
  if (RES_STATE.io && RES_STATE.ioEl === el) return;
  disconnectResObserver();
  RES_STATE.ioEl = el;
  RES_STATE.io = new IntersectionObserver(entries => {
    if (!entries.some(x => x.isIntersecting) || FRAME_DESTROYED || !frameVisible()) return;
    disconnectResObserver();
    RES_STATE.active = true;
    maybeLoadResources();
  });
  RES_STATE.io.observe(el);
}

/* ---------- 任务明细（默认折叠；在线轻投影走 jobs.json 分页） ---------- */
const JDET_INIT = 12, JDET_STEP = 50, JDET_PAGE_LIMIT = 12;
const JDET_ORDER = {running: 0, failed: 1, queued: 2, unknown: 3, done: 4};
const JDET_STATUSES = ["active", "all", "running", "queued", "failed", "unknown", "done"];
const jdetStatusFromPref = v => (v === "open" ? "active" : JDET_STATUSES.includes(v) ? v : "active");
let JDET_NET = {
  projectId: D?.id || "",
  lane: "",
  status: jdetStatusFromPref(LS.get("filter", "open")),
  group: LS.get("gfilter", ""),
  q: SS.get("jq", ""),
  offset: 0,
  limit: JDET_PAGE_LIMIT,
  total: null,
  hasMore: false,
  items: [],
  jobsRev: null,
  inflightRev: null,
  loaded: false,
  loading: false,
  err: null,
  reqSeq: 0,
  queryKey: "",
  focus: null,
  focusIdx: null,
  focusNote: "",
  focusHlKey: "",
  revRetries: 0,
};
let JQ_NET_T = 0;
function resetJobsNetState(pid = "") {
  clearTimeout(JQ_NET_T); JQ_NET_T = 0;
  JDET_NET.projectId = pid;
  JDET_NET.lane = "";
  JDET_NET.status = jdetStatusFromPref(LS.get("filter", "open"));
  JDET_NET.group = LS.get("gfilter", "");
  JDET_NET.q = SS.get("jq", "");
  JDET_NET.offset = 0;
  JDET_NET.limit = JDET_PAGE_LIMIT;
  JDET_NET.total = null;
  JDET_NET.hasMore = false;
  JDET_NET.items = [];
  JDET_NET.jobsRev = null;
  JDET_NET.inflightRev = null;
  JDET_NET.loaded = false;
  JDET_NET.loading = false;
  JDET_NET.err = null;
  JDET_NET.reqSeq += 1;
  JDET_NET.queryKey = "";
  JDET_NET.focus = null;
  JDET_NET.focusIdx = null;
  JDET_NET.focusNote = "";
  JDET_NET.focusHlKey = "";
  JDET_NET.revRetries = 0;
  etagClear("jobs.json");
}
function jdetNeedsLoad() {
  if (!D?.lite || !LIVE) return false;
  const curRev = D.revisions?.jobs || "";
  const stale = !JDET_NET.loaded || !!(curRev && JDET_NET.jobsRev !== curRev);
  if (!stale) return false;
  return !JDET_NET.loading || JDET_NET.inflightRev !== curRev;
}
function matchJobQ(j, q) {
  if (!q) return true;
  const hay = [j.id, j.artifact_dir, j.last_line, j.fail_reason].filter(Boolean).join("\n").toLowerCase();
  return hay.includes(q);
}
function matchJob(j, filt, gf, q) {
  return !j?.dep_ref && (!gf || j.group === gf) && (filt === "all" || (filt === "failed" ? j.status === "failed" : j.status !== "done")) && matchJobQ(j, q);
}
function jobDetailsCounts(gf, q) {
  const base = D.jobs.filter(j => !j.dep_ref && (!gf || j.group === gf) && matchJobQ(j, q));
  return {
    open: base.filter(j => j.status !== "done").length,
    all: base.length,
    failed: base.filter(j => j.status === "failed").length,
  };
}
function jobOutCell(j, runIdx) {
  if (j.status === "failed") {
    const code = j.rc ?? j.killed;
    if (j.fail_reason) {
      const t = j.last_line && j.last_line !== j.fail_reason ? `${j.fail_reason}\n${j.last_line}` : j.fail_reason;
      return {txt: j.fail_reason, tip: t, cls: "jdet-err"};
    }
    if (code != null) {
      const head = t("member.page_jdet_exit", {code});
      const txt = j.last_line ? `${head} · ${j.last_line}` : head;
      return {txt, tip: j.last_line ? `${head}\n${j.last_line}` : head, cls: "jdet-err"};
    }
  }
  if (j.status === "queued") {
    const dep = j.after?.length ? j.after : j.wait?.length ? j.wait : null;   // 写了的依赖只取还没满足的（#587）
    const stale = afterStaleInfo(j, runIdx);
    if (dep) {
      const txt = t("member.page_after_wait", {list: afterText(dep, D.id)});
      const tp = t("member.page_job_wait_after", {list: afterText(dep, D.id, 99)});
      return stale
        ? {txt: `${txt} · ${t("member.page_job_after_stale_tag")}`, tip: `${tp}\n${afterStaleTip(stale, j.plan_start_ts)}`, cls: "mut"}
        : {txt, tip: tp, cls: "mut"};
    }
  }
  const drMeta = typeof colabDriveResultMeta === "function" ? colabDriveResultMeta(j.drive_result) : null;
  if (!j.last_line && drMeta && drMeta.state !== "running") {
    const txt = drMeta.errorText ? `${drMeta.badge} · ${drMeta.errorText}` : drMeta.text;
    const cls = drMeta.level === "bad" ? "jdet-err" : "mut";
    return {txt, tip: txt, cls};
  }
  return {txt: j.last_line || "", tip: j.last_line || "", cls: "mut"};
}
let JDET_OCC_SIG = null;
function runOccSig(ev) {
  const occ = ev?.occ;
  if (!occ || typeof occ !== "object") return "";
  const parts = [];
  for (const h of Object.keys(occ).sort()) {
    const arr = occ[h];
    if (!Array.isArray(arr)) continue;
    for (const x of arr) {
      if (x && x.p && x.n && x.st === "run" && Number.isFinite(x.t1)) parts.push(`${x.p}\0${x.n}\0${x.t1}`);
    }
  }
  parts.sort();
  return parts.join("\u0001");
}
function jobDetailsBody(filt, gf, q, tables) {
  JDET_OCC_SIG = runOccSig(EV);
  const opened = SS.get("open", null), more = SS.get("more", {}), runIdx = buildRunEtaIndex();
  const filterLane = l => {
    const js = jobsOf(l.id).filter(j => matchJob(j, filt, gf, q));
    js.sort((a, b) => JDET_ORDER[a.status] - JDET_ORDER[b.status] || (a.status === "done" ? (b.end_ts || 0) - (a.end_ts || 0) : 0));
    return js;
  };
  const laneBlock = (l, js) => {
    const lc = laneCounts(l);
    const lim = Math.max(JDET_INIT, Number(more[l.id]) || JDET_INIT), hidden = Math.max(0, js.length - lim);
    const nextBatch = Math.min(hidden, JDET_STEP), canFold = lim > JDET_INIT && js.length > JDET_INIT;
    const pager = hidden || canFold ? `<tr class="m-empty"><td colspan="7">${hidden ? `<span class="more" data-more="${esc(l.id)}">${esc(t("member.page_jdet_more", {batch: nextBatch, left: hidden}))}</span>` : ""}${hidden && canFold ? " · " : ""}${canFold ? `<span class="more" data-less="${esc(l.id)}">${esc(t("member.page_jdet_less"))}</span>` : ""}</td></tr>` : "";
    const dlEst = esc(t("member.page_jdet_dl_est")), dlUsed = esc(t("member.page_jdet_dl_used")), dlEnd = esc(t("member.page_jdet_dl_end"));
    const table = `<table class="jdet"><tr class="m-hd"><th>${esc(t("member.page_jdet_th_job"))}</th><th>${esc(t("member.page_jdet_th_st"))}</th><th class="r">${esc(t("member.page_jdet_th_est"))}</th><th class="r">${esc(t("member.page_jdet_th_used"))}</th><th class="r hide-sm">${esc(t("member.page_jdet_th_start"))}</th><th class="r">${esc(t("member.page_jdet_th_end"))}</th><th class="hide-sm">${esc(t("member.page_jdet_th_out"))}</th></tr>
      ${js.slice(0, lim).map(j => {
        const est = j.dur_min == null ? "—" : j.est_min == null || Math.abs(j.dur_min - j.est_min) > .5
          ? `<span style="border-bottom:1px dotted var(--muted)" ${tip((j.est_min != null ? t("member.page_jdet_est_list", {dur: dur(j.est_min * 60)}) : t("member.page_jdet_est_none")) + t("member.page_jdet_est_src", {src: j.dur_src}))}>${dur(j.dur_min * 60)}</span>` : dur(j.est_min * 60);
        const prog = j.status === "running" && j.progress ? ` <span class="sm num mut nw">${j.progress[0]}/${j.progress[1]}</span>` : "";
        const jHostGpus = hostOf(j.host || l.host)?.gpus || [];
        const jGpuBadge = (j.gpus?.length > 1 || (j.gpu_n != null && j.gpu_n !== 1))
          ? ` <span class="badge b-mute tag-sm num">${esc(gpuIndexText(j, jHostGpus))}</span>` : "";
        const jMultiGpu = (jobGpuCount(j) || 0) > 1;
        const jVdCompact = jMultiGpu ? vramDistHtml(j, jHostGpus, {compact: true}) : "";
        const out = jobOutCell(j, runIdx);
        const ltBtn = pageJobLogTailBtn(j, l);
        const drHtml = typeof colabDriveResultHtml === "function" ? colabDriveResultHtml(j, {compact: true}) : "";
        return `<tr id="job-${esc(j.id)}" class="${j.status === "running" ? "run" : ""}"><td class="mono"><span class="dot" style="background:${gcolor(j.group)}"></span> ${esc(j.id)}${jGpuBadge}${ltBtn ? ` ${ltBtn}` : ""}${jVdCompact ? `<div class="sm jdet-vram">${jVdCompact}</div>` : ""}${drHtml}${j.artifact_dir ? `<div class="sm mut ell jdet-art" ${tip(t("member.page_job_art", {dir: j.artifact_dir}))}>${esc(t("member.page_jdet_art", {dir: j.artifact_dir}))}</div>` : ""}</td>
        <td>${badge(...stOf(j))}${prog}${j.host ? ` <span class="sm mut nw">${esc(awayText(j))}</span>` : ""}</td><td class="r" data-label="${dlEst}">${est}</td><td class="r" data-label="${dlUsed}">${j.actual_min != null ? dur(j.actual_min * 60) : j.elapsed_min != null ? dur(j.elapsed_min * 60) : "—"}</td>
        <td class="r hide-sm">${tsNear(jobT0(j))}</td><td class="r" data-label="${dlEnd}">${tsNear(jobT1(j))}</td><td class="mono ${out.cls} ell hide-sm" style="max-width:340px" ${out.tip ? tip(out.tip) : ""}>${esc(out.txt)}</td></tr>`; }).join("")}
      ${pager}</table>`;
    if (tables) tables.set(l.id, table);
    return `<details class="lane" data-lane="${esc(l.id)}" data-mk="lane:${esc(l.id)}" ${opened ? (opened.includes(l.id) ? "open" : "") : "open"}><summary><b>${esc(laneName(l, D.hosts))}</b> <span class="sm mut">${esc(laneGroups(jobsOf(l.id)).map(gshort).map(g => g + " · ").join("") + t("member.page_jdet_lane_done", {done: lc.done, total: lc.total}))}</span></summary>
      <div class="scroll"${tables ? " data-own" : ""}>${tables ? "" : table}</div></details>`;
  };
  const actL = D.lanes.filter(l => !l.done_lane), doneL = D.lanes.filter(l => l.done_lane);
  const foldDone = doneL.length && (actL.length || doneL.length > 3);
  const topList = (foldDone ? actL : D.lanes).map(l => [l, filterLane(l)]);
  const shownTop = topList.filter(([, js]) => js.length > 0);
  const doneList = foldDone ? doneL.map(l => [l, filterLane(l)]) : [];
  const shownDone = doneList.filter(([, js]) => js.length > 0);
  const hiddenLanes = (topList.length - shownTop.length) + (doneList.length - shownDone.length);
  if (!shownTop.length && !shownDone.length) {
    return `<div class="sm mut jdet-empty">${esc(t("member.page_jdet_empty") + (q || filt !== "all" || gf ? t("member.page_jdet_empty_hint") : ""))}</div>`;
  }
  let s = shownTop.map(([l, js]) => laneBlock(l, js)).join("");
  if (shownDone.length) {
    const doneCnt = sum(shownDone.map(([, js]) => js.length));
    s += `<details class="dlane-more" ${SS.get("dlaneOpen", false) ? "open" : ""} data-mk="done" style="margin-top:6px"><summary class="sm mut" style="cursor:pointer;padding:4px 0">${esc(t("member.page_jdet_done_more", {lanes: shownDone.length, jobs: doneCnt}))}</summary>${shownDone.map(([l, js]) => laneBlock(l, js)).join("")}</details>`;
  }
  if (hiddenLanes > 0) s += `<div class="sm mut jdet-hide-note">${esc(t("member.page_jdet_hidden_lanes", {n: hiddenLanes}))}</div>`;
  return s;
}
// 车道表格独立比对，单个任务进度变化时其余表格不进模板解析和节点遍历。
function patchJobTables(body, tables) {
  if (!body || !tables?.size) return;
  for (const lane of body.querySelectorAll("details.lane")) {
    const box = lane.querySelector(".scroll"), html = tables.get(lane.dataset.lane);
    if (!box || html == null) continue;
    if (box._table !== html) { morphHtml(box, html); box._table = html; }
  }
}
function groupFilterHtml(gf) {
  if (!D.groups.length) return "";
  if (D.groups.length > 5) {
    return filterMenu({
      key: "gfilt",
      prefix: t("member.page_grp_title"),
      allLabel: t("member.page_tl_hf_all", {n: D.groups.length}),
      value: gf,
      active: !!gf,
      options: [
        {value: "", label: t("member.page_jdet_all_grp_n", {n: D.groups.length})},
        ...D.groups.map(g => ({value: g.id, label: g.label, dot: g.color, search: `${g.label} ${g.id}`})),
      ],
      open: FMENU === "gfilt",
      ariaLabel: t("member.page_jdet_gfilt_aria"),
      searchPlaceholder: t("member.page_jdet_gfilt_search"),
    });
  }
  return `<div class="gfilt"><button data-g="" class="${gf ? "" : "on"}">${esc(t("member.page_jdet_all_grp"))}</button>${D.groups.map(g => `<button data-g="${esc(g.id)}" class="${gf === g.id ? "on" : ""}"><span class="dot" style="background:${esc(g.color)}"></span>${esc(g.label)}</button>`).join("")}</div>`;
}
function jdetLaneObj(laneId) {
  return (D?.lanes || []).find(x => x.id === laneId) || {id: laneId, label: laneId, host: ""};
}
function jdetLaneLabel(laneId) {
  const l = jdetLaneObj(laneId);
  return laneName(l, D.hosts);
}
function jdetStatusFilterHtml(cur) {
  return `<div class="seg jdet-status">${JDET_STATUSES.map(k =>
    `<button type="button" data-jstatus="${k}" class="${k === cur ? "on" : ""}" aria-pressed="${k === cur ? "true" : "false"}">${esc(t("member.page_jdet_st_" + k))}</button>`
  ).join("")}</div>`;
}
function jdetLaneFilterHtml(laneVal) {
  const lanes = D?.lanes || [];
  if (lanes.length <= 1) return "";
  if (lanes.length > 5) {
    return filterMenu({
      key: "jlane",
      prefix: t("member.page_jdet_lane_pfx"),
      allLabel: t("member.page_jdet_lane_all_n", {n: lanes.length}),
      value: laneVal,
      active: !!laneVal,
      options: [
        {value: "", label: t("member.page_jdet_lane_all_n", {n: lanes.length})},
        ...lanes.map(l => ({value: l.id, label: laneName(l, D.hosts), search: `${l.id} ${laneName(l, D.hosts)} ${l.queue || ""}`})),
      ],
      open: FMENU === "jlane",
      ariaLabel: t("member.page_jdet_lane_aria"),
      searchPlaceholder: t("member.page_jdet_lane_search"),
    });
  }
  return `<div class="gfilt" role="group" aria-label="${esc(t("member.page_jdet_lane_aria"))}"><button type="button" data-jlane="" class="${laneVal ? "" : "on"}">${esc(t("member.page_jdet_lane_all"))}</button>${lanes.map(l =>
    `<button type="button" data-jlane="${esc(l.id)}" class="${laneVal === l.id ? "on" : ""}">${esc(laneName(l, D.hosts))}</button>`
  ).join("")}</div>`;
}
function jdetNetRowHtml(j, idx, runIdx) {
  const l = jdetLaneObj(j.lane);
  const dlEst = esc(t("member.page_jdet_dl_est")), dlUsed = esc(t("member.page_jdet_dl_used")), dlEnd = esc(t("member.page_jdet_dl_end"));
  const est = j.dur_min == null ? "—" : j.est_min == null || Math.abs(j.dur_min - j.est_min) > .5
    ? `<span style="border-bottom:1px dotted var(--muted)" ${tip((j.est_min != null ? t("member.page_jdet_est_list", {dur: dur(j.est_min * 60)}) : t("member.page_jdet_est_none")) + t("member.page_jdet_est_src", {src: j.dur_src}))}>${dur(j.dur_min * 60)}</span>` : dur(j.est_min * 60);
  const prog = j.status === "running" && j.progress ? ` <span class="sm num mut nw">${j.progress[0]}/${j.progress[1]}</span>` : "";
  const jHostGpus = hostOf(j.host || l.host)?.gpus || [];
  const jGpuBadge = (j.gpus?.length > 1 || (j.gpu_n != null && j.gpu_n !== 1))
    ? ` <span class="badge b-mute tag-sm num">${esc(gpuIndexText(j, jHostGpus))}</span>` : "";
  const jMultiGpu = (jobGpuCount(j) || 0) > 1;
  const jVdCompact = jMultiGpu ? vramDistHtml(j, jHostGpus, {compact: true}) : "";
  const out = jobOutCell(j, runIdx);
  const ltBtn = pageJobLogTailBtn(j, l);
  const drHtml = typeof colabDriveResultHtml === "function" ? colabDriveResultHtml(j, {compact: true}) : "";
  const key = `${j.lane}\0${j.id}`;
  const isHl = !!JDET_NET.focusHlKey && JDET_NET.focusHlKey === key && (JDET_NET.focusIdx == null || JDET_NET.focusIdx - JDET_NET.offset === idx);
  const cls = [j.status === "running" ? "run" : "", isHl ? "hl" : ""].filter(Boolean).join(" ");
  const laneSub = (D.lanes || []).length > 1 ? `<div class="sm mut ell jdet-lane">${esc(laneName(l, D.hosts))}</div>` : "";
  return `<tr id="job-${esc(j.lane)}-${esc(j.id)}" data-jidx="${idx}" data-job-lane="${esc(j.lane)}" data-job-id="${esc(j.id)}"${cls ? ` class="${cls}"` : ""}>`
    + `<td class="mono"><span class="dot" style="background:${gcolor(j.group)}"></span> ${esc(j.id)}${jGpuBadge}${ltBtn ? ` ${ltBtn}` : ""}${laneSub}${jVdCompact ? `<div class="sm jdet-vram">${jVdCompact}</div>` : ""}${drHtml}${j.artifact_dir ? `<div class="sm mut ell jdet-art" ${tip(t("member.page_job_art", {dir: j.artifact_dir}))}>${esc(t("member.page_jdet_art", {dir: j.artifact_dir}))}</div>` : ""}</td>`
    + `<td>${badge(...stOf(j))}${prog}${j.host ? ` <span class="sm mut nw">${esc(awayText(j))}</span>` : ""}</td><td class="r" data-label="${dlEst}">${est}</td><td class="r" data-label="${dlUsed}">${j.actual_min != null ? dur(j.actual_min * 60) : j.elapsed_min != null ? dur(j.elapsed_min * 60) : "—"}</td>`
    + `<td class="r hide-sm">${tsNear(jobT0(j))}</td><td class="r" data-label="${dlEnd}">${tsNear(jobT1(j))}</td><td class="mono ${out.cls} ell hide-sm" style="max-width:340px" ${out.tip ? tip(out.tip) : ""}>${esc(out.txt)}</td></tr>`;
}
function jdetNetBodyHtml() {
  JDET_OCC_SIG = runOccSig(EV);
  const parts = [];
  if (JDET_NET.focusNote) parts.push(`<div class="sm mut jdet-note" role="status">${esc(JDET_NET.focusNote)}</div>`);
  if (JDET_NET.err) {
    parts.push(`<div class="sm jdet-note" role="alert"><span class="jdet-err">${esc(t("member.page_jdet_load_err", {msg: JDET_NET.err}))}</span><button type="button" class="btn" data-jretry>${esc(t("member.page_retry"))}</button></div>`);
  }
  if (!JDET_NET.loaded && JDET_NET.loading) {
    parts.push(`<div class="sm mut jdet-empty" role="status">${esc(t("member.page_jdet_loading"))}</div>`);
    return parts.join("");
  }
  if (!JDET_NET.loaded) {
    if (!JDET_NET.err) parts.push(`<div class="sm mut jdet-empty" role="status">${esc(t("member.page_jdet_loading"))}</div>`);
    return parts.join("");
  }
  const items = JDET_NET.items || [], total = JDET_NET.total ?? 0;
  if (!items.length) {
    const filtered = !!(JDET_NET.q.trim() || JDET_NET.status !== "all" || JDET_NET.group || JDET_NET.lane);
    parts.push(`<div class="sm mut jdet-empty">${esc(t("member.page_jdet_empty") + (filtered ? t("member.page_jdet_empty_hint") : ""))}</div>`);
    if (JDET_NET.offset > 0) {
      parts.push(`<div class="jdet-pager"><span class="sm mut num">${esc(t("member.page_jdet_page_zero"))}</span><span class="sp"></span><button type="button" class="btn" data-jpage="prev"${JDET_NET.loading ? " disabled" : ""}>${esc(t("member.page_jdet_prev"))}</button></div>`);
    }
    return parts.join("");
  }
  const runIdx = buildRunEtaIndex();
  const table = `<div class="scroll"><table class="jdet jdet-net"><tr class="m-hd"><th>${esc(t("member.page_jdet_th_job"))}</th><th>${esc(t("member.page_jdet_th_st"))}</th><th class="r">${esc(t("member.page_jdet_th_est"))}</th><th class="r">${esc(t("member.page_jdet_th_used"))}</th><th class="r hide-sm">${esc(t("member.page_jdet_th_start"))}</th><th class="r">${esc(t("member.page_jdet_th_end"))}</th><th class="hide-sm">${esc(t("member.page_jdet_th_out"))}</th></tr>${items.map((j, i) => jdetNetRowHtml(j, i, runIdx)).join("")}</table></div>`;
  const from = JDET_NET.offset + 1, to = Math.min(JDET_NET.offset + items.length, total);
  const pages = Math.max(1, Math.ceil(total / JDET_NET.limit));
  const cur = Math.min(pages, Math.floor(JDET_NET.offset / JDET_NET.limit) + 1);
  const rangeTxt = total > 0 ? t("member.page_jdet_page_range", {from, to, total}) : t("member.page_jdet_page_zero");
  const pager = `<div class="jdet-pager"><span class="sm mut num">${esc(rangeTxt)}</span>${JDET_NET.loading ? `<span class="sm mut">${esc(t("member.page_jdet_loading"))}</span>` : ""}<span class="sp"></span><button type="button" class="btn" data-jpage="prev"${JDET_NET.offset <= 0 || JDET_NET.loading ? " disabled" : ""}>${esc(t("member.page_jdet_prev"))}</button><span class="sm mut num">${esc(t("member.page_jdet_page_num", {cur, pages}))}</span><button type="button" class="btn" data-jpage="next"${!JDET_NET.hasMore || JDET_NET.loading ? " disabled" : ""}>${esc(t("member.page_jdet_next"))}</button></div>`;
  parts.push(table, pager);
  return parts.join("");
}
function jdetQueryKey({lane, status, group, q, offset, limit, focus}) {
  return JSON.stringify([D?.id || "", lane || "", status || "active", group || "", (q || "").trim(), offset || 0, limit || JDET_PAGE_LIMIT, focus?.lane || "", focus?.id || ""]);
}
function highlightFocusedJobRow(lane, id) {
  const body = document.getElementById("jdet-body");
  if (!body) return;
  const rows = body.querySelectorAll?.("tr[data-job-id]") || [];
  let row = null;
  if (JDET_NET.focusIdx != null) {
    const localIdx = JDET_NET.focusIdx - JDET_NET.offset;
    for (const r of rows) {
      if (Number(r.dataset?.jidx) === localIdx && r.dataset?.jobLane === lane && r.dataset?.jobId === id) { row = r; break; }
    }
  }
  if (!row) {
    for (const r of rows) {
      if (r.dataset?.jobLane === lane && r.dataset?.jobId === id) { row = r; break; }
    }
  }
  if (!row) return;
  row.classList?.add?.("hl");
  row.scrollIntoView?.({block: "center"});
  const key = `${lane}\0${id}`;
  pgTimeout(() => {
    if (JDET_NET.focusHlKey === key) JDET_NET.focusHlKey = "";
    row.classList?.remove?.("hl");
  }, 2500);
}
async function loadJobsPage({focus = null, allowRelax = false, silent = false, forceRev = null} = {}) {
  if (FRAME_DESTROYED || !LIVE || !D?.lite) return false;
  const projId = D.id;
  const lane = JDET_NET.lane || "", status = JDET_NET.status || "active", group = JDET_NET.group || "", q = (JDET_NET.q || "").trim();
  const offset = Math.max(0, Number(JDET_NET.offset) || 0), limit = Math.max(1, Math.min(200, Number(JDET_NET.limit) || JDET_PAGE_LIMIT));
  const reqRev = forceRev != null ? forceRev : (D.revisions?.jobs ?? JDET_NET.jobsRev ?? "");
  const qKey = jdetQueryKey({lane, status, group, q, offset, limit, focus});
  if (qKey !== JDET_NET.queryKey || forceRev != null) etagClear("jobs.json");
  const qs = new URLSearchParams();
  qs.set("offset", String(offset));
  qs.set("limit", String(limit));
  if (status) qs.set("status", status);
  if (lane) qs.set("lane", lane);
  if (group) qs.set("group", group);
  if (q) qs.set("q", q);
  if (focus?.lane && focus?.id) { qs.set("focus_lane", focus.lane); qs.set("focus_id", focus.id); }
  if (reqRev) qs.set("rev", String(reqRev));
  const seq = ++JDET_NET.reqSeq;
  JDET_NET.loading = true;
  JDET_NET.inflightRev = reqRev || "";
  JDET_NET.err = null;
  if (!silent) patchJobDetails();
  try {
    const res = await etagFetch("jobs.json?" + qs.toString(), "jobs.json", FRAME_AC ? {signal: FRAME_AC.signal} : undefined, () => !FRAME_DESTROYED && seq === JDET_NET.reqSeq && D?.id === projId);
    if (FRAME_DESTROYED || res.stale || seq !== JDET_NET.reqSeq || D?.id !== projId) return false;
    JDET_NET.loading = false;
    JDET_NET.inflightRev = null;
    if (res.notModified) {
      JDET_NET.loaded = true;
      if (reqRev) JDET_NET.jobsRev = reqRev;
      JDET_NET.queryKey = qKey;
      if (!silent) patchJobDetails();
      return false;
    }
    const body = res.body || {};
    if (body.id && body.id !== projId) return false;
    if (body.rev_mismatch) {
      const nextRev = body.jobs_rev || "";
      JDET_NET.items = [];
      JDET_NET.loaded = false;
      JDET_NET.jobsRev = nextRev || null;
      etagClear("jobs.json");
      if (JDET_NET.revRetries < 2) {
        JDET_NET.revRetries += 1;
        if (nextRev && D.revisions?.jobs !== nextRev) poll();
        return loadJobsPage({focus, allowRelax, silent, forceRev: nextRev});
      }
      JDET_NET.revRetries = 0;
    } else {
      JDET_NET.revRetries = 0;
    }
    const total = Number(body.total) || 0;
    const items = Array.isArray(body.items) ? body.items : [];
    const nextOff = Math.max(0, Number(body.offset) || 0);
    if (!focus && nextOff > 0 && !items.length && total > 0) {
      JDET_NET.offset = Math.floor((total - 1) / limit) * limit;
      return loadJobsPage({silent, forceRev: body.jobs_rev || reqRev});
    }
    JDET_NET.items = items;
    JDET_NET.total = total;
    JDET_NET.offset = nextOff;
    JDET_NET.limit = Math.max(1, Number(body.limit) || limit);
    JDET_NET.hasMore = !!body.has_more;
    JDET_NET.jobsRev = body.jobs_rev || reqRev || null;
    JDET_NET.loaded = true;
    JDET_NET.err = null;
    JDET_NET.queryKey = jdetQueryKey({lane, status, group, q, offset: nextOff, limit: JDET_NET.limit, focus: null});
    if (focus?.lane && focus?.id) {
      if (body.focus_index != null && Number(body.focus_index) >= 0) {
        JDET_NET.focus = null;
        JDET_NET.focusIdx = Number(body.focus_index);
        JDET_NET.focusHlKey = `${focus.lane}\0${focus.id}`;
        patchJobDetails();
        highlightFocusedJobRow(focus.lane, focus.id);
        return true;
      }
      if (allowRelax && (JDET_NET.lane || JDET_NET.status !== "all" || JDET_NET.group || JDET_NET.q.trim())) {
        GF_AUTO_ALL = false;
        JDET_NET.lane = "";
        JDET_NET.status = "all";
        JDET_NET.group = "";
        JDET_NET.q = "";
        JDET_NET.offset = 0;
        LS.set("gfilter", "");
        SS.set("jq", "");
        const inp = document.querySelector?.("[data-jq]");
        if (inp) inp.value = "";
        JDET_NET.focusNote = t("member.page_jdet_focus_relaxed");
        return loadJobsPage({focus, allowRelax: false});
      }
      JDET_NET.focus = null;
      JDET_NET.focusIdx = null;
      JDET_NET.focusHlKey = "";
      JDET_NET.focusNote = t("member.page_jdet_focus_miss", {id: focus.id, lane: jdetLaneLabel(focus.lane)});
      patchJobDetails();
      return false;
    }
    JDET_NET.focusIdx = null;
    patchJobDetails();
    return true;
  } catch (e) {
    if (FRAME_DESTROYED || FRAME_AC?.signal?.aborted || seq !== JDET_NET.reqSeq || D?.id !== projId) return false;
    JDET_NET.loading = false;
    JDET_NET.inflightRev = null;
    JDET_NET.err = e?.message || String(e);
    etagClear("jobs.json");
    patchJobDetails();
    return false;
  }
}
function focusJob(lane, id) {
  if (!id) return false;
  const det = document.querySelector("details.jobs");
  if (D?.lite && LIVE) {
    if (det) { det.open = true; SS.set("jobsOpen", true); hydrateLazy(det, true); }
    else { SS.set("jobsOpen", true); render(); }
    JDET_NET.focusNote = "";
    const curRev = D.revisions?.jobs || "";
    const localIdx = JDET_NET.loaded && (!curRev || JDET_NET.jobsRev === curRev)
      ? JDET_NET.items.findIndex(x => (!lane || x.lane === lane) && x.id === id) : -1;
    if (localIdx >= 0) {
      const hit = JDET_NET.items[localIdx];
      JDET_NET.focus = null;
      JDET_NET.focusIdx = JDET_NET.offset + localIdx;
      JDET_NET.focusHlKey = `${hit.lane}\0${hit.id}`;
      patchJobDetails();
      highlightFocusedJobRow(hit.lane, hit.id);
      return true;
    }
    const targetLane = lane || (tlJobsOf(D).find(x => x.id === id && !x.dep_ref)?.lane || "");
    JDET_NET.focus = {lane: targetLane, id};
    JDET_NET.revRetries = 0;
    loadJobsPage({focus: {lane: targetLane, id}, allowRelax: true});
    return true;
  }
  const j = (lane ? D.jobs.find(x => x.lane === lane && x.id === id && !x.dep_ref) : null) || D.jobs.find(x => x.id === id && !x.dep_ref);
  if (!j) return false;
  if (j.status === "done" && LS.get("filter", "open") !== "all") LS.set("filter", "all");
  GF_AUTO_ALL = false;
  LS.set("gfilter", "");
  SS.set("jq", "");
  const filt = LS.get("filter", "open");
  const laneJobs = jobsOf(j.lane).filter(x => matchJob(x, filt, "", ""))
    .sort((a, b) => JDET_ORDER[a.status] - JDET_ORDER[b.status] || (a.status === "done" ? (b.end_ts || 0) - (a.end_ts || 0) : 0));
  const idx = laneJobs.findIndex(x => x.id === id);
  if (idx >= JDET_INIT) {
    const m = SS.get("more", {});
    m[j.lane] = Math.max(Number(m[j.lane]) || JDET_INIT, JDET_INIT + Math.ceil((idx + 1 - JDET_INIT) / JDET_STEP) * JDET_STEP);
    SS.set("more", m);
  }
  const o = new Set(SS.get("open", D.lanes.map(l => l.id))); o.add(j.lane); SS.set("open", [...o]);
  if (D.lanes.find(l => l.id === j.lane)?.done_lane) SS.set("dlaneOpen", true);
  SS.set("jobsOpen", true); render();
  const row = document.getElementById("job-" + id);
  if (row) {
    for (let p = row.closest?.("details"); p; p = p.parentElement?.closest?.("details")) p.open = true;
    row.classList.add("hl"); row.scrollIntoView({block: "center"}); pgTimeout(() => row.classList.remove("hl"), 2500);
  }
  return true;
}
window.focusJobDetail = focusJob;
function patchJobDetails() {
  const body = document.getElementById("jdet-body"); if (!body) return;
  if (D?.lite && LIVE) {
    for (const b of document.querySelectorAll("[data-jstatus]")) {
      const on = b.dataset.jstatus === JDET_NET.status;
      b.classList.toggle("on", on);
      b.setAttribute?.("aria-pressed", on ? "true" : "false");
    }
    const lWrap = document.getElementById("jdet-lfilt");
    if (lWrap && (D.lanes || []).length > 5) {
      lWrap.innerHTML = jdetLaneFilterHtml(JDET_NET.lane);
      if (FMENU === "jlane") placeOpenFilterMenu();
    } else {
      if (FMENU === "jlane") clearStaleFilterMenu();
      for (const b of document.querySelectorAll("[data-jlane]")) b.classList.toggle("on", (b.dataset.jlane || "") === JDET_NET.lane);
    }
    const gWrap = document.getElementById("jdet-gfilt");
    if (gWrap && D.groups.length > 5) {
      gWrap.innerHTML = groupFilterHtml(JDET_NET.group);
      if (FMENU === "gfilt") placeOpenFilterMenu();
    } else {
      if (FMENU === "gfilt") clearStaleFilterMenu();
      for (const b of document.querySelectorAll("[data-g]")) b.classList.toggle("on", (b.dataset.g || "") === JDET_NET.group);
    }
    syncGroupRowState();
    const clr = document.querySelector("[data-jq-clear]");
    if (clr) clr.style.display = JDET_NET.q ? "" : "none";
    morphHtml(body, jdetNetBodyHtml());
    invalidateSection(body);
    tipCheck();
    return;
  }
  const gf = LS.get("gfilter", ""), jq = SS.get("jq", ""), q = jq.trim().toLowerCase();
  const filt = effectiveJobFilter(gf, q);
  const cnt = jobDetailsCounts(gf, q);
  const labels = {open: t("member.page_jdet_f_open", {n: cnt.open}), all: t("member.page_tl_hf_all", {n: cnt.all}), failed: t("member.page_jdet_f_fail", {n: cnt.failed})};
  for (const [k, v] of Object.entries(labels)) {
    const b = document.querySelector(`[data-f="${k}"]`);
    if (b) { b.textContent = v; b.classList.toggle("on", k === filt); }
  }
  const gWrap = document.getElementById("jdet-gfilt");
  if (gWrap && D.groups.length > 5) {
    gWrap.innerHTML = groupFilterHtml(gf);
    if (FMENU === "gfilt") placeOpenFilterMenu();
  } else {
    if (FMENU === "gfilt") clearStaleFilterMenu();
    for (const b of document.querySelectorAll("[data-g]")) b.classList.toggle("on", (b.dataset.g || "") === gf);
  }
  syncGroupRowState();
  const clr = document.querySelector("[data-jq-clear]");
  if (clr) clr.style.display = jq ? "" : "none";
  const tables = MORPH_OK ? new Map() : null;
  morphHtml(body, jobDetailsBody(filt, gf, q, tables));
  patchJobTables(body, tables);
  invalidateSection(body);
  tipCheck();
}
function jobDetailsInner(tables) {
  if (D?.lite && LIVE) {
    const gFiltHtml = D.groups.length ? `<div id="jdet-gfilt">${groupFilterHtml(JDET_NET.group)}</div>` : "";
    const lFiltHtml = (D.lanes || []).length > 1 ? `<div id="jdet-lfilt">${jdetLaneFilterHtml(JDET_NET.lane)}</div>` : "";
    return `<div class="row" style="flex-wrap:wrap;gap:8px;margin-top:6px">${jdetStatusFilterHtml(JDET_NET.status)}`
      + `<div class="jsearch"><input type="search" data-jq value="${esc(JDET_NET.q)}" placeholder="${esc(t("member.page_jdet_search_ph"))}" aria-label="${esc(t("member.page_jdet_search_aria"))}"><button type="button" class="jsearch-x" data-jq-clear title="${esc(t("member.page_jdet_clear"))}" aria-label="${esc(t("member.page_jdet_clear"))}" style="${JDET_NET.q ? "" : "display:none"}">×</button></div>`
      + `${lFiltHtml}${gFiltHtml}</div>`
      + `<div id="jdet-body">${jdetNetBodyHtml()}</div>`;
  }
  const gf = LS.get("gfilter", ""), jq = SS.get("jq", ""), q = jq.trim().toLowerCase();
  const filt = effectiveJobFilter(gf, q);
  const cnt = jobDetailsCounts(gf, q);
  const gFiltHtml = D.groups.length ? `<div id="jdet-gfilt">${groupFilterHtml(gf)}</div>` : "";
  return `<div class="row" style="flex-wrap:wrap;gap:8px;margin-top:6px"><div class="seg">${[["open", t("member.page_jdet_f_open", {n: cnt.open})], ["all", t("member.page_tl_hf_all", {n: cnt.all})], ["failed", t("member.page_jdet_f_fail", {n: cnt.failed})]].map(([k, v]) =>
    `<button data-f="${k}" class="${k === filt ? "on" : ""}">${esc(v)}</button>`).join("")}</div>
    <div class="jsearch"><input type="search" data-jq value="${esc(jq)}" placeholder="${esc(t("member.page_jdet_search_ph"))}" aria-label="${esc(t("member.page_jdet_search_aria"))}"><button type="button" class="jsearch-x" data-jq-clear title="${esc(t("member.page_jdet_clear"))}" aria-label="${esc(t("member.page_jdet_clear"))}" style="${jq ? "" : "display:none"}">×</button></div>
    ${gFiltHtml}</div>
    <div id="jdet-body">${jobDetailsBody(filt, gf, q, tables)}</div>`;
}
function jobDetails(tables) {
  const sumN = D.lite && D.lite_meta ? (Number(D.lite_meta.jobs_total) || 0) : realJobsOf(D).length;
  if (!sumN) return "";
  const open = !!SS.get("jobsOpen", false);
  return `<details class="jobs" ${open ? "open" : 'data-lazy="jobs"'}><summary>${esc(t("member.page_jdet_sum", {n: sumN}))}</summary><div class="lazy-body">${open ? jobDetailsInner(tables) : ""}</div></details>`;
}
function hydrateLazy(det, skipNet = false) {
  const kind = det?.dataset?.lazy;
  if (!kind) return false;
  det.removeAttribute?.("data-lazy");
  const box = det.querySelector?.(".gdl, .lazy-body");
  if (!box) return false;
  invalidateSection(det);
  if (kind === "gdone") box.innerHTML = groupsDoneRowsHtml();
  else if (kind === "res") {
    if (D?.lite && LIVE) RES_STATE.active = true;
    box.innerHTML = chartSection("res", resourcesCardInner);
    if (D?.lite && LIVE && !skipNet) maybeLoadResources();
  }
  else if (kind === "jobs") {
    const tables = MORPH_OK ? new Map() : null;
    box.innerHTML = jobDetailsInner(tables);
    patchJobTables(box, tables);
    if (D?.lite && LIVE && !skipNet && jdetNeedsLoad()) loadJobsPage();
  }
  return true;
}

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
function invalidateSection(el) {
  const sec = sections.get(el.closest?.("[data-sec]")?.dataset.sec);
  if (sec) sec.html = null;     // 懒展开、搜任务等直接修改了区内内容，下次不能按旧串跳过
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
function render() {
  if (FRAME_DESTROYED) return;
  const app = document.getElementById("app");
  chartIds.clear();
  if (!D) {
    disconnectResObserver();
    TL.box = null; TL.pb = null; TLH = {};
    DEPH.id = DEPH.ch = DEPH.pos = DEPH.edges = null;
    sections.clear();
    if (KPI_OPEN) closeKpi();
    hideTip();
    for (const id of Object.keys(CH)) delete CH[id];
    app.textContent = t("member.page_no_data");
    return;
  }
  if (!D.lanes.length) {
    DEPH.id = DEPH.ch = DEPH.pos = DEPH.edges = null;
  }
  const lanes = D.lanes.length > 0, tables = MORPH_OK ? new Map() : null;
  const doneList = D.groups.length ? groupsDoneList() : null;
  patchSections(app, {
    ann: EMBED ? "" : announceBannerHtml(D.announcements, {snap: D, inProjectPage: true}),
    top: topline(),
    push: projectPushBanner(),
    kpi: chartSection("", kpis),
    tl: timelineCard(),
    cols: D.groups.length || lanes ? `<div class="cols${colsStack(doneList) ? " stack" : ""}">${groupsCard(doneList)}${lanes ? chartSection("run", runningCard) : ""}</div>` : "",
    res: chartSection("res", resourcesCard),
    jobs: jobDetails(tables),
    foot: `<p class="sm mut" style="margin-top:14px">${esc(t(LIVE ? "member.page_foot_live" : "member.page_foot_offline", {refresh: D.refresh, interval: D.interval}))}</p>`,
  });
  if (tables?.size) patchJobTables(document.getElementById("jdet-body"), tables);
  for (const id of Object.keys(CH)) if (!chartIds.has(id)) delete CH[id];
  if (KPI_OPEN) renderKpiModal(true);
  drawTimeline();
  refreshProjectTip();
  syncResourcesObserver();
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
  const t = e.target.closest("[data-tl],[data-tz],[data-tlall],[data-tldep],[data-tlhf],[data-tlmode],[data-rw],[data-rv],[data-f],[data-g],[data-jstatus],[data-jlane],[data-jpage],[data-jretry],[data-res-retry],[data-gid],[data-more],[data-less],[data-jq-clear],[data-pool-jump],[data-now],[data-ack-nw],[data-tlkey],[data-gsq],rect.j");
  if (!t) { if (e.target.closest?.("#tlbox")) depHover(null); return; }      // 点时间线空白处：取消依赖高亮（触屏）
  if (t.matches("[data-ack-nw]")) { ackNoWorkClick(t); return; }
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
    const res = document.querySelector("details.res");
    if (res) { res.open = true; SS.set("resOpen", true); if (D?.lite && LIVE) RES_STATE.active = true; hydrateLazy(res); if (D?.lite && LIVE) maybeLoadResources(); }
    const poolName = t.dataset.poolJump;
    const target = (poolName && [...document.querySelectorAll("#res-sec .hgrp")].find(x => x.dataset.pool === poolName)) || res || document.getElementById("res-sec");
    target?.scrollIntoView?.({behavior: "smooth", block: "start"});
  }
  else if (t.matches("[data-tl],[data-tz],[data-tlkey]")) {
    if ((t.dataset.tl === "7d" || t.dataset.tl === "all") && !TL_FULL_HIST.loading && TL_FULL_HIST.errRev) {
      TL_FULL_HIST.errRev = null;
      TL_FULL_HIST.errAt = 0;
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
function setData(d) {
  const prevId = D?.id || "";
  const switched = !!(d?.id && prevId && d.id !== prevId);
  if (switched) {
    resetResState(d.id);
    resetJobsNetState(d.id);
    resetTlFullHist(d.id);
    etagClear("snapshot.json");
  } else if (d?.id) {
    RES_STATE.projectId = d.id;
    JDET_NET.projectId = d.id;
    TL_FULL_HIST.projectId = d.id;
  }
  D = d; NOW = d.generated; GROUPS = Object.fromEntries((d.groups || []).map(g => [g.id, g])); indexJobs(d);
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
  sections.clear();
  rerender();
}
function flushPendingSync(msg = {}) {
  const langMsg = msg.lang || PENDING_SYNC.lang;
  const needTheme = !!msg.theme || PENDING_SYNC.theme;
  PENDING_SYNC.lang = null;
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
  return langRedrew;
}
function abortInflightReads() {
  try { FRAME_AC?.abort?.(); } catch (e) {}
  stopAsyncCollect();
  SNAP_SEQ += 1; SNAP_APPLIED = SNAP_SEQ;
  EV_REQ += 1; EV_INFLIGHT = 0; EV_PROM = null;
  RES_STATE.reqSeq += 1; RES_STATE.loading = false; RES_STATE.inflightRev = null;
  JDET_NET.reqSeq += 1; JDET_NET.loading = false; JDET_NET.inflightRev = null;
  TL_FULL_HIST.reqSeq += 1; TL_FULL_HIST.loading = false; TL_FULL_HIST.inflightRev = null;
}
function destroyPageFrame(reason = "evict") {
  if (FRAME_DESTROYED) return null;
  const saved = reason === "evict" && D ? (saveView(), {scrollY: window.scrollY || 0, tlMode: LS.get("tl", "near")}) : null;
  FRAME_DESTROYED = true;
  FRAME_ACTIVE = false;
  PENDING_SYNC.lang = null;
  PENDING_SYNC.theme = false;
  abortInflightReads();
  POLL_CTL?.dispose?.();
  POLL_CTL = null;
  clearPgTimers();
  clearTimeout(JQ_NET_T); JQ_NET_T = 0;
  if (JQ_T) { if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(JQ_T); JQ_T = 0; }
  clearTimeout(NETT);
  logTailAbort(PG_LT); PG_LT = null;
  if (KPI_OPEN) closeKpi(); else bindKpiViewport(false);
  if (FMENU) closeFilterMenu(false); else bindFilterMenuViewport(false);
  themePopClose(false);
  if (typeof helpTipClose === "function") helpTipClose();
  if (typeof uiVerDispose === "function") uiVerDispose();
  if (typeof tipDispose === "function") tipDispose();
  if (typeof tlDispose === "function") tlDispose();
  if (typeof langDispose === "function") langDispose();
  if (typeof themeDispose === "function") themeDispose();
  announceBind(null);
  disposePageListeners();
  resetResState("");
  resetJobsNetState("");
  resetTlFullHist("");
  PG_DATA_CACHE = null;
  PG_VP_CACHE = {key: "", rows: new Map()};
  HIST_MAP.clear();
  JOBS_BY_LANE.clear();
  ATT_BY_LANE.clear();
  EPH_GRP.clear();
  GROUP_FIN_MAP.clear();
  REAL_JOBS = []; REAL_JOBS_D = null; REAL_JOBS_ARR = null; REAL_JOBS_LEN = -1;
  EV = {events: {}, occ: {}, colors: {}, person_colors: {}};
  sections.clear();
  for (const k of Object.keys(CH)) delete CH[k];
  TLH = {};
  DEPH.id = DEPH.ch = DEPH.pos = DEPH.edges = null;
  etagClear();
  SNAP_SIG = "";
  D = null;
  return saved;
}
window.projectFrameDefer = function projectFrameDefer(kind, payload) {
  if (!EMBED || frameVisible()) return false;
  if (kind === "lang" && payload) PENDING_SYNC.lang = {pref: payload.pref, eff: payload.eff};
  if (kind === "theme") PENDING_SYNC.theme = true;
  return true;
};
window.projectFrame = function projectFrame(msg) {
  if (!msg || typeof msg !== "object") return undefined;
  const type = msg.type;
  if (type === "destroy") return destroyPageFrame(msg.reason || "evict");
  if (FRAME_DESTROYED) return undefined;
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
    const langRedrew = flushPendingSync(msg);
    const shouldPoll = Date.now() - lastPollOk >= 15000;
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
  const seq = ++EV_REQ;
  EV_INFLIGHT = reqDays;
  const p = (async () => {
    try {
      // 提交资格前置到 etagFetch：旧响应绝不推进 ETag，避免正文被丢弃却卡死在 304
      const res = await etagFetch(`events.json?days=${reqDays}`, "events.json", FRAME_AC ? {signal: FRAME_AC.signal} : undefined, () => !FRAME_DESTROYED && seq === EV_REQ);
      if (FRAME_DESTROYED || res.stale || seq !== EV_REQ) return false;
      if (!res.notModified) EV = res.body;
      EVOK = true;
      EV_DAYS = reqDays;
      return !res.notModified;
    } catch (e) {
      if (!FRAME_DESTROYED && !FRAME_AC?.signal?.aborted && seq === EV_REQ) EVOK = false;
      return false; /* 取不到就不标空档原因 */
    } finally {
      if (seq === EV_REQ) { EV_INFLIGHT = 0; EV_PROM = null; }
    }
  })();
  EV_PROM = p;
  return p;
}
function onEventsLoaded(changed) {
  if (!changed) return;
  if (FMENU === "tlhost" && filterMenuStillValid()) { PENDING = true; return; }
  drawTimeline();
  // 若已展开的任务明细依赖的在跑 occ ETA 发生变化，同步更新「推演待更新」等文案
  if (document.getElementById("jdet-body") && runOccSig(EV) !== JDET_OCC_SIG) {
    if (TL.d || editing("jdet-body") || FMENU === "gfilt") PENDING = true;
    else patchJobDetails();
  }
}
function ensureEvents() {
  if (!LIVE || (!EVOK && !EV_INFLIGHT)) return;     // 拖着往前看超出已取的天数时也马上去取、取到就画（#650），不等松手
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
  const seq = ++SNAP_SEQ;
  const was = OFFLINE, gen = NOW, annSnap = JSON.stringify(D?.announcements ?? null);
  const prevJobsRev = D?.revisions?.jobs, prevResRev = D?.revisions?.resources;
  let unchanged = false, bodyChanged = false;
  try {
    const reqOpt = signal || FRAME_AC?.signal ? {signal: signal || FRAME_AC.signal} : undefined;
    const res = await etagFetch(SNAP_POLL_URL, "snapshot.json", reqOpt, () => !FRAME_DESTROYED && seq >= SNAP_APPLIED);
    if (FRAME_DESTROYED || res.stale || seq < SNAP_APPLIED) return;
    SNAP_APPLIED = seq;
    OFFLINE = pollNet(null);
    lastPollOk = Date.now();
    if (res.notModified) {
      unchanged = true;
    } else {
      const prevSig = SNAP_SIG || (D ? JSON.stringify(D) : "");
      const nextSig = JSON.stringify(res.body);
      bodyChanged = nextSig !== prevSig;
      SNAP_SIG = nextSig;
      if (bodyChanged) setData(res.body);
    }
  } catch (e) {
    if (FRAME_DESTROYED || signal?.aborted || FRAME_AC?.signal?.aborted || seq < SNAP_APPLIED) return;
    OFFLINE = pollNet(e, poll);
  }
  if (FRAME_DESTROYED) return;
  if (NOW !== gen || OFFLINE !== was) tellTop();
  const hasNew = !unchanged && (NOW !== gen || bodyChanged);
  const annChanged = !unchanged && JSON.stringify(D?.announcements ?? null) !== annSnap;
  const evMiss = !EVOK && !OFFLINE;                  // 上次事件没取到、这次连上了：补取
  const needDraw = hasNew || annChanged || OFFLINE !== was || PENDING || Date.now() - lastDraw > 60000;
  if (needDraw) {
    if (TL.d) PENDING = true;
    else redraw();
  }
  if (!unchanged && bodyChanged && D?.lite) {
    const jobsRevChanged = prevJobsRev !== D.revisions?.jobs;
    const resRevChanged = prevResRev !== D.revisions?.resources;
    if (jobsRevChanged && JDET_NET.loaded && (document.querySelector?.("details.jobs")?.open || SS.get("jobsOpen", false))) {
      loadJobsPage({silent: true});
    }
    if (jobsRevChanged && tlWantsFullHist()) {
      ensureTlFullHist();
    }
    if (resRevChanged && resAreaActive()) {
      maybeLoadResources();
    }
  }
  // 异步刷新 events.json，到达后仅局部 drawTimeline()，不再串行 await 阻塞快照 UI 更新（#519）
  // occ 与独立事件存储不受本项目 content_rev 覆盖，始终沿用 ETag / 304 独立条件轮询；无变化返回 304 不重绘。
  if (signal) etagClear("events.json");
  if (!OFFLINE || signal || evMiss) loadEvents(evNeedDays(), {force: !!signal}).then(onEventsLoaded);
}
function collectNow(fresh) {
  return triggerAsyncCollect(fresh, () => { rerender(); lastDraw = Date.now(); tellTop(); }, poll);
}
// 嵌在看板里：看板顶栏显示这里的更新时间、采集中与连不上的提示（经 embedState 取），立即采集也由看板调 collectNow
function embedState() { return {now: NOW, offline: OFFLINE, busy: BUSY}; }
function tellTop() { if (EMBED) try { parent.frameChanged?.(); } catch (e) {} }
function syncPageTitle() {
  if (typeof document === "undefined") return;
  document.title = (D?.title ? `${D.title} · ` : "") + "labmon";
}
function onPageLangChange(pref, eff) {
  if (FRAME_DESTROYED) return;
  if (EMBED && !frameVisible()) {
    PENDING_SYNC.lang = {pref: pref ?? langPref(), eff: eff ?? langResolved()};
    return;
  }
  syncPageTitle();
  if (typeof helpTipClose === "function") helpTipClose();
  sections.clear();
  rerender();
}
window.langSyncFromParent = (pref, resolved) => {
  window.projectFrame({type: "sync", lang: {pref, eff: resolved}});
};
announceBind(() => { if (!FRAME_DESTROYED) rerender(); });
langBind((pref, eff) => onPageLangChange(pref, eff));
function first() { syncPageTitle(); render(); window.scrollTo(0, SS.get("scroll", 0)); tellTop(); }
if (LIVE) { first(); POLL_CTL = visPoll(poll, 15000, frameVisible); loadEvents().then(onEventsLoaded); if (D?.lite && SS.get("jobsOpen", false)) loadJobsPage(); }      // 首屏同步渲染不等待 events.json（存储已在快照 storage 中，#509），到达后仅局部重绘时间线
else { first(); pgTimeout(() => { saveView(); location.reload(); }, (D?.refresh || 60) * 1000); }
