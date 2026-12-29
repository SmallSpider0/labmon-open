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
let LEGACY_KEY = D && D.title ? "labmon:" + D.title : "";
let PROJ_PREF_ID = String(D?.id || "").trim() || projectUrlId();
const PROJ_VIEWER = projectViewerKey();
// 热切换项目时通过内部路径基准（PROJ_BASE）路由项目内相对请求，绝不调 history.replaceState 污染父页/浏览器历史栈
let PROJ_BASE = "";
let PROJ_ID = PROJ_PREF_ID;
function resolveProjectBase(projectId, baseUrl) {
  const raw = typeof baseUrl === "string" ? baseUrl.trim() : "";
  if (raw) {
    if (/^(?:\/|\.\.\/)/.test(raw) && !raw.startsWith("//")) {
      return raw.endsWith("/") ? raw : raw + "/";
    }
    try {
      if (typeof location !== "undefined" && location.href) {
        const u = new URL(raw, location.href);
        if (u.origin === location.origin) {
          return u.pathname.endsWith("/") ? u.pathname : u.pathname + "/";
        }
      }
    } catch (e) {}
  }
  if (!projectId) return "";
  return `${apiRootPrefix()}p/${encodeURIComponent(projectId)}/`;
}
const projUrl = rel => (PROJ_BASE ? PROJ_BASE + rel : rel);
function projectStoreKeys(projectId, title = "") {
  const pid = String(projectId || "").trim();
  const leg = title ? "labmon:" + title : "";
  const key = pid
    ? "labmon:p:" + encodeURIComponent(pid) + (PROJ_VIEWER ? ":u:" + encodeURIComponent(PROJ_VIEWER) : "") + ":"
    : (PROJ_VIEWER ? "labmon:" + (title || "") + ":u:" + encodeURIComponent(PROJ_VIEWER) + ":" : leg);
  return {pid, leg, key};
}
let KEY = projectStoreKeys(PROJ_PREF_ID, D?.title || "").key;
function mkSwitchableProjectStore(sto) {
  let inner = mkProjectStore(KEY, LEGACY_KEY, sto);
  return {
    get(k, d) { return inner.get(k, d); },
    set(k, v) { inner.set(k, v); },
    del(k) { inner.del(k); },
    rebind(prefix, legacyPrefix) { inner = mkProjectStore(prefix, legacyPrefix, sto); },
  };
}
const SS = mkSwitchableProjectStore(sessionStorage), LS = mkSwitchableProjectStore(localStorage);
function rebindProjectStores(projectId, title = "") {
  const {pid, leg, key} = projectStoreKeys(projectId, title);
  PROJ_PREF_ID = pid;
  LEGACY_KEY = leg;
  KEY = key;
  SS.rebind(KEY, LEGACY_KEY);
  LS.rebind(KEY, LEGACY_KEY);
}
/* ---------- iframe 统一生命周期资源登记（激活 / 挂起 / 热切 / 延迟同步 / 销毁清理） ---------- */
let FRAME_DESTROYED = false;
let FRAME_GEN = 0;
let FRAME_AC = typeof AbortController === "function" ? new AbortController() : null;
const PENDING_SYNC = {lang: null, reload: false, theme: false};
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
// 只读内部性能计数器（仅用于确定性测试验收，零对象分配开销）
const PG_PERF_STATS = {
  jobIndexBuilds: 0,
  groupsBuilds: 0,
  groupDoneSorts: 0,
  histBuilds: 0,
  depEdgeBuilds: 0,
  evIndexBuilds: 0,
  evGapScans: 0,
  evGapVisits: 0,
  secBuilds: Object.create(null),
  secHits: Object.create(null),
};
const pgGetPerfStats = () => ({
  ...PG_PERF_STATS,
  secBuilds: {...PG_PERF_STATS.secBuilds},
  secHits: {...PG_PERF_STATS.secHits},
});
const pgResetPerfStats = () => {
  PG_PERF_STATS.jobIndexBuilds = 0;
  PG_PERF_STATS.groupsBuilds = 0;
  PG_PERF_STATS.groupDoneSorts = 0;
  PG_PERF_STATS.histBuilds = 0;
  PG_PERF_STATS.depEdgeBuilds = 0;
  PG_PERF_STATS.evIndexBuilds = 0;
  PG_PERF_STATS.evGapScans = 0;
  PG_PERF_STATS.evGapVisits = 0;
  PG_PERF_STATS.secBuilds = Object.create(null);
  PG_PERF_STATS.secHits = Object.create(null);
};
let PG_DATA_VER = 0;
let PG_DATA_STRUCT_KEY = "";
function pgJobAnchor(j) {
  return j ? `${j.id || ""}:${j.lane || ""}:${j.status || ""}:${j.start_ts || ""}:${j.end_ts || ""}:${j.dep_ref ? 1 : 0}` : "";
}
// 随心跳推进的空闲起点（与 collect._project_parts 口径一致）归一化，避免空项目每次轮询失配
function pgNoWorkKey(d) {
  const nw = d?.no_work_since, sps = d?.spans;
  if (nw && sps?.length && Math.round(nw) === sps[sps.length - 1]?.[1]) return "tail";
  return nw ?? "";
}
// 轻量统计 jobs 中 dep_ref 标记的数量与位置指纹（不分配字符串/对象），感知 lite 滑窗将中间任务原位替换为 dep_ref 的变化（#1726）
function pgDepRefSig(js) {
  let cnt = 0, h = 2166136261;
  for (let i = 0; i < js.length; i++) {
    if (js[i]?.dep_ref) {
      cnt++;
      h = Math.imul(h ^ (i + 1), 16777619) >>> 0;
    }
  }
  return cnt ? `${cnt}:${h}` : "0";
}
function pgEscalationsKey(d) {
  const list = openEscalations(d?.escalations);
  if (!list.length) return "0";
  return list.map(i => `${i.id || ""}\t${i.key}\t${i.holding || ""}\t${i.reason || ""}\t${i.updated_at ?? ""}\t${i.summary || ""}\t${i.ask || ""}`).join("\n");
}
// O(1) 提取快照内容结构键（不含 generated / spans[-1][1] / lite_meta.timeline_since / 随心跳前进的 no_work_since）：
// 仅在服务端给出非空 content_rev 时返回有效键；滑窗裁剪导致 jobs 长度、首尾锚点、中间 dep_ref 替换或 lite_meta 裁剪计数变化时立即失配。
function pgDataStructKey(d) {
  const crev = d && typeof d.content_rev === "string" ? d.content_rev : "";
  if (!crev) return "";
  const rev = d.revisions || {};
  const js = d.jobs || [], ls = d.lanes || [], gs = d.groups || [], hs = d.hosts || [];
  const ats = d.attempts || [], ms = d.markers || [], als = d.alerts || [], sps = d.spans || [];
  const lm = d.lite_meta || {};
  const histVer = typeof TL_FULL_HIST !== "undefined" ? TL_FULL_HIST.ver : 0;
  const occHistVer = typeof TL_OCC_HIST !== "undefined" ? TL_OCC_HIST.ver : 0;
  return [
    d.id || "", crev,
    rev.jobs || "", rev.summary || "", rev.timeline || "", rev.resources || "",
    js.length, js.length ? pgJobAnchor(js[0]) : "", js.length > 1 ? pgJobAnchor(js[js.length - 1]) : "",
    pgDepRefSig(js),
    ls.length, gs.length, hs.length, ats.length, ms.length, als.length, sps.length,
    lm.jobs_total ?? "", lm.jobs_included ?? "", lm.jobs_omitted ?? "", lm.history_omitted ? 1 : 0,
    pgNoWorkKey(d),
    pgEscalationsKey(d),
    histVer,
    occHistVer,
  ].join("\u0001");
}
const pgCanUseContentCache = (d = D) => {
  if (!d || !d.content_rev) return false;
  return !!PG_DATA_STRUCT_KEY && PG_DATA_STRUCT_KEY === pgDataStructKey(d);
};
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
let GROUPS = {};
function rebuildGroups(d) {
  PG_PERF_STATS.groupsBuilds += 1;
  GROUPS = Object.fromEntries((d?.groups || []).map(g => [g.id, g]));
}
rebuildGroups(D);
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
// 按需拉取项目级 30 天占用历史（GET /api/overview/occ.json?project=<id>&days=30，#1744）：
// 独立于 D.jobs/D.lanes/JDET_NET，专门补齐已收起清单与 stale_at 停滞标记，绝不覆盖未来推演与 ETA。
let TL_OCC_HIST = {
  projectId: D?.id || "",
  loaded: false,
  loading: false,
  forGen: null,
  loadedAt: 0,
  days: 0,
  errKey: "",
  errAt: 0,
  reqSeq: 0,
  inflightDays: 0,
  ver: 0,
  occ: null,
};
let TL_OCC_MERGE_CACHE = {d: null, base: null, baseLen: -1, lanes: null, fullVer: -1, occVer: -1, lang: "", out: null, allLanes: null};
const tlJobKey = j => `${j.lane || ""}\0${j.id || ""}`;
const tlOccEtagKey = (pid, days) => `occ_hist:${pid}:${days}`;
function resetTlOccHist(pid = "") {
  if (TL_OCC_HIST.projectId) {
    etagClear(tlOccEtagKey(TL_OCC_HIST.projectId, OCC_MAX_DAYS));
  }
  if (pid && pid !== TL_OCC_HIST.projectId) {
    etagClear(tlOccEtagKey(pid, OCC_MAX_DAYS));
  }
  TL_OCC_HIST.projectId = pid;
  TL_OCC_HIST.loaded = false;
  TL_OCC_HIST.loading = false;
  TL_OCC_HIST.forGen = null;
  TL_OCC_HIST.loadedAt = 0;
  TL_OCC_HIST.days = 0;
  TL_OCC_HIST.errKey = "";
  TL_OCC_HIST.errAt = 0;
  TL_OCC_HIST.reqSeq += 1;
  TL_OCC_HIST.inflightDays = 0;
  TL_OCC_HIST.ver += 1;
  TL_OCC_HIST.occ = null;
  TL_OCC_MERGE_CACHE = {d: null, base: null, baseLen: -1, lanes: null, fullVer: -1, occVer: -1, lang: "", out: null, allLanes: null};
}
function tlOccHistMatches(d = D) {
  return !!(d && d === D && LIVE && d.id && TL_OCC_HIST.projectId === d.id);
}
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
function tlFullHistMatches(d = D) {
  return !!(d && d === D && d.lite && LIVE && TL_FULL_HIST.projectId === d.id);
}
function tlFullHistCovered(d = D) {
  if (!tlFullHistMatches(d) || !TL_FULL_HIST.loaded) return false;
  const curRev = d.revisions?.jobs || "";
  return !curRev || TL_FULL_HIST.forRev === curRev;
}
// 仅在轻投影确实省略了任务且当前全量历史尚未覆盖该快照时返回截断水位（timeline_since）；否则返回 null
function tlHistTruncatedSince(d = D) {
  if (!d?.lite || !((d.lite_meta?.jobs_omitted || 0) > 0)) return null;
  const since = d.lite_meta?.timeline_since;
  if (!Number.isFinite(since)) return null;
  return tlFullHistCovered(d) ? null : since;
}
function tlFullJobsBase(d = D) {
  const base = d?.jobs || [];
  if (!tlFullHistMatches(d) || !TL_FULL_HIST.jobs.length) return base;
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
function tlOccHistMerged(d = D) {
  const base = tlFullJobsBase(d);
  const lanes = d?.lanes || [];
  if (!tlOccHistMatches(d) || !TL_OCC_HIST.occ) {
    return {jobs: base, histLanes: [], allLanes: lanes};
  }
  const lang = typeof langResolved === "function" ? langResolved() : "zh-CN";
  if (TL_OCC_MERGE_CACHE.d === d && TL_OCC_MERGE_CACHE.base === base && TL_OCC_MERGE_CACHE.baseLen === base.length
      && TL_OCC_MERGE_CACHE.lanes === lanes && TL_OCC_MERGE_CACHE.fullVer === TL_FULL_HIST.ver
      && TL_OCC_MERGE_CACHE.occVer === TL_OCC_HIST.ver && TL_OCC_MERGE_CACHE.lang === lang && TL_OCC_MERGE_CACHE.out) {
    return {jobs: TL_OCC_MERGE_CACHE.out.jobs, histLanes: TL_OCC_MERGE_CACHE.out.histLanes, allLanes: TL_OCC_MERGE_CACHE.allLanes};
  }
  const merged = occProjectMerge({
    projectId: d.id,
    baseJobs: base,
    baseLanes: lanes,
    occByHost: TL_OCC_HIST.occ,
    histLaneLabel: t("member.page_tl_hist_lane"),
  });
  const allLanes = merged.histLanes.length ? [...lanes, ...merged.histLanes] : lanes;
  TL_OCC_MERGE_CACHE = {
    d, base, baseLen: base.length, lanes, fullVer: TL_FULL_HIST.ver, occVer: TL_OCC_HIST.ver, lang,
    out: merged, allLanes,
  };
  return {jobs: merged.jobs, histLanes: merged.histLanes, allLanes};
}
const tlJobsOf = (d = D) => tlOccHistMerged(d).jobs;
const tlLanesOf = (d = D) => tlOccHistMerged(d).allLanes;
function tlActiveStart(d = D) {
  const base = d?.jobs || [];
  let mn = Infinity;
  for (let i = 0; i < base.length; i++) {
    const j = base[i];
    if (!j || j.dep_ref) continue;
    const t0 = jobT0(j);
    if (typeof t0 === "number" && Number.isFinite(t0) && t0 < mn) mn = t0;
  }
  return mn === Infinity ? null : mn;
}
function tlWantsOccHist(range) {
  if (!LIVE || !D?.id) return false;
  if (!TL.v) {
    const m = LS.get("tl", "near");
    return m === "week" || m === "month" || m === "all";
  }
  const r = range || (typeof tlRange === "function" ? tlRange() : null);
  if (!r || !Number.isFinite(r.t0)) return false;
  const anchor = Number.isFinite(D.generated) ? D.generated : (NOW || Date.now() / 1000);
  if (r.t0 < anchor - TL_HIST_MARGIN_S) return true;
  const activeStart = tlActiveStart(D);
  return activeStart != null && r.t0 < activeStart;
}
function shouldFetchTlOccHist(range, opts = {}) {
  if (FRAME_DESTROYED || !tlWantsOccHist(range)) return false;
  const reqDays = OCC_MAX_DAYS;
  const curId = D.id;
  if (TL_OCC_HIST.loading && TL_OCC_HIST.projectId === curId && TL_OCC_HIST.inflightDays >= reqDays) return false;
  if (TL_OCC_HIST.loaded && TL_OCC_HIST.projectId === curId && TL_OCC_HIST.days >= reqDays) {
    if (!opts?.force && (TL_OCC_HIST.forGen === D.generated || (TL_OCC_HIST.loadedAt > 0 && Date.now() - TL_OCC_HIST.loadedAt < 60000))) {
      return false;
    }
  }
  const errKey = `${curId}:${reqDays}`;
  if (TL_OCC_HIST.errKey === errKey && TL_OCC_HIST.errAt > 0 && Date.now() - TL_OCC_HIST.errAt < TL_HIST_RETRY_MS) {
    if (!opts?.retry) return false;
    TL_OCC_HIST.errKey = "";
    TL_OCC_HIST.errAt = 0;
  }
  return true;
}
async function loadTlOccHist(range, opts = {}) {
  if (!shouldFetchTlOccHist(range, opts)) return false;
  const projId = D.id, reqDays = OCC_MAX_DAYS, reqGen = D.generated ?? null, gen = FRAME_GEN, reqAc = FRAME_AC;
  const seq = ++TL_OCC_HIST.reqSeq;
  TL_OCC_HIST.projectId = projId;
  TL_OCC_HIST.loading = true;
  TL_OCC_HIST.inflightDays = reqDays;
  const eKey = tlOccEtagKey(projId, reqDays);
  const url = projUrl("../../" + occApiUrl({project: projId, days: reqDays}));
  try {
    const res = await etagFetch(url, eKey, reqAc ? {signal: reqAc.signal} : undefined, () => !FRAME_DESTROYED && gen === FRAME_GEN && seq === TL_OCC_HIST.reqSeq && D?.id === projId);
    if (FRAME_DESTROYED || gen !== FRAME_GEN || res.stale || seq !== TL_OCC_HIST.reqSeq || D?.id !== projId) return false;
    TL_OCC_HIST.loading = false;
    TL_OCC_HIST.inflightDays = 0;
    TL_OCC_HIST.errKey = "";
    TL_OCC_HIST.errAt = 0;
    if (res.notModified) {
      const wasLoaded = TL_OCC_HIST.loaded && TL_OCC_HIST.days >= reqDays;
      TL_OCC_HIST.loaded = true;
      TL_OCC_HIST.days = Math.max(TL_OCC_HIST.days, reqDays);
      TL_OCC_HIST.forGen = reqGen;
      TL_OCC_HIST.loadedAt = Date.now();
      if (!wasLoaded) {
        TL_OCC_HIST.ver += 1;
        if (FMENU === "tlhost" && filterMenuStillValid()) PENDING = true;
        else drawTimeline();
      }
      return false;
    }
    const body = res.body || {};
    if (body.project && body.project !== projId) {
      TL_OCC_HIST.errKey = `${projId}:${reqDays}`;
      TL_OCC_HIST.errAt = Date.now();
      return false;
    }
    TL_OCC_HIST.occ = body.occ && typeof body.occ === "object" ? body.occ : {};
    TL_OCC_HIST.days = Math.max(reqDays, Number(body.days) || 0);
    TL_OCC_HIST.forGen = body.generated ?? reqGen;
    TL_OCC_HIST.loadedAt = Date.now();
    TL_OCC_HIST.loaded = true;
    TL_OCC_HIST.ver += 1;
    indexJobs(D);
    if (FMENU === "tlhost" && filterMenuStillValid()) PENDING = true;
    else drawTimeline();
    return true;
  } catch (e) {
    if (FRAME_DESTROYED || gen !== FRAME_GEN || reqAc?.signal?.aborted || seq !== TL_OCC_HIST.reqSeq || D?.id !== projId) return false;
    TL_OCC_HIST.loading = false;
    TL_OCC_HIST.inflightDays = 0;
    TL_OCC_HIST.errKey = `${projId}:${reqDays}`;
    TL_OCC_HIST.errAt = Date.now();
    if (!TL_OCC_HIST.loaded) etagClear(eKey);
    return false;
  }
}
function ensureTlOccHist(range, opts = {}) {
  if (!shouldFetchTlOccHist(range, opts)) return;
  loadTlOccHist(range, opts);
}
function tlWantsFullHist(range) {
  if (!LIVE || !D?.lite || !((D.lite_meta?.jobs_omitted || 0) > 0)) return false;
  if (!TL.v) {
    const m = LS.get("tl", "near");
    if (m === "week" || m === "month" || m === "all") return true;
  }
  const r = range || (typeof tlRange === "function" ? tlRange() : null);
  if (!r || !Number.isFinite(r.t0)) return false;
  const anchor = Number.isFinite(D.generated) ? D.generated : (NOW || Date.now() / 1000);
  return r.t0 < anchor - TL_HIST_MARGIN_S;
}
function shouldFetchTlFullHist(range, opts = {}) {
  if (FRAME_DESTROYED || !tlWantsFullHist(range)) return false;
  if (tlFullHistCovered(D)) return false;
  const curRev = D.revisions?.jobs || "";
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
  const projId = D.id, reqRev = D.revisions?.jobs || "", gen = FRAME_GEN, reqAc = FRAME_AC;
  const seq = ++TL_FULL_HIST.reqSeq;
  TL_FULL_HIST.loading = true;
  TL_FULL_HIST.inflightRev = reqRev;
  try {
    const res = await etagFetch(projUrl("snapshot.json"), "snapshot_full.json", reqAc ? {signal: reqAc.signal} : undefined, () => !FRAME_DESTROYED && gen === FRAME_GEN && seq === TL_FULL_HIST.reqSeq && D?.id === projId);
    if (FRAME_DESTROYED || gen !== FRAME_GEN || res.stale || seq !== TL_FULL_HIST.reqSeq || D?.id !== projId) return false;
    TL_FULL_HIST.loading = false;
    TL_FULL_HIST.inflightRev = null;
    TL_FULL_HIST.errRev = null;
    TL_FULL_HIST.errAt = 0;
    if (res.notModified) {
      const wasCovered = tlFullHistCovered(D);
      TL_FULL_HIST.loaded = true;
      TL_FULL_HIST.forRev = reqRev || null;
      if (!wasCovered) {
        TL_FULL_HIST.ver += 1;
        if (FMENU === "tlhost" && filterMenuStillValid()) PENDING = true;
        else drawTimeline();
      }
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
    if (FRAME_DESTROYED || gen !== FRAME_GEN || reqAc?.signal?.aborted || seq !== TL_FULL_HIST.reqSeq || D?.id !== projId) return false;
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
  PG_PERF_STATS.jobIndexBuilds += 1;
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
  if (d === D) {
    PG_DATA_STRUCT_KEY = pgDataStructKey(d);
    PG_DATA_VER += 1;
  }
}
indexJobs(D);
const jobsOf = lane => JOBS_BY_LANE.get(lane) || [];
// 运行中、在车道之外的主机上跑的那一格（#100：清单搬走前那台放行的，在那台跑完，任务的 host 是那台）：时间线按格子实际在哪台分行（rowJobs），
// 车道名后面标「在 X 上跑完」（jobLane）；主机不在本项目的主机表里的（那台已没有本项目的登记）只写 id
const hostOf = (id, dcArg = null) => (dcArg?.hostById ? dcArg.hostById.get(id) : D.hosts.find(h => h.id === id)) || EPH_GRP.get(id)?.host || {id, label: id};     // 已关闭临时实例的规格组（#674）也认
// 时间线视图模式（#732）：仅项目存在共享清单时生效，持久化到项目级 LS（"lane" 按车道默认 / "host" 按物理主机展开）
// Colab 临时实例随租约切换，物理主机只用于任务详情，两种模式都在逻辑池车道画任务。
const splitByHost = l => l.shared && l.type !== "colab_pool";
const tlMode = () => D.lanes.some(splitByHost) && LS.get("tlmode", "lane") === "host" ? "host" : "lane";
// 一条任务或失败的尝试画在时间线的哪一行（唯一判断，#649、#732）：
// 「按车道」（默认）：共享清单（#581、#671）画在伪主机那一行；「按主机」：共享清单已认领（带 x.host）归入实际执行物理机行，未认领留在伪主机待认领行；
// 其余车道均按实际跑的那台（x.host，#99、#100），没有就是车道所在主机
const onRow = (l, hid, x, mode = tlMode()) => l.shared && (mode !== "host" || !splitByHost(l)) ? hid === l.host : (x.host || l.host) === hid;
function laneRowBuckets(l, mode, dc) {
  const key = `${l.id}\0${mode}`;
  let b = dc.rowSplit.get(key);
  if (b) return b;
  const jobsByHost = new Map(), attByHost = new Map();
  const usePoolHost = l.shared && (mode !== "host" || !splitByHost(l));
  for (const j of JOBS_BY_LANE.get(l.id) || []) {
    const h = usePoolHost ? l.host : (j.host || l.host);
    let arr = jobsByHost.get(h);
    if (!arr) jobsByHost.set(h, arr = []);
    arr.push(j);
  }
  for (const x of ATT_BY_LANE.get(l.id) || []) {
    const h = usePoolHost ? l.host : (x.host || l.host);
    let arr = attByHost.get(h);
    if (!arr) attByHost.set(h, arr = []);
    arr.push(x);
  }
  b = {jobsByHost, attByHost};
  dc.rowSplit.set(key, b);
  return b;
}
const rowJobs = (l, hid, mode = tlMode(), dcArg = null) => dcArg?.rowSplit
  ? (laneRowBuckets(l, mode, dcArg).jobsByHost.get(hid) || [])
  : jobsOf(l.id).filter(j => onRow(l, hid, j, mode));
const rowAtt = (l, hid, mode = tlMode(), dcArg = null) => dcArg?.rowSplit
  ? (laneRowBuckets(l, mode, dcArg).attByHost.get(hid) || [])
  : (ATT_BY_LANE.get(l.id) || []).filter(x => onRow(l, hid, x, mode));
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
const laneJointBadge = l => (l && (l.joint || (Array.isArray(l.pools) && l.pools.length)))
  ? `<span class="badge b-acc tag-sm joint-lane-badge" data-joint-lane="1">${esc(jointLaneLabel(l.pools, D.hosts))}</span>` : "";
const laneJointHintHtml = l => jointHintHtml(l?.joint_hint, l?.joint_state);
// 任务实际执行池/主机文案（严格只读真实 j.exec_pool / j.host，绝不拿首个候选池、wait_pool 或预测填充）
function jobExecText(j, l = null) {
  if (!j) return "";
  const lane = l || D.lanes.find(x => x.id === j.lane) || null;
  const ep = typeof j.exec_pool === "string" && j.exec_pool.trim() ? j.exec_pool.trim() : "";
  const pName = ep ? jointPoolLabel(ep, D.hosts) : "";
  const hName = j.host ? hostShort(hostOf(j.host)) : "";
  if (pName) {
    if (j.status === "running") {
      return (hName ? t("member.page_exec_pool_host_run", {pool: pName, host: hName}) : t("member.page_exec_pool_run", {pool: pName}))
        + (j.frozen ? t("member.page_away_frozen") : "");
    }
    return hName ? t("member.page_exec_pool_host_done", {pool: pName, host: hName}) : t("member.page_exec_pool_done", {pool: pName});
  }
  if (!j.host) return "";
  return lane?.shared
    ? t("member.page_away_claimed", {host: hName}) + (j.frozen ? t("member.page_away_frozen") : "")
    : t("member.page_away_done", {host: hName});
}
function jobBlockedHtml(j) {
  if (!j) return "";
  const sm = j.nofit_reason ? waitStateMeta({nofit_reason: j.nofit_reason}) : null;
  const why = typeof j.blocked_why === "string" ? j.blocked_why.trim() : "";
  const msg = why ? waitRawWhyText({why, nofit_reason: j.nofit_reason}, sm) : (sm?.why || "");
  if (!msg) return "";
  const isInfo = j.nofit_reason === "per_host" || sm?.tone === "info";
  const limAttr = isJobLimitCode(j.nofit_reason) ? ' data-limit-block="1"' : "";
  const toneAttr = isInfo ? ' data-wait-tone="info"' : "";
  return `<div class="sm j-blk${isInfo ? " is-info" : ""}" data-nofit="${esc(j.nofit_reason || "")}"${limAttr}${toneAttr}>${esc(msg)}</div>`;
}
const awayText = j => jobExecText(j);
const jobLane = (j, l) => {
  const ex = jobExecText(j, l);
  return laneName(l, D.hosts) + (ex ? t("member.page_paren", {text: ex}) : "");
};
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
const jobEnded = j => j.status === "done" || j.status === "failed" || j.status === "unknown";
const jobT1 = j => jobEnded(j) ? (j.end_ts ?? null) : j.eta_ts;
// 只给时间线画占用条用：临时主机准备阶段（#576）不推演 eta_ts，在跑的条画到“现在”、不消失；明细表的“结束 / 预计”仍用 jobT1，保持未知
const barT1 = j => jobT1(j) ?? (j.status === "running" ? NOW : null);
const jobT0 = j => j.status === "queued" ? j.plan_start_ts : j.start_ts ?? (j.end_ts && j.est_min ? j.end_ts - j.est_min * 60 : null);
// 项目页快照条目 → 统一 TimelineTask 薄适配器（#1624）：显式分离 actualEnd/estimatedEnd/plannedStart/plannedEnd、deps/after 与 lane/host
function jobToTimelineTask(j, opts = {}) {
  const isQ = j.status === "queued";
  const isDone = jobEnded(j);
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
    staleAt: isRun ? occStaleAt({st: "run", stale_at: j.stale_at}) : null,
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
const resStateKey = () => [RES_STATE.loaded ? 1 : 0, RES_STATE.rev || "", RES_STATE.err || "", RES_STATE.history?.length || 0].join("\0");
// 按 host 预建历史索引（#259）：初始化与 setData 时重建，消除重复全表扫描 D.history
let HIST_MAP = new Map();
function rebuildHist(d) {
  PG_PERF_STATS.histBuilds += 1;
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
