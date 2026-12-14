/* ---------- 目标池自动抢卡：状态入口、管理抽屉、创建向导与异常善后（见 fleetgrab.py / fleetops.py，#1098） ---------- */

// 12 态唯一中文标签与视觉分级（与 labmon/fleetgrab.py 状态机严格一致）
const GRAB_STATUS = {
  waiting:         {label: "守候中",           cls: "b-ok",   cat: "active"},
  paused:          {label: "已暂停",           cls: "b-mute", cat: "active"},
  running:         {label: "预检中",           cls: "b-warn", cat: "exec"},
  submitting:      {label: "提交中",           cls: "b-warn", cat: "exec"},
  handoff:         {label: "交接新机中",       cls: "b-warn", cat: "exec"},
  retiring:        {label: "停旧退役中",       cls: "b-warn", cat: "exec"},
  needs_reconcile: {label: "待核对",           cls: "b-bad",  cat: "attention"},
  cleanup_failed:  {label: "待善后（双机并存）", cls: "b-bad",  cat: "attention"},
  tripped:         {label: "已熔断暂停",       cls: "b-bad",  cat: "attention"},
  done:            {label: "已完成",           cls: "b-ok",   cat: "history"},
  cancelled:       {label: "已取消",           cls: "b-mute", cat: "history"},
  expired:         {label: "守候到期",         cls: "b-mute", cat: "history"},
};
const GRAB_EXEC_SET = new Set(["running", "submitting", "handoff", "retiring"]);
const GRAB_ATT_SET = new Set(["needs_reconcile", "cleanup_failed", "tripped"]);
const GRAB_TERM_SET = new Set(["done", "cancelled", "expired"]);
const GRAB_OP_KINDS = new Set(["grab", "grab_reconcile", "grab_resolve"]);
const GRAB_TPL_LABEL = {
  target_pool: "目标池已有模板",
  source_rebuild: "源机克隆重建",
  holder_rebuild: "持有人历史克隆重建",
};

const GRAB_FAIL_BACKOFF_MS = 15000;

let GRAB = {
  data: null,
  at: 0,
  retryAfter: 0,
  offset: 0,
  loading: false,
  busy: false,
  err: null,
  msg: null,
  histOpen: false,
  cfgDraft: null,
  cfgBusy: false,
  cfgErr: null,
  cfgMsg: null,
  prioEdit: null,
  routeInit: null,
};
let GWIZ = null;
let GRAB_PV_SEQ = 0;
let GRAB_CLOCK = null;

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

function grabSummary() {
  const v = grabView();
  if (v) {
    const by_sid = {};
    for (const x of grabSortTasks(v.tasks || [])) {
      if (x.sid && !GRAB_TERM_SET.has(x.status) && !by_sid[x.sid]) {
        by_sid[x.sid] = {id: x.id, status: x.status, target_pool: x.target_pool, mode: x.mode};
      }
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

const grabTaskForSrv = sid => (sid ? grabSummary().by_sid[sid] || null : null);

function grabGenReqId() {
  return "req_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 8);
}

// 源机跨池抢卡资格前端唯一判定（与后端 fleetgrab.check_source_eligible + caps.FEATURE_NEEDS.platform_grab 对齐）
function grabSourceEligibility(x) {
  if (!x) return {ok: false, reason: "找不到该服务器", existing: null};
  const existing = grabTaskForSrv(x.id);
  if (existing) {
    const st = GRAB_STATUS[existing.status]?.label || existing.status;
    return {ok: false, existing, reason: `已有未结束的抢卡任务（${existing.id} · ${st}）`};
  }
  if (borrowOf(x)) return {ok: false, existing: null, reason: "借用中暂不支持跨池自动抢卡，请先归还"};
  if (isPromotedSrv(x)) return {ok: false, existing: null, reason: "已升格为常驻主机，首版暂不支持跨池自动抢卡"};
  const h = hostForSrv(x);
  if (h?.pool_id) return {ok: false, existing: null, reason: "属于共有算力池成员，首版暂不支持跨池自动抢卡"};
  if (h?.caps) {
    const sup = hostSupports(h, "platform_grab");
    if (!sup.ok) return {ok: false, existing: null, reason: sup.why || "当前主机形态不支持跨池自动抢卡"};
  }
  return {ok: true, existing: null, reason: ""};
}

function grabKnownPools() {
  const v = grabView(), out = new Map();
  for (const [p, priv] of fPools()) {
    const info = fops().pools?.[p] || {};
    out.set(p, {
      private: !!priv,
      avail_gpus: info.avail_gpus ?? null,
      exhausted: !!info.exhausted,
      specs: info.specs || [],
      has_template: !!info.ref,
    });
  }
  for (const [p, info] of Object.entries(v?.pools || {})) {
    const prev = out.get(p) || {};
    out.set(p, {
      ...prev,
      ...info,
      specs: (info.specs && info.specs.length) ? info.specs : (prev.specs || []),
    });
  }
  return [...out.entries()].sort((a, b) => (b[1].private ? 1 : 0) - (a[1].private ? 1 : 0) || byName(a[0], b[0]));
}

function grabAllServers() {
  return [...(D.fleet?.servers || []), ...(D.fleet?.mine || [])]
    .sort((a, b) => byName(a.holder, b.holder) || byName(a.id, b.id));
}

function grabCountdownSec(v = grabView()) {
  if (!v || !((v.summary?.waiting || 0) > 0)) return null;
  if (typeof v.next_check_at === "number" && Number.isFinite(v.next_check_at)) {
    const nowEst = LIVE ? (Date.now() / 1000 + GRAB.offset) : (v.server_time || D.generated || Date.now() / 1000);
    return Math.max(0, Math.round(v.next_check_at - nowEst));
  }
  return typeof v.countdown_s === "number" ? Math.max(0, Math.round(v.countdown_s)) : null;
}

function grabCountdownText(v = grabView()) {
  const s = grabCountdownSec(v);
  if (s == null) return "无待抢守候";
  if (s <= 0) return "即将巡检";
  const m = Math.floor(s / 60), r = s % 60;
  return m > 0 ? `${m} 分 ${r < 10 ? "0" + r : r} 秒` : `${r} 秒`;
}

function grabClockSync() {
  const open = DKEY?.startsWith("grab:") && LIVE && (grabView()?.summary?.waiting || 0) > 0;
  if (open && !GRAB_CLOCK) {
    GRAB_CLOCK = setInterval(() => {
      const el = document.querySelector("[data-grab-cd]");
      if (!el || !DKEY?.startsWith("grab:")) { grabClockStop(); return; }
      el.textContent = "下次巡检：" + grabCountdownText();
    }, 1000);
  } else if (!open && GRAB_CLOCK) {
    grabClockStop();
  }
}

function grabClockStop() {
  if (GRAB_CLOCK) { clearInterval(GRAB_CLOCK); GRAB_CLOCK = null; }
}

function grabApplyView(data) {
  if (!data || typeof data !== "object") return;
  GRAB.data = data;
  GRAB.at = Date.now();
  GRAB.retryAfter = 0;
  if (typeof data.server_time === "number" && Number.isFinite(data.server_time)) {
    GRAB.offset = data.server_time - Date.now() / 1000;
  }
  if (GWIZ?.open && !GWIZ.waitTouched) {
    const defH = grabCurSettings().default_wait_h;
    GWIZ.wait_h = defH === 0 ? 48 : defH;
    GWIZ.infinite = defH === 0;
  }
}

async function grabLoad(force = false) {
  if (!LIVE || !ME?.admin || GRAB.loading) return;
  const nowMs = Date.now();
  if (!force && ((GRAB.retryAfter && nowMs < GRAB.retryAfter) || (GRAB.at && nowMs - GRAB.at < 25000))) return;
  GRAB.loading = true;
  let changed = false;
  try {
    const res = await etagFetch("fleet/grab.json", "fleet/grab.json", {retry: true});
    if (!res.notModified && res.body) {
      grabApplyView(res.body);
      changed = true;
    } else {
      GRAB.at = Date.now();
      GRAB.retryAfter = 0;
    }
    GRAB.err = null;
  } catch (e) {
    const failAt = Date.now();
    GRAB.at = failAt;
    GRAB.retryAfter = failAt + GRAB_FAIL_BACKOFF_MS;
    GRAB.err = "读取自动抢卡状态失败：" + (e.message || e);
    changed = true;
  }
  GRAB.loading = false;
  if (changed) render(false);
  grabClockSync();
}

function grabPollIfDue() {
  if (!LIVE || !ME?.admin || !D.fleet || D.fleet.error) return;
  const nowMs = Date.now();
  if (GRAB.retryAfter && nowMs < GRAB.retryAfter) return;
  const inDrw = !!DKEY?.startsWith("grab:");
  const snapCounts = fops().grab?.counts;
  if (GRAB.data && snapCounts && JSON.stringify(snapCounts) !== JSON.stringify(GRAB.data.summary)) {
    return grabLoad(true);
  }
  const sum = grabSummary().counts;
  const hasAny = (sum.waiting || 0) + (sum.running || 0) + (sum.attention || 0) > 0;
  if (!inDrw && !(onFleetPage() && hasAny)) return;
  if (!GRAB.at || nowMs - GRAB.at >= 30000) grabLoad(false);
}

function grabLeave() {
  grabClockStop();
  GRAB.routeInit = null;
  GRAB.prioEdit = null;
  GRAB.err = null;
  GRAB.msg = null;
  if (!GRAB.cfgBusy) { GRAB.cfgDraft = null; GRAB.cfgErr = null; GRAB.cfgMsg = null; }
  if (GWIZ && !GWIZ.busy) GWIZ = null;
}

async function grabPost(act, body) {
  const r = await postJSON(`fleet/grab/${act}`, body || {});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) {
    const err = new Error(j.error || "HTTP " + r.status);
    err.status = r.status;
    throw err;
  }
  return j;
}

/* ---------- 入口组件：工具栏按钮、服务器卡片标签、详情按钮与池分组快捷入口 ---------- */

function grabOpsLink() {
  if (!D.fleet || D.fleet.error || (LIVE && ME && !ME.admin)) return "";
  const {counts: c, corrupt} = grabSummary();
  const waitN = c.waiting || 0, runN = c.running || 0, attN = c.attention || 0, pausedN = c.paused || 0;
  const activeN = waitN + runN;
  const dotClr = corrupt || attN > 0 ? "var(--bad)" : runN > 0 ? "var(--warn)" : waitN > 0 ? "var(--ok)" : "";
  const parts = [
    waitN ? `守候中 ${waitN}` : "",
    runN ? `执行中 ${runN}` : "",
    pausedN ? `已暂停 ${pausedN}` : "",
    attN ? `待人工处理 ${attN}` : "",
    corrupt ? "状态文件损坏" : "",
  ].filter(Boolean);
  const hint = parts.length
    ? `自动抢卡（${parts.join(" · ")}）；点开查看队列、调整巡检间隔或处理异常`
    : "打开「自动抢卡」抽屉：跨池迁移（先开后停）与目标池空位补开";
  const badge = attN > 0 || corrupt
    ? `<span class="ct bad">${corrupt ? "!" : attN}</span>`
    : activeN > 0 ? `<span class="mut">${activeN}</span>` : "";
  return `<button type="button" class="btn" id="fleet-grab-btn" data-drw="${DH.grab()}" ${tip(hint)}>${icon("zap")}自动抢卡${badge ? " " + badge : ""}${dotClr ? `<span class="cdot" style="background:${dotClr}"></span>` : ""}</button>`;
}

function grabCardTag(x) {
  if (!x || D.fleet?.scope === "self" || (LIVE && ME && !ME.admin)) return "";
  const gt = grabTaskForSrv(x.id);
  if (!gt) return "";
  const st = gt.status;
  const target = gt.target_pool ? ` → ${gt.target_pool}` : "";
  if (st === "cleanup_failed") {
    return `<button type="button" class="badge b-bad grab-chip" data-drw="${DH.grab()}" ${tip("跨池抢卡新旧双机并存，需人工善后；点击打开自动抢卡抽屉")}>抢卡待善后</button>`;
  }
  if (st === "needs_reconcile") {
    return `<button type="button" class="badge b-bad grab-chip" data-drw="${DH.grab()}" ${tip("抢卡提交或交接结果未明，需先只读核对；点击打开自动抢卡抽屉")}>抢卡待核对</button>`;
  }
  if (st === "tripped") {
    return `<button type="button" class="badge b-bad grab-chip" data-drw="${DH.grab()}" ${tip("抢卡连续出错已熔断暂停；点击查看原因并恢复")}>抢卡已熔断</button>`;
  }
  if (GRAB_EXEC_SET.has(st)) {
    return `<button type="button" class="badge b-warn grab-chip" data-drw="${DH.grab()}" ${tip(`正在执行跨池抢卡（${GRAB_STATUS[st]?.label || st}）；点击查看进度`)}>抢卡执行中${esc(target)}</button>`;
  }
  if (st === "waiting") {
    return `<button type="button" class="badge b-ok grab-chip" data-drw="${DH.grab()}" ${tip(`正在守候目标池空位（任务 ${gt.id}）；点击打开自动抢卡抽屉`)}>抢卡守候中${esc(target)}</button>`;
  }
  return `<button type="button" class="badge b-mute grab-chip" data-drw="${DH.grab()}" ${tip(`跨池抢卡已暂停（任务 ${gt.id}）；点击打开自动抢卡抽屉`)}>抢卡已暂停${esc(target)}</button>`;
}

function grabSrvBtn(x) {
  if (!canOps() || !x) return "";
  const elg = grabSourceEligibility(x);
  if (elg.existing) {
    return `<button type="button" class="btn" data-drw="${DH.grab()}" ${tip(`${elg.reason}；点击前往自动抢卡抽屉管理`)}>${icon("zap")}查看抢卡任务</button>`;
  }
  if (!elg.ok) {
    return `<button type="button" class="btn" disabled ${tip(elg.reason)}>${icon("zap")}挂自动抢卡</button>`;
  }
  return `<button type="button" class="btn" data-drw="${esc(DH.grab("srv:" + x.id))}" ${tip("为这台服务器挂一次性跨池自动抢卡：目标池有空卡时先开新机并验证就绪，再停止旧机")}>${icon("zap")}挂自动抢卡</button>`;
}

function grabPoolBtn(pool) {
  if (!pool || !canOps()) return "";
  return `<button type="button" class="btn mini-btn pg-grab-btn" data-drw="${esc(DH.grab("pool:" + pool))}" ${tip(`以 ${pool} 为目标池新建自动抢卡任务（满卡时同样允许挂起守候）`)}>${icon("zap")}挂自动抢卡</button>`;
}

/* ---------- 巡检设置校验与保存（POST /fleet/grab/settings） ---------- */

function grabCurSettings() {
  const s = grabView()?.settings || {};
  const dw = Object.prototype.hasOwnProperty.call(s, "default_wait_h")
    ? (s.default_wait_h == null ? 0 : Number(s.default_wait_h))
    : 48;
  return {
    min_min: s.min_min ?? 1,
    max_min: s.max_min ?? 5,
    default_wait_h: dw,
  };
}

function grabCfgDraft() {
  return GRAB.cfgDraft || grabCurSettings();
}

function grabEnsureCfgDraft() {
  if (!GRAB.cfgDraft) GRAB.cfgDraft = {...grabCurSettings()};
  GRAB.cfgMsg = null;
}

function grabCheckCfg() {
  const cur = grabCurSettings(), dr = grabCfgDraft();
  const errs = [], bad = [];
  const parseIntRange = (raw, key, label, lo, hi) => {
    const s = String(raw ?? "").trim();
    if (!/^\d+$/.test(s)) { bad.push(key); errs.push(`${label}须为 ${lo}–${hi} 的整数`); return null; }
    const n = Number(s);
    if (n < lo || n > hi) { bad.push(key); errs.push(`${label}须在 ${lo}–${hi} 之间`); return null; }
    return n;
  };
  const minM = parseIntRange(dr.min_min, "min_min", "最短巡检间隔", 1, 60);
  const maxM = parseIntRange(dr.max_min, "max_min", "最长巡检间隔", 1, 60);
  if (minM != null && maxM != null && minM > maxM) {
    bad.push("min_min", "max_min");
    errs.push("最短巡检间隔不能大于最长巡检间隔");
  }
  const dwRaw = String(dr.default_wait_h ?? "").trim();
  let dw = null;
  if (dwRaw === "" || dwRaw === "0") {
    dw = 0;
  } else {
    dw = parseIntRange(dwRaw, "default_wait_h", "默认守候时长", 1, 720);
  }
  const curDw = cur.default_wait_h == null ? 0 : Number(cur.default_wait_h);
  const changed = minM !== Number(cur.min_min) || maxM !== Number(cur.max_min) || dw !== curDw;
  return {
    bad, errs,
    body: !bad.length && changed ? {min_min: minM, max_min: maxM, default_wait_h: dw, rev: grabView()?.rev} : null,
  };
}

function grabSyncCfgUi() {
  const {bad, errs, body} = grabCheckCfg();
  const hint = document.querySelector("[data-grab-cfghint]");
  if (hint) { hint.textContent = errs.join("；"); hint.hidden = !errs.length; }
  document.querySelector('[data-grab="cfg-save"]')?.toggleAttribute("disabled", !body || GRAB.cfgBusy || !canOps());
  for (const k of ["min_min", "max_min", "default_wait_h"]) {
    document.getElementById("grab-cfg-" + k)?.setAttribute("aria-invalid", String(bad.includes(k)));
  }
}

/* ---------- 创建向导：初始化、预览（/fleet/grab/preview）与提交（/fleet/grab/create） ---------- */

function grabInitWizard(opts = {}) {
  const mode = opts.mode === "open" ? "open" : "migrate";
  const allSrvs = grabAllServers();
  const eligibleSrvs = allSrvs.filter(s => grabSourceEligibility(s).ok);
  let sid = opts.sid || "";
  if (mode === "migrate" && !sid && eligibleSrvs.length) sid = eligibleSrvs[0].id;
  const src = sid ? srvById(sid) : null;
  const pools = grabKnownPools();
  let targetPool = opts.target_pool || "";
  if (!targetPool || (mode === "migrate" && src && targetPool === src.pool)) {
    const pick = pools.find(([p]) => mode !== "migrate" || !src || p !== src.pool);
    targetPool = pick ? pick[0] : "";
  }
  const ppl = Object.keys(fops().people || {}).sort(byName);
  const holder = opts.holder || (mode === "open" ? (ME?.fleet_person && ppl.includes(ME.fleet_person) ? ME.fleet_person : ppl[0] || "") : src?.holder || "");
  const defH = grabCurSettings().default_wait_h;
  GWIZ = {
    open: true,
    mode,
    sid,
    holder,
    target_pool: targetPool,
    target_spec: "",
    gpus: 1,
    wait_h: defH === 0 ? 48 : defH,
    infinite: defH === 0,
    waitTouched: false,
    priority: 50,
    force_ack: false,
    request_id: grabGenReqId(),
    pv: null,
    pvBusy: false,
    pvErr: null,
    pvOffline: !LIVE,
    busy: false,
    err: null,
  };
  if (LIVE && canOps()) grabRunPreview();
}

function grabWizPayload(withReqId = false) {
  const W = GWIZ;
  if (!W) return null;
  const prioRaw = String(W.priority ?? "").trim();
  const prio = prioRaw === "" ? 50 : (/^\d+$/.test(prioRaw) ? Number(prioRaw) : NaN);
  const waitH = W.infinite ? 0 : (/^\d+$/.test(String(W.wait_h ?? "").trim()) ? Number(W.wait_h) : NaN);
  const body = {
    mode: W.mode,
    target_pool: W.target_pool,
    ...(W.target_spec ? {target_spec: W.target_spec} : {}),
    priority: prio,
    wait_h: waitH,
  };
  if (W.mode === "migrate") {
    body.sid = W.sid;
    body.force_ack = !!W.force_ack;
  } else {
    body.holder = String(W.holder || "").trim();
    body.gpus = /^\d+$/.test(String(W.gpus ?? "").trim()) ? Number(W.gpus) : NaN;
  }
  if (withReqId) body.request_id = W.request_id || (W.request_id = grabGenReqId());
  return body;
}

function grabWizValidate() {
  const W = GWIZ;
  if (!W) return "向导未打开";
  if (!W.target_pool) return "请选择目标资源池";
  if (W.mode === "migrate") {
    if (!W.sid) return "请选择源服务器";
    const s = srvById(W.sid);
    if (!s) return `找不到源服务器 ${W.sid}`;
    const elg = grabSourceEligibility(s);
    if (!elg.ok) return elg.reason;
    if (s.pool === W.target_pool) return `${s.id} 当前就在 ${W.target_pool}，同池请用「换节点」`;
  } else {
    const h = String(W.holder || "").trim();
    if (!h || !NAME_RE.test(h)) return "请选择或填写合法持有人名称";
    const g = String(W.gpus ?? "").trim();
    if (!/^\d+$/.test(g) || Number(g) < 1 || Number(g) > 64) return "GPU 卡数须为 1–64 的整数";
  }
  const p = String(W.priority ?? "").trim();
  if (p !== "" && (!/^\d+$/.test(p) || Number(p) < 0 || Number(p) > 99)) return "优先级须为 0–99 的整数（0 为最高）";
  if (!W.infinite) {
    const wh = String(W.wait_h ?? "").trim();
    if (!/^\d+$/.test(wh) || Number(wh) < 1 || Number(wh) > 720) return "守候时长须为 1–720 小时，或勾选无限守候";
  }
  return "";
}

async function grabRunPreview() {
  const W = GWIZ;
  if (!W || !canOps()) return;
  if (!LIVE) { W.pv = null; W.pvErr = null; W.pvBusy = false; W.pvOffline = true; return; }
  if (grabWizValidate()) { W.pv = null; W.pvErr = null; W.pvBusy = false; W.pvOffline = false; return; }
  const seq = ++GRAB_PV_SEQ;
  W.pvBusy = true; W.pvErr = null; W.pvOffline = false; render(false);
  try {
    const j = await grabPost("preview", grabWizPayload(false));
    if (seq === GRAB_PV_SEQ && GWIZ === W) { W.pv = j; W.pvErr = null; W.pvOffline = false; }
  } catch (e) {
    if (seq === GRAB_PV_SEQ && GWIZ === W) {
      W.pv = null;
      if (e?.status === 501) { W.pvErr = null; W.pvOffline = true; }
      else { W.pvErr = e.message || String(e); W.pvOffline = false; }
    }
  }
  if (seq === GRAB_PV_SEQ && GWIZ === W) { W.pvBusy = false; render(false); }
}

function grabWizMutate(patch, {preview = true} = {}) {
  if (!GWIZ) return;
  const next = {...patch};
  if (("sid" in next && next.sid !== GWIZ.sid) || ("mode" in next && next.mode !== GWIZ.mode)) {
    next.force_ack = false;
    next.pv = null;
    next.pvErr = null;
  }
  Object.assign(GWIZ, next, {err: null, request_id: grabGenReqId()});
  if (preview && LIVE && canOps()) grabRunPreview();
  else render(false);
}

/* ---------- 动作处理（data-grab / data-gw） ---------- */

async function grabAct(act, d = {}) {
  GRAB.err = null; GRAB.msg = null;
  if (act === "refresh") { await grabLoad(true); return; }
  if (act === "wiz-open") {
    if (!canOps()) return;
    if (GWIZ?.open) { GWIZ = null; return render(false); }
    grabInitWizard({mode: d.mode || "migrate", sid: d.sid || "", target_pool: d.pool || ""});
    return render(false);
  }
  if (act === "wiz-cancel") { GWIZ = null; return render(false); }
  if (act === "wiz-mode") {
    if (!GWIZ || !canOps()) return;
    grabInitWizard({
      mode: d.mode === "open" ? "open" : "migrate",
      sid: GWIZ.sid || "",
      holder: GWIZ.holder || "",
      target_pool: GWIZ.target_pool,
    });
    return render(false);
  }
  if (act === "wiz-wait") {
    if (!GWIZ) return;
    if (d.val === "inf") grabWizMutate({infinite: true, waitTouched: true}, {preview: false});
    else grabWizMutate({infinite: false, wait_h: Number(d.val) || 48, waitTouched: true}, {preview: false});
    return;
  }
  if (act === "wiz-gpu") {
    if (!GWIZ) return;
    grabWizMutate({gpus: Number(d.val) || 1});
    return;
  }
  if (act === "wiz-submit") {
    if (!GWIZ || GWIZ.busy || !canOps()) return;
    const why = grabWizValidate();
    if (why) { GWIZ.err = why; return render(false); }
    const W = GWIZ;
    W.busy = true; W.err = null; render(false);
    try {
      const j = await grabPost("create", grabWizPayload(true));
      if (j.grab) grabApplyView(j.grab);
      const tid = j.task?.id || "";
      GWIZ = null;
      GRAB.msg = j.created === false
        ? `命中幂等请求，已返回现有抢卡任务 ${tid}`
        : `已创建抢卡任务 ${tid}，进入守候队列`;
    } catch (e) {
      if (GWIZ === W) { W.busy = false; W.err = e.message || String(e); }
    }
    return render(false);
  }
  if (act === "cfg-save") {
    if (!canOps() || GRAB.cfgBusy) return;
    const {body, errs} = grabCheckCfg();
    if (!body) { GRAB.cfgErr = errs.join("；") || null; return render(false); }
    GRAB.cfgBusy = true; GRAB.cfgErr = null; GRAB.cfgMsg = null; render(false);
    try {
      const j = await grabPost("settings", body);
      if (j.grab) grabApplyView(j.grab);
      GRAB.cfgDraft = null;
      GRAB.cfgMsg = `已保存：每 ${j.settings?.min_min ?? body.min_min}–${j.settings?.max_min ?? body.max_min} 分钟随机巡检`;
    } catch (e) {
      GRAB.cfgErr = e.message || String(e);
    }
    GRAB.cfgBusy = false;
    return render(false);
  }
  if (act === "cfg-reset") {
    GRAB.cfgDraft = null; GRAB.cfgErr = null; GRAB.cfgMsg = null;
    return render(false);
  }
  if (act === "prio-open") {
    const t = (grabView()?.tasks || []).find(x => x.id === d.id);
    if (!t || !canOps()) return;
    GRAB.prioEdit = GRAB.prioEdit?.id === t.id ? null : {id: t.id, val: String(grabPrio(t)), rev: t.rev, busy: false, err: null};
    if (GRAB.prioEdit) FFOCUS = "grab-prio-in";
    return render(false);
  }
  if (act === "prio-cancel") { GRAB.prioEdit = null; return render(false); }
  if (act === "prio-save") {
    const pe = GRAB.prioEdit;
    if (!pe || pe.busy || !canOps()) return;
    const raw = String(pe.val ?? "").trim();
    if (!/^\d+$/.test(raw) || Number(raw) < 0 || Number(raw) > 99) {
      pe.err = "优先级须为 0–99 的整数（0 为最高）";
      return render(false);
    }
    pe.busy = true; pe.err = null; render(false);
    try {
      const j = await grabPost("priority", {id: pe.id, priority: Number(raw), rev: pe.rev});
      if (j.grab) grabApplyView(j.grab);
      GRAB.prioEdit = null;
      GRAB.msg = `已更新任务 ${pe.id} 优先级为 P${Number(raw)}`;
    } catch (e) {
      pe.busy = false; pe.err = e.message || String(e);
    }
    return render(false);
  }
  if (act === "cancel-pop" || act === "resolve-pop") {
    const key = act === "cancel-pop" ? d.id : `${d.id}:${d.action}`;
    popToggle(act === "cancel-pop" ? "grab-cancel" : "grab-resolve", key, {busy: false, err: null, rev: d.rev});
    return render(false);
  }
  if (act === "pause-all" || act === "resume-all") {
    if (!canOps() || GRAB.busy) return;
    const want = act === "pause-all" ? "waiting" : "paused";
    const list = (grabView()?.tasks || []).filter(t => t.status === want);
    if (!list.length) return;
    GRAB.busy = true; render(false);
    let okN = 0;
    try {
      for (const t of list) {
        const j = await grabPost(act === "pause-all" ? "pause" : "resume", {id: t.id, rev: t.rev});
        if (j.grab) grabApplyView(j.grab);
        okN++;
      }
      GRAB.msg = act === "pause-all" ? `已暂停 ${okN} 项守候任务` : `已恢复 ${okN} 项任务守候`;
    } catch (e) {
      GRAB.err = e.message || String(e);
    }
    GRAB.busy = false;
    return render(false);
  }
  if (["pause", "resume", "cancel", "reconcile", "resolve"].includes(act)) {
    if (!canOps() || GRAB.busy) return;
    const tid = d.id || "", rev = d.rev != null && d.rev !== "" ? Number(d.rev) : undefined;
    const pop = POP;
    GRAB.busy = true;
    if (pop) { pop.busy = true; pop.err = null; }
    render(false);
    try {
      const payload = {id: tid, ...(rev != null ? {rev} : {}), ...(act === "resolve" ? {action: d.action} : {})};
      const j = await grabPost(act, payload);
      if (j.grab) grabApplyView(j.grab);
      if (j.ops) {
        OPS = j.ops;
        if (j.ops.op?.active) pollOps();
      }
      if (POP === pop) popClose();
      GRAB.msg = act === "pause" ? `已暂停任务 ${tid}`
        : act === "resume" ? `已恢复任务 ${tid} 守候`
        : act === "cancel" ? `已取消任务 ${tid}`
        : act === "reconcile" ? `已发起只读核对（任务 ${tid}），不重复提交新作业`
        : `已执行善后动作（任务 ${tid}）`;
    } catch (e) {
      if (POP === pop && pop) { pop.busy = false; pop.err = e.message || String(e); }
      else GRAB.err = e.message || String(e);
    }
    GRAB.busy = false;
    return render(false);
  }
}

function grabInput(el, evType) {
  const d = el.dataset || {};
  if (d.grabCfg && canOps()) {
    grabEnsureCfgDraft();
    GRAB.cfgDraft[d.grabCfg] = el.value;
    GRAB.cfgErr = null;
    grabSyncCfgUi();
    return;
  }
  if (el.id === "grab-prio-in" && GRAB.prioEdit) {
    GRAB.prioEdit.val = el.value;
    GRAB.prioEdit.err = null;
    return;
  }
  if (!d.gw || !GWIZ) return;
  const k = d.gw;
  if (k === "sid") {
    const s = srvById(el.value);
    const patch = {sid: el.value, holder: s?.holder || "", force_ack: false, pv: null, pvErr: null};
    if (s && GWIZ.target_pool === s.pool) {
      const alt = grabKnownPools().find(([p]) => p !== s.pool);
      patch.target_pool = alt ? alt[0] : "";
      patch.target_spec = "";
    }
    return grabWizMutate(patch);
  }
  if (k === "target_pool") return grabWizMutate({target_pool: el.value, target_spec: ""});
  if (k === "target_spec") return grabWizMutate({target_spec: el.value});
  if (k === "holder") return grabWizMutate({holder: el.value}, {preview: evType === "change"});
  if (k === "gpus") return grabWizMutate({gpus: el.value}, {preview: evType === "change"});
  if (k === "wait_h") { GWIZ.wait_h = el.value; GWIZ.infinite = false; GWIZ.waitTouched = true; GWIZ.err = null; if (evType === "change") render(false); return; }
  if (k === "infinite") return grabWizMutate({infinite: el.checked, waitTouched: true}, {preview: false});
  if (k === "priority") { GWIZ.priority = el.value; GWIZ.err = null; if (evType === "change") render(false); return; }
  if (k === "force_ack") return grabWizMutate({force_ack: el.checked});
}

/* ---------- 渲染子区块：设置条、创建向导、待处理异常区、活跃队列与历史 ---------- */

function grabSettingsHtml(v) {
  const ops = canOps(), c = v?.summary || {waiting: 0, running: 0, paused: 0, attention: 0};
  const dr = grabCfgDraft(), {bad, errs, body} = grabCheckCfg();
  const lc = v?.last_check, lcTs = safeTs(lc?.t);
  const lcTxt = lcTs ? `上次巡检 ${lcTs}${lc.note ? " · " + lc.note : ""}` : "尚无巡检记录";
  const dis = !ops || GRAB.cfgBusy ? " disabled" : "";
  const batchBtns = ops ? [
    c.waiting > 0 ? `<button type="button" class="btn mini-btn" data-grab="pause-all" ${GRAB.busy ? "disabled" : ""} ${tip("暂停全部守候中的抢卡任务，立即停止后台巡检")}>${icon("pause")}全部暂停</button>` : "",
    c.paused > 0 ? `<button type="button" class="btn mini-btn" data-grab="resume-all" ${GRAB.busy ? "disabled" : ""} ${tip("恢复全部已暂停的任务继续守候（已熔断任务需单条核对后恢复）")}>${icon("play")}全部恢复</button>` : "",
  ].filter(Boolean).join("") : "";
  const numFld = (k, label, lo, hi, tipTxt = "") => `<label for="grab-cfg-${k}" ${tipTxt ? tip(tipTxt) : ""}>${label}<input id="grab-cfg-${k}" class="fld-in ao-in" type="number" inputmode="numeric" min="${lo}" max="${hi}" step="1" data-grab-cfg="${k}" value="${esc(dr[k] ?? "")}" aria-invalid="${bad.includes(k)}"${dis}></label>`;
  return `<section class="ao-sec" id="grab-settings">
    <div class="ao-sec-hd">
      <div><b>巡检节奏与队列状态</b><div class="sm mut">多任务共享单轮一次池查询，无守候任务时零巡检、零平台请求</div></div>
      <div class="row wrap" style="gap:6px">${batchBtns}${LIVE ? `<button type="button" class="btn mini-btn" data-grab="refresh" ${GRAB.loading ? "disabled" : ""}>${icon("renew")}${GRAB.loading ? "刷新中…" : "刷新"}</button>` : ""}</div>
    </div>
    <div class="ao-tags">
      <span class="badge ${c.waiting ? "b-ok" : "b-mute"}">守候中 ${c.waiting || 0}</span>
      ${c.running ? `<span class="badge b-warn">执行中 ${c.running}</span>` : ""}
      ${c.paused ? `<span class="badge b-mute">已暂停 ${c.paused}</span>` : ""}
      ${c.attention ? `<span class="badge b-bad">待处理 ${c.attention}</span>` : ""}
      <span class="chip" data-grab-cd>下次巡检：${esc(grabCountdownText(v))}</span>
      <span class="sm mut">${esc(lcTxt)}</span>
    </div>
    <div class="ao-gd-bar" style="margin-top:10px">
      <div class="ao-grid">
        ${numFld("min_min", "最短间隔（分钟）", 1, 60, "每次巡检后随机等待的最小分钟数（1–60）")}
        ${numFld("max_min", "最长间隔（分钟）", 1, 60, "每次巡检后随机等待的最大分钟数（1–60，与最短相等即固定间隔）")}
        ${numFld("default_wait_h", "默认守候（小时，0=无限）", 0, 720, "新建任务缺省守候时长；填 0 表示无限守候")}
      </div>
      ${ops ? `<div class="ao-gd-acts"><button type="button" class="btn" data-grab="cfg-reset" ${!GRAB.cfgDraft || GRAB.cfgBusy ? "disabled" : ""}>重置</button><button type="button" class="btn pri" data-grab="cfg-save" ${!body || GRAB.cfgBusy ? "disabled" : ""}>${GRAB.cfgBusy ? "保存中…" : "保存巡检设置"}</button></div>` : ""}
    </div>
    <div class="rn-err" data-grab-cfghint role="status"${errs.length ? "" : " hidden"}>${esc(errs.join("；"))}</div>
    ${GRAB.cfgErr ? `<div class="rn-err" role="alert">${esc(GRAB.cfgErr)}</div>` : ""}
    ${GRAB.cfgMsg ? `<div class="rn-state" role="status">${esc(GRAB.cfgMsg)}</div>` : ""}
    ${!ops ? `<div class="sm mut" style="margin-top:6px">${opsNote()}</div>` : ""}
  </section>`;
}

function grabWizardHtml() {
  if (!GWIZ?.open || !canOps()) return "";
  const W = GWIZ, isMig = W.mode === "migrate";
  const allSrvs = grabAllServers(), pools = grabKnownPools();
  const src = isMig && W.sid ? srvById(W.sid) : null;
  const targetPoolRec = pools.find(([p]) => p === W.target_pool)?.[1] || null;
  const specs = targetPoolRec?.specs || [];
  const selSpec = specs.find(s => s.specificationId === W.target_spec) || null;
  const spAmt = Number(selSpec?.specificationAmount) || 0;
  const ppl = Object.keys(fops().people || {}).sort(byName);
  const srcOpts = allSrvs.map(s => {
    const elg = grabSourceEligibility(s);
    const label = `${s.holder} · ${s.id}（${s.pool || "未标池"} · ${s.gpus || 1} 卡）${elg.ok ? "" : " — " + elg.reason}`;
    return `<option value="${esc(s.id)}"${W.sid === s.id ? " selected" : ""}${elg.ok ? "" : " disabled"}>${esc(label)}</option>`;
  }).join("");
  const poolOpts = pools
    .filter(([p]) => !isMig || !src || p !== src.pool)
    .map(([p, info]) => {
      const av = info.exhausted ? "当前满卡（可挂守候）" : info.avail_gpus != null ? `空 ${info.avail_gpus} 卡` : "余量待查";
      const tpl = info.has_template ? "已有模板" : "无模板（可重建）";
      return `<option value="${esc(p)}"${W.target_pool === p ? " selected" : ""}>${esc(`${p}（${info.private ? "专用" : "公用"} · ${av} · ${tpl}）`)}</option>`;
    }).join("");
  const specOpts = `<option value="">自动选择兼容规格（按最贴近卡数）</option>` + specs.map(sp => {
    const nm = sp.specificationName || sp.specificationId;
    const q = sp.queueNum != null ? ` · 排队 ${sp.queueNum}` : "";
    return `<option value="${esc(sp.specificationId)}"${W.target_spec === sp.specificationId ? " selected" : ""}>${esc(`${nm}（空 ${sp.quantityAvailable ?? "—"}/${sp.specificationAmount ?? "—"}${q}）`)}</option>`;
  }).join("");

  let modeFields = "";
  if (isMig) {
    const srcInfo = src
      ? `<div class="sm mut grab-src-meta">持有人 <b>${esc(src.holder)}</b> · 当前池 ${esc(src.pool || "—")} · 沿用 ${esc(src.gpus || 1)} 卡 · 状态 ${fBadge(src)}</div>`
      : `<div class="sm mut">当前没有可迁移的源服务器（借用中、已升格常驻、共有池成员及已有活跃任务的服务器不支持重复挂起）</div>`;
    modeFields = `<div class="grab-fld">
        <label for="gw-sid">源服务器</label>
        <select id="gw-sid" class="fld-in wide" data-gw="sid">${srcOpts || `<option value="">暂无可选源机</option>`}</select>
        ${srcInfo}
      </div>`;
  } else {
    const holderOpts = ppl.map(n => `<option value="${esc(n)}"${W.holder === n ? " selected" : ""}>${esc(n)}</option>`).join("");
    const ch = gpuChoices(spAmt);
    const gpuChips = ch.map(n => `<button type="button" class="wq${Number(W.gpus) === n ? " on" : ""}" data-grab="wiz-gpu" data-val="${n}">${n} 卡</button>`).join("");
    modeFields = `<div class="ao-grid">
        <label for="gw-holder">持有人<select id="gw-holder" class="fld-in" data-gw="holder">${holderOpts || `<option value="">暂无人员</option>`}</select></label>
        <label for="gw-gpus">GPU 卡数<input id="gw-gpus" class="fld-in ao-in" type="number" inputmode="numeric" min="1" max="${spAmt || 64}" step="1" data-gw="gpus" value="${esc(W.gpus ?? 1)}"></label>
      </div>
      <div class="wqs" style="margin-top:4px">${gpuChips}</div>`;
  }

  const waitChips = [[24, "24 小时"], [48, "48 小时"], [72, "72 小时"], [168, "7 天"]].map(([h, lbl]) =>
    `<button type="button" class="wq${!W.infinite && Number(W.wait_h) === h ? " on" : ""}" data-grab="wiz-wait" data-val="${h}">${lbl}</button>`
  ).join("") + `<button type="button" class="wq${W.infinite ? " on" : ""}" data-grab="wiz-wait" data-val="inf">无限守候</button>`;

  const forceBox = isMig ? `<div class="rk-need" style="margin-top:10px">
    <div class="sm"><b>先开后停策略：</b>新机确认运行、SSH、登记与必需服务全部就绪后才会停止旧机。本策略保障资源连续，但不会无损迁移运行中的实验进程。</div>
    <label class="pop-ck" style="margin-top:6px"><input type="checkbox" id="gw-force" data-gw="force_ack"${W.force_ack ? " checked" : ""}> 允许强停这台机上正在跑的实验（已沟通 / 自用）</label>
    <div class="sm mut" style="margin-top:4px">默认关闭：未勾选时仅在源机空闲、仅保活或已停机时切换；勾选授权仅绑定本任务及当前源作业生命周期。</div>
  </div>` : "";

  let pvHtml = "";
  if (W.pvBusy) {
    pvHtml = `<div class="sm mut" style="margin-top:8px">正在本地预览配额、模板与风险…</div>`;
  } else if (!LIVE || W.pvOffline) {
    pvHtml = `<div class="sm mut" style="margin-top:8px">离线预览模式跳过实时预检（生产看板将实时核对模板与净配额）</div>`;
  } else if (W.pvErr) {
    pvHtml = `<div class="rn-err" style="margin-top:8px">${esc(W.pvErr)}</div>`;
  } else if (W.pv) {
    const pv = W.pv, q = pv.quota || {};
    const tplTxt = GRAB_TPL_LABEL[pv.template_source] || pv.template_source || "—";
    const risks = (pv.risks || []).map(r => `<li>${esc(r)}</li>`).join("");
    pvHtml = `<div class="wz-ok${!q.ok || !pv.template_ok ? " warn" : ""}" style="margin-top:8px">
      <span class="i ${q.ok && pv.template_ok ? "ok" : "err"}">${q.ok && pv.template_ok ? "✓" : "!"}</span>
      <span>模板：<b>${esc(tplTxt)}</b>${pv.template_error ? `（${esc(pv.template_error)}）` : ""} · 配额：${esc(q.note || "—")}
        ${risks ? `<ul class="grab-risks">${risks}</ul>` : ""}</span></div>`;
  }

  const why = grabWizValidate();
  return `<section class="ao-sec grab-wiz" id="grab-wizard">
    <div class="ao-sec-hd">
      <b>新建自动抢卡任务</b>
      <div class="seg" role="group" aria-label="抢卡模式">
        <button type="button" class="btn mini-btn${isMig ? " pri" : ""}" data-grab="wiz-mode" data-mode="migrate">跨池迁移</button>
        <button type="button" class="btn mini-btn${!isMig ? " pri" : ""}" data-grab="wiz-mode" data-mode="open">空位补开</button>
      </div>
    </div>
    ${modeFields}
    <div class="ao-grid" style="margin-top:8px">
      <label for="gw-pool">目标资源池<select id="gw-pool" class="fld-in" data-gw="target_pool">${poolOpts || `<option value="">暂无可选目标池</option>`}</select></label>
      <label for="gw-spec">目标规格（可选）<select id="gw-spec" class="fld-in" data-gw="target_spec">${specOpts}</select></label>
    </div>
    <div class="ao-grid" style="margin-top:8px">
      <label for="gw-wait">守候时长（小时）<input id="gw-wait" class="fld-in ao-in" type="number" inputmode="numeric" min="1" max="720" step="1" data-gw="wait_h" value="${esc(W.wait_h ?? 48)}"${W.infinite ? " disabled" : ""}></label>
      <label for="gw-prio" ${tip("数值越小越先抢，0 为最高优先级，默认 50")}>优先级（0–99，0 最高）<input id="gw-prio" class="fld-in ao-in" type="number" inputmode="numeric" min="0" max="99" step="1" data-gw="priority" value="${esc(W.priority === 0 ? "0" : (W.priority ?? 50))}"></label>
    </div>
    <div class="wqs" style="margin-top:6px">${waitChips}</div>
    ${forceBox}
    ${pvHtml}
    ${W.err ? `<div class="rn-err" role="alert" style="margin-top:8px">${esc(W.err)}</div>` : ""}
    <div class="rn" style="margin-top:10px">
      <button type="button" class="btn pri" data-grab="wiz-submit" ${why || W.busy ? "disabled" : ""}>${W.busy ? "提交中…" : "开始守候"}</button>
      <button type="button" class="btn" data-grab="wiz-cancel" ${W.busy ? "disabled" : ""}>取消</button>
      ${why ? `<span class="sm" style="color:var(--warn)">${esc(why)}</span>` : ""}
    </div>
  </section>`;
}

function grabResolveConfirmText(task, opt) {
  const act = opt.action;
  if (act === "retry_stop_old") {
    return `<b>${esc(opt.label)}？</b><div class="rn-note">将重新连接平台与源机 <code>${esc(task.sid || "—")}</code>，再次核对旧作业身份、运行状态与强停授权后停止旧机并清理旧登记。</div>`;
  }
  if (act === "retire_old") {
    return `<b>${esc(opt.label)}？</b><div class="rn-note">旧作业已确认停止，将从主机清单移除旧登记 <code>${esc(task.sid || "—")}</code> 并闭环任务。</div>`;
  }
  if (act === "reset_waiting") {
    return `<b>${esc(opt.label)}？</b><div class="rn-note">已核对确认平台无新作业创建，将清除旧尝试记录并重新放回守候队列。</div>`;
  }
  return `<b>${esc(opt.label)}？</b><div class="rn-note">确认你已人工核对（例如决定保留双机或已在平台手工处理完毕）并关闭任务 <code>${esc(task.id)}</code>？</div>`;
}

function grabTaskCard(t, {isAttention = false, isHistory = false} = {}) {
  const ops = canOps();
  const stInfo = GRAB_STATUS[t.status] || {label: t.status || "未知", cls: "b-mute"};
  const prio = grabPrio(t);
  const modeTxt = t.mode === "migrate" ? "跨池迁移" : "空位补开";
  const specTxt = t.target_spec ? ` · ${specName(t.target_pool, t.target_spec)}` : "";
  const routeTxt = t.mode === "migrate"
    ? `<b>${esc(t.sid || "—")}</b>（${esc(t.source_pool || "—")}） → <b>${esc(t.target_pool || "—")}</b>${esc(specTxt)}`
    : `<b>${esc(t.holder || "—")}</b> → <b>${esc(t.target_pool || "—")}</b>${esc(specTxt)}`;
  const expTxt = t.expires_at ? `守候至 ${tsNear(t.expires_at)}` : "无限守候";
  const att = t.attempt && typeof t.attempt === "object" ? t.attempt : null;
  const forceBadge = t.force_ack
    ? `<span class="badge b-warn" ${tip(`已授权强停在跑实验${t.force_ack_by ? "（" + t.force_ack_by + " 授权）" : ""}${safeTs(t.force_ack_at) ? " · " + safeTs(t.force_ack_at) : ""}`)}>允许强停实验</span>`
    : "";

  let evidenceHtml = "";
  if (t.status === "cleanup_failed") {
    evidenceHtml = `<div class="rn-err" style="margin-top:6px">
      <b>双机并存待善后：</b>新机 <code>${esc(att?.new_sid || att?.new_job_id || "—")}</code> 已运行，旧机 <code>${esc(t.sid || "—")}</code>（作业 ${esc(t.source_job_id || "—")}）仍未完成停止或退役。本任务已停止自动申请，请先核对或选择善后方式。
      ${t.last_err ? `<div class="sm" style="margin-top:4px">原因：${esc(t.last_err)}</div>` : ""}
    </div>`;
  } else if (t.status === "needs_reconcile") {
    const recLine = att?.reconcile_at
      ? `<div class="sm mut" style="margin-top:4px">上次核对（${ts(att.reconcile_at)}）：新作业 ${esc(att.reconcile_new_state || "未知")}${att.reconcile_old_state ? ` · 旧作业 ${esc(att.reconcile_old_state)}` : ""}</div>`
      : "";
    evidenceHtml = `<div class="rn-err" style="margin-top:6px">
      <b>结果未知已硬熔断（绝不自动重提）：</b>请先点「核对恢复」执行只读查询，核实平台真实作业状态后再决定善后。
      ${att?.new_job_id ? `<div class="sm">已记录新作业 ID：<code>${esc(att.new_job_id)}</code></div>` : ""}
      ${t.last_err ? `<div class="sm" style="margin-top:4px">错误：${esc(t.last_err)}</div>` : ""}${recLine}
    </div>`;
  } else if (t.status === "tripped") {
    evidenceHtml = `<div class="rn-err" style="margin-top:6px">
      <b>连续 ${esc(t.err_count || 3)} 次非满卡错误已熔断：</b>${esc(t.last_err || t.last_note || "请排查后恢复守候")}
    </div>`;
  }

  let actsHtml = "";
  const actions = Array.isArray(t.actions) ? t.actions : [];
  if (ops && !isHistory) {
    const btns = [];
    if (actions.includes("reconcile")) {
      btns.push(`<button type="button" class="btn pri mini-btn" data-grab="reconcile" data-id="${esc(t.id)}" data-rev="${esc(t.rev)}" ${GRAB.busy || fops().op?.active ? "disabled" : ""} ${tip("仅向平台发只读查询核对新旧作业状态，绝不重复提交新作业")}>${icon("search")}核对恢复</button>`);
    }
    if (actions.includes("resolve")) {
      for (const opt of t.resolve_options || []) {
        const popKey = `${t.id}:${opt.action}`, open = popIs("grab-resolve", popKey);
        const isDanger = opt.action === "retry_stop_old";
        const btn = `<button type="button" class="btn mini-btn${isDanger ? " danger" : ""}" data-grab="resolve-pop" data-id="${esc(t.id)}" data-action="${esc(opt.action)}" data-rev="${esc(t.rev)}" ${GRAB.busy || fops().op?.active ? "disabled" : ""}>${esc(opt.label)}</button>`;
        const err = open && POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "";
        const go = `<button type="button" class="btn pri${isDanger ? " dz" : ""}" data-grab="resolve" data-id="${esc(t.id)}" data-action="${esc(opt.action)}" data-rev="${esc(t.rev)}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "执行中…" : "确认执行"}</button>`;
        btns.push(popConfirm(btn, open, open ? grabResolveConfirmText(t, opt) + err : "", open ? go : "", false));
      }
    }
    if (actions.includes("priority")) {
      btns.push(`<button type="button" class="btn mini-btn" data-grab="prio-open" data-id="${esc(t.id)}" ${GRAB.busy ? "disabled" : ""}>调优先级</button>`);
    }
    if (actions.includes("pause")) {
      btns.push(`<button type="button" class="btn mini-btn" data-grab="pause" data-id="${esc(t.id)}" data-rev="${esc(t.rev)}" ${GRAB.busy ? "disabled" : ""}>${icon("pause")}暂停</button>`);
    }
    if (actions.includes("resume")) {
      btns.push(`<button type="button" class="btn pri mini-btn" data-grab="resume" data-id="${esc(t.id)}" data-rev="${esc(t.rev)}" ${GRAB.busy ? "disabled" : ""}>${icon("play")}${t.status === "tripped" ? "恢复守候" : "恢复"}</button>`);
    }
    if (actions.includes("cancel")) {
      const open = popIs("grab-cancel", t.id);
      const btn = `<button type="button" class="btn mini-btn danger" data-grab="cancel-pop" data-id="${esc(t.id)}" data-rev="${esc(t.rev)}" ${GRAB.busy ? "disabled" : ""}>取消</button>`;
      const body = `<b>取消抢卡任务 ${esc(t.id)}？</b><div class="rn-note">取消后移出守候队列，不影响原服务器运行。</div>${open && POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`;
      const go = `<button type="button" class="btn pri dz" data-grab="cancel" data-id="${esc(t.id)}" data-rev="${esc(t.rev)}" ${POP?.busy ? "disabled" : ""}>${POP?.busy ? "取消中…" : "确认取消"}</button>`;
      btns.push(popConfirm(btn, open, open ? body : "", open ? go : "", false));
    }
    if (btns.length) actsHtml = `<div class="rn grab-acts">${btns.join("")}</div>`;
  }

  let prioBox = "";
  if (ops && GRAB.prioEdit?.id === t.id) {
    const pe = GRAB.prioEdit;
    prioBox = `<div class="grab-prio-box">
      <label class="sm" for="grab-prio-in">优先级（0 最高 – 99）</label>
      <input id="grab-prio-in" class="fld-in ao-in" type="number" inputmode="numeric" min="0" max="99" step="1" value="${esc(pe.val)}"${pe.busy ? " disabled" : ""}>
      <button type="button" class="btn pri mini-btn" data-grab="prio-save" ${pe.busy ? "disabled" : ""}>${pe.busy ? "保存中…" : "保存"}</button>
      <button type="button" class="btn mini-btn" data-grab="prio-cancel" ${pe.busy ? "disabled" : ""}>取消</button>
      ${pe.err ? `<div class="rn-err" style="flex-basis:100%">${esc(pe.err)}</div>` : ""}
    </div>`;
  }

  const newSrvLink = isHistory && t.status === "done" && att?.new_sid && srvById(att.new_sid)
    ? ` · <a href="${esc(DH.srv(att.new_sid))}" data-drw="${esc(DH.srv(att.new_sid))}">查看新机 ${esc(att.new_sid)}</a>`
    : "";
  const timeMeta = isHistory
    ? (safeTs(t.done_at || t.updated_at) ? `${safeTs(t.done_at || t.updated_at)} 结束` : "")
    : `${expTxt}${t.next_retry_at && t.next_retry_at > (D.generated || 0) ? ` · 退避至 ${tsHM(t.next_retry_at)}` : ""}`;

  return `<div class="grab-card${isAttention ? " att" : ""}${isHistory ? " hist" : ""}" data-grab-id="${esc(t.id)}">
    <div class="grab-hd">
      <div class="grab-hd-l">
        <span class="chip">${modeTxt}</span>
        <span class="chip grab-prio" ${tip("数值越小优先级越高，0 为最高")}>P${prio}</span>
        <span class="badge ${stInfo.cls}">${esc(stInfo.label)}</span>
        ${forceBadge}
      </div>
      <span class="sm mut nw"><code>${esc(t.id)}</code></span>
    </div>
    <div class="grab-route">${routeTxt} <span class="sm mut">· ${esc(t.gpus || 1)} 卡 · ${esc(t.holder || "—")}</span></div>
    <div class="sm mut grab-meta">${esc(timeMeta)}${t.last_note ? ` · ${esc(t.last_note)}` : ""}${newSrvLink}</div>
    ${evidenceHtml}${prioBox}${actsHtml}
  </div>`;
}

function grabDrawer(sub = "") {
  const F = D.fleet;
  if (!F || F.error || (LIVE && ME && !ME.admin)) return "";
  if (LIVE && !GRAB.at && !GRAB.loading && Date.now() >= (GRAB.retryAfter || 0)) setTimeout(() => grabLoad(false));
  if (sub && GRAB.routeInit !== sub) {
    GRAB.routeInit = sub;
    if (canOps()) {
      if (sub === "new") grabInitWizard({mode: "migrate"});
      else if (sub.startsWith("srv:")) {
        const sid = sub.slice(4);
        if (!grabTaskForSrv(sid)) grabInitWizard({mode: "migrate", sid});
      } else if (sub.startsWith("pool:")) {
        grabInitWizard({mode: "open", target_pool: sub.slice(5)});
      }
    }
  }
  const v = grabView() || {summary: {waiting: 0, running: 0, paused: 0, attention: 0}, settings: grabCurSettings(), tasks: [], history: []};
  const allActive = grabSortTasks(v.tasks || []);
  const attList = allActive.filter(t => GRAB_ATT_SET.has(t.status));
  const queueList = allActive.filter(t => !GRAB_ATT_SET.has(t.status) && !GRAB_TERM_SET.has(t.status));
  const histList = v.history || [];
  const op = fops().op;
  const opHtml = op?.steps && GRAB_OP_KINDS.has(op.kind) ? `<div class="card" id="fpanel">${opProgress(op)}</div>` : "";
  const headRight = canOps()
    ? `<button type="button" class="btn pri mini-btn" data-grab="wiz-open">${GWIZ?.open ? "收起向导" : "+ 新建抢卡"}</button>`
    : "";
  const attHtml = attList.length
    ? `<section class="ao-sec grab-att-sec" id="grab-attention"><div class="ao-sec-hd"><b>需人工核对 / 善后（${attList.length}）</b><span class="sm mut">未确认前不会重复提交或自动停旧</span></div><div class="grab-list">${attList.map(t => grabTaskCard(t, {isAttention: true})).join("")}</div></section>`
    : "";
  const queueHtml = `<section class="ao-sec" id="grab-active">
    <div class="ao-sec-hd"><b>活跃队列（${queueList.length}）</b><span class="sm mut">按优先级数值升序串行（P0 最高），单次只切换 1 项</span></div>
    ${queueList.length
      ? `<div class="grab-list">${queueList.map(t => grabTaskCard(t)).join("")}</div>`
      : `<div class="sm mut" style="padding:8px 0">当前没有守候或执行中的抢卡任务。${canOps() ? "点右上角「+ 新建抢卡」，或从服务器详情 / 目标池分组快捷创建。" : ""}</div>`}
  </section>`;
  const histHtml = histList.length
    ? `<section class="ao-sec" id="grab-history"><details class="dfold" data-grabhist${GRAB.histOpen ? " open" : ""}><summary class="sm"><b>最近已完成 / 取消 / 到期记录（${histList.length} 条）</b></summary><div class="grab-list" style="margin-top:8px">${histList.map(t => grabTaskCard(t, {isHistory: true})).join("")}</div></details></section>`
    : "";

  setTimeout(grabClockSync, 0);
  return dHead(`<span class="fav">${icon("zap")}</span>`, "自动抢卡", "目标池满卡守候 · 跨池先开后停 · 空位补开", headRight, helpTip("scm_grab"))
    + `<div class="db ao-body" id="fleet-grab-drawer">
      ${v.corrupt_error ? `<div class="rn-err" role="alert">${esc(v.corrupt_error)}</div>` : ""}
      ${GRAB.err ? `<div class="rn-err" role="alert">${esc(GRAB.err)}</div>` : ""}
      ${GRAB.msg ? `<div class="rn-state" role="status">${esc(GRAB.msg)}</div>` : ""}
      ${opHtml}
      ${grabWizardHtml()}
      ${attHtml}
      ${grabSettingsHtml(v)}
      ${queueHtml}
      ${histHtml}
    </div>`;
}
