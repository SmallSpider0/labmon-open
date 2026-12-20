/* ---------- 组内服务器的平台操作：与平台核对、开机参数（见 fleetops.py） ---------- */
let OPS = null, OPOLL = null, FERR = null, RCONN_BUSY = false;   // OPS：每 2 秒取的操作进度；RCONN_BUSY：一键无验证码重连进行中
let FSCROLL = null;        // 打开操作面板后，重画完把它滚到眼前（元素 id）
let FFOCUS = null;         // 重画完把光标放进这个元素
let FWIZ = null;           // 换人、换节点、开机向导：{kind: swap | move | open, sid, pool, person, spec, gpus, ack, newp, adv: 展开镜像与参数, pv: 预览, err, busy}
let FPED = null;           // 添加组内人员的独立抽屉草稿
let ADOPT_ST = null;       // 一键登记为组内服务器或纳管为自用主机后的最近回执 {id, kind, msg}
const NAME_RE = /^[0-9A-Za-z_~-]{1,32}$/;      // 与 platform.py 一致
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
  } catch (e) { if (n === WSEQ) { W.pv = null; W.err = "预览失败：" + (e.message || e); } }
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
    if (!NAME_RE.test(n)) { FWIZ.err = "名字也是平台作业名：只能用字母、数字、_ ~ -，最多 32 个"; render(false); return 2; }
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
    if (v && !(+v > 0)) throw new Error("提醒线要写一个正数（GiB），不设就空着");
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
        draft: {id: sid0, label: sid0 ? `${sid0}（自用）` : ""},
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
  const tail = endTxt ? `（${endTxt} 到期这一期不自动续租${r.by ? "，由 " + r.by + " 设置" : ""}）` : (r.by ? `（由 ${r.by} 设置）` : "");
  return `<span class="badge b-warn" ${tip(`已标「本期不续」${tail}，换期自动清除`)}>本期不续</span>`;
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
  return `暂未自动续租：${why}${fm > 0 ? `；将于到期前 ${fm} 分钟强续` : ""}`;
}
function skipRenewItem(x) {
  if (!canOps() || !x || !x.lease_end) return null;
  const sk = skipInfo(x);
  if (!slotAutoRenewOn(x) && !sk) return null;
  return {
    label: sk ? "恢复自动续租" : "本期不续",
    sub: sk ? "当前已标本期不续，点击恢复" : "仅跳过本期自动续租与临期强续",
    checked: !!sk,
    disabled: !!fops().op?.active,
    attrs: `data-fop="skiprenew" data-id="${esc(x.id)}" data-kind="${sk ? "0" : "1"}"`,
    tip: sk ? "恢复这台参与本期自动续租（含临期强续保卡）" : "标记本期不自动续租（绑定当前到期时刻，换期自动清除）",
  };
}
// 单台故障待修菜单项与二级确认浮窗（#321/#1109）：收进 srvDrawer「更多 ▾」菜单
function platformFaultItem(x) {
  if (!canOps() || !ME?.admin || ME.entry !== "lan" || !(x.down || x.error || x.platform_fault)) return null;
  const mark = !x.platform_fault;
  return {
    label: mark ? "标为故障待修" : "解除故障待修",
    checked: !!x.platform_fault,
    attrs: `data-fop="platform-fault-pop" data-id="${esc(x.id)}"`,
    tip: mark ? "暂停普通掉线提醒，已开自动拉起按 1 分钟轻巡检" : "恢复普通掉线提醒并立即唤醒复检",
  };
}
function platformFaultSubPop(x) {
  if (!canOps() || !ME?.admin || ME.entry !== "lan" || !x) return null;
  const mark = !x.platform_fault, title = mark ? "标为故障待修" : "解除故障待修";
  const why = mark ? "暂停普通掉线提醒。已启用的自动拉起将按约 1 分钟轻巡检，SSH 恢复后自动解除。"
    : "恢复普通掉线提醒，并立即清冷却唤醒复检（保留已发送提交的防重保护）。后续仍符合条件时会再次识别。";
  return {
    open: popIs("platform-fault-pop", x.id),
    keep: false,
    body: () => `<div>${why}</div>${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`,
    go: () => `<button class="btn pri" data-fop="platform-fault-save" data-kind="${mark ? "1" : "0"}" ${POP?.busy ? "disabled" : ""}>${title}</button>`,
  };
}
const RMSTOPPED_TIP = "移除这台已确认停机服务器的看板登记，不向平台发停机请求；保留开机模板与历史曲线";
const canRemoveStopped = x => !!(canOps() && x && !x.mine && x.can_remove);
function removeStoppedSubPop(x, where = "drw") {
  if (!canRemoveStopped(x)) return null;
  const id = esc(x.id), key = `${where}:${x.id}`;
  return {
    open: popIs("rmstopped", key),
    keep: false,
    body: () => `<b>移除 ${esc(x.holder)}（${id}）的登记？</b>`
      + `<div class="rn-note">仅移除看板中的服务器登记与失联卡片，不向平台发停机请求；保留开机模板与历史用量曲线，之后可在对应资源池点「+ 开新的」重新开机。</div>`
      + (POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""),
    go: () => `<button type="button" class="btn pri dz" data-fop="rmstopped-go" data-id="${id}" ${POP?.busy || fops().op?.active ? "disabled" : ""}>${POP?.busy ? "移除中…" : "确认移除登记"}</button>`,
  };
}
function removeStoppedPop(x, where = "al") {
  if (!canRemoveStopped(x)) return "";
  const id = esc(x.id), sp = removeStoppedSubPop(x, where), open = !!sp?.open;
  const dis = fops().op?.active ? "disabled" : "";
  const mini = where === "al" ? " mini-btn" : "";
  const btn = `<button type="button" class="btn danger${mini}" data-fop="rmstopped-pick" data-id="${id}" data-place="${esc(where)}" aria-haspopup="dialog" aria-expanded="${open}" ${dis} ${tip(RMSTOPPED_TIP)}>${where === "al" ? "" : icon("x")}移除登记</button>`;
  if (!open) return popConfirm(btn, false);
  return popConfirm(btn, true, sp.body(), sp.go(), false);
}
function removeStoppedItem(x, where = "drw") {
  if (!canRemoveStopped(x)) return null;
  return {
    label: "移除登记",
    ico: "x",
    danger: true,
    disabled: !!fops().op?.active,
    attrs: `data-fop="rmstopped-pick" data-id="${esc(x.id)}" data-place="${esc(where)}"`,
    tip: RMSTOPPED_TIP,
  };
}
const skipRecoverInfo = x => x ? (fops().auto_recover?.skip?.[x.id] || null) : null;
const skipRecoverBadge = x => { const r = skipRecoverInfo(x); return r ? `<span class="badge b-warn" ${tip(`已设「不自动拉起」（平台异常停机时不自动重新开机${r.by ? "，由 " + r.by + " 设置" : ""}）`)}>不自动拉起</span>` : ""; };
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
  const rec = fops().auto_recover || {}, id = x.id, now = D.generated || 0;
  const rt = rec.retry?.[id], tr = rec.tried?.[id], cd = rec.cooldown?.[id];
  const skipped = !!skipRecoverInfo(x), hardTripped = isRecoverHardTripped(tr);
  // 已手动设「不自动拉起」，或平台已停且全局未开自动拉起时，隐藏过期提交前失败/退避/冷却提示；
  // 严格保留与后端 _is_submit_hard_tripped 同口径的硬熔断提醒（含旧格式缺 submit_sent 的 ok=false 记录，#1102）
  if (skipped || (x.platform_stopped && !rec.enabled)) {
    if (hardTripped) {
      if (tr.ok === false) return tr.phase === "restoring" ? "新作业已运行，等待服务恢复（已阻止重提）" : "提交结果未确认，已自动停用（阻止重复开机）";
      if (tr.ok == null) return "自动拉起提交已发出，等待核实（已阻止重提）";
    }
    return "";
  }
  if (rt) {
    const nextTxt = rt.next_at && rt.next_at > now ? `，约 ${tsHM(rt.next_at)} 复查` : "";
    if (rt.kind === "pool_full") return `公用池暂满，自动候补中（第 ${rt.pool_attempts || 1}/6 次${nextTxt}）`;
    return `提交前检查暂未成功，第 ${rt.attempts || 1}/3 次等待重试${nextTxt}`;
  }
  if (tr && tr.ok === false) {
    if (hardTripped) return tr.phase === "restoring" ? "新作业已运行，等待服务恢复（已阻止重提）" : "提交结果未确认，已自动停用（阻止重复开机）";
    return `自动拉起已停止：${tr.err || "需人工核对"}`;
  }
  if (tr && hardTripped && tr.ok == null) return "自动拉起提交已发出，等待核实（已阻止重提）";
  if (cd && cd.until > now && cd.reason && (x.down || x.platform_fault)) {
    const left = Math.max(1, Math.round((cd.until - now) / 60));
    return `${cd.reason}（约 ${left} 分钟后复检）`;
  }
  return "";
}
function skipRecoverItem(x) {
  if (!canOps() || !x) return null;
  const sk = skipRecoverInfo(x), rec = fops().auto_recover;
  if (!rec?.enabled && !sk) return null;
  return {
    label: sk ? "恢复自动拉起" : "不自动拉起",
    sub: sk ? "当前已标不自动拉起，点击恢复" : "异常停机时不自动重新开机",
    checked: !!sk,
    disabled: !!fops().op?.active,
    attrs: `data-fop="skiprecover" data-id="${esc(x.id)}" data-kind="${sk ? "0" : "1"}"`,
    tip: sk ? "恢复这台参与平台异常停机自动拉起" : "标记这台不参与平台异常停机自动拉起（直到人工恢复）",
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
    h = opProgress(op); sid = [op.conn?.sid, one(op.ids)].find(i => i && srvById(i)) || null; pool = sid ? null : op.pool;
  } else if (FWIZ && (!x || FWIZ.sid === x.id)) { h = wizForm(); sid = FWIZ.sid; pool = FWIZ.pool; }
  if (h && FERR && !x) h += `<div class="rn-err">${esc(FERR)}</div>`;
  return {h, sid, pool};
}
// 这一台此刻不能直接动（续租、关机、换人前要勾确认，同后端 fleetops._risk）：在跑、有未识别的 GPU 进程（FBUSY，会中断它），
// 或本地盘开机以来 labmon 之外写了不少（lw.risk，会清空）
const FBUSY = x => ["job", "unknown"].includes(x.state);
const FRISKY = x => FBUSY(x) || !!x.lw?.risk;
// 勾选框的文字（续租一台、批量续租、关机、换人共用）
const ackText = x => { const w = [FBUSY(x) && "可以中断", x.lw?.risk && "本地盘可以清空"].filter(Boolean).join("、");
  return myFleetHost(x) ? `确认${w}` : `已和 ${esc(x.holder)} 说好，${w}`; };
const workOf = x => (x.work || x.sample?.work || []).filter(v => v.kind !== "keepalive").map(v => v.label).slice(0, 2).join("、");
// 会中断什么（FBUSY 时）：批量续租的注意、确认里要勾的风险共用；verb：续租、关机、换人
const busyText = (x, verb) => { if (!FBUSY(x)) return ""; const w = workOf(x), wk = isWorkerSideSrv(x);
  return `${x.state === "job" ? `在跑${wk ? "任务" : "实验"}` : wk ? "有 labmon 之外的 GPU 进程" : "有未识别的 GPU 进程"}${w ? `（${w}）` : ""}，${verb}会中断它`; };
// 平台操作（续租一台、关机、换人）确认的分层（#14）：一句结论 riskSay → 要勾才动的风险 riskNeed（同 FRISKY，后端 fleetops._risk）→ 其余折进 riskMore。
// 结论只说会中断、清空、丢掉什么（lose：调用处另加的，如自用与升格常驻主机补不了的本地文件），具体的进程与路径在 riskNeed 里
function riskSay(x, lose = []) {
  const wk = isWorkerSideSrv(x);
  const hit = [FBUSY(x) && (x.state === "job" ? `中断在跑的${wk ? "任务" : "实验"}` : wk ? "中断 labmon 之外的 GPU 进程" : "中断未识别的 GPU 进程"),
    x.lw?.risk && `清空本地盘上 labmon 之外写的 ${g1(lwOut(x.lw))} GiB`, ...lose].filter(Boolean);
  return hit.length ? `会${hit.join("，")}。` : x.state === "down" ? "现在连不上，看不到在跑什么。" : !x.state ? "还没探到在跑什么。"
    : `现在没有${wk ? "任务" : "实验"}在跑，本地盘也没写多少。`;
}
// 要勾才动的风险：琥珀框里逐条写会中断的进程、会清空的本地盘（路径能断行），下面是勾选框（attr：弹窗 data-pack 记进 POP.ack，换人向导 data-wack 记进 FWIZ.ack）
const riskNeed = (x, verb, attr, on) => !FRISKY(x) ? "" : `<div class="rk-need"><ul>${[busyText(x, verb), lwText(x.lw, verb)].filter(Boolean).map(t => `<li>${esc(t)}</li>`).join("")}</ul>
  <label class="pop-ck"><input type="checkbox" ${attr} ${on ? "checked" : ""}> ${ackText(x)}</label></div>`;
// 弹窗里折起来的细节；开合记在 POP.more（document 上的 toggle 监听记），定时重画不收回去
const riskMore = body => body ? `<details class="rk-more" ${POP?.more ? "open" : ""}><summary>细节</summary>${body}</details>` : "";
// 关机/换人/换节点前受管常驻 SCM 主机（自用与升格常驻）有 worker 任务在跑时拦截（与后端 fleetops._need_ack 的 C.is_scm_slot 对齐，#907）
const busyManagedScm = x => isManagedScmSrv(x) && x.state === "job";
// 关机的确认（弹窗里，分层见 riskSay）：做什么、会不会中断；在跑别人实验的要勾「已说好」，自用与升格常驻主机 worker 有任务就不让关
function offAsk(x) {
  const down = x.state === "down", busy = busyManagedScm(x), hid = hostForSrv(x)?.id || x.id;
  const dem = !x.mine ? fleetDemoteState(x.id) : null;
  const hostedErr = fleetDemoteBlockHtml(dem, "关机");
  const what = x.mine ? `在平台上停掉 ${esc(x.holder)} 的作业 ${esc(x.job)}，主机清单里这台标成已归还（看板不再连它，也不再拉起 worker）。之后要用可以在这个池点「开新的」。`
    : `在平台上停掉它的作业（作业名、资源池、端口 22→${esc(x.port)} 都对上才停；开始前再探一次）。停了以后从清单删掉这台的登记，开机参数、事件与用量留着；要用就在这个池点「开新的」。`;
  const head = `<b>关机${x.mine ? (myFleetHost(x) ? "（我的自用主机）" : "（自用主机）") : " " + esc(x.holder)}</b>：${x.mine ? "停掉作业，这台标成已归还" : "停掉作业，这台从清单删掉"}。`;
  return `<div class="rk-say">${head}${busy || dem ? "" : esc(riskSay(x))}</div>`
    + (hostedErr || (busy ? `<div class="rn-err">worker 还有任务在跑（${esc((x.work || []).map(w => w.label).join("、") || workOf(x))}）：先在<a href="${esc(DH.host(hid))}" data-drw="${esc(DH.host(hid))}">主机详情</a>暂停队列。</div>`
      : riskNeed(x, "关机", "data-pack", POP.ack)))
    + riskMore(`<div>${what}</div>${x.mine ? "" : `<div class="mut">要接着给别人用，点「换人」更好：停旧后立刻开新的，这台不会被别人占走。</div>`}`
      + (down && !x.mine ? `<div class="pop-w">现在连不上：平台上要是已经没有它运行中的作业，就直接从清单删掉这台的登记。</div>` : ""));
}
const offGo = x => `<button class="btn pri dz" data-fop="offgo" data-id="${esc(x.id)}" ${(!x.mine && !!fleetDemoteState(x.id)) || busyManagedScm(x) || FRISKY(x) && !POP.ack || fops().op?.active ? "disabled" : ""}>关机</button>`;
// 换人、换节点、开机向导：选人（换节点同人免选）与规格 → 一句话核对 → 一个按钮。镜像与参数收在「高级」里
const PGN = {me: "我", team: "工作台"};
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
  if (!move && ME?.fleet_person_error) return `<div class="rn-err">${esc(ME.fleet_person_error)}</div><div class="rn">${fopBtn("wizcancel", "关掉")}</div>`;
  if (W.sid && !x) return `<div class="rn-note">组内服务器里已经没有 ${esc(W.sid)}。</div><div class="rn">${fopBtn("wizcancel", "关掉")}</div>`;
  const q = move ? `换到哪个节点（规格）？<span class="sm mut">同一个人（${esc(x.holder)}）、同一个池：停掉旧作业后立刻按新规格开，空档十几秒</span>`
    : swap ? `把这台换给谁？<span class="sm mut">停掉 ${esc(x.holder)} 的作业后立刻开新的，沿用端口，空档十几秒</span>`
    : `在这个池开一台给谁用？<span class="sm mut">可选规格与 GPU 卡数，端口自动挑</span>`;
  let ppHtml = "";
  if (!move) {
    const names = Object.keys(ppl).sort(byName).filter(n => !(swap && n === x.holder));     // 选人只按首字母：要分给的多半是还没服务器的
    if (W.person && !ppl[W.person]) names.push(W.person);                     // 刚输的新名字
    const chip = n => { const p = ppl[n], sl = p?.slots || [];
      const sub = !p ? "新的人" : n === ME?.fleet_person ? (sl.length ? `我 · 占 ${sl.length} 台` : "我") : sl.length ? `占 ${sl.length} 台` : "没占服务器";
      return `<button class="pchip${W.person === n ? " on" : ""}" data-wp="${esc(n)}" ${tip(p ? [p.image ? `镜像 ${p.image}（${SRCN[p.src] || ""}）` : "还没读到镜像", p.run_cmd ? "启动命令 " + p.run_cmd : "", p.note || "", sl.length ? "占着 " + sl.join("、") : ""].filter(Boolean).join("\n") : "新的人：按新的人默认的镜像与启动命令开")}>
        ${pfav(n, "", "fav sm")}<span class="pc-t"><b>${esc(n)}</b><span>${esc(sub)}</span></span></button>`; };
    const grp = g => names.filter(n => (n === ME?.fleet_person ? "me" : "team") === g);
    const rows = ["me", "team"].map(g => grp(g).length ? `<div class="pg-row"><span class="k">${PGN[g]}</span><div class="pchips">${grp(g).map(chip).join("")}</div></div>` : "").join("");
    ppHtml = `<div class="wz-pp">${rows}<div class="pg-row"><span class="k">新的人</span><span class="pnew"><input id="fwnew" class="fld-in" placeholder="名字（也是平台作业名）" value="${esc(W.newp)}" autocomplete="off" spellcheck="false">${fopBtn("wiznew", "用这个名字")}</span></div></div>`;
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
  const gpusBadMsg = !isOpen || gpusValid ? "" : (spAmount && Number.isInteger(numGpus) && numGpus > spAmount ? `GPU 卡数不能超过当前规格上限 ${spAmount} 卡` : "GPU 卡数须为至少 1 张的整数");
  const needCards = isOpen && Number.isInteger(numGpus) && numGpus >= 1 ? numGpus : 1;
  const spChip = s => {
    const id = s.specificationId, nm = s.specificationName || id, avail = s.quantityAvailable, tot = s.specificationAmount;
    const isOrig = !!origSpec && id === origSpec, on = curSpec === id, dis = move && isOrig ? "disabled" : "";
    const zero = avail != null && Number(avail) < needCards && !(swap && isOrig);
    const sub = [isOrig ? (move ? "当前" : "原规格") : "", avail != null ? `空 ${avail}/${tot ?? "—"}` : ""].filter(Boolean).join(" · ");
    const h = isOrig && move ? "已在当前规格上：原地重启请用「续租」"
      : `${nm}${avail != null ? `\n上次核对时空 ${avail} / ${tot ?? "—"}` : ""}${String(s.isSchedule) === "0" ? "\n不可排队" : ""}\n提交前会连平台再核对一次`;
    return `<button class="pchip spchip${on ? " on" : ""}${zero ? " zero" : ""}" data-ws="${esc(id)}" ${dis} ${tip(h)}><span class="pc-t"><b>${esc(nm)}</b><span>${esc(sub || id)}</span></span></button>`;
  };
  const spHtml = specs.length || move ? `<div class="wz-pp"><div class="pg-row"><span class="k" ${tip(o.pools_t ? `上次查询：${ts(o.pools_t)}；提交前会连平台再核对一次` : "提交前会连平台再核对一次")}>${move ? "目标规格" : "规格"}</span><div class="pchips">${specs.length ? specs.map(spChip).join("") : `<span class="sm mut">${esc(poolEmptyText(o.pools_t))}</span>`}</div></div></div>` : "";
  let gpuHtml = "";
  if (isOpen) {
    const ch = gpuChoices(spAmount);
    const gpBtn = n => {
      const on = Number.isInteger(numGpus) && numGpus === n;
      const lack = spAvail != null && n > spAvail;
      const h = lack ? `需要 ${n} 卡，但当前规格上次核对仅空 ${spAvail} / ${spAmount || "—"}` : `单容器申请 ${n} 张 GPU（allocatedQuantity=${n}）`;
      return `<button type="button" class="pchip gpchip${on ? " on" : ""}${lack ? " zero" : ""}" data-wg="${n}" ${tip(h)}><span class="pc-t"><b>${n} 卡</b>${lack ? "<span>余量不足</span>" : ""}</span></button>`;
    };
    const needInput = !spAmount || spAmount > 4 || !ch.includes(numGpus);
    const inp = needInput ? `<input id="fwgpus" class="fld-in gpu-in" type="number" inputmode="numeric" min="1" max="${spAmount || 64}" step="1" value="${esc(W.gpus ?? 1)}" aria-label="GPU 卡数" ${tip("填写单容器 GPU 卡数（正整数，不超过所选规格上限）")}>` : "";
    const meta = spAmount ? (spAvail != null ? `当前规格空 ${spAvail} / ${spAmount} 卡` : `当前规格上限 ${spAmount} 卡`) : "提交前连平台核对余量";
    gpuHtml = `<div class="wz-pp"><div class="pg-row"><span class="k" ${tip("同一节点规格下按卡数切分单容器资源（allocatedQuantity），默认 1 卡")}>GPU 卡数</span><div class="pchips">${ch.map(gpBtn).join("")}${inp}<span class="sm mut">${esc(meta)}</span></div></div></div>`;
  }
  const picked = move ? !!W.spec : !!W.person;
  const items = (pv.items || []).filter(i => (W.person || i.item !== "作业名") && (!move || W.spec || i.item !== "规格"));
  const bad = items.filter(i => i.ok === false), unk = items.filter(i => i.ok === null);
  const busyMine = stopping && busyManagedScm(x), hostedDem = stopping && x && !x.mine ? fleetDemoteState(x.id) : null, busyHid = x ? (hostForSrv(x)?.id || x.id) : "";
  const risky = stopping && FRISKY(x) && !busyMine && !hostedDem;   // 自用与升格常驻主机上 labmon 之外的 GPU 进程、本地盘写得多也要勾
  const ready = picked && gpusValid && items.length && !bad.length && !W.busy && !(risky && !W.ack) && !busyMine && !hostedDem && !o.op?.active;
  const it = k => items.find(i => i.item === k)?.note || "";
  const base = s => String(s || "—").split("/").pop();     // 镜像只写最后一段
  const who = move ? x.holder : W.person;
  const showGpus = pv.gpus || (isOpen && Number.isInteger(numGpus) ? numGpus : null);
  let chk = "";
  if (picked) {
    if (gpusBadMsg) chk = `<div class="steps"><span class="i err">✕</span><span>GPU 卡数</span><span class="sm err">${esc(gpusBadMsg)}</span></div>`;
    else if (W.busy && !items.length) chk = `<div class="sm mut">核对中…</div>`;
    else if (bad.length) chk = `<div class="steps">${bad.map(i => `<span class="i err">✕</span><span>${esc(i.item)}</span><span class="sm err">${esc(i.note)}</span>`).join("")}</div>`;
    else if (items.length) chk = `<div class="wz-ok${unk.length ? " warn" : ""}"><span class="i ok">${unk.length ? "？" : "✓"}</span><span>${[`作业名 <b>${esc(pv.job || who)}</b>${pv.job && pv.job !== who ? `<span class="mut">（${esc(who)} 已在用）</span>` : ""}`,
        pv.spec_name ? `规格 <b>${esc(pv.spec_name)}</b>${pv.orig_spec && pv.spec !== pv.orig_spec ? '<span class="mut">（新规格）</span>' : ""}` : "",
        isOpen && showGpus ? `GPU <b>${esc(showGpus)} 卡</b>` : "",
        `端口 ${esc(it("端口"))}`, `镜像 <code>${esc(base(pv.image))}</code> <span class="mut">${esc(pv.image_src || "")}</span>`, esc(it("配额"))].filter(Boolean).join(" · ")}
        ${unk.length ? `<div class="sm" style="color:var(--warn)">${esc(unk.map(i => i.note.startsWith("还没") ? i.note : `${i.item}没核对上（${pv.checked_at ? `按 ${ts(pv.checked_at)} 读的` : "还没读过资源池与镜像"}），开始前连平台再核一次`).join("；"))}</div>` : ""}</span></div>`;
  }
  const nodes = pv.nodes || [];
  const kv = picked && pv.name ? [["作业名", esc(pv.name)], ...(pv.spec_name || pv.spec ? [["规格", esc(pv.spec_name || pv.spec)]] : []),
    ...(isOpen && showGpus ? [["GPU 卡数", `${esc(showGpus)} 卡`]] : []),
    ["镜像", `<code>${esc(pv.image || "—")}</code> <span class="sm mut">${esc(pv.image_src || "")}</span>`],
    ["连接", pv.port ? nodes.length === 1 && pv.spec === pv.orig_spec ? `<code>ssh -p ${esc(pv.port)} ${esc(nodes[0])}</code>` : `端口 ${esc(pv.port)}，节点 ${esc(nodes.map(fNode).join("、") || "—")} 之一（开好后看平台分到哪台）` : "—"],
    ["启动命令", `<code>${esc(pv.run_cmd || "—")}</code>`], ...((pv.volumes || []).length ? [["挂载", pv.volumes.map(esc).join("<br>")]] : [])] : [];
  const adv = W.adv ? `<div class="wz-adv">${kv.length ? `<div class="kv">${kv.map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("")}</div>` : ""}
      <div class="sm mut">${ppl[who] ? `镜像与启动命令按这人的设置；要换就到 <a href="${esc(DH.person(who))}" data-drw="${esc(DH.person(who))}">${esc(who)} 的设置</a>里改。` : "新的人按新的人默认的镜像与启动命令开；要换先在「人员」里加上这人。"}</div></div>` : "";
  const go = move ? (W.spec ? `停 ${x.holder}（${x.id}），换到 ${specName(W.pool, W.spec)}` : `停 ${x.holder}，换节点`)
    : swap ? `停 ${x.holder}，换给 ${W.person || "？"}` : (needCards > 1 ? `给 ${W.person || "？"} 开 ${needCards} 卡机` : `给 ${W.person || "？"} 开机`);
  const why = move && !W.spec ? "先选一个目标规格" : !move && !W.person ? "先点一个人" : gpusBadMsg ? gpusBadMsg : busyMine || hostedDem ? "" : bad.length ? `${bad.map(i => i.item).join("、")}不对，改好才能开始` : risky && !W.ack ? "先勾“已说好”" : "";
  return `<div class="wz-q">${q}</div>${ppHtml}${spHtml}${gpuHtml}${chk}
    ${picked && pv.after ? `<div class="rn-state">${esc(pv.after)}</div>` : ""}
    ${hostedDem ? fleetDemoteBlockHtml(hostedDem, move ? "换节点" : "换人") : ""}
    ${busyMine ? `<div class="rn-state bad">这台 worker 还有任务在跑（${esc((x.work || []).map(w => w.label).join("、") || workOf(x))}）：先在<a href="${esc(DH.host(busyHid))}" data-drw="${esc(DH.host(busyHid))}">主机详情</a>暂停队列。</div>` : ""}
    ${risky ? riskNeed(x, move ? "换节点" : "换人", "data-wack", W.ack) : ""}
    ${picked ? `<button class="lnk sm wz-tg" data-fop="wizadv">${W.adv ? "收起镜像与参数" : "镜像与参数"}</button>${adv}` : ""}
    <div class="rn"><button class="btn pri" data-fop="wizgo" ${ready ? "" : "disabled"} ${tip("开始前连平台再核一次，有一项不对就什么都不动；出错停在那一步，不自动重试")}>${esc(go)}</button>${fopBtn("wizcancel", "取消")}
      ${why ? `<span class="sm" style="color:${!picked ? "var(--muted)" : "var(--warn)"}">${esc(why)}</span>` : ""}</div>
    ${W.err ? `<div class="rn-err">${esc(W.err)}</div>` : ""}`;
}
function opProgress(op) {
  const what = opName(op.kind) + (op.person && ["swap", "open"].includes(op.kind) ? `（${op.kind === "swap" ? "→ " : ""}${op.person}${op.kind === "open" && op.gpus > 1 ? ` · ${op.gpus} 卡` : ""}）`
    : op.kind === "move" && (op.spec_name || op.spec) ? `（→ ${op.spec_name || op.spec}）` : "");
  const head = op.active ? `${what}进行中，可以关掉页面，服务在后台做完` : op.error ? `${what}停下了` : `${what}完成`;
  const unlistedN = op.kind === "sync" && !op.active && !op.error
    ? (fops().platform?.running || []).filter(r => !r.sid && unlistedEligibility(r).ok).length : 0;
  return `<div class="rn-note">${esc(head)}<span class="sm mut">（${ts(op.t0)} 开始）</span></div>
    <div class="steps">${op.steps.map(x => `<span class="i ${x.state}">${RICON[x.state]}</span><span class="${x.state === "err" ? "err" : ""}">${esc(x.name)}</span><span class="sm mut">${esc(x.note || "")}</span>`).join("")}</div>`
    + (op.server ? `<div class="rn-state${op.error ? " bad" : ""}">${esc(op.server)}</div>` : "")
    + (unlistedN ? `<div class="rn-state">发现 ${unlistedN} 个未登记运行中作业，可在下方「平台未登记运行中作业」一键登记为组内服务器或纳管为自用主机。</div>` : "")
    + (op.conn && !op.active && !op.error ? op.conn.mine ? `<div class="rn-state">已接成 ${esc(op.conn.holder)} 的自用主机${op.conn.gpus > 1 ? `（${esc(op.conn.gpus)} 卡）` : ""}：<code>${esc(op.conn.cmd)}</code> <button class="lnk" data-copy="${esc(op.conn.cmd)}">复制</button> · <a href="${esc(DH.host(op.conn.sid))}" data-drw="${esc(DH.host(op.conn.sid))}">主机详情</a>（下一轮采集拉起 worker）${adoptHint(op.conn.sid)}</div>`
      : `<div class="rn-state">发给 ${esc(op.conn.holder)}${op.conn.gpus > 1 ? `（${esc(op.conn.gpus)} 卡）` : ""}：<code>${esc(op.conn.cmd)}</code> <button class="lnk" data-copy="${esc(op.conn.cmd)}">复制</button></div>` : "")
    + (op.active ? "" : `<div class="rn">${fopBtn("dismiss", "知道了")}</div>`);
}
// 续租这一台要注意的（批量续租的抽屉与续租一台的弹窗共用）；local：带上本地文件会丢的一句（弹窗里自用主机改用 lossNote 的明细）；
// risk：带上要勾的两件（会中断、会清空本地盘；弹窗里它们在 riskNeed 里）
function renewWarn(x, {local = true, risk = true} = {}) {
  const w = [], fatal = isManagedScmSrv(x) && local ? (hostForSrv(x)?.status?.local?.jobs || []).filter(r => !r.heal) : [];
  if (risk && FBUSY(x)) w.push(busyText(x, "续租"));
  if (x.state === "down") w.push(x.down || "连不上");          // x.down 本身就是一句（“连不上：timeout”）
  if (!x.last && !isManagedScmSrv(x)) w.push("还没探过");
  if (fatal.length) w.push(`${fatal.length} 格要用的本地文件会随容器重启清空，续租完先不恢复放行`);
  if (risk && x.lw?.risk) w.push(lwText(x.lw));
  if (x.lease_end && leaseLeft(x.lease_end) > 2 * 86400) w.push(`租期还${leaseRem(x.lease_end)}，不急`);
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
    const w = pending ? ["worker 待恢复，请在服务器详情查看"] : [...(br ? ["正借来在用：续租会重启容器并重新拉起借用 worker"] : []), ...renewWarn(x)], nm = x.mine ? x.label : x.holder;
    return `<div class="rp-row"><input type="checkbox" data-rsel="${esc(x.id)}" ${on ? "checked" : ""} ${lock || pending ? "disabled" : ""} aria-label="续租 ${esc(nm)}">
      <div class="rp-m"><div class="rp-h"><b>${esc(nm)}</b><span class="sm mut">${esc(x.id)} · ${fKind(x)}</span>${fState(x)}<span class="sp"></span><span class="sm nw">${x.lease_end ? leaseHtml(x.lease_end) : "—"}</span></div>
      ${w.length ? `<div class="sm rp-w">${esc(w.join("；"))}</div>` : ""}
      ${on && FRISKY(x) ? `<label class="sm rp-ack"><input type="checkbox" data-rack="${esc(x.id)}" ${R.ack.has(x.id) ? "checked" : ""} ${lock ? "disabled" : ""}> ${ackText(x)}</label>` : ""}</div></div>`; };
  const why = !ids.length ? "先勾要续租的服务器" : need.length ? `${need.map(x => x.mine ? x.label : x.holder).join("、")} 在跑实验或本地盘写得多：先勾选确认` : "";
  const foot = !ops ? `<div class="rn">${opsNote()}</div>`
    : `<div class="rn"><button class="btn pri" data-fop="renewgo" ${!ids.length || need.length || R.busy || op?.active ? "disabled" : ""}>续租所选（${ids.length} 台）</button>
      <button class="btn" data-dclose>取消</button>${why ? `<span class="sm" style="color:${ids.length ? "var(--warn)" : "var(--muted)"}">${esc(why)}</span>` : ""}</div>`;
  return dHead(`<span class="fav">${icon("hourglass")}</span>`, "续租", "逐台停旧重开并恢复保活或 worker，一次登录顺序执行")
    + `<div class="db">${op?.steps && op.kind === "renew" ? `<div class="card">${opProgress(op)}</div>` : ""}
      ${dSec("服务器", sv.map(row).join("") || `<div class="empty">没有服务器。</div>`, `<span class="sm mut">开始前会再探一次各台，在跑实验或本地盘写得多而这里没确认的就停，哪台都不动。状态是 ${D.fleet.interval / 60 | 0} 分钟内探的</span>`)}</div>
    <footer class="dft">${foot}${fErr()}</footer>`;
}
// 人员：名单里一人一张小卡（看板账号、占着的服务器、近 30 天用量）；点卡片打开这人的详情抽屉，分配一台、改设置都在抽屉里（#15：卡上不放没文字的图标）
const SRCN = {job: "从现有作业读的", default: "新的人默认", manual: "手动设置", roster: "只登记了姓名"};
const imgTag = img => { const last = String(img || "").split("/").pop(); return last.split(":")[1] || last; };
function peopleTab() {
  const L = directoryUsers(), people = directoryPeople(L);
  const o = fops(), ppl = o.people || {}, hs = Object.fromEntries((D.fleet?.holders || []).map(h => [h.holder, h])), d = o.defaults || {};
  const current = [...new Set([...peopleOrder(), ...(L?.people || [])])];
  const gone = Object.keys(hs).filter(n => !current.includes(n)).sort(byName);
  const missing = L?.users.filter(u => !people.has(u.fleet_person)) || [];
  const err = ACC.loadError.users || L?.people_error;
  const feedback = accErr(err);
  const repair = missing.length ? `<p class="sm mut">账号 ${esc(missing.map(u => u.fleet_person_error || u.name).join("、"))} 暂无可确认的组内人员，请管理员核对人员名单并补全关联。</p>` : "";
  const add = D.fleet && !D.fleet.error && canOps() ? `<button class="fc add" data-fop="padd"><span class="plus">+</span><b>添加组内人员</b><span class="sm mut">登记服务器分配所需资料</span></button>` : "";
  const def = `<div class="pdef sm"><span class="mut">新的人默认</span><span ${tip(d.image || "")}>镜像 <b>${esc(imgTag(d.image) || "—")}</b></span><span>启动命令 <code>${esc(d.run_cmd || "—")}</code></span>
      ${canOps() ? personSettingsPop("pdef", "", "默认", "修改默认设置", "btn mini-btn") : ""}</div>`;
  return `<div class="card"><div class="chd wrap"><b>人员</b>${helpTip("usage_scopes")}<span class="sm mut">换人、开新的时按这人的设置提交。名字也是平台作业名，同名作业在跑时自动加后缀（如 ALICE-2）</span></div>
    ${D.fleet && !D.fleet.error ? def : ""}${feedback}${repair}<div class="fwall people-grid">${current.map(n => personCard(n, ppl[n], hs[n], directoryAccount(n, L))).join("")}${add}</div>
    ${gone.length ? `<div class="pmore sm"><span class="mut">近 30 天还用过</span>${gone.map(n => `<a class="slc" href="${esc(DH.person(n))}" data-drw="${esc(DH.person(n))}" ${tip(`用过 ${hs[n].servers.join("、")}，${hs[n].hours} 小时有数据`)}>${esc(n)}</a>`).join("")}</div>` : ""}</div>`;
}
// 人员统计里的状态：服务器的五种，加上主人那边借给别人的时段“借出”（斜纹，算进时间占比，不算进利用率）
const PKS = ["job", "unknown", "keepalive", "idle", "down", "lent"], PSN = {...FSN, lent: "借出"};
const PSC = {...FSC, lent: "color-mix(in srgb, var(--accent) 40%, var(--muted))"};
// 借来、借出的明细（悬停用）：借 DANA 的 15151 58 小时 / 借给 ALICE 58 小时（15151）
const portOf = id => { const x = srvById(id); return x ? (x.mine ? x.id : x.port) : id; };
const lendLines = h => [...(h.borrowed || []).map(b => `借 ${b.from} 的 ${portOf(b.id)} ${b.h} 小时`), ...(h.lent || []).map(b => `借给 ${b.to} ${b.h} 小时（${portOf(b.id)}）`)];
// 人员卡的近 30 天占比条与实验占比
function useBar(h) {
  const f = h.frac, ks = PKS.filter(k => k in f);
  return `<div class="usage-track" ${tip(`近 30 天（有数据 ${h.hours} 小时）：\n` + ks.filter(k => f[k]).map(k => `${PSN[k]} ${h.h[k]} 小时（${fpct(f[k])}）`).join("\n") + `\n可共享 ${h.share_h} 小时` + lendLines(h).map(l => "\n" + l).join(""))}>
    ${fbar(ks.map(k => [f[k], PSC[k], `${PSN[k]} ${h.h[k]} 小时（${fpct(f[k])}）`, k === "lent" ? "hatch" : ""]), 1)}</div>
    <div class="sm mut usage-caption">实验 ${fpct(f.job ?? 0)}</div>`;
}
const slotChip = id => { const x = srvById(id), h = DH.srv(id);
  return x ? `<a class="slc" href="${esc(h)}" data-drw="${esc(h)}" ${tip(`${fName(x)}：${x.state ? FSN[x.state] : "还没探到"}\n${x.pool || ""}`)}>
    <span class="cdot" style="background:${fDot(x)}"></span><span class="server-caption">${esc(x.mine ? x.id : x.port)} · ${fKind(x)}</span></a>` : `<span class="slc"><span class="server-caption">${esc(id)}</span></span>`; };
// 这人正借着的服务器：虚线框小签「借 DANA · 15151」，点开那台的抽屉
const borrowChips = n => (D.fleet?.servers || []).filter(x => borrowOf(x) && x.borrow.by === n).map(x => { const h = DH.srv(x.id);
  return `<a class="slc lent" href="${esc(h)}" data-drw="${esc(h)}" ${tip(`${fName(x)}：${n} 借来用${x.borrow.until ? `，约定 ${ts(x.borrow.until)} 还` : ""}`)}>
    <span class="cdot" style="background:${fDot(x)}"></span><span class="server-caption">借 ${esc(x.holder)} · ${esc(x.port)}</span></a>`; });
function personCard(n, p, h, u) {
  const d = route().drw, name = n || u.name;
  const isMe = u ? u.name === ME?.name : n === ME?.fleet_person;
  const href = DH.person(n);
  const selected = d?.k === "person" && d.id === n;
  const account = accountCardStatus(u, ACC.users?.roles, !!ACC.users);
  const slots = n ? [...(p?.slots || []).map(slotChip), ...borrowChips(n)] : [];
  const servers = '<span class="pk sm">服务器</span>' + (slots[0] || '<span class="sm mut">暂无</span>');
  const more = slots.length > 1 ? `<span class="sm mut nw">+${slots.length - 1} 台</span>` : "";
  const usage = h?.n ? useBar(h) : '<span class="sm mut usage-caption">暂无用量记录</span>';
  return `<div class="fc pc people-card${selected ? " sel" : ""}" data-drw="${esc(href)}" tabindex="0" role="button" aria-label="${esc(name)} 的详情">
    <div class="fc-hd">${pfav(name)}
      <div class="fc-t"><span class="fc-n"><b ${tip(u && n && u.name !== n ? `${name} · 账号 ${u.name}` : name)}>${esc(name)}</b>${isMe ? '<span class="chip">我</span>' : ""}</span></div>${icon("chev")}</div>${account}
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
  if (!pd?.d) return `<div class="empty">${pd?.err ? "取不到：" + esc(pd.err) : "读取中…"}</div>`;
  const d = pd.d, ks = PKS, tot = v => ks.reduce((s, k) => s + (v.h[k] || 0), 0), mx = Math.max(24, ...d.days.map(tot));
  const cols = d.days.map(v => `<i ${tip(`${tsMD(v.t)}${tot(v) ? "\n" + ks.filter(k => v.h[k]).map(k => `${PSN[k]} ${v.h[k]} 小时`).join("\n") + (v.util_job != null ? `\n实验时利用率 ${Math.round(v.util_job)}%` : "") : "：没有数据"}`)}>${ks.filter(k => v.h[k]).map(k => `<b style="height:${100 * v.h[k] / mx}%;background:${PSC[k]}"></b>`).join("")}</i>`).join("");
  const ax = d.days.map((v, k) => k % 7 === 0 ? `<span style="left:${100 * k / d.days.length}%">${tsMD(v.t)}</span>` : "").join("");
  const rows = d.servers.map(v => { const x = srvById(v.id), host = !x ? (D.hosts || []).find(e => e.id === v.id) : null;
    const cur = x && (v.from ? borrowOf(x) && x.borrow.by === d.name : x.holder === d.name);
    const lend = v.from ? `借 ${esc(v.from)} 的` : v.lent ? `<span ${tip((v.lent_to || []).map(b => `借给 ${b.to} ${b.h} 小时`).join("\n"))}>借出 ${v.lent} 小时</span>` : "";
    const rowNav = x ? ` class="link" tabindex="0" data-drw="${esc(DH.srv(v.id))}"` : host ? ` class="link" tabindex="0" data-drw="${esc(DH.host(v.id))}"` : "";
    const tag = cur ? "" : host ? ' <span class="sm mut">公共固定机</span>' : ` <span class="sm mut">${!x ? "已不在清单里" : v.from ? "已还" : "已换人"}</span>`;
    return `<tr${rowNav}><td class="nw"><b>${esc(v.id)}</b>${tag}</td>
      <td class="sm nw">${tsMD(v.first)} – ${tsMD(v.last)}</td><td class="sm nw">${lend}</td><td class="r" data-label="${esc(t("member.dir_usg_col_data"))}">${v.hours} 小时</td><td class="r" data-label="${esc(t("member.dir_usg_col_job"))}">${fpct(v.frac?.job)}</td><td class="r" data-label="${esc(t("member.dir_usg_col_ka"))}">${fpct(v.frac?.keepalive)}</td><td class="r" data-label="${esc(t("member.dir_usg_col_util"))}">${v.util_job != null ? Math.round(v.util_job) + "%" : "—"}</td></tr>`; }).join("");
  const lg = d.total?.frac?.lent ? `<span><span class="dot hatch" style="background:${PSC.lent}"></span>借出</span>` : "";
  return `<div class="sm" style="margin-bottom:8px">${fSum(d.total)}${(d.total?.n && lendLines(d.total).length) ? ` · ${esc(lendLines(d.total).join("、"))}` : ""}</div><div class="dbars" style="--mx:${mx}">${cols}</div><div class="hax">${ax}</div>${fLegend(lg)}
    ${rows ? `<div class="scroll" style="margin-top:8px"><table class="usgtbl"><tr class="m-hd"><th>服务器</th><th>用的日子</th><th>借来 / 借出</th><th class="r">有数据</th><th class="r">实验</th><th class="r">只有保活</th><th class="r">实验时利用率</th></tr>${rows}</table></div>` : ""}`;
}
function directoryDrawer(d) {
  const n = d.id, L = directoryUsers(), people = directoryPeople(L);
  if (n === "+") return D.fleet && !D.fleet.error && canOps() ? newPersonDrawer() : "";
  const u = people.has(n) ? directoryAccount(n, L) : null;
  const usage = !u || d.section !== "account";
  const p = fops().people?.[n] || (L?.people?.includes(n) ? {slots: []} : null);
  const info = u ? t("member.dir_board_account_named", {name: u.name}) : "";       // 账号的事在标题下单独一行写明是看板账号（#15）
  const status = u
    ? `<div class="directory-status sm"><span class="mut">${esc([info, L.roles[u.role] || u.role].filter(Boolean).join(" · "))}</span>${accStatus(u)}</div>`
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
  s += dSec("服务器", (rows.length ? `<div class="drows">${rows.join("")}</div>` : "")
    + (borrowed.length ? `<div class="slcs">${borrowed.join("")}</div>` : "")
    + (!rows.length && !borrowed.length ? '<div class="empty">现在没有服务器。</div>' : ""), give);
  s += dSec("近 30 天", perHist(pd), `${helpTip("usage_scopes")}<span class="sm mut">含 SCM 机、自用机与公共固定机，不含个人机与 Colab</span>`);
  const dkDom = diskActiveDomainId(D.disk);
  const dkK = diskDetailData(dkDom);
  const dk = diskOf(n, dkK);
  if (dk || p) {
    const dkHrefDom = dkK?.domain_id || (dkK ? dkDom : diskDefaultDomainId(D.disk));
    const dkSummary = dk
      ? (dk.t0 == null ? "待扫描" : `占用 <b>${GB(dk.b)} GiB</b> · 90 天未改 ${GB(dk.cold)} GiB${dk.limit ? ` · 提醒线 ${dk.limit} GiB` : ""}${dk.over ? ` <span class="badge b-bad tag-sm">超线</span>` : ""}${heatTag(diskHeat(dk, burstOf(n, dkK), dkK))}`)
      : `<span class="mut">暂无已统计的存储目录</span>`;
    s += dSec("存储", `<div class="row wrap" style="gap:8px;align-items:center"><span class="sm">${dkSummary}</span><span class="sp"></span><button type="button" class="btn mini-btn" data-drw="${esc(DH.disk(n, dkHrefDom))}">去存储页看明细 →</button></div>`, "", "pdisk");
  }
  s += dSec("事件", recSlice({who: n}, 15, `还没有和 ${n} 有关的记录。`),
    u ? `<a class="btn mini-btn" href="${esc(logHref({cat: "notify", to: u.name}))}">推送记录 →</a>` : "");
  if (p) s += dSec("设置", kvHtml([
      ["镜像", p.image ? `<code>${esc(p.image)}</code> <span class="sm mut">${SRCN[p.src] || ""}</span>` : `<span style="color:var(--warn)">还没读到现有作业的镜像：「与平台核对」后补上</span>`],
      ["启动命令", p.run_cmd ? `<code>${esc(p.run_cmd)}</code>` : "—"], ["备注", esc(p.note || "—")]])
    + (canOps() ? `<div class="rn">${personSettingsPop("pedit", n, "drawer", "修改人员设置")}${p.slots.length || hasAccount ? "" : personSettingsPop("pdel", n, "drawer", "删除组内人员")}</div>` : ""),
    `<span class="sm mut">换人、开新的时按这里提交</span>`, "pset");
  return s;
}
function newPersonDrawer() {
  if (!FPED?.isNew) { const d = fops().defaults || {}; FPED = {name: "", image: d.image || "", run_cmd: d.run_cmd || "", note: "", isNew: true}; }
  return dHead(`<span class="fav">+</span>`, "添加组内人员", "用于分配服务器，镜像与启动命令按默认预填") + `<div class="db">${dSec("设置", personForm(), `<span class="sm mut">换人、开新的时按这里提交</span>`, "pset")}</div>`;
}
// 添加和修改人员共用字段；独立添加抽屉与按钮旁浮窗各自管理草稿。
function personFields(draft, fresh, defaults = false) {
  const inp = (id, k, ph) => `<input id="${id}" class="fld-in wide" value="${esc(draft[k])}" placeholder="${ph}" autocomplete="off" spellcheck="false">`;
  return `<div class="pform">${fresh ? `<label for="fpname">名字</label>${inp("fpname", "name", "也是平台作业名：字母、数字、_ ~ -")}` : ""}
    <label for="fpimg">镜像</label>${inp("fpimg", "image", "写全：仓库地址/项目/名字:标签")}
    <label for="fpcmd">启动命令</label>${inp("fpcmd", "run_cmd", "比如 /etc/init.d/ssh restart && sleep infinity")}
    ${defaults ? "" : `<label for="fpnote">备注</label>${inp("fpnote", "note", "可不填")}`}</div>`;
}
function personForm() {
  return personFields(FPED, true) + `<div class="rn">${fopBtn("psave", "保存", "pri")}${fopBtn("pcancel", "取消")}</div>
    ${FPED.err ? `<div class="rn-err">${esc(FPED.err)}</div>` : ""}`;
}
const personTrigger = (act, name, place) => `${act}-${place}-${name}`;
function personSettingsPop(act, n, place, label, cls = act === "pdel" ? "btn danger" : "btn") {
  const open = popIs(act, n) && POP.place === place, remove = act === "pdel";
  const btn = `<button class="${cls}" id="${esc(personTrigger(act, n, place))}"
    data-fop="${act}" data-name="${esc(n)}" data-place="${place}" aria-haspopup="dialog" aria-expanded="${open}">${esc(label)}</button>`;
  if (!open) return popConfirm(btn, false);
  const body = (remove ? `<p>确定删除组内人员 ${esc(n)}？</p>` : personFields(POP.draft, false, act === "pdef"))
    + (POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "");
  const go = `<button class="btn pri${remove ? " dz" : ""}" data-fop="person-pop-save" ${POP.busy ? "disabled" : ""}>${remove ? "删除组内人员" : "保存"}</button>`;
  return popConfirm(btn, true, body, go, !remove);
}
function givePop(n, place) {
  const open = popIs("pgive", n) && POP.place === place;
  const btn = `<button class="btn" id="${esc(personTrigger("pgive", n, place))}"
    data-fop="pgive" data-name="${esc(n)}" data-place="${place}" aria-haspopup="dialog" aria-expanded="${open}"
    ${fops().op?.active ? "disabled" : ""}>${icon("server")}分配一台</button>`;
  return popConfirm(btn, open, open ? givePicker(n) : "", "", true);
}
// 分配一台：先挑一台（在用的换人、池里还有空就开新的），点了打开那台的抽屉，向导里人已选好
function givePicker(n) {
  const dis = fops().op?.active ? "disabled" : "";
  const b = (attrs, av, t, sub, dot) => `<button class="pchip" data-fop="wiz" data-name="${esc(n)}" ${attrs} ${dis}><span class="fav sm">${av}${dot ? `<span class="cdot" style="background:${dot}"></span>` : ""}</span><span class="pc-t"><b>${t}</b><span>${sub}</span></span></button>`;
  const rows = fPools().map(([p, priv]) => {
    const bs = poolMembers(p).map(x => x.holder === n || x.state === "down" ? "" : b(`data-kind="swap" data-id="${esc(x.id)}"`, esc(pabbr(x.holder)), esc(x.holder), `${esc(x.mine ? "自用 " + x.id : x.port)} · ${x.state ? FSN[x.state] : "还没探到"}`, fDot(x)));
    const open = poolOpenState(p, priv);
    if (open.canOpen) bs.push(b(`data-kind="open" data-pool="${esc(p)}"`, "+", "开新的", open.canCards == null ? "端口自动挑" : `还能开 ${open.canCards} 卡 · 端口自动挑`));
    return bs.join("") ? `<div class="pg-row"><span class="k" ${tip(p || "没写资源池")}>${priv ? "专用池" : "公用池"}</span><div class="pchips">${bs.join("")}</div></div>` : "";
  }).join("");
  return `<div class="wz-q">把哪一台分配给 ${esc(n)}？<span class="sm mut">点一台打开它的向导，${esc(n)} 已经选好；在跑实验的在向导里还要再确认</span></div>
    <div class="wz-pp">${rows || `<div class="sm mut">没有能分配的服务器。</div>`}</div>`;
}
// 服务器卡标题行上的一段（#1109 精简）：仅展示最近核对时间与平台在线/异常状态，重连与退出收进「更多 ▾」与「自动运维」
function syncLine() {
  const o = fops(), pf = o.platform, ss = o.session || {}, bad = (pf?.issues || []).length;
  const partial = !!pf?.partial, rl = reloginState(ss);
  const pfTs = safeTs(pf?.t), poolsTs = safeTs(o.pools_t);
  const left = pf && pfTs
    ? `<span ${tip(poolsTs ? `资源池与镜像 ${poolsTs} 读的${bad || partial ? "" : " · 全部对得上"}` : (bad || partial ? "" : "与平台全部对得上"))}>${pfTs} 核对</span>`
    : "未核对";
  const parts = [left];
  if (bad) parts.push(`<span style="color:var(--bad)">${bad} 条核对提示</span>`);
  if (partial) {
    parts.push(`<span${bad ? "" : ' style="color:var(--warn)"'} ${tip((bad ? "" : "已登记主机均已核对；") + "平台作业总表超过单页上限仅核对首页，未登记作业与运行中 GPU 卡数统计可能不全")}>仅核对首页</span>`);
  }
  if (canOps()) {
    if (rl === "tripped") parts.push(`<span style="color:var(--bad)" ${tip(ss.tripped_why || "自动续登失败")}>续登已暂停</span>`);
    else if (rl === "backoff") parts.push(`<span style="color:var(--warn)" ${tip(reloginBackoffText(ss))}>${esc(reloginBackoffText(ss, {short: true}))}</span>`);
    else if (rl === "cooldown") parts.push(`<span style="color:var(--warn)" ${tip(ss.cooldown_why || "防异地互踢冷却中")}>续登冷却中</span>`);
    else if (ss.logged_in) parts.push("在线");
    else if (rl === "manual_logout") parts.push(`<span style="color:var(--warn)">已退出</span>`);
    else parts.push(`<span style="color:var(--warn)">未登录</span>`);
  }
  return `<span class="sm mut">${parts.join(" · ")}</span>`;
}
// 组内统一「自动运维」模块（#338/#1109）：整合保活守护（POST /fleet/op/guard）、自动续租与平台异常停机自动拉起（POST /fleet/op/auto_config）
let GDERR = null, GDPEND = {}, GDDRAFT = null;           // GDPEND：拨了还没存好的开关（id → 开或关）；GDDRAFT：守护时间草稿 {idle_min, watch_min, busy, err, msg}
const gdVal = k => GDDRAFT && k in GDDRAFT ? GDDRAFT[k] : fops().guard?.[k];
const gdLimits = () => ({idle_min: [Math.floor((D.fleet?.interval || 600) / 60), 1440], watch_min: [0, 60]});
const GD_IN = {idle_min: ["gdidle", "空闲多久开"], watch_min: ["gdwatch", "开后盯多久"]};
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
const gdHint = bad => bad.map(k => `${GD_IN[k][1]}填 ${gdLimits()[k][0]} 到 ${gdLimits()[k][1]} 的整数分钟`).join("；");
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
  auto_relogin_lead_h: {id: "ac-rll", lo: 1, hi: 24, step: "any", label: "临期提前续登", unit: "小时"},
  auto_relogin_cool_min: {id: "ac-rlc", lo: 5, hi: 240, step: "1", label: "异地互踢冷却", unit: "分钟"},
  auto_renew_h: {id: "ac-rwh", lo: 1, hi: 72, step: "any", label: "温和自动续租窗口", unit: "小时"},
  auto_renew_drain_h: {id: "ac-rdh", lo: 0.5, hi: 12, step: "any", label: "硬排空提前量", unit: "小时"},
  force_warn_min: {id: "ac-fwm", lo: 0, hi: 360, step: "1", label: "临期强续预警", unit: "分钟"},
  grace_stop_min: {id: "ac-gsm", lo: 0, hi: 360, step: "1", label: "强续前优雅停", unit: "分钟"},
  force_renew_min: {id: "ac-frm", lo: 0, hi: 180, step: "1", label: "临期强续门槛", unit: "分钟"},
  auto_recover_min: {id: "ac-rcm", lo: 1, hi: 60, step: "1", label: "连续失联门槛", unit: "分钟"},
  auto_recover_cool_min: {id: "ac-rcc", lo: 5, hi: 240, step: "1", label: "核对冷却", unit: "分钟"},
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
      errs.push(`${m.label}须在 ${m.lo}–${m.hi} ${m.unit}之间`);
      continue;
    }
    body[k] = v;
    changed ||= v !== Number(cur[k]);
  }
  if (!bad.includes("force_warn_min") && !bad.includes("force_renew_min") && body.force_renew_min > body.force_warn_min) {
    bad.push("force_renew_min");
    errs.push("临期强续门槛不能大于临期强续预警");
  }
  if (!bad.includes("grace_stop_min") && body.grace_stop_min > 0) {
    if (!bad.includes("force_renew_min") && body.grace_stop_min < body.force_renew_min) {
      bad.push("grace_stop_min");
      errs.push("强续前优雅停不能小于临期强续门槛");
    } else if (!bad.includes("force_warn_min") && body.force_warn_min > 0 && body.grace_stop_min > body.force_warn_min) {
      bad.push("grace_stop_min");
      errs.push("强续前优雅停不能大于临期强续预警");
    } else if (!bad.includes("auto_renew_h") && body.grace_stop_min > body.auto_renew_h * 60) {
      bad.push("grace_stop_min");
      errs.push("强续前优雅停不能大于温和自动续租窗口");
    }
  }
  if (!bad.includes("auto_renew_drain_h") && !bad.includes("auto_renew_h") && body.auto_renew_drain_h > body.auto_renew_h) {
    bad.push("auto_renew_drain_h");
    errs.push("硬排空提前量不能大于温和自动续租窗口");
  }
  return {bad, errs, body: !bad.length && changed ? body : null};
}
const autoPayload = () => !ACFG?.busy && !GDDRAFT?.busy && canOps() ? autoCheck().body : null;
function autoSyncSave() {
  const {bad, errs} = autoCheck(), gd = gdCheck(), hint = document.querySelector("[data-achint]");
  const allErrs = [...errs, ...(gd.bad.length ? [gdHint(gd.bad)] : [])];
  document.querySelector("[data-acsave]")?.toggleAttribute("disabled", !autoAnyPayload());
  document.querySelector("[data-acreset]")?.toggleAttribute("disabled", !autoAnyDraft() || autoAnyBusy());
  if (hint) { hint.textContent = allErrs.join("；"); hint.hidden = !allErrs.length; }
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
    if (ACFG === state) ACFG = {draft: null, busy: false, err: null, msg: "自动运维设置已保存并热生效"};
  } else {
    if (gdErr && GDDRAFT) GDDRAFT.err = gdErr;
    if (ACFG === state) {
      if (acOk && gdErr) { state.msg = "自动运维设置已保存并热生效"; state.err = `自动运维已保存，但保活守护保存失败：${gdErr}`; }
      else if (gdOk && acErr) { state.msg = "保活守护时间已保存"; state.err = `保活守护已保存，但自动运维保存失败：${acErr}`; }
      else if (acErr && gdErr) state.err = `自动运维保存失败：${acErr}；保活守护保存失败：${gdErr}`;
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
      label: "与平台核对",
      sub: "核对作业端口、补存克隆与镜像",
      ico: "cloud",
      disabled: disOp,
      attrs: 'data-fop="sync"',
      tip: "读作业列表，逐台核对作业名、资源池、端口 22→port，更新开机参数，补存克隆配置；再读资源池规格、挂载卷与镜像。只读，不改平台上的作业",
    });
  }
  items.push({
    id: "fleet-pools",
    label: "池余量",
    sub: safeTs(o.pools_t) ? `${safeTs(o.pools_t)} 查询` : "查看各池规格实时空卡",
    ico: "server",
    attrs: 'data-fop="pools"',
    tip: "查看平台各资源池规格与实时可用余量，支持只读刷新",
  });
  items.push({
    id: "auto-ops-fleet",
    label: "自动运维",
    sub: `保活守护 ${gdOn} 台 · 续登/续租/拉起`,
    ico: "shield",
    drw: DH.auto(),
    dot: aoDot,
    tip: "打开「自动运维」抽屉：统一管理平台自动续登、保活守护、自动续租与平台异常停机自动拉起",
  });
  if (ops) {
    items.push({sep: true});
    const abnormal = rl === "tripped" || rl === "backoff" || rl === "cooldown" || rl === "manual_logout" || !ss.logged_in;
    items.push({
      label: RCONN_BUSY ? "重连中…" : abnormal ? "重新连接平台" : "刷新平台登录",
      sub: abnormal ? (rl === "tripped" ? "解除暂停并重连" : "无验证码重连平台") : "刷新当前登录令牌",
      ico: "renew",
      dot: rl === "tripped" ? "var(--bad)" : abnormal ? "var(--warn)" : "",
      disabled: disRconn,
      attrs: 'data-fop="reconnect"',
      tip: "强制刷新一次平台登录令牌（无验证码，不触发续租或关机）",
    });
    if (ss.logged_in) {
      items.push({
        label: "退出平台登录",
        sub: "删除本地令牌并暂停自动续登",
        ico: "power",
        danger: true,
        disabled: disOp,
        attrs: 'data-fop="logout"',
        tip: "忘掉看板手里的平台令牌（钥匙串里存的也删掉，并暂停后台自动抢登直到重连）",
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
    label: "更多",
    ariaLabel: "更多平台操作（与平台核对、池余量、自动运维与平台登录）",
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
    const m = AUTO_NUMS[k];
    return `<label for="${m.id}">${m.label}（${m.unit}）<input id="${m.id}" class="fld-in ao-in" type="number" inputmode="decimal" min="${m.lo}" max="${m.hi}" step="${m.step}" data-acnum="${k}" value="${esc(dr[k] ?? "")}" aria-invalid="${acBad.includes(k)}" aria-describedby="achint"${!ops || autoAnyBusy() ? " disabled" : ""}></label>`;
  };
  const acSw = (k, title, sub) => `<div class="ao-sec-hd"><div><b>${title}</b><div class="sm mut">${sub}</div></div>
    <label class="sw"><input type="checkbox" role="switch" data-acsw="${k}" ${dr[k] ? "checked" : ""}${!ops || autoAnyBusy() ? " disabled" : ""} aria-label="${title}"><i></i></label></div>`;
  const rlState = reloginState(ss, cur.auto_relogin);
  const rlTripped = rlState === "tripped", rlBackoff = rlState === "backoff", rlCool = rlState === "cooldown", rlManualOut = rlState === "manual_logout";
  const bo = rlBackoff ? reloginBackoffInfo(ss) : null;
  const rlOnline = !!(ss.logged_in && ss.state !== "expired" && !rlTripped && !rlBackoff && !rlCool && !rlManualOut);
  const rlAbnormal = rlTripped || rlBackoff || rlCool || rlManualOut;
  const rlBadgeCls = rlTripped ? "b-bad" : "b-warn";
  const rlBadgeTxt = rlTripped ? "自动续登 已暂停"
    : rlBackoff ? (bo ? `自动续登 重试中 ${bo.attempts}/${bo.max}` : "自动续登 重试中")
    : rlCool ? "自动续登 冷却中" : "平台已手动退出";
  const untilN = finiteNum(ss.until), untilTs = safeTs(untilN);
  const reloginTs = safeTs(ss.relogin_at), probeTs = safeTs(ss.probe_t), coolTs = safeTs(ss.cooldown_until);
  const rTxt = reloginReasonText(ss.relogin_reason);
  const rlKv = [
    ["当前登录态", ss.logged_in && ss.state !== "expired"
      ? `在线${untilTs ? ` · ${untilTs} 到期（约剩 ${dur(Math.max(0, untilN - D.generated))}）` : ""}`
      : rlManualOut ? "已手动退出" : ss.state === "expired" ? `已失效${ss.lost_why ? `（${esc(ss.lost_why)}）` : ""}` : "未登录"],
    ...(rlBackoff ? [["重试进度", esc(reloginBackoffText(ss))]] : []),
    ...(reloginTs ? [["最近续登", `${reloginTs}${rTxt ? ` · ${esc(rTxt)}` : ""}`]] : []),
    ...(probeTs ? [["最近检查", `${probeTs}${ss.probe_err ? ` · 异常：${esc(ss.probe_err)}` : " · 正常"}`]] : []),
  ];
  const rlAlert = rlTripped
    ? `<div class="rn-err" role="alert">自动续登已暂停：${esc(ss.tripped_why || "自动登录失败")}（账号认证出错或重试次数用尽，排查后点击「重新连接」恢复）</div>`
    : rlBackoff
    ? `<div class="rn-state warn" role="status">自动续登等待重试（${esc(reloginBackoffText(ss))}）；平台恢复后将自动重试，也可点击下方「立即重连」</div>`
    : rlCool
    ? `<div class="rn-state" role="status">防异地互踢冷却中${coolTs ? `（至 ${coolTs}）` : ""}：${esc(ss.cooldown_why || "短时间内再次被踢下线")}</div>`
    : "";
  const rlAct = ops
    ? `<div class="rn">${reconnectBtn(rlTripped ? "解除暂停并重连" : rlOnline ? "重新连接" : "立即重连", {
      pri: rlTripped,
      id: "ao-reconnect",
      hint: rlOnline ? "强制刷新一次平台登录令牌（无验证码，不触发续租或关机）" : "解除暂停/冷却并单次无感重连平台，不触发续租或关机",
    })}${ss.logged_in ? `<button type="button" class="btn mini-btn" data-fop="logout" ${fops().op?.active ? "disabled" : ""} ${tip("删除本地平台令牌并暂停后台自动续登直到手动重连")}>退出平台</button>` : ""}</div>` : "";
  const rlErr = FERR ? `<div class="rn-err" role="alert">${esc(FERR)}</div>` : "";
  const flow = `<ol class="gd-flow">
      <li><b>GPU 连着空 ${esc(fops().guard?.idle_min ?? "—")} 分钟</b><span class="sm mut">没有实验也没有保活才算空。约 ${iv} 分钟探一次，有一次没探到就重新计时</span></li>
      <li><b>开保活</b><span class="sm mut">开之前再看一眼 GPU，有别的进程就不开。正在做平台操作的那台不碰</span></li>
      <li><b>在服务器上盯 ${esc(fops().guard?.watch_min ?? "—")} 分钟</b><span class="sm mut">每 20 秒看一次 GPU，出现实验或这人自己开的保活就让出。盯完之后靠每次探测，见到别的负载照样让出</span></li></ol>`;
  const gdRow = x => { const pend = x.id in GDPEND, on = pend ? GDPEND[x.id] : !!x.guard?.on;
    return `<div class="gd-row">${pfav(x.holder, `<span class="cdot" style="background:${fDot(x)}"></span>`)}
      <div class="fc-t"><b>${esc(x.holder)}</b><span class="sm mut">${esc(x.id)} · ${esc(x.guard?.status === "off" ? gdSit(x) : guardText(x))}</span></div>${gdIcon(x)}
      <label class="sw" ${tip(on ? "关掉：不再自动开（已开的照样让路）" : "打开：GPU 连着空闲就自动开保活")}><input type="checkbox" role="switch" data-gd="${esc(x.id)}" ${on ? "checked" : ""} ${pend ? "disabled" : dis} aria-label="${esc(x.holder)}（${esc(x.id)}）的保活守护"><i></i></label></div>`; };
  const allOrd = srvOrder().map(srvById).filter(Boolean);
  const list = allOrd.filter(x => !x.mine && x.guard?.status !== "worker");
  const wkOwned = [...(F.mine || []), ...allOrd.filter(x => !x.mine && x.guard?.status === "worker")];
  const grp = (t, xs, f = gdRow) => xs.length ? `<div class="gd-h">${t}</div><div class="gd-rows">${xs.map(f).join("")}</div>` : "";
  const own = x => `<div class="gd-row">${pfav(x.holder)}<div class="fc-t"><b>${esc(x.holder)}</b><span class="sm mut">${esc(x.id)} · worker 在管保活，不用守护</span></div></div>`;
  const srvs = grp("公用池 · 默认开", list.filter(x => x.public)) + grp("专用池 · 默认关", list.filter(x => !x.public)) + grp("worker 托管保活", wkOwned, own);
  const reloginSum = `提前 ${dr.auto_relogin_lead_h} 小时续登 · 互踢冷却 ${dr.auto_relogin_cool_min} 分钟`;
  const guardSum = `空闲 ${gdVal("idle_min") ?? "—"} 分钟开 · 开后盯 ${gdVal("watch_min") ?? "—"} 分钟`;
  const renewSum = `温和窗口 ${dr.auto_renew_h}h · 硬排空 ${dr.auto_renew_drain_h}h · 预警 ${dr.force_warn_min}m · 优雅停 ${dr.grace_stop_min}m · 强续 ${dr.force_renew_min}m${dr.auto_renew_ignore_mine_lw ? " · 忽略自用本地盘写入" : ""}`;
  const recoverSum = `连续失联 ${dr.auto_recover_min} 分钟核对 · 冷却 ${dr.auto_recover_cool_min} 分钟`;
  return dHead(`<span class="fav">${icon("shield")}</span>`, "自动运维", "平台续登、保活守护、自动续租与异常拉起", "", helpTip("scm_auto"))
    + `<div class="db ao-body" id="fleet-auto-ops">
      ${rlAbnormal ? `<div class="ao-tags"><span class="badge ${rlBadgeCls}">${rlBadgeTxt}</span></div>` : ""}
      <section class="ao-sec" id="ao-relogin">
        ${acSw("auto_relogin", "平台自动续登", "定期检查登录状态并在临期或掉线时自动续登，连续出错或异地互踢时自动减速暂停")}
        <div class="ao-sum">${esc(reloginSum)}</div>
        <details class="dfold ao-fold" data-aofold="relogin"${foldOpen("relogin") ? " open" : ""}><summary>参数阈值</summary>
          <div class="ao-grid">${acNum("auto_relogin_lead_h")}${acNum("auto_relogin_cool_min")}</div>
        </details>
        ${kvHtml(rlKv)}${rlAlert}${rlAct}${rlErr}
      </section>
      <section class="ao-sec" id="ao-guard">
        <div class="ao-sec-hd"><div><b>保活守护</b><div class="sm mut">GPU 连着空闲时自动开保活防止被平台释放，有负载时自动让出</div></div><span class="sm mut nw">已开 ${gdOn} 台</span></div>
        <div class="ao-sum">${esc(guardSum)}</div>
        <details class="dfold ao-fold" data-aofold="guard"${foldOpen("guard") ? " open" : ""}><summary>参数阈值</summary>
          <div class="ao-grid">${gdNum("gdidle", "空闲多久开（分钟）", "idle_min")}${gdNum("gdwatch", "开后盯多久（分钟）", "watch_min")}</div>
          <div class="rn-err" id="gdhint" data-gdhint role="status"${gdBad.length ? "" : " hidden"}>${esc(gdHint(gdBad))}</div>
        </details>
        ${GDDRAFT?.err && GDDRAFT.err !== ACFG?.err ? `<div class="rn-err" role="alert">${esc(GDDRAFT.err)}</div>` : ""}
        ${GDERR ? `<div class="rn-err" role="alert">${esc(GDERR)}</div>` : ""}
        <details class="rk-more" data-aorec ${AO_REC_OPEN ? "open" : ""}><summary>规则说明与最近记录</summary>${flow}${AO_REC_OPEN ? `<div style="margin-top:8px">${recSlice({cat: "keepalive"}, 10, "还没有开保活或让出的记录。")}</div>` : ""}</details>
        <div>${srvs}</div>
      </section>
      <section class="ao-sec" id="ao-renew">
        ${acSw("pool_auto_renew", "算力池优雅自动续租", "算力池 SCM 常驻机按软截止控流、排空、优雅停与滚动错峰自动续租")}
        <div style="margin-top:4px">${acSw("auto_renew", "组内他人机自动续租", "对未入池组内机与非池自用机执行空闲温和续租与临期强续保卡")}</div>
        <div class="ao-sum">${esc(renewSum)}</div>
        <details class="dfold ao-fold" data-aofold="renew"${foldOpen("renew") ? " open" : ""}><summary>参数阈值</summary>
          <div class="ao-grid">${acNum("auto_renew_h")}${acNum("auto_renew_drain_h")}${acNum("force_warn_min")}${acNum("grace_stop_min")}${acNum("force_renew_min")}</div>
          <label class="ac-chk"><input type="checkbox" data-acsw="auto_renew_ignore_mine_lw" ${dr.auto_renew_ignore_mine_lw ? "checked" : ""}${!ops || autoAnyBusy() ? " disabled" : ""}><span>温和续租忽略非池自用机本地盘写入风险<span class="sm mut">（组内他人机仍严格拦住本地盘大写入）</span></span></label>
        </details>
      </section>
      <section class="ao-sec" id="ao-recover">
        ${acSw("auto_recover", "平台异常停机自动拉起", "故障待修约 1 分钟轻巡检，确认停机后按克隆配置拉起，提交发出后自动停用防止重复开机")}
        <div class="ao-sum">${esc(recoverSum)}</div>
        <details class="dfold ao-fold" data-aofold="recover"${foldOpen("recover") ? " open" : ""}><summary>参数阈值</summary>
          <div class="ao-grid">${acNum("auto_recover_min")}${acNum("auto_recover_cool_min")}</div>
        </details>
      </section>
    </div>
    <footer class="dft ao-dft">
      <div class="rn-err" id="achint" data-achint role="status"${allErrs.length ? "" : " hidden"}>${esc(allErrs.join("；"))}</div>
      ${ACFG?.err ? `<div class="rn-err" role="alert">${esc(ACFG.err)}</div>` : ""}
      ${ACFG?.msg ? `<div class="rn-state" role="status">${esc(ACFG.msg)}</div>` : ""}
      <div class="ao-foot">
        <span class="sm mut">${ops ? "保存后立即热生效，无需重启看板服务。" : opsNote()}</span>
        ${ops ? `<div class="ao-foot-acts"><button class="btn" data-acreset ${!autoAnyDraft() || autoAnyBusy() ? "disabled" : ""}>重置</button><button class="btn pri" data-acsave ${!autoAnyPayload() ? "disabled" : ""}>${autoAnyBusy() ? "保存中…" : "保存自动运维设置"}</button></div>` : ""}
      </div>
    </footer>`;
}
// 平台资源池实时可用余量（#328/#917）：展示所有平台资源池与规格余量，无有效会话时按需自动无感登录并只读刷新
const poolEmptyText = t => t ? `上次查询（${ts(t)}）时该池暂无可用规格（可能已满）` : "还没读过这个池的规格列表：先点「与平台核对」或在「池余量」里点「刷新余量」";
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
      else pop.note = "已从平台刷新最新余量";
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
    const q = String(s.isSchedule) === "0" ? "不可排队" : (s.queueNum ? `排队 ${s.queueNum}` : "");
    return `<div class="pp-sp"><span>${esc(nm)}</span><span class="nw" style="color:var(${zero ? "--mut" : "--ok"})">空 ${esc(av ?? "—")} / ${esc(tot ?? "—")}${q ? ` · <span class="mut">${esc(q)}</span>` : ""}</span></div>`;
  };
  const poolCard = ([name, p]) => {
    const specs = p?.specs || [];
    const sub = specs.length ? `<div class="pp-specs">${specs.map(specRow).join("")}</div>`
      : `<div class="sm mut">${esc(o.pools_t ? "暂无可用（可能已满）" : "尚未查询")}</div>`;
    return `<div class="pp-item"><div class="pp-hd"><b>${esc(name)}</b><span class="badge ${p?.private ? "b-ok" : "b-mute"}">${p?.private ? "专用" : "公用"}</span></div>${sub}</div>`;
  };
  return {
    open,
    keep: true,
    popCls: "pop-md",
    body: () => `<div class="pools-pop">
      <div class="sm mut">${safeTs(o.pools_t) ? `更新时间：${esc(safeTs(o.pools_t))}` : "尚未查询过平台余量"}</div>
      ${reloginState(ss) === "tripped" ? `<div class="pop-w sm">平台自动续登已暂停（${esc(ss.tripped_why || "登录失败")}），点「刷新余量」将尝试单次重连并刷新。</div>`
        : reloginState(ss) === "backoff" ? `<div class="pop-w sm">平台自动续登等待重试（${esc(reloginBackoffText(ss))}），点「刷新余量」将尝试单次重连并刷新。</div>`
        : !logged ? `<div class="sm mut">当前无热登录态，点「刷新余量」将自动无感登录并刷新。</div>` : ""}
      ${POP?.note ? `<div class="sm mut" role="status">${esc(POP.note)}</div>` : ""}
      ${POP?.err ? `<div class="rn-err" role="alert">${esc(POP.err)}</div>` : ""}
      ${entries.length ? entries.map(poolCard).join("") : `<div class="sm mut">暂无资源池记录，请先点「刷新余量」或「与平台核对」。</div>`}
    </div>`,
    go: () => canRef ? `<button class="btn pri" data-fop="pools-refresh" ${POP?.busy || o.op?.active ? "disabled" : ""} ${tip("从平台发一次只读查询刷新余量（无有效会话时自动无感登录；60 秒内重复点击返回缓存）")}>${POP?.busy ? "刷新中…" : "刷新余量"}</button>` : "",
  };
}
// 「与平台核对」未登记运行中作业一键登记为组内服务器或纳管为自用主机（仅限内网管理员，服务端 lan=True 强校验，#890/#1100）
function unlistedEligibility(row) {
  if (!row || row.sid) return {ok: false, reason: "已登记", owner: null};
  if (LIVE && (!ME || !ME.admin)) return {ok: false, reason: "仅管理员可用", owner: null};
  if (LIVE && ME?.entry !== "lan") return {ok: false, reason: "仅限内网入口登记/纳管", owner: null};
  if (row.ip && !row.ssh) return {ok: false, reason: "未能换算节点 SSH 地址", owner: null};
  if (row.ip && !row.port) return {ok: false, reason: "缺少合法 22 端口映射", owner: null};
  const owner = LIVE ? String(ME?.fleet_person || "").trim() : "ME";
  return {ok: true, reason: "", owner: owner || null};
}
function unlistedConnHtml(row) {
  return row.ssh && row.port ? `<code>ssh -p ${esc(row.port)} ${esc(row.ssh)}</code>`
    : row.ip && row.port ? `${esc(row.ip)}:${esc(row.port)}` : "提交时由平台核对补全";
}
async function registerUnlistedAct(jid) {
  if (!popIs("register", jid) || POP.busy) return;
  const pop = POP;
  const holder = String(pop.draft?.holder || "").trim(), sid = String(pop.draft?.id || "").trim();
  if (!holder) { pop.err = "请填写或选择持有人"; render(false); return; }
  document.activeElement?.blur();
  pop.busy = true; pop.err = null; render(false);
  try {
    const r = await postJSON("api/fleet/register", {job_id: jid, holder, ...(sid ? {id: sid} : {})});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (j.ops) OPS = j.ops;
    if (POP === pop) { FFOCUS = pop.trigger; popClose(); }
    ADOPT_ST = {id: j.id, kind: "server", msg: j.msg || `已登记为组内服务器 ${j.id}`};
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
    ADOPT_ST = {id: j.id, kind: "host", msg: j.msg || `已纳管为自用主机 ${j.id}`};
    render(false);
    collectNow(true);
  } catch (e) {
    if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); }
    render(false);
  }
}
function registerPop(row) {
  const jid = String(row.id || ""), open = popIs("register", jid), dis = fops().op?.active ? "disabled" : "";
  const btn = `<button type="button" class="btn mini-btn pri" id="freg-${esc(jid)}" data-fop="register-pick" data-id="${esc(jid)}" aria-haspopup="dialog" aria-expanded="${open}" ${dis} ${tip("将该未登记运行中作业一键登记为组内服务器并记录开机参数（不安装 worker）")}>登记组内</button>`;
  if (!open) return popConfirm(btn, false);
  const dr = POP.draft || {holder: row.suggested_holder || "", id: row.suggested_id || ""};
  const ppl = Object.keys(fops().people || {}).sort(byName);
  const listId = `freg-people-${esc(jid)}`;
  const body = `<div class="adopt-pop">
    <b>登记作业 ${esc(row.name)} 为组内服务器？</b>
    <div class="rn-note">将加入组内服务器列表并记录开机参数，不安装、不拉起 worker；看板随后自动采集检查状态。</div>
    <div class="kv"><span>资源池</span><span>${esc(row.pool || "—")}</span><span>连接</span><span>${unlistedConnHtml(row)}</span>${row.gpu ? `<span>GPU</span><span>${esc(row.gpu)} 卡</span>` : ""}</div>
    <div class="pform">
      <label class="freg-lbl" for="freg-holder">持有人</label>
      <div class="freg-fld">
        <input id="freg-holder" class="fld-in wide" list="${listId}" data-pop-field="holder" value="${esc(dr.holder || "")}" placeholder="填写或选择组员名（如 ALICE）" autocomplete="off" spellcheck="false"${POP.busy ? " disabled" : ""}>
        <datalist id="${listId}">${ppl.map(n => `<option value="${esc(n)}"></option>`).join("")}</datalist>
        <div class="sm mut">已有组员可下拉选择，新名字将自动加入人员名册</div>
      </div>
      <label for="freg-id">服务器 ID</label>
      <input id="freg-id" class="fld-in wide" data-pop-field="id" value="${esc(dr.id || "")}" placeholder="留空自动按 节点-端口 推导" autocomplete="off" spellcheck="false"${POP.busy ? " disabled" : ""}>
    </div>
    ${POP.err ? `<div class="rn-err" role="alert">${esc(POP.err)}</div>` : ""}
  </div>`;
  const go = `<button type="button" class="btn pri" data-fop="register-go" data-id="${esc(jid)}" ${POP.busy || fops().op?.active ? "disabled" : ""}>${POP.busy ? "登记中…" : "确认登记"}</button>`;
  return popConfirm(btn, true, body, go, true);
}
function adoptPop(row, elg) {
  const jid = String(row.id || ""), open = popIs("adopt", jid), dis = fops().op?.active ? "disabled" : "";
  const btn = `<button type="button" class="btn mini-btn" id="fadopt-${esc(jid)}" data-fop="adopt-pick" data-id="${esc(jid)}" aria-haspopup="dialog" aria-expanded="${open}" ${dis} ${tip("将该未登记运行中作业纳管为你的自用常驻调度主机，看板下一轮采集自动拉起 worker")}>纳管自用</button>`;
  if (!open) return popConfirm(btn, false);
  const sid0 = row.restore_id || row.suggested_id || "";
  const dr = POP.draft || {id: sid0, label: sid0 ? `${sid0}（自用）` : ""};
  const unbound = LIVE && !elg.owner;
  const body = `<div class="adopt-pop">
    <b>纳管作业 ${esc(row.name)} 为自用主机？</b>
    <div class="rn-note">将登记为你的自用常驻调度主机${elg.owner ? `（归属 <b>${esc(elg.owner)}</b>）` : ""}，看板下一轮采集会在该机自动拉起 worker（请确认这台机不是给其他组员独用的）。${row.restore_id ? `将恢复同地址端口已归还主机 <code>${esc(row.restore_id)}</code>。` : ""}</div>
    ${unbound ? `<div class="rn-err" role="alert">${esc(ME?.fleet_person_error || "当前账号未绑定组内人员，无法登记自用主机归属")}</div>` : ""}
    <div class="kv"><span>资源池</span><span>${esc(row.pool || "—")}</span><span>连接</span><span>${unlistedConnHtml(row)}</span>${row.gpu ? `<span>GPU</span><span>${esc(row.gpu)} 卡</span>` : ""}</div>
    <div class="pform">
      <label for="fadopt-id">主机 ID</label>
      <input id="fadopt-id" class="fld-in wide" data-pop-field="id" value="${esc(dr.id || "")}" placeholder="留空自动按 节点-端口 推导" autocomplete="off" spellcheck="false"${POP.busy || unbound ? " disabled" : ""}${row.restore_id ? " readonly" : ""}>
      <label for="fadopt-label">显示标签</label>
      <input id="fadopt-label" class="fld-in wide" data-pop-field="label" value="${esc(dr.label || "")}" placeholder="留空默认 主机ID（自用）" autocomplete="off" spellcheck="false"${POP.busy || unbound ? " disabled" : ""}>
    </div>
    ${POP.err ? `<div class="rn-err" role="alert">${esc(POP.err)}</div>` : ""}
  </div>`;
  const go = `<button type="button" class="btn pri" data-fop="adopt-go" data-id="${esc(jid)}" ${POP.busy || unbound || fops().op?.active ? "disabled" : ""}>${POP.busy ? "纳管中…" : "确认纳管"}</button>`;
  return popConfirm(btn, true, body, go, true);
}
function unlistedCard() {
  if (LIVE && ME && !ME.admin) return "";
  const pf = fops().platform, rows = (pf?.running || []).filter(r => !r.sid);
  const fbLink = ADOPT_ST?.id ? (ADOPT_ST.kind === "server"
    ? ` · <a href="${esc(DH.srv(ADOPT_ST.id))}" data-drw="${esc(DH.srv(ADOPT_ST.id))}">查看服务器详情</a>`
    : ` · <a href="${esc(DH.host(ADOPT_ST.id))}" data-drw="${esc(DH.host(ADOPT_ST.id))}">查看主机详情</a>`) : "";
  const feedback = ADOPT_ST ? `<div class="rn-state" id="fleet-adopt-msg" role="status">${esc(ADOPT_ST.msg)}${fbLink}</div>` : "";
  if (!rows.length) return feedback ? `<div class="card" id="fleet-unlisted">${feedback}</div>` : "";
  const tr = r => {
    const elg = unlistedEligibility(r);
    const meta = [r.ssh && r.port ? `${fNode(r.ssh)}:${r.port}` : (r.ip && r.port ? `${r.ip}:${r.port}` : ""),
      r.suggested_id ? `ID ${r.suggested_id}` : "",
      r.gpu ? `${r.gpu} 卡` : "", r.image ? String(r.image).split("/").pop() : ""].filter(Boolean).join(" · ");
    const act = elg.ok ? `<div class="u-acts">${registerPop(r)}${adoptPop(r, elg)}</div>`
      : `<span class="sm mut" ${tip(elg.reason === "仅限内网入口登记/纳管" ? "登记组内服务器与纳管自用主机仅限在实验室局域网入口操作" : elg.reason)}>${esc(elg.reason)}</span>`;
    return `<tr>
      <td class="nw"><b>${esc(r.name || "—")}</b><div class="sm mut">${r.created ? esc(fcr(r.created)) + " 创建" : ""}${r.left ? ` · 剩 ${esc(r.left)}` : ""}</div></td>
      <td class="sm nw">${esc(r.pool || "—")}</td>
      <td class="sm">${meta ? `<code>${esc(meta)}</code>` : `<span class="mut">—</span>`}</td>
      <td class="r nw">${act}</td>
    </tr>`;
  };
  return `<div class="card" id="fleet-unlisted"><div class="chd wrap"><b>平台未登记运行中作业</b><span class="sm mut">上次核对 ${pf?.t ? ts(pf.t) : "—"}，已查到 ${rows.length} 个未在看板登记；内网管理员可一键登记为组内服务器或纳管为自用主机</span></div>
    ${feedback}<div class="scroll"><table class="utbl"><tr><th>作业</th><th>资源池</th><th>连接与配置</th><th class="r">操作</th></tr>${rows.map(tr).join("")}</table></div></div>`;
}
