/* ---------- 折线小图与悬停收敛：悬停显示十字线与数值 ---------- */
const CH = {};
// 三处小图独立编号。即使路径舍入后没变，悬停仍用这轮的原始采样和时间窗。
let chN = 0, chPrefix = "";
const chartIds = new Set();
function chartSection(prefix, build) {
  chPrefix = prefix; chN = 0;
  return build();
}
// 超长悬停收敛（#259）：超 8 项按关注度排序，超 12 行截断并提示其余见下方资源区
const TIP_SORT_N = 8, TIP_MAX_N = 12;
function clipTipLines(items, {sortKey = null, unit = t("member.page_unit_item"), max = TIP_MAX_N} = {}) {
  const arr = items.length > TIP_SORT_N && sortKey ? [...items].sort((a, b) => sortKey(b) - sortKey(a)) : items;
  if (arr.length <= max) return arr.map(x => typeof x === "string" ? x : x.text);
  return [...arr.slice(0, max).map(x => typeof x === "string" ? x : x.text), t("member.page_tip_more", {n: arr.length - max, unit})];
}
const histStep = () => Math.max(D.interval || 120, resHistoryStep(D));
// 单条曲线的面积用渐变：贴着曲线最深、往下淡到透明（数据平稳时不会成一块实心方块）；底部一条淡的基线；mean 画这段的平均虚线；band 画多机最小/最大半透明包络带
function chart({series, t0, t1, ymax, ymin = 0, fmt = v => f1(v), H = 46, thr = null, area = true, mean = false, band = null, hoverSeries = null}) {
  const W = 300, id = "ch" + chPrefix + chN++, gap = histStep() * 3.5;
  ymax = Math.max(ymax ?? 0, ...series.flatMap(s => s.pts.map(p => p[1])), ...(band?.pts || []).map(p => p[2]), thr ?? 0, ymin + 1e-9);
  const X = t => (t - t0) / (t1 - t0) * W, Y = v => H - 2 - (H - 6) * (v - ymin) / (ymax - ymin);
  let s = "";
  if (band?.pts?.length) {
    const bpts = band.pts.filter(p => p[0] >= t0 && p[1] != null && p[2] != null);
    let bsegs = [], bcur = [];
    bpts.forEach((p, i) => { if (i && p[0] - bpts[i - 1][0] > gap) { bsegs.push(bcur); bcur = []; } bcur.push(p); });
    if (bcur.length) bsegs.push(bcur);
    for (const sg of bsegs) {
      if (sg.length < 2) continue;
      const top = sg.map((p, i) => (i ? "L" : "M") + X(p[0]).toFixed(1) + "," + Y(p[2]).toFixed(1)).join("");
      const bot = [...sg].reverse().map(p => "L" + X(p[0]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join("");
      s += `<path class="ch-band" d="${top}${bot}Z" fill="${band.color}" fill-opacity=".18"/>`;
    }
  }
  for (const se of series) {
    const pts = se.pts.filter(p => p[0] >= t0 && p[1] != null);
    if (!pts.length) continue;
    let d = "", segs = [], cur = [];
    pts.forEach((p, i) => { if (i && p[0] - pts[i - 1][0] > gap) { segs.push(cur); cur = []; } cur.push(p); });
    segs.push(cur);
    for (const sg of segs) {
      const l = sg.map((p, i) => (i ? "L" : "M") + X(p[0]).toFixed(1) + "," + Y(p[1]).toFixed(1)).join("");
      if (area && series.length === 1) s += `<path d="${l}L${X(sg[sg.length - 1][0]).toFixed(1)},${H}L${X(sg[0][0]).toFixed(1)},${H}Z" fill="url(#${id}g)"/>`;
      d += l;
    }
    s += `<path d="${d}" fill="none" stroke="${se.color}" stroke-width="${se.w || 1.5}" vector-effect="non-scaling-stroke" stroke-linejoin="round"/>`;
    if (mean) { const m = avg(pts.map(p => p[1])); s += `<line x1="0" x2="${W}" y1="${Y(m)}" y2="${Y(m)}" stroke="var(--muted)" stroke-opacity=".7" stroke-dasharray="3 3" vector-effect="non-scaling-stroke"/>`; }
  }
  s = `<line x1="0" x2="${W}" y1="${Y(ymin)}" y2="${Y(ymin)}" stroke="var(--faint)" stroke-opacity=".5" vector-effect="non-scaling-stroke"/>` + s;
  if (area && series.length === 1) s = `<defs><linearGradient id="${id}g" x1="0" y1="0" x2="0" y2="1"><stop offset="0" style="stop-color:${series[0].color};stop-opacity:.28"/>`
    + `<stop offset="1" style="stop-color:${series[0].color};stop-opacity:0"/></linearGradient></defs>` + s;
  if (thr != null) s += `<line x1="0" x2="${W}" y1="${Y(thr)}" y2="${Y(thr)}" stroke="var(--bad)" stroke-dasharray="4 3" vector-effect="non-scaling-stroke"/>`;
  chartIds.add(id);
  CH[id] = {series: hoverSeries || series, band, t0, t1, fmt};
  return `<svg class="ch" id="${id}" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="height:${H}px">${s}
    <line class="xh" x1="0" x2="0" y1="0" y2="${H}" stroke="var(--muted)" vector-effect="non-scaling-stroke" visibility="hidden"/></svg>`;
}
// 多机摘要折线图（GPU 与 CPU 共用唯一实现，#259）：按时间桶聚合为 最小/最大包络带 + 平均线，异常时额外叠画最多 2 条异常线
function summaryChart(allSeries, {t0, t1, ymax = 100, H = 22, fmt = v => f1(v, 0) + "%", color = "var(--accent)", extras = []} = {}) {
  const step = Math.max(histStep(), Math.floor((t1 - t0) / 60));
  const buckets = new Map();
  for (let i = 0; i < allSeries.length; i++) {
    for (const p of allSeries[i].pts) {
      if (p[0] < t0 || p[0] > t1 || p[1] == null) continue;
      const b = Math.floor((p[0] - t0) / step);
      let m = buckets.get(b);
      if (!m) { m = new Map(); buckets.set(b, m); }
      let a = m.get(i);
      if (!a) { a = [0, 0]; m.set(i, a); }
      a[0] += p[1]; a[1] += 1;
    }
  }
  const keys = [...buckets.keys()].sort((a, b) => a - b);
  const bandPts = [], avgPts = [];
  for (const b of keys) {
    const vals = [...buckets.get(b).values()].map(([s, n]) => s / n);
    if (!vals.length) continue;
    const t = Math.min(t1, t0 + (b + 0.5) * step);
    bandPts.push([t, Math.min(...vals), Math.max(...vals)]);
    avgPts.push([t, vals.reduce((a, x) => a + x, 0) / vals.length]);
  }
  const drawSeries = [{name: t("member.page_avg"), color, w: 1.6, pts: avgPts}, ...extras.slice(0, 2)];
  return chart({series: drawSeries, band: {color, pts: bandPts}, hoverSeries: allSeries, t0, t1, ymax, H, area: false, fmt});
}
function chartHover(svg, e) {
  const c = CH[svg.id]; if (!c) return null;
  svg._chAt = {clientX: e.clientX, clientY: e.clientY};
  const r = svg.getBoundingClientRect(), f = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)), at = c.t0 + f * (c.t1 - c.t0);
  const xh = svg.querySelector(".xh"); xh.setAttribute("x1", f * 300); xh.setAttribute("x2", f * 300); xh.setAttribute("visibility", "visible");
  const tol = (c.t1 - c.t0) / 40, hits = [];
  for (const se of c.series) {
    let best = null; for (const p of se.pts) if (p[1] != null && (!best || Math.abs(p[0] - at) < Math.abs(best[0] - at))) best = p;
    if (best && Math.abs(best[0] - at) < tol) hits.push({val: best[1], prio: se.prio || 0, text: `${se.name ? se.name + "  " : ""}${c.fmt(best[1])}`});
  }
  const lines = [];
  if (c.band && hits.length > 1) {
    const vs = hits.map(x => x.val);
    lines.push(t("member.page_chart_band", {avg: c.fmt(avg(vs)), min: c.fmt(Math.min(...vs)), max: c.fmt(Math.max(...vs))}));
  }
  lines.push(...clipTipLines(hits, {sortKey: x => x.prio * 1000 + x.val}));
  return ts(at) + "\n" + (lines.length ? lines.join("\n") : t("member.page_no_data"));
}

/* ---------- 顶栏与告警 ---------- */
// 范围外但仍有活跃任务的边界主机徽章（#417，顶栏与资源卡共用唯一实现）
const outOfScopeBadge = h => h.out_of_scope && !h.returned
  ? ` <span class="badge b-warn" ${tip(t("member.page_oos_tip"))}>${esc(t("member.page_oos"))}</span>` : "";

// 告警按受众分（#142，common.js 的 forUser、alertBox）：给用户的算条数、进红框，只给实验会话的折在下面一行
function projectToplineModel() {
  const al = forUser(D.alerts);
  const age = Date.now() / 1000 - NOW, stale = age > (D.thresholds?.stale_s ?? 420);   // 与 labmon wait 的 collector_stale 同一门槛（config.stale_limit，缺省配置是 7 分钟）
  const shl = D.lanes.filter(l => l.shared && l.unfinished);
  // 已关闭的临时实例不列（#674）：开不回来，历史任务在时间线上按规格归组；意外离线的另有告警
  const visibleHosts = D.hosts.filter(h => !ephemeralClosed(h) && (!h.returned || retShown(h)) && (!h.pool || shl.some(l => l.host === h.id) || !h.ok));
  // 同池且正常在线、无借用、无严重 CPU 限流告警、在可用算力范围内的主机 >= 2 台时聚合为紧凑药丸，异常/离线/借用/范围外/已归还主机单独前置（#259、#417、#473）
  const isPoolNorm = h => !h.pool && !h.returned && !isEphemeralHost(h) && !h.out_of_scope && h.ok && !h.stale && !h.borrow && !!h.pool_label && !cpuView(h).alert;
  const poolNorm = new Map();
  for (const h of visibleHosts) if (isPoolNorm(h)) {
    let a = poolNorm.get(h.pool_label);
    if (!a) { a = []; poolNorm.set(h.pool_label, a); }
    a.push(h);
  }
  const aggPools = new Set([...poolNorm.entries()].filter(([, a]) => a.length >= 2).map(([k]) => k));
  const renderHost = h => {
    if (h.pool) {
      const sh = shl.filter(l => l.host === h.id), dom = h.id === DOMAIN_ID;   // 域（#671 B4）：同一共享盘上项目可用的几台一起领
      const bad = h.ok ? "" : "\n" + (h.error || t("member.page_pool_read_err")), sty = h.ok ? "" : ` style="color:var(--bad)"`;
      const W = sharedWhat(h.id), what = t("member.page_pool_what", {name: W.name, who: W.who, scope: dom ? W.all : t("member.page_pool_scope_all")});
      const jHintTip = sh.map(l => l.joint_hint).filter(Boolean).join("\n");
      return `<span class="nw ${h.ok ? "mut" : ""}"${sty} ${tip(what + "\n" + sh.map(l => t("member.page_pool_par", {lane: laneName(l, D.hosts), par: l.par || 1}) + queuePerHostPart(l.per_host)).join("\n") + (jHintTip ? "\n" + jHintTip : "") + bad)}>${esc(t("member.page_pool_shared_n", {who: dom ? t("member.page_same_drive") : (h.label || t("member.page_pool_fallback")), n: sh.length}))}</span>`;
    }
    const shortName = hostShort(h, {top: true}), fullLine = h.label && h.label !== shortName ? h.label + "\n" : "";
    if (h.returned) return `<span class="nw mut" ${tip(t("member.page_top_ret_tip", {full: fullLine, at: ts(h.returned)}))}><span class="cdot" style="background:var(--faint)"></span> ${esc(t("member.page_top_ret", {name: shortName}))}</span>`;
    const st = hostState(h, NOW), cv = h.ok ? cpuView(h) : null, ex = expiryOf(h, NOW);
    const bad = st.code === "down" || (!!h.stale && st.code !== "prep") || !!cv?.alert;
    const dotCol = st.code === "prep" || st.code === "draining" ? "var(--warn)" : bad ? "var(--bad)" : st.dot;
    const topTip = [fullLine.trim(), st.tip, cv?.has ? cv.tip : "", ex ? ex.tip : ""].filter(Boolean).join("\n");
    const tagsHtml = hostTags(h, {now: NOW, compact: true});
    const stBadge = st.code !== "running" && st.code !== "idle" ? " " + hostStateBadge(h, NOW, {compact: true}) : "";
    return `<span class="nw" ${tip(topTip)}><span class="cdot" style="background:${dotCol}"></span> ${esc(shortName)}</span>${stBadge}${tagsHtml ? " " + tagsHtml : ""}${outOfScopeBadge(h)}`;
  };
  const renderPoolAgg = label => {
    const list = poolNorm.get(label);
    const lines = list.map(h => {
      const cv = cpuView(h);
      return t("member.page_pool_agg_line", {host: h.label}) + (cv.has ? " · CPU " + cv.short + (cv.thrStr ? " " + cv.thrStr : "") : "");
    });
    return `<button type="button" class="top-agg nw" data-pool-jump="${esc(label)}" ${tip(t("member.page_pool_agg_hdr", {label, n: list.length}) + "\n" + lines.join("\n") + "\n" + t("member.page_pool_agg_ft"))}><span class="cdot" style="background:var(--ok)"></span> ${hostTags(list[0], {only: ["tenancy"], compact: true})} · ${esc(t("member.page_n_hosts", {n: list.length}))}</button>`;
  };
  let hostParts;
  if (aggPools.size) {
    const isTopFirst = h => h.pool || h.returned || h.out_of_scope || !h.ok || h.stale || !!h.borrow || !!cpuView(h).alert;
    const singles = visibleHosts.filter(h => !(isPoolNorm(h) && aggPools.has(h.pool_label)));
    const first = singles.filter(isTopFirst), rest = singles.filter(h => !isTopFirst(h));
    hostParts = [...first.map(renderHost), ...rest.map(renderHost), ...[...aggPools].map(renderPoolAgg)];
  } else {
    hostParts = visibleHosts.map(renderHost);
  }
  const hostsHtml = hostParts.length ? hostParts.join(" ")
    : `<span class="nw mut" ${tip(t("member.page_no_hosts_tip"))}>${esc(t("member.page_no_hosts"))}</span>`;
  // 嵌在看板里：标题、更新时间、立即采集与连不上的提示都在看板顶栏上（看板经 embedState 取），这里只留主机与告警
  const isReadonlyP = LIVE && isReadonlyProject(D);
  const isOtherProjRo = LIVE && isAdminRoProject(D);
  const roOwner = D.owner || "";
  const roBadgeText = isOtherProjRo
    ? (roOwner ? t("common.core_other_proj_ro_banner", {name: roOwner}) : t("common.core_other_proj_ro_unnamed"))
    : "";
  const canMaint = !!(LIVE && canMaintenanceRetry() && isOtherProjRo && !D.archived && !!roOwner && !_sameUser(roOwner, ME?.name));
  const canManage = !!(LIVE && (!isReadonlyP || !!ME?.admin));
  const encId = encodeURIComponent(D.id || "");
  return {
    embed: !!EMBED,
    live: !!LIVE,
    projectId: String(D.id || ""),
    title: String(D.title || ""),
    colorDotHtml: projectColorDot(D.project_color),
    roBadgeText,
    themeBtnHtml: themeToggleBtn({variant: "bar"}),
    canCollect: !!(LIVE && canWrite(D.id)),
    busy: !!BUSY,
    canMaint,
    maintHref: canMaint ? `../../#/p/${encId}/maintenance` : "",
    canManage,
    manageHref: canManage ? `../../#/p/${encId}/manage` : "",
    updatedText: t("member.page_updated", {at: tsNear(NOW)}) + (stale ? t("member.page_stale_min", {n: Math.round(age / 60)}) : ""),
    stale,
    hostsHtml,
    badgesHtml: [noWorkBadge(D.no_work_since), waitGoneBadge(D.wait_gone_since, al.length > 0 || !!D.no_work_since)].filter(Boolean).join(" "),
    alertCount: al.length,
    feedbackHtml: offBadge(OFFLINE, t("member.page_offline_at", {at: tsNear(NOW)}), NET_STATE) || (BUSY ? `<span class="sm mut">${esc(t("member.page_collecting"))}</span>` : ""),
    alertsHtml: alertBox(D.alerts, SS.get("agal", false), {itemSuffix: pageAlertSuffix}),
    ackErr: ACK_NW_ERR || "",
    escalations: projectEscalationsModel(D.escalations),
    platformFaultHtml: platformFaultNotes(D.hosts),
  };
}
function topline() {
  const m = projectToplineModel();
  const roBadge = m.roBadgeText ? `<span class="badge b-mute proj-other-tag" data-proj-ro="1">${esc(m.roBadgeText)}</span>` : "";
  const title = `<div class="project-title">${m.live ? `<a class="sm" href="../../" style="color:var(--accent);text-decoration:none">${esc(t("member.page_back_overview"))}</a>` : ""}${m.colorDotHtml}<h1 ${tip(m.title)}>${esc(m.title)}</h1>${roBadge}</div>`;
  const actions = `<div class="project-actions">${m.themeBtnHtml}${m.canCollect ? `<button class="btn" data-now ${m.busy ? "disabled" : ""}>${esc(t("member.page_collect_now"))}</button>` : ""}${m.canMaint ? `<a class="btn" href="${esc(m.maintHref)}" style="text-decoration:none" data-maint-entry="1">${esc(t("common.feat_maintenance_retry_label"))}</a>` : ""}${m.canManage ? `
    <a class="btn" href="${esc(m.manageHref)}" style="text-decoration:none" ${tip(t("member.page_manage_tip"))}>${esc(t("member.page_manage"))}</a>` : ""}</div>`;
  const update = `<span class="mut sm" style="${m.stale ? "color:var(--bad);font-weight:600" : ""}">${esc(m.updatedText)}</span>`;
  const alerts = m.alertCount ? `<span class="sm" style="color:var(--bad);font-weight:600">⚠ ${esc(t("member.page_alerts_n", {n: m.alertCount}))}</span>` : `<span class="sm" style="color:var(--ok)">✓ ${esc(t("member.page_alerts_ok"))}</span>`;
  const meta = `<span class="sm">${m.hostsHtml}</span> ${m.badgesHtml} ${alerts}`;
  const s = `<div class="top">${m.embed ? meta : `${title}${actions}<div class="project-meta">${update} ${meta}</div>
    <div class="project-feedback" role="status">${m.feedbackHtml}</div>`}</div>`;
  return s + m.alertsHtml
    + (m.ackErr ? `<div class="rn-err al-ack-err" role="alert">${esc(m.ackErr)}</div>` : "")
    + escalationsFromModel(m.escalations)
    + m.platformFaultHtml;
}

// 项目页「等待人工处理」待办条（#1774）：只显示 open 项，纯文本转义防 XSS，支持收起与写权限一键标记已处理。
let ESC_ERR = "", ESC_MSG = "", ESC_MSG_T = 0;
const ESC_BUSY_KEYS = new Set();
const escFoldSigOf = list => list.map(i => i.id || i.key).sort().join("\n");
function projectEscalationsModel(rawList) {
  const list = openEscalations(rawList);
  const projectId = String(D?.id || "");
  if (!list.length) {
    // 列表清空时移除旧折叠签名，避免后续重开的新待办误继承收起状态
    if (SS.get("escFoldSig", "")) SS.set("escFoldSig", "");
    return {projectId, items: [], folded: false, hasBlocked: false, writable: false, msg: ESC_MSG || "", err: ESC_ERR || ""};
  }
  const sig = escFoldSigOf(list);
  const folded = SS.get("escFoldSig", "") === sig;
  const hasBlocked = list.some(i => i.holding === "blocked");
  const writable = !!(LIVE && D?.id && canWrite(D.id));
  const nowSec = NOW || Date.now() / 1000;
  const items = list.map(item => {
    const hold = escalationHoldingMeta(item.holding);
    return {
      key: String(item.key || ""),
      holdingCls: hold.cls,
      holdingLabel: hold.label,
      isBlocked: !!hold.isBlocked,
      reasonLabel: escalationReasonLabel(item.reason),
      relTime: escalationRelTime(item.updated_at, nowSec),
      updatedTip: ts(item.updated_at),
      summary: String(item.summary || ""),
      ask: String(item.ask || ""),
      busy: ESC_BUSY_KEYS.has(item.key),
    };
  });
  return {projectId, items, folded, hasBlocked, writable, msg: ESC_MSG || "", err: ESC_ERR || ""};
}
function escalationsFromModel(m) {
  const msgHtml = m.msg ? `<div class="sm esc-msg" role="status">${esc(m.msg)}</div>` : "";
  const errHtml = m.err ? `<div class="rn-err esc-err" role="alert">${esc(m.err)}</div>` : "";
  if (!m.items.length) return msgHtml + errHtml;
  const head = `<div class="esc-hd">
    <div class="esc-title"><span>${m.hasBlocked ? "⚠ " : ""}${esc(t("member.page_esc_title", {n: m.items.length}))}</span></div>
    <button type="button" class="btn mini-btn esc-fold-btn" data-esc-toggle="1" aria-expanded="${!m.folded}">${esc(t(m.folded ? "member.page_esc_expand" : "member.page_esc_fold"))}</button>
  </div>`;
  if (m.folded) return `<div class="esc-box is-folded${m.hasBlocked ? " has-blocked" : ""}" role="region" aria-label="${esc(t("member.page_esc_title", {n: m.items.length}))}">${head}${errHtml}${msgHtml}</div>`;
  const items = m.items.map(item => {
    const act = m.writable
      ? `<button type="button" class="btn mini-btn esc-resolve-btn" data-esc-resolve="1" data-pid="${esc(m.projectId)}" data-key="${esc(item.key)}" ${item.busy ? "disabled" : ""}>${esc(t(item.busy ? "member.page_esc_resolving" : "member.page_esc_resolve"))}</button>`
      : "";
    return `<div class="esc-item${item.isBlocked ? " is-blocked" : " is-partial"}" data-esc-item="${esc(item.key)}">
      <div class="esc-meta">
        <div class="esc-badges">
          <span class="badge ${item.holdingCls} tag-sm">${esc(item.holdingLabel)}</span>
          <span class="badge b-mute tag-sm">${esc(item.reasonLabel)}</span>
          ${item.relTime ? `<span class="sm mut esc-time" ${tip(item.updatedTip)}>${esc(item.relTime)}</span>` : ""}
        </div>
        ${act}
      </div>
      <div class="esc-body">
        <div class="esc-summary">${esc(item.summary)}</div>
        <div class="sm mut esc-ask">${esc(t("member.page_esc_ask"))}${esc(item.ask)}</div>
      </div>
    </div>`;
  }).join("");
  return `<div class="esc-box${m.hasBlocked ? " has-blocked" : ""}" role="region" aria-label="${esc(t("member.page_esc_title", {n: m.items.length}))}">${head}<div class="esc-list">${items}</div>${errHtml}${msgHtml}</div>`;
}
function escalationsBox(rawList) { return escalationsFromModel(projectEscalationsModel(rawList)); }
function toggleEscalationsFold() {
  const list = openEscalations(D?.escalations);
  if (!list.length) {
    if (SS.get("escFoldSig", "")) SS.set("escFoldSig", "");
    return;
  }
  const sig = escFoldSigOf(list);
  SS.set("escFoldSig", SS.get("escFoldSig", "") === sig ? "" : sig);
  rerender();
}
async function resolveEscalationClick(btn) {
  const pid = btn?.dataset?.pid || D?.id || "", key = btn?.dataset?.key || "";
  if (!pid || !key || btn.disabled || ESC_BUSY_KEYS.has(key)) return;
  const gen = FRAME_GEN;
  ESC_BUSY_KEYS.add(key);
  ESC_ERR = "";
  btn.disabled = true;
  rerender();
  try {
    await resolveEscalationRequest(pid, key);
    if (FRAME_DESTROYED || gen !== FRAME_GEN || D?.id !== pid) return;
    if (Array.isArray(D?.escalations)) D.escalations = D.escalations.filter(i => !(i && i.key === key));
    ESC_MSG = t("member.page_esc_resolved_msg");
    clearTimeout(ESC_MSG_T);
    ESC_MSG_T = pgTimeout(() => { ESC_MSG = ""; ESC_MSG_T = 0; if (!FRAME_DESTROYED && gen === FRAME_GEN) rerender(); }, 4000);
    invalidateSnapshotPoll();
    rerender();
    poll();
  } catch (e) {
    if (FRAME_DESTROYED || gen !== FRAME_GEN || D?.id !== pid) return;
    ESC_ERR = e?.message || String(e);
  } finally {
    ESC_BUSY_KEYS.delete(key);
    if (!FRAME_DESTROYED && gen === FRAME_GEN && D?.id === pid) rerender();
  }
}

// 判定当前登录浏览器用户是否为本项目主人（优先 D.owner 大小写无关匹配，其次普通用户 ME.own；管理员巡检无 owner 字段的快照保守返回 false）。
function isMyProjectPage() {
  if (!LIVE || !ME || !ME.account || !D?.id) return false;
  const meLow = String(ME.name || "").trim().toLowerCase();
  if (D.owner) return !!meLow && String(D.owner).trim().toLowerCase() === meLow;
  if (Array.isArray(ME.own)) return ME.own.includes(D.id);
  return false;
}
function projectPushBanner() {
  if (!isMyProjectPage()) return "";
  return pushRecommendBanner({
    scene: "project_push",
    reason: t("member.page_push_reason"),
    ttlMs: 86400000,
    href: "../../#/me/push",
    target: EMBED ? "_top" : "",
    dismissLabel: t("member.page_push_dismiss"),
  });
}
