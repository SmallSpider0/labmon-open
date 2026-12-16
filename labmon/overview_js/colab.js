/* ---------- Colab 独立一级页（#/colab）、全站任务实时尾日志抽屉、编辑 Colab 池抽屉与抢卡恢复抽屉（#1173） ---------- */
// 1:1 复刻最新版算力池 .card.pool-card 视觉与 #1167 趋势交互：单人池（1 人）vs 多人共享池（≥2 人，不设人数上限）

const COLAB_ACCELS = ["A100", "H100", "L4", "T4", "G4", "CPU", "v5e1", "v6e1"];
const COLAB_SER = {};          // key: `${pid}:${range}` -> {data, busy, err, at, reqId}
const COLAB_HIST_UI = {};      // pid -> {tab, range, focus}
const COLAB_FOLDS = new Set(); // 已展开的折叠键
let CMSG = null, CMT = 0;      // 顶部操作反馈消息
const cmsg = m => { CMSG = m; clearTimeout(CMT); CMT = setTimeout(() => { CMSG = null; render(false); }, 25000); };

/** 归一化 Colab 池列表：优先读 D.colab_pools，旧离线快照自动从 D.my_colab 适配为单人池。 */
function colabPoolsList() {
  if (Array.isArray(D.colab_pools) && D.colab_pools.length) return D.colab_pools;
  const mc = D.my_colab || (ACC.me || ME)?.colab;
  const ephHosts = (D.hosts || []).filter(h => isEphemeralHost(h) && (h.kind === "colab" || h.colab_pool || !h.kind));
  if (!mc && !ephHosts.length) return [];
  const owner = String(ME?.name || "me");
  const pid = `colab:${owner}`;
  return [{
    pool_id: pid,
    owner,
    label: `${owner} 的 Colab 池`,
    members: [owner],
    shared: false,
    is_owner: true,
    max_concurrent: Math.max(1, ephHosts.filter(h => h.worker_up).length || 1),
    gpu_order: [],
    high_mem: false,
    default_timeout_min: 360,
    default_max_cu: null,
    idle_release_s: 300,
    queues_count: 0,
    job_counts: {queued: 0, running: ephHosts.reduce((a, h) => a + jobsOf(h).length, 0), stopping: 0, done: 0, failed: 0, verify: 0},
    active_leases: ephHosts.filter(h => h.worker_up).length,
    drive_summary: {},
    drive: mc?.drive || null,
    cu_summary: {total_cu: 0, by_user: {}, rows: []},
    balance: mc?.balance ?? null,
    rate: mc?.rate ?? null,
    active: mc?.active ?? ephHosts.filter(h => h.worker_up).length,
    updated: mc?.updated ?? null,
    sync_stale: mc?.sync_stale ?? null,
    expire_at: mc?.expire_at ?? null,
    next_lot: mc?.next_lot ?? null,
    pre_open: mc?.pre_open ?? null,
    lots: mc?.lots || [],
    subscription: mc?.subscription || null,
    provider_online: false,
    warm_cards_count: 0,
    warm_cards: [],
    adoptable_sessions_count: 0,
    adoptable_sessions: [],
    grab_summary: {waiting: 0, submitting: 0, paused: 0, attention: 0},
    grab_attention: null,
    waiting: [],
    waiting_total: 0,
    member_stats: [{user: owner, role: "owner", cu_total: 0, running: ephHosts.filter(h => h.worker_up).length, queued: 0}],
  }];
}

/** 聚合侧边栏 Colab 入口红点数（余额过低、到期提醒、24h 内将耗尽、自动抢卡暂停或待核对实例）。 */
function colabNavAlerts() {
  const pools = colabPoolsList();
  const now = D.generated || Date.now() / 1000;
  let bad = 0;
  for (const p of pools) {
    if (p.grab_attention) bad += Math.max(1, Number(p.grab_attention.count) || 1);
    const bal = typeof p.balance === "number" && Number.isFinite(p.balance) ? p.balance : null;
    const rate = typeof p.rate === "number" && Number.isFinite(p.rate) && p.rate > 0 ? p.rate : null;
    if (bal !== null && (bal < 10 || (rate && (bal / rate) < 24))) bad += 1;
    const exp = colabExpireFor({expire_at: p.expire_at, lots: p.lots}, now);
    if (exp && (exp.level === "bad" || exp.level === "warn")) bad += 1;
  }
  return bad;
}

function colabIsShared(p) {
  return !!(p?.shared || (Array.isArray(p?.members) && p.members.length >= 2));
}

function colabHistState(p) {
  const pid = p.pool_id;
  const shared = colabIsShared(p);
  const defTab = shared ? "usage" : "cu";
  if (!COLAB_HIST_UI[pid]) COLAB_HIST_UI[pid] = {tab: defTab, range: "24h", focus: null};
  const st = COLAB_HIST_UI[pid];
  if (!shared && st.tab === "usage") st.tab = "cu";
  return st;
}
function colabHistClear(resetFocus = false) {
  for (const k of Object.keys(PHKG)) {
    if (k.startsWith("ch:")) delete PHKG[k];
  }
  if (resetFocus) {
    for (const st of Object.values(COLAB_HIST_UI)) st.focus = null;
  }
}
function colabSeriesData(pid, range) {
  const offline = D?._colab_series?.[pid]?.[range];
  if (offline) return {data: offline, busy: false, err: null};
  const e = COLAB_SER[`${pid}:${range}`];
  return e ? {data: e.data, busy: !!e.busy, err: e.err} : {data: null, busy: false, err: null};
}
function ensureColabSeries(pid, range, force = false) {
  if (D?._colab_series?.[pid]?.[range]) return;
  if (!LIVE) return;
  const key = `${pid}:${range}`, now = Date.now(), cur = COLAB_SER[key];
  if (!force && cur) {
    if (cur.busy) return;
    if (cur.data && now - cur.at < 60000) return;
    if (cur.err && now - cur.at < 15000) return;
  }
  const reqId = (cur?.reqId || 0) + 1;
  COLAB_SER[key] = {data: cur?.data || null, busy: true, err: null, at: now, reqId};
  const url = `api/colab/pools/${encodeURIComponent(pid)}/series?range=${encodeURIComponent(range)}`;
  api(url, {cache: "no-store"}).then(async r => {
    const j = await r.json().catch(() => ({}));
    if (COLAB_SER[key]?.reqId !== reqId) return;
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    COLAB_SER[key] = {data: j, busy: false, err: null, at: Date.now(), reqId};
    if (route().kind === "colab") render(false);
  }).catch(e => {
    if (COLAB_SER[key]?.reqId !== reqId) return;
    COLAB_SER[key] = {data: cur?.data || null, busy: false, err: e?.message || String(e), at: Date.now(), reqId};
    if (route().kind === "colab") render(false);
  });
}
function colabHistAct(act, pid, val) {
  const p = colabPoolsList().find(x => x.pool_id === pid);
  if (!p) return;
  const st = colabHistState(p);
  if (act === "tab") {
    if (!["usage", "cu", "gpu", "vram"].includes(val)) return;
    if (!colabIsShared(p) && val === "usage") return;
    st.tab = val;
  } else if (act === "range") {
    if (!["24h", "7d", "30d"].includes(val)) return;
    st.range = val;
    ensureColabSeries(pid, val);
  } else if (act === "focus") {
    st.focus = !val || st.focus === val ? null : val;
  } else if (act === "retry") {
    ensureColabSeries(pid, st.range, true);
  }
  render(false);
}

/** 格式化 Colab 池趋势时间轴刻度（24h 写时分，7d/30d 写月日）。 */
function colabHistTickFmt(t, range) {
  return range === "24h" ? tsHM(t) : tsMD(t);
}
function colabHistCovText(covered, total, range) {
  const stepTxt = range === "30d" ? "按日汇总" : range === "7d" ? "每 6 小时汇总" : "每小时汇总";
  const n = Math.max(0, Number(total) || 0), cov = Math.max(0, Math.min(n, Number(covered) || 0));
  if (!n || cov <= 0) return `${stepTxt} · 暂无记录`;
  return stepTxt;
}

/** Colab 池趋势图：多人成员占用堆叠/单成员独看（严格对齐 #1167 + #1162 SVG 双门禁）。 */
function colabHistUsageSvg(p, ser, st) {
  const PW = 500, PH = 160;
  const tsArr = Array.isArray(ser.ts) ? ser.ts : [];
  const n = tsArr.length;
  const rawMems = Array.isArray(ser.members) ? ser.members : [];
  const series = [];
  rawMems.forEach((m, idx) => {
    const vals = Array.isArray(m.cu) ? m.cu : [];
    const tot = Number(m.total_cu) || 0;
    if (tot <= 0 && !vals.some(v => v > 0)) return;
    const col = poolMemColor(m.label || m.key, idx);
    series.push({key: String(m.key || m.label), label: String(m.label || m.key), vals, tot, color: col});
  });
  const rngLbl = st.range === "30d" ? "近 30 天" : st.range === "7d" ? "近 7 天" : "近 24 小时";
  if (!n || !series.length) {
    if (st.focus) st.focus = null;
    return {
      svg: `<div class="ph-empty sm mut">${rngLbl}暂无成员 CU 消耗记录</div>`,
      foot: `<div class="ph-foot ph-foot-usage sm mut"><span class="ph-stat">${esc(colabHistCovText(ser.covered_buckets, n, st.range))}</span></div>`,
    };
  }
  const focused = st.focus ? series.find(sr => sr.key === st.focus) || null : null;
  if (st.focus && !focused) st.focus = null;
  const X = i => +(n > 1 ? PW * i / (n - 1) : PW / 2).toFixed(1);
  const xPct = i => +(n > 1 ? 100 * i / (n - 1) : 50).toFixed(2);
  const xTickIdxs = n <= 1 ? [0] : [0, Math.round((n - 1) * 0.25), Math.round((n - 1) * 0.5), Math.round((n - 1) * 0.75), n - 1];
  const xLabels = [...new Set(xTickIdxs)].map(ix => colabHistTickFmt(tsArr[ix], st.range));
  const bucketS = Number(ser.bucket_s || (st.range === "30d" ? 86400 : st.range === "7d" ? 21600 : 3600));
  const endCap = typeof ser.end === "number" && Number.isFinite(ser.end) ? ser.end : null;
  let yMax = 1, layersHtml = "", overlayHtml = "", grp = "", ariaLbl = "";
  if (focused) {
    const fVals = Array.from({length: n}, (_, i) => Math.max(0, Number(focused.vals[i]) || 0));
    yMax = poolHistNiceMax(Math.max(...fVals, 0), 0.2);
    const Y = v => +(PH * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(1);
    const yPct = v => +(100 * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(2);
    if (n === 1) {
      const yTop = Y(fVals[0]);
      layersHtml = `<rect x="0" y="${yTop}" width="${PW}" height="${Math.max(1, PH - yTop)}" fill="${focused.color}" fill-opacity="0.22" stroke="none"/>`;
      overlayHtml = `<i class="ph-solo" style="left:${xPct(0)}%;top:${yPct(fVals[0])}%;background:${focused.color}" aria-hidden="true"></i>`;
    } else {
      const pts = fVals.map((v, i) => `${X(i)},${Y(v)}`);
      layersHtml = `<path d="M${X(0)},${PH}L${pts.join("L")}L${X(n - 1)},${PH}Z" fill="${focused.color}" fill-opacity="0.22" stroke="none"/>`
        + `<path d="M${pts.join("L")}" fill="none" stroke="${focused.color}" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>`;
    }
    overlayHtml += `<i class="ph-dot" style="--dot-c:${focused.color}" hidden aria-hidden="true"></i>`;
    grp = `ch:${p.pool_id}:${st.range}:usage:${focused.key}`;
    ariaLbl = `${p.label} ${focused.label} CU 消耗趋势`;
    PHKG[grp] = {
      n, xOf: i => X(i), xPct: i => xPct(i), yPct: i => yPct(fVals[i]),
      at: i => {
        if (i < 0 || i >= n) return "";
        const head = poolHistRangeTip(tsArr[i], bucketS, st.range === "24h" ? "24h" : "7d", endCap);
        const v = fVals[i];
        return `${head}\n${v <= 0.005 ? `${focused.label}：该时段无消耗` : `${focused.label}：${g1(v)} CU`}\n${rngLbl}累计：${g1(focused.tot)} CU`;
      },
    };
  } else {
    const totals = new Array(n).fill(0);
    for (let i = 0; i < n; i++) {
      let s = 0;
      for (const sr of series) s += Math.max(0, Number(sr.vals[i]) || 0);
      totals[i] = s;
    }
    yMax = poolHistNiceMax(Math.max(...totals, 0), 1);
    const Y = v => +(PH * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(1);
    const acc = new Array(n).fill(0);
    const layers = [];
    for (const sr of series) {
      const base = acc.slice();
      for (let i = 0; i < n; i++) acc[i] += Math.max(0, Number(sr.vals[i]) || 0);
      if (n === 1) {
        const yTop = Y(acc[0]), yBot = Y(base[0]);
        layers.push(`<rect x="0" y="${yTop}" width="${PW}" height="${Math.max(1, yBot - yTop)}" fill="${sr.color}" fill-opacity="0.52" stroke="${sr.color}" stroke-width="1" vector-effect="non-scaling-stroke"/>`);
      } else {
        const topPts = acc.map((v, i) => `${X(i)},${Y(v)}`);
        const botPts = base.map((v, i) => `${X(i)},${Y(v)}`).reverse();
        layers.push(`<path d="M${topPts.join("L")}L${botPts.join("L")}Z" fill="${sr.color}" fill-opacity="0.42" stroke="none"/>`
          + `<path d="M${topPts.join("L")}" fill="none" stroke="${sr.color}" stroke-width="1.2" opacity="0.85" vector-effect="non-scaling-stroke"/>`);
      }
    }
    layersHtml = layers.join("");
    grp = `ch:${p.pool_id}:${st.range}:usage`;
    ariaLbl = `${p.label} 成员 CU 占用分布`;
    PHKG[grp] = {
      n, xOf: i => X(i), xPct: i => xPct(i), yPct: () => null,
      at: i => {
        if (i < 0 || i >= n) return "";
        const head = poolHistRangeTip(tsArr[i], bucketS, st.range === "24h" ? "24h" : "7d", endCap);
        const tot = totals[i];
        if (tot <= 0.005) return `${head}\n该时段无成员消耗记录`;
        const parts = series.map(sr => ({label: sr.label, v: Math.max(0, Number(sr.vals[i]) || 0)})).filter(x => x.v > 0.005).sort((a, b) => b.v - a.v);
        return `${head} · 合计 ${g1(tot)} CU\n${parts.map(x => `· ${x.label}：${g1(x.v)} CU`).join("\n")}`;
      },
    };
  }
  const Yg = v => +(PH * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(1);
  const yTicks = [yMax, +(yMax / 2).toFixed(1), 0];
  const yLabels = yTicks.map(v => `${Number.isInteger(v) ? v : g1(v)} CU`);
  const gridHtml = yTicks.map(v => `<line x1="0" x2="${PW}" y1="${Yg(v)}" y2="${Yg(v)}" stroke="var(--line)" stroke-dasharray="${v === 0 ? "" : "3 3"}" stroke-width="1" vector-effect="non-scaling-stroke"/>`).join("");
  const allBtn = focused
    ? `<button type="button" class="ph-leg-all" data-ch-focus="" data-cpid="${esc(p.pool_id)}">全部</button>`
    : "";
  const legItems = series.map(sr => {
    const isOn = !!(focused && focused.key === sr.key);
    const isDim = !!(focused && focused.key !== sr.key);
    return `<button type="button" class="ph-leg-btn${isOn ? " on" : ""}${isDim ? " dim" : ""}" aria-pressed="${isOn}" data-ch-focus="${esc(sr.key)}" data-cpid="${esc(p.pool_id)}"><i class="dot" style="background:${sr.color}"></i><span class="ph-leg-nm">${esc(sr.label)}</span><b class="num">${g1(sr.tot)}</b><span class="mut">CU</span></button>`;
  }).join("");
  const foot = `<div class="ph-foot ph-foot-usage sm"><div class="ph-leg-scroll" role="group" aria-label="成员图例筛选">${allBtn}${legItems}</div></div>`;
  const svgHtml = `<svg class="ph-svg" viewBox="0 0 ${PW} ${PH}" preserveAspectRatio="none" data-phg="${esc(grp)}" role="img" aria-label="${esc(ariaLbl)}">
    ${gridHtml}${layersHtml}
    <line class="ph-xh" x1="0" x2="0" y1="0" y2="${PH}" stroke="var(--muted)" stroke-width="1" stroke-dasharray="2 2" vector-effect="non-scaling-stroke" visibility="hidden"/>
  </svg>`;
  return {svg: poolHistChartHtml(yLabels, xLabels, svgHtml, overlayHtml), foot};
}

/** Colab 池单维折线图（CU 消耗 / GPU / 显存），严格遵守 #1162 SVG 双门禁与空段断线。 */
function colabHistLineSvg(p, ser, st) {
  const PW = 500, PH = 160;
  const tsArr = Array.isArray(ser.ts) ? ser.ts : [];
  const n = tsArr.length;
  const rngLbl = st.range === "30d" ? "近 30 天" : st.range === "7d" ? "近 7 天" : "近 24 小时";
  if (!n) return {svg: `<div class="ph-empty sm mut">暂无历史记录</div>`, foot: `<div class="ph-foot sm mut"><span class="ph-stat">暂无历史记录</span></div>`};
  const m = ser.metrics || {}, sum = ser.summary || {}, tab = st.tab;
  const rawVals = tab === "cu" ? (m.cu || []) : tab === "gpu" ? (m.gpu || []) : (m.vram_pct || []);
  const validVals = rawVals.filter(v => typeof v === "number" && Number.isFinite(v));
  if (!validVals.length) {
    return {
      svg: `<div class="ph-empty sm mut">${rngLbl}暂无该维度记录</div>`,
      foot: `<div class="ph-foot sm mut"><span class="ph-stat">${esc(colabHistCovText(ser.covered_buckets, n, st.range))}</span></div>`,
    };
  }
  const isPct = tab !== "cu";
  const rawMax = Math.max(...validVals);
  const yMax = isPct ? (rawMax > 100 ? poolHistNiceMax(rawMax, 100) : 100) : poolHistNiceMax(rawMax, 0.5);
  const stroke = tab === "cu" ? "var(--accent)" : tab === "gpu" ? "var(--ok)" : "#7F77DD";
  const X = i => +(n > 1 ? PW * i / (n - 1) : PW / 2).toFixed(1);
  const Y = v => +(PH * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(1);
  const xPct = i => +(n > 1 ? 100 * i / (n - 1) : 50).toFixed(2);
  const yPct = v => +(100 * (1 - Math.max(0, Math.min(yMax, v)) / yMax)).toFixed(2);
  const linePaths = [], areaPaths = [], soloDots = [];
  let segPts = [];
  const flushSeg = () => {
    if (!segPts.length) return;
    if (segPts.length === 1) {
      const [ix, vy] = segPts[0];
      soloDots.push(`<i class="ph-solo" style="left:${xPct(ix)}%;top:${yPct(vy)}%;background:${stroke}" aria-hidden="true"></i>`);
    } else {
      const pts = segPts.map(([ix, vy]) => `${X(ix)},${Y(vy)}`);
      linePaths.push(`M${pts.join("L")}`);
      areaPaths.push(`M${X(segPts[0][0])},${PH}L${pts.join("L")}L${X(segPts[segPts.length - 1][0])},${PH}Z`);
    }
    segPts = [];
  };
  for (let i = 0; i < n; i++) {
    const v = rawVals[i];
    if (typeof v === "number" && Number.isFinite(v)) segPts.push([i, v]);
    else flushSeg();
  }
  flushSeg();
  const yTicks = isPct && yMax === 100 ? [100, 50, 0] : [yMax, +(yMax / 2).toFixed(1), 0];
  const yLabels = yTicks.map(v => isPct ? `${v}%` : `${Number.isInteger(v) ? v : g1(v)} CU`);
  const gridHtml = yTicks.map(v => `<line x1="0" x2="${PW}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--line)" stroke-dasharray="${v === 0 ? "" : "3 3"}" stroke-width="1" vector-effect="non-scaling-stroke"/>`).join("");
  const xTickIdxs = n <= 1 ? [0] : [0, Math.round((n - 1) * 0.25), Math.round((n - 1) * 0.5), Math.round((n - 1) * 0.75), n - 1];
  const xLabels = [...new Set(xTickIdxs)].map(ix => colabHistTickFmt(tsArr[ix], st.range));
  const grp = `ch:${p.pool_id}:${st.range}:${tab}`;
  const bucketS = Number(ser.bucket_s || (st.range === "30d" ? 86400 : st.range === "7d" ? 21600 : 3600));
  const endCap = typeof ser.end === "number" && Number.isFinite(ser.end) ? ser.end : null;
  PHKG[grp] = {
    n, xOf: i => X(i), xPct: i => xPct(i),
    yPct: i => { const v = rawVals[i]; return typeof v === "number" && Number.isFinite(v) ? yPct(v) : null; },
    at: i => {
      if (i < 0 || i >= n) return "";
      const head = poolHistRangeTip(tsArr[i], bucketS, st.range === "24h" ? "24h" : "7d", endCap);
      const v = rawVals[i];
      if (v == null) return `${head}\n该时段无记录`;
      if (tab === "cu") return `${head}\nCU 消耗：${g1(v)} CU`;
      if (tab === "gpu") return `${head}\nGPU 利用率：${g1(v)}%`;
      return `${head}\n显存占用：${g1(v)}%`;
    },
  };
  let footL = "";
  if (tab === "cu" && sum.cu) {
    footL = `累计 <b class="num">${g1(sum.cu.total)}</b> CU${sum.cu.peak != null ? ` · 峰值 <b class="num">${g1(sum.cu.peak)}</b> CU` : ""}`;
  } else if (tab === "gpu" && sum.gpu?.avg != null) {
    footL = `均值 <b class="num">${g1(sum.gpu.avg)}%</b> · 峰值 <b class="num">${g1(sum.gpu.peak)}%</b>`;
  } else if (tab === "vram" && sum.vram?.avg_pct != null) {
    footL = `均值 <b class="num">${g1(sum.vram.avg_pct)}%</b> · 峰值 <b class="num">${g1(sum.vram.peak_pct)}%</b>`;
  }
  const foot = `<div class="ph-foot sm mut"><span class="ph-stat">${footL || "暂无汇总"}</span><span class="sp"></span><span class="ph-cov num">${esc(colabHistCovText(ser.covered_buckets, n, st.range))}</span></div>`;
  const svgHtml = `<svg class="ph-svg" viewBox="0 0 ${PW} ${PH}" preserveAspectRatio="none" data-phg="${esc(grp)}" role="img" aria-label="${esc(p.label)} 历史趋势">
    ${gridHtml}
    ${areaPaths.map(d => `<path d="${d}" fill="${stroke}" fill-opacity="0.16" stroke="none"/>`).join("")}
    ${linePaths.map(d => `<path d="${d}" fill="none" stroke="${stroke}" stroke-width="1.8" stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke"/>`).join("")}
    <line class="ph-xh" x1="0" x2="0" y1="0" y2="${PH}" stroke="var(--muted)" stroke-width="1" stroke-dasharray="2 2" vector-effect="non-scaling-stroke" visibility="hidden"/>
  </svg>`;
  const overlayHtml = `${soloDots.join("")}<i class="ph-dot" style="--dot-c:${stroke}" hidden aria-hidden="true"></i>`;
  return {svg: poolHistChartHtml(yLabels, xLabels, svgHtml, overlayHtml), foot};
}

/** 54:46 右栏趋势面板（切 Tab 零高度跳动：不放图表上方长文字占位副栏，口径收进顶栏 ? 微提示）。 */
function colabHistPanel(p) {
  const shared = colabIsShared(p);
  const st = colabHistState(p);
  ensureColabSeries(p.pool_id, st.range);
  const {data: ser, busy, err} = colabSeriesData(p.pool_id, st.range);
  const tabs = shared
    ? [["usage", "成员占用"], ["cu", "CU 消耗"], ["gpu", "GPU"], ["vram", "显存"]]
    : [["cu", "CU 消耗"], ["gpu", "GPU"], ["vram", "显存"]];
  const tabBtns = tabs.map(([k, lbl]) =>
    `<button type="button" class="ph-tab${st.tab === k ? " on" : ""}" role="tab" aria-selected="${st.tab === k}" data-ch-tab="${k}" data-cpid="${esc(p.pool_id)}">${lbl}</button>`
  ).join("");
  const rngBtns = [["24h", "24h"], ["7d", "7天"], ["30d", "30天"]].map(([k, lbl]) =>
    `<button type="button" class="ph-rng${st.range === k ? " on" : ""}" aria-pressed="${st.range === k}" data-ch-range="${k}" data-cpid="${esc(p.pool_id)}">${lbl}</button>`
  ).join("");
  let bodyHtml = "", footHtml = "", errNote = "";
  if (ser) {
    const out = st.tab === "usage" ? colabHistUsageSvg(p, ser, st) : colabHistLineSvg(p, ser, st);
    bodyHtml = `<div class="ph-svg-wrap${busy ? " is-busy" : ""}">${out.svg}</div>`;
    footHtml = out.foot;
    if (err) {
      errNote = `<div class="ph-err sm"><span>刷新失败（${esc(err)}），当前显示旧数据</span><button type="button" class="btn mini-btn" data-ch-retry="1" data-cpid="${esc(p.pool_id)}">重试</button></div>`;
    }
  } else {
    const emptyMsg = busy ? "历史趋势加载中…"
      : err ? `历史趋势加载失败（${esc(err)}）<button type="button" class="btn mini-btn" style="margin-left:6px" data-ch-retry="1" data-cpid="${esc(p.pool_id)}">重试</button>`
      : (LIVE ? "正在准备历史趋势…" : "离线预览未包含该时间窗数据");
    bodyHtml = `<div class="ph-svg-wrap"><div class="ph-empty sm mut">${emptyMsg}</div></div>`;
    footHtml = `<div class="ph-foot sm mut"><span class="ph-stat">${busy ? "正在加载…" : ""}</span></div>`;
  }
  return `<div class="pool-hist-panel colab-hist-panel" data-ch-pool="${esc(p.pool_id)}">
    <div class="ph-hd">
      <div class="ph-tabs" role="tablist" aria-label="Colab 历史趋势维度">${tabBtns}</div>
      <span class="sp"></span>
      ${helpTip("colab_usage")}
      <div class="ph-rngs" role="group" aria-label="历史时间范围">${rngBtns}</div>
    </div>
    ${errNote}${bodyHtml}${footHtml}
  </div>`;
}

/** 找出属于该 Colab 池的在线临时主机（D.hosts 中 colab_pool 匹配或单人池本人在线 Colab 主机）。 */
function colabPoolLiveHosts(p, hostsById) {
  const out = [], seen = new Set();
  const warmHids = new Set((p.warm_cards || []).map(w => w.host_id).filter(Boolean));
  for (const h of D.hosts || []) {
    if (!isEphemeralHost(h)) continue;
    const matchPool = h.colab_pool === p.pool_id || warmHids.has(h.id) || (!h.colab_pool && !colabIsShared(p) && (h.kind === "colab" || !h.kind));
    if (!matchPool || seen.has(h.id)) continue;
    seen.add(h.id);
    out.push(h);
  }
  for (const wc of p.warm_cards || []) {
    if (wc.host_id && hostsById.has(wc.host_id) && !seen.has(wc.host_id)) {
      seen.add(wc.host_id);
      out.push(hostsById.get(wc.host_id));
    }
  }
  return out;
}

/** 54:46 左栏上方 .pm-sec（单人池精简态势；多人池每人一行 CU 占比条与占卡/排队，不限人数）。 */
function colabMemberSec(p, liveHosts) {
  const shared = colabIsShared(p);
  const stats = Array.isArray(p.member_stats) && p.member_stats.length
    ? p.member_stats
    : (p.members || [p.owner]).map(u => ({user: u, role: u === p.owner ? "owner" : "member", cu_total: 0, running: 0, queued: 0}));
  if (!shared) {
    const runN = liveHosts.reduce((a, h) => a + jobsOf(h).length, 0) || p.job_counts?.running || 0;
    const qN = p.waiting_total ?? p.job_counts?.queued ?? 0;
    const cuTot = Number(p.cu_summary?.total_cu || 0);
    const provTxt = p.provider_online ? "本机供给端在线" : "本机供给端未连入";
    return `<div class="pm-sec colab-solo-sec">
      <div class="pm-hd"><span class="sub" style="margin:0">单人池态势</span><span class="sp"></span><span class="badge ${p.provider_online ? "b-ok" : "b-mute"}">${provTxt}</span></div>
      <div class="colab-solo-grid sm">
        <div class="colab-solo-cell"><span class="mut">在线槽位</span><b class="num">${liveHosts.length} / ${p.max_concurrent || 1}</b></div>
        <div class="colab-solo-cell"><span class="mut">运行 / 排队</span><b class="num">${runN} / ${qN}</b></div>
        <div class="colab-solo-cell"><span class="mut">累计拆分 CU</span><b class="num">${g1(cuTot)}</b></div>
      </div>
    </div>`;
  }
  const totCu = stats.reduce((a, x) => a + (Number(x.cu_total) || 0), 0);
  const rows = stats.map((m, idx) => {
    const cu = Number(m.cu_total) || 0;
    const sharePct = totCu > 0 ? Math.round(100 * cu / totCu) : 0;
    const col = poolMemColor(m.user, idx);
    const roleTag = m.role === "owner" ? `<span class="badge b-mute tag-sm">池主</span>` : "";
    const bar = segBar([{w: totCu > 0 ? Math.max(cu > 0 ? 3 : 0, 100 * cu / totCu) : 0, bg: col}], {cls: "bar xs pm-bar"});
    const actTxt = [m.running ? `占 ${m.running} 卡` : "", m.queued ? `排 ${m.queued}` : ""].filter(Boolean).join(" · ") || "空闲";
    return `<div class="pm-row">
      <span class="pm-nm"><i class="dot" style="background:${col}"></i><b>${esc(m.user)}</b>${roleTag}</span>
      <span class="pm-b">${bar}</span>
      <span class="pm-v sm num nw">${g1(cu)} CU${totCu > 0 ? ` (${sharePct}%)` : ""}</span>
      <span class="pm-st sm mut nw">${esc(actTxt)}</span>
    </div>`;
  }).join("");
  return `<div class="pm-sec">
    <div class="pm-hd"><span class="sub" style="margin:0">成员用量（${stats.length} 人共享）</span><span class="sp"></span><span class="sm mut num">合计 ${g1(totCu)} CU</span></div>
    <div class="pm-list">${rows}</div>
  </div>`;
}

/** 54:46 左栏下方 3 行紧凑水位（显存 / 内存 / CU 额度与 90 天批次，0 实例时干净提示无空烧风险）。 */
function colabCompactResBars(p, liveHosts, now) {
  let vUsed = 0, vTot = 0, mUsed = 0, mTot = 0;
  for (const h of liveHosts) {
    for (const g of h.status?.info?.gpus || []) {
      vUsed += Number(g.used || 0);
      vTot += Number(g.total || 0);
    }
    const mem = h.status?.info?.mem;
    if (mem && mem.total > 0) {
      mUsed += Number(mem.used || 0);
      mTot += Number(mem.total || 0);
    }
  }
  const hasInst = liveHosts.length > 0;
  const vPct = vTot > 0 ? Math.min(100, Math.round(100 * vUsed / vTot)) : 0;
  const mPct = mTot > 0 ? Math.min(100, Math.round(100 * mUsed / mTot)) : 0;
  const bal = typeof p.balance === "number" && Number.isFinite(p.balance) ? p.balance : null;
  const rate = typeof p.rate === "number" && Number.isFinite(p.rate) && p.rate > 0 ? p.rate : null;
  const lots = Array.isArray(p.lots) ? p.lots : [];
  const nextLot = lots[0] || null;
  const cuCap = Math.max(bal || 0, Number(p.subscription?.monthly_cu || 100), 100);
  const cuPct = bal != null ? Math.min(100, Math.round(100 * bal / cuCap)) : 0;
  const cuLow = bal != null && (bal < 10 || (rate && bal / rate < 24));
  const cuVal = bal != null
    ? `${g1(bal)} CU${rate ? ` · ${g1(rate)}/h` : ""}${nextLot?.exp_date ? ` · 最近到期 ${nextLot.exp_date}` : ""}`
    : "未同步（运行 labmon colab sync）";
  const vRow = hasInst && vTot > 0
    ? `<div class="pres-row"><span class="pres-lbl">显存</span>${segBar([{w: vPct, bg: "#7F77DD"}], {cls: "bar xs pres-bar"})}<span class="pres-val sm num nw">${mb2g(vUsed)}/${mb2g(vTot)} G</span></div>`
    : `<div class="pres-row"><span class="pres-lbl">显存</span><span class="sm mut">当前无在线实例（无空烧风险）</span></div>`;
  const mRow = hasInst && mTot > 0
    ? `<div class="pres-row"><span class="pres-lbl">内存</span>${segBar([{w: mPct, bg: "var(--warn)"}], {cls: "bar xs pres-bar"})}<span class="pres-val sm num nw">${g1(mUsed)}/${g1(mTot)} G</span></div>`
    : `<div class="pres-row"><span class="pres-lbl">内存</span><span class="sm mut">${hasInst ? "等待实例上报内存" : "0 实例 · 无待机扣费"}</span></div>`;
  const cuRow = `<div class="pres-row"><span class="pres-lbl">CU 额度</span>${bal != null ? segBar([{w: cuPct, bg: cuLow ? "var(--bad)" : "var(--ok)"}], {cls: "bar xs pres-bar"}) : ""}<span class="pres-val sm num nw${cuLow ? " bad" : ""}">${esc(cuVal)}</span></div>`;
  return `<div class="pool-res-box"><div class="pres-hd"><span class="sub" style="margin:0">实时水位与额度</span><span class="sp"></span>${p.updated ? `<span class="sm mut">同步于 ${esc(tsNear(p.updated))}</span>` : ""}</div><div class="pres-rows">${vRow}${mRow}${cuRow}</div></div>`;
}

/** Colab 池底部第 2 块：复用 .pool-racks-fold + .pracks 机架卡展示在线实例与可收编手工会话。 */
function colabRacksSec(p, liveHosts, now) {
  const warmByHost = new Map();
  for (const wc of p.warm_cards || []) {
    if (wc.host_id) warmByHost.set(wc.host_id, wc);
  }
  const cards = [];
  for (const h of liveHosts) {
    const wc = warmByHost.get(h.id) || null;
    const reuseN = Number(wc?.reuse_count || h.reuse_count || 0);
    const js = jobsOf(h);
    const curJ = js[0] || null;
    const gpus = h.status?.info?.gpus || [];
    const mem = h.status?.info?.mem;
    const cpu = h.status?.info?.cpu;
    const specTxt = [wc?.accel || h.accel || h.spec || (gpus[0]?.name ? gpuModelSummary([gpus[0].name]) : "Colab"), (wc?.high_mem || h.high_mem) ? "高内存" : ""].filter(Boolean).join(" · ");
    const reuseBadge = reuseN > 1 ? `<span class="badge b-ok tag-sm num">⚡ 连跑 ${reuseN} 单</span>` : "";
    const phaseBadge = typeof ephemeralPhaseBadge === "function" ? ephemeralPhaseBadge(h) : "";
    const stBadge = wc?.kill_stage
      ? `<span class="badge b-warn tag-sm">${esc(colabKillStageLabel(wc.kill_stage))}</span>`
      : phaseBadge
      ? phaseBadge
      : wc?.state === "warm_idle"
      ? `<span class="badge b-ok tag-sm">热卡待命</span>`
      : curJ ? `<span class="badge b-acc tag-sm">运行中</span>`
      : `<span class="badge b-mute tag-sm">在线</span>`;
    const slotHtml = gpus.length
      ? `<div class="pslots c2">${gpus.map((g, i) => {
          const uPct = g.util != null ? Math.max(0, Math.min(100, Number(g.util))) : 0;
          const vPct = g.total > 0 ? Math.max(0, Math.min(100, 100 * Number(g.used || 0) / Number(g.total))) : 0;
          const lbl = curJ ? `${curJ.project || ""}/${curJ.name || "任务"}` : "空闲";
          const bg = curJ ? color(curJ.project) : "var(--ok)";
          return `<div class="pslot ${curJ ? "run" : "free"}"${curJ ? ` style="--sc:${bg}"` : ""}>
            <div class="ps-top"><span class="ps-id num">#${i}</span><span class="ps-nm">${esc(lbl)}</span></div>
            <div class="ps-bars">
              <div class="ps-brow"><span class="ps-blbl">算</span>${segBar([{w: uPct, bg}], {cls: "bar ps-bar ps-bar-u"})}<span class="ps-bval num">${g.util != null ? `${Math.round(uPct)}%` : "—"}</span></div>
              <div class="ps-brow"><span class="ps-blbl">存</span>${segBar([{w: vPct, bg, op: 0.52}], {cls: "bar ps-bar"})}<span class="ps-bval num">${g.total ? `${Math.round((g.used || 0) / 1024)}/${Math.round(g.total / 1024)}G` : "—"}</span></div>
            </div>
          </div>`;
        }).join("")}</div>`
      : `<div class="prc-empty sm mut">${curJ ? `运行中：${esc(curJ.name)}` : "纯 CPU 实例 · 在线"}</div>`;
    const resRows = [];
    if (cpu && cpu.total > 0) {
      const cPct = cpu.used != null ? Math.min(100, 100 * cpu.used / cpu.total) : 0;
      resRows.push(`<div class="prc-cpu-row"><span class="prc-cpu-lbl">CPU</span>${segBar([{w: cPct, bg: "var(--ok)"}], {cls: "bar prc-cpu-bar"})}<span class="prc-cpu-val num">${cpu.used != null ? g1(cpu.used) : "—"}/${g1(cpu.total)} 核</span></div>`);
    }
    if (mem && mem.total > 0) {
      const mPct = Math.min(100, 100 * (mem.used || 0) / mem.total);
      resRows.push(`<div class="prc-cpu-row"><span class="prc-cpu-lbl">内存</span>${segBar([{w: mPct, bg: "var(--warn)"}], {cls: "bar prc-cpu-bar"})}<span class="prc-cpu-val num">${g1(mem.used || 0)}/${g1(mem.total)} G</span></div>`);
    }
    const qProj = wc?.current_project || curJ?.project || h.project || "";
    const qJobs = wc?.current_jobs || curJ?.queue || "colab.txt";
    const qJob = wc?.current_job || curJ?.name || "";
    const qAid = wc?.attempt_id || curJ?.attempt_id || "";
    const ltBtn = qProj && qJob ? logTailBtn({project: qProj, host: p.pool_id, jobs: qJobs, job: qJob, attempt_id: qAid, artifact_dir: curJ?.artifact_dir || ""}) : "";
    const canCtl = LIVE && (p.is_owner || !wc?.current_user || String(wc.current_user).toLowerCase() === String(ME?.name || "").toLowerCase());
    const stopKeepBtn = canCtl && qProj && qJob
      ? `<button type="button" class="btn mini-btn" data-cp-act="kill-keep" data-cpid="${esc(p.pool_id)}" data-proj="${esc(qProj)}" data-jobs="${esc(qJobs)}" data-job="${esc(qJob)}">停单保卡</button>` : "";
    const relBtn = canCtl
      ? `<button type="button" class="btn mini-btn dz" data-cp-act="release" data-cpid="${esc(p.pool_id)}" data-hid="${esc(h.id)}" data-proj="${esc(qProj)}" data-jobs="${esc(qJobs)}" data-job="${esc(qJob)}">释卡</button>` : "";
    cards.push(`<div class="prc">
      <div class="prc-hd"><span class="cdot" style="background:${hostDot(h)}"></span><b class="prc-nm">${esc(h.label || h.id)}</b><span class="prc-sp num">${esc(specTxt)}</span><span class="sp"></span>${reuseBadge}${stBadge}</div>
      ${slotHtml}
      ${resRows.length ? `<div class="prc-cpu">${resRows.join("")}</div>` : ""}
      <div class="prc-ft"><span class="sm mut">${esc(wc?.current_user ? `使用人：${wc.current_user}` : h.id)}</span><span class="prc-acts">${ltBtn}${stopKeepBtn}${relBtn}</span></div>
    </div>`);
  }
  for (const s of p.adoptable_sessions || []) {
    const specTxt = [s.accel || "GPU", s.high_mem ? "高内存" : ""].filter(Boolean).join(" · ");
    const adoptBtn = LIVE
      ? `<button type="button" class="btn mini-btn pri" data-cp-act="adopt" data-cpid="${esc(p.pool_id)}" data-sname="${esc(s.name)}" data-hid="${esc(s.host_id || "")}" data-iid="${esc(s.instance_id || "")}">收编</button>`
      : "";
    cards.push(`<div class="prc">
      <div class="prc-hd"><span class="cdot" style="background:var(--muted)"></span><b class="prc-nm">${esc(s.name)}</b><span class="prc-sp num">${esc(specTxt)}</span><span class="sp"></span><span class="badge b-mute tag-sm">手工会话</span></div>
      <div class="pslots c2"><div class="pslot ext"><div class="ps-top"><span class="ps-id num">#1</span><span class="ps-nm">外部</span></div><div class="ps-hsub sm mut">手动开启的 Colab 会话，可一键收编入池复用</div></div></div>
      <div class="prc-ft"><span class="sm mut">未纳管外部会话</span><span class="prc-acts">${adoptBtn}</span></div>
    </div>`);
  }
  const fKey = `colab-racks:${p.pool_id}`;
  const isOpen = COLAB_FOLDS.has(fKey) || cards.length > 0;
  const body = cards.length
    ? `<div class="pracks">${cards.join("")}</div>`
    : `<div class="empty">当前没有在线 Colab 实例；向 <code>${esc(p.pool_id)}</code> 提交任务后会自动按需申请并在空闲超时后释放。</div>`;
  const sumTxt = `在线 ${liveHosts.length} 台${(p.adoptable_sessions || []).length ? ` · 可收编 ${p.adoptable_sessions.length} 台` : ""}`;
  return `<details class="dfold pool-racks-fold" data-cfold="${esc(fKey)}"${isOpen ? " open" : ""}>
    <summary><b>在线 Colab 实例</b><span class="sm mut num">${esc(sumTxt)}</span><span class="sp"></span><span class="pool-fold-hint sm mut nw">展开/收起</span></summary>
    <div class="pool-racks-body">${body}</div>
  </details>`;
}

function colabKillStageLabel(stage) {
  const m = {accepted: "已受理停止", exited: "任务已退出", cleaned: "卡已清空待命", released: "已释卡"};
  return m[String(stage || "")] || String(stage || "停止中");
}

/** 底部第 3 块之二：默认折叠「CU 额度批次与扣费明细」（90 天 FIFO 批次 + 多人共享池按笔拆账表）。 */
function colabCuFoldSec(p, now) {
  const lots = Array.isArray(p.lots) ? p.lots : [];
  const lotsHtml = lots.length ? colabLotsHtml({lots}, now) : `<div class="sm mut">暂无 90 天有效期批次记录；同步余额或填写月度订阅后自动展示。</div>`;
  const ledger = p.cu_summary || {};
  const rows = Array.isArray(ledger.rows) ? ledger.rows : [];
  const kindLabel = k => ({pool_job: "池任务", pool_idle: "热卡待命", personal: "池主自用", external: "手工外部"})[k] || k || "—";
  let tblHtml = "";
  if (rows.length) {
    const trs = rows.slice(0, 30).map(r => `<tr>
      <td class="sm nw num">${tsNear(r.t1 || r.t0)}</td>
      <td class="sm nw"><b>${esc(r.user || "—")}</b></td>
      <td class="sm">${r.project ? `<b>${esc(r.project)}</b>` : "—"}${r.job_name ? ` / <span class="mono">${esc(r.job_name)}</span>` : ""}</td>
      <td class="sm nw"><span class="badge b-mute tag-sm">${esc(kindLabel(r.kind))}</span></td>
      <td class="r sm num nw">${g1(r.cu)} CU</td>
    </tr>`).join("");
    tblHtml = `<div class="sub" style="margin-top:10px">${colabIsShared(p) ? "按人按笔自动拆账明细" : "近期 CU 扣费明细"}（估算汇总 ${g1(ledger.total_cu || 0)} CU）</div>
      <div class="scroll"><table class="dku"><tr><th>结算时间</th><th>成员</th><th>项目 / 任务</th><th>类型</th><th class="r">分摊 CU</th></tr>${trs}</table></div>`;
  } else {
    tblHtml = `<div class="sm mut" style="margin-top:8px">暂无已结算的 CU 拆账记录。</div>`;
  }
  const fKey = `colab-cu:${p.pool_id}`;
  const isOpen = COLAB_FOLDS.has(fKey);
  const sumNote = `${lots.length ? `${lots.length} 个有效批次` : "无批次"}${rows.length ? ` · 近期 ${rows.length} 笔` : ""}`;
  return `<details class="dfold colab-cu-fold" data-cfold="${esc(fKey)}"${isOpen ? " open" : ""}>
    <summary><b>CU 额度批次与扣费明细</b><span class="sm mut num">${esc(sumNote)}</span><span class="sp"></span><span class="pool-fold-hint sm mut nw">展开/收起</span></summary>
    <div class="colab-cu-body">${lotsHtml}${tblHtml}</div>
  </details>`;
}

/** 渲染 Colab 池排队与抢卡中区块（复用 waitingTable 并附加置顶 / 取消 / 尾日志动作）。 */
function colabQueueSec(p, hostsById) {
  const items = Array.isArray(p.waiting) ? p.waiting : [];
  const total = p.waiting_total ?? items.length;
  if (!items.length) {
    return `<div class="pq-empty sm mut">当前无排队任务 · 可向 <code>${esc(p.pool_id)}</code> 提交实验清单，池内自动按需申请并复用热卡</div>`;
  }
  const qRows = items.map(it => ({
    ...it,
    h: it.host ? (hostsById.get(it.host) || {id: it.host, label: it.host}) : {id: p.pool_id, label: p.label},
    pool_id: p.pool_id,
    pool_label: p.label,
    colab_actions: true,
    is_pool_owner: !!p.is_owner,
  }));
  const qMeta = total > items.length ? {truncatedPools: [{id: p.pool_id, label: p.label, shown: items.length, total}]} : null;
  const launchingN = items.filter(x => x.status === "launching").length;
  const cntTxt = launchingN ? `共 ${total}（申请中 ${launchingN}）` : `共 ${total}`;
  return `<div class="pq-sec">
    <div class="pq-hd"><span class="sub" style="margin:0">排队与申请中</span><span class="badge b-mute pq-cnt num">${esc(cntTxt)}</span></div>
    ${waitingTable(qRows, false, {fold: true, limit: 5, keyPrefix: "cpq:" + p.pool_id, flat: true, poolRank: true, waitMeta: qMeta, colabActions: true})}
  </div>`;
}

/** 单张 Colab 池主卡（1:1 复刻新版算力池 .card.pool-card）。 */
function colabPoolCard(p, hostsById, now) {
  const shared = colabIsShared(p);
  const liveHosts = colabPoolLiveHosts(p, hostsById);
  const maxC = Math.max(1, Number(p.max_concurrent || 1));
  const runSlots = liveHosts.filter(h => jobsOf(h).length > 0).length;
  const warmIdleSlots = Math.max(0, liveHosts.length - runSlots);
  const grabSub = Number(p.grab_summary?.submitting || 0);
  const extCnt = (p.adoptable_sessions || []).length;
  const barDenom = Math.max(maxC, runSlots + warmIdleSlots + grabSub + extCnt, 1);
  const segs = [];
  if (runSlots > 0) segs.push({w: 100 * runSlots / barDenom, bg: "var(--accent)", tip: `运行中：${runSlots} 个槽位`});
  if (warmIdleSlots > 0) segs.push({w: 100 * warmIdleSlots / barDenom, bg: "var(--ok)", op: 0.65, tip: `热卡待命：${warmIdleSlots} 台`});
  if (grabSub > 0) segs.push({w: 100 * grabSub / barDenom, bg: "var(--warn)", tip: `正在申请实例：${grabSub}`});
  if (extCnt > 0) segs.push({w: 100 * extCnt / barDenom, bg: "var(--muted)", cls: "hatch", tip: `外部手工会话：${extCnt} 台（可一键收编）`});
  const slimBarHtml = `<div class="pool-slim-bar">${segBar(segs, {cls: "bar sm"})}</div>`;

  const modeTag = shared
    ? `<span class="badge b-acc">多人共享 · ${p.members.length} 人</span>`
    : `<span class="badge b-mute">单人池</span>`;
  const gpuOrder = Array.isArray(p.gpu_order) && p.gpu_order.length ? p.gpu_order.join(" → ") : "默认 GPU 顺位";
  const gpuChip = `<span class="badge b-mute tag-sm">${esc(gpuOrder)}${p.high_mem ? " · 高内存" : ""}</span>`;
  const stale = colabSyncStale({updated: p.updated, sync_stale: p.sync_stale, rate: p.rate, active: p.active});
  const balTxt = p.balance != null ? `剩 ${g1(p.balance)} CU` : "未同步 CU";
  const rateTxt = !stale && p.rate != null && p.rate > 0 ? ` · ${g1(p.rate)}/h` : (stale ? " · 数据已过时" : "");
  const topRightStat = `${balTxt}${rateTxt} · 槽位 ${liveHosts.length}/${maxC}`;
  const editBtn = `<button type="button" class="btn mini-btn" data-drw="${esc(DH.colabEdit(p.pool_id))}">${p.is_owner ? "编辑" : "池详情"}</button>`;

  const exp = colabExpireFor({expire_at: p.expire_at, lots: p.lots, next_lot: p.next_lot, pre_open: p.pre_open}, now);
  const subParts = [];
  if (shared) subParts.push(`成员：${p.members.map(esc).join("、")}`);
  subParts.push(p.provider_online ? "本机供给端在线" : "本机供给端未连入");
  if (stale) subParts.push(`数据已过时 · 运行 <code>labmon colab sync</code> 刷新`);
  if (exp) subParts.push(`<span class="colab-exp-${esc(exp.level || "ok")}">${esc(exp.text)}</span>`);
  const subHtml = `<div class="pool-top-sub sm mut">${subParts.join(" · ")}</div>`;

  // 仅在自动抢卡暂停或存在待核对实例时浮出 1 条 lanbar 提示条，正常态零主屏干扰
  const att = p.grab_attention;
  const attBar = att
    ? `<div class="lanbar${att.tripped ? " bad" : ""} colab-att-bar"><b>${esc(att.title)}</b><span>${esc(att.msg)}</span><span class="sp"></span><button type="button" class="btn mini-btn pri" data-drw="${esc(DH.colabGrab(p.pool_id))}">查看与恢复</button></div>`
    : "";

  const leftBodyHtml = colabMemberSec(p, liveHosts) + colabCompactResBars(p, liveHosts, now);
  const rightHistHtml = colabHistPanel(p);
  const bottomHtml = colabQueueSec(p, hostsById)
    + colabRacksSec(p, liveHosts, now)
    + colabPoolDriveSec(p, {fold: true})
    + colabCuFoldSec(p, now);

  return `<div class="card pool-card colab-pool-card" data-colab-pool="${esc(p.pool_id)}">
    ${attBar}
    <div class="pool-top">
      <div class="chd wrap pool-top-hd">
        <b>${esc(p.label)}</b><code class="sm">${esc(p.pool_id)}</code>${modeTag}${helpTip("colab_cu")}${gpuChip}
        <span class="sp"></span>
        <span class="sm mut num">${esc(topRightStat)}</span>${editBtn}
      </div>
      ${subHtml}
      ${slimBarHtml}
    </div>
    <div class="pool-ws-grid">
      <div class="pool-ws-left">${leftBodyHtml}</div>
      <div class="pool-ws-right">${rightHistHtml}</div>
    </div>
    <div class="pool-bottom">${bottomHtml}</div>
  </div>`;
}

/** 顶层一级页 #/colab（单池直出主卡；多池复用 .pool-multi-bar 汇总条 + 垂直堆叠同款卡片）。 */
function colabPage() {
  colabHistClear();
  const pools = colabPoolsList();
  const now = D.generated || Date.now() / 1000;
  const hostsById = new Map((D.hosts || []).map(h => [h.id, h]));
  const msg = CMSG ? `<div class="rn-state" style="margin-bottom:12px">${esc(CMSG)}</div>` : "";
  if (!pools.length) {
    const owner = ME?.name || "me";
    const initBtn = LIVE && ME ? `<button type="button" class="btn pri mini-btn" data-drw="${esc(DH.colabEdit(`colab:${owner}`))}">配置个人 Colab 池</button>` : "";
    return msg + `<section class="card"><div class="chd wrap"><b>Colab 算力池</b>${helpTip("colab_cu")}<span class="sp"></span>${initBtn}</div>
      <div class="rn-note">还没有同步个人 Colab 额度或加入任何共享 Colab 池。在本机运行 <code>labmon colab sync</code> 同步 CU 余额与 Drive 空间，或点击右上角配置个人 Colab 池。</div></section>`;
  }
  let s = msg;
  if (pools.length > 1) {
    const totSlots = pools.reduce((a, p) => a + colabPoolLiveHosts(p, hostsById).length, 0);
    const totMax = pools.reduce((a, p) => a + (p.max_concurrent || 1), 0);
    const totQ = pools.reduce((a, p) => a + (p.waiting_total ?? p.job_counts?.queued ?? 0), 0);
    const totBal = pools.reduce((a, p) => a + (typeof p.balance === "number" ? p.balance : 0), 0);
    s += `<div class="pool-multi-bar sm num"><b>共 ${pools.length} 个 Colab 池</b><span class="mut">·</span><span>在线槽位 <b>${totSlots}/${totMax}</b></span><span class="mut">·</span><span>排队 <b>${totQ}</b></span><span class="mut">·</span><span>余额合计 <b>${g1(totBal)} CU</b></span></div>`;
  }
  for (const p of pools) s += colabPoolCard(p, hostsById, now);
  return s;
}

/* ---------- 工作台全站统一「任务实时尾日志」右侧抽屉（#/log-tail?...） ---------- */
let WLT = null; // {key, q, loading, data, err, autoScroll, fetchedAt, reqId}
function logTailLeave() { WLT = null; }
function logTailOpenHash(q) {
  const n = logTailNorm(q);
  const p = new URLSearchParams();
  if (n.project) p.set("project", n.project);
  if (n.host) p.set("host", n.host);
  if (n.jobs) p.set("jobs", n.jobs);
  if (n.job) p.set("job", n.job);
  if (n.attempt_id) p.set("attempt_id", n.attempt_id);
  if (n.root) p.set("root", n.root);
  if (n.artifact_dir) p.set("artifact_dir", n.artifact_dir);
  return DH.logtail(p.toString());
}
async function logTailRefreshWork() {
  if (!WLT) return;
  const st = WLT, rid = ++st.reqId;
  st.loading = true;
  st.err = null;
  render(false);
  try {
    const res = await logTailFetch(st.q, {apiPrefix: ""});
    if (WLT !== st || st.reqId !== rid) return;
    st.loading = false;
    st.fetchedAt = Date.now() / 1000;
    if (res.ok) {
      st.data = res;
      st.err = null;
    } else {
      st.data = res.offline ? {offline: true, artifact_dir: res.artifact_dir || st.q.artifact_dir || "", note: res.error} : null;
      st.err = res.error || "读取尾日志失败";
    }
  } catch (e) {
    if (WLT !== st || st.reqId !== rid) return;
    st.loading = false;
    st.err = e?.message || String(e);
  }
  render(false);
  if (st.autoScroll) {
    const pre = document.getElementById("logtail-pre");
    if (pre) pre.scrollTop = pre.scrollHeight;
  }
}
function logTailDrawer(rawQuery) {
  const qs = Object.fromEntries(new URLSearchParams(rawQuery || ""));
  const q = logTailNorm(qs);
  const key = logTailKey(q);
  if (!WLT || WLT.key !== key) {
    WLT = {key, q, loading: true, data: null, err: null, autoScroll: true, fetchedAt: null, reqId: 0};
    Promise.resolve().then(() => { if (WLT?.key === key) logTailRefreshWork(); });
  }
  const sub = `${q.project || "项目"} · ${q.host || "算力"}`;
  return dHead(`<span class="fav">${icon("list")}</span>`, `任务尾日志 · ${esc(q.job || "—")}`, esc(sub))
    + `<div class="db"><section class="card">${logTailRenderBody(WLT)}</section></div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>关闭</button></div></footer>`;
}

/* ---------- 「编辑 Colab 池」右侧抽屉（#/colab/edit/<pool_id>，复刻 poolDrawer 风格） ---------- */
let CED = null; // {pid, visit, busy, err, note, advOpen, pickQ, form, origMembers, tokenOnce, hostView, hostLoading}
function colabEditLeave() { CED = null; }
function colabEditInit(pid) {
  const p = colabPoolsList().find(x => x.pool_id === pid) || {
    pool_id: pid, owner: pid.replace(/^colab:/, ""), label: `${pid.replace(/^colab:/, "")} 的 Colab 池`,
    members: [pid.replace(/^colab:/, "")], is_owner: true, max_concurrent: 1, gpu_order: ["A100", "L4", "T4"],
    high_mem: false, default_timeout_min: 360, default_max_cu: null, idle_release_s: 300, require_drive_sync: false,
    subscription: null, expire_at: null, provider_online: false, provider_info: null,
  };
  const ownerLow = String(p.owner || "").toLowerCase();
  const extraMems = (p.members || []).filter(m => String(m).toLowerCase() !== ownerLow);
  const sub = p.subscription || {};
  CED = {
    pid,
    visit: Date.now(),
    busy: false,
    err: null,
    note: null,
    advOpen: false,
    pickQ: "",
    tokenOnce: null,
    hostView: null,
    hostLoading: false,
    origMembers: [...extraMems],
    form: {
      label: p.label || "",
      max_concurrent: Number(p.max_concurrent || 1),
      gpu_order: Array.isArray(p.gpu_order) && p.gpu_order.length ? [...p.gpu_order] : ["A100", "L4", "T4"],
      high_mem: !!p.high_mem,
      default_timeout_min: Number(p.default_timeout_min || 360),
      default_max_cu: p.default_max_cu != null ? String(p.default_max_cu) : "",
      idle_release_s: Number(p.idle_release_s ?? 300),
      require_drive_sync: !!p.require_drive_sync,
      members: [...extraMems],
      expire_at: p.expire_at || "",
      sub_grant_day: sub.grant_day != null ? String(sub.grant_day) : "",
      sub_monthly_cu: sub.monthly_cu != null ? String(sub.monthly_cu) : "",
      sub_start_date: sub.start_date || "",
    },
  };
  if (LIVE && p.is_owner) extCandsNeed();
  if (LIVE) colabLoadHostView(pid);
}
async function colabLoadHostView(pid) {
  const st = CED && CED.pid === pid ? CED : null;
  if (st) st.hostLoading = true;
  try {
    const r = await api(`api/colab/pools/${encodeURIComponent(pid)}/host`, {cache: "no-store"});
    const j = await r.json().catch(() => ({}));
    if (r.ok && CED && CED.pid === pid) CED.hostView = j;
  } catch (e) {}
  if (CED && CED.pid === pid) { CED.hostLoading = false; render(false); }
}
function colabAdvSummary(f) {
  const gpus = (f.gpu_order || []).length ? f.gpu_order.join("→") : "默认";
  return `${gpus}${f.high_mem ? " · 高内存" : ""} · 超时 ${f.default_timeout_min}m · 空闲 ${Math.round((f.idle_release_s || 0) / 60)}m 释卡`;
}
function colabEditDrawer(pid) {
  if (!CED || CED.pid !== pid) colabEditInit(pid);
  const st = CED, f = st.form;
  const p = colabPoolsList().find(x => x.pool_id === pid);
  const owner = p?.owner || pid.replace(/^colab:/, "");
  const isOwner = p ? !!p.is_owner : (!LIVE || String(ME?.name || "").toLowerCase() === owner.toLowerCase());
  const dis = !LIVE || !isOwner || st.busy ? " disabled" : "";

  const gpuRows = (f.gpu_order || []).map((g, i) => `<div class="colab-gpu-row">
    <span class="badge b-mute num">${i + 1}</span>
    <span class="colab-gpu-nm"><b>${esc(g)}</b></span>
    <span class="sp"></span>
    ${isOwner ? `<button type="button" class="btn mini-btn" data-ced="gpu-up" data-i="${i}"${i === 0 || st.busy ? " disabled" : ""}>上移</button>
    <button type="button" class="btn mini-btn" data-ced="gpu-rm" data-i="${i}"${st.busy ? " disabled" : ""}>移除</button>` : ""}
  </div>`).join("");
  const unusedGpus = COLAB_ACCELS.filter(g => !(f.gpu_order || []).includes(g));
  const gpuAddChips = isOwner && unusedGpus.length
    ? `<div class="colab-gpu-add"><span class="sm mut">添加规格：</span>${unusedGpus.map(g => `<button type="button" class="btn mini-btn" data-ced="gpu-add" data-v="${esc(g)}"${st.busy ? " disabled" : ""}>+ ${esc(g)}</button>`).join("")}</div>`
    : "";

  const basicSec = `<section class="card"><div class="chd"><b>基础配置</b><code class="sm">${esc(pid)}</code></div>
    <div class="aform">
      <label>池显示名称<input class="ain" data-cedf="label" value="${esc(f.label)}" maxlength="40" autocomplete="off"${dis}></label>
      <label>最大并发实例数（1–8）<input class="ain" type="number" min="1" max="8" step="1" data-cedf="max_concurrent" value="${esc(f.max_concurrent)}"${dis}></label>
    </div>
    <details class="dfold pl-adv" data-cedfold="adv"${st.advOpen ? " open" : ""}>
      <summary><b>高级策略</b><span class="sm mut">${esc(colabAdvSummary(f))}</span></summary>
      <div class="pl-adv-body">
        <div>
          <div class="sm mut" style="margin-bottom:5px">GPU 优先顺位（按顺序自动尝试，高优先级无卡时顺延）</div>
          <div class="colab-gpu-list">${gpuRows || `<div class="sm mut">未限定（按默认顺位）</div>`}</div>
          ${gpuAddChips}
        </div>
        <div class="aform" style="margin-top:10px">
          <label class="pop-ck"><input type="checkbox" data-cedf="high_mem"${f.high_mem ? " checked" : ""}${dis}> 优先申请高内存实例</label>
          <label class="pop-ck"><input type="checkbox" data-cedf="require_drive_sync"${f.require_drive_sync ? " checked" : ""}${dis}> 切单/释卡前要求确认 Google Drive 同步完成</label>
          <label>默认单任务超时（分钟）<input class="ain" type="number" min="1" max="1440" data-cedf="default_timeout_min" value="${esc(f.default_timeout_min)}"${dis}></label>
          <label>默认单任务 CU 预算上限（留空不限）<input class="ain" type="number" min="0.1" step="0.5" data-cedf="default_max_cu" value="${esc(f.default_max_cu)}" placeholder="如 25"${dis}></label>
          <label>热卡空闲自动释卡时长（秒，0 为立即释卡）<input class="ain" type="number" min="0" max="7200" step="30" data-cedf="idle_release_s" value="${esc(f.idle_release_s)}"${dis}></label>
        </div>
      </div>
    </details>
  </section>`;

  const memSec = `<section class="card"><div class="chd"><b>互信成员管理</b><span class="badge ${f.members.length ? "b-acc" : "b-mute"}">${f.members.length ? `共 ${f.members.length + 1} 人共享` : "当前单人池"}</span></div>
    <div class="sm mut" style="margin-bottom:8px">池主 <b>${esc(owner)}</b> 默认拥有本池全部权限；可自由多选添加或移除多位互信成员（不设人数上限），加入后即可使用 <code>${esc(pid)}</code> 并按人自动拆账。</div>
    ${isOwner
      ? renderUserPicker({key: "colab_members", mode: "multi", selected: f.members, exclude: owner, query: st.pickQ, disabled: !LIVE || st.busy, emptyText: "没有可添加的其他账号"})
      : `<div class="sm">当前成员：<b>${esc((p?.members || [owner]).join("、"))}</b></div>`}
    <div class="rn-state sm" style="margin-top:8px">Google Drive 原生共享目录提示：新增成员后，池主可在 Google Drive 中将本池根目录（<code>labmon/colab-pools/${esc(owner)}/</code>）原生共享给新成员各自的 Google 账号，方便各自就近读取产物与公共资产。</div>
  </section>`;

  const subSec = isOwner ? `<section class="card"><div class="chd"><b>月度订阅与到期提醒</b></div>
    <div class="aform">
      <label>每月发放日（1–31，留空不设订阅）<input class="ain" type="number" min="1" max="31" data-cedf="sub_grant_day" value="${esc(f.sub_grant_day)}" placeholder="如 15"${dis}></label>
      <label>每期月度赠额（CU）<input class="ain" type="number" min="1" max="100000" step="1" data-cedf="sub_monthly_cu" value="${esc(f.sub_monthly_cu)}" placeholder="如 100 或 500"${dis}></label>
      <label>首期订阅日（可选 YYYY-MM-DD）<input class="ain" type="date" data-cedf="sub_start_date" value="${esc(f.sub_start_date)}"${dis}></label>
      <label>手动余额到期日（可选，未配订阅时生效）<input class="ain" type="date" data-cedf="expire_at" value="${esc(f.expire_at)}"${dis}></label>
    </div>
  </section>` : "";

  const provOnline = !!(st.hostView?.provider?.online ?? p?.provider_online);
  const provHasTok = !!(st.hostView?.provider?.has_token ?? p?.provider_info?.has_token);
  const startCmd = `labmon colab provider run --pool ${pid}`;
  const provSec = isOwner ? `<section class="card"><div class="chd"><b>本机供给端</b><span class="badge ${provOnline ? "b-ok" : "b-mute"}">${provOnline ? "在线" : "未连入"}</span></div>
    <div class="sm mut">自动抢卡与手工热卡收编由池主本机供给端守护进程执行（看板不保存你的 Google 账号凭据）。</div>
    <div class="storage-note-cmd" style="margin-top:8px"><code>${esc(startCmd)}</code><button type="button" class="btn mini-btn" data-copy="${esc(startCmd)}">复制启动命令</button></div>
    <div class="rn" style="margin-top:8px">
      <button type="button" class="btn mini-btn" data-ced="tok-issue"${dis}>${provHasTok ? "轮换供给端令牌" : "生成供给端令牌"}</button>
      ${provHasTok ? `<button type="button" class="btn mini-btn dz" data-ced="tok-revoke"${dis}>撤销令牌</button>` : ""}
    </div>
    ${st.tokenOnce ? `<div class="rn-state secret" style="margin-top:8px"><div><b>一次性供给端令牌（仅本次展示）：</b></div><code>${esc(st.tokenOnce)}</code> <button type="button" class="btn mini-btn" data-copy="${esc(st.tokenOnce)}">复制令牌</button></div>` : ""}
  </section>` : "";

  const errHtml = st.err ? `<div class="rn-err">${esc(st.err)}</div>` : "";
  const noteHtml = st.note ? `<div class="rn-state">${esc(st.note)}</div>` : "";
  const footBtns = isOwner
    ? `<button type="button" class="btn pri" data-ced="save"${dis}>${st.busy ? "保存中…" : "保存设置"}</button><button type="button" class="btn" data-dclose>关闭</button>`
    : `<button type="button" class="btn" data-dclose>关闭</button>`;

  return dHead(`<span class="fav">${icon("cloud")}</span>`, `${isOwner ? "编辑" : "查看"} Colab 池 · ${esc(f.label || pid)}`, `${esc(pid)} · 池主 ${esc(owner)}`)
    + `<div class="db">${errHtml}${noteHtml}${basicSec}${memSec}${subSec}${provSec}</div>`
    + `<footer class="dft"><div class="rn">${footBtns}</div></footer>`;
}

function colabEditInput(el) {
  if (!CED) return;
  const k = el.dataset.cedf;
  if (!k) return;
  CED.err = null;
  if (el.type === "checkbox") {
    CED.form[k] = !!el.checked;
    render(false);
    return;
  }
  CED.form[k] = el.type === "number" && k !== "default_max_cu" && !k.startsWith("sub_")
    ? Number(el.value)
    : el.value;
}
function colabEditUserPick(act, u) {
  if (!CED || CED.busy) return;
  const f = CED.form;
  const low = String(u || "").toLowerCase();
  if (act === "toggle") {
    const cur = [...f.members];
    const i = cur.findIndex(x => String(x).toLowerCase() === low);
    if (i >= 0) cur.splice(i, 1); else cur.push(u);
    f.members = cur;
    render(false);
  } else if (act === "clear") {
    f.members = [];
    render(false);
  } else if (act === "all") {
    const owner = CED.pid.replace(/^colab:/, "");
    const list = userPickerFiltered(extCandsList() || [], {exclude: owner, query: CED.pickQ || "", selected: f.members});
    f.members = list.map(x => x.name);
    render(false);
  }
}
async function colabEditAct(act, d = {}) {
  if (!CED || CED.busy) return;
  const st = CED, f = st.form;
  st.err = null;
  if (act === "gpu-add" && d.v) {
    if (!f.gpu_order.includes(d.v)) f.gpu_order = [...f.gpu_order, d.v];
    return render(false);
  }
  if (act === "gpu-rm") {
    const idx = Number(d.i);
    if (Number.isInteger(idx) && idx >= 0 && idx < f.gpu_order.length) {
      f.gpu_order = f.gpu_order.filter((_, i) => i !== idx);
      return render(false);
    }
  }
  if (act === "gpu-up") {
    const idx = Number(d.i);
    if (Number.isInteger(idx) && idx > 0 && idx < f.gpu_order.length) {
      const next = [...f.gpu_order];
      [next[idx - 1], next[idx]] = [next[idx], next[idx - 1]];
      f.gpu_order = next;
      return render(false);
    }
  }
  if (act === "tok-issue" || act === "tok-revoke") {
    st.busy = true; render(false);
    try {
      const hasTok = !!(st.hostView?.provider?.has_token);
      const action = act === "tok-revoke" ? "revoke" : (hasTok ? "rotate" : "issue");
      const r = await postJSON(`api/colab/pools/${encodeURIComponent(st.pid)}/provider/token`, {action});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
      st.tokenOnce = j.token || null;
      st.note = act === "tok-revoke" ? "已撤销供给端令牌" : "已生成新的供给端令牌，请立即复制保存";
      await colabLoadHostView(st.pid);
    } catch (e) { st.err = e?.message || String(e); }
    st.busy = false; return render(false);
  }
  if (act === "save") {
    const maxC = Math.round(Number(f.max_concurrent));
    if (!Number.isInteger(maxC) || maxC < 1 || maxC > 8) { st.err = "并发上限须为 1–8 的整数"; return render(false); }
    const toMin = Math.round(Number(f.default_timeout_min));
    if (!Number.isInteger(toMin) || toMin < 1 || toMin > 1440) { st.err = "默认超时须为 1–1440 分钟"; return render(false); }
    const idleS = Math.round(Number(f.idle_release_s));
    if (!Number.isInteger(idleS) || idleS < 0 || idleS > 7200) { st.err = "空闲释卡时长须为 0–7200 秒"; return render(false); }
    const maxCu = String(f.default_max_cu || "").trim() === "" ? null : Number(f.default_max_cu);
    if (maxCu !== null && (!Number.isFinite(maxCu) || maxCu <= 0)) { st.err = "单任务 CU 预算上限须为正数"; return render(false); }
    st.busy = true; render(false);
    try {
      const cfgBody = {
        label: String(f.label || "").trim(),
        max_concurrent: maxC,
        gpu_order: f.gpu_order,
        high_mem: !!f.high_mem,
        default_timeout_min: toMin,
        default_max_cu: maxCu,
        idle_release_s: idleS,
        require_drive_sync: !!f.require_drive_sync,
      };
      const r1 = await postJSON(`api/colab/pools/${encodeURIComponent(st.pid)}/config`, cfgBody);
      const j1 = await r1.json().catch(() => ({}));
      if (!r1.ok) throw new Error(j1.error || `保存池配置失败（HTTP ${r1.status}）`);
      // 同步成员差异（支持一次性多选增删任意多位成员）
      const prevSet = new Set(st.origMembers.map(x => x.toLowerCase()));
      const nextSet = new Set(f.members.map(x => x.toLowerCase()));
      for (const m of f.members) {
        if (!prevSet.has(m.toLowerCase())) {
          const ra = await postJSON(`api/colab/pools/${encodeURIComponent(st.pid)}/members/add`, {user: m});
          const ja = await ra.json().catch(() => ({}));
          if (!ra.ok) throw new Error(ja.error || `添加成员 ${m} 失败`);
        }
      }
      for (const m of st.origMembers) {
        if (!nextSet.has(m.toLowerCase())) {
          const rr = await postJSON(`api/colab/pools/${encodeURIComponent(st.pid)}/members/remove`, {user: m});
          const jr = await rr.json().catch(() => ({}));
          if (!rr.ok) throw new Error(jr.error || `移除成员 ${m} 失败`);
        }
      }
      st.origMembers = [...f.members];
      // 若填写了月度订阅或到期日，同步保存至个人 Colab 设置
      const gd = String(f.sub_grant_day || "").trim(), mcu = String(f.sub_monthly_cu || "").trim();
      const subPatch = {};
      if (gd && mcu) {
        subPatch.subscription = {grant_day: Number(gd), monthly_cu: Number(mcu), start_date: String(f.sub_start_date || "").trim() || null};
      } else if (!gd && !mcu && (pSub(st.pid))) {
        subPatch.subscription = null;
      }
      if (String(f.expire_at || "").trim() !== String(pExp(st.pid) || "")) {
        subPatch.expire_at = String(f.expire_at || "").trim() || null;
      }
      if (Object.keys(subPatch).length) {
        const rs = await postJSON("api/ephemeral/colab", subPatch);
        const js = await rs.json().catch(() => ({}));
        if (!rs.ok) throw new Error(js.error || `保存订阅/到期日失败`);
      }
      st.note = "已保存 Colab 池配置";
      cmsg("已更新 Colab 池配置");
      poll();
    } catch (e) { st.err = e?.message || String(e); }
    st.busy = false; render(false);
  }
}
const pSub = pid => colabPoolsList().find(x => x.pool_id === pid)?.subscription || null;
const pExp = pid => colabPoolsList().find(x => x.pool_id === pid)?.expire_at || "";

/* ---------- Colab 自动抢卡恢复抽屉（#/colab/grab/<pool_id>，复用 fleetgrab 样式） ---------- */
let CGRAB = null; // {pid, loading, busy, err, data}
function colabGrabLeave() { CGRAB = null; }
async function colabGrabLoad(pid) {
  if (!CGRAB || CGRAB.pid !== pid) CGRAB = {pid, loading: true, busy: false, err: null, data: D?._colab_host?.[pid] || null};
  if (D?._colab_host?.[pid]) { CGRAB.loading = false; CGRAB.data = D._colab_host[pid]; return; }
  if (!LIVE) { CGRAB.loading = false; return; }
  CGRAB.loading = true; CGRAB.err = null;
  try {
    const r = await api(`api/colab/pools/${encodeURIComponent(pid)}/host`, {cache: "no-store"});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    if (CGRAB?.pid === pid) CGRAB.data = j;
  } catch (e) {
    if (CGRAB?.pid === pid) CGRAB.err = e?.message || String(e);
  }
  if (CGRAB?.pid === pid) { CGRAB.loading = false; render(false); }
}
async function colabGrabAct(action, tid) {
  if (!CGRAB || CGRAB.busy || !LIVE) return;
  CGRAB.busy = true; CGRAB.err = null; render(false);
  try {
    const r = await postJSON(`api/colab/pools/${encodeURIComponent(CGRAB.pid)}/grab/${encodeURIComponent(action)}`, {id: tid});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || `操作失败（HTTP ${r.status}）`);
    cmsg("已更新自动抢卡状态");
    await colabGrabLoad(CGRAB.pid);
    poll();
  } catch (e) { CGRAB.err = e?.message || String(e); }
  if (CGRAB) { CGRAB.busy = false; render(false); }
}
function colabGrabDrawer(pid) {
  if (!CGRAB || CGRAB.pid !== pid) {
    CGRAB = {pid, loading: true, busy: false, err: null, data: D?._colab_host?.[pid] || null};
    Promise.resolve().then(() => { if (CGRAB?.pid === pid) colabGrabLoad(pid); });
  }
  const st = CGRAB, d = st.data, tasks = d?.grab?.tasks || [];
  const isOwner = !!(d?.is_owner ?? colabPoolsList().find(x => x.pool_id === pid)?.is_owner);
  const stLabel = s => ({waiting: "排队申请中", submitting: "申请中", running: "启动中", paused: "已暂停", tripped: "已自动暂停", needs_reconcile: "待核对实例", cleanup_failed: "清理待核对"})[s] || s;
  const rows = tasks.length ? tasks.map(t => {
    const att = ["tripped", "needs_reconcile", "cleanup_failed"].includes(t.status);
    const acts = isOwner && LIVE ? [
      t.status === "tripped" || t.status === "paused" ? `<button type="button" class="btn mini-btn pri" data-cgrab="resume" data-tid="${esc(t.id)}"${st.busy ? " disabled" : ""}>恢复</button>` : "",
      t.status === "needs_reconcile" || t.status === "cleanup_failed" ? `<button type="button" class="btn mini-btn pri" data-cgrab="reconcile" data-tid="${esc(t.id)}"${st.busy ? " disabled" : ""}>确认已核对</button>` : "",
      t.status === "waiting" ? `<button type="button" class="btn mini-btn" data-cgrab="pause" data-tid="${esc(t.id)}"${st.busy ? " disabled" : ""}>暂停</button>` : "",
      `<button type="button" class="btn mini-btn dz" data-cgrab="cancel" data-tid="${esc(t.id)}"${st.busy ? " disabled" : ""}>取消</button>`,
    ].filter(Boolean).join("") : "";
    return `<div class="grab-card${att ? " grab-att" : ""}">
      <div class="chd wrap"><b>${esc(t.job_name || t.accel || t.id)}</b><span class="badge ${att ? "b-bad" : "b-mute"}">${esc(stLabel(t.status))}</span><span class="sp"></span>${acts}</div>
      ${t.last_err || t.reason ? `<div class="sm mut" style="margin-top:4px">${esc(t.last_err || t.reason)}</div>` : ""}
    </div>`;
  }).join("") : `<div class="empty">${st.loading ? "正在读取抢卡状态…" : "当前没有活跃或异常的自动抢卡任务。"}</div>`;
  return dHead(`<span class="fav">${icon("zap")}</span>`, `Colab 自动抢卡状态 · ${esc(pid)}`, "异常暂停与待核对实例恢复")
    + `<div class="db">${st.err ? `<div class="rn-err">${esc(st.err)}</div>` : ""}<section class="card">${rows}</section></div>`
    + `<footer class="dft"><div class="rn"><button class="btn" type="button" data-dclose>关闭</button></div></footer>`;
}

/* ---------- 主屏队列与热卡轻量写动作（置顶 / 取消 / 停单保卡 / 释卡 / 收编） ---------- */
async function colabPoolAct(act, d = {}) {
  if (!LIVE) return;
  const pid = d.cpid || "";
  try {
    if (act === "adopt") {
      const r = await postJSON(`api/colab/pools/${encodeURIComponent(pid)}/adopt`, {session_name: d.sname, host_id: d.hid || undefined, instance_id: d.iid || undefined});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || `收编失败（HTTP ${r.status}）`);
      cmsg(`已将手工会话 ${d.sname} 收编入 ${pid}`);
    } else if (act === "kill-keep" || act === "release") {
      if (d.proj && d.jobs && d.job) {
        const r = await postJSON("api/queue/kill", {project: d.proj, host: pid, jobs: d.jobs, job: d.job, release: act === "release"});
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.error || `停止失败（HTTP ${r.status}）`);
        cmsg(act === "release" ? `已下发停止并释放实例` : `已下发停单保卡，等待热卡复位`);
      } else if (act === "release" && d.hid) {
        const r = await postJSON(`api/ephemeral/${encodeURIComponent(d.hid)}/stop`, {});
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.error || `释卡失败（HTTP ${r.status}）`);
        cmsg(`已下发释放实例 ${d.hid}`);
      }
    } else if (act === "q-top") {
      const r = await postJSON("api/queue/move", {project: d.proj, host: pid, jobs: d.jobs, job: d.job, to: "top"});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || `置顶失败（HTTP ${r.status}）`);
      cmsg(`已将 ${d.job} 置顶`);
    } else if (act === "q-rm") {
      const r = await postJSON("api/queue/rm", {project: d.proj, host: pid, jobs: d.jobs, job: d.job});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.error || `取消失败（HTTP ${r.status}）`);
      cmsg(`已取消排队任务 ${d.job}`);
    }
    poll();
  } catch (e) {
    cmsg(`操作失败：${e?.message || String(e)}`);
  }
  render(false);
}
