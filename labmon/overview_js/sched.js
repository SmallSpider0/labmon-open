/* ---------- 临时指令、调度设置与事件 ---------- */
const ovrLabel = k => ({
  target_pause: t("member.sh_ovr_target_pause"),
  pause: t("member.sh_ovr_pause"),
  focus: t("member.sh_ovr_focus"),
  drain: t("member.sh_ovr_drain"),
  deadline: t("member.sh_ovr_deadline"),
  guest: t("member.sh_ovr_guest"),
})[k] || "";
const UNDO = {pause: "resume", focus: "unfocus", drain: "undrain"};
// 指令的目标：暂停、优先写项目（配色点 + 标题，悬停 id），借来的主机写只给哪些项目用
function ovrTarget(o) {
  if (o.kind === "target_pause") {
    const allowed = o.allow_projects.map(p => esc(p)).join(t("member.sh_sep_comma"));
    const note = allowed ? t(o.allowed_for_me ? "member.sh_ovr_allow_me" : "member.sh_ovr_allow", {list: allowed})
      : t(o.allowed_for_me === false ? "member.sh_ovr_hold_me" : "member.sh_ovr_hold_all");
    return `<b>${esc(o.target)}</b> · ${esc(note)}${o.reason ? (langResolved() === "en" ? ` (${esc(o.reason)})` : `（${esc(o.reason)}）`) : ""}`;
  }
  return o.kind === "pause" || o.kind === "focus" || o.kind === "guest"
    ? o.target.split(",").filter(Boolean).map(id => `<b>${projName(id, {always: true}).trim()}</b>`).join(t("member.sh_sep_comma")) : `<b>${esc(o.target)}</b>`;
}
let OMSG = null, OMT = 0;
const omsg = m => { OMSG = m; clearTimeout(OMT); OMT = setTimeout(() => { OMSG = null; render(false); }, 30000); };
// 临时指令表单机撤销权限（#241、#396、#535）：单机 drain 仅管理员，单机 focus 管理员或有权使用该机的项目主人（POST /api/override/unfocus），单机 pause 管理员或符合 pauseMine 的项目主人（POST /api/override/resume）
function canOvrUndo(o) {
  if (!LIVE || !ME || o.global || !o.h?.id) return false;
  if (o.kind === "drain") return canWeight();
  if (o.kind === "focus") return !!o.target && canWrite(o.target) && (!!ME.admin || canUseHost(o.h.id));
  if (o.kind === "pause") return !!o.target && canWrite(o.target) && (!!ME.admin || (canUseHost(o.h.id) && pauseMine(o)));
  return false;
}
function ovrUndoPop(o) {
  const key = `${o.kind}:${o.h.id}:${o.target || ""}`, open = popIs("ovru", key);
  const hint = t(o.kind === "drain" ? "member.sh_ovr_undo_tip_drain" : o.kind === "focus" ? "member.sh_ovr_undo_tip_focus" : "member.sh_ovr_undo_tip_pause");
  const btn = `<button type="button" class="btn mini-btn undo" data-ovr="open" data-kind="${esc(o.kind)}" data-host="${esc(o.h.id)}" data-target="${esc(o.target || "")}" aria-haspopup="dialog" aria-expanded="${open}" ${tip(hint)}>${esc(t("member.sh_col_undo"))}</button>`;
  const body = !open ? "" : (o.kind === "drain"
    ? `<b>${esc(t("member.sh_ovr_undo_drain_title", {host: hostShort(o.h)}))}</b><div class="rn-note">${esc(t("member.sh_ovr_undo_drain_note"))}</div>`
    : o.kind === "focus"
    ? `<b>${esc(t("member.sh_ovr_undo_focus_title", {proj: pname(o.target), host: hostShort(o.h)}))}</b><div class="rn-note">${esc(t("member.sh_ovr_undo_focus_note"))}</div>`
    : `<b>${esc(t("member.sh_ovr_undo_pause_title", {proj: pname(o.target), host: hostShort(o.h)}))}</b><div class="rn-note">${esc(t("member.sh_ovr_undo_pause_note"))}</div>`)
    + (POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "");
  const go = !open ? "" : `<button type="button" class="btn pri" data-ovr="go" data-kind="${esc(o.kind)}" data-host="${esc(o.h.id)}" data-target="${esc(o.target || "")}" ${POP?.busy ? "disabled" : ""}>${esc(t(POP?.busy ? "member.sh_ovr_undoing" : "member.sh_ovr_undo_confirm"))}</button>`;
  return popConfirm(btn, open, body, go);
}
async function ovrUndoAct(act, d = {}) {
  const kind = d.kind || "", host = d.host || "", target = d.target || "";
  if (kind !== "drain" && kind !== "pause" && kind !== "focus" || !host) return;
  const h = D.hosts.find(x => x.id === host);
  const row = h?.status?.overrides?.find(x => x.kind === kind && !x.global && (x.target || "") === target);
  if (!canOvrUndo({kind, target: target || null, by: row?.by, h: h || {id: host}})) return;
  const key = `${kind}:${host}:${target}`;
  if (act === "open") { popToggle("ovru", key); return render(false); }
  if (act !== "go" || !popIs("ovru", key) || POP.busy) return;
  POP.busy = true; POP.err = null; render(false);
  try {
    const url = kind === "drain" ? "api/override/undrain" : kind === "focus" ? "api/override/unfocus" : "api/override/resume";
    const body = kind === "drain" ? {target: host} : {target, hosts: [host]};
    const r = await postJSON(url, body);
    const j = await r.json().catch(() => ({}));
    if (!r.ok || (j.rc != null && j.rc !== 0)) throw new Error(j.error || (j.err || j.out || "").trim() || ("HTTP " + r.status));
    omsg((j.out || "").trim() || t(kind === "drain" ? "member.sh_ovr_undone_drain" : kind === "focus" ? "member.sh_ovr_undone_focus" : "member.sh_ovr_undone_pause", {host, target}));
    POP = null;
    return collectNow(true);
  } catch (e) {
    if (popIs("ovru", key)) { POP.busy = false; POP.err = e.message || String(e); }
    render(false);
  }
}
// 临时指令表（总览各主机合起来、主机页这一台）：项目级的暂停、优先（global，主机清单 [sched.*]，所有主机）主机写“全部”、撤销不带 --host；
// 只给这台下的撤销命令带 --host；单机 drain / pause 对有权用户给出直接撤销按钮，无权用户保留只读显示（#241）
function ovrTable(rows, showHost) {
  if (!rows.length) return (OMSG ? `<div class="rn-state" style="margin-bottom:6px">${esc(OMSG)}</div>` : "")
    + `<div class="empty">${esc(t("member.sh_ovr_empty"))}</div>`;
  const canGlobalUndo = o => {
    if (!LIVE || !ME) return false;
    if (o.kind === "focus") return canWrite(o.target);
    if (o.kind === "pause") return canWrite(o.target) && (canWeight(o.target) || pauseMine(o));
    return false;
  };
  const undo = o => {
    if (o.global) return `<span class="sm mut">${esc(t(canGlobalUndo(o) ? "member.sh_ovr_undo_sched" : "member.sh_ovr_contact_admin"))}</span>`;
    if (canOvrUndo(o)) return ovrUndoPop(o);
    return `<span class="sm mut">${esc(t("member.sh_ovr_contact_admin"))}</span>`;
  };
  const lHost = esc(t("member.sh_col_host")), lUntil = esc(t("member.sh_col_until")), lUndo = esc(t("member.sh_col_undo"));
  return (OMSG ? `<div class="rn-state" style="margin-bottom:6px">${esc(OMSG)}</div>` : "")
    + `<div class="scroll"><table class="ovrtbl${showHost ? "" : " no-host"}"><tr class="m-hd"><th>${esc(t("member.sh_col_ovr"))}</th>${showHost ? `<th>${lHost}</th>` : ""}<th>${lUntil}</th><th>${lUndo}</th></tr>` + rows.map(o => `<tr>
    <td>${o.kind === "deadline" && o.target === "borrow" ? esc(t("member.sh_ovr_due_borrow")) : o.kind === "deadline" && o.target === "lease" ? esc(t("member.sh_ovr_due_lease")) : `${esc(ovrLabel(o.kind) || o.kind)} ${o.target ? ovrTarget(o) : ""}`}${o.now ? ` <span class="badge b-warn">${esc(t("member.sh_ovr_stop_now"))}</span>` : ""}${o.keep ? ` <span class="sm mut">${esc(keepText(o.keep, false, o.h?.status?.info?.gpus?.length || 1))}</span>` : ""}</td>
    ${showHost ? `<td class="nw" data-label="${lHost}">${o.global ? esc(t("common.nav_all")) : esc(hostShort(o.h))}</td>` : ""}<td class="sm" data-label="${lUntil}">${o.until ? tsNear(o.until) : esc(t("member.sh_no_expiry"))}${o.global && !showHost ? ` <span class="mut">· ${esc(t("member.sh_all_hosts"))}</span>` : ""}</td>
    <td data-label="${lUndo}">${o.kind === "guest" || o.target === "borrow" ? `<span class="sm">${esc(t("member.sh_ovr_borrow_undo"))}</span>${o.at ? ` <span class="sm mut">${esc(t("member.sh_deadline_at", {ts: tsNear(o.at)}))}</span>` : ""}`
      : o.kind === "deadline" && o.target === "lease" ? `<span class="sm">${esc(t("member.sh_ovr_lease_undo"))}</span>${o.at ? ` <span class="sm mut">${esc(t("member.sh_deadline_at", {ts: tsNear(o.at)}))}</span>` : ""}`
      : o.kind === "deadline" ? `<span class="sm">${esc(t("member.sh_ovr_deadline_undo"))}</span>${o.at ? ` <span class="sm mut">${esc(t("member.sh_deadline_at", {ts: tsNear(o.at)}))}</span>` : ""}` : undo(o)}</td></tr>`).join("") + `</table></div>`;
}

                   // 调度卡刚做完的说明
// 项目级暂停是不是看页面的人自己下的（快照 paused.by，#16）：普通用户只能恢复、改自己下的；没记是谁的当管理员下的
const W_DEBOUNCE_MS = 350;
                    // 正在内联输入权重的项目：{pid, val}
function schedFlag(p, k) {
  const sp = schedFlagSpec(p, k);
  if (!sp) return "";
  return popConfirm(sp.btnHtml, sp.open, sp.open ? sp.body() : "", sp.open ? sp.go() : "", sp.keep);
}
const schedBtns = p => { const bs = [schedFlag(p, "focus"), schedFlag(p, "paused")].filter(Boolean); return bs.length ? `<span class="sched-acts">${bs.join("")}</span>` : ""; };
// 共有型算力池：独立页（poolPage，#/pool）与管理员新建/编辑抽屉（poolDrawer，#/pool/new、#/pool/edit/<id>）；总览页水位条并入「主机概况」（home.js 的 homePoolStrip）。
// 池管理严格仅限内网管理员（canPoolManage），公网灰显提示不开放；非池成员普通用户 D.pool 为 null 且隐藏入口。
const canPoolManage = (p = null) => LIVE && !!ME?.admin && ME.entry === "lan" && !!ME.scopes?.includes("admin") && (!p || !isReadonlyPool(p));
// 管理员优先行、未设权豁免管理员与退池后仍有任务的行权重为 0，缺权重才按默认值展示。
const poolStatWeight = r => (r?.admin_priority || r?.fair_exempt || r?.weight === 0) ? 0 : (Number(r?.weight) > 0 ? Number(r.weight) : 1);
const canPoolMemberWeight = (p, row = null) => !!(p && !p.sharedHost && canPoolManage(p) && !LANOFF() && D.server?.role !== "standby"
  && !(row && (row.admin_priority || row.fair_exempt || poolStatWeight(row) <= 0)));
const poolLanTip = () => t("admin.pool_lan_tip");
const demoteLanTip = () => t("admin.sched_dem_lan_tip");
const POOL_ID_RE = /^[A-Za-z][A-Za-z0-9_-]{0,31}$/;
const POOL_RESERVED = new Set(["new", "edit", "options", "save", "remove"]);
let PM = null, PMSG = null, PM_TMR = 0;
let PMW_EDIT = null;
const PMW_BUSY = new Set();
const poolMemWKey = (pid, user) => `${pid}:${String(user || "").toLowerCase()}`;
let DEM_ST = {busy: false, id: null, where: null, msg: null, err: null};

// 源自组内服务器的常驻主机「撤回常驻」状态判定与交互唯一实现（#901：poolDrawer、srvDrawer、hostDrawer 与 offAsk 共用）
function fleetDemoteState(id, optHost = null) {
  if (!id) return null;
  const srv = (D.fleet?.servers || []).find(s => s.id === id) || null;
  const host = (D.hosts || []).find(e => e.id === id && !isEphemeralHost(e)) || null;
  const fromFleet = optHost
    ? !!optHost.from_fleet
    : !!(srv && srv.manage?.hosted && host && !host.borrow && hostCaps(host).source !== "member");
  if (!fromFleet) return null;
  const label = optHost?.label || host?.label || srv?.label || id;
  let poolId = optHost ? (optHost.pool_id || null) : (host?.pool_id || null);
  let poolLabel = optHost ? (optHost.pool_label || null) : (host?.pool_label || null);
  if (!optHost && !poolId) {
    const fp = (D.pool?.pools || []).find(p => (p.hosts || []).some(ph => ph.id === id));
    if (fp) { poolId = fp.id; poolLabel = fp.label || fp.id; }
  }
  if (poolId && !poolLabel) poolLabel = poolId;
  const opBusy = !!(fops().op?.active && (fops().op.ids || []).includes(id));
  if (poolId) {
    return {id, label, poolId, poolLabel, canDemote: false, why: t("admin.sched_dem_why_in_pool", {pool: poolLabel}), opBusy};
  }
  if (opBusy) {
    return {id, label, poolId: null, poolLabel: null, canDemote: false, why: t("admin.sched_dem_why_op_busy"), opBusy};
  }
  if (optHost) {
    const canDemote = !!optHost.can_demote;
    return {id, label, poolId: null, poolLabel: null, canDemote, why: canDemote ? "" : (optHost.demote_why || t("admin.sched_dem_why_default")), opBusy};
  }
  let why = "";
  if (!host || host.error || host.stale || !host.status || typeof host.status !== "object") {
    why = t("admin.sched_dem_why_no_status");
  } else {
    const running = (host.status.running || []).filter(j => j && typeof j === "object");
    const waiting = (host.status.waiting || []).filter(w => w && typeof w === "object");
    if (running.length || waiting.length) {
      const parts = [];
      if (running.length) parts.push(t("admin.sched_dem_part_running", {n: running.length}));
      if (waiting.length) parts.push(t("admin.sched_dem_part_waiting", {n: waiting.length}));
      why = t("admin.sched_dem_why_jobs", {parts: parts.join(" / ")});
    } else {
      for (const x of D.regs || []) {
        if (!x || String(x.host || "") !== id) continue;
        if (x.queues == null || x.stale) {
          why = t("admin.sched_dem_why_no_reg");
          break;
        }
        const activeQs = x.queues.filter(q => q && typeof q === "object" && !q.empty && !q.sleeping);
        if (activeQs.length) {
          why = t("admin.sched_dem_why_queues", {n: activeQs.length});
          break;
        }
      }
    }
  }
  return {id, label, poolId: null, poolLabel: null, canDemote: !why, why, opBusy};
}
function fleetDemoteSubPop(id, where = "host", optHost = null) {
  if (!LIVE || !ME?.admin || !canPoolManage()) return null;
  const st = fleetDemoteState(id, optHost);
  if (!st || !st.canDemote) return null;
  const popKey = `dem-${where}`, busy = DEM_ST.busy || (where === "pool" && !!PM?.busy);
  return {
    open: popIs(popKey, id),
    keep: true,
    body: () => `<div class="rk-say"><b>${t("admin.sched_dem_pop_title", {label: esc(st.label), code: `<code>${esc(id)}</code>`})}</b>${esc(t("member.sh_colon"))}${esc(t("admin.sched_dem_pop_desc"))}</div>
      ${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`,
    go: () => `<button class="btn pri dz" type="button" data-dem="go" data-id="${esc(id)}" data-where="${esc(where)}"${busy ? " disabled" : ""}>${esc(t(busy ? "admin.sched_dem_busy" : "admin.sched_dem_confirm"))}</button>`,
  };
}
function fleetDemoteMenuItems(id, where = "host", optHost = null) {
  if (!LIVE || !ME?.admin) return {items: [], subPop: null};
  const st = fleetDemoteState(id, optHost);
  if (!st) return {items: [], subPop: null};
  const can = canPoolManage(), busy = DEM_ST.busy || (where === "pool" && !!PM?.busy);
  const items = [];
  if (st.poolId && can) {
    items.push({label: t("admin.pool_edit_title"), ico: "pencil", drw: DH.pool(st.poolId), tip: t("admin.sched_dem_edit_pool_tip", {pool: st.poolLabel})});
  }
  if (!can) {
    items.push({label: t("admin.sched_dem_btn"), disabled: true, tip: demoteLanTip()});
    return {items, subPop: null};
  }
  if (st.canDemote) {
    items.push({label: t("admin.sched_dem_btn"), danger: true, disabled: busy, attrs: `data-dem="ask" data-id="${esc(id)}" data-where="${esc(where)}"`, tip: t("admin.sched_dem_btn_tip")});
    return {items, subPop: fleetDemoteSubPop(id, where, optHost)};
  }
  items.push({label: t("admin.sched_dem_btn"), disabled: true, tip: st.why || t("admin.sched_dem_why_default")});
  return {items, subPop: null};
}
function fleetDemotePop(id, {where = "srv", optHost = null, showPoolLink = true, showWhy = false} = {}) {
  if (!LIVE || !ME?.admin) return "";
  const st = fleetDemoteState(id, optHost);
  if (!st) return "";
  if (where === "pool" && st.poolId) return "";
  const can = canPoolManage();
  const busy = DEM_ST.busy || (where === "pool" && !!PM?.busy);
  if (!can) {
    const btn = `<button class="btn mini-btn" type="button" disabled ${tip(demoteLanTip())}>${esc(t("admin.sched_dem_btn"))}</button>`;
    const note = showWhy ? `<span class="sm mut">${esc(st.poolId ? t("admin.sched_dem_in_pool_tip", {pool: st.poolLabel, lan: demoteLanTip()}) : demoteLanTip())}</span>` : "";
    return btn + note;
  }
  if (st.canDemote) {
    const sp = fleetDemoteSubPop(id, where, optHost), open = !!sp?.open;
    return popConfirm(
      `<button class="btn mini-btn" type="button" data-dem="ask" data-id="${esc(id)}" data-where="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}"${busy ? " disabled" : ""}>${esc(t("admin.sched_dem_btn"))}</button>`,
      open,
      open ? sp.body() : "",
      open ? sp.go() : "",
      true
    );
  }
  const disBtn = `<button class="btn mini-btn" type="button" disabled ${tip(st.why || t("admin.sched_dem_why_default"))}>${esc(t("admin.sched_dem_btn"))}</button>`;
  const poolBtn = showPoolLink && st.poolId
    ? `<button class="btn mini-btn" type="button" data-drw="${esc(DH.pool(st.poolId))}" ${tip(t("admin.sched_dem_edit_pool_tip", {pool: st.poolLabel}))}>${icon("pencil")}${esc(t("admin.pool_edit_title"))}</button>`
    : "";
  const note = showWhy && st.why ? `<span class="sm mut">${esc(st.why)}</span>` : "";
  return disBtn + poolBtn + note;
}
function fleetDemoteHint(id) {
  if (!LIVE || !ME?.admin) return "";
  const st = fleetDemoteState(id);
  if (!st) return "";
  if (!canPoolManage()) return `<div class="sm mut" style="margin-top:6px">${esc(t("admin.sched_dem_unavail_line", {why: st.poolId ? t("admin.sched_dem_in_pool_tip", {pool: st.poolLabel, lan: demoteLanTip()}) : demoteLanTip()}))}</div>`;
  if (!st.canDemote && st.why) return `<div class="sm mut" style="margin-top:6px">${esc(t("admin.sched_dem_unavail_line", {why: st.why}))}</div>`;
  return "";
}
function fleetDemoteBlockHtml(dem, verb = t("admin.sched_dem_verb_stop")) {
  if (!dem) return "";
  const poolAct = canPoolManage()
    ? t("admin.sched_dem_block_pool_act_lan", {link: `<a href="${esc(DH.pool(dem.poolId))}" data-drw="${esc(DH.pool(dem.poolId))}">${esc(t("admin.sched_dem_block_pool_link"))}</a>`})
    : esc(t("admin.sched_dem_block_pool_act_pub"));
  return dem.poolId
    ? `<div class="rn-err">${t("admin.sched_dem_block_pool", {pool: esc(dem.poolLabel), action: poolAct, verb: esc(verb)})}</div>`
    : canPoolManage()
      ? `<div class="rn-err">${esc(t("admin.sched_dem_block_direct_lan", {verb}))}</div>`
      : `<div class="rn-err">${esc(t("admin.sched_dem_block_direct_pub", {verb}))}</div>`;
}
function fleetDemoteFeedback(id, where) {
  if (DEM_ST.id !== id || DEM_ST.where !== where) return "";
  if (DEM_ST.msg) return `<div class="rn-state">${esc(DEM_ST.msg)}</div>`;
  if (DEM_ST.err && !popIs(`dem-${where}`, id)) return `<div class="rn-err">${esc(DEM_ST.err)}</div>`;
  return "";
}
async function fleetDemoteAct(act, d = {}) {
  const id = d.id || "", where = d.where || "srv", popKey = `dem-${where}`;
  if (!id || !canPoolManage()) return;
  if (act === "ask") {
    DEM_ST.err = null;
    if (where === "pool" && PM) PM.err = null;
    popToggle(popKey, id, {route: location.hash});
    return render(false);
  }
  if (act !== "go" || DEM_ST.busy || (where === "pool" && PM?.busy)) return;
  const pmRef = where === "pool" ? PM : null, pmVisit = pmRef?.visit;
  DEM_ST = {busy: true, id, where, msg: null, err: null};
  if (pmRef) { pmRef.busy = true; pmRef.err = null; }
  if (POP?.k === popKey && POP.id === id) POP.err = null;
  render(false);
  try {
    const r = await postJSON("api/fleet/demote", {id});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    const msg = j.msg || t("admin.sched_dem_done_msg", {id});
    popClose();
    if (where === "pool") {
      DEM_ST = {busy: false, id: null, where: null, msg: null, err: null};
      if (pmRef && PM === pmRef && pmRef.visit === pmVisit) {
        pmRef.form.hosts.delete(id);
        pmRef.busy = false;
        pmRef.note = msg;
        await poolLoadOpts(pmRef, true);
        collectNow(false);                             // 复用后端刚唤醒的新配置采集轮次（#554）
      }
      return;
    }
    DEM_ST = {busy: false, id, where, msg, err: null};
    const srv = (D.fleet?.servers || []).find(s => s.id === id);
    if (srv?.manage?.hosted) srv.manage = {...srv.manage, hosted: false, state: "demoted", why: t("admin.sched_dem_done_refresh")};
    render(false);
    await collectNow(false);                           // 复用后端刚唤醒的新配置采集轮次（#554）
    if (where === "host" && route().drw?.k === "host" && route().drw?.id === id && !(D.hosts || []).some(e => e.id === id)) {
      if (srvById(id)) {
        if (DEM_ST.id === id) DEM_ST.where = "srv";
        const hHash = DH.host(id), sHash = DH.srv(id);
        DSTACK = DSTACK.filter(x => x !== hHash && x !== sHash);
        nav(sHash, false, {back: true});
      } else {
        closeDrw();
      }
    }
  } catch (e) {
    const msg = e.message || String(e);
    DEM_ST = {busy: false, id, where, msg: null, err: msg};
    if (pmRef && PM === pmRef && pmRef.visit === pmVisit) {
      pmRef.busy = false;
      if (POP?.k === popKey && POP.id === id) POP.err = msg;
      else pmRef.err = msg;
    } else if (POP?.k === popKey && POP.id === id) {
      POP.err = msg;
    }
    render(false);
  }
}

function poolMsg(m, act = null) {
  PMSG = act && act.href && act.label ? {text: m, act: {href: act.href, label: act.label}} : m;
  clearTimeout(PM_TMR);
  PM_TMR = setTimeout(() => { PMSG = null; render(false); }, 60000);
}
function poolNewBtn(cls = "pri") {
  if (!LIVE || !ME?.admin) return "";
  if (canPoolManage()) return `<button class="btn ${cls}" type="button" data-drw="#/pool/new">+ ${esc(t("member.sh_db_pool_new"))}</button>`;
  const mini = cls.includes("mini-btn") ? " mini-btn" : "";
  return `<button class="btn${mini}" type="button" disabled ${tip(poolLanTip())}>+ ${esc(t("member.sh_db_pool_new"))}</button>`;
}
const canPoolExpand = () => canPoolManage();
let PEX = null;
function poolExpandBtn(cls = "mini-btn") {
  if (!canPoolExpand() || !(D.pool?.pools?.length)) return "";
  return `<button class="btn ${cls}" type="button" data-drw="${esc(DH.poolExpand())}">${icon("renew")}<span>${esc(t("admin.pool_exp_btn"))}</span></button>`;
}
function poolExpandLeave() { PEX = null; }
const pexKey = it => JSON.stringify([it?.project || "", it?.pool || "", it?.root || "", it?.jobs || ""]);
const pexHasIdentity = it => !!(it && typeof it.project === "string" && it.project && typeof it.pool === "string" && it.pool
  && typeof it.root === "string" && it.root && typeof it.jobs === "string" && it.jobs
  && typeof it.revision === "string" && it.revision
  && Array.isArray(it.target_pools) && it.target_pools.length > 0 && it.target_pools.every(p => typeof p === "string" && p));
const pexCanSelect = it => pexHasIdentity(it) && (it.status === "ready" || it.status === "running");
const pexStatusMeta = status => {
  const m = {
    ready: ["b-ok", "admin.pool_exp_st_ready"],
    expanded: ["b-ok", "admin.pool_exp_st_expanded"],
    running: ["b-info", "admin.pool_exp_st_running"],
    draining: ["b-warn", "admin.pool_exp_st_draining"],
    pending: ["b-warn", "admin.pool_exp_st_pending"],
    blocked: ["b-bad", "admin.pool_exp_st_blocked"],
    skipped: ["b-mute", "admin.pool_exp_st_skipped"],
    cancelled: ["b-mute", "admin.pool_exp_st_cancelled"],
  }[status] || ["b-mute", ""];
  return {cls: m[0], label: m[1] ? t(m[1]) : String(status || "")};
};
function pexHttpError(status, serverErr) {
  if (serverErr) return String(serverErr);
  if (status === 409) return t("admin.pool_exp_err_conflict");
  if (status === 403) return t("admin.pool_exp_err_denied");
  if (status === 404) return t("admin.pool_exp_err_not_found");
  if (status === 400) return t("admin.pool_exp_err_bad_req");
  return t("admin.pool_exp_err_unknown", {status});
}
function pexPickIdentity(it) {
  return {
    project: it.project,
    pool: it.pool,
    root: it.root,
    jobs: it.jobs,
    target_pools: [...it.target_pools],
    revision: it.revision,
  };
}
function pexFilterGroup(status) {
  if (status === "ready" || status === "running" || status === "draining") return status;
  return "other";
}
function pexDefaultSel(items) {
  const sel = new Set();
  for (const it of items) {
    if (it.status === "ready" && pexHasIdentity(it)) sel.add(pexKey(it));
  }
  return sel;
}
async function poolExpandLoad(st, {keepReport = false} = {}) {
  const visit = st.visit;
  st.loading = true;
  st.err = null;
  if (!keepReport) st.report = null;
  try {
    const r = await api("api/pools/expand/preview", {cache: "no-store"});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(pexHttpError(r.status, j?.error));
    if (PEX !== st || st.visit !== visit) return;
    const lim = Number(j?.limit);
    st.limit = Number.isInteger(lim) && lim > 0 ? lim : 20;
    st.items = Array.isArray(j?.items) ? j.items : [];
    st.sel = pexDefaultSel(st.items);
    st.drainRunning = false;
  } catch (e) {
    if (PEX === st && st.visit === visit) {
      st.err = t("admin.pool_exp_err_load", {err: e?.message || String(e)});
    }
  }
  if (PEX === st && st.visit === visit) {
    st.loading = false;
    render(false);
  }
}
function pexSummarizeReport(kind, items) {
  const counts = {};
  for (const it of items) {
    const k = String(it?.status || "unknown");
    counts[k] = (counts[k] || 0) + 1;
  }
  return {kind, counts, items};
}
function pexReportHtml(rep) {
  if (!rep || !Array.isArray(rep.items) || !rep.items.length) return "";
  const title = t(rep.kind === "cancel" ? "admin.pool_exp_rep_cancel" : "admin.pool_exp_rep_apply");
  const order = ["expanded", "draining", "running", "cancelled", "pending", "blocked", "skipped"];
  const chips = [
    `<span class="sm mut num">${esc(t("admin.pool_exp_rep_sum", {n: rep.items.length}))}</span>`,
    ...order.filter(k => rep.counts[k] > 0).map(k => {
      const sm = pexStatusMeta(k);
      return `<span class="badge ${sm.cls} num">${esc(sm.label)} ${rep.counts[k]}</span>`;
    }),
  ].join("");
  const rows = rep.items.map(it => {
    const sm = pexStatusMeta(it.status);
    const scope = Array.isArray(it.target_pools) && it.target_pools.length ? it.target_pools.join(" / ") : "";
    return `<li class="pex-rep-row">
      <div class="pex-rep-top"><span class="badge ${sm.cls}">${esc(sm.label)}</span><b>${esc(it.project || "")}</b><span class="sm mut">${esc(it.pool || "")}${scope ? ` → ${esc(scope)}` : ""}</span></div>
      <div class="pex-path sm mut"><code>${esc(it.root || "")}/${esc(it.jobs || "")}</code></div>
      ${it.reason ? `<div class="sm">${esc(it.reason)}</div>` : ""}
    </li>`;
  }).join("");
  return `<div class="pex-report" role="status">
    <div class="pex-rep-hd"><b>${esc(title)}</b><div class="pex-rep-chips">${chips}</div></div>
    <details class="dfold pex-rep-fold"><summary>${esc(t("admin.pool_exp_rep_detail", {n: rep.items.length}))}</summary>
      <ul class="pex-rep-list">${rows}</ul>
    </details>
  </div>`;
}
async function poolExpandSubmit(st, targets, {cancel = false} = {}) {
  if (!st || st.busy || !targets.length) return;
  const visit = st.visit;
  const valid = targets.filter(pexHasIdentity);
  if (!valid.length) return;
  const lim = Number.isInteger(st.limit) && st.limit > 0 ? st.limit : 20;
  const chunks = [];
  for (let i = 0; i < valid.length; i += lim) chunks.push(valid.slice(i, i + lim));
  st.busy = true;
  st.busyCancel = cancel;
  st.err = null;
  st.progress = {done: 0, total: valid.length, batch: 1, batches: chunks.length};
  render(false);
  const collected = [];
  const url = cancel ? "api/pools/expand/cancel" : "api/pools/expand/apply";
  const drainRunning = !cancel && !!st.drainRunning;
  let failed = false;
  try {
    for (let i = 0; i < chunks.length; i++) {
      if (PEX !== st || st.visit !== visit) return;
      st.progress = {done: collected.length, total: valid.length, batch: i + 1, batches: chunks.length};
      render(false);
      const payload = cancel
        ? {items: chunks[i].map(pexPickIdentity)}
        : {items: chunks[i].map(pexPickIdentity), drain_running: drainRunning};
      let r, j;
      try {
        r = await postJSON(url, payload);
        j = await r.json().catch(() => ({}));
      } catch (e) {
        const msg = e?.message || String(e);
        st.err = collected.length
          ? t("admin.pool_exp_err_batch_partial", {done: collected.length, batch: i + 1, batches: chunks.length, err: msg})
          : t("admin.pool_exp_err_batch", {batch: i + 1, batches: chunks.length, err: msg});
        failed = true;
        break;
      }
      if (!r.ok) {
        const msg = pexHttpError(r.status, j?.error);
        st.err = collected.length
          ? t("admin.pool_exp_err_batch_partial", {done: collected.length, batch: i + 1, batches: chunks.length, err: msg})
          : t("admin.pool_exp_err_batch", {batch: i + 1, batches: chunks.length, err: msg});
        failed = true;
        break;
      }
      const batchItems = Array.isArray(j?.items) ? j.items : [];
      collected.push(...batchItems);
      st.progress = {done: Math.min(collected.length, valid.length), total: valid.length, batch: i + 1, batches: chunks.length};
    }
  } finally {
    if (PEX === st && st.visit === visit) {
      st.busy = false;
      st.busyCancel = false;
      st.progress = null;
      if (collected.length) {
        st.report = pexSummarizeReport(cancel ? "cancel" : "apply", collected);
      }
    }
  }
  if (PEX !== st || st.visit !== visit) return;
  const changed = collected.some(x => x && (x.status === "expanded" || x.status === "draining" || x.status === "cancelled" || x.status === "pending"));
  if (!failed || collected.length) {
    const savedErr = st.err;
    await poolExpandLoad(st, {keepReport: true});
    if (PEX === st && st.visit === visit && savedErr) { st.err = savedErr; render(false); }
  } else {
    render(false);
  }
  if (changed && typeof collectNow === "function") collectNow(false);
}
function pexItemRowHtml(it, st) {
  const key = pexKey(it);
  const selectable = pexCanSelect(it);
  const checked = selectable && st.sel.has(key);
  const sm = pexStatusMeta(it.status);
  const pools = Array.isArray(it.target_pools) && it.target_pools.length ? it.target_pools.join(" / ") : "";
  const dis = st.busy || st.loading ? " disabled" : "";
  const checkHtml = selectable
    ? `<input type="checkbox" class="pex-ck" data-pexf="item" data-key="${esc(key)}"${checked ? " checked" : ""}${dis} aria-label="${esc(it.project)} ${esc(it.pool)}">`
    : `<span class="pex-ck-sp" aria-hidden="true"></span>`;
  const cancelBtn = it.status === "draining" && pexHasIdentity(it)
    ? `<button type="button" class="btn mini-btn" data-pex="cancelone" data-key="${esc(key)}"${dis}>${esc(t("admin.pool_exp_cancel_one"))}</button>`
    : "";
  const scopeHtml = pools
    ? `<span class="sm mut">${esc(it.pool || "")} → ${esc(pools)}</span>`
    : `<span class="sm mut">${esc(it.pool || "")} · ${esc(t("admin.pool_exp_scope_empty"))}</span>`;
  const autoTag = it.auto_expand ? `<span class="badge b-acc tag-sm">${esc(t("admin.pool_exp_auto_tag"))}</span>` : "";
  const limitEntries = it.limits && typeof it.limits === "object"
    ? Object.entries(it.limits).filter(([pid, m]) => pid && typeof m === "number" && Number.isSafeInteger(m) && m > 0)
    : [];
  const limitTag = limitEntries.length
    ? `<span class="badge b-info tag-sm num" data-pex-limit="1" ${tip(t("admin.pool_exp_limit_tip"))}>${esc(t("admin.pool_exp_limit_badge", {list: limitEntries.map(([pid, m]) => `${jointPoolLabel(pid, D.pool?.pools)} ≤ ${poolJobLimitText(m)}`).join(langResolved() === "en" ? ", " : "、")}))}</span>`
    : "";
  return `<div class="pex-row${checked ? " is-sel" : ""}" data-pex-status="${esc(it.status || "")}">
    ${checkHtml}
    <div class="pex-main">
      <div class="pex-hd"><b>${esc(it.project || "")}</b><span class="badge ${sm.cls}">${esc(sm.label)}</span>${autoTag}${limitTag}${scopeHtml}</div>
      <div class="pex-path sm mut"><code>${esc(it.root || "")}/${esc(it.jobs || "")}</code></div>
      ${it.reason ? `<div class="pex-reason sm">${esc(it.reason)}</div>` : ""}
    </div>
    ${cancelBtn ? `<div class="pex-ops">${cancelBtn}</div>` : ""}
  </div>`;
}
function poolExpandDrawer() {
  if (!canPoolExpand()) {
    return dHead(`<span class="fav">${icon("renew")}</span>`, esc(t("admin.pool_exp_title")), esc(poolLanTip()))
      + `<div class="db"><div class="card empty">${esc(poolLanTip())}</div></div>`
      + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
  }
  if (!PEX) {
    PEX = {visit: Date.now(), loading: false, busy: false, busyCancel: false, progress: null, err: null, limit: 20, items: [], filter: "all", sel: new Set(), drainRunning: false, report: null};
    poolExpandLoad(PEX);
  }
  const st = PEX;
  const counts = {all: st.items.length, ready: 0, running: 0, draining: 0, other: 0};
  const drainingItems = [];
  for (const it of st.items) {
    counts[pexFilterGroup(it.status)]++;
    if (it.status === "draining" && pexHasIdentity(it)) drainingItems.push(it);
  }
  const shown = st.filter === "all" ? st.items : st.items.filter(it => pexFilterGroup(it.status) === st.filter);
  const selected = st.items.filter(it => pexCanSelect(it) && st.sel.has(pexKey(it)));
  const selRunningN = selected.filter(it => it.status === "running").length;
  const dis = st.busy || st.loading ? " disabled" : "";
  const refreshBtn = `<button type="button" class="btn mini-btn" data-pex="refresh"${dis}>${icon("renew")}<span>${esc(t("admin.pool_exp_refresh"))}</span></button>`;
  const seg = `<div class="seg pex-seg" role="group" aria-label="${esc(t("admin.pool_exp_filter_aria"))}">`
    + [["all", "admin.pool_exp_f_all"], ["ready", "admin.pool_exp_f_ready"], ["running", "admin.pool_exp_f_running"], ["draining", "admin.pool_exp_f_draining"], ["other", "admin.pool_exp_f_other"]]
      .map(([k, lk]) => `<button type="button" data-pex="filter" data-v="${k}" class="${st.filter === k ? "on" : ""}" aria-pressed="${st.filter === k ? "true" : "false"}">${esc(t(lk))} <span class="num">${counts[k]}</span></button>`)
      .join("") + `</div>`;
  const hasSelRunning = st.items.some(it => it.status === "running" && pexCanSelect(it));
  const selTools = counts.ready || counts.running || selected.length
    ? `<div class="pex-sel-tools"><span class="sm mut num">${esc(t("admin.pool_exp_sel_count", {n: selected.length, limit: st.limit}))}</span><span class="sp"></span>`
      + (counts.ready ? `<button type="button" class="lnk sm" data-pex="selready"${dis}>${esc(t("admin.pool_exp_sel_ready"))}</button>` : "")
      + (hasSelRunning ? `<button type="button" class="lnk sm" data-pex="selrunning"${dis}>${esc(t("admin.pool_exp_sel_running"))}</button>` : "")
      + (selected.length ? `<button type="button" class="lnk sm" data-pex="selclear"${dis}>${esc(t("admin.pool_exp_sel_clear"))}</button>` : "")
      + `</div>`
    : "";
  const errHtml = st.err ? `<div class="rn-err pex-err">${esc(st.err)}${!st.busy ? ` <button type="button" class="lnk sm" data-pex="refresh">${esc(t("admin.pool_exp_retry"))}</button>` : ""}</div>` : "";
  const progHtml = st.progress ? `<div class="rn-state pex-prog num" role="status">${esc(t("admin.pool_exp_progress", st.progress))}</div>` : "";
  const listHtml = st.loading && !st.items.length
    ? `<div class="card empty">${esc(t("admin.pool_exp_loading"))}</div>`
    : !st.items.length
      ? (st.err ? "" : `<div class="card empty">${esc(t("admin.pool_exp_empty"))}</div>`)
      : !shown.length
        ? `<div class="card empty">${esc(t("admin.pool_exp_filter_empty"))}</div>`
        : `<div class="pex-list">${shown.map(it => pexItemRowHtml(it, st)).join("")}</div>`;
  const drainBox = counts.running > 0
    ? `<label class="pex-drain-opt${st.drainRunning ? " is-on" : ""}"><input type="checkbox" data-pexf="drainRunning"${st.drainRunning ? " checked" : ""}${dis}><span>${esc(t("admin.pool_exp_drain_opt"))}</span></label>`
      + (selRunningN > 0 && !st.drainRunning ? `<div class="sm mut pex-drain-hint">${esc(t("admin.pool_exp_drain_hint", {n: selRunningN}))}</div>` : "")
    : "";
  const footNote = st.busy ? t("admin.pool_exp_disabled_busy") : (!selected.length ? t("admin.pool_exp_disabled_none") : "");
  const submitLbl = st.busy && !st.busyCancel ? t("admin.pool_exp_submitting") : (selected.length ? t("admin.pool_exp_submit_n", {n: selected.length}) : t("admin.pool_exp_submit"));
  const cancelAllBtn = drainingItems.length
    ? `<button type="button" class="btn" data-pex="cancelall"${dis}>${esc(st.busy && st.busyCancel ? t("admin.pool_exp_cancelling") : t("admin.pool_exp_cancel_all", {n: drainingItems.length}))}</button>`
    : "";
  const body = `<div class="pex-body">
    <div class="pex-toolbar">${seg}<span class="sp"></span>${refreshBtn}</div>
    ${errHtml}${progHtml}${pexReportHtml(st.report)}${selTools}${listHtml}
  </div>`;
  const foot = `${drainBox}<div class="rn pex-foot">
    <button type="button" class="btn pri" data-pex="apply"${st.busy || st.loading || !selected.length ? " disabled" : ""}>${esc(submitLbl)}</button>
    ${cancelAllBtn}
    <button type="button" class="btn" data-dclose${st.busy ? " disabled" : ""}>${esc(t("common.close"))}</button>
    ${footNote ? `<span class="sm mut">${esc(footNote)}</span>` : ""}
  </div>`;
  return dHead(`<span class="fav">${icon("renew")}</span>`, esc(t("admin.pool_exp_title")), esc(t("admin.pool_exp_sub")))
    + `<div class="db">${body}</div>`
    + `<footer class="dft">${foot}</footer>`;
}
function poolExpandInput(t) {
  if (!PEX || PEX.busy || !canPoolExpand()) return;
  const k = t.dataset.pexf;
  if (k === "item") {
    const key = t.dataset.key || "";
    const item = PEX.items.find(it => pexKey(it) === key);
    if (!item || !pexCanSelect(item)) return;
    if (t.checked) PEX.sel.add(key);
    else PEX.sel.delete(key);
    render(false);
  } else if (k === "drainRunning") {
    PEX.drainRunning = !!t.checked;
    render(false);
  }
}
async function poolExpandAct(act, d = {}) {
  if (!PEX || !canPoolExpand()) return;
  const st = PEX;
  if (act === "filter") {
    const v = d.v || "all";
    st.filter = ["all", "ready", "running", "draining", "other"].includes(v) ? v : "all";
    return render(false);
  }
  if (st.busy || st.loading) return;
  if (act === "refresh") {
    render(false);
    return poolExpandLoad(st);
  }
  if (act === "selready") {
    st.sel = pexDefaultSel(st.items);
    return render(false);
  }
  if (act === "selrunning") {
    st.sel = new Set(st.items.filter(it => it.status === "running" && pexCanSelect(it)).map(pexKey));
    return render(false);
  }
  if (act === "selclear") {
    st.sel.clear();
    return render(false);
  }
  if (act === "apply") {
    const selected = st.items.filter(it => pexCanSelect(it) && st.sel.has(pexKey(it)));
    return poolExpandSubmit(st, selected, {cancel: false});
  }
  if (act === "cancelone") {
    const target = st.items.find(it => pexKey(it) === (d.key || "") && it.status === "draining" && pexHasIdentity(it));
    if (!target) return;
    return poolExpandSubmit(st, [target], {cancel: true});
  }
  if (act === "cancelall") {
    const targets = st.items.filter(it => it.status === "draining" && pexHasIdentity(it));
    return poolExpandSubmit(st, targets, {cancel: true});
  }
}
function poolEditBtn(pid, host = null, pool = null) {
  if (!LIVE || !ME?.admin) return "";
  if (pool && isReadonlyPool(pool)) return "";
  if (host && (!canShareHost(host) || isReadonlyHost(host))) return "";
  if (host || canPoolManage(pool)) return `<button class="btn mini-btn" type="button" data-drw="${esc(host ? DH.shared(host.id) : DH.pool(pid))}">${icon("pencil")}${esc(t("admin.pool_edit_btn"))}</button>`;
  return `<button class="btn mini-btn" type="button" disabled ${tip(poolLanTip())}>${icon("pencil")}${esc(t("admin.pool_edit_btn"))}</button>`;
}

// 算力池多用户调度权重可视化唯一实现（#455、#1110）：成员配色复用 common.js 的 personColor/poolMemColor，此处实现分段份额预览条（算力池页卡片与抽屉共用）
function poolWeightBar(rows, gpus, {compact = false, meName = "", actionHtml = "", id = "", formulaTip = ""} = {}) {
  if (!Array.isArray(rows) || !rows.length) return "";
  const fairRows = rows.filter(r => r && !r.admin_priority && r.weight !== 0);
  if (!fairRows.length) return "";
  const totW = fairRows.reduce((a, r) => a + (r.weight > 0 ? r.weight : 1), 0);
  if (totW <= 0) return "";
  const meLow = String(meName || "").toLowerCase();
  const hasCustom = fairRows.some(r => Math.abs((r.weight || 1) - 1) > 1e-6);
  const fTip = formulaTip || t("member.sh_pwbar_formula");
  const segs = [], leg = [];
  fairRows.forEach((r, i) => {
    const w = r.weight > 0 ? r.weight : 1, pctV = 100 * w / totW;
    const bg = poolMemColor(r.name || r.user, i);
    const isMe = meLow && String(r.user || "").toLowerCase() === meLow;
    const whoLabel = r.name || r.user || "?";
    const acctNote = r.user && whoLabel.toLowerCase() !== String(r.user).toLowerCase() ? (langResolved() === "en" ? ` (${r.user})` : `（${r.user}）`) : "";
    const tipStr = t("member.sh_pwbar_item_tip", {
      who: whoLabel, acct: acctNote, w: wtxt(w), pct: pctV.toFixed(1),
      gpus: gpus > 0 ? t("member.sh_pwbar_item_gpus", {est: (gpus * w / totW).toFixed(1), tot: gpus}) : "",
      formula: fTip,
    });
    segs.push({w: pctV, bg, tip: tipStr});
    const avHtml = r.raw || r.user
      ? (avatarInfo(r.raw || r.user, "user") ? accAv(r.raw || r.user, " xs") : "")
      : (avatarInfo(r.name, "person") ? pfav(r.name, "", "uav xs") : "");
    leg.push(`<span ${tip(tipStr)}><i class="dot" style="background:${bg}"></i>${avHtml}<b>${esc(whoLabel)}</b>${isMe ? `<span class="badge b-ok">${esc(t("member.sh_you"))}</span>` : ""}<span class="num">×${wtxt(w)}</span></span>`);
  });
  const gpuTxt = gpus > 0 ? ` · ${t("member.sh_n_gpu_sp", {n: gpus})}` : "";
  const barTip = t("member.sh_pwbar_tip", {n: fairRows.length, w: wtxt(totW), gpus: gpuTxt});
  const hd = compact
    ? `<div class="pw-hd"><b>${esc(t("member.sh_pwbar_title_compact"))}</b>${helpTip("pool_weight")}<span class="badge ${hasCustom ? "b-ok" : "b-mute"}">${esc(t(hasCustom ? "member.sh_pwbar_weighted" : "member.sh_pwbar_equal"))}</span>${gpus > 0 ? `<span class="sm mut num">${esc(t("member.sh_n_gpu_sp", {n: gpus}))}</span>` : ""}<span class="sp"></span>${actionHtml}</div>`
    : `<div class="pw-hd"><b>${esc(t("member.sh_pwbar_title"))}</b>${helpTip("pool_weight")}<span class="sm mut num">${esc(t("member.sh_pwbar_meta", {n: fairRows.length, w: wtxt(totW)}))}${gpuTxt}</span><span class="sp"></span>${actionHtml}</div>`;
  return `<div class="pw-box${compact ? " compact" : ""}"${id ? ` id="${id}"` : ""}>${hd}${segBar(segs, {cls: `bar pool-wbar${compact ? " compact" : ""}`, tip: barTip})}<div class="pw-leg">${leg.join("")}</div></div>`;
}

// 算力池可视化辅助（#437、#548、#662、#889、#1120）：视角判定、人色统一、逐卡归属（复用 common.js 唯一 hostGpuCards）、双视角卡位条/排行条/资源水位摘要与机架卡
const POOL_FOLDS = new Set();
// 算力池与共享主机历史用量曲线按需缓存与 UI 状态（#1153、#1634、#1660）：key 按查看者、目标（含 host: 前缀）、窗口隔离，带单调序号防并发切范围乱序
const POOL_SER_RANGES = ["24h", "7d", "30d"];
const POOL_SER_BUCKET_S = {"24h": 600, "7d": 3600, "30d": 21600};
const poolSerRangeOk = range => POOL_SER_RANGES.includes(range);
const poolSerGapS = range => (range === "30d" ? 900 : range === "7d" ? 300 : 60);
const poolSerViewerKey = (adminView = poolViewAdmin()) => (LIVE ? `${adminView ? "admin" : "user"}:${String(ME?.name || "").toLowerCase()}:${viewScope()}` : "static");
const poolSerCacheKey = (pid, range, adminView = poolViewAdmin()) => `${poolSerViewerKey(adminView)}:${pid}:${range}`;
function poolHistRangeMeta(range) {
  if (range === "30d") return {label: t("member.sh_rng_30d"), near: t("member.sh_rng_near_30d"), step: t("member.sh_ph_step_6h"), bucketS: POOL_SER_BUCKET_S["30d"]};
  if (range === "7d") return {label: t("member.sh_rng_7d"), near: t("member.sh_rng_near_7d"), step: t("member.sh_ph_step_1h"), bucketS: POOL_SER_BUCKET_S["7d"]};
  return {label: t("member.sh_rng_24h"), near: t("member.sh_rng_near_24h"), step: t("member.sh_ph_step_10m"), bucketS: POOL_SER_BUCKET_S["24h"]};
}
const PSER = {};
let PSER_SEQ = 0;
let PSER_PREWARM_TIMER = null;
let PSER_SKIP_ENSURE = "";
const PSER_MIN_REFRESH_MS = 15000;
const PSER_PREWARM_DELAY_MS = 800;
const PHIST_UI = {};

function poolHistClear(resetFocus = false) {
  for (const k of Object.keys(PHKG)) delete PHKG[k];
  if (resetFocus) {
    if (PSER_PREWARM_TIMER) { clearTimeout(PSER_PREWARM_TIMER); PSER_PREWARM_TIMER = null; }
    for (const st of Object.values(PHIST_UI)) st.focus = null;
  }
}

function poolRacksIsOpen(pid) {
  const m = ST.get("poolRacksOpen", null);
  return !!(m && typeof m === "object" && m[pid]);
}
function poolRacksSetOpen(pid, open) {
  if (!pid) return;
  const cur = ST.get("poolRacksOpen", null);
  const next = cur && typeof cur === "object" ? {...cur} : {};
  if (open) next[pid] = true;
  else delete next[pid];
  ST.set("poolRacksOpen", next);
}
// 异构池展示层卡型筛选（仅过滤可见成员主机列表，不改池配置、认领条件、公平份额与池级总计）
const POOL_GPU_FILTERS = Object.create(null);
function poolGpuFilterKey(pid, adminView = poolViewAdmin()) {
  return `${poolSerViewerKey(adminView)}:${pid}`;
}
function poolGpuCardModelKey(g) {
  if (!g || typeof g !== "object") return "";
  const nm = String(g.name || "").trim();
  const mb = finiteNum(g.total);
  const gb = mb != null && mb > 0 ? Math.round(mb / 1024) : 0;
  if (!nm && gb <= 0) return "";
  const bk = String(g.backend || (nm ? "cuda" : "")).toLowerCase();
  return `${bk}|${nm}|${gb}`;
}
function poolGpuModelOptions(p, hostsById) {
  const buckets = new Map();
  for (const h of p?.hosts || []) {
    if (!h || h.returned) continue;
    const eh = hostsById?.get(h.id);
    const gs = eh?.status?.info?.gpus;
    if (Array.isArray(gs) && gs.length) {
      for (const g of gs) {
        const key = poolGpuCardModelKey(g);
        if (!key) continue;
        const nm = String(g.name || "").trim();
        const mb = Math.max(0, finiteNum(g.total) || 0);
        const bk = String(g.backend || (nm ? "cuda" : "")).toLowerCase();
        const cur = buckets.get(key);
        if (cur) { cur.count += 1; if (mb > cur.totalMb) cur.totalMb = mb; }
        else buckets.set(key, {key, name: nm, totalMb: mb, backend: bk, count: 1});
      }
    } else if (Array.isArray(h.gpu_names) && h.gpu_names.length) {
      for (const raw of h.gpu_names) {
        const nm = String(raw || "").trim();
        if (!nm) continue;
        const key = poolGpuCardModelKey({name: nm, total: 0, backend: ""});
        if (!key) continue;
        const cur = buckets.get(key);
        if (cur) cur.count += 1;
        else buckets.set(key, {key, name: nm, totalMb: 0, backend: "", count: 1});
      }
    }
  }
  return [...buckets.values()].map(b => ({
    ...b,
    label: gpuModelShortGb(b.name, b.totalMb, b.backend),
  })).sort((a, b) => b.count - a.count || b.totalMb - a.totalMb || a.label.localeCompare(b.label) || a.key.localeCompare(b.key));
}
function poolActiveGpuFilter(p, options, adminView = poolViewAdmin()) {
  if (!p?.id || !Array.isArray(options) || options.length < 2) {
    if (p?.id) delete POOL_GPU_FILTERS[poolGpuFilterKey(p.id, adminView)];
    return "";
  }
  const fk = poolGpuFilterKey(p.id, adminView);
  const cur = POOL_GPU_FILTERS[fk] || "";
  if (cur && !options.some(o => o.key === cur)) {
    delete POOL_GPU_FILTERS[fk];
    return "";
  }
  return cur;
}
function poolCleanupGpuFilters(activePid, adminView = poolViewAdmin()) {
  const keep = activePid ? poolGpuFilterKey(activePid, adminView) : "";
  for (const k of Object.keys(POOL_GPU_FILTERS)) {
    if (k !== keep) delete POOL_GPU_FILTERS[k];
  }
}
function poolSetGpuFilter(pid, val, adminView = poolViewAdmin()) {
  if (!pid) return;
  const fk = poolGpuFilterKey(pid, adminView);
  if (val) POOL_GPU_FILTERS[fk] = String(val);
  else delete POOL_GPU_FILTERS[fk];
  render("keep");
}
function poolHostMatchesGpuFilter(h, eh, cards, filterKey) {
  if (!filterKey) return {matched: true, matchIndices: null, matchCount: 0, totalCards: cards?.length || 0};
  const gs = cards?.length ? cards.map(c => c.g || c) : (eh?.status?.info?.gpus || []);
  const hit = new Set();
  if (Array.isArray(gs) && gs.length) {
    gs.forEach((g, pos) => {
      if (poolGpuCardModelKey(g) === filterKey) hit.add(g.i ?? g.index ?? pos);
    });
  } else if (Array.isArray(h?.gpu_names) && h.gpu_names.length) {
    h.gpu_names.forEach((nm, pos) => {
      if (poolGpuCardModelKey({name: nm, total: 0, backend: ""}) === filterKey) hit.add(pos);
    });
  }
  return {matched: hit.size > 0, matchIndices: hit, matchCount: hit.size, totalCards: gs.length || (h?.gpu_names?.length || 0)};
}
function poolGpuFilterBar(p, options, activeKey, shownCount, totalCount) {
  if (!Array.isArray(options) || options.length < 2) return "";
  const lbl = esc(t("admin.pool_gf_label"));
  const allLbl = esc(t("admin.pool_gf_all"));
  const ctrl = options.length <= 5
    ? `<div class="seg pool-gpu-seg" role="radiogroup" aria-label="${esc(t("admin.pool_gf_aria"))}">`
      + `<button type="button" role="radio" aria-checked="${!activeKey}" class="${!activeKey ? "on" : ""}" data-pool-gf="" data-pid="${esc(p.id)}">${allLbl}</button>`
      + options.map(o => `<button type="button" role="radio" aria-checked="${activeKey === o.key}" class="${activeKey === o.key ? "on" : ""}" data-pool-gf="${esc(o.key)}" data-pid="${esc(p.id)}">${esc(o.label)}<span class="pool-gf-n num">×${o.count}</span></button>`).join("")
      + `</div>`
    : filterMenu({
      key: "poolgf:" + p.id,
      prefix: t("admin.pool_gf_label"),
      ariaLabel: t("admin.pool_gf_aria"),
      allLabel: t("admin.pool_gf_all"),
      value: activeKey,
      open: popIs("menu:fm:poolgf:" + p.id, ""),
      searchThreshold: 8,
      options: [
        {value: "", label: t("admin.pool_gf_all")},
        ...options.map(o => ({value: o.key, label: o.label, count: `×${o.count}`, search: `${o.label} ${o.name} ${o.backend} ${o.totalMb}`})),
      ],
    });
  const sub = activeKey
    ? `<span class="sm mut num pool-gf-sub">${esc(t("admin.pool_gf_shown", {shown: shownCount, tot: totalCount}))}</span>`
      + `<button type="button" class="btn mini-btn" data-pool-gf="" data-pid="${esc(p.id)}">${esc(t("admin.pool_gf_reset"))}</button>`
    : "";
  return `<div class="pool-gf-bar"><span class="sm mut pool-gf-lbl">${lbl}</span>${ctrl}${sub}</div>`;
}
function poolHistState(pid) {
  if (!PHIST_UI[pid]) PHIST_UI[pid] = {tab: "usage", range: "24h", metric: "gpu", focus: null};
  return PHIST_UI[pid];
}
function poolSeriesData(pid, range, adminView = poolViewAdmin()) {
  const offline = D?._pool_series?.[pid]?.[range];
  if (offline && typeof offline === "object") return {data: offline, busy: false, err: null};
  const c = PSER[poolSerCacheKey(pid, range, adminView)];
  return {data: c?.data || null, busy: !!c?.busy, err: c?.err || null};
}
function poolHistVisiblePid(cr = route()) {
  if (!cr || cr.kind !== "pool") return "";
  const {shared, tab} = poolPageState(cr);
  if (tab === "shared") {
    const cur = shared.length ? pickEntityItem(shared, cr.item, h => h.id) : null;
    return cur ? "host:" + cur.id : "";
  }
  const ps = D.pool?.pools || [];
  if (D.pool?.error || !ps.length) return "";
  const cur = pickEntityItem(ps, cr.item, p => p.id);
  return cur ? cur.id : "";
}
function poolSeriesNeedFetch(pid, range, opts = {}) {
  if (!LIVE || !pid || !poolSerRangeOk(range)) return false;
  if (!opts.force && D?._pool_series?.[pid]?.[range]) return false;
  const adminView = opts.adminView ?? poolViewAdmin();
  const k = poolSerCacheKey(pid, range, adminView), c = PSER[k], gen = D.generated;
  if (!opts.force && PSER_SKIP_ENSURE === k) return false;
  if (c && c.busy && !opts.force) return false;
  if (opts.force) return true;
  if (!c) return true;
  if (c.gen === gen) return false;
  if (c.err && c.errGen === gen) return false;
  // 已有缓存时对未显式强制的后台刷新做最小间隔与快照推进差节流，防跨 D.generated 连续重拉风暴
  if (c.data && typeof c.gen === "number" && typeof gen === "number") {
    const gapS = poolSerGapS(range);
    if (Math.abs(gen - c.gen) < gapS && c.fetchedAt && (Date.now() - c.fetchedAt) < PSER_MIN_REFRESH_MS) return false;
  }
  return true;
}
function schedulePoolSeriesPrewarm(pid, adminView = poolViewAdmin()) {
  if (!LIVE || !pid || document.hidden) return;
  if (D?._pool_series?.[pid]?.["7d"]) return;
  const viewer = poolSerViewerKey(adminView);
  const k7 = poolSerCacheKey(pid, "7d", adminView), c7 = PSER[k7];
  if (c7 && (c7.data || c7.busy || c7.gen === D.generated || (c7.err && c7.errGen === D.generated))) return;
  if (PSER_PREWARM_TIMER) clearTimeout(PSER_PREWARM_TIMER);
  const targetGen = D.generated;
  PSER_PREWARM_TIMER = setTimeout(() => {
    PSER_PREWARM_TIMER = null;
    if (!LIVE || document.hidden || D.generated !== targetGen) return;
    if (poolSerViewerKey() !== viewer || poolHistVisiblePid() !== pid || poolHistState(pid).range !== "24h") return;
    const cur7 = PSER[k7];
    if (cur7 && (cur7.data || cur7.busy || cur7.gen === D.generated || (cur7.err && cur7.errGen === D.generated))) return;
    loadPoolSeries(pid, "7d", {silent: true, adminView});
  }, PSER_PREWARM_DELAY_MS);
}
function ensurePoolSeries(pid, range, opts = {}) {
  if (!poolSeriesNeedFetch(pid, range, opts)) return false;
  const adminView = opts.adminView ?? poolViewAdmin();
  const k = poolSerCacheKey(pid, range, adminView), cur = PSER[k];
  const seq = ++PSER_SEQ;
  PSER[k] = {
    data: cur?.data || null,
    gen: cur?.gen ?? null,
    busy: true,
    err: null,
    errGen: null,
    seq,
    fetchedAt: cur?.fetchedAt || 0,
  };
  setTimeout(() => loadPoolSeries(pid, range, {seq, force: !!opts.force, adminView}));
  return true;
}
async function loadPoolSeries(pid, range, opts = {}) {
  if (!LIVE || !pid || !poolSerRangeOk(range)) return;
  const adminView = opts.adminView ?? poolViewAdmin();
  const viewer = poolSerViewerKey(adminView);
  const k = poolSerCacheKey(pid, range, adminView), gen = D.generated, cur = PSER[k];
  let seq;
  if (opts.seq != null) {
    if (cur?.seq !== opts.seq) return;
    seq = opts.seq;
  } else {
    if (!opts.force && !poolSeriesNeedFetch(pid, range, {adminView})) return;
    seq = ++PSER_SEQ;
  }
  const etagKey = "pser:" + k;
  if (!cur?.data || opts.force) etagClear(etagKey);
  const prevData = cur?.data || null;
  const prevFetchedAt = cur?.fetchedAt || 0;
  PSER[k] = {data: prevData, gen: cur?.gen ?? null, busy: true, err: null, errGen: null, seq, fetchedAt: prevFetchedAt};
  let changed = false, wasOk = false, wasNotModified = false, dataGen = gen;
  try {
    const target = pid.startsWith("host:") ? "host/" + encodeURIComponent(pid.slice(5)) : "pool/" + encodeURIComponent(pid);
    const res = await etagFetch(withScope(`api/${target}/series.json?range=${encodeURIComponent(range)}`), etagKey, {retry: true});
    if (PSER[k]?.seq !== seq) return;
    const nowMs = Date.now();
    wasOk = true;
    if (res.notModified) {
      wasNotModified = true;
      PSER[k] = {data: prevData, gen, busy: false, err: null, errGen: null, seq, fetchedAt: nowMs};
      changed = true;
    } else {
      const body = res.body || null;
      const respGen = typeof body?.generated === "number" && Number.isFinite(body.generated) ? body.generated : gen;
      dataGen = typeof gen === "number" ? Math.max(gen, respGen) : respGen;
      PSER[k] = {data: body, gen: dataGen, busy: false, err: null, errGen: null, seq, fetchedAt: nowMs};
      changed = true;
    }
  } catch (e) {
    if (PSER[k]?.seq !== seq) return;
    PSER[k] = {data: prevData, gen: cur?.gen ?? null, busy: false, err: e.message || String(e), errGen: gen, seq, fetchedAt: prevFetchedAt};
    changed = true;
  }
  const onPoolRange = poolSerViewerKey() === viewer && poolHistVisiblePid() === pid && poolHistState(pid).range === range;
  if (D.generated !== gen) {
    // 刚拿回 200 新数据且差值不大时先立即渲染，不盲目二次全量重拉；仅在 304 确认过期或差值很大时补拉
    const gapS = poolSerGapS(range);
    const staleDelta = typeof dataGen === "number" && typeof D.generated === "number" ? Math.abs(D.generated - dataGen) : gapS;
    const shouldRefetch = wasOk && onPoolRange && !opts.silent && (
      (wasNotModified && staleDelta >= gapS) || staleDelta >= 600
    );
    if (shouldRefetch) ensurePoolSeries(pid, range, {adminView});
    if (changed && onPoolRange) {
      if (shouldRefetch) render(false);
      else {
        const prevSkip = PSER_SKIP_ENSURE;
        PSER_SKIP_ENSURE = k;
        try { render(false); } finally { PSER_SKIP_ENSURE = prevSkip; }
      }
    }
    if (wasOk && !opts.silent && range === "24h" && onPoolRange && !shouldRefetch) schedulePoolSeriesPrewarm(pid, adminView);
    return;
  }
  if (changed && onPoolRange) render(false);
  if (wasOk && !opts.silent && range === "24h" && onPoolRange) schedulePoolSeriesPrewarm(pid, adminView);
}
function poolHistAct(act, pid, val) {
  if (!pid) return;
  const st = poolHistState(pid);
  if (act === "tab" && ["usage", "gpu", "vram", "cpu", "mem"].includes(val)) {
    if (st.tab === val) return;
    st.tab = val;
    render(false);
  } else if (act === "range" && poolSerRangeOk(val)) {
    if (st.range === val) return;
    st.range = val;
    if (PSER_PREWARM_TIMER && val !== "24h") { clearTimeout(PSER_PREWARM_TIMER); PSER_PREWARM_TIMER = null; }
    render(false);
  } else if (act === "metric" && (val === "gpu" || val === "cpu")) {
    if (st.metric === val) return;
    st.metric = val;
    render(false);
  } else if (act === "focus") {
    const next = !val || st.focus === val ? null : val;
    if (st.focus === next) return;
    st.focus = next;
    render(false);
  } else if (act === "retry") {
    loadPoolSeries(pid, st.range, {force: true});
    render(false);
  }
}
const SCH_EXP = new Set();
const poolViewAdmin = () => (typeof isAdminView === "function" ? isAdminView() : (!LIVE || !!ME?.admin));
// 仅用于将「登录账号」映射为人员展示名（如 p.members / project.owner）；已是人员展示名的字段（who / proj_meta.person / user_stats[].name）禁止再调此函数，防止人名与另一账号重名时串人
function poolAccountLabel(acct, p = null) {
  const s = String(acct || "").trim();
  if (!s) return "";
  const low = s.toLowerCase();
  const acc = (D?.accounts || []).find(a => String(a?.name || "").toLowerCase() === low);
  if (acc?.person) return String(acc.person);
  const pools = p ? [p] : (D?.pool?.pools || []);
  for (const pl of pools) {
    for (const r of [...(pl?.user_stats || []), ...(pl?.shares || [])]) {
      if (String(r?.user || "").toLowerCase() === low && r?.name) return String(r.name);
    }
  }
  return s;
}
function poolPersonOfProject(pid, p = null) {
  if (!pid) return "";
  const m = D?.proj_meta?.[pid]?.person;
  if (m) return String(m).trim();
  const sp = (D?.sched?.projects || []).find(x => x.id === pid);
  if (sp?.person) return String(sp.person).trim();
  const pj = (D?.projects || []).find(x => x.id === pid);
  return pj?.owner ? poolAccountLabel(pj.owner, p) : "";
}
function poolSelfColor(p = null, name = "") {
  const s = typeof name === "string" ? name.trim() : "";
  if (s) return personColor(s);
  const selfRow = Array.isArray(p?.user_stats) ? p.user_stats.find(r => r && r.self) : null;
  const cand = String(selfRow?.name || selfRow?.user || (typeof ME !== "undefined" && (ME?.fleet_person || ME?.name)) || D?.disk?.person || "").trim();
  return cand ? personColor(cand) : "var(--accent)";
}
function poolCardColor(pid, admin, p = null) {
  if (!admin) return poolSelfColor(p);
  const person = poolPersonOfProject(pid, p);
  return person ? poolMemColor(person) : color(pid);
}
function poolProjLabel(pid) {
  const nm = pname(pid);
  const person = D?.proj_meta?.[pid]?.person;
  return person && !nm.startsWith(`${person} ·`) ? `${person} · ${nm}` : nm;
}
function poolCardStates(h, eh, admin, p = null) {
  if (!h.online || !eh?.status?.info) return null;
  const hc = hostGpuCards(eh, {
    isOtherJob,
    visibleProject,
    projLabel: poolProjLabel,
    projColor: pid => poolCardColor(pid, admin, p),
    etaOf,
    admin,
  });
  return hc ? hc.cards : null;
}
function poolVramState(h, eh) {
  if (!h.online || !eh?.status?.info) return null;
  const st = eh.status, gs = st.info.gpus || [], running = (st.running || []).filter(j => !j.hold), gprocs = st.gpu_procs || [];
  const byProj = new Map();
  let totMb = 0, usedMb = 0, freeMb = 0, otherMb = 0, extMb = 0, unknownMb = 0, unavailMb = 0;
  for (const g of gs) {
    const gTot = Math.max(0, Number(g.total || 0));
    if (!(gTot > 0)) continue;
    const uInfo = gpuUnacctInfo(eh, g);
    const gUsedRaw = Math.max(0, Number(g.used || 0));
    const gUnacct = uInfo.barMb;
    const effUsed = Math.min(gTot, Math.max(gUsedRaw, uInfo.isExternal ? gUnacct : 0));
    const mine = gprocs.filter(p => p.uuid === g.uuid);
    const cardRuns = running.filter(j => (j.gpus || []).includes(g.uuid));
    const cardProj = new Map();
    let cardOther = 0;
    const jobProcs = mine.filter(p => p.owner === "job" || p.owner === "other_job");
    const nonJobMb = mine.filter(p => p.owner !== "job" && p.owner !== "other_job").reduce((a, p) => a + Math.max(0, Number(p.mb || 0)), 0);
    const estimated = finiteNum(g.vram_est_mb);
    if (estimated != null) {
      const j = cardRuns.find(j => j.use?.vram_by?.[g.uuid] === estimated);
      if (j && !isOtherJob(j) && visibleProject(j.project)) cardProj.set(j.project, estimated);
      else cardOther += estimated;
    } else if (jobProcs.length) {
      for (const p of jobProcs) {
        const mb = Math.max(0, Number(p.mb || 0));
        if (!(mb > 0)) continue;
        if (p.owner === "other_job") {
          cardOther += mb;
          continue;
        }
        if (p.project) {
          if (visibleProject(p.project)) cardProj.set(p.project, (cardProj.get(p.project) || 0) + mb);
          else cardOther += mb;
          continue;
        }
        // 兼容老版本 worker 未下发 gpu_procs[].project：优先按 pid 精确匹配；同名跨项目歧义时按各同名任务 use.vram（缺省均分）分摊，避免全算给第一个项目
        const pidHit = p.pid != null ? (cardRuns.find(j => !isOtherJob(j) && j.pid === p.pid) || running.find(j => !isOtherJob(j) && j.pid === p.pid)) : null;
        if (pidHit) {
          if (visibleProject(pidHit.project)) cardProj.set(pidHit.project, (cardProj.get(pidHit.project) || 0) + mb);
          else cardOther += mb;
          continue;
        }
        const byName = cardRuns.filter(j => !isOtherJob(j) && j.name === p.job);
        const cands = byName.length ? byName : running.filter(j => !isOtherJob(j) && j.name === p.job);
        const uniqPids = [...new Set(cands.map(j => j.project).filter(Boolean))];
        if (uniqPids.length === 1) {
          const pid = uniqPids[0];
          if (visibleProject(pid)) cardProj.set(pid, (cardProj.get(pid) || 0) + mb);
          else cardOther += mb;
        } else if (uniqPids.length > 1) {
          const weights = cands.map(j => {
            const vb = finiteNum(j.use?.vram_by?.[g.uuid]);
            if (vb != null && vb > 0) return vb;
            const ng = Math.max(1, (j.gpus || []).length);
            const raw = Number(j.use?.vram || 0) / ng;
            return Number.isFinite(raw) && raw > 0 ? raw : 0;
          });
          const hasVram = weights.some(x => x > 0);
          const ws = hasVram ? weights : cands.map(() => 1);
          const wSum = ws.reduce((a, x) => a + x, 0);
          cands.forEach((j, idx) => {
            const share = wSum > 0 ? mb * ws[idx] / wSum : 0;
            if (!(share > 0)) return;
            if (visibleProject(j.project)) cardProj.set(j.project, (cardProj.get(j.project) || 0) + share);
            else cardOther += share;
          });
        } else {
          cardOther += mb;
        }
      }
    } else if (cardRuns.length && !uInfo.isUnsplit && !uInfo.isUnavailable) {
      // gpu_procs 缺失或未采到任务进程时，仅在显存归属可核实时按逐卡 use.vram_by（无则按 use.vram / 卡数；缺省均分）分摊扣除外部/保活后的已用显存
      const avail = Math.max(0, effUsed - nonJobMb - (uInfo.isExternal ? gUnacct : 0));
      if (avail > 0) {
        const shares = cardRuns.map(j => {
          const vb = finiteNum(j.use?.vram_by?.[g.uuid]);
          if (vb != null && vb > 0) return vb;
          const ng = Math.max(1, (j.gpus || []).length);
          const raw = Number(j.use?.vram || 0) / ng;
          return Number.isFinite(raw) && raw > 0 ? raw : 0;
        });
        const hasVram = shares.some(x => x > 0);
        const weights = hasVram ? shares : cardRuns.map(() => 1);
        const wSum = weights.reduce((a, x) => a + x, 0);
        if (wSum > 0) {
          cardRuns.forEach((j, idx) => {
            const mb = avail * weights[idx] / wSum;
            if (!(mb > 0)) return;
            if (!isOtherJob(j) && visibleProject(j.project)) cardProj.set(j.project, (cardProj.get(j.project) || 0) + mb);
            else cardOther += mb;
          });
        }
      }
    }
    // 逐卡归一化：确保可见项目 + 他人占用不超过该卡有效已用显存，剩余按归属分入未归属 / 查询失败 / 外部
    const rawJobSum = [...cardProj.values()].reduce((a, x) => a + x, 0) + cardOther;
    const jobCap = Math.min(effUsed, rawJobSum);
    const scale = rawJobSum > 0 ? jobCap / rawJobSum : 0;
    for (const [pid, mb] of cardProj.entries()) byProj.set(pid, (byProj.get(pid) || 0) + mb * scale);
    otherMb += cardOther * scale;
    const remMb = Math.max(0, effUsed - jobCap);
    if (uInfo.isUnsplit || estimated != null) unknownMb += remMb;
    else if (uInfo.isUnavailable) unavailMb += remMb;
    else extMb += remMb;
    totMb += gTot;
    usedMb += effUsed;
    freeMb += Math.max(0, gTot - effUsed);
  }
  return {totMb, usedMb, freeMb, byProj, otherMb, extMb, unknownMb, unavailMb, gpuCount: gs.length};
}
function poolVramSegs(totMb, byProj, otherMb, extMb, showLabels, projColor = color, unknownMb = 0, unavailMb = 0) {
  if (!(totMb > 0)) return [];
  const raw = [];
  const projs = [...byProj.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  for (const [pid, mb] of projs) {
    if (mb < 10) continue;
    const w = 100 * mb / totMb, nm = poolProjLabel(pid);
    raw.push({w, bg: projColor(pid), label: showLabels ? `${nm} ${mb2g(mb)}G` : ""});
  }
  if (otherMb >= 10) {
    const w = 100 * otherMb / totMb;
    raw.push({w, bg: "var(--faint)", label: showLabels ? `${t("member.sh_st_other")} ${mb2g(otherMb)}G` : ""});
  }
  if (unknownMb >= 10) {
    const w = 100 * unknownMb / totMb;
    raw.push({w, bg: "var(--vram-unknown)", cls: "hatch-soft", label: showLabels ? `${t("member.sh_vram_unattr")} ${mb2g(unknownMb)}G` : ""});
  }
  if (unavailMb >= 10) {
    const w = 100 * unavailMb / totMb;
    raw.push({w, bg: "var(--vram-unavail)", cls: "hatch-soft", label: showLabels ? `${t("member.sh_st_query_fail")} ${mb2g(unavailMb)}G` : ""});
  }
  if (extMb >= 10) {
    const w = 100 * extMb / totMb;
    raw.push({w, bg: "var(--muted)", cls: "hatch", label: showLabels ? `${t("member.sh_st_ext")} ${mb2g(extMb)}G` : ""});
  }
  return poolClipSegs(raw);
}
function poolCpuState(h, eh) {
  if (!h.online || !eh?.status?.info) return null;
  const st = eh.status, info = st.info;
  const rawTot = hostCpuDisplay(info).total;
  const tot = Number.isFinite(rawTot) && rawTot > 0 ? rawTot : 0;
  const rawUsed = info.cpu_used;
  const used = rawUsed != null && Number.isFinite(Number(rawUsed)) ? Math.max(0, Number(rawUsed)) : null;
  const running = (st.running || []).filter(j => !j.hold);
  const gpuJobs = running.filter(j => (j.gpus || []).length > 0);
  const cpuJobs = running.filter(j => !(j.gpus || []).length);
  const byProj = new Map();
  let otherN = 0, otherPureN = 0, otherCores = 0, jobCores = 0;
  // 遍历全部非占位在跑任务（GPU 任务 + 纯 CPU 任务一并按项目拆核，不再把 GPU 任务核数混进灰色系统项）
  for (const j of running) {
    const c = Math.max(0, Number(j.use?.cores || 0));
    const isPure = !(j.gpus || []).length;
    jobCores += c;
    if (!isOtherJob(j) && visibleProject(j.project)) {
      const pid = j.project;
      const cur = byProj.get(pid) || {n: 0, pureN: 0, cores: 0, barCores: 0, jobs: [], pureJobs: []};
      cur.n++;
      if (isPure) { cur.pureN++; cur.pureJobs.push(j); }
      cur.cores += c;
      cur.jobs.push(j);
      byProj.set(pid, cur);
    } else {
      otherN++;
      if (isPure) otherPureN++;
      otherCores += c;
    }
  }
  // 逐机归一化分段核数：仅对已知 cpu_used 的主机生效，确保单机与全池各分段之和不超过该机有效已用核数（min(tot, used)）
  const effUsed = used != null && tot > 0 ? Math.min(tot, used) : 0;
  const jobCap = used != null ? Math.min(effUsed, jobCores) : 0;
  const jobScale = jobCores > 0 ? jobCap / jobCores : 0;
  for (const infoP of byProj.values()) infoP.barCores = infoP.cores * jobScale;
  const otherBarCores = otherCores * jobScale;
  const sysCores = used != null ? Math.max(0, effUsed - jobCap) : 0;
  const freeCores = used != null && tot > 0 ? Math.max(0, tot - used) : 0;
  return {tot, used, effUsed, freeCores, gpuJobN: gpuJobs.length, cpuJobN: cpuJobs.length,
    byProj, otherN, otherPureN, otherCores, otherBarCores, jobCores, sysCores};
}
function poolCpuSegs(tot, hasUsed, byProj, otherN, otherBarCores, sysCores, unknownCores, showLabels, withTips = true, projColor = color) {
  if (!(tot > 0)) return [];
  const raw = [];
  if (hasUsed) {
    const projs = [...byProj.entries()].sort((a, b) => b[1].barCores - a[1].barCores || b[1].n - a[1].n || a[0].localeCompare(b[0]));
    for (const [pid, info] of projs) {
      const c = info.barCores;
      if (c <= 0.01) continue;
      const w = 100 * c / tot, nm = poolProjLabel(pid);
      const pureTxt = info.pureN > 0 ? t("member.sh_cpu_pure_sfx", {n: info.pureN}) : "";
      raw.push({w, bg: projColor(pid), label: showLabels ? `${nm} ${g1(c)}${t("member.sh_unit_core_short")}` : "",
        ...(withTips ? {tip: t("member.sh_cpu_proj_tip", {nm, n: info.n, pure: pureTxt, used: g1(c), tot: g1(tot), pct: Math.round(Math.min(100, w))})} : {})});
    }
    if (otherBarCores > 0.01) {
      const w = 100 * otherBarCores / tot;
      raw.push({w, bg: "var(--faint)", label: showLabels ? `${t("member.sh_st_other")} ${g1(otherBarCores)}${t("member.sh_unit_core_short")}` : "",
        ...(withTips ? {tip: t("member.sh_cpu_other_tip", {n: otherN, used: g1(otherBarCores), tot: g1(tot), pct: Math.round(Math.min(100, w))})} : {})});
    }
    if (sysCores > 0.05) {
      const w = 100 * sysCores / tot;
      raw.push({w, bg: "var(--muted)", label: "",
        ...(withTips ? {tip: t("member.sh_cpu_sys_tip", {used: g1(sysCores), tot: g1(tot), pct: Math.round(Math.min(100, w))})} : {})});
    }
  }
  if (unknownCores > 0.05) {
    const w = 100 * unknownCores / tot;
    raw.push({w, bg: "var(--faint)", cls: "hatch", label: "",
      ...(withTips ? {tip: t("member.sh_cpu_unk_tip", {used: g1(unknownCores), tot: g1(tot), pct: Math.round(Math.min(100, w))})} : {})});
  }
  return poolClipSegs(raw);
}
// 单台池主机的内存拆分（#662）：非占位在跑任务的实测 use.ram 按可见项目累加，他人与不可见项目合为他人占用，再经 memParts 逐机归一化
function poolMemState(h, eh) {
  const m = eh?.status?.info?.mem;
  if (!h.online || !m || !(Number(m.limit) > 0)) return null;
  const byProj = new Map();
  let otherRam = 0, jobRam = 0;
  for (const j of (eh.status.running || [])) {
    if (j.hold) continue;
    const r = Math.max(0, Number(j.use?.ram || 0));
    if (!(r > 0)) continue;
    jobRam += r;
    if (!isOtherJob(j) && visibleProject(j.project)) byProj.set(j.project, (byProj.get(j.project) || 0) + r);
    else otherRam += r;
  }
  const mp = memParts(m, jobRam);
  for (const [pid, r] of byProj.entries()) byProj.set(pid, r * mp.scale);
  return {...mp, byProj, otherRam: otherRam * mp.scale};
}
const POOL_CACHE_BG = "color-mix(in srgb, var(--muted) 32%, var(--card))";   // 页缓存：可回收，比「系统与其他」浅，又要和空闲底色分得开
const poolMemSort = byProj => [...byProj.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
// 单机内存明细（全池内存行逐机悬停与机架卡内存栏悬停共用）
const poolMemDets = M => [...poolMemSort(M.byProj).map(([pid, r]) => [poolProjLabel(pid), r]),
  [t("member.sh_mem_other"), M.otherRam], [t("member.sh_mem_sys"), M.sys], [t("member.sh_mem_cache"), M.cache]].filter(([, r]) => r >= 0.05).map(([nm, r]) => `${nm} ${g1(r)}G`);
function poolMemSegs(M, withTips = true, projColor = color) {
  if (!(M.lim > 0)) return [];
  const raw = [], pc = v => Math.round(Math.min(100, 100 * v / M.lim));
  for (const [pid, r] of poolMemSort(M.byProj)) {
    if (r < 0.05) continue;
    const nm = poolProjLabel(pid);
    raw.push({w: 100 * r / M.lim, bg: projColor(pid), ...(withTips ? {tip: t("member.sh_mem_seg_tip", {nm, used: g1(r), lim: g1(M.lim), pct: pc(r)})} : {})});
  }
  if (M.otherRam >= 0.05) raw.push({w: 100 * M.otherRam / M.lim, bg: "var(--faint)", ...(withTips ? {tip: t("member.sh_mem_seg_tip", {nm: t("member.sh_mem_other"), used: g1(M.otherRam), lim: g1(M.lim), pct: pc(M.otherRam)})} : {})});
  if (M.sys >= 0.05) raw.push({w: 100 * M.sys / M.lim, bg: "var(--muted)", ...(withTips ? {tip: t("member.sh_mem_sys_tip", {used: g1(M.sys), lim: g1(M.lim), pct: pc(M.sys)})} : {})});
  if (M.cache >= 0.05) raw.push({w: 100 * M.cache / M.lim, bg: POOL_CACHE_BG, ...(withTips ? {tip: t("member.sh_mem_cache_tip", {used: g1(M.cache), lim: g1(M.lim), pct: pc(M.cache)})} : {})});
  return poolClipSegs(raw);
}
function poolWaterData(p, hostsById, cpuByHost, memByHost, admin) {
  let totGpus = 0, freeGpus = 0, mpsGpus = 0, gpuRunTot = 0;
  const allBs = [], allRaws = [];
  let vramTotMb = 0, vramUsedMb = 0, vramFreeMb = 0, vramOtherMb = 0, vramExtMb = 0, vramUnknownMb = 0, vramUnavailMb = 0;
  const vramByProj = new Map();
  let cpuTot = 0, cpuUsed = 0, cpuFree = 0, cpuUnknownTot = 0, hasCpuUsed = false;
  let cpuOtherN = 0, cpuOtherBarCores = 0, cpuSys = 0;
  const cpuByProj = new Map();
  const memAll = {lim: 0, used: 0, anon: 0, sys: 0, cache: 0, free: 0, otherRam: 0, byProj: new Map()};
  let onlineN = 0;
  for (const h of p.hosts || []) {
    if (!h.online) continue;
    onlineN++;
    const eh = hostsById?.get(h.id);
    const gs = eh?.status?.info?.gpus;
    if (Array.isArray(gs)) {
      const nG = gs.length;
      if (nG > 0) {
        totGpus += nG;
        freeGpus += Math.max(0, Math.min(nG, h.free_gpus || 0));
        const running = (eh.status.running || []).filter(j => !j.hold);
        gpuRunTot += running.filter(j => (j.gpus || []).length > 0).length;
        for (const g of gs) {
          if (g.backend === "mps") {
            mpsGpus++;
          } else {
            allBs.push(gpuBusy(eh, g.i));
            allRaws.push(g.util);
          }
        }
      }
      const vr = poolVramState(h, eh);
      if (vr && vr.totMb > 0) {
        vramTotMb += vr.totMb;
        vramUsedMb += vr.usedMb;
        vramFreeMb += vr.freeMb;
        vramOtherMb += vr.otherMb;
        vramExtMb += vr.extMb;
        vramUnknownMb += vr.unknownMb || 0;
        vramUnavailMb += vr.unavailMb || 0;
        for (const [pid, mb] of vr.byProj.entries()) vramByProj.set(pid, (vramByProj.get(pid) || 0) + mb);
      }
    } else if (h.gpus > 0) {
      totGpus += h.gpus;
      freeGpus += Math.max(0, Math.min(h.gpus, h.free_gpus || 0));
      gpuRunTot += h.running || 0;
      if (h.util != null) {
        for (let k = 0; k < h.gpus; k++) { allBs.push({now: h.util}); allRaws.push(null); }
      }
      const vt = Math.max(0, Number(h.vram_total_mb || 0));
      const vu = Math.min(vt, Math.max(0, Number(h.vram_used_mb || 0)));
      if (vt > 0) {
        vramTotMb += vt;
        vramUsedMb += vu;
        vramFreeMb += Math.max(0, vt - vu);
        if (admin) vramExtMb += vu;
        else vramOtherMb += vu;
      }
    }
    const cpu = cpuByHost?.get(h.id);
    if (cpu && cpu.tot > 0) {
      cpuTot += cpu.tot;
      cpuOtherN += cpu.otherN;
      if (cpu.used != null) {
        hasCpuUsed = true;
        cpuUsed += cpu.used;
        cpuFree += cpu.freeCores;
        cpuOtherBarCores += cpu.otherBarCores;
        cpuSys += cpu.sysCores;
      } else {
        cpuUnknownTot += cpu.tot;
      }
      for (const [pid, info] of cpu.byProj.entries()) {
        const cur = cpuByProj.get(pid) || {n: 0, pureN: 0, cores: 0, barCores: 0};
        cur.n += info.n;
        cur.pureN += info.pureN;
        cur.cores += info.cores;
        if (cpu.used != null) cur.barCores += info.barCores;
        cpuByProj.set(pid, cur);
      }
    }
    const mem = memByHost?.get(h.id);
    if (mem) {
      for (const k of ["lim", "used", "anon", "sys", "cache", "free", "otherRam"]) memAll[k] += mem[k];
      for (const [pid, r] of mem.byProj.entries()) memAll.byProj.set(pid, (memAll.byProj.get(pid) || 0) + r);
    }
  }
  const uAvg = totGpus > 0 && mpsGpus < totGpus ? utilAvg(allBs, allRaws) : null;
  const U = uAvg ? utilText(uAvg) : null;
  return {
    admin: !!admin,
    onlineN, totGpus, freeGpus, mpsGpus, gpuRunTot, uAvg, U,
    vramTotMb, vramUsedMb, vramFreeMb, vramOtherMb, vramExtMb, vramUnknownMb, vramUnavailMb, vramByProj,
    cpuTot, cpuUsed, cpuFree, cpuUnknownTot, hasCpuUsed, cpuOtherN, cpuOtherBarCores, cpuSys, cpuByProj,
    memAll,
  };
}
const POOL_UTIL_24H_MIN_COV_S = 3600;
function poolUtil24h(p, wd) {
  const metric = (label, value, cov) => Number.isFinite(value) && cov >= POOL_UTIL_24H_MIN_COV_S
    ? `${label} <b class="num">${Math.round(value)}%</b>` : "";
  const alloc = metric(esc(t("admin.pool_u24_alloc")), p.alloc_24h, p.alloc_24h_cov);
  const util = "util_24h" in p ? metric(esc(t("admin.pool_u24_util")), p.util_24h, p.util_24h_cov)
    : metric(esc(t("admin.pool_u24_util")), wd?.uAvg?.d1, wd?.uAvg?.d1cov);
  const text = [alloc, util].filter(Boolean).join(" · ");
  const hint = t("admin.pool_u24_hint");
  return text ? `<span class="pool-top-u24 sm" ${tip(hint)}>${t("admin.pool_u24_wrap", {text})}</span>` : "";
}
function poolGpuModelText(p, hostsById) {
  const rawModels = Array.isArray(p?.gpu_models) && p.gpu_models.length ? p.gpu_models : null;
  const rows = [];
  if (rawModels) {
    for (const m of rawModels) {
      if (!m || !(Number(m.count) > 0)) continue;
      rows.push({name: String(m.name || ""), totalMb: Number(m.total_mb || 0), count: Number(m.count)});
    }
  } else if (hostsById) {
    const buckets = new Map();
    for (const h of p?.hosts || []) {
      if (!h?.online || h.returned) continue;
      const gs = hostsById.get(h.id)?.status?.info?.gpus || [];
      for (const g of gs) {
        if (!g || typeof g !== "object") continue;
        const nm = String(g.name || "").trim();
        const mb = Math.max(0, Number(g.total || 0));
        if (!nm && !(mb > 0)) continue;
        const gb = mb > 0 ? Math.round(mb / 1024) : 0;
        const k = `${nm}|${gb}`;
        const cur = buckets.get(k);
        if (cur) { cur.count += 1; if (mb > cur.totalMb) cur.totalMb = mb; }
        else buckets.set(k, {name: nm, totalMb: mb, count: 1});
      }
    }
    rows.push(...[...buckets.values()].sort((a, b) => b.count - a.count || b.totalMb - a.totalMb || a.name.localeCompare(b.name)));
  }
  if (!rows.length) return "";
  const merged = new Map();
  for (const r of rows) {
    const lbl = gpuModelShortGb(r.name, r.totalMb, "");
    const cur = merged.get(lbl);
    if (cur) { cur.count += r.count; if (r.totalMb > cur.totalMb) cur.totalMb = r.totalMb; }
    else merged.set(lbl, {lbl, count: r.count, totalMb: r.totalMb});
  }
  return [...merged.values()].sort((a, b) => b.count - a.count || b.totalMb - a.totalMb || a.lbl.localeCompare(b.lbl))
    .map(m => `${m.count}×${m.lbl}`).join(" + ");
}
function poolMaxCardTotalMb(p, hostsById) {
  let best = 0;
  for (const m of Array.isArray(p?.gpu_models) ? p.gpu_models : []) {
    const mb = Number(m?.total_mb || 0);
    if (mb > best) best = mb;
  }
  if (best > 0 || !hostsById) return best;
  for (const h of p?.hosts || []) {
    if (!h?.online || h.returned) continue;
    for (const g of hostsById.get(h.id)?.status?.info?.gpus || []) {
      const mb = Number(g?.total || 0);
      if (mb > best) best = mb;
    }
  }
  return best;
}
/**
 * 通用「实时资源水位」卡片外壳（共有池 3 行、共享主机 4 行含本地盘、Colab 池 3 行+底部 CU 摘要共用唯一实现）。
 * @param {{title?: string, rightHtml?: string, rows?: Array<{label: string, barHtml?: string, valHtml?: string, valCls?: string, msgHtml?: string, tipText?: string}>, footerHtml?: string, emptyText?: string}} [opts]
 */
function resWaterBox({title = t("member.sh_res_water_title"), rightHtml = "", rows = [], footerHtml = "", emptyText = t("member.sh_res_water_empty")} = {}) {
  if (!rows.length && !rightHtml && !footerHtml) {
    return `<div class="pool-res-box"><div class="sm mut">${esc(emptyText)}</div></div>`;
  }
  const rowHtml = rows.map(r => {
    const tAttr = r.tipText ? ` ${tip(r.tipText)}` : "";
    if (r.msgHtml) {
      return `<div class="pres-row pres-row-msg"${tAttr}><span class="pres-lbl">${esc(r.label)}</span>${r.msgHtml}</div>`;
    }
    const vCls = r.valCls ? ` ${r.valCls}` : "";
    return `<div class="pres-row"${tAttr}><span class="pres-lbl">${esc(r.label)}</span>${r.barHtml || ""}<span class="pres-val${vCls}">${r.valHtml || ""}</span></div>`;
  }).join("");
  return `<div class="pool-res-box"><div class="pres-hd"><span class="sub" style="margin:0">${esc(title)}</span>${rightHtml ? `<span class="sp"></span>${rightHtml}` : ""}</div><div class="pres-rows">${rowHtml}</div>${footerHtml}</div>`;
}
/**
 * 通用算力池详情折叠区外壳（共有池机架明细与 Colab 池折叠区共用唯一实现）。
 * @param {{cls?: string, attrs?: string, open?: boolean, title: string, metaHtml?: string, badgeHtml?: string, rightHtml?: string, hintText?: string, bodyCls?: string, bodyHtml?: string}} cfg
 */
function poolFoldSec({cls = "", attrs = "", open = false, title, metaHtml = "", badgeHtml = "", rightHtml = "", hintText = t("member.sh_toggle_fold"), bodyCls = "pool-racks-body", bodyHtml = ""}) {
  const c = cls ? ` ${cls}` : "";
  const hint = hintText ? `<span class="pool-fold-hint sm mut nw">${esc(hintText)}</span>` : "";
  return `<details class="dfold pool-racks-fold${c}"${attrs}${open ? " open" : ""}><summary><b>${esc(title)}</b>${metaHtml}${badgeHtml}<span class="sp"></span>${rightHtml}${hint}</summary><div class="${bodyCls}">${bodyHtml}</div></details>`;
}
// 紧凑实时资源水位条（显存 / CPU / 内存；共享主机附带本地盘第 4 行；算力及保活状态放标题栏轻标，#1153）
function poolCompactResBars(p, wd) {
  const {totGpus, mpsGpus, U, uAvg, vramTotMb, vramUsedMb, vramByProj, vramOtherMb, vramExtMb, vramUnknownMb, vramUnavailMb,
    cpuTot, cpuUsed, cpuUnknownTot, hasCpuUsed, cpuOtherN, cpuOtherBarCores, cpuSys, cpuByProj, memAll} = wd;
  const tone = v => v == null ? "" : v >= 95 ? " bad" : v >= 85 ? " warn" : "";
  let utilChip = "";
  const computeLbl = esc(t("member.sh_res_compute"));
  if (totGpus > 0) {
    if (mpsGpus === totGpus) {
      utilChip = `<span class="pres-chip">${computeLbl} <b class="num">MPS</b></span>`;
    } else if (U?.v != null) {
      const allKaOnly = uAvg?.ka != null && !uAvg?.nprobe;
      utilChip = `<span class="pres-chip${tone(Math.round(U.v))}">${computeLbl} <b class="num">${esc(U.big)}</b>${allKaOnly ? `<span class="mut">${esc(t("member.sh_ka_only_paren"))}</span>` : ""}</span>`;
    } else {
      utilChip = `<span class="pres-chip mut">${computeLbl} <b class="num">—</b></span>`;
    }
  }
  const segColor = pid => (wd.admin ? poolCardColor(pid, true, p) : color(pid));
  const coreS = esc(t("member.sh_unit_core_short"));
  const rows = [];
  if (totGpus > 0) {
    if (vramTotMb > 0) {
      const vp = pct(vramUsedMb, vramTotMb) ?? 0;
      const vSegs = poolVramSegs(vramTotMb, vramByProj, vramOtherMb, vramExtMb, false, segColor, vramUnknownMb, vramUnavailMb);
      rows.push({label: t("member.sh_res_vram"), barHtml: segBar(vSegs, {cls: "bar pres-bar"}), valCls: `num${tone(vp)}`, valHtml: `${mb2g(vramUsedMb)}/${mb2g(vramTotMb)}G<b>${vp}%</b>`});
    } else {
      rows.push({label: t("member.sh_res_vram"), barHtml: `<div class="bar pres-bar empty-bar"></div>`, valCls: "sm mut", valHtml: esc(t("common.no_data"))});
    }
  }
  if (cpuTot > 0) {
    const cp = hasCpuUsed ? (pct(cpuUsed, cpuTot) ?? 0) : null;
    const cSegs = poolCpuSegs(cpuTot, hasCpuUsed, cpuByProj, cpuOtherN, cpuOtherBarCores, cpuSys, hasCpuUsed ? cpuUnknownTot : 0, false, false, segColor);
    const valHtml = hasCpuUsed
      ? `${g1(cpuUsed)}/${g1(cpuTot)}${coreS}<b>${cp}%</b>`
      : esc(t("member.sh_total_cores", {n: g1(cpuTot)}));
    rows.push({label: "CPU", barHtml: segBar(cSegs, {cls: hasCpuUsed ? "bar pres-bar" : "bar pres-bar empty-bar"}), valCls: `num${tone(cp)}`, valHtml});
  } else if (wd.onlineN > 0) {
    rows.push({label: "CPU", barHtml: `<div class="bar pres-bar empty-bar"></div>`, valCls: "sm mut", valHtml: esc(t("member.sh_no_cpu_data"))});
  }
  if (memAll.lim > 0) {
    const mp = pct(memAll.used, memAll.lim) ?? 0;
    rows.push({label: t("member.sh_res_mem"), barHtml: segBar(poolMemSegs(memAll, false, segColor), {cls: "bar pres-bar"}), valCls: `num${tone(mp)}`, valHtml: `${g1(memAll.used)}/${g1(memAll.lim)}G<b>${mp}%</b>`});
  } else if (wd.onlineN > 0) {
    rows.push({label: t("member.sh_res_mem"), barHtml: `<div class="bar pres-bar empty-bar"></div>`, valCls: "sm mut", valHtml: esc(t("member.sh_no_mem_data"))});
  }
  const disk = p.sharedHost?.work_disk;
  if (disk?.total > 0) {
    const totB = Number(disk.total), freeB = Math.max(0, Math.min(totB, Number(disk.free || 0)));
    const usedB = Math.max(0, totB - freeB), dp = pct(usedB, totB) ?? 0;
    const freeGb = freeB / GIB, workB = Math.max(0, Math.min(usedB, Number(disk.work_b || 0))), otherB = Math.max(0, usedB - workB);
    const dTone = (disk.stop_gb > 0 && freeGb <= disk.stop_gb) || dp >= 95 ? " bad"
      : (disk.warn_gb > 0 && freeGb <= disk.warn_gb) || dp >= 85 ? " warn" : "";
    const dSegs = [];
    if (dTone) {
      if (usedB > 0) dSegs.push({w: 100 * usedB / totB, bg: dTone === " bad" ? "var(--bad)" : "var(--warn)"});
    } else {
      if (workB > 0) dSegs.push({w: 100 * workB / totB, bg: "var(--accent)"});
      if (otherB > 0) dSegs.push({w: 100 * otherB / totB, bg: "color-mix(in srgb, var(--muted) 58%, var(--soft))"});
    }
    const dTipParts = [t("member.sh_disk_local_tip", {used: GB(usedB), tot: GB(totB), pct: dp, free: GB(freeB)})];
    if (disk.stop_gb > 0) dTipParts.push(t("member.sh_disk_stop_below", {gb: disk.stop_gb}));
    else if (disk.warn_gb > 0) dTipParts.push(t("member.sh_disk_warn_below", {gb: disk.warn_gb}));
    rows.push({label: t("member.sh_res_local_disk"), barHtml: segBar(poolClipSegs(dSegs), {cls: "bar pres-bar"}), valCls: `num${dTone}`, valHtml: `${GB(usedB)}/${GB(totB)}G<b>${dp}%</b>`, tipText: dTipParts.join(" · ")});
  }
  return resWaterBox({rightHtml: utilChip, rows});
}

// 算力池历史用量趋势 SVG 图表与面板（#1153）：4 维实测曲线（空桶断线）+ 管理员/普通用户双视角堆叠占用图
function poolHistTickFmt(t, range) {
  return range === "24h" ? tsHM(t) : tsMD(t);
}
function poolHistRangeTip(t0, bucketS, range, endCap = null) {
  const rawEnd = t0 + bucketS;
  const t1 = typeof endCap === "number" && Number.isFinite(endCap) && endCap > t0 ? Math.min(rawEnd, endCap) : rawEnd;
  const d0 = tsMD(t0), d1 = tsMD(t1);
  return d0 !== d1 ? `${d0} ${tsHM(t0)} ~ ${d1} ${tsHM(t1)}` : `${d0} ${tsHM(t0)} ~ ${tsHM(t1)}`;
}
function poolHistNiceMax(v, minTop = 1) {
  const x = Math.max(minTop, Number(v) || 0);
  if (x <= 0.2) return 0.2;
  if (x <= 0.4) return 0.4;
  if (x <= 0.6) return 0.6;
  if (x <= 1) return 1;
  if (x <= 2) return 2;
  if (x <= 4) return 4;
  if (x <= 8) return Math.ceil(x);
  const mag = Math.pow(10, Math.floor(Math.log10(x)));
  const norm = x / mag;
  const step = norm <= 1.2 ? 1.2 : norm <= 1.5 ? 1.5 : norm <= 2 ? 2 : norm <= 3 ? 3 : norm <= 5 ? 5 : norm <= 8 ? 8 : 10;
  return Math.ceil(step * mag);
}
function poolHistCovText(covered, total, range, opts = null) {
  const steps = opts?.steps || null;
  const stepTxt = steps?.[range] || poolHistRangeMeta(range).step;
  const showPct = opts?.showPct !== false;
  const n = Math.max(0, Number(total) || 0), cov = Math.max(0, Math.min(n, Number(covered) || 0));
  if (!n) return opts?.emptyText || t("member.sh_ph_no_hist");
  if (cov <= 0) return `${stepTxt} · ${opts?.noDataText || t("member.sh_ph_no_data")}`;
  if (!showPct || cov >= n) return stepTxt;
  const miss = n - cov;
  const pctV = Math.floor(100 * cov / n);
  return t("member.sh_ph_cov", {step: stepTxt, pct: pctV, miss});
}
function poolHistChartHtml(yLabels, xLabels, svgHtml, overlayHtml = "") {
  const yHtml = yLabels.map(lbl => `<span>${esc(lbl)}</span>`).join("");
  const xHtml = xLabels.map(lbl => `<span>${esc(lbl)}</span>`).join("");
  return `<div class="ph-grid"><div class="ph-yaxis" aria-hidden="true">${yHtml}</div><div class="ph-plot">${svgHtml}${overlayHtml}</div><div class="ph-xaxis" aria-hidden="true">${xHtml}</div></div>`;
}
/** 构造带空洞断线与孤立单点 HTML 圆点的折线/面积路径（算力池与 Colab 池共用唯一实现，严守 SVG 防拉伸门禁）。 */
function poolHistLinePaths(rawVals, n, X, Y, xPct, yPct, PH, stroke) {
  const linePaths = [], areaPaths = [], soloDots = [];
  let seg = [];
  const flushSeg = () => {
    if (!seg.length) return;
    if (seg.length === 1) {
      const [ix, vy] = seg[0];
      soloDots.push(`<i class="ph-solo" style="left:${xPct(ix)}%;top:${yPct(vy)}%;background:${stroke}" aria-hidden="true"></i>`);
    } else {
      const pts = seg.map(([ix, vy]) => `${X(ix)},${Y(vy)}`);
      linePaths.push(`M${pts.join("L")}`);
      const x0 = X(seg[0][0]), x1 = X(seg[seg.length - 1][0]);
      areaPaths.push(`M${x0},${PH}L${pts.join("L")}L${x1},${PH}Z`);
    }
    seg = [];
  };
  for (let i = 0; i < n; i++) {
    const v = rawVals[i];
    if (typeof v === "number" && Number.isFinite(v)) seg.push([i, v]);
    else flushSeg();
  }
  flushSeg();
  return {linePaths, areaPaths, soloDots};
}
function poolHistLineSvg(p, ser, st) {
  const PW = 500, PH = 160;
  const tsArr = Array.isArray(ser.ts) ? ser.ts : [];
  const n = tsArr.length;
  if (!n) return {svg: `<div class="ph-empty sm mut">${esc(t("member.sh_ph_empty"))}</div>`, foot: `<div class="ph-foot sm mut"><span class="ph-stat">${esc(t("member.sh_ph_no_hist"))}</span></div>`};
  const m = ser.metrics || {}, sum = ser.summary || {};
  const tab = st.tab;
  const cpuUsedArr = Array.isArray(m.cpu_used) ? m.cpu_used : [];
  const cpuPctArr = Array.isArray(m.cpu_pct) ? m.cpu_pct : [];
  const cpuHasUsed = tab === "cpu" && cpuUsedArr.some(v => typeof v === "number" && Number.isFinite(v));
  // 仅当所有有有效 CPU 核数采样的桶均具备配额占比时按百分比画曲线；部分缺配额统一切核数曲线，悬停对有配额桶补充百分比
  const cpuAllHavePct = cpuHasUsed && cpuUsedArr.every((v, i) => !(typeof v === "number" && Number.isFinite(v)) || (typeof cpuPctArr[i] === "number" && Number.isFinite(cpuPctArr[i])));
  const rawVals = tab === "gpu" ? (m.gpu || [])
    : tab === "vram" ? (m.vram_pct || [])
    : tab === "cpu" ? (cpuAllHavePct ? cpuPctArr : cpuUsedArr)
    : (m.mem_pct || []);
  const validVals = rawVals.filter(v => typeof v === "number" && Number.isFinite(v));
  if (!validVals.length) {
    return {
      svg: `<div class="ph-empty sm mut">${esc(t("member.sh_ph_empty_dim", {rng: poolHistRangeMeta(st.range).label}))}</div>`,
      foot: `<div class="ph-foot sm mut"><span class="ph-stat">${esc(poolHistCovText(ser.covered_buckets, n, st.range))}</span></div>`,
    };
  }
  const isPct = tab !== "cpu" || cpuAllHavePct;
  const rawMax = Math.max(...validVals);
  const yMax = isPct ? (rawMax > 100 ? poolHistNiceMax(rawMax, 100) : 100) : poolHistNiceMax(rawMax, 4);
  const stroke = tab === "gpu" ? "var(--accent)" : tab === "vram" ? "#7C4DFF" : tab === "cpu" ? "var(--ok)" : "var(--warn)";
  const X = i => +(n > 1 ? PW * i / (n - 1) : PW / 2).toFixed(1);
  const Y = v => +(PH * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(1);
  const xPct = i => +(n > 1 ? 100 * i / (n - 1) : 50).toFixed(2);
  const yPct = v => +(100 * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(2);
  // 分段路径：null 空桶明确断开不连线、不伪造 0；孤立单点改用 HTML 百分比圆点避免 preserveAspectRatio="none" 拉伸变形
  const {linePaths, areaPaths, soloDots} = poolHistLinePaths(rawVals, n, X, Y, xPct, yPct, PH, stroke);
  const yTicks = isPct && yMax === 100 ? [100, 50, 0] : [yMax, Math.round(yMax / 2), 0];
  const coreS = t("member.sh_unit_core_short");
  const yLabels = yTicks.map(v => isPct ? `${v}%` : `${v}${coreS}`);
  const gridHtml = yTicks.map(v => {
    const y = Y(v);
    return `<line x1="0" x2="${PW}" y1="${y}" y2="${y}" stroke="var(--line)" stroke-dasharray="${v === 0 ? "" : "3 3"}" stroke-width="1" vector-effect="non-scaling-stroke"/>`;
  }).join("");
  const xTickIdxs = n <= 1 ? [0] : [0, Math.round((n - 1) * 0.25), Math.round((n - 1) * 0.5), Math.round((n - 1) * 0.75), n - 1];
  const xLabels = [...new Set(xTickIdxs)].map(ix => poolHistTickFmt(tsArr[ix], st.range));
  const ref90 = tab === "mem" && yMax >= 90
    ? `<line x1="0" x2="${PW}" y1="${Y(90)}" y2="${Y(90)}" stroke="var(--bad)" stroke-dasharray="3 3" stroke-width="1" opacity=".55" vector-effect="non-scaling-stroke"/>` : "";
  const grp = `ph:${p.id}:${st.range}:${tab}`;
  const bucketS = Number(ser.bucket_s || poolHistRangeMeta(st.range).bucketS);
  const endCap = typeof ser.end === "number" && Number.isFinite(ser.end) ? ser.end : null;
  const hTot = Number(ser.hosts_total || 0);
  PHKG[grp] = {
    n,
    xOf: i => X(i),
    xPct: i => xPct(i),
    yPct: i => { const v = rawVals[i]; return typeof v === "number" && Number.isFinite(v) ? yPct(v) : null; },
    at: i => {
      if (i < 0 || i >= n) return "";
      const head = poolHistRangeTip(tsArr[i], bucketS, st.range, endCap);
      const hn = m.hosts_n?.[i] ?? 0;
      const v = rawVals[i];
      if (v == null) return `${head}\n${t("member.sh_ph_tip_none")}`;
      const covLine = hTot > 0 ? "\n" + t("member.sh_ph_tip_hosts", {hn, tot: hTot}) : "";
      if (tab === "gpu") return `${head}\n${t("member.sh_ph_tip_gpu", {v: g1(v)})}${covLine}`;
      if (tab === "vram") {
        const vu = m.vram_used?.[i], vt = m.vram_total?.[i];
        return `${head}\n${vu != null && vt != null ? t("member.sh_ph_tip_vram_pair", {used: g1(vu), tot: g1(vt), pct: g1(v)}) : t("member.sh_ph_tip_vram_pct", {pct: g1(v)})}${covLine}`;
      }
      if (tab === "cpu") {
        const cu = m.cpu_used?.[i], ct = m.cpu_total?.[i], cp = m.cpu_pct?.[i];
        return `${head}\n${t("member.sh_ph_tip_cpu", {used: cu != null ? g1(cu) : "—", tot: ct != null ? ` / ${g1(ct)}` : "", pct: cp != null ? (langResolved() === "en" ? ` (${g1(cp)}%)` : `（${g1(cp)}%）`) : ""})}${covLine}`;
      }
      const mu = m.mem_used?.[i], mt = m.mem_total?.[i];
      return `${head}\n${mu != null && mt != null ? t("member.sh_ph_tip_mem_pair", {used: g1(mu), tot: g1(mt), pct: g1(v)}) : t("member.sh_ph_tip_mem_pct", {pct: g1(v)})}${covLine}`;
    },
  };
  let footL = "";
  const avgLbl = esc(t("member.sh_ph_avg")), peakLbl = esc(t("member.sh_ph_peak"));
  if (tab === "gpu" && sum.gpu?.avg != null) {
    footL = `${avgLbl} <b class="num">${g1(sum.gpu.avg)}%</b> · ${peakLbl} <b class="num">${g1(sum.gpu.peak)}%</b>${sum.gpu.peak_ts ? (langResolved() === "en" ? ` (${esc(poolHistTickFmt(sum.gpu.peak_ts, st.range))})` : `（${esc(poolHistTickFmt(sum.gpu.peak_ts, st.range))}）`) : ""}`;
  } else if (tab === "vram" && sum.vram?.avg_pct != null) {
    const pkExt = sum.vram.peak_used != null && sum.vram.peak_total != null ? ` · ${g1(sum.vram.peak_used)}/${g1(sum.vram.peak_total)}G` : "";
    footL = `${avgLbl} <b class="num">${g1(sum.vram.avg_pct)}%</b> · ${peakLbl} <b class="num">${g1(sum.vram.peak_pct)}%</b>${pkExt}${sum.vram.peak_ts ? (langResolved() === "en" ? ` (${esc(poolHistTickFmt(sum.vram.peak_ts, st.range))})` : `（${esc(poolHistTickFmt(sum.vram.peak_ts, st.range))}）`) : ""}`;
  } else if (tab === "cpu" && sum.cpu?.avg_used != null) {
    const pkPct = sum.cpu.peak_pct, pkPctTs = sum.cpu.peak_pct_ts ?? sum.cpu.peak_ts, pkPctUsed = sum.cpu.peak_pct_used;
    const pkUsed = sum.cpu.peak_used, pkUsedTs = sum.cpu.peak_used_ts ?? sum.cpu.peak_ts;
    if (cpuAllHavePct && sum.cpu.avg_pct != null && pkPct != null) {
      const usedExt = pkPctUsed != null ? ` · ${g1(pkPctUsed)}${esc(coreS)}` : "";
      footL = `${avgLbl} <b class="num">${g1(sum.cpu.avg_pct)}%</b>${langResolved() === "en" ? ` (${g1(sum.cpu.avg_used)}${esc(coreS)})` : `（${g1(sum.cpu.avg_used)}${esc(coreS)}）`} · ${peakLbl} <b class="num">${g1(pkPct)}%</b>${usedExt}${pkPctTs ? (langResolved() === "en" ? ` (${esc(poolHistTickFmt(pkPctTs, st.range))})` : `（${esc(poolHistTickFmt(pkPctTs, st.range))}）`) : ""}`;
    } else {
      footL = `${avgLbl} <b class="num">${g1(sum.cpu.avg_used)}</b> ${esc(t("member.sh_unit_core"))}${sum.cpu.avg_pct != null ? (langResolved() === "en" ? ` (${g1(sum.cpu.avg_pct)}%)` : `（${g1(sum.cpu.avg_pct)}%）`) : ""} · ${peakLbl} <b class="num">${g1(pkUsed)}</b> ${esc(t("member.sh_unit_core"))}${pkUsedTs ? (langResolved() === "en" ? ` (${esc(poolHistTickFmt(pkUsedTs, st.range))})` : `（${esc(poolHistTickFmt(pkUsedTs, st.range))}）`) : ""}`;
    }
  } else if (tab === "mem" && sum.mem?.avg_pct != null) {
    const pkExt = sum.mem.peak_used != null && sum.mem.peak_total != null ? ` · ${g1(sum.mem.peak_used)}/${g1(sum.mem.peak_total)}G` : "";
    footL = `${avgLbl} <b class="num">${g1(sum.mem.avg_pct)}%</b> · ${peakLbl} <b class="num">${g1(sum.mem.peak_pct)}%</b>${pkExt}${sum.mem.peak_ts ? (langResolved() === "en" ? ` (${esc(poolHistTickFmt(sum.mem.peak_ts, st.range))})` : `（${esc(poolHistTickFmt(sum.mem.peak_ts, st.range))}）`) : ""}`;
  }
  const foot = `<div class="ph-foot sm mut"><span class="ph-stat">${footL || esc(t("member.sh_ph_no_sum"))}</span><span class="sp"></span><span class="ph-cov num">${esc(poolHistCovText(ser.covered_buckets, n, st.range))}</span></div>`;
  const svgHtml = `<svg class="ph-svg" viewBox="0 0 ${PW} ${PH}" preserveAspectRatio="none" data-phg="${esc(grp)}" role="img" aria-label="${esc(t("member.sh_ph_line_aria", {name: p.label || p.id}))}">
    ${gridHtml}${ref90}
    ${areaPaths.map(d => `<path d="${d}" fill="${stroke}" fill-opacity="0.16" stroke="none"/>`).join("")}
    ${linePaths.map(d => `<path d="${d}" fill="none" stroke="${stroke}" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>`).join("")}
    <line class="ph-xh" x1="0" x2="0" y1="0" y2="${PH}" stroke="var(--muted)" stroke-width="1" stroke-dasharray="2 2" vector-effect="non-scaling-stroke" visibility="hidden"/>
  </svg>`;
  const overlayHtml = `${soloDots.join("")}<i class="ph-dot" style="--dot-c:${stroke}" hidden aria-hidden="true"></i>`;
  return {svg: poolHistChartHtml(yLabels, xLabels, svgHtml, overlayHtml), foot};
}
function poolHistUsageCtrl(p, st) {
  const btns = [["gpu", t("member.sh_ph_metric_gpu")], ["cpu", t("member.sh_ph_metric_cpu")]].map(([k, lbl]) =>
    `<button type="button" class="ph-mbtn${st.metric === k ? " on" : ""}" aria-pressed="${st.metric === k}" data-ph-metric="${k}" data-pid="${esc(p.id)}">${esc(lbl)}</button>`
  ).join("");
  return `<div class="ph-u-ctrl"><div class="ph-mgrp" role="group" aria-label="${esc(t("member.sh_ph_metric_aria"))}">${btns}</div>${helpTip("pool_hist_usage")}</div>`;
}
function poolHistStackedChart(cfg) {
  const PW = 500, PH = 160;
  const tsArr = Array.isArray(cfg.tsArr) ? cfg.tsArr : [];
  const n = tsArr.length;
  const series = Array.isArray(cfg.series) ? cfg.series : [];
  const focused = cfg.focus ? series.find(sr => sr.key === cfg.focus) || null : null;
  const X = i => +(n > 1 ? PW * i / (n - 1) : PW / 2).toFixed(1);
  const xPct = i => +(n > 1 ? 100 * i / (n - 1) : 50).toFixed(2);
  const xTickIdxs = n <= 1 ? [0] : [0, Math.round((n - 1) * 0.25), Math.round((n - 1) * 0.5), Math.round((n - 1) * 0.75), n - 1];
  const tickFmt = typeof cfg.tickFmt === "function" ? cfg.tickFmt : poolHistTickFmt;
  const xLabels = [...new Set(xTickIdxs)].map(ix => tickFmt(tsArr[ix], cfg.range));
  const bucketS = Number(cfg.bucketS || 600);
  const endCap = typeof cfg.endCap === "number" && Number.isFinite(cfg.endCap) ? cfg.endCap : null;
  const tipRange = cfg.tipRange || cfg.range;
  let yMax = 1, layersHtml = "", overlayHtml = "", grp = "", ariaLbl = "";
  if (focused) {
    const fVals = Array.from({length: n}, (_, i) => Math.max(0, Number(focused.vals[i]) || 0));
    const fill = focused.fill || focused.color;
    yMax = poolHistNiceMax(Math.max(...fVals, 0), cfg.soloMinMax ?? 0.2);
    const Y = v => +(PH * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(1);
    const yPct = v => +(100 * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(2);
    let soloHtml = "";
    if (n === 1) {
      const yTop = Y(fVals[0]);
      layersHtml = `<rect x="0" y="${yTop}" width="${PW}" height="${Math.max(1, PH - yTop)}" fill="${fill}" fill-opacity="${fill.startsWith("url(") ? "0.75" : "0.22"}" stroke="none"/>`;
      soloHtml = `<i class="ph-solo" style="left:${xPct(0)}%;top:${yPct(fVals[0])}%;background:${focused.color}" aria-hidden="true"></i>`;
    } else {
      const pts = fVals.map((v, i) => `${X(i)},${Y(v)}`);
      layersHtml = `<path d="M${X(0)},${PH}L${pts.join("L")}L${X(n - 1)},${PH}Z" fill="${fill}" fill-opacity="${fill.startsWith("url(") ? "0.75" : "0.22"}" stroke="none"/>`
        + `<path d="M${pts.join("L")}" fill="none" stroke="${focused.color}" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>`;
    }
    overlayHtml = `${soloHtml}<i class="ph-dot" style="--dot-c:${focused.color}" hidden aria-hidden="true"></i>`;
    grp = `${cfg.grpPrefix}:${focused.key}`;
    ariaLbl = t("member.sh_ph_solo_aria", {title: cfg.ariaTitle, label: focused.label});
    PHKG[grp] = {
      n, xOf: i => X(i), xPct: i => xPct(i), yPct: i => yPct(fVals[i]),
      at: i => {
        if (i < 0 || i >= n) return "";
        const head = poolHistRangeTip(tsArr[i], bucketS, tipRange, endCap);
        return cfg.soloTipFn(head, focused, fVals[i]);
      },
    };
  } else {
    const stackSeries = series.filter(sr => sr.tot > 0 || (Array.isArray(sr.vals) && sr.vals.some(v => Number(v) > 0)));
    const totals = new Array(n).fill(0);
    for (let i = 0; i < n; i++) {
      let s = 0;
      for (const sr of stackSeries) s += Math.max(0, Number(sr.vals[i]) || 0);
      totals[i] = s;
    }
    yMax = poolHistNiceMax(Math.max(...totals, 0), cfg.stackMinMax ?? 1);
    const Y = v => +(PH * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(1);
    const acc = new Array(n).fill(0);
    const layers = [];
    for (const sr of stackSeries) {
      const base = acc.slice();
      const fill = sr.fill || sr.color;
      for (let i = 0; i < n; i++) acc[i] += Math.max(0, Number(sr.vals[i]) || 0);
      if (n === 1) {
        const yTop = Y(acc[0]), yBot = Y(base[0]);
        layers.push(`<rect x="0" y="${yTop}" width="${PW}" height="${Math.max(1, yBot - yTop)}" fill="${fill}" fill-opacity="${sr.hatch ? "0.75" : "0.52"}" stroke="${sr.color}" stroke-width="1" vector-effect="non-scaling-stroke"/>`);
      } else {
        const topPts = acc.map((v, i) => `${X(i)},${Y(v)}`);
        const botPts = base.map((v, i) => `${X(i)},${Y(v)}`).reverse();
        layers.push(`<path d="M${topPts.join("L")}L${botPts.join("L")}Z" fill="${fill}" fill-opacity="${sr.hatch ? "0.85" : "0.42"}" stroke="none"/>`
          + `<path d="M${topPts.join("L")}" fill="none" stroke="${sr.color}" stroke-width="1.2" opacity="0.85" vector-effect="non-scaling-stroke"/>`);
      }
    }
    layersHtml = layers.join("");
    grp = cfg.grpPrefix;
    ariaLbl = t("member.sh_ph_stack_aria", {title: cfg.ariaTitle});
    PHKG[grp] = {
      n, xOf: i => X(i), xPct: i => xPct(i), yPct: () => null,
      at: i => {
        if (i < 0 || i >= n) return "";
        const head = poolHistRangeTip(tsArr[i], bucketS, tipRange, endCap);
        const parts = stackSeries
          .map(sr => ({label: sr.label, v: Math.max(0, Number(sr.vals[i]) || 0)}))
          .filter(x => x.v > 0.005)
          .sort((a, b) => b.v - a.v);
        return cfg.stackTipFn(head, totals[i], parts);
      },
    };
  }
  const Yg = v => +(PH * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(1);
  const yTicks = [yMax, +(yMax / 2).toFixed(1), 0];
  const yLabels = yTicks.map(v => cfg.yLabelFmt(v));
  const gridHtml = yTicks.map(v => {
    const y = Yg(v);
    return `<line x1="0" x2="${PW}" y1="${y}" y2="${y}" stroke="var(--line)" stroke-dasharray="${v === 0 ? "" : "3 3"}" stroke-width="1" vector-effect="non-scaling-stroke"/>`;
  }).join("");
  const fAttr = cfg.focusAttr || "data-ph-focus";
  const idAttr = cfg.idAttr || "data-pid";
  const pidEsc = esc(cfg.poolId || "");
  const allTip = cfg.withTips ? ` ${tip(t("member.sh_ph_leg_all_tip"))}` : "";
  const allBtn = focused
    ? `<button type="button" class="ph-leg-all" ${fAttr}="" ${idAttr}="${pidEsc}"${allTip}>${esc(t("common.nav_all"))}</button>`
    : "";
  const legItems = series.map(sr => {
    const isOn = !!(focused && focused.key === sr.key);
    const isDim = !!(focused && focused.key !== sr.key);
    const dotCls = sr.hatch ? "dot hatch" : "dot";
    const tAttr = cfg.withTips ? ` ${tip(t(isOn ? "member.sh_ph_leg_on_tip" : "member.sh_ph_leg_off_tip", {label: sr.label}))}` : "";
    return `<button type="button" class="ph-leg-btn${isOn ? " on" : ""}${isDim ? " dim" : ""}" aria-pressed="${isOn}" ${fAttr}="${esc(sr.key)}" ${idAttr}="${pidEsc}"${tAttr}><i class="${dotCls}" style="background:${sr.color}"></i><span class="ph-leg-nm">${esc(sr.label)}</span><b class="num">${g1(sr.tot)}</b><span class="mut">${esc(cfg.totUnit || "")}</span></button>`;
  }).join("");
  const foot = `<div class="ph-foot ph-foot-usage sm"><div class="ph-leg-scroll" role="group" aria-label="${esc(t("member.sh_ph_leg_aria"))}">${allBtn}${legItems}</div>${cfg.footRightHtml || ""}</div>`;
  const svgHtml = `<svg class="ph-svg" viewBox="0 0 ${PW} ${PH}" preserveAspectRatio="none" data-phg="${esc(grp)}" role="img" aria-label="${esc(ariaLbl)}">
    ${cfg.defsHtml || ""}${gridHtml}${layersHtml}
    <line class="ph-xh" x1="0" x2="0" y1="0" y2="${PH}" stroke="var(--muted)" stroke-width="1" stroke-dasharray="2 2" vector-effect="non-scaling-stroke" visibility="hidden"/>
  </svg>`;
  return {svg: poolHistChartHtml(yLabels, xLabels, svgHtml, overlayHtml), foot};
}
function poolHistUsageSvg(p, ser, st, adminView) {
  const tsArr = Array.isArray(ser.ts) ? ser.ts : [];
  const n = tsArr.length;
  const met = st.metric === "cpu" ? "cpu" : "gpu";
  const unit = t(met === "cpu" ? "member.sh_unit_core_short" : "member.sh_unit_gpu_short");
  const unitH = t(met === "cpu" ? "member.sh_unit_core_h" : "member.sh_unit_gpu_h");
  const uObj = ser.usage || {};
  const series = [];
  const safeId = String(p.id || "pool").replace(/[^A-Za-z0-9_-]/g, "_");
  const hatchId = `ph-hatch-${safeId}-${st.range}`;
  if (adminView && uObj.scope === "admin") {
    const mems = Array.isArray(uObj.members) ? uObj.members : [];
    mems.forEach((m, idx) => {
      const vals = Array.isArray(m[met]) ? m[met] : [];
      const tot = Number(met === "cpu" ? m.cpu_h : m.gpu_h) || 0;
      if (tot <= 0 && !vals.some(v => v > 0)) return;
      const lbl = m.label || m.key;
      const col = m.other ? "var(--faint)" : (ser.person_colors?.[lbl] || ser.person_colors?.[m.key] || poolMemColor(lbl, idx));
      series.push({key: m.key, label: m.label || m.key, vals, tot, color: col, fill: col, hatch: !!m.other});
    });
  } else if (uObj.scope === "user") {
    const mine = uObj.mine || {}, others = uObj.others || {};
    const mVals = Array.isArray(mine[met]) ? mine[met] : [];
    const oVals = Array.isArray(others[met]) ? others[met] : [];
    const mH = Number(met === "cpu" ? mine.cpu_h : mine.gpu_h) || 0;
    const oH = Number(met === "cpu" ? others.cpu_h : others.gpu_h) || 0;
    if (mH > 0 || mVals.some(v => v > 0)) {
      const myCol = poolSelfColor(p);
      series.push({key: "mine", label: t("member.sh_ph_mine"), vals: mVals, tot: mH, color: myCol, fill: myCol, hatch: false});
    }
    const mems = Array.isArray(uObj.members) ? uObj.members : [];
    if (mems.length > 0) {
      const len = Math.max(n, oVals.length);
      const memSumVals = new Array(len).fill(0);
      let memSumH = 0;
      mems.forEach((m, idx) => {
        const vals = Array.isArray(m?.[met]) ? m[met] : [];
        const tot = Number(met === "cpu" ? m?.cpu_h : m?.gpu_h) || 0;
        memSumH += tot;
        for (let i = 0; i < vals.length && i < len; i++) memSumVals[i] += Number(vals[i]) || 0;
        if (tot <= 0 && !vals.some(v => v > 0)) return;
        const lbl = String(m?.label || t("member.sh_other_member"));
        const col = ser.person_colors?.[lbl] || poolMemColor(lbl, idx);
        series.push({key: `m:${idx}`, label: lbl, vals, tot, color: col, fill: col, hatch: false});
      });
      // others 已包含 members，仅将超出 members 之和的余量（未绑定或已退池历史）单独画出，绝不双算（#1187）
      const remVals = Array.from({length: len}, (_, i) => {
        const d = (Number(oVals[i]) || 0) - (Number(memSumVals[i]) || 0);
        return d > 1e-3 ? +d.toFixed(4) : 0;
      });
      const remH = oH - memSumH > 0.005 ? +(oH - memSumH).toFixed(2) : 0;
      if (remH > 0 || remVals.some(v => v > 0)) {
        series.push({key: "others_rest", label: t("member.sh_ph_others_rest"), vals: remVals, tot: remH, color: "var(--muted)", fill: `url(#${hatchId})`, hatch: true});
      }
    } else if (oH > 0 || oVals.some(v => v > 0)) {
      series.push({key: "others", label: t("member.sh_ph_others_total"), vals: oVals, tot: oH, color: "var(--muted)", fill: `url(#${hatchId})`, hatch: true});
    }
  }
  const ctrlHtml = poolHistUsageCtrl(p, st);
  if (!n || !series.length) {
    if (st.focus) st.focus = null;
    return {
      svg: `<div class="ph-empty sm mut">${esc(t("member.sh_ph_usage_empty", {rng: poolHistRangeMeta(st.range).label, what: t(met === "cpu" ? "member.sh_ph_usage_cpu" : "member.sh_ph_usage_gpu")}))}</div>`,
      foot: `<div class="ph-foot ph-foot-usage sm mut"><span class="ph-stat">${esc(t("member.sh_ph_usage_foot"))}</span><span class="sp"></span>${ctrlHtml}</div>`,
    };
  }
  if (st.focus && !series.some(sr => sr.key === st.focus)) st.focus = null;
  const rngLbl = poolHistRangeMeta(st.range).near;
  const metLbl = t(met === "cpu" ? "member.sh_ph_eq_cpu" : "member.sh_ph_eq_gpu");
  const defsHtml = `<defs><pattern id="${esc(hatchId)}" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="6" height="6" fill="var(--muted)" fill-opacity="0.22"/><line x1="0" y1="0" x2="0" y2="6" stroke="var(--muted)" stroke-opacity="0.55" stroke-width="2" vector-effect="non-scaling-stroke"/></pattern></defs>`;
  return poolHistStackedChart({
    tsArr,
    series,
    focus: st.focus,
    range: st.range,
    tipRange: st.range,
    bucketS: Number(ser.bucket_s || poolHistRangeMeta(st.range).bucketS),
    endCap: typeof ser.end === "number" && Number.isFinite(ser.end) ? ser.end : null,
    soloMinMax: met === "gpu" ? 0.2 : 1,
    stackMinMax: met === "gpu" ? Math.min(Number(p.gpus || 1), 1) : 2,
    grpPrefix: `ph:${p.id}:${st.range}:usage:${met}`,
    ariaTitle: p.label || p.id,
    yLabelFmt: v => `${Number.isInteger(v) ? v : g1(v)}${unit}`,
    totUnit: unitH,
    focusAttr: "data-ph-focus",
    idAttr: "data-pid",
    poolId: p.id,
    withTips: true,
    defsHtml,
    footRightHtml: ctrlHtml,
    soloTipFn: (head, focused, v) => {
      const valLine = v <= 0.005 ? t("member.sh_ph_solo_none", {label: focused.label}) : t("member.sh_ph_solo_val", {label: focused.label, met: metLbl, v: g1(v), unit});
      return `${head}\n${valLine}\n${t("member.sh_ph_solo_sum", {rng: rngLbl, tot: g1(focused.tot), unitH})}`;
    },
    stackTipFn: (head, tot, parts) => {
      if (tot <= 0.005) return `${head}\n${t(adminView ? "member.sh_ph_stack_none_adm" : "member.sh_ph_stack_none")}`;
      return `${head} · ${t("member.sh_ph_stack_tot", {tot: g1(tot), unit})}\n${parts.map(x => `· ${x.label}${t("member.sh_colon")}${g1(x.v)} ${unit}`).join("\n")}`;
    },
  });
}
function poolHistPanel(p, adminView) {
  const st = poolHistState(p.id);
  ensurePoolSeries(p.id, st.range, {adminView});
  const {data: ser, busy, err} = poolSeriesData(p.id, st.range, adminView);
  const tabs = [
    ["usage", t("member.sh_ph_tab_usage")],
    ["gpu", "GPU"],
    ["vram", t("member.sh_res_vram")],
    ["cpu", "CPU"],
    ["mem", t("member.sh_res_mem")],
  ];
  const tabBtns = tabs.map(([k, lbl]) => `<button type="button" class="ph-tab${st.tab === k ? " on" : ""}" role="tab" aria-selected="${st.tab === k}" data-ph-tab="${k}" data-pid="${esc(p.id)}">${esc(lbl)}</button>`).join("");
  const rngBtns = [["24h", "24h"], ["7d", t("member.sh_rng_7d_short")], ["30d", t("member.sh_rng_30d_short")]].map(([k, lbl]) => `<button type="button" class="ph-rng${st.range === k ? " on" : ""}" aria-pressed="${st.range === k}" data-ph-range="${k}" data-pid="${esc(p.id)}">${esc(lbl)}</button>`).join("");
  let bodyHtml = "", footHtml = "", errNote = "";
  if (ser) {
    const out = st.tab === "usage" ? poolHistUsageSvg(p, ser, st, adminView) : poolHistLineSvg(p, ser, st);
    bodyHtml = `<div class="ph-svg-wrap${busy ? " is-busy" : ""}">${out.svg}</div>`;
    footHtml = out.foot;
    if (err) {
      const atTxt = typeof ser.end === "number" && Number.isFinite(ser.end) ? t("member.sh_ph_stale_at", {ts: tsHM(ser.end)}) : "";
      errNote = `<div class="ph-err sm"><span>${esc(t("member.sh_ph_refresh_err", {err, at: atTxt}))}</span><button type="button" class="btn mini-btn" data-ph-retry="1" data-pid="${esc(p.id)}">${esc(t("common.retry"))}</button></div>`;
    }
  } else {
    const emptyMsg = busy ? esc(t("member.sh_ph_loading"))
      : err ? `${esc(t("member.sh_ph_load_err", {err}))}<button type="button" class="btn mini-btn" style="margin-left:6px" data-ph-retry="1" data-pid="${esc(p.id)}">${esc(t("common.retry"))}</button>`
      : esc(t(LIVE ? "member.sh_ph_preparing" : "member.sh_ph_offline"));
    bodyHtml = `<div class="ph-svg-wrap"><div class="ph-empty sm mut">${emptyMsg}</div></div>`;
    footHtml = st.tab === "usage"
      ? `<div class="ph-foot ph-foot-usage sm mut"><span class="ph-stat">${esc(t(busy ? "member.sh_ph_loading_usage" : "member.sh_ph_usage_foot"))}</span><span class="sp"></span>${poolHistUsageCtrl(p, st)}</div>`
      : `<div class="ph-foot sm mut"><span class="ph-stat">${busy ? esc(t("member.sh_ph_loading_curve")) : ""}</span></div>`;
  }
  return `<div class="pool-hist-panel" data-ph-pool="${esc(p.id)}"><div class="ph-hd"><div class="ph-tabs" role="tablist" aria-label="${esc(t("member.sh_ph_tabs_aria"))}">${tabBtns}</div><span class="sp"></span><div class="ph-rngs" role="group" aria-label="${esc(t("member.sh_ph_rngs_aria"))}">${rngBtns}</div></div>${errNote}${bodyHtml}${footHtml}</div>`;
}
function poolRackCard(h, eh, cards, cpu, mem, admin, now, gpuMatch = null) {
  const canGo = !!eh;
  const goAttr = canGo ? ` data-go="${esc(DH.host(h.id))}" tabindex="0" role="button" aria-label="${esc(t("admin.pool_rack_aria", {name: h.label || h.id}))}"` : "";
  const dotBg = eh ? hostDot(eh) : h.returned ? "var(--faint)" : h.online ? "var(--ok)" : "var(--bad)";
  const gpuDiag = eh ? hostGpuDiag(eh) : null;
  const specSrc = cards?.length ? cards : (eh?.status?.info?.gpus?.length ? eh.status.info.gpus : (h.gpu_names || []));
  const specBase = specSrc.length
    ? gpuModelSummary(specSrc, {singleCount: specSrc.length > 1, fallback: h.gpus > 0 ? t("admin.pool_n_cards", {n: h.gpus}) : ""})
    : (h.gpus > 0 ? t("admin.pool_n_cards", {n: h.gpus}) : "");
  const specTxt = specBase && gpuDiag?.backend === "rocm" ? `${specBase} · ${t("common.gpu_rocm_badge")}` : specBase;
  const matchTag = gpuMatch?.matchIndices && gpuMatch.totalCards > 0
    ? `<span class="badge b-info tag-sm num">${esc(t("admin.pool_gf_host_match", {m: gpuMatch.matchCount, tot: gpuMatch.totalCards}))}</span>` : "";
  const isWide = (cards?.length || h.gpus || 0) > 4;
  const rnBadge = eh ? renewChip(eh) : "";
  const mtBadge = eh ? hostMaintBadge(eh, now, {compact: true, noRiskExtra: true}) : "";
  const stBadge = h.returned ? `<span class="badge b-mute">${esc(t("common.hst_returned"))}</span>`
    : !h.online ? (mtBadge || `<span class="badge b-bad">${esc(t("common.offline"))}</span>`)
    : mtBadge || rnBadge || (gpuDiag?.stale ? `<span class="badge b-warn" ${tip(gpuDiag.tip)}>${esc(t("common.gpu_stale_badge"))}</span>`
    : gpuDiag?.errorText ? `<span class="badge ${gpuDiag.badgeCls || "b-warn"}" ${tip(gpuDiag.tip)}>${esc(gpuDiag.badge)}</span>`
    : h.drain ? `<span class="badge b-warn">${esc(t("admin.pool_rack_draining"))}</span>`
    : h.deadline ? `<span class="badge b-mute">${esc(t("admin.pool_rack_deadline"))}</span>` : "");
  const etaTag = h.online && h.gpus > 0
    ? (h.free_gpus > 0
      ? `<span class="prc-free num">${esc(t("admin.pool_rack_free_pair", {free: h.free_gpus, tot: h.gpus}))}</span>`
      : h.until && h.until > now
      ? `<span class="prc-eta num" ${tip(t("admin.pool_rack_eta_tip", {ts: ts(h.until)}))}>${esc(t("admin.pool_rack_busy_for", {dur: dur(h.until - now)}))}</span>`
      : `<span class="prc-busy num">${esc(t("member.sh_pl_full"))}</span>`)
    : "";
  let slotsHtml = "";
  if (h.returned) slotsHtml = `<div class="prc-empty sm mut">${esc(t("admin.pool_rack_empty_returned"))}</div>`;
  else if (!h.online) slotsHtml = `<div class="prc-empty sm mut">${esc(t("admin.pool_rack_empty_offline"))}</div>`;
  else if (cards && !cards.length) {
    slotsHtml = gpuDiag?.hasIssue
      ? `<div class="prc-empty sm mut" ${tip(gpuDiag.tip)}>${esc(gpuDiag.errorText || gpuDiag.tip)}</div>`
      : `<div class="prc-empty sm mut">${esc(t("admin.pool_rack_empty_cpu_only"))}</div>`;
  } else if (cards && cards.length) {
    const colCls = cards.length <= 2 ? " c2" : cards.length <= 4 ? " c4" : " c8";
    const slotHitCls = c => !gpuMatch?.matchIndices ? "" : (gpuMatch.matchIndices.has(c.i) ? " match" : " dim");
    slotsHtml = `<div class="pslots${colCls}">${cards.map(c => {
      const mCls = slotHitCls(c);
      if (c.state === "hold") {
        const eta = c.hold?.until ? `<span class="ps-eta num">${tsHM(c.hold.until)}</span>` : "";
        const sub = c.hold?.label || t("common.hold_default");
        return `<div class="pslot hold${mCls}" ${tip(c.tip)}><div class="ps-top"><span class="ps-id num">#${c.i}</span><span class="ps-nm">${esc(t("common.gcell_drain_lbl"))}</span>${eta}</div><div class="ps-hsub ell">${esc(sub)}</div></div>`;
      }
      if (c.kind === "free") {
        return `<div class="pslot free${mCls}" ${tip(c.tip)}><div class="ps-top"><span class="ps-id num">#${c.i}</span><span class="ps-nm">${esc(t("common.gcell_free"))}</span>${c.hasKa ? `<span class="ps-ka">${esc(t("common.keepalive"))}</span>` : ""}</div></div>`;
      }
      const namedOther = c.kind === "other_proj" && !!c.person;
      const cls = c.kind === "run" ? "run" : c.kind === "other_proj" ? (namedOther ? "other named" : "other") : "ext";
      const grpAttr = c.groupKey ? ` data-jgrp="${esc(h.id + ":" + c.groupKey)}"` : "";
      const mgBadge = c.groupSize > 1 ? `<span class="ps-mg num">${esc(t("admin.pool_n_cards_tight", {n: c.groupSize}))}</span>` : "";
      const sty = c.kind === "run" || namedOther ? ` style="--sc:${c.bg}"` : "";
      const memTxt = finiteNum(c.g?.total) > 0
        ? (cards.length > 4
          ? `${finiteNum(c.g?.used) != null ? Math.round(c.g.used / 1024) + "G" : "—"}`
          : `${finiteNum(c.g?.used) != null ? Math.round(c.g.used / 1024) : "—"}/${Math.round(c.g.total / 1024)}G`)
        : "—";
      const uPct = c.utilV != null ? Math.max(0, Math.min(100, c.utilV)) : 0;
      const utilTxt = c.utilV != null ? c.util : "—";
      const ubar = segBar(c.utilV != null ? [{w: uPct, bg: c.bg}] : [], {cls: "bar ps-bar ps-bar-u"});
      const vbar = segBar(finiteNum(c.g?.total) > 0 && finiteNum(c.g?.used) != null ? [{w: c.vPct, bg: c.bg, op: 0.52}] : [], {cls: "bar ps-bar"});
      const ltBtn = c.kind === "run" && c.job?.project && c.job?.name && visibleProject(c.job.project)
        ? jobLogTailBtn(c.job, {hostObj: eh || h, cls: "ps-lt"})
        : "";
      return `<div class="pslot ${cls}${mCls}"${sty}${grpAttr} ${tip(c.tip)}><div class="ps-top"><span class="ps-id num">#${c.i}</span><span class="ps-nm">${esc(c.label)}</span>${mgBadge}${ltBtn}</div><div class="ps-bars"><div class="ps-brow"><span class="ps-blbl">${esc(t("colab.rack_bar_compute"))}</span>${ubar}<span class="ps-bval num">${utilTxt}</span></div><div class="ps-brow"><span class="ps-blbl">${esc(t("colab.rack_bar_vram"))}</span>${vbar}<span class="ps-bval num">${memTxt}</span></div></div></div>`;
    }).join("")}</div>`;
  } else {
    slotsHtml = `<div class="prc-empty sm mut">${esc(t("admin.pool_rack_empty_online_free", {free: h.free_gpus, tot: h.gpus}))}</div>`;
  }
  const segColor = pid => (admin ? poolCardColor(pid, true) : color(pid));
  let cpuRowHtml = "", cpuTagsHtml = "", memRowHtml = "";
  if (h.online && cpu && cpu.tot > 0) {
    const cSegs = poolCpuSegs(cpu.tot, cpu.used != null, cpu.byProj, cpu.otherN, cpu.otherBarCores, cpu.sysCores, 0, false, true, segColor);
    const valTxt = esc(t("admin.pool_rack_cpu_val", {used: cpu.used != null ? g1(cpu.used) : "—", tot: g1(cpu.tot)}));
    const tipLines = [cpu.used != null ? t("admin.pool_rack_cpu_tip_used", {used: g1(cpu.used), tot: g1(cpu.tot)}) : t("admin.pool_rack_cpu_tip_tot", {tot: g1(cpu.tot)})];
    const tags = [];
    for (const [pid, info] of [...cpu.byProj.entries()].sort((a, b) => b[1].barCores - a[1].barCores || b[1].n - a[1].n || a[0].localeCompare(b[0]))) {
      const nm = poolProjLabel(pid), bg = segColor(pid);
      const jLines = info.jobs.map(j => {
        const e = etaOf({...j, h: eh});
        const c = j.use?.cores ? t("admin.pool_rack_cores_inline", {n: g1(j.use.cores)}) : "";
        return `· ${nm} / ${j.name}${c}${e ? t("admin.pool_rack_eta_paren", {ts: tsNear(e.ts)}) : ""}`;
      });
      tipLines.push(...jLines);
      if (info.pureN > 0) {
        const pLines = info.pureJobs.map(j => {
          const e = etaOf({...j, h: eh});
          const c = j.use?.cores ? t("admin.pool_rack_cores_inline", {n: g1(j.use.cores)}) : "";
          return `· ${nm} / ${j.name}${c}${e ? t("admin.pool_rack_eta_paren", {ts: tsNear(e.ts)}) : ""}`;
        });
        tags.push(`<span class="prc-ctag" style="--sc:${bg}" ${tip([t("admin.pool_rack_pure_cpu_tip", {nm, n: info.pureN}), ...pLines].join("\n"))}>${esc(nm)}${info.pureN > 1 ? ` ×${info.pureN}` : ""}</span>`);
      }
    }
    if (cpu.otherN > 0) {
      const oTip = t("admin.pool_rack_other_cpu_tip", {n: cpu.otherN, pure: cpu.otherPureN > 0 ? t("admin.pool_rack_other_pure_paren", {n: cpu.otherPureN}) : "", cores: cpu.otherCores >= 0.05 ? t("admin.pool_rack_other_cores_sfx", {n: g1(cpu.otherCores)}) : ""});
      tipLines.push(`· ${oTip}`);
    }
    if (cpu.otherPureN > 0) {
      const opTip = t("admin.pool_rack_other_pure_tip", {n: cpu.otherPureN});
      tags.push(`<span class="prc-ctag other" ${tip(opTip)}>${esc(t("admin.pool_rack_other_pure_tag", {n: cpu.otherPureN}))}</span>`);
    }
    const cBar = segBar(cSegs, {cls: cpu.used != null ? "bar prc-cpu-bar" : "bar prc-cpu-bar empty-bar"});
    cpuRowHtml = `<div class="prc-cpu-row" ${tip(tipLines.join("\n"))}><span class="prc-cpu-lbl">CPU</span>${cBar}<span class="prc-cpu-val num">${valTxt}</span></div>`;
    if (tags.length) cpuTagsHtml = `<div class="prc-cpu-tags">${tags.join("")}</div>`;
  }
  // 单机内存栏（#662）：与 CPU 栏同框同高，分段同全池内存行
  if (mem) {
    const mTip = [t("admin.pool_rack_mem_tip", {used: g1(mem.used), lim: g1(mem.lim), anon: g1(mem.anon), free: g1(mem.free)}), ...poolMemDets(mem).map(x => `· ${x}`)];
    memRowHtml = `<div class="prc-cpu-row" ${tip(mTip.join("\n"))}><span class="prc-cpu-lbl">${esc(t("member.sh_res_mem"))}</span>${segBar(poolMemSegs(mem, true, segColor), {cls: "bar prc-cpu-bar"})}<span class="prc-cpu-val num">${g1(mem.used)}/${g1(mem.lim)} G</span></div>`;
  }
  const cpuHtml = cpuRowHtml || memRowHtml ? `<div class="prc-cpu">${cpuRowHtml}${memRowHtml}${cpuTagsHtml}</div>` : "";
  let footL = `<span class="prc-ft-l sm mut" title="${esc(h.id)}">${esc(h.id)}</span>`;
  if (h.online) {
    if (cpu && cpu.cpuJobN > 0) {
      footL = `<span class="prc-ft-l sm mut num">${esc(t("admin.pool_rack_ft_gpu_cpu_q", {g: cpu.gpuJobN, c: cpu.cpuJobN, q: h.queued}))}</span>`;
    } else if (cpu && cpu.gpuJobN > 0) {
      footL = `<span class="prc-ft-l sm mut num">${esc(t("admin.pool_rack_ft_gpu_q", {g: cpu.gpuJobN, q: h.queued}))}</span>`;
    } else if (cpu) {
      footL = `<span class="prc-ft-l sm mut num">${esc(t("admin.pool_rack_ft_run_q", {r: 0, q: h.queued}))}</span>`;
    } else {
      footL = `<span class="prc-ft-l sm mut num">${esc(t("admin.pool_rack_ft_run_q", {r: h.running, q: h.queued}))}</span>`;
    }
  }
  const footR = h.lease_end ? `<span class="sm nw">${leaseHtml(h.lease_end, t("common.exp_lease_pre"))}</span>` : "";
  const hostTitle = h.label || h.id;
  return `<div class="prc${!h.online || h.returned ? " off" : ""}${isWide ? " prc-wide" : ""}"${goAttr}>
    <div class="prc-hd"><span class="prc-title"><span class="cdot" style="background:${dotBg}"></span><b class="prc-nm" title="${esc(hostTitle)}">${esc(hostTitle)}</b></span><span class="prc-meta">${specTxt ? `<span class="prc-sp num">${esc(specTxt)}</span>` : ""}${matchTag}${stBadge}${etaTag}</span></div>
    ${slotsHtml}${cpuHtml}
    <div class="prc-ft">${footL}${footR}</div></div>`;
}
function poolCandBar(admin, {inline = false} = {}) {
  if (!admin) return "";
  const hostIds = new Set((D.hosts || []).map(h => h.id));
  const outHosts = (D.hosts || []).filter(h => !h.pool_id && !isEphemeralHost(h) && !h.borrow && !isLocalDiskHost(h));
  const outFleet = (D.fleet?.servers || []).filter(s => s.manage ? !s.manage.hosted : !hostIds.has(s.id));
  if (!outHosts.length && !outFleet.length) return "";
  const parts = [
    outHosts.length ? t("admin.pool_cand_hosts_n", {n: outHosts.length}) : "",
    outFleet.length ? t("admin.pool_cand_fleet_n", {n: outFleet.length}) : "",
  ].filter(Boolean).join(" · ");
  const hostChips = outHosts.map(h => {
    const ng = h.status?.info?.gpus?.length, dh = DH.host(h.id);
    return `<a class="pcand-chip" href="${esc(dh)}" data-drw="${esc(dh)}"><span class="cdot" style="background:${hostDot(h)}"></span><b>${esc(h.label || h.id)}</b>${ng != null ? `<span class="mut num">${esc(t("admin.pool_n_cards_tight", {n: ng}))}</span>` : ""}</a>`;
  }).join("");
  const fleetChips = outFleet.map(s => {
    const h = DH.srv(s.id);
    return `<a class="pcand-chip" href="${esc(h)}" data-drw="${esc(h)}"><b>${esc(s.label || s.id)}</b>${s.holder ? `<span class="mut">${esc(s.holder)}</span>` : ""}</a>`;
  }).join("");
  const cls = inline ? "dfold pool-cand pool-cand-inline" : "card pool-cand";
  return `<details class="${cls}"><summary class="pcand-sum">
    <span class="pcand-t">${esc(t("admin.pool_cand_title"))}<span class="mut">${parts}</span></span>
    <span class="sp"></span>
    <span class="sm mut nw">${esc(t("admin.pool_cand_expand"))}</span></summary>
    <div class="pcand-body">
      ${outHosts.length ? `<div class="pcand-grp"><span class="sm mut">${esc(t("admin.pool_cand_hosts_lbl"))}</span><div class="pcand-chips">${hostChips}</div></div>` : ""}
      ${outFleet.length ? `<div class="pcand-grp"><span class="sm mut">${esc(t("admin.pool_cand_fleet_lbl"))}</span><div class="pcand-chips">${fleetChips}</div></div>` : ""}
      <div class="row wrap" style="gap:8px;margin-top:6px">${poolNewBtn("mini-btn")}<a class="btn mini-btn" href="#/hosts/scm">${esc(t("member.home_hosts_go_scm"))}</a></div>
    </div></details>`;
}

const poolOccScopeTip = p => t(p?.sharedHost ? "admin.pool_occ_scope_host" : "admin.pool_occ_scope_pool");
function poolShareMeta(p, adminView = poolViewAdmin()) {
  const raw = !p || p.sharedHost || p.owner ? "independent" : String(p.share_state || "independent");
  const state = ["independent", "single", "active", "pending", "unsupported", "unavailable"].includes(raw) ? raw : "independent";
  const group = adminView && p?.share_group ? String(p.share_group) : "";
  const ids = Array.isArray(p?.share_pools) ? p.share_pools.map(x => String(x)).filter(Boolean) : [];
  const totalCount = Number.isInteger(p?.share_pool_count) && p.share_pool_count >= ids.length ? p.share_pool_count : ids.length;
  const labelOf = id => {
    const hit = (D.pool?.pools || []).find(x => x && x.id === id);
    return hit?.label || id;
  };
  const pendingLike = state === "pending" || state === "unsupported" || state === "unavailable";
  if (state === "independent") return {state, group: "", pendingLike: false, scopeLabel: t(p?.sharedHost ? "member.sh_scope_host" : "member.sh_scope_pool"), badgeHtml: "", noteHtml: "", summary: ""};
  if (state === "active") {
    const badgeText = group
      ? t("member.pool_share_badge_active_grp", {group})
      : (totalCount >= 2 ? t("member.pool_share_badge_active_n", {n: totalCount}) : t("member.pool_share_badge_active"));
    const hiddenN = Math.max(0, totalCount - ids.length);
    const listTxt = ids.length ? ids.map(labelOf).join(t("member.sh_sep_comma")) : String(p?.label || p?.id || "");
    const hiddenTxt = hiddenN > 0 ? t("member.pool_share_tip_hidden", {n: hiddenN}) : "";
    const tipTxt = t("member.pool_share_tip_active", {list: listTxt, hidden: hiddenTxt});
    return {
      state, group, pendingLike: false, scopeLabel: t("member.sh_scope_share_group"),
      badgeHtml: `<span class="badge b-ok tag-sm" data-pool-share="active" ${tip(tipTxt)}>${esc(badgeText)}</span>`,
      noteHtml: "",
      summary: badgeText,
    };
  }
  if (state === "single") {
    const badgeText = group ? t("member.pool_share_badge_single_grp", {group}) : t("member.pool_share_badge_single");
    return {
      state, group, pendingLike: false, scopeLabel: t("member.sh_scope_pool"),
      badgeHtml: `<span class="badge b-mute tag-sm" data-pool-share="single" ${tip(t("member.pool_share_tip_single"))}>${esc(badgeText)}</span>`,
      noteHtml: "",
      summary: badgeText,
    };
  }
  const tone = state === "unavailable" ? "b-mute" : "b-warn";
  const badgeText = t(`member.pool_share_badge_${state}`);
  const tipTxt = t(`member.pool_share_tip_${state}`);
  const noteTxt = t(`member.pool_share_note_${state}`);
  return {
    state, group, pendingLike, scopeLabel: t("member.sh_scope_pool"),
    badgeHtml: `<span class="badge ${tone} tag-sm" data-pool-share="${esc(state)}" ${tip(tipTxt)}>${esc(badgeText)}</span>`,
    noteHtml: `<div class="rn-state pool-share-note" data-pool-share-note="${esc(state)}">${esc(noteTxt)}</div>`,
    summary: badgeText,
  };
}
function poolAdminViewData(p) {
  const totalGpus = Math.max(0, Number(p.gpus || 0));
  const freeGpus = Math.max(0, Math.min(totalGpus, Number(p.free_gpus || 0)));
  const schedFreeGpus = Math.min(freeGpus, poolSchedFreeGpus(p));
  const usedGpus = Math.max(0, totalGpus - freeGpus);
  const poolQueued = poolQueuedTotal(p);
  const hasStats = Array.isArray(p.user_stats);
  const hasCrank = typeof p.crank_n === "number";
  let crankN = hasCrank && Number.isInteger(p.crank_n) && p.crank_n >= 2 ? p.crank_n : 0;
  const hlH = Number(p.hl_h) > 0 ? Number(p.hl_h) : (D.sched?.hl_h ?? 24);
  const shareMeta = poolShareMeta(p, true);
  const stats = hasStats ? p.user_stats.map(r => {
    const gpus = Math.max(0, Number(r.gpus || 0));
    const running = Math.max(0, Number(r.running || 0));
    const queued = Math.max(0, Number(r.queued || 0));
    const isPri = !!r.admin_priority;
    const isExempt = !isPri && !!r.fair_exempt;
    const puse = isPri || isExempt ? null : (typeof r.puse === "number" && Number.isFinite(r.puse) ? Math.max(0, r.puse) : null);
    const localPuse = isPri || isExempt ? null : (typeof r.local_puse === "number" && Number.isFinite(r.local_puse) ? Math.max(0, r.local_puse) : null);
    const crank = isPri || isExempt ? null : (Number.isInteger(r.crank) && r.crank >= 1 ? r.crank : null);
    return {
      user: String(r.user || ""),
      name: String(r.name || r.user || "?"),
      pk: r.pk ?? null,
      gpus,
      running,
      queued,
      weight: poolStatWeight(r),
      deserved: isPri || isExempt ? 0 : Math.max(0, Number(r.deserved || 0)),
      active: typeof r.active === "boolean" ? r.active : gpus > 0,
      admin: !!r.admin,
      admin_priority: isPri,
      fair_exempt: isExempt,
      puse,
      local_puse: localPuse,
      crank,
    };
  }) : [];
  let rankScope = shareMeta.scopeLabel;
  // 兼容未下发 pool.crank_n 的旧快照：仅在唯一单池且全局 sched 明确为 pool_only 且 pk 精确命中时回填，始终标注「全局」不冒充本池口径
  if (!hasCrank && !p.sharedHost && (D.pool?.pools || []).length === 1 && D.sched?.pool_only === true && stats.length) {
    const sf = schedFairRanks();
    if (sf.total >= 2) {
      const byPk = new Map();
      for (const sp of D.sched?.projects || []) {
        const pk = pkOf(sp), rk = sf.ranks.get(pk);
        if (rk != null && pk != null) byPk.set(String(pk), {rk, puse: Number(sp.puse || 0)});
      }
      for (const r of stats) {
        if (r.admin_priority || r.fair_exempt) continue;
        const hit = r.pk != null ? byPk.get(String(r.pk)) : null;
        if (hit) { r.crank = hit.rk; if (r.puse == null) r.puse = hit.puse; }
      }
      if (stats.some(r => r.crank != null)) { crankN = sf.total; rankScope = t("admin.pool_scope_global"); }
    }
  }
  const memberGpus = Math.min(usedGpus, +(stats.reduce((a, r) => a + r.gpus, 0)).toFixed(2));
  const extGpus = Math.max(0, +(usedGpus - memberGpus).toFixed(2));
  return {hasStats, stats, totalGpus, freeGpus, schedFreeGpus, usedGpus, memberGpus, extGpus, poolQueued, contended: !!p.contended, crankN, hlH, rankScope};
}
function poolAdminGpuBar(p, info) {
  const {hasStats, stats, totalGpus, freeGpus, schedFreeGpus, usedGpus, memberGpus, extGpus, poolQueued} = info;
  const freeDesc = freeGpus > 0 && schedFreeGpus === 0
    ? t("admin.pool_free_all_drain", {free: freeGpus})
    : schedFreeGpus < freeGpus
      ? t("admin.pool_free_partial_drain", {sched: schedFreeGpus, free: freeGpus})
      : t("admin.pool_free_plain", {free: freeGpus});
  const jointEl = poolJointEligible(p);
  const jointSfx = jointEl > 0 ? t("admin.pool_q_joint_stat_sfx", {n: jointEl}) : "";
  const statTxt = t("admin.pool_adm_stat_line", {used: gpuNum(usedGpus), tot: totalGpus, freeDesc, queued: poolQueued > 0 ? t("admin.pool_stat_queued_sfx", {n: poolQueued}) : ""}) + jointSfx;
  if (totalGpus <= 0) {
    return `<div class="pbar-box pool-slim-wrap"><div class="bar pool-own-bar pool-slim-bar empty-bar" ${tip(t(p.sharedHost ? "admin.pool_no_online_gpu_host" : "admin.pool_no_online_gpu_pool"))}></div><div class="pbar-leg sm mut"><span>${esc(t("admin.pool_no_online_gpu"))}</span><span class="sp"></span><span class="num">${esc(statTxt)}</span></div></div>`;
  }
  const gpuU = esc(t("admin.pool_gpu_unit_sfx"));
  const segs = [], leg = [];
  const activeMemN = hasStats ? stats.filter(r => r.gpus > 0).length : 0;
  const scopeTip = poolOccScopeTip(p);
  if (hasStats && memberGpus > 0.005) {
    const w = 100 * memberGpus / totalGpus;
    const tipStr = t("admin.pool_adm_mem_tip", {used: gpuNum(memberGpus), tot: totalGpus, pct: Math.round(w), active: activeMemN ? t("admin.pool_adm_mem_active_sfx", {n: activeMemN}) : "", scopeTip});
    segs.push({w, bg: "var(--accent)", tip: tipStr});
    leg.push(`<span ${tip(tipStr)}><i class="dot" style="background:var(--accent)"></i>${esc(t("admin.pool_adm_mem_leg"))} <b class="num">${gpuNum(memberGpus)}</b> ${gpuU}${activeMemN ? `<span class="mut">${esc(t("admin.pool_adm_mem_n_paren", {n: activeMemN}))}</span>` : ""}</span>`);
  }
  if (extGpus > 0.05) {
    const w = 100 * extGpus / totalGpus;
    const lbl = t(hasStats ? "admin.pool_adm_ext_lbl" : "admin.pool_occupied_lbl");
    const tipStr = hasStats ? t("admin.pool_adm_ext_tip", {used: gpuNum(extGpus), pct: Math.round(w)}) : t("admin.pool_adm_occ_tip", {used: gpuNum(extGpus), tot: totalGpus});
    segs.push({w, bg: "var(--muted)", cls: "hatch", tip: tipStr});
    leg.push(`<span ${tip(tipStr)}><i class="dot hatch" style="background:var(--muted)"></i>${esc(lbl)} <b class="num">${gpuNum(extGpus)}</b> ${gpuU}</span>`);
  }
  const drainFree = Math.max(0, freeGpus - schedFreeGpus);
  if (schedFreeGpus > 0) {
    const w = 100 * schedFreeGpus / totalGpus;
    const tipStr = t("admin.pool_adm_free_tip", {free: schedFreeGpus, tot: totalGpus, pct: Math.round(w)});
    segs.push({w, bg: "color-mix(in srgb, var(--ok) 36%, var(--card))", cls: "pseg-free", tip: tipStr});
    leg.push(`<span ${tip(tipStr)}><i class="dot free-dot"></i>${esc(t("admin.pool_adm_free_leg"))} <b class="num">${schedFreeGpus}</b> ${gpuU}</span>`);
  }
  if (drainFree > 0) {
    const w = 100 * drainFree / totalGpus;
    const tipStr = t("admin.pool_drain_free_tip", {n: drainFree, tot: totalGpus});
    segs.push({w, bg: "color-mix(in srgb, var(--warn) 34%, var(--card))", cls: "pseg-drain", tip: tipStr});
    leg.push(`<span ${tip(tipStr)}><i class="dot warn-dot"></i>${esc(t("admin.pool_drain_free_leg"))} <b class="num">${drainFree}</b> ${gpuU}</span>`);
  }
  return `<div class="pbar-box pool-slim-wrap">${segBar(poolClipSegs(segs), {cls: "bar pool-own-bar pool-slim-bar", tip: t(p.sharedHost ? "admin.pool_adm_bar_tip_host" : "admin.pool_adm_bar_tip_pool", {tot: totalGpus, stat: statTxt, scopeTip})})}<div class="pbar-leg">${leg.join("")}<span class="pbar-free-leg sm mut num">${esc(statTxt)}${helpTip("pool_weight")}</span></div></div>`;
}
function poolMemberRankings(p, info, opts) {
  const memberView = !!(opts?.memberView || opts?.anon);
  const {hasStats, stats, totalGpus, contended, crankN, hlH} = info;
  const rkScope = info.rankScope || t("member.sh_scope_pool");
  const titleTip = poolOccScopeTip(p);
  if (!hasStats) {
    return poolMemberRankingsHtml({
      title: t("admin.pool_mem_rank_hd"),
      titleTip,
      emptyHtml: esc(t("admin.pool_mem_rank_pending")),
    });
  }
  const makeNamedRow = (r, bg, isSelf) => {
    const isPri = !!r.admin_priority;
    const isExempt = !isPri && !!r.fair_exempt;
    const rkBadge = isPri || isExempt ? ""
      : r.crank != null && crankN >= 2
      ? fairRankBadge(r.crank, crankN, r.puse, r.weight ?? 1, hlH, {cls: "pm-rk", scopeLabel: rkScope})
      : (memberView && r.other && crankN >= 2 ? `<span class="badge b-mute num fair-rk pm-rk" ${tip(t("admin.pool_rk_none_tip", {scope: rkScope}))}>—</span>` : "");
    const meBadge = isSelf ? `<span class="badge b-ok pm-me">${esc(t("member.sh_you"))}</span>` : "";
    const hasW = !isPri && !isExempt && r.weight != null && Number.isFinite(r.weight);
    const hasDes = !isPri && !isExempt && r.deserved != null && Number.isFinite(r.deserved);
    const des = hasDes ? r.deserved : 0;
    const customW = hasW && Math.abs(r.weight - 1) > 1e-6;
    const wBadge = isPri
      ? `<span class="badge b-info pm-w" ${tip(t("member.pool_pri_member_tip"))}>${esc(t("member.pool_pri_badge"))}</span>`
      : isExempt
      ? `<span class="badge b-mute pm-w" ${tip(t("member.pool_exempt_tip"))}>${esc(t("member.pool_exempt_badge"))}</span>`
      : hasW
      ? `<span class="badge ${customW ? "b-ok" : "b-mute"} pm-w num" ${tip(t("admin.pool_w_badge_tip", {scope: rkScope, w: wtxt(r.weight), des: hasDes ? t("admin.pool_w_des_sfx", {des: gpuNum(des)}) : ""}))}>×${wtxt(r.weight)}</span>`
      : `<span class="badge b-mute pm-w num" ${tip(t("admin.pool_w_none_tip"))}>—</span>`;
    const pctInt = totalGpus > 0 ? Math.round(100 * r.gpus / totalGpus) : 0;
    const inQ = hasDes ? Math.min(r.gpus, des) : r.gpus;
    const overQ = hasDes ? Math.max(0, r.gpus - des) : 0;
    const duePct = !isPri && !isExempt && totalGpus > 0 && hasDes && des > 0 ? Math.min(100, 100 * des / totalGpus) : 0;
    const barSegs = [];
    if (totalGpus > 0 && inQ > 0) barSegs.push({w: 100 * inQ / totalGpus, bg});
    if (totalGpus > 0 && overQ > 0) barSegs.push({w: 100 * overQ / totalGpus, bg, cls: "pm-over"});
    const barTip = isPri
      ? t("member.pool_pri_bar_tip", {
        name: r.name, used: gpuNum(r.gpus), tot: totalGpus,
        queued: r.queued > 0 ? t("admin.pool_row_tip_queued", {n: r.queued}) : "",
      })
      : isExempt
      ? `${r.name} · ${t("member.pool_exempt_badge")} (${gpuNum(r.gpus)} / ${totalGpus})`
      : t("admin.pool_row_bar_tip", {
        name: r.name, used: gpuNum(r.gpus), tot: totalGpus, pct: pctInt,
        w: hasW ? t("admin.pool_row_tip_w", {w: wtxt(r.weight)}) : "",
        des: hasDes ? t("admin.pool_w_des_sfx", {des: gpuNum(des)}) : "",
        over: overQ > 0.05 ? t("admin.pool_row_tip_over", {over: gpuNum(overQ)}) : "",
        queued: r.queued > 0 ? t("admin.pool_row_tip_queued", {n: r.queued}) : "",
        line: hasDes ? t("admin.pool_row_tip_line") : "",
      });
    let devBadge = "";
    if (!isPri && !isExempt) {
      if (contended && hasDes && des > 0) {
        if (r.gpus > des + 0.25) {
          devBadge = `<span class="badge b-warn pm-dev" ${tip(t("admin.pool_dev_over_tip", {scope: rkScope}))}>${esc(t("admin.pool_dev_over"))}</span>`;
        } else if (r.gpus < des - 0.25 && r.active) {
          devBadge = `<span class="badge b-ok pm-dev" ${tip(t("admin.pool_dev_under_tip", {scope: rkScope}))}>${esc(t("admin.pool_dev_under"))}</span>`;
        } else if (r.gpus > 0) {
          devBadge = `<span class="badge b-mute pm-dev" ${tip(t("admin.pool_dev_normal_tip", {scope: rkScope}))}>${esc(t("admin.pool_dev_normal"))}</span>`;
        }
      } else if (overQ > 0.25) {
        devBadge = `<span class="badge b-mute pm-dev" ${tip(t("admin.pool_dev_burst_tip", {scope: rkScope}))}>${esc(t("admin.pool_dev_burst"))}</span>`;
      }
    }
    const statMainHtml = `<span class="nw">${t("admin.pool_row_stat_occ", {used: gpuNum(r.gpus), pct: pctInt})}</span>`;
    const statSubHtml = r.queued > 0 ? `<span class="mut nw">${t("admin.pool_row_stat_q", {n: r.queued})}</span>` : "";
    return {
      name: r.name,
      user: r.user,
      other: !!r.other,
      bg,
      isSelf,
      rankHtml: rkBadge,
      badgesHtml: meBadge + wBadge,
      barSegs,
      barTip,
      duePct,
      barEmptyHtml: totalGpus > 0 ? null : `<span class="sm mut">—</span>`,
      statMainHtml,
      statSubHtml,
      badgeHtml: devBadge,
    };
  };
  const emptyMsg = esc(t(Number(info.usedGpus || 0) > 0.05 ? "admin.pool_mem_empty_none" : (p.sharedHost ? "admin.pool_mem_empty_host" : "admin.pool_mem_empty_pool")));
  // 兼容极老离线匿名快照（user_stats 含 anon: true）：按匿名路径渲染；新快照已下发实名同池成员，走下方实名统一逻辑
  if (memberView && stats.some(r => r.anon)) {
    const anyActive = stats.some(r => r.active || r.gpus > 0 || r.queued > 0);
    if (!anyActive) {
      return poolMemberRankingsHtml({
        title: t("admin.pool_mem_rank_hd"),
        titleTip,
        subtitle: t("admin.pool_mem_hd_anon"),
        emptyHtml: emptyMsg,
      });
    }
    let anonSeq = 0;
    const rows = stats.map(r => {
      if (r.self && !r.anon) return makeNamedRow(r, poolSelfColor(p, r.name || r.user), true);
      anonSeq += 1;
      const lbl = t("admin.pool_anon_member", {n: anonSeq});
      const pctInt = totalGpus > 0 ? Math.round(100 * r.gpus / totalGpus) : 0;
      const barSegs = totalGpus > 0 && r.gpus > 0 ? [{w: 100 * r.gpus / totalGpus, bg: "var(--muted)", cls: "hatch"}] : [];
      const barTip = t("admin.pool_anon_bar_tip", {lbl, used: gpuNum(r.gpus), tot: totalGpus, pct: pctInt, queued: r.queued > 0 ? t("admin.pool_anon_tip_queued", {n: r.queued}) : ""});
      const statMainHtml = `<span class="nw">${t("admin.pool_row_stat_occ", {used: gpuNum(r.gpus), pct: pctInt})}</span>`;
      const statSubHtml = r.queued > 0 ? `<span class="mut nw">${t("admin.pool_row_stat_q", {n: r.queued})}</span>` : "";
      return {
        name: lbl,
        bg: "var(--muted)",
        isAnon: true,
        anonSeq,
        barSegs,
        barTip,
        barEmptyHtml: totalGpus > 0 ? null : `<span class="sm mut">—</span>`,
        statMainHtml,
        statSubHtml,
      };
    });
    const idleOtherCount = Number(info.idleOtherCount || 0);
    return poolMemberRankingsHtml({
      title: t("admin.pool_mem_rank_hd"),
      titleTip,
      subtitle: t("admin.pool_mem_hd_anon"),
      rows,
      highlightSelf: true,
      anonIdleText: idleOtherCount > 0 ? t("admin.pool_anon_idle_n", {n: idleOtherCount}) : "",
    });
  }
  if (!stats.length) {
    return poolMemberRankingsHtml({
      title: t("admin.pool_mem_rank_hd"),
      titleTip,
      subtitle: t("admin.pool_mem_hd_leg"),
      emptyHtml: emptyMsg,
    });
  }
  const anyActive = stats.some(r => r.active || r.gpus > 0 || r.queued > 0);
  const showInList = r => !!r.admin_priority || r.active || r.gpus > 0 || r.queued > 0
    || (r.weight != null && Math.abs(r.weight - 1) > 1e-6)
    || (memberView && r.self && anyActive);
  const active = stats.filter(showInList);
  const idle = stats.filter(r => !showInList(r));
  const rows = active.map((r, i) => makeNamedRow(r, r.self ? poolSelfColor(p, r.name || r.user) : poolMemColor(r.name || r.user, i), !!r.self));
  let idleCfg = null;
  if (idle.length) {
    const fKey = `idle:${p.id}`;
    const idleRankN = idle.filter(r => r.crank != null && crankN >= 2).length;
    const rkSfx = idleRankN ? t("admin.pool_idle_rank_sfx", {n: idleRankN}) : "";
    const sumLbl = active.length
      ? t("admin.pool_idle_rest", {n: idle.length, rk: rkSfx})
      : t(p.sharedHost ? "admin.pool_idle_all_host" : "admin.pool_idle_all_pool", {n: idle.length, rk: rkSfx});
    idleCfg = {
      foldKey: fKey,
      foldOpen: POOL_FOLDS.has(fKey),
      summary: sumLbl,
      chips: idle.map((r, i) => {
        const bg = r.self ? poolSelfColor(p, r.name || r.user) : poolMemColor(r.name || r.user, i);
        const rkHtml = r.crank != null && crankN >= 2 ? ` <span class="badge ${r.crank === 1 ? "b-ok" : "b-mute"} num fair-rk">#${r.crank}</span>` : "";
        const rkNote = r.crank != null && crankN >= 2 ? ` · ${fairRankTip(r.crank, crankN, r.puse, r.weight ?? 1, hlH, rkScope)}` : "";
        const desNote = !r.fair_exempt && r.deserved != null ? t("admin.pool_idle_des_sfx", {des: gpuNum(r.deserved)}) : "";
        const wNote = r.fair_exempt ? t("member.pool_exempt_badge") : (r.weight != null ? t("admin.pool_idle_w_lbl", {w: wtxt(r.weight)}) : t("admin.pool_w_none_tip"));
        const meTag = r.self ? ` <span class="badge b-ok pm-me">${esc(t("member.sh_you"))}</span>` : "";
        return {name: r.name, bg, tipText: `${r.name}${t("member.sh_colon")}${wNote}${desNote}${rkNote}`, extraHtml: meTag + rkHtml};
      }),
    };
  }
  return poolMemberRankingsHtml({
    title: t("admin.pool_mem_rank_hd"),
    titleTip,
    subtitle: t("admin.pool_mem_hd_leg"),
    emptyHtml: emptyMsg,
    rows,
    highlightSelf: true,
    idle: idleCfg,
  });
}
function poolUserGpuBar(p, u) {
  const {totalGpus, freeGpus, schedFreeGpus, usedGpus, poolQueued, hasStat, myGpus, otherGpus} = u;
  const freeDesc = freeGpus > 0 && schedFreeGpus === 0
    ? t("admin.pool_usr_free_all_drain", {free: freeGpus})
    : schedFreeGpus < freeGpus
      ? t("admin.pool_free_partial_drain", {sched: schedFreeGpus, free: freeGpus})
      : t("admin.pool_free_plain", {free: freeGpus});
  const jointEl = poolJointEligible(p);
  const statTxt = t(p.sharedHost ? "admin.pool_usr_stat_host" : "admin.pool_usr_stat_pool", {used: gpuNum(usedGpus), tot: totalGpus, freeDesc, q: poolQueued}) + (jointEl > 0 ? t("admin.pool_q_joint_stat_sfx", {n: jointEl}) : "");
  if (totalGpus <= 0) {
    return `<div class="pbar-box pool-slim-wrap"><div class="bar pool-own-bar pool-slim-bar empty-bar" ${tip(t(p.sharedHost ? "admin.pool_no_online_gpu_host" : "admin.pool_no_online_gpu_pool"))}></div><div class="pbar-leg sm mut"><span>${esc(t("admin.pool_no_online_gpu"))}</span><span class="sp"></span><span class="num">${esc(statTxt)}</span></div></div>`;
  }
  const gpuU = esc(t("admin.pool_gpu_unit_sfx"));
  const myCol = poolSelfColor(p);
  const scopeTip = poolOccScopeTip(p);
  const mineTip = myGpus != null ? t("admin.pool_usr_mine_tip", {used: gpuNum(myGpus), tot: totalGpus, pct: Math.round(100 * myGpus / totalGpus), scopeTip}) : scopeTip;
  const segs = [];
  if (myGpus != null && myGpus > 0) segs.push({w: 100 * myGpus / totalGpus, bg: myCol, tip: mineTip});
  if (otherGpus > 0.05) {
    const oLbl = hasStat ? t("member.page_tl_other_occ") : t("admin.pool_occupied_lbl");
    segs.push({w: 100 * otherGpus / totalGpus, bg: "var(--muted)", cls: "hatch", tip: t("admin.pool_usr_other_tip", {lbl: oLbl, used: gpuNum(otherGpus), tot: totalGpus, pct: Math.round(100 * otherGpus / totalGpus)})});
  }
  const drainFree = Math.max(0, freeGpus - schedFreeGpus);
  if (schedFreeGpus > 0) {
    const w = 100 * schedFreeGpus / totalGpus;
    segs.push({w, bg: "color-mix(in srgb, var(--ok) 36%, var(--card))", cls: "pseg-free", tip: t("admin.pool_usr_free_tip", {free: schedFreeGpus, tot: totalGpus})});
  }
  if (drainFree > 0) {
    const w = 100 * drainFree / totalGpus;
    segs.push({w, bg: "color-mix(in srgb, var(--warn) 34%, var(--card))", cls: "pseg-drain", tip: t("admin.pool_drain_free_tip_user", {n: drainFree, tot: totalGpus})});
  }
  const legParts = [
    `<span ${tip(mineTip)}><i class="dot" style="background:${myCol}"></i>${esc(t("member.home_kpi_stat_my_used"))} <b class="num">${myGpus != null ? `${gpuNum(myGpus)}` : "—"}</b> ${gpuU}</span>`,
    `<span><i class="dot hatch" style="background:var(--muted)"></i>${esc(hasStat ? t("member.page_tl_other_occ") : t("admin.pool_occupied_lbl"))} <b class="num">${gpuNum(otherGpus)}</b> ${gpuU}</span>`,
  ];
  if (schedFreeGpus > 0 || drainFree === 0) {
    legParts.push(`<span><i class="dot free-dot"></i>${esc(t("admin.pool_usr_free_leg"))} <b class="num">${schedFreeGpus}</b> ${gpuU}</span>`);
  }
  if (drainFree > 0) {
    legParts.push(`<span><i class="dot warn-dot"></i>${esc(t("admin.pool_drain_free_leg"))} <b class="num">${drainFree}</b> ${gpuU}</span>`);
  }
  legParts.push(`<span class="pbar-free-leg sm mut num">${esc(statTxt)}</span>`);
  return `<div class="pbar-box pool-slim-wrap">${segBar(poolClipSegs(segs), {cls: "bar pool-own-bar pool-slim-bar", tip: statTxt})}<div class="pbar-leg">${legParts.join("")}</div></div>`;
}
function poolUserSummaryGridModel(p, u, now = D.generated) {
  const {totalGpus, freeGpus, schedFreeGpus, poolQueued, maxFree, hasStat, myGpus, myQueued, myWeight,
    deservedAll, deservedActive, activeW, contended, crankN, myCrank, myPuse, myLocalPuse, hlH, nextFreeTs, maxCardFreeMb} = u;
  // 格 1 顺位与衰减账面明细：新格式快照以本池 crank_n/my_stat 为唯一权威（严禁被权限裁剪后的 pools.length===1 误导回填全局顺位/进度）；
  // 仅旧快照缺少 pool.crank_n 时回退全局 sched，并始终显式标注「全局」绝不标成「本池」。
  const shareMeta = poolShareMeta(p, false);
  const unitScope = shareMeta.state === "active" ? shareMeta.scopeLabel : t(p.sharedHost ? "member.sh_scope_host" : "member.sh_scope_pool");
  const S = D.sched;
  const hasPoolScope = p != null && ("crank_n" in p);
  const gMy = S ? mySchedGroup(S.projects || []) : [];
  const gPuse = gMy.length ? Number(gMy[0].puse || 0) : null;
  const gHl = S?.hl_h ?? 24;
  let rkBadge = "", cuseTxt = "", cuseTip = "";
  let fairSub = t(contended ? "admin.pool_sum_fair_con" : "admin.pool_sum_fair_solo", {scope: unitScope});
  if (shareMeta.pendingLike) {
    fairSub = t(`admin.pool_sum_share_${shareMeta.state}`);
  } else if (hasPoolScope) {
    if (myCrank != null && crankN >= 2) {
      rkBadge = fairRankBadge(myCrank, crankN, myPuse ?? 0, myWeight, hlH, {prefix: t("admin.pool_sum_rk_pfx"), scopeLabel: unitScope});
    }
    if (myPuse != null) {
      if (shareMeta.state === "active" && myLocalPuse != null) {
        cuseTxt = t("admin.pool_sum_cuse_share", {local: g1(myLocalPuse), total: g1(myPuse)});
        cuseTip = t("admin.pool_sum_cuse_share_tip", {local: g1(myLocalPuse), total: g1(myPuse), hl: wtxt(hlH)});
      } else {
        cuseTxt = t("admin.pool_sum_cuse", {u: g1(myPuse), hl: wtxt(hlH)});
        cuseTip = t("admin.pool_sum_cuse_tip");
      }
    }
    if (contended) fairSub = t(myCrank === 1 ? "admin.pool_sum_fair_con_first" : "admin.pool_sum_fair_con", {scope: unitScope});
    else if (myPuse != null && myPuse > 0.005) fairSub = t("admin.pool_sum_fair_solo_decay", {scope: unitScope});
  } else if (S && !p.sharedHost) {
    if (gMy.length) {
      const sf = schedFairRanks(), gRk = sf.ranks.get(pkOf(gMy[0]));
      if (gRk != null && sf.total >= 2) {
        rkBadge = fairRankBadge(gRk, sf.total, gPuse ?? 0, pwOf(gMy[0]), gHl, {prefix: t("admin.pool_sum_grk_pfx"), scopeLabel: t("admin.pool_scope_global")});
      }
    }
    if (gPuse != null) cuseTxt = t("admin.pool_sum_gcuse", {u: g1(gPuse), hl: wtxt(gHl)});
    const csu = S.cuse_sum ?? 0, {ctotW} = schedOn();
    if (csu >= CUSE_MIN_BASE && gMy.length && ctotW > 0) {
      const uPct = 100 * (gMy[0].puse || 0) / csu, dPct = 100 * pwOf(gMy[0]) / ctotW;
      fairSub = t(uPct < dPct - 5 ? "admin.pool_sum_gfair_low" : uPct > dPct + 5 ? "admin.pool_sum_gfair_high" : "admin.pool_sum_gfair_ok");
    } else if (!contended && S.contended) fairSub = t("admin.pool_sum_gfair_other");
  }
  const hasMultiCard = (p.gpu_specs || []).some(x => x.gpus > 1) || (p.hosts || []).some(h => h.gpus > 1);
  const drainOnly = totalGpus > 0 && schedFreeGpus === 0 && freeGpus > 0;
  const runVal = totalGpus <= 0 ? t("admin.pool_sum_run_none") : drainOnly ? t("admin.pool_sum_run_zero") : t("admin.pool_free_plain", {free: schedFreeGpus});
  const shareableGib = schedFreeGpus === 0 && maxCardFreeMb != null && maxCardFreeMb >= 1024 ? Math.floor(maxCardFreeMb / 1024) : 0;
  const runBadge = totalGpus <= 0 ? `<span class="badge b-mute">${esc(t("admin.pool_sum_badge_no_host"))}</span>`
    : schedFreeGpus > 0 ? `<span class="badge b-ok">${esc(t("admin.pool_sum_badge_ready"))}</span>`
    : drainOnly ? `<span class="badge b-warn">${esc(t("admin.pool_sum_badge_drain"))}</span>`
    : `<span class="badge b-warn">${esc(t("admin.pool_sum_badge_full_q"))}</span>`
      + (shareableGib > 0 ? ` <span class="badge b-ok num" ${tip(t("admin.pool_sum_share_tip", {gb: floorGibText(maxCardFreeMb)}))}>${esc(t("admin.pool_sum_max_free_chip", {gb: shareableGib}))}</span>` : "");
  const runSubParts = [];
  if (schedFreeGpus === 0 && totalGpus > 0 && nextFreeTs && nextFreeTs > now) runSubParts.push(t("admin.pool_sum_next_free", {dur: dur(nextFreeTs - now)}));
  if (hasMultiCard && schedFreeGpus > 0) runSubParts.push(t("admin.pool_sum_max_contig", {n: maxFree}));
  if (freeGpus > schedFreeGpus) runSubParts.push(t("admin.pool_sum_extra_drain", {n: freeGpus - schedFreeGpus}));
  runSubParts.push(t(p.sharedHost ? "admin.pool_sum_q_host" : "admin.pool_sum_q_pool", {n: poolQueued}));
  const jointEl = poolJointEligible(p);
  if (jointEl > 0) runSubParts.push(t("admin.pool_q_joint_cnt", {n: jointEl}));
  if (schedFreeGpus > 0 && maxCardFreeMb != null && maxCardFreeMb >= 1024) runSubParts.push(t("admin.pool_sum_max_free_chip", {gb: Math.floor(maxCardFreeMb / 1024)}));
  const showAct = hasStat && deservedActive != null && deservedAll != null && activeW > 0 && Math.abs(deservedActive - deservedAll) >= 0.1 && deservedActive < totalGpus;
  const burstSub = !hasStat ? t("admin.pool_sum_burst_pending")
    : (showAct ? t("admin.pool_sum_burst_active", {des: gpuNum(deservedActive)}) : "")
      + (totalGpus > 0 ? t(p.sharedHost ? "admin.pool_sum_burst_host" : "admin.pool_sum_burst_pool", {tot: totalGpus}) : t("admin.pool_sum_no_gpu"));
  const wBadge = hasStat && Math.abs(myWeight - 1) > 1e-6 ? `<span class="badge b-ok num">×${wtxt(myWeight)}</span>` : "";
  const occBadges = [wBadge, rkBadge].filter(Boolean).join(" ");
  return {
    ariaLabel: t("admin.pool_sum_aria"),
    cards: [
      {
        key: "occ", label: t("admin.pool_sum_k_occ"), labelTip: poolOccScopeTip(p),
        labelBadgesHtml: occBadges ? ` ${occBadges}` : "",
        valueText: hasStat ? t("admin.pool_sum_occ_val", {used: gpuNum(myGpus), q: myQueued}) : t("admin.pool_sum_occ_pending"),
        valueBadgesHtml: "", subText: [cuseTxt, fairSub].filter(Boolean).join(" · "),
        subTip: cuseTxt ? (cuseTip || t("admin.pool_sum_cuse_tip")) : "", numValue: true, numSub: false,
      },
      {
        key: "run", label: t("admin.pool_sum_k_run"), labelTip: "", labelBadgesHtml: "",
        valueText: runVal, valueBadgesHtml: runBadge, subText: runSubParts.join(" · "),
        subTip: "", numValue: true, numSub: true,
      },
      {
        key: "des", label: t("admin.pool_sum_k_des"), labelTip: "", labelBadgesHtml: "",
        valueText: hasStat ? t("admin.pool_sum_des_val", {des: gpuNum(deservedAll)}) : "—",
        valueBadgesHtml: "", subText: burstSub, subTip: "", numValue: true, numSub: false,
      },
    ],
  };
}
function poolUserSummaryGridFromModel(m) {
  const cards = m.cards.map(c => `<div class="pmy-card"><div class="pmy-k"><span${c.labelTip ? " " + tip(c.labelTip) : ""}>${esc(c.label)}</span>${c.labelBadgesHtml}</div><div class="pmy-v${c.numValue ? " num" : ""}">${esc(c.valueText)}${c.valueBadgesHtml ? " " + c.valueBadgesHtml : ""}</div><div class="pmy-s${c.numSub ? " num" : ""}"${c.subTip ? " " + tip(c.subTip) : ""}>${esc(c.subText)}</div></div>`).join("");
  return `<div class="pool-my-grid" aria-label="${esc(m.ariaLabel)}">${cards}</div>`;
}
function poolUserSummaryGrid(p, u, now = D.generated) {
  return poolUserSummaryGridFromModel(poolUserSummaryGridModel(p, u, now));
}
// 池的共享队列一句话（#581、#671，pool.queue_text 同一说法）：共享清单几条、认领中几行、借来的卡、积压几行
function poolQueueText(p) {
  const q = p.queue || {};
  const cl = Object.entries(q.claims || {}).sort(([a], [b]) => a < b ? -1 : 1);
  return [t("admin.pool_q_lists", {n: q.lists || 0}), cl.length ? t("admin.pool_q_claiming", {items: cl.map(([h, n]) => t("admin.pool_q_claim_item", {h, n})).join(t("member.sh_sep_comma"))}) : "",
    q.aid ? t("admin.pool_q_aid", {n: q.aid.n, rows: q.aid.rows}) : "", q.backlog ? t("admin.pool_q_backlog", {n: q.backlog}) : ""].filter(Boolean).join(t("member.sh_sep_semi"));
}
// 算力池排队表本地分段筛选（"all" | "local" | "joint"，仅当存在联合任务时展示）
const POOL_Q_FILTER = Object.create(null);
function poolQueueFilterSet(pid, val) {
  if (!pid) return;
  POOL_Q_FILTER[pid] = (val === "local" || val === "joint") ? val : "all";
  render(false);
}
function poolDetailsQueueModel(p, hostsById) {
  const q = p.queue || {}, pqv = poolQueueView(p);
  if (pqv.needSync) syncPoolQueueMore(p.id);
  const qItems = pqv.items, qTotal = pqv.total;
  const qOther = qItems.filter(isOtherJob).length, qOwn = qItems.length - qOther;
  const qTrunc = !!(pqv.hasMore || qTotal > qItems.length);
  const localCnt = poolQueuedTotal(p), jointEl = poolJointEligible(p);
  const hasJoint = jointEl > 0 || qItems.some(isJointQueueRow);
  const curFilt = hasJoint ? (POOL_Q_FILTER[p.id] || "all") : "all";
  if (!hasJoint && POOL_Q_FILTER[p.id]) delete POOL_Q_FILTER[p.id];
  const shownItems = curFilt === "local" ? qItems.filter(x => !isJointQueueRow(x))
    : curFilt === "joint" ? qItems.filter(isJointQueueRow) : qItems;
  const qCntText = qOther > 0
    ? (qTrunc ? t("admin.pool_q_cnt_split_trunc", {tot: qTotal, shown: qItems.length, own: qOwn, other: qOther}) : t("admin.pool_q_cnt_split", {tot: qTotal, own: qOwn, other: qOther}))
    : (qTrunc ? t("admin.pool_q_cnt_trunc", {tot: qTotal, shown: qItems.length}) : t("admin.pool_q_cnt", {tot: qTotal}));
  let queueBadgesHtml = `<span class="badge b-mute pq-cnt num">${esc(qCntText)}</span>`;
  if (hasJoint) {
    const jw = Number.isFinite(Number(q.joint_waiting)) && Number(q.joint_waiting) > 0 ? Math.floor(Number(q.joint_waiting)) : 0;
    const jTip = t("admin.pool_q_joint_tip", {wait: jw > 0 ? t("admin.pool_q_joint_wait_sfx", {n: jw}) : ""});
    queueBadgesHtml = `<span class="badge b-mute pq-cnt num" data-pq-local="${localCnt}">${esc(t("admin.pool_q_local_cnt", {n: localCnt}))}</span>`
      + `<span class="badge b-acc pq-cnt num" data-pq-joint="${jointEl}" ${tip(jTip)}>${esc(t("admin.pool_q_joint_cnt", {n: jointEl}))}</span>`
      + (qTrunc ? `<span class="sm mut num">${esc(t("admin.pool_q_trunc_loaded", {shown: qItems.length, tot: qTotal}))}</span>` : "");
  }
  const queueFilters = hasJoint
    ? [["all", "admin.pool_q_filter_all"], ["local", "admin.pool_q_filter_local"], ["joint", "admin.pool_q_filter_joint"]].map(([key, lk]) => ({key, label: t(lk)}))
    : [];
  if (!qItems.length && !hasJoint) {
    const fallbackEmptyHtml = q.lists || q.backlog
      ? esc(t("admin.pool_q_empty_with_lists", {text: poolQueueText({queue: q})}))
      : t("admin.pool_q_empty_none", {host: `<code>${esc(p.host_id)}</code>`});
    return {showQueueSection: false, queueHeading: "", queueBadgesHtml: "", queueSummary: "", queueFilter: "all", queueFilterAria: "", queueFilters: [], queueBodyHtml: "", queueEmptyText: "", queueLoadMore: null, fallbackEmptyHtml};
  }
  let queueBodyHtml = "", queueEmptyText = "", queueLoadMore = null;
  if (qItems.length) {
    if (shownItems.length) {
      const qMeta = qTrunc ? {truncatedPools: [{id: p.id, label: p.label || p.id, shown: qItems.length, total: qTotal, canLoadMore: true, loading: pqv.loading, err: pqv.err}]} : null;
      const kp = curFilt === "all" ? "pq:" + p.id : `pq:${p.id}:${curFilt}`;
      const qRows = shownItems.map(item => ({...item, h: item.host ? (hostsById.get(item.host) || {id: item.host, label: item.host}) : null, pool_id: p.id, pool_label: p.label}));
      queueBodyHtml = waitingTable(qRows, true, {fold: true, limit: 5, keyPrefix: kp, flat: true, poolRank: true, waitMeta: qMeta});
    } else {
      const kLbl = t(curFilt === "local" ? "admin.pool_q_filter_local" : "admin.pool_q_filter_joint");
      if (qTrunc && LIVE) {
        queueEmptyText = t("admin.pool_q_filter_empty_more", {shown: qItems.length, tot: qTotal, kind: kLbl});
        queueLoadMore = {pid: p.id, key: `pq:${p.id}:${curFilt}`, label: pqv.loading ? t("admin.pool_q_filter_load_more") + "…" : t("admin.pool_q_filter_load_more")};
      } else {
        queueEmptyText = t("admin.pool_q_filter_empty", {kind: kLbl});
      }
    }
  }
  return {
    showQueueSection: true, queueHeading: t("admin.pool_queued_hd"), queueBadgesHtml,
    queueSummary: poolQueueText({queue: q}), queueFilter: curFilt,
    queueFilterAria: t("admin.pool_q_filter_aria"), queueFilters,
    queueBodyHtml, queueEmptyText, queueLoadMore, fallbackEmptyHtml: "",
  };
}
function poolDetailsModel(p, hostsById, racksRaw, candHtml) {
  return {
    mode: "public", sharedHtml: "",
    ...poolDetailsQueueModel(p, hostsById),
    racksFoldKey: `racks:${p.id}`,
    racksOpen: poolRacksIsOpen(p.id),
    racksTitle: t("admin.pool_racks_title"),
    racksMeta: t("admin.pool_racks_meta", {on: p.online, tot: p.total, gpus: p.gpus, free: p.free_gpus}),
    racksBodyHtml: racksRaw,
    candHtml,
  };
}
function poolDetailsFromModel(d) {
  if (d.mode === "shared") return d.sharedHtml;
  const racksHtml = poolFoldSec({
    attrs: ` data-pfold="${esc(d.racksFoldKey)}"`, open: d.racksOpen,
    title: d.racksTitle, metaHtml: `<span class="sm mut num">${esc(d.racksMeta)}</span>`,
    bodyHtml: d.racksBodyHtml,
  });
  let queueHtml = "";
  if (d.showQueueSection) {
    const filtSeg = d.queueFilters.length
      ? `<div class="seg pq-seg" role="group" aria-label="${esc(d.queueFilterAria)}">`
        + d.queueFilters.map(o => `<button type="button" data-pqf="${esc(o.key)}" data-pid="${esc(d.poolId || "")}" class="${d.queueFilter === o.key ? "on" : ""}" aria-pressed="${d.queueFilter === o.key ? "true" : "false"}">${esc(o.label)}</button>`).join("")
        + `</div>`
      : "";
    const hd = `<div class="pq-hd"><span class="sub" style="margin:0">${esc(d.queueHeading)}</span>${d.queueBadgesHtml}${filtSeg}<span class="sp"></span><span class="sm mut">${esc(d.queueSummary)}</span></div>`;
    const body = d.queueBodyHtml ? d.queueBodyHtml
      : (d.queueEmptyText || d.queueLoadMore)
        ? `<div class="pq-empty sm mut">${esc(d.queueEmptyText)}${d.queueLoadMore ? `<button class="lnk" type="button" data-pqmore="${esc(d.queueLoadMore.pid)}" data-pqkey="${esc(d.queueLoadMore.key)}">${esc(d.queueLoadMore.label)}</button>` : ""}</div>`
        : "";
    queueHtml = `<div class="pq-sec">${hd}${body}</div>`;
  } else if (d.fallbackEmptyHtml) {
    queueHtml = `<div class="pq-empty sm mut">${d.fallbackEmptyHtml}</div>`;
  }
  return queueHtml + racksHtml + d.candHtml;
}
function poolDetails(p, hostsById, racksRaw, candHtml) {
  return poolDetailsFromModel({...poolDetailsModel(p, hostsById, racksRaw, candHtml), poolId: p.id});
}

function sharedHostTasks(h, online) {
  if (!online) return `<div class="pq-empty sm mut">${esc(t("admin.pool_shared_offline"))}</div>`;
  const jobs = jobsOf(h).filter(j => !j.hold).map(j => ({...j, h}));
  const waits = (h.status?.waiting || []).map(w => ({...w, h}));
  if (!jobs.length && !waits.length) {
    return `<div class="pq-empty sm mut">${esc(t("admin.pool_shared_empty"))}</div>`;
  }
  const parts = [];
  if (jobs.length) {
    parts.push(`<div class="pq-sec"><div class="pq-hd"><span class="sub" style="margin:0">${esc(t("member.page_st_running"))}</span><span class="badge b-mute pq-cnt num">${esc(t("admin.pool_q_cnt", {tot: jobs.length}))}</span></div>${jobsTable(jobs, false)}</div>`);
  }
  if (waits.length) {
    const wOther = waits.filter(isOtherJob).length, wOwn = waits.length - wOther;
    const wCnt = wOther > 0 ? t("admin.pool_q_cnt_split", {tot: waits.length, own: wOwn, other: wOther}) : t("admin.pool_q_cnt", {tot: waits.length});
    parts.push(`<div class="pq-sec"><div class="pq-hd"><span class="sub" style="margin:0">${esc(t("admin.pool_queued_hd"))}</span><span class="badge b-mute pq-cnt num">${esc(wCnt)}</span></div>${waitingTable(waits, false, {fold: true, limit: 5, keyPrefix: "shared:" + h.id, flat: true})}</div>`);
  } else {
    parts.push(`<div class="pq-empty sm mut">${esc(t("admin.pool_shared_no_q"))}</div>`);
  }
  return parts.join("");
}

function poolCardTagsHtml(p, host, hostsById, adminView) {
  const specs = !host && Array.isArray(p.gpu_specs) ? p.gpu_specs : [];
  const modelTxt = poolGpuModelText(p, hostsById);
  const maxFreeMb = poolMaxCardFreeMb(p), maxTotMb = poolMaxCardTotalMb(p, hostsById);
  const modelChip = modelTxt ? `<span class="badge b-mute tag-sm num" ${tip(t("admin.pool_model_chip_tip", {model: modelTxt}))}>${esc(modelTxt)}</span>` : "";
  const isPartialMax = maxFreeMb != null && maxFreeMb >= 1024 && maxTotMb > 0 && maxFreeMb < maxTotMb - 1024;
  const maxFreeMemChip = maxFreeMb != null && maxFreeMb >= 1024
    ? `<span class="badge ${isPartialMax ? "b-ok" : "b-mute"} tag-sm num" ${tip(t("admin.pool_max_mem_tip", {gb: floorGibText(maxFreeMb)}))}>${esc(t("admin.pool_sum_max_free_chip", {gb: Math.floor(maxFreeMb / 1024)}))}</span>` : "";
  const specChips = specs.map(sp => {
    const notes = [];
    if (sp.drain > 0) notes.push(t("admin.pool_spec_drain_n", {n: sp.drain}));
    if (sp.offline > 0) notes.push(t("admin.pool_spec_offline_n", {n: sp.offline}));
    const tail = notes.length ? (langResolved() === "en" ? ` (${notes.join(" · ")})` : `（${notes.join("·")}）`) : "";
    const tipTxt = t("admin.pool_spec_tip", {
      gpus: sp.gpus, tot: sp.total, sched: sp.sched,
      drain: sp.drain ? t("admin.pool_spec_tip_drain", {n: sp.drain}) : "",
      off: sp.offline ? t("admin.pool_spec_tip_off", {n: sp.offline}) : "", maxFree: sp.max_free,
    });
    return `<span class="badge ${sp.sched === 0 ? "b-warn" : "b-mute"} tag-sm num" ${tip(tipTxt)}>${esc(t("admin.pool_spec_chip", {tot: sp.total, gpus: sp.gpus, tail}))}</span>`;
  }).join(" ");
  const priTag = !host && !p.owner && p.admin_priority ? `<span class="badge b-info tag-sm" data-pool-pri="1" ${tip(t("member.pool_pri_badge_tip"))}>${esc(t("member.pool_pri_badge"))}</span>` : "";
  const shareTag = !host && !p.owner ? poolShareMeta(p, adminView).badgeHtml : "";
  const limitTag = !host && !p.owner ? poolJobLimitBadge(p) : "";
  const roPoolBadge = !host && isAdminRoPool(p) ? `<span class="badge b-mute tag-sm" data-pool-ro="1">${esc(t("admin.pool_private_ro_badge"))}</span>` : "";
  return [priTag, shareTag, limitTag, roPoolBadge, modelChip, specChips, maxFreeMemChip].filter(Boolean).join("");
}
function poolCardModel(p, hostsById, adminView, now, {candHtml = ""} = {}) {
  const host = p.sharedHost;
  const rawMembers = Array.isArray(p.members) ? p.members : (host && p.all_users ? ["*"] : null);
  const memLabel = Array.isArray(rawMembers)
    ? (rawMembers.includes("*") ? t("admin.pool_mem_all") : (rawMembers.map(m => poolAccountLabel(m, p)).join(t("member.sh_sep_comma")) || t("admin.pool_mem_admin_only")))
    : "";
  const modeTag = p.exclusive
    ? `<span class="badge b-mute" ${tip(t("admin.pool_mode_excl_tip"))}>${esc(t("member.sh_st_excl"))}</span>`
    : `<span class="badge b-ok" ${tip(t("admin.pool_mode_open_tip"))}>${esc(t("member.home_pool_open"))}</span>`;
  const cardsByHost = new Map(), cpuByHost = new Map(), memByHost = new Map();
  for (const h of p.hosts || []) {
    const eh = hostsById.get(h.id);
    if (!host) cardsByHost.set(h.id, poolCardStates(h, eh, adminView, p));
    cpuByHost.set(h.id, poolCpuState(h, eh));
    memByHost.set(h.id, poolMemState(h, eh));
  }
  const wd = poolWaterData(p, hostsById, cpuByHost, memByHost, adminView);
  const resBarsHtml = poolCompactResBars(p, wd);
  const gfOpts = host ? [] : poolGpuModelOptions(p, hostsById);
  const gfActive = host ? "" : poolActiveGpuFilter(p, gfOpts, adminView);
  const hostEntries = host ? [] : (p.hosts || []).map(h => {
    const eh = hostsById.get(h.id), cards = cardsByHost.get(h.id);
    return {h, eh, cards, match: poolHostMatchesGpuFilter(h, eh, cards, gfActive)};
  });
  const shownEntries = gfActive ? hostEntries.filter(x => x.match.matched) : hostEntries;
  const gfBarHtml = host ? "" : poolGpuFilterBar(p, gfOpts, gfActive, shownEntries.length, hostEntries.length);
  const racksRaw = host ? "" : (p.hosts || []).length
    ? gfBarHtml + (shownEntries.length
      ? `<div class="pracks">${shownEntries.map(x => poolRackCard(x.h, x.eh, x.cards, cpuByHost.get(x.h.id), memByHost.get(x.h.id), adminView, now, gfActive ? x.match : null)).join("")}</div>`
      : `<div class="empty">${esc(t("admin.pool_gf_empty"))} <button type="button" class="btn mini-btn" data-pool-gf="" data-pid="${esc(p.id)}">${esc(t("admin.pool_gf_reset"))}</button></div>`)
    : `<div class="empty">${esc(t("admin.pool_no_hosts_cfg"))}</div>`;
  let slimBarHtml = "", userSummary = null, leftRestHtml = "";
  if (adminView) {
    const admInfo = poolAdminViewData(p);
    slimBarHtml = poolAdminGpuBar(p, admInfo);
    leftRestHtml = poolMemberRankings(p, admInfo) + resBarsHtml;
  } else {
    const usrInfo = poolUserViewData(p, hostsById);
    slimBarHtml = poolUserGpuBar(p, usrInfo);
    if (!host || usrInfo.hasStat) userSummary = poolUserSummaryGridModel(p, usrInfo, now);
    leftRestHtml = poolMemberRankings(p, usrInfo, {memberView: true}) + resBarsHtml;
  }
  const details = host
    ? {mode: "shared", sharedHtml: sharedHostTasks(host, p.online), showQueueSection: false, queueHeading: "", queueBadgesHtml: "", queueSummary: "", queueFilter: "all", queueFilterAria: "", queueFilters: [], queueBodyHtml: "", queueEmptyText: "", queueLoadMore: null, fallbackEmptyHtml: "", racksFoldKey: "", racksOpen: false, racksTitle: "", racksMeta: "", racksBodyHtml: "", candHtml: ""}
    : poolDetailsModel(p, hostsById, racksRaw, candHtml);
  const roPool = !host && isReadonlyPool(p), admRoPool = !host && isAdminRoPool(p);
  return {
    id: p.id, label: p.label, adminView,
    loadBadgeHtml: poolLoadBadge(p, now),
    kindHtml: host ? `${copyIdCode(host.id, "sm")}<span class="badge b-mute">${esc(t("admin.pool_kind_shared"))}</span>${hostMaintBadge(host, now, {compact: true})}` : `${copyIdCode(p.host_id, "sm")}${modeTag}`,
    tagsHtml: poolCardTagsHtml(p, host, hostsById, adminView),
    topRightStat: t("admin.pool_top_stat", {on: p.online, tot: p.total, free: poolSchedFreeGpus(p), gpus: p.gpus}),
    u24Html: poolUtil24h(p, wd),
    actionHtml: host ? `<span class="pool-host-actions">${poolEditBtn(p.id, host, p)}<a class="pool-host-link sm" href="${esc(DH.host(host.id))}" data-drw="${esc(DH.host(host.id))}">${esc(t("member.home_kpi_host_detail_btn"))}</a></span>`
      : roPool ? "" : `<span class="pool-host-actions">${poolEditBtn(p.id, null, p)}</span>`,
    roNoteText: admRoPool ? t("admin.pool_private_ro_note") : "",
    memTagText: adminView && Array.isArray(rawMembers) ? t("admin.pool_mem_tag", {list: memLabel}) : "",
    hostMaintHtml: host ? hostMaintBanner(host, now) : "",
    slimBarHtml, userSummary, leftRestHtml,
    rightHistHtml: poolHistPanel(p, adminView),
    details,
  };
}
function poolCardFromModel(m) {
  const left = (m.userSummary ? poolUserSummaryGridFromModel(m.userSummary) : "") + m.leftRestHtml;
  const bottom = m.details.mode === "shared" ? m.details.sharedHtml : poolDetailsFromModel({...m.details, poolId: m.id});
  return `<div class="card pool-card${m.adminView ? " pool-adm" : " pool-usr"}" id="board-${esc(m.id)}">
    <div class="pool-top">
      <div class="chd wrap pool-top-hd">
        <span class="pool-top-l"><b>${esc(m.label)}</b>${m.loadBadgeHtml}${m.kindHtml}${m.tagsHtml}</span>
        <span class="pool-top-r"><span class="sm mut num nw">${esc(m.topRightStat)}</span>${m.u24Html}${m.actionHtml}</span>
      </div>
      ${m.roNoteText ? `<div class="lanbar ro-notice" style="margin:8px 14px 0" data-pool-ro-note="1">${esc(m.roNoteText)}</div>` : ""}
      ${m.memTagText ? `<div class="pool-top-sub"><span class="sm mut pool-mem-tag">${esc(m.memTagText)}</span></div>` : ""}
      ${m.hostMaintHtml}${m.slimBarHtml}
    </div>
    <div class="pool-ws-grid"><div class="pool-ws-left">${left}</div><div class="pool-ws-right">${m.rightHistHtml}</div></div>
    <div class="pool-bottom">${bottom}</div>
  </div>`;
}
function poolCard(p, hostsById, adminView, now, {candHtml = ""} = {}) {
  return poolCardFromModel(poolCardModel(p, hostsById, adminView, now, {candHtml}));
}
function poolPageState(r) {
  const shared = sharedHosts(), count = D.pool?.pools?.length || 0;
  const tab = (shared.length || (LIVE && ME?.admin)) && (r.tab === "shared" || (r.tab !== "all" && !count && !D.pool?.error && !ME?.admin)) ? "shared" : "all";
  return {shared, count, tab};
}
function poolSwitcherMeta(p, now) {
  const sig = poolLoadSignal(p, now);
  const run = p.running || 0, q = sig.queued || 0, j = sig.jointEl || 0;
  let meta = "";
  if (sig.level === "off") meta = t("common.offline");
  else if (sig.free > 0) {
    meta = !run && !q && !j ? (p.gpus > 1 ? t("admin.pool_sw_free", {n: sig.free}) : t("common.hst_idle"))
      : (q ? t("admin.pool_sw_free_q", {free: sig.free, q}) : t("admin.pool_sw_free", {n: sig.free}));
  } else if (run > 0 && q > 0 && j > 0) meta = `${t("admin.pool_sw_run", {run})} · ${t("admin.pool_sw_q_joint", {q, j})}`;
  else if (run > 0 && q > 0) meta = t("admin.pool_sw_run_q", {run, q});
  else if (run > 0 && j > 0) meta = `${t("admin.pool_sw_run", {run})} · ${t("admin.pool_sw_joint_only", {n: j})}`;
  else if (run > 0) meta = t("admin.pool_sw_run", {run});
  else if (q > 0 && j > 0) meta = t("admin.pool_sw_q_joint", {q, j});
  else if (q > 0) meta = t("admin.pool_sw_q", {q});
  else if (j > 0) meta = t("admin.pool_sw_joint_only", {n: j});
  else meta = sig.label;
  return {dot: sig.level, meta, tip: t("admin.pool_sw_tip", {label: p.label, state: sig.label, on: p.online, tot: p.total, free: sig.free, gpus: p.gpus, run, q}) + (j > 0 ? t("admin.pool_q_joint_tip_sfx", {n: j}) : "")};
}
function poolMultiSwitcherModel(ps, activeId, shared, now) {
  if (ps.length < 2) return null;
  const totOnline = ps.reduce((a, p) => a + (p.online || 0), 0), totHosts = ps.reduce((a, p) => a + (p.total || 0), 0);
  const totSchedFree = ps.reduce((a, p) => a + poolSchedFreeGpus(p), 0), totGpus = ps.reduce((a, p) => a + (p.gpus || 0), 0);
  const totRun = ps.reduce((a, p) => a + (p.running || 0), 0), totQ = shared ? ps.reduce((a, p) => a + poolQueuedTotal(p), 0) : poolUniqueQueued(ps);
  const totLists = ps.reduce((a, p) => a + (p.queue?.lists || 0), 0);
  const lists = shared ? "" : `<span class="mut">·</span><span>${t("admin.pool_sw_lists", {n: totLists})}</span>`;
  const headHtml = `<b>${esc(t(shared ? "admin.pool_sw_tot_shared" : "admin.pool_sw_tot_pool", {n: ps.length}))}</b>`
    + `<span>${t("admin.pool_sw_hd_online", {on: totOnline, tot: totHosts})}</span><span>${t("admin.pool_sw_hd_ready", {free: totSchedFree, gpus: totGpus})}</span>`
    + `<span>${t("admin.pool_sw_hd_rq", {run: totRun, q: totQ})}</span>${lists}`;
  const items = ps.map(p => {
    const id = shared ? p.sharedHost.id : p.id;
    const {dot, meta, tip: tipTxt} = poolSwitcherMeta(p, now);
    const href = shared ? `#/pool/shared/${encodeURIComponent(id)}` : `#/pool/public/${encodeURIComponent(id)}`;
    return {id, label: p.label, href, dot, meta, tip: tipTxt, active: id === activeId};
  });
  return {ariaLabel: t(shared ? "admin.pool_sw_aria_shared" : "admin.pool_sw_aria_pool"), headHtml, items};
}
function poolMultiSwitcher(ps, activeId, shared, now) {
  const m = poolMultiSwitcherModel(ps, activeId, shared, now);
  return m ? entitySwitcher({ariaLabel: m.ariaLabel, headHtml: m.headHtml, items: m.items, activeId}) : "";
}
// 算力池页面（#/pool）单一视图模型（在线 v2-ops 与离线单文件共用）
function poolPageModel() {
  poolHistClear();
  const P = D.pool, admin = LIVE && !!ME?.admin, adminView = poolViewAdmin();
  const msgText = typeof PMSG === "string" ? PMSG : (PMSG?.text || "");
  const msgAct = typeof PMSG === "object" && PMSG?.act?.href && PMSG?.act?.label
    && (PMSG.act.href !== DH.poolExpand() || canPoolExpand()) ? {label: PMSG.act.label, href: PMSG.act.href} : null;
  const base = {msgText, msgAct, newBtnHtml: "", lanTip: "", candHtml: "", errorText: "", canPoolManage: canPoolManage(), fixLanText: "", switcher: null, card: null, schedHtml: ""};
  const r = route(), {shared, tab} = poolPageState(r), hostsById = new Map((D.hosts || []).map(h => [h.id, h]));
  if (tab === "shared") {
    poolCleanupGpuFilters("", adminView);
    const boards = shared.map(h => {
      const b = h.shared_board;
      return {...b, id: "host:" + h.id, label: h.label || h.id, hosts: [b], sharedHost: h, online: +b.online, total: 1, gpus: b.online ? b.gpus : 0};
    });
    if (!boards.length) return {...base, mode: "empty-user", sharedEmpty: true};
    const cur = pickEntityItem(boards, r.item, p => p.sharedHost.id);
    return {...base, mode: "ok", switcher: poolMultiSwitcherModel(boards, cur.sharedHost.id, true, D.generated), card: poolCardModel(cur, hostsById, adminView, D.generated), schedHtml: memberSchedCard(cur)};
  }
  if (!P || (!P.error && !(P.pools || []).length)) {
    if (!admin) return {...base, mode: "empty-user"};
    return {...base, mode: "empty-admin", newBtnHtml: poolNewBtn("pri"), lanTip: !canPoolManage() ? poolLanTip() : "", candHtml: poolCandBar(admin), schedHtml: schedCard()};
  }
  if (P.error) return {...base, mode: "error", errorText: t("admin.pool_page_cfg_err", {err: P.error}), newBtnHtml: admin ? poolNewBtn("pri") : "", fixLanText: t("admin.pool_page_fix_lan"), lanTip: poolLanTip()};
  const ps = P.pools || [], now = D.generated, cur = pickEntityItem(ps, r.item, p => p.id);
  poolCleanupGpuFilters(cur.id, adminView);
  const candInline = poolCandBar(admin, {inline: true});
  return {...base, mode: "ok", switcher: poolMultiSwitcherModel(ps, cur.id, false, now), card: poolCardModel(cur, hostsById, adminView, now, {candHtml: candInline}), schedHtml: schedCard(cur)};
}
function poolPageFromModel(m) {
  const act = m.msgAct ? ` <a class="lnk nw" href="${esc(m.msgAct.href)}" data-drw="${esc(m.msgAct.href)}">${esc(m.msgAct.label)}</a>` : "";
  const msg = m.msgText ? `<div class="rn-state" style="margin-bottom:12px">${esc(m.msgText)}${act}</div>` : "";
  if (m.mode === "empty-user") return (m.sharedEmpty ? msg : "") + `<div class="card empty">${esc(t(m.sharedEmpty ? "admin.pool_shared_page_empty" : "admin.pool_page_empty_user"))}</div>`;
  if (m.mode === "empty-admin") return msg + `<div class="card"><div class="chd wrap"><b>${esc(t("admin.pool_page_title"))}</b><span class="sp"></span>${m.newBtnHtml}</div><div class="rn-note">${esc(t("admin.pool_page_empty_admin"))}</div>${!m.canPoolManage && m.lanTip ? `<div class="sm mut" style="margin-top:8px">${esc(m.lanTip)}</div>` : ""}</div>${m.candHtml}${m.schedHtml}`;
  if (m.mode === "error") return msg + `<div class="alerts"><div>${esc(m.errorText)}</div></div>${m.newBtnHtml ? `<div class="card"><div class="rn">${m.newBtnHtml}<span class="sm mut">${esc(m.canPoolManage ? m.fixLanText : m.lanTip)}</span></div></div>` : ""}`;
  const sw = m.switcher ? entitySwitcher({ariaLabel: m.switcher.ariaLabel, headHtml: m.switcher.headHtml, items: m.switcher.items, activeId: m.switcher.items.find(x => x.active)?.id || ""}) : "";
  return msg + sw + poolCardFromModel(m.card) + m.schedHtml;
}
function buildOverviewPoolContext() { return poolPageModel(); }
// 可删：仅离线单文件（无 v2-ops）回退使用，随 M4 离线导出改造一并移除。
function poolPage() { return poolPageFromModel(poolPageModel()); }

function poolLeave() {
  PM = null;
  if (POP?.k === "pl-del" || POP?.k === "pl-prom" || POP?.k === "dem-pool") popClose();
}
function poolLimitModeFromValue(v) {
  if (v == null) return "none";
  if (v === 60 || v === 120 || v === 240) return String(v);
  return "custom";
}
function poolLimitNorm(raw) {
  const s = String(raw ?? "").trim();
  if (!s) return {ok: false, err: t("admin.pool_err_limit_req")};
  if (!/^\d+$/.test(s)) return {ok: false, err: t("admin.pool_err_limit_int")};
  const n = Number(s);
  if (!Number.isSafeInteger(n) || n <= 0) return {ok: false, err: t("admin.pool_err_limit_int")};
  return {ok: true, value: n};
}
function poolLimitValue(f) {
  if (f.limitMode === "none") return {ok: true, value: null};
  if (f.limitMode === "60" || f.limitMode === "120" || f.limitMode === "240") return {ok: true, value: Number(f.limitMode)};
  return poolLimitNorm(f.limitCustom);
}
function poolLimitEqText(raw) {
  const res = poolLimitNorm(raw);
  if (!res.ok || res.value < 60 || res.value % 30 !== 0) return "";
  return t("admin.pool_drw_limit_eq_h", {h: String(res.value / 60)});
}
function poolLimitSectionHtml(f, isPrivate, dis, curPool) {
  if (isPrivate) return "";
  const opts = [
    ["none", "admin.pool_drw_limit_none"],
    ["60", "admin.pool_drw_limit_1h"],
    ["120", "admin.pool_drw_limit_2h"],
    ["240", "admin.pool_drw_limit_4h"],
    ["custom", "admin.pool_drw_limit_custom"],
  ];
  const seg = `<div class="seg form-seg pl-limit-seg" role="radiogroup" aria-label="${esc(t("admin.pool_drw_limit_lbl"))}">`
    + opts.map(([v, lk]) => `<button type="button" role="radio" aria-checked="${f.limitMode === v}" class="${f.limitMode === v ? "on" : ""}" data-pl="max_job_min" data-v="${v}"${dis}>${esc(t(lk))}</button>`).join("")
    + `</div>`;
  const customRes = f.limitMode === "custom" ? poolLimitNorm(f.limitCustom) : null;
  const customErr = customRes && !customRes.ok && String(f.limitCustom ?? "").trim() !== "" ? customRes.err : "";
  const eqTxt = f.limitMode === "custom" ? poolLimitEqText(f.limitCustom) : "";
  const customRow = f.limitMode === "custom"
    ? `<div class="pl-limit-custom">
        <input type="text" inputmode="numeric" class="ain num pl-limit-in" data-plf="limitCustom" value="${esc(f.limitCustom)}" placeholder="${esc(t("admin.pool_drw_limit_ph"))}" aria-label="${esc(t("admin.pool_drw_limit_lbl"))}" autocomplete="off"${dis}>
        <span class="sm mut">${esc(t("admin.pool_drw_limit_unit"))}</span>
        <span class="sm mut num" id="pllimithint">${esc(eqTxt)}</span>
      </div>
      <div class="rn-err pl-limit-err" id="pllimiterr" style="${customErr ? "" : "display:none"}">${esc(customErr)}</div>`
    : "";
  const limMeta = curPool ? poolJobLimitMeta(curPool) : null;
  const stLine = limMeta && limMeta.status && limMeta.status !== "active"
    ? `<div class="sm mut pl-limit-st" data-pool-limit-st="${esc(limMeta.status)}">${esc(t("admin.pool_drw_limit_cur_st", {st: limMeta.stLabel}))}</div>` : "";
  return `<div class="pl-limit">
    <div class="sm mut" style="margin-bottom:5px">${esc(t("admin.pool_drw_limit_lbl"))}</div>
    ${seg}${customRow}
    <div class="sm mut" style="margin-top:5px">${esc(t("admin.pool_drw_limit_hint"))}</div>
    ${stLine}
  </div>`;
}
function poolFillForm(st, p) {
  const mems = Array.isArray(p?.members) ? p.members.map(x => String(x).toLowerCase()) : [];
  const all = mems.includes("*");
  const hs = (p?.hosts || []).map(h => typeof h === "string" ? h : h.id).filter(Boolean);
  const isPrivate = !!p?.owner;
  const adminPriority = !isPrivate && !!p?.admin_priority;
  const admSet = new Set((st.opts?.admins || []).map(a => String(a?.name || "").trim().toLowerCase()).filter(Boolean));
  for (const r of p?.user_stats || []) {
    if (r?.admin && r?.user) admSet.add(String(r.user).trim().toLowerCase());
  }
  const weights = {};
  if (p?.member_weights && typeof p.member_weights === "object") {
    for (const [k, v] of Object.entries(p.member_weights)) {
      const low = String(k || "").trim().toLowerCase();
      const n = Number(v);
      const keepOne = !isPrivate && !adminPriority && admSet.has(low);
      if (low && Number.isFinite(n) && n > 0 && n <= 1000 && (Math.abs(n - 1) >= 1e-9 || keepOne)) {
        weights[low] = +(n.toFixed(3));
      }
    }
  }
  const rawLimit = !isPrivate && typeof p?.max_job_min === "number" && Number.isSafeInteger(p.max_job_min) && p.max_job_min > 0 ? p.max_job_min : null;
  const limitMode = poolLimitModeFromValue(rawLimit);
  if (adminPriority) for (const k of admSet) delete weights[k];
  const weightAdmins = new Set(adminPriority ? [] : Object.keys(weights).filter(k => admSet.has(k)));
  const shareGroup = isPrivate ? "" : String(p?.share_group || "").trim().toLowerCase();
  st.form = {
    id: p ? p.id : "",
    label: p ? (p.label || "") : "",
    exclusive: p ? p.exclusive !== false : true,
    admin_priority: adminPriority,
    share_mode: shareGroup ? "shared" : "independent",
    share_group: shareGroup,
    limitMode,
    limitCustom: limitMode === "custom" ? String(rawLimit) : "",
    auto_renew: p && typeof p.auto_renew === "boolean" ? p.auto_renew : null,
    user_root_prefix: p ? (p.user_root_prefix || "") : "",
    hosts: new Set(hs),
    members: new Set(all ? [] : mems),
    allMembers: all,
    weights,
    weightAdmins,
    editW: null,
    forceDel: false,
    promAck: false,
  };
  st.origHosts = new Set(hs);
  st.origAdv = {auto_renew: st.form.auto_renew, user_root_prefix: st.form.user_root_prefix};
}
function poolCurCfg(st) {
  return !st.isNew ? ((st.opts?.pools || []).find(x => x.id === st.id) || (D.pool?.pools || []).find(x => x.id === st.id)) : null;
}
function poolTargetHome(st, curPool = poolCurCfg(st)) {
  const listsN = curPool?.lists ?? (curPool?.queue?.lists || 0);
  if (!st.isNew && listsN > 0 && curPool?.worker_home) return curPool.worker_home;
  for (const h of st.opts?.hosts || []) {
    if (st.form.hosts.has(h.id) && h.worker_home) return h.worker_home;
  }
  return null;
}
function poolShareGroupsInfo(st, curPool = poolCurCfg(st)) {
  const targetHome = poolTargetHome(st, curPool);
  const sameMap = new Map();
  const other = new Set();
  for (const p of st.opts?.pools || []) {
    if (!p || p.owner || (!st.isNew && p.id === st.id)) continue;
    const g = String(p.share_group || "").trim().toLowerCase();
    if (!g) continue;
    if (targetHome && p.worker_home === targetHome) {
      if (!sameMap.has(g)) sameMap.set(g, {name: g, labels: []});
      sameMap.get(g).labels.push(p.label || p.id);
    } else if (targetHome && p.worker_home && p.worker_home !== targetHome) {
      other.add(g);
    }
  }
  const same = [...sameMap.values()].sort((a, b) => a.name.localeCompare(b.name));
  return {targetHome, same, other};
}
function poolShareGroupError(st, curPool = poolCurCfg(st)) {
  const f = st.form;
  if ((!st.isNew && curPool?.owner) || f.share_mode !== "shared") return "";
  const g = String(f.share_group || "").trim().toLowerCase();
  if (!g) return t("admin.pool_err_share_req");
  if (!POOL_ID_RE.test(g)) return t("admin.pool_err_share_fmt");
  if (poolShareGroupsInfo(st, curPool).other.has(g)) return t("admin.pool_err_share_cross_home", {group: g});
  return "";
}
function poolSuggestPrefix(st) {
  if (!st.isNew || st.prefixEdited) return;
  const f = st.form;
  const candidates = (st.opts?.hosts || []).filter(h => f.hosts.size ? f.hosts.has(h.id) : h.eligible && !h.pool_id);
  const roots = new Set(candidates.map(h => h.shared_root));
  const root = roots.size === 1 && candidates[0]?.shared_root;
  f.user_root_prefix = root ? root + "/{disk_dir}" : "";
  st.origAdv.user_root_prefix = f.user_root_prefix;
}
function poolSelectedGpus(st) {
  const optMap = new Map((st.opts?.hosts || []).map(h => [h.id, h]));
  const snapMap = new Map((D.hosts || []).map(h => [h.id, h]));
  let tot = 0;
  for (const hid of st.form.hosts) {
    const oh = optMap.get(hid), sh = snapMap.get(hid);
    const n = typeof oh?.gpus === "number" ? oh.gpus : (sh?.status?.info?.gpus?.length || 0);
    if (n > 0) tot += n;
  }
  return tot;
}
// 候选账号已正常加载；读取失败时不判定查无此人、也不允许保存（防止以不完整的成员与权重覆盖原配置）
function poolOptsReady(st) { return !!st.opts && !st.optsErr; }
function poolMemberModel(st) {
  const f = st.form, norm = a => ({name: a.name, person: a.fleet_person || null});
  return memberModel({users: (st.opts?.users || []).map(norm), admins: (st.opts?.admins || []).map(norm), members: f.members,
    allMembers: f.allMembers, weights: f.weights, weightAdmins: f.weightAdmins, ready: poolOptsReady(st),
    excludeAdmins: !!f.admin_priority});
}
function poolWeightSet(user, w) {
  if (!PM) return;
  const low = String(user || "").toLowerCase(), n = +(Number(w).toFixed(3));
  if (!low || !Number.isFinite(n) || n <= 0 || n > 1000) return;
  const curPool = poolCurCfg(PM);
  const isPrivate = !PM.isNew && !!curPool?.owner;
  const admSet = new Set((PM.opts?.admins || []).map(a => String(a?.name || "").trim().toLowerCase()).filter(Boolean));
  const isAdm = !isPrivate && (PM.form.weightAdmins.has(low) || admSet.has(low));
  if (Math.abs(n - 1) < 1e-9 && !isAdm) delete PM.form.weights[low];
  else {
    PM.form.weights[low] = n;
    if (isAdm) PM.form.weightAdmins.add(low);
  }
  PM.dirty = true;
  PM.err = null;
  render(false);
}
function poolWCancel() {
  if (!PM?.form?.editW) return;
  PM.form.editW = null;
  render(false);
}
function poolWCommit(user, raw) {
  if (!PM?.form?.editW || PM.form.editW.user !== user) return;
  PM.form.editW = null;
  const s = String(raw ?? "").trim().replace(/^[×xX]\s*/, "");
  if (!s) return render(false);
  const v = Number(s);
  if (!Number.isFinite(v) || v <= 0 || v > 1000) {
    PM.err = t("admin.pool_err_weight_range");
    return render(false);
  }
  poolWeightSet(user, v);
}
async function poolLoadOpts(st, quiet = false) {
  const visit = st.visit;
  if (!quiet) st.loading = true;
  st.optsErr = null;
  try {
    const r = await api("api/pools/options", {cache: "no-store"});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (PM !== st || st.visit !== visit) return;
    st.opts = j;
    poolSuggestPrefix(st);
    if (!st.isNew && !st.dirty) {
      const p = (j.pools || []).find(x => x.id === st.id);
      if (p) poolFillForm(st, p);
    }
  } catch (e) {
    if (PM === st && st.visit === visit) st.optsErr = t("admin.pool_err_load_opts", {err: e.message || e});
  }
  if (PM === st && st.visit === visit) { st.loading = false; render(false); }
}
function poolUrpError(raw) {
  const urp = String(raw || "").trim();
  return urp && (!urp.startsWith("/") || urp.split("/").includes("..") || /[\r\n\0]/.test(urp))
    ? t("admin.pool_err_urp") : "";
}
function poolValidation(st, curPool = poolCurCfg(st)) {
  const f = st.form, pid = f.id.trim();
  if (st.isNew) {
    if (!pid) return t("admin.pool_err_id_req");
    if (!POOL_ID_RE.test(pid)) return t("admin.pool_err_id_fmt");
    if (POOL_RESERVED.has(pid.toLowerCase())) return t("admin.pool_err_id_reserved", {id: pid});
    if ((st.opts?.pools || D.pool?.pools || []).some(p => p.id === pid)) return t("admin.pool_err_id_exists", {id: pid});
    if ((st.opts?.hosts || []).some(h => h.id === pid)) return t("admin.pool_err_id_host_dup", {id: pid});
  }
  if (f.label.trim().length > 40) return t("admin.pool_err_label_len");
  const urpErr = poolUrpError(f.user_root_prefix);
  if (urpErr) return urpErr;
  const isPrivate = !st.isNew && !!((st.opts?.pools || D.pool?.pools || []).find(x => x.id === st.id)?.owner);
  if (!isPrivate) {
    const lim = poolLimitValue(f);
    if (!lim.ok) return lim.err;
  }
  if (!f.hosts.size) return t("admin.pool_err_hosts_req");
  const sgErr = poolShareGroupError(st, curPool);
  if (sgErr) return sgErr;
  return "";
}
function poolAdvSummary(f) {
  const arTxt = t(f.auto_renew === true ? "admin.pool_ar_on" : f.auto_renew === false ? "admin.pool_ar_off" : "admin.pool_ar_follow");
  const urp = (f.user_root_prefix || "").trim();
  return t("admin.pool_adv_sum", {ar: arTxt, urp: urp || t("admin.pool_urp_by_drive")});
}
// 成员权重行尾胶囊（份额占比 + [−] ×w [+] 步进/直输），poolDrawer、公共固定独立机 extHostDrawer 与算力池单池表共用唯一实现（#1260/#1814）
function memberWeightCapHtml(r, {totW = 0, gpus = 0, editW = null, can = true, busy = false, dataAttr = "data-pl", winAttr = "data-plwin", compact = false, showShare = !compact, pid = ""} = {}) {
  const w = r.weight > 0 ? r.weight : 1, dis = !can || busy ? " disabled" : "";
  const pctTxt = totW > 0 ? `${Math.round(100 * w / totW)}%` : "0%";
  const est = gpus > 0 && totW > 0 ? esc(t("admin.pool_w_est", {n: (gpus * w / totW).toFixed(1)})) : "";
  const pidAttr = pid ? ` data-pid="${esc(pid)}"` : "";
  const ed = pid ? (editW?.pid === pid && editW?.user === r.user) : (editW?.user === r.user);
  const dnTo = wStep(w, -1), upTo = wStep(w, 1);
  const mid = ed
    ? `<input type="text" inputmode="decimal" class="num win" ${winAttr}="${esc(r.user)}"${pidAttr} value="${esc(editW.val)}" aria-label="${esc(t("admin.pool_w_input_aria", {name: r.name}))}" autocomplete="off"${busy ? " disabled" : ""}>`
    : `<button type="button" class="num wval" ${dataAttr}="pwe" data-v="${esc(r.user)}"${pidAttr} aria-label="${esc(t("admin.pool_w_edit_aria", {name: r.name}))}"${dis} ${tip(t("member.sh_weight_edit_tip"))}>×${wtxt(w)}</button>`;
  const cap = `<span class="flag wcap pw-cap${compact ? " wcap-c" : ""}"><button type="button" class="btn wb" ${dataAttr}="pwd" data-v="${esc(r.user)}"${pidAttr} aria-label="${esc(t("admin.pool_w_aria_down"))}"${!can || busy || dnTo == null ? " disabled" : ""} ${tip(dnTo == null ? t("admin.pool_w_min") : t("member.sh_weight_to", {what: t("member.sh_weight_down"), to: wtxt(dnTo)}))}>−</button>${mid}<button type="button" class="btn wb" ${dataAttr}="pwu" data-v="${esc(r.user)}"${pidAttr} aria-label="${esc(t("admin.pool_w_aria_up"))}"${!can || busy || upTo == null ? " disabled" : ""} ${tip(upTo == null ? t("member.sh_weight_max") : t("member.sh_weight_to", {what: t("member.sh_weight_up"), to: wtxt(upTo)}))}>+</button></span>`;
  if (!showShare) return cap;
  return `<span class="pw-inline"><span class="pw-share num" data-pw-share="${esc(r.user)}">${pctTxt}${est}</span>${cap}</span>`;
}
// 成员勾选行与管理员权重行（poolDrawer 与共享主机抽屉共用）：u / r 来自 memberModel 的 rows / wRows
function memberAvHtml(acct, label, color, avatarV = null) {
  const avIn = avatarInner(acct);
  if (avatarV && !avIn.has) return `<span class="fav sm has-av" style="--pc:${esc(color)}" aria-hidden="true"><img class="av-img" src="${esc(avatarUrl(acct, avatarV))}" alt=""></span>`;
  return `<span class="fav sm${avIn.has ? " has-av" : ""}" style="--pc:${esc(color)}" aria-hidden="true">${avIn.has ? avIn.html : esc(pabbr(label))}</span>`;
}
function memberRowHtml(u, wr, {allMembers = false, lock = false, memAttr = "", memVal = u.name, cap = null} = {}) {
  const av = memberAvHtml(u.name, u.person || u.name, wr ? poolMemColor(wr.name, wr.idx) : "var(--muted)", u.avatar_v);
  const sub = u.person && u.person !== u.name ? `<span class="sm mut">${esc(u.name)}</span>` : "";
  return `<div class="pl-row pl-mem-row${allMembers ? " all-on" : ""}">
      <label class="pl-lbl${allMembers ? " mut" : ""}"><input type="checkbox" ${memAttr} data-v="${esc(memVal)}"${u.checked ? " checked" : ""}${lock ? " disabled" : ""}>
      ${av}<span class="pl-m"><span class="pl-t"><b>${esc(u.person || u.name)}</b>${sub}${u.unknown ? `<span class="badge b-warn">${esc(t("member.acct_upick_missing"))}</span>` : ""}</span></span></label>
      ${wr && cap ? cap(wr) : ""}</div>`;
}
function memberAdminRowHtml(r, {memAttr = "", memVal = r.raw, lock = false, cap = "", actAttr = "", canRm = false, busy = false, rmTip = ""} = {}) {
  const av = memberAvHtml(r.raw || r.user, r.name, poolMemColor(r.name, r.idx));
  const tag = r.explicit ? "label" : "span";
  const ck = r.explicit ? `<input type="checkbox" ${memAttr} data-v="${esc(memVal)}" checked${lock ? " disabled" : ""}>` : "";
  const rm = canRm && r.wAdmin ? `<button type="button" class="btn mini-btn" ${actAttr}="pwrmadm" data-v="${esc(r.user)}"${busy ? " disabled" : ""} ${tip(rmTip || t("admin.pool_w_rm_adm_tip"))}>${esc(t("admin.pool_w_rm_adm"))}</button>` : "";
  return `<div class="pl-row pl-mem-row">
      <${tag} class="pl-lbl">${ck}${av}<span class="pl-m"><span class="pl-t"><b>${esc(r.name)}</b>${r.raw && r.name !== r.raw ? `<span class="sm mut">${esc(r.raw)}</span>` : ""}<span class="badge b-mute">${esc(t("common.role_admin"))}</span></span></span></${tag}>
      <span class="pw-inline">${cap}${rm}</span></div>`;
}
function poolDrawer(id) {
  const isNew = !id;
  if (!PM || PM.isNew !== isNew || PM.id !== id) {
    const snapP = !isNew ? (D.pool?.pools || []).find(x => x.id === id) : null;
    PM = {id, isNew, visit: Date.now(), loading: false, opts: null, optsErr: null, busy: false, err: null, note: null, dirty: false, form: null, origHosts: new Set(), advOpen: false, fleetOpen: false};
    poolFillForm(PM, snapP);
    if (canPoolManage()) poolLoadOpts(PM);
  }
  const st = PM, f = st.form;
  const curPool = !isNew ? ((st.opts?.pools || []).find(x => x.id === id) || (D.pool?.pools || []).find(x => x.id === id)) : null;
  if (!isNew && curPool && isReadonlyPool(curPool)) {
    if (isAdminRoPool(curPool)) {
      return dHead(`<span class="fav">${icon("zap")}</span>`, esc(curPool.label || id), esc(t("admin.pool_private_ro_badge")))
        + `<div class="db"><div class="lanbar ro-notice">${esc(t("admin.pool_private_ro_note"))}</div></div>`
        + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
    }
    return dHead(`<span class="fav">${icon("zap")}</span>`, esc(curPool.label || id), esc(t("admin.pool_mem_admin_only")))
      + `<div class="db"><div class="card empty">${esc(t("admin.pool_mem_admin_only"))}</div></div>`
      + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
  }
  const can = canPoolManage(curPool), dis = !can || st.busy || st.loading ? " disabled" : "";
  if (!isNew && !curPool && !st.loading) {
    return dHead(`<span class="fav">${icon("zap")}</span>`, esc(t("admin.pool_drw_edit_hd", {id})), esc(t("admin.pool_drw_not_found_sub")))
      + `<div class="db"><div class="card empty">${t("admin.pool_drw_not_found_body", {code: `<code>${esc(id)}</code>`})}</div></div>`
      + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
  }
  const isPrivate = !isNew && !!curPool?.owner;
  const pidTrim = f.id.trim();
  const entryPreview = pidTrim ? (pidTrim === "pool" ? "pool" : `pool:${pidTrim}`) : "pool:<id>";
  const urpVal = (f.user_root_prefix || "").trim();
  const origAdv = st.origAdv || {auto_renew: null, user_root_prefix: ""};
  const advDirty = f.auto_renew !== origAdv.auto_renew || urpVal !== (origAdv.user_root_prefix || "").trim();
  const advOpen = !!(st.advOpen || advDirty || poolUrpError(urpVal));
  const basic = `<div class="aform">
      <label>${esc(t("admin.pool_drw_id_lbl"))}<input class="ain" data-plf="id" value="${esc(f.id)}" placeholder="${esc(t("admin.pool_drw_id_ph"))}" maxlength="32" autocomplete="off"${isNew ? dis : " readonly"}></label>
      <label>${esc(t("admin.pool_drw_name_lbl"))}<input class="ain" data-plf="label" value="${esc(f.label)}" placeholder="${esc(t("admin.pool_drw_name_ph"))}" maxlength="40" autocomplete="off"${dis}></label>
    </div>
    <div class="sm mut" style="margin-top:6px">${isNew ? t("admin.pool_drw_id_hint_new", {entry: `<code id="plentry">${esc(entryPreview)}</code>`, poolCode: "<code>pool</code>"}) : t("admin.pool_drw_id_hint_edit", {entry: `<code>${esc(entryPreview)}</code>`})}</div>
    <div style="margin-top:10px">
      <div class="sm mut" style="margin-bottom:5px">${esc(t("admin.pool_drw_mode_lbl"))} ${helpTip("pool_mode")}</div>
      <div class="seg form-seg" role="radiogroup" aria-label="${esc(t("admin.pool_drw_mode_lbl"))}">
        <button type="button" role="radio" aria-checked="${f.exclusive}" class="${f.exclusive ? "on" : ""}" data-pl="mode" data-v="1"${dis}>${esc(t("admin.pool_drw_mode_excl"))}</button>
        <button type="button" role="radio" aria-checked="${!f.exclusive}" class="${!f.exclusive ? "on" : ""}" data-pl="mode" data-v="0"${dis}>${esc(t("admin.pool_drw_mode_open"))}</button>
      </div>
      <div class="sm mut" style="margin-top:5px">${f.exclusive
        ? t("admin.pool_drw_mode_excl_hint", {cmd: "<code>worker add</code>"})
        : esc(t("admin.pool_drw_mode_open_hint"))}</div>
    </div>
    ${poolLimitSectionHtml(f, isPrivate, dis, curPool)}
    <details class="dfold pl-adv" data-plfold="adv"${advOpen ? " open" : ""}>
      <summary><b>${esc(t("admin.pool_drw_adv_title"))}</b><span class="sm mut" id="pladvsum">${esc(poolAdvSummary(f))}</span></summary>
      <div class="pl-adv-body">
        <div>
          <div class="sm mut" style="margin-bottom:5px">${esc(t("admin.pool_drw_ar_lbl"))}</div>
          <div class="seg form-seg" role="radiogroup" aria-label="${esc(t("admin.pool_drw_ar_aria"))}">
            <button type="button" role="radio" aria-checked="${f.auto_renew === null}" class="${f.auto_renew === null ? "on" : ""}" data-pl="autorenew" data-v="auto"${dis}>${esc(t("admin.pool_ar_follow"))}</button>
            <button type="button" role="radio" aria-checked="${f.auto_renew === true}" class="${f.auto_renew === true ? "on" : ""}" data-pl="autorenew" data-v="1"${dis}>${esc(t("admin.pool_ar_on"))}</button>
            <button type="button" role="radio" aria-checked="${f.auto_renew === false}" class="${f.auto_renew === false ? "on" : ""}" data-pl="autorenew" data-v="0"${dis}>${esc(t("admin.pool_ar_off"))}</button>
          </div>
          <div class="sm mut" style="margin-top:5px">${esc(f.auto_renew === false
            ? t("admin.pool_drw_ar_off_hint")
            : f.auto_renew === true
            ? t("admin.pool_drw_ar_on_hint")
            : t("admin.pool_drw_ar_follow_hint", {state: t(fops().auto_renew?.pool_enabled !== false ? "admin.pool_state_on" : "admin.pool_state_off")}))}</div>
        </div>
        <div style="margin-top:10px">
          <label>${esc(t("admin.pool_drw_urp_lbl"))}
            <input class="ain" data-plf="user_root_prefix" value="${esc(f.user_root_prefix)}" placeholder="${esc(t("admin.pool_drw_urp_ph", {diskDir: "{disk_dir}"}))}" autocomplete="off"${dis}>
          </label>
          <div class="sm mut" style="margin-top:5px">${t("admin.pool_drw_urp_hint", {diskDir: "<code>{disk_dir}</code>", user: "<code>{user}</code>", userLower: "<code>{user_lower}</code>", person: "<code>{person}</code>"})}</div>
          <div class="rn-state" id="plurpwarn" style="margin-top:6px${(f.allMembers || f.members.size > 0) && !urpVal ? "" : ";display:none"}">${t("admin.pool_drw_urp_warn", {diskDir: "<code>{disk_dir}</code>"})}</div>
        </div>
      </div>
    </details>`;

  // 池内主机复选列表：按已选主机自动约束同域 worker_home，异域或已归属他池主机自动标灰说明原因；
  // 编辑已有池且仍有未完成清单时，保持锁定原池共享域（与后端 save_pool 一致，防误切域丢共享清单）
  // 没跑完的清单数：管理接口（pool.manage_data 的 lists，同 pool_activity：共享队列里没跑完的）；没取到时按池卡统计
  const listsN = curPool?.lists ?? (curPool?.queue?.lists || 0), hasAct = listsN > 0;
  const lockedHome = !isNew && hasAct && curPool?.worker_home ? curPool.worker_home : null;
  const allHosts = st.opts?.hosts || [];
  const fleetSrvs = st.opts?.fleet_servers || [];
  const targetHome = poolTargetHome(st, curPool);
  const poolHostOpt = h => {
    const checked = f.hosts.has(h.id);
    if (h.pool_id && h.pool_id !== (isNew ? "" : id)) return {checked, disabled: true, why: t("admin.pool_host_in_other", {pool: h.pool_label || h.pool_id}), ord: 2};
    if (!h.eligible && !checked) return {checked, disabled: true, why: h.why || t("admin.pool_host_ineligible"), ord: 3};
    if (targetHome && h.worker_home !== targetHome && !checked) {
      const rsn = lockedHome ? t("admin.pool_host_home_locked", {home: h.worker_home}) : t("admin.pool_host_home_diff", {home: h.worker_home, target: targetHome});
      return {checked, disabled: true, why: rsn, ord: 2};
    }
    return {checked, disabled: false, why: h.returned ? t("admin.pool_host_returned_why") : "", ord: checked ? 0 : 1};
  };
  const sortedHosts = [...allHosts].sort((a, b) => poolHostOpt(a).ord - poolHostOpt(b).ord || a.id.localeCompare(b.id));
  const hostRows = sortedHosts.map(h => {
    const s = poolHostOpt(h), lock = !can || st.busy || s.disabled;
    const demBtn = can ? fleetDemotePop(h.id, {where: "pool", optHost: h, showPoolLink: false}) : "";
    const gpuSpec = h.gpu_names?.length
      ? gpuModelSummary(h.gpu_names, {singleCount: (h.gpus || h.gpu_names.length) > 1})
      : (h.gpus != null ? t("admin.pool_n_cards", {n: h.gpus}) : "");
    return `<div class="pl-row${s.disabled ? " mut" : ""}">
      <label class="pl-lbl"><input type="checkbox" data-plf="host" data-v="${esc(h.id)}"${s.checked ? " checked" : ""}${lock ? " disabled" : ""}>
      <span class="pl-m"><span class="pl-t"><b>${esc(h.label || h.id)}</b><code class="sm">${esc(h.id)}</code>${gpuSpec ? `<span class="badge b-mute num">${esc(gpuSpec)}</span>` : ""}<span class="chip">${esc(h.worker_home || "—")}</span>${h.from_fleet ? `<span class="badge b-mute">${esc(t("admin.pool_host_from_fleet"))}</span>` : ""}</span>
      ${s.why ? `<span class="sm mut">${esc(s.why)}</span>` : ""}</span></label>${demBtn ? `<span class="pl-ops">${demBtn}</span>` : ""}</div>`;
  }).join("");
  const multiHomes = new Set(allHosts.filter(h => h.eligible && h.worker_home).map(h => h.worker_home)).size > 1;
  const multiHomeTip = multiHomes
    ? `<div class="sm mut" style="margin-top:6px">${t("admin.pool_multi_home_tip", {path: "<code>/root/data1/labmon</code>"})}</div>` : "";
  const fleetBadge = fs => fs.state === "borrowed" ? `<span class="badge b-warn">${esc(fs.status)}</span>`
    : fs.state && fs.state !== "monitor_only" && fs.state !== "no_account" ? `<span class="badge b-ok">${esc(fs.status)}</span>`
    : `<span class="badge b-mute">${esc(fs.status || t("admin.pool_fleet_monitor_only"))}</span>`;
  const fleetRows = fleetSrvs.map(fs => {
    const h = DH.srv(fs.id);
    const canProm = can && !!fs.can_promote;
    const promOpen = canProm && popIs("pl-prom", fs.id);
    const promPop = canProm ? popConfirm(
      `<button class="btn mini-btn" type="button" data-pl="promask" data-v="${esc(fs.id)}"${st.busy ? " disabled" : ""}>${esc(t("admin.pool_prom_btn"))}</button>`,
      promOpen,
      !promOpen ? "" : `<div class="rk-say"><b>${t("admin.pool_prom_title", {label: esc(fs.label || fs.id), code: `<code>${esc(fs.id)}</code>`})}</b>${esc(t("member.sh_colon"))}${esc(t("admin.pool_prom_desc"))}</div>
        <div class="rk-need"><label class="sm pop-ck"><input type="checkbox" data-plf="promAck"${f.promAck ? " checked" : ""}${st.busy ? " disabled" : ""}> ${esc(t("admin.pool_prom_ack", {holder: fs.holder ? (langResolved() === "en" ? ` (${fs.holder})` : `（${fs.holder}）`) : ""}))}</label></div>
        ${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`,
      `<button class="btn pri" type="button" data-pl="promgo" data-v="${esc(fs.id)}"${st.busy || !f.promAck ? " disabled" : ""}>${esc(t(st.busy ? "admin.pool_prom_busy" : "admin.pool_prom_confirm"))}</button>`,
      true
    ) : "";
    return `<div class="pl-row${canProm ? "" : " mut"}" style="cursor:default">
      <span class="pl-m"><span class="pl-t"><b>${esc(fs.label || fs.id)}</b><code class="sm">${esc(fs.id)}</code>${fleetBadge(fs)}${fs.holder ? `<span class="sm mut">${esc(fs.holder)}</span>` : ""}${fs.pool ? `<span class="chip">${esc(fs.pool)}</span>` : ""}</span>
      <span class="sm mut">${esc(fs.why || t("admin.pool_prom_ineligible"))}</span></span>
      <span class="pl-ops">${promPop}<a class="btn mini-btn" href="${esc(h)}" data-drw="${esc(h)}">${esc(t("admin.pool_prom_go_fleet"))}</a></span></div>`;
  }).join("");
  const fleetOpen = !!(st.fleetOpen || POP?.k === "pl-prom");
  const fleetSec = fleetSrvs.length
    ? `<details class="dfold pl-fleet" data-plfold="fleet"${fleetOpen ? " open" : ""}>
        <summary><b>${esc(t("admin.pool_fleet_sum", {n: fleetSrvs.length}))}</b></summary>
        <div class="pl-fleet-body">
          <div class="row wrap" style="gap:8px;align-items:center;margin-bottom:6px"><span class="sm mut">${esc(t("admin.pool_fleet_hint"))}</span><span class="sp"></span><a class="btn mini-btn" href="#/hosts/scm">${esc(t("admin.pool_fleet_open_btn"))}</a></div>
          <div class="pl-list">${fleetRows}</div>
        </div>
      </details>` : "";
  const removedHosts = !isNew ? [...st.origHosts].filter(x => !f.hosts.has(x)) : [];
  const homeIntro = `<div class="sm mut" style="margin-bottom:6px">${t("admin.pool_home_intro", {code: "<code>gpus=N</code>"})}</div>`;
  const optsErrHtml = `<div class="rn-err">${esc(st.optsErr || t("admin.pool_opts_err_fallback"))} <button type="button" class="lnk" data-pl="optsretry"${st.busy ? " disabled" : ""}>${esc(t("common.retry"))}</button></div>`;
  const hostsBody = st.loading ? `<div class="empty">${esc(t("admin.pool_loading_hosts"))}</div>`
    : st.optsErr ? optsErrHtml
    : !can ? `<div class="empty">${esc(poolLanTip())}</div>`
    : (st.note ? `<div class="rn-state" style="margin-bottom:8px">${esc(st.note)}</div>` : "")
      + homeIntro
      + (fleetSrvs.length ? `<div class="sub" style="margin-top:4px">${esc(t("admin.pool_eligible_hosts_lbl"))}</div>` : "")
      + (hostRows ? `<div class="pl-list">${hostRows}</div>` : `<div class="empty">${esc(t("admin.pool_no_eligible_hosts"))}</div>`)
      + multiHomeTip
      + (removedHosts.length ? `<div class="rn-state">${esc(t("admin.pool_removed_hosts_note", {list: removedHosts.join(t("member.sh_sep_comma"))}))}</div>` : "")
      + fleetSec;
  const hostsExtra = targetHome
    ? `<span class="sm mut">${t("admin.pool_shared_dir_cur", {code: `<code>${esc(targetHome)}</code>`})}</span>`
    : `<span class="sm mut">${esc(t("admin.pool_shared_dir_hint"))}</span>`;

  // 池成员与调度权重合并为单一成员列表（#1110）：成员身份统一由 memberModel 解析，显式管理员只在管理员行出现一次；
  // 共有池上方提供「公平份额 / 管理员非抢占优先」切换（私有池隐藏）。
  const priOn = !isPrivate && !!f.admin_priority;
  const priSwitch = !isPrivate
    ? `<div class="pl-apri">
        <div class="sm mut" style="margin-bottom:5px">${esc(t("admin.pool_drw_pri_lbl"))}</div>
        <div class="seg form-seg" role="radiogroup" aria-label="${esc(t("admin.pool_drw_pri_lbl"))}">
          <button type="button" role="radio" aria-checked="${!priOn}" class="${!priOn ? "on" : ""}" data-pl="admin_priority" data-v="0"${dis}>${esc(t("admin.pool_drw_pri_fair"))}</button>
          <button type="button" role="radio" aria-checked="${priOn}" class="${priOn ? "on" : ""}" data-pl="admin_priority" data-v="1"${dis}>${esc(t("admin.pool_drw_pri_on"))}</button>
        </div>
        <div class="sm mut" style="margin-top:5px">${esc(t("admin.pool_drw_pri_hint"))}</div>
      </div>`
    : "";
  const shareOn = !isPrivate && f.share_mode === "shared";
  const shareInfo = !isPrivate ? poolShareGroupsInfo(st, curPool) : {targetHome: null, same: [], other: new Set()};
  const curSg = String(f.share_group || "").trim().toLowerCase();
  const shareErr = !isPrivate ? poolShareGroupError(st, curPool) : "";
  const sharePicksHtml = !shareInfo.targetHome
    ? `<div class="sm mut">${esc(t("admin.pool_drw_share_need_host"))}</div>`
    : shareInfo.same.length >= 6
    ? `<div class="pl-share-picks"><span class="sm mut">${esc(t("admin.pool_drw_share_picks_lbl"))}</span>${filterMenu({
        key: "pool:share_group",
        value: curSg,
        active: shareInfo.same.some(g => g.name === curSg),
        allLabel: t("admin.pool_drw_share_pick_menu_all"),
        options: shareInfo.same.map(g => ({
          value: g.name,
          label: `${g.name} (${g.labels.join(t("member.sh_sep_comma"))})`,
          search: `${g.name} ${g.labels.join(" ")}`,
        })),
        open: popIs("menu:fm:pool:share_group", ""),
        ariaLabel: t("admin.pool_drw_share_picks_aria"),
        cls: "fm-form fm-sm",
        attrs: dis.trim(),
      })}</div>`
    : shareInfo.same.length
    ? `<div class="pl-share-picks" role="group" aria-label="${esc(t("admin.pool_drw_share_picks_aria"))}"><span class="sm mut">${esc(t("admin.pool_drw_share_picks_lbl"))}</span>${shareInfo.same.map(g => {
        const on = g.name === curSg;
        return `<button type="button" class="wq${on ? " on" : ""}" aria-pressed="${on}" data-pl="share_pick" data-v="${esc(g.name)}"${dis}>${esc(g.name)} <span class="mut">(${esc(g.labels.join(t("member.sh_sep_comma")))})</span></button>`;
      }).join("")}</div>`
    : "";
  const shareSec = !isPrivate
    ? `<div class="pl-share">
        <div class="sm mut" style="margin-bottom:5px">${esc(t("admin.pool_drw_share_lbl"))}</div>
        <div class="seg form-seg" role="radiogroup" aria-label="${esc(t("admin.pool_drw_share_lbl"))}">
          <button type="button" role="radio" aria-checked="${!shareOn}" class="${!shareOn ? "on" : ""}" data-pl="share_mode" data-v="independent"${dis}>${esc(t("admin.pool_drw_share_ind"))}</button>
          <button type="button" role="radio" aria-checked="${shareOn}" class="${shareOn ? "on" : ""}" data-pl="share_mode" data-v="shared"${dis}>${esc(t("admin.pool_drw_share_on"))}</button>
        </div>
        ${shareOn ? `<div class="pl-share-body">
          <label>${esc(t("admin.pool_drw_share_group_lbl"))}
            <input class="ain" data-plf="share_group" value="${esc(f.share_group)}" placeholder="${esc(t("admin.pool_drw_share_group_ph"))}" maxlength="32" autocomplete="off"${dis}>
          </label>
          ${sharePicksHtml}
          <div class="sm mut">${esc(t("admin.pool_drw_share_hint"))}</div>
          <div class="rn-err" id="plshareerr" style="${shareErr ? "" : "display:none"}">${esc(shareErr)}</div>
        </div>` : ""}
      </div>`
    : "";
  const ready = poolOptsReady(st);
  const mm = can && ready ? poolMemberModel(st) : {rows: [], wRows: [], totW: 0, adminsLeft: []};
  const wRows = mm.wRows, totW = mm.totW;
  const wByUser = new Map(wRows.map(r => [r.user, r]));
  const selGpus = poolSelectedGpus(st);
  const hasExplicitAdmW = r => !isPrivate && r.wAdmin && Object.prototype.hasOwnProperty.call(f.weights, r.user);
  const anyCustomW = wRows.some(r => Math.abs(r.weight - 1) >= 1e-9 || hasExplicitAdmW(r));
  const admAddHtml = can && ready && mm.adminsLeft.length
    ? `<div class="pw-adms">${mm.adminsLeft.map(a => `<button type="button" class="btn mini-btn" data-pl="pwaddadm" data-v="${esc(a.low)}"${dis}>${esc(t("member.acct_ext_adm_add", {name: a.person || a.name}))}</button>`).join("")}</div>`
      + (!isPrivate && !priOn ? `<div class="sm mut" style="margin-top:4px">${esc(t("admin.pool_w_adm_unweighted_hint"))}</div>` : "")
    : "";
  const wCapHtml = r => memberWeightCapHtml(r, {totW, gpus: selGpus, editW: f.editW, can, busy: st.busy, dataAttr: "data-pl", winAttr: "data-plwin"});
  const memLock = !can || st.busy;
  const memRows = mm.rows.map(u => memberRowHtml(u, u.checked ? wByUser.get(u.low) : null,
    {allMembers: f.allMembers, lock: memLock || f.allMembers, memAttr: 'data-plf="member"', memVal: u.low, cap: wCapHtml})).join("");
  const admWeightRows = priOn ? "" : wRows.filter(r => r.admin).map(r => memberAdminRowHtml(r,
    {memAttr: 'data-plf="member"', memVal: r.user, lock: memLock, cap: wCapHtml(r), actAttr: "data-pl", canRm: true, busy: memLock,
      rmTip: isPrivate ? "" : t("admin.pool_w_rm_adm_fair_tip")})).join("");
  const weightResetBtn = can && ready && wRows.length
    ? `<button type="button" class="btn mini-btn" data-pl="pwreset"${st.busy || !anyCustomW ? " disabled" : ""} ${tip(t(anyCustomW ? "admin.pool_w_reset_tip_on" : "admin.pool_w_reset_tip_off"))}>${esc(t("member.acct_ext_w_reset"))}</button>` : "";
  const memWeightBody = st.loading ? `<div class="empty">${esc(t("admin.pool_loading_accounts"))}</div>`
    : !can ? `<div class="empty">${esc(poolLanTip())}</div>`
    : !ready ? optsErrHtml
    : priSwitch + shareSec
      + `<div class="sm mut" style="margin-bottom:6px">${esc(t(priOn ? "admin.pool_drw_pri_mem_intro" : "admin.pool_mem_weight_intro"))}</div>`
      + (wRows.length ? poolWeightBar(wRows, selGpus, {id: "plwbar"}) : "")
      + `<div class="pl-list">
          <label class="pl-row"><input type="checkbox" data-plf="allMembers"${f.allMembers ? " checked" : ""}${dis}>
            <span class="pl-m"><span class="pl-t"><b>${t("admin.pool_all_users_lbl", {star: "<code>*</code>"})}</b></span><span class="sm mut">${esc(t("admin.pool_all_users_desc"))}</span></span></label>
          ${memRows || `<div class="empty">${esc(t("admin.pool_no_users_empty"))}</div>`}
          ${admWeightRows}
        </div>`
      + admAddHtml;

  // 固定底栏 + 编辑态 popConfirm 删除确认
  const vErr = can && !st.loading ? (poolOptsReady(st) ? poolValidation(st, curPool) : t("admin.pool_verr_opts_missing")) : "";
  const delOpen = !isNew && popIs("pl-del", id);
  const delWarn = hasAct ? `<div class="rk-need"><div>${esc(t("admin.pool_del_warn_lists", {n: listsN}))}</div>
    <label class="sm pop-ck"><input type="checkbox" data-plf="forceDel"${f.forceDel ? " checked" : ""}${st.busy ? " disabled" : ""}> ${esc(t("admin.pool_del_force_ack"))}</label></div>` : "";
  const anchoredHs = !isNew ? (D.hosts || []).filter(h => h?.weight_pool === id) : [];
  const anchorWarn = anchoredHs.length
    ? `<div class="sm mut" style="margin-top:6px">${t("admin.pool_del_anchor_warn", {hosts: anchoredHs.map(h => `<b>${esc(h.label || h.id)}</b>`).join(t("member.sh_sep_comma"))})}</div>` : "";
  const delPop = !isNew && can ? popConfirm(
    `<button class="btn danger" type="button" data-pl="delask"${st.busy ? " disabled" : ""}>${esc(t("admin.pool_del_btn"))}</button>`,
    delOpen,
    !delOpen ? "" : `<div class="rk-say"><b>${t("admin.pool_del_title", {label: esc(curPool?.label || id), code: `<code>${esc(entryPreview)}</code>`})}</b>${esc(t("member.sh_colon"))}${esc(t("admin.pool_del_desc"))}</div>
      ${anchorWarn}${delWarn}${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`,
    `<button class="btn pri dz" type="button" data-pl="delgo"${st.busy || (hasAct && !f.forceDel) ? " disabled" : ""}>${esc(t(st.busy ? "admin.pool_del_busy" : "admin.pool_del_confirm"))}</button>`,
    true
  ) : "";
  const foot = can
    ? `<div class="rn"><button class="btn pri" type="button" data-pl="save"${st.busy || st.loading || !!vErr ? " disabled" : ""}>${esc(st.busy ? t("common.saving") : isNew ? t("member.sh_db_pool_new") : t("common.save"))}</button>
       <button class="btn" type="button" data-dclose${st.busy ? " disabled" : ""}>${esc(t("common.close"))}</button>
       <span class="sm mut" id="plverr">${esc(vErr)}</span><span class="sp"></span>${delPop}</div>${st.err ? `<div class="rn-err">${esc(st.err)}</div>` : ""}`
    : `<div class="rn"><button class="btn" type="button" data-dclose>${esc(t("common.close"))}</button><span class="sm mut">${esc(poolLanTip())}</span></div>`;
  return dHead(`<span class="fav">${icon("zap")}</span>`, isNew ? esc(t("member.sh_db_pool_new")) : esc(t("admin.pool_drw_edit_hd", {id: curPool?.label || id})),
      isNew ? esc(t("admin.pool_drw_sub_new")) : esc(t("admin.pool_drw_sub_edit", {entry: entryPreview})))
    + `<div class="db">${dSec(esc(t("admin.pool_sec_basic")), basic, helpTip("pool_edit"))}${dSec(esc(t("admin.pool_sec_hosts")), hostsBody, hostsExtra)}${dSec(esc(t("admin.pool_sec_members")), memWeightBody, `${helpTip("pool_weight")}${weightResetBtn}`)}</div>`
    + `<footer class="dft">${foot}</footer>`;
}
function poolInput(t, how) {
  if (!PM) return;
  const curPool = !PM.isNew ? (D.pool?.pools || []).find(x => x.id === PM.id) : null;
  if (!canPoolManage(curPool)) return;
  const k = t.dataset.plf, f = PM.form;
  PM.err = null;
  if (k === "id" || k === "label" || k === "user_root_prefix" || k === "share_group" || k === "limitCustom") {
    if (k === "user_root_prefix") PM.prefixEdited = true;
    f[k] = t.value; PM.dirty = true;
    if (how === "input") {
      PENDING = true;
      const err = poolValidation(PM, curPool), sb = document.querySelector('[data-pl="save"]'), ve = document.getElementById("plverr"), en = document.getElementById("plentry"), uw = document.getElementById("plurpwarn");
      if (sb) sb.disabled = PM.busy || PM.loading || !!err || !poolOptsReady(PM);
      if (ve) ve.textContent = err;
      if (en && k === "id") { const p = f.id.trim(); en.textContent = p ? (p === "pool" ? "pool" : `pool:${p}`) : "pool:<id>"; }
      if (uw && k === "user_root_prefix") uw.style.display = (f.allMembers || f.members.size > 0) && !f.user_root_prefix.trim() ? "" : "none";
      const advSum = document.getElementById("pladvsum");
      if (advSum && k === "user_root_prefix") advSum.textContent = poolAdvSummary(f);
      if (k === "share_group") {
        const sErr = poolShareGroupError(PM, curPool), se = document.getElementById("plshareerr");
        if (se) { se.textContent = sErr; se.style.display = sErr ? "" : "none"; }
        const curG = f.share_group.trim().toLowerCase();
        for (const btn of document.querySelectorAll?.('[data-pl="share_pick"]') || []) {
          const on = btn.dataset?.v === curG;
          btn.classList?.toggle("on", on);
          btn.setAttribute?.("aria-pressed", String(on));
        }
      }
      if (k === "limitCustom") {
        const le = document.getElementById("pllimiterr"), lh = document.getElementById("pllimithint");
        const lres = poolLimitNorm(f.limitCustom);
        const showErr = !lres.ok && String(f.limitCustom ?? "").trim() !== "";
        if (le) { le.textContent = showErr ? lres.err : ""; le.style.display = showErr ? "" : "none"; }
        if (lh) lh.textContent = poolLimitEqText(f.limitCustom);
      }
      return;
    }
  } else if (k === "host") {
    const v = t.dataset.v;
    t.checked ? f.hosts.add(v) : f.hosts.delete(v);
    poolSuggestPrefix(PM);
    PM.dirty = true;
  } else if (k === "allMembers") {
    f.allMembers = t.checked;
    PM.dirty = true;
  } else if (k === "member") {
    const v = t.dataset.v;
    t.checked ? f.members.add(v) : f.members.delete(v);
    PM.dirty = true;
  } else if (k === "forceDel") {
    f.forceDel = t.checked;
  } else if (k === "promAck") {
    f.promAck = t.checked;
  }
  render(false);
}
async function poolAct(act, d) {
  if (!PM || PM.busy) return;
  const curPool = !PM.isNew ? (D.pool?.pools || []).find(x => x.id === PM.id) : null;
  if (!canPoolManage(curPool)) return;
  const st = PM, f = st.form, visit = st.visit;
  if (act === "mode") {
    f.exclusive = d.v === "1"; st.dirty = true; st.err = null;
    return render(false);
  }
  if (act === "max_job_min") {
    if (!st.isNew && curPool?.owner) return;
    const v = ["none", "60", "120", "240", "custom"].includes(d.v) ? d.v : "none";
    f.limitMode = v;
    st.dirty = true; st.err = null;
    render(false);
    if (v === "custom") document.querySelector?.('input[data-plf="limitCustom"]')?.focus?.();
    return;
  }
  if (act === "admin_priority") {
    if (!st.isNew && curPool?.owner) return;
    const next = d.v === "1";
    f.admin_priority = next;
    if (next) {
      for (const a of st.opts?.admins || []) {
        const low = String(a?.name || "").trim().toLowerCase();
        if (low) { delete f.weights[low]; if (f.editW?.user === low) f.editW = null; }
      }
      for (const low of f.weightAdmins) {
        delete f.weights[low];
        if (f.editW?.user === low) f.editW = null;
      }
      f.weightAdmins.clear();
    }
    st.dirty = true; st.err = null;
    return render(false);
  }
  if (act === "share_mode") {
    if (!st.isNew && curPool?.owner) return;
    f.share_mode = d.v === "shared" ? "shared" : "independent";
    st.dirty = true; st.err = null;
    return render(false);
  }
  if (act === "share_pick") {
    if (!st.isNew && curPool?.owner) return;
    const g = String(d.v || "").trim().toLowerCase();
    f.share_mode = g ? "shared" : "independent";
    f.share_group = g;
    st.dirty = true; st.err = null;
    return render(false);
  }
  if (act === "autorenew") {
    f.auto_renew = d.v === "1" ? true : d.v === "0" ? false : null; st.dirty = true; st.err = null;
    return render(false);
  }
  if (act === "pwe" && d.v) {
    const low = String(d.v).toLowerCase(), cur = f.weights[low] > 0 ? f.weights[low] : 1;
    f.editW = {user: low, val: wtxt(cur)};
    render(false);
    const escU = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(low) : low;
    const inp = document.querySelector?.(`input[data-plwin="${escU}"]`);
    if (inp) { inp.focus?.(); inp.select?.(); }
    return;
  }
  if ((act === "pwd" || act === "pwu") && d.v) {
    const low = String(d.v).toLowerCase(), cur = f.weights[low] > 0 ? f.weights[low] : 1;
    f.editW = null;
    const to = wStep(cur, act === "pwd" ? -1 : 1);
    if (to != null) poolWeightSet(low, to);
    return;
  }
  if (act === "pwreset") {
    f.editW = null;
    f.weights = {};
    f.weightAdmins.clear();
    st.dirty = true; st.err = null;
    return render(false);
  }
  if (act === "pwaddadm" && d.v) {
    if (f.admin_priority) return;
    const low = String(d.v).toLowerCase();
    f.weightAdmins.add(low);
    if (!(low in f.weights)) f.weights[low] = 1;
    st.dirty = true;
    return render(false);
  }
  if (act === "optsretry") return poolLoadOpts(st);
  if (act === "pwrmadm" && d.v) {
    // 只删自定义权重，保留管理员的显式成员授权（与共享主机抽屉一致）
    const low = String(d.v).toLowerCase();
    f.weightAdmins.delete(low);
    delete f.weights[low];
    if (f.editW?.user === low) f.editW = null;
    st.dirty = true;
    return render(false);
  }
  if (act === "delask" && !st.isNew) {
    f.forceDel = false;
    popToggle("pl-del", st.id);
    return render(false);
  }
  if (act === "promask" && d.v) {
    f.promAck = false; st.err = null;
    popToggle("pl-prom", d.v);
    return render(false);
  }
  if (act === "promgo" && d.v) {
    if (!f.promAck) return;
    st.busy = true; st.err = null;
    if (POP?.k === "pl-prom") POP.err = null;
    render(false);
    try {
      const r = await postJSON("api/fleet/promote", {id: d.v, confirmed: true});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (PM === st && st.visit === visit) {
        popClose();
        f.promAck = false;
        st.busy = false;
        st.note = j.msg || t("admin.pool_prom_done_msg", {id: d.v});
        await poolLoadOpts(st, true);
        collectNow(false);                             // 后端已 wake_dirty() 唤醒新配置采集，复用该轮不逼出第二轮（#554）
      }
    } catch (e) {
      if (PM === st && st.visit === visit) {
        st.busy = false;
        if (POP?.k === "pl-prom") POP.err = e.message || String(e);
        else st.err = e.message || String(e);
        render(false);
      }
    }
    return;
  }
  if (act === "save") {
    if (!poolOptsReady(st)) return;
    const verr = poolValidation(st, curPool);
    if (verr) { st.err = verr; return render(false); }
    st.busy = true; st.err = null; render(false);
    try {
      const isPrivate = !st.isNew && !!curPool?.owner;
      const mw = {};
      for (const r of poolMemberModel(st).wRows) {
        if (Math.abs(r.weight - 1) >= 1e-9 || (!isPrivate && r.wAdmin && Object.prototype.hasOwnProperty.call(f.weights, r.user))) {
          mw[r.user] = r.weight;
        }
      }
      const payload = {
        id: st.isNew ? f.id.trim() : st.id,
        label: f.label.trim() || null,
        hosts: [...f.hosts],
        members: f.allMembers ? ["*"] : [...f.members],
        member_weights: mw,
        exclusive: !!f.exclusive,
        auto_renew: typeof f.auto_renew === "boolean" ? f.auto_renew : null,
        user_root_prefix: f.user_root_prefix.trim() || null,
        create: st.isNew,
      };
      if (!isPrivate) {
        payload.admin_priority = !!f.admin_priority;
        payload.share_group = f.share_mode === "shared" ? f.share_group.trim().toLowerCase() : null;
        const lim = poolLimitValue(f);
        if (!lim.ok) { st.busy = false; st.err = lim.err; return render(false); }
        payload.max_job_min = lim.value;
      }
      const r = await postJSON("api/pools/save", payload);
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (PM === st && st.visit === visit) {
        if (PMW_EDIT?.pid === payload.id) PMW_EDIT = null;
        const localP = Array.isArray(D.pool?.pools) ? D.pool.pools.find(x => x && x.id === payload.id) : null;
        if (localP && j.share_state) poolApplyMemberWeight(localP, "", 1, mw, {shareState: j.share_state});
        if (typeof extSyncPoolWeights === "function") extSyncPoolWeights(payload.id, mw);
        if (typeof standaloneMetaInvalidate === "function") standaloneMetaInvalidate();
        poolLeave();
        poolMsg(
          j.msg || t("admin.pool_save_done_msg"),
          canPoolExpand() ? {href: DH.poolExpand(), label: t("admin.pool_save_expand_link")} : null
        );
        closeDrw();
        return collectNow(false);                      // 后端已 wake_dirty() 唤醒新配置采集，复用该轮避免双轮叠加等待（#554）
      }
    } catch (e) {
      if (PM === st && st.visit === visit) { st.busy = false; st.err = e.message || String(e); render(false); }
    }
    return;
  }
  if (act === "delgo" && !st.isNew) {
    st.busy = true; st.err = null;
    if (POP?.k === "pl-del") POP.err = null;
    render(false);
    try {
      const r = await postJSON("api/pools/remove", {id: st.id, force: !!f.forceDel});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (PM === st && st.visit === visit) {
        if (Array.isArray(D.pool?.pools)) D.pool.pools = D.pool.pools.filter(p => p && p.id !== st.id);
        if (typeof standaloneMetaInvalidate === "function") standaloneMetaInvalidate();
        poolLeave();
        poolMsg(j.msg || t("admin.pool_del_done_msg"));
        closeDrw();
        return collectNow(false);                      // 复用后端刚唤醒的新配置采集轮次，避免双轮叠加等待（#554）
      }
    } catch (e) {
      if (PM === st && st.visit === visit) {
        st.busy = false;
        if (POP?.k === "pl-del") POP.err = e.message || String(e);
        else st.err = e.message || String(e);
        render(false);
      }
    }
  }
}


function schedGrpToggle(gk) {
  if (!gk) return;
  if (SCH_EXP.has(gk)) SCH_EXP.delete(gk);
  else SCH_EXP.add(gk);
  render(false);
}
function schedNowText(cards, queued, waiting = 0, running = 0) {
  return [
    cards ? t("member.sh_now_cards", {n: wtxt(cards)}) : "",
    running ? t("member.sh_now_running", {n: running}) : "",
    queued ? t("member.sh_now_queued", {n: queued}) : "",
    !queued && waiting ? t("member.sh_now_waiting", {n: waiting}) : "",
  ].filter(Boolean).join(" · ");
}

function poolApplyMemberWeight(pool, userLow, effW, memberWeights, {exempt = null, shareState = null} = {}) {
  if (!pool) return;
  const hitRow = userLow && Array.isArray(pool.user_stats)
    ? pool.user_stats.find(r => r && String(r.user || "").toLowerCase() === userLow) : null;
  if (memberWeights && typeof memberWeights === "object") {
    pool.member_weights = {...memberWeights};
  } else if (userLow) {
    const mw = {...(pool.member_weights || {})};
    const keepAdmOne = !pool.owner && !pool.admin_priority && !!hitRow?.admin && exempt !== true;
    if (exempt === true || (Math.abs(effW - 1) < 1e-9 && !keepAdmOne)) delete mw[userLow];
    else mw[userLow] = effW;
    pool.member_weights = mw;
  }
  if (shareState === "pending") {
    pool.share_state = "pending";
    pool.contended = false;
    pool.crank_n = 0;
  }
  const isPri = r => !!r?.admin_priority;
  const isEx = r => !isPri(r) && !!r?.fair_exempt;
  if (Array.isArray(pool.user_stats)) {
    if (hitRow && !isPri(hitRow)) {
      if (exempt === true) {
        hitRow.fair_exempt = true;
        hitRow.weight = 0;
        hitRow.deserved = 0;
        hitRow.crank = null;
        hitRow.puse = null;
        hitRow.local_puse = null;
        delete hitRow.used_pct;
        delete hitRow.deserved_pct;
        delete hitRow.cuse_sum;
      } else if (exempt === false) {
        hitRow.fair_exempt = false;
        hitRow.weight = effW;
      } else {
        hitRow.weight = effW;
      }
    }
    const rawGpus = Number(pool.gpus || 0);
    const exclGpus = pool.user_stats.reduce((a, r) => a + ((isPri(r) || isEx(r)) ? Math.max(0, Number(r.gpus || 0)) : 0), 0);
    const poolGpus = Math.max(0, rawGpus - exclGpus);
    let totW = 0, actW = 0;
    const compByKey = new Map();
    for (const r of pool.user_stats) {
      if (!r || typeof r !== "object") continue;
      if (shareState === "pending") {
        r.crank = null;
        r.puse = null;
        r.local_puse = null;
        delete r.used_pct;
        delete r.deserved_pct;
        delete r.cuse_sum;
      }
      if (isPri(r) || isEx(r)) continue;
      const rw = poolStatWeight(r);
      totW += rw;
      if (r.active) actW += rw;
      if (r.deserved_pct != null) {
        const ck = r.pk != null ? `pk:${r.pk}` : `u:${String(r.user || "").toLowerCase()}`;
        compByKey.set(ck, Math.max(compByKey.get(ck) || 0, rw));
      }
    }
    pool.total_w = +(totW.toFixed(3));
    pool.active_w = +(actW.toFixed(3));
    const cTotW = [...compByKey.values()].reduce((a, v) => a + v, 0);
    for (const r of pool.user_stats) {
      if (!r || typeof r !== "object") continue;
      if (isPri(r) || isEx(r)) {
        r.weight = 0;
        r.deserved = 0;
        if (isPri(r)) r.deserved_pct = 0;
        continue;
      }
      const rw = poolStatWeight(r);
      r.deserved = poolGpus > 0 && totW > 0 ? +(poolGpus * rw / totW).toFixed(1) : 0;
      if (r.deserved_pct != null && cTotW > 0) r.deserved_pct = +(100 * rw / cTotW).toFixed(2);
    }
  }
  if (Array.isArray(pool.shares)) {
    const priUsers = new Set(Array.isArray(pool.user_stats)
      ? pool.user_stats.filter(r => isPri(r)).map(r => String(r.user || "").toLowerCase()).filter(Boolean)
      : []);
    const mw = pool.member_weights || {};
    let sTot = 0;
    for (const s of pool.shares) {
      const su = String(s.user || "").toLowerCase();
      if (pool.admin_priority && (s.admin || priUsers.has(su))) {
        s.weight = 0; s.pct = 0;
        continue;
      }
      s.weight = Number(mw[su]) > 0 ? Number(mw[su]) : 1;
      sTot += s.weight;
    }
    for (const s of pool.shares) {
      const su = String(s.user || "").toLowerCase();
      if (pool.admin_priority && (s.admin || priUsers.has(su))) continue;
      s.pct = sTot > 0 ? +(100 * s.weight / sTot).toFixed(1) : 0;
    }
  }
}
async function poolMemWSet(pid, user, w, {allowExempt = false, remove = false} = {}) {
  const low = String(user || "").toLowerCase();
  const key = poolMemWKey(pid, low);
  const pool = (D.pool?.pools || []).find(x => x && x.id === pid);
  const curRow = (pool?.user_stats || []).find(r => String(r.user || "").toLowerCase() === low);
  const okGate = allowExempt ? (canPoolMemberWeight(pool) && !curRow?.admin_priority) : canPoolMemberWeight(pool, curRow);
  if (!low || !pool || !okGate || PMW_BUSY.has(key)) return;
  if (remove) {
    if (!curRow?.admin || curRow?.admin_priority) return;
  } else {
    const norm = +(Number(w).toFixed(3));
    if (!Number.isFinite(norm) || norm <= 0 || norm > 1000) return;
    const curW = curRow?.fair_exempt ? 0 : (Number(curRow?.weight) > 0 ? Number(curRow.weight) : (Number(pool.member_weights?.[low]) > 0 ? Number(pool.member_weights[low]) : 1));
    if (Math.abs(norm - curW) < 1e-9) return;
    w = norm;
  }
  PMW_BUSY.add(key);
  render(false);
  try {
    const r = await postJSON("api/pools/weight", {id: pid, user: low, weight: remove ? null : w});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    const effW = remove ? 0 : (Number(j.weight) > 0 ? +(Number(j.weight).toFixed(3)) : Number(w));
    const nextPool = (D.pool?.pools || []).find(x => x && x.id === pid);
    const exempt = remove ? true : (allowExempt ? false : null);
    if (nextPool) poolApplyMemberWeight(nextPool, low, effW, j.member_weights, {exempt, shareState: j.share_state || null});
    if (typeof extSyncPoolWeights === "function") extSyncPoolWeights(pid, (nextPool || pool).member_weights || {});
    const pLbl = (nextPool || pool).label || pid;
    smsg(j.msg || (remove ? t("admin.pool_w_saved_rm_msg", {pool: pLbl, user: low}) : t("admin.pool_w_saved_msg", {pool: pLbl, user: low, w: wtxt(effW)})));
    if (j.changed && typeof collectNow === "function") collectNow(false);
  } catch (e) {
    smsg(t("member.sh_weight_save_err", {err: e.message || e}));
  } finally {
    PMW_BUSY.delete(key);
    render(false);
  }
}
function poolMemWCancel() {
  if (!PMW_EDIT) return;
  PMW_EDIT = null;
  render(false);
}
function poolMemWCommit(pid, user, raw) {
  const low = String(user || "").toLowerCase();
  if (!PMW_EDIT || PMW_EDIT.pid !== pid || PMW_EDIT.user !== low) return;
  PMW_EDIT = null;
  const s = String(raw ?? "").trim().replace(/^[×xX]\s*/, "");
  if (!s) return render(false);
  const v = Number(s);
  const norm = +(v.toFixed(3));
  if (!Number.isFinite(v) || v <= 0 || v > 1000 || norm <= 0) {
    smsg(t("admin.pool_err_weight_range"));
    return render(false);
  }
  return poolMemWSet(pid, low, norm);
}
function poolMemWAct(act, d) {
  const pid = d?.pid || "", low = String(d?.v || "").toLowerCase();
  if (!pid || !low || PMW_BUSY.has(poolMemWKey(pid, low))) return;
  const pool = (D.pool?.pools || []).find(x => x && x.id === pid);
  const row = (pool?.user_stats || []).find(r => String(r.user || "").toLowerCase() === low);
  if (!pool) return;
  if (act === "pwone") {
    PMW_EDIT = null;
    if (row?.fair_exempt && canPoolMemberWeight(pool)) return poolMemWSet(pid, low, 1, {allowExempt: true});
    return;
  }
  if (act === "pwrmadm") {
    PMW_EDIT = null;
    if (row?.admin && !row.admin_priority && !row.fair_exempt && canPoolMemberWeight(pool, row)) return poolMemWSet(pid, low, null, {remove: true});
    return;
  }
  if (!canPoolMemberWeight(pool, row)) return;
  const curW = Number(row?.weight) > 0 ? Number(row.weight) : (Number(pool.member_weights?.[low]) > 0 ? Number(pool.member_weights[low]) : 1);
  if (act === "pwe") {
    PMW_EDIT = {pid, user: low, val: wtxt(curW)};
    render(false);
    const cssEsc = s => (typeof CSS !== "undefined" && CSS.escape ? CSS.escape(s) : s);
    const inp = document.querySelector?.(`input[data-pid="${cssEsc(pid)}"][data-pmwin="${cssEsc(low)}"]`);
    if (inp) { inp.focus?.(); inp.select?.(); }
    return;
  }
  if (act === "pwd" || act === "pwu") {
    PMW_EDIT = null;
    const to = wStep(curW, act === "pwd" ? -1 : 1);
    if (to != null) return poolMemWSet(pid, low, to);
  }
}

function schedPersonRow({whoName, pw, use, localUse = null, rk, fairRankTot, hlH, gk = "", open = false, flagBadges = "", togBtn = "",
                         bar, nowTxt, waitTipAttr, waitSeconds, grpTotHtml, edit = false, pwCellHtml = "", adminPriority = false, fairExempt = false}) {
  const bg = poolMemColor(whoName);
  const avIn = avatarInner(whoName);
  const av = `<span class="fav sm${avIn.has ? " has-av" : ""}" style="--pc:${esc(bg)}" aria-hidden="true">${avIn.has ? avIn.html : esc(pabbr(whoName))}</span>`;
  const rkBadge = adminPriority || fairExempt ? "" : fairRankBadge(rk, fairRankTot, use, pw, hlH, {cls: "sch-rk"});
  const pwCell = pwCellHtml || `<span class="badge ${Math.abs(pw - 1) > 1e-6 ? "b-ok" : "b-mute"} num" ${tip(t("member.sh_pw_member_tip", {w: wtxt(pw)}))}>${esc(t("member.sh_pw_member_lbl", {w: wtxt(pw)}))}</span>`;
  const cuseSub = adminPriority || fairExempt || use == null ? ""
    : localUse != null
    ? `<div class="sch-cuse-sub sm mut num" ${tip(t("member.sh_cuse_share_tip", {local: g1(localUse), total: g1(use), hl: wtxt(hlH)}))}>${esc(t("member.sh_cuse_share_txt", {local: g1(localUse), total: g1(use)}))}</div>`
    : `<div class="sch-cuse-sub sm mut num" ${tip(t("member.sh_cuse_sub_tip", {u: g1(use), hl: wtxt(hlH)}))}>${esc(t("member.sh_my_cuse_txt", {u: g1(use), hl: wtxt(hlH)}))}</div>`;
  return `<tr class="sch-pp${open ? " open" : ""}"${gk ? ` data-sch-grp="${esc(gk)}"` : ""}>
    <td><div class="sch-pp-who">${av}${rkBadge}<b class="sch-pp-nm ell" ${tip(whoName)}>${esc(whoName)}</b>${flagBadges}${togBtn}</div></td>
    <td class="nw" data-label="${esc(t("member.sh_col_weight"))}">${pwCell}</td>
    <td>${bar}${cuseSub}</td>
    <td class="sm sch-now" data-label="${esc(t("member.sh_col_now"))}">${nowTxt || `<span class="mut">—</span>`}</td>
    <td class="sm nw" data-label="${esc(t("member.sh_col_avg_wait"))}" ${waitTipAttr}>${waitSeconds == null ? `<span class="mut">—</span>` : dur(waitSeconds)}</td>
    <td class="r sm nw" data-label="${esc(t("member.sh_col_tot_usage"))}">${grpTotHtml}</td>
    ${edit ? `<td class="r sch-act"></td>` : ""}</tr>`;
}

function memberSchedCard(pool) {
  const host = pool.sharedHost, admin = poolViewAdmin(), scope = t(host ? "member.sh_scope_host" : "member.sh_scope_pool");
  const rows = (pool.user_stats || []).filter(r => r.name && (admin || r.self || r.other));
  if (!rows.length && (!host || !pool.user_stats)) return "";
  const shareMeta = host ? {state: "independent", pendingLike: false, summary: "", noteHtml: ""} : poolShareMeta(pool, admin);
  const canEditMemW = !host && admin && canPoolMemberWeight(pool);
  const schedById = admin ? new Map((D.sched?.projects || []).map(p => [p.id, p])) : null;
  const hasProj = admin && rows.some(r => Object.keys(r.projects || {}).length > 0);
  const edit = admin && rows.some(r => Object.keys(r.projects || {}).some(pid => schedById.has(pid) && canWrite(pid)));
  const isGrpOpen = (gk, projects) => !!gk && (SCH_EXP.has(gk) || projects.some(([pid]) =>
    (POP && ["sf", "su", "sp", "sr", "sw"].includes(POP.k) && POP.id === pid) || WED?.pid === pid));
  const sortProjects = projects => projects.sort(([aId, a], [bId, b]) => {
    const aRun = Number(a?.running) || 0, bRun = Number(b?.running) || 0;
    const aQ = Number(a?.queued) || 0, bQ = Number(b?.queued) || 0;
    return (bRun + bQ > 0 ? 1 : 0) - (aRun + aQ > 0 ? 1 : 0) || bRun - aRun || bQ - aQ || aId.localeCompare(bId);
  });
  const colW = esc(t("member.sh_col_weight")), colBar = esc(t("member.sh_col_used_deserved")),
    colNow = esc(t("member.sh_col_now")), colWait = esc(t("member.sh_col_avg_wait")), colTot = esc(t("member.sh_col_tot_scope", {scope}));
  // 本池子行严禁混入全站 D.sched 的 pw/puse/wait_avg/totals，仅匹配项目级 w/focus/paused 与操作按钮
  const childRow = ([id, jobs]) => {
    const sp = schedById?.get(id) || null;
    const rawName = pname(id);
    const nameHtml = visibleProject(id)
      ? `<a class="sch-proj-nm ell" href="#/p/${encodeURIComponent(id)}" ${tip(rawName)}>${esc(rawName)}</a>`
      : `<span class="sch-proj-nm ell" ${tip(rawName)}>${esc(rawName)}</span>`;
    const badges = sp
      ? `${sp.focus ? `<span class="badge b-ok" ${tip(flagTip("focus", sp))}>${esc(t("member.sh_ovr_focus"))}${sp.focus.hosts ? esc(t("member.sh_partial_hosts")) : ""}</span>` : ""}${sp.paused ? `<span class="badge b-mute" ${tip(flagTip("paused", sp))}>${esc(t("member.sh_paused_badge"))}${sp.paused.hosts ? esc(t("member.sh_partial_hosts")) : ""}</span>` : ""}`
      : "";
    const wHtml = sp ? schedW(sp, {compact: true}) : `<span class="mut">—</span>`;
    const nowTxt = schedNowText(0, Number(jobs?.queued) || 0, 0, Number(jobs?.running) || 0);
    const actHtml = edit ? `<td class="r sch-act">${sp && canWrite(id) ? `<span class="sch-act-in">${schedBtns(sp)}</span>` : ""}</td>` : "";
    return `<tr class="sch-child"><td><div class="sch-proj-cell"><span class="dot" style="background:${color(id)}"></span>${nameHtml}${badges}</div></td>`
      + `<td class="nw" data-label="${colW}">${wHtml}</td>`
      + `<td class="sm mut" data-label="${colBar}">—</td>`
      + `<td class="sm sch-now" data-label="${colNow}">${nowTxt || `<span class="mut">—</span>`}</td>`
      + `<td class="sm mut nw" data-label="${colWait}">—</td>`
      + `<td class="r sm mut nw" data-label="${colTot}">—</td>${actHtml}</tr>`;
  };
  const body = rows.map(r => {
    const isPri = !!r.admin_priority;
    const isExempt = !isPri && !!r.fair_exempt;
    const w = isPri || isExempt ? 0 : poolStatWeight(r);
    const userLow = String(r.user || "").toLowerCase();
    const busy = PMW_BUSY.has(poolMemWKey(pool.id, userLow));
    let pwCellHtml = "";
    if (isPri) {
      pwCellHtml = `<span class="badge b-info sch-pri-badge" ${tip(t("member.pool_pri_row_w_tip"))}>${esc(t("member.pool_pri_row_w"))}</span>`;
    } else if (isExempt) {
      const setBtn = canEditMemW && userLow
        ? `<button type="button" class="btn mini-btn" data-pmw="pwone" data-v="${esc(userLow)}" data-pid="${esc(pool.id)}"${busy ? " disabled" : ""} ${tip(t("admin.pool_w_set_one_tip"))}>${esc(t("admin.pool_w_set_one"))}</button>` : "";
      pwCellHtml = `<span class="pmw-cell"><span class="badge b-mute" ${tip(t("member.pool_exempt_tip"))}>${esc(t("member.pool_exempt_row_w"))}</span>${setBtn}</span>`;
    } else if (canPoolMemberWeight(pool, r) && userLow) {
      const cap = memberWeightCapHtml({user: userLow, name: r.name, weight: w}, {
        editW: PMW_EDIT, can: true, busy, dataAttr: "data-pmw", winAttr: "data-pmwin", compact: true, pid: pool.id,
      });
      const rmBtn = !pool.owner && r.admin
        ? `<button type="button" class="btn mini-btn" data-pmw="pwrmadm" data-v="${esc(userLow)}" data-pid="${esc(pool.id)}"${busy ? " disabled" : ""} ${tip(t("admin.pool_w_rm_adm_fair_tip"))}>${esc(t("admin.pool_w_rm_adm"))}</button>` : "";
      pwCellHtml = rmBtn ? `<span class="pmw-cell">${cap}${rmBtn}</span>` : cap;
    }
    const bar = isPri
      ? `<span class="sm sch-pri-note">${esc(t("member.pool_pri_row_bar"))}</span>`
      : isExempt
      ? `<span class="sm mut" ${tip(t("member.pool_exempt_tip"))}>${esc(t("member.pool_exempt_row_bar"))}</span>`
      : shareMeta.pendingLike
      ? `<span class="sm mut">${esc(t(`member.sh_share_${shareMeta.state}_bar`))}</span>`
      : r.puse == null ? "—" : r.deserved_pct == null ? esc(t("member.sh_no_comp"))
      : r.cuse_sum < CUSE_MIN_BASE ? esc(t("member.sh_comp_just_started"))
      : personShareBar(r.name, r.puse, r.cuse_sum, r.used_pct, r.deserved_pct, t("member.sh_pw_short", {w: wtxt(w)}));
    const totals = r.gpu_h == null || r.cpu_h == null ? "—"
      : `<span class="proj-tot num">${esc(t("member.sh_tot_gpu_cpu", {gpu: fmtUsageHrs(r.gpu_h), cpu: fmtUsageHrs(r.cpu_h)}))}</span>`;
    const projects = admin ? sortProjects(Object.entries(r.projects || {})) : [];
    const gk = projects.length ? pool.id + ":" + (r.user || userLow) : "", open = isGrpOpen(gk, projects);
    const togBtn = gk ? schedGroupButton(gk, open, projects.length) : "";
    const children = open ? projects.map(childRow).join("") : "";
    const localUse = shareMeta.state === "active" && typeof r.local_puse === "number" && Number.isFinite(r.local_puse) ? Math.max(0, r.local_puse) : null;
    return schedPersonRow({gk, open, togBtn, whoName: r.name, pw: w, use: isPri || isExempt || shareMeta.pendingLike ? null : r.puse, localUse, rk: isPri || isExempt ? null : r.crank,
      fairRankTot: pool.crank_n, hlH: pool.hl_h ?? 24, flagBadges: r.self ? `<span class="badge b-ok">${esc(t("member.sh_you"))}</span>` : "", bar,
      nowTxt: schedNowText(r.gpus, r.queued, 0, r.running), waitSeconds: r.avg_wait_s, waitTipAttr: tip(t("member.sh_avg_wait_scope_tip", {scope})),
      grpTotHtml: totals, edit, pwCellHtml, adminPriority: isPri, fairExempt: isExempt}) + children;
  }).join("") || `<tr><td class="mut" colspan="${edit ? 7 : 6}">${esc(t("member.sh_no_members"))}</td></tr>`;
  const summary = host ? hostWeightSummary(pool) + " · " + t("member.sh_comp_host_only") : [pool.label, shareMeta.summary].filter(Boolean).join(" · ");
  const wTip = canEditMemW
    ? t(hasProj ? "admin.pool_w_col_tip_edit_proj" : "admin.pool_w_col_tip_edit", {scope})
    : t("member.sh_col_w_tip_member", {scope});
  return schedTable(body, {member: true, scope, showGrouped: hasProj, edit, showMsg: admin, wTip, flagSummary: esc(summary), topNoteHtml: shareMeta.noteHtml});
}

function schedGroupButton(gk, open, count) {
  return `<button type="button" class="sch-tog sm num" data-sch-grp="${esc(gk)}" aria-expanded="${open}" aria-label="${esc(t(open ? "member.sh_grp_collapse_aria" : "member.sh_grp_expand_aria", {n: count}))}">${esc(t("member.sh_grp_count", {n: count}))}<span class="sch-tog-ic" aria-hidden="true">▾</span></button>`;
}

// 算力池页全量调度卡（列全站可见项目、按人分组与改他人权重；#1120 管理员视角有归属人员时一律按人分组默认折叠子项目，与活跃人数解耦）；总览本人项目调度已并入 home.js 的 projectsSchedCard（#789）
function schedCard(pool = null) {
  if (pool) return memberSchedCard(pool);
  const S = D.sched;
  const ps = S?.projects || [];
  if (!ps.length) return "";
  const {groups, grouped, gUse, flagSummary} = schedRuleMeta(ps);
  const adminView = poolViewAdmin();
  const hasNamedPerson = groups.some(g => pkOf(g[0]) != null || !!g[0].person);
  const showGrouped = grouped || (adminView && hasNamedPerson);
  const edit = ps.some(p => canWrite(p.id));
  const grpKey = g => String(pkOf(g[0]) ?? `__none__:${who(g[0])}`);
  const projTotOf = p => p.totals || D.projects.find(x => x.id === p.id)?.totals || null;
  const row = (p, child = false) => {
    const now = schedNowText(p.cards, p.queued, p.waiting);
    const rawName = pname(p.id), titleTxt = esc(rawName);
    const tot = projTotOf(p);
    const totHtml = tot ? projTotalsHtml(tot, {sep: " / ", cls: "proj-tot num", empty: "—"}) : `<span class="mut">—</span>`;
    const nameHtml = visibleProject(p.id)
      ? `<a class="sch-proj-nm ell" href="#/p/${encodeURIComponent(p.id)}" ${tip(rawName)}>${titleTxt}</a>`
      : `<span class="sch-proj-nm ell" ${tip(rawName)}>${titleTxt}</span>`;
    return `<tr${child ? ' class="sch-child"' : ""}><td><div class="sch-proj-cell"><span class="dot" style="background:${color(p.id)}"></span>${nameHtml}${p.focus ? `<span class="badge b-ok" ${tip(flagTip("focus", p))}>${esc(t("member.sh_ovr_focus"))}${p.focus.hosts ? esc(t("member.sh_partial_hosts")) : ""}</span>` : ""}${p.paused ? `<span class="badge b-mute" ${tip(flagTip("paused", p))}>${esc(t("member.sh_paused_badge"))}${p.paused.hosts ? esc(t("member.sh_partial_hosts")) : ""}</span>` : ""}</div></td>
      <td class="nw" data-label="${esc(t("member.sh_col_weight"))}">${schedW(p, {compact: true})}</td><td>${shareBar(p)}</td><td class="sm sch-now" data-label="${esc(t("member.sh_col_now"))}">${now || `<span class="mut">—</span>`}</td>
      <td class="sm nw" data-label="${esc(t("member.sh_col_avg_wait"))}" ${p.wait_n ? tip(t("member.sh_wait_avg_tip", {n: p.wait_n})) : ""}>${p.wait_avg == null ? `<span class="mut">—</span>` : dur(p.wait_avg * 60)}</td>
      <td class="r sm nw" data-label="${esc(t("member.sh_col_tot_usage"))}">${totHtml}</td>
      ${edit ? `<td class="r sch-act">${canWrite(p.id) ? `<span class="sch-act-in">${schedBtns(p)}</span>` : ""}</td>` : ""}</tr>`;
  };
  const isGrpOpen = (g, gk) => SCH_EXP.has(gk) || g.some(p => (POP && ["sf", "su", "sp", "sr", "sw"].includes(POP.k) && POP.id === p.id) || WED?.pid === p.id);
  const {ranks: fairRanks, total: fairRankTot} = schedFairRanks();
  const hlH = S.hl_h ?? 24;
  const head = g => {
    const gk = grpKey(g), open = isGrpOpen(g, gk);
    const foPs = g.filter(p => p.focus), paPs = g.filter(p => p.paused);
    const foTip = foPs.length === 1 ? flagTip("focus", foPs[0]) : foPs.map(p => `${pname(p.id)}${t("member.sh_colon")}${flagTip("focus", p)}`).join(t("member.sh_sep_semi"));
    const paTip = paPs.length === 1 ? flagTip("paused", paPs[0]) : paPs.map(p => `${pname(p.id)}${t("member.sh_colon")}${flagTip("paused", p)}`).join(t("member.sh_sep_semi"));
    const flagBadges = (foPs.length ? `<span class="badge b-ok" ${tip(foTip)}>${esc(t("member.sh_ovr_focus"))}${foPs.length > 1 ? ` ×${foPs.length}` : ""}</span>` : "")
      + (paPs.length ? `<span class="badge b-warn" ${tip(paTip)}>${esc(t("member.sh_ovr_pause"))}${paPs.length > 1 ? ` ×${paPs.length}` : ""}</span>` : "");
    const totCards = g.reduce((a, p) => a + (Number(p.cards) || 0), 0);
    const totQueued = g.reduce((a, p) => a + (Number(p.queued) || 0), 0);
    const totWait = g.reduce((a, p) => a + (Number(p.waiting) || 0), 0);
    const nowTxt = schedNowText(totCards, totQueued, totWait);
    let waitSum = 0, waitN = 0;
    for (const p of g) {
      const wn = Number(p.wait_n), wa = Number(p.wait_avg);
      if (Number.isFinite(wn) && wn > 0 && p.wait_avg != null && Number.isFinite(wa)) {
        waitSum += wa * wn;
        waitN += wn;
      }
    }
    const grpWaitAvg = waitN > 0 ? waitSum / waitN : null;
    const waitTipAttr = waitN ? tip(t("member.sh_wait_avg_grp_tip", {n: waitN})) : "";
    const togBtn = schedGroupButton(gk, open, g.length);
    const grpTot = sumProjectTotals(g.map(projTotOf));
    const grpTotHtml = grpTot ? projTotalsHtml(grpTot, {sep: " / ", cls: "proj-tot num", empty: "—"}) : `<span class="mut">—</span>`;
    return schedPersonRow({whoName: who(g[0]), pw: pwOf(g[0]), use: gUse(g), rk: fairRanks.get(pkOf(g[0])),
      fairRankTot, hlH, gk, open, flagBadges, togBtn, bar: personBar(g), nowTxt, waitTipAttr,
      waitSeconds: grpWaitAvg == null ? null : grpWaitAvg * 60, grpTotHtml, edit});
  };
  const body = showGrouped ? groups.map(g => head(g) + (isGrpOpen(g, grpKey(g)) ? g.map(p => row(p, true)).join("") : "")).join("") : ps.map(p => row(p, false)).join("");
  return schedTable(body, {showGrouped, edit, flagSummary, strip: showGrouped ? "" : myPersonShareStrip(ps)});
}

function schedTable(body, {member = false, scope = t("member.sh_scope_pool"), showGrouped = true, edit = false, showMsg = false, wTip = "", flagSummary = "", strip = "", topNoteHtml = ""}) {
  const colgroup = `<colgroup><col class="sch-c-who"><col class="sch-c-w"><col class="sch-c-bar"><col class="sch-c-now"><col class="sch-c-wait"><col class="sch-c-tot">${edit ? '<col class="sch-c-act">' : ""}</colgroup>`;
  const whoHd = esc(t(member && !showGrouped ? "member.sh_col_member" : (!member && !showGrouped) ? "member.sh_col_proj" : "member.sh_col_member_proj"));
  const wHdTip = wTip || (member ? t("member.sh_col_w_tip_member", {scope}) : t(showGrouped ? "member.sh_col_w_tip_grp" : "member.sh_col_w_tip_proj"));
  return `<div class="card"><div class="chd wrap"><b>${esc(t("member.sh_schtbl_title"))}</b>${helpTip("sched")}${flagSummary ? `<span class="sm mut">${flagSummary}</span>` : ""}</div>
    ${topNoteHtml}
    ${(!member || showMsg) && SMSG ? `<div class="rn-state">${esc(SMSG)}</div>` : ""}
    ${strip}
    <div class="scroll sch-scroll"><table class="schtbl">${colgroup}<tr class="m-hd"><th>${whoHd}</th><th ${tip(wHdTip)}>${esc(t("member.sh_col_weight"))}</th><th ${tip(member ? t("member.sh_col_bar_tip_member", {scope}) : t("member.sh_col_bar_tip_grp"))}>${esc(t("member.sh_col_used_deserved"))}</th><th>${esc(t("member.sh_col_now"))}</th><th>${esc(t("member.sh_col_avg_wait"))}</th><th class="r" ${tip(member ? t("member.sh_col_tot_tip_member", {scope}) : t("member.sh_col_tot_tip_proj"))}>${esc(member ? t("member.sh_col_tot_scope", {scope}) : t("member.sh_col_tot_usage"))}</th>${edit ? `<th class="r">${esc(t("member.sh_col_action"))}</th>` : ""}</tr>
    ${body}</table></div></div>`;
}
// 调度的写回（POST /sched/<what>）：回执写进 SMSG（smsg），1 分钟后收起
let SMT = 0;
const smsg = m => { SMSG = m; clearTimeout(SMT); SMT = setTimeout(() => { SMSG = null; render(false); }, 60000); };
async function schedPost(what, body, quiet = false) {
  const r = await postJSON(`sched/${what}`, body);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
  if (!quiet) smsg(j.msg);
  return j;
}
function schedWeightSet(pid, to) {
  const p = D.sched?.projects.find(x => x.id === pid);
  if (!p) return;
  const norm = +(Number(to).toFixed(3));
  if (!Number.isFinite(norm) || norm <= 0 || norm > 1000) return;
  const prev = swCur(p);
  if (prev?.timer) clearTimeout(prev.timer);
  const seq = (prev?.seq || 0) + 1;
  const base = prev ? prev.base : p.w;
  const e = {w: norm, base, timer: 0, seq, post: !!prev?.post, t: Date.now()};
  SWB.set(pid, e);
  render(false);
  e.timer = setTimeout(() => schedWeightFlush(pid, seq), W_DEBOUNCE_MS);
}
async function schedWeightFlush(pid, seq) {
  const e = SWB.get(pid);
  if (!e || e.seq !== seq) return;
  e.timer = 0; e.post = true;
  const to = e.w;
  try {
    const j = await schedPost("weight", {project: pid, weight: to}, true);
    const cur = SWB.get(pid);
    if (cur && cur.seq === seq) {
      cur.post = false; cur.base = to; cur.t = Date.now();
      smsg(j.msg);
      render(false);
    } else if (cur) {
      // 期间用户又调了新值：不覆盖新值与提示，只刷新回滚基准
      cur.base = to;
    }
  } catch (err) {
    const cur = SWB.get(pid);
    if (cur && cur.seq === seq) {
      smsg(t("member.sh_weight_save_err", {err: err.message || err}));
      const p = D.sched?.projects.find(x => x.id === pid);
      if (cur.base != null && (!p || Math.abs(p.w - cur.base) >= 1e-9)) {
        SWB.set(pid, {w: cur.base, base: cur.base, timer: 0, seq, post: false, t: Date.now()});
      } else {
        SWB.delete(pid);
      }
      render(false);
    }
  } finally {
    if (typeof uiReloadSchedule === "function" && UI_PENDING) uiReloadSchedule();
  }
}
function schedWCancel() {
  if (!WED) return;
  WED = null;
  render(false);
}
function schedWCommit(pid, raw) {
  if (!WED || WED.pid !== pid) return;
  WED = null;
  const s = String(raw ?? "").trim().replace(/^[×xX]\s*/, "");
  if (!s) return render(false);
  const v = Number(s);
  if (!Number.isFinite(v) || v <= 0 || v > 1000) {
    smsg(t("member.sh_weight_range_err"));
    return render(false);
  }
  const p = D.sched?.projects.find(x => x.id === pid), norm = +(v.toFixed(3));
  if (p && Math.abs(norm - swVal(p)) < 1e-9) return render(false);
  schedWeightSet(pid, norm);
}
async function schedAct(act, pid) {
  if (!canWrite(pid)) return;
  const P = POP;
  if (act === "we") {
    if (!canWeight()) return;
    const p = D.sched?.projects.find(x => x.id === pid);
    if (!p) return;
    WED = {pid, val: wtxt(swVal(p))};
    render(false);
    const inp = document.querySelector?.(`input[data-win="${typeof CSS !== "undefined" && CSS.escape ? CSS.escape(pid) : pid}"]`);
    if (inp) { inp.focus?.(); inp.select?.(); }
    return;
  }
  if (act === "wd" || act === "wu") {
    if (!canWeight()) return;
    WED = null;
    const p = D.sched?.projects.find(x => x.id === pid), to = p && wStep(swVal(p), act === "wd" ? -1 : 1);
    if (to == null) return;
    return schedWeightSet(pid, to);
  }
  if (act === "wpop") {
    if (!canWeight()) return;
    WED = null;
    popToggle("sw", pid);
    return render(false);
  }
  if (act === "f") popToggle("sf", pid, whenInit(null, {compact: true}));
  else if (act === "uf") popToggle("su", pid);
  else if (act === "p") popToggle("sp", pid, whenInit(null, {compact: true}));
  else if (act === "ur") popToggle("sr", pid);
  else {
    if (act === "fgo" && whenStop("schu", P.until, P.wnow)) return;
    if (act === "pgo" && whenStop("schp", P.until, P.wnow)) return;
    const body = act === "fgo" || act === "pgo" ? {project: pid, until: whenT(P.until)} : {project: pid};
    P.busy = true; P.err = null; render(false);
    try {
      await schedPost({fgo: "focus", ufgo: "unfocus", pgo: "pause", urgo: "resume"}[act], body);
      POP = null; whenBlur();
      return collectNow(false);                      // 后端 _sched 已 wake_dirty() 唤醒采集，复用本轮不逼出第二轮（#554）
    } catch (e) { if (POP) { POP.busy = false; POP.err = e.message || String(e); } }
  }
  render(false);
}

// 记录（overview.records，经 /records.json 取）：每种事件的中文名、色调与分类见 overview.py 的 EVENT_KINDS，随快照带来
const evk = k => eventKindMeta(k);
const RECS = {};                   // 记录片段：查询串 → {rows, more, gen, busy, err}；全局页采集了新的一轮才重取
const recQ = (f, n) => new URLSearchParams({...f, limit: n}).toString();
function recs(q) {
  if (!LIVE) return {rows: [], off: true};
  const c = RECS[q];
  if (!c || (c.gen !== D.generated && !c.busy)) loadRecs(q);
  return c || {rows: null};
}
async function loadRecs(q) {
  RECS[q] = {...(RECS[q] || {}), busy: true};
  let unchanged = false;
  try {
    const res = await etagFetch("records.json?" + q, "recs:" + q, {retry: true});
    if (res.notModified) {
      unchanged = true;
      RECS[q] = {...(RECS[q] || {}), gen: D.generated, busy: false, err: null};
    } else {
      RECS[q] = {...res.body, gen: D.generated};
    }
  } catch (e) { RECS[q] = {rows: RECS[q].rows || [], err: t("member.sh_rec_load_err", {err: e.message || e}), gen: D.generated}; }
  if (!unchanged) render(false);
}
// 一段记录（总览的记录卡、主机页、服务器与人员的抽屉、我的账号最近推送）：最近 n 条，末尾链到记录页的同一筛选
function recSlice(f, n, empty = t("member.sh_rec_empty"), o = {}) {
  const c = recs(recQ(f, n)), qs = new URLSearchParams(f).toString();
  const href = o.moreHref || `#/log${qs ? "?" + qs : ""}`, moreLabel = o.moreLabel || t("member.sh_rec_all");
  if (c.off) return `<div class="empty">${esc(t("member.sh_rec_offline"))}</div>`;
  if (!c.rows) return `<div class="empty">${esc(t("member.sh_rec_loading"))}</div>`;
  return (c.rows.length ? recList(c.rows, {showHost: !f.host && !o.hideHost, hideTo: !!o.hideTo}) : `<div class="empty">${esc(empty)}</div>`)
    + (o.hideMore
      ? (c.err ? `<div class="sm rn-err" style="margin-top:6px">${esc(c.err)}</div>` : "")
      : `<div class="sm" style="margin-top:6px"><a href="${esc(href)}">${esc(moreLabel)}</a>${c.err ? ` <span class="rn-err">${esc(c.err)}</span>` : ""}</div>`);
}
// 折叠态仅读已有缓存不发请求（#519），展开后由 recSlice 按需拉取
const recNote = (f, n) => { const r = RECS[recQ(f, n)]?.rows; return r?.length ? tsHM(r[0].t) : r ? t("member.sh_none_short") : ""; };
// 一串记录（记录页、总览的记录卡、主机页、抽屉里的片段同用）。合成事：一次平台操作（开始到完成或停下；平台操作一次只做一个）
// 连同期间与结束后 5 分钟里这几台的连接、平台类记录合成一条；挨着的同一类、同一台的合成一条（×N）。点 ×N 展开
const RCAT = {link: "wifi", op: "cloud", config: "gear", lease: "hourglass", keepalive: "shield", disk: "db", sched: "zap", queue: "list", notify: "bell", board: "dash", report: "flag"};
const REXP = new Set();            // 展开着的合并记录（按其中最新一条的 rowKey）
// hostsOf / recGroup / _recIdx / recName / recText / recDest / splitNotifyDetail 已上收至 overview_js/core.js 作为总览片段与 Vue 记录页唯一实现
// 点一行去哪：已经在那儿了就不链（recDest 是不看当前地址的去处）
const recTarget = e => { const h = recDest(e); return h && h !== location.hash ? h : null; };
const recNav = h => !h ? "" : `${parseDrw(h) ? "data-drw" : "data-go"}="${esc(h)}" tabindex="0" role="link"`;
function reportTriagePop(e) {
  if (!LIVE || !ME?.admin || !e.report_id) return "";
  const rid = e.report_id, open = popIs("rtriage", rid), d = open ? POP.draft : {};
  const btn = `<button type="button" class="btn mini-btn" data-rtriage="open" data-rid="${esc(rid)}">${esc(t(e.triage ? "admin.sched_rt_edit" : "admin.sched_rt_open"))}</button>`;
  const stBtns = reportTriageEntries().map(([k, lab]) => {
    const on = d.status === k;
    return `<button type="button" class="wq${on ? " on" : ""}" role="radio" aria-checked="${on}" data-rtst="${esc(k)}">${esc(lab)}</button>`;
  }).join("");
  const body = open ? `<div class="rt-form"><b>${esc(t("admin.sched_rt_title", {rid}))}</b>
    <div class="rt-fld"><span class="rt-lbl">${esc(t("member.page_jdet_th_st"))}</span><div class="wqs rt-opts" role="radiogroup" aria-label="${esc(t("admin.sched_rt_status_aria"))}">${stBtns}</div></div>
    <span class="sm mut">${esc(t("admin.sched_rt_auto_note", {fixed: reportTriageLabel("fixed"), deployed: reportTriageLabel("deployed")}))}</span>
    <label>${esc(t("admin.sched_rt_issue_lbl"))}<input type="number" min="1" step="1" inputmode="numeric" data-pop-field="issue" placeholder="${esc(t("admin.sched_rt_issue_ph"))}" value="${esc(d.issue ?? "")}"></label>
    <label>${esc(t("admin.sched_rt_note_lbl"))}<input type="text" maxlength="200" data-pop-field="note" placeholder="${esc(t("admin.sched_rt_note_ph"))}" value="${esc(d.note ?? "")}"></label>
    ${POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}</div>` : "";
  const go = open ? `<button class="btn pri" data-rtriage="save" data-rid="${esc(rid)}" ${POP.busy ? "disabled" : ""}>${esc(t(POP.busy ? "common.saving" : "common.save"))}</button>` : "";
  return popConfirm(btn, open, body, go, true);
}
function _findReportRow(rid) {
  const fromLog = typeof LOG !== "undefined" && LOG?.rows?.find(x => x.kind === "report" && x.report_id === rid);
  if (fromLog) return fromLog;
  for (const c of Object.values(RECS)) {
    const hit = c?.rows?.find(x => x.kind === "report" && x.report_id === rid);
    if (hit) return hit;
  }
  return null;
}
function _patchReportTriage(rid, tr) {
  if (typeof LOG !== "undefined" && LOG?.rows) for (const x of LOG.rows) if (x.kind === "report" && x.report_id === rid) x.triage = tr;
  for (const c of Object.values(RECS)) if (c?.rows) for (const x of c.rows) if (x.kind === "report" && x.report_id === rid) x.triage = tr;
}
async function reportTriageAct(act, rid) {
  if (!LIVE || !ME?.admin || !rid) return;
  if (act === "open") {
    const cur = _findReportRow(rid)?.triage;
    popToggle("rtriage", rid, {draft: {status: cur?.status || "accepted", issue: cur?.issue != null ? String(cur.issue) : "", note: cur?.note || ""}});
    return render(false);
  }
  if (act !== "save" || !popIs("rtriage", rid) || POP.busy) return;
  const ref = POP, d = ref.draft || {}, rawIssue = String(d.issue ?? "").trim();
  let issue = null;
  if (rawIssue) {
    if (!/^[1-9]\d*$/.test(rawIssue) || +rawIssue > 1e7) { ref.err = t("admin.sched_rt_err_issue"); return render(false); }
    issue = Number(rawIssue);
  }
  const note = String(d.note ?? "").trim();
  if (note.length > 200) { ref.err = t("admin.sched_rt_err_note"); return render(false); }
  ref.busy = true; ref.err = null; render(false);
  try {
    const r = await postJSON("api/report/triage", {report_id: rid, status: d.status || "accepted", issue, note}, {json: true});
    if (!r.ok) throw new Error(r.body?.error || "HTTP " + r.status);
    if (r.body?.triage) _patchReportTriage(rid, r.body.triage);
    if (r.body?.reports_summary && typeof r.body.reports_summary === "object") D.reports_summary = r.body.reports_summary;
    const curR = route();
    if (curR?.kind === "log" && logPending(curR.f) && typeof LOG !== "undefined" && LOG?.rows) {
      LOG.rows = LOG.rows.filter(x => !(x.kind === "report" && x.report_id === rid));
    }
    if (POP === ref) POP = null;
  } catch (e) {
    if (POP === ref) { ref.busy = false; ref.err = e.message || String(e); }
  }
  render(false);
}
function notifyDetailHtml(bodyDet, key) {
  const sd = splitNotifyDetail(bodyDet);
  if (!sd.full) return "";
  if (!sd.collapsible) return `<div class="rr-d">${esc(sd.full)}</div>`;
  const open = REXP.has(key);
  return `<div class="rr-d${open ? "" : " rr-d-clip"}">${esc(open ? sd.full : sd.preview)}</div>`
    + `<button type="button" class="rr-n rr-d-btn${open ? " on" : ""}" data-rexp="${esc(key)}" aria-expanded="${open}">${esc(t(open ? "common.notify_det_collapse" : "common.notify_det_expand"))}${icon("chev")}</button>`;
}
function recList(rows, o = {}) {
  const tm = sec => o.day ? tsHM(sec) : ts(sec);
  const chips = e => o.showHost ? hostsOf(e).map(id => `<button class="rchip" data-rf="${esc(id)}" ${tip(t("member.sh_rec_host_tip", {name: recName(id, e), id}))}>${esc(recName(id, e))}</button>`).join("") : "";
  const proj = e => e.project ? projCell({...e, link: visibleProject(e.project) ? e.project : null}) : "";
  const kids = rs => rs.map(e => { const [k, c] = evk(e.kind);
    return `<span class="nw">${tm(e.t)}</span><span class="k" style="color:var(--${c === "mute" ? "muted" : c})">${e.msg.startsWith(k) ? "" : esc(k)}</span><span>${esc(e.msg)}${e.detail ? `<span class="mut"> · ${esc(e.detail)}</span>` : ""}</span>`; }).join("");
  const row = r => {
    const open = r.kids && REXP.has(r.key), go = recNav(r.target);
    return `<div class="rr ${r.tone}${r.tone === "mute" ? " dim" : ""}${r.cls ? " " + r.cls : ""}" data-mk="r:${esc(r.key)}" ${go}><span class="rr-tm">${r.time}</span><span class="rr-ic">${icon(RCAT[r.cat] || "list")}</span>
      <div class="rr-b"><div class="rr-m">${r.label ? `<span class="rr-k">${esc(r.label)}</span>` : ""}${r.chips}<span class="rr-x">${r.text}</span>${r.badge || ""}${r.kids
        ? `<button class="rr-n${open ? " on" : ""}" data-rexp="${esc(r.key)}" aria-expanded="${open}">${r.more}${icon("chev")}</button>` : ""}</div>
      ${r.extra || ""}${r.detailHtml !== undefined ? r.detailHtml : (r.detail ? `<div class="rr-d">${esc(r.detail)}</div>` : "")}${open ? `<div class="rr-kids">${r.kids}</div>` : ""}</div>${go ? icon("chevr") : ""}</div>`;
  };
  return `<div class="rl${o.day ? "" : " long"}">` + recGroup(rows).map(it => {
    if (it.op) {
      const {start, end, rows: rs} = it.op, rawName = start.msg.replace(/^开始/, "").split("：")[0], name = fleetOpLabelByName(start.op || rawName, fops().names), [lab, tone] = end ? evk(end.kind) : [t("member.sh_rec_in_prog"), "warn"];
      const tail = end ? end.msg.slice(end.msg.indexOf(rawName) + rawName.length).replace(/^（[^）]*）/, "").replace(/^完成：?/, "") : "";
      return row({tone, cat: "op", label: name, chips: chips(start), text: "", badge: `<span class="badge b-${tone}">${esc(lab)}</span>`, detail: tail,
                  time: tm(start.t), key: rowKey(end || start), target: recTarget(start), more: t("member.sh_rec_items_n", {n: rs.length}), kids: kids([...rs].reverse())});
    }
    const e = it.rows[0], [lab, tone, cat] = evk(e.kind), text = recText(e), n = it.rows.length;
    if (e.kind === "notify" || e.kind === "session_notify") {
      const [nLab, nTone] = notifyResultMeta(e), catId = notifyCategoryOf(e);
      const sev = e.severity || "";
      const sevBadge = sev === "urgent"
        ? `<span class="badge b-bad tag-sm">${esc(t("common.notify_sev_urgent"))}</span>`
        : sev === "info"
          ? `<span class="badge b-mute tag-sm">${esc(t("common.notify_sev_info"))}</span>`
          : "";
      const catBadge = pushCatBadge(catId);
      const chBadge = e.channel ? `<span class="badge b-mute">${esc(NOTIFY_CHAN_LABEL[e.channel] || e.channel)}</span>` : "";
      const cnt = Number(e.count || 1);
      const cntBadge = Number.isFinite(cnt) && cnt > 1
        ? `<span class="rr-n rr-cnt">${esc(t("common.notify_merged_n", {n: cnt}))}</span>` : "";
      const toChip = !o.hideTo && ME?.admin && e.to
        ? `<button class="rchip" data-rto="${esc(e.to)}" ${tip(t("member.sh_rec_to_tip", {to: e.to}))}>→ ${esc(e.to)}</button>` : "";
      const rawDet = String(e.detail || "").trim();
      const titleTxt = e.title && e.title !== "labmon" ? String(e.title).trim() : "";
      const firstLine = rawDet ? rawDet.split("\n")[0] : "";
      const restLines = rawDet.includes("\n") ? rawDet.split("\n").slice(1).join("\n").trim() : "";
      const isEn = langResolved() === "en";
      const headTxt = isEn ? notifySummaryText(e) : (titleTxt || firstLine || notifySummaryText(e) || text);
      const bodyDet = isEn
        ? (titleTxt && rawDet && titleTxt !== rawDet ? `${titleTxt} — ${rawDet}` : (titleTxt || rawDet))
        : (titleTxt ? rawDet : restLines);
      const why = notifyReasonText(e);
      const nExtra = why ? `<div class="rr-nwhy ${nTone}">${esc(why)}</div>` : "";
      const nKey = rowKey(e);
      const cls = sev === "info" && nTone === "ok" ? "rr-info" : "";
      return row({tone: nTone, cls, cat: "notify", label: nLab, chips: toChip,
                  text: proj(e) + (e.project ? " " : "") + esc(headTxt),
                  badge: `${sevBadge}${catBadge}${chBadge}${cntBadge}`, extra: nExtra, detailHtml: notifyDetailHtml(bodyDet, nKey),
                  time: tm(e.t), key: nKey, target: recTarget(e)});
    }
    const isRep = e.kind === "report";
    if (e.kind === "project_maintenance") {
      const mMeta = maintenanceEventMeta(e);
      return row({tone: mMeta.tone, cat, label: mMeta.title, chips: chips(e),
                  text: proj(e) + (e.project ? " " : "") + esc(maintenanceEventText(e)),
                  badge: `<span class="badge b-${mMeta.tone} tag-sm">${esc(mMeta.label)}</span>`,
                  detail: maintenanceEventDetail(e), time: tm(e.t), key: e.operation_id || rowKey(e), target: recTarget(e)});
    }
    const repBadge = isRep ? `${reportKindBadge(e.report_kind)}${reportTriagePop(e)}` : "";
    const repExtra = isRep ? `<div class="rr-tr">${reportTriageHtml(e.triage, {showPending: true})}</div>` : "";
    return row({tone, cat, cls: isRep ? "rr-report" : "", label: text.startsWith(lab) ? "" : lab, chips: chips(e), text: proj(e) + (e.project ? " " : "") + esc(text), badge: repBadge, extra: repExtra,
                detail: [e.occurred != null ? t("member.sh_rec_occurred", {ts: ts(e.occurred)}) : "", e.detail].filter(Boolean).join("\n"),
                time: tm(e.t), key: rowKey(e), target: recTarget(e),
                ...(n > 1 ? {more: t("member.sh_rec_repeat", {n, ts: tm(it.rows.at(-1).t)}), kids: kids(it.rows)} : {})});
  }).join("") + `</div>`;
}

/* ---------- 平台续租：预备 → 跑完这格 → 续租（与组内服务器同一条操作：fopAct("renewone")，进度用组内的） ---------- */
let RERR = {};                     // 按主机的上次预备、取消预备出错
const RICON = {wait: "○", run: "…", ok: "✓", err: "✕"};
// 运行中任务的一行：进度、已跑多久、预计结束（项目看板按日志算的）
// 整台主机的操作（预备续租、续租、跑完就还、现在停）：这台上有几个项目在跑或在等时，写明都受影响
function affects(h) {
  const ps = [...new Set([...(h?.status?.running || []), ...(h?.status?.waiting || [])].map(j => j.project).filter(Boolean))];
  return ps.length > 1 ? `<div class="pop-w">${esc(t("member.sh_rn_affects", {list: ps.map(p => projName(p, {plain: true}).trim()).join(t("member.sh_sep_comma"))}))}</div>` : "";
}
function jobLine(j) {
  const p = j.prog?.progress, t0 = j.t0, eta = j.prog?.eta_ts, g = jobRunGuardBadge(j);
  return `${projName(j.project)}<b>${esc(j.name)}</b>${p ? ` ${p[0]}/${p[1]}` : ""}${t0 ? esc(t("member.sh_rn_job_ran", {dur: dur(D.generated - t0)})) : ""}${eta ? esc(t("member.sh_rn_job_eta", {ts: tsHM(eta)})) : ""}${g ? ` ${g}` : ""}`;
}
// 缺本地文件又补不了的等待项（worker 等待项的 miss）：提醒、概况条与本地依赖表都按它认

// 本地依赖续租、换容器后怎么补（worker 的 local.jobs 的 how：copy 从共享盘主副本拷 / redo 命令自己重算 / mixed 两种都有 / null 补不了）
// 拷贝按共享盘约 100 MB/s 估时
const healText = rs => { const how = new Set(rs.map(r => r.heal ? r.how || "redo" : "fail")), b = rs.reduce((s, r) => s + (r.how === "copy" ? r.bytes : 0), 0);
  return how.size > 1 || how.has("mixed") ? t("member.sh_heal_mixed") : how.has("copy") ? t("member.sh_heal_copy", {dur: dur(b / 1e8)}) : how.has("redo") ? t("member.sh_heal_redo") : t("member.sh_heal_fail"); };
// 续租会重启容器、清空本地盘：worker 扫出的待跑任务依赖的本地文件（会失败的 / 有主副本拷回的 / 命令能自己补的）
function lossNote(h, {hold = true} = {}) {
  const rows = h.status?.local?.jobs || [];
  if (!rows.length) return "";
  const bad = rows.filter(r => !r.heal), cp = rows.filter(r => r.how === "copy"), ok = rows.filter(r => r.heal && r.how !== "copy");
  const nm = rs => rs.slice(0, 3).map(r => `<b>${esc(r.job)}</b>`).join(t("member.sh_sep_comma")) + (rs.length > 3 ? esc(t("member.sh_rn_etc_n", {n: rs.length})) : "");
  const dirs = [...new Set(bad.flatMap(r => r.files.map(f => f.replace(/\/[^/]*$/, ""))))].slice(0, 3).map(esc).join(t("member.sh_sep_comma"));
  return (bad.length ? `<div class="rn-state bad">${t("member.sh_loss_bad_a", {jobs: nm(bad), dirs})}
      ${esc(t(hold ? "member.sh_loss_hold" : "member.sh_loss_nohold"))}${esc(t("member.sh_loss_bad_pre"))}<code>${esc(t("member.sh_loss_bad_cmd"))}</code>${esc(t("member.sh_loss_bad_mid"))}${esc(t("member.sh_loss_bad_needs"))}${esc(t("member.sh_loss_bad_end"))}</div>` : "")
    + (cp.length ? `<div class="rn-state">${t("member.sh_loss_copy", {jobs: nm(cp), heal: esc(healText(cp))})}</div>` : "")
    + (ok.length ? `<div class="rn-state">${t("member.sh_loss_redo", {jobs: nm(ok)})}</div>` : "");
}
// 单台续租唯一操作描述（主机页、hostDrawer 与 srvDrawer 一级按钮 / popMenu 菜单项共用）：
// 统一风险判定（FRISKY/FBUSY）、确认勾选门槛与提交按钮
function goRenewSpec(x, {primary = false} = {}) {
  if (!x || needsKa(x)) return null;
  const risky = FRISKY(x), busy = FBUSY(x), opBusy = !!fops().op?.active;
  const attrs = `data-fop="renewone" data-id="${esc(x.id)}"`;
  const rTip = t("member.sh_renew_tip"), rLbl = t("common.renew");
  const ask = () => renewAsk(x);
  const go = () => `<button class="btn pri${risky ? " dz" : ""}" data-fop="renew1" data-id="${esc(x.id)}" ${risky && !POP?.ack || opBusy ? "disabled" : ""}>${esc(busy ? t("member.sh_rn_interrupt_go") : rLbl)}</button>`;
  return {
    btn: `<button class="btn ${risky ? "danger" : primary ? "pri" : ""}" ${attrs} ${opBusy ? "disabled" : ""} ${tip(rTip)}>${icon("renew")}${esc(rLbl)}</button>`,
    item: {label: rLbl, ico: "renew", danger: risky, disabled: opBusy, attrs, tip: rTip},
    ask,
    go,
    subPop: {open: popIs("renew", x.id), keep: false, body: ask, go},
  };
}
// 续租一台（主机页与组内服务器抽屉共用）：点了先在按钮旁确认，会中断在跑的要勾上。会中断是红框，可以续租了（primary）是主色
function goRenew(x, primary = false) {
  const sp = goRenewSpec(x, {primary});
  return sp ? opPop("renew", x, sp.btn, sp.ask, sp.go) : "";
}
// 续租一台的确认（分层见 riskSay）：自用与升格常驻主机补不了的本地文件也进结论，明细（lossNote）与管整台主机的项目折在「细节」里
function renewAsk(x) {
  const br = rpBorrowed(x), wk = isWorkerSideSrv(x), h = wk ? hostForSrv(x) : null, fatal = (h?.status?.local?.jobs || []).filter(r => !r.heal);
  return `<div class="rk-say"><b>${esc(t("common.renew"))}${myFleetHost(x) ? "" : " " + esc(x.holder)}</b>${esc(t("member.sh_colon"))}${esc(riskSay(x, fatal.length ? [t("member.sh_rn_lose_local", {n: fatal.length})] : []))}</div>`
    + riskNeed(x, t("common.renew"), "data-pack", POP.ack)
    + riskMore(`<div>${esc(t(wk ? "member.sh_rn_more_wk" : "member.sh_rn_more_ka"))}${br ? esc(t("member.sh_rn_keep_borrow")) : ""}${esc(t(wk ? "member.sh_rn_recheck_wk" : "member.sh_rn_recheck_probe"))}</div>`
      + renewWarn(x, {local: false, risk: false}).map(w => `<div class="pop-w">${esc(w)}</div>`).join("") + (h ? affects(h) + lossNote(h, {hold: !br}) : ""));
}
// 自用与升格常驻主机的续租按钮（概况条，#1109 收敛为高频 ≤2 项）：预备续租 ↔ 取消预备原地换 + 续租；续租完保持不放行时只有「恢复放行」。
// 低频豁免开关（本期不续 / 不自动拉起）已剥离为 skipExemptionItems(x)，由 popMenu「更多 ▾」统一收纳。
function renewBtns(h) {
  if (!hostSupports(h, "platform_renew").ok || (h.platform_kind && h.platform_kind !== "scm")) return "";
  if (!canOps()) return opsNote();
  const r = h.renew, id = esc(h.id), dis = fops().op?.active ? "disabled" : "", sx = srvForHost(h);
  if (needsKa(sx)) return "";  // 主机页与主机抽屉统一在续租卡里恢复，避免重复按钮。
  const rb = (act, cls, ic, text, hint = "") => `<button class="btn ${cls}" data-renew="${act}" data-host="${id}" ${act === "release" ? `data-t="${esc(r.t)}"` : ""} ${dis} ${hint ? tip(hint) : ""}>${ic ? icon(ic) : ""}${esc(text)}</button>`;
  const pb = (k, cls, ic, text, hint) => `<button class="btn ${cls}" data-fop="rpop" data-kind="${k}" data-id="${id}" ${dis} ${tip(hint)}>${icon(ic)}${esc(text)}</button>`;
  if (r?.state === "held") return rb("release", "pri", "play", t("member.sh_rn_release"), `${r.why ? r.why + "\n" : ""}${t("member.sh_rn_release_tip")}`);
  const run = (h.status?.running || []).filter(j => !j.hold);     // 暂停占位不等（同 renew.py）
  if (!r) {
    const dh = finiteNum(fops().auto_renew?.drain_h) ?? 2;
    return popConfirm(pb("reserve", "", "hourglass", t("member.sh_rn_reserve"), t("member.sh_rn_reserve_tip")), popIs("reserve", h.id),
      `<b>${esc(t("member.sh_rn_reserve"))}</b>${esc(t(run.length ? "member.sh_rn_reserve_body_busy" : "member.sh_rn_reserve_body_idle", {h: dh}))}`
      + (run.length ? `<ul class="rn-jobs">${run.map(j => `<li>${jobLine(j)}</li>`).join("")}</ul>` : "") + affects(h) + lossNote(h)
      + (h.lw?.risk ? `<div class="pop-w">${esc(lwText(h.lw))}</div>` : ""),
      rb("reserve", "pri", "", t("member.sh_rn_reserve"))) + goRenew(sx);
  }
  const late = h.auto_res && D.generated >= h.auto_res.at;
  const undo = late ? popConfirm(pb("cancel", "undo", "undo", t("member.sh_rn_cancel_res"), t("member.sh_rn_cancel_res_tip")), popIs("cancel", h.id),
      esc(t("member.sh_rn_cancel_late_body", {ts: h.lease_end ? ts(h.lease_end) + " " : ""})), rb("cancel", "pri", "", t("member.sh_rn_cancel_res")))
    : rb("cancel", "undo", "undo", t("member.sh_rn_cancel_res"), t("member.sh_rn_cancel_res_tip2"));
  return undo + goRenew(sx, r.state === "ready");
}
function workerRecovery(x) {
  if (!needsKa(x)) return "";
  const op = fops().op;
  if (op?.active && op.ids?.includes(x.id)) return "";
  const lent = rpBorrowed(x);
  const msg = t(lent ? "member.sh_wk_rec_lent" : "member.sh_wk_rec_own");
  const go = !lent && isManagedScmSrv(x) && canOps()
    ? `<button type="button" class="btn pri" data-fop="ka" data-id="${esc(x.id)}" ${op?.active ? "disabled" : ""} ${tip(t("member.sh_wk_rec_tip"))}>${icon("renew")}${esc(t("member.sh_wk_rec_btn"))}</button>` : "";
  return `<span class="sm">${esc(msg)}</span>${go}`;
}
function renewCard(h) {
  const sx = srvForHost(h), lent = h.borrow && !h.borrow.swap && LIVE && sx;
  if ((!h.platform && !lent && !needsKa(sx)) || !hostSupports(h, "platform_renew").ok || (h.platform_kind && h.platform_kind !== "scm")) return "";
  const P = fPanel(sx || {id: h.id}), recovery = workerRecovery(sx);
  if (!P.h && !recovery) return "";
  const lease = h.lease_end ? t("member.sh_rn_card_lease", {ts: ts(h.lease_end), rem: leaseRem(h.lease_end)}) : t("member.sh_rn_card_unknown");
  const body = (recovery ? `<div class="rn">${recovery}</div>` : "") + P.h;
  return `<div class="card"><div class="chd"><b style="display:inline-flex;align-items:center;gap:6px">${icon("cloud")}${esc(t("member.sh_rn_card_title"))}</b>${helpTip("scm_renew")}<span class="sm mut">${esc(lease)}</span></div>${body}</div>`;
}
async function renewAct(act, id, t) {            // 预备续租、取消预备、恢复放行（续租本身走组内操作）
  delete RERR[id];
  try {
    const r = await postJSON(`renew/${encodeURIComponent(id)}/${act}`, act === "release" ? {t: Number(t)} : {});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    return collectNow(true);
  } catch (e) { RERR[id] = e.message; render(false); }
}
