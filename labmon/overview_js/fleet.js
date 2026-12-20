/* ---------- 组内服务器：组里别人在用的服务器，只读监控（见 fleet.py） ---------- */
const FSN = {job: "实验", unknown: "未识别", keepalive: "只有保活", idle: "空闲", down: "掉线"};
const FSB = {job: "b-ok", unknown: "b-warn", keepalive: "b-mute", idle: "b-mute", down: "b-bad"};
const FSC = {job: "var(--accent)", unknown: "var(--warn)", keepalive: "color-mix(in srgb, var(--muted) 55%, transparent)",
             idle: "color-mix(in srgb, var(--muted) 22%, transparent)", down: "var(--bad)"};
const fName = x => `${x.holder}（${x.id}）`;
const fKind = x => x.mine ? "自用" : x.public ? "公用" : "专用";      // 服务器的池类型（抽屉标题、人员抽屉、小签、批量续租都用它）
const fBadge = x => x.platform_fault ? hostStateBadge(x)
  : x.platform_stopped ? `<span class="badge b-mute" ${tip("上次与平台核对已确认该作业不在运行，不计入池运行中配额")}>平台已停</span>`
  : x.state ? `<span class="badge ${FSB[x.state]}">${FSN[x.state]}</span>` : `<span class="badge b-mute">还没探到</span>`;
const fShare = x => x.sample?.share && x.state !== "down" ? `<span class="badge b-ok" ${tip("除保活外的实际占用都低于阈值：还能给别人并行用")}>可共享</span>` : "";
const fState = x => fBadge(x) + (fShare(x) ? " " + fShare(x) : "");
const fDot = x => x.platform_fault ? hostState(x).dot : x.platform_stopped ? "var(--muted)" : x.down ? "var(--bad)" : x.state === "unknown" || !!fleetLeaseAlert(x) ? "var(--warn)" : x.state ? "var(--ok)" : "var(--muted)";
// 组员名下服务器自动接入调度 / 仅监控状态与切换（#224/#236，唯一实现）
let MAN = {busy: false, id: null, where: null, msg: null, err: null};
const manageBadge = x => !x || x.mine || !x.manage ? ""
  : x.manage.on ? (x.manage.state === "relaunch_failed"
    ? `<span class="badge b-bad" ${tip(x.manage.why || "自动拉起 worker 失败")}>拉起失败</span>`
    : x.manage.blocked
    ? `<span class="badge b-warn" ${tip(x.manage.why || "接入调度受阻")}>接入受阻</span>`
    : `<span class="badge b-ok" ${tip(x.manage.why || "已自动接入本人调度")}>已接入调度</span>`)
  : x.manage.opt_out ? `<span class="badge b-mute" ${tip(x.manage.why || "已切为仅监控")}>仅监控</span>` : "";
const canToggleManage = x => !!(LIVE && ME && x && !x.mine && x.manage?.can_toggle
  && (ME.admin ? canOps() : ME.write && ME.fleet_person === x.holder));
function managePop(x, where = "drw") {
  if (!canToggleManage(x)) return "";
  const on = !!x.manage.on, needResume = on && x.manage.state === "manual_stopped";
  const mk = (k, nextOn, label, cls, bodyHtml) => {
    const open = popIs(k, x.id);
    const btn = `<button type="button" class="btn mini-btn${cls}" data-fman="pick" data-id="${esc(x.id)}" data-where="${where}" data-k="${k}" ${MAN.busy ? "disabled" : ""}>${label}</button>`;
    const err = open && MAN.err && MAN.id === x.id ? `<div class="rn-err">${esc(MAN.err)}</div>` : "";
    const go = `<button type="button" class="btn pri${nextOn ? "" : " dz"}" data-fman="go" data-id="${esc(x.id)}" data-on="${nextOn ? "1" : "0"}" data-where="${where}" ${MAN.busy ? "disabled" : ""}>${MAN.busy ? "处理中…" : `确认${label}`}</button>`;
    return popConfirm(btn, open, bodyHtml + err, go);
  };
  const resume = needResume ? mk(`fman-${where}-res`, true, "恢复拉起", " pri",
    `<b>清除 ${esc(x.holder)}（${esc(x.id)}）的手动停用标记并恢复拉起？</b><div class="rn-note">将清除远端/共享盘的 <code>stopped</code> 停用标记与拉起冷却，由主服务下一轮采集自动拉起 worker（不推送代码，不动已有实验与用户自开保活）。</div>`) : "";
  const label = on ? "切为仅监控" : "接入调度";
  const body = on
    ? `<b>将 ${esc(x.holder)}（${esc(x.id)}）切为仅监控？</b><div class="rn-note">将停止该台 worker 并撤出受管主机列表，不再放行新任务；容器内正在跑的任务不受影响，看板保留只读监控。可随时重新接入。</div>`
    : `<b>将 ${esc(x.holder)}（${esc(x.id)}）接入本人调度？</b><div class="rn-note">将自动部署并拉起 worker（同时清除旧停用标记），仅开放给持有人本人；绝不动容器内已有实验进程与用户自开保活。</div>`;
  return resume + mk(`fman-${where}`, !on, label, on ? "" : " pri", body);
}
async function manageAct(act, d = {}) {
  const id = d.id || "", where = d.where || "drw";
  if (act === "pick") {
    MAN.err = null;
    popToggle(d.k || `fman-${where}`, id);
    return render(false);
  }
  if (act !== "go" || MAN.busy) return;
  const on = d.on === "1";
  MAN = {busy: true, id, where, msg: null, err: null};
  render(false);
  try {
    const r = await postJSON("api/fleet/manage", {id, on}), j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    const srv = srvById(id);
    if (srv && j.manage) srv.manage = j.manage;
    popClose();
    MAN = {busy: false, id, where, msg: j.msg || (on ? "已接入调度" : "已切为仅监控"), err: null};
    render(false);
    if (ME?.admin) collectNow(true); else poll();
  } catch (e) {
    MAN = {busy: false, id, where, msg: null, err: e.message || String(e)};
    render(false);
  }
}
let FRANGE = ST.get("frange", 24), SER = {}, PROBING = null, PERR = {}, FKEEP = null;   // FKEEP：立即探测的结果，等全局页采集追上前先用它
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
// 组内提醒条；租期快到的那一条带「续租」：打开批量续租的抽屉，只勾这一台
const fleetDue = () => [...D.fleet?.servers || [], ...D.fleet?.mine || []].filter(x => leaseSoon(x.lease_end));
// fold：人员、共享盘选项卡上收成一行「⚠ 组内 N 条提醒」，点开看全部（#15：完整的只在「服务器」选项卡顶上，别的选项卡不把正文挤到第一屏以下）；开合记在本机（cardOpen 的 fleetal）
function fleetAlertBox(al, btn = true, fold = false) {      // 详情页上工具栏已有「续租」与「移除登记」，提醒条不再放
  if (!al.length) return "";
  const due = fleetDue();
  const removable = btn && canOps() ? (D.fleet?.servers || []).filter(canRemoveStopped) : [];
  const leaseKw = t("member.sh_fleet_lease_kw").toLowerCase();
  const checkPrefix = t("member.sh_fleet_plat_check_prefix");
  const rows = al.map(m => {
    const ml = String(m || "").toLowerCase();
    const x = due.find(x => m.startsWith(fName(x)) && (ml.includes(leaseKw) || m.includes("租期")));
    const rm = removable.find(s => m.startsWith(checkPrefix) && m.includes(`（${s.id}）：平台上没有运行中的 `));
    const actHtml = rm ? ` ${removeStoppedPop(rm, "al")}`
      : btn && x && canOps() && !fops().op?.active ? ` <button class="btn mini-btn" data-drw="${esc(DH.renew(x.id))}">${esc(t("common.renew"))}</button>` : "";
    return `<div>⚠ ${esc(m)}${actHtml}</div>`;
  }).join("");
  if (!fold) return `<div class="alerts">${rows}</div>`;
  const open = !!ST.get("cardOpen", {}).fleetal;
  const lbl = t(D.fleet?.scope === "self" ? "member.sh_fleet_scope_self" : "member.sh_fleet_scope_group");
  return `<details class="alerts fold fleet-al" data-fold="fleetal" ${open ? "open" : ""}><summary>${icon("chev")}⚠ ${esc(t("member.sh_fleet_alerts_summary", {scope: lbl, n: al.length}))}${open ? "" : `<span class="sm mut" style="margin-left:6px">${esc(t("member.sh_click_expand"))}</span>`}</summary>${rows}</details>`;
}
const fcr = c => /^\d{4}-\d\d-\d\d /.test(c || "") ? c.slice(5, 16) : c;     // 平台给的 2026-11-05 10:37:52 → 11-05 10:37，与别处一致
// 分段条：[[值, 颜色, 提示, class]]（统一走 common.js 的 segBar）
const fbar = (parts, total, cls = "thin") => segBar(
  total ? parts.map(p => ({w: 100 * p[0] / total, bg: p[1], tip: p[2], cls: p[3] || ""})) : [],
  {cls: `bar ${cls}`, style: "flex:1"});
// 负载里的进程名（"脚本 · 参数"）：同一脚本只是参数不同的合成「脚本 × 个数」，完整列表放悬停提示
function nameSum(names) {
  const by = new Map();
  for (const n of names) { const k = n.split(" · ")[0]; by.set(k, [...(by.get(k) || []), n]); }
  const txt = [...by].map(([k, v]) => v.length > 1 ? `${k} × ${v.length}` : v[0]).join(t("member.sh_sep_comma"));
  return `<div class="mut" ${names.length > by.size ? tip(names.join("\n")) : ""}>${esc(txt)}</div>`;
}
const KA = "color-mix(in srgb, var(--muted) 45%, transparent)";
// 近 7 天逐小时：上排是这一小时占多数的状态，下排绿色深浅是可共享的比例；卡片态（!big）合并相邻同状态/同透明度段为单张轻量 SVG（#519）
function hourStrip(x, big) {
  if (!x.strip) return "—";
  if (big) {
    const cell = (c, k) => { const t = x.h0 + k * 3600;     // c[2]：这一小时借给了谁（借出的小时不改色，只在悬停里写）
      return `<i style="background:${c ? FSC[c[0]] : "var(--soft)"}" ${tip(`${ts(t)} 起的一小时\n${c ? FSN[c[0]] + (c[1] ? `，可共享 ${Math.round(100 * c[1])}%` : "") + (c[2] ? `\n借给 ${c[2].join("、")}` : "") : "没有数据"}`)}></i>`; };
    return `<div><div class="hs big">${x.strip.map(cell).join("")}</div>
      <div class="hs sh">${x.strip.map(c => `<i style="background:var(--ok);opacity:${c ? c[1] : 0}"></i>`).join("")}</div></div>`;
  }
  const st = x.strip, n = st.length || 168;
  let rects = "";
  for (let i = 0; i < st.length; ) {
    const fill = st[i] ? FSC[st[i][0]] : "var(--soft)";
    let j = i + 1;
    while (j < st.length && (st[j] ? FSC[st[j][0]] : "var(--soft)") === fill) j++;
    rects += `<rect x="${i}" y="0" width="${j - i}" height="7" fill="${fill}"/>`;
    i = j;
  }
  for (let i = 0; i < st.length; ) {
    const op = st[i] && st[i][1] ? Number(st[i][1]) : 0;
    let j = i + 1;
    while (j < st.length && ((st[j] && st[j][1] ? Number(st[j][1]) : 0) === op)) j++;
    if (op > 0) rects += `<rect x="${i}" y="8.2" width="${j - i}" height="1.8" fill="var(--ok)" opacity="${op}"/>`;
    i = j;
  }
  const s7 = x.s7 || {}, f = s7.frac || {};
  const sum = s7.n ? `近 7 天（有数据 ${s7.hours} 小时）：` + Object.keys(FSN).filter(k => f[k]).map(k => `${FSN[k]} ${Math.round(100 * f[k])}%`).join("，")
    + `\n可共享 ${Math.round(100 * s7.share)}%` : "近 7 天还没有数据";
  return `<div ${tip(sum + "\n上排：每小时占多数的状态；下排：可共享的比例")}><svg class="hs-svg" viewBox="0 0 ${n} 10" preserveAspectRatio="none" aria-hidden="true">${rects}</svg></div>`;
}
const fLegend = (extra = "") => `<div class="legend">${Object.keys(FSN).map(k => `<span><span class="dot" style="background:${FSC[k]}"></span>${FSN[k]}</span>`).join("")}${extra}
  <span><span class="dot" style="background:var(--soft);border:1px solid var(--line)"></span>没有数据</span><span><span class="dot" style="background:var(--ok)"></span>下排：可共享（越深越多）</span></div>`;
// 租期：剩多久和到期日
const fpct = v => v == null ? "—" : Math.round(100 * v) + "%";

/* ---------- 卡片墙：按资源池分组，每台一张等高的卡；点卡片从右侧滑出这台的详情（抽屉），卡片本身不展开 ---------- */
const FREE_H = 12;                                    // 连着这么多小时只有保活或空闲：标「闲置」
const fNode = s => String(s || "").split("@").pop();
const srvById = id => D.fleet?.servers.find(s => s.id === id) || D.fleet?.mine.find(s => s.id === id);     // 自用主机也能换人、关机
// 升格入池常驻 SCM 主机与平台服务器唯一关联/身份判定（与后端 config.is_promoted_fleet / is_scm_slot / is_fleet_worker_managed 同口径，#907）
const srvForHost = h => !h ? null : (srvById(h.id) || (h.platform?.fleet_id ? srvById(h.platform.fleet_id) : null));
const hostForSrv = x => !x ? null : (D.hosts || []).find(e => e.id === (x.host_id || x.id) || (e.platform?.fleet_id && e.platform.fleet_id === x.id)) || null;
const renewOpForHost = h => !h ? null : renewOp(srvForHost(h)?.id || h.id);
const isPromotedSrv = x => !!(!x?.mine && (x?.promoted !== undefined ? x.promoted : x?.manage?.hosted));
const isManagedScmSrv = x => !!(x?.mine || isPromotedSrv(x));
const isWorkerSideSrv = x => !!(x?.mine || (!x?.mine && borrowOf(x)) || isPromotedSrv(x));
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
// 公用、专用两类池在看板上已占 GPU 卡数、台数、上限、剩余与满没满（唯一判定：池标题「已满」、开新的、分配一台、指标条共用；平台口径另由 fleetops._quota 在开机时核对）
function poolQuota(priv) {
  const q = D.fleet?.quota || {};
  const n = priv ? q.private : q.public;
  const servers = priv ? (q.private_servers ?? n) : (q.public_servers ?? n);
  const stopped = priv ? (q.private_stopped || 0) : (q.public_stopped || 0);
  const max = priv ? q.private_max : q.public_max;
  const left = max == null || n == null ? null : Math.max(0, max - n);
  return {n, servers, stopped, max, left, full: max != null && n >= max};
}
// 池此刻能否「+ 开新的」及剩余可开卡数（唯一实现，poolGroup、givePicker 与 newDrawer 共用，#903）：
// 直接消费后端 poolQuota（fleetview.view）与 avail_gpus/exhausted（fleetboot.pool_avail_gpus），零前端卡数/余量重算
function poolOpenState(p, priv) {
  const q = poolQuota(priv), info = fops().pools?.[p] || {};
  const platAvail = info.avail_gpus != null && Number.isFinite(Number(info.avail_gpus))
    ? Math.max(0, Number(info.avail_gpus)) : null;
  const platFull = !!info.exhausted || (platAvail != null && platAvail <= 0);
  const canCards = q.left != null && platAvail != null ? Math.min(q.left, platAvail)
    : q.left != null ? q.left : platAvail;
  const blocked = q.full || platFull;
  const reason = q.full ? "已达配额上限，需先关机或换人"
    : platFull ? "节点/池余量已满，需先关机或换人"
    : !info.ref ? "这个池还没有模板作业：先与平台核对" : "";
  return {...q, platAvail, platFull, canCards, blocked, reason, canOpen: !!(p && !blocked && info.ref)};
}
const poolMembers = p => [...D.fleet?.servers || [], ...D.fleet?.mine || []].filter(x => (x.pool || "") === p)
  .sort((a, b) => byName(a.holder, b.holder) || byName(a.id, b.id));
const srvOrder = () => fPools().flatMap(([p]) => poolMembers(p)).map(x => x.id);       // 卡片墙上的顺序：抽屉里「上一台、下一台」照它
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
const myFleetHost = x => x.mine && ME?.fleet_person === x.holder;
const holdCount = n => [...D.fleet?.servers || [], ...D.fleet?.mine || []].filter(x => x.holder === n).length;
// GPU 利用率去掉保活（吃满程度：只有保活时按 0 算，#51），返回 utilText 的结果（v 是数）。自用主机的样本（fleet.from_worker）带各卡 worker 的平均值 busy；
// 组内服务器只有探针此刻的样本（5 秒内每 0.5 秒采一次取平均），按样本的状态（与探针同口径；自用主机的 x.state 是平台操作口径，只跑 CPU 任务也算 job）
function fUtil(x) {
  const a = x.sample || {}, gs = a.gpus || [], b = gs.some(g => g.busy) ? utilAvg(gs.map(g => g.busy), gs.map(g => g.util)) : null;
  if (b) return utilText(b);
  return utilText(a.util == null ? null : a.state === "keepalive" ? {now: 0, ka: a.util, how: t("member.sh_fleet_how")} : {now: a.util_real ?? a.util, how: t("member.sh_fleet_how")});
}
// 组内页单卡是否仅有保活（#889）：支持多卡混合态（1 忙 3 保活），优先读逐卡 busy.ka 或探针逐卡 ka，缺省才回退整机 state
const fCardIsKa = (g, st) => g?.busy ? g.busy.ka != null : (g?.ka != null ? !!g.ka : st === "keepalive");
// 组内页一张卡的利用率（小方块、抽屉悬停）：自用主机取 worker 的平均值，组内服务器取探针此刻的样本（逐卡判定保活）
const fCardU = (g, st) => utilText(g.busy || (g.util == null ? null : fCardIsKa(g, st) ? {now: 0, ka: g.util, how: t("member.sh_fleet_how")} : {now: g.util, how: t("member.sh_fleet_how")}));
// 组内页多卡混合保活简报（如 1忙·2保活·1空）
function fleetMixedKaNote(gs, st) {
  if (!Array.isArray(gs) || gs.length <= 1) return "";
  let kaN = 0, busyN = 0, idleN = 0;
  for (const g of gs) {
    if (fCardIsKa(g, st)) kaN++;
    else if ((g.used || 0) > 256 || (fCardU(g, st).v || 0) > 5) busyN++;
    else idleN++;
  }
  if (!kaN || (!busyN && !idleN)) return "";
  return [busyN ? t("member.sh_mix_busy", {n: busyN}) : "", t("member.sh_mix_ka", {n: kaN}), idleN ? t("member.sh_mix_idle", {n: idleN}) : ""].filter(Boolean).join("·");
}
// 每张卡一排小方块（渲染统一走 common.js 的 gpuTiles）：一块一张 GPU，填充高度是利用率（自用主机是 worker 的近 10 分钟平均，组内服务器是探针此刻的样本）；只有保活的卡单独标灰
function fleetGpuTiles(gs, st) {
  if (!gs?.length) return "";
  return gpuTiles(gs.map((g, k) => {
    const U = fCardU(g, st), ka = fCardIsKa(g, st);
    const h = Math.min(100, (ka ? g.busy?.ka ?? g.util : U.v) || 0);
    const idleCard = !ka && gs.length > 1 && (g.used || 0) <= 256 && (U.v || 0) <= 5;
    return {
      h,
      bg: ka ? KA : idleCard ? FSC.idle : (FSC[st] || "var(--muted)"),
      tip: `GPU ${g.i ?? g.index ?? k}${g.name ? "：" + g.name : ""}\n利用率 ${U.big}（${U.span}）· 显存 ${mb2g(g.used)} / ${mb2g(g.total)} GiB${ka ? "\n只有保活在跑" : idleCard ? "\n本卡空闲" : ""}`,
    };
  }));
}
// 服务器上的操作按钮：放在这台的抽屉里，这台能做什么就给什么（抽屉的节两边一样，差别只在这里）。
// 组内服务器：立即探测、借来用、开保活、续租、换人、开机、关机；借用中保留立即探测与在线时的续租（换人、换节点、关机、开保活仍隐藏，借用按钮在「借用」里）。
// 自用主机：没有探针（每轮采集读 worker 状态）、保活由 worker 管，只有续租（主机页概况条上的同一组 renewBtns：预备续租 / 取消预备 / 恢复放行 + 续租）、
// 换人、关机；能不能动看 x.state（平台操作口径，与 fleetops._probe_mine 同一个），红框、勾选都在 goRenew、offAsk、wizForm 里。
// 借来用、续租、关机点了先在按钮旁弹出确认；换人、开机步骤多，是抽屉里的向导
const poolSpecs = p => fops().pools?.[p]?.specs || [];
const specName = (p, id) => poolSpecs(p).find(s => s.specificationId === id)?.specificationName || id || "";
// 服务器抽屉内「挂自动抢卡 / 查看抢卡任务」菜单项（复用 fleetgrab.js 唯一资格判定 grabSourceEligibility）
function grabSrvMenuItem(x) {
  if (!canOps() || !x || typeof grabSourceEligibility !== "function") return null;
  const elg = grabSourceEligibility(x);
  if (elg.existing) {
    return {label: "查看抢卡任务", ico: "zap", drw: DH.grab(), tip: `${elg.reason}；点击前往自动抢卡抽屉管理`};
  }
  if (!elg.ok) {
    return {label: "挂自动抢卡", ico: "zap", disabled: true, tip: elg.reason};
  }
  return {label: "挂自动抢卡", ico: "zap", drw: DH.grab("srv:" + x.id), tip: "为这台服务器挂一次性跨池自动抢卡：目标池有空卡时先开新机并验证就绪，再停止旧机"};
}
// 服务器详情抽屉概况底栏（#1109 收敛为单排 ≤3 个一级位 + popMenu「更多 ▾」；危险操作与故障待修保持原二次确认浮窗）
function srvBtns(x) {
  if (!canOps()) return opsNote();
  const dis = fops().op?.active ? "disabled" : "", specs = poolSpecs(x.pool), opBusy = !!fops().op?.active;
  const swapItem = x.state === "down" ? null : {
    label: "换人", ico: "users", disabled: opBusy,
    attrs: `data-fop="wiz" data-kind="swap" data-id="${esc(x.id)}"`,
    tip: x.mine ? "停掉这台的作业后立刻开新的：同一个池、沿用端口（可选换规格）；旧自用主机标成已归还"
      : "停掉这台的作业后立刻给别人开（也可以换给自己、可选换规格）：同一个池、沿用端口，空档只有十几秒",
  };
  const moveItem = x.state === "down" || specs.length === 1 ? null : {
    label: "换节点", ico: "server", disabled: opBusy || !specs.length,
    attrs: `data-fop="wiz" data-kind="move" data-id="${esc(x.id)}"`,
    tip: !specs.length ? poolEmptyText(fops().pools_t)
      : "同人同池停旧后立刻按新规格（物理节点）开新的，空档十几秒；新节点重新登记并给出新连接命令",
  };
  const offItem = {
    label: "关机", ico: "power", danger: true, disabled: opBusy,
    attrs: `data-fop="offpick" data-id="${esc(x.id)}"`,
    tip: x.mine ? "在平台上停掉你这台的作业，自用主机标成已归还（看板不再连它）。点了先出确认"
      : "在平台上停掉这台的作业，并从清单删掉这台的登记（开机参数、事件与用量留着）。点了先出确认",
  };
  const offSub = {open: popIs("off", x.id), keep: false, body: () => offAsk(x), go: () => offGo(x)};
  const faultItem = platformFaultItem(x), faultSub = platformFaultSubPop(x);
  const exemptItems = [...skipExemptionItems(x), faultItem].filter(Boolean);
  const grabItem = grabSrvMenuItem(x);

  if (isManagedScmSrv(x)) {
    const h = hostForSrv(x);
    const renew = needsKa(x) ? workerRecovery(x) : h ? renewBtns(h) : x.mine ? ""
      : (x.state !== "down" ? goRenew(x) : "");
    const menuItems = [
      {group: "变更"},
      swapItem, moveItem, grabItem,
      {group: "豁免与状态"},
      ...exemptItems,
      {sep: true},
      offItem,
    ];
    return renew + popMenu("srv-more", x.id, {label: "更多"}, menuItems, {subPops: [offSub, faultSub]});
  }

  const probe = `<button class="btn" data-probe="${esc(x.id)}" ${PROBING ? "disabled" : ""} ${tip("立即只读探一次（一条 ssh，约 10 秒）")}>${icon("renew")}${PROBING === x.id ? "探测中…" : "立即探测"}</button>`;
  if (borrowOf(x)) {
    const menuItems = [
      {group: "变更"},
      grabItem,
      {group: "豁免与状态"},
      ...exemptItems,
    ];
    return probe + workerRecovery(x) + (x.state !== "down" ? goRenew(x) : "")
      + popMenu("srv-more", x.id, {label: "更多"}, menuItems, {subPops: [faultSub]});
  }

  const canBor = !!x.reserve;
  const primary2 = canBor
    ? borrowPop(x, `<button class="btn" data-fop="bpick" data-id="${esc(x.id)}" ${dis} ${tip(`和 ${x.holder} 说好后借来给自己的项目跑：拉起 worker，不动平台；${x.using ? `${x.holder} 在轻用（${x.using}），给这人留出余量；` : ""}到约定时间不再放新任务，跑完自动还回去、开保活`)}>${icon("users")}借来用</button>`)
    : (x.state !== "down" ? goRenew(x) : "");
  const renSpec = canBor && x.state !== "down" ? goRenewSpec(x) : null;
  const kaItem = (x.state === "idle" || /主机密钥/.test(x.error || "")) ? {
    label: "开保活", ico: "zap", disabled: opBusy,
    attrs: `data-fop="ka" data-id="${esc(x.id)}"`,
    tip: `ssh 上去开保活，已在跑就不重开，不碰平台；开后盯 ${fops().guard?.watch_min ?? 5} 分钟`,
  } : null;
  const rmItem = removeStoppedItem(x, "drw"), rmSub = removeStoppedSubPop(x, "drw");
  const menuItems = [
    {group: "变更与操作"},
    renSpec?.item || null, kaItem, swapItem, moveItem, grabItem,
    {group: "豁免与状态"},
    ...exemptItems,
    {sep: true},
    rmItem || offItem,
  ];
  return probe + primary2 + popMenu("srv-more", x.id, {label: "更多"}, menuItems, {subPops: [renSpec?.subPop, rmSub, offSub, faultSub]});
}
// 卡片上一行「在跑什么」：自用主机列顶层的 work（平台操作口径：worker 的任务，含只用 CPU 的，加 labmon 之外的进程），组内服务器列探到的各组负载
const fWhat = x => { const a = x.sample || {}, work = (x.work || a.work || []).filter(w => w.kind !== "keepalive");
  return x.platform_fault ? `<span class="mut">${platformFaultText(x)}</span>`
    : x.platform_stopped ? `<span class="mut">${D.fleet?.scope === "self" ? "平台上已无运行中作业" : "平台上已无运行中作业（可移除登记或重开）"}</span>`
    : !x.state ? `<span class="mut">还没探到</span>`
    : x.state === "down" ? `<span style="color:var(--bad)">${esc(x.down)}</span>`
    : work.length ? work.slice(0, 2).map(w => `<span ${tip([w.label, ...(w.names || [])].join("\n"))}>${w.kind === "unknown" ? "？" : ""}${w.owner && w.owner !== x.holder ? `<b>${esc(w.owner)}</b> 的 ` : ""}${esc(w.label)}</span>`).join("、") + (work.length > 2 ? ` 等 ${work.length} 组` : "")
    : !x.sample ? `<span class="mut">${esc(x.error || "还没探到")}</span>`
    : (a.work || []).length ? `<span class="mut">只有${x.guard?.status === "ours" ? esc(x.guard.by || "看板") + "开的" : " GPU "}保活</span>` : `<span class="mut">没有 GPU 进程</span>`; };
const opName = k => fops().names?.[k] || k;           // 平台操作的中文名（fleetops.OP_NAMES）
const fBusy = x => { const op = fops().op; return op?.active && (op.ids || []).includes(x.id) && !renewOpDone(op, x.id) ? `<span class="badge b-warn">${esc(opName(op.kind))}中…</span>` : ""; };
// 保活守护（fleet.guard_state）：这一台现在怎样。卡片的盾牌、抽屉、设置页、提醒条的文字都取它
const fsnText = k => ({
  job: t("member.sh_fsn_job"),
  unknown: t("member.sh_fsn_unknown"),
  keepalive: t("member.sh_fsn_keepalive"),
  idle: t("member.sh_fsn_idle"),
  down: t("common.offline"),
})[k] || "";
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
  if (g.status === "ours") return t("member.sh_gd_ours", {by: g.by || t("common.dashboard"), ts: tsHM(g.t)}) + (now < g.until ? t("member.sh_gd_ours_until", {ts: tsHM(g.until)}) : t("member.sh_gd_ours_watch"));
  if (g.status === "wait") return g.act ? t("member.sh_gd_wait_next", {sit: gdSit(x), ts: tsHM(probeAt(x, now))}) : t("member.sh_gd_wait_at", {sit: gdSit(x), ts: tsHM(probeAt(x, g.at))});
  if (g.status === "fail") return g.at ? t("member.sh_gd_fail_retry", {msg: g.fail.msg, ts: tsHM(probeAt(x, g.at))}) : g.fail.msg;
  if (g.status === "busy") return g.why ? t("member.sh_gd_busy_why", {why: g.why}) : x.state === "idle" ? t("member.sh_gd_busy_idle") : t("member.sh_gd_busy_sit", {sit: gdSit(x)});
  if (g.status === "off") return t("member.sh_gd_off");
  if (g.status === "borrowed") return t("member.sh_gd_borrowed");
  if (g.status === "worker") return t("member.sh_gd_worker");
  return t("member.sh_gd_down");
}
// 盾牌：看板开的保活在跑，或守护开着；计时中按空了多久从下往上填
function gdIcon(x) {
  const g = x.guard;
  if (!g || !(g.status === "ours" || g.on && g.status !== "borrowed")) return "";
  const p = g.status === "wait" ? Math.max(.1, Math.min(1, (D.generated - g.since) / (g.at - g.since))) : g.status === "ours" ? 1 : 0;
  return `<span class="gd ${g.status}" ${tip(t("member.sh_gd_tip", {text: guardText(x)}))}>${icon(g.status === "ours" ? "shieldck" : "shield")}${p ? `<span class="lv" style="--p:${p.toFixed(2)}">${icon("shield")}</span>` : ""}</span>`;
}
function fleetCard(x) {
  const now = D.generated, d = route().drw, a = x.sample || {}, tagEntries = [];
  const pushTag = (prio, html, text) => { if (html) tagEntries.push({prio, html, text: text || html.replace(/<[^>]+>/g, "").trim()}); };
  const gs = a.gpus || [], vr = [a.vram_real, a.vram_total];
  const selfView = D.fleet?.scope === "self";
  const grb = grabCardTag(x);
  if (grb) pushTag(10, grb);
  if (x.mine || isPromotedSrv(x)) {
    const h = hostForSrv(x);
    const rc = h ? renewChip(h, {skipIncluded: false}) : "";
    if (rc) pushTag(20, rc);
  }
  if (x.lw?.risk) pushTag(30, heatTag(lwHeat(x.lw)));
  if (x.mine) {
    pushTag(70, `<span class="chip" ${tip("worker 管任务与保活；续租、换人、关机在这台的详情里，任务与队列在主机页")}>${myFleetHost(x) ? "我的自用主机" : "自用"}</span>`);
  } else if (borrowOf(x)) {
    const ngpus = (hostForSrv(x)?.status?.info?.gpus || gs).length || 1;
    pushTag(60, hostTags({id: x.id, borrow: hostBorrow(x), caps: {tenancy: "borrowed"}}, {only: ["tenancy"], now, ngpus, borrowDetail: !selfView, borrowSelf: selfView}));
  } else {
    const mb = manageBadge(x);
    if (mb) pushTag(x.manage?.state === "relaunch_failed" || x.manage?.blocked ? 35 : 72, mb);
    if (x.error && !x.down && !x.platform_fault) pushTag(38, `<span class="sm" style="color:var(--warn)" ${tip(x.error)}>上次没连上</span>`, "上次没连上");
    if (!selfView && !fops().boot?.[x.id]?.has_clone) pushTag(42, `<span class="sm" style="color:var(--warn)" ${tip("还没存平台克隆出的整份配置：开机、换人要用它。点「与平台核对」补存")}>开机参数不全</span>`, "开机参数不全");
    if (fShare(x)) pushTag(80, fShare(x), "可共享");
    if (x.idle_h >= FREE_H) pushTag(85, `<span class="badge b-ok" ${tip(selfView ? `最近连着 ${x.idle_h} 小时只有保活或空闲` : `最近连着 ${x.idle_h} 小时只有保活或空闲：可以问问 ${x.holder} 还用不用，不用就换给别人`)}>闲置 · ${x.idle_h >= 48 ? Math.floor(x.idle_h / 24) + " 天" : x.idle_h + " 小时"}</span>`);
  }
  const skb = skipBadge(x);
  if (skb) pushTag(48, skb, "本期不续");
  const srb = skipRecoverBadge(x);
  if (srb) pushTag(50, srb, "不自动拉起");
  // .fc-ft 底部标签按紧急度最多展示 3 个，超出折叠为 +N 胶囊保持卡片高度整齐（#1109）
  tagEntries.sort((u, v) => u.prio - v.prio);
  const shownTags = tagEntries.slice(0, 3).map(t => t.html);
  if (tagEntries.length > 3) {
    const hidden = tagEntries.slice(3), moreTxt = hidden.map(t => t.text).filter(Boolean).join(" · ");
    const allTxt = tagEntries.map(t => t.text).filter(Boolean).join(" · ");
    shownTags.push(`<span class="badge b-mute fc-more-tag" ${tip(`其余标签：${moreTxt}\n全部：${allTxt}`)}>+${hidden.length}</span>`);
  }
  const lease = !x.lease_end ? "" : `<span ${tip(`${ts(x.lease_end)} 到期`)}>${leaseHtml(x.lease_end, "租期")}</span>`;
  const arBlk = !(selfView || (LIVE && ME && !ME.admin)) ? renewAlertMeta(hostForSrv(x), x).note : "";
  const rcNote = !selfView ? autoRecoverStatusText(x) : "";
  const U = fUtil(x), nh = holdCount(x.holder), h = DH.srv(x.id), mixKa = fleetMixedKaNote(gs, x.state);
  const addr = `${fNode(x.ssh)}:${x.port}`;
  const num = `<div class="fc-gpu">${fleetGpuTiles(gs, x.state)}
      <div class="fc-num" ${tip(U.tip)}><b>${U.big}</b><span class="sm mut">GPU${mixKa ? " · " + esc(mixKa) : (U.ka || U.span ? " · " + esc(U.ka || U.span) : "")}</span></div>
      <div class="fc-num"><b>${vr[1] ? `${mb2g(vr[0])}<small> / ${mb2g(vr[1])} GiB</small>` : "—"}</b><span class="sm mut">显存（去掉保活）</span></div></div>`;
  return `<div class="fc${d?.k === "srv" && d.id === x.id ? " sel" : ""}" id="fc-${esc(x.id)}" data-drw="${esc(h)}" tabindex="0" role="button" aria-label="${esc(x.holder)}（${esc(x.id)}）的详情">
    <div class="fc-hd">${pfav(x.holder, `<span class="cdot" style="background:${fDot(x)}"></span>`)}
      <div class="fc-t"><span class="fc-n"><b>${esc(x.holder)}</b>${gdIcon(x)}</span><span class="sm mut fc-sub"><span class="fc-ad" ${tip(addr)}>${esc(addr)}</span><span class="fc-more"${x.job && x.job !== x.holder ? ` ${tip(`作业 ${x.job}`)}` : ""}>${x.job && x.job !== x.holder ? ` · 作业 ${esc(x.job)}` : ""}${nh > 1 ? ` · <span ${tip(`${x.holder} 现在共占 ${nh} 台`)}>共 ${nh} 台</span>` : ""}</span></span></div>
      <div class="fc-st">${fBusy(x) || fBadge(x)}</div>${icon("chev")}</div>
    ${num}<div class="fc-what sm">${fWhat(x)}</div>
    ${arBlk ? `<div class="fc-ar sm" ${tip(arBlk)}>${esc(arBlk)}</div>` : ""}
    ${rcNote ? `<div class="fc-ar sm" ${tip(rcNote)}>${esc(rcNote)}</div>` : ""}
    <div class="fc-hs">${hourStrip(x, false)}</div>
    <div class="fc-ft sm">${lease}${shownTags.join("")}</div></div>`;
}
function poolGroup([p, priv]) {
  const info = fops().pools?.[p] || {}, op = fops().op;
  const {n, servers, stopped, max, left, full, platAvail, platFull, canCards, reason} = poolOpenState(p, priv);
  const specs = info.specs || [], sp = specs.find(x => x.specificationId === info.spec);
  const spText = specs.length > 1 ? `<span ${tip(`${ts(fops().pools_t)} 查询`)}>各规格空：${specs.map(s => `${esc(s.specificationName || s.specificationId)} ${esc(s.quantityAvailable)}/${esc(s.specificationAmount)}`).join(" · ")}</span>`
    : sp ? `<span ${tip(`${ts(fops().pools_t)} 查询`)}>平台上这种规格空 ${esc(sp.quantityAvailable)} / ${esc(sp.specificationAmount)}</span>`
    : fops().pools_t ? `<span ${tip(`${ts(fops().pools_t)} 查询`)}>暂无可用（可能已满）</span>` : "";
  const stoppedPart = stopped ? `，不含已停 ${stopped} 台` : "";
  const srvPart = servers != null ? `（${servers} 台${priv ? "" : "，全组"}${stoppedPart}）` : (priv ? (stopped ? `（不含已停 ${stopped} 台）` : "") : `（全组${stoppedPart}）`);
  const head = [(info.nodes || []).length ? `节点 ${esc(info.nodes.map(fNode).join("、"))}` : "", max != null ? `${priv ? "专用" : "公用"}池已占 ${n} / ${max} 卡${srvPart}${full ? `<span class="badge b-mute" style="margin-left:6px" ${tip("到上限了：要给别人用，在一台上点「换人」，或先关掉一台")}>已满</span>` : ""}` : "",
    spText].filter(Boolean).join(" · ");
  let add = "";
  if (p && canOps()) {
    if (full || platFull) {
      const subTxt = full ? "已达配额上限 · 可挂抢卡跨池迁移" : "当前满卡 · 点击挂自动抢卡守候空位";
      add = `<button type="button" class="fc add add-grab" data-drw="${esc(DH.grab("pool:" + p))}" ${tip(`${reason}；点击以 ${p} 为目标池打开自动抢卡向导`)}>
        <span class="plus">${icon("zap")}</span><b>满卡 · 挂自动抢卡</b><span class="sm mut">${esc(subTxt)}</span></button>`;
    } else {
      const sub = canCards == null ? "没写上限；端口自动挑" : `还能开 ${canCards} 卡；端口自动挑`;
      const openTip = !info.ref ? reason : (left != null && platAvail != null && platAvail < left ? `配额剩 ${left} 卡，平台当前空 ${platAvail} 卡` : "");
      add = `<button class="fc add" data-fop="wiz" data-kind="open" data-pool="${esc(p)}" ${info.ref && !op?.active ? "" : "disabled"} ${openTip ? tip(openTip) : ""}>
        <span class="plus">+</span><b>开新的</b><span class="sm mut">${sub}</span></button>`;
    }
  }
  return `<div class="pg"><div class="pg-hd"><b>${esc(p || "没写资源池")}</b><span class="chip">${priv ? "专用" : "公用"}</span><span class="sm mut">${head}</span></div>
    <div class="fwall">${poolMembers(p).map(fleetCard).join("")}${add}</div></div>`;
}
// 独立主机元数据缓存（LIVE 下按需读 GET /api/hosts 补齐管理员可见的 users 与连接配置，供 hostDrawer「细节」与编辑抽屉使用）
const standaloneHosts = () => (D.hosts || []).filter(isLocalDiskHost);
const STANDALONE_META = {byId: {}, at: 0, load: false, err: null, gen: 0};
const STANDALONE_META_TTL_MS = 60000;
let SWK_MSG = null, SWK_ERR = null, SWK_T = 0;
// 独立主机元数据唯一失效与读取入口（#1260）：失效时同步清 byId / at / ETag 并推进 gen，防旧缓存或飞行中旧响应残留展示
function standaloneMetaInvalidate() {
  STANDALONE_META.gen += 1;
  STANDALONE_META.byId = {};
  STANDALONE_META.at = 0;
  STANDALONE_META.load = false;
  STANDALONE_META.err = null;
  if (typeof etagClear === "function") etagClear("api/hosts");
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
function standaloneMetaNeed() {
  const stale = !STANDALONE_META.at || (Date.now() - STANDALONE_META.at >= STANDALONE_META_TTL_MS);
  if (LIVE && ME && !STANDALONE_META.load && stale) standaloneLoad();
}
async function standaloneLoad() {
  if (STANDALONE_META.load || !LIVE || !ME) return;
  const gen = STANDALONE_META.gen;
  STANDALONE_META.load = true;
  STANDALONE_META.at = Date.now();
  let unchanged = false;
  try {
    const res = await etagFetch("api/hosts", "api/hosts", {retry: true});
    if (gen !== STANDALONE_META.gen) return;
    if (res.notModified) {
      unchanged = true;
      STANDALONE_META.err = null;
    } else {
      const byId = {};
      for (const h of res.body?.hosts || []) if (h?.id && h.standalone && !h.returned) byId[h.id] = h;
      STANDALONE_META.byId = byId;
      STANDALONE_META.err = null;
    }
  } catch (e) {
    if (gen !== STANDALONE_META.gen) return;
    STANDALONE_META.err = e.message || String(e);
  }
  if (gen !== STANDALONE_META.gen) return;
  STANDALONE_META.load = false;
  if (!unchanged) render(false);
}
// 独立主机 worker 启停（#448、#483、#481、#1109）：启动直接复用 storage.js 的唯一 workerStartBtn；停止严格排除他人个人主机，经 standaloneWkSubPop 供 popMenu 与独立按钮共用
const canStopStandaloneWorker = h => !!(h && h.standalone && h.worker_up && LIVE && ME && !isOtherPersonalStandalone(h) && (ME.admin || canCtrlOwnExtWorker(h)));
function standaloneWkSubPop(h) {
  if (!canStopStandaloneWorker(h)) return null;
  return {
    open: popIs("swk-stop", h.id),
    keep: true,
    body: () => `<b>${esc(t("member.sh_swk_stop_title", {name: h.label || h.id}))}</b><div class="rn-note">${esc(t("member.sh_swk_stop_note_a"))}<code>worker stop</code>${esc(t("member.sh_swk_stop_note_b"))}</div>${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`,
    go: () => `<button type="button" class="btn pri dz" data-swk="go-stop" data-id="${esc(h.id)}" ${POP?.busy ? "disabled" : ""}>${esc(t(POP?.busy ? "member.sh_swk_running" : "member.sh_swk_stop_confirm"))}</button>`,
  };
}
function standaloneWkMenuItems(h) {
  const items = [];
  const wsItem = workerStartMenuItem(h);
  if (wsItem) items.push(wsItem);
  if (canStopStandaloneWorker(h)) {
    items.push({sep: true}, {
      label: t("member.sh_swk_stop_btn"),
      ico: "power",
      danger: true,
      attrs: `data-swk="open-stop" data-id="${esc(h.id)}"`,
      tip: t("member.sh_swk_stop_tip"),
    });
  }
  return items;
}
function standaloneWkBtn(h) {
  if (!LIVE || !ME) return "";
  if (!h.worker_up) return workerStartBtn(h);
  const sp = standaloneWkSubPop(h);
  if (!sp) return "";
  const open = sp.open;
  const btn = `<button type="button" class="btn mini-btn danger" data-swk="open-stop" data-id="${esc(h.id)}" aria-haspopup="dialog" aria-expanded="${open}">${esc(t("member.sh_swk_stop_btn"))}</button>`;
  return popConfirm(btn, open, open ? sp.body() : "", open ? sp.go() : "", true);
}
async function standaloneWkAct(act, id) {
  const h = standaloneHosts().find(x => x.id === id);
  if (!h || !canStopStandaloneWorker(h)) return;
  if (act === "open-stop") {
    popToggle("swk-stop", id, {busy: false, err: null});
    SWK_ERR = null;
    return render(false);
  }
  if (act === "go-stop" && popIs("swk-stop", id) && !POP.busy) {
    const pop = POP;
    pop.busy = true; pop.err = null; render(false);
    try {
      const r = await postJSON("api/worker/stop", {host: id});
      const j = await r.json().catch(() => ({}));
      if (!r.ok || (j.rc != null && j.rc !== 0)) throw new Error(j.error || j.out || "HTTP " + r.status);
      if (POP === pop) popClose();
      SWK_ERR = null;
      SWK_MSG = {id, m: j.msg || "已停止 worker"};
      clearTimeout(SWK_T);
      SWK_T = setTimeout(() => { SWK_MSG = null; render(false); }, 15000);
      render(false);
      collectNow(true);
    } catch (e) {
      if (POP === pop) { pop.busy = false; pop.err = e.message || String(e); }
      else SWK_ERR = {id, m: e.message || String(e)};
      render(false);
    }
  }
}
function standaloneQuotaTags(h, meta) {
  const src = {...h, ...(meta || {})}, tags = [];
  if (src.cpu_quota != null) tags.push(t("member.sh_quota_cpu", {n: src.cpu_quota}));
  if (src.mem_quota_gb != null) tags.push(t("member.sh_quota_mem", {n: src.mem_quota_gb}));
  if (src.vram_quota_gb != null) tags.push(t("member.sh_quota_vram", {n: src.vram_quota_gb}));
  if (src.mps_vram_gb != null) tags.push(t("member.sh_quota_mps", {n: src.mps_vram_gb}));
  tags.push(t(src.allow_shared_gpu ? "member.sh_quota_ext_share" : "member.sh_quota_ext_pause"));
  return tags;
}
function standaloneFeedback(h) {
  return (SWK_MSG?.id === h.id ? `<div class="rn-state">${esc(SWK_MSG.m)}</div>` : "")
    + (WSTART_MSG?.host === h.id ? `<div class="rn-state">${esc(WSTART_MSG.m)}</div>` : "")
    + (SWK_ERR?.id === h.id ? `<div class="rn-err">${esc(SWK_ERR.m)}</div>` : "")
    + (WSTART_ERR?.host === h.id ? `<div class="rn-err">${esc(WSTART_ERR.m)}</div>` : "");
}
// 抽屉「现在」资源条单行（srvDrawer 与 hostDrawer 共用，唯一实现）
const resBarRow = (l, bar, v, spk = "", lt = "") => `<span class="l" ${lt ? tip(lt) : ""}>${l}</span>${bar}<span class="v">${v}</span><div class="spk">${spk}</div>`;

// SCM 主机「现在」资源条与 24h/7d 迷你折线图区块（srvDrawer 与 hostDrawer 共用，唯一实现）
function srvNowSec(x) {
  const id = x.id, now = D.generated, a = x.sample || {}, F = D.fleet || {}, sh = F.share || {};
  if (LIVE && (!SER[id] || (!SER[id].busy && Date.now() - SER[id].at > 120000))) setTimeout(() => loadSer(id));
  const rows = (SER[id]?.rows || []).filter(r => r.t >= now - FRANGE * 3600), grp = "f:" + id, t0 = now - FRANGE * 3600, gap = (F.interval || 600) * 2.5;
  SPKG[grp] = {t0, t1: now, at: pt => { const r = nearest(rows, pt); return r ? `${ts(r.t)} ${fsnText(r.st)}${r.sh ? t("member.sh_shareable_suffix") : ""}` + (r.vt != null ? "\n" + t("member.sh_srv_tip_vram", {real: mb2g(r.vr), tot: mb2g(r.vt), all: mb2g(r.v)}) : "")
    + (r.u != null ? "\n" + t("member.sh_srv_tip_util", {u: Math.round(r.u), ur: Math.round(r.ur)}) : "") + (r.cr != null ? "\n" + t("member.sh_srv_tip_cpu", {used: g1(r.cr), tot: g1(r.cq)}) : "") + (r.mr != null ? "\n" + t("member.sh_srv_tip_mem", {used: g1(r.mr), tot: g1(r.ml)}) : "") : ""; }};
  const sp = (f, opt = {}) => rows.length > 1 ? spark(grp, t0, now, rows.map(r => [r.t, f(r)]), {gap, ...opt}) : `<span class="sm mut">${esc(t(SER[id]?.err ? "member.sh_spark_err" : "member.sh_spark_wait"))}</span>`;
  let r = "";
  if (a.vram_total) {
    const U = fUtil(x), fgs = a.gpus || [], mixKa = fleetMixedKaNote(fgs, a.state);
    const kaCards = fgs.filter(g => fCardIsKa(g, a.state));
    const kaB = a.state === "keepalive" ? a.util
      : (fgs.length > 1 && kaCards.length ? Math.round(kaCards.reduce((s, g) => s + (g.busy?.ka ?? g.util ?? 0), 0) / fgs.length) : 0);
    r += resBarRow(esc(t("member.sh_res_util")), fbar([[U.v, "var(--accent)", t("member.sh_res_actual")], [kaB, KA, t("common.keepalive"), "hatch"]], 100, "big"),
      `${U.big}${mixKa ? `<span class="mut">${esc(mixKa)}</span>` : (U.sub ? `<span class="mut">${esc(U.sub)}</span>` : "")}`, sp(r => r.ur, {ref: sh.util}), U.tip + "\n" + t("member.sh_srv_util_spark_tip"));
    r += resBarRow(esc(t("member.sh_res_vram")), fbar([[a.vram_real, "var(--accent)", t("member.sh_res_actual_gib", {v: mb2g(a.vram_real)})], [a.vram_ka, KA, t("member.sh_res_ka_gib", {v: mb2g(a.vram_ka)}), "hatch"], [a.vram - a.vram_real - a.vram_ka, "var(--muted)", t("member.sh_srv_vram_other"), "hatch"]], a.vram_total, "big"),
      `${mb2g(a.vram_real)} / ${mb2g(a.vram_total)} GiB<span class="mut">${esc(t("member.sh_srv_with_ka", {v: mb2g(a.vram)}))}</span>`, sp(r => r.vt ? 100 * r.vr / r.vt : null, {ref: sh.vram != null ? 100 * sh.vram : undefined}),
      fgs.map(g => t("member.sh_srv_gpu_line", {i: g.i, name: g.name, used: mb2g(g.used), tot: mb2g(g.total), util: fCardU(g, a.state).big}) + (fCardIsKa(g, a.state) ? t("member.sh_ka_only_paren") : "")).join("\n") + "\n" + t("member.sh_srv_vram_spark_tip"));
  }
  if (a.cpu_quota && a.cpu != null) r += resBarRow("CPU", fbar([[a.cpu_real, "var(--accent)", t("member.sh_res_actual_core", {v: g1(a.cpu_real)})], [a.cpu - a.cpu_real, KA, t("common.keepalive"), "hatch"]], a.cpu_quota, "big"),
    `${g1(a.cpu_real)} / ${g1(a.cpu_quota)} ${esc(t("member.sh_unit_core"))}`, sp(r => r.cq ? 100 * r.cr / r.cq : null, {ref: sh.cpu != null ? 100 * sh.cpu : undefined}), t("member.sh_srv_cpu_quota_tip", {q: g1(a.cpu_quota), n: a.nproc}));
  if (a.mem) r += resBarRow(esc(t("member.sh_res_mem")), fbar([[a.mem_real, "var(--accent)", t("member.sh_res_actual_gib", {v: g1(a.mem_real)})], [a.mem.used - a.mem_real, KA, t("common.keepalive"), "hatch"]], a.mem.limit, "big"),
    `${g1(a.mem_real)} / ${g1(a.mem.limit)} GiB`, sp(r => r.ml ? 100 * r.mr / r.ml : null, {ref: sh.mem != null ? 100 * sh.mem : undefined}),
    t(a.mem_ka == null ? "member.sh_srv_mem_tip_noka" : "member.sh_srv_mem_tip_ka"));
  const L = x.lw, hm = isManagedScmSrv(x) && hostForSrv(x);
  if (L) r += resBarRow(esc(t("member.sh_res_local_disk")), lwBar(L, hm?.status?.storage?.local), lwVal(L), heatTag(lwHeat(L)) || esc(t("member.sh_cleared_on_renew")), LW_TIP);
  return dSec(esc(t("member.sh_sec_now")), r ? `<div class="rs">${r}</div>` : `<div class="empty">${x.error ? esc(x.error) : esc(t("member.sh_not_probed_yet"))}</div>`, `<span class="sm mut">${esc(t("member.sh_srv_now_legend"))}</span><span class="sp"></span>
    <span class="seg">${[[24, t("member.sh_range_24h")], [168, t("member.sh_range_7d")]].map(([v, l]) => `<button data-frange="${v}" class="${v === FRANGE ? "on" : ""}">${esc(l)}</button>`).join("")}</span>`);
}

// SCM 主机「在跑什么」进程卡片区块（srvDrawer 与 hostDrawer 共用，唯一实现）
function srvWorkSec(x, {allowKaMark = true} = {}) {
  const a = x.sample || {}, ws = a.work || [];
  const kaPop = w => {
    if (!allowKaMark || !canOps() || w.kind !== "job" || !w.pid) return "";
    const key = `${x.id}:${w.pid}`, open = popIs("kamark", key), kw = w.ka_word || w.label || "";
    const btn = `<button class="btn mini-btn" data-fop="kamark" data-id="${esc(x.id)}" data-name="${w.pid}" aria-haspopup="dialog" aria-expanded="${open}" ${tip(t("member.sh_ka_mark_tip"))}>${esc(t("member.sh_ka_mark_btn"))}</button>`;
    const body = !open ? "" : `<b>${esc(t("member.sh_ka_mark_title", {label: w.label}))}</b>
      <div class="rn-note">${esc(t("member.sh_ka_mark_note_a"))}<code>${esc(kw)}</code>${esc(t("member.sh_ka_mark_note_b"))}</div>
      ${POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : ""}`;
    const go = `<button class="btn pri" data-fop="kamarkgo" data-id="${esc(x.id)}" data-name="${w.pid}" ${POP?.busy ? "disabled" : ""}>${esc(t(POP?.busy ? "common.saving" : "member.sh_ka_mark_confirm"))}</button>`;
    return `<span class="sp"></span>` + popConfirm(btn, open, body, go);
  };
  return dSec(esc(t("member.sh_sec_running")), (ws.length ? `<div class="dws">${ws.map(w => `<div class="dw"><div class="row"><span class="badge ${FSB[w.kind]}">${esc(fsnText(w.kind))}</span><b>${esc(w.label)}</b>${w.rule ? `<span class="sm mut" ${tip(t("member.sh_hit_rule", {rule: w.rule}))}>${esc(t("member.sh_rule_badge"))}</span>` : ""}
      ${w.owner ? `<span class="sm mut" ${tip(t("member.sh_work_owner_tip"))}>${esc(t("member.sh_possessive", {who: w.owner}))}</span>` : ""}
      ${kaPop(w)}</div>
      ${(w.names || []).filter(n => n !== w.label).length ? nameSum(w.names.filter(n => n !== w.label)) : ""}
      <div class="sm mut">${esc(t("member.sh_work_meta", {vram: mb2g(w.mb), n: w.n}))}${w.etime != null ? esc(t("member.sh_work_etime", {dur: dur(w.etime)})) : ""}</div>
      ${w.cwd ? `<div class="sm"><code>${esc(w.cwd)}</code></div>` : ""}${(w.chain || []).length ? `<details><summary class="sm">${esc(t("member.sh_parent_chain"))}</summary><pre>${esc(w.chain.join("\n"))}</pre></details>` : ""}</div>`).join("")}</div>`
    : `<div class="empty">${a.work ? esc(t("member.sh_no_gpu_proc")) : x.error ? esc(x.error) : esc(t("member.sh_not_probed_yet"))}</div>`)
    + (a.vscode || a.terms ? `<div class="sm mut" style="margin-top:6px">${esc(t("member.sh_non_gpu_active", {what: [a.vscode ? t("member.sh_vscode_remote") : "", a.terms ? t("member.sh_ssh_terms", {n: a.terms}) : ""].filter(Boolean).join(t("member.sh_sep_comma"))}))}</div>` : ""));
}

// 通用主机「现在」资源条与 6h/24h 曲线区块（复刻 srvNowSec 的 .rs + fbar + spark 视觉组件，复用 ensureHostSeries 按需 ETag 懒加载）
function hostNowSec(h) {
  const c = hostCaps(h), isEph = c.source === "ephemeral", isLoc = c.home?.[0] === "local";
  const hasInfo = !!h.status?.info, info = h.status?.info || {}, gs = info.gpus || [];
  const cpuTot = info.cpu_quota || info.nproc || 0, mem = info.mem;
  const now = D.generated || Date.now() / 1000, t0 = now - RANGE * 3600;
  const lazySer = hasInfo && !Array.isArray(h.series) && !!h.series_omitted && LIVE;
  if (lazySer) ensureHostSeries(h.id);
  const hser = HSER[h.id], serRows = Array.isArray(h.series) ? h.series : (hser?.rows || []);
  const hasSerCap = hasInfo && (Array.isArray(h.series) || !!h.series_omitted);
  const serLoading = lazySer && hser?.rows == null && !hser?.err, serErr = lazySer && hser?.rows == null && !!hser?.err;
  const rows = serRows.filter(x => x.t >= t0), grp = "hd:" + h.id;
  if (rows.length > 1) {
    SPKG[grp] = {t0, t1: now, at: pt => {
      const r = nearest(rows, pt);
      return r ? `${ts(r.t)}\n` + t("member.sh_hd_tip_mem", {used: g1(r.mem), lim: g1(r.lim)}) + (r.anon != null ? t("member.sh_hd_tip_anon", {v: g1(r.anon)}) : "")
        + (r.gpu || []).map((g, k) => "\n" + t("member.sh_hd_tip_gpu", {i: gs[k]?.i ?? k, used: mb2g(g[0]), tot: mb2g(g[1]), util: pctText(g[3])})).join("")
        + (r.cpu != null ? "\n" + t("member.sh_hd_tip_cpu", {used: g1(r.cpu)}) + (r.thr ? t("member.sh_hd_tip_thr", {v: g1(r.thr)}) : "") : "") : "";
    }};
  }
  const sp = (f, opt = {}, fb = "") => rows.length > 1 ? spark(grp, t0, now, rows.map(x => [x.t, f(x)]), opt)
    : serLoading ? `<span class="sm mut">${esc(t("member.sh_spark_loading"))}</span>` : serErr ? `<span class="sm mut">${esc(t("member.sh_spark_err"))}</span>` : fb || `<span class="sm mut">${esc(t("member.sh_spark_wait"))}</span>`;
  let r = "", cardDetailHtml = "", gpuSumTxt = "";
  if (gs.length) {
    const allMps = gs.every(g => g.backend === "mps");
    const vUsed = gs.reduce((a, g) => a + (g.used || 0), 0);
    const vTot = gs.reduce((a, g) => a + (g.total || 0), 0);
    const uInfos = gs.map(g => gpuUnacctInfo(h, g));
    const anyExtPaused = uInfos.some(u => u.isExternal && u.paused);
    const anyUnavailPaused = uInfos.some(u => u.isUnavailable && u.paused);
    const anyUnknown = uInfos.some(u => u.isUnknown);
    const anyUnavail = uInfos.some(u => u.isUnavailable);
    const nmSummary = gpuModelSummary(gs, {singleCount: gs.length > 1, fallback: "GPU"});
    gpuSumTxt = nmSummary;
    const nmHtml = `<b>${esc(nmSummary)}</b>`;
    const hc = hostGpuCards(h, {isOtherJob, visibleProject, projLabel: p => pname(p), projColor: p => color(p), etaOf, admin: !LIVE});
    const gpuTip = (hc?.cards || []).map(c => c.tip).join("\n\n") || gs.map((g, pos) => {
      const mps = g.backend === "mps";
      const u = mps ? null : utilText(gpuBusy(h, g.i), g.util);
      const nm = gpuShortName(g.name) || `GPU ${g.i}`;
      const uNote = uInfos[pos].line ? `（${uInfos[pos].line}）` : "";
      return t("member.sh_hd_gpu_line", {i: g.i, name: nm, used: mb2g(g.used), tot: mb2g(g.total)}) + (u ? t("member.sh_hd_gpu_util", {util: u.big}) : t("member.sh_hd_gpu_umem")) + uNote;
    }).join("\n");
    if (hc?.cards?.length && (hc.cards.length > 1 || hc.summary.hasHold)) {
      const stMeta = {
        run: [t("member.sh_st_run"), "b-info"],
        other_proj: [t("member.sh_st_other"), "b-mute"],
        hold: [t("member.sh_st_hold"), "b-warn"],
        ext: [t("member.sh_st_ext"), "b-warn"],
        ka: [t("common.keepalive"), "b-mute"],
        free: [t("member.sh_fsn_idle"), "b-ok"],
      };
      cardDetailHtml = `<div class="hc-card-list">${hc.cards.map(c => {
        const [stTxt, stCls] = c.hostExclLocked
          ? (c.state === "other_proj" ? [t("member.sh_st_other"), "b-mute"] : [t("member.sh_st_excl"), "b-warn"])
          : c.state === "ext" && c.ownerPaused && !c.unacct
          ? [t("member.sh_st_paused"), "b-warn"]
          : c.state === "ext" && c.unacctKind === "unavailable" && !c.ownerPaused
          ? [t("member.sh_st_query_fail"), "b-mute"]
          : (c.state === "ext" && c.kaStuck && !c.unacct && !c.ownerPaused ? [t("common.keepalive"), "b-warn"] : (stMeta[c.state] || [t("member.sh_fsn_idle"), "b-ok"]));
        const who = c.state === "run" ? `${esc(c.label)}${c.groupSize > 1 ? ` <span class="badge b-mute tag-sm num">${esc(t("member.sh_n_gpu", {n: c.groupSize}))}</span>` : ""}`
          : c.state === "other_proj"
            ? `<span class="dot" style="background:${c.bg}"></span> <span${c.person ? "" : ` class="mut"`}>${esc(c.hostExclLocked ? t("member.sh_locked_by", {who: c.label}) : c.label)}${!c.hostExclLocked && c.groupSize > 1 ? `（${esc(t("member.sh_n_gpu", {n: c.groupSize}))}）` : ""}</span>`
          : c.state === "hold" ? `<span style="color:var(--warn)">${esc(c.holdText || t("member.sh_draining_hold"))}</span>`
          : c.state === "ext" ? `<span class="mut">${esc(c.label)}</span>`
          : c.state === "ka" ? `<span class="mut">${esc(t("member.sh_idle_ka_running"))}</span>`
          : `<span class="mut">${esc(t("member.sh_idle_schedulable"))}</span>`;
        const cModel = gpuShortName(c.name);
        return `<div class="hc-card-row" ${tip(c.tip)}><span class="hc-ci num">#${c.i}</span><span class="badge ${stCls} tag-sm">${esc(stTxt)}</span><span class="hc-cm num">${mb2g(c.used)}/${mb2g(c.total)}G</span><span class="hc-cu num">${esc(c.util)}</span><span class="hc-cw ell">${who}</span>${cModel && hc.cards.some(x => x.name !== c.name) ? `<span class="sm mut nw">${esc(cModel)}</span>` : ""}</div>`;
      }).join("")}</div>`;
    }
    if (!allMps) {
      const avg = utilAvg(gs.map(g => gpuBusy(h, g.i)), gs.map(g => g.util));
      const u = utilText(avg);
      const uNum = Math.max(0, Math.min(100, u.v != null ? u.v : (gs.reduce((a, g) => a + (g.util || 0), 0) / gs.length)));
      const uSpk = hasSerCap ? sp(x => {
        const vs = (x.gpu || []).map(g => g?.[3]).filter(v => v != null);
        return vs.length ? vs.reduce((a, b) => a + b, 0) / vs.length : null;
      }, {}, nmHtml) : nmHtml;
      r += resBarRow(esc(t("member.sh_res_util")), fbar([[uNum, "var(--accent)", t("member.sh_res_util_val", {v: u.big})]], 100, "big"),
        `${esc(u.big)}${u.sub ? `<span class="mut">${esc(u.sub)}</span>` : ""}`, uSpk, u.tip + "\n" + gpuTip);
    }
    const extN = (h.status?.external || []).length;
    const vStatusTxt = anyExtPaused ? ` · <span style="color:var(--warn)">${esc(t("member.sh_ext_gpu_busy"))}</span>`
      : anyUnavailPaused ? ` · <span class="mut">${esc(t("member.sh_query_fail_paused"))}</span>`
      : anyUnknown ? ` · <span class="mut">${esc(t("member.sh_proc_invisible"))}</span>`
      : anyUnavail ? ` · <span class="mut">${esc(t("member.sh_st_query_fail"))}</span>` : "";
    const vStatusBadge = anyExtPaused ? ` <span class="badge b-warn">${esc(t("member.sh_ext_gpu_busy"))}</span>`
      : anyUnavailPaused ? ` <span class="badge b-mute">${esc(t("member.sh_query_fail_paused"))}</span>`
      : anyUnknown ? ` <span class="badge b-mute">${esc(t("member.sh_proc_invisible"))}</span>`
      : anyUnavail ? ` <span class="badge b-mute">${esc(t("member.sh_st_query_fail"))}</span>` : "";
    const vFb = allMps ? nmHtml : `${esc(t("member.sh_n_gpu_sp", {n: gs.length}))}${extN ? ` · ${esc(t("member.sh_ext_count", {n: extN}))}` : ""}${vStatusTxt}`;
    const vSpk = hasSerCap ? sp(x => {
      const gt = (x.gpu || []).reduce((a, g) => a + (g?.[1] || 0), 0);
      const gu = (x.gpu || []).reduce((a, g) => a + (g?.[0] || 0), 0);
      return gt ? 100 * gu / gt : null;
    }, {}, vFb) : vFb;
    const vBarSegs = (() => {
      const unkMb = gs.reduce((a, g, pos) => a + (uInfos[pos].isUnknown ? uInfos[pos].barMb : 0), 0);
      const unaMb = gs.reduce((a, g, pos) => a + (uInfos[pos].isUnavailable ? uInfos[pos].barMb : 0), 0);
      if (!anyExtPaused && (unkMb > 0 || unaMb > 0)) {
        const cap = Math.max(0, vTot);
        const uM = Math.min(cap, unkMb), naM = Math.min(Math.max(0, cap - uM), unaMb);
        const kM = Math.max(0, Math.min(cap, vUsed) - uM - naM);
        return [
          ...(kM > 0 ? [[kM, "var(--accent)", t("member.sh_res_attributed_gib", {v: mb2g(kM)})]] : []),
          ...(uM > 0 ? [[uM, "var(--vram-unknown)", t("member.sh_res_unattr_gib", {v: mb2g(uM)}), "hatch-soft"]] : []),
          ...(naM > 0 ? [[naM, "var(--vram-unavail)", t("member.sh_res_query_fail_gib", {v: mb2g(naM)}), "hatch-soft"]] : []),
        ];
      }
      return [[vUsed, anyExtPaused ? "var(--warn)" : "var(--accent)", t("member.sh_res_used_gib", {v: mb2g(vUsed)})]];
    })();
    r += resBarRow(esc(t(allMps ? "member.sh_res_umem" : "member.sh_res_vram")), fbar(vBarSegs, vTot || Math.max(vUsed, 1), "big"),
      vTot ? `${mb2g(vUsed)} / ${mb2g(vTot)} GiB${vStatusBadge}` : "—", vSpk, gpuTip);
  } else if (isEph && h.accel) {
    r += resBarRow(esc(t("member.sh_res_accel")), fbar([[0, "var(--accent)"]], 1, "big"), `<b>${esc(h.accel)}</b>`, `<span class="mut">${esc(t("member.sh_wait_sample"))}</span>`);
  }
  if (info.cpu_used != null || cpuTot) {
    const thr = thrTag(h);
    const cFb = thr || (h.cpu_quota != null ? esc(t("member.sh_cap_core", {n: h.cpu_quota})) : "");
    const cSpk = hasSerCap && cpuTot ? sp(x => x.cpu != null ? 100 * x.cpu / cpuTot : null, {}, cFb) : cFb;
    r += resBarRow("CPU", fbar([[info.cpu_used || 0, "var(--accent)", t("member.sh_res_used_core", {v: g1(info.cpu_used)})]], cpuTot || Math.max(info.cpu_used || 1, 1), "big"),
      `${info.cpu_used != null ? g1(info.cpu_used) : "—"} / ${cpuTot ? g1(cpuTot) : "—"} ${esc(t("member.sh_unit_core"))}${thr ? ` ${thr}` : ""}`, cSpk);
  }
  if (mem) {
    const hi = mem.limit && (mem.anon ?? mem.used) / mem.limit >= 0.9;
    const mFb = h.mem_quota_gb != null ? esc(t("member.sh_cap_gib", {n: h.mem_quota_gb})) : (mem.anon != null ? esc(t("member.sh_mem_nonrec", {v: g1(mem.anon)})) : "");
    const mSpk = hasSerCap ? sp(x => x.lim ? 100 * (x.anon ?? x.mem) / x.lim : null, {ref: 90}, mFb) : mFb;
    r += resBarRow(esc(t("member.sh_res_mem")), fbar([[mem.used || 0, hi ? "var(--bad)" : "var(--accent)", t("member.sh_res_used_gib", {v: g1(mem.used)})]], mem.limit || Math.max(mem.used || 1, 1), "big"),
      `${g1(mem.used)} / ${g1(mem.limit)} GiB${mem.anon != null ? `<span class="mut">${esc(t("member.sh_mem_nonrec", {v: g1(mem.anon)}))}</span>` : ""}`, mSpk);
  }
  const dl = diskLine(h, {shared: (isEph || isLoc) ? null : sharedParts()});
  if (dl && dl.totalGb) {
    const usedGb = Math.max(0, dl.totalGb - (dl.freeGb || 0));
    const lbl = t(dl.kind === "ephemeral" ? "member.sh_disk_eph" : dl.kind === "local" ? "member.sh_disk_local" : "member.sh_disk_shared");
    const recN = isLoc ? (h.work_disk?.reclaimable || []).length : 0;
    const dkRight = dl.gate ? `<span style="color:var(--bad)">${esc(t("member.sh_disk_gate"))}</span>` : recN ? `<span style="color:var(--warn)">${esc(t("member.sh_disk_reclaim", {n: recN}))}</span>` : `<span class="mut">${esc(dl.scope)}</span>`;
    r += resBarRow(esc(lbl), fbar([[usedGb, dl.warn ? "var(--bad)" : "var(--accent)", t("member.sh_res_used_gib", {v: g1(usedGb)})]], dl.totalGb || 1, "big"),
      `<span style="${dl.warn ? "color:var(--bad);font-weight:600" : ""}">${esc(t("member.sh_disk_free", {free: g1(dl.freeGb), tot: g1(dl.totalGb)}))}</span>`,
      dkRight, dl.tip);
  }
  const opL = hostOpLabel(h);
  const emptyMsg = h.error && opL ? esc(t("member.sh_hd_op_recover", {op: opL})) : h.error ? esc(h.error) : h.lan_off ? esc(t("member.sh_hd_lan_off")) : hasInfo ? esc(t("member.sh_hd_cpu_only")) : esc(t("member.sh_hd_no_sample"));
  const gpuHead = gpuSumTxt ? `<span class="sm mut" style="font-weight:400">· ${esc(gpuSumTxt)}</span>` : "";
  const rangeSeg = gpuHead + (hasSerCap ? `<span class="sp"></span><span class="seg">${[6, 24].map(v => `<button data-range="${v}" class="${v === RANGE ? "on" : ""}">${esc(t("member.sh_range_h", {n: v}))}</button>`).join("")}</span>` : "");
  return dSec(esc(t("member.sh_sec_now")), r ? `<div class="rs">${r}</div>${cardDetailHtml}` : `<div class="empty">${emptyMsg}</div>`, rangeSeg);
}

// 通用主机「在跑什么」卡片区块（复刻 srvWorkSec 的 .dws > .dw 视觉组件，补齐显存/CPU/ETA/阶段/排队原因）
function hostWorkSec(h, {srv = null} = {}) {
  const now = D.generated || Date.now() / 1000, run = jobsOf(h), wait = h.status?.waiting || [];
  if (!run.length && !wait.length && srv) return srvWorkSec(srv, {allowKaMark: false});
  const gpuIdx = Object.fromEntries((h.status?.info?.gpus || []).map(g => [g.uuid, g.i]));
  const items = [];
  for (const j of run) {
    if (isOtherJob(j)) {
      const u = j.use || {}, e = etaOf({...j, h}), ps = otherProgSteps(j), hasP = !!otherPersonName(j);
      const om = [
        u.vram != null ? t("member.sh_vram_gib", {v: mb2gs(u.vram)}) : "",
        u.cores != null ? t("member.sh_cores_n", {v: g1s(u.cores)}) : "",
        ps ? t("member.sh_prog_steps", {a: ps[0], b: ps[1]}) : typeof j.prog_pct === "number" && Number.isFinite(j.prog_pct) ? t("member.sh_prog_pct", {p: Math.max(0, Math.min(100, Math.round(j.prog_pct)))}) : "",
        e ? (e.rem < 0 ? t("member.sh_eta_over", {dur: dur(-e.rem)}) : t("member.sh_eta_done", {ts: tsHM(e.ts)})) : "",
      ].filter(Boolean).join(" · ");
      items.push(`<div class="dw"><div class="row"><span class="badge b-ok">${esc(t("member.sh_st_run"))}</span><span class="dot" style="background:${otherPersonColor(j)}"></span><span${hasP ? "" : ` class="mut"`}>${esc(otherJobLabel(j, "run"))}</span></div>${om ? `<div class="sm mut">${esc(om)}</div>` : ""}</div>`);
    } else {
      const pn = j.project ? projName(j.project) : "", u = j.use || {}, e = etaOf({...j, h});
      const gList = (j.gpus || []).map(x => gpuIdx[x] ?? x).join(",");
      const ph = ephemeralPhaseBadge(j);
      const ex = j.excl ? `<span class="badge b-ok">${esc(t(j.excl === "host" ? "member.sh_excl_host" : "member.sh_excl_gpu"))}</span>` : "";
      const ltBtn = jobLogTailBtn({...j, h}, {cls: "dw-lt"});
      const meta = [
        gList ? t("member.sh_gpu_list", {list: gList}) : "",
        u.vram != null ? t("member.sh_vram_gib", {v: mb2gs(u.vram)}) : "",
        u.cores != null ? t("member.sh_cores_n", {v: g1s(u.cores)}) : "",
        j.t0 ? t("member.sh_ran_dur", {dur: dur(now - j.t0)}) : "",
        e ? (e.rem < 0 ? t("member.sh_eta_over", {dur: dur(-e.rem)}) : t("member.sh_eta_done", {ts: tsHM(e.ts)})) : "",
      ].filter(Boolean).join(" · ");
      items.push(`<div class="dw"><div class="row wrap"><span class="badge b-ok">${esc(t("member.sh_st_run"))}</span>${pn}<b>${esc(j.name || j.id || t("member.sh_job_fallback"))}</b>${ex}${ph}${ltBtn ? `<span class="sp"></span>${ltBtn}` : ""}</div>${meta ? `<div class="sm mut">${esc(meta)}</div>` : ""}</div>`);
    }
  }
  for (const w of wait) {
    if (isOtherJob(w)) {
      const hasP = !!otherPersonName(w);
      items.push(`<div class="dw"><div class="row"><span class="badge b-warn">${esc(t("member.sh_st_queued"))}</span><span class="dot" style="background:${otherPersonColor(w)}"></span><span${hasP ? "" : ` class="mut"`}>${esc(otherJobLabel(w, "wait"))}</span></div></div>`);
    } else {
      const pn = w.project ? projName(w.project) : "";
      const pos = w.pos ? `<span class="sm mut">${esc(t("member.sh_wait_rank", {n: w.pos.n}))}${w.pos.barrier ? esc(t("member.sh_wait_barrier_sfx")) : ""}</span>` : "";
      const ex = w.excl ? `<span class="badge b-warn">${esc(t("member.sh_st_excl"))}</span>` : "";
      const bd = w.pos ? behindDesc(w.pos, pname) : "";
      const wMeta = [bd ? t("member.sh_yield_to", {who: bd}) : (w.why || ""), w.since ? t("member.sh_waited_dur", {dur: dur(now - w.since)}) : "", w.start ? (w.start <= now + 60 ? t("member.sh_eta_soon") : t("member.sh_eta_start", {ts: ts(w.start)})) : ""].filter(Boolean).join(" · ");
      items.push(`<div class="dw"><div class="row wrap"><span class="badge b-warn">${esc(t("member.sh_st_queued"))}</span>${pn}<b>${esc(w.name || w.job || t("member.sh_wait_job_fallback"))}</b>${ex}${pos}</div>${wMeta ? `<div class="sm mut">${esc(wMeta)}</div>` : ""}</div>`);
    }
  }
  return dSec(esc(t("member.sh_sec_running")), items.length ? `<div class="dws">${items.join("")}</div>` : `<div class="empty">${esc(t("member.sh_no_run_or_wait"))}</div>`);
}

// 主机详情「这台能做什么」能力区块（#690 U4，全由 labmon/caps.py FEATURE_NEEDS + supports() 单源生成）
function hostCapsSec(h) {
  const feats = hostFeatures(h);
  if (!feats.length) return "";
  const okList = feats.filter(f => f.ok), noList = feats.filter(f => !f.ok);
  const okHtml = okList.length
    ? `<div class="caps-ok">${okList.map(f => `<span class="chip caps-yes" ${tip(f.desc)}>✓ ${esc(f.label)}</span>`).join("")}</div>`
    : `<div class="sm mut">${esc(t("member.sh_caps_none"))}</div>`;
  const noHtml = noList.length
    ? `<div class="caps-no-wrap"><div class="sm mut caps-sub">${esc(t("member.sh_caps_unsupported_n", {n: noList.length}))}</div><ul class="caps-no">${noList.map(f =>
        `<li><span class="caps-no-k" ${tip(f.desc)}>✕ ${esc(f.label)}</span><span class="caps-no-w">${esc(f.why)}</span></li>`
      ).join("")}</ul></div>`
    : `<div class="sm mut" style="margin-top:6px">${esc(t("member.sh_caps_all"))}</div>`;
  return dSec(esc(t("member.sh_caps_title")), okHtml + noHtml, `${helpTip("host_caps")}<span class="sm mut">${esc(t("member.sh_caps_summary", {ok: okList.length, no: noList.length}))}</span>`, "host-caps");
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
// 主机优雅维护管理区（#1369）：唯一权限判断、管理详情懒加载、二次确认弹窗与提交；严格遵循后端 /api/host/maint* 契约
const HMAINT = {byHost: {}, busy: "", msg: null, err: null};
const HMAINT_LAN_TIP = "请在内网入口管理主机维护";
function canHostMaint(h) {
  if (!h || isEphemeralHost(h) || !hostSupports(h, "host_maint").ok) return false;
  if (!LIVE || !ME?.admin || ME.entry !== "lan" || !ME.scopes?.includes("admin")) return false;
  if (h.owner && String(ME.name || "").toLowerCase() !== String(h.owner).toLowerCase()) return false;
  return true;
}
function hostMaintLanNote(h) {
  if (!h || isEphemeralHost(h) || !hostSupports(h, "host_maint").ok) return "";
  if (!LIVE || !ME?.admin || canHostMaint(h)) return "";
  if (h.owner && String(ME.name || "").toLowerCase() !== String(h.owner).toLowerCase()) return "";
  return HMAINT_LAN_TIP;
}
function hostMaintNeed(id, force = false) {
  const h = (D.hosts || []).find(x => x.id === id);
  if (!h || !canHostMaint(h)) return;
  const cur = HMAINT.byHost[id];
  if (!force && cur && (cur.loading || (cur.at && Date.now() - cur.at < 15000))) return;
  HMAINT.byHost[id] = {data: cur?.data || null, at: cur?.at || 0, loading: true, err: null};
  api(`api/host/maint?id=${encodeURIComponent(id)}`, {cache: "no-store"}).then(async r => {
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    HMAINT.byHost[id] = {data: j.maintenance || null, at: Date.now(), loading: false, err: null};
    render(false);
  }).catch(e => {
    HMAINT.byHost[id] = {data: HMAINT.byHost[id]?.data || null, at: Date.now(), loading: false, err: e?.message || String(e)};
    render(false);
  });
}
function hostMaintActionPick(h, curAction) {
  if (!hostSupports(h, "win_maint_task").ok) return "";
  const cur = curAction || "manual";
  const opts = [
    ["manual", "手动维护（仅排空）", "排空后等待人工处理，再点完成并核验"],
    ["install_and_reboot", "安装更新并按需重启", "排空后交由本地 Windows 执行器装更新并重启"],
    ["refresh_pause", "刷新暂停更新", "排空后仅刷新 Windows 暂停更新期限"],
  ];
  return `<div class="hm-fld"><span class="sm">维护方式</span><div class="hm-rad">${opts.map(([v, lbl, sub]) =>
    `<label><input type="radio" name="hm-act" value="${v}" data-hmaint-act="${v}"${cur === v ? " checked" : ""}><span><b>${esc(lbl)}</b> <span class="sm mut">${esc(sub)}</span></span></label>`
  ).join("")}</div></div>`;
}
function hostMaintPopBtns(h, det) {
  const m = det || h.maintenance || {};
  const st = String(m.state || "idle");
  const busy = HMAINT.busy === h.id;
  const dis = busy ? " disabled" : "";
  const btns = [];
  const idleOrFailed = (st === "idle" || st === "failed") && !m.can_cancel && !m.can_finish && !m.can_reset;
  if (idleOrFailed) {
    const openStart = popIs("hm-start", h.id);
    const actCur = openStart ? (POP.hmAction || "manual") : "manual";
    const startBody = `<div><b>立即安排维护</b></div><div class="sm mut" style="margin-top:4px">从下一轮开始排空，窗口 5 小时，等在跑任务自然结束。</div>`
      + hostMaintActionPick(h, actCur)
      + (openStart && POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "");
    btns.push(popConfirm(
      `<button type="button" class="btn pri mini-btn" data-hmaint-pop="hm-start" data-hid="${esc(h.id)}"${dis}>立即维护</button>`,
      openStart, startBody,
      `<button type="button" class="btn pri" data-hmaint-go="start" data-hid="${esc(h.id)}"${dis}>${busy ? "提交中…" : "确认开始"}</button>`,
      true
    ));
    const openSched = popIs("hm-sched", h.id);
    const durH = openSched ? (Number(POP.hmDur) || 5) : 5;
    const schedAct = openSched ? (POP.hmAction || "manual") : "manual";
    const durOpts = [[2, "2h"], [5, "5h"], [8, "8h"], [12, "12h"], [24, "24h"]];
    const schedBody = `<div><b>预约维护窗口</b></div><div class="hm-flds">`
      + whenPick("hm-at", "开始时间", openSched ? POP.until : "", "清空", "请选择将来的开始时间", {fresh: openSched && POP.wnow, stop: openSched && POP.stop})
      + `<div class="hm-fld"><span class="sm">窗口时长</span><div class="seg" role="radiogroup" aria-label="窗口时长">${durOpts.map(([v, l]) => `<button type="button" role="radio" aria-checked="${durH === v ? "true" : "false"}" class="${durH === v ? "on" : ""}" data-hmaint-dur="${v}">${l}</button>`).join("")}</div></div>`
      + hostMaintActionPick(h, schedAct)
      + `</div>`
      + (openSched && POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "");
    btns.push(popConfirm(
      `<button type="button" class="btn mini-btn" data-hmaint-pop="hm-sched" data-hid="${esc(h.id)}"${dis}>预约维护</button>`,
      openSched, schedBody,
      `<button type="button" class="btn pri" data-hmaint-go="schedule" data-hid="${esc(h.id)}"${dis}>${busy ? "提交中…" : "确认预约"}</button>`,
      true
    ));
  }
  if (m.can_cancel) {
    const openCan = popIs("hm-cancel", h.id);
    const canBody = `<div><b>取消本次维护？</b></div><div class="sm mut" style="margin-top:4px">撤销维护预约并解除维护排空，已有的人工排空不受影响。</div>`
      + (openCan && POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "");
    btns.push(popConfirm(
      `<button type="button" class="btn mini-btn" data-hmaint-pop="hm-cancel" data-hid="${esc(h.id)}"${dis}>取消维护</button>`,
      openCan, canBody,
      `<button type="button" class="btn pri" data-hmaint-go="cancel" data-hid="${esc(h.id)}"${dis}>${busy ? "提交中…" : "确认取消"}</button>`,
      false
    ));
  }
  if (m.can_finish) {
    const openFin = popIs("hm-finish", h.id);
    const finBody = `<div><b>申请完成并核验？</b></div><div class="sm mut" style="margin-top:4px">确认人工维护已完成（或已核查结果），看板将在核验恢复后解除排空。</div>`
      + (openFin && POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "");
    btns.push(popConfirm(
      `<button type="button" class="btn pri mini-btn" data-hmaint-pop="hm-finish" data-hid="${esc(h.id)}"${dis}>完成并核验</button>`,
      openFin, finBody,
      `<button type="button" class="btn pri" data-hmaint-go="finish" data-hid="${esc(h.id)}"${dis}>${busy ? "提交中…" : "确认提交"}</button>`,
      false
    ));
  }
  if (m.can_reset) {
    const openRst = popIs("hm-reset", h.id);
    const rstBody = `<div><b>解除维护熔断？</b></div><div class="sm mut" style="margin-top:4px">先核对宿主机与 worker 状态，确认上一笔维护已收尾。解除后将清零失败计数并恢复维护能力，保留上次错误记录。</div>`
      + (openRst && POP.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "");
    btns.push(popConfirm(
      `<button type="button" class="btn dng mini-btn" data-hmaint-pop="hm-reset" data-hid="${esc(h.id)}"${dis}>解除熔断</button>`,
      openRst, rstBody,
      `<button type="button" class="btn dng" data-hmaint-go="reset" data-hid="${esc(h.id)}"${dis}>${busy ? "提交中…" : "确认解除"}</button>`,
      false
    ));
  }
  return btns;
}
function hostMaintSec(h, now) {
  if (!h || isEphemeralHost(h)) return "";
  const can = canHostMaint(h);
  const lanNote = hostMaintLanNote(h);
  const entry = can ? HMAINT.byHost[h.id] : null;
  const det = entry?.data || null;
  const ms = hostMaintState(h, now, det);
  if (!ms && !can && !lanNote) return "";
  if (LIVE && ME && !ME.admin) {
    return ms ? dSec(`主机维护${helpTip("host_maint")}`, hostMaintBanner(h, now)) : "";
  }
  const parts = [];
  if (ms) parts.push(hostMaintBanner(h, now, {detail: det}));
  else if (can) parts.push(`<div class="sm mut">当前没有进行中的维护计划。</div>`);
  if (det) {
    const kv = [];
    if (det.action) kv.push(["维护方式", esc(HOST_MAINT_ACTIONS[det.action] || det.action)]);
    if (det.source) kv.push(["触发来源", esc(HOST_MAINT_SOURCES[det.source] || det.source)]);
    if (det.phase) kv.push(["执行阶段", esc(HOST_MAINT_PHASES[det.phase] || det.phase)]);
    if (det.pause_until) kv.push(["暂停更新到期", ts(det.pause_until)]);
    if (det.watchdog_ready_at) kv.push(["看门狗就绪", tsNear(det.watchdog_ready_at)]);
    if (det.deferred > 0) kv.push(["已顺延", `${det.deferred} 次`]);
    if (det.failures > 0) kv.push(["连续失败", `<span style="color:var(--bad)">${det.failures} 次</span>`]);
    if (det.result) kv.push(["上次结果", `${esc(HOST_MAINT_RESULTS[det.result] || det.result)}${det.completed_at ? ` <span class="sm mut">（${tsNear(det.completed_at)}）</span>` : ""}`]);
    if (det.last_error) kv.push(["上次原因", `<span style="color:var(--bad)">${esc(hostMaintErrText(det.last_error))}</span>`]);
    if (kv.length) parts.push(kvHtml(kv));
  } else if (can && entry?.loading) {
    parts.push(`<div class="sm mut" style="margin-top:4px">正在读取维护详情…</div>`);
  } else if (can && entry?.err) {
    parts.push(`<div class="rn-err">读取维护详情失败：${esc(entry.err)}</div>`);
  }
  if (can) {
    const btns = hostMaintPopBtns(h, det);
    if (btns.length) parts.push(`<div class="hm-acts">${btns.join("")}</div>`);
  } else if (lanNote) {
    parts.push(`<div class="sm mut" style="margin-top:6px">${esc(lanNote)}</div>`);
  }
  if (HMAINT.msg?.id === h.id) parts.push(`<div class="rn-state">${esc(HMAINT.msg.m)}</div>`);
  if (HMAINT.err?.id === h.id) parts.push(`<div class="rn-err">${esc(HMAINT.err.m)}</div>`);
  return dSec(`主机维护${helpTip("host_maint")}`, parts.join(""));
}
async function hostMaintAct(hid, op) {
  const h = (D.hosts || []).find(x => x.id === hid);
  if (!h || !canHostMaint(h) || HMAINT.busy) return;
  const payload = {id: hid};
  if (op === "start" || op === "schedule") {
    const act = POP?.hmAction || "manual";
    if (act !== "manual" && hostSupports(h, "win_maint_task").ok) payload.action = act;
  }
  if (op === "schedule") {
    if (whenStop("hm-at", POP?.until, POP?.wnow)) {
      if (POP) POP.stop = true;
      return;
    }
    const at = Math.floor(whenT(POP.until));
    const durH = Math.min(24, Math.max(1, Number(POP?.hmDur) || 5));
    payload.at = at;
    payload.until = at + durH * 3600;
  }
  HMAINT.busy = hid;
  HMAINT.msg = null;
  HMAINT.err = null;
  if (POP) POP.err = null;
  render(false);
  try {
    const r = await postJSON(`api/host/maint/${op}`, payload);
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
    if (j.maintenance) HMAINT.byHost[hid] = {data: j.maintenance, at: Date.now(), loading: false, err: null};
    const okMsg = {
      start: "已开始安排维护，下一轮将启动排空。",
      schedule: "已预约维护窗口。",
      cancel: "已提交取消维护，下一轮将撤回维护指令。",
      finish: "已提交完成核验，待核验恢复后解除排空。",
      reset: "已解除维护熔断。",
    }[op] || "操作已提交。";
    HMAINT.msg = {id: hid, m: okMsg};
    whenBlur();
    popClose();
    poll();
  } catch (e) {
    const m = e?.message || String(e);
    if (POP) POP.err = m;
    else HMAINT.err = {id: hid, m};
  } finally {
    HMAINT.busy = "";
    render(false);
  }
}

function hostDrawer(id) {
  const h = (D.hosts || []).find(x => x.id === id);
  if (!h) {
    const e = (D.ephemeral_ended || []).find(x => x.id === id);     // 已结束的临时实例不是主机（#677）
    return dHead(`<span class="fav">${icon(e ? "cloud" : "server")}</span>`, esc(e ? ephemeralSpec(e) : id), esc(t(e ? "member.sh_hd_eph_ended" : "member.sh_hd_title")))
      + `<div class="db">${e ? ephEndedCard(e, "host-drw") : `<div class="card"><div class="empty">${esc(t("member.sh_hd_not_found"))}</div></div>`}</div>`;
  }
  const now = D.generated || Date.now() / 1000;
  const c = hostCaps(h), isEph = c.source === "ephemeral", isLoc = c.home?.[0] === "local";
  const selfView = LIVE && ME && !ME.admin, isAdm = !LIVE || !!ME?.admin;
  const info = h.status?.info || {}, run = jobsOf(h), wait = h.status?.waiting || [];
  if (isLoc) standaloneMetaNeed();
  if (canHostMaint(h)) hostMaintNeed(h.id);
  const meta = isLoc ? standaloneMetaOf(h.id) : null;
  const srv = !isEph && !isLoc ? srvForHost(h) : null;
  const canSrv = !!(srv && (!selfView || !h.pool_id));

  // 1. 概况固定 5 项：状态 / 标签 / 到期 / 盘 / 归属与共享
  const st = hostState(h, now), opL = hostOpLabel(h);
  const stExtra = [
    st.detail && st.detail !== st.label && !(h.worker_up && /^(?:运行|Running)\s+\d+/i.test(st.detail)) ? esc(st.detail) : "",
    h.worker_up ? esc(t(isEph ? "member.sh_hd_run_n" : "member.sh_hd_run_wait_n", {run: run.length, wait: wait.length})) : "",
    !isEph && h.error && opL ? esc(t("member.sh_hd_op_unreach")) : h.platform_fault ? platformFaultText(h) : !isEph && h.error ? `<span style="color:var(--bad)">${esc(h.error)}</span>` : "",
  ].filter(Boolean).join(" · ");
  const tagsHtml = hostTags(h, {now});
  const ex = expiryOf(h, now);
  const srBadge = !isEph ? skipRecoverBadge(srv || h) : "";
  const expiryVal = ex
    ? `${expiryHtml(h, now)} <span class="sm mut">${ts(ex.t)} ${esc(ex.kindLabel)}</span>${!isEph && renewChip(h) ? " " + renewChip(h) : ""}${srBadge ? " " + srBadge : ""}`
    : `<span class="mut">${esc(t("member.sh_hd_permanent"))}</span>${srBadge ? " " + srBadge : ""}`;
  const dl = diskLine(h, {shared: (isEph || isLoc) ? null : sharedParts()});
  const diskVal = dl ? dl.html : `<span class="mut">—</span>`;

  // 归属与共享统一生成
  let ownerVal = "";
  if (c.pool || h.pool_id) {
    const pid = h.pool_id || c.pool;
    ownerVal = `${esc(t("member.sh_hd_owner_pool"))} <a href="#/pool/public/${encodeURIComponent(pid)}">${esc(h.pool_label || pid)}</a> <span class="sm mut">${esc(t(h.pool_exclusive ? "member.sh_hd_pool_excl" : "member.sh_hd_pool_open"))}</span>`;
  } else if (c.tenancy === "borrowed" || h.borrow) {
    const srvLink = !h.borrow?.swap && LIVE && srv ? ` · <a href="${esc(DH.srv(srv.id))}" data-drw="${esc(DH.srv(srv.id))}">${esc(t("member.sh_hd_borrow_detail"))}</a>` : "";
    ownerVal = `${esc(h.borrow ? borrowText(h.borrow, now, (h.status?.info?.gpus || []).length || 1) : t("member.sh_hd_borrowed_host"))}${srvLink}`;
  } else if (isEph) {
    const projHtml = h.project ? (visibleProject(h.project) ? `<a href="#/p/${encodeURIComponent(h.project)}">${esc(h.project)}</a>` : esc(h.project)) : esc(t("member.sh_personal"));
    ownerVal = `${projHtml} <span class="sm mut">· ${esc(t("member.sh_hd_eph_owner_note"))}</span>`;
  } else if (c.source === "member") {
    ownerVal = `${esc(t("member.sh_hd_member_srv"))} <span class="sm mut">· ${esc(t("member.sh_hd_member_srv_note"))}</span>`;
  } else if (c.tenancy === "personal" || c.tenancy === "owner_shared") {
    const own = isOwnStandalone(h);
    const rawUsers = Array.isArray(meta?.users) ? meta.users : null;
    const sharedList = rawUsers ? extSharedFromHost({users: rawUsers, owner: h.owner}) : null;
    if (own || (isAdm && !isOtherPersonalStandalone(h))) {
      ownerVal = `${esc(t("member.sh_hd_owner_lbl"))} <b>${esc(h.owner || t("member.sh_owner_self"))}</b>${sharedList ? (sharedList.length ? ` <span class="sm mut">· ${esc(t("member.sh_hd_shared_to", {list: sharedList.join(t("member.sh_sep_comma"))}))}</span>` : ` <span class="sm mut">· ${esc(t("member.sh_hd_not_shared"))}</span>`) : ""}`;
    } else {
      ownerVal = `${esc(t("member.sh_hd_owner_lbl"))} <b>${esc(h.owner || t("member.sh_hd_owner_lbl"))}</b> <span class="sm mut">· ${esc(t("member.sh_hd_other_owner_note"))}</span>`;
    }
  } else {
    ownerVal = isLoc ? hostSharingSummary(h, meta) || esc(t("member.sh_hd_lab_pub")) : esc(t("member.sh_hd_lab_cluster"));
  }

  const kv = [
    [esc(t("member.sh_hd_k_state")), `${hostStateBadge(h, now)}${!isEph && hostMaintBadge(h, now, {compact: true}) ? ` ${hostMaintBadge(h, now, {compact: true})}` : ""}${stExtra ? ` <span class="sm mut">· ${stExtra}</span>` : ""}`],
    [esc(t("member.sh_hd_k_tags")), tagsHtml || `<span class="mut">${esc(t("member.sh_hd_shared_perm"))}</span>`],
    [esc(t("member.sh_hd_k_expiry")), expiryVal],
    [esc(t("member.sh_hd_k_disk")), diskVal],
    [esc(t("member.sh_hd_k_owner")), ownerVal],
  ];

  // 2. 底层细节统一折进「细节」折叠（接入方式、平台、机主、防卡顿上限、实例号与速率余额）
  const detailKv = [];
  const linkLabel = c.link === "agent" ? esc(t("member.sh_link_agent"))
    : c.link === "push" ? esc(t("member.sh_link_push"))
    : `${esc(t("member.sh_link_ssh"))}${meta?.ssh ? ` · <code>${esc(meta.ssh)}${meta.port && meta.port !== 22 ? ":" + esc(meta.port) : ""}</code>` : ""}`;
  detailKv.push([esc(t("member.sh_hd_k_link")), linkLabel]);
  const platLabel = t(c.platform_ops === "scm" ? "member.sh_plat_scm" : c.platform_ops === "remind" ? "member.sh_plat_remind" : isEph ? "member.sh_plat_eph" : "member.sh_plat_own");
  detailKv.push([esc(t("member.sh_hd_k_plat")), esc(platLabel)]);
  if (h.owner) detailKv.push([esc(t("member.sh_hd_owner_lbl")), esc(h.owner)]);
  if (isLoc) {
    detailKv.push([esc(t("member.sh_hd_k_quota")), standaloneQuotaTags(h, meta).map(x => `<span class="chip">${esc(x)}</span>`).join(" ")]);
    if (h.work_disk?.root || h.data_root) detailKv.push([esc(t("member.sh_hd_k_workdir")), `<code>${esc(h.work_disk?.root || h.data_root)}</code>`]);
  }
  if (isEph) {
    detailKv.push([esc(t("member.sh_hd_k_spec")), esc(ephemeralSpec(h))]);
    if (h.instance_id) detailKv.push([esc(t("member.sh_hd_k_inst")), `<code>${esc(h.instance_id)}</code>`]);
    const up = ephemeralUptime(h, now), rt = ephemeralRateHtml(h, "");
    const M = ACC.me || ME || (D.my_colab ? {colab: D.my_colab} : null);
    const balTxt = M?.colab?.balance != null ? t("member.sh_eph_bal_prefix") + `<b>${M.colab.balance} CU</b>` : "";
    detailKv.push([esc(t("member.sh_hd_k_up_link")), `<span ${tip(up.tip)}>${up.html}</span>${h.status?.t ? ` · ${esc(t("member.sh_last_contact", {ts: tsNear(h.status.t)}))}` : ""}`]);
    if (rt || balTxt) detailKv.push([esc(t("member.sh_hd_k_cost_bal")), [rt, balTxt].filter(Boolean).join(" · ")]);
  } else if (info.started) {
    detailKv.push([esc(t("member.sh_hd_k_uptime")), `${esc(t("member.sh_uptime_for", {dur: dur(now - info.started)}))} <span class="sm mut">${esc(t("member.sh_started_at_paren", {ts: ts(info.started)}))}</span>`]);
  }
  const detailFold = `<details class="dfold host-details" style="margin-top:8px"><summary class="sm mut">${esc(t("member.sh_hd_details_sum"))}</summary><div style="margin-top:6px">${kvHtml(detailKv)}</div></details>`;

  // 3. 统一操作栏与回执（#1109 收敛为单排 ≤3 个一级位，低频/危险操作收进 popMenu「更多 ▾」）
  const acts = [];
  let feedback = "";
  const fullPageHref = `#/host/${encodeURIComponent(h.id)}`;
  const fullPageLbl = t("member.sh_hd_open_page");
  const fullPageItem = {label: fullPageLbl, ico: "server", href: fullPageHref};
  if (isEph) {
    const sp = ephStopPop(h, "host-drw");
    if (sp) acts.push(sp);
    acts.push(`<a class="btn mini-btn" href="${fullPageHref}">${esc(fullPageLbl)}</a>`);
    if (EPH_STOP_MSG?.host === h.id && EPH_STOP_MSG?.where === "host-drw") feedback += `<div class="rn-state">${esc(EPH_STOP_MSG.m)}</div>`;
    if (EPH_STOP_ERR?.host === h.id && EPH_STOP_ERR?.where === "host-drw") feedback += `<div class="rn-err">${esc(EPH_STOP_ERR.m)}</div>`;
  } else {
    const lent = h.borrow && !h.borrow.swap && LIVE && srv;
    const scm = c.platform_ops === "scm" && h.platform;
    const {items: demItems, subPop: demSubPop} = fleetDemoteMenuItems(h.id, "host");
    const subPops = demSubPop ? [demSubPop] : [];
    const wkStartItem = workerStartMenuItem(h);

    if (scm) {
      const rb = renewBtns(h);
      if (rb) acts.push(rb);
      const exItems = skipExemptionItems(srv || h);
      const menuItems = [
        ...(exItems.length ? [{group: t("member.sh_grp_exempt")}, ...exItems] : []),
        {group: t("member.sh_grp_mgmt")},
        wkStartItem,
        canSrv ? {label: t("member.sh_act_plat_ops"), ico: "server", drw: DH.srv(srv.id)} : null,
        fullPageItem,
        ...(demItems.length ? [{sep: true}, ...demItems] : []),
      ];
      const m = popMenu("host-more", h.id, {label: t("common.nav_more"), cls: "mini-btn"}, menuItems, {subPops});
      if (m) acts.push(m);
    } else if (lent) {
      if (canOps()) {
        const ba = borrowActions(lent);
        if (ba) {
          const retBtn = ba.retBtn("mini-btn");
          if (retBtn) acts.push(retBtn);
        }
        const canRen = lent.state !== "down" && !needsKa(lent);
        if (canRen) { const gr = goRenew(lent); if (gr) acts.push(gr); }
        const borMenu = [
          ba?.editItem || null,
          wkStartItem,
          canSrv ? {label: t("member.sh_act_borrow_plat"), ico: "server", drw: DH.srv(srv.id)} : null,
          fullPageItem,
          ...(ba?.nowItem ? [{sep: true}, ba.nowItem] : []),
        ];
        acts.push(popMenu("host-more", h.id, {label: t("common.nav_more"), cls: "mini-btn"}, borMenu, {subPops: ba?.subPops || []}));
      } else {
        acts.push(opsNote());
        if (canStartWorker(h)) acts.push(workerStartBtn(h));
        if (canSrv) acts.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.srv(srv.id))}">${icon("server")}${esc(t("member.sh_act_borrow_plat"))}</button>`);
        acts.push(`<a class="btn mini-btn" href="${fullPageHref}">${esc(fullPageLbl)}</a>`);
      }
    } else if (isLoc) {
      if (canEditExt(h)) {
        if (isOwnStandalone(h)) acts.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.extShare(h.id))}">${icon("users")}${esc(t("member.sh_act_share_to"))}</button>`);
        acts.push(`<button type="button" class="btn mini-btn" data-drw="${esc(DH.ext(h.id))}">${icon("gear")}${esc(t("member.sh_act_edit_cfg"))}</button>`);
      }
      const wkItems = standaloneWkMenuItems(h);
      const swSub = standaloneWkSubPop(h);
      if (wkItems.length) {
        acts.push(popMenu("host-more", h.id, {label: t("common.nav_more"), cls: "mini-btn"}, [fullPageItem, ...wkItems], {subPops: [swSub]}));
      } else {
        acts.push(`<a class="btn mini-btn" href="${fullPageHref}">${esc(fullPageLbl)}</a>`);
      }
    } else {
      const wb = workerStartBtn(h);
      if (wb) acts.push(wb);
      if (canSrv || demItems.length) {
        acts.push(popMenu("host-more", h.id, {label: t("common.nav_more"), cls: "mini-btn"}, [
          canSrv ? {label: t("member.sh_act_plat_ops"), ico: "server", drw: DH.srv(srv.id)} : null,
          fullPageItem,
          ...(demItems.length ? [{sep: true}, ...demItems] : []),
        ], {subPops}));
      } else {
        acts.push(`<a class="btn mini-btn" href="${fullPageHref}">${esc(fullPageLbl)}</a>`);
      }
    }
    feedback += fleetDemoteHint(h.id) + fleetDemoteFeedback(h.id, "host");
    feedback += isLoc ? standaloneFeedback(h) : ((WSTART_MSG?.host === h.id ? `<div class="rn-state">${esc(WSTART_MSG.m)}</div>` : "")
      + (WSTART_ERR?.host === h.id ? `<div class="rn-err">${esc(WSTART_ERR.m)}</div>` : ""));
    if (RERR[h.id]) feedback += `<div class="rn-err">${esc(RERR[h.id])}</div>`;
    else if (scm || h.borrow) feedback += fErr();
  }

  const canQ = !isEph && hostSupports(h, "queue").ok;
  const alHtml = alertBox(alertsOf(h), ST.get("agal", false));
  const rnHtml = !isEph && hostSupports(h, "platform_renew").ok ? renewCard(h) : "";
  const hmHtml = hostMaintSec(h, now);
  const adHtml = h.status && canQ ? adoptCard(h) : "";
  const av = `<span class="fav">${icon(c.link === "push" ? "cloud" : "server")}<span class="cdot" style="background:${hostDot(h)}"></span></span>`;
  return dHead(av, esc(h.label || h.id), esc(h.id), dNav(hostOrder(), h.id), ` ${hostStateBadge(h, now)}`)
    + `<div class="db">
      ${alHtml}${rnHtml}${hmHtml}${adHtml}
      ${dSec(esc(t("member.sh_sec_summary")), kvHtml(kv) + detailFold + `<div class="rn">${acts.join("")}</div>` + feedback)}
      ${canSrv ? srvNowSec(srv) : hostNowSec(h)}
      ${hostWorkSec(h, {srv: canSrv ? srv : null})}
      ${recCard("host-drw", hostRecTabs(h))}
      ${hostCapsSec(h)}
    </div>`;
}
// 统一顶部指标摘要条（#775）：收敛平台服务器、全部主机、独立主机与 Colab 顶部指标到同一视觉规格（宽屏紧凑条、375px 窄屏 2 列卡片网格）
function summaryStrip(items, opts = {}) {
  const rows = (items || []).filter(Boolean).map(x =>
    `<span class="fs${x.bad ? " bad" : x.warn ? " warn" : ""}"${x.tip ? " " + tip(x.tip) : ""}><span class="mut">${x.k}</span><b style="${x.bad ? "color:var(--bad)" : x.warn ? "color:var(--warn)" : ""}">${x.v}</b></span>`
  );
  if (!rows.length) return "";
  return `<div class="fsum usum${opts.cls ? " " + opts.cls : ""}">${rows.join("")}</div>`;
}
// 统一空态组件（#775）：4 个主机选项卡共用一致的标题、说明与主操作按钮层级
function hostsEmptyState(title, desc = "", acts = []) {
  const btns = (acts || []).filter(Boolean);
  return `<div class="hosts-empty"><div class="he-t">${title}</div>${desc ? `<p class="sm mut he-d">${desc}</p>` : ""}${btns.length ? `<div class="row wrap he-acts">${btns.join("")}</div>` : ""}</div>`;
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
    ["all", "全部", `<span class="ct">${allN}</span>`],
  ];
  if (hasScmTab()) {
    const scmN = F && !F.error ? F.servers.length + F.mine.length : (F?.error ? "!" : "");
    tabs.push(["scm", "平台服务器", scmN !== "" ? `<span class="ct${flWarn ? " bad" : ""}">${scmN}</span>` : ""]);
  }
  tabs.push(["custom", "独立主机", `<span class="ct">${customN}</span>`]);
  return resourceTabs("主机类型", "#/hosts", tab, tabs);
}
function resourceTabs(label, base, tab, tabs) {
  return `<nav class="ftabs" aria-label="${label}">${tabs.map(([k, n, c]) =>
    `<a class="ftab${k === tab ? " on" : ""}" href="${base}${k === "all" ? "" : "/" + k}"${k === tab ? ' aria-current="page"' : ""}>${n}${c}</a>`
  ).join("")}</nav>`;
}
// 「主机 → 全部」（#/hosts，#775/#780）：统一列出当前用户可见的全部已接入主机，点卡片就地展开统一主机详情抽屉
function hostsAllTab() {
  const now = D.generated || Date.now() / 1000;
  const mainHosts = D.hosts || [], endedEphs = D.ephemeral_ended || [];
  const upN = mainHosts.filter(h => h.worker_up).length;
  const hsInfo = mainHosts.filter(h => h.status?.info);
  const gu = hsInfo.flatMap(h => (h.status.info.gpus || []).map(g => ({...g, h})));
  const gUsed = gu.reduce((a, g) => a + g.used, 0), gTot = gu.reduce((a, g) => a + g.total, 0);
  const runN = mainHosts.reduce((a, h) => a + jobsOf(h).length, 0);
  const waitN = mainHosts.reduce((a, h) => a + (h.status?.waiting || []).length, 0);
  const customN = standaloneHosts().length;
  const colabN = mainHosts.filter(isEphemeralHost).length;
  const sharedN = mainHosts.length - customN - colabN;
  const selfView = !!(LIVE && ME && !ME.admin);
  const lease = mainHosts.filter(h => h.lease_end).sort((a, b) => a.lease_end - b.lease_end)[0];
  const typeParts = [sharedN ? `共享盘机 ${sharedN}` : "", customN ? `独立 ${customN}` : "", colabN ? `Colab ${colabN}` : ""].filter(Boolean).join(" · ") || "—";
  const al = allAlerts(), fal = selfView ? (D.fleet?.scope === "self" ? fleetAlerts(false, false) : []) : fleetAlerts(false, false);
  let s = summaryStrip([
    {k: "在用主机", v: `${upN} / ${mainHosts.length} 台在线`, tip: `按形态：${typeParts}`, warn: mainHosts.length > 0 && upN < mainHosts.length},
    {k: "GPU 显存", v: gTot ? `${mb2g(gUsed)} / ${mb2g(gTot)} GiB` : "—", tip: gu.length ? `共 ${gu.length} 张卡` : "暂无 GPU 采样"},
    {k: "运行 / 等待", v: `${runN} / ${waitN}`, tip: "当前全部可见主机上的运行中与等待中任务数"},
    lease ? {k: "最早到期", v: `${leaseHtml(lease.lease_end)} · ${esc(hostShort(lease))}`, tip: `${lease.label || lease.id} ${ts(lease.lease_end)} 到期`, bad: !!leaseAlertForHost(lease)}
      : {k: "最早到期", v: "—", tip: "当前主机均无固定租期"},
  ]);
  if (al.length || fal.length) {
    const flLbl = hasScmTab() ? `<a href="#/hosts/scm">平台服务器</a>` : "平台服务器";
    const flRows = fal.map(a => `<div>⚠ ${flLbl}：${esc(a)}</div>`);
    s += `<div class="alerts">${al.map(a => `<div>⚠ ${esc(a)}</div>`).join("")}${flRows.join("")}</div>`;
  }
  if (mainHosts.length) s += personalHostHintBanner("hosts");
  const sharedDk = sharedParts(), curDrw = route().drw;
  const hGroups = groupHostsByPool(mainHosts), hasPoolGrp = hGroups.some(g => g.pool), tblFold = poolFold("hosts");
  const hostWallHtml = !mainHosts.length ? "" : !hasPoolGrp
    ? `<div class="hwall">${mainHosts.map(h => hostCard(h, {mode: "hosts", where: "hosts", shared: sharedDk, curDrw})).join("")}</div>`
    : hGroups.map(pg => {
      const fk = pg.pool ? pg.id : "__other__", folded = !!tblFold[fk];
      const up = pg.hosts.filter(h => h.worker_up).length;
      const gpus = pg.hosts.reduce((a, h) => a + (h.status?.info?.gpus?.length || 0), 0);
      const runs = pg.hosts.reduce((a, h) => a + jobsOf(h).length, 0);
      return `<div class="hpool" data-mk="hp:${esc(fk)}"><div class="hpool-gh${folded ? " fold" : ""}" data-fscope="hosts" data-pfold="tbl:${esc(fk)}" role="button" tabindex="0" aria-expanded="${!folded}">`
        + `<span class="pgh-in">${icon("chev")}<b>${esc(pg.label)}</b>`
        + `<span class="sm mut">在线 ${up}/${pg.hosts.length} 台 · ${gpus} 卡${runs ? ` · 运行 ${runs}` : ""}</span>`
        + `${folded ? `<span class="sm mut">（已折叠）</span>` : ""}</span></div>`
        + (folded ? "" : `<div class="hwall">${pg.hosts.map(h => hostCard(h, {mode: "hosts", where: "hosts", shared: sharedDk, curDrw})).join("")}</div>`) + `</div>`;
    }).join("");
  const ephRelN = endedEphs.filter(e => e?.releasing).length;
  const ephEndOpen = endedEphs.some(e => e?.releasing || ephEndedLost(e)) || !!(ST.get("cardOpen", {}).ephEnd || (POP?.k === "eph-clean" && String(POP?.id || "").endsWith(":hosts")));
  const endedFold = endedEphs.length ? `<div style="border-top:1px solid var(--line);padding:8px 14px"><details class="dfold" data-fold="ephEnd"${ephEndOpen ? " open" : ""}>
    <summary class="row wrap" style="gap:8px;align-items:center"><span class="sm mut">${ephRelN === endedEphs.length ? "释卡待确认的临时实例" : "刚结束的临时实例"}（${endedEphs.length} 个${ephRelN && ephRelN < endedEphs.length ? `，含 ${ephRelN} 个释卡待确认` : ""}）</span><span class="sm mut">${ephRelN ? "释卡待确认需先核实已停止" : "关掉的开不回来，不算主机"}</span></summary>
    <div style="margin-top:8px">${ephEndedSec(endedEphs, "hosts", false)}</div></details></div>` : "";
  const fleetN = (D.fleet?.servers || []).length;
  const emptyActs = [
    selfView && fleetN ? `<a class="btn mini-btn" href="#/hosts/scm">前往平台服务器</a>` : "",
    canAddHost() ? `<button type="button" class="btn pri mini-btn" data-drw="#/ext/new">+ 接入主机</button>` : "",
  ];
  const hdRight = homeSessionPill();
  s += `<div class="card"><div class="chd wrap"><b>全部主机</b>${helpTip("home_hosts")}${hdRight ? `<span class="sp"></span>${hdRight}` : ""}</div>`
    + (hostWallHtml || hostsEmptyState(
      endedEphs.length ? "当前没有在线主机" : "当前没有在用的主机",
      endedEphs.length ? "下方保留刚结束的临时实例记录。" : (selfView ? "可接入个人电脑/外部服务器，或联系管理员分配主机、加入共有算力池。" : "可点右上角「+ 接入主机」添加独立机，或在主机清单配置实验室服务器。"),
      emptyActs
    )) + `${endedFold}</div>`;
  return s;
}
// 「主机 → 独立主机」（#/hosts/custom，#775）：集中展示独立 SSH 与个人电脑出站 Agent 主机
function hostsCustomTab() {
  standaloneMetaNeed();
  const list = standaloneHosts(), curDrw = route().drw;
  const upN = list.filter(h => h.worker_up).length;
  const agentN = list.filter(isAgentHost).length, sshN = list.length - agentN;
  const personalN = list.filter(h => { const t = hostCaps(h).tenancy; return t === "personal" || t === "owner_shared"; }).length;
  const publicN = list.length - personalN;
  const runN = list.reduce((a, h) => a + jobsOf(h).length, 0);
  const waitN = list.reduce((a, h) => a + (h.status?.waiting || []).length, 0);
  const wdStates = list.map(h => workDiskAlertState(h)).filter(Boolean);
  const diskBadN = wdStates.filter(x => x.level === "bad").length;
  const diskWarnN = wdStates.filter(x => x.level === "warn").length;
  const diskItem = diskBadN
    ? {k: "本地工作盘", v: diskWarnN ? `${diskBadN} 台告警 · ${diskWarnN} 台预警` : `${diskBadN} 台空间告警`, bad: true}
    : diskWarnN
    ? {k: "本地工作盘", v: `${diskWarnN} 台接近软配额`, warn: true}
    : {k: "本地工作盘", v: "正常"};
  const customAl = list.flatMap(h => forUser(alertsOf(h)));
  let s = list.length ? summaryStrip([
    {k: "独立主机", v: `${upN} / ${list.length} 台在线`, warn: upN < list.length},
    {k: "接入 / 归属", v: `客户端直连 ${agentN} · SSH ${sshN}`, tip: `个人机 ${personalN} · 公共机 ${publicN}（个人电脑推荐客户端直连）`},
    {k: "运行 / 等待", v: `${runN} / ${waitN}`},
    diskItem,
  ]) : "";
  if (customAl.length) s += `<div class="alerts">${customAl.map(a => `<div>⚠ ${esc(a)}</div>`).join("")}</div>`;
  if (STANDALONE_META.err) s += `<div class="rn-err" style="margin-bottom:10px">读取独立主机配置失败：${esc(STANDALONE_META.err)}</div>`;
  if (list.length) s += personalHostHintBanner("custom");
  const wall = list.length
    ? `<div class="hwall custom-wall">${list.map(h => hostCard(h, {mode: "custom", where: "custom", curDrw, meta: standaloneMetaOf(h.id)})).join("")}</div>`
    : hostsEmptyState(
      "尚未接入独立主机",
      "支持接入个人电脑（推荐客户端直连，无需开放 SSH 端口）与外部固定/短租 GPU 服务器（零私钥 SSH），集中管理在线状态、防卡顿上限与按人共享。",
      canAddHost() ? [`<button type="button" class="btn pri mini-btn" data-drw="#/ext/new">+ 接入主机</button>`] : []
    );
  s += `<div class="card"><div class="chd wrap"><b>独立主机</b>${helpTip("ext_transport")}</div>${wall}</div>`;
  return s;
}
const fleetOtherSummary = all => {
  const cnt = k => all.filter(x => x.state === k).length;
  const stoppedN = all.filter(x => x.platform_stopped).length;
  const downOnlyN = all.filter(x => x.state === "down" && !x.platform_stopped).length;
  return [...["keepalive", "unknown", "idle"].filter(k => cnt(k)).map(k => `${FSN[k]} ${cnt(k)}`),
    downOnlyN ? `掉线 ${downOnlyN}` : "", stoppedN ? `平台已停 ${stoppedN}` : ""].filter(Boolean).join("，");
};
// 「主机 → 平台服务器」（#/hosts/scm，#775）：承接原 SCM 平台服务器资源池卡片墙、配额、批量续租、平台核对、自动运维与组内借用
function hostsScmTab() {
  const F = D.fleet, r = route();
  if (LIVE && ME && !ME.admin) {
    if (!F || F.error || !(F.servers.length + F.mine.length)) {
      return `<div class="card">${hostsEmptyState("你名下当前没有持有的平台服务器", "可在「全部」查看已授权主机，或直接接入个人电脑与外部服务器。", [
        canAddHost() ? `<button type="button" class="btn pri mini-btn" data-drw="#/ext/new">+ 接入主机</button>` : "",
        `<a class="btn mini-btn" href="#/hosts">查看全部主机</a>`,
        D.disk?.df ? `<a class="btn mini-btn" href="#/disk">查看共享盘</a>` : "",
      ])}</div>`;
    }
    const all = [...F.servers, ...F.mine], al = fleetAlerts(true, false), cnt = k => all.filter(x => x.state === k).length;
    const due = fleetDue(), dueIds = new Set(due.map(x => x.id));
    const lease = all.filter(x => x.lease_end && !dueIds.has(x.id)).sort((a, b) => a.lease_end - b.lease_end)[0];
    const other = fleetOtherSummary(all);
    const pools = fPools();
    let s = summaryStrip([
      {k: "平台服务器", v: `${cnt("job")} / ${all.length} 台在跑`, tip: other || "其余没有异常"},
      {k: due.length ? "下一个到期" : "最早到期", v: lease ? `${leaseHtml(lease.lease_end)} · ${esc(lease.id)}` : "—", tip: lease ? `${lease.id} ${ts(lease.lease_end)} 到期` : due.length ? "其余都没有租期" : "还没探到容器启动时间"},
    ]) + fleetAlertBox(al, false) + platformFaultNotes(all);
    s += `<div class="card"><div class="chd wrap"><b>平台服务器</b>${helpTip("scm_ops")}</div>
      ${pools.map(poolGroup).join("") || hostsEmptyState("你名下当前没有持有的服务器")} ${fLegend()}</div>`;
    if (F.unknown?.length) s += `<div class="card"><div class="chd"><b>未识别的 GPU 进程</b><span class="sm mut">显卡上有这些进程，但在这台的容器里找不到</span></div><div class="scroll"><table>
      <tr><th>服务器</th><th>负载</th><th class="r">显存</th><th>目录</th></tr>${F.unknown.map(w => `<tr class="link" tabindex="0" data-drw="${esc(DH.srv(w.id))}"><td class="nw"><b>${esc(w.holder)}</b> <span class="mut sm">${esc(w.id)}</span></td>
        <td class="sm" ${tip((w.chain || []).join("\n"))}>${esc(w.label)}${(w.names || []).length ? nameSum(w.names) : ""}</td><td class="r">${mb2g(w.mb)} GiB</td><td class="sm"><code>${esc(w.cwd || "—")}</code></td></tr>`).join("")}</table></div></div>`;
    return s;
  }
  if (!F) {
    return `<div class="card">${hostsEmptyState("尚未配置 SCM 平台服务器管理", "请管理员完成组内服务器配置后再查看，或切回「全部」管理现有主机。", [
      `<a class="btn mini-btn" href="#/hosts">查看全部主机</a>`,
    ])}</div>`;
  }
  if (F.error) {
    return fleetAlertBox(fleetAlerts(true, false)) + `<div class="card">${hostsEmptyState("这一轮平台服务器的数据没读出来", "具体原因见上方提醒条，下一轮采集通常会自动恢复。")}</div>`;
  }
  const q = F.quota || {}, all = [...F.servers, ...F.mine], al = fleetAlerts(true, false);
  const cnt = k => all.filter(x => x.state === k).length;
  const sh = F.servers.filter(x => x.sample?.share && x.state !== "down"), free = F.servers.filter(x => x.idle_h >= FREE_H);
  const due = fleetDue(), dueIds = new Set(due.map(x => x.id));       // 24 小时内到期的已在提醒条里，指标卡给下一个
  const lease = all.filter(x => x.lease_end && !dueIds.has(x.id)).sort((a, b) => a.lease_end - b.lease_end)[0];
  const other = fleetOtherSummary(all);
  const privQ = poolQuota(true), pubQ = poolQuota(false);
  const pubFull = pubQ.full;
  const o = fops(), P = fPanel(), pools = fPools(), act = o.op?.active ? "disabled" : "";
  const privSrv = privQ.servers ?? q.private, pubSrv = pubQ.servers ?? q.public;
  const privStopNote = privQ.stopped ? `（不含已停 ${privQ.stopped} 台）` : "";
  const pubStopNote = pubQ.stopped ? `（不含已停 ${pubQ.stopped} 台）` : "";
  let s = summaryStrip([
    {k: "专用池", v: `${privQ.n} / ${privQ.max ?? "—"} 卡${privSrv != null && privSrv !== privQ.n ? `（${privSrv} 台）` : ""}${privQ.full && privQ.n <= privQ.max ? " · 已满" : ""}`,
      tip: `${privSrv ?? privQ.n} 台${privStopNote}${(q.private_pools || []).length ? "\n" + q.private_pools.join("\n") : ""}`},
    {k: "公用池", v: `${pubQ.n} / ${pubQ.max ?? "—"} 卡${pubSrv != null && pubSrv !== pubQ.n ? `（${pubSrv} 台）` : ""}${pubFull && pubQ.n <= pubQ.max ? " · 已满" : ""}`,
      tip: pubQ.max == null ? `${pubSrv ?? pubQ.n} 台${pubStopNote} · 没写上限` : pubQ.n > pubQ.max ? `${pubSrv ?? pubQ.n} 台${pubStopNote} · 超过全组上限，可能被强制关机` : pubFull ? `${pubSrv ?? pubQ.n} 台${pubStopNote} · 到全组上限了，再开会被警告` : `${pubSrv ?? pubQ.n} 台${pubStopNote} · 全组还能开 ${pubQ.left} 卡`,
      bad: pubQ.max != null && pubQ.n > pubQ.max},
    {k: "在跑 / 可共享", v: `${cnt("job")}/${all.length} 台 · ${sh.length} 可共享`,
      tip: `${other || "其余没有异常"}\n可共享：${sh.map(x => x.holder).join("、") || "—"}\n闲置（≥${FREE_H}h）：${free.map(x => x.holder).join("、") || "—"}\n可共享阈值：除保活外显存 < ${100 * F.share.vram}%、利用率 < ${F.share.util}%、CPU < ${100 * F.share.cpu}% 配额、内存 < ${100 * F.share.mem}% 上限`},
    {k: due.length ? "下一个到期" : "最早到期", v: lease ? `${leaseHtml(lease.lease_end)} · ${esc(lease.holder)}` : "—", tip: lease ? `${lease.holder} ${ts(lease.lease_end)} 到期${due.length ? `\n${due.map(x => x.holder).join("、")} 一天内到期，见提醒条` : ""}` : due.length ? "其余都没有租期" : "还没探到容器启动时间"},
  ]) + fleetAlertBox(al) + platformFaultNotes(all);
  const ph = P.h && (P.sid && srvById(P.sid) ? DH.srv(P.sid) : !P.sid && P.pool ? DH.new(P.pool) : null);   // 面板在哪个抽屉里；批量续租、核对不在抽屉里，放在页面上
  if (ph && !(r.drw && DH[r.drw.k](r.drw.id) === ph)) s += opStrip(P, ph);
  if (P.h && !ph) s += `<div class="card" id="fpanel">${P.h}</div>`;
  if (FERR && !P.h && !r.drw) s += `<div class="rn-err" style="margin:12px 0 0">${esc(FERR)}</div>`;
  s += `<div class="card"><div class="chd wrap"><b>平台服务器</b>${helpTip("scm_ops")}${syncLine()}<span class="sp"></span>
    ${canOps() ? `<button class="btn" data-drw="${DH.renew()}" ${act} ${tip("选几台一起续租：只登录一次，逐台停旧作业、提交新作业、等运行，再 ssh 上去开保活")}>${icon("hourglass")}续租</button>` : opsNote()}
    ${grabOpsLink()}
    ${scmMoreMenu()}</div>
    ${pools.map(poolGroup).join("") || hostsEmptyState("当前还没有登记的平台服务器")} ${fLegend()}</div>`;
  s += unlistedCard();
  if (F.unknown.length) s += `<div class="card"><div class="chd"><b>未识别的 GPU 进程</b><span class="sm mut">显卡上有这些进程，但在这台的容器里找不到（多半是同一宿主机上别的容器在用这张卡）</span></div><div class="scroll"><table>
    <tr><th>服务器</th><th>负载</th><th class="r">显存</th><th>目录</th></tr>${F.unknown.map(w => `<tr class="link" tabindex="0" data-drw="${esc(DH.srv(w.id))}"><td class="nw"><b>${esc(w.holder)}</b> <span class="mut sm">${esc(w.id)}</span></td>
      <td class="sm" ${tip((w.chain || []).join("\n"))}>${esc(w.label)}${(w.names || []).length ? nameSum(w.names) : ""}</td><td class="r">${mb2g(w.mb)} GiB</td><td class="sm"><code>${esc(w.cwd || "—")}</code></td></tr>`).join("")}</table></div></div>`;
  return s;
}
// 统一「主机」顶层页入口（#/hosts[/scm|custom]，#775、#1173）
function hostsPage() {
  const tab = route().tab || "all";
  if (tab === "scm") return hostsScmTab();
  if (tab === "custom") return hostsCustomTab();
  return hostsAllTab();
}
// 独立顶层「共享盘」页（#/disk、#/disk/drive[/<pool_id>]，管理员与普通用户入口完全一致，#775/#1374）
function diskPage(r = route()) {
  const m = diskTabsModel(r);
  if (m.activeTab === "drive") return driveTab(r?.id || "");
  return diskTab();
}
// 独立顶层「人员与账号」页（#/people，仅管理员，#775）
function peoplePage() {
  if (LIVE && ME && !ME.admin) return '<div class="card empty">组内人员与账号管理只有管理员看得到。</div>';
  const F = D.fleet;
  if (!F) return '<div class="card empty">还没有配置组内服务器。可以管理已登记人员的账号；如需新增人员，请管理员在看板主机登记。</div>' + peopleTab();
  if (F.error) return fleetAlertBox(fleetAlerts(true, false)) + peopleTab();
  const r = route(), P = fPanel();
  const ph = P.h && (P.sid && srvById(P.sid) ? DH.srv(P.sid) : !P.sid && P.pool ? DH.new(P.pool) : null);
  let s = fleetAlertBox(fleetAlerts(true, false), true, true);
  if (ph && !(r.drw && DH[r.drw.k](r.drw.id) === ph)) s += opStrip(P, ph);
  if (P.h && !ph) s += `<div class="card" id="fpanel">${P.h}</div>`;
  if (FERR && !P.h && !r.drw) s += `<div class="rn-err" style="margin:12px 0 0">${esc(FERR)}</div>`;
  return s + peopleTab();
}
// 操作面板在某个抽屉里而那个抽屉没开着：页面顶上缩成一条，点「查看」打开它
function opStrip(P, h) {
  const op = fops().op, x = P.sid ? srvById(P.sid) : null, st = op?.steps || [];
  const what = st.length ? `${opName(op.kind)}${op.active ? `进行中：第 ${Math.min(st.length, st.filter(v => v.state === "ok").length + 1)} / ${st.length} 步` : op.error ? "停下了" : "完成"}`
    : FWIZ ? `${FWIZ.kind === "swap" ? "换人" : FWIZ.kind === "move" ? "换节点" : "开机"}向导开着` : "续租确认开着";
  return `<div class="fstrip${op?.error ? " bad" : ""}"><span>${esc(what)}${x ? `<span class="mut"> · ${esc(fName(x))}</span>` : P.pool ? `<span class="mut"> · ${esc(P.pool)}</span>` : ""}</span><a href="${esc(h)}" data-drw="${esc(h)}">查看</a></div>`;
}
async function loadSer(id) {
  SER[id] = {...(SER[id] || {}), busy: true};
  try {
    const r = await api(`fleet/${encodeURIComponent(id)}.json`, {cache: "no-store"}, {retry: true});
    if (!r.ok) throw new Error("HTTP " + r.status);
    SER[id] = {rows: (await r.json()).series, at: Date.now()};
  } catch (e) { SER[id] = {rows: SER[id]?.rows || [], at: Date.now(), err: e.message || String(e)}; }
  render(false);
}
async function probeNow(id) {
  PROBING = id; delete PERR[id]; render(false);
  try {
    const {ok, status, body: j} = await postJSON(`fleet/probe/${encodeURIComponent(id)}`, {}, {retry: true, json: true});
    if (!ok) throw new Error(j.error || "HTTP " + status);
    D.fleet = j; FKEEP = {t: Date.now() / 1000, fleet: j}; delete SER[id];
  } catch (e) {
    PERR[id] = "探测失败：" + (e.message || e);
    if (e.responseLost) poll();
  }
  PROBING = null; render(false);
}

/* ---------- 详情抽屉：桌面从右侧滑出、窄屏从底部升起，背后的卡片墙不动。地址写在 hash 里
   （#/hosts/scm/srv/<id>、#/people/<名字>、#/hosts/scm/new/<池>、#/hosts/scm/auto、#/hosts/scm/renew，不记历史），Esc、点空白处、右上角 × 都能关 ---------- */
const DH = {srv: id => "#/hosts/scm/srv/" + encodeURIComponent(id), person: n => "#/people/" + encodeURIComponent(n), new: p => "#/hosts/scm/new/" + encodeURIComponent(p), auto: () => "#/hosts/scm/auto",
  grab: (sub = "") => "#/hosts/scm/grab" + (sub ? "/" + encodeURIComponent(sub) : ""),
  renew: (id = "") => "#/hosts/scm/renew" + (id ? "/" + encodeURIComponent(id) : ""),
            proj: id => `#/p/${encodeURIComponent(id)}/manage`, arch: () => "#/archived", newproj: () => "#/project/new", homeCustom: () => "#/home/custom",
            kpi: id => "#/kpi/" + encodeURIComponent(id),
            colabEdit: (id, section = "") => "#/colab/edit/" + encodeURIComponent(id) + (section ? "/" + encodeURIComponent(section) : ""),
            colaboauth: () => "#/colab/drive-oauth",
            colabGrab: id => "#/colab/grab/" + encodeURIComponent(id),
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
  if (d.k === "pool") return d.id ? t("member.sh_db_pool_edit", {id: d.id}) : t("member.sh_db_pool_new");
  if (d.k === "host") return D.hosts.find(x => x.id === d.id)?.label || d.id;
  if (d.k === "srv") return srvById(d.id)?.holder || d.id;
  if (d.k === "auto") return t("member.sh_db_auto");
  if (d.k === "grab") return t("common.auto_grab");
  if (d.k === "renew") return t("member.sh_db_renew");
  if (d.k === "new") return t("member.sh_db_new");
  if (d.k === "colabedit") return t(d.section === "members" ? "member.sh_db_colab_members" : "common.settings");
  if (d.k === "colaboauth") return t("member.sh_db_colab_oauth");
  if (d.k === "colabgrab") return t("common.auto_grab");
  if (d.k === "logtail") return t("member.sh_db_logtail");
  if (d.k === "arch") return t("common.nav_archive");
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
const dNav = (ids, id) => { const hov = !matchMedia("(hover: none)").matches;
  return ids.length > 1 && ids.includes(id) ? `<span class="dnav"><button class="ib" data-dnav="-1" aria-label="${esc(t("member.sh_drw_prev"))}"${hov ? " " + tip(t("member.sh_drw_prev_tip")) : ""}>${icon("chevl")}</button><button class="ib" data-dnav="1" aria-label="${esc(t("member.sh_drw_next"))}"${hov ? " " + tip(t("member.sh_drw_next_tip")) : ""}>${icon("chevr")}</button></span>` : ""; };
const dSec = (title, body, extra = "", id = "") => `<section class="card"${id ? ` id="${id}"` : ""}><div class="chd wrap"><b>${title}</b>${extra}</div>${body}</section>`;
const kvHtml = kv => `<div class="kv">${kv.map(([k, v]) => `<span>${k}</span><span>${v}</span>`).join("")}</div>`;
const fSum = v => v?.n ? [...["job", "keepalive", "idle", "unknown", "down", "lent"].filter(k => v.frac[k] >= 0.01).map(k => `${PSN[k]} ${fpct(v.frac[k])}`), `可共享 ${fpct(v.share)}`,
  v.util_job != null ? `实验时利用率 ${Math.round(v.util_job)}%` : ""].filter(Boolean).join(" · ") + ` <span class="mut">（有数据 ${v.hours} 小时）</span>` : `<span class="mut">还没有数据</span>`;
const fErr = () => FERR ? `<div class="rn-err">${esc(FERR)}</div>` : "";
/* ---------- 借用（borrow.py）：借来的组内服务器、换给自己借来的自用主机 ---------- */
let BMSG = null;   // 借用刚做完的说明 {id, msg}
const borrowOf = x => x?.borrow?.since && !x.borrow.returned ? x.borrow : null;    // 组内服务器上记的借用（还没还的；since、until、returned 都是 epoch 秒）
const hostBorrow = x => D.hosts.find(e => e.id === x.id)?.borrow || {...borrowOf(x), holder: x.holder};   // borrow.check 算好的：截止、要还了、对方在用
// 借卡弹窗里给对方留多少的那句：勾了说好不用（要有约定时间）换成那一句，不再接“按近 7 天推荐、超出的部分不放”
function borrowSay(x, B) {
  const aw = B.away && whenT(B.until);
  const ngpus = (x.sample?.gpus || D.hosts.find(e => e.id === x.id)?.status?.info?.gpus || []).length || 1;
  return aw ? `${esc(keepText({...x.reserve, away: aw}, false, ngpus))}。正在跑的照常跑完；真撞上容器内存上限时先杀我们的，被挤掉的重新排队。`
    : `${esc(keepText({...x.reserve, hold: !!x.using}, false, ngpus))}：按 ${esc(x.holder)} 近 7 天空着或轻用时的用量推荐（这些时候最多用到${ngpus > 1 ? "全卡合计显存" : "显存"} ${x.reserve.peak.vram} GiB、内存 ${x.reserve.peak.ram} GiB、CPU ${x.reserve.peak.cpu} 核）。
      对方超出的部分不放新任务；正在跑的照常跑完，快撞上限时提醒你和这人商量；真撞上容器内存上限时先杀我们的，被挤掉的重新排队。`;
}
// 借卡弹窗里跟着约定时间与勾选就地变的（焦点还在控件上，render(false) 会被 selecting 跳过）：说明句、「说好不用」能不能勾
function borrowSync() {
  const x = srvById(POP.id), say = document.getElementById("bfsay"), ck = document.getElementById("bfaway");
  if (say && x?.reserve) say.innerHTML = borrowSay(x, POP);
  if (ck) { ck.disabled = !POP.until; document.getElementById("bfawayno").hidden = !!POP.until; }
}
// 借来用、改约定的表单（在按钮旁的弹窗里，输入记在 POP：sel 给哪些项目、until 输入框里的时间、ok、busy、err）
function borrowForm(x) {
  const B = POP, edit = !!borrowOf(x), ps = D.projects || [];
  const rule = `约定时间前跑不完的任务不放行；到点不停正在跑的，跑完自动还回去、开保活。${x.lease_end ? `${esc(x.holder)} 的租期 ${ts(x.lease_end)} 到期，最晚截止到它前 1 小时。` : ""}`;
  return `<div class="rn-note">${edit ? `<b>改约定</b>：${rule}` : `<b>借 ${esc(x.holder)} 的这台</b>给自己的项目跑：在上面拉起 worker（环境与数据在共享盘上），平台作业还是 ${esc(x.holder)} 的。
      <span class="sm mut">${rule}</span>`}</div>
    <div class="rn"><span class="sm">给哪些项目用</span>${ps.map(p => `<label class="sm"><input type="checkbox" data-bfor="${esc(p.id)}" ${B.sel.has(p.id) ? "checked" : ""}> ${esc(p.title || p.id)}</label>`).join("")}
      <span class="sm mut">都不勾就是自己的项目都能用</span></div>
    ${whenPick("fbuntil", "约定还的时间", B.until, "不约定", `不约定：只按对方租期截止${x.lease_cut ? `（${tsNear(x.lease_cut)}）` : ""}`, {fresh: B.wnow, cap: x.lease_cut})}
    ${edit || !x.reserve ? "" : `<div class="sm mut" id="bfsay">${borrowSay(x, B)}</div>`}
    <label class="sm pop-ck"><input type="checkbox" id="bfaway" data-baway ${B.away && B.until ? "checked" : ""} ${B.until ? "" : "disabled"}> ${esc(x.holder)} 说好约定时间前不用：不给这人留余量，空着的都能用<span class="mut" id="bfawayno" ${B.until ? "hidden" : ""}>（说好不用要有个时限：先选约定时间）</span></label>
    ${edit ? "" : `<label class="sm pop-ck"><input type="checkbox" data-bok ${B.ok ? "checked" : ""}> 已和 ${esc(x.holder)} 说好</label>`}
    ${edit || !x.using ? "" : `<label class="sm pop-ck"><input type="checkbox" data-blight ${B.light ? "checked" : ""}> ${esc(x.holder)} 在轻用（${esc(x.using)}），也借</label>`}
    ${B.err ? `<div class="rn-err">${esc(B.err)}</div>` : ""}`;
}
const borrowGo = x => { const B = POP, edit = !!borrowOf(x);
  return `<button class="btn pri" data-fop="bgo" data-id="${esc(x.id)}" ${(edit || (B.ok && (!x.using || B.light))) && !B.busy && !fops().op?.active ? "" : "disabled"} ${edit ? "" : tip("在后台做，进度显示在这台的抽屉里：先探一次（对方空着，或轻用且勾了「也借」），查共享盘与 Python，写进主机清单、下指令（带给对方留的量），再拉起 worker")}>${B.busy ? (edit ? "正在保存…" : "正在开始…") : edit ? "保存" : "借来用"}</button>`; };
// 借来用（组内服务器抽屉）、改约定（借用的按钮）：点了在按钮旁弹出表单，缺省是现在的约定
const borrowPop = (x, btn) => { const open = popIs("bor", x.id); return popConfirm(btn, open, open ? borrowForm(x) : "", open ? borrowGo(x) : "", true); };
function borrowSec(x) {
  const b = borrowOf(x);
  if (!b) return BMSG?.id === x.id ? dSec("借用", `<div class="rn-state">${esc(BMSG.msg)}</div>`) : "";
  if (D.fleet?.scope === "self") {
    const say = `${b.by ? `已借给 ${b.by}` : "已借出"}${b.returning ? "（不再放新任务，在跑的跑完就还）" : ""}`;
    const kv = [["借出", ts(b.since)], ...(b.by ? [["借用人", esc(b.by)]] : []),
      ["约定还", b.until ? tsNear(b.until) : "没约定"]];
    return dSec("借用", `<div class="rn-state">${esc(say)}</div>` + kvHtml(kv));
  }
  const hostE = D.hosts.find(e => e.id === x.id);
  const hGpus = hostE?.status?.info?.gpus || x.sample?.gpus || [];
  const ngpus = hGpus.length || 1;
  const guest = hostE?.status?.guest || {};
  const stuckGpus = Array.isArray(guest.stuck_gpus) ? guest.stuck_gpus : [];
  const stuckTxt = stuckGpus.length
    ? gpuIndexText({gpus: stuckGpus}, hGpus) + (guest.stuck_since ? `（已持续 ${dur((D.generated || Date.now() / 1000) - guest.stuck_since)}，这些卡暂不放新任务）` : "（暂不放新任务）")
    : "";
  const hb = hostBorrow(x), run = hostRun(x), wd = hostE?.status?.watchdogs || {};
  const wdt = ws => ws.map(w => `PID ${w.pid}（${w.cmd}：${w.why}）`).join("、");   // worker 找到的保活看门狗
  const kv = [["借来", ts(b.since)], ...(b.by ? [["借用人", esc(b.by)]] : []), ["约定", b.until ? tsNear(b.until) : "没约定"], ["截止", hb.cutoff ? `${tsNear(hb.cutoff)} <span class="mut">${esc(hb.why || "")}</span>` : "—"],
    ["给", b.for ? b.for.map(esc).join("、") : "自己的项目"], ["在跑", run.length ? run.map(j => esc(j.name)).join("、") : `<span class="mut">没有任务</span>`],
    ...hb.keep ? [[hb.keep.away ? "说好不用" : "给对方留", esc(keepText(hb.keep, true, ngpus)) + (hb.other ? ` <span class="mut">对方此刻：${ngpus > 1 ? "全卡合计显存" : "显存"} ${mb2g(Object.values(hb.other.vram || {}).reduce((a, v) => a + v, 0))} GiB、内存 ${hb.other.ram ?? "—"} GiB、CPU ${hb.other.cpu ?? "—"} 核</span>` : "")]] : [],
    ...stuckTxt ? [["受阻卡", `<span style="color:var(--warn)">${esc(stuckTxt)}</span>`]] : [],
    ...wd.frozen?.length || wd.seen?.length ? [["看门狗", [wd.frozen?.length ? `暂停着（还卡时恢复）：${esc(wdt(wd.frozen))}` : "",
      wd.seen?.length ? `<span class="mut">找到、没动：${esc(wdt(wd.seen))}</span>` : ""].filter(Boolean).join("<br>")]] : []];
  const dh = DH.host(x.id);
  const btns = !LIVE ? "" : `<div class="rn"><button type="button" class="btn" data-drw="${esc(dh)}">调度与任务详情</button><a class="btn" href="#/host/${encodeURIComponent(x.id)}">完整主机页</a>${borrowBtns(x)}</div>`;
  const downTip = x.state === "down" ? `<div class="rn-state bad">这台已掉线，ssh 连不上时无法直接归还或续租：若怀疑作业已被平台停掉，先在平台服务器页点「与平台核对」，确认作业不在运行后会自动按已停归还，之后即可续租。</div>` : "";
  return dSec("借用", `<div class="rn-state${hb.back?.length || hb.overdue ? " bad" : ""}">${esc(borrowText(hb, D.generated, ngpus))}</div>`
    + downTip + (BMSG?.id === x.id ? `<div class="sm mut">${esc(BMSG.msg)}</div>` : "") + kvHtml(kv) + btns, helpTip("scm_borrow"));
}
// 按钮旁的小弹窗：点按钮在它下面弹出说明与「确认 / 取消」，同一时间只开一个（POP 记着是哪个）。点外面或按 Esc 等于取消（closePop）；
// 里面有输入的（表单：keep）点外面不关，只认 Esc 与「取消」。btn：触发按钮；open：开着；body：说明或表单；go：确认按钮。
// 宽屏：弹窗超出所在区域（抽屉、主内容区，再与视口取交）左右边时 fitPops 往回挪。窄屏（≤860）弹窗贴在屏幕底部（CSS 定 position: fixed），fitPops 只量软键盘
// 占掉的高度（--kb）与看得见的高度（--vvh），弹窗随之上移、变矮，确认键不被键盘挡住
let POP = null;    // 开着的弹窗 {k: 哪种, id: 哪台, ack: 勾了「可以中断」}；借用表单的输入也记在这里
let POP_LOCK = false, POP_LOCK_T = 0;   // 移动端 .pop 输入聚焦时按下弹窗内按钮：短时锁定底栏与 --kb，防第一下 click 因失焦位移被吞（#750）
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
}   // 再点一下收起
const popXBtn = () => `<button type="button" class="btn" data-fop="popx" data-pop-x>${esc(t("common.cancel"))}</button>`;
Object.defineProperty(globalThis, "popX", {configurable: true, get: popXBtn});
const popConfirm = (btn, open, body, go, keep = false, popCls = "") => `<div class="popw">${btn}${open ? `<div class="pop${keep ? " keep" : ""}${popCls ? " " + popCls : ""}" role="dialog">${body}${go == null ? "" : `<div class="pop-b">${go}${popXBtn()}</div>`}</div>` : ""}</div>`;
const closePop = (all = true) => {
  const x = document.querySelector(`.pop${all ? "" : ":not(.keep)"} [data-pop-x]`);
  if (x) return x.click();
  if (POP && (String(POP.k || "").startsWith("menu:") || document.querySelector(`.pop.pop-menu${all ? "" : ":not(.keep)"}`))) {
    if (POP.trigger) { document.activeElement?.blur(); FFOCUS = POP.trigger; }
    popClose();
    render(false);
  }
};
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
const dtLocal = t => { if (!t) return ""; const d = new Date(t * 1000); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`; };   // epoch 秒 → 控件的值
const whenT = v => { const t = v ? new Date(v).getTime() / 1000 : NaN; return t > 0 ? t : null; };
const whenHalf = v => !!v && !/^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(v);   // 没填完：日期、时、分缺了几段
const whenPast = v => !!v && !(whenT(v) > Date.now() / 1000);       // 填了、但没填完或已经过去
function whenNow() {                                                 // 现在（取整到分）的下一个 5 分钟档：控件的缺省值，也是「现在」小签
  const d = new Date(), m = d.getMinutes() + (d.getSeconds() || d.getMilliseconds() ? 1 : 0);
  d.setMinutes(Math.ceil(m / 5) * 5, 0, 0);
  return d.getTime() / 1000;
}
const whenInit = (t, {compact = false} = {}) => t ? {until: dtLocal(t), wnow: false, wcustom: false, wpreset: null}
  : compact ? {until: "", wnow: false, wcustom: false, wpreset: 0}
  : {until: dtLocal(whenNow()), wnow: true, wcustom: false, wpreset: null};   // 打开弹窗时：compact（优先/暂停）默认无期限，其余从现在起
const WHEN_ADD = [["+1 小时", 1], ["+3 小时", 3], ["+1 天", 24], ["+3 天", 72]];   // 往后加的小签（小时）
const WHEN_COMPACT_PRESETS = [["+2h", 2], ["+1天", 24]];
function whenAdd(v, h) {                                             // 在当前的值上往后加 h 小时；空着、没填完、已经过去的从现在（下一个 5 分钟档）加
  const d = new Date(1000 * (whenPast(v) || !v ? whenNow() : whenT(v)));
  d.setHours(d.getHours() + h);
  return dtLocal(d.getTime() / 1000);
}
const whenBlur = () => { const a = document.activeElement; if (a?.closest?.(".when")) a.blur(); };   // 弹窗经回车或异步操作关掉后时刻控件失焦（点击的由 common.js 统一失焦）：焦点留在里面时 render(false) 被「正在操作」（editing）挡住
function whenTap(k) {                                               // 点了小签（data-wq / data-add / data-preset）：支持简洁预设与自定义时刻累加
  if (k.wq === "custom") {
    POP.wcustom = true; POP.wpreset = null; POP.err = null;
    if (!POP.until) { POP.until = dtLocal(whenNow()); POP.wnow = true; }
    return;
  }
  if (k.preset) {
    const h = +k.preset;
    POP.until = whenAdd("", h); POP.wnow = false; POP.wcustom = false; POP.wpreset = h; POP.err = null;
    return;
  }
  POP.until = k.add ? whenAdd(POP.until, +k.add) : k.wq === "now" ? dtLocal(whenNow()) : "";
  POP.wnow = k.wq === "now";
  if (k.wq === "clr") { POP.wcustom = false; POP.wpreset = 0; }
  else { POP.wcustom = true; POP.wpreset = null; }
  POP.err = null;
}
function whenSay(v, none, o = {}) {
  const t = whenT(v), now = Date.now() / 1000;
  return whenHalf(v) ? `<span class="bad">没填完：日期和时分都要选，或点「${esc(o.empty || "")}」</span>` : !v ? `<span class="mut">${esc(none)}</span>`
    : o.fresh ? `<span class="${o.stop ? "bad" : "mut"}">请选一个将来的时刻：点上面的 +1 小时、+1 天往后加（可连点），或改日期和时分</span>`
    : t <= now ? `<span class="bad">${tsNear(t)} 已经过去了，换一个更晚的时刻</span>`
    : `到 <b>${tsNear(t)}</b>，还有 ${dur(t - now)}` + (o.cap && t > o.cap ? `<span class="mut">；晚于 ${tsNear(o.cap)}（租期截止），按它截止</span>` : "");
}
const whenBad = (v, o) => whenHalf(v) || (o.fresh ? !!o.stop : whenPast(v));    // 控件标红：没填完、已经过去；停在「现在」的只在点确认被拦下时标红
function whenPick(id, label, v, empty, none, o = {}) {
  const [, d = "", h = "", m = ""] = /^([\d-]*)T(\d*):(\d*)$/.exec(v || "") || [];
  const mins = Array.from({length: 12}, (_, i) => pad(i * 5)).concat(m && +m % 5 ? [m] : []).sort();
  const sel = (sfx, vals, cur, name) => `<select id="${id}-${sfx}" class="when-in when-t" aria-label="${name}">${cur ? "" : `<option value="" selected>--</option>`}${
    vals.map(x => `<option${x === cur ? " selected" : ""}>${x}</option>`).join("")}</select>`;
  const chip = (text, attr, on, cls = "") => `<button type="button" class="wq${cls}${on ? " on" : ""}" data-when="${id}" ${attr}>${esc(text)}</button>`;
  const rowHtml = `<div class="when-row"><input type="date" id="${id}" class="when-in when-d" min="${dtLocal(Date.now() / 1000).slice(0, 10)}" value="${esc(d)}">
      ${sel("h", Array.from({length: 24}, (_, i) => pad(i)), h, "时")}<span class="mut">:</span>${sel("m", mins, m, "分")}</div>`;
  if (o.compact) {
    const customOpen = !!(o.customOpen || whenHalf(v) || whenPast(v) || o.fresh || (v && !o.preset));
    const presetBar = `<div class="wqs">${chip(empty, `data-wq="clr"`, !v && !customOpen, " clr")}${WHEN_COMPACT_PRESETS.map(([text, n]) => chip(text, `data-preset="${n}"`, !customOpen && o.preset === n)).join("")}${chip("自定义时刻…", `data-wq="custom"`, customOpen)}</div>`;
    const customArea = customOpen
      ? `${rowHtml}<div class="wqs when-add-row">${chip("现在", `data-wq="now" ${tip("回到现在（下一个 5 分钟），再点 + 往后加")}`, o.fresh)}${WHEN_ADD.map(([text, n]) => chip(text, `data-add="${n}"`, false)).join("")}</div>`
      : "";
    return `<div class="when when-compact${whenBad(v, o) ? " bad" : ""}"><span class="sm">${label}</span>${presetBar}${customArea}
      <div class="when-say" data-none="${esc(none)}" data-empty="${esc(empty)}" data-cap="${o.cap || ""}">${whenSay(v, none, o)}</div></div>`;
  }
  return `<div class="when${whenBad(v, o) ? " bad" : ""}"><label class="sm" for="${id}">${label}</label>
    ${rowHtml}
    <div class="wqs">${chip("现在", `data-wq="now" ${tip("回到现在（下一个 5 分钟），再点 + 往后加")}`, o.fresh)}${WHEN_ADD.map(([text, n]) => chip(text, `data-add="${n}"`, false)).join("")}${chip(empty, `data-wq="clr"`, !v, " clr")}</div>
    <div class="when-say" data-none="${esc(none)}" data-empty="${esc(empty)}" data-cap="${o.cap || ""}">${whenSay(v, none, o)}</div></div>`;
}
function whenRead(box) {                                             // 从控件拼出值；日期只填了一半（badInput）的那段当作没填
  const [d, h, m] = box.querySelectorAll(".when-in");
  return !d.value && !h.value && !m.value && !d.validity?.badInput ? "" : `${d.validity?.badInput ? "" : d.value}T${h.value}:${m.value}`;
}
function whenInput(el) {                                             // 改了日期、时或分：空着的另外几段从现在（下一个 5 分钟档）补上，值记进 POP，说明行就地跟上，不重画
  const box = el.closest(".when"), parts = [...box.querySelectorAll(".when-in")];
  if (el.value && parts.some(p => !p.value)) {
    const [, d, h, m] = /^(.*)T(\d\d):(\d\d)$/.exec(dtLocal(whenNow()));
    parts.forEach((p, i) => { if (!p.value && !p.validity?.badInput) p.value = [d, h, m][i]; });
  }
  if (POP) { POP.until = whenRead(box); POP.wnow = false; POP.err = null; }
  whenSync(box);
  if (POP?.k === "bor") borrowSync();
}
function whenSync(box, o = {}) {                                     // 说明行、红框与选中的小签就地跟上（o.fresh、o.stop 同 whenSay）
  const v = whenRead(box), say = box.querySelector(".when-say");
  say.innerHTML = whenSay(v, say.dataset.none, {...o, empty: say.dataset.empty, cap: +say.dataset.cap || null});
  box.classList.toggle("bad", whenBad(v, o));
  for (const c of box.querySelectorAll(".wq")) c.classList.toggle("on", c.dataset.wq === "now" ? !!o.fresh : c.dataset.wq === "clr" && !v);
}
function whenStop(id, v, fresh) {                                    // 提交前：没填完、已经过去、还停在「现在」的拦下（返回 true），就地标红并聚焦；说明行就是提示，不另写红字
  const el = document.getElementById(id);
  if (!el?.validity?.badInput && !whenHalf(v) && !fresh && !whenPast(v)) return false;
  const box = el?.closest?.(".when");
  if (box) { whenSync(box, {fresh, stop: true}); el.focus?.(); }
  return true;
}
// 平台操作（续租一台、关机）的弹窗：先说明与确认，确认后直接发起操作（无有效会话时后端自动无感登录），进度在操作面板
function opPop(k, x, btn, ask, go) {
  const open = popIs(k, x.id);
  return popConfirm(btn, open, open ? ask() : "", open ? go() : "", false);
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
// 这一台上 worker 在跑的任务（去掉占位）：借用节、自用主机的 worker 节、借用按钮的确认共用
const hostRun = x => (hostForSrv(x)?.status?.running || []).filter(j => !j.hold);
// 借用的唯一操作描述（组内服务器抽屉 borrowBtns、主机页与 hostDrawer 共同消费）：
// 统一状态判定、确认文案与提交按钮：改约定（弹出表单）、跑完就还 ↔ 撤销还（还掉之前能撤）、现在停（不能撤）；正在停下时不出操作
function borrowActions(x) {
  if (!canOps() || !x) return null;
  const b = hostBorrow(x);
  if (b.now) return null;
  const opBusy = !!fops().op?.active, dis = opBusy ? "disabled" : "", who = esc(x.holder);
  const run = hostRun(x), names = run.map(j => projName(j.project) + esc(j.name)).join("、"), past = b.cutoff && D.generated >= b.cutoff;
  const hh = D.hosts.find(e => e.id === x.id), aff = affects(hh), left = lwLeft(hh, x.holder);
  const btn = (act, cls, ic, text, hint) => `<button class="btn${cls ? " " + cls : ""}" data-fop="${act}" data-id="${esc(x.id)}" ${dis} ${tip(hint)}>${icon(ic)}${text}</button>`;
  const go = (now, text) => `<button class="btn pri${now ? " dz" : ""}" data-fop="bretgo" data-id="${esc(x.id)}" ${dis}>${text}</button>`;
  const editHint = "改约定还的时间、给哪些项目用";
  const retHint = "不再放新任务，正在跑的跑完后自动还回去、开保活；还掉之前可以撤销";
  const keepHint = past ? "已过约定时间：先改约定到更晚，再撤销" : "照常放新任务，不还了";
  const nowHint = "正在跑的按各自的停法停下，停完就还；不能撤销";
  const retBody = () => `不再放新任务，${run.length ? `${names} 跑完后` : "现在没有任务在跑，下一轮采集就"}还给 ${who}、开保活。还掉之前可以撤销。` + aff + left;
  const nowBody = () => `${run.length ? `${names} 按各自的停法停下，这格白跑` : "现在没有任务在跑"}，停完就还给 ${who}。不能撤销。` + aff + left;
  const retGo = () => go(false, "跑完就还");
  const nowGo = () => go(true, "停下并还");
  return {
    retBtn: (extraCls = "") => !b.returning
      ? popConfirm(btn("bret", extraCls, "flag", "跑完就还", retHint), popIs("bret", x.id), retBody(), retGo())
      : btn("bkeep", extraCls ? `${extraCls} undo` : "undo", "undo", "撤销还", keepHint),
    editPop: () => borrowPop(x, btn("bedit", "", "pencil", "改约定", editHint)),
    nowPop: () => popConfirm(btn("bnow", "danger", "stop", "现在停", nowHint), popIs("bnow", x.id), nowBody(), nowGo()),
    editItem: {label: "改约定", ico: "pencil", disabled: opBusy, attrs: `data-fop="bedit" data-id="${esc(x.id)}"`, tip: editHint},
    nowItem: {label: "现在停并归还", ico: "stop", danger: true, disabled: opBusy, attrs: `data-fop="bnow" data-id="${esc(x.id)}"`, tip: nowHint},
    subPops: [
      {open: popIs("bor", x.id), keep: true, body: () => borrowForm(x), go: () => borrowGo(x)},
      {open: popIs("bnow", x.id), keep: false, body: nowBody, go: nowGo},
    ],
  };
}
function borrowBtns(x) {
  if (!canOps()) return opsNote();
  const ba = borrowActions(x);
  return ba ? ba.editPop() + ba.retBtn("") + ba.nowPop() : "";
}
const BACTS = new Set(["bpick", "bedit", "bgo", "bret", "bnow", "bretgo", "bkeep"]);
async function borrowAct(act, id) {
  const x = srvById(id);
  if (act === "bpick" || act === "bedit") {
    const b = borrowOf(x);
    return popToggle("bor", id, {sel: new Set(b?.for || []), ...b && !b.until ? {until: ""} : whenInit(b?.until), ok: false, light: true, away: !!b?.away});   // 改没约定的借用：缺省照旧不约定
  }
  if (act === "bret" || act === "bnow") return popToggle(act, id);
  const B = POP;
  try {
    if (act === "bgo") {
      if (whenStop("fbuntil", B.until, B.wnow)) return;
      B.busy = true; B.err = null; render(false);
      const body = {id, until: whenT(B.until), for: [...B.sel], ok: B.ok, light: B.light, away: !!(B.away && whenT(B.until))};
      if (!borrowOf(x)) { OPS = await fleetPost("borrow", body); POP = null; pollOps(); return; }    // 借来用在后台跑：进度和别的组内操作一样显示在抽屉顶上
      BMSG = {id, msg: (await fleetPost("borrow", body)).msg};
    } else BMSG = {id, msg: (await fleetPost("borrow_return", act === "bkeep" ? {id, cancel: true} : {id, now: B?.k === "bnow"})).msg};
    POP = null;
    await collectNow(true);
  } catch (e) { if (act === "bgo" && POP) { POP.busy = false; POP.err = e.message || String(e); } else { POP = null; FERR = e.message || String(e); } }
}
function srvDrawer(id) {
  const x = srvById(id), op = fops().op;
  if (!x) {                                            // 换人落到别的端口、或已从清单删掉：进度还在就接着给看
    const pr = op?.steps && (op.ids || []).includes(id) && !(op.error && ["renew", "ka"].includes(op.kind) && !renewOpFailedFor(op, id)) ? `<div class="card" id="fpanel">${opProgress(op)}</div>` : "";
    return dHead(`<span class="fav">?</span>`, esc(id), "组内服务器里已经没有这一台") + `<div class="db">${pr || `<div class="card empty">可能换人时换到了别的端口，或已从主机清单删掉。</div>`}</div>`;
  }
  const now = D.generated, a = x.sample || {}, F = D.fleet, selfView = LIVE && ME && !ME.admin, P = selfView ? {} : fPanel(x), nh = holdCount(x.holder), cmd = `ssh -p ${x.port} ${x.ssh}`, ph = DH.person(x.holder);
  const head = dHead(`${pfav(x.holder, `<span class="cdot" style="background:${fDot(x)}"></span>`)}`, esc(x.holder),
    `${esc(fNode(x.ssh))}:${esc(x.port)} · ${fKind(x)}`, `<span class="fc-st">${fBusy(x) || fBadge(x)}</span>${dNav(srvOrder(), id)}`, gdIcon(x));
  let s = fleetAlertBox(fleetAlerts(true, false).filter(m => m.startsWith(fName(x)) || (x.platform_stopped && m.includes(`（${x.id}）：`))), false) + platformFaultNotes([x]) + (P.h ? `<div class="card" id="fpanel">${P.h}</div>` : "") + fErr();
  const holderVal = selfView ? esc(x.holder) : `<a href="${esc(ph)}" data-drw="${esc(ph)}">${esc(x.holder)}</a>`;
  const kv = [["使用人", `${holderVal}${nh > 1 ? ` <span class="mut">共占 ${nh} 台</span>` : ""}${x.job && x.job !== x.holder ? ` <span class="mut">· 作业 ${esc(x.job)}</span>` : ""}`],
    ["连接", `<code>${esc(cmd)}</code> <button class="lnk" data-copy="${esc(cmd)}">复制</button>`], ["资源池", esc(x.pool || "—")]];
  const e = selfView ? {} : fops().boot?.[id] || {}, wk = x.guard?.status === "worker";
  const arBlk = !selfView ? renewAlertMeta(hostForSrv(x), x).note : "";
  const rcNote = !selfView ? autoRecoverStatusText(x) : "";
  const srvSk = [skipBadge(x), skipRecoverBadge(x)].filter(Boolean).join(" ");
  kv.push(["租期", (x.lease_end ? `${leaseHtml(x.lease_end)} <span class="mut">${ts(x.lease_end)} 到期</span>` : "—") + (srvSk ? " " + srvSk : "")]);
  if (arBlk) kv.push(["自动续租", `<span style="color:var(--warn)">${esc(arBlk)}</span>`]);
  if (rcNote) kv.push(["自动拉起", `<span style="color:var(--warn)">${esc(rcNote)}</span>`]);
  const grbInfo = !selfView ? grabTaskForSrv(x.id) : null;
  if (grbInfo) {
    const gst = GRAB_STATUS[grbInfo.status] || {label: grbInfo.status, cls: "b-mute"};
    const grt = grabRouteSummary(grbInfo);
    kv.push(["自动抢卡", `<span class="badge ${gst.cls}">${esc(gst.label)}</span> → <span ${grt.tipText ? tip(grt.tipText) : ""}>${grt.html}</span> · <a href="${DH.grab()}" data-drw="${DH.grab()}">查看任务 ${esc(grbInfo.id)}</a>`]);
  }
  kv.push(
    ["容器", x.started ? `已运行 ${dur(now - x.started)} <span class="mut">${ts(x.started)} 启动${e.created ? ` · 作业 ${esc(fcr(e.created))} 创建` : ""}</span>` : "—"],
    ["上次探测", x.last ? `<span ${tip(isManagedScmSrv(x) ? "worker 最近一次写状态的时刻（常驻主机每轮采集读 worker 状态）" : "最近一次只读探测")}>${ts(x.last)}</span>${x.error ? ` <span ${x.platform_fault || x.platform_stopped ? 'class="mut"' : 'style="color:var(--bad)"'}>${esc(x.error)}</span>` : ""}` : "还没探过"],
    ["保活守护", `${esc(guardText(x))}${wk || selfView ? "" : ` <a href="${DH.auto()}">设置</a>`}`]);
  if (x.mine) kv.push(["调度接入", "已在常驻调度主机清单中单独配置"]);
  else if (x.manage) kv.push(["调度接入", `<span class="row wrap" style="gap:6px;align-items:center"><span>${esc(x.manage.why)}</span>${managePop(x, "drw")}${fleetDemotePop(x.id, {where: "srv", showPoolLink: true, showWhy: true})}</span>`]);
  const manNote = (MAN.id === id && MAN.where === "drw" ? (MAN.msg ? `<div class="rn-state">${esc(MAN.msg)}</div>` : MAN.err && !popIs("fman-drw", id) ? `<div class="rn-err">${esc(MAN.err)}</div>` : "") : "")
    + fleetDemoteFeedback(id, "srv");
  const rhId = hostForSrv(x)?.id, rerr = RERR[id] || (rhId && rhId !== id ? RERR[rhId] : "");
  const btns = LIVE && !selfView ? `<div class="rn">${srvBtns(x)}</div>${PERR[id] ? `<div class="rn-err">${esc(PERR[id])}</div>` : ""}${rerr ? `<div class="rn-err">${esc(rerr)}</div>` : ""}` : "";
  s += dSec("概况", kvHtml(kv) + manNote + btns) + borrowSec(x) + workerSec(x);
  s += srvNowSec(x) + srvWorkSec(x, {allowKaMark: true});
  const L = x.lw, hm = isManagedScmSrv(x) && hostForSrv(x);
  if (L?.ok) s += dSec("本地盘", lwBlock(L, {started: x.started, loc: hm?.status?.storage?.local, why: isManagedScmSrv(x) ? "worker 还没扫到：限速轮流扫，开机后头一轮要一会儿"
    : borrowOf(x) ? "借用中不扫：扫出来的混着我们的" : L.used < 0.0625 ? "开机以来几乎没写" : "下一次探测时扫"}),
    `${helpTip("host_local_disk")}<span class="sm mut">续租、关机、换人、换节点前要挪的</span>`);
  s += weekSec(x);
  if (!selfView) {
    s += dSec("开机参数", Object.keys(e).length ? `<details class="dfold"><summary class="sm">${esc((e.image || "").split("/").pop() || "—")} · ${esc(e.src || "")} ${ts(e.t)}</summary>${kvHtml([["镜像", `<code>${esc(e.image || "—")}</code>`],
      ...(e.spec ? [["规格", esc(specName(x.pool, e.spec))]] : []),
      ["端口", esc(Object.entries(e.ports || {}).map(([p, c]) => `${p}→${c}`).join(" ") || "—")], ["配置", esc(`${e.cpu ?? "—"} 核 · ${e.memory ?? "—"} GB 内存 · ${e.disk ?? "—"} GB 硬盘 · ${e.gpu ?? "—"} 卡`)],
      ["IP", esc(e.ip || "—")], ["作业", `${esc(e.job || "—")}${e.job_id ? ` <span class="mut">id ${esc(e.job_id)}</span>` : ""}`], ["启动命令", `<code>${esc(e.run_cmd || "—（与平台核对时补存）")}</code>`],
      ...((e.volumes || []).length ? [["挂载", e.volumes.map(esc).join("<br>")]] : [])])}</details>` : `<div class="empty">暂无开机参数，请在「平台服务器」选项卡点「与平台核对」同步。</div>`);
    s += dSec("事件", recSlice({host: id}, 15));
  } else if (D.hosts.some(h => h.id === id)) {
    s += dSec("事件", recSlice({host: id}, 15));
  }
  return head + `<div class="db">${s}</div>`;
}
// 服务器抽屉的「近 7 天」：逐小时条与 7 / 30 天统计（组内服务器与自用主机共用）
function weekSec(x) {
  const ax = [];
  for (let k = 0; k < 168; k++) { const t = x.h0 + k * 3600; if (new Date(t * 1000).getHours() === 0) ax.push(`<span style="left:${100 * k / 168}%">${tsMD(t)}</span>`); }
  return dSec("近 7 天", `${hourStrip(x, true)}<div class="hax">${ax.join("")}</div>${fLegend()}${kvHtml([["近 7 天", fSum(x.s7)], ["近 30 天", fSum(x.s30)]])}`, `<span class="sm mut">每小块一小时，悬停看那一小时</span>`);
}
// 自用主机、升格常驻主机与已自动接入调度的组员服务器的「worker」节（借来的组内服务器的 worker 在「借用」节）：worker 在不在、在跑与排队、预备续租、主机页上的告警，链到主机页
function workerSec(x) {
  const h = (x.mine || x.manage?.on || isPromotedSrv(x)) && hostForSrv(x);
  if (!h) return "";
  const hid = h.id, run = hostRun(x), wait = h.status?.waiting || [], al = forUser(alertsOf(h)), rc = renewChip(h), dh = DH.host(hid), hp = `#/host/${encodeURIComponent(hid)}`;
  const kv = [["状态", x.error || !h.worker_up ? `<span style="color:var(--warn)">${esc(x.error || wkDownWord(h))}</span>` : `在写状态 <span class="mut">${dur(h.age || 0)} 前</span>`],
    ["在跑", run.length ? run.map(j => isOtherJob(j) ? esc(otherJobLabel(j, "run")) : projName(j.project) + esc(j.name)).join("、") : `<span class="mut">没有任务</span>`],
    ["排队", wait.length ? `${wait.length} 个` : `<span class="mut">没有</span>`], ...rc ? [["续租", rc]] : [],
    ...al.length ? [["告警", `<a href="${esc(dh)}" data-drw="${esc(dh)}" style="color:var(--bad)" ${tip(al.join("\n"))}>${al.length} 条</a>`]] : []];
  return dSec("worker", kvHtml(kv) + `<div class="rn"><button type="button" class="btn" data-drw="${esc(dh)}">调度与任务详情</button><a class="btn" href="${hp}">完整主机页</a></div>`, `<span class="sm mut">任务、队列、资源曲线可在抽屉就地查看或展开完整页</span>`);
}
// 在一个池开新的：直达且可开无在途操作时自动初始化向导，省掉多余「选人」空壳（#1111）
function newDrawer(pool) {
  const o = fops(), op = o.op, info = o.pools?.[pool] || {};
  const priv = (D.fleet?.quota?.private_pools || []).includes(pool) || !!info.private;
  const open = poolOpenState(pool, priv);
  const opHere = !!(op?.steps && op.kind === "open" && op.pool === pool && !(op.ids || []).length);
  if (canOps() && !LANOFF() && open.canOpen && !op?.active && !opHere
      && (!FWIZ || (FWIZ.kind === "open" && !FWIZ.sid && FWIZ.pool !== pool))) {
    FWIZ = {kind: "open", sid: null, pool, person: null, spec: null, gpus: 1, ack: false, newp: "", adv: false};
    if (LIVE) wizPreview();
  }
  const P = fPanel();
  const h = P.h && !P.sid && P.pool === pool ? P.h : opHere ? opProgress(op) : "";
  return dHead(`<span class="fav">+</span>`, "开新的", esc(pool)) + `<div class="db">${h ? `<div class="card" id="fpanel">${h}</div>${fErr()}`
    : `<div class="card"><div class="rn-note">${open.blocked ? esc(open.reason) : "在这个池开一台：选人、规格与 GPU 卡数，端口自动挑；提交前连平台再核一次。"}</div>
      <div class="rn">${canOps() ? `<button class="btn pri" data-fop="wiz" data-kind="open" data-pool="${esc(pool)}" ${open.canOpen && !op?.active ? "" : "disabled"} ${open.reason ? tip(open.reason) : ""}>选人</button>` : opsNote()}</div>${fErr()}</div>`}</div>`;
}
