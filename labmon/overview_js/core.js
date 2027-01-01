const logPending = f => /^(?:1|true)$/i.test(String(f?.pending || "").trim());
const logHref = f => { const q = new URLSearchParams(Object.entries(f || {}).filter(([, v]) => v)).toString(); return "#/log" + (q ? "?" + q : ""); };
const rowKey = e => e.nid
  ? `${e.t}|${e.kind}|${e.nid}`
  : `${e.t}|${e.kind}|${e.host || ""}|${e.to || ""}|${e.category || ""}|${e.result || ""}|${e.code || ""}|${e.msg}|${e.detail || ""}|${e.reason || e.error || ""}`;
/** @param {any} e @returns {string[]} */
const hostsOf = e => (Array.isArray(e?.hosts) && e.hosts.length ? e.hosts.filter(Boolean) : e?.host ? [e.host] : []);
// 一串记录的分组唯一实现（总览片段与 Vue 记录页经桥接共用）：
// 一次平台操作（开始到完成或停下）连同期间与结束后 5 分钟里这几台的连接/平台类记录合成一条；
// 同日同主机同项目的 wait 允许跨多机交错合并（#939）；挨着且同日同类的普通记录合成一条（×N），notify/pmaint/report 各自隔离。
/** @param {any[]} rows @param {(kind: string) => string} [catOf] @param {(row: any) => string} [keyOf] @returns {any[]} */
function recGroup(rows, catOf = k => eventKindMeta(k)[2], keyOf = rowKey) {
  const ops = [], inOp = new Map(), out = [];
  for (let i = rows.length - 1; i >= 0; i--) {
    const e = rows[i], o = ops.at(-1);
    if (e.kind === "op_start") ops.push({start: e, end: null, rows: []});
    else if ((e.kind === "op_done" || e.kind === "op_fail") && o && !o.end) o.end = e;
  }
  ops.forEach((o, i) => {
    const hs = hostsOf(o.start), t1 = o.end ? o.end.t + 300 : ops[i + 1]?.start.t ?? Infinity;
    for (const e of rows) {
      const ehs = hostsOf(e);
      const mine = e === o.start || e === o.end || !inOp.has(e) && !e.kind.startsWith("op_") && e.t >= o.start.t && e.t <= t1
        && (e.kind === "login" ? e.t <= (o.end?.t ?? t1) : ["link", "op"].includes(catOf(e.kind)) && ehs.length && ehs.every(h => hs.includes(h)));
      if (mine) { inOp.set(e, o); o.rows.push(e); }
    }
  });
  const waitDay = new Map();
  for (const e of rows) {
    const o = inOp.get(e);
    if (o) { if (e === (o.end || o.start)) out.push({op: o}); continue; }
    const isNotify = e.kind === "notify" || e.kind === "session_notify";
    const dayStr = new Date(e.t * 1000).toDateString();
    if (e.kind === "wait") {
      const wk = `wait|${dayStr}|${hostsOf(e).join(",")}|${e.project || ""}`;
      const prev = waitDay.get(wk);
      if (prev) { prev.rows.push(e); continue; }
      const item = {k: wk, rows: [e]};
      waitDay.set(wk, item);
      out.push(item);
      continue;
    }
    const p = out.at(-1), k = isNotify ? `notify|${out.length}|${keyOf(e)}` : e.kind === "project_maintenance" && e.operation_id ? `pmaint|${e.operation_id}` : e.report_id ? `${e.kind}|${e.report_id}` : e.kind + "|" + hostsOf(e).join(",");
    if (!isNotify && p?.k === k && new Date(p.rows[0].t * 1000).toDateString() === dayStr) p.rows.push(e);
    else out.push({k, rows: [e]});
  }
  return out;
}
let _REC_IDX = null;
function _recIdx() {
  const hs = D.hosts || [], fl = D.fleet || null, gen = D.generated;
  const hLen = hs.length, sLen = fl?.servers?.length || 0, mLen = fl?.mine?.length || 0;
  if (_REC_IDX && _REC_IDX.gen === gen && _REC_IDX.hosts === hs && _REC_IDX.fleet === fl
      && _REC_IDX.hLen === hLen && _REC_IDX.sLen === sLen && _REC_IDX.mLen === mLen) return _REC_IDX;
  const hostMap = new Map(), fleetMap = new Map(), srvIds = new Set();
  for (const h of hs) if (h && !hostMap.has(h.id)) hostMap.set(h.id, h);
  if (fl) {
    for (const s of (fl.servers || [])) {
      if (!s) continue;
      srvIds.add(s.id);
      if (!fleetMap.has(s.id)) fleetMap.set(s.id, s);
    }
    for (const m of (fl.mine || [])) {
      if (m && !fleetMap.has(m.id)) fleetMap.set(m.id, m);
    }
  }
  _REC_IDX = {gen, hosts: hs, fleet: fl, hLen, sLen, mLen, hostMap, fleetMap, srvIds, reMap: new Map()};
  return _REC_IDX;
}
// 记录行名称、正文去前缀、跳转去处与长通知正文截断唯一实现（总览片段与 Vue 记录页经桥接共用）
function recName(id, e) {
  const idx = _recIdx(), h = idx.hostMap.get(id), x = idx.fleetMap.get(id);
  return h ? h.label : x ? (e?.who || x.holder) : id;
}
function recText(e) {
  const hs = hostsOf(e);
  if (hs.length !== 1) return e.msg;
  const idx = _recIdx(), x = idx.fleetMap.get(hs[0]), h = idx.hostMap.get(hs[0]);
  const ns = [hs[0], e.who, x?.holder, h?.label].filter(Boolean);
  if (!ns.length) return e.msg;
  const rk = ns.join("\0");
  let re = idx.reMap.get(rk);
  if (!re) {
    const escNs = ns.map(n => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    re = new RegExp(`^(?:${escNs.join("|")})(?:（[^）]*）)?\\s*`);
    if (idx.reMap.size < 256) idx.reMap.set(rk, re);
  }
  const t = e.msg.replace(re, "");
  return t || e.msg;
}
function recDest(e) {
  const hs = hostsOf(e), id = hs[0];
  let h = null;
  if (hs.length === 1) {
    const idx = _recIdx();
    h = idx.hostMap.has(id) ? DH.host(id) : idx.srvIds.has(id) ? DH.srv(id) : null;
  } else if (!hs.length) h = eventKindMeta(e.kind)[2] === "keepalive" || /\u4fdd\u6d3b\u5b88\u62a4/.test(e.msg) ? DH.auto() : e.who && fops().people?.[e.who] ? DH.person(e.who)
    : visibleProject(e.project) ? "#/p/" + encodeURIComponent(e.project) : null;
  return h;
}
/** @param {string} bodyDet @returns {{full: string; preview: string; collapsible: boolean}} */
function splitNotifyDetail(bodyDet) {
  if (!bodyDet) return {full: "", preview: "", collapsible: false};
  const lines = bodyDet.split("\n");
  const chars = Array.from(bodyDet);
  if (lines.length <= 2 && chars.length <= 120) return {full: bodyDet, preview: bodyDet, collapsible: false};
  const two = lines.slice(0, 2).join("\n");
  const twoChars = Array.from(two);
  const preview = twoChars.length > 120 ? twoChars.slice(0, 120).join("") + "…" : (lines.length > 2 ? two + "…" : two);
  return {full: bodyDet, preview, collapsible: true};
}
const LANOFF = () => D.lan?.ok === false;          // 本机不在内网（看板连不上平台与任何一台服务器）
const canUseFullScope = () => !!(LIVE && ME?.admin);
let VIEW_SCOPE = "default";                        // 管理员两层只读排障范围（仅 "default" | "all"；普通用户始终 "default"）
const viewScope = () => (canUseFullScope() && VIEW_SCOPE === "all" ? "all" : "default");
const isFullView = () => viewScope() === "all";
function withScope(url, scope = viewScope()) {
  if (scope !== "all" || !canUseFullScope()) return url;
  const s = String(url || "");
  if (/[?&]scope=/.test(s)) return s;
  return s + (s.includes("?") ? "&" : "?") + "scope=all";
}
function viewScopeSegHtml(allLabelKey = "common.vscope_hosts_all", opts = {}) {
  if (!canUseFullScope()) return "";
  const cur = viewScope();
  const defKey = opts.defaultLabelKey || "common.vscope_default";
  const ariaKey = opts.ariaKey || "common.vscope_aria";
  const attr = opts.attr || "data-vscope";
  const cls = opts.cls ? ` ${opts.cls}` : "";
  const btn = (v, key) => `<button type="button" role="radio" aria-checked="${cur === v}" class="${cur === v ? "on" : ""}" ${attr}="${v}">${esc(t(key))}</button>`;
  return `<div class="seg vscope-seg${cls}" role="radiogroup" aria-label="${esc(t(ariaKey))}">${btn("default", defKey)}${btn("all", allLabelKey)}</div>`;
}
function setViewScope(next) {
  if (!canUseFullScope()) return;
  const val = next === "all" ? "all" : "default";
  if (VIEW_SCOPE === val) return;
  VIEW_SCOPE = val;
  if (typeof standaloneMetaInvalidate === "function") standaloneMetaInvalidate();
  if (typeof invalidateOverviewPoll === "function") invalidateOverviewPoll();
  if (typeof COLAB_LIVE === "object" && COLAB_LIVE) { COLAB_LIVE.loaded = false; COLAB_LIVE.at = 0; }
  if (typeof tlStoreSyncOwner === "function") tlStoreSyncOwner();
  else if (typeof TIMELINE_STORE === "object" && TIMELINE_STORE) {
    TIMELINE_STORE._view = null;
    TIMELINE_STORE.fullOcc = null;
  }
  if (typeof CGRAB === "object" && CGRAB) CGRAB = null;
  if (typeof CED === "object" && CED) CED = null;
  render(false);
  if (typeof poll === "function") void poll();
}
const ownProjects = () => (D.projects || []).filter(p => !isReadonlyProject(p));
function isOtherActiveProject(id) {
  if (!id || typeof D !== "object" || !D) return false;
  if ((D.archived || []).some(e => e?.id === id)) return false;
  const p = (D.projects || []).find(x => x?.id === id);
  const meta = !p ? D.proj_meta?.[id] : null;
  const op = typeof otherProjOf === "function" ? otherProjOf(id) : null;
  if (p?.archived || op?.archived) return false;
  const isOther = (!p && !!(meta || op)) || isReadonlyProject(p);
  if (!isOther) return false;
  const ownerLbl = String(p?.owner || op?.owner || meta?.person || "").trim();
  if (!ownerLbl || (ME?.name && _sameUser(ownerLbl, ME.name))) return false;
  return true;
}
const canOpenMaintenance = id => canMaintenanceRetry() && isOtherActiveProject(id);
const OTHER_PROJS = {items: [], loaded: false, busy: false, err: null, at: 0, gen: null, reqId: 0};
const otherProjOf = id => id ? OTHER_PROJS.items.find(x => x?.id === id) || null : null;
function otherProjsNeed(force = false) {
  if (!canUseFullScope() || typeof api !== "function") return;
  const gen = D?.generated;
  const stale = !OTHER_PROJS.at || OTHER_PROJS.gen !== gen || Date.now() - OTHER_PROJS.at >= 30000;
  if (!force && (OTHER_PROJS.busy || !stale)) return;
  const reqId = ++OTHER_PROJS.reqId;
  OTHER_PROJS.busy = true;
  OTHER_PROJS.at = Date.now();
  OTHER_PROJS.gen = gen;
  if (force) OTHER_PROJS.err = null;
  const prevSig = JSON.stringify(OTHER_PROJS.items);
  let changed = false;
  api("api/projects?scope=all", {cache: "no-store"}).then(async r => {
    const j = await r.json().catch(() => ({}));
    if (OTHER_PROJS.reqId !== reqId) return;
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    const rows = Array.isArray(j.data) ? j.data : [];
    const next = rows.filter(x => x && x.readonly === true && !x.archived);
    changed = JSON.stringify(next) !== prevSig || !OTHER_PROJS.loaded;
    OTHER_PROJS.items = next;
    OTHER_PROJS.loaded = true;
    OTHER_PROJS.err = null;
  }).catch(e => {
    if (OTHER_PROJS.reqId !== reqId) return;
    OTHER_PROJS.err = e?.message || String(e);
    changed = route().drw?.k === "otherproj";
  }).finally(() => {
    if (OTHER_PROJS.reqId !== reqId) return;
    OTHER_PROJS.busy = false;
    if (changed) render(false);
  });
}
const g1 = x => x == null ? "—" : (+x).toFixed(1);
const mb2g = x => x == null ? "—" : (x / 1024).toFixed(1);
// 任务用量（核、GiB）：大于 0 但不到 0.1 的写「<0.1」，不写成「0.0」让人读成没在用（#695）；返回纯文字，拼进 HTML 时过 esc
const g1s = x => x != null && x > 0 && x < 0.1 ? "<0.1" : g1(x);
const mb2gs = x => g1s(x == null ? null : x / 1024);
const pct = (a, b) => b ? Math.round(100 * a / b) : null;
const color = p => D.colors[p] || "var(--muted)";
const jobsOf = h => h?.status ? [...(h.status.running || []).map(j => ({...j, src: "worker"})), ...(h.status.external || []).map(j => ({...j, src: "gpu_queue"}))] : [];

/* ---------- 路由：#/、#/hosts[/<选项卡>]、#/pool[/public[/<id>]|/shared[/<id>]]、#/colab[/<选项卡>[/<id>]]、#/disk[/drive[/<池>]]、#/people、#/log[?筛选]、#/host/<id>、#/p/<id>、#/me（我的账号）；
   全站右侧抽屉（#/hosts/scm/*、#/people/<名字>、#/host-drw/*、#/ext/*、#/colab/edit/*、#/colab/grab/*、#/colab/cu/*、#/colab/drive/*、#/colab/events/*、#/colab/drive-oauth、#/log-tail?*、#/pool/new|edit/*、#/archived、#/p/<id>/manage、#/home/custom、#/kpi/*、#/help/*）统一在当前底页上就地叠加，
   直达书签无底页时优雅回退到各抽屉默认底页 ---------- */
let BG = null;              // 当前底页路由（不含 drw）：打开抽屉时保留原背景页与滚动位置，直达抽屉书签时为 null
function baseRoute(r) {
  if (!r) return null;
  const o = {kind: r.kind};
  if (r.id) o.id = r.id;
  if (r.tab) o.tab = r.tab;
  if (r.item) o.item = r.item;
  if (r.f) o.f = {...r.f};
  return o;
}
function pageHref(r) {
  if (!r || r.kind === "home") return "#/";
  if (r.kind === "hosts") return "#/hosts" + (!r.tab || r.tab === "all" ? "" : "/" + encodeURIComponent(r.tab));
  if (r.kind === "colab") {
    const t = r.tab === "mine" || r.tab === "shared" ? r.tab : "";
    if (!t) return "#/colab";
    return "#/colab/" + t + (r.item ? "/" + encodeURIComponent(r.item) : "");
  }
  if (r.kind === "host") return "#/host/" + encodeURIComponent(r.id);
  if (r.kind === "p") return "#/p/" + encodeURIComponent(r.id);
  if (r.kind === "pool") {
    if (r.tab === "shared") return "#/pool/shared" + (r.item ? "/" + encodeURIComponent(r.item) : "");
    return r.item ? "#/pool/public/" + encodeURIComponent(r.item) : "#/pool";
  }
  if (r.kind === "disk") return r.tab === "drive" ? "#/disk/drive" + (r.id ? "/" + encodeURIComponent(r.id) : "") : "#/disk";
  if (r.kind === "people") return "#/people";
  if (r.kind === "me") return !r.tab || r.tab === "overview" ? "#/me" : "#/me/" + encodeURIComponent(r.tab);
  if (r.kind === "log") {
    const q = new URLSearchParams(r.f || {}).toString();
    return q ? "#/log?" + q : "#/log";
  }
  return "#/";
}
function safeDec(s) {
  try { return decodeURIComponent(String(s || "")); } catch (e) { return String(s || ""); }
}
function parseDrw(h) {
  h = String(h || "");
  const dec = safeDec;
  let d = h.match(/^#\/p\/([^/]+)\/manage$/);
  if (d) return {drw: {k: "proj", id: dec(d[1])}, fallback: {kind: "p", id: dec(d[1])}, pin: true};
  if ((d = h.match(/^#\/p\/([^/]+)\/maintenance$/))) return {drw: {k: "maint", id: dec(d[1])}, fallback: {kind: "p", id: dec(d[1])}, pin: true};
  if (h === "#/archived") return {drw: {k: "arch", id: ""}, fallback: {kind: "home"}};
  if (h === "#/other-projects") return {drw: {k: "otherproj", id: ""}, fallback: {kind: "home"}};
  if (h === "#/announcements") return {drw: {k: "announce", id: ""}, fallback: {kind: "home"}};
  if (h === "#/project/new") return {drw: {k: "newproj", id: ""}, fallback: {kind: "home"}};
  if (h === "#/home/custom") return {drw: {k: "homecust", id: ""}, fallback: {kind: "home"}, pin: true};
  if ((d = h.match(/^#\/kpi\/(compute|work|lease|quota|alerts)$/))) return {drw: {k: "kpi", id: d[1]}, fallback: {kind: "home"}, pin: true};
  if (h === DH.colaboauth()) return {drw: {k: "colaboauth", id: ""}, fallback: {kind: "colab"}};
  if ((d = h.match(/^#\/colab\/edit\/([^/]+)(?:\/(members))?$/))) return {drw: {k: "colabedit", id: dec(d[1]), section: d[2]}, fallback: {kind: "colab"}};
  if ((d = h.match(/^#\/colab\/grab\/([^/]+)$/))) return {drw: {k: "colabgrab", id: dec(d[1])}, fallback: {kind: "colab"}};
  if ((d = h.match(/^#\/colab\/cu\/([^/]+)$/))) return {drw: {k: "colabcu", id: dec(d[1])}, fallback: {kind: "colab"}};
  if ((d = h.match(/^#\/colab\/drive\/([^/]+)$/))) return {drw: {k: "colabdrive", id: dec(d[1])}, fallback: {kind: "colab"}};
  if ((d = h.match(/^#\/colab\/events\/([^/]+)$/))) return {drw: {k: "colabevents", id: dec(d[1])}, fallback: {kind: "colab"}};
  if ((d = h.match(/^#\/log-tail(?:\?(.*))?$/))) return {drw: {k: "logtail", id: d[1] || ""}, fallback: {kind: "home"}};
  if ((d = h.match(/^#\/help(?:\/([a-z0-9_-]+))?$/))) return {drw: {k: "help", id: d[1] || ""}, fallback: {kind: "home"}};
  if ((d = h.match(/^#\/host-drw\/([^/]+)$/))) {
    const id = dec(d[1]), host = typeof D !== "undefined" ? (D?.hosts || []).find(x => x.id === id) : null;
    const fb = host?.pool_id ? {kind: "pool", tab: "all", item: host.pool_id}
      : host?.shared_board ? {kind: "pool", tab: "shared", item: host.id}
      : host && isEphemeralHost(host) ? {kind: "colab"}
      : host && isLocalDiskHost(host) ? {kind: "hosts", tab: "custom"}
      : {kind: "hosts"};
    return {drw: {k: "host", id}, fallback: fb};
  }
  if ((d = h.match(/^#\/ext\/share\/([^/]+)$/))) return {drw: {k: "ext", id: dec(d[1]), mode: "share"}, fallback: {kind: "home"}};
  if ((d = h.match(/^#\/ext\/edit\/([^/]+)$/))) return {drw: {k: "ext", id: dec(d[1])}, fallback: {kind: "home"}};
  if ((d = h.match(/^#\/ext\/([^/]+)$/))) return {drw: {k: "ext", id: d[1] === "new" ? "" : dec(d[1])}, fallback: {kind: "home"}};
  if (h === "#/pool/shared/new" || (d = h.match(/^#\/pool\/shared\/edit\/([^/]+)$/))) {
    return {drw: {k: "shared", id: d ? dec(d[1]) : ""}, fallback: {kind: "pool", tab: "shared"}, pin: true};
  }
  if (h === "#/pool/new") return {drw: {k: "pool", id: ""}, fallback: {kind: "pool"}};
  if ((d = h.match(/^#\/pool\/edit\/([^/]+)$/))) return {drw: {k: "pool", id: dec(d[1])}, fallback: {kind: "pool"}};
  if (h === "#/hosts/scm/auto") return {drw: {k: "auto", id: ""}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/hosts\/scm\/recover\/(.+)$/))) return {drw: {k: "recover", id: dec(d[1])}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/hosts\/scm\/grab(?:\/(.+))?$/))) return {drw: {k: "grab", id: d[1] ? dec(d[1]) : ""}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/hosts\/scm\/renew(?:\/(.+))?$/))) return {drw: {k: "renew", id: d[1] ? dec(d[1]) : ""}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/hosts\/scm\/merge(?:\/(.+))?$/))) return {drw: {k: "merge", id: d[1] ? dec(d[1]) : ""}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/hosts\/scm\/srv\/(.+)$/))) return {drw: {k: "srv", id: dec(d[1])}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/hosts\/scm\/new\/(.+)$/))) return {drw: {k: "new", id: dec(d[1])}, fallback: {kind: "hosts", tab: "scm"}};
  if ((d = h.match(/^#\/disk-drw\/([^/]+)\/([^/]+)(?:\/([^/]+))?$/))) return {drw: {k: "disk", id: dec(d[2]), domain: dec(d[1]), nodeId: d[3] ? dec(d[3]) : ""}, fallback: {kind: "disk"}};
  if ((d = h.match(/^#\/people\/([^/]+)(?:\/(account))?$/))) return {drw: {k: "person", id: dec(d[1]), section: d[2]}, fallback: {kind: "people"}};
  return null;
}
function parsePage(h) {
  const dec = safeDec;
  if (h === "#/pool") return {kind: "pool"};
  const pp = h.match(/^#\/pool\/public(?:\/([^/]+))?$/);
  if (pp) return pp[1] ? {kind: "pool", tab: "all", item: dec(pp[1])} : {kind: "pool", tab: "all"};
  const ps = h.match(/^#\/pool\/shared(?:\/([^/]+))?$/);
  if (ps) return ps[1] ? {kind: "pool", tab: "shared", item: dec(ps[1])} : {kind: "pool", tab: "shared"};
  const cb = h.match(/^#\/colab(?:\/(mine|shared)(?:\/([^/]+))?)?$/);
  if (cb) {
    const o = {kind: "colab", tab: cb[1] || ""};
    if (cb[2]) o.item = dec(cb[2]);
    return o;
  }
  if (h === "#/hosts/colab") return {kind: "colab", redirectFrom: "#/hosts/colab"};
  const dk = h.match(/^#\/disk(?:\/(drive)(?:\/([^/]+))?)?$/);
  if (dk) return dk[1] ? {kind: "disk", tab: "drive", ...(dk[2] ? {id: dec(dk[2])} : {})} : {kind: "disk"};
  if (h === "#/people") return {kind: "people"};
  const hs = h.match(/^#\/hosts(?:\/(scm|custom))?$/);
  if (hs) return {kind: "hosts", tab: hs[1] || "all"};
  const account = h.match(/^#\/me(?:\/(security|tokens|push))?$/);
  if (account) {
    const raw = account[1] || "overview";
    return raw === "tokens" ? {kind: "me", tab: "security", openTokens: true} : {kind: "me", tab: raw};
  }
  const user = h.match(/^#\/admin\/users(?:\/([^/]+)(?:\/(usage))?)?$/);
  if (user) return {kind: "people", oldAccount: user[1] ? dec(user[1]) : "", oldUsage: Boolean(user[2])};
  const m = h.match(/^#\/(host|p)\/(.+)$/);
  if (m) return {kind: m[1], id: dec(m[2])};
  const d = h.match(/^#\/log(?:\?(.*))?$/);
  if (d) return {kind: "log", f: Object.fromEntries(new URLSearchParams(d[1] || ""))};
  const rr = h.match(/^#\/records\/reports(?:\?(.*))?$/);
  if (rr) return {kind: "log", f: {...Object.fromEntries(new URLSearchParams(rr[1] || "")), view: "report"}};
  return {kind: "home"};
}
function route(h = location.hash, bg = BG) {
  const dr = parseDrw(h);
  if (dr) return {...(!dr.pin && bg ? bg : dr.fallback), drw: dr.drw};
  return parsePage(h);
}
// 换地址只走 nav。地址总写全（刷新、发链接照样打开），记不记历史看怎么来的，返回键回到“上一页”：
//   同一页里换视图（选项卡、记录的筛选与搜索、抽屉）替换当前这条；
//   侧栏、底栏、「更多」换栏目先退回第一层再换，历史里最多是「总览 → 这一栏」，点总览就退回总览那一条；
//   正文里点进去（项目行、记录行、页面间链接）记一条，返回时滚回离开时的位置；主机卡片统一就地打开右侧详情抽屉（同底页替换地址）。
// history.state：d 是这条在第几层（打开看板的那条是 0），b 是第 0 层是不是总览，y 是离开时的滚动位置，bg 是抽屉叠加的底页地址
let RKEY = "", RHASH = null, NAVTO = null;            // RHASH：正显示的地址；NAVTO：退回第一层后要换成的地址
const rkey = r => pageHref(r);
const samePage = (a, b) => a.kind === b.kind && (a.id || "") === (b.id || "");
const withBg = (st, r) => {
  const o = {...st};
  if (r.drw) o.bg = pageHref(r); else delete o.bg;
  return o;
};
// 页面的竖向滚动容器：宽屏 #main 定高、自己滚；窄屏（CSS 断点里 #main 不限高）滚的是窗口。换页滚回顶上、返回时滚回离开时的位置、项目页 iframe 定不定高都看它（#660）
function pageScroller() {
  const m = document.getElementById("main");
  return getComputedStyle(m).overflowY === "visible" ? document.scrollingElement || document.documentElement : m;
}
function onRoute() {                                  // 只开关抽屉（页面与选项卡不变）时不滚回顶上
  if (location.hash === RHASH) return;
  RHASH = location.hash;
  if (typeof helpTipClose === "function") helpTipClose();
  if (POP?.route && POP.route !== RHASH) popClose();
  const r = route(), keep = rkey(r) === RKEY, y = history.state?.y;
  render(keep ? "keep" : true);
  if (!keep && y) pageScroller().scrollTop = y;
}
// 抽屉返回栈（#769）：从抽屉 A 跳去抽屉 B（含抽屉内链接、#htip 微提示跳帮助）自动压栈；帮助抽屉内切页签保持来路；关闭抽屉、从顶层导航或主页面打开时清栈
let DSTACK = [];
function nav(href, bar = false, {back = false, push = false} = {}) {  // bar：从侧栏、底栏、「更多」点的；back：点抽屉返回按钮弹栈；push：同页实体切换压栈
  const st = history.state || {}, d = st.d || 0, a = route(), b = route(href);
  if (!back) {
    if (!b.drw || bar || !a.drw) {
      DSTACK = [];
    } else if (!(a.drw.k === "help" && b.drw.k === "help")) {
      const curHash = location.hash;
      if (curHash && curHash !== href) {
        const i = DSTACK.indexOf(href);
        if (i >= 0) DSTACK.length = i;
        else if (DSTACK[DSTACK.length - 1] !== curHash) DSTACK.push(curHash);
      }
    }
  }
  if (!push && samePage(a, b)) { history.replaceState(withBg(st, b), "", href); return onRoute(); }
  const base = d ? st.b : a.kind === "home", lv = base && b.kind !== "home" ? 1 : 0;
  history.replaceState({...st, y: pageScroller().scrollTop}, "");
  if (!bar) history.pushState(withBg({d: d + 1, b: base}, b), "", href);
  else if (d > lv) { NAVTO = href; return history.go(lv - d); }
  else if (d === lv) history.replaceState(withBg({d, b: base}, b), "", href);
  else history.pushState(withBg({d: 1, b: true}, b), "", href);
  onRoute();
}
addEventListener("popstate", () => {
  const st = history.state || {}, h = NAVTO;
  NAVTO = null;
  if (h && h !== location.hash) history.replaceState(withBg({d: st.d, b: st.b}, route(h)), "", h);
  const cur = history.state || {};
  if (parseDrw(location.hash)) {
    BG = cur.bg ? parsePage(cur.bg) : null;
    if (DSTACK[DSTACK.length - 1] === location.hash) DSTACK.pop();
  } else {
    DSTACK = [];
  }
  onRoute();
});
addEventListener("hashchange", onRoute);              // 地址栏里改的
function closeDrw() {
  const r = route();
  if (r.drw) nav(pageHref(r));
}
function stepDrw(dir) {
  const d = route().drw;
  if (!d || !["host", "srv", "person"].includes(d.k) || d.id === "+") return;
  const ids = d.k === "host" ? hostOrder() : d.k === "srv" ? srvOrder() : peopleOrder(), k = ids.indexOf(d.id);
  if (k >= 0 && ids.length > 1) nav(DH[d.k](ids[(k + dir + ids.length) % ids.length]));
}

/**
 * 从实体列表中解析当前应展示的唯一实体（URL 目标不存在或已消失时静默回落到首项）。
 * @template T
 * @param {T[]} items
 * @param {string | null | undefined} reqId
 * @param {(item: T) => string} getId
 * @returns {T | null}
 */
function pickEntityItem(items, reqId, getId) {
  if (!Array.isArray(items) || !items.length) return null;
  if (reqId) {
    const hit = items.find(x => getId(x) === reqId);
    if (hit) return hit;
  }
  return items[0];
}

/**
 * 唯一公共顶部单选切换条（多共有池、多共享主机、多 Colab 池共用）：
 * 仅 0–1 个实体时自动隐藏；≥ 2 个实体时展示紧凑汇总与带状态点、忙闲摘要的单选胶囊栏。
 * @param {{
 *   ariaLabel: string,
 *   headHtml?: string,
 *   items: Array<{id: string, label: string, href: string, dot: "ok"|"warn"|"bad"|"off"|"acc", meta?: string, tip?: string}>,
 *   activeId: string,
 * }} cfg
 * @returns {string}
 */
function entitySwitcher(cfg) {
  const items = Array.isArray(cfg?.items) ? cfg.items : [];
  if (items.length < 2) return "";
  const activeId = String(cfg.activeId || "");
  const pills = items.map(it => {
    const on = it.id === activeId;
    const dotCls = it.dot === "ok" || it.dot === "warn" || it.dot === "bad" || it.dot === "acc" ? it.dot : "off";
    const meta = it.meta ? `<span class="ent-sw-sep" aria-hidden="true">·</span><span class="ent-sw-meta">${esc(it.meta)}</span>` : "";
    const tipAttr = it.tip ? " " + tip(it.tip) : "";
    return `<a class="ent-sw-item${on ? " on" : ""}" href="${esc(it.href)}" data-ent-sw="1" data-ent-id="${esc(it.id)}"${on ? ' aria-current="page"' : ""}${tipAttr}><span class="ent-sw-dot ent-sw-dot-${dotCls}" aria-hidden="true"></span><span class="ent-sw-nm">${esc(it.label)}</span>${meta}</a>`;
  }).join("");
  const head = cfg.headHtml ? `<div class="ent-sw-head">${cfg.headHtml}</div>` : "";
  return `<div class="ent-sw-bar sm num">${head}<nav class="ent-sw-list" aria-label="${esc(cfg.ariaLabel || t("common.aria_switch_view"))}">${pills}</nav></div>`;
}

/** 窄屏横向切换条：仅调整容器水平 scrollLeft，将当前激活项露出可见区（不调用 scrollIntoView 防整页跳动）。 */
function syncEntitySwitcherScroll() {
  const list = document.querySelector?.("#view .ent-sw-list");
  if (!list || !(list.scrollWidth > list.clientWidth + 1)) return;
  const active = list.querySelector?.('.ent-sw-item[aria-current="page"]');
  if (!active || typeof list.getBoundingClientRect !== "function" || typeof active.getBoundingClientRect !== "function") return;
  const lr = list.getBoundingClientRect(), ar = active.getBoundingClientRect();
  if (ar.left < lr.left) list.scrollLeft = Math.max(0, list.scrollLeft + ar.left - lr.left - 8);
  else if (ar.right > lr.right) list.scrollLeft += ar.right - lr.right + 8;
}

/**
 * 抽屉内纯纵向定位：仅调整 `.db` 纵向 scrollTop，严禁调用 scrollIntoView（抽屉滑入
 * transform: translateX 动画期间 scrollIntoView 会触发祖先横向滚动再弹回）。
 * @param {any} pane
 * @param {any} target
 * @param {number} [pad]
 * @param {{block?: "start"|"nearest"}} [opts]
 * @returns {boolean}
 */
function scrollDrawerTo(pane, target, pad = 8, {block = "start"} = {}) {
  const body = pane?.querySelector?.(".db") || pane;
  if (!body || !target) return false;
  const curScroll = Number(body.scrollTop) || 0;
  const hasRectFn = typeof body.getBoundingClientRect === "function" && typeof target.getBoundingClientRect === "function";
  if (hasRectFn) {
    const br = body.getBoundingClientRect(), tr = target.getBoundingClientRect();
    const hasRect = !!(br && tr && (br.height > 0 || br.width > 0 || tr.height > 0 || tr.width > 0 || br.top !== 0 || tr.top !== 0));
    if (hasRect) {
      const relTop = tr.top - br.top;
      if (block === "nearest" && br.height > 0 && tr.height > 0) {
        const brBottom = typeof br.bottom === "number" ? br.bottom : br.top + br.height;
        const trBottom = typeof tr.bottom === "number" ? tr.bottom : tr.top + tr.height;
        if (relTop < pad) body.scrollTop = Math.max(0, curScroll + relTop - pad);
        else if (trBottom > brBottom - pad) {
          const delta = tr.height + pad * 2 > br.height ? (relTop - pad) : (trBottom - brBottom + pad);
          body.scrollTop = Math.max(0, curScroll + delta);
        }
        return true;
      }
      body.scrollTop = Math.max(0, curScroll + relTop - pad);
      return true;
    }
  }
  let top = 0, cur = target, hops = 0, reachedBody = false, hasOffset = false;
  while (cur && cur !== body && hops++ < 32) {
    if (typeof cur.offsetTop === "number") { top += cur.offsetTop; hasOffset = true; }
    cur = cur.offsetParent || null;
    if (cur === body) { reachedBody = true; break; }
  }
  if (!reachedBody && typeof target.offsetTop === "number") {
    top = target.offsetTop - (typeof body.offsetTop === "number" ? body.offsetTop : 0);
    hasOffset = true;
  }
  if (!hasOffset) return false;
  if (block === "nearest" && typeof body.clientHeight === "number" && body.clientHeight > 0 && typeof target.offsetHeight === "number" && target.offsetHeight > 0) {
    if (top < curScroll + pad) body.scrollTop = Math.max(0, top - pad);
    else if (top + target.offsetHeight > curScroll + body.clientHeight - pad) {
      const next = target.offsetHeight + pad * 2 > body.clientHeight ? (top - pad) : (top + target.offsetHeight - body.clientHeight + pad);
      body.scrollTop = Math.max(0, next);
    }
    return true;
  }
  body.scrollTop = Math.max(0, top - pad);
  return true;
}

const isOtherJob = j => !!(j?.other || !j?.project);
function projCell(j, {title = false} = {}) {
  if (isOtherJob(j)) {
    const hasP = !!otherPersonName(j);
    return `<span class="nw"><span class="dot" style="background:${otherPersonColor(j)}"></span> <span${hasP ? "" : ` class="mut"`}>${esc(otherJobLabel(j))}</span></span>`;
  }
  const lbl = title ? pname(j.project) : j.project;
  const ht = title && lbl !== j.project ? " " + tip(j.project) : "";
  const name = visibleProject(j.link) ? `<a href="#/p/${encodeURIComponent(j.link)}"${ht}>${esc(lbl)}</a>` : ht ? `<span${ht}>${esc(lbl)}</span>` : esc(lbl);
  return `<span class="nw"><span class="dot" style="background:${color(j.project)}"></span> ${name}</span>`;
}

// 一台主机的告警（页面上现算，不进 labmon wait）：[{to, msg}]，to 给谁看同项目告警（#142，common.js 的 forUser、forAgent、alertBox）。
// 依赖等不来、因 CPU 被挡是实验会话的事（项目告警 dep:、cpu: 已送到会话），只折在主机页「给实验会话的提示」里；其余要用户看。
// 借来的约定挡住两边都要：这里写给用户的那句（borrow.late_say），会话的那份在项目告警 host_cut 里
// 独立主机本地工作盘告警状态唯一判定（#114、#775）：alertsOf、hostsCustomTab 摘要条与 hostCard 共用
function workDiskAlertState(h) {
  const dg = h?.status?.disk_gate?.on ? h.status.disk_gate : h?.work_disk?.disk_gate, wd = h?.work_disk;
  if (dg?.on) return {kind: "gate", level: "bad", dg, msg: t("common.core_wd_gate", {host: h.label, why: diskGateWhy(dg, t("common.core_wd_gate_def"))})};
  if (wd?.low) return {kind: "low", level: "bad", wd, msg: t("common.core_wd_low", {host: h.label, root: wd.root, free: GB(wd.free), warn: wd.warn_gb})};
  if (wd?.quota_warn) return {kind: "quota", level: "warn", wd, msg: t("common.core_wd_quota", {host: h.label, root: wd.root, used: GB(wd.work_b), quota: wd.quota_gb})};
  return null;
}
// 安全读取自有字典键，防止 constructor / toString / __proto__ 等原型链属性穿透（#1152）
function ownProp(obj, k) {
  return (obj && typeof obj === "object" && k != null && Object.prototype.hasOwnProperty.call(obj, k)) ? obj[k] : undefined;
}
// 解析同一租期内 auto_renew.tried 的失败或重启悬空（ok=null）记录（与后端 fleetops._tried_mode 同口径，#1152）：
// force 失败或悬空代表临期强续已彻底熔断（fatal=true）；gentle 失败或悬空在无 force 成功/在途时亦不能静默
function autoRenewTryFail(ids, leaseEnd, {forceOff = false, renewRunning = false} = {}) {
  if (!leaseEnd) return null;
  const tried = fops().auto_renew?.tried;
  if (!tried || typeof tried !== "object") return null;
  for (const id of ids) {
    const rec = ownProp(tried, id);
    if (!rec || typeof rec !== "object" || !(Math.abs(rec.lease_end - leaseEnd) < 600)) continue;
    const f = rec.force && typeof rec.force === "object" ? rec.force : null;
    const g = rec.gentle && typeof rec.gentle === "object" ? rec.gentle : null;
    if (f?.ok === true || g?.ok === true) return null;
    if (f?.ok === false) {
      return {fatal: true, msg: f.err ? t("common.core_try_force_err", {err: f.err}) : t("common.core_try_force_fail")};
    }
    if (f && f.ok == null) {
      return renewRunning ? null : {fatal: true, msg: t("common.core_try_force_int")};
    }
    if (g?.ok === false) {
      return {fatal: forceOff, msg: g.err ? t("common.core_try_gentle_err", {err: g.err}) : t("common.core_try_gentle_fail")};
    }
    if (g && g.ok == null) {
      return renewRunning ? null : {fatal: forceOff, msg: t("common.core_try_gentle_int")};
    }
  }
  return null;
}
// 后端 fleetgrab.grab_active_for 跳过自动续租与 _auto_renew_blocked 的活跃抢卡状态集合（#1152）
const GRAB_BLOCK_RENEW_SET = new Set(["running", "submitting", "handoff", "retiring", "needs_reconcile", "cleanup_failed"]);
function autoRenewGrabBlock(ids) {
  const bySid = (typeof grabSummary === "function" ? grabSummary().by_sid : fops().grab?.by_sid);
  if (!bySid || typeof bySid !== "object") return null;
  const idSet = new Set(ids.filter(Boolean));
  let hit = null;
  for (const id of idSet) {
    const t = ownProp(bySid, id);
    if (t && typeof t === "object" && GRAB_BLOCK_RENEW_SET.has(t.status)) { hit = t; break; }
  }
  if (!hit) {
    for (const k of Object.keys(bySid)) {
      const t = ownProp(bySid, k);
      if (!t || typeof t !== "object" || !GRAB_BLOCK_RENEW_SET.has(t.status)) continue;
      const nsid = t.new_sid || t.attempt?.new_sid;
      if (nsid && idSet.has(String(nsid))) { hit = t; break; }
    }
  }
  if (!hit) return null;
  const st = typeof GRAB_STATUS !== "undefined" ? ownProp(GRAB_STATUS, hit.status) : null;
  const label = st?.label || hit.status;
  const attention = hit.status === "needs_reconcile" || hit.status === "cleanup_failed";
  return {
    status: hit.status,
    label,
    attention,
    msg: t("common.core_grab_block_msg", {label}),
  };
}
// 管理员视角下主机/组内服务器租期与自动续租告警/徽章唯一状态聚合（#1152：leaseAlertForHost、fleetLeaseAlert、homeKpiLeaseRow 共用；普通用户严禁调用以免读取全局 fops）
function renewAlertMeta(h, srv = null) {
  const s = srv || (h ? srvForHost(h) : null);
  const host = h || (s ? hostForSrv(s) : null);
  const target = s || host;
  if (!target) {
    return {
      srv: null, host: null, target: null, leaseEnd: null, soon: false, expired: false,
      sk: null, autoOn: false, autoQuiet: false, needKa: false, isBorrowed: false,
      grabBlock: null, blk: "", tryFail: null, sessFail: "", op: null, opErr: "",
      kind: "", badge: {cls: "b-mute", label: t("common.core_need_renew")}, note: "",
    };
  }
  const alt = host && host !== target ? host : (s && s !== target ? s : null);
  const primary = srv || h;
  const leaseEnd = primary?.lease_end ?? (primary === host ? s?.lease_end : host?.lease_end) ?? null;
  const soon = leaseSoon(leaseEnd);
  const expired = !!leaseEnd && leaseLeft(leaseEnd) <= 0;
  const r = host?.renew && typeof host.renew === "object" ? host.renew : null;
  const sk = skipInfo(target) || (alt && alt.id !== target.id ? skipInfo(alt) : null);
  const autoOn = !sk && slotAutoRenewOn(target);
  const ids = [...new Set([s?.id, host?.id].filter(Boolean))];
  const ar = fops().auto_renew || {};
  const winH = finiteNum(ar.window_h), forceM = finiteNum(ar.force_renew_min);
  const hasAutoSchedule = !(winH != null && winH <= 0 && forceM != null && forceM <= 0);
  const rawNeedKa = !!(needsKa(s) || (alt && needsKa(alt)));
  const isBorrowed = !!(host?.borrow || (s && typeof rpBorrowed === "function" && rpBorrowed(s)));
  const rawOp = renewOp(s?.id || host?.id);
  // 仅受管 SCM 机（自用/升格常驻/非借用非 member_auto 平台常驻机）或处于 needs_ka 待恢复的 ka 操作视为续租恢复；
  // 普通组内机或 member_auto 主机的普通开保活失败不归入续租恢复报错红警
  const isScmRenewTarget = !!(
    (s && isManagedScmSrv(s))
    || (host && !isMemberHost(host) && !host.borrow && !!(host.platform && host.platform_kind !== "other"))
    || rawNeedKa
  );
  const op = rawOp?.kind === "ka" && !isScmRenewTarget ? null : rawOp;
  const opActive = !!(op?.active && ["renew", "ka"].includes(op.kind));
  // 在途续租/恢复阶段后端会在拉起 worker 前先落盘 pending_ka/needs_ka，期间不误报需人工点「继续恢复」
  const needKa = !opActive && rawNeedKa;
  const opErr = op?.error ? String(op.error) : "";
  const renewRunning = !!(op?.active && op.kind === "renew");
  const recTried = fops().auto_recover?.tried;
  // 与后端 fleetops._is_unresolved_submit 1:1 对齐：未决提交硬熔断同时阻断温和与临期强续，前端绝不追加「将于到期前 N 分钟强续」承诺（#1150）
  const submitTrip = !!(autoOn && !opActive && recTried && typeof recTried === "object"
    && ids.some(id => {
      const tr = ownProp(recTried, id);
      return tr && typeof tr === "object" && tr.ok !== true && isRecoverHardTripped(tr);
    }));
  const grabBlock = autoOn ? autoRenewGrabBlock(ids) : null;
  // 说明与静默标记必须取同一槽位，旧快照缺少标记时仍告警。
  const block = autoOn ? [target, alt].find(x => autoRenewBlockReason(x)) : null;
  const waiting = block && Array.isArray(ar.blocked_quiet) && ar.blocked_quiet.includes(block.id);
  const blk = block && !waiting ? autoRenewBlockText(block) : "";
  const tryFail = autoOn ? autoRenewTryFail(ids, leaseEnd, {forceOff: forceM != null && forceM <= 0, renewRunning}) : null;
  const sess = fops().session;
  const sessUnavail = !!(sess && typeof sess === "object" && (sess.logged_in === false || sess.state === "expired"));
  const coolUntil = finiteNum(sess?.cooldown_until);
  const boNext = finiteNum(sess?.backoff?.next_retry_at);
  const coolTooLate = !!(leaseEnd && coolUntil != null && coolUntil >= leaseEnd);
  const boTooLate = !!(leaseEnd && boNext != null && boNext >= leaseEnd);
  const sessDead = sessUnavail && (sess.tripped || sess.manual_logout || sess.auto_relogin === false || coolTooLate || boTooLate);
  const sessFail = autoOn && sessDead
    ? t(sess.tripped ? "common.core_sess_paused"
      : sess.manual_logout ? "common.core_sess_manual"
      : coolTooLate ? "common.core_sess_cool_late"
      : boTooLate ? "common.core_sess_bo_late"
      : sess.state === "none" ? "common.core_sess_none" : "common.core_sess_expired")
    : "";
  // 与后端 fleetops.auto_renew_tick / _auto_renew_blocked / fleetgrab.grab_active_for 跳过条件 1:1 对齐
  const autoQuiet = !!(autoOn && hasAutoSchedule && !expired && !submitTrip && !needKa && !grabBlock && !blk && !tryFail && !sessFail && !opErr);

  // 唯一告警优先级判定（leaseAlertForHost / fleetLeaseAlert / homeKpiLeaseRow 共用，杜绝三处漂移）
  const kind = r?.state === "held" ? "held"
    : opErr ? "op_err"
    : tryFail?.fatal ? "try_fail"
    : submitTrip ? "submit_trip"
    : grabBlock && soon ? "grab"
    : needKa && soon ? "need_ka"
    : sessFail && soon ? "sess_fail"
    : blk ? "blk"
    : tryFail ? "try_fail"
    : autoQuiet ? ""
    : r?.state === "ready" ? "ready"
    : soon && autoOn && expired ? "expired_auto"
    : soon ? "due"
    : "";

  const stage = typeof r?.stage === "string" && r.stage ? r.stage : "";
  const badge = opErr ? {cls: "b-bad", label: t("common.core_rb_stopped")}
    : op?.active ? {cls: "b-warn", label: t(op.auto_mode ? "common.core_rb_auto_ing" : "common.core_rb_ing")}
    : submitTrip ? {cls: "b-bad", label: t("common.core_rb_submit_trip")}
    : needKa ? {cls: "b-warn", label: t("common.core_rb_need_ka")}
    : sk ? {cls: "b-warn", label: t("common.core_rb_skip")}
    : r?.state === "held" || stage === "held" ? {cls: "b-warn", label: t("common.core_rb_held")}
    : tryFail ? {cls: "b-bad", label: t("common.core_rb_try_fail")}
    : grabBlock ? {cls: grabBlock.attention ? "b-bad" : "b-warn", label: t("common.core_rb_grab", {label: grabBlock.label})}
    : expired ? {cls: "b-bad", label: t("common.core_rb_expired")}
    : sessFail ? {cls: "b-warn", label: t("common.core_rb_sess")}
    : waiting && autoQuiet ? {cls: "b-ok", label: t("common.core_rb_auto")}
    : stage === "renewing" ? {cls: "b-warn", label: t("common.core_rb_auto_ing")}
    : stage === "grace_stop" ? {cls: "b-warn", label: t("common.core_rb_grace")}
    : stage === "draining" ? {cls: "b-warn", label: t("common.core_rb_drain")}
    : r?.state === "ready" || stage === "ready" ? {cls: "b-ok", label: t(autoQuiet ? "common.core_rb_ready_auto" : "common.core_rb_ready")}
    : stage === "deadline" ? {cls: "b-mute", label: t("common.core_rb_deadline")}
    : r ? {cls: "b-mute", label: t("common.core_rb_prepped")}
    : autoQuiet ? {cls: "b-ok", label: t("common.core_rb_auto")}
    : autoOn ? {cls: "b-warn", label: t("common.core_rb_auto_blk")}
    : host?.platform_kind === "other" ? {cls: soon ? "b-warn" : "b-mute", label: t("common.core_rb_ext")}
    : {cls: soon ? "b-warn" : "b-mute", label: t("common.core_need_renew")};

  const note = tryFail?.fatal ? tryFail.msg
    : submitTrip ? t("common.core_rn_submit_trip")
    : grabBlock ? grabBlock.msg
    : needKa ? t(isBorrowed ? "common.core_rn_need_ka_borrow" : "common.core_rn_need_ka")
    : sessFail ? t("common.core_rn_sess_fail", {why: sessFail})
    : (blk || tryFail?.msg || (waiting ? autoRenewBlockReason(block) : ""));

  return {
    srv: s, host, target, leaseEnd, soon, expired, sk, autoOn, autoQuiet,
    needKa, isBorrowed, grabBlock, blk, tryFail, sessFail, op, opErr,
    kind, badge, note,
  };
}
function renewNoteHtml(meta) {
  return meta?.note ? `<span style="color:var(--${meta.autoQuiet ? "muted" : "warn"})">${esc(meta.note)}</span>` : "";
}
// 唯一管理员告警文案渲染（leaseAlertForHost 与 fleetLeaseAlert 共用同一份 meta 与优先级，零重复判断）
function formatRenewAlert(meta, {prefix, mode = "host"}) {
  if (!meta?.kind) return null;
  const {srv, host, leaseEnd, expired, sk, autoOn, isBorrowed, grabBlock, blk, tryFail, sessFail, op, opErr, kind} = meta;
  const r = host?.renew && typeof host.renew === "object" ? host.renew : null;
  const dueHead = leaseEnd ? t("common.core_ra_due_head", {lease: leaseText({lease_end: leaseEnd}), ts: ts(leaseEnd)}) : "";
  const duePart = dueHead ? t("common.core_ra_due_part", {due: dueHead}) : "";
  if (kind === "held") {
    return t("common.core_ra_held", {prefix, why: r?.why || t("common.core_ra_held_def")});
  }
  if (kind === "op_err") {
    return t("common.core_ra_op_err", {prefix, op: t(op?.kind === "ka" ? "common.core_ra_op_ka" : "common.core_ra_op_rn"), err: opErr});
  }
  if (kind === "try_fail") {
    return t(mode === "fleet" ? "common.core_ra_try_fleet" : "common.core_ra_try_host", {prefix, due: duePart, msg: tryFail.msg});
  }
  if (kind === "submit_trip") {
    return t("common.core_ra_submit_trip", {prefix, due: duePart});
  }
  if (kind === "grab") {
    return `${prefix}${langResolved() === "en" ? ": " : "："}${duePart}${grabBlock.msg}`;
  }
  if (kind === "need_ka") {
    return t(isBorrowed ? "common.core_ra_need_ka_borrow" : "common.core_ra_need_ka", {prefix, due: duePart});
  }
  if (kind === "sess_fail") {
    return t("common.core_ra_sess_fail", {prefix, due: duePart, why: sessFail});
  }
  if (kind === "blk") {
    return `${prefix}${langResolved() === "en" ? ": " : "："}${duePart}${blk}`;
  }
  if (kind === "ready") {
    const note = sk ? t("common.core_ra_skip_note") : (autoOn && expired) ? t("common.core_ra_exp_note") : "";
    if (mode === "fleet") {
      return dueHead
        ? t("common.core_ra_ready_fleet_due", {prefix, due: dueHead, note})
        : t("common.core_ra_ready_fleet", {prefix, why: r?.why || t("common.core_ra_drained"), note});
    }
    return t(srv ? "common.core_ra_ready_host_srv" : "common.core_ra_ready_host_man", {prefix, why: r?.why || t("common.core_ra_drained"), note});
  }
  if (kind === "expired_auto") {
    return t(mode === "fleet" ? "common.core_ra_exp_fleet" : srv ? "common.core_ra_exp_srv" : "common.core_ra_exp_man", {prefix, due: dueHead});
  }
  if (mode === "fleet") {
    if (sk) {
      return r ? t("common.core_ra_due_fleet_skip_prep", {prefix, due: dueHead, why: r.why}) : t("common.core_ra_due_fleet_skip", {prefix, due: dueHead});
    }
    return t("common.core_ra_due_fleet", {prefix, due: dueHead});
  }
  const tail = sk
    ? (r ? t("common.core_ra_tail_skip_prep", {why: r.why}) : t("common.core_ra_tail_skip"))
    : r ? t("common.core_ra_tail_prep", {why: r.why})
    : host?.platform_kind === "other" ? t("common.core_ra_tail_other")
    : host?.platform ? t("common.core_ra_tail_scm")
    : t("common.core_ra_tail_gap");
  return `${prefix}${langResolved() === "en" ? ": " : "："}${dueHead}${tail}`;
}
// 主机租期/续租告警分层降噪唯一判定（#1152）：常规优雅续租静默展示，凡进红警必有需要人处理的事
function leaseAlertForHost(h) {
  if (!h || typeof h !== "object") return null;
  const selfView = !!(LIVE && ME && !ME.admin);
  if (selfView) {
    // 普通用户视角：共有池与非本人自管机一律静默，仅本人自管带租期主机保留提醒（绝不读全局 fops / srvForHost）
    if (!isSelfLeaseHost(h)) return null;
    const r = h.renew && typeof h.renew === "object" ? h.renew : null;
    const soon = leaseSoon(h.lease_end);
    const isOther = h.platform_kind === "other" || isOwnStandalone(h);
    if (r?.state === "held") {
      return t("common.core_ra_self_held", {host: h.label, why: r.why || t("common.core_ra_self_pending")});
    }
    if (r?.state === "ready") {
      return t(isOther ? "common.core_ra_self_ready_other" : "common.core_ra_self_ready", {host: h.label, why: r.why || t("common.core_ra_drained")});
    }
    if (soon) {
      return r
        ? t("common.core_ra_self_due_prep", {host: h.label, lease: leaseText(h), ts: ts(h.lease_end), why: r.why})
        : t(isOther ? "common.core_ra_self_due_other" : "common.core_ra_self_due", {host: h.label, lease: leaseText(h), ts: ts(h.lease_end)});
    }
    return null;
  }
  return formatRenewAlert(renewAlertMeta(h), {prefix: h.label, mode: "host"});
}
function alertsOf(h) {
  const out = [], add = (to, msg, kind = "") => out.push(kind ? {to, msg, kind} : {to, msg});
  if (isEphemeralHost(h)) return out;            // 主机里的临时实例都在线；意外掉线的提示随刚结束的记录出（endedAlerts，#677）
  const hl = h.health || {};
  const maintSt = hostMaintState(h, D?.generated);
  const maintOff = !!(maintSt && HOST_MAINT_OFFLINE_STATES.has(maintSt.state));
  if (h.platform_fault || hl.state === "lan") {}                     // 本机不在内网：不是这台的问题，页顶统一说
  else if (hl.state === "renew" || (h.error && hostOpLabel(h)) || maintOff) {}  // 在途平台操作或主机维护执行/重启期间连不上是预期的，不报掉线告警
  else if (h.quiet_offline && (hl.state === "down" || h.error)) {}  // 仅静默链路异常，继续检查磁盘等告警
  else if (hl.state === "down") add("user", t("common.core_al_down", {host: h.label, dur: dur(D.generated - hl.since), why: hl.why}));
  else if (h.error && hl.deploy_grace) {}
  else if (h.error) add("user", t("common.core_al_err", {host: h.label, err: h.error}));
  else if (h.status_error) add("user", t("common.core_al_status_err", {host: h.label, err: h.status_error}));
  else if (h.worker_slow) add("user", h.status ? t("common.core_al_slow_age", {host: h.label, dur: dur(h.age)}) : t("common.core_al_slow_new", {host: h.label}));
  else if (!h.status) add("user", t(LIVE && ME && !ME.admin ? "common.core_al_no_worker_user" : "common.core_al_no_worker_admin", {host: h.label}));
  else if (!h.worker_up) add("user", t(LIVE && ME && !ME.admin ? "common.core_al_stale_user" : "common.core_al_stale_admin", {host: h.label, dur: dur(h.age)}));
  if (maintSt && (maintSt.state === "blocked" || maintSt.state === "failed" || maintSt.state === "foreign")) {
    add("user", `${h.label}${langResolved() === "en" ? ": " : "："}${maintSt.label} (${maintSt.summary})`);
  }
  const m = h.status?.info?.mem, gateOn = !!h.status?.gate?.on;
  const hasMemAlert = gateOn || (m && m.limit && m.anon / m.limit >= 0.9);
  const hostActive = jobsOf(h).length > 0 || (h.status?.waiting || []).length > 0;
  if (hasMemAlert && !(h.standalone && !hostActive)) {
    if (m && m.limit) {
      add("user", t(gateOn ? "common.core_al_mem_gate" : "common.core_al_mem", {host: h.label, anon: g1(m.anon), limit: g1(m.limit)}));
    } else {
      add("user", `${h.label}${langResolved() === "en" ? ": " : "："}${t("common.hst_mem_gate")}`);
    }
  }
  const wda = workDiskAlertState(h);
  if (wda) add("both", wda.msg);
  for (const w of missW(h)) {
    if (!w.project || !LIVE || !ME?.admin || D.projects.some(p => p.id === w.project)) add("user", `${h.label}${langResolved() === "en" ? ": " : "："}${w.name} ${w.why}`);
  }
  for (const w of (h.status?.waiting || []).filter(w => !w.other && w.dep && w.dep !== "wait")) add("agent", t("common.core_al_dep", {host: h.label, proj: pname(w.project), name: w.name, why: w.why}));
  for (const w of (h.status?.waiting || []).filter(w => !w.other && w.cpu_wait)) add("agent", t("common.core_al_cpu_wait", {host: h.label, proj: pname(w.project), name: w.name, dur: dur(w.cpu_wait), why: w.why}));
  for (const w of h.borrow?.late || []) add("both", t("common.core_al_borrow_late", {host: h.label, proj: pname(w.project), lane: laneName(laneOf(h, w), [h]), n: w.n, why: w.why, say: h.borrow.late_say}));
  const th = h.status?.throttle;
  if (th?.alert && (th.over?.length || th.other >= 1)) add("both", thrText(h));
  const kf = h.status?.kafight;
  if (kf) add("user", t("common.core_al_kafight", {host: h.label, n: kf.n, ts: tsNear(kf.t), who: kf.who}));
  const ks = h.status?.keepalive?.stuck;
  if (ks) {
    const ksg = Array.isArray(ks.gpus) && ks.gpus.length ? t("common.core_al_kastuck_gpus", {gpus: ks.gpus.join(",")}) : "";
    const act = h.borrow ? t("common.core_al_kastuck_borrow", {who: h.borrow.holder || t("common.core_al_other")}) : t("common.core_al_kastuck_self");
    add("user", t("common.core_al_kastuck", {host: h.label, gpus: ksg, why: ks.why, ts: tsNear(ks.t0), n: ks.n, act}));
  }
  const la = leaseAlertForHost(h);
  if (la) add("user", la, "lease");
  const sBlock = h.stopped_blocks != null ? !!h.stopped_blocks : !!h.stopped;
  if (h.auto && !h.error && !h.status_error && !h.lan_off && h.status && !h.worker_up && !h.worker_slow && !sBlock) add("user", t("common.core_al_auto_up", {host: h.label}));
  else if (h.auto && !h.error && !h.lan_off && !h.worker_up && sBlock) add("user", t("common.core_al_manual_stop", {host: h.label, why: String(h.stopped || "").replace(/^manual:/, "")}));
  return out;
}
const allAlerts = () => [...D.hosts.flatMap(h => forUser(alertsOf(h))), ...forUser(endedAlerts())];
// CPU 被配额限流（worker 写的 throttle，#39；门槛只在 worker 的 thr_step、cpu_over，页面只读）：告警的那句、主机表与资源卡上限流比例的颜色与悬停
const thrOver = th => th.over.map(o => t("common.core_thr_over_item", {proj: pname(o.project), name: o.name, cores: g1(o.cores), give: o.give})).join(langResolved() === "en" ? ", " : "、");
function thrText(h) {
  const th = h.status.throttle;
  const pct = th.thr != null ? ` ${g1(th.thr)}%` : "";
  return th.over?.length
    ? t("common.core_thr_over", {host: h.label, pct, dur: dur(th.for), list: thrOver(th)})
    : t("common.core_thr_other", {host: h.label, pct, dur: dur(th.for), other: g1(th.other)});
}
// 限流比例的小字：限流中琥珀、持续满（告警）标红；悬停写口径与超核的任务
function thrTag(h, cls = "sm") {
  const thr = h.status?.info?.press?.thr, th = h.status?.throttle;
  if (thr == null) return "";
  const detail = th ? t(th.alert ? "common.core_thr_tip_cont" : "common.core_thr_tip_cur", {dur: dur(th.for)}) + (th.over.length ? t("common.core_thr_tip_over", {list: thrOver(th)}) : "") : "";
  const tipTxt = t("common.core_thr_tip", {detail});
  return `<span class="${cls}${th ? "" : " mut"}" style="${th ? `color:var(${th.alert ? "--bad" : "--warn"})` : ""}" ${tip(tipTxt)}>${esc(t("common.core_thr_badge", {pct: g1(thr)}))}</span>`;
}        // 给用户的（总览红框与告警数）

// worker 没在写状态时的短词（#599）：进程在、只是这一轮慢（config.worker_slow）写「worker 慢」，其余「worker 不在」
const wkDownWord = h => t(h?.worker_slow ? "common.core_wk_slow" : "common.core_wk_down");
// 租期格式化唯一实现已上移至 common.js（leaseLeft / leaseSoon / leaseRem / leaseText / leaseHtml），与 expiryOf / expiryHtml 共用（#690 U3a / #723）
function hostDot(h) {
  const st = hostState(h, D?.generated);
  if (isEphemeralHost(h)) return st.dot;
  const o = renewOpForHost(h);
  if (h.lan_off) return "var(--faint)";
  const ms = hostMaintState(h, D?.generated);
  if (ms && (ms.state === "blocked" || ms.state === "failed" || ms.state === "foreign")) return "var(--bad)";
  if (o?.error) return "var(--bad)";
  if (o?.active || (ms && ms.active)) return "var(--warn)";
  if (st.code === "down" || st.code === "prep" || st.code === "draining") return st.dot;
  return forUser(alertsOf(h)).length ? "var(--warn)" : st.dot;
}

/* ---------- 左侧导航与顶栏 ---------- */
const ST = mkStore("labmon:");           // 本机存的设置（common.js 的 mkStore）：折叠、展开、时间线视图、小曲线的时段
const nOf = (n, unit = t("common.core_unit_item")) => n ? `${n} ${unit}` : t("common.core_none");
const short = s => { s = String(s).replace(/（.*?）|\(.*?\)/g, "").trim(); return s.length > 5 ? s.slice(0, 4) + "…" : s; };
// 线条图标（Tabler Icons，MIT），内嵌以便离线显示
const ICONS = {
  dash: '<path d="M5 4h4a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1M5 16h4a1 1 0 0 1 1 1v2a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1v-2a1 1 0 0 1 1-1M15 12h4a1 1 0 0 1 1 1v6a1 1 0 0 1-1 1h-4a1 1 0 0 1-1-1v-6a1 1 0 0 1 1-1M15 4h4a1 1 0 0 1 1 1v2a1 1 0 0 1-1 1h-4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1"/>',
  server: '<path d="M6 4h12a3 3 0 0 1 3 3v2a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3V7a3 3 0 0 1 3-3M6 12h12a3 3 0 0 1 3 3v2a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3v-2a3 3 0 0 1 3-3M7 8v.01M7 16v.01"/>',
  chev: '<path d="M6 9l6 6 6-6"/>',
  chevl: '<path d="M15 6l-6 6 6 6"/>',
  chevr: '<path d="M9 6l6 6-6 6"/>',
  collapse: '<path d="M6 4h12a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2M9 4v16M15 10l-2 2 2 2"/>',
  expand: '<path d="M6 4h12a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2M9 4v16M14 10l2 2-2 2"/>',
  clock: '<path d="M3 12a9 9 0 1 0 18 0a9 9 0 0 0-18 0M12 7v5l3 3"/>',
  db: '<path d="M4 6a8 3 0 1 0 16 0a8 3 0 1 0-16 0M4 6v6a8 3 0 0 0 16 0V6M4 12v6a8 3 0 0 0 16 0v-6"/>',
  hourglass: '<path d="M6.5 7h11M6.5 17h11M6 20v-2a6 6 0 1 1 12 0v2a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1zM6 4v2a6 6 0 1 0 12 0V4a1 1 0 0 0-1-1H7a1 1 0 0 0-1 1z"/>',
  renew: '<path d="M20 11A8.1 8.1 0 0 0 4.5 9M4 5v4h4M4 13a8.1 8.1 0 0 0 15.5 2m.5 4v-4h-4"/>',
  x: '<path d="M18 6L6 18M6 6l12 12"/>',
  undo: '<path d="M9 14l-4-4 4-4M5 10h11a4 4 0 1 1 0 8h-1"/>',
  play: '<path d="M7 4v16l13-8z"/>',
  pause: '<path d="M8 5v14M16 5v14"/>',
  stop: '<path d="M5 7a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2z"/>',
  flag: '<path d="M5 5a5 5 0 0 1 7 0a5 5 0 0 0 7 0v9a5 5 0 0 1-7 0a5 5 0 0 0-7 0V5M5 21v-7"/>',
  pencil: '<path d="M4 20h4L18.5 9.5a2.828 2.828 0 1 0-4-4L4 16v4M13.5 6.5l4 4"/>',
  power: '<path d="M7 6a7.75 7.75 0 1 0 10 0M12 4v8"/>',
  zap: '<path d="M13 3v7h6l-8 11v-7H5l8-11"/>',
  users: '<path d="M5 7a4 4 0 1 0 8 0a4 4 0 1 0-8 0M3 21v-2a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v2M16 3.13a4 4 0 0 1 0 7.75M21 21v-2a4 4 0 0 0-3-3.85"/>',
  gear: '<path d="M10.325 4.317c.426-1.756 2.924-1.756 3.35 0a1.724 1.724 0 0 0 2.573 1.066c1.543-.94 3.31.826 2.37 2.37a1.724 1.724 0 0 0 1.065 2.572c1.756.426 1.756 2.924 0 3.35a1.724 1.724 0 0 0-1.066 2.573c.94 1.543-.826 3.31-2.37 2.37a1.724 1.724 0 0 0-2.572 1.065c-.426 1.756-2.924 1.756-3.35 0a1.724 1.724 0 0 0-2.573-1.066c-1.543.94-3.31-.826-2.37-2.37a1.724 1.724 0 0 0-1.065-2.572c-1.756-.426-1.756-2.924 0-3.35a1.724 1.724 0 0 0 1.066-2.573c-.94-1.543.826-3.31 2.37-2.37c1 .608 2.296.07 2.572-1.065zM9 12a3 3 0 1 0 6 0a3 3 0 0 0-6 0"/>',
  shield: '<path d="M12 3a12 12 0 0 0 8.5 3a12 12 0 0 1-8.5 15a12 12 0 0 1-8.5-15a12 12 0 0 0 8.5-3"/>',
  archive: '<path d="M4 4h16a1 1 0 0 1 1 1v2a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1M5 8v10a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8M10 12h4"/>',
  shieldck: '<path d="M12 3a12 12 0 0 0 8.5 3a12 12 0 0 1-8.5 15a12 12 0 0 1-8.5-15a12 12 0 0 0 8.5-3M9 12l2 2 4-4"/>',
  user: '<path d="M8 7a4 4 0 1 0 8 0a4 4 0 0 0-8 0M6 21v-2a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v2"/>',
  dots: '<path d="M4 12a1 1 0 1 0 2 0a1 1 0 1 0-2 0M11 12a1 1 0 1 0 2 0a1 1 0 1 0-2 0M18 12a1 1 0 1 0 2 0a1 1 0 1 0-2 0"/>',
  grip: '<circle cx="9" cy="5" r="1.6" fill="currentColor" stroke="none"/><circle cx="9" cy="12" r="1.6" fill="currentColor" stroke="none"/><circle cx="9" cy="19" r="1.6" fill="currentColor" stroke="none"/><circle cx="15" cy="5" r="1.6" fill="currentColor" stroke="none"/><circle cx="15" cy="12" r="1.6" fill="currentColor" stroke="none"/><circle cx="15" cy="19" r="1.6" fill="currentColor" stroke="none"/>',
  wifi: '<path d="M12 18h.01M9.17 15.17a4 4 0 0 1 5.66 0M6.34 12.34a8 8 0 0 1 11.32 0M3.52 9.52c4.68-4.69 12.28-4.69 16.96 0"/>',
  list: '<path d="M9 6h11M9 12h11M9 18h11M5 6v.01M5 12v.01M5 18v.01"/>',
  search: '<path d="M3 10a7 7 0 1 0 14 0a7 7 0 1 0-14 0M21 21l-6-6"/>',
  lock: '<path d="M5 13a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v6a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2zM11 16a1 1 0 1 0 2 0a1 1 0 1 0-2 0M8 11V7a4 4 0 1 1 8 0v4"/>',
  cloud: '<path d="M6.66 18.6C4.1 18.6 2 16.6 2 14.1c0-2.4 2.1-4.4 4.66-4.4.4-1.92 1.86-3.48 3.84-4.1 1.97-.62 4.15-.2 5.7 1.1 1.55 1.3 2.24 3.25 1.8 5.13h1c1.93 0 3.5 1.57 3.5 3.5s-1.57 3.5-3.5 3.5H6.66z"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  help: '<path d="M3 12a9 9 0 1 0 18 0a9 9 0 1 0-18 0M12 17v.01M12 13.5a1.5 1.5 0 0 1 1-1.5a2.6 2.6 0 1 0-3-4"/>',
  sliders: '<path d="M14 6m-2 0a2 2 0 1 0 4 0a2 2 0 1 0-4 0M4 6h8M16 6h4M8 12m-2 0a2 2 0 1 0 4 0a2 2 0 1 0-4 0M4 12h2M10 12h10M17 18m-2 0a2 2 0 1 0 4 0a2 2 0 1 0-4 0M4 18h11M19 18h1"/>',
  star: '<path d="M12 17.75l-6.172 3.245l1.179-6.873l-5-4.867l6.9-1l3.086-6.253l3.086 6.253l6.9 1l-5 4.867l1.179 6.873z"/>',
  starf: '<path d="M12 17.75l-6.172 3.245l1.179-6.873l-5-4.867l6.9-1l3.086-6.253l3.086 6.253l6.9 1l-5 4.867l1.179 6.873z" fill="currentColor"/>',
  bell: '<path d="M10 5a2 2 0 1 1 4 0a7 7 0 0 1 4 6v3a4 4 0 0 0 2 3H4a4 4 0 0 0 2-3v-3a7 7 0 0 1 4-6M9 17v1a3 3 0 0 0 6 0v-1"/>',
};
const icon = (k, spin = false) => {
  const path = spin && !(typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches)
    ? `<g><animateTransform attributeName="transform" type="rotate" from="0 12 12" to="360 12 12" dur="1s" repeatCount="indefinite"/>${ICONS[k]}</g>`
    : ICONS[k];
  return `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">${path}</svg>`;
};
// Logo：卡上三个任务占位，右上角的点是还能放
const LOGO = (n = 28) => `<svg width="${n}" height="${n}" viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="7" fill="#378ADD"/><rect x="7" y="15" width="4.5" height="10" rx="1.5" fill="#fff"/><rect x="13.75" y="10" width="4.5" height="15" rx="1.5" fill="#fff"/><rect x="20.5" y="18" width="4.5" height="7" rx="1.5" fill="#fff" opacity=".55"/><circle cx="22.75" cy="10" r="2.6" fill="#5DCAA5"/></svg>`;
// 项目缩写：多段名取各段首字母，否则取前 3 个字符
const abbr = p => { const ps = String(p).split(/[-_\s]+/).filter(Boolean); return (ps.length > 1 ? ps.map(x => x[0]).join("") : ps[0] || "?").slice(0, 3).toUpperCase(); };
// 人名缩写（#15）：末尾带数字的取首字母 + 数字（PERSON3 → P3），多段名取各段首字母，否则取前两个字（PERSON 与 PERSON3 不再都是 PER）
const pabbr = n => { const s = String(n || "?"), m = /^(.*?)[-_\s]*(\d+)$/.exec(s);
  if (m && m[1]) return (m[1][0] + m[2]).slice(0, 3).toUpperCase();
  const ps = s.split(/[-_\s.]+/).filter(Boolean); return (ps.length > 1 ? ps.map(x => x[0]).join("") : s).slice(0, 3 - (ps.length < 2)).toUpperCase(); };
// 人的自定义头像唯一解析与渲染辅助（#458、#487）：pfav（组内人员名）与 accAv（账号名）共用，显式区分命名空间并做大小写不敏感匹配
function _ciKey(obj, n) {
  if (!obj || !n) return null;
  if (Object.prototype.hasOwnProperty.call(obj, n)) return n;
  const low = String(n).toLowerCase();
  for (const k of Object.keys(obj)) if (k.toLowerCase() === low) return k;
  return null;
}
/**
 * 共享主机与共有池共用的成员身份模型（唯一实现）：按小写账号去重；显式成员里的管理员只进管理员行；
 * 候选已正常加载（ready）时查无此人的显式成员才标 unknown，且不进权重条与预计卡数；全员开放时不再列查无此人的旧成员；
 * excludeAdmins 为 true 时（共有池开启管理员非抢占优先）权重列表与候选按钮排除管理员，份额仅在普通成员间归一化到 100%。
 * @param {{users?: any[], admins?: any[], members?: Iterable<string>, allMembers?: boolean, weights?: Record<string, number>, weightAdmins?: Set<string> | null, ready?: boolean, excludeAdmins?: boolean}} [o]
 */
function memberModel({users = [], admins = [], members = [], allMembers = false, weights = {}, weightAdmins = null, ready = true, excludeAdmins = false} = {}) {
  const lowOf = x => String(x || "").trim().toLowerCase();
  const userBy = new Map(), admBy = new Map(), memBy = new Map();
  for (const a of admins) { const low = lowOf(a?.name); if (low && !admBy.has(low)) admBy.set(low, a); }
  for (const u of users) { const low = lowOf(u?.name); if (low && !admBy.has(low) && !userBy.has(low)) userBy.set(low, u); }
  for (const m of members || []) { const low = lowOf(m); if (low && low !== "*" && !memBy.has(low)) memBy.set(low, String(m).trim()); }
  const item = (u, low, extra = {}) => ({name: String(u.name).trim(), person: u.person || null, avatar_v: u.avatar_v || null, low, ...extra});
  // 普通成员行：已开通的普通用户 + 未解析的显式成员（加载中或失败时不标查无此人）
  const rows = [...userBy].map(([low, u]) => item(u, low, {checked: allMembers || memBy.has(low)}));
  if (!allMembers) {
    for (const [low, nm] of memBy) {
      if (!userBy.has(low) && !admBy.has(low)) rows.push({name: nm, person: null, avatar_v: null, low, checked: true, unknown: !!ready});
    }
  }
  const wRows = [], seen = new Set();
  const custom = low => weights?.[low] > 0 && Math.abs(weights[low] - 1) >= 1e-9;
  const add = (low, u, admin) => {
    if (seen.has(low)) return;
    seen.add(low);
    const raw = String(u?.name || low).trim();
    wRows.push({user: low, raw, name: u?.person || raw, admin, explicit: !allMembers && memBy.has(low), wAdmin: admin && (!!weightAdmins?.has(low) || custom(low)), weight: weights?.[low] > 0 ? weights[low] : 1});
  };
  if (allMembers) for (const [low, u] of userBy) add(low, u, false);
  else for (const [low, nm] of memBy) {
    if (userBy.has(low)) add(low, userBy.get(low), false);
    else if (admBy.has(low)) { if (!excludeAdmins) add(low, admBy.get(low), true); }
    else if (!ready) add(low, {name: nm}, false);
  }
  if (!excludeAdmins) for (const [low, a] of admBy) if (weightAdmins?.has(low) || custom(low)) add(low, a, true);
  const totW = wRows.reduce((acc, r) => acc + r.weight, 0);
  wRows.forEach((r, i) => { r.idx = i; r.pct = totW > 0 ? +(100 * r.weight / totW).toFixed(1) : 0; });
  const adminsLeft = excludeAdmins ? [] : [...admBy].filter(([low]) => !seen.has(low)).map(([low, a]) => item(a, low));
  return {rows, wRows, totW, adminsLeft, adminLows: new Set(admBy.keys())};
}
/**
 * 水位条/占比条分段按顺序累加，超过 100% 的部分截断（算力池与 Colab 池共用唯一实现）。
 * @param {Array<{w: number, bg: string, cls?: string, tip?: string, label?: string}>} raw
 */
function poolClipSegs(raw) {
  const segs = [];
  let sum = 0;
  for (const s of raw) {
    if (sum >= 100) break;
    const w = Math.min(s.w, 100 - sum);
    if (w <= 0) continue;
    sum += w;
    segs.push({...s, w});
  }
  return segs;
}
/**
 * 三方共用成员公平排行组件（唯一实现：常规算力池 / 共享主机 / 共享 Colab 池共用；单人 Colab 池保留 3 格摘要）。
 * @param {{
 *   title: string,
 *   titleTip?: string,
 *   subtitle?: string,
 *   rightHtml?: string,
 *   rightTip?: string,
 *   emptyHtml?: string,
 *   rows?: Array<{
 *     name: string,
 *     user?: string,
 *     bg: string,
 *     isSelf?: boolean,
 *     isAnon?: boolean,
 *     anonSeq?: number,
 *     other?: boolean,
 *     rowTip?: string,
 *     rankHtml?: string,
 *     badgesHtml?: string,
 *     barSegs?: Array<{w: number, bg: string, cls?: string, tip?: string, label?: string}>,
 *     barTip?: string,
 *     duePct?: number,
 *     barEmptyHtml?: string | null,
 *     statMainHtml: string,
 *     statSubHtml?: string,
 *     badgeHtml?: string,
 *   }>,
 *   highlightSelf?: boolean,
 *   idle?: {
 *     foldKey: string,
 *     foldOpen: boolean,
 *     summary: string,
 *     chips: Array<{name: string, bg: string, tipText: string, extraHtml?: string}>,
 *   } | null,
 *   anonIdleText?: string,
 * }} cfg
 */
function poolMemberRankingsHtml(cfg) {
  const titleTipAttr = cfg.titleTip ? ` ${tip(cfg.titleTip)}` : "";
  const rightTipAttr = cfg.rightTip ? ` ${tip(cfg.rightTip)}` : "";
  const hd = `<div class="pm-hd"><div class="pm-hd-l"><span class="sub" style="margin:0"${titleTipAttr}>${esc(cfg.title)}</span>${cfg.subtitle ? `<span class="sm mut">${esc(cfg.subtitle)}</span>` : ""}</div>${cfg.rightHtml ? `<span class="pm-hd-r sm mut num"${rightTipAttr}>${cfg.rightHtml}</span>` : ""}</div>`;
  const rows = Array.isArray(cfg.rows) ? cfg.rows : [];
  const hiSelf = !!cfg.highlightSelf;
  const rowsHtml = rows.map(r => {
    const isSelf = !!r.isSelf;
    const cls = r.isAnon ? "pm-row is-anon" : (hiSelf && isSelf ? "pm-row is-self" : "pm-row");
    const styleAttr = hiSelf && isSelf ? ` style="--pc:${esc(r.bg)}"` : "";
    const rowTipAttr = r.rowTip ? ` ${tip(r.rowTip)}` : "";
    let avHtml = "";
    if (r.isAnon) {
      avHtml = `<span class="fav sm pm-anon-av num" aria-hidden="true">${esc(String(r.anonSeq ?? ""))}</span>`;
    } else {
      const avIn = !r.other ? avatarInner(r.user || r.name) : {has: false, html: esc(pabbr(r.name))};
      avHtml = `<span class="fav sm${avIn.has ? " has-av" : ""}" style="--pc:${esc(r.bg)}" aria-hidden="true">${avIn.has ? avIn.html : esc(pabbr(r.name))}</span>`;
    }
    const nmCls = r.isAnon ? "pm-nm mut" : "pm-nm";
    const segs = Array.isArray(r.barSegs) ? r.barSegs : [];
    const duePct = typeof r.duePct === "number" && Number.isFinite(r.duePct) && r.duePct > 0 ? Math.min(100, r.duePct) : 0;
    const marks = duePct > 0 ? `<b class="due pm-due" style="left:${duePct}%"></b>` : "";
    const barHtml = r.barEmptyHtml != null
      ? r.barEmptyHtml
      : segBar(poolClipSegs(segs), {cls: "bar pm-bar", tip: r.barTip || "", marks});
    const subInner = `${r.statSubHtml || ""}${r.badgeHtml || ""}`;
    const statBlock = `<span class="pm-stat-main">${r.statMainHtml}</span>${subInner ? `<span class="pm-stat-sub">${subInner}</span>` : ""}`;
    return `<div class="${cls}"${styleAttr}${rowTipAttr}><div class="pm-who">${avHtml}${r.rankHtml || ""}<b class="${nmCls}">${esc(r.name)}</b>${r.badgesHtml || ""}</div><div class="pm-bar-wrap">${barHtml}</div><div class="pm-stat sm">${statBlock}</div></div>`;
  }).join("");
  let tailHtml = "";
  if (cfg.idle && Array.isArray(cfg.idle.chips) && cfg.idle.chips.length) {
    const chips = cfg.idle.chips.map(ch =>
      `<span class="pm-ichip" ${tip(ch.tipText)}><i class="dot" style="background:${ch.bg}"></i>${esc(ch.name)}${ch.extraHtml || ""}</span>`
    ).join("");
    tailHtml = `<details class="dfold pool-idle-mems" data-pfold="${esc(cfg.idle.foldKey)}"${cfg.idle.foldOpen ? " open" : ""}><summary class="sm mut">${esc(cfg.idle.summary)}</summary><div class="pm-ichips">${chips}</div></details>`;
  } else if (cfg.anonIdleText) {
    tailHtml = `<div class="pm-idle-note sm mut">${esc(cfg.anonIdleText)}</div>`;
  }
  const bodyHtml = rows.length
    ? `<div class="pm-list">${rowsHtml}</div>`
    : `<div class="pm-idle-note sm mut">${cfg.emptyHtml || ""}</div>`;
  return `<div class="pm-sec">${hd}${bodyHtml}${tailHtml}</div>`;
}
function avatarInfo(n, kind = "user") {
  if (!LIVE || !n) return null;
  const low = String(n).toLowerCase();
  if (kind === "person") {
    if (ME && ME.fleet_person && ME.fleet_person.toLowerCase() === low && "avatar_v" in ME)
      return ME.avatar_v ? {acct: ME.name, v: ME.avatar_v} : null;
    const pk = _ciKey(D.avatars?.people, n);
    const hit = pk ? D.avatars.people[pk] : null;
    return Array.isArray(hit) && hit[0] && hit[1] ? {acct: hit[0], v: hit[1]} : null;
  }
  if (ME && ME.name && ME.name.toLowerCase() === low && "avatar_v" in ME)
    return ME.avatar_v ? {acct: ME.name, v: ME.avatar_v} : null;
  const uk = _ciKey(D.avatars?.users, n);
  return uk && D.avatars.users[uk] ? {acct: uk, v: D.avatars.users[uk]} : null;
}
const avatarUrl = (acct, v) => `api/avatar/${encodeURIComponent(acct)}?v=${encodeURIComponent(v)}`;
function avatarInner(n, extra = "", kind = "user", verHint = null) {
  const info = avatarInfo(n, kind) || (LIVE && verHint && n ? {acct: n, v: verHint} : null), fb = pabbr(n);
  if (!info) return {has: false, html: `${esc(fb)}${extra}`};
  return {has: true, html: `<img class="av-img" src="${esc(avatarUrl(info.acct, info.v))}" alt="" loading="lazy" decoding="async" data-avfb="${esc(fb)}">${extra}`};
}
// 人的头像：有自定义头像用图片，否则缩写 + 全站统一人员配色（复用 knownPersonColor，离线旧快照经防碰撞兜底消解；没有的用主色）；extra 是角上的状态点；kind 默认 "person"，传 "user" 按账号命名空间解析
const pfav = (n, extra = "", cls = "fav", kind = "person") => {
  const c = knownPersonColor(n), av = avatarInner(n, extra, kind);
  return `<span class="${cls}${av.has ? " has-av" : ""}"${c ? ` style="--pc:${esc(c)}"` : ""} aria-hidden="true">${av.html}</span>`;
};
const inkOn = hex => { const m = /^#(..)(..)(..)$/.exec(hex || ""); if (!m) return "#fff";
  const [r, g, b] = m.slice(1).map(x => parseInt(x, 16) / 255); return 0.299 * r + 0.587 * g + 0.114 * b > 0.62 ? "#1d2330" : "#fff"; };
// 标签页图标：有告警时右上角加红点，切到别的标签页也看得到
let ICON_N = -1;
function setIcon(n) {
  if ((n > 0) === (ICON_N > 0) && ICON_N >= 0) return;
  ICON_N = n;
  const svg = LOGO(32).replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"').replace(/ aria-hidden="true"/, "")
    .replace("</svg>", n > 0 ? '<circle cx="26" cy="6" r="6" fill="#E24B4A" stroke="#fff" stroke-width="1.5"/></svg>' : "</svg>");
  document.getElementById("favicon").href = "data:image/svg+xml," + encodeURIComponent(svg);
}
// 导航（宽屏的侧栏、窄屏的底栏与「更多」面板同用这一份，#775）：
// 顶层核心区：总览（#/）、主机（#/hosts）、算力池（#/pool）、共享盘（#/disk，管理员与普通用户入口完全一致）；
// 折叠列表区：主机（末尾 + 接入主机）、项目（末尾 + 新项目）；底部管理区：人员与账号（#/people，仅管理员）、记录（#/log）；
// me 是「我的账号」（侧栏底部、「更多」底部；file:// 打开时没有）
// 每项 {href, ico, label, on, bad（告警数）, full（悬停全名）, ab（收起时的简写）, sub（「更多」里的一行说明）}
const canAddHost = () => !LIVE || !!(ME && (ME.admin ? canOps() : ME.write));
// 问题报告摘要唯一读取（#1186）：总览轻提示等共用；后端按当前登录者严格隔离计数
function reportsSummary() {
  const s = D?.reports_summary;
  const pending = Math.max(0, Number(s?.pending) || 0);
  const total = Math.max(pending, Number(s?.total) || 0);
  return {pending, total};
}
// 当前登录账号是否尚未配置通知推送（侧栏/移动端红点、页签红点、页内引导条与 #/me/push 自动展开表单唯一口径）
const isPushMissing = () => !!(LIVE && ME && ME.account && isPushConfigured((typeof ACC !== "undefined" && ACC.me) || ME) === false);
function navModel(r) {
  const selfView = !!(LIVE && ME && !ME.admin);
  const ka = homeKpiAlertData(selfView);
  const alN = ka.al.length;
  const flOnlyN = ka.fal.length;
  const dkN = ka.dal.length;
  const n = ka.na;
  const hostsUp = (D.hosts || []).filter(h => h.worker_up).length, hostsTotal = (D.hosts || []).length;
  const hostsBad = alN + flOnlyN;
  const top = [
    {k: "home", href: "#/", ico: icon("dash"), label: t("common.nav_home"), on: r.kind === "home", bad: n, full: n ? t("common.core_nav_home_full", {n}) : t("common.nav_home")},
    {k: "hosts", href: "#/hosts", ico: icon("server"), label: t("common.nav_hosts"), ab: t("common.nav_hosts"), on: r.kind === "hosts", bad: hostsBad,
      full: hostsBad ? t("common.core_nav_hosts_full_bad", {up: hostsUp, tot: hostsTotal, bad: hostsBad}) : t("common.core_nav_hosts_full", {up: hostsUp, tot: hostsTotal}),
      sub: hostsTotal ? t("common.core_nav_hosts_sub", {up: hostsUp, tot: hostsTotal}) : t("common.core_nav_hosts_empty")},
  ];
  const poolErr = !selfView && !!D.pool?.error;
  const sharedN = sharedHosts().length;
  if (sharedN || D.pool?.pools?.length || poolErr || (LIVE && ME?.admin)) {
    const ps = D.pool?.pools || [], pbad = poolErr ? 1 : 0;
    const pPend = D.pool?.unique_queued != null ? poolUniqueQueued(ps) : ps.reduce((a, p) => a + (p.queue?.backlog || 0), 0), pFree = ps.reduce((a, p) => a + (p.free_gpus || 0), 0), pGpus = ps.reduce((a, p) => a + (p.gpus || 0), 0);
    top.push({k: "pool", href: "#/pool", ico: icon("zap"), label: t("common.nav_pool"), ab: t("common.nav_pool"), on: r.kind === "pool", bad: pbad,
      full: poolErr ? t("common.core_nav_pool_err_full") : ps.length ? t("common.core_nav_pool_full", {n: ps.length, free: pFree, gpus: pGpus, pend: pPend}) : sharedN ? t("common.core_nav_pool_shared", {n: sharedN}) : t("common.core_nav_pool_none_full"),
      sub: poolErr ? t("common.core_nav_pool_err_sub") : ps.length ? t("common.core_nav_pool_sub", {n: ps.length, free: pFree, gpus: pGpus, pend: pPend}) : sharedN ? t("common.core_nav_pool_shared", {n: sharedN}) : t("common.core_nav_pool_none_sub")});
  }
  const cbPools = typeof colabPoolsList === "function" ? colabPoolsList() : [];
  const cbN = typeof colabNavAlerts === "function" ? colabNavAlerts() : 0;
  const cbInv = typeof colabInvitationCount === "function" ? colabInvitationCount() : Math.max(0, Number(D?.colab_invitation_count) || 0);
  const cbLive = (D.hosts || []).filter(h => isEphemeralHost(h) && h.worker_up).length;
  const cbBal = cbPools.reduce((a, p) => a + (typeof p.balance === "number" ? p.balance : 0), 0);
  const cbHasBal = cbPools.some(p => typeof p.balance === "number");
  const cbInvTxt = cbInv ? t("common.core_nav_cb_inv", {n: cbInv}) : "";
  top.push({k: "colab", href: "#/colab", ico: icon("cloud"), label: t("common.nav_colab"), ab: t("common.nav_colab"), on: r.kind === "colab", bad: cbN,
    full: cbPools.length
      ? t("common.core_nav_cb_full", {
          n: cbPools.length, live: cbLive,
          bal: cbHasBal ? t("common.core_nav_cb_bal", {bal: g1(cbBal)}) : "",
          inv: cbInvTxt ? `${langResolved() === "en" ? ", " : "，"}${cbInvTxt}` : "",
          al: cbN > cbInv ? t("common.core_nav_cb_al", {n: cbN - cbInv}) : "",
        })
      : (cbInvTxt ? t("common.core_nav_cb_inv_full", {inv: cbInvTxt}) : t("common.core_nav_cb_none_full")),
    sub: cbInvTxt
      ? (cbPools.length ? t("common.core_nav_cb_inv_sub", {n: cbInv, pools: cbPools.length}) : cbInvTxt)
      : (cbPools.length ? t("common.core_nav_cb_sub", {n: cbPools.length, live: cbLive, bal: cbHasBal ? t("common.core_nav_cb_bal_sub", {bal: g1(cbBal)}) : ""}) : t("common.core_nav_cb_none_sub"))});
  const hasPlatformDk = !!(D.disk?.df || D.disk?.error);
  const hasDriveDk = typeof hasDriveDisk === "function" && hasDriveDisk();
  if (hasPlatformDk || hasDriveDk) {
    const diskSubTxt = D.disk?.df ? t("common.core_nav_disk_free", {free: GB(D.disk.df.free)}) : D.disk?.error ? t("common.core_nav_disk_err") : "Google Drive";
    top.push({k: "disk", href: "#/disk", ico: icon("db"), label: t("common.nav_disk"), ab: t("common.nav_disk"), on: r.kind === "disk", bad: dkN,
      full: dkN ? t("common.core_nav_disk_full_al", {sub: diskSubTxt, n: dkN}) : t("common.core_nav_disk_full", {sub: diskSubTxt}), sub: diskSubTxt});
  }
  const myProjs = ownProjects();
  const secs = [
    {id: "proj", name: t("common.nav_projects"), ct: myProjs.length, empty: t("common.no_data"), items: myProjs.map(p => ({id: p.id, href: `#/p/${encodeURIComponent(p.id)}`, on: r.kind === "p" && r.id === p.id,
      ico: `<span class="av" style="background:${color(p.id)};color:${inkOn(D.colors[p.id])}">${esc(abbr(p.id))}</span>`, label: p.title || p.id, bad: p.alerts || 0,
      full: `${p.title || p.id}${p.alerts ? t("common.core_nav_proj_al", {n: p.alerts}) : ""}${p.no_work_since ? (langResolved() === "en" ? ` (${noWorkLabel()})` : `（${noWorkLabel()}）`) : ""}`,
      sub: p.no_work_since ? noWorkLabel() : p.generated ? t("common.core_nav_proj_upd", {ts: ts(p.generated)}) : ""})).concat(archItem(r), otherProjItem(r), newProjItem(r))},
  ];
  const manageItems = [];
  if (!selfView) {
    const pplN = Object.keys(fops(false).people || {}).length;
    manageItems.push({k: "people", href: "#/people", ico: icon("users"), label: t("common.nav_people"), ab: t("common.nav_people_short"),
      on: r.kind === "people", bad: 0,
      full: t("common.nav_people"), sub: pplN ? t("common.core_nav_people_sub", {n: pplN}) : t("common.core_nav_people_empty")});
  }
  if (LIVE && ME?.admin) {
    const actManualN = (D?.announcements || []).filter(a => (a?.source || "manual") === "manual").length;
    manageItems.push({k: "announce", href: "#/announcements", drw: "#/announcements", ico: icon("bell"), label: t("common.nav_announcements"), ab: t("common.nav_announcements"),
      on: r.drw?.k === "announce", bad: 0,
      full: actManualN ? t("common.core_nav_ann_full_n", {n: actManualN}) : t("common.core_nav_ann_full"),
      sub: actManualN ? t("common.core_nav_ann_sub_n", {n: actManualN}) : t("common.core_nav_ann_sub")});
  }
  if (LIVE) {
    manageItems.push({k: "log", href: "#/log", ico: icon("clock"), label: t("common.nav_log"), ab: t("common.nav_log"),
      on: r.kind === "log", bad: 0,
      full: t("common.core_nav_log_full"), sub: t("common.core_nav_log_sub")});
  }
  if (manageItems.length) secs.push({id: "manage", name: t("common.nav_manage"), ct: "", sep: true, items: manageItems});
  const pushMissing = isPushMissing();
  const pushTip = pushMissing ? t("common.nav_push_unset") : "";
  const meRoleLbl = LIVE && ME ? roleDisplayName(ME.role, ME.role_name) : "";
  const meEntryLbl = LIVE && ME ? entryDisplayName(ME.entry, ME.entry_name) : "";
  const meFullBase = LIVE && ME
    ? (ME.admin
      ? t("common.nav_account_admin_full", {name: ME.name, role: meRoleLbl, entry: meEntryLbl})
      : t("common.nav_account_full", {name: ME.name, role: meRoleLbl}))
    : "";
  const me = LIVE && ME ? {k: "me", href: "#/me", ico: accAv(ME.name, " nv"), label: ME.name, ab: t("common.nav_me_short"), on: r.kind === "me", cls: "me",
    dot: pushMissing, dotTip: pushTip,
    full: `${meFullBase}${pushTip ? ` · ${pushTip}` : ""}`,
    sub: ME.admin ? `${meRoleLbl} · ${meEntryLbl}` : meRoleLbl} : null;
  return {top, secs, me, alN, flN: flOnlyN, dkN, cbN};
}
// 项目段末尾的「已归档 N 个」（有归档的项目时才有）：打开已归档的抽屉，在那里恢复（#97）
function archItem(r) {
  const A = D.archived || [];
  return A.length ? [{href: DH.arch(), on: r.drw?.k === "arch", ico: `<span class="hico">${icon("archive")}</span>`, label: t("common.core_nav_arch_lbl", {n: A.length}), ab: t("common.nav_archive_short"),
    full: `${t("common.nav_archive")}: ${A.map(e => e.title || e.id).join(langResolved() === "en" ? ", " : "、")}`, sub: A.map(e => e.title || e.id).join(langResolved() === "en" ? ", " : "、")}] : [];
}
// 管理员侧栏轻量只读入口「他人项目 (M)」（数据取 /api/projects?scope=all 中 readonly && !archived 按条目计数）
function otherProjItem(r) {
  if (!canUseFullScope()) return [];
  const n = OTHER_PROJS.items.length;
  if (!n) return [];
  return [{href: DH.otherProjs(), drw: DH.otherProjs(), on: r.drw?.k === "otherproj", ico: `<span class="hico">${icon("users")}</span>`,
    label: t("common.nav_other_projects", {n}), ab: t("common.nav_other_projects_short"),
    full: t("common.nav_other_projects_tip"), sub: OTHER_PROJS.items.map(e => e.title || e.id).slice(0, 4).join(langResolved() === "en" ? ", " : "、")}];
}
// 常驻「新项目」入口权限与侧栏项（#690 U3b / Q16、#754）：点击打开 AI 登记项目轻量抽屉，不新增网页直建项目的后端写接口
const canNewProject = () => !LIVE || !!(ME && (ME.admin || ME.write));
function newProjItem(r) {
  if (!canNewProject()) return [];
  return [{href: "#/project/new", drw: "#/project/new", ico: `<span class="hico">${icon("plus")}</span>`, label: t("common.nav_new_project"), ab: t("common.nav_new_project_short"),
    on: r.drw?.k === "newproj", cls: "nav-add",
    full: t("common.core_nav_newp_full"), sub: t("common.core_nav_newp_sub")}];
}
// 两页各自记住折叠状态。旧版偏好迁移期结束后可删 tblPoolFold 回退。
function poolFold(scope, toggleKey = "") {
  const name = scope + "PoolFold";
  const folds = ST.get(name, null) ?? ST.get("tblPoolFold", {});
  if (toggleKey) {
    folds[toggleKey] = !folds[toggleKey];
    ST.set(name, folds);
  }
  return folds;
}
// 按算力池把主机分组（总览主机区、主机页、抽屉切台顺序与总览时间线共用）：算力池组在前（保持各池首次出现顺序），未入池「其他主机」固定放最后
function groupHostsByPool(hosts) {
  const by = new Map(), pools = [];
  let other = null;
  for (const h of hosts) {
    const k = h.pool_id ? "p:" + h.pool_id : "";
    let g = by.get(k);
    if (!g) {
      g = {key: k, id: h.pool_id || "", label: h.pool_id ? (h.pool_label || h.pool_id) : t("common.core_other_hosts"), pool: !!h.pool_id, hosts: []};
      by.set(k, g);
      if (g.pool) pools.push(g); else other = g;
    }
    g.hosts.push(h);
  }
  return other ? [...pools, other] : pools;
}
function side(r, nm = navModel(r)) {
  const {top, secs, me} = nm, fold = ST.get("fold", {});
  const mini = document.body.classList.contains("mini");
  const sec = (id, name, n, body) => `<div class="nsec ${fold[id] ? "fold" : ""}" data-sec="${id}" role="button" tabindex="0"
    aria-expanded="${!fold[id]}">${icon("chev")}${name}<span class="ct">${n}</span></div><div class="grp">${body}</div>`;
  const item = x => `<a class="nav ${x.on ? "on" : ""}${x.cls ? " " + x.cls : ""}" href="${x.href}"${x.drw ? ` data-drw="${esc(x.drw)}"` : ""}${x.dotTip ? ` aria-label="${esc(x.full || x.label)}"` : ""} ${mini ? tip(x.full || x.label) : ""}>
    ${x.ico}<span class="lbl">${esc(x.label)}</span>${x.tag ? `<span class="nav-tag">${x.tag}</span>` : ""}${x.ab ? `<span class="ab">${esc(x.ab)}</span>` : ""}${x.bad ? `<span class="ct bad">${x.bad}</span>` : x.dot ? `<span class="nav-dot" role="img" aria-label="${esc(x.dotTip || t("common.core_alert_aria"))}"${x.dotTip ? ` title="${esc(x.dotTip)}"` : ""}></span>` : ""}</a>`;
  let s = `<div class="brand-bar"><a class="brand" href="#/" aria-label="labmon ${esc(t("common.dashboard"))}">${LOGO()}<span class="lbl"><b>labmon</b><small>${esc(t("common.brand_sub"))}</small></span></a>`
    + `<button type="button" class="side-tgl" data-side title="${esc(t(mini ? "common.nav_side_expand_tip" : "common.nav_side_collapse_tip"))}" aria-label="${esc(t(mini ? "common.nav_side_expand" : "common.nav_side_collapse"))}">${icon(mini ? "expand" : "collapse")}</button></div>`;
  // 上段是一级工作台入口，下方聚焦项目列表，分隔线下是管理入口
  s += `<div class="top1">${top.map(item).join("")}</div>`;
  for (const g of secs) s += (g.sep ? `<div class="zsep"></div>` : "") + sec(g.id, g.name, g.ct,
    g.items.map(item).join("") || `<div class="nav" style="cursor:default;color:var(--side-mut)"><span class="lbl">${g.empty}</span></div>`);
  const helpItem = {href: "#/help", ico: icon("help"), label: t("common.nav_help"), ab: t("common.nav_help"), on: r.drw?.k === "help", cls: "help-nav",
    full: t("common.nav_help")};
  s += `<div class="sfoot"><div class="account-row">${me ? item(me) : ""}<span class="account-acts">${langToggleHtml({variant: "side"})}${themeToggleBtn({variant: "side"})}</span></div>${item(helpItem)}</div>`;
  return s;
}
// 窄屏可编辑底栏（#448、#766、#1121）：管理员默认 4 主 + 更多（总览·项目·主机·算力池），普通用户默认 3 主 + 更多（总览·项目·算力池，无池回退主机；去掉共享盘与我的）；支持 1–4 项本地自定义（TABBAR_VER=2 存量旧布局一次性切回新默认）、项目浮层与长按编辑
let MORE = false, MORE_EDIT = false, MORE_ERR = "", PROJ_POP = false;
const TABBAR_MAX = 4, TABBAR_VER = 2;
const tabbarKey = () => `tabbar:${LIVE && ME ? `${ME.admin ? "admin" : "user"}:${ME.name}` : "static"}`;
const saveTabbarIds = ids => ST.set(tabbarKey(), {v: TABBAR_VER, ids});
function tabbarDefaults(byId = null) {
  if (isAdminView()) return ["home", "projects", "hosts", "pool"];
  if (byId && !byId.has("pool") && byId.has("hosts")) return ["home", "projects", "hosts"];
  return ["home", "projects", "pool"];
}
function tabbarCatalog(r, nm = navModel(r)) {
  const {top, secs, me} = nm;
  const fsec = secs.find(g => g.id === "manage");
  const myPs = ownProjects();
  const pBad = myPs.reduce((a, p) => a + (p.alerts || 0), 0);
  const items = [];
  const push = (id, grp, x) => items.push({...x, id, grp});
  const commonGrp = t("common.core_grp_common");
  const home = top.find(x => x.k === "home");
  if (home) push("home", commonGrp, {...home, tbLabel: t("common.nav_home")});
  push("projects", commonGrp, {
    href: myPs.length === 1 ? `#/p/${encodeURIComponent(myPs[0].id)}` : "#",
    ico: icon("list"), label: t("common.core_proj_agg"), tbLabel: t("common.nav_projects"), on: r.kind === "p", bad: pBad,
    sub: myPs.length
      ? t(myPs.length > 1 ? "common.core_proj_cnt_multi" : "common.core_proj_cnt_one", {n: myPs.length})
      : t(canNewProject() ? "common.core_proj_empty_new" : "common.core_proj_empty"),
    isProjAgg: true,
  });
  const hosts = top.find(x => x.k === "hosts");
  if (hosts) push("hosts", commonGrp, {...hosts, tbLabel: t("common.nav_hosts")});
  const pool = top.find(x => x.k === "pool");
  if (pool) push("pool", commonGrp, {...pool, tbLabel: t("common.nav_pool")});
  const colab = top.find(x => x.k === "colab");
  if (colab) push("colab", commonGrp, {...colab, tbLabel: t("common.nav_colab")});
  const disk = top.find(x => x.k === "disk");
  if (disk) push("disk", commonGrp, {...disk, tbLabel: t("common.nav_disk")});
  if (me) push("me", commonGrp, {...me, label: t("common.nav_account"), tbLabel: t("common.core_nav_me_tb")});
  for (const x of fsec?.items || []) {
    const tbLabel = x.k === "people" ? t("common.nav_people_short") : x.k === "announce" ? t("common.nav_announcements") : x.k === "log" ? t("common.nav_log") : x.ab || x.label;
    push(x.k, fsec.name, {...x, tbLabel});
  }
  for (const x of secs.find(g => g.id === "proj")?.items || []) {
    if (x.id) push(`p:${x.id}`, t("common.nav_projects"), {...x, tbLabel: short(x.label)});
  }
  return items;
}
function tabbarSlots(r, nm = navModel(r)) {
  const cat = tabbarCatalog(r, nm), byId = new Map(cat.map(x => [x.id, x]));
  const k = tabbarKey(), raw = ST.get(k, null);
  let saved = null;
  if (raw && typeof raw === "object" && !Array.isArray(raw) && raw.v === TABBAR_VER && Array.isArray(raw.ids)) {
    saved = raw.ids;
  } else if (raw !== null) {
    ST.del(k);
  }
  let ids = Array.isArray(saved) ? saved.filter((id, i, arr) => typeof id === "string" && arr.indexOf(id) === i && byId.has(id)).slice(0, TABBAR_MAX) : [];
  if (!ids.length) ids = tabbarDefaults(byId).filter(id => byId.has(id)).slice(0, TABBAR_MAX);
  if (!ids.length && byId.has("home")) ids = ["home"];
  return {ids, items: ids.map(id => byId.get(id)), cat, byId};
}
function tabbarEditAct(act, id) {
  const r = route(), {ids, byId} = tabbarSlots(r);
  MORE_ERR = "";
  if (act === "edit") { MORE = true; MORE_EDIT = true; PROJ_POP = false; return drawNav(r); }
  if (act === "done") { MORE_EDIT = false; return drawNav(r); }
  if (act === "reset") { ST.del(tabbarKey()); return drawNav(r); }
  const cur = [...ids];
  if (act === "rm") {
    if (cur.length <= 1) { MORE_ERR = t("common.core_tb_min"); return drawNav(r); }
    saveTabbarIds(cur.filter(x => x !== id));
    return drawNav(r);
  }
  if (act === "left" || act === "right") {
    const i = cur.indexOf(id), j = i + (act === "left" ? -1 : 1);
    if (i >= 0 && j >= 0 && j < cur.length) {
      [cur[i], cur[j]] = [cur[j], cur[i]];
      saveTabbarIds(cur);
    }
    return drawNav(r);
  }
  if (act === "toggle") {
    if (!byId.has(id)) return;
    if (cur.includes(id)) {
      if (cur.length <= 1) { MORE_ERR = t("common.core_tb_min"); return drawNav(r); }
      saveTabbarIds(cur.filter(x => x !== id));
    } else {
      if (cur.length >= TABBAR_MAX) { MORE_ERR = t("common.core_tb_max", {max: TABBAR_MAX}); return drawNav(r); }
      saveTabbarIds([...cur, id]);
    }
    return drawNav(r);
  }
}
function projPop(r) {
  const ps = ownProjects();
  if (!PROJ_POP || ps.length === 1) return "";
  const rows = ps.length
    ? ps.map(p => `<a class="pp-row${r.kind === "p" && r.id === p.id ? " on" : ""}" href="#/p/${encodeURIComponent(p.id)}" role="menuitem">
        <span class="dot" style="background:${color(p.id)}"></span><span class="pp-name">${esc(p.title || p.id)}</span>
        ${p.alerts ? `<span class="badge b-bad">${p.alerts}</span>` : ""}</a>`).join("")
    : `<div class="pp-empty sm mut">${esc(t("common.core_proj_empty"))}</div>`;
  const addRow = canNewProject()
    ? `<a class="pp-row pp-add${r.drw?.k === "newproj" ? " on" : ""}" href="#/project/new" data-drw="#/project/new" role="menuitem">${icon("plus")}<span class="pp-name">${esc(t("common.nav_new_project"))}</span></a>`
    : "";
  return `<div class="pp-scrim" data-tbproj="close"></div><div class="pp-card" role="menu" aria-label="${esc(t("common.aria_project_picker"))}">
    <div class="pp-hd"><b class="sm">${esc(t("common.aria_project_picker"))}</b><span class="sm mut">${esc(t("common.core_tb_count", {n: ps.length}))}</span></div>
    <div class="pp-list">${rows}${addRow}</div></div>`;
}
function tabbar(r, nm = navModel(r)) {
  const {items, cat} = tabbarSlots(r, nm), inBar = new Set(items.map(x => x.id));
  const rest = cat.filter(x => !inBar.has(x.id) && !x.isProjAgg);
  const tab = (x, attr, extraCls = "") => `<a class="tb${extraCls}${x.on ? " on" : ""}" ${attr} ${x.on ? 'aria-current="page"' : ""}>
    <span class="tbi">${x.ico}${x.bad ? `<span class="tbb">${x.bad > 99 ? "99+" : x.bad}</span>` : x.dot ? `<span class="tbb dot"></span>` : ""}</span><span>${esc(x.tbLabel || x.label)}</span></a>`;
  const tabs = items.map(x => {
    const on = !MORE && (x.isProjAgg ? (x.on || PROJ_POP) : x.on);
    const attr = x.isProjAgg
      ? `href="${esc(x.href)}" data-tbproj="tap" data-tbslot="${esc(x.id)}" role="button" aria-expanded="${PROJ_POP}"`
      : `href="${esc(x.href)}"${x.drw ? ` data-drw="${esc(x.drw)}"` : ""} data-tbslot="${esc(x.id)}"`;
    return tab({...x, on}, attr);
  });
  const moreOn = MORE || (!items.some(x => x.on) && rest.some(x => x.on));
  tabs.push(tab({ico: icon("dots"), label: t("common.nav_more"), tbLabel: t("common.nav_more"), on: moreOn, dot: rest.some(x => x.bad || x.dot)}, `href="#" data-more role="button" aria-expanded="${MORE}"`, " tb-more"));
  return tabs.join("");
}
function morePanel(r, nm = navModel(r)) {
  if (MORE_EDIT) {
    const {ids, items, cat} = tabbarSlots(r, nm), picked = new Set(ids);
    const slotChips = items.map((x, i) => `<div class="tbed-slot">
      <span class="tbed-sn">${esc(x.tbLabel || x.label)}</span>
      <span class="tbed-mv">
        <button type="button" class="ib" data-tb="left" data-id="${esc(x.id)}" ${i === 0 ? "disabled" : ""} aria-label="${esc(t("common.core_tb_left"))}">${icon("chevl")}</button>
        <button type="button" class="ib" data-tb="right" data-id="${esc(x.id)}" ${i === items.length - 1 ? "disabled" : ""} aria-label="${esc(t("common.core_tb_right"))}">${icon("chevr")}</button>
        <button type="button" class="ib" data-tb="rm" data-id="${esc(x.id)}" ${items.length <= 1 ? "disabled" : ""} aria-label="${esc(t("common.core_tb_rm"))}">${icon("x")}</button>
      </span></div>`).join("");
    const groups = [];
    const byGrp = new Map();
    for (const x of cat) {
      if (!byGrp.has(x.grp)) { const arr = []; byGrp.set(x.grp, arr); groups.push([x.grp, arr]); }
      byGrp.get(x.grp).push(x);
    }
    const candRow = x => {
      const on = picked.has(x.id);
      return `<button type="button" class="mrow tbed-cand${on ? " on" : ""}" data-tb="toggle" data-id="${esc(x.id)}" aria-pressed="${on}">
        <span class="mic">${x.ico}</span><span class="mt"><b>${esc(x.label)}</b>${x.sub ? `<span class="sm mut">${esc(x.sub)}</span>` : ""}</span>
        <span class="badge ${on ? "b-ok" : "b-mute"}">${esc(t(on ? "common.core_tb_in" : "common.core_tb_add"))}</span></button>`;
    };
    return `<div class="mhd"><b>${esc(t("common.nav_edit_bar"))}</b><div class="mhd-acts"><button type="button" class="btn mini-btn" data-tb="reset">${esc(t("common.core_tb_reset"))}</button><button type="button" class="btn pri mini-btn" data-tb="done">${esc(t("common.core_tb_done"))}</button></div></div>
      <div class="mgrp">${esc(t("common.core_tb_cur", {n: items.length, max: TABBAR_MAX}))}</div>
      <div class="mcard tbed-slots">${slotChips}<div class="tbed-slot locked"><span class="tbed-sn">${esc(t("common.nav_more"))}</span><span class="sm mut">${esc(t("common.core_tb_fixed"))}</span></div></div>
      ${MORE_ERR ? `<div class="rn-err" style="margin-top:6px">${esc(MORE_ERR)}</div>` : ""}
      ${groups.map(([g, xs]) => `<div class="mgrp">${esc(g)}</div><div class="mcard">${xs.map(candRow).join("")}</div>`).join("")}`;
  }
  const {top, secs, me} = nm;
  const {ids: barIds} = tabbarSlots(r, nm), inBar = new Set(barIds);
  const row = x => `<a class="mrow${x.on ? " on" : ""}" href="${x.href}"${x.drw ? ` data-drw="${esc(x.drw)}"` : ""}><span class="mic">${x.ico}</span><span class="mt"><b>${esc(x.label)}</b>${x.sub ? `<span class="sm mut">${esc(x.sub)}</span>` : ""}</span>
    ${x.bad ? `<span class="badge b-bad">${x.bad}</span>` : x.dot ? `<span class="badge b-bad mrow-dot-tag"${x.dotTip ? ` title="${esc(x.dotTip)}"` : ""}>${esc(t("common.core_tb_no_push"))}</span>` : ""}${icon("chevr")}</a>`;
  const grp = (name, rows) => rows.length ? `<div class="mgrp">${name}</div><div class="mcard">${rows.join("")}</div>` : "";
  const quick = [], quickKeys = new Set();
  const qItem = x => `<a class="mq-item${x.on ? " on" : ""}" href="${x.href}"${x.drw ? ` data-drw="${esc(x.drw)}"` : ""}><span class="mic">${x.ico}</span><span class="mt"><b>${esc(x.label)}</b><span class="sm mut">${esc(x.sub || "")}</span></span>${x.bad ? `<span class="badge b-bad">${x.bad}</span>` : ""}</a>`;
  const manageItems = secs.find(g => g.id === "manage")?.items || [];
  // 右下「更多」顶部快捷网格优先放不在底栏的高频入口，并与底栏及下方分组自动去重（#775、#1111、#1121）
  const quickCands = [
    top.find(x => x.k === "colab"),
    top.find(x => x.k === "disk"),
    top.find(x => x.k === "pool"),
    top.find(x => x.k === "hosts"),
    manageItems.find(x => x.k === "people"),
    manageItems.find(x => x.k === "announce"),
    manageItems.find(x => x.k === "log"),
    top.find(x => x.k === "home"),
    {k: "help", href: "#/help", ico: icon("help"), label: t("common.nav_help"), sub: t("common.core_nav_help_sub"), on: r.drw?.k === "help"},
  ];
  for (const x of quickCands) {
    if (!x || inBar.has(x.k) || quickKeys.has(x.k)) continue;
    quick.push(qItem(x));
    quickKeys.add(x.k);
  }
  const quickBar = `<div class="mquick${quick.length === 1 ? " single" : ""}">${quick.join("")}</div>`;
  const renderSec = g => {
    if (g.id === "manage") {
      const rest = g.items.filter(x => !quickKeys.has(x.k) && !inBar.has(x.k));
      return grp(g.name, rest.map(row));
    }
    return grp(g.name, g.items.flatMap(x => [row(x), ...(x.subs || []).map(([label, href, ico]) => row({label, href, ico, on: location.hash === href}))]));
  };
  const restTop = top.filter(x => !quickKeys.has(x.k) && !inBar.has(x.k));
  return `<div class="mhd"><b>${esc(t("common.nav_all"))}</b><div class="mhd-acts"><button type="button" class="btn mini-btn" data-tb="edit">${esc(t("common.nav_edit_bar"))}</button><button class="ib" data-more aria-label="${esc(t("common.close"))}">${icon("x")}</button></div></div>`
    + quickBar
    + grp(t("common.core_grp_workbench"), restTop.map(row)) + secs.map(renderSec).join("")
    + `<div class="account-row mcard">${me ? row(me) : ""}<span class="account-acts">${langToggleHtml({variant: "more"})}${themeToggleBtn({variant: "more"})}</span></div>`;
}
document.body.classList.toggle("mini", ST.get("mini", false));

let LAST_HOSTS_TAB = "";
const hostTabLabel = k => (k === "all" || k === "scm" || k === "custom") ? t("common.core_htab_" + k) : "";
function hostBackCrumbs(h) {
  if (h && isEphemeralHost(h)) return [{label: t("common.nav_colab"), href: "#/colab"}];
  const out = [{label: t("common.nav_hosts"), href: "#/hosts"}];
  let sub = "";
  if (h && isLocalDiskHost(h) && (LAST_HOSTS_TAB === "custom" || !LAST_HOSTS_TAB)) sub = "custom";
  else if (LAST_HOSTS_TAB === "scm" && hasScmTab()) sub = "scm";
  if (sub && hostTabLabel(sub)) out.push({label: hostTabLabel(sub), href: "#/hosts/" + sub});
  return out;
}
function crumbHtml(crumbs) {
  if (!crumbs?.length) return "";
  return `<nav class="bcrumbs" aria-label="${esc(t("common.aria_back_nav"))}">${crumbs.map((c, i) => {
    const last = i === crumbs.length - 1;
    const cls = last ? "crumb-lnk crumb-last" : "crumb-lnk crumb-parent";
    return `<a class="${cls}" href="${esc(c.href)}" aria-label="${esc(t("common.aria_back_to", {label: c.label}))}">${last ? icon("chevl") : ""}<span>${esc(c.label)}</span></a><span class="crumb-sep${last ? " crumb-last" : " crumb-parent"}" aria-hidden="true">/</span>`;
  }).join("")}</nav>`;
}
function collectButton(busy) {
  const label = t(busy ? "common.core_collect_ing" : "common.core_collect_now");
  return `<button class="btn" data-now ${busy ? 'disabled aria-busy="true"' : ""} ${tip(busy ? label : t("common.core_collect_tip"))} aria-label="${esc(label)}">${icon("renew", busy)}<span class="dsk">${esc(label)}</span></button>`;
}
const announceTopBar = () => announceBannerHtml(D?.announcements, {
  snap: D,
  manageHref: LIVE && ME?.admin ? "#/announcements" : "",
});
let TOP_TITLE = "";
function topbar(r, colab = null) {
  const annHtml = announceTopBar();
  const fs = r.kind === "p" ? frameState(r.id) : null, gen = fs?.now || D.generated, off = OFFLINE || fs?.offline;
  const offKind = OFFLINE ? NET_STATE : (fs?.offlineKind || "");
  const age = Date.now() / 1000 - gen, stale = age > 300;
  let title = t("common.overview_title"), crumbs = null, extra = "", rightAct = "";
  if (r.kind === "home") {
    extra = homeSessionPill();
    rightAct = `<button type="button" class="btn home-cust-btn" data-drw="${esc(DH.homeCustom())}" ${tip(t("common.core_cust_tip"))} aria-label="${esc(t("common.core_cust_aria"))}">${icon("sliders")}<span class="dsk">${esc(t("common.core_cust_btn"))}</span></button>`;
  } else if (r.kind === "hosts") {
    title = t("common.nav_hosts");
    extra = hostsTabs(r.tab) + viewScopeSegHtml("common.vscope_hosts_all");
    if (canAddHost() && (!r.tab || r.tab === "all" || r.tab === "custom")) {
      rightAct = `<button type="button" class="btn pri mini-btn hosts-add-btn" data-drw="#/ext/new" ${tip(t("common.core_add_host_tip"))}>${icon("plus")}<span>${esc(t("common.core_add_host"))}</span></button>`;
    }
  } else if (r.kind === "host") {
    const h = D.hosts.find(x => x.id === r.id);
    title = h ? h.label : r.id; crumbs = hostBackCrumbs(h); extra = h ? hostStateBadge(h, D?.generated) : "";
  } else if (r.kind === "pool") {
    title = t("common.nav_pool");
    const {shared, tab, count} = poolPageState(r);
    if (shared.length || (LIVE && ME?.admin)) {
      extra = resourceTabs(t("common.core_res_pool_type"), "#/pool", tab, [
        ["all", t("common.core_res_pool_all"), `<span class="ct">${count}</span>`],
        ["shared", t("common.core_res_pool_shared"), `<span class="ct">${shared.length}</span>`],
      ]);
    }
    extra += viewScopeSegHtml("common.vscope_pools_all");
    if (tab === "all") rightAct = poolNewBtn("mini-btn pri");
    else if (LIVE && ME?.admin) rightAct = `<button class="btn mini-btn pri" type="button" ${canOps() ? 'data-drw="#/pool/shared/new"' : `disabled ${tip(t("common.core_no_host_perm"))}`}>${esc(t("common.core_add_shared_host"))}</button>`;
  } else if (r.kind === "colab") {
    title = t("common.nav_colab");
    const model = colab || colabPageModel();
    const {mine, sharedByOthers} = model;
    const activeTab = colabPageTab(r, model);
    extra = resourceTabs(t("common.core_res_cb_type"), "#/colab", activeTab, [
      ["mine", t("common.core_res_cb_mine"), mine.length ? `<span class="ct">${mine.length}</span>` : ""],
      ["shared", t("common.core_res_cb_shared"), `<span class="ct">${sharedByOthers.length}</span>`],
    ]) + viewScopeSegHtml("common.vscope_pools_all");
    rightAct = colabDriveOauthTopBtn(model, activeTab, r);
  } else if (r.kind === "disk") {
    title = t("common.nav_disk");
    const dm = typeof diskTabsModel === "function" ? diskTabsModel(r) : null;
    extra = dm && dm.tabs.length > 1
      ? (LIVE && window.__LABMON_V2__?.mountDisk ? '<nav id="v2-disk-tabs" class="ftabs" data-own></nav>' : resourceTabs(t("disk.tabs_aria"), "#/disk", dm.activeTab, dm.tabs))
      : "";
  } else if (r.kind === "people") {
    title = t("common.nav_people");
  } else if (r.kind === "log") {
    title = t("common.nav_log"); extra = LIVE ? '<nav id="v2-log-tabs" class="ftabs lgtabs" data-own></nav>' : "";
  } else if (r.kind === "p") {
    const p = D.projects.find(x => x.id === r.id);
    const meta = !p ? D.proj_meta?.[r.id] : null;
    const op = otherProjOf(r.id);
    title = p?.title || meta?.title || op?.title || r.id;
  } else if (r.kind === "me") {
    TOP_TITLE = t("common.nav_account");
    return annHtml + `<div class="account-content account-top"><h1>${esc(TOP_TITLE)}</h1>${LIVE && ME?.account ? meTabs(r.tab) : ""}
      ${off ? `<div class="account-feedback" role="status">${offBadge(off, "", offKind)}</div>` : ""}</div>`;
  }
  TOP_TITLE = title;
  const upd = `<span class="sm mut nw" style="${stale ? "color:var(--bad);font-weight:600" : ""}" ${tip(t("common.core_upd_tip", {ts: ts(gen)}))}><span class="dsk">${tsMD(gen)} </span>${tsHM(gen)}<span class="dsk">${esc(t("common.core_upd_lbl"))}</span>${stale ? esc(t("common.core_upd_stale", {m: Math.round(age / 60)})) : ""}</span>`;
  if (r.kind === "p") {
    const p = D.projects.find(x => x.id === r.id);
    const meta = !p ? D.proj_meta?.[r.id] : null;
    const op = otherProjOf(r.id);
    const isOtherProj = (!p && !!(meta || op)) || isReadonlyProject(p);
    const isOtherProjRo = isAdminView() && isOtherProj;
    const writable = canWrite(r.id), busy = BUSY || fs?.busy;
    const ownerLbl = p?.owner || meta?.person || op?.owner || "";
    const pCrumbs = isOtherProj ? [{label: t("common.nav_home"), href: "#/"}, {label: t("common.nav_pool"), href: "#/pool"}] : [{label: t("common.nav_home"), href: "#/"}];
    const otherBadge = isOtherProjRo
      ? `<span class="badge b-mute proj-other-tag" ${tip(t("common.core_other_proj_tip"))}>${esc(ownerLbl ? t("common.core_other_proj_ro_banner", {name: ownerLbl}) : t("common.core_other_proj_ro_unnamed"))}</span>`
      : "";
    const manageAct = LIVE && (!isOtherProj || !!ME?.admin)
      ? (canOpenMaintenance(r.id)
        ? popMenu("proj-more", r.id, {label: t("common.nav_more"), cls: "btn", ariaLabel: t("common.nav_more")}, [
            {label: t("common.feat_maintenance_retry_label"), ico: "renew", drw: DH.maint(r.id), attrs: 'data-maint-entry="1"'},
            {label: t("common.core_manage"), ico: "gear", drw: DH.proj(r.id)},
          ])
        : `<button class="btn" data-drw="${esc(DH.proj(r.id))}" aria-label="${esc(t("common.core_manage"))}" ${tip(t("common.core_manage_tip"))}>${icon("gear")}<span class="dsk">${esc(t("common.core_manage"))}</span></button>`)
      : "";
    return annHtml + `<div class="project-title">${crumbHtml(pCrumbs)}${projectColorDot(D.colors?.[r.id] || color(r.id))}<h1 ${tip(title)}>${esc(title)}</h1>${otherBadge}</div>
      ${upd}
      <div class="project-actions">${writable ? `<button class="btn" data-now ${busy ? "disabled" : ""} ${tip(t("common.core_collect_tip"))} aria-label="${esc(t("common.core_collect_now"))}">${icon("renew")}<span class="dsk">${esc(t("common.core_collect_now"))}</span></button>` : ""}
        ${manageAct}</div>
      <div class="project-feedback" role="status">${offBadge(off, "", offKind) || (busy ? `<span class="sm mut">${esc(t("common.core_collect_ing"))}</span>` : "")}</div>`;
  }
  return annHtml + `${crumbHtml(crumbs)}<h1>${esc(title)}</h1>${extra}<span class="sp"></span>
    ${offBadge(off, "", offKind)}
    ${upd}
    ${rightAct}
    ${canWrite() ? collectButton(BUSY) : ""}
    `;
}

/* ---------- 非首屏重模块按需懒加载与空闲预热（#1796 PR-2） ---------- */
// HTTP 在线模式仅同步加载 i18n、common、ov-core、ov-home、ov-app，其余重模块经 __LABMON_LAZY_MODULES__ 并发去重懒加载并在首屏后空闲预热；
// 离线单文件（inline=True）不注入清单，全部模块已就位，ensureOverviewModules 立即 resolve。
const OV_LAZY_ALL = ["v2-runtime", "v2-overview", "ov-help", "ov-account", "ov-sched", "ov-storage", "ov-fleet", "ov-fleetops", "ov-fleetgrab", "ov-project", "ov-colab", "ov-announce", "v2-log", "v2-people", "v2-disk", "v2-ops", "v2-colab"];
const OV_LAZY_LOADED = new Set();
const OV_LAZY_PROM = new Map();
const OV_LAZY_ERR = new Set();
let OV_LAZY_PREHEAT = false;

function overviewLazyManifest() {
  const m = typeof window !== "undefined" ? window.__LABMON_LAZY_MODULES__ : null;
  return m && typeof m === "object" ? m : null;
}
function overviewMissingModules(names) {
  const m = overviewLazyManifest();
  if (!m) return [];
  const out = [];
  for (const n of Array.isArray(names) ? names : [names]) {
    if (!n || !Object.prototype.hasOwnProperty.call(m, n) || OV_LAZY_LOADED.has(n) || out.includes(n)) continue;
    out.push(n);
  }
  return out;
}
function overviewLoadOne(name, {silent = false} = {}) {
  const m = overviewLazyManifest();
  if (!m || !Object.prototype.hasOwnProperty.call(m, name) || OV_LAZY_LOADED.has(name)) return Promise.resolve();
  const hit = OV_LAZY_PROM.get(name);
  if (hit) return hit;
  const src = m[name];
  const prom = new Promise((resolve, reject) => {
    const head = document.head || document.getElementsByTagName?.("head")?.[0] || document.documentElement;
    if (!head || typeof document.createElement !== "function") {
      OV_LAZY_PROM.delete(name);
      if (!silent) OV_LAZY_ERR.add(name);
      reject(new Error(name));
      return;
    }
    const el = document.createElement("script");
    el.src = src;
    el.async = false;
    el.dataset.ovLazy = name;
    const cleanup = () => { el.onload = el.onerror = null; };
    el.onload = () => {
      cleanup();
      OV_LAZY_LOADED.add(name);
      OV_LAZY_ERR.delete(name);
      OV_LAZY_PROM.delete(name);
      resolve();
    };
    el.onerror = () => {
      cleanup();
      OV_LAZY_PROM.delete(name);
      if (!silent) OV_LAZY_ERR.add(name);
      try { el.remove?.(); } catch (e) {}
      reject(new Error(name));
    };
    head.appendChild(el);
  });
  OV_LAZY_PROM.set(name, prom);
  return prom;
}
function ensureOverviewModules(names, opts = {}) {
  const need = overviewMissingModules(names);
  if (!need.length) return Promise.resolve();
  const hasV2Island = need.some(n => n.startsWith("v2-") && n !== "v2-runtime");
  if (hasV2Island && overviewMissingModules(["v2-runtime"]).length) {
    const rest = need.filter(n => n !== "v2-runtime");
    return overviewLoadOne("v2-runtime", opts).then(() => rest.length ? Promise.all(rest.map(n => overviewLoadOne(n, opts))).then(() => {}) : undefined);
  }
  return Promise.all(need.map(n => overviewLoadOne(n, opts))).then(() => {});
}
function overviewModulesForPage(r) {
  if (!r || r.kind === "home" || r.kind === "p") return [];
  if (r.kind === "hosts") return ["v2-runtime", "v2-ops", "ov-fleet", "ov-fleetops", "ov-fleetgrab", "ov-storage", "ov-sched", "ov-account", "ov-project"];
  if (r.kind === "host") return ["v2-runtime", "v2-ops", "ov-storage", "ov-fleet", "ov-fleetops", "ov-fleetgrab", "ov-sched", "ov-account", "ov-project"];
  if (r.kind === "pool") return ["v2-runtime", "v2-ops", "ov-sched", "ov-fleet", "ov-fleetops", "ov-storage", "ov-project"];
  if (r.kind === "colab") return ["v2-runtime", "v2-colab", "ov-colab", "ov-storage", "ov-fleet", "ov-fleetops", "ov-fleetgrab", "ov-account", "ov-sched"];
  if (r.kind === "disk") return ["v2-runtime", "v2-disk", "ov-storage", "ov-fleet", "ov-colab", "ov-account"];
  if (r.kind === "people") return ["v2-runtime", "v2-people", "ov-fleet", "ov-account", "ov-storage", "ov-fleetops", "ov-sched"];
  if (r.kind === "me") return ["v2-runtime", "v2-ops", "ov-account", "ov-fleet", "ov-storage", "ov-colab"];
  if (r.kind === "log") return ["v2-runtime", "v2-log"];
  return OV_LAZY_ALL;
}
function overviewModulesForDrawer(drw) {
  const k = drw?.k;
  if (!k || k === "homecust" || k === "kpi") return [];
  if (k === "help") return ["ov-help"];
  if (k === "announce") return ["ov-announce"];
  if (k === "proj" || k === "maint" || k === "arch" || k === "otherproj") return ["ov-project", "ov-fleet", "ov-sched", "ov-storage", "ov-account"];
  if (k === "newproj" || k === "ext" || k === "shared") return ["ov-account", "ov-fleet", "ov-fleetops", "ov-sched"];
  if (k === "srv" || k === "new" || k === "renew" || k === "merge" || k === "auto" || k === "recover" || k === "grab") {
    return ["ov-fleet", "ov-fleetops", "ov-fleetgrab", "ov-sched", "ov-storage", "ov-account"];
  }
  if (k === "colabedit" || k === "colabgrab" || k === "colabcu" || k === "colabdrive" || k === "colabevents" || k === "colaboauth" || k === "logtail") {
    return ["ov-colab", "ov-storage", "ov-fleet", "ov-fleetops", "ov-fleetgrab", "ov-account", "ov-sched"];
  }
  if (k === "disk") return ["ov-storage", "ov-fleet", "ov-colab", "ov-account"];
  if (k === "pool") return ["ov-sched", "ov-fleet", "ov-fleetops", "ov-storage", "ov-project"];
  if (k === "person") return ["ov-fleet", "ov-fleetops", "ov-account", "ov-storage", "ov-sched"];
  if (k === "host") return ["ov-fleet", "ov-storage", "ov-fleetops", "ov-fleetgrab", "ov-sched", "ov-account", "ov-project"];
  return OV_LAZY_ALL;
}
function overviewModulesForRoute(r) {
  return [...new Set([...overviewModulesForPage(r), ...overviewModulesForDrawer(r?.drw)])];
}
function retryOverviewLazyModules(names) {
  for (const n of Array.isArray(names) ? names : [names]) OV_LAZY_ERR.delete(n);
  return ensureOverviewModules(names);
}
function scheduleOverviewPreheat() {
  if (OV_LAZY_PREHEAT || !overviewLazyManifest()) return;
  OV_LAZY_PREHEAT = true;
  const runBatch = idx => {
    const rest = overviewMissingModules(OV_LAZY_ALL.slice(idx));
    if (!rest.length) return;
    const batch = rest.slice(0, 2);
    const nextIdx = OV_LAZY_ALL.indexOf(batch[batch.length - 1]) + 1;
    ensureOverviewModules(batch, {silent: true}).then(() => {
      if (batch.includes("v2-overview") && typeof LIVE !== "undefined" && LIVE && typeof route === "function" && route().kind === "home"
        && typeof v2MountFn === "function" && v2MountFn("home") && !(typeof V2_ACTIVE !== "undefined" && V2_ACTIVE?.kind === "home")
        && !(typeof tlBusy === "function" && tlBusy()) && !(typeof selecting === "function" && selecting())
        && !(typeof editing === "function" && editing()) && !(typeof POP !== "undefined" && POP)) {
        render(false);
      }
    }, () => {}).finally(() => {
      if (nextIdx >= OV_LAZY_ALL.length) return;
      if (typeof requestIdleCallback === "function") requestIdleCallback(() => runBatch(nextIdx), {timeout: 2000});
      else setTimeout(() => runBatch(nextIdx), 800);
    });
  };
  if (typeof requestIdleCallback === "function") requestIdleCallback(() => runBatch(0), {timeout: 2000});
  else setTimeout(() => runBatch(0), 800);
}

const AI_HOST_SCENES = {
  personal: {id: "personal", get desc() { return t("onboard.host_scene_personal_desc"); }},
  server_temp: {id: "server_temp", get desc() { return t("onboard.host_scene_server_temp_desc"); }},
  server_fixed: {id: "server_fixed", get desc() { return t("onboard.host_scene_server_fixed_desc"); }},
};
const PHKG = {};
// 向用户提问确认时的跨客户端可点击选择题工具引导（#842）：aiOnboardPrompt 的 setup / project / host 共用唯一短句
const aiQaToolHint = opts => t("onboard.ai_qa_tool_hint", undefined, opts);
Object.defineProperty(globalThis, "AI_QA_TOOL_HINT", {get: () => aiQaToolHint(), configurable: true});
const missW = h => (h.status?.waiting || []).filter(w => !w.other && w.miss);

/* ---------- 首屏共用轻量原语（原自 overview_js/project.js） ---------- */
// 能换去的主机：worker 目录相同（同一块共享盘，换过去时才删得掉原来那份）的别的在用主机；借来的只给别的项目用的置灰（worker 也会拒），drain、worker 没在跑的写在后面；
// info 是给人挑的：空着几张卡、租期
// 他人自动接入的组员服务器（#236）：前端双保险，不出现在 regTo / adoptCard / 可用算力勾选
const isOtherMemberAuto = h => !!(isMemberHost(h) && (h.member_account ? h.member_account.toLowerCase() !== String(ME?.name || "").toLowerCase() : (!LIVE || !!ME?.admin)));

/* ---------- 首屏共用轻量原语（原自 overview_js/help.js） ---------- */
// 新用户上手说法：首页「开始使用」、接入指引与帮助「快速开始」共用此对象。
const ONBOARD_KEYS = {
  account: "onboard.account",
  hosts: "onboard.hosts",
  ssh: "onboard.ssh",
  projectRule: "onboard.project_rule",
  projectReuse: "onboard.project_reuse",
  projectGroups: "onboard.project_groups",
  never: "onboard.never",
  manual: "onboard.manual",
};
function onboardText(field, opts) {
  const key = Object.prototype.hasOwnProperty.call(ONBOARD_KEYS, field) ? ONBOARD_KEYS[field] : `onboard.${field}`;
  return t(key, undefined, opts);
}
function onboardAiItems(opts) {
  return [
    t("onboard.ai_1", undefined, opts),
    t("onboard.ai_2", undefined, opts),
    t("onboard.ai_3", undefined, opts),
  ];
}
const ONBOARD = {
  get account() { return onboardText("account"); },
  get hosts() { return onboardText("hosts"); },
  get ssh() { return onboardText("ssh"); },
  get projectRule() { return onboardText("projectRule"); },
  get projectReuse() { return onboardText("projectReuse"); },
  get projectGroups() { return onboardText("projectGroups"); },
  get ai() { return onboardAiItems(); },
  get never() { return onboardText("never"); },
  get manual() { return onboardText("manual"); },
};

/* ---------- 首屏共用轻量原语（原自 overview_js/account.js） ---------- */
const ACC = {me: null, users: null, googleEmail: null, googleEmailUser: null, at: {}, load: {}, loadError: {}, busy: false, escState: null, escTimer: null, msg: null, err: null, show: null, view: null, visit: 0, av: null, cliOs: null, tokOpen: false, guideLang: null, guideLangCtx: null};
// show：刚拿到、只显示这一次的 {page, k: "tok" | "code", where, name, v, until}；msg、err：{k: 显示在哪, m}
const accAv = (n, cls = "", verHint = null) => { const av = avatarInner(n, "", "user", verHint); return `<span class="uav${cls}${av.has ? " has-av" : ""}" aria-hidden="true">${av.html}</span>`; };
function accLeave(r) {
  const directory = r.kind === "people" || r.drw?.k === "person";
  const colabView = r.kind === "colab" || r.drw?.k === "colabedit";
  const view = directory || r.kind === "me" || colabView ? location.hash : null;
  if (ACC.view === view) return;
  ACC.view = view; ACC.visit++;
  ACC.show = ACC.msg = ACC.err = ACC.av = null;
  ACC.escState = null; clearTimeout(ACC.escTimer); ACC.escTimer = null;
  ACC.guideLang = null; ACC.guideLangCtx = null;
  if (POP?.k.startsWith("acc-")) popClose();
  if (!directory) { delete ACC.at.users; }
  if (r.kind !== "me" && !colabView) {
    delete ACC.at.me;
    delete ACC.at.googleEmail;
    delete ACC.loadError.googleEmail;
    ACC.googleEmail = null;
    ACC.googleEmailUser = null;
    ACC.tokOpen = false;
  }
  if (r.kind === "me" && r.tab === "push" && !POP && isPushMissing()) {
    const P = (ACC.me || ME).push || {};
    popToggle("acc-push", ME.name, {kind: P.kind || "bark", drafts: {bark: {key: "", secret: "", clear: false}, ntfy: {key: "", secret: "", clear: false}}});
  }
}
// 解析 SSH 地址（user@host / host / [ipv6]）与端口，生成跨平台 SSH 配置与清 HostKey 所需的干净字段（#822）
function parseSshTarget(ssh, port = 22, id = "") {
  const raw = String(ssh || "").trim();
  if (!raw) return null;
  const at = raw.lastIndexOf("@");
  const user = at > 0 ? raw.slice(0, at).trim() : "";
  const hostRaw = (at >= 0 ? raw.slice(at + 1) : raw).trim();
  const host = hostRaw.replace(/^\[|\]$/g, "");
  if (!host) return null;
  const pNum = Number(port);
  const p = Number.isInteger(pNum) && pNum >= 1 && pNum <= 65535 ? pNum : 22;
  const alias = (String(id || host).trim().replace(/[^a-zA-Z0-9._-]+/g, "-").replace(/^-+|-+$/g, "")) || "lab-gpu";
  const keyFile = `lab_${alias}`;
  const hostKeySpec = p === 22 ? host : `[${host}]:${p}`;
  return {user, host, port: p, alias, keyFile, hostKeySpec, raw};
}
// 汇总当前登录用户有权使用的活跃实验室 SSH 入口（受管理员开关 ssh_setup 门禁，仅消费后端 /api/me 权限过滤后的 ssh_hosts，结合快照在线状态按「所属算力池 > 可用主机 > 在线优先」排序，#861、#865）
function mySshHosts(M) {
  if (!M?.ssh_setup) return {list: [], defaultId: "", preferred: null};
  const src = Array.isArray(M?.ssh_hosts) ? M.ssh_hosts : [];
  const snapById = new Map((D.hosts || []).map(h => [String(h.id), h]));
  const byId = new Map();
  for (const h of src) {
    if (!h?.id || !h?.ssh) continue;
    const id = String(h.id);
    if (byId.has(id)) continue;
    const parsed = parseSshTarget(h.ssh, h.port, id);
    if (!parsed) continue;
    const snap = snapById.get(id);
    const online = !!(snap && snap.worker_up && !snap.error);
    const tier = Number.isInteger(h.tier) ? h.tier : (h.pool ? 0 : 1);
    const tag = String(h.tag || (tier === 0 ? t("member.acct_ssh_tag_pool") : tier === 1 ? t("member.acct_ssh_tag_host") : tier === 2 ? t("member.acct_ssh_tag_lab") : t("member.acct_ssh_tag_ssh")));
    byId.set(id, {
      id,
      label: String(h.label || snap?.label || id),
      ssh: parsed.raw,
      port: parsed.port,
      pool: h.pool || null,
      tier,
      tag,
      online,
    });
  }
  const list = [...byId.values()].sort((a, b) =>
    (a.tier - b.tier) || ((a.online ? 0 : 1) - (b.online ? 0 : 1)) || a.id.localeCompare(b.id)
  );
  return {list, defaultId: list.length ? list[0].id : "", preferred: list.length ? list[0] : null};
}
function guideBoardUrls(base, opts = {}) {
  const explicitBase = base != null && String(base).trim() !== "";
  const curUrl = String(explicitBase ? base : _boardBaseUrl()).trim().replace(/\/+$/, "");
  const me = opts.me || (typeof ACC !== "undefined" && ACC.me) || (typeof ME !== "undefined" ? ME : null);
  const board = opts.board || opts.listing?.board || (!explicitBase && me?.board_urls ? {lan: me.board_urls.lan, public: me.board_urls.public, public_exact: me.board_urls.public_exact, has_ca: me.has_ca} : null);
  let lanUrl = String(board?.lan || "").trim().replace(/\/+$/, "");
  let pubUrl = String(board?.public || "").trim().replace(/\/+$/, "");
  let pubExact = !!board?.public_exact;
  if (curUrl) {
    if (me?.entry === "public" && pubUrl && !pubExact && curUrl.startsWith(pubUrl + "/")) {
      pubUrl = curUrl;
      pubExact = true;
    }
    if (!lanUrl && !pubUrl) {
      if (me?.entry === "public" && !explicitBase) pubUrl = curUrl;
      else lanUrl = curUrl;
    } else if (!lanUrl && me?.entry === "lan" && !explicitBase && curUrl !== pubUrl) {
      lanUrl = curUrl;
    } else if (!pubUrl && me?.entry === "public" && !explicitBase && curUrl !== lanUrl) {
      pubUrl = curUrl;
    }
  }
  const hasCa = board ? !!board.has_ca : (opts.hasCa ?? (!explicitBase && me?.entry !== "public" && me?.has_ca !== false));
  const primary = lanUrl || pubUrl || curUrl;
  return {lanUrl, pubUrl, pubExact, primary, hasCa, dual: !!(lanUrl && pubUrl && lanUrl !== pubUrl)};
}
const _boardBaseUrl = () => typeof location !== "undefined" ? new URL(".", location.href).href : "";
// 复制给 AI 的统一提示词生成函数（#655、#690 U3b、#754、#822、#842、#1184）：全站唯一实现，按 opts.kind 覆盖上手安装（setup）、接入主机（host）、登记新项目（project）、Colab 池主接入（colab）与 Colab 共享池成员使用（colab_member）；
// 绝不附带口令、设置码、令牌或私钥，具体执行细节以 lab-experiments skill 为准
function aiOnboardPrompt(base, entry, opts = {}) {
  const gLang = opts?.lang === "en" || opts?.lang === "zh-CN" ? opts.lang : langResolved();
  const gOpts = {lang: gLang};
  const gt = (k, p) => t("onboard." + k, p, gOpts);
  const qaHint = aiQaToolHint(gOpts);
  const b = String(base || "").trim().replace(/\/+$/, "");
  const lanUrl = String(opts?.lanUrl || "").trim().replace(/\/+$/, "");
  const pubUrl = String(opts?.publicUrl || "").trim().replace(/\/+$/, "");
  const hasDual = !!(lanUrl && pubUrl && lanUrl !== pubUrl);
  const urlPart = hasDual
    ? gt("ai_url_dual", {lanUrl, pubUrl})
    : (b ? gt("ai_url_single", {url: b}) : "");
  const peerLan = lanUrl || String(opts?.peerBase || "").trim().replace(/\/+$/, "");
  const hasCa = opts?.hasCa != null
    ? (!!opts.hasCa && (entry !== "public" || /^https:\/\//i.test(peerLan)))
    : (entry !== "public");
  const caPart = hasCa ? gt("ai_ca_part") : "";
  const caBrowserExtra = (opts?.lanUrl || opts?.publicUrl || opts?.hasCa != null) && hasCa
    ? gt("ai_ca_browser_extra") : "";
  const kind = opts?.kind || "setup";
  const projectScope = gt("ai_project_scope", {rule: onboardText("projectRule", gOpts)});

  if (kind === "colab_drive_setup") {
    const pid = String(opts?.poolId || "").trim() || gt("ai_default_colab_owner");
    const label = String(opts?.poolLabel || "").trim();
    const labelPart = label && label !== pid ? gt("ai_label_part", {label}) : "";
    const poolRoot = String(opts?.poolRoot || "").trim();
    const rootShow = poolRoot || "labmon_pool";
    const driveSetupCmd = poolRoot
      ? `labmon colab drive-setup --pool ${pid} --pool-root ${poolRoot} --json`
      : `labmon colab drive-setup --pool ${pid} --json`;
    const cliReady = opts?.cliReady === true;
    const isSyncOnly = !!opts?.shareReady && !opts?.autoSyncReady;
    const isUpgrade = !!opts?.upgradeRequired;
    const goalKey = isUpgrade ? "ai_ds_goal_upgrade" : isSyncOnly ? "ai_ds_goal_sync" : "ai_ds_goal_default";
    const actKey = isUpgrade ? "ai_ds_act_upgrade" : isSyncOnly ? "ai_ds_act_sync" : "ai_ds_act_default";
    const cliLine = cliReady
      ? gt("ai_ds_step2_ready", {pid})
      : gt("ai_ds_step2_missing", {pid, caPart});
    return [
      gt(goalKey, {pid, labelPart, urlPart}),
      cliLine,
      gt(actKey, {pid, driveSetupCmd, rootShow}),
      gt("ai_ds_step4"),
    ].join("\n");
  }

  if (kind === "colab") {
    const pid = String(opts?.poolId || "").trim() || gt("ai_default_colab_owner");
    const label = String(opts?.poolLabel || "").trim();
    const labelPart = label && label !== pid ? gt("ai_label_part", {label}) : "";
    const poolRoot = String(opts?.poolRoot || "").trim();
    const driveSetupCmd = poolRoot
      ? `labmon colab drive-setup --pool ${pid} --pool-root ${poolRoot} --json`
      : `labmon colab drive-setup --pool ${pid} --json`;
    const cliReady = opts?.cliReady === true;
    const cliLine = cliReady
      ? gt("ai_colab_cli_ready")
      : gt("ai_colab_cli_missing", {caPart});
    return [
      gt("ai_colab_goal", {urlPart, pid, labelPart}),
      cliLine,
      gt("ai_colab_steps", {driveSetupCmd, pid}),
      gt("ai_colab_verify", {pid}),
      gt("ai_colab_sec"),
    ].join("\n");
  }

  if (kind === "colab_member") {
    const pid = String(opts?.poolId || "").trim() || gt("ai_default_colab_host");
    const label = String(opts?.poolLabel || "").trim();
    const labelPart = label && label !== pid ? gt("ai_label_part", {label}) : "";
    const member = String(opts?.member || "").trim() || gt("ai_default_member");
    const poolRoot = String(opts?.poolRoot || "").trim();
    const hasDrive = typeof opts?.hasDrive === "boolean" ? opts.hasDrive : !!poolRoot;
    const rootShow = poolRoot || "labmon_pool";
    const cliReady = opts?.cliReady === true;
    const driveHint = hasDrive || opts?.driveShareReady || opts?.autoSyncReady
      ? gt("ai_cm_drive_on", {rootShow, member})
      : gt("ai_cm_drive_off");
    const cliLine = cliReady
      ? gt("ai_cm_cli_ready")
      : gt("ai_cm_cli_missing", {caPart});
    return [
      gt("ai_cm_goal", {pid, labelPart, urlPart: cliReady ? "" : urlPart}),
      gt("ai_cm_work", {driveHint}),
      cliLine,
      gt("ai_cm_sec"),
    ].join("\n");
  }

  if (kind === "project") {
    return [
      gt("ai_proj_goal", {urlPart}),
      "",
      gt("ai_proj_step1"),
      gt("ai_proj_step2", {projectScope, qaHint}),
      gt("ai_proj_step3"),
      gt("ai_proj_step4"),
    ].join("\n");
  }

  if (kind === "host") {
    const scene = Object.prototype.hasOwnProperty.call(AI_HOST_SCENES, opts?.scene) ? opts.scene : "auto";
    const sceneQuestions = gt("ai_host_q_" + scene);
    return [
      gt("ai_host_goal", {urlPart}),
      "",
      gt("ai_host_step1", {caPart}),
      gt("ai_host_step2", {sceneQuestions, qaHint}),
      gt("ai_host_step3"),
      gt("ai_host_step4"),
    ].join("\n");
  }

  const listSep = gt("guide_list_sep"), semiSep = gt("guide_semi_sep"), childSuf = gt("ai_child_suffix");
  const extraBits = [];
  const pools = Array.isArray(opts?.pools) ? opts.pools.filter(Boolean) : [];
  const hosts = Array.isArray(opts?.hosts) ? opts.hosts.filter(Boolean) : [];
  const rps = Array.isArray(opts?.rootPrefixes) ? opts.rootPrefixes.filter(x => x?.prefix) : [];
  if (pools.length) extraBits.push(gt("ai_setup_extra_pools", {items: pools.join(listSep)}));
  if (hosts.length) extraBits.push(gt("ai_setup_extra_hosts", {items: hosts.join(listSep)}));
  if (rps.length) {
    extraBits.push(gt("ai_setup_extra_rp", {
      items: rps.map(r => gt("ai_setup_rp_item", {label: r.label || r.target, prefix: r.prefix, suffix: r.require_child ? childSuf : "/"})).join(semiSep),
    }));
  }
  const sshHost = opts?.sshHost || null;
  const sshInfo = sshHost ? parseSshTarget(sshHost.ssh, sshHost.port, sshHost.id) : null;
  const sshNote = sshInfo
    ? gt("ai_setup_ssh_note_with_host", {alias: sshInfo.alias})
    : gt("ai_setup_ssh_note_none");
  const scopeNote = extraBits.length ? gt("ai_setup_scope_note", {items: extraBits.join(semiSep)}) : "";
  const steps = [
    gt("ai_setup_step_install", {caPart, caBrowserExtra}),
    gt("ai_setup_step_login"),
  ];
  if (sshInfo) {
    const userClause = sshInfo.user ? gt("ai_setup_ssh_user_clause", {user: sshInfo.user}) : "";
    steps.push(gt("ai_setup_step_ssh", {
      label: sshHost.label || sshHost.id,
      raw: sshInfo.raw,
      port: sshInfo.port,
      alias: sshInfo.alias,
      keyFile: sshInfo.keyFile,
      host: sshInfo.host,
      userClause,
      hostKeySpec: sshInfo.hostKeySpec,
    }));
  }
  steps.push(
    gt("ai_setup_step_project", {scopeNote, projectScope, sshNote, qaHint}),
    gt("ai_setup_step_done"),
  );
  return [
    gt("ai_setup_goal", {urlPart}),
    "",
    ...steps.map((s, i) => `${i + 1}. ${s}`),
  ].join("\n");
}
// Colab 额度有无同步判定与 90 天 FIFO 批次渲染（#700/#1173，供 #/colab 与 /api/me 同步共用）
const colabHasData = c => !!(c && (c.balance != null || c.rate != null || (c.active != null && c.active > 0) || c.updated != null || c.expire_at || c.subscription || (c.drive && (c.drive.total_gb != null || c.drive.used_gb != null || c.drive.trash_gb != null || c.drive.free_gb != null))));
const meTabsList = () => [["overview", t("member.acct_tab_overview")], ["push", t("member.acct_tab_push")], ["security", t("member.acct_tab_security")]];
function meTabs(tab) {
  const pushMissing = isPushMissing();
  const pushTip = pushMissing ? t("common.nav_push_unset") : "";
  return `<nav class="ftabs" aria-label="${esc(t("member.acct_tabs_aria"))}">${meTabsList().map(([k, label]) => {
    const dot = k === "push" && pushMissing
      ? `<span class="tab-dot" role="img" aria-label="${esc(pushTip)}" title="${esc(pushTip)}"></span>`
      : "";
    return `<a class="ftab${tab === k ? " on" : ""}" href="#/me${k === "overview" ? "" : "/" + k}"${tab === k ? ' aria-current="page"' : ""}>${esc(label)}${dot}</a>`;
  }).join("")}</nav>`;
}

/* ---------- 首屏共用轻量原语（原自 overview_js/fleetgrab.js） ---------- */
// 12 态唯一中文标签与视觉分级（与 labmon/fleetgrab.py 状态机严格一致）
const GRAB_STATUS = {
  waiting:         {get label() { return t("admin.grab_st_waiting"); },         cls: "b-ok",   cat: "active"},
  paused:          {get label() { return t("common.ws_lbl_paused"); },          cls: "b-mute", cat: "active"},
  running:         {get label() { return t("admin.grab_st_running"); },         cls: "b-warn", cat: "exec"},
  submitting:      {get label() { return t("admin.grab_st_submitting"); },      cls: "b-warn", cat: "exec"},
  handoff:         {get label() { return t("admin.grab_st_handoff"); },         cls: "b-warn", cat: "exec"},
  retiring:        {get label() { return t("admin.grab_st_retiring"); },        cls: "b-warn", cat: "exec"},
  needs_reconcile: {get label() { return t("colab.gnext_reconcile_lbl"); },     cls: "b-bad",  cat: "attention"},
  cleanup_failed:  {get label() { return t("admin.grab_st_cleanup_failed"); },  cls: "b-bad",  cat: "attention"},
  tripped:         {get label() { return t("admin.grab_st_tripped"); },         cls: "b-bad",  cat: "attention"},
  done:            {get label() { return t("colab.grab_st_done"); },            cls: "b-ok",   cat: "history"},
  cancelled:       {get label() { return t("colab.grab_st_cancelled"); },       cls: "b-mute", cat: "history"},
  expired:         {get label() { return t("colab.grab_st_expired"); },         cls: "b-mute", cat: "history"},
};
const GRAB_TERM_SET = new Set(["done", "cancelled", "expired"]);
const GRAB_MAX_TARGETS = 5;
// etagFetch 在 api 返回后才解析响应体，截止计时需持续到整次读取结束。
function grabReadDeadline() {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 15000);
  return {signal: ctrl.signal, clear: () => clearTimeout(timer)};
}
let GRAB = {
  data: null,
  at: 0,
  retryAfter: 0,
  offset: 0,
  loading: false,
  pendingReload: false,
  busy: false,
  err: null,
  msg: null,
  histOpen: false,
  cfgOpen: false,
  cfgDraft: null,
  cfgBusy: false,
  cfgErr: null,
  cfgMsg: null,
  edit: null,
  routeInit: null,
  focusId: "",
};
// 严格保留优先级 0（最高优先级），严禁使用 task.priority || 50 吞掉 0
function grabPrio(t) {
  const raw = t?.priority;
  if (raw === 0 || raw === "0") return 0;
  const n = finiteNum(raw);
  return n == null ? 50 : Math.trunc(n);
}
function grabSortTasks(list) {
  return [...(list || [])].sort((a, b) => {
    const d = grabPrio(a) - grabPrio(b);
    if (d !== 0) return d;
    const t = (Number(a.created_at) || 0) - (Number(b.created_at) || 0);
    return t !== 0 ? t : String(a.id || "").localeCompare(String(b.id || ""));
  });
}
function grabView() {
  return GRAB.data || fops().grab_view || null;
}
// 任务有序目标池数组唯一读取（兼容仅含 target_pool / target_spec 的历史记录，#1108）
function grabTaskTargets(t) {
  if (!t || typeof t !== "object") return [];
  if (Array.isArray(t.targets) && t.targets.length) {
    const out = [], seen = new Set();
    for (const item of t.targets) {
      const pool = String(item?.pool || "").trim();
      if (!pool || seen.has(pool)) continue;
      seen.add(pool);
      out.push({pool, spec: String(item?.spec || "").trim()});
      if (out.length >= GRAB_MAX_TARGETS) break;
    }
    if (out.length) return out;
  }
  const pool = String(t.target_pool || "").trim();
  return pool ? [{pool, spec: String(t.target_spec || "").trim()}] : [];
}
function grabSummary() {
  const v = grabView();
  if (v) {
    const by_sid = {};
    for (const x of grabSortTasks(v.tasks || [])) {
      if (GRAB_TERM_SET.has(x.status)) continue;
      const newSid = x.attempt?.new_sid ? String(x.attempt.new_sid) : null;
      const entry = {
        id: x.id,
        status: x.status,
        target_pool: x.target_pool,
        targets: grabTaskTargets(x),
        matched_target: x.matched_target || null,
        parent_task_id: x.parent_task_id || null,
        continue_upgrade: !!x.continue_upgrade,
        mode: x.mode,
        new_sid: newSid,
      };
      if (x.sid && !ownProp(by_sid, x.sid)) by_sid[x.sid] = entry;
      if (newSid && GRAB_BLOCK_RENEW_SET.has(x.status) && !ownProp(by_sid, newSid)) by_sid[newSid] = {...entry};
    }
    return {
      counts: v.summary || {waiting: 0, running: 0, paused: 0, attention: 0},
      by_sid,
      corrupt: v.corrupt_error || null,
    };
  }
  const s = fops().grab;
  return {
    counts: s?.counts || {waiting: 0, running: 0, paused: 0, attention: 0},
    by_sid: s?.by_sid || {},
    corrupt: s?.corrupt || null,
  };
}
// 复用秒钟，按实际时间限次补读。到顶后保留计数，直到下一轮才重新计时。
function grabFollowClock() {
  const delays = [2, 3, 5, 8, 12, 12];
  let attempt = 0, next = 0;
  return (due = false, busy = false) => {
    if (!due) { attempt = next = 0; return false; }
    if (document.hidden || attempt >= delays.length) return false;
    const now = Date.now();
    if (!next) next = now + delays[attempt] * 1000;
    if (busy || now < next) return false;
    next = now + (delays[++attempt] || 0) * 1000;
    return true;
  };
}

/* ---------- 首屏共用轻量原语（原自 overview_js/fleetops.js） ---------- */
let OPS = null, OPOLL = null, FERR = null, RCONN_BUSY = false;
let FSCROLL = null;
let FFOCUS = null;
let FWIZ = null;
const fopsListSep = () => (langResolved() === "en" ? ", " : "、");
const onFleetPage = () => (route().kind === "hosts" && route().tab === "scm") || route().kind === "people";
function fops(includeSelf = true) {
  const ops = OPS && (!D.fleet?.ops || OPS.t >= D.fleet.ops.t) ? OPS : D.fleet?.ops || {};
  const me = ME?.fleet_person, people = ops.people || {};
  return includeSelf && me && !people[me] ? {...ops, people: {...people, [me]: {slots: []}}} : ops;
}
// 单台按期「本期不续」豁免（#319/#908）与窗口内暂未自动续租原因提示（#326）：卡片、详情抽屉、主机页、renewChip 唯一实现
const skipInfo = x => { const r = x?.lease_end ? ownProp(fops().auto_renew?.skip, x.id) : null; return r && Math.abs(r.lease_end - x.lease_end) < 600 ? r : null; };
const skipBadge = x => {
  const r = skipInfo(x);
  if (!r) return "";
  const endTxt = safeTs(r.lease_end);
  const tail = endTxt
    ? (r.by ? t("admin.scm_skip_end_by", {ts: endTxt, by: actorDisplayName(r.by)}) : t("admin.scm_skip_end_only", {ts: endTxt}))
    : (r.by ? t("admin.scm_skip_by_paren", {by: actorDisplayName(r.by)}) : "");
  return `<span class="badge b-warn" ${tip(t("admin.scm_skip_badge_tip", {tail}))}>${esc(t("common.core_rb_skip"))}</span>`;
};
// 单算力池优雅自动续租生效判定（唯一实现，#908）：池级显式 bool 覆盖优先，否则跟随全局 auto_renew.pool_enabled === true
function poolAutoRenewOn(pid) {
  if (!pid) return false;
  const p = (D.pool?.pools || []).find(item => item.id === pid);
  if (typeof p?.auto_renew === "boolean") return p.auto_renew;
  return fops().auto_renew?.pool_enabled === true;
}
// 单台主机/槽位自动续租实际生效判定（唯一实现，#908）：
// 优先读取后端唯一实现 fleetops.slot_auto_renew_enabled 下发的权威 auto_renew.enabled_by_id（覆盖全局/池级/单机三层），
// 仅在历史旧快照缺少 enabled_by_id 时回退全局 + 池级判定。
function slotAutoRenewOn(x) {
  if (!x || typeof x !== "object") return false;
  const ar = fops().auto_renew || {}, map = ar.enabled_by_id;
  const h = x.mine || isPromotedSrv(x) ? hostForSrv(x) : (D.hosts || []).find(item => item.id === x.id);
  if (x.platform_kind === "other" || h?.platform_kind === "other") return false;
  if (map && typeof map === "object") {
    const mv = ownProp(map, x.id);
    if (mv !== undefined) return mv === true;
    const hv = h?.id ? ownProp(map, h.id) : undefined;
    if (hv !== undefined) return hv === true;
    return false;
  }
  const isScm = !!(x.mine || isPromotedSrv(x) || srvById(x.id) || (h?.platform && h.platform_kind !== "other") || (x.platform && x.platform_kind !== "other"));
  if (!isScm) return false;
  // 与后端 fleetops.slot_auto_renew_enabled 严格同序：池主机独立看池级/pool_enabled，绝不被非池全局 ar.enabled 覆盖
  if (h?.pool_id) return poolAutoRenewOn(h.pool_id);
  return ar.enabled === true;
}
const autoRenewBlockReason = x => x && !skipInfo(x) ? (ownProp(fops().auto_renew?.blocked, x.id) || "") : "";
function autoRenewBlockText(x) {
  const why = autoRenewBlockReason(x);
  if (!why) return "";
  const fm = Number(fops().auto_renew?.force_renew_min ?? 30);
  return t("admin.scm_auto_renew_blocked", {why, tail: fm > 0 ? t("admin.scm_auto_renew_force_tail", {min: fm}) : ""});
}
function skipRenewItem(x) {
  if (!canOps() || !x || !x.lease_end) return null;
  const sk = skipInfo(x);
  if (!slotAutoRenewOn(x) && !sk) return null;
  return {
    label: sk ? t("admin.scm_resume_renew") : t("admin.scm_skip_renew"),
    sub: sk ? t("admin.scm_resume_renew_sub") : t("admin.scm_skip_renew_sub"),
    checked: !!sk,
    disabled: !!fops().op?.active,
    attrs: `data-fop="skiprenew" data-id="${esc(x.id)}" data-kind="${sk ? "0" : "1"}"`,
    tip: sk ? t("admin.scm_resume_renew_tip") : t("admin.scm_skip_renew_tip"),
  };
}
const skipRecoverInfo = x => x ? (fops().auto_recover?.skip?.[x.id] || null) : null;
// 与后端 fleetops._is_submit_hard_tripped 同源的硬熔断判定（唯一实现，#1102）：
// 优先使用后端下发的 hard_tripped；离线或旧快照缺该字段时按同一保守口径判定（含缺 submit_sent 的旧格式 ok=false）。
const RECOVER_HARD_PHASES = new Set(["submitting", "submitted", "uncertain", "restoring", "succeeded"]);
function isRecoverHardTripped(tr) {
  if (!tr || typeof tr !== "object") return false;
  if (typeof tr.hard_tripped === "boolean") return tr.hard_tripped;
  if (tr.submit_sent === true) return true;
  if (RECOVER_HARD_PHASES.has(tr.phase)) return true;
  if (tr.ok == null && tr.submit_sent !== false) return true;
  if (!Object.prototype.hasOwnProperty.call(tr, "submit_sent") && tr.ok === false) return true;
  return false;
}
function skipRecoverItem(x) {
  if (!canOps() || !x) return null;
  const sk = skipRecoverInfo(x), rec = fops().auto_recover;
  if (!rec?.enabled && !sk) return null;
  return {
    label: sk ? t("admin.scm_skip_rec_resume") : t("admin.scm_skip_rec_badge"),
    sub: sk ? t("admin.scm_skip_rec_sub_on") : t("admin.scm_skip_rec_sub_off"),
    checked: !!sk,
    disabled: !!fops().op?.active,
    attrs: `data-fop="skiprecover" data-id="${esc(x.id)}" data-kind="${sk ? "0" : "1"}"`,
    tip: sk ? t("admin.scm_skip_rec_tip_on") : t("admin.scm_skip_rec_tip_off"),
  };
}
const skipExemptionItems = x => [skipRenewItem(x), skipRecoverItem(x)].filter(Boolean);
const rpBorrowed = x => !x.mine && borrowOf(x);

/* ---------- 首屏共用轻量原语（原自 overview_js/storage.js） ---------- */
const STG_LEGACY_DOMAIN = "@shared";
function diskDefaultDomainId(K = D.disk) {
  return K?.domain_id || STG_LEGACY_DOMAIN;
}
/** 获取当前用户在「共享盘 → Google Drive」可见的 Colab 池（分个人/池主池与加入的他人共享池）。 */
function driveStoragePools() {
  const raw = typeof colabPoolsList === "function" ? colabPoolsList() : [];
  /** @type {any[]} */
  const hosts = D.hosts || [];
  const hostsById = new Map(hosts.map(h => [h.id, h]));
  /** @type {any[]} */
  const mine = [];
  /** @type {any[]} */
  const sharedByOthers = [];
  for (const p of raw) {
    if (!p) continue;
    const isShell = typeof colabIsUnactivatedShell === "function" && typeof colabPoolLiveEntries === "function"
      && colabIsUnactivatedShell(p, colabPoolLiveEntries(p, hostsById));
    const hasData = p.drive_storage != null || !!(p.drive && (p.drive.total_gb > 0 || p.drive.used_gb != null)) || !!p.drive_summary?.at;
    if (isShell && !hasData) continue;
    if (p.is_owner) mine.push(p);
    else sharedByOthers.push(p);
  }
  return {mine, sharedByOthers, all: [...mine, ...sharedByOthers]};
}
function hasDriveDisk() {
  return driveStoragePools().all.length > 0;
}
// 独立主机个人归属与管理权前端唯一判断（#481/#483，与后端 users.can_manage_host 严格对齐）：
// 个人独立机严格仅机主本人有管理权（被共享管理员一律无管理权）；公共固定机仅管理员有管理权
const isPersonalStandalone = h => !!(h?.standalone && (h.host_kind === "personal" || h.host_kind === "owner_shared" || !!h.owner));
const isOwnStandalone = h => !!(h?.standalone && ME?.name && h.owner && h.owner.toLowerCase() === ME.name.toLowerCase());
const isOtherPersonalStandalone = h => isReadonlyHost(h) && isPersonalStandalone(h);
// 刚结束的临时实例（#677）：关掉的实例开不回来，不再作为主机（快照 ephemeral_ended，不在 hosts）。总览、「我的 Colab」与旧主机地址共用这一份列表：
// 主名是规格，实例名只在悬停里；中断了任务的标红并列出任务与产物目录（意外掉线的提示也从这里出：endedAlerts）
const ephEndedLost = e => !e?.released && !e?.releasing && !!(e?.lost_jobs || []).length;
/**
 * 已结束临时实例状态徽标、提示与结束原因的唯一投影实现（总览/主机页/详情抽屉 ephEndedRows 与 Colab 池近期历史 colabEndedListHtml 共用）。
 * @param {any} e
 * @param {number} [now]
 */
function ephEndedMeta(e, now = (D?.generated || Date.now() / 1000)) {
  const st = hostState(e, now);
  const lostRun = ephEndedLost(e);
  const releasing = !!e?.releasing;
  const released = !!e?.released;
  const badgeCls = releasing ? "b-warn" : lostRun ? "b-bad" : st.cls;
  const badgeLabel = releasing ? t("disk.eph_rel_pending") : lostRun ? t("disk.eph_lost_offline") : (st.detail || st.label);
  const note = releasing
    ? (e?.error || t("disk.eph_rel_err"))
    : released
      ? (e?.release_reason || t("disk.eph_released"))
      : (e?.error || t("common.offline"));
  const endVerb = releasing ? t("disk.eph_end_enter_rel") : t("disk.eph_end_verb");
  return {st, lostRun, releasing, released, badgeCls, badgeLabel, tip: st.tip, note, endVerb};
}
const endedAlerts = () => (D.ephemeral_ended || []).filter(e => e?.releasing || ephEndedLost(e))
  .map(e => ({to: "user", msg: e.releasing
    ? t("disk.eph_alert_rel", {spec: ephemeralSpec(e), project: pname(e.project), error: e.error || t("disk.eph_rel_err")})
    : t("disk.eph_alert_lost", {spec: ephemeralSpec(e), project: pname(e.project), error: e.error || t("disk.eph_alert_timeout")})}));
function ephEndedRows(es, where) {
  const now = D.generated || Date.now() / 1000;
  return `<div class="ulist colab-inst-list">${es.map(e => {
    const m = ephEndedMeta(e, now), up = ephemeralUptime(e, now), rt = ephemeralRateHtml(e, "");
    const projHtml = e.project ? ` <span class="sm mut">· ${visibleProject(e.project) ? `<a href="#/p/${encodeURIComponent(e.project)}">${esc(e.project)}</a>` : esc(e.project)}</span>` : "";
    const lost = (e.lost_jobs || []).map(j => `${esc(j.id)}${j.artifact_dir ? t("disk.eph_lost_dir", {code: `<code>${esc(j.artifact_dir)}</code>`}) : ""}`).join(t("disk.list_sep"));
    const nameTip = t("disk.eph_name_tip", {id: e.id, inst: e.instance_id ? `（${e.instance_id}）` : ""});
    return `<div class="urow sm-row"><div class="u">${icon("cloud")}<div class="t">
      <b ${tip(nameTip)}>${esc(ephemeralSpec(e))}</b> <span class="badge ${m.badgeCls}" ${tip(m.tip)}>${esc(m.badgeLabel)}</span>${projHtml}
      <div class="sm mut" ${tip(up.tip)}>${up.html}${rt ? ` · ${rt}` : ""}${e.down_at ? ` · ${tsNear(e.down_at)} ${esc(m.endVerb)}` : ""} · ${esc(m.note)}</div>
      ${lost ? `<div class="sm eph-lost">${t("disk.eph_lost_line", {jobs: lost})}</div>` : ""}</div></div>
      <div class="acts">${ephCleanPop(e, where, t("disk.eph_clean_btn"))}</div></div>`;
  }).join("")}</div>`;
}
// 一段「刚结束的临时实例」：标题、清除全部、反馈与列表（总览与「我的 Colab」共用；总览的折叠标题已写了名字与个数，title=false 时只留中断数）
function ephEndedSec(es, where, title = true, showInfo = true) {
  if (!es.length) return "";
  const relN = es.filter(e => e?.releasing).length;
  const lostN = es.filter(ephEndedLost).length;
  const parts = [];
  if (relN) parts.push(`<span style="color:var(--warn)">${esc(t("disk.eph_rel_pending_n", {count: relN}))}</span>`);
  if (lostN) parts.push(`<span style="color:var(--bad)">${esc(t("disk.eph_lost_n", {count: lostN}))}</span>`);
  const tagHtml = parts.join(t("disk.eph_head_tags_sep"));
  const headText = relN === es.length ? t("disk.eph_head_rel") : t("disk.eph_head_ended");
  const cleanAll = ephCleanAllPop(es, where);
  const showBar = title || tagHtml || showInfo || cleanAll;
  const barHtml = showBar
    ? `<div class="row wrap" style="gap:8px;align-items:center;margin-bottom:6px">${title ? `<b class="sm">${esc(headText)}</b><span class="sm mut">${t("disk.eph_head_count", {count: es.length, tags: tagHtml ? `${esc(t("disk.eph_head_tags_sep"))}${tagHtml}` : ""})}</span>` : tagHtml ? `<span class="sm">${tagHtml}</span>` : ""}
      ${showInfo ? `<span class="sm mut" ${tip(t("disk.eph_info_tip"))}>ⓘ</span>` : ""}<span class="sp"></span>${cleanAll}</div>`
    : "";
  return `${barHtml}
    ${EPH_CLEAN_MSG?.where === where ? `<div class="rn-state">${esc(EPH_CLEAN_MSG.m)}</div>` : ""}
    ${EPH_CLEAN_ERR?.where === where ? `<div class="rn-err">${esc(EPH_CLEAN_ERR.m)}</div>` : ""}
    ${ephEndedRows(es, where)}`;
}
// 清除刚结束临时实例的记录（POST /api/ephemeral/cleanup，#366）：只删看板上的状态与曲线文件，保留 30 天用量
let EPH_CLEAN_MSG = null, EPH_CLEAN_ERR = null, EPH_CLEAN_T = 0;
function canCleanEphemeral(e) {
  if (!LIVE || !ME?.write || !e?.project || e?.releasing) return false;
  if (ME.admin) return true;
  return (ME.own || []).includes(e.project);
}
function ephCleanPop(e, where = "host", label = t("disk.eph_clean_btn")) {
  if (!canCleanEphemeral(e)) return "";
  const key = `${e.id}:${where}`, open = popIs("eph-clean", key);
  const btn = `<button type="button" class="btn mini-btn" data-ephclean="open" data-host="${esc(e.id)}" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}">${esc(label)}</button>`;
  const body = open ? `<b>${esc(t("disk.eph_clean_title", {spec: ephemeralSpec(e)}))}</b>
    <div class="rn-note">${t("disk.eph_clean_note", {id: esc(e.id)})}</div>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}` : "";
  const go = `<button type="button" class="btn pri" data-ephclean="go" data-host="${esc(e.id)}" data-where="${esc(where)}" ${POP?.busy ? "disabled" : ""}>${esc(POP?.busy ? t("disk.eph_clean_busy") : t("disk.eph_clean_confirm"))}</button>`;
  return popConfirm(btn, open, body, go, true);
}
function ephCleanAllPop(es, where = "home") {
  const cands = (es || []).filter(canCleanEphemeral);
  if (cands.length < 2) return "";
  const key = `all:${where}`, open = popIs("eph-clean", key);
  const btn = `<button type="button" class="btn mini-btn" data-ephclean="open-all" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}">${esc(t("disk.eph_clean_all_btn", {count: cands.length}))}</button>`;
  const body = open ? `<b>${esc(t("disk.eph_clean_all_title"))}</b>
    <div class="rn-note">${t("disk.eph_clean_all_note")}</div>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}` : "";
  const go = `<button type="button" class="btn pri" data-ephclean="go-all" data-where="${esc(where)}" ${POP?.busy ? "disabled" : ""}>${esc(POP?.busy ? t("disk.eph_clean_busy") : t("disk.eph_clean_confirm"))}</button>`;
  return popConfirm(btn, open, body, go, true);
}

/* ---------- 首屏共用轻量原语（原自 overview_js/fleet.js） ---------- */
const FSC = {job: "var(--accent)", unknown: "var(--warn)", keepalive: "color-mix(in srgb, var(--muted) 55%, transparent)",
             idle: "color-mix(in srgb, var(--muted) 22%, transparent)", down: "var(--bad)"};
const fName = x => `${x.holder}（${x.id}）`;
const diskNotifyAlerts = () => {
  const out = [];
  for (const a of D.disk?.alerts || []) if (a.notify) out.push(a.msg);
  if (D.disk?.error) out.push(D.disk.error);
  return out;
};
// 组内服务器租期/续租告警同口径唯一判定（#1152）：复用 renewAlertMeta + formatRenewAlert，零重复优先级判断
function fleetLeaseAlert(x) {
  if (!x || typeof x !== "object" || x.platform_stopped) return null;
  const selfView = !!(LIVE && ME && !ME.admin);
  const h = hostForSrv(x);
  if (selfView) {
    // 真实 SELF_FLEET_KEYS 剥离了 pool_id/host_id/promoted，且已撤权池机在 D.hosts 中也被剥离 pool_id：
    // 统一按 hostForSrv（含 platform.fleet_id）、isPromotedSrv(x) 与 manage.hosted 准确静默已入池/升格托管机
    if (h?.pool_id || x.pool_id || isPromotedSrv(x) || h?.manage?.hosted) return null;
    return leaseSoon(x.lease_end) ? t("member.sh_fleet_lease_alert", {name: fName(x), lease: leaseText(x), ts: ts(x.lease_end)}) : null;
  }
  return formatRenewAlert(renewAlertMeta(h, x), {prefix: fName(x), mode: "fleet"});
}
function fleetAlerts(mine = true, includeDisk = true) {      // mine=false：首页用，自用主机与升格常驻机的租期那里由主机自己的告警（alertsOf）报，不重复；includeDisk=false：共享盘独立顶层入口分流（#775）
  const F = D.fleet, out = [], now = D.generated;
  if (F) {
    if (F.error) out.push(F.error);
    const q = F.quota || {};
    for (const x of [...F.servers, ...mine && F.mine || []]) {    // 平台页、抽屉也列自用主机的掉线、租期（守护不管它，不会没开成）
      if (x.down && !x.platform_fault && !x.platform_stopped) out.push(t("member.sh_fleet_down_alert", {name: fName(x), dur: dur(now - (x.since || x.last)), reason: x.down}));
      else if (x.platform_stopped && F.scope === "self") out.push(t("member.sh_fleet_plat_stopped_alert", {name: fName(x)}));
      if (!(!mine && hostForSrv(x))) {
        const fla = fleetLeaseAlert(x);
        if (fla) out.push(fla);
      }
      if (x.guard?.status === "fail") out.push(t("member.sh_fleet_guard_fail_alert", {name: fName(x), text: guardText(x)}));
    }
    if (q.public_max != null && q.public > q.public_max) {
      const srvN = q.public_servers ?? q.public;
      out.push(t("member.sh_fleet_pub_quota_alert", {used: q.public, servers: srvN, max: q.public_max}));
    }
    for (const m of fops().platform?.issues || []) out.push(t("member.sh_fleet_plat_check_alert", {ts: ts(fops().platform.t), msg: m}));
  }
  if (includeDisk && (F || (LIVE && ME && !ME.admin && D.disk?.df))) {
    out.push(...diskNotifyAlerts());
  }
  return out;
}
const srvById = id => D.fleet?.servers.find(s => s.id === id) || D.fleet?.mine.find(s => s.id === id);
// 升格入池常驻 SCM 主机与平台服务器唯一关联/身份判定（与后端 config.is_promoted_fleet / is_scm_slot / is_fleet_worker_managed 同口径，#907）
const srvForHost = h => !h ? null : (srvById(h.id) || (h.platform?.fleet_id ? srvById(h.platform.fleet_id) : null));
const hostForSrv = x => !x ? null : (D.hosts || []).find(e => e.id === (x.host_id || x.id) || (e.platform?.fleet_id && e.platform.fleet_id === x.id)) || null;
const renewOpForHost = h => !h ? null : renewOp(srvForHost(h)?.id || h.id);
const isPromotedSrv = x => !!(!x?.mine && (x?.promoted !== undefined ? x.promoted : x?.manage?.hosted));
const isManagedScmSrv = x => !!(x?.mine || isPromotedSrv(x));
// 换人（含换给自己、自用主机换给别人）、开机换了 id：旧的从列表去掉、新的登记上（op.conn.sid）。开着旧那台的抽屉跟到新的那台，
// 地址原地换掉、不记历史；不然抽屉停在“已经没有这一台”，要关掉重开（#72）。
// 换地址的唯一例外：它在 render 里调，经 nav 会再走 onRoute → render 重入，所以直接 history.replaceState、改 RHASH
function srvMoved() {
  const d = route().drw, op = fops().op, to = op?.conn?.sid;
  if (d?.k !== "srv" || srvById(d.id) || !(op?.ids || []).includes(d.id) || !to || !srvById(to)) return;
  history.replaceState(history.state, "", DH.srv(to)); RHASH = location.hash;
}
// 池的顺序：专用在前；看板认得的池（核对过、有模板作业）没有服务器也列出来，好在里面开新的
function fPools() {
  const F = D.fleet;
  if (!F) return [];
  const pp = F.quota?.private_pools || [], m = new Map();
  for (const x of [...F.servers, ...F.mine]) if (!m.has(x.pool || "")) m.set(x.pool || "", F.quota ? pp.includes(x.pool) : !x.public);
  for (const [p, v] of Object.entries(fops().pools || {})) {
    const pn = String(p || "").trim();
    if (pn && !m.has(pn) && v?.known !== false) m.set(pn, !!v.private);
  }
  return [...m].sort((a, b) => b[1] - a[1] || byName(a[0], b[0]));
}
const byName = (a, b) => String(a).localeCompare(String(b), "en", {sensitivity: "base"});
const poolMembers = p => [...D.fleet?.servers || [], ...D.fleet?.mine || []].filter(x => (x.pool || "") === p)
  .sort((a, b) => byName(a.holder, b.holder) || byName(a.id, b.id));
const srvOrder = () => fPools().flatMap(([p]) => poolMembers(p)).map(x => x.id);
// 统一主机抽屉「上一台、下一台」顺序唯一实现（#780）：与当前底页视觉卡片顺序一致
function hostOrder() {
  const r = route();
  if (r.kind === "hosts" && r.tab === "custom") return standaloneHosts().map(h => h.id);
  if (r.kind === "colab") return (D.hosts || []).filter(h => isEphemeralHost(h) && h.worker_up).map(h => h.id);
  const hs = D.hosts || [];
  const grps = groupHostsByPool(hs);
  return grps.some(g => g.pool) ? grps.flatMap(g => g.hosts.map(h => h.id)) : hs.map(h => h.id);
}
// 人员的顺序：有服务器的在前，再按名字首字母；人员卡与抽屉里的上一个、下一个照它
const peopleOrder = () => { const ppl = fops().people || {}, none = n => !(ppl[n].slots || []).length;
  return Object.keys(ppl).sort((a, b) => none(a) - none(b) || byName(a, b)); };
const gdWhyText = k => ({
  job: t("member.sh_gd_why_job"),
  keepalive: t("member.sh_gd_why_keepalive"),
  unknown: t("member.sh_gd_why_unknown"),
})[k] || "";
// GPU 现在的情况（设置页里没开守护的那几行只写这个）
const gdSit = x => gdWhyText(x.state) || (x.guard?.since ? t("member.sh_gd_idle_for", {dur: dur(D.generated - x.guard.since)}) : t("member.sh_gd_idle_just"));
// 守护只在探完一台时动手：t 之后（含 t）的第一次探测约在几点。每台按 interval 轮着探，已经过点的算现在
const probeAt = (x, t) => { const iv = D.fleet?.interval || 600, l = x.last || D.generated; return Math.max(D.generated, l + Math.max(1, Math.ceil((t - l) / iv)) * iv); };
function guardText(x) {
  const g = x.guard || {}, now = D.generated;
  if (g.status === "ours") return t("member.sh_gd_ours", {by: actorDisplayName(g.by), ts: tsHM(g.t)}) + (now < g.until ? t("member.sh_gd_ours_until", {ts: tsHM(g.until)}) : t("member.sh_gd_ours_watch"));
  if (g.status === "wait") return g.act ? t("member.sh_gd_wait_next", {sit: gdSit(x), ts: tsHM(probeAt(x, now))}) : t("member.sh_gd_wait_at", {sit: gdSit(x), ts: tsHM(probeAt(x, g.at))});
  if (g.status === "fail") return g.at ? t("member.sh_gd_fail_retry", {msg: g.fail.msg, ts: tsHM(probeAt(x, g.at))}) : g.fail.msg;
  if (g.status === "busy") return g.why ? t("member.sh_gd_busy_why", {why: g.why}) : x.state === "idle" ? t("member.sh_gd_busy_idle") : t("member.sh_gd_busy_sit", {sit: gdSit(x)});
  if (g.status === "off") return t("member.sh_gd_off");
  if (g.status === "borrowed") return t("member.sh_gd_borrowed");
  if (g.status === "worker") return t("member.sh_gd_worker");
  return t("member.sh_gd_down");
}
// 独立主机元数据缓存（LIVE 下按需读 GET /api/hosts 补齐管理员可见的 users 与连接配置，供 hostDrawer「细节」与编辑抽屉使用）
const standaloneHosts = () => (D.hosts || []).filter(isLocalDiskHost);
const STANDALONE_META = {byId: {}, at: 0, load: false, err: null, gen: 0};
// 独立主机元数据唯一失效与读取入口（#1260）：失效时同步清 byId / at / ETag 并推进 gen，防旧缓存或飞行中旧响应残留展示
function standaloneMetaInvalidate() {
  STANDALONE_META.gen += 1;
  STANDALONE_META.byId = {};
  STANDALONE_META.at = 0;
  STANDALONE_META.load = false;
  STANDALONE_META.err = null;
  if (typeof etagClear === "function") {
    etagClear("api/hosts");
    etagClear("api/hosts:default");
    etagClear("api/hosts:all");
  }
}
function standaloneMetaOf(id) {
  return (id && STANDALONE_META.at > 0 && STANDALONE_META.byId[id]) || null;
}
function standaloneLeave(r) {
  const keepMeta = r.drw?.k === "host" || (r.kind === "hosts" && r.tab === "custom");
  if (!keepMeta && (STANDALONE_META.at || STANDALONE_META.load || STANDALONE_META.err || Object.keys(STANDALONE_META.byId).length)) {
    standaloneMetaInvalidate();
  }
  const keepPop = r.kind === "home" || r.kind === "host" || r.kind === "hosts" || r.drw?.k === "host";
  if (!keepPop && POP?.k === "swk-stop") popClose();
}
function extSharedFromHost(h) {
  const raw = Array.isArray(h?.users) ? h.users.map(x => String(x).trim()).filter(Boolean) : [];
  const ownerLow = String(h?.owner || "").trim().toLowerCase();
  const out = [], seen = new Set();
  for (const u of raw) {
    if (u === "*") continue;
    const low = u.toLowerCase();
    if (ownerLow && low === ownerLow) continue;
    if (!seen.has(low)) { out.push(u); seen.add(low); }
  }
  return out;
}
function extPoolById(pid) {
  if (!pid) return null;
  return (D.pool?.pools || []).find(p => p && p.id === pid) || null;
}
// 统一主机右侧详情抽屉（#/host-drw/<id>，#690 U3a / U4）：
// 只留一条统一分支：概况固定「状态 / 标签 / 到期 / 盘 / 归属与共享」，底层接入方式、平台、机主、防卡顿上限、实例号统一折进「细节」折叠
function hostWeightSummary(h, meta = null) {
  const src = meta ?? h;
  const wp = src.weight_pool;
  const pool = extPoolById(wp);
  if (wp && (pool || !D.pool?.pools || !ME?.admin)) return t("member.sh_weight_synced", {pool: pool?.label || src.weight_pool_label || wp});
  return t(src.custom_weights || Object.keys(src.member_weights || {}).length ? "member.sh_weight_local" : "member.sh_weight_equal");
}
function hostSharingSummary(h, meta = null) {
  if (hostCaps(h).tenancy !== "public" || !isLocalDiskHost(h)) return "";
  const board = h.shared_board;
  if (!ME?.admin && !board) return "";
  const all = meta?.users ? meta.users.includes("*") : h.all_users || board?.all_users;
  const count = meta?.users ? extSharedFromHost({users: meta.users}).length : board?.member_count;
  const open = all || count || (count == null && board);
  const scope = all ? t("member.sh_share_all") : count ? t("member.sh_share_n", {n: count}) : open ? t("member.sh_share_yes") : t("member.sh_share_no");
  const link = canShareHost(h) && meta?.can_share !== false
    ? ` <a href="${open ? esc(DH.shared(h.id)) : "#/pool/shared"}">${esc(t("member.sh_share_cfg_link"))}</a>` : "";
  return scope + (open ? " · " + esc(hostWeightSummary(board || h, meta)) : "") + link;
}
// 平台服务器选项卡可见性唯一判定（#775）：未配置 SCM 或普通用户名下无平台机时自动隐藏
function hasScmTab() {
  const F = D.fleet, selfView = LIVE && ME && !ME.admin;
  return selfView ? !!(F && !F.error && (F.servers.length + F.mine.length > 0)) : !!F;
}
// 统一「主机」页选项卡栏（#/hosts、#/hosts/scm、#/hosts/custom，#775、#1173）：精简为 3 个，Colab 独立到一级入口 #/colab
function hostsTabs(tab) {
  const allN = (D.hosts || []).length;
  const F = D.fleet;
  const customN = standaloneHosts().length;
  const flWarn = hasScmTab() && F && (!!F.error || fleetAlerts(true, false).length > 0);
  const tabs = [
    ["all", esc(t("common.core_htab_all")), `<span class="ct">${allN}</span>`],
  ];
  if (hasScmTab()) {
    const scmN = F && !F.error ? F.servers.length + F.mine.length : (F?.error ? "!" : "");
    tabs.push(["scm", esc(t("common.core_htab_scm")), scmN !== "" ? `<span class="ct${flWarn ? " bad" : ""}">${scmN}</span>` : ""]);
  }
  tabs.push(["custom", esc(t("common.core_htab_custom")), `<span class="ct">${customN}</span>`]);
  return resourceTabs(t("admin.host_tabs_aria"), "#/hosts", tab, tabs);
}
function resourceTabs(label, base, tab, tabs) {
  return `<nav class="ftabs" aria-label="${esc(label)}">${tabs.map(([k, n, c]) =>
    `<a class="ftab${k === tab ? " on" : ""}" href="${base}${k === "all" ? "" : "/" + k}"${k === tab ? ' aria-current="page"' : ""}>${n}${c}</a>`
  ).join("")}</nav>`;
}
const DH = {srv: id => "#/hosts/scm/srv/" + encodeURIComponent(id), person: n => "#/people/" + encodeURIComponent(n), new: p => "#/hosts/scm/new/" + encodeURIComponent(p), auto: () => "#/hosts/scm/auto",
  recover: id => "#/hosts/scm/recover/" + encodeURIComponent(id),
  grab: (sub = "") => "#/hosts/scm/grab" + (sub ? "/" + encodeURIComponent(sub) : ""),
  renew: (id = "") => "#/hosts/scm/renew" + (id ? "/" + encodeURIComponent(id) : ""),
  merge: (sub = "") => "#/hosts/scm/merge" + (sub ? "/" + encodeURIComponent(sub) : ""),
            proj: id => `#/p/${encodeURIComponent(id)}/manage`, maint: id => `#/p/${encodeURIComponent(id)}/maintenance`, arch: () => "#/archived", otherProjs: () => "#/other-projects", newproj: () => "#/project/new", homeCustom: () => "#/home/custom",
            kpi: id => "#/kpi/" + encodeURIComponent(id),
            colabEdit: (id, section = "") => "#/colab/edit/" + encodeURIComponent(id) + (section ? "/" + encodeURIComponent(section) : ""),
            colaboauth: () => "#/colab/drive-oauth",
            colabGrab: id => "#/colab/grab/" + encodeURIComponent(id),
            colabCu: id => "#/colab/cu/" + encodeURIComponent(id),
            colabDrive: id => "#/colab/drive/" + encodeURIComponent(id),
            colabEvents: id => "#/colab/events/" + encodeURIComponent(id),
            logtail: q => "#/log-tail" + (q ? "?" + q : ""),
            host: id => "#/host-drw/" + encodeURIComponent(id),
            ext: (id = "") => id ? "#/ext/" + encodeURIComponent(id) : "#/ext/new",
            shared: (id = "") => id ? "#/pool/shared/edit/" + encodeURIComponent(id) : "#/pool/shared/new",
            extShare: id => "#/ext/share/" + encodeURIComponent(id),
            pool: (id = "") => id ? "#/pool/edit/" + encodeURIComponent(id) : "#/pool/new",
            announce: () => "#/announcements",
            disk: (id, dom = "", nodeId = "") => "#/disk-drw/" + encodeURIComponent(dom || diskDefaultDomainId(D.disk)) + "/" + encodeURIComponent(id || "") + (nodeId ? "/" + encodeURIComponent(nodeId) : ""),
            help: (sec = "") => sec ? "#/help/" + encodeURIComponent(sec) : "#/help"};
let DKEY = null, DLAST = "";
const dHead = (av, title, sub, right = "", mark = "", status = "") => { const b = dBack(), hov = !matchMedia("(hover: none)").matches;
  const backTxt = b ? t("member.sh_drw_back", {name: b}) : "", backTip = b ? t("member.sh_drw_back_tip", {name: b}) : "";
  return `<header class="dh">${b ? `<button type="button" class="btn mini-btn dback-btn" data-dback aria-label="${esc(backTxt)}"${hov ? " " + tip(backTip) : ""}>${icon("chevl")}<span>${esc(backTxt)}</span></button>` : ""}${av}
  <div class="fc-t"><span class="fc-n"><b>${title}</b>${mark}</span>${sub ? `<span class="sm mut">${sub}</span>` : ""}${status}</div>${right}
  <button class="ib" data-dclose aria-label="${esc(t("common.close"))}"${hov ? " " + tip(t("member.sh_drw_close_tip")) : ""}>${icon("x")}</button></header>`; };
// 全站唯一抽屉返回名称表（#769，配合 core.js DSTACK 返回栈）：覆盖所有抽屉类型
function dBackLabel(hash) {
  const d = hash && route(hash).drw;
  if (!d) return "";
  if (d.k === "ext") return !d.id ? t("member.sh_db_ext_new") : d.mode === "share" ? t("member.sh_db_ext_share") : d.id;
  if (d.k === "newproj") return t("common.nav_new_project");
  if (d.k === "proj") return D.projects.find(x => x.id === d.id)?.title || D.proj_meta?.[d.id]?.title || t("member.sh_db_proj");
  if (d.k === "maint") return t("common.feat_maintenance_retry_label");
  if (d.k === "pool") return d.id ? t("member.sh_db_pool_edit", {id: d.id}) : t("member.sh_db_pool_new");
  if (d.k === "host") return D.hosts.find(x => x.id === d.id)?.label || d.id;
  if (d.k === "srv") return srvById(d.id)?.holder || d.id;
  if (d.k === "auto") return t("member.sh_db_auto");
  if (d.k === "recover") return t("admin.rec_drw_title");
  if (d.k === "grab") return t("common.auto_grab");
  if (d.k === "renew") return t("member.sh_db_renew");
  if (d.k === "merge") return t("admin.fleet_merge_title");
  if (d.k === "new") return t("member.sh_db_new");
  if (d.k === "colabedit") return t(d.section === "members" ? "member.sh_db_colab_members" : "common.settings");
  if (d.k === "colaboauth") return t("member.sh_db_colab_oauth");
  if (d.k === "colabgrab") return t("common.auto_grab");
  if (d.k === "colabcu") return t("member.sh_db_colab_cu");
  if (d.k === "colabdrive") return t("member.sh_db_colab_drive");
  if (d.k === "colabevents") return t("member.sh_db_colab_events");
  if (d.k === "logtail") return t("member.sh_db_logtail");
  if (d.k === "arch") return t("common.nav_archive");
  if (d.k === "otherproj") return t("common.nav_other_projects_short");
  if (d.k === "announce") return t("common.nav_announcements");
  if (d.k === "homecust") return t("member.sh_db_homecust");
  if (d.k === "kpi") {
    const selfView = !!(LIVE && ME && !ME.admin);
    return ({
      compute: t("member.sh_kpi_compute"),
      work: t(selfView ? "member.sh_kpi_work_self" : "member.sh_kpi_work"),
      lease: t("member.sh_kpi_lease"),
      quota: t(selfView && !(D.pool?.pools?.length) ? "member.sh_kpi_lease" : "member.sh_kpi_quota"),
      alerts: t(selfView ? "member.sh_kpi_alerts_self" : "member.sh_kpi_alerts"),
    })[d.id] || t("member.sh_kpi_default");
  }
  if (d.k === "disk") return d.id ? t("member.sh_db_disk_of", {id: d.id}) : t("member.sh_db_disk");
  if (d.k === "help") return t("common.nav_help");
  return d.id === "+" ? t("member.sh_db_new_person") : (d.id || "");
}
// 清理返回栈中已失效或越权的抽屉项（例如数据刷新后无租期主机时清除旧 #/kpi/lease）
function dStackPrune() {
  for (let i = DSTACK.length - 1; i >= 0; i--) {
    const h = DSTACK[i], r = h && route(h);
    if (!r?.drw || !canOpenDrawer(r)) DSTACK.splice(i, 1);
  }
}
const dBack = () => {
  dStackPrune();
  const h = DSTACK.length ? DSTACK[DSTACK.length - 1] : null;
  return !h || h === location.hash ? "" : dBackLabel(h);
};
const dSec = (title, body, extra = "", id = "") => `<section class="card"${id ? ` id="${id}"` : ""}><div class="chd wrap"><b>${title}</b>${extra}</div>${body}</section>`;
const fErr = () => FERR ? `<div class="rn-err">${esc(FERR)}</div>` : "";
const borrowOf = x => x?.borrow?.since && !x.borrow.returned ? x.borrow : null;
// 按钮旁的小弹窗：点按钮在它下面弹出说明与「确认 / 取消」，同一时间只开一个（POP 记着是哪个）。点外面或按 Esc 等于取消（closePop）；
// 里面有输入的（表单：keep）点外面不关，只认 Esc 与「取消」。btn：触发按钮；open：开着；body：说明或表单；go：确认按钮。
// 宽屏：弹窗超出所在区域（抽屉、主内容区，再与视口取交）左右边时 fitPops 往回挪。窄屏（≤860）弹窗贴在屏幕底部（CSS 定 position: fixed），fitPops 只量软键盘
// 占掉的高度（--kb）与看得见的高度（--vvh），弹窗随之上移、变矮，确认键不被键盘挡住
let POP = null;
let POP_LOCK = false, POP_LOCK_T = 0;
const POP_IN_SEL = "input:not([type=checkbox]):not([type=radio]), textarea";
const POP_ACT_SEL = '.pop button, .pop [data-fop], .pop [data-pop-x], .pop [data-when], .pop [role="button"]';
function isPopTapAct(target) {
  const ae = document.activeElement, p = ae?.closest?.(".pop");
  if (!p || !ae.matches?.(POP_IN_SEL)) return false;
  const act = target?.closest?.(POP_ACT_SEL);
  return !!(act && act !== ae && act.closest(".pop") === p);
}
function popTapLock() {
  POP_LOCK = true;
  if (POP_LOCK_T) { clearTimeout(POP_LOCK_T); POP_LOCK_T = 0; }
  document.body?.classList?.add("pop-tap-lock");
}
function popTapUnlock(delay = 0, refit = true) {
  if (POP_LOCK_T) { clearTimeout(POP_LOCK_T); POP_LOCK_T = 0; }
  if (!POP_LOCK) return;
  const done = () => {
    POP_LOCK = false; POP_LOCK_T = 0;
    document.body?.classList?.remove("pop-tap-lock");
    if (refit) fitPops();
  };
  if (delay > 0) POP_LOCK_T = setTimeout(done, delay);
  else done();
}
let POP_MENU_TRIGGER = "", FMENU_VP = null;
const popIs = (k, id) => POP?.k === k && POP.id === id;
function syncFilterMenuVp() {
  FMENU_VP = filterMenuViewportBind(FMENU_VP, !!POP?.k?.startsWith("menu:fm:"), () => { if (POP?.k?.startsWith("menu:fm:")) fitPops(); });
}
function popClose() { POP = null; popTapUnlock(0, false); syncFilterMenuVp(); }
function popToggle(k, id, extra = {}) {
  const prevMenuTrig = POP?.k?.startsWith("menu:") ? (POP.trigger || "") : POP_MENU_TRIGGER;
  POP_MENU_TRIGGER = "";
  const same = popIs(k, id);
  popClose();
  if (typeof hideTip === "function") hideTip();
  if (!same) POP = {k, id, ack: false, ...(prevMenuTrig && !extra.trigger ? {trigger: prevMenuTrig} : {}), ...extra};
  syncFilterMenuVp();
}
const closePop = (all = true) => {
  const x = document.querySelector(`.pop${all ? "" : ":not(.keep)"} [data-pop-x]`);
  if (x) return x.click();
  if (POP && (String(POP.k || "").startsWith("menu:") || document.querySelector(`.pop.pop-menu${all ? "" : ":not(.keep)"}`))) {
    if (POP.trigger) { document.activeElement?.blur(); FFOCUS = POP.trigger; }
    popClose();
    render(false);
  }
};
const popXBtn = () => `<button type="button" class="btn" data-fop="popx" data-pop-x>${esc(t("common.cancel"))}</button>`;
const popConfirm = (btn, open, body, go, keep = false, popCls = "") => `<div class="popw">${btn}${open ? `<div class="pop${keep ? " keep" : ""}${popCls ? " " + popCls : ""}" role="dialog">${body}${go == null ? "" : `<div class="pop-b">${go}${popXBtn()}</div>`}</div>` : ""}</div>`;
// 轻量动作菜单唯一实现（#1109，复用 POP 单例、fitPops 定位与窄屏贴底弹层）：
// triggerOpts: {label, cls, id, ico, badge, dot, tip, disabled, noCaret, ariaLabel}
// items: [{group} | {sep: true} | {label, sub, ico, checked, active, badge, dot, danger, disabled, tip, href, drw, id, attrs}]
// opts.subPops: [{open, body, go, keep, popCls}] —— 允许菜单内危险项或复杂项原地切换为同锚点二次确认/内容浮窗，绝不降低安全门槛
function _popMenuDotPrio(dot) {
  if (!dot) return 0;
  if (String(dot).includes("--bad")) return 3;
  if (String(dot).includes("--warn")) return 2;
  return 1;
}
function popMenu(menuKey, id, triggerOpts, items, opts = {}) {
  const trig = triggerOpts || {}, subPops = opts.subPops || [];
  const clean = [];
  let pendingGrp = null, hasEnabled = false;
  for (const raw of items || []) {
    if (!raw) continue;
    if (raw.sep) {
      if (clean.length && !clean[clean.length - 1].sep) clean.push({sep: true});
      pendingGrp = null;
      continue;
    }
    if (raw.group) {
      pendingGrp = raw;
      continue;
    }
    if (pendingGrp) {
      if (clean.length && !clean[clean.length - 1].sep) clean.push({sep: true});
      clean.push(pendingGrp);
      pendingGrp = null;
    }
    clean.push(raw);
    if (!raw.disabled) hasEnabled = true;
  }
  while (clean.length && clean[clean.length - 1].sep) clean.pop();
  const activeSub = subPops.find(sp => sp && sp.open) || null;
  if (!hasEnabled && !activeSub) return "";
  const fullKey = "menu:" + menuKey, open = popIs(fullKey, id);
  const triggerId = trig.id || ("pm-" + String(menuKey).replace(/[^a-zA-Z0-9_-]/g, "_") + (id ? "-" + String(id).replace(/[^a-zA-Z0-9_-]/g, "_") : ""));
  let dot = trig.dot || "";
  if (!dot) {
    let bestP = 0;
    for (const it of clean) {
      const p = _popMenuDotPrio(it.dot);
      if (p > bestP) { bestP = p; dot = it.dot; }
    }
  }
  const hasCk = clean.some(it => typeof it.checked === "boolean");
  const label = trig.label ?? t("common.nav_more");
  const caret = trig.noCaret ? "" : `<span class="pm-caret" aria-hidden="true">▾</span>`;
  const expanded = open || !!activeSub;
  const btn = `<button type="button" class="btn${trig.cls ? " " + trig.cls : ""}" id="${esc(triggerId)}" data-popmenu="${esc(menuKey)}" data-id="${esc(id)}" aria-haspopup="menu" aria-expanded="${expanded}"${trig.ariaLabel ? ` aria-label="${esc(trig.ariaLabel)}"` : ""}${trig.disabled ? " disabled" : ""}${trig.tip && !expanded ? " " + tip(trig.tip) : ""}>${trig.ico ? icon(trig.ico) : ""}${esc(label)}${trig.badge ? " " + trig.badge : ""}${dot ? `<span class="cdot" style="background:${dot}"></span>` : ""}${caret}</button>`;
  let popHtml = "";
  if (open) {
    const body = clean.map(it => {
      if (it.sep) return `<div class="pm-sep" role="separator"></div>`;
      if (it.group) return `<div class="pm-grp">${esc(it.group)}</div>`;
      const cls = `pm-item${it.active || it.checked ? " on" : ""}${it.danger ? " danger" : ""}`;
      const ck = hasCk ? `<span class="pm-ck" aria-hidden="true">${it.checked ? "✓" : ""}</span>` : "";
      const ic = it.ico ? `<span class="pm-ico" aria-hidden="true">${icon(it.ico)}</span>` : "";
      const txt = `<span class="pm-txt"><span class="pm-lbl">${esc(it.label)}</span>${it.sub ? `<span class="pm-sub">${esc(it.sub)}</span>` : ""}</span>`;
      const tail = (it.badge || it.dot) ? `<span class="pm-tail">${it.badge || ""}${it.dot ? `<span class="cdot" style="background:${it.dot}"></span>` : ""}</span>` : "";
      const common = `${it.id ? ` id="${esc(it.id)}"` : ""}${it.drw ? ` data-drw="${esc(it.drw)}"` : ""}${it.attrs ? " " + it.attrs : ""}${it.tip ? " " + tip(it.tip) : ""}`;
      if (it.href && !it.disabled) {
        return `<a class="${cls}" href="${esc(it.href)}" role="menuitem"${common}>${ck}${ic}${txt}${tail}</a>`;
      }
      return `<button type="button" class="${cls}" role="menuitem"${common}${it.disabled ? " disabled" : ""}>${ck}${ic}${txt}${tail}</button>`;
    }).join("");
    popHtml = `<div class="pop pop-menu" role="menu">${body}</div>`;
  } else if (activeSub) {
    const bHtml = typeof activeSub.body === "function" ? activeSub.body() : (activeSub.body || "");
    const gHtml = typeof activeSub.go === "function" ? activeSub.go() : activeSub.go;
    const pCls = `pop${activeSub.keep ? " keep" : ""}${activeSub.popCls ? " " + activeSub.popCls : ""}`;
    popHtml = `<div class="${pCls}" role="dialog">${bHtml}${gHtml == null ? "" : `<div class="pop-b">${gHtml}${popXBtn()}</div>`}</div>`;
  }
  return `<div class="popw">${btn}${popHtml}</div>`;
}
// 弹窗里选一个将来的时刻（借卡的约定、改约定、优先的到期都用它）：日期框（type=date）+ 时、分两个下拉（分按 5 分钟一档；已有的值不在档上时另加它那一分），
// 下面一排小签：「现在」、往后加的相对量（在当前的值上累加，可连点）、清空（不约定、无期限）；再一句“到几点、还有多久”（tsNear、dur）。
// 不用 datetime-local：有的浏览器只弹日期、时分要手打（Issue #26）。
// 值记在 POP.until：完整的是 dtLocal 的写法（YYYY-MM-DDTHH:MM），空串是不约定，没填完的是缺了几段的同一写法（如 "T15:25"）；提交时经 whenT 换成 epoch 秒。
// 刚打开或点了「现在」时值是下一个 5 分钟档（whenNow），POP.wnow 为真：说明行写“请选一个将来的时刻”（不标红），点确认时照样拦下；手改或点 + 就清掉。
// o.fresh：上面的 POP.wnow；o.cap：最晚截止（借用是对方租期截止），晚于它的说明行写按它截止。
// 过去的、没填完的（日期只填一半时 value 为空、validity.badInput 为真，不能当成不约定）控件与说明行标红，点确认时 whenStop 拦下
const dtLocal = t => { if (!t) return ""; const d = new Date(t * 1000); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`; };
const whenT = v => { const t = v ? new Date(v).getTime() / 1000 : NaN; return t > 0 ? t : null; };
const whenHalf = v => !!v && !/^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(v);
const whenPast = v => !!v && !(whenT(v) > Date.now() / 1000);
const WHEN_ADD = [["admin.fleet_when_add_1h", 1], ["admin.fleet_when_add_3h", 3], ["admin.fleet_when_add_1d", 24], ["admin.fleet_when_add_3d", 72]];
const WHEN_COMPACT_PRESETS = [["admin.fleet_when_pre_2h", 2], ["admin.fleet_when_pre_1d", 24]];
function whenSay(v, none, o = {}) {
  const tv = whenT(v), now = Date.now() / 1000;
  return whenHalf(v) ? `<span class="bad">${esc(t("admin.fleet_when_half", {empty: o.empty || ""}))}</span>` : !v ? `<span class="mut">${esc(none)}</span>`
    : o.fresh ? `<span class="${o.stop ? "bad" : "mut"}">${esc(t("admin.fleet_when_fresh"))}</span>`
    : tv <= now ? `<span class="bad">${esc(t("admin.fleet_when_past", {ts: tsNear(tv)}))}</span>`
    : `${esc(t("admin.fleet_when_until_a"))}<b>${tsNear(tv)}</b>${esc(t("admin.fleet_when_until_b", {dur: dur(tv - now)}))}` + (o.cap && tv > o.cap ? `<span class="mut">${esc(t("admin.fleet_when_cap", {ts: tsNear(o.cap)}))}</span>` : "");
}
const whenBad = (v, o) => whenHalf(v) || (o.fresh ? !!o.stop : whenPast(v));
function whenPick(id, label, v, empty, none, o = {}) {
  const [, d = "", h = "", m = ""] = /^([\d-]*)T(\d*):(\d*)$/.exec(v || "") || [];
  const mins = Array.from({length: 12}, (_, i) => pad(i * 5)).concat(m && +m % 5 ? [m] : []).sort();
  const sel = (sfx, vals, cur, name) => `<select id="${id}-${sfx}" class="when-in when-t" aria-label="${esc(name)}">${cur ? "" : `<option value="" selected>--</option>`}${
    vals.map(x => `<option${x === cur ? " selected" : ""}>${x}</option>`).join("")}</select>`;
  const chip = (text, attr, on, cls = "") => `<button type="button" class="wq${cls}${on ? " on" : ""}" data-when="${id}" ${attr}>${esc(text)}</button>`;
  const rowHtml = `<div class="when-row"><input type="date" id="${id}" class="when-in when-d" min="${dtLocal(Date.now() / 1000).slice(0, 10)}" value="${esc(d)}">
      ${sel("h", Array.from({length: 24}, (_, i) => pad(i)), h, t("admin.fleet_when_hour"))}<span class="mut">:</span>${sel("m", mins, m, t("admin.fleet_when_min"))}</div>`;
  if (o.compact) {
    const customOpen = !!(o.customOpen || whenHalf(v) || whenPast(v) || o.fresh || (v && !o.preset));
    const presetBar = `<div class="wqs">${chip(empty, `data-wq="clr"`, !v && !customOpen, " clr")}${WHEN_COMPACT_PRESETS.map(([key, n]) => chip(t(key), `data-preset="${n}"`, !customOpen && o.preset === n)).join("")}${chip(t("admin.fleet_when_custom"), `data-wq="custom"`, customOpen)}</div>`;
    const customArea = customOpen
      ? `${rowHtml}<div class="wqs when-add-row">${chip(t("common.tl_now"), `data-wq="now" ${tip(t("admin.fleet_when_now_tip"))}`, o.fresh)}${WHEN_ADD.map(([key, n]) => chip(t(key), `data-add="${n}"`, false)).join("")}</div>`
      : "";
    return `<div class="when when-compact${whenBad(v, o) ? " bad" : ""}"><span class="sm">${label}</span>${presetBar}${customArea}
      <div class="when-say" data-none="${esc(none)}" data-empty="${esc(empty)}" data-cap="${o.cap || ""}">${whenSay(v, none, o)}</div></div>`;
  }
  return `<div class="when${whenBad(v, o) ? " bad" : ""}"><label class="sm" for="${id}">${label}</label>
    ${rowHtml}
    <div class="wqs">${chip(t("common.tl_now"), `data-wq="now" ${tip(t("admin.fleet_when_now_tip"))}`, o.fresh)}${WHEN_ADD.map(([key, n]) => chip(t(key), `data-add="${n}"`, false)).join("")}${chip(empty, `data-wq="clr"`, !v, " clr")}</div>
    <div class="when-say" data-none="${esc(none)}" data-empty="${esc(empty)}" data-cap="${o.cap || ""}">${whenSay(v, none, o)}</div></div>`;
}
function fitPops() {
  if (POP_LOCK) return;                                            // 手指正按在 .pop 按钮上：暂缓更新 --kb 与位置，等 click 触发或抬手解锁后再量（#750）
  const vv = window.visualViewport, root = document.documentElement.style;
  if (vv) { root.setProperty("--kb", `${Math.max(0, Math.round(innerHeight - vv.height - vv.offsetTop))}px`); root.setProperty("--vvh", `${Math.round(vv.height)}px`); }
  const [vt, bottom] = visualViewBand();
  for (const p of document.querySelectorAll(".pop")) {
    p.style.left = p.style.right = p.style.top = p.style.bottom = p.style.maxHeight = "";           // 每次从没挪过的位置量：宽屏挪过又转到窄屏的，不留着盖过贴底的样式
    if (getComputedStyle(p).position === "fixed") {
      if (p.classList?.contains("fm-pop")) filterMenuPlace(p);
      continue;                                                    // 窄屏贴底的普通弹窗走 CSS --kb/--vvh；筛选浮层统一经 filterMenuPlace 按 visualViewBand 落位
    }
    // 所在区域（抽屉、主内容区）与视口取交，左右各留 8px：超出右边往左挪，超出左边往右挪（两边都超出时贴左）。
    // 统一改 left（right: auto）：向左开（right: 0）与向右开（.pop-l，left: 0）的都挪得动（#143）
    const a = (p.closest(".db") || document.getElementById("main")).getBoundingClientRect(), r = p.getBoundingClientRect();
    const lo = Math.max(a.left, 0) + 8, hi = Math.min(a.right, document.documentElement.clientWidth || innerWidth) - 8;
    const dx = Math.max(lo - r.left, Math.min(0, hi - r.right));
    const anchor = p.parentElement?.getBoundingClientRect();
    placePopVert(p, anchor, vt, bottom, {limitHeight: !!p.classList?.contains("fm-pop")});
    if (dx) { p.style.left = `${p.offsetLeft + dx}px`; p.style.right = "auto"; }
  }
}

/* ---------- 首屏共用轻量原语（原自 overview_js/sched.js） ---------- */
// 调度卡（总览）：放行规则一句话，各项目的份额（权重占比，按近期用了卡或此刻有任务的项目算）与近期用量占比、此刻占几张卡、排队与在等几个、
// 近 1 天平均等多久（D.sched，overview.sched_view）。权重在胶囊上点 −、+ 直接改（schedW）；加撤优先与暂停在按钮旁的弹窗里，输入记在 POP。都经 POST /sched/…（schedPost）。
// 优先、暂停（p.focus、p.paused）为 null 或 {until, hosts}：hosts 为 null 是项目级的（主机清单 [sched.focus]、[sched.pause]，所有主机），按钮撤的是它；
// 只在几台单独下的（labmon pause … --host）列出主机，徽标悬停写撤销命令
let SMSG = null;
const wtxt = w => String(+(+w).toFixed(2));
const pname = id => projName(id, {always: true, plain: true}).trim();
const pauseMine = f => !!f?.by && String(f.by).toLowerCase() === String(ME?.name || "").toLowerCase();
const flagHosts = f => f.hosts.map(h => hostShort(D.hosts.find(x => x.id === h) || {id: h})).join(t("member.sh_sep_comma"));
// 优先、暂停的说明：到期，或只在哪几台（单独下的）与撤销命令；暂停另写谁下的，普通用户恢复不了的写找管理员（项目级 #16；
// 按主机的 paused.by 是 {主机: 谁下的}，#27：不是他下的那几台不给命令）
function flagTip(k, p) {
  const f = p[k], what = t(k === "focus" ? "member.sh_ovr_focus" : "member.sh_ovr_pause");
  const blocked = !f.hosts ? []
    : k === "focus" && canWrite(p.id) && !canWeight(p.id) ? f.hosts.filter(h => !canUseHost(h))
    : k === "paused" && f.by && canWrite(p.id) && !canWeight(p.id) ? f.hosts.filter(h => h in f.by && !pauseMine({by: f.by[h]}))
    : [];
  if (f.hosts) {
    const untilPart = f.until ? t("member.sh_flag_until_comma", {ts: tsNear(f.until)}) : "";
    if (!canWrite(p.id)) {
      return t("member.sh_flag_host_ro", {hosts: flagHosts(f), what, until: untilPart});
    }
    const mine = f.hosts.filter(h => !blocked.includes(h));
    const parts = [];
    if (mine.length) parts.push(t("member.sh_flag_host_undo", {hosts: flagHosts({hosts: mine})}));
    if (blocked.length) parts.push(t(k === "focus" ? "member.sh_flag_host_blocked_focus" : "member.sh_flag_host_blocked_pause", {hosts: flagHosts({hosts: blocked})}));
    return t("member.sh_flag_host_base", {hosts: flagHosts(f), what, until: untilPart}) + (parts.length ? t("member.sh_sep_semi") + parts.join(t("member.sh_sep_semi")) : "");
  }
  const base = f.until ? t("member.sh_flag_until", {ts: tsNear(f.until)}) : t("member.sh_no_expiry");
  const byPart = k !== "paused" ? "" : (f.by ? t("member.sh_flag_by", {by: f.by}) : canWeight(p.id) ? t("member.sh_flag_by_unknown") : "")
    + (canWrite(p.id) && !canWeight(p.id) && !pauseMine(f) ? t("member.sh_flag_not_mine") : "");
  return t("member.sh_flag_global", {base}) + byPart;
}
const flagText = (k, p) => p[k].hosts ? t("member.sh_flag_only_hosts", {hosts: flagHosts(p[k])}) : p[k].until ? t("member.sh_flag_until_paren", {ts: tsNear(p[k].until)}) : "";
const schSb = (p, act, cls, ic, text, hint) => `<button class="btn mini-btn ${cls}" data-sch="${act}" data-p="${esc(p.id)}" ${tip(hint)}>${ic ? icon(ic) : ""}${text}</button>`;
const schGo = (p, act, text) => `<button class="btn pri" data-sch="${act}" data-p="${esc(p.id)}" ${POP?.busy ? "disabled" : ""}>${esc(POP?.busy ? t("member.sh_saving_now") : text)}</button>`;
const schErr = () => POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "";
// 一个项目的权重胶囊「权重 − ×1 +」（调度卡的权重格、项目「管理」抽屉的调度节同一个；#143、#280：不弹浮窗，点一下就改，点数值可内联输入）。
// −、+ 在 W_STEPS 的相邻档间走（set_weight 认 0 到 1000），现值不在档上的往最近的那一档走；到头的那个键禁用。
// 点击 −、+ 不锁按钮，立即乐观更新 SWB 并联动 schedOn / shareBar 的「应得份额」，连续点击按 W_DEBOUNCE_MS（350ms）防抖合并成一次 POST /sched/weight；
// 请求期间若用户又改了新值，旧请求回包（按 seq 核对）不覆盖新值；失败时回滚到上一次已确认权重并提示。写回成功后不强制 collectNow(true)，避免整页闪卡。
// 后端 sched_view 已优先合并主机清单 [sched.weight]，下次轮询快照确认后 swCur 自动收掉乐观值（最多留 W_HOLD_MS）。
const W_HOLD_MS = 5 * 60000;
const W_STEPS = [0.1, 0.25, 0.5, 0.75, 1, 1.5, 2, 3, 4, 5, 6, 8, 10, 15, 20, 30, 50, 100, 200, 500, 1000];
const wStep = (w, d) => d < 0 ? W_STEPS.filter(s => s < w - 1e-9).pop() : W_STEPS.find(s => s > w + 1e-9);
const SWB = new Map();
let WED = null;
function swCur(p) {
  const e = SWB.get(p.id);
  if (e && !e.post && !e.timer && (Math.abs(p.w - e.w) < 1e-9 || Date.now() - e.t > W_HOLD_MS)) { SWB.delete(p.id); return null; }
  return e;
}
const swVal = p => { const e = swCur(p); return e ? e.w : p.w; };
function schedW(p, {compact = false} = {}) {
  const allowW = canWeight(p?.id);
  const w = swVal(p), ed = allowW && WED?.pid === p.id;
  const wTip = t("member.sh_weight_tip");
  const b = (act, d, ch, what) => { const to = wStep(w, d);
    return `<button type="button" class="btn wb" data-sch="${act}" data-p="${esc(p.id)}" aria-label="${esc(t("member.sh_weight_aria", {what}))}" ${to == null ? "disabled" : ""} ${tip(to == null ? t(d < 0 ? "member.sh_weight_min" : "member.sh_weight_max") : t("member.sh_weight_to", {what, to: wtxt(to)}))}>${ch}</button>`; };
  const mid = !allowW ? `<b class="num">×${wtxt(w)}</b>`
    : ed ? `<input type="text" inputmode="decimal" class="num win" data-win="${esc(p.id)}" value="${esc(WED.val)}" aria-label="${esc(t("member.sh_weight_input_aria"))}" autocomplete="off">`
    : `<button type="button" class="num wval" data-sch="we" data-p="${esc(p.id)}" aria-label="${esc(t("member.sh_weight_edit_aria"))}" ${tip(t("member.sh_weight_edit_tip"))}>×${wtxt(w)}</button>`;
  const body = (allowW ? b("wd", -1, "−", t("member.sh_weight_down")) : "") + mid + (allowW ? b("wu", 1, "+", t("member.sh_weight_up")) : "");
  return compact
    ? `<span class="flag wcap wcap-c" ${tip(wTip)}>${body}</span>`
    : `<span class="flag wcap"><span class="k" ${tip(wTip)}>${esc(t("member.sh_col_weight"))}</span>${body}</span>`;
}
// 一个项目的优先或暂停唯一规格（schedFlag、schedBtns、总览「调度 ▾」菜单共用，绝不复制状态判定、权限或确认文案）：
// 优先、撤销优先向项目主人与管理员开放（仅在同一人名下项目间排前，#535）；项目级暂停有了时，「恢复」只给管理员与下暂停的本人（pauseMine，#16）
function schedFlagSpec(p, k) {
  if (!p || !canWrite(p.id)) return null;
  const glob = !!(p[k] && !p[k].hosts);
  if (k === "paused" && glob && !canWeight(p.id) && !pauseMine(p[k])) return null;
  const isFocus = k === "focus";
  const act = isFocus ? (glob ? "uf" : "f") : (glob ? "ur" : "p");
  const goAct = isFocus ? (glob ? "ufgo" : "fgo") : (glob ? "urgo" : "pgo");
  const popKey = isFocus ? (glob ? "su" : "sf") : (glob ? "sr" : "sp");
  const label = isFocus ? t(glob ? "member.sh_act_unfocus" : "member.sh_ovr_focus") : t(glob ? "member.sh_act_resume" : "member.sh_ovr_pause");
  const cls = glob ? "undo" : "";
  const ico = isFocus ? (glob ? "undo" : "flag") : (glob ? "play" : "pause");
  const hint = isFocus
    ? t(glob ? "member.sh_hint_unfocus" : "member.sh_hint_focus")
    : t(glob ? "member.sh_hint_resume" : "member.sh_hint_pause");
  const keep = !glob;
  const open = popIs(popKey, p.id);
  const body = () => {
    if (isFocus) {
      if (glob) return `${esc(t("member.sh_pop_unfocus", {proj: pname(p.id)}))}${schErr()}`;
      return `<div class="rn-note"><b>${esc(t("member.sh_pop_focus_title", {proj: pname(p.id)}))}</b>${esc(t("member.sh_pop_focus_note"))}</div>
      ${whenPick("schu", t("member.sh_col_until"), POP.until, t("member.sh_no_expiry"), t("member.sh_pop_focus_until_tip"), {fresh: POP.wnow, compact: true, customOpen: !!POP.wcustom, preset: POP.wpreset})}${schErr()}`;
    }
    if (glob) return `${esc(t("member.sh_pop_resume", {proj: pname(p.id)}))}${schErr()}`;
    return `<div class="rn-note"><b>${esc(t("member.sh_pop_pause_title", {proj: pname(p.id)}))}</b>${esc(t("member.sh_pop_pause_note"))}</div>
      ${whenPick("schp", t("member.sh_col_until"), POP.until, t("member.sh_no_expiry"), t("member.sh_pop_pause_until_tip"), {fresh: POP.wnow, compact: true, customOpen: !!POP.wcustom, preset: POP.wpreset})}${schErr()}`;
  };
  const go = () => schGo(p, goAct, label);
  const btnHtml = schSb(p, act, cls, ico, label, hint);
  const menuItem = {
    label,
    ico,
    attrs: `data-sch="${act}" data-p="${esc(p.id)}"`,
    tip: hint,
  };
  const subPop = {open, keep, body, go};
  return {glob, act, goAct, popKey, label, cls, ico, tip: hint, keep, open, body, go, btnHtml, menuItem, subPop};
}
// 总览「项目与调度」行尾精简控制（#1110）：复用 schedFlagSpec 与 schedW 唯一实现；
// 常态行收敛进单个「调度 ▾」菜单，已优先或已暂停时外露 1 个紧急解除按钮方便一键解除
function schedRowControls(p) {
  if (!p || !canWrite(p.id)) return "";
  const fSpec = schedFlagSpec(p, "focus"), pSpec = schedFlagSpec(p, "paused");
  const quickSpec = pSpec?.glob ? pSpec : fSpec?.glob ? fSpec : null;
  const quickBtn = quickSpec
    ? popConfirm(quickSpec.btnHtml, quickSpec.open, quickSpec.open ? quickSpec.body() : "", quickSpec.open ? quickSpec.go() : "", quickSpec.keep)
    : "";
  const wSub = canWeight(p.id) ? {
    open: popIs("sw", p.id),
    keep: true,
    body: () => `<div class="rn-note"><b>${esc(t("member.sh_pop_w_title", {proj: pname(p.id)}))}</b>${esc(t("member.sh_pop_w_note"))}</div>
      <div class="row wrap" style="margin-top:8px">${schedW(p)}</div>`,
    go: `<button type="button" class="btn pri" data-fop="popx" data-pop-x>${esc(t("member.sh_done"))}</button>`,
  } : null;
  const items = [];
  const subPops = [];
  if (canWeight(p.id)) {
    items.push({
      label: t("member.sh_act_adj_weight", {w: wtxt(swVal(p))}),
      ico: "sliders",
      attrs: `data-sch="wpop" data-p="${esc(p.id)}"`,
      tip: t("member.sh_act_adj_weight_tip"),
    });
    subPops.push(wSub);
  }
  if (fSpec && quickSpec !== fSpec) {
    items.push(fSpec.menuItem);
    subPops.push(fSpec.subPop);
  }
  if (pSpec && quickSpec !== pSpec) {
    items.push(pSpec.menuItem);
    subPops.push(pSpec.subPop);
  }
  const menu = popMenu("proj-sched", p.id, {label: t("member.sh_act_sched"), cls: "mini-btn"}, items, {subPops});
  return (quickBtn || menu) ? `<div class="prow-ctl">${quickBtn}${menu}</div>` : "";
}
// 份额（调度卡、总览「项目与调度」与项目「管理」抽屉共用；#23 按人，#455 池成员权重，#797/#832 人层竞争期与项目层本人内部分配解耦）：
// - 全量活跃项目 on（用过卡、占着卡、排着队），全量活跃人数 n 与总权重 totW；
// - 竞争期活跃项目 con（有竞争期用量 puse > 0.005，或当前 contended 态在跑/排队），竞争期活跃人数 cn 与总权重 ctotW（合并后端匿名 cpeople_n/cpeople_w）；
// - 同一人（pk）的项目层 shareBar 只比本人名下多项目全量内部分配（p.use / myUse(pk) 对比 w / sw(pk)），单活跃项目收起项目条；
// - 人层 personBar 只比竞争期用量占比（puse / cuse_sum 对比 pw / ctotW），低于有效基数 CUSE_MIN_BASE（2 卡·时）时降噪为中性文字。
const pkOf = p => p.pk ?? null;
const pwOf = p => (typeof p?.pw === "number" && Number.isFinite(p.pw) && p.pw > 0) ? p.pw : 1;
const who = p => p.person || t(p.pk ? "member.sh_who_other" : "member.sh_who_unlisted");
const CUSE_MIN_BASE = 2;
function schedOn() {
  const ps = D.sched?.projects || [], contended = !!D.sched?.contended;
  const on = ps.filter(p => p.use > 0.005 || p.cards || p.queued || p.waiting);
  const byPk = new Map();
  for (const p of on) { const k = pkOf(p); if (!byPk.has(k)) byPk.set(k, pwOf(p)); }
  const localN = byPk.size;
  const localW = [...byPk.values()].reduce((a, v) => a + v, 0);
  const n = Number.isInteger(D.sched?.people_n) && D.sched.people_n > 0 ? Math.max(D.sched.people_n, localN) : localN;
  const totW = typeof D.sched?.people_w === "number" && Number.isFinite(D.sched.people_w) && D.sched.people_w > 0
    ? Math.max(D.sched.people_w, localW) : (n > localN ? localW + (n - localN) : localW);
  const isGpuBusy = p => typeof p.gpu_active === "boolean" ? p.gpu_active : !!(p.cards || p.queued || p.waiting);
  const con = ps.filter(p => (p.puse || 0) > 0.005 || (contended && isGpuBusy(p)));
  const cByPk = new Map();
  for (const p of con) { const k = pkOf(p); if (!cByPk.has(k)) cByPk.set(k, pwOf(p)); }
  const localCN = cByPk.size;
  const localCW = [...cByPk.values()].reduce((a, v) => a + v, 0);
  const cn = Number.isInteger(D.sched?.cpeople_n) && D.sched.cpeople_n >= 0 ? Math.max(D.sched.cpeople_n, localCN) : localCN;
  const ctotW = typeof D.sched?.cpeople_w === "number" && Number.isFinite(D.sched.cpeople_w) && D.sched.cpeople_w > 0
    ? Math.max(D.sched.cpeople_w, localCW) : (cn > localCN ? localCW + (cn - localCN) : localCW);
  const myOn = pk => on.filter(p => pkOf(p) === pk);
  const myUse = pk => ps.filter(p => pkOf(p) === pk).reduce((a, p) => a + (p.use || 0), 0);
  return {on, su: D.sched?.use_sum || 0, n, totW, con, cn, ctotW, contended,
          myOn, myUse,
          sw: pk => myOn(pk).reduce((a, p) => a + swVal(p), 0)};
}
// 几个人在用卡（调度卡按人分组、排位解释写不写人都看它）：近期在用的人超过一个
const schedPeople = () => schedOn().n > 1;
// 本人名下存在 ≥2 个活跃项目时才展示项目层内部分配条（#832）
function hasMultiProjShare(p) {
  if (!p) return false;
  const {on, myOn} = schedOn();
  return on.some(x => x.id === p.id) && myOn(pkOf(p)).length > 1;
}
function shareBar(p) {
  const {on, myOn, myUse, sw} = schedOn(), pk = pkOf(p);
  if (!on.some(x => x.id === p.id)) return `<span class="sm mut">${esc(t("member.sh_no_recent_gpu"))}</span>`;
  if (myOn(pk).length <= 1) {
    return `<span class="sm mut" ${tip(t("member.sh_single_proj_tip", {who: who(p), use: g1(p.use)}))}>—</span>`;
  }
  const w = swVal(p), ws = sw(pk), pu = myUse(pk), u = pu > 0 ? 100 * p.use / pu : 0;
  const d = ws > 0 ? 100 * w / ws : null;
  return d == null ? `<span class="sm mut">${esc(t("member.sh_no_recent_gpu"))}</span>` : `<div class="row" style="flex-wrap:nowrap">${segBar([{w: u, bg: color(p.id)}], {
    cls: "bar thin sch-sbar", style: "flex:1",
    tip: t("member.sh_share_bar_tip", {who: who(p), use: g1(p.use), pu: g1(pu), u: Math.round(u), w: wtxt(w), d: Math.round(d), ws: wtxt(ws), ratio: g1(p.use / w)}),
    marks: `<b class="due" style="left:${d}%"></b>`})}
    <span class="sm num nw bar-val w-share">${Math.round(u)}% <span class="mut">/ ${Math.round(d)}%</span></span></div>`;
}
// 一个人的「已用 / 应得」（人层竞争期份额唯一实现，#797/#832）：
// 分子分母严格按竞争期用量（puse / cuse_sum），应得竖线分母仅计竞争期活跃人员（cn / ctotW）；
// cuse_sum == 0 显式提示独用免记账，低于 CUSE_MIN_BASE（2 卡·时）改中性文字避免小样本极度放大。
function personBar(ps) {
  const {su, con, cn, ctotW, contended} = schedOn(), csu = D.sched?.cuse_sum ?? su, use = ps[0].puse || 0, pw = pwOf(ps[0]);
  const inComp = ps.some(p => con.includes(p));
  if (csu <= 0.005) {
    if (contended && inComp) {
      return `<span class="sm mut num" ${tip(t("member.sh_comp_start_tip", {who: who(ps[0]), use: g1(use), csu: g1(csu), min: CUSE_MIN_BASE}))}>${esc(t("member.sh_comp_start_txt", {use: g1(use), csu: g1(csu)}))}</span>`;
    }
    return `<span class="sm mut" ${tip(t("member.sh_comp_none_tip", {who: who(ps[0])}))}>${esc(t("member.sh_comp_none_txt"))}</span>`;
  }
  if (!inComp || !ctotW) {
    return `<span class="sm mut" ${tip(t("member.sh_comp_solo_tip", {who: who(ps[0])}))}>${esc(t("member.sh_comp_solo_txt"))}</span>`;
  }
  const d = 100 * pw / ctotW;
  const weighted = Math.abs(pw - 1) > 1e-6 || (cn > 0 && Math.abs(ctotW - cn) > 1e-6);
  const rule = weighted ? t("member.sh_comp_rule_weighted", {pw: wtxt(pw), cn, ctotW: wtxt(ctotW), d: Math.round(d)}) : t("member.sh_comp_rule_equal", {cn, d: Math.round(d)});
  if (csu < CUSE_MIN_BASE) {
    return `<span class="sm mut num" ${tip(t("member.sh_comp_low_tip", {who: who(ps[0]), use: g1(use), csu: g1(csu), min: CUSE_MIN_BASE, rule}))}>${esc(t("member.sh_comp_start_txt", {use: g1(use), csu: g1(csu)}))}</span>`;
  }
  return personShareBar(who(ps[0]), use, csu, 100 * use / csu, d, rule);
}
function personShareBar(name, use, csu, u, d, rule) {
  return `<div class="row" style="flex-wrap:nowrap">${segBar([{w: u, bg: "var(--muted)"}], {
    cls: "bar thin sch-sbar", style: "flex:1",
    tip: t("member.sh_person_bar_tip", {name, use: g1(use), csu: g1(csu), u: Math.round(u), rule}),
    marks: `<b class="due" style="left:${d}%"></b>`})}
    <span class="sm num nw bar-val w-share">${Math.round(u)}% <span class="mut">/ ${Math.round(d)}%</span></span></div>`;
}
function mySchedGroup(ps) {
  if (!ps?.length) return [];
  const mePerson = String(ME?.fleet_person || "").trim().toLowerCase();
  if (mePerson) {
    const hit = ps.filter(p => String(p.person || "").trim().toLowerCase() === mePerson);
    if (hit.length) return hit;
    // 已绑定 fleet_person 的管理员若名下无匹配项目（仅有其他默认管理员/历史无主项目），绝不冒用首组
    if (ME?.admin) return [];
  }
  // 普通用户（后端 _clean_sched 已裁剪仅含本人项目）或未绑定人员/离线预览：仅当列表只含单一人员键时返回该组
  const pks = new Set(ps.map(pkOf));
  if (pks.size === 1) return ps;
  if (ME && !ME.admin) {
    const first = ps.find(p => p.pk != null) || ps[0];
    const pk = pkOf(first);
    return ps.filter(p => pkOf(p) === pk);
  }
  return [];
}
// 竞争顺位唯一前端辅助（#1151）：优先消费后端 worker.pure.fair_ranks 算好的 crank / crank_n；
// 旧快照缺少 crank 时用相同「竞争期衰减卡·时 ÷ 人员权重，同分并列（容差 1e-6）」兜底计算，确保算力池页与调度卡同一口径。
function fairRanksFromEntries(entries) {
  if (!Array.isArray(entries) || entries.length < 2) return new Map();
  const scored = entries.map(([k, puse, pw]) => {
    const rawU = Number(puse);
    const u = Number.isFinite(rawU) && rawU > 0 ? rawU : 0;
    const rawW = Number(pw);
    const w = Number.isFinite(rawW) && rawW > 0 ? rawW : 1;
    return {k, val: u / w, ks: k == null ? "" : String(k)};
  });
  scored.sort((a, b) => a.val - b.val || a.ks.localeCompare(b.ks));
  const ranks = new Map();
  let prev = null, rank = 0;
  scored.forEach((it, idx) => {
    if (prev == null || Math.abs(it.val - prev) > 1e-6) {
      rank = idx + 1;
      prev = it.val;
    }
    ranks.set(it.k, rank);
  });
  return ranks;
}
function schedFairRanks() {
  const S = D.sched, ps = S?.projects || [];
  if (!S || !ps.length) return {ranks: new Map(), total: 0};
  if (typeof S.crank_n === "number") {
    const total = Number.isInteger(S.crank_n) && S.crank_n >= 2 ? S.crank_n : 0;
    const ranks = new Map();
    if (total >= 2) {
      for (const p of ps) {
        if (Number.isInteger(p.crank) && p.crank >= 1) ranks.set(pkOf(p), p.crank);
      }
    }
    return {ranks, total};
  }
  const {con} = schedOn();
  const seen = new Map();
  for (const p of con) {
    const k = pkOf(p);
    if (!seen.has(k)) seen.set(k, [k, p.puse || 0, pwOf(p)]);
  }
  const list = [...seen.values()];
  return {ranks: fairRanksFromEntries(list), total: list.length >= 2 ? list.length : 0};
}
function fairRankTip(rank, total, puse, pw, hlH, scopeLabel = "") {
  const hasPuse = typeof puse === "number" && Number.isFinite(puse);
  const u = hasPuse ? Math.max(0, puse) : null;
  const w = typeof pw === "number" && Number.isFinite(pw) && pw > 0 ? pw : 1;
  const hl = wtxt(hlH || D.sched?.hl_h || 24);
  const prefix = scopeLabel ? `${scopeLabel}` : "";
  const curLine = u != null
    ? t("member.sh_frank_cur", {u: g1(u), w: wtxt(w), val: g1(u / w)})
    : t("member.sh_frank_cur_empty");
  return t("member.sh_frank_tip", {scope: prefix, rank, total, hl, cur: curLine});
}
function fairRankBadge(rank, total, puse, pw, hlH, {prefix = "", cls = "", scopeLabel = ""} = {}) {
  if (!(Number.isInteger(rank) && rank >= 1 && Number.isInteger(total) && total >= 2)) return "";
  const tone = rank === 1 ? "b-ok" : "b-mute";
  const txt = prefix ? `${prefix} #${rank} / ${total}` : `#${rank}`;
  return `<span class="badge ${tone} num fair-rk${cls ? " " + cls : ""}" ${tip(fairRankTip(rank, total, puse, pw, hlH, scopeLabel))}>${txt}</span>`;
}
// 总览「项目与调度」卡与普通用户算力池页调度卡共用（#832/#1151）：多人活跃或存在竞争时顶部紧凑露出「我的竞争期份额」（复用唯一 personBar + 顺位与衰减账面）
function myPersonShareStrip(ps) {
  const S = D.sched;
  if (!S || !ps?.length) return "";
  const {n, cn} = schedOn();
  if (!(n > 1 || cn > 1 || S.contended)) return "";
  const g = mySchedGroup(ps);
  if (!g.length) return "";
  const pw = pwOf(g[0]), use = Number(g[0].puse || 0), hlH = S.hl_h ?? 24;
  const pwBadge = Math.abs(pw - 1) > 1e-6 ? ` <span class="badge b-ok" ${tip(t("member.sh_my_pw_tip", {w: wtxt(pw)}))}>×${wtxt(pw)}</span>` : "";
  const {ranks, total} = schedFairRanks();
  const rk = ranks.get(pkOf(g[0]));
  const rkBadge = rk != null ? ` ${fairRankBadge(rk, total, use, pw, hlH, {prefix: t("member.sh_comp_rank_lbl"), cls: "my-cshare-rk"})}` : "";
  const cuseNote = `<span class="sm mut num nw my-cshare-use" ${tip(t("member.sh_my_cuse_tip", {u: g1(use), hl: wtxt(hlH)}))}>${esc(t("member.sh_my_cuse_txt", {u: g1(use), hl: wtxt(hlH)}))}</span>`;
  return `<div class="my-cshare"><span class="sm nw"><b>${esc(t("member.sh_my_cshare_title"))}</b>${pwBadge}${rkBadge}</span><div class="my-cshare-bar">${personBar(g)}</div>${cuseNote}</div>`;
}
function canShareHost(h) {
  return !!ME?.admin && canOps() && h.can_share !== false && !h.pool_id && !h.returned && isLocalDiskHost(h)
    && hostCaps(h).tenancy === "public" && !hostCaps(h).pool && hostSupports(h, "shared_board").ok;
}
function poolMaxCardFreeMb(p) {
  if (p && typeof p.max_card_free_mb === "number" && Number.isFinite(p.max_card_free_mb) && p.max_card_free_mb >= 0) {
    return p.max_card_free_mb;
  }
  return null;
}
function floorGibText(mb) {
  const v = Math.floor(Math.max(0, Number(mb) || 0) * 10 / 1024) / 10;
  return v.toFixed(1);
}
// 算力池页双视角视图组件（#1120）：严格消费后端唯一聚合字段（user_stats / my_stat / active_w / contended / sched_free_gpus / queue.queued_total），不重复推导统计
const gpuNum = v => { const n = Number(v || 0); return Number.isFinite(n) ? String(+(n.toFixed(2))) : "0"; };
function poolQueuedTotal(p) {
  const q = p?.queue || {};
  if (typeof q.queued_total === "number") return q.queued_total;
  if (typeof q.items_total === "number") return q.items_total;
  if (Array.isArray(q.items)) return q.items.filter(w => !w?.hold).length;
  return Number(p?.queued || 0);
}
function poolJointEligible(p) {
  const n = Number(p?.queue?.joint_eligible);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : 0;
}
function poolUniqueQueued(ps = (D.pool?.pools || [])) {
  const uq = D.pool?.unique_queued;
  if (typeof uq === "number" && Number.isFinite(uq) && uq >= 0) return Math.floor(uq);
  return (ps || []).reduce((a, p) => a + poolQueuedTotal(p), 0);
}
function schedUniqueQueued() {
  const uq = D.sched?.unique_queued;
  return typeof uq === "number" && Number.isFinite(uq) && uq >= 0 ? Math.floor(uq) : null;
}
function poolSchedFreeGpus(p) {
  if (typeof p?.sched_free_gpus === "number") return Math.max(0, Math.min(Number(p.gpus || 0), p.sched_free_gpus));
  const hs = Array.isArray(p?.hosts) ? p.hosts : [];
  if (hs.length) return hs.reduce((a, h) => h.online && !h.drain && !h.returned ? a + Math.max(0, Number(h.free_gpus || 0)) : a, 0);
  return Math.max(0, Number(p?.free_gpus || 0));
}
function poolFutureTs(t, now) {
  return Number.isFinite(t) && t > now ? t : null;
}
function poolLoadSignal(p, now) {
  const free = poolSchedFreeGpus(p), share = p.shareable_cards || 0, backlog = p.queue?.backlog || 0;
  const next = poolFutureTs(p.next_free_ts, now), drain = poolFutureTs(p.drain_ts, now);
  const queued = poolQueuedTotal(p), jointEl = poolJointEligible(p);
  const state = (level, label) => ({level, label, free, share, backlog, queued, jointEl, next, drain});
  if (!(p.online > 0) || !p.gpus || (!free && p.running === 0)) return state("off", t("member.sh_pl_off"));
  if (free) return state("ok", t("member.sh_pl_ready"));
  if (share > 0 && !(backlog > 0) && !(jointEl > 0)) return state("ok", t("member.sh_pl_share"));
  if (next && next - now <= 3600) return state("warn", t("member.sh_pl_free_soon", {dur: dur(next - now)}));
  if (share > 0) return state("warn", t("member.sh_pl_share_q"));
  if (drain && drain - now <= 7200) return state("warn", t("member.sh_pl_light_q"));
  return state("bad", next ? t("member.sh_pl_busy") : queued || jointEl || backlog ? t("member.sh_pl_full_q") : t("member.sh_pl_full"));
}
function poolLoadBadge(p, now, {showName = false} = {}) {
  const {level, label, free, share, backlog, queued, jointEl, next, drain} = poolLoadSignal(p, now);
  const memory = p.shareable_max_free_mb;
  const jointTip = jointEl > 0 ? t("admin.pool_q_joint_tip_sfx", {n: jointEl}) : "";
  const detail = [
    t("member.sh_pl_tip_free", {prefix: showName ? p.label + " " : "", n: free}),
    share > 0 ? t("member.sh_pl_tip_share", {n: share}) + (memory ? t("member.sh_pl_tip_mem", {gb: floorGibText(memory)}) : "") : "",
    (p.sharedHost ? t("member.sh_pl_tip_q_host", {q: queued}) : t("member.sh_pl_tip_q_pool", {q: queued, b: backlog})) + jointTip,
    next ? t("member.sh_pl_tip_next", {ts: tsNear(next)}) : "",
    drain ? t("member.sh_pl_tip_drain", {ts: tsNear(drain)}) : "",
  ].filter(Boolean).join(t("member.sh_sep_comma_full"));
  return `<span class="pool-load pool-load-${level}" ${tip(detail + t("member.sh_period"))}>${esc(label)}</span>`;
}
function poolUserViewData(p, hostsById = null) {
  const totalGpus = Math.max(0, Number(p.gpus || 0));
  const freeGpus = Math.max(0, Math.min(totalGpus, Number(p.free_gpus || 0)));
  const schedFreeGpus = Math.min(freeGpus, poolSchedFreeGpus(p));
  const usedGpus = Math.max(0, totalGpus - freeGpus);
  const poolQueued = poolQueuedTotal(p);
  const maxFree = p.max_free_gpus != null
    ? Math.max(0, Number(p.max_free_gpus))
    : (p.hosts || []).reduce((m, h) => h.online && !h.drain && !h.returned ? Math.max(m, Number(h.free_gpus || 0)) : m, 0);
  const ms = p.my_stat && typeof p.my_stat === "object" ? p.my_stat : null;
  const myGpus = ms ? Math.max(0, Math.min(usedGpus, Number(ms.gpus || 0))) : null;
  const hlH = Number(p.hl_h) > 0 ? Number(p.hl_h) : (D.sched?.hl_h ?? 24);
  const poolCrankN = Number.isInteger(p.crank_n) && p.crank_n >= 2 ? p.crank_n
    : (ms && Number.isInteger(ms.crank_n) && ms.crank_n >= 2 ? ms.crank_n : 0);
  const myCrank = ms && Number.isInteger(ms.crank) && ms.crank >= 1 && poolCrankN >= 2 ? ms.crank : null;
  const myPuse = ms && typeof ms.puse === "number" && Number.isFinite(ms.puse) ? Math.max(0, ms.puse) : null;
  const myLocalPuse = ms && typeof ms.local_puse === "number" && Number.isFinite(ms.local_puse) ? Math.max(0, ms.local_puse) : null;
  const hasStats = Array.isArray(p.user_stats);
  const stats = hasStats ? p.user_stats.map(r => {
    const gpus = Math.max(0, Number(r?.gpus || 0));
    const queued = Math.max(0, Number(r?.queued || 0));
    if (r?.anon) {
      return {
        anon: true,
        other: true,
        self: false,
        gpus,
        queued,
        active: typeof r.active === "boolean" ? r.active : gpus > 0,
      };
    }
    const isSelf = !!r?.self;
    const isOther = !isSelf && !!r?.other;
    const isPri = !!r?.admin_priority;
    const isExempt = !isPri && !!r?.fair_exempt;
    // 他人缺失 crank / puse 时严禁回退到本人数据（#1187）：缺项保持 null 显示「—」
    const rCrank = isPri || isExempt ? null : (Number.isInteger(r?.crank) && r.crank >= 1 && poolCrankN >= 2 ? r.crank : (isSelf ? myCrank : null));
    const rPuse = isPri || isExempt ? null : (typeof r?.puse === "number" && Number.isFinite(r.puse) ? Math.max(0, r.puse) : (isSelf ? myPuse : null));
    const rLocalPuse = isPri || isExempt ? null : (typeof r?.local_puse === "number" && Number.isFinite(r.local_puse) ? Math.max(0, r.local_puse) : (isSelf ? myLocalPuse : null));
    const rWeight = isPri || isExempt ? 0 : (typeof r?.weight === "number" && Number.isFinite(r.weight) && r.weight > 0 ? r.weight : null);
    const rDeserved = isPri || isExempt ? 0 : (typeof r?.deserved === "number" && Number.isFinite(r.deserved) ? Math.max(0, r.deserved) : null);
    return {
      anon: false,
      other: isOther,
      self: isSelf,
      admin_priority: isPri,
      fair_exempt: isExempt,
      user: isSelf ? String(r?.user || "") : "",
      name: String(r?.name || (isSelf ? (r?.user || t("member.sh_me")) : t("member.sh_other_member"))),
      gpus,
      running: Math.max(0, Number(r?.running || 0)),
      queued,
      weight: rWeight,
      deserved: rDeserved,
      active: typeof r?.active === "boolean" ? r.active : gpus > 0,
      puse: rPuse,
      local_puse: rLocalPuse,
      crank: rCrank,
    };
  }) : [];
  const idleOtherCount = typeof p.idle_other_count === "number" && p.idle_other_count > 0
    ? Math.floor(p.idle_other_count) : 0;
  const nextFreeTs = typeof p.next_free_ts === "number" && Number.isFinite(p.next_free_ts) ? p.next_free_ts : null;
  const maxCardFreeMb = poolMaxCardFreeMb(p);
  return {
    totalGpus, freeGpus, schedFreeGpus, usedGpus, poolQueued, maxFree,
    hasStat: !!ms,
    hasStats, stats, idleOtherCount,
    myGpus,
    myRunning: ms ? Number(ms.running || 0) : null,
    myQueued: ms ? Number(ms.queued || 0) : null,
    myWeight: ms?.admin_priority ? 0 : (ms && Number(ms.weight) > 0 ? Number(ms.weight) : 1),
    deservedAll: ms ? Math.max(0, Number(ms.deserved_all || 0)) : null,
    deservedActive: ms ? Math.max(0, Number(ms.deserved_active || 0)) : null,
    activeW: typeof p.active_w === "number" ? p.active_w : 0,
    contended: !!p.contended,
    crankN: poolCrankN,
    myCrank,
    myPuse,
    myLocalPuse,
    hlH,
    rankScope: t(p.sharedHost ? "member.sh_scope_host" : "member.sh_scope_pool"),
    nextFreeTs,
    maxCardFreeMb,
    otherGpus: myGpus != null ? Math.max(0, +(usedGpus - myGpus).toFixed(2)) : usedGpus,
  };
}
function sharedHosts() {
  return (D.hosts || []).filter(h => h.shared_board && !h.pool_id && !hostCaps(h).pool && hostSupports(h, "shared_board").ok);
}
// 调度规则短句唯一生成（#789、#1159：总览「项目与调度」融合卡与算力池页「调度」卡共用；算法说明统一走 helpTip("sched")）
function schedRuleMeta(ps) {
  const {on: allOn} = schedOn();
  const on = allOn.filter(p => ps.includes(p)), fo = ps.filter(p => p.focus), pa = ps.filter(p => p.paused), many = schedPeople();
  // 按人分组（#23）：pk 相同的排在一起，组按这人近期用量合计从小到大（与放行的先后一致），组内照原顺序
  // 普通用户只下发本人项目（#441），groups.length <= 1 时不再渲染多余的人分组头与空「按人轮流」副标题
  const groups = [];
  for (const p of ps) { const g = groups.find(g => pkOf(g[0]) === pkOf(p)); g ? g.push(p) : groups.push([p]); }
  const grouped = many && groups.length > 1;
  const gUse = g => g[0].puse;
  if (grouped) groups.sort((a, b) => gUse(a) / pwOf(a[0]) - gUse(b) / pwOf(b[0]));
  const list = g => (g.some(p => on.includes(p)) ? g.filter(p => on.includes(p)) : g).map(p => `${esc(pname(p.id))} ×${wtxt(swVal(p))}`).join(t("member.sh_sep_comma"));
  const activeGroups = groups.filter(g => g.some(p => on.includes(p)));
  const foJoined = fo.map(p => esc(pname(p.id) + flagText("focus", p))).join(t("member.sh_sep_comma"));
  const paJoined = pa.map(p => esc(pname(p.id) + flagText("paused", p))).join(t("member.sh_sep_comma"));
  const rule = [fo.length ? t(many ? "member.sh_rule_focus_many" : "member.sh_rule_focus", {list: foJoined}) : "",
    grouped && activeGroups.length ? t("member.sh_rule_by_person", {list: activeGroups.map(g => `${esc(who(g[0]))}${Math.abs(pwOf(g[0]) - 1) > 1e-6 ? ` ×${wtxt(pwOf(g[0]))}` : ""}${t("member.sh_colon")}${list(g)}`).join(t("member.sh_sep_semi"))})
      : t(fo.length ? "member.sh_rule_rest_share" : "member.sh_rule_share", {list: (on.length ? on : ps).map(p => `${esc(pname(p.id))} ×${wtxt(swVal(p))}`).join(t("member.sh_sep_comma"))}),
    pa.length ? t("member.sh_rule_paused", {list: paJoined}) : ""].filter(Boolean).join(t("member.sh_sep_semi"));
  const flagSummary = [
    fo.length ? t("member.sh_flag_sum_focus", {list: foJoined}) : "",
    pa.length ? t("member.sh_flag_sum_paused", {list: paJoined}) : "",
  ].filter(Boolean).join(" · ");
  return {on, fo, pa, many, groups, grouped, gUse, rule, flagSummary};
}
// 等待表的排位解释：worker 的 admit 逐条比的（fair_key：这人的用量、同一人里的优先、用量 ÷ 权重、先来先跑；屏障），同一台主机上排在它前面的是谁
// 普通用户视角下 D.sched.projects 不含他人项目（#441）：元数据不可见时省略权重与归属，不误写默认「权重 1」或「看板上没有的项目」
function rankTip(x, ws) {
  if (x?.colab_wait && typeof colabRankTip === "function") return colabRankTip(x, D.generated || Date.now() / 1000);
  const cap = D.sched?.cap_min ?? 30;
  const isPoolRow = x.pool_id != null;
  if (isOtherJob(x)) {
    const sm = waitStateMeta(x);
    const rN = isPoolRow ? (x.pool_rank ?? null) : (x.pos?.n ?? null);
    const oLbl = otherJobLabel(x, "wait");
    const lines = [rN != null ? t("member.sh_rt_other_rank", {lbl: oLbl, n: rN}) : oLbl];
    if (x.pos?.barrier) lines.push(t("member.sh_rt_barrier_short", {cap}));
    if (x.since) lines.push(t("member.sh_waited_dur", {dur: dur(D.generated - x.since)}));
    lines.push(t("member.sh_rt_state", {why: sm.why}));
    return lines.join("\n");
  }
  if (!x.pos) {
    const jTip = !isOtherJob(x) && isJointQueueRow(x) && x.joint_status ? jointStatusMeta(x.joint_status).tip : "";
    if (x.held) return t(x.held === "paused" ? "member.sh_rt_held_paused" : "member.sh_rt_held_ovr");
    if (x.dep) return t("member.sh_rt_dep");
    if (x.backlog) return [t(x.pool_rank != null ? "member.sh_rt_backlog_rank" : "member.sh_rt_backlog", {n: x.pool_rank}), jTip].filter(Boolean).join("\n");
    return jTip;
  }
  const P = x.pos;
  const rankN = isPoolRow ? (x.pool_rank ?? P.n) : P.n;
  const same = isPoolRow
    ? ws.filter(y => y.pool_id === x.pool_id && (y.pool_rank != null || y.pos))
    : ws.filter(y => !y.pool_id && y.h && y.h === x.h && y.pos);
  const prev = isPoolRow && x.pool_rank != null
    ? same.find(y => y.pool_rank === x.pool_rank - 1)
    : same.find(y => y.pos?.n === P.n - 1);
  const sp = y => !isOtherJob(y) && D.sched?.projects?.find(p => p.id === y.project), sx = sp(x), sprev = prev && sp(prev), many = schedPeople();
  const mate = !!prev && !isOtherJob(prev) && (prev.project === x.project || (!!sx && !!sprev && pkOf(sprev) === pkOf(sx)));
  const prevName = !prev ? "" : isOtherJob(prev) ? otherJobLabel(prev, "wait") : (prev.project === x.project ? prev.name : pname(prev.project));
  const pp = prev?.pos;
  const weighted = pp?.pw || P.pw ? t("member.sh_rt_weighted_note") : "";
  const ahead = !prev ? t("member.sh_rt_none_ahead")
    : isOtherJob(prev) ? t("member.sh_rt_ahead_other", {name: prevName, barrier: pp?.barrier ? t("member.sh_rt_barrier_paren") : ""})
    : !pp ? t("member.sh_rt_ahead_simple", {name: prevName})
    : pp.owner_prio && !P.owner_prio ? t("member.sh_rt_ahead_owner", {proj: pname(prev.project)})
    : !mate && (pp.puse ?? 0) < (P.puse ?? 0) - 1e-9
      ? (sprev ? t("member.sh_rt_ahead_person", {proj: pname(prev.project), who: who(sprev), weighted, a: g1(pp.puse), b: g1(P.puse)})
               : t("member.sh_rt_ahead_member", {proj: pname(prev.project), weighted: P.pw ? t("member.sh_rt_weighted_note") : "", a: g1(pp.puse), b: g1(P.puse)}))
    : pp.focus && !P.focus ? t("member.sh_rt_ahead_focus", {proj: pname(prev.project)})
    : prev.project === x.project ? t("member.sh_rt_ahead_same", {name: prev.name}) : (pp.ratio != null && P.ratio != null && pp.ratio < P.ratio) ? t("member.sh_rt_ahead_ratio", {proj: pname(prev.project), r: pp.ratio}) : (pp.ratio ?? P.ratio) != null ? t("member.sh_rt_ahead_tie", {proj: pname(prev.project), r: pp.ratio ?? P.ratio}) : t("member.sh_rt_ahead_fifo", {proj: pname(prev.project)});
  const hostObj = x.h || waitHostById(x.host);
  const where = isPoolRow ? (x.pool_label || t("member.sh_pool_fallback")) : (hostObj ? hostShort(hostObj) : t("member.sh_host_fallback"));
  const headLine = isPoolRow
    ? t("member.sh_rt_head_pool", {where, rank: rankN, tot: same.length, hostRank: x.pool_rank != null && P.n != null && x.pool_rank !== P.n ? t("member.sh_rt_host_rank", {n: P.n}) : ""})
    : t("member.sh_rt_head_host", {where, tot: same.length, rank: P.n});
  const ownerTxt = sx ? who(sx) : t("member.sh_member_fallback");
  return [headLine,
    ...(P.owner_prio ? [t("member.sh_rt_owner_prio")] : []),
    ...(many && P.puse != null ? [P.pw && Math.abs(P.pw - 1) > 1e-9
      ? t("member.sh_rt_cmp_weighted", {who: ownerTxt, w: wtxt(P.pw), u: g1(P.puse)})
      : t("member.sh_rt_cmp_plain", {who: ownerTxt, u: g1(P.puse)})] : []),
    P.focus ? t(many ? "member.sh_rt_focus_many" : "member.sh_rt_focus", {proj: pname(x.project)}) : t("member.sh_rt_no_focus"),
    ...(P.ratio != null ? [t("member.sh_rt_ratio_line", {proj: pname(x.project), r: P.ratio, w: sx ? t("member.sh_rt_w_paren", {w: wtxt(swVal(sx))}) : "", ahead})] : [ahead]),
    t("member.sh_waited_dur", {dur: x.since ? dur(D.generated - x.since) : "—"})
      + (P.barrier ? t("member.sh_rt_barrier_full", {cap})
      : (P.behind || P.behind_person) ? t("member.sh_rt_behind", {who: behindDesc(P, pname), cap})
      : P.hold_host ? t("member.sh_rt_hold_host", {host: P.hold_host})
      : (x.since && D.generated - x.since < cap * 60) ? t("member.sh_rt_under_cap", {cap}) : ""),
    t("member.sh_rt_waiting_for", {why: x.why})].join("\n");
}
// 批量 renew/ka 中单台是否已完整恢复成功（对应后端 fleetops._srv(sid, ka=True)）：
// 已成功的单台在批操作继续处理后续主机或后续主机报错停下时，绝不继承整批 active / error 状态（#1152）
function renewOpDone(op, id) {
  if (!op || !id || !["renew", "ka"].includes(op.kind)) return false;
  return !!ownProp(op.servers, id)?.ka;
}
// 判定单台在 renew/ka 批操作中是否属于本次报错的受影响主机（#1152）：
// 后端 fleetops.start 会为全部 ids 预置空字典 {}（如 {A:{ka:true}, B:{stopped:true}, C:{}}），
// 故仅当 op.servers[k] 存在非空进度键时才算已开始执行：
// 1. 已 ka=true 恢复成功的单台不算失败；
// 2. 已开始执行且未 ka 的单台算失败，尚未轮到的后续主机（空字典或缺失）不背锅；
// 3. 已开始记录全为 ka=true（下一台在写 _srv 前即抛错）时，按 op.ids 顺序归因给首个未完成单台；
// 4. 全部均为空字典/未开始时：run_ka 归因给首台 ids[0]，run_renew（登录/核对前置失败）归因给全批。
function renewOpFailedFor(op, id) {
  if (!op || !op.error || !id || !["renew", "ka"].includes(op.kind)) return false;
  const ids = Array.isArray(op.ids) ? op.ids : [];
  if (!ids.includes(id) || renewOpDone(op, id)) return false;
  const srvs = op.servers && typeof op.servers === "object" ? op.servers : {};
  const hasProgress = k => {
    const rec = ownProp(srvs, k);
    return !!(rec && typeof rec === "object" && Object.keys(rec).length > 0);
  };
  const started = ids.filter(hasProgress);
  if (!started.length) return op.kind === "ka" ? ids[0] === id : true;
  const inFlight = started.filter(k => !renewOpDone(op, k));
  if (inFlight.length) return inFlight.includes(id);
  const nextId = ids.find(k => !renewOpDone(op, k));
  return nextId === id;
}
// 这台主机当前未完成或实际出错停下的续租/恢复操作（已成功单台与未轮到单台均不继承其他主机失败）
function renewOp(id) {
  const op = fops().op;
  if (!id || !op?.steps || !["renew", "ka"].includes(op.kind) || !(op.ids || []).includes(id)) return null;
  if (renewOpDone(op, id)) return null;
  if (!op.active && op.error && !renewOpFailedFor(op, id)) return null;
  return op;
}
function renewChip(h, {skipIncluded = true} = {}) {
  if (!h || typeof h !== "object") return "";
  const run = renewOpForHost(h), r = h.renew && typeof h.renew === "object" ? h.renew : null, sx = srvForHost(h);
  if (run?.active) {
    const lbl = t(run.auto_mode ? "member.sh_rn_auto_active" : "member.sh_rn_active");
    return `<span class="badge b-warn" ${tip(t(run.auto_mode === "force" ? "member.sh_rn_tip_force" : run.auto_mode === "gentle" ? "member.sh_rn_tip_gentle" : "member.sh_rn_tip_manual"))}>${esc(lbl)}</span>`;
  }
  if (needsKa(sx)) return `<span class="badge b-warn">${esc(t("member.sh_rn_need_ka"))}</span>`;
  if (run?.error) return `<span class="badge b-bad">${esc(t("member.sh_rn_stopped"))}</span>`;
  if (skipIncluded) {
    const skb = skipBadge(sx) || skipBadge(h);
    if (skb) return skb;
  }
  if (!r) {
    return h.auto_res?.off ? `<span class="badge b-mute" ${tip(t("member.sh_rn_no_autores_tip"))}>${esc(t("member.sh_rn_no_autores"))}</span>` : "";
  }
  const drainRaw = finiteNum(r.drain_s), endRaw = finiteNum(r.end), dlRaw = finiteNum(r.deadline);
  const drainH = drainRaw != null && drainRaw > 0
    ? +(drainRaw / 3600).toFixed(1)
    : (endRaw != null && dlRaw != null && endRaw > dlRaw
      ? +((endRaw - dlRaw) / 3600).toFixed(1)
      : (finiteNum(fops().auto_renew?.drain_h) ?? 2));
  const dlTxt = safeTs(r.deadline);
  const why = `${t(r.auto ? "member.sh_rn_auto_res" : "member.sh_rn_manual_res")}${t("member.sh_colon")}${r.why || ""}${dlTxt && r.mode !== "deadline" ? "\n" + t("member.sh_rn_dl_note", {ts: dlTxt, h: drainH}) : ""}`;
  const stage = typeof r.stage === "string" && r.stage
    ? r.stage
    : (r.state === "held" ? "held" : r.state === "ready" ? "ready" : r.mode === "drain" ? "draining" : r.mode === "deadline" ? "deadline" : "");
  if (stage === "held" || r.state === "held") return `<span class="badge b-warn" ${tip(r.why || "")}>${esc(t("member.sh_rn_held"))}</span>`;
  if (stage === "renewing") return `<span class="badge b-warn" ${tip(r.why || t("member.sh_rn_auto_active"))}>${esc(t("member.sh_rn_auto_active"))}</span>`;
  if (stage === "grace_stop") return `<span class="badge b-warn" ${tip(r.why || t("member.sh_rn_grace_tip"))}>${esc(t("member.sh_rn_grace"))}</span>`;
  if (stage === "draining") return `<span class="badge b-warn" ${tip(why)}>${esc(t("member.sh_rn_draining"))}</span>`;
  if (stage === "ready" || r.state === "ready") return `<span class="badge b-warn" ${tip(r.why || "")}>${esc(t("member.sh_rn_ready"))}</span>`;
  if (stage === "deadline") return `<span class="badge b-mute" ${tip(why)}>${esc(t("member.sh_rn_deadline"))}</span>`;
  return `<span class="badge b-mute" ${tip(why)}>${esc(t("member.sh_rn_reserve"))}</span>`;
}
// 新作业已运行后，能否继续恢复只看当前登记的标记。操作回执可随时收起或被覆盖。
const needsKa = x => !!(x && ownProp(fops().boot, x.id)?.needs_ka);

/* ---------- 首屏共用轻量原语（原自 overview_js/colab.js） ---------- */
/** @type {{user: string | null, scope: string, invitations: any[] | null, myDriveByPool: Record<string, any>, loading: boolean, loaded: boolean, err: string | null, at: number, reqId: number, busyKey: string | null, snapCount: number | null}} */
const COLAB_LIVE = {user: null, scope: "", invitations: null, myDriveByPool: {}, loading: false, loaded: false, err: null, at: 0, reqId: 0, busyKey: null, snapCount: null};
/** 读取 `/overview.json` 快照中的待接受邀请数（未提供时返回 null）。 */
function colabSnapInvitationCount() {
  return typeof D?.colab_invitation_count === "number" && Number.isFinite(D.colab_invitation_count)
    ? Math.max(0, Math.floor(D.colab_invitation_count))
    : null;
}
/** 获取当前用户待接受邀请数量（用于导航红点与提示；若快照计数已变动则立即以最新快照为准，不被旧缓存遮蔽）。 */
function colabInvitationCount() {
  const snapCnt = colabSnapInvitationCount();
  if (LIVE && ME?.name && COLAB_LIVE.user === ME.name && Array.isArray(COLAB_LIVE.invitations)) {
    if (snapCnt === null || COLAB_LIVE.snapCount === snapCnt) {
      return COLAB_LIVE.invitations.length;
    }
    return snapCnt;
  }
  if (snapCnt !== null) return snapCnt;
  if (Array.isArray(D?._colab_invitations)) return D._colab_invitations.length;
  return 0;
}
/**
 * 统一解析 Colab 池供给健康、冻结与结果抢救状态（唯一前端判定入口）：
 * - 严格直接消费后端字段，不在前端重算阈值，也不为普通成员补齐池主专属字段；
 * - 优先级：结果抢救 → 释放未确认且有计费风险 → 供给端离线且有托管卡 → 主备切换冻结 → 恢复核对中/离线无卡/短时异常 → 正常。
 * @param {any} pool
 * @param {number} [now]
 */
function colabSupplyMeta(pool, now = (D?.generated || Date.now() / 1000)) {
  const isOwner = !!pool?.is_owner;
  const provInfo = pool?.provider_info || pool?.provider || null;
  const providerOnline = pool?.provider_online === true;
  const providerFrozen = pool?.provider_frozen === true;
  const leaseFrozen = !!(pool?.lease_frozen ?? pool?.grab_progress?.lease_frozen ?? pool?.grab?.lease_frozen);
  const rawStatus = typeof pool?.provider_status === "string" ? pool.provider_status : "";
  const hasExplicitStatus = ["online", "stale", "offline", "reconciling", "reconcile_failed"].includes(rawStatus);
  const rawProviderStatus = hasExplicitStatus ? rawStatus : (providerFrozen ? "offline" : (providerOnline ? "online" : "offline"));
  // 冻结状态优先于核对中/核对失败，避免旧响应或脏缓存覆盖离线事实
  const providerStatus = providerFrozen ? "offline" : rawProviderStatus;
  const configured = provInfo && typeof provInfo.configured === "boolean" ? provInfo.configured : null;
  const lastSeen = provInfo && typeof provInfo.last_seen === "number" && Number.isFinite(provInfo.last_seen) ? provInfo.last_seen : null;
  const isUnconfigured = !providerOnline && !providerFrozen && configured === false && lastSeen == null;

  // 普通成员严格不读池主风险字段，绝不从其他缓存推断或补齐；仅读脱敏 supply_block（不计入侧栏红点）
  const supplyAlert = isOwner && typeof pool?.supply_alert === "string" ? pool.supply_alert : null;
  const supplyBlock = !isOwner && typeof pool?.supply_block === "string" ? pool.supply_block : null;
  const managedUnconfirmed = isOwner && typeof pool?.managed_unconfirmed === "number" && Number.isFinite(pool.managed_unconfirmed)
    ? Math.max(0, Math.round(pool.managed_unconfirmed))
    : 0;
  const guardedCount = isOwner && typeof pool?.guarded_count === "number" && Number.isFinite(pool.guarded_count)
    ? Math.max(0, Math.round(pool.guarded_count))
    : 0;
  const rescueCount = isOwner && typeof pool?.rescue_count === "number" && Number.isFinite(pool.rescue_count)
    ? Math.max(0, Math.round(pool.rescue_count))
    : 0;
  const rescueUntil = isOwner && typeof pool?.rescue_until === "number" && Number.isFinite(pool.rescue_until) ? pool.rescue_until : null;
  const rescueHardUntil = isOwner && typeof pool?.rescue_hard_until === "number" && Number.isFinite(pool.rescue_hard_until) ? pool.rescue_hard_until : null;

  const hasProvVer = !!(provInfo && Object.prototype.hasOwnProperty.call(provInfo, "guard_version"));
  const provGuardVer = hasProvVer && typeof provInfo.guard_version === "number" && Number.isFinite(provInfo.guard_version)
    ? provInfo.guard_version
    : null;
  let upgradeHint = "";
  if (isOwner && providerOnline && hasProvVer && (provGuardVer == null || provGuardVer < 1)) {
    upgradeHint = t("colab.supply_upgrade_old");
  } else if (isOwner && managedUnconfirmed > 0 && guardedCount > 0 && guardedCount < managedUnconfirmed) {
    upgradeHint = t("colab.supply_upgrade_legacy_n", {n: managedUnconfirmed - guardedCount});
  }

  const unnamed = isOwner ? Number(provInfo?.unnamed_session_count) || 0 : 0;
  let sessionHint = "";
  const reconcileFailed = !providerFrozen && (providerStatus === "reconcile_failed" || supplyAlert === "reconcile_failed");
  const reconciling = !providerFrozen && !reconcileFailed && (providerStatus === "reconciling" || supplyAlert === "reconciling");
  if (isOwner && (reconciling || reconcileFailed)) {
    if (provInfo?.sessions_error) {
      const cleanErr = colabFriendlyErr(String(provInfo.sessions_error).slice(0, 100), "");
      sessionHint = t("colab.supply_sess_err", {err: cleanErr});
    }
    else if (provInfo?.sessions_ambiguous) sessionHint = unnamed
      ? t("colab.supply_sess_ambig_unnamed")
      : t("colab.supply_sess_ambig");
  } else if (unnamed && providerOnline && providerStatus === "online" && !provInfo?.sessions_ambiguous) {
    sessionHint = t("colab.supply_sess_skipped", {n: unnamed});
  }
  const unreconciledSince = isOwner && provInfo && typeof provInfo.unreconciled_since === "number" && Number.isFinite(provInfo.unreconciled_since) && provInfo.unreconciled_since > 0
    ? provInfo.unreconciled_since
    : null;
  const blocked = !providerOnline || providerFrozen || leaseFrozen || providerStatus !== "online";
  /** @param {Record<string, any>} fields */
  const mk = fields => ({
    kind: "ok",
    level: /** @type {"ok" | "warn" | "bad" | "mute"} */ ("ok"),
    label: t("colab.supply_ok_lbl"),
    bannerBadge: "",
    title: t("colab.supply_ok_lbl"),
    message: "",
    extra: "",
    sessionHint,
    upgradeHint,
    attention: false,
    blocked,
    showBanner: false,
    providerOnline,
    providerFrozen,
    leaseFrozen,
    providerStatus,
    until: /** @type {number | null} */ (null),
    hardUntil: /** @type {number | null} */ (null),
    ...fields,
  });

  /** @type {string[]} */
  const extraParts = [];
  if (providerFrozen) extraParts.push(t("colab.supply_extra_frozen"));
  else if (reconcileFailed) extraParts.push(sessionHint || t("colab.supply_rec_fail_title"));
  else if (reconciling) extraParts.push(sessionHint || t("colab.supply_reconciling_title"));
  else if (providerStatus === "stale" && !isUnconfigured) extraParts.push(t("colab.supply_extra_stale"));
  if (leaseFrozen) extraParts.push(t("colab.supply_extra_lease_frozen"));

  // 1. 结果抢救（仅池主）
  if (isOwner && (supplyAlert === "rescuing" || rescueCount > 0)) {
    const until = (rescueUntil != null && rescueUntil > now) ? rescueUntil : (rescueHardUntil ?? rescueUntil);
    const msg = rescueCount > 1
      ? t("colab.supply_rescuing_msg_n", {n: rescueCount})
      : t("colab.supply_rescuing_msg_1");
    return mk({
      kind: "rescuing",
      level: "bad",
      label: t("colab.supply_rescuing_lbl"),
      title: t("colab.supply_rescuing_title"),
      message: msg,
      extra: extraParts.join(t("colab.sep_semi")),
      attention: true,
      showBanner: true,
      until,
      hardUntil: rescueHardUntil,
    });
  }

  // 2. 释放未确认且有计费风险（仅池主）
  if (isOwner && supplyAlert === "release_unconfirmed") {
    const msg = managedUnconfirmed > 0
      ? t("colab.supply_rel_unconf_msg_n", {n: managedUnconfirmed})
      : t("colab.supply_rel_unconf_msg_0");
    return mk({
      kind: "release_unconfirmed",
      level: "bad",
      label: t("colab.supply_rel_unconf_lbl"),
      bannerBadge: t("colab.supply_billing_risk"),
      title: t("colab.supply_rel_unconf_title"),
      message: msg,
      extra: extraParts.join(t("colab.sep_semi")),
      attention: true,
      showBanner: true,
    });
  }

  // 3. 供给端离线且有托管卡（仅池主）
  if (isOwner && (supplyAlert === "offline" || providerFrozen) && managedUnconfirmed > 0) {
    /** @type {string[]} */
    const offExtra = [];
    if (leaseFrozen) offExtra.push(t("colab.supply_off_risk_lease"));
    if (guardedCount < managedUnconfirmed) {
      offExtra.push(guardedCount > 0
        ? t("colab.supply_off_risk_guard_part", {guarded: guardedCount, total: managedUnconfirmed})
        : t("colab.supply_off_risk_guard_none"));
    }
    return mk({
      kind: "offline_risk",
      level: "bad",
      label: t("colab.supply_off_lbl"),
      bannerBadge: t("colab.supply_billing_risk"),
      title: t("colab.supply_off_3m_title"),
      message: t("colab.supply_off_risk_msg", {n: managedUnconfirmed}),
      extra: offExtra.join(t("colab.sep_semi")),
      attention: true,
      showBanner: true,
    });
  }

  // 3b. 非池主脱敏实例级抢救/释放阻塞（无计数与操作，不计入侧栏红点，不误标整池暂停派单）
  if (!isOwner && (supplyBlock === "rescuing" || supplyBlock === "release_unconfirmed")) {
    const isRel = supplyBlock === "release_unconfirmed";
    return mk({
      kind: supplyBlock,
      level: "warn",
      label: t(isRel ? "colab.supply_rel_unconf_lbl" : "colab.supply_rescuing_lbl"),
      title: t(isRel ? "colab.supply_rel_unconf_mem_title" : "colab.supply_rescuing_title"),
      message: t(isRel ? "colab.supply_member_rel_msg" : "colab.supply_member_rescuing_msg"),
      extra: extraParts.join(t("colab.sep_semi")),
      attention: false,
      showBanner: true,
    });
  }

  // 4. 主备切换冻结（由切主冻结条带人工解冻按钮承载，此处不重复出第二条红栏）
  if (leaseFrozen) {
    return mk({
      kind: "lease_frozen",
      level: "bad",
      label: t("colab.supply_lease_frozen_lbl"),
      title: t("colab.supply_lease_frozen_title"),
      message: providerFrozen
        ? t("colab.supply_lease_frozen_msg_off")
        : t("colab.supply_lease_frozen_msg"),
      extra: providerFrozen ? t("colab.supply_lease_frozen_extra_off") : "",
      attention: true,
      showBanner: false,
    });
  }

  // 5a. 供给端离线冻结（池主无托管卡，或普通成员；严格优先于核对失败与核对中）
  if (providerFrozen) {
    return mk({
      kind: "offline_frozen",
      level: "warn",
      label: isOwner ? t("colab.supply_off_frozen_lbl_owner") : t("colab.supply_off_frozen_lbl_mem"),
      bannerBadge: isOwner ? t("colab.supply_off_frozen_badge_owner") : t("colab.supply_pause_dispatch"),
      title: isOwner ? t("colab.supply_off_3m_title") : t("colab.supply_off_frozen_lbl_mem"),
      message: isOwner
        ? t("colab.supply_off_frozen_msg_owner")
        : t("colab.supply_queue_paused_msg"),
      attention: false,
      showBanner: true,
    });
  }

  // 5b. 持续会话核对失败满 3 分钟（通信仍在线，不伪造物理断线）
  if (reconcileFailed) {
    /** @type {string[]} */
    const failExtra = [];
    if (isOwner && sessionHint) failExtra.push(sessionHint);
    if (isOwner && unreconciledSince != null && now > unreconciledSince) {
      failExtra.push(t("colab.supply_rec_fail_dur", {dur: dur(Math.round(now - unreconciledSince))}));
    }
    return mk({
      kind: "reconcile_failed",
      level: "warn",
      label: isOwner ? t("colab.supply_rec_fail_lbl_owner") : t("colab.supply_rec_fail_lbl_mem"),
      bannerBadge: t("colab.supply_rec_fail_badge"),
      title: t("colab.supply_rec_fail_title"),
      message: isOwner
        ? t("colab.supply_rec_fail_msg_owner")
        : t("colab.supply_rec_fail_msg_mem"),
      extra: failExtra.join(t("colab.sep_semi")),
      attention: false,
      showBanner: true,
    });
  }

  // 5c. 在线核对中
  if (reconciling) {
    return mk({
      kind: "reconciling",
      level: "warn",
      label: t("colab.supply_reconciling_lbl"),
      bannerBadge: t("colab.supply_reconciling_badge"),
      title: sessionHint ? t("colab.supply_reconciling_title_hint") : t("colab.supply_reconciling_title"),
      message: isOwner
        ? sessionHint || t("colab.supply_reconciling_msg_owner")
        : t("colab.supply_reconciling_msg_mem"),
      attention: false,
      showBanner: true,
    });
  }

  // 5c. 短时连接异常（排除尚未配置供给端的新池）
  if (!isUnconfigured && (providerStatus === "stale" || supplyAlert === "stale")) {
    return mk({
      kind: "stale",
      level: "warn",
      label: t("colab.supply_stale_lbl"),
      bannerBadge: t("colab.supply_stale_badge"),
      title: t("colab.supply_stale_title"),
      message: isOwner
        ? t("colab.supply_stale_msg_owner")
        : t("colab.supply_stale_msg_mem"),
      attention: false,
      showBanner: true,
    });
  }

  // 5d. 普通离线/未连入
  if (!providerOnline && providerStatus !== "online") {
    if (!isOwner && !isUnconfigured && hasExplicitStatus && providerStatus === "offline") {
      return mk({
        kind: "offline_member",
        level: "warn",
        label: t("colab.supply_off_frozen_lbl_mem"),
        bannerBadge: t("colab.supply_pause_dispatch"),
        title: t("colab.supply_off_frozen_lbl_mem"),
        message: t("colab.supply_queue_paused_msg"),
        attention: false,
        showBanner: true,
      });
    }
    return mk({
      kind: isUnconfigured ? "unconfigured" : "offline_idle",
      level: "mute",
      label: t("colab.supply_unconf_lbl"),
      title: t("colab.supply_unconf_lbl"),
      message: isOwner ? t("colab.supply_unconf_msg_owner") : t("colab.supply_queue_paused_msg"),
      attention: false,
      showBanner: false,
    });
  }

  // 6. 正常在线
  return mk({});
}

/**
 * 唯一统计健康判定展示投影（严格仅池主可见，独立于 provider_online 与侧栏红点）。
 * 直接消费后端 guard.stats_health_view() 结果，不复制阈值判定。
 * @param {any} pool
 * @param {{hasStaleRisk?: boolean}} [opts]
 */
function colabStatsHealthMeta(pool, opts = {}) {
  if (!pool?.is_owner || colabIsObserver(pool)) return null;
  const hasTop = Object.prototype.hasOwnProperty.call(pool, "stats_health");
  const sh = hasTop ? pool.stats_health : (pool.provider_info?.stats_health ?? pool.provider?.stats_health ?? null);
  if (!sh || typeof sh !== "object") return null;
  const status = typeof sh.status === "string" ? sh.status : "";
  const issue = sh.issue === "usage" || sh.issue === "drive" ? sh.issue : null;
  if (!issue || !["auth", "proxy", "failed", "stale"].includes(status)) return null;
  if (status === "stale" && issue === "usage" && opts.hasStaleRisk) return null;
  const isDrive = issue === "drive";
  const sample = sh[issue] && typeof sh[issue] === "object" ? sh[issue] : null;
  const other = sh[isDrive ? "usage" : "drive"];
  const streak = typeof sample?.fail_streak === "number" && Number.isFinite(sample.fail_streak)
    ? Math.max(0, Math.round(sample.fail_streak))
    : 0;
  const lastSuccessAt = typeof sample?.last_success_at === "number" && Number.isFinite(sample.last_success_at) && sample.last_success_at > 0
    ? sample.last_success_at
    : null;
  const titleKey = status === "auth"
    ? (isDrive ? "colab.stats_auth_drive_title" : "colab.stats_auth_usage_title")
    : status === "proxy"
      ? (isDrive ? "colab.stats_proxy_drive_title" : "colab.stats_proxy_usage_title")
      : status === "failed"
        ? (isDrive ? "colab.stats_fail_drive_title" : "colab.stats_fail_usage_title")
        : (isDrive ? "colab.stats_stale_drive_title" : "colab.stats_stale_usage_title");
  const badgeKey = status === "auth" ? "colab.stats_auth_badge"
    : status === "proxy" ? "colab.stats_proxy_badge"
      : status === "failed" ? "colab.stats_fail_badge"
        : "colab.stats_stale_badge";
  const msgKey = status === "auth"
    ? (isDrive ? "colab.stats_auth_drive_msg" : "colab.stats_auth_usage_msg")
    : status === "proxy" ? "colab.stats_proxy_msg"
      : status === "failed" ? "colab.stats_fail_msg"
        : "colab.stats_stale_msg";
  /** @type {string[]} */
  const extraParts = [];
  if (streak > 0) extraParts.push(t("colab.stats_streak", {n: streak}));
  if (lastSuccessAt != null) extraParts.push(t("colab.stats_last_ok", {ts: tsNear(lastSuccessAt)}));
  else if (sample) extraParts.push(t("colab.stats_no_ok"));
  if (other?.status === "ok") extraParts.push(t(isDrive ? "colab.stats_other_usage_ok" : "colab.stats_other_drive_ok"));
  return {
    kind: status,
    issue,
    level: /** @type {"warn"} */ ("warn"),
    title: t(titleKey),
    badge: t(badgeKey),
    message: t(msgKey),
    extra: extraParts.join(t("colab.sep_semi")),
    streak,
    lastSuccessAt,
  };
}
/**
 * 读取 Colab 池当前有效并发上限唯一入口（严格消费后端 effective_cap，绝不在前端重算）。
 * @param {any} p
 * @returns {number}
 */
function colabEffectiveCap(p) {
  const eff = p?.effective_cap;
  if (typeof eff === "number" && Number.isFinite(eff) && eff >= 1) return Math.round(eff);
  const cfg = p?.max_concurrent;
  if (typeof cfg === "number" && Number.isFinite(cfg) && cfg >= 1) return Math.round(cfg);
  return 1;
}
/** @param {string} s */
function _colabEscapeRe(s) {
  return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
/**
 * 将后端错误消息温和包装为面向用户的中文表达，避免透出底层实现词与裸 HTTP 状态码。
 * 兼容旧日志/已落盘记录中的历史短语归一化（如「网络瞬态抖动 · 503」「分配回执异常」等）。
 * @param {any} raw
 * @param {string} [fallback]
 * @returns {string}
 */
function colabFriendlyErr(raw, fallback = t("colab.err_fallback")) {
  const s = String(raw || "").trim();
  if (!s) return fallback;
  const zh = key => t(key, undefined, {lang: "zh-CN"});
  const legacyAlloc = _colabEscapeRe(zh("colab.err_src_alloc_receipt"));
  const legacyRecSess = _colabEscapeRe(zh("colab.err_src_reconciling_sess"));
  const legacyTr = `(?:${_colabEscapeRe(zh("colab.err_src_legacy_transient"))}|${_colabEscapeRe(zh("colab.err_src_transient"))})`;
  const unwrapAlloc = (_, inner) => {
    const why = String(inner || "").trim();
    return why ? t("colab.err_word_checking_join", {reason: why}) : t("colab.err_word_no_start_res");
  };
  let out = s
    .replaceAll(zh("colab.err_src_provider_stopped_partial"), t("colab.err_word_stopped_partial"))
    .replaceAll(zh("colab.err_src_provider_stopped"), t("colab.err_word_stopped"))
    .replaceAll(zh("colab.err_src_submit_receipt_to"), t("colab.err_word_start_timeout_chk"))
    .replaceAll(zh("colab.err_src_wait_receipt_to"), t("colab.err_word_start_timeout_chk"))
    .replace(new RegExp(`${legacyAlloc}\uFF08([\\s\\S]*?)\uFF09[\uFF0C,]?\\s*${legacyRecSess}`), unwrapAlloc)
    .replace(new RegExp(`${legacyAlloc}\\(([^()]*)\\)[\uFF0C,]?\\s*${legacyRecSess}`), unwrapAlloc)
    .replace(new RegExp(`${legacyTr}((?: · [A-Za-z0-9_]+)*?) · (503|500|502|504)(?=$|[^0-9A-Za-z._-])`), (_, mid, code) =>
      (code === "503" ? t("colab.err_src_unavail_503") : t("colab.err_src_svc_err", {code})) + mid
    )
    .replaceAll(zh("colab.err_src_legacy_transient"), t("colab.err_src_transient"))
    .replace(/\bprovider\b/gi, t("colab.err_word_provider"))
    .replace(/\bseqlock\b/gi, t("colab.err_word_seqlock"))
    .replace(/\battempt(_id)?\b/gi, t("colab.err_word_attempt"))
    .replace(/\boutbox\b/gi, t("colab.err_word_outbox"))
    .replaceAll(zh("colab.err_src_probe"), t("colab.err_word_probe"))
    .replaceAll(zh("colab.err_src_watchdog"), t("colab.err_word_watchdog"))
    .replaceAll(zh("colab.err_src_lease"), t("colab.err_word_lease"))
    .replace(/\b([A-Za-z0-9_-]+):hm\b/g, (_, a) => t("colab.tier_hm_lbl", {accel: a}))
    .replace(/\b([A-Za-z0-9_-]+):std\b/g, "$1")
    .replace(/\s*[（(]\s*(?:HTTP\s*)?(?:412|429|400)\s*[）)]/gi, "")
    .replaceAll(zh("colab.err_src_full"), t("colab.err_word_full"))
    .replaceAll(zh("colab.err_src_backoff"), t("colab.err_word_backoff"));
  if (langResolved() === "en") {
    if (out === zh("colab.err_word_stopped")) return t("colab.err_word_stopped");
    const [svcPre, svcSfx] = zh("colab.err_src_svc_err").split("{code}");
    if (svcPre && svcSfx !== undefined) {
      out = out.replace(new RegExp(`${_colabEscapeRe(svcPre)}(\\d{3})${_colabEscapeRe(svcSfx)}`, "g"), (_, code) =>
        t("colab.err_src_svc_err", {code})
      );
    }
    const [nthPre, nthSfx] = zh("colab.err_word_tier_nth").split("{n}");
    if (nthPre && nthSfx) {
      out = out.replace(new RegExp(`${nthPre.trim()}\\s*(\\d+)\\s*${nthSfx.trim()}`, "g"), (_, n) => t("colab.err_word_tier_nth", {n}));
    }
    for (const k of [
      "err_src_unavail_503", "err_src_transient",
      "err_word_stopped_partial", "err_word_start_timeout_chk", "err_word_no_start_res",
      "err_word_checking_started", "err_word_apply_timeout",
      "err_word_no_elig_all_p", "err_word_no_elig_all", "err_word_no_elig_one",
      "err_word_skipped_next", "err_word_wait_cool", "err_word_manual_paused",
      "err_word_att_frozen", "err_word_att_paused", "err_word_att_default",
      "err_word_no_match_pool", "err_word_tier_start_chg", "err_word_tier_changed",
      "err_word_last_tier", "err_word_tier_pfx", "err_word_cool_prefix",
      "err_word_cool_suffix", "err_word_paused", "err_word_target_fallback",
    ]) {
      const src = zh(`colab.${k}`);
      if (src) out = out.replaceAll(src, t(`colab.${k}`));
    }
    out = out
      .replace(/，\s*/g, ", ")
      .replace(/；\s*/g, "; ")
      .replace(/：\s*/g, ": ")
      .replace(/（/g, " (")
      .replace(/）/g, ")")
      .replace(/,\s*([a-z])/g, ", $1")
      .replace(/\s{2,}/g, " ")
      .trim();
  }
  return out;
}
/** 归一化 Colab 池列表：优先读 D.colab_pools，旧离线快照自动从 D.my_colab 适配为单人池。 */
function colabPoolsList() {
  if (Array.isArray(D.colab_pools) && D.colab_pools.length) return D.colab_pools;
  const mc = D.my_colab || (ACC.me || ME)?.colab;
  const allHosts = /** @type {any[]} */ (D.hosts || []);
  const ephHosts = allHosts.filter(h => isEphemeralHost(h) && (h.kind === "colab" || h.colab_pool || !h.kind));
  if (!mc && !ephHosts.length) return [];
  const owner = String(ME?.name || "me");
  const pid = `colab:${owner}`;
  return [{
    pool_id: pid,
    _legacy_fallback: true,
    owner,
    label: t("colab.default_pool_label", {owner}),
    members: [owner],
    shared: false,
    is_owner: true,
    member_weights: {[owner]: 1},
    member_cu_7d: {[owner]: 0},
    max_concurrent: Math.max(1, ephHosts.filter(h => h.worker_up).length || 1),
    effective_cap: Math.max(1, ephHosts.filter(h => h.worker_up).length || 1),
    detected_cap: null,
    detected_cap_at: null,
    next_probe_at: null,
    gpu_order: [],
    high_mem: false,
    default_timeout_min: 360,
    default_max_cu: null,
    idle_release_s: COLAB_POOL_DEFAULTS.idle_release_s,
    require_drive_sync: false,
    queues_count: 0,
    job_counts: {queued: 0, running: ephHosts.reduce((a, h) => a + jobsOf(h).length, 0), stopping: 0, done: 0, failed: 0, verify: 0},
    active_leases: ephHosts.filter(h => h.worker_up).length,
    drive_summary: {},
    drive: mc?.drive || null,
    cu_summary: {total_cu: 0, by_user: {}, rows: []},
    balance: mc?.balance ?? null,
    rate: mc?.rate ?? null,
    active: mc?.active ?? ephHosts.filter(h => h.worker_up).length,
    updated: mc?.updated ?? null,
    sync_stale: mc?.sync_stale ?? null,
    expire_at: mc?.expire_at ?? null,
    next_lot: mc?.next_lot ?? null,
    pre_open: mc?.pre_open ?? null,
    lots: mc?.lots || [],
    subscription: mc?.subscription || null,
    provider_online: false,
    provider_info: null,
    warm_cards_count: 0,
    warm_cards: [],
    manual_sessions: [],
    adoptable_sessions_count: 0,
    adoptable_sessions: [],
    grab_summary: {waiting: 0, submitting: 0, paused: 0, attention: 0},
    grab_attention: null,
    waiting: [],
    waiting_total: 0,
    member_stats: [{user: owner, role: "owner", cu_total: 0, running: ephHosts.filter(h => h.worker_up).length, queued: 0}],
  }];
}
/** 聚合侧边栏 Colab 入口红点数（本人待接受邀请，及本人管理池的抢卡异常、供给高优故障、余额过低、到期提醒与 24h 内将耗尽）。 */
function colabNavAlerts() {
  const pools = colabPoolsList();
  const now = D.generated || Date.now() / 1000;
  let bad = colabInvitationCount();
  for (const p of pools) {
    if (!p?.is_owner) continue;
    const grabAtt = !!(p.grab_attention && !p.grab_attention.paused_only);
    if (grabAtt) bad += Math.max(1, Number(p.grab_attention.count) || 1);
    const sm = colabSupplyMeta(p, now);
    if (sm.attention && !(sm.kind === "lease_frozen" && grabAtt && p.grab_attention.frozen)) {
      bad += 1;
    }
    const bal = typeof p.balance === "number" && Number.isFinite(p.balance) ? p.balance : null;
    const stale = colabSyncStale({updated: p.updated, sync_stale: p.sync_stale, rate: p.rate, active: p.active});
    const rate = !stale && typeof p.rate === "number" && Number.isFinite(p.rate) && p.rate > 0 ? p.rate : null;
    if (bal !== null && (bal < 10 || (rate && (bal / rate) < 24))) bad += 1;
    const exp = colabExpireFor({expire_at: p.expire_at, effective_expire_at: p.effective_expire_at, lots: p.lots, next_lot: p.next_lot, pre_open: p.pre_open}, now);
    if (exp && (exp.level === "bad" || exp.level === "warn")) bad += 1;
  }
  return bad;
}
/** @param {any} p */
function colabIsShared(p) {
  return !!(p?.shared || (Array.isArray(p?.members) && p.members.length >= 2));
}
/**
 * 合并属于该 Colab 池的在线实例（同时覆盖 D.hosts 快照与尚未出现在 D.hosts 里的受管 warm_cards）。
 * @param {any} p
 * @param {Map<string, any>} hostsById
 */
function colabPoolLiveEntries(p, hostsById) {
  /** @type {Array<{host: any, wc: any, id: string}>} */
  const out = [];
  const seenHids = new Set();
  const seenSessions = new Set();
  const warmByHost = new Map();
  for (const wc of p.warm_cards || []) {
    if (wc?.host_id) warmByHost.set(wc.host_id, wc);
  }
  const warmMatchesHost = (wc, h) => {
    if (!wc || !h) return false;
    if (wc.instance_id && h.instance_id && String(wc.instance_id) !== String(h.instance_id)) return false;
    return true;
  };
  for (const h of /** @type {any[]} */ (D.hosts || [])) {
    if (!isEphemeralHost(h)) continue;
    const boundPool = h.colab_pool || h.personal_pool || "";
    const wcCand = warmByHost.get(h.id) || null;
    const wc = warmMatchesHost(wcCand, h) ? wcCand : null;
    const matchPool = boundPool === p.pool_id || !!wc || (!!p._legacy_fallback && !boundPool && (h.kind === "colab" || !h.kind));
    if (!matchPool || seenHids.has(h.id)) continue;
    seenHids.add(h.id);
    if (wc?.session_name) seenSessions.add(wc.session_name);
    out.push({host: h, wc, id: h.id});
  }
  for (const wc of p.warm_cards || []) {
    const hid = wc?.host_id || "";
    const sname = wc?.session_name || "";
    if (hid && seenHids.has(hid)) continue;
    if (sname && seenSessions.has(sname)) continue;
    const hCand = hid ? (hostsById.get(hid) || null) : null;
    const h = warmMatchesHost(wc, hCand) ? hCand : null;
    if (hid) seenHids.add(hid);
    if (sname) seenSessions.add(sname);
    out.push({host: h, wc, id: hid || sname || "colab-card"});
  }
  // 受邀成员看不到池主私有项目的 D.hosts 时，展示池级脱敏手工在线实例摘要（不扩大跨项目权限）
  for (const mo of p.manual_online || []) {
    const hid = String(mo?.host_id || "").trim();
    if (!hid || seenHids.has(hid)) continue;
    seenHids.add(hid);
    out.push({
      host: {
        id: hid,
        label: mo.label || hid,
        ephemeral: true,
        kind: "colab",
        personal_pool: p.pool_id,
        accel: mo.accel,
        spec: mo.spec,
        cu_rate: mo.cu_rate,
        instance_id: mo.instance_id,
        started_at: mo.started_at,
        worker_up: true,
        status: null,
        metrics: mo.metrics ?? null,
      },
      wc: null,
      id: hid,
    });
  }
  return out;
}
/**
 * 唯一手工会话列表解析入口：严格优先消费 manual_sessions，仅当缺省或非数组时回退 adoptable_sessions（两者绝不相加）。
 * @param {any} src
 * @returns {Array<{source: "cli" | "web", name: string, session_name: string, endpoint: string, endpoint_short: string, adoptable: boolean, hasIdent: boolean, accel: string, high_mem: boolean, status: string, host_id: string, instance_id: string, queue_match: boolean | null, queue_targets_text: string, stoppable: boolean, stop_pending: boolean}>}
 */
function colabManualSessions(src) {
  const raw = Array.isArray(src?.manual_sessions)
    ? src.manual_sessions
    : (Array.isArray(src?.adoptable_sessions) ? src.adoptable_sessions : []);
  return raw
    .filter(s => s && typeof s === "object")
    .map(s => {
      /** @type {"cli" | "web"} */
      const source = s.source === "web" ? "web" : "cli";
      const endpoint = typeof s.endpoint === "string" ? s.endpoint.trim() : "";
      const endpoint_short = typeof s.endpoint_short === "string" ? s.endpoint_short.trim() : "";
      const rawName = typeof s.name === "string" ? s.name.trim() : "";
      const rawSession = typeof s.session_name === "string" ? s.session_name.trim() : "";
      const session_name = source === "web" ? "" : (rawSession || rawName);
      const name = source === "web" ? "" : (rawName || rawSession);
      const hasIdent = source === "web" ? !!endpoint : !!session_name;
      const adoptable = s.adoptable === true;
      const queue_match = s.queue_match === true ? true : (s.queue_match === false ? false : null);
      return {
        source,
        name,
        session_name,
        endpoint,
        endpoint_short,
        adoptable,
        hasIdent,
        accel: typeof s.accel === "string" ? s.accel.trim() : "",
        high_mem: !!s.high_mem,
        status: typeof s.status === "string" ? s.status.trim() : "",
        host_id: typeof s.host_id === "string" ? s.host_id.trim() : "",
        instance_id: typeof s.instance_id === "string" ? s.instance_id.trim() : "",
        queue_match,
        queue_targets_text: typeof s.queue_targets_text === "string" ? s.queue_targets_text.trim() : "",
        actions: s.actions,
        stop_pending: s.stop_pending === true,
      };
    });
}
/** 与后端 labmon/colab_pool/model.py 对齐的 Colab 池默认策略常量。 */
const COLAB_POOL_DEFAULTS = {
  pack_policy: "pool",
  max_concurrent: 5,
  default_timeout_min: 360,
  idle_release_s: 3600,
};
/**
 * 判定 Colab 池本机供给端是否当前在线或曾成功接通过（唯一实现）：
 * 仅认真实在线、历史心跳、已上报 guard_version 或云盘体检时间戳，
 * 不将「仅签发令牌（configured=true）但从未上线」误判为已接通。
 * @param {any} p
 */
function colabProviderEverConnected(p) {
  if (!p || typeof p !== "object") return false;
  const pi = p.provider_info || p.provider || null;
  if (p.provider_online === true || pi?.online === true) return true;
  if (pi && typeof pi.last_seen === "number" && Number.isFinite(pi.last_seen) && pi.last_seen > 0) return true;
  if (pi && typeof pi.guard_version === "number" && Number.isFinite(pi.guard_version)) return true;
  if (Number(pi?.drive_checked_at || 0) > 0) return true;
  if (pi) return false;
  return Number(p.drive_checked_at || 0) > 0;
}
/**
 * 判定 Colab 池是否属于「已激活/可用算力」（唯一实现，供首页首屏联动与 #/colab 空壳分流共用）：
 * 区分后端为新账号默认预建的未激活空壳个人池，与真实可用/已配置/已加入的共享池。
 * @param {any} p
 */
function colabPoolIsUsable(p) {
  if (!p) return false;
  if (!p.is_owner) return true;
  const pi = p.provider_info || null;
  const jc = p.job_counts || {};
  const hasJobs = Number(jc.queued || 0) > 0
    || Number(jc.running || 0) > 0
    || Number(jc.stopping || 0) > 0
    || Number(jc.done || 0) > 0
    || Number(jc.failed || 0) > 0
    || Number(jc.verify || 0) > 0
    || Number(p.waiting_total || 0) > 0
    || (Array.isArray(p.waiting) && p.waiting.length > 0);
  const dr = p.drive || null;
  const ds = p.drive_summary || null;
  const hasDriveData = !!(
    (dr && (dr.total_gb != null || dr.used_gb != null || dr.trash_gb != null || dr.free_gb != null || dr.updated_at != null))
    || (ds && (ds.at != null || Number(ds.shared || 0) > 0 || Number(ds.trash || 0) > 0 || (ds.by_user && Object.keys(ds.by_user).length > 0)))
    || p.drive_share_ready === true
    || p.drive_sync_ready === true
  );
  const hasCuOrSub = p.balance != null
    || Number(p.cu_summary?.total_cu || 0) > 0
    || !!p.subscription
    || !!p.expire_at
    || (Array.isArray(p.lots) && p.lots.length > 0);
  const defaultLabels = p.owner
    ? [
        t("colab.default_pool_label", {owner: p.owner}, {lang: "zh-CN"}),
        t("colab.default_pool_label", {owner: p.owner}, {lang: "en"}),
        `${p.owner}'s Colab pool`,
      ]
    : [];
  const cleanLabel = String(p.label || "").trim();
  const hasManualCfg = p.has_custom_config === true
    || (p.pack_policy && p.pack_policy !== COLAB_POOL_DEFAULTS.pack_policy)
    || (typeof p.max_concurrent === "number" && p.max_concurrent !== COLAB_POOL_DEFAULTS.max_concurrent)
    || (typeof p.default_timeout_min === "number" && p.default_timeout_min !== COLAB_POOL_DEFAULTS.default_timeout_min)
    || (typeof p.idle_release_s === "number" && p.idle_release_s !== COLAB_POOL_DEFAULTS.idle_release_s)
    || p.default_max_cu != null || p.min_balance_cu > 0 || p.member_cu_limit > 0
    || colabHasFallback(p)
    || typeof p.require_drive_sync === "boolean"
    || !!(defaultLabels.length && cleanLabel && !defaultLabels.includes(cleanLabel));
  const hasGrabOrAlerts = !!(
    p.grab_progress?.active
    || p.grab_attention
    || p.lease_frozen
    || p.provider_frozen
    || Number(p.rescue_count || 0) > 0
    || Number(p.managed_unconfirmed || 0) > 0
  );
  const hasInvites = Number(p.pending_invites_count || 0) > 0 || Number(p.revocations_count || 0) > 0;
  return !!(
    colabProviderEverConnected(p)
    || pi?.configured
    || Number(p.active_leases || 0) > 0
    || Number(p.warm_cards_count || 0) > 0
    || (Array.isArray(p.manual_online) && p.manual_online.length > 0)
    || colabManualSessions(p).length > 0
    || hasJobs
    || hasDriveData
    || hasCuOrSub
    || hasManualCfg
    || hasGrabOrAlerts
    || hasInvites
    || colabIsShared(p)
  );
}
/**
 * 判定 Colab 池是否为后端为当前用户预建、尚未激活的个人空壳池（唯一实现，供 #/colab 零池分流与多池空壳屏蔽共用）。
 * 复用 colabPoolIsUsable，并附加 liveEntries 兜底确保有活跃会话时不误判。
 * @param {any} p
 * @param {Array<{host: any, wc: any, id: string}>} [liveEntries]
 */
function colabIsUnactivatedShell(p, liveEntries = []) {
  if (!p || !p.is_owner) return false;
  if (Array.isArray(liveEntries) && liveEntries.length > 0) return false;
  return !colabPoolIsUsable(p);
}
// 顶栏计数与池卡共用同一份已激活池列表，按池主身份分组。
function colabPageModel() {
  /** @type {Map<string, any>} */
  const hostsById = new Map();
  for (const h of D.hosts || []) hostsById.set(h.id, h);
  const realPools = [];
  let shellPool = null;
  for (const p of colabPoolsList()) {
    if (colabIsUnactivatedShell(p, colabPoolLiveEntries(p, hostsById))) shellPool = p;
    else realPools.push(p);
  }
  return {hostsById, realPools, shellPool, mine: realPools.filter(p => p.is_owner), sharedByOthers: realPools.filter(p => !p.is_owner)};
}
// /host 返回生效值。只有没有显式档位、也没有旧池回退时，默认 T4 才表示未限定。
function colabHasFallback(pool) {
  return !!(pool?.gpu_order?.length || pool?.high_mem);
}
