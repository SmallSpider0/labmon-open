/* ---------- 项目的「管理」抽屉（#/p/<id>/manage，#71 单元 1）：主机与队列（全局快照的 regs）、调度、项目配置（这三节只读）、归档（#97） ---------- */
const nrm = s => String(s ?? "").replace(/\/+$/, "");          // 目录比较时去掉末尾的 /
const sameQ = (a, root, jobs) => nrm(a.root) === nrm(root) && a.queue === jobs;
// 登记的停法（worker add --stop）：缺省 boundary（等当前任务跑完）不写
const stopText = s => !s || s === "boundary" ? "" : s === "term" ? t("member.proj_stop_term") : s.startsWith("file:") ? t("member.proj_stop_file", {file: s.slice(5)}) : s;
// 一条登记此刻的进度（项目抽屉的行、主机页「队列」、接上卡共用）：ln 对上的车道（项目快照里 主机 + root + 清单），run 在跑几个，left 还有几个没跑（含在跑的），idle 空着；说不出的为 null。
// 在跑与没跑优先取车道；对不上车道、或车道这轮没读到（run、unfinished 为空值）时在用主机取 worker 状态：running 与 todo（这条清单还会跑的，在跑的在内；暂停、drain 的推演里没有，todo 里照样有），
// todo 里没有的只有标了 empty 才算空着，否则说不出；已归还的对不上车道也说不出。/overview.json 的 todo 只带行数 n（#603），离线导出是全量、数 jobs
function regLeft(x, q, p, {liveOnly = false} = {}) {
  const ln = (p?.lanes || []).find(l => l.host === x.host && sameQ(l, q.root, q.jobs));
  const h = x.state === "active" && D.hosts.find(e => e.id === x.host), st = h?.status;
  const td = st && (st.todo || []).find(l => l.root != null && sameQ(l, q.root, q.jobs));
  const run = ln && ln.run != null && !(liveOnly && ln.stale) ? ln.run : st ? (st.running || []).filter(j => sameQ(j, q.root, q.jobs)).length : null;
  const left = ln && ln.unfinished != null ? ln.unfinished : td ? td.n ?? (td.jobs || []).length : (q.empty || q.sleeping) ? 0 : null;
  return {ln, run, left, sleeping: !!q.sleeping, idle: !run && (left === 0 || !!q.empty || !!q.sleeping)};
}
// 状态一格：运行中 N 个（还有 M 个没跑）、还有 N 个没跑、已休眠、空着、—
function regState(L) {
  const {run, left, idle, sleeping} = L;
  return run ? `<span class="badge b-ok">${esc(t("member.proj_reg_running", {n: run}))}</span>${left > run ? ` <span class="sm">${esc(t("member.proj_reg_left", {n: left - run}))}</span>` : ""}`
    : left ? `<span class="badge b-warn">${esc(t("member.proj_reg_left", {n: left}))}</span>`
    : sleeping ? `<span class="badge b-mute" ${tip(t("member.proj_reg_sleep_tip"))}>${esc(t("member.proj_reg_sleep"))}</span>`
    : idle ? `<span class="badge b-mute" ${tip(t("member.proj_reg_idle_tip"))}>${esc(t("member.proj_reg_idle"))}</span>`
    : `<span class="sm mut" ${tip(t("member.proj_reg_unk_tip"))}>—</span>`;
}
const regGpus = q => q.gpus == null || q.gpus === "" ? "" : [].concat(q.gpus).join(",");
// 一条登记此刻的候选执行端主机（能力提示用，只读；纯池/无状态时返回空数组交后端权威校验）
function regPerHostTargets(x, q) {
  const hosts = Array.isArray(D?.hosts) ? D.hosts : [];
  if (x.state === "active") return hosts.filter(h => h.id === x.host && !h.returned);
  if (x.state === "pool") {
    if (x.host === DOMAIN_ID) {
      const pools = Array.isArray(q?.pools) ? q.pools : [];
      if (q?.joint && pools.length) return hosts.filter(h => !h.returned && pools.includes(h.pool_id));
      return hosts.filter(h => !h.returned && !h.standalone && !isAgentHost(h) && !isMemberHost(h) && (!x.home || nrm(h.home || h.worker_home) === nrm(x.home)));
    }
    const pid = x.host.startsWith("pool:") ? x.host.slice(5) : x.host;
    return hosts.filter(h => !h.returned && h.pool_id === pid);
  }
  return [];
}
function regParPopHtml(x, q, p, lim) {
  if (!LIVE || !canWrite(p.id) || !canUseHost(x.host) || x.state === "returned" || x.state === "unlisted") return "";
  const hostObj = x.state === "active" ? D.hosts.find(e => e.id === x.host) : null;
  if (hostObj && isEphemeralHost(hostObj)) return "";
  const id = regId(x, q), open = popIs("rpar", id);
  const da = `data-h="${esc(x.host)}" data-p="${esc(p.id)}" data-root="${esc(q.root || "")}" data-jobs="${esc(q.jobs || "")}"`;
  const btn = `<button type="button" class="btn mini-btn rg-par-btn" data-reg="par" ${da} ${tip(t("member.proj_reg_par_tip"))}>${esc(t("member.proj_reg_par_btn"))}</button>`;
  if (!open) return popConfirm(btn, false, "", "");
  const cap = queuePerHostCapCheck(regPerHostTargets(x, q));
  const phVal = String(POP.perHost ?? "").trim();
  const showCapWarn = !cap.ready && phVal !== "0";
  const body = `<div class="rg-par-pop">`
    + `<div class="sm"><b>${esc(t("member.proj_reg_par_title", {jobs: q.jobs}))}</b></div>`
    + `<label class="qn-fld"><span class="sm mut">${esc(t("member.proj_reg_par_fld"))}</span>`
    + `<input type="number" min="1" max="${QUEUE_PAR_MAX}" step="1" class="ain" data-regpar="par" value="${esc(POP.par ?? "")}" placeholder="${esc(t("member.proj_reg_par_ph"))}"${POP.busy ? " disabled" : ""}></label>`
    + `<label class="qn-fld"><span class="sm mut">${esc(t("common.per_host_lbl"))}</span>`
    + `<input type="number" min="0" max="${QUEUE_PAR_MAX}" step="1" class="ain" data-regpar="perHost" value="${esc(POP.perHost ?? "")}" placeholder="${esc(t("member.proj_reg_par_ph"))}"${POP.busy ? " disabled" : ""}></label>`
    + `<div class="sm mut qn-note">${esc(t("common.per_host_hint", {max: QUEUE_PAR_MAX}))}</div>`
    + (showCapWarn ? `<div class="sm qn-warn qn-note" data-per-host-warn="1">${esc(cap.warn)}</div>` : "")
    + (POP.err ? `<div class="rn-err" role="alert">${esc(POP.err)}</div>` : "")
    + `</div>`;
  const go = `<button type="button" class="btn pri" data-reg="pargo" ${da}${POP.busy ? " disabled" : ""}>${esc(POP.busy ? t("member.proj_working") : t("common.save"))}</button>`;
  return popConfirm(btn, true, body, go, true);
}
// 一条登记的一行（项目抽屉「展开」里）：车道名、清单、并发上限与每机上限、状态，停法、限定卡、登记时刻与调并发入口
function regRow(x, q, p) {
  const L = regLeft(x, q, p), lim = queueLimitsOf(x, q, L.ln), limHtml = queueLimitBadgesHtml(lim.par, lim.perHost);
  const so = stopText(q.stop), gp = regGpus(q);
  const name = L.ln ? `<b>${esc(L.ln.label)}</b>` : `<span class="mut" ${tip(t("member.proj_reg_next_poll_tip"))}>${esc(t("member.proj_reg_next_poll"))}</span>`;
  const jPools = Array.isArray(q.pools) && q.pools.length ? q.pools : (Array.isArray(L.ln?.pools) ? L.ln.pools : []);
  const jBadge = (q.joint || L.ln?.joint) ? ` <span class="badge b-acc tag-sm joint-lane-badge" data-joint-lane="1">${esc(jointLaneLabel(jPools, D.pool?.pools))}</span>` : "";
  const jHint = jointHintHtml(q.joint_hint || L.ln?.joint_hint, q.joint_state || L.ln?.joint_state);
  const ex = [so ? esc(so) : "", gp ? esc(t("member.proj_reg_gpus", {gpus: gp})) : "", q.added ? esc(t("member.proj_reg_added", {at: q.added})) : ""].filter(Boolean);
  const parPop = regParPopHtml(x, q, p, lim);
  return `<div class="rg-row"><span class="ln">${name}${jBadge}</span><span class="rq"><code>${esc(nrm(q.root))}/<b>${esc(q.jobs)}</b></code></span>${limHtml ? `<span class="rg-lim">${limHtml}</span>` : ""}<span class="rs">${regState(L)}</span>${parPop}`
    + (ex.length ? `<span class="sm mut rx">${ex.join(" · ")}</span>` : "") + (jHint ? `<div class="rg-jhint">${jHint}</div>` : "") + `</div>`;
}
// 一台主机上这个项目的清单按状态数（每条按 regLeft 归一类）：在跑、在等（还有没跑的）、跑完（空着）、说不出
function regTally(x, qs, p) {
  const n = {run: 0, wait: 0, done: 0, unk: 0};
  for (const q of qs) { const L = regLeft(x, q, p); n[L.run ? "run" : L.left ? "wait" : L.idle ? "done" : "unk"]++; }
  return n;
}
// 项目「管理」抽屉每台主机一行的条与数：按在跑、在等、跑完、没读到分色（颜色与上面的图例同一份 REG_ST）
const REG_ST = [["run", "member.proj_reg_st_run", "var(--ok)"], ["wait", "member.proj_reg_st_wait", "var(--warn)"], ["done", "member.proj_reg_st_done", "var(--faint)"], ["unk", "member.proj_reg_st_unk", "var(--line)"]];
const tallyBar = (n, all) => segBar(all ? REG_ST.map(([k, , c]) => ({w: 100 * (n[k] || 0) / all, bg: c})) : [], {cls: "bar thin rg-bar"});
const tallyHtml = (n, all) => `<span class="rg-n">${esc(t("member.proj_reg_tally", {n: all}))}${REG_ST.filter(([k]) => n[k]).map(([k, lk, c]) => {
  const lbl = t(lk);
  return k === "unk" ? `<span class="mut" ${tip(t("member.proj_reg_tally_unk_tip"))}>${esc(t("member.proj_reg_tally_unk", {n: n[k], label: lbl}))}</span>`
    : `<span style="color:${k === "done" ? "var(--muted)" : c}">${esc(t("member.proj_reg_tally_item", {n: n[k], label: lbl}))}</span>`;
}).join(" · ")}</span>`;
// 项目页收起的车道（只在登记里有的、跑完久了没动，collect._quiet；项目快照的 quiet）：抽屉的逐条清单不列
const regQuiet = (p, x, q) => (p?.quiet || []).some(l => l.host === x.host && sameQ(l, q.root, q.jobs));
/* 按主机换、不用一台（#95 起，#121 改成按主机，#133 改名）：「换到其他主机」= 这个项目在这台的清单全在目标主机上登记（worker add 把原来那份删掉），
   「不用这台」= 这些登记逐条 worker rm（已归还或 SSH 失联的共享盘主机可由同盘在用主机代办）；接上卡一次搬勾上的几条（adoptCard）。都经 POST /reg/…，做完立即采集；
   服务端按项目给实验会话一条消息（records.tell）。页面上的悬停与确认不写“登记”“整台”这类内部词 */
let RMSG = null;                                          // 上一次换、不用的结果（一分钟后收起）
const regId = (x, q) => `${x.host}\n${nrm(q.root)}\n${q.jobs}`;
const regHost = id => { const h = D.hosts.find(e => e.id === id); if (h) return hostShort(h); const r = (D.regs || []).find(x => x.host === id); return r ? hostShort({id, label: r.label || id, short: r.short, pool: r.state === "pool"}, {fallbackLabel: true}) : id; };
const regItem = (x, q) => ({host: x.host, root: q.root, jobs: q.jobs, project: q.project, stop: q.stop || null});
const regMine = (hid, pid) => { const x = regOf(hid, pid); return x ? {x, qs: (x.queues || []).filter(q => q.project === pid)} : null; };
// 一台主机此刻空着几张卡（复用 common.js 唯一 hostGpuCards.summary.avail 口径，同步排除整机独占、留卡排空与暂停放行卡）：「换到」与可用算力里给人挑主机用
const freeCards = h => { const hc = hostGpuCards(h, {isOtherJob, visibleProject, projLabel: p => pname(p), projColor: p => color(p), etaOf, admin: !LIVE}); return hc?.cards?.length ? t("member.proj_free_cards", {avail: hc.summary.avail, total: hc.cards.length}) : ""; };
// 项目级可用算力范围检查（#357）：未限制或缺字段时放行；指定范围时按后端三层求值的 hosts 判断
const projAllowsHost = (pid, hid) => {
  const c = D.projects.find(e => e.id === pid)?.compute;
  return !c?.restricted || (c.hosts || []).includes(hid);
};
function regTo(x, pid) {
  if (x.standalone) return [];
  return (D.regs || []).filter(y => {
    if (y.state !== "active" || y.standalone || y.host === x.host || !canUseHost(y.host) || nrm(y.home) !== nrm(x.home)) return false;
    const h = D.hosts.find(e => e.id === y.host);
    return !h?.pool_exclusive && !isOtherMemberAuto(h);       // 独占共有算力池与他人 member_auto 不能手动搬过去
  }).map(y => {        // 独立主机不列：不共享 worker 目录
    const h = D.hosts.find(e => e.id === y.host), b = h?.borrow, ov = h?.status?.overrides || [];
    const no = b?.for?.length && !b.for.includes(pid) ? t("member.proj_borrow_only", {list: b.for.join(t("member.proj_list_sep"))})
      : !projAllowsHost(pid, y.host) ? t("member.proj_reg_out_of_scope") : "";
    const note = no || [ov.some(o => o.kind === "drain") ? t("member.proj_reg_draining") : "", h?.worker_slow ? t("member.proj_reg_worker_slow") : !h?.worker_up ? t("member.proj_reg_worker_down") : ""].filter(Boolean).join(t("member.proj_comma_sep"));
    return {id: y.host, name: h ? hostShort(h) : hostShort({id: y.host, label: y.label || y.host, short: y.short}, {fallbackLabel: true}), no: !!no, note, info: [freeCards(h), h ? leaseText(h) : ""].filter(Boolean).join(" · ")};
  });
}
// 一台主机那一行的两个按钮（项目抽屉「主机与队列」）：「换到其他主机」（只有一台能去时直接写它的名字；一台都不能去时置灰、悬停说原因）、「不用这台」（这项目在这台有任务在跑时置灰，服务端再查一次）
function regHostBtns(x, qs, p) {
  if (!canWrite(p.id)) return "";
  const id = `${x.host}\n${p.id}`, to = regTo(x, p.id), ok = to.filter(opt => !opt.no), from = esc(regHost(x.host)), who = esc(pname(p.id)), n = qs.length;
  const run = qs.reduce((a, q) => a + (regLeft(x, q, p).run || 0), 0), gp = qs.filter(q => regGpus(q)).length;
  const da = `data-h="${esc(x.host)}" data-p="${esc(p.id)}"`;
  const b = (act, text, hint, dis) => `<button class="btn mini-btn" data-reg="${act}" ${da} ${dis ? "disabled" : ""} ${tip(hint)}>${text}</button>`;
  const go = (act, text) => `<button class="btn pri" data-reg="${act}" ${da} ${POP?.busy ? "disabled" : ""}>${esc(POP?.busy ? t("member.proj_working") : text)}</button>`;
  const err = () => POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "";
  const open = popIs("rmv", id), tgt = open && to.find(opt => opt.id === POP.to), tn = tgt ? `<b>${esc(tgt.name)}</b>` : esc(t("member.proj_reg_chosen_host"));
  const why = x.standalone ? t("member.proj_reg_mv_standalone")
    : !to.length ? t("member.proj_reg_mv_none") : t("member.proj_reg_mv_blocked", {list: to.map(opt => t("member.proj_reg_mv_blocked_item", {name: opt.name, note: opt.note})).join(t("member.proj_list_sep"))});
  const hasJoint = qs.some(q => !!q.joint);
  const mvBtn = hasJoint ? "" : (ok.length ? b("mv", ok.length === 1 ? esc(t("member.proj_reg_mv_one", {host: ok[0].name})) : esc(t("member.proj_reg_mv_other")), t("member.proj_reg_mv_tip", {n}), false) : b("mv", esc(t("member.proj_reg_mv_other")), why, true));
  const pick = to.length > 1 ? `<div class="rg-tos">${to.map(opt => `<label class="rg-to${opt.no ? " mut" : ""}"><input type="radio" name="regto" data-regto="${esc(opt.id)}"${POP?.to === opt.id ? " checked" : ""}${opt.no ? " disabled" : ""}>`
    + `<b>${esc(opt.name)}</b><span class="sm mut">${esc([opt.info, opt.note].filter(Boolean).join(" · "))}</span></label>`).join("")}</div>` : tgt?.info || tgt?.note ? `<div class="sm mut">${esc([tgt.info, tgt.note].filter(Boolean).join(" · "))}</div>` : "";
  const mvNote = to.length > 1 ? t("member.proj_reg_mv_note_pick", {who: `<b>${who}</b>`, from: `<b>${from}</b>`, n}) : t("member.proj_reg_mv_note_to", {who: `<b>${who}</b>`, from: `<b>${from}</b>`, n, to: tn});
  const mvSub = [run ? t("member.proj_reg_mv_run", {from, run, to: tn}) : t("member.proj_reg_mv_pending", {to: tn}), gp ? t("member.proj_reg_mv_gpus", {n: gp, from}) : "",
    t("member.proj_reg_mv_stop_notify")].filter(Boolean).join(t("member.proj_sent_sep"));
  const mv = mvBtn ? popConfirm(mvBtn, open, !open ? "" :
    `<div class="rn-note">${mvNote}</div>${pick}<div class="sm mut">${mvSub}${t("member.proj_sent_end")}</div>${err()}`, go("mvgo", t("member.proj_reg_mv_go")), true) : "";
  const proxyRm = !x.standalone && x.state === "active" && x.stale;
  const blocking = proxyRm
    ? qs.reduce((a, q) => a + (regLeft(x, q, p, {liveOnly: true}).run || 0), 0) : run;
  const pool = x.state === "pool", dom = x.host === DOMAIN_ID, rmText = t(dom ? "member.proj_reg_rm_shared" : pool ? "member.proj_reg_rm_pool" : "member.proj_reg_rm_host");
  const rmNote = dom ? t("member.proj_reg_rm_note_dom", {who: `<b>${who}</b>`, n})
    : pool ? t("member.proj_reg_rm_note_pool", {who: `<b>${who}</b>`, n})
    : t("member.proj_reg_rm_note_host", {from: `<b>${from}</b>`, who: `<b>${who}</b>`, n, proxy: proxyRm ? t("member.proj_reg_rm_proxy_stale") : x.state === "active" ? "" : t("member.proj_reg_rm_proxy")});
  const rmTip = blocking ? t("member.proj_reg_rm_busy_tip", {n: blocking}) : hasJoint ? t("member.proj_reg_joint_rm_tip") : t("member.proj_reg_rm_tip", {from: regHost(x.host), n});
  const rm = !canUseHost(x.host) ? "" : popConfirm(b("rm", esc(rmText), rmTip, !!blocking), popIs("rrm", id), !popIs("rrm", id) ? "" :
    `<div class="rn-note">${rmNote}</div><div class="sm mut">${esc(t("member.proj_reg_rm_keep"))}</div>${err()}`, go("rmgo", rmText));
  return `<div class="rg-b">${mv}${rm}</div>`;
}
async function regPost(act, body) {
  const r = await postJSON(`reg/${act}`, body);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
  RMSG = j.msg; setTimeout(() => { RMSG = null; render(false); }, 60000);
}
function formatParReceipt(j, jobs) {
  const parts = [];
  if (j.old_par != null && j.par != null && j.old_par !== j.par) {
    parts.push(t("member.proj_reg_par_chg_par", {old: j.old_par, val: j.par}));
  } else if (j.par != null) {
    parts.push(t("member.proj_reg_par_set_par", {val: j.par}));
  }
  const hadPh = j.old_per_host != null, hasPh = j.per_host != null;
  if (hadPh || hasPh) {
    parts.push(t("member.proj_reg_par_chg_ph", {
      old: hadPh ? j.old_per_host : t("member.proj_reg_par_none"),
      val: hasPh ? j.per_host : t("member.proj_reg_par_none"),
    }));
  }
  return t("member.proj_reg_par_ok", {jobs, summary: parts.join(" · ")});
}
const RG_OPEN = new Set();                                // 用户或弹窗展开的「展开 N 条」清单分组，重绘时不自动闭合
function regActOpenKey(x, pid) { return `${x.host}|${pid}`; }
async function regAct(act, d) {
  if (act === "adopt") return adoptGo(d.h);
  const m = regMine(d.h, d.p);
  if (!m?.qs.length || !canWrite(d.p)) return;
  if ((act === "rm" || act === "rmgo" || act === "par" || act === "pargo") && !canUseHost(d.h)) return;
  const {x, qs} = m, P = POP;
  if (act === "par" || act === "pargo") {
    const p = D.projects.find(item => item.id === d.p);
    const q = qs.find(item => _sameQueueEntry(item, d.root, d.jobs));
    if (!p || !q) return;
    const id = regId(x, q), L = regLeft(x, q, p), lim = queueLimitsOf(x, q, L.ln);
    if (act === "par") {
      RG_OPEN.add(regActOpenKey(x, d.p));
      popToggle("rpar", id, {
        par: lim.par != null ? String(lim.par) : "",
        perHost: lim.perHost != null ? String(lim.perHost) : "",
        origPar: lim.par,
        origPerHost: lim.perHost,
        busy: false,
        err: null,
      });
      return render(false);
    }
    if (!P || P.k !== "rpar" || P.id !== id || P.busy) return;
    const body = {project: d.p, host: x.host, jobs: q.jobs};
    if (q.root) body.root = q.root;
    const rawPar = String(P.par ?? "").trim(), origParStr = P.origPar != null ? String(P.origPar) : "";
    if (rawPar !== origParStr && rawPar !== "") {
      const ckPar = parseQueueParInput(rawPar, {allowZero: false, allowEmpty: false});
      if (!ckPar.ok) { P.err = ckPar.err; return render(false); }
      body.par = ckPar.value;
    }
    const rawPh = String(P.perHost ?? "").trim(), origPhStr = P.origPerHost != null ? String(P.origPerHost) : "";
    if (rawPh !== origPhStr && rawPh !== "") {
      const ckPh = parseQueueParInput(rawPh, {allowZero: true, allowEmpty: false});
      if (!ckPh.ok) { P.err = ckPh.err; return render(false); }
      body.per_host = ckPh.value;
    }
    if (!("par" in body) && !("per_host" in body)) {
      P.err = t("member.proj_reg_par_noop"); return render(false);
    }
    P.busy = true; P.err = null; render(false);
    try {
      const r = await postJSON("api/queue/par", body);
      const j = await r.json().catch(() => ({}));
      if (!r.ok || j.error || j.ok !== true) throw new Error(j.error || (j.out || "").trim() || ("HTTP " + r.status));
      if (Object.prototype.hasOwnProperty.call(j, "per_host")) {
        q.per_host = j.per_host ?? null;
        if (lim.sq) lim.sq.per_host = j.per_host ?? null;
        if (L.ln) L.ln.per_host = j.per_host ?? null;
      }
      if (Object.prototype.hasOwnProperty.call(j, "par") && j.par != null) {
        if (lim.sq) lim.sq.par = j.par;
        if (L.ln) L.ln.par = j.par;
      }
      RMSG = formatParReceipt(j, q.jobs);
      setTimeout(() => { RMSG = null; render(false); }, 60000);
      POP = null;
      render(false);
      return collectNow(true, d.p);
    } catch (e) {
      if (POP && POP.k === "rpar" && POP.id === id) { POP.busy = false; POP.err = e.message || String(e); }
      return render(false);
    }
  }
  const id = `${x.host}\n${d.p}`;
  if (act === "mv") popToggle("rmv", id, {to: regTo(x, d.p).find(t => !t.no)?.id});
  else if (act === "rm") popToggle("rrm", id);
  else {
    if (!P) return;
    if (act === "mvgo" && !regTo(x, d.p).some(t => t.id === P.to && !t.no)) {
      P.err = t("member.proj_reg_pick_target"); return render(false);
    }
    P.busy = true; P.err = null; render(false);
    try {
      await regPost(act === "mvgo" ? "move" : "rm", act === "mvgo" ? {to: P.to, items: qs.map(q => regItem(x, q))}
        : {host: x.host, home: x.home, project: d.p, items: qs.map(q => ({root: q.root, jobs: q.jobs}))});
      POP = null;
      return collectNow(true, d.p);
    } catch (e) { if (POP) { POP.busy = false; POP.err = e.message || String(e); } }
  }
  render(false);
}
const regMsg = () => RMSG ? `<div class="rn-state">${esc(RMSG)}</div>` : "";
// 「接上原来的项目」（主机页，#71 问题 2）：这台在用、worker 状态里一条登记都没有，同一 worker 目录下有已归还（或主机清单里已没有）的主机留着登记时出现。
// 上一台（同一个池里最近归还的自用主机，regs 里这台的 prev，即给自己开回来时沿用端口的那台）排第一，别的折叠；按项目分组，有没跑完的默认勾上，
// 借来的主机只能勾“只给谁用”里的项目。勾选记在 ADOPT（换了主机就重来）
let ADOPT = null;                                         // {host, sel: {登记 id: 勾没勾}, busy, err}
function adoptSrc(h) {
  if (isEphemeralHost(h) || h.pool_exclusive || isOtherMemberAuto(h)) return null;
  const me = regOf(h.id);
  if (!canWrite() || !me || me.standalone || h.standalone || me.state !== "active" || me.stale || !Array.isArray(me.queues) || me.queues.length || !h.status) return null;
  const src = D.regs.filter(x => !x.standalone && (x.state === "returned" || x.state === "unlisted") && nrm(x.home) === nrm(me.home) && (x.queues || []).some(q => q.project));
  return src.length ? {me, src: [...src.filter(x => x.host === me.prev), ...src.filter(x => x.host !== me.prev)]} : null;
}
function adoptCard(h) {
  const A = adoptSrc(h);
  if (!A) return "";
  if (ADOPT?.host !== h.id) ADOPT = {host: h.id, sel: {}};
  const only = h.borrow?.for?.length ? h.borrow.for : null;
  const row = (x, q) => {
    const id = regId(x, q), L = regLeft(x, q, D.projects.find(p => p.id === q.project));
    const bNo = only && !only.includes(q.project), sNo = !projAllowsHost(q.project, h.id), no = bNo || sNo;
    const why = bNo ? t("member.proj_borrow_only_this", {list: only.join(t("member.proj_list_sep"))}) : sNo ? t("member.proj_adopt_out_of_scope") : "";
    if (!(id in ADOPT.sel)) ADOPT.sel[id] = !no && L.left > 0;
    return `<label class="rg-row ad-row${no ? " mut" : ""}" ${why ? tip(why) : ""}><input type="checkbox" data-adopt="${esc(id)}"${ADOPT.sel[id] && !no ? " checked" : ""}${no ? " disabled" : ""}>
      <span class="rq"><code>${esc(nrm(q.root))}/<b>${esc(q.jobs)}</b></code></span><span class="rs">${regState(L)}</span></label>`;
  };
  const host = x => {
    const by = {};
    for (const q of x.queues || []) if (q.project) (by[q.project] ||= []).push(q);
    return Object.entries(by).map(([pid, qs]) => `<div class="ad-p"><div class="sm">${projName(pid, {always: true})}</div>${qs.map(q => row(x, q)).join("")}</div>`).join("");
  };
  const head = x => `<b>${esc(x.label || x.host)}</b>${x.returned ? esc(t("member.proj_adopt_returned_at", {at: ts(x.returned)})) : x.state === "unlisted" ? esc(t("member.proj_adopt_unlisted")) : ""}`;
  const [first, ...rest] = A.src, prev = first.host === A.me.prev;
  const top = host(first), more = rest.map(x => `<div class="sm ad-h">${head(x)}</div>${host(x)}`).join("");    // 先画行：没动过的勾选在这里取缺省
  const picked = A.src.flatMap(x => (x.queues || []).filter(q => q.project && ADOPT.sel[regId(x, q)] && !(only && !only.includes(q.project)) && projAllowsHost(q.project, h.id)));
  const nq = xs => xs.reduce((a, x) => a + (x.queues || []).filter(q => q.project).length, 0);
  const adoptLead = prev ? t("member.proj_adopt_prev", {host: head(first)}) : t("member.proj_adopt_other", {host: head(first)});
  const adoptGoLbl = ADOPT.busy ? t("member.proj_adopt_moving") : picked.length ? t("member.proj_adopt_move_n", {n: picked.length}) : t("member.proj_adopt_move");
  return `<div class="card adopt"><div class="chd wrap"><b>${esc(t("member.proj_adopt_title"))}</b><span class="sm mut">${esc(t("member.proj_adopt_sub"))}</span></div>
    <div class="sm">${adoptLead}</div>${top}
    ${rest.length ? `<details class="dfold"${rest.some(x => (x.queues || []).some(q => ADOPT.sel[regId(x, q)])) ? " open" : ""}><summary class="sm">${esc(t("member.proj_adopt_more", {n: nq(rest)}))}</summary>${more}</details>` : ""}
    ${ADOPT.err ? `<div class="rn-err">${esc(ADOPT.err)}</div>` : ""}${regMsg()}
    <div class="rn"><button class="btn pri" data-reg="adopt" data-h="${esc(h.id)}" ${!picked.length || ADOPT.busy ? "disabled" : ""}>${esc(adoptGoLbl)}</button>
    <span class="sm mut">${esc(t("member.proj_adopt_note", {when: t(h.worker_up ? "member.proj_adopt_when_next" : "member.proj_adopt_when_up")}))}</span></div></div>`;
}
// 平台操作“换给自己”“开机”做完的那句结果后面：这台还没有登记、上一台（regs 的 prev）留着登记时，提示到主机页接上
function adoptHint(hid) {
  const me = regOf(hid), pv = me?.prev && regOf(me.prev);
  const n = (pv?.queues || []).filter(q => q.project).length;
  return me && Array.isArray(me.queues) && !me.queues.length && n ? t("member.proj_adopt_hint", {host: esc(pv.label || pv.host), n, link: `<a href="${esc(DH.host(hid))}" data-drw="${esc(DH.host(hid))}">${esc(t("member.proj_adopt_hint_link"))}</a>`}) : "";
}
async function adoptGo(hid) {
  const h = D.hosts.find(e => e.id === hid), A = h && adoptSrc(h), only = h?.borrow?.for?.length ? h.borrow.for : null;
  if (!A || ADOPT?.host !== hid) return;
  const items = A.src.flatMap(x => (x.queues || []).filter(q => q.project && ADOPT.sel[regId(x, q)] && !(only && !only.includes(q.project)) && projAllowsHost(q.project, hid)).map(q => regItem(x, q)));
  if (!items.length) return;
  ADOPT.busy = true; ADOPT.err = null; render(false);
  try { await regPost("move", {to: hid, items}); ADOPT = null; return collectNow(true); }
  catch (e) { ADOPT.busy = false; ADOPT.err = e.message || String(e); }
  render(false);
}
/* 项目级「可用算力」配置（#357，位于「主机与队列」上半区）：
   - 切换「不限」/「指定范围」；指定范围时勾选静态自用/外部主机与共有算力池 pool:<id>（自动跟随池扩缩容/换机）；
   - 下方只读展示由 borrow_for 实时派生的借用中主机（含到期时刻与跳转组内页链接），绝不写入 compute；
   - 已归还/下线主机或已移除算力池放入 stale 温和提示并支持一键清理；保存经 POST /project/compute 写 meta.json 并经 records.tell 通知实验会话。 */
let CSE = Object.create(null), CSMSG = null;              // CSE[pid]：{baseMode, baseSel, mode, sel, busy, err}；CSMSG：{pid, msg}
const csNormPool = s => {
  if (s !== "pool") return s;
  const ps = D.pool?.pools || [];
  return ps.length === 1 ? `pool:${ps[0].id}` : "pool:pool";
};
function csBase(p) {
  const c = p.compute;
  const mode = c?.restricted ? "pick" : "all";
  const sel = new Set(c?.restricted ? (c.configured || []).map(csNormPool) : []);
  return {mode, sel};
}
const csSetEq = (a, b) => a.size === b.size && [...a].every(x => b.has(x));
const csDirty = E => !!E && (E.mode !== E.baseMode || (E.mode === "pick" && !csSetEq(E.sel, E.baseSel)));
function csCur(p) {
  const E = CSE[p.id];
  if (E && !E.busy && !E.err && !csDirty(E)) delete CSE[p.id];
  return CSE[p.id] || null;
}
function csEdit(p) {
  if (!CSE[p.id]) {
    const b = csBase(p);
    CSE[p.id] = {baseMode: b.mode, baseSel: new Set(b.sel), mode: b.mode, sel: new Set(b.sel), busy: false, err: null};
  }
  return CSE[p.id];
}
function csStaticOpts() {
  return (D.hosts || []).filter(h => !isEphemeralHost(h) && !h.pool_exclusive && !(h.borrow && !h.borrow.swap) && !isOtherMemberAuto(h) && (!LIVE || canUseHost(h.id)));
}
function csPoolOpts() {
  return (D.pool?.pools || []).filter(pl => !LIVE || canUseHost(pl.host_id || `pool:${pl.id}`));
}
function csColabPoolOpts() {
  return (D.colab_pools || []).filter(cp => cp && typeof cp.pool_id === "string");
}
function csBorrowed(p) {
  const ids = new Set(p.compute?.borrowed_hosts || []);
  const out = [];
  for (const h of D.hosts || []) {
    if (!h.borrow || h.borrow.swap) continue;
    const hit = ids.has(h.id) || (!h.borrow.for?.length || h.borrow.for.includes(p.id));
    if (hit) out.push(h);
  }
  return out;
}
// 本项目在线临时实例（#690 S9 + Q13）：只读展示，不写入 compute 配置，不计入组内份额
function csEphemerals(p) {
  return (D.hosts || []).filter(h => isEphemeralHost(h) && h.worker_up && h.project === p.id);
}
function projComputeSec(p) {
  const write = canWrite(p.id), dis = write ? "" : " disabled";
  const E = csCur(p), b = csBase(p);
  const mode = E ? E.mode : b.mode, sel = E ? E.sel : b.sel, dirty = csDirty(E);
  const statics = csStaticOpts(), pools = csPoolOpts(), colabPools = csColabPoolOpts(), borrowed = csBorrowed(p), ephs = csEphemerals(p);
  const knownKeys = new Set([...statics.map(h => h.id), ...pools.map(pl => `pool:${pl.id}`), ...colabPools.map(cp => cp.pool_id)]);
  const regHosts = new Set((D.regs || []).filter(x => (x.queues || []).some(q => q.project === p.id)).map(x => x.host));
  const stale = mode === "pick" ? [...sel].filter(k => !knownKeys.has(k)) : [];
  const badge = mode === "all" ? `<span class="badge b-ok">${esc(t("member.proj_cs_all"))}</span>`
    : `<span class="badge b-acc">${esc(t("member.proj_cs_pick_n", {n: sel.size - stale.length}))}</span>`;
  const help = t("member.proj_cs_help");
  const da = `data-p="${esc(p.id)}"`;
  const modeBar = write
    ? `<div class="cs-mode" role="radiogroup" aria-label="${esc(t("member.proj_cs_mode_aria"))}">`
      + `<label class="${mode === "all" ? "on" : ""}"><input type="radio" name="csmode-${esc(p.id)}" value="all" data-csmode ${da}${mode === "all" ? " checked" : ""}${E?.busy ? " disabled" : ""}>${esc(t("member.proj_cs_all"))}</label>`
      + `<label class="${mode === "pick" ? "on" : ""}"><input type="radio" name="csmode-${esc(p.id)}" value="pick" data-csmode ${da}${mode === "pick" ? " checked" : ""}${E?.busy ? " disabled" : ""}>${esc(t("member.proj_cs_pick"))}</label></div>`
    : "";
  let pickHtml = "";
  if (mode === "all") {
    const sum = [statics.length ? t("member.proj_cs_sum_static", {n: statics.length}) : "", pools.length ? t("member.proj_cs_sum_pool", {n: pools.length}) : "", colabPools.length ? t("member.proj_cs_sum_colab", {n: colabPools.length}) : ""].filter(Boolean).join(" · ") || t("member.proj_cs_sum_none");
    pickHtml = `<div class="sm mut">${esc(t("member.proj_cs_inherit", {sum}))}</div>`;
  } else {
    const hostRows = statics.map(h => {
      const ck = sel.has(h.id);
      const hTags = hostTags(h, {compact: true});
      const tags = [hTags, regHosts.has(h.id) ? `<span class="chip">${esc(t("member.proj_cs_registered"))}</span>` : ""].filter(Boolean).join(" ");
      const info = [freeCards(h), expiryOf(h)?.text || "", !h.worker_up ? wkDownWord(h) : ""].filter(Boolean).join(" · ");
      return `<label class="cs-item${write ? "" : " ro"}"><input type="checkbox" data-csel="${esc(h.id)}" ${da}${ck ? " checked" : ""}${E?.busy ? " disabled" : dis}>`
        + `<b>${esc(hostShort(h))}</b>${tags ? " " + tags : ""}<span class="sp"></span>${info ? `<span class="sm mut nw">${esc(info)}</span>` : ""}</label>`;
    }).join("");
    const poolRows = pools.map(pl => {
      const ref = `pool:${pl.id}`, ck = sel.has(ref), n = (pl.hosts || []).length;
      const modeTag = pl.exclusive === false ? `<span class="badge b-mute">${esc(t("member.proj_cs_pool_open"))}</span>` : `<span class="badge b-acc">${esc(t("member.proj_cs_pool_excl"))}</span>`;
      const info = t("member.proj_cs_pool_info", {n, free: pl.free_gpus ?? 0, total: pl.gpus ?? 0});
      return `<label class="cs-item${write ? "" : " ro"}" ${tip(t("member.proj_cs_pool_tip"))}><input type="checkbox" data-csel="${esc(ref)}" ${da}${ck ? " checked" : ""}${E?.busy ? " disabled" : dis}>`
        + `<b>${esc(pl.label || pl.id)}</b> <code>${esc(ref)}</code> ${modeTag}<span class="sp"></span><span class="sm mut nw">${esc(info)}</span></label>`;
    }).join("");
    const colabPoolRows = colabPools.map(cp => {
      const ref = cp.pool_id, ck = sel.has(ref);
      const modeTag = cp.shared ? `<span class="badge b-acc">${esc(t("member.proj_cs_colab_shared", {n: cp.members?.length || 1}))}</span>` : `<span class="badge b-mute">${esc(t("member.proj_cs_colab_personal"))}</span>`;
      const effCap = colabEffectiveCap(cp);
      const info = t("member.proj_cs_colab_info", {cap: effCap, queued: cp.job_counts?.queued || 0});
      return `<label class="cs-item${write ? "" : " ro"}" ${tip(t("member.proj_cs_colab_tip"))}><input type="checkbox" data-csel="${esc(ref)}" ${da}${ck ? " checked" : ""}${E?.busy ? " disabled" : dis}>`
        + `<b>${esc(cp.label || ref)}</b> <code>${esc(ref)}</code> ${modeTag}<span class="sp"></span><span class="sm mut nw">${esc(info)}</span></label>`;
    }).join("");
    pickHtml = (statics.length ? `<div class="cs-grp"><div class="cs-glbl">${esc(t("member.proj_cs_grp_static"))}</div>${hostRows}</div>` : "")
      + (pools.length ? `<div class="cs-grp"><div class="cs-glbl">${esc(t("member.proj_cs_grp_pool"))}</div>${poolRows}</div>` : "")
      + (colabPools.length ? `<div class="cs-grp"><div class="cs-glbl">${esc(t("member.proj_cs_grp_colab"))}</div>${colabPoolRows}</div>` : "")
      + (!statics.length && !pools.length && !colabPools.length ? `<div class="sm mut">${esc(t("member.proj_cs_pick_none"))}</div>` : "");
    if (stale.length) {
      pickHtml += `<div class="cs-stale"><span>${t("member.proj_cs_stale", {list: stale.map(x => `<code>${esc(x)}</code>`).join(t("member.proj_list_sep"))})}</span>`
        + (write ? `<button class="btn mini-btn" data-cs="clear-stale" ${da}${E?.busy ? " disabled" : ""}>${esc(t("member.proj_cs_clear_stale"))}</button>` : "") + `</div>`;
    }
  }
  const borHtml = borrowed.length
    ? `<div class="cs-bor"><div class="cs-glbl">${esc(t("member.proj_cs_bor_title"))}</div>${borrowed.map(h => {
        const b = h.borrow || {};
        const due = b.until ? t("member.proj_cs_bor_due", {at: ts(b.until)}) : h.lease_end ? t("member.proj_cs_bor_lease", {at: ts(h.lease_end)}) : t("member.proj_cs_bor_no_due");
        const sx = LIVE ? srvForHost(h) : null;
        const link = sx ? `<a href="${esc(DH.srv(sx.id))}" data-drw="${esc(DH.srv(sx.id))}">${esc(t("member.proj_cs_bor_srv_link"))}</a>`
          : LIVE && ME?.admin ? `<a href="#/hosts/scm">${esc(t("member.proj_cs_bor_scm_link"))}</a>` : "";
        const dh = DH.host(h.id);
        return `<div class="cs-brow"><a href="${esc(dh)}" data-drw="${esc(dh)}"><b>${esc(hostShort(h))}</b></a>`
          + `<span class="badge b-acc" ${tip(t("member.proj_cs_bor_tip"))}>${esc(t("member.proj_cs_bor_auto"))}</span>`
          + `<span class="sm mut">${esc(t("member.proj_cs_bor_who", {holder: b.holder || "?"}))} · ${esc(due)}</span><span class="sp"></span>${link}</div>`;
      }).join("")}</div>` : "";
  const ephHtml = ephs.length
    ? `<div class="cs-bor cs-eph"><div class="cs-glbl">${esc(t("member.proj_cs_eph_title"))}</div>${ephs.map(h => {
        const ex = expiryHtml(h), rt = ephemeralRateText(h);
        const dh = DH.host(h.id);
        return `<div class="cs-brow"><a href="${esc(dh)}" data-drw="${esc(dh)}"><b>${esc(h.label || h.id)}</b></a>`
          + `${hostStateBadge(h, D.generated, {compact: true})} ${hostTags(h, {compact: true})}`
          + `<span class="sm mut">${esc(ephemeralSpec(h))}${rt ? ` · ${esc(rt)}` : ""}${ex ? ` · ${ex}` : ""}</span></div>`;
      }).join("")}</div>` : "";
  const msgHtml = CSMSG?.pid === p.id ? `<div class="rn-state">${esc(CSMSG.msg)}</div>` : "";
  const saveSummary = mode === "all" ? t("member.proj_cs_save_all") : t("member.proj_cs_save_pick", {n: sel.size - stale.length}) + (stale.length ? t("member.proj_cs_save_stale", {n: stale.length}) : "");
  const saveHtml = write && (dirty || E?.err)
    ? `<div class="cs-save"><span class="sm mut">${esc(saveSummary)}</span><span class="sp"></span>`
      + `<button class="btn" data-cs="reset" ${da}${E?.busy ? " disabled" : ""}>${esc(t("member.proj_undo"))}</button>`
      + `<button class="btn pri" data-cs="save" ${da}${E?.busy ? " disabled" : ""}>${esc(E?.busy ? t("member.proj_saving") : t("member.proj_cs_save_btn"))}</button>`
      + (E?.err ? `<div class="rn-err" style="flex-basis:100%">${esc(E.err)}</div>` : "") + `</div>`
    : "";
  return `<div class="cs-box" id="csbox-${esc(p.id)}"><div class="cs-hd"><b>${esc(t("member.proj_cs_title"))}</b>${badge}<span class="ii" ${tip(help)}>ⓘ</span></div>${msgHtml}${modeBar}${pickHtml}${borHtml}${ephHtml}${saveHtml}</div>`;
}
function csInput(t) {
  const pid = t.dataset.p, p = D.projects.find(x => x.id === pid);
  if (!p || !canWrite(pid)) return;
  const E = csEdit(p);
  if (E.busy) return;
  E.err = null;
  if (t.checked) E.sel.add(t.dataset.csel);
  else E.sel.delete(t.dataset.csel);
  render(false);
}
async function csAct(act, pid) {
  const p = D.projects.find(x => x.id === pid);
  if (!p || !canWrite(pid)) return;
  if (act === "reset") { delete CSE[pid]; return render(false); }
  const E = csEdit(p);
  if (E.busy) return;
  E.err = null;
  if (act.startsWith("mode:")) {
    E.mode = act.slice(5) === "pick" ? "pick" : "all";
    return render(false);
  }
  if (act === "clear-stale") {
    const known = new Set([...csStaticOpts().map(h => h.id), ...csPoolOpts().map(pl => `pool:${pl.id}`), ...csColabPoolOpts().map(cp => cp.pool_id)]);
    for (const k of [...E.sel]) if (!known.has(k)) E.sel.delete(k);
    return render(false);
  }
  if (act === "save") {
    const payload = E.mode === "all" ? null : [...E.sel];
    E.busy = true; render(false);
    try {
      const r = await postJSON("project/compute", {project: pid, compute: payload});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      delete CSE[pid];
      if (j.compute) p.compute = j.compute;
      const cur = CSMSG = {pid, msg: j.msg || t("member.proj_cs_saved")};
      setTimeout(() => { if (CSMSG === cur) { CSMSG = null; render(false); } }, 60000);
      return collectNow(true, pid);
    } catch (e) { if (CSE[pid] === E) { E.busy = false; E.err = e.message || String(e); } }
  }
  render(false);
}
/* 清单新建/登记表单（统一算力池入口，内嵌于项目「管理 → 主机与队列」，不另造重复抽屉）：
   - 严格以后端 pool_auto（none/single/joint/choose/upgrade）决定默认选项，严禁由 joint_groups 数量反推默认选盘；
   - single/joint 默认「自动分配」提交 host:"pool"（不传 pools）；choose/upgrade/旧快照不预选第一块盘；
   - 跨共享盘按 pool_groups 每块盘提供统一选项，提交组内任一 pool:<id> 覆盖该盘全部有权池（含 pool:pool）；
   - 指定多池提交 host:"domain"+pools；worker/add 显式核查 rc === 0。 */
const QN = Object.create(null);
const QN_AUTO_MODES = new Set(["none", "single", "joint", "choose", "upgrade"]);
function normPoolGroups(raw, minLen = 1) {
  if (!Array.isArray(raw)) return [];
  const out = [];
  for (const g of raw) {
    if (!Array.isArray(g)) continue;
    const ids = [...new Set(g.map(x => String(x || "").trim()).filter(Boolean))];
    if (ids.length >= minLen) out.push(ids);
  }
  return out;
}
function projJointGroups(p) {
  return normPoolGroups(p?.compute?.joint_groups, 2);
}
function projPoolMeta(p) {
  const c = p?.compute;
  const hasGroups = Array.isArray(c?.pool_groups);
  const poolGroups = hasGroups ? normPoolGroups(c.pool_groups, 1) : [];
  const jointGroups = projJointGroups(p);
  const rawAuto = typeof c?.pool_auto === "string" ? c.pool_auto : "";
  const poolAuto = QN_AUTO_MODES.has(rawAuto) ? rawAuto : "stale";
  const canAuto = poolAuto === "single" || poolAuto === "joint";
  const driveGroups = hasGroups ? poolGroups : [];
  const hasDriveChoice = driveGroups.length > 1;
  const hasMultiCandidate = jointGroups.length > 0 || poolGroups.some(g => g.length >= 2);
  return {poolAuto, canAuto, hasGroups, poolGroups, driveGroups, jointGroups, hasDriveChoice, hasMultiCandidate};
}
function qnClearMsg(st) {
  st.err = null; st.msg = null; st.msgOut = ""; st.msgHint = ""; st.msgState = "";
}
function qnNeedModeErr(poolAuto) {
  if (poolAuto === "choose") return t("member.proj_qn_choose_need");
  if (poolAuto === "upgrade") return t("member.proj_qn_upgrade_need");
  if (poolAuto === "stale") return t("member.proj_qn_stale_need");
  return t("member.proj_qn_auto_none");
}
function qnAutoDisabledTip(poolAuto) {
  if (poolAuto === "choose") return t("member.proj_qn_auto_choose_tip");
  if (poolAuto === "upgrade") return t("member.proj_qn_auto_upgrade_tip");
  if (poolAuto === "stale") return t("member.proj_qn_auto_stale_tip");
  return t("member.proj_qn_auto_none");
}
function qnGroupKey(group) {
  return [...new Set((group || []).map(x => String(x || "").trim()).filter(Boolean))]
    .sort().map(encodeURIComponent).join(",");
}
function qnFindGroupIdx(groups, savedPools) {
  if (!Array.isArray(savedPools) || !savedPools.length || !Array.isArray(groups) || !groups.length) return -1;
  const savedKey = qnGroupKey(savedPools);
  if (!savedKey) return -1;
  const exact = [];
  for (let i = 0; i < groups.length; i++) if (qnGroupKey(groups[i]) === savedKey) exact.push(i);
  if (exact.length === 1) return exact[0];
  if (exact.length > 1) return -1;
  const savedSet = new Set(savedPools);
  const overlap = [];
  for (let i = 0; i < groups.length; i++) if (groups[i].some(id => savedSet.has(id))) overlap.push(i);
  return overlap.length === 1 ? overlap[0] : -1;
}
function qnFindUniqueKeyIdx(groups, key) {
  if (!key || !Array.isArray(groups)) return -1;
  let hit = -1;
  for (let i = 0; i < groups.length; i++) {
    if (qnGroupKey(groups[i]) !== key) continue;
    if (hit >= 0) return -1;
    hit = i;
  }
  return hit;
}
function qnEnsure(p) {
  const pid = p.id, meta = projPoolMeta(p);
  const {poolAuto, canAuto, driveGroups, jointGroups, hasDriveChoice} = meta;
  let st = QN[pid];
  if (!st) {
    st = QN[pid] = {
      open: false, poolAuto, mode: canAuto ? "auto" : "", act: "new",
      groupPools: [], sel: new Set(), drivePools: [],
      jobs: "", root: "", par: "1", perHost: "", envFrom: "", stop: "boundary",
      busy: false, err: null, msg: null, msgOut: "", msgHint: "", msgState: "",
      lastEntry: "", lastJoint: "", lastPools: [],
    };
  }
  // 快照更新导致 pool_auto 变化时收敛失效的自动选项，避免继续提交过期的 pool 入口。
  if (st.poolAuto !== poolAuto) {
    const wasCanAuto = st.poolAuto === "single" || st.poolAuto === "joint";
    st.poolAuto = poolAuto;
    if (!canAuto && st.mode === "auto") st.mode = "";
    else if (canAuto && !wasCanAuto && !st.mode) st.mode = "auto";
  }
  if (st.mode === "auto" && !canAuto) st.mode = "";
  if (st.mode === "drive" && !hasDriveChoice) st.mode = canAuto ? "auto" : "";
  if (st.mode === "joint" && !jointGroups.length) st.mode = "";
  // 按稳定成员集合重新定位联合组与共享盘，避免轮询重排或撤权时沿用旧下标漂移到其他盘/组。
  const groupIdx = qnFindGroupIdx(jointGroups, st.groupPools);
  if (groupIdx < 0) {
    st.groupPools = [];
    if (st.sel.size) st.sel.clear();
  } else {
    st.groupPools = [...jointGroups[groupIdx]];
    const allowed = new Set(st.groupPools);
    for (const id of [...st.sel]) if (!allowed.has(id)) st.sel.delete(id);
  }
  const driveIdx = hasDriveChoice ? qnFindGroupIdx(driveGroups, st.drivePools) : -1;
  if (driveIdx < 0) st.drivePools = [];
  else st.drivePools = [...driveGroups[driveIdx]];
  return {st, meta, groups: jointGroups, drives: driveGroups, groupIdx, driveIdx};
}
function qnSelectedPools(st, meta, groups) {
  if (st.mode === "auto") return meta.poolGroups[0] || groups[0] || [];
  if (st.mode === "drive") {
    const idx = qnFindGroupIdx(meta.driveGroups, st.drivePools);
    return idx >= 0 ? (meta.driveGroups[idx] || []) : [];
  }
  if (st.mode === "joint") {
    const idx = qnFindGroupIdx(groups, st.groupPools);
    if (idx < 0) return [];
    const g = groups[idx] || [];
    return [...st.sel].filter(id => g.includes(id));
  }
  return [];
}
function qnPerHostCap(st, meta, groups) {
  const pids = qnSelectedPools(st, meta, groups);
  if (!pids.length) return {ready: true, unsupported: false, unknown: true, missing: [], warn: ""};
  const cands = (D.hosts || []).filter(h => !h.returned && pids.includes(h.pool_id));
  return queuePerHostCapCheck(cands);
}
function qnPerHostFieldHtml(st, cap, da, dis, isAdd) {
  const phCk = parseQueueParInput(st.perHost, {allowZero: true, allowEmpty: true});
  const phBad = !phCk.ok;
  const showWarn = !cap.ready && String(st.perHost ?? "").trim() !== "0";
  return `<label class="qn-fld"><span class="sm mut">${esc(t("common.per_host_lbl"))}</span>`
    + `<input type="number" min="0" max="${QUEUE_PAR_MAX}" step="1" class="ain" data-qnf="perHost" ${da} value="${esc(st.perHost)}" placeholder="${esc(t(isAdd ? "member.proj_reg_par_ph" : "common.per_host_ph"))}"${dis}></label>`
    + `<div class="sm mut qn-note">${esc(t(isAdd ? "common.per_host_hint" : "common.per_host_hint_new", {max: QUEUE_PAR_MAX}))}</div>`
    + (phBad ? `<div class="sm qn-warn qn-note">${esc(phCk.err)}</div>` : "")
    + (showWarn ? `<div class="sm qn-warn qn-note" data-per-host-warn="1">${esc(cap.warn)}</div>` : "");
}
function qnCommonNewBody(p, st, parNum, perHostVal, extra = {}) {
  const root = String(st.root || "").trim(), envFrom = String(st.envFrom || "").trim();
  const body = {project: p.id, jobs: String(st.jobs || "").trim(), par: parNum, ...extra};
  if (perHostVal !== null) body.per_host = perHostVal;
  if (root) body.root = root;
  if (envFrom) body.env_from = envFrom;
  if (st.stop === "term") body.stop = "term";
  return body;
}
function qnPayload(p) {
  const {st, meta, groups, drives, groupIdx, driveIdx} = qnEnsure(p);
  const jobs = String(st.jobs || "").trim(), root = String(st.root || "").trim();
  if (!jobs) return {err: t("member.proj_qn_jobs_need")};
  if (st.act === "add" && !root) return {err: t("member.proj_qn_root_need")};
  const phCk = parseQueueParInput(st.perHost, {allowZero: true, allowEmpty: true});
  if (!phCk.ok) return {err: phCk.err};
  const perHostVal = phCk.empty ? null : phCk.value;
  const parCk = st.act === "new" ? parseQueueParInput(st.par, {allowZero: false, allowEmpty: false}) : {ok: true, value: 1};
  if (!parCk.ok) return {err: parCk.err};
  const parNum = parCk.value;
  const addExtra = perHostVal !== null ? {per_host: perHostVal} : {};
  if (st.mode === "auto") {
    if (!meta.canAuto) return {err: qnNeedModeErr(meta.poolAuto)};
    if (st.act === "add") {
      return {url: "api/worker/add", body: {host: "pool", project: p.id, args: [root, jobs], ...addExtra}, jobs, act: "add"};
    }
    return {url: "api/queue/new", body: qnCommonNewBody(p, st, parNum, perHostVal, {host: "pool"}), jobs, act: "new"};
  }
  if (st.mode === "joint") {
    if (groupIdx < 0 || groupIdx >= groups.length) return {err: t("member.proj_qn_group_need")};
    const g = groups[groupIdx] || [];
    const picked = [...st.sel].filter(id => g.includes(id));
    if (picked.length < 2) return {err: t("member.proj_qn_pick_need2")};
    if (st.act === "add") {
      return {url: "api/worker/add", body: {host: DOMAIN_ID, project: p.id, args: [root, jobs], pools: picked.join(","), ...addExtra}, jobs, act: "add"};
    }
    return {url: "api/queue/new", body: qnCommonNewBody(p, st, parNum, perHostVal, {host: DOMAIN_ID, pools: picked}), jobs, act: "new"};
  }
  if (st.mode === "drive") {
    if (!meta.hasDriveChoice) return {err: qnNeedModeErr(meta.poolAuto)};
    if (driveIdx < 0 || driveIdx >= drives.length) return {err: t("member.proj_qn_drive_need")};
    const g = drives[driveIdx] || [];
    const lead = String(g[0] || "").trim();
    if (!lead) return {err: t("member.proj_qn_drive_need")};
    const host = lead.startsWith("pool:") ? lead : `pool:${lead}`;
    if (st.act === "add") {
      return {url: "api/worker/add", body: {host, project: p.id, args: [root, jobs], ...addExtra}, jobs, act: "add"};
    }
    return {url: "api/queue/new", body: qnCommonNewBody(p, st, parNum, perHostVal, {host}), jobs, act: "new"};
  }
  return {err: qnNeedModeErr(meta.poolAuto)};
}
function qnPoolLabel(p, id) {
  const txt = poolJobLimitText(p?.compute?.pool_job_limits?.[id]);
  return jointPoolLabel(id, D.pool?.pools) + (txt ? t("member.pool_limit_sfx", {dur: txt}) : "");
}
function qnDriveLabel(p, group) {
  return (group || []).map(id => qnPoolLabel(p, id)).join(t("common.joint_pools_sep"));
}
function qnGroupPillsHtml(p, st, curGroup, da, dis) {
  const pickedN = [...st.sel].filter(id => curGroup.includes(id)).length;
  const ok = pickedN >= 2;
  return {
    canSubmit: ok,
    html: `<div class="qn-pills" role="group" aria-label="${esc(t("member.proj_qn_pick_aria"))}">`
      + curGroup.map(id => `<label class="qn-pill${st.sel.has(id) ? " on" : ""}"><input type="checkbox" data-qn-sel="${esc(id)}" ${da}${st.sel.has(id) ? " checked" : ""}${dis}><span>${esc(qnPoolLabel(p, id))}</span></label>`).join("") + `</div>`
      + `<div class="sm ${ok ? "mut" : "qn-warn"} qn-note">${esc(t(ok ? "member.proj_qn_pick_hint" : "member.proj_qn_pick_need2"))}</div>`,
  };
}
function qnTargetHtml(p, st, meta, da, dis) {
  const {poolAuto, poolGroups, driveGroups, jointGroups} = meta;
  const upgradeNote = poolAuto === "upgrade" ? `<div class="sm mut qn-note">${esc(t("member.proj_qn_upgrade_sub"))}</div>` : "";
  if (st.mode === "auto") {
    if (poolAuto === "joint") {
      const ids = poolGroups[0]?.length ? poolGroups[0] : (jointGroups[0] || []);
      return {canSubmit: true, html: `<div class="sm mut qn-note">${esc(t("member.proj_qn_auto_joint_desc", {pools: qnDriveLabel(p, ids)}))}</div>`};
    }
    return {canSubmit: true, html: `<div class="sm mut qn-note">${esc(t("member.proj_qn_auto_single_desc", {pool: qnDriveLabel(p, poolGroups[0] || [])}))}</div>`};
  }
  if (st.mode === "joint") {
    if (jointGroups.length === 1) {
      const res = qnGroupPillsHtml(p, st, jointGroups[0], da, dis);
      return {canSubmit: res.canSubmit, html: res.html + upgradeNote};
    }
    const groupIdx = qnFindGroupIdx(jointGroups, st.groupPools);
    const grpOpts = jointGroups.map(g => ({
      value: qnGroupKey(g),
      label: t("member.proj_qn_group_name", {pools: jointPoolNames(g, D.pool?.pools).join(t("common.joint_pools_sep"))}),
    }));
    const curVal = groupIdx >= 0 ? (grpOpts[groupIdx]?.value || "") : "";
    const grpCtl = jointGroups.length <= 5
      ? `<div class="seg form-seg qn-seg" role="group" aria-label="${esc(t("member.proj_qn_group_aria"))}">`
        + grpOpts.map(o => `<button type="button" data-qn-act="grp:${esc(o.value)}" ${da} class="${curVal === o.value ? "on" : ""}" aria-pressed="${curVal === o.value ? "true" : "false"}"${dis}>${esc(o.label)}</button>`).join("") + `</div>`
      : filterMenu({
          key: `qn:grp:${p.id}`,
          prefix: t("member.proj_qn_group_prefix"),
          allLabel: groupIdx >= 0 ? (grpOpts[groupIdx]?.label || "") : t("member.proj_qn_group_ph"),
          value: curVal,
          active: false,
          options: grpOpts.map(o => ({value: o.value, label: o.label, search: o.label})),
          open: POP?.k === `menu:fm:qn:grp:${p.id}`,
          ariaLabel: t("member.proj_qn_group_aria"),
          searchPlaceholder: t("member.proj_qn_group_search"),
        });
    if (groupIdx < 0) {
      return {canSubmit: false, html: `<div class="qn-fld"><span class="sm mut">${esc(t("member.proj_qn_group_lbl"))}</span>${grpCtl}</div><div class="sm qn-warn qn-note">${esc(t("member.proj_qn_group_need"))}</div>${upgradeNote}`};
    }
    const res = qnGroupPillsHtml(p, st, jointGroups[groupIdx] || [], da, dis);
    return {canSubmit: res.canSubmit, html: `<div class="qn-fld"><span class="sm mut">${esc(t("member.proj_qn_group_lbl"))}</span>${grpCtl}</div>${res.html}${upgradeNote}`};
  }
  if (st.mode === "drive") {
    const driveIdx = qnFindGroupIdx(driveGroups, st.drivePools);
    const dOpts = driveGroups.map(g => {
      const label = qnDriveLabel(p, g);
      return {value: qnGroupKey(g), label, search: `${label} ${g.join(" ")}`};
    });
    const curVal = driveIdx >= 0 ? (dOpts[driveIdx]?.value || "") : "";
    const dCtl = dOpts.length <= 5
      ? `<div class="qn-pills" role="radiogroup" aria-label="${esc(t("member.proj_qn_drive_lbl"))}">`
        + dOpts.map(o => `<label class="qn-pill${curVal === o.value ? " on" : ""}"><input type="radio" name="qndrive-${esc(p.id)}" value="${esc(o.value)}" data-qn-drive ${da}${curVal === o.value ? " checked" : ""}${dis}><span>${esc(o.label)}</span></label>`).join("") + `</div>`
      : filterMenu({
          key: `qn:drive:${p.id}`,
          prefix: t("member.proj_qn_drive_prefix"),
          allLabel: curVal ? (dOpts[driveIdx]?.label || "") : t("member.proj_qn_drive_ph"),
          value: curVal,
          active: false,
          options: dOpts,
          open: POP?.k === `menu:fm:qn:drive:${p.id}`,
          ariaLabel: t("member.proj_qn_drive_lbl"),
          searchPlaceholder: t("member.proj_qn_drive_search"),
        });
    const ok = !!curVal;
    const picked = ok ? driveGroups[driveIdx] : [];
    const note = ok
      ? `<div class="sm mut qn-note">${esc(picked.length >= 2 ? t("member.proj_qn_auto_joint_desc", {pools: qnDriveLabel(p, picked)}) : t("member.proj_qn_auto_single_desc", {pool: qnDriveLabel(p, picked)}))}</div>`
      : `<div class="sm qn-warn qn-note">${esc(t("member.proj_qn_drive_need"))}</div>`;
    return {canSubmit: ok, html: `<div class="qn-fld"><span class="sm mut">${esc(t("member.proj_qn_drive_lbl"))}</span>${dCtl}</div>${note}${upgradeNote}`};
  }
  return {canSubmit: false, html: `<div class="sm qn-warn qn-note">${esc(qnNeedModeErr(poolAuto))}</div>`};
}
function qnReceiptHtml(st) {
  if (st.err) return `<div class="rn-err" role="alert">${esc(st.err)}</div>`;
  if (!st.msg) return "";
  return `<div class="rn-state" role="status">${esc(st.msg)}</div>`
    + jointHintHtml(st.msgHint, st.msgState)
    + (st.msgOut ? `<div class="sm mut qn-note qn-out">${esc(st.msgOut)}</div>` : "");
}
function qnBuildReceiptMsg(j, jobs, act) {
  const entry = typeof j.entry === "string" ? j.entry.trim() : "";
  const jointId = typeof j.joint === "string" ? j.joint.trim() : "";
  const pools = Array.isArray(j.pools) ? j.pools.map(x => String(x || "").trim()).filter(Boolean) : [];
  const autoExpand = !jointId && j.auto_expand === true;
  const notes = [];
  if (jointId) {
    if (pools.length) notes.push(t("member.proj_qn_ok_joint_pools", {pools: jointPoolNames(pools, D.pool?.pools).join(t("common.joint_pools_sep"))}));
    if (entry) notes.push(t("member.proj_qn_ok_entry", {entry}));
  } else if (entry) {
    notes.push(t(autoExpand ? "member.proj_qn_ok_entry_expand" : "member.proj_qn_ok_entry", {entry}));
  }
  if (j.per_host != null) notes.push(t("member.proj_qn_ok_per_host", {val: j.per_host}));
  else if (j.old_per_host != null) notes.push(t("member.proj_qn_ok_per_host", {val: t("member.proj_reg_par_none")}));
  return {
    entry, jointId, pools,
    msg: t(act === "add" ? "member.proj_qn_ok_add" : "member.proj_qn_ok_new", {jobs}) + notes.join(""),
    msgOut: typeof j.out === "string" ? j.out.trim() : "",
    msgHint: typeof j.joint_hint === "string" ? j.joint_hint.trim() : "",
    msgState: typeof j.joint_state === "string" ? j.joint_state.trim() : "",
  };
}
function projQueueNewSec(p) {
  if (!LIVE || !canWrite(p.id)) return "";
  const {st, meta, groups} = qnEnsure(p);
  if (!meta.driveGroups.length && !groups.length && !(meta.poolAuto === "stale" && p?.compute?.pools?.length)) return "";
  const da = `data-p="${esc(p.id)}"`, dis = st.busy ? " disabled" : "";
  const isOpen = !!(st.open || st.err || st.msg);
  const autoDis = st.busy || !meta.canAuto ? " disabled" : "";
  const autoTip = !meta.canAuto ? ` ${tip(qnAutoDisabledTip(meta.poolAuto))}` : "";
  const driveBtn = meta.hasDriveChoice
    ? `<button type="button" data-qn-act="mode:drive" ${da} class="${st.mode === "drive" ? "on" : ""}" aria-pressed="${st.mode === "drive" ? "true" : "false"}"${dis}>${esc(t("member.proj_qn_mode_drive"))}</button>`
    : "";
  const multiBtn = meta.hasMultiCandidate
    ? `<button type="button" data-qn-act="mode:joint" ${da} class="${st.mode === "joint" ? "on" : ""}" aria-pressed="${st.mode === "joint" ? "true" : "false"}"${st.busy || !groups.length ? " disabled" : ""}${!groups.length ? ` ${tip(t("member.proj_qn_multi_upgrade_tip"))}` : ""}>${esc(t("member.proj_qn_mode_joint"))}</button>`
    : "";
  const modeBtns = [
    `<button type="button" data-qn-act="mode:auto" ${da} class="${st.mode === "auto" ? "on" : ""}" aria-pressed="${st.mode === "auto" ? "true" : "false"}"${autoDis}${autoTip}>${esc(t("member.proj_qn_mode_auto"))}</button>`,
    driveBtn,
    multiBtn,
  ].filter(Boolean);
  const modeSeg = modeBtns.length >= 2
    ? `<div class="seg form-seg qn-seg" role="group" aria-label="${esc(t("member.proj_qn_mode_aria"))}">${modeBtns.join("")}</div>`
    : "";
  const actSeg = `<div class="seg form-seg qn-seg" role="group" aria-label="${esc(t("member.proj_qn_act_aria"))}">`
    + `<button type="button" data-qn-act="act:new" ${da} class="${st.act === "new" ? "on" : ""}" aria-pressed="${st.act === "new" ? "true" : "false"}"${dis}>${esc(t("member.proj_qn_act_new"))}</button>`
    + `<button type="button" data-qn-act="act:add" ${da} class="${st.act === "add" ? "on" : ""}" aria-pressed="${st.act === "add" ? "true" : "false"}"${dis}>${esc(t("member.proj_qn_act_add"))}</button></div>`;
  const tgt = qnTargetHtml(p, st, meta, da, dis);
  const phRaw = String(st.perHost || "").trim();
  const phCap = qnPerHostCap(st, meta, groups);
  const phSum = phRaw === "0" ? t("common.per_host_clear_sum") : queuePerHostText(Number(phRaw)) || (phRaw ? phRaw : "");
  const moreParts = [];
  if (phSum) moreParts.push(phSum);
  if (st.root) moreParts.push(nrm(st.root));
  if (st.envFrom) moreParts.push(st.envFrom);
  if (st.stop === "term") moreParts.push(t("member.proj_qn_stop_term"));
  const moreSum = moreParts.join(" · ") || t("member.proj_qn_more_def");
  const rootRow = st.act === "add"
    ? `<label class="qn-fld"><span class="sm mut">${esc(t("member.proj_qn_root_lbl"))}</span><input type="text" class="ain" data-qnf="root" ${da} value="${esc(st.root)}" placeholder="${esc(t("member.proj_qn_root_ph"))}"${dis}></label>` : "";
  const parRow = st.act === "new"
    ? `<label class="qn-fld qn-par"><span class="sm mut">${esc(t("member.proj_qn_par_lbl"))}</span><input type="number" min="1" max="${QUEUE_PAR_MAX}" step="1" class="ain" data-qnf="par" ${da} value="${esc(st.par)}"${dis}></label>` : "";
  const phField = qnPerHostFieldHtml(st, phCap, da, dis, st.act === "add");
  const optFold = st.act === "new"
    ? `<details class="dfold qn-opt"${moreParts.length || !phCap.ready ? " open" : ""}><summary class="sm mut">${esc(t("member.proj_qn_more_lbl", {summary: moreSum}))}</summary>`
      + `<div class="qn-opt-body">`
      + phField
      + `<label class="qn-fld"><span class="sm mut">${esc(t("member.proj_qn_root_lbl"))}</span><input type="text" class="ain" data-qnf="root" ${da} value="${esc(st.root)}" placeholder="${esc(t("member.proj_qn_root_ph"))}"${dis}></label>`
      + `<label class="qn-fld"><span class="sm mut">${esc(t("member.proj_qn_env_lbl"))}</span><input type="text" class="ain" data-qnf="envFrom" ${da} value="${esc(st.envFrom)}" placeholder="${esc(t("member.proj_qn_env_ph"))}"${dis}></label>`
      + `<div class="qn-fld"><span class="sm mut">${esc(t("member.proj_qn_stop_lbl"))}</span><div class="seg form-seg qn-seg" role="group">`
      + `<button type="button" data-qn-act="stop:boundary" ${da} class="${st.stop !== "term" ? "on" : ""}"${dis}>${esc(t("member.proj_qn_stop_boundary"))}</button>`
      + `<button type="button" data-qn-act="stop:term" ${da} class="${st.stop === "term" ? "on" : ""}"${dis}>${esc(t("member.proj_qn_stop_term"))}</button></div></div></div></details>`
    : `<details class="dfold qn-opt"${phRaw || !phCap.ready ? " open" : ""}><summary class="sm mut">${esc(t("member.proj_qn_more_add", {summary: phSum || t("member.proj_qn_more_add_def")}))}</summary>`
      + `<div class="qn-opt-body">${phField}</div></details>`;
  const btnLbl = st.busy ? t("member.proj_qn_submitting") : t(st.act === "add" ? "member.proj_qn_submit_add" : "member.proj_qn_submit_new");
  const canSub = !st.busy && tgt.canSubmit;
  return `<details class="dfold qn-fold" data-qn-fold="${esc(p.id)}"${isOpen ? " open" : ""}><summary class="sm"><b>${esc(t("member.proj_qn_fold"))}</b></summary>`
    + `<div class="qn-body" id="qnbox-${esc(p.id)}">${modeSeg}${actSeg}${tgt.html}`
    + `<div class="qn-row"><label class="qn-fld qn-jobs"><span class="sm mut">${esc(t("member.proj_qn_jobs_lbl"))}</span><input type="text" class="ain" data-qnf="jobs" ${da} value="${esc(st.jobs)}" placeholder="${esc(t("member.proj_qn_jobs_ph"))}"${dis}></label>${parRow}</div>`
    + `${rootRow}${optFold}<div class="sm mut qn-note">${esc(t("member.proj_qn_ro_hint"))}</div>${qnReceiptHtml(st)}`
    + `<div class="qn-acts"><button type="button" class="btn pri" data-qn-act="submit" ${da}${canSub ? "" : " disabled"}>${esc(btnLbl)}</button></div></div></details>`;
}
function qnInput(el) {
  const pid = el.dataset.p, p = D.projects.find(x => x.id === pid);
  if (!p || !canWrite(pid)) return;
  const {st, groups, drives, groupIdx} = qnEnsure(p);
  if (st.busy) return;
  qnClearMsg(st); st.open = true;
  if ("qnSel" in el.dataset) {
    const id = el.dataset.qnSel, g = new Set(groups[groupIdx] || []);
    if (!g.has(id)) return;
    if (el.checked) st.sel.add(id); else st.sel.delete(id);
    return render(false);
  }
  if ("qnDrive" in el.dataset) {
    const idx = qnFindUniqueKeyIdx(drives, el.value);
    if (idx >= 0) st.drivePools = [...drives[idx]];
    return render(false);
  }
  const f = el.dataset.qnf;
  if (f && f in st) st[f] = el.value;
}
async function qnAct(act, pid) {
  const p = D.projects.find(x => x.id === pid);
  if (!p || !canWrite(pid)) return;
  const {st, meta, groups, drives, groupIdx} = qnEnsure(p);
  if (st.busy) return;
  st.open = true; qnClearMsg(st);
  if (act.startsWith("mode:")) {
    const next = act.slice(5);
    if (next === "auto" && meta.canAuto) st.mode = "auto";
    else if (next === "drive" && meta.hasDriveChoice) {
      st.mode = "drive";
    } else if (next === "joint" && groups.length) {
      st.mode = "joint";
      if (groups.length === 1 && groupIdx !== 0) { st.groupPools = [...groups[0]]; st.sel = new Set(groups[0]); }
    }
    return render(false);
  }
  if (act.startsWith("act:")) { st.act = act.slice(4) === "add" ? "add" : "new"; return render(false); }
  if (act.startsWith("stop:")) { st.stop = act.slice(5) === "term" ? "term" : "boundary"; return render(false); }
  if (act.startsWith("grp:")) {
    const idx = qnFindUniqueKeyIdx(groups, act.slice(4));
    if (idx >= 0) { st.groupPools = [...groups[idx]]; st.sel = new Set(groups[idx]); }
    return render(false);
  }
  if (act.startsWith("drive:")) {
    const idx = qnFindUniqueKeyIdx(drives, act.slice(6));
    if (idx >= 0) st.drivePools = [...drives[idx]];
    return render(false);
  }
  if (act === "submit") {
    const pl = qnPayload(p);
    if (pl.err) { st.err = pl.err; return render(false); }
    st.busy = true; render(false);
    try {
      const r = await postJSON(pl.url, pl.body);
      const j = await r.json().catch(() => ({}));
      const badQueue = pl.url === "api/queue/new" && j.ok !== true;
      const badWorker = pl.url === "api/worker/add" && (j.rc !== 0 || !!j.usage);
      if (!r.ok || j.error || badQueue || badWorker) {
        throw new Error(j.error || (j.err || "").trim() || (j.usage || "").trim() || (j.out || "").trim()
          || (r.ok ? t("member.proj_qn_fail_fallback") : `HTTP ${r.status}`));
      }
      const rcpt = qnBuildReceiptMsg(j, pl.jobs, pl.act);
      st.busy = false; st.jobs = ""; st.envFrom = ""; st.perHost = "";
      st.lastEntry = rcpt.entry; st.lastJoint = rcpt.jointId;
      st.lastPools = rcpt.pools;
      st.msg = rcpt.msg; st.msgOut = rcpt.msgOut; st.msgHint = rcpt.msgHint; st.msgState = rcpt.msgState;
      render(false);
      return collectNow(true, pid);
    } catch (e) {
      if (QN[pid] === st) { st.busy = false; st.err = e.message || String(e); }
      return render(false);
    }
  }
}
// 「主机与队列」：上半区「可用算力」（项目级三层动态范围配置，#357），下半区「已登记清单」（这个项目的清单登记在哪几台，在用的在前，每台一行 .rg，逐条清单折在「展开 N 条」里只读）。
// monitor.toml 列着、哪台都没登记的车道单列“只显示”；车道所在主机这轮登记没读到（regs 里没有这台，或 queues 为空值）的不算没登记
function projRegSec(p) {
  const R = D.regs, note = `${helpTip("proj_queues")}<span class="sm mut">${esc(t("member.proj_queues_note"))}</span>`;
  const top = projComputeSec(p) + projQueueNewSec(p);
  if (!R) return dSec(t("member.proj_queues_title"), top + `<div class="cs-subh"><b>${esc(t("member.proj_reg_list_title"))}</b></div><div class="empty">${esc(t("member.proj_reg_no_data"))}</div>`, note);
  const grp = R.map(x => ({x, qs: (x.queues || []).filter(q => q.project === p.id)})).filter(g => g.qs.length);
  const known = l => R.some(x => x.host === l.host && x.queues), reg = l => R.some(x => x.host === l.host && (x.queues || []).some(q => sameQ(l, q.root, q.jobs)));
  const only = (p.lanes || []).filter(l => known(l) && !reg(l)), unk = (p.lanes || []).filter(l => !known(l));
  let s = grp.map(({x, qs}) => {
    const pool = x.state === "pool", off = x.state !== "active" && !pool, h = !off && D.hosts.find(e => e.id === x.host), n = regTally(x, qs, p);
    const name = h ? `<a href="${esc(DH.host(x.host))}" data-drw="${esc(DH.host(x.host))}" ${tip(h.label)}>${esc(hostShort(h))}</a>`
      : pool ? `<a href="${isPoolId(x.host) ? `#/pool/public/${encodeURIComponent(x.host.startsWith("pool:") ? x.host.slice(5) : x.host)}` : "#/pool"}" ${tip(x.host)}>${esc(x.label || x.host)}</a>`
      : `<span ${tip(x.host)}>${esc(hostShort({id: x.host, label: x.label || x.host, short: x.short}, {fallbackLabel: true}))}</span>`;
    const tags = [pool ? `<span class="badge b-acc" ${tip(x.host === DOMAIN_ID ? t("member.proj_reg_shared_dom_tip", {name: sharedWhat(DOMAIN_ID).name, who: sharedWhat(DOMAIN_ID).who})
      : t("member.proj_reg_shared_pool_tip"))}>${esc(t("member.proj_reg_shared_q"))}</span>` : x.state === "unlisted" ? `<span class="badge b-mute" ${tip(t("member.proj_reg_unlisted_tip"))}>${esc(t("member.proj_reg_unlisted"))}</span>`
      : off ? `<span class="badge b-mute">${esc(t("member.proj_reg_returned", {at: x.returned ? " " + ts(x.returned) : ""}))}</span>` : "",
      x.stale ? `<span class="badge b-warn" ${tip(t(off ? "member.proj_reg_stale_off_tip" : "member.proj_reg_stale_tip"))}>${esc(t("member.proj_reg_stale", {at: x.t ? ts(x.t) : t("member.proj_reg_prev_round")}))}</span>` : ""].filter(Boolean);
    const shown = qs.filter(q => !regQuiet(p, x, q)), hid = qs.length - shown.length;
    const sleepN = qs.filter(q => regQuiet(p, x, q) && (q.sleeping || (p?.quiet || []).some(l => l.sleeping && l.host === x.host && sameQ(l, q.root, q.jobs)))).length;   // 空满 2 天已自动休眠（#164）
    const hidTip = t("member.proj_reg_hid_tip") + (sleepN ? "\n" + t("member.proj_reg_hid_sleep_tip", {n: sleepN}) : "");
    const hidNote = hid ? `<div class="sm mut rg-hid" ${tip(hidTip)}>${esc(t("member.proj_reg_hid", {n: hid}) + (sleepN ? t("member.proj_reg_hid_sleep", {n: sleepN}) : ""))}</div>` : "";
    const jHints = [];
    for (const q of qs) {
      const L = regLeft(x, q, p);
      const jh = q.joint_hint || L.ln?.joint_hint || "";
      const js = q.joint_state || L.ln?.joint_state || "";
      if (jh && !jHints.some(h => h.msg === jh)) jHints.push({msg: jh, state: js});
    }
    const jGroupBadge = qs.some(q => q.joint)
      ? ` <span class="badge b-acc tag-sm joint-lane-badge" data-joint-lane="1">${esc(jointLaneLabel(qs.flatMap(q => Array.isArray(q.pools) ? q.pools : []), D.pool?.pools))}</span>` : "";
    const jHintStrip = jHints.map(h => jointHintHtml(h.msg, h.state)).join("");
    const rgKey = regActOpenKey(x, p.id);
    const rgOpen = RG_OPEN.has(rgKey) || shown.some(q => popIs("rpar", regId(x, q)));
    const body = shown.length ? `<details class="dfold rg-q" data-rgfold="${esc(rgKey)}"${rgOpen ? " open" : ""}><summary class="sm">${esc(t("member.proj_reg_expand", {n: shown.length}))}</summary>${shown.map(q => regRow(x, q, p)).join("")}${hidNote}</details>` : hidNote;
    return `<div class="rg${off ? " rg-off" : ""}"><div class="rg-i"><div class="rg-nm">${name} ${tags.join(" ")}${jGroupBadge}</div><div class="rg-tl">${tallyBar(n, qs.length)}${tallyHtml(n, qs.length)}</div></div>`
      + `${regHostBtns(x, qs, p)}${jHintStrip ? `<div class="rg-x">${jHintStrip}</div>` : ""}${body ? `<div class="rg-x">${body}</div>` : ""}</div>`;
  }).join("") || `<div class="empty">${esc(t("member.proj_reg_empty"))}</div>`;
  const legend = grp.length ? `<div class="rg-lg">${REG_ST.slice(0, 3).map(([, lk, c]) => `<span><i style="background:${c}"></i>${esc(t(lk))}</span>`).join("")}</div>` : "";
  const lrow = l => `<div class="rg-row"><span class="ln">${esc(l.label)}</span><span class="rq"><code>${esc(nrm(l.root))}/<b>${esc(l.queue)}</b></code></span><span class="sm mut">${esc(regHost(l.host))}</span></div>`;
  if (only.length) s += `<details class="dfold rg-more"><summary class="sm" ${tip(t("member.proj_reg_only_tip"))}>${esc(t("member.proj_reg_only", {n: only.length}))}</summary>${only.map(lrow).join("")}</details>`;
  if (unk.length) s += `<div class="sm mut" style="margin-top:6px" ${tip(unk.map(l => `${regHost(l.host)} ${l.label}`).join("\n"))}>${esc(t("member.proj_reg_unk_lanes", {n: unk.length}))}</div>`;
  s += `<div class="sm mut" style="margin-top:8px">${esc(t("member.proj_reg_foot"))}</div>`;
  return dSec(t("member.proj_queues_title"), top + `<div class="cs-subh"><b>${esc(t("member.proj_reg_list_title"))}</b><span class="sm mut">${esc(t("member.proj_reg_list_sub"))}</span></div>` + regMsg() + legend + s, note);
}
// 「调度」：这一个项目的已用 / 应得条（与调度卡同一个 shareBar）、权重、优先、暂停（按钮与调度卡同一套：schedW、schedFlag，POST /sched/…）；优先、暂停照调度卡写范围（所有主机，或只在哪几台），悬停写到期与撤销命令
const flagCell = (k, x, on) => x[k] ? `<span ${tip(flagTip(k, x))}>${on}${esc(flagText(k, x))}</span>` : `<span class="mut">${esc(t("member.proj_flag_none"))}</span>`;
function projSchedSec(p) {
  const x = D.sched?.projects?.find(o => o.id === p.id);
  if (!x) return dSec(t("member.proj_sched_title"), `<div class="empty">${esc(t("member.proj_sched_empty"))}</div>`, `<span class="sm mut">${esc(t("member.proj_sched_all_hosts"))}</span>`);
  const flag = (k, lbl, on) => `<span class="flag pop-l"><span class="k">${esc(lbl)}</span>${flagCell(k, x, on)}${canWrite(p.id) ? schedFlag(x, k) : ""}</span>`;
  const multi = hasMultiProjShare(x);
  const barHtml = multi
    ? `${shareBar(x)}<div class="sm mut" style="margin-top:4px">${esc(t("member.proj_sched_bar", {cards: wtxt(x.cards), queued: x.queued}))}</div>`
    : `<div class="sm mut">${esc(t("member.proj_sched_usage", {use: g1(x.use), cards: wtxt(x.cards), queued: x.queued}))}</div>`;
  return dSec(t("member.proj_sched_title"), (SMSG ? `<div class="rn-state">${esc(SMSG)}</div>` : "")
    + `<div>${barHtml}</div>`
    + `<div class="flags">${schedW(x)}${flag("focus", t("member.proj_flag_focus"), esc(t("member.proj_flag_focus_on")))}${flag("paused", t("member.proj_flag_paused"), `<span style="color:var(--warn)">${esc(t("member.proj_flag_paused_on"))}</span>`)}</div>`,
    `<span class="sm mut">${esc(t("member.proj_sched_note"))}</span>`);
}
/* 「项目配置」（#122，#133 改版）：控件一直显示，能改的那几项经 POST /project/config 写回看板上的 monitor.toml（#161 起配置以登记目录里那份为准，projects.set_config → config.set_project：
   只改相关行、按 load 校验、记配置改动、告诉实验会话；实验会话的 labmon wait 把它拉回项目目录）。
   项目 id、输出目录、主机与队列、计划项的归组规则只读。取值范围、单位、缺省都取 cfg 的 spec（config.cfg_spec），页面不另抄。
   CFE[项目 id]（无原型的对象：项目 id 叫 constructor、__proto__ 也只认自己的，Codex 审查 #136）：还没保存的草稿 {base 第一次输入时的配置（比较基准）, v 草稿, busy, err, field 服务端报错的那一项, show 展开了「看改动」}，第一次输入时才生成（cfgEdit），
   没有改动了就丢掉（cfgCur），页面按草稿画、定时刷新不冲掉；只交草稿相对 base 改过的项（cfgDiff）：表单开着时别处改了 monitor.toml，没动的项不会被改回去（Codex 审查 #128）。
   打字时焦点在输入框里，整页重画被「正在操作」挡着：cfgPatch 只把同一份 HTML 里标了 data-cfv 的展示块与行的 class 就地换上（里面没有输入框），焦点离开后照常重画 */
let CFE = Object.create(null), CFMSG = null;              // CFMSG：{pid, msg}（按项目隔离回执，防切页串态）
const CF_ADV_OPEN = new Set(), CF_CUSTOM = new Set();
const CF_ADV_KEYS = ["interval", "refresh", "hide_done_hours", "gpu_idle_util", "gpu_idle_min", "stale_min", "log_silent_min"];
const CF_PRESET = {interval: [30, 60, 120, 300, 600], refresh: [10, 30, 60, 120, 300], hide_done_hours: [6, 12, 24, 72, 168]};   // 常用档（秒；车道收起是小时）
const cfDur = (k, x) => dur(k === "hide_done_hours" ? x * 3600 : +x).replace(".0 ", " ");      // 档位与「原 X」的文字：6 小时、3 天
// 里程碑的日期框与时刻框的值：文件里的写法（不带年份的、写了秒的、原生日期）由 config.load 经 parse_time 解析成 ts，这里只把 ts 换成控件的格式
// （当天 23:59:59 的当作只写了日期，与 load 补的一致）；没有 ts 的照原文（Codex 审查 #136：不另写一套接受范围不同的解析）
const cfDate = m => { if (m.ts == null) return String(m.date ?? ""); const d = new Date(1000 * m.ts), day = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  return d.getHours() === 23 && d.getMinutes() === 59 && d.getSeconds() === 59 ? day : `${day} ${pad(d.getHours())}:${pad(d.getMinutes())}`; };
// 草稿里里程碑的时刻（epoch 秒）：草稿的日期只来自上面的 cfDate 与日期框、时刻框，形如 YYYY-MM-DD[ HH:MM]，只写日期的取当天结束；没选日期的为 null
const cfTs = s => { const m = /^(\d{4})-(\d\d)-(\d\d)(?: (\d\d):(\d\d))?$/.exec(s || ""); return m ? new Date(+m[1], m[2] - 1, +m[3], m[4] ? +m[4] : 23, m[4] ? +m[5] : 59, m[4] ? 0 : 59).getTime() / 1000 : null; };
const cfHex = c => /^#[0-9a-f]{6}$/i.test(c || "") ? c : "";
// 计划项：写明的（cfg.groups）在前，项目快照里自动归出的（p.groups 的 auto，名字去掉 *，带此刻的颜色）接在后面，一起能排顺序（#150）
const cfgDraft = (c, p) => ({title: c.title ?? "", interval: String(c.interval ?? ""), refresh: String(c.refresh ?? ""), hide_done_hours: String(c.hide_done_hours ?? ""),
  auto_groups: !!c.auto_groups, alerts: Object.fromEntries(Object.keys(c.alerts || {}).map(k => [k, String(c.alerts[k] ?? "")])),
  groups: [...(c.groups || []).map(g => ({id: g.id, label: g.label ?? g.id, color: g.color ?? ""})),
    ...(p?.groups || []).filter(g => g.auto && !(c.groups || []).some(x => x.id === g.id)).map(g => ({id: g.id, label: String(g.label ?? g.id).replace(/\*$/, ""), color: g.color ?? "", auto: true}))],
  markers: (c.markers || []).map(m => ({date: cfDate(m), label: m.label ?? ""}))});
// 要写进 monitor.toml 的计划项有几个：草稿末尾那段只有自动组、且还是原来先后的留给自动归组（保存后它们照旧排在写明的后面），前面的都写，
// 其中的自动组写成新的 [[groups]]（#150）；o 是 base 的计划项
function cfgKeep(o, v) {
  const at = Object.fromEntries(o.map((g, i) => [g.id, i]));
  let n = v.length;
  while (n > 0 && v[n - 1].auto && (n === v.length || at[v[n - 1].id] < at[v[n].id])) n--;
  return n;
}
// 草稿和 base 比，只交改了的项（计划项、里程碑整组交；计划项的颜色只交换了的；要写的自动组带 auto 与颜色，留给自动归组的不交：cfgKeep）
function cfgDiff(o, v) {
  const set = {}, al = {};
  for (const k of ["title", "interval", "refresh", "hide_done_hours", "auto_groups"]) if (String(v[k]).trim() !== String(o[k])) set[k] = typeof v[k] === "string" ? v[k].trim() : v[k];
  for (const k in v.alerts) if (String(v.alerts[k]).trim() !== o.alerts[k]) al[k] = v.alerts[k].trim();
  if (Object.keys(al).length) set.alerts = al;
  const normC = s => String(s || "").toLowerCase();
  const gs = g => g.map(x => [x.id, x.label.trim(), normC(x.color)].join("\u0000")).join("\u0001"), oc = Object.fromEntries(o.groups.map(x => [x.id, normC(x.color)]));
  if (gs(v.groups) !== gs(o.groups)) set.groups = v.groups.slice(0, cfgKeep(o.groups, v.groups)).map(x => x.auto ? {id: x.id, label: x.label.trim(), color: x.color, auto: true}
    : {id: x.id, label: x.label.trim(), ...(normC(x.color) !== oc[x.id] ? {color: x.color} : {})});
  const ms = m => m.map(x => [x.date.trim(), x.label.trim()].join("\u0000")).join("\u0001");
  if (ms(v.markers) !== ms(o.markers)) set.markers = v.markers.map(x => ({date: x.date.trim(), label: x.label.trim()}));
  return set;
}
// 当场校验改了的项（没改的不查：文件里原样写着的不拦保存），说法与 config._proj_val 相同；返回 {行: 原因}（计划项 g:N，里程碑 m:N）
function cfgErrs(S, set) {
  const out = {}, num = (k, x) => {
    const s = S[k] || {}, n = String(x).trim(), name = s.name || k, f = +n;
    if (n === "" || !isFinite(f)) return t("member.proj_cfg_err_num", {name});
    if (s.lo != null && (f < s.lo || f > s.hi)) return t("member.proj_cfg_err_range", {name, lo: s.lo, hi: s.hi, unit: s.unit || ""});
    return s.int && f !== Math.round(f) ? t("member.proj_cfg_err_int", {name}) : null;
  };
  const tmax = S.title?.max ?? 60, lmax = S.label?.max ?? 40;
  if ("title" in set && (!set.title || set.title.length > tmax)) out.title = t("member.proj_cfg_err_title", {max: tmax});
  for (const k of ["interval", "refresh", "hide_done_hours"]) if (k in set) { const e = num(k, set[k]); if (e) out[k] = e; }
  for (const k in set.alerts || {}) { const e = num(k, set.alerts[k]); if (e) out[k] = e; }
  (set.groups || []).forEach((g, i) => { if (!g.label || g.label.length > lmax) out["g:" + i] = t("member.proj_cfg_err_label", {max: lmax}); });
  (set.markers || []).forEach((m, i) => {
    const e = cfTs(m.date) == null ? t("member.proj_cfg_err_date") : m.label.length > lmax ? t("member.proj_cfg_err_mlabel", {max: lmax}) : null;
    if (e) out["m:" + i] = e;
  });
  return out;
}
function cfgCur(p) {                       // 这个项目还没保存的草稿；没有改动了（又改回去了）就丢掉，按快照画
  const E = CFE[p.id];
  if (E && !E.busy && !E.err && !E.show && !Object.keys(cfgDiff(E.base, E.v)).length) delete CFE[p.id];
  return CFE[p.id] || null;
}
const cfgEdit = p => CFE[p.id] ||= {base: cfgDraft(p.cfg, p), v: cfgDraft(p.cfg, p), busy: false, err: null, field: null, show: false};
// 画一节要的东西：base o、草稿 v、改了的项 dirty、出错的项 errs（当场查的，加服务端按 field 报的）
function cfgCtx(p) {
  const c = p.cfg, E = cfgCur(p), o = E ? E.base : cfgDraft(c, p), v = E ? E.v : o, S = c.spec || {}, set = E ? cfgDiff(o, v) : {};
  const dirty = new Set([...Object.keys(set).filter(k => k !== "alerts"), ...Object.keys(set.alerts || {})]), errs = cfgErrs(S, set);
  if (E?.err && E.field && !errs[E.field]) errs[E.field] = E.err;
  return {p, c, E, o, v, S, set, dirty, errs, write: canWrite(p.id), dis: canWrite(p.id) ? "" : " disabled", da: `data-p="${esc(p.id)}"`};
}
const cfB = (X, act, text, attrs = "") => `<button ${attrs.includes("class=") ? "" : `class="btn mini-btn" `}data-cfb="${act}" ${X.da}${X.dis} ${attrs}>${text}</button>`;
// 一项设置的外壳：改了的左边蓝线，出错的标红、原因写在下面；ks 是这一行管的键（「原 X ↺」一次还原它们）
function cfRow(X, f, ks, name, ctl, {hint = "", was = "", rawWas = false, cls = ""} = {}) {
  const d = ks.some(k => X.dirty.has(k)), e = ks.map(k => X.errs[k]).find(Boolean);
  const wasLbl = was ? (rawWas ? was : t("member.proj_cfg_was", {val: was})) + " ↺" : "";
  return `<div class="fr${cls ? " " + cls : ""}${d ? " dirty" : ""}${e ? " err" : ""}" data-f="${f}">${name ? `<span class="l">${name}</span>` : ""}<div class="c">${ctl}`
    + `<span data-cfv="w:${f}">${d && was && X.write ? cfB(X, "undo:" + ks.join(","), wasLbl, `class="lnk cf-was" ${tip(t("member.proj_cfg_undo_tip"))}`) : ""}</span>`
    + `<div class="cf-msg" data-cfv="e:${f}">${e ? `<span class="cf-err">${esc(e)}</span>` : hint}</div></div></div>`;
}
// 时长一项：紧凑胶囊常用档 + 按需自定义输入框；off：启动参数定死了，整排置灰
function cfDurRow(X, k, unit, hint, extra = "", off = false) {
  const s = X.S[k] || {}, val = X.v[k], dis = off ? " disabled" : X.dis, presets = CF_PRESET[k] || [];
  const valStr = String(val ?? "").trim(), matched = valStr !== "" && presets.some(x => +valStr === x);
  const customOn = !matched || CF_CUSTOM.has(`${X.p.id}:${k}`);
  const chips = presets.map(x => {
    const on = !customOn && +valStr === x;
    return `<button type="button" class="wq${on ? " on" : ""}" role="radio" aria-checked="${on}" data-cfsel="${k}" data-v="${x}" ${X.da}${dis}>${esc(cfDur(k, x) + (x === s.dft ? t("member.proj_cfg_default") : ""))}</button>`;
  }).join("")
    + `<button type="button" class="wq${customOn ? " on" : ""}" role="radio" aria-checked="${customOn}" data-cfsel="${k}" data-v="__custom__" ${X.da}${dis}>${esc(t("member.proj_cfg_custom"))}</button>`;
  const lbl = s.name || k;
  const numInp = customOn
    ? `<span class="cf-own"><input class="cf-num" type="number" inputmode="decimal" data-cf="${k}" ${X.da} value="${esc(val)}"${s.lo != null ? ` min="${s.lo}" max="${s.hi}"` : ""} step="${s.int ? 1 : "any"}" aria-label="${esc(t("member.proj_cfg_unit_aria", {name: lbl, unit}))}"${dis}><span class="sm mut">${esc(unit)}</span></span>`
    : "";
  return cfRow(X, k, [k], esc(lbl), `<div class="cf-ln"><div class="cf-chips" role="radiogroup" aria-label="${esc(t("member.proj_cfg_presets_aria", {name: lbl}))}">${chips}</div>${numInp}</div>${extra}`,
    {hint, was: cfDur(k, X.o[k]), cls: off ? "off" : ""});
}
function cfAdvSummary(X) {
  const ok = (k, dft) => !X.errs[k] && +X.v[k] > 0 ? +X.v[k] : +X.o[k] || dft;
  const iv = X.c.interval_fixed ? (+X.c.interval || 60) : ok("interval", 60);
  const rf = ok("refresh", 30), hd = ok("hide_done_hours", 24);
  const a = X.v.alerts || {}, oa = X.o.alerts || {};
  const aOk = k => !X.errs[k] && String(a[k] ?? "").trim() !== "" && isFinite(+a[k]) ? +a[k] : +oa[k] || 0;
  const parts = [t("member.proj_adv_iv", {dur: cfDur("interval", iv)}), t("member.proj_adv_rf", {dur: cfDur("refresh", rf)}), t("member.proj_adv_hd", {dur: cfDur("hide_done_hours", hd)})];
  if ("gpu_idle_util" in a && "gpu_idle_min" in a) parts.push(t("member.proj_adv_idle", {util: aOk("gpu_idle_util"), min: aOk("gpu_idle_min")}));
  if ("stale_min" in a) parts.push(t("member.proj_adv_stale", {min: aOk("stale_min")}));
  if ("log_silent_min" in a) { const ls = aOk("log_silent_min"); parts.push(ls > 0 ? t("member.proj_adv_log", {min: ls}) : t("member.proj_adv_log_off")); }
  return parts.join(" · ");
}
// 采集与刷新的节奏：看 10 分钟（采集间隔长时放宽到 4 个间隔），刻度用重复的渐变画
function cfRhythm(X) {
  const ok = k => !X.errs[k] && +X.v[k] > 0 ? +X.v[k] : +X.o[k] || 60, iv = X.c.interval_fixed ? +X.c.interval || 60 : ok("interval"), rf = ok("refresh"), W = Math.max(600, 4 * iv);
  const tk = (st, cls) => `<div class="tk${cls}" style="--st:${(100 * st / W).toFixed(3)}%"></div>`;
  return `<div class="rhy" data-cfv="rhy" ${tip(t("member.proj_rhy_tip", {iv: dur(iv), rf: dur(rf)}))}><span>${esc(t("member.proj_rhy_collect"))}</span>${tk(iv, "")}<span>${esc(t("member.proj_rhy_refresh"))}</span>${tk(rf, " r")}`
    + `<div class="ax"><span>0</span><span>${cfDur("", W / 2)}</span><span>${cfDur("", W)}</span></div></div>`;
}
// 里程碑：复用 common.js 唯一可拖动时间轴（points 模式：已过变灰、「现在」红竖线、拖动圆点改日期、点空白处新增）+ 下方明细行联动
const cfDayStr = t => { const d = new Date(1000 * t); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
// 纯本地日历日加减（取中午 12:00 防夏令时 02:00 跳变导致跳日或原地不动）
const cfDayAdd = (dayStr, deltaDays) => {
  const m = /^(\d{4})-(\d\d)-(\d\d)/.exec(String(dayStr || ""));
  if (!m) return dayStr;
  const d = new Date(+m[1], +m[2] - 1, +m[3] + deltaDays, 12, 0, 0);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
};
const cfMarkerWithDay = (m, day) => { const [, hm = ""] = String(m?.date || "").split(" "); return day + (hm ? " " + hm : ""); };
const cfMarkerSnapTs = (ts, baseDate = "") => {
  const day = cfDayStr(ts);
  const full = cfMarkerWithDay({date: baseDate}, day);
  return cfTs(full) ?? ts;
};
const cfMarkerStepDay = (val, deltaDays, baseDate = "") => {
  const day = cfDayAdd(cfDayStr(val), deltaDays);
  const full = cfMarkerWithDay({date: baseDate}, day);
  return cfTs(full) ?? val;
};
function cfMarkerSpan(ms, now) {
  if (!ms.length) return {lo: now - 3 * 86400, hi: now + 30 * 86400};
  const xs = ms.map(m => m.t).concat(now);
  const minT = Math.min(...xs), maxT = Math.max(...xs);
  const span = Math.max(14 * 86400, maxT - minT);
  const padS = Math.max(3 * 86400, Math.round(span * 0.15));
  return {lo: minT - padS, hi: maxT + padS};
}
function cfMarkerSyncRowDom(pid, idx, dateStr, now) {
  const sec = document.getElementById("cfgsec");
  if (!sec?.querySelector) return;
  const row = sec.querySelector(`.mk-row[data-f="m:${idx}"]`);
  if (!row) return;
  const [d] = dateStr.split(" ");
  const dtIn = /** @type {HTMLInputElement | null} */ (row.querySelector(`input[data-cf="md:${idx}"]`));
  if (dtIn && dtIn.value !== d) dtIn.value = d;
  const mt = cfTs(dateStr);
  row.classList.toggle("gone", mt != null && mt < now);
  const mw = row.querySelector(`[data-cfv="mw:${idx}"]`);
  if (mw) mw.textContent = mt == null ? "" : mt < now ? t("member.proj_mk_past") : t("member.proj_mk_in", {dur: cfDur("", mt - now)});
}
function cfMarkers(X) {
  const now = D.generated;
  const ms = X.v.markers.map((m, i) => ({...m, i, t: cfTs(m.date)})).filter(m => m.t != null);
  let track = `<div class="sm mut cf-none">${esc(t("member.proj_mk_none"))}</div>`;
  if (ms.length || X.write) {
    const {lo, hi} = cfMarkerSpan(ms, now);
    const sameYear = new Date(1000 * lo).getFullYear() === new Date(1000 * hi).getFullYear();
    const fmtEdge = x => { const s = cfDayStr(x); return sameYear ? s.slice(5, 10) : s.slice(0, 7); };
    const pts = ms.map(m => {
      const customLbl = String(m.label || "").trim();
      const shortDay = m.date.slice(5, 10);
      return {
        key: String(m.i),
        val: m.t,
        label: customLbl || shortDay,
        autoLabel: !customLbl,
        sub: shortDay,
        gone: m.t < now,
        ariaLabel: t("member.proj_mk_aria", {name: customLbl || m.date}),
        valText: m.date,
        tip: t("member.proj_mk_tip", {name: customLbl || m.date, date: m.date}) + (X.write ? t("member.proj_mk_drag_hint") : ""),
      };
    });
    track = renderAxisSlider({
      kind: "proj-markers",
      id: `pmk-ax-${X.p.id}`,
      mode: "points",
      stops: [lo, hi],
      nowVal: now,
      points: pts,
      ticks: [{val: lo, label: fmtEdge(lo)}, {val: hi, label: fmtEdge(hi)}],
      allowAdd: X.write,
      disabled: !X.write,
      headerLeft: ms.length ? t(X.write ? "member.proj_mk_hdr_edit" : "member.proj_mk_hdr_ro") : t("member.proj_mk_hdr_empty"),
      headerRight: ms.length ? t("member.proj_mk_count", {n: ms.length}) : "",
      ariaLabel: t("member.proj_mk_axis_aria"),
      meta: {p: X.p.id, lo: Math.round(lo), hi: Math.round(hi)},
    });
  }
  const lmax = X.S.label?.max ?? 40;
  const rows = X.v.markers.map((m, i) => {
    const mt = cfTs(m.date), [d, hm = ""] = m.date.split(" "), e = X.errs["m:" + i];
    return `<div class="mk-row${mt != null && mt < now ? " gone" : ""}${e ? " err" : ""}" data-f="m:${i}"><input class="cf-dt" type="date" data-cf="md:${i}" ${X.da} value="${esc(d)}" aria-label="${esc(t("member.proj_mk_date_aria"))}"${X.dis}>`
      + `<input class="cf-dt cf-tm" type="time" data-cf="mt:${i}" ${X.da} value="${esc(hm)}" step="300" aria-label="${esc(t("member.proj_mk_time_aria"))}"${X.dis}>`
      + `<input class="cf-txt" data-cf="ml:${i}" ${X.da} value="${esc(m.label)}" maxlength="${lmax}" placeholder="${esc(t("member.proj_mk_name_ph"))}" aria-label="${esc(t("member.proj_mk_name_ph"))}"${X.dis}>`
      + `<span class="mk-w" data-cfv="mw:${i}">${mt == null ? "" : mt < now ? esc(t("member.proj_mk_past")) : esc(t("member.proj_mk_in", {dur: cfDur("", mt - now)}))}</span>${cfB(X, `mdel:${i}`, "×", `class="cf-x" aria-label="${esc(t("member.proj_mk_del_aria"))}"`)}`
      + `<div class="cf-msg" data-cfv="me:${i}">${e ? `<span class="cf-err">${esc(e)}</span>` : ""}</div></div>`;
  }).join("");
  return cfRow(X, "markers", ["markers"], "", `<div data-cfv="mtl">${track}</div>${rows}${X.write ? cfB(X, "madd", t("member.proj_mk_add"), `class="cf-add"`) : ""}`, {was: t("member.proj_mk_undo"), rawWas: true, cls: "wide"});
}
// 计划项：写明的（[[groups]]，能改名、换色）与自动归出来的（只读名字与颜色，标「自动」）在同一个列表里，都能按住把手拖动或 ↑↓ 排顺序（拖动见 sortBind）；
// 挪到要写的位置的自动组标「保存后写明」（cfgKeep，#150）。每行这组几个任务、跑完几个（项目快照的 groups），没归组的另写一句
function cfGroups(X) {
  const st = Object.fromEntries((X.p.groups || []).map(g => [g.id, g])), n = X.v.groups.length, lmax = X.S.label?.max ?? 40, keep = X.set.groups ? X.set.groups.length : 0;
  const cnt = g => !g ? `<span class="mut">${esc(t("member.proj_gp_none_jobs"))}</span>` : [t("member.proj_gp_total_done", {total: g.total, done: g.done}), g.failed ? `<span style="color:var(--bad)">${esc(t("member.proj_gp_failed", {n: g.failed}))}</span>` : "", g.running ? esc(t("member.proj_gp_running", {n: g.running})) : ""].filter(Boolean).join(" · ");
  const own = X.v.groups.map((g, i) => {
    const hex = cfHex(g.color), e = X.errs["g:" + i], w = g.auto && i < keep;
    const name = g.auto ? `<span class="gp-c"><i style="background:${esc(g.color || "var(--muted)")}"></i></span><span class="gp-l">${esc(g.label)}</span>`
      + (w ? `<span class="badge b-acc" ${tip(t("member.proj_gp_promote_tip", {id: g.id}))}>${esc(t("member.proj_gp_promote"))}</span>`
        : `<span class="badge b-mute" ${tip(t("member.proj_gp_auto_tip"))}>${esc(t("member.proj_gp_auto"))}</span>`)
      : `<span class="gp-c" ${tip(t("member.proj_gp_color_tip"))}><span data-cfv="gc:${i}"><i style="background:${esc(hex || g.color || "var(--muted)")}"></i></span><input type="color" data-cf="gc:${i}" ${X.da} value="${hex || "#888888"}" aria-label="${esc(t("member.proj_gp_color_aria", {id: g.id}))}"${X.dis}></span>`
      + `<input class="cf-txt" data-cf="g:${i}" ${X.da} value="${esc(g.label)}" maxlength="${lmax}" aria-label="${esc(t("member.proj_gp_name_aria", {id: g.id}))}"${X.dis}>`;
    return `<div class="gp-row${g.auto ? " auto" : ""}${w ? " new" : ""}${e ? " err" : ""}" data-f="g:${i}" data-gi="${i}" ${X.da}><span class="gp-hd"${X.write && n > 1 ? ` data-sort ${tip(t("member.proj_gp_drag_tip"))}` : ""} aria-hidden="true">⋮⋮</span>`
      + name + `<code class="sm gp-id" ${tip(t(g.auto ? "member.proj_gp_auto_id_tip" : "member.proj_gp_id_tip"))}>${esc(g.id)}</code>`
      + `<span class="sm gp-n">${cnt(st[g.id])}</span><span class="gp-ud">${cfB(X, `up:${i}`, "↑", `class="cf-x" aria-label="${esc(t("member.proj_gp_up"))}"${i ? "" : " disabled"}`)}${cfB(X, `down:${i}`, "↓", `class="cf-x" aria-label="${esc(t("member.proj_gp_down"))}"${i < n - 1 ? "" : " disabled"}`)}</span>`
      + `<div class="cf-msg" data-cfv="ge:${i}">${e ? `<span class="cf-err">${esc(e)}</span>` : ""}</div></div>`;
  }).join("");
  // 草稿生成之后才归出来的自动组：不在草稿里，只读列在后面（保存、撤销后进下一份草稿）
  const late = (X.p.groups || []).filter(g => g.auto && !X.v.groups.some(x => x.id === g.id)).map(g => `<div class="gp-row auto"><span class="gp-hd"></span><span class="gp-c"><i style="background:${esc(g.color || "var(--muted)")}"></i></span>`
    + `<span class="gp-l">${esc(g.label)}</span><span class="badge b-mute" ${tip(t("member.proj_gp_late_tip"))}>${esc(t("member.proj_gp_auto"))}</span><span class="sm gp-n">${cnt(g)}</span></div>`).join("");
  const un = X.p.ungrouped ? `<div class="sm cf-un">${esc(t("member.proj_gp_ungrouped", {n: X.p.ungrouped, why: t(X.c.auto_groups ? "member.proj_gp_ungrouped_nopfx" : "member.proj_gp_ungrouped_off")}))}</div>` : "";
  const none = !own && !late ? `<div class="sm mut cf-none">${esc(t(X.p.groups ? "member.proj_gp_empty" : "member.proj_gp_unread"))}</div>` : "";
  const sw = `<label class="swr"><span class="sw"><input type="checkbox" data-cf="auto_groups" ${X.da} ${X.v.auto_groups ? "checked" : ""}${X.dis}><i></i></span>${esc(t("member.proj_gp_auto_sw"))}</label>`;
  return cfRow(X, "groups", ["groups", "auto_groups"], "", (own ? `<div class="gp-list">${own}</div>` : "") + late + none + un + sw + `<div class="sm mut cf-ft">${esc(t("member.proj_gp_ft"))}</div>`, {was: t("member.proj_gp_undo"), rawWas: true, cls: "wide"});
}
// 告警：一条一句话，数字嵌在句子里，右边一张小图告诉人这个数大概什么意思
function cfAlerts(X) {
  const a = X.v.alerts, S = X.S, n = (k, w = 58) => `<input class="cf-num" type="number" inputmode="decimal" data-cf="a:${k}" ${X.da} value="${esc(a[k])}"${S[k]?.lo != null ? ` min="${S[k].lo}" max="${S[k].hi}"` : ""} step="${S[k]?.int ? 1 : "any"}" style="width:${w}px" aria-label="${esc(S[k]?.name || k)}"${X.dis}>`;
  const ok = k => !X.errs[k] && isFinite(+a[k]) && String(a[k]).trim() !== "" ? +a[k] : +X.o.alerts[k] || 0;
  const iv = X.c.interval_fixed ? +X.c.interval || 60 : !X.errs.interval && +X.v.interval > 0 ? +X.v.interval : +X.o.interval || 60;
  const row = (f, ks, ic, s, vis) => ks.every(k => k in a) ? cfRow(X, f, ks, "", `<div class="al"><span class="ai">${icon(ic)}</span><div class="s">${s}</div><div class="v" data-cfv="v:${f}">${vis}</div></div>`,
    {was: ks.map(k => esc(X.o.alerts[k])).join(" / "), cls: "wide"}) : "";
  const u = Math.max(0, Math.min(100, ok("gpu_idle_util"))), ls = ok("log_silent_min"), on = +a.log_silent_min > 0;
  // 数据过期的实际门槛（config.stale_limit，与 labmon wait、项目页标红同一个）：没改草稿取后端算好的 s；改了采集间隔或这项时拿后端给的系数当场套（#141）
  const SL = X.c.stale, st = Math.max(0, ok("stale_min")), siv = X.c.interval_fixed ? +SL.iv || iv : iv, floor = SL.runs * siv;
  const lim = X.dirty.has("interval") || X.dirty.has("stale_min") ? Math.max(floor, st * 60) + SL.pad : +SL.s, span = lim * 1.3;
  const staleDetail = st * 60 < floor
    ? t("member.proj_al_stale_floor", {runs: SL.runs, iv: cfDur("", siv), pad: cfDur("", SL.pad), min: +st})
    : t("member.proj_al_stale_val", {min: +st, pad: cfDur("", SL.pad)});
  return row("al-gpu", ["gpu_idle_util", "gpu_idle_min"], "zap", t("member.proj_al_gpu_desc", {util: n("gpu_idle_util", 52), min: n("gpu_idle_min")}),
      `${segBar([{w: u, bg: "color-mix(in srgb, var(--warn) 55%, transparent)"}], {cls: "bar thin", marks: `<b style="left:${u}%"></b>`})}<span>${esc(t("member.proj_al_gpu_vis", {u: +u.toFixed(1)}))}</span>`)
    + row("al-stale", ["stale_min"], "clock", t("member.proj_al_stale_desc", {min: n("stale_min")}),
      `<div class="bar thin tks" style="--st:${(100 * siv / span).toFixed(3)}%"><b style="left:${(100 * lim / span).toFixed(2)}%"></b></div>`
      + `<span ${tip(t("member.proj_al_stale_tip", {runs: SL.runs, pad: cfDur("", SL.pad)}))}>${esc(t("member.proj_al_stale_eff", {lim: cfDur("", lim), detail: staleDetail}))}</span>`)
    + row("al-log", ["log_silent_min"], "list", `<label class="sw cf-sw"><input type="checkbox" data-cf="logon" ${X.da} ${on ? "checked" : ""} aria-label="${esc(t("member.proj_al_log_aria"))}"${X.dis}><i></i></label> `
      + t("member.proj_al_log_desc", {min: on ? n("log_silent_min") : `<input class="cf-num" type="number" value="" placeholder="—" style="width:58px" aria-label="${esc(t("member.proj_al_log_off_aria"))}" disabled>`}),
      on ? `<span>${esc(t("member.proj_al_log_vis_on", {dur: cfDur("", ls * 60)}))}</span>` : `<span>${esc(t("member.proj_al_log_vis_off"))}</span>`);
}
// monitor.toml 前后对照（「看改动」）：顶层键与 [alerts] 一行一改，计划项逐块写改了什么（自动组写成的新块整段列出），里程碑整组写新的
function cfgDiffText(X) {
  const {set, o} = X, L = [], tv = x => typeof x === "boolean" ? String(x) : String(x).trim() !== "" && isFinite(+x) ? String(+x) : JSON.stringify(String(x));
  const pm = (k, a, b) => L.push(`<span class="d">- ${esc(k)} = ${esc(tv(a))}</span>`, `<span class="a">+ ${esc(k)} = ${esc(tv(b))}</span>`);
  for (const k of ["title", "interval", "refresh", "hide_done_hours", "auto_groups"]) if (k in set) pm(k, o[k], set[k]);
  if (set.alerts) { L.push("[alerts]"); for (const k in set.alerts) pm(k, o.alerts[k], set.alerts[k]); }
  if (set.groups) {
    const ob = Object.fromEntries(o.groups.map(g => [g.id, g])), was = o.groups.filter(g => !g.auto).map(g => g.id), add = set.groups.filter(g => g.auto);
    for (const g of add) L.push(`<span class="a">+ [[groups]]</span>`, ...[["id", g.id], ["label", g.label], ["prefix", g.id], ["color", g.color]].map(([k, x]) => `<span class="a">+ ${k} = ${esc(JSON.stringify(x))}</span>`));
    for (const g of set.groups) if (!g.auto && (g.label !== ob[g.id].label || "color" in g)) {
      L.push(`[[groups]] id = ${esc(JSON.stringify(g.id))}`);
      if (g.label !== ob[g.id].label) pm("label", ob[g.id].label, g.label);
      if ("color" in g) pm("color", ob[g.id].color, g.color);
    }
    if (set.groups.map(g => g.id).join("\u0000") !== [...was, ...add.map(g => g.id)].join("\u0000")) L.push(t("member.proj_diff_order", {list: `<span class="a">${set.groups.map(g => esc(g.label)).join(t("member.proj_list_sep"))}</span>`}));
  }
  if (set.markers) L.push(t("member.proj_diff_markers", {list: `<span class="a">${set.markers.map(m => esc(m.label && m.label !== m.date ? `${m.date} ${m.label}` : m.date)).join(t("member.proj_list_sep")) || esc(t("member.proj_diff_none"))}</span>`}));
  return `<pre class="cf-diff">${L.join("\n")}</pre>`;
}
// 改了没保存：贴在这一节底部的保存条（改了几项、看改动、撤销、保存）；没改动时为空
function cfgSaveBar(X) {
  const {E, set, errs} = X;
  if (!X.write || !E || (!Object.keys(set).length && !E.err)) return "";
  const S = X.S, names = [...X.dirty].map(k => k === "groups" ? t("member.proj_cfg_groups_h") : k === "markers" ? t("member.proj_cfg_markers_h") : S[k]?.name || (k === "auto_groups" ? t("member.proj_cfg_auto_groups_name") : k)), nb = Object.keys(errs).length;
  return `<span class="what">${t("member.proj_cfg_changed", {n: `<b>${names.length}</b>`, list: esc(names.join(t("member.proj_list_sep")))})}</span>${cfB(X, "diff", esc(t(E.show ? "member.proj_cfg_hide_diff" : "member.proj_cfg_show_diff")), `class="lnk"`)}`
    + `${cfB(X, "reset", esc(t("member.proj_undo")), `class="btn"${E.busy ? " disabled" : ""}`)}<button class="btn pri" data-cfb="save" ${X.da} ${E.busy || nb ? "disabled" : ""} ${nb ? tip(t("member.proj_cfg_fix_errs", {n: nb})) : ""}>${esc(t(E.busy ? "member.proj_saving" : "member.proj_cfg_save_btn"))}</button>`
    + (E.err && !E.field ? `<div class="rn-err">${esc(E.err)}</div>` : "") + (E.show && Object.keys(set).length ? cfgDiffText(X) : "")
    + `<div class="sm mut cf-tell">${esc(t("member.proj_cfg_save_tell"))}</div>`;
}
function projCfgSec(p) {
  const c = p.cfg;
  if (!c) return dSec(t("member.proj_cfg_title"), `<div class="empty">${esc(t("member.proj_cfg_no_data"))}</div>`, helpTip("proj_config"));
  const X = cfgCtx(p), v = X.v, tmax = X.S.title?.max ?? 60;
  const ids = `<div class="sm mut cf-idn">${esc(t("member.proj_cfg_source"))}</div>`;
  const title = cfRow(X, "title", ["title"], "", `<input class="ttl" data-cf="title" ${X.da} value="${esc(v.title)}" maxlength="${tmax}" aria-label="${esc(t("member.proj_cfg_title_aria"))}"${X.dis}>`, {was: t("member.proj_cfg_quote", {val: esc(X.o.title)}), cls: "wide"});
  const fixed = c.interval_fixed ? `<div class="sm cf-fix">${esc(t("member.proj_cfg_iv_fixed", {dur: cfDur("", +c.interval || 0)}))}</div>` : "";
  const h = (ic, lbl, s = "") => `<div class="cf-h">${icon(ic)}${esc(lbl)}<span class="sp"></span>${s ? `<span class="sm">${esc(s)}</span>` : ""}</div>`;
  const advDirty = CF_ADV_KEYS.some(k => X.dirty.has(k));
  const advErr = CF_ADV_KEYS.some(k => !!X.errs[k]);
  const advOpen = !!(CF_ADV_OPEN.has(p.id) || advDirty || advErr);
  const advHtml = `<details class="dfold cf-adv" data-cfadv="${esc(p.id)}"${advOpen ? " open" : ""}>
      <summary><b>${esc(t("member.proj_cfg_adv_title"))}</b><span class="sm mut cf-adv-sum" data-cfv="advsum">${esc(cfAdvSummary(X))}</span></summary>
      <div class="cf-adv-body">
        <div class="cf-sec">${h("clock", t("member.proj_cfg_collect_h"))}${cfDurRow(X, "interval", t("member.proj_unit_sec"), "", fixed + cfRhythm(X), !!c.interval_fixed)}${cfDurRow(X, "refresh", t("member.proj_unit_sec"), esc(t("member.proj_cfg_refresh_hint")))}`
    + `${cfDurRow(X, "hide_done_hours", t("member.proj_unit_hour"), esc(t("member.proj_cfg_hide_done_hint")))}</div>`
    + `<div class="cf-sec">${h("zap", t("member.proj_cfg_alerts_h"))}${cfAlerts(X)}</div>`
    + `</div></details>`;
  const body = (CFMSG?.pid === p.id ? `<div class="rn-state">${esc(CFMSG.msg)}</div>` : "") + ids + title
    + `<div class="cf-sec">${h("flag", t("member.proj_cfg_markers_h"), t("member.proj_cfg_markers_sub"))}${cfMarkers(X)}</div>`
    + `<div class="cf-sec">${h("list", t("member.proj_cfg_groups_h"), t("member.proj_cfg_groups_sub") + (X.write && v.groups.length ? t("member.proj_cfg_groups_edit") : ""))}${cfGroups(X)}</div>`
    + advHtml
    + (X.write ? "" : `<div class="sm mut cf-ft">${esc(t(LIVE ? "member.proj_cfg_ro_live" : "member.proj_cfg_ro_offline"))}</div>`)
    + `<div class="cf-save" data-cfv="save">${cfgSaveBar(X)}</div>`;
  return dSec(t("member.proj_cfg_title"), body, `${helpTip("proj_config")}<span class="sm mut">${esc(t(X.write ? "member.proj_cfg_note_rw" : "member.proj_ro"))}</span>`, "cfgsec");
}
// 打字时就地换上展示块（data-cfv）与行的 class（data-f），输入框不动：焦点在输入框里时整页重画被挡着（editing）
function cfgPatch(pid) {
  const sec = document.getElementById("cfgsec"), p = D.projects.find(x => x.id === pid);
  if (!sec?.querySelectorAll || !p || DKEY !== "proj:" + pid) return;
  const t = document.createElement("div");
  t.innerHTML = projCfgSec(p);
  for (const e of sec.querySelectorAll("[data-cfv]")) { const n = t.querySelector(`[data-cfv="${CSS.escape(e.dataset.cfv)}"]`); if (n && n.innerHTML !== e.innerHTML) e.innerHTML = n.innerHTML; }
  for (const e of sec.querySelectorAll("[data-f]")) { const n = t.querySelector(`[data-f="${CSS.escape(e.dataset.f)}"]`); if (n && n.className !== e.className) e.className = n.className; }
}
// 项目归属写组内人员名，账号放悬停（#15：与人员页、人员卡同一口径）；人员名取账号库的 fleet_person（只有管理员读得到，读不到的写账号名）
const acctPerson = (a, L = directoryUsers()) => { const low = String(a || "").toLowerCase(), u = L?.users.find(x => String(x.name).toLowerCase() === low); return u?.fleet_person || a; };
function projOwnerSec(p, {ro = false} = {}) {
  const open = popIs("owner", p.id), who = p.owner ? acctPerson(p.owner) : "";
  const mine = !!p.owner && String(p.owner).toLowerCase() === String(ME?.name || "").toLowerCase();
  const label = p.owner ? `<b ${tip(t("member.proj_owner_acct_tip", {acct: p.owner}))}>${esc(who)}</b>${mine ? ` <span class="chip">${esc(t("member.proj_owner_me"))}</span>` : ""}` : `<b>${esc(t("member.proj_owner_admin"))}</b>`;
  const b = `<button class="btn mini-btn" data-pj="owner" data-p="${esc(p.id)}">${esc(t("member.proj_owner_change"))}</button>`;
  const form = !open ? "" : `<div class="aform acc-pop-form"><label>${esc(t("member.proj_owner_pick"))}<select class="ain" data-owner ${ACC.load.users ? "disabled" : ""}>
    <option value="">${esc(t("member.proj_owner_admin"))}</option>${(ACC.users?.users || []).map(u => `<option value="${esc(u.name)}"${u.name === POP.owner ? " selected" : ""}>${esc(u.fleet_person && u.fleet_person !== u.name ? t("member.proj_owner_opt", {person: u.fleet_person, acct: u.name}) : u.name)}</option>`).join("")}
    </select></label></div>${accErr(ACC.loadError.users, false)}${accLine("load")}${pjErr()}`;
  const go = ACC.load.users || !ACC.users ? "" : pjGo("ownergo", p.id, t("member.proj_save"));
  const edit = canChangeProjectOwner() ? popConfirm(b, open, form, go, true) : "";
  const totHtml = projTotalsHtml(p.totals, {sep: " / ", cls: "proj-tot num", empty: t("member.proj_tot_empty")});
  const note = ro && isAdminView() ? `<div class="sm mut" style="margin-top:8px">${esc(t("member.otherp_ro_note"))}</div>` : "";
  return dSec(t("member.proj_owner_title"), `${permissionRow(t("member.proj_owner_lbl"), label, edit)}${permissionRow(t("member.proj_tot_lbl"), totHtml)}${note}${PJMSG && PJMSG.pid === p.id ? `<div class="rn-state">${esc(PJMSG.msg)}</div>` : ""}`, helpTip("proj_owner"));
}
function projDrawer(id) {
  const p = D.projects.find(x => x.id === id);
  const meta = !p ? D.proj_meta?.[id] : null;
  const op = typeof otherProjOf === "function" ? otherProjOf(id) : null;
  if (!p) {
    if (meta || op) {
      const title = meta?.title || op?.title || id;
      const sp = (D.sched?.projects || []).find(x => x.id === id);
      const ownerAcct = op?.owner || null;
      const person = meta?.person || sp?.person || op?.owner || "";
      const roObj = {id, title, owner: ownerAcct || person || null, totals: sp?.totals || null, readonly: true, can_manage: false};
      const ownerSec = canChangeProjectOwner()
        ? projOwnerSec(roObj, {ro: true})
        : dSec(t("member.proj_member_title"),
          `${permissionRow(t("member.proj_owner_lbl"), `<b>${esc(person || t("member.proj_member_other"))}</b>`)}`
          + `${permissionRow(t("member.proj_tot_lbl"), sp?.totals ? projTotalsHtml(sp.totals, {sep: " / ", cls: "proj-tot num", empty: t("member.proj_tot_empty")}) : `<span class="mut">${esc(t("member.proj_member_no_tot"))}</span>`)}`
          + `<div class="sm mut" style="margin-top:8px">${t("member.proj_member_note", {pool: `<a href="#/pool">${esc(t("member.proj_link_pool"))}</a>`, people: `<a href="#/people">${esc(t("member.proj_link_people"))}</a>`})}</div>`);
      const admRo = isAdminView();
      const roBanner = admRo ? `<div class="lanbar ro-notice" data-proj-ro="1"><b>${esc(person ? t("common.core_other_proj_ro_banner", {name: person}) : t("common.core_other_proj_ro_unnamed"))}</b></div>` : "";
      return dHead(`<span class="fav">${esc(title.slice(0, 1))}<span class="cdot" style="background:${color(id)}"></span></span>`, esc(title), t(admRo ? "member.otherp_ro_manage_sub" : "member.proj_manage_sub", {id}))
        + `<div class="db">${roBanner}${ownerSec}</div>`;
    }
    return dHead(`<span class="fav">?</span>`, esc(id), t("member.proj_missing_sub")) + `<div class="db"><div class="card empty">${(D.archived || []).some(e => e.id === id)
      ? t("member.proj_missing_arch", {link: `<a href="${DH.arch()}" data-drw="${DH.arch()}">${esc(t("member.proj_link_arch"))}</a>`}) : esc(t("member.proj_missing_gone"))}</div></div>`;
  }
  const roProj = isReadonlyProject(p);
  if (roProj) {
    const admRo = isAdminRoProject(p);
    const ownerLbl = p.owner || "";
    const roBanner = admRo ? `<div class="lanbar ro-notice" data-proj-ro="1"><b>${esc(ownerLbl ? t("common.core_other_proj_ro_banner", {name: ownerLbl}) : t("common.core_other_proj_ro_unnamed"))}</b></div>` : "";
    return dHead(`<span class="fav">${esc((p.title || id).slice(0, 1))}<span class="cdot" style="background:${color(id)}"></span></span>`, esc(p.title || id), t(admRo ? "member.otherp_ro_manage_sub" : "member.proj_manage_sub", {id}))
      + `<div class="db">${roBanner}${projOwnerSec(p, {ro: true})}${projRegSec(p)}${projSchedSec(p)}${projCfgSec(p)}</div>`;
  }
  return dHead(`<span class="fav">${esc((p.title || id).slice(0, 1))}<span class="cdot" style="background:${color(id)}"></span></span>`, esc(p.title || id), t("member.proj_manage_sub", {id}))
    + `<div class="db">${projOwnerSec(p)}${projRegSec(p)}${projSchedSec(p)}${projCfgSec(p)}${projArchSec(p)}</div>`;
}
// 「归档」与「已归档」抽屉（#97，projects.archive / restore）：做完的项目收起、要时加回。能不能归档由看板算好（项目的 archive_block：null 能，否则一句原因），
// 页面只照它置灰与写原因。POST /project/archive|restore|delete，回执写在已归档的抽屉顶上（PJMSG），一分钟后收起
let PJMSG = null;
const pjErr = () => POP?.err ? `<div class="rn-err">${esc(POP.err)}</div>` : "";
const pjGo = (act, id, text, danger = false) => `<button class="btn ${danger ? " danger" : "pri"}" data-pj="${act}" data-p="${esc(id)}" ${POP?.busy ? "disabled" : ""}>${esc(POP?.busy ? t("member.proj_handling") : text)}</button>`;
// 抽屉最下面的危险区（#133）：一句话说清归档做什么、留什么，按钮红框；确认弹窗里写全（proj_arch_does / proj_arch_keeps）
function projArchSec(p) {
  if (LIVE && !canWrite(p.id)) return "";
  const blk = p.archive_block, known = "archive_block" in p;
  const say = `<div class="sm mut">${esc(t("member.proj_arch_say"))}</div>`;
  const why = !LIVE ? `<div class="sm mut">${esc(t("member.proj_arch_offline"))}</div>`
    : !known ? `<div class="sm mut">${esc(t("member.proj_arch_unknown"))}</div>` : blk ? `<div class="sm" style="color:var(--warn)">${esc(t("member.proj_arch_blocked", {why: blk}))}</div>` : "";
  const regs = (D.regs || []).flatMap(x => (x.queues || []).filter(q => q.project === p.id).map(() => x.host)), nh = new Set(regs).size;
  const btn = `<button class="btn danger" data-pj="a" data-p="${esc(p.id)}" ${canWrite(p.id) && known && blk == null ? "" : "disabled"}>${icon("archive")}${esc(t("member.proj_arch_btn"))}</button>`;
  const pop = !canWrite(p.id) ? "" : popConfirm(btn, popIs("pa", p.id), !popIs("pa", p.id) ? "" : `<div class="rn-note"><b>${esc(t("member.proj_arch_pop_h", {name: p.title || p.id}))}</b>${esc(t("member.proj_arch_does"))}
      ${esc(regs.length ? t("member.proj_arch_regs", {nh, nr: regs.length}) : t("member.proj_arch_no_regs"))}<br>${esc(t("member.proj_arch_keeps"))}</div>${pjErr()}`, pjGo("ago", p.id, t("member.proj_arch_go")));
  return `<section class="card dz"><div class="dz-r"><div><b>${esc(t("member.proj_arch_title"))}</b>${say}${why}</div>${pop ? `<span class="pop-l">${pop}</span>` : ""}</div></section>`;
}
const canDeleteProject = () => LIVE && ME?.admin && ME.scopes?.includes("admin");
let ARCH_UI = {q: "", sort: "t", open: new Set()};   // 已归档抽屉的筛选/排序/展开状态（离开抽屉时 archLeave 复位）
function archLeave() {
  ARCH_UI = {q: "", sort: "t", open: new Set()};
}
const archCountText = (shown, total, q) => q ? t("member.proj_arch_match", {shown, total}) : t("member.proj_arch_total", {total});
function archView(A) {
  const q = ARCH_UI.q.trim().toLowerCase();
  const base = A.map((e, i) => ({e, i})).filter(({e}) => !q
    || String(e.title || "").toLowerCase().includes(q)
    || String(e.id || "").toLowerCase().includes(q));
  const sort = ARCH_UI.sort;
  base.sort((a, b) => {
    if (sort === "use") {
      const ua = projTotalsSummary(a.e.totals), ub = projTotalsSummary(b.e.totals);
      if (ub.gh !== ua.gh) return ub.gh - ua.gh;
      if (ub.ch !== ua.ch) return ub.ch - ua.ch;
    } else if (sort === "name") {
      const na = String(a.e.title || a.e.id || ""), nb = String(b.e.title || b.e.id || "");
      const cmp = na.localeCompare(nb, langResolved(), {numeric: true, sensitivity: "base"});
      if (cmp) return cmp;
      const ic = String(a.e.id || "").localeCompare(String(b.e.id || ""));
      if (ic) return ic;
    }
    const dt = (Number(b.e.t) || 0) - (Number(a.e.t) || 0);
    return dt || a.i - b.i;
  });
  return {q, list: base.map(x => x.e)};
}
function archRowHtml(e) {
  const rg = e.regs || [], sk = e.skipped || [];
  const title = e.title || e.id;
  const open = ARCH_UI.open.has(e.id);
  const btn = `<button type="button" class="btn mini-btn" data-pj="r" data-p="${esc(e.id)}">${icon("undo")}${esc(t("member.proj_arch_restore"))}</button>`;
  const pop = !canWrite(e.id) ? "" : popConfirm(btn, popIs("pr", e.id), !popIs("pr", e.id) ? "" : `<div class="rn-note"><b>${esc(t("member.proj_arch_restore_h", {name: title}))}</b>${esc(t("member.proj_arch_restore_note"))}</div>${pjErr()}`, pjGo("rgo", e.id, t("member.proj_arch_restore")));
  const deleteBtn = `<button type="button" class="btn mini-btn danger" data-pj="d" data-p="${esc(e.id)}">${esc(t("member.proj_arch_del"))}</button>`;
  const remove = !canDeleteProject() ? "" : popConfirm(deleteBtn, popIs("pd", e.id),
    !popIs("pd", e.id) ? "" : `<div class="rn-note"><b>${esc(t("member.proj_arch_del_h", {name: title}))}</b>
      <div>${esc(t("member.proj_arch_del_note"))}</div></div>${pjErr()}`,
    pjGo("dgo", e.id, t("member.proj_arch_del"), true));
  const acts = [pop, remove].filter(Boolean).join("");
  const totHtml = projTotalsHtml(e.totals, {prefix: t("member.proj_arch_tot_pfx"), sep: " / ", cls: "proj-tot num", empty: t("member.proj_arch_tot_empty")});
  const regBtn = rg.length
    ? `<button type="button" class="arch-exp${open ? " on" : ""}" data-arch="exp" data-p="${esc(e.id)}" aria-expanded="${open}"><span class="arch-arr" aria-hidden="true">${open ? "▾" : "▸"}</span>${esc(t("member.proj_arch_reg_n", {n: rg.length}))}</button>`
    : `<span class="arch-noreg">${esc(t("member.proj_arch_no_reg"))}</span>`;
  const skipBtn = sk.length
    ? `<button type="button" class="arch-skip-tag${open ? " on" : ""}" data-arch="exp" data-p="${esc(e.id)}" aria-expanded="${open}" ${tip(sk.join("\n"))}>⚠ ${esc(t("member.proj_arch_skip_n", {n: sk.length}))}</button>`
    : "";
  const sep = `<span class="arch-sep" aria-hidden="true">·</span>`;
  const metaParts = [`<span>${t("member.proj_arch_at", {at: `<span class="num">${esc(ts(e.t))}</span>`})}</span>`, totHtml, regBtn];
  if (skipBtn) metaParts.push(skipBtn);
  const det = rg.length || sk.length
    ? `<div class="arch-det"${open ? "" : " hidden"}>`
      + (rg.length ? `<div class="arch-det-sec"><div class="arch-det-h">${esc(t("member.proj_arch_det_regs", {n: rg.length}))}</div>${rg.map(x => `<div class="arch-reg-item"><code>${esc(nrm(x.root))}/<b>${esc(x.jobs)}</b></code><span class="mut">${esc(x.host)}</span></div>`).join("")}</div>` : "")
      + (sk.length ? `<div class="arch-det-sec arch-det-warn"><div class="arch-det-h">${esc(t("member.proj_arch_det_skip", {n: sk.length}))}</div>${sk.map(x => `<div class="arch-skip-item">${esc(x)}</div>`).join("")}</div>` : "")
      + `</div>`
    : "";
  return `<div class="arch-row" data-arch-id="${esc(e.id)}">`
    + `<div class="arch-top"><div class="arch-ident"><b class="arch-title" ${tip(title)}>${esc(title)}</b><code class="arch-id">${esc(e.id)}</code></div>${acts ? `<div class="arch-acts">${acts}</div>` : ""}</div>`
    + `<div class="arch-meta">${metaParts.join(sep)}</div>${det}</div>`;
}
function archListHtml(A, list) {
  if (!A.length) return `<div class="card empty">${esc(t("member.proj_arch_empty"))}</div>`;
  if (!list.length) {
    return `<div class="card empty arch-empty"><div>${esc(t("member.proj_arch_no_match", {q: ARCH_UI.q.trim()}))}</div>`
      + `<button type="button" class="btn mini-btn" data-arch="clear">${esc(t("member.proj_arch_clear_filt"))}</button></div>`;
  }
  return `<div class="card arch-list">${list.map(archRowHtml).join("")}</div>`;
}
function archPatch() {
  const pane = document.getElementById("drwp");
  const box = pane?.querySelector?.("#arch-list");
  if (!box) return false;
  const A = D.archived || [], {q, list} = archView(A);
  box.innerHTML = archListHtml(A, list);
  const cnt = pane.querySelector("#arch-cnt");
  if (cnt) cnt.textContent = archCountText(list.length, A.length, q);
  const clr = /** @type {HTMLElement | null} */ (pane.querySelector("#arch-clr"));
  if (clr) clr.hidden = !ARCH_UI.q;
  for (const b of pane.querySelectorAll(".arch-sort button[data-v]")) {
    const btn = /** @type {HTMLElement} */ (b), on = btn.dataset.v === ARCH_UI.sort;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-pressed", String(on));
  }
  return true;
}
function archInput(el) {
  ARCH_UI.q = String(el?.value ?? "");
  if (POP && (POP.k === "pr" || POP.k === "pd")) popClose();
  if (!archPatch()) render("keep");
}
function archAct(act, d = {}) {
  if (act === "sort") {
    const v = d.v;
    if (v !== "t" && v !== "use" && v !== "name") return;
    if (ARCH_UI.sort === v) return;
    ARCH_UI.sort = v;
    if (POP && (POP.k === "pr" || POP.k === "pd")) popClose();
    if (!archPatch()) render("keep");
    return;
  }
  if (act === "clear") {
    ARCH_UI.q = "";
    const pane = document.getElementById("drwp");
    const inp = /** @type {HTMLInputElement | null} */ (pane?.querySelector?.("#arch-q") || null);
    if (inp) inp.value = "";
    if (!archPatch()) { FFOCUS = "arch-q"; render("keep"); }
    else inp?.focus?.({preventScroll: true});
    return;
  }
  if (act === "exp") {
    const pid = d.p;
    if (!pid) return;
    if (ARCH_UI.open.has(pid)) ARCH_UI.open.delete(pid);
    else ARCH_UI.open.add(pid);
    if (!archPatch()) render("keep");
  }
}
function archDrawer() {
  const A = D.archived || [], {q, list} = archView(A);
  const sorts = [["t", t("member.proj_arch_sort_t")], ["use", t("member.proj_arch_sort_use")], ["name", t("member.proj_arch_sort_name")]];
  const bar = A.length ? `<div class="arch-bar">`
    + `<label class="lgq arch-qbox">${icon("search")}<input id="arch-q" type="search" data-archq placeholder="${esc(t("member.proj_arch_search_ph"))}" value="${esc(ARCH_UI.q)}" aria-label="${esc(t("member.proj_arch_search_aria"))}" autocomplete="off">`
    + `<button type="button" id="arch-clr" class="arch-clr" data-arch="clear" aria-label="${esc(t("member.proj_arch_clear_aria"))}"${ARCH_UI.q ? "" : " hidden"}>×</button></label>`
    + `<div class="arch-bar-r"><div class="seg arch-sort" role="group" aria-label="${esc(t("member.proj_arch_sort_aria"))}">${sorts.map(([v, l]) =>
      `<button type="button" data-arch="sort" data-v="${v}" class="${ARCH_UI.sort === v ? "on" : ""}" aria-pressed="${ARCH_UI.sort === v}">${esc(l)}</button>`).join("")}</div>`
    + `<span id="arch-cnt" class="arch-cnt sm mut num">${esc(archCountText(list.length, A.length, q))}</span></div></div>` : "";
  return dHead(`<span class="fav">${icon("archive")}</span>`, t("member.proj_arch_drw_title"), t("member.proj_arch_drw_sub"))
    + `<div class="db">${typeof PJMSG === "string" ? `<div class="rn-state">${esc(PJMSG)}</div>` : ""}${bar}<div id="arch-list">${archListHtml(A, list)}</div></div>`;
}
// 独立单一职责抽屉：「他人项目」（#/other-projects，仅管理员，只读排障；按成员分组 + 实时关键词搜索 + 活跃筛选 + 排障优先排序）
let OTHERP_UI = {q: "", filter: "all"};
function otherProjsLeave() { OTHERP_UI = {q: "", filter: "all"}; }
function otherProjMeta(e) {
  const liveP = (D.projects || []).find(x => x.id === e.id);
  const st = String(e.state || "");
  const isRun = !!liveP?.running || st === t("member.otherp_running") || st === t("member.otherp_running", undefined, {lang: "zh-CN"}) || /run/i.test(st);
  const isIdle = !isRun && (st === t("member.home_tag_idle") || st === t("member.home_tag_idle", undefined, {lang: "zh-CN"}) || /idle/i.test(st));
  const alerts = e.alerts;
  const isActive = isRun || alerts > 0;
  const rank = alerts > 0 ? 0 : isRun ? 1 : isIdle ? 3 : 2;
  return {isRun, isIdle, isActive, alerts, state: st, rank};
}
function otherProjsView(items) {
  const lang = langResolved();
  const cmp = (a, b) => String(a).localeCompare(String(b), lang, {numeric: true, sensitivity: "base"});
  const q = OTHERP_UI.q.trim().toLowerCase();
  const filter = OTHERP_UI.filter === "active" ? "active" : "all";
  const all = (items || []).map(e => ({e, m: otherProjMeta(e)}));
  const list = all.filter(({e, m}) => {
    if (filter === "active" && !m.isActive) return false;
    if (!q) return true;
    return String(e.title || "").toLowerCase().includes(q)
      || String(e.id || "").toLowerCase().includes(q)
      || String(e.owner || "").toLowerCase().includes(q)
      || String(e.state || "").toLowerCase().includes(q);
  });
  const groups = new Map();
  for (const row of list) {
    const k = String(row.e.owner || "").trim() || "__unowned__";
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(row);
  }
  const ordered = [...groups.entries()].map(([ownerKey, rows]) => {
    rows.sort((a, b) => (a.m.rank - b.m.rank)
      || (b.m.alerts - a.m.alerts)
      || cmp(a.e.title || a.e.id || "", b.e.title || b.e.id || "")
      || cmp(a.e.id || "", b.e.id || ""));
    const runN = rows.filter(x => x.m.isRun).length;
    const alertN = rows.filter(x => x.m.alerts > 0).length;
    const activeTier = alertN > 0 ? 0 : runN > 0 ? 1 : 2;
    return {ownerKey, rows, runN, alertN, activeTier};
  }).sort((a, b) => (a.activeTier - b.activeTier)
    || ((a.ownerKey === "__unowned__" ? 1 : 0) - (b.ownerKey === "__unowned__" ? 1 : 0))
    || cmp(a.ownerKey, b.ownerKey));
  return {q, filter, list, groups: ordered};
}
function otherProjsGroupMeta(g) {
  const parts = [];
  if (g.alertN > 0) parts.push(t("member.otherp_grp_alerts", {n: g.alertN}));
  if (g.runN > 0) parts.push(t("member.otherp_grp_run", {n: g.runN}));
  parts.push(t("member.otherp_grp_total", {n: g.rows.length}));
  return parts.join(" · ");
}
function otherProjsListHtml(items, view) {
  if (OTHER_PROJS.err && !items.length) {
    return `<div class="card empty"><div class="rn-err">${esc(t("member.otherp_err", {err: OTHER_PROJS.err}))}</div><button type="button" class="btn mini-btn" data-otherp="retry">${esc(t("member.otherp_retry"))}</button></div>`;
  }
  if (!OTHER_PROJS.loaded && OTHER_PROJS.busy) return `<div class="card empty">${esc(t("member.otherp_loading"))}</div>`;
  if (!items.length) return `<div class="card empty">${esc(t("member.otherp_empty"))}</div>`;
  if (!view.list.length) {
    const msg = view.q ? t("member.otherp_no_match", {q: OTHERP_UI.q.trim()}) : t("member.otherp_no_active");
    return `<div class="card empty otherp-empty"><div>${esc(msg)}</div>`
      + `<button type="button" class="btn mini-btn" data-otherp="reset">${esc(t("member.otherp_reset_filt"))}</button></div>`;
  }
  return view.groups.map(g => {
    const isUnowned = g.ownerKey === "__unowned__";
    const grpLabel = isUnowned ? t("member.otherp_group_unowned") : g.ownerKey;
    let avHtml = "";
    if (isUnowned) {
      const ph = (Array.from(grpLabel.trim())[0] || "?").toUpperCase();
      avHtml = `<span class="otherp-av is-unowned" aria-hidden="true">${esc(ph)}</span>`;
    } else {
      // api.project_list() 返回的 owner 为账号名（D.avatars.users）；仅在非已登记账号时回退人员名（D.avatars.people），防无头像账号误撞同名人员
      const low = g.ownerKey.toLowerCase();
      const isMe = !!(ME?.name && ME.name.toLowerCase() === low && "avatar_v" in ME);
      const isKnownAcct = isMe || (Array.isArray(D.accounts) && D.accounts.some(a => String(a?.name || "").toLowerCase() === low));
      const avKind = avatarInfo(g.ownerKey, "user") ? "user"
        : (!isKnownAcct && avatarInfo(g.ownerKey, "person") ? "person" : "user");
      avHtml = pfav(g.ownerKey, "", "fav otherp-av", avKind);
    }
    const grpMeta = otherProjsGroupMeta(g);
    const body = g.rows.map(({e, m}) => {
      const title = e.title || e.id;
      const alertHtml = m.alerts > 0 ? `<span class="badge b-bad otherp-badge">${esc(t("member.otherp_alerts", {n: m.alerts}))}</span>` : "";
      const stateHtml = m.isRun
        ? `<span class="otherp-st is-run"><span class="otherp-st-dot" aria-hidden="true"></span>${esc(t("member.otherp_running"))}</span>`
        : m.state
          ? `<span class="otherp-st ${m.isIdle ? "is-idle" : "is-wait"}">${esc(m.state)}</span>`
          : "";
      return `<a class="otherp-row" href="#/p/${encodeURIComponent(e.id)}" data-otherp-id="${esc(e.id)}">`
        + `<span class="otherp-main"><span class="dot otherp-dot" style="background:${color(e.id)}"></span>`
        + `<span class="otherp-ident"><b class="otherp-title" ${tip(title)}>${esc(title)}</b><code class="otherp-id">${esc(e.id)}</code></span></span>`
        + `<span class="otherp-side">${alertHtml}${stateHtml}<span class="otherp-chev" aria-hidden="true">›</span></span></a>`;
    }).join("");
    const hdCls = g.activeTier < 2 ? "otherp-grp-hd is-active" : "otherp-grp-hd";
    return `<div class="card otherp-grp" data-otherp-owner="${esc(g.ownerKey)}"><div class="${hdCls}">`
      + `<span class="otherp-owner-wrap">${avHtml}<b class="otherp-owner">${esc(grpLabel)}</b></span>`
      + `<span class="otherp-grp-meta sm mut num">${esc(grpMeta)}</span></div><div class="otherp-rows">${body}</div></div>`;
  }).join("");
}
function otherProjsCountText(shown, total, q, filter) {
  return (q || filter === "active") ? t("member.otherp_match", {shown, total}) : t("member.otherp_count", {n: total});
}
function otherProjsPatch() {
  const pane = document.getElementById("drwp");
  const box = pane?.querySelector?.("#otherp-list");
  if (!box) return false;
  const items = OTHER_PROJS.items, view = otherProjsView(items);
  box.innerHTML = otherProjsListHtml(items, view);
  const cnt = pane.querySelector("#otherp-cnt");
  if (cnt) cnt.textContent = otherProjsCountText(view.list.length, items.length, view.q, view.filter);
  const clr = /** @type {HTMLElement | null} */ (pane.querySelector("#otherp-clr"));
  if (clr) clr.hidden = !OTHERP_UI.q;
  pane.querySelectorAll?.('[data-otherp="filter"]').forEach(btn => {
    const on = btn.getAttribute("data-v") === view.filter;
    btn.classList.toggle("on", on);
    btn.setAttribute("aria-pressed", on ? "true" : "false");
  });
  return true;
}
function otherProjsInput(el) {
  OTHERP_UI.q = String(el?.value ?? "");
  if (!otherProjsPatch()) render("keep");
}
function otherProjsAct(act, d = {}) {
  const pane = document.getElementById("drwp");
  const inp = /** @type {HTMLInputElement | null} */ (pane?.querySelector?.("#otherp-q") || null);
  if (act === "filter") {
    const v = d.v;
    if (v !== "all" && v !== "active") return;
    if (OTHERP_UI.filter === v) return;
    OTHERP_UI.filter = v;
    if (!otherProjsPatch()) render("keep");
  } else if (act === "clear") {
    OTHERP_UI.q = "";
    if (inp) inp.value = "";
    if (!otherProjsPatch()) { FFOCUS = "otherp-q"; render("keep"); }
    else inp?.focus?.({preventScroll: true});
  } else if (act === "reset") {
    OTHERP_UI.q = "";
    OTHERP_UI.filter = "all";
    if (inp) inp.value = "";
    if (!otherProjsPatch()) { FFOCUS = "otherp-q"; render("keep"); }
    else inp?.focus?.({preventScroll: true});
  } else if (act === "retry") {
    otherProjsNeed(true);
  }
}
function otherProjsDrawer() {
  if (canUseFullScope()) otherProjsNeed();
  const items = OTHER_PROJS.items, view = otherProjsView(items);
  const filters = [["all", t("member.otherp_filter_all")], ["active", t("member.otherp_filter_active")]];
  const bar = `<div class="otherp-bar">`
    + `<label class="lgq otherp-qbox">${icon("search")}<input id="otherp-q" type="search" data-otherpq placeholder="${esc(t("member.otherp_search_ph"))}" value="${esc(OTHERP_UI.q)}" aria-label="${esc(t("member.otherp_search_aria"))}" autocomplete="off">`
    + `<button type="button" id="otherp-clr" class="otherp-clr" data-otherp="clear" aria-label="${esc(t("member.otherp_clear_aria"))}"${OTHERP_UI.q ? "" : " hidden"}>×</button></label>`
    + `<div class="otherp-bar-r"><div class="seg otherp-seg" role="group" aria-label="${esc(t("member.otherp_filter_aria"))}">${filters.map(([v, l]) =>
      `<button type="button" data-otherp="filter" data-v="${v}" class="${view.filter === v ? "on" : ""}" aria-pressed="${view.filter === v}">${esc(l)}</button>`).join("")}</div>`
    + `<span id="otherp-cnt" class="otherp-cnt sm mut num">${esc(otherProjsCountText(view.list.length, items.length, view.q, view.filter))}</span></div></div>`;
  return dHead(`<span class="fav">${icon("users")}</span>`, esc(t("member.otherp_drw_title")), esc(t("member.otherp_drw_sub")))
    + `<div class="db">${bar}<div id="otherp-list">${otherProjsListHtml(items, view)}</div></div>`;
}
async function pjAct(act, pid) {
  const isOwnerAct = (act === "owner" || act === "ownergo") && canChangeProjectOwner();
  const isDelAct = (act === "d" || act === "dgo") && canDeleteProject();
  if (!isOwnerAct && !isDelAct && !canWrite(pid)) return;
  if (act === "owner" && canChangeProjectOwner()) {
    const p = D.projects.find(x => x.id === pid) || (typeof otherProjOf === "function" ? otherProjOf(pid) : null);
    popToggle("owner", pid, {owner: p?.owner || ""});
    if (POP) accLoad("users");
    return render(false);
  }
  if (act === "d") {
    if (!canDeleteProject()) return;
    const e = (D.archived || []).find(e => e.id === pid);
    if (!e) return;
    popToggle("pd", pid, {revision: String(e.revision || e.t)});
    render(false);
    return scrollDrawerTo(document.getElementById("drwp"), document.querySelector("#drwp .pop"), 8, {block: "nearest"});
  }

  if (act === "a" || act === "r") {                  // 「归档」在抽屉底部：弹窗打开后滚进视野
    popToggle(act === "a" ? "pa" : "pr", pid); render(false);
    return scrollDrawerTo(document.getElementById("drwp"), document.querySelector("#drwp .pop"), 8, {block: "nearest"});
  } else {
    const P = POP, action = {ago: "archive", rgo: "restore", ownergo: "owner", dgo: "delete"}[act];
    const popup = {archive: "pa", restore: "pr", owner: "owner", delete: "pd"}[action];
    if (!action || !popIs(popup, pid) || P.busy ||
        (action === "owner" && !canChangeProjectOwner()) || (action === "delete" && !canDeleteProject())) return;
    P.busy = true; P.err = null; render(false);
    try {
      const r = await postJSON(`project/${action}`, {project: pid, ...(action === "owner" ? {owner: P.owner} : {}),
        ...(action === "delete" ? {revision: P.revision} : {})});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || "HTTP " + r.status);
      if (POP === P) popClose();
      PJMSG = action === "owner" ? {pid, msg: j.msg} : j.msg;
      const message = PJMSG;
      setTimeout(() => { if (PJMSG === message) { PJMSG = null; render(false); } }, 60000);
      if (action === "delete") {
        D.archived = (D.archived || []).filter(e => e.id !== pid || String(e.revision || e.t) !== P.revision);
        destroyFrame(pid, {keepView: false});
        invalidateOverviewPoll();
        render(false);
        return poll();
      }
      if (action === "restore") {
        D.archived = (D.archived || []).filter(e => e.id !== pid);
        ARCH_UI.open.delete(pid);
        invalidateOverviewPoll();
        render(false);
        return poll();
      }
      if (action === "archive") {
        D.projects = (D.projects || []).filter(p => p.id !== pid);
        invalidateOverviewPoll();
        destroyFrame(pid, {keepView: false}); BG = null; nav(DH.arch());       // 项目页没了：立即销毁旧 iframe，回到总览看回执
        return poll();
      }
      if (action === "owner") {
        const p = D.projects.find(x => x.id === pid);
        if (p) p.owner = P.owner || null;
        if (typeof otherProjsNeed === "function") otherProjsNeed(true);
        invalidateOverviewPoll();
        render(false);
        return poll();
      }
      return collectNow(true, pid);
    } catch (e) { if (POP === P) { P.busy = false; P.err = e.message || String(e); } }
  }
  render(false);
}
// 项目配置的按钮（#122，#133）：单项还原 undo:键[,键]、计划项上移下移、里程碑删加、看改动、撤销、保存。头一下就生成草稿（cfgEdit）
async function cfgAct(act, pid) {
  const p = D.projects.find(x => x.id === pid);
  if (!p?.cfg || !canWrite(p.id)) return;
  const E = cfgEdit(p), v = E.v, [a, k] = act.split(":"), i = +k;
  if (a !== "diff" && a !== "save") { E.err = E.field = null; if (CFMSG?.pid === pid) CFMSG = null; }
  if (a === "undo") for (const f of k.split(",")) {
    CF_CUSTOM.delete(`${pid}:${f}`);
    if (f in v.alerts) v.alerts[f] = E.base.alerts[f];
    else v[f] = structuredClone(E.base[f]);
  }
  else if (a === "up" || a === "down") { const j = a === "up" ? i - 1 : i + 1; if (v.groups[j]) [v.groups[i], v.groups[j]] = [v.groups[j], v.groups[i]]; }
  else if (a === "mdel") v.markers.splice(i, 1);
  else if (a === "madd") v.markers.push({date: cfDayAdd(cfDayStr(D.generated), 7), label: ""});
  else if (a === "diff") E.show = !E.show;
  else if (a === "reset") { delete CFE[pid]; for (const ck of [...CF_CUSTOM]) if (ck.startsWith(pid + ":")) CF_CUSTOM.delete(ck); }
  else if (a === "save") {
    const set = cfgDiff(E.base, v);
    if (!Object.keys(set).length || Object.keys(cfgErrs(p.cfg.spec || {}, set)).length) return render(false);
    E.busy = true; E.err = E.field = null; render(false);
    try {
      const r = await postJSON("project/config", {project: pid, set});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw Object.assign(new Error(j.error || "HTTP " + r.status), {field: j.field});
      delete CFE[pid]; for (const ck of [...CF_CUSTOM]) if (ck.startsWith(pid + ":")) CF_CUSTOM.delete(ck);
      const cur = CFMSG = {pid, msg: j.msg};
      setTimeout(() => { if (CFMSG === cur) { CFMSG = null; render(false); } }, 60000);
      return collectNow(true, pid);
    } catch (e) { if (CFE[pid]) Object.assign(CFE[pid], {busy: false, err: e.message || String(e), field: e.field || null}); }
  }
  render(false);
}
function cfgSelChange(t) {
  const pid = t.dataset.p, k = t.dataset.cfsel, p = D.projects.find(x => x.id === pid);
  if (!p?.cfg || !k || !canWrite(p.id)) return;
  const E = cfgEdit(p), val = t.dataset.v ?? t.value;
  E.err = E.field = null; if (CFMSG?.pid === pid) CFMSG = null;
  if (val === "__custom__") {
    CF_CUSTOM.add(`${pid}:${k}`);
    render(false);
    const inp = document.querySelector?.(`#cfgsec input[data-cf="${CSS.escape ? CSS.escape(k) : k}"]`);
    if (inp) { inp.focus?.(); inp.select?.(); }
    return;
  }
  CF_CUSTOM.delete(`${pid}:${k}`);
  E.v[k] = val;
  render(false);
}
// 控件的输入只记进草稿（data-cf：字段名；g:N / gc:N 计划项的名字与颜色，md:N / mt:N / ml:N 里程碑的日期、时刻、名字，a:键 告警阈值，logon 日志静默的开关）。
// 能打字的控件（与取色框拖着时）只就地换展示块（cfgPatch），焦点离开后整页重画（PENDING）；开关、取色选定直接重画
function cfgInput(t, how) {
  const p = D.projects.find(x => x.id === t.dataset.p);
  if (!p?.cfg || !canWrite(p.id)) return;
  const E = cfgEdit(p), v = E.v, k = t.dataset.cf, [a, n] = k.split(":"), i = +n;
  E.err = E.field = null; if (CFMSG?.pid === p.id) CFMSG = null;
  if (k === "auto_groups") v.auto_groups = t.checked;
  else if (k === "logon") v.alerts.log_silent_min = t.checked ? String(+E.base.alerts.log_silent_min > 0 ? E.base.alerts.log_silent_min : 30) : "0";
  else if (a === "g") v.groups[i].label = t.value;
  else if (a === "gc") v.groups[i].color = t.value;
  else if (a === "md" || a === "mt") {
    const m = v.markers[i], [d, hm = ""] = m.date.split(" "), nd = a === "md" ? t.value : d, nh = a === "mt" ? t.value : hm;
    m.date = nd + (nh ? " " + nh : "");
  } else if (a === "ml") v.markers[i].label = t.value;
  else if (a === "a") v.alerts[n] = t.value;
  else v[k] = t.value;
  if (typingEl(t) || (t.type === "color" && how === "input")) { PENDING = true; cfgPatch(p.id); }
  else render(false);
}
// 计划项拖动排顺序（common.js 的 sortBind；键盘用 ↑↓ 按钮）：松手落在哪就插到哪，只改草稿；拖着时挡住的重画（PENDING）松手后补
sortBind({handle: ".gp-hd[data-sort]", row: ".gp-row[data-gi]", cover: ".cf-save", drop(row, from, to) {
  const p = D.projects.find(x => x.id === row.dataset.p);
  if (from !== to && p?.cfg && canWrite(p.id)) { const gs = cfgEdit(p).v.groups, [x] = gs.splice(from, 1); gs.splice(to, 0, x); }
  if (from !== to || PENDING) render(false);
}});
// 项目里程碑拖动改日期与点击轴空白处快速新增（common.js 的 bindAxisSlider，points 模式）
bindAxisSlider("proj-markers", {
  read(root) {
    const pid = root.getAttribute("data-p") || "";
    const p = D.projects.find(x => x.id === pid);
    if (!p?.cfg) return null;
    const X = cfgCtx(p);
    const ms = X.v.markers.map((m, i) => ({...m, i, t: cfTs(m.date)})).filter(m => m.t != null);
    const span = cfMarkerSpan(ms, D.generated);
    const attrLo = Number(root.getAttribute("data-lo")), attrHi = Number(root.getAttribute("data-hi"));
    const lo = Number.isFinite(attrLo) && Number.isFinite(attrHi) && attrHi > attrLo ? attrLo : span.lo;
    const hi = Number.isFinite(attrLo) && Number.isFinite(attrHi) && attrHi > attrLo ? attrHi : span.hi;
    return {
      mode: "points",
      pid,
      stops: [lo, hi],
      points: ms.map(m => ({key: String(m.i), val: m.t})),
      snap: ts => cfMarkerSnapTs(ts),
      step: (val, dir, big, key) => cfMarkerStepDay(val, dir * (big ? 7 : 1), X.v.markers[+key]?.date || ""),
      allowAdd: X.write,
      disabled: !X.write,
      formatPoint(key, val) {
        const m = X.v.markers[+key];
        const day = cfDayStr(val);
        const shortDay = day.slice(5, 10);
        const full = cfMarkerWithDay(m, day);
        const t = cfTs(full) ?? val;
        const customLbl = String(m?.label || "").trim();
        return {
          sub: shortDay,
          ...(customLbl ? {} : {label: shortDay}),
          valText: full,
          gone: t < D.generated,
        };
      },
    };
  },
  preview(root, ch) {
    const p = D.projects.find(x => x.id === ch.cfg.pid);
    const i = +ch.key;
    const m = p?.cfg ? (CFE[p.id]?.v || cfgDraft(p.cfg, p)).markers[i] : null;
    if (!m) return;
    const full = ch.cancelled ? m.date : cfMarkerWithDay(m, cfDayStr(ch.val));
    cfMarkerSyncRowDom(ch.cfg.pid, i, full, D.generated);
  },
  commit(root, ch) {
    const p = D.projects.find(x => x.id === ch.cfg.pid);
    if (!p?.cfg || !canWrite(p.id)) return;
    const E = cfgEdit(p), i = +ch.key, m = E.v.markers[i];
    if (!m) return;
    E.err = E.field = null; if (CFMSG?.pid === ch.cfg.pid) CFMSG = null;
    m.date = cfMarkerWithDay(m, cfDayStr(ch.val));
    render(false);
    if (ch.viaKey) {
      document.querySelector?.(`#cfgsec [data-ax="proj-markers"] [data-ax-thumb="${i}"]`)?.focus?.({preventScroll: true});
    }
  },
  addAt(root, val, cfg) {
    const p = D.projects.find(x => x.id === cfg.pid);
    if (!p?.cfg || !canWrite(p.id)) return;
    const E = cfgEdit(p);
    E.err = E.field = null; if (CFMSG?.pid === cfg.pid) CFMSG = null;
    E.v.markers.push({date: cfDayStr(val), label: ""});
    render(false);
  },
});

/* ---------- 独立单一职责抽屉：「运维代操作」（#/p/<id>/maintenance，#1843 PR-2） ----------
   仅内网主看板管理员在他人活跃项目上可打开；预检→确认→回执三步走，不确定态严禁一键重试，原因与确认不落本地存储或 URL。 */
const MAINT_STATUS_DELAYS = [1500, 3000, 6000];
let MAINT = null;
function maintStopStatusPoll(st) {
  if (st && st.statusTimer) {
    clearTimeout(st.statusTimer);
    st.statusTimer = 0;
  }
}
function maintScheduleStatusPoll(st) {
  if (!st || MAINT !== st || !st.submitUncertain || !st.operationId || st.statusBusy || st.statusAutoDone || st.statusTimer) return;
  if (st.statusAutoTries >= MAINT_STATUS_DELAYS.length) {
    st.statusAutoDone = true;
    return;
  }
  const opSeq = st.opSeq, oid = st.operationId, delay = MAINT_STATUS_DELAYS[st.statusAutoTries];
  const timer = setTimeout(() => {
    st.statusTimer = 0;
    if (MAINT !== st || st.opSeq !== opSeq || st.operationId !== oid || !st.submitUncertain || st.statusAutoDone) return;
    st.statusAutoTries += 1;
    void maintQueryStatus({auto: true});
  }, delay);
  if (timer && typeof timer.unref === "function") timer.unref();
  st.statusTimer = timer;
}
function maintLeave() { maintStopStatusPoll(MAINT); MAINT = null; }
function maintNewOpId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") return crypto.randomUUID();
  const chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
  const buf = typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function" ? crypto.getRandomValues(new Uint8Array(24)) : null;
  let out = "op_";
  for (let i = 0; i < 24; i++) out += chars[(buf ? buf[i] : Math.floor(Math.random() * 256)) % chars.length];
  return out;
}
function maintFresh(pid) {
  return {
    project: pid, seq: 1, opSeq: 0,
    meChecked: false, meOk: false, meErr: "",
    loading: false, loadErr: "", queues: [], queueKey: "", jobId: "",
    previewBusy: false, preview: null, previewAt: 0, previewErr: "",
    reason: "", confirmed: false,
    submitBusy: false, submitErr: "", submitUncertain: false, operationId: "", receipt: null,
    statusBusy: false, statusErr: "", statusTimer: 0, statusAutoTries: 0, statusAutoDone: false,
  };
}
function maintResetForm(st) {
  maintStopStatusPoll(st);
  st.opSeq += 1;
  st.previewBusy = false; st.preview = null; st.previewAt = 0; st.previewErr = "";
  st.reason = ""; st.confirmed = false;
  st.submitBusy = false; st.submitErr = ""; st.submitUncertain = false; st.operationId = ""; st.receipt = null;
  st.statusBusy = false; st.statusErr = ""; st.statusAutoTries = 0; st.statusAutoDone = false;
}
function maintExtractQueues(snap) {
  const lanes = Array.isArray(snap?.lanes) ? snap.lanes : [];
  const jobs = Array.isArray(snap?.jobs) ? snap.jobs : [];
  const laneById = new Map();
  for (const l of lanes) if (l && l.id) laneById.set(l.id, l);
  const byKey = new Map();
  for (const j of jobs) {
    if (!j || j.status !== "failed" || !j.id || !j.lane) continue;
    const l = laneById.get(j.lane);
    const host = String(l?.host || "").trim(), root = nrm(l?.root || "").trim(), queue = String(l?.queue || "").trim();
    if (!host || !root || !queue) continue;
    const key = `${host}\n${root}\n${queue}`;
    let grp = byKey.get(key);
    if (!grp) {
      grp = {key, host, root, queue, label: String(l?.label || `${host} · ${queue}`), joint: !!l?.joint, pools: Array.isArray(l?.pools) ? [...l.pools] : [], failed: [], seen: new Set()};
      byKey.set(key, grp);
    }
    const jid = String(j.id);
    if (!grp.seen.has(jid)) {
      grp.seen.add(jid);
      grp.failed.push({id: jid, fail_reason: String(j.fail_reason || ""), last_line: String(j.last_line || "")});
    }
  }
  return [...byKey.values()].map(({seen: _s, ...rest}) => rest);
}
const maintReasonValid = s => {
  const raw = String(s ?? ""), trimmed = raw.trim();
  return trimmed.length >= 4 && trimmed.length <= 200 && !/[\u0000-\u001f\u007f\u2028\u2029]/.test(raw);
};
const maintPreviewExpired = st => !!st?.preview && Date.now() >= st.previewAt + (Number(st.preview.expires_in) || 120) * 1000;
const maintIsCompleteReceipt = (body, oid) => !!(body && typeof body === "object" && body.operation_id === oid && ["succeeded", "rejected", "in_progress", "unknown"].includes(body.result));
const maintCurQueue = st => st?.queues.find(q => q.key === st.queueKey) || null;
const maintHintText = (raw, fallbackKey) => {
  const s = String(raw || "").trim();
  if (!s) return t(fallbackKey);
  return langResolved() === "en" && /[\u4e00-\u9fff]/.test(s) ? t(fallbackKey) : s;
};
async function maintLoad(st) {
  const seq = st.seq;
  st.loading = true; st.loadErr = ""; st.meErr = "";
  const alive = () => MAINT === st && st.seq === seq;
  try {
    const r = await api("api/me?primary=1", {cache: "no-store"}, {retry: false, timeoutMs: 10000});
    const j = await r.json().catch(() => null);
    if (!alive()) return;
    st.meChecked = true;
    if (r.ok && j?.entry === "lan" && j?.maintenance_retry === true) {
      st.meOk = true;
    } else {
      st.meOk = false;
      st.meErr = r.status === 409 ? t("admin.maint_drw_standby") : (j?.error || t("admin.maint_drw_denied"));
      st.loading = false;
      return render(false);
    }
  } catch (e) {
    if (!alive()) return;
    st.meChecked = true; st.meOk = false; st.loading = false;
    st.meErr = e?.message || t("admin.maint_drw_denied");
    return render(false);
  }
  try {
    const r = await api(`p/${encodeURIComponent(st.project)}/snapshot.json`, {cache: "no-store"}, {retry: false, timeoutMs: 15000});
    const j = await r.json().catch(() => null);
    if (!alive()) return;
    if (!r.ok || !j) throw new Error(j?.error || t("admin.maint_drw_err_http", {status: r.status}));
    st.queues = maintExtractQueues(j);
    const keepQ = st.queues.find(q => q.key === st.queueKey) || st.queues[0] || null;
    st.queueKey = keepQ ? keepQ.key : "";
    const keepJ = keepQ?.failed.find(x => x.id === st.jobId) || keepQ?.failed[0] || null;
    st.jobId = keepJ ? keepJ.id : "";
  } catch (e) {
    if (!alive()) return;
    st.loadErr = t("admin.maint_drw_load_err", {err: e?.message || String(e)});
  } finally {
    if (alive()) { st.loading = false; render(false); }
  }
}
function maintSelectQueue(key) {
  const st = MAINT;
  if (!st || st.previewBusy || st.submitBusy || st.submitUncertain) return;
  const q = st.queues.find(x => x.key === key);
  if (!q || q.key === st.queueKey) return render("keep");
  st.queueKey = q.key;
  st.jobId = q.failed[0]?.id || "";
  maintResetForm(st);
  render("keep");
}
function maintSelectJob(jobId) {
  const st = MAINT;
  if (!st || st.previewBusy || st.submitBusy || st.submitUncertain) return;
  const q = maintCurQueue(st);
  if (!q || !q.failed.some(x => x.id === jobId) || jobId === st.jobId) return render("keep");
  st.jobId = jobId;
  maintResetForm(st);
  render("keep");
}
function maintInput(el) {
  const st = MAINT;
  if (!st || st.submitBusy || st.submitUncertain) return;
  if (el?.dataset?.maintf === "reason") {
    st.reason = String(el.value ?? "");
    const btn = /** @type {HTMLButtonElement | null} */ (document.querySelector?.('#drwp [data-maint="submit"]') || null);
    const hint = document.querySelector?.("#drwp #maint-submit-why");
    const ready = !!st.preview && !maintPreviewExpired(st) && maintReasonValid(st.reason) && st.confirmed === true;
    if (btn) btn.disabled = !ready;
    if (hint) hint.textContent = ready ? "" : maintDisabledWhy(st);
  } else if (el?.dataset?.maintf === "confirmed") {
    st.confirmed = !!el.checked;
    render("keep");
  }
}
async function maintPreview() {
  const st = MAINT, q = maintCurQueue(st);
  if (!st || !st.meOk || !q || !st.jobId || st.previewBusy || st.submitBusy || st.submitUncertain) return;
  const opSeq = ++st.opSeq;
  const alive = () => MAINT === st && st.opSeq === opSeq;
  st.previewBusy = true; st.previewErr = ""; st.preview = null; st.receipt = null; st.submitErr = ""; st.operationId = "";
  st.reason = ""; st.confirmed = false;
  render("keep");
  const payload = {action: "retry", project: st.project, host: q.host, root: q.root, jobs: q.queue, job: st.jobId};
  try {
    const r = await postJSON("api/maintenance/preview", payload, {retry: false, timeoutMs: 20000});
    const body = await r.json().catch(() => null);
    if (!alive()) return;
    if (!r.ok || !body?.ok || !body?.eligible || typeof body?.preview_id !== "string" || !body.preview_id) {
      st.previewErr = body?.error || t("admin.maint_drw_err_http", {status: r.status});
    } else {
      st.preview = body;
      st.previewAt = Date.now();
    }
  } catch (e) {
    if (!alive()) return;
    st.previewErr = e?.message || t("admin.maint_drw_err_network");
  } finally {
    if (alive()) { st.previewBusy = false; render("keep"); }
  }
}
async function maintSubmit() {
  const st = MAINT;
  if (!st || !st.meOk || !st.preview || maintPreviewExpired(st) || st.confirmed !== true || !maintReasonValid(st.reason) || st.previewBusy || st.submitBusy || st.submitUncertain) return;
  const oid = maintNewOpId();
  const opSeq = ++st.opSeq;
  const alive = () => MAINT === st && st.opSeq === opSeq;
  const payload = {preview_id: st.preview.preview_id, operation_id: oid, confirmed: true, reason: st.reason.trim()};
  st.operationId = oid; st.submitBusy = true; st.submitErr = ""; st.receipt = null; st.statusErr = "";
  render("keep");
  try {
    const r = await postJSON("api/maintenance/retry", payload, {retry: false, timeoutMs: 25000});
    const body = await r.json().catch(() => null);
    if (!alive()) return;
    const complete = maintIsCompleteReceipt(body, oid);
    const hasOpMeta = !!(body && typeof body === "object" && (
      "operation_id" in body || "result" in body || body.maybe === true || body.error_code === "in_progress"
    ));
    // 执行前就被服务端拒绝且未登记操作：不锁不确定态，保留表单与预览以便直接修正重提
    const preExecReject = !!(body && typeof body === "object" && !hasOpMeta && (
      r.status === 400 || r.status === 403 || r.status === 404 || r.status === 413
      || (r.status === 409 && body.standby === true)
    ));
    if (preExecReject) {
      st.submitUncertain = false; st.receipt = null; st.operationId = "";
      st.submitErr = (typeof body.error === "string" && body.error)
        || (body.standby === true ? t("admin.maint_drw_standby") : t("admin.maint_drw_err_http", {status: r.status}));
    } else if (!complete || r.status === 502 || body.result === "unknown" || body.maybe === true || body.result === "in_progress" || body.error_code === "in_progress") {
      st.submitUncertain = true; st.preview = null; st.confirmed = false;
      st.receipt = complete ? body : null;
      st.submitErr = (body && typeof body.error === "string" && body.error) || t("admin.maint_drw_err_network");
      st.statusAutoTries = 0; st.statusAutoDone = false;
      maintScheduleStatusPoll(st);
    } else if (r.ok && body.result === "succeeded") {
      st.submitUncertain = false; st.receipt = body; st.preview = null; st.reason = ""; st.confirmed = false;
      maintStopStatusPoll(st);
    } else {
      st.submitUncertain = false; st.receipt = body;
      st.submitErr = body.error || t("admin.maint_drw_err_http", {status: r.status});
      if (body.error_code === "stale_preview") { st.preview = null; st.confirmed = false; }
      maintStopStatusPoll(st);
    }
  } catch (e) {
    if (!alive()) return;
    st.submitUncertain = true; st.preview = null; st.confirmed = false; st.receipt = null;
    st.submitErr = e?.message || t("admin.maint_drw_err_network");
    st.statusAutoTries = 0; st.statusAutoDone = false;
    maintScheduleStatusPoll(st);
  } finally {
    if (alive()) { st.submitBusy = false; render("keep"); }
  }
}
async function maintQueryStatus(opts = {}) {
  const st = MAINT;
  if (!st || !st.operationId || st.statusBusy) return;
  if (!opts.auto) maintStopStatusPoll(st);
  const opSeq = st.opSeq, oid = st.operationId;
  const alive = () => MAINT === st && st.opSeq === opSeq && st.operationId === oid;
  st.statusBusy = true; st.statusErr = "";
  render("keep");
  let stopAuto = false;
  try {
    const r = await api(`api/maintenance/operations/${encodeURIComponent(oid)}`, {cache: "no-store"}, {retry: false, timeoutMs: 15000});
    const body = await r.json().catch(() => null);
    if (!alive()) return;
    if (r.status === 404) {
      st.submitUncertain = true; st.statusErr = t("admin.maint_drw_status_missing");
      stopAuto = true;
    } else if (!r.ok || !maintIsCompleteReceipt(body, oid)) {
      st.submitUncertain = true; st.statusErr = (body && typeof body.error === "string" && body.error) || t("admin.maint_drw_err_network");
    } else {
      st.receipt = body;
      if (body.result === "succeeded" || body.result === "rejected") {
        st.submitUncertain = false;
        stopAuto = true;
      } else {
        st.submitUncertain = true;
      }
    }
  } catch (e) {
    if (!alive()) return;
    st.submitUncertain = true; st.statusErr = e?.message || t("admin.maint_drw_err_network");
  } finally {
    if (alive()) {
      st.statusBusy = false;
      if (stopAuto) {
        st.statusAutoDone = true;
        maintStopStatusPoll(st);
      } else if (st.submitUncertain) {
        if (st.statusAutoTries < MAINT_STATUS_DELAYS.length && !st.statusAutoDone) maintScheduleStatusPoll(st);
        else st.statusAutoDone = true;
      }
      render("keep");
    }
  }
}
function maintAct(act) {
  const st = MAINT;
  if (!st) return;
  if (act === "reload") { st.seq += 1; maintResetForm(st); maintLoad(st); return render("keep"); }
  if (act === "preview") return maintPreview();
  if (act === "submit") return maintSubmit();
  if (act === "status") return maintQueryStatus();
}
function maintDisabledWhy(st) {
  if (!st.preview) return t("admin.maint_drw_submit_need_preview");
  if (maintPreviewExpired(st)) return t("admin.maint_drw_preview_expired");
  if (!maintReasonValid(st.reason)) return t("admin.maint_drw_submit_need_reason");
  if (st.confirmed !== true) return t("admin.maint_drw_submit_need_confirm");
  return "";
}
function maintPreviewCard(st) {
  const pv = st.preview;
  if (!pv) return "";
  const expired = maintPreviewExpired(st);
  const pools = Array.isArray(pv.active_pools) ? pv.active_pools.filter(Boolean) : [];
  const reduced = pv.joint_state === "reduced";
  const reducedHtml = reduced
    ? `<div class="maint-reduced" role="alert" data-maint-reduced="1"><b>${esc(maintHintText(pv.joint_hint, "admin.maint_drw_reduced_title"))}</b>${pools.length ? `<div>${esc(t("admin.maint_drw_reduced_pools", {pools: pools.join(t("common.joint_pools_sep"))}))}</div>` : ""}</div>`
    : "";
  const poolsRow = !reduced && pools.length
    ? `<dt>${esc(t("admin.maint_drw_k_pools"))}</dt><dd>${esc(pools.join(t("common.joint_pools_sep")))}</dd>`
    : "";
  return `${reducedHtml}<dl class="maint-kv" data-maint-preview="1">`
    + `<dt>${esc(t("admin.maint_drw_k_owner"))}</dt><dd>${esc(pv.owner || "—")}</dd>`
    + `<dt>${esc(t("admin.maint_drw_k_actor"))}</dt><dd>${esc(pv.actor || "—")}</dd>`
    + `<dt>${esc(t("admin.maint_drw_target_host"))}</dt><dd><code>${esc(pv.host || "")}</code></dd>`
    + `<dt>${esc(t("admin.maint_drw_target_root"))}</dt><dd><code>${esc(pv.root || "")}</code></dd>`
    + `<dt>${esc(t("admin.maint_drw_target_queue"))}</dt><dd><code>${esc(pv.queue || "")}</code></dd>`
    + `<dt>${esc(t("admin.maint_drw_target_job"))}</dt><dd><code>${esc(pv.job || "")}</code></dd>`
    + `<dt>${esc(t("admin.maint_drw_k_status"))}</dt><dd><span class="badge b-bad tag-sm">${esc(maintenanceStateLabel(pv.status || "failed"))}</span></dd>`
    + poolsRow
    + `<dt>${esc(t("admin.maint_drw_k_effect"))}</dt><dd>${esc(pv.effect || "")}</dd>`
    + `</dl><div class="sm ${expired ? "rn-err" : "mut"}">${esc(expired ? t("admin.maint_drw_preview_expired") : t("admin.maint_drw_preview_ttl", {s: Number(pv.expires_in) || 120}))}</div>`;
}
function maintReceiptCard(st) {
  if (!st.receipt && !st.submitUncertain) return "";
  const rc = st.receipt;
  const oid = rc?.operation_id || st.operationId;
  const meta = rc ? maintenanceResultMeta(rc.result) : maintenanceResultMeta("unknown");
  const rows = [];
  if (oid) rows.push([t("admin.maint_drw_k_opid"), `<code data-maint-opid="1">${esc(oid)}</code>`]);
  if (rc?.result) rows.push([t("admin.maint_drw_k_result"), `<span class="badge b-${meta.tone} tag-sm">${esc(meta.label)}</span>`]);
  if (rc?.t) rows.push([t("admin.maint_drw_k_time"), esc(ts(rc.t))]);
  if (rc?.owner) rows.push([t("admin.maint_drw_k_owner"), esc(rc.owner)]);
  if (rc?.actor) rows.push([t("admin.maint_drw_k_actor"), esc(rc.actor)]);
  if (rc?.queue) rows.push([t("admin.maint_drw_target_queue"), `<code>${esc(rc.queue)}</code>`]);
  if (rc?.job) rows.push([t("admin.maint_drw_target_job"), `<code>${esc(rc.job)}</code>`]);
  if (rc?.before || rc?.after) rows.push([t("admin.maint_drw_k_state"), esc(`${maintenanceStateLabel(rc.before)} → ${maintenanceStateLabel(rc.after)}`)]);
  if (rc?.reason) rows.push([t("admin.maint_drw_k_reason"), esc(rc.reason)]);
  if (rc?.retried != null) rows.push([t("admin.maint_drw_k_retried"), esc(Array.isArray(rc.retried) ? rc.retried.join(", ") : String(rc.retried))]);
  if (rc?.retry_seq != null) rows.push([t("admin.maint_drw_k_seq"), esc(String(rc.retry_seq))]);
  if (rc?.state_id != null) rows.push([t("admin.maint_drw_k_stateid"), `<code>${esc(String(rc.state_id))}</code>`]);
  if (rc?.notification) rows.push([t("admin.maint_drw_k_notify"), esc(maintenanceDeliveryLabel(rc.notification))]);
  if (rc?.wake) rows.push([t("admin.maint_drw_k_wake"), esc(maintenanceDeliveryLabel(rc.wake))]);
  const warns = [
    st.submitErr ? `<div class="rn-err">${esc(st.submitErr)}</div>` : "",
    rc?.error && rc.error !== st.submitErr ? `<div class="rn-err">${esc(rc.error)}</div>` : "",
    rc?.audit_warning ? `<div class="maint-warn">${esc(t("admin.maint_drw_warn_audit", {msg: rc.audit_warning}))}</div>` : "",
    rc?.state_warning ? `<div class="maint-warn">${esc(t("admin.maint_drw_warn_state", {msg: rc.state_warning}))}</div>` : "",
    st.statusErr ? `<div class="rn-err">${esc(st.statusErr)}</div>` : "",
  ].filter(Boolean).join("");
  const autoPolling = !!(st.submitUncertain && !st.statusAutoDone && (st.statusTimer || st.statusBusy));
  const uncMsg = autoPolling
    ? t("admin.maint_drw_uncertain_polling", {n: Math.min(MAINT_STATUS_DELAYS.length, Math.max(1, st.statusAutoTries + (st.statusBusy ? 0 : 1))), max: MAINT_STATUS_DELAYS.length})
    : t("admin.maint_drw_uncertain_warn");
  const uncHtml = st.submitUncertain
    ? `<div class="maint-uncertain" role="alert" data-maint-uncertain="1"${autoPolling ? ' data-maint-polling="1"' : ""}>${esc(uncMsg)}</div>`
      + `<div class="maint-acts"><button type="button" class="btn pri" data-maint="status"${st.statusBusy ? " disabled" : ""}>${esc(t(st.statusBusy ? "admin.maint_drw_status_busy" : "admin.maint_drw_status_btn"))}</button></div>`
    : "";
  return dSec(esc(t("admin.maint_drw_step3_title")), `${uncHtml}${warns}${rows.length ? `<dl class="maint-kv">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join("")}</dl>` : ""}`);
}
function maintDrawer(id) {
  const p = D.projects.find(x => x.id === id), meta = !p ? D.proj_meta?.[id] : null, op = typeof otherProjOf === "function" ? otherProjOf(id) : null;
  const title = p?.title || meta?.title || op?.title || id;
  const head = dHead(`<span class="fav">${icon("shield")}</span>`, esc(t("admin.maint_drw_title")), esc(t("admin.maint_drw_sub", {title, id})));
  if (!canOpenMaintenance(id)) {
    return `${head}<div class="db"><div class="card empty">${esc(t("admin.maint_drw_denied"))}</div></div>`;
  }
  if (!MAINT || MAINT.project !== id) {
    maintLeave();
    MAINT = maintFresh(id);
    maintLoad(MAINT);
  }
  const st = MAINT;
  const scope = `<div class="maint-scope">${esc(t("admin.maint_drw_scope"))}</div>`;
  if (!st.meChecked) return `${head}<div class="db"><div class="maint-body">${scope}<div class="card empty">${esc(t("admin.maint_drw_checking"))}</div></div></div>`;
  if (!st.meOk) return `${head}<div class="db"><div class="maint-body">${scope}<div class="card empty"><div class="rn-err">${esc(st.meErr || t("admin.maint_drw_denied"))}</div></div></div></div>`;
  if (st.loading && !st.queues.length) return `${head}<div class="db"><div class="maint-body">${scope}<div class="card empty">${esc(t("admin.maint_drw_loading"))}</div></div></div>`;
  if (st.loadErr) {
    return `${head}<div class="db"><div class="maint-body">${scope}<div class="card empty"><div class="rn-err">${esc(st.loadErr)}</div><button type="button" class="btn mini-btn" data-maint="reload">${esc(t("admin.maint_drw_retry_load"))}</button></div></div></div>`;
  }
  if (!st.queues.length) return `${head}<div class="db"><div class="maint-body">${scope}<div class="card empty">${esc(t("admin.maint_drw_empty"))}</div></div></div>`;
  const q = maintCurQueue(st) || st.queues[0];
  const lockPick = st.previewBusy || st.submitBusy || st.submitUncertain;
  const qMenu = filterMenu({
    key: "maint:queue",
    cls: "fm-form",
    prefix: t("admin.maint_drw_queue_pfx"),
    value: q.key,
    active: true,
    disabled: lockPick,
    open: popIs("menu:fm:maint:queue", ""),
    ariaLabel: t("admin.maint_drw_queue_lbl"),
    searchPlaceholder: t("admin.maint_drw_queue_search"),
    options: st.queues.map(x => ({value: x.key, label: t("admin.maint_drw_queue_opt", {label: `${x.host} · ${x.queue}`, n: x.failed.length}), search: `${x.host} ${x.root} ${x.queue} ${x.label}`})),
  });
  const jMenu = filterMenu({
    key: "maint:job",
    cls: "fm-form",
    prefix: t("admin.maint_drw_job_pfx"),
    value: st.jobId,
    active: true,
    disabled: lockPick,
    open: popIs("menu:fm:maint:job", ""),
    ariaLabel: t("admin.maint_drw_job_lbl"),
    searchPlaceholder: t("admin.maint_drw_job_search"),
    options: q.failed.map(x => ({value: x.id, label: x.id, search: `${x.id} ${x.fail_reason} ${x.last_line}`})),
  });
  const pickSec = dSec(esc(t("admin.maint_drw_target_title")),
    `<div class="maint-pick-row"><div class="maint-pick-item"><span class="maint-pick-k">${esc(t("admin.maint_drw_queue_lbl"))}</span>${qMenu}</div>`
    + `<div class="maint-pick-item"><span class="maint-pick-k">${esc(t("admin.maint_drw_job_lbl"))}</span>${jMenu}</div></div>`
    + `<dl class="maint-kv" style="margin-top:8px"><dt>${esc(t("admin.maint_drw_target_host"))}</dt><dd><code>${esc(q.host)}</code></dd>`
    + `<dt>${esc(t("admin.maint_drw_target_root"))}</dt><dd><code>${esc(q.root)}</code></dd>`
    + `<dt>${esc(t("admin.maint_drw_target_queue"))}</dt><dd><code>${esc(q.queue)}</code></dd>`
    + `<dt>${esc(t("admin.maint_drw_target_job"))}</dt><dd><code>${esc(st.jobId)}</code></dd></dl>`);
  const receiptSec = maintReceiptCard(st);
  if (st.submitUncertain) {
    return `${head}<div class="db"><div class="maint-body">${scope}${pickSec}${receiptSec}</div></div>`;
  }
  const pvDis = st.previewBusy || st.submitBusy || !st.jobId;
  const step1 = dSec(esc(t("admin.maint_drw_step1_title")),
    `<div class="maint-acts"><button type="button" class="btn${st.preview ? "" : " pri"}" data-maint="preview"${pvDis ? " disabled" : ""}>${esc(t(st.previewBusy ? "admin.maint_drw_preview_busy" : st.preview ? "admin.maint_drw_preview_rebtn" : "admin.maint_drw_preview_btn"))}</button></div>`
    + (st.previewErr ? `<div class="rn-err">${esc(st.previewErr)}</div>` : "")
    + maintPreviewCard(st));
  const submitReady = !!st.preview && !maintPreviewExpired(st) && maintReasonValid(st.reason) && st.confirmed === true && !st.submitBusy;
  const step2 = st.preview
    ? dSec(esc(t("admin.maint_drw_step2_title")),
      `<div class="maint-form">`
      + `<label class="maint-field"><span>${esc(t("admin.maint_drw_reason_lbl"))}</span>`
      + `<input type="text" class="ain" id="maint-reason" maxlength="200" autocomplete="off" data-maintf="reason" placeholder="${esc(t("admin.maint_drw_reason_ph"))}" value="${esc(st.reason)}"${st.submitBusy ? " disabled" : ""}>`
      + `<span class="sm mut">${esc(t("admin.maint_drw_reason_hint"))}</span></label>`
      + `<label class="maint-check${st.confirmed ? " is-on" : ""}"><input type="checkbox" id="maint-confirmed" data-maintf="confirmed"${st.confirmed ? " checked" : ""}${st.submitBusy ? " disabled" : ""}><span>${esc(t("admin.maint_drw_confirm_lbl"))}</span></label>`
      + (st.submitErr && !st.receipt ? `<div class="rn-err">${esc(st.submitErr)}</div>` : "")
      + `<div class="maint-acts"><button type="button" class="btn pri" data-maint="submit"${submitReady ? "" : " disabled"}>${esc(t(st.submitBusy ? "admin.maint_drw_submit_busy" : "admin.maint_drw_submit_btn"))}</button>`
      + `<span id="maint-submit-why" class="sm mut">${submitReady ? "" : esc(maintDisabledWhy(st))}</span></div></div>`)
    : "";
  return `${head}<div class="db"><div class="maint-body">${scope}${pickSec}${step1}${step2}${receiptSec}</div></div>`;
}
