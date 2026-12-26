const LANOFF = () => D.lan?.ok === false;          // 本机不在内网（看板连不上平台与任何一台服务器）
const isAdminView = () => !LIVE || !!ME?.admin;    // 当前视角是否为管理员（离线静态快照按管理员视角展示）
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
  if (dg?.on) return {kind: "gate", level: "bad", dg, msg: t("common.core_wd_gate", {host: h.label, why: dg.why || t("common.core_wd_gate_def")})};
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
  const blk = autoOn ? (autoRenewBlockText(target) || (alt && alt.id !== target.id ? autoRenewBlockText(alt) : "")) : "";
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
    : (blk || tryFail?.msg || "");

  return {
    srv: s, host, target, leaseEnd, soon, expired, sk, autoOn, autoQuiet,
    needKa, isBorrowed, grabBlock, blk, tryFail, sessFail, op, opErr,
    kind, badge, note,
  };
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
  const m = h.status?.info?.mem;
  if (m && m.limit && m.anon / m.limit >= 0.9) add("user", t(h.status?.gate?.on ? "common.core_al_mem_gate" : "common.core_al_mem", {host: h.label, anon: g1(m.anon), limit: g1(m.limit)}));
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
 * 候选已正常加载（ready）时查无此人的显式成员才标 unknown，且不进权重条与预计卡数；全员开放时不再列查无此人的旧成员。
 * @param {{users?: any[], admins?: any[], members?: Iterable<string>, allMembers?: boolean, weights?: Record<string, number>, weightAdmins?: Set<string> | null, ready?: boolean}} [o]
 */
function memberModel({users = [], admins = [], members = [], allMembers = false, weights = {}, weightAdmins = null, ready = true} = {}) {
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
    else if (admBy.has(low)) add(low, admBy.get(low), true);
    else if (!ready) add(low, {name: nm}, false);
  }
  for (const [low, a] of admBy) if (weightAdmins?.has(low) || custom(low)) add(low, a, true);
  const totW = wRows.reduce((acc, r) => acc + r.weight, 0);
  wRows.forEach((r, i) => { r.idx = i; r.pct = totW > 0 ? +(100 * r.weight / totW).toFixed(1) : 0; });
  const adminsLeft = [...admBy].filter(([low]) => !seen.has(low)).map(([low, a]) => item(a, low));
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
// 人的头像：有自定义头像用图片，否则缩写 + 全站统一人员配色（复用 knownPersonColor，离线旧快照经防碰撞兜底消解；没有的用主色）；extra 是角上的状态点
const pfav = (n, extra = "", cls = "fav") => {
  const c = knownPersonColor(n), av = avatarInner(n, extra, "person");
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
    const pPend = ps.reduce((a, p) => a + (p.queue?.backlog || 0), 0), pFree = ps.reduce((a, p) => a + (p.free_gpus || 0), 0), pGpus = ps.reduce((a, p) => a + (p.gpus || 0), 0);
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
  const pushMissing = !!(LIVE && ME && ME.account && isPushConfigured((typeof ACC !== "undefined" && ACC.me) || ME) === false);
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
// 按算力池把主机分组（总览主机表、侧边栏主机区与总览时间线池筛选共用）：保持首次出现顺序；未入池主机归入「其他主机」
function groupHostsByPool(hosts) {
  const by = new Map(), out = [];
  for (const h of hosts) {
    const k = h.pool_id ? "p:" + h.pool_id : "";
    let g = by.get(k);
    if (!g) {
      g = {key: k, id: h.pool_id || "", label: h.pool_id ? (h.pool_label || h.pool_id) : t("common.core_other_hosts"), pool: !!h.pool_id, hosts: []};
      by.set(k, g); out.push(g);
    }
    g.hosts.push(h);
  }
  return out;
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
    extra = typeof diskTabsHtml === "function" ? diskTabsHtml(r) : "";
  } else if (r.kind === "people") {
    title = t("common.nav_people");
  } else if (r.kind === "log") {
    title = t("common.nav_log"); extra = LIVE ? logTabs(r.f) : "";
  } else if (r.kind === "p") {
    const p = D.projects.find(x => x.id === r.id);
    const meta = !p ? D.proj_meta?.[r.id] : null;
    const op = otherProjOf(r.id);
    title = p?.title || meta?.title || op?.title || r.id;
  } else if (r.kind === "me") {
    TOP_TITLE = t("common.nav_account");
    return annHtml + `<div class="account-content account-top"><h1>${esc(TOP_TITLE)}</h1>${LIVE && ME?.account ? meTabs(r.tab) : ""}
      ${off ? `<div class="account-feedback" role="status">${offBadge(off)}</div>` : ""}</div>`;
  }
  TOP_TITLE = title;
  const upd = `<span class="sm mut nw" style="${stale ? "color:var(--bad);font-weight:600" : ""}" ${tip(t("common.core_upd_tip", {ts: ts(gen)}))}><span class="dsk">${tsMD(gen)} </span>${tsHM(gen)}<span class="dsk">${esc(t("common.core_upd_lbl"))}</span>${stale ? esc(t("common.core_upd_stale", {m: Math.round(age / 60)})) : ""}</span>`;
  if (r.kind === "p") {
    const p = D.projects.find(x => x.id === r.id);
    const meta = !p ? D.proj_meta?.[r.id] : null;
    const op = otherProjOf(r.id);
    const isOtherProj = (!p && !!(meta || op)) || isReadonlyProject(p);
    const writable = canWrite(r.id), busy = BUSY || fs?.busy;
    const ownerLbl = p?.owner || meta?.person || op?.owner || "";
    const pCrumbs = isOtherProj ? [{label: t("common.nav_home"), href: "#/"}, {label: t("common.nav_pool"), href: "#/pool"}] : [{label: t("common.nav_home"), href: "#/"}];
    const otherBadge = isOtherProj
      ? `<span class="badge b-mute proj-other-tag" ${tip(t("common.core_other_proj_tip"))}>${esc(ownerLbl ? t("common.core_other_proj_ro_banner", {name: ownerLbl}) : t("common.core_other_proj_ro_unnamed"))}</span>`
      : "";
    return annHtml + `<div class="project-title">${crumbHtml(pCrumbs)}${projectColorDot(D.colors?.[r.id] || color(r.id))}<h1 ${tip(title)}>${esc(title)}</h1>${otherBadge}</div>
      ${upd}
      <div class="project-actions">${writable ? `<button class="btn" data-now ${busy ? "disabled" : ""} ${tip(t("common.core_collect_tip"))} aria-label="${esc(t("common.core_collect_now"))}">${icon("renew")}<span class="dsk">${esc(t("common.core_collect_now"))}</span></button>` : ""}
        ${LIVE && (!isOtherProj || !!ME?.admin) ? `<button class="btn" data-drw="${esc(DH.proj(r.id))}" aria-label="${esc(t("common.core_manage"))}" ${tip(t("common.core_manage_tip"))}>${icon("gear")}<span class="dsk">${esc(t("common.core_manage"))}</span></button>` : ""}</div>
      <div class="project-feedback" role="status">${offBadge(off) || (busy ? `<span class="sm mut">${esc(t("common.core_collect_ing"))}</span>` : "")}</div>`;
  }
  return annHtml + `${crumbHtml(crumbs)}<h1>${esc(title)}</h1>${extra}<span class="sp"></span>
    ${offBadge(off)}
    ${upd}
    ${rightAct}
    ${canWrite() ? collectButton(BUSY) : ""}
    `;
}
