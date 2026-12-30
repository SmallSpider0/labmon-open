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
const dirList = rs => rs.slice(0, 6).map(r => `${r.name} ${g1(r.gb)} GiB`).join("\n") + (rs.length > 6 ? `\n${t("disk.dir_list_more", {count: rs.length})}` : "");
function sharedBar(x, thin) {
  const P = gb => 100 * gb / x.dk.total;
  const segs = Object.entries(x.byP).map(([p, rs]) => seg(P(x.sum(rs)), color(p), `${p}：${g1(x.sum(rs))} GiB\n${dirList(rs)}`, thin ? "" : p));
  if (x.common.length) segs.push(seg(P(x.sum(x.common)), "var(--faint)", t("disk.shared_common_tip", {gb: g1(x.sum(x.common)), dirs: dirList(x.common)}), thin ? "" : t("disk.shared_common_lbl")));
  if (x.rest.length) segs.push(seg(P(x.sum(x.rest)), "var(--muted)", t("disk.shared_rest_tip", {gb: g1(x.sum(x.rest)), dirs: dirList(x.rest)}), thin ? "" : t("disk.shared_rest_lbl")));
  const oc = "color-mix(in srgb, var(--muted) 45%, var(--soft))";          // 别人的用量淡一些，突出我们自己的
  segs.push(x.others == null ? seg(P(Math.max(0, x.used - x.ours)), oc, t("disk.shared_others_unknown_tip", {gb: g1(Math.max(0, x.used - x.ours)), pending: x.pending ? t("disk.shared_others_pending_part", {count: x.pending}) : ""}), "", "hatch")
    : seg(P(x.others), oc, t("disk.shared_others_tip", {gb: g1(x.others)}), thin ? "" : t("disk.shared_others_lbl"), "hatch"));
  const marks = x.dk.warn_gb ? `<b style="left:${100 - P(x.dk.warn_gb)}%" ${tip(t("disk.warn_below_tip", {gb: x.dk.warn_gb}))}></b>` : "";
  return segBar(segs, {cls: `bar ${thin ? "thin" : "big"}`, style: "flex:1", marks});
}
const G = b => b == null ? "—" : b >= GIB ? g1(b / GIB) + " GiB" : Math.round(b / 2 ** 20) + " MiB";

/* ---------- 共享盘（组内服务器 · 共享盘、人员卡与抽屉）：D.disk 是按人汇总好的；各人的颜色记在看板里，不随排名变 ---------- */
// HTTP 轻量化视图下（D.disk.detail_omitted: true，#528）owners[].units 与 30 天 hist 经 api/disk/detail.json 按需拉取并按 D.generated 缓存刷新
let DISK_DET = {d: null, gen: null, busy: false, err: null, errGen: null, req: 0, domain: ""};
let STG_DOMAIN = "";
let STG_PUB_FILTER = "all";
let STG_PUB_Q = "";
let STG_PUB_EXP = {datasets: false, weights: false, envs: false};
let STG_TM_DEPTH = 2;
let STG_TM_MODE = "owner";
let STG_TM_VIEW = "split";
let STG_TM_ZOOM = [];
let STG_TM_SEL = "";
let STG_TM_OPEN = new Set();
let STG_TM_HI = "";
let STG_TREE = {key: "", gen: null, data: null, busy: false, err: null, errGen: null, req: 0};
let STG_PUB = {key: "", gen: null, data: null, busy: false, err: null, errGen: null, req: 0};
let STG_CLEAN_MSG = null, STG_CLEAN_ERR = null, STG_CLEAN_T = 0;
let STG_CLEAN_DRAFT = null;
let STG_PUB_CACHE = new Map();
let STG_TREE_CACHE = new Map();
let STG_DET_CACHE = new Map();
const stgPubCatLabel = cat => ({datasets: t("disk.cat_datasets"), weights: t("disk.cat_weights"), envs: t("disk.cat_envs")}[cat] || "");
const STG_PUB_DEFAULT_LIMIT = 8;
const STG_TREE_CHILD_LIMIT = 20;
const STG_CLEAN_DAYS = [7, 14, 21, 30];
const stgCoverageNote = () => t("disk.coverage_note");
const stgCoopNote = () => t("disk.coop_note");
const stgExtPubTip = () => t("disk.ext_pub_tip");
const stgExtTreeTip = () => t("disk.ext_tree_tip");
const stgExtUserTip = () => t("disk.ext_user_tip");
const stgExtPartialNote = () => t("disk.ext_partial_note");
const stgSymlinkTip = () => t("disk.symlink_tip");
const diskExtBadge = (tipTxt = stgExtPubTip(), label = t("common.external_drive")) => `<span class="badge b-mute tag-sm stg-ext-badge nw" ${tip(tipTxt)}>${esc(label)}</span>`;
const diskSymlinkBadge = () => `<span class="badge b-mute tag-sm stg-sym-badge nw" ${tip(stgSymlinkTip())}>${esc(t("disk.symlink_badge"))}</span>`;
function diskPubSizeHtml(r, cls) {
  if (r?.symlink && !r?.external) return diskSymlinkBadge();
  return `<span class="num nw ${cls}">${esc(r?.b == null ? t("disk.pending_scan") : driveFmtBytes(r.b))}</span>`;
}
function diskNodeExtTip(node, isPublic = false) {
  if (isPublic) return stgExtTreeTip();
  return stgExtUserTip() + (node?.partial ? stgExtPartialNote() : "");
}
function diskPersonExtBadgeHtml(node) {
  if (node?.kind !== "person") return "";
  const extB = Number(node.ext_b) || 0;
  const part = !!node.ext_partial;
  if (!(extB > 0 || part)) return "";
  const label = extB > 0
    ? t("disk.ext_badge_size", {size: driveFmtBytes(extB), part: part ? t("disk.ext_badge_part_suffix") : ""})
    : t("disk.ext_badge_scanning");
  return diskExtBadge(stgExtUserTip() + (part ? stgExtPartialNote() : ""), label);
}
function diskExtSizeCellHtml(node, isPublic = false) {
  const extTip = diskNodeExtTip(node, isPublic);
  const part = !isPublic && node?.partial ? `<span class="stg-ext-part nw">${esc(t("disk.scanning"))}</span>` : "";
  return `<span class="num nw mut" ${tip(extTip)}>${esc(driveFmtBytes(node?.b))}</span>${part}`;
}
function diskOwnerColor(name, isPerson = false) {
  if (!name) return "var(--muted)";
  const known = DKC(name);
  if (known !== "var(--muted)") return known;
  return isPerson ? poolMemColor(name) : "var(--muted)";
}
function diskTreeNodeCompare(a, b) {
  const aExt = a?.external ? 1 : 0;
  const bExt = b?.external ? 1 : 0;
  if (aExt !== bExt) return aExt - bExt;
  const aB = Number(a?.b) || 0;
  const bB = Number(b?.b) || 0;
  if (!aExt && ((aB <= 0) !== (bB <= 0))) return aB <= 0 ? 1 : -1;
  if (bB !== aB) return bB - aB;
  const aExtB = Number(a?.ext_b) || 0;
  const bExtB = Number(b?.ext_b) || 0;
  if (bExtB !== aExtB) return bExtB - aExtB;
  return String(a?.name || "").localeCompare(String(b?.name || ""));
}
function diskNodeRoleTag(node, isExt = false, localProject = false) {
  if (isExt) return "";
  if (localProject && node?.kind === "directory" && node.name === ".tmp 缓存" && node.b > 0 &&
      (node.b >= 20 * 1024 ** 3 || (node.m > 0 && (D.generated || Date.now() / 1000) - node.m > 14 * 86400))) {
    return diskExtBadge(t("common.disk_tmp_cache_review_tip"), t("common.disk_tmp_cache_review"));
  }
  if (node?.kind === "project") return `<span class="badge b-mute tag-sm nw">${esc(t("disk.role_project"))}</span>`;
  return "";
}
const STG_PAGE_LIMIT = 100;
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
  if (id === STG_LEGACY_DOMAIN) return t("disk.domain_default_shared");
  if (id.startsWith("local:")) {
    const hid = id.slice(6);
    const h = (D.hosts || []).find(x => x.id === hid);
    return t("disk.domain_local", {host: h ? hostShort(h) : hid});
  }
  return dm?.label || id;
}
function diskSelectDomain(nextId) {
  if (!nextId || nextId === STG_DOMAIN) return;
  STG_DOMAIN = String(nextId);
  STG_TM_ZOOM = [];
  STG_TM_SEL = "";
  STG_TM_OPEN = new Set();
  STG_TM_HI = "";
  STG_PUB_FILTER = "all";
  STG_PUB_Q = "";
  STG_PUB_EXP = {datasets: false, weights: false, envs: false};
  STG_CLEAN_DRAFT = null;
  const cachedDet = STG_DET_CACHE.get(STG_DOMAIN);
  if (cachedDet) DISK_DET = {...cachedDet};
  else DISK_DET = {d: null, gen: null, busy: false, err: null, errGen: null, req: DISK_DET.req, domain: STG_DOMAIN};
  const cachedTree = diskTreeCacheGet(STG_DOMAIN, "", STG_TM_DEPTH);
  STG_TREE = cachedTree ? {...cachedTree} : {key: "", gen: null, data: null, busy: false, err: null, errGen: null, req: STG_TREE.req};
  const cachedPub = STG_PUB_CACHE.get(STG_DOMAIN);
  STG_PUB = cachedPub ? {...cachedPub} : {key: "", gen: null, data: null, busy: false, err: null, errGen: null, req: STG_PUB.req};
  if (LIVE) {
    ensureDiskDetail(STG_DOMAIN);
    ensureDiskTree(STG_DOMAIN, "", STG_TM_DEPTH);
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
function diskTreeDepthNorm(depth) {
  const n = Number(depth);
  return n === 1 || n === 3 ? n : 2;
}
function diskTreeCacheKey(domId, nodeId = "", depth = STG_TM_DEPTH) {
  return `${domId}:${nodeId || ""}:d${diskTreeDepthNorm(depth)}`;
}
function diskTreeCacheGet(domId, nodeId = "", minDepth = 1) {
  const want = diskTreeDepthNorm(minDepth);
  const exact = STG_TREE_CACHE.get(diskTreeCacheKey(domId, nodeId, want));
  if (exact?.data) return exact;
  for (let d = 3; d >= want; d--) {
    const rec = STG_TREE_CACHE.get(diskTreeCacheKey(domId, nodeId, d));
    if (rec?.data) return rec;
  }
  return exact || STG_TREE_CACHE.get(`${domId}:${nodeId || ""}`) || null;
}
function ensureDiskTree(domId = "", nodeId = "", depth = STG_TM_DEPTH) {
  if (!LIVE || !D.disk) return;
  const dom = domId || diskActiveDomainId(D.disk);
  const effDepth = diskTreeDepthNorm(depth);
  const cKey = diskTreeCacheKey(dom, nodeId, effDepth);
  const gen = D.generated;
  for (let d = 3; d >= effDepth; d--) {
    const sup = STG_TREE_CACHE.get(diskTreeCacheKey(dom, nodeId, d));
    if (sup && (sup.busy || (sup.data && sup.gen === gen))) return;
  }
  const cur = STG_TREE_CACHE.get(cKey);
  if (cur && (cur.busy || cur.gen === gen || (cur.err && cur.errGen === gen))) return;
  setTimeout(() => loadDiskTree(dom, nodeId, {depth: effDepth}));
}
async function loadDiskTree(domId, nodeId = "", {depth = STG_TM_DEPTH, append = false, force = false} = {}) {
  if (!LIVE || !D.disk) return;
  const gen = D.generated;
  const effDepth = diskTreeDepthNorm(depth);
  const cKey = diskTreeCacheKey(domId, nodeId, effDepth);
  const prevRec = STG_TREE_CACHE.get(cKey) || {key: cKey, gen: null, data: null, busy: false, err: null, errGen: null, req: 0, depth: effDepth};
  if (prevRec.busy) return;
  if (!append && !force && (prevRec.gen === gen || (prevRec.err && prevRec.errGen === gen))) return;
  const offset = append && Array.isArray(prevRec.data?.children) ? prevRec.data.children.length : 0;
  const seq = ++STG_TREE.req;
  const rec = {key: cKey, gen: prevRec.gen, data: prevRec.data, busy: true, err: null, errGen: null, req: seq, depth: effDepth};
  STG_TREE_CACHE.set(cKey, rec);
  const eKey = `disk:tree:${cKey}`;
  if (!rec.data || force) etagClear(eKey);
  let changed = false;
  try {
    const qs = new URLSearchParams({
      domain: domId,
      limit: String(STG_PAGE_LIMIT),
      offset: String(offset),
      sort: "size",
      depth: String(effDepth),
    });
    if (effDepth > 1) qs.set("child_limit", String(STG_TREE_CHILD_LIMIT));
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
      const nextDesc = body.descendants && typeof body.descendants === "object" ? body.descendants : {};
      if (append && rec.data && Array.isArray(rec.data.children)) {
        const merged = diskMergeByKey(rec.data.children, body.children, x => x?.node_id);
        rec.data = {
          ...body,
          node: body.node || rec.data.node,
          children: merged,
          descendants: {...(rec.data.descendants || {}), ...nextDesc},
          total: body.total != null ? Number(body.total) : (rec.data.total ?? merged.length),
          offset: body.offset != null ? Number(body.offset) : offset,
          remaining_count: body.remaining_count != null ? Math.max(0, Number(body.remaining_count)) : Math.max(0, (body.total ?? merged.length) - merged.length),
        };
      } else {
        rec.data = {
          ...body,
          descendants: nextDesc,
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
const diskDirName = d => d === "." ? t("disk.root_files") : d + "/";
const diskPubDirsText = (dirs, max = 4) => {
  const xs = (dirs || []).map(diskDirName);
  if (!xs.length) return "";
  const sep = t("disk.list_sep");
  return xs.length > max ? t("disk.list_more", {items: xs.slice(0, max).join(sep), count: xs.length}) : xs.join(sep);
};
const diskOf = (n, K = diskDetailData()) => (K?.owners || []).find(o => o.name === n);
const diskSelfOwners = K => {
  const os = Array.isArray(K?.owners) ? K.owners : [];
  return {
    me: os.find(o => o && !o.public) || null,
    pub: os.find(o => o && o.public) || null,
  };
};
const ago = tsVal => tsVal ? t("disk.ago", {dur: dur(D.generated - tsVal)}) : "—";
// 共享盘增长的关注档（#108，按人表、人员卡、抽屉里的各目录共用）：照近 24 小时与近 7 天里快的那个速度，多少天占满剩余；
// HEAT_HI 天内或这人的暴涨告警在（burst:）记「暴涨」，HEAT_MID 天内且每天至少涨 1 GiB 记「在涨」，其余不标。配色用 --heat，不借告警红
const HEAT_HI = 7, HEAT_MID = 30;
function diskHeat(x, burst = false, K = diskDetailData()) {
  const free = K?.df?.free, d7 = (x.d7 || 0) / 7, r = Math.max(x.d24 || 0, d7), days = free > 0 && r > 0 ? free / r : null;
  const lv = burst || (days != null && days < HEAT_HI) ? "hi" : days != null && days < HEAT_MID && r >= GIB ? "mid" : null;
  if (!lv) return null;
  const why = [
    t("disk.heat_why_rates", {d24: dGB(x.d24), d7: dGB(x.d7)}),
    days != null ? t("disk.heat_why_eta", {
      win: r > (x.d24 || 0) ? t("disk.heat_win_7d") : t("disk.heat_win_24h"),
      rate: g1(r / GIB),
      days: days < 1 ? t("disk.heat_days_lt1") : Math.round(days),
      free: GB(free),
    }) : "",
    burst ? t("disk.heat_why_burst") : "",
    t("disk.heat_why_rule", {hi: HEAT_HI, mid: HEAT_MID}),
  ].filter(Boolean).join("\n");
  return {lv, txt: lv === "hi" ? t("disk.heat_hi") : t("disk.heat_mid"), why};
}
const heatTag = h => h ? ` <span class="heat ${h.lv}" ${tip(h.why)}>${h.ic ?? (h.lv === "hi" ? "⇈" : "↑")}${h.txt}</span>` : "";
const heatNum = (h, v) => `<span class="${h ? "heat-n " + h.lv : ""}">${v}</span>`;
const burstOf = (n, K = diskDetailData()) => (K?.alerts || []).some(a => a.key === "burst:" + n);

/* ---------- 本地盘开机以来的新写入（#149）：L 是 fleet.local_writes 算好的（GiB；自用与借来的主机 h.lw，组内服务器与组内页的自用主机 x.lw）。
   续租、关机、换人会清空它。画法与共享盘同一套：分段条 seg、斜纹是 labmon 之外的，关注档用 heatTag / heatNum 与 --heat ---------- */
const lwOut = L => (L?.user || 0) + (L?.shm || 0);          // labmon 之外的新写入加容器私有的 /dev/shm：门槛（risk）与提醒说的都是它
const lwPath = p => p.endsWith("/.") ? t("disk.lw_here_suffix", {path: p.slice(0, -2) || "/"}) : p;    // 一、二级目录本层的文件记成 <目录>/.
// 过门槛（risk）时的一句话（同 fleet.lw_text，口径相同）：写了多少、大头在哪、verb 会清空
function lwText(L, verb = t("common.renew")) {
  if (!L?.risk) return "";
  const top = (L.scan?.top || []).slice(0, 3).map(x => lwPath(x[0])).join(t("disk.list_sep"));
  return t("disk.lw_text", {gb: g1(lwOut(L)), top: top ? t("disk.lw_top_wrap", {top}) : "", verb});
}
// 关注档：labmon 之外写的过门槛记 hi（组内卡片、主机页、抽屉的小标与数字）
const lwHeat = L => L?.risk ? {lv: "hi", ic: "", txt: t("disk.lw_heat_txt", {gb: g1(lwOut(L))}), why: lwText(L, t("disk.lw_verb_all"))} : null;
// labmon 之外的各段：扫出的目录一段一段（过门槛用 --heat，否则灰），其余几处、没分到目录的淡一些；P 把 GiB 换成条上的百分比；shm 带上 /dev/shm 一段
function lwSegs(L, P, shm = false) {
  const sc = L.scan, hot = L.risk ? "var(--heat)" : "var(--muted)", pale = `color-mix(in srgb, ${hot} 45%, var(--soft))`;
  const segs = (sc?.top || []).map(([p, g, m]) => seg(P(g), hot, t("disk.lw_seg_written", {path: lwPath(p), size: G(g * GIB), mod: m ? t("disk.lw_seg_mod", {ago: ago(m)}) : ""}), lwPath(p).split("/").filter(Boolean).pop() || "/", "hatch"));
  if (sc?.more?.[1] > 0) segs.push(seg(P(sc.more[1]), pale, t("disk.lw_seg_more", {count: sc.more[0], size: G(sc.more[1] * GIB)}), "", "hatch"));
  const rest = L.user - (sc?.b || 0);
  if (rest > 0.05) segs.push(seg(P(rest), pale, sc ? t("disk.lw_seg_unassigned", {size: G(rest * GIB)}) : t("disk.lw_seg_unscanned", {size: G(rest * GIB)}), "", "hatch"));
  if (shm && L.shm) segs.push(seg(P(L.shm), hot, t("disk.lw_seg_shm", {size: G(L.shm * GIB)}), "/dev/shm", "hatch"));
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
    if (v.cache) segs.push(seg(P(v.cache / GIB), color(p), t("disk.lw_bar_cache_tip", {project: p, size: G(v.cache)}), p));
    if (v.scratch) segs.push(seg(P(v.scratch / GIB), color(p), t("disk.lw_bar_scratch_tip", {project: p, size: G(v.scratch)}), "", "resv"));
    m += (v.cache + v.scratch) / GIB;
  }
  if ((L.own || 0) - m > 0.05) segs.push(seg(P(L.own - m), "var(--faint)", t("disk.lw_bar_own_tip", {size: G((L.own - m) * GIB)})));
  if (L.ok) segs.push(...lwSegs(L, P, whole));
  else segs.push(seg(P(L.user), "var(--line)", t("disk.lw_bar_non_overlay_tip", {size: G(L.user * GIB)})));
  return segBar(segs, {cls: "bar big", style: whole ? "margin:6px 0" : "flex:1"});
}
// 资源行右边的数字：已用 / 总量，labmon 之外的（过门槛用 --heat）
const lwVal = L => `${g1(L.used)} / ${Math.round(L.total)} GiB${L.ok ? `<span class="mut">${t("disk.lw_val_outside", {val: heatNum(lwHeat(L), g1(L.user))})}</span>` : `<span class="mut">${esc(t("disk.lw_val_inaccurate"))}</span>`}`;
Object.defineProperty(globalThis, "LW_TIP", {get: () => t("disk.lw_tip"), configurable: true});
// 明细（组内服务器抽屉的「本地盘」、主机页的「本地盘」选项卡共用）：按写的总量画的总量条（lwBar whole，宽窄看得出大头）＋ 目录表（大小、最近写入）、
// 扫描进度与没扫的原因。o.started：容器启动时刻（扫的起点晚于它的是借来的主机，只数借来以后的）；o.why：还没扫时的原因；o.loc：worker 的 storage.local
function lwBlock(L, o = {}) {
  if (!L) return `<div class="empty">${esc(t("disk.lw_empty"))}</div>`;
  if (!L.ok) return `<div class="empty">${esc(t("disk.lw_non_overlay", {used: g1(L.used), total: Math.round(L.total)}))}</div>`;
  const sc = L.scan, hh = lwHeat(L);
  const since = sc?.since && o.started && sc.since > o.started + 60 ? t("disk.lw_since_ts", {ts: ts(sc.since)}) : t("disk.lw_since_boot");
  const head = `<div class="sm">${t("disk.lw_head", {
    used: g1(L.used),
    outside: heatNum(hh, g1(L.user) + " GiB"),
    own: L.own != null ? t("disk.lw_head_own", {own: g1(L.own)}) : "",
    shm: L.shm ? t("disk.lw_head_shm", {shm: g1(L.shm)}) : "",
    heat: heatTag(hh),
  })}</div>`;
  const dot = (c, lbl, k = "") => `<span><span class="dot ${k}" style="background:${c}"></span>${lbl}</span>`, loc = Object.entries(o.loc || {});
  const bar = L.used + (L.shm || 0) > 0.001 ? lwBar(L, o.loc, true) + `<div class="legend">${loc.filter(([, v]) => v.cache).map(([p]) => dot(color(p), esc(t("disk.lw_legend_cache", {project: p})))).join("")}
    ${loc.some(([, v]) => v.scratch) ? dot("var(--muted);opacity:.4", esc(t("disk.lw_legend_scratch"))) : ""}${dot(L.risk ? "var(--heat)" : "var(--muted)", esc(t("disk.lw_legend_outside", {hot: L.risk ? t("disk.lw_legend_hot_note") : ""})), "hatch")}<span>${esc(t("disk.lw_legend_hover"))}</span></div>` : "";
  const rows = (sc?.top || []).map(([p, g, m]) => `<tr><td class="sm"><code>${esc(lwPath(p)).replaceAll("/", "/<wbr>")}</code></td><td class="r">${G(g * GIB)}</td><td class="r sm">${ago(m)}</td></tr>`).join("")
    + (sc?.more?.[0] ? `<tr><td class="sm mut">${esc(t("disk.lw_row_more", {count: sc.more[0]}))}</td><td class="r">${G(sc.more[1] * GIB)}</td><td></td></tr>` : "");
  const st = !sc ? o.why || t("disk.lw_st_none")
    : [sc.err === "nofind" ? t("disk.lw_st_nofind") : "",
       sc.partial ? t("disk.lw_st_partial") : "",
       sc.pending ? t("disk.lw_st_pending", {count: sc.pending}) : "",
       sc.t ? t("disk.lw_st_scanned", {ago: ago(sc.t)}) : ""].filter(Boolean).join(t("disk.semi_sep"));
  return head + bar + (rows ? `<div class="scroll"><table class="dku lwt"><tr><th>${esc(t("disk.lw_tbl_dir", {since}))}</th><th class="r">${esc(t("disk.col_size"))}</th><th class="r">${esc(t("disk.lw_col_written"))}</th></tr>${rows}</table></div>` : "")
    + `<div class="sm mut" style="margin-top:4px">${esc(st)}</div>`;
}
// 主机页上的（资源行、「本地盘」选项卡）：借来的主机续租是对方的事，不标关注档
const hostLw = h => h.borrow && h.lw ? {...h.lw, risk: false} : h.lw;
// 借来的主机归还前（跑完就还、现在停的确认）：借用期间 labmon 目录之外新写的（worker 只数借来以后的）。归还只删 /tmp/labmon，
// 这些留在对方那边、我们拿不到（同 borrow.wrote_note 的口径，不到 1 MiB 不说）；对方原有的不在这里列（续租对方的服务器时列）
function lwLeft(h, who) {
  const sc = h?.lw?.scan;
  if (!sc || sc.b * GIB < 2 ** 20) return "";
  const top = sc.top.slice(0, 3).map(x => lwPath(x[0])).join(t("disk.list_sep"));
  return `<div class="pop-w">${t("disk.lw_left_note", {size: G(sc.b * GIB), top: top ? t("disk.lw_left_top", {top: esc(top)}) : "", who: esc(who)})}</div>`;
}
// 统计进度（主机页、共享盘页的说明）
const diskProg = K => (K.pending
  ? t("disk.disk_prog_pending", {scanner: K.scanner || "—", pending: K.pending, units: K.units, now: K.now ? t("disk.disk_prog_now", {dir: K.now.slice((K.root || "").length + 1)}) : ""})
  : t("disk.disk_prog_done", {scanner: K.scanner || "—", at: ts(K.at)}))
  + (K.yield ? t("disk.disk_prog_yield", {reason: K.yield}) : "");
// 统一容量走势折线图（#690 U3b / Q17，共享盘 30 天小曲线 mini 与 Colab Google Drive 容量走势共用唯一实现）：
// pts: [[tSec, val], ...]；compact=true 为行内 70x16 迷你折线，compact=false 为带数值与起止日期的宽幅折线块
function storageTrendSvg(pts, opts = {}) {
  const v = (Array.isArray(pts) ? pts : []).filter(p => Array.isArray(p) && p[0] != null && p[1] != null && Number.isFinite(Number(p[1])));
  const compact = opts.compact !== false;
  const fmt = opts.fmt || (x => `${g1(x)} GiB`);
  const c = opts.color || "var(--accent)";
  if (v.length < 2) {
    return compact
      ? `<span class="sm mut nw">${esc(t("disk.trend_collecting_mini"))}</span>`
      : `<div class="sm mut storage-trend-empty">${esc(t("disk.trend_collecting"))}</div>`;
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
  const coords = v.map(([tsVal, val]) => [
    padX + (w - 2 * padX) * (Number(tsVal) - t0) / spanX,
    yOf(Number(val)),
  ]);
  const xy = coords.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const tipStr = `${ts(t0)} ${fmt(vals[0])} → ${ts(t1)} ${fmt(vals[vals.length - 1])}`
    + (compact ? "" : t("disk.trend_tip_range", {lo: fmt(lo), hi: fmt(hi), count: v.length}));
  if (compact) {
    return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" ${tip(tipStr)}><polyline fill="none" stroke="${c}" stroke-width="1.5" points="${xy}"/></svg>`;
  }
  const first = coords[0], last = coords[coords.length - 1];
  const area = `${first[0].toFixed(1)},${(h - 1).toFixed(1)} ${xy} ${last[0].toFixed(1)},${(h - 1).toFixed(1)}`;
  const dotX = (100 * last[0] / w).toFixed(2), dotY = (100 * last[1] / h).toFixed(2);
  const delta = vals[vals.length - 1] - vals[0];
  const deltaTxt = Math.abs(delta) >= 0.05 ? t("disk.trend_delta", {val: `${delta > 0 ? "+" : ""}${g1(delta)}`}) : "";
  return `<div class="storage-trend" data-storage-trend="1">
    <div class="storage-trend-hd sm"><span class="mut">${esc(opts.label || t("disk.trend_label"))}</span><span class="num">${esc(fmt(vals[0]))} → <b>${esc(fmt(vals[vals.length - 1]))}</b><span class="mut">${esc(deltaTxt)}</span></span></div>
    <div class="storage-trend-plot">
      <svg class="storage-trend-svg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="${esc(opts.label || t("disk.trend_aria"))}" ${tip(tipStr)}>
        <polygon fill="${c}" opacity="0.12" points="${area}"/>
        <polyline fill="none" stroke="${c}" stroke-width="1.8" vector-effect="non-scaling-stroke" points="${xy}"/>
      </svg>
      <span class="storage-trend-dot" aria-hidden="true" style="left:${dotX}%;top:${dotY}%;background:${c}"></span>
    </div>
    <div class="storage-trend-ft sm mut"><span>${esc(tsMD(t0))}</span><span>${esc(t("disk.trend_ft_range", {lo: fmt(lo), hi: fmt(hi)}))}</span><span>${esc(tsMD(t1))}</span></div>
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
// strip=true 为存储页 v2 顶部紧凑容量带形态（一行指标 + 进度条 + 可选告警/扫描提示）
function storageOverviewCard({
  title, sub = "", badges = "", help = "", extra = "",
  kpis = [], barHtml = "", banners = [], trendHtml = "",
  breakdownTitle = "", breakdownCols = [], breakdownRows = [],
  footHtml = "", emptyHtml = "", card = true, cls = "",
  strip = false, stripMainHtml = "", stripStatsHtml = "",
} = {}) {
  if (strip) {
    const bannerHtml = (banners || []).filter(Boolean).map(b => {
      if (b.kind === "ext") return b.html;
      if (b.kind === "alerts") return `<div class="stg-ov-alerts sm">${b.html}</div>`;
      if (b.kind === "note") return `<div class="sm mut stg-ov-scan">${b.html}</div>`;
      return `<div class="storage-banner sb-${esc(b.kind || "info")} sm">${b.html}</div>`;
    }).join("");
    return `<section class="card stg-ov-strip${cls ? " " + cls : ""}" data-storage-card="card">
      <div class="stg-ov-top">
        <div class="stg-ov-main">${title ? `<b class="stg-ov-ttl">${esc(title)}</b>` : ""}${stripMainHtml}</div>
        <div class="stg-ov-stats sm num">${stripStatsHtml}${help}</div>
      </div>
      ${barHtml}${bannerHtml}${footHtml ? `<div class="sm mut stg-ov-scan">${footHtml}</div>` : ""}
    </section>`;
  }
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

function diskBar(K, opts = {}) {
  const T = K.df.total, os = K.owners.filter(o => o.b > 0), main = os.slice(0, 7), rest = os.slice(7), rb = rest.reduce((a, o) => a + o.b, 0);
  const segs = main.map(o => seg(100 * o.b / T, DKC(o.name), t("disk.bar_owner_tip", {name: o.name, gb: GB(o.b), dirs: (o.dirs || []).map(diskDirName).join(t("disk.list_sep"))}), opts.compact ? "" : o.name));
  if (rb) segs.push(seg(100 * rb / T, "var(--muted)", t("disk.bar_other_tip", {count: rest.length, gb: GB(rb), rows: rest.map(o => `${o.name} ${GB(o.b)}`).join("\n")}), opts.compact ? "" : t("disk.bar_other_lbl")));
  if (K.unscanned > GIB) segs.push(seg(100 * K.unscanned / T, "var(--muted)", t("disk.bar_unscanned_tip", {gb: GB(K.unscanned), suffix: K.pending ? t("disk.bar_unscanned_pending", {count: K.pending}) : t("disk.bar_unscanned_drift")}), "", "hatch"));
  const legend = opts.legend === false ? [] : [
    ...main.map(o => [DKC(o.name), `${o.name} ${GB(o.b)}`, ""]),
    ...(rb ? [["var(--muted)", t("disk.bar_legend_other", {gb: GB(rb)}), ""]] : []),
    ...(K.unscanned > GIB ? [["var(--muted)", t("disk.bar_legend_unscanned", {gb: GB(K.unscanned)}), "hatch"]] : []),
    ["var(--bad)", t("disk.bar_warn_line", {gb: K.warn_gb}), ""],
  ];
  return storageBar(segs, {
    cls: opts.cls || (opts.compact ? "bar stg-ov-bar" : "bar big"),
    warnPct: 100 - 100 * K.warn_gb * GIB / T,
    warnTip: t("disk.warn_below_tip", {gb: K.warn_gb}),
    legend,
  });
}
function diskBarSelf(K, me, pub = undefined, opts = {}) {
  if (pub === undefined) pub = diskSelfOwners(K).pub;
  const T = K.df.total, myB = me?.b || 0, pubB = pub?.b || 0, other = Math.max(0, K.df.used - myB - pubB);
  const segs = [];
  if (myB > 0) segs.push(seg(100 * myB / T, DKC(me.name), t("disk.bar_owner_tip", {name: me.name, gb: GB(myB), dirs: (me.dirs || []).map(diskDirName).join(t("disk.list_sep"))}), opts.compact ? "" : me.name));
  if (pubB > 0) segs.push(seg(100 * pubB / T, "var(--pub)", t("disk.bar_pub_tip", {gb: GB(pubB), dirs: (pub.dirs || []).map(diskDirName).join(t("disk.list_sep"))}), opts.compact ? "" : t("disk.bar_pub_res")));
  if (other > 0) {
    const deduct = myB > 0 && pubB > 0 ? t("disk.bar_deduct_both") : pubB > 0 ? t("disk.bar_deduct_pub") : t("disk.bar_deduct_me");
    segs.push(seg(100 * other / T, "var(--muted)", t("disk.bar_other_used_tip", {gb: GB(other), deduct}), opts.compact ? "" : t("disk.bar_other_used_lbl"), "hatch"));
  }
  const legend = opts.legend === false ? [] : [
    ...(myB > 0 ? [[DKC(me.name), `${me.name} ${GB(myB)} GiB`, ""]] : []),
    ...(pubB > 0 ? [["var(--pub)", t("disk.bar_legend_pub", {gb: GB(pubB)}), ""]] : []),
    ...(other > 0 ? [["var(--muted)", t("disk.bar_legend_other_used", {gb: GB(other)}), "hatch"]] : []),
    ["var(--bad)", t("disk.bar_warn_line", {gb: K.warn_gb}), ""],
  ];
  return storageBar(segs, {
    cls: opts.cls || (opts.compact ? "bar stg-ov-bar" : "bar big"),
    warnPct: 100 - 100 * K.warn_gb * GIB / T,
    warnTip: t("disk.warn_below_tip", {gb: K.warn_gb}),
    legend,
  });
}
function diskPubCategoryLabel(cat) {
  return stgPubCatLabel(cat) || cat || t("disk.cat_other");
}
function diskCanCleanup() {
  return !!(LIVE && ME?.admin && (!Array.isArray(ME.scopes) || ME.scopes.includes("admin")));
}
function diskCategoryCountsOf(rs, rawCounts) {
  const out = {datasets: 0, weights: 0, envs: 0};
  if (rawCounts && typeof rawCounts === "object") {
    let valid = false;
    for (const k of ["datasets", "weights", "envs"]) {
      if (rawCounts[k] != null && Number.isFinite(Number(rawCounts[k]))) {
        out[k] = Math.max(0, Number(rawCounts[k]));
        valid = true;
      }
    }
    if (valid) return out;
  }
  for (const r of rs || []) {
    if (r?.category in out) out[r.category]++;
  }
  return out;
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
      categoryCounts: diskCategoryCountsOf(rs, liveRec.data.category_counts),
      remaining,
      partial: !!liveRec.data.partial,
      policy: liveRec.data.policy || stgCoopNote(),
      coverageNote: liveRec.data.coverage_note || stgCoverageNote(),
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
      categoryCounts: diskCategoryCountsOf(rs, K.category_counts),
      remaining: 0,
      partial: !!K.partial,
      policy: stgCoopNote(),
      coverageNote: stgCoverageNote(),
      loading: false,
      err: null,
      live: false,
    };
  }
  return {
    resources: [],
    total: null,
    categoryCounts: {datasets: 0, weights: 0, envs: 0},
    remaining: 0,
    partial: false,
    policy: stgCoopNote(),
    coverageNote: stgCoverageNote(),
    loading: !!(LIVE && (!liveRec || liveRec.busy)),
    err: liveRec?.err || null,
    live: false,
  };
}
function diskCleanupRemDays(cl) {
  if (!cl) return 0;
  return cl.remaining_days != null
    ? Number(cl.remaining_days)
    : Math.max(0, Math.ceil(((cl.retain_until || 0) - (D.generated || Date.now() / 1000)) / 86400));
}
function diskCleanupDetailTip(cl) {
  if (!cl) return "";
  return [
    cl.reason ? t("disk.cleanup_tip_reason", {val: cl.reason}) : "",
    cl.replacement ? t("disk.cleanup_tip_replacement", {val: cl.replacement}) : "",
    cl.marked_by ? t("disk.cleanup_tip_by", {val: cl.marked_by}) : "",
    cl.retain_until ? t("disk.cleanup_tip_until", {date: tsMD(cl.retain_until)}) : "",
    t("disk.cleanup_tip_note"),
  ].filter(Boolean).join("\n");
}
function diskPubRefPart(r, note) {
  const act = Number(r?.active_refs) || 0;
  const rec = Number(r?.recent_refs) || 0;
  const last = r?.last_ref_at ? ago(r.last_ref_at) : "";
  const projs = Array.isArray(r?.ref_projects) ? r.ref_projects : [];
  const users = Array.isArray(r?.ref_users) ? r.ref_users : [];
  const cov = r?.coverage_note || note || stgCoverageNote();
  if (!act && !rec) {
    return `<span class="mut" ${tip(cov)}>${esc(t("disk.ref_none_90d"))}</span>`;
  }
  const sep = t("disk.list_sep");
  const lines = [
    t("disk.ref_tip_counts", {act, rec}),
    projs.length ? t("disk.ref_tip_projects", {items: projs.slice(0, 6).join(sep), more: projs.length > 6 ? t("disk.ref_tip_more_items", {count: projs.length}) : ""}) : "",
    users.length ? t("disk.ref_tip_users", {items: users.slice(0, 6).join(sep), more: users.length > 6 ? t("disk.ref_tip_more_users", {count: users.length}) : ""}) : "",
    last ? t("disk.ref_tip_last", {ago: last}) : "",
    cov,
  ].filter(Boolean).join("\n");
  if (act > 0) {
    const txt = rec > act ? t("disk.ref_act_both", {act, rec}) : t("disk.ref_act_only", {act});
    return `<span class="stg-ref-act num" ${tip(lines)}><i class="cdot"></i>${esc(txt)}</span>`;
  }
  return `<span class="num" ${tip(lines)}>${esc(t("disk.ref_recent_only", {rec}))}</span>`;
}
function diskCleanupPop(r, domId, allRels, opts = {}) {
  if (!diskCanCleanup()) return "";
  const rel = String(r?.relative_path || "");
  if (!rel) return "";
  const marked = !!r.cleanup;
  const key = `${domId}:${rel}`;
  const dr = STG_CLEAN_DRAFT && STG_CLEAN_DRAFT.key === key ? STG_CLEAN_DRAFT : null;
  const open = !!dr;
  const compact = !!opts.compact;
  const actLabel = marked ? t("disk.cleanup_cancel_btn") : t("disk.cleanup_mark_btn");
  const btn = compact
    ? `<button type="button" class="stg-act-btn${marked ? " is-marked" : ""}${open ? " is-open" : ""}" data-stg-clean="open" data-dom="${esc(domId)}" data-rel="${esc(rel)}" data-marked="${marked ? "1" : "0"}" aria-label="${esc(actLabel)}" aria-haspopup="dialog" aria-expanded="${open}" ${tip(actLabel)}>⋯</button>`
    : `<button type="button" class="btn mini-btn${marked ? "" : " warn-ghost"}" data-stg-clean="open" data-dom="${esc(domId)}" data-rel="${esc(rel)}" data-marked="${marked ? "1" : "0"}" aria-haspopup="dialog" aria-expanded="${open}">${esc(actLabel)}</button>`;
  if (!open) return `<div class="popw pop-l${compact ? " stg-act-popw" : ""}" data-stg-clean-wrap="1">${btn}</div>`;
  const closeBtn = `<button type="button" class="btn" data-stg-clean="close" ${dr.busy ? "disabled" : ""}>${esc(t("common.cancel"))}</button>`;
  if (marked) {
    const body = `<b>${esc(t("disk.cleanup_cancel_title"))}</b>
      <div class="rn-note">${t("disk.cleanup_cancel_note", {code: `<code>${esc(rel)}</code>`, reason: esc(r.cleanup.reason || "—")})}</div>
      ${dr.err ? `<div class="rn-err">${esc(dr.err)}</div>` : ""}`;
    const go = `<button type="button" class="btn pri" data-stg-clean="cancel" data-dom="${esc(domId)}" data-rel="${esc(rel)}" ${dr.busy ? "disabled" : ""}>${esc(dr.busy ? t("disk.cleanup_working") : t("disk.cleanup_cancel_confirm"))}</button>`;
    return `<div class="popw pop-l${compact ? " stg-act-popw is-open" : ""}" data-stg-clean-wrap="1">${btn}<div class="pop" role="dialog" data-stg-clean-pop="1">${body}<div class="rn">${go}${closeBtn}</div></div></div>`;
  }
  const curDays = STG_CLEAN_DAYS.includes(Number(dr.days)) ? Number(dr.days) : 14;
  const daySeg = `<div class="seg form-seg" role="radiogroup" aria-label="${esc(t("disk.cleanup_days_aria"))}">${STG_CLEAN_DAYS.map(dy => {
    const on = dy === curDays;
    return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-stg-clean="days" data-v="${dy}" ${dr.busy ? "disabled" : ""}>${esc(t("disk.cleanup_day_opt", {days: dy}))}</button>`;
  }).join("")}</div>`;
  const replOpts = [{value: "", label: t("disk.cleanup_repl_none")}, ...allRels.filter(x => x !== rel).map(x => ({value: x, label: x}))];
  const replFmKey = "dkcleanrepl:" + key;
  const replHtml = allRels.length > 1 ? `<div class="stg-clean-fld"><span class="sm mut">${esc(t("disk.cleanup_repl_label"))}</span>${filterMenu({
    key: replFmKey,
    value: dr.replacement || "",
    active: !!dr.replacement,
    allLabel: t("disk.cleanup_repl_none"),
    options: replOpts,
    open: popIs("menu:fm:" + replFmKey, ""),
    ariaLabel: t("disk.cleanup_repl_aria"),
    cls: "fm-sm",
  })}</div>` : "";
  const body = `<b>${t("disk.cleanup_mark_title", {code: `<code>${esc(rel)}</code>`})}</b>
    <label class="stg-clean-fld"><span class="sm mut">${esc(t("disk.cleanup_reason_label"))}</span><input id="dkclean-reason" class="fld-in wide" maxlength="240" value="${esc(dr.reason || "")}" placeholder="${esc(t("disk.cleanup_reason_ph"))}" autocomplete="off" ${dr.busy ? "disabled" : ""}></label>
    <div class="stg-clean-fld"><span class="sm mut">${esc(t("disk.cleanup_grace_label"))}</span>${daySeg}</div>
    ${replHtml}
    <div class="rn-note">${esc(t("disk.cleanup_mark_note"))}</div>
    ${dr.err ? `<div class="rn-err">${esc(dr.err)}</div>` : ""}`;
  const go = `<button type="button" class="btn pri" data-stg-clean="mark" data-dom="${esc(domId)}" data-rel="${esc(rel)}" ${dr.busy ? "disabled" : ""}>${esc(dr.busy ? t("disk.cleanup_submitting") : t("disk.cleanup_mark_confirm"))}</button>`;
  return `<div class="popw pop-l${compact ? " stg-act-popw is-open" : ""}" data-stg-clean-wrap="1">${btn}<div class="pop" role="dialog" data-stg-clean-pop="1">${body}<div class="rn">${go}${closeBtn}</div></div></div>`;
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
    if (!reason) { dr.err = t("disk.cleanup_reason_req"); return render(false); }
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
      STG_CLEAN_MSG = {dom: domId, msg: t("disk.cleanup_marked_msg", {rel, days})};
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
      STG_CLEAN_MSG = {dom: domId, msg: t("disk.cleanup_canceled_msg", {rel})};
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
function diskPubIconSvg(cat) {
  if (cat === "datasets") {
    return `<svg class="stg-cat-ico" viewBox="0 0 16 16" aria-hidden="true"><rect x="2" y="2.5" width="12" height="11" rx="2"/><path d="M2 6.5h12M6.5 6.5v7"/></svg>`;
  }
  if (cat === "weights") {
    return `<svg class="stg-cat-ico" viewBox="0 0 16 16" aria-hidden="true"><path d="M8 2L14 5.5 8 9 2 5.5 8 2z"/><path d="M2 8.8L8 12.2 14 8.8"/><path d="M2 11.8L8 15 14 11.8"/></svg>`;
  }
  return `<svg class="stg-cat-ico" viewBox="0 0 16 16" aria-hidden="true"><rect x="2" y="3" width="12" height="10" rx="2"/><path d="M5 6.5l2 1.5-2 1.5M8.5 9.5H11"/></svg>`;
}
function diskPubSortItems(items) {
  return (items || []).slice().sort((a, b) => {
    const cl = (b?.cleanup ? 1 : 0) - (a?.cleanup ? 1 : 0);
    if (cl) return cl;
    return (b?.b || 0) - (a?.b || 0) || String(a?.relative_path || a?.name || "").localeCompare(String(b?.relative_path || b?.name || ""));
  });
}
function diskPubTileHtml(r, cat, domId, maxB, allRels, canClean, covNote) {
  const relTxt = r.relative_path || r.name || "";
  const nm = r.name || relTxt;
  const coldRatio = r.b > 0 && r.cold != null ? Math.round(100 * r.cold / r.b) : null;
  const modPart = coldRatio != null && coldRatio >= 80
    ? `<span class="mut" ${tip(t("disk.pub_cold_tip"))}>${esc(t("disk.pub_cold_badge"))}</span>`
    : (r.m ? `<span class="mut">${esc(t("disk.pub_mod_ago", {ago: ago(r.m)}))}</span>` : "");
  const refPart = diskPubRefPart(r, covNote);
  const metaParts = [refPart, modPart].filter(Boolean).join(`<span class="stg-sep" aria-hidden="true">·</span>`);
  const cl = r.cleanup;
  const rem = cl ? diskCleanupRemDays(cl) : 0;
  const isExpired = !!(cl && rem <= 0);
  const clLine = cl
    ? `<div class="stg-tile-cl${isExpired ? " is-exp" : ""}" ${tip(diskCleanupDetailTip(cl))}>${esc(isExpired ? t("disk.pub_cl_expired") : t("disk.pub_cl_rem", {days: rem}))}${cl.reason ? ` · ${esc(cl.reason)}` : ""}${cl.replacement ? ` → <code>${esc(cl.replacement)}</code>` : ""}</div>`
    : "";
  const pct = maxB > 0 && r.b > 0 ? Math.max(2, Math.min(100, (100 * r.b) / maxB)) : 0;
  const nameTip = relTxt && relTxt !== nm ? `${nm}\n${relTxt}` : nm;
  const popOpen = !!(STG_CLEAN_DRAFT && STG_CLEAN_DRAFT.key === `${domId}:${relTxt}`);
  const cls = `stg-tile stg-tile-${cat === "weights" ? "wt" : "ds"}${cl ? " is-cleanup" : ""}${isExpired ? " is-expired" : ""}${popOpen ? " is-pop-open" : ""}`;
  return `<article class="${cls}" data-stg-res="${esc(relTxt)}">
    <div class="stg-tile-top">
      <b class="stg-tile-nm" ${tip(nameTip)}>${esc(nm)}</b>
      <span class="stg-tile-r">${r.external ? diskExtBadge(stgExtPubTip()) : ""}${diskPubSizeHtml(r, "stg-tile-sz")}${canClean ? diskCleanupPop(r, domId, allRels, {compact: true}) : ""}</span>
    </div>
    <div class="stg-tile-meta sm">${metaParts}</div>
    ${clLine}
    <div class="stg-tile-bar" aria-hidden="true"><i style="width:${pct.toFixed(1)}%"></i></div>
  </article>`;
}
function diskPubEnvPillHtml(r, domId, allRels, canClean, covNote) {
  const relTxt = r.relative_path || r.name || "";
  const nm = r.name || relTxt;
  const act = Number(r?.active_refs) || 0;
  const coldRatio = r.b > 0 && r.cold != null ? Math.round(100 * r.cold / r.b) : null;
  const clue = act > 0
    ? `<span class="stg-ref-act num" ${tip(covNote)}><i class="cdot"></i>${esc(t("disk.ref_act_only", {act}))}</span>`
    : (coldRatio != null && coldRatio >= 80 ? `<span class="mut">${esc(t("disk.pub_cold_badge"))}</span>` : (r.m ? `<span class="mut">${esc(t("disk.pub_mod_ago", {ago: ago(r.m)}))}</span>` : ""));
  const cl = r.cleanup;
  const rem = cl ? diskCleanupRemDays(cl) : 0;
  const isExpired = !!(cl && rem <= 0);
  const clTag = cl ? `<span class="stg-env-cl${isExpired ? " is-exp" : ""}" ${tip(diskCleanupDetailTip(cl))}>${esc(isExpired ? t("disk.pub_env_cl_expired") : t("disk.pub_env_cl_rem", {days: rem}))}</span>` : "";
  const popOpen = !!(STG_CLEAN_DRAFT && STG_CLEAN_DRAFT.key === `${domId}:${relTxt}`);
  return `<div class="stg-env-pill${cl ? " is-cleanup" : ""}${isExpired ? " is-expired" : ""}${popOpen ? " is-pop-open" : ""}" data-stg-res="${esc(relTxt)}" ${tip(relTxt)}>
    <b class="stg-env-nm">${esc(nm)}</b>
    ${r.external ? diskExtBadge(stgExtPubTip()) : ""}
    ${diskPubSizeHtml(r, "stg-env-sz")}
    ${clue ? `<span class="stg-sep" aria-hidden="true">·</span>${clue}` : ""}
    ${clTag}
    ${canClean ? diskCleanupPop(r, domId, allRels, {compact: true}) : ""}
  </div>`;
}
function diskPubCategoryBlock(cat, items, totalCatCount, domId, allRels, canClean, opts = {}) {
  const sorted = diskPubSortItems(items);
  if (!sorted.length) return "";
  const label = diskPubCategoryLabel(cat);
  const sumB = sorted.reduce((a, r) => a + (Number(r?.b) || 0), 0);
  const maxB = Math.max(0, ...sorted.map(r => Number(r?.b) || 0));
  const autoExp = !!opts.autoExpand;
  const expanded = autoExp || !!STG_PUB_EXP[cat];
  const limit = STG_PUB_DEFAULT_LIMIT;
  const visible = expanded ? sorted : sorted.slice(0, limit);
  const hiddenN = Math.max(0, sorted.length - visible.length);
  const countTxt = opts.filtering ? t("disk.pub_count_filter", {shown: sorted.length, total: Math.max(totalCatCount, sorted.length)}) : t("disk.pub_count", {total: Math.max(totalCatCount, sorted.length)});
  const sumTxt = sumB > 0 ? ` · ${driveFmtBytes(sumB)}` : "";
  const body = cat === "envs"
    ? `<div class="stg-env-flow">${visible.map(r => diskPubEnvPillHtml(r, domId, allRels, canClean, opts.covNote)).join("")}</div>`
    : `<div class="stg-pub-grid">${visible.map(r => diskPubTileHtml(r, cat, domId, maxB, allRels, canClean, opts.covNote)).join("")}</div>`;
  const foldBtn = !autoExp && sorted.length > limit
    ? `<div class="stg-pub-fold"><button type="button" class="lnk sm" data-stg-pexp="${cat}">${esc(expanded ? t("disk.pub_fold_less") : t("disk.pub_fold_more", {count: hiddenN, label}))}</button></div>`
    : "";
  return `<div class="stg-pub-sec stg-pub-sec-${cat}" data-stg-pub-sec="${cat}">
    <div class="stg-pub-sec-hd">${diskPubIconSvg(cat)}<span class="stg-pub-sec-ttl">${esc(label)}</span><span class="sm mut num">${esc(countTxt + sumTxt)}</span></div>
    ${body}${foldBtn}
  </div>`;
}
function diskPublicSection(K, domId = diskActiveDomainId(K)) {
  const m = diskPublicModel(K, domId);
  const allRes = Array.isArray(m.resources) ? m.resources : [];
  const allRels = allRes.map(r => String(r?.relative_path || "")).filter(Boolean);
  const catCounts = m.categoryCounts || {datasets: 0, weights: 0, envs: 0};
  const cleanupN = allRes.filter(r => !!r?.cleanup).length;
  const activeN = allRes.filter(r => Number(r?.active_refs) > 0).length;
  const filter = ["all", "cleanup", "active"].includes(STG_PUB_FILTER) ? STG_PUB_FILTER : "all";
  const qRaw = String(STG_PUB_Q || "").trim();
  const qLow = qRaw.toLowerCase();
  const filtering = filter !== "all" || !!qRaw;
  const matched = allRes.filter(r => {
    if (filter === "cleanup" && !r?.cleanup) return false;
    if (filter === "active" && !(Number(r?.active_refs) > 0)) return false;
    if (qLow && !`${r?.relative_path || ""} ${r?.name || ""} ${r?.path || ""}`.toLowerCase().includes(qLow)) return false;
    return true;
  });
  const byCat = {datasets: [], weights: [], envs: []};
  const sumByCat = {datasets: 0, weights: 0, envs: 0};
  for (const r of allRes) {
    if (r?.category in sumByCat) sumByCat[r.category] += Number(r?.b) || 0;
  }
  for (const r of matched) {
    if (r?.category in byCat) byCat[r.category].push(r);
  }
  const catSum = catCounts.datasets + catCounts.weights + catCounts.envs;
  const totalCount = m.total != null ? Math.max(m.total, catSum) : Math.max(allRes.length, catSum);
  const summaryParts = [
    totalCount > catSum ? t("disk.pub_sum_total", {count: totalCount}) : "",
    catCounts.datasets > 0 ? t("disk.pub_sum_datasets", {count: catCounts.datasets, sz: sumByCat.datasets > 0 ? ` (${driveFmtBytes(sumByCat.datasets)})` : ""}) : "",
    catCounts.weights > 0 ? t("disk.pub_sum_weights", {count: catCounts.weights, sz: sumByCat.weights > 0 ? ` (${driveFmtBytes(sumByCat.weights)})` : ""}) : "",
    catCounts.envs > 0 ? t("disk.pub_sum_envs", {count: catCounts.envs, sz: sumByCat.envs > 0 ? ` (${driveFmtBytes(sumByCat.envs)})` : ""}) : "",
  ].filter(Boolean).join(" · ");
  const infoTip = [
    m.policy || stgCoopNote(),
    m.coverageNote || stgCoverageNote(),
    m.partial ? t("disk.pub_partial_note") : "",
    m.remaining > 0 ? t("disk.pub_loaded_scope_note") : "",
  ].filter(Boolean).join("\n");
  const filterSeg = `<div class="seg stg-pub-fseg" role="radiogroup" aria-label="${esc(t("disk.pub_filter_aria"))}">
    <button type="button" role="radio" aria-checked="${filter === "all"}" class="${filter === "all" ? "on" : ""}" data-stg-pfilter="all">${esc(t("disk.pub_filter_all"))}</button>
    <button type="button" role="radio" aria-checked="${filter === "cleanup"}" class="${filter === "cleanup" ? "on" : ""}" data-stg-pfilter="cleanup">${esc(t("disk.pub_filter_cleanup"))}${cleanupN > 0 ? ` <span class="ct warn">${cleanupN}</span>` : ""}</button>
    <button type="button" role="radio" aria-checked="${filter === "active"}" class="${filter === "active" ? "on" : ""}" data-stg-pfilter="active">${esc(t("disk.pub_filter_active"))}${activeN > 0 ? ` <span class="ct">${activeN}</span>` : ""}</button>
  </div>`;
  const showSearch = allRes.length >= 6 || !!qRaw;
  const searchHtml = showSearch ? `<input type="search" id="stg-pub-q" class="fld-in stg-pub-q" data-stg-q="1" value="${esc(STG_PUB_Q)}" placeholder="${esc(t("disk.pub_search_ph"))}" aria-label="${esc(t("disk.pub_search_aria"))}" autocomplete="off">` : "";
  const canClean = diskCanCleanup();
  const msgHtml = STG_CLEAN_MSG?.dom === domId ? `<div class="rn-state sm" style="margin-bottom:6px">${esc(STG_CLEAN_MSG.msg)}</div>` : "";
  const errHtml = m.err ? `<div class="rn-err sm" style="margin-bottom:6px">${esc(t("disk.pub_load_err", {err: m.err}))} <button type="button" class="lnk" data-stg-retry="pub" data-dom="${esc(domId)}">${esc(t("common.retry"))}</button></div>` : "";
  const secOpts = {autoExpand: !!qRaw, filtering, covNote: m.coverageNote || stgCoverageNote()};
  const sectionsHtml = [
    diskPubCategoryBlock("datasets", byCat.datasets, catCounts.datasets, domId, allRels, canClean, secOpts),
    diskPubCategoryBlock("weights", byCat.weights, catCounts.weights, domId, allRels, canClean, secOpts),
    diskPubCategoryBlock("envs", byCat.envs, catCounts.envs, domId, allRels, canClean, secOpts),
  ].filter(Boolean).join("");
  const emptyMsg = m.loading && !allRes.length
    ? t("disk.pub_loading")
    : (m.err ? t("disk.pub_empty_err") : (qRaw ? t("disk.pub_empty_search") : (filter === "cleanup" ? t("disk.pub_empty_cleanup") : (filter === "active" ? t("disk.pub_empty_active") : t("disk.pub_empty_none")))));
  const moreHtml = m.remaining > 0
    ? `<div class="stg-more-row"><button type="button" class="btn mini-btn" data-stg-more="pub" data-dom="${esc(domId)}" ${m.loading ? "disabled" : ""}>${esc(m.loading ? t("common.loading") : t("disk.load_more", {count: m.remaining}))}</button></div>`
    : "";
  return `<section class="card stg-pub-card" data-stg-pub="1">
    <div class="chd wrap stg-pub-hd">
      <b>${esc(t("disk.bar_pub_res"))}</b>
      ${summaryParts ? `<span class="sm mut num stg-pub-sum">${esc(summaryParts)}</span>` : ""}
      <span class="sm mut stg-pub-info" tabindex="0" aria-label="${esc(t("disk.pub_info_aria"))}" ${tip(infoTip)}>ⓘ</span>
      <span class="sp"></span>
      <div class="stg-pub-ctrl">${filterSeg}${searchHtml}</div>
    </div>
    ${msgHtml}${errHtml}${sectionsHtml || `<div class="empty">${esc(emptyMsg)}</div>`}${moreHtml}
  </section>`;
}
/* ---------- 原生 SVG SpaceSniffer 嵌套矩形树图 + 右侧联动树表（零外部库，字节守恒） ---------- */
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
    .filter(it => it && !it.external && Number.isFinite(Number(it.b)) && Number(it.b) > 0)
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
    const mergedCount = merged.reduce((a, x) => a + (Number(x.unloaded_count) || 1), 0);
    active.push({
      node_id: "__more__",
      name: t("disk.tm_more_name", {count: mergedCount}),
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
      merged_count: mergedCount,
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
  const colName = node?.kind === "person" ? (node.owner || node.name) : (node?.owner || ctxOwner);
  return {cls: "tm-c-own", bg: diskOwnerColor(colName, !!colName)};
}
function diskTreemapLegend(mode) {
  if (mode === "cold") {
    return `<div class="legend tm-legend"><span><i class="dot" style="background:var(--tm-cold-1)"></i>&lt;25%</span><span><i class="dot" style="background:var(--tm-cold-2)"></i>25–50%</span><span><i class="dot" style="background:var(--tm-cold-3)"></i>50–75%</span><span><i class="dot" style="background:var(--tm-cold-4)"></i>${esc(t("disk.tm_legend_cold_4"))}</span><span><i class="dot hatch" style="background:var(--tm-unk)"></i>${esc(t("disk.tm_legend_unk"))}</span></div>`;
  }
  if (mode === "d7") {
    return `<div class="legend tm-legend"><span><i class="dot" style="background:var(--tm-d7-neg)"></i>${esc(t("disk.tm_legend_d7_neg"))}</span><span><i class="dot" style="background:var(--tm-d7-flat)"></i>${esc(t("disk.tm_legend_d7_flat"))}</span><span><i class="dot" style="background:var(--tm-d7-1)"></i>&lt;10 GiB</span><span><i class="dot" style="background:var(--tm-d7-2)"></i>10–50</span><span><i class="dot" style="background:var(--tm-d7-3)"></i>50–200</span><span><i class="dot" style="background:var(--tm-d7-4)"></i>≥200 GiB</span><span><i class="dot hatch" style="background:var(--tm-unk)"></i>${esc(t("disk.tm_legend_unk"))}</span></div>`;
  }
  return `<div class="legend tm-legend"><span><i class="dot" style="background:var(--pub)"></i>${esc(t("disk.bar_pub_res"))}</span><span><i class="dot" style="background:var(--muted)"></i>${esc(t("disk.tm_legend_misc"))}</span><span><i class="dot hatch" style="background:var(--tm-unk)"></i>${esc(t("disk.tm_legend_unscanned"))}</span><span class="mut tm-hint-dsk">${esc(t("disk.tm_legend_hint_dsk"))}</span><span class="mut tm-hint-mob">${esc(t("disk.tm_legend_hint_mob"))}</span></div>`;
}
function diskTreemapNodeTip(r, total, pathLabel = "") {
  const share = total > 0 ? `${(100 * r.b / total).toFixed(1)}%` : "—";
  const coldTxt = r.cold != null && r.b > 0 ? t("disk.tm_tip_cold_val", {size: driveFmtBytes(r.cold), pct: Math.round(100 * r.cold / r.b)}) : "—";
  const extLine = (Number(r.ext_b) > 0 || r.ext_partial)
    ? t("disk.tm_tip_ext", {size: Number(r.ext_b) > 0 ? driveFmtBytes(r.ext_b) : "—", part: r.ext_partial ? t("disk.tm_tip_ext_part") : ""})
    : "";
  const title = pathLabel || r.name || "";
  return [
    title,
    t("disk.tm_tip_used", {size: driveFmtBytes(r.b), share}),
    extLine,
    t("disk.tm_tip_d24", {val: r.d24 != null ? dGB(r.d24) + " GiB" : t("disk.tm_tip_hist_short")}),
    t("disk.tm_tip_d7", {val: r.d7 != null ? dGB(r.d7) + " GiB" : t("disk.tm_tip_hist_short")}),
    t("disk.tm_tip_cold", {val: coldTxt}),
    r.n != null ? t("disk.tm_tip_files", {count: r.n.toLocaleString()}) : "",
    r.m ? t("disk.tm_tip_modified", {ago: ago(r.m)}) : "",
    r.t ? t("disk.tm_tip_scanned", {ago: ago(r.t)}) : "",
  ].filter(Boolean).join("\n");
}
function diskOfflineDescendants(tree, rootChildren, depth) {
  const out = {};
  if (!tree?.children || depth <= 1) return out;
  let level = rootChildren;
  for (let d = 1; d < depth; d++) {
    const next = [];
    for (const p of level) {
      const pid = p?.node_id;
      const kids = pid && Array.isArray(tree.children[pid]) ? tree.children[pid] : null;
      if (kids && kids.length) {
        const sorted = kids.slice().sort((a, b) => (b.b || 0) - (a.b || 0) || String(a.name || "").localeCompare(String(b.name || "")));
        const batch = sorted.slice(0, STG_TREE_CHILD_LIMIT);
        out[pid] = {children: batch, total: sorted.length, remaining_count: Math.max(0, sorted.length - batch.length)};
        next.push(...batch);
      }
    }
    level = next;
  }
  return out;
}
function diskTreeData(K, domId) {
  const effDepth = diskTreeDepthNorm(STG_TM_DEPTH);
  const activeZoom = STG_TM_ZOOM.length ? STG_TM_ZOOM[STG_TM_ZOOM.length - 1] : null;
  const reqNodeId = activeZoom?.node_id || "";
  if (LIVE) ensureDiskTree(domId, reqNodeId, effDepth);
  const liveRec = diskTreeCacheGet(domId, reqNodeId, effDepth) || diskTreeCacheGet(domId, reqNodeId, 1);
  if (liveRec?.data && Array.isArray(liveRec.data.children)) {
    const ch = liveRec.data.children;
    const total = liveRec.data.total != null ? Number(liveRec.data.total) : ch.length;
    const remaining = liveRec.data.remaining_count != null ? Math.max(0, Number(liveRec.data.remaining_count)) : Math.max(0, total - ch.length);
    return {
      node: liveRec.data.node || {name: reqNodeId ? activeZoom.name : t("disk.tm_root_all"), kind: "root"},
      children: ch,
      descendants: liveRec.data.descendants && typeof liveRec.data.descendants === "object" ? liveRec.data.descendants : {},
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
      node: K.tree.nodes[nid] || {name: t("disk.tm_root_all"), kind: "root"},
      children: ch,
      descendants: diskOfflineDescendants(K.tree, ch, effDepth),
      total: ch.length,
      remaining: 0,
      nodeId: reqNodeId,
      loading: false,
      err: null,
      live: false,
    };
  }
  const exactBusy = STG_TREE_CACHE.get(diskTreeCacheKey(domId, reqNodeId, effDepth));
  if (LIVE && reqNodeId) {
    let warmNode = null, warmDesc = null, warmAllDesc = {};
    for (const rec of STG_TREE_CACHE.values()) {
      const data = rec?.data;
      if (!data || data.domain_id !== domId) continue;
      if (!warmNode) warmNode = (data.children || []).find(c => c?.node_id === reqNodeId) || null;
      if (data.descendants && typeof data.descendants === "object") {
        Object.assign(warmAllDesc, data.descendants);
        if (!warmDesc && Array.isArray(data.descendants[reqNodeId]?.children)) warmDesc = data.descendants[reqNodeId];
        if (!warmNode) {
          for (const box of Object.values(data.descendants)) {
            const hit = (box?.children || []).find(c => c?.node_id === reqNodeId);
            if (hit) { warmNode = hit; break; }
          }
        }
      }
    }
    if (warmDesc) {
      const ch = warmDesc.children;
      const total = warmDesc.total != null ? Number(warmDesc.total) : ch.length;
      const rem = warmDesc.remaining_count != null ? Math.max(0, Number(warmDesc.remaining_count)) : Math.max(0, total - ch.length);
      return {
        node: warmNode || {name: activeZoom?.name || t("disk.tm_root_dir"), kind: activeZoom?.kind || "directory", b: null},
        children: ch,
        descendants: warmAllDesc,
        total,
        remaining: rem,
        nodeId: reqNodeId,
        loading: !!(exactBusy ? exactBusy.busy : true),
        err: exactBusy?.err || liveRec?.err || null,
        live: true,
      };
    }
  }
  return {
    node: {name: reqNodeId ? (activeZoom?.name || t("disk.tm_root_dir")) : t("disk.tm_root_all"), kind: reqNodeId ? "directory" : "root", b: null},
    children: [],
    descendants: {},
    total: 0,
    remaining: 0,
    nodeId: reqNodeId,
    loading: !!(LIVE && (!exactBusy || exactBusy.busy)),
    err: exactBusy?.err || liveRec?.err || null,
    live: false,
  };
}
function diskTreeChildrenOf(K, domId, parentId, td) {
  if (!parentId) return {children: [], total: 0, remaining: 0, loading: false, err: null};
  const rec = diskTreeCacheGet(domId, parentId, 1);
  const livePack = rec?.data && Array.isArray(rec.data.children) ? (() => {
    const ch = rec.data.children;
    const total = rec.data.total != null ? Number(rec.data.total) : ch.length;
    const rem = rec.data.remaining_count != null ? Math.max(0, Number(rec.data.remaining_count)) : Math.max(0, total - ch.length);
    return {children: ch, total, remaining: rem, loading: !!rec.busy, err: rec.err || null};
  })() : null;
  const desc = td?.descendants?.[parentId];
  const descPack = desc && Array.isArray(desc.children) ? (() => {
    const total = desc.total != null ? Number(desc.total) : desc.children.length;
    const rem = desc.remaining_count != null ? Math.max(0, Number(desc.remaining_count)) : Math.max(0, total - desc.children.length);
    return {children: desc.children, total, remaining: rem, loading: !!rec?.busy, err: rec?.err || null};
  })() : null;
  const sameDom = !!(K && domId === diskDefaultDomainId(K));
  const offlinePack = !LIVE && sameDom && Array.isArray(K?.tree?.children?.[parentId]) ? (() => {
    const ch = K.tree.children[parentId];
    return {children: ch, total: ch.length, remaining: 0, loading: false, err: null};
  })() : null;
  if (offlinePack) return offlinePack;
  if (livePack && descPack) {
    if (livePack.remaining < descPack.remaining || livePack.children.length >= descPack.children.length) return livePack;
    return descPack;
  }
  if (livePack) return livePack;
  if (descPack) return descPack;
  return {children: [], total: 0, remaining: 0, loading: !!rec?.busy, err: rec?.err || null};
}
function diskTreeHasDescendant(nodeId, targetId, K, domId, td, guard = 0) {
  if (!nodeId || !targetId || guard > 3) return false;
  if (nodeId === targetId) return true;
  const sub = diskTreeChildrenOf(K, domId, nodeId, td).children;
  for (const c of sub) {
    if (c?.node_id === targetId || diskTreeHasDescendant(c?.node_id, targetId, K, domId, td, guard + 1)) return true;
  }
  return false;
}
function diskTreeFindNodeInCache(domId, nodeId, K) {
  if (!nodeId) return null;
  for (const rec of STG_TREE_CACHE.values()) {
    const data = rec?.data;
    if (!data || data.domain_id !== domId) continue;
    if (data.node?.node_id === nodeId) return data.node;
    const hit = (data.children || []).find(c => c?.node_id === nodeId);
    if (hit) return hit;
    if (data.descendants && typeof data.descendants === "object") {
      for (const box of Object.values(data.descendants)) {
        const dh = (box?.children || []).find(c => c?.node_id === nodeId);
        if (dh) return dh;
      }
    }
  }
  const sameDom = !!(K && domId === diskDefaultDomainId(K));
  if (!LIVE && sameDom && K?.tree?.nodes?.[nodeId]) return K.tree.nodes[nodeId];
  return null;
}
function diskSelectTreeNode(nid, domId, {ancestors = [], hasSub = false} = {}) {
  if (!nid || nid === "__more__" || nid === "__unloaded__" || nid === "__other_used__") return;
  STG_TM_SEL = nid;
  for (const aid of ancestors) {
    if (aid) STG_TM_OPEN.add(aid);
  }
  if (hasSub) {
    STG_TM_OPEN.add(nid);
    if (LIVE && D.disk) ensureDiskTree(domId, nid, 2);
  }
}
function diskToggleTreeNode(nid, domId) {
  if (!nid) return;
  if (STG_TM_OPEN.has(nid)) {
    STG_TM_OPEN.delete(nid);
  } else {
    STG_TM_OPEN.add(nid);
    if (LIVE && D.disk) ensureDiskTree(domId, nid, 2);
  }
}
function diskZoomToNode(nid, name, kind, domId, owner = "") {
  if (!nid || nid === "__more__" || nid === "__unloaded__" || nid === "__other_used__") return;
  const idx = STG_TM_ZOOM.findIndex(x => x.node_id === nid);
  if (idx >= 0) {
    STG_TM_ZOOM = STG_TM_ZOOM.slice(0, idx + 1);
  } else {
    STG_TM_ZOOM = [...STG_TM_ZOOM, {node_id: nid, name: name || nid, kind: kind || "", owner: owner || ""}];
  }
  STG_TM_SEL = "";
  STG_TM_HI = "";
  if (LIVE && D.disk) ensureDiskTree(domId, nid, STG_TM_DEPTH);
}
function diskTmHlKey(node) {
  if (!node || node.is_more || node.is_unloaded || node.kind === "unscanned") return "";
  return node.kind === "person" ? `owner:${node.owner || node.name}` : `node:${node.node_id}`;
}
function diskNodeLabel(name, kind = "") {
  const s = String(name || "");
  if (!s) return s;
  if (langResolved() !== "en") return s;
  const zh = k => t(k, undefined, {lang: "zh-CN"});
  if (s === zh("disk.bar_pub_res") || (kind === "public" && s === zh("disk.own_public_name"))) return t("disk.bar_pub_res");
  if (s === zh("disk.own_public_name")) return t("disk.own_public_name");
  if (s === zh("disk.tm_legend_misc") || (kind === "misc" && s === zh("disk.tm_legend_misc"))) return t("disk.tm_legend_misc");
  if (s === zh("disk.tmp_cache_name")) return t("disk.tmp_cache_name");
  if (s === zh("disk.tmp_temp_name")) return t("disk.tmp_temp_name");
  return s;
}
function diskTmLeafSvg(r, opts) {
  const {level, total, mode, ctxOwner, domId, idSuffix, ancestors, pathPrefix, rootSel} = opts;
  const gap = level === 1 ? 2.5 : (level === 2 ? 2 : 1.5);
  const rw = Math.max(0, r.w - gap), rh = Math.max(0, r.h - gap);
  if (rw < 1 || rh < 1) return "";
  const rx = r.x + gap / 2, ry = r.y + gap / 2;
  const fill = diskTreemapFill(r, mode, ctxOwner);
  const isHatch = fill.cls === "tm-c-unk";
  const nm = String(r.name || "");
  const dispNm = diskNodeLabel(nm, r.kind);
  const fullPath = pathPrefix ? `${pathPrefix} / ${dispNm}` : dispNm;
  const hlKey = diskTmHlKey(r);
  const isHi = hlKey && STG_TM_HI === hlKey;
  const isSel = !!(STG_TM_SEL && r.node_id === STG_TM_SEL);
  const isDim = !!(level === 1 && rootSel && !isSel);
  const pctStr = total > 0 ? `${(100 * r.b / total).toFixed(1)}%` : "";
  const szStr = driveFmtBytes(r.b);
  const showName = rw >= (level >= 3 ? 38 : 46) && rh >= (level >= 3 ? 20 : 24);
  const showSize = rw >= 54 && rh >= (level >= 3 ? 34 : 38);
  const trunc = showName ? fit(dispNm, Math.max(18, rw - 12)) : "";
  const canAct = r.is_more || (r.node_id && r.kind !== "unscanned" && !r.is_unloaded);
  const ownName = r.kind === "person" ? (r.owner || nm) : (r.owner || ctxOwner || "");
  const ancAttr = ancestors.length ? ` data-tm-anc="${esc(ancestors.join(","))}"` : "";
  const attrs = r.is_more
    ? `data-tm-more="1"${ancAttr}`
    : `data-tm-sel="${esc(r.node_id)}" data-tm-name="${esc(nm)}" data-tm-has="${r.has_children ? "1" : "0"}" data-tm-kind="${esc(r.kind || "")}" data-tm-own="${esc(ownName)}" data-dom="${esc(domId)}"${ancAttr}`;
  const hlAttr = hlKey ? ` data-tm-hl="${esc(hlKey)}"` : "";
  const radius = level === 1 ? 5 : (level === 2 ? 3.5 : 2.5);
  const szFull = rw >= 98 && pctStr ? `${szStr} · ${pctStr}` : szStr;
  const lblHtml = showName
    ? `<text x="${(rx + 6).toFixed(1)}" y="${(ry + (level >= 3 ? 13.5 : 16)).toFixed(1)}" class="tm-lbl${level >= 3 ? " tm-lbl-sm" : ""}">${esc(trunc)}</text>`
      + (showSize ? `<text x="${(rx + 6).toFixed(1)}" y="${(ry + (level >= 3 ? 25.5 : 30)).toFixed(1)}" class="tm-sz">${esc(fit(szFull, Math.max(20, rw - 12)))}</text>` : "")
    : "";
  const rectFill = isHatch ? ` fill="url(#tm-hatch-${idSuffix})"` : "";
  return `<g class="tm-cell tm-l${level} ${fill.cls}${isHi ? " is-hl" : ""}${isSel ? " is-sel" : ""}${isDim ? " is-dim" : ""}${r.has_children ? " has-sub" : ""}" style="--tm-c:${fill.bg}"${canAct ? ` tabindex="0" role="button"` : ""} aria-label="${esc(`${dispNm} ${szStr}`)}" ${attrs}${hlAttr} ${tip(diskTreemapNodeTip(r, total, fullPath))}>
    <rect class="tm-cell-bg" x="${rx.toFixed(1)}" y="${ry.toFixed(1)}" width="${rw.toFixed(1)}" height="${rh.toFixed(1)}" rx="${radius}"${rectFill}/>
    ${lblHtml}
  </g>`;
}
function diskTmNestedBoxHtml(r, opts) {
  const {level, maxDepth, total, mode, ctxOwner, domId, idSuffix, K, td, ancestors, pathPrefix, rootSel} = opts;
  const gap = level === 1 ? 3 : 2;
  const rw = Math.max(0, r.w - gap), rh = Math.max(0, r.h - gap);
  const minW = level === 1 ? 76 : 72;
  const minH = level === 1 ? 52 : 46;
  const childOwner = r.kind === "person" ? (r.owner || r.name) : (r.kind === "public" ? "公共" : (r.owner || ctxOwner));
  const isSelfSel = !!(STG_TM_SEL && r.node_id === STG_TM_SEL);
  const containsSel = isSelfSel || (STG_TM_SEL ? diskTreeHasDescendant(r.node_id, STG_TM_SEL, K, domId, td) : false);
  const wantExpand = level < maxDepth || (isSelfSel && level < 3);
  const subPack = wantExpand && r.has_children && rw >= minW && rh >= minH ? diskTreeChildrenOf(K, domId, r.node_id, td) : null;
  const subItems = (subPack?.children || []).filter(c => c && !c.external && c.b != null && c.b > 0);
  if (!subItems.length) {
    return diskTmLeafSvg(r, opts);
  }
  const rx = r.x + gap / 2, ry = r.y + gap / 2;
  const hdrH = level === 1 ? 22 : 17;
  const pad = level === 1 ? 3 : 2;
  const fill = diskTreemapFill(r, mode, ctxOwner);
  const nm = String(r.name || "");
  const dispNm = diskNodeLabel(nm, r.kind);
  const fullPath = pathPrefix ? `${pathPrefix} / ${dispNm}` : dispNm;
  const szStr = driveFmtBytes(r.b);
  const pctStr = total > 0 ? `${(100 * r.b / total).toFixed(1)}%` : "";
  const hlKey = diskTmHlKey(r);
  const isHi = hlKey && STG_TM_HI === hlKey;
  const isDim = !!(level === 1 && rootSel && !containsSel);
  const showZoom = level === 1 && containsSel && r.has_children && rw >= 110;
  const zoomReserve = showZoom ? 22 : 0;
  const szDisp = rw >= 168 && pctStr ? `${szStr} · ${pctStr}` : (rw >= 118 ? szStr : "");
  const szW = szDisp ? textW(szDisp) + 8 : 0;
  const nmMaxPx = Math.max(24, rw - 20 - szW - zoomReserve);
  const truncNm = fit(dispNm, nmMaxPx);
  const loadedSubB = subItems.reduce((a, c) => a + (Number(c.b) || 0), 0);
  const subRem = Math.max(0, Number(subPack?.remaining) || 0);
  const unloadedSubB = subRem > 0 && Number(r.b) > loadedSubB ? (Number(r.b) - loadedSubB) : 0;
  const layoutItems = unloadedSubB > 0
    ? [...subItems, {
        node_id: "__unloaded__",
        name: t("disk.ws_unloaded_name", {count: subRem}),
        kind: "unscanned",
        b: unloadedSubB,
        has_children: false,
        is_unloaded: true,
        unloaded_count: subRem,
      }]
    : subItems;
  const innerLayout = squarifyTreemap(layoutItems, rx + pad, ry + hdrH + 2, Math.max(0, rw - pad * 2), Math.max(0, rh - hdrH - pad - 2), {
    maxItems: level === 1 ? 12 : 8,
    minFrac: 0.024,
  });
  const parentDenom = Math.max(Number(r.b) || 0, innerLayout.total || 0);
  const nextAnc = [...ancestors, r.node_id];
  const innerSvg = innerLayout.rects.map(sub => {
    const subOpts = {
      ...opts,
      level: level + 1,
      total: parentDenom,
      ctxOwner: childOwner,
      ancestors: nextAnc,
      pathPrefix: fullPath,
      rootSel: "",
    };
    return (level + 1 < maxDepth || (STG_TM_SEL === sub.node_id && level + 1 < 3)) && sub.has_children
      ? diskTmNestedBoxHtml(sub, subOpts)
      : diskTmLeafSvg(sub, subOpts);
  }).join("");
  const radius = level === 1 ? 6 : 4;
  const hdPath = `M${(rx + radius).toFixed(1)},${ry.toFixed(1)} H${(rx + rw - radius).toFixed(1)} Q${(rx + rw).toFixed(1)},${ry.toFixed(1)} ${(rx + rw).toFixed(1)},${(ry + radius).toFixed(1)} V${(ry + hdrH).toFixed(1)} H${rx.toFixed(1)} V${(ry + radius).toFixed(1)} Q${rx.toFixed(1)},${ry.toFixed(1)} ${(rx + radius).toFixed(1)},${ry.toFixed(1)} Z`;
  const zoomBtn = showZoom
    ? `<g class="tm-zoom-btn" tabindex="0" role="button" aria-label="${esc(t("disk.tm_zoom_aria", {name: nm}))}" data-tm-zoom="${esc(r.node_id)}" data-tm-name="${esc(nm)}" data-tm-kind="${esc(r.kind || "")}" data-tm-own="${esc(r.kind === "person" ? (r.owner || nm) : (r.owner || ctxOwner || ""))}" data-dom="${esc(domId)}" ${tip(t("disk.tm_zoom_tip"))}>
        <rect x="${(rx + rw - 20).toFixed(1)}" y="${(ry + 3).toFixed(1)}" width="16" height="16" rx="3.5"/>
        <text x="${(rx + rw - 12).toFixed(1)}" y="${(ry + 14.5).toFixed(1)}" text-anchor="middle">⤢</text>
      </g>`
    : "";
  const ownName = r.kind === "person" ? (r.owner || nm) : (r.owner || ctxOwner || "");
  const ancAttr = ancestors.length ? ` data-tm-anc="${esc(ancestors.join(","))}"` : "";
  const boxAttrs = `data-tm-sel="${esc(r.node_id)}" data-tm-name="${esc(nm)}" data-tm-has="1" data-tm-kind="${esc(r.kind || "")}" data-tm-own="${esc(ownName)}" data-dom="${esc(domId)}"${ancAttr}`;
  const hlAttr = hlKey ? ` data-tm-hl="${esc(hlKey)}"` : "";
  return `<g class="tm-box tm-l${level}-box ${fill.cls}${isHi ? " is-hl" : ""}${containsSel ? " is-sel" : ""}${isDim ? " is-dim" : ""}" style="--tm-c:${fill.bg}" ${hlAttr}>
    <g class="tm-box-hit" tabindex="0" role="button" aria-label="${esc(`${nm} ${szStr}`)}" ${boxAttrs} ${tip(diskTreemapNodeTip(r, total, fullPath))}>
      <rect class="tm-box-bg" x="${rx.toFixed(1)}" y="${ry.toFixed(1)}" width="${rw.toFixed(1)}" height="${rh.toFixed(1)}" rx="${radius}"/>
      <path class="tm-box-hd" d="${hdPath}"/>
      <line class="tm-box-sep" x1="${rx.toFixed(1)}" y1="${(ry + hdrH).toFixed(1)}" x2="${(rx + rw).toFixed(1)}" y2="${(ry + hdrH).toFixed(1)}"/>
      ${level === 1 ? `<circle class="tm-hd-dot" cx="${(rx + 10).toFixed(1)}" cy="${(ry + hdrH / 2).toFixed(1)}" r="3.2" fill="var(--tm-c)"/>` : ""}
      <text x="${(rx + (level === 1 ? 17 : 6)).toFixed(1)}" y="${(ry + (level === 1 ? 15 : 12.5)).toFixed(1)}" class="tm-hd-nm${level > 1 ? " tm-hd-nm-sm" : ""}">${esc(truncNm)}</text>
      ${szDisp ? `<text x="${(rx + rw - 6 - zoomReserve).toFixed(1)}" y="${(ry + (level === 1 ? 15 : 12.5)).toFixed(1)}" text-anchor="end" class="tm-hd-sz">${esc(szDisp)}</text>` : ""}
    </g>
    ${zoomBtn}
    ${innerSvg}
  </g>`;
}
function diskTreemapSvg(items, w, h, mode, opts = {}) {
  const cls = opts.cls || "tm-svg";
  const domId = opts.domId || STG_LEGACY_DOMAIN;
  const ctxOwner = opts.ctxOwner || "";
  const maxDepth = Math.max(1, Number(opts.depth) || 1);
  const layout = squarifyTreemap(items, 0, 0, w, h, {maxItems: opts.maxItems || 18, minFrac: opts.minFrac ?? 0.012});
  if (!layout.rects.length) return "";
  const idSuffix = opts.idSuffix || "d";
  const rootSel = opts.K && STG_TM_SEL && layout.rects.some(r => r.node_id === STG_TM_SEL || diskTreeHasDescendant(r.node_id, STG_TM_SEL, opts.K, domId, opts.td))
    ? STG_TM_SEL
    : "";
  const cells = layout.rects.map(r => {
    const cellOpts = {
      level: 1,
      maxDepth,
      total: layout.total,
      mode,
      ctxOwner,
      domId,
      idSuffix,
      K: opts.K,
      td: opts.td,
      ancestors: [],
      pathPrefix: opts.pathPrefix || "",
      rootSel,
    };
    return (maxDepth >= 2 || STG_TM_SEL === r.node_id) && r.has_children
      ? diskTmNestedBoxHtml(r, cellOpts)
      : diskTmLeafSvg(r, cellOpts);
  }).join("");
  const patId = `tm-hatch-${idSuffix}`;
  return `<svg class="${esc(cls)}${rootSel ? " has-sel" : ""}" viewBox="0 0 ${w} ${h}" role="img" aria-label="${esc(t("disk.tm_svg_aria"))}">
    <defs><pattern id="${patId}" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
      <rect width="8" height="8" fill="var(--tm-unk)"/>
      <line x1="0" y1="0" x2="0" y2="8" stroke="var(--line)" stroke-width="2.5"/>
    </pattern></defs>
    ${cells}
  </svg>`;
}
function diskOwnerMetaMap(K) {
  const byName = new Map();
  let pubOwner = null;
  for (const o of (K?.owners || [])) {
    if (!o) continue;
    byName.set(o.name, o);
    if (o.public) pubOwner = o;
  }
  return {byName, pubOwner};
}
function diskTreeMetricHtml(node, owner, sortCol, heat) {
  if (sortCol === "cold") {
    const v = node?.cold ?? owner?.cold;
    return v != null ? `<span class="num mut">${esc(driveFmtBytes(v))}</span>` : `<span class="mut">—</span>`;
  }
  if (sortCol === "d7") {
    const v = node?.d7 ?? owner?.d7;
    return v != null ? `<span class="num">${heatNum(heat, dGB(v))}</span>` : `<span class="mut">—</span>`;
  }
  const v24 = node?.d24 ?? owner?.d24;
  if (v24 != null) return `<span class="num">${heatNum(heat, dGB(v24))}</span>`;
  const v7 = node?.d7 ?? owner?.d7;
  return v7 != null ? `<span class="num mut">${esc(dGB(v7))}</span>` : `<span class="mut">—</span>`;
}
function diskTreeRowSortVal(item, sortCol) {
  const n = item.node, o = item.owner;
  if (sortCol === "d24") return Number(n?.d24 ?? o?.d24 ?? -Infinity);
  if (sortCol === "d7") return Number(n?.d7 ?? o?.d7 ?? -Infinity);
  if (sortCol === "cold") return Number(n?.cold ?? o?.cold ?? -Infinity);
  return Number(n?.b ?? o?.b ?? -1);
}
function diskTreeSubRowsHtml(parentNode, level, ctx) {
  if (level > 3) return "";
  const pack = diskTreeChildrenOf(ctx.K, ctx.domId, parentNode.node_id, ctx.td);
  if (pack.err) {
    return `<div class="stg-tr-note rn-err sm" style="padding-left:${level * 16 + 10}px">${esc(t("disk.tree_load_err", {err: pack.err}))} <button type="button" class="lnk" data-stg-retry="tree" data-dom="${esc(ctx.domId)}" data-nid="${esc(parentNode.node_id)}">${esc(t("common.retry"))}</button></div>`;
  }
  if (!pack.children.length) {
    return `<div class="stg-tr-note sm mut" style="padding-left:${level * 16 + 10}px">${esc(pack.loading ? t("disk.tree_sub_loading") : t("disk.tree_sub_empty"))}</div>`;
  }
  const sorted = pack.children.slice().sort(diskTreeNodeCompare);
  const maxB = Math.max(1, ...sorted.filter(x => !x?.external).map(x => Number(x.b) || 0));
  const ownerName = parentNode.kind === "person"
    ? (parentNode.owner || parentNode.name)
    : (parentNode.kind === "public" ? "公共" : (ctx.ownerName || parentNode.owner || ""));
  const drwOwner = ownerName || parentNode.name;
  const nextAnc = [...ctx.ancestors, parentNode.node_id];
  return sorted.map(ch => {
    const isExt = !!ch.external;
    const isPubExt = ch.kind === "resource" || ownerName === "公共";
    const canExp = !!(ch.has_children && level < 3 && !isExt);
    const isOpen = canExp && STG_TM_OPEN.has(ch.node_id);
    const isSel = STG_TM_SEL === ch.node_id;
    const hlKey = diskTmHlKey(ch);
    const isHi = hlKey && STG_TM_HI === hlKey;
    const fill = isExt ? {bg: "var(--muted)"} : diskTreemapFill(ch, ctx.mode, ownerName);
    const pctW = !isExt && ch.b > 0 ? Math.max(2, Math.min(100, (100 * ch.b) / maxB)) : 0;
    const expBtn = canExp
      ? `<button type="button" class="stg-tr-exp" data-tm-toggle="${esc(ch.node_id)}" data-dom="${esc(ctx.domId)}" aria-expanded="${isOpen}" aria-label="${esc(isOpen ? t("disk.tree_collapse") : t("disk.tree_expand"))}">${isOpen ? "▾" : "▸"}</button>`
      : `<span class="stg-tr-exp-sp" aria-hidden="true"></span>`;
    const drwHref = ch.kind !== "unscanned" && ch.node_id
      ? DH.disk(drwOwner, ctx.domId, ch.node_id)
      : "";
    const drwBtn = drwHref && !ctx.readOnly
      ? `<button type="button" class="stg-tr-ico" data-drw="${esc(drwHref)}" aria-label="${esc(t("disk.tree_open_detail_aria", {name: ch.name}))}" ${tip(t("disk.tree_open_detail_tip"))}>↗</button>`
      : "";
    const metricHtml = isExt
      ? `<span class="mut" ${tip(t("disk.tree_ext_metric_tip"))}>—</span>`
      : diskTreeMetricHtml(ch, null, ctx.sortCol, null);
    const nmText = ch.kind === "category" ? diskPubCategoryLabel(ch.name) : diskNodeLabel(ch.name, ch.kind);
    const extTag = isExt ? diskExtBadge(diskNodeExtTip(ch, isPubExt)) : diskNodeRoleTag(ch, false, ctx.isLocal && parentNode.kind === "project");
    const szHtml = isExt
      ? diskExtSizeCellHtml(ch, isPubExt)
      : `<span class="num nw">${ch.b == null ? esc(t("disk.pending_scan")) : esc(driveFmtBytes(ch.b))}</span><span class="stg-tr-bar"><i style="width:${pctW.toFixed(1)}%;background:${fill.bg}"></i></span>`;
    const rowHtml = `<div class="stg-tr stg-tr-sub stg-tr-l${level}${isSel ? " is-sel" : ""}${isHi ? " is-hl" : ""}" data-tm-row="${esc(ch.node_id)}" data-tm-sel="${esc(ch.node_id)}" data-tm-has="${canExp ? "1" : "0"}" data-tm-anc="${esc(nextAnc.join(","))}" data-dom="${esc(ctx.domId)}"${hlKey ? ` data-tm-hl="${esc(hlKey)}"` : ""} style="--tr-lv:${level}">
      <div class="stg-tr-l">${expBtn}<div class="stg-tr-main"><div class="stg-tr-top"><span class="stg-tr-nm" ${tip(nmText || "")}>${esc(nmText || "")}</span>${extTag}</div></div></div>
      <div class="stg-tr-sz">${szHtml}</div>
      <div class="stg-tr-m sm nw">${metricHtml}</div>
      <div class="stg-tr-acts">${drwBtn}</div>
    </div>`;
    return rowHtml + (isOpen ? diskTreeSubRowsHtml(ch, level + 1, {...ctx, ownerName, ancestors: nextAnc}) : "");
  }).join("") + (pack.remaining > 0 ? `<div class="stg-tr-note sm mut" style="padding-left:${level * 16 + 10}px">${LIVE ? `<button type="button" class="lnk sm" data-stg-more="tree" data-dom="${esc(ctx.domId)}" data-nid="${esc(parentNode.node_id)}" ${pack.loading ? "disabled" : ""}>${esc(pack.loading ? t("common.loading") : t("disk.load_more", {count: pack.remaining}))}</button>` : esc(t("disk.tree_sub_more_static", {count: pack.remaining}))}</div>` : "");
}
function diskTreePaneHtml(K, domId, td, opts = {}) {
  const isUser = !!(LIVE && ME && !ME.admin);
  const isLocal = diskDomains(D.disk).find(x => x.domain_id === domId)?.kind === "local";
  const sortCol = ["b", "d24", "d7", "cold"].includes(DK_SORT.col) ? DK_SORT.col : "b";
  const sortDir = DK_SORT.dir >= 0 ? 1 : -1;
  const {byName, pubOwner} = diskOwnerMetaMap(K);
  const topNodes = (td.children || []).filter(c => c && c.kind !== "unscanned");
  const seenOwners = new Set();
  const entries = topNodes.map(node => {
    const owner = node.kind === "person" ? byName.get(node.owner || node.name) : (node.kind === "public" ? pubOwner : null);
    if (owner) seenOwners.add(owner.name);
    return {node, owner};
  });
  if (!isUser && !STG_TM_ZOOM.length && Array.isArray(K?.owners)) {
    for (const o of K.owners) {
      if (!o || seenOwners.has(o.name)) continue;
      if (o.t0 == null && !(o.pending > 0)) continue;
      if (o.t0 != null && o.b > 0 && topNodes.length) continue;
      entries.push({node: null, owner: o});
    }
  }
  entries.sort((a, b) => {
    const aPend = a.node?.b == null && a.owner?.t0 == null ? 1 : 0;
    const bPend = b.node?.b == null && b.owner?.t0 == null ? 1 : 0;
    if (aPend !== bPend) return aPend - bPend;
    const aExt = a.node?.external ? 1 : 0;
    const bExt = b.node?.external ? 1 : 0;
    if (aExt !== bExt) return aExt - bExt;
    if (aExt && bExt) return ((b.node?.b || 0) - (a.node?.b || 0)) || String(a.node?.name || "").localeCompare(String(b.node?.name || ""));
    const aZero = (a.node?.b ?? a.owner?.b ?? 0) <= 0 ? 1 : 0;
    const bZero = (b.node?.b ?? b.owner?.b ?? 0) <= 0 ? 1 : 0;
    if (sortCol === "b" && aZero !== bZero) return aZero - bZero;
    const aMisc = a.node?.kind === "misc" ? 1 : 0;
    const bMisc = b.node?.kind === "misc" ? 1 : 0;
    if (sortCol === "b" && aMisc !== bMisc) return aMisc - bMisc;
    const diff = (diskTreeRowSortVal(a, sortCol) - diskTreeRowSortVal(b, sortCol)) * sortDir;
    return diff || ((b.node?.b ?? b.owner?.b ?? 0) - (a.node?.b ?? a.owner?.b ?? 0)) || ((b.node?.ext_b || 0) - (a.node?.ext_b || 0));
  });
  const maxB = Math.max(1, ...entries.filter(e => !e.node?.external).map(e => Number(e.node?.b ?? e.owner?.b) || 0));
  const sortBtns = [["b", t("disk.sort_used")], ["d24", t("disk.sort_d24")], ["d7", t("disk.sort_d7")], ["cold", t("disk.sort_cold")]].map(([col, lbl]) => {
    const on = sortCol === col;
    const arr = on ? (sortDir < 0 ? " ↓" : " ↑") : "";
    return `<button type="button" class="stg-sort-btn${on ? " on" : ""}" data-dksort="${col}" aria-pressed="${on}">${esc(lbl)}${arr}</button>`;
  }).join("");
  const rowsHtml = entries.map(({node, owner}) => {
    const isPending = !node && owner?.t0 == null;
    const isExt = !!node?.external;
    const isPubExt = node?.kind === "resource" || opts.ctxOwner === "公共";
    const nm = node ? node.name : owner.name;
    const kind = node ? node.kind : (owner.public ? "public" : (owner.person ? "person" : "directory"));
    const dispNm = diskNodeLabel(nm, kind);
    const ownKey = node?.kind === "person" ? (node.owner || nm) : (node?.owner || opts.ctxOwner || "");
    const bytes = node?.b != null ? node.b : (owner?.t0 != null ? owner.b : null);
    const fill = isExt ? {bg: "var(--muted)"} : (node ? diskTreemapFill(node, opts.mode, opts.ctxOwner) : {bg: DKC(owner.name)});
    const heat = owner && owner.t0 != null ? diskHeat(owner, burstOf(owner.name, K), K) : null;
    const canExp = !!(node && node.has_children && !isExt);
    const isOpen = canExp && STG_TM_OPEN.has(node.node_id);
    const isSel = !!(node && STG_TM_SEL === node.node_id);
    const hlKey = node ? diskTmHlKey(node) : (owner?.public ? "" : `owner:${owner.name}`);
    const isHi = hlKey && STG_TM_HI === hlKey;
    const pctW = !isExt && bytes != null && bytes > 0 ? Math.max(2, Math.min(100, (100 * bytes) / maxB)) : 0;
    const drwTarget = owner ? owner.name : (kind === "public" ? "公共" : (ownKey || nm));
    const drwHref = !isUser
      ? (node && (isLocal || (kind !== "person" && kind !== "public" && !owner)) ? DH.disk(drwTarget, domId, node.node_id) : DH.disk(drwTarget, domId))
      : "";
    const expBtn = canExp
      ? `<button type="button" class="stg-tr-exp" data-tm-toggle="${esc(node.node_id)}" data-dom="${esc(domId)}" aria-expanded="${isOpen}" aria-label="${esc(isOpen ? t("disk.tree_collapse") : t("disk.tree_expand"))}">${isOpen ? "▾" : "▸"}</button>`
      : `<span class="stg-tr-exp-sp" aria-hidden="true"></span>`;
    const extBadge = isExt ? diskExtBadge(diskNodeExtTip(node, isPubExt)) : "";
    const personExt = !isExt ? diskPersonExtBadgeHtml(node) : "";
    const tags = [
      extBadge,
      diskNodeRoleTag(node, isExt, isLocal && STG_TM_ZOOM[STG_TM_ZOOM.length - 1]?.kind === "project"),
      owner?.public && nm !== "公共资源" ? `<span class="badge b-pub nw">${esc(t("disk.bar_pub_res"))}</span>` : "",
      owner && !owner.public && !owner.person ? `<span class="sm mut nw">${esc(t("disk.dir_tag"))}</span>` : "",
      owner?.over ? `<span class="badge b-bad tag-sm" ${tip(t("disk.over_limit_tip", {limit: owner.limit}))}>${esc(t("disk.over_limit_badge"))}</span>` : "",
      heat ? heatTag(heat) : "",
    ].filter(Boolean).join("");
    const zoomBtn = canExp && !isExt
      ? `<button type="button" class="stg-tr-ico stg-tr-zoom" data-tm-zoom="${esc(node.node_id)}" data-tm-name="${esc(nm)}" data-tm-kind="${esc(kind)}" data-tm-own="${esc(ownKey)}" data-dom="${esc(domId)}" aria-label="${esc(t("disk.tree_zoom_btn_aria", {name: dispNm}))}" ${tip(t("disk.tree_zoom_btn_tip"))}>⤢</button>`
      : "";
    const drwBtn = drwHref
      ? `<button type="button" class="stg-tr-ico" data-drw="${esc(drwHref)}" aria-label="${esc(t("disk.tree_open_drw_aria", {name: dispNm}))}" ${tip(t("disk.tree_open_drw_tip"))}>↗</button>`
      : "";
    const rowAttrs = node
      ? `data-tm-row="${esc(node.node_id)}" data-tm-sel="${esc(node.node_id)}" data-tm-has="${canExp ? "1" : "0"}" data-dom="${esc(domId)}"`
      : (drwHref ? `data-drw="${esc(drwHref)}"` : "");
    const metricHtml = isExt
      ? `<span class="mut" ${tip(t("disk.tree_ext_metric_tip"))}>—</span>`
      : (isPending ? `<span class="sm mut">${esc(t("disk.tree_pending_n", {count: owner.pending}))}</span>` : diskTreeMetricHtml(node, owner, sortCol, heat));
    const szHtml = isExt
      ? diskExtSizeCellHtml(node, isPubExt)
      : `<span class="num nw">${bytes == null ? esc(t("disk.pending_scan")) : esc(driveFmtBytes(bytes))}</span><span class="stg-tr-bar"><i style="width:${pctW.toFixed(1)}%;background:${fill.bg}"></i></span>`;
    const subMeta = personExt ? `<div class="stg-tr-submeta">${personExt}</div>` : "";
    const mainRow = `<div class="stg-tr stg-tr-l1${heat ? " heat-" + heat.lv : ""}${isSel ? " is-sel" : ""}${isHi ? " is-hl" : ""}${isPending ? " is-pend" : ""}" ${rowAttrs}${hlKey ? ` data-tm-hl="${esc(hlKey)}"` : ""}>
      <div class="stg-tr-l">${expBtn}<i class="dot" style="background:${fill.bg}"></i><div class="stg-tr-main"><div class="stg-tr-top"><b class="stg-tr-nm" ${tip(dispNm)}>${esc(dispNm)}</b>${tags}</div></div></div>
      <div class="stg-tr-sz">${szHtml}</div>
      <div class="stg-tr-m sm nw">${metricHtml}</div>
      <div class="stg-tr-acts">${zoomBtn}${drwBtn}</div>
      ${subMeta}
    </div>`;
    const subRows = isOpen
      ? diskTreeSubRowsHtml(node, 2, {K, domId, td, isLocal, mode: opts.mode, sortCol, ownerName: opts.ctxOwner || "", ancestors: [], readOnly: isUser})
      : "";
    return mainRow + subRows;
  }).join("");
  const selfOwner = isUser && K ? diskSelfOwners(K).me : null;
  const userSelfFallback = isUser && K && !topNodes.length && selfOwner
    ? `<div class="stg-self-fallback"><div class="stg-bp-hd sm"><b>${esc(t("disk.tree_self_dir_title"))}</b><span class="mut">${esc(t("common.read_only"))}</span></div>${diskOwner(selfOwner.name, false, {domain: domId, compactSummary: true})}</div>`
    : "";
  const userEmptySelf = isUser && K && !selfOwner
    ? `<div class="sm mut stg-self-empty">${esc(K.person ? t("disk.tree_self_empty_person", {name: K.person}) : t("disk.tree_self_empty_me"))}</div>`
    : "";
  const byPersonHtml = isUser && K ? diskByPersonCard(K, selfOwner, {embedded: true}) : "";
  const footHint = !isUser
    ? `<div class="sm mut stg-tree-foot">${esc(t("disk.tree_foot_hint"))}</div>`
    : "";
  return `<div class="stg-tree-pane" data-stg-tree-pane="1">
    <div class="stg-sort-bar"><span class="sm mut">${esc(t("disk.sort_label"))}</span><div class="stg-sort-btns">${sortBtns}</div></div>
    <div class="stg-tree-list">${rowsHtml || userSelfFallback || `<div class="empty">${esc(td.loading ? t("common.loading") : t("disk.tree_empty"))}</div>`}${userEmptySelf}</div>
    ${byPersonHtml}
    ${footHint}
  </div>`;
}
// 在线宽表渲染已迁至 web/src/pages/disk/DiskWideTable.vue；此处仅保留共享数据模型。
function diskWideTableModel(K, domId) {
  const sortCol = ["b", "d24", "d7", "cold"].includes(DK_SORT.col) ? DK_SORT.col : "b";
  const sortDir = DK_SORT.dir >= 0 ? 1 : -1;
  if (!K?.owners?.length) return {sortCol, sortDir, highlightedKey: STG_TM_HI || "", rows: []};
  const visOwners = K.owners.filter(o => o.t0 != null || o.pending > 0).slice().sort((a, b) => {
    const aNull = a.t0 == null ? 1 : 0, bNull = b.t0 == null ? 1 : 0;
    if (aNull !== bNull) return aNull - bNull;
    const diff = ((a[sortCol] || 0) - (b[sortCol] || 0)) * sortDir;
    return diff || ((b.b || 0) - (a.b || 0));
  });
  const maxB = Math.max(1, ...visOwners.map(o => o.b || 0));
  const rows = visOwners.map(o => {
    const notScanned = o.t0 == null;
    const h = notScanned ? null : diskHeat(o, burstOf(o.name, K), K);
    const hlKey = o.public ? "" : `owner:${o.name}`;
    const dirsAll = (o.dirs || []).map(diskDirName).join(t("disk.list_sep"));
    const dot = DKC(o.name);
    return {
      key: o.name,
      name: o.name,
      label: diskNodeLabel(o.name),
      href: DH.disk(o.name, domId),
      dot,
      isPublic: !!o.public,
      isPerson: !!o.person,
      pending: o.pending || 0,
      pendingText: notScanned ? t("disk.wide_pending_row", {count: o.pending}) : "",
      pendingTip: o.pending ? t("disk.wide_pend_tip_n", {count: o.pending}) : t("disk.wide_pend_tip_oldest"),
      scannedText: notScanned ? "" : (o.pending ? t("disk.wide_pend_cell", {count: o.pending}) : ago(o.t0)),
      heatLv: h ? h.lv : "",
      heatTagHtml: h ? heatTag(h) : "",
      highlightKey: hlKey,
      pubTip: o.public ? t("disk.wide_pub_tip", {dirs: dirsAll ? t("disk.wide_pub_dirs_colon", {dirs: dirsAll}) : ""}) : "",
      pubDirsAll: dirsAll,
      pubDirsSub: o.public ? diskPubDirsText(o.dirs, 4) : "",
      over: !!o.over,
      overTip: o.over ? t("disk.over_limit_tip", {limit: o.limit}) : "",
      usedBytes: o.b || 0,
      usedText: notScanned ? "" : GB(o.b),
      usedBarHtml: notScanned ? "" : segBar([{w: 100 * (o.b || 0) / maxB, bg: dot}], {cls: "bar thin", style: "flex:1"}),
      d24Text: notScanned ? "" : dGB(o.d24),
      d24HeatHtml: !notScanned && h ? heatNum(h, dGB(o.d24)) : "",
      d7Text: notScanned ? "" : dGB(o.d7),
      d7HeatHtml: !notScanned && h ? heatNum(h, dGB(o.d7)) : "",
      sparkHtml: notScanned ? "" : mini(o.spark, dot),
      coldText: notScanned ? "" : GB(o.cold),
      filesText: notScanned ? "" : o.n.toLocaleString(),
      modifiedText: notScanned ? "" : ago(o.m),
      notScanned,
    };
  });
  return {sortCol, sortDir, highlightedKey: STG_TM_HI || "", rows};
}
function diskWorkspaceParts(K, domId = diskActiveDomainId(K)) {
  const td = diskTreeData(K, domId);
  const dom = diskActiveDomain(K || D.disk);
  const rootLabel = diskDomainLabel(dom);
  const isUser = !!(LIVE && ME && !ME.admin);
  const curDepth = diskTreeDepthNorm(STG_TM_DEPTH);
  const curMode = ["owner", "cold", "d7"].includes(STG_TM_MODE) ? STG_TM_MODE : "owner";
  const hasWideTable = !isUser && !!(K?.owners?.length) && !!(LIVE && window.__LABMON_V2__?.mountDisk);
  const curView = (STG_TM_VIEW === "table" && hasWideTable) ? "table" : (STG_TM_VIEW === "map" ? "map" : "split");
  const children = (td.children || []).filter(c => c && !c.external && c.b != null && c.b > 0)
    .slice()
    .sort((a, b) => (b.b || 0) - (a.b || 0) || String(a.name || "").localeCompare(String(b.name || "")));
  const hasExtOnly = !children.length && (td.children || []).some(c => c?.external);
  const loadedB = children.reduce((a, c) => a + (c.b || 0), 0);
  const totalB = td.node?.b != null && td.node.b > loadedB ? Number(td.node.b) : loadedB;
  const unloadedB = td.remaining > 0 && td.node?.b != null ? Math.max(0, Number(td.node.b) - loadedB) : 0;
  let mapItems = unloadedB > 0
    ? [...children, {node_id: "__unloaded__", name: t("disk.ws_unloaded_name", {count: td.remaining}), kind: "unscanned", b: unloadedB, has_children: false, is_unloaded: true, unloaded_count: td.remaining}]
    : children.slice();
  if (isUser && !STG_TM_ZOOM.length && K?.df?.used != null && !mapItems.some(x => x.kind === "unscanned")) {
    const otherB = Math.max(0, K.df.used - loadedB);
    if (otherB > GIB) {
      mapItems.push({node_id: "__other_used__", name: t("disk.bar_other_used_lbl"), kind: "unscanned", b: otherB, has_children: false});
    }
  }
  const zoomPerson = STG_TM_ZOOM.find(s => s.kind === "person");
  const ctxOwner = zoomPerson ? (zoomPerson.owner || zoomPerson.name) : (STG_TM_ZOOM[0]?.kind === "public" ? "公共" : "");
  const depthSeg = curView !== "table" ? `<div class="seg stg-depth-seg" role="radiogroup" aria-label="${esc(t("disk.ws_depth_aria"))}">
    ${[1, 2, 3].map(d => `<button type="button" role="radio" aria-checked="${curDepth === d}" class="${curDepth === d ? "on" : ""}" data-stg-tdepth="${d}">${esc(t("disk.ws_depth_opt", {n: d}))}</button>`).join("")}
  </div>` : "";
  const modeSeg = curView !== "table" ? `<div class="seg" role="radiogroup" aria-label="${esc(t("disk.ws_mode_aria"))}">
    <button type="button" role="radio" aria-checked="${curMode === "owner"}" class="${curMode === "owner" ? "on" : ""}" data-stg-tmode="owner">${esc(t("disk.ws_mode_owner"))}</button>
    <button type="button" role="radio" aria-checked="${curMode === "cold"}" class="${curMode === "cold" ? "on" : ""}" data-stg-tmode="cold">${esc(t("disk.ws_mode_cold"))}</button>
    <button type="button" role="radio" aria-checked="${curMode === "d7"}" class="${curMode === "d7" ? "on" : ""}" data-stg-tmode="d7">${esc(t("disk.ws_mode_d7"))}</button>
  </div>` : "";
  const viewSeg = `<div class="seg" role="radiogroup" aria-label="${esc(t("disk.ws_view_aria"))}">
    <button type="button" role="radio" aria-checked="${curView === "split"}" class="${curView === "split" ? "on" : ""}" data-stg-tview="split">${esc(t("disk.ws_view_split"))}</button>
    <button type="button" role="radio" aria-checked="${curView === "map"}" class="${curView === "map" ? "on" : ""}" data-stg-tview="map">${esc(t("disk.ws_view_map"))}</button>
    ${hasWideTable ? `<button type="button" role="radio" aria-checked="${curView === "table"}" class="${curView === "table" ? "on" : ""}" data-stg-tview="table">${esc(t("disk.ws_view_table"))}</button>` : ""}
  </div>`;
  const zoomBar = STG_TM_ZOOM.length ? (() => {
    const crumbs = [{node_id: "", name: rootLabel, depth: -1}, ...STG_TM_ZOOM.map((x, i) => ({...x, depth: i}))];
    const lastStep = STG_TM_ZOOM[STG_TM_ZOOM.length - 1];
    const isLocalDom = dom?.kind === "local";
    const drwBtn = !isUser && (lastStep.kind === "person" || lastStep.kind === "public")
      ? `<button type="button" class="btn mini-btn" data-drw="${esc(DH.disk(lastStep.kind === "public" ? "公共" : (lastStep.owner || lastStep.name), domId, isLocalDom ? lastStep.node_id : ""))}">${esc(t("disk.ws_drw_btn"))}</button>`
      : "";
    return `<div class="tm-zoom-bar">
      <button type="button" class="btn mini-btn" data-tm-crumb="-1">${esc(t("disk.ws_back_root"))}</button>
      <nav class="tm-crumbs sm" aria-label="${esc(t("disk.ws_crumbs_aria"))}">${crumbs.map((c, i) => {
        const last = i === crumbs.length - 1;
        return `${i > 0 ? `<span class="tm-csep" aria-hidden="true">/</span>` : ""}${last
          ? `<span class="tm-crumb on" aria-current="location">${esc(c.name)}</span>`
          : `<button type="button" class="tm-crumb" data-tm-crumb="${c.depth}">${esc(c.name)}</button>`}`;
      }).join("")}</nav>
      <span class="sp"></span>${drwBtn}
    </div>`;
  })() : "";
  const reconcileHtml = !STG_TM_ZOOM.length && !isUser && K?.df?.used != null && totalB > 0
    ? (() => {
        const diff = K.df.used - totalB;
        if (Math.abs(diff) <= GIB) return "";
        if (diff > 0) return `<div class="sm mut tm-reconcile">${esc(t("disk.ws_reconcile_pos", {df: driveFmtBytes(K.df.used), tree: driveFmtBytes(totalB), diff: driveFmtBytes(diff)}))}</div>`;
        return `<div class="sm mut tm-reconcile">${esc(t("disk.ws_reconcile_neg", {tree: driveFmtBytes(totalB), df: driveFmtBytes(K.df.used)}))}</div>`;
      })()
    : "";
  const moreHtml = td.remaining > 0
    ? `<div class="stg-more-row"><button type="button" class="btn mini-btn" data-stg-more="tree" data-dom="${esc(domId)}" data-nid="${esc(td.nodeId || "")}" ${td.loading ? "disabled" : ""}>${esc(td.loading ? t("common.loading") : t("disk.load_more", {count: td.remaining}))}</button></div>`
    : "";
  const errHtml = td.err
    ? `<div class="rn-err sm" style="margin-bottom:6px">${esc(t("disk.ws_tree_err", {err: td.err}))} <button type="button" class="lnk" data-stg-retry="tree" data-dom="${esc(domId)}" data-nid="${esc(td.nodeId || "")}">${esc(t("common.retry"))}</button></div>`
    : "";
  const emptyHtml = `<div class="empty">${esc(hasExtOnly ? t("disk.ws_empty_ext") : (td.loading && !children.length ? t("disk.ws_empty_loading") : (td.err ? t("disk.ws_empty_err") : t("disk.ws_empty_none"))))}</div>`;
  const pathPrefix = STG_TM_ZOOM.map(x => x.name).join(" / ");
  const mapW = curView === "map" ? 1080 : 740;
  const mapH = curView === "map" ? 440 : 420;
  const mapBlock = mapItems.length
    ? `<div class="tm-canvas">
        ${diskTreemapSvg(mapItems, mapW, mapH, curMode, {cls: "tm-svg tm-svg-dsk", maxItems: 18, minFrac: 0.01, idSuffix: "d", domId, ctxOwner, depth: curDepth, K, td, pathPrefix})}
        ${diskTreemapSvg(mapItems, 340, 200, curMode, {cls: "tm-svg tm-svg-mob", maxItems: 6, minFrac: 0.025, idSuffix: "m", domId, ctxOwner, depth: 1, K, td, pathPrefix})}
      </div>${diskTreemapLegend(curMode)}`
    : emptyHtml;
  const ctrlHtml = `${depthSeg}${modeSeg}${viewSeg}`;
  const html = curView === "table"
    ? ""
    : `<section class="card stg-ws-card" data-stg-tm="1" data-tm-depth="${curDepth}" data-tm-mode="${curMode}" data-tm-view="${curView}">
    <div class="chd wrap stg-ws-hd">
      <b>${esc(t("disk.ws_title"))}</b>${helpTip("disk_overview")}
      <span class="sp"></span>
      <div class="stg-ws-ctrl">${ctrlHtml}</div>
    </div>
    ${zoomBar}${errHtml}${curView === "map"
      ? `<div class="stg-ws-map-only">${mapBlock}${moreHtml}${reconcileHtml}</div>`
      : `<div class="stg-ws-grid">
      <div class="stg-ws-left">${mapBlock}${moreHtml}${reconcileHtml}</div>
      <div class="stg-ws-right">${diskTreePaneHtml(K, domId, td, {mode: curMode, ctxOwner})}</div>
    </div>`}
  </section>`;
  return {
    curDepth,
    curMode,
    curView,
    title: t("disk.ws_title"),
    helpHtml: helpTip("disk_overview"),
    ctrlHtml,
    zoomHtml: zoomBar,
    errHtml,
    html,
    wideTable: curView === "table" ? diskWideTableModel(K, domId) : null,
  };
}
function diskWorkspaceSection(K, domId = diskActiveDomainId(K)) {
  return diskWorkspaceParts(K, domId).html;
}

// Google Drive 共享目录白名单标签与多共享盘选项卡（#1374，复用唯一 resourceTabs / storageOverviewCard / storageBar / storageTrendSvg）
function driveSharedLabel(name) {
  const keys = {
    datasets: "disk.drive_shared_datasets",
    weights: "disk.drive_shared_weights",
    envs: "disk.drive_shared_envs",
    cache: "disk.drive_shared_cache",
    "tmp-transfer": "disk.drive_shared_tmp",
  };
  return keys[name] ? t(keys[name]) : name;
}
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

const TIB = 1024 * GIB;
/** 字节格式化（供存储总览、外挂盘余量、Google Drive 与子目录明细共用）。 @param {number | null | undefined} b */
function driveFmtBytes(b) {
  if (b == null || !Number.isFinite(Number(b))) return "—";
  const n = Math.max(0, Number(b));
  if (n >= TIB) {
    const tb = n / TIB;
    return (tb >= 100 ? String(Math.round(tb)) : g1(tb)) + " TiB";
  }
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



/** 多共享盘顶栏选项卡模型（复用全站唯一 resourceTabs；仅一类存储域时不显冗余选项卡）。 */
function diskTabsModel(r = route()) {
  const hasPlatform = !!(D.disk?.df || D.disk?.error);
  const {all} = driveStoragePools();
  const hasDrive = all.length > 0;
  /** @type {[string, string, string][]} */
  const tabs = [];
  if (hasPlatform) tabs.push(["all", t("disk.tab_platform"), ""]);
  if (hasDrive) {
    const low = all.some(p => !!p?.drive_storage?.space_low);
    const ct = all.length > 1 ? `<span class="ct${low ? " bad" : ""}">${all.length}</span>` : (low ? `<span class="ct bad">!</span>` : "");
    tabs.push(["drive", "Google Drive", ct]);
  }
  let activeTab = r?.tab === "drive" ? "drive" : "all";
  if (activeTab === "all" && !hasPlatform && hasDrive) activeTab = "drive";
  return {hasPlatform, hasDrive, tabs, activeTab};
}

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
    const labelTxt = isProj ? name : driveSharedLabel(name);
    const pctNum = showPct ? (Math.round(1000 * bytes / denomBytes) / 10) : null;
    const barW = denomBytes > 0 ? Math.max(bytes > 0 ? 1 : 0, Math.min(100, 100 * bytes / denomBytes)) : 0;
    const projLink = isProj && visibleProject(name)
      ? `<a class="drive-proj-lnk sm nw" href="#/p/${encodeURIComponent(name)}" ${tip(t("disk.drive_proj_tip", {name}))}>${esc(t("disk.drive_proj_lnk"))}</a>`
      : "";
    const metaRight = [
      pctNum != null ? `${pctNum.toFixed(1)}%` : "",
      files > 0 ? t("disk.drive_files_n", {count: files.toLocaleString()}) : "",
    ].filter(Boolean).join(" · ");
    const subCountTxt = subdirs.length ? `<span class="sm mut nw">${esc(t("disk.drive_subdirs_n", {count: subdirs.length}))}</span>` : "";
    const mainRow = `<tr class="drive-dir-row${open ? " is-open" : ""}" tabindex="0" role="button" aria-expanded="${open}" data-drive-exp="${esc(expKey)}">
      <td><span class="drive-dir-name"><span class="drive-chev" aria-hidden="true">${icon("chev")}</span><i class="dot" style="background:${dotCol}"></i><b>${esc(labelTxt)}</b>${subCountTxt}${projLink}</span></td>
      <td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: barW, bg: dotCol}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dkg">${driveFmtBytes(bytes)}</span></div></td>
      <td class="r sm mut nw">${esc(metaRight) || "—"}</td>
    </tr>`;
    if (!open) return mainRow;
    const subDenom = Math.max(bytes, subdirs.reduce((a, x) => a + Math.max(0, Number(x?.bytes) || 0), 0), 1);
    if (!subdirs.length) {
      const emptyTxt = files > 0 ? t("disk.drive_sub_empty_files", {count: files.toLocaleString()}) : t("disk.drive_sub_empty");
      return mainRow + `<tr class="drive-sub-row drive-sub-empty-row" data-drive-sub="${esc(expKey)}"><td colspan="3" class="sm mut drive-sub-name">${esc(emptyTxt)}</td></tr>`;
    }
    const subRows = subdirs.map(sd => {
      const sName = String(sd?.name || "");
      const sBytes = Math.max(0, Number(sd?.bytes) || 0);
      const sFiles = Math.max(0, Math.round(Number(sd?.files) || 0));
      const sPct = Math.round(1000 * sBytes / subDenom) / 10;
      const sW = Math.max(sBytes > 0 ? 2 : 0, Math.min(100, 100 * sBytes / subDenom));
      const sMeta = [`${sPct.toFixed(1)}%`, sFiles > 0 ? t("disk.drive_files_n", {count: sFiles.toLocaleString()}) : ""].filter(Boolean).join(" · ");
      return `<tr class="drive-sub-row" data-drive-sub="${esc(expKey)}">
        <td class="drive-sub-name"><code>${esc(sName)}</code></td>
        <td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: sW, bg: dotCol}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dkg">${driveFmtBytes(sBytes)}</span></div></td>
        <td class="r sm mut nw">${esc(sMeta)}</td>
      </tr>`;
    }).join("");
    return mainRow + subRows;
  }).join("");
}

/** 表格分组标题行。 @param {string} title @param {string} [sub] */
function driveGroupHeaderRow(title, sub = "") {
  return `<tr class="drive-grp-hd"><td colspan="3"><b>${esc(title)}</b>${sub ? ` <span class="sm mut">${esc(sub)}</span>` : ""}</td></tr>`;
}

/** 第一区「我的 Google Drive」单卡（池主视角，复用 storageOverviewCard / storageBar / storageTrendSvg）。 @param {any} pool @param {{inDrawer?: boolean}} [opts] */
function driveOwnerCard(pool, opts = {}) {
  const ds = driveStorageForPool(pool);
  const pid = String(pool?.pool_id || "");
  const syncedAt = pool?.drive_summary?.at ?? pool?.drive?.at ?? pool?.drive?.updated_at ?? null;
  const subParts = [
    pool?.label ? esc(pool.label) : "",
    pool?.drive?.remote ? t("disk.drive_remote_sub", {code: `<code>${esc(pool.drive.remote)}</code>`}) : "",
    syncedAt ? esc(t("disk.drive_synced_at", {at: tsNear(syncedAt)})) : "",
  ].filter(Boolean).join(" · ");
  const navLink = opts.inDrawer
    ? `<a class="btn mini-btn" href="#/disk/drive/${encodeURIComponent(pid)}">${esc(t("disk.drive_goto_disk"))}</a>`
    : `<a class="btn mini-btn" href="#/colab/mine">${esc(t("disk.drive_colab_btn"))}</a>`;
  if (!ds) {
    return `<div data-drive-pool="${esc(pid)}" data-drive-zone="owner">${storageOverviewCard({
      title: t("disk.drive_owner_title"),
      sub: subParts || esc(t("disk.drive_owner_only_me")),
      help: helpTip("colab_drive"),
      extra: `<span class="sp"></span>${navLink}`,
      card: true,
      cls: "drive-owner-card",
      emptyHtml: `<div class="sm mut">${t("disk.drive_owner_empty_html")}</div>`,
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
  const driftTip = shrinkScale < 1 ? t("disk.drive_drift_tip") : "";

  // 顶部总额度分段条（复用唯一 storageBar）
  const segs = [];
  /** @type {[string, string, string][]} */
  const legend = [];
  if (projB > 0) {
    segs.push(seg(barP(projB), "var(--accent)", t("disk.drive_seg_proj_tip", {size: driveFmtBytes(projB), tip: driftTip}), t("disk.drive_seg_proj")));
    legend.push(["var(--accent)", t("disk.drive_legend_item", {label: t("disk.drive_seg_proj"), size: driveFmtBytes(projB)}), ""]);
  }
  if (memB > 0) {
    segs.push(seg(barP(memB), "var(--heat)", t("disk.drive_seg_mem_tip", {size: driveFmtBytes(memB), tip: driftTip}), t("disk.drive_seg_mem")));
    legend.push(["var(--heat)", t("disk.drive_legend_item", {label: t("disk.drive_seg_mem"), size: driveFmtBytes(memB)}), ""]);
  }
  if (shB > 0) {
    segs.push(seg(barP(shB), "var(--pub)", t("disk.drive_seg_shared_tip", {size: driveFmtBytes(shB), tip: driftTip}), t("disk.drive_seg_shared")));
    legend.push(["var(--pub)", t("disk.drive_legend_item", {label: t("disk.drive_seg_shared"), size: driveFmtBytes(shB)}), ""]);
  }
  if (otherB != null && otherB > 0) {
    segs.push(seg(P(otherB), "var(--muted)", t("disk.drive_seg_other_tip", {size: driveFmtBytes(otherB)}), t("disk.drive_seg_other"), "hatch"));
    legend.push(["var(--muted)", t("disk.drive_legend_item", {label: t("disk.drive_seg_other"), size: driveFmtBytes(otherB)}), "hatch"]);
  }
  if (trashB > 0) {
    segs.push(seg(P(trashB), "var(--warn)", t("disk.drive_seg_trash_tip", {size: driveFmtBytes(trashB)}), t("disk.drive_seg_trash"), "hatch"));
    legend.push(["var(--warn)", t("disk.drive_legend_item", {label: t("disk.drive_seg_trash"), size: driveFmtBytes(trashB)}), "hatch"]);
  }
  if (totalB > 0) legend.push(["var(--bad)", t("disk.drive_legend_warn"), ""]);

  // 横幅：回收站清理、空间紧张、截断、离池残留、目录扫描过期
  const cleanupCmd = "labmon colab drive-cleanup";
  const trashActs = trashB > 0
    ? `<div class="drive-trash-acts"><a class="btn mini-btn" href="https://drive.google.com/drive/trash" target="_blank" rel="noopener">${esc(t("disk.drive_trash_open"))}</a><button type="button" class="btn mini-btn" data-copy="${cleanupCmd}">${esc(t("disk.drive_trash_copy"))}</button></div>`
    : "";
  const banners = [];
  const members = Array.isArray(ds.members) ? ds.members : [];
  const exMembers = members.filter(m => m && m.in_pool === false);
  if (trashAlert) {
    banners.push({
      kind: high ? "bad" : "warn",
      html: high
        ? t("disk.drive_banner_trash_hi", {pct: usedPct, size: driveFmtBytes(trashB), acts: trashActs})
        : t("disk.drive_banner_trash", {size: driveFmtBytes(trashB), acts: trashActs}),
    });
  } else if (high) {
    banners.push({
      kind: usedPct >= 95 ? "bad" : "warn",
      html: t("disk.drive_banner_high", {pct: usedPct, free: freeB != null ? t("disk.drive_banner_high_free", {size: driveFmtBytes(freeB)}) : "", acts: trashActs}),
    });
  } else if (trashB > 0) {
    banners.push({kind: "note", html: t("disk.drive_banner_trash_note", {size: driveFmtBytes(trashB), acts: trashActs})});
  }
  if (shrinkScale < 1) {
    banners.push({
      kind: "note",
      html: t("disk.drive_banner_drift", {live: driveFmtBytes(liveB), scan: driveFmtBytes(scanLiveB)}),
    });
  }
  if (exMembers.length) {
    const exTxt = exMembers.map(m => t("disk.drive_ex_mem_item", {user: esc(m.user), size: driveFmtBytes(m.bytes)})).join(t("disk.list_sep"));
    banners.push({kind: "warn", html: t("disk.drive_banner_ex_mem", {items: exTxt})});
  }
  if (ds.truncated) {
    banners.push({kind: "warn", html: esc(t("disk.drive_banner_trunc_owner"))});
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
  const trendHtml = storageTrendSvg(histPts, {compact: false, label: t("disk.drive_trend_label"), color: high ? "var(--warn)" : "var(--accent)"});

  // 4 组收纳表格
  /** @type {string[]} */
  const bkRows = [];
  const projects = Array.isArray(ds.projects) ? ds.projects : [];
  bkRows.push(driveGroupHeaderRow(t("disk.drive_seg_proj"), projects.length ? t("disk.drive_grp_proj_sub_open") : t("disk.drive_grp_proj_sub_empty")));
  if (projects.length) {
    bkRows.push(driveDirRowsHtml(pid, "proj", projects, denomB, {kind: "project", showPct: totalB > 0}));
  } else {
    bkRows.push(`<tr><td colspan="3" class="sm mut">${esc(t("disk.drive_proj_empty"))}</td></tr>`);
  }

  if (members.length) {
    bkRows.push(driveGroupHeaderRow(t("disk.drive_grp_mem_title"), t("disk.drive_grp_mem_sub")));
    const sortedMem = members.slice().sort((a, b) => (a.in_pool === b.in_pool ? 0 : a.in_pool ? -1 : 1) || (b.bytes || 0) - (a.bytes || 0));
    sortedMem.forEach((m, idx) => {
      const uName = String(m?.user || "");
      const mBytes = Math.max(0, Number(m?.bytes) || 0);
      const inPool = m?.in_pool !== false;
      const col = inPool ? (typeof poolMemColor === "function" ? poolMemColor(uName, idx) : "var(--heat)") : "var(--muted)";
      const pctNum = totalB > 0 ? (Math.round(1000 * mBytes / totalB) / 10) : null;
      const barW = denomB > 0 ? Math.max(mBytes > 0 ? 1 : 0, Math.min(100, 100 * mBytes / denomB)) : 0;
      const stTag = inPool ? `<span class="badge b-mute tag-sm">${esc(t("disk.drive_mem_in_pool"))}</span>` : `<span class="badge b-warn tag-sm">${esc(t("disk.drive_mem_ex_pool"))}</span>`;
      bkRows.push(`<tr class="drive-member-row">
        <td><i class="dot${inPool ? "" : " hatch"}" style="background:${col}"></i> <b>${esc(uName)}</b> ${stTag}</td>
        <td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: barW, bg: col, cls: inPool ? "" : "hatch"}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dkg">${driveFmtBytes(mBytes)}</span></div></td>
        <td class="r sm mut nw">${pctNum != null ? `${pctNum.toFixed(1)}%` : "—"}</td>
      </tr>`);
    });
  }

  const sharedDirs = Array.isArray(ds.shared_dirs) ? ds.shared_dirs : [];
  bkRows.push(driveGroupHeaderRow(t("disk.drive_grp_shared_title"), sharedDirs.length ? t("disk.drive_grp_shared_sub_open") : t("disk.drive_grp_shared_sub_empty")));
  if (sharedDirs.length) {
    bkRows.push(driveDirRowsHtml(pid, "shared", sharedDirs, denomB, {kind: "shared", showPct: totalB > 0}));
  } else {
    bkRows.push(`<tr><td colspan="3" class="sm mut">${esc(t("disk.drive_shared_empty"))}</td></tr>`);
  }

  bkRows.push(driveGroupHeaderRow(t("disk.drive_grp_other_title"), t("disk.drive_grp_other_sub")));
  const otherPct = otherB != null && totalB > 0 ? `${(Math.round(1000 * otherB / totalB) / 10).toFixed(1)}%` : "—";
  const otherW = otherB != null && denomB > 0 ? Math.max(otherB > 0 ? 1 : 0, Math.min(100, 100 * otherB / denomB)) : 0;
  bkRows.push(`<tr class="drive-other-row">
    <td><i class="dot hatch" style="background:var(--muted)"></i> ${esc(t("disk.drive_grp_other_title"))} <span class="sm mut">${esc(t("disk.drive_other_non_labmon"))}</span></td>
    <td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: otherW, bg: "var(--muted)", cls: "hatch"}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dkg">${otherB != null ? driveFmtBytes(otherB) : "—"}</span></div></td>
    <td class="r sm mut nw">${otherPct}</td>
  </tr>`);

  const kpis = [
    {
      k: esc(t("disk.drive_kpi_used")),
      v: totalB > 0 ? `${driveFmtGb(effUsedB / GIB)}<small> / ${driveFmtGb(totalB / GIB)} GiB</small>` : `${driveFmtBytes(effUsedB)}`,
      sub: esc(totalB > 0 ? t("disk.drive_kpi_used_sub", {pct: usedPct, free: driveFmtBytes(freeB)}) : t("disk.drive_kpi_no_quota")),
      bad: usedPct >= 95,
      warn: high && usedPct < 95,
    },
    {k: esc(t("disk.drive_kpi_live")), v: `${driveFmtBytes(liveB)}`, sub: esc(t("disk.drive_kpi_live_sub"))},
    {k: esc(t("disk.drive_seg_trash")), v: `${driveFmtBytes(trashB)}`, sub: esc(trashB > 0 ? t("disk.drive_kpi_trash_sub_has") : t("disk.drive_kpi_trash_sub_empty")), warn: trashAlert},
    {k: esc(t("disk.drive_seg_proj")), v: `${driveFmtBytes(projB)}`, sub: esc(t("disk.drive_kpi_proj_sub", {count: projects.length}))},
  ];
  const badges = high ? `<span class="badge ${usedPct >= 95 ? "b-bad" : "b-warn"}">${esc(t("disk.drive_space_low"))}</span>` : "";

  return `<div data-drive-pool="${esc(pid)}" data-drive-zone="owner">${storageOverviewCard({
    title: t("disk.drive_owner_title"),
    sub: subParts,
    badges,
    help: helpTip("colab_drive"),
    extra: `<span class="sp"></span>${navLink}`,
    card: true,
    cls: "drive-owner-card",
    kpis,
    barHtml: storageBar(segs, {warnPct: totalB > 0 ? 85 : null, warnTip: t("disk.drive_warn_tip"), legend}),
    banners,
    trendHtml,
    breakdownTitle: esc(t("disk.drive_bk_title")),
    breakdownCols: [[t("disk.drive_bk_col_dir"), false], [t("disk.col_used"), false], [t("disk.drive_bk_col_meta"), true]],
    breakdownRows: bkRows,
    footHtml: t("disk.drive_foot"),
  })}</div>`;
}

/** 第二区「共享给我的池目录」单池卡片（仅本人项目与池内公共目录，不展示池主私有配额）。 @param {any} pool @param {{inDrawer?: boolean}} [opts] */
function driveSharedCard(pool, opts = {}) {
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
  rows.push(driveGroupHeaderRow(t("disk.drive_sh_grp_mine"), projects.length ? t("disk.drive_sh_grp_mine_sub", {size: driveFmtBytes(projSum)}) : t("disk.drive_grp_proj_sub_empty")));
  if (projects.length) {
    rows.push(driveDirRowsHtml(pid, "sproj", projects, maxItemB, {kind: "project", showPct: false}));
  } else {
    rows.push(`<tr><td colspan="3" class="sm mut">${esc(t("disk.drive_sh_mine_empty"))}</td></tr>`);
  }
  rows.push(driveGroupHeaderRow(t("disk.drive_sh_grp_pub"), sharedDirs.length ? t("disk.drive_sh_grp_mine_sub", {size: driveFmtBytes(shSum)}) : t("disk.drive_sh_grp_pub_empty")));
  if (sharedDirs.length) {
    rows.push(driveDirRowsHtml(pid, "sshared", sharedDirs, maxItemB, {kind: "shared", showPct: false}));
  } else {
    rows.push(`<tr><td colspan="3" class="sm mut">${esc(t("disk.drive_sh_pub_empty"))}</td></tr>`);
  }

  const spaceBadge = ds.space_low
    ? `<span class="badge b-warn" ${tip(t("disk.drive_sh_space_tip"))}>${esc(t("disk.drive_space_low"))}</span>`
    : "";
  const banners = [];
  if (ds.space_low) {
    banners.push({kind: "warn", html: esc(t("disk.drive_sh_space_banner"))});
  }
  if (ds.truncated) {
    banners.push({kind: "note", html: esc(t("disk.drive_sh_trunc_banner"))});
  }
  const subParts = [
    owner ? esc(t("disk.drive_sh_owner_sub", {owner})) : "",
    syncedAt ? esc(t("disk.drive_synced_at", {at: tsNear(syncedAt)})) : esc(t("disk.drive_sh_not_synced")),
  ].filter(Boolean).join(" · ");

  const myDrive = opts.inDrawer ? (typeof colabMyDriveOf === "function" ? colabMyDriveOf(pool) : (pool?.my_drive || null)) : null;
  const dm = myDrive && typeof colabDriveShareMeta === "function" ? colabDriveShareMeta(myDrive) : null;
  const isShared = !!(dm && dm.state === "shared" && !dm.externalAccess);
  const shareBadge = opts.inDrawer && dm
    ? `<span class="badge ${dm.level === "ok" ? "b-ok" : dm.level === "bad" ? "b-bad" : dm.level === "warn" ? "b-warn" : dm.level === "acc" ? "b-acc" : "b-mute"} tag-sm" data-colab-mydrive="${esc(pid)}" data-share-state="${esc(dm.state || "")}">${esc(dm.badge)}</span>`
    : "";
  const openDriveLink = opts.inDrawer && isShared && dm.webViewLink
    ? `<a class="btn mini-btn" href="${esc(dm.webViewLink)}" target="_blank" rel="noopener noreferrer" data-colab-drive-link="${esc(pid)}">${esc(t("colab.ck_open_drive"))}</a>`
    : "";
  const navLink = opts.inDrawer
    ? `<a class="btn mini-btn" href="#/disk/drive/${encodeURIComponent(pid)}">${esc(t("disk.drive_goto_disk"))}</a>`
    : `<a class="btn mini-btn" href="#/colab/shared">${esc(t("disk.drive_sh_view_pool"))}</a>`;
  return `<section class="card drive-shared-card" data-drive-pool="${esc(pid)}" data-drive-zone="shared">
    <div class="chd wrap"><b>${esc(label)}</b>${shareBadge}${spaceBadge}<span class="sm mut">${subParts}</span><span class="sp"></span>${openDriveLink}${navLink}</div>
    ${banners.map(b => `<div class="storage-banner sb-${esc(b.kind)} sm">${b.html}</div>`).join("")}
    <div class="scroll"><table class="dku storage-bktbl drive-tbl"><tr><th>${esc(t("disk.tm_root_dir"))}</th><th>${esc(t("disk.col_used"))}</th><th class="r">${esc(t("disk.col_files"))}</th></tr>${rows.join("")}</table></div>
  </section>`;
}

/** 共享盘 → Google Drive 选项卡整页（两区隔离；未开个人池仅加入共享池时直接置顶第二区）。 @param {string} [_targetPoolId] */
function driveTab(_targetPoolId = "") {
  const {mine, sharedByOthers} = driveStoragePools();
  if (!mine.length && !sharedByOthers.length) {
    return `<div class="card empty">${t("disk.drive_tab_empty")}</div>`;
  }
  let html = "";
  if (mine.length) {
    html += mine.map(p => driveOwnerCard(p)).join("");
  }
  if (sharedByOthers.length) {
    const hd = `<div class="drive-sec-hd"><h2 class="sm">${esc(t("disk.drive_sh_sec_title"))}</h2><span class="sm mut">${esc(t("disk.drive_sh_sec_sub"))}</span></div>`;
    html += `<div class="drive-shared-zone" data-drive-shared-zone="1">${hd}${sharedByOthers.map(p => driveSharedCard(p)).join("")}</div>`;
  }
  return html;
}

/** Colab 池左中栏资源水位框内的紧凑 Drive 资源摘要行（与 CU 行同款样式，打开独立侧滑抽屉 #/colab/drive/<pid>）。 @param {any} pool */
function colabDriveResRow(pool) {
  if (typeof colabIsObserver === "function" && colabIsObserver(pool)) return "";
  const pid = String(pool?.pool_id || "");
  const href = DH.colabDrive(pid);
  const ds = driveStorageForPool(pool);
  let body = "";
  let rightExtra = "";
  let rowCls = "";
  /** @type {string[]} */
  const tipParts = [];
  if (pool?.is_owner) {
    if (!ds) {
      body = `<span class="colab-drive-val sm mut">${esc(t("disk.drive_strip_unsynced"))}</span>`;
      tipParts.push(t("disk.drive_strip_unsynced_desc"));
    } else {
      const totalB = ds.total_bytes != null && ds.total_bytes > 0 ? Number(ds.total_bytes) : 0;
      const usedB = ds.used_bytes != null ? Math.max(0, Number(ds.used_bytes)) : null;
      const trashB = Math.max(0, Number(ds.trash_bytes) || 0);
      const usedPct = totalB > 0 && usedB != null ? Math.min(100, Math.round(100 * usedB / totalB)) : null;
      const crit = usedPct != null && usedPct >= 95;
      const high = !!ds.space_low || (usedPct != null && usedPct >= 85);
      if (crit) rowCls = " is-bad";
      else if (high) rowCls = " is-low";
      const quotaTxt = totalB > 0 && usedB != null
        ? `<span class="colab-drive-val sm num">${driveFmtGb(usedB / GIB)} / ${driveFmtGb(totalB / GIB)} GiB</span>`
        : usedB != null
          ? `<span class="colab-drive-val sm num">${t("disk.drive_strip_used", {size: driveFmtBytes(usedB)})}</span>`
          : `<span class="colab-drive-val sm mut">${esc(t("disk.drive_strip_synced_dist"))}</span>`;
      const pctBadge = usedPct != null
        ? `<span class="badge ${crit ? "b-bad" : high ? "b-warn" : "b-mute"} tag-sm num">${usedPct}%</span>`
        : (ds.space_low ? `<span class="badge b-warn tag-sm">${esc(t("disk.drive_space_low"))}</span>` : "");
      if (usedPct != null) tipParts.push(t("disk.drive_strip_pct", {pct: usedPct}));
      if (ds.space_low) tipParts.push(t("disk.drive_space_low"));
      if (trashB > 0) tipParts.push(t("disk.drive_strip_trash", {size: driveFmtBytes(trashB)}));
      body = `${quotaTxt}${pctBadge}`;
    }
  } else {
    const projects = Array.isArray(ds?.projects) ? ds.projects : [];
    const projSum = projects.reduce((a, x) => a + Math.max(0, Number(x?.bytes) || 0), 0);
    const spaceBadge = ds?.space_low ? `<span class="badge b-warn tag-sm">${esc(t("disk.drive_space_low"))}</span>` : "";
    if (ds?.space_low) rowCls = " is-low";
    const myDrive = typeof colabMyDriveOf === "function" ? colabMyDriveOf(pool) : (pool?.my_drive || null);
    const dm = myDrive && typeof colabDriveShareMeta === "function" ? colabDriveShareMeta(myDrive) : null;
    const isShared = !!(dm && dm.state === "shared" && !dm.externalAccess);
    const shareBadge = isShared
      ? `<span class="badge b-ok tag-sm" data-colab-mydrive="${esc(pid)}" data-share-state="shared">${esc(dm.badge)}</span>`
      : "";
    if (isShared) {
      const setup = typeof colabDriveSetupMeta === "function" ? colabDriveSetupMeta(pool) : null;
      tipParts.push(t(setup?.autoSyncReady ? "colab.md_ready_auto" : "colab.md_ready_share"));
      if (dm.webViewLink) {
        rightExtra = `<a class="colab-res-lnk sm nw" href="${esc(dm.webViewLink)}" target="_blank" rel="noopener noreferrer" data-colab-drive-link="${esc(pid)}">${esc(t("colab.ck_open_drive"))}</a>`;
      }
    }
    const mineTxt = projects.length
      ? `<span class="colab-drive-val sm num">${t("disk.drive_strip_my_dirs", {size: driveFmtBytes(projSum), count: projects.length})}</span>`
      : (isShared ? "" : `<span class="colab-drive-val sm mut">${esc(t("disk.drive_strip_see_shared"))}</span>`);
    if (isShared && !projects.length) tipParts.push(t("disk.drive_strip_see_shared"));
    body = `${spaceBadge}${shareBadge}${mineTxt}`;
  }
  const midTip = tipParts.length ? ` ${tip(tipParts.join("\n"))}` : "";
  return `<div class="colab-cu-strip colab-drive-row${rowCls}" data-colab-drive-row="${esc(pid)}"><span class="pres-lbl">Drive</span><span class="colab-res-mid"${midTip}>${body}</span><span class="colab-res-acts">${rightExtra}<a class="colab-res-lnk sm nw" href="${esc(href)}" data-drw="${esc(href)}">${esc(t("colab.res_detail_link"))}</a></span></div>`;
}

/**
 * 独立侧滑抽屉「Google Drive 明细」（#/colab/drive/<pool_id>）：直接复用 driveOwnerCard / driveSharedCard，
 * 右上角提供次入口「前往存储页 →」（#/disk/drive/<pool_id>）。
 * @param {string} pid
 */
function colabDriveDrawer(pid) {
  const raw = typeof colabPoolsList === "function" ? colabPoolsList() : [];
  const p = raw.find(x => x && x.pool_id === pid);
  if (!p) {
    return dHead(`<span class="fav">${icon("cloud")}</span>`, esc(t("member.sh_db_colab_drive")), esc(pid))
      + `<div class="db"><div class="card empty">${esc(t("disk.drive_drw_empty"))}</div></div>`
      + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
  }
  const titleTxt = p.is_owner ? t("disk.drive_drw_title_owner") : t("member.sh_db_colab_drive");
  const body = p.is_owner ? driveOwnerCard(p, {inDrawer: true}) : driveSharedCard(p, {inDrawer: true});
  return dHead(`<span class="fav">${icon("cloud")}</span>`, esc(titleTxt), esc(`${p.label || pid} · ${pid}`), "", helpTip("colab_drive"))
    + `<div class="db">${body}</div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
}

function diskByPersonCard(K, me, opts = {}) {
  const raw = Array.isArray(K?.by_person) ? K.by_person : [];
  const list = raw.filter(r => r && typeof r.name === "string" && r.name && typeof r.b === "number" && Number.isFinite(r.b) && r.b >= 0);
  if (!list.length) return "";
  const maxB = Math.max(1, ...list.map(r => r.b));
  const totB = K?.df?.total > 0 ? K.df.total : 0;
  const rows = list.map((r, idx) => {
    const isSelf = !!((K.person && r.name === K.person) || (me && !me.public && r.name === me.name));
    const col = isSelf ? (knownPersonColor(r.name) || "var(--accent)") : poolMemColor(r.name, idx);
    const pct = totB > 0 ? `${Math.round(100 * r.b / totB)}%` : "—";
    const meBadge = isSelf ? ` <span class="badge b-ok pm-me">${esc(t("disk.bp_you"))}</span>` : "";
    return `<tr${isSelf ? ' class="dk-bp-self"' : ""}><td><i class="dot" style="background:${esc(col)}"></i> <b>${esc(r.name)}</b>${meBadge}</td>`
      + `<td class="dkb"><div class="row" style="flex-wrap:nowrap">${segBar([{w: 100 * r.b / maxB, bg: col}], {cls: "bar thin", style: "flex:1"})}<span class="sm num nw bar-val w-dk">${GB(r.b)} GiB</span></div></td>`
      + `<td class="r sm num mut">${pct}</td></tr>`;
  }).join("");
  if (opts.embedded) {
    return `<div class="stg-bp-box" data-disk-by-person="1">
      <div class="stg-bp-hd sm"><b>${esc(t("disk.bp_title"))}</b><span class="mut">${esc(t("disk.bp_sub_embed"))}</span></div>
      <div class="scroll"><table class="dku storage-bktbl dk-by-person"><tr><th>${esc(t("disk.bp_col_member"))}</th><th>${esc(t("disk.bp_col_total"))}</th><th class="r">${esc(t("disk.bp_col_share"))}</th></tr>${rows}</table></div>
    </div>`;
  }
  return `<div class="card" data-disk-by-person="1"><div class="chd wrap"><b>${esc(t("disk.bp_title"))}</b><span class="sm mut">${esc(t("disk.bp_sub_card"))}</span></div>`
    + `<div class="scroll"><table class="dku storage-bktbl dk-by-person"><tr><th>${esc(t("disk.bp_col_member"))}</th><th>${esc(t("disk.bp_col_total"))}</th><th class="r">${esc(t("disk.bp_col_share"))}</th></tr>${rows}</table></div></div>`;
}

function diskExtMountsHtml(dom) {
  const raw = Array.isArray(dom?.ext_mounts) ? dom.ext_mounts : [];
  const items = raw.filter(m => m && m.path && Number.isFinite(Number(m.total)) && Number(m.total) > 0);
  if (!items.length) return "";
  return `<div class="stg-ov-ext sm" data-stg-ext-mounts="1">${items.map(m => {
    const total = Number(m.total);
    const free = Number.isFinite(Number(m.free)) ? Math.max(0, Number(m.free)) : Math.max(0, total - Math.max(0, Number(m.used) || 0));
    const used = Number.isFinite(Number(m.used)) ? Math.max(0, Number(m.used)) : Math.max(0, total - free);
    return `<span class="stg-ext-item num"><span class="mut">${esc(t("common.external_drive"))}</span> <code>${esc(m.path)}</code><span class="mut">${esc(t("disk.ext_mount_used"))}</span> <b>${esc(driveFmtBytes(used))}</b> <span class="mut">${esc(t("disk.ext_mount_free", {total: driveFmtBytes(total), free: driveFmtBytes(free)}))}</span></span>`;
  }).join("")}</div>`;
}
function diskOverviewStripOpts(K, dom) {
  const extHtml = diskExtMountsHtml(dom);
  if (dom && dom.kind === "local") {
    const effDf = dom.df || null;
    if (!effDf) return null;
    const usedB = effDf.used ?? (effDf.total != null && effDf.free != null ? Math.max(0, effDf.total - effDf.free) : 0);
    return {
      strip: true,
      title: diskDomainLabel(dom),
      help: helpTip("disk_overview"),
      stripMainHtml: `<span class="stg-ov-used num"><b>${GB(usedB)}</b> <span class="mut">/ ${GB(effDf.total)} GiB</span></span><span class="sm mut num">${esc(t("disk.ov_free_eta", {free: GB(effDf.free), eta: ""}))}</span>`,
      stripStatsHtml: `<span class="mut">${esc(t("disk.ov_local_sub"))}</span><span>${t("disk.ov_local_pending", {count: dom.pending || 0})}</span>${dom.at ? `<span class="mut">${esc(t("disk.drive_synced_at", {at: ago(dom.at)}))}</span>` : ""}`,
      barHtml: storageBar([seg(effDf.total > 0 ? 100 * usedB / effDf.total : 0, "var(--accent)", t("disk.ov_used_seg", {size: driveFmtBytes(usedB)}), "")], {cls: "bar stg-ov-bar"}),
      banners: extHtml ? [{kind: "ext", html: extHtml}] : [],
    };
  }
  const df = K.df, eta = K.eta ?? K.eta7;
  const lowSpace = df.free < K.warn_gb * GIB || (K.eta != null && K.eta < K.soon_days);
  const al = [...(K.alerts || []), ...(K.error ? [{msg: K.error}] : [])];
  const syncMeta = [K.scanner || "", K.at ? t("disk.ov_sync_ago", {ago: ago(K.at)}) : ""].filter(Boolean).join(" · ");
  const scanTip = diskProg(K);
  const scanNote = K.pending || K.yield
    ? esc(`${K.pending ? t("disk.ov_scanning", {pending: K.pending, units: K.units, now: K.now ? t("disk.ov_scanning_now", {dir: K.now.slice((K.root || "").length + 1)}) : ""}) : ""}${K.pending && K.yield ? " · " : ""}${K.yield ? t("disk.ov_yield", {reason: K.yield}) : ""}`)
    : "";
  const banners = [
    ...(extHtml ? [{kind: "ext", html: extHtml}] : []),
    ...(al.length ? [{kind: "alerts", html: al.map(a => `<div class="stg-ov-al">⚠ ${esc(a.msg)}</div>`).join("")}] : []),
  ];
  const mainHtml = `<span class="stg-ov-used num">${esc(t("disk.ov_used_lbl"))} <b${lowSpace ? ' style="color:var(--bad)"' : ""}>${GB(df.used)}</b> <span class="mut">/ ${GB(df.total)} GiB</span></span>
    <span class="sm num${lowSpace ? " stg-bad" : " mut"}">${esc(t("disk.ov_free_eta", {free: GB(df.free), eta: eta != null ? t("disk.ov_eta_days", {days: eta}) : ""}))}</span>`;
  const isUser = !!(LIVE && ME && !ME.admin);
  if (isUser) {
    const {me, pub} = diskSelfOwners(K);
    const meVal = me ? (me.t0 == null ? t("disk.pending_scan") : `${GB(me.b)} GiB`) : t("disk.ov_me_no_dirs");
    const meSub = me && me.t0 != null && me.limit ? t("disk.ov_me_limit", {limit: me.limit}) : "";
    const burst = !!(me && burstOf(me.name, K));
    const statsHtml = `<span${me?.over ? ' class="stg-bad"' : ""}>${esc(t("disk.ov_me_label"))} <b>${esc(meVal)}</b>${meSub ? `<span class="mut">${esc(meSub)}</span>` : ""}</span>`
      + (me && me.t0 != null ? `<span${burst ? ' class="stg-bad"' : ""}>${esc(t("disk.sort_d24"))} <b>${dGB(me.d24)}G</b></span><span>${esc(t("disk.ws_mode_cold"))} <b>${GB(me.cold)}G</b></span>` : "")
      + (syncMeta ? `<span class="mut stg-ov-sync" ${tip(`${K.root || ""}\n${scanTip}`)}>${esc(syncMeta)}</span>` : "");
    return {
      strip: true,
      help: helpTip("disk_overview"),
      stripMainHtml: mainHtml,
      stripStatsHtml: statsHtml,
      barHtml: diskBarSelf(K, me, pub, {compact: true, legend: true}),
      banners,
      footHtml: scanNote,
    };
  }
  const hasBurst = (K.alerts || []).some(a => a.key.startsWith("burst:"));
  const statsHtml = `<span${hasBurst ? ' class="stg-bad"' : ""}>${esc(t("disk.sort_d24"))} <b>${dGB(K.d24)}G</b></span><span>${esc(t("disk.sort_d7"))} <b>${dGB(K.d7)}G</b></span><span>${esc(t("disk.ws_mode_cold"))} <b>${GB(K.cold)}G</b></span>`
    + (syncMeta ? `<span class="mut stg-ov-sync" ${tip(`${K.root || ""}\n${scanTip}`)}>${esc(syncMeta)}</span>` : "");
  return {
    strip: true,
    help: helpTip("disk_overview"),
    stripMainHtml: mainHtml,
    stripStatsHtml: statsHtml,
    barHtml: diskBar(K, {compact: true, legend: false}),
    banners,
    footHtml: scanNote,
  };
}

let DK_SORT = {col: "b", dir: -1};
// 可删：仅离线单文件（无 v2-disk）回退使用，待离线导出迁移至独立静态产物后一并移除。
function diskDomainSwitcherOffline(K = D.disk) {
  const list = diskDomains(K);
  if (list.length <= 1) return "";
  const curId = diskActiveDomainId(K);
  if (list.length <= 5) {
    const btns = list.map(dm => {
      const id = dm.domain_id, on = id === curId;
      return `<button type="button" role="radio" aria-checked="${on}" class="${on ? "on" : ""}" data-stg-domain="${esc(id)}">${esc(diskDomainLabel(dm))}</button>`;
    }).join("");
    return `<div class="stg-dom-bar"><span class="sm mut">${esc(t("disk.domain_label"))}</span><div class="seg" role="radiogroup" aria-label="${esc(t("disk.domain_aria"))}">${btns}</div></div>`;
  }
  const fmKey = "stg:domain";
  return `<div class="stg-dom-bar"><span class="sm mut">${esc(t("disk.domain_label"))}</span>${filterMenu({
    key: fmKey, value: curId, active: false, allLabel: diskDomainLabel(diskActiveDomain(K)),
    options: list.map(dm => ({value: dm.domain_id, label: diskDomainLabel(dm)})),
    open: popIs("menu:fm:" + fmKey, ""), ariaLabel: t("disk.domain_aria"), cls: "fm-sm",
  })}</div>`;
}
function diskTab() {
  const domId = diskActiveDomainId(D.disk);
  const dom = diskActiveDomain(D.disk);
  if (!D.disk) return `<div class="card empty">${esc(LIVE && ME && !ME.admin ? t("disk.ov_empty_member") : t("disk.ov_empty_admin"))}</div>`;
  if (LIVE) ensureDiskDetail(domId);
  const K = diskDetailData(domId);
  const domSwitch = diskDomainSwitcherOffline(D.disk);
  if (dom && dom.kind === "local") {
    const ovOpts = diskOverviewStripOpts(null, dom);
    const ovHtml = ovOpts ? storageOverviewCard(ovOpts) : `<div class="card empty">${esc(t("disk.ov_local_empty"))}</div>`;
    return domSwitch + ovHtml + diskPublicSection(null, domId) + diskWorkspaceSection(null, domId);
  }
  if (!K) {
    const detRec = STG_DET_CACHE.get(domId);
    const waitHtml = detRec?.err
      ? `<div class="card rn-err">${esc(t("disk.ov_dom_err", {name: diskDomainLabel(dom || domId), err: detRec.err}))} <button type="button" class="lnk" data-stg-retry="detail" data-dom="${esc(domId)}">${esc(t("common.retry"))}</button></div>`
      : `<div class="card empty">${esc(t("disk.ov_dom_loading", {name: diskDomainLabel(dom || domId)}))}</div>`;
    return domSwitch + waitHtml + diskPublicSection(null, domId) + diskWorkspaceSection(null, domId);
  }
  if (!K.df) return domSwitch + `<div class="card rn-err">${esc(K.error || t("disk.ov_read_err"))}</div>`;
  return domSwitch + storageOverviewCard(diskOverviewStripOpts(K, dom)) + diskPublicSection(K, domId) + diskWorkspaceSection(K, domId);
}
// V2 #/disk 岛桥接上下文（放在懒模块 ov-storage，避免膨胀首屏同步包）。
function buildOverviewDiskContext(r) {
  const m = diskTabsModel(r);
  const {all} = driveStoragePools();
  const low = all.some(p => !!p?.drive_storage?.space_low);
  const tabs = m.tabs.map(([key]) => ({
    key,
    label: key === "drive" ? "Google Drive" : t("disk.tab_platform"),
    href: key === "drive" ? "#/disk/drive" : "#/disk",
    active: m.activeTab === key,
    badgeText: key === "drive" ? (all.length > 1 ? String(all.length) : (low ? "!" : "")) : "",
    badgeBad: key === "drive" && low,
  }));
  if (m.activeTab === "drive") {
    return {
      live: !!LIVE, activeTab: "drive", tabs, hasDisk: !!D.disk, isAdmin: !!ME?.admin,
      domains: [], activeDomainId: "", activeDomainLabel: "", overviewHtml: "", publicHtml: "",
      workspaceMode: "legacy", workspaceBodyHtml: "", workspaceZoomHtml: "", workspaceErrHtml: "",
      workspaceTitle: "", workspaceHelpHtml: "", workspaceCtrlHtml: "", workspaceDepth: 2, workspaceColorMode: "owner",
      wideTable: null, driveHtml: driveTab(r?.id || ""), focusDrivePool: r?.id ? String(r.id) : "",
    };
  }
  const domId = diskActiveDomainId(D.disk);
  const dom = diskActiveDomain(D.disk);
  const domList = diskDomains(D.disk);
  const domains = domList.map(dm => ({id: dm.domain_id, label: diskDomainLabel(dm)}));
  if (!D.disk) {
    return {
      live: !!LIVE, activeTab: "all", tabs, hasDisk: false, isAdmin: !!ME?.admin,
      domains, activeDomainId: domId, activeDomainLabel: "", overviewHtml: "", publicHtml: "",
      workspaceMode: "legacy", workspaceBodyHtml: "", workspaceZoomHtml: "", workspaceErrHtml: "",
      workspaceTitle: "", workspaceHelpHtml: "", workspaceCtrlHtml: "", workspaceDepth: 2, workspaceColorMode: "owner",
      wideTable: null, driveHtml: "",
    };
  }
  if (LIVE) ensureDiskDetail(domId);
  const K = diskDetailData(domId);
  let overviewHtml = "";
  let wsK = K;
  if (dom && dom.kind === "local") {
    const ovOpts = diskOverviewStripOpts(null, dom);
    overviewHtml = ovOpts ? storageOverviewCard(ovOpts) : `<div class="card empty">${esc(t("disk.ov_local_empty"))}</div>`;
    wsK = null;
  } else if (!K) {
    const detRec = STG_DET_CACHE.get(domId);
    overviewHtml = detRec?.err
      ? `<div class="card rn-err">${esc(t("disk.ov_dom_err", {name: diskDomainLabel(dom || domId), err: detRec.err}))} <button type="button" class="lnk" data-stg-retry="detail" data-dom="${esc(domId)}">${esc(t("common.retry"))}</button></div>`
      : `<div class="card empty">${esc(t("disk.ov_dom_loading", {name: diskDomainLabel(dom || domId)}))}</div>`;
  } else if (!K.df) {
    return {
      live: !!LIVE, activeTab: "all", tabs, hasDisk: true, isAdmin: !!ME?.admin,
      domains, activeDomainId: domId, activeDomainLabel: diskDomainLabel(dom),
      overviewHtml: `<div class="card rn-err">${esc(K.error || t("disk.ov_read_err"))}</div>`,
      publicHtml: "", workspaceMode: "legacy", workspaceBodyHtml: "", workspaceZoomHtml: "", workspaceErrHtml: "",
      workspaceTitle: "", workspaceHelpHtml: "", workspaceCtrlHtml: "", workspaceDepth: 2, workspaceColorMode: "owner",
      wideTable: null, driveHtml: "",
    };
  } else {
    overviewHtml = storageOverviewCard(diskOverviewStripOpts(K, dom));
  }
  const publicHtml = diskPublicSection(wsK, domId);
  const parts = diskWorkspaceParts(wsK, domId);
  return {
    live: !!LIVE, activeTab: "all", tabs, hasDisk: true, isAdmin: !!ME?.admin,
    domains, activeDomainId: domId, activeDomainLabel: diskDomainLabel(dom),
    overviewHtml, publicHtml,
    workspaceMode: parts.curView === "table" && parts.wideTable ? "table" : "legacy",
    workspaceBodyHtml: parts.html, workspaceZoomHtml: parts.zoomHtml, workspaceErrHtml: parts.errHtml,
    workspaceTitle: parts.title, workspaceHelpHtml: parts.helpHtml, workspaceCtrlHtml: parts.ctrlHtml,
    workspaceDepth: parts.curDepth, workspaceColorMode: parts.curMode, wideTable: parts.wideTable, driveHtml: "",
  };
}
function buildOverviewDiskBridge() {
  return {
    t: (k, p) => t(k, p),
    lang: () => langResolved(),
    nav: href => nav(href),
    selectDomain: id => { diskSelectDomain(id); render("keep"); },
    setSort: col => { DK_SORT = DK_SORT.col === col ? {col, dir: -DK_SORT.dir} : {col, dir: -1}; render("keep"); },
    syncTopHeight: () => syncTopHeight(),
    fitPops: () => fitPops(),
    hideTip: () => { if (typeof hideTip === "function") hideTip(); },
    iconSvg: name => icon(name),
    morphHtml: (el, html) => morphHtml(el, html),
    onFlush: () => flushV2FocusAndPops("disk"),
  };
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
    ? `<footer class="dft"><div class="rn"><a class="btn mini-btn" href="${esc(DH.person(name))}" data-drw="${esc(DH.person(name))}">${esc(t("disk.drw_to_people"))}</a><button type="button" class="btn" data-dclose>${esc(t("common.close"))}</button></div></footer>`
    : `<footer class="dft"><div class="rn"><button type="button" class="btn" data-dclose>${esc(t("common.close"))}</button></div></footer>`;

  // 若指定了特定树节点（如叶子项目/资源节点），优先渲染或按需拉取服务端节点存储明细，不静默回退所属人员全部目录
  if (nodeId) {
    const node = diskTreeFindNodeInCache(domId, nodeId, K);
    if (node) {
      const isExt = !!node.external;
      const isPubExt = node.kind === "resource";
      const hasExt = !isExt && ((Number(node.ext_b) || 0) > 0 || !!node.ext_partial);
      const isMemColor = node.kind === "person" || !!node.owner || (domObj?.kind === "local" && !!name && !["projects", "公共", "公共资源", "系统与未归属"].includes(name) && !["public", "misc", "projects", "category", "resource"].includes(node.kind || ""));
      const avCol = isExt ? "var(--muted)" : diskOwnerColor(node.owner || (node.kind === "person" ? node.name : (owner?.name || name)), isMemColor);
      const szSub = isExt
        ? (isPubExt ? t("disk.drw_ext_pub") : (node.partial ? t("disk.drw_ext_part") : t("disk.drw_ext_other")))
        : (hasExt ? t("disk.drw_hot_used") : "");
      const extKpi = hasExt
        ? `<div class="kpi"><div class="k">${esc(t("common.external_drive"))}</div><div class="v">${Number(node.ext_b) > 0 ? esc(driveFmtBytes(node.ext_b)) : "—"}</div><div class="s">${esc(node.ext_partial ? t("disk.drw_ext_part_sub") : t("disk.drw_ext_done_sub"))}</div></div>`
        : "";
      const kpis = `<div class="kpis stg-drw-kpis">
        <div class="kpi"><div class="k">${esc(t("disk.col_used"))}</div><div class="v">${node.b == null ? esc(t("disk.pending_scan")) : esc(driveFmtBytes(node.b))}</div>${szSub ? `<div class="s">${esc(szSub)}</div>` : ""}</div>
        ${extKpi}
        <div class="kpi"><div class="k">${esc(t("common.col_24h"))}</div><div class="v">${!isExt && node.d24 != null ? esc(dGB(node.d24) + " GiB") : "—"}</div></div>
        <div class="kpi"><div class="k">${esc(t("disk.wide_col_d7"))}</div><div class="v">${!isExt && node.d7 != null ? esc(dGB(node.d7) + " GiB") : "—"}</div></div>
        <div class="kpi"><div class="k">${esc(t("common.col_cold_90d"))}</div><div class="v">${node.cold != null ? esc(driveFmtBytes(node.cold)) : "—"}</div></div>
      </div>`;
      const metaRows = [
        [t("disk.drw_meta_kind"), node.kind || t("disk.dir_tag")],
        ...(isExt ? [[t("disk.drw_meta_share"), "—"], [t("common.external_drive"), isPubExt ? t("disk.drw_ext_not_on_disk") : (node.partial ? t("disk.scanning") : t("disk.drw_ext_done"))]] : []),
        [t("disk.col_files"), node.n != null ? node.n.toLocaleString() : "—"],
        [t("disk.col_modified"), node.m ? ago(node.m) : "—"],
        [t("common.col_scanned_at"), node.t ? ago(node.t) : "—"],
        [t("disk.drw_meta_cov"), node.coverage || "—"],
      ];
      const badge = isExt ? ` ${diskExtBadge(diskNodeExtTip(node, isPubExt))}` : "";
      return dHead(`<span class="fav" style="background:${avCol};color:var(--on-acc,#fff)">${icon("db")}</span>`, `${esc(diskNodeLabel(node.name || name, node.kind))}${badge}`, esc(sub))
        + `<div class="db">${dSec(t("disk.drw_summary"), kpis + kvHtml(metaRows))}</div>${foot}`;
    }
    if (LIVE && D.disk) {
      ensureDiskTree(domId, nodeId, 1);
      const rec = diskTreeCacheGet(domId, nodeId, 1);
      const nodeBody = rec?.err
        ? `<div class="rn-err sm">${esc(t("disk.drw_node_err", {err: rec.err}))} <button type="button" class="lnk" data-stg-retry="tree" data-dom="${esc(domId)}" data-nid="${esc(nodeId)}">${esc(t("common.retry"))}</button></div>`
        : `<div class="empty">${esc(t("disk.drw_node_loading"))}</div>`;
      return dHead(`<span class="fav" style="background:${DKC(owner?.name || name)};color:var(--on-acc,#fff)">${icon("db")}</span>`, esc(name || t("disk.drw_default_title")), esc(sub))
        + `<div class="db">${dSec(t("disk.drw_summary"), nodeBody)}</div>${foot}`;
    }
    return dHead(`<span class="fav" style="background:${DKC(owner?.name || name)};color:var(--on-acc,#fff)">${icon("db")}</span>`, esc(name || t("disk.drw_default_title")), esc(sub))
      + `<div class="db"><div class="card empty">${esc(t("disk.drw_node_not_found"))}</div></div>${foot}`;
  }
  if (domObj?.kind === "local") {
    return dHead(`<span class="fav" style="background:${diskOwnerColor(name, true)};color:var(--on-acc,#fff)">${icon("db")}</span>`, esc(name ? t("disk.drw_named_title", {name}) : t("disk.drw_default_title")), esc(sub))
      + `<div class="db"><div class="card empty">${esc(t("disk.drw_local_note"))}</div></div>${foot}`;
  }
  if (!K?.df) {
    return dHead(`<span class="fav">${icon("db")}</span>`, esc(name || t("disk.drw_default_title")), esc(sub)) + `<div class="db"><div class="card empty">${esc(t("disk.drw_no_data"))}</div></div>`;
  }
  const canEdit = isAdm && !(LIVE && ME && !ME.admin);
  const kpis = owner ? `<div class="kpis stg-drw-kpis">
    <div class="kpi"><div class="k">${esc(t("disk.col_used"))}</div><div class="v">${owner.t0 == null ? esc(t("disk.pending_scan")) : esc(driveFmtBytes(owner.b))}</div><div class="s">${esc(owner.t0 != null && K?.df?.total ? t("disk.drw_share_pct", {pct: Math.round(100 * owner.b / K.df.total)}) : (owner.pending ? t("disk.drw_pending_dirs", {count: owner.pending}) : ""))}</div></div>
    <div class="kpi"><div class="k">${esc(t("common.col_24h"))}</div><div class="v">${owner.t0 == null ? "—" : esc(dGB(owner.d24) + " GiB")}</div></div>
    <div class="kpi"><div class="k">${esc(t("disk.wide_col_d7"))}</div><div class="v">${owner.t0 == null ? "—" : esc(dGB(owner.d7) + " GiB")}</div></div>
    <div class="kpi"><div class="k">${esc(t("common.col_cold_90d"))}</div><div class="v">${owner.t0 == null ? "—" : esc(driveFmtBytes(owner.cold))}</div><div class="s">${owner.t0 != null && owner.n != null ? esc(t("disk.drive_files_n", {count: owner.n.toLocaleString()})) : ""}</div></div>
  </div>` : "";
  const title = name ? t("disk.drw_named_title", {name}) : t("disk.drw_default_title");
  const av = `<span class="fav" style="background:${DKC(name)};color:#fff">${icon("db")}</span>`;
  return dHead(av, esc(title), esc(sub))
    + `<div class="db">${kpis ? dSec(t("disk.drw_summary"), kpis) : ""}${dSec(t("disk.drw_dirs_title"), diskOwner(name, canEdit, {domain: domId}), owner ? `<span class="sm mut">${esc((owner.dirs || []).map(diskDirName).join(t("disk.list_sep")))}</span>` : "", "stg-dirs")}</div>${foot}`;
}
// 存储明细抽屉内的目录与归属管理（默认只读展示各目录名与占用，右上角「管理归属与提醒线」展开下拉与提醒线输入）
function diskOwner(n, manage = true, opts = {}) {
  const domId = opts.domain || diskActiveDomainId(D.disk);
  if (LIVE && D.disk) ensureDiskDetail(domId);
  const K = diskDetailData(domId), o = diskOf(n, K), edit = manage && canOps(), compactSummary = !!opts.compactSummary;
  if (!K?.df) return `<div class="empty">${esc(t("disk.drw_no_data"))}</div>`;
  const managing = edit && !!FDK.manage;
  const manageBtn = edit
    ? `<button type="button" class="btn mini-btn" data-dkmanage="1" aria-expanded="${managing}">${esc(managing ? t("disk.own_manage_hide") : t("disk.own_manage_open"))}</button>`
    : "";
  const lim = managing ? `<div class="row" style="gap:6px;margin-top:8px"><span class="sm mut">${esc(t("disk.own_limit_label"))}</span><input id="dklim" class="fld-in" style="width:80px" value="${esc(FDK.limit ?? o?.limit ?? "")}" placeholder="${esc(t("disk.own_limit_ph"))}" inputmode="decimal" autocomplete="off">
      <span class="sm mut">GiB</span>${fopBtn("dklim", t("common.save"))}<span class="sm mut">${esc(t("disk.own_limit_note"))}</span></div>` : "";
  if (!o) {
    return `${edit ? `<div class="row wrap" style="margin-bottom:6px"><span class="sm mut">${o?.limit ? esc(t("disk.own_limit_val", {limit: o.limit})) : ""}</span><span class="sp"></span>${manageBtn}</div>` : ""}<div class="empty">${esc(t("disk.own_empty", {name: n}))}</div>${lim}${fErr()}`;
  }
  const names = [...new Set([...(K.names || []), "公共"])];
  const pubSet = new Set((Array.isArray(K.public_dirs) ? K.public_dirs : []).map(x => String(x).toLowerCase()));
  const isDefPub = d => pubSet.has(String(d).toLowerCase());
  const own = d => {
    if (!managing) return "";
    const cur = K.owners_set?.[d] || "";
    const defLbl = isDefPub(d) ? t("disk.own_def_public") : t("disk.own_def_name");
    const opts = [{value: "", label: defLbl}];
    if (isDefPub(d) && !names.includes(d)) {
      opts.push({value: d, label: t("disk.own_solo_opt", {dir: d})});
    }
    if (cur && !names.includes(cur) && !(isDefPub(d) && cur === d)) {
      opts.push({value: cur, label: cur});
    }
    for (const m of names) {
      opts.push({value: m, label: m === "公共" ? t("disk.own_public_name") : m});
    }
    const fmKey = "dkown:" + d;
    return filterMenu({
      key: fmKey,
      value: cur,
      active: !!cur,
      allLabel: defLbl,
      options: opts,
      open: popIs("menu:fm:" + fmKey, ""),
      ariaLabel: t("disk.own_assign_aria", {dir: d}),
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
    return `<tr${h ? ` class="heat-${h.lv}"` : ""}><td class="sm" ${tip([u.u, ...(u.top || []).map(([k, b]) => `${k}  ${GB(b)} GiB`)].join("\n"))}><code>${esc(u.u).replaceAll("/", "/<wbr>")}</code>${u.err ? ` <span style="color:var(--bad)" ${tip(u.err)}>${esc(t("disk.own_unit_err"))}</span>` : ""}${heatTag(h)}</td>
      ${u.b == null ? `<td class="r mut" data-label="${esc(t("disk.col_used"))}">${esc(t("disk.own_unit_not_scanned"))}</td><td></td><td></td><td></td>` : `<td class="r" data-label="${esc(t("disk.col_used"))}">${GB(u.b)}</td><td class="r" data-label="${esc(t("common.col_24h"))}">${heatNum(h, dGB(u.d24))}</td><td class="r" data-label="${esc(t("common.col_cold_90d"))}">${GB(u.cold)}</td><td class="r sm" data-label="${esc(t("disk.col_modified"))}">${ago(u.m)}</td>`}
      <td class="r sm mut" data-label="${esc(t("common.col_scanned_at"))}" ${u.s != null ? tip(t("disk.own_unit_tip", {s: u.s, due: ts(u.due)})) : ""}>${u.t ? ago(u.t) : "—"}</td></tr>`; }).join("") : "";
  const pendNote = o.pending ? `<span class="mut">${esc(t("disk.own_pending_note", {pending: o.pending, total: hasUnits ? ` / ${o.units.length}` : ""}))}</span>` : "";
  const body = hasUnits
    ? `<div class="scroll" style="margin-top:6px"><table class="dku"><tr><th>${esc(t("disk.tm_root_dir"))}</th><th class="r">${esc(t("disk.col_used"))}</th><th class="r">${esc(t("common.col_24h"))}</th><th class="r">${esc(t("common.col_cold_90d"))}</th><th class="r">${esc(t("disk.col_modified"))}</th><th class="r">${esc(t("common.col_scanned_at"))}</th></tr>${units}</table></div>
      <div class="sm mut" style="margin-top:4px">${esc(t("disk.own_unit_foot"))}</div>`
    : `<div class="empty">${esc(D.disk?.detail_omitted && LIVE ? (DISK_DET.err ? t("disk.own_det_err", {err: DISK_DET.err}) : t("disk.own_det_loading")) : t("disk.own_det_empty"))}</div>`;
  if (compactSummary) {
    const pendLine = pendNote ? `<div class="sm" style="margin-bottom:4px">${pendNote}</div>` : "";
    return `${pendLine}${body}`;
  }
  const limTag = o.limit && !managing ? ` · ${esc(t("disk.own_limit_val", {limit: o.limit}))}` : "";
  const dirsHtml = managing
    ? `<div class="dk-manage-box">${o.dirs.map(d => `<div class="row sm" style="gap:6px;margin-bottom:4px"><code>${esc(d === "." ? t("disk.own_root_dir") : d + "/")}</code>${d === "." ? "" : `<span class="mut">${esc(t("disk.own_assign_to"))}</span>${own(d)}`}</div>`).join("")}${lim}</div>`
    : `<div class="dk-dir-chips">${o.dirs.map(d => {
      const b = dirBytes(d), lbl = d === "." ? t("disk.own_root_dir") : d + "/";
      return `<span class="chip"><code>${esc(lbl)}</code>${b != null ? ` <span class="mut num">${GB(b)} GiB</span>` : ""}</span>`;
    }).join("")}</div>`;
  return `<div class="row wrap dk-own-hd"><div class="sm">${t("disk.own_head", {
    used: GB(o.b),
    pct: Math.round(100 * o.b / K.df.total),
    d24: dGB(o.d24),
    d7: dGB(o.d7),
    cold: GB(o.cold),
    files: o.n.toLocaleString(),
    lim: limTag,
    pend: pendNote,
    heat: heatTag(diskHeat(o, burstOf(n, K), K)),
  })}</div>${manageBtn ? `<span class="sp"></span>${manageBtn}` : ""}</div>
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
  const segs = projs.map(([p, v]) => seg(P((v.b || 0) / GIB), color(p), t("disk.wd_proj_tip", {p, gb: GB(v.b), d24: v.d24 ? t("disk.wd_proj_d24", {val: dGB(v.d24)}) : ""}), thin ? "" : p));
  const cb = sumB(common);
  if (cb > 0) segs.push(seg(P(cb / GIB), "var(--faint)", t("disk.wd_common_tip", {gb: GB(cb), dirs: common.map(d => d.name).join(t("disk.list_sep"))}), thin ? "" : t("disk.shared_common_lbl")));
  const rb = sumB(rest);
  if (rb > 0) segs.push(seg(P(rb / GIB), "var(--muted)", t("disk.wd_rest_tip", {gb: GB(rb)}), thin ? "" : t("disk.wd_rest_lbl")));
  const diskUsed = Math.max(0, (wd.total - (wd.free || 0)) / GIB), workUsed = (wd.work_b || 0) / GIB;
  const outside = Math.max(0, diskUsed - workUsed);
  if (outside > 0.1) segs.push(seg(P(outside), "color-mix(in srgb, var(--muted) 45%, var(--soft))", t("disk.wd_outside_tip", {gb: g1(outside)}), thin ? "" : t("disk.wd_outside_lbl"), "hatch"));
  let marks = "";
  if (wd.stop_gb > 0 && wd.stop_gb < T) marks += `<b style="left:${100 - P(wd.stop_gb)}%" ${tip(t("disk.wd_stop_tip", {gb: wd.stop_gb}))}></b>`;
  else if (wd.warn_gb > 0 && wd.warn_gb < T) marks += `<b style="left:${100 - P(wd.warn_gb)}%" ${tip(t("disk.warn_below_tip", {gb: wd.warn_gb}))}></b>`;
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
  if (!LIVE || !ME?.write || !h?.standalone || isReadonlyHost(h)) return false;
  if (ME.admin) return true;
  return canUseHost(h.id) && cleanProjectsOf(h).length > 0;
}
function workCleanPop(h, where = "block") {
  if (!canWorkClean(h)) return "";
  const off = !h.worker_up || !!h.error;
  if (off) return `<button type="button" class="btn mini-btn" disabled ${tip(t("disk.wclean_off_tip"))}>${esc(t("disk.wclean_btn"))}</button>`;
  const key = `${h.id}:${where}`, open = popIs("wclean", key);
  const btn = `<button type="button" class="btn mini-btn" data-wclean="open" data-host="${esc(h.id)}" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}" ${tip(t("disk.wclean_btn_tip"))}>${esc(t("disk.wclean_btn"))}</button>`;
  let body = "", go = "";
  if (open) {
    const projs = ME.admin ? [] : cleanProjectsOf(h);
    const pick = projs.length > 1
      ? `<div class="field" style="margin:6px 0"><span class="sm mut">${esc(t("disk.role_project"))}</span><div class="seg form-seg" role="radiogroup" aria-label="${esc(t("disk.wclean_proj_aria"))}">${projs.map(p => `<button type="button" role="radio" aria-checked="${POP.project === p}" class="${POP.project === p ? "on" : ""}" data-wclean="proj" data-host="${esc(h.id)}" data-where="${esc(where)}" data-p="${esc(p)}" ${POP.busy ? "disabled" : ""}>${esc(p)}</button>`).join("")}</div></div>`
      : projs.length === 1 ? `<div class="sm mut" style="margin:4px 0">${t("disk.wclean_scope_one", {code: `<code>${esc(POP.project)}</code>`})}</div>` : "";
    const status = POP.busy && !POP.out ? `<div class="sm mut" style="margin:6px 0">${esc(t("disk.wclean_scanning"))}</div>`
      : POP.out ? `<pre style="margin:6px 0;max-height:180px;overflow:auto;font-size:11px;white-space:pre-wrap">${esc(POP.out)}</pre>` : "";
    const scope = ME.admin ? esc(t("disk.wclean_scope_all")) : t("disk.wclean_scope_proj", {code: `<code>${esc(POP.project)}</code>`});
    const ack = POP.hasTargets && !POP.busy ? `<label class="ack"><input type="checkbox" data-pack ${POP.ack ? "checked" : ""}><span>${esc(t("disk.wclean_ack"))}</span></label>` : "";
    body = `<b>${esc(t("disk.wclean_title", {host: hostShort(h)}))}</b>${pick}${status}
      <div class="rn-note">${t("disk.wclean_note", {scope})}</div>
      ${ack}${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`;
    go = `<button type="button" class="btn pri dz" data-wclean="go" data-host="${esc(h.id)}" data-where="${esc(where)}" ${POP.busy || !POP.hasTargets || !POP.ack ? "disabled" : ""}>${esc(POP.busy && POP.running ? t("disk.wclean_running") : t("disk.wclean_confirm"))}</button>`;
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
      wcleanMsg(host, out || t("disk.wclean_done"));
      POP = null;
      return collectNow(true);
    }
    POP.busy = false; POP.running = false; POP.out = out || t("disk.wclean_empty");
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
  if (!wd) return `<div class="empty">${esc(t("disk.wd_empty"))}</div>`;
  const gateOn = !!(wd.disk_gate?.on || h?.status?.disk_gate?.on);
  const gate = gateOn ? `<span class="badge b-bad">${esc(t("disk.wd_gate_badge"))}</span>` : "";
  const quota = wd.quota_gb ? t("disk.wd_quota", {gb: wd.quota_gb}) : "";
  const wbText = wd.work_b != null ? `${GB(wd.work_b)} GiB` : t("disk.pending_scan");
  const head = `<div class="sm" style="margin-bottom:6px">${t("disk.wd_head", {
    code: `<code>${esc(wd.root)}</code>`,
    work: esc(wbText),
    sty: wd.low || gateOn ? ' style="color:var(--bad)"' : "",
    free: GB(wd.free),
    total: GB(wd.total),
    quota: esc(quota),
    warn: wd.warn_gb,
    stop: wd.stop_gb,
    gate: gate ? " " + gate : "",
  })}</div>
    <div class="sm mut" style="margin-bottom:6px">${t("disk.wd_note")}</div>`;
  const reclaimSet = new Set((wd.reclaimable || []).map(x => x.u));
  const dirs = [...(wd.dirs || [])].sort((a, b) => (b.b || 0) - (a.b || 0));
  const rows = dirs.map(d => {
    const rec = reclaimSet.has(d.u);
    const lbl = d.p ? `<span class="dot" style="background:${color(d.p)}"></span> <code>${esc(d.u).replaceAll("/", "/<wbr>")}</code>` : `<code>${esc(d.u).replaceAll("/", "/<wbr>")}</code>`;
    return `<tr><td class="sm">${lbl}${rec ? ` <span class="badge b-warn" ${tip(t("disk.wd_reclaim_tip"))}>${esc(t("disk.wd_reclaim_badge"))}</span>` : ""}</td>
      <td class="r">${G(d.b)}</td><td class="r">${d.d24 != null ? dGB(d.d24) : "—"}</td><td class="r sm">${d.m ? ago(d.m) : "—"}</td></tr>`;
  }).join("");
  const localCache = h.status?.storage?.local || {};
  const cacheBytes = Object.values(localCache).reduce((a, v) => a + (v.cache || 0) + (v.scratch || 0), 0);
  const cleanBtn = workCleanPop(h, "block");
  const msg = WCLEAN_MSG?.host === h.id ? `<div class="rn-state" style="margin-top:6px">${esc(WCLEAN_MSG.msg)}</div>` : "";
  const foot = `<div class="row wrap" style="margin-top:6px;gap:8px;align-items:center"><span class="sm mut">${esc(t("disk.wd_cache_foot", {size: G(cacheBytes), pend: wd.pending ? t("disk.wd_cache_pend", {count: wd.pending}) : ""}))}</span>${cleanBtn}</div>${msg}`;
  return head + workDiskBar(wd, false)
    + (rows ? `<div class="scroll" style="margin-top:8px"><table class="dku wdt"><tr><th>${esc(t("disk.wd_col_dir"))}</th><th class="r">${esc(t("disk.col_size"))}</th><th class="r">${esc(t("common.col_24h"))}</th><th class="r">${esc(t("disk.col_modified"))}</th></tr>${rows}</table></div>` : `<div class="empty" style="margin-top:6px">${esc(t("disk.wd_empty_dirs"))}</div>`)
    + foot;
}
const canEditExt = h => !!(h?.standalone && LIVE && ME && !isReadonlyHost(h) && !isOtherPersonalStandalone(h) && (ME.admin ? canOps() : ME.write && isOwnStandalone(h)));
// 本人名下独立外部主机可自助启停 worker（#483，不限内网入口）；管理员仍受原内网 + deploy/admin 规则约束且对他人个人机无权
const canCtrlOwnExtWorker = h => !!(h && !isEphemeralHost(h) && isOwnStandalone(h) && LIVE && ME && !ME.admin && (ME.write || ME.account));
// 主机页手动拉起 worker（POST /api/worker/start，#445、#483、#481）：与后端双路径鉴权严格对齐
let WSTART_BUSY = null, WSTART_MSG = null, WSTART_ERR = null, WSTART_T = 0;
const canStartWorker = h => !!(h && !isEphemeralHost(h) && !needsKa(srvForHost(h)) && hostSupports(h, "worker_ctrl").ok && !h.worker_up && !h.worker_slow && LIVE && ME && !isReadonlyHost(h) && (
  (ME.admin && ME.entry === "lan" && (ME.scopes?.includes("deploy") || ME.scopes?.includes("admin")))
  || canCtrlOwnExtWorker(h)
));
function workerStartSpec(h) {
  if (!canStartWorker(h)) return null;
  const busy = WSTART_BUSY === h.id, off = !!(h.error || h.lan_off);
  const tipTxt = off ? (h.lan_off ? t("disk.wstart_lan_off_tip") : t("disk.wstart_down_tip", {err: h.error}))
    : t("disk.wstart_tip");
  return {
    busy,
    disabled: busy || off,
    btnLabel: busy ? t("disk.wstart_busy") : t("disk.wstart_btn"),
    menuLabel: busy ? t("disk.wstart_busy") : t("disk.wstart_menu"),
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
      const tail = String(j.out || "").trim().split("\n").filter(Boolean).pop() || t("disk.wstart_fail_rc", {rc: j.rc});
      WSTART_ERR = {host: hid, m: tail};
    } else {
      WSTART_MSG = {host: hid, m: t("disk.wstart_ok")};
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
function ephStopPop(h, where = "host", label = t("disk.eph_stop_default")) {
  if (!canStopEphemeral(h)) return "";
  if (h.want_stop) {
    return `<button type="button" class="btn mini-btn" disabled ${tip(t("disk.eph_stop_sent_tip"))}>${esc(t("disk.eph_stop_sent"))}</button>`;
  }
  const key = `${h.id}:${where}:${h.instance_id || ""}`, open = popIs("eph-stop", key);
  const btn = `<button type="button" class="btn mini-btn danger" data-ephstop="open" data-host="${esc(h.id)}" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}">${esc(label)}</button>`;
  const body = open ? `<b>${esc(t("disk.eph_stop_title", {name: h.label || h.id}))}</b>
    <div class="rn-note">${esc(t("disk.eph_stop_note"))}</div>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}` : "";
  const go = `<button type="button" class="btn pri dz" data-ephstop="go" data-host="${esc(h.id)}" data-where="${esc(where)}" ${POP?.busy ? "disabled" : ""}>${esc(POP?.busy ? t("disk.eph_stop_busy") : t("disk.eph_stop_confirm"))}</button>`;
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
      EPH_STOP_MSG = {host, where, m: j.msg || t("disk.eph_stop_sent")};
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
// 旧的主机地址（#/host/<已结束实例>）与抽屉已结束态共用
function ephEndedCard(e, where = "host") {
  const isDrw = where === "host-drw";
  const foot = `<div class="sm mut" style="margin-top:6px">${t("disk.eph_card_foot", {back: isDrw ? "" : t("disk.eph_card_back")})}</div>`;
  const hd = e?.releasing ? t("disk.eph_card_hd_rel") : t("disk.eph_card_hd_ended");
  return `<div class="card"><div class="chd wrap">${hd}</div>
    <div style="padding:${isDrw ? "0" : "0 14px 12px"}">${ephEndedSec([e], where, false, false)}${foot}</div></div>`;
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
      EPH_CLEAN_MSG = {where, m: j.msg || t("disk.eph_clean_ok")};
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
  if (!deps.length && !miss.length) return `<div class="empty">${esc(t("disk.dep_empty"))}</div>`;
  return `<div class="scroll"><table class="deptbl"><tr class="m-hd"><th>${esc(t("disk.dep_col_task"))}</th><th class="r">${esc(t("disk.dep_col_files"))}</th><th class="r">${esc(t("disk.col_size"))}</th><th>${esc(t("disk.dep_col_after_renew"))}</th></tr>
    ${miss.map(w => `<tr class="dep-miss"><td>${projCell(w)} <b>${esc(w.name)}</b></td><td colspan="2" class="sm mut">${esc(t("disk.dep_miss_row"))}</td><td><span class="badge b-bad">${esc(t("disk.dep_miss_badge"))}</span></td></tr>`).join("")}
    ${deps.map(j => { const files = Array.isArray(j.files) ? j.files : []; return `<tr><td>${esc(j.project)} <b>${esc(j.job)}</b></td><td class="r" data-label="${esc(t("disk.dep_col_files"))}" ${tip(files.join("\n"))}>${files.length}</td><td class="r num" data-label="${esc(t("disk.col_size"))}">${G(j.bytes)}</td>
      <td data-label="${esc(t("disk.dep_col_after_renew"))}">${j.heal ? `<span class="badge b-mute" ${tip(j.how === "redo" ? t("disk.dep_heal_redo_tip") : t("disk.dep_heal_copy_tip", {extra: j.how === "copy" ? "" : t("disk.dep_heal_copy_extra")}))}>${esc(healText([j]))}</span>`
        : `<span class="badge b-bad" ${tip(t("disk.dep_fail_tip"))}>${esc(t("disk.dep_fail_badge"))}</span>`}</td></tr>`; }).join("")}</table></div>`;
}
// 主机页「队列」的一行（只读）：项目、清单（限定卡与并发上限）、状态；按项目换到别的主机、不用这台在项目的「管理」抽屉里（#121、#133）
function queueRow(h, q) {
  const x = regOf(h.id), L = x ? regLeft(x, q, D.projects.find(p => p.id === q.project)) : null, gp = regGpus(q);
  const lim = queueLimitsOf(x || {host: h.id, state: "active"}, q, L?.ln);
  const limHtml = queueLimitBadgesHtml(lim.par, lim.perHost);
  return `<tr><td>${projCell(q)}</td><td class="sm">${esc(q.root)}/<b>${esc(q.jobs)}</b>${gp ? ` <span class="chip">${esc(t("disk.q_gpu_chip", {gpus: gp}))}</span>` : ""}${limHtml ? ` ${limHtml}` : ""}</td>
    <td class="sm nw">${L ? regState(L) : q.empty ? regState({idle: true}) : ""}</td></tr>`;
}
// 单机「记录」折叠选项卡唯一实现（#780）：hostPage 与 hostDrawer 共用，默认折叠按需懒渲染
function hostRecTabs(h) {
  const st = h.status, evTab = {id: "events", name: t("disk.rec_tab_events"), note: recNote({host: h.id}, 40), body: () => recSlice({host: h.id}, 40)};
  if (!st) return [evTab];
  const canQ = !isEphemeralHost(h) && hostSupports(h, "queue").ok, isLoc = isLocalDiskHost(h);
  const done = (h.done || []).slice(-15).reverse(), ho = st.overrides || [], qs = st.queues || [], tags = Object.entries(st.limits?.tags || {});
  const deps = st.local?.jobs || [];
  const none = t("disk.rec_none");
  const tabs = [{id: "done", name: t("disk.rec_tab_done"), note: done.length ? `${ts(done[0].t1)} ${esc(done[0].name || "")}` : none, body: () => doneTable(done.map(r => ({...r, h})), false)}, evTab];
  if (canQ) {
    tabs.push(
      {id: "ovr", name: t("disk.rec_tab_ovr"), note: [ho.length ? t("disk.rec_ovr_n", {count: ho.length}) : none, ...tags.map(([k, v]) => `${esc(k)} ≤ ${v}`)].join(t("disk.comma_sep")), body: () => ovrTable(ho.map(o => ({...o, h})), false)},
      {id: "queues", name: t("disk.rec_tab_queues"), note: nOf(qs.length), body: () => (qs.length ? `<div class="scroll"><table class="qtbl">${qs.map(q => queueRow(h, q)).join("")}</table></div>` : `<div class="empty">${esc(t("disk.rec_q_empty"))}</div>`)
        + (qs.length && LIVE ? `<div class="sm mut" style="margin-top:6px">${esc(t("disk.rec_q_hint"))}</div>` : "")},
      {id: "deps", name: t("disk.rec_tab_deps"), note: deps.length ? t("disk.rec_deps_n", {count: deps.length}) : none, body: () => depsTable(h)},
      {id: "lw", name: isLoc ? t("disk.rec_tab_lw_work") : t("disk.rec_tab_lw_root"),
        note: isLoc ? (h.work_disk ? (h.work_disk.disk_gate?.on || h.status?.disk_gate?.on ? t("disk.rec_lw_paused") : t("disk.rec_lw_free", {gb: GB(h.work_disk.free), rec: (h.work_disk.reclaimable || []).length ? t("disk.rec_lw_rec_n", {count: h.work_disk.reclaimable.length}) : ""})) : none)
          : (h.lw?.ok ? t("disk.lw_val_outside", {val: `${g1(h.lw.user)} GiB`}) : h.lw ? t("disk.lw_val_inaccurate") : none),
        body: () => isLoc ? workDiskBlock(h.work_disk, h)
          : lwBlock(hostLw(h), {started: st.info?.started, loc: st.storage?.local, why: t("disk.rec_lw_why")})});
    if (!(LIVE && ME && !ME.admin)) {
      const logs = Array.isArray(h.log) ? h.log : [];
      tabs.push(
        {id: "log", name: t("disk.rec_tab_log"), note: logs.length ? t("disk.rec_log_n", {count: Math.min(40, logs.length)}) : none, body: () => logs.length ? `<pre>${esc(logs.slice(-40).join("\n"))}</pre>` : `<div class="empty">${esc(t("disk.rec_log_empty"))}</div>`});
    }
  }
  return tabs;
}
// 主机详情页（#/host/<id>）单一视图模型（在线 v2-ops 与离线单文件共用）
function hostMissingModel() {
  const raw = t("disk.host_not_found");
  const m = raw.match(/^(.*)<a href="(#\/hosts)">([^<]+)<\/a>(.*)$/);
  return m ? {before: m[1], href: m[2], linkText: m[3], after: m[4]} : {before: raw, href: "", linkText: "", after: ""};
}
function hostPageModel(id) {
  const h = D.hosts.find(x => x.id === id);
  if (!h) {
    const e = (D.ephemeral_ended || []).find(x => x.id === id);
    if (e) return {id, state: "ended", missing: null, endedHtml: ephEndedCard(e), roTone: "", alertHtml: "", hostCardHtml: "", renewHtml: "", waitText: "", adoptHtml: "", resHtml: "", tasksHtml: "", recHtml: ""};
    return {id, state: "missing", missing: hostMissingModel(), endedHtml: "", roTone: "", alertHtml: "", hostCardHtml: "", renewHtml: "", waitText: "", adoptHtml: "", resHtml: "", tasksHtml: "", recHtml: ""};
  }
  const st = h.status, roHost = isReadonlyHost(h);
  const admRoPersonal = isAdminRoPersonalHost(h), admRoHost = isAdminRoHost(h);
  const canQ = !roHost && !isEphemeralHost(h) && hostSupports(h, "queue").ok;
  const roTone = admRoPersonal ? "personal" : admRoHost ? "host" : "";
  const alertHtml = alertBox(alertsOf(h), ST.get("agal", false));
  const hostCardHtml = hostCard(h, {mode: "page", where: "host"});
  const renewHtml = !roHost && !isEphemeralHost(h) && hostSupports(h, "platform_renew").ok ? renewCard(h) : "";
  const recHtml = recCard("host", hostRecTabs(h));
  if (!st) {
    const opL = hostOpLabel(h);
    return {
      id, state: "ok", missing: null, endedHtml: "", roTone, alertHtml, hostCardHtml, renewHtml,
      waitText: h.error && opL ? t("disk.host_op_wait", {op: opL}) : h.error || h.status_error || t("disk.host_no_worker_st"),
      adoptHtml: "", resHtml: "", tasksHtml: "", recHtml,
    };
  }
  return {
    id, state: "ok", missing: null, endedHtml: "", roTone, alertHtml, hostCardHtml, renewHtml, waitText: "",
    adoptHtml: canQ ? adoptCard(h) : "",
    resHtml: resCard(h),
    tasksHtml: tasksCard([h], jobsOf(h).map(j => ({...j, h})), (st.waiting || []).map(w => ({...w, h})), false),
    recHtml,
  };
}
function hostPageFromModel(m) {
  if (m.state === "missing") {
    const ms = m.missing || hostMissingModel();
    return `<div class="card empty">${esc(ms.before)}${ms.href ? `<a href="${esc(ms.href)}">${esc(ms.linkText)}</a>` : ""}${esc(ms.after)}</div>`;
  }
  if (m.state === "ended") return m.endedHtml;
  const roBar = m.roTone === "personal"
    ? `<div class="lanbar ro-notice" data-host-ro="1"><b>${esc(t("common.hst_other_ro_banner"))}</b></div>`
    : m.roTone === "host"
    ? `<div class="lanbar ro-notice" data-host-ro="1"><b>${esc(t("common.hst_other_ro_tag"))}</b></div>`
    : "";
  const body = m.waitText ? `<div class="card empty">${esc(m.waitText)}</div>` : m.adoptHtml + m.resHtml + m.tasksHtml;
  return roBar + m.alertHtml + m.hostCardHtml + m.renewHtml + body + m.recHtml;
}
function buildOverviewHostContext(id) { return hostPageModel(id); }
// 可删：仅离线单文件（无 v2-ops）回退使用，待离线导出迁移至独立静态产物后一并移除。
function hostPage(id) { return hostPageFromModel(hostPageModel(id)); }

// 以下主机页资源细分、迷你曲线与 series 拉取自 home.js 下沉至懒模块 ov-storage（首屏同步预算）。
function splitOtherCardVram(otherJobProcs, cardOtherJobs, gpuUuid) {
  const byPerson = new Map();
  let anonMb = 0, unattrMb = 0;
  for (const p of otherJobProcs) {
    const mb = Math.max(0, Number(p.mb || 0));
    const who = otherPersonName(p);
    if (who) byPerson.set(who, (byPerson.get(who) || 0) + mb);
    else unattrMb += mb;
  }
  if (!(unattrMb > 0)) return {byPerson, anonMb};
  if (!cardOtherJobs.length) return {byPerson, anonMb: anonMb + unattrMb};

  const hasAttributedProc = byPerson.size > 0;
  const namedEst = new Map(), namedCnt = new Map();
  let anonEst = 0, anonCnt = 0;
  for (const j of cardOtherJobs) {
    const vb = finiteNum(j.use?.vram_by?.[gpuUuid]);
    const ng = Math.max(1, (j.gpus || []).length);
    const raw = Number(j.use?.vram || 0) / ng;
    const est = vb != null && vb > 0 ? vb : (Number.isFinite(raw) && raw > 0 ? raw : 0);
    const who = otherPersonName(j);
    if (who) {
      namedEst.set(who, (namedEst.get(who) || 0) + est);
      namedCnt.set(who, (namedCnt.get(who) || 0) + 1);
    } else {
      anonEst += est;
      anonCnt += 1;
    }
  }
  if (!hasAttributedProc) {
    // 兼容老快照（gpu_procs 均未带 person）：按本卡他人任务显存估计（缺省按任务数均分）分摊
    const estSum = [...namedEst.values()].reduce((a, v) => a + v, 0) + anonEst;
    const useEst = estSum > 0;
    const denom = useEst ? estSum : cardOtherJobs.length;
    for (const [who, cnt] of namedCnt.entries()) {
      const wt = useEst ? (namedEst.get(who) || 0) : cnt;
      if (wt > 0) byPerson.set(who, (byPerson.get(who) || 0) + unattrMb * wt / denom);
    }
    const aWt = useEst ? anonEst : anonCnt;
    if (aWt > 0) anonMb += unattrMb * aWt / denom;
    return {byPerson, anonMb};
  }
  // 新快照已存在具名 gpu_procs：仅按各具名成员尚未被具名进程覆盖的正缺口分摊，绝不将匿名显存重复加到已归属成员头上
  const namedGap = new Map();
  let namedGapSum = 0;
  for (const [who, est] of namedEst.entries()) {
    const gap = Math.max(0, est - (byPerson.get(who) || 0));
    if (gap > 0) {
      namedGap.set(who, gap);
      namedGapSum += gap;
    }
  }
  if (namedGapSum > 0) {
    const totGap = namedGapSum + anonEst;
    const scale = totGap > 0 ? Math.min(1, unattrMb / totGap) : 0;
    let usedForNamed = 0;
    for (const [who, gap] of namedGap.entries()) {
      const add = gap * scale;
      if (add > 0) {
        byPerson.set(who, (byPerson.get(who) || 0) + add);
        usedForNamed += add;
      }
    }
    anonMb += Math.max(0, unattrMb - usedForNamed);
  } else {
    anonMb += unattrMb;
  }
  return {byPerson, anonMb};
}

function gpuSegs(h, g) {
  // 实测条只画实际占用（各任务实测＋labmon 之外的进程＋未归属/外部显存差额）；记账预留用竖标（acct-mark）标在记账位置
  const procs = h.status.gpu_procs || [], jobs = jobsOf(h), mine = procs.filter(p => p.uuid === g.uuid);
  const uInfo = gpuUnacctInfo(h, g);
  const segs = [], resvLines = [];
  let resvSum = 0, accounted = mine.reduce((a, p) => a + (p.mb || 0), 0), hasAnonOther = false;
  if (isEphemeralHost(h) && !mine.length) {
    // 推模式临时主机不采进程级 gpu_procs：按运行中使用该卡的任务显存画彩色段，避免整段画灰误报「没有对应进程的显存」（#365）
    const ephJobs = jobs.filter(j => (j.gpus || []).includes(g.uuid));
    if (ephJobs.length && g.used > 0 && g.total > 0) {
      const j = ephJobs[0], u = j.use || {}, anon = isOtherJob(j);
      const pk = u.vram_peak ? t("member.home_seg_peak_paren", {gb: mb2g(u.vram_peak)}) : "";
      accounted += g.used;
      const oLbl = anon ? otherJobLabel(j) : "";
      segs.push(seg(100 * g.used / g.total, anon ? otherPersonColor(j) : color(j.project),
        anon ? `${oLbl} · ${mb2g(g.used)} GiB${pk}` : t("member.home_seg_eph_vram_tip", {proj: j.project, name: j.name, gb: mb2g(g.used), pk}),
        anon ? oLbl : j.name));
    }
  } else {
    // 计算单个多卡/单卡任务在本卡尚未占满的预留显存（#889）：不再把总记账 acct.vram 盲目除以卡数，
    // 优先用每卡估时 est.vram（已为每卡 GiB）或按 vram_by 扣除已实测差额，防止显存不均衡多卡任务误画假预留
    const cardResvMb = (j, cardActualMb) => {
      if (j.vrel) return 0;
      const ng = Math.max(1, (j.gpus || []).length);
      const estV = finiteNum(j.est?.vram);
      if (estV != null && estV > 0) {
        return Math.max(0, estV * 1024 - cardActualMb);
      }
      const acctTot = finiteNum(j.acct?.vram) ?? 0;
      if (!(acctTot > 0)) return 0;
      const vb = j.use?.vram_by;
      if (ng > 1 && vb && typeof vb === "object") {
        const vbVals = Object.values(vb).map(finiteNum).filter(v => v != null);
        const vbSum = vbVals.reduce((a, v) => a + v, 0);
        const totRem = Math.max(0, acctTot - vbSum);
        if (totRem <= 0) return 0;
        const thisMb = finiteNum(vb[g.uuid]) ?? cardActualMb;
        return Math.min(totRem, Math.max(0, acctTot / ng - thisMb));
      }
      return Math.max(0, acctTot / ng - cardActualMb);
    };
    const otherJobProcs = mine.filter(p => p.owner === "other_job");
    const cardOtherJobs = jobs.filter(x => isOtherJob(x) && (x.gpus || []).includes(g.uuid));
    const {byPerson: otherMbByPerson, anonMb: initAnonMb} = splitOtherCardVram(otherJobProcs, cardOtherJobs, g.uuid);
    let otherAnonMb = initAnonMb;
    const cardOtherNamedCnt = new Map();
    let cardOtherAnonCnt = 0;
    for (const j of cardOtherJobs) {
      const who = otherPersonName(j);
      if (who) cardOtherNamedCnt.set(who, (cardOtherNamedCnt.get(who) || 0) + 1);
      else cardOtherAnonCnt += 1;
    }
    const otherResvByPerson = new Map();
    let otherResvAnon = 0;
    for (const j of jobs) {
      if (isOtherJob(j)) {
        if ((j.gpus || []).includes(g.uuid)) {
          const vb = j.use?.vram_by;
          const vbOther = vb ? finiteNum(vb[g.uuid]) : null;
          const who = otherPersonName(j);
          if (!otherJobProcs.length && vbOther != null && vbOther > 0) {
            accounted += vbOther;
            if (who) otherMbByPerson.set(who, (otherMbByPerson.get(who) || 0) + vbOther);
            else otherAnonMb += vbOther;
          }
          const omb = vbOther != null ? vbOther
            : who ? ((otherMbByPerson.get(who) || 0) / Math.max(1, cardOtherNamedCnt.get(who) || 1))
            : (otherAnonMb / Math.max(1, cardOtherAnonCnt));
          const rMb = cardResvMb(j, omb);
          if (who) otherResvByPerson.set(who, (otherResvByPerson.get(who) || 0) + rMb);
          else otherResvAnon += rMb;
        }
        continue;
      }
      const ps = mine.filter(p => p.owner === "job" && p.job === j.name && (!p.project || p.project === j.project));
      const procMb = ps.reduce((a, p) => a + p.mb, 0);
      const vbMb = finiteNum(j.use?.vram_by?.[g.uuid]) ?? 0;
      const mb = procMb > 0 ? procMb : vbMb;
      if (!ps.length && !(j.gpus || []).includes(g.uuid)) continue;
      if (mb > 0) {
        if (!procMb) accounted += mb;
        const srcDesc = procMb > 0 ? t("member.home_seg_proc_src", {pids: ps.map(p => p.pid).join(","), hpids: ps.map(p => p.hpid).join(",")}) : t("member.home_seg_per_card_src");
        segs.push(seg(100 * mb / g.total, color(j.project), `${j.project} · ${j.name}\n${mb2g(mb)} GiB（${srcDesc}）`, j.name));
      }
      const resv = (uInfo.isUnsplit && !(mb > 0)) ? 0 : cardResvMb(j, mb);
      if (resv > 256) {
        resvSum += resv;
        resvLines.push(t("member.home_seg_resv_gpu", {name: j.name, gb: mb2g(resv), src: j.est?.src || ""}));
      }
    }
    for (const [who, mb] of otherMbByPerson.entries()) {
      if (mb > 0) segs.push(seg(100 * mb / g.total, personColor(who), `${who} · ${mb2g(mb)} GiB`, who));
    }
    if (otherAnonMb > 0) {
      hasAnonOther = true;
      segs.push(seg(100 * otherAnonMb / g.total, "var(--faint)", t("member.home_seg_other_vram_tip", {gb: mb2g(otherAnonMb)}), t("member.home_other_usage")));
    }
    for (const [who, rMb] of otherResvByPerson.entries()) {
      if (rMb > 256) {
        resvSum += rMb;
        resvLines.push(t("member.home_seg_resv_other_gpu", {who, gb: mb2g(rMb)}));
      }
    }
    if (otherResvAnon > 256) {
      resvSum += otherResvAnon;
      resvLines.push(t("member.home_seg_resv_other_gpu", {who: t("member.home_other_usage"), gb: mb2g(otherResvAnon)}));
    }
    for (const p of mine.filter(p => p.owner !== "job" && p.owner !== "other_job")) {
      const lab = p.owner === "keepalive" ? t("member.home_seg_gpu_ka")
        : p.comm || p.hpid != null ? t("member.home_seg_ext_proc_pid", {comm: p.comm || "", hpid: p.hpid}) : t("member.home_seg_ext_proc");
      segs.push(seg(100 * p.mb / g.total, p.owner === "keepalive" ? "var(--faint)" : "var(--muted)", `${lab}\n${mb2g(p.mb)} GiB`, p.owner === "keepalive" ? t("member.home_tag_keepalive") : p.comm || "", "hatch"));
    }
  }
  const rest = (g.used || 0) - accounted;
  if (uInfo.active && g.total > 0) {
    const show = uInfo.mb > 0 ? Math.min(uInfo.barMb, Math.max(0, rest)) : Math.max(0, rest);
    if (show > 0) {
      segs.push(seg(100 * show / g.total, uInfo.segBg, uInfo.tip, uInfo.segLabel, uInfo.segCls));
    }
  } else if (rest > 256 && g.total > 0) {
    const restTip = g.backend === "mps"
      ? t("member.home_seg_rest_mps", {gb: mb2g(rest)})
      : t("member.home_seg_rest_vram", {gb: mb2g(rest)});
    segs.push(seg(100 * rest / g.total, "var(--line)", restTip));
  }
  const sumW = Math.min(100, segs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
  const acctMb = g.used + resvSum, acctPct = g.total ? Math.min(100, 100 * acctMb / g.total) : 0;
  const mark = resvSum > 0 && acctPct > sumW
    ? `<b class="acct-mark" style="left:${acctPct}%" ${tip(t("member.home_seg_acct_gpu_tip", {acct: mb2g(acctMb), tot: mb2g(g.total), resv: mb2g(resvSum), lines: resvLines.join("\n")}))}></b>` : "";
  return {segs, mark, hasAnonOther};
}

function memSegs(h) {
  const m = h.status.info.mem, jobs = jobsOf(h).filter(j => j.use && (j.use.ram || j.acct));
  const segs = [], resvLines = [];
  const otherByPerson = new Map(), otherAnon = {ram: 0, resv: 0};
  let resvSum = 0, hasAnonOther = false;
  for (const j of jobs) {
    const r = j.use.ram || 0, anon = isOtherJob(j);
    const resv = j.acct ? Math.max(0, j.acct.ram - r) : 0;
    if (anon) {
      const who = otherPersonName(j);
      if (who) {
        const cur = otherByPerson.get(who) || {ram: 0, resv: 0};
        cur.ram += r; cur.resv += resv;
        otherByPerson.set(who, cur);
      } else {
        otherAnon.ram += r; otherAnon.resv += resv;
      }
      continue;
    }
    if (r > 0) segs.push(seg(100 * r / m.limit, color(j.project),
      j.kind === "ephemeral" ? t("member.home_seg_mem_eph_tip", {proj: j.project, name: j.name, gb: g1(r), pk: j.use.ram_peak != null ? g1(j.use.ram_peak) : "—"})
        : t("member.home_seg_mem_tip", {proj: j.project, name: j.name, gb: g1(r), pk: g1(j.use.ram_peak), nproc: j.use.nproc}),
      j.name));
    if (resv > 0.2) {
      resvSum += resv;
      resvLines.push(t("member.home_seg_resv_ram", {name: j.name, gb: g1(resv), src: j.est?.ram_src || ""}));
    }
  }
  for (const [who, info] of otherByPerson.entries()) {
    if (info.ram > 0) segs.push(seg(100 * info.ram / m.limit, personColor(who), `${who} · ${g1(info.ram)} GiB`, who));
    if (info.resv > 0.2) {
      resvSum += info.resv;
      resvLines.push(t("member.home_seg_resv_other_gpu", {who, gb: g1(info.resv)}));
    }
  }
  if (otherAnon.ram > 0) {
    hasAnonOther = true;
    segs.push(seg(100 * otherAnon.ram / m.limit, "var(--faint)", t("member.home_seg_other_vram_tip", {gb: g1(otherAnon.ram)}), t("member.home_other_usage")));
  }
  if (otherAnon.resv > 0.2) {
    resvSum += otherAnon.resv;
    resvLines.push(t("member.home_seg_resv_other_gpu", {who: t("member.home_other_usage"), gb: g1(otherAnon.resv)}));
  }
  const mp = memParts(m, jobs.reduce((a, j) => a + (j.use.ram || 0), 0)), anon = mp.anon;
  if (mp.sys > 0.2) segs.push(seg(100 * mp.sys / m.limit, "var(--muted)", t("member.home_seg_mem_sys", {gb: g1(mp.sys)}), "", "hatch"));
  if (mp.cache > 0.2) segs.push(seg(100 * mp.cache / m.limit, "var(--line)", t("member.home_seg_mem_cache", {gb: g1(mp.cache)})));
  // 记账标线按放行口径（anon + sum(resv)）定位，不叠加页缓存
  const sumW = Math.min(100, segs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
  const acctRam = anon + resvSum, acctPct = m.limit ? Math.min(100, 100 * acctRam / m.limit) : 0;
  const mark = resvSum > 0 && acctPct > sumW
    ? `<b class="acct-mark" style="left:${acctPct}%" ${tip(t("member.home_seg_acct_ram_tip", {acct: g1(acctRam), lim: g1(m.limit), resv: g1(resvSum), lines: resvLines.join("\n")}))}></b>` : "";
  return {segs, mark, hasAnonOther};
}

// 小曲线：每种资源一条；鼠标移上去，同组（同一台主机）的小曲线一起显示十字线，提示里给那一刻的全部数值
function spark(grp, t0, t1, pts, {lo = 0, hi = 100, ref = null, gap = 600} = {}) {
  const W = 200, H = 22, X = t => (W * (t - t0) / Math.max(1, t1 - t0)).toFixed(1);
  const Y = v => (H - 1.5 - (H - 3) * (Math.max(lo, Math.min(hi, v)) - lo) / Math.max(1e-9, hi - lo)).toFixed(1);
  let d = "", prev = null;
  for (const [t, v] of pts) {                     // 值缺失、或相邻两点隔太久（本机睡眠、看板停了）就断开
    if (v == null) { prev = null; continue; }
    d += `${prev != null && t - prev <= gap ? "L" : "M"}${X(t)},${Y(v)}`;
    prev = t;
  }
  const ns = `vector-effect="non-scaling-stroke"`;
  return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" data-grp="${esc(grp)}" aria-hidden="true">
    <line x1="0" x2="${W}" y1="${H - 0.5}" y2="${H - 0.5}" stroke="var(--line)" ${ns}/>
    ${ref != null ? `<line x1="0" x2="${W}" y1="${Y(ref)}" y2="${Y(ref)}" stroke="var(--bad)" stroke-dasharray="3 3" opacity=".55" ${ns}/>` : ""}
    <path d="${d}" fill="none" stroke="var(--accent)" stroke-width="1.5" stroke-linejoin="round" ${ns}/>
    <line class="xh" x1="0" x2="0" y1="0" y2="${H}" stroke="var(--muted)" ${ns} visibility="hidden"/></svg>`;
}
function ensureHostSeries(id) {
  if (!LIVE || !id) return;
  const sc = viewScope(), hk = sc === "all" ? `${id}:all` : id, c = HSER[hk], gen = D.generated;
  if (c && (c.busy || c.gen === gen || (c.err && c.errGen === gen))) return;
  setTimeout(() => loadHostSeries(id));
}
async function loadHostSeries(id) {
  const sc = viewScope(), hk = sc === "all" ? `${id}:all` : id, gen = D.generated, cur = HSER[hk];
  if (!LIVE || !id || (cur && (cur.busy || cur.gen === gen || (cur.err && cur.errGen === gen)))) return;
  const key = "hser:" + hk;
  if (!cur?.rows) etagClear(key);
  const prevRows = cur?.rows || null, hadErr = !!cur?.err;
  HSER[hk] = {rows: prevRows, gen: cur?.gen ?? null, busy: true, err: null, errGen: null};
  let changed = false;
  try {
    const res = await etagFetch(withScope(`api/host/${encodeURIComponent(id)}/series.json`, sc), key, {retry: true});
    if (res.notModified) {
      HSER[hk] = {rows: prevRows || [], gen, busy: false, err: null, errGen: null};
      changed = prevRows == null || hadErr;
    } else {
      const rows = Array.isArray(res.body?.series) ? res.body.series : [];
      HSER[hk] = {rows, gen, busy: false, err: null, errGen: null};
      changed = true;
    }
  } catch (e) {
    HSER[hk] = {rows: prevRows, gen: cur?.gen ?? null, busy: false, err: e.message || String(e), errGen: gen};
    changed = prevRows == null;
  }
  const cr = route();
  if (changed && ((cr.kind === "host" && cr.id === id) || (cr.drw?.k === "host" && cr.drw.id === id))) render(false);
}

function resCard(h) {
  const st = h.status, info = st.info, now = D.generated, t0 = now - RANGE * 3600;
  const lazySer = !Array.isArray(h.series) && !!h.series_omitted && LIVE;
  if (lazySer) ensureHostSeries(h.id);
  const hser = HSER[viewScope() === "all" ? `${h.id}:all` : h.id], serRows = Array.isArray(h.series) ? h.series : (hser?.rows || []);
  const serLoading = lazySer && hser?.rows == null && !hser?.err, serErr = lazySer && hser?.rows == null && !!hser?.err;
  const rows = serRows.filter(r => r.t >= t0), grp = "h:" + h.id, gs = info.gpus || [];
  SPKG[grp] = {t0, t1: now, at: tv => { const r = nearest(rows, tv); return r ? `${ts(r.t)}\n${t("member.home_res_sp_mem", {mem: g1(r.mem), lim: g1(r.lim), anon: r.anon != null ? t("member.home_res_sp_anon", {anon: g1(r.anon)}) : ""})}`
    + (r.gpu || []).map((g, k) => t("member.home_res_sp_gpu", {i: gs[k]?.i ?? k, used: mb2g(g[0]), tot: mb2g(g[1]), util: pctText(g[3])})).join("")
    + (r.cpu != null ? t("member.home_res_sp_cpu", {cpu: g1(r.cpu), thr: r.thr ? t("member.home_res_sp_thr", {thr: g1(r.thr)}) : ""}) : "")
    + (r.nfs != null ? t("member.home_res_sp_nfs", {ms: g1(r.nfs)}) : "") + (r.busy != null ? t("member.home_res_sp_busy", {pct: Math.round(r.busy)}) : "") : ""; }};
  const sp = (f, opt) => rows.length > 1 ? spark(grp, t0, now, rows.map(r => [r.t, f(r)]), opt)
    : serLoading ? `<span class="sm mut">${esc(t("member.home_res_sp_loading"))}</span>` : serErr ? `<span class="sm mut">${esc(t("member.home_res_sp_err"))}</span>` : `<span>${esc(t("member.home_res_sp_few"))}</span>`;
  const row = (l, bar, v, spk, lt = "") => `<span class="l" ${lt ? tip(lt) : ""}>${l}</span>${bar}<span class="v">${v}</span><div class="spk">${spk}</div>`;
  const big = (segs, marks = "") => segBar(segs, {cls: "bar big", marks});
  const hCards = hostGpuCards(h, {isOtherJob, visibleProject, projLabel: p => pname(p), projColor: p => color(p), etaOf, admin: !LIVE});
  const gpuDiag = hostGpuDiag(h);
  let s = "", hasGpuAnonOther = false, hasUnknownVram = false, hasUnavailVram = false, hasExtVram = false;
  if (!gs.length && gpuDiag.hasIssue) {
    const bkBadge = gpuDiag.backend === "rocm" ? `<span class="badge b-mute tag-sm">${esc(t("common.gpu_rocm_badge"))}</span> ` : "";
    const stBadge = `<span class="badge ${gpuDiag.badgeCls || "b-mute"} tag-sm">${esc(gpuDiag.badge)}</span>`;
    s += row("GPU", big([]), `${bkBadge}${stBadge}<span class="mut"> ${esc(gpuDiag.errorText || gpuDiag.tip)}</span>`, `<span class="sm mut">—</span>`, gpuDiag.tip);
  }
  gs.forEach((g, k) => {
    const isMps = g.backend === "mps", isRocm = g.backend === "rocm", room = st.room?.gpus?.[g.uuid], nm = gs.length > 1 ? `GPU ${g.i} ` : "GPU ";
    const uInfo = gpuUnacctInfo(h, g), up = uInfo.paused, umb = uInfo.mb;
    if (uInfo.isUnknown) hasUnknownVram = true;
    else if (uInfo.isUnavailable) hasUnavailVram = true;
    else if (uInfo.isExternal && uInfo.active) hasExtVram = true;
    const cardSt = hCards?.cards?.[k];
    const holdBadge = cardSt?.holdText ? ` <span class="badge b-warn" ${tip(cardSt.holdText)}>${esc(t("member.home_res_hold_badge"))}</span>` : "";
    const ownerBadge = !up && cardSt?.ownerPaused ? ` <span class="badge b-warn" ${tip(t("member.home_res_owner_paused_tip"))}>${esc(t("member.home_res_owner_paused"))}</span>` : "";
    const hostExclBadge = !up && cardSt?.hostExclLocked ? ` <span class="badge b-warn" ${tip(t("member.home_res_host_excl_tip"))}>${esc(t("member.home_res_host_excl"))}</span>` : "";
    const kaBadge = gs.length > 1 && cardSt?.state === "ka" ? ` <span class="badge b-mute" ${tip(t("member.home_res_ka_tip"))}>${esc(t("member.home_tag_keepalive"))}</span>` : "";
    const rocmBadge = isRocm ? ` <span class="badge b-mute">${esc(t("common.gpu_rocm_badge"))}</span>` : "";
    const diagBadge = gpuDiag.stale ? ` <span class="badge b-warn" ${tip(gpuDiag.tip)}>${esc(t("common.gpu_stale_badge"))}</span>`
      : (gpuDiag.hasIssue && !(uInfo.isUnavailable && up)) ? ` <span class="badge b-warn" ${tip(gpuDiag.tip)}>${esc(gpuDiag.errorText || gpuDiag.badge)}</span>` : "";
    const neutralBadge = (uInfo.isUnsplit || uInfo.isUnavailable)
      ? ` <span class="badge ${uInfo.badgeCls}" ${tip(uInfo.tip)}>${esc(uInfo.badge)}</span>`
      : "";
    const uNote = isMps
      ? ` <span class="badge b-mute" ${tip(t("member.home_res_mps_tip"))}>MPS</span>`
        + (room != null ? `<span class="mut" ${tip(t("member.home_res_room_mps_tip"))}>${esc(t("member.home_res_room_v", {gb: mb2g(room)}))}</span>` : "")
      : (uInfo.isExternal && up)
      ? `${rocmBadge}${diagBadge} <span class="badge b-warn" ${tip(uInfo.tip)}>${esc(t("member.home_res_ext_paused"))}</span>`
      : (uInfo.isUnavailable && up)
      ? `${rocmBadge}${neutralBadge}${diagBadge}`
      : rocmBadge + diagBadge + (room != null && !gpuDiag.stale ? `<span class="mut" ${tip(t("member.home_res_room_gpu_tip"))}>${esc(t("member.home_res_room_v", {gb: mb2g(room)}))}</span>` : "")
        + (uInfo.isExternal && umb >= UNACCT_VRAM_MIN_MB ? `<span class="mut" ${tip(uInfo.tip)}>${esc(t("member.home_res_ext_used", {gb: mb2g(umb)}))}</span>` : "")
        + neutralBadge + ownerBadge + hostExclBadge + holdBadge + kaBadge;
    const gsBar = gpuSegs(h, g);
    if (gsBar.hasAnonOther) hasGpuAnonOther = true;
    const vramTxt = finiteNum(g.total) > 0
      ? `${finiteNum(g.used) != null ? mb2g(g.used) : "—"} / ${mb2g(g.total)} GiB`
      : "—";
    s += row(nm + esc(t(isMps ? "member.home_res_vram_mps_lbl" : "member.home_res_vram_lbl")), big(gsBar.segs, gsBar.mark), `${vramTxt}${uNote}`,
      sp(r => r.gpu?.[k] ? 100 * r.gpu[k][0] / r.gpu[k][1] : null), `GPU ${g.i}：${g.name || ""}${isRocm ? " · ROCm" : ""}${isMps ? t("member.home_res_gpu_tip_mps") : ""}`);
    const U = utilText(gpuBusy(h, g.i), g.util);      // 吃满程度（只有保活时按 0，#51）：条、数与小曲线都是近 10 分钟平均（小曲线是 series 卡的第 4 项，#665）
    if (isMps) {
      s += row(nm + esc(t("member.home_res_util_lbl")), big([]), `—<span class="mut">${esc(t("member.home_res_mps_no_util"))}</span>`, `<span class="sm mut">—</span>`,
        `${g.name || "Apple Silicon (MPS)"}\n${t("member.home_res_mps_no_util_tip")}`);
    } else if (U.v == null) {
      s += row(nm + esc(t("member.home_res_util_lbl")), big([]), `—<span class="mut"> ${esc(t("common.gpu_util_unavail"))}</span>`,
        sp(r => r.gpu?.[k]?.[3]), U.tip);
    } else {
      s += row(nm + esc(t("member.home_res_util_lbl")), big([{w: U.v, bg: "var(--accent)", op: 0.6}]), `${U.big}${U.sub ? `<span class="mut">${esc(U.sub)}</span>` : ""}`,
        sp(r => r.gpu?.[k]?.[3]), t("member.home_res_util_tip", {span: U.span, tip: U.tip}));
    }
  });
  const m = info.mem;
  if (m) {
    const peakExtra = m.peak ? t("member.home_res_mem_peak", {gb: g1(m.peak)}) : null;
    const badExtra = [m.failcnt ? t("member.home_res_mem_failcnt", {n: m.failcnt}) : null, m.oom_kill ? t("member.home_res_mem_oom", {n: m.oom_kill}) : null].filter(Boolean);
    const extra = [peakExtra, ...badExtra].filter(Boolean);
    const mLbl = esc(t(m.src === "cgroup" ? "member.home_res_mem_cgroup" : m.src === "vm_stat" ? "member.home_res_mem_macos" : "member.home_lbl_mem"));
    const msBar = memSegs(h);
    const gateMark = `<b style="left:90%" ${tip(t("member.home_res_mem_gate_tip"))}></b>`;
    s += row(mLbl, big(msBar.segs, msBar.mark + gateMark),
      `${g1(m.used)} / ${g1(m.limit)} GiB${m.anon != null ? `<span class="mut" ${tip(t("member.home_res_mem_anon_tip"))}>${esc(t("member.home_res_mem_anon_v", {gb: g1(m.anon)}))}</span>` : ""}${st.room?.ram != null ? `<span class="mut" ${tip(t("member.home_res_mem_room_tip"))}>${esc(t("member.home_res_room_v", {gb: g1(st.room.ram)}))}</span>` : ""}${badExtra.length ? ` <span style="color:var(--bad)">${esc(badExtra.join("，"))}</span>` : ""}`,
      sp(r => r.lim ? 100 * (r.anon ?? r.mem) / r.lim : null, {ref: 90}), [t(m.src === "vm_stat" ? "member.home_res_mem_src_mac" : "member.home_res_mem_src_cg"), t("member.home_res_mem_spark_note"), ...extra].join("\n"));
  }
  const pr = info.press || {}, PSI = {cpu: "CPU", io: t("member.home_res_psi_io"), memory: t("member.home_res_psi_mem")};
  const psiT = k => pr.psi?.[k] != null ? t("member.home_res_psi_tip", {what: PSI[k], pct: g1(pr.psi[k])}) : "";
  const cpuDisp = hostCpuDisplay(info), q = cpuDisp.total;
  if (cpuDisp.used != null && q) {
    const js = jobsOf(h), acct = js.reduce((a, j) => a + (j.acct?.cpu || 0), 0), rc = st.room?.cpu;
    const ov = Object.fromEntries((st.throttle?.over || []).map(o => [o.project + "|" + o.name, o]));   // 限流中超核的任务（#39）
    const csegs = [], cpuResvLines = [];
    const otherCpuByPerson = new Map(), otherCpuAnon = {cores: 0, resv: 0};
    let cpuResvSum = 0;
    for (const j of js) {
      const c = j.use?.cores || 0, anon = isOtherJob(j);
      const resv = Math.max(0, (j.acct?.cpu || 0) - c);
      if (anon) {
        const who = otherPersonName(j);
        if (who) {
          const cur = otherCpuByPerson.get(who) || {cores: 0, resv: 0};
          cur.cores += c; cur.resv += resv;
          otherCpuByPerson.set(who, cur);
        } else {
          otherCpuAnon.cores += c; otherCpuAnon.resv += resv;
        }
        continue;
      }
      if (c > 0) csegs.push(seg(100 * c / q, color(j.project),
        t("member.home_res_cpu_job_tip", {proj: j.project, name: j.name, cores: g1s(c), over: ov[j.project + "|" + j.name] ? t("member.home_res_cpu_over", {give: ov[j.project + "|" + j.name].give, meas: g1(ov[j.project + "|" + j.name].cores)}) : ""}),
        j.name));
      if (resv > 0.05) {
        cpuResvSum += resv;
        cpuResvLines.push(t("member.home_res_cpu_resv_line", {name: j.name, gb: g1(resv), src: j.est?.cpu_src || ""}));
      }
    }
    for (const [who, infoC] of otherCpuByPerson.entries()) {
      if (infoC.cores > 0) csegs.push(seg(100 * infoC.cores / q, personColor(who), t("member.home_res_cpu_who_tip", {who, cores: g1(infoC.cores)}), who));
      if (infoC.resv > 0.05) {
        cpuResvSum += infoC.resv;
        cpuResvLines.push(t("member.home_seg_resv_other_gpu", {who, gb: g1(infoC.resv)}));
      }
    }
    if (otherCpuAnon.cores > 0) csegs.push(seg(100 * otherCpuAnon.cores / q, "var(--faint)", t("member.home_res_cpu_who_tip", {who: t("member.home_other_usage"), cores: g1(otherCpuAnon.cores)}), t("member.home_other_usage")));
    if (otherCpuAnon.resv > 0.05) {
      cpuResvSum += otherCpuAnon.resv;
      cpuResvLines.push(t("member.home_seg_resv_other_gpu", {who: t("member.home_other_usage"), gb: g1(otherCpuAnon.resv)}));
    }
    const otherCpu = info.cpu_used - js.reduce((a, j) => a + (j.use?.cores || 0), 0);
    if (otherCpu > 0.05) csegs.push(seg(100 * otherCpu / q, "var(--muted)", t("member.home_res_cpu_other_proc", {n: g1(otherCpu)}), "", "hatch"));
    const cpuSumW = Math.min(100, csegs.filter(x => x.w > 0).reduce((a, x) => a + x.w, 0));
    const acctCpu = info.cpu_used + cpuResvSum, acctCpuPct = q ? Math.min(100, 100 * acctCpu / q) : 0;
    const cpuMark = cpuResvSum > 0 && acctCpuPct > cpuSumW
      ? `<b class="acct-mark" style="left:${acctCpuPct}%" ${tip(t("member.home_res_cpu_acct_tip", {acct: g1(acctCpu), q: g1(q), resv: g1(cpuResvSum), lines: cpuResvLines.join("\n")}))}></b>` : "";
    const cpuHeadTip = info.os === "darwin"
      ? t("member.home_res_cpu_head_mac", {nproc: info.nproc ?? "—", quota: info.cpu_quota ? t("member.home_res_cpu_quota_n", {n: g1(info.cpu_quota)}) : t("member.home_res_cpu_quota_unset"), def: info.cpu_quota_src === "macos_default" ? t("member.home_res_cpu_mac_def") : ""})
      : cpuDisp.softQuota ? cpuDisp.tip
      : t("member.home_res_cpu_head_linux", {nproc: info.nproc ?? "—", quota: info.cpu_quota ? " " + t("member.home_res_cpu_quota_n", {n: g1(info.cpu_quota)}) : t("member.home_res_cpu_linux_unread")});
    s += row("CPU", big(csegs, cpuMark),
      `${esc(t("member.home_res_cpu_val_cores", {used: g1s(cpuDisp.used), q: cpuDisp.totalText}))}${cpuDisp.quotaNote ? `<span class="mut" ${tip(cpuDisp.tip)}>${esc(cpuDisp.quotaNote)}</span>` : ""}${st.room?.cpu_cap != null ? `<span class="mut" ${tip(t("member.home_res_cpu_acct_tip_long"))}>${esc(t("member.home_res_cpu_acct_lbl", {acct: g1(acct), cap: st.room.cpu_cap}))}</span>` : ""}${rc != null ? `<span class="mut" ${tip(t("member.home_res_cpu_room_tip"))}>${esc(t("member.home_res_room_v", {gb: g1(Math.max(0, rc))}))}</span>` : ""}${thrTag(h, "mut")}`,
      sp(r => r.cpu != null ? 100 * r.cpu / q : null),
      t("member.home_res_cpu_full_tip", {head: cpuHeadTip, psi: psiT("cpu")}));
  }
  const hc = hostCaps(h), isEph = hc.source === "ephemeral", isLoc = hc.home?.[0] === "local";
  const x = (isEph || isLoc) ? null : sharedParts();
  if (isEph) {
    for (const d of h.storage || []) {
      const used = Math.max(0, (d.total_gb || 0) - (d.avail_gb || 0));
      const pctUsed = d.total_gb > 0 ? Math.min(100, 100 * used / d.total_gb) : 0;
      const low = d.kind === "cloud" && d.avail_gb < 1;
      const kindTag = t(d.kind === "cloud" ? "member.home_res_disk_cloud" : "member.home_res_disk_temp");
      s += row(`${esc(d.label)} <span class="mut sm">[${esc(kindTag)}]</span>`,
        big([{w: pctUsed, bg: `var(${low ? "--bad" : "--accent"})`, op: 0.65}]),
        `<span style="${low ? "color:var(--bad);font-weight:600" : ""}">${esc(t("member.home_res_disk_avail", {avail: g1(d.avail_gb), tot: g1(d.total_gb)}))}</span>`,
        `<span class="sm mut">${esc(t(d.kind === "cloud" ? "member.home_res_disk_persist" : "member.home_res_disk_ephem"))}</span>`,
        t(d.kind === "cloud" ? "member.home_res_disk_cloud_tip" : "member.home_res_disk_temp_tip", {path: d.path}));
    }
  } else if (isLoc && h.work_disk) {
    const wd = h.work_disk, recN = (wd.reclaimable || []).length, gOn = !!(wd.disk_gate?.on || h.status?.disk_gate?.on);
    const badge = gOn ? ` <span class="badge b-bad">${esc(t("member.home_res_wd_paused"))}</span>` : recN ? ` <span class="badge b-warn">${esc(t("member.home_res_wd_reclaim", {n: recN}))}</span>` : "";
    s += row(esc(t("member.home_res_wd_lbl")), workDiskBar(wd, false),
      `<span style="${wd.low || gOn ? "color:var(--bad)" : ""}">${esc(t("member.home_res_disk_avail", {avail: Math.round((wd.free || 0) / GIB), tot: Math.round((wd.total || 0) / GIB)}))}</span><span class="mut">${esc(t("member.home_res_wd_ws", {ws: wd.work_b != null ? GB(wd.work_b) + " GiB" : t("member.home_res_wd_pending"), quota: wd.quota_gb ? t("member.home_res_wd_quota", {gb: wd.quota_gb}) : ""}))}</span>${badge}`,
      `<span class="sm mut">${esc(t("member.home_res_wd_only_this"))}</span>`,
      t("member.home_res_wd_tip", {root: wd.root, warn: wd.warn_gb, stop: wd.stop_gb}));
  } else if (x) {
    const dkLazy = !!D.disk?.detail_omitted && LIVE;
    if (dkLazy) ensureDiskDetail();
    const dkFull = diskDetailData();
    const pts = (dkFull?.hist || []).filter(r => r[0] >= now - 7 * 86400).map(r => [r[0], x.dk.total - r[1] / GIB]), dg = "d:" + h.id;
    SPKG[dg] = {t0: now - 7 * 86400, t1: now, at: tv => { const r = nearest(pts, tv, r => r[0]); return r ? t("member.home_res_dk_sp_tip", {ts: ts(r[0]), gb: g1(r[1])}) : ""; }};
    const lo = Math.min(x.dk.warn_gb || 0, ...pts.map(r => r[1])) * 0.9, hi = Math.max(1, ...pts.map(r => r[1])) * 1.05;
    const eta = x.dk.eta_days;
    const dkSpk = pts.length > 1 ? spark(dg, now - 7 * 86400, now, pts, {lo, hi, ref: x.dk.warn_gb, gap: 3 * 3600}) + esc(t("member.home_res_dk_7d"))
      : dkLazy && !DISK_DET.d ? (DISK_DET.err ? `<span class="sm mut">${esc(t("member.home_res_dk_7d_err"))}</span>` : `<span class="sm mut">${esc(t("member.home_res_dk_7d_loading"))}</span>`) : esc(t("member.home_res_dk_7d_wait"));
    s += row(`<a href="#/disk">${esc(t("member.home_shared_drive"))}</a>`, sharedBar(x, false), `<span style="${x.dk.free < x.dk.warn_gb ? "color:var(--bad)" : ""}">${esc(t("member.home_res_dk_free_int", {free: Math.round(x.dk.free), tot: Math.round(x.dk.total)}))}</span>${eta != null ? `<span class="mut" style="${eta < 3 ? "color:var(--bad)" : ""}">${esc(t("member.home_res_dk_eta_days", {d: eta}))}</span>` : ""}`,
      dkSpk,
      t("member.home_res_dk_tip", {path: x.dk.path, prog: diskProg(dkFull || D.disk), warn: x.dk.warn_gb, who: LIVE && ME && !ME.admin ? (D.disk?.by_person?.length ? t("member.home_res_dk_tip_user_all") : t("member.home_res_dk_tip_user_me")) : t("member.home_res_dk_tip_adm")}));
  }
  const nf = h.standalone ? null : pr.nfs;
  if (nf) {                                       // 共享盘读写延迟：条的一半是近 14 天基线（竖线），超过基线变红
    const hi = 2 * nf.base, w = nf.ms == null ? 0 : Math.min(100, 100 * nf.ms / hi);
    s += row(esc(t("member.home_res_nfs_lbl")), big([{w, bg: `var(${nf.slow ? "--bad" : "--accent"})`, op: 0.6}], `<b style="left:50%" ${tip(t("member.home_res_nfs_base_tip", {ms: g1(nf.base)}))}></b>`),
      `${nf.ms == null ? `<span class="mut">${esc(t("member.home_res_nfs_idle"))}</span>` : esc(t("member.home_res_nfs_val", {ms: g1(nf.ms)}))}<span class="mut">${esc(t("member.home_res_nfs_base_sub", {ms: g1(nf.base)}))}</span>`,
      sp(r => r.nfs, {lo: 0, hi: Math.max(hi, ...rows.map(r => r.nfs || 0)), ref: nf.base}),
      t("member.home_res_nfs_tip", {
        path: nf.path, addr: nf.addr || "—", ops: g1(nf.ops), mib: g1(nf.mib), minOps: nf.min_ops, floor: nf.floor,
        samp: nf.n < nf.need ? t("member.home_res_nfs_samp_low", {n: nf.n, need: nf.need, floor: nf.floor}) : t("member.home_res_nfs_samp_ok", {n: nf.n}),
        slow: nf.slow ? t("member.home_res_nfs_slow_now") : "", psi: psiT("io"),
      }));
  }
  const sg = st.storage || {}, L = hostLw(h);
  if (L) {
    const ht = heatTag(lwHeat(L));
    s += row(esc(t("member.home_res_lw_lbl")), lwBar(L, sg.local), lwVal(L) + (ht ? " " + ht : ""), esc(t(h.borrow ? "member.home_res_lw_borrow_wipe" : "member.home_res_lw_renew_wipe")),
      t("member.home_res_lw_tip", {base: LW_TIP}));
  }
  const dk = pr.disk;
  if (dk) s += row(esc(t("member.home_res_dk_io_lbl")), big([{w: dk.busy ?? 0, bg: "var(--accent)", op: 0.6}]),
    dk.busy == null ? "—" : `${esc(t("member.home_res_dk_busy", {pct: Math.round(dk.busy)}))}${dk.await != null ? `<span class="mut">${esc(t("member.home_res_dk_await", {ms: g1(dk.await)}))}</span>` : ""}`, sp(r => r.busy),
    t("member.home_res_dk_io_tip", {dev: dk.dev, psi: psiT("io")}));
  const ps = [...new Set([...jobsOf(h).map(j => j.project).filter(Boolean), ...Object.keys(x?.byP || {}), ...Object.keys(sg.local || {})])];
  const any = k => (st.gpu_procs || []).some(p => p.owner === k);
  const otherJobsH = jobsOf(h).filter(isOtherJob);
  const otherGpsH = (st.gpu_procs || []).filter(p => p.owner === "other_job");
  const otherPeople = [...new Set([...otherJobsH, ...otherGpsH].map(otherPersonName).filter(Boolean))];
  const hasAnonOther = hasGpuAnonOther || otherJobsH.some(j => !otherPersonName(j));
  const hasScratch = Object.values(sg.local || {}).some(v => v?.scratch);
  const lg = `<div class="legend">${ps.map(p => `<span><span class="dot" style="background:${color(p)}"></span>${esc(p)}</span>`).join("")}
    ${otherPeople.map(who => `<span><span class="dot" style="background:${personColor(who)}"></span>${esc(who)}</span>`).join("")}
    ${hasAnonOther ? `<span><span class="dot" style="background:var(--faint)"></span>${esc(t("member.home_other_usage"))}</span>` : ""}
    <span><span class="mark-dot"></span>${esc(t("member.home_res_lg_mark"))}</span>
    ${hasScratch ? `<span><span class="dot" style="background:var(--muted);opacity:.4"></span>${esc(t("member.home_res_lg_scratch"))}</span>` : ""}
    ${any("keepalive") ? `<span><span class="dot" style="background:var(--faint)"></span>${esc(t("member.home_seg_gpu_ka"))}</span>` : ""}
    ${hasUnknownVram ? `<span><span class="dot hatch-soft" style="background:var(--vram-unknown)"></span>${esc(t("member.home_res_lg_unknown"))}</span>` : ""}
    ${hasUnavailVram ? `<span><span class="dot hatch-soft" style="background:var(--vram-unavail)"></span>${esc(t("member.home_query_fail"))}</span>` : ""}
    ${hasExtVram ? `<span><span class="dot hatch" style="background:var(--warn)"></span>${esc(t("member.home_ext_gpu"))}</span>` : ""}
    ${x?.common.length ? `<span><span class="dot" style="background:var(--faint)"></span>${esc(t("member.home_res_lg_common"))}</span>` : ""}
    ${x?.rest.length ? `<span><span class="dot" style="background:var(--muted)"></span>${esc(t("member.home_res_lg_rest"))}</span>` : ""}
    <span><span class="dot hatch" style="background:var(--muted)"></span>${esc(t("member.home_res_lg_hatch"))}</span>
    ${L?.risk ? `<span><span class="dot hatch" style="background:var(--heat)"></span>${esc(t("member.home_res_lg_lw_risk"))}</span>` : ""}<span>${esc(t("member.home_res_lg_hover"))}</span></div>`;
  return `<div class="card"><div class="chd"><b>${esc(t("member.home_res_title"))}</b><span class="sm mut rs-range-sub">${esc(t("member.home_res_range_sub", {r: RANGE}))}</span>
    <span class="seg rs-range-seg">${[6, 24].map(r => `<button data-range="${r}" class="${r === RANGE ? "on" : ""}">${esc(t("member.home_res_range_btn", {r}))}</button>`).join("")}</span></div>
    <div class="rs">${s}</div>${lg}</div>`;
}
