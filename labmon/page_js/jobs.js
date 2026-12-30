/* ---------- 任务明细（默认折叠；在线轻投影走 jobs.json 分页） ---------- */
const JDET_INIT = 12, JDET_STEP = 50, JDET_PAGE_LIMIT = 12;
const JDET_ORDER = {running: 0, failed: 1, queued: 2, unknown: 3, done: 4};
const JDET_STATUSES = ["active", "all", "running", "queued", "failed", "unknown", "done"];
const jdetStatusFromPref = v => (v === "open" ? "active" : JDET_STATUSES.includes(v) ? v : "active");
let JDET_NET = {
  projectId: D?.id || "",
  lane: "",
  status: jdetStatusFromPref(LS.get("filter", "open")),
  group: LS.get("gfilter", ""),
  q: SS.get("jq", ""),
  offset: 0,
  limit: JDET_PAGE_LIMIT,
  total: null,
  hasMore: false,
  items: [],
  jobsRev: null,
  inflightRev: null,
  loaded: false,
  loading: false,
  err: null,
  reqSeq: 0,
  queryKey: "",
  focus: null,
  focusIdx: null,
  focusNote: "",
  focusHlKey: "",
  revRetries: 0,
};
let JQ_NET_T = 0;
function resetJobsNetState(pid = "") {
  clearTimeout(JQ_NET_T); JQ_NET_T = 0;
  JDET_NET.projectId = pid;
  JDET_NET.lane = "";
  JDET_NET.status = jdetStatusFromPref(LS.get("filter", "open"));
  JDET_NET.group = LS.get("gfilter", "");
  JDET_NET.q = SS.get("jq", "");
  JDET_NET.offset = 0;
  JDET_NET.limit = JDET_PAGE_LIMIT;
  JDET_NET.total = null;
  JDET_NET.hasMore = false;
  JDET_NET.items = [];
  JDET_NET.jobsRev = null;
  JDET_NET.inflightRev = null;
  JDET_NET.loaded = false;
  JDET_NET.loading = false;
  JDET_NET.err = null;
  JDET_NET.reqSeq += 1;
  JDET_NET.queryKey = "";
  JDET_NET.focus = null;
  JDET_NET.focusIdx = null;
  JDET_NET.focusNote = "";
  JDET_NET.focusHlKey = "";
  JDET_NET.revRetries = 0;
  etagClear("jobs.json");
}
function jdetNetKey() {
  if (!D?.lite || !LIVE) return "";
  return [
    JDET_NET.reqSeq, JDET_NET.loaded ? 1 : 0, JDET_NET.loading ? 1 : 0, JDET_NET.err || "",
    JDET_NET.offset, JDET_NET.limit, JDET_NET.status, JDET_NET.lane, JDET_NET.group, JDET_NET.q,
    JDET_NET.focusIdx ?? "", JDET_NET.focusHlKey, JDET_NET.focusNote, JDET_NET.jobsRev || "",
    JDET_NET.total ?? "", JDET_NET.hasMore ? 1 : 0,
  ].join("\0");
}
function jdetNeedsLoad() {
  if (!D?.lite || !LIVE) return false;
  const curRev = D.revisions?.jobs || "";
  const stale = !JDET_NET.loaded || !!(curRev && JDET_NET.jobsRev !== curRev);
  if (!stale) return false;
  return !JDET_NET.loading || JDET_NET.inflightRev !== curRev;
}
function matchJobQ(j, q) {
  if (!q) return true;
  const hay = [j.id, j.artifact_dir, j.last_line, j.fail_reason].filter(Boolean).join("\n").toLowerCase();
  return hay.includes(q);
}
function matchJob(j, filt, gf, q) {
  return !j?.dep_ref && (!gf || j.group === gf) && (filt === "all" || (filt === "failed" ? j.status === "failed" : j.status !== "done")) && matchJobQ(j, q);
}
function jobDetailsCounts(gf, q) {
  const base = D.jobs.filter(j => !j.dep_ref && (!gf || j.group === gf) && matchJobQ(j, q));
  return {
    open: base.filter(j => j.status !== "done").length,
    all: base.length,
    failed: base.filter(j => j.status === "failed").length,
  };
}
function jobOutCell(j, runIdx) {
  if (j.status === "failed") {
    const code = j.rc ?? j.killed;
    if (j.fail_reason) {
      const t = j.last_line && j.last_line !== j.fail_reason ? `${j.fail_reason}\n${j.last_line}` : j.fail_reason;
      return {txt: j.fail_reason, tip: t, cls: "jdet-err"};
    }
    if (code != null) {
      const head = t("member.page_jdet_exit", {code});
      const txt = j.last_line ? `${head} · ${j.last_line}` : head;
      return {txt, tip: j.last_line ? `${head}\n${j.last_line}` : head, cls: "jdet-err"};
    }
  }
  if (j.status === "queued") {
    const dep = j.after?.length ? j.after : j.wait?.length ? j.wait : null;   // 写了的依赖只取还没满足的（#587）
    const stale = afterStaleInfo(j, runIdx);
    if (dep) {
      const txt = t("member.page_after_wait", {list: afterText(dep, D.id)});
      const tp = t("member.page_job_wait_after", {list: afterText(dep, D.id, 99)});
      return stale
        ? {txt: `${txt} · ${t("member.page_job_after_stale_tag")}`, tip: `${tp}\n${afterStaleTip(stale, j.plan_start_ts)}`, cls: "mut"}
        : {txt, tip: tp, cls: "mut"};
    }
  }
  const drMeta = typeof colabDriveResultMeta === "function" ? colabDriveResultMeta(j.drive_result) : null;
  if (!j.last_line && drMeta && drMeta.state !== "running") {
    const txt = drMeta.errorText ? `${drMeta.badge} · ${drMeta.errorText}` : drMeta.text;
    const cls = drMeta.level === "bad" ? "jdet-err" : "mut";
    return {txt, tip: txt, cls};
  }
  return {txt: j.last_line || "", tip: j.last_line || "", cls: "mut"};
}
let JDET_OCC_SIG = null;
function runOccSig(ev) {
  const occ = ev?.occ;
  if (!occ || typeof occ !== "object") return "";
  const parts = [];
  for (const h of Object.keys(occ).sort()) {
    const arr = occ[h];
    if (!Array.isArray(arr)) continue;
    for (const x of arr) {
      if (x && x.p && x.n && x.st === "run" && Number.isFinite(x.t1)) parts.push(`${x.p}\0${x.n}\0${x.t1}`);
    }
  }
  parts.sort();
  return parts.join("\u0001");
}
function jobDetailsBody(filt, gf, q, tables) {
  JDET_OCC_SIG = runOccSig(EV);
  const opened = SS.get("open", null), more = SS.get("more", {}), runIdx = buildRunEtaIndex();
  const filterLane = l => {
    const js = jobsOf(l.id).filter(j => matchJob(j, filt, gf, q));
    js.sort((a, b) => JDET_ORDER[a.status] - JDET_ORDER[b.status] || (a.status === "done" ? (b.end_ts || 0) - (a.end_ts || 0) : 0));
    return js;
  };
  const laneBlock = (l, js) => {
    const lc = laneCounts(l);
    const lim = Math.max(JDET_INIT, Number(more[l.id]) || JDET_INIT), hidden = Math.max(0, js.length - lim);
    const nextBatch = Math.min(hidden, JDET_STEP), canFold = lim > JDET_INIT && js.length > JDET_INIT;
    const pager = hidden || canFold ? `<tr class="m-empty"><td colspan="7">${hidden ? `<span class="more" data-more="${esc(l.id)}">${esc(t("member.page_jdet_more", {batch: nextBatch, left: hidden}))}</span>` : ""}${hidden && canFold ? " · " : ""}${canFold ? `<span class="more" data-less="${esc(l.id)}">${esc(t("member.page_jdet_less"))}</span>` : ""}</td></tr>` : "";
    const dlEst = esc(t("member.page_jdet_dl_est")), dlUsed = esc(t("member.page_jdet_dl_used")), dlEnd = esc(t("member.page_jdet_dl_end"));
    const table = `<table class="jdet"><tr class="m-hd"><th>${esc(t("member.page_jdet_th_job"))}</th><th>${esc(t("member.page_jdet_th_st"))}</th><th class="r">${esc(t("member.page_jdet_th_est"))}</th><th class="r">${esc(t("member.page_jdet_th_used"))}</th><th class="r hide-sm">${esc(t("member.page_jdet_th_start"))}</th><th class="r">${esc(t("member.page_jdet_th_end"))}</th><th class="hide-sm">${esc(t("member.page_jdet_th_out"))}</th></tr>
      ${js.slice(0, lim).map(j => {
        const est = j.dur_min == null ? "—" : j.est_min == null || Math.abs(j.dur_min - j.est_min) > .5
          ? `<span style="border-bottom:1px dotted var(--muted)" ${tip((j.est_min != null ? t("member.page_jdet_est_list", {dur: dur(j.est_min * 60)}) : t("member.page_jdet_est_none")) + t("member.page_jdet_est_src", {src: j.dur_src}))}>${dur(j.dur_min * 60)}</span>` : dur(j.est_min * 60);
        const prog = j.status === "running" && j.progress ? ` <span class="sm num mut nw">${j.progress[0]}/${j.progress[1]}</span>` : "";
        const jHostGpus = hostOf(j.host || l.host)?.gpus || [];
        const jGpuBadge = (j.gpus?.length > 1 || (j.gpu_n != null && j.gpu_n !== 1))
          ? ` <span class="badge b-mute tag-sm num">${esc(gpuIndexText(j, jHostGpus))}</span>` : "";
        const jMultiGpu = (jobGpuCount(j) || 0) > 1;
        const jVdCompact = jMultiGpu ? vramDistHtml(j, jHostGpus, {compact: true}) : "";
        const out = jobOutCell(j, runIdx);
        const ltBtn = pageJobLogTailBtn(j, l);
        const drHtml = typeof colabDriveResultHtml === "function" ? colabDriveResultHtml(j, {compact: true}) : "";
        const execTxt = jobExecText(j, l);
        const migBadge = j.migration ? ` ${jobMigrationBadge(j.migration)}` : "";
        const blkHtml = jobBlockedHtml(j);
        return `<tr id="job-${esc(j.id)}" class="${j.status === "running" ? "run" : ""}"><td class="mono"><span class="dot" style="background:${gcolor(j.group)}"></span> ${esc(j.id)}${jGpuBadge}${ltBtn ? ` ${ltBtn}` : ""}${jVdCompact ? `<div class="sm jdet-vram">${jVdCompact}</div>` : ""}${drHtml}${blkHtml}${j.artifact_dir ? `<div class="sm mut ell jdet-art" ${tip(t("member.page_job_art", {dir: j.artifact_dir}))}>${esc(t("member.page_jdet_art", {dir: j.artifact_dir}))}</div>` : ""}</td>
        <td>${badge(...stOf(j))}${migBadge}${prog}${execTxt ? ` <span class="sm mut nw"${j.exec_pool ? ' data-exec-loc="1"' : ""}>${esc(execTxt)}</span>` : ""}</td><td class="r" data-label="${dlEst}">${est}</td><td class="r" data-label="${dlUsed}">${j.actual_min != null ? dur(j.actual_min * 60) : j.elapsed_min != null ? dur(j.elapsed_min * 60) : "—"}</td>
        <td class="r hide-sm">${tsNear(jobT0(j))}</td><td class="r" data-label="${dlEnd}">${tsNear(jobT1(j))}</td><td class="mono ${out.cls} ell hide-sm" style="max-width:340px" ${out.tip ? tip(out.tip) : ""}>${esc(out.txt)}</td></tr>`; }).join("")}
      ${pager}</table>`;
    if (tables) tables.set(l.id, table);
    const jBadge = laneJointBadge(l), jHint = laneJointHintHtml(l);
    return `<details class="lane" data-lane="${esc(l.id)}" data-mk="lane:${esc(l.id)}" ${opened ? (opened.includes(l.id) ? "open" : "") : "open"}><summary><b>${esc(laneName(l, D.hosts))}</b>${jBadge ? ` ${jBadge}` : ""} <span class="sm mut">${esc(laneGroups(jobsOf(l.id)).map(gshort).map(g => g + " · ").join("") + t("member.page_jdet_lane_done", {done: lc.done, total: lc.total}))}</span></summary>
      ${jHint}<div class="scroll"${tables ? " data-own" : ""}>${tables ? "" : table}</div></details>`;
  };
  const actL = D.lanes.filter(l => !l.done_lane), doneL = D.lanes.filter(l => l.done_lane);
  const foldDone = doneL.length && (actL.length || doneL.length > 3);
  const topList = (foldDone ? actL : D.lanes).map(l => [l, filterLane(l)]);
  const shownTop = topList.filter(([, js]) => js.length > 0);
  const doneList = foldDone ? doneL.map(l => [l, filterLane(l)]) : [];
  const shownDone = doneList.filter(([, js]) => js.length > 0);
  const hiddenLanes = (topList.length - shownTop.length) + (doneList.length - shownDone.length);
  if (!shownTop.length && !shownDone.length) {
    return `<div class="sm mut jdet-empty">${esc(t("member.page_jdet_empty") + (q || filt !== "all" || gf ? t("member.page_jdet_empty_hint") : ""))}</div>`;
  }
  let s = shownTop.map(([l, js]) => laneBlock(l, js)).join("");
  if (shownDone.length) {
    const doneCnt = sum(shownDone.map(([, js]) => js.length));
    s += `<details class="dlane-more" ${SS.get("dlaneOpen", false) ? "open" : ""} data-mk="done" style="margin-top:6px"><summary class="sm mut" style="cursor:pointer;padding:4px 0">${esc(t("member.page_jdet_done_more", {lanes: shownDone.length, jobs: doneCnt}))}</summary>${shownDone.map(([l, js]) => laneBlock(l, js)).join("")}</details>`;
  }
  if (hiddenLanes > 0) s += `<div class="sm mut jdet-hide-note">${esc(t("member.page_jdet_hidden_lanes", {n: hiddenLanes}))}</div>`;
  return s;
}
// 车道表格独立比对，单个任务进度变化时其余表格不进模板解析和节点遍历。
function patchJobTables(body, tables) {
  if (!body || !tables?.size) return;
  for (const lane of body.querySelectorAll("details.lane")) {
    const box = lane.querySelector(".scroll"), html = tables.get(lane.dataset.lane);
    if (!box || html == null) continue;
    if (box._table !== html) { morphHtml(box, html); box._table = html; }
  }
}
function groupFilterHtml(gf) {
  if (!D.groups.length) return "";
  if (D.groups.length > 5) {
    return filterMenu({
      key: "gfilt",
      prefix: t("member.page_grp_title"),
      allLabel: t("member.page_tl_hf_all", {n: D.groups.length}),
      value: gf,
      active: !!gf,
      options: [
        {value: "", label: t("member.page_jdet_all_grp_n", {n: D.groups.length})},
        ...D.groups.map(g => ({value: g.id, label: g.label, dot: g.color, search: `${g.label} ${g.id}`})),
      ],
      open: FMENU === "gfilt",
      ariaLabel: t("member.page_jdet_gfilt_aria"),
      searchPlaceholder: t("member.page_jdet_gfilt_search"),
    });
  }
  return `<div class="gfilt"><button data-g="" class="${gf ? "" : "on"}">${esc(t("member.page_jdet_all_grp"))}</button>${D.groups.map(g => `<button data-g="${esc(g.id)}" class="${gf === g.id ? "on" : ""}"><span class="dot" style="background:${esc(g.color)}"></span>${esc(g.label)}</button>`).join("")}</div>`;
}
function jdetLaneObj(laneId) {
  return (D?.lanes || []).find(x => x.id === laneId) || {id: laneId, label: laneId, host: ""};
}
function jdetLaneLabel(laneId) {
  const l = jdetLaneObj(laneId);
  return laneName(l, D.hosts);
}
function jdetStatusFilterHtml(cur) {
  return `<div class="seg jdet-status">${JDET_STATUSES.map(k =>
    `<button type="button" data-jstatus="${k}" class="${k === cur ? "on" : ""}" aria-pressed="${k === cur ? "true" : "false"}">${esc(t("member.page_jdet_st_" + k))}</button>`
  ).join("")}</div>`;
}
function jdetLaneFilterHtml(laneVal) {
  const lanes = D?.lanes || [];
  if (lanes.length <= 1) return "";
  if (lanes.length > 5) {
    return filterMenu({
      key: "jlane",
      prefix: t("member.page_jdet_lane_pfx"),
      allLabel: t("member.page_jdet_lane_all_n", {n: lanes.length}),
      value: laneVal,
      active: !!laneVal,
      options: [
        {value: "", label: t("member.page_jdet_lane_all_n", {n: lanes.length})},
        ...lanes.map(l => ({value: l.id, label: laneName(l, D.hosts), search: `${l.id} ${laneName(l, D.hosts)} ${l.queue || ""}`})),
      ],
      open: FMENU === "jlane",
      ariaLabel: t("member.page_jdet_lane_aria"),
      searchPlaceholder: t("member.page_jdet_lane_search"),
    });
  }
  return `<div class="gfilt" role="group" aria-label="${esc(t("member.page_jdet_lane_aria"))}"><button type="button" data-jlane="" class="${laneVal ? "" : "on"}">${esc(t("member.page_jdet_lane_all"))}</button>${lanes.map(l =>
    `<button type="button" data-jlane="${esc(l.id)}" class="${laneVal === l.id ? "on" : ""}">${esc(laneName(l, D.hosts))}</button>`
  ).join("")}</div>`;
}
function jdetNetRowModel(j, idx, runIdx) {
  const l = jdetLaneObj(j.lane);
  const estHtml = j.dur_min == null ? "—" : j.est_min == null || Math.abs(j.dur_min - j.est_min) > .5
    ? `<span style="border-bottom:1px dotted var(--muted)" ${tip((j.est_min != null ? t("member.page_jdet_est_list", {dur: dur(j.est_min * 60)}) : t("member.page_jdet_est_none")) + t("member.page_jdet_est_src", {src: j.dur_src}))}>${dur(j.dur_min * 60)}</span>` : dur(j.est_min * 60);
  const prog = j.status === "running" && j.progress ? `${j.progress[0]}/${j.progress[1]}` : "";
  const jHostGpus = hostOf(j.host || l.host)?.gpus || [];
  const gpuBadge = (j.gpus?.length > 1 || (j.gpu_n != null && j.gpu_n !== 1)) ? gpuIndexText(j, jHostGpus) : "";
  const jMultiGpu = (jobGpuCount(j) || 0) > 1;
  const vramHtml = jMultiGpu ? vramDistHtml(j, jHostGpus, {compact: true}) : "";
  const out = jobOutCell(j, runIdx);
  const ltBtnHtml = pageJobLogTailBtn(j, l);
  const drHtml = typeof colabDriveResultHtml === "function" ? colabDriveResultHtml(j, {compact: true}) : "";
  const key = `${j.lane}\0${j.id}`;
  const isHl = !!JDET_NET.focusHlKey && JDET_NET.focusHlKey === key && (JDET_NET.focusIdx == null || JDET_NET.focusIdx - JDET_NET.offset === idx);
  const laneSub = (D.lanes || []).length > 1 ? laneName(l, D.hosts) : "";
  const execTxt = jobExecText(j, l);
  const migBadgeHtml = j.migration ? jobMigrationBadge(j.migration) : "";
  const blkHtml = jobBlockedHtml(j);
  const artDir = j.artifact_dir ? String(j.artifact_dir) : "";
  return {
    domId: `job-${j.lane}-${j.id}`,
    idx,
    lane: String(j.lane || ""),
    id: String(j.id || ""),
    running: j.status === "running",
    hl: isHl,
    color: gcolor(j.group),
    gpuBadge,
    ltBtnHtml,
    laneSub,
    vramHtml,
    drHtml,
    blkHtml,
    artText: artDir ? t("member.page_jdet_art", {dir: artDir}) : "",
    artTip: artDir ? t("member.page_job_art", {dir: artDir}) : "",
    statusBadgeHtml: badge(...stOf(j)),
    migBadgeHtml,
    prog,
    execTxt,
    execPool: !!j.exec_pool,
    estHtml,
    usedText: j.actual_min != null ? dur(j.actual_min * 60) : j.elapsed_min != null ? dur(j.elapsed_min * 60) : "—",
    startText: tsNear(jobT0(j)),
    endText: tsNear(jobT1(j)),
    outCls: out.cls,
    outTxt: out.txt,
    outTip: out.tip || "",
  };
}
function jdetNetRowFromModel(r) {
  const dlEst = esc(t("member.page_jdet_dl_est")), dlUsed = esc(t("member.page_jdet_dl_used")), dlEnd = esc(t("member.page_jdet_dl_end"));
  const cls = [r.running ? "run" : "", r.hl ? "hl" : ""].filter(Boolean).join(" ");
  return `<tr id="${esc(r.domId)}" data-jidx="${r.idx}" data-job-lane="${esc(r.lane)}" data-job-id="${esc(r.id)}"${cls ? ` class="${cls}"` : ""}>`
    + `<td class="mono"><span class="dot" style="background:${r.color}"></span> ${esc(r.id)}${r.gpuBadge ? ` <span class="badge b-mute tag-sm num">${esc(r.gpuBadge)}</span>` : ""}${r.ltBtnHtml ? ` ${r.ltBtnHtml}` : ""}${r.laneSub ? `<div class="sm mut ell jdet-lane">${esc(r.laneSub)}</div>` : ""}${r.vramHtml ? `<div class="sm jdet-vram">${r.vramHtml}</div>` : ""}${r.drHtml}${r.blkHtml}${r.artText ? `<div class="sm mut ell jdet-art" ${tip(r.artTip)}>${esc(r.artText)}</div>` : ""}</td>`
    + `<td>${r.statusBadgeHtml}${r.migBadgeHtml ? ` ${r.migBadgeHtml}` : ""}${r.prog ? ` <span class="sm num mut nw">${esc(r.prog)}</span>` : ""}${r.execTxt ? ` <span class="sm mut nw"${r.execPool ? ' data-exec-loc="1"' : ""}>${esc(r.execTxt)}</span>` : ""}</td><td class="r" data-label="${dlEst}">${r.estHtml}</td><td class="r" data-label="${dlUsed}">${esc(r.usedText)}</td>`
    + `<td class="r hide-sm">${esc(r.startText)}</td><td class="r" data-label="${dlEnd}">${esc(r.endText)}</td><td class="mono ${r.outCls} ell hide-sm" style="max-width:340px" ${r.outTip ? tip(r.outTip) : ""}>${esc(r.outTxt)}</td></tr>`;
}
function jdetNetRowHtml(j, idx, runIdx) { return jdetNetRowFromModel(jdetNetRowModel(j, idx, runIdx)); }
function projectJobsNetBodyModel() {
  JDET_OCC_SIG = runOccSig(EV);
  const items = JDET_NET.items || [], total = JDET_NET.total ?? 0;
  const filtered = !!(JDET_NET.q.trim() || JDET_NET.status !== "all" || JDET_NET.group || JDET_NET.lane);
  const pages = Math.max(1, Math.ceil(total / JDET_NET.limit));
  const cur = Math.min(pages, Math.floor(JDET_NET.offset / JDET_NET.limit) + 1);
  const from = JDET_NET.offset + 1, to = Math.min(JDET_NET.offset + items.length, total);
  const runIdx = JDET_NET.loaded && items.length ? buildRunEtaIndex() : null;
  return {
    focusNote: JDET_NET.focusNote || "",
    err: JDET_NET.err || "",
    loading: !!JDET_NET.loading,
    loaded: !!JDET_NET.loaded,
    emptyText: t("member.page_jdet_empty") + (filtered ? t("member.page_jdet_empty_hint") : ""),
    showZeroPrev: !items.length && JDET_NET.offset > 0,
    rows: runIdx ? items.map((j, i) => jdetNetRowModel(j, i, runIdx)) : [],
    rangeText: total > 0 ? t("member.page_jdet_page_range", {from, to, total}) : t("member.page_jdet_page_zero"),
    pageText: t("member.page_jdet_page_num", {cur, pages}),
    canPrev: JDET_NET.offset > 0 && !JDET_NET.loading,
    canNext: !!JDET_NET.hasMore && !JDET_NET.loading,
  };
}
function jdetNetBodyHtml() {
  const m = projectJobsNetBodyModel();
  const parts = [];
  if (m.focusNote) parts.push(`<div class="sm mut jdet-note" role="status">${esc(m.focusNote)}</div>`);
  if (m.err) parts.push(`<div class="sm jdet-note" role="alert"><span class="jdet-err">${esc(t("member.page_jdet_load_err", {msg: m.err}))}</span><button type="button" class="btn" data-jretry>${esc(t("member.page_retry"))}</button></div>`);
  if (!m.loaded) {
    if (m.loading || !m.err) parts.push(`<div class="sm mut jdet-empty" role="status">${esc(t("member.page_jdet_loading"))}</div>`);
    return parts.join("");
  }
  if (!m.rows.length) {
    parts.push(`<div class="sm mut jdet-empty">${esc(m.emptyText)}</div>`);
    if (m.showZeroPrev) parts.push(`<div class="jdet-pager"><span class="sm mut num">${esc(t("member.page_jdet_page_zero"))}</span><span class="sp"></span><button type="button" class="btn" data-jpage="prev"${m.loading ? " disabled" : ""}>${esc(t("member.page_jdet_prev"))}</button></div>`);
    return parts.join("");
  }
  const table = `<div class="scroll"><table class="jdet jdet-net"><tr class="m-hd"><th>${esc(t("member.page_jdet_th_job"))}</th><th>${esc(t("member.page_jdet_th_st"))}</th><th class="r">${esc(t("member.page_jdet_th_est"))}</th><th class="r">${esc(t("member.page_jdet_th_used"))}</th><th class="r hide-sm">${esc(t("member.page_jdet_th_start"))}</th><th class="r">${esc(t("member.page_jdet_th_end"))}</th><th class="hide-sm">${esc(t("member.page_jdet_th_out"))}</th></tr>${m.rows.map(jdetNetRowFromModel).join("")}</table></div>`;
  const pager = `<div class="jdet-pager"><span class="sm mut num">${esc(m.rangeText)}</span>${m.loading ? `<span class="sm mut">${esc(t("member.page_jdet_loading"))}</span>` : ""}<span class="sp"></span><button type="button" class="btn" data-jpage="prev"${m.canPrev ? "" : " disabled"}>${esc(t("member.page_jdet_prev"))}</button><span class="sm mut num">${esc(m.pageText)}</span><button type="button" class="btn" data-jpage="next"${m.canNext ? "" : " disabled"}>${esc(t("member.page_jdet_next"))}</button></div>`;
  parts.push(table, pager);
  return parts.join("");
}
function jdetQueryKey({lane, status, group, q, offset, limit, focus}) {
  return JSON.stringify([D?.id || "", lane || "", status || "active", group || "", (q || "").trim(), offset || 0, limit || JDET_PAGE_LIMIT, focus?.lane || "", focus?.id || ""]);
}
function scheduleHighlightFocusedJob(lane, id, hlKey, targetIdx) {
  if (typeof V2_PG_ACTIVE !== "undefined" && V2_PG_ACTIVE) {
    afterProjectV2Flush(() => {
      if (JDET_NET.focusHlKey !== hlKey || JDET_NET.focusIdx !== targetIdx) return;
      highlightFocusedJobRow(lane, id);
    });
  } else {
    highlightFocusedJobRow(lane, id);
  }
}
function highlightFocusedJobRow(lane, id) {
  const body = document.getElementById("jdet-body");
  if (!body) return;
  const rows = body.querySelectorAll?.("tr[data-job-id]") || [];
  let row = null;
  if (JDET_NET.focusIdx != null) {
    const localIdx = JDET_NET.focusIdx - JDET_NET.offset;
    for (const r of rows) {
      if (Number(r.dataset?.jidx) === localIdx && r.dataset?.jobLane === lane && r.dataset?.jobId === id) { row = r; break; }
    }
  }
  if (!row) {
    for (const r of rows) {
      if (r.dataset?.jobLane === lane && r.dataset?.jobId === id) { row = r; break; }
    }
  }
  if (!row) return;
  row.classList?.add?.("hl");
  row.scrollIntoView?.({block: "center"});
  const key = `${lane}\0${id}`;
  pgTimeout(() => {
    if (JDET_NET.focusHlKey === key) JDET_NET.focusHlKey = "";
    row.classList?.remove?.("hl");
  }, 2500);
}
async function loadJobsPage({focus = null, allowRelax = false, silent = false, forceRev = null} = {}) {
  if (FRAME_DESTROYED || !LIVE || !D?.lite) return false;
  const projId = D.id, gen = FRAME_GEN, reqAc = FRAME_AC;
  const lane = JDET_NET.lane || "", status = JDET_NET.status || "active", group = JDET_NET.group || "", q = (JDET_NET.q || "").trim();
  const offset = Math.max(0, Number(JDET_NET.offset) || 0), limit = Math.max(1, Math.min(200, Number(JDET_NET.limit) || JDET_PAGE_LIMIT));
  const reqRev = forceRev != null ? forceRev : (D.revisions?.jobs ?? JDET_NET.jobsRev ?? "");
  const qKey = jdetQueryKey({lane, status, group, q, offset, limit, focus});
  if (qKey !== JDET_NET.queryKey || forceRev != null) etagClear("jobs.json");
  const qs = new URLSearchParams();
  qs.set("offset", String(offset));
  qs.set("limit", String(limit));
  if (status) qs.set("status", status);
  if (lane) qs.set("lane", lane);
  if (group) qs.set("group", group);
  if (q) qs.set("q", q);
  if (focus?.lane && focus?.id) { qs.set("focus_lane", focus.lane); qs.set("focus_id", focus.id); }
  if (reqRev) qs.set("rev", String(reqRev));
  const seq = ++JDET_NET.reqSeq;
  JDET_NET.loading = true;
  JDET_NET.inflightRev = reqRev || "";
  JDET_NET.err = null;
  if (!silent) patchJobDetails();
  try {
    const res = await etagFetch(projUrl("jobs.json?" + qs.toString()), "jobs.json", reqAc ? {signal: reqAc.signal} : undefined, () => !FRAME_DESTROYED && gen === FRAME_GEN && seq === JDET_NET.reqSeq && D?.id === projId);
    if (FRAME_DESTROYED || gen !== FRAME_GEN || res.stale || seq !== JDET_NET.reqSeq || D?.id !== projId) return false;
    JDET_NET.loading = false;
    JDET_NET.inflightRev = null;
    if (res.notModified) {
      JDET_NET.loaded = true;
      if (reqRev) JDET_NET.jobsRev = reqRev;
      JDET_NET.queryKey = qKey;
      if (!silent) patchJobDetails();
      return false;
    }
    const body = res.body || {};
    if (body.id && body.id !== projId) return false;
    if (body.rev_mismatch) {
      const nextRev = body.jobs_rev || "";
      JDET_NET.items = [];
      JDET_NET.loaded = false;
      JDET_NET.jobsRev = nextRev || null;
      etagClear("jobs.json");
      if (JDET_NET.revRetries < 2) {
        JDET_NET.revRetries += 1;
        if (nextRev && D.revisions?.jobs !== nextRev) poll();
        return loadJobsPage({focus, allowRelax, silent, forceRev: nextRev});
      }
      JDET_NET.revRetries = 0;
    } else {
      JDET_NET.revRetries = 0;
    }
    const total = Number(body.total) || 0;
    const items = Array.isArray(body.items) ? body.items : [];
    const nextOff = Math.max(0, Number(body.offset) || 0);
    if (!focus && nextOff > 0 && !items.length && total > 0) {
      JDET_NET.offset = Math.floor((total - 1) / limit) * limit;
      return loadJobsPage({silent, forceRev: body.jobs_rev || reqRev});
    }
    JDET_NET.items = items;
    JDET_NET.total = total;
    JDET_NET.offset = nextOff;
    JDET_NET.limit = Math.max(1, Number(body.limit) || limit);
    JDET_NET.hasMore = !!body.has_more;
    JDET_NET.jobsRev = body.jobs_rev || reqRev || null;
    JDET_NET.loaded = true;
    JDET_NET.err = null;
    JDET_NET.queryKey = jdetQueryKey({lane, status, group, q, offset: nextOff, limit: JDET_NET.limit, focus: null});
    if (focus?.lane && focus?.id) {
      if (body.focus_index != null && Number(body.focus_index) >= 0) {
        const fIdx = Number(body.focus_index);
        const hlKey = `${focus.lane}\0${focus.id}`;
        JDET_NET.focus = null;
        JDET_NET.focusIdx = fIdx;
        JDET_NET.focusHlKey = hlKey;
        patchJobDetails();
        scheduleHighlightFocusedJob(focus.lane, focus.id, hlKey, fIdx);
        return true;
      }
      if (allowRelax && (JDET_NET.lane || JDET_NET.status !== "all" || JDET_NET.group || JDET_NET.q.trim())) {
        GF_AUTO_ALL = false;
        JDET_NET.lane = "";
        JDET_NET.status = "all";
        JDET_NET.group = "";
        JDET_NET.q = "";
        JDET_NET.offset = 0;
        LS.set("gfilter", "");
        SS.set("jq", "");
        const inp = document.querySelector?.("[data-jq]");
        if (inp) inp.value = "";
        JDET_NET.focusNote = t("member.page_jdet_focus_relaxed");
        return loadJobsPage({focus, allowRelax: false});
      }
      JDET_NET.focus = null;
      JDET_NET.focusIdx = null;
      JDET_NET.focusHlKey = "";
      JDET_NET.focusNote = t("member.page_jdet_focus_miss", {id: focus.id, lane: jdetLaneLabel(focus.lane)});
      patchJobDetails();
      return false;
    }
    JDET_NET.focusIdx = null;
    patchJobDetails();
    return true;
  } catch (e) {
    if (FRAME_DESTROYED || gen !== FRAME_GEN || reqAc?.signal?.aborted || seq !== JDET_NET.reqSeq || D?.id !== projId) return false;
    JDET_NET.loading = false;
    JDET_NET.inflightRev = null;
    JDET_NET.err = e?.message || String(e);
    etagClear("jobs.json");
    patchJobDetails();
    return false;
  }
}
function focusJob(lane, id) {
  if (!id) return false;
  const det = document.querySelector("details.jobs");
  if (D?.lite && LIVE) {
    if (det && !(typeof V2_PG_ACTIVE !== "undefined" && V2_PG_ACTIVE)) { det.open = true; SS.set("jobsOpen", true); hydrateLazy(det, true); }
    else { SS.set("jobsOpen", true); render(); }
    JDET_NET.focusNote = "";
    const curRev = D.revisions?.jobs || "";
    const localIdx = JDET_NET.loaded && (!curRev || JDET_NET.jobsRev === curRev)
      ? JDET_NET.items.findIndex(x => (!lane || x.lane === lane) && x.id === id) : -1;
    if (localIdx >= 0) {
      const hit = JDET_NET.items[localIdx];
      const targetIdx = JDET_NET.offset + localIdx;
      const hlKey = `${hit.lane}\0${hit.id}`;
      JDET_NET.focus = null;
      JDET_NET.focusIdx = targetIdx;
      JDET_NET.focusHlKey = hlKey;
      if (typeof V2_PG_ACTIVE !== "undefined" && V2_PG_ACTIVE) {
        afterProjectV2Flush(() => {
          if (JDET_NET.focusHlKey !== hlKey || JDET_NET.focusIdx !== targetIdx) return;
          patchJobDetails();
          scheduleHighlightFocusedJob(hit.lane, hit.id, hlKey, targetIdx);
        });
      } else {
        patchJobDetails();
        highlightFocusedJobRow(hit.lane, hit.id);
      }
      return true;
    }
    const targetLane = lane || (tlJobsOf(D).find(x => x.id === id && !x.dep_ref)?.lane || "");
    JDET_NET.focus = {lane: targetLane, id};
    JDET_NET.revRetries = 0;
    loadJobsPage({focus: {lane: targetLane, id}, allowRelax: true});
    return true;
  }
  const j = (lane ? D.jobs.find(x => x.lane === lane && x.id === id && !x.dep_ref) : null) || D.jobs.find(x => x.id === id && !x.dep_ref);
  if (!j) return false;
  if (j.status === "done" && LS.get("filter", "open") !== "all") LS.set("filter", "all");
  GF_AUTO_ALL = false;
  LS.set("gfilter", "");
  SS.set("jq", "");
  const filt = LS.get("filter", "open");
  const laneJobs = jobsOf(j.lane).filter(x => matchJob(x, filt, "", ""))
    .sort((a, b) => JDET_ORDER[a.status] - JDET_ORDER[b.status] || (a.status === "done" ? (b.end_ts || 0) - (a.end_ts || 0) : 0));
  const idx = laneJobs.findIndex(x => x.id === id);
  if (idx >= JDET_INIT) {
    const m = SS.get("more", {});
    m[j.lane] = Math.max(Number(m[j.lane]) || JDET_INIT, JDET_INIT + Math.ceil((idx + 1 - JDET_INIT) / JDET_STEP) * JDET_STEP);
    SS.set("more", m);
  }
  const o = new Set(SS.get("open", D.lanes.map(l => l.id))); o.add(j.lane); SS.set("open", [...o]);
  if (D.lanes.find(l => l.id === j.lane)?.done_lane) SS.set("dlaneOpen", true);
  SS.set("jobsOpen", true); render();
  const focusRow = () => {
    const row = document.getElementById("job-" + id);
    if (row) {
      for (let p = row.closest?.("details"); p; p = p.parentElement?.closest?.("details")) p.open = true;
      row.classList.add("hl"); row.scrollIntoView({block: "center"}); pgTimeout(() => row.classList.remove("hl"), 2500);
    }
  };
  if (typeof V2_PG_ACTIVE !== "undefined" && V2_PG_ACTIVE) afterProjectV2Flush(focusRow);
  else focusRow();
  return true;
}
window.focusJobDetail = focusJob;
function patchJobDetails() {
  if (typeof V2_PG_ACTIVE !== "undefined" && V2_PG_ACTIVE && typeof syncProjectV2Jobs === "function") {
    syncProjectV2Jobs();
    tipCheck();
    return;
  }
  const body = document.getElementById("jdet-body"); if (!body) return;
  if (D?.lite && LIVE) {
    for (const b of document.querySelectorAll("[data-jstatus]")) {
      const on = b.dataset.jstatus === JDET_NET.status;
      b.classList.toggle("on", on);
      b.setAttribute?.("aria-pressed", on ? "true" : "false");
    }
    const lWrap = document.getElementById("jdet-lfilt");
    if (lWrap && (D.lanes || []).length > 5) {
      lWrap.innerHTML = jdetLaneFilterHtml(JDET_NET.lane);
      if (FMENU === "jlane") placeOpenFilterMenu();
    } else {
      if (FMENU === "jlane") clearStaleFilterMenu();
      for (const b of document.querySelectorAll("[data-jlane]")) b.classList.toggle("on", (b.dataset.jlane || "") === JDET_NET.lane);
    }
    const gWrap = document.getElementById("jdet-gfilt");
    if (gWrap && D.groups.length > 5) {
      gWrap.innerHTML = groupFilterHtml(JDET_NET.group);
      if (FMENU === "gfilt") placeOpenFilterMenu();
    } else {
      if (FMENU === "gfilt") clearStaleFilterMenu();
      for (const b of document.querySelectorAll("[data-g]")) b.classList.toggle("on", (b.dataset.g || "") === JDET_NET.group);
    }
    syncGroupRowState();
    const clr = document.querySelector("[data-jq-clear]");
    if (clr) clr.style.display = JDET_NET.q ? "" : "none";
    morphHtml(body, jdetNetBodyHtml());
    invalidateSection(body);
    tipCheck();
    return;
  }
  const gf = LS.get("gfilter", ""), jq = SS.get("jq", ""), q = jq.trim().toLowerCase();
  const filt = effectiveJobFilter(gf, q);
  const cnt = jobDetailsCounts(gf, q);
  const labels = {open: t("member.page_jdet_f_open", {n: cnt.open}), all: t("member.page_tl_hf_all", {n: cnt.all}), failed: t("member.page_jdet_f_fail", {n: cnt.failed})};
  for (const [k, v] of Object.entries(labels)) {
    const b = document.querySelector(`[data-f="${k}"]`);
    if (b) { b.textContent = v; b.classList.toggle("on", k === filt); }
  }
  const gWrap = document.getElementById("jdet-gfilt");
  if (gWrap && D.groups.length > 5) {
    gWrap.innerHTML = groupFilterHtml(gf);
    if (FMENU === "gfilt") placeOpenFilterMenu();
  } else {
    if (FMENU === "gfilt") clearStaleFilterMenu();
    for (const b of document.querySelectorAll("[data-g]")) b.classList.toggle("on", (b.dataset.g || "") === gf);
  }
  syncGroupRowState();
  const clr = document.querySelector("[data-jq-clear]");
  if (clr) clr.style.display = jq ? "" : "none";
  const tables = MORPH_OK ? new Map() : null;
  morphHtml(body, jobDetailsBody(filt, gf, q, tables));
  patchJobTables(body, tables);
  invalidateSection(body);
  tipCheck();
}
function jobDetailsInner(tables) {
  if (D?.lite && LIVE) {
    const gFiltHtml = D.groups.length ? `<div id="jdet-gfilt">${groupFilterHtml(JDET_NET.group)}</div>` : "";
    const lFiltHtml = (D.lanes || []).length > 1 ? `<div id="jdet-lfilt">${jdetLaneFilterHtml(JDET_NET.lane)}</div>` : "";
    return `<div class="row" style="flex-wrap:wrap;gap:8px;margin-top:6px">${jdetStatusFilterHtml(JDET_NET.status)}`
      + `<div class="jsearch"><input type="search" data-jq value="${esc(JDET_NET.q)}" placeholder="${esc(t("member.page_jdet_search_ph"))}" aria-label="${esc(t("member.page_jdet_search_aria"))}"><button type="button" class="jsearch-x" data-jq-clear title="${esc(t("member.page_jdet_clear"))}" aria-label="${esc(t("member.page_jdet_clear"))}" style="${JDET_NET.q ? "" : "display:none"}">×</button></div>`
      + `${lFiltHtml}${gFiltHtml}</div>`
      + `<div id="jdet-body">${jdetNetBodyHtml()}</div>`;
  }
  const gf = LS.get("gfilter", ""), jq = SS.get("jq", ""), q = jq.trim().toLowerCase();
  const filt = effectiveJobFilter(gf, q);
  const cnt = jobDetailsCounts(gf, q);
  const gFiltHtml = D.groups.length ? `<div id="jdet-gfilt">${groupFilterHtml(gf)}</div>` : "";
  return `<div class="row" style="flex-wrap:wrap;gap:8px;margin-top:6px"><div class="seg">${[["open", t("member.page_jdet_f_open", {n: cnt.open})], ["all", t("member.page_tl_hf_all", {n: cnt.all})], ["failed", t("member.page_jdet_f_fail", {n: cnt.failed})]].map(([k, v]) =>
    `<button data-f="${k}" class="${k === filt ? "on" : ""}">${esc(v)}</button>`).join("")}</div>
    <div class="jsearch"><input type="search" data-jq value="${esc(jq)}" placeholder="${esc(t("member.page_jdet_search_ph"))}" aria-label="${esc(t("member.page_jdet_search_aria"))}"><button type="button" class="jsearch-x" data-jq-clear title="${esc(t("member.page_jdet_clear"))}" aria-label="${esc(t("member.page_jdet_clear"))}" style="${jq ? "" : "display:none"}">×</button></div>
    ${gFiltHtml}</div>
    <div id="jdet-body">${jobDetailsBody(filt, gf, q, tables)}</div>`;
}
function projectJobsInnerModel(tables) {
  const isLite = !!(D?.lite && LIVE);
  const lanes = D?.lanes || [];
  const groups = D?.groups || [];
  if (isLite) {
    return {
      isLite: true,
      statuses: JDET_STATUSES.map(k => ({key: k, label: t("member.page_jdet_st_" + k), active: k === JDET_NET.status})),
      q: JDET_NET.q,
      laneValue: JDET_NET.lane,
      laneUseMenu: lanes.length > 5,
      laneOptions: lanes.length > 1
        ? [{value: "", label: lanes.length > 5 ? t("member.page_jdet_lane_all_n", {n: lanes.length}) : t("member.page_jdet_lane_all"), dot: "", search: ""},
          ...lanes.map(l => ({value: String(l.id), label: laneName(l, D.hosts), dot: "", search: `${l.id} ${laneName(l, D.hosts)} ${l.queue || ""}`}))]
        : [],
      groupValue: JDET_NET.group,
      groupUseMenu: groups.length > 5,
      groupOptions: groups.length
        ? [{value: "", label: groups.length > 5 ? t("member.page_jdet_all_grp_n", {n: groups.length}) : t("member.page_jdet_all_grp"), dot: "", search: ""},
          ...groups.map(g => ({value: String(g.id), label: String(g.label), dot: String(g.color || ""), search: `${g.label} ${g.id}`}))]
        : [],
      net: projectJobsNetBodyModel(),
      legacyBodyHtml: "",
    };
  }
  const gf = LS.get("gfilter", ""), jq = SS.get("jq", ""), q = jq.trim().toLowerCase();
  const filt = effectiveJobFilter(gf, q);
  const cnt = jobDetailsCounts(gf, q);
  return {
    isLite: false,
    statuses: [
      {key: "open", label: t("member.page_jdet_f_open", {n: cnt.open}), active: filt === "open"},
      {key: "all", label: t("member.page_tl_hf_all", {n: cnt.all}), active: filt === "all"},
      {key: "failed", label: t("member.page_jdet_f_fail", {n: cnt.failed}), active: filt === "failed"},
    ],
    q: jq,
    laneValue: "",
    laneUseMenu: false,
    laneOptions: [],
    groupValue: gf,
    groupUseMenu: groups.length > 5,
    groupOptions: groups.length
      ? [{value: "", label: groups.length > 5 ? t("member.page_jdet_all_grp_n", {n: groups.length}) : t("member.page_jdet_all_grp"), dot: "", search: ""},
        ...groups.map(g => ({value: String(g.id), label: String(g.label), dot: String(g.color || ""), search: `${g.label} ${g.id}`}))]
      : [],
    net: null,
    legacyBodyHtml: jobDetailsBody(filt, gf, q, tables),
  };
}
function projectJobsShellModel(tables) {
  const sumN = D.lite && D.lite_meta ? (Number(D.lite_meta.jobs_total) || 0) : realJobsOf(D).length;
  if (!sumN) return null;
  const open = !!SS.get("jobsOpen", false);
  return {total: sumN, open, inner: open ? projectJobsInnerModel(tables) : null};
}
function jobDetails(tables) {
  const m = projectJobsShellModel(tables);
  if (!m) return "";
  return `<details class="jobs" ${m.open ? "open" : 'data-lazy="jobs"'}><summary>${esc(t("member.page_jdet_sum", {n: m.total}))}</summary><div class="lazy-body">${m.open ? jobDetailsInner(tables) : ""}</div></details>`;
}
function hydrateLazy(det, skipNet = false) {
  const kind = det?.dataset?.lazy;
  if (!kind) return false;
  det.removeAttribute?.("data-lazy");
  const box = det.querySelector?.(".gdl, .lazy-body");
  if (!box) return false;
  invalidateSection(det);
  if (kind === "gdone") box.innerHTML = groupsDoneRowsHtml();
  else if (kind === "res") {
    if (D?.lite && LIVE) RES_STATE.active = true;
    box.innerHTML = chartSection("res", resourcesCardInner);
    if (D?.lite && LIVE && !skipNet) maybeLoadResources();
  }
  else if (kind === "jobs") {
    const tables = MORPH_OK ? new Map() : null;
    box.innerHTML = jobDetailsInner(tables);
    patchJobTables(box, tables);
    if (D?.lite && LIVE && !skipNet && jdetNeedsLoad()) loadJobsPage();
  }
  return true;
}
