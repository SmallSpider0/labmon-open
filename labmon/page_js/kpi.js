/* ---------- 指标块与点击详情抽屉（唯一数据构造 KPI_MAP，#733） ---------- */
let KPI_MAP = {}, KPI_OPEN = null, KPI_TRIGGER = null, KPI_VP = null;
const kpiTipText = (...parts) => [...parts.filter(Boolean), t("member.page_kpi_more_tip")].join("\n");
const kpiCardModel = (id, titleHtml, valHtml, midHtml, subHtml, hoverText, valStyle = "") => ({
  id, titleHtml, valHtml, valStyle, midHtml, subHtml, tip: hoverText, open: KPI_OPEN === id,
});
const kpiCardHtml = c =>
  `<div class="kpi${c.open ? " on" : ""}" data-kpi="${c.id}" role="button" tabindex="0" aria-haspopup="dialog" aria-expanded="${c.open ? "true" : "false"}" ${tip(c.tip)}>`
  + `<div class="k"><span class="kt">${c.titleHtml}</span><span class="kh">${esc(t("member.page_kpi_detail"))}</span></div>`
  + `<div class="v"${c.valStyle ? ` style="${c.valStyle}"` : ""}>${c.valHtml}</div>${c.midHtml}${c.subHtml ? `<div class="s">${c.subHtml}</div>` : ""}</div>`;
const kpiSecHtml = (title, itemsHtml, count = null) =>
  `<div class="kpop-sec"><div class="kpop-sh">${esc(title)}${count != null ? ` <span class="badge b-mute">${count}</span>` : ""}</div><div class="kpop-list">${itemsHtml}</div></div>`;
const kpiItemHtml = ({main, val = "", valCls = "", sub = "", cmd = "", level = "", meter = ""}) =>
  `<div class="kpop-item${level ? " " + level : ""}"><div class="kpop-row"><span class="kpop-main">${main}</span>${val ? `<span class="kpop-val"${valCls ? ` style="color:var(--${valCls})"` : ""}>${val}</span>` : ""}</div>${meter}${sub ? `<div class="kpop-sub">${sub}</div>` : ""}${cmd ? `<div class="kpop-cmd">${cmd}</div>` : ""}</div>`;
function kpiOvHtml({stats = [], tags = [], viz = "", foot = ""} = {}) {
  const parts = [];
  const xs = stats.filter(Boolean);
  if (xs.length) {
    const colCls = xs.length === 1 ? " c1" : xs.length === 3 ? " c3" : xs.length >= 4 ? " c4" : "";
    parts.push(`<div class="kpop-stats${colCls}">${xs.map(s =>
      `<div class="kpop-stat${s.cls ? " " + s.cls : ""}"${s.tip ? " " + tip(s.tip) : ""}>`
      + `<div class="kl">${esc(s.label)}</div>`
      + `<div class="kv"${s.valCls ? ` style="color:var(--${s.valCls})"` : ""}>${s.val}</div>`
      + `${s.sub ? `<div class="ks">${esc(s.sub)}</div>` : ""}</div>`).join("")}</div>`);
  }
  const tsList = tags.filter(Boolean);
  if (tsList.length) {
    parts.push(`<div class="kpop-tags">${tsList.map(t =>
      `<span class="badge ${t.cls || "b-mute"}"${t.tip ? " " + tip(t.tip) : ""}>${esc(t.text)}</span>`).join("")}</div>`);
  }
  if (viz) parts.push(`<div class="kpop-viz">${viz}</div>`);
  if (foot) parts.push(`<div class="kpop-foot">${esc(foot)}</div>`);
  return parts.length ? `<div class="kpop-ov">${parts.join("")}</div>` : "";
}

const laneEtaHi = l => (!l || l.paused || l.prep || !l.unfinished) ? null : l.eta_hi;

const kpiCntVal = n => { const s = t("member.page_cnt_items", {n}), p = String(n); return s.startsWith(p + " ") ? `${esc(p)}<small>${esc(s.slice(p.length))}</small>` : esc(s); };
function kpiUsageCard(map) {
  if (!D.totals || typeof D.totals !== "object") return "";
  const u = projTotalsSummary(D.totals);
  const {gh, ch, jobs, byGpu, gpuDay, cpuDay} = u;
  const valHtml = u.mainUnit ? `${esc(u.mainVal)}<small> ${u.mainUnit}</small>` : "—";
  const gpuSum = byGpu.reduce((a, x) => a + x.gpu_h, 0) || gh;
  const barTip = byGpu.map(x => t("member.page_usage_gpu_h", {gpu: x.gpu, h: fmtUsageHrs(x.gpu_h)})).join(" · ");
  const multiBar = byGpu.length > 1 && gh > 0
    ? segBar(byGpu.map((x, i) => ({w: Math.max(0, x.gpu_h / gpuSum * 100), bg: CC[i % CC.length]})), {cls: "meter", tip: barTip})
    : "";
  let subHtml;
  if (gh > 0) {
    const cpuPart = u.hasCpu ? t("member.page_usage_cpu_h", {h: fmtUsageHrs(ch)}) : t("member.page_usage_cpu_na");
    const baseSub = t("member.page_usage_sub_jobs", {cpu: cpuPart, n: jobs});
    subHtml = byGpu.length === 1 ? `${esc(baseSub)}<br>${esc(byGpu[0].gpu)}` : esc(baseSub);
  } else if (ch > 0) {
    subHtml = esc(u.hasGpu ? t("member.page_usage_n_jobs", {n: jobs}) : t("member.page_usage_no_gpu", {n: jobs}));
  } else {
    subHtml = esc(jobs > 0 ? t("member.page_usage_no_dur", {n: jobs}) : t("member.page_usage_empty"));
  }
  const foot = gpuDay && cpuDay
    ? (gpuDay === cpuDay ? t("member.page_usage_since_both", {day: gpuDay}) : t("member.page_usage_since_diff", {gday: gpuDay, cday: cpuDay}))
    : gpuDay ? t("member.page_usage_since_gpu", {day: gpuDay}) : cpuDay ? t("member.page_usage_since_cpu", {day: cpuDay}) : "";
  const ovHtml = kpiOvHtml({
    stats: [
      {label: t("member.page_usage_gpu_lbl"), val: `${esc(fmtUsageHrs(gh))}<small> ${esc(t("member.page_unit_gh"))}</small>`},
      {label: t("member.page_usage_cpu_lbl"), val: u.hasCpu ? `${esc(fmtUsageHrs(ch))}<small> ${esc(t("member.page_unit_ch"))}</small>` : `<span class="mut">${esc(t("member.page_usage_pending"))}</span>`},
      {label: t("member.page_usage_jobs_lbl"), val: kpiCntVal(jobs)},
    ],
    viz: multiBar,
    foot,
  });
  const detailHtml = byGpu.length
    ? kpiSecHtml(t("member.page_usage_by_gpu"), byGpu.map((x, i) => {
      const pct = gpuSum > 0 ? x.gpu_h / gpuSum * 100 : 0;
      const col = byGpu.length > 1 ? CC[i % CC.length] : "var(--accent)";
      const dotHtml = byGpu.length > 1 ? `<span class="cdot" style="background:${col};margin-right:5px"></span>` : "";
      return kpiItemHtml({
        main: `${dotHtml}${esc(x.gpu)}`,
        val: esc(t("member.page_val_gh", {h: fmtUsageHrs(x.gpu_h)})),
        meter: segBar([{w: Math.min(100, pct), bg: col}], {cls: "meter"}),
        sub: esc(t("member.page_share_pct", {pct: f1(pct, 0)})),
      });
    }).join(""), byGpu.length)
    : (!u.has ? `<div class="kpop-note" style="margin:0">${esc(t("member.page_usage_empty"))}</div>` : "");
  map.usage = {
    id: "usage",
    title: t("member.page_usage_title"),
    help: usageAccountingText() + t("member.page_usage_help_sfx"),
    body: ovHtml + detailHtml,
  };
  return kpiCardModel("usage", esc(t("member.page_usage_title")), valHtml, multiBar, subHtml, kpiTipText(projTotalsTip(D.totals)));
}

function kpiDoneCard(map) {
  const next = (D.markers || []).filter(m => m.ts > NOW).sort((a, b) => a.ts - b.ts)[0];
  const end = D.all_done_ts;
  const prepping = D.lanes.some(l => l.prep && l.unfinished && !l.paused);   // 临时主机还在准备（#576）：完成时刻未知
  const busy = D.lanes.filter(l => l.unfinished && l.eta_ts).sort((a, b) => b.eta_ts - a.eta_ts);
  const noEta = D.lanes.filter(l => l.unfinished && !l.paused && !l.prep && !l.eta_ts);
  const paused = D.lanes.filter(l => l.paused), holding = D.lanes.some(l => l.has_hold && l.unfinished);
  const pausedUnfin = paused.filter(l => l.unfinished);
  const noEtaJobs = sum(noEta.map(l => l.unfinished || 0));
  const unfinishedJobs = sum(D.lanes.map(l => l.unfinished || 0));
  const noEtaHzDays = noEta.map(l => horizonStuckDays(l.stuck, l.dep));
  const hzNums = noEtaHzDays.filter(d => d !== null);
  const allHorizon = noEta.length > 0 && hzNums.length === noEta.length;
  const hzDays = allHorizon ? Math.min(...hzNums) : 7;
  const showNoEtaState = !end && !prepping && !D.no_work_since;
  const allPausedUnfin = showNoEtaState && !noEta.length && pausedUnfin.length > 0;
  const stateInfo = showNoEtaState
    ? (noEta.length
      ? (allHorizon
        ? {val: t("member.page_done_horizon_val", {days: hzDays}), sub: t("member.page_done_horizon_sub", {n: noEtaJobs, days: hzDays}), popSub: t("member.page_done_horizon_pop_sub", {n: noEtaJobs, days: hzDays}), note: t("member.page_done_horizon_note", {n: noEtaJobs, days: hzDays})}
        : {val: t("member.page_done_no_eta_lbl"), sub: t("member.page_done_no_eta_sub", {n: noEtaJobs}), popSub: t("member.page_done_no_eta_pop_sub", {n: noEtaJobs}), note: t("member.page_done_no_eta_note", {n: noEtaJobs})})
      : pausedUnfin.length
        ? {val: t("member.page_done_all_paused_val"), sub: t("member.page_done_all_paused_sub", {n: unfinishedJobs, lanes: pausedUnfin.length}), popSub: t("member.page_done_all_paused_note", {n: unfinishedJobs}), note: t("member.page_done_all_paused_note", {n: unfinishedJobs})}
        : null)
    : null;
  const endHi = prepping || !end ? null
    : (etaHiValid(end, D.eta_hi) ?? busy.reduce((mx, l) => { const h = etaHiValid(end, laneEtaHi(l)); return h != null && (mx == null || h > mx) ? h : mx; }, null));
  const endParts = end ? etaRangeParts(end, endHi) : {base: "—", hi: ""};
  const endDur = end ? etaDurRangeText(end, endHi, NOW) : "";
  const endBase = end ? endParts.base
    : prepping ? "—"
    : stateInfo ? (noEta.length ? t(allHorizon ? "member.page_done_horizon_val" : "member.page_done_no_eta_val", allHorizon ? {days: hzDays} : undefined) : t("member.page_done_all_paused_val"))
    : "—";
  let meter = "", sub = end ? esc(endDur) : prepping ? esc(t("member.page_done_prep")) : stateInfo ? esc(stateInfo.sub) : D.no_work_since ? `<span ${tip(noWorkTip(D.no_work_since))}>${esc(noWorkLabel())}</span>` : esc(t("member.page_done_none"));
  let mileNote = "", mileViz = "";
  if (next && end) {
    const f = (end - NOW) / (next.ts - NOW), late = f > 1;
    meter = segBar([{w: Math.min(100, f * 100), bg: late ? "var(--bad)" : "var(--accent)"}], {cls: "meter", tip: t("member.page_done_mile_tip", {eta: etaRangeText(end, endHi), label: next.label, at: ts(next.ts)})});
    sub = late ? `<span style="color:var(--bad)">${esc(t("member.page_done_late", {label: next.label, dur: dur(end - next.ts)}))}</span>` : esc(t("member.page_done_left", {label: next.label, dur: dur(next.ts - end)}));
    if (endParts.hi) sub += ` · ${esc(t("member.page_done_cons", {hi: endParts.hi}))}`;
    mileNote = (late ? t("member.page_done_mile_late", {label: next.label, at: ts(next.ts), dur: dur(end - next.ts)}) : t("member.page_done_mile_left", {label: next.label, at: ts(next.ts), dur: dur(next.ts - end)})) + (endParts.hi ? t("member.page_done_mile_hi", {at: ts(endHi)}) : "");
    mileViz = `<div class="kpop-viz-hd"><span>${esc(t("member.page_done_mile_hd", {label: next.label, at: ts(next.ts)}))}</span><span style="color:${late ? "var(--bad)" : "var(--muted)"};font-weight:${late ? 600 : 400}">${esc(late ? t("member.page_done_mile_late_s", {dur: dur(end - next.ts)}) : t("member.page_done_mile_left_s", {dur: dur(next.ts - end)}))}</span></div>`
      + segBar([{w: Math.min(100, Math.max(0, f * 100)), bg: late ? "var(--bad)" : "var(--accent)"}], {cls: "meter", tip: mileNote});
  }
  const over = busy.filter(l => l.overrun);
  if (over.length) sub += ` · <span style="color:var(--warn)">${esc(t("member.page_done_over"))}</span>`;
  if (end && noEta.length) {
    sub += allHorizon
      ? ` · ${esc(t("member.page_done_no_eta_more_hz", {n: noEta.length, days: hzDays}))}`
      : ` · <span style="color:var(--warn)">${esc(t("member.page_done_no_eta_more", {n: noEta.length}))}</span>`;
  }
  if (paused.length && !allPausedUnfin) sub += ` · <span style="color:var(--warn)">${esc(t("member.page_done_paused_sub", {n: paused.length}))}</span>`;
  else if (holding) sub += ` · ${esc(t("member.page_done_has_hold"))}`;
  const holdNote = holding ? t("member.page_done_hold_note", {how: t(holdGuess(D.jobs) ? "member.page_done_hold_guess" : "member.page_done_hold_dep")}) : "";
  const rawProjReasons = prepping || (!end && !busy.length) ? []
    : (Array.isArray(D.eta_reasons) && D.eta_reasons.length ? D.eta_reasons
      : (Array.isArray(busy[0]?.eta_reasons) ? busy[0].eta_reasons : []));
  const projReasons = rawProjReasons.map(r => ({r, text: etaReasonText(r)})).filter(x => x.text);
  const doneNotes = [
    end ? t("member.page_done_note_eta", {eta: etaRangeText(end, endHi)}) + (endDur ? t("member.page_paren", {text: endDur}) : "") : prepping ? t("member.page_done_prep") : stateInfo ? stateInfo.note : D.no_work_since ? noWorkTip(D.no_work_since) : t("member.page_done_note_none"),
    endParts.hi ? t("member.page_done_hi_note") : "",
    mileNote,
    busy.length ? t("member.page_done_busy_n", {n: busy.length}) + (busy.length > 1 ? t("member.page_done_busy_last", {lane: laneName(busy[0], D.hosts), eta: etaRangeText(busy[0].eta_ts, prepping ? null : laneEtaHi(busy[0]))}) : "") : "",
    end && noEta.length ? t(allHorizon ? "member.page_done_no_eta_more_hz_note" : "member.page_done_no_eta_more_note", {n: noEta.length, jobs: noEtaJobs, days: hzDays}) : "",
    projReasons.length ? t("member.page_done_reasons_note", {list: projReasons.map(x => x.text).join(t("member.page_semi_sep"))}) : "",
    paused.length && !allPausedUnfin ? t("member.page_done_paused_note", {n: paused.length}) : "",
    holdNote,
  ].filter(Boolean);
  const doneSections = [];
  if (projReasons.length) {
    doneSections.push(kpiSecHtml(t("member.page_done_reasons_h"), projReasons.map(({r, text}) => kpiItemHtml({
      main: esc(etaReasonShort(r) || t("member.page_done_reason_fb")),
      sub: esc(text),
      level: r.k === "ext_busy" || r.k === "host_cut" || r.k === "unknown_run" ? "warn" : "",
    })).join(""), projReasons.length));
  }
  if (busy.length) {
    doneSections.push(kpiSecHtml(t("member.page_done_lanes_h"), busy.map(l => {
      const lHi = prepping ? null : laneEtaHi(l);
      const topWhy = Array.isArray(l.eta_reasons) ? (l.eta_reasons.map(etaReasonShort).find(Boolean) || "") : "";
      const tags = [
        l.started === false ? t("member.page_done_unstarted") : "",
        l.has_hold ? t("member.page_done_has_hold") : "",
        l.overrun ? t("member.page_done_lane_over") : "",
        topWhy,
      ].filter(Boolean);
      return kpiItemHtml({
        main: esc(laneName(l, D.hosts)),
        val: esc(etaRangeText(l.eta_ts, lHi)),
        valCls: l.overrun ? "warn" : "",
        sub: esc([etaDurRangeText(l.eta_ts, lHi, NOW), ...tags].filter(Boolean).join(" · ")),
        level: l.overrun ? "warn" : "",
      });
    }).join(""), busy.length));
  }
  if (noEta.length) {
    doneSections.push(kpiSecHtml(t(allHorizon ? "member.page_done_no_eta_hz_h" : "member.page_done_no_eta_h", {days: hzDays}), noEta.map((l, i) => {
      const isHz = noEtaHzDays[i] !== null;
      const lvl = isHz ? "" : "warn";
      return kpiItemHtml({
        main: esc(laneName(l, D.hosts)),
        val: esc(t("member.page_done_unfin_cnt", {n: l.unfinished})),
        valCls: lvl,
        sub: esc(l.stuck || l.waiting || laneState(l)),
        level: lvl,
      });
    }).join(""), noEta.length));
  }
  if (paused.length) {
    doneSections.push(kpiSecHtml(t("member.page_done_paused_h"), paused.map(l => kpiItemHtml({
      main: esc(laneName(l, D.hosts)),
      val: esc(t("member.page_paused")),
      valCls: "warn",
      sub: esc(laneState(l)),
      level: "warn",
    })).join(""), paused.length));
  }
  const doneStats = end
    ? [
      {label: t("member.page_done_eta_lbl"), val: endParts.hi ? `${esc(endParts.base)}<small> ~ ${esc(endParts.hi)}</small>` : esc(endParts.base)},
      {label: t("member.page_done_rem_lbl"), val: esc(endDur || "—"), sub: busy.length ? t("member.page_done_busy_sub", {n: busy.length}) : ""},
    ]
    : [
      {label: t("member.page_done_cur_lbl"), val: esc(prepping ? t("member.page_done_cur_prep") : stateInfo ? stateInfo.val : D.no_work_since ? noWorkLabel() : t("member.page_done_title")),
        sub: prepping ? t("member.page_done_prep") : stateInfo ? stateInfo.popSub : D.no_work_since ? t("member.page_done_nowork_sub", {at: ts(D.no_work_since)}) : t("member.page_done_none")},
      paused.length ? {label: t("member.page_done_paused_stat"), val: esc(t("member.page_cnt_lanes", {n: paused.length})), cls: "warn", valCls: "warn"} : null,
    ];
  const doneTags = [
    over.length ? {text: t("member.page_done_over_tag", {n: over.length}), cls: "b-warn"} : null,
    noEta.length ? {text: t(allHorizon ? "member.page_done_no_eta_hz_tag" : "member.page_done_no_eta_tag", {n: noEta.length, days: hzDays}), cls: allHorizon ? "b-mute" : "b-warn"} : null,
    paused.length ? {text: t("member.page_done_paused_tag", {n: paused.length}), cls: "b-warn"} : null,
    holding ? {text: t("member.page_done_has_hold"), cls: "b-mute", tip: holdNote} : null,
    endParts.hi ? {text: t("member.page_done_cons", {hi: endParts.hi}), cls: "b-info"} : null,
  ];
  const doneHelp = [
    endParts.hi ? t("member.page_done_hi_help") : "",
    holdNote,
  ].filter(Boolean).join("\n");
  const title = t("member.page_done_title") + (busy.length > 1 ? t("member.page_done_title_last", {lane: laneName(busy[0], D.hosts)}) : "");
  map.done = {
    id: "done",
    title,
    help: doneHelp,
    body: kpiOvHtml({stats: doneStats, tags: doneTags, viz: mileViz}) + doneSections.join(""),
  };
  const endValHtml = end && endParts.hi ? `<span class="kpi-eta"><span>${esc(endParts.base)}</span><span class="kpi-hi"> ~ ${esc(endParts.hi)}</span></span>` : esc(endBase);
  return kpiCardModel("done", esc(title), endValHtml, meter, sub, kpiTipText(doneNotes.join("\n")));
}

function kpiGpuCard(map, gl, {multi, gpuSum, gname, dot, runN, since}) {
  const series = gl.map((g, k) => ({name: gl.length > 1 ? gname(g) : "", color: CC[k % CC.length],
    pts: HIST(g.host.id).filter(r => r.busy && r.busy[g._gi] != null).map(r => [r.t, r.busy[g._gi]])}));
  const avgBusy = utilAvg(gl.map(g => gpuBusy(g.host, g.index)), gl.map(g => g.util));
  const ut = g => utilText(gpuBusy(g.host, g.index), g.util), U = utilText(avgBusy);
  const mine = utilMine(D.gpu_mine);
  const whole = t("member.page_whole_host", {n: runN});
  const notMine = !runN && (avg(gl.map(g => gpuBusy(g.host, g.index)?.now ?? g.util)) || 0) > 5;
  const gRows = gl.map((g, k) => ({g, k, t: ut(g)}));
  const gRanked = [...gRows].sort((a, b) => (b.t.v ?? -1) - (a.t.v ?? -1));
  let gSub;
  if (gpuSum) {
    const ranked = gRanked.filter(x => x.t.v != null);
    const hi = ranked[0], lo = ranked[ranked.length - 1];
    const ext = hi && lo ? (hi.g === lo.g || Math.round(hi.t.v) === Math.round(lo.t.v)
      ? esc(t("member.page_gpu_all", {val: hi.t.big})) : esc(t("member.page_gpu_hl", {hiName: gname(hi.g), hi: hi.t.big, loName: gname(lo.g), lo: lo.t.big}))) : "";
    gSub = notMine
      ? [`<span style="color:var(--warn)">${esc(t("member.page_gpu_not_mine"))}</span>`, mine ? esc(mine.sub) : ext].filter(Boolean)
      : [ext, mine ? esc(mine.sub) : ""].filter(Boolean);
  } else {
    gSub = [gl.length > 1 ? gRows.map(({g, k, t: utv}) => dot(k, `${esc(gname(g))} ${utv.big}`)).join(" · ") : esc(U.sub), mine ? esc(mine.sub) : "",
      notMine ? esc(t("member.page_gpu_not_mine")) : ""].filter(Boolean);
  }
  const drawChart = H => gpuSum
    ? summaryChart(series, {t0: since, t1: NOW, ymax: 100, H, color: "var(--accent)", fmt: v => f1(v, 0) + "%"})
    : chart({series, t0: since, t1: NOW, ymax: 100, H, area: gl.length === 1, fmt: v => f1(v, 0) + "%"});
  const gChart = drawChart(22), gPopChart = drawChart(56);
  const gpuStats = avgBusy && !avgBusy.probe
    ? [
      {label: t("member.page_now"), val: esc(pctText(avgBusy.now))},
      {label: avgBusy.m10 != null && avgBusy.cov > 0 && avgBusy.cov < 570 ? t("member.page_recent_dur", {dur: dur(avgBusy.cov)}) : t("member.page_recent_10m"), val: esc(pctText(avgBusy.m10))},
      {label: avgBusy.h1 != null && avgBusy.cov >= 570 && avgBusy.cov < 3300 ? t("member.page_recent_dur", {dur: dur(avgBusy.cov)}) : t("member.page_recent_1h"), val: esc(pctText(avgBusy.cov >= 570 || avgBusy.m10 == null ? avgBusy.h1 : null))},
      {label: avgBusy.d1 != null && avgBusy.d1cov > 0 && avgBusy.d1cov < 82800 ? t("member.page_recent_dur", {dur: dur(avgBusy.d1cov)}) : t("member.page_recent_24h"), val: esc(pctText(avgBusy.d1))},
    ]
    : [
      {label: t("member.page_now"), val: esc(pctText(avgBusy?.now)), sub: avgBusy?.probe ? t("member.page_live_sample") : ""},
      {label: t("member.page_online_gpus"), val: `${gl.length}<small> ${esc(t("member.page_unit_gpu_sfx"))}</small>`},
    ];
  const gpuTags = [
    {text: t("member.page_proj_running_n", {n: runN}), cls: runN > 0 ? "b-ok" : "b-mute"},
    avgBusy?.ka != null ? {text: t("member.page_gpu_ka_all", {pct: pctText(avgBusy.ka)}), cls: "b-mute"}
      : avgBusy?.nka ? {text: t("member.page_gpu_ka_n", {n: avgBusy.nka}), cls: "b-mute"} : null,
    notMine ? {text: t("member.page_gpu_not_mine_tag"), cls: "b-warn", tip: t("member.page_gpu_not_mine")} : null,
    mine ? {text: mine.sub, cls: "b-info", tip: mine.tip} : null,
    avgBusy?.nprobe ? {text: t("member.page_gpu_no_worker", {n: avgBusy.nprobe}), cls: "b-mute"} : null,
  ];
  const gpuHelp = [
    t("member.page_gpu_help"),
    avgBusy?.how || utilHow(),
    avgBusy?.nprobe ? t("member.page_gpu_help_probe", {n: avgBusy.nprobe}) : "",
  ].filter(Boolean).join("\n");
  const gpuNotes = [whole, U.tip, mine ? mine.tip : "", notMine ? t("member.page_gpu_not_mine") : ""].filter(Boolean);
  map.gpu = {
    id: "gpu",
    title: t("member.page_gpu_title", {n: gl.length}),
    help: gpuHelp,
    body: kpiOvHtml({
      stats: gpuStats,
      tags: gpuTags,
      viz: `<div class="kpop-viz-hd"><span>${esc(t("member.page_gpu_6h"))}</span><span>${esc(t(gpuSum ? "member.page_viz_env" : gl.length > 1 ? "member.page_viz_per_gpu" : "member.page_viz_one_gpu"))}</span></div>${gPopChart}`,
    }) + kpiSecHtml(t("member.page_gpu_sec"), gRanked.map(({g, t: utv}) => kpiItemHtml({
      main: `${esc(g.host.label)} · GPU${g.index} <span class="mut sm">${esc(g.name || "")}</span>`,
      val: `${esc(utv.big)} <span class="mut sm">(${esc(utv.span)})</span>`,
      sub: [utv.sub ? esc(utv.sub) : "", esc(t("member.page_gpu_temp", {v: f1(g.temp, 0)})), esc(t("member.page_gpu_pwr", {v: f1(g.power, 0), lim: f1(g.power_limit, 0)}))].filter(Boolean).join(" · "),
    })).join(""), gRanked.length),
  };
  return kpiCardModel("gpu", esc(t("member.page_gpu_title", {n: gl.length})),
    `${U.big.replace("%", "")}<small>%${U.span && U.span !== t("common.util_now") ? " " + esc(U.span) : ""}${gl.length > 1 ? " " + esc(t("member.page_avg")) : ""}</small>`,
    gChart, gSub.join("<br>"), kpiTipText(gpuNotes.join("\n")));
}

function kpiMemCard(map, gl, {multi, gpuSum, gname, dot, runN}) {
  const used = sum(gl.map(g => g.mem_used)) / 1024, tot = sum(gl.map(g => g.mem_total)) / 1024;     // 显存探针给的是 MiB
  const procs = D.hosts.flatMap(h => (h.gpu_procs || []).map(p => ({...p, host: h})));
  let memFull = 0, memUse = 0, memIdle = 0;
  for (const g of gl) {
    const f = g.mem_total ? g.mem_used / g.mem_total : 0;
    if (f > 0.9) memFull++; else if (f > 0.1) memUse++; else memIdle++;
  }
  const memSum = gl.length > 4;
  const fullUsed = sum(gl.filter(g => g.mem_total && g.mem_used / g.mem_total > 0.9).map(g => g.mem_used)) / 1024;
  const normUsed = Math.max(0, used - fullUsed);
  const totBar = segBar(tot > 0 ? [{w: fullUsed / tot * 100, bg: "var(--bad)"}, {w: normUsed / tot * 100, bg: "var(--accent)"}] : [], {
    cls: "meter", tip: t("member.page_mem_bar_tip", {used: f1(used), tot: f1(tot, 0), free: f1(Math.max(0, tot - used))}),
  });
  const memBar = memSum ? totBar
    : `<div class="segs">${gl.map((g, k) => {
      const f = g.mem_used / g.mem_total, c = f > 0.9 ? "var(--bad)" : CC[k % CC.length];
      return `<span class="sg" style="flex:${g.mem_total}"><i style="width:${f * 100}%;background:${c}"></i></span>`;
    }).join("")}</div>`;
  let memSub;
  if (gpuSum) {
    const byFree = [...gl].sort((a, b) => (a.mem_total - a.mem_used) - (b.mem_total - b.mem_used));
    const tight = byFree[0], loose = byFree[byFree.length - 1];
    const ext = t("member.page_mem_ext", {tName: gname(tight), tFree: f1((tight.mem_total - tight.mem_used) / 1024, 0), lName: gname(loose), lFree: f1((loose.mem_total - loose.mem_used) / 1024, 0)});
    memSub = memSum
      ? `${memFull ? `<span style="color:var(--bad);font-weight:600">${esc(t("member.page_mem_full_n", {n: memFull}))}</span>` : esc(t("member.page_mem_full_n", {n: 0}))} · ${esc(t("member.page_mem_use_n", {n: memUse}))} · ${esc(t("member.page_mem_idle_n", {n: memIdle}))}<br>${esc(ext)}`
      : `${memFull ? `<span style="color:var(--bad);font-weight:600">${esc(t("member.page_mem_hi_n", {n: memFull}))}</span> · ` : ""}${esc(ext)}`;
  } else {
    memSub = gl.length > 1 ? gl.map((g, k) => dot(k, esc(t("member.page_mem_dot_free", {name: gname(g), free: f1((g.mem_total - g.mem_used) / 1024, 0)})))).join(" · ")
      : esc(t("member.page_mem_one_sub", {n: procs.length, free: f1(tot - used, 0)}));
  }
  const mCards = [...gl].sort((a, b) => (b.mem_total ? b.mem_used / b.mem_total : 0) - (a.mem_total ? a.mem_used / a.mem_total : 0));
  const mProcs = [...procs].sort((a, b) => (b.mem || 0) - (a.mem || 0));
  const whole = t("member.page_whole_host", {n: runN});
  const memNotes = [whole, t("member.page_mem_bar_tip", {used: f1(used), tot: f1(tot, 0), free: f1(tot - used)}),
    memSum ? t("member.page_mem_sum_note", {full: memFull, use: memUse, idle: memIdle}) : "", t("member.page_mem_cnt_note", {gpus: gl.length, procs: mProcs.length})].filter(Boolean);
  const memTitle = t(memSum ? "member.page_mem_title_n" : gl.length > 1 ? "member.page_mem_title_multi" : "member.page_mem_title_one", {n: gl.length});
  map.mem = {
    id: "mem",
    title: memTitle,
    help: t("member.page_mem_help"),
    body: kpiOvHtml({
      stats: [
        {label: t("member.page_mem_used_lbl"), val: `${f1(used)}<small> / ${f1(tot, 0)} GiB</small>`, sub: tot > 0 ? t("member.page_share_pct", {pct: f1(used / tot * 100, 0)}) : ""},
        {label: t("member.page_mem_free_lbl"), val: `${f1(Math.max(0, tot - used))}<small> GiB</small>`},
        {label: t("member.page_mem_procs_lbl"), val: kpiCntVal(mProcs.length)},
      ],
      tags: [
        {text: t("member.page_mem_full_n", {n: memFull}), cls: memFull > 0 ? "b-bad" : "b-mute", tip: t("member.page_mem_full_tip")},
        {text: t("member.page_mem_use_n", {n: memUse}), cls: memUse > 0 ? "b-info" : "b-mute", tip: t("member.page_mem_use_tip")},
        {text: t("member.page_mem_idle_n", {n: memIdle}), cls: memIdle > 0 ? "b-ok" : "b-mute", tip: t("member.page_mem_idle_tip")},
        {text: t("member.page_proj_running_n", {n: runN}), cls: runN > 0 ? "b-ok" : "b-mute"},
      ],
      viz: totBar,
    }) + kpiSecHtml(t("member.page_mem_sec"), mCards.map(g => {
      const frac = g.mem_total ? g.mem_used / g.mem_total : 0, hi = frac > 0.9;
      const uInfo = gpuUnacctInfo(null, g);
      const barSeg = (uInfo.isUnsplit || uInfo.isUnavailable) && !hi
        ? [{w: Math.min(100, frac * 100), bg: uInfo.segBg, cls: uInfo.segCls}]
        : [{w: Math.min(100, frac * 100), bg: hi ? "var(--bad)" : (uInfo.isExternal && uInfo.paused ? "var(--warn)" : "var(--accent)")}];
      const uSub = uInfo.short ? ` · ${uInfo.short}` : "";
      return kpiItemHtml({
        main: `${esc(g.host.label)} · GPU${g.index}`,
        val: `${f1(g.mem_used / 1024)} / ${f1(g.mem_total / 1024, 0)} GiB`,
        valCls: hi ? "bad" : "",
        meter: segBar(barSeg, {cls: "meter"}),
        sub: esc(t("member.page_mem_card_sub", {free: f1((g.mem_total - g.mem_used) / 1024), pct: f1(frac * 100, 0)}) + (hi ? t("member.page_mem_full_sfx") : "") + uSub),
        level: hi ? "bad" : "",
      });
    }).join(""), mCards.length)
      + kpiSecHtml(t("member.page_mem_procs_lbl"), mProcs.length ? mProcs.map(p => kpiItemHtml({
        main: `${multi ? esc(hostShort(p.host)) + " · " : ""}${esc(gpuProcName(p))}`,
        val: `${f1((p.mem || 0) / 1024)} GiB`,
        cmd: esc(p.cmd || "—"),
      })).join("") : `<div class="kpop-note" style="margin:0">${esc(t("member.page_no_gpu_proc"))}</div>`, mProcs.length),
  };
  return kpiCardModel("mem", esc(memTitle),
    `${f1(used, 0)}<small> / ${f1(tot, 0)} GiB</small>`, memBar, memSub, kpiTipText(memNotes.join("\n")));
}

function kpiCpuCard(map, hostColorIdx, since) {
  const cl = D.hosts.filter(h => h.ok && !h.pool && !h.returned).map(h => ({h, c: cpuView(h)})).filter(x => x.c.has);
  if (!cl.length) return "";
  const cpuSum = cl.length >= 4;
  const cpuColor = (h, k) => cl.length === 1 ? "var(--cpu)" : CC[(hostColorIdx.get(h.id) ?? k) % CC.length];
  const dot = (h, k, txt) => `<span class="nw"><span class="cdot" style="background:${cpuColor(h, k)}"></span> ${txt}</span>`;
  const series = cl.map(({h, c}, k) => ({
    name: cl.length > 1 ? hostShort(h) : "",
    color: cpuColor(h, k),
    prio: c.alert ? 3 : c.throttled ? 2 : c.high ? 1 : 0,
    pts: HIST(h.id).filter(r => r.cpu_pct != null).map(r => [r.t, Math.min(100, Math.max(0, r.cpu_pct))]),
  }));
  const pcts = cl.map(x => x.c.pct).filter(v => v != null);
  const avgPct = pcts.length ? avg(pcts) : null;
  const worst = cl.some(x => x.c.level === "bad") ? "bad" : cl.some(x => x.c.level === "warn") ? "warn" : "";
  const big = cl.length === 1
    ? (cl[0].c.pct != null ? `${f1(cl[0].c.pct, 0)}<small>%${cl[0].c.core ? " · " + esc(cl[0].c.core) : ""}</small>` : `${esc(cl[0].c.core || "—")}`)
    : (avgPct != null ? `${f1(avgPct, 0)}<small>% ${esc(t("member.page_avg"))}</small>` : "—");
  const item = ({h, c}, k) => {
    const tag = c.thrStr ? ` <span style="color:var(--${c.level || "warn"});font-weight:600">${esc(c.thrStr)}</span>`
      : c.high ? ` <span style="color:var(--warn);font-weight:600">${esc(t("member.page_cpu_high"))}</span>` : "";
    const val = cl.length > 1 ? (c.pctStr || c.core || "—") : c.short;
    const txt = `${cl.length > 1 ? esc(hostShort(h)) + " " : "CPU "}<span style="${c.level ? `color:var(--${c.level})` : ""}">${esc(val)}</span>${tag}`;
    return cl.length > 1 ? dot(h, k, txt) : txt;
  };
  const thrH = cl.filter(x => x.c.alert || x.c.throttled).sort((a, b) => (b.c.alert - a.c.alert) || ((b.c.thr ?? 0) - (a.c.thr ?? 0)));
  const hiH = cl.filter(x => !x.c.alert && !x.c.throttled && x.c.high).sort((a, b) => (b.c.pct ?? 0) - (a.c.pct ?? 0));
  const extras = cpuSum ? cl.map((x, k) => ({x, se: series[k]}))
    .filter(({x}) => x.c.alert || x.c.throttled || x.c.high)
    .sort((a, b) => (b.se.prio - a.se.prio) || ((b.x.c.thr ?? 0) - (a.x.c.thr ?? 0)) || ((b.x.c.pct ?? 0) - (a.x.c.pct ?? 0)))
    .slice(0, 2)
    .map(({x, se}) => ({...se, color: x.c.alert ? "var(--bad)" : "var(--warn)", w: 1.6})) : [];
  const drawChart = H => cpuSum
    ? summaryChart(series, {t0: since, t1: NOW, ymax: 100, H, color: "var(--cpu)", extras, fmt: v => f1(v, 0) + "%"})
    : chart({series, t0: since, t1: NOW, ymax: 100, H, area: cl.length === 1, fmt: v => f1(v, 0) + "%"});
  const cChart = drawChart(22), cPopChart = drawChart(56);
  let cSub;
  if (cpuSum) {
    const fmtNames = xs => xs.slice(0, 2).map(x => esc(hostShort(x.h))).join(t("member.page_list_sep")) + (xs.length > 2 ? t("member.page_etc") : "");
    const warnParts = [];
    if (thrH.length) warnParts.push(`<span style="color:${thrH.some(x => x.c.alert) ? "var(--bad)" : "var(--warn)"};font-weight:600">${esc(t("member.page_cpu_thr_hosts", {n: thrH.length, names: fmtNames(thrH)}))}</span>`);
    if (hiH.length) warnParts.push(`<span style="color:var(--warn);font-weight:600">${esc(t("member.page_cpu_hi_hosts", {n: hiH.length, names: fmtNames(hiH)}))}</span>`);
    const byPct = cl.filter(x => x.c.pct != null).sort((a, b) => b.c.pct - a.c.pct);
    const ext = byPct.length >= 2
      ? t("member.page_cpu_hl", {hiName: hostShort(byPct[0].h), hi: f1(byPct[0].c.pct, 0), loName: hostShort(byPct[byPct.length - 1].h), lo: f1(byPct[byPct.length - 1].c.pct, 0)})
      : byPct.length === 1 ? t("member.page_cpu_h_one", {hiName: hostShort(byPct[0].h), hi: f1(byPct[0].c.pct, 0)}) : "";
    cSub = warnParts.length ? [warnParts.join(" · "), esc(ext)].filter(Boolean).join("<br>") : esc(ext);
  } else {
    cSub = cl.map(item).join(" · ");
  }
  const cRanked = [...cl].sort((a, b) => {
    const pa = a.c.alert ? 3 : a.c.throttled ? 2 : a.c.high ? 1 : 0;
    const pb = b.c.alert ? 3 : b.c.throttled ? 2 : b.c.high ? 1 : 0;
    return (pb - pa) || ((b.c.pct ?? -1) - (a.c.pct ?? -1));
  });
  const thrLvl = thrH.some(x => x.c.alert) ? "bad" : thrH.length ? "warn" : "";
  const cpuNotes = [
    t("member.page_cpu_note"),
    [t("member.page_n_hosts_tot", {n: cl.length}), avgPct != null ? t("member.page_cpu_avg_n", {pct: f1(avgPct, 0)}) : "", thrH.length ? t("member.page_cpu_thr_n", {n: thrH.length}) : "", hiH.length ? t("member.page_cpu_hi_n", {n: hiH.length}) : ""].filter(Boolean).join(" · "),
  ];
  const cpuTitle = t(cl.length > 1 ? "member.page_cpu_title_n" : "member.page_cpu_title_one", {n: cl.length});
  map.cpu = {
    id: "cpu",
    title: cpuTitle,
    help: t("member.page_cpu_help"),
    body: kpiOvHtml({
      stats: [
        {label: t("member.page_cpu_hosts_lbl"), val: esc(t("member.page_cnt_hosts", {n: cl.length}))},
        {label: t("member.page_cpu_avg_lbl"), val: avgPct != null ? `${f1(avgPct, 0)}<small>%</small>` : "—", sub: cl.length === 1 && cl[0].c.core ? cl[0].c.core : ""},
        {label: t("member.page_cpu_thr_lbl"), val: esc(t("member.page_cnt_hosts", {n: thrH.length})), cls: thrLvl, valCls: thrLvl},
        {label: t("member.page_cpu_high"), val: esc(t("member.page_cnt_hosts", {n: hiH.length})), cls: hiH.length ? "warn" : "", valCls: hiH.length ? "warn" : ""},
      ],
      viz: `<div class="kpop-viz-hd"><span>${esc(t("member.page_cpu_6h"))}</span><span>${esc(t(cpuSum ? "member.page_viz_env" : cl.length > 1 ? "member.page_viz_per_host" : "member.page_viz_one_host"))}</span></div>${cPopChart}`,
    }) + kpiSecHtml(t("member.page_cpu_sec"), cRanked.map(({h, c}) => {
      const details = c.tip.split("\n").slice(1);
      const extraNote = !c.quota && c.cpus ? t("member.page_cpu_nocg", {cpus: c.cpus}) : "";
      return kpiItemHtml({
        main: esc(h.label),
        val: esc(c.short),
        valCls: c.level || "",
        sub: [extraNote, ...details].filter(Boolean).map(esc).join(" · "),
        level: c.level || "",
      });
    }).join(""), cRanked.length),
  };
  return kpiCardModel("cpu", esc(cpuTitle),
    big, cChart, cSub, kpiTipText(cpuNotes.join("\n")), worst ? `color:var(--${worst})` : "");
}

function kpiJobsCard(map) {
  const km = D.lite && D.lite_meta?.kpi_jobs ? D.lite_meta.kpi_jobs : null;
  const real = km ? null : D.jobs.filter(j => !j.dep_ref && !j.hold);
  const n = s => km ? (Number(km[s]) || 0) : real.filter(j => j.status === s).length;
  const total = km ? (Number(km.total) || 0) : real.length;
  if (!total) return "";
  const actL = D.lanes.filter(l => !l.done_lane), doneL = D.lanes.filter(l => l.done_lane);
  const jobsNotes = [
    t("member.page_jobs_note", {total, done: n("done"), run: n("running"), q: n("queued")}) + (n("failed") ? t("member.page_jobs_failed_sfx", {n: n("failed")}) : ""),
    t("member.page_jobs_lanes_note", {n: actL.length}) + (doneL.length ? t("member.page_jobs_done_lanes_note", {n: doneL.length, jobs: sum(doneL.map(l => laneCounts(l).total))}) : ""),
  ];
  const bar = segBar([["done", "var(--ok)"], ["running", "var(--accent)"], ["failed", "var(--bad)"]].map(([k, bg]) => ({w: n(k) / total * 100, bg})), {cls: "meter", tip: jobsNotes[0]});
  const laneRow = l => {
    const k = laneKind(l), lc = laneCounts(l);
    const lvl = k === "gone" || k === "returned" ? "bad" : k === "paused" || k === "holding" || k === "waiting" ? "warn" : "";
    return kpiItemHtml({
      main: esc(laneName(l, D.hosts)),
      val: `${lc.done} / ${lc.total}`,
      valCls: lvl,
      sub: esc(laneState(l)),
      level: lvl,
    });
  };
  const jobSecs = [];
  if (actL.length) jobSecs.push(kpiSecHtml(t("member.page_jobs_act_h"), actL.map(laneRow).join(""), actL.length));
  if (doneL.length) jobSecs.push(kpiSecHtml(t("member.page_jobs_done_h"), doneL.map(laneRow).join(""), doneL.length));
  const title = t("member.page_jobs_title", {n: actL.length || D.lanes.length}) + (actL.length && doneL.length ? t("member.page_jobs_title_done", {n: doneL.length}) : "");
  map.jobs = {
    id: "jobs",
    title,
    help: "",
    body: kpiOvHtml({
      stats: [
        {label: t("member.page_st_done"), val: `${n("done")}`, valCls: n("done") ? "ok" : "", sub: `${f1(n("done") / total * 100, 0)}%`},
        {label: t("member.page_jobs_run_s"), val: `${n("running")}`, valCls: n("running") ? "accent" : ""},
        {label: t("member.page_st_queued"), val: `${n("queued")}`},
        {label: t("member.page_st_failed"), val: `${n("failed")}`, cls: n("failed") ? "bad" : "", valCls: n("failed") ? "bad" : ""},
      ],
      viz: bar,
      foot: t("member.page_jobs_foot", {total, act: actL.length}) + (doneL.length ? t("member.page_jobs_foot_done", {n: doneL.length}) : ""),
    }) + jobSecs.join(""),
  };
  return kpiCardModel("jobs", esc(title), `${n("done")}<small> / ${total} ${esc(t("member.page_st_done"))}</small>`, bar,
    `${esc(t("member.page_jobs_sub", {run: n("running"), q: n("queued")}))}${n("failed") ? ` · <span style="color:var(--bad)">${esc(t("member.page_jobs_failed_n", {n: n("failed")}))}</span>` : ""}`,
    kpiTipText(jobsNotes.join("\n")));
}

function kpiDiskCard(map) {
  const ms = D.hosts.flatMap(h => (h.mounts || []).map(m => ({label: m.label, avail: m.avail_gb, total: m.total_gb, used_pct: m.used_pct, min: m.min_gb != null ? m.min_gb : null, host: h}))), sd = D.storage || {};
  if (sd.total) ms.push({label: t("member.page_shared_drive"), avail: sd.free / GIB, total: sd.total / GIB, used_pct: 100 * (1 - sd.free / sd.total), min: sd.warn_gb ?? null, host: null});
  if (!ms.length) return "";
  ms.sort((a, b) => (a.avail - (a.min || 0)) - (b.avail - (b.min || 0)));
  const m = ms[0], low = m.min != null && m.avail < m.min;
  const lowCnt = ms.filter(x => x.min != null && x.avail < x.min).length;
  const diskNotes = [
    t("member.page_disk_note_cnt", {n: ms.length}) + (lowCnt ? t("member.page_disk_note_low", {n: lowCnt}) : ""),
    t("member.page_disk_note_tight", {name: (m.host ? m.host.label + " " : "") + m.label, free: f1(m.avail), tot: f1(m.total, 0)}) + (m.min != null ? t("member.page_disk_note_min", {min: f1(m.min, 0)}) : ""),
  ];
  map.disk = {
    id: "disk",
    title: t("member.page_disk_pop_title", {n: ms.length}),
    help: t("member.page_disk_help"),
    body: kpiOvHtml({
      stats: [
        {label: t("member.page_disk_tight_lbl"), val: `${f1(m.avail)}<small> GiB</small>`, cls: low ? "bad" : "", valCls: low ? "bad" : "", sub: `${m.host ? hostShort(m.host) + " " : ""}${m.label}`},
        {label: t("member.page_disk_mnt_lbl"), val: kpiCntVal(ms.length)},
        {label: t("member.page_disk_low_lbl"), val: kpiCntVal(lowCnt), cls: lowCnt ? "bad" : "", valCls: lowCnt ? "bad" : ""},
      ],
      foot: m.min != null ? t("member.page_disk_foot_min", {min: f1(m.min, 0), tot: f1(m.total, 0)}) : t("member.page_disk_foot", {tot: f1(m.total, 0)}),
    }) + kpiSecHtml(t("member.page_disk_sec"), ms.map(x => {
      const xLow = x.min != null && x.avail < x.min;
      return kpiItemHtml({
        main: esc(`${x.host ? x.host.label + " " : ""}${x.label}`),
        val: esc(t("member.page_disk_free_val", {free: f1(x.avail), tot: f1(x.total, 0)})),
        valCls: xLow ? "bad" : "",
        meter: segBar([{w: Math.min(100, x.used_pct || 0), bg: xLow ? "var(--bad)" : "var(--muted)"}], {
          cls: "meter",
          marks: x.min != null && x.total ? `<b style="left:${Math.max(0, Math.min(100, (1 - x.min / x.total) * 100))}%"></b>` : "",
        }),
        sub: [t("member.page_disk_used_pct", {pct: f1(x.used_pct, 0)}), x.min != null ? t("member.page_disk_line_sub", {min: f1(x.min, 0)}) + (xLow ? t("member.page_disk_below_sfx") : "") : ""].filter(Boolean).join(" · "),
        level: xLow ? "bad" : "",
      });
    }).join(""), ms.length),
  };
  return kpiCardModel("disk", esc(t("member.page_disk_title")), `${f1(m.avail)}<small> GiB</small>`,
    segBar([{w: m.used_pct, bg: low ? "var(--bad)" : "var(--muted)"}], {cls: "meter", marks: m.min != null && m.total ? `<b style="left:${Math.max(0, Math.min(100, (1 - m.min / m.total) * 100))}%"></b>` : ""}),
    `${D.hosts.filter(h => !h.pool).length > 1 && m.host ? esc(hostShort(m.host)) + " " : ""}${esc(m.label)}${m.min != null ? esc(t("member.page_disk_line_short", {min: f1(m.min, 0)})) : ""}`,
    kpiTipText(diskNotes.join("\n")), low ? "color:var(--bad)" : "");
}

function projectKpisModel() {
  const cards = [], map = {}, since = NOW - 6 * 3600;
  cards.push(kpiDoneCard(map));
  // 2) GPU 与 3) 显存：≤ 3 卡逐卡显示，≥ 4 卡自动切换多机摘要模式（#259）；使用顶层唯一调色板 CC，同台主机三卡同色
  // 保留每张卡在所属主机 h.gpus 内的位置下标 _gi，修复非连续卡号下按物理编号索引错位取值的 Bug（#889）
  const gl = D.hosts.flatMap(h => h.ok ? (h.gpus || []).map((g, gi) => ({...g, _gi: gi, host: h})) : []);
  const hostColorIdx = new Map();
  gl.forEach((g, k) => { if (!hostColorIdx.has(g.host.id)) hostColorIdx.set(g.host.id, k); });
  if (gl.length) {
    const multi = D.hosts.filter(h => (h.gpus || []).length).length > 1;
    const gpuSum = gl.length >= 4;
    const gname = g => multi ? hostShort(g.host) + ((g.host.gpus || []).length > 1 ? "·" + g.index : "") : "GPU" + g.index;
    const dot = (k, txt) => `<span class="nw"><span class="cdot" style="background:${CC[k % CC.length]}"></span> ${txt}</span>`;
    const runN = D.lite && D.lite_meta?.kpi_jobs ? (Number(D.lite_meta.kpi_jobs.running) || 0) : D.jobs.filter(j => !j.dep_ref && j.status === "running" && !j.hold).length;
    const ctx = {multi, gpuSum, gname, dot, runN, since};
    cards.push(kpiGpuCard(map, gl, ctx));
    cards.push(kpiMemCard(map, gl, ctx));
  }
  for (const card of [kpiCpuCard(map, hostColorIdx, since), kpiJobsCard(map), kpiDiskCard(map), kpiUsageCard(map)]) {
    if (card) cards.push(card);
  }
  KPI_MAP = map;
  return {cards};
}
function kpis() { return `<div class="kpis">${projectKpisModel().cards.map(kpiCardHtml).join("")}</div>`; }

function placeKpiModal() {
  const bg = document.getElementById("kpi-modal");
  if (!bg || bg.hidden) return;
  const [vt, vh] = visualViewBand();
  const bandH = vh > vt ? Math.round(vh - vt) : (window.innerHeight || 0);
  bg.style.top = Math.round(vt) + "px";
  bg.style.height = bandH > 0 ? bandH + "px" : "";
  const box = bg.querySelector?.(".kpop");
  if (box) {
    if (innerWidth <= 760) {
      const maxH = bandH > 0 ? Math.min(bandH, Math.max(240, Math.round(bandH * 0.82))) : 0;
      box.style.maxHeight = maxH > 0 ? maxH + "px" : "82%";
    } else box.style.maxHeight = "100%";
  }
}
function syncKpiCardState() {
  for (const el of document.querySelectorAll?.(".kpi[data-kpi]") || []) {
    const on = el.dataset.kpi === KPI_OPEN;
    el.classList.toggle("on", on);
    el.setAttribute("aria-expanded", on ? "true" : "false");
  }
}
function setAppInert(on) {
  const app = document.getElementById("app");
  if (!app) return;
  app.inert = !!on;
  if (on) app.setAttribute("aria-hidden", "true");
  else app.removeAttribute("aria-hidden");
}
function bindKpiViewport(on) {
  if (on) {
    if (KPI_VP) return;
    const saved = {body: document.body?.style?.overflow ?? "", pWin: null, pHtml: "", pBody: "", vp: null, modal: null, onTouchMove: null};
    if (document.body?.style) document.body.style.overflow = "hidden";
    try {
      if (parent && parent !== window) {
        const pd = parent.document;
        if (pd?.documentElement?.style) { saved.pHtml = pd.documentElement.style.overflow ?? ""; pd.documentElement.style.overflow = "hidden"; }
        if (pd?.body?.style) { saved.pBody = pd.body.style.overflow ?? ""; pd.body.style.overflow = "hidden"; }
        saved.pWin = parent;
      }
    } catch (e) {}
    saved.vp = filterMenuViewportBind(null, true, () => { if (KPI_OPEN) placeKpiModal(); });
    const modal = document.getElementById("kpi-modal");
    if (modal?.addEventListener) {
      // 仅拦截遮罩空白与标题栏拖拽穿透，绝不阻断 .kpop-bd 及其子滚动容器（如日志终端）原生触摸滚动
      saved.onTouchMove = e => {
        if (e.cancelable && !e.target?.closest?.(".kpop-bd")) e.preventDefault();
      };
      modal.addEventListener("touchmove", saved.onTouchMove, {passive: false});
      saved.modal = modal;
    }
    KPI_VP = saved;
    return;
  }
  const s = KPI_VP;
  if (!s) return;
  KPI_VP = null;
  if (s.vp) filterMenuViewportBind(s.vp, false, () => {});
  if (s.modal && s.onTouchMove) s.modal.removeEventListener?.("touchmove", s.onTouchMove);
  if (document.body?.style) document.body.style.overflow = s.body;
  try {
    if (s.pWin) {
      const pd = s.pWin.document;
      if (pd?.documentElement?.style) pd.documentElement.style.overflow = s.pHtml;
      if (pd?.body?.style) pd.body.style.overflow = s.pBody;
    }
  } catch (e) {}
}
let PG_LT = null;
// 项目页统一构造任务日志终端图标按钮（运行中紧凑/详细视图、顶部告警项与任务明细表共用唯一实现，#1303）
function pageJobLogTailBtn(j, l = null, opts = {}) {
  if (!j) return "";
  const lane = l || (D.lanes || []).find(x => x.id === j.lane) || {};
  const host = lane.colab_pool || lane.host || j.host || "";
  const ltHost = logTailHostForJob({...lane, host, shared: lane.shared || (!host && lane.pool_id)}, hostOf(host), []);
  return logTailBtn({
    project: D.id || D.project,
    host: ltHost,
    jobs: lane.queue || lane.jobs || j.queue || "",
    job: j.id || j.name,
    attempt_id: j.attempt_id || "",
    root: lane.root || j.root || "",
    artifact_dir: j.artifact_dir || "",
  }, opts);
}
function pageAlertSuffix(a) {
  return [pageAlertLogTailBtn(a), ackNoWorkBtnHtml(D?.id || "", a)].filter(Boolean).join(" ");
}
let ACK_NW_ERR = "";
async function ackNoWorkClick(btn) {
  const pid = btn?.dataset?.pid || D?.id || "", key = btn?.dataset?.key || "";
  if (!pid || !key || btn.disabled) return;
  const gen = FRAME_GEN;
  btn.disabled = true;
  ACK_NW_ERR = "";
  try {
    await ackNoWorkRequest(pid, key);
    if (FRAME_DESTROYED || gen !== FRAME_GEN || D?.id !== pid) return;
    if (Array.isArray(D?.alerts)) D.alerts = D.alerts.filter(a => !(a && a.key === key));
    invalidateSnapshotPoll();
    rerender();
    poll();
  } catch (e) {
    if (FRAME_DESTROYED || gen !== FRAME_GEN || D?.id !== pid) return;
    btn.disabled = false;
    ACK_NW_ERR = e?.message || String(e);
    rerender();
  }
}
// 项目页顶部告警项关联具体任务时附直达日志图标按钮（失败 / 无进度 / 日志静默 / 核验告警，#1303）
// 严格按 start_ts、attempt_id、laneId 与告警消息中的车道/重试目标消歧；候选不唯一时绝不盲选第一个。
function pageAlertLogTailBtn(a) {
  if (!a || typeof a !== "object") return "";
  if (a.job && (a.queue || a.jobs) && a.host) {
    return logTailBtn({
      project: a.project || D.id || D.project,
      host: a.host,
      jobs: a.jobs || a.queue,
      job: a.job,
      attempt_id: a.attempt_id || "",
      root: a.root || "",
      artifact_dir: a.artifact_dir || "",
    }, {cls: "al-lt"});
  }
  const key = String(a.key || "");
  const jobs = Array.isArray(D.jobs) ? D.jobs.filter(j => !j?.dep_ref) : [];
  if (!key || !jobs.length) return "";
  const lanes = Array.isArray(D.lanes) ? D.lanes : [];
  const laneById = id => lanes.find(x => x.id === id) || null;
  const msg = String(a.page ?? a.msg ?? "");
  const aAttempt = String(a.attempt_id || "").trim();
  const aLane = String(a.lane || "").trim();
  const aStart = a.start_ts != null && a.start_ts !== "" && Number.isFinite(Number(a.start_ts)) ? Math.trunc(Number(a.start_ts)) : null;

  const matchMsgLane = j => {
    if (!msg) return false;
    const ln = laneById(j.lane) || {id: j.lane, host: j.host, label: ""};
    const h = hostOf(ln.host || j.host);
    const whereFull = h?.label && ln.label ? `${h.label} ${ln.label}` : "";
    if (whereFull && msg.includes(`（${whereFull}）`)) return true;
    const dispName = laneName(ln, D.hosts);
    if (dispName && msg.includes(`（${dispName}）`)) return true;
    const qHost = ln.host || j.host || "";
    const qFile = ln.queue || ln.jobs || j.queue || "";
    if (qHost && qFile && msg.includes(`labmon queue retry ${qHost} ${qFile} `)) return true;
    return false;
  };

  const pickUnique = (jobId, {wantStatus = "", laneId = "", startTs = null} = {}) => {
    if (!jobId) return null;
    const effLane = laneId || aLane;
    const effStart = startTs != null ? startTs : aStart;
    let cands = jobs.filter(j => j.id === jobId && (!effLane || j.lane === effLane));
    if (wantStatus) cands = cands.filter(j => j.status === wantStatus);
    if (aAttempt) cands = cands.filter(j => String(j.attempt_id || "") === aAttempt);
    if (effStart != null) cands = cands.filter(j => j.start_ts != null && Math.trunc(Number(j.start_ts)) === effStart);
    if (cands.length === 1) return cands[0];
    if (cands.length <= 1) return null;
    const byMsg = cands.filter(matchMsgLane);
    return byMsg.length === 1 ? byMsg[0] : null;
  };

  let hit = null;
  if (key.startsWith("failed:")) {
    hit = pickUnique(key.slice(7), {wantStatus: "failed"});
  } else if (key.startsWith("noprogress:") || key.startsWith("log_silent:")) {
    const rest = key.slice(key.indexOf(":") + 1);
    const noTier = rest.replace(/:(?:1h|2h|4h|8h)$/, "");
    const mTs = noTier.match(/:(\d{9,})$/);
    if (mTs) {
      hit = pickUnique(noTier.slice(0, mTs.index), {wantStatus: "running", startTs: Number(mTs[1])});
    }
    if (!hit) {
      hit = pickUnique(noTier, {wantStatus: "running"});
    }
  } else if (key.startsWith("verify:")) {
    const projId = String(D.id || D.project || "");
    const prefix = projId ? `verify:${projId}:` : "";
    const tail = prefix && key.startsWith(prefix) ? key.slice(prefix.length) : key.split(":").slice(2).join(":");
    // 按已知车道 ID 前缀匹配，兼容含冒号的 lane.id（如 ephemeral:colab-t4-01 / pool:a100:q1）
    const laneHits = lanes
      .filter(ln => ln?.id && tail.startsWith(`${ln.id}:`))
      .sort((x, y) => y.id.length - x.id.length);
    for (const ln of laneHits) {
      const h = pickUnique(tail.slice(ln.id.length + 1), {laneId: ln.id});
      if (h) { hit = h; break; }
    }
    if (!hit && !laneHits.length) {
      const parts = key.split(":");
      if (parts.length === 4) hit = pickUnique(parts[3], {laneId: parts[2]});
    }
  }
  return hit ? pageJobLogTailBtn(hit, null, {cls: "al-lt"}) : "";
}
function openPageLogTail(q, triggerEl = null) {
  const n = logTailNorm(q);
  if (!n.project || !n.host || !n.jobs || !n.job) return;
  hideTip();
  logTailAbort(PG_LT);
  PG_LT = {q: n, loading: true, data: null, err: null, autoScroll: true, fetchedAt: null, reqId: (PG_LT?.reqId || 0) + 1, _ac: null};
  KPI_OPEN = "__logtail__";
  KPI_TRIGGER = triggerEl || document.activeElement;
  renderKpiModal(false);
  document.getElementById("kpi-modal-bd")?.focus?.({preventScroll: true});
  refreshPageLogTail();
}
async function refreshPageLogTail() {
  if (!PG_LT || KPI_OPEN !== "__logtail__") return;
  const st = PG_LT, gen = FRAME_GEN;
  await logTailRefresh(st, () => !FRAME_DESTROYED && gen === FRAME_GEN && PG_LT === st, () => renderKpiModal(true), "../../");
}
function renderKpiModal(keepScroll = false) {
  const bg = document.getElementById("kpi-modal"), titleEl = document.getElementById("kpi-modal-t"),
    helpEl = document.getElementById("kpi-modal-help"), bd = document.getElementById("kpi-modal-bd");
  if (!bg || !titleEl || !bd) return;
  const isLt = KPI_OPEN === "__logtail__";
  const item = isLt
    ? (PG_LT ? {title: t("member.page_lt_title", {job: PG_LT.q.job}), help: t("member.page_lt_help"), body: logTailRenderBody(PG_LT)} : null)
    : (KPI_OPEN ? KPI_MAP[KPI_OPEN] : null);
  if (!item) { closeKpi(); return; }
  const prevTop = keepScroll ? bd.scrollTop : 0;
  const oldPre = keepScroll && isLt ? (bd.querySelector?.("#logtail-pre") || document.getElementById?.("logtail-pre")) : null;
  const prevPreTop = oldPre ? oldPre.scrollTop : null;
  bg.dataset.mode = isLt ? "logtail" : "kpi";
  titleEl.textContent = item.title;
  if (helpEl) {
    const helpText = item.help || "";
    if (helpEl.dataset.help !== helpText) {
      helpEl.dataset.help = helpText;
      helpEl.innerHTML = helpText ? `<button type="button" class="kpop-help" aria-label="${esc(t("member.page_stat_help_aria"))}" ${tip(helpText)}>?</button>` : "";
    }
  }
  bd.innerHTML = item.body;
  if (isLt && PG_LT?.data?.text) logTailFillPre(PG_LT.data.text, PG_LT.autoScroll !== false, bd, prevPreTop);
  bg.hidden = false;
  setAppInert(true);
  bindKpiViewport(true);
  placeKpiModal();
  bd.scrollTop = keepScroll ? prevTop : 0;
  syncKpiCardState();
}
function openKpi(id, triggerEl = null) {
  if (!KPI_MAP[id]) return;
  hideTip();
  if (KPI_OPEN === id) { closeKpi(); return; }
  logTailAbort(PG_LT);
  PG_LT = null;
  KPI_OPEN = id;
  KPI_TRIGGER = triggerEl || document.querySelector?.(`.kpi[data-kpi="${id}"]`) || document.activeElement;
  renderKpiModal(false);
  document.getElementById("kpi-modal-bd")?.focus?.({preventScroll: true});
  if ((id === "gpu" || id === "cpu") && D?.lite && LIVE) {
    RES_STATE.active = true;
    maybeLoadResources();
  }
}
function closeKpi() {
  hideTip();
  const prev = KPI_OPEN, trig = KPI_TRIGGER;
  KPI_OPEN = null;
  KPI_TRIGGER = null;
  logTailAbort(PG_LT);
  PG_LT = null;
  setAppInert(false);
  bindKpiViewport(false);
  const bg = document.getElementById("kpi-modal"), helpEl = document.getElementById("kpi-modal-help");
  if (helpEl) { helpEl.dataset.help = ""; helpEl.innerHTML = ""; }
  if (bg) { bg.hidden = true; bg.style.top = ""; bg.style.height = ""; }
  syncKpiCardState();
  const ret = (trig && trig.isConnected ? trig : null) || (prev ? document.querySelector?.(`.kpi[data-kpi="${prev}"]`) : null);
  ret?.focus?.({preventScroll: true});
}
