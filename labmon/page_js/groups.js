/* ---------- 计划项 ---------- */
// 大量小规模并行时的紧凑视图（Issue #69）：计划项多于 groups 个时完成的全收进一行；在跑的多于 run 个时运行中卡按计划项分组、一个任务一行
// sq：收起行最多画几个小方块（#115）
const COMPACT = {groups: 8, run: 6, sq: 48};
// 点收起行的小方块（#115）：展开列表、滚到那一项那一行并闪一下。触屏没有悬停：第一次点只显示这一格的悬停（common.js 的 flashTip），3 秒内再点同一格才定位
const GSQ = {id: null, t: 0};
// 触屏没有悬停：同一格第一次点只看（悬停文字由 common.js 的 flashTip 显示），3 秒内再点同一格才动作；st 是各处自己的 {id, t}。鼠标总是动作
function tapTwice(st, id) {
  if (matchMedia("(hover: none)").matches && (st.id !== id || Date.now() - st.t > 3000)) { st.id = id; st.t = Date.now(); return false; }
  st.id = null; return true;
}
function gsqClick(id) {
  if (!tapTwice(GSQ, id)) return false;
  if (typeof V2_PG_ACTIVE !== "undefined" && V2_PG_ACTIVE) {
    SS.set("gdone", true);
    render();
    Promise.resolve().then(() => Promise.resolve()).then(() => {
      const row = document.querySelector?.(`details.gdone [data-gid="${CSS.escape(id)}"]`);
      if (!row) return;
      row.classList?.add?.("hl");
      row.scrollIntoView?.({block: "center"});
      pgTimeout(() => row.classList?.remove?.("hl"), 2500);
    });
    return true;
  }
  const d = document.querySelector("details.gdone"); if (!d) return false;
  d.open = true; SS.set("gdone", true);
  hydrateLazy(d);
  const row = d.querySelector(`[data-gid="${CSS.escape(id)}"]`); if (!row) return false;
  row.classList.add("hl"); row.scrollIntoView({block: "center"}); pgTimeout(() => row.classList.remove("hl"), 2500);
  return true;
}
function groupRowModel(g) {
  const gf = LS.get("gfilter", ""), active = gf === g.id;
  const gBar = segBar([[g.done, 1], [g.running, .5], [g.failed, 1, "var(--bad)"], [g.queued, .16]].map(([cnt, op, c]) => ({w: g.total ? cnt / g.total * 100 : 0, bg: c || g.color, op})), {cls: "meter", style: "margin:0;height:8px"});
  const st = g.status === "有失败" ? badge(t("member.page_grp_st_fail"), "b-bad") : g.status === "跑完待汇总" ? badge(t("member.page_grp_st_sum"), "b-warn") : g.status === "完成" ? badge(t("member.page_st_done"), "b-ok")
    : g.status === "未排队" ? `<span class="mut sm">${esc(t("member.page_grp_st_unq"))}</span>` : `<span class="sm num">${tsNear(g.eta_ts)}</span>`;
  const rowTip = t("member.page_grp_tip", {label: g.label, done: g.done, run: g.running, q: g.queued, fail: g.failed}) + (g.eta_ts ? "\n" + t("member.page_grp_eta", {at: ts(g.eta_ts)}) : "") + (g.ratios.length ? "\n" + t("member.page_grp_ratios") + "\n" + g.ratios.map(ratioText).join("\n") : "")
    + (g.status === "跑完待汇总" && g.done_when ? "\n" + t("member.page_grp_done_when", {file: g.done_when.file, pat: g.done_when.pattern}) : "") + "\n" + t(active ? "member.page_grp_unfilt" : "member.page_grp_filt");
  return {id: String(g.id), label: String(g.label), color: g.color, active, barHtml: gBar, countText: `${g.done}/${g.total}`, statusHtml: st, tip: rowTip};
}
function groupRowHtml(g) {
  const r = groupRowModel(g);
  return `<div class="grow${r.active ? " on" : ""}" data-gid="${esc(r.id)}" role="button" tabindex="0" aria-pressed="${r.active ? "true" : "false"}" ${tip(r.tip)}>
    <span class="row" style="gap:6px"><span class="dot" style="background:${r.color}"></span><span class="ell">${esc(r.label)}</span></span>
    ${r.barHtml}
    <span class="mono num nw" style="text-align:right">${esc(r.countText)}</span><span class="nw" style="text-align:right">${r.statusHtml}</span></div>`;
}
let GF_AUTO_ALL = false;   // 点全已完成计划项时临时展示全部，不覆盖用户持久化「未完成」偏好
function effectiveJobFilter(gf, q) {
  const saved = LS.get("filter", "open");
  if (GF_AUTO_ALL && gf && saved === "open" && jobDetailsCounts(gf, q).open === 0) return "all";
  return saved;
}
function syncGroupRowState() {
  const gf = LS.get("gfilter", "");
  for (const r of document.querySelectorAll?.(".grow[data-gid]") || []) {
    const on = (r.dataset.gid || "") === gf;
    r.classList.toggle("on", on);
    r.setAttribute("aria-pressed", on ? "true" : "false");
  }
}
function selectGroupFilter(gid) {
  const cur = LS.get("gfilter", ""), next = cur === gid ? "" : gid;
  LS.set("gfilter", next);
  if (D?.lite && LIVE) {
    // 切换或取消计划项前先恢复临时放宽前的「未完成」筛选，确保「已完成 → 运行中 → 取消」不丢失原偏好
    if (GF_AUTO_ALL) { JDET_NET.status = "active"; GF_AUTO_ALL = false; }
    if (next) {
      const g = (D.groups || []).find(x => x.id === next);
      const gOpen = g ? (g.running || 0) + (g.queued || 0) + (g.failed || 0) + (g.unknown || 0) : 1;
      GF_AUTO_ALL = JDET_NET.status === "active" && g && gOpen === 0 && (g.total || 0) > 0;
      if (GF_AUTO_ALL) JDET_NET.status = "all";
      JDET_NET.group = next;
      JDET_NET.offset = 0;
      JDET_NET.focusNote = "";
      JDET_NET.focusHlKey = "";
      JDET_NET.focusIdx = null;
      const det = document.querySelector("details.jobs");
      if (det) {
        det.open = true;
        SS.set("jobsOpen", true);
        if (typeof V2_PG_ACTIVE !== "undefined" && V2_PG_ACTIVE) render();
        else hydrateLazy(det, true);
        det.scrollIntoView?.({behavior: "smooth", block: "start"});
      }
      loadJobsPage();
    } else {
      JDET_NET.group = "";
      JDET_NET.offset = 0;
      JDET_NET.focusNote = "";
      JDET_NET.focusHlKey = "";
      JDET_NET.focusIdx = null;
      if (JDET_NET.loaded) loadJobsPage();
      else patchJobDetails();
    }
    syncGroupRowState();
    return;
  }
  if (next) {
    const q = SS.get("jq", "").trim().toLowerCase(), cnt = jobDetailsCounts(next, q);
    // 依据实际 jobDetailsCounts().open（含失败任务）判断，仅在无未完成项且有任务时临时放开，不覆盖持久化偏好
    GF_AUTO_ALL = LS.get("filter", "open") === "open" && cnt.open === 0 && cnt.all > 0;
    const det = document.querySelector("details.jobs");
    if (det) {
      det.open = true;
      SS.set("jobsOpen", true);
      if (typeof V2_PG_ACTIVE !== "undefined" && V2_PG_ACTIVE) render();
      else { hydrateLazy(det); patchJobDetails(); }
      det.scrollIntoView?.({behavior: "smooth", block: "start"});
    } else {
      patchJobDetails();
    }
  } else {
    GF_AUTO_ALL = false;
    patchJobDetails();
  }
  syncGroupRowState();
}
function groupsDoneList() {
  PG_PERF_STATS.groupDoneSorts += 1;
  const finMap = getGroupFinMap(D);
  const fin = g => (typeof g?.fin_ts === "number" && Number.isFinite(g.fin_ts) && g.fin_ts >= 0) ? g.fin_ts : (finMap.get(g.id) || 0);
  const many = D.groups.length > COMPACT.groups;
  const cutTs = NOW - 86400;
  let nextFlipTs = Infinity;
  const old = g => {
    if (g.status !== "完成") return false;
    const f = fin(g);
    if (!many && f >= cutTs && f + 86400 < nextFlipTs) nextFlipTs = f + 86400;
    return many || f < cutTs;
  };
  const done = D.groups.filter(old).sort((a, b) => fin(a) - fin(b));
  return {fin, many, old, nextFlipTs, done};
}
const groupsDoneRowsHtml = () => groupsDoneList().done.map(groupRowHtml).join("");
function projectGroupsCardModel(doneList = null) {
  if (!D.groups.length) return null;
  const order = {"运行中": 0, "排队中": 1, "有失败": 2, "跑完待汇总": 3, "未排队": 4, "完成": 5};   // 未完成的在上，完成的沉到下面
  const {fin, many, old, done} = doneList || groupsDoneList();
  const gs = [...D.groups].sort((a, b) => (order[a.status] ?? 4) - (order[b.status] ?? 4));
  // 收起的那一行（#115）：每项一个配色小方块，按跑完时刻从早到晚、与展开的列表同序；每格自己的悬停，点一格定位到列表里那一行（gsqClick）
  // 多于 COMPACT.sq 项时只画最近跑完的那些，最前面一个“…”
  const hov = !matchMedia("(hover: none)").matches, cut = Math.max(0, done.length - COMPACT.sq);
  const doneSquares = done.slice(cut).map(g => ({
    id: String(g.id),
    color: g.color,
    tip: t("member.page_grp_sq_tip", {label: g.label, done: g.done, total: g.total}) + (fin(g) ? t("member.page_grp_sq_fin", {at: ts(fin(g))}) : "") + "\n" + t(hov ? "member.page_grp_sq_click" : "member.page_grp_sq_tap"),
  }));
  const doneTip = t(many ? "member.page_grp_dtip_many" : "member.page_grp_dtip_old", {n: COMPACT.groups}) + t(hov ? "member.page_grp_dtip_hov" : "member.page_grp_dtip_tap");
  const doneOpen = !!SS.get("gdone", false);
  const ks = g => (g.ratios.some(x => x.open) ? g.ratios.filter(x => x.open) : g.ratios).map(x => x.k);   // 范围只算还有任务没跑完的类
  const span = g => Math.min(...ks(g)) === Math.max(...ks(g)) ? f1(ks(g)[0], 2) : `${f1(Math.min(...ks(g)), 2)}–${f1(Math.max(...ks(g)), 2)}`;
  const withR = D.groups.filter(g => g.ratios.length && !old(g));
  const calHtml = withR.map(g => `${esc(g.label)} ×${span(g)}`).join(" · ");
  const calTip = withR.length
    ? t("member.page_grp_cal_tip") + "\n"
      + withR.map(g => g.label + "\n" + g.ratios.map(x => "  " + ratioText(x) + (x.open ? "" : t("member.page_grp_cal_done"))).join("\n")).join("\n")
    : "";
  const maxCnt = Math.max(5, ...D.groups.map(g => `${g.done}/${g.total}`.length));
  return {
    cntWidth: `max(46px, calc(${maxCnt}ch + 4px))`,
    helpHtml: helpTip("p_groups"),
    activeRows: gs.filter(g => !old(g)).map(groupRowModel),
    doneCount: done.length,
    doneJobs: sum(done.map(g => g.total)),
    doneMany: many,
    doneOpen,
    doneTip,
    doneCut: cut,
    doneCutTip: cut ? t("member.page_grp_sq_more", {n: cut}) : "",
    doneSquares,
    doneRows: doneOpen ? done.map(groupRowModel) : [],
    calHtml,
    calTip,
  };
}
function groupsCard(doneList = null) {
  const m = projectGroupsCardModel(doneList);
  if (!m) return "";
  const rowHtml = r => `<div class="grow${r.active ? " on" : ""}" data-gid="${esc(r.id)}" role="button" tabindex="0" aria-pressed="${r.active ? "true" : "false"}" ${tip(r.tip)}>
    <span class="row" style="gap:6px"><span class="dot" style="background:${r.color}"></span><span class="ell">${esc(r.label)}</span></span>
    ${r.barHtml}
    <span class="mono num nw" style="text-align:right">${esc(r.countText)}</span><span class="nw" style="text-align:right">${r.statusHtml}</span></div>`;
  const sq = (m.doneCut ? `<span class="mut" ${tip(m.doneCutTip)}>…</span>` : "")
    + m.doneSquares.map(s => `<span class="gsq" data-gsq="${esc(s.id)}" style="background:${s.color}" ${tip(s.tip)}></span>`).join("");
  const rows = m.activeRows.map(rowHtml).join("") + (m.doneCount ? `<details class="gdone" ${m.doneOpen ? "open" : 'data-lazy="gdone"'}>
    <summary class="sm mut" style="cursor:pointer;padding:4px 0" ${tip(m.doneTip)}>${esc(t("member.page_grp_done_sum", {n: m.doneCount, jobs: m.doneJobs}) + (m.doneMany ? "" : t("member.page_grp_done_old")))}<span class="sqs">${sq}</span></summary><div class="gdl">${m.doneOpen ? m.doneRows.map(rowHtml).join("") : ""}</div></details>` : "");
  return `<div class="card" style="--gcnt-w:${m.cntWidth}"><div class="row"><span class="hd">${esc(t("member.page_grp_title"))}</span>${m.helpHtml}<span class="sp"></span><span class="sm mut">${esc(t("member.page_grp_hdr"))}</span></div>${rows}
    ${m.calHtml ? `<div class="sm mut" style="margin-top:4px" ${tip(m.calTip)}>${esc(t("member.page_grp_cal_lbl"))}${m.calHtml}</div>` : ""}</div>`;
}

/* ---------- 运行中 ---------- */
function projectRunningCardModel() {
  // 一条车道里在跑的每一条都列（并行清单、同一临时实例上同时跑的几条，#674）
  const run = D.jobs.filter(j => !j.dep_ref && j.status === "running"), many = run.length > COMPACT.run, compact = many && LS.get("runview", "compact") === "compact";
  const compactHintsHtml = compact ? D.lanes.map(laneJointHintHtml).filter(Boolean).join("") : "";
  const cmp = compact ? runCompactModel(run) : null;
  const fullHtml = compact ? "" : D.lanes.map(l => {
    const rs = jobsOf(l.id).filter(x => x.status === "running");
    const jBadge = laneJointBadge(l), jHint = laneJointHintHtml(l);
    if (!rs.length) return l.unfinished ? `<div class="job sm" style="color:${l.paused ? "var(--warn)" : l.alive || l.managed || l.started === false ? "var(--muted)" : "var(--bad)"}">${esc(laneName(l, D.hosts))}${jBadge ? ` ${jBadge}` : ""}${t("member.page_colon")}${l.paused ? "⏸ " + esc(laneState(l)) : l.alive ? esc(t("member.page_run_wait_next")) : esc(laneState(l))}${jHint}</div>` : (jHint ? `<div class="job sm">${esc(laneName(l, D.hosts))}${jBadge ? ` ${jBadge}` : ""}${jHint}</div>` : "");
    return jHint + rs.map(j => runItem(j, l)).join("");
  }).join("");
  return {
    helpHtml: helpTip("p_running"),
    many,
    runCount: run.length,
    compact,
    compactHintsHtml,
    groups: cmp ? cmp.groups : [],
    idleText: cmp ? cmp.idleText : "",
    idleBad: cmp ? cmp.idleBad : false,
    idleTip: cmp ? cmp.idleTip : "",
    fullHtml,
  };
}
function runningCard() {
  const m = projectRunningCardModel();
  const sw = m.many ? `<div class="seg">${[["compact", t("member.page_run_compact")], ["full", t("member.page_run_full")]].map(([k, v]) => `<button data-rv="${k}" class="${(m.compact ? "compact" : "full") === k ? "on" : ""}">${esc(v)}</button>`).join("")}</div>` : "";
  const body = m.compact ? runCompactHtml(m) : m.fullHtml ? `<div class="rfull">${m.fullHtml}</div>` : `<div class="sm mut">${esc(t("member.page_run_empty"))}</div>`;
  return `<div class="card"><div class="row"><span class="hd">${esc(t("member.page_st_running"))}</span>${m.helpHtml}${m.many ? `<span class="sm mut">${esc(t("member.page_n_items", {n: m.runCount}))}</span>` : ""}<span class="sp"></span>${sw || `<span class="sm mut">${esc(t("member.page_run_hdr"))}</span>`}</div>
    ${m.compactHintsHtml}${body}</div>`;
}
// 运行中卡详细视图的一条在跑任务
function runItem(j, l) {
  const ltBtn = pageJobLogTailBtn(j, l, {cls: "ri-lt"});
  if (j.suspended) return `<div class="job" ${tip(`${j.id}${t("member.page_paren", {text: jobLane(j, l)})}\n${t("member.page_run_susp_tip")}\n${t("member.page_run_log_at", {at: ts(j.log_mtime)})}` + (j.last_line ? "\n" + j.last_line : ""))}>
    <div class="row"><span class="sm nw" style="color:var(--warn);font-weight:600">⏸ ${esc(t("member.page_st_suspended"))}</span><span class="mono ell">${esc(j.id)}</span><span class="sm mut ell hide-sm">${esc(jobLane(j, l))}</span><span class="sp"></span>
      <span class="sm nw">${j.progress ? j.progress[0] + "/" + j.progress[1] : ""} · ${esc(t("member.page_run_stopped_at", {at: tsNear(j.log_mtime)}))}</span>${ltBtn}</div>
    ${segBar([{w: jobFrac(j) * 100, bg: "var(--muted)"}], {cls: "meter", style: "margin:4px 0 0"})}</div>`;
  if (j.hold) return `<div class="job" ${tip(`${j.id}${t("member.page_paren", {text: jobLane(j, l)})}\n${t("member.page_run_hold_tip", {at: ts(j.start_ts), dur: dur(j.elapsed_min * 60)})}${holdLine(j)}` + (j.last_line ? "\n" + j.last_line : ""))}>
    <div class="row"><span class="sm nw" style="color:var(--warn);font-weight:600">⏸ ${esc(t("member.page_st_hold_run"))}</span><span class="mono ell">${esc(j.id)}</span><span class="sm mut ell hide-sm">${esc(jobLane(j, l))}</span><span class="sp"></span>
      <span class="sm nw">${t("member.page_run_waited", {dur: `<b>${dur(j.elapsed_min * 60)}</b>`})}${holdDepEta(j) && j.eta_ts ? " · " + esc(t("member.page_run_rel_eta", {at: tsNear(j.eta_ts)})) : ""}</span>${ltBtn}</div>
    <div class="sm mut ell" style="margin-top:3px">${esc(j.last_line || t("member.page_run_hold_def"))}</div></div>`;
  const ph = ephemeralPhase(j);
  if (ph && ph.key !== "running") return `<div class="job" ${tip(`${j.id}${t("member.page_paren", {text: jobLane(j, l)})}\n${t("member.page_run_prep_tip", {at: ts(j.start_ts), phase: ph.label})}` + (j.artifact_dir ? "\n" + t("member.page_job_art", {dir: j.artifact_dir}) : "") + (j.last_line ? "\n" + j.last_line : ""))}>
    <div class="row">${ephemeralPhaseBadge(j)}<span class="mono ell">${esc(j.id)}</span><span class="sm mut ell hide-sm">${esc(jobLane(j, l))}</span><span class="sp"></span>
      <span class="sm nw mut">${esc(t("member.page_run_no_eta"))}</span>${ltBtn}</div>
    <div class="sm mut ell" style="margin-top:3px">${esc(j.last_line || t("member.page_run_prep_def", {phase: ph.label}))}</div></div>`;
  const f = jobFrac(j), sp = (j.speed || []).filter(p => p[0] >= NOW - 6 * 3600);
  const jHostGpus = hostOf(j.host || l.host)?.gpus || [];
  const multiGpu = (jobGpuCount(j) || 0) > 1;
  const gpuTag = (j.gpus?.length || (j.gpu_n != null && j.gpu_n !== 1))
    ? `<span class="badge b-mute tag-sm num">${esc(gpuIndexText(j, jHostGpus))}</span>` : "";
  const vd = multiGpu ? vramDistInfo(j, jHostGpus) : null;
  const vdHtml = multiGpu ? vramDistHtml(j, jHostGpus) : "";
  const mgRow = vdHtml ? `<div class="j-mg-row">${vdHtml}</div>` : "";
  const drMeta = typeof colabDriveResultMeta === "function" ? colabDriveResultMeta(j.drive_result) : null;
  const drRunBadge = drMeta && drMeta.state !== "running" && drMeta.state !== "off"
    ? ` <span class="badge b-${drMeta.level} tag-sm" data-cdr-state="${esc(drMeta.state)}" ${tip(drMeta.errorText ? `${drMeta.text}\n${t("member.page_reason", {err: drMeta.errorText})}` : drMeta.text)}>${esc(drMeta.badge)}</span>` : "";
  return `<div class="job" ${tip(`${j.id}${t("member.page_paren", {text: jobLane(j, l)})}\n${t("member.page_run_started_used", {at: ts(j.start_ts), dur: dur(j.elapsed_min * 60)})}\n${t("member.page_job_eta_src", {src: j.eta_source})}` + (j.gpus?.length ? "\n" + t("member.page_run_gpu_occ", {gpus: gpuIndexText(j, jHostGpus)}) : "") + (vd?.tip ? `\n${vd.tip}` : "") + (drMeta ? "\n" + t("member.page_run_drive", {badge: drMeta.badge, text: drMeta.text}) : "") + (j.artifact_dir ? "\n" + t("member.page_job_art", {dir: j.artifact_dir}) : "") + (j.last_line ? "\n" + j.last_line : ""))}>
    <div class="row"><span class="dot" style="background:${gcolor(j.group)}"></span><span class="mono ell">${esc(j.id)}</span>${gpuTag}${drRunBadge}<span class="sm mut ell hide-sm">${esc(jobLane(j, l))}</span><span class="sp"></span>
      <span class="sm nw">${j.overrun_min ? `<span style="color:var(--warn)">${t("member.page_run_ovr", {dur: `<b>+${dur(j.overrun_min * 60)}</b>`})}</span> · ${esc(t("member.page_run_est_s", {dur: dur(j.dur_min * 60)}))}` : `${t("member.page_run_left", {dur: `<b>${dur(j.remaining_min * 60)}</b>`})} · ${tsNear(j.eta_ts)}`}</span>${ltBtn}</div>
    <div class="row" style="margin-top:4px">${segBar([{w: f * 100, bg: gcolor(j.group), cls: j.overrun_min ? "ovr" : ""}], {cls: "meter", style: "flex:1;min-width:40px;margin:0"})}
      <span class="sm num nw" style="min-width:92px;flex:none;text-align:right">${j.progress ? `${j.progress[0]}/${j.progress[1]}` : j.overrun_min ? esc(t("member.page_overrun")) : esc(t("member.page_run_pct_est", {pct: Math.round(f * 100)}))}</span></div>
    ${mgRow}
    ${sp.length >= 2 ? speedTile(j, sp)
      : `<div class="sm mut" style="margin-top:2px">${esc(t(j.progress ? "member.page_run_spd_need2" : j.overrun_min ? "member.page_run_spd_ovr" : "member.page_run_spd_est"))}</div>`}</div>`;
}
// 运行中占位任务悬停里放行的那一句（详细视图与紧凑行共用）：写了依赖的是推演的放行时刻，没写的给估时
const holdLine = j => holdDepEta(j) && j.eta_ts ? "\n" + t("member.page_hold_line_dep", {at: ts(j.eta_ts), src: clipWaitWhy(j.dur_src)}) : j.est_min ? "\n" + t("member.page_hold_line_est", {dur: dur(j.est_min * 60)}) : "";
// 紧凑视图：按计划项分组（组按最早结束排，没分组的归「未分组」），组头一行汇总、可收起；组内一个任务一行，速度与依据放悬停；没在跑的车道合成一行
function runCompactModel(run) {
  const by = new Map();
  for (const j of [...run].sort((a, b) => (a.eta_ts ?? Infinity) - (b.eta_ts ?? Infinity))) {
    const k = j.group || "";
    if (!by.has(k)) by.set(k, []);
    by.get(k).push(j);
  }
  const closed = SS.get("rclosed", []), lane = j => D.lanes.find(l => l.id === j.lane) || {id: j.lane, label: j.lane, host: ""};
  const mkRow = j => {
    const l = lane(j), ln = jobLane(j, l), f = jobFrac(j), c = gcolor(j.group), ph = ephemeralPhase(j), inPrep = !!(ph && ph.key !== "running");
    const sp = (j.speed || []).filter(p => p[0] >= NOW - 6 * 3600);
    const jHostGpus = hostOf(j.host || l.host)?.gpus || [];
    const jGpuTxt = (j.gpus?.length || (j.gpu_n != null && j.gpu_n !== 1)) ? gpuIndexText(j, jHostGpus) : "";
    const jVd = vramDistInfo(j, jHostGpus);
    const tt = `${j.id}${t("member.page_paren", {text: ln})}\n` + (inPrep ? t("member.page_run_prep_tip", {at: ts(j.start_ts), phase: ph.label}) : t("member.page_run_started_used", {at: ts(j.start_ts), dur: dur(j.elapsed_min * 60)}))
      + (jGpuTxt ? "\n" + t("member.page_run_gpu_occ", {gpus: jGpuTxt}) : "")
      + (jVd?.tip ? `\n${jVd.tip}` : "")
      + (!inPrep && j.progress ? "\n" + t("member.page_job_prog", {cur: j.progress[0], tot: j.progress[1]}) : "")
      + (!inPrep && sp.length >= 2 ? "\n" + t("member.page_run_spd_tip_line", {now: f1(j.rate_per_min, 1), dur: dur(NOW - sp[0][0]), mean: f1(avg(sp.map(p => p[1])), 1)}) : "")
      + (inPrep ? "" : j.hold ? holdLine(j) || "\n" + t("member.page_run_hold_def") : j.suspended ? "\n" + t("member.page_run_susp_tip") : j.eta_source ? "\n" + t("member.page_run_eta_tip", {at: ts(j.eta_ts), src: j.eta_source}) : "")
      + (j.artifact_dir ? "\n" + t("member.page_job_art", {dir: j.artifact_dir}) : "")
      + (j.last_line ? "\n" + j.last_line : "");
    const rightHtml = inPrep ? `<span style="color:var(--warn)">${esc(t("member.page_run_prep_r", {phase: ph.label}))}</span>` : j.hold ? `<span style="color:var(--warn)">⏸ ${esc(t("member.page_run_waited_plain", {dur: dur(j.elapsed_min * 60)}))}</span>` : j.suspended ? `<span style="color:var(--warn)">⏸ ${esc(t("member.page_run_susp_r", {at: tsNear(j.log_mtime)}))}</span>`
      : j.overrun_min ? `<span style="color:var(--warn)">${esc(t("member.page_run_ovr_plain", {dur: dur(j.overrun_min * 60)}))}</span>` : `${t("member.page_run_left", {dur: `<b>${dur(j.remaining_min * 60)}</b>`})} · ${tsNear(j.eta_ts)}`;
    return {
      id: `${j.lane || ""}\0${j.id || ""}`,
      name: barName(j),
      lane: ln,
      barHtml: segBar([{w: (j.hold || inPrep ? 0 : f) * 100, bg: j.suspended ? "var(--muted)" : c, cls: j.overrun_min ? "ovr" : ""}], {cls: "meter", style: "margin:0"}),
      rightHtml,
      mgTag: jGpuTxt,
      unbalLabel: jVd?.unbalanced ? t("member.page_unbalanced") : "",
      ltBtnHtml: pageJobLogTailBtn(j, l, {cls: "jr-lt"}),
      tip: tt,
    };
  };
  const groups = [];
  for (const [k, js] of by) {
    const g = GROUPS[k], ends = js.filter(j => !j.hold).map(j => j.eta_ts).filter(Boolean), first = ends.length ? Math.min(...ends) : null;   // 占位任务的放行不算“结束”
    const gt = t("member.page_rgrp_tip", {name: g ? g.label : t("member.page_ungrouped_tip"), n: js.length}) + (ends.length ? "\n" + t("member.page_rgrp_ends", {first: ts(first), last: ts(Math.max(...ends))}) : "")
      + "\n" + t("member.page_rgrp_lanes", {list: [...new Set(js.map(lane).map(l => laneName(l, D.hosts)))].join(t("member.page_list_sep"))});
    groups.push({
      key: k,
      label: g ? g.label : t("member.page_ungrouped"),
      color: g ? g.color : "var(--faint)",
      open: !closed.includes(k),
      metaText: t("member.page_rgrp_run_n", {n: js.length}) + (first ? t("member.page_rgrp_first", {at: tsNear(first)}) : ""),
      tip: gt,
      rows: js.map(mkRow),
    });
  }
  const idle = D.lanes.filter(l => l.unfinished && !run.some(j => j.lane === l.id));
  let idleText = "", idleBad = false, idleTip = "";
  if (idle.length) {
    const KN = {returned: t("member.page_kn_ret"), paused: t("member.page_kn_paused"), holding: t("member.page_st_hold_run"), alive: t("member.page_st_queued"), waiting: t("member.page_kn_wait"), unstarted: t("member.page_kn_unstart"), managed: t("member.page_st_queued"), gone: t("member.page_kn_gone"), done: t("member.page_kn_done")};
    const cnt = {}; for (const l of idle) cnt[KN[laneKind(l)]] = (cnt[KN[laneKind(l)]] || 0) + 1;
    idleBad = idle.some(l => laneKind(l) === "gone");
    idleText = t("member.page_idle_lanes", {n: idle.length, detail: Object.entries(cnt).map(([k, n]) => `${k} ${n}`).join(" · ")});
    idleTip = idle.map(l => `${laneName(l, D.hosts)}${t("member.page_colon")}${laneState(l)}`).join("\n");
  }
  return {groups, idleText, idleBad, idleTip};
}
function runCompactHtml(m) {
  let s = "";
  for (const g of m.groups) {
    const rows = g.rows.map(r => `<div class="jr" ${tip(r.tip)}><span class="mono ell">${esc(r.name)}${r.mgTag ? ` <span class="sm mut num">[${esc(r.mgTag)}]</span>` : ""}${r.unbalLabel ? ` <span class="badge b-warn tag-sm">${esc(r.unbalLabel)}</span>` : ""}</span><span class="sm mut ell hide-sm">${esc(r.lane)}</span>${r.barHtml}<span class="sm num ell" style="text-align:right">${r.rightHtml}</span>${r.ltBtnHtml}</div>`).join("");
    s += `<details class="rgrp" data-rg="${esc(g.key)}" ${g.open ? "open" : ""}><summary ${tip(g.tip)}><span class="dot" style="background:${g.color}"></span>
      <b class="ell">${esc(g.label)}</b><span class="sm mut nw">${esc(g.metaText)}</span></summary><div class="rjobs">${rows}</div></details>`;
  }
  if (m.idleText) s += `<div class="sm" style="margin-top:6px;color:${m.idleBad ? "var(--bad)" : "var(--muted)"}" ${tip(m.idleTip)}>${esc(m.idleText)}</div>`;
  return s;
}
const runCompact = run => runCompactHtml(runCompactModel(run));

// 运行中任务的速度小图：浅底、计划项颜色的面积，标题写明是什么、看的哪段时间，右边是现在与这段的平均
function speedTile(j, sp) {
  const t0 = sp[0][0], mean = avg(sp.map(p => p[1])), unit = t("member.page_spd_unit");
  return `<div class="mini" style="margin-top:5px;padding:4px 9px 3px" ${tip(t("member.page_spd_tip", {dur: dur(NOW - t0), mean: f1(mean, 1), min: f1(Math.min(...sp.map(p => p[1])), 1), max: f1(Math.max(...sp.map(p => p[1])), 1)}))}>
    <div class="row sm"><span class="mut nw">${esc(t("member.page_spd_hdr", {dur: dur(NOW - t0)}))}</span><span class="sp"></span>
      <span class="num nw">${t("member.page_spd_now", {val: `<b>${f1(j.rate_per_min, 1)}</b>`})} <span class="mut">${esc(t("member.page_spd_mean", {val: f1(mean, 1)}))}</span></span></div>
    ${chart({series: [{name: "", color: gcolor(j.group), pts: sp}], t0, t1: NOW, H: 26, mean: true, fmt: v => f1(v, 1) + " " + unit})}</div>`;
}
