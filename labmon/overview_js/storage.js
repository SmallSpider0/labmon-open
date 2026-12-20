// 存储。共享盘（组里各服务器挂的同一块盘，数据是 D.disk）：容量条（我们各项目、公共目录、我们的其他目录、别人、剩余）＋近 7 天剩余量；
// 按人的明细在组内服务器的「共享盘」。本地盘（续租、关机、换人清空）：开机以来写的构成（各项目缓存、单格临时、labmon 之外按目录，lwBar）＋ needs= 声明的本地依赖。
const COMMON = new Set(["envs", "datasets", "weights", "archive", "labmon"]);
function sharedParts() {
  const K = D.disk;
  if (!K?.df) return null;
  const dk = {total: K.df.total / GIB, free: K.df.free / GIB, warn_gb: K.warn_gb, eta_days: K.eta, path: K.root};
  const rows = ((K.ours || {}).dirs || []).map(r => ({d: r.u, name: r.name, gb: r.b / GIB, p: r.p}));
  const byP = {};
  rows.filter(r => r.p).forEach(r => (byP[r.p] ||= []).push(r));
  const common = rows.filter(r => !r.p && COMMON.has(r.name)), rest = rows.filter(r => !r.p && !COMMON.has(r.name)).sort((a, b) => b.gb - a.gb);
  const sum = rs => rs.reduce((a, r) => a + r.gb, 0), ours = sum(rows), used = dk.total - dk.free;
  return {dk, byP, common, rest, ours, used, others: rows.length && !K.pending ? Math.max(0, used - ours) : null, sum, pending: K.pending};
}
const dirList = rs => rs.slice(0, 6).map(r => `${r.name} ${g1(r.gb)} GiB`).join("\n") + (rs.length > 6 ? `\n… 共 ${rs.length} 个目录` : "");
function sharedBar(x, thin) {
  const P = gb => 100 * gb / x.dk.total;
  const segs = Object.entries(x.byP).map(([p, rs]) => seg(P(x.sum(rs)), color(p), `${p}：${g1(x.sum(rs))} GiB\n${dirList(rs)}`, thin ? "" : p));
  if (x.common.length) segs.push(seg(P(x.sum(x.common)), "var(--faint)", `公共目录 ${g1(x.sum(x.common))} GiB\n${dirList(x.common)}`, thin ? "" : "公共"));
  if (x.rest.length) segs.push(seg(P(x.sum(x.rest)), "var(--muted)", `我们的其他目录 ${g1(x.sum(x.rest))} GiB（没登记队列的项目、旧目录）\n${dirList(x.rest)}`, thin ? "" : "其他目录"));
  const oc = "color-mix(in srgb, var(--muted) 45%, var(--soft))";          // 别人的用量淡一些，突出我们自己的
  segs.push(x.others == null ? seg(P(Math.max(0, x.used - x.ours)), oc, `其余已用 ${g1(Math.max(0, x.used - x.ours))} GiB（${x.pending ? `还有 ${x.pending} 个目录没统计完，` : ""}暂不区分我们的与别人的）`, "", "hatch")
    : seg(P(x.others), oc, `其他人的 ${g1(x.others)} GiB（总已用 − 我们目录下的）；按人看在「共享盘」页`, thin ? "" : "其他人", "hatch"));
  const marks = x.dk.warn_gb ? `<b style="left:${100 - P(x.dk.warn_gb)}%" ${tip(`剩余低于 ${x.dk.warn_gb} GiB 告警`)}></b>` : "";
  return segBar(segs, {cls: `bar ${thin ? "thin" : "big"}`, style: "flex:1", marks});
}
const G = b => b == null ? "—" : b >= GIB ? g1(b / GIB) + " GiB" : Math.round(b / 2 ** 20) + " MiB";

/* ---------- 共享盘（组内服务器 · 共享盘、人员卡与抽屉）：D.disk 是按人汇总好的；各人的颜色记在看板里，不随排名变 ---------- */
// HTTP 轻量化视图下（D.disk.detail_omitted: true，#528）owners[].units 与 30 天 hist 经 api/disk/detail.json 按需拉取并按 D.generated 缓存刷新
let DISK_DET = {d: null, gen: null, busy: false, err: null, errGen: null, req: 0, domain: ""};
let STG_DOMAIN = "";
let STG_CAT = "all";
let STG_PUB_Q = "";
let STG_TM_MODE = "owner";
let STG_TM_VIEW = "map";
let STG_TM_PATH = [];
let STG_TM_HI = "";
let STG_TREE = {key: "", gen: null, data: null, busy: false, err: null, errGen: null, req: 0};
let STG_PUB = {key: "", gen: null, data: null, busy: false, err: null, errGen: null, req: 0};
let STG_CLEAN_MSG = null, STG_CLEAN_ERR = null, STG_CLEAN_T = 0;
let STG_CLEAN_DRAFT = null;
let STG_PUB_CACHE = new Map();
let STG_TREE_CACHE = new Map();
let STG_DET_CACHE = new Map();
const STG_PUB_CAT_LABELS = {all: "全部", datasets: "数据集", weights: "模型权重", envs: "公共环境"};
const STG_CLEAN_DAYS = [7, 14, 21, 30];
const STG_COVERAGE_NOTE = "仅统计近 90 天已登记任务的显式引用，不含代码硬编码与 SSH 直接读取。冷数据仅表示 90 天未改。";
const STG_COOP_NOTE = "协作读写、直接新建不覆写";
const STG_LEGACY_DOMAIN = "@shared";
const STG_PAGE_LIMIT = 100;
function diskDefaultDomainId(K = D.disk) {
  return K?.domain_id || STG_LEGACY_DOMAIN;
}
function diskDomains(K = D.disk) {
  const raw = Array.isArray(K?.domains) ? K.domains : [];
  const seen = new Set(), out = [];
  for (const dm of raw) {
    const id = String(dm?.domain_id || "");
    if (!id || seen.has(id)) continue;
    seen.add(id);
    out.push(dm);
  }
  if (!out.length && (K?.df || K?.error || (Array.isArray(K?.owners) && K.owners.length))) {
    out.push({domain_id: diskDefaultDomainId(K), kind: "shared", df: K?.df || null, at: K?.at ?? null, pending: K?.pending || 0});
  }
  return out;
}
function diskActiveDomain(K = D.disk) {
  const list = diskDomains(K);
  if (!list.length) return null;
  if (STG_DOMAIN) {
    const hit = list.find(d => d.domain_id === STG_DOMAIN);
    if (hit) return hit;
  }
  const defId = K?.domain_id || "";
  return (defId && list.find(d => d.domain_id === defId)) || list[0];
}
function diskActiveDomainId(K = D.disk) {
  return diskActiveDomain(K)?.domain_id || STG_LEGACY_DOMAIN;
}
function diskDomainLabel(dm) {
  const id = typeof dm === "string" ? dm : String(dm?.domain_id || "");
  if (id === STG_LEGACY_DOMAIN) return "默认共享盘";
  if (id.startsWith("local:")) {
    const hid = id.slice(6);
    const h = (D.hosts || []).find(x => x.id === hid);
    return `独立机 · ${h ? hostShort(h) : hid}`;
  }
  return dm?.label || id;
}
function diskDomainSwitcherHtml(K = D.disk) {
  const list = diskDomains(K);
  if (list.length <= 1) return "";
  const curId = diskActiveDomainId(K);
  if (list.length <= 5) {
    const btns = list.map(dm => {
      const id = dm.domain_id, on = id === curId;
      return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-stg-domain="${esc(id)}">${esc(diskDomainLabel(dm))}</button>`;
    }).join("");
    return `<div class="stg-dom-bar"><span class="sm mut">存储域</span><div class="seg" role="radiogroup" aria-label="选择存储域">${btns}</div></div>`;
  }
  const fmKey = "stg:domain";
  const opts = list.map(dm => ({value: dm.domain_id, label: diskDomainLabel(dm)}));
  return `<div class="stg-dom-bar"><span class="sm mut">存储域</span>${filterMenu({
    key: fmKey,
    value: curId,
    active: false,
    allLabel: diskDomainLabel(diskActiveDomain(K)),
    options: opts,
    open: popIs("menu:fm:" + fmKey, ""),
    ariaLabel: "选择存储域",
    cls: "fm-sm",
  })}</div>`;
}
function diskSelectDomain(nextId) {
  if (!nextId || nextId === STG_DOMAIN) return;
  STG_DOMAIN = String(nextId);
  STG_TM_PATH = [];
  STG_TM_HI = "";
  STG_CAT = "all";
  STG_PUB_Q = "";
  STG_CLEAN_DRAFT = null;
  const cachedDet = STG_DET_CACHE.get(STG_DOMAIN);
  if (cachedDet) DISK_DET = {...cachedDet};
  else DISK_DET = {d: null, gen: null, busy: false, err: null, errGen: null, req: DISK_DET.req, domain: STG_DOMAIN};
  const cachedTree = STG_TREE_CACHE.get(`${STG_DOMAIN}:`);
  STG_TREE = cachedTree ? {...cachedTree} : {key: "", gen: null, data: null, busy: false, err: null, errGen: null, req: STG_TREE.req};
  const cachedPub = STG_PUB_CACHE.get(STG_DOMAIN);
  STG_PUB = cachedPub ? {...cachedPub} : {key: "", gen: null, data: null, busy: false, err: null, errGen: null, req: STG_PUB.req};
  if (LIVE) {
    ensureDiskDetail(STG_DOMAIN);
    ensureDiskTree(STG_DOMAIN, "");
    ensureDiskPublic(STG_DOMAIN);
  }
}
function diskDetailVisible() {
  const r = route();
  return r.kind === "disk" || r.kind === "host" || r.drw?.k === "disk" || r.drw?.k === "person";
}
function diskDetailData(domId = "") {
  const K = D.disk;
  if (!K) return null;
  const defId = diskDefaultDomainId(K);
  const want = domId || diskActiveDomainId(K);
  const cached = STG_DET_CACHE.get(want);
  if (cached?.d && (cached.gen === D.generated || diskDetailVisible())) return cached.d;
  if (want === defId) {
    if (!K.detail_omitted) return K;
    if (DISK_DET.d && (DISK_DET.domain === want || !DISK_DET.domain) && (DISK_DET.gen === D.generated || diskDetailVisible())) return DISK_DET.d;
    return K;
  }
  return null;
}
function ensureDiskDetail(domId = "") {
  const K = D.disk;
  if (!LIVE || !K) return;
  const want = domId || diskActiveDomainId(K);
  const dom = diskDomains(K).find(x => x.domain_id === want);
  if (dom?.kind === "local") return;
  const defId = diskDefaultDomainId(K);
  if (want === defId && !K.detail_omitted) return;
  const gen = D.generated;
  const cur = STG_DET_CACHE.get(want) || (want === defId ? DISK_DET : null);
  if (cur && (cur.busy || cur.gen === gen || (cur.err && cur.errGen === gen))) return;
  setTimeout(() => loadDiskDetail(want));
}
async function loadDiskDetail(domId = "") {
  const K = D.disk, gen = D.generated;
  if (!LIVE || !K) return;
  const want = domId || diskActiveDomainId(K);
  const defId = diskDefaultDomainId(K);
  const key = want === defId ? "disk:detail" : `disk:detail:${want}`;
  const prevRec = STG_DET_CACHE.get(want) || {d: null, gen: null, busy: false, err: null, errGen: null, req: 0, domain: want};
  if (prevRec.busy || prevRec.gen === gen || (prevRec.err && prevRec.errGen === gen)) return;
  if (!prevRec.d) etagClear(key);
  const seq = ++DISK_DET.req;
  const prev = prevRec.d, hadErr = !!prevRec.err;
  const rec = {d: prev, gen: prevRec.gen, busy: true, err: null, errGen: null, req: seq, domain: want};
  STG_DET_CACHE.set(want, rec);
  if (want === diskActiveDomainId(K)) DISK_DET = rec;
  let changed = false;
  try {
    const qs = want && want !== defId ? `?domain=${encodeURIComponent(want)}` : "";
    const res = await etagFetch(`api/disk/detail.json${qs}`, key, {retry: true});
    if (seq !== STG_DET_CACHE.get(want)?.req) return;
    if (res.notModified) {
      rec.gen = gen; rec.err = null; rec.errGen = null;
      changed = !prev || hadErr;
    } else {
      rec.d = res.body?.disk || null;
      rec.gen = gen; rec.err = null; rec.errGen = null;
      changed = true;
    }
  } catch (e) {
    if (seq !== STG_DET_CACHE.get(want)?.req) return;
    rec.err = e.message || String(e);
    rec.errGen = gen;
    changed = !prev;
  } finally {
    if (seq === STG_DET_CACHE.get(want)?.req) rec.busy = false;
  }
  if (want === diskActiveDomainId(K)) DISK_DET = rec;
  if (changed && diskDetailVisible()) render(false);
}
function diskInvalidateLiveCaches(domId = "") {
  if (domId) {
    etagClear(`disk:detail:${domId}`);
    etagClear(`disk:pub:${domId}`);
    STG_DET_CACHE.delete(domId);
    STG_PUB_CACHE.delete(domId);
    for (const k of [...STG_TREE_CACHE.keys()]) {
      if (k.startsWith(domId + ":")) { STG_TREE_CACHE.delete(k); etagClear(`disk:tree:${k}`); }
    }
  } else {
    STG_DET_CACHE.clear();
    STG_PUB_CACHE.clear();
    STG_TREE_CACHE.clear();
  }
  etagClear("disk:detail");
  DISK_DET.gen = null;
  DISK_DET.errGen = null;
  STG_TREE.gen = null;
  STG_TREE.errGen = null;
  STG_PUB.gen = null;
  STG_PUB.errGen = null;
}
function diskMergeByKey(prev, next, keyFn) {
  const out = [];
  const seen = new Set();
  for (const x of [...(prev || []), ...(next || [])]) {
    const k = keyFn(x);
    if (!k || seen.has(k)) continue;
    seen.add(k);
    out.push(x);
  }
  return out;
}
function ensureDiskTree(domId = "", nodeId = "") {
  if (!LIVE || !D.disk) return;
  const dom = domId || diskActiveDomainId(D.disk);
  const cKey = `${dom}:${nodeId || ""}`;
  const gen = D.generated;
  const cur = STG_TREE_CACHE.get(cKey);
  if (cur && (cur.busy || cur.gen === gen || (cur.err && cur.errGen === gen))) return;
  setTimeout(() => loadDiskTree(dom, nodeId));
}
async function loadDiskTree(domId, nodeId = "", {append = false, force = false} = {}) {
  if (!LIVE || !D.disk) return;
  const gen = D.generated;
  const cKey = `${domId}:${nodeId || ""}`;
  const prevRec = STG_TREE_CACHE.get(cKey) || {key: cKey, gen: null, data: null, busy: false, err: null, errGen: null, req: 0};
  if (prevRec.busy) return;
  if (!append && !force && (prevRec.gen === gen || (prevRec.err && prevRec.errGen === gen))) return;
  const offset = append && Array.isArray(prevRec.data?.children) ? prevRec.data.children.length : 0;
  const seq = ++STG_TREE.req;
  const rec = {key: cKey, gen: prevRec.gen, data: prevRec.data, busy: true, err: null, errGen: null, req: seq};
  STG_TREE_CACHE.set(cKey, rec);
  const eKey = `disk:tree:${cKey}`;
  if (!rec.data || force) etagClear(eKey);
  let changed = false;
  try {
    const qs = new URLSearchParams({domain: domId, limit: String(STG_PAGE_LIMIT), offset: String(offset), sort: "size"});
    if (nodeId) qs.set("node_id", nodeId);
    let body = null;
    let notMod = false;
    if (append) {
      const r = await api(`api/disk/tree?${qs.toString()}`, {cache: "no-store"});
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      body = await r.json();
    } else {
      const res = await etagFetch(`api/disk/tree?${qs.toString()}`, eKey, {retry: false});
      notMod = !!res.notModified;
      body = res.body;
    }
    if (seq !== STG_TREE_CACHE.get(cKey)?.req) return;
    if (notMod) {
      rec.gen = gen; rec.err = null; rec.errGen = null;
    } else if (body && Array.isArray(body.children)) {
      if (append && rec.data && Array.isArray(rec.data.children)) {
        const merged = diskMergeByKey(rec.data.children, body.children, x => x?.node_id);
        rec.data = {
          ...body,
          node: body.node || rec.data.node,
          children: merged,
          total: body.total != null ? Number(body.total) : (rec.data.total ?? merged.length),
          offset: body.offset != null ? Number(body.offset) : offset,
          remaining_count: body.remaining_count != null ? Math.max(0, Number(body.remaining_count)) : Math.max(0, (body.total ?? merged.length) - merged.length),
        };
      } else {
        rec.data = {
          ...body,
          total: body.total != null ? Number(body.total) : body.children.length,
          offset: body.offset != null ? Number(body.offset) : 0,
          remaining_count: body.remaining_count != null ? Math.max(0, Number(body.remaining_count)) : 0,
        };
      }
      rec.gen = gen; rec.err = null; rec.errGen = null;
      changed = true;
    }
  } catch (e) {
    if (seq !== STG_TREE_CACHE.get(cKey)?.req) return;
    rec.err = e.message || String(e);
    rec.errGen = gen;
    changed = true;
  } finally {
    if (seq === STG_TREE_CACHE.get(cKey)?.req) rec.busy = false;
  }
  if (changed && diskDetailVisible()) render(false);
}
function ensureDiskPublic(domId = "") {
  if (!LIVE || !D.disk) return;
  const dom = domId || diskActiveDomainId(D.disk);
  const gen = D.generated;
  const cur = STG_PUB_CACHE.get(dom);
  if (cur && (cur.busy || cur.gen === gen || (cur.err && cur.errGen === gen))) return;
  setTimeout(() => loadDiskPublic(dom));
}
async function loadDiskPublic(domId, {append = false, force = false} = {}) {
  if (!LIVE || !D.disk) return;
  const gen = D.generated;
  const prevRec = STG_PUB_CACHE.get(domId) || {key: domId, gen: null, data: null, busy: false, err: null, errGen: null, req: 0};
  if (prevRec.busy) return;
  if (!append && !force && (prevRec.gen === gen || (prevRec.err && prevRec.errGen === gen))) return;
  const offset = append && Array.isArray(prevRec.data?.resources) ? prevRec.data.resources.length : 0;
  const seq = ++STG_PUB.req;
  const rec = {key: domId, gen: prevRec.gen, data: prevRec.data, busy: true, err: null, errGen: null, req: seq};
  STG_PUB_CACHE.set(domId, rec);
  const eKey = `disk:pub:${domId}`;
  if (!rec.data || force) etagClear(eKey);
  let changed = false;
  try {
    const qs = new URLSearchParams({domain: domId, limit: String(STG_PAGE_LIMIT), offset: String(offset), sort: "size"});
    let payload = null;
    let notMod = false;
    if (append) {
      const r = await api(`api/disk/public?${qs.toString()}`, {cache: "no-store"});
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const j = await r.json();
      payload = j?.data || j;
    } else {
      const res = await etagFetch(`api/disk/public?${qs.toString()}`, eKey, {retry: false});
      notMod = !!res.notModified;
      payload = res.body?.data || res.body;
    }
    if (seq !== STG_PUB_CACHE.get(domId)?.req) return;
    if (notMod) {
      rec.gen = gen; rec.err = null; rec.errGen = null;
    } else if (payload && Array.isArray(payload.resources)) {
      if (append && rec.data && Array.isArray(rec.data.resources)) {
        const merged = diskMergeByKey(rec.data.resources, payload.resources, x => x?.relative_path || x?.node_id);
        rec.data = {
          ...payload,
          resources: merged,
          total: payload.total != null ? Number(payload.total) : (rec.data.total ?? merged.length),
          offset: payload.offset != null ? Number(payload.offset) : offset,
          remaining_count: payload.remaining_count != null ? Math.max(0, Number(payload.remaining_count)) : Math.max(0, (payload.total ?? merged.length) - merged.length),
        };
      } else {
        rec.data = {
          ...payload,
          total: payload.total != null ? Number(payload.total) : payload.resources.length,
          offset: payload.offset != null ? Number(payload.offset) : 0,
          remaining_count: payload.remaining_count != null ? Math.max(0, Number(payload.remaining_count)) : 0,
        };
      }
      rec.gen = gen; rec.err = null; rec.errGen = null;
      changed = true;
    }
  } catch (e) {
    if (seq !== STG_PUB_CACHE.get(domId)?.req) return;
    rec.err = e.message || String(e);
    rec.errGen = gen;
    changed = true;
  } finally {
    if (seq === STG_PUB_CACHE.get(domId)?.req) rec.busy = false;
  }
  if (changed && diskDetailVisible()) render(false);
}
const DKC = n => n === "公共" ? "var(--pub)" : knownPersonColor(n) || "var(--muted)";
const diskDirName = d => d === "." ? "根目录文件" : d + "/";
const diskPubDirsText = (dirs, max = 4) => {
  const xs = (dirs || []).map(diskDirName);
  if (!xs.length) return "";
  return xs.length > max ? `${xs.slice(0, max).join("、")} 等 ${xs.length} 项` : xs.join("、");
};
const diskOf = (n, K = diskDetailData()) => (K?.owners || []).find(o => o.name === n);
const diskSelfOwners = K => {
  const os = Array.isArray(K?.owners) ? K.owners : [];
  return {
    me: os.find(o => o && !o.public) || null,
    pub: os.find(o => o && o.public) || null,
  };
};
const ago = t => t ? dur(D.generated - t) + "前" : "—";
// 共享盘增长的关注档（#108，按人表、人员卡、抽屉里的各目录共用）：照近 24 小时与近 7 天里快的那个速度，多少天占满剩余；
// HEAT_HI 天内或这人的暴涨告警在（burst:）记「暴涨」，HEAT_MID 天内且每天至少涨 1 GiB 记「在涨」，其余不标。配色用 --heat，不借告警红
const HEAT_HI = 7, HEAT_MID = 30;
function diskHeat(x, burst = false, K = diskDetailData()) {
  const free = K?.df?.free, d7 = (x.d7 || 0) / 7, r = Math.max(x.d24 || 0, d7), days = free > 0 && r > 0 ? free / r : null;
  const lv = burst || (days != null && days < HEAT_HI) ? "hi" : days != null && days < HEAT_MID && r >= GIB ? "mid" : null;
  if (!lv) return null;
  const why = [`近 24 小时 ${dGB(x.d24)} GiB，近 7 天 ${dGB(x.d7)} GiB`,
    days != null ? `照${r > (x.d24 || 0) ? "近 7 天" : "近 24 小时"}的速度（每天 ${g1(r / GIB)} GiB）约 ${days < 1 ? "不到 1" : Math.round(days)} 天占满剩余的 ${GB(free)} GiB` : "",
    burst ? "已触发暴涨告警" : "", `${HEAT_HI} 天内会占满或有暴涨告警记「暴涨」，${HEAT_MID} 天内记「在涨」`].filter(Boolean).join("\n");
  return {lv, txt: lv === "hi" ? "暴涨" : "在涨", why};
}
const heatTag = h => h ? ` <span class="heat ${h.lv}" ${tip(h.why)}>${h.ic ?? (h.lv === "hi" ? "⇈" : "↑")}${h.txt}</span>` : "";
const heatNum = (h, v) => `<span class="${h ? "heat-n " + h.lv : ""}">${v}</span>`;
const burstOf = (n, K = diskDetailData()) => (K?.alerts || []).some(a => a.key === "burst:" + n);

/* ---------- 本地盘开机以来的新写入（#149）：L 是 fleet.local_writes 算好的（GiB；自用与借来的主机 h.lw，组内服务器与组内页的自用主机 x.lw）。
   续租、关机、换人会清空它。画法与共享盘同一套：分段条 seg、斜纹是 labmon 之外的，关注档用 heatTag / heatNum 与 --heat ---------- */
const lwOut = L => (L?.user || 0) + (L?.shm || 0);          // labmon 之外的新写入加容器私有的 /dev/shm：门槛（risk）与提醒说的都是它
const lwPath = p => p.endsWith("/.") ? (p.slice(0, -2) || "/") + "（本层）" : p;    // 一、二级目录本层的文件记成 <目录>/.
// 过门槛（risk）时的一句话（同 fleet.lw_text，口径相同）：写了多少、大头在哪、verb 会清空
function lwText(L, verb = "续租") {
  if (!L?.risk) return "";
  const top = (L.scan?.top || []).slice(0, 3).map(x => lwPath(x[0])).join("、");
  return `本地盘开机以来 labmon 之外写了 ${g1(lwOut(L))} GiB${top ? `（${top}）` : ""}，${verb}会清空，要留的先挪到共享盘`;
}
// 关注档：labmon 之外写的过门槛记 hi（组内卡片、主机页、抽屉的小标与数字）
const lwHeat = L => L?.risk ? {lv: "hi", ic: "", txt: `本地盘 ${g1(lwOut(L))} GiB`, why: lwText(L, "续租、关机、换人")} : null;
// labmon 之外的各段：扫出的目录一段一段（过门槛用 --heat，否则灰），其余几处、没分到目录的淡一些；P 把 GiB 换成条上的百分比；shm 带上 /dev/shm 一段
function lwSegs(L, P, shm = false) {
  const sc = L.scan, hot = L.risk ? "var(--heat)" : "var(--muted)", pale = `color-mix(in srgb, ${hot} 45%, var(--soft))`;
  const segs = (sc?.top || []).map(([p, g, m]) => seg(P(g), hot, `${lwPath(p)}\n${G(g * GIB)}${m ? `，最近写入 ${ago(m)}` : ""}`, lwPath(p).split("/").filter(Boolean).pop() || "/", "hatch"));
  if (sc?.more?.[1] > 0) segs.push(seg(P(sc.more[1]), pale, `其余 ${sc.more[0]} 处 ${G(sc.more[1] * GIB)}`, "", "hatch"));
  const rest = L.user - (sc?.b || 0);
  if (rest > 0.05) segs.push(seg(P(rest), pale, sc ? `没分到目录的 ${G(rest * GIB)}：扫过以后新写的、还没扫到的，或起算以前写的` : `labmon 之外 ${G(rest * GIB)}：还没扫路径`, "", "hatch"));
  if (shm && L.shm) segs.push(seg(P(L.shm), hot, `/dev/shm（容器私有的内存盘）${G(L.shm * GIB)}：续租同样清空`, "/dev/shm", "hatch"));
  return segs;
}
// 总量条：labmon 的缓存与单格临时用项目色（loc：worker 的 storage.local，字节，主机才有），labmon 之外的见 lwSegs（斜纹，过门槛变 --heat）；
// 测不准的（不是有配额的 overlay）其余已用一段灰。资源行（主机页资源卡、组内服务器抽屉）按根盘总量（容器配额）画，与别的资源行一样满了就是满了；
// whole：明细（lwBlock）里按开机以来写的总量（加 /dev/shm）画，看得出各部分的比例
function lwBar(L, loc = {}, whole = false) {
  const P = g => 100 * g / (whole ? Math.max(L.used + (L.shm || 0), 0.001) : L.total || 1);
  const segs = [];
  let m = 0;
  for (const [p, v] of Object.entries(loc || {})) {
    if (v.cache) segs.push(seg(P(v.cache / GIB), color(p), `${p} 缓存 $LABMON_CACHE：${G(v.cache)}`, p));
    if (v.scratch) segs.push(seg(P(v.scratch / GIB), color(p), `${p} 单格临时 $LABMON_SCRATCH：${G(v.scratch)}`, "", "resv"));
    m += (v.cache + v.scratch) / GIB;
  }
  if ((L.own || 0) - m > 0.05) segs.push(seg(P(L.own - m), "var(--faint)", `labmon 的其他文件 ${G((L.own - m) * GIB)}（扫描索引等）`));
  if (L.ok) segs.push(...lwSegs(L, P, whole));
  else segs.push(seg(P(L.user), "var(--line)", `其余已用 ${G(L.user * GIB)}：根盘不是有配额的 overlay，含镜像自带的，测不准开机以来写了多少`));
  return segBar(segs, {cls: "bar big", style: whole ? "margin:6px 0" : "flex:1"});
}
// 资源行右边的数字：已用 / 总量，labmon 之外的（过门槛用 --heat）
const lwVal = L => `${g1(L.used)} / ${Math.round(L.total)} GiB${L.ok ? `<span class="mut">labmon 之外 ${heatNum(lwHeat(L), g1(L.user))}</span>` : `<span class="mut">测不准</span>`}`;
const LW_TIP = "容器根盘（overlay，平台给的配额）：已用就是开机以来写进来的，续租、关机、换人都会清空；条按配额画\n不是有配额的 overlay 时已用含镜像自带的，测不准";
// 明细（组内服务器抽屉的「本地盘」、主机页的「本地盘」选项卡共用）：按写的总量画的总量条（lwBar whole，宽窄看得出大头）＋ 目录表（大小、最近写入）、
// 扫描进度与没扫的原因。o.started：容器启动时刻（扫的起点晚于它的是借来的主机，只数借来以后的）；o.why：还没扫时的原因；o.loc：worker 的 storage.local
function lwBlock(L, o = {}) {
  if (!L) return `<div class="empty">还没读到根盘。</div>`;
  if (!L.ok) return `<div class="empty">根盘不是有配额的 overlay：已用 ${g1(L.used)} / ${Math.round(L.total)} GiB 含镜像自带的，测不准开机以来写了多少，不扫路径。</div>`;
  const sc = L.scan, hh = lwHeat(L);
  const since = sc?.since && o.started && sc.since > o.started + 60 ? `${ts(sc.since)} 以后` : "开机以来";
  const head = `<div class="sm">开机以来写了 <b>${g1(L.used)} GiB</b>（labmon 之外 ${heatNum(hh, g1(L.user) + " GiB")}${L.own != null ? `，labmon 的缓存与临时 ${g1(L.own)} GiB` : ""}）${L.shm ? `，/dev/shm ${g1(L.shm)} GiB` : ""}；续租、关机、换人都会清空${heatTag(hh)}</div>`;
  const dot = (c, t, k = "") => `<span><span class="dot ${k}" style="background:${c}"></span>${t}</span>`, loc = Object.entries(o.loc || {});
  const bar = L.used + (L.shm || 0) > 0.001 ? lwBar(L, o.loc, true) + `<div class="legend">${loc.filter(([, v]) => v.cache).map(([p]) => dot(color(p), `${esc(p)} 的缓存`)).join("")}
    ${loc.some(([, v]) => v.scratch) ? dot("var(--muted);opacity:.4", "淡色：单格临时") : ""}${dot(L.risk ? "var(--heat)" : "var(--muted)", `斜纹：labmon 之外，按目录${L.risk ? "（过 1 GiB 变紫）" : ""}`, "hatch")}<span>条上悬停看明细</span></div>` : "";
  const rows = (sc?.top || []).map(([p, g, m]) => `<tr><td class="sm"><code>${esc(lwPath(p)).replaceAll("/", "/<wbr>")}</code></td><td class="r">${G(g * GIB)}</td><td class="r sm">${ago(m)}</td></tr>`).join("")
    + (sc?.more?.[0] ? `<tr><td class="sm mut">其余 ${sc.more[0]} 处</td><td class="r">${G(sc.more[1] * GIB)}</td><td></td></tr>` : "");
  const st = !sc ? o.why || "还没扫路径"
    : [sc.err === "nofind" ? "这台没有 GNU find，扫不了路径，只有总量" : "",
       sc.partial ? "上次没扫完（限时），数字只算扫到的；间隔翻倍再扫" : "",
       sc.pending ? `还有 ${sc.pending} 个目录没扫，数字只算扫过的` : "",
       sc.t ? `扫于 ${ago(sc.t)}：只看文件的大小与时间，不读内容；变了才重扫` : ""].filter(Boolean).join("；");
  return head + bar + (rows ? `<div class="scroll"><table class="dku lwt"><tr><th>${esc(since)}新写的目录</th><th class="r">大小</th><th class="r">最近写入</th></tr>${rows}</table></div>` : "")
    + `<div class="sm mut" style="margin-top:4px">${esc(st)}</div>`;
}
// 主机页上的（资源行、「本地盘」选项卡）：借来的主机续租是对方的事，不标关注档
const hostLw = h => h.borrow && h.lw ? {...h.lw, risk: false} : h.lw;
// 借来的主机归还前（跑完就还、现在停的确认）：借用期间 labmon 目录之外新写的（worker 只数借来以后的）。归还只删 /tmp/labmon，
// 这些留在对方那边、我们拿不到（同 borrow.wrote_note 的口径，不到 1 MiB 不说）；对方原有的不在这里列（续租对方的服务器时列）
function lwLeft(h, who) {
  const sc = h?.lw?.scan;
  if (!sc || sc.b * GIB < 2 ** 20) return "";
  const top = sc.top.slice(0, 3).map(x => lwPath(x[0])).join("、");
  return `<div class="pop-w">借用期间本地盘 labmon 目录之外新写了 ${G(sc.b * GIB)}（多半是我们的任务写的${top ? "：" + esc(top) : ""}）。归还只删 /tmp/labmon，这些留在 ${esc(who)} 那边、我们拿不到；要留的先挪到共享盘。</div>`;
}
// 统计进度（主机页、共享盘页的说明）
const diskProg = K => (K.pending ? `各目录由 ${K.scanner || "—"} 的 worker 限速轮流统计：还有 ${K.pending} / ${K.units} 个没扫${K.now ? `，正在扫 ${K.now.slice((K.root || "").length + 1)}` : ""}`
  : `各目录由 ${K.scanner || "—"} 的 worker 限速轮流统计，变了的每小时、没变的最长一周再扫；索引更新于 ${ts(K.at)}`)
  + (K.yield ? `\n此刻${K.yield}：先不开始新的扫描，同一件最多推迟 30 分钟` : "");
// 统一容量走势折线图（#690 U3b / Q17，共享盘 30 天小曲线 mini 与 Colab Google Drive 容量走势共用唯一实现）：
// pts: [[tSec, val], ...]；compact=true 为行内 70x16 迷你折线，compact=false 为带数值与起止日期的宽幅折线块
function storageTrendSvg(pts, opts = {}) {
  const v = (Array.isArray(pts) ? pts : []).filter(p => Array.isArray(p) && p[0] != null && p[1] != null && Number.isFinite(Number(p[1])));
  const compact = opts.compact !== false;
  const fmt = opts.fmt || (x => `${g1(x)} GiB`);
  const c = opts.color || "var(--accent)";
  if (v.length < 2) {
    return compact
      ? `<span class="sm mut nw">攒数据中</span>`
      : `<div class="sm mut storage-trend-empty">容量走势：攒数据中（同步至少 2 次后显示近 30 天变化）</div>`;
  }
  const vals = v.map(p => Number(p[1]));
  const lo = Math.min(...vals), hi = Math.max(...vals);
  const t0 = Number(v[0][0]), t1 = Number(v[v.length - 1][0]);
  const w = opts.w || (compact ? 70 : 280), h = opts.h || (compact ? 16 : 52);
  const padX = compact ? 0 : 2, padY = compact ? 2 : 6;
  const spanX = Math.max(1, t1 - t0), spanY = hi - lo;
  const yOf = val => spanY > 1e-6
    ? (h - padY - (h - 2 * padY) * (val - lo) / spanY)
    : h / 2;
  const coords = v.map(([t, val]) => [
    padX + (w - 2 * padX) * (Number(t) - t0) / spanX,
    yOf(Number(val)),
  ]);
  const xy = coords.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const tipStr = `${ts(t0)} ${fmt(vals[0])} → ${ts(t1)} ${fmt(vals[vals.length - 1])}`
    + (compact ? "" : `\n区间最低 ${fmt(lo)} · 最高 ${fmt(hi)}（共 ${v.length} 个采样点）`);
  if (compact) {
    return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" ${tip(tipStr)}><polyline fill="none" stroke="${c}" stroke-width="1.5" points="${xy}"/></svg>`;
  }
  const first = coords[0], last = coords[coords.length - 1];
  const area = `${first[0].toFixed(1)},${(h - 1).toFixed(1)} ${xy} ${last[0].toFixed(1)},${(h - 1).toFixed(1)}`;
  const dotX = (100 * last[0] / w).toFixed(2), dotY = (100 * last[1] / h).toFixed(2);
  const delta = vals[vals.length - 1] - vals[0];
  const deltaTxt = Math.abs(delta) >= 0.05 ? `（${delta > 0 ? "+" : ""}${g1(delta)} GiB）` : "";
  return `<div class="storage-trend" data-storage-trend="1">
    <div class="storage-trend-hd sm"><span class="mut">${esc(opts.label || "容量走势（近 30 天）")}</span><span class="num">${esc(fmt(vals[0]))} → <b>${esc(fmt(vals[vals.length - 1]))}</b><span class="mut">${esc(deltaTxt)}</span></span></div>
    <div class="storage-trend-plot">
      <svg class="storage-trend-svg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="${esc(opts.label || "容量走势折线图")}" ${tip(tipStr)}>
        <polygon fill="${c}" opacity="0.12" points="${area}"/>
        <polyline fill="none" stroke="${c}" stroke-width="1.8" vector-effect="non-scaling-stroke" points="${xy}"/>
      </svg>
      <span class="storage-trend-dot" aria-hidden="true" style="left:${dotX}%;top:${dotY}%;background:${c}"></span>
    </div>
    <div class="storage-trend-ft sm mut"><span>${esc(tsMD(t0))}</span><span>最低 ${esc(fmt(lo))} · 最高 ${esc(fmt(hi))}</span><span>${esc(tsMD(t1))}</span></div>
  </div>`;
}
// 30 天小曲线（各人每天的占用）：直接委托唯一 storageTrendSvg
const mini = (pts, c) => storageTrendSvg(pts, {compact: true, color: c, fmt: b => `${GB(b)} GiB`});

// 统一存储额度分段进度条 + 图例（#690 U3b / Q17，共享盘 diskBar / diskBarSelf 与 Colab Google Drive 共用唯一实现）
function storageBar(segs, opts = {}) {
  const marks = opts.warnPct != null && Number.isFinite(opts.warnPct)
    ? `<b style="left:${Math.max(0, Math.min(100, opts.warnPct))}%"${opts.warnTip ? ` ${tip(opts.warnTip)}` : ""}></b>` : "";
  const lg = (opts.legend || []).length
    ? `<div class="legend">${opts.legend.map(([c, t, cl]) => `<span><i class="dot ${cl || ""}" style="background:${c}"></i>${esc(t)}</span>`).join("")}</div>` : "";
  return `${segBar(segs, {cls: opts.cls || "bar big", style: opts.style || "", marks})}${lg}`;
}

// 统一存储总览展示组件（#690 U3b / Q17，实验室共享盘 diskTab 与 Colab Google Drive colabDriveSec 共用唯一实现）
function storageOverviewCard({
  title, sub = "", badges = "", help = "", extra = "",
  kpis = [], barHtml = "", banners = [], trendHtml = "",
  breakdownTitle = "", breakdownCols = [], breakdownRows = [],
  footHtml = "", emptyHtml = "", card = true, cls = "",
} = {}) {
  const kpiHtml = kpis.length ? `<div class="kpis">${kpis.map(x => {
    const sty = x.bad ? "color:var(--bad)" : x.warn ? "color:var(--warn)" : "";
    return `<div class="kpi"><div class="k">${x.k}</div><div class="v"${sty ? ` style="${sty}"` : ""}>${x.v}</div><div class="s">${x.sub || ""}</div></div>`;
  }).join("")}</div>` : "";
  const bannerHtml = (banners || []).filter(Boolean).map(b => {
    const kind = b.kind || "info";
    if (kind === "alerts") return `<div class="alerts" style="margin-top:8px">${b.html}</div>`;
    if (kind === "note") return `<div class="storage-note sm">${b.html}</div>`;
    return `<div class="storage-banner sb-${esc(kind)} sm">${b.html}</div>`;
  }).join("");
  const bkHtml = breakdownRows.length
    ? `${breakdownTitle ? `<div class="storage-bk-hd sm mut">${breakdownTitle}</div>` : ""}<div class="scroll"><table class="dku storage-bktbl"><tr>${breakdownCols.map(([lbl, r]) => `<th${r ? ' class="r"' : ""}>${esc(lbl)}</th>`).join("")}</tr>${breakdownRows.join("")}</table></div>`
    : "";
  const body = emptyHtml || `${kpiHtml}${barHtml}${bannerHtml}${trendHtml}${bkHtml}${footHtml ? `<div class="sm mut storage-foot">${footHtml}</div>` : ""}`;
  if (!card) {
    return `<div class="storage-inline${cls ? " " + cls : ""}" data-storage-card="inline">
      <div class="row wrap" style="gap:6px 8px;align-items:center;margin-bottom:6px"><b class="sm">${esc(title)}</b>${help}${badges}${sub ? `<span class="sm mut">${sub}</span>` : ""}${extra}</div>
      ${body}
    </div>`;
  }
  return `<section class="card${cls ? " " + cls : ""}" data-storage-card="card">
    <div class="chd wrap"><b>${esc(title)}</b>${help}${badges}${sub ? `<span class="sm mut">${sub}</span>` : ""}${extra}</div>
    ${body}
  </section>`;
}

function diskBar(K) {
  const T = K.df.total, os = K.owners.filter(o => o.b > 0), main = os.slice(0, 7), rest = os.slice(7), rb = rest.reduce((a, o) => a + o.b, 0);
  const segs = main.map(o => seg(100 * o.b / T, DKC(o.name), `${o.name}：${GB(o.b)} GiB（${(o.dirs || []).map(diskDirName).join("、")}）`, o.name));
  if (rb) segs.push(seg(100 * rb / T, "var(--muted)", `其他 ${rest.length} 个：${GB(rb)} GiB\n` + rest.map(o => `${o.name} ${GB(o.b)}`).join("\n"), "其他"));
  if (K.unscanned > GIB) segs.push(seg(100 * K.unscanned / T, "var(--muted)", `未统计 ${GB(K.unscanned)} GiB：df 已用 − 已统计的各目录${K.pending ? `（还有 ${K.pending} 个目录没扫）` : "（统计以后的变化）"}`, "", "hatch"));
  const legend = [...main.map(o => [DKC(o.name), `${o.name} ${GB(o.b)}`, ""]), ...(rb ? [["var(--muted)", `其他 ${GB(rb)}`, ""]] : []),
    ...(K.unscanned > GIB ? [["var(--muted)", `未统计 ${GB(K.unscanned)}`, "hatch"]] : []), ["var(--bad)", `剩 ${K.warn_gb} GiB 告警线`, ""]];
  return storageBar(segs, {warnPct: 100 - 100 * K.warn_gb * GIB / T, warnTip: `剩余低于 ${K.warn_gb} GiB 告警`, legend});
}
function diskBarSelf(K, me, pub = undefined) {
  if (pub === undefined) pub = diskSelfOwners(K).pub;
  const T = K.df.total, myB = me?.b || 0, pubB = pub?.b || 0, other = Math.max(0, K.df.used - myB - pubB);
  const segs = [];
  if (myB > 0) segs.push(seg(100 * myB / T, DKC(me.name), `${me.name}：${GB(myB)} GiB（${(me.dirs || []).map(diskDirName).join("、")}）`, me.name));
  if (pubB > 0) segs.push(seg(100 * pubB / T, "var(--pub)", `公共资源：${GB(pubB)} GiB（${(pub.dirs || []).map(diskDirName).join("、")}）`, "公共资源"));
  if (other > 0) {
    const deduct = myB > 0 && pubB > 0 ? "本人与公共资源" : pubB > 0 ? "公共资源" : "本人已统计目录";
    segs.push(seg(100 * other / T, "var(--muted)", `其他已用：${GB(other)} GiB（总已用 − ${deduct}）`, "其他已用", "hatch"));
  }
  const legend = [
    ...(myB > 0 ? [[DKC(me.name), `${me.name} ${GB(myB)} GiB`, ""]] : []),
    ...(pubB > 0 ? [["var(--pub)", `公共资源 ${GB(pubB)} GiB`, ""]] : []),
    ...(other > 0 ? [["var(--muted)", `其他已用 ${GB(other)} GiB`, "hatch"]] : []),
    ["var(--bad)", `剩 ${K.warn_gb} GiB 告警线`, ""],
  ];
  return storageBar(segs, {warnPct: 100 - 100 * K.warn_gb * GIB / T, warnTip: `剩余低于 ${K.warn_gb} GiB 告警`, legend});
}
function diskPubCategoryLabel(cat) {
  return STG_PUB_CAT_LABELS[cat] || cat || "其他";
}
function diskCanCleanup() {
  return !!(LIVE && ME?.admin && (!Array.isArray(ME.scopes) || ME.scopes.includes("admin")));
}
function diskPublicModel(K, domId = diskActiveDomainId(K)) {
  if (LIVE) ensureDiskPublic(domId);
  const liveRec = STG_PUB_CACHE.get(domId);
  if (liveRec?.data && Array.isArray(liveRec.data.resources)) {
    const rs = liveRec.data.resources;
    const total = liveRec.data.total != null ? Number(liveRec.data.total) : rs.length;
    const remaining = liveRec.data.remaining_count != null ? Math.max(0, Number(liveRec.data.remaining_count)) : Math.max(0, total - rs.length);
    return {
      resources: rs,
      total,
      remaining,
      partial: !!liveRec.data.partial,
      policy: liveRec.data.policy || STG_COOP_NOTE,
      coverageNote: liveRec.data.coverage_note || STG_COVERAGE_NOTE,
      loading: !!liveRec.busy,
      err: liveRec.err || null,
      live: true,
    };
  }
  const sameDom = !!(K && domId === diskDefaultDomainId(K));
  if (!LIVE && sameDom && Array.isArray(K.public_resources)) {
    const rs = K.public_resources;
    return {
      resources: rs,
      total: rs.length,
      remaining: 0,
      partial: !!K.partial,
      policy: STG_COOP_NOTE,
      coverageNote: STG_COVERAGE_NOTE,
      loading: false,
      err: null,
      live: false,
    };
  }
  return {
    resources: [],
    total: null,
    remaining: 0,
    partial: false,
    policy: STG_COOP_NOTE,
    coverageNote: STG_COVERAGE_NOTE,
    loading: !!(LIVE && (!liveRec || liveRec.busy)),
    err: liveRec?.err || null,
    live: false,
  };
}
function diskRefSummaryHtml(r) {
  const act = Number(r?.active_refs) || 0;
  const rec = Number(r?.recent_refs) || 0;
  const last = r?.last_ref_at ? ago(r.last_ref_at) : "";
  const projs = Array.isArray(r?.ref_projects) ? r.ref_projects : [];
  const users = Array.isArray(r?.ref_users) ? r.ref_users : [];
  const note = r?.coverage_note || STG_COVERAGE_NOTE;
  if (!rec && !act) {
    return `<span class="sm mut" ${tip(note)}>暂无显式引用</span>`;
  }
  const lines = [
    `活跃引用 ${act} · 近 90 天显式引用 ${rec}`,
    projs.length ? `项目：${projs.slice(0, 6).join("、")}${projs.length > 6 ? ` 等 ${projs.length} 个` : ""}` : "",
    users.length ? `相关人员：${users.slice(0, 6).join("、")}${users.length > 6 ? ` 等 ${users.length} 人` : ""}` : "",
    last ? `最近引用：${last}` : "",
    note,
  ].filter(Boolean).join("\n");
  const mainTxt = act > 0 ? `活跃 ${act} · 90天 ${rec}` : `90天 ${rec}`;
  const sub = last ? `<div class="sm mut">${esc(last)}</div>` : "";
  return `<span class="sm num" ${tip(lines)}>${act > 0 ? `<span class="badge b-ok tag-sm">${esc(mainTxt)}</span>` : esc(mainTxt)}</span>${sub}`;
}
function diskCleanupBadgeHtml(r) {
  const cl = r?.cleanup;
  if (!cl) return "";
  const rem = cl.remaining_days != null ? cl.remaining_days : Math.max(0, Math.ceil(((cl.retain_until || 0) - (D.generated || Date.now() / 1000)) / 86400));
  const detail = [
    cl.reason ? `原因：${cl.reason}` : "",
    cl.replacement ? `替代：${cl.replacement}` : "",
    cl.marked_by ? `标记人：${cl.marked_by}` : "",
    cl.retain_until ? `缓冲至 ${tsMD(cl.retain_until)}` : "",
    "到期仅保留提醒，资源仍可读，不自动删除文件。",
  ].filter(Boolean).join("\n");
  const label = rem > 0 ? `待清理 · 剩 ${rem} 天` : "待清理 · 已到期";
  return ` <span class="badge ${rem > 0 ? "b-warn" : "b-bad"} nw" ${tip(detail)}>${esc(label)}</span>`;
}
function diskCleanupPop(r, domId, allRels) {
  if (!diskCanCleanup()) return "";
  const rel = String(r?.relative_path || "");
  if (!rel) return "";
  const marked = !!r.cleanup;
  const key = `${domId}:${rel}`;
  const dr = STG_CLEAN_DRAFT && STG_CLEAN_DRAFT.key === key ? STG_CLEAN_DRAFT : null;
  const open = !!dr;
  const btn = `<button type="button" class="btn mini-btn${marked ? "" : " warn-ghost"}" data-stg-clean="open" data-dom="${esc(domId)}" data-rel="${esc(rel)}" data-marked="${marked ? "1" : "0"}" aria-haspopup="dialog" aria-expanded="${open}">${marked ? "撤销待清理" : "标记待清理"}</button>`;
  if (!open) return `<div class="popw pop-l" data-stg-clean-wrap="1">${btn}</div>`;
  const closeBtn = `<button type="button" class="btn" data-stg-clean="close" ${dr.busy ? "disabled" : ""}>取消</button>`;
  if (marked) {
    const body = `<b>撤销待清理标记？</b>
      <div class="rn-note">将移除 <code>${esc(rel)}</code> 的缓冲期提醒标记（原原因：${esc(r.cleanup.reason || "—")}），文件不受影响。</div>
      ${dr.err ? `<div class="rn-err">${esc(dr.err)}</div>` : ""}`;
    const go = `<button type="button" class="btn pri" data-stg-clean="cancel" data-dom="${esc(domId)}" data-rel="${esc(rel)}" ${dr.busy ? "disabled" : ""}>${dr.busy ? "处理中…" : "确认撤销"}</button>`;
    return `<div class="popw pop-l" data-stg-clean-wrap="1">${btn}<div class="pop" role="dialog" data-stg-clean-pop="1">${body}<div class="rn">${go}${closeBtn}</div></div></div>`;
  }
  const curDays = STG_CLEAN_DAYS.includes(Number(dr.days)) ? Number(dr.days) : 14;
  const daySeg = `<div class="seg form-seg" role="radiogroup" aria-label="缓冲天数">${STG_CLEAN_DAYS.map(dy => {
    const on = dy === curDays;
    return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-stg-clean="days" data-v="${dy}" ${dr.busy ? "disabled" : ""}>${dy} 天</button>`;
  }).join("")}</div>`;
  const replOpts = [{value: "", label: "不指定替代资源"}, ...allRels.filter(x => x !== rel).map(x => ({value: x, label: x}))];
  const replFmKey = "dkcleanrepl:" + key;
  const replHtml = allRels.length > 1 ? `<div class="stg-clean-fld"><span class="sm mut">替代资源（可选）</span>${filterMenu({
    key: replFmKey,
    value: dr.replacement || "",
    active: !!dr.replacement,
    allLabel: "不指定替代资源",
    options: replOpts,
    open: popIs("menu:fm:" + replFmKey, ""),
    ariaLabel: "选择替代资源",
    cls: "fm-sm",
  })}</div>` : "";
  const body = `<b>标记待清理 · <code>${esc(rel)}</code></b>
    <label class="stg-clean-fld"><span class="sm mut">原因（必填）</span><input id="dkclean-reason" class="fld-in wide" maxlength="240" value="${esc(dr.reason || "")}" placeholder="如：已有新版本 v2" autocomplete="off" ${dr.busy ? "disabled" : ""}></label>
    <div class="stg-clean-fld"><span class="sm mut">缓冲期</span>${daySeg}</div>
    ${replHtml}
    <div class="rn-note">到期仅保留提醒，资源仍可读，看板不自动删除任何文件。</div>
    ${dr.err ? `<div class="rn-err">${esc(dr.err)}</div>` : ""}`;
  const go = `<button type="button" class="btn pri" data-stg-clean="mark" data-dom="${esc(domId)}" data-rel="${esc(rel)}" ${dr.busy ? "disabled" : ""}>${dr.busy ? "提交中…" : "确认标记"}</button>`;
  return `<div class="popw pop-l" data-stg-clean-wrap="1">${btn}<div class="pop" role="dialog" data-stg-clean-pop="1">${body}<div class="rn">${go}${closeBtn}</div></div></div>`;
}
async function diskCleanupAct(act, d = {}) {
  if (!diskCanCleanup()) return;
  if (act === "close") {
    if (STG_CLEAN_DRAFT?.busy) return;
    STG_CLEAN_DRAFT = null;
    if (POP?.k?.startsWith("menu:fm:dkcleanrepl:")) popClose();
    return render(false);
  }
  const domId = String(d.dom || STG_CLEAN_DRAFT?.dom || "");
  const rel = String(d.rel || STG_CLEAN_DRAFT?.rel || "");
  const key = `${domId}:${rel}`;
  if (act === "open") {
    if (STG_CLEAN_DRAFT?.key === key) {
      if (!STG_CLEAN_DRAFT.busy) STG_CLEAN_DRAFT = null;
    } else {
      STG_CLEAN_DRAFT = {key, dom: domId, rel, marked: d.marked === "1", reason: "", days: 14, replacement: "", busy: false, err: null};
    }
    if (POP?.k?.startsWith("menu:fm:dkcleanrepl:")) popClose();
    return render(false);
  }
  const dr = STG_CLEAN_DRAFT;
  if (!dr || dr.key !== key || dr.busy) return;
  if (act === "days") {
    const dy = Number(d.v);
    if (STG_CLEAN_DAYS.includes(dy)) dr.days = dy;
    return render(false);
  }
  if (act === "mark") {
    const inp = document.getElementById("dkclean-reason");
    const reason = String((inp ? inp.value : dr.reason) || "").trim();
    dr.reason = reason;
    if (!reason) { dr.err = "请填写标记原因"; return render(false); }
    dr.busy = true; dr.err = null; render(false);
    try {
      const days = STG_CLEAN_DAYS.includes(Number(dr.days)) ? Number(dr.days) : 14;
      const r = await postJSON("api/disk/cleanup", {
        action: "mark",
        domain: domId,
        relative_path: rel,
        reason,
        retain_days: days,
        replacement: dr.replacement || "",
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
      STG_CLEAN_DRAFT = null;
      if (POP?.k?.startsWith("menu:fm:dkcleanrepl:")) popClose();
      diskInvalidateLiveCaches(domId);
      STG_CLEAN_MSG = {dom: domId, msg: `已标记 ${rel} 待清理（缓冲 ${days} 天，到期不自动删除）`};
      clearTimeout(STG_CLEAN_T);
      STG_CLEAN_T = setTimeout(() => { STG_CLEAN_MSG = null; render(false); }, 15000);
      await loadDiskPublic(domId, {force: true});
      render(false);
    } catch (e) {
      if (STG_CLEAN_DRAFT === dr) { dr.busy = false; dr.err = e.message || String(e); }
      render(false);
    }
    return;
  }
  if (act === "cancel") {
    dr.busy = true; dr.err = null; render(false);
    try {
      const r = await postJSON("api/disk/cleanup", {action: "cancel", domain: domId, relative_path: rel});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
      STG_CLEAN_DRAFT = null;
      if (POP?.k?.startsWith("menu:fm:dkcleanrepl:")) popClose();
      diskInvalidateLiveCaches(domId);
      STG_CLEAN_MSG = {dom: domId, msg: `已撤销 ${rel} 的待清理标记`};
      clearTimeout(STG_CLEAN_T);
      STG_CLEAN_T = setTimeout(() => { STG_CLEAN_MSG = null; render(false); }, 15000);
      await loadDiskPublic(domId, {force: true});
      render(false);
    } catch (e) {
      if (STG_CLEAN_DRAFT === dr) { dr.busy = false; dr.err = e.message || String(e); }
      render(false);
    }
  }
}
function diskPublicSection(K, domId = diskActiveDomainId(K)) {
  const m = diskPublicModel(K, domId);
  const allRes = Array.isArray(m.resources) ? m.resources : [];
  const totalCount = m.total != null ? m.total : allRes.length;
  const allRels = allRes.map(r => String(r?.relative_path || "")).filter(Boolean);
  const counts = {all: totalCount, datasets: 0, weights: 0, envs: 0};
  for (const r of allRes) {
    if (r?.category in counts) counts[r.category]++;
  }
  const activeCat = STG_CAT in STG_PUB_CAT_LABELS ? STG_CAT : "all";
  const qRaw = String(STG_PUB_Q || "").trim();
  const qLow = qRaw.toLowerCase();
  const filtered = allRes
    .filter(r => activeCat === "all" || r?.category === activeCat)
    .filter(r => !qLow || `${r?.relative_path || ""} ${r?.name || ""} ${r?.path || ""}`.toLowerCase().includes(qLow))
    .slice()
    .sort((a, b) => (b?.b || 0) - (a?.b || 0) || String(a?.relative_path || "").localeCompare(String(b?.relative_path || "")));
  const catSeg = `<div class="seg stg-cat-seg" role="radiogroup" aria-label="公共资源分类">${["all", "datasets", "weights", "envs"].map(k => {
    const on = activeCat === k;
    return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-stg-cat="${k}">${esc(STG_PUB_CAT_LABELS[k])} <span class="ct">${counts[k]}</span></button>`;
  }).join("")}</div>`;
  const showSearch = allRes.length >= 6 || !!qRaw;
  const searchHtml = showSearch ? `<input type="search" id="stg-pub-q" class="fld-in stg-pub-q" data-stg-q="1" value="${esc(STG_PUB_Q)}" placeholder="搜名称" aria-label="搜索公共资源" autocomplete="off">` : "";
  const canClean = diskCanCleanup();
  const msgHtml = STG_CLEAN_MSG?.dom === domId ? `<div class="rn-state sm" style="margin-bottom:6px">${esc(STG_CLEAN_MSG.msg)}</div>` : "";
  const errHtml = m.err ? `<div class="rn-err sm" style="margin-bottom:6px">公共资源加载失败：${esc(m.err)} <button type="button" class="lnk" data-stg-retry="pub" data-dom="${esc(domId)}">重试</button></div>` : "";
  const bodyHtml = !filtered.length
    ? `<div class="empty">${m.loading && !allRes.length ? "公共资源加载中…" : (m.err ? "请重试加载公共资源。" : (qRaw ? "没有匹配的公共资源。" : (allRes.length ? "该分类暂无公共资源。" : "暂无可展示的公共资源（datasets / weights / envs）。")))}</div>`
    : `<div class="scroll"><table class="stg-pub-tbl">
        <tr><th>名称</th><th class="r">占用</th><th class="r hide-sm">最近修改</th><th class="r">近 90 天显式引用</th>${canClean ? `<th class="r">操作</th>` : ""}</tr>
        ${filtered.map(r => {
          const catTxt = diskPubCategoryLabel(r.category);
          const coldRatio = r.b > 0 && r.cold != null ? Math.round(100 * r.cold / r.b) : null;
          const coldNote = coldRatio != null && coldRatio >= 80 ? ` <span class="badge b-mute tag-sm" ${tip("90 天未改仅说明内容长期稳定，不代表未被读取")}>90天未改</span>` : "";
          const clBadge = diskCleanupBadgeHtml(r);
          const relTxt = r.relative_path || r.name || "";
          const clSub = r.cleanup?.reason ? `<div class="sm mut stg-pub-sub">待清理原因：${esc(r.cleanup.reason)}${r.cleanup.replacement ? ` · 替代 <code>${esc(r.cleanup.replacement)}</code>` : ""}</div>` : "";
          const modTxt = r.m ? ago(r.m) : "—";
          return `<tr class="stg-pub-row${r.cleanup ? " is-cleanup" : ""}">
            <td class="stg-pub-name">
              <div class="stg-pub-nm"><i class="dot" style="background:var(--pub)"></i><b>${esc(r.name || relTxt)}</b><span class="badge b-pub tag-sm">${esc(catTxt)}</span>${coldNote}${clBadge}</div>
              <div class="sm mut mono stg-pub-path">${esc(relTxt)}</div>${clSub}
            </td>
            <td class="r num nw stg-pub-sz">${r.b == null ? "待扫描" : esc(driveFmtBytes(r.b))}</td>
            <td class="r sm hide-sm nw stg-pub-mod">${esc(modTxt)}</td>
            <td class="r stg-pub-ref">${diskRefSummaryHtml(r)}</td>
            ${canClean ? `<td class="r nw stg-pub-act">${diskCleanupPop(r, domId, allRels)}</td>` : ""}
          </tr>`;
        }).join("")}
      </table></div>`;
  const moreHtml = m.remaining > 0
    ? `<div class="stg-more-row"><button type="button" class="btn mini-btn" data-stg-more="pub" data-dom="${esc(domId)}" ${m.loading ? "disabled" : ""}>${m.loading ? "加载中…" : `加载更多（还有 ${m.remaining} 项）`}</button></div>`
    : "";
  const footNote = `<div class="sm mut stg-pub-foot">${esc(m.coverageNote || STG_COVERAGE_NOTE)}${m.partial ? " · 部分目录仅有摘要。" : ""}${m.remaining > 0 ? " · 搜索与分类计数基于当前已加载项。" : ""}</div>`;
  return `<section class="card stg-pub-card" data-stg-pub="1">
    <div class="chd wrap"><b>公共资源</b><span class="badge b-pub nw">${totalCount} 项</span><span class="sm mut">${esc(m.policy || STG_COOP_NOTE)}</span><span class="sp"></span>${searchHtml}</div>
    <div class="stg-pub-toolbar">${catSeg}</div>
    ${msgHtml}${errHtml}${bodyHtml}${moreHtml}${footNote}
  </section>`;
}
function diskMiscFold(K, domId = diskActiveDomainId(K)) {
  if (!K && !STG_TREE_CACHE.get(`${domId}:`)?.data) return "";
  const sameDom = !!(K && domId === diskDefaultDomainId(K));
  const rootLive = STG_TREE_CACHE.get(`${domId}:`)?.data;
  const rootChildren = Array.isArray(rootLive?.children)
    ? rootLive.children
    : (!LIVE && sameDom && K?.tree && Array.isArray(K.tree.children?.[K.tree.root]) ? K.tree.children[K.tree.root] : []);
  const miscNode = rootChildren.find(c => c && c.kind === "misc");
  if (!miscNode) return "";
  const open = !!ST.get("cardOpen", {}).diskMisc;
  let items = [];
  let loading = false;
  let err = null;
  if (LIVE && miscNode.node_id) {
    const cKey = `${domId}:${miscNode.node_id}`;
    const rec = STG_TREE_CACHE.get(cKey);
    if (open) ensureDiskTree(domId, miscNode.node_id);
    if (rec?.data && Array.isArray(rec.data.children)) items = rec.data.children;
    loading = !!rec?.busy;
    err = rec?.err || null;
  } else if (sameDom && K?.tree?.children?.[miscNode.node_id]) {
    items = K.tree.children[miscNode.node_id];
  }
  const knownSum = miscNode.b != null ? miscNode.b : items.reduce((a, x) => a + (x.b || 0), 0);
  const bodyHtml = err
    ? `<div class="rn-err sm">杂项加载失败：${esc(err)} <button type="button" class="lnk" data-stg-retry="tree" data-dom="${esc(domId)}" data-nid="${esc(miscNode.node_id)}">重试</button></div>`
    : !items.length
      ? `<div class="empty">${loading ? "杂项明细加载中…" : (open ? "暂无子项明细。" : "展开查看系统与未归属目录明细")}</div>`
      : `<div class="scroll"><table class="stg-misc-tbl"><tr><th>目录</th><th class="r">占用</th><th class="r hide-sm">最近修改</th></tr>${items.map(it => `<tr class="stg-misc-row">
          <td class="sm stg-misc-name"><code>${esc(it.name || "").replaceAll("/", "/<wbr>")}</code> <span class="badge b-mute tag-sm">${esc(it.kind === "files" ? "根目录文件" : it.kind === "other" ? "其他杂项" : "系统与未归属")}</span></td>
          <td class="r num nw stg-misc-sz">${it.b == null ? "待扫描" : esc(driveFmtBytes(it.b))}</td>
          <td class="r sm hide-sm nw stg-misc-mod">${it.m ? esc(ago(it.m)) : "—"}</td>
        </tr>`).join("")}</table></div>`;
  return `<details class="card fold dk-misc-fold" data-fold="diskMisc"${open ? " open" : ""}>
    <summary class="chd wrap dk-misc-sum">${icon("chev")}<b>系统与未归属占用</b><span class="sm mut">已从公共资源拆出</span><span class="sp"></span><span class="sm num">${knownSum == null ? "待扫描" : esc(driveFmtBytes(knownSum))}</span></summary>
    <div class="dk-misc-body">${bodyHtml}</div>
  </details>`;
}
/* ---------- 原生 SVG Squarified Treemap（零外部图表库，字节守恒） ---------- */
function squarifyLayoutRow(row, rx, ry, rw, rh) {
  const sum = row.reduce((a, it) => a + it._a, 0);
  const out = [];
  if (sum <= 0 || rw <= 0 || rh <= 0) return {rects: out, rx, ry, rw, rh};
  if (rw >= rh) {
    const colW = sum / rh;
    let cy = ry;
    for (const it of row) {
      const ch = colW > 0 ? it._a / colW : 0;
      out.push({...it, x: rx, y: cy, w: colW, h: ch});
      cy += ch;
    }
    return {rects: out, rx: rx + colW, ry, rw: Math.max(0, rw - colW), rh};
  }
  const rowH = sum / rw;
  let cx = rx;
  for (const it of row) {
    const cw = rowH > 0 ? it._a / rowH : 0;
    out.push({...it, x: cx, y: ry, w: cw, h: rowH});
    cx += cw;
  }
  return {rects: out, rx, ry: ry + rowH, rw, rh: Math.max(0, rh - rowH)};
}
function squarifyWorst(row, sideLen) {
  if (!row.length || sideLen <= 0) return Infinity;
  let s = 0, mx = 0, mn = Infinity;
  for (const it of row) {
    s += it._a;
    if (it._a > mx) mx = it._a;
    if (it._a < mn) mn = it._a;
  }
  if (s <= 0 || mn <= 0) return Infinity;
  const s2 = s * s, side2 = sideLen * sideLen;
  return Math.max((side2 * mx) / s2, s2 / (side2 * mn));
}
function squarifyTreemap(items, x, y, w, h, opts = {}) {
  const maxItems = Math.max(2, Number(opts.maxItems) || 18);
  const minFrac = opts.minFrac != null ? Number(opts.minFrac) : 0.012;
  const pos = (Array.isArray(items) ? items : [])
    .filter(it => it && Number.isFinite(Number(it.b)) && Number(it.b) > 0)
    .map(it => ({...it, b: Number(it.b)}))
    .sort((a, b) => b.b - a.b || String(a.node_id || a.name || "").localeCompare(String(b.node_id || b.name || "")));
  if (!pos.length || w <= 0 || h <= 0) return {rects: [], total: 0, merged: []};
  const total = pos.reduce((a, it) => a + it.b, 0);
  if (total <= 0) return {rects: [], total: 0, merged: []};
  const kept = [];
  const merged = [];
  for (let i = 0; i < pos.length; i++) {
    const it = pos[i];
    if (kept.length < maxItems && (kept.length < 4 || it.b / total >= minFrac)) kept.push(it);
    else merged.push(it);
  }
  const active = kept.slice();
  if (merged.length) {
    const mb = merged.reduce((a, it) => a + it.b, 0);
    active.push({
      node_id: "__more__",
      name: `其余 ${merged.length} 项`,
      kind: "more",
      b: mb,
      n: merged.every(x => x.n != null) ? merged.reduce((a, x) => a + x.n, 0) : null,
      cold: merged.every(x => x.cold != null) ? merged.reduce((a, x) => a + x.cold, 0) : null,
      d24: merged.every(x => x.d24 != null) ? merged.reduce((a, x) => a + x.d24, 0) : null,
      d7: merged.every(x => x.d7 != null) ? merged.reduce((a, x) => a + x.d7, 0) : null,
      m: Math.max(0, ...merged.map(x => x.m || 0)) || null,
      t: merged.every(x => x.t != null) ? Math.min(...merged.map(x => x.t)) : null,
      has_children: false,
      is_more: true,
      merged_count: merged.length,
    });
  }
  const area = w * h;
  const scaled = active.map(it => ({...it, _a: (it.b / total) * area}));
  let rx = x, ry = y, rw = w, rh = h;
  let row = [];
  const rects = [];
  for (const it of scaled) {
    const side = Math.min(rw, rh);
    if (!row.length || squarifyWorst([...row, it], side) <= squarifyWorst(row, side)) {
      row.push(it);
    } else {
      const res = squarifyLayoutRow(row, rx, ry, rw, rh);
      rects.push(...res.rects);
      rx = res.rx; ry = res.ry; rw = res.rw; rh = res.rh;
      row = [it];
    }
  }
  if (row.length) rects.push(...squarifyLayoutRow(row, rx, ry, rw, rh).rects);
  return {rects, total, merged};
}
function diskTreemapFill(node, mode, ctxOwner = "") {
  if (node?.is_more) return {cls: "tm-c-more", bg: "var(--tm-more)"};
  if (node?.kind === "unscanned" || (node?.b == null)) return {cls: "tm-c-unk", bg: "var(--tm-unk)"};
  if (mode === "cold") {
    if (node.cold == null || !(node.b > 0)) return {cls: "tm-c-unk", bg: "var(--tm-unk)"};
    const r = node.cold / node.b;
    if (r >= 0.75) return {cls: "tm-c-cold4", bg: "var(--tm-cold-4)"};
    if (r >= 0.5) return {cls: "tm-c-cold3", bg: "var(--tm-cold-3)"};
    if (r >= 0.25) return {cls: "tm-c-cold2", bg: "var(--tm-cold-2)"};
    return {cls: "tm-c-cold1", bg: "var(--tm-cold-1)"};
  }
  if (mode === "d7") {
    if (node.d7 == null) return {cls: "tm-c-unk", bg: "var(--tm-unk)"};
    const d = node.d7;
    if (d < -GIB / 20) return {cls: "tm-c-d7neg", bg: "var(--tm-d7-neg)"};
    if (d < GIB) return {cls: "tm-c-d7flat", bg: "var(--tm-d7-flat)"};
    if (d < 10 * GIB) return {cls: "tm-c-d7l1", bg: "var(--tm-d7-1)"};
    if (d < 50 * GIB) return {cls: "tm-c-d7l2", bg: "var(--tm-d7-2)"};
    if (d < 200 * GIB) return {cls: "tm-c-d7l3", bg: "var(--tm-d7-3)"};
    return {cls: "tm-c-d7l4", bg: "var(--tm-d7-4)"};
  }
  if (node?.kind === "public" || node?.kind === "category" || node?.kind === "resource" || ctxOwner === "公共") {
    return {cls: "tm-c-pub", bg: "var(--pub)"};
  }
  if (node?.kind === "misc" || node?.kind === "other" || node?.kind === "files") {
    return {cls: "tm-c-misc", bg: "var(--muted)"};
  }
  const colName = node?.kind === "person" ? node.name : (node?.owner || ctxOwner);
  return {cls: "tm-c-own", bg: DKC(colName)};
}
function diskTreemapLegend(mode) {
  if (mode === "cold") {
    return `<div class="legend tm-legend"><span><i class="dot" style="background:var(--tm-cold-1)"></i>&lt;25%</span><span><i class="dot" style="background:var(--tm-cold-2)"></i>25–50%</span><span><i class="dot" style="background:var(--tm-cold-3)"></i>50–75%</span><span><i class="dot" style="background:var(--tm-cold-4)"></i>≥75% 90天未改</span><span><i class="dot hatch" style="background:var(--tm-unk)"></i>未知</span></div>`;
  }
  if (mode === "d7") {
    return `<div class="legend tm-legend"><span><i class="dot" style="background:var(--tm-d7-neg)"></i>减少</span><span><i class="dot" style="background:var(--tm-d7-flat)"></i>基本稳定</span><span><i class="dot" style="background:var(--tm-d7-1)"></i>&lt;10 GiB</span><span><i class="dot" style="background:var(--tm-d7-2)"></i>10–50</span><span><i class="dot" style="background:var(--tm-d7-3)"></i>50–200</span><span><i class="dot" style="background:var(--tm-d7-4)"></i>≥200 GiB</span><span><i class="dot hatch" style="background:var(--tm-unk)"></i>历史不足</span></div>`;
  }
  return `<div class="legend tm-legend"><span><i class="dot" style="background:var(--pub)"></i>公共资源</span><span><i class="dot" style="background:var(--muted)"></i>系统与未归属</span><span><i class="dot hatch" style="background:var(--tm-unk)"></i>待扫描/未对账</span><span class="mut">点块下钻 · 悬停联动</span></div>`;
}
function diskTreemapNodeTip(r, total) {
  const share = total > 0 ? `${(100 * r.b / total).toFixed(1)}%` : "—";
  const coldTxt = r.cold != null && r.b > 0 ? `${driveFmtBytes(r.cold)}（${Math.round(100 * r.cold / r.b)}%）` : "—";
  return [
    r.name + (r.is_more ? "" : (r.has_children ? "（点击下钻）" : "（点击看明细）")),
    `占用：${driveFmtBytes(r.b)}（占当前层 ${share}）`,
    `近 24 小时：${r.d24 != null ? dGB(r.d24) + " GiB" : "历史不足"}`,
    `近 7 天：${r.d7 != null ? dGB(r.d7) + " GiB" : "历史不足"}`,
    `90 天未改：${coldTxt}`,
    r.n != null ? `文件数：${r.n.toLocaleString()}` : "",
    r.m ? `最近修改：${ago(r.m)}` : "",
    r.t ? `统计于：${ago(r.t)}` : "",
  ].filter(Boolean).join("\n");
}
function diskTreemapSvg(items, w, h, mode, opts = {}) {
  const cls = opts.cls || "tm-svg";
  const domId = opts.domId || STG_LEGACY_DOMAIN;
  const ctxOwner = opts.ctxOwner || "";
  const layout = squarifyTreemap(items, 0, 0, w, h, {maxItems: opts.maxItems || 18, minFrac: opts.minFrac ?? 0.012});
  if (!layout.rects.length) return "";
  const gap = 2;
  const cells = layout.rects.map(r => {
    const rw = Math.max(0, r.w - gap), rh = Math.max(0, r.h - gap);
    const rx = r.x + gap / 2, ry = r.y + gap / 2;
    const fill = diskTreemapFill(r, mode, ctxOwner);
    const pctStr = layout.total > 0 ? `${(100 * r.b / layout.total).toFixed(1)}%` : "";
    const isHatch = fill.cls === "tm-c-unk";
    const hlKey = r.is_more ? "" : (r.kind === "person" ? `owner:${r.name}` : `node:${r.node_id}`);
    const isHi = hlKey && STG_TM_HI === hlKey;
    const showName = rw >= 48 && rh >= 26;
    const showSize = rw >= 54 && rh >= 42;
    const maxCh = Math.max(3, Math.floor((rw - 12) / 7.2));
    const nm = String(r.name || "");
    const trunc = nm.length > maxCh ? nm.slice(0, maxCh - 1) + "…" : nm;
    const canAct = r.is_more || r.has_children || (r.node_id && r.kind !== "unscanned");
    const attrs = r.is_more
      ? `data-tm-more="1"`
      : `data-tm-node="${esc(r.node_id)}" data-tm-name="${esc(nm)}" data-tm-has="${r.has_children ? "1" : "0"}" data-tm-kind="${esc(r.kind || "")}" data-tm-own="${esc(r.kind === "person" ? nm : (r.owner || ctxOwner || ""))}" data-dom="${esc(domId)}"`;
    const hlAttr = hlKey ? ` data-tm-hl="${esc(hlKey)}"` : "";
    const lblHtml = showName
      ? `<text x="${(rx + 8).toFixed(1)}" y="${(ry + 18).toFixed(1)}" class="tm-lbl">${esc(trunc)}</text>`
        + (showSize ? `<text x="${(rx + 8).toFixed(1)}" y="${(ry + 33).toFixed(1)}" class="tm-sz">${esc(driveFmtBytes(r.b))}${rw >= 96 && pctStr ? ` · ${pctStr}` : ""}</text>` : "")
      : "";
    return `<g class="tm-cell ${fill.cls}${isHi ? " is-hl" : ""}${r.has_children ? " has-sub" : ""}"${canAct ? ` tabindex="0" role="button"` : ""} aria-label="${esc(`${nm} ${driveFmtBytes(r.b)}`)}" ${attrs}${hlAttr} ${tip(diskTreemapNodeTip(r, layout.total))}>
      <rect x="${rx.toFixed(1)}" y="${ry.toFixed(1)}" width="${rw.toFixed(1)}" height="${rh.toFixed(1)}" rx="5" fill="${isHatch ? `url(#tm-hatch-${opts.idSuffix || "d"})` : fill.bg}"/>
      ${lblHtml}
    </g>`;
  }).join("");
  const patId = `tm-hatch-${opts.idSuffix || "d"}`;
  return `<svg class="${esc(cls)}" viewBox="0 0 ${w} ${h}" role="img" aria-label="存储空间占用矩形图">
    <defs><pattern id="${patId}" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
      <rect width="8" height="8" fill="var(--tm-unk)"/>
      <line x1="0" y1="0" x2="0" y2="8" stroke="var(--line)" stroke-width="2.5"/>
    </pattern></defs>
    ${cells}
  </svg>`;
}
function diskTreeData(K, domId) {
  const activeNode = STG_TM_PATH.length ? STG_TM_PATH[STG_TM_PATH.length - 1] : null;
  const reqNodeId = activeNode?.node_id || "";
  if (LIVE) ensureDiskTree(domId, reqNodeId);
  const cKey = `${domId}:${reqNodeId}`;
  const liveRec = STG_TREE_CACHE.get(cKey);
  if (liveRec?.data && Array.isArray(liveRec.data.children)) {
    const ch = liveRec.data.children;
    const total = liveRec.data.total != null ? Number(liveRec.data.total) : ch.length;
    const remaining = liveRec.data.remaining_count != null ? Math.max(0, Number(liveRec.data.remaining_count)) : Math.max(0, total - ch.length);
    return {
      node: liveRec.data.node || {name: reqNodeId ? activeNode.name : "全盘", kind: "root"},
      children: ch,
      total,
      remaining,
      nodeId: reqNodeId,
      loading: !!liveRec.busy,
      err: liveRec.err || null,
      live: true,
    };
  }
  const sameDom = !!(K && domId === diskDefaultDomainId(K));
  if (!LIVE && sameDom && K?.tree && K.tree.nodes) {
    const nid = reqNodeId && K.tree.nodes[reqNodeId] ? reqNodeId : K.tree.root;
    const ch = Array.isArray(K.tree.children?.[nid]) ? K.tree.children[nid] : [];
    return {
      node: K.tree.nodes[nid] || {name: "全盘", kind: "root"},
      children: ch,
      total: ch.length,
      remaining: 0,
      nodeId: reqNodeId,
      loading: false,
      err: null,
      live: false,
    };
  }
  return {
    node: {name: reqNodeId ? (activeNode?.name || "目录") : "全盘", kind: reqNodeId ? "directory" : "root", b: null},
    children: [],
    total: 0,
    remaining: 0,
    nodeId: reqNodeId,
    loading: !!(LIVE && (!liveRec || liveRec.busy)),
    err: liveRec?.err || null,
    live: false,
  };
}
function diskTreemapSection(K, domId = diskActiveDomainId(K)) {
  const td = diskTreeData(K, domId);
  const dom = diskActiveDomain(K || D.disk);
  const rootLabel = diskDomainLabel(dom);
  const curMode = ["owner", "cold", "d7"].includes(STG_TM_MODE) ? STG_TM_MODE : "owner";
  const curView = STG_TM_VIEW === "list" ? "list" : "map";
  const children = (td.children || []).filter(c => c && c.b != null && c.b > 0)
    .slice()
    .sort((a, b) => (b.b || 0) - (a.b || 0) || String(a.name || "").localeCompare(String(b.name || "")));
  const pendingChildren = (td.children || []).filter(c => c && (c.b == null || c.b <= 0));
  const loadedB = children.reduce((a, c) => a + (c.b || 0), 0);
  const totalB = td.node?.b != null && td.node.b > loadedB ? Number(td.node.b) : loadedB;
  const unloadedB = td.remaining > 0 && td.node?.b != null ? Math.max(0, Number(td.node.b) - loadedB) : 0;
  const mapItems = unloadedB > 0
    ? [...children, {node_id: "__unloaded__", name: `未加载 ${td.remaining} 项`, kind: "unscanned", b: unloadedB, has_children: false, is_unloaded: true, unloaded_count: td.remaining}]
    : children;
  const ctxOwner = STG_TM_PATH.find(s => s.kind === "person")?.name || (STG_TM_PATH[0]?.kind === "public" ? "公共" : "");

  // 面包屑导航（超过 3 级在窄屏折叠中间层）
  const crumbs = [{node_id: "", name: rootLabel, depth: -1}, ...STG_TM_PATH.map((x, i) => ({...x, depth: i}))];
  const crumbHtml = `<nav class="tm-crumbs sm" aria-label="目录层级">${crumbs.map((c, i) => {
    const last = i === crumbs.length - 1;
    const mid = i > 0 && i < crumbs.length - 2 && crumbs.length > 3;
    const cls = `tm-crumb${last ? " on" : ""}${mid ? " hide-sm" : ""}`;
    return `${i > 0 ? `<span class="tm-csep${mid ? " hide-sm" : ""}" aria-hidden="true">/</span>` : ""}${last
      ? `<span class="${cls}" aria-current="location">${esc(c.name)}</span>`
      : `<button type="button" class="${cls}" data-tm-crumb="${c.depth}">${esc(c.name)}</button>`}`;
  }).join("")}</nav>`;

  const viewSeg = `<div class="seg" role="radiogroup" aria-label="空间分布视图">
    <button type="button" role="radio" aria-checked="${curView === "map"}" class="${curView === "map" ? "on" : ""}" data-stg-tview="map">矩形图</button>
    <button type="button" role="radio" aria-checked="${curView === "list"}" class="${curView === "list" ? "on" : ""}" data-stg-tview="list">列表</button>
  </div>`;
  const modeSeg = `<div class="seg" role="radiogroup" aria-label="着色方式">
    <button type="button" role="radio" aria-checked="${curMode === "owner"}" class="${curMode === "owner" ? "on" : ""}" data-stg-tmode="owner">归属</button>
    <button type="button" role="radio" aria-checked="${curMode === "cold"}" class="${curMode === "cold" ? "on" : ""}" data-stg-tmode="cold">90天未改</button>
    <button type="button" role="radio" aria-checked="${curMode === "d7"}" class="${curMode === "d7" ? "on" : ""}" data-stg-tmode="d7">7天增长</button>
  </div>`;

  // 当前层级若为人员或叶子/子目录，提供直接打开独立存储抽屉的入口
  const activeStep = STG_TM_PATH.length ? STG_TM_PATH[STG_TM_PATH.length - 1] : null;
  const openDetailBtn = activeStep && (activeStep.kind === "person" || activeStep.kind === "public")
    ? `<button type="button" class="btn mini-btn" data-drw="${esc(DH.disk(activeStep.kind === "public" ? "公共" : activeStep.name, domId))}">查看明细 →</button>`
    : "";

  // 尚未对账提示（只提示总盘差额，不归给任何人或公共资源）
  const reconcileHtml = !STG_TM_PATH.length && K?.df?.used != null && totalB > 0
    ? (() => {
        const diff = K.df.used - totalB;
        if (Math.abs(diff) <= GIB) return "";
        if (diff > 0) return `<div class="sm mut tm-reconcile">文件系统已用 ${esc(driveFmtBytes(K.df.used))} · 目录已统计 ${esc(driveFmtBytes(totalB))} · 尚未对账 ${esc(driveFmtBytes(diff))}</div>`;
        return `<div class="sm mut tm-reconcile">目录已统计 ${esc(driveFmtBytes(totalB))} 高于文件系统已用 ${esc(driveFmtBytes(K.df.used))}（存在扫描时差或硬链接重叠，矩形按已统计占比绘制）</div>`;
      })()
    : "";

  const listRows = children.map(c => {
    const pctNum = totalB > 0 ? (100 * c.b / totalB) : 0;
    const fill = diskTreemapFill(c, curMode, ctxOwner);
    const hlKey = c.kind === "person" ? `owner:${c.name}` : `node:${c.node_id}`;
    const isHi = STG_TM_HI === hlKey;
    const meta = [
      c.d7 != null ? `7天 ${dGB(c.d7)} GiB` : "",
      c.cold != null ? `90天未改 ${driveFmtBytes(c.cold)}` : "",
    ].filter(Boolean).join(" · ");
    const goAttr = c.has_children
      ? `data-tm-node="${esc(c.node_id)}" data-tm-name="${esc(c.name)}" data-tm-has="1" data-tm-kind="${esc(c.kind || "")}" data-tm-own="${esc(c.kind === "person" ? c.name : (c.owner || ctxOwner || ""))}" data-dom="${esc(domId)}"`
      : `data-drw="${esc(DH.disk(c.kind === "person" ? c.name : (c.owner || ctxOwner || c.name), domId, c.node_id))}"`;
    return `<div class="tm-li${isHi ? " is-hl" : ""}" tabindex="0" role="button" ${goAttr} data-tm-hl="${esc(hlKey)}">
      <div class="tm-li-top">
        <span class="tm-li-nm"><i class="dot" style="background:${fill.bg}"></i><b>${esc(c.name)}</b>${c.has_children ? `<span class="tm-li-sub mut sm">可下钻</span>` : ""}</span>
        <span class="num sm nw"><b>${esc(driveFmtBytes(c.b))}</b> <span class="mut">${pctNum.toFixed(1)}%</span></span>
      </div>
      <div class="tm-li-bar">${segBar([{w: Math.max(1, pctNum), bg: fill.bg}], {cls: "bar thin"})}</div>
      ${meta ? `<div class="tm-li-meta sm mut">${esc(meta)}</div>` : ""}
    </div>`;
  }).join("") + pendingChildren.map(c => `<div class="tm-li is-pending"><div class="tm-li-top"><span class="tm-li-nm"><i class="dot hatch" style="background:var(--tm-unk)"></i><b>${esc(c.name)}</b></span><span class="sm mut">待扫描</span></div></div>`).join("");

  const moreHtml = td.remaining > 0
    ? `<div class="stg-more-row"><button type="button" class="btn mini-btn" data-stg-more="tree" data-dom="${esc(domId)}" data-nid="${esc(td.nodeId || "")}" ${td.loading ? "disabled" : ""}>${td.loading ? "加载中…" : `加载更多（还有 ${td.remaining} 项）`}</button></div>`
    : "";
  const errHtml = td.err
    ? `<div class="rn-err sm" style="margin-bottom:6px">目录树加载失败：${esc(td.err)} <button type="button" class="lnk" data-stg-retry="tree" data-dom="${esc(domId)}" data-nid="${esc(td.nodeId || "")}">重试</button></div>`
    : "";
  const emptyHtml = `<div class="empty">${td.loading && !children.length ? "空间分布加载中…" : (td.err ? "请重试加载目录树。" : "当前层级暂无已统计的占用明细。")}</div>`;
  const mapHtml = mapItems.length
    ? `<div class="tm-canvas">
        ${diskTreemapSvg(mapItems, 720, 280, curMode, {cls: "tm-svg tm-svg-dsk", maxItems: 18, minFrac: 0.012, idSuffix: "d", domId, ctxOwner})}
        ${diskTreemapSvg(mapItems, 320, 190, curMode, {cls: "tm-svg tm-svg-mob", maxItems: 6, minFrac: 0.025, idSuffix: "m", domId, ctxOwner})}
      </div>${diskTreemapLegend(curMode)}`
    : emptyHtml;

  return `<section class="card stg-tm-card" data-stg-tm="1" data-tm-mode="${curMode}" data-tm-view="${curView}">
    <div class="chd wrap"><b>空间分布</b>${openDetailBtn}<span class="sp"></span>${viewSeg}</div>
    <div class="tm-bar">${crumbHtml}${modeSeg}</div>
    ${errHtml}
    ${curView === "map" ? mapHtml : ""}
    ${children.length || pendingChildren.length ? `<div class="tm-list${curView === "list" ? " is-full" : ""}">${listRows}</div>` : (curView === "list" ? emptyHtml : "")}
    ${moreHtml}
    ${reconcileHtml}
  </section>`;
}

// Google Drive 共享目录白名单标签与多共享盘选项卡（#1374，复用唯一 resourceTabs / storageOverviewCard / storageBar / storageTrendSvg）
const DRIVE_SHARED_LABELS = {
  datasets: "共享数据集（datasets）",
  weights: "共享权重（weights）",
  envs: "共享环境（envs）",
  cache: "共享缓存（cache）",
  "tmp-transfer": "临时中转（tmp-transfer）",
};
/** Google Drive 目录原地展开状态集合（key: `${poolId}:${group}:${name}`）。 @type {Set<string>} */
const DRIVE_DIR_OPEN = new Set();
/** @param {string} key */
function driveDirToggle(key) {
  if (!key) return;
  if (DRIVE_DIR_OPEN.has(key)) DRIVE_DIR_OPEN.delete(key);
  else DRIVE_DIR_OPEN.add(key);
}
function driveDirClear() { DRIVE_DIR_OPEN.clear(); }

// Google Drive 额度指标计算（唯一实现，#736、#775、#1374）
function colabDriveMetrics(dr) {
  const fmtGb = v => v == null || !Number.isFinite(Number(v)) ? "—" : (Number(v) >= 100 ? String(Math.round(Number(v))) : g1(Number(v)));
  if (!dr || dr.total_gb == null || Number(dr.total_gb) <= 0) return null;
  const total = Math.max(0, Number(dr.total_gb) || 0);
  const freeRaw = dr.free_gb != null ? Math.max(0, Number(dr.free_gb) || 0) : null;
  const used = dr.used_gb != null ? Math.max(0, Number(dr.used_gb) || 0) : (freeRaw != null ? Math.max(0, total - freeRaw) : 0);
  const trashRaw = dr.trash_gb ?? dr.trashed_gb ?? dr.scan?.trashed_gb;
  const hasTrash = trashRaw != null && Number.isFinite(Number(trashRaw));
  const trash = hasTrash ? Math.max(0, Number(trashRaw)) : 0;
  const free = freeRaw != null ? freeRaw : Math.max(0, total - used);
  const live = dr.live_gb != null ? Math.max(0, Number(dr.live_gb) || 0) : Math.max(0, used - trash);
  const usedPct = total > 0 ? Math.min(100, Math.round(100 * used / total)) : 0;
  const high = usedPct >= 85;
  const trashAlert = trash >= 0.5 || (high && trash >= 0.1);
  return {total, freeRaw, used, trashRaw, hasTrash, trash, free, live, usedPct, high, trashAlert, fmtGb};
}

/** 字节格式化（供 Google Drive 两区与子目录明细共用）。 @param {number | null | undefined} b */
function driveFmtBytes(b) {
  if (b == null || !Number.isFinite(Number(b))) return "—";
  const n = Math.max(0, Number(b));
  if (n >= GIB) {
    const gb = n / GIB;
    return (gb >= 100 ? String(Math.round(gb)) : g1(gb)) + " GiB";
  }
  if (n >= 1048576) return g1(n / 1048576) + " MiB";
  if (n >= 1024) return Math.round(n / 1024) + " KiB";
  return n > 0 ? `${Math.round(n)} B` : "0 B";
}

/** GiB 格式化（与 colabDriveMetrics 口径一致）。 @param {number | null | undefined} v */
function driveFmtGb(v) {
  const n = Number(v);
  if (v == null || !Number.isFinite(n)) return "—";
  if (n > 0 && n < 0.05) return "<0.1";
  return n >= 100 ? String(Math.round(n)) : g1(n);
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

/** 多共享盘顶栏选项卡模型（复用全站唯一 resourceTabs；仅一类存储域时不显冗余选项卡）。 */
function diskTabsModel(r = route()) {
  const hasPlatform = !!(D.disk?.df || D.disk?.error);
  const {all} = driveStoragePools();
  const hasDrive = all.length > 0;
  /** @type {[string, string, string][]} */
  const tabs = [];
  if (hasPlatform) tabs.push(["all", "平台共享盘", ""]);
  if (hasDrive) {
    const low = all.some(p => !!p?.drive_storage?.space_low);
    const ct = all.length > 1 ? `<span class="ct${low ? " bad" : ""}">${all.length}</span>` : (low ? `<span class="ct bad">!</span>` : "");
    tabs.push(["drive", "Google Drive", ct]);
  }
  let activeTab = r?.tab === "drive" ? "drive" : "all";
  if (activeTab === "all" && !hasPlatform && hasDrive) activeTab = "drive";
  return {hasPlatform, hasDrive, tabs, activeTab};
}

function diskTabsHtml(r = route()) {
  const m = diskTabsModel(r);
  if (m.tabs.length <= 1) return "";
  return resourceTabs("存储类型", "#/disk", m.activeTab, m.tabs);
}

/**
 * 归一化单个 Colab 池的 drive_storage 视图（优先直接消费后端 PR1 字段；旧快照缺字段时按权限安全降级）。
 * @param {any} pool
 */
function driveStorageForPool(pool) {
  if (!pool) return null;
  if (pool.drive_storage !== undefined) return pool.drive_storage;
  const dr = pool.is_owner && pool.drive && typeof pool.drive === "object" ? pool.drive : null;
  const ds = pool.drive_summary && typeof pool.drive_summary === "object" ? pool.drive_summary : null;
  const hasDs = !!(ds && (ds.at != null || (ds.by_user && Object.keys(ds.by_user).length > 0) || Number(ds.shared) > 0 || Number(ds.trash) > 0));
  if (!pool.is_owner) {
    return {space_low: false, projects: [], shared_dirs: [], truncated: !!ds?.truncated};
  }
  if (!dr && !hasDs) return null;
  const dm = colabDriveMetrics(dr);
  const sc = dr?.scan && typeof dr.scan === "object" ? dr.scan : null;
  const totalBytes = dm ? Math.round(dm.total * GIB) : null;
  const usedBytes = dm ? Math.round(dm.used * GIB) : null;
  const trashBytes = dm && dm.hasTrash ? Math.round(dm.trash * GIB) : (Number(ds?.trash) || 0);
  const projects = Object.entries(sc?.projects || {})
    .map(([name, gb]) => ({name, bytes: Math.max(0, Math.round(Number(gb || 0) * GIB)), files: 0, subdirs: []}))
    .filter(x => x.bytes > 0)
    .sort((a, b) => b.bytes - a.bytes);
  const sharedDirs = Object.entries(sc?.shared || {})
    .map(([name, gb]) => ({name, bytes: Math.max(0, Math.round(Number(gb || 0) * GIB)), files: 0, subdirs: []}))
    .filter(x => x.bytes > 0)
    .sort((a, b) => b.bytes - a.bytes);
  const ownerLow = String(pool.owner || "").toLowerCase();
  const members = Object.entries(ds?.by_user || {})
    .filter(([u]) => u.toLowerCase() !== ownerLow)
    .map(([user, info]) => ({user, bytes: Number(info?.bytes ?? info) || 0, in_pool: info?.in_pool !== false}))
    .sort((a, b) => (a.in_pool === b.in_pool ? 0 : a.in_pool ? -1 : 1) || b.bytes - a.bytes);
  const projectsBytes = projects.reduce((a, x) => a + x.bytes, 0);
  const sharedBytes = sharedDirs.reduce((a, x) => a + x.bytes, 0) + (Number(ds?.shared) || 0);
  const membersBytes = members.reduce((a, x) => a + x.bytes, 0);
  const otherBytes = usedBytes != null ? Math.max(0, usedBytes - projectsBytes - membersBytes - sharedBytes - trashBytes) : null;
  return {
    total_bytes: totalBytes,
    used_bytes: usedBytes,
    projects_bytes: projectsBytes,
    members_bytes: membersBytes,
    shared_bytes: sharedBytes,
    trash_bytes: trashBytes,
    other_bytes: otherBytes,
    history: Array.isArray(dr?.history) ? dr.history : [],
    space_low: !!dm?.high,
    truncated: !!ds?.truncated,
    projects,
    shared_dirs: sharedDirs,
    ...(members.length ? {members} : {}),
  };
}

/**
 * 渲染可原地展开白名单二级子目录的表格行（第一区与第二区共用唯一实现；绝不整行直跳项目页）。
 * @param {string} poolId
 * @param {string} groupKey
 * @param {any[]} dirs
 * @param {number} denomBytes
 * @param {{kind: "project" | "shared", showPct?: boolean}} opts
 */
function driveDirRowsHtml(poolId, groupKey, dirs, denomBytes, opts) {
  const list = Array.isArray(dirs) ? dirs : [];
  const isProj = opts.kind === "project";
  const showPct = opts.showPct !== false && denomBytes > 0;
  return list.map(d => {
    const name = String(d?.name || "");
    if (!name) return "";
    const bytes = Math.max(0, Number(d?.bytes) || 0);
    const files = Math.max(0, Math.round(Number(d?.files) || 0));
    const subdirs = Array.isArray(d?.subdirs) ? d.subdirs : [];
    const expKey = `${poolId}:${groupKey}:${name}`;
    const open = DRIVE_DIR_OPEN.has(expKey);
    const dotCol = isProj ? color(name) : "var(--pub)";
    const labelTxt = isProj ? name : (DRIVE_SHARED_LABELS[name] || name);
    const pctNum = showPct ? (Math.round(1000 * bytes / denomBytes) / 10) : null;
    const barW = denomBytes > 0 ? Math.max(bytes > 0 ? 1 : 0, Math.min(100, 100 * bytes / denomBytes)) : 0;
    const projLink = isProj && visibleProject(name)
      ? `<a class="drive-proj-lnk sm nw" href="#/p/${encodeURIComponent(name)}" ${tip(`打开项目 ${name}`)}>项目 →</a>`
      : "";
    const metaRight = [
      pctNum != null ? `${pctNum.toFixed(1)}%` : "",
      files > 0 ? `${files.toLocaleString()} 个文件` : "",
    ].filter(Boolean).join(" · ");
    const subCountTxt = subdirs.length ? `<span class="sm mut nw">${subdirs.length} 个子目录</span>` : "";
    const mainRow = `<tr class="drive-dir-row${open ? " is-open" : ""}" tabindex="0" role="button" aria-expanded="${open}" data-drive-exp="${esc(expKey)}">
      <td><span class="drive-dir-name"><span class="drive-chev" aria-hidden="true">${icon("chev")}</span><i class="dot" style="background:${dotCol}"></i><b>${esc(labelTxt)}</b>${subCountTxt}${projLink}</span></td>
      <td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: barW, bg: dotCol}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dkg">${driveFmtBytes(bytes)}</span></div></td>
      <td class="r sm mut nw">${metaRight || "—"}</td>
    </tr>`;
    if (!open) return mainRow;
    const subDenom = Math.max(bytes, subdirs.reduce((a, x) => a + Math.max(0, Number(x?.bytes) || 0), 0), 1);
    if (!subdirs.length) {
      const emptyTxt = files > 0 ? `共 ${files.toLocaleString()} 个文件，暂无二级子目录明细` : "暂无二级子目录明细";
      return mainRow + `<tr class="drive-sub-row drive-sub-empty-row" data-drive-sub="${esc(expKey)}"><td colspan="3" class="sm mut drive-sub-name">${emptyTxt}</td></tr>`;
    }
    const subRows = subdirs.map(sd => {
      const sName = String(sd?.name || "");
      const sBytes = Math.max(0, Number(sd?.bytes) || 0);
      const sFiles = Math.max(0, Math.round(Number(sd?.files) || 0));
      const sPct = Math.round(1000 * sBytes / subDenom) / 10;
      const sW = Math.max(sBytes > 0 ? 2 : 0, Math.min(100, 100 * sBytes / subDenom));
      const sMeta = [`${sPct.toFixed(1)}%`, sFiles > 0 ? `${sFiles.toLocaleString()} 个文件` : ""].filter(Boolean).join(" · ");
      return `<tr class="drive-sub-row" data-drive-sub="${esc(expKey)}">
        <td class="drive-sub-name"><code>${esc(sName)}</code></td>
        <td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: sW, bg: dotCol}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dkg">${driveFmtBytes(sBytes)}</span></div></td>
        <td class="r sm mut nw">${sMeta}</td>
      </tr>`;
    }).join("");
    return mainRow + subRows;
  }).join("");
}

/** 表格分组标题行。 @param {string} title @param {string} [sub] */
function driveGroupHeaderRow(title, sub = "") {
  return `<tr class="drive-grp-hd"><td colspan="3"><b>${esc(title)}</b>${sub ? ` <span class="sm mut">${esc(sub)}</span>` : ""}</td></tr>`;
}

/** 第一区「我的 Google Drive」单卡（池主视角，复用 storageOverviewCard / storageBar / storageTrendSvg）。 @param {any} pool */
function driveOwnerCard(pool) {
  const ds = driveStorageForPool(pool);
  const pid = String(pool?.pool_id || "");
  const syncedAt = pool?.drive_summary?.at ?? pool?.drive?.at ?? pool?.drive?.updated_at ?? null;
  const subParts = [
    pool?.label ? esc(pool.label) : "",
    pool?.drive?.remote ? `远端 <code>${esc(pool.drive.remote)}</code>` : "",
    syncedAt ? `同步于 ${esc(tsNear(syncedAt))}` : "",
  ].filter(Boolean).join(" · ");
  const colabLink = `<a class="btn mini-btn" href="#/colab/mine">Colab 池 →</a>`;
  if (!ds) {
    return `<div data-drive-pool="${esc(pid)}" data-drive-zone="owner">${storageOverviewCard({
      title: "我的 Google Drive",
      sub: subParts || "仅本人可见",
      help: helpTip("colab_drive"),
      extra: `<span class="sp"></span>${colabLink}`,
      card: true,
      cls: "drive-owner-card",
      emptyHtml: `<div class="sm mut">尚未同步 Google Drive 空间数据。在本机运行 <code>labmon colab drive-login</code> 与 <code>labmon colab sync --scan-drive</code> 即可同步配额、走势与白名单目录占用。</div>`,
    })}</div>`;
  }
  const totalB = ds.total_bytes != null && ds.total_bytes > 0 ? Number(ds.total_bytes) : 0;
  const usedB = ds.used_bytes != null ? Math.max(0, Number(ds.used_bytes)) : null;
  const projB = Math.max(0, Number(ds.projects_bytes) || 0);
  const memB = Math.max(0, Number(ds.members_bytes) || 0);
  const shB = Math.max(0, Number(ds.shared_bytes) || 0);
  const trashB = Math.max(0, Number(ds.trash_bytes) || 0);
  const otherB = ds.other_bytes != null ? Math.max(0, Number(ds.other_bytes)) : null;
  const sumKnown = projB + memB + shB + trashB + (otherB || 0);
  const effUsedB = usedB != null ? usedB : sumKnown;
  const freeB = totalB > 0 ? Math.max(0, totalB - effUsedB) : null;
  const liveB = Math.max(0, effUsedB - trashB);
  const usedPct = totalB > 0 ? Math.min(100, Math.round(100 * effUsedB / totalB)) : 0;
  const high = !!ds.space_low || usedPct >= 85;
  const trashGb = trashB / GIB;
  const trashAlert = trashGb >= 0.5 || (high && trashGb >= 0.1);
  const denomB = totalB > 0 ? totalB : Math.max(effUsedB, 1);
  const P = b => denomB > 0 ? Math.max(0, Math.min(100, 100 * b / denomB)) : 0;
  // 实时额度先更新、目录扫描仍在冷却期时，旧明细之和可能高于最新活跃占用：等比缩放进 liveB 宽度并提示刷新
  const scanLiveB = projB + memB + shB;
  const shrinkScale = usedB != null && scanLiveB > liveB + 0.05 * GIB && scanLiveB > 0 ? liveB / scanLiveB : 1;
  const barP = b => P(b * shrinkScale);
  const driftTip = shrinkScale < 1 ? "（按最新活跃占比缩放；目录扫描尚未刷新）" : "";

  // 顶部总额度分段条（复用唯一 storageBar）
  const segs = [];
  /** @type {[string, string, string][]} */
  const legend = [];
  if (projB > 0) {
    segs.push(seg(barP(projB), "var(--accent)", `我的项目：${driveFmtBytes(projB)}${driftTip}`, "我的项目"));
    legend.push(["var(--accent)", `我的项目 ${driveFmtBytes(projB)}`, ""]);
  }
  if (memB > 0) {
    segs.push(seg(barP(memB), "var(--heat)", `池内成员：${driveFmtBytes(memB)}${driftTip}`, "池内成员"));
    legend.push(["var(--heat)", `池内成员 ${driveFmtBytes(memB)}`, ""]);
  }
  if (shB > 0) {
    segs.push(seg(barP(shB), "var(--pub)", `公共共享：${driveFmtBytes(shB)}${driftTip}`, "公共共享"));
    legend.push(["var(--pub)", `公共共享 ${driveFmtBytes(shB)}`, ""]);
  }
  if (otherB != null && otherB > 0) {
    segs.push(seg(P(otherB), "var(--muted)", `Drive 其他文件：${driveFmtBytes(otherB)}（非 labmon 文件脱敏汇总）`, "Drive 其他", "hatch"));
    legend.push(["var(--muted)", `Drive 其他 ${driveFmtBytes(otherB)}`, "hatch"]);
  }
  if (trashB > 0) {
    segs.push(seg(P(trashB), "var(--warn)", `回收站：${driveFmtBytes(trashB)}（清空可释放）`, "回收站", "hatch"));
    legend.push(["var(--warn)", `回收站 ${driveFmtBytes(trashB)}`, "hatch"]);
  }
  if (totalB > 0) legend.push(["var(--bad)", "85% 预警线", ""]);

  // 横幅：回收站清理、空间紧张、截断、离池残留、目录扫描过期
  const cleanupCmd = "labmon colab drive-cleanup";
  const trashActs = trashB > 0
    ? `<div class="drive-trash-acts"><a class="btn mini-btn" href="https://drive.google.com/drive/trash" target="_blank" rel="noopener">打开 Drive 回收站 ↗</a><button type="button" class="btn mini-btn" data-copy="${cleanupCmd}">复制清空命令</button></div>`
    : "";
  const banners = [];
  const members = Array.isArray(ds.members) ? ds.members : [];
  const exMembers = members.filter(m => m && m.in_pool === false);
  if (trashAlert) {
    banners.push({
      kind: high ? "bad" : "warn",
      html: `${high ? `总盘已用 <b>${usedPct}%</b>，` : ""}回收站占用 <b>${driveFmtBytes(trashB)}</b>，清空可立即释放空间。${trashActs}`,
    });
  } else if (high) {
    banners.push({
      kind: usedPct >= 95 ? "bad" : "warn",
      html: `总盘已用 <b>${usedPct}%</b>${freeB != null ? `（剩 ${driveFmtBytes(freeB)}）` : ""}，建议清理旧产物或清空回收站。${trashActs}`,
    });
  } else if (trashB > 0) {
    banners.push({kind: "note", html: `回收站当前有 <b>${driveFmtBytes(trashB)}</b> 可清理。${trashActs}`});
  }
  if (shrinkScale < 1) {
    banners.push({
      kind: "note",
      html: `最新活跃占用 <b>${driveFmtBytes(liveB)}</b>，低于上次目录扫描合计（${driveFmtBytes(scanLiveB)}），总占用条已按最新占比缩放；运行 <code>labmon colab sync --scan-drive</code> 可刷新明细。`,
    });
  }
  if (exMembers.length) {
    const exTxt = exMembers.map(m => `<b>${esc(m.user)}</b>（${driveFmtBytes(m.bytes)}）`).join("、");
    banners.push({kind: "warn", html: `检测到已离池成员残留目录：${exTxt}。确认备份后可在 Google Drive 中清理释放空间。`});
  }
  if (ds.truncated) {
    banners.push({kind: "warn", html: "目录明细达到单次上报体积上限，已按体积省略部分小项。"});
  }

  // 近 30 天趋势图（复用唯一 storageTrendSvg）
  const histPts = (Array.isArray(ds.history) ? ds.history : [])
    .map(p => {
      if (!p || p.t == null) return null;
      const hv = p.used_gb != null ? Number(p.used_gb)
        : (p.total_gb != null && p.free_gb != null ? Math.max(0, Number(p.total_gb) - Number(p.free_gb)) : null);
      return hv != null && Number.isFinite(hv) ? [p.t, hv] : null;
    })
    .filter(Boolean);
  const trendHtml = storageTrendSvg(histPts, {compact: false, label: "Drive 已用容量走势（近 30 天）", color: high ? "var(--warn)" : "var(--accent)"});

  // 4 组收纳表格
  /** @type {string[]} */
  const bkRows = [];
  const projects = Array.isArray(ds.projects) ? ds.projects : [];
  bkRows.push(driveGroupHeaderRow("我的项目", projects.length ? "点一行原地展开子目录" : "暂无已统计项目目录"));
  if (projects.length) {
    bkRows.push(driveDirRowsHtml(pid, "proj", projects, denomB, {kind: "project", showPct: totalB > 0}));
  } else {
    bkRows.push(`<tr><td colspan="3" class="sm mut">暂无项目目录明细。</td></tr>`);
  }

  if (members.length) {
    bkRows.push(driveGroupHeaderRow("池内成员占用", "按成员汇总，不可展开他人私有目录"));
    const sortedMem = members.slice().sort((a, b) => (a.in_pool === b.in_pool ? 0 : a.in_pool ? -1 : 1) || (b.bytes || 0) - (a.bytes || 0));
    sortedMem.forEach((m, idx) => {
      const uName = String(m?.user || "");
      const mBytes = Math.max(0, Number(m?.bytes) || 0);
      const inPool = m?.in_pool !== false;
      const col = inPool ? (typeof poolMemColor === "function" ? poolMemColor(uName, idx) : "var(--heat)") : "var(--muted)";
      const pctNum = totalB > 0 ? (Math.round(1000 * mBytes / totalB) / 10) : null;
      const barW = denomB > 0 ? Math.max(mBytes > 0 ? 1 : 0, Math.min(100, 100 * mBytes / denomB)) : 0;
      const stTag = inPool ? `<span class="badge b-mute tag-sm">在池</span>` : `<span class="badge b-warn tag-sm">已离池残留</span>`;
      bkRows.push(`<tr class="drive-member-row">
        <td><i class="dot${inPool ? "" : " hatch"}" style="background:${col}"></i> <b>${esc(uName)}</b> ${stTag}</td>
        <td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: barW, bg: col, cls: inPool ? "" : "hatch"}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dkg">${driveFmtBytes(mBytes)}</span></div></td>
        <td class="r sm mut nw">${pctNum != null ? `${pctNum.toFixed(1)}%` : "—"}</td>
      </tr>`);
    });
  }

  const sharedDirs = Array.isArray(ds.shared_dirs) ? ds.shared_dirs : [];
  bkRows.push(driveGroupHeaderRow("公共共享目录", sharedDirs.length ? "cache / datasets · 点一行展开子目录" : "暂无公共共享目录"));
  if (sharedDirs.length) {
    bkRows.push(driveDirRowsHtml(pid, "shared", sharedDirs, denomB, {kind: "shared", showPct: totalB > 0}));
  } else {
    bkRows.push(`<tr><td colspan="3" class="sm mut">暂无公共共享目录明细。</td></tr>`);
  }

  bkRows.push(driveGroupHeaderRow("Drive 其他文件", "非 labmon 文件脱敏汇总，不展开私有路径"));
  const otherPct = otherB != null && totalB > 0 ? `${(Math.round(1000 * otherB / totalB) / 10).toFixed(1)}%` : "—";
  const otherW = otherB != null && denomB > 0 ? Math.max(otherB > 0 ? 1 : 0, Math.min(100, 100 * otherB / denomB)) : 0;
  bkRows.push(`<tr class="drive-other-row">
    <td><i class="dot hatch" style="background:var(--muted)"></i> Drive 其他文件 <span class="sm mut">非 labmon</span></td>
    <td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: otherW, bg: "var(--muted)", cls: "hatch"}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dkg">${otherB != null ? driveFmtBytes(otherB) : "—"}</span></div></td>
    <td class="r sm mut nw">${otherPct}</td>
  </tr>`);

  const kpis = [
    {
      k: "总盘已用",
      v: totalB > 0 ? `${driveFmtGb(effUsedB / GIB)}<small> / ${driveFmtGb(totalB / GIB)} GiB</small>` : `${driveFmtBytes(effUsedB)}`,
      sub: totalB > 0 ? `已用 ${usedPct}% · 剩 ${driveFmtBytes(freeB)}` : "尚未上报总额度",
      bad: usedPct >= 95,
      warn: high && usedPct < 95,
    },
    {k: "活跃占用", v: `${driveFmtBytes(liveB)}`, sub: "总已用 − 回收站"},
    {k: "回收站", v: `${driveFmtBytes(trashB)}`, sub: trashB > 0 ? "清空可释放" : "无需清理", warn: trashAlert},
    {k: "我的项目", v: `${driveFmtBytes(projB)}`, sub: `${projects.length} 个项目目录`},
  ];
  const badges = high ? `<span class="badge ${usedPct >= 95 ? "b-bad" : "b-warn"}">空间紧张</span>` : "";

  return `<div data-drive-pool="${esc(pid)}" data-drive-zone="owner">${storageOverviewCard({
    title: "我的 Google Drive",
    sub: subParts,
    badges,
    help: helpTip("colab_drive"),
    extra: `<span class="sp"></span>${colabLink}`,
    card: true,
    cls: "drive-owner-card",
    kpis,
    barHtml: storageBar(segs, {warnPct: totalB > 0 ? 85 : null, warnTip: "使用率达 85% 提醒清理", legend}),
    banners,
    trendHtml,
    breakdownTitle: "分类占用明细（仅汇总白名单目录，不暴露私有路径）",
    breakdownCols: [["目录 / 归属", false], ["占用", false], ["占比 / 文件数", true]],
    breakdownRows: bkRows,
    footHtml: `手动刷新分布可在本机运行 <code>labmon colab sync --scan-drive</code>。`,
  })}</div>`;
}

/** 第二区「共享给我的池目录」单池卡片（仅本人项目与池内公共目录，不展示池主私有配额）。 @param {any} pool */
function driveSharedCard(pool) {
  const ds = driveStorageForPool(pool) || {space_low: false, projects: [], shared_dirs: []};
  const pid = String(pool?.pool_id || "");
  const label = String(pool?.label || pid);
  const owner = String(pool?.owner || "");
  const syncedAt = pool?.drive_summary?.at ?? null;
  const projects = Array.isArray(ds.projects) ? ds.projects : [];
  const sharedDirs = Array.isArray(ds.shared_dirs) ? ds.shared_dirs : [];
  const projSum = projects.reduce((a, x) => a + Math.max(0, Number(x?.bytes) || 0), 0);
  const shSum = sharedDirs.reduce((a, x) => a + Math.max(0, Number(x?.bytes) || 0), 0);
  const maxItemB = Math.max(1, ...projects.map(x => Number(x?.bytes) || 0), ...sharedDirs.map(x => Number(x?.bytes) || 0));

  /** @type {string[]} */
  const rows = [];
  rows.push(driveGroupHeaderRow("我在此池的目录", projects.length ? `共 ${driveFmtBytes(projSum)} · 点一行展开子目录` : "暂无已统计项目目录"));
  if (projects.length) {
    rows.push(driveDirRowsHtml(pid, "sproj", projects, maxItemB, {kind: "project", showPct: false}));
  } else {
    rows.push(`<tr><td colspan="3" class="sm mut">暂无本人在该池的项目目录明细（需池主共享个人目录并完成扫描）。</td></tr>`);
  }
  rows.push(driveGroupHeaderRow("池内公共目录", sharedDirs.length ? `共 ${driveFmtBytes(shSum)} · 点一行展开子目录` : "暂无公共目录"));
  if (sharedDirs.length) {
    rows.push(driveDirRowsHtml(pid, "sshared", sharedDirs, maxItemB, {kind: "shared", showPct: false}));
  } else {
    rows.push(`<tr><td colspan="3" class="sm mut">暂无该池公共目录明细。</td></tr>`);
  }

  const spaceBadge = ds.space_low
    ? `<span class="badge b-warn" ${tip("池主 Google Drive 空间已紧张，建议及时清理旧产物或联系池主")}>空间紧张</span>`
    : "";
  const banners = [];
  if (ds.space_low) {
    banners.push({kind: "warn", html: "该池所在 Google Drive 空间紧张，建议清理不再需要的旧产物或提醒池主清理。"});
  }
  if (ds.truncated) {
    banners.push({kind: "note", html: "目录明细达到单次上报体积上限，已省略部分小项。"});
  }
  const subParts = [
    owner ? `池主 ${esc(owner)}` : "",
    syncedAt ? `同步于 ${esc(tsNear(syncedAt))}` : "尚未同步目录分布",
  ].filter(Boolean).join(" · ");

  return `<section class="card drive-shared-card" data-drive-pool="${esc(pid)}" data-drive-zone="shared">
    <div class="chd wrap"><b>${esc(label)}</b>${spaceBadge}<span class="sm mut">${subParts}</span><span class="sp"></span><a class="btn mini-btn" href="#/colab/shared">查看池 →</a></div>
    ${banners.map(b => `<div class="storage-banner sb-${esc(b.kind)} sm">${b.html}</div>`).join("")}
    <div class="scroll"><table class="dku storage-bktbl drive-tbl"><tr><th>目录</th><th>占用</th><th class="r">文件数</th></tr>${rows.join("")}</table></div>
  </section>`;
}

/** 共享盘 → Google Drive 选项卡整页（两区隔离；未开个人池仅加入共享池时直接置顶第二区）。 @param {string} [_targetPoolId] */
function driveTab(_targetPoolId = "") {
  const {mine, sharedByOthers} = driveStoragePools();
  if (!mine.length && !sharedByOthers.length) {
    return `<div class="card empty">当前没有关联的 Colab 池，暂无法查看 Google Drive 空间。前往 <a href="#/colab">Colab 池</a> 接入个人池或加入共享池后即可查看。</div>`;
  }
  let html = "";
  if (mine.length) {
    html += mine.map(p => driveOwnerCard(p)).join("");
  }
  if (sharedByOthers.length) {
    const hd = `<div class="drive-sec-hd"><h2 class="sm">共享给我的池目录</h2><span class="sm mut">按池独立统计，仅展示本人项目与池内公共目录</span></div>`;
    html += `<div class="drive-shared-zone" data-drive-shared-zone="1">${hd}${sharedByOthers.map(p => driveSharedCard(p)).join("")}</div>`;
  }
  return html;
}

/** Colab 池卡片底部的轻量一行 Drive 摘要 + 直达共享盘明细链接（#1374，取代原重复大表）。 @param {any} pool */
function colabPoolDriveStrip(pool) {
  const pid = String(pool?.pool_id || "");
  const href = `#/disk/drive/${encodeURIComponent(pid)}`;
  const ds = driveStorageForPool(pool);
  let body = "";
  if (pool?.is_owner) {
    if (!ds) {
      body = `<span class="badge b-mute tag-sm">未同步</span><span class="sm mut">尚未同步 Google Drive 空间</span>`;
    } else {
      const totalB = ds.total_bytes != null && ds.total_bytes > 0 ? Number(ds.total_bytes) : 0;
      const usedB = ds.used_bytes != null ? Math.max(0, Number(ds.used_bytes)) : null;
      const trashB = Math.max(0, Number(ds.trash_bytes) || 0);
      const usedPct = totalB > 0 && usedB != null ? Math.min(100, Math.round(100 * usedB / totalB)) : null;
      const high = !!ds.space_low || (usedPct != null && usedPct >= 85);
      const pctBadge = usedPct != null
        ? `<span class="badge ${usedPct >= 95 ? "b-bad" : high ? "b-warn" : "b-mute"} tag-sm">已用 ${usedPct}%</span>`
        : "";
      const quotaTxt = totalB > 0 && usedB != null
        ? `<span class="sm num"><b>${driveFmtGb(usedB / GIB)}</b> / ${driveFmtGb(totalB / GIB)} GiB</span>`
        : usedB != null ? `<span class="sm num">已用 <b>${driveFmtBytes(usedB)}</b></span>` : `<span class="sm mut">已同步目录分布</span>`;
      const trashTxt = trashB > 0 ? `<span class="sm mut num">回收站 ${driveFmtBytes(trashB)}</span>` : "";
      body = `${pctBadge}${quotaTxt}${trashTxt}`;
    }
  } else {
    const projects = Array.isArray(ds?.projects) ? ds.projects : [];
    const projSum = projects.reduce((a, x) => a + Math.max(0, Number(x?.bytes) || 0), 0);
    const spaceBadge = ds?.space_low ? `<span class="badge b-warn tag-sm">空间紧张</span>` : "";
    const mineTxt = projects.length
      ? `<span class="sm num">我的目录 <b>${driveFmtBytes(projSum)}</b>（${projects.length} 项）</span>`
      : `<span class="sm mut">本人与公共目录明细见共享盘</span>`;
    body = `${spaceBadge}${mineTxt}`;
  }
  return `<div class="colab-drive-strip" data-colab-drive-strip="${esc(pid)}">
    <span class="colab-drive-strip-l"><b class="sm">Google Drive</b>${body}</span>
    <a class="colab-drive-strip-lnk sm nw" href="${href}">去存储页看明细 →</a>
  </div>`;
}

function diskByPersonCard(K, me) {
  const raw = Array.isArray(K?.by_person) ? K.by_person : [];
  const list = raw.filter(r => r && typeof r.name === "string" && r.name && typeof r.b === "number" && Number.isFinite(r.b) && r.b >= 0);
  if (!list.length) return "";
  const maxB = Math.max(1, ...list.map(r => r.b));
  const totB = K?.df?.total > 0 ? K.df.total : 0;
  const rows = list.map((r, idx) => {
    const isSelf = !!((K.person && r.name === K.person) || (me && !me.public && r.name === me.name));
    const col = isSelf ? (knownPersonColor(r.name) || "var(--accent)") : poolMemColor(r.name, idx);
    const pct = totB > 0 ? `${Math.round(100 * r.b / totB)}%` : "—";
    const meBadge = isSelf ? ` <span class="badge b-ok pm-me">你</span>` : "";
    return `<tr${isSelf ? ' class="dk-bp-self"' : ""}><td><i class="dot" style="background:${esc(col)}"></i> <b>${esc(r.name)}</b>${meBadge}</td>`
      + `<td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: 100 * r.b / maxB, bg: col}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dk">${GB(r.b)} GiB</span></div></td>`
      + `<td class="r sm num mut">${pct}</td></tr>`;
  }).join("");
  return `<div class="card" data-disk-by-person="1"><div class="chd wrap"><b>按人占用</b><span class="sm mut">同盘成员占用总额（只读 · 单位 GiB，不含他人目录明细）</span></div>`
    + `<div class="scroll"><table class="dku storage-bktbl dk-by-person"><tr><th>成员</th><th>占用总额</th><th class="r">占全盘</th></tr>${rows}</table></div></div>`;
}

let DK_SORT = {col: "b", dir: -1};
function diskTab() {
  const domId = diskActiveDomainId(D.disk);
  const dom = diskActiveDomain(D.disk);
  if (!D.disk) return `<div class="card empty">还没有存储数据：${LIVE && ME && !ME.admin ? "等待管理员在自用主机启用统计。" : "在自用主机拉起新版 worker 后自动开始统计。"}</div>`;
  if (LIVE) ensureDiskDetail(domId);
  const K = diskDetailData(domId);
  const domSwitch = diskDomainSwitcherHtml(D.disk);
  if (dom && dom.kind === "local") {
    const effDf = dom.df || null;
    if (!effDf) return domSwitch + `<div class="card empty">尚未收到该独立主机的工作盘上报。</div>` + diskPublicSection(null, domId) + diskTreemapSection(null, domId);
    const usedB = effDf.used ?? (effDf.total != null && effDf.free != null ? Math.max(0, effDf.total - effDf.free) : 0);
    const localCard = storageOverviewCard({
      title: diskDomainLabel(dom),
      help: helpTip("disk_overview"),
      sub: "独立主机持久工作盘",
      card: true,
      kpis: [
        {k: "已用", v: `${GB(usedB)}<small> / ${GB(effDf.total)} GiB</small>`, sub: `剩 ${GB(effDf.free)} GiB`},
        {k: "待扫描", v: `${dom.pending || 0}`, sub: dom.at ? `统计于 ${ago(dom.at)}` : "等待上报"},
      ],
      barHtml: storageBar([seg(effDf.total > 0 ? 100 * usedB / effDf.total : 0, "var(--accent)", `已用 ${driveFmtBytes(usedB)}`, "已用")], {}),
    });
    return domSwitch + localCard + diskPublicSection(null, domId) + diskTreemapSection(null, domId) + diskMiscFold(null, domId);
  }
  if (!K) {
    const detRec = STG_DET_CACHE.get(domId);
    const waitHtml = detRec?.err
      ? `<div class="card rn-err">存储域 ${esc(diskDomainLabel(dom || domId))} 加载失败：${esc(detRec.err)} <button type="button" class="lnk" data-stg-retry="detail" data-dom="${esc(domId)}">重试</button></div>`
      : `<div class="card empty">正在加载存储域 ${esc(diskDomainLabel(dom || domId))}…</div>`;
    return domSwitch + waitHtml + diskPublicSection(null, domId) + diskTreemapSection(null, domId) + diskMiscFold(null, domId);
  }
  if (!K.df) return domSwitch + `<div class="card rn-err">${esc(K.error || "存储数据读不了")}</div>`;
  const df = K.df, eta = K.eta ?? K.eta7;
  const al = [...(K.alerts || []), ...(K.error ? [{msg: K.error}] : [])];
  if (LIVE && ME && !ME.admin) {
    const {me, pub} = diskSelfOwners(K);
    const hasByPerson = Array.isArray(K.by_person) && K.by_person.length > 0;
    const s = domSwitch + storageOverviewCard({
      title: "容量总览",
      help: helpTip("disk_overview"),
      sub: `${esc(K.root)} · 总盘余量与本人占用`,
      card: true,
      kpis: [
        {k: "总盘已用", v: `${GB(df.used)}<small> / ${GB(df.total)} GiB</small>`, sub: `剩 ${GB(df.free)} GiB${eta != null ? `，按近 ${K.eta != null ? "24 小时" : "7 天"}的速度约 ${eta} 天满` : "，最近没在涨"}`, bad: df.free < K.warn_gb * GIB || (K.eta != null && K.eta < K.soon_days)},
        {k: "本人占用", v: me ? (me.t0 == null ? "待扫描" : `${GB(me.b)}<small> GiB</small>`) : "—", sub: me ? (me.t0 == null ? `还有 ${me.pending} 个目录排着` : `占全盘 ${Math.round(100 * me.b / df.total)}%${me.limit ? ` · 提醒线 ${me.limit} GiB` : ""}`) : "名下暂无目录", bad: !!me?.over},
        {k: "本人近 24 小时", v: me && me.t0 != null ? `${dGB(me.d24)}<small> GiB</small>` : "—", sub: me && me.t0 != null ? `近 7 天 ${dGB(me.d7)} GiB` : "—", bad: !!(me && burstOf(me.name, K))},
        {k: "本人 90 天没改过", v: me && me.t0 != null ? `${GB(me.cold)}<small> GiB</small>` : "—", sub: me && me.t0 != null ? `${me.n.toLocaleString()} 个文件` : "—"},
      ],
      barHtml: diskBarSelf(K, me, pub),
      banners: al.length ? [{kind: "alerts", html: al.map(a => `<div>⚠ ${esc(a.msg)}</div>`).join("")}] : [],
      footHtml: esc(diskProg(K)),
    });
    const pubSec = diskPublicSection(K, domId);
    const tmSec = diskTreemapSection(K, domId);
    const byPersonCard = hasByPerson ? diskByPersonCard(K, me) : "";
    const myCard = me
      ? `<div class="card"><div class="chd wrap"><b>本人目录</b><span class="sm mut">只读</span></div>${diskOwner(me.name, false, {domain: domId})}</div>`
      : `<div class="card empty">${K.person ? `共享盘上暂无归属 ${esc(K.person)} 的目录。` : "共享盘上暂无本人目录。"}</div>`;
    return s + pubSec + tmSec + byPersonCard + myCard + diskMiscFold(K, domId);
  }
  const top = (k, n = 2) => K.owners.filter(o => o[k] > GIB / 20).sort((a, b) => b[k] - a[k]).slice(0, n).map(o => `${esc(o.name)} ${dGB(o[k])}`).join(" · ") || "没有明显增长";
  let s = domSwitch + storageOverviewCard({
    title: "容量总览",
    help: helpTip("disk_overview"),
    sub: `${esc(K.root)} · 每分钟读 df`,
    card: true,
    kpis: [
      {k: "已用", v: `${GB(df.used)}<small> / ${GB(df.total)} GiB</small>`, sub: `剩 ${GB(df.free)} GiB${eta != null ? `，按近 ${K.eta != null ? "24 小时" : "7 天"}的速度约 ${eta} 天满` : "，最近没在涨"}`, bad: df.free < K.warn_gb * GIB || (K.eta != null && K.eta < K.soon_days)},
      {k: "近 24 小时", v: `${dGB(K.d24)}<small> GiB</small>`, sub: top("d24"), bad: (K.alerts || []).some(a => a.key.startsWith("burst:"))},
      {k: "近 7 天", v: `${dGB(K.d7)}<small> GiB</small>`, sub: top("d7")},
      {k: "90 天没改过", v: `${GB(K.cold)}<small> GiB</small>`, sub: K.owners.filter(o => o.cold > GIB).sort((a, b) => b.cold - a.cold).slice(0, 2).map(o => `${esc(o.name)} ${GB(o.cold)}`).join(" · ") || "—"},
    ],
    barHtml: diskBar(K),
    banners: al.length ? [{kind: "alerts", html: al.map(a => `<div>⚠ ${esc(a.msg)}</div>`).join("")}] : [],
    footHtml: esc(diskProg(K)),
  });
  s += diskPublicSection(K, domId);
  s += diskTreemapSection(K, domId);
  const diskOwnerCell = (o, h) => {
    const dirsAll = (o.dirs || []).map(diskDirName).join("、");
    if (o.public) {
      const pubTip = `公共归属与系统目录${dirsAll ? "：" + dirsAll : ""}\n点开查看目录明细与调整归属`;
      const sub = diskPubDirsText(o.dirs, 4);
      return `<i class="dot" style="background:${DKC(o.name)}"></i> <b>${esc(o.name)}</b> <span class="badge b-pub nw" ${tip(pubTip)}>公共资源</span>${o.over ? ` <span class="badge b-bad nw" ${tip(`超过提醒线 ${o.limit} GiB`)}>超线</span>` : ""}${heatTag(h)}${sub ? `<div class="sm mut dk-pub-dirs" ${tip(dirsAll)}>${esc(sub)}</div>` : ""}`;
    }
    const dirTag = o.person ? "" : ` <span class="sm mut nw"${o.t0 == null ? "" : ` ${tip("不在人员名单里：按目录名列出；点开可以归给某人或「公共」")}`}>目录</span>`;
    return `<i class="dot" style="background:${DKC(o.name)}"></i> <b>${esc(o.name)}</b>${dirTag}${o.over ? ` <span class="badge b-bad nw" ${tip(`超过提醒线 ${o.limit} GiB`)}>超线</span>` : ""}${heatTag(h)}`;
  };
  const sortCol = ["b", "d24", "d7", "cold"].includes(DK_SORT.col) ? DK_SORT.col : "b";
  const sortDir = DK_SORT.dir >= 0 ? 1 : -1;
  const visOwners = K.owners.filter(o => o.t0 != null || o.pending > 0).slice().sort((a, b) => {
    const aNull = a.t0 == null ? 1 : 0, bNull = b.t0 == null ? 1 : 0;
    if (aNull !== bNull) return aNull - bNull;
    const diff = ((a[sortCol] || 0) - (b[sortCol] || 0)) * sortDir;
    return diff || ((b.b || 0) - (a.b || 0));
  });
  const maxB = Math.max(1, ...visOwners.map(o => o.b || 0));
  const sortTh = (col, lbl, cls = "") => {
    const on = sortCol === col;
    const aria = on ? (sortDir < 0 ? "descending" : "ascending") : "none";
    const arr = on ? (sortDir < 0 ? "↓" : "↑") : "↕";
    return `<th class="dk-sort${on ? " on" : ""}${cls ? " " + cls : ""}" aria-sort="${aria}"><button type="button" class="dk-th-btn" data-dksort="${col}">${lbl}<span class="dk-sarr" aria-hidden="true">${arr}</span></button></th>`;
  };
  const rows = visOwners.map(o => {
    const h = o.t0 == null ? null : diskHeat(o, burstOf(o.name, K), K);
    const hlKey = o.public ? "" : `owner:${o.name}`;
    const isHi = hlKey && STG_TM_HI === hlKey;
    const hlAttr = hlKey ? ` data-tm-hl="${esc(hlKey)}"` : "";
    const drwHref = DH.disk(o.name, domId);
    return o.t0 == null ? `<tr class="link${isHi ? " is-hl" : ""}" tabindex="0" data-drw="${esc(drwHref)}"${hlAttr}>
      <td>${diskOwnerCell(o, null)}</td>
      <td colspan="8" class="sm mut">还没扫（${o.pending} 个目录排着）</td></tr>` : `<tr class="link${h ? " heat-" + h.lv : ""}${isHi ? " is-hl" : ""}" tabindex="0" data-drw="${esc(drwHref)}"${hlAttr}>
      <td>${diskOwnerCell(o, h)}</td>
      <td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: 100 * o.b / maxB, bg: DKC(o.name)}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dk">${GB(o.b)}</span></div></td>
      <td class="r">${heatNum(h, dGB(o.d24))}</td><td class="r hide-sm">${heatNum(h, dGB(o.d7))}</td><td class="hide-sm">${mini(o.spark, DKC(o.name))}</td>
      <td class="r" ${tip("最后修改在 90 天以前的文件")}>${GB(o.cold)}</td><td class="r hide-sm">${o.n.toLocaleString()}</td><td class="r sm hide-sm">${ago(o.m)}</td>
      <td class="r sm mut" ${tip(o.pending ? `还有 ${o.pending} 个目录没扫` : "这人各目录里最久没重扫的那个")}>${o.pending ? `还差 ${o.pending} 个` : ago(o.t0)}</td></tr>`;
  }).join("");
  s += `<div class="card"><div class="chd wrap"><b>按人</b>${helpTip("disk_overview")}<span class="sm mut">单位 GiB · 点表头排序 · 点行看存储明细</span></div>
    <div class="scroll"><table class="dkp"><tr><th>人</th>${sortTh("b", "占用")}${sortTh("d24", "24 小时", "r")}${sortTh("d7", "7 天", "r hide-sm")}<th class="hide-sm">近 30 天</th>${sortTh("cold", "90 天没改", "r")}<th class="r hide-sm">文件数</th><th class="r hide-sm">最近修改</th><th class="r">统计于</th></tr>${rows}</table></div></div>`;
  s += diskMiscFold(K, domId);
  return s;
}
// 人员卡上的一行
function personDiskLine(n) {
  const K = diskDetailData();
  const o = diskOf(n, K);
  if (!o || (o.t0 == null && !(o.pending > 0))) return "";
  const total = o.t0 == null ? "待扫描" : `${GB(o.b)} GiB`;
  const title = `共享盘：${(o.dirs || []).map(diskDirName).join("、")}${o.pending ? `\n还有 ${o.pending} 个目录没扫` : ""}`;
  const alert = o.over ? '<span style="color:var(--bad)">超线</span>' : heatTag(diskHeat(o, burstOf(n, K), K));
  return `<div class="sm mut people-disk" ${tip(title)}>${alert ? alert + " · " : ""}共享盘 ${total}</div>`;
}
// 独立存储明细抽屉（#/disk-drw/<domain>/<id>[/<nodeId>]）：单一职责只展存储，绝不发起 /fleet/person/ 请求或混入服务器算力历史
function diskDrawer(d) {
  const domId = d?.domain || diskActiveDomainId(D.disk);
  const name = String(d?.id || "");
  const nodeId = String(d?.nodeId || "");
  if (LIVE && D.disk) ensureDiskDetail(domId);
  const K = diskDetailData(domId);
  const domObj = diskDomains(D.disk).find(x => x.domain_id === domId);
  const domLabel = diskDomainLabel(domObj || domId);
  const sub = `${domLabel}${K?.root ? ` · ${K.root}` : ""}`;
  const isAdm = isAdminView();
  const owner = diskOf(name, K);
  const inFleet = isAdm && !!(fops(false)?.people?.[name] || (owner?.person && (D.fleet?.holders || []).some(h => h.holder === name)));
  const foot = inFleet
    ? `<footer class="dft"><div class="rn"><a class="btn mini-btn" href="${esc(DH.person(name))}" data-drw="${esc(DH.person(name))}">去人员页看算力用量 →</a><button type="button" class="btn" data-dclose>关闭</button></div></footer>`
    : `<footer class="dft"><div class="rn"><button type="button" class="btn" data-dclose>关闭</button></div></footer>`;

  // 若指定了特定树节点（如叶子项目/资源节点），优先渲染或按需拉取服务端节点存储明细，不静默回退所属人员全部目录
  if (nodeId) {
    const liveHit = [...STG_TREE_CACHE.values()].map(rec => rec?.data).find(data => data?.domain_id === domId && (data.node?.node_id === nodeId || (data.children || []).some(c => c.node_id === nodeId)));
    const sameDom = !!(K && domId === diskDefaultDomainId(K));
    const node = liveHit?.node?.node_id === nodeId
      ? liveHit.node
      : (liveHit?.children || []).find(c => c.node_id === nodeId)
        || (!LIVE && sameDom && K?.tree?.nodes ? K.tree.nodes[nodeId] : null)
        || null;
    if (node) {
      const kpis = `<div class="kpis stg-drw-kpis">
        <div class="kpi"><div class="k">占用</div><div class="v">${node.b == null ? "待扫描" : esc(driveFmtBytes(node.b))}</div></div>
        <div class="kpi"><div class="k">24 小时</div><div class="v">${node.d24 != null ? esc(dGB(node.d24) + " GiB") : "—"}</div></div>
        <div class="kpi"><div class="k">7 天</div><div class="v">${node.d7 != null ? esc(dGB(node.d7) + " GiB") : "—"}</div></div>
        <div class="kpi"><div class="k">90 天未改</div><div class="v">${node.cold != null ? esc(driveFmtBytes(node.cold)) : "—"}</div></div>
      </div>`;
      const metaRows = [
        ["类型", node.kind || "目录"],
        ["文件数", node.n != null ? node.n.toLocaleString() : "—"],
        ["最近修改", node.m ? ago(node.m) : "—"],
        ["统计于", node.t ? ago(node.t) : "—"],
        ["覆盖度", node.coverage || "—"],
      ];
      return dHead(`<span class="fav" style="background:${DKC(owner?.name || name)};color:var(--on-acc,#fff)">${icon("db")}</span>`, esc(node.name || name), esc(sub))
        + `<div class="db">${dSec("占用摘要", kpis + kvHtml(metaRows))}</div>${foot}`;
    }
    if (LIVE && D.disk) {
      ensureDiskTree(domId, nodeId);
      const rec = STG_TREE_CACHE.get(`${domId}:${nodeId}`);
      const nodeBody = rec?.err
        ? `<div class="rn-err sm">节点明细加载失败：${esc(rec.err)} <button type="button" class="lnk" data-stg-retry="tree" data-dom="${esc(domId)}" data-nid="${esc(nodeId)}">重试</button></div>`
        : `<div class="empty">节点明细加载中…</div>`;
      return dHead(`<span class="fav" style="background:${DKC(owner?.name || name)};color:var(--on-acc,#fff)">${icon("db")}</span>`, esc(name || "存储明细"), esc(sub))
        + `<div class="db">${dSec("占用摘要", nodeBody)}</div>${foot}`;
    }
    return dHead(`<span class="fav" style="background:${DKC(owner?.name || name)};color:var(--on-acc,#fff)">${icon("db")}</span>`, esc(name || "存储明细"), esc(sub))
      + `<div class="db"><div class="empty">未找到该目录节点的存储明细。</div></div>${foot}`;
  }
  if (!K?.df && !(domObj?.kind === "local")) {
    return dHead(`<span class="fav">${icon("db")}</span>`, esc(name || "存储明细"), esc(sub)) + `<div class="db"><div class="empty">还没有存储数据。</div></div>`;
  }
  const canEdit = isAdm && !(LIVE && ME && !ME.admin);
  const kpis = owner ? `<div class="kpis stg-drw-kpis">
    <div class="kpi"><div class="k">占用</div><div class="v">${owner.t0 == null ? "待扫描" : esc(driveFmtBytes(owner.b))}</div><div class="s">${owner.t0 != null && K?.df?.total ? `占全盘 ${Math.round(100 * owner.b / K.df.total)}%` : (owner.pending ? `${owner.pending} 个目录待扫描` : "")}</div></div>
    <div class="kpi"><div class="k">24 小时</div><div class="v">${owner.t0 == null ? "—" : esc(dGB(owner.d24) + " GiB")}</div></div>
    <div class="kpi"><div class="k">7 天</div><div class="v">${owner.t0 == null ? "—" : esc(dGB(owner.d7) + " GiB")}</div></div>
    <div class="kpi"><div class="k">90 天未改</div><div class="v">${owner.t0 == null ? "—" : esc(driveFmtBytes(owner.cold))}</div><div class="s">${owner.t0 != null && owner.n != null ? `${owner.n.toLocaleString()} 个文件` : ""}</div></div>
  </div>` : "";
  const title = name ? `${name} 的存储` : "存储明细";
  const av = `<span class="fav" style="background:${DKC(name)};color:#fff">${icon("db")}</span>`;
  return dHead(av, esc(title), esc(sub))
    + `<div class="db">${kpis ? dSec("占用摘要", kpis) : ""}${dSec("目录明细", diskOwner(name, canEdit, {domain: domId}), owner ? `<span class="sm mut">${esc((owner.dirs || []).map(diskDirName).join("、"))}</span>` : "", "stg-dirs")}</div>${foot}`;
}
// 存储明细抽屉内的目录与归属管理（默认只读展示各目录名与占用，右上角「管理归属与提醒线」展开下拉与提醒线输入）
function diskOwner(n, manage = true, opts = {}) {
  const domId = opts.domain || diskActiveDomainId(D.disk);
  if (LIVE && D.disk) ensureDiskDetail(domId);
  const K = diskDetailData(domId), o = diskOf(n, K), edit = manage && canOps(), compactSummary = !!opts.compactSummary;
  if (!K?.df) return `<div class="empty">还没有存储数据。</div>`;
  const managing = edit && !!FDK.manage;
  const manageBtn = edit
    ? `<button type="button" class="btn mini-btn" data-dkmanage="1" aria-expanded="${managing}">${managing ? "收起管理" : "管理归属与提醒线"}</button>`
    : "";
  const lim = managing ? `<div class="row" style="gap:6px;margin-top:8px"><span class="sm mut">提醒线</span><input id="dklim" class="fld-in" style="width:80px" value="${esc(FDK.limit ?? o?.limit ?? "")}" placeholder="不设" inputmode="decimal" autocomplete="off">
      <span class="sm mut">GiB</span>${fopBtn("dklim", "保存")}<span class="sm mut">超过只在页面上标红、记事件，不弹通知</span></div>` : "";
  if (!o) {
    return `${edit ? `<div class="row wrap" style="margin-bottom:6px"><span class="sm mut">${o?.limit ? `提醒线 ${o.limit} GiB` : ""}</span><span class="sp"></span>${manageBtn}</div>` : ""}<div class="empty">存储中暂无归到 ${esc(n)} 的目录。</div>${lim}${fErr()}`;
  }
  const names = [...new Set([...(K.names || []), "公共"])];
  const pubSet = new Set((Array.isArray(K.public_dirs) ? K.public_dirs : []).map(x => String(x).toLowerCase()));
  const isDefPub = d => pubSet.has(String(d).toLowerCase());
  const own = d => {
    if (!managing) return "";
    const cur = K.owners_set?.[d] || "";
    const defLbl = isDefPub(d) ? "默认（公共）" : "按名字（缺省）";
    const opts = [{value: "", label: defLbl}];
    if (isDefPub(d) && !names.includes(d)) {
      opts.push({value: d, label: `单独列出（${d}/）`});
    }
    if (cur && !names.includes(cur) && !(isDefPub(d) && cur === d)) {
      opts.push({value: cur, label: cur});
    }
    for (const m of names) {
      opts.push({value: m, label: m});
    }
    const fmKey = "dkown:" + d;
    return filterMenu({
      key: fmKey,
      value: cur,
      active: !!cur,
      allLabel: defLbl,
      options: opts,
      open: popIs("menu:fm:" + fmKey, ""),
      ariaLabel: `${d}/ 归给谁`,
      cls: "fm-sm",
      attrs: `data-dkown="${esc(d)}"`,
    });
  };
  const hasUnits = Array.isArray(o.units);
  const dirBytes = d => {
    if (!hasUnits) return null;
    let sum = 0, hit = false;
    for (const u of o.units) {
      if (u.b == null) continue;
      const up = String(u.u ?? "");
      const matched = d === "." ? (up === "." || up === "") : (up === d || up.startsWith(d + "/"));
      if (matched) { sum += u.b; hit = true; }
    }
    return hit ? sum : null;
  };
  const units = hasUnits ? o.units.map(u => { const h = u.b == null ? null : diskHeat(u, false, K);
    return `<tr${h ? ` class="heat-${h.lv}"` : ""}><td class="sm" ${tip([u.u, ...(u.top || []).map(([k, b]) => `${k}  ${GB(b)} GiB`)].join("\n"))}><code>${esc(u.u).replaceAll("/", "/<wbr>")}</code>${u.err ? ` <span style="color:var(--bad)" ${tip(u.err)}>出错</span>` : ""}${heatTag(h)}</td>
      ${u.b == null ? `<td class="r mut">还没扫</td><td></td><td></td><td></td>` : `<td class="r">${GB(u.b)}</td><td class="r">${heatNum(h, dGB(u.d24))}</td><td class="r">${GB(u.cold)}</td><td class="r sm">${ago(u.m)}</td>`}
      <td class="r sm mut" ${u.s != null ? tip(`扫了 ${u.s} 秒；下次 ${ts(u.due)}`) : ""}>${u.t ? ago(u.t) : "—"}</td></tr>`; }).join("") : "";
  const pendNote = o.pending ? `<span class="mut">（还有 ${o.pending}${hasUnits ? ` / ${o.units.length}` : ""} 个目录没扫，数字只算扫过的）</span>` : "";
  const body = hasUnits
    ? `<div class="scroll" style="margin-top:6px"><table class="dku"><tr><th>目录</th><th class="r">占用</th><th class="r">24 小时</th><th class="r">90 天没改</th><th class="r">最近修改</th><th class="r">统计于</th></tr>${units}</table></div>
      <div class="sm mut" style="margin-top:4px">单位 GiB；悬停目录名看全名与最大子项</div>`
    : `<div class="empty">${D.disk?.detail_omitted && LIVE ? (DISK_DET.err ? "目录明细取不到：" + esc(DISK_DET.err) : "目录明细加载中…") : "暂无目录明细。"}</div>`;
  if (compactSummary) {
    const pendLine = pendNote ? `<div class="sm" style="margin-bottom:4px">${pendNote}</div>` : "";
    return `${pendLine}${body}`;
  }
  const limTag = o.limit && !managing ? ` · 提醒线 ${o.limit} GiB` : "";
  const dirsHtml = managing
    ? `<div class="dk-manage-box">${o.dirs.map(d => `<div class="row sm" style="gap:6px;margin-bottom:4px"><code>${esc(d === "." ? "（根目录下的文件）" : d + "/")}</code>${d === "." ? "" : `<span class="mut">归给</span>${own(d)}`}</div>`).join("")}${lim}</div>`
    : `<div class="dk-dir-chips">${o.dirs.map(d => {
      const b = dirBytes(d), lbl = d === "." ? "（根目录下的文件）" : d + "/";
      return `<span class="chip"><code>${esc(lbl)}</code>${b != null ? ` <span class="mut num">${GB(b)} GiB</span>` : ""}</span>`;
    }).join("")}</div>`;
  return `<div class="row wrap dk-own-hd"><div class="sm">占 <b>${GB(o.b)} GiB</b>（全盘的 ${Math.round(100 * o.b / K.df.total)}%）· 24 小时 ${dGB(o.d24)} · 7 天 ${dGB(o.d7)} · 90 天没改过 ${GB(o.cold)} GiB · ${o.n.toLocaleString()} 个文件${limTag}${pendNote}${heatTag(diskHeat(o, burstOf(n, K), K))}</div>${manageBtn ? `<span class="sp"></span>${manageBtn}` : ""}</div>
    ${dirsHtml}${body}${fErr()}`;
}
async function diskSet(body) {
  const domId = body?.domain || route().drw?.domain || diskActiveDomainId(D.disk);
  const payload = domId && domId !== STG_LEGACY_DOMAIN ? {...body, domain: domId} : body;
  try {
    await fleetPost("disk", payload);
    FDK = body.dir ? {manage: !!FDK.manage} : {};
    diskInvalidateLiveCaches(domId);
    await collectNow(true);
  } catch (e) { FERR = e.message || String(e); render(false); }
}
// 独立主机的本地工作盘（#114）：h.work_disk（disk.host_work_disk 生成，唯一实现）。
// 持久保存、不会随续租清空，且 labmon 绝不自动删除 projects/ 下的产物与日志；仅标出 14 天闲置可回收目录。
function workDiskBar(wd, thin = false) {
  if (!wd?.total) return "";
  const T = wd.total / GIB, P = gb => Math.max(0, Math.min(100, 100 * gb / T));
  const projs = Object.entries(wd.projects || {}).sort((a, b) => (b[1].b || 0) - (a[1].b || 0));
  const common = (wd.dirs || []).filter(d => !d.p && COMMON.has(d.name));
  const rest = (wd.dirs || []).filter(d => !d.p && !COMMON.has(d.name));
  const sumB = xs => xs.reduce((a, d) => a + (d.b || 0), 0);
  const segs = projs.map(([p, v]) => seg(P((v.b || 0) / GIB), color(p), `${p}：${GB(v.b)} GiB${v.d24 ? `（24 小时 ${dGB(v.d24)}）` : ""}`, thin ? "" : p));
  const cb = sumB(common);
  if (cb > 0) segs.push(seg(P(cb / GIB), "var(--faint)", `公共目录 ${GB(cb)} GiB（${common.map(d => d.name).join("、")}）`, thin ? "" : "公共"));
  const rb = sumB(rest);
  if (rb > 0) segs.push(seg(P(rb / GIB), "var(--muted)", `工作盘其他目录 ${GB(rb)} GiB`, thin ? "" : "其他"));
  const diskUsed = Math.max(0, (wd.total - (wd.free || 0)) / GIB), workUsed = (wd.work_b || 0) / GIB;
  const outside = Math.max(0, diskUsed - workUsed);
  if (outside > 0.1) segs.push(seg(P(outside), "color-mix(in srgb, var(--muted) 45%, var(--soft))", `盘上其他文件 ${g1(outside)} GiB（工作根目录之外，不扫描）`, thin ? "" : "盘上其他", "hatch"));
  let marks = "";
  if (wd.stop_gb > 0 && wd.stop_gb < T) marks += `<b style="left:${100 - P(wd.stop_gb)}%" ${tip(`剩余低于 ${wd.stop_gb} GiB 触发磁盘闸门暂停放新任务`)}></b>`;
  else if (wd.warn_gb > 0 && wd.warn_gb < T) marks += `<b style="left:${100 - P(wd.warn_gb)}%" ${tip(`剩余低于 ${wd.warn_gb} GiB 告警`)}></b>`;
  return segBar(segs, {cls: `bar ${thin ? "thin" : "big"}`, style: "flex:1", marks});
}
let WCLEAN_MSG = null, WCLEAN_T = 0, WCLEAN_SEQ = 0;
const wcleanMsg = (host, msg) => { WCLEAN_MSG = {host, msg}; clearTimeout(WCLEAN_T); WCLEAN_T = setTimeout(() => { WCLEAN_MSG = null; render(false); }, 30000); };
// 独立主机本地工作盘清理（POST /api/worker/clean，#241）：先 dry_run 预览 .tmp/{cache,jobs} 清单与体积，再二次确认 yes: true 清理；绝不触碰 projects/
function cleanProjectsOf(h) {
  const own = ME?.own || [];
  const pref = own.filter(p => h?.work_disk?.projects?.[p] || h?.status?.storage?.local?.[p]);
  return pref.length ? [...pref, ...own.filter(p => !pref.includes(p))] : own;
}
function canWorkClean(h) {
  if (!LIVE || !ME?.write || !h?.standalone) return false;
  if (ME.admin) return true;
  return canUseHost(h.id) && cleanProjectsOf(h).length > 0;
}
function workCleanPop(h, where = "block") {
  if (!canWorkClean(h)) return "";
  const off = !h.worker_up || !!h.error;
  if (off) return `<button type="button" class="btn mini-btn" disabled ${tip("worker 未运行或主机离线，无法清理缓存")}>预览清理缓存</button>`;
  const key = `${h.id}:${where}`, open = popIs("wclean", key);
  const btn = `<button type="button" class="btn mini-btn" data-wclean="open" data-host="${esc(h.id)}" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}" ${tip("先预览可释放的临时缓存项数与体积，确认后再清理；不会触碰项目产物与日志")}>预览清理缓存</button>`;
  let body = "", go = "";
  if (open) {
    const projs = ME.admin ? [] : cleanProjectsOf(h);
    const pick = projs.length > 1
      ? `<div class="field" style="margin:6px 0"><span class="sm mut">项目</span><div class="seg form-seg" role="radiogroup" aria-label="选择清理项目">${projs.map(p => `<button type="button" role="radio" aria-checked="${POP.project === p}" class="${POP.project === p ? "on" : ""}" data-wclean="proj" data-host="${esc(h.id)}" data-where="${esc(where)}" data-p="${esc(p)}" ${POP.busy ? "disabled" : ""}>${esc(p)}</button>`).join("")}</div></div>`
      : projs.length === 1 ? `<div class="sm mut" style="margin:4px 0">范围：项目 <code>${esc(POP.project)}</code></div>` : "";
    const status = POP.busy && !POP.out ? `<div class="sm mut" style="margin:6px 0">正在扫描可清理的临时缓存…</div>`
      : POP.out ? `<pre style="margin:6px 0;max-height:180px;overflow:auto;font-size:11px;white-space:pre-wrap">${esc(POP.out)}</pre>` : "";
    const scope = ME.admin ? "此主机全部项目的" : `项目 <code>${esc(POP.project)}</code> 的`;
    const ack = POP.hasTargets && !POP.busy ? `<label class="ack"><input type="checkbox" data-pack ${POP.ack ? "checked" : ""}><span>我已核对上方清空范围，确认删除不可恢复</span></label>` : "";
    body = `<b>清理 ${esc(hostShort(h))} 自管缓存</b>${pick}${status}
      <div class="rn-note">清空范围：${scope}临时缓存与单任务临时目录。删除后不可恢复；单任务临时目录会跳过在跑任务，但共享缓存会直接删除（若在跑任务正读取缓存将受影响），绝不触碰项目产物与日志。</div>
      ${ack}${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`;
    go = `<button type="button" class="btn pri dz" data-wclean="go" data-host="${esc(h.id)}" data-where="${esc(where)}" ${POP.busy || !POP.hasTargets || !POP.ack ? "disabled" : ""}>${POP.busy && POP.running ? "清理中…" : "确认清理"}</button>`;
  }
  return popConfirm(btn, open, body, go, true);
}
async function wcleanFetch(host, key, project, yes) {
  const seq = ++WCLEAN_SEQ;
  if (!popIs("wclean", key)) return;
  POP.busy = true; POP.running = yes; POP.err = null; POP.project = project || null;
  if (!yes) { POP.out = null; POP.hasTargets = false; POP.ack = false; }
  render(false);
  try {
    const body = {host, ...(project ? {project} : {}), ...(yes ? {yes: true} : {dry_run: true})};
    const r = await postJSON("api/worker/clean", body);
    const j = await r.json().catch(() => ({}));
    if (!popIs("wclean", key) || WCLEAN_SEQ !== seq) return;
    if (!r.ok || (j.rc != null && j.rc !== 0)) throw new Error(j.error || (j.err || j.out || "").trim() || ("HTTP " + r.status));
    const out = (j.out || "").trim();
    if (yes) {
      wcleanMsg(host, out || "已完成自管缓存清理");
      POP = null;
      return collectNow(true);
    }
    POP.busy = false; POP.running = false; POP.out = out || "没有可清理的自管缓存或已结束单格临时目录";
    POP.hasTargets = !!out && !/没有可清理的/.test(out);
  } catch (e) {
    if (!popIs("wclean", key) || WCLEAN_SEQ !== seq) return;
    POP.busy = false; POP.running = false; POP.err = e.message || String(e);
  }
  render(false);
}
function wcleanAct(act, d = {}) {
  const host = d.host || "", where = d.where || "block", h = D.hosts.find(x => x.id === host);
  if (!h || !canWorkClean(h) || !h.worker_up || h.error) return;
  const key = `${host}:${where}`;
  if (act === "open") {
    const same = popIs("wclean", key);
    popToggle("wclean", key, {busy: false, running: false, project: ME.admin ? null : cleanProjectsOf(h)[0] || null, out: null, err: null, hasTargets: false});
    if (same) return render(false);
    return wcleanFetch(host, key, POP.project, false);
  }
  if (act === "proj") {
    if (!popIs("wclean", key) || POP.busy) return;
    const p = d.p || "";
    if (!cleanProjectsOf(h).includes(p)) return;
    return wcleanFetch(host, key, p, false);
  }
  if (act === "go") {
    if (!popIs("wclean", key) || POP.busy || !POP.hasTargets || !POP.ack) return;
    return wcleanFetch(host, key, POP.project, true);
  }
}
function workDiskBlock(wd, h) {
  if (!wd) return `<div class="empty">还没读到这台独立主机的本地工作盘（等待 worker 下一轮上报）。</div>`;
  const gateOn = !!(wd.disk_gate?.on || h?.status?.disk_gate?.on);
  const gate = gateOn ? `<span class="badge b-bad">磁盘闸门已触发：暂停放新任务</span>` : "";
  const quota = wd.quota_gb ? ` · 软配额 ${wd.quota_gb} GiB` : "";
  const wbText = wd.work_b != null ? `${GB(wd.work_b)} GiB` : "待扫描";
  const head = `<div class="sm" style="margin-bottom:6px">本地工作盘 <code>${esc(wd.root)}</code>：工作区 <b>${wbText}</b>，整盘剩 <b style="${wd.low || gateOn ? "color:var(--bad)" : ""}">${GB(wd.free)}</b> / ${GB(wd.total)} GiB${quota}（预警 ${wd.warn_gb} GiB / 停止线 ${wd.stop_gb} GiB）${gate ? " " + gate : ""}</div>
    <div class="sm mut" style="margin-bottom:6px">本地工作盘数据持久保存，不会随续租清空；labmon 绝不自动删除 <code>projects/</code> 下的产物与日志。14 天未修改且无活跃队列的大目录会标注「可回收」。</div>`;
  const reclaimSet = new Set((wd.reclaimable || []).map(x => x.u));
  const dirs = [...(wd.dirs || [])].sort((a, b) => (b.b || 0) - (a.b || 0));
  const rows = dirs.map(d => {
    const rec = reclaimSet.has(d.u);
    const lbl = d.p ? `<span class="dot" style="background:${color(d.p)}"></span> <code>${esc(d.u).replaceAll("/", "/<wbr>")}</code>` : `<code>${esc(d.u).replaceAll("/", "/<wbr>")}</code>`;
    return `<tr><td class="sm">${lbl}${rec ? ` <span class="badge b-warn" ${tip("超过 14 天未修改、占用 ≥ 1 GiB 且无活跃队列，请确认后手动清理")}>可回收</span>` : ""}</td>
      <td class="r">${G(d.b)}</td><td class="r">${d.d24 != null ? dGB(d.d24) : "—"}</td><td class="r sm">${d.m ? ago(d.m) : "—"}</td></tr>`;
  }).join("");
  const localCache = h.status?.storage?.local || {};
  const cacheBytes = Object.values(localCache).reduce((a, v) => a + (v.cache || 0) + (v.scratch || 0), 0);
  const cleanBtn = workCleanPop(h, "block");
  const msg = WCLEAN_MSG?.host === h.id ? `<div class="rn-state" style="margin-top:6px">${esc(WCLEAN_MSG.msg)}</div>` : "";
  const foot = `<div class="row wrap" style="margin-top:6px;gap:8px;align-items:center"><span class="sm mut">自管缓存与单格临时：${G(cacheBytes)}（仅清自管缓存，不动项目产物与日志）${wd.pending ? ` · 还有 ${wd.pending} 个目录待扫` : ""}</span>${cleanBtn}</div>${msg}`;
  return head + workDiskBar(wd, false)
    + (rows ? `<div class="scroll" style="margin-top:8px"><table class="dku wdt"><tr><th>工作目录</th><th class="r">大小</th><th class="r">24 小时</th><th class="r">最近修改</th></tr>${rows}</table></div>` : `<div class="empty" style="margin-top:6px">工作目录下还没有已统计的子目录。</div>`)
    + foot;
}
// 独立主机个人归属与管理权前端唯一判断（#481/#483，与后端 users.can_manage_host 严格对齐）：
// 个人独立机严格仅机主本人有管理权（被共享管理员一律无管理权）；公共固定机仅管理员有管理权
const isPersonalStandalone = h => !!(h?.standalone && (h.host_kind === "personal" || h.host_kind === "owner_shared" || !!h.owner));
const isOwnStandalone = h => !!(h?.standalone && ME?.name && h.owner && h.owner.toLowerCase() === ME.name.toLowerCase());
const isOtherPersonalStandalone = h => isPersonalStandalone(h) && !isOwnStandalone(h);
const canEditExt = h => !!(h?.standalone && LIVE && ME && !isOtherPersonalStandalone(h) && (ME.admin ? canOps() : ME.write && isOwnStandalone(h)));
// 本人名下独立外部主机可自助启停 worker（#483，不限内网入口）；管理员仍受原内网 + deploy/admin 规则约束且对他人个人机无权
const canCtrlOwnExtWorker = h => !!(h && !isEphemeralHost(h) && isOwnStandalone(h) && LIVE && ME && !ME.admin && (ME.write || ME.account));
// 主机页手动拉起 worker（POST /api/worker/start，#445、#483、#481）：与后端双路径鉴权严格对齐
let WSTART_BUSY = null, WSTART_MSG = null, WSTART_ERR = null, WSTART_T = 0;
const canStartWorker = h => !!(h && !isEphemeralHost(h) && !needsKa(srvForHost(h)) && hostSupports(h, "worker_ctrl").ok && !h.worker_up && LIVE && ME && !isOtherPersonalStandalone(h) && (
  (ME.admin && ME.entry === "lan" && (ME.scopes?.includes("deploy") || ME.scopes?.includes("admin")))
  || canCtrlOwnExtWorker(h)
));
function workerStartSpec(h) {
  if (!canStartWorker(h)) return null;
  const busy = WSTART_BUSY === h.id, off = !!(h.error || h.lan_off);
  const tipTxt = off ? (h.lan_off ? "看板当前不在内网，暂无法启动 worker" : `主机当前不可达（${h.error}），连上后可启动 worker`)
    : "调用看板拉起这台主机的 labmon_worker（手动停用过也会恢复）";
  return {
    busy,
    disabled: busy || off,
    btnLabel: busy ? "启动中…" : "启动 worker",
    menuLabel: busy ? "启动中…" : "拉起 worker",
    attrs: `data-wstart="${esc(h.id)}"`,
    tip: tipTxt,
  };
}
function workerStartBtn(h) {
  const sp = workerStartSpec(h);
  if (!sp) return "";
  return `<button type="button" class="btn mini-btn pri" ${sp.attrs} ${sp.disabled ? "disabled" : ""} ${tip(sp.tip)}>${sp.btnLabel}</button>`;
}
function workerStartMenuItem(h) {
  const sp = workerStartSpec(h);
  if (!sp) return null;
  return {label: sp.menuLabel, ico: "play", disabled: sp.disabled, attrs: sp.attrs, tip: sp.tip};
}
async function startWorkerAct(hid) {
  const h = (D.hosts || []).find(x => x.id === hid);
  if (!h || !canStartWorker(h) || h.error || h.lan_off || WSTART_BUSY) return;
  if (POP?.k?.startsWith("menu:")) popClose();
  WSTART_BUSY = hid; WSTART_MSG = null; WSTART_ERR = null;
  render("keep");
  try {
    const r = await postJSON("api/worker/start", {host: hid});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (j.rc && j.rc !== 0) {
      const tail = String(j.out || "").trim().split("\n").filter(Boolean).pop() || `启动失败（退出码 ${j.rc}）`;
      WSTART_ERR = {host: hid, m: tail};
    } else {
      WSTART_MSG = {host: hid, m: "已启动 worker，正在刷新状态…"};
      clearTimeout(WSTART_T);
      WSTART_T = setTimeout(() => { WSTART_MSG = null; render(false); }, 15000);
      await collectNow(true);
    }
  } catch (e) {
    WSTART_ERR = {host: hid, m: e.message || String(e)};
  } finally {
    WSTART_BUSY = null;
    render("keep");
  }
}
// 临时主机单向远程安全停止（POST /api/ephemeral/<id>/stop，#288）：主机详情页与「我的 Colab」共用唯一实现
let EPH_STOP_MSG = null, EPH_STOP_ERR = null, EPH_STOP_T = 0;
function canStopEphemeral(h) {
  if (!LIVE || !ME?.write || !isEphemeralHost(h) || !h.worker_up) return false;
  if (ME.admin) return true;
  return !!(h.project && (ME.own || []).includes(h.project));
}
function ephStopPop(h, where = "host", label = "停止实例") {
  if (!canStopEphemeral(h)) return "";
  if (h.want_stop) {
    return `<button type="button" class="btn mini-btn" disabled ${tip("已下发停止指令，实例将在 30 秒内触发优雅终止并尝试释放运行时")}>已下发停止，30 秒内生效</button>`;
  }
  const key = `${h.id}:${where}:${h.instance_id || ""}`, open = popIs("eph-stop", key);
  const btn = `<button type="button" class="btn mini-btn danger" data-ephstop="open" data-host="${esc(h.id)}" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}">${esc(label)}</button>`;
  const body = open ? `<b>停止临时实例 ${esc(h.label || h.id)}？</b>
    <div class="rn-note">将向该实例下发远程停止指令：30 秒内会通知训练进程优雅终止并等待保存检查点，上报完成后自动尝试释放运行时实例止损。</div>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}` : "";
  const go = `<button type="button" class="btn pri dz" data-ephstop="go" data-host="${esc(h.id)}" data-where="${esc(where)}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "下发中…" : "确认停止"}</button>`;
  return popConfirm(btn, open, body, go, true);
}
async function ephStopAct(act, d = {}) {
  const host = d.host || "", where = d.where || "host", h = (D.hosts || []).find(x => x.id === host);
  if (!h || !canStopEphemeral(h) || h.want_stop) return;
  const key = `${host}:${where}:${h.instance_id || ""}`;
  if (act === "open") {
    popToggle("eph-stop", key, {busy: false, err: null, route: location.hash});
    EPH_STOP_ERR = null;
    return render(false);
  }
  if (act === "go" && popIs("eph-stop", key) && !POP.busy) {
    const pop = POP;
    pop.busy = true; pop.err = null; render(false);
    try {
      const r = await postJSON(`api/ephemeral/${encodeURIComponent(host)}/stop`, {instance_id: h.instance_id || undefined});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      const cur = (D.hosts || []).find(x => x.id === host && x.instance_id === h.instance_id) || h;
      cur.want_stop = true;
      cur.stop_by = j.stop_by || ME?.name || null;
      cur.stop_at = j.stop_at || Date.now() / 1000;
      if (POP === pop) popClose();
      EPH_STOP_ERR = null;
      EPH_STOP_MSG = {host, where, m: j.msg || "已下发停止，30 秒内生效"};
      clearTimeout(EPH_STOP_T);
      EPH_STOP_T = setTimeout(() => { EPH_STOP_MSG = null; render(false); }, 30000);
      render(false);
      if (ME?.admin) collectNow(true); else poll();
    } catch (e) {
      if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); }
      else EPH_STOP_ERR = {host, where, m: e.message || String(e)};
      render(false);
    }
  }
}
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
  const badgeLabel = releasing ? "释卡待确认" : lostRun ? "意外掉线" : (st.detail || st.label);
  const note = releasing
    ? (e?.error || "释卡未确认，实例可能仍在计费，请核对 colab stop")
    : released
      ? (e?.release_reason || "已正常释放")
      : (e?.error || "已离线");
  const endVerb = releasing ? "进入释卡待确认" : "结束";
  return {st, lostRun, releasing, released, badgeCls, badgeLabel, tip: st.tip, note, endVerb};
}
const endedAlerts = () => (D.ephemeral_ended || []).filter(e => e?.releasing || ephEndedLost(e))
  .map(e => ({to: "user", msg: e.releasing
    ? `${ephemeralSpec(e)} 临时实例（${pname(e.project)}）释卡待确认：${e.error || "实例可能仍在计费，请核对 colab stop"}`
    : `${ephemeralSpec(e)} 临时实例（${pname(e.project)}）意外掉线：${e.error || "失联超时"}`}));
function ephEndedRows(es, where) {
  const now = D.generated || Date.now() / 1000;
  return `<div class="ulist colab-inst-list">${es.map(e => {
    const m = ephEndedMeta(e, now), up = ephemeralUptime(e, now), rt = ephemeralRateHtml(e, "");
    const projHtml = e.project ? ` <span class="sm mut">· ${visibleProject(e.project) ? `<a href="#/p/${encodeURIComponent(e.project)}">${esc(e.project)}</a>` : esc(e.project)}</span>` : "";
    const lost = (e.lost_jobs || []).map(j => `${esc(j.id)}${j.artifact_dir ? `（产物 <code>${esc(j.artifact_dir)}</code>）` : ""}`).join("、");
    const nameTip = `实例 ${e.id}${e.instance_id ? `（${e.instance_id}）` : ""}\n关掉的实例开不回来，再要卡重新抢；用量按规格记在「我的 Colab → 近期使用情况」`;
    return `<div class="urow sm-row"><div class="u">${icon("cloud")}<div class="t">
      <b ${tip(nameTip)}>${esc(ephemeralSpec(e))}</b> <span class="badge ${m.badgeCls}" ${tip(m.tip)}>${esc(m.badgeLabel)}</span>${projHtml}
      <div class="sm mut" ${tip(up.tip)}>${up.html}${rt ? ` · ${rt}` : ""}${e.down_at ? ` · ${tsNear(e.down_at)} ${m.endVerb}` : ""} · ${esc(m.note)}</div>
      ${lost ? `<div class="sm eph-lost">中断的任务：${lost}</div>` : ""}</div></div>
      <div class="acts">${ephCleanPop(e, where, "清除")}</div></div>`;
  }).join("")}</div>`;
}
// 一段「刚结束的临时实例」：标题、清除全部、反馈与列表（总览与「我的 Colab」共用；总览的折叠标题已写了名字与个数，title=false 时只留中断数）
function ephEndedSec(es, where, title = true) {
  if (!es.length) return "";
  const relN = es.filter(e => e?.releasing).length;
  const lostN = es.filter(ephEndedLost).length;
  const parts = [];
  if (relN) parts.push(`<span style="color:var(--warn)">${relN} 个释卡待确认</span>`);
  if (lostN) parts.push(`<span style="color:var(--bad)">${lostN} 个中断了任务</span>`);
  const tagHtml = parts.join("，");
  const headText = relN === es.length ? "释卡待确认的临时实例" : "刚结束的临时实例";
  return `<div class="row wrap" style="gap:8px;align-items:center;margin-bottom:6px">${title ? `<b class="sm">${headText}</b><span class="sm mut">${es.length} 个${tagHtml ? `，${tagHtml}` : ""}</span>` : tagHtml ? `<span class="sm">${tagHtml}</span>` : ""}
      <span class="sm mut" ${tip("关掉的临时实例开不回来，不再作为主机显示；释卡待确认实例需核实已停止后才可清理；已释放的留 1 小时，中断了任务的留 24 小时。用量按规格记在「我的 Colab → 近期使用情况」")}>ⓘ</span><span class="sp"></span>${ephCleanAllPop(es, where)}</div>
    ${EPH_CLEAN_MSG?.where === where ? `<div class="rn-state">${esc(EPH_CLEAN_MSG.m)}</div>` : ""}
    ${EPH_CLEAN_ERR?.where === where ? `<div class="rn-err">${esc(EPH_CLEAN_ERR.m)}</div>` : ""}
    ${ephEndedRows(es, where)}`;
}
// 旧的主机地址（#/host/<已结束实例>）与抽屉已结束态共用
function ephEndedCard(e, where = "host") {
  const isDrw = where === "host-drw";
  const foot = `<div class="sm mut" style="margin-top:6px">再要卡请重新申请；这次的用量记在 <a href="#/colab">Colab池</a>。${isDrw ? "" : ` <a href="#/colab">返回 Colab池</a>`}</div>`;
  const hd = e?.releasing
    ? `<b>这台临时实例释卡待确认</b><span class="sm mut">实例可能仍在计费，请先核实已停止</span>`
    : `<b>这台临时实例已结束</b><span class="sm mut">关掉的实例开不回来，不再作为主机显示</span>`;
  return `<div class="card"><div class="chd wrap">${hd}</div>
    <div style="padding:${isDrw ? "0" : "0 14px 12px"}">${ephEndedSec([e], where, false)}${foot}</div></div>`;
}
// 清除刚结束临时实例的记录（POST /api/ephemeral/cleanup，#366）：只删看板上的状态与曲线文件，保留 30 天用量
let EPH_CLEAN_MSG = null, EPH_CLEAN_ERR = null, EPH_CLEAN_T = 0;
function canCleanEphemeral(e) {
  if (!LIVE || !ME?.write || !e?.project || e?.releasing) return false;
  if (ME.admin) return true;
  return (ME.own || []).includes(e.project);
}
function ephCleanPop(e, where = "host", label = "清除") {
  if (!canCleanEphemeral(e)) return "";
  const key = `${e.id}:${where}`, open = popIs("eph-clean", key);
  const btn = `<button type="button" class="btn mini-btn" data-ephclean="open" data-host="${esc(e.id)}" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}">${esc(label)}</button>`;
  const body = open ? `<b>清除这条 ${esc(ephemeralSpec(e))} 临时实例记录？</b>
    <div class="rn-note">只从看板移除这条已结束记录（实例 ${esc(e.id)} 的状态与曲线文件），<b>保留 30 天用量历史</b>。</div>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}` : "";
  const go = `<button type="button" class="btn pri" data-ephclean="go" data-host="${esc(e.id)}" data-where="${esc(where)}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "清除中…" : "确认清除"}</button>`;
  return popConfirm(btn, open, body, go, true);
}
function ephCleanAllPop(es, where = "home") {
  const cands = (es || []).filter(canCleanEphemeral);
  if (cands.length < 2) return "";
  const key = `all:${where}`, open = popIs("eph-clean", key);
  const btn = `<button type="button" class="btn mini-btn" data-ephclean="open-all" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}">全部清除（${cands.length}）</button>`;
  const body = open ? `<b>清除全部刚结束的临时实例记录？</b>
    <div class="rn-note">移除你有权管理的项目下所有已结束临时实例的看板记录，在线实例不动，<b>保留 30 天用量历史</b>。</div>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}` : "";
  const go = `<button type="button" class="btn pri" data-ephclean="go-all" data-where="${esc(where)}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "清除中…" : "确认清除"}</button>`;
  return popConfirm(btn, open, body, go, true);
}
async function ephCleanAct(act, d = {}) {
  const host = d.host || "", where = d.where || "host";
  const isAll = act === "open-all" || act === "go-all";
  const key = isAll ? `all:${where}` : `${host}:${where}`;
  if (act === "open" || act === "open-all") {
    let instId = "";
    if (!isAll) {
      const e = (D.ephemeral_ended || []).find(x => x.id === host);
      if (!e || !canCleanEphemeral(e)) return;
      instId = e.instance_id || "";
    }
    popToggle("eph-clean", key, {busy: false, err: null, instId});
    EPH_CLEAN_ERR = null;
    return render(false);
  }
  if ((act === "go" || act === "go-all") && popIs("eph-clean", key) && !POP.busy) {
    const pop = POP;
    pop.busy = true; pop.err = null; render(false);
    try {
      const payload = isAll ? {} : (pop.instId ? {host_id: host, instance_id: pop.instId} : {host_id: host});
      const r = await postJSON("api/ephemeral/cleanup", payload);
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      const removed = new Set(j.removed || (isAll ? [] : [host]));
      if (removed.size && Array.isArray(D.ephemeral_ended)) {
        D.ephemeral_ended = D.ephemeral_ended.filter(x => !removed.has(x.id));
      }
      if (POP === pop) popClose();
      EPH_CLEAN_ERR = null;
      EPH_CLEAN_MSG = {where, m: j.msg || "已清除临时实例记录"};
      clearTimeout(EPH_CLEAN_T);
      EPH_CLEAN_T = setTimeout(() => { EPH_CLEAN_MSG = null; render(false); }, 15000);
      const curHost = /^#\/host\/([^/?#]+)/.exec(location.hash || "");
      if (curHost && removed.has(decodeURIComponent(curHost[1]))) {
        nav("#/hosts");
      } else {
        render(false);
      }
      if (ME?.admin) collectNow(true); else poll();
    } catch (e) {
      if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); }
      else EPH_CLEAN_ERR = {where, m: e.message || String(e)};
      render(false);
    }
  }
}
function depsTable(h) {
  const deps = h.status?.local?.jobs || [], miss = missW(h);
  if (!deps.length && !miss.length) return `<div class="empty">没有待跑任务声明本地依赖（清单行尾 needs=）。</div>`;
  return `<div class="scroll"><table class="deptbl"><tr class="m-hd"><th>任务</th><th class="r">文件</th><th class="r">大小</th><th>续租后</th></tr>
    ${miss.map(w => `<tr class="dep-miss"><td>${projCell(w)} <b>${esc(w.name)}</b></td><td colspan="2" class="sm mut">缺文件，挡在队首</td><td><span class="badge b-bad">缺文件</span></td></tr>`).join("")}
    ${deps.map(j => `<tr><td>${esc(j.project)} <b>${esc(j.job)}</b></td><td class="r" ${tip(j.files.join("\n"))}>${j.files.length}</td><td class="r num">${G(j.bytes)}</td>
      <td>${j.heal ? `<span class="badge b-mute" ${tip(j.how === "redo" ? "命令会先 [ -f … ] || 重新生成" : "needs= 写了共享盘主副本：放行前先拷到本地盘" + (j.how === "copy" ? "" : "，没有主副本的重新生成"))}>${esc(healText([j]))}</span>`
        : `<span class="badge b-bad" ${tip("续租完先不恢复放行，等你处理")}>会失败</span>`}</td></tr>`).join("")}</table></div>`;
}
// 主机页「队列」的一行（只读）：项目、清单（限定卡）、状态；按项目换到别的主机、不用这台在项目的「管理」抽屉里（#121、#133）
function queueRow(h, q) {
  const x = regOf(h.id), L = x ? regLeft(x, q, D.projects.find(p => p.id === q.project)) : null, gp = regGpus(q);
  return `<tr><td>${projCell(q)}</td><td class="sm">${esc(q.root)}/<b>${esc(q.jobs)}</b>${gp ? ` <span class="chip">卡 ${esc(gp)}</span>` : ""}</td>
    <td class="sm nw">${L ? regState(L) : q.empty ? regState({idle: true}) : ""}</td></tr>`;
}
// 单机「记录」折叠选项卡唯一实现（#780）：hostPage 与 hostDrawer 共用，默认折叠按需懒渲染
function hostRecTabs(h) {
  const st = h.status, evTab = {id: "events", name: "事件", note: recNote({host: h.id}, 40), body: () => recSlice({host: h.id}, 40)};
  if (!st) return [evTab];
  const canQ = !isEphemeralHost(h) && hostSupports(h, "queue").ok, isLoc = isLocalDiskHost(h);
  const done = (h.done || []).slice(-15).reverse(), ho = st.overrides || [], qs = st.queues || [], tags = Object.entries(st.limits?.tags || {});
  const deps = st.local?.jobs || [];
  const tabs = [{id: "done", name: "最近跑完", note: done.length ? `${ts(done[0].t1)} ${esc(done[0].name || "")}` : "无", body: () => doneTable(done.map(r => ({...r, h})), false)}, evTab];
  if (canQ) {
    tabs.push(
      {id: "ovr", name: "临时指令", note: [ho.length ? `${ho.length} 条` : "无", ...tags.map(([k, v]) => `${esc(k)} ≤ ${v}`)].join("，"), body: () => ovrTable(ho.map(o => ({...o, h})), false)},
      {id: "queues", name: "队列", note: nOf(qs.length), body: () => (qs.length ? `<div class="scroll"><table class="qtbl">${qs.map(q => queueRow(h, q)).join("")}</table></div>` : `<div class="empty">没有登记队列。</div>`)
        + (qs.length && LIVE ? `<div class="sm mut" style="margin-top:6px">按项目换到别的主机、不用这台，在项目页的「管理」里。</div>` : "")},
      {id: "deps", name: "本地依赖", note: deps.length ? `${deps.length} 格` : "无", body: () => depsTable(h)},
      {id: "lw", name: isLoc ? "本地工作盘" : "本地盘",
        note: isLoc ? (h.work_disk ? (h.work_disk.disk_gate?.on || h.status?.disk_gate?.on ? "已暂停放行" : `剩 ${GB(h.work_disk.free)} GiB${(h.work_disk.reclaimable || []).length ? ` · ${h.work_disk.reclaimable.length} 处可回收` : ""}`) : "无")
          : (h.lw?.ok ? `labmon 之外 ${g1(h.lw.user)} GiB` : h.lw ? "测不准" : "无"),
        body: () => isLoc ? workDiskBlock(h.work_disk, h)
          : lwBlock(hostLw(h), {started: st.info?.started, loc: st.storage?.local, why: "worker 还没扫到：限速轮流扫，开机或借来后头一轮要一会儿"})});
    if (!(LIVE && ME && !ME.admin)) tabs.push(
      {id: "log", name: "worker 日志", note: h.log.length ? `${Math.min(40, h.log.length)} 行` : "无", body: () => h.log.length ? `<pre>${esc(h.log.slice(-40).join("\n"))}</pre>` : `<div class="empty">没有日志。</div>`});
  }
  return tabs;
}
function hostPage(id) {
  const h = D.hosts.find(x => x.id === id);
  if (!h) {
    const e = (D.ephemeral_ended || []).find(x => x.id === id);
    return e ? ephEndedCard(e) : `<div class="card empty">没有这台主机（可能已归还，或是已结束的临时实例）。<a href="#/hosts">返回主机页</a></div>`;
  }
  const st = h.status, canQ = !isEphemeralHost(h) && hostSupports(h, "queue").ok;
  let s = alertBox(alertsOf(h), ST.get("agal", false)) + hostCard(h, {mode: "page", where: "host"}) + (!isEphemeralHost(h) && hostSupports(h, "platform_renew").ok ? renewCard(h) : "");
  const opL = hostOpLabel(h);
  if (!st) return s + `<div class="card empty">${esc(h.error && opL ? `${opL}，平台操作期间暂时连不上，完成后自动恢复。` : h.error || h.status_error || "这台主机上还没有 worker 状态。")}</div>` + recCard("host", hostRecTabs(h));
  s += (canQ ? adoptCard(h) : "") + resCard(h);
  s += tasksCard([h], jobsOf(h).map(j => ({...j, h})), (st.waiting || []).map(w => ({...w, h})), false);
  s += recCard("host", hostRecTabs(h));
  return s;
}
