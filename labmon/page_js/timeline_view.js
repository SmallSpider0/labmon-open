// worker 推演里“等谁跑完才轮到”（[[项目, 任务]]）：本项目的写任务名，别的项目写“项目 的 任务”；空档上的短标签别的项目写“让位 项目”
const afterShort = af => { const o = [...new Set(af.filter(([p]) => p !== D.id).map(([p]) => p))]; return o.length ? t("member.page_after_yield", {list: o.join(t("member.page_list_sep"))}) : t("member.page_after_wait", {list: af.map(x => x[1]).join(t("member.page_list_sep"))}); };
const bandRect = (k, x, y, w, h, a = "") => `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="2" ${k === "down" ? `fill="var(--bad)" fill-opacity=".8"` : k === "ephoff" ? `fill="var(--faint)" fill-opacity=".32" stroke="var(--faint)" stroke-opacity=".55"` : k === "nospan" ? `fill="var(--faint)" fill-opacity=".45"`
  : k === "ret" ? `fill="var(--accent)" fill-opacity=".12" stroke="var(--accent)" stroke-dasharray="3 2"` : k === "deadline_soft" ? `fill="var(--warn)" fill-opacity=".14" stroke="var(--warn)" stroke-opacity=".65" stroke-dasharray="3 2"` : `fill="url(#hatchw)" stroke="var(--warn)" stroke-opacity=".7"`} ${a}/>`;
const tickLine = (x, y, h, k = "") => `<line x1="${x}" x2="${x}" y1="${y}" y2="${y + h}" stroke="${k === "eph_down" ? "var(--bad)" : "var(--warn)"}" stroke-width="2"/>`;
// 失败的尝试：常常只跑几秒，长度看不出来，所以底边细红条之外再画一个红色圆标（挨在一起的几次合成一个，写次数）
const attemptMark = (x, y, n, a = "") => `<g ${a}><circle cx="${x}" cy="${y}" r="6" fill="var(--bad)" stroke="var(--card)" stroke-width="1.5"/>`
  + `<text x="${x}" y="${y + 3.5}" text-anchor="middle" style="font-size:${n > 9 ? 8 : 9.5}px;font-weight:700;fill:#fff;pointer-events:none">${n > 1 ? n : "!"}</text></g>`;
// 时间线下方图例的条目（tlShow 只列图上出现了的；样例用图上第一个组的颜色；第 4 项详述放入悬停）
function tlItems(c, occCol = "var(--faint)") {
  const sw = tlSw;
  return [
    ["done", t("member.page_st_done"), sw(jobBar("done", false, 0, 1, 22, 10, c))],
    ["running", t("member.page_st_running"), sw(jobBar("running", false, 0, 1, 22, 10, c, .45)), t("member.page_tl_leg_run")],
    ["queued", t("member.page_st_queued"), sw(jobBar("queued", false, 0, 1, 22, 10, c)), t("member.page_tl_leg_q")],
    ["hold", t("member.page_tl_leg_hold"), sw(jobBar("done", true, 0, 1, 22, 10, c))],
    ["failed", t("member.page_st_failed"), sw(jobBar("failed", false, 0, 1, 22, 10, "var(--bad)"))],
    ["killed", t("member.page_tl_leg_killed"), sw(jobBar("stopped", false, 0, 1, 22, 10, "var(--warn)"))],
    ["unknown", t("member.page_st_unknown"), sw(jobBar("unknown", false, 0, 1, 22, 10, "var(--muted)"))],
    ["attempt", t("member.page_tl_leg_att"), sw(`<rect x="0" y="8" width="22" height="3" rx="1" fill="var(--bad)"/>` + attemptMark(11, 6, 1), 22), t("member.page_tl_leg_att_tip")],
    ["dep", t("member.page_tl_leg_dep"), sw(`<path d="M1 2H5V7H16V9" fill="none" stroke="var(--fg)" stroke-opacity=".4" stroke-dasharray="2 2"/><path d="M13 8L16 12L19 8Z" fill="var(--fg)" fill-opacity=".5"/>`),
      t("member.page_tl_leg_dep_tip")],
    ["gap", t("member.page_tl_leg_gap"), sw(`<line x1="0" x2="22" y1="6" y2="6" stroke="var(--faint)" stroke-dasharray="2 3"/>`), t("member.page_tl_leg_gap_tip")],
    ...occItems(occCol, t("member.page_tl_leg_oth")),
    ["util", t("member.page_tl_leg_util"), sw(`<path d="M0 11L5 4L10 6L15 2L22 7L22 12L0 12Z" fill="var(--accent)" fill-opacity=".13"/><path d="M0 11L5 4L10 6L15 2L22 7" fill="none" stroke="var(--accent)" stroke-opacity=".7"/>`),
      t("member.page_tl_leg_util_tip")],
    ["cpu", t("member.page_tl_leg_cpu"), sw(`<path d="M0 9L5 6L10 7L15 3L22 5" fill="none" stroke="var(--cpu)" stroke-width="1.5"/>`),
      t("member.page_tl_leg_cpu_tip")],
    ["down", t("member.page_tl_leg_down"), sw(bandRect("down", 0, 2, 22, 8))],
    ["ephoff", t("member.page_ev_ephoff"), sw(bandRect("ephoff", 0, 2, 22, 8)), t("member.page_tl_leg_ephoff_tip")],
    ["warn", t("member.page_tl_leg_warn"), sw(bandRect("warn", 0, 2, 22, 8)), t("member.page_tl_leg_warn_tip")],
    ["ret", t("member.page_ev_ret_drain"), sw(bandRect("ret", 0, 2, 22, 8)), t("member.page_tl_leg_ret_tip")],
    ["nospan", t("member.page_ev_nospan"), sw(bandRect("nospan", 0, 2, 22, 8)), t("member.page_tl_leg_nospan_tip")],
    ["restart", t("member.page_tl_leg_restart"), sw(tickLine(6, 0, 12), 12), t("member.page_tl_leg_restart_tip")],
    ["maint", t("common.evk_project_maintenance"), sw(`<polygon points="6,1 11,6 6,11 1,6" fill="var(--warn)" stroke="var(--card)" stroke-width="1.2"/>`, 12), t("member.page_tl_leg_maint_tip")],
    expiryLegend()];
}
function timelineCard() {
  return `<div class="card" style="margin-top:10px"><div class="row" style="flex-wrap:wrap"><span class="hd">${esc(t("member.page_tl_title"))}</span>${helpTip("p_tl")}<span class="sm mut" id="tllegend" data-own></span><span class="sp"></span>
    <span id="tlbar" data-own class="row" style="gap:6px"></span></div>
    <div id="tlbox" data-own style="margin-top:6px"></div><div id="tlkey" data-own class="tlkey"></div></div>`;
}
let TLH = {};      // 时间线主机表头折线的悬停采样数据（hostRow 填充，tlHostHover 读）
const OC_LAST = new Map(), OC_LK = new Map();     // 「别的项目」行拖动期间的分道锁（#247）：保留已见任务道号与最大道数，松手后按可见任务收紧
const occKey = x => `${x.p}\0${x.lane || ""}\0${x.n}\0${x.t0}\0${x.t1}`;
function ocPack(hid, visOc) {
  if (!TL.lk) {
    // 非拖动时按当前可见任务紧凑分道（#247：松手后收紧回可见道数），拖动锁期间走 OC_LK 防跳
    const n = visOc.length ? tlPack(visOc) : 1;
    OC_LAST.set(hid, {n, ks: new Map(visOc.map(x => [occKey(x), {k: x.k, t0: x.t0, t1: x.t1}]))});
    return tlRowLayout(n, OCC_OTHER_LAY);
  }
  let lk = OC_LK.get(hid);
  if (!lk) {
    const prev = OC_LAST.get(hid);
    lk = prev ? {n: prev.n, ks: new Map(prev.ks)} : {n: 1, ks: new Map()};
    OC_LK.set(hid, lk);
  }
  const taken = [...lk.ks.values()], fresh = [];
  for (const x of visOc) {
    const hit = lk.ks.get(occKey(x));
    if (hit) x.k = hit.k; else fresh.push(x);
  }
  fresh.sort((a, b) => (a.t0 - b.t0) || (a.t1 - b.t1) || String(a.n ?? "").localeCompare(String(b.n ?? "")));
  for (const x of fresh) {
    let k = 0;
    while (taken.some(a => a.k === k && a.t1 > x.t0 + 1 && x.t1 > a.t0 + 1)) k++;
    const rec = {k, t0: x.t0, t1: x.t1};
    x.k = k; lk.ks.set(occKey(x), rec); taken.push(rec);
  }
  lk.n = Math.max(lk.n, ...visOc.map(x => (x.k || 0) + 1));
  return tlRowLayout(lk.n, OCC_OTHER_LAY);
}
// 计算时间线当前可见的主机及车道列表（drawTimeline 与 redraw 校验 FMENU 有效性共用唯一实现，#1162）
function ensureAwayAndExtraIdx(dc, mode) {
  if (dc.awayLanesByHost && dc.extraHosts) return;
  const hostSet = dc.hostById;
  const extraSet = new Set();
  const awayMap = new Map();
  const addAway = (hid, l) => {
    let arr = awayMap.get(hid);
    if (!arr) awayMap.set(hid, arr = []);
    arr.push(l);
  };
  const allLanes = typeof tlLanesOf === "function" ? tlLanesOf(D) : (D.lanes || []);
  for (const l of allLanes) {
    if (!l.pool && l.host && !hostSet.has(l.host)) extraSet.add(l.host);
    const b = laneRowBuckets(l, mode, dc);
    for (const hid of b.jobsByHost.keys()) {
      if (hid && hid !== l.host) addAway(hid, l);
    }
    for (const hid of b.attByHost.keys()) {
      if (hid && hid !== l.host && !(b.jobsByHost.get(hid)?.length)) addAway(hid, l);
    }
  }
  for (const j of realJobsOf(D)) if (j.host && !hostSet.has(j.host)) extraSet.add(j.host);
  for (const a of D.attempts || []) if (a.host && !hostSet.has(a.host)) extraSet.add(a.host);
  dc.awayLanesByHost = awayMap;
  dc.extraHosts = [...extraSet].map(id => hostOf(id, dc));
}
function timelineShownHosts(t0, t1, {mode, showAll, foldDone}, dcArg = null) {
  const win = (a, b) => a != null && b != null && b > t0 && a < t1;
  let hidden = 0;
  const hiddenDoneIds = new Set();
  if (dcArg) ensureAwayAndExtraIdx(dcArg, mode);
  const allLanes = typeof tlLanesOf === "function" ? tlLanesOf(D) : (D.lanes || []);
  const extra = dcArg?.extraHosts || [...new Set([
    ...allLanes.filter(l => !l.pool).map(l => l.host),
    ...realJobsOf(D).map(j => j.host),
    ...(D.attempts || []).map(j => j.host),
  ].filter(id => id && !D.hosts.some(h => h.id === id)))].map(hostOf);
  const poolHasShared = dcArg
    ? hid => (dcArg.lanesByHost.get(hid) || []).some(l => l.shared)
    : hid => allLanes.some(l => l.shared && l.host === hid);
  // 算力池伪主机那一组只放共享清单（#581、#671）；「按主机」视图下伪主机只保留未认领排队任务，已认领任务按 x.host 展开到对应物理机行（#732）
  // 已关闭的临时实例按规格归组画（EPH_GRP，#674），不各占一行
  const allShown = [...D.hosts.filter(h => !ephemeralClosed(h) && (!h.pool || poolHasShared(h.id))), ...[...EPH_GRP.values()].map(g => g.host), ...extra].map(h => {
    const lanes = h.eph_spec ? [EPH_GRP.get(h.id).lane]
      : (dcArg ? (dcArg.lanesByHost.get(h.id) || []) : allLanes.filter(l => l.host === h.id)).filter(l => !l.missing && (!h.pool || l.shared));
    const ran = (l, hid) => rowAtt(l, hid, mode, dcArg).some(x => win(x.t0, x.t1));
    const vis = [];
    for (const l of lanes) {
      if (mode === "host" && h.pool && splitByHost(l)) {
        const rj = rowJobs(l, h.id, mode, dcArg), ra = rowAtt(l, h.id, mode, dcArg);
        if (!rj.length && !ra.length) continue;
        const inWin = rj.some(j => j.status === "queued" || win(jobT0(j), barT1(j))) || ran(l, h.id);
        if (showAll) vis.push(l);
        else if (foldDone && l.done_lane && !l._hist) hiddenDoneIds.add(l.id);
        else if (tlLockFlag(`lane:${h.id}:${l.id}`, inWin)) vis.push(l);
        else hidden++;
        continue;
      }
      const inWin = l.unfinished || rowJobs(l, h.id, mode, dcArg).some(j => win(jobT0(j), barT1(j))) || ran(l, h.id);
      if (showAll) vis.push(l);
      else if (foldDone && l.done_lane && !l._hist) hiddenDoneIds.add(l.id);
      else if (tlLockFlag(`lane:${h.id}:${l.id}`, inWin)) vis.push(l);
      else hidden++;
    }
    // 清单已搬到别的主机、这台还在跑完手上那一格（#100），或「按主机」视图下物理机认领的共享清单任务（#732）：挂在这台物理机下面
    const left = dcArg ? (dcArg.awayLanesByHost.get(h.id) || [])
      : allLanes.filter(l => l.host !== h.id && (rowJobs(l, h.id, mode).length || rowAtt(l, h.id, mode).length));
    const away = [];
    for (const l of left) {
      const rj = rowJobs(l, h.id, mode, dcArg), hasRun = rj.some(j => j.status === "running");
      if (showAll) away.push(l);
      else if (foldDone && l.done_lane && !hasRun) hiddenDoneIds.add(l.id);
      else if (tlLockFlag(`away:${h.id}:${l.id}`, hasRun || rj.some(j => win(jobT0(j), barT1(j))) || ran(l, h.id))) away.push(l);
      else hidden++;
    }
    return [h, [...vis, ...away.map(l => ({...l, away: h.id}))]];
  }).filter(([, vis]) => vis.length);
  return {allShown, hidden, hiddenDoneIds};
}
function drawTimeline() {
  const box = document.getElementById("tlbox"); if (!D || !box?.clientWidth) return;     // 嵌在看板里又被隐藏了：再显示时看板会调它重画
  TLH = {};
  if (!TL.lk) OC_LK.clear();
  tlBind(box); tlFrame();
  const dc = ensurePgDataCache();
  const edges = dc.edges;
  DEPH.ch = depChain(DEPH.id, edges, dc); box.classList.toggle("dh", !!DEPH.ch);     // 悬停着的那格的上下游：重画时照样高亮（laneRow、depLines 读 DEPH.ch）
  const depShow = LS.get("tldep", true);
  box.classList.toggle("nodep", !depShow);
  const B = tlBuf(), {t0, t1} = B, win = (a, b) => a != null && b != null && b > t0 && a < t1;     // B.bt0、B.bt1：这一帧画的范围（拖着平移时左右多画，#650）
  const hasShared = D.lanes.some(splitByHost), mode = tlMode();
  const showAll = LS.get("tlall", false), rows = [], used = new Set(), usedOcc = new Set();
  const foldDone = D.lanes.some(l => !l.done_lane && l.unfinished) || D.lanes.filter(l => l.done_lane).length > 6;   // 有未完成车道或已跑完超过 6 条时默认折起已跑完的无编号车道（#164）
  const {allShown, hidden, hiddenDoneIds} = timelineShownHosts(t0, t1, {mode, showAll, foldDone}, dc);
  // 主机数 ≥ 3 台时提供轻量主机筛选（3–5 台直接内联胶囊，≥ 6 台切自绘单选弹出面板，#259、#1162）
  const hostFilterOn = allShown.length >= 3;
  if (FMENU === "tlhost" && allShown.length <= 5) clearStaleFilterMenu();
  const hostRunning = ([, vis]) => vis.some(l => rowJobs(l, l.away || l.host, mode, dc).some(j => j.status === "running"));
  let hf = hostFilterOn ? LS.get("tlhost", "all") : "all";
  if (hf.startsWith("h:") && !allShown.some(([h]) => h.id === hf.slice(2))) hf = "all";
  const shown = !hostFilterOn || hf === "all" ? allShown
    : hf === "run" ? allShown.filter(hostRunning)
    : allShown.filter(([h]) => h.id === hf.slice(2));
  // 车道名右边用计划项配色的圆点标出这段时间里它跑的计划项：图上不止一个计划项时才画（只有一个时标题旁已列出）
  const gsOf = l => laneGroups(rowJobs(l, l.away || l.host, mode, dc).filter(j => win(jobT0(j), barT1(j))));
  const multi = tlLockFlag("multi", new Set(shown.flatMap(([, vis]) => vis.flatMap(gsOf))).size > 1);
  const pks = new Map(), runIdx = dc.runEtaIdx;
  // 每台主机一组：表头一行（主机名、利用率、事件），同机别的项目占了卡时一行，下面是这台的车道
  for (const [h, vis] of shown) {
    const hb = hostBands(h.id, dc), allOc = (EV.occ?.[h.id] || []).map(x => ({...x}));
    const visOc = allOc.filter(x => win(x.t0, occEnd(x, NOW)));     // 按当前窗口可见任务重排分道与行高（#247），拖动中由 tlLockFlag/tlLockRow 防跳动
    const ocHas = tlLockFlag(`occ:${h.id}`, visOc.length > 0), bufOc = B.k ? allOc.filter(x => occEnd(x, NOW) > B.bt0 && x.t0 < B.bt1) : visOc;     // 多画的那段里的也分道、画上
    const ev = tlLockFlag(`ev:${h.id}`, hb.iv.some(x => win(x.t0, x.t1)) || hb.ticks.some(x => x.t >= t0 && x.t <= t1));     // 看的这段有事件：表头底边加一条色带
    rows.push({key: `host:${h.id}`, h: ev ? 36 : 22, sep: true, draw: (y, hh, c) => hostRow(h, hb, ev, y, hh, c), lab: (y, hh, c) => hostLab(h, ev, y, hh, c)});
    if (ocHas) {
      for (const x of visOc) {
        if (ocOth(x)) {
          const pn = otherPersonName(x);
          usedOcc.add(pn ? `__person__:${pn}` : "__other__");
        } else if (x.p) {
          usedOcc.add(x.p);
        }
      }
      const ocLay = ocPack(h.id, bufOc);
      rows.push({key: `occ:${h.id}`, h: ocLay.h, draw: (y, hh, c) => othersRow(h, bufOc, ocLay, y, hh, c), lab: (y, hh, c) => othersLab(h, visOc, allOc, y, hh, c)});
    }
    vis.forEach(l => {
      const js = rowJobs(l, l.away || l.host, mode, dc), pk = parPack(l, js, dc);
      pks.set(l, pk);
      rows.push({key: `lane:${l.away || l.host}:${l.id}`, h: pk.h,
        measure: (y, hh, c, visible) => laneMeasure(l, js, pk, y, hh, c, used, visible, dc),
        draw: (y, hh, c, layout) => laneRow(l, hb, y, hh, c, layout, runIdx, dc),
        lab: (y, hh, c) => laneLab(l, multi ? gsOf(l) : [], y, hh, c, pk, dc)});
    });
  }
  const hiddenDone = hiddenDoneIds.size;
  const hideMsg = [hiddenDone ? t("member.page_tl_hid_done", {n: hiddenDone}) : "", hidden ? t("member.page_tl_hid_idle", {n: hidden}) : ""].filter(Boolean).join(t("member.page_list_sep"));
  const hasDone = foldDone && D.lanes.some(l => l.done_lane);
  const emptyHf = hostFilterOn && !shown.length ? `<div class="sm mut" style="margin-top:4px">${t("member.page_tl_hf_empty", {link: `<span class="more" data-tlhf="all">${esc(t("member.page_tl_hf_show_all", {n: allShown.length}))}</span>`})}</div>` : "";
  const more = emptyHf + (hideMsg || showAll ? `<div class="sm mut" style="margin-top:2px"><span class="more" data-tlall="1">${esc(showAll ? t(hasDone ? "member.page_tl_fold_both" : "member.page_tl_fold_idle") : t("member.page_tl_show_more", {msg: hideMsg}))}</span></div>` : "");
  // 左栏要多宽（#108）：主机短名（入池主机留出角标宽、共享清单伪主机含池外提示）、车道名（从 x=18 起，右边留计划项圆点）都写得下；tlSvg 再按上限截
  const lw = Math.max(0, ...shown.flatMap(([h, vis]) => [textW(h.pool ? poolHeadText(h) : hostShort(h)) + (h.pool_label ? POOL_BADGE_W + 4 : 0) + 8,
    ...vis.map(l => {
      const two = pks.get(l).n > 1 && !!parTag(l);
      return 26 + 7 * Math.min(4, multi ? gsOf(l).length : 0) + Math.max(textW(laneLabel(l) + laneTail(l, two)), two ? textW(parTag(l)) * 0.85 : 0);
    })]));
  const pre = timelineControls({hasShared, mode, hostFilterOn, allShown, hostRunning, hf, depShow, edges});
  const hasAnyHistory = ((D.lite_meta?.jobs_total ?? D.jobs?.length) || 0) > 0 || (D.attempts?.length || 0) > 0 || (D.lanes?.length || 0) > 0;
  const emptyText = !rows.length
    ? (!hasAnyHistory && !(hostFilterOn && !shown.length) && !hideMsg ? t("member.page_tl_empty_none") : t("common.tl_empty_window"))
    : "";
  const firstOccKey = [...usedOcc].find(k => k !== "__other__");
  const firstOccCol = !firstOccKey ? "var(--faint)"
    : firstOccKey.startsWith("__person__:") ? personColor(firstOccKey.slice("__person__:".length))
    : (EV.colors?.[firstOccKey] || "var(--faint)");
  tlShow(box, rows, {markers: D.markers, pointMarks: projectMaintenanceMarks(EV), more, emptyText, under: (c, band) => depLines(c, band, edges), lw, pre, items: () => tlItems(gcolor([...used][0]), firstOccCol)});
  if (FMENU === "tlhost") placeOpenFilterMenu();
  const lg = document.getElementById("tllegend");
  if (lg) {
    const grpParts = D.groups.filter(g => used.has(g.id)).map(g => `<span class="nw"><span class="dot" style="background:${g.color}"></span> ${esc(g.label)}</span>`);
    const occParts = [...usedOcc].map(k => {
      if (k === "__other__") return `<span class="nw tl-oth-leg">${tlSw(jobBar("done", false, 0, 1, 22, 10, "var(--muted)", 0, "", true))} ${esc(t("member.page_tl_other_occ"))}</span>`;
      if (k.startsWith("__person__:")) {
        const nm = k.slice("__person__:".length);
        return `<span class="nw tl-person-leg"><span class="dot" style="background:${personColor(nm)}"></span> ${esc(nm)}</span>`;
      }
      return `<span class="nw"><span class="dot" style="background:${EV.colors?.[k] || "var(--faint)"}"></span> ${esc(k)}</span>`;
    });
    const h = [...grpParts, ...occParts].join(" &nbsp;");
    if (lg._tlh !== h) lg.innerHTML = lg._tlh = h;
  }   // 只列这段时间图上有的；拖着时每帧都调，没变不写
  ensureEvents();
  ensureTlFullHist();
  ensureTlOccHist();
}
function timelineControls({hasShared, mode, hostFilterOn, allShown, hostRunning, hf, depShow, edges}) {
  let pre = "";
  if (hasShared) {
    pre += `<div class="seg" role="group" aria-label="${esc(t("member.page_tl_view_aria"))}">`
      + `<button data-tlmode="lane" class="${mode === "lane" ? "on" : ""}" ${tip(t("member.page_tl_mode_lane_tip"))}>${esc(t("member.page_tl_mode_lane"))}</button>`
      + `<button data-tlmode="host" class="${mode === "host" ? "on" : ""}" ${tip(t("member.page_tl_mode_host_tip"))}>${esc(t("member.page_tl_mode_host"))}</button>`
      + `</div>`;
  }
  if (hostFilterOn) {
    const runN = allShown.filter(hostRunning).length;
    if (allShown.length <= 5) {
      pre += `<div class="gfilt tl-hfilt" role="group" aria-label="${esc(t("member.page_tl_hf_aria"))}">`
        + `<button type="button" data-tlhf="all" class="${hf === "all" ? "on" : ""}" aria-pressed="${hf === "all"}">${esc(t("member.page_tl_hf_all", {n: allShown.length}))}</button>`
        + `<button type="button" data-tlhf="run" class="${hf === "run" ? "on" : ""}" aria-pressed="${hf === "run"}">${esc(t("member.page_tl_hf_run", {n: runN}))}</button>`
        + allShown.map(([h]) => {
            const v = `h:${h.id}`;
            return `<button type="button" data-tlhf="${esc(v)}" class="${hf === v ? "on" : ""}" aria-pressed="${hf === v}">${esc(hostShort(h))}</button>`;
          }).join("")
        + `</div>`;
    } else {
      const hOpts = [
        {value: "all", label: t("member.page_tl_hf_all_hosts", {n: allShown.length}), display: t("member.page_tl_hf_all", {n: allShown.length})},
        {value: "run", label: t("member.page_tl_hf_run", {n: runN}), display: t("member.page_tl_hf_run", {n: runN})},
        ...allShown.map(([h]) => ({value: `h:${h.id}`, label: hostShort(h), search: `${h.id} ${hostShort(h)} ${h.label || ""}`})),
      ];
      pre += filterMenu({
        key: "tlhost",
        prefix: t("member.page_tl_hf_pfx"),
        allLabel: t("member.page_tl_hf_all", {n: allShown.length}),
        value: hf,
        active: hf !== "all",
        options: hOpts,
        open: FMENU === "tlhost",
        ariaLabel: t("member.page_tl_hf_aria"),
        searchPlaceholder: t("member.page_tl_hf_search"),
      });
    }
  }
  if (edges.length) pre += `<button class="btn${depShow ? " on" : ""}" data-tldep aria-pressed="${depShow}" ${tip(t(depShow ? "member.page_tl_dep_on_tip" : "member.page_tl_dep_off_tip"))}>${esc(t("member.page_tl_dep_btn"))}</button>`;
  return pre;
}
// 依赖连线（#111）：任务写了 after= / afterany=（worker 推演的 deps）、等的是本项目图上画出来的任务时连线；等别的项目的、等的不在图上的只写在悬停里，
// 早于依赖结束就开始的不连（改成依赖之前起的占位任务，自己在等）。条的位置、行号 r 与行的上下沿 yt、yb 是 laneMeasure 记进 c.pos 的。
// 平时只画关键的（类 k）：同一行的不画（车道里清单顺序已说明先后；并行清单等依赖的行同样占窗口里的一格），能经别的依赖或车道顺序推出来的（传递边）不画；
// 悬停一格（触屏点一下，depHover）时它的整条上下游（depChain）上的条与线高亮（类 on，#tlbox 加 dh），链上在依赖里也是传递边的（类 t）仍不画。
// 线压在条下面（tlSvg 的 under），直角折线：从结束处往右一点竖到等它的那格靠这边的行缝，沿行缝横走，从那格开头的上沿（或下沿）进去；
// 同一格的几条依赖共用最后那根竖干、自然成束
const DEPH = {id: null, ch: null, pos: null, edges: null};      // 高亮的是哪一格、它的上下游，以及当前时间线的块/折线几何（depLines 填，depAvoid 读）
const JTAP = {id: null, t: 0};          // 触屏点任务条：第一次高亮，再点才跳到任务明细（tapTwice）
const depEdges = (d = D) => realJobsOf(d).flatMap(j => (j.deps || []).filter(([p]) => p === d.id).map(([, n]) => [n, j.id]));
const depNext = es => { const m = new Map(); for (const [a, b] of es) (m.get(a) || m.set(a, []).get(a)).push(b); return m; };
// 一格的整条上下游（只沿依赖，车道顺序不算）：它自己、祖先与子孙；没有上下游的给 null（不淡出别的）
function depChain(id, edges, dcArg = null) {
  if (!id) return null;
  const dc = dcArg || (PG_DATA_CACHE && PG_DATA_CACHE.dRef === D && PG_DATA_CACHE.evRef === EV ? PG_DATA_CACHE : null);
  const useCache = !!(dc && (!edges || edges === dc.edges) && dc.depFwd && dc.depRev);
  const fwd = useCache ? dc.depFwd : null;
  const rev = useCache ? dc.depRev : null;
  const es = useCache ? null : (edges || depEdges());
  const graphs = useCache ? [rev, fwd] : [depNext(es.map(([a, b]) => [b, a])), depNext(es)];
  const out = new Set([id]);
  for (const g of graphs) {
    const st = [id];
    while (st.length) for (const x of g.get(st.pop()) || []) if (!out.has(x)) { out.add(x); st.push(x); }
  }
  return out.size > 1 ? out : null;
}
const depOn = (ch, a, b, t) => !!ch && !t && ch.has(a) && ch.has(b);
// 去掉 a→b 这一条以后，a 沿 g 还走得到 b 吗（传递边）
function depVia(g, a, b) {
  const st = (g.get(a) || []).filter(x => x !== b), seen = new Set(st);
  while (st.length) { const x = st.pop(); if (x === b) return true; for (const y of g.get(x) || []) if (!seen.has(y)) { seen.add(y); st.push(y); } }
  return false;
}
function buildDepAdj(edges, idToIdx) {
  const adj = Array.from({length: idToIdx.size}, () => []);
  for (let i = 0; i < edges.length; i++) {
    const ia = idToIdx.get(edges[i][0]), ib = idToIdx.get(edges[i][1]);
    if (ia != null && ib != null) adj[ia].push(ib);
  }
  return adj;
}
function depViaFast(adj, seen, stamp, ia, ib) {
  const src = adj[ia];
  if (!src.length) return false;
  const st = [];
  for (let i = 0; i < src.length; i++) {
    const x = src[i];
    if (x !== ib && seen[x] !== stamp) { seen[x] = stamp; st.push(x); }
  }
  while (st.length) {
    const x = st.pop();
    if (x === ib) return true;
    const nx = adj[x];
    for (let i = 0; i < nx.length; i++) {
      const y = nx[i];
      if (seen[y] !== stamp) { seen[y] = stamp; st.push(y); }
    }
  }
  return false;
}
// 预处理每条子轨向右最近 3 个不同 barKey 的下标，使任意区间是否存在第三方 barKey 的查询降为 O(log N)
function buildTrackMidIndex(xs, P) {
  xs.sort((u, v) => u[0] - v[0]);
  const n = xs.length;
  const xArr = new Array(n), bkArr = new Array(n);
  for (let i = 0; i < n; i++) {
    xArr[i] = xs[i][0];
    bkArr[i] = P[xs[i][1]].barKey;
  }
  const d1 = new Int32Array(n), d2 = new Int32Array(n), d3 = new Int32Array(n);
  let p1 = n, p2 = n, p3 = n;
  for (let i = n - 1; i >= 0; i--) {
    const bk = bkArr[i];
    if (p1 === n || bk === bkArr[p1]) {
      p1 = i;
    } else if (p2 !== n && bk === bkArr[p2]) {
      p2 = p1;
      p1 = i;
    } else {
      p3 = p2;
      p2 = p1;
      p1 = i;
    }
    d1[i] = p1; d2[i] = p2; d3[i] = p3;
  }
  return {xs, xArr, bkArr, d1, d2, d3, n};
}
function hasMidBar(ti, x0, x1, kA, kB) {
  if (!ti) return false;
  const lo = ubNum(ti.xArr, x0 + 1e-3);
  if (lo >= ti.n || ti.xArr[lo] >= x1 - 1e-3) return false;
  const hi = lbNum(ti.xArr, x1 - 1e-3);
  const c1 = ti.d1[lo], c2 = ti.d2[lo], c3 = ti.d3[lo];
  return (c1 < hi && ti.bkArr[c1] !== kA && ti.bkArr[c1] !== kB)
    || (c2 < hi && ti.bkArr[c2] !== kA && ti.bkArr[c2] !== kB)
    || (c3 < hi && ti.bkArr[c3] !== kA && ti.bkArr[c3] !== kB);
}
// 一条依赖折线的顶点与末端方向（depRoute 画线与 depAvoid 避让共用）。mid：同一子轨、中间隔着别的格（#1624）
function depPts(A, B, mid) {
  const sameTrack = A.r === B.r && (A.track ?? 0) === (B.track ?? 0);
  if (sameTrack && !mid) return {pts: [[A.x1, A.y], [B.x0, B.y]], right: true};     // 同一子轨紧挨着：直连，箭头朝右
  const up = sameTrack || B.y < A.y, sx = A.x1 + 3;
  const rawEx = Math.min(B.x0 + 4, (B.x0 + B.x1) / 2);
  const ex = (A.cluster || B.cluster) && B.x0 < A.x1 ? rawEx : Math.max(sx, rawEx);
  // 缝隙中心：子轨之间最小净空为 TL_BAR_GAP(3px)，箭头高 3px 精准停在目标子轨/簇矩形边缘，不被条本体遮挡或穿入邻轨
  const cy = sameTrack ? A.yb + 1.5 : up ? B.yb + 1.5 : B.yt - 1.5;
  const ey = up ? B.yb : B.yt;
  return {pts: [[A.x1, A.y], [sx, A.y], [sx, cy], [ex, cy], [ex, ey]], up};
}
// 一条线怎么走：[折线, 箭头]
function depRoute(A, B, g) {
  if (g.right) return [`M${A.x1},${A.y}H${B.x0}`, `M${B.x0 - 4},${B.y - 3}L${B.x0},${B.y}L${B.x0 - 4},${B.y + 3}Z`];
  const [, [sx], , [ex, cy], [, ey]] = g.pts, k = g.up ? 3 : -3;
  return [`M${A.x1},${A.y}H${sx}V${cy}H${ex}V${ey}`, `M${ex - 2.5},${ey + k}L${ex},${ey}L${ex + 2.5},${ey + k}Z`];
}
function depLines(c, band, edges) {
  const P = c.pos || {}, key = new Set();
  DEPH.pos = P; DEPH.edges = [];
  const E = edges.filter(([a, b]) => P[a] && P[b]
    && !(P[a].cluster && P[b].cluster && P[a].barKey === P[b].barKey)
    && (P[b].rawX0 ?? P[b].x0) >= (P[a].rawX1 ?? P[a].x1) - 2
    && !key.has(a + "\n" + b) && key.add(a + "\n" + b));
  if (!E.length) return "";
  if (E.some(([a, b]) => P[a].vis && P[b].vis)) c.seen.add("dep");
  const rows = Object.create(null);
  const idToIdx = new Map();
  let nextIdx = 0;
  for (const [id, p] of Object.entries(P)) {
    const rk = `${p.r}\0${p.track ?? 0}`;
    (rows[rk] ||= []).push([p.x0, id]);
    idToIdx.set(id, nextIdx++);
  }
  const trackIdx = new Map(), lane = [];
  for (const [rk, xs] of Object.entries(rows)) {
    const ti = buildTrackMidIndex(xs, P);
    trackIdx.set(rk, ti);
    for (let i = 1; i < ti.n; i++) lane.push([xs[i - 1][1], xs[i][1]]);     // 车道顺序：同一子轨相邻的两格
  }
  const adjE = buildDepAdj(E, idToIdx);
  const adjEL = buildDepAdj([...E, ...lane], idToIdx);
  const seen = new Uint32Array(idToIdx.size);
  let stamp = 0;
  let s = "";
  for (const [a, b] of E) {
    const A = P[a], B = P[b];
    const sameTrack = A.r === B.r && (A.track ?? 0) === (B.track ?? 0);
    const rk = `${A.r}\0${A.track ?? 0}`;
    const mid = sameTrack && hasMidBar(trackIdx.get(rk), A.x0, B.x0, A.barKey, B.barKey);      // 同一子轨、中间隔着别的格：走这一子轨下沿缝隙
    const route = depPts(A, B, mid);
    // 折线从 A 中心高度出发，箭头停在 B 边缘。两端中心、行缝及箭头都在带外同侧才跳过。
    if (band && ((B.y < band[0] && route.pts.every(([, y]) => y + 4 < band[0]))
      || (B.y > band[1] && route.pts.every(([, y]) => y - 4 > band[1])))) continue;
    const ia = idToIdx.get(a), ib = idToIdx.get(b);
    const t = depViaFast(adjE, seen, ++stamp, ia, ib);
    const k = !sameTrack && !depViaFast(adjEL, seen, ++stamp, ia, ib);
    const [d, ar] = depRoute(A, B, route);
    DEPH.edges.push({a, b, t, pts: route.pts});
    s += `<g class="dl${k ? " k" : ""}${t ? " t" : ""}${depOn(DEPH.ch, a, b, t) ? " on" : ""}" data-a="${esc(a)}" data-b="${esc(b)}"><path d="${d}"/><path class="ar" d="${ar}"/></g>`;
  }
  return `<g style="pointer-events:none">${s}</g>`;     // 裁剪与平移由 tlSvg 的 un 层统一套
}
// 悬停时间线有依赖链的任务条时，返回高亮折线段与关联任务块的视口矩形供 placeTip 避让
function depAvoid(e, el) {
  const jg = el?.closest?.("#tlbox [data-j]");
  if (!jg || !DEPH.pos) return null;
  const id = jg.dataset.j, ch = DEPH.id === id ? DEPH.ch : depChain(id);
  if (!ch) return null;
  const r = document.querySelector("#tlbox svg")?.getBoundingClientRect?.();
  if (!r) return null;
  const ox = r.left + (TL.dx || 0), oy = r.top, out = [];
  for (const cid of ch) {
    const p = DEPH.pos[cid];
    if (p) out.push({x0: ox + p.x0 - 2, y0: oy + p.yt, x1: ox + p.x1 + 2, y1: oy + p.yb, w: cid === id ? 1 : 1.5});
  }
  for (const ed of DEPH.edges || []) {
    if (!depOn(ch, ed.a, ed.b, ed.t)) continue;
    for (let i = 1; i < ed.pts.length; i++) {
      const [x0, y0] = ed.pts[i - 1], [x1, y1] = ed.pts[i];
      out.push({x0: ox + Math.min(x0, x1) - 5, y0: oy + Math.min(y0, y1) - 5, x1: ox + Math.max(x0, x1) + 5, y1: oy + Math.max(y0, y1) + 5, w: 2});
    }
  }
  return out;
}
// 悬停（触屏点一下）一格：只换类名，不整张重画；离开任务条给 null
function depHover(id) {
  if (id === DEPH.id) return;
  DEPH.id = id; DEPH.ch = depChain(id);
  const box = document.getElementById("tlbox"), ch = DEPH.ch; if (!box) return;
  box.classList.toggle("dh", !!ch);
  box.querySelectorAll("[data-j]").forEach(g => g.classList.toggle("on", !!ch?.has(g.dataset.j)));
  box.querySelectorAll(".dl").forEach(g => g.classList.toggle("on", depOn(ch, g.dataset.a, g.dataset.b, g.classList.contains("t"))));
}
// 主机表头折线的采样拼接（GPU 与 CPU 共用，#208）：24 小时内取逐次采样，更早或长窗口取每小时平均，按最大间隔分段
function hostSeries(hs, hourly, valFn, c, long) {
  const first = hs.length ? hs[0].t : Infinity;
  const hr = (hourly || []).filter(p => long || p[0] + 3600 <= first).map(p => [p[0] + 1800, p[1], 5400]);
  const pts = [...hr, ...(long ? [] : hs.map(p => [p.t, valFn(p), histStep() * 3.5]))]
    .filter(p => p[0] >= c.t0 - 3600 && p[0] <= c.t1 + 3600 && p[1] != null)
    .map(p => [p[0], Math.min(100, Math.max(0, p[1])), p[2]]);
  const segs = []; let cur = [];
  pts.forEach((p, i) => { if (i && p[0] - pts[i - 1][0] > Math.max(p[2], pts[i - 1][2])) { segs.push(cur); cur = []; } cur.push(p); });
  segs.push(cur);
  return {pts, segs: segs.filter(x => x.length > 1)};
}
function tlHostHover(rect, e) {
  const info = TLH[rect.dataset.thost], g = TL.g, box = document.getElementById("tlbox");
  if (!info || !g || !box) return null;
  const br = box.getBoundingClientRect(), at = tlAt(box, Math.min(br.left + g.L + g.PW, Math.max(br.left + g.L, e.clientX)));
  // 按样本自身的有效间隔（p[2]/2：逐次采样约 1.75×interval，每小时平均 45 分钟）匹配最近点，不随视窗跨度放宽，避免填充采集中断空白区
  const near = pts => { let b = null; for (const p of pts) if (!b || Math.abs(p[0] - at) < Math.abs(b[0] - at)) b = p; return b && Math.abs(b[0] - at) <= b[2] / 2 ? b : null; };
  const gp = near(info.gpuPts), cp = near(info.cpuPts), cv = cpuView(info.host);
  const lines = [`${info.host.label}${info.host.pool_label ? t("member.page_tl_host_pool", {pool: info.host.pool_label}) : ""} · ${ts(at)}`];
  if (gp) lines.push(t("member.page_tl_host_gpu", {pct: f1(gp[1], 0), span: t(info.long ? "member.page_tl_hourly" : "member.page_recent_10m_avg")}));
  if (cp) lines.push(t("member.page_tl_host_cpu", {pct: f1(cp[1], 0), span: info.long ? t("member.page_paren", {text: t("member.page_tl_hourly")}) : ""}));
  if (!gp && !cp) lines.push(t("member.page_tl_host_none"));
  if (cv.has) lines.push(t("member.page_tl_host_cpu_now", {short: cv.short}) + (cv.thrStr ? " · " + cv.thrStr : ""));
  return lines.join("\n");
}
// 主机表头一行（上面有分隔线，这台的车道缩进挂在下面）：主机短名；整机 GPU 利用率画成浅蓝底，同轴叠加青绿色 CPU 占用折线（0–100%，#208）；
// ev 时底边一条事件色带（连不上、drain、暂停、续租截止、没在采集），竖线是换容器、续租与作废重排
const hostLong = c => c.vt1 - c.vt0 > 36 * 3600;     // 看的区间超过一天半：逐次采样换每小时平均（按看得见的窗口算，拖着平移多画的那段不改它）
// 主机表头的行名（左栏，不随平移动）
function hostLab(host, ev, y, h, c) {
  const long = hostLong(c), ub = y + (ev ? h - 15 : h - 2), cv = cpuView(host), cy = y + (ub - y) / 2, bw = host.pool_label ? POOL_BADGE_W + 4 : 0;
  const htxt = fit(host.pool ? poolHeadText(host) : hostShort(host), Math.max(24, c.L - 6 - bw));
  const bx = Math.min(c.L - 4 - POOL_BADGE_W, textW(htxt) + 4);
  if (host.eph_spec) return `<text class="lab" x="0" y="${cy + 5}" style="font-weight:600;fill:var(--muted)" ${tip(t("member.page_tl_eph_tip", {host: host.label}) + "\n"
    + host.members.map(m => `${m.label || m.id}${t("member.page_colon")}${hostState(m, NOW).detail || hostState(m, NOW).label}${m.instance_id ? t("member.page_tl_inst_id", {id: m.instance_id}) : ""}`).join("\n"))}>${esc(htxt)}</text>`;
  if (host.pool) {
    const W = sharedWhat(host.id), cl = sharedClaimers(host);
    const clLines = cl.map(x => {
      const st = [x.running ? t("member.page_tl_cl_run", {n: x.running}) : "", x.done ? t("member.page_tl_cl_done", {n: x.done}) : "", x.failed ? t("member.page_tl_cl_fail", {n: x.failed}) : ""].filter(Boolean).join(" · ") || t("member.page_tl_cl_att");
      return `  ${hostShort(x.host)}${x.tag}${t("member.page_colon")}${st}`;
    });
    const pt = tlMode() === "host"
      ? t("member.page_tl_pool_wait_tip", {host: host.label, name: W.name})
      : t("member.page_tl_pool_tip", {host: host.label, name: W.name, who: W.who})
        + "\n" + (clLines.length ? t("member.page_tl_pool_claimers", {n: clLines.length}) + "\n" + clLines.join("\n") : t("member.page_tl_pool_no_claim"))
        + "\n" + t("member.page_tl_pool_switch_tip");
    return `<text class="lab" x="0" y="${cy + 5}" style="font-weight:600" ${tip(pt)}>${esc(htxt)}</text>`;
  }
  return `<text class="lab" x="0" y="${cy + 5}" style="font-weight:600" ${tip(`${host.label}`
    + (host.pool_label ? "\n" + poolBadgeTip(host) : "")
    + (host.borrow ? "\n" + borrowText(host.borrow, NOW, (host.gpus || []).length || 1) : "")
    + "\n" + t("member.page_tl_host_gpu_tip", {hourly: long ? t("member.page_tl_hourly_sfx") : ""})
    + "\n" + t("member.page_tl_host_cpu_tip")
    + (cv.has ? "\n" + t("member.page_tl_host_cpu_now", {short: cv.short}) + (cv.thrStr ? " · " + cv.thrStr : "") : "")
    + (ev ? "\n" + t("member.page_tl_host_ev_tip") : ""))}>${esc(htxt)}</text>`
    + poolBadgeSvg(host, {x: bx, y: cy + 0.5});
}
function hostRow(host, hb, ev, y, h, c) {
  // 逐次采样只留 24 小时：更早的、或看的区间超过一天半时用每小时平均（保留 30 天）
  const H = HIST(host.id), long = hostLong(c);
  const gpuS = hostSeries(H.filter(p => p.busy), resUtilHourly(host.id), p => avg(p.busy), c, long);
  const cpuS = hostSeries(H.filter(p => p.cpu_pct != null), resCpuHourly(host.id), p => p.cpu_pct, c, long);
  const ub = y + (ev ? h - 15 : h - 2), Y = v => ub - (ub - y - 3) * v / 100;     // 利用率的底边与高度（GPU 与 CPU 同轴 0–100%；ev 时底边事件带下方留 4px 呼吸间距，#247）
  let s = "";
  for (const sg of gpuS.segs) {
    const l = sg.map((p, i) => (i ? "L" : "M") + c.X(p[0]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join("");
    if (c.vwin(sg[0][0], sg[sg.length - 1][0])) c.seen.add("util");
    s += `<path d="${l}L${c.X(sg[sg.length - 1][0])},${ub}L${c.X(sg[0][0])},${ub}Z" fill="var(--accent)" fill-opacity=".13"/><path d="${l}" fill="none" stroke="var(--accent)" stroke-width="1" stroke-opacity=".7"/>`;
  }
  for (const sg of cpuS.segs) {
    const l = sg.map((p, i) => (i ? "L" : "M") + c.X(p[0]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join("");
    if (c.vwin(sg[0][0], sg[sg.length - 1][0])) c.seen.add("cpu");
    s += `<path d="${l}" fill="none" stroke="var(--cpu)" stroke-width="1.25" stroke-opacity=".9"/>`;
  }
  if (gpuS.pts.length || cpuS.pts.length) {
    TLH[host.id] = {host, gpuPts: gpuS.pts, cpuPts: cpuS.pts, long};
    s += `<rect class="tl-h" data-thost="${esc(host.id)}" x="${c.L}" y="${y}" width="${c.PW}" height="${Math.max(4, ub - y)}" fill="transparent"/>`;
  }
  // 底边色带按起点排；标签只写到后面那条能写标签的带的起点，起点被前一个标签盖住的不写（悬停照旧），重叠的带不叠字（#103）
  const bs = ev ? hb.iv.filter(x => c.win(x.t0, x.t1)).map(x => ({x, xa: c.cl(x.t0), w: Math.max(2, c.cl(x.t1) - c.cl(x.t0))})).sort((a, b) => a.xa - b.xa) : [];
  let free = -Infinity;
  bs.forEach(({x, xa, w}, i) => {
    if (c.vwin(x.t0, x.t1)) c.seen.add(["down", "nospan", "ret", "ephoff"].includes(x.k) ? x.k : "warn");
    s += bandRect(x.k, xa, y + h - 13, w, 8, tip(x.text));
    const room = Math.min(w, (bs.slice(i + 1).find(b => b.xa > xa + 40)?.xa ?? Infinity) - xa);     // 挨得很近的后一条本来也写不下标签
    if (room <= 40 || xa < free) return;
    const lbl = fit(x.short, room - 8);
    free = xa + 4 + textW(lbl) + 4;
    s += `<text x="${xa + 4}" y="${y + h - 6}" style="font-size:9.5px;pointer-events:none;fill:${x.k === "down" ? "#fff" : "var(--fg)"}">${esc(lbl)}</text>`;
  });
  const th = ev ? h - 4 : h;
  for (const x of hb.ticks) {
    if (x.t < c.t0 || x.t > c.t1) continue;
    if (x.t >= c.vt0 && x.t <= c.vt1) c.seen.add("restart");
    s += tickLine(c.X(x.t), y, th, x.k) + `<rect x="${c.X(x.t) - 4}" y="${y}" width="8" height="${th}" fill="transparent" ${tip(x.text)}/>`;
  }
  s += expiryLine(host, y, h, c, NOW);
  return s;
}
// 同机别的项目的占用情况（工作台 occupancy：已跑的、在跑的、worker 推演的排队，含 GPU 与纯 CPU 任务，#244），重叠的分道；本项目的车道空着时看这一行就知道资源被谁占着
const ocOth = x => !!(x.other || !x.p);
// 行名：悬停列出看得见的窗口里有哪些项目（一个都没有时列全部）
function othersLab(host, vis, all, y, h, c) {
  const who = [...new Set((vis.length ? vis : all).map(x => ocOth(x) ? otherJobLabel(x) : x.p))];
  return `<text x="10" y="${y + h / 2 + 4}" style="font-size:10.5px" ${tip(t("member.page_tl_others_tip", {host: host.label, who: who.join(t("member.page_list_sep"))}))}>${esc(fit(t("member.page_tl_others"), c.L - 16))}</text>`;
}
function othersRow(host, oc, lay, y, h, c) {
  const isOth = ocOth;
  const tasks = oc.map(x => occToTimelineTask(x, {rowKey: `occ:${host.id}`, host: host.id, generatedAt: NOW, track: x.k}));
  const s = `<rect x="${c.L}" y="${y + h / 2 - .5}" width="${c.PW}" height="1" fill="var(--line)"/>`;
  return s + occBars(tasks, y, h, c, {rowKey: `occ:${host.id}`, layout: lay, color: p => (p && EV.colors?.[p]) || "var(--faint)",
    label: x => isOth(x) ? otherJobLabel(x) : x.n,
    pre: x => (isOth(x) ? "" : x.p + " ") + (x.g?.length ? "" : "[CPU] "),
    text: x => (isOth(x) ? otherJobLabel(x) : `${x.p}${x.lane ? " " + x.lane : ""} · ${x.n}`) + `\n${occState(x)} · ${occTimeText(x, NOW)}· ${x.g?.length ? t("member.page_tl_gpus", {gpus: x.g.join(",")}) : t("member.page_tl_cpu_only")}`
      + (x.after ? "\n" + t("member.page_tl_after_turn", {list: afterText(x.after, D.id)}) : "")});
}
// 一条车道：任务条、空档（标原因）、失败的尝试。gs 是车道名右边画圆点的计划项 id（图上只有一个计划项时为空）
// 并行清单（#147）的「并行 k/N」：行分了几道时写在车道名下面一行（窄屏车道名截短也看得见），只有一道时接在车道名后面
const isEphLane = l => l.type === "ephemeral" || !!l.eph_spec || isEphemeralHost(hostOf(l.away || l.host));
const isSharedWait = l => !!splitByHost(l) && !l.away && tlMode() === "host";
// 「按车道」模式下统计共享车道当前在跑任务分布的物理机（按 j.host 去重计数，降序排列，#760）
function sharedRunHosts(l) {
  if (!l.shared || l.away || isSharedWait(l)) return [];
  const by = new Map();
  for (const j of jobsOf(l.id)) {
    if (j.status !== "running" || !j.host) continue;
    by.set(j.host, (by.get(j.host) || 0) + 1);
  }
  return [...by.entries()].sort((a, b) => (b[1] - a[1]) || hostShort(hostOf(a[0])).localeCompare(hostShort(hostOf(b[0]))));
}
const parTag = l => {
  if (isSharedWait(l)) { const n = rowJobs(l, l.host).length; return n ? t("member.page_par_wait_n", {n}) : t("member.page_par_wait"); }
  if (!l.away) {
    const ph = queuePerHostValue(l.per_host), phPart = queuePerHostPart(ph);
    if (l.par > 1) {
      const sh = l.shared ? sharedRunHosts(l) : [];
      return t("member.page_par_n", {run: l.running_n || 0, par: l.par}) + (sh.length >= 2 ? t("member.page_par_hosts", {n: sh.length}) : "") + phPart;
    }
    if (ph != null) return queuePerHostText(ph);
  }
  return isEphLane(l) && l.running_n > 1 ? t("member.page_par_eph", {n: l.running_n}) : "";
};
const laneTail = (l, two) => l.shared && l.away ? ""
  : (parTag(l) && !two ? t("member.page_paren", {text: parTag(l)}) : "") + (l.away ? t("member.page_lane_away_tail") : l.returned ? t("member.page_lane_ret_tail") : "");
// 副行并发标签字号 10px（约为正文 11.5px 的 0.87 倍），按左栏可用宽逐级退让（省「· N 台」→ 紧凑数字格式 → 中间截断），保住并发与每机数字且绝不侵入右侧任务条
function parTagFit(l, px) {
  const full = parTag(l);
  const maxTextW = px * 1.15;
  if (!full || textW(full) <= maxTextW) return full;
  const ph = queuePerHostValue(l.per_host);
  if (!isSharedWait(l) && !l.away && l.par > 1 && ph != null) {
    const noHosts = t("member.page_par_n", {run: l.running_n || 0, par: l.par}) + queuePerHostPart(ph);
    if (textW(noHosts) <= maxTextW) return noHosts;
    const short = t("common.per_host_par_compact", {run: l.running_n || 0, par: l.par, n: ph});
    if (textW(short) <= maxTextW) return short;
    return fit(short, maxTextW);
  }
  return fit(full, maxTextW);
}
// 并发车道与并行清单（#147、#178、#143、#1614）：统一按真实时间区间走 tlPack 稳定分道（上限 10 道），
// par 仅用于车道标签与调度提示，不再决定是否跳过分道（即使 par=1 出现多条并发任务也诚实分道展示）。
// 4–5 道 66px，超 4 道步长 12px（条高 9px、几何间距 3px，扣 1.3px 运行描边净空 1.7px）且条上不写字；
// 仍超 10 道上限时多出来的在最后一道经 tlOverflow 合成「+N 个」聚合条。
const PAR_LAY = {base: 24, step: 14, hi: 4, softH: 66, maxH: 126, pad: 6, minStep: 12, cap: 10, barGap: TL_BAR_GAP, singleGap: 0, barGapX: TL_BAR_GAP_X, minLabelW: 56, minLabelTh: 13};
// 分道按「原车道 + 任务名」认：已关闭实例按规格归成一行时，几台实例里可能有同名任务（#674）
const parKey = j => j.lane + "\0" + j.id;
function parPack(l, js, dcArg = null) {
  const dc = dcArg || ensurePgDataCache();
  const hid = l.away || l.host || "";
  const cKey = `${l.id}\0${hid}`;
  const hit = dc.packsByLaneHost.get(cKey);
  if (hit) return hit;
  const xs = laneTasksOf(l, js, hid, dc).filter(task => {
    const r = tlTaskRange(task, NOW);
    return r.t0 != null && r.t1 != null;
  });
  const prevTracks = PG_TRACK_MEM.get(cKey) || null;
  const nextTracks = new Map();
  const total = xs.length ? tlPack(xs, {prevTracks, outTracks: nextTracks, keyOf: task => parKey(task.item)}) : 1;
  PG_TRACK_MEM.set(cKey, nextTracks);
  const k = new Map();
  xs.forEach(task => k.set(parKey(task.item), task.k));
  const res = {...tlRowLayout(total, PAR_LAY), k, tracksByKey: nextTracks};
  dc.packsByLaneHost.set(cKey, res);
  return res;
}
function laneTasksOf(l, js, hid = l.away || l.host || "", dcArg = null) {
  const dc = dcArg || ensurePgDataCache();
  const cKey = `${l.id}\0${hid}`;
  let list = dc.tasksByLaneHost.get(cKey);
  if (!list) {
    list = (js || []).map(j => jobToTimelineTask(j, {host: hid}));
    dc.tasksByLaneHost.set(cKey, list);
  }
  return list;
}
const jobSeenKey = j => j.hold ? "hold" : j.status === "failed" ? (j.killed ? "killed" : "failed") : j.status;
// 汇总在跑任务预计结束时间，用于检测排队任务 after 指向的运行任务 ETA 是否晚于推演排队起点（仅提示，不本地重排程，#1614）
function buildRunEtaIndex() {
  const idx = new Map();
  const put = (p, id, eta) => {
    if (!p || !id || !Number.isFinite(eta)) return;
    const k = p + "\0" + id, prev = idx.get(k);
    if (prev == null || eta > prev) idx.set(k, eta);
  };
  for (const j of D?.jobs || []) {
    if (j.status === "running" && Number.isFinite(j.eta_ts)) put(D.id, j.id, j.eta_ts);
  }
  for (const list of Object.values(EV?.occ || {})) {
    for (const x of list || []) {
      if (x.p && x.n && x.st === "run" && Number.isFinite(x.t1)) put(x.p, x.n, x.t1);
    }
  }
  return idx;
}
function afterStaleInfo(j, runIdx) {
  if (!j || j.status !== "queued" || !runIdx || !Number.isFinite(j.plan_start_ts) || !Array.isArray(j.after) || !j.after.length) return null;
  const late = [];
  for (const pair of j.after) {
    if (!Array.isArray(pair) || pair.length < 2) continue;
    const [p, id] = pair, eta = runIdx.get(p + "\0" + id);
    if (Number.isFinite(eta) && eta > j.plan_start_ts + 1) late.push({p, id, eta});
  }
  return late.length ? late.sort((a, b) => b.eta - a.eta) : null;
}
function afterStaleTip(stale, startTs) {
  if (!stale?.length) return "";
  return t("member.page_job_after_stale", {
    list: afterText(stale.map(x => [x.p, x.id]), D.id),
    eta: ts(stale[0].eta),
    start: ts(startTs),
  });
}
// 车道的行名（左栏）与右边距里的「⏸ 已暂停」「→ 窗口外的结束时刻」：按看得见的窗口算，不随平移动
function laneLab(l, gs, y, h, c, pk, dcArg = null) {
  let s = "";
  const js = rowJobs(l, l.away || l.host, tlMode(), dcArg);
  pk ||= parPack(l, js, dcArg);
  const runHosts = l.shared && !l.away && !isSharedWait(l) ? sharedRunHosts(l) : [];
  const laneWhy = !l.done_lane && Array.isArray(l.eta_reasons) && l.eta_reasons.length ? l.eta_reasons.map(etaReasonText).filter(Boolean).join(t("member.page_semi_sep")) : "";
  const lc = laneCounts(l);
  const phTip = queuePerHostValue(l.per_host) != null ? "\n" + t("common.per_host_tip", {n: queuePerHostValue(l.per_host)}) : "";
  const lt = l._hist ? t("member.page_tl_hist_lane_tip", {lane: laneName(l, D.hosts)})
    : l.eph_spec ? t("member.page_lane_eph_tip", {host: hostOf(l.host).label || l.host, inst: [...new Set(l.inst.values())].join(t("member.page_list_sep")), done: lc.done, total: lc.total}) + (l.failed ? t("member.page_tl_cl_fail_sfx", {n: l.failed}) : "")
    : l.shared && l.away ? (() => {
        const rn = js.filter(j => j.status === "running").length, dn = js.filter(j => j.status === "done").length, fn = js.filter(j => j.status === "failed").length;
        const W = sharedWhat(l.shared);
        return t("member.page_lane_sh_away_tip", {lane: laneName(l, D.hosts), name: W.name, host: hostOf(l.away).label || l.away, groups: laneGroups(js).map(g => GROUPS[g]?.label || g).join(t("member.page_list_sep")) || "—", rn, dn, fn: fn ? t("member.page_tl_cl_fail_sfx", {n: fn}) : "", done: lc.done, total: lc.total, all: W.all, par: l.par || 1}) + phTip;
      })()
    : isSharedWait(l) ? t("member.page_lane_sh_wait_tip", {lane: laneName(l, D.hosts), n: js.length, state: laneState(l)}) + (l.eta_ts ? "\n" + t("member.page_lane_sh_eta", {eta: etaRangeText(l.eta_ts, laneEtaHi(l))}) : "") + (laneWhy ? "\n" + t("member.page_done_reasons_note", {list: laneWhy}) : "")
    : l.away ? t("member.page_lane_away_tip", {lane: laneName(l, D.hosts), id: l.id, q: l.queue ? " · " + l.queue : "", to: hostOf(l.host).label || l.host, from: hostOf(l.away).label || l.away})
    : t("member.page_lane_tip_hdr", {lane: laneName(l, D.hosts), id: l.id, q: l.queue ? " · " + l.queue : "", groups: laneGroups(js).map(g => GROUPS[g]?.label || g).join(t("member.page_list_sep")) || "—", done: lc.done, total: lc.total, queued: js.filter(j => j.status === "queued").length}) + (l.failed ? t("member.page_tl_cl_fail_sfx", {n: l.failed}) : "") + "\n"
      + (l.shared ? t("member.page_lane_sh_desc", {name: sharedWhat(l.shared).name, who: sharedWhat(l.shared).who, all: sharedWhat(l.shared).all, par: l.par || 1, run: l.running_n || 0}) + (runHosts.length ? "\n" + t("member.page_lane_sh_dist", {list: runHosts.map(([hid, cnt]) => `${hostShort(hostOf(hid))} ${cnt}`).join(t("member.page_list_sep"))}) : "") + t("member.page_lane_sh_order") + (phTip ? phTip + "\n" : "\n")
        : l.par > 1 ? t("member.page_lane_par_desc", {par: l.par, run: l.running_n || 0}) + (phTip ? phTip + "\n" : "\n")
        : phTip ? t("common.per_host_tip", {n: queuePerHostValue(l.per_host)}) + "\n" : "")
      + laneState(l)
      + (l.eta_ts ? "\n" + t("member.page_lane_eta", {eta: etaRangeText(l.eta_ts, laneEtaHi(l))}) + (l.has_hold ? t(holdGuess(js) ? "member.page_lane_hold_guess" : "member.page_lane_hold_dep") : "") + (l.overrun ? t("member.page_lane_over_sfx") : "") : "")
      + (laneWhy ? "\n" + t("member.page_done_reasons_note", {list: laneWhy}) : "")
      + (l.joint ? "\n" + t("member.page_joint_lane_tip", {pools: jointPoolNames(l.pools, D.hosts).join(t("common.joint_pools_sep"))}) : "")
      + (l.joint_hint ? "\n" + l.joint_hint : "")
      + (l.fs_skew ? "\n" + t(l.fs_skew > 0 ? "member.page_lane_skew_fast" : "member.page_lane_skew_slow", {min: f1(Math.abs(l.fs_skew) / 60)}) : "");
  const hasRun = (l.running_n || 0) > 0 || js.some(j => j.status === "running" && !j.hold);
  const dc = l._hist ? "var(--faint)" : l.shared && l.away ? (js.some(j => j.status === "running") ? "var(--ok)" : "var(--faint)") : l.away ? "var(--ok)" : l.eph_spec || l.returned ? "var(--faint)" : l.paused || l.holding ? "var(--warn)" : hasRun ? "var(--ok)" : l.waiting ? "var(--warn)" : l.alive || l.managed && l.unfinished ? "var(--ok)" : l.unfinished && l.started !== false ? "var(--bad)" : "var(--faint)";
  // 车道名缩进挂在主机表头下面，一行；跑的计划项是标签栏右端的小圆点（各车道对齐，最多 4 个），名字见悬停。
  // 车道名放不下时圆点收成一个点加个数，车道名按 laneFit 截（留住「车道 N · 」与清单名的头尾，#108）
  const two = pk.n > 1 && !!parTag(l), ly = y + 12 + 4;
  let tail = laneTail(l, two);
  const full0 = laneLabel(l) + tail;
  const fold = gs.length > 1 && textW(full0) > c.L - 24 - 7 * Math.min(4, gs.length), ds = fold ? gs.slice(0, 1) : gs.slice(0, 4);
  const room = c.L - 24 - (fold ? 7 + 6.6 * String(gs.length).length : 7 * ds.length);
  // 单行窄屏空间放不下车道名 + 新增「(每机≤M)」时，优先保住车道名（悬停保留完整每机上限）
  if (!two && !isSharedWait(l) && !l.away && !(l.par > 1) && queuePerHostValue(l.per_host) != null && textW(full0) > room) {
    tail = l.returned ? t("member.page_lane_ret_tail") : "";
  }
  const subTag = two ? parTagFit(l, Math.max(24, c.L - 24)) : "";
  s += `<g ${tip(lt)}><circle cx="10" cy="${ly - 4}" r="3.5" fill="${dc}"/>
    <text class="lab" x="18" y="${ly}">${esc(laneFit(l, room, tail))}</text>${subTag ? `<text x="18" y="${ly + 14}" style="font-size:10px;fill:var(--muted)">${esc(subTag)}</text>` : ""}
    ${fold ? `<circle cx="${room + 25}" cy="${ly - 4}" r="2.5" fill="${gcolor(gs[0])}"/><text x="${room + 29}" y="${ly}" style="font-size:9.5px;fill:var(--muted)">${gs.length}</text>`
      : ds.map((g, k) => `<circle cx="${c.L - 8 - 7 * (ds.length - 1 - k)}" cy="${ly - 4}" r="2.5" fill="${gcolor(g)}"/>`).join("")}</g>`;
  if ((l.away && !l.shared) || c.R <= 20) return s;
  if (l.paused) return s + `<text x="${c.W - c.R + 6}" y="${y + h / 2 + 4}" style="fill:var(--warn)">${esc("⏸ " + t("member.page_paused"))}</text>`;
  let beyond = null;
  for (const j of js) { const e0 = barT1(j); if (e0 != null && e0 > c.t1 && j.status !== "done" && jobT0(j) != null) beyond = Math.max(beyond || 0, e0); }
  return beyond ? s + `<text x="${c.W - c.R + 6}" y="${y + h / 2 + 4}" style="fill:var(--fg)">→ ${ts(beyond)}</text>` : s;
}
// 依赖线消费视口层缓存的统一布局矩形坐标（#1624/#1625）：平移缩放只重算视口层，数据层（任务规范化、轨道与事件区间）保持命中
function laneMeasure(l, js, pk, y, h, c, used, visible, dcArg = null) {
  const r = c.nrow = (c.nrow || 0) + 1, pos = c.pos ||= Object.create(null);
  const hid = l.away || l.host;
  const dc = dcArg || ensurePgDataCache();
  const vpc = ensurePgVpCache(c, dc.rev);
  const rowKey = `lane:${hid}:${l.id}`;
  const vpKey = `${rowKey}|${y}|${h}|${pk.n}|${pk.over ? 1 : 0}`;
  let rowLay = vpc.rows.get(vpKey);
  if (!rowLay) {
    const tasks = laneTasksOf(l, js, hid, dc);
    rowLay = tlBuildRowLayout({
      rowKey,
      tasks,
      y, h, layout: pk, c, now: NOW,
      trackOf: task => pk.n === 1 ? 0 : (pk.k.get(parKey(task.item)) || 0),
    });
    vpc.rows.set(vpKey, rowLay);
  }
  for (const bar of rowLay.bars) {
    for (const task of bar.members) {
      const j = task.item, {t0, t1} = tlTaskRange(task, NOW);
      if (t0 == null || t1 == null) continue;
      if (j.group && t1 > c.vt0 && t0 < c.vt1) used.add(j.group);
      const rawX0 = c.X(t0), rawX1 = c.X(t1);
      pos[j.id] = {
        x0: bar.cluster ? bar.x : rawX0,
        x1: bar.cluster ? bar.x + bar.width : rawX1,
        rawX0, rawX1,
        y: bar.y + bar.height / 2,
        yt: bar.y, yb: bar.y + bar.height,
        rowYt: y, rowYb: y + h,
        r, track: bar.track,
        barKey: bar.key,
        cluster: bar.cluster,
        vis: c.vwin(t0, t1),
        bx: bar.x, bx1: bar.x + bar.width,
      };
    }
  }
  return {js, rowLay, visible};
}
function laneRow(l, hb, y, h, c, {js, rowLay}, runIdx, dcArg = null) {
  let s = "";
  const dc = dcArg || ensurePgDataCache();
  // 空档先按视口裁剪，仅对进入 [c.t0, c.t1] 的历史空档执行二分事件解释，且只消费 buildGapVisualPlan 产出的纯数据计划（#1625）
  for (const g of l._hist || l.away || l.eph_spec || isSharedWait(l) ? [] : laneGaps(l, js, hb, dc, c)) {     // 已收起历史车道、已关闭实例的归组车道、物理机共享认领行与待认领行不画车道空档
    if (!c.win(g.a, g.b)) continue;
    ensureGapExplained(l, g, hb, null, dc);
    const xa = c.cl(g.a), xb = c.cl(g.b), gw = xb - xa;
    if (c.vwin(g.a, g.b)) c.seen.add("gap");
    const plan = dc.gapPlans.get(g) || buildGapVisualPlan(g);
    const drawPill = (sx0, sx1, lab, muted = true) => {
      const sw = sx1 - sx0;
      const lbl = fit(lab, Math.min(sw - 10, 220)), tw = Math.min(sw - 6, [...lbl].reduce((a, ch) => a + (ch.charCodeAt(0) > 0x2e80 ? 10.5 : 5.8), 0) + 8);
      return `<rect x="${(sx0 + sx1) / 2 - tw / 2}" y="${y + h / 2 - 7}" width="${tw}" height="14" rx="3" fill="var(--card)" style="pointer-events:none"/>
        <text x="${(sx0 + sx1) / 2}" y="${y + h / 2 + 3.5}" text-anchor="middle" style="font-size:10.5px;pointer-events:none;fill:${muted ? "var(--muted)" : "var(--faint)"}">${esc(lbl)}</text>`;
    };
    s += `<line x1="${xa}" x2="${xb}" y1="${y + h / 2}" y2="${y + h / 2}" stroke="var(--faint)" stroke-dasharray="2 3"/>`;
    s += `<rect x="${xa}" y="${y + 4}" width="${Math.max(4, gw)}" height="${h - 8}" fill="transparent" ${tip(gapTip(g))}/>`;
    if (plan.mode === "single") {
      if (gw > 34) s += drawPill(xa, xb, plan.item ? plan.item.short : t("member.page_gap_unknown"), !!plan.item);
    } else {
      const usedEv = new Set();
      for (const seg of plan.segments) {
        if (!seg.item) continue;
        const sx0 = Math.max(xa, c.cl(seg.t0)), sx1 = Math.min(xb, c.cl(seg.t1)), sw = sx1 - sx0;
        if (sx1 <= xa || sx0 >= xb || sw <= 0) continue;
        if (seg.events.length) usedEv.add(seg.events[0]);
        const k = seg.item.k;
        const col = k === "down" ? "var(--bad)" : k === "ephoff" || k === "nospan" ? "var(--faint)" : k === "ret" ? "var(--accent)" : "var(--warn)";
        const dash = k === "deadline_soft" ? ` stroke-dasharray="3 2"` : "";
        s += `<line x1="${sx0}" x2="${sx1}" y1="${y + h / 2}" y2="${y + h / 2}" stroke="${col}" stroke-width="${k === "deadline_soft" ? 1.5 : 2}" stroke-opacity=".85"${dash} style="pointer-events:none"/>`;
        s += sw > 34 ? drawPill(sx0, sx1, seg.label, true)
          : `<rect class="gap-mk" x="${(sx0 + sx1) / 2 - 2}" y="${y + h / 2 - 3}" width="4" height="6" rx="1" fill="${col}" stroke="var(--card)" stroke-width="1" style="pointer-events:none"/>`;
        const tipLines = seg.tipItems.slice(0, GAP_TIP_MAX).map(x => x.text);
        if (seg.tipItems.length > GAP_TIP_MAX) tipLines.push(t("member.page_gap_more", {n: seg.tipItems.length - GAP_TIP_MAX}));
        const segTip = `${t("member.page_gap_head", {t0: ts(seg.t0), t1: ts(seg.t1), dur: dur(seg.t1 - seg.t0)})}\n${tipLines.join("\n")}`;
        s += `<rect x="${sx0}" y="${y + 4}" width="${Math.max(4, sw)}" height="${h - 8}" fill="transparent" ${tip(segTip)}/>`;
      }
      const widest = pickVisibleWidestGap(plan, c, xa, xb, usedEv);
      if (widest) {
        s += drawPill(widest.sx0, widest.sx1, widest.event ? widest.event.short : t("member.page_gap_unknown"), !!widest.event);
      }
    }
  }
  const drawJob = bar => {
    const task = bar.item, j = task.item;
    const {t0: a0, t1: e0} = tlTaskRange(task, NOW);
    const xa = bar.x, yy = bar.y, w = bar.width, bh = bar.height;
    const col = j.status === "failed" ? (j.killed ? "var(--warn)" : "var(--bad)") : j.status === "unknown" ? "var(--muted)" : gcolor(j.group);
    const jHostGpus = hostOf(j.host || l.host)?.gpus || [];
    const jGpuTxt = (j.gpus?.length || (j.gpu_n != null && j.gpu_n !== 1)) ? gpuIndexText(j, jHostGpus) : "";
    const jVd = vramDistInfo(j, jHostGpus);
    const stale = afterStaleInfo(j, runIdx);
    const barSt = j.status === "failed" && j.killed ? "stopped" : j.status;
    const staleAt = barSt === "running" ? occStaleAt({st: "run", stale_at: j.stale_at}) : null;
    const staleNote = staleAt != null ? occStaleNote({st: "run", stale_at: j.stale_at}) : "";
    const tt = `${j.id}\n${stOf(j)[0]} · ${ts(a0)} → ${ts(e0)}` + (j.hold && j.status !== "done" ? t("member.page_paren", {text: holdDepEta(j) ? clipWaitWhy(j.dur_src) : t("member.page_job_hold_guess")}) : "")
      + (staleNote ? `\n${staleNote}` : "")
      + (j._fromOcc && j.status !== "running" ? "\n" + t("member.page_tl_hist_occ_note") : "")
      + (jGpuTxt ? "\n" + t("member.page_job_gpu_slot", {gpus: jGpuTxt}) : "")
      + (jVd?.tip ? `\n${jVd.tip}` : "")
      + (j.deps && !j.hold ? "\n" + (j.status === "queued" && j.wait ? t("member.page_job_wait_after", {list: afterText(j.wait, D.id)}) : t("member.page_job_deps", {list: afterText(j.deps, D.id)})) : "")
      + (stale ? "\n" + afterStaleTip(stale, j.plan_start_ts) : "")
      + (j.progress ? "\n" + t("member.page_job_prog", {cur: j.progress[0], tot: j.progress[1]}) : "")
      + (j.dur_min ? "\n" + t("member.page_job_est", {dur: dur(j.dur_min * 60)}) : "") + (j.overrun_min ? t("member.page_job_ovr_sfx", {dur: dur(j.overrun_min * 60)}) : "") + (j.actual_min != null ? t("member.page_job_act_sfx", {dur: dur(j.actual_min * 60)}) : "")
      + (j.status === "running" && !j.hold && j.eta_source ? "\n" + t("member.page_job_eta_src", {src: j.eta_source}) : "")
      + ((j.exec_pool || j.host) && !l._hist ? "\n" + jobExecText(j, l) + t("member.page_paren", {text: l.shared ? t("member.page_lane_sh_by", {name: sharedWhat(l.shared).name, who: sharedWhat(l.shared).who}) : t("member.page_job_moved_to", {host: hostShort(hostOf(l.host))})}) : "")
      + (j.blocked_why ? "\n" + j.blocked_why : "")
      + (j.verify ? "\n" + t("member.page_job_verify_tip") : "")
      + (l.eph_spec ? "\n" + t("member.page_job_eph_inst", {inst: l.inst.get(j.lane) || j.lane}) : "")
      + (j.artifact_dir ? "\n" + t("member.page_job_art", {dir: j.artifact_dir}) : "")
      + (j.last_line ? "\n" + j.last_line.slice(0, 90) : "");
    if (bar.vis) { c.seen.add(jobSeenKey(j)); if (staleAt != null) c.seen.add("occ_stale"); }
    // 运行中的填色到“现在”：条从开始画到预计结束，条上的百分比也是现在线在条上的位置（runFrac）；按步数比例会因启动、加载那段没有步数、多段任务只报当前这段而对不上（Issue #33），步数进度写在悬停里
    let out = `<g class="jg${DEPH.ch?.has(j.id) ? " on" : ""}" data-j="${esc(j.id)}">` + jobBar(barSt, j.hold, xa, yy, w, bh, col, j.status === "running" ? (c.cl(NOW) - xa) / w : 0, `class="j" data-id="${esc(j.id)}" data-lane="${esc(j.lane)}" ${tip(tt)}`, false, false, task.estKind, staleAt);
    if (bar.showLabel) {     // 超 4 道压细后不写字，悬停照给完整信息（#178）
      // 占位任务的斜纹已表明暂停，只加 ⏸；挂起的是在跑的任务被 SIGSTOP，写明；失败/被终止加 ✕/⊘ 避开左侧强调边
      const lab = barName(j) + (stale ? ` · ${t("member.page_job_after_stale_tag")}` : j.status !== "running" || j.hold || j.suspended ? "" : j.overrun_min ? " · " + t("member.page_overrun") : j.eta_source === "无估时" ? " · " + t("member.page_no_est") : jPrep(j) ? ` · ${jPrep(j).label}` : ` · ${Math.round(runFrac(j) * 100)}%`);
      const padL = !j.hold && (j.status === "failed" || j.status === "unknown") ? 6 : 5;
      const pre = j.hold ? "⏸ " : j.suspended ? t("member.page_bar_suspended_pre") : j.status === "failed" ? (j.killed ? "⊘ " : "✕ ") : j.status === "unknown" ? "? " : true;
      out += `<text x="${xa + padL}" y="${yy + bh / 2 + 4}" style="pointer-events:none;fill:${j.status === "done" && !j.hold ? "#fff" : "var(--fg)"}">${esc(fit(lab, w - padL - 5, pre))}</text>`;
    }
    return out + "</g>";
  };
  for (const bar of rowLay.bars) {
    if (!bar.cluster) { s += drawJob(bar); continue; }
    for (const task of bar.members) {
      const {t0, t1} = tlTaskRange(task, NOW);
      if (t0 != null && t1 != null && c.vwin(t0, t1)) {
        c.seen.add(jobSeenKey(task.item));
        if (task.staleAt != null) c.seen.add("occ_stale");
      }
    }
    s += tlMoreBar(bar.x, bar.y, bar.width, bar.height, bar.members.map(task => {
      const j = task.item, {t0, t1} = tlTaskRange(task, NOW);
      const stale = afterStaleInfo(j, runIdx);
      const sfx = stale ? ` · ${t("member.page_job_after_stale_tag")}` : "";
      return `${j.id}${t("member.page_paren", {text: `${stOf(j)[0]} · ${ts(t0)}→${ts(t1)}${sfx}`})}`;
    }));
  }
  // 失败的尝试（后来重跑成功的也留着）：车道底部细红条＋圆标，横向相距不到 14px 的合成一个标
  const fa = l._hist ? [] : rowAtt(l, l.away || l.host, tlMode(), dc).filter(x => c.win(x.t0, x.t1)).sort((a, b) => a.t0 - b.t0), cs = [];
  for (const x of fa) {
    const xa = c.cl(x.t0);
    s += `<rect x="${xa}" y="${y + h - 4}" width="${Math.max(2.5, c.cl(x.t1) - xa)}" height="3" rx="1" fill="var(--bad)"/>`;
    const m = cs[cs.length - 1];
    if (m && xa - m.x1 < 14) { m.xs.push(x); m.x1 = Math.max(m.x1, c.cl(x.t1)); } else cs.push({x0: xa, x1: c.cl(x.t1), xs: [x]});
  }
  for (const m of cs) {
    if (m.xs.some(x => c.vwin(x.t0, x.t1))) c.seen.add("attempt");
    const n = m.xs.length, list = m.xs.slice(0, 8).map(x => `${ts(x.t0)} ${x.name}${t("member.page_paren", {text: dur(x.t1 - x.t0) + (l.shared && !l.away && x.host ? ` · ${hostShort(hostOf(x.host))}` : "")})}`).join("\n");     // 时长按起止算（collect._attempts 只给 t0、t1）；共享清单的尝试画在池那一行时写是哪台
    s += attemptMark((m.x0 + m.x1) / 2, y + h - 6, n, `style="cursor:default" ${tip(t(n > 1 ? "member.page_att_tip_n" : "member.page_att_tip", {n}) + "\n" + list + (n > 8 ? "\n" + t("member.page_att_more", {n: n - 8}) : ""))}`);
  }
  return s + expiryLine(hostOf(l.away || l.host), y, h, c, NOW);
}
