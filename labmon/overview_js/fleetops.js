/* ---------- 组内服务器的平台操作：与平台核对、开机参数（见 fleetops.py） ---------- */
let OPS = null, OPOLL = null, FERR = null, RCONN_BUSY = false;   // OPS：每 2 秒取的操作进度；RCONN_BUSY：一键无验证码重连进行中
let FSCROLL = null;        // 打开操作面板后，重画完把它滚到眼前（元素 id）
let FFOCUS = null;         // 重画完把光标放进这个元素
let FWIZ = null;           // 换人、换节点、开机向导：{kind: swap | move | open, sid, pool, person, spec, gpus, ack, newp, adv: 展开镜像与参数, pv: 预览, err, busy}
let FPED = null;           // 添加组内人员的独立抽屉草稿
let ADOPT_ST = null;       // 一键登记为组内服务器或纳管为自用主机后的最近回执 {id, kind, msg}
const NAME_RE = /^[0-9A-Za-z_~-]{1,32}$/;      // 与 platform.py 一致
const fopsListSep = () => (langResolved() === "en" ? ", " : "、");
function fleetNoteText(note) {
  if (!note || langResolved() !== "en") return note || "";
  for (const key of ["admin.grab_recover_priority", "admin.fleet_off_absent", "admin.fleet_off_returned", "admin.fleet_off_removed", "admin.fleet_off_conflict"]) {
    const zh = t(key, {}, {lang: "zh-CN"});
    if (zh && note.includes(zh)) return note.split(zh).join(t(key));
  }
  return note;
}
const fopsSemiSep = () => (langResolved() === "en" ? "; " : "；");
const onFleetPage = () => (route().kind === "hosts" && route().tab === "scm") || route().kind === "people";
async function startOp(act, body, pop = false) {          // 直接发起平台操作（无有效会话时后端第一步自动无感登录，不再弹验证码）
  const anchor = POP, wiz = FWIZ;
  OPS = await fleetPost(act, body);
  if (FWIZ === wiz) FWIZ = null;
  if (anchor && POP === anchor) { FFOCUS = anchor.trigger || FFOCUS; popClose(); }
  if (onFleetPage() && !pop) FSCROLL = "fpanel";
  pollOps();
}
async function dismissDone() { if (fops().op?.steps && !fops().op.active) OPS = await fleetPost("dismiss"); }   // 上一次已结束的操作结果先收起
function fops(includeSelf = true) {
  const ops = OPS && (!D.fleet?.ops || OPS.t >= D.fleet.ops.t) ? OPS : D.fleet?.ops || {};
  const me = ME?.fleet_person, people = ops.people || {};
  return includeSelf && me && !people[me] ? {...ops, people: {...people, [me]: {slots: []}}} : ops;
}
async function fleetPost(act, body) {
  const r = await postJSON(`fleet/op/${act}`, body || {});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
  return j;
}
async function pollOps() {
  if (OPOLL) return;
  OPOLL = setInterval(async () => {
    try { const r = await api("fleet/op.json", {cache: "no-store"}); if (r.ok) OPS = await r.json(); } catch (e) {}     // 每 2 秒取一次：连不上就等下一次
    if (!fops().op?.active) { clearInterval(OPOLL); OPOLL = null; if (typeof grabLoad === "function" && ME?.admin && (GRAB_OP_KINDS.has(fops().op?.kind) || DKEY?.startsWith("grab:"))) grabLoad(true); return collectNow(true); }    // 做完了：立即采集，页面换成做完后的样子
    render(false);
  }, 2000);
}
// 向导的预览：要提交的参数、挑出的端口、本地能核对的各项（不连平台；真正开始前后台会连平台再核一次）
let WSEQ = 0;
async function wizPreview() {
  const W = FWIZ;
  if (!W) return;
  const q = new URLSearchParams({kind: W.kind, person: W.person || ""});
  if (W.sid) q.set("sid", W.sid); else q.set("pool", W.pool);
  if (W.spec) q.set("spec", W.spec);
  if (W.kind === "open" && W.gpus != null && String(W.gpus).trim() !== "") q.set("gpus", String(W.gpus).trim());
  const n = ++WSEQ;
  W.busy = true; render(false);
  try {
    const r = await api("fleet/plan.json?" + q, {cache: "no-store"}, {retry: true}), j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (n === WSEQ) { W.pv = j; W.err = null; }
  } catch (e) { if (n === WSEQ) { W.pv = null; W.err = t("admin.scm_preview_failed", {err: e.message || e}); } }
  if (n === WSEQ) W.busy = false;
  render(false);
}
// 操作面板开在哪个抽屉里（换人、开机）：那个抽屉没开着就打开它
function toPanel() {
  const P = fPanel(), h = P.sid && srvById(P.sid) ? DH.srv(P.sid) : !P.sid && P.pool ? DH.new(P.pool) : null, d = route().drw;
  if (h && !(d && DH[d.k](d.id) === h)) nav(h);
}
// 平台操作：确认后直接发起，无有效会话时后端第一步自动无感登录（#917 起全链路无验证码）
const FOP_WIZ_ACTS = new Set(["wiz", "wizcancel", "wizadv", "wiznew", "wizgo"]);
const FOP_PERSON_ACTS = new Set(["pgive", "padd", "pedit", "pdef", "pdel", "dklim", "person-pop-save", "pcancel", "psave"]);
async function fopWizAct(act, body, panel) {
  if (act === "wiz") {                         // 换人/换节点：沿用这台的池；开新的：选了池（关了机的服务器已删掉登记，#632）
    const x = body.ids ? srvById(body.ids[0]) : null, move = body.kind === "move";
    await panel();
    FWIZ = {kind: body.kind, sid: x?.id || null, pool: x?.pool || body.pool,
            person: move ? x?.holder || null : body.name || null,
            spec: null, gpus: body.kind === "open" ? 1 : null, ack: false, newp: "", adv: false};
    wizPreview(); toPanel();          // 从人员抽屉、卡片墙点的：打开那一台（或那个池「开新的」）的抽屉，向导在里面
    return 1;
  }
  if (act === "wizcancel") {
    const wasOpenNew = FWIZ?.kind === "open" && route().drw?.k === "new";
    FWIZ = null;
    if (wasOpenNew) { closeDrw(); return 2; }
    return 1;
  }
  if (act === "wizadv") { FWIZ.adv = !FWIZ.adv; return 1; }
  if (act === "wiznew") {
    const n = FWIZ.newp.trim();
    if (!NAME_RE.test(n)) { FWIZ.err = t("admin.scm_name_rule_err"); render(false); return 2; }
    FWIZ = {...FWIZ, person: n, newp: "", err: null}; wizPreview();
    return 1;
  }
  if (act === "wizgo") {
    const W = FWIZ;
    const gpusVal = W.kind === "open" && W.gpus != null && String(W.gpus).trim() !== "" ? Number(W.gpus) : null;
    await startOp(W.kind, {ids: W.sid ? [W.sid] : [], ...(W.kind === "move" ? {} : {person: W.person}), pool: W.pool,
      ...(W.spec ? {spec: W.spec} : {}), ...(gpusVal != null ? {gpus: gpusVal} : {}), ack: W.ack && W.sid ? [W.sid] : []});
    return 1;
  }
  return 0;
}
async function fopPersonAct(act, body) {
  if (act === "pgive") {
    if (popIs("pgive", body.name) && POP.place !== body.place) popClose();
    popToggle("pgive", body.name, {route: location.hash, place: body.place, trigger: personTrigger(act, body.name, body.place)});
    return 1;
  }
  if (act === "padd") {
    const d = fops().defaults || {};
    FPED = {name: "", image: d.image || "", run_cmd: d.run_cmd || "", note: "", isNew: true};
    nav(DH.person("+"));
    return 1;
  }
  if (act === "pedit" || act === "pdef" || act === "pdel") {
    const n = body?.name || "", p = act === "pdef" ? fops().defaults || {} : fops().people?.[n] || {};
    if (popIs(act, n) && POP.place !== body?.place) popClose();
    popToggle(act, n, {route: location.hash, place: body?.place, trigger: personTrigger(act, n, body?.place),
      draft: {name: n, image: p.image || "", run_cmd: p.run_cmd || "", note: p.note || ""}});
    if (POP && act !== "pdel") FFOCUS = "fpimg";
    return 1;
  }
  if (act === "dklim") {                      // 共享盘提醒线：在这人的抽屉里改，空着就是不设
    const v = (document.getElementById("dklim")?.value || "").trim(), n = route().drw?.id;
    if (v && !(+v > 0)) throw new Error(t("admin.fops_disk_limit_pos_err"));
    await diskSet({name: n, limit: v ? +v : null});
    return 2;
  }
  if (act === "person-pop-save") {
    const pop = POP;
    if (!pop || !["pedit", "pdef", "pdel"].includes(pop.k) || pop.busy) return 2;
    const {name, image, run_cmd, note} = pop.draft;
    const defaults = pop.k === "pdef", remove = pop.k === "pdel";
    document.activeElement?.blur();
    pop.busy = true; pop.err = null; render(false);
    try {
      OPS = await fleetPost(defaults ? "defaults" : "person", defaults ? {image, run_cmd}
        : remove ? {name, remove} : {name, image, run_cmd, note, create: false});
      if (POP === pop) {
        FFOCUS = pop.trigger; popClose();
        if (remove) closeDrw();
      }
    } catch (e) { if (POP === pop) pop.err = e.message || String(e); }
    pop.busy = false;
    return 1;
  }
  if (act === "pcancel") { const nw = FPED?.isNew; FPED = null; if (nw) closeDrw(); return 1; }
  if (act === "psave") {                      // 新的人存好后，抽屉换成这人的
    const nw = FPED.isNew, name = FPED.name.trim(), editing = FPED;
    OPS = await fleetPost("person", {name, image: FPED.image, run_cmd: FPED.run_cmd, note: FPED.note, create: nw});
    if (FPED !== editing) return 2;
    FPED = null;
    if (nw) { nav(DH.person(name)); if (ME?.scopes.includes("admin")) accLoad("users"); }
    return 1;
  }
  return 0;
}
async function fopPlatformFaultSave(body) {
  const pop = POP;
  if (!pop || pop.busy) return;
  pop.busy = true;
  render(false);
  try {
    await fleetPost("platform_fault", {id: pop.id, marked: body.kind === "1"});
    popClose();
    await collectNow(true);
  } catch (e) {
    pop.busy = false;
    pop.err = e.message || String(e);
  }
}
async function fopRemoveStopped(id) {
  const pop = POP;
  if (!pop || pop.k !== "rmstopped" || pop.busy) return;
  pop.busy = true; pop.err = null;
  render(false);
  try {
    OPS = await fleetPost("remove", {id});
    if (POP === pop) popClose();
    if (D.fleet?.servers) D.fleet = {...D.fleet, servers: D.fleet.servers.filter(s => s.id !== id)};
    if (route().drw?.k === "srv" && route().drw?.id === id) closeDrw();
    render(false);
    await collectNow(true);
  } catch (e) {
    if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); }
    else FERR = e.message || String(e);
  }
}
async function fopAct(act, body) {
  FERR = null;
  if (POP?.k?.startsWith("menu:")) {
    POP_MENU_TRIGGER = POP.trigger || "";
    popClose();
  }
  const onFleet = onFleetPage(), panel = async () => {          // 开新面板：上一次已结束的操作结果先收起，免得挡住它
    await dismissDone(); FWIZ = null; popClose(); if (onFleet) FSCROLL = "fpanel";
  };
  try {
    if (FOP_WIZ_ACTS.has(act)) {
      if (await fopWizAct(act, body, panel) === 2) return;
    }
    else if (FOP_PERSON_ACTS.has(act)) {
      if (await fopPersonAct(act, body) === 2) return;
    }
    else if (act === "sync") {
      popToggle("sync", "", {route: location.hash, trigger: "fleet-more"});
      const pop = POP;
      if (pop) {
        try { await startOp(act, body, true); }
        catch (e) { if (POP === pop) pop.err = e.message || String(e); }
      }
    }
    else if (act === "reconnect") {
      if (RCONN_BUSY) return;
      RCONN_BUSY = true; render(false);
      try {
        OPS = await fleetPost("reconnect");
        await collectNow(true);
      } catch (e) {
        FERR = e.message || String(e);
      } finally {
        RCONN_BUSY = false;
      }
    }
    else if (act === "skiprenew") {
      OPS = await fleetPost("skip_renew", {id: body.ids[0], skip: body.kind === "1"});
    }
    else if (act === "platform-fault-pop") popToggle(act, body.ids[0]);
    else if (act === "platform-fault-save") await fopPlatformFaultSave(body);
    else if (act === "rmstopped-pick") popToggle("rmstopped", `${body?.place || "drw"}:${body?.ids?.[0] || ""}`, {busy: false, err: null});
    else if (act === "rmstopped-go") await fopRemoveStopped(body?.ids?.[0] || "");
    else if (act === "skiprecover") {
      OPS = await fleetPost("skip_recover", {id: body.ids[0], skip: body.kind === "1"});
    }
    else if (act === "renewone") popToggle("renew", body.ids[0]);
    else if (act === "renew1") { await dismissDone(); await startOp("renew", {ids: [POP.id], ack: POP.ack ? [POP.id] : []}, true); }
    else if (act === "rpop") popToggle(body.kind, body.ids[0]);          // 主机页的预备续租、取消预备
    else if (act === "pools") {
      popToggle("pools", "", {route: location.hash, trigger: "fleet-more"});
    }
    else if (act === "pools-refresh") {
      await refreshPools();
      return;
    }
    else if (act === "register-pick") {
      const jid = String(body?.ids?.[0] || "");
      const row = (fops().platform?.running || []).find(r => String(r.id || "") === jid && !r.sid);
      if (!row) return;
      ADOPT_ST = null;
      popToggle("register", jid, {
        route: location.hash, trigger: "freg-" + jid, busy: false, err: null,
        draft: {holder: row.suggested_holder || "", id: row.suggested_id || ""},
      });
    }
    else if (act === "register-go") {
      await registerUnlistedAct(String(body?.ids?.[0] || POP?.id || ""));
      return;
    }
    else if (act === "adopt-pick") {
      const jid = String(body?.ids?.[0] || "");
      const row = (fops().platform?.running || []).find(r => String(r.id || "") === jid && !r.sid);
      if (!row) return;
      ADOPT_ST = null;
      const sid0 = row.restore_id || row.suggested_id || "";
      popToggle("adopt", jid, {
        route: location.hash, trigger: "fadopt-" + jid, busy: false, err: null,
        draft: {id: sid0, label: sid0 ? t("admin.fops_person_self_label", {id: sid0}) : ""},
      });
    }
    else if (act === "adopt-go") {
      await adoptUnlistedAct(String(body?.ids?.[0] || POP?.id || ""));
      return;
    }
    else if (act === "popx") {
      if (POP?.trigger) { document.activeElement?.blur(); FFOCUS = POP.trigger; }
      popClose();
    }
    else if (act === "renewgo" && RPICK && !RPICK.busy) {        // 批量续租抽屉：确认后直接发起续租，进度出在抽屉顶上
      const R = RPICK, {ids, ack} = rpBody(R);
      R.busy = true;
      try {
        await dismissDone();
        if (RPICK === R) await startOp("renew", {ids, ack}, "renew");
      } finally { R.busy = false; }
    }
    else if (act === "mergego" && MPICK && !MPICK.busy) {
      await mergeStart();
      return;
    }
    else if (act === "offpick") popToggle("off", body.ids[0]);
    else if (act === "offgo") { await dismissDone(); await startOp("off", {ids: [POP.id], ack: POP.ack ? [POP.id] : []}, true); }
    else if (act === "ka") await startOp("ka", body);
    else if (BACTS.has(act)) await borrowAct(act, body?.ids?.[0] || POP?.id);
    else if (act === "kamark") popToggle("kamark", `${body.ids[0]}:${body.name}`, {busy: false, err: null});
    else if (act === "kamarkgo") {
      const key = `${body.ids[0]}:${body.name}`, pop = POP;
      if (!popIs("kamark", key) || pop.busy) return;
      pop.busy = true; pop.err = null; render(false);
      try {
        await fleetPost("keepalive", {id: body.ids[0], pid: +body.name});
        if (POP === pop) popClose();
        return probeNow(body.ids[0]);
      } catch (e) { if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); } }
    }
    else if (act === "dismiss" || act === "logout") OPS = await fleetPost(act);
    else await startOp(act, body);
  } catch (e) { const m = e.message || String(e); if (FPED) FPED.err = m; else FERR = m; }
  finally { POP_MENU_TRIGGER = ""; }
  const ae = document.activeElement, fi = ae && FIN[ae.id];        // 表单已关（回车保存）：输入框失焦，免得重画一直被「正在输入」挡着
  if (fi && !finOf(fi)) ae.blur();
  if (!POP) whenBlur();                                            // 借来用、改约定的弹窗关了：时刻控件同样失焦
  render(false);
}
const fopBtn = (act, text, cls = "", hint = "", type = "button") => `<button type="${type}" class="btn ${cls}" data-fop="${act}" ${hint ? tip(hint) : ""}>${text}</button>`;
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
// 单台故障待修菜单项与二级确认浮窗（#321/#1109）：收进 srvDrawer「更多 ▾」菜单
function platformFaultItem(x) {
  if (!canOps() || !ME?.admin || ME.entry !== "lan" || !(x.down || x.error || x.platform_fault)) return null;
  const mark = !x.platform_fault;
  return {
    label: mark ? t("admin.scm_fault_mark") : t("admin.scm_fault_clear"),
    checked: !!x.platform_fault,
    attrs: `data-fop="platform-fault-pop" data-id="${esc(x.id)}"`,
    tip: mark ? t("admin.scm_fault_mark_tip") : t("admin.scm_fault_clear_tip"),
  };
}
function platformFaultSubPop(x) {
  if (!canOps() || !ME?.admin || ME.entry !== "lan" || !x) return null;
  const mark = !x.platform_fault, title = mark ? t("admin.scm_fault_mark") : t("admin.scm_fault_clear");
  const why = mark ? t("admin.scm_fault_mark_why") : t("admin.scm_fault_clear_why");
  return {
    open: popIs("platform-fault-pop", x.id),
    keep: false,
    body: () => `<div>${esc(why)}</div>${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`,
    go: () => `<button class="btn pri" data-fop="platform-fault-save" data-kind="${mark ? "1" : "0"}" ${POP?.busy ? "disabled" : ""}>${esc(title)}</button>`,
  };
}
const rmStoppedTip = () => t("admin.scm_rmstopped_tip");
const canRemoveStopped = x => !!(canOps() && x && !x.mine && x.can_remove);
function removeStoppedSubPop(x, where = "drw") {
  if (!canRemoveStopped(x)) return null;
  const id = esc(x.id), key = `${where}:${x.id}`;
  return {
    open: popIs("rmstopped", key),
    keep: false,
    body: () => `<b>${esc(t("admin.scm_rmstopped_title", {holder: x.holder, id: x.id}))}</b>`
      + `<div class="rn-note">${esc(t("admin.scm_rmstopped_note"))}</div>`
      + (POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""),
    go: () => `<button type="button" class="btn pri dz" data-fop="rmstopped-go" data-id="${id}" ${POP?.busy || fops().op?.active ? "disabled" : ""}>${esc(POP?.busy ? t("admin.scm_rmstopped_busy") : t("admin.scm_rmstopped_go"))}</button>`,
  };
}
function removeStoppedPop(x, where = "al") {
  if (!canRemoveStopped(x)) return "";
  const id = esc(x.id), sp = removeStoppedSubPop(x, where), open = !!sp?.open;
  const dis = fops().op?.active ? "disabled" : "";
  const mini = where === "al" ? " mini-btn" : "";
  const btn = `<button type="button" class="btn danger${mini}" data-fop="rmstopped-pick" data-id="${id}" data-place="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}" ${dis} ${tip(rmStoppedTip())}>${where === "al" ? "" : icon("x")}${esc(t("admin.scm_rmstopped_btn"))}</button>`;
  if (!open) return popConfirm(btn, false);
  return popConfirm(btn, true, sp.body(), sp.go(), false);
}
function removeStoppedItem(x, where = "drw") {
  if (!canRemoveStopped(x)) return null;
  return {
    label: t("admin.scm_rmstopped_btn"),
    ico: "x",
    danger: true,
    disabled: !!fops().op?.active,
    attrs: `data-fop="rmstopped-pick" data-id="${esc(x.id)}" data-place="${esc(where)}"`,
    tip: rmStoppedTip(),
  };
}
const skipRecoverInfo = x => x ? (fops().auto_recover?.skip?.[x.id] || null) : null;
const skipRecoverBadge = x => {
  const r = skipRecoverInfo(x);
  if (!r) return "";
  const tail = r.by ? t("admin.scm_skip_rec_by_tail", {by: actorDisplayName(r.by)}) : "";
  return `<span class="badge b-warn" ${tip(t("admin.scm_skip_rec_badge_tip", {tail}))}>${esc(t("admin.scm_skip_rec_badge"))}</span>`;
};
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
function autoRecoverStatusText(x) {
  if (!x) return "";
  const prog = recoverProgressOf(x.id);
  if (prog) return recoverProgressText(prog);
  const rec = fops().auto_recover || {}, id = x.id, now = D.generated || 0;
  const rt = rec.retry?.[id], tr = rec.tried?.[id], cd = rec.cooldown?.[id];
  const skipped = !!skipRecoverInfo(x), hardTripped = isRecoverHardTripped(tr);
  // 已手动设「不自动拉起」，或平台已停且全局未开自动拉起时，隐藏过期提交前失败/退避/冷却提示；
  // 严格保留与后端 _is_submit_hard_tripped 同口径的硬熔断提醒（含旧格式缺 submit_sent 的 ok=false 记录，#1102）
  if (skipped || (x.platform_stopped && !rec.enabled)) {
    if (hardTripped) {
      if (tr.ok === false) return tr.phase === "restoring" ? t("admin.scm_rec_restoring") : t("admin.scm_rec_uncertain");
      if (tr.ok == null) return t("admin.scm_rec_submitted");
    }
    return "";
  }
  if (rt) {
    const nextTxt = rt.next_at && rt.next_at > now ? t("admin.scm_rec_next_check", {ts: tsHM(rt.next_at)}) : "";
    if (rt.kind === "pool_full") return t("admin.scm_rec_pool_full", {n: rt.pool_attempts || 1, next: nextTxt});
    return t("admin.scm_rec_retry", {n: rt.attempts || 1, next: nextTxt});
  }
  if (tr && tr.ok === false) {
    if (hardTripped) return tr.phase === "restoring" ? t("admin.scm_rec_restoring") : t("admin.scm_rec_uncertain");
    return t("admin.scm_rec_stopped", {err: tr.err || t("admin.scm_rec_manual_check")});
  }
  if (tr && hardTripped && tr.ok == null) return t("admin.scm_rec_submitted");
  if (cd && cd.until > now && cd.reason && (x.down || x.platform_fault)) {
    const left = Math.max(1, Math.round((cd.until - now) / 60));
    return t("admin.scm_rec_cooldown", {reason: cd.reason, min: left});
  }
  return "";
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
// 操作面板：操作进度与换人、开机向导，同一时间只有一个；x 给了就只看这一台的（详情页）。
// 续租一台、关机的确认在按钮旁的弹窗里，批量续租在它的抽屉里，都不在面板里。
// sid：组内服务器页把面板放进这一台的卡里；没有 sid 而有 pool：放在这个池「+ 开新的」那一台；都没有就另起一张卡
function fPanel(x) {
  const o = fops(), op = o.op, one = ids => (ids || []).length === 1 ? ids[0] : null;
  let h = "", sid = null, pool = null;
  if (op?.steps && (!x || (((op.ids || []).includes(x.id) && !(op.error && ["renew", "ka"].includes(op.kind) && !renewOpFailedFor(op, x.id))) || op.conn?.sid === x.id))) {
    const isMerge = op.kind === "merge";
    h = opProgress(op);
    sid = isMerge ? null : ([op.conn?.sid, one(op.ids)].find(i => i && srvById(i)) || null);
    pool = isMerge || sid ? null : op.pool;
  } else if (FWIZ && (!x || FWIZ.sid === x.id)) { h = wizForm(); sid = FWIZ.sid; pool = FWIZ.pool; }
  if (h && FERR && !x) h += `<div class="rn-err">${esc(FERR)}</div>`;
  return {h, sid, pool};
}
// 这一台此刻不能直接动（续租、关机、换人前要勾确认，同后端 fleetops._risk）：在跑、有未识别的 GPU 进程（FBUSY，会中断它），
// 或本地盘开机以来 labmon 之外写了不少（lw.risk，会清空）
const FBUSY = x => ["job", "unknown"].includes(x.state);
const FRISKY = x => FBUSY(x) || !!x.lw?.risk;
// 勾选框的文字（续租一台、批量续租、关机、换人共用）
const ackText = x => {
  const w = [FBUSY(x) && t("admin.scm_ack_interrupt"), x.lw?.risk && t("admin.scm_ack_local_wipe")].filter(Boolean).join(fopsListSep());
  return myFleetHost(x) ? esc(t("admin.scm_ack_mine", {what: w})) : esc(t("admin.scm_ack_other", {holder: x.holder, what: w}));
};
const workOf = x => (x.work || x.sample?.work || []).filter(v => v.kind !== "keepalive").map(v => v.label).slice(0, 2).join(fopsListSep());
// 会中断什么（FBUSY 时）：批量续租的注意、确认里要勾的风险共用；verb：续租、关机、换人
const busyText = (x, verb) => {
  if (!FBUSY(x)) return "";
  const w = workOf(x), wk = isWorkerSideSrv(x);
  const what = x.state === "job" ? t(wk ? "admin.scm_busy_job_worker" : "admin.scm_busy_job_exp") : t(wk ? "admin.scm_busy_ext_gpu" : "admin.scm_busy_unk_gpu");
  const work = w ? (langResolved() === "en" ? ` (${w})` : `（${w}）`) : "";
  return t("admin.scm_busy_suffix", {what, work, verb});
};
// 平台操作（续租一台、关机、换人）确认的分层（#14）：一句结论 riskSay → 要勾才动的风险 riskNeed（同 FRISKY，后端 fleetops._risk）→ 其余折进 riskMore。
// 结论只说会中断、清空、丢掉什么（lose：调用处另加的，如自用与升格常驻主机补不了的本地文件），具体的进程与路径在 riskNeed 里
function riskSay(x, lose = []) {
  const wk = isWorkerSideSrv(x);
  const hit = [FBUSY(x) && (x.state === "job" ? t(wk ? "admin.scm_risk_int_job_worker" : "admin.scm_risk_int_job_exp") : t(wk ? "admin.scm_risk_int_ext_gpu" : "admin.scm_risk_int_unk_gpu")),
    x.lw?.risk && t("admin.scm_risk_wipe_lw", {gb: g1(lwOut(x.lw))}), ...lose].filter(Boolean);
  return hit.length ? t("admin.scm_risk_hit", {items: hit.join(langResolved() === "en" ? ", " : "，")}) : x.state === "down" ? t("admin.scm_risk_down") : !x.state ? t("admin.scm_risk_unknown")
    : t(wk ? "admin.scm_risk_clean_worker" : "admin.scm_risk_clean_exp");
}
// 要勾才动的风险：琥珀框里逐条写会中断的进程、会清空的本地盘（路径能断行），下面是勾选框（attr：弹窗 data-pack 记进 POP.ack，换人向导 data-wack 记进 FWIZ.ack）
const riskNeed = (x, verb, attr, on) => !FRISKY(x) ? "" : `<div class="rk-need"><ul>${[busyText(x, verb), lwText(x.lw, verb)].filter(Boolean).map(t => `<li>${esc(t)}</li>`).join("")}</ul>
  <label class="pop-ck"><input type="checkbox" ${attr} ${on ? "checked" : ""}> ${ackText(x)}</label></div>`;
// 弹窗里折起来的细节；开合记在 POP.more（document 上的 toggle 监听记），定时重画不收回去
const riskMore = body => body ? `<details class="rk-more" ${POP?.more ? "open" : ""}><summary>${esc(t("admin.scm_risk_details"))}</summary>${body}</details>` : "";
// 关机/换人/换节点前受管常驻 SCM 主机（自用与升格常驻）有 worker 任务在跑时拦截（与后端 fleetops._need_ack 的 C.is_scm_slot 对齐，#907）
const busyManagedScm = x => isManagedScmSrv(x) && x.state === "job";
// 关机的确认（弹窗里，分层见 riskSay）：做什么、会不会中断；在跑别人实验的要勾「已说好」，自用与升格常驻主机 worker 有任务就不让关
function offAsk(x) {
  const down = x.state === "down", busy = busyManagedScm(x), hid = hostForSrv(x)?.id || x.id;
  const dem = !x.mine ? fleetDemoteState(x.id) : null;
  const hostedErr = fleetDemoteBlockHtml(dem, t("admin.fops_verb_off"));
  const what = x.mine ? esc(t("admin.scm_off_what_mine", {holder: x.holder, job: x.job}))
    : esc(t("admin.scm_off_what_other", {port: x.port}));
  const headLbl = x.mine ? t(myFleetHost(x) ? "admin.scm_off_head_mine_self_plain" : "admin.scm_off_head_mine_plain") : t("admin.scm_off_head_other_plain", {holder: x.holder});
  const head = `<b>${esc(headLbl)}</b>${langResolved() === "en" ? ": " : "："}${esc(t(x.mine ? "admin.scm_off_desc_mine" : "admin.scm_off_desc_other"))}`;
  const hostLink = `<a href="${esc(DH.host(hid))}" data-drw="${esc(DH.host(hid))}">${esc(t("admin.fops_conn_host_details"))}</a>`;
  return `<div class="rk-say">${head}${busy || dem ? "" : esc(riskSay(x))}</div>`
    + (hostedErr || (busy ? `<div class="rn-err">${t("admin.scm_off_busy_worker", {work: esc((x.work || []).map(w => w.label).join(fopsListSep()) || workOf(x)), link: hostLink})}</div>`
      : riskNeed(x, t("admin.fops_verb_off"), "data-pack", POP.ack)))
    + riskMore(`<div>${what}</div>${x.mine ? "" : `<div class="mut">${esc(t("admin.scm_off_swap_tip"))}</div>`}`
      + (down && !x.mine ? `<div class="pop-w">${esc(t("admin.scm_off_down_tip"))}</div>` : ""));
}
const offGo = x => `<button class="btn pri dz" data-fop="offgo" data-id="${esc(x.id)}" ${(!x.mine && !!fleetDemoteState(x.id)) || busyManagedScm(x) || FRISKY(x) && !POP.ack || fops().op?.active ? "disabled" : ""}>${esc(t("admin.scm_off_go"))}</button>`;
// 换人、换节点、开机向导：选人（换节点同人免选）与规格 → 一句话核对 → 一个按钮。镜像与参数收在「高级」里
const PGN_KEY = {me: "common.nav_me_short", team: "admin.fops_grp_team"};
// 开新向导可选 GPU 卡数快捷档位（按所选规格总卡数 specificationAmount 动态约束，#890）
function gpuChoices(tot) {
  const n = Number(tot) || 0;
  if (n >= 1 && n <= 4) return Array.from({length: n}, (_, i) => i + 1);
  if (n > 4) return [...new Set([1, 2, 4, 8, n].filter(v => v <= n))].sort((a, b) => a - b);
  return [1, 2, 4];
}
function wizForm() {
  const W = FWIZ, o = fops(), x = W.sid ? srvById(W.sid) : null, pv = W.pv || {}, ppl = o.people || {};
  const swap = W.kind === "swap", move = W.kind === "move", isOpen = W.kind === "open", stopping = swap || move;
  if (!move && ME?.fleet_person_error) return `<div class="rn-err">${esc(ME.fleet_person_error)}</div><div class="rn">${fopBtn("wizcancel", esc(t("common.close")))}</div>`;
  if (W.sid && !x) return `<div class="rn-note">${esc(t("admin.scm_wiz_missing_srv", {id: W.sid}))}</div><div class="rn">${fopBtn("wizcancel", esc(t("common.close")))}</div>`;
  const q = move ? `${esc(t("admin.scm_wiz_q_move"))}<span class="sm mut">${esc(t("admin.scm_wiz_q_move_sub", {holder: x.holder}))}</span>`
    : swap ? `${esc(t("admin.scm_wiz_q_swap"))}<span class="sm mut">${esc(t("admin.scm_wiz_q_swap_sub", {holder: x.holder}))}</span>`
    : `${esc(t("admin.scm_wiz_q_open"))}<span class="sm mut">${esc(t("admin.scm_wiz_q_open_sub"))}</span>`;
  let ppHtml = "";
  if (!move) {
    const names = Object.keys(ppl).sort(byName).filter(n => !(swap && n === x.holder));     // 选人只按首字母：要分给的多半是还没服务器的
    if (W.person && !ppl[W.person]) names.push(W.person);                     // 刚输的新名字
    const chip = n => { const p = ppl[n], sl = p?.slots || [];
      const sub = !p ? t("admin.scm_wiz_new_person") : n === ME?.fleet_person ? (sl.length ? t("admin.scm_wiz_me_slots", {n: sl.length}) : t("common.nav_me_short")) : sl.length ? t("admin.scm_wiz_other_slots", {n: sl.length}) : t("admin.scm_wiz_no_slots");
      return `<button class="pchip${W.person === n ? " on" : ""}" data-wp="${esc(n)}" ${tip(p ? [p.image ? t("admin.scm_wiz_tip_img", {img: p.image, src: srcnText(p.src)}) : t("admin.scm_wiz_tip_no_img"), p.run_cmd ? t("admin.scm_wiz_tip_cmd", {cmd: p.run_cmd}) : "", p.note || "", sl.length ? t("admin.scm_wiz_tip_holding", {list: sl.join(fopsListSep())}) : ""].filter(Boolean).join("\n") : t("admin.scm_wiz_tip_new_person"))}>
        ${pfav(n, "", "fav sm")}<span class="pc-t"><b>${esc(n)}</b><span>${esc(sub)}</span></span></button>`; };
    const grp = g => names.filter(n => (n === ME?.fleet_person ? "me" : "team") === g);
    const rows = ["me", "team"].map(g => grp(g).length ? `<div class="pg-row"><span class="k">${esc(t(PGN_KEY[g]))}</span><div class="pchips">${grp(g).map(chip).join("")}</div></div>` : "").join("");
    ppHtml = `<div class="wz-pp">${rows}<div class="pg-row"><span class="k">${esc(t("admin.scm_wiz_new_person"))}</span><span class="pnew"><input id="fwnew" class="fld-in" placeholder="${esc(t("admin.scm_wiz_new_ph"))}" value="${esc(W.newp)}" autocomplete="off" spellcheck="false">${fopBtn("wiznew", esc(t("admin.scm_wiz_use_name")))}</span></div></div>`;
  }
  const specs = (pv.specs?.length ? pv.specs : poolSpecs(W.pool)) || [];
  const origSpec = pv.orig_spec || (x && o.boot?.[x.id]?.spec) || o.pools?.[W.pool]?.spec || null;
  const curSpec = W.spec || (move ? null : origSpec);
  const curSp = specs.find(s => s.specificationId === curSpec) || null;
  const spAmount = curSp?.specificationAmount != null ? Number(curSp.specificationAmount) : 0;
  const spAvail = curSp?.quantityAvailable != null ? Number(curSp.quantityAvailable) : null;
  const rawGpus = isOpen ? String(W.gpus ?? 1).trim() : "";
  const numGpus = isOpen && /^\d+$/.test(rawGpus) ? Number(rawGpus) : NaN;
  const gpusValid = !isOpen || (Number.isInteger(numGpus) && numGpus >= 1 && numGpus <= 64 && (!spAmount || numGpus <= spAmount));
  const gpusBadMsg = !isOpen || gpusValid ? "" : (spAmount && Number.isInteger(numGpus) && numGpus > spAmount ? t("admin.scm_wiz_gpu_over_max", {max: spAmount}) : t("admin.scm_wiz_gpu_invalid"));
  const needCards = isOpen && Number.isInteger(numGpus) && numGpus >= 1 ? numGpus : 1;
  const spChip = s => {
    const id = s.specificationId, nm = s.specificationName || id, avail = s.quantityAvailable, tot = s.specificationAmount;
    const isOrig = !!origSpec && id === origSpec, on = curSpec === id, dis = move && isOrig ? "disabled" : "";
    const zero = avail != null && Number(avail) < needCards && !(swap && isOrig);
    const sub = [isOrig ? t(move ? "admin.scm_wiz_sp_cur" : "admin.scm_wiz_sp_orig") : "", avail != null ? t("admin.scm_wiz_sp_avail", {avail, tot: tot ?? "—"}) : ""].filter(Boolean).join(" · ");
    const h = isOrig && move ? t("admin.scm_wiz_sp_same_tip")
      : `${nm}${avail != null ? `\n${t("admin.scm_wiz_sp_last_avail", {avail, tot: tot ?? "—"})}` : ""}${String(s.isSchedule) === "0" ? `\n${t("admin.scm_wiz_sp_no_sched")}` : ""}\n${t("admin.scm_wiz_sp_recheck")}`;
    return `<button class="pchip spchip${on ? " on" : ""}${zero ? " zero" : ""}" data-ws="${esc(id)}" ${dis} ${tip(h)}><span class="pc-t"><b>${esc(nm)}</b><span>${esc(sub || id)}</span></span></button>`;
  };
  const spHtml = specs.length || move ? `<div class="wz-pp"><div class="pg-row"><span class="k" ${tip(o.pools_t ? t("admin.scm_wiz_sp_tip_time", {ts: ts(o.pools_t)}) : t("admin.scm_wiz_sp_recheck"))}>${esc(t(move ? "admin.fops_col_target_spec" : "admin.fops_col_spec"))}</span><div class="pchips">${specs.length ? specs.map(spChip).join("") : `<span class="sm mut">${esc(poolEmptyText(o.pools_t))}</span>`}</div></div></div>` : "";
  let gpuHtml = "";
  if (isOpen) {
    const ch = gpuChoices(spAmount);
    const gpBtn = n => {
      const on = Number.isInteger(numGpus) && numGpus === n;
      const lack = spAvail != null && n > spAvail;
      const h = lack ? t("admin.scm_wiz_gpu_lack_tip", {n, avail: spAvail, tot: spAmount || "—"}) : t("admin.scm_wiz_gpu_apply_tip", {n});
      return `<button type="button" class="pchip gpchip${on ? " on" : ""}${lack ? " zero" : ""}" data-wg="${n}" ${tip(h)}><span class="pc-t"><b>${esc(t("admin.fops_cards_n", {n}))}</b>${lack ? `<span>${esc(t("admin.scm_wiz_gpu_short"))}</span>` : ""}</span></button>`;
    };
    const needInput = !spAmount || spAmount > 4 || !ch.includes(numGpus);
    const inp = needInput ? `<input id="fwgpus" class="fld-in gpu-in" type="number" inputmode="numeric" min="1" max="${spAmount || 64}" step="1" value="${esc(W.gpus ?? 1)}" aria-label="${esc(t("admin.fops_col_gpus"))}" ${tip(t("admin.scm_wiz_gpu_in_tip"))}>` : "";
    const meta = spAmount ? (spAvail != null ? t("admin.scm_wiz_gpu_meta_avail", {avail: spAvail, tot: spAmount}) : t("admin.scm_wiz_gpu_meta_max", {max: spAmount})) : t("admin.scm_wiz_gpu_meta_check");
    gpuHtml = `<div class="wz-pp"><div class="pg-row"><span class="k" ${tip(t("admin.scm_wiz_gpu_row_tip"))}>${esc(t("admin.fops_col_gpus"))}</span><div class="pchips">${ch.map(gpBtn).join("")}${inp}<span class="sm mut">${esc(meta)}</span></div></div></div>`;
  }
  const picked = move ? !!W.spec : !!W.person;
  const items = (pv.items || []).filter(i => (W.person || i.code !== "job") && (!move || W.spec || i.code !== "spec"));
  const bad = items.filter(i => i.ok === false), unk = items.filter(i => i.ok === null);
  const busyMine = stopping && busyManagedScm(x), hostedDem = stopping && x && !x.mine ? fleetDemoteState(x.id) : null, busyHid = x ? (hostForSrv(x)?.id || x.id) : "";
  const risky = stopping && FRISKY(x) && !busyMine && !hostedDem;   // 自用与升格常驻主机上 labmon 之外的 GPU 进程、本地盘写得多也要勾
  const ready = picked && gpusValid && items.length && !bad.length && !W.busy && !(risky && !W.ack) && !busyMine && !hostedDem && !o.op?.active;
  const it = k => items.find(i => i.code === k)?.note || "";
  const base = s => String(s || "—").split("/").pop();     // 镜像只写最后一段
  const who = move ? x.holder : W.person;
  const showGpus = pv.gpus || (isOpen && Number.isInteger(numGpus) ? numGpus : null);
  let chk = "";
  if (picked) {
    if (gpusBadMsg) chk = `<div class="steps"><span class="i err">✕</span><span>${esc(t("admin.fops_col_gpus"))}</span><span class="sm err">${esc(gpusBadMsg)}</span></div>`;
    else if (W.busy && !items.length) chk = `<div class="sm mut">${esc(t("admin.scm_wiz_checking"))}</div>`;
    else if (bad.length) chk = `<div class="steps">${bad.map(i => `<span class="i err">✕</span><span>${esc(i.item)}</span><span class="sm err">${esc(i.note)}</span>`).join("")}</div>`;
    else if (items.length) chk = `<div class="wz-ok${unk.length ? " warn" : ""}"><span class="i ok">${unk.length ? "？" : "✓"}</span><span>${[`${esc(t("admin.fops_col_job_name"))} <b>${esc(pv.job || who)}</b>${pv.job && pv.job !== who ? `<span class="mut">${esc(t("admin.scm_wiz_chk_job_used", {who}))}</span>` : ""}`,
        pv.spec_name ? `${esc(t("admin.fops_col_spec"))} <b>${esc(pv.spec_name)}</b>${pv.orig_spec && pv.spec !== pv.orig_spec ? `<span class="mut">${esc(t("admin.scm_wiz_chk_new_spec"))}</span>` : ""}` : "",
        isOpen && showGpus ? `GPU <b>${esc(t("admin.fops_cards_n", {n: showGpus}))}</b>` : "",
        esc(t("admin.scm_wiz_chk_port", {port: it("port")})), `${esc(t("admin.fops_col_image"))} <code>${esc(base(pv.image))}</code> <span class="mut">${esc(pv.image_src || "")}</span>`, esc(it("quota"))].filter(Boolean).join(" · ")}
        ${unk.length ? `<div class="sm" style="color:var(--warn)">${esc(unk.map(i => i.pending === true ? i.note : t("admin.scm_wiz_chk_unk", {item: i.item, when: pv.checked_at ? t("admin.scm_wiz_chk_when", {ts: ts(pv.checked_at)}) : t("admin.scm_wiz_chk_never")})).join(fopsSemiSep()))}</div>` : ""}</span></div>`;
  }
  const nodes = pv.nodes || [];
  const kv = picked && pv.name ? [[t("admin.fops_col_job_name"), esc(pv.name)], ...(pv.spec_name || pv.spec ? [[t("admin.fops_col_spec"), esc(pv.spec_name || pv.spec)]] : []),
    ...(isOpen && showGpus ? [[t("admin.fops_col_gpus"), esc(t("admin.fops_cards_n", {n: showGpus}))]] : []),
    [t("admin.fops_col_image"), `<code>${esc(pv.image || "—")}</code> <span class="sm mut">${esc(pv.image_src || "")}</span>`],
    [t("admin.fops_col_conn"), pv.port ? nodes.length === 1 && pv.spec === pv.orig_spec ? `<code>ssh -p ${esc(pv.port)} ${esc(nodes[0])}</code>` : esc(t("admin.scm_wiz_conn_multi", {port: pv.port, nodes: nodes.map(fNode).join(fopsListSep()) || "—"})) : "—"],
    [t("admin.fops_col_run_cmd"), `<code>${esc(pv.run_cmd || "—")}</code>`], ...((pv.volumes || []).length ? [[t("admin.fops_col_mounts"), pv.volumes.map(esc).join("<br>")]] : [])] : [];
  const adv = W.adv ? `<div class="wz-adv">${kv.length ? `<div class="kv">${kv.map(([k, v]) => `<span>${esc(k)}</span><span>${v}</span>`).join("")}</div>` : ""}
      <div class="sm mut">${ppl[who] ? `${esc(t("admin.scm_wiz_adv_known_prefix"))}<a href="${esc(DH.person(who))}" data-drw="${esc(DH.person(who))}">${esc(t("admin.scm_wiz_adv_known_link", {who}))}</a>${esc(t("admin.scm_wiz_adv_known_suffix"))}` : esc(t("admin.scm_wiz_adv_new"))}</div></div>` : "";
  const go = move ? (W.spec ? t("admin.scm_wiz_go_move_spec", {holder: x.holder, id: x.id, spec: specName(W.pool, W.spec)}) : t("admin.scm_wiz_go_move", {holder: x.holder}))
    : swap ? t("admin.scm_wiz_go_swap", {holder: x.holder, person: W.person || "？"}) : (needCards > 1 ? t("admin.scm_wiz_go_open_n", {person: W.person || "？", n: needCards}) : t("admin.scm_wiz_go_open", {person: W.person || "？"}));
  const why = move && !W.spec ? t("admin.scm_wiz_why_spec") : !move && !W.person ? t("admin.scm_wiz_why_person") : gpusBadMsg ? gpusBadMsg : busyMine || hostedDem ? "" : bad.length ? t("admin.scm_wiz_why_bad", {items: bad.map(i => i.item).join(fopsListSep())}) : risky && !W.ack ? t("admin.scm_wiz_why_ack") : "";
  const busyHostLink = `<a href="${esc(DH.host(busyHid))}" data-drw="${esc(DH.host(busyHid))}">${esc(t("admin.fops_conn_host_details"))}</a>`;
  return `<div class="wz-q">${q}</div>${ppHtml}${spHtml}${gpuHtml}${chk}
    ${picked && pv.after ? `<div class="rn-state">${esc(pv.after)}</div>` : ""}
    ${hostedDem ? fleetDemoteBlockHtml(hostedDem, t(move ? "admin.fops_verb_move" : "admin.fops_verb_swap")) : ""}
    ${busyMine ? `<div class="rn-state bad">${t("admin.scm_wiz_busy_worker", {work: esc((x.work || []).map(w => w.label).join(fopsListSep()) || workOf(x)), link: busyHostLink})}</div>` : ""}
    ${risky ? riskNeed(x, t(move ? "admin.fops_verb_move" : "admin.fops_verb_swap"), "data-wack", W.ack) : ""}
    ${picked ? `<button class="lnk sm wz-tg" data-fop="wizadv">${esc(t(W.adv ? "admin.scm_wiz_adv_hide" : "admin.scm_wiz_adv_show"))}</button>${adv}` : ""}
    <div class="rn"><button class="btn pri" data-fop="wizgo" ${ready ? "" : "disabled"} ${tip(t("admin.scm_wiz_go_tip"))}>${esc(go)}</button>${fopBtn("wizcancel", esc(t("common.cancel")))}
      ${why ? `<span class="sm" style="color:${!picked ? "var(--muted)" : "var(--warn)"}">${esc(why)}</span>` : ""}</div>
    ${W.err ? `<div class="rn-err">${esc(W.err)}</div>` : ""}`;
}
function opProgress(op) {
  const mergeTail = op.kind === "merge"
    ? (op.conn?.holder || op.person
      ? t("admin.fleet_merge_op_tail", {holder: op.conn?.holder || op.person, n: op.conn?.gpus || op.gpus || 0})
      : op.gpus ? t("admin.fleet_merge_op_tail_gpus", {n: op.gpus}) : "")
    : "";
  const what = opName(op.kind) + (op.person && ["swap", "open"].includes(op.kind)
    ? (op.kind === "swap" ? t("admin.scm_op_swap_tail", {person: op.person}) : t("admin.scm_op_open_tail", {person: op.person, gpus: op.gpus > 1 ? ` · ${t("admin.fops_cards_n", {n: op.gpus})}` : ""}))
    : op.kind === "move" && (op.spec_name || op.spec) ? t("admin.scm_op_move_tail", {spec: op.spec_name || op.spec}) : mergeTail);
  const head = op.active ? t("admin.scm_op_active", {what}) : op.error ? t("admin.scm_op_error", {what}) : t("admin.scm_op_done", {what});
  const unlistedN = op.kind === "sync" && !op.active && !op.error
    ? (fops().platform?.running || []).filter(r => !r.sid && unlistedEligibility(r).ok).length : 0;
  const gpusParen = op.conn?.gpus > 1 ? t("admin.scm_op_gpus_paren", {n: op.conn.gpus}) : "";
  let connHtml = "";
  if (op.conn && !op.active && !op.error) {
    const fb = !!op.conn.fallback_single_used;
    const fromTxt = Array.isArray(op.conn.merged_from) && op.conn.merged_from.length
      ? ` · ${esc(t("admin.fleet_merge_from_note", {ids: op.conn.merged_from.join(fopsListSep())}))}` : "";
    const fbHead = fb
      ? `<div class="mg-fb-head"><b>⚠ ${esc(t("admin.fleet_merge_fallback_banner", {target: op.conn.target_gpus || op.gpus || 2}))}</b>${op.conn.fallback_reason ? ` <span class="sm">${esc(t("admin.fleet_merge_fallback_reason", {reason: op.conn.fallback_reason}))}</span>` : ""}</div>`
      : "";
    const cls = fb ? "rn-state warn mg-fb" : "rn-state";
    connHtml = op.conn.mine
      ? `<div class="${cls}">${fbHead}${esc(t("admin.scm_op_conn_mine", {holder: op.conn.holder, gpus: gpusParen}))}<code>${esc(op.conn.cmd)}</code> <button class="lnk" data-copy="${esc(op.conn.cmd)}">${esc(t("common.copy"))}</button> · <a href="${esc(DH.host(op.conn.sid))}" data-drw="${esc(DH.host(op.conn.sid))}">${esc(t("admin.fops_conn_host_details"))}</a>${esc(t("admin.scm_op_conn_mine_tail"))}${fromTxt}${adoptHint(op.conn.sid)}</div>`
      : `<div class="${cls}">${fbHead}${esc(t("admin.scm_op_conn_other", {holder: op.conn.holder, gpus: gpusParen}))}<code>${esc(op.conn.cmd)}</code> <button class="lnk" data-copy="${esc(op.conn.cmd)}">${esc(t("common.copy"))}</button>${fromTxt}</div>`;
  }
  return `<div class="rn-note">${esc(head)}<span class="sm mut">${esc(t("admin.scm_op_started", {ts: ts(op.t0)}))}</span></div>
    <div class="steps">${op.steps.map(x => `<span class="i ${x.state}">${RICON[x.state]}</span><span class="${x.state === "err" ? "err" : ""}">${esc(x.name)}</span><span class="sm mut">${esc(fleetNoteText(x.note))}</span>`).join("")}</div>`
    + (op.server ? `<div class="rn-state${op.error ? " bad" : ""}">${esc(op.server)}</div>` : "")
    + (unlistedN ? `<div class="rn-state">${esc(t("admin.scm_op_unlisted_found", {n: unlistedN}))}</div>` : "")
    + connHtml
    + (op.active ? "" : `<div class="rn">${fopBtn("dismiss", esc(t("member.acct_got_it")))}</div>`);
}
// 续租这一台要注意的（批量续租的抽屉与续租一台的弹窗共用）；local：带上本地文件会丢的一句（弹窗里自用主机改用 lossNote 的明细）；
// risk：带上要勾的两件（会中断、会清空本地盘；弹窗里它们在 riskNeed 里）
function renewWarn(x, {local = true, risk = true} = {}) {
  const w = [], fatal = isManagedScmSrv(x) && local ? (hostForSrv(x)?.status?.local?.jobs || []).filter(r => !r.heal) : [];
  if (risk && FBUSY(x)) w.push(busyText(x, t("common.renew")));
  if (x.state === "down") w.push(x.down || t("admin.fops_unreachable"));          // x.down 本身就是一句（“连不上：timeout”）
  if (!x.last && !isManagedScmSrv(x)) w.push(t("admin.fops_never_probed"));
  if (fatal.length) w.push(t("admin.scm_rn_warn_fatal", {n: fatal.length}));
  if (risk && x.lw?.risk) w.push(lwText(x.lw));
  if (x.lease_end && leaseLeft(x.lease_end) > 2 * 86400) w.push(t("admin.scm_rn_warn_not_urgent", {rem: leaseRem(x.lease_end)}));
  return w;
}
// 批量续租的抽屉（#14；#/hosts/scm/renew，从提醒条点的 #/hosts/scm/renew/<id> 只勾那一台）：一台一行，勾选、状态、租期，下一行要注意的；
// 勾上了又有风险的（FRISKY）在本行勾「已说好」。勾选记在 RPICK（按抽屉地址建、关抽屉清掉）；提交中勾选锁住（lock），开始后进度在顶上
let RPICK = null;          // {key: 抽屉地址, sel: 勾了要续的, ack: 勾了「已说好」的, busy}
const rpList = () => [...D.fleet.servers, ...D.fleet.mine];
const rpBorrowed = x => !x.mine && borrowOf(x);
const rpBody = R => { const ids = rpList().filter(x => !needsKa(x) && R.sel.has(x.id)).map(x => x.id); return {ids, ack: ids.filter(i => R.ack.has(i))}; };
function renewDrawer(id) {
  const key = DH.renew(id), op = fops().op, sv = rpList(), ops = canOps();
  if (RPICK?.key !== key) {                         // 换了地址就是另一份勾选：缺省勾上 24 小时内到期、没在跑实验且没借用中的；从单台入口打开（id 有值）时默认勾上它
    RPICK = {key, sel: new Set(id ? [id] : fleetDue().filter(x => !FRISKY(x) && !rpBorrowed(x)).map(x => x.id)), ack: new Set()};
  }
  const R = RPICK, lock = !ops || R.busy, {ids} = rpBody(R), need = sv.filter(x => ids.includes(x.id) && FRISKY(x) && !R.ack.has(x.id));
  const row = x => { const br = rpBorrowed(x), pending = needsKa(x), on = !pending && R.sel.has(x.id);
    const w = pending ? [t("admin.scm_rn_pending_ka")] : [...(br ? [t("admin.scm_rn_borrowed_warn")] : []), ...renewWarn(x)], nm = x.mine ? x.label : x.holder;
    return `<div class="rp-row"><input type="checkbox" data-rsel="${esc(x.id)}" ${on ? "checked" : ""} ${lock || pending ? "disabled" : ""} aria-label="${esc(t("admin.scm_rn_row_aria", {name: nm}))}">
      <div class="rp-m"><div class="rp-h"><b>${esc(nm)}</b><span class="sm mut">${esc(x.id)} · ${fKind(x)}</span>${fState(x)}<span class="sp"></span><span class="sm nw">${x.lease_end ? leaseHtml(x.lease_end) : "—"}</span></div>
      ${w.length ? `<div class="sm rp-w">${esc(w.join(fopsSemiSep()))}</div>` : ""}
      ${on && FRISKY(x) ? `<label class="sm rp-ack"><input type="checkbox" data-rack="${esc(x.id)}" ${R.ack.has(x.id) ? "checked" : ""} ${lock ? "disabled" : ""}> ${ackText(x)}</label>` : ""}</div></div>`; };
  const why = !ids.length ? t("admin.scm_rn_why_none") : need.length ? t("admin.scm_rn_why_need_ack", {names: need.map(x => x.mine ? x.label : x.holder).join(fopsListSep())}) : "";
  const foot = !ops ? `<div class="rn">${opsNote()}</div>`
    : `<div class="rn"><button class="btn pri" data-fop="renewgo" ${!ids.length || need.length || R.busy || op?.active ? "disabled" : ""}>${esc(t("admin.scm_rn_go_btn", {n: ids.length}))}</button>
      <button class="btn" data-dclose>${esc(t("common.cancel"))}</button>${why ? `<span class="sm" style="color:${ids.length ? "var(--warn)" : "var(--muted)"}">${esc(why)}</span>` : ""}</div>`;
  return dHead(`<span class="fav">${icon("hourglass")}</span>`, esc(t("common.renew")), esc(t("admin.scm_rn_drawer_sub")))
    + `<div class="db">${op?.steps && op.kind === "renew" ? `<div class="card">${opProgress(op)}</div>` : ""}
      ${dSec(esc(t("admin.fops_col_servers")), sv.map(row).join("") || `<div class="empty">${esc(t("admin.scm_rn_empty"))}</div>`, `<span class="sm mut">${esc(t("admin.scm_rn_sec_hint", {min: D.fleet.interval / 60 | 0}))}</span>`)}</div>
    <footer class="dft">${foot}${fErr()}</footer>`;
}
// ---------- 同物理节点多台单卡一键极速合并为多卡（#1508） ----------
let MPICK = null, MSEQ = 0;
const MERGE_ITEM_CODE_KEYS = {
  scope: "admin.fleet_merge_code_scope",
  job: "admin.fleet_merge_code_job",
  port: "admin.fleet_merge_code_port",
  quota: "admin.fleet_merge_code_quota",
  spec: "admin.fleet_merge_code_spec",
  ack: "admin.fleet_merge_code_ack",
};
const mergeGroupKey = g => JSON.stringify([String(g?.pool ?? ""), String(g?.spec ?? "")]);
const mergeBootOf = sid => (sid ? (fops().boot?.[sid] || D.fleet?.ops?.boot?.[sid] || null) : null);
function mergeSlotSpec(x) {
  const raw = mergeBootOf(x?.id)?.spec;
  const s = raw == null ? "" : String(raw).trim();
  return s || null;
}
function mergeServerGpus(x) {
  const n = Number(x?.gpus || mergeBootOf(x?.id)?.gpu || 1);
  return Number.isFinite(n) && n >= 1 ? Math.trunc(n) : 1;
}
function mergeEligibleSrv(x) {
  if (!x || !x.pool || x.platform_stopped || x.state === "down") return false;
  if (borrowOf(x) || isPromotedSrv(x) || needsKa(x)) return false;
  if (typeof grabTaskForSrv === "function" && grabTaskForSrv(x.id)) return false;
  return !!(mergeSlotSpec(x) && mergeBootOf(x.id)?.has_clone);
}
function mergeGroupsForPool(pool) {
  if (!pool) return [];
  const bySpec = new Map();
  for (const x of [...(D.fleet?.servers || []), ...(D.fleet?.mine || [])]) {
    if (x.pool !== pool || !mergeEligibleSrv(x)) continue;
    const sp = mergeSlotSpec(x);
    if (!bySpec.has(sp)) bySpec.set(sp, []);
    bySpec.get(sp).push(x);
  }
  const specs = poolSpecs(pool), out = [];
  for (const [spec, list] of bySpec.entries()) {
    if (list.length < 2) continue;
    list.sort((a, b) => byName(a.holder, b.holder) || byName(a.id, b.id));
    const spObj = specs.find(s => s.specificationId === spec) || null;
    const maxRaw = spObj?.specificationAmount != null ? Number(spObj.specificationAmount) : null;
    out.push({
      pool, spec,
      specName: spObj?.specificationName || spec,
      maxGpus: maxRaw != null && Number.isFinite(maxRaw) && maxRaw > 0 ? Math.trunc(maxRaw) : null,
      members: list,
    });
  }
  return out.sort((a, b) => byName(a.specName, b.specName) || byName(a.spec, b.spec));
}
function mergeEligibleGroups() {
  return fPools().flatMap(([p]) => mergeGroupsForPool(p));
}
function mergeCandidatesForSrv(x) {
  if (!mergeEligibleSrv(x)) return null;
  const sp = mergeSlotSpec(x);
  return mergeGroupsForPool(x.pool).find(g => g.spec === sp) || null;
}
function mergeLeave() { MPICK = null; MSEQ += 1; }
function mergeSelectedIds(M, g) {
  return (g?.members || []).filter(x => M.ids.has(x.id)).map(x => x.id);
}
function mergePickGroup(sub, groups) {
  if (!groups.length) return null;
  const raw = String(sub || "");
  if (raw.startsWith("srv:")) {
    const sid = raw.slice(4), hit = groups.find(g => g.members.some(x => x.id === sid));
    if (hit) return hit;
  }
  if (raw.startsWith("pool:")) {
    const pool = raw.slice(5), hit = groups.find(g => g.pool === pool);
    if (hit) return hit;
  }
  if (raw) {
    const hit = groups.find(g => g.members.some(x => x.id === raw)) || groups.find(g => g.pool === raw);
    if (hit) return hit;
  }
  return groups[0];
}
function mergeEnsureDraft(sub, groups) {
  const key = DH.merge(sub);
  if (MPICK?.key === key) {
    const cur = groups.find(g => g.pool === MPICK.pool && g.spec === MPICK.spec);
    if (cur) return cur;
  }
  const g = mergePickGroup(sub, groups);
  MPICK = {
    key,
    scopePool: String(sub || "").startsWith("pool:") ? String(sub).slice(5) : "",
    pool: g?.pool || "",
    spec: g?.spec || "",
    ids: new Set((g?.members || []).map(x => x.id)),
    person: "",
    fallbackSingle: true,
    ack: new Set(),
    pv: null,
    err: null,
    busy: false,
    pvBusy: false,
  };
  if (LIVE && g && MPICK.ids.size >= 2 && canOps()) {
    const snap = MPICK;
    setTimeout(() => { if (MPICK === snap) mergePreview(); });
  }
  return g;
}
function mergeSelectGroupKey(gk) {
  const M = MPICK;
  if (!M || M.busy) return;
  const g = mergeEligibleGroups().find(x => mergeGroupKey(x) === gk);
  if (!g) return;
  M.pool = g.pool; M.spec = g.spec;
  M.ids = new Set(g.members.map(x => x.id));
  M.ack = new Set(); M.pv = null; M.err = null;
  if (LIVE && canOps()) mergePreview();
  else render(false);
}
function mergeMenuSelect(key, val) {
  const M = MPICK;
  if (!M || M.busy) return;
  if (key === "merge:group") return mergeSelectGroupKey(val);
  M.person = val;
  if (LIVE && M.ids.size >= 2 && canOps()) mergePreview();
  else render(false);
}
function mergeInput(el, d) {
  const M = MPICK;
  if (!M || M.busy) return;
  if (d.msel) {
    el.checked ? M.ids.add(d.msel) : M.ids.delete(d.msel);
    if (!el.checked) M.ack.delete(d.msel);
  } else if (d.mack) {
    el.checked ? M.ack.add(d.mack) : M.ack.delete(d.mack);
  } else if ("mfb" in d) {
    M.fallbackSingle = !!el.checked;
  }
  if (LIVE && M.ids.size >= 2 && canOps()) mergePreview();
  else {
    if (M.ids.size < 2) { M.pv = null; M.err = null; M.pvBusy = false; MSEQ += 1; }
    render(false);
  }
}
async function mergePreview() {
  const M = MPICK;
  if (!M) return;
  const g = mergeEligibleGroups().find(x => x.pool === M.pool && x.spec === M.spec);
  const ids = mergeSelectedIds(M, g);
  if (ids.length < 2) {
    MSEQ += 1; M.pv = null; M.err = null; M.pvBusy = false;
    return render(false);
  }
  const n = ++MSEQ;
  M.pvBusy = true; M.err = null;
  render(false);
  const body = {ids, fallback_single: !!M.fallbackSingle, ack: ids.filter(id => M.ack.has(id))};
  if (M.person) body.person = M.person;
  try {
    const r = await postJSON("fleet/merge/preview", body);
    const j = await r.json().catch(() => null);
    if (n !== MSEQ || MPICK !== M) return;
    if (!r.ok) throw new Error((j && j.error) || "HTTP " + r.status);
    if (!j || typeof j !== "object") throw new Error("HTTP " + r.status);
    M.pv = j; M.err = null;
  } catch (e) {
    if (n !== MSEQ || MPICK !== M) return;
    M.pv = null; M.err = t("admin.fleet_merge_preview_err", {err: e.message || e});
  }
  M.pvBusy = false;
  render(false);
}
function mergeGate(M, g) {
  const ids = mergeSelectedIds(M, g);
  const selSrvs = (g?.members || []).filter(x => M.ids.has(x.id));
  const totalGpus = selSrvs.reduce((s, x) => s + mergeServerGpus(x), 0);
  const overMax = !!(g?.maxGpus && totalGpus > g.maxGpus);
  const pv = M.pv && Array.isArray(M.pv.ids) && M.pv.ids.join("\u0000") === ids.join("\u0000") ? M.pv : null;
  const srcById = Object.fromEntries((pv?.sources || []).map(s => [s.id, s]));
  const unackedLocal = selSrvs.filter(x => {
    const src = srcById[x.id];
    return src ? (src.need_ack && !M.ack.has(x.id)) : (FRISKY(x) && !M.ack.has(x.id));
  });
  const blockedLocal = selSrvs.some(x => srcById[x.id] ? !!srcById[x.id].blocked : busyManagedScm(x));
  const opBusy = !!fops().op?.active;
  let why = "";
  if (LANOFF()) why = t("admin.fleet_merge_why_offline");
  else if (opBusy) why = t("admin.fleet_merge_why_busy");
  else if (ids.length < 2) why = t("admin.fleet_merge_why_min2");
  else if (overMax) why = t("admin.fleet_merge_why_over");
  else if (M.pvBusy) why = t("admin.fleet_merge_why_checking");
  else if (M.err) why = t("admin.fleet_merge_why_err");
  else if (blockedLocal) why = t("admin.fleet_merge_why_blocked");
  else if (unackedLocal.length || (pv && (pv.unacked_ids || []).length)) why = t("admin.fleet_merge_why_ack");
  else if (pv && pv.can_merge === false) why = pv.block_reason || t("admin.fleet_merge_why_blocked");
  else if (LIVE && !pv) why = t("admin.fleet_merge_why_checking");
  return {ids, selSrvs, totalGpus, overMax, pv, srcById, ready: !why && !M.busy, why};
}
async function mergeStart() {
  const M = MPICK;
  if (!M || M.busy || !canOps()) return;
  const g = mergeEligibleGroups().find(x => x.pool === M.pool && x.spec === M.spec);
  const gate = mergeGate(M, g);
  if (!gate.ready) return;
  M.busy = true; FERR = null;
  render(false);
  try {
    await dismissDone();
    if (MPICK !== M) return;
    const body = {ids: gate.ids, ack: gate.ids.filter(id => M.ack.has(id)), fallback_single: !!M.fallbackSingle};
    if (M.person) body.person = M.person;
    await startOp("merge", body, "merge");
  } finally {
    if (MPICK === M) M.busy = false;
  }
  render(false);
}
function mergeSourceRow(x, src, on, lock, M) {
  const nm = x.mine ? x.label : x.holder, gpus = src?.gpus || mergeServerGpus(x);
  const blocked = src ? !!src.blocked : busyManagedScm(x);
  const needAck = src ? !!src.need_ack : (FRISKY(x) && !blocked);
  const riskTxt = src?.risk || (needAck ? t("admin.fleet_merge_ack_fallback", {holder: nm, id: x.id}) : "");
  const ackHtml = on && needAck && !blocked
    ? `<label class="sm rp-ack"><input type="checkbox" data-mack="${esc(x.id)}" ${M.ack.has(x.id) ? "checked" : ""} ${lock ? "disabled" : ""}> ${esc(src?.risk ? t("admin.fleet_merge_ack_fallback", {holder: nm, id: x.id}) : ackText(x).replace(/<[^>]+>/g, ""))}</label>`
    : "";
  const warnHtml = blocked && riskTxt
    ? `<div class="rn-err sm">${esc(riskTxt)}</div>`
    : needAck && riskTxt ? `<div class="sm rp-w">${esc(riskTxt)}</div>` : "";
  return `<div class="rp-row"><input type="checkbox" data-msel="${esc(x.id)}" ${on ? "checked" : ""} ${lock ? "disabled" : ""} aria-label="${esc(t("admin.fleet_merge_row_aria", {name: nm}))}">
    <div class="rp-m"><div class="rp-h"><b>${esc(nm)}</b><span class="sm mut">${esc(x.id)} · ${esc(t("admin.fleet_merge_row_gpus", {n: gpus}))}</span>${fState(x)}<span class="sp"></span><span class="sm nw mut">${esc(fNode(x.ssh))}:${esc(x.port)}</span></div>
    ${on ? warnHtml + ackHtml : ""}</div></div>`;
}
function mergeChecksHtml(M, gate) {
  if (gate.ids.length < 2) return `<div class="sm mut">${esc(t("admin.fleet_merge_pick_two"))}</div>`;
  if (gate.overMax && !gate.pv) return `<div class="rn-err">${esc(t("admin.fleet_merge_over_max", {gpus: gate.totalGpus, max: gate.pv?.spec_max_gpus || ""}))}</div>`;
  if (M.pvBusy && !gate.pv) return `<div class="sm mut">${esc(t("admin.fleet_merge_checking"))}</div>`;
  if (M.err) return `<div class="rn-err" role="alert">${esc(M.err)}</div>`;
  if (!gate.pv) return "";
  const items = gate.pv.items || [];
  const rows = items.map(it => {
    const lblKey = MERGE_ITEM_CODE_KEYS[it.code];
    const lbl = lblKey ? t(lblKey) : (it.item || it.code || "");
    const st = it.ok === false ? "err" : it.ok === null ? "wait" : "ok";
    const ic = it.ok === false ? "✕" : it.ok === null ? "？" : "✓";
    return `<span class="i ${st}">${ic}</span><span class="${it.ok === false ? "err" : ""}">${esc(lbl)}</span><span class="sm ${it.ok === false ? "err" : "mut"}">${esc(it.note || "")}</span>`;
  }).join("");
  const warns = (gate.pv.warnings || []).length
    ? `<ul class="mg-warn-list">${gate.pv.warnings.map(w => `<li>${esc(w)}</li>`).join("")}</ul>` : "";
  const after = gate.pv.after ? `<div class="rn-state">${esc(gate.pv.after)}</div>` : "";
  return `${rows ? `<div class="steps">${rows}</div>` : ""}${warns}${after}`;
}
function mergeDrawer(sub) {
  const op = fops().op, ops = canOps(), groups = mergeEligibleGroups();
  const opHtml = op?.steps && op.kind === "merge" ? `<div class="card">${opProgress(op)}</div>` : "";
  const g = mergeEnsureDraft(sub, groups), M = MPICK;
  if (!ops) {
    return dHead(`<span class="fav">${icon("sliders")}</span>`, esc(t("admin.fleet_merge_title")), esc(t("admin.fleet_merge_sub")))
      + `<div class="db">${opHtml}<div class="card empty">${esc(t("admin.fleet_merge_ops_only"))}</div></div>`
      + `<footer class="dft"><div class="rn"><button class="btn" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
  }
  if (!g) {
    const emptyCard = opHtml ? "" : `<div class="card empty"><b>${esc(t("admin.fleet_merge_empty_title"))}</b><div class="sm mut" style="margin-top:4px">${esc(t("admin.fleet_merge_empty_desc"))}</div></div>`;
    return dHead(`<span class="fav">${icon("sliders")}</span>`, esc(t("admin.fleet_merge_title")), esc(t("admin.fleet_merge_sub")))
      + `<div class="db">${opHtml}${emptyCard}</div>`
      + `<footer class="dft"><div class="rn"><button class="btn" data-dclose>${esc(t("common.close"))}</button></div></footer>`;
  }
  const poolGroups = M.scopePool ? groups.filter(x => x.pool === M.scopePool) : groups;
  const switcherList = poolGroups.length >= 2 ? poolGroups : groups.length >= 2 ? groups : [];
  let switchHtml = "";
  if (switcherList.length >= 2) {
    const curKey = mergeGroupKey(g);
    if (switcherList.length <= 4) {
      switchHtml = `<div class="wz-pp"><div class="pg-row"><span class="k">${esc(t("admin.fleet_merge_node_lbl"))}</span><div class="pchips">${switcherList.map(it => {
        const k = mergeGroupKey(it), lbl = t("admin.fleet_merge_node_opt", {spec: it.specName, pool: it.pool, n: it.members.length});
        return `<button type="button" class="pchip${k === curKey ? " on" : ""}" data-mgrp="${esc(k)}" ${M.busy ? "disabled" : ""}><span class="pc-t"><b>${esc(lbl)}</b></span></button>`;
      }).join("")}</div></div></div>`;
    } else {
      switchHtml = `<div class="mg-holder-row"><span class="mg-holder-k">${esc(t("admin.fleet_merge_node_lbl"))}</span>${filterMenu({
        key: "merge:group",
        value: curKey,
        active: true,
        open: popIs("menu:fm:merge:group", ""),
        options: switcherList.map(it => ({value: mergeGroupKey(it), label: t("admin.fleet_merge_node_opt", {spec: it.specName, pool: it.pool, n: it.members.length})})),
      })}</div>`;
    }
  }
  const lock = M.busy || !!op?.active, gate = mergeGate(M, g);
  const sumTxt = g.maxGpus
    ? t("admin.fleet_merge_target_cap", {gpus: gate.totalGpus, spec: g.specName, max: g.maxGpus})
    : t("admin.fleet_merge_target_sum", {gpus: gate.totalGpus, spec: g.specName});
  const sumHtml = `<div class="mg-sum${gate.overMax ? " bad" : ""}"><b>${esc(sumTxt)}</b>${gate.overMax ? ` · ${esc(t("admin.fleet_merge_over_max", {gpus: gate.totalGpus, max: g.maxGpus}))}` : ""}</div>`;
  const names = [...new Set([...Object.keys(fops().people || {}), ...g.members.map(x => x.holder), ...(ME?.fleet_person ? [ME.fleet_person] : [])])].sort(byName);
  const personOpts = [{value: "", label: t("admin.fleet_merge_holder_default")}, ...names.map(n => ({value: n, label: n}))];
  const optsHtml = `<div class="mg-opt"><div class="mg-holder-row"><span class="mg-holder-k">${esc(t("admin.fleet_merge_holder_lbl"))}</span>${filterMenu({
    key: "merge:person",
    value: M.person,
    active: !!M.person,
    allLabel: t("admin.fleet_merge_holder_default"),
    open: popIs("menu:fm:merge:person", ""),
    options: personOpts,
  })}<span class="sm mut">${esc(t("admin.fleet_merge_holder_hint"))}</span></div>
    <label class="pop-ck"><input type="checkbox" data-mfb ${M.fallbackSingle ? "checked" : ""} ${lock ? "disabled" : ""}> ${esc(t("admin.fleet_merge_fallback_ck"))}</label></div>`;
  const foot = `<div class="rn"><button type="button" class="btn pri" data-fop="mergego" ${gate.ready && !M.busy ? "" : "disabled"}>${esc(M.busy ? t("admin.fleet_merge_go_busy") : t("admin.fleet_merge_go_btn"))}</button>
    <button type="button" class="btn" data-dclose>${esc(t("common.cancel"))}</button>${gate.why ? `<span class="sm" style="color:${gate.ids.length < 2 || M.pvBusy ? "var(--muted)" : "var(--warn)"}">${esc(gate.why)}</span>` : ""}</div>`;
  return dHead(`<span class="fav">${icon("sliders")}</span>`, esc(t("admin.fleet_merge_title")), esc(`${g.pool} · ${g.specName}`))
    + `<div class="db">${opHtml}${switchHtml}
      ${dSec(esc(t("admin.fleet_merge_sec_sources")), sumHtml + g.members.map(x => mergeSourceRow(x, gate.srcById[x.id], M.ids.has(x.id), lock, M)).join(""))}
      ${dSec(esc(t("admin.fleet_merge_sec_opts")), optsHtml)}
      ${dSec(esc(t("admin.fleet_merge_sec_check")), mergeChecksHtml(M, gate))}</div>
    <footer class="dft">${foot}${fErr()}</footer>`;
}
// 人员：名单里一人一张小卡（看板账号、占着的服务器、近 30 天用量）；点卡片打开这人的详情抽屉，分配一台、改设置都在抽屉里（#15：卡上不放没文字的图标）
const SRCN_KEY = {job: "admin.fops_src_job", default: "admin.fops_src_default", manual: "admin.fops_src_manual", roster: "admin.fops_src_roster"};
const srcnText = k => (SRCN_KEY[k] ? t(SRCN_KEY[k]) : "");
const imgTag = img => { const last = String(img || "").split("/").pop(); return last.split(":")[1] || last; };
function peopleTab() {
  const L = directoryUsers(), people = directoryPeople(L);
  const o = fops(), ppl = o.people || {}, hs = Object.fromEntries((D.fleet?.holders || []).map(h => [h.holder, h])), d = o.defaults || {};
  const current = [...new Set([...peopleOrder(), ...(L?.people || [])])];
  const gone = Object.keys(hs).filter(n => !current.includes(n)).sort(byName);
  const missing = L?.users.filter(u => !people.has(u.fleet_person)) || [];
  const err = ACC.loadError.users || L?.people_error;
  const feedback = accErr(err);
  const repair = missing.length ? `<p class="sm mut">${esc(t("admin.acct_people_missing", {names: missing.map(u => u.fleet_person_error || u.name).join(fopsListSep())}))}</p>` : "";
  const add = D.fleet && !D.fleet.error && canOps() ? `<button class="fc add" data-fop="padd"><span class="plus">+</span><b>${esc(t("admin.acct_people_add"))}</b><span class="sm mut">${esc(t("admin.acct_people_add_sub"))}</span></button>` : "";
  const def = `<div class="pdef sm"><span class="mut">${esc(t("admin.acct_people_default"))}</span><span ${tip(d.image || "")}>${esc(t("admin.fops_col_image"))} <b>${esc(imgTag(d.image) || "—")}</b></span><span>${esc(t("admin.fops_col_run_cmd"))} <code>${esc(d.run_cmd || "—")}</code></span>
      ${canOps() ? personSettingsPop("pdef", "", "default", t("admin.acct_people_edit_default"), "btn mini-btn") : ""}</div>`;
  return `<div class="card"><div class="chd wrap"><b>${esc(t("common.nav_people_short"))}</b>${helpTip("usage_scopes")}<span class="sm mut">${esc(t("admin.acct_people_sub"))}</span></div>
    ${D.fleet && !D.fleet.error ? def : ""}${feedback}${repair}<div class="fwall people-grid">${current.map(n => personCard(n, ppl[n], hs[n], directoryAccount(n, L))).join("")}${add}</div>
    ${gone.length ? `<div class="pmore sm"><span class="mut">${esc(t("admin.acct_people_gone"))}</span>${gone.map(n => `<a class="slc" href="${esc(DH.person(n))}" data-drw="${esc(DH.person(n))}" ${tip(t("admin.acct_people_gone_tip", {servers: hs[n].servers.join(fopsListSep()), hours: hs[n].hours}))}>${esc(n)}</a>`).join("")}</div>` : ""}</div>`;
}
// 人员统计里的状态：服务器的五种，加上主人那边借给别人的时段“借出”（斜纹，算进时间占比，不算进利用率）
const PKS = ["job", "unknown", "keepalive", "idle", "down", "lent"];
const PSN = {
  get job() { return t("member.sh_fsn_job"); },
  get unknown() { return t("member.sh_fsn_unknown"); },
  get keepalive() { return t("member.sh_fsn_keepalive"); },
  get idle() { return t("member.sh_fsn_idle"); },
  get down() { return t("admin.fops_state_down"); },
  get lent() { return t("admin.fops_state_lent"); },
};
const PSC = {...FSC, lent: "color-mix(in srgb, var(--accent) 40%, var(--muted))"};
// 借来、借出的明细（悬停用）：借 DANA 的 15151 58 小时 / 借给 ALICE 58 小时（15151）
const portOf = id => { const x = srvById(id); return x ? (x.mine ? x.id : x.port) : id; };
const lendLines = h => [...(h.borrowed || []).map(b => t("admin.acct_lend_borrowed", {from: b.from, port: portOf(b.id), h: b.h})), ...(h.lent || []).map(b => t("admin.acct_lend_lent", {to: b.to, h: b.h, port: portOf(b.id)}))];
// 人员卡的近 30 天占比条与实验占比
function useBar(h) {
  const f = h.frac, ks = PKS.filter(k => k in f);
  return `<div class="usage-track" ${tip(`${t("admin.acct_use_tip_head", {hours: h.hours})}\n` + ks.filter(k => f[k]).map(k => t("admin.acct_use_item_pct", {state: PSN[k], h: h.h[k], pct: fpct(f[k])})).join("\n") + `\n${t("admin.acct_use_shareable", {h: h.share_h})}` + lendLines(h).map(l => "\n" + l).join(""))}>
    ${fbar(ks.map(k => [f[k], PSC[k], t("admin.acct_use_item_pct", {state: PSN[k], h: h.h[k], pct: fpct(f[k])}), k === "lent" ? "hatch" : ""]), 1)}</div>
    <div class="sm mut usage-caption">${esc(t("admin.acct_use_cap_job", {pct: fpct(f.job ?? 0)}))}</div>`;
}
const slotChip = id => { const x = srvById(id), h = DH.srv(id);
  const stTxt = x ? (x.state ? (x.state === "down" ? t("admin.fops_state_down") : fsnText(x.state)) : t("admin.fops_not_probed")) : "";
  return x ? `<a class="slc" href="${esc(h)}" data-drw="${esc(h)}" ${tip(`${fName(x)}${langResolved() === "en" ? ": " : "："}${stTxt}\n${x.pool || ""}`)}>
    <span class="cdot" style="background:${fDot(x)}"></span><span class="server-caption">${esc(x.mine ? x.id : x.port)} · ${fKind(x)}</span></a>` : `<span class="slc"><span class="server-caption">${esc(id)}</span></span>`; };
// 这人正借着的服务器：虚线框小签「借 DANA · 15151」，点开那台的抽屉
const borrowChips = n => (D.fleet?.servers || []).filter(x => borrowOf(x) && x.borrow.by === n).map(x => { const h = DH.srv(x.id);
  return `<a class="slc lent" href="${esc(h)}" data-drw="${esc(h)}" ${tip(t("admin.acct_borrow_chip_tip", {name: fName(x), who: n, until: x.borrow.until ? t("admin.acct_borrow_chip_until", {ts: ts(x.borrow.until)}) : ""}))}>
    <span class="cdot" style="background:${fDot(x)}"></span><span class="server-caption">${esc(t("admin.acct_borrow_chip_lbl", {holder: x.holder, port: x.port}))}</span></a>`; });
function personCard(n, p, h, u) {
  const d = route().drw, name = n || u.name;
  const isMe = u ? u.name === ME?.name : n === ME?.fleet_person;
  const href = DH.person(n);
  const selected = d?.k === "person" && d.id === n;
  const account = accountCardStatus(u, ACC.users?.roles, !!ACC.users);
  const slots = n ? [...(p?.slots || []).map(slotChip), ...borrowChips(n)] : [];
  const servers = `<span class="pk sm">${esc(t("admin.fops_col_servers"))}</span>` + (slots[0] || `<span class="sm mut">${esc(t("admin.acct_card_none"))}</span>`);
  const more = slots.length > 1 ? `<span class="sm mut nw">${esc(t("admin.acct_card_more_slots", {n: slots.length - 1}))}</span>` : "";
  const usage = h?.n ? useBar(h) : `<span class="sm mut usage-caption">${esc(t("admin.acct_card_no_usage"))}</span>`;
  return `<div class="fc pc people-card${selected ? " sel" : ""}" data-drw="${esc(href)}" tabindex="0" role="button" aria-label="${esc(t("admin.acct_card_aria", {name}))}">
    <div class="fc-hd">${pfav(name)}
      <div class="fc-t"><span class="fc-n"><b ${tip(u && n && u.name !== n ? t("admin.acct_card_tip_acct", {name, acct: u.name}) : name)}>${esc(name)}</b>${isMe ? `<span class="chip">${esc(t("common.nav_me_short"))}</span>` : ""}</span></div>${icon("chev")}</div>${account}
    <div class="slcs">${servers}${more}</div><div class="people-overview">${usage}${n ? personDiskLine(n) : ""}</div></div>`;
}
let PER = {};               // 人员抽屉的近 30 天明细（打开时取，2 分钟内不重取）
async function loadPer(n) {
  PER[n] = {...(PER[n] || {}), busy: true};
  try {
    const r = await api(`fleet/person/${encodeURIComponent(n)}.json`, {cache: "no-store"}, {retry: true});
    if (!r.ok) throw new Error("HTTP " + r.status);
    PER[n] = {d: await r.json(), at: Date.now()};
  } catch (e) { PER[n] = {d: PER[n]?.d, at: Date.now(), err: e.message || String(e)}; }
  render(false);
}
// 近 30 天逐日：每天一根柱，按状态叠起来（一人多台时一天可超过 24 小时）；下面是按服务器的统计
function perHist(pd) {
  if (!pd?.d) return `<div class="empty">${esc(pd?.err ? t("admin.acct_hist_err", {err: pd.err}) : t("member.home_log_loading"))}</div>`;
  const d = pd.d, ks = PKS, tot = v => ks.reduce((s, k) => s + (v.h[k] || 0), 0), mx = Math.max(24, ...d.days.map(tot));
  const cols = d.days.map(v => `<i ${tip(`${tsMD(v.t)}${tot(v) ? "\n" + ks.filter(k => v.h[k]).map(k => t("admin.acct_use_item_h", {state: PSN[k], h: v.h[k]})).join("\n") + (v.util_job != null ? `\n${t("admin.acct_hist_util_tip", {pct: Math.round(v.util_job)})}` : "") : t("admin.acct_hist_no_data")}`)}>${ks.filter(k => v.h[k]).map(k => `<b style="height:${100 * v.h[k] / mx}%;background:${PSC[k]}"></b>`).join("")}</i>`).join("");
  const ax = d.days.map((v, k) => k % 7 === 0 ? `<span style="left:${100 * k / d.days.length}%">${tsMD(v.t)}</span>` : "").join("");
  const rows = d.servers.map(v => { const x = srvById(v.id), host = !x ? (D.hosts || []).find(e => e.id === v.id) : null;
    const cur = x && (v.from ? borrowOf(x) && x.borrow.by === d.name : x.holder === d.name);
    const lend = v.from ? esc(t("admin.acct_hist_from", {from: v.from})) : v.lent ? `<span ${tip((v.lent_to || []).map(b => t("admin.acct_hist_lent_tip", {to: b.to, h: b.h})).join("\n"))}>${esc(t("admin.acct_hist_lent_lbl", {h: v.lent}))}</span>` : "";
    const rowNav = x ? ` class="link" tabindex="0" data-drw="${esc(DH.srv(v.id))}"` : host ? ` class="link" tabindex="0" data-drw="${esc(DH.host(v.id))}"` : "";
    const tag = cur ? "" : host ? ` <span class="sm mut">${esc(t("common.shared_host"))}</span>` : ` <span class="sm mut">${esc(t(!x ? "admin.acct_hist_tag_gone" : v.from ? "admin.acct_hist_tag_returned" : "admin.acct_hist_tag_moved"))}</span>`;
    return `<tr${rowNav}><td class="nw"><b>${esc(v.id)}</b>${tag}</td>
      <td class="sm nw">${tsMD(v.first)} – ${tsMD(v.last)}</td><td class="sm nw">${lend}</td><td class="r" data-label="${esc(t("member.dir_usg_col_data"))}">${esc(t("admin.acct_hist_hours", {h: v.hours}))}</td><td class="r" data-label="${esc(t("member.dir_usg_col_job"))}">${fpct(v.frac?.job)}</td><td class="r" data-label="${esc(t("member.dir_usg_col_ka"))}">${fpct(v.frac?.keepalive)}</td><td class="r" data-label="${esc(t("member.dir_usg_col_util"))}">${v.util_job != null ? Math.round(v.util_job) + "%" : "—"}</td></tr>`; }).join("");
  const lg = d.total?.frac?.lent ? `<span><span class="dot hatch" style="background:${PSC.lent}"></span>${esc(t("admin.fops_state_lent"))}</span>` : "";
  return `<div class="sm" style="margin-bottom:8px">${fSum(d.total)}${(d.total?.n && lendLines(d.total).length) ? ` · ${esc(lendLines(d.total).join(fopsListSep()))}` : ""}</div><div class="dbars" style="--mx:${mx}">${cols}</div><div class="hax">${ax}</div>${fLegend(lg)}
    ${rows ? `<div class="scroll" style="margin-top:8px"><table class="usgtbl"><tr class="m-hd"><th>${esc(t("admin.fops_col_server"))}</th><th>${esc(t("admin.acct_hist_col_days"))}</th><th>${esc(t("admin.acct_hist_col_lend"))}</th><th class="r">${esc(t("member.dir_usg_col_data"))}</th><th class="r">${esc(t("member.dir_usg_col_job"))}</th><th class="r">${esc(t("member.dir_usg_col_ka"))}</th><th class="r">${esc(t("admin.acct_hist_col_util_job"))}</th></tr>${rows}</table></div>` : ""}`;
}
function directoryDrawer(d) {
  const n = d.id, L = directoryUsers(), people = directoryPeople(L);
  if (n === "+") return D.fleet && !D.fleet.error && canOps() ? newPersonDrawer() : "";
  const u = people.has(n) ? directoryAccount(n, L) : null;
  const usage = !u || d.section !== "account";
  const p = fops().people?.[n] || (L?.people?.includes(n) ? {slots: []} : null);
  const info = u ? t("member.dir_board_account_named", {name: u.name}) : "";       // 账号的事在标题下单独一行写明是看板账号（#15）
  const status = u
    ? `<div class="directory-status sm"><span class="mut">${esc([info, roleDisplayName(u.role, L.roles?.[u.role])].filter(Boolean).join(" · "))}</span>${accStatus(u)}</div>`
    : "";
  const paths = [DH.person(n) + "/account", DH.person(n)];
  const tabs = u && n ? `<nav class="ftabs drawer-tabs" aria-label="${esc(t("member.dir_tabs_aria"))}">${[t("member.dir_tab_account"), t("member.dir_tab_usage")].map((label, i) =>
    `<a class="ftab${i === Number(Boolean(usage)) ? " on" : ""}" href="${esc(paths[i])}"${i === Number(Boolean(usage)) ? ' aria-current="page"' : ""}>${esc(label)}</a>`).join("")}</nav>` : "";
  if (d.section === "account" && !u && !L && ACC.load.users) {
    return dHead(pfav(n), esc(n), "") + `<div class="db"><div class="empty">${esc(t("member.dir_loading_account"))}</div></div>`;
  }
  const error = ME?.scopes.includes("admin") && ACC.loadError.users;
  const linkError = accErr(error);
  const right = dNav(peopleOrder(), n);
  const isMe = u ? u.name === ME?.name : n === ME?.fleet_person;
  // 开通后账号刷新可能已经合卡，设置码仍留在发起的人员抽屉。
  const setup = n && ACC.show?.subject === n ? accShow("code", "onboard") : "";
  const openAccount = setup || (L?.person_choices?.includes(n) && !u
    ? `<div class="row wrap"><span class="sm mut">${esc(t("member.dir_not_created"))}</span>${onboardPop(n)}</div>` : "");
  const onboard = openAccount ? dSec(t("member.dir_board_account"), openAccount) : "";
  return dHead(pfav(n), esc(n), "", right,
    isMe ? `<span class="chip">${esc(t("member.dir_me"))}</span>` : "", status) + tabs + `<div class="db">${linkError}${!usage && u.fleet_person_error ? `<p class="rn-err">${esc(u.fleet_person_error)}</p>` : ""}${onboard}${usage ? (D.fleet && !D.fleet.error ? personSections(n, p, u) : dSec(t("member.dir_tab_usage"), `<p class="sm mut">${esc(t("member.dir_no_fleet_data"))}</p>`)) : accountSections(u, L)}</div>`;
}
function personSections(n, p, u) {
  const hasAccount = !!u;
  const pd = PER[n];
  if (LIVE && (!pd || (!pd.busy && Date.now() - pd.at > 120000))) setTimeout(() => loadPer(n));
  let s = fErr();
  const rows = (p?.slots || []).map(id => { const x = srvById(id), hh = DH.srv(id);
    if (!x) return `<div class="drow"><b>${esc(id)}</b></div>`;
    const U = fUtil(x), a = x.sample || {}, vr = [a.vram_real, a.vram_total];
    return `<div class="drow" data-drw="${esc(hh)}" tabindex="0" role="button"><span class="cdot" style="background:${fDot(x)}"></span><b>${esc(x.id)}</b>
      <span class="sm mut">${fKind(x)}</span>${fBusy(x) || fBadge(x)}<span class="sp"></span>
      <span class="sm num">GPU ${U.big} · ${vr[1] ? `${mb2g(vr[0])} / ${mb2g(vr[1])} GiB` : "—"}</span>${icon("chev")}</div>`; });
  const borrowed = borrowChips(n);
  const give = p && canOps() ? `<span class="sp"></span>${givePop(n, "drawer")}` : "";
  s += dSec(esc(t("admin.fops_col_servers")), (rows.length ? `<div class="drows">${rows.join("")}</div>` : "")
    + (borrowed.length ? `<div class="slcs">${borrowed.join("")}</div>` : "")
    + (!rows.length && !borrowed.length ? `<div class="empty">${esc(t("admin.acct_sec_empty_srvs"))}</div>` : ""), give);
  s += dSec(esc(t("admin.acct_sec_30d")), perHist(pd), `${helpTip("usage_scopes")}<span class="sm mut">${esc(t("admin.acct_sec_30d_sub"))}</span>`);
  const dkDom = diskActiveDomainId(D.disk);
  const dkK = diskDetailData(dkDom);
  const dk = diskOf(n, dkK);
  if (dk || p) {
    const dkHrefDom = dkK?.domain_id || (dkK ? dkDom : diskDefaultDomainId(D.disk));
    const dkSummary = dk
      ? (dk.t0 == null ? esc(t("member.home_res_wd_pending")) : `${esc(t("admin.acct_disk_used"))}<b>${GB(dk.b)} GiB</b>${esc(t("admin.acct_disk_cold", {cold: GB(dk.cold)}))}${dk.limit ? esc(t("admin.acct_disk_lim", {lim: dk.limit})) : ""}${dk.over ? ` <span class="badge b-bad tag-sm">${esc(t("disk.over_limit_badge"))}</span>` : ""}${heatTag(diskHeat(dk, burstOf(n, dkK), dkK))}`)
      : `<span class="mut">${esc(t("admin.acct_disk_empty"))}</span>`;
    s += dSec(esc(t("common.nav_disk")), `<div class="row wrap" style="gap:8px;align-items:center"><span class="sm">${dkSummary}</span><span class="sp"></span><button type="button" class="btn mini-btn" data-drw="${esc(DH.disk(n, dkHrefDom))}">${esc(t("disk.drive_strip_open"))}</button></div>`, "", "pdisk");
  }
  s += dSec(esc(t("member.home_rec_events_tab")), recSlice({who: n}, 15, t("admin.acct_ev_empty", {name: n})),
    u ? `<a class="btn mini-btn" href="${esc(logHref({cat: "notify", to: u.name}))}">${esc(t("member.acct_sec_push_log"))}</a>` : "");
  if (p) s += dSec(esc(t("common.settings")), kvHtml([
      [t("admin.fops_col_image"), p.image ? `<code>${esc(p.image)}</code> <span class="sm mut">${esc(srcnText(p.src))}</span>` : `<span style="color:var(--warn)">${esc(t("admin.acct_set_no_img"))}</span>`],
      [t("admin.fops_col_run_cmd"), p.run_cmd ? `<code>${esc(p.run_cmd)}</code>` : "—"], [t("admin.fops_col_note"), esc(p.note || "—")]])
    + (canOps() ? `<div class="rn">${personSettingsPop("pedit", n, "drawer", t("admin.acct_set_edit"))}${p.slots.length || hasAccount ? "" : personSettingsPop("pdel", n, "drawer", t("admin.acct_set_del"))}</div>` : ""),
    `<span class="sm mut">${esc(t("admin.acct_set_sub"))}</span>`, "pset");
  return s;
}
function newPersonDrawer() {
  if (!FPED?.isNew) { const d = fops().defaults || {}; FPED = {name: "", image: d.image || "", run_cmd: d.run_cmd || "", note: "", isNew: true}; }
  return dHead(`<span class="fav">+</span>`, esc(t("admin.acct_people_add")), esc(t("admin.acct_new_person_sub"))) + `<div class="db">${dSec(esc(t("common.settings")), personForm(), `<span class="sm mut">${esc(t("admin.acct_set_sub"))}</span>`, "pset")}</div>`;
}
// 添加和修改人员共用字段；独立添加抽屉与按钮旁浮窗各自管理草稿。
function personFields(draft, fresh, defaults = false) {
  const inp = (id, k, ph) => `<input id="${id}" class="fld-in wide" value="${esc(draft[k])}" placeholder="${esc(ph)}" autocomplete="off" spellcheck="false">`;
  return `<div class="pform">${fresh ? `<label for="fpname">${esc(t("admin.acct_fld_name"))}</label>${inp("fpname", "name", t("admin.acct_fld_name_ph"))}` : ""}
    <label for="fpimg">${esc(t("admin.fops_col_image"))}</label>${inp("fpimg", "image", t("admin.acct_fld_img_ph"))}
    <label for="fpcmd">${esc(t("admin.fops_col_run_cmd"))}</label>${inp("fpcmd", "run_cmd", t("admin.acct_fld_cmd_ph"))}
    ${defaults ? "" : `<label for="fpnote">${esc(t("admin.fops_col_note"))}</label>${inp("fpnote", "note", t("admin.acct_fld_note_ph"))}`}</div>`;
}
function personForm() {
  return personFields(FPED, true) + `<div class="rn">${fopBtn("psave", esc(t("common.save")), "pri")}${fopBtn("pcancel", esc(t("common.cancel")))}</div>
    ${FPED.err ? `<div class="rn-err">${esc(FPED.err)}</div>` : ""}`;
}
const personTrigger = (act, name, place) => `${act}-${place}-${name}`;
function personSettingsPop(act, n, place, label, cls = act === "pdel" ? "btn danger" : "btn") {
  const open = popIs(act, n) && POP.place === place, remove = act === "pdel";
  const btn = `<button class="${cls}" id="${esc(personTrigger(act, n, place))}"
    data-fop="${act}" data-name="${esc(n)}" data-place="${place}" aria-haspopup="dialog" aria-expanded="${open}">${esc(label)}</button>`;
  if (!open) return popConfirm(btn, false);
  const body = (remove ? `<p>${esc(t("admin.acct_del_confirm", {name: n}))}</p>` : personFields(POP.draft, false, act === "pdef"))
    + (POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "");
  const go = `<button class="btn pri${remove ? " dz" : ""}" data-fop="person-pop-save" ${POP.busy ? "disabled" : ""}>${esc(remove ? t("admin.acct_set_del") : t("common.save"))}</button>`;
  return popConfirm(btn, true, body, go, !remove);
}
function givePop(n, place) {
  const open = popIs("pgive", n) && POP.place === place;
  const btn = `<button class="btn" id="${esc(personTrigger("pgive", n, place))}"
    data-fop="pgive" data-name="${esc(n)}" data-place="${place}" aria-haspopup="dialog" aria-expanded="${open}"
    ${fops().op?.active ? "disabled" : ""}>${icon("server")}${esc(t("admin.acct_give_btn"))}</button>`;
  return popConfirm(btn, open, open ? givePicker(n) : "", "", true);
}
// 分配一台：先挑一台（在用的换人、池里还有空就开新的），点了打开那台的抽屉，向导里人已选好
function givePicker(n) {
  const dis = fops().op?.active ? "disabled" : "";
  const b = (attrs, av, t, sub, dot) => `<button class="pchip" data-fop="wiz" data-name="${esc(n)}" ${attrs} ${dis}><span class="fav sm">${av}${dot ? `<span class="cdot" style="background:${dot}"></span>` : ""}</span><span class="pc-t"><b>${t}</b><span>${sub}</span></span></button>`;
  const rows = fPools().map(([p, priv]) => {
    const bs = poolMembers(p).map(x => {
      if (x.holder === n || x.state === "down") return "";
      const stTxt = x.state ? (x.state === "down" ? t("admin.fops_state_down") : fsnText(x.state)) : t("admin.fops_not_probed");
      return b(`data-kind="swap" data-id="${esc(x.id)}"`, esc(pabbr(x.holder)), esc(x.holder), `${esc(x.mine ? t("admin.acct_give_self_sub", {id: x.id}) : x.port)} · ${esc(stTxt)}`, fDot(x));
    });
    const open = poolOpenState(p, priv);
    if (open.canOpen) bs.push(b(`data-kind="open" data-pool="${esc(p)}"`, "+", esc(t("member.sh_db_new")), esc(open.canCards == null ? t("admin.acct_give_port_auto") : t("admin.acct_give_can_open", {n: open.canCards}))));
    return bs.join("") ? `<div class="pg-row"><span class="k" ${tip(p || t("admin.acct_give_no_pool"))}>${esc(t(priv ? "admin.fops_pool_private" : "admin.fops_pool_public"))}</span><div class="pchips">${bs.join("")}</div></div>` : "";
  }).join("");
  return `<div class="wz-q">${esc(t("admin.acct_give_q", {name: n}))}<span class="sm mut">${esc(t("admin.acct_give_q_sub", {name: n}))}</span></div>
    <div class="wz-pp">${rows || `<div class="sm mut">${esc(t("admin.acct_give_empty"))}</div>`}</div>`;
}
// 服务器卡标题行上的一段（#1109 精简）：仅展示最近核对时间与平台在线/异常状态，重连与退出收进「更多 ▾」与「自动运维」
function syncLine() {
  const o = fops(), pf = o.platform, ss = o.session || {}, bad = (pf?.issues || []).length;
  const partial = !!pf?.partial, rl = reloginState(ss);
  const pfTs = safeTs(pf?.t), poolsTs = safeTs(o.pools_t);
  const left = pf && pfTs
    ? `<span ${tip(poolsTs ? (bad || partial ? t("admin.scm_sync_pools_ts", {ts: poolsTs}) : t("admin.scm_sync_pools_ok", {ts: poolsTs})) : (bad || partial ? "" : t("admin.scm_sync_all_ok")))}>${esc(t("admin.scm_sync_at", {ts: pfTs}))}</span>`
    : esc(t("admin.scm_sync_never"));
  const parts = [left];
  if (bad) parts.push(`<span style="color:var(--bad)">${esc(t("admin.scm_sync_issues", {n: bad}))}</span>`);
  if (partial) {
    parts.push(`<span${bad ? "" : ' style="color:var(--warn)"'} ${tip(t(bad ? "admin.scm_sync_partial_tip" : "admin.scm_sync_partial_ok_tip"))}>${esc(t("admin.scm_sync_partial"))}</span>`);
  }
  if (canOps()) {
    if (rl === "tripped") parts.push(`<span style="color:var(--bad)" ${tip(ss.tripped_why || t("admin.scm_sync_tripped_why"))}>${esc(t("admin.scm_sync_tripped"))}</span>`);
    else if (rl === "backoff") parts.push(`<span style="color:var(--warn)" ${tip(reloginBackoffText(ss))}>${esc(reloginBackoffText(ss, {short: true}))}</span>`);
    else if (rl === "cooldown") parts.push(`<span style="color:var(--warn)" ${tip(ss.cooldown_why || t("admin.scm_sync_cooldown_why"))}>${esc(t("admin.scm_sync_cooldown"))}</span>`);
    else if (ss.logged_in) parts.push(esc(t("common.online")));
    else if (rl === "manual_logout") parts.push(`<span style="color:var(--warn)">${esc(t("admin.scm_sync_logged_out"))}</span>`);
    else parts.push(`<span style="color:var(--warn)">${esc(t("admin.scm_sync_not_logged_in"))}</span>`);
  }
  return `<span class="sm mut">${parts.join(" · ")}</span>`;
}
// 组内统一「自动运维」模块（#338/#1109）：整合保活守护（POST /fleet/op/guard）、自动续租与平台异常停机自动拉起（POST /fleet/op/auto_config）
let GDERR = null, GDPEND = {}, GDDRAFT = null;           // GDPEND：拨了还没存好的开关（id → 开或关）；GDDRAFT：守护时间草稿 {idle_min, watch_min, busy, err, msg}
const gdVal = k => GDDRAFT && k in GDDRAFT ? GDDRAFT[k] : fops().guard?.[k];
const gdLimits = () => ({idle_min: [Math.floor((D.fleet?.interval || 600) / 60), 1440], watch_min: [0, 60]});
const GD_IN = {idle_min: ["gdidle", "admin.fops_gd_idle_label"], watch_min: ["gdwatch", "admin.fops_gd_watch_label"]};
function gdEnsureDraft() {
  const g = fops().guard || {};
  if (!GDDRAFT) GDDRAFT = {idle_min: g.idle_min, watch_min: g.watch_min, busy: false, err: null, msg: null};
  else {
    if (!("idle_min" in GDDRAFT)) GDDRAFT.idle_min = g.idle_min;
    if (!("watch_min" in GDDRAFT)) GDDRAFT.watch_min = g.watch_min;
    GDDRAFT.msg = null;
  }
}
function gdCheck() {
  const body = {}, bad = [], current = fops().guard;
  let changed = false;
  for (const [k, [lo, hi]] of Object.entries(gdLimits())) {
    const raw = gdVal(k), value = Number(raw);
    if (raw == null || String(raw).trim() === "" || !Number.isInteger(value) || value < lo || value > hi) { bad.push(k); continue; }
    body[k] = value;
    changed ||= value !== Number(current?.[k]);
  }
  return {bad, body: !bad.length && changed ? body : null};
}
const gdHint = bad => bad.map(k => t("admin.fops_gd_hint_item", {label: t(GD_IN[k][1]), lo: gdLimits()[k][0], hi: gdLimits()[k][1]})).join(fopsSemiSep());
const gdPayload = () => !GDDRAFT?.busy && !ACFG?.busy && canOps() ? gdCheck().body : null;
const autoAnyBusy = () => !!(ACFG?.busy || GDDRAFT?.busy);
const autoAnyDraft = () => !!(ACFG?.draft || (GDDRAFT && ("idle_min" in GDDRAFT || "watch_min" in GDDRAFT)));
const autoAnyPayload = () => {
  if (autoAnyBusy() || !canOps()) return false;
  const ac = autoCheck(), gd = gdCheck();
  return !ac.bad.length && !gd.bad.length && !!(ac.body || gd.body);
};
async function gdSet(body) {
  GDERR = null;
  if (body.id) { GDPEND[body.id] = body.on; render(false); }
  try { await fleetPost("guard", body); await collectNow(true); }
  catch (e) { GDERR = e.message || String(e); }
  delete GDPEND[body.id];
  render(false);
  if (body.id && document.activeElement === document.body) document.querySelector(`[data-gd="${CSS.escape(body.id)}"]`)?.focus({preventScroll: true});
}
let ACFG = null;          // 自动续登、自动续租与异常停机自动拉起草稿 {draft, busy, err, msg}
const AUTO_NUMS = {
  auto_relogin_lead_h: {id: "ac-rll", lo: 1, hi: 24, step: "any", labelKey: "admin.fops_ac_rll", unitKey: "admin.fops_unit_h"},
  auto_relogin_cool_min: {id: "ac-rlc", lo: 5, hi: 240, step: "1", labelKey: "admin.fops_ac_rlc", unitKey: "admin.fops_unit_min"},
  auto_renew_h: {id: "ac-rwh", lo: 1, hi: 72, step: "any", labelKey: "admin.fops_ac_rwh", unitKey: "admin.fops_unit_h"},
  auto_renew_drain_h: {id: "ac-rdh", lo: 0.5, hi: 12, step: "any", labelKey: "admin.fops_ac_rdh", unitKey: "admin.fops_unit_h"},
  force_warn_min: {id: "ac-fwm", lo: 0, hi: 360, step: "1", labelKey: "admin.fops_ac_fwm", unitKey: "admin.fops_unit_min"},
  grace_stop_min: {id: "ac-gsm", lo: 0, hi: 360, step: "1", labelKey: "admin.fops_ac_gsm", unitKey: "admin.fops_unit_min"},
  force_renew_min: {id: "ac-frm", lo: 0, hi: 180, step: "1", labelKey: "admin.fops_ac_frm", unitKey: "admin.fops_unit_min"},
  auto_recover_min: {id: "ac-rcm", lo: 1, hi: 60, step: "1", labelKey: "admin.fops_ac_rcm", unitKey: "admin.fops_unit_min"},
  auto_recover_cool_min: {id: "ac-rcc", lo: 5, hi: 240, step: "1", labelKey: "admin.fops_ac_rcc", unitKey: "admin.fops_unit_min"},
};
function autoCur() {
  const o = fops(), rl = o.auto_relogin || {}, ss = o.session || {}, ar = o.auto_renew || {}, rec = o.auto_recover || {};
  return {
    auto_relogin: rl.enabled !== undefined ? !!rl.enabled : ss.auto_relogin !== false,
    auto_relogin_lead_h: rl.lead_h ?? ss.lead_h ?? 12,
    auto_relogin_cool_min: rl.cool_min ?? ss.cool_min ?? 30,
    pool_auto_renew: ar.pool_enabled !== false,
    auto_renew: !!ar.enabled,
    auto_renew_h: ar.window_h ?? 24,
    auto_renew_drain_h: ar.drain_h ?? 2,
    force_warn_min: ar.force_warn_min ?? 60,
    grace_stop_min: ar.grace_stop_min ?? 40,
    force_renew_min: ar.force_renew_min ?? 30,
    auto_renew_ignore_mine_lw: !!ar.ignore_mine_lw,
    auto_recover: !!rec.enabled,
    auto_recover_min: rec.down_min ?? 3,
    auto_recover_cool_min: rec.cool_min ?? 30,
  };
}
const autoDraft = () => ACFG?.draft || autoCur();
function autoEnsureDraft() {
  if (!ACFG) ACFG = {draft: autoCur(), busy: false, err: null, msg: null};
  else { if (!ACFG.draft) ACFG.draft = autoCur(); ACFG.msg = null; }
}
function autoCheck() {
  const cur = autoCur(), dr = autoDraft();
  const body = {
    auto_relogin: !!dr.auto_relogin,
    pool_auto_renew: !!dr.pool_auto_renew,
    auto_renew: !!dr.auto_renew,
    auto_renew_ignore_mine_lw: !!dr.auto_renew_ignore_mine_lw,
    auto_recover: !!dr.auto_recover,
  }, bad = [], errs = [];
  let changed = body.auto_relogin !== cur.auto_relogin
    || body.pool_auto_renew !== cur.pool_auto_renew
    || body.auto_renew !== cur.auto_renew
    || body.auto_renew_ignore_mine_lw !== cur.auto_renew_ignore_mine_lw
    || body.auto_recover !== cur.auto_recover;
  for (const [k, m] of Object.entries(AUTO_NUMS)) {
    const raw = dr[k], v = finiteNum(raw);
    if (raw == null || String(raw).trim() === "" || v == null || v < m.lo || v > m.hi) {
      bad.push(k);
      errs.push(t("admin.fops_ac_range_err", {label: t(m.labelKey), lo: m.lo, hi: m.hi, unit: t(m.unitKey)}));
      continue;
    }
    body[k] = v;
    changed ||= v !== Number(cur[k]);
  }
  if (!bad.includes("force_warn_min") && !bad.includes("force_renew_min") && body.force_renew_min > body.force_warn_min) {
    bad.push("force_renew_min");
    errs.push(t("admin.fops_ac_err_frm_gt_fwm"));
  }
  if (!bad.includes("grace_stop_min") && body.grace_stop_min > 0) {
    if (!bad.includes("force_renew_min") && body.grace_stop_min < body.force_renew_min) {
      bad.push("grace_stop_min");
      errs.push(t("admin.fops_ac_err_gsm_lt_frm"));
    } else if (!bad.includes("force_warn_min") && body.force_warn_min > 0 && body.grace_stop_min > body.force_warn_min) {
      bad.push("grace_stop_min");
      errs.push(t("admin.fops_ac_err_gsm_gt_fwm"));
    } else if (!bad.includes("auto_renew_h") && body.grace_stop_min > body.auto_renew_h * 60) {
      bad.push("grace_stop_min");
      errs.push(t("admin.fops_ac_err_gsm_gt_rwh"));
    }
  }
  if (!bad.includes("auto_renew_drain_h") && !bad.includes("auto_renew_h") && body.auto_renew_drain_h > body.auto_renew_h) {
    bad.push("auto_renew_drain_h");
    errs.push(t("admin.fops_ac_err_rdh_gt_rwh"));
  }
  return {bad, errs, body: !bad.length && changed ? body : null};
}
const autoPayload = () => !ACFG?.busy && !GDDRAFT?.busy && canOps() ? autoCheck().body : null;
function autoSyncSave() {
  const {bad, errs} = autoCheck(), gd = gdCheck(), hint = document.querySelector("[data-achint]");
  const allErrs = [...errs, ...(gd.bad.length ? [gdHint(gd.bad)] : [])];
  document.querySelector("[data-acsave]")?.toggleAttribute("disabled", !autoAnyPayload());
  document.querySelector("[data-acreset]")?.toggleAttribute("disabled", !autoAnyDraft() || autoAnyBusy());
  if (hint) { hint.textContent = allErrs.join(fopsSemiSep()); hint.hidden = !allErrs.length; }
  for (const [k, m] of Object.entries(AUTO_NUMS)) document.getElementById(m.id)?.setAttribute("aria-invalid", String(bad.includes(k)));
  const gdh = document.querySelector("[data-gdhint]");
  if (gdh) { gdh.textContent = gdHint(gd.bad); gdh.hidden = !gd.bad.length; }
  for (const [k, [id]] of Object.entries(GD_IN)) document.getElementById(id)?.setAttribute("aria-invalid", String(gd.bad.includes(k)));
}
function autoReset() {
  if (autoAnyBusy()) return;
  ACFG = null;
  GDDRAFT = null;
  render(false);
}
async function autoSave() {
  const ac = autoCheck(), gd = gdCheck();
  if (ac.bad.length || gd.bad.length) {
    autoSyncSave();
    const firstId = ac.bad.length ? AUTO_NUMS[ac.bad[0]].id : GD_IN[gd.bad[0]][0];
    document.getElementById(firstId)?.focus({preventScroll: true});
    return;
  }
  const acBody = !autoAnyBusy() && canOps() ? ac.body : null;
  const gdBody = !autoAnyBusy() && canOps() ? gd.body : null;
  if (!acBody && !gdBody) return;
  autoEnsureDraft();
  const state = ACFG;
  if (gdBody) { gdEnsureDraft(); GDDRAFT.busy = true; GDDRAFT.err = null; GDDRAFT.msg = null; }
  document.activeElement?.blur();
  state.busy = true; state.err = null; state.msg = null; render(false);
  let acOk = false, gdOk = false, acErr = null, gdErr = null;
  if (acBody) {
    try { OPS = await fleetPost("auto_config", acBody); acOk = true; }
    catch (e) { acErr = e.message || String(e); }
  }
  if (gdBody) {
    try { OPS = await fleetPost("guard", gdBody); gdOk = true; }
    catch (e) { gdErr = e.message || String(e); }
  }
  if (acOk && ACFG === state) state.draft = null;
  if (gdOk && GDDRAFT) GDDRAFT = null;
  if (ACFG === state) state.busy = false;
  if (GDDRAFT) GDDRAFT.busy = false;
  if (!acErr && !gdErr) {
    if (ACFG === state) ACFG = {draft: null, busy: false, err: null, msg: t("admin.fops_ac_saved")};
  } else {
    if (gdErr && GDDRAFT) GDDRAFT.err = gdErr;
    if (ACFG === state) {
      if (acOk && gdErr) { state.msg = t("admin.fops_ac_saved"); state.err = t("admin.fops_ac_saved_gd_fail", {err: gdErr}); }
      else if (gdOk && acErr) { state.msg = t("admin.fops_gd_saved"); state.err = t("admin.fops_gd_saved_ac_fail", {err: acErr}); }
      else if (acErr && gdErr) state.err = t("admin.fops_ac_both_fail", {ac: acErr, gd: gdErr});
      else state.err = acErr || gdErr;
    }
  }
  if (acOk || gdOk) await collectNow(true);
  render(false);
}
let AO_REC_OPEN = false;
let AO_FOLDS = {relogin: false, guard: false, renew: false, recover: false};
function autoOpsLeave() {
  GDERR = null;
  FERR = null;
  AO_REC_OPEN = false;
  AO_FOLDS = {relogin: false, guard: false, renew: false, recover: false};
  if (GDDRAFT && !GDDRAFT.busy) GDDRAFT = null;
  if (ACFG && !ACFG.busy) ACFG = null;
}
// 平台服务器页顶栏「更多 ▾」动作菜单（#1109）：收纳与平台核对、池余量、自动运维与平台重连/退出；子项异常点自动透传到触发按钮
function scmMoreMenu() {
  if (!D.fleet || D.fleet.error || (LIVE && ME && !ME.admin)) return "";
  const o = fops(), ss = o.session || {}, cur = autoCur(), ops = canOps();
  const gdOn = (D.fleet.servers || []).filter(x => x.guard?.on).length;
  const rl = reloginState(ss, cur.auto_relogin);
  const aoDot = rl === "tripped" ? "var(--bad)" : (rl === "backoff" || rl === "cooldown") ? "var(--warn)" : "";
  const disOp = !!o.op?.active, disRconn = disOp || RCONN_BUSY;
  const items = [];
  if (ops) {
    items.push({
      id: "fleet-sync",
      label: t("admin.scm_more_sync"),
      sub: t("admin.scm_more_sync_sub"),
      ico: "cloud",
      disabled: disOp,
      attrs: 'data-fop="sync"',
      tip: t("admin.scm_more_sync_tip"),
    });
  }
  items.push({
    id: "fleet-pools",
    label: t("admin.scm_more_pools"),
    sub: safeTs(o.pools_t) ? t("admin.scm_more_pools_ts", {ts: safeTs(o.pools_t)}) : t("admin.scm_more_pools_sub"),
    ico: "server",
    attrs: 'data-fop="pools"',
    tip: t("admin.scm_more_pools_tip"),
  });
  items.push({
    id: "auto-ops-fleet",
    label: t("member.sh_db_auto"),
    sub: t("admin.scm_more_auto_sub", {n: gdOn}),
    ico: "shield",
    drw: DH.auto(),
    dot: aoDot,
    tip: t("admin.scm_more_auto_tip"),
  });
  if (ops) {
    items.push({sep: true});
    const abnormal = rl === "tripped" || rl === "backoff" || rl === "cooldown" || rl === "manual_logout" || !ss.logged_in;
    items.push({
      label: RCONN_BUSY ? t("common.app_reconnecting") : abnormal ? t("common.app_reconnect") : t("admin.scm_more_relogin_refresh"),
      sub: abnormal ? (rl === "tripped" ? t("admin.scm_more_relogin_clear_sub") : t("admin.scm_more_relogin_sub")) : t("admin.scm_more_relogin_ok_sub"),
      ico: "renew",
      dot: rl === "tripped" ? "var(--bad)" : abnormal ? "var(--warn)" : "",
      disabled: disRconn,
      attrs: 'data-fop="reconnect"',
      tip: t("admin.scm_more_relogin_tip"),
    });
    if (ss.logged_in) {
      items.push({
        label: t("admin.scm_more_logout"),
        sub: t("admin.scm_more_logout_sub"),
        ico: "power",
        danger: true,
        disabled: disOp,
        attrs: 'data-fop="logout"',
        tip: t("admin.scm_more_logout_tip"),
      });
    }
  }
  const subPops = [
    poolsPopSpec(),
    {
      open: popIs("sync", "") && !!POP?.err,
      keep: false,
      body: () => `<div class="rn-err">${esc(POP?.err || "")}</div>`,
      go: "",
    },
  ];
  return popMenu("scm-more", "", {
    id: "fleet-more",
    label: t("common.nav_more"),
    ariaLabel: t("admin.scm_more_aria"),
  }, items, {subPops});
}
function autoOpsDrawer() {
  const F = D.fleet;
  if (!F || F.error || (LIVE && ME && !ME.admin)) return "";
  const ops = canOps(), dis = ops ? "" : "disabled", iv = Math.round((F.interval || 600) / 60);
  const cur = autoCur(), dr = autoDraft(), ss = fops().session || {};
  const gdOn = F.servers.filter(x => x.guard?.on).length;
  const limits = gdLimits(), gdRes = gdCheck(), gdBad = gdRes.bad;
  const acRes = autoCheck(), acBad = acRes.bad, acErrs = acRes.errs;
  const allErrs = [...acErrs, ...(gdBad.length ? [gdHint(gdBad)] : [])];
  const anyDirty = k => {
    const ks = {
      relogin: ["auto_relogin_lead_h", "auto_relogin_cool_min"],
      renew: ["auto_renew_h", "auto_renew_drain_h", "force_warn_min", "grace_stop_min", "force_renew_min"],
      recover: ["auto_recover_min", "auto_recover_cool_min"],
    }[k] || [];
    if (k === "guard") return gdBad.length > 0 || !!gdRes.body || !!GDDRAFT?.err;
    if (ks.some(x => acBad.includes(x) || String(dr[x]) !== String(cur[x]))) return true;
    if (k === "renew" && !!dr.auto_renew_ignore_mine_lw !== !!cur.auto_renew_ignore_mine_lw) return true;
    return false;
  };
  const foldOpen = k => !!(AO_FOLDS[k] || anyDirty(k));
  const gdNum = (id, name, k) => {
    const [lo, hi] = limits[k];
    return `<label for="${id}">${name}<input id="${id}" class="fld-in ao-in" type="number" inputmode="numeric" min="${lo}" max="${hi}" step="1" value="${esc(gdVal(k) ?? "")}" aria-invalid="${gdBad.includes(k)}" aria-describedby="gdhint"${!ops || autoAnyBusy() ? " disabled" : ""}></label>`;
  };
  const acNum = k => {
    const m = AUTO_NUMS[k], lbl = t(m.labelKey), unit = t(m.unitKey);
    return `<label for="${m.id}">${esc(t("admin.fops_ao_unit_lbl", {label: lbl, unit}))}<input id="${m.id}" class="fld-in ao-in" type="number" inputmode="decimal" min="${m.lo}" max="${m.hi}" step="${m.step}" data-acnum="${k}" value="${esc(dr[k] ?? "")}" aria-invalid="${acBad.includes(k)}" aria-describedby="achint"${!ops || autoAnyBusy() ? " disabled" : ""}></label>`;
  };
  const acSw = (k, title, sub) => `<div class="ao-sec-hd"><div><b>${esc(title)}</b><div class="sm mut">${esc(sub)}</div></div>
    <label class="sw"><input type="checkbox" role="switch" data-acsw="${k}" ${dr[k] ? "checked" : ""}${!ops || autoAnyBusy() ? " disabled" : ""} aria-label="${esc(title)}"><i></i></label></div>`;
  const rlState = reloginState(ss, cur.auto_relogin);
  const rlTripped = rlState === "tripped", rlBackoff = rlState === "backoff", rlCool = rlState === "cooldown", rlManualOut = rlState === "manual_logout";
  const bo = rlBackoff ? reloginBackoffInfo(ss) : null;
  const rlOnline = !!(ss.logged_in && ss.state !== "expired" && !rlTripped && !rlBackoff && !rlCool && !rlManualOut);
  const rlAbnormal = rlTripped || rlBackoff || rlCool || rlManualOut;
  const rlBadgeCls = rlTripped ? "b-bad" : "b-warn";
  const rlBadgeTxt = rlTripped ? t("admin.fops_ao_badge_tripped")
    : rlBackoff ? (bo ? t("admin.fops_ao_badge_retry_n", {n: bo.attempts, max: bo.max}) : t("admin.fops_ao_badge_retry"))
    : rlCool ? t("admin.fops_ao_badge_cool") : t("admin.fops_ao_badge_out");
  const untilN = finiteNum(ss.until), untilTs = safeTs(untilN);
  const reloginTs = safeTs(ss.relogin_at), probeTs = safeTs(ss.probe_t), coolTs = safeTs(ss.cooldown_until);
  const rTxt = reloginReasonText(ss.relogin_reason);
  const rlKv = [
    [t("admin.fops_ao_kv_sess"), ss.logged_in && ss.state !== "expired"
      ? (untilTs ? t("admin.fops_ao_sess_online_exp", {ts: untilTs, rem: dur(Math.max(0, untilN - D.generated))}) : t("common.online"))
      : rlManualOut ? t("admin.fops_ao_sess_out")
      : ss.state === "expired" ? esc(ss.lost_why ? t("admin.fops_ao_sess_exp_why", {why: ss.lost_why}) : t("admin.fops_ao_sess_exp"))
      : t("admin.scm_sync_not_logged_in")],
    ...(rlBackoff ? [[t("admin.fops_ao_kv_retry"), esc(reloginBackoffText(ss))]] : []),
    ...(reloginTs ? [[t("admin.fops_ao_kv_relogin"), `${reloginTs}${rTxt ? ` · ${esc(rTxt)}` : ""}`]] : []),
    ...(probeTs ? [[t("admin.fops_ao_kv_probe"), esc(ss.probe_err ? t("admin.fops_ao_probe_err", {ts: probeTs, err: ss.probe_err}) : t("admin.fops_ao_probe_ok", {ts: probeTs}))]] : []),
  ];
  const rlAlert = rlTripped
    ? `<div class="rn-err" role="alert">${esc(t("admin.fops_ao_alert_tripped", {why: ss.tripped_why || t("admin.scm_sync_tripped_why")}))}</div>`
    : rlBackoff
    ? `<div class="rn-state warn" role="status">${esc(t("admin.fops_ao_alert_backoff", {msg: reloginBackoffText(ss)}))}</div>`
    : rlCool
    ? `<div class="rn-state" role="status">${esc(t("admin.fops_ao_alert_cool", {until: coolTs ? t("admin.fops_ao_alert_cool_until", {ts: coolTs}) : "", why: ss.cooldown_why || t("admin.fops_ao_alert_cool_def")}))}</div>`
    : "";
  const rlAct = ops
    ? `<div class="rn">${reconnectBtn(rlTripped ? t("admin.fops_ao_btn_clear_reconnect") : rlOnline ? t("common.app_reconnect") : t("common.app_reconnect_now"), {
      pri: rlTripped,
      id: "ao-reconnect",
      hint: rlOnline ? t("admin.scm_more_relogin_tip") : t("common.app_reconnect_tip"),
    })}${ss.logged_in ? `<button type="button" class="btn mini-btn" data-fop="logout" ${fops().op?.active ? "disabled" : ""} ${tip(t("admin.fops_ao_logout_tip"))}>${esc(t("admin.fops_ao_logout_btn"))}</button>` : ""}</div>` : "";
  const rlErr = FERR ? `<div class="rn-err" role="alert">${esc(FERR)}</div>` : "";
  const flow = `<ol class="gd-flow">
      <li><b>${esc(t("admin.fops_ao_flow_1_t", {min: fops().guard?.idle_min ?? "—"}))}</b><span class="sm mut">${esc(t("admin.fops_ao_flow_1_d", {iv}))}</span></li>
      <li><b>${esc(t("admin.fops_ao_flow_2_t"))}</b><span class="sm mut">${esc(t("admin.fops_ao_flow_2_d"))}</span></li>
      <li><b>${esc(t("admin.fops_ao_flow_3_t", {min: fops().guard?.watch_min ?? "—"}))}</b><span class="sm mut">${esc(t("admin.fops_ao_flow_3_d"))}</span></li></ol>`;
  const gdRow = x => { const pend = x.id in GDPEND, on = pend ? GDPEND[x.id] : !!x.guard?.on;
    return `<div class="gd-row">${pfav(x.holder, `<span class="cdot" style="background:${fDot(x)}"></span>`)}
      <div class="fc-t"><b>${esc(x.holder)}</b><span class="sm mut">${esc(x.id)} · ${esc(x.guard?.status === "off" ? gdSit(x) : guardText(x))}</span></div>${gdIcon(x)}
      <label class="sw" ${tip(t(on ? "admin.fops_ao_gd_on_tip" : "admin.fops_ao_gd_off_tip"))}><input type="checkbox" role="switch" data-gd="${esc(x.id)}" ${on ? "checked" : ""} ${pend ? "disabled" : dis} aria-label="${esc(t("admin.fops_ao_gd_aria", {holder: x.holder, id: x.id}))}"><i></i></label></div>`; };
  const allOrd = srvOrder().map(srvById).filter(Boolean);
  const list = allOrd.filter(x => !x.mine && x.guard?.status !== "worker");
  const wkOwned = [...(F.mine || []), ...allOrd.filter(x => !x.mine && x.guard?.status === "worker")];
  const grp = (title, xs, f = gdRow) => xs.length ? `<div class="gd-h">${esc(title)}</div><div class="gd-rows">${xs.map(f).join("")}</div>` : "";
  const own = x => `<div class="gd-row">${pfav(x.holder)}<div class="fc-t"><b>${esc(x.holder)}</b><span class="sm mut">${esc(t("admin.fops_ao_gd_worker", {id: x.id}))}</span></div></div>`;
  const srvs = grp(t("admin.fops_ao_gd_grp_pub"), list.filter(x => x.public)) + grp(t("admin.fops_ao_gd_grp_priv"), list.filter(x => !x.public)) + grp(t("admin.fops_ao_gd_grp_wk"), wkOwned, own);
  const reloginSum = t("admin.fops_ao_sum_relogin", {h: dr.auto_relogin_lead_h, min: dr.auto_relogin_cool_min});
  const guardSum = t("admin.fops_ao_sum_guard", {idle: gdVal("idle_min") ?? "—", watch: gdVal("watch_min") ?? "—"});
  const renewSum = t("admin.fops_ao_sum_renew", {rwh: dr.auto_renew_h, rdh: dr.auto_renew_drain_h, fwm: dr.force_warn_min, gsm: dr.grace_stop_min, frm: dr.force_renew_min, ign: dr.auto_renew_ignore_mine_lw ? t("admin.fops_ao_sum_renew_ign") : ""});
  const recoverSum = t("admin.fops_ao_sum_recover", {min: dr.auto_recover_min, cool: dr.auto_recover_cool_min});
  const gdIdleLbl = t("admin.fops_ao_unit_lbl", {label: t(GD_IN.idle_min[1]), unit: t("admin.fops_unit_min")});
  const gdWatchLbl = t("admin.fops_ao_unit_lbl", {label: t(GD_IN.watch_min[1]), unit: t("admin.fops_unit_min")});
  return dHead(`<span class="fav">${icon("shield")}</span>`, esc(t("member.sh_db_auto")), esc(t("admin.fops_ao_drawer_sub")), "", helpTip("scm_auto"))
    + `<div class="db ao-body" id="fleet-auto-ops">
      ${rlAbnormal ? `<div class="ao-tags"><span class="badge ${rlBadgeCls}">${esc(rlBadgeTxt)}</span></div>` : ""}
      <section class="ao-sec" id="ao-relogin">
        ${acSw("auto_relogin", t("admin.fops_ao_relogin_title"), t("admin.fops_ao_relogin_sub"))}
        <div class="ao-sum">${esc(reloginSum)}</div>
        <details class="dfold ao-fold" data-aofold="relogin"${foldOpen("relogin") ? " open" : ""}><summary>${esc(t("admin.fops_ao_fold_params"))}</summary>
          <div class="ao-grid">${acNum("auto_relogin_lead_h")}${acNum("auto_relogin_cool_min")}</div>
        </details>
        ${kvHtml(rlKv)}${rlAlert}${rlAct}${rlErr}
      </section>
      <section class="ao-sec" id="ao-guard">
        <div class="ao-sec-hd"><div><b>${esc(t("admin.fops_ao_guard_title"))}</b><div class="sm mut">${esc(t("admin.fops_ao_guard_sub"))}</div></div><span class="sm mut nw">${esc(t("admin.fops_ao_guard_count", {n: gdOn}))}</span></div>
        <div class="ao-sum">${esc(guardSum)}</div>
        <details class="dfold ao-fold" data-aofold="guard"${foldOpen("guard") ? " open" : ""}><summary>${esc(t("admin.fops_ao_fold_params"))}</summary>
          <div class="ao-grid">${gdNum("gdidle", esc(gdIdleLbl), "idle_min")}${gdNum("gdwatch", esc(gdWatchLbl), "watch_min")}</div>
          <div class="rn-err" id="gdhint" data-gdhint role="status"${gdBad.length ? "" : " hidden"}>${esc(gdHint(gdBad))}</div>
        </details>
        ${GDDRAFT?.err && GDDRAFT.err !== ACFG?.err ? `<div class="rn-err" role="alert">${esc(GDDRAFT.err)}</div>` : ""}
        ${GDERR ? `<div class="rn-err" role="alert">${esc(GDERR)}</div>` : ""}
        <details class="rk-more" data-aorec ${AO_REC_OPEN ? "open" : ""}><summary>${esc(t("admin.fops_ao_guard_rules"))}</summary>${flow}${AO_REC_OPEN ? `<div style="margin-top:8px">${recSlice({cat: "keepalive"}, 10, t("admin.fops_ao_guard_ev_empty"))}</div>` : ""}</details>
        <div>${srvs}</div>
      </section>
      <section class="ao-sec" id="ao-renew">
        ${acSw("pool_auto_renew", t("admin.fops_ao_pool_renew_title"), t("admin.fops_ao_pool_renew_sub"))}
        <div style="margin-top:4px">${acSw("auto_renew", t("admin.fops_ao_team_renew_title"), t("admin.fops_ao_team_renew_sub"))}</div>
        <div class="ao-sum">${esc(renewSum)}</div>
        <details class="dfold ao-fold" data-aofold="renew"${foldOpen("renew") ? " open" : ""}><summary>${esc(t("admin.fops_ao_fold_params"))}</summary>
          <div class="ao-grid">${acNum("auto_renew_h")}${acNum("auto_renew_drain_h")}${acNum("force_warn_min")}${acNum("grace_stop_min")}${acNum("force_renew_min")}</div>
          <label class="ac-chk"><input type="checkbox" data-acsw="auto_renew_ignore_mine_lw" ${dr.auto_renew_ignore_mine_lw ? "checked" : ""}${!ops || autoAnyBusy() ? " disabled" : ""}><span>${esc(t("admin.fops_ao_ignore_lw"))}<span class="sm mut">${esc(t("admin.fops_ao_ignore_lw_sub"))}</span></span></label>
        </details>
      </section>
      <section class="ao-sec" id="ao-recover">
        ${acSw("auto_recover", t("admin.fops_ao_recover_title"), t("admin.fops_ao_recover_sub"))}
        <div class="ao-sum">${esc(recoverSum)}</div>
        <details class="dfold ao-fold" data-aofold="recover"${foldOpen("recover") ? " open" : ""}><summary>${esc(t("admin.fops_ao_fold_params"))}</summary>
          <div class="ao-grid">${acNum("auto_recover_min")}${acNum("auto_recover_cool_min")}</div>
        </details>
      </section>
    </div>
    <footer class="dft ao-dft">
      <div class="rn-err" id="achint" data-achint role="status"${allErrs.length ? "" : " hidden"}>${esc(allErrs.join(fopsSemiSep()))}</div>
      ${ACFG?.err ? `<div class="rn-err" role="alert">${esc(ACFG.err)}</div>` : ""}
      ${ACFG?.msg ? `<div class="rn-state" role="status">${esc(ACFG.msg)}</div>` : ""}
      <div class="ao-foot">
        <span class="sm mut">${ops ? esc(t("admin.fops_ao_foot_hot")) : opsNote()}</span>
        ${ops ? `<div class="ao-foot-acts"><button class="btn" data-acreset ${!autoAnyDraft() || autoAnyBusy() ? "disabled" : ""}>${esc(t("member.acct_sec_ops_reset_go"))}</button><button class="btn pri" data-acsave ${!autoAnyPayload() ? "disabled" : ""}>${esc(autoAnyBusy() ? t("common.saving") : t("admin.fops_ao_save_btn"))}</button></div>` : ""}
      </div>
    </footer>`;
}
// 平台资源池实时可用余量（#328/#917）：展示所有平台资源池与规格余量，无有效会话时按需自动无感登录并只读刷新
const poolEmptyText = tsVal => tsVal ? t("admin.scm_pool_empty_at", {ts: ts(tsVal)}) : t("admin.scm_pool_empty_never");
function syncPoolsState(j) {
  if (!j || typeof j !== "object") return;
  if (!OPS) OPS = {...(D.fleet?.ops || {})};
  if (j.pools) OPS.pools = j.pools;
  if ("t" in j) OPS.pools_t = j.t;
  if (j.session) OPS.session = j.session;
  if (D.fleet?.ops) {
    if (j.pools) D.fleet.ops.pools = j.pools;
    if ("t" in j) D.fleet.ops.pools_t = j.t;
    if (j.session) D.fleet.ops.session = j.session;
  }
}
async function refreshPools() {
  if (!popIs("pools", "") || POP.busy) return;
  const pop = POP;
  pop.busy = true; pop.err = null; pop.note = null; render(false);
  try {
    const r = await postJSON("fleet/pools/refresh", {});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    syncPoolsState(j);
    if (POP === pop) {
      if (j.error) pop.err = j.error;
      else if (j.note) pop.note = j.note;
      else pop.note = t("admin.scm_pools_refreshed");
    }
  } catch (e) {
    if (POP === pop) pop.err = e.message || String(e);
  }
  pop.busy = false;
  render(false);
}
function poolsPopSpec() {
  if (LIVE && ME && !ME.admin) return null;
  const open = popIs("pools", ""), o = fops(), ss = o.session || {};
  const canRef = !!(LIVE && (ME?.entry === "lan" || canOps()));
  const logged = !!(ss.logged_in && ss.state !== "expired");
  const entries = Object.entries(o.pools || {});
  const specRow = s => {
    const nm = s.specificationName || s.specificationId || "—";
    const av = s.quantityAvailable, tot = s.specificationAmount;
    const zero = av != null && Number(av) <= 0;
    const q = String(s.isSchedule) === "0" ? t("admin.scm_wiz_sp_no_sched") : (s.queueNum ? t("admin.scm_pools_queue_n", {n: s.queueNum}) : "");
    return `<div class="pp-sp"><span>${esc(nm)}</span><span class="nw" style="color:var(${zero ? "--mut" : "--ok"})">${esc(t("admin.scm_pools_avail_ratio", {avail: av ?? "—", tot: tot ?? "—"}))}${q ? ` · <span class="mut">${esc(q)}</span>` : ""}</span></div>`;
  };
  const poolCard = ([name, p]) => {
    const specs = p?.specs || [];
    const sub = specs.length ? `<div class="pp-specs">${specs.map(specRow).join("")}</div>`
      : `<div class="sm mut">${esc(t(o.pools_t ? "admin.scm_pools_none_avail" : "admin.scm_pools_unqueried"))}</div>`;
    return `<div class="pp-item"><div class="pp-hd"><b>${esc(name)}</b><span class="badge ${p?.private ? "b-ok" : "b-mute"}">${esc(t(p?.private ? "admin.fops_badge_private" : "admin.fops_badge_public"))}</span></div>${sub}</div>`;
  };
  return {
    open,
    keep: true,
    popCls: "pop-md",
    body: () => `<div class="pools-pop">
      <div class="sm mut">${esc(safeTs(o.pools_t) ? t("admin.scm_pools_updated", {ts: safeTs(o.pools_t)}) : t("admin.scm_pools_never"))}</div>
      ${reloginState(ss) === "tripped" ? `<div class="pop-w sm">${esc(t("admin.scm_pools_tripped", {why: ss.tripped_why || t("admin.scm_sync_tripped_why")}))}</div>`
        : reloginState(ss) === "backoff" ? `<div class="pop-w sm">${esc(t("admin.scm_pools_backoff", {msg: reloginBackoffText(ss)}))}</div>`
        : !logged ? `<div class="sm mut">${esc(t("admin.scm_pools_cold"))}</div>` : ""}
      ${POP?.note ? `<div class="sm mut" role="status">${esc(POP.note)}</div>` : ""}
      ${POP?.err ? `<div class="rn-err" role="alert">${esc(POP.err)}</div>` : ""}
      ${entries.length ? entries.map(poolCard).join("") : `<div class="sm mut">${esc(t("admin.scm_pools_empty_list"))}</div>`}
    </div>`,
    go: () => canRef ? `<button class="btn pri" data-fop="pools-refresh" ${POP?.busy || o.op?.active ? "disabled" : ""} ${tip(t("admin.scm_pools_refresh_tip"))}>${esc(POP?.busy ? t("common.lt_refreshing") : t("admin.scm_pools_refresh_btn"))}</button>` : "",
  };
}
// 「与平台核对」未登记运行中作业一键登记为组内服务器或纳管为自用主机（仅限内网管理员，服务端 lan=True 强校验，#890/#1100）
function unlistedEligibility(row) {
  if (!row || row.sid) return {ok: false, reason: t("member.proj_cs_registered"), owner: null};
  if (LIVE && (!ME || !ME.admin)) return {ok: false, reason: t("admin.fops_unlisted_admin_only"), owner: null};
  if (LIVE && ME?.entry !== "lan") return {ok: false, reason: t("admin.fops_unlisted_lan_only"), owner: null};
  if (row.ip && !row.ssh) return {ok: false, reason: t("admin.fops_unlisted_no_ssh"), owner: null};
  if (row.ip && !row.port) return {ok: false, reason: t("admin.fops_unlisted_no_port"), owner: null};
  const owner = LIVE ? String(ME?.fleet_person || "").trim() : "ME";
  return {ok: true, reason: "", owner: owner || null};
}
function unlistedConnHtml(row) {
  return row.ssh && row.port ? `<code>ssh -p ${esc(row.port)} ${esc(row.ssh)}</code>`
    : row.ip && row.port ? `${esc(row.ip)}:${esc(row.port)}` : esc(t("admin.fops_unlisted_conn_pend"));
}
async function registerUnlistedAct(jid) {
  if (!popIs("register", jid) || POP.busy) return;
  const pop = POP;
  const holder = String(pop.draft?.holder || "").trim(), sid = String(pop.draft?.id || "").trim();
  if (!holder) { pop.err = t("admin.fops_reg_holder_req"); render(false); return; }
  document.activeElement?.blur();
  pop.busy = true; pop.err = null; render(false);
  try {
    const r = await postJSON("api/fleet/register", {job_id: jid, holder, ...(sid ? {id: sid} : {})});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (j.ops) OPS = j.ops;
    if (POP === pop) { FFOCUS = pop.trigger; popClose(); }
    ADOPT_ST = {id: j.id, kind: "server", msg: j.msg || t("admin.fops_reg_done", {id: j.id})};
    render(false);
    collectNow(true);
  } catch (e) {
    if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); }
    render(false);
  }
}
async function adoptUnlistedAct(jid) {
  if (!popIs("adopt", jid) || POP.busy) return;
  const pop = POP;
  const hid = String(pop.draft?.id || "").trim(), lbl = String(pop.draft?.label || "").trim();
  document.activeElement?.blur();
  pop.busy = true; pop.err = null; render(false);
  try {
    const r = await postJSON("api/fleet/adopt", {job_id: jid, ...(hid ? {id: hid} : {}), ...(lbl ? {label: lbl} : {})});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (j.ops) OPS = j.ops;
    if (POP === pop) { FFOCUS = pop.trigger; popClose(); }
    ADOPT_ST = {id: j.id, kind: "host", msg: j.msg || t("admin.fops_adopt_done", {id: j.id})};
    render(false);
    collectNow(true);
  } catch (e) {
    if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); }
    render(false);
  }
}
function registerPop(row) {
  const jid = String(row.id || ""), open = popIs("register", jid), dis = fops().op?.active ? "disabled" : "";
  const btn = `<button type="button" class="btn mini-btn pri" id="freg-${esc(jid)}" data-fop="register-pick" data-id="${esc(jid)}" aria-haspopup="dialog" aria-expanded="${open}" ${dis} ${tip(t("admin.fops_reg_tip"))}>${esc(t("admin.fops_reg_btn"))}</button>`;
  if (!open) return popConfirm(btn, false);
  const dr = POP.draft || {holder: row.suggested_holder || "", id: row.suggested_id || ""};
  const ppl = Object.keys(fops().people || {}).sort(byName);
  const listId = `freg-people-${esc(jid)}`;
  const body = `<div class="adopt-pop">
    <b>${esc(t("admin.fops_reg_title", {name: row.name}))}</b>
    <div class="rn-note">${esc(t("admin.fops_reg_note"))}</div>
    <div class="kv"><span>${esc(t("admin.fops_col_pool"))}</span><span>${esc(row.pool || "—")}</span><span>${esc(t("admin.fops_col_conn"))}</span><span>${unlistedConnHtml(row)}</span>${row.gpu ? `<span>GPU</span><span>${esc(t("admin.fops_cards_n", {n: row.gpu}))}</span>` : ""}</div>
    <div class="pform">
      <label class="freg-lbl" for="freg-holder">${esc(t("admin.fops_reg_holder"))}</label>
      <div class="freg-fld">
        <input id="freg-holder" class="fld-in wide" list="${listId}" data-pop-field="holder" value="${esc(dr.holder || "")}" placeholder="${esc(t("admin.fops_reg_holder_ph"))}" autocomplete="off" spellcheck="false"${POP.busy ? " disabled" : ""}>
        <datalist id="${listId}">${ppl.map(n => `<option value="${esc(n)}"></option>`).join("")}</datalist>
        <div class="sm mut">${esc(t("admin.fops_reg_holder_hint"))}</div>
      </div>
      <label for="freg-id">${esc(t("admin.fops_reg_srv_id"))}</label>
      <input id="freg-id" class="fld-in wide" data-pop-field="id" value="${esc(dr.id || "")}" placeholder="${esc(t("admin.fops_reg_id_ph"))}" autocomplete="off" spellcheck="false"${POP.busy ? " disabled" : ""}>
    </div>
    ${POP.err ? `<div class="rn-err" role="alert">${esc(POP.err)}</div>` : ""}
  </div>`;
  const go = `<button type="button" class="btn pri" data-fop="register-go" data-id="${esc(jid)}" ${POP.busy || fops().op?.active ? "disabled" : ""}>${esc(POP.busy ? t("admin.fops_reg_busy") : t("admin.fops_reg_go"))}</button>`;
  return popConfirm(btn, true, body, go, true);
}
function adoptPop(row, elg) {
  const jid = String(row.id || ""), open = popIs("adopt", jid), dis = fops().op?.active ? "disabled" : "";
  const btn = `<button type="button" class="btn mini-btn" id="fadopt-${esc(jid)}" data-fop="adopt-pick" data-id="${esc(jid)}" aria-haspopup="dialog" aria-expanded="${open}" ${dis} ${tip(t("admin.fops_adopt_tip"))}>${esc(t("admin.fops_adopt_btn"))}</button>`;
  if (!open) return popConfirm(btn, false);
  const sid0 = row.restore_id || row.suggested_id || "";
  const dr = POP.draft || {id: sid0, label: sid0 ? t("admin.fops_person_self_label", {id: sid0}) : ""};
  const unbound = LIVE && !elg.owner;
  const ownerHtml = elg.owner ? t("admin.fops_adopt_owner_lbl", {owner: `<b>${esc(elg.owner)}</b>`}) : "";
  const restoreHtml = row.restore_id ? `${esc(t("admin.fops_adopt_restore_prefix"))}<code>${esc(row.restore_id)}</code>${esc(t("admin.fops_adopt_restore_suffix"))}` : "";
  const body = `<div class="adopt-pop">
    <b>${esc(t("admin.fops_adopt_title", {name: row.name}))}</b>
    <div class="rn-note">${esc(t("admin.fops_adopt_note_a"))}${ownerHtml}${esc(t("admin.fops_adopt_note_b"))}${restoreHtml}</div>
    ${unbound ? `<div class="rn-err" role="alert">${esc(ME?.fleet_person_error || t("admin.fops_adopt_unbound"))}</div>` : ""}
    <div class="kv"><span>${esc(t("admin.fops_col_pool"))}</span><span>${esc(row.pool || "—")}</span><span>${esc(t("admin.fops_col_conn"))}</span><span>${unlistedConnHtml(row)}</span>${row.gpu ? `<span>GPU</span><span>${esc(t("admin.fops_cards_n", {n: row.gpu}))}</span>` : ""}</div>
    <div class="pform">
      <label for="fadopt-id">${esc(t("admin.fops_adopt_host_id"))}</label>
      <input id="fadopt-id" class="fld-in wide" data-pop-field="id" value="${esc(dr.id || "")}" placeholder="${esc(t("admin.fops_reg_id_ph"))}" autocomplete="off" spellcheck="false"${POP.busy || unbound ? " disabled" : ""}${row.restore_id ? " readonly" : ""}>
      <label for="fadopt-label">${esc(t("admin.fops_adopt_lbl"))}</label>
      <input id="fadopt-label" class="fld-in wide" data-pop-field="label" value="${esc(dr.label || "")}" placeholder="${esc(t("admin.fops_adopt_lbl_ph"))}" autocomplete="off" spellcheck="false"${POP.busy || unbound ? " disabled" : ""}>
    </div>
    ${POP.err ? `<div class="rn-err" role="alert">${esc(POP.err)}</div>` : ""}
  </div>`;
  const go = `<button type="button" class="btn pri" data-fop="adopt-go" data-id="${esc(jid)}" ${POP.busy || unbound || fops().op?.active ? "disabled" : ""}>${esc(POP.busy ? t("admin.fops_adopt_busy") : t("admin.fops_adopt_go"))}</button>`;
  return popConfirm(btn, true, body, go, true);
}
function unlistedCard() {
  if (LIVE && ME && !ME.admin) return "";
  const pf = fops().platform, rows = (pf?.running || []).filter(r => !r.sid);
  const fbLink = ADOPT_ST?.id ? (ADOPT_ST.kind === "server"
    ? ` · <a href="${esc(DH.srv(ADOPT_ST.id))}" data-drw="${esc(DH.srv(ADOPT_ST.id))}">${esc(t("admin.fops_view_srv"))}</a>`
    : ` · <a href="${esc(DH.host(ADOPT_ST.id))}" data-drw="${esc(DH.host(ADOPT_ST.id))}">${esc(t("admin.fops_view_host"))}</a>`) : "";
  const feedback = ADOPT_ST ? `<div class="rn-state" id="fleet-adopt-msg" role="status">${esc(ADOPT_ST.msg)}${fbLink}</div>` : "";
  if (!rows.length) return feedback ? `<div class="card" id="fleet-unlisted">${feedback}</div>` : "";
  const tr = r => {
    const elg = unlistedEligibility(r);
    const meta = [r.ssh && r.port ? `${fNode(r.ssh)}:${r.port}` : (r.ip && r.port ? `${r.ip}:${r.port}` : ""),
      r.suggested_id ? `ID ${r.suggested_id}` : "",
      r.gpu ? t("admin.fops_cards_n", {n: r.gpu}) : "", r.image ? String(r.image).split("/").pop() : ""].filter(Boolean).join(" · ");
    const act = elg.ok ? `<div class="u-acts">${registerPop(r)}${adoptPop(r, elg)}</div>`
      : `<span class="sm mut" ${tip(elg.reason === t("admin.fops_unlisted_lan_only") ? t("admin.fops_unlisted_lan_only_tip") : elg.reason)}>${esc(elg.reason)}</span>`;
    return `<tr>
      <td class="nw"><b>${esc(r.name || "—")}</b><div class="sm mut">${r.created ? esc(t("admin.fops_unlisted_created", {ts: fcr(r.created)})) : ""}${r.left ? ` · ${esc(t("admin.fops_unlisted_left", {left: r.left}))}` : ""}</div></td>
      <td class="sm nw">${esc(r.pool || "—")}</td>
      <td class="sm">${meta ? `<code>${esc(meta)}</code>` : `<span class="mut">—</span>`}</td>
      <td class="r nw">${act}</td>
    </tr>`;
  };
  return `<div class="card" id="fleet-unlisted"><div class="chd wrap"><b>${esc(t("admin.fops_unlisted_title"))}</b><span class="sm mut">${esc(t("admin.fops_unlisted_sub", {ts: pf?.t ? ts(pf.t) : "—", n: rows.length}))}</span></div>
    ${feedback}<div class="scroll"><table class="utbl"><tr><th>${esc(t("admin.fops_col_job"))}</th><th>${esc(t("admin.fops_col_pool"))}</th><th>${esc(t("admin.fops_unlisted_col_cfg"))}</th><th class="r">${esc(t("member.sh_col_action"))}</th></tr>${rows.map(tr).join("")}</table></div></div>`;
}

/* ---------- 平台故障自动拉起进度与独立策略抽屉（#1509） ---------- */

const RECOVER_MAX_FALLBACK = 4;
const RECOVER_DEFAULT_WAIT_S = 180;
const RECOVER_MAX_WAIT_S = 1800;
const RECOVER_WAIT_PRESETS = [
  [0, "admin.rec_wait_now"],
  [60, "admin.rec_wait_1m"],
  [180, "admin.rec_wait_3m"],
  [300, "admin.rec_wait_5m"],
  [600, "admin.rec_wait_10m"],
];
const RECOVER_PHASE_META = {
  detecting:  {labelKey: "admin.rec_ph_detecting",  descKey: "admin.rec_desc_detecting",  cls: "b-warn", tone: "warn"},
  paused:     {labelKey: "admin.rec_ph_paused",     descKey: "admin.rec_desc_paused",     cls: "b-mute", tone: "mute"},
  preflight:  {labelKey: "admin.rec_ph_preflight",  descKey: "admin.rec_desc_preflight",  cls: "b-warn", tone: "warn"},
  submitting: {labelKey: "admin.rec_ph_submitting", descKey: "admin.rec_desc_submitting", cls: "b-warn", tone: "warn"},
  submitted:  {labelKey: "admin.rec_ph_submitted",  descKey: "admin.rec_desc_submitted",  cls: "b-warn", tone: "warn"},
  restoring:  {labelKey: "admin.rec_ph_restoring",  descKey: "admin.rec_desc_restoring",  cls: "b-warn", tone: "warn"},
  uncertain:  {labelKey: "admin.rec_ph_uncertain",  descKey: "admin.rec_desc_uncertain",  cls: "b-bad",  tone: "bad"},
  blocked:    {labelKey: "admin.rec_ph_blocked",    descKey: "admin.rec_desc_blocked",    cls: "b-bad",  tone: "bad"},
  refused:    {labelKey: "admin.rec_ph_refused",    descKey: "admin.rec_desc_refused",    cls: "b-bad",  tone: "bad"},
  succeeded:  {labelKey: "admin.rec_ph_succeeded",  descKey: "admin.rec_desc_succeeded",  cls: "b-ok",   tone: "ok"},
  backoff:    {labelKey: "admin.rec_ph_backoff",    descKey: "admin.rec_desc_backoff",    cls: "b-warn", tone: "warn"},
  watching:   {labelKey: "admin.rec_ph_watching",   descKey: "admin.rec_desc_watching",   cls: "b-warn", tone: "warn"},
  upgrading:  {labelKey: "admin.rec_ph_upgrading",  descKey: "admin.rec_desc_upgrading",  cls: "b-ok",   tone: "ok"},
};
const RECOVER_FAIL_BACKOFF_MS = 15000;
const RECOVER_POLL_MS = 12000;
const RECOVER_ACTIVE_PHASES = new Set(["detecting", "preflight", "submitting", "submitted", "restoring", "watching", "backoff"]);
const RECOVER_SPEC_HASH_RE = /^[0-9a-f]{24,64}$/i;
const RECOVER_ANCHORS = new WeakMap();
let RECOVER = {
  seq: 0,
  data: null,
  at: 0,
  retryAfter: 0,
  loading: false,
  err: null,
  msg: null,
  saving: false,
  draft: null,
  sid: "",
  offset: 0,
};
let RECOVER_CLOCK = null;
let RECOVER_FOLLOW = null;

function recoverPhaseMeta(phase) {
  const k = String(phase || "");
  const spec = ownProp(RECOVER_PHASE_META, k);
  if (spec) return {phase: k, label: t(spec.labelKey), desc: t(spec.descKey), cls: spec.cls, tone: spec.tone};
  return {phase: k, label: k || "—", desc: "", cls: "b-mute", tone: "mute"};
}

function recoverView() {
  return RECOVER.data || fops().recover_view || null;
}

function recoverPoliciesLoaded() {
  const rv = recoverView();
  return !!(rv && rv.policies && typeof rv.policies === "object");
}

function recoverAnchorOf(obj, serverTime) {
  if (!obj || typeof obj !== "object") return {serverTime: finiteNum(serverTime), atMs: 0, offset: 0};
  const st = finiteNum(serverTime);
  const prev = RECOVER_ANCHORS.get(obj);
  if (prev && prev.serverTime === st) return prev;
  const nowMs = Date.now();
  const next = {serverTime: st, atMs: nowMs, offset: st != null ? st - nowMs / 1000 : 0};
  RECOVER_ANCHORS.set(obj, next);
  return next;
}

function recoverProgressSource() {
  const opRec = fops().auto_recover || {};
  const liveRec = RECOVER.data;
  const opTs = finiteNum(opRec.server_time) ?? -1;
  const liveTs = finiteNum(liveRec?.server_time) ?? -1;
  const src = liveRec && liveRec.progress && liveTs >= opTs
    ? liveRec
    : (opRec.progress ? opRec : (liveRec || opRec));
  const st = finiteNum(src?.server_time);
  const anchor = src === liveRec && RECOVER.at
    ? {serverTime: st, atMs: RECOVER.at, offset: RECOVER.offset}
    : recoverAnchorOf(src, st);
  return {
    source: src,
    progress: src?.progress || null,
    serverTime: anchor.serverTime,
    atMs: anchor.atMs,
    offset: anchor.offset,
  };
}

function recoverProgressEntry(sid) {
  if (!sid) return null;
  const src = recoverProgressSource();
  const prog = src.progress ? (ownProp(src.progress, sid) || null) : null;
  if (!prog) return null;
  return {prog, serverTime: src.serverTime, atMs: src.atMs, offset: src.offset};
}

function recoverProgressOf(sid) {
  return recoverProgressEntry(sid)?.prog || null;
}

function recoverPolicyOf(sid) {
  if (!sid) return null;
  const pols = recoverView()?.policies;
  return pols ? (ownProp(pols, sid) || null) : null;
}

function recoverFallbackEligible(x) {
  if (!x) return {ok: false, reason: t("admin.grab_elg_not_found")};
  if (borrowOf(x)) return {ok: false, reason: t("admin.rec_elg_borrowed")};
  if (isPromotedSrv(x)) return {ok: false, reason: t("admin.rec_elg_promoted")};
  const h = hostForSrv(x);
  if (h?.pool_id) return {ok: false, reason: t("admin.rec_elg_pool_member")};
  if (h?.caps) {
    const sup = hostSupports(h, "platform_grab");
    if (!sup.ok) return {ok: false, reason: sup.why || t("admin.grab_elg_unsupported")};
  }
  return {ok: true, reason: ""};
}

function recoverNowFor(entry) {
  if (LIVE && entry?.atMs && entry.serverTime != null) return Date.now() / 1000 + entry.offset;
  return entry?.serverTime ?? finiteNum(D.generated) ?? Date.now() / 1000;
}

function recoverNowSec() {
  const src = recoverProgressSource();
  return recoverNowFor(src);
}

function recoverRemainSec(prog, entry = null) {
  if (!prog) return 0;
  const raw = Math.max(0, Math.round(finiteNum(prog.remaining_s) || 0));
  const e = entry || recoverProgressSource();
  if (!raw || !LIVE || !e?.atMs || e.serverTime == null) return raw;
  const elapsed = Math.max(0, recoverNowFor(e) - e.serverTime);
  return Math.max(0, Math.round(raw - elapsed));
}

function recoverFmtSec(sec) {
  const s = Math.max(0, Math.round(sec));
  if (s >= 60) {
    const m = Math.floor(s / 60), r = s % 60;
    return r ? t("admin.rec_dur_ms", {m, s: r}) : t("admin.rec_dur_m", {m});
  }
  return t("admin.rec_dur_s", {s});
}

function recoverNextCheckText(prog, entry = null) {
  const tAt = finiteNum(prog?.next_check_at);
  if (tAt == null) return "";
  const e = entry || recoverProgressSource();
  const diff = Math.round(tAt - recoverNowFor(e));
  if (diff <= 0) return t("admin.rec_next_due");
  if (diff < 3600) return t("admin.rec_next_in", {dur: recoverFmtSec(diff)});
  return t("admin.rec_next_at", {ts: tsHM(tAt)});
}

function recoverTierText(prog) {
  const tier = finiteNum(prog?.tier);
  if (tier == null || tier < 1) return "";
  const n = Math.trunc(tier);
  if (n === 1) return t("admin.rec_tier_primary");
  if (prog?.phase === "upgrading") return t("admin.rec_tier_fallback", {tier: n});
  return t("admin.rec_tier_hit", {tier: n});
}

function recoverProgressText(prog) {
  if (!prog) return "";
  const meta = recoverPhaseMeta(prog.phase);
  const parts = [meta.label];
  const tierTxt = recoverTierText(prog);
  if (tierTxt) parts.push(tierTxt);
  const rem = recoverRemainSec(prog);
  if (rem > 0) parts.push(t("admin.rec_wait_rem", {dur: recoverFmtSec(rem)}));
  const nextTxt = recoverNextCheckText(prog);
  if (nextTxt) parts.push(nextTxt);
  if (prog.followup_task_id) parts.push(t("admin.rec_view_followup", {id: prog.followup_task_id}));
  if (prog.phase === "uncertain" && meta.desc) return `${meta.label} · ${meta.desc}`;
  if (parts.length === 1 && meta.desc) parts.push(meta.desc);
  return parts.join(" · ");
}

function recoverPolicySummary(sid) {
  const pol = recoverPolicyOf(sid);
  if (!pol || !pol.enabled) return t("admin.rec_pol_sum_off");
  const n = Math.max(0, (Array.isArray(pol.targets) ? pol.targets.length : 1) - 1);
  if (n <= 0) return t("admin.rec_pol_sum_off");
  const ws = Math.max(0, Math.round(finiteNum(pol.wait_s) ?? RECOVER_DEFAULT_WAIT_S));
  return ws === 0
    ? t("admin.rec_pol_sum_on_now", {n})
    : t("admin.rec_pol_sum_on", {n, wait: recoverFmtSec(ws)});
}

function recoverProgressBar(x, {compact = false, inPolicy = false} = {}) {
  const sid = typeof x === "string" ? x : x?.id;
  const entry = recoverProgressEntry(sid);
  const prog = entry?.prog;
  if (!prog) return "";
  const meta = recoverPhaseMeta(prog.phase);
  const rem = recoverRemainSec(prog, entry);
  const nextTxt = recoverNextCheckText(prog, entry);
  const tierTxt = recoverTierText(prog);
  const chunks = [];
  if (tierTxt) chunks.push(`<span class="chip rec-chip">${esc(tierTxt)}</span>`);
  if (rem > 0) chunks.push(`<span class="rec-meta-item" data-rec-rem="${esc(sid)}">${esc(t("admin.rec_wait_rem", {dur: recoverFmtSec(rem)}))}</span>`);
  if (nextTxt) chunks.push(`<span class="rec-meta-item" data-rec-next="${esc(sid)}">${esc(nextTxt)}</span>`);
  const links = [];
  if (prog.new_sid && (inPolicy || prog.new_sid !== sid)) {
    links.push(`<a class="lnk rec-lnk" href="${esc(DH.srv(prog.new_sid))}" data-drw="${esc(DH.srv(prog.new_sid))}">${esc(t("admin.rec_view_new_srv", {id: prog.new_sid}))}</a>`);
  }
  if (prog.followup_task_id) {
    const fHref = DH.grab("task:" + prog.followup_task_id);
    links.push(`<a class="lnk rec-lnk" href="${esc(fHref)}" data-drw="${esc(fHref)}">${esc(t("admin.rec_view_followup", {id: prog.followup_task_id}))}</a>`);
  }
  if (LIVE && (RECOVER_ACTIVE_PHASES.has(prog.phase) || rem > 0 || finiteNum(prog.next_check_at) != null)) {
    setTimeout(recoverClockSync, 0);
  }
  const descHtml = !compact && meta.desc ? `<div class="sm rec-desc">${esc(meta.desc)}</div>` : "";
  const linksHtml = links.length ? `<span class="rec-bar-links">${links.join("")}</span>` : "";
  if (compact) {
    return `<div class="rec-bar compact tone-${esc(meta.tone)}" data-rec-bar="${esc(sid)}" data-rec-phase="${esc(meta.phase)}" ${tip(recoverProgressText(prog))}>`
      + `<div class="rec-bar-top"><span class="badge ${meta.cls}">${esc(meta.label)}</span>${chunks.join("")}${linksHtml}</div>`
      + `${prog.phase === "uncertain" ? `<div class="sm rec-desc">${esc(meta.desc)}</div>` : ""}</div>`;
  }
  return `<div class="rec-bar tone-${esc(meta.tone)}" data-rec-bar="${esc(sid)}" data-rec-phase="${esc(meta.phase)}">`
    + `<div class="rec-bar-top"><span class="badge ${meta.cls}">${esc(meta.label)}</span>${chunks.join("")}${linksHtml}</div>`
    + `${descHtml}</div>`;
}

function recoverOnScope() {
  const r = route();
  if (r.kind === "hosts" || onFleetPage()) return true;
  const dk = DKEY || "";
  return dk.startsWith("recover:") || dk.startsWith("srv:") || dk.startsWith("host:");
}

function recoverHasActivePhase(src = recoverProgressSource()) {
  const pm = src?.progress;
  if (!pm || typeof pm !== "object") return false;
  return Object.values(pm).some(p => p && RECOVER_ACTIVE_PHASES.has(p.phase));
}

function recoverClockStop() {
  if (RECOVER_FOLLOW) RECOVER_FOLLOW();
  if (RECOVER_CLOCK) { clearInterval(RECOVER_CLOCK); RECOVER_CLOCK = null; }
}

function recoverTick() {
  if (!LIVE || !recoverOnScope()) { recoverClockStop(); return; }
  const src = recoverProgressSource();
  const hasActive = recoverHasActivePhase(src);
  const remEls = [...document.querySelectorAll("[data-rec-rem]")];
  const nextEls = [...document.querySelectorAll("[data-rec-next]")];
  if (!hasActive && !remEls.length && !nextEls.length) { recoverClockStop(); return; }
  for (const el of remEls) {
    const sid = el.getAttribute("data-rec-rem") || "";
    const entry = recoverProgressEntry(sid);
    const rem = entry ? recoverRemainSec(entry.prog, entry) : 0;
    if (entry && rem > 0) {
      el.hidden = false;
      el.textContent = t("admin.rec_wait_rem", {dur: recoverFmtSec(rem)});
    } else {
      el.textContent = "";
      el.hidden = true;
    }
  }
  for (const el of nextEls) {
    const sid = el.getAttribute("data-rec-next") || "";
    const entry = recoverProgressEntry(sid);
    if (entry) el.textContent = recoverNextCheckText(entry.prog, entry);
  }
  const canPoll = !!(ME?.admin && canOps() && !document.hidden && hasActive && Date.now() >= (RECOVER.retryAfter || 0));
  if (!canPoll) {
    if (RECOVER_FOLLOW) RECOVER_FOLLOW();
    return;
  }
  if (!RECOVER_FOLLOW && typeof grabFollowClock === "function") RECOVER_FOLLOW = grabFollowClock();
  const nowSec = recoverNowFor(src);
  const anyDue = Object.values(src.progress || {}).some(p =>
    p && RECOVER_ACTIVE_PHASES.has(p.phase)
    && finiteNum(p.next_check_at) != null
    && Math.round(p.next_check_at - nowSec) <= 0
  );
  const dueGo = RECOVER_FOLLOW ? RECOVER_FOLLOW(anyDue && !RECOVER.retryAfter, RECOVER.loading) : false;
  const periodicGo = !RECOVER.at || Date.now() - RECOVER.at >= RECOVER_POLL_MS;
  if (!RECOVER.loading && (dueGo || periodicGo)) recoverLoad(true);
}

function recoverClockSync() {
  const open = LIVE && recoverOnScope();
  const src = recoverProgressSource();
  const anyActive = recoverHasActivePhase(src);
  const hasAny = anyActive || (!!src.progress && Object.keys(src.progress).length > 0);
  if (!open || !hasAny) { recoverClockStop(); return; }
  if (!RECOVER_CLOCK) {
    RECOVER_CLOCK = setInterval(recoverTick, 1000);
  }
}

function recoverApplyView(data) {
  if (!data || typeof data !== "object") return;
  const nowMs = Date.now();
  const st = finiteNum(data.server_time);
  const offset = st != null ? st - nowMs / 1000 : 0;
  RECOVER.data = data;
  RECOVER.at = nowMs;
  RECOVER.retryAfter = 0;
  RECOVER.offset = offset;
  RECOVER_ANCHORS.set(data, {serverTime: st, atMs: nowMs, offset});
}

async function recoverLoad(force = false) {
  if (!LIVE || !ME?.admin || RECOVER.loading || RECOVER.saving) return;
  const nowMs = Date.now();
  if (!force && ((RECOVER.retryAfter && nowMs < RECOVER.retryAfter) || (RECOVER.at && nowMs - RECOVER.at < RECOVER_POLL_MS))) return;
  const seq = RECOVER.seq;
  RECOVER.loading = true;
  let changed = false;
  try {
    const r = await api("fleet/recover.json", {cache: "no-store"}, {retry: true});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (seq !== RECOVER.seq) return;
    recoverApplyView(j);
    RECOVER.err = null;
    changed = true;
  } catch (e) {
    if (seq !== RECOVER.seq) return;
    RECOVER.at = Date.now();
    RECOVER.retryAfter = RECOVER.at + RECOVER_FAIL_BACKOFF_MS;
    RECOVER.err = t("admin.rec_err_load", {err: e.message || e});
    changed = true;
  } finally {
    RECOVER.loading = false;
  }
  if (changed) render(false);
  recoverClockSync();
}

function recoverTier1SpecLabel(pool, specId) {
  const raw = String(specId || "").trim();
  if (!raw) return t("admin.grab_spec_auto");
  const resolved = String(specName(pool, raw) || "").trim();
  if (resolved && resolved !== raw) return resolved;
  const gSpecs = (typeof grabView === "function" ? grabView()?.pools?.[pool]?.specs : null) || [];
  const gHit = gSpecs.find(s => String(s?.specificationId ?? s?.spec ?? "") === raw);
  const gNm = String(gHit?.specificationName || gHit?.spec_name || "").trim();
  if (gNm) return gNm;
  return RECOVER_SPEC_HASH_RE.test(raw) ? t("admin.rec_t1_spec_orig") : raw;
}

function recoverTier1Of(sid, pol) {
  const x = srvById(sid);
  const t1 = Array.isArray(pol?.targets) && pol.targets[0]?.pool ? pol.targets[0] : null;
  if (t1) return {pool: String(t1.pool || "").trim(), spec: String(t1.spec || "").trim()};
  const bSpec = String(fops().boot?.[sid]?.spec || "").trim();
  return {pool: String(x?.pool || "").trim(), spec: bSpec};
}

function recoverEnsureDraft(sid) {
  if (RECOVER.draft && RECOVER.sid === sid) return RECOVER.draft;
  const pol = recoverPolicyOf(sid);
  const t1 = recoverTier1Of(sid, pol);
  const fb = (Array.isArray(pol?.targets) ? pol.targets.slice(1) : [])
    .map(item => ({pool: String(item?.pool || "").trim(), spec: String(item?.spec || "").trim()}))
    .filter(item => item.pool)
    .slice(0, RECOVER_MAX_FALLBACK);
  RECOVER.sid = sid;
  RECOVER.err = null;
  RECOVER.msg = null;
  RECOVER.draft = {
    sid,
    enabled: !!pol?.enabled,
    tier1: t1,
    targets: [t1, ...fb],
    wait_s: String(pol?.wait_s ?? RECOVER_DEFAULT_WAIT_S),
    force_ack: !!pol?.force_ack,
    savedFb: fb.map(item => ({...item})),
  };
  return RECOVER.draft;
}

function recoverAvailablePools(dr, excludeIdx = -1) {
  const primary = dr?.tier1?.pool || "";
  const used = new Set();
  const fb = dr?.targets?.slice(1) || [];
  fb.forEach((item, i) => {
    if (i !== excludeIdx && item?.pool) used.add(item.pool);
  });
  return grabKnownPools().filter(([p]) => (!primary || p !== primary) && !used.has(p));
}

function recoverPoolOptions(avail, selectedPool) {
  const opts = [];
  if (selectedPool && !avail.some(([p]) => p === selectedPool)) {
    opts.push({value: selectedPool, label: t("admin.grab_opt_unconfirmed", {val: selectedPool}), display: selectedPool});
  }
  for (const [p, info] of avail) {
    const av = info.exhausted ? t("admin.grab_pool_exhausted") : info.avail_gpus != null ? t("admin.grab_pool_avail", {n: info.avail_gpus}) : t("admin.grab_pool_unknown");
    const tpl = info.has_template ? t("admin.grab_pool_has_tpl") : t("admin.grab_pool_rebuild");
    const scope = info.private ? t("admin.grab_pool_priv") : t("admin.grab_pool_pub");
    opts.push({value: p, label: t("admin.grab_pool_opt", {pool: p, scope, av, tpl}), display: p});
  }
  return opts;
}

function recoverSpecOptions(specs, selectedSpec) {
  const list = specs || [];
  const opts = [{value: "", label: t("admin.grab_spec_auto"), display: t("admin.rec_spec_auto")}];
  if (selectedSpec && !list.some(sp => sp.specificationId === selectedSpec)) {
    opts.push({value: selectedSpec, label: t("admin.grab_opt_unconfirmed", {val: selectedSpec}), display: selectedSpec});
  }
  for (const sp of list) {
    const nm = sp.specificationName || sp.specificationId;
    const q = sp.queueNum != null ? t("admin.grab_spec_queue", {n: sp.queueNum}) : "";
    opts.push({
      value: sp.specificationId,
      label: t("admin.grab_spec_opt", {name: nm, avail: sp.quantityAvailable ?? "—", total: sp.specificationAmount ?? "—", q}),
      display: nm,
    });
  }
  return opts;
}

function recoverCheckDraft(dr) {
  const errs = [];
  if (!dr) return {errs, waitN: RECOVER_DEFAULT_WAIT_S, fb: []};
  if (!dr.enabled) return {errs, waitN: RECOVER_DEFAULT_WAIT_S, fb: []};
  const fb = (dr.targets || []).slice(1);
  if (!fb.length) errs.push(t("admin.rec_err_need_fb"));
  if (fb.length > RECOVER_MAX_FALLBACK) errs.push(t("admin.rec_err_max_fb", {n: RECOVER_MAX_FALLBACK}));
  const primary = String(dr.tier1?.pool || "").trim();
  const seen = new Set();
  for (const item of fb) {
    const p = String(item?.pool || "").trim();
    if (!p) { errs.push(t("admin.rec_err_need_fb")); break; }
    if (primary && p === primary) { errs.push(t("admin.rec_err_has_primary", {pool: p})); break; }
    if (seen.has(p)) { errs.push(t("admin.rec_err_dup_pool", {pool: p})); break; }
    seen.add(p);
  }
  const rawW = String(dr.wait_s ?? "").trim();
  const waitOk = /^\d+$/.test(rawW);
  const waitN = waitOk ? Number(rawW) : -1;
  if (!waitOk || waitN < 0 || waitN > RECOVER_MAX_WAIT_S) errs.push(t("admin.rec_wait_err"));
  return {errs, waitN, fb};
}

function recoverIsDirty(dr) {
  if (!dr) return false;
  const pol = recoverPolicyOf(dr.sid);
  const curEn = !!pol?.enabled;
  if (!!dr.enabled !== curEn) return true;
  if (!dr.enabled) return false;
  const curW = Math.max(0, Math.round(finiteNum(pol?.wait_s) ?? RECOVER_DEFAULT_WAIT_S));
  if (String(dr.wait_s ?? "").trim() !== String(curW)) return true;
  if (!!dr.force_ack !== !!pol?.force_ack) return true;
  const curFb = (Array.isArray(pol?.targets) ? pol.targets.slice(1) : []).map(x => `${x?.pool || ""}:${x?.spec || ""}`);
  const drFb = (dr.targets || []).slice(1).map(x => `${x?.pool || ""}:${x?.spec || ""}`);
  return curFb.length !== drFb.length || curFb.some((v, i) => v !== drFb[i]);
}

function recoverBuildPayload(dr) {
  if (!dr.enabled) return {sid: dr.sid, enabled: false};
  const chk = recoverCheckDraft(dr);
  return {
    sid: dr.sid,
    enabled: true,
    fallback_targets: dr.targets.slice(1).map(item => ({pool: item.pool, spec: item.spec || ""})),
    wait_s: Math.trunc(chk.waitN),
    force_ack: !!dr.force_ack,
  };
}

function recoverSyncControls() {
  const dr = RECOVER.draft;
  if (!dr || !recoverPoliciesLoaded()) return;
  const chk = recoverCheckDraft(dr);
  const hint = document.querySelector("[data-recp-hint]");
  if (hint) { hint.textContent = chk.errs.join(fopsSemiSep()); hint.hidden = !chk.errs.length; }
  const canWrite = canOps() && D.server?.role !== "standby";
  const dirty = recoverIsDirty(dr);
  document.querySelector('[data-recp="save"]')?.toggleAttribute("disabled", !canWrite || RECOVER.saving || !dirty || chk.errs.length > 0);
  document.querySelector('[data-recp="reset"]')?.toggleAttribute("disabled", !canWrite || RECOVER.saving || !dirty);
  const wInput = document.getElementById("rec-wait-s");
  if (wInput) {
    const rawW = String(dr.wait_s ?? "").trim();
    const wInvalid = dr.enabled && (!/^\d+$/.test(rawW) || Number(rawW) < 0 || Number(rawW) > RECOVER_MAX_WAIT_S);
    wInput.setAttribute("aria-invalid", String(wInvalid));
  }
}

function recoverInput(el, evType) {
  const dr = RECOVER.draft;
  if (!dr || !recoverPoliciesLoaded() || RECOVER.saving || !canOps()) return;
  const key = el.dataset?.recp || "";
  if (key === "wait_s") {
    dr.wait_s = el.value;
    RECOVER.msg = null;
    RECOVER.err = null;
    const raw = String(el.value || "").trim();
    for (const btn of document.querySelectorAll('[data-recp="wait-preset"]')) {
      btn.classList.toggle("on", /^\d+$/.test(raw) && Number(raw) === Number(btn.dataset.val));
    }
    return recoverSyncControls();
  }
  if (key === "force_ack" && evType === "change") {
    dr.force_ack = !!el.checked;
    RECOVER.msg = null;
    RECOVER.err = null;
    return recoverSyncControls();
  }
}

function recoverMenuSelect(key, val) {
  const dr = RECOVER.draft;
  if (!dr || !recoverPoliciesLoaded() || RECOVER.saving || !canOps()) return;
  const m = /^rec:(pool|spec):(\d+)$/.exec(key);
  if (!m) return;
  const kind = m[1], idx = Number(m[2]), fbIdx = idx + 1;
  if (!dr.targets[fbIdx]) return;
  if (kind === "pool") {
    if (dr.targets[fbIdx].pool !== val) {
      dr.targets[fbIdx] = {pool: val, spec: ""};
      dr.savedFb = dr.targets.slice(1).map(x => ({...x}));
    }
  } else {
    dr.targets[fbIdx] = {...dr.targets[fbIdx], spec: val};
    dr.savedFb = dr.targets.slice(1).map(x => ({...x}));
  }
  RECOVER.msg = null;
  RECOVER.err = null;
  render(false);
}

function recoverAct(act, ds = {}) {
  if (act === "retry") {
    RECOVER.err = null;
    RECOVER.retryAfter = 0;
    return recoverLoad(true);
  }
  if (!recoverPoliciesLoaded()) return;
  const sid = RECOVER.sid || route().drw?.id || "";
  const dr = sid ? recoverEnsureDraft(sid) : null;
  if (!dr || RECOVER.saving) return;
  if (act === "save") return recoverSave();
  if (act === "reset") {
    RECOVER.draft = null;
    RECOVER.err = null;
    RECOVER.msg = null;
    recoverEnsureDraft(sid);
    return render(false);
  }
  if (!canOps() || D.server?.role === "standby") return;
  if (act === "mode") {
    const on = ds.val === "on";
    const elg = recoverFallbackEligible(srvById(sid));
    if (on && !elg.ok) return;
    dr.enabled = on;
    if (on && dr.targets.length <= 1) {
      const saved = (dr.savedFb || []).filter(item => item?.pool && item.pool !== dr.tier1.pool);
      if (saved.length) {
        dr.targets = [dr.tier1, ...saved.slice(0, RECOVER_MAX_FALLBACK)];
      } else {
        const avail = recoverAvailablePools(dr);
        dr.targets = [dr.tier1, {pool: avail[0]?.[0] || "", spec: ""}];
      }
    }
    RECOVER.msg = null;
    RECOVER.err = null;
    return render(false);
  }
  if (act === "wait-preset") {
    dr.wait_s = String(ds.val ?? RECOVER_DEFAULT_WAIT_S);
    RECOVER.msg = null;
    RECOVER.err = null;
    return render(false);
  }
  if (act === "tier-add") {
    if (dr.targets.length - 1 >= RECOVER_MAX_FALLBACK) return;
    const avail = recoverAvailablePools(dr);
    if (!avail.length) return;
    dr.targets.push({pool: avail[0][0], spec: ""});
    dr.savedFb = dr.targets.slice(1).map(x => ({...x}));
    RECOVER.msg = null;
    RECOVER.err = null;
    return render(false);
  }
  if (act === "tier-up" || act === "tier-down" || act === "tier-del") {
    const idx = Number(ds.idx), fbIdx = idx + 1;
    if (fbIdx < 1 || fbIdx >= dr.targets.length) return;
    if (act === "tier-up" && fbIdx > 1) {
      const tmp = dr.targets[fbIdx - 1];
      dr.targets[fbIdx - 1] = dr.targets[fbIdx];
      dr.targets[fbIdx] = tmp;
    } else if (act === "tier-down" && fbIdx < dr.targets.length - 1) {
      const tmp = dr.targets[fbIdx + 1];
      dr.targets[fbIdx + 1] = dr.targets[fbIdx];
      dr.targets[fbIdx] = tmp;
    } else if (act === "tier-del" && dr.targets.length > 2) {
      dr.targets.splice(fbIdx, 1);
    }
    dr.savedFb = dr.targets.slice(1).map(x => ({...x}));
    RECOVER.msg = null;
    RECOVER.err = null;
    return render(false);
  }
}

async function recoverSave() {
  const dr = RECOVER.draft;
  if (!dr || !recoverPoliciesLoaded() || !recoverIsDirty(dr) || RECOVER.saving || !canOps() || D.server?.role === "standby") return;
  const chk = recoverCheckDraft(dr);
  if (chk.errs.length) {
    RECOVER.err = chk.errs.join(fopsSemiSep());
    return render(false);
  }
  const payload = recoverBuildPayload(dr);
  RECOVER.seq++;
  RECOVER.saving = true;
  RECOVER.err = null;
  RECOVER.msg = null;
  render(false);
  try {
    const r = await postJSON("fleet/recover/settings", payload);
    const j = await r.json().catch(() => ({}));
    if (r.status === 409 && j?.standby) {
      throw new Error(t("admin.rec_err_standby"));
    }
    if (!r.ok) {
      throw new Error(j?.error || "HTTP " + r.status);
    }
    recoverApplyView(j);
    RECOVER.draft = null;
    recoverEnsureDraft(dr.sid);
    RECOVER.msg = t(payload.enabled ? "admin.rec_saved_on" : "admin.rec_saved_off");
  } catch (e) {
    RECOVER.err = t("admin.rec_err_save", {err: e.message || e});
  } finally {
    RECOVER.saving = false;
  }
  render(false);
}

function recoverLeave() {
  if (!RECOVER.saving) {
    RECOVER.draft = null;
    RECOVER.sid = "";
    RECOVER.err = null;
    RECOVER.msg = null;
  }
  recoverClockSync();
}

function recoverDrawer(sid) {
  const F = D.fleet;
  if (!F || F.error || (LIVE && ME && !ME.admin)) return "";
  const polReady = recoverPoliciesLoaded();
  if (LIVE && !polReady && !RECOVER.loading && !RECOVER.err && Date.now() >= (RECOVER.retryAfter || 0)) {
    setTimeout(() => recoverLoad(false));
  }
  const x = srvById(sid);
  const elg = x ? recoverFallbackEligible(x) : {ok: false, reason: t("admin.rec_missing_srv")};
  const dr = polReady ? recoverEnsureDraft(sid) : null;
  const t1 = dr ? dr.tier1 : recoverTier1Of(sid, null);
  const isStandby = D.server?.role === "standby";
  const canWrite = canOps() && !isStandby;
  const dis = !canWrite || RECOVER.saving ? " disabled" : "";
  const poolMap = new Map(grabKnownPools());
  const t1Pool = t1.pool || "—";
  const t1SpecTxt = recoverTier1SpecLabel(t1.pool, t1.spec);
  const fb = dr ? dr.targets.slice(1) : [];
  const dirty = dr ? recoverIsDirty(dr) : false;
  const chk = dr ? recoverCheckDraft(dr) : {errs: [], waitN: RECOVER_DEFAULT_WAIT_S, fb: []};
  const progHtml = recoverProgressBar(sid, {inPolicy: true});
  const sub = x ? `${x.holder} · ${sid}` : sid;
  const canEnable = !!(dr && canWrite && (elg.ok || dr.enabled));

  const tier1Html = `<section class="ao-sec rec-t1">
    <div class="ao-sec-hd">
      <div class="rec-t1-hd"><span class="chip rec-chip">${esc(t("admin.rec_t1_badge"))}</span><b>${esc(t1Pool)}</b><span class="sm mut">· ${esc(t1SpecTxt)}</span></div>
    </div>
    <div class="sm mut">${esc(t("admin.rec_t1_note"))}</div>
  </section>`;

  const elgNote = !elg.ok
    ? `<div class="rk-need rec-elg-note" role="status">${esc(elg.reason)}</div>`
    : "";

  const modeSeg = dr ? `<section class="ao-sec">
    <div class="ao-sec-hd">
      <span class="sm"><b>${esc(t("admin.rec_mode_aria"))}</b></span>
      <div class="seg" role="group" aria-label="${esc(t("admin.rec_mode_aria"))}">
        <button type="button" class="btn mini-btn${!dr.enabled ? " pri" : ""}" data-recp="mode" data-val="off" aria-pressed="${!dr.enabled}"${dis}>${esc(t("admin.rec_mode_off"))}</button>
        <button type="button" class="btn mini-btn${dr.enabled ? " pri" : ""}" data-recp="mode" data-val="on" aria-pressed="${!!dr.enabled}"${!canEnable || !elg.ok || RECOVER.saving ? " disabled" : ""}>${esc(t("admin.rec_mode_on"))}</button>
      </div>
    </div>
    ${elgNote}
  </section>` : "";

  let fbBody = "";
  if (dr?.enabled) {
    const canAdd = fb.length < RECOVER_MAX_FALLBACK && recoverAvailablePools(dr).length > 0 && canWrite && elg.ok;
    const rowsHtml = fb.map((item, idx) => {
      const avail = recoverAvailablePools(dr, idx);
      const pOpts = recoverPoolOptions(avail, item.pool);
      const sOpts = recoverSpecOptions(poolMap.get(item.pool)?.specs || [], item.spec);
      const pMenu = filterMenu({
        key: `rec:pool:${idx}`,
        id: `rec-pool-${idx}`,
        value: item.pool,
        active: !!item.pool,
        allLabel: t("admin.rec_tier_pick_pool"),
        prefix: t("admin.rec_tier_pool_lbl"),
        ariaLabel: t("admin.rec_tier_pool_aria", {n: idx + 2}),
        open: popIs(`menu:fm:rec:pool:${idx}`, ""),
        options: pOpts,
        attrs: dis ? "disabled" : "",
        wrapCls: "rec-fm rec-fm-pool",
      });
      const sMenu = filterMenu({
        key: `rec:spec:${idx}`,
        id: `rec-spec-${idx}`,
        value: item.spec,
        active: true,
        allLabel: t("admin.rec_spec_auto"),
        prefix: t("admin.rec_tier_spec_lbl"),
        ariaLabel: t("admin.rec_tier_spec_aria", {n: idx + 2}),
        open: popIs(`menu:fm:rec:spec:${idx}`, ""),
        options: sOpts,
        attrs: dis ? "disabled" : "",
        wrapCls: "rec-fm rec-fm-spec",
      });
      return `<div class="rec-tier-row" data-rec-tier="${idx}">
        <span class="chip grab-tier-tag">${esc(t("admin.rec_tier_alt", {n: idx + 2}))}</span>
        <div class="rec-tier-picks">${pMenu}${sMenu}</div>
        <div class="grab-tier-acts">
          <button type="button" class="btn mini-btn" data-recp="tier-up" data-idx="${idx}" ${idx === 0 || !canWrite || RECOVER.saving ? "disabled" : ""} ${tip(t("admin.grab_tier_up_tip"))}>↑</button>
          <button type="button" class="btn mini-btn" data-recp="tier-down" data-idx="${idx}" ${idx === fb.length - 1 || !canWrite || RECOVER.saving ? "disabled" : ""} ${tip(t("admin.grab_tier_down_tip"))}>↓</button>
          <button type="button" class="btn mini-btn danger" data-recp="tier-del" data-idx="${idx}" ${fb.length <= 1 || !canWrite || RECOVER.saving ? "disabled" : ""} ${tip(t("admin.rec_tier_del_tip"))}>×</button>
        </div>
      </div>`;
    }).join("");

    const rawW = String(dr.wait_s ?? "").trim();
    const presetsHtml = RECOVER_WAIT_PRESETS.map(([sec, lblKey]) =>
      `<button type="button" class="wq${/^\d+$/.test(rawW) && Number(rawW) === sec ? " on" : ""}" data-recp="wait-preset" data-val="${sec}"${dis}>${esc(t(lblKey))}</button>`
    ).join("");

    fbBody = `<section class="ao-sec" id="rec-fallback-tiers">
      <div class="grab-tiers-hd">
        <span class="sm"><b>${esc(t("admin.rec_tiers_hd"))}</b> (${fb.length}/${RECOVER_MAX_FALLBACK})</span>
        <button type="button" class="btn mini-btn" data-recp="tier-add" ${canAdd && !RECOVER.saving ? "" : "disabled"} ${tip(fb.length >= RECOVER_MAX_FALLBACK ? t("admin.rec_tier_max_tip", {n: RECOVER_MAX_FALLBACK}) : t("admin.rec_tier_add"))}>${esc(t("admin.rec_tier_add"))}</button>
      </div>
      <div class="rec-tiers">${rowsHtml}</div>
      ${fb.length < RECOVER_MAX_FALLBACK && !recoverAvailablePools(dr).length ? `<div class="sm mut">${esc(t("admin.rec_tier_all_used"))}</div>` : ""}
    </section>
    <section class="ao-sec" id="rec-wait-sec">
      <div class="rec-wait-hd">
        <label class="sm" for="rec-wait-s"><b>${esc(t("admin.rec_wait_lbl"))}</b></label>
      </div>
      <div class="sm mut">${esc(t("admin.rec_wait_hint"))}</div>
      <div class="rec-wait-row">
        <input id="rec-wait-s" class="fld-in ao-in" type="number" inputmode="numeric" min="0" max="${RECOVER_MAX_WAIT_S}" step="1" data-recp="wait_s" value="${esc(dr.wait_s ?? RECOVER_DEFAULT_WAIT_S)}" aria-invalid="${chk.errs.includes(t("admin.rec_wait_err"))}"${dis}>
        <div class="wqs">${presetsHtml}</div>
      </div>
    </section>
    <section class="ao-sec" id="rec-return-sec">
      <div class="sm mut">${esc(t("admin.rec_return_note"))}</div>
      <label class="pop-ck rec-force-ck"><input type="checkbox" id="rec-force-ack" data-recp="force_ack"${dr.force_ack ? " checked" : ""}${dis}> ${esc(t("admin.rec_force_ack"))}</label>
    </section>`;
  }

  const progressSec = progHtml
    ? `<section class="ao-sec" id="rec-progress-sec"><div class="ao-sec-hd"><b>${esc(t("admin.rec_sec_progress"))}</b></div>${progHtml}</section>`
    : "";

  const loadBox = !polReady
    ? (RECOVER.err && !RECOVER.loading
      ? `<section class="ao-sec"><div class="rn-err" role="alert">${esc(RECOVER.err)}</div><div><button type="button" class="btn mini-btn" data-recp="retry">${esc(t("admin.rec_retry_btn"))}</button></div></section>`
      : `<section class="ao-sec"><div class="sm mut" role="status">${esc(t("admin.rec_load_wait"))}</div></section>`)
    : "";

  const footNote = isStandby
    ? `<span class="sm mut">${esc(t("admin.rec_ro_standby"))}</span>`
    : !canOps() ? opsNote() : "";

  setTimeout(recoverClockSync, 0);
  return dHead(`<span class="fav">${icon("shield")}</span>`, esc(t("admin.rec_drw_title")), esc(sub), "", helpTip("scm_recover"))
    + `<div class="db ao-body" id="fleet-recover-drawer">
      ${tier1Html}
      ${loadBox}
      ${modeSeg}
      ${fbBody}
      ${progressSec}
    </div>
    <footer class="dft ao-dft">
      <div class="rn-err" data-recp-hint role="status"${chk.errs.length ? "" : " hidden"}>${esc(chk.errs.join(fopsSemiSep()))}</div>
      ${polReady && RECOVER.err ? `<div class="rn-err" role="alert">${esc(RECOVER.err)}</div>` : ""}
      ${RECOVER.msg ? `<div class="rn-state" role="status">${esc(RECOVER.msg)}</div>` : ""}
      <div class="ao-foot">
        ${footNote || `<span></span>`}
        <div class="ao-foot-acts">
          ${canWrite ? `<button type="button" class="btn" data-recp="reset" ${!polReady || !dirty || RECOVER.saving ? "disabled" : ""}>${esc(t("member.acct_sec_ops_reset_go"))}</button>
          <button type="button" class="btn pri" data-recp="save" ${!polReady || !dirty || chk.errs.length || RECOVER.saving ? "disabled" : ""}>${esc(RECOVER.saving ? t("common.saving") : t("admin.rec_save_btn"))}</button>` : ""}
          <button type="button" class="btn" data-dclose>${esc(t("common.close"))}</button>
        </div>
      </div>
    </footer>`;
}
