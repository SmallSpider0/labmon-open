/* ---------- 目标池自动抢卡：状态入口、管理抽屉、创建向导与异常善后（见 fleetgrab.py / fleetops.py，#1098） ---------- */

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
  get target_pool()     { return t("admin.grab_tpl_target_pool"); },
  get source_clone()    { return t("admin.grab_tpl_source_clone"); },
  get source_job()      { return t("common.grab_tpl_source_job"); },
  get holder_clone()    { return t("admin.grab_tpl_holder_clone"); },
  get source_rebuild()  { return t("admin.grab_tpl_source_clone"); },
  get holder_rebuild()  { return t("admin.grab_tpl_holder_clone"); },
  get missing()         { return t("admin.grab_tpl_missing"); },
  get missing_pool_id() { return t("admin.grab_tpl_missing_pool_id"); },
  get multi_role()      { return t("admin.grab_tpl_multi_role"); },
};

const grabSemiSep = () => (langResolved() === "en" ? "; " : "；");
const grabParen = s => (langResolved() === "en" ? ` (${s})` : `（${s}）`);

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
  focusId: "",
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
function grabRouteSummary(task, {compact = false, includeSpec = false} = {}) {
  const targets = grabTaskTargets(task);
  const mt = task?.matched_target && task.matched_target.pool ? task.matched_target : null;
  const fullSeq = targets.map((item, i) => `#${i + 1} ${item.pool}`).join(" → ");
  if (mt) {
    const tier = Number(mt.tier) || Math.max(1, targets.findIndex(x => x.pool === mt.pool) + 1);
    const sp = includeSpec && mt.spec ? ` · ${specName(mt.pool, mt.spec)}` : "";
    const multi = targets.length > 1;
    const text = multi ? t("admin.grab_route_hit_text", {tier, pool: mt.pool, sp}) : `${mt.pool}${sp}`;
    const html = multi
      ? `<span class="badge b-ok grab-hit-tag">${esc(t("admin.grab_route_hit_tag", {tier}))}</span> <b>${esc(mt.pool)}</b>${esc(sp)}`
      : `<b>${esc(mt.pool)}</b>${esc(sp)}`;
    const tipText = multi
      ? t("admin.grab_route_hit_tip", {tier, pool: mt.pool, seq: fullSeq})
      : t("admin.grab_route_target_tip", {pool: mt.pool});
    return {text, html, tipText, matched: true, targets};
  }
  if (!targets.length) return {text: "—", html: "—", tipText: "", matched: false, targets};
  if (targets.length === 1) {
    const one = targets[0];
    const sp = includeSpec && one.spec ? ` · ${specName(one.pool, one.spec)}` : "";
    return {
      text: `${one.pool}${sp}`,
      html: `<b>${esc(one.pool)}</b>${esc(sp)}`,
      tipText: t("admin.grab_route_target_tip", {pool: one.pool}),
      matched: false,
      targets,
    };
  }
  if (compact) {
    const text = t("admin.grab_route_compact", {pool: targets[0].pool, n: targets.length});
    return {text, html: esc(text), tipText: t("admin.grab_route_prio_tip", {seq: fullSeq}), matched: false, targets};
  }
  const text = targets.map(item => item.pool + (includeSpec && item.spec ? grabParen(specName(item.pool, item.spec)) : "")).join(" → ");
  const html = targets.map((item, i) => {
    const sp = includeSpec && item.spec ? `<span class="sm mut">${esc(grabParen(specName(item.pool, item.spec)))}</span>` : "";
    return `${i === 0 ? `<b>${esc(item.pool)}</b>` : esc(item.pool)}${sp}`;
  }).join(`<span class="mut"> → </span>`);
  return {text, html, tipText: t("admin.grab_route_prio_tip", {seq: fullSeq}), matched: false, targets};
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
  if (!x) return {ok: false, reason: t("admin.grab_elg_not_found"), existing: null};
  const existing = grabTaskForSrv(x.id);
  if (existing) {
    const st = GRAB_STATUS[existing.status]?.label || existing.status;
    return {ok: false, existing, reason: t("admin.grab_elg_active", {id: existing.id, status: st})};
  }
  if (borrowOf(x)) return {ok: false, existing: null, reason: t("admin.grab_elg_borrowed")};
  if (isPromotedSrv(x)) return {ok: false, existing: null, reason: t("admin.grab_elg_promoted")};
  const h = hostForSrv(x);
  if (h?.pool_id) return {ok: false, existing: null, reason: t("admin.grab_elg_pool_member")};
  if (h?.caps) {
    const sup = hostSupports(h, "platform_grab");
    if (!sup.ok) return {ok: false, existing: null, reason: sup.why || t("admin.grab_elg_unsupported")};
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
  if (s == null) return t("admin.grab_cd_none");
  if (s <= 0) return t("admin.grab_cd_due");
  const m = Math.floor(s / 60), r = s % 60;
  return m > 0 ? t("admin.grab_cd_ms", {m, s: r < 10 ? "0" + r : r}) : t("admin.grab_cd_s", {s: r});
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
      el.textContent = t("admin.grab_next_check", {val: grabCountdownText()});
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
    const stLbl = cur ? (GRAB_STATUS[cur.status]?.label || cur.status) : t("admin.grab_st_ended_or_cancelled");
    GRAB.edit = null;
    GRAB.msg = t("admin.grab_edit_exited_status", {id: tid, status: stLbl});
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
    GRAB.err = t("admin.grab_load_err", {err: e.message || e});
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
  GRAB.focusId = "";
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
    waitN ? t("admin.grab_cnt_waiting", {n: waitN}) : "",
    runN ? t("admin.grab_cnt_running", {n: runN}) : "",
    pausedN ? t("admin.grab_cnt_paused", {n: pausedN}) : "",
    attN ? t("admin.grab_cnt_attention_long", {n: attN}) : "",
    corrupt ? t("admin.grab_state_corrupt") : "",
  ].filter(Boolean);
  const hint = parts.length
    ? t("admin.grab_ops_hint_active", {parts: parts.join(" · ")})
    : t("admin.grab_ops_hint_idle");
  const badge = attN > 0 || corrupt
    ? `<span class="ct bad">${corrupt ? "!" : attN}</span>`
    : activeN > 0 ? `<span class="mut">${activeN}</span>` : "";
  return `<button type="button" class="btn" id="fleet-grab-btn" data-drw="${DH.grab()}" ${tip(hint)}>${icon("zap")}${esc(t("common.auto_grab"))}${badge ? " " + badge : ""}${dotClr ? `<span class="cdot" style="background:${dotClr}"></span>` : ""}</button>`;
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
    return chip("b-bad", t("admin.grab_chip_cleanup_tip", {route: routeTip}), t("admin.grab_chip_cleanup"));
  }
  if (st === "needs_reconcile") {
    return chip("b-bad", t("admin.grab_chip_reconcile_tip", {route: routeTip}), t("admin.grab_chip_reconcile"));
  }
  if (st === "tripped") {
    return chip("b-bad", t("admin.grab_chip_tripped_tip", {route: routeTip}), t("admin.grab_chip_paused"));
  }
  if (GRAB_EXEC_SET.has(st)) {
    const execTxt = rt.matched ? ` · ${rt.text}` : target;
    return chip("b-warn", t("admin.grab_chip_exec_tip", {status: GRAB_STATUS[st]?.label || st, route: routeTip}), t("admin.grab_chip_exec", {target: execTxt}));
  }
  if (st === "waiting") {
    const up = !!gt.parent_task_id;
    const lbl = up ? t("admin.grab_chip_upgrade", {target}) : t("admin.grab_chip_waiting", {target});
    const hint = up
      ? t("admin.grab_chip_upgrade_tip", {parent: gt.parent_task_id, id: gt.id, route: routeTip})
      : t("admin.grab_chip_waiting_tip", {id: gt.id, route: routeTip});
    return chip("b-ok", hint, lbl);
  }
  return chip("b-mute", t("admin.grab_chip_paused_tip", {id: gt.id, route: routeTip}), t("admin.grab_chip_paused_route", {target}));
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
  if (!/^\d+$/.test(s)) return {val: null, err: t("admin.grab_err_int_range", {label, lo, hi})};
  const n = Number(s);
  if (n < lo || n > hi) return {val: null, err: t("admin.grab_err_between", {label, lo, hi})};
  return {val: n, err: ""};
}

function grabCheckPriority(raw) {
  const s = String(raw ?? "").trim();
  if (s === "") return {val: 50, err: ""};
  const r = grabParseIntInRange(s, t("admin.grab_lbl_priority"), GRAB_MIN_PRIO, GRAB_MAX_PRIO);
  return r.err ? {val: null, err: t("admin.grab_err_priority", {lo: GRAB_MIN_PRIO, hi: GRAB_MAX_PRIO})} : r;
}

function grabCheckWaitHours(raw, infinite) {
  if (infinite) return {val: 0, err: ""};
  const r = grabParseIntInRange(raw, t("admin.grab_lbl_wait_h"), GRAB_MIN_WAIT_H, GRAB_MAX_WAIT_H);
  return r.err ? {val: null, err: t("admin.grab_err_wait_h", {lo: GRAB_MIN_WAIT_H, hi: GRAB_MAX_WAIT_H})} : r;
}

function grabCheckPollSec(raw) {
  const sec = grabIntervalParseSec(raw);
  if (!Number.isFinite(sec)) {
    return {sec: null, bad: ["interval_s"], errs: [t("colab.val_grab_interval", {min: GRAB_INTERVAL_MIN_S, max: GRAB_INTERVAL_MAX_S})]};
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
    const rDw = grabParseIntInRange(dwRaw, t("admin.grab_lbl_default_wait"), GRAB_MIN_WAIT_H, GRAB_MAX_WAIT_H);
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
  if (hint) { hint.textContent = errs.join(grabSemiSep()); hint.hidden = !errs.length; }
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
    ? `<option value="${esc(selectedPool)}" selected>${esc(t("admin.grab_opt_unconfirmed", {val: selectedPool}))}</option>`
    : "";
  return missOpt + avail.map(([p, info]) => {
    const av = info.exhausted ? t("admin.grab_pool_exhausted") : info.avail_gpus != null ? t("admin.grab_pool_avail", {n: info.avail_gpus}) : t("admin.grab_pool_unknown");
    const tpl = info.has_template ? t("admin.grab_pool_has_tpl") : t("admin.grab_pool_rebuild");
    const scope = info.private ? t("admin.grab_pool_priv") : t("admin.grab_pool_pub");
    return `<option value="${esc(p)}"${selectedPool === p ? " selected" : ""}>${esc(t("admin.grab_pool_opt", {pool: p, scope, av, tpl}))}</option>`;
  }).join("");
}

function grabSpecOptionsHtml(specs, selectedSpec) {
  const list = specs || [];
  const hasSel = !selectedSpec || list.some(sp => sp.specificationId === selectedSpec);
  const missOpt = !hasSel
    ? `<option value="${esc(selectedSpec)}" selected>${esc(t("admin.grab_opt_unconfirmed", {val: selectedSpec}))}</option>`
    : "";
  return `<option value="">${esc(t("admin.grab_spec_auto"))}</option>` + missOpt + list.map(sp => {
    const nm = sp.specificationName || sp.specificationId;
    const q = sp.queueNum != null ? t("admin.grab_spec_queue", {n: sp.queueNum}) : "";
    return `<option value="${esc(sp.specificationId)}"${selectedSpec === sp.specificationId ? " selected" : ""}>${esc(t("admin.grab_spec_opt", {name: nm, avail: sp.quantityAvailable ?? "—", total: sp.specificationAmount ?? "—", q}))}</option>`;
  }).join("");
}

function grabValidateTargets(targets, {mode = "open", sid = "", source_pool = ""} = {}) {
  const list = targets || [];
  if (!list.length || !list[0]?.pool) return t("admin.grab_err_pick_pool");
  if (list.length > GRAB_MAX_TARGETS) return t("admin.grab_err_max_targets", {n: GRAB_MAX_TARGETS});
  const seen = new Set();
  for (let i = 0; i < list.length; i++) {
    const p = String(list[i]?.pool || "").trim();
    if (!p) return t("admin.grab_err_pick_tier_pool", {n: i + 1});
    if (seen.has(p)) return t("admin.grab_err_dup_pool", {pool: p});
    seen.add(p);
  }
  if (mode === "migrate") {
    const srcPool = (sid ? srvById(sid)?.pool : "") || source_pool || "";
    if (srcPool && list.some(t => t.pool === srcPool)) {
      return t("admin.grab_err_src_in_targets", {src: sid || t("admin.grab_src_fallback"), pool: srcPool});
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
  if (!W) return t("admin.grab_err_wiz_closed");
  grabWizSyncLegacy(W);
  const targets = W.targets || [];
  const tErr = grabValidateTargets(targets, {mode: W.mode, sid: W.sid});
  if (tErr) return tErr;
  if (W.mode === "migrate") {
    if (!W.sid) return t("admin.grab_err_pick_src");
    const s = srvById(W.sid);
    if (!s) return t("admin.grab_err_src_missing", {id: W.sid});
    const elg = grabSourceEligibility(s);
    if (!elg.ok) return elg.reason;
  } else {
    const h = String(W.holder || "").trim();
    if (!h || !NAME_RE.test(h)) return t("admin.grab_err_holder_invalid");
    const g = String(W.gpus ?? "").trim();
    if (!/^\d+$/.test(g) || Number(g) < 1 || Number(g) > 64) return t("admin.grab_err_gpus_range");
  }
  const pChk = grabCheckPriority(W.priority);
  if (pChk.err) return pChk.err;
  const wChk = grabCheckWaitHours(W.wait_h, W.infinite);
  if (wChk.err) return wChk.err;
  if (includePreview && W.pv && (W.pv.can_create === false || !!W.pv.block_code)) {
    return W.pv.block_reason || t("admin.grab_err_no_template_all");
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
        ? t("admin.grab_msg_idempotent", {id: tid})
        : t("admin.grab_msg_created", {id: tid});
    } catch (e) {
      if (GWIZ === W) { W.busy = false; W.err = e.message || String(e); }
    }
    return render(false);
  }
  if (act === "cfg-save") {
    if (!canOps() || GRAB.cfgBusy) return;
    const {body, errs} = grabCheckCfg();
    if (!body) { GRAB.cfgErr = errs.join(grabSemiSep()) || null; return render("keep"); }
    GRAB.cfgBusy = true; GRAB.cfgErr = null; GRAB.cfgMsg = null; render("keep");
    try {
      const j = await grabPost("settings", body);
      if (j.grab) grabApplyView(j.grab);
      GRAB.cfgDraft = null;
      GRAB.cfgMsg = t("admin.grab_msg_cfg_saved", {interval: axisFmtSec(j.settings?.interval_s ?? body.interval_s)});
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
      GRAB.msg = act === "pause-all" ? t("admin.grab_msg_paused_all", {n: okN}) : t("admin.grab_msg_resumed_all", {n: okN});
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
      GRAB.msg = act === "pause" ? t("admin.grab_msg_paused_one", {id: tid})
        : act === "resume" ? t("admin.grab_msg_resumed_one", {id: tid})
        : act === "cancel" ? t("admin.grab_msg_cancelled_one", {id: tid})
        : act === "reconcile" ? t("admin.grab_msg_reconcile_one", {id: tid})
        : t("admin.grab_msg_resolve_one", {id: tid});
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
  if (!E) return t("admin.grab_err_edit_closed");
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
  const parts = [t("admin.grab_edit_sum_poll", {val: Number.isFinite(sec) ? axisFmtSec(sec) : "—"})];
  if (E.mode === "migrate") parts.push(E.force_stop ? t("admin.grab_edit_sum_force_on") : t("admin.grab_edit_sum_force_off"));
  if ((E.targets || []).length > 1) parts.push(E.continue_upgrade ? t("admin.grab_edit_sum_up_on") : t("admin.grab_edit_sum_up_off"));
  const note = String(E.note || "").trim();
  if (note) parts.push(t("admin.grab_edit_sum_note", {note: note.length > 16 ? note.slice(0, 16) + "…" : note}));
  return t("admin.grab_edit_sum_wrap", {parts: parts.join(" · ")});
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
      GRAB.msg = t("admin.grab_msg_edit_uneditable", {id: E.id});
    } else {
      GRAB.edit = grabInitEdit(cur);
      GRAB.msg = t("admin.grab_msg_edit_reloaded", {id: cur.id});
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
      GRAB.msg = j.msg || t("admin.grab_msg_edit_saved", {id: E.id});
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
  const lcTxt = lcTs ? t("admin.grab_last_check", {ts: lcTs, note: lc.note ? " · " + lc.note : ""}) : t("admin.grab_last_check_none");
  const dis = !ops || GRAB.cfgBusy ? " disabled" : "";
  const batchBtns = ops ? [
    c.waiting > 0 ? `<button type="button" class="btn mini-btn" data-grab="pause-all" ${GRAB.busy ? "disabled" : ""} ${tip(t("admin.grab_pause_all_tip"))}>${icon("pause")}${esc(t("admin.grab_pause_all"))}</button>` : "",
    c.paused > 0 ? `<button type="button" class="btn mini-btn" data-grab="resume-all" ${GRAB.busy ? "disabled" : ""} ${tip(t("admin.grab_resume_all_tip"))}>${icon("play")}${esc(t("admin.grab_resume_all"))}</button>` : "",
  ].filter(Boolean).join("") : "";
  const numFld = (k, label, lo, hi, tipTxt = "") => `<label for="grab-cfg-${k}" ${tipTxt ? tip(tipTxt) : ""}>${label}<input id="grab-cfg-${k}" class="fld-in ao-in" type="number" inputmode="numeric" min="${lo}" max="${hi}" step="1" data-grab-cfg="${k}" value="${esc(dr[k] ?? "")}" aria-invalid="${bad.includes(k)}"${dis}></label>`;
  const cfgOpen = !!(GRAB.cfgOpen || GRAB.cfgDraft || GRAB.cfgErr || GRAB.cfgMsg);
  const cfgSum = t("admin.grab_cfg_sum", {interval: axisFmtSec(cur.interval_s), wait: cur.default_wait_h ? cur.default_wait_h + "h" : t("admin.grab_inf_short")});
  const axSec = grabIntervalParseSec(dr.interval_s);
  const axisHtml = renderGrabIntervalAxis({
    kind: "fleet-grab",
    id: "fgrab-ax",
    val: Number.isFinite(axSec) ? axSec : cur.interval_s,
    headerLeft: t("colab.gd_axis_hdr"),
    ariaLabel: t("admin.grab_axis_aria"),
    disabled: !ops || GRAB.cfgBusy,
  });
  return `<section class="ao-sec grab-bar-sec" id="grab-settings">
    <div class="grab-status-bar">
      <div class="ao-tags">
        <span class="badge ${c.waiting ? "b-ok" : "b-mute"}">${esc(t("admin.grab_cnt_waiting", {n: c.waiting || 0}))}</span>
        ${c.running ? `<span class="badge b-warn">${esc(t("admin.grab_cnt_running", {n: c.running}))}</span>` : ""}
        ${c.paused ? `<span class="badge b-mute">${esc(t("admin.grab_cnt_paused", {n: c.paused}))}</span>` : ""}
        ${c.attention ? `<span class="badge b-bad">${esc(t("admin.grab_cnt_attention_short", {n: c.attention}))}</span>` : ""}
        <span class="chip" data-grab-cd>${esc(t("admin.grab_next_check", {val: grabCountdownText(v)}))}</span>
      </div>
      <div class="row wrap" style="gap:6px">${batchBtns}${LIVE ? `<button type="button" class="btn mini-btn" data-grab="refresh" ${GRAB.loading ? "disabled" : ""}>${icon("renew")}${esc(GRAB.loading ? t("common.lt_refreshing") : t("common.refresh"))}</button>` : ""}</div>
    </div>
    <details class="dfold grab-cfg-fold" data-grabcfgfold${cfgOpen ? " open" : ""}>
      <summary class="sm">${esc(cfgSum)}</summary>
      <div class="sm mut" style="margin-top:6px">${esc(t("admin.grab_cfg_shared_note", {last: lcTxt}))}</div>
      ${axisHtml}
      <div class="sm mut grab-axis-note">${esc(t("admin.grab_axis_note"))}</div>
      <div class="ao-gd-bar" style="margin-top:4px">
        <div class="ao-grid">
          ${numFld("interval_s", esc(t("colab.gd_int_lbl")), GRAB_INTERVAL_MIN_S, GRAB_INTERVAL_MAX_S, t("admin.grab_cfg_int_tip"))}
          ${numFld("default_wait_h", esc(t("admin.grab_cfg_dw_lbl")), 0, 720, t("admin.grab_cfg_dw_tip"))}
        </div>
        ${ops ? `<div class="ao-gd-acts"><button type="button" class="btn" data-grab="cfg-reset" ${!GRAB.cfgDraft || GRAB.cfgBusy ? "disabled" : ""}>${esc(t("member.acct_sec_ops_reset_go"))}</button><button type="button" class="btn pri" data-grab="cfg-save" ${!body || GRAB.cfgBusy ? "disabled" : ""}>${esc(GRAB.cfgBusy ? t("common.saving") : t("admin.grab_cfg_save"))}</button></div>` : ""}
      </div>
      <div class="rn-err" data-grab-cfghint role="status"${errs.length ? "" : " hidden"}>${esc(errs.join(grabSemiSep()))}</div>
      ${GRAB.cfgErr ? `<div class="rn-err" role="alert">${esc(GRAB.cfgErr)}</div>` : ""}
      ${GRAB.cfgMsg ? `<div class="rn-state" role="status">${esc(GRAB.cfgMsg)}</div>` : ""}
      ${!ops ? `<div class="sm mut" style="margin-top:6px">${opsNote()}</div>` : ""}
    </details>
  </section>`;
}

function grabAdvSummary(W) {
  const targets = W.targets || [];
  const chosenSpecs = targets.filter(t => t?.spec);
  let specTxt = t("admin.grab_adv_spec_auto");
  if (chosenSpecs.length === 1 && targets.length === 1) {
    specTxt = t("admin.grab_adv_spec_one", {spec: specName(chosenSpecs[0].pool, chosenSpecs[0].spec) || chosenSpecs[0].spec});
  } else if (chosenSpecs.length > 0) {
    specTxt = t("admin.grab_adv_spec_n", {n: chosenSpecs.length});
  }
  const waitTxt = W.infinite ? t("admin.grab_wait_inf") : t("admin.grab_adv_wait_h", {h: W.wait_h || 48});
  const prioRaw = String(W.priority ?? "").trim();
  const prioTxt = `P${prioRaw === "" ? 50 : prioRaw}`;
  return t("admin.grab_adv_sum_wrap", {spec: specTxt, wait: waitTxt, prio: prioTxt});
}

function grabPreviewHtml(W) {
  if (W.pvBusy) return `<div class="sm mut" style="margin-top:8px">${esc(t("admin.grab_pv_busy"))}</div>`;
  if (!LIVE || W.pvOffline) return `<div class="sm mut" style="margin-top:8px">${esc(t("admin.grab_pv_offline"))}</div>`;
  if (W.pvErr) return `<div class="rn-err" style="margin-top:8px">${esc(W.pvErr)}</div>`;
  if (!W.pv) return "";
  const pv = W.pv, checks = Array.isArray(pv.target_checks) ? pv.target_checks : null;
  if (checks && checks.length) {
    const blocked = pv.can_create === false || !!pv.block_code;
    const anyReady = checks.some(c => c.ok);
    const colon = langResolved() === "en" ? ": " : "：";
    const rows = checks.map(tc => {
      const codes = Array.isArray(tc.reason_codes) ? tc.reason_codes : null;
      const hasCode = c => !!codes && codes.includes(c);
      let stateTxt = "", mark = "•", cls = "warn";
      if (!tc.template_ok || hasCode("no_template")) {
        mark = "✕"; cls = "err"; stateTxt = t("admin.grab_pv_no_tpl");
      } else if (tc.ok) {
        mark = "✓"; cls = "ok";
        const avTxt = tc.free_gpus != null ? t("admin.grab_pv_free_n", {n: tc.free_gpus}) : t("admin.grab_pv_free");
        stateTxt = t("admin.grab_pv_ready", {avail: avTxt});
      } else if ((codes ? hasCode("unknown_free") : !!tc.unknown_free)
        && !(codes ? hasCode("quota") : tc.quota?.ok === false)
        && !hasCode("pending_cleanup")) {
        stateTxt = t("admin.grab_pv_unknown");
      } else {
        const whyShort = (codes ? hasCode("exhausted") : !!tc.exhausted) ? t("admin.grab_pv_full")
          : (codes ? hasCode("quota") : !tc.quota?.ok) ? t("admin.grab_pv_quota_full")
          : (tc.reasons?.[0] || t("admin.grab_pv_unavail"));
        stateTxt = t("admin.grab_pv_wait_why", {why: whyShort});
      }
      const spTxt = tc.resolved_spec_name ? ` · ${tc.resolved_spec_name}` : "";
      const tipDetail = tc.reasons?.length ? tc.reasons.join(grabSemiSep()) : (tc.quota?.note || "");
      return `<li class="grab-pv-item" ${tipDetail ? tip(tipDetail) : ""}><span class="i ${cls}">${mark}</span><span><b>#${tc.tier} ${esc(tc.pool)}</b>${esc(spTxt)}${colon}${esc(stateTxt)}</span></li>`;
    }).join("");
    const headTxt = blocked
      ? (pv.block_reason || t("admin.grab_pv_blocked_all"))
      : anyReady ? t("admin.grab_pv_ok_ready")
      : t("admin.grab_pv_ok_wait");
    return `<div class="wz-ok${blocked || !anyReady ? " warn" : ""}" style="margin-top:8px">
      <span class="i ${blocked ? "err" : "ok"}">${blocked ? "!" : "✓"}</span>
      <div class="grab-pv-body"><div>${esc(headTxt)}</div><ul class="grab-pv-list">${rows}</ul></div>
    </div>`;
  }
  const q = pv.quota || {};
  const tplTxt = GRAB_TPL_LABEL[pv.template_source] || pv.template_source || "—";
  const risks = (pv.risks || []).map(r => `<li>${esc(r)}</li>`).join("");
  const tplErr = pv.template_error ? grabParen(esc(pv.template_error)) : "";
  return `<div class="wz-ok${!q.ok || !pv.template_ok ? " warn" : ""}" style="margin-top:8px">
    <span class="i ${q.ok && pv.template_ok ? "ok" : "err"}">${q.ok && pv.template_ok ? "✓" : "!"}</span>
    <span>${t("admin.grab_pv_legacy", {tpl: `<b>${esc(tplTxt)}</b>`, err: tplErr, quota: esc(q.note || "—")})}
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
    const label = t("admin.grab_wiz_src_opt", {
      holder: s.holder,
      id: s.id,
      pool: s.pool || t("admin.grab_wiz_src_unpooled"),
      gpus: s.gpus || 1,
      reason: elg.ok ? "" : " — " + elg.reason,
    });
    return `<option value="${esc(s.id)}"${W.sid === s.id ? " selected" : ""}${elg.ok ? "" : " disabled"}>${esc(label)}</option>`;
  }).join("");

  let modeFields = "";
  if (isMig) {
    const srcInfo = src
      ? `<div class="sm mut grab-src-meta">${t("admin.grab_wiz_src_meta", {holder: `<b>${esc(src.holder)}</b>`, pool: esc(src.pool || "—"), gpus: esc(src.gpus || 1), badge: fBadge(src)})}</div>`
      : `<div class="sm mut">${esc(t("admin.grab_wiz_no_src"))}</div>`;
    modeFields = `<div class="grab-fld">
        <label for="gw-sid">${esc(t("admin.grab_lbl_src_srv"))}</label>
        <select id="gw-sid" class="fld-in wide" data-gw="sid">${srcOpts || `<option value="">${esc(t("admin.grab_opt_no_src"))}</option>`}</select>
        ${srcInfo}
      </div>`;
  } else {
    const holderOpts = ppl.map(n => `<option value="${esc(n)}"${W.holder === n ? " selected" : ""}>${esc(n)}</option>`).join("");
    const ch = gpuChoices(spAmt);
    const gpuChips = ch.map(n => `<button type="button" class="wq${Number(W.gpus) === n ? " on" : ""}" data-grab="wiz-gpu" data-val="${n}">${esc(t("admin.grab_gpu_n", {n}))}</button>`).join("");
    modeFields = `<div class="ao-grid grab-open-grid">
        <label for="gw-holder">${esc(t("admin.grab_lbl_holder"))}<select id="gw-holder" class="fld-in" data-gw="holder">${holderOpts || `<option value="">${esc(t("admin.grab_opt_no_people"))}</option>`}</select></label>
        <div class="grab-gpu-fld">
          <label for="gw-gpus">${esc(t("admin.grab_lbl_gpu_cnt"))}<input id="gw-gpus" class="fld-in ao-in" type="number" inputmode="numeric" min="1" max="${spAmt || 64}" step="1" data-gw="gpus" value="${esc(W.gpus ?? 1)}"></label>
          <div class="wqs">${gpuChips}</div>
        </div>
      </div>`;
  }

  const multiTier = targets.length > 1;
  const tierRowsHtml = targets.map((item, idx) => {
    const avail = grabAvailablePools(W, idx);
    const opts = grabPoolOptionsHtml(avail, item.pool);
    const tag = multiTier
      ? `<span class="chip grab-tier-tag">${esc(idx === 0 ? t("admin.grab_tier_pri") : t("admin.grab_tier_alt", {n: idx + 1}))}</span>`
      : "";
    const acts = multiTier
      ? `<div class="grab-tier-acts">
          <button type="button" class="btn mini-btn" data-grab="wiz-tier-up" data-idx="${idx}" ${idx === 0 ? "disabled" : ""} ${tip(t("admin.grab_tier_up_tip"))}>↑</button>
          <button type="button" class="btn mini-btn" data-grab="wiz-tier-down" data-idx="${idx}" ${idx === targets.length - 1 ? "disabled" : ""} ${tip(t("admin.grab_tier_down_tip"))}>↓</button>
          <button type="button" class="btn mini-btn danger" data-grab="wiz-tier-del" data-idx="${idx}" ${tip(t("admin.grab_tier_rm_backup_tip"))}>×</button>
        </div>`
      : "";
    return `<div class="grab-tier-row" data-tier-idx="${idx}">
      ${tag}
      <select id="gw-pool-${idx}" class="fld-in" data-gw="tier_pool" data-idx="${idx}" aria-label="${esc(t("admin.grab_tier_pool_aria", {n: idx + 1}))}">${opts || `<option value="">${esc(t("admin.grab_opt_no_pool"))}</option>`}</select>
      ${acts}
    </div>`;
  }).join("");
  const canAddMore = targets.length < GRAB_MAX_TARGETS && grabAvailablePools(W).length > 0;
  const upgradeRow = multiTier
    ? `<label class="pop-ck grab-up-ck"><input type="checkbox" id="gw-upgrade" data-gw="continue_upgrade"${W.continue_upgrade ? " checked" : ""}> ${esc(t("admin.grab_wiz_upgrade_lbl"))} <span class="sm mut">${esc(t("admin.grab_wiz_upgrade_hint"))}</span></label>`
    : "";
  const tierSecHtml = `<div class="grab-fld" style="margin-top:8px">
    <div class="grab-tiers-hd">
      <label for="gw-pool-0">${esc(multiTier ? t("admin.grab_wiz_tiers_multi_lbl") : t("admin.grab_lbl_target_pool"))}</label>
      ${multiTier ? `<span class="sm mut">${esc(t("admin.grab_wiz_tier_cnt", {cur: targets.length, max: GRAB_MAX_TARGETS}))}</span>` : ""}
    </div>
    <div class="grab-tiers">${tierRowsHtml}</div>
    <div class="row wrap" style="gap:8px;align-items:center;margin-top:2px">
      <button type="button" class="btn mini-btn" data-grab="wiz-tier-add" ${canAddMore ? "" : "disabled"} ${tip(targets.length >= GRAB_MAX_TARGETS ? t("admin.grab_wiz_add_tier_max_tip", {n: GRAB_MAX_TARGETS}) : t("admin.grab_wiz_add_tier_tip"))}>${esc(t("admin.grab_wiz_add_tier_btn"))}</button>
      ${!canAddMore && targets.length < GRAB_MAX_TARGETS ? `<span class="sm mut">${esc(t("admin.grab_wiz_all_pools_used"))}</span>` : ""}
    </div>
    ${upgradeRow}
  </div>`;

  const specFieldsHtml = targets.map((item, idx) => {
    const specs = poolMap.get(item.pool)?.specs || [];
    const specOpts = grabSpecOptionsHtml(specs, item.spec);
    const lbl = multiTier
      ? t("admin.grab_wiz_spec_tier_lbl", {n: idx + 1, pool: item.pool || t("admin.grab_fallback_pool")})
      : t("admin.grab_wiz_spec_lbl");
    return `<label for="gw-spec-${idx}">${esc(lbl)}<select id="gw-spec-${idx}" class="fld-in" data-gw="tier_spec" data-idx="${idx}">${specOpts}</select></label>`;
  }).join("");

  const waitChips = [[24, t("colab.gd_wait_h", {h: 24})], [48, t("colab.gd_wait_h", {h: 48})], [72, t("colab.gd_wait_h", {h: 72})], [168, t("common.tl_win_week")]].map(([h, lbl]) =>
    `<button type="button" class="wq${!W.infinite && Number(W.wait_h) === h ? " on" : ""}" data-grab="wiz-wait" data-val="${h}">${esc(lbl)}</button>`
  ).join("") + `<button type="button" class="wq${W.infinite ? " on" : ""}" data-grab="wiz-wait" data-val="inf">${esc(t("admin.grab_wait_inf"))}</button>`;

  const advBox = `<details class="dfold grab-adv" data-gwadv${W.advOpen ? " open" : ""}>
    <summary class="sm">${esc(grabAdvSummary(W))}</summary>
    <div class="grab-adv-body">
      <div class="ao-grid">${specFieldsHtml}</div>
      <div class="ao-grid grab-open-grid" style="margin-top:8px">
        <div class="grab-gpu-fld">
          <label for="gw-wait">${esc(t("admin.grab_lbl_wait_h_unit"))}<input id="gw-wait" class="fld-in ao-in" type="number" inputmode="numeric" min="1" max="720" step="1" data-gw="wait_h" value="${esc(W.wait_h ?? 48)}"${W.infinite ? " disabled" : ""}></label>
          <div class="wqs">${waitChips}</div>
        </div>
        <label for="gw-prio" ${tip(t("admin.grab_wiz_prio_tip"))}>${esc(t("admin.grab_wiz_prio_lbl"))}<input id="gw-prio" class="fld-in ao-in" type="number" inputmode="numeric" min="0" max="9999" step="1" data-gw="priority" value="${esc(W.priority === 0 ? "0" : (W.priority ?? 50))}"></label>
      </div>
    </div>
  </details>`;

  const forceBox = isMig ? `<div class="rk-need" style="margin-top:10px">
    <div class="sm"><b>${esc(t("admin.grab_wiz_policy_head"))}</b>${esc(t("admin.grab_wiz_policy_body"))}</div>
    <label class="pop-ck" style="margin-top:6px"><input type="checkbox" id="gw-force" data-gw="force_ack"${W.force_ack ? " checked" : ""}> ${esc(t("admin.grab_wiz_force_lbl"))}</label>
    <div class="sm mut" style="margin-top:4px">${esc(t("admin.grab_wiz_force_note"))}</div>
  </div>` : "";

  const pvHtml = grabPreviewHtml(W);
  const why = grabWizValidate();
  return `<section class="ao-sec grab-wiz" id="grab-wizard">
    <div class="ao-sec-hd">
      <b>${esc(t("admin.grab_wiz_title"))}</b>
      <div class="seg" role="group" aria-label="${esc(t("admin.grab_wiz_mode_aria"))}">
        <button type="button" class="btn mini-btn${isMig ? " pri" : ""}" data-grab="wiz-mode" data-mode="migrate">${esc(t("admin.grab_mode_migrate"))}</button>
        <button type="button" class="btn mini-btn${!isMig ? " pri" : ""}" data-grab="wiz-mode" data-mode="open">${esc(t("admin.grab_mode_open"))}</button>
      </div>
    </div>
    ${modeFields}
    ${tierSecHtml}
    ${advBox}
    ${forceBox}
    ${pvHtml}
    ${W.err ? `<div class="rn-err" role="alert" style="margin-top:8px">${esc(W.err)}</div>` : ""}
    <div class="rn" style="margin-top:10px">
      <button type="button" class="btn pri" data-grab="wiz-submit" ${why || W.busy ? "disabled" : ""}>${esc(W.busy ? t("colab.inv_submitting") : t("admin.grab_wiz_submit"))}</button>
      <button type="button" class="btn" data-grab="wiz-cancel" ${W.busy ? "disabled" : ""}>${esc(t("common.cancel"))}</button>
      ${why ? `<span class="sm" style="color:var(--warn)">${esc(why)}</span>` : ""}
    </div>
  </section>`;
}

function grabResolveOptLabel(task, opt) {
  const act = opt?.action || "";
  const keyMap = {
    retry_stop_old: "admin.grab_res_lbl_retry_stop_old",
    retire_old: "admin.grab_res_lbl_retire_old",
    mark_cleaned: task?.status === "cleanup_failed" ? "admin.grab_res_lbl_mark_cleaned_cleanup" : "admin.grab_res_lbl_mark_cleaned",
    close_verified: "admin.grab_res_lbl_close_verified",
    reset_waiting: "admin.grab_res_lbl_reset_waiting",
  };
  const key = keyMap[act];
  if (langResolved() !== "en") return opt?.label || (key ? t(key) : act);
  return key ? t(key) : (opt?.label || act);
}

function grabResolveConfirmText(task, opt) {
  const act = opt.action;
  const qm = langResolved() === "en" ? "?" : "？";
  const head = `<b>${esc(grabResolveOptLabel(task, opt))}${qm}</b>`;
  const sidCode = `<code>${esc(task.sid || "—")}</code>`;
  if (act === "retry_stop_old") {
    return `${head}<div class="rn-note">${t("admin.grab_resolve_retry_stop_old", {sid: sidCode})}</div>`;
  }
  if (act === "retire_old") {
    return `${head}<div class="rn-note">${t("admin.grab_resolve_retire_old", {sid: sidCode})}</div>`;
  }
  if (act === "reset_waiting") {
    return `${head}<div class="rn-note">${esc(t("admin.grab_resolve_reset_waiting"))}</div>`;
  }
  return `${head}<div class="rn-note">${t("admin.grab_resolve_close_manual", {id: `<code>${esc(task.id)}</code>`})}</div>`;
}

function grabEditFormHtml(task) {
  const E = GRAB.edit;
  if (!canOps() || !E || E.id !== task.id || !GRAB_EDITABLE_SET.has(task.status)) return "";
  const poolMap = new Map(grabKnownPools());
  const targets = E.targets || [];
  const multiTier = targets.length > 1;
  const dis = E.busy ? " disabled" : "";
  const tierRows = targets.map((item, idx) => {
    const avail = grabAvailablePools(E, idx);
    const pOpts = grabPoolOptionsHtml(avail, item.pool);
    const sOpts = grabSpecOptionsHtml(poolMap.get(item.pool)?.specs || [], item.spec);
    const acts = `<div class="grab-tier-acts">
      <button type="button" class="btn mini-btn" data-grab="edit-tier-up" data-idx="${idx}" ${idx === 0 || E.busy ? "disabled" : ""} ${tip(t("admin.grab_tier_up_tip"))}>↑</button>
      <button type="button" class="btn mini-btn" data-grab="edit-tier-down" data-idx="${idx}" ${idx === targets.length - 1 || E.busy ? "disabled" : ""} ${tip(t("admin.grab_tier_down_tip"))}>↓</button>
      <button type="button" class="btn mini-btn danger" data-grab="edit-tier-del" data-idx="${idx}" ${targets.length <= 1 || E.busy ? "disabled" : ""} ${tip(t("admin.grab_edit_del_tier_tip"))}>×</button>
    </div>`;
    return `<div class="grab-edit-tier" data-edit-tier="${idx}">
      <span class="chip grab-tier-tag">${esc(idx === 0 ? t("admin.grab_tier_pri") : t("admin.grab_tier_alt", {n: idx + 1}))}</span>
      <select id="ge-pool-${idx}" class="fld-in" data-ge="tier_pool" data-idx="${idx}" aria-label="${esc(t("admin.grab_tier_pool_aria", {n: idx + 1}))}"${dis}>${pOpts || `<option value="">${esc(t("admin.grab_opt_no_pool"))}</option>`}</select>
      <select id="ge-spec-${idx}" class="fld-in" data-ge="tier_spec" data-idx="${idx}" aria-label="${esc(t("admin.grab_edit_spec_aria", {n: idx + 1}))}"${dis}>${sOpts}</select>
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
  const waitChips = [[24, "24h"], [48, "48h"], [72, "72h"], [168, t("colab.hist_rng_short_7d")]].map(([h, lbl]) =>
    `<button type="button" class="wq${!E.infinite && Number(E.wait_h) === h ? " on" : ""}" data-grab="edit-wait" data-val="${h}"${dis}>${esc(lbl)}</button>`
  ).join("") + `<button type="button" class="wq${E.infinite ? " on" : ""}" data-grab="edit-wait" data-val="inf"${dis}>${esc(t("admin.grab_inf_chip"))}</button>`;
  const err = grabEditValidate(E);
  const pollChk = grabCheckPollSec(E.interval_s);
  const pollErr = pollChk.errs.length > 0;
  const advOpen = !!(E.advOpen || pollErr);
  const edAxSec = pollChk.sec != null ? pollChk.sec : grabCurSettings().interval_s;
  const edAxisHtml = renderGrabIntervalAxis({
    kind: "fleet-grab-edit",
    id: `fgrab-ed-ax-${task.id}`,
    val: edAxSec,
    headerLeft: t("admin.grab_edit_axis_hdr"),
    ariaLabel: t("admin.grab_edit_axis_aria"),
    disabled: !!dis,
  });
  const conflictHtml = (E.conflict || E.stale)
    ? `<div class="rn-err" role="alert">${esc(t("admin.grab_edit_conflict"))}<button type="button" class="btn mini-btn" data-grab="edit-reload" style="margin-left:8px">${esc(t("admin.grab_edit_reload"))}</button></div>`
    : "";
  return `<div class="grab-edit-box" data-grab-edit="${esc(task.id)}">
    <div class="grab-tiers-hd">
      <span class="sm"><b>${esc(t("admin.grab_edit_tiers_hd"))}</b>${grabParen(`${targets.length}/${GRAB_MAX_TARGETS}`)}</span>
      <button type="button" class="btn mini-btn" data-grab="edit-tier-add" ${canAdd && !E.busy ? "" : "disabled"}>${esc(t("admin.grab_edit_add_tier"))}</button>
    </div>
    <div class="grab-tiers">${tierRows}</div>
    ${hasUnconfirmed ? `<div class="sm mut">${esc(t("admin.grab_edit_unconfirmed_note"))}</div>` : ""}
    <div class="grab-edit-grid">
      <label class="sm" for="ge-prio" ${tip(t("admin.grab_edit_prio_tip"))}>${esc(t("admin.grab_edit_prio_lbl"))}
        <input id="ge-prio" class="fld-in ao-in" type="number" inputmode="numeric" min="0" max="9999" step="1" data-ge="priority" value="${esc(E.priority)}"${dis}>
      </label>
      <div class="grab-gpu-fld">
        <div class="grab-edit-wait-row">
          <label class="sm" for="ge-wait">${esc(t("admin.grab_lbl_wait_h_unit"))}
            <input id="ge-wait" class="fld-in ao-in" type="number" inputmode="numeric" min="1" max="720" step="1" data-ge="max_wait_h" value="${esc(E.wait_h)}"${E.infinite || E.busy ? " disabled" : ""}>
          </label>
          <label class="pop-ck grab-edit-inf"><input type="checkbox" id="ge-inf" data-ge="infinite"${E.infinite ? " checked" : ""}${dis}> ${esc(t("admin.grab_wait_inf"))}</label>
        </div>
        <div class="wqs">${waitChips}</div>
      </div>
    </div>
    <details class="dfold grab-adv grab-edit-adv" data-geadv${advOpen ? " open" : ""}>
      <summary class="sm" data-geadv-sum>${esc(grabEditAdvSummary(E))}</summary>
      <div class="grab-edit-adv-body">
        <div class="grab-edit-checks">
          ${E.mode === "migrate" ? `<label class="pop-ck"><input type="checkbox" id="ge-force" data-ge="force_stop"${E.force_stop ? " checked" : ""}${dis}> ${esc(t("admin.grab_edit_force_lbl"))}</label>` : ""}
          ${multiTier ? `<label class="pop-ck"><input type="checkbox" id="ge-upgrade" data-ge="continue_upgrade"${E.continue_upgrade ? " checked" : ""}${dis}> ${esc(t("admin.grab_edit_upgrade_lbl"))}</label>` : ""}
        </div>
        <label class="sm grab-edit-note" for="ge-note">${esc(t("admin.grab_edit_note_lbl"))}
          <input id="ge-note" class="fld-in" type="text" maxlength="200" placeholder="${esc(t("admin.grab_edit_note_ph"))}" data-ge="note" value="${esc(E.note)}"${dis}>
        </label>
        <div class="grab-edit-poll">
          ${edAxisHtml}
          <div class="grab-edit-poll-row">
            <label class="sm" for="ge-interval">${esc(t("colab.gd_int_lbl"))}</label>
            <input id="ge-interval" class="fld-in ao-in" type="number" inputmode="numeric" min="15" max="3600" step="1" aria-label="${esc(t("admin.grab_edit_int_aria"))}" data-ge="interval_s" value="${esc(E.interval_s)}"${dis}>
            <span class="sm mut">${esc(t("admin.grab_edit_int_note"))}</span>
          </div>
        </div>
      </div>
    </details>
    <div class="rn-err" data-grab-edithint role="status"${err ? "" : " hidden"}>${esc(err)}</div>
    ${E.err ? `<div class="rn-err" role="alert">${esc(E.err)}</div>` : ""}
    ${conflictHtml}
    <div class="rn grab-edit-acts">
      <button type="button" class="btn pri mini-btn" data-grab="edit-save" ${err || E.busy ? "disabled" : ""}>${esc(E.busy ? t("common.saving") : t("member.acct_ext_save_edit"))}</button>
      <button type="button" class="btn mini-btn" data-grab="edit-cancel" ${E.busy ? "disabled" : ""}>${esc(t("common.cancel"))}</button>
      ${E.waitChanged && !E.infinite ? `<span class="sm mut">${esc(t("admin.grab_edit_wait_reset_note"))}</span>` : ""}
    </div>
  </div>`;
}

function grabTaskCard(task, {isAttention = false, isHistory = false} = {}) {
  const ops = canOps();
  const stInfo = GRAB_STATUS[task.status] || {label: task.status || t("disk.tm_legend_unk"), cls: "b-mute"};
  const prio = grabPrio(task);
  const modeTxt = task.mode === "migrate" ? t("admin.grab_mode_migrate") : t("admin.grab_mode_open");
  const rt = grabRouteSummary(task, {includeSpec: true});
  const routeTxt = task.mode === "migrate"
    ? `<b>${esc(task.sid || "—")}</b>${grabParen(esc(task.source_pool || "—"))} → <span ${rt.tipText ? tip(rt.tipText) : ""}>${rt.html}</span>`
    : `<b>${esc(task.holder || "—")}</b> → <span ${rt.tipText ? tip(rt.tipText) : ""}>${rt.html}</span>`;
  const expTxt = task.expires_at ? t("admin.grab_card_exp", {ts: tsNear(task.expires_at)}) : t("admin.grab_wait_inf");
  const att = task.attempt && typeof task.attempt === "object" ? task.attempt : null;
  const forceBadge = task.force_ack
    ? `<span class="badge b-warn" ${tip(t("admin.grab_card_force_tip", {by: task.force_ack_by ? t("admin.grab_card_force_by", {by: task.force_ack_by}) : "", at: safeTs(task.force_ack_at) ? " · " + safeTs(task.force_ack_at) : ""}))}>${esc(t("admin.grab_card_force_badge"))}</span>`
    : "";
  const upBadge = task.parent_task_id
    ? `<span class="badge b-ok" ${tip(t("admin.grab_card_up_tip", {id: task.parent_task_id}))}>${esc(t("admin.grab_card_up_badge"))}</span>`
    : "";
  const recInfo = task.recovery && typeof task.recovery === "object" ? task.recovery : null;
  const recBadge = recInfo
    ? `<span class="badge b-ok" ${tip(t("admin.grab_card_recovery_tip", {sid: recInfo.sid || "—", tier: recInfo.tier || 2, pool: recInfo.original_pool || "—", live: recInfo.live_source ? t("admin.grab_card_recovery_live") : ""}))}>${esc(t("admin.grab_card_recovery_badge"))}</span>`
    : "";
  const followupHtml = task.followup_task_id
    ? ` · <span class="sm">${t("admin.grab_card_followup", {id: `<code>${esc(task.followup_task_id)}</code>`})}</span>`
    : "";

  let evidenceHtml = "";
  if (task.status === "cleanup_failed") {
    evidenceHtml = `<div class="rn-err" style="margin-top:6px">
      <b>${esc(t("admin.grab_ev_cleanup_head"))}</b>${t("admin.grab_ev_cleanup_body", {new_id: `<code>${esc(att?.new_sid || att?.new_job_id || "—")}</code>`, old_id: `<code>${esc(task.sid || "—")}</code>`, job: esc(task.source_job_id || "—")})}
      ${task.last_err ? `<div class="sm" style="margin-top:4px">${esc(t("admin.grab_ev_reason", {err: task.last_err}))}</div>` : ""}
    </div>`;
  } else if (task.status === "needs_reconcile") {
    const recLine = att?.reconcile_at
      ? `<div class="sm mut" style="margin-top:4px">${esc(t("admin.grab_ev_last_rec", {ts: ts(att.reconcile_at), new_st: att.reconcile_new_state || t("disk.tm_legend_unk"), old_part: att.reconcile_old_state ? t("admin.grab_ev_last_rec_old", {old_st: att.reconcile_old_state}) : ""}))}</div>`
      : "";
    evidenceHtml = `<div class="rn-err" style="margin-top:6px">
      <b>${esc(t("admin.grab_ev_rec_head"))}</b>${esc(t("admin.grab_ev_rec_body"))}
      ${att?.new_job_id ? `<div class="sm">${t("admin.grab_ev_new_job", {id: `<code>${esc(att.new_job_id)}</code>`})}</div>` : ""}
      ${task.last_err ? `<div class="sm" style="margin-top:4px">${esc(t("admin.grab_ev_error", {err: task.last_err}))}</div>` : ""}${recLine}
    </div>`;
  } else if (task.status === "tripped") {
    evidenceHtml = `<div class="rn-err" style="margin-top:6px">
      <b>${esc(t("admin.grab_ev_trip_head", {n: task.err_count || 3}))}</b>${esc(task.last_err || task.last_note || t("admin.grab_ev_trip_fallback"))}
    </div>`;
  }

  let actsHtml = "";
  const actions = Array.isArray(task.actions) ? task.actions : [];
  if (ops && !isHistory) {
    const btns = [];
    if (actions.includes("reconcile")) {
      btns.push(`<button type="button" class="btn pri mini-btn" data-grab="reconcile" data-id="${esc(task.id)}" data-rev="${esc(task.rev)}" ${GRAB.busy || fops().op?.active ? "disabled" : ""} ${tip(t("admin.grab_act_reconcile_tip"))}>${icon("search")}${esc(t("admin.grab_act_reconcile"))}</button>`);
    }
    if (actions.includes("resolve")) {
      for (const opt of task.resolve_options || []) {
        const popKey = `${task.id}:${opt.action}`, open = popIs("grab-resolve", popKey);
        const isDanger = opt.action === "retry_stop_old";
        const btn = `<button type="button" class="btn mini-btn${isDanger ? " danger" : ""}" data-grab="resolve-pop" data-id="${esc(task.id)}" data-action="${esc(opt.action)}" data-rev="${esc(task.rev)}" ${GRAB.busy || fops().op?.active ? "disabled" : ""}>${esc(grabResolveOptLabel(task, opt))}</button>`;
        const err = open && POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "";
        const go = `<button type="button" class="btn pri${isDanger ? " dz" : ""}" data-grab="resolve" data-id="${esc(task.id)}" data-action="${esc(opt.action)}" data-rev="${esc(task.rev)}" ${POP?.busy ? "disabled" : ""}>${esc(POP?.busy ? t("admin.grab_running_busy") : t("admin.grab_act_resolve_go"))}</button>`;
        btns.push(popConfirm(btn, open, open ? grabResolveConfirmText(task, opt) + err : "", open ? go : "", false));
      }
    }
    if (actions.includes("edit") && GRAB_EDITABLE_SET.has(task.status)) {
      const isEditing = GRAB.edit?.id === task.id;
      btns.push(`<button type="button" class="btn mini-btn${isEditing ? " pri" : ""}" data-grab="edit-open" data-id="${esc(task.id)}" aria-expanded="${isEditing ? "true" : "false"}" ${GRAB.busy || GRAB.edit?.busy ? "disabled" : ""}>${esc(isEditing ? t("admin.grab_act_edit_close") : t("admin.grab_act_edit"))}</button>`);
    }
    if (actions.includes("pause")) {
      btns.push(`<button type="button" class="btn mini-btn" data-grab="pause" data-id="${esc(task.id)}" data-rev="${esc(task.rev)}" ${GRAB.busy ? "disabled" : ""}>${icon("pause")}${esc(t("colab.gact_pause"))}</button>`);
    }
    if (actions.includes("resume")) {
      btns.push(`<button type="button" class="btn pri mini-btn" data-grab="resume" data-id="${esc(task.id)}" data-rev="${esc(task.rev)}" ${GRAB.busy ? "disabled" : ""}>${icon("play")}${esc(task.status === "tripped" ? t("admin.grab_act_resume_wait") : t("colab.gact_resume"))}</button>`);
    }
    if (actions.includes("cancel")) {
      const open = popIs("grab-cancel", task.id);
      const btn = `<button type="button" class="btn mini-btn danger" data-grab="cancel-pop" data-id="${esc(task.id)}" data-rev="${esc(task.rev)}" ${GRAB.busy ? "disabled" : ""}>${esc(t("common.cancel"))}</button>`;
      const body = `<b>${esc(t("admin.grab_cancel_pop_head", {id: task.id}))}</b><div class="rn-note">${esc(t("admin.grab_cancel_pop_body"))}</div>${open && POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`;
      const go = `<button type="button" class="btn pri dz" data-grab="cancel" data-id="${esc(task.id)}" data-rev="${esc(task.rev)}" ${POP?.busy ? "disabled" : ""}>${esc(POP?.busy ? t("admin.grab_cancelling") : t("admin.grab_act_cancel_go"))}</button>`;
      btns.push(popConfirm(btn, open, open ? body : "", open ? go : "", false));
    }
    if (btns.length) actsHtml = `<div class="rn grab-acts">${btns.join("")}</div>`;
  }

  const editBox = !isHistory ? grabEditFormHtml(task) : "";

  const newSrvLink = isHistory && task.status === "done" && att?.new_sid && srvById(att.new_sid)
    ? ` · <a href="${esc(DH.srv(att.new_sid))}" data-drw="${esc(DH.srv(att.new_sid))}">${esc(t("admin.grab_card_view_new", {id: att.new_sid}))}</a>`
    : "";
  const timeMeta = isHistory
    ? (safeTs(task.done_at || task.updated_at) ? t("admin.grab_card_ended_at", {ts: safeTs(task.done_at || task.updated_at)}) : "")
    : `${expTxt}${task.next_retry_at && task.next_retry_at > (D.generated || 0) ? t("admin.grab_card_next_retry", {ts: tsHM(task.next_retry_at)}) : ""}`;

  const noteTxt = (task.status === "waiting" && task.last_reason) ? task.last_reason : (task.last_note || task.last_reason || "");
  const userNoteHtml = task.note ? `<div class="sm grab-user-note">${esc(t("admin.grab_card_note", {note: task.note}))}</div>` : "";
  const isFocus = !!GRAB.focusId && GRAB.focusId === task.id;
  return `<div class="grab-card${isAttention ? " att" : ""}${isHistory ? " hist" : ""}${isFocus ? " focus" : ""}" data-grab-id="${esc(task.id)}">
    <div class="grab-hd">
      <div class="grab-hd-l">
        <span class="chip">${esc(modeTxt)}</span>
        <span class="chip grab-prio" ${tip(t("admin.grab_card_prio_tip"))}>P${prio}</span>
        <span class="badge ${stInfo.cls}">${esc(stInfo.label)}</span>
        ${upBadge}
        ${recBadge}
        ${forceBadge}
      </div>
      <span class="sm mut nw"><code>${esc(task.id)}</code></span>
    </div>
    <div class="grab-route">${routeTxt} <span class="sm mut">· ${esc(t("admin.grab_gpu_n", {n: task.gpus || 1}))} · ${esc(task.holder || "—")}</span></div>
    ${userNoteHtml}
    <div class="sm mut grab-meta">${esc(timeMeta)}${noteTxt ? ` · ${esc(fleetNoteText(noteTxt))}` : ""}${followupHtml}${newSrvLink}</div>
    ${evidenceHtml}${actsHtml}${editBox}
  </div>`;
}

function grabDrawer(sub = "") {
  const F = D.fleet;
  if (!F || F.error || (LIVE && ME && !ME.admin)) return "";
  if (LIVE && !GRAB.at && !GRAB.loading && Date.now() >= (GRAB.retryAfter || 0)) setTimeout(() => grabLoad(false));
  if (sub && GRAB.routeInit !== sub) {
    GRAB.routeInit = sub;
    if (sub.startsWith("task:")) {
      GRAB.focusId = sub.slice(5);
    } else if (canOps()) {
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
  if (GRAB.focusId && (v.history || []).some(item => item.id === GRAB.focusId)) GRAB.histOpen = true;
  const allActive = grabSortTasks(v.tasks || []);
  const attList = allActive.filter(t => GRAB_ATT_SET.has(t.status));
  const queueList = allActive.filter(t => !GRAB_ATT_SET.has(t.status) && !GRAB_TERM_SET.has(t.status));
  const histList = v.history || [];
  const op = fops().op;
  const opHtml = op?.steps && GRAB_OP_KINDS.has(op.kind) ? `<div class="card" id="fpanel">${opProgress(op)}</div>` : "";
  const headRight = canOps()
    ? `<button type="button" class="btn pri mini-btn" data-grab="wiz-open">${esc(GWIZ?.open ? t("admin.grab_wiz_close") : t("admin.grab_wiz_new_btn"))}</button>`
    : "";
  const attHtml = attList.length
    ? `<section class="ao-sec grab-att-sec" id="grab-attention"><div class="ao-sec-hd"><b>${esc(t("admin.grab_sec_att_title", {n: attList.length}))}</b><span class="sm mut">${esc(t("admin.grab_sec_att_sub"))}</span></div><div class="grab-list">${attList.map(t => grabTaskCard(t, {isAttention: true})).join("")}</div></section>`
    : "";
  const queueHtml = `<section class="ao-sec" id="grab-active">
    <div class="ao-sec-hd"><b>${esc(t("admin.grab_sec_queue_title", {n: queueList.length}))}</b><span class="sm mut">${esc(t("admin.grab_sec_queue_sub"))}</span></div>
    ${queueList.length
      ? `<div class="grab-list">${queueList.map(t => grabTaskCard(t)).join("")}</div>`
      : `<div class="sm mut" style="padding:8px 0">${esc(t("admin.grab_empty_queue"))}${canOps() ? (langResolved() === "en" ? " " : "") + esc(t("admin.grab_empty_queue_ops")) : ""}</div>`}
  </section>`;
  const histHtml = histList.length
    ? `<section class="ao-sec" id="grab-history"><details class="dfold" data-grabhist${GRAB.histOpen ? " open" : ""}><summary class="sm"><b>${esc(t("admin.grab_sec_hist_title", {n: histList.length}))}</b></summary><div class="grab-list" style="margin-top:8px">${histList.map(t => grabTaskCard(t, {isHistory: true})).join("")}</div></details></section>`
    : "";

  setTimeout(grabClockSync, 0);
  return dHead(`<span class="fav">${icon("zap")}</span>`, t("common.auto_grab"), t("admin.grab_drw_sub"), headRight, helpTip("scm_grab"))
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
