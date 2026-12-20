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
  tripped:         {label: "出错已暂停",       cls: "b-bad",  cat: "attention"},
  done:            {label: "已完成",           cls: "b-ok",   cat: "history"},
  cancelled:       {label: "已取消",           cls: "b-mute", cat: "history"},
  expired:         {label: "守候到期",         cls: "b-mute", cat: "history"},
};
const GRAB_EXEC_SET = new Set(["running", "submitting", "handoff", "retiring"]);
const GRAB_EDITABLE_SET = new Set(["waiting", "paused", "tripped"]);
const GRAB_ATT_SET = new Set(["needs_reconcile", "cleanup_failed", "tripped"]);
const GRAB_TERM_SET = new Set(["done", "cancelled", "expired"]);
const GRAB_OP_KINDS = new Set(["grab", "grab_reconcile", "grab_resolve"]);
const GRAB_MAX_TARGETS = 5;
const GRAB_DEFAULT_INTERVAL_S = 60;
const GRAB_MIN_WAIT_H = 1;
const GRAB_MAX_WAIT_H = 720;
const GRAB_MIN_PRIO = 0;
const GRAB_MAX_PRIO = 9999;
const GRAB_TPL_LABEL = {
  target_pool: "目标池已有模板",
  source_clone: "源机克隆重建",
  get source_job() { return t("common.grab_tpl_source_job"); },
  holder_clone: "持有人历史克隆重建",
  source_rebuild: "源机克隆重建",
  holder_rebuild: "持有人历史克隆重建",
  missing: "缺少模板",
  missing_pool_id: "缺少池 ID",
  multi_role: "多角色模板（暂不支持）",
};

const GRAB_FAIL_BACKOFF_MS = 15000;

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

// 统一生成多档位目标池路线文案、命中标注与 tooltip（队列、卡片、详情与历史共用唯一实现）
function grabRouteSummary(t, {compact = false, includeSpec = false} = {}) {
  const targets = grabTaskTargets(t);
  const mt = t?.matched_target && t.matched_target.pool ? t.matched_target : null;
  const fullSeq = targets.map((item, i) => `#${i + 1} ${item.pool}`).join(" → ");
  if (mt) {
    const tier = Number(mt.tier) || Math.max(1, targets.findIndex(x => x.pool === mt.pool) + 1);
    const sp = includeSpec && mt.spec ? ` · ${specName(mt.pool, mt.spec)}` : "";
    const multi = targets.length > 1;
    const text = multi ? `命中 #${tier} · ${mt.pool}${sp}` : `${mt.pool}${sp}`;
    const html = multi
      ? `<span class="badge b-ok grab-hit-tag">命中 #${tier}</span> <b>${esc(mt.pool)}</b>${esc(sp)}`
      : `<b>${esc(mt.pool)}</b>${esc(sp)}`;
    const tipText = multi ? `已命中第 ${tier} 档 ${mt.pool}（配置顺序：${fullSeq}）` : `目标池：${mt.pool}`;
    return {text, html, tipText, matched: true, targets};
  }
  if (!targets.length) return {text: "—", html: "—", tipText: "", matched: false, targets};
  if (targets.length === 1) {
    const one = targets[0];
    const sp = includeSpec && one.spec ? ` · ${specName(one.pool, one.spec)}` : "";
    return {
      text: `${one.pool}${sp}`,
      html: `<b>${esc(one.pool)}</b>${esc(sp)}`,
      tipText: `目标池：${one.pool}`,
      matched: false,
      targets,
    };
  }
  if (compact) {
    const text = `${targets[0].pool} 等${targets.length}池`;
    return {text, html: esc(text), tipText: `目标池优先级：${fullSeq}`, matched: false, targets};
  }
  const text = targets.map(item => item.pool + (includeSpec && item.spec ? `（${specName(item.pool, item.spec)}）` : "")).join(" → ");
  const html = targets.map((item, i) => {
    const sp = includeSpec && item.spec ? `<span class="sm mut">（${esc(specName(item.pool, item.spec))}）</span>` : "";
    return `${i === 0 ? `<b>${esc(item.pool)}</b>` : esc(item.pool)}${sp}`;
  }).join(`<span class="mut"> → </span>`);
  return {text, html, tipText: `目标池优先级：${fullSeq}`, matched: false, targets};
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

const grabTaskForSrv = sid => (sid ? ownProp(grabSummary().by_sid, sid) || null : null);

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
    const name = String(p || "").trim();
    if (!name) continue;
    const info = fops().pools?.[name] || {};
    out.set(name, {
      private: !!priv,
      avail_gpus: info.avail_gpus ?? null,
      exhausted: !!info.exhausted,
      specs: info.specs || [],
      has_template: !!info.ref,
    });
  }
  for (const [p, info] of Object.entries(v?.pools || {})) {
    const name = String(p || "").trim();
    if (!name) continue;
    const prev = out.get(name) || {};
    out.set(name, {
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
const grabFollow = grabFollowClock();

function grabClockSync() {
  const open = DKEY?.startsWith("grab:") && LIVE && (grabView()?.summary?.waiting || 0) > 0;
  if (!open || grabCountdownSec() !== 0 || GRAB.retryAfter) grabFollow();
  if (open && !GRAB_CLOCK) {
    GRAB_CLOCK = setInterval(() => {
      const el = document.querySelector("[data-grab-cd]");
      if (!el || !LIVE || !DKEY?.startsWith("grab:") || grabCountdownSec() == null) { grabClockStop(); return; }
      el.textContent = "下次巡检：" + grabCountdownText();
      const due = ME?.admin && grabCountdownSec() === 0 && Date.now() >= GRAB.retryAfter;
      if (grabFollow(due, GRAB.loading)) return grabLoad(true, true);
    }, 1000);
  } else if (!open && GRAB_CLOCK) {
    grabClockStop();
  }
}

function grabClockStop() {
  grabFollow();
  if (GRAB_CLOCK) { clearInterval(GRAB_CLOCK); GRAB_CLOCK = null; }
}

function grabApplyView(data, follow = false) {
  if (!data || typeof data !== "object") return;
  GRAB.data = data;
  GRAB.at = Date.now();
  GRAB.retryAfter = 0;
  if (typeof data.server_time === "number" && Number.isFinite(data.server_time)) {
    GRAB.offset = data.server_time - Date.now() / 1000;
  }
  // 到期补读不改向导草稿，也不连带触发预览。
  if (!follow && GWIZ?.open) {
    if (!GWIZ.waitTouched) {
      const defH = grabCurSettings().default_wait_h;
      GWIZ.wait_h = defH === 0 ? 48 : defH;
      GWIZ.infinite = defH === 0;
    }
    let filled = false;
    if (Array.isArray(GWIZ.targets)) {
      for (let i = 0; i < GWIZ.targets.length; i++) {
        if (!String(GWIZ.targets[i]?.pool || "").trim()) {
          const avail = grabAvailablePools(GWIZ, i);
          if (avail.length) {
            GWIZ.targets[i] = {pool: avail[0][0], spec: ""};
            filled = true;
          }
        }
      }
      grabWizSyncLegacy(GWIZ);
    }
    if (filled && LIVE && canOps()) grabRunPreview();
  }
  grabSyncEditWithView(data);
}

// 唯一编辑器状态同步函数（轮询回包、提交完成与冲突刷新共用，防反弹且及时收敛失效状态）
function grabSyncEditWithView(data = grabView()) {
  const E = GRAB.edit;
  if (!E || E.busy) return;
  const tasks = Array.isArray(data?.tasks) ? data.tasks : [];
  const cur = tasks.find(x => x.id === E.id);
  if (!cur || !GRAB_EDITABLE_SET.has(cur.status)) {
    const tid = E.id;
    const stLbl = cur ? (GRAB_STATUS[cur.status]?.label || cur.status) : "已结束或已取消";
    GRAB.edit = null;
    GRAB.msg = `任务 ${tid} 已变为「${stLbl}」，已退出编辑`;
    return;
  }
  const srvSrev = data?.settings_rev;
  const taskStale = cur.rev != null && E.rev != null && Number(cur.rev) !== Number(E.rev);
  const pollStale = E.pollChanged && srvSrev != null && E.settings_rev != null && Number(srvSrev) !== Number(E.settings_rev);
  E.stale = !!(taskStale || pollStale);
}

async function grabLoad(force = false, follow = false) {
  if (!LIVE || !ME?.admin) return;
  if (GRAB.loading) {
    if (force) GRAB.pendingReload = true;
    return;
  }
  const nowMs = Date.now();
  if (!force && ((GRAB.retryAfter && nowMs < GRAB.retryAfter) || (GRAB.at && nowMs - GRAB.at < 25000))) return;
  const deadline = grabReadDeadline();
  GRAB.loading = true;
  GRAB.pendingReload = false;
  let changed = false;
  try {
    const res = await etagFetch("fleet/grab.json", "fleet/grab.json", {retry: !follow, signal: deadline.signal});
    if (!res.notModified && res.body) {
      grabApplyView(res.body, follow);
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
  } finally {
    deadline.clear();
    GRAB.loading = false;
  }
  if (changed) render(false);
  grabClockSync();
  if (GRAB.pendingReload) grabLoad(true);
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
  GRAB.pendingReload = false;
  grabClockStop();
  GRAB.routeInit = null;
  if (!GRAB.edit?.busy) GRAB.edit = null;
  GRAB.err = null;
  GRAB.msg = null;
  if (!GRAB.cfgBusy) { GRAB.cfgOpen = false; GRAB.cfgDraft = null; GRAB.cfgErr = null; GRAB.cfgMsg = null; }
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
  const rt = grabRouteSummary(gt, {compact: true});
  const target = rt.text && rt.text !== "—" ? ` → ${rt.text}` : "";
  const routeTip = rt.tipText ? ` · ${rt.tipText}` : "";
  const chip = (cls, hint, label) => `<button type="button" class="badge ${cls} grab-chip" data-drw="${DH.grab()}" ${tip(hint)}><span class="grab-chip-txt">${esc(label)}</span></button>`;
  if (st === "cleanup_failed") {
    return chip("b-bad", `跨池抢卡新旧双机并存，需人工善后${routeTip}；点击打开自动抢卡抽屉`, "抢卡待善后");
  }
  if (st === "needs_reconcile") {
    return chip("b-bad", `抢卡提交或交接结果未明，需先只读核对${routeTip}；点击打开自动抢卡抽屉`, "抢卡待核对");
  }
  if (st === "tripped") {
    return chip("b-bad", `抢卡连续出错已自动暂停${routeTip}；点击查看原因并恢复`, "抢卡已暂停");
  }
  if (GRAB_EXEC_SET.has(st)) {
    const execTxt = rt.matched ? ` · ${rt.text}` : target;
    return chip("b-warn", `正在执行跨池抢卡（${GRAB_STATUS[st]?.label || st}${routeTip}）；点击查看进度`, `抢卡执行中${execTxt}`);
  }
  if (st === "waiting") {
    const up = !!gt.parent_task_id;
    const lbl = up ? `阶梯升级中${target}` : `抢卡守候中${target}`;
    const hint = up
      ? `由任务 ${gt.parent_task_id} 命中次优档后自动续挂，继续守候更优档位（任务 ${gt.id}${routeTip}）；点击打开自动抢卡抽屉`
      : `正在守候目标池空位（任务 ${gt.id}${routeTip}）；点击打开自动抢卡抽屉`;
    return chip("b-ok", hint, lbl);
  }
  return chip("b-mute", `跨池抢卡已暂停（任务 ${gt.id}${routeTip}）；点击打开自动抢卡抽屉`, `抢卡已暂停${target}`);
}

/* ---------- 巡检设置校验与保存（POST /fleet/grab/settings） ---------- */

function grabCurSettings() {
  const s = grabView()?.settings || {};
  const dw = Object.prototype.hasOwnProperty.call(s, "default_wait_h")
    ? (s.default_wait_h == null ? 0 : Number(s.default_wait_h))
    : 48;
  return {
    interval_s: grabIntervalNormSec(s, GRAB_DEFAULT_INTERVAL_S),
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

/* ---------- 前后端对齐的唯一数值范围校验（设置条、创建向导与卡片编辑共用） ---------- */

function grabParseIntInRange(raw, label, lo, hi) {
  const s = String(raw ?? "").trim();
  if (!/^\d+$/.test(s)) return {val: null, err: `${label}须为 ${lo}–${hi} 的整数`};
  const n = Number(s);
  if (n < lo || n > hi) return {val: null, err: `${label}须在 ${lo}–${hi} 之间`};
  return {val: n, err: ""};
}

function grabCheckPriority(raw) {
  const s = String(raw ?? "").trim();
  if (s === "") return {val: 50, err: ""};
  const r = grabParseIntInRange(s, "优先级", GRAB_MIN_PRIO, GRAB_MAX_PRIO);
  return r.err ? {val: null, err: `优先级须为 ${GRAB_MIN_PRIO}–${GRAB_MAX_PRIO} 的整数（0 为最高）`} : r;
}

function grabCheckWaitHours(raw, infinite) {
  if (infinite) return {val: 0, err: ""};
  const r = grabParseIntInRange(raw, "守候时长", GRAB_MIN_WAIT_H, GRAB_MAX_WAIT_H);
  return r.err ? {val: null, err: `守候时长须为 ${GRAB_MIN_WAIT_H}–${GRAB_MAX_WAIT_H} 小时，或开启无限守候`} : r;
}

function grabCheckPollSec(raw) {
  const sec = grabIntervalParseSec(raw);
  if (!Number.isFinite(sec)) {
    return {sec: null, bad: ["interval_s"], errs: [`巡检间隔须为 ${GRAB_INTERVAL_MIN_S}–${GRAB_INTERVAL_MAX_S} 的整数秒（15 秒 – 60 分钟）`]};
  }
  return {sec, bad: [], errs: []};
}

function grabCheckCfg() {
  const cur = grabCurSettings(), dr = grabCfgDraft();
  const {sec, bad, errs} = grabCheckPollSec(dr.interval_s);
  const dwRaw = String(dr.default_wait_h ?? "").trim();
  let dw = null;
  if (dwRaw === "" || dwRaw === "0") {
    dw = 0;
  } else {
    const rDw = grabParseIntInRange(dwRaw, "默认守候时长", GRAB_MIN_WAIT_H, GRAB_MAX_WAIT_H);
    if (rDw.err) { bad.push("default_wait_h"); errs.push(rDw.err); }
    else dw = rDw.val;
  }
  const curDw = cur.default_wait_h == null ? 0 : Number(cur.default_wait_h);
  const changed = sec !== Number(cur.interval_s) || dw !== curDw;
  const v = grabView();
  return {
    bad, errs,
    body: !bad.length && changed ? {
      interval_s: sec, default_wait_h: dw,
      rev: v?.rev,
      ...(v?.settings_rev != null ? {settings_rev: v.settings_rev} : {}),
    } : null,
  };
}

function grabSyncCfgUi() {
  const {bad, errs, body} = grabCheckCfg();
  const hint = document.querySelector("[data-grab-cfghint]");
  if (hint) { hint.textContent = errs.join("；"); hint.hidden = !errs.length; }
  document.querySelector('[data-grab="cfg-save"]')?.toggleAttribute("disabled", !body || GRAB.cfgBusy || !canOps());
  document.querySelector('[data-grab="cfg-reset"]')?.toggleAttribute("disabled", !GRAB.cfgDraft || GRAB.cfgBusy || !canOps());
  for (const k of ["interval_s", "default_wait_h"]) {
    document.getElementById("grab-cfg-" + k)?.setAttribute("aria-invalid", String(bad.includes(k)));
  }
  const sec = grabIntervalParseSec(grabCfgDraft().interval_s);
  if (Number.isFinite(sec)) {
    syncAxisSingle(document.querySelector?.('[data-ax="fleet-grab"]'), sec);
  }
}

function grabApplyCfgAxis(sec) {
  grabEnsureCfgDraft();
  GRAB.cfgDraft.interval_s = String(sec);
  GRAB.cfgErr = null;
  const inEl = /** @type {HTMLInputElement | null} */ (document.getElementById("grab-cfg-interval_s"));
  if (inEl && inEl.value !== String(sec)) inEl.value = String(sec);
  grabSyncCfgUi();
}

function grabApplyEditAxis(sec) {
  const E = GRAB.edit;
  if (!E || E.busy) return;
  E.interval_s = String(sec);
  const cur = grabCurSettings();
  E.pollChanged = String(sec) !== String(cur.interval_s);
  E.advOpen = true;
  E.err = null;
  const inEl = /** @type {HTMLInputElement | null} */ (document.getElementById("ge-interval"));
  if (inEl && inEl.value !== String(sec)) inEl.value = String(sec);
  grabSyncEditUi();
}

bindAxisSlider("fleet-grab", {
  read() {
    if (!canOps() || GRAB.cfgBusy) return null;
    const dr = grabCfgDraft();
    const cur = grabCurSettings();
    const sec = grabIntervalParseSec(dr.interval_s);
    return {
      mode: "single",
      stops: GRAB_INTERVAL_STOPS,
      val: Number.isFinite(sec) ? sec : cur.interval_s,
      snap: grabIntervalSnapSec,
      step: grabIntervalStepSec,
      disabled: !canOps() || GRAB.cfgBusy,
      formatVal: axisFmtSec,
    };
  },
  preview(_root, ch) { grabApplyCfgAxis(ch.val); },
  commit(_root, ch) { grabApplyCfgAxis(ch.val); },
});

bindAxisSlider("fleet-grab-edit", {
  read() {
    const E = GRAB.edit;
    if (!E || E.busy || !canOps()) return null;
    const cur = grabCurSettings();
    const sec = grabIntervalParseSec(E.interval_s);
    return {
      mode: "single",
      stops: GRAB_INTERVAL_STOPS,
      val: Number.isFinite(sec) ? sec : cur.interval_s,
      snap: grabIntervalSnapSec,
      step: grabIntervalStepSec,
      disabled: !canOps() || E.busy,
      formatVal: axisFmtSec,
    };
  },
  preview(_root, ch) { grabApplyEditAxis(ch.val); },
  commit(_root, ch) { grabApplyEditAxis(ch.val); },
});

/* ---------- 目标池候选、规格选项与多档位校验（创建向导与卡片编辑共用唯一实现） ---------- */

function grabAvailablePools(spec, excludeIdx = -1) {
  const isMig = spec.mode === "migrate";
  const srcPool = isMig ? ((spec.sid ? srvById(spec.sid)?.pool : "") || spec.source_pool || "") : "";
  const used = new Set();
  (spec.targets || []).forEach((item, i) => {
    if (i !== excludeIdx && item?.pool) used.add(item.pool);
  });
  return grabKnownPools().filter(([p]) => (!srcPool || p !== srcPool) && !used.has(p));
}

function grabPoolOptionsHtml(avail, selectedPool) {
  const hasSel = !selectedPool || avail.some(([p]) => p === selectedPool);
  const missOpt = !hasSel
    ? `<option value="${esc(selectedPool)}" selected>${esc(`${selectedPool}（当前列表未确认）`)}</option>`
    : "";
  return missOpt + avail.map(([p, info]) => {
    const av = info.exhausted ? "当前满卡（可守候）" : info.avail_gpus != null ? `空 ${info.avail_gpus} 卡` : "余量待查";
    const tpl = info.has_template ? "有模板" : "可重建";
    return `<option value="${esc(p)}"${selectedPool === p ? " selected" : ""}>${esc(`${p}（${info.private ? "专用" : "公用"} · ${av} · ${tpl}）`)}</option>`;
  }).join("");
}

function grabSpecOptionsHtml(specs, selectedSpec) {
  const list = specs || [];
  const hasSel = !selectedSpec || list.some(sp => sp.specificationId === selectedSpec);
  const missOpt = !hasSel
    ? `<option value="${esc(selectedSpec)}" selected>${esc(`${selectedSpec}（当前列表未确认）`)}</option>`
    : "";
  return `<option value="">自动选择兼容规格（按最贴近卡数）</option>` + missOpt + list.map(sp => {
    const nm = sp.specificationName || sp.specificationId;
    const q = sp.queueNum != null ? ` · 排队 ${sp.queueNum}` : "";
    return `<option value="${esc(sp.specificationId)}"${selectedSpec === sp.specificationId ? " selected" : ""}>${esc(`${nm}（空 ${sp.quantityAvailable ?? "—"}/${sp.specificationAmount ?? "—"}${q}）`)}</option>`;
  }).join("");
}

function grabValidateTargets(targets, {mode = "open", sid = "", source_pool = ""} = {}) {
  const list = targets || [];
  if (!list.length || !list[0]?.pool) return "请选择目标资源池";
  if (list.length > GRAB_MAX_TARGETS) return `目标资源池最多配置 ${GRAB_MAX_TARGETS} 档`;
  const seen = new Set();
  for (let i = 0; i < list.length; i++) {
    const p = String(list[i]?.pool || "").trim();
    if (!p) return `请选择第 ${i + 1} 档目标资源池`;
    if (seen.has(p)) return `目标资源池不能重复：${p}`;
    seen.add(p);
  }
  if (mode === "migrate") {
    const srcPool = (sid ? srvById(sid)?.pool : "") || source_pool || "";
    if (srcPool && list.some(t => t.pool === srcPool)) {
      return `${sid || "源机"} 当前就在 ${srcPool}，不能将源池放入目标列表（同池请用「换节点」）`;
    }
  }
  return "";
}

/* ---------- 创建向导：初始化、预览（/fleet/grab/preview）与提交（/fleet/grab/create） ---------- */

function grabWizSyncLegacy(W) {
  if (!W) return;
  if (!Array.isArray(W.targets) || !W.targets.length) W.targets = [{pool: W.target_pool || "", spec: W.target_spec || ""}];
  W.target_pool = W.targets[0]?.pool || "";
  W.target_spec = W.targets[0]?.spec || "";
}

function grabInitWizard(opts = {}) {
  const mode = opts.mode === "open" ? "open" : "migrate";
  const allSrvs = grabAllServers();
  const eligibleSrvs = allSrvs.filter(s => grabSourceEligibility(s).ok);
  let sid = opts.sid || "";
  if (mode === "migrate" && !sid && eligibleSrvs.length) sid = eligibleSrvs[0].id;
  const src = sid ? srvById(sid) : null;
  const pools = grabKnownPools();
  const rawTargets = Array.isArray(opts.targets) && opts.targets.length
    ? opts.targets.map(t => ({pool: String(t?.pool || "").trim(), spec: String(t?.spec || "").trim()}))
    : [{pool: String(opts.target_pool || "").trim(), spec: String(opts.target_spec || "").trim()}];
  const seen = new Set();
  const targets = [];
  for (const item of rawTargets) {
    if (!item.pool || seen.has(item.pool)) continue;
    if (mode === "migrate" && src && item.pool === src.pool) continue;
    seen.add(item.pool);
    targets.push(item);
    if (targets.length >= GRAB_MAX_TARGETS) break;
  }
  if (!targets.length) {
    const pick = pools.find(([p]) => mode !== "migrate" || !src || p !== src.pool);
    targets.push({pool: pick ? pick[0] : "", spec: ""});
  }
  const ppl = Object.keys(fops().people || {}).sort(byName);
  const holder = opts.holder || (mode === "open" ? (ME?.fleet_person && ppl.includes(ME.fleet_person) ? ME.fleet_person : ppl[0] || "") : src?.holder || "");
  const defH = grabCurSettings().default_wait_h;
  GWIZ = {
    open: true,
    mode,
    sid,
    holder,
    targets,
    target_pool: targets[0]?.pool || "",
    target_spec: targets[0]?.spec || "",
    gpus: 1,
    wait_h: defH === 0 ? 48 : defH,
    infinite: defH === 0,
    waitTouched: false,
    priority: 50,
    advOpen: false,
    force_ack: false,
    continue_upgrade: opts.continue_upgrade === undefined ? true : !!opts.continue_upgrade,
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
  grabWizSyncLegacy(W);
  const prioRaw = String(W.priority ?? "").trim();
  const prio = prioRaw === "" ? 50 : (/^\d+$/.test(prioRaw) ? Number(prioRaw) : NaN);
  const waitH = W.infinite ? 0 : (/^\d+$/.test(String(W.wait_h ?? "").trim()) ? Number(W.wait_h) : NaN);
  const targets = (W.targets || []).filter(t => t?.pool).map(t => ({pool: t.pool, spec: t.spec || ""}));
  const first = targets[0] || {pool: "", spec: ""};
  const body = {
    mode: W.mode,
    targets,
    target_pool: first.pool,
    ...(first.spec ? {target_spec: first.spec} : {}),
    continue_upgrade: targets.length > 1 ? !!W.continue_upgrade : false,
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

function grabWizValidate({includePreview = true} = {}) {
  const W = GWIZ;
  if (!W) return "向导未打开";
  grabWizSyncLegacy(W);
  const targets = W.targets || [];
  const tErr = grabValidateTargets(targets, {mode: W.mode, sid: W.sid});
  if (tErr) return tErr;
  if (W.mode === "migrate") {
    if (!W.sid) return "请选择源服务器";
    const s = srvById(W.sid);
    if (!s) return `找不到源服务器 ${W.sid}`;
    const elg = grabSourceEligibility(s);
    if (!elg.ok) return elg.reason;
  } else {
    const h = String(W.holder || "").trim();
    if (!h || !NAME_RE.test(h)) return "请选择或填写合法持有人名称";
    const g = String(W.gpus ?? "").trim();
    if (!/^\d+$/.test(g) || Number(g) < 1 || Number(g) > 64) return "GPU 卡数须为 1–64 的整数";
  }
  const pChk = grabCheckPriority(W.priority);
  if (pChk.err) return pChk.err;
  const wChk = grabCheckWaitHours(W.wait_h, W.infinite);
  if (wChk.err) return wChk.err;
  if (includePreview && W.pv && W.pv.can_create === false) {
    return W.pv.block_reason || "全部目标资源池均缺少可用开机模板，无法创建";
  }
  return "";
}

async function grabRunPreview() {
  const W = GWIZ;
  if (!W || !canOps()) return;
  if (!LIVE) { W.pv = null; W.pvErr = null; W.pvBusy = false; W.pvOffline = true; return render("keep"); }
  if (grabWizValidate({includePreview: false})) { W.pv = null; W.pvErr = null; W.pvBusy = false; W.pvOffline = false; return render("keep"); }
  const seq = ++GRAB_PV_SEQ;
  W.pvBusy = true; W.pvErr = null; W.pvOffline = false; render("keep");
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
  if (seq === GRAB_PV_SEQ && GWIZ === W) { W.pvBusy = false; render("keep"); }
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
  grabWizSyncLegacy(GWIZ);
  if (preview && LIVE && canOps()) grabRunPreview();
  else render("keep");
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
      targets: GWIZ.targets,
      continue_upgrade: GWIZ.continue_upgrade,
    });
    return render(false);
  }
  if (act === "wiz-tier-add") {
    if (!GWIZ) return;
    const cur = [...(GWIZ.targets || [])];
    const emptyIdx = cur.findIndex(t => !String(t?.pool || "").trim());
    const avail = grabAvailablePools(GWIZ, emptyIdx);
    if (!avail.length) return;
    if (emptyIdx >= 0) {
      cur[emptyIdx] = {pool: avail[0][0], spec: ""};
    } else {
      if (cur.length >= GRAB_MAX_TARGETS) return;
      cur.push({pool: avail[0][0], spec: ""});
    }
    grabWizMutate({targets: cur});
    return;
  }
  if (act === "wiz-tier-up" || act === "wiz-tier-down" || act === "wiz-tier-del") {
    if (!GWIZ) return;
    const idx = Number(d.idx), cur = [...(GWIZ.targets || [])];
    if (!Number.isInteger(idx) || idx < 0 || idx >= cur.length) return;
    if (act === "wiz-tier-up" && idx > 0) {
      [cur[idx - 1], cur[idx]] = [cur[idx], cur[idx - 1]];
    } else if (act === "wiz-tier-down" && idx < cur.length - 1) {
      [cur[idx], cur[idx + 1]] = [cur[idx + 1], cur[idx]];
    } else if (act === "wiz-tier-del" && cur.length > 1) {
      cur.splice(idx, 1);
    } else {
      return;
    }
    grabWizMutate({targets: cur});
    return;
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
    if (!body) { GRAB.cfgErr = errs.join("；") || null; return render("keep"); }
    GRAB.cfgBusy = true; GRAB.cfgErr = null; GRAB.cfgMsg = null; render("keep");
    try {
      const j = await grabPost("settings", body);
      if (j.grab) grabApplyView(j.grab);
      GRAB.cfgDraft = null;
      GRAB.cfgMsg = `已保存：每 ${axisFmtSec(j.settings?.interval_s ?? body.interval_s)} 固定巡检`;
    } catch (e) {
      GRAB.cfgErr = e.message || String(e);
    }
    GRAB.cfgBusy = false;
    return render("keep");
  }
  if (act === "cfg-reset") {
    GRAB.cfgDraft = null; GRAB.cfgErr = null; GRAB.cfgMsg = null;
    return render(false);
  }
  if (act.startsWith("edit-")) return grabEditAct(act, d);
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

/* ---------- 任务在线编辑：草稿初始化、实时校验、动作与提交（POST /fleet/grab/edit，#1138） ---------- */

function grabInitEdit(t) {
  if (!t || !GRAB_EDITABLE_SET.has(t.status) || !canOps()) return null;
  const v = grabView();
  const curSet = grabCurSettings();
  const nowEst = LIVE ? (Date.now() / 1000 + GRAB.offset) : (v?.server_time || D.generated || Date.now() / 1000);
  const targets = grabTaskTargets(t).map(x => ({pool: x.pool, spec: x.spec || ""}));
  if (!targets.length) {
    const avail = grabAvailablePools({mode: t.mode, sid: t.sid || "", source_pool: t.source_pool || "", targets: []});
    targets.push({pool: avail[0]?.[0] || "", spec: ""});
  }
  const hasExp = typeof t.expires_at === "number" && Number.isFinite(t.expires_at);
  const remH = hasExp ? Math.max(GRAB_MIN_WAIT_H, Math.min(GRAB_MAX_WAIT_H, Math.round((t.expires_at - nowEst) / 3600))) : (curSet.default_wait_h || 48);
  return {
    id: t.id,
    rev: t.rev,
    settings_rev: v?.settings_rev != null ? Number(v.settings_rev) : 0,
    mode: t.mode,
    sid: t.sid || "",
    source_pool: t.source_pool || "",
    targets,
    priority: String(grabPrio(t)),
    wait_h: String(remH),
    infinite: !hasExp,
    waitChanged: false,
    force_stop: !!t.force_ack,
    continue_upgrade: !!t.continue_upgrade,
    note: String(t.note || ""),
    interval_s: String(curSet.interval_s),
    pollChanged: false,
    advOpen: false,
    busy: false,
    stale: false,
    conflict: false,
    err: null,
  };
}

function grabEditValidate(E = GRAB.edit) {
  if (!E) return "编辑表单未打开";
  const tErr = grabValidateTargets(E.targets, {mode: E.mode, sid: E.sid, source_pool: E.source_pool});
  if (tErr) return tErr;
  const pChk = grabCheckPriority(E.priority);
  if (pChk.err) return pChk.err;
  const wChk = grabCheckWaitHours(E.wait_h, E.infinite);
  if (wChk.err) return wChk.err;
  const pollChk = grabCheckPollSec(E.interval_s);
  if (pollChk.errs.length) return pollChk.errs[0];
  return "";
}

function grabEditAdvSummary(E) {
  const sec = grabIntervalParseSec(E.interval_s);
  const parts = [`巡检 ${Number.isFinite(sec) ? axisFmtSec(sec) : "—"}`];
  if (E.mode === "migrate") parts.push(E.force_stop ? "允许强停" : "不强停在跑实验");
  if ((E.targets || []).length > 1) parts.push(E.continue_upgrade ? "命中次优后继续" : "命中即停");
  const note = String(E.note || "").trim();
  if (note) parts.push("备注：" + (note.length > 16 ? note.slice(0, 16) + "…" : note));
  return `更多设置（${parts.join(" · ")}）`;
}

function grabSyncEditUi() {
  const E = GRAB.edit;
  if (!E) return;
  const err = grabEditValidate(E);
  const pollChk = grabCheckPollSec(E.interval_s);
  const pollErr = pollChk.errs.length > 0;
  if (pollErr) E.advOpen = true;
  const fold = document.querySelector("details[data-geadv]");
  if (fold && (E.advOpen || pollErr)) fold.open = true;
  const sum = document.querySelector("[data-geadv-sum]");
  if (sum) sum.textContent = grabEditAdvSummary(E);
  const hint = document.querySelector("[data-grab-edithint]");
  if (hint) { hint.textContent = err; hint.hidden = !err; }
  document.querySelector('[data-grab="edit-save"]')?.toggleAttribute("disabled", !!err || E.busy || !canOps());
  if (pollChk.sec != null) {
    syncAxisSingle(document.querySelector?.('[data-ax="fleet-grab-edit"]'), pollChk.sec);
  }
}

function grabEditPayload(E = GRAB.edit) {
  if (!E) return null;
  const pRaw = String(E.priority ?? "").trim();
  const targets = (E.targets || []).filter(x => x?.pool).map(x => ({pool: x.pool, spec: x.spec || ""}));
  const body = {
    id: E.id,
    rev: E.rev,
    targets,
    priority: pRaw === "" ? 50 : Number(pRaw),
    continue_upgrade: targets.length > 1 ? !!E.continue_upgrade : false,
    note: String(E.note || "").trim(),
  };
  if (E.mode === "migrate") body.force_stop = !!E.force_stop;
  if (E.waitChanged) body.max_wait_h = E.infinite ? 0 : Number(E.wait_h);
  if (E.pollChanged) {
    body.interval_s = Number(E.interval_s);
    if (E.settings_rev != null) body.settings_rev = Number(E.settings_rev);
  }
  return body;
}

async function grabEditAct(act, d = {}) {
  if (act === "edit-open") {
    if (GRAB.edit?.busy) return;
    const t = (grabView()?.tasks || []).find(x => x.id === d.id);
    if (!t || !canOps() || !GRAB_EDITABLE_SET.has(t.status)) return;
    if (GRAB.edit?.id === t.id) {
      GRAB.edit = null;
      return render(false);
    }
    GRAB.edit = grabInitEdit(t);
    return render(false);
  }
  if (act === "edit-cancel") {
    if (!GRAB.edit?.busy) GRAB.edit = null;
    return render(false);
  }
  if (act === "edit-reload") {
    const E = GRAB.edit;
    if (!E || E.busy || !canOps()) return;
    const cur = (grabView()?.tasks || []).find(x => x.id === E.id);
    if (!cur || !GRAB_EDITABLE_SET.has(cur.status)) {
      GRAB.edit = null;
      GRAB.msg = `任务 ${E.id} 已不可编辑，已退出编辑`;
    } else {
      GRAB.edit = grabInitEdit(cur);
      GRAB.msg = `已重新载入任务 ${cur.id} 最新配置`;
    }
    return render(false);
  }
  const E = GRAB.edit;
  if (!E || E.busy || !canOps()) return;
  if (act === "edit-tier-add") {
    const cur = [...(E.targets || [])];
    const emptyIdx = cur.findIndex(x => !String(x?.pool || "").trim());
    const avail = grabAvailablePools(E, emptyIdx);
    if (!avail.length) return;
    if (emptyIdx >= 0) cur[emptyIdx] = {pool: avail[0][0], spec: ""};
    else if (cur.length < GRAB_MAX_TARGETS) cur.push({pool: avail[0][0], spec: ""});
    else return;
    const prevLen = (E.targets || []).length;
    E.targets = cur;
    if (prevLen <= 1 && cur.length > 1) E.continue_upgrade = true;
    E.err = null;
    return render(false);
  }
  if (act === "edit-tier-up" || act === "edit-tier-down" || act === "edit-tier-del") {
    const idx = Number(d.idx), cur = [...(E.targets || [])];
    if (!Number.isInteger(idx) || idx < 0 || idx >= cur.length) return;
    if (act === "edit-tier-up" && idx > 0) [cur[idx - 1], cur[idx]] = [cur[idx], cur[idx - 1]];
    else if (act === "edit-tier-down" && idx < cur.length - 1) [cur[idx], cur[idx + 1]] = [cur[idx + 1], cur[idx]];
    else if (act === "edit-tier-del" && cur.length > 1) cur.splice(idx, 1);
    else return;
    E.targets = cur; E.err = null;
    return render(false);
  }
  if (act === "edit-wait") {
    if (d.val === "inf") { E.infinite = true; E.waitChanged = true; }
    else { E.infinite = false; E.wait_h = String(Number(d.val) || 48); E.waitChanged = true; }
    E.err = null;
    return render(false);
  }
  if (act === "edit-save") {
    const why = grabEditValidate(E);
    if (why) { E.err = why; return render("keep"); }
    E.busy = true; E.err = null; E.conflict = false; render("keep");
    try {
      const j = await grabPost("edit", grabEditPayload(E));
      if (GRAB.edit === E) GRAB.edit = null;
      if (j.grab) grabApplyView(j.grab);
      GRAB.msg = j.msg || `已保存任务 ${E.id} 配置`;
    } catch (e) {
      if (GRAB.edit === E) {
        E.busy = false;
        E.err = e.message || String(e);
        if (e?.status === 409) {
          E.conflict = true;
          if (LIVE) grabLoad(true);
        }
      }
    }
    return render("keep");
  }
}

function grabEditInput(el, evType) {
  const E = GRAB.edit;
  const k = el.dataset?.ge;
  if (!E || !k || E.busy) return;
  E.err = null;
  if (k === "tier_pool") {
    const idx = Number(el.dataset.idx);
    if (Number.isInteger(idx) && idx >= 0 && idx < E.targets.length) {
      E.targets[idx] = {pool: el.value, spec: ""};
      render("keep");
      const spEl = document.getElementById("ge-spec-" + idx);
      if (spEl) spEl.value = "";
      grabSyncEditUi();
      return;
    }
    return;
  }
  if (k === "tier_spec") {
    const idx = Number(el.dataset.idx);
    if (Number.isInteger(idx) && idx >= 0 && idx < E.targets.length) {
      E.targets[idx] = {...E.targets[idx], spec: el.value};
      return grabSyncEditUi();
    }
    return;
  }
  if (k === "priority") { E.priority = el.value; return grabSyncEditUi(); }
  if (k === "max_wait_h") { E.wait_h = el.value; E.infinite = false; E.waitChanged = true; return grabSyncEditUi(); }
  if (k === "infinite") { E.infinite = !!el.checked; E.waitChanged = true; return render("keep"); }
  if (k === "force_stop") { E.force_stop = !!el.checked; E.advOpen = true; return grabSyncEditUi(); }
  if (k === "continue_upgrade") { E.continue_upgrade = !!el.checked; E.advOpen = true; return grabSyncEditUi(); }
  if (k === "note") { E.note = el.value; E.advOpen = true; return grabSyncEditUi(); }
  if (k === "interval_s") {
    E.interval_s = el.value;
    const cur = grabCurSettings();
    E.pollChanged = String(E.interval_s).trim() !== String(cur.interval_s);
    E.advOpen = true;
    return grabSyncEditUi();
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
  if (d.ge && canOps()) return grabEditInput(el, evType);
  if (!d.gw || !GWIZ) return;
  const k = d.gw;
  if (k === "sid") {
    const s = srvById(el.value);
    let nextTargets = (GWIZ.targets || []).filter(t => !s || t.pool !== s.pool);
    if (!nextTargets.length) {
      const alt = grabKnownPools().find(([p]) => !s || p !== s.pool);
      nextTargets = [{pool: alt ? alt[0] : "", spec: ""}];
    }
    return grabWizMutate({sid: el.value, holder: s?.holder || "", targets: nextTargets, force_ack: false, pv: null, pvErr: null});
  }
  if (k === "tier_pool" || k === "target_pool") {
    const idx = d.idx != null && d.idx !== "" ? Number(d.idx) : 0;
    const cur = [...(GWIZ.targets || [{pool: "", spec: ""}])];
    if (idx >= 0 && idx < cur.length) cur[idx] = {pool: el.value, spec: ""};
    grabWizMutate({targets: cur});
    const spEl = document.getElementById("gw-spec-" + idx);
    if (spEl) spEl.value = "";
    return;
  }
  if (k === "tier_spec" || k === "target_spec") {
    const idx = d.idx != null && d.idx !== "" ? Number(d.idx) : 0;
    const cur = [...(GWIZ.targets || [{pool: "", spec: ""}])];
    if (idx >= 0 && idx < cur.length) cur[idx] = {...cur[idx], spec: el.value};
    return grabWizMutate({targets: cur});
  }
  if (k === "holder") return grabWizMutate({holder: el.value}, {preview: evType === "change"});
  if (k === "gpus") return grabWizMutate({gpus: el.value}, {preview: evType === "change"});
  if (k === "wait_h") { GWIZ.wait_h = el.value; GWIZ.infinite = false; GWIZ.waitTouched = true; GWIZ.err = null; if (evType === "change") render("keep"); return; }
  if (k === "infinite") return grabWizMutate({infinite: el.checked, waitTouched: true}, {preview: false});
  if (k === "priority") { GWIZ.priority = el.value; GWIZ.err = null; if (evType === "change") render("keep"); return; }
  if (k === "force_ack") return grabWizMutate({force_ack: el.checked});
  if (k === "continue_upgrade") return grabWizMutate({continue_upgrade: el.checked}, {preview: false});
}

/* ---------- 渲染子区块：设置条、创建向导、待处理异常区、活跃队列与历史 ---------- */

function grabSettingsHtml(v) {
  const ops = canOps(), c = v?.summary || {waiting: 0, running: 0, paused: 0, attention: 0};
  const cur = grabCurSettings(), dr = grabCfgDraft(), {bad, errs, body} = grabCheckCfg();
  const lc = v?.last_check, lcTs = safeTs(lc?.t);
  const lcTxt = lcTs ? `上次巡检 ${lcTs}${lc.note ? " · " + lc.note : ""}` : "尚无巡检记录";
  const dis = !ops || GRAB.cfgBusy ? " disabled" : "";
  const batchBtns = ops ? [
    c.waiting > 0 ? `<button type="button" class="btn mini-btn" data-grab="pause-all" ${GRAB.busy ? "disabled" : ""} ${tip("暂停全部守候中的抢卡任务，立即停止后台巡检")}>${icon("pause")}全部暂停</button>` : "",
    c.paused > 0 ? `<button type="button" class="btn mini-btn" data-grab="resume-all" ${GRAB.busy ? "disabled" : ""} ${tip("恢复全部已暂停的任务继续守候（出错暂停的任务需单条核对后恢复）")}>${icon("play")}全部恢复</button>` : "",
  ].filter(Boolean).join("") : "";
  const numFld = (k, label, lo, hi, tipTxt = "") => `<label for="grab-cfg-${k}" ${tipTxt ? tip(tipTxt) : ""}>${label}<input id="grab-cfg-${k}" class="fld-in ao-in" type="number" inputmode="numeric" min="${lo}" max="${hi}" step="1" data-grab-cfg="${k}" value="${esc(dr[k] ?? "")}" aria-invalid="${bad.includes(k)}"${dis}></label>`;
  const cfgOpen = !!(GRAB.cfgOpen || GRAB.cfgDraft || GRAB.cfgErr || GRAB.cfgMsg);
  const cfgSum = `检查间隔：${axisFmtSec(cur.interval_s)} · 点击调整自动检查（默认守候 ${cur.default_wait_h ? cur.default_wait_h + "h" : "无限"}）`;
  const axSec = grabIntervalParseSec(dr.interval_s);
  const axisHtml = renderGrabIntervalAxis({
    kind: "fleet-grab",
    id: "fgrab-ax",
    val: Number.isFinite(axSec) ? axSec : cur.interval_s,
    headerLeft: "固定巡检间隔",
    ariaLabel: "目标池自动抢卡固定巡检间隔调节",
    disabled: !ops || GRAB.cfgBusy,
  });
  return `<section class="ao-sec grab-bar-sec" id="grab-settings">
    <div class="grab-status-bar">
      <div class="ao-tags">
        <span class="badge ${c.waiting ? "b-ok" : "b-mute"}">守候中 ${c.waiting || 0}</span>
        ${c.running ? `<span class="badge b-warn">执行中 ${c.running}</span>` : ""}
        ${c.paused ? `<span class="badge b-mute">已暂停 ${c.paused}</span>` : ""}
        ${c.attention ? `<span class="badge b-bad">待处理 ${c.attention}</span>` : ""}
        <span class="chip" data-grab-cd>下次巡检：${esc(grabCountdownText(v))}</span>
      </div>
      <div class="row wrap" style="gap:6px">${batchBtns}${LIVE ? `<button type="button" class="btn mini-btn" data-grab="refresh" ${GRAB.loading ? "disabled" : ""}>${icon("renew")}${GRAB.loading ? "刷新中…" : "刷新"}</button>` : ""}</div>
    </div>
    <details class="dfold grab-cfg-fold" data-grabcfgfold${cfgOpen ? " open" : ""}>
      <summary class="sm">${esc(cfgSum)}</summary>
      <div class="sm mut" style="margin-top:6px">多任务共享单轮一次池查询，无守候任务时零巡检、零平台请求 · ${esc(lcTxt)}</div>
      ${axisHtml}
      <div class="sm mut grab-axis-note">默认 1 分钟，最低 15 秒（再低可能触发平台限流）</div>
      <div class="ao-gd-bar" style="margin-top:4px">
        <div class="ao-grid">
          ${numFld("interval_s", "巡检间隔（秒）", GRAB_INTERVAL_MIN_S, GRAB_INTERVAL_MAX_S, "每次巡检后的固定等待秒数（15–3600）")}
          ${numFld("default_wait_h", "默认守候（小时，0=无限）", 0, 720, "新建任务缺省守候时长；填 0 表示无限守候")}
        </div>
        ${ops ? `<div class="ao-gd-acts"><button type="button" class="btn" data-grab="cfg-reset" ${!GRAB.cfgDraft || GRAB.cfgBusy ? "disabled" : ""}>重置</button><button type="button" class="btn pri" data-grab="cfg-save" ${!body || GRAB.cfgBusy ? "disabled" : ""}>${GRAB.cfgBusy ? "保存中…" : "保存巡检设置"}</button></div>` : ""}
      </div>
      <div class="rn-err" data-grab-cfghint role="status"${errs.length ? "" : " hidden"}>${esc(errs.join("；"))}</div>
      ${GRAB.cfgErr ? `<div class="rn-err" role="alert">${esc(GRAB.cfgErr)}</div>` : ""}
      ${GRAB.cfgMsg ? `<div class="rn-state" role="status">${esc(GRAB.cfgMsg)}</div>` : ""}
      ${!ops ? `<div class="sm mut" style="margin-top:6px">${opsNote()}</div>` : ""}
    </details>
  </section>`;
}

function grabAdvSummary(W) {
  const targets = W.targets || [];
  const chosenSpecs = targets.filter(t => t?.spec);
  let specTxt = "自动选规格";
  if (chosenSpecs.length === 1 && targets.length === 1) {
    specTxt = "规格 " + (specName(chosenSpecs[0].pool, chosenSpecs[0].spec) || chosenSpecs[0].spec);
  } else if (chosenSpecs.length > 0) {
    specTxt = `已指定 ${chosenSpecs.length} 档规格`;
  }
  const waitTxt = W.infinite ? "无限守候" : `守候 ${W.wait_h || 48}h`;
  const prioRaw = String(W.priority ?? "").trim();
  const prioTxt = `P${prioRaw === "" ? 50 : prioRaw}`;
  return `高级选项（${specTxt} · ${waitTxt} · ${prioTxt}）`;
}

function grabPreviewHtml(W) {
  if (W.pvBusy) return `<div class="sm mut" style="margin-top:8px">正在本地预览各档模板、余量与配额…</div>`;
  if (!LIVE || W.pvOffline) return `<div class="sm mut" style="margin-top:8px">离线预览模式跳过实时预检（生产看板将实时核对各档模板与净配额）</div>`;
  if (W.pvErr) return `<div class="rn-err" style="margin-top:8px">${esc(W.pvErr)}</div>`;
  if (!W.pv) return "";
  const pv = W.pv, checks = Array.isArray(pv.target_checks) ? pv.target_checks : null;
  if (checks && checks.length) {
    const blocked = pv.can_create === false;
    const anyReady = checks.some(c => c.ok);
    const rows = checks.map(tc => {
      let stateTxt = "", mark = "•", cls = "warn";
      if (!tc.template_ok) {
        mark = "✕"; cls = "err"; stateTxt = "缺模板（不可用）";
      } else if (tc.ok) {
        mark = "✓"; cls = "ok";
        const avTxt = tc.free_gpus != null ? `有空 ${tc.free_gpus} 卡` : "有空";
        stateTxt = `${avTxt} · 可直接开`;
      } else if (tc.unknown_free && tc.quota?.ok !== false) {
        stateTxt = "余量待查（创建后巡检核对）";
      } else {
        const whyShort = tc.exhausted ? "满卡" : (!tc.quota?.ok ? "配额满" : (tc.reasons?.[0] || "暂不可开"));
        stateTxt = `${whyShort}（守候）`;
      }
      const spTxt = tc.resolved_spec_name ? ` · ${tc.resolved_spec_name}` : "";
      const tipDetail = tc.reasons?.length ? tc.reasons.join("；") : (tc.quota?.note || "");
      return `<li class="grab-pv-item" ${tipDetail ? tip(tipDetail) : ""}><span class="i ${cls}">${mark}</span><span><b>#${tc.tier} ${esc(tc.pool)}</b>${esc(spTxt)}：${esc(stateTxt)}</span></li>`;
    }).join("");
    const headTxt = blocked
      ? (pv.block_reason || "全部目标池均缺少可用开机模板，无法创建")
      : anyReady ? "预检通过：存在可直接开机的档位，将按优先级首命中执行"
      : "预检通过：当前各档暂不可开，创建后进入守候并按序探测";
    return `<div class="wz-ok${blocked || !anyReady ? " warn" : ""}" style="margin-top:8px">
      <span class="i ${blocked ? "err" : "ok"}">${blocked ? "!" : "✓"}</span>
      <div class="grab-pv-body"><div>${esc(headTxt)}</div><ul class="grab-pv-list">${rows}</ul></div>
    </div>`;
  }
  const q = pv.quota || {};
  const tplTxt = GRAB_TPL_LABEL[pv.template_source] || pv.template_source || "—";
  const risks = (pv.risks || []).map(r => `<li>${esc(r)}</li>`).join("");
  return `<div class="wz-ok${!q.ok || !pv.template_ok ? " warn" : ""}" style="margin-top:8px">
    <span class="i ${q.ok && pv.template_ok ? "ok" : "err"}">${q.ok && pv.template_ok ? "✓" : "!"}</span>
    <span>模板：<b>${esc(tplTxt)}</b>${pv.template_error ? `（${esc(pv.template_error)}）` : ""} · 配额：${esc(q.note || "—")}
      ${risks ? `<ul class="grab-risks">${risks}</ul>` : ""}</span></div>`;
}

function grabWizardHtml() {
  if (!GWIZ?.open || !canOps()) return "";
  const W = GWIZ, isMig = W.mode === "migrate";
  grabWizSyncLegacy(W);
  const allSrvs = grabAllServers(), pools = grabKnownPools();
  const poolMap = new Map(pools);
  const src = isMig && W.sid ? srvById(W.sid) : null;
  const targets = W.targets;
  const firstPoolRec = poolMap.get(targets[0]?.pool) || null;
  const firstSpec = (firstPoolRec?.specs || []).find(s => s.specificationId === targets[0]?.spec) || null;
  const spAmt = Number(firstSpec?.specificationAmount) || 0;
  const ppl = Object.keys(fops().people || {}).sort(byName);
  const srcOpts = allSrvs.map(s => {
    const elg = grabSourceEligibility(s);
    const label = `${s.holder} · ${s.id}（${s.pool || "未标池"} · ${s.gpus || 1} 卡）${elg.ok ? "" : " — " + elg.reason}`;
    return `<option value="${esc(s.id)}"${W.sid === s.id ? " selected" : ""}${elg.ok ? "" : " disabled"}>${esc(label)}</option>`;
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
    modeFields = `<div class="ao-grid grab-open-grid">
        <label for="gw-holder">持有人<select id="gw-holder" class="fld-in" data-gw="holder">${holderOpts || `<option value="">暂无人员</option>`}</select></label>
        <div class="grab-gpu-fld">
          <label for="gw-gpus">GPU 卡数<input id="gw-gpus" class="fld-in ao-in" type="number" inputmode="numeric" min="1" max="${spAmt || 64}" step="1" data-gw="gpus" value="${esc(W.gpus ?? 1)}"></label>
          <div class="wqs">${gpuChips}</div>
        </div>
      </div>`;
  }

  const multiTier = targets.length > 1;
  const tierRowsHtml = targets.map((item, idx) => {
    const avail = grabAvailablePools(W, idx);
    const opts = grabPoolOptionsHtml(avail, item.pool);
    const tag = multiTier
      ? `<span class="chip grab-tier-tag">${idx === 0 ? "#1 优先" : `#${idx + 1} 备选`}</span>`
      : "";
    const acts = multiTier
      ? `<div class="grab-tier-acts">
          <button type="button" class="btn mini-btn" data-grab="wiz-tier-up" data-idx="${idx}" ${idx === 0 ? "disabled" : ""} ${tip("上移优先级")}>↑</button>
          <button type="button" class="btn mini-btn" data-grab="wiz-tier-down" data-idx="${idx}" ${idx === targets.length - 1 ? "disabled" : ""} ${tip("下移优先级")}>↓</button>
          <button type="button" class="btn mini-btn danger" data-grab="wiz-tier-del" data-idx="${idx}" ${tip("移除该备选池")}>×</button>
        </div>`
      : "";
    return `<div class="grab-tier-row" data-tier-idx="${idx}">
      ${tag}
      <select id="gw-pool-${idx}" class="fld-in" data-gw="tier_pool" data-idx="${idx}" aria-label="第 ${idx + 1} 档目标资源池">${opts || `<option value="">暂无可选目标池</option>`}</select>
      ${acts}
    </div>`;
  }).join("");
  const canAddMore = targets.length < GRAB_MAX_TARGETS && grabAvailablePools(W).length > 0;
  const upgradeRow = multiTier
    ? `<label class="pop-ck grab-up-ck"><input type="checkbox" id="gw-upgrade" data-gw="continue_upgrade"${W.continue_upgrade ? " checked" : ""}> 抢到次优档后自动继续等更优档 <span class="sm mut">（先落次优池保底，完成后自动续挂更高优先级池；续挂任务默认不继承强停授权）</span></label>`
    : "";
  const tierSecHtml = `<div class="grab-fld" style="margin-top:8px">
    <div class="grab-tiers-hd">
      <label for="gw-pool-0">${multiTier ? "目标资源池（按序探测，首命中即抢）" : "目标资源池"}</label>
      ${multiTier ? `<span class="sm mut">${targets.length} / ${GRAB_MAX_TARGETS} 档</span>` : ""}
    </div>
    <div class="grab-tiers">${tierRowsHtml}</div>
    <div class="row wrap" style="gap:8px;align-items:center;margin-top:2px">
      <button type="button" class="btn mini-btn" data-grab="wiz-tier-add" ${canAddMore ? "" : "disabled"} ${tip(targets.length >= GRAB_MAX_TARGETS ? `最多配置 ${GRAB_MAX_TARGETS} 档目标池` : "增加备选池：前档满卡或超额时自动顺延尝试")}>+ 添加备选池</button>
      ${!canAddMore && targets.length < GRAB_MAX_TARGETS ? `<span class="sm mut">已选完当前全部可用目标池</span>` : ""}
    </div>
    ${upgradeRow}
  </div>`;

  const specFieldsHtml = targets.map((item, idx) => {
    const specs = poolMap.get(item.pool)?.specs || [];
    const specOpts = grabSpecOptionsHtml(specs, item.spec);
    const lbl = multiTier ? `#${idx + 1} ${item.pool || "目标池"} 规格（可选）` : "目标规格（可选）";
    return `<label for="gw-spec-${idx}">${esc(lbl)}<select id="gw-spec-${idx}" class="fld-in" data-gw="tier_spec" data-idx="${idx}">${specOpts}</select></label>`;
  }).join("");

  const waitChips = [[24, "24 小时"], [48, "48 小时"], [72, "72 小时"], [168, "7 天"]].map(([h, lbl]) =>
    `<button type="button" class="wq${!W.infinite && Number(W.wait_h) === h ? " on" : ""}" data-grab="wiz-wait" data-val="${h}">${lbl}</button>`
  ).join("") + `<button type="button" class="wq${W.infinite ? " on" : ""}" data-grab="wiz-wait" data-val="inf">无限守候</button>`;

  const advBox = `<details class="dfold grab-adv" data-gwadv${W.advOpen ? " open" : ""}>
    <summary class="sm">${esc(grabAdvSummary(W))}</summary>
    <div class="grab-adv-body">
      <div class="ao-grid">${specFieldsHtml}</div>
      <div class="ao-grid grab-open-grid" style="margin-top:8px">
        <div class="grab-gpu-fld">
          <label for="gw-wait">守候时长（小时）<input id="gw-wait" class="fld-in ao-in" type="number" inputmode="numeric" min="1" max="720" step="1" data-gw="wait_h" value="${esc(W.wait_h ?? 48)}"${W.infinite ? " disabled" : ""}></label>
          <div class="wqs">${waitChips}</div>
        </div>
        <label for="gw-prio" ${tip("数值越小越先抢，0 为最高优先级，默认 50")}>优先级（0–9999，0 最高）<input id="gw-prio" class="fld-in ao-in" type="number" inputmode="numeric" min="0" max="9999" step="1" data-gw="priority" value="${esc(W.priority === 0 ? "0" : (W.priority ?? 50))}"></label>
      </div>
    </div>
  </details>`;

  const forceBox = isMig ? `<div class="rk-need" style="margin-top:10px">
    <div class="sm"><b>先开后停策略：</b>新机确认运行、SSH、登记与必需服务全部就绪后才会停止旧机。本策略保障资源连续，但不会无损迁移运行中的实验进程。</div>
    <label class="pop-ck" style="margin-top:6px"><input type="checkbox" id="gw-force" data-gw="force_ack"${W.force_ack ? " checked" : ""}> 允许强停这台机上正在跑的实验（已沟通 / 自用）</label>
    <div class="sm mut" style="margin-top:4px">默认等源机空闲、仅保活或已停机再切换。看板续租或拉起同一源机时保留本任务授权。外部换作业会撤销强停授权，空闲即可迁移。源机身份变化时暂停核对。自动续挂不继承授权。</div>
  </div>` : "";

  const pvHtml = grabPreviewHtml(W);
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
    ${tierSecHtml}
    ${advBox}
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
    return `<b>${esc(opt.label)}？</b><div class="rn-note">将重新核对平台作业，确认旧作业已停且没有同槽替代作业后，移除旧登记 <code>${esc(task.sid || "—")}</code> 并闭环任务。</div>`;
  }
  if (act === "reset_waiting") {
    return `<b>${esc(opt.label)}？</b><div class="rn-note">已核对确认平台无新作业创建，将清除旧尝试记录并重新放回守候队列。</div>`;
  }
  return `<b>${esc(opt.label)}？</b><div class="rn-note">确认你已人工核对（例如决定保留双机或已在平台手工处理完毕）并关闭任务 <code>${esc(task.id)}</code>？</div>`;
}

function grabEditFormHtml(t) {
  const E = GRAB.edit;
  if (!canOps() || !E || E.id !== t.id || !GRAB_EDITABLE_SET.has(t.status)) return "";
  const poolMap = new Map(grabKnownPools());
  const targets = E.targets || [];
  const multiTier = targets.length > 1;
  const dis = E.busy ? " disabled" : "";
  const tierRows = targets.map((item, idx) => {
    const avail = grabAvailablePools(E, idx);
    const pOpts = grabPoolOptionsHtml(avail, item.pool);
    const sOpts = grabSpecOptionsHtml(poolMap.get(item.pool)?.specs || [], item.spec);
    const acts = `<div class="grab-tier-acts">
      <button type="button" class="btn mini-btn" data-grab="edit-tier-up" data-idx="${idx}" ${idx === 0 || E.busy ? "disabled" : ""} ${tip("上移优先级")}>↑</button>
      <button type="button" class="btn mini-btn" data-grab="edit-tier-down" data-idx="${idx}" ${idx === targets.length - 1 || E.busy ? "disabled" : ""} ${tip("下移优先级")}>↓</button>
      <button type="button" class="btn mini-btn danger" data-grab="edit-tier-del" data-idx="${idx}" ${targets.length <= 1 || E.busy ? "disabled" : ""} ${tip("删除该档位")}>×</button>
    </div>`;
    return `<div class="grab-edit-tier" data-edit-tier="${idx}">
      <span class="chip grab-tier-tag">${idx === 0 ? "#1 优先" : `#${idx + 1} 备选`}</span>
      <select id="ge-pool-${idx}" class="fld-in" data-ge="tier_pool" data-idx="${idx}" aria-label="第 ${idx + 1} 档目标资源池"${dis}>${pOpts || `<option value="">暂无可选目标池</option>`}</select>
      <select id="ge-spec-${idx}" class="fld-in" data-ge="tier_spec" data-idx="${idx}" aria-label="第 ${idx + 1} 档目标规格"${dis}>${sOpts}</select>
      ${acts}
    </div>`;
  }).join("");
  const hasUnconfirmed = targets.some((item, idx) => {
    const avail = grabAvailablePools(E, idx);
    const poolMiss = !!item.pool && !avail.some(([p]) => p === item.pool);
    const specs = poolMap.get(item.pool)?.specs || [];
    const specMiss = !!item.spec && !specs.some(sp => sp.specificationId === item.spec);
    return poolMiss || specMiss;
  });
  const canAdd = targets.length < GRAB_MAX_TARGETS && grabAvailablePools(E).length > 0;
  const waitChips = [[24, "24h"], [48, "48h"], [72, "72h"], [168, "7天"]].map(([h, lbl]) =>
    `<button type="button" class="wq${!E.infinite && Number(E.wait_h) === h ? " on" : ""}" data-grab="edit-wait" data-val="${h}"${dis}>${lbl}</button>`
  ).join("") + `<button type="button" class="wq${E.infinite ? " on" : ""}" data-grab="edit-wait" data-val="inf"${dis}>无限</button>`;
  const err = grabEditValidate(E);
  const pollChk = grabCheckPollSec(E.interval_s);
  const pollErr = pollChk.errs.length > 0;
  const advOpen = !!(E.advOpen || pollErr);
  const edAxSec = pollChk.sec != null ? pollChk.sec : grabCurSettings().interval_s;
  const edAxisHtml = renderGrabIntervalAxis({
    kind: "fleet-grab-edit",
    id: `fgrab-ed-ax-${t.id}`,
    val: edAxSec,
    headerLeft: "队列巡检间隔",
    ariaLabel: "任务编辑队列巡检间隔调节",
    disabled: !!dis,
  });
  const conflictHtml = (E.conflict || E.stale)
    ? `<div class="rn-err" role="alert">检测到任务或队列巡检设置已在别处更新（当前草稿未覆盖最新版本号）。<button type="button" class="btn mini-btn" data-grab="edit-reload" style="margin-left:8px">重新载入最新配置</button></div>`
    : "";
  return `<div class="grab-edit-box" data-grab-edit="${esc(t.id)}">
    <div class="grab-tiers-hd">
      <span class="sm"><b>目标池档位</b>（${targets.length}/${GRAB_MAX_TARGETS}）</span>
      <button type="button" class="btn mini-btn" data-grab="edit-tier-add" ${canAdd && !E.busy ? "" : "disabled"}>+ 添加档位</button>
    </div>
    <div class="grab-tiers">${tierRows}</div>
    ${hasUnconfirmed ? `<div class="sm mut">注：标有「当前列表未确认」的原目标池或规格已保留原值显示，保存时按原值提交。</div>` : ""}
    <div class="grab-edit-grid">
      <label class="sm" for="ge-prio" ${tip("数值越小越先抢，0 为最高优先级")}>优先级（P0–P9999）
        <input id="ge-prio" class="fld-in ao-in" type="number" inputmode="numeric" min="0" max="9999" step="1" data-ge="priority" value="${esc(E.priority)}"${dis}>
      </label>
      <div class="grab-gpu-fld">
        <div class="grab-edit-wait-row">
          <label class="sm" for="ge-wait">守候时长（小时）
            <input id="ge-wait" class="fld-in ao-in" type="number" inputmode="numeric" min="1" max="720" step="1" data-ge="max_wait_h" value="${esc(E.wait_h)}"${E.infinite || E.busy ? " disabled" : ""}>
          </label>
          <label class="pop-ck grab-edit-inf"><input type="checkbox" id="ge-inf" data-ge="infinite"${E.infinite ? " checked" : ""}${dis}> 无限守候</label>
        </div>
        <div class="wqs">${waitChips}</div>
      </div>
    </div>
    <details class="dfold grab-adv grab-edit-adv" data-geadv${advOpen ? " open" : ""}>
      <summary class="sm" data-geadv-sum>${esc(grabEditAdvSummary(E))}</summary>
      <div class="grab-edit-adv-body">
        <div class="grab-edit-checks">
          ${E.mode === "migrate" ? `<label class="pop-ck"><input type="checkbox" id="ge-force" data-ge="force_stop"${E.force_stop ? " checked" : ""}${dis}> 允许强停在跑实验（已沟通 / 自用）</label>` : ""}
          ${multiTier ? `<label class="pop-ck"><input type="checkbox" id="ge-upgrade" data-ge="continue_upgrade"${E.continue_upgrade ? " checked" : ""}${dis}> 命中次优档后继续守候更优档</label>` : ""}
        </div>
        <label class="sm grab-edit-note" for="ge-note">备注（可选）
          <input id="ge-note" class="fld-in" type="text" maxlength="200" placeholder="例如：等 8 卡空闲再切、已和持有人确认" data-ge="note" value="${esc(E.note)}"${dis}>
        </label>
        <div class="grab-edit-poll">
          ${edAxisHtml}
          <div class="grab-edit-poll-row">
            <label class="sm" for="ge-interval">巡检间隔（秒）</label>
            <input id="ge-interval" class="fld-in ao-in" type="number" inputmode="numeric" min="15" max="3600" step="1" aria-label="固定巡检间隔（秒）" data-ge="interval_s" value="${esc(E.interval_s)}"${dis}>
            <span class="sm mut">秒 · 全队列共享单次查询，最低 15 秒（再低可能触发平台限流）</span>
          </div>
        </div>
      </div>
    </details>
    <div class="rn-err" data-grab-edithint role="status"${err ? "" : " hidden"}>${esc(err)}</div>
    ${E.err ? `<div class="rn-err" role="alert">${esc(E.err)}</div>` : ""}
    ${conflictHtml}
    <div class="rn grab-edit-acts">
      <button type="button" class="btn pri mini-btn" data-grab="edit-save" ${err || E.busy ? "disabled" : ""}>${E.busy ? "保存中…" : "保存修改"}</button>
      <button type="button" class="btn mini-btn" data-grab="edit-cancel" ${E.busy ? "disabled" : ""}>取消</button>
      ${E.waitChanged && !E.infinite ? `<span class="sm mut">修改时长后将自当前时刻重新计时</span>` : ""}
    </div>
  </div>`;
}

function grabTaskCard(t, {isAttention = false, isHistory = false} = {}) {
  const ops = canOps();
  const stInfo = GRAB_STATUS[t.status] || {label: t.status || "未知", cls: "b-mute"};
  const prio = grabPrio(t);
  const modeTxt = t.mode === "migrate" ? "跨池迁移" : "空位补开";
  const rt = grabRouteSummary(t, {includeSpec: true});
  const routeTxt = t.mode === "migrate"
    ? `<b>${esc(t.sid || "—")}</b>（${esc(t.source_pool || "—")}） → <span ${rt.tipText ? tip(rt.tipText) : ""}>${rt.html}</span>`
    : `<b>${esc(t.holder || "—")}</b> → <span ${rt.tipText ? tip(rt.tipText) : ""}>${rt.html}</span>`;
  const expTxt = t.expires_at ? `守候至 ${tsNear(t.expires_at)}` : "无限守候";
  const att = t.attempt && typeof t.attempt === "object" ? t.attempt : null;
  const forceBadge = t.force_ack
    ? `<span class="badge b-warn" ${tip(`已授权强停在跑实验${t.force_ack_by ? "（" + t.force_ack_by + " 授权）" : ""}${safeTs(t.force_ack_at) ? " · " + safeTs(t.force_ack_at) : ""}`)}>允许强停实验</span>`
    : "";
  const upBadge = t.parent_task_id
    ? `<span class="badge b-ok" ${tip(`由任务 ${t.parent_task_id} 命中次优档后自动续挂，继续等待更优档位`)}>阶梯升级中</span>`
    : "";
  const followupHtml = t.followup_task_id
    ? ` · <span class="sm">已自动续挂更高档位 <code>${esc(t.followup_task_id)}</code></span>`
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
      <b>结果未知已自动停用（绝不自动重提）：</b>请先点「核对恢复」执行只读查询，核实平台真实作业状态后再决定善后。
      ${att?.new_job_id ? `<div class="sm">已记录新作业 ID：<code>${esc(att.new_job_id)}</code></div>` : ""}
      ${t.last_err ? `<div class="sm" style="margin-top:4px">错误：${esc(t.last_err)}</div>` : ""}${recLine}
    </div>`;
  } else if (t.status === "tripped") {
    evidenceHtml = `<div class="rn-err" style="margin-top:6px">
      <b>连续 ${esc(t.err_count || 3)} 次非满卡错误已自动暂停：</b>${esc(t.last_err || t.last_note || "请排查后恢复守候")}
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
    if (actions.includes("edit") && GRAB_EDITABLE_SET.has(t.status)) {
      const isEditing = GRAB.edit?.id === t.id;
      btns.push(`<button type="button" class="btn mini-btn${isEditing ? " pri" : ""}" data-grab="edit-open" data-id="${esc(t.id)}" aria-expanded="${isEditing ? "true" : "false"}" ${GRAB.busy || GRAB.edit?.busy ? "disabled" : ""}>${isEditing ? "收起编辑" : "编辑"}</button>`);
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

  const editBox = !isHistory ? grabEditFormHtml(t) : "";

  const newSrvLink = isHistory && t.status === "done" && att?.new_sid && srvById(att.new_sid)
    ? ` · <a href="${esc(DH.srv(att.new_sid))}" data-drw="${esc(DH.srv(att.new_sid))}">查看新机 ${esc(att.new_sid)}</a>`
    : "";
  const timeMeta = isHistory
    ? (safeTs(t.done_at || t.updated_at) ? `${safeTs(t.done_at || t.updated_at)} 结束` : "")
    : `${expTxt}${t.next_retry_at && t.next_retry_at > (D.generated || 0) ? ` · 下次自动重试 ${tsHM(t.next_retry_at)}` : ""}`;

  const noteTxt = (t.status === "waiting" && t.last_reason) ? t.last_reason : (t.last_note || t.last_reason || "");
  const userNoteHtml = t.note ? `<div class="sm grab-user-note">备注：${esc(t.note)}</div>` : "";
  return `<div class="grab-card${isAttention ? " att" : ""}${isHistory ? " hist" : ""}" data-grab-id="${esc(t.id)}">
    <div class="grab-hd">
      <div class="grab-hd-l">
        <span class="chip">${modeTxt}</span>
        <span class="chip grab-prio" ${tip("数值越小优先级越高，0 为最高")}>P${prio}</span>
        <span class="badge ${stInfo.cls}">${esc(stInfo.label)}</span>
        ${upBadge}
        ${forceBadge}
      </div>
      <span class="sm mut nw"><code>${esc(t.id)}</code></span>
    </div>
    <div class="grab-route">${routeTxt} <span class="sm mut">· ${esc(t.gpus || 1)} 卡 · ${esc(t.holder || "—")}</span></div>
    ${userNoteHtml}
    <div class="sm mut grab-meta">${esc(timeMeta)}${noteTxt ? ` · ${esc(noteTxt)}` : ""}${followupHtml}${newSrvLink}</div>
    ${evidenceHtml}${actsHtml}${editBox}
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
