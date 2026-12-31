// 时间线近景定宽、分位/长尾、滞回、拖动、防叠、纯 CPU 行与双刻度轴检查。
"use strict";

module.exports = function register(ctx) {
  const {J, ok, t, ta, text, tips, clean, has, clone, ovSrc, pgSrc, pgHtml, OV, PJ, RR, EVN, NOW, H, mkCtx, run, fire, ovCtx, accCtx, pjCtx, el, app, page, O, P, ADMIN_ME, USER_ME} = ctx;

  t("overview", "时间线：里程碑在视野内画线、在视野外写「远处」；全部视图没有数据时范围照样有限", () => {
    O.location.hash = "#/"; run(O, "render(true)");
    const box = run(O, `(() => { const box = document.getElementById("tlbox"); return [tlSvg(box, [], {markers: [{label: "近碑", ts: D.generated + 3600}]}), tlSvg(box, [], {markers: [{label: "远碑", ts: D.generated + 30 * 86400}]})]; })()`);
    has(box[0], ">近碑</text>"); has(box[1], `>远碑 ${run(O, `tsMD(${NOW + 30 * 86400})`)} ›</text>`);
    run(O, 'TLH = null; ST.get = (k, d) => k === "ovtl" ? "all" : d; TL.v = null');
    ok(run(O, "TL.cfg.all()").every(x => x === null)); const r = run(O, "tlRange()"); ok(Number.isFinite(r.t0) && Number.isFinite(r.t1) && r.t1 > r.t0, JSON.stringify(r));
    run(O, "TLH = {hs: D.hosts, showHost: true}"); const r2 = run(O, "tlRange()"); ok(Number.isFinite(r2.t0) && r2.t1 > r2.t0);
    ok(run(O, "TL.cfg.all()").every(Number.isFinite));
    run(O, "drawTimeline()"); clean(el(O, "tlbox").innerHTML, "时间线"); has(el(O, "tlbox").innerHTML, "<svg");
    ok((el(O, "tlbox").innerHTML.match(/stroke-opacity="\.4"/g) || []).length === 1, "srv-a 有两张卡：srv-b 的卡上面该有一条主机分隔线");
    run(O, `ST.get =(k, d) => k === "cardOpen" ? {"rec:home": 1, "rec:host": 1} : k === "recTab" ? {home: RTAB, host: RTAB} : d`);
  });
  /* ---------- 时间线的近景：按现在前后的任务定宽（Issue #49） ---------- */
  // 高并行短任务的快照（snapshots.project_dense / overview_dense）：旧的近景固定 −3/+12 小时，最晚结束只落在视图 25% 处
  const PJD = J("project_dense.json"), OVD = J("overview_dense.json");
  const DEND = Math.max(...PJD.jobs.filter(j => j.status !== "done").map(j => j.eta_ts));
  const fitOf = (X, end) => { const r = run(X, "tlRange()"), w = r.t1 - r.t0; return {w, at: (end - r.t0) / w, now: (NOW - r.t0) / w, r}; };
  const near = (x, y) => Math.abs(x - y) < 1e-6;
  t("timeline", "项目页高并行短任务：近景按内容放大，最晚结束落在视图 60%–95%，现在线在左起 1/3", () => {
    const A = pjCtx(PJD, EVN); run(A, "TL.v = null; TL.fw = 0");
    const f = fitOf(A, DEND);
    ok(f.w <= 2 * H, `近景宽 ${f.w / H} 小时，应不超过 2 小时`); ok(f.at >= .6 && f.at <= .95, `最晚结束落在视图 ${f.at.toFixed(3)} 处`);
    ok(near(f.now, 1 / 3), `现在线在 ${f.now}`);
    run(A, "drawTimeline()"); clean(el(A, "tlbox").innerHTML, "高并行时间线"); has(el(A, "tlbar").innerHTML, 'data-tl="near" class="on"', "近景按钮");
  });
  // 工作台的 overview_dense 在高并行短任务之外还有原来的长任务：srv-a 在跑到 +8 小时、排队到 +5、+7 小时，srv-b 在跑到 +2、排队到 +4 小时
  t("timeline", "工作台高并行短任务带几条长任务：总览与主机页同一口径（主机页只算那一台），长尾按 90% 分位判", () => {
    const O = ovCtx(OVD, RR); page(O, "#/"); run(O, "TL.v = null; TL.fw = 0");
    // 两台 41 条：90% 分位落在第一条长任务（+2 小时），最晚的 +8 小时超过它的 2 倍，算长尾 → 包住 +2 小时，取 4 小时一档
    const f = fitOf(O, NOW + 2 * H);
    ok(f.w === 4 * H && f.at <= .95 && near(f.now, 1 / 3), JSON.stringify(f));
    page(O, "#/host/srv-a"); run(O, "TL.fw = 0");
    // srv-a 21 条里 3 条长的（多于一成），90% 分位已是 +5 小时，+8 小时不算长尾：全包住，取 16 小时一档
    const a = fitOf(O, NOW + 8 * H); ok(a.w === 16 * H && a.at <= .95, `srv-a：${JSON.stringify(a)}`);
    page(O, "#/host/srv-b"); run(O, "TL.fw = 0");
    // srv-b 20 条里 2 条长的（一成），+2、+4 小时都算长尾：只包住这批短任务
    const eb = Math.max(...OVD.occ["srv-b"].filter(x => x.st !== "done" && x.t1 < NOW + H).map(x => x.t1)), g = fitOf(O, eb);
    ok(g.w <= 2 * H && g.at >= .6 && g.at <= .95, `srv-b：${JSON.stringify(g)}`);
    run(O, "drawTimeline()"); clean(el(O, "tlbox").innerHTML, "工作台高并行时间线");
  });
  t("timeline", "无估时的在跑任务（预计结束就是现在）不进分位：后面真有的排队照样包住", () => {
    const N = clone(PJD), ln = N.lanes.map(l => l.id);
    N.jobs = [...Array(10)].map((_, i) => ({id: `p1_x${i}`, est_min: null, status: "running", lane: ln[i], hold: false, group: "alpha_", dur_min: null, dur_src: null,
      start_ts: NOW - 20 * 60, elapsed_min: 20, remaining_min: 0, eta_ts: NOW, eta_source: "无估时", speed: []}));
    N.jobs.push({id: "p1_next", est_min: 120, status: "queued", lane: ln[10], hold: false, group: "alpha_", dur_min: 120, dur_src: "清单估时",
      plan_start_ts: NOW + H, eta_ts: NOW + 3 * H});
    const A = pjCtx(N, EVN); run(A, "TL.v = null; TL.fw = 0"); const f = fitOf(A, NOW + 3 * H);
    ok(f.at <= .95 && near(f.now, 1 / 3), `排到 +3 小时的任务落在视图 ${f.at.toFixed(2)} 处：${JSON.stringify(f)}`);
    run(A, "D.jobs = D.jobs.slice(0, 10); TL.fw = 0"); const e = fitOf(A, NOW);
    ok(e.w === H && near(e.now, 1 / 3), `只有无估时的在跑任务时取最窄一档：${JSON.stringify(e)}`);
  });
  t("timeline", "长尾：再加一个两天后才跑的排队任务，近景不跟着拉宽", () => {
    const N = clone(PJD);
    N.jobs.push({id: "p1_tail", est_min: 180, status: "queued", lane: N.lanes[0].id, hold: false, group: "alpha_", dur_min: 180, dur_src: "清单估时",
      plan_start_ts: NOW + 2 * 86400, eta_ts: NOW + 2 * 86400 + 3 * H});
    const A = pjCtx(N, EVN); run(A, "TL.v = null; TL.fw = 0"); const f = fitOf(A, DEND);
    ok(f.w <= 2 * H, JSON.stringify(f));            // 算长尾时改取 90% 分位：这批里最晚的几个可能出右边缘，条照旧画到边上
  });
  t("timeline", "任务跨几小时（正常快照）：宽度取到档上，最晚结束落在视图里、右边留边", () => {
    const A = pjCtx(PJ, EVN); run(A, "TL.v = null; TL.fw = 0");
    const end = Math.max(...PJ.jobs.filter(j => j.status === "running" || j.status === "queued").map(j => j.eta_ts || 0)), f = fitOf(A, end);
    ok(run(A, "TL_FIT.lad").includes(f.w) && f.w <= 24 * H, `宽 ${f.w / H} 小时`); ok(f.at > .5 && f.at <= .95, `最晚结束落在 ${f.at}`);
  });
  // 构造全部完成、历史较长的页面（Issue #85）：车道多、全跑完了，最后一批 15 小时前跑完、开始在 24 小时以前；旧的近景看过去，现在线在 90% 处、包进一天的历史任务
  t("timeline", "没有在跑、排队的：近景取 24 小时，现在线照样在 1/3，不为包住已跑完的任务缩放；什么都没有时同样", () => {
    const N = clone(PJD); N.jobs = N.jobs.filter(j => j.status === "done").map((j, i) => ({...j, start_ts: NOW - 26 * H + i * 60, end_ts: NOW - 15 * H - i * 60}));
    N.attempts = [{lane: N.lanes[0].id, name: N.jobs[0].id, t0: NOW - 16 * H, t1: NOW - 16 * H + 30}];
    const A = pjCtx(N, EVN); run(A, "TL.v = null; TL.fw = 0"); const f = fitOf(A, NOW);
    ok(f.w === 24 * H && near(f.now, 1 / 3), JSON.stringify(f));
    run(A, "drawTimeline()"); clean(el(A, "tlbox").innerHTML, "全跑完了时");
    run(A, `D.jobs = D.jobs.map(j => ({...j, start_ts: j.start_ts + ${24 * H}, end_ts: j.end_ts + ${14 * H}})); TL.fw = 0`); const g = fitOf(A, NOW);     // 1 小时前才跑完：宽度照旧
    ok(g.w === 24 * H && near(g.now, 1 / 3), JSON.stringify(g));
    run(A, "D.jobs = []; D.attempts = []; TL.fw = 0"); const e = fitOf(A, NOW);
    ok(e.w === 24 * H && near(e.now, 1 / 3), JSON.stringify(e));
    run(A, "drawTimeline()"); clean(el(A, "tlbox").innerHTML, "没有任务时");
    const O = ovCtx(clone(OVD), RR); page(O, "#/"); run(O, 'for (const k in D.occ) D.occ[k] = D.occ[k].filter(x => x.st === "done"); TL.v = null; TL.fw = 0');
    const o = fitOf(O, NOW); ok(o.w === 24 * H && near(o.now, 1 / 3), `工作台：${JSON.stringify(o)}`);
  });
  t("timeline", "滞回：最晚结束在档边界两侧来回时宽度不来回跳，缩小要等到下一档的 85% 以下", () => {
    const ws = [36, 38, 36, 32, 30].map(m => run(P, `(r => (r.t1 - r.t0) / 3600)(tlFit(${NOW}, [[${NOW}, ${NOW + m * 60}, true]]))`));
    run(P, "TL.fw = 0");
    ok(JSON.stringify(ws) === JSON.stringify([1, 1.5, 1.5, 1.5, 1]), JSON.stringify(ws));
  });
  t("timeline", "拖过以后刷新不改视图；点「回到现在」回到近景、按最新任务算", () => {
    const A = pjCtx(PJD, EVN); run(A, `TL.fw = 0; tlView({t0: ${NOW - 5 * H}, t1: ${NOW - 4 * H}})`);
    run(A, `D.jobs.push({id: "p1_late", status: "queued", lane: D.lanes[0].id, hold: false, group: "alpha_", plan_start_ts: ${NOW + H}, eta_ts: ${NOW + 2 * H}}); drawTimeline()`);
    const v = run(A, "tlRange()"); ok(v.t0 === NOW - 5 * H && v.t1 === NOW - 4 * H, JSON.stringify(v));
    run(A, 'tlClick({dataset: {tz: "now"}})'); ok(run(A, "TL.v") === null, "回到现在没清掉拖过的视图");
    const r = run(A, "tlRange()"), e = run(A, `tlFit(${NOW}, TL.cfg.near())`);
    ok(r.t0 === e.t0 && r.t1 === e.t1 && r.t1 - r.t0 <= 2 * H && near((NOW - r.t0) / (r.t1 - r.t0), 1 / 3), JSON.stringify([r, e]));
  });
  // 页面一直开着：每轮刷新换上新快照（“现在”往后走），现在线在视图里的位置不变（维护者 11-09：拖过以后视图锁在绝对时刻，过一阵只剩历史）
  const nowAt = X => { const r = run(X, "tlRange()"), now = run(X, "TL.cfg.now()"); return {at: (now - r.t0) / (r.t1 - r.t0), w: r.t1 - r.t0, r, now}; };
  t("timeline", "在 7 天或全部预设下拖动后点「回到现在」，切回近景且现在线回到左起 1/3", () => {
    for (const tl of ["week", "all"]) {
      const A = pjCtx(PJD, EVN);
      run(A, `TL.fw = 0; tlClick({dataset: {tl: "${tl}"}}); tlView({t0: ${NOW - 5 * H}, t1: ${NOW - 4 * H}})`);
      run(A, 'tlClick({dataset: {tz: "now"}})');
      ok(run(A, 'TL.cfg.get("tl")') === "near", `${tl}：回到现在没切回 near`);
      ok(run(A, "TL.v") === null, `${tl}：回到现在没清掉拖过的视图`);
      const a = nowAt(A);
      ok(near(a.at, 1 / 3), `${tl}：现在线不在左起 1/3：${JSON.stringify(a)}`);
    }
  });
  t("timeline", "页面一直开着、选着预设：每轮刷新按新的现在定视图，现在线位置不变", () => {
    for (const tl of ["near", "day", "week"]) {
      const A = pjCtx(PJD, EVN); run(A, `TL.v = null; TL.fw = 0; LS.set("tl", "${tl}"); drawTimeline()`); const a = nowAt(A);
      run(A, "setData({...D, generated: D.generated + 600}); drawTimeline()"); const b = nowAt(A);
      ok(b.now === NOW + 600 && near(a.at, b.at) && a.w === b.w, `${tl}：${JSON.stringify([a, b])}`);
    }
  });
  t("timeline", "页面一直开着、拖过或缩放过：宽度不变、随现在平移，现在线停在原来的屏幕位置；两页同一处", () => {
    const A = pjCtx(PJD, EVN); run(A, `tlView({t0: ${NOW - 5 * H}, t1: ${NOW + H}}); drawTimeline()`); const a = nowAt(A);
    ok(near(a.at, 5 / 6), JSON.stringify(a));
    run(A, "setData({...D, generated: D.generated + 1800}); drawTimeline()"); const b = nowAt(A);
    ok(near(b.at, 5 / 6) && b.w === a.w && b.r.t0 === a.r.t0 + 1800, `刷新后现在线在 ${b.at.toFixed(3)} 处：${JSON.stringify(b)}`);
    run(A, `tlZoom(0.5, ${NOW + 1800})`); const c = nowAt(A);          // 以现在为中心放大一倍：之后照样随现在平移
    run(A, "setData({...D, generated: D.generated + 600}); drawTimeline()"); const d = nowAt(A);
    ok(near(c.at, d.at) && c.w === d.w, JSON.stringify([c, d]));
    const O = ovCtx(OVD, RR); page(O, "#/"); run(O, `tlView({t0: ${NOW - 2 * H}, t1: ${NOW + 2 * H}})`); const e = nowAt(O);
    run(O, "D.generated += 3600; drawTimeline()"); const f = nowAt(O);
    ok(near(e.at, .5) && near(f.at, .5) && e.w === f.w, `工作台：${JSON.stringify([e, f])}`);
  });
  t("timeline", "#1118 刷新自动回到现在：tlInit 忽略并清理旧 tlv、all 复位回 near（保留 day/week）、tlView 不写 tlv", () => {
    const A = pjCtx(PJD, EVN);
    run(A, `TL.cfg.set("tlv", {a: ${-2 * H}, b: ${H}}); TL.cfg.set("tl", "all"); tlInit(TL.cfg)`);
    ok(run(A, "TL.v") === null, "tlInit 不应恢复旧 tlv");
    ok(run(A, 'TL.cfg.get("tlv", null)') === null, "tlInit 应清理残留的 tlv 缓存");
    ok(run(A, 'TL.cfg.get("tl", "near")') === "near", "tlInit 应将 all 预设复位回 near");
    for (const keep of ["day", "week"]) {
      run(A, `TL.cfg.set("tl", "${keep}"); tlInit(TL.cfg)`);
      ok(run(A, 'TL.cfg.get("tl", "near")') === keep, `tlInit 应保留 ${keep} 预设`);
    }
    run(A, `tlView({t0: ${NOW - 5 * H}, t1: ${NOW - 4 * H}})`);
    ok(run(A, "TL.v") !== null, "tlView 应保留内存态 TL.v");
    ok(run(A, 'TL.cfg.get("tlv", null)') === null, "tlView 不应将 tlv 写入 localStorage");
  });
  t("timeline", "#1118 工作台切页自动归位、开关抽屉不打断；项目页切走也复位；后台久置 ≥5 分钟回前台归位", () => {
    const O = ovCtx(OVD, RR); page(O, "#/");
    run(O, `tlView({t0: ${NOW - 5 * H}, t1: ${NOW - 4 * H}})`);
    ok(run(O, "TL.v") !== null, "总览拖动后应有内存 TL.v");
    // 打开右侧抽屉（底页仍为 #/）不应复位时间线
    run(O, 'nav("#/help")');
    ok(run(O, "TL.v") !== null, "打开右侧抽屉不应复位总览 TL.v");
    run(O, 'nav("#/")');
    ok(run(O, "TL.v") !== null, "关闭抽屉回到同底页不应复位 TL.v");
    // 切换到其他主页面路由再切回总览：应复位 TL.v
    page(O, "#/hosts");
    ok(run(O, "TL.v") === null, "切离总览路由应复位 TL.v");
    page(O, "#/host/srv-a");
    run(O, `tlView({t0: ${NOW - 5 * H}, t1: ${NOW - 4 * H}})`);
    page(O, "#/host/srv-b");
    ok(run(O, "TL.v") === null, "切换不同主机页应复位 TL.v");
    // 项目页 iframe 切离（setActive(false)）应复位内存 TL.v
    const A = pjCtx(PJD, EVN);
    run(A, `tlView({t0: ${NOW - 5 * H}, t1: ${NOW - 4 * H}})`);
    run(A, "window.setActive(false)");
    ok(run(A, "TL.v") === null, "项目页切离时 setActive(false) 应复位 TL.v");
    // 后台隐藏 <5 分钟切回不打断，≥5 分钟切回自动回到现在
    run(A, `let _now = 1_700_000_000_000; Date.now = () => _now; tlView({t0: ${NOW - 5 * H}, t1: ${NOW - 4 * H}})`);
    run(A, "document.hidden = true"); fire(A, "visibilitychange", A.document);
    run(A, "_now += 4 * 60 * 1000; document.hidden = false"); fire(A, "visibilitychange", A.document);
    ok(run(A, "TL.v") !== null, "后台隐藏不足 5 分钟不应复位 TL.v");
    run(A, "document.hidden = true"); fire(A, "visibilitychange", A.document);
    run(A, "_now += 5 * 60 * 1000; document.hidden = false"); fire(A, "visibilitychange", A.document);
    ok(run(A, "TL.v") === null, "后台隐藏 ≥5 分钟切回前台应自动复位 TL.v");
  });
  t("timeline", "窄屏（343 宽）：近景同一比例，渲染不漏 NaN/undefined", () => {
    const A = pjCtx(PJD, EVN); el(A, "tlbox").clientWidth = 343; run(A, "TL.v = null; TL.fw = 0; drawTimeline()");
    const tl = el(A, "tlbox").innerHTML; clean(tl, "窄屏时间线"); has(tl, 'viewBox="0 0 343 ');
    const f = fitOf(A, DEND); ok(f.w <= 2 * H && near(f.now, 1 / 3), JSON.stringify(f));
  });
  t("timeline", "#178/#1614 并行车道 7 道留足描边净空、par=6 诚实分 8 道、超 10 道最后一道合成「+N 个」聚合条", () => {
    const A = pjCtx(J("project_par10.json"), EVN);
    run(A, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML; clean(tl, "par10 时间线");
    // 提取 p10_r0..r6 的主矩形（class="j"）的 y 与 height，验证 7 层步长 >= 12px、条高 >= 9px、扣 1.3px 运行描边净空 >= 1.5px 且无条内文字
    const rects = (html, id) => {
      const m = html.match(new RegExp(`<g class="jg[^"]*" data-j="${id}">([\\s\\S]*?)</g>`));
      ok(m, "缺少任务条 " + id);
      const r = m[1].match(/<rect x="([^"]+)" y="([^"]+)" width="([^"]+)" height="([^"]+)"[^>]*class="j"/);
      ok(r, "缺少主矩形 " + id);
      return {x: +r[1], y: +r[2], w: +r[3], h: +r[4], hasText: m[1].includes("<text ")};
    };
    const rs = Array.from({length: 7}, (_, i) => rects(tl, `p10_r${i}`)).sort((a, b) => a.y - b.y);
    for (let i = 1; i < rs.length; i++) {
      const step = rs[i].y - rs[i - 1].y, gap = rs[i].y - (rs[i - 1].y + rs[i - 1].h), clear = gap - 1.3;
      ok(step >= 12 - 0.01 && rs[i].h >= 9 - 0.01 && clear >= 1.5 - 0.01,
         `p10 第 ${i} 层净空不足：step=${step}, h=${rs[i].h}, gap=${gap}, clear=${clear}`);
    }
    ok(rs.every(r => !r.hasText), "超过 4 道时条上不该写字：" + JSON.stringify(rs));
    const pk10 = run(A, 'parPack(D.lanes.find(x => x.id === "par/jobs/p10.txt"), rowJobs(D.lanes.find(x => x.id === "par/jobs/p10.txt"), "srv-a"))');
    ok(pk10.n === 7 && pk10.h === 90 && !pk10.over, "par=10 7 层应分 7 道且行高 90px：" + JSON.stringify(pk10));
    // par=6 但实际重叠 8 层：不再因 par 强行聚合，诚实分 8 道（行高 102px）
    const pk6 = run(A, 'parPack(D.lanes.find(x => x.id === "par/jobs/p6.txt"), rowJobs(D.lanes.find(x => x.id === "par/jobs/p6.txt"), "srv-a"))');
    ok(pk6.n === 8 && pk6.h === 102 && !pk6.over, "par=6 实际 8 层重叠应诚实分 8 道且行高 102px：" + JSON.stringify(pk6));
    const rs6 = Array.from({length: 8}, (_, i) => rects(tl, `p6_j${i}`)).sort((a, b) => a.y - b.y);
    for (let i = 1; i < rs6.length; i++) ok(rs6[i].y - (rs6[i - 1].y + rs6[i - 1].h) - 1.3 >= 1.5 - 0.01, `p6 第 ${i} 层扣描边净空不足`);
    // 超过 10 层上限（12 层重叠）：前 9 道正常画，第 10 道合成 +3 个聚合条，行高 126px
    const N12 = J("project_par10.json");
    N12.lanes.push({...N12.lanes[0], id: "par/jobs/p12.txt", label: "车道 5", root: "/data/me/proj-a/par", queue: "jobs/p12.txt",
      alive: true, paused: null, held: null, waiting: null, stuck: null, par: 10, running_n: 10, total: 12, done: 0, failed: 0, unfinished: 12, eta_ts: NOW + 3600});
    for (let i = 0; i < 12; i++) {
      N12.jobs.push({id: `p12_j${i}`, est_min: 50, status: "running", lane: "par/jobs/p12.txt", hold: false, group: "alpha_",
        start_ts: NOW - 1500 + i * 30, elapsed_min: 25, speed: [], eta_source: "清单估时", remaining_min: 25, eta_ts: NOW + 1500 + i * 30, dur_min: 50});
    }
    N12.jobs.push({id: "after_p12_j9", est_min: 10, status: "queued", lane: N12.lanes[0].id, hold: false, group: "alpha_",
      plan_start_ts: NOW + 1860, eta_ts: NOW + 2460, dur_min: 10, deps: [[N12.id, "p12_j9"]]});
    const A12 = pjCtx(N12, EVN); run(A12, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    const tl12 = el(A12, "tlbox").innerHTML; clean(tl12, "12 层并发时间线");
    const pk12 = run(A12, 'parPack(D.lanes.find(x => x.id === "par/jobs/p12.txt"), rowJobs(D.lanes.find(x => x.id === "par/jobs/p12.txt"), "srv-a"))');
    ok(pk12.n === 10 && pk12.over && pk12.h === 126, "12 层并发应封顶 10 道（126px）并触发聚合：" + JSON.stringify(pk12));
    has(tl12, 'class="tl-more"', "缺少溢出聚合条");
    has(tl12, 'class="tl-more-bg"', "溢出聚合条 +N 个文字应配圆角底衬提升对比度（#760）");
    has(tl12, ">+3 个</text>", "聚合条应标 +3 个");
    // 验证 tlMoreBar 底衬样式与窄条不画文字/底衬
    const mbWide = run(A, 'tlMoreBar(10, 20, 80, 12, ["a", "b", "c"])');
    has(mbWide, 'class="tl-more-bg"', "宽聚合条应渲染底衬");
    has(mbWide, 'fill="var(--card)"', "底衬应使用 var(--card) 适配深浅色主题");
    has(mbWide, 'pointer-events:none', "底衬不阻挡悬停提示");
    const mbNarrow = run(A, 'tlMoreBar(10, 20, 16, 12, ["a", "b", "c"])');
    ok(!mbNarrow.includes("tl-more-bg") && !mbNarrow.includes("<text"), "窄聚合条不画文字也不画底衬：" + mbNarrow);
    const tp = tips(tl12);
    has(tp, "另有 3 个重叠任务", "聚合条悬停应列明细");
    for (const id of ["p12_j9", "p12_j10", "p12_j11"]) has(tp, id, "聚合条悬停应包含 " + id);
    // 聚合簇内先结束的任务被另一车道后继依赖时，保留真实端点坐标，依赖连线不丢失
    has(tl12, 'data-a="p12_j9" data-b="after_p12_j9"', "聚合簇内任务的依赖连线不该丢失");
    // 窄屏渲染不漏 NaN/undefined
    el(A, "tlbox").clientWidth = 343; run(A, "drawTimeline()");
    clean(el(A, "tlbox").innerHTML, "窄屏 par10 时间线");
  });
  t("timeline", "#1614 par=1 并发重叠不跳过分道、宽窗口普通轨道像素碰撞聚合与半开区间裁剪", () => {
    // 1. par=1 但实际有 3 条并发运行任务：诚实分 3 道且扣 1.3px 描边净空 >= 1.5px
    const NP = clone(PJ);
    const l0 = NP.lanes[0];
    l0.par = 1;
    NP.jobs = [
      {id: "solo_r0", lane: l0.id, group: "alpha_", status: "running", hold: false, start_ts: NOW - 1800, elapsed_min: 30, eta_ts: NOW + 1800, dur_min: 60},
      {id: "solo_r1", lane: l0.id, group: "alpha_", status: "running", hold: false, start_ts: NOW - 1200, elapsed_min: 20, eta_ts: NOW + 2400, dur_min: 60},
      {id: "solo_r2", lane: l0.id, group: "alpha_", status: "running", hold: false, start_ts: NOW - 600, elapsed_min: 10, eta_ts: NOW + 3000, dur_min: 60},
    ];
    const ANP = pjCtx(NP, EVN);
    run(ANP, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    const pkNp = run(ANP, `parPack(D.lanes[0], rowJobs(D.lanes[0], D.lanes[0].host))`);
    ok(pkNp.n === 3 && !pkNp.over, "par=1 出现 3 条并发任务应诚实分 3 道：" + JSON.stringify(pkNp));
    const npHtml = el(ANP, "tlbox").innerHTML; clean(npHtml, "par=1 并发");
    const npBoxes = ["solo_r0", "solo_r1", "solo_r2"].map(id => {
      const m = npHtml.match(new RegExp(`data-j="${id}">[\\s\\S]*?<rect x="([^"]+)" y="([^"]+)" width="([^"]+)" height="([^"]+)"[^>]*class="j"`));
      ok(m, "缺少 " + id);
      return {y: +m[2], h: +m[4]};
    }).sort((a, b) => a.y - b.y);
    for (let i = 1; i < npBoxes.length; i++) ok(npBoxes[i].y - (npBoxes[i - 1].y + npBoxes[i - 1].h) - 1.3 >= 1.5 - 0.01, "par=1 并发子道净空不足");
    // 2. 170h 宽时间窗下普通轨道高密度短任务聚合成簇，无 SVG 矩形相交；放大到近景后自动展开
    const DW = clone(PJ);
    const wl = DW.lanes[0];
    wl.par = 1;
    DW.jobs = Array.from({length: 20}, (_, i) => ({
      id: `short_${i}`, lane: wl.id, group: "alpha_", status: "done", hold: false,
      start_ts: NOW - 10 * H + i * 180, end_ts: NOW - 10 * H + i * 180 + 120, actual_min: 2, dur_min: 2,
    }));
    const ADW = pjCtx(DW, EVN);
    run(ADW, `TL.v = {a: ${-85 * H}, b: ${85 * H}}; drawTimeline()`);
    const dwHtml = el(ADW, "tlbox").innerHTML; clean(dwHtml, "170h 宽窗口短任务");
    has(dwHtml, 'class="tl-more"', "170h 宽窗下普通轨道高密度短任务应聚合成簇");
    const dwTips = tips(dwHtml);
    has(dwTips, "short_0", "聚合条悬停应保留成员名");
    has(dwTips, "完成", "聚合条悬停应保留成员状态");
    const dwRects = [...dwHtml.matchAll(/<rect\b[^>]*>/g)]
      .filter(m => /class="(?:j|tl-more)"/.test(m[0]))
      .map(m => {
        const g = a => +(m[0].match(new RegExp(`\\b${a}="([^"]+)"`)) || [])[1];
        const x = g("x"), y = g("y"), w = g("width"), h = g("height");
        return {x0: x, x1: x + w, y0: y, y1: y + h};
      });
    ok(dwRects.length >= 1, "应至少渲染一个任务条或聚合条");
    for (let i = 0; i < dwRects.length; i++) {
      for (let j = i + 1; j < dwRects.length; j++) {
        const a = dwRects[i], b = dwRects[j];
        const hit = a.x0 < b.x1 && b.x0 < a.x1 && a.y0 < b.y1 && b.y0 < a.y1;
        ok(!hit, `170h 宽窗口出现重叠矩形：${JSON.stringify([a, b])}`);
      }
    }
    run(ADW, `TL.v = {a: ${-10.5 * H}, b: ${-8.5 * H}}; drawTimeline()`);
    const dwNear = el(ADW, "tlbox").innerHTML;
    ok(!dwNear.includes('class="tl-more"'), "放大到近景后短任务应展开为独立条");
    for (const id of ["short_0", "short_19"]) has(dwNear, `data-id="${id}"`, "近景应独立渲染 " + id);
    // 3. 左边界恰好结束（t1 === c.t0）的任务按半开区间 [t0, t1) 剔除，不产生幽灵条或撞上紧接其后的任务
    const DE = clone(PJ);
    const el0 = DE.lanes[0];
    el0.par = 1;
    DE.jobs = [
      {id: "edge_left_end", lane: el0.id, group: "alpha_", status: "done", hold: false, start_ts: NOW - 3 * H, end_ts: NOW - H, actual_min: 120},
      {id: "edge_start_now", lane: el0.id, group: "alpha_", status: "running", hold: false, start_ts: NOW - H, elapsed_min: 60, eta_ts: NOW + H, dur_min: 120},
      {id: "edge_right_start", lane: el0.id, group: "alpha_", status: "queued", hold: false, plan_start_ts: NOW + H, eta_ts: NOW + 2 * H, dur_min: 60},
    ];
    const ADE = pjCtx(DE, EVN);
    run(ADE, `TL.v = {a: ${-H}, b: ${H}}; drawTimeline()`);
    const edgeHtml = el(ADE, "tlbox").innerHTML; clean(edgeHtml, "半开区间边界");
    ok(!edgeHtml.includes('data-id="edge_left_end"'), "左边界刚结束（t1 == c.t0）的任务不应被画出");
    ok(!edgeHtml.includes('data-id="edge_right_start"'), "右边界刚起始（t0 == c.t1）的任务不应被画出");
    has(edgeHtml, 'data-id="edge_start_now"', "窗口内的任务应正常画出");
    ok(!edgeHtml.includes('class="tl-more"'), "左边界剔除后不应与紧接任务发生伪碰撞");
  });
  t("timeline", "#1614 after 指向运行任务 ETA 晚于排队起点时标出「推演待更新」，且不本地重排程", () => {
    const DSt = clone(PJ);
    const l0 = DSt.lanes[0];
    const runEta = NOW + 2 * H, planStart = NOW + H;
    DSt.jobs = [
      {id: "dep_run_a", lane: l0.id, group: "alpha_", status: "running", hold: false, start_ts: NOW - H, elapsed_min: 60, eta_ts: runEta, dur_min: 180},
      {id: "wait_stale_b", lane: l0.id, group: "alpha_", status: "queued", hold: false, plan_start_ts: planStart, eta_ts: NOW + 3 * H, dur_min: 120,
       after: [[DSt.id, "dep_run_a"]], deps: [[DSt.id, "dep_run_a"]]},
      {id: "wait_ok_c", lane: l0.id, group: "alpha_", status: "queued", hold: false, plan_start_ts: NOW + 3 * H, eta_ts: NOW + 4 * H, dur_min: 60,
       after: [[DSt.id, "dep_run_a"]], deps: [[DSt.id, "dep_run_a"]]},
      {id: "dep_no_eta", lane: l0.id, group: "alpha_", status: "running", hold: false, start_ts: NOW - 600, elapsed_min: 10, eta_ts: null},
      {id: "wait_no_eta_d", lane: l0.id, group: "alpha_", status: "queued", hold: false, plan_start_ts: NOW + 600, eta_ts: NOW + 2400, dur_min: 30,
       after: [[DSt.id, "dep_no_eta"]]},
    ];
    const A = pjCtx(DSt, EVN);
    run(A, `TL.v = {a: ${-2 * H}, b: ${5 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML; clean(tl, "after 倒挂时间线");
    const mB = tl.match(/data-j="wait_stale_b">([\s\S]*?)<\/g>/);
    const mC = tl.match(/data-j="wait_ok_c">([\s\S]*?)<\/g>/);
    const mD = tl.match(/data-j="wait_no_eta_d">([\s\S]*?)<\/g>/);
    ok(mB && mC && mD, "缺少待检任务条");
    has(tips(mB[1]), "推演待更新", "after 倒挂任务悬停应标出「推演待更新」");
    has(mB[1], "推演待更新", "宽条上也应轻提示「推演待更新」");
    ok(!tips(mC[1]).includes("推演待更新"), "排队起点晚于运行 ETA 时不应误报");
    ok(!tips(mD[1]).includes("推演待更新"), "前置运行任务无 eta_ts 时不应误报");
    ok(run(A, 'D.jobs.find(j => j.id === "wait_stale_b").plan_start_ts') === planStart, "前端不得擅自改写 plan_start_ts");
    // 明细表同样复用 afterStaleInfo 标出「推演待更新」
    const jdet = run(A, 'jobDetailsBody("all", "", "")');
    const rowB = jdet.match(/id="job-wait_stale_b"[\s\S]*?<\/tr>/);
    ok(rowB, "明细表缺少 wait_stale_b");
    has(rowB[0], "推演待更新", "明细表应标注「推演待更新」");
  });
  t("timeline", "#1614 总览 occBars 多道运行条扣描边无微交叠，且普通轨道宽窗高密度短任务聚合成簇", () => {
    const D0 = clone(OV);
    D0.occ["srv-a"] = [
      {p: "proj-a", n: "ov_r0", lane: "车道 1", t0: NOW - 1800, t1: NOW + 1800, g: [0], st: "run"},
      {p: "proj-b", n: "ov_r1", lane: "车道 2", t0: NOW - 1200, t1: NOW + 2400, g: [0], st: "run"},
    ];
    const O = ovCtx(D0, RR); page(O, "#/");
    run(O, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    const otl = el(O, "tlbox").innerHTML; clean(otl, "总览双道运行条");
    const boxOf = name => {
      const m = otl.match(new RegExp(`<rect x="([^"]+)" y="([^"]+)" width="([^"]+)" height="([^"]+)"[^>]*data-tip="[^"]*${name}`));
      ok(m, "找不到 " + name);
      return {y: +m[2], h: +m[4]};
    };
    const b0 = boxOf("ov_r0"), b1 = boxOf("ov_r1"), [top, bot] = b0.y < b1.y ? [b0, b1] : [b1, b0];
    ok(bot.y - (top.y + top.h) - 1.5 >= 1.5 - 0.01, `总览双道扣 1.5px 本人描边净空不足：${JSON.stringify([top, bot])}`);
    // 普通轨道宽窗（170h）下短任务不重叠、聚合成簇
    D0.occ["srv-a"] = Array.from({length: 15}, (_, i) => ({
      p: "proj-a", n: `ov_s${i}`, lane: "车道 1", t0: NOW - 10 * H + i * 180, t1: NOW - 10 * H + i * 180 + 120, g: [0], st: "done",
    }));
    const O2 = ovCtx(D0, RR); page(O2, "#/");
    run(O2, `TL.v = {a: ${-85 * H}, b: ${85 * H}}; drawTimeline()`);
    const o2 = el(O2, "tlbox").innerHTML; clean(o2, "总览 170h 宽窗短任务");
    has(o2, 'class="tl-more"', "总览普通轨道宽窗下高密度短任务应聚合成簇");
    has(tips(o2), "ov_s0", "总览聚合条悬停应保留成员名");
  });
  t("timeline", "#178 占用行（工作台卡行与项目页同机别的项目）共用防叠与聚合，超 6 道合成「+N 个」", () => {
    const mkOcc = n => Array.from({length: n}, (_, i) => ({p: "proj-b", n: `occ_${i}`, lane: "车道 1", t0: NOW - 1800 + i * 30, t1: NOW + 1800 + i * 30, g: [0], st: "run"}));
    const O = ovCtx(clone(OV), RR); page(O, "#/");
    run(O, `D.occ["srv-a"] = ${JSON.stringify(mkOcc(8))}; TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    const otl = el(O, "tlbox").innerHTML; clean(otl, "工作台高重叠占用");
    has(otl, 'class="tl-more"', "工作台占用行应出聚合条");
    has(otl, ">+3 个</text>", "工作台占用行应聚合多出的 3 条");
    has(tips(otl), "另有 3 个重叠任务", "工作台聚合条悬停明细");
    const P2 = pjCtx(clone(PJ), {...EVN, occ: {"srv-a": mkOcc(8)}});
    run(P2, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    const ptl = el(P2, "tlbox").innerHTML; clean(ptl, "项目页同机别的项目高重叠");
    has(ptl, 'class="tl-more"', "项目页 othersRow 应出聚合条");
    has(ptl, ">+3 个</text>", "项目页 othersRow 应聚合多出的 3 条");
  });
  t("timeline", "#143 左右平移视图时道号与行高不变；项目页拖动期间锁行结构、松手后收紧", () => {
    // 1. 工作台：srv-a 卡 0 有多条重叠任务，只平移视图（不触发拖动）使最早一条滑出窗口，同一条任务的 y 与整图高度不变
    const O = ovCtx(clone(OV), RR); page(O, "#/");
    const ovOcc = [
      {p: "proj-a", n: "early_0", lane: "车道 1", t0: NOW - 7200, t1: NOW - 3000, g: [0], st: "done"},
      {p: "proj-b", n: "mid_1", lane: "车道 1", t0: NOW - 5400, t1: NOW - 1200, g: [0], st: "done"},
      {p: "proj-a", n: "late_2", lane: "车道 1", t0: NOW - 4800, t1: NOW + 600, g: [0], st: "run"},
    ];
    run(O, `D.occ["srv-a"] = ${JSON.stringify(ovOcc)}; TL.v = {a: ${-3 * H}, b: ${H}}; drawTimeline()`);
    const svgH = X => Number((el(X, "tlbox").innerHTML.match(/<svg[^>]*height="([^"]+)"/) || [])[1]);
    const barY = (X, name) => {
      const m = el(X, "tlbox").innerHTML.match(new RegExp(`<rect x="[^"]+" y="([^"]+)"[^>]*data-tip="[^"]*${name}`));
      ok(m, "找不到任务条 " + name); return +m[1];
    };
    const h1 = svgH(O), y1 = barY(O, "late_2");
    // 向右平移使 early_0 完全滑出视图
    run(O, `TL.v = {a: ${-2600}, b: ${-2600 + 4 * H}}; drawTimeline()`);
    const h2 = svgH(O), y2 = barY(O, "late_2");
    ok(h1 === h2 && y1 === y2, `工作台平移后高度或道号跳动：h ${h1}→${h2}, y ${y1}→${y2}`);
    // 2. 项目页：拖动锁期间平移到无任务区间，行数、图高与左栏宽不收缩；松手解锁后收紧
    const A = pjCtx(clone(PJ), EVN);
    run(A, `TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);
    const ph0 = svgH(A), pl0 = run(A, "TL.g.L"), rows0 = (el(A, "tlbox").innerHTML.match(/<text class="lab"/g) || []).length;
    run(A, `tlLock(); TL.v = {a: ${20 * H}, b: ${28 * H}}; drawTimeline()`);
    const ph1 = svgH(A), pl1 = run(A, "TL.g.L"), rows1 = (el(A, "tlbox").innerHTML.match(/<text class="lab"/g) || []).length;
    ok(ph1 >= ph0 && pl1 >= pl0 && rows1 >= rows0, `项目页拖动中不该收缩：h ${ph0}→${ph1}, L ${pl0}→${pl1}, rows ${rows0}→${rows1}`);
    // 松手解锁后重画，允许收紧
    run(A, "TL.lk = null; drawTimeline()");
    const ph2 = svgH(A);
    ok(ph2 <= ph1, `松手后应允许收紧：${ph1}→${ph2}`);
  });
  t("timeline", "#207 总览与主机页时间线：有纯 CPU 任务的主机动态显示 CPU 行，无则不画，仅纯 CPU 主机可渲染", () => {
    const O = ovCtx(clone(OV), RR);
    page(O, "#/");
    const tl = el(O, "tlbox").innerHTML;
    clean(tl, "总览含纯 CPU 时间线");
    has(tl, 'aria-label="srv-a CPU"', "总览有纯 CPU 任务的主机应画 CPU 行");
    ok(!tl.includes('aria-label="借 OWNER CPU"'), "总览无纯 CPU 任务的主机不该画 CPU 行");
    has(tl, 'class="tl-hgrp"', "总览时间线应按主机分组渲染");
    has(tl, 'class="tl-hgrp alt"', "总览多主机时间线应有交替斑马底纹分组");
    has(tl, 'class="tl-hbg"', "总览主机分组应含整组底纹矩形");
    has(tl, 'class="tl-hind"', "总览主机分组应含左侧竖向指示条");
    has(tl, 'class="tl-hn"', "总览主机短名应有主文字层级");
    has(tl, 'class="tl-hs"', "总览轨道后缀应有次级文字层级");
    const tp = tips(tl);
    has(tp, "cpu_eval_s1", "总览 CPU 行应画在跑的纯 CPU 任务");
    has(tp, "· 纯 CPU", "纯 CPU 任务悬停应写「纯 CPU」");
    ok(!tp.includes("· 卡 \n") && !tp.endsWith("· 卡 "), "纯 CPU 任务悬停不该出现空的「卡 」");
    // 主机页：srv-a 有 CPU 行，srv-b 无 CPU 行
    page(O, "#/host/srv-a");
    const ha = el(O, "tlbox").innerHTML;
    clean(ha, "srv-a 主机页时间线");
    has(ha, ">CPU</text>", "主机页有纯 CPU 任务应画 CPU 行");
    has(tips(ha), "cpu_eval_s1", "主机页 CPU 行含纯 CPU 任务条");
    page(O, "#/host/srv-b");
    const hb = el(O, "tlbox").innerHTML;
    clean(hb, "srv-b 主机页时间线");
    ok(!hb.includes(">CPU</text>"), "主机页无纯 CPU 任务不该画 CPU 行");
    // 仅有纯 CPU 任务且无 GPU 卡的主机：TLH 仍成立并正常渲染 CPU 行
    const D0 = clone(OV);
    D0.hosts = [D0.hosts[0]];
    D0.hosts[0].status.info.gpus = [];
    D0.occ = {"srv-a": [{p: "proj-a", n: "cpu_only_job", lane: "车道 1", t0: NOW - H, t1: NOW + H, g: [], st: "run"}]};
    const O0 = ovCtx(D0, RR);
    page(O0, "#/host/srv-a");
    const h0 = el(O0, "tlbox")?.innerHTML || "";
    clean(h0, "仅纯 CPU 主机时间线");
    has(h0, ">CPU</text>", "仅纯 CPU 主机应正常渲染 CPU 行");
    has(tips(h0), "cpu_only_job", "仅纯 CPU 主机应含任务条");
    has(tips(h0), "· 纯 CPU", "仅纯 CPU 主机悬停应写「纯 CPU」");
  });
  t("timeline", "#244 项目页「别的项目」行包含纯 CPU 任务，条标签与悬停清晰区分纯 CPU 与 GPU 卡号", () => {
    const oc = [
      {p: "proj-b", n: "beta_gpu_s0", lane: "车道 1", t0: NOW - 3 * H, t1: NOW - H, g: [0], st: "done"},
      {p: "proj-b", n: "beta_cpu_s1", lane: "车道 2", t0: NOW - H, t1: NOW + 2 * H, g: [], st: "run"},
    ];
    const P = pjCtx(clone(PJ), {...EVN, occ: {"srv-a": oc}});
    run(P, `TL.v = {a: ${-3 * H}, b: ${3 * H}}; drawTimeline()`);
    const tl = el(P, "tlbox").innerHTML, tp = tips(tl);
    clean(tl, "项目页别的项目含纯 CPU 任务");
    has(tl, "proj-b [CPU] beta_cpu_s1", "项目页别的项目行纯 CPU 任务条应标 [CPU]");
    has(tp, "含 GPU 与纯 CPU 任务", "项目页别的项目行标题悬停应注明含纯 CPU 任务");
    has(tp, "beta_gpu_s0", "项目页别的项目行应含 GPU 任务悬停");
    has(tp, "· 卡 0", "项目页别的项目行 GPU 任务悬停应写卡序号");
    has(tp, "beta_cpu_s1", "项目页别的项目行应含纯 CPU 任务悬停");
    has(tp, "· 纯 CPU", "项目页别的项目行纯 CPU 任务悬停应写「纯 CPU」");
    ok(!tp.includes("· 卡 \n") && !tp.endsWith("· 卡 "), "项目页别的项目行纯 CPU 任务悬停不该出现空的「卡 」");
  });
  t("timeline", "#247 历史多道并发但当前窗口仅 1 道时 othersRow 紧凑居中、事件带留微间距、依赖线柔化并可一键开关", () => {
    // 1. 30 天内历史曾有 6 道并发，但当前 24h 窗口仅 1 道时，othersRow 按可见任务收紧为 16px、单条居中贴合灰线与标签
    const hist6 = Array.from({length: 6}, (_, i) => ({p: "proj-b", n: `old_${i}`, lane: "车道 1", t0: NOW - 15 * 86400 - 3600, t1: NOW - 15 * 86400 + 3600, g: [0], st: "done"}));
    const cur1 = [{p: "proj-b", n: "now_one", lane: "车道 1", t0: NOW - 3600, t1: NOW + 3600, g: [0], st: "run"}];
    const P = pjCtx(clone(PJ), {...EVN, occ: {"srv-a": [...hist6, ...cur1]}});
    run(P, `TL.v = {a: ${-6 * H}, b: ${18 * H}}; drawTimeline()`);
    const tl = el(P, "tlbox").innerHTML; clean(tl, "#247 紧凑 othersRow");
    const ocH = run(P, 'TL.last.rows.get("occ:srv-a")');
    ok(ocH === 16, `当前窗口仅 1 道时 othersRow 应为 16px，实际 ${ocH}`);
    const lineY = Number((tl.match(/<rect x="[^"]+" y="([^"]+)" width="[^"]+" height="1" fill="var\(--line\)"\/>/) || [])[1]);
    const barM = tl.match(/<rect x="[^"]+" y="([^"]+)" width="[^"]+" height="([^"]+)" rx="3" fill="transparent" stroke="var\(--fg\)"[^>]*data-tip="[^"]*now_one/);
    ok(barM && Number.isFinite(lineY), "找不到 now_one 任务条或灰线");
    const barMid = Number(barM[1]) + Number(barM[2]) / 2;
    ok(Math.abs(barMid - (lineY + 0.5)) <= 1, `单道任务条中心(${barMid})应贴合灰线(${lineY + 0.5})`);
    // 切到包含历史 6 道并发的窗口时照常展开为多道
    run(P, `TL.v = {a: ${-16 * 86400}, b: ${-14 * 86400}}; drawTimeline()`);
    const ocH6 = run(P, 'TL.last.rows.get("occ:srv-a")');
    ok(ocH6 >= 44, `历史 6 道并发窗口应展开多道，实际 ${ocH6}`);
    // 拖动期间部分并发任务滑出窗口，剩余任务的道号 y 与条高不跳动不膨胀；松手后再收紧为 16px
    const dragOcc = [
      ...Array.from({length: 5}, (_, i) => ({p: "proj-b", n: `short_${i}`, lane: "车道 1", t0: NOW - 7200, t1: NOW - 3600, g: [0], st: "done"})),
      {p: "proj-b", n: "long_5", lane: "车道 1", t0: NOW - 7200, t1: NOW + 3600, g: [0], st: "run"},
    ];
    const PD = pjCtx(clone(PJ), {...EVN, occ: {"srv-a": dragOcc}});
    run(PD, `TL.v = {a: ${-3 * H}, b: ${2 * H}}; drawTimeline()`);
    const longRect = X => {
      const m = el(X, "tlbox").innerHTML.match(/<rect x="[^"]+" y="([^"]+)" width="[^"]+" height="([^"]+)" rx="3" fill="transparent" stroke="var\(--fg\)"[^>]*data-tip="[^"]*long_5/);
      ok(m, "找不到 long_5 任务条"); return [+m[1], +m[2]];
    };
    const [y0, bh0] = longRect(PD), hDrag0 = run(PD, 'TL.last.rows.get("occ:srv-a")');
    run(PD, `tlLock(); TL.v = {a: ${-1800}, b: ${3 * H}}; drawTimeline()`);
    const [y1, bh1] = longRect(PD), hDrag1 = run(PD, 'TL.last.rows.get("occ:srv-a")');
    ok(y1 === y0 && bh1 === bh0 && hDrag1 === hDrag0, `拖动中 long_5 不该跳道或膨胀：y ${y0}→${y1}, bh ${bh0}→${bh1}, rowH ${hDrag0}→${hDrag1}`);
    run(PD, "TL.lk = null; drawTimeline()");
    const hDrag2 = run(PD, 'TL.last.rows.get("occ:srv-a")');
    ok(hDrag2 === 16, `松手后应按当前可见 1 道收紧为 16px，实际 ${hDrag2}`);
    // 同一次拖动先往前滑出 A、滑入与 A 重叠的 B，再不松手拖回同时看到 A 与 B 时，B 不得复用 A 的道号导致重叠遮盖
    const abOcc = [
      {p: "proj-b", n: "ov_A", lane: "车道 1", t0: NOW - 4 * H, t1: NOW - 2 * H, g: [0], st: "done"},
      {p: "proj-b", n: "ov_B", lane: "车道 1", t0: NOW - 3 * H, t1: NOW, g: [0], st: "done"},
    ];
    const PAB = pjCtx(clone(PJ), {...EVN, occ: {"srv-a": abOcc}});
    run(PAB, `TL.v = {a: ${-5 * H}, b: ${-3.5 * H}}; drawTimeline()`);           // 仅见 A（k=0）
    run(PAB, `tlLock(); TL.v = {a: ${-1.5 * H}, b: ${H}}; drawTimeline()`);      // 拖到仅见 B（应避开 A 的道 0 → k=1）
    run(PAB, `TL.v = {a: ${-4 * H}, b: ${-H}}; drawTimeline()`);                 // 不松手拖回同时见 A 与 B
    const yOf = name => {
      const m = el(PAB, "tlbox").innerHTML.match(new RegExp(`<rect x="[^"]+" y="([^"]+)"[^>]*data-tip="[^"]*${name}`));
      ok(m, "找不到 " + name); return +m[1];
    };
    ok(yOf("ov_A") !== yOf("ov_B") && run(PAB, 'TL.last.rows.get("occ:srv-a")') >= 26, `同次拖动往返后 A 与 B 不应撞在同一道：yA=${yOf("ov_A")}, yB=${yOf("ov_B")}`);
    // 2. 主机表头事件带（ev）底部留出微间距：hostRow 高 36px，事件带画在 y + 23（高 8px），距行底留 5px
    const evH = run(P, `TL.v = {a: ${-6 * H}, b: ${18 * H}}; drawTimeline(); TL.last.rows.get("host:srv-a")`);
    ok(evH === 36, `有事件的主机表头应为 36px，实际 ${evH}`);
    // 3. 依赖线默认极淡虚线且工具栏有「依赖线」开关；无依赖项目不显示开关；关掉常驻线后悬停仍高亮上下游
    has(pgHtml, "stroke-opacity: .14; stroke-dasharray: 2 2;", "默认依赖线应柔化为极淡虚线");
    has(pgHtml, "#tlbox.nodep:not(.dh) .dl.k { display: none; }", "关闭常驻线且未悬停时隐藏关键线");
    has(pgHtml, "stroke-dasharray: none;", "悬停高亮上下游应恢复实线");
    const D1 = pjCtx(J("project_deps.json"), EVN); app(D1);
    run(D1, `TL.v = {a: ${-10 * H}, b: ${8 * H}}; drawTimeline()`);
    has(el(D1, "tlbar").innerHTML, 'data-tldep aria-pressed="true"', "有依赖时工具栏应显示「依赖线」按钮且默认开启");
    ok(!el(D1, "tlbox").classList.contains("nodep"), "默认开启时不该带 nodep");
    const depBtn = {dataset: {tldep: ""}, matches: s => s.includes("data-tldep"), closest(s) { return s.includes("data-tldep") ? this : null; }};
    fire(D1, "click", depBtn);
    ok(el(D1, "tlbox").classList.contains("nodep"), "点「依赖线」后应隐藏常驻线（加 nodep）");
    has(el(D1, "tlbar").innerHTML, 'data-tldep aria-pressed="false"', "关闭后 aria-pressed 应为 false");
    run(D1, "DEPH.id = 'dp_tr3'; drawTimeline()");
    ok(el(D1, "tlbox").classList.contains("nodep") && el(D1, "tlbox").classList.contains("dh"), "关闭常驻线时悬停仍应加 dh 高亮上下游");
    const N = clone(PJ); N.jobs.forEach(j => delete j.deps);
    const D0 = pjCtx(N, EVN); app(D0); run(D0, "drawTimeline()");
    ok(!el(D0, "tlbar").innerHTML.includes("data-tldep"), "无依赖项目不该显示「依赖线」按钮");
  });
  /* ---------- #257 时间线双刻度轴与工作台多主机（8 台+）浏览效率优化 ---------- */
  t("timeline", "#257 高时间线（H > 400）顶部与底部共用 tlTicks 渲染双刻度轴，矮时间线仅底部刻度", () => {
    const C = mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js"});
    const mkRows = n => Array.from({length: n}, (_, i) => ({key: `r:${i}`, h: 20, gap: 2, sep: false, draw: () => ""}));
    // 矮时间线（4 行，H <= 400）：仅底部刻度
    const low = run(C, `tlSvg(document.getElementById("tlbox"), ${JSON.stringify(mkRows(4))}.map(r => ({...r, draw: () => ""})))`);
    ok(!low.includes("tl-tick-top"), "矮时间线不应出现顶部刻度");
    ok(low.includes("tl-tick-bot"), "矮时间线应有底部刻度");
    // 高时间线（22 行，H > 400）：顶部与底部双刻度，且刻度数量与文字完全一致
    const high = run(C, `tlSvg(document.getElementById("tlbox"), ${JSON.stringify(mkRows(22))}.map(r => ({...r, draw: () => ""})))`);
    const topTicks = [...high.matchAll(/class="tl-tick tl-tick-top"[^>]*>([^<]+)<\/text>/g)].map(m => m[1]);
    const botTicks = [...high.matchAll(/class="tl-tick tl-tick-bot"[^>]*>([^<]+)<\/text>/g)].map(m => m[1]);
    ok(topTicks.length >= 2, "高时间线应渲染顶部刻度：" + topTicks.length);
    ok(JSON.stringify(topTicks) === JSON.stringify(botTicks), "顶底刻度应完全一致：" + JSON.stringify({topTicks, botTicks}));
    clean(high, "#257 高时间线双刻度");
  });

  // #602：图没变不重写。#650：拖动、滚轮、缩放、改窗口宽时每帧按当前窗口画。给 tlbox 的 innerHTML 加计数，定时器与下一帧排进队列手动跑（桩里的 setTimeout、requestAnimationFrame 不触发）
  function tlCount(C) {
    const box = el(C, "tlbox"), L = {};
    let n = 0, v = box.innerHTML;
    Object.defineProperty(box, "innerHTML", {get: () => v, set: x => { n++; v = x; }});
    box.addEventListener = (type, fn) => { (L[type] ||= []).push(fn); };
    box.setPointerCapture = () => {};
    box._tl = 0; box._tlh = null;                     // 页面装进来时已画过、绑过：重新绑到计数的监听上，下一次照画
    run(C, `Q = []; QI = 0; const q = raf => f => { const e = {f, raf, id: ++QI}; Q.push(e); return e.id; };
      setTimeout = q(false); requestAnimationFrame = q(true); clearTimeout = cancelAnimationFrame = id => { for (const e of Q) if (e.id === id) e.f = null; };
      flush = () => { while (Q.length) { const e = Q.shift(); if (e.f) e.f(); } };
      frame = () => { const fs = Q.filter(e => e.raf); Q = Q.filter(e => !e.raf); for (const e of fs) if (e.f) e.f(); };`);     // frame：只跑排到下一帧的
    return {n: () => n, L};
  }
  t("timeline", "时间线：数据与窗口没变时 render(false)、render(\"keep\") 不重写图，换一轮数据才重画（#602）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    const n0 = c.n();
    ok(n0 >= 1, "首屏应画一次");
    run(C, "render(false); render('keep'); render(false); flush()");
    ok(c.n() === n0, `没变却重写了 ${c.n() - n0} 次`);
    run(C, `D.generated = ${NOW} + 600; render(false); flush()`);
    ok(c.n() === n0 + 1, `换一轮数据应重画一次：${c.n() - n0}`);
    const P2 = pjCtx(clone(PJ), EVN), p = tlCount(P2);
    run(P2, "drawTimeline()"); const m = p.n(); run(P2, "drawTimeline(); drawTimeline()");
    ok(p.n() === m, `项目页图没变却重写了 ${p.n() - m} 次`);
  });
  t("timeline", "时间线：拖动中每帧按当前窗口画（左右各多画半个窗口宽），松手后照看的窗口整张画一次（#650/#1744）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    const n0 = c.n(), r0 = run(C, "tlRange()"), tgt = {closest: () => null};
    c.L.pointerdown[0]({button: 0, clientX: 600, target: tgt});
    for (let i = 1; i <= 10; i++) {
      c.L.pointermove[0]({clientX: 600 - 20 * i, pointerId: 1, target: tgt}); run(C, "flush()");
      const g = run(C, "[TL.g.t0, TL.g.t1, tlRange().t0, tlRange().t1, TL.pb.k]");
      ok(Math.abs(g[0] - g[2]) < 1 && Math.abs(g[1] - g[3]) < 1, `第 ${i} 帧画的窗口没跟上：${JSON.stringify(g)}`);
      ok(g[4] === 0.5, `拖着平移时应左右各多画半个窗口宽：k=${g[4]}`);
    }
    ok(c.n() >= n0 + 10, `拖动 10 帧应每帧都画：写了 ${c.n() - n0} 次`);
    const html = el(C, "tlbox").innerHTML;
    ok(html.includes('class="tl-pan"'), "绘图区应包在平移层里");
    const r1 = run(C, "tlRange()");
    ok(r1.t0 > r0.t0, "往左拖应看更晚的");
    c.L.pointerup[0]({}); run(C, "flush()");
    ok(run(C, "TL.pb.k") === 0 && !run(C, "tlBusy()"), "松手后应按看的窗口整张画（不再多画）");
  });
  t("timeline", "时间线：拖着平移在多画的范围内只挪平移层不重画，用完七成再画；缩放每帧重画（#650）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C), box = el(C, "tlbox");
    run(C, "render(true); flush()");
    const tgt = {closest: () => null};
    c.L.pointerdown[0]({button: 0, clientX: 600, target: tgt});
    c.L.pointermove[0]({clientX: 590, pointerId: 1, target: tgt}); run(C, "flush()");
    // 桩里找不到各块（querySelector 给 null）：装上假的块与平移层，走浏览器里的那条路
    const pan = {attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, removeAttribute(k) { delete this.attrs[k]; }};
    box._tle = new Map([["", {setAttribute() {}}], ...[...box._tlp.keys()].map(k => [k, {innerHTML: ""}])]); box._tlpan = [pan]; box.isConnected = true;
    run(C, "DRAWS = 0; { const d0 = TL.cfg.draw; TL.cfg.draw = () => { DRAWS++; d0(); }; }");
    const g = run(C, "TL.g"), span = g.t1 - g.t0;
    c.L.pointermove[0]({clientX: 590 - g.PW * .3, pointerId: 1, target: tgt}); run(C, "flush()");
    ok(run(C, "DRAWS") === 0, "多画的范围内平移不该重画");
    const dx = run(C, "TL.dx"), want = -g.PW * (run(C, "tlRange().t0") - g.t0) / span;
    ok(Math.abs(dx - want) < .01 && /^translate\(-?[\d.]+,0\)$/.test(pan.attrs.transform || ""), `平移层应挪 ${want}：${dx}，${pan.attrs.transform}`);
    c.L.pointermove[0]({clientX: 590 - g.PW * .8, pointerId: 1, target: tgt}); run(C, "flush()");
    ok(run(C, "DRAWS") === 1 && !pan.attrs.transform, "用过七成应按新窗口重画一次，平移归零");
    c.L.pointerup[0]({}); run(C, "flush()");
    const d1 = run(C, "DRAWS"), ev = o => ({deltaMode: 0, deltaX: 0, deltaY: 0, preventDefault() {}, ...o});
    for (let i = 0; i < 3; i++) { c.L.wheel[0](ev({ctrlKey: true, deltaY: -20, clientX: 600})); run(C, "frame()"); }
    ok(run(C, "DRAWS") === d1 + 3, `缩放 3 下应各画一次：${run(C, "DRAWS") - d1}`);
    ok(Math.abs(run(C, "TL.g.t1 - TL.g.t0") - run(C, "tlRange().t1 - tlRange().t0")) < 1, "缩放后画的宽度应与看的窗口一致（条与刻度不变形）");
  });
  t("timeline", "时间线：tlSvg 多画时行名与右边距按看的窗口、绘图区按多画的范围，块各自包一层 data-tp（#650）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    run(C, "render(true)");
    const r = run(C, `(() => { const box = document.getElementById("tlbox"), R = tlRange(), span = R.t1 - R.t0, got = {};
      const rows = [{key: "a", h: 20, sep: true, draw: (y, h, c) => { got.d = [c.t0, c.t1, c.vt0, c.vt1]; return '<rect class="pl"/>'; }, lab: (y, h, c) => { got.l = [c.t0, c.t1]; return '<text class="lb">名</text>'; }},
                    {key: "b", h: 20, draw: () => '<rect class="pl2"/>'}];
      const out = {}, html = tlSvg(box, rows, {range: R, ov: 1, out});
      return {span, R, got, html, parts: out.parts.map(([k]) => k)}; })()`);
    ok(Math.abs(r.got.d[0] - (r.R.t0 - r.span)) < 1 && Math.abs(r.got.d[1] - (r.R.t1 + r.span)) < 1, "draw 应拿多画的范围：" + JSON.stringify(r.got.d));
    ok(Math.abs(r.got.d[2] - r.R.t0) < 1 && Math.abs(r.got.l[0] - r.R.t0) < 1 && Math.abs(r.got.l[1] - r.R.t1) < 1, "lab 与 vt0/vt1 应是看的窗口：" + JSON.stringify(r.got));
    ok(JSON.stringify(r.parts) === JSON.stringify(["cp", "ax", "al", "un", "r0", "r1", "l0", "l1", "mk", "ms"]), JSON.stringify(r.parts));
    const pans = r.html.split('class="tl-pan"').slice(1);
    ok(pans.some(x => x.includes('class="pl"')) && !pans.some(x => x.split("</g></g>")[0].includes('class="lb"')), "绘图区的条该在平移层里，行名不在");
    ok(r.html.indexOf('data-tp="l0"') < r.html.indexOf('data-tp="r0"'), "行名先于绘图区");
    clean(r.html, "多画的 tlSvg");
  });
  t("timeline", "时间线：逐块更新只写变了的块，拖着平移时左栏行名不重写；忙时图例不因只画看得见的行而少项（#650）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C), box = el(C, "tlbox");
    // 桩里没有选择器：按 innerHTML 里的 data-tp 造各块的假元素，记每块写了几次
    const W = {};
    const mk = k => { let v = ""; const e = {dataset: {tp: k}, setAttribute() {}, removeAttribute() {}}; Object.defineProperty(e, "innerHTML", {get: () => v, set: x => { W[k] = (W[k] || 0) + 1; v = x; }}); return e; };
    box.querySelector = q => q === "svg" ? {setAttribute() {}} : null;
    box.querySelectorAll = q => q === "[data-tp]" ? [...box.innerHTML.matchAll(/data-tp="([^"]+)"/g)].map(m => mk(m[1])) : [];
    run(C, "render(true); flush()");
    ok(box._tle && box._tle.size > 5, "各块应找得到");
    const n0 = c.n();
    for (const k in W) delete W[k];
    run(C, "drawTimeline(); flush()");
    ok(c.n() === n0 && !Object.keys(W).length, "没变时一块都不该写：" + JSON.stringify(W));
    run(C, "TL.wh = 1; tlZoom(0.9); flush()");
    ok(c.n() === n0, "结构没变时缩放不该整张写");
    ok(Object.keys(W).some(k => /^r\d+$/.test(k)) && W.ax, "缩放应改绘图区与刻度：" + JSON.stringify(W));
    ok(!Object.keys(W).some(k => /^l\d+$/.test(k)), "缩放、平移不该重写左栏行名：" + JSON.stringify(W));
    run(C, "TL.seen.add('zz_test')");
    run(C, "drawTimeline(); flush()");
    ok(run(C, "TL.seen.has('zz_test')"), "忙时图例应并上之前画到的");
    run(C, "TL.wh = 0; drawTimeline(); flush()");
    ok(!run(C, "TL.seen.has('zz_test')"), "静下来整张画后图例按这次的");
  });
  t("timeline", "时间线：改窗口宽时每帧跟着画，停下后再整张画一次（#650）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    const n0 = c.n(), box = el(C, "tlbox");
    box.clientWidth = 700; run(C, "tlResize()");
    ok(run(C, "tlBusy()") === true, "改宽中应算忙");
    run(C, "frame()");
    ok(c.n() === n0 + 1 && run(C, "TL.g.W") === 700, `改宽的那一帧就应按新宽画：${c.n() - n0}，W=${run(C, "TL.g.W")}`);
    run(C, "flush()");
    ok(run(C, "tlBusy()") === false, "停下后不再算忙");
  });
  t("timeline", "时间线：拖着往前看超出已取的天数时马上去取，不等松手（#650）", () => {
    const P2 = pjCtx(clone(PJ), EVN);
    run(P2, `EVOK = true; EV_DAYS = 2; EV_INFLIGHT = 0; CALLS = []; loadEvents = n => { CALLS.push(n); return Promise.resolve(false); };
      TL.v = {a: -5 * 86400, b: -4 * 86400}; TL.d = {x: 0, r: tlRange(), moved: true}; tlLock(); ensureEvents()`);
    ok(run(P2, "CALLS.length") === 1 && run(P2, "CALLS[0]") === 7, "项目页拖着时应去取 7 天的事件：" + JSON.stringify(run(P2, "CALLS")));
    const C = ovCtx(clone(OV), RR, "#/");
    run(C, `D.occ_days = 2; CALLS = []; loadOverviewOcc = n => { CALLS.push(n); return Promise.resolve(false); };
      TL.v = {a: -5 * 86400, b: -4 * 86400}; TL.d = {x: 0, r: tlRange(), moved: true}; tlLock(); ensureOverviewOcc()`);
    ok(run(C, "CALLS.length") === 1, "工作台拖着时应去取 7 天的占用：" + JSON.stringify(run(C, "CALLS")));
  });

  // #619 审查：滚轮后 250ms 内点预设，忙碌标记要一并清掉；预览只移动绘图区；预览期间滚轮缩放的锚点按当前窗口换算
  t("timeline", "时间线：滚轮后马上点预设，忙碌标记清掉、照常重画（#602 审查）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    c.L.wheel[0]({ctrlKey: true, deltaY: -40, deltaX: 0, deltaMode: 0, clientX: 600, preventDefault() {}});
    ok(run(C, "tlBusy()") === true, "滚轮中应算忙");
    run(C, "tlClick({dataset: {tl: 'day'}}); flush()");
    ok(run(C, "tlBusy()") === false, "点了预设后仍算忙：之后的刷新都画不出来");
    const n = c.n(); run(C, `D.generated = ${NOW} + 600; render(false); flush()`);
    ok(c.n() === n + 1, `点预设后换一轮数据应重画：${c.n() - n}`);
  });
  t("timeline", "时间线：横向平移预览中缩放，锚点按当前窗口换算（#602 审查）", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    const g = run(C, "TL.g"), ev = o => ({deltaMode: 0, deltaX: 0, deltaY: 0, preventDefault() {}, ...o});
    c.L.wheel[0](ev({deltaX: 160, clientX: 600}));
    const r1 = run(C, "tlRange()"), anchor = (r1.t0 + r1.t1) / 2;
    ok(Math.abs(r1.t0 - g.t0) > 600, "横向滚动应平移了窗口");
    c.L.wheel[0](ev({ctrlKey: true, deltaY: 30, clientX: g.L + g.PW / 2}));
    const r2 = run(C, "tlRange()"), mid = (r2.t0 + r2.t1) / 2;
    ok(Math.abs(mid - anchor) < 2, `缩放应以光标处（当前窗口中点）为锚：差 ${Math.round(mid - anchor)} 秒`);
  });
  t("timeline", "时间线拖动防误选下方文字（#752）：鼠标 pointerdown 拦默认选区、触屏不拦、tlCover 禁选字", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    const c = tlCount(C);
    run(C, "render(true); flush()");
    const mkEvt = (extra = {}) => {
      const ev = {button: 0, pointerType: "mouse", pointerId: 1, clientX: 400, prevented: false,
                  target: {closest: () => null}, preventDefault() { this.prevented = true; }, ...extra};
      return ev;
    };
    // 1) 鼠标按下时间线主体：应调用 preventDefault()，避免拖出边界选中下方文字
    const em = mkEvt();
    c.L.pointerdown[0](em);
    ok(em.prevented === true, "鼠标 pointerdown 应调用 preventDefault()");
    // 2) 拖动越过 4px：tlCover 罩子样式应包含 user-select:none 与 -webkit-user-select:none
    c.L.pointermove[0](mkEvt({clientX: 420}));
    const css = run(C, "TL.cv && TL.cv.style.cssText || ''");
    ok(css.includes("user-select:none") && css.includes("-webkit-user-select:none"), `tlCover 缺少禁选样式：${css}`);
    c.L.pointerup[0](mkEvt());
    // 3) 触屏 pointerdown：绝不调用 preventDefault()，保留 touch-action: pan-y 纵向滚动
    const et = mkEvt({pointerType: "touch"});
    c.L.pointerdown[0](et);
    ok(et.prevented === false, "触屏 pointerdown 不应调用 preventDefault()");
    c.L.pointerup[0](et);
    // 4) 点在时间线按钮上或右键：不调用 preventDefault()
    const eb = mkEvt({target: {closest: s => s.includes("[data-tz]") ? {} : null}});
    c.L.pointerdown[0](eb);
    ok(eb.prevented === false, "点在 [data-tz] 按钮上不应拦默认行为");
    const er = mkEvt({button: 2});
    c.L.pointerdown[0](er);
    ok(er.prevented === false, "右键 pointerdown 不应拦默认行为");
  });
  t("timeline", "#905 总览时间线拖动过画缓冲（B.k=0.5）照常多画缓冲区内容但不污染图例 seen", () => {
    const D0 = clone(OV);
    D0.hosts[0].lease_end = NOW + 3.5 * H;
    D0.occ = {
      "srv-a": [
        {p: "proj-a", n: "buf_failed_job", lane: "车道 1", t0: NOW - 3.5 * H, t1: NOW - 2.5 * H, g: [0], st: "failed"},
        {p: "proj-a", n: "vis_run_job", lane: "车道 1", t0: NOW - H, t1: NOW + H, g: [0], st: "run"},
      ],
      "srv-b": [],
    };
    const C = ovCtx(D0, RR, "#/");
    run(C, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    ok(run(C, "TL.pb.k") === 0, "静止帧应无过画缓冲");
    const key0 = el(C, "tlkey").innerHTML;
    has(key0, "在跑", "静止帧图例应含当前可视窗口内的在跑条");
    ok(!key0.includes(">失败<") && !key0.includes("到期截止"), `静止帧图例不应含窗口外条目：${key0}`);
    // 开启拖动过画缓冲（B.k = 0.5，缓冲区间 [NOW - 4H, NOW + 4H] 覆盖 buf_failed_job 与 lease_end）
    run(C, "TL.d = {x: 0, r: tlRange(), moved: true}; tlLock(); drawTimeline()");
    ok(run(C, "TL.pb.k") === 0.5, "拖动平移应启用过画缓冲 B.k=0.5");
    const svg1 = el(C, "tlbox").innerHTML, key1 = el(C, "tlkey").innerHTML;
    has(svg1, "buf_failed_job", "过画缓冲仍应绘制缓冲区内的任务条以支持平滑平移");
    has(svg1, "tl-expiry", "过画缓冲仍应绘制缓冲区内的到期线");
    ok(key1 === key0, `总览拖动过画态图例不应闪现窗口外条目：\n静止=${key0}\n拖动=${key1}`);
    // 松手后恢复静止帧
    run(C, "TL.d = null; TL.lk = null; drawTimeline()");
    ok(run(C, "TL.pb.k") === 0 && el(C, "tlkey").innerHTML === key0, "松手后图例应与静止/拖动帧一致");
  });
  t("timeline", "#1081 总览共享清单时间线（管理员）：物理行池预计、池待领泳道、池筛选显隐、去重队列数与 stuck 提示", () => {
    const D0 = clone(J("overview_pool_timeline.json"));
    const C = ovCtx(D0, RR, "#/");
    run(C, "render(true); drawTimeline()");
    const viewHtml = el(C, "view").innerHTML;
    const svg = el(C, "tlbox").innerHTML;
    const key = el(C, "tlkey").innerHTML;
    const stuck = el(C, "tlstuck").innerHTML;
    has(viewHtml, "队列 2 条", "多机共享清单去重后标题栏应计为队列 2 条（非 0 条或翻倍）");
    has(svg, "pool_host_plan", "物理主机行应渲染 pool_plan 未来块");
    has(svg, "算力池预计落机", "物理主机行 pool_plan 块 tooltip 应注明算力池预计落机");
    has(svg, 'stroke-dasharray="3 2"', "pool_plan 块应使用虚线边框区分");
    ok(!svg.includes("池待领") && !svg.includes("pool-wait") && !svg.includes("pool_wait_2g"), "总览时间线不应再渲染池待领单独行（#2190）");
    ok(!svg.includes("pool CPU"), "池待领数据 g=[] 绝不能误判为物理机 CPU 行");
    has(key, "池预计", "视野内含 pool_plan 时图例应出现「池预计」");
    has(stuck, "缺少估时", "时间线区应露出受阻车道原因");
    has(stuck, "等待依赖任务", "时间线区应露出池等待项受阻原因");
    ok(!/NaN|undefined|null/.test(viewHtml + svg + stuck), "管理员视图不应出现 NaN/undefined/null");
    // 池筛选切到「其他主机」时隐藏该池物理主机行；切回该池或「全部」重新显示物理机池预计，且始终不渲染池待领单独行
    run(C, `TL_POOL = "__other__"; drawTimeline()`);
    ok(!el(C, "tlbox").innerHTML.includes("pool_host_plan") && !el(C, "tlbox").innerHTML.includes("池待领"), "切到非池筛选时池内物理机池预计应隐藏");
    run(C, `TL_POOL = "shared"; drawTimeline()`);
    has(el(C, "tlbox").innerHTML, "pool_host_plan", "切到对应池筛选时池内物理机池预计应显示");
    ok(!el(C, "tlbox").innerHTML.includes("池待领"), "切到对应池筛选时同样不渲染池待领单独行");
    run(C, `TL_POOL = ""; drawTimeline()`);
    has(el(C, "tlbox").innerHTML, "pool_host_plan", "切回全部时物理机池预计应重新显示");
  });
  t("timeline", "总览时间线 wait 悬停展示上游主机/任务与预计解锁时间，脱敏依赖不泄露，occItemEq 比较 wait", () => {
    const D0 = clone(J("overview_pool_timeline.json"));
    const now = D0.generated;
    const upEnd = now + 5400;
    const hostA = D0.hosts[0].id;
    D0.occ[hostA] = [
      {p: "proj-a", n: "A1", lane: "q", t0: now, t1: upEnd, g: [0], st: "run"},
      {p: "proj-a", n: "B1", lane: "q", t0: upEnd, t1: upEnd + 1800, g: [0], st: "plan", pool_plan: true, wait: [["proj-a", "A1"]]},
      {p: "proj-a", n: "B_anon", lane: "q", t0: upEnd + 1800, t1: upEnd + 3600, g: [0], st: "plan", pool_plan: true, wait: [[null, "他人任务"]]},
    ];
    const C = ovCtx(D0, RR, "#/");
    run(C, "render(true); drawTimeline()");
    const svg = el(C, "tlbox").innerHTML;
    const expectedAt = run(C, `tsMD(${upEnd}) === tsMD(${now}) ? tsHM(${upEnd}) : ts(${upEnd})`);
    const hostLabel = run(C, "hostShort(D.hosts[0])");
    has(svg, `等待 ${hostLabel} 的 A1 完成，预计 ${expectedAt} 解锁`, "单一可见上游依赖应展示主机、任务与预计解锁时间");
    has(svg, "等 他人任务 跑完才轮到", "脱敏依赖应仅显示他人任务占位");
    // 历史终态记录（done/failed/stop）不得被当作上游依赖预计解锁时间
    const D1 = clone(J("overview_pool_timeline.json"));
    const oldEnd = now - 3600;
    D1.occ[hostA] = [
      {p: "proj-a", n: "A_old", lane: "q", t0: oldEnd - 1800, t1: oldEnd, g: [0], st: "done"},
      {p: "proj-a", n: "A_fail", lane: "q", t0: oldEnd - 1800, t1: oldEnd, g: [0], st: "failed"},
      {p: "proj-a", n: "A_stop", lane: "q", t0: oldEnd - 1800, t1: oldEnd, g: [0], st: "stop"},
      {p: "proj-a", n: "A_over", lane: "q", t0: now - 3600, t1: now + 60, g: [0], st: "run", est_kind: "overrun"},
      {p: "proj-a", n: "B_hist", lane: "q", t0: now + 600, t1: now + 2400, g: [0], st: "plan", pool_plan: true, wait: [["proj-a", "A_old"]]},
      {p: "proj-a", n: "B_fail", lane: "q", t0: now + 2400, t1: now + 3600, g: [0], st: "plan", pool_plan: true, wait: [["proj-a", "A_fail"]]},
      {p: "proj-a", n: "B_stop", lane: "q", t0: now + 3600, t1: now + 4800, g: [0], st: "plan", pool_plan: true, wait: [["proj-a", "A_stop"]]},
      {p: "proj-a", n: "B_over", lane: "q", t0: now + 4800, t1: now + 6000, g: [0], st: "plan", pool_plan: true, wait: [["proj-a", "A_over"]]},
    ];
    const C1 = ovCtx(D1, RR, "#/");
    run(C1, "render(true); drawTimeline()");
    const svg1 = el(C1, "tlbox").innerHTML;
    has(svg1, "等 A_old 跑完才轮到", "仅存在 done 历史行时必须回退通用等待文案");
    has(svg1, "等 A_fail 跑完才轮到", "仅存在 failed 历史行时必须回退通用等待文案");
    has(svg1, "等 A_stop 跑完才轮到", "仅存在 stop 历史行时必须回退通用等待文案");
    has(svg1, "等 A_over 跑完才轮到", "上游 overrun 绘图兜底终点时必须回退通用等待文案");
    ok(!svg1.includes("解锁"), "历史终态记录与 overrun 兜底终点均不得展示预计解锁时间");
    // occItemEq 必须识别 wait 与 3 元素 any 差异
    ok(run(C, 'occItemEq({st:"plan",p:"a",n:"b",wait:[["a","u"]]}, {st:"plan",p:"a",n:"b",wait:[["a","u"]]}) === true'), "相同 wait 应相等");
    ok(run(C, 'occItemEq({st:"plan",p:"a",n:"b",wait:[["a","u"]]}, {st:"plan",p:"a",n:"b",wait:[["a","u","any"]]}) === false'), "不同长度 wait 项不得误判相等");
    ok(run(C, 'occItemEq({st:"plan",p:"a",n:"b",wait:[["a","u"]]}, {st:"plan",p:"a",n:"b",wait:[["a","v"]]}) === false'), "不同 wait 依赖不得误判相等");
  });
  t("timeline", "#1081 总览共享清单时间线（普通用户）：他人匿名斜纹虚线、队列数口径与零隐私泄露", () => {
    const D0 = clone(J("overview_pool_timeline_user.json"));
    const C = ovCtx(D0, RR, "#/");
    run(C, 'ME = {name: "amy", role: "user"}; render(true); drawTimeline()');
    const viewHtml = el(C, "view").innerHTML;
    const svg = el(C, "tlbox").innerHTML;
    const stuck = el(C, "tlstuck").innerHTML;
    has(viewHtml, "队列 2 条", "普通用户 shared_lists 为空但 pool.queue.lists=2 时仍应显示队列 2 条");
    ok(!svg.includes("池待领") && !svg.includes("pool-wait") && !svg.includes("pool_wait_2g"), "普通用户总览时间线同样不渲染池待领单独行（#2190）");
    has(svg, "pool_host_plan", "普通用户物理主机行本人池预计块应保留明细");
    has(svg, "他人占用", "普通用户视角物理主机行他人池预计块应显示为他人占用");
    has(svg, 'fill="url(#hatch)"', "普通用户视角他人池预计块应使用斜纹匿名样式");
    ok(!svg.includes("SECRET_OTHER_STUCK") && !stuck.includes("SECRET_OTHER_STUCK") && !viewHtml.includes("SECRET_OTHER_STUCK"),
       "普通用户视角绝不能泄露他人匿名 stuck 原因");
    ok(!/NaN|undefined|null/.test(viewHtml + svg + stuck), "普通用户视图不应出现 NaN/undefined/null");
  });
  t("timeline", "他人占用全状态中性灰斜纹隔离、图例斜纹样例与项目主色圆点", () => {
    const D0 = clone(J("overview_pool_timeline_user.json"));
    const now = D0.generated;
    const h = D0.hosts.find(x => (D0.occ?.[x.id] || []).length) || D0.hosts[0];
    D0.occ[h.id] = [
      {p: null, other: true, n: null, st: "done", g: [0], t0: now - 7200, t1: now - 4200},
      {p: null, other: true, n: null, st: "run", g: [0], t0: now - 3600, t1: now + 3600},
      {p: null, other: true, n: null, st: "plan", g: [0], t0: now + 3800, t1: now + 7200},
      {p: null, other: true, n: null, st: "plan", pool_plan: true, g: [0], t0: now + 7400, t1: now + 10800},
    ];
    const C = ovCtx(D0, RR, "#/");
    run(C, 'ME = {name: "amy", role: "user"}; render(true); drawTimeline()');
    const svg = el(C, "tlbox").innerHTML;
    const leg = el(C, "tllegend").innerHTML;
    has(svg, 'fill="url(#hatch)"', "他人占用已完成/排队/池预计应使用中性灰斜纹");
    has(svg, 'fill="url(#hatch-run)"', "他人占用运行中已跑进度段应使用稍深灰斜纹");
    has(svg, 'stroke-dasharray="3 2"', "他人占用排队/池预计应带虚线边框");
    ok(!svg.includes('fill:#fff">他人占用'), "他人占用条文字应使用 var(--fg) 而非 #fff");
    has(leg, "tl-oth-leg", "时间线图例他人占用应使用斜纹小样例容器");
    has(leg, 'fill="url(#hatch)"', "时间线图例他人占用应复用灰斜纹样例而非实心圆点");
    // 项目页独立标题与 othersRow：展示项目主色圆点且他人占用走统一灰斜纹
    const PD = clone(J("project.json"));
    const P = pjCtx(PD, {events: [], colors: {}, occ: {[PD.hosts[0].id]: [
      {p: null, other: true, n: null, st: "done", g: [0], t0: PD.generated - 5400, t1: PD.generated - 1800},
      {p: null, other: true, n: null, st: "run", g: [0], t0: PD.generated - 1200, t1: PD.generated + 2400},
    ]}});
    run(P, "render(true); drawTimeline()");
    has(el(P, "app").innerHTML, "pcol-dot", "项目页标题旁应展示项目主色圆点");
    has(el(P, "tlbox").innerHTML, 'fill="url(#hatch-run)"', "项目页 othersRow 运行中他人占用应使用灰斜纹进度段");
    ok(!el(P, "tlbox").innerHTML.includes('fill:#fff">他人占用'), "项目页 othersRow 他人占用文字应使用 var(--fg)");
    // 双页共用 projectColorDot：总览嵌入顶栏与项目独立页顶栏一致，非法色值安全过滤
    const C2 = ovCtx(D0, RR, "#/p/" + D0.projects[0].id);
    run(C2, "render(true)");
    const dotFromOv = run(C2, `projectColorDot(D.colors[${JSON.stringify(D0.projects[0].id)}])`);
    const dotFromPj = run(P, `projectColorDot(${JSON.stringify(D0.colors[D0.projects[0].id])})`);
    ok(dotFromOv && dotFromOv === dotFromPj, "双页 projectColorDot 输出应完全一致");
    has(el(C2, "top").innerHTML, dotFromOv, "总览嵌入项目顶栏应复用 projectColorDot");
    ok(run(P, 'projectColorDot("red;background:url(x)")') === "", "非法 CSS 注入色值应被 projectColorDot 过滤");
    ok(run(P, 'projectColorDot("\\"><script>alert(1)</script>")') === "", "XSS 载荷应被 projectColorDot 过滤");
  });
  t("timeline", "#1148 失败与被终止/停下重排任务条视觉升级：反向斜纹、左侧强调边、单顶层交互框、前缀与双页图例一致", () => {
    const D0 = clone(J("overview_multigpu.json"));
    const C = ovCtx(D0, RR, "#/");
    run(C, "render(true); drawTimeline()");
    // 1. TL_DEFS 与 jobBar 单元契约（宽条/窄条/单顶层交互层）
    const defs = run(C, "TL_DEFS");
    has(defs, 'id="hatch-bad"', "TL_DEFS 应定义反向红斜纹 #hatch-bad");
    has(defs, 'patternTransform="rotate(135)"', "#hatch-bad 应采用 135° 反向斜纹区别于 45° 灰斜纹");
    has(defs, 'id="hatchw"', "TL_DEFS 应保留琥珀斜纹 #hatchw");
    ok(run(C, 'OCC_BAR.failed === "failed" && OCC_BAR.stop === "stopped"'), "OCC_BAR 应将 stop 映射为 stopped");
    const attr = 'class="j" data-id="t1" data-tip="hello"';
    const fb = run(C, `jobBar("failed", false, 10, 4, 80, 14, "var(--bad)", 0, ${JSON.stringify(attr)})`);
    has(fb, 'fill="var(--bad)" fill-opacity=".14"', "failed 底层应有浅红底");
    has(fb, 'fill="url(#hatch-bad)"', "failed 应叠加反向红斜纹 #hatch-bad");
    has(fb, 'width="2.5" height="14" rx="1.5" fill="var(--bad)"', "failed 宽条应画左侧 2.5px 实心红强调边");
    has(fb, `fill="transparent" stroke="var(--bad)" stroke-width="1.4" ${attr}/>`, "failed 交互属性应仅挂在最顶层透明红框");
    ok((fb.match(/class="j"/g) || []).length === 1 && fb.trim().endsWith(`${attr}/>`), "failed 条只能有 1 个顶层交互 rect");
    const fbNarrow = run(C, `jobBar("failed", false, 10, 4, 4, 14, "var(--bad)", 0, ${JSON.stringify(attr)})`);
    ok(!fbNarrow.includes('width="2.5"'), "w < 6 窄失败条不应画左侧强调边以免溢出");
    ok((fbNarrow.match(/class="j"/g) || []).length === 1, "窄失败条仍保留唯一顶层交互 rect");
    const sb = run(C, `jobBar("stopped", false, 10, 4, 80, 14, "var(--warn)", 0, ${JSON.stringify(attr)})`);
    has(sb, 'fill="url(#hatchw)"', "stopped 应使用琥珀斜纹 #hatchw");
    has(sb, 'width="2.5" height="14" rx="1.5" fill="var(--warn)"', "stopped 宽条应画左侧 2.5px 实心琥珀强调边");
    has(sb, 'fill="transparent" stroke="var(--warn)" stroke-width="1.3"', "stopped 顶层交互框应为透明琥珀描边");
    ok((sb.match(/class="j"/g) || []).length === 1 && sb.trim().endsWith(`${attr}/>`), "stopped 条只能有 1 个顶层交互 rect");
    const sbNarrow = run(C, `jobBar("stopped", false, 10, 4, 5, 14, "var(--warn)", 0, ${JSON.stringify(attr)})`);
    ok(!sbNarrow.includes('width="2.5"'), "w < 6 窄停下条不应画左侧强调边以免溢出");
    // 2. 总览页时间线：红橙正常块 vs 失败块(✕) vs 停下重排块(⊘) 与 #tlkey 图例一致
    const ovSvg = el(C, "tlbox").innerHTML, ovKey = el(C, "tlkey").innerHTML;
    has(ovSvg, 'fill="url(#hatch-bad)"', "总览时间线失败块应使用 #hatch-bad");
    has(ovSvg, 'fill="url(#hatchw)"', "总览时间线停下重排块应使用 #hatchw");
    has(ovSvg, "✕ ", "总览时间线宽失败条文字应带 ✕ 前缀");
    has(ovSvg, "⊘ ", "总览时间线宽停下重排条文字应带 ⊘ 前缀");
    has(ovSvg, 'fill="#D85A30" fill-opacity="0.85"', "红橙系正常已完成项目仍为纯彩实心无框块");
    ok(!ovSvg.includes('fill:#fff">✕') && !ovSvg.includes('fill:#fff">⊘'), "失败/停下重排文字应使用 var(--fg) 而非 #fff");
    has(ovKey, 'fill="url(#hatch-bad)"', "总览 #tlkey 失败图例应与 #hatch-bad 一致");
    has(ovKey, 'fill="url(#hatchw)"', "总览 #tlkey 停下重排图例应与 #hatchw 一致");
    // 3. 普通用户视角他人失败/停下重排仍严格匿名灰斜纹，不泄露 ✕/⊘
    const DU = clone(J("overview_multigpu_user.json"));
    const nowU = DU.generated;
    DU.occ["gpu4-a"] = [
      {p: null, other: true, n: "他人占用", st: "failed", g: [0], t0: nowU - 5000, t1: nowU - 2000},
      {p: null, other: true, n: "他人占用", st: "stop", g: [1], t0: nowU - 5000, t1: nowU - 2000},
    ];
    const CU = ovCtx(DU, RR, "#/");
    run(CU, 'ME = {name: "amy", role: "user"}; render(true); drawTimeline()');
    const uSvg = el(CU, "tlbox").innerHTML;
    ok(!uSvg.includes("✕ ") && !uSvg.includes("⊘ "), "他人占用匿名条绝不应暴露 ✕/⊘ 失败或停下状态");
    // 4. 项目页时间线：failed / killed(stopped) / othersRow 与 #tlkey 图例一致
    const PD = clone(J("project_multigpu.json"));
    const P = pjCtx(PD, {colors: {"proj-b": "#D85A30"}, events: {}, occ: {"gpu8-d": [
      {p: "proj-b", n: "other_fail_x", lane: "车道 2", t0: PD.generated - 5400, t1: PD.generated - 3000, g: [0], st: "failed"},
      {p: "proj-b", n: "other_stop_y", lane: "车道 2", t0: PD.generated - 2800, t1: PD.generated - 600, g: [0], st: "stop"},
    ]}});
    run(P, "render(true); drawTimeline()");
    const pSvg = el(P, "tlbox").innerHTML, pKey = el(P, "tlkey").innerHTML;
    has(pSvg, 'fill="url(#hatch-bad)"', "项目页失败条应使用 #hatch-bad");
    has(pSvg, 'fill="url(#hatchw)"', "项目页被终止条应使用 #hatchw");
    has(pSvg, "✕ ", "项目页宽失败条文字应带 ✕ 前缀");
    has(pSvg, "⊘ ", "项目页宽被终止条文字应带 ⊘ 前缀");
    has(pSvg, "✕ proj-b ", "项目页 othersRow 失败条应兼容 o.pre 拼出 ✕ proj-b 前缀");
    has(pSvg, "⊘ proj-b ", "项目页 othersRow 停下重排条应兼容 o.pre 拼出 ⊘ proj-b 前缀");
    ok((pSvg.match(/data-id="abl_oom_s1"/g) || []).length === 1, "项目页失败条只能挂 1 次 data-id 顶层交互框");
    ok((pSvg.match(/data-id="abl_kill_s2"/g) || []).length === 1, "项目页被终止条只能挂 1 次 data-id 顶层交互框");
    has(pKey, 'fill="url(#hatch-bad)"', "项目页 #tlkey 失败图例应含 #hatch-bad");
    has(pKey, 'fill="url(#hatchw)"', "项目页 #tlkey 被停下图例应含 #hatchw");
    has(pKey, 'stroke="var(--warn)"', "项目页 #tlkey 被停下图例应含琥珀描边");
  });
  t("timeline", "#1160 总览时间线受阻提示条单行收紧与完整 data-tip 保留", () => {
    const D0 = clone(J("overview_pool_timeline.json"));
    const h0 = D0.hosts[0];
    h0.status.plan.lanes.push(
      {root: "/data/me/proj-a/long1", queue: "jobs/long1.txt", project: "proj-a", kind: "queue",
       jobs: [], stuck: "agg_1 等的 fail_1、fail_2、fail_3 等 5 个前置任务 跑失败了", stuck_dep: "agg_1"},
      {root: "/data/me/proj-a/long2", queue: "jobs/long2.txt", project: "proj-a", kind: "queue",
       jobs: [], stuck: "agg_2 等的 unk_very_long_upstream_name 跑不成或不知道何时跑完", stuck_dep: "agg_2"},
    );
    const C = ovCtx(D0, RR, "#/");
    run(C, "render(true); drawTimeline()");
    const stuckEl = el(C, "tlstuck");
    const stuckHtml = stuckEl.innerHTML;
    const tipText = stuckEl.getAttribute("data-tip") || "";
    has(stuckHtml, '<span class="tl-stuck-txt">', "受阻提示条应使用 .tl-stuck-txt 包裹单行省略文本");
    has(stuckHtml, "等 4 条", "超过 2 条受阻时单行提示条应收口为前 2 条 + 等 N 条");
    has(tipText, "缺少估时", "data-tip 应保留第 1 条完整受阻原因");
    has(tipText, "agg_1 等的 fail_1、fail_2、fail_3 等 5 个前置任务 跑失败了", "data-tip 应保留失败依赖完整原因");
    has(tipText, "agg_2 等的 unk_very_long_upstream_name 跑不成或不知道何时跑完", "data-tip 应保留第 3 条完整原因");
    has(tipText, "等待依赖任务", "data-tip 应保留全部受阻条目而非截断为 2 条");
  });
  t("timeline", "#1200 无期限主动暂停项目不计入「部分未来排队暂未排上」黄条与计数，限时暂停/真实故障仍保留", () => {
    const D0 = clone(J("overview_pool_timeline.json"));
    const PAUSED_WHY = "领这条共享清单的主机都没报能接多少（还是旧版 worker，或都被临时指令挡住）";
    const h0 = D0.hosts[0];
    // 清理原有示例 stuck，构造精确对照组
    for (const h of D0.hosts) {
      for (const ln of h.status?.plan?.lanes || []) { ln.stuck = null; ln.stuck_dep = null; }
    }
    for (const p of D0.pool?.pools || []) {
      for (const it of p.queue?.items || []) delete it.stuck;
    }
    h0.status.plan.lanes.push(
      {root: "/data/me/proj-a/paused", queue: "jobs/paused.txt", project: "proj-a", kind: "queue",
       shared: "shared", jobs: [], stuck: PAUSED_WHY, stuck_dep: null},
      {root: "/data/me/proj-b/timed", queue: "jobs/timed.txt", project: "proj-b", kind: "queue",
       shared: "shared", jobs: [], stuck: PAUSED_WHY, stuck_dep: null},
    );
    if (D0.pool?.pools?.[0]?.queue?.items) {
      D0.pool.pools[0].queue.items.push(
        {project: "proj-a", root: "/data/me/proj-a/paused", queue: "jobs/paused.txt", stuck: PAUSED_WHY},
      );
    }
    D0.sched = {
      projects: [
        {id: "proj-a", paused: {until: null, hosts: null}},
        {id: "proj-b", paused: {until: D0.generated + 3600, hosts: null}},
      ],
    };
    const C = ovCtx(D0, RR, "#/");
    run(C, "render(true); drawTimeline()");
    const viewHtml = el(C, "view").innerHTML;
    const stuckHtml = el(C, "tlstuck").innerHTML;
    const tipText = el(C, "tlstuck").getAttribute("data-tip") || "";
    has(viewHtml, "1 条排不上", "仅限时暂停的 proj-b 应计入排不上，无期限暂停的 proj-a 不应计入");
    has(stuckHtml, "jobs/timed.txt", "限时暂停项目应保留黄条告警");
    ok(!stuckHtml.includes("jobs/paused.txt") && !tipText.includes("jobs/paused.txt"), "无期限暂停项目不应出现在黄条或 tooltip 中");
    // 若仅剩无期限暂停项目，黄条与 N 条排不上计数完全隐藏
    h0.status.plan.lanes.pop();
    const C2 = ovCtx(D0, RR, "#/");
    run(C2, "render(true); drawTimeline()");
    ok(!el(C2, "tlstuck").innerHTML, "仅剩无期限暂停假 stuck 时黄条应为空");
    ok(!el(C2, "view").innerHTML.includes("条排不上"), "仅剩无期限暂停假 stuck 时标题栏不应显示 N 条排不上");
  });
  t("timeline", "#1200 P2 回归：once 摘要不误清、同项目双清单按路径匹配、离线主机旧 global 暂停不误清在线告警", () => {
    const PAUSED_WHY = "领这条共享清单的主机都没报能接多少（还是旧版 worker，或都被临时指令挡住）";
    const mkBase = () => {
      const D0 = clone(J("overview_pool_timeline.json"));
      for (const h of D0.hosts) {
        h.worker_up = true;
        h.status.overrides = [];
        h.status.shared_lists = [];
        for (const ln of h.status?.plan?.lanes || []) { ln.stuck = null; ln.stuck_dep = null; }
      }
      for (const p of D0.pool?.pools || []) {
        if (p.queue?.items) p.queue.items = [];
      }
      return D0;
    };
    // 1. P2 #1：真实 sched_view 对 once=True 生成 paused={until:null, hosts:[h0], by:{}}，前端不得误清黄条
    const D1 = mkBase();
    const h10 = D1.hosts[0];
    h10.status.overrides = [{kind: "pause", target: "proj-a", until: null, once: true}];
    h10.status.shared_lists = [{pool: "shared", project: "proj-a", root: "/data/me/proj-a", jobs: "jobs/once.txt"}];
    h10.status.plan.lanes.push({root: "/data/me/proj-a", queue: "jobs/once.txt", project: "proj-a", kind: "queue",
      shared: "shared", jobs: [], stuck: PAUSED_WHY, stuck_dep: null});
    D1.sched = {projects: [{id: "proj-a", paused: {until: null, hosts: [h10.id], by: {}}}]};
    const C1 = ovCtx(D1, RR, "#/");
    run(C1, "render(true); drawTimeline()");
    has(el(C1, "view").innerHTML, "1 条排不上", "once 暂停项目仍应计入排不上");
    has(el(C1, "tlstuck").innerHTML, "jobs/once.txt", "once 暂停项目仍应保留黄条告警");
    // 2. P2 #2：同项目同池双清单（h0 领 a.txt 已无期限暂停、h1 领 b.txt 未暂停），仅过滤 a.txt、保留 b.txt
    const D2 = mkBase();
    const [h20, h21] = D2.hosts;
    h20.status.overrides = [{kind: "pause", target: "proj-a", until: null}];
    h20.status.shared_lists = [{pool: "shared", project: "proj-a", root: "/data/me/proj-a", jobs: "jobs/a.txt"}];
    h21.status.shared_lists = [{pool: "shared", project: "proj-a", root: "/data/me/proj-a", jobs: "jobs/b.txt"}];
    h20.status.plan.lanes.push({root: "/data/me/proj-a", queue: "jobs/a.txt", project: "proj-a", kind: "queue",
      shared: "shared", jobs: [], stuck: PAUSED_WHY, stuck_dep: null});
    h21.status.plan.lanes.push({root: "/data/me/proj-a", queue: "jobs/b.txt", project: "proj-a", kind: "queue",
      shared: "shared", jobs: [], stuck: PAUSED_WHY, stuck_dep: null});
    D2.sched = {projects: [{id: "proj-a", paused: {until: null, hosts: [h20.id], by: {[h20.id]: null}}}]};
    const C2 = ovCtx(D2, RR, "#/");
    run(C2, "render(true); drawTimeline()");
    has(el(C2, "view").innerHTML, "1 条排不上", "仅未暂停的 b.txt 应计入排不上，已暂停的 a.txt 应剔除");
    has(el(C2, "tlstuck").innerHTML, "jobs/b.txt", "未暂停消费者所领的 b.txt 应保留黄条告警");
    ok(!el(C2, "tlstuck").innerHTML.includes("jobs/a.txt"), "仅由已暂停主机领走的 a.txt 不应出现在黄条中");
    // 3. P2 #3：离线旧 worker 残留 global=true，项目已恢复时保留在线主机真实 stuck
    const D3 = mkBase();
    const [h30, h31] = D3.hosts;
    h30.worker_up = false;
    h30.status.overrides = [{kind: "pause", target: "proj-a", until: null, global: true}];
    h31.status.shared_lists = [{pool: "shared", project: "proj-a", root: "/data/me/proj-a", jobs: "jobs/live.txt"}];
    h31.status.plan.lanes.push({root: "/data/me/proj-a", queue: "jobs/live.txt", project: "proj-a", kind: "queue",
      shared: "shared", jobs: [], stuck: PAUSED_WHY, stuck_dep: null});
    D3.sched = null;
    const C3 = ovCtx(D3, RR, "#/");
    run(C3, "render(true); drawTimeline()");
    has(el(C3, "view").innerHTML, "1 条排不上", "离线主机旧 global=true 不应抹掉在线主机真实排不上告警");
    has(el(C3, "tlstuck").innerHTML, "jobs/live.txt", "离线主机旧 global=true 不应隐藏在线主机黄条告警");
    // 4. R2 P2：双独立池同名清单（pool-a 仅 h0 且无期限暂停、pool-b h1 未暂停，两池均消费 /data/proj-a/jobs.txt）
    const D4 = mkBase();
    const [h40, h41] = D4.hosts;
    h40.borrow = null;
    h40.pool_id = "pool-a";
    h40.status.share = {pool: "pool-a"};
    h40.status.overrides = [{kind: "pause", target: "proj-a", until: null}];
    h40.status.shared_lists = [{pool: "pool-a", project: "proj-a", root: "/data/proj-a", jobs: "jobs.txt"}];
    h40.status.plan.lanes.push({root: "/data/proj-a", queue: "jobs.txt", project: "proj-a", kind: "queue",
      shared: "pool-a", jobs: [], stuck: PAUSED_WHY, stuck_dep: null});
    h41.borrow = null;
    h41.pool_id = "pool-b";
    h41.status.share = {pool: "pool-b"};
    h41.status.overrides = [];
    h41.status.shared_lists = [{pool: "pool-b", project: "proj-a", root: "/data/proj-a", jobs: "jobs.txt"}];
    h41.status.plan.lanes.push({root: "/data/proj-a", queue: "jobs.txt", project: "proj-a", kind: "queue",
      shared: "pool-b", jobs: [], stuck: PAUSED_WHY, stuck_dep: null});
    D4.pool = {pools: [
      {id: "pool-a", label: "池 A", hosts: [h40.id], queue: {items: [
        {project: "proj-a", root: "/data/proj-a", queue: "jobs.txt", stuck: PAUSED_WHY},
      ]}},
      {id: "pool-b", label: "池 B", hosts: [h41.id], queue: {items: [
        {project: "proj-a", root: "/data/proj-a", queue: "jobs.txt", stuck: PAUSED_WHY},
      ]}},
    ]};
    D4.sched = {projects: [{id: "proj-a", paused: {until: null, hosts: [h40.id], by: {[h40.id]: null}}}]};
    const C4 = ovCtx(D4, RR, "#/");
    run(C4, "render(true); drawTimeline()");
    const stuck4 = el(C4, "tlstuck").innerHTML;
    const tip4 = el(C4, "tlstuck").getAttribute("data-tip") || "";
    has(el(C4, "view").innerHTML, "1 条排不上", "仅未暂停的 pool-b 应计入排不上（车道与池排队项同清单去重为 1 条），已暂停的 pool-a 不应计入");
    has(tip4, h41.id, "未暂停的 pool-b 车道应保留在 tooltip 中");
    ok(!stuck4.includes("池 A") && !tip4.includes("池 A"), "已无期限暂停的 pool-a 不应受 pool-b 同名清单影响出现在黄条中");
    ok(!tip4.includes(h40.id), "已无期限暂停的 pool-a 车道不应出现在 tooltip 中");
    // 仅由 pool.queue.items 携带 stuck 时，同样保留 pool-b（池 B）、过滤 pool-a（池 A）
    const D4p = clone(D4);
    for (const h of D4p.hosts) h.status.plan.lanes = [];
    const C4p = ovCtx(D4p, RR, "#/");
    run(C4p, "render(true); drawTimeline()");
    has(el(C4p, "view").innerHTML, "1 条排不上", "池排队项路径下仅 pool-b 应计入排不上");
    has(el(C4p, "tlstuck").innerHTML, "池 B", "池排队项路径下未暂停的 pool-b 应保留黄条告警");
    ok(!el(C4p, "tlstuck").innerHTML.includes("池 A"), "池排队项路径下已暂停的 pool-a 不应出现在黄条中");
    // 当仅剩 pool-a（无期限暂停）而 pool-b 无 stuck 时，黄条完全隐藏
    h41.status.plan.lanes.pop();
    D4.pool.pools[1].queue.items = [];
    const C4b = ovCtx(D4, RR, "#/");
    run(C4b, "render(true); drawTimeline()");
    ok(!el(C4b, "tlstuck").innerHTML, "pool-b 未暂停但 pool-a 已全员暂停时，pool-a 假黄条应完全清除");
    ok(!el(C4b, "view").innerHTML.includes("条排不上"), "pool-a 假 stuck 清除后不应再显示 N 条排不上");
  });
  t("timeline", "#1600 管理员总览时间线受阻提示仅汇总本人与无主项目，单机页与离线快照保持原范围", () => {
    const D0 = clone(J("overview_pool_timeline.json"));
    for (const h of D0.hosts) {
      for (const ln of h.status?.plan?.lanes || []) { ln.stuck = null; ln.stuck_dep = null; }
    }
    for (const p of D0.pool?.pools || []) {
      if (p.queue?.items) p.queue.items = [];
    }
    D0.projects = [{id: "proj-mine", title: "MINE", owner: "boss", color: "#2266aa", lanes: [], markers: [], alerts: 0}];
    D0.hosts[0].status.plan.lanes.push(
      {root: "/data/me/proj-mine", queue: "jobs/mine.txt", project: "proj-mine", kind: "queue",
       jobs: [], stuck: "mine_agg 等的 mine_prev 跑失败了", stuck_dep: "mine_agg"},
      {root: "/data/other/proj-other", queue: "jobs/other.txt", project: "proj-other", kind: "queue",
       shared: "shared", jobs: [], stuck: "other_agg 等的 other_prev 跑失败了", stuck_dep: "other_agg"},
      {root: "/data/other/proj-other", queue: "jobs/other7.txt", project: "proj-other", kind: "queue",
       shared: "shared", jobs: [], stuck: "推演到 7 天后还没轮到", stuck_dep: null},
    );
    if (D0.pool?.pools?.[0]?.queue) {
      D0.pool.pools[0].queue.items = [
        {project: "proj-other", root: "/data/other/proj-other", queue: "jobs/other_pool.txt",
         stuck: "other_pool_job 等的 bad_dep 跑失败了", start: null},
      ];
    }
    const C = ovCtx(D0, RR, "#/");
    run(C, "render(true); drawTimeline()");
    const vh = el(C, "view").innerHTML, sh = el(C, "tlstuck").innerHTML, hh = el(C, "tlhorizon").innerHTML;
    has(vh, "1 条排不上", "登录态总览仅计入本人项目死依赖");
    has(sh, "jobs/mine.txt", "本人项目死依赖应显示在黄条中");
    ok(!sh.includes("proj-other") && !sh.includes("other_pool_job") && !vh.includes("超出推演窗"), "管理员总览不应汇总他人项目死依赖或 7 天截断");
    ok(!hh, "他人项目 7 天截断不应出现在管理员总览柔和条中");
    const CH = ovCtx(D0, RR, "#/host/" + D0.hosts[0].id);
    run(CH, "render(true); drawTimeline()");
    has(el(CH, "tlstuck").innerHTML, "jobs/other.txt", "单机详情页仍应保留该机他人死依赖供排障");
    has(el(CH, "tlhorizon").innerHTML, "jobs/other7.txt", "单机详情页仍应保留该机 7 天截断提示");
    const CO = mkCtx(ovSrc, D0, {hash: "#/", protocol: "file:", filename: "overview.js"});
    CO.RR = RR; CO.RTAB = "done";
    run(CO, 'recs = q => ({rows: RR, gen: D.generated, more: true}); render(true); drawTimeline();');
    has(el(CO, "tlstuck").innerHTML, "jobs/other.txt", "离线快照无登录态应保持原范围");
  });
  t("timeline", "#1600 7 天推演上限截断与真实阻塞分离（中性样式/无感叹号/不计入排不上；放不下与截止前跑不完仍告警）", () => {
    const D0 = clone(J("overview_pool_timeline.json"));
    for (const h of D0.hosts) {
      for (const ln of h.status?.plan?.lanes || []) { ln.stuck = null; ln.stuck_dep = null; }
    }
    for (const p of D0.pool?.pools || []) {
      if (p.queue?.items) p.queue.items = [];
    }
    const h0 = D0.hosts[0];
    // 仅存在纯 7 天截断 + 常规容量拥塞尾注截断
    h0.status.plan.lanes.push(
      {root: "/data/me/proj-a/h1", queue: "jobs/h1.txt", project: "proj-a", kind: "queue",
       jobs: [], stuck: "推演到 7 天后还没轮到", stuck_dep: null},
      {root: "/data/me/proj-a/h2", queue: "jobs/h2.txt", project: "proj-a", kind: "queue",
       shared: "shared", jobs: [], stuck: "推演到 7 天后还没轮到（最后一次：显存不够）", stuck_dep: null},
    );
    const C1 = ovCtx(D0, RR, "#/");
    run(C1, "render(true); drawTimeline()");
    ok(!el(C1, "tlstuck").innerHTML, "纯 7 天截断不应渲染黄色 ⚠ 警告条");
    ok(!el(C1, "view").innerHTML.includes("条排不上"), "纯 7 天截断不应计入 N 条排不上");
    has(el(C1, "view").innerHTML, "2 条超出推演窗", "顶栏应以中性计数展示超推演窗条数");
    has(el(C1, "tlhorizon").innerHTML, "部分未来排队超出推演窗", "柔和条应展示超推演窗文案");
    ok(!el(C1, "tlhorizon").innerHTML.includes("⚠"), "超推演窗柔和条不应带 ⚠ 感叹号");
    // 混入真实阻塞：放不下、截止前跑不完均保持警告
    h0.status.plan.lanes.push(
      {root: "/data/me/proj-a/cut", queue: "jobs/cut.txt", project: "proj-a", kind: "queue",
       shared: "shared", jobs: [], stuck: "推演到 7 天后还没轮到（最后一次：截止前跑不完）", stuck_dep: null},
      {root: "/data/me/proj-a/nf", queue: "jobs/nf.txt", project: "proj-a", kind: "queue",
       shared: "shared", jobs: [], stuck: "推演到 7 天后还没轮到（最后一次：放不下（要的比卡的显存还大））", stuck_dep: null},
    );
    const C2 = ovCtx(D0, RR, "#/");
    run(C2, "render(true); drawTimeline()");
    has(el(C2, "view").innerHTML, "2 条排不上", "截止前跑不完与放不下仍应计入真阻塞警告数");
    has(el(C2, "view").innerHTML, "2 条超出推演窗", "超推演窗计数与真阻塞计数应互不干扰");
    has(el(C2, "tlstuck").innerHTML, "⚠", "有真阻塞时黄条仍带 ⚠");
    ok(!el(C2, "tlstuck").innerHTML.includes("jobs/h1.txt"), "黄条不应混入纯 7 天截断项");
    has(el(C2, "tlhorizon").innerHTML, "jobs/h1.txt", "柔和条应保留纯 7 天截断项");
    // 项目页 laneState 同步区分超推演窗与推演不出
    const PJ0 = pjCtx(clone(PJ), EVN);
    const sH = run(PJ0, 'laneState({kind: "queue", managed: true, unfinished: 1, waiting: "排队中", stuck: "推演到 7 天后还没轮到"})');
    const sF = run(PJ0, 'laneState({kind: "queue", managed: true, unfinished: 1, waiting: "排队中", stuck: "dep_x 跑失败了"})');
    has(sH, "排期超出推演窗：推演到 7 天后还没轮到", "项目页对 7 天截断应使用中性文案");
    has(sF, "推演不出何时轮到：dep_x 跑失败了", "项目页对真阻塞保留原警告文案");
  });
  t("timeline", "#1624 TimelineTask adapter 语义分离与 tlBuildRowLayout 统一几何输出", () => {
    const P = pjCtx(clone(PJ), EVN);
    const pt = run(P, `(() => {
      const doneJ = {id: "same_n", lane: "l1", host: "srv-a", status: "done", start_ts: ${NOW - 3600}, end_ts: ${NOW - 1800}, deps: [["proj-a", "up1"]], after: [["proj-b", "ot1"]]};
      const doneJ2 = {...doneJ, lane: "l2", host: "srv-b"};
      const runJ = {id: "rj", lane: "l1", host: "srv-b", status: "running", start_ts: ${NOW - 600}, eta_ts: ${NOW + 1200}, est_kind: "overrun"};
      const qJ = {id: "qj", lane: "l1", status: "queued", plan_start_ts: ${NOW + 1800}, eta_ts: ${NOW + 3000}, deps: [["proj-a", "rj"]], after: [["proj-a", "rj"]]};
      return {d1: jobToTimelineTask(doneJ), d2: jobToTimelineTask(doneJ2), r: jobToTimelineTask(runJ), q: jobToTimelineTask(qJ)};
    })()`);
    ok(pt.d1.source === "project_job" && pt.d1.key !== pt.d2.key, "同名不同车道任务应生成不同稳定组合 key");
    ok(pt.d1.actualEnd === NOW - 1800 && pt.d1.estimatedEnd === null && pt.d1.plannedEnd === null, "done 应只填 actualEnd");
    ok(pt.d1.dependencies.length === 1 && pt.d1.after.length === 1 && pt.d1.dependencies[0][1] === "up1" && pt.d1.after[0][1] === "ot1", "deps 与 after 应分离");
    ok(pt.d1.lane === "l1" && pt.d1.host === "srv-a" && pt.d1.generatedAt === NOW, "应保留 lane/host/generatedAt");
    ok(pt.r.estimatedEnd === NOW + 1200 && pt.r.actualEnd === null && pt.r.estKind === "overrun", "running 应只填 estimatedEnd 并透传 estKind");
    ok(pt.q.plannedStart === NOW + 1800 && pt.q.plannedEnd === NOW + 3000 && pt.q.start === null && pt.q.actualEnd === null, "queued 应只填 plannedStart/plannedEnd");
    const O = ovCtx(clone(OV), RR); page(O, "#/");
    const ot = run(O, `(() => ({
      done: occToTimelineTask({p: "proj-a", n: "o1", lane: "la", t0: ${NOW - 3600}, t1: ${NOW - 1800}, g: [0], st: "done"}, {rowKey: "card:srv-a:0", host: "srv-a"}),
      run: occToTimelineTask({other: true, p: null, n: "anon", t0: ${NOW - 600}, t1: ${NOW + 600}, g: [0], st: "run", est_kind: "rough"}, {rowKey: "card:srv-a:0", host: "srv-a"}),
      pool: occToTimelineTask({p: "proj-a", n: "p1", t0: ${NOW + 600}, t1: ${NOW + 1800}, g: [], st: "plan", pool_plan: true, after: [["proj-a", "o1"]]}, {rowKey: "pool:pl1", host: "pl1"}),
    }))()`);
    ok(ot.done.source === "occ" && ot.done.actualEnd === NOW - 1800 && ot.done.estimatedEnd === null && ot.done.generatedAt === NOW, "occ done 转换正确");
    ok(ot.run.project === null && ot.run.estimatedEnd === NOW + 600 && ot.run.estKind === "rough", "occ 匿名 run 转换正确");
    ok(ot.pool.state === "pool_plan" && ot.pool.plannedStart === NOW + 600 && ot.pool.plannedEnd === NOW + 1800 && ot.pool.dependencies.length === 0 && ot.pool.after.length === 1, "occ pool_plan 转换并分离 deps/after");
    // 两页共享 tlBuildRowLayout 在相同布局参数下产出的几何完全一致，且无描边粘连
    const expr = `(() => {
      const t0 = ${NOW - 3600}, t1 = ${NOW + 3600};
      const c = {t0, t1, vt0: t0, vt1: t1, L: 100, PW: 800, W: 900, X: t => 100 + 800 * (t - t0) / (t1 - t0), cl: t => Math.max(100, Math.min(900, 100 + 800 * (t - t0) / (t1 - t0))), win: (a, b) => b > t0 && a < t1, vwin: (a, b) => b > t0 && a < t1};
      const items = [
        occToTimelineTask({p: "proj-a", n: "g0", t0: ${NOW - 1800}, t1: ${NOW + 1800}, g: [0], st: "run"}, {rowKey: "r", host: "srv-a", track: 0}),
        occToTimelineTask({p: "proj-b", n: "g1", t0: ${NOW - 1200}, t1: ${NOW + 2400}, g: [0], st: "run"}, {rowKey: "r", host: "srv-a", track: 1}),
      ];
      const lay = tlRowLayout(2, OCC_CARD_LAY);
      const out = tlBuildRowLayout({rowKey: "r", tasks: items, y: 20, h: lay.h, layout: lay, c, now: ${NOW}});
      return {rowKey: out.rowKey, height: out.height, tracks: out.tracks, byKeySize: out.byKey.size, bars: out.bars.map(b => ({track: b.track, x: b.x, y: b.y, w: b.width, h: b.height, showLabel: b.showLabel, cluster: b.cluster}))};
    })()`;
    const gP = run(P, expr), gO = run(O, expr);
    ok(JSON.stringify(gP) === JSON.stringify(gO), `两页公共布局输出应完全一致：P=${JSON.stringify(gP)} O=${JSON.stringify(gO)}`);
    ok(gP.rowKey === "r" && gP.tracks === 2 && gP.byKeySize === 2 && gP.bars.every(b => b.showLabel && !b.cluster), "统一布局字段完整");
    ok(gP.bars[1].y - (gP.bars[0].y + gP.bars[0].h) - 1.5 >= 1.5 - 0.01, "统一布局多道净空应 >= 1.5px");
  });
  t("timeline", "#1625 tlPack 视觉分道粘性：微扰与早到新任务不跳道、仅冲突新开道且向后兼容", () => {
    const O = ovCtx(clone(OV), RR); page(O, "#/");
    const res = run(O, `(() => {
      const mk = (k, t0, t1, extra = {}) => ({key: k, t0, t1, st: "plan", ...extra});
      // 向后兼容：不传 opts 时按起点贪心分道并返回数字道数
      const plain = [mk("a", 100, 300), mk("b", 120, 280)];
      const plainN = tlPack(plain);
      const t1 = [mk("a", 100, 300), mk("b", 120, 280)];
      const mem = new Map();
      const n1 = tlPack(t1, {outTracks: mem});
      // 早到新任务 n + 任务 b 轻微 ETA 扰动：a/b 须保原道 0/1，仅 n 落道 2
      const t2 = [mk("n", 80, 150), mk("a", 100, 305), mk("b", 120, 290)];
      const mem2 = new Map();
      const n2 = tlPack(t2, {prevTracks: mem, outTracks: mem2});
      // 冲突场景：d 原在道 0，但此时与先排定的 a(道 0) 冲突，b 已结束不挡道 1，仅 d 改落道 1，a/b 保持原道
      const t3 = [mk("a", 100, 300), mk("b", 120, 180), mk("d", 200, 400)];
      const prev3 = new Map([["a", 0], ["b", 1], ["d", 0]]);
      const n3 = tlPack(t3, {prevTracks: prev3});
      // 三重重叠冲突：e 与道 0/1 都冲突，仅 e 开新道 2，a/b 不跳
      const t4 = [mk("a", 100, 300), mk("b", 120, 280), mk("e", 200, 400)];
      const n4 = tlPack(t4, {prevTracks: new Map([["a", 0], ["b", 1], ["e", 0]])});
      // 重复 key 匿名任务互不崩溃且不重叠
      const dups = [mk("anon", 100, 200), mk("anon", 110, 210)];
      const nd = tlPack(dups, {prevTracks: new Map([["anon", 0]])});
      return {
        plainN, plainK: plain.map(x => x.k),
        n1, k1: Object.fromEntries(t1.map(x => [x.key, x.k])),
        n2, k2: Object.fromEntries(t2.map(x => [x.key, x.k])), mem2Size: mem2.size,
        n3, k3: Object.fromEntries(t3.map(x => [x.key, x.k])),
        n4, k4: Object.fromEntries(t4.map(x => [x.key, x.k])),
        nd, dupK: dups.map(x => x.k),
      };
    })()`);
    ok(res.plainN === 2 && res.plainK[0] === 0 && res.plainK[1] === 1, `默认 tlPack 行为应不变：${JSON.stringify(res)}`);
    ok(res.n1 === 2 && res.k1.a === 0 && res.k1.b === 1, `初始分道应为 a:0 b:1：${JSON.stringify(res)}`);
    ok(res.n2 === 3 && res.k2.a === 0 && res.k2.b === 1 && res.k2.n === 2 && res.mem2Size === 3, `早到新任务与微扰时 a/b 必须保原道，n 落新道：${JSON.stringify(res)}`);
    ok(res.n3 === 2 && res.k3.a === 0 && res.k3.b === 1 && res.k3.d === 1, `冲突时仅冲突任务 d 复用空闲道 1，a/b 不跳：${JSON.stringify(res)}`);
    ok(res.n4 === 3 && res.k4.a === 0 && res.k4.b === 1 && res.k4.e === 2, `与道 0/1 均冲突时仅 e 新开道 2，a/b 不跳：${JSON.stringify(res)}`);
    ok(res.nd === 2 && res.dupK[0] === 0 && res.dupK[1] === 1, `重复 key 应按出现序号错道：${JSON.stringify(res)}`);
    // R1 性能回归：20,000 条顺序不重叠任务在无粘性与粘性模式下均应走近线性快路径（无 O(n²) 退化）
    const perf = run(O, `(() => {
      const N = 20000;
      const items = Array.from({length: N}, (_, i) => ({key: "seq_" + i, t0: i * 10, t1: i * 10 + 8, st: "done"}));
      const tA = Date.now();
      const nPlain = tlPack(items);
      const msPlain = Date.now() - tA;
      const prev = new Map();
      for (let i = 0; i < N; i++) prev.set("seq_" + i, 0);
      const itemsS = Array.from({length: N}, (_, i) => ({key: "seq_" + i, t0: i * 10, t1: i * 10 + 8, st: "done"}));
      const tB = Date.now();
      const nSticky = tlPack(itemsS, {prevTracks: prev});
      const msSticky = Date.now() - tB;
      // 中段插空正确性校验：轨道 0 有 [0,10], [20,30]，新任务 [12,18] 应二分插入而不开新道，[15,25] 应冲突改道
      const mid = [{key: "m0", t0: 0, t1: 10}, {key: "m1", t0: 20, t1: 30}, {key: "fit", t0: 12, t1: 18}, {key: "hit", t0: 15, t1: 25}];
      const nMid = tlPack(mid, {prevTracks: new Map([["m0", 0], ["m1", 0]])});
      return {nPlain, msPlain, nSticky, msSticky, nMid, kFit: mid[2].k, kHit: mid[3].k};
    })()`);
    ok(perf.nPlain === 1 && perf.msPlain < 400, `无粘性 20k 顺序任务应为 1 道且近线性耗时：${JSON.stringify(perf)}`);
    ok(perf.nSticky === 1 && perf.msSticky < 400, `粘性 20k 顺序任务应为 1 道且近线性耗时：${JSON.stringify(perf)}`);
    ok(perf.nMid === 2 && perf.kFit === 0 && perf.kHit === 1, `粘性二分插空判定错误：${JSON.stringify(perf)}`);
  });
  t("timeline", "#1653 tlClampViewRange / tlBindPanZoom 解耦不污染全局 TL，空态画布高度与总览空行回归", () => {
    const C = ovCtx(clone(OV), RR, "#/");
    run(C, "render(true);");
    // 1) tlClampViewRange 钳制跨度、过去/未来边界与非法输入
    const clamped = run(C, `({
      bad: tlClampViewRange(NaN, 10, ${NOW}),
      min: tlClampViewRange(${NOW - 60}, ${NOW + 60}, ${NOW}),
      max: tlClampViewRange(${NOW - 100 * 86400}, ${NOW + 100 * 86400}, ${NOW}),
      fut: tlClampViewRange(${NOW + 35 * 86400}, ${NOW + 36 * 86400}, ${NOW}),
    })`);
    ok(clamped.bad === null, "非有限输入应返回 null");
    ok(clamped.min.span === run(C, "TL_MIN"), "过窄窗口应钳制到 TL_MIN");
    ok(clamped.max.span === run(C, "TL_MAX"), "过宽窗口应钳制到 TL_MAX");
    ok(clamped.fut.t1 <= NOW + run(C, "TL_MAX_FUTURE") + 1, "未来边界应钳制到 TL_MAX_FUTURE");

    // 2) 独立 tlBindPanZoom 实例不得污染全局 TL.v / TL.d / TL.sw / TL.lk，并支持触屏纵滚让渡、位移后吞点击与缩放
    const iso = run(C, `(() => {
      TL.v = null; TL.d = null; TL.sw = false; TL.lk = null;
      const L = {}, events = [];
      let cur = {t0: ${NOW} - 3600, t1: ${NOW} + 3600}, stopped = false, dragSeen = null;
      const box = {
        getBoundingClientRect: () => ({left: 0, width: 800}),
        setPointerCapture() {}, releasePointerCapture() {},
      };
      const root = {addEventListener(k, fn) { (L[k] ||= []).push(fn); }};
      tlBindPanZoom(root, {
        boxSelector: "[data-iso]",
        ignoreDown: "a,button",
        getCtx: () => ({geom: {L: 100, PW: 600, W: 800}, range: cur}),
        onDragChange: d => { dragSeen = d; },
        onView: (_c, next, mode) => { cur = next; events.push(mode); },
      });
      const tgt = {closest: s => s === "[data-iso]" ? box : null};
      // 触屏纵滚让渡
      L.pointerdown[0]({button: 0, pointerType: "touch", pointerId: 1, clientX: 300, clientY: 100, target: tgt});
      L.pointermove[0]({pointerId: 1, clientX: 301, clientY: 112, target: tgt});
      const yielded = dragSeen === null && events.length === 0;
      // 鼠标拖拽平移 + 位移后吞点击
      L.pointerdown[0]({button: 0, pointerType: "mouse", pointerId: 2, clientX: 300, clientY: 100, target: tgt, preventDefault() {}});
      L.pointermove[0]({pointerId: 2, clientX: 360, clientY: 100, target: tgt});
      L.pointerup[0]({pointerId: 2});
      L.click[0]({target: tgt, stopPropagation() { stopped = true; }, preventDefault() {}});
      // ⌘/Ctrl 滚轮锚点缩放与双击 0.5×
      L.wheel[0]({ctrlKey: true, deltaY: -20, deltaX: 0, deltaMode: 0, clientX: 400, target: tgt, preventDefault() {}});
      const spanAfterWheel = cur.t1 - cur.t0;
      L.dblclick[0]({shiftKey: false, clientX: 400, target: tgt, preventDefault() {}});
      const spanAfterDbl = cur.t1 - cur.t0;
      return {
        yielded, stopped, events,
        t0Moved: cur.t0, spanAfterWheel, spanAfterDbl,
        globalClean: TL.v === null && TL.d === null && TL.sw === false && TL.lk === null,
      };
    })()`);
    ok(iso.yielded, "触屏纵滚应让渡不触发拖拽");
    ok(iso.stopped, "拖拽位移后应吞掉紧随的 click");
    ok(iso.globalClean, "独立 tlBindPanZoom 实例不得污染全局 TL 状态");
    ok(iso.events.includes("drag") && iso.events.includes("wheel-zoom") && iso.events.includes("dblclick"), JSON.stringify(iso.events));
    ok(iso.spanAfterWheel < 7200 && Math.abs(iso.spanAfterDbl - iso.spanAfterWheel * 0.5) < 1, JSON.stringify(iso));

    // 3) 总览空行场景使用共享 .tl-empty，高度与单行轨道对齐（TL_EMPTY_H=36 -> svgH=68）
    const E = ovCtx(clone(OV), RR, "#/");
    run(E, 'TLH = {hs: [], showHost: true}; drawTimeline();');
    const etl = el(E, "tlbox").innerHTML;
    clean(etl, "#1653 总览空行时间线");
    has(etl, 'class="tl-stage"', "总览空行应包 .tl-stage");
    has(etl, 'class="tl-empty sm mut" data-tl-empty="1"', "总览空行应渲染共享空态提示");
    has(etl, 'class="tl-empty-txt"', "空态提示应包裹半透明底衬防红线压字");
    has(etl, "当前窗口暂无记录，可拖动查看其他时段");
    const hm = etl.match(/<svg[^>]*height="([\d.]+)"/);
    ok(hm && Number(hm[1]) === 68, `总览空行画布应与单行高度对齐（14+36+18=68）：height=${hm && hm[1]}`);
  });
  t("timeline", "#1744 区间二分索引与两层缓存下沉 common.js，timeline_model.js 无重复定义且 tlSpan 大数组不栈溢出", () => {
    const fs = require("fs"), path = require("path");
    const root = path.resolve(__dirname, "../../..");
    const commonSrc = fs.readFileSync(path.join(root, "labmon/common.js"), "utf8");
    const tmSrc = fs.readFileSync(path.join(root, "labmon/page_js/timeline_model.js"), "utf8");
    for (const sym of ["IV_SHORT_SPAN", "lbNum", "ubNum", "buildIvIndex", "queryIvIndex", "createTlCache", "tlVpKey", "tlEnsureDataCache", "tlEnsureVpCache", "tlResetVpCache", "tlResetCache"]) {
      ok(new RegExp(`\\b(?:const|function)\\s+${sym}\\b`).test(commonSrc), `common.js 缺少下沉符号 ${sym}`);
      ok(!new RegExp(`\\b(?:const|function)\\s+${sym}\\b`).test(tmSrc), `timeline_model.js 不得保留重复定义 ${sym}`);
    }
    const C = ovCtx(clone(OV), RR, "#/");
    const res = run(C, `(() => {
      const items = [
        {id: "s1", t0: 100, t1: 200},
        {id: "zero", t0: 250, t1: 250},
        {id: "s2", t0: 300, t1: 500},
        {id: "long", t0: 0, t1: 50000},
        {id: "bad", t0: 400, t1: 300},
      ];
      const idxDefault = buildIvIndex(items);
      const idxKeepZero = buildIvIndex(items, IV_SHORT_SPAN, {keepZero: true});
      const qDef = queryIvIndex(idxDefault, 210, 290).map(x => x.id).sort().join(",");
      const qZero = queryIvIndex(idxKeepZero, 210, 290).map(x => x.id).sort().join(",");
      const qEdge = queryIvIndex(idxKeepZero, 250, 290).map(x => x.id).sort().join(",");
      const idxFn = buildIvIndex([{a: 10, b: 20, k: "ok"}, {a: null, b: 30, k: "skip"}], IV_SHORT_SPAN, {rangeFn: x => ({t0: x.a, t1: x.b})});
      const qFn = queryIvIndex(idxFn, 12, 18).map(x => x.k).join(",");
      const bigN = 200000;
      const bigS = new Array(bigN), bigE = new Array(bigN);
      for (let i = 0; i < bigN; i++) { bigS[i] = 1000000 - i; bigE[i] = 2000000 + i; }
      bigS[5] = NaN; bigE[7] = Infinity;
      const span = tlSpan(bigS, bigE);
      const tc = createTlCache();
      let builds = 0;
      const d1 = tlEnsureDataCache(tc, cur => cur.v === 1, rev => { builds++; return {v: 1, rev}; });
      const d2 = tlEnsureDataCache(tc, cur => cur.v === 1, rev => { builds++; return {v: 1, rev}; });
      const vp1 = tlEnsureVpCache(tc, d1.rev, {t0: 0, t1: 100, vt0: 0, vt1: 100, L: 80, PW: 600});
      const vp2 = tlEnsureVpCache(tc, d2.rev, {t0: 0, t1: 100, vt0: 0, vt1: 100, L: 80, PW: 600});
      const d3 = tlEnsureDataCache(tc, cur => cur.v === 2, rev => { builds++; return {v: 2, rev}; });
      return {
        qDef, qZero, qEdge, qFn, span, ov: TL_OV,
        builds, sameData: d1 === d2, sameVp: vp1 === vp2, dataHits: tc.dataHits, vpHits: tc.vpHits,
        vpCleared: tc.vp.key === "", revBump: d3.rev === d1.rev + 1,
      };
    })()`);
    ok(res.qDef === "long" && res.qZero === "long,zero" && res.qEdge === "long" && res.qFn === "ok", `区间索引结果异常：${JSON.stringify(res)}`);
    ok(res.span[0] === 1000000 - 199999 && res.span[1] === 2000000 + 199999, `tlSpan 大数组边界错误：${JSON.stringify(res.span)}`);
    ok(res.ov === 0.5, `TL_OV 应已压缩至 0.5（2× 总画幅）：${res.ov}`);
    ok(res.builds === 2 && res.sameData && res.sameVp && res.dataHits === 1 && res.vpHits === 1 && res.vpCleared && res.revBump,
      `通用两层缓存状态异常：${JSON.stringify(res)}`);
  });
  t("timeline", "#1744 总览大规模数据（32 行 / 3200+ 块）点「全部」并大跨度平移：虚拟滚动+LOD控DOM+缓存短路+无焦点零扫描+放大还原与离线可读", () => {
    const base = clone(OV);
    const now = base.generated;
    const hosts = Array.from({length: 8}, (_, hi) => ({
      ...base.hosts[0],
      id: `srv-big-${hi}`,
      label: `合成大机 ${hi}`,
      online: true,
      status: {...base.hosts[0].status, info: {...base.hosts[0].status.info, gpus: [0, 1, 2, 3].map(i => ({i, used: 1000, total: 24576, util: 50}))}},
    }));
    const occ = {};
    const totalSpanDays = 20;
    for (let hi = 0; hi < hosts.length; hi++) {
      const list = [];
      for (let gi = 0; gi < 4; gi++) {
        // 每卡 90 个近/历史细碎块 + 20 个远景（> +12h）未来预测块 => 32 卡共 3520 块
        for (let k = 0; k < 90; k++) {
          const t0 = now - totalSpanDays * 86400 + k * Math.floor((totalSpanDays * 86400 - 3600) / 90);
          list.push({p: k % 2 ? "proj-a" : "proj-b", n: `hist_${hi}_${gi}_${k}`, lane: `l${gi}`, t0, t1: t0 + 900, g: [gi], st: "done"});
        }
        // 在 now 附近放 1 条足够宽的清晰明细条（用于验证放大后还原与交互；首卡另放 proj-b 条以同时验证 tl-hit 与 tl-dim）
        list.push({p: "proj-a", n: `focus_${hi}_${gi}`, lane: `l${gi}`, t0: now - 1800, t1: now + 1800, g: [gi], st: "run"});
        if (hi === 0 && gi === 0) {
          list.push({p: "proj-b", n: `focus_b_${hi}_${gi}`, lane: `l${gi}_b`, t0: now - 1200, t1: now + 1200, g: [gi], st: "run"});
        }
        for (let k = 0; k < 20; k++) {
          const t0 = now + 14 * 3600 + k * 2400;
          list.push({p: k % 3 ? "proj-b" : "proj-a", n: `far_${hi}_${gi}_${k}`, lane: `l${gi}`, t0, t1: t0 + 1800, g: [gi], st: "plan"});
        }
      }
      occ[hosts[hi].id] = list;
    }
    const bigSnap = {...base, hosts, occ, occ_days: 7, occ_plan_more: false, projects: base.projects.slice(0, 2)};
    const C = mkCtx(ovSrc, bigSnap, {hash: "#/", filename: "overview.js"});
    // 禁用自动隐藏空闲卡以真实压测 32 行同时展示；并模拟带 DOM 查询桩以验证带外回收与零扫描
    run(C, `ST.set("tlIdle", false);`);
    page(C, "#/");
    const perf = run(C, `(() => {
      const box = document.getElementById("tlbox"), lg = document.getElementById("tllegend");
      let occQueries = 0, lgQueries = 0, farCalls = 0, sameEqCalls = 0;
      const origLgQ = lg.querySelectorAll.bind(lg);
      lg.querySelectorAll = sel => { if (sel === "[data-tlf]") lgQueries++; return origLgQ(sel); };
      const origFar = buildFarHorizonRow;
      buildFarHorizonRow = (...a) => { farCalls++; return origFar(...a); };
      const origSame = occSameRawRow;
      occSameRawRow = (...a) => { sameEqCalls++; return origSame(...a); };
      const mkPart = k => { let v = ""; return {dataset: {tp: k}, setAttribute() {}, removeAttribute() {}, get innerHTML() { return v; }, set innerHTML(x) { v = x; }}; };
      const fakeParts = new Map();
      box.querySelector = q => q === "svg" ? {setAttribute() {}} : null;
      box.querySelectorAll = sel => {
        if (sel === ".tl-occ") { occQueries++; return []; }
        if (sel === "[data-tp]") {
          const arr = [];
          for (const m of box.innerHTML.matchAll(/data-tp="([^"]+)"/g)) {
            const k = m[1];
            if (!fakeParts.has(k)) fakeParts.set(k, mkPart(k));
            arr.push(fakeParts.get(k));
          }
          return arr;
        }
        return [];
      };
      // 清空远景缓存以观测 all 视图首建 farCalls === 32
      for (const e of TIMELINE_STORE.rowCache.values()) { e.farKey = ""; e.farView = null; }
      TL.cfg.set("tl", "all"); TL.v = null;
      innerHeight = 200;
      box.getBoundingClientRect = () => ({left: 0, top: 0, width: 900, height: 400});
      box._tle = null; box._tlh = null;
      drawTimeline();
      const rowEntries = [...box._tlp.entries()].filter(([k]) => /^r\\d+$/.test(k));
      const allPartsHtml = rowEntries.map(([, v]) => v || "").join("");
      const firstMore = (allPartsHtml.match(/class="tl-more"/g) || []).length;
      const firstOcc = (allPartsHtml.match(/class="tl-occ\\b/g) || []).length;
      const firstEmptyRows = rowEntries.filter(([, v]) => !v).length;
      const firstNonEmptyRows = rowEntries.filter(([, v]) => !!v).length;
      const far1 = farCalls, same1 = sameEqCalls, occQ1 = occQueries, lgQ1 = lgQueries;
      const topFilled = rowEntries.filter(([, v]) => !!v).map(([k]) => k);
      // 大跨度平移多次（同数据版本、无激活焦点态）
      const rng = tlRange();
      occQueries = 0; lgQueries = 0; farCalls = 0; sameEqCalls = 0;
      for (let i = 1; i <= 5; i++) {
        TL.v = {a: rng.t0 - D.generated - i * 3600, b: rng.t1 - D.generated - i * 3600};
        drawTimeline();
      }
      const panStats = {farCalls, sameEqCalls, occQueries, lgQueries};
      // 纵向滚到中段（模拟 top = -300）：新带补画且顶部旧带回收为空串
      box.getBoundingClientRect = () => ({left: 0, top: -300, width: 900, height: 400});
      drawTimeline();
      const midTopRecycled = topFilled.filter(k => !box._tlp.get(k)).length;
      const midFilled = [...box._tlp.entries()].filter(([k, v]) => /^r\\d+$/.test(k) && v).length;
      // 放大回近景窗口（回到顶部）后独立明细条完整还原，且悬停 tooltip 保留
      box.getBoundingClientRect = () => ({left: 0, top: 0, width: 900, height: 400});
      TL.v = {a: -3600, b: 3600};
      drawTimeline();
      const zoomParts = [...box._tlp.entries()].filter(([k, v]) => /^r\\d+$/.test(k) && v).map(([, v]) => v).join("");
      const zoomHasDetail = zoomParts.includes("focus_0_0");
      // 点击图例聚焦高亮正常（仅在聚焦态时扫描 .tl-occ；同一行同时含 tl-hit 与 tl-dim）
      tlToggleFocus("proj-a");
      const focusedOccQ = occQueries;
      const focusPart = box._tlp.get("r0") || "";
      return {
        firstMore, firstOcc, firstEmptyRows, firstNonEmptyRows,
        far1, same1, occQ1, lgQ1, panStats,
        topFilledN: topFilled.length, midTopRecycled, midFilled,
        zoomHasDetail, focusedOccQ,
        hasHit: focusPart.includes("tl-hit"),
        hasDim: focusPart.includes("tl-dim"),
        hasTip: zoomParts.includes("data-tip="),
      };
    })()`);
    ok(perf.firstEmptyRows > 0 && perf.firstNonEmptyRows > 0 && perf.firstNonEmptyRows < 32,
      `纵向虚拟滚动应裁剪带外行：${JSON.stringify(perf)}`);
    ok(perf.firstMore > 0 && perf.firstOcc < 400,
      `all 视图下 LOD 聚合应显著压低可见 .tl-occ 节点数（原始 3520 块）：${JSON.stringify(perf)}`);
    ok(perf.far1 === 32 && perf.panStats.farCalls === 0,
      `buildFarHorizonRow 应在同数据版本平移时 100% 命中缓存：${JSON.stringify(perf)}`);
    ok(perf.panStats.sameEqCalls === 0,
      `occSameRawRow 应在同引用平移时 0 次调用：${JSON.stringify(perf)}`);
    ok(perf.occQ1 === 0 && perf.lgQ1 === 0 && perf.panStats.occQueries === 0 && perf.panStats.lgQueries === 0,
      `无激活焦点态时 tlApplyFocus({fromDraw:true}) 须零 DOM 扫描：${JSON.stringify(perf)}`);
    ok(perf.midTopRecycled > 0 && perf.midFilled > 0,
      `纵向滚到中段后应补画新带并回收顶部旧带 DOM：${JSON.stringify(perf)}`);
    ok(perf.zoomHasDetail && perf.hasTip,
      `放大回近景后应完整还原独立明细条与悬停 tooltip：${JSON.stringify(perf)}`);
    ok(perf.focusedOccQ > 0 && perf.hasHit && perf.hasDim,
      `聚焦图例后应正常高亮目标条并淡化非目标条：${JSON.stringify(perf)}`);
    // 离线 file: 单文件模式零退化校验
    const OFF = mkCtx(ovSrc, bigSnap, {filename: "overview.js", protocol: "file:"});
    page(OFF, "#/");
    run(OFF, `TL.cfg.set("tl", "all"); TL.v = null; drawTimeline();`);
    const offHtml = el(OFF, "tlbox").innerHTML;
    clean(offHtml, "离线大规模总览时间线");
    has(offHtml, 'class="tl-more"', "离线单文件模式同样应启用 LOD 摘要聚合");
  });
  t("timeline", "#1744 LOD 路径保留溢出轨道碰撞聚合（重叠宽条合并为簇），且 occCollectSeen 为唯一实现", () => {
    const C = mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js"});
    const res = run(C, `(() => {
      const c = {t0: 0, t1: 1000, L: 0, PW: 1000, X: t => t, cl: t => Math.max(0, Math.min(1000, t)), win: (a, b) => b > 0 && a < 1000, vwin: (a, b) => b > 0 && a < 1000};
      const tasks = [];
      // 制造前 5 道占位（k=0..4），使溢出轨道 k>=5 且 totalN=8 > cap=6（over=true）
      for (let k = 0; k < 5; k++) tasks.push({p: "proj-a", n: "base_" + k, t0: 0, t1: 900, st: "done", k});
      // 溢出轨道含两个重叠宽条 [10,200] 与 [20,180]
      tasks.push({p: "proj-a", n: "wide_a", t0: 10, t1: 200, st: "run", k: 5});
      tasks.push({p: "proj-b", n: "wide_b", t0: 20, t1: 180, st: "run", k: 6});
      // 另加 30 个细碎条（宽 2px < TL_LOD_TINY_PX），分散在 [260, 960] 触发 LOD 路径
      for (let i = 0; i < 30; i++) {
        const t0 = 260 + i * 22;
        tasks.push({p: "proj-a", n: "tiny_" + i, t0, t1: t0 + 2, st: "done", k: 5 + (i % 3)});
      }
      const lay = tlRowLayout(8, OCC_CARD_LAY);
      const rowLay = tlBuildRowLayout({rowKey: "card:lod:0", tasks, y: 0, h: lay.h, layout: lay, c, now: 100, lod: true});
      const ovBars = rowLay.bars.filter(b => b.track === lay.n - 1).sort((a, b) => a.x - b.x);
      const barA = [...rowLay.byKey.values()].find(b => b.members.some(m => m.name === "wide_a"));
      const barB = [...rowLay.byKey.values()].find(b => b.members.some(m => m.name === "wide_b"));
      let ovOverlap = 0;
      for (let i = 1; i < ovBars.length; i++) {
        if (ovBars[i].x < ovBars[i - 1].x + ovBars[i - 1].width - 1e-3) ovOverlap++;
      }
      // 校验 occCollectSeen 唯一实现与 tlMarkPreSeen 已移除
      const hasPreSeen = typeof tlMarkPreSeen !== "undefined";
      const hasCollect = typeof occCollectSeen === "function";
      const seen = new Set();
      occCollectSeen({t0: 10, t1: 20, item: {_farAgg: {t0: 10, t1: 20}}}, seen, {vwin: c.vwin});
      occCollectSeen(occToTimelineTask({p: "proj-a", n: "pool_x", st: "plan", pool_plan: true, est_kind: "rough", t0: 10, t1: 20}, {rowKey: "pool:p1", generatedAt: 5}), seen, {vwin: c.vwin, isSelf: () => true});
      occCollectSeen(occToTimelineTask({other: true, st: "run", t0: 10, t1: 20}, {rowKey: "card:0", generatedAt: 15}), seen, {vwin: c.vwin, isSelf: () => true});
      occCollectSeen(occToTimelineTask({p: "proj-a", n: "out_x", st: "stop", t0: 1200, t1: 1300}, {rowKey: "card:0", generatedAt: 100}), seen, {vwin: c.vwin});
      const seenAnon = new Set();
      occCollectSeen(occToTimelineTask({other: true, st: "run", t0: 10, t1: 20}, {rowKey: "card:0", generatedAt: 15}), seenAnon, {vwin: c.vwin, isSelf: () => true});
      return {
        over: lay.over,
        ovCount: ovBars.length,
        sameCluster: !!(barA && barA === barB && barA.cluster),
        ovOverlap,
        hasPreSeen,
        hasCollect,
        seen: [...seen].sort(),
        anonHasSelf: seenAnon.has("occ_self"),
        anonHasRun: seenAnon.has("occ_run"),
      };
    })()`);
    ok(res.over, `应进入溢出轨道：${JSON.stringify(res)}`);
    ok(res.sameCluster, `LOD 路径下重叠宽条 [10,200] 与 [20,180] 必须合并为同一簇：${JSON.stringify(res)}`);
    ok(res.ovOverlap === 0, `溢出轨道不应存在互相遮盖的条：${JSON.stringify(res)}`);
    ok(res.ovCount < 20, `LOD 聚合后溢出轨道 DOM 节点数应远小于 32 条：${JSON.stringify(res)}`);
    ok(!res.hasPreSeen && res.hasCollect, `应移除 tlMarkPreSeen 并提供 occCollectSeen：${JSON.stringify(res)}`);
    ok(!res.anonHasSelf && res.anonHasRun, `匿名他人任务不应标 occ_self，但应标 occ_run：${JSON.stringify(res)}`);
    ok(JSON.stringify(res.seen) === JSON.stringify(["occ_est_rough", "occ_far", "occ_pool_plan", "occ_run", "occ_self"]),
      `occCollectSeen 图例键收集异常：${JSON.stringify(res.seen)}`);
  });

  ta("timeline", "#1744 总览 30 天按需扩展（7→30 阶梯、左滑越过 7 天、scope=all 透传与终态优先去重）", async () => {
    const H30 = J("timeline_history_occ.json");
    const base = clone(OV);
    base.occ_days = 2;
    base.occ_plan_more = false;
    base.occ = {"srv-a": [
      {p: "proj-a", root: "/tmp/demo", queue: "active.txt", lane: "车道 1", n: "active", t0: NOW - 3 * H, t1: NOW, g: [0], st: "run"},
    ]};
    const fullOcc30 = {
      "srv-a": [
        ...H30.occ["srv-a"],
        // 同次运行同时存在 run 与 done 记录，去重后必须优先保留 done 终态
        {p: "proj-a", root: "/tmp/demo", queue: "active.txt", lane: "车道 1", n: "active", t0: NOW - 3 * H, t1: NOW - 600, g: [0], st: "done"},
      ],
    };
    const calls = [];
    const C = mkCtx(ovSrc, base, {
      hash: "#/", filename: "overview.js", search: "?scope=all",
      fetch: async url => {
        const u = String(url);
        calls.push(u);
        if (u.startsWith("api/overview/occ.json")) {
          const days = u.includes("days=30") ? 30 : 7;
          const rows = days === 30 ? fullOcc30["srv-a"] : fullOcc30["srv-a"].filter(r => r.st === "run" || r.t1 >= NOW - 7 * 86400);
          return {ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? `"occ-${days}"` : null},
            json: async () => ({occ: {"srv-a": rows}, days, generated: base.generated, plan_more: false, plan_end: null})};
        }
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({})};
      },
    });
    page(C, "#/");
    await new Promise(r => setImmediate(r));
    ok(calls.filter(u => u.includes("api/overview/occ.json")).length === 0, "首屏近景不应主动请求 occ.json");

    // 切 week → 仅拉 7 天且透传 scope=all
    run(C, 'TL.cfg.set("tl", "week"); TL.v = null; drawTimeline();');
    await new Promise(r => setImmediate(r));
    ok(calls.includes("api/overview/occ.json?days=7&scope=all"), `切 week 应透传 scope=all 请求 7 天：${JSON.stringify(calls)}`);
    ok(!el(C, "tlbox").innerHTML.includes("old-30"), "7 天窗口不应包含 30 天前记录");

    // 左滑越过 7 天 → 升级拉取 days=30&scope=all，展示 old-30 / old-12 并去重 active 为终态 done
    run(C, `tlView({t0: ${NOW - 31 * 86400}, t1: ${NOW - 28 * 86400}}); drawTimeline();`);
    await new Promise(r => setImmediate(r));
    ok(calls.includes("api/overview/occ.json?days=30&scope=all"), `左滑越过 7 天应升级请求 30 天并透传 scope=all：${JSON.stringify(calls)}`);
    run(C, 'TL.cfg.set("tl", "month"); TL.v = null; drawTimeline();');
    const monthHtml = el(C, "tlbox").innerHTML;
    has(monthHtml, "old-12", "30 天视图应展示 12 天前历史块");
    has(monthHtml, "old-3", "30 天视图应展示 3 天前历史块");
    run(C, 'TL.cfg.set("tl", "all"); TL.v = null; drawTimeline();');
    const allHtml = el(C, "tlbox").innerHTML;
    has(allHtml, "old-30", "全部视图应完整展示 30 天边界历史块");
    const dedupCheck = run(C, `occOf("srv-a").filter(x => x.n === "active" && x.t0 === ${NOW - 3 * H}).map(x => x.st)`);
    ok(JSON.stringify(dedupCheck) === JSON.stringify(["done"]), `同次运行去重后应优先保留 done 终态：${JSON.stringify(dedupCheck)}`);

    // 切回 7 天直接复用内存 30 天缓存，不再发起新请求
    const countBefore = calls.filter(u => u.includes("api/overview/occ.json")).length;
    run(C, 'TL.cfg.set("tl", "week"); TL.v = null; drawTimeline();');
    await new Promise(r => setImmediate(r));
    ok(calls.filter(u => u.includes("api/overview/occ.json")).length === countBefore, "已加载 30 天后切回 7 天不应重复请求");
  });

  ta("timeline", "#1744 项目页接入 30 天历史接口（终态优先去重、lane=null 归组、保留未来推演与防重入）", async () => {
    const H30 = J("timeline_history_occ.json");
    const snap = clone(PJ);
    snap.id = "proj-a";
    snap.lite = true;
    snap.lite_meta = {jobs_omitted: 0, jobs_total: snap.jobs.length, jobs_included: snap.jobs.length, timeline_since: NOW - 48 * H};
    snap.lanes = [{id: "l1", host: "srv-a", root: "/tmp/demo", queue: "active.txt", label: "车道 1", unfinished: 2, alive: true, managed: true, done_lane: false, running_n: 1}];
    snap.hosts = [snap.hosts.find(h => h.id === "srv-a") || snap.hosts[0]];
    snap.hosts[0].id = "srv-a";
    snap.jobs = [
      {id: "active", lane: "l1", host: "srv-a", root: "/tmp/demo", queue: "active.txt", status: "running", group: "alpha_", start_ts: NOW - 3 * H, eta_ts: NOW + H, hold: false},
      {id: "future_q", lane: "l1", host: "srv-a", root: "/tmp/demo", queue: "active.txt", status: "queued", group: "alpha_", plan_start_ts: NOW + H, eta_ts: NOW + 3 * H, after: [["proj-a", "active"]], deps: [["proj-a", "active"]], hold: false},
    ];
    snap.attempts = [{lane: "l1", host: "srv-a", name: "retry_fail", t0: NOW - 2 * H, t1: NOW - 2 * H + 30}];
    const occPayload = {
      ...H30,
      occ: {
        "srv-a": [
          ...H30.occ["srv-a"],
          // 额外一条 lane=null 且无 root/queue 的旧记录，必须保留历史块
          {p: "proj-a", root: "", queue: "", lane: null, n: "legacy_old", t0: NOW - 15 * 86400, t1: NOW - 15 * 86400 + 3600, g: [0], st: "done"},
          // 试图混入 plan 记录也绝不能覆盖项目页未来推演 future_q
          {p: "proj-a", root: "/tmp/demo", queue: "active.txt", lane: "车道 1", n: "bogus_plan", t0: NOW + 2 * H, t1: NOW + 4 * H, g: [0], st: "plan"},
        ],
      },
    };
    let occCalls = 0;
    const calledUrls = [];
    const P30 = mkCtx(pgSrc, snap, {
      filename: "page.js", path: "/p/proj-a/",
      fetch: async url => {
        const u = String(url);
        calledUrls.push(u);
        if (u.includes("api/overview/occ.json")) {
          occCalls++;
          return {ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? '"p-occ-30"' : null},
            json: async () => occPayload};
        }
        if (u.includes("events.json")) return {ok: true, status: 304, headers: {get: () => '"ev"'}, json: async () => { throw new Error("304"); }};
        return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({})};
      },
    });
    run(P30, 'LS.set("tl", "near"); render();');
    await new Promise(r => setImmediate(r));
    ok(occCalls === 0, "项目页首屏 near 不得主动拉取 occ.json");

    // 向左拖动越过活跃车道起点（active.start_ts = NOW - 3h，但未越过 46h）立即触发 1 次，连续重画防重入不重复请求
    run(P30, `tlView({t0: ${NOW - 6 * H}, t1: ${NOW + 2 * H}}); drawTimeline(); drawTimeline();`);
    await new Promise(r => setImmediate(r));
    ok(occCalls === 1, `左滑越过活跃车道起点应只发 1 次 occ.json 请求，实际 ${occCalls}`);
    ok(calledUrls.some(u => u.includes("api/overview/occ.json?project=proj-a&days=30")),
      `项目页请求 URL 应带 project 与 days=30：${JSON.stringify(calledUrls)}`);

    // 切 all 视图检查：① old-30 / old-12 / old-3 / legacy_old 均已归组显示 ② bogus_plan 未混入 ③ future_q 与依赖/尝试保留 ④ active 补上 stale_at 且不修改 D.jobs
    run(P30, 'LS.set("tl", "all"); TL.v = null; drawTimeline();');
    const html = el(P30, "tlbox").innerHTML;
    has(html, "old-30", "项目页 all 视图应展示已收起清单 30 天前任务");
    has(html, "legacy_old", "lane=null 且缺 root/queue 的旧历史块应保留");
    ok(!html.includes("bogus_plan"), "单项目历史不得混入或覆盖未来推演");
    has(html, "future_q", "项目页现有未来推演 future_q 必须保留");
    ok(run(P30, 'D.jobs.length === 2 && !D.jobs.some(j => j.id === "old-30") && !D.jobs[0].stale_at'),
      "合并历史与 stale_at 不得篡改 D.jobs 原对象");
    ok(run(P30, 'tlJobsOf(D).find(j => j.id === "active")?.stale_at === ' + H30.occ["srv-a"].find(x => x.n === "active").stale_at),
      "项目页时间线视图应从 occ 合并 stale_at");
    ok(run(P30, 'tlJobsOf(D).find(j => j.id === "future_q")?.eta_ts === ' + (NOW + 3 * H)),
      "项目页未来推演 ETA 不得被覆盖");
    ok(run(P30, 'depEdges(D).some(([a, b]) => a === "active" && b === "future_q")'), "依赖连线应继续保留");
    ok(html.includes('class="dl') && html.includes("retry_fail"), "项目页专属 depLines 与 attemptMark 叠加层应保留");
    ok(run(P30, 'tlLanesOf(D).some(l => l._hist && l.queue === "old.txt")'), "已收起清单应生成只读历史车道");
    has(html, 'data-stale="1"', "项目页在跑停滞块应展示 data-stale 标记");
    has(html, 'class="tl-stale-mark"', "项目页在跑停滞块应展示右端停滞竖标");
    has(el(P30, "tlkey").innerHTML, "状态停滞", "存在停滞块时项目页图例应出现「状态停滞」");

    // 校验同次运行 (host, p, root, queue, n, t0) 终态优先替换运行态
    const termRes = run(P30, `(() => {
      const m = occProjectMerge({
        projectId: "proj-a",
        baseJobs: [{id: "job_x", lane: "l1", host: "srv-a", root: "/tmp/demo", queue: "active.txt", status: "running", start_ts: 1000, eta_ts: 5000, group: "g1"}],
        baseLanes: [{id: "l1", host: "srv-a", root: "/tmp/demo", queue: "active.txt", label: "车道 1"}],
        occByHost: {"srv-a": [
          {p: "proj-a", root: "/tmp/demo", queue: "active.txt", lane: "车道 1", n: "job_x", t0: 1000, t1: 2500, g: [0], st: "done"},
          {p: "proj-a", root: "/tmp/demo", queue: "active.txt", lane: "车道 1", n: "job_x", t0: 1000, t1: 4000, g: [0], st: "run"},
        ]},
        histLaneLabel: "已收起清单",
      });
      return {len: m.jobs.length, st: m.jobs[0].status, end: m.jobs[0].end_ts, replaced: m.replaced, grp: m.jobs[0].group};
    })()`);
    ok(termRes.len === 1 && termRes.st === "done" && termRes.end === 2500 && termRes.replaced === 1 && termRes.grp === "g1",
      `同次运行应去重且终态优先并保留 group：${JSON.stringify(termRes)}`);

    // 回归 P2-1：缺项目身份的脱敏他人记录（同主机同秒起跑、GPU 0 vs GPU 1）不得在 occDedupeRows / tlStoreMaterialize 中被吞掉
    const CO_DED = mkCtx(ovSrc, clone(OV), {hash: "#/", filename: "overview.js"});
    page(CO_DED, "#/");
    const dedRes = run(CO_DED, `(() => {
      const t0 = ${NOW - 1800}, t1 = ${NOW - 600};
      const mixed = [
        {p: null, other: true, person: null, n: "他人占用", lane: null, t0, t1, g: [0], st: "run"},
        {p: null, other: true, person: null, n: "他人占用", lane: null, t0, t1, g: [1], st: "run"},
        {p: null, other: true, person: null, n: "他人占用", lane: null, t0: t0 - 300, t1, g: [0], st: "done"},
        {p: null, other: true, person: null, n: "他人占用", lane: null, t0: t0 - 300, t1: t1 + 60, g: [1], st: "done"},
        {p: "", n: "legacy_anon", t0: t0 - 600, t1, g: [0], st: "done"},
        {p: "", n: "legacy_anon", t0: t0 - 600, t1, g: [1], st: "done"},
        {p: "proj-a", root: "/tmp/demo", queue: "active.txt", n: "dup_job", t0, t1: t0 + 900, g: [0], st: "run"},
        {p: "proj-a", root: "/tmp/demo", queue: "active.txt", n: "dup_job", t0, t1: t0 + 600, g: [0], st: "done"},
      ];
      const dd = occDedupeRows("srv-a", mixed);
      const mat = tlStoreMaterialize({"srv-a": mixed}, D.generated, {useChunks: false});
      return {
        ddLen: dd.length,
        ddRunGpus: dd.filter(x => x.other && x.st === "run").map(x => x.g[0]),
        ddDoneGpus: dd.filter(x => x.other && x.st === "done").map(x => x.g[0]),
        ddEmptyPLen: dd.filter(x => x.p === "").length,
        ddDupSt: dd.filter(x => x.n === "dup_job").map(x => x.st),
        matLen: (mat["srv-a"] || []).length,
        matRunGpus: (mat["srv-a"] || []).filter(x => x.other && x.st === "run").map(x => x.g[0]),
      };
    })()`);
    ok(dedRes.ddLen === 7 && dedRes.matLen === 7
      && dedRes.ddRunGpus.length === 2 && dedRes.ddRunGpus.includes(0) && dedRes.ddRunGpus.includes(1)
      && dedRes.ddDoneGpus.length === 2 && dedRes.ddDoneGpus.includes(0) && dedRes.ddDoneGpus.includes(1)
      && dedRes.ddEmptyPLen === 2
      && dedRes.ddDupSt.length === 1 && dedRes.ddDupSt[0] === "done"
      && dedRes.matRunGpus.length === 2 && dedRes.matRunGpus.includes(0) && dedRes.matRunGpus.includes(1),
    `脱敏/无项目身份记录同秒起跑不得被吞掉，有效项目同次运行仍应终态优先去重：${JSON.stringify(dedRes)}`);

    // 回归 P2-2：st="unknown"（及 stop）并入项目页后保留 actualEnd 且正常绘制，替换 running 时不消失，保留未知语义
    const PUNK = pjCtx(clone(snap), EVN);
    const unkOcc = {
      "srv-a": [
        {p: "proj-a", root: "/tmp/demo", queue: "active.txt", lane: "车道 1", n: "active", t0: NOW - 3 * H, t1: NOW - 300, g: [0], st: "unknown"},
        {p: "proj-a", root: "/tmp/demo", queue: "old.txt", lane: null, n: "unk_hist", t0: NOW - 3600, t1: NOW - 1800, g: [0], st: "unknown"},
        {p: "proj-a", root: "/tmp/demo", queue: "old.txt", lane: null, n: "stop_hist", t0: NOW - 5400, t1: NOW - 4000, g: [0], st: "stop"},
      ],
    };
    run(PUNK, `TL_OCC_HIST = {projectId: "proj-a", rev: D.content_rev || "", days: 30, loaded: true, loading: false, err: null, occ: ${JSON.stringify(unkOcc)}, etag: '"u"', ver: TL_OCC_HIST.ver + 1, reqSeq: TL_OCC_HIST.reqSeq + 1, wanted: true, lastAt: 1, activeGen: 0}; TL_OCC_MERGE_CACHE.out = null; indexJobs(D); LS.set("tl", "all"); render(); drawTimeline();`);
    const unkCheck = run(PUNK, `(() => {
      const js = tlJobsOf(D);
      const act = js.find(j => j.id === "active");
      const uh = js.find(j => j.id === "unk_hist");
      const sh = js.find(j => j.id === "stop_hist");
      const tAct = jobToTimelineTask(act);
      const tUh = jobToTimelineTask(uh);
      const tSh = jobToTimelineTask(sh);
      const rAct = tlTaskRange(tAct, NOW);
      const rUh = tlTaskRange(tUh, NOW);
      return {
        actStatus: act?.status, actEnd: act?.end_ts, actJobT1: jobT1(act), actState: tAct.state, actActualEnd: tAct.actualEnd, actRange: rAct,
        uhStatus: uh?.status, uhEnd: uh?.end_ts, uhJobT1: jobT1(uh), uhState: tUh.state, uhActualEnd: tUh.actualEnd, uhRange: rUh,
        shStatus: sh?.status, shKilled: sh?.killed, shState: tSh.state, shActualEnd: tSh.actualEnd,
        occStateUnk: occState({st: "unknown"}),
        anonBar: jobBar("unknown", false, 0, 0, 40, 12, "var(--muted)", 0, "", true),
        occHasUnkItem: occItems("var(--accent)").some(it => it[0] === "occ_unknown"),
      };
    })()`);
    ok(unkCheck.actStatus === "unknown" && unkCheck.actEnd === NOW - 300 && unkCheck.actJobT1 === NOW - 300
      && unkCheck.actState === "unknown" && unkCheck.actActualEnd === NOW - 300 && unkCheck.actRange.t1 === NOW - 300,
    `unknown 替换同键 running 后必须保留 end_ts/actualEnd 与 unknown 语义：${JSON.stringify(unkCheck)}`);
    ok(unkCheck.uhStatus === "unknown" && unkCheck.uhEnd === NOW - 1800 && unkCheck.uhJobT1 === NOW - 1800
      && unkCheck.uhState === "unknown" && unkCheck.uhActualEnd === NOW - 1800 && unkCheck.uhRange.t1 === NOW - 1800,
    `unknown 历史行并入项目页后必须保留 actualEnd 并可计算区间：${JSON.stringify(unkCheck)}`);
    ok(unkCheck.shStatus === "failed" && unkCheck.shKilled === true && unkCheck.shState === "stopped" && unkCheck.shActualEnd === NOW - 4000,
    `stop 历史行应保持 failed+killed -> stopped 且 actualEnd 正确：${JSON.stringify(unkCheck)}`);
    ok(unkCheck.occStateUnk === "结果未知" && unkCheck.occHasUnkItem && !unkCheck.anonBar.includes("? "),
    `unknown 语义文案/图例应完整且匿名斜纹不泄露标记：${JSON.stringify(unkCheck)}`);
    const unkHtml = el(PUNK, "tlbox").innerHTML;
    has(unkHtml, 'data-id="active"', "unknown 替换 running 后项目页时间线块不得消失");
    has(unkHtml, 'data-id="unk_hist"', "unknown 历史块应正常绘制在项目页时间线");
    has(unkHtml, 'data-id="stop_hist"', "stop 历史块应正常绘制在项目页时间线");
    has(unkHtml, 'fill="url(#hatch)"', "unknown 历史块应使用中性斜纹区分于已完成实色块");
    has(unkHtml, 'fill="url(#hatchw)"', "stop 历史块应使用琥珀斜纹");
    has(el(PUNK, "tlkey").innerHTML, "未知", "存在 unknown 块时项目页图例应出现「未知」");
  });

  t("timeline", "#1744 双页统一 stale_at 停滞提示（不缩短条尾、悬停明确说明不代表已结束、无 stale_at 零误标）", () => {
    const H30 = J("timeline_history_occ.json");
    const S1 = clone(OV);
    S1.occ_days = 7;
    S1.occ = {"srv-a": [H30.occ["srv-a"].find(r => r.n === "active")]};
    const C1 = mkCtx(ovSrc, S1, {hash: "#/", filename: "overview.js"});
    page(C1, "#/");
    const h1 = el(C1, "tlbox").innerHTML;
    has(h1, 'data-stale="1"', "总览停滞在跑块应标 data-stale");
    has(h1, 'class="tl-stale-mark"', "总览停滞在跑块应绘制右端停滞竖标");
    has(h1, "状态停滞于", "总览悬停应说明状态停滞时刻");
    has(h1, "不代表已结束", "总览悬停应明确提示不代表已结束");
    has(el(C1, "tlkey").innerHTML, "状态停滞", "总览有停滞块时图例应展示「状态停滞」");

    // 无 stale_at 时零误标、零停滞图例
    const S0 = clone(OV);
    S0.occ_days = 7;
    S0.occ = {"srv-a": [{p: "proj-a", n: "healthy_run", lane: "车道 1", t0: NOW - 1800, t1: NOW + 1800, g: [0], st: "run"}]};
    const C0 = mkCtx(ovSrc, S0, {hash: "#/", filename: "overview.js"});
    page(C0, "#/");
    ok(!el(C0, "tlbox").innerHTML.includes('data-stale="1"'), "无 stale_at 不得误标 data-stale");
    ok(!el(C0, "tlkey").innerHTML.includes("状态停滞"), "无 stale_at 不得出现停滞图例");
  });

  t("timeline", "#1744 30 天大跨度多机多任务布局耗时基准（评估 PR-5 Canvas）", () => {
    const base = clone(OV);
    const hosts = [];
    const occ = {};
    let totalBars = 0;
    for (let hi = 0; hi < 8; hi++) {
      const hid = `srv30-${hi}`;
      const h = clone(base.hosts[0]);
      h.id = hid;
      h.label = `bench30-${hi}`;
      h.status.info.gpus = [0, 1, 2, 3].map(i => ({i, uuid: `GPU-${hid}-${i}`, total: 48000, used: 12000}));
      hosts.push(h);
      const list = [];
      for (let gi = 0; gi < 4; gi++) {
        // 每卡 30 天内 180 条历史 + 1 条在跑 + 20 条远景预测 = 6432 条
        for (let k = 0; k < 180; k++) {
          const t0 = NOW - 30 * 86400 + k * Math.floor((30 * 86400 - 3600) / 180);
          list.push({p: k % 2 ? "proj-a" : "proj-b", n: `h30_${hi}_${gi}_${k}`, lane: `l${gi}`, t0, t1: t0 + 1800, g: [gi], st: "done"});
        }
        list.push({p: "proj-a", n: `r30_${hi}_${gi}`, lane: `l${gi}`, t0: NOW - 1800, t1: NOW + 1800, g: [gi], st: "run"});
        for (let k = 0; k < 20; k++) {
          const t0 = NOW + 14 * 3600 + k * 2400;
          list.push({p: k % 3 ? "proj-b" : "proj-a", n: `f30_${hi}_${gi}_${k}`, lane: `l${gi}`, t0, t1: t0 + 1800, g: [gi], st: "plan"});
        }
      }
      occ[hid] = list;
      totalBars += list.length;
    }
    const bigSnap = {...base, hosts, occ, occ_days: 30, occ_plan_more: false, projects: base.projects.slice(0, 2)};
    const C = mkCtx(ovSrc, bigSnap, {hash: "#/", filename: "overview.js"});
    run(C, 'ST.set("tlIdle", false);');
    page(C, "#/");
    run(C, `(() => {
      const box = document.getElementById("tlbox");
      innerHeight = 760;
      box.getBoundingClientRect = () => ({left: 0, top: 0, width: 1200, height: 760});
      box._tle = null; box._tlh = null;
      TL.cfg.set("tl", "month"); TL.v = null;
    })()`);
    const nowMs = () => Number(process.hrtime.bigint()) / 1e6;
    const t0 = nowMs();
    run(C, "drawTimeline()");
    const firstMs = Number((nowMs() - t0).toFixed(2));
    const dragMs = [];
    for (let i = 1; i <= 5; i++) {
      run(C, `tlView({t0: ${NOW - 29 * 86400} + ${i * 3600 * 12}, t1: ${NOW + 86400} + ${i * 3600 * 12}})`);
      const ds = nowMs();
      run(C, "drawTimeline()");
      dragMs.push(nowMs() - ds);
    }
    const bench = {
      firstMs,
      avgDragMs: Number((dragMs.reduce((a, b) => a + b, 0) / dragMs.length).toFixed(2)),
      maxDragMs: Number(Math.max(...dragMs).toFixed(2)),
      svgLen: el(C, "tlbox").innerHTML.length,
    };
    process.stderr.write(`[bench-30d] bars=${totalBars} rows=32 firstMs=${bench.firstMs}ms avgDragMs=${bench.avgDragMs}ms maxDragMs=${bench.maxDragMs}ms svgBytes=${bench.svgLen}\n`);
    ok(bench.svgLen > 0, "30 天基准渲染应输出有效 SVG");
    // 保守阈值避免 CI 抖动：确保 LOD + 二分索引 + 虚拟滚动仍处在可用交互区间
    ok(bench.firstMs < 1500 && bench.avgDragMs < 800,
      `30 天 6400+ 任务布局耗时异常：${JSON.stringify(bench)}`);
  });

  t("timeline", "管理员切换 scope 时 occ.json 请求携带 scope=all 并立即重置 TIMELINE_STORE 30 天历史缓存（#1744 × #1750）", async () => {
    const snap = clone(OV);
    snap.occ_days = 2;
    snap.occ_plan_until = snap.generated + 12 * 3600;
    snap.occ_plan_more = true;
    const ADM = accCtx(snap, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    run(ADM, `
      globalThis.__OCC_URLS = [];
      globalThis.etagFetch = async (url, key) => {
        globalThis.__OCC_URLS.push({url, key});
        const isPlan = url.includes("plan_only=1");
        return {
          notModified: false,
          body: isPlan
            ? {occ: {}, generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_more: false}
            : {occ: {"srv-a": [{p: "proj-a", n: "h_old", t0: D.generated - 20 * 86400, t1: D.generated - 20 * 86400 + 3600, g: [0], st: "done"}]}, generated: D.generated, days: 30, plan_more: true},
        };
      };
      globalThis.poll = () => Promise.resolve();
      globalThis.render = () => {};
    `);
    await run(ADM, "loadOverviewOcc(30, {force: true})");
    await run(ADM, "loadOverviewOccPlan(36, {force: true})");
    const sDef = run(ADM, `({urls: globalThis.__OCC_URLS.splice(0), hasHist: TIMELINE_STORE.history.byHost["srv-a"]?.length || 0, fullReq: TIMELINE_STORE.inFlight.fullReq})`);
    ok(sDef.urls.length === 2 && sDef.urls.every(x => !x.url.includes("scope=all")), `default 视角不应带 scope=all：${JSON.stringify(sDef.urls)}`);
    ok(sDef.hasHist === 1, "default 视角拉取后应写入 30 天历史缓存");

    run(ADM, 'setViewScope("all")');
    const afterAll = run(ADM, `({fullOcc: TIMELINE_STORE.fullOcc, histKeys: Object.keys(TIMELINE_STORE.history.byHost).length, fullReq: TIMELINE_STORE.inFlight.fullReq})`);
    ok(afterAll.fullOcc === null && afterAll.histKeys === 0 && afterAll.fullReq > sDef.fullReq,
      `切到 all 后应立即清空 TIMELINE_STORE 历史缓存并递增 inFlight.fullReq：${JSON.stringify(afterAll)}`);

    await run(ADM, "loadOverviewOcc(30, {force: true})");
    await run(ADM, "loadOverviewOccPlan(36, {force: true})");
    const sAll = run(ADM, "globalThis.__OCC_URLS.splice(0)");
    ok(sAll.length === 2 && sAll.every(x => x.url.includes("scope=all") && x.key.includes(":all:")),
      `all 视角拉取与 ETag key 均应带 scope=all：${JSON.stringify(sAll)}`);

    const USR = accCtx(snap, {...USER_ME, name: "amy", admin: false, account: true, write: true});
    run(USR, `
      globalThis.__OCC_URLS = [];
      globalThis.etagFetch = async (url, key) => { globalThis.__OCC_URLS.push({url, key}); return {notModified: false, body: {occ: {}, generated: D.generated, days: 30, plan_more: false}}; };
    `);
    await run(USR, "loadOverviewOcc(30, {force: true})");
    const sUsr = run(USR, "globalThis.__OCC_URLS.splice(0)");
    ok(sUsr.length === 1 && !sUsr[0].url.includes("scope=all"), `普通用户请求绝不应带 scope=all：${JSON.stringify(sUsr)}`);
  });

  t("timeline", "#1876 近景物理机远期 pinned 保底有界补拉、严格去重与等待表截断分离", async () => {
    const mkSnap = (occ, extra = {}) => {
      const s = clone(OV);
      s.occ_days = 2;
      s.occ_plan_until = NOW + 12 * H;
      s.occ_plan_more = true;
      s.occ_plan_end = NOW + 72 * H;
      s.occ = occ;
      return {...s, ...extra};
    };
    const S = mkSnap({
      "srv-a": [
        {p: "proj-a", n: "pin_13h", t0: NOW + 13 * H, t1: NOW + 15 * H, g: [0], st: "plan", pinned: true},
        {p: "proj-a", n: "pin_50h", t0: NOW + 50 * H, t1: NOW + 52 * H, g: [1], st: "plan", pinned: true},
      ],
      "srv-b": [{p: "proj-b", n: "near_ok", t0: NOW + 2 * H, t1: NOW + 3 * H, g: [0], st: "plan"}],
      "pool:shared": [{p: "proj-b", n: "pool_pin", t0: NOW + 14 * H, t1: NOW + 16 * H, g: [], st: "plan", pool_plan: true, pinned: true}],
    });
    const waitItems = Array.from({length: 120}, (_, i) => ({
      kind: "queue", project: "proj-a", name: `w_job_${i}`, root: "/data/p", queue: "jobs/s.txt",
      host: null, est_host: "srv-a", shared: "shared", backlog: true, gpu_n: 1,
      state: "backlog", why: "排队中", start: NOW + 600 + i * 300, pool_rank: i + 1,
    }));
    S.pool = {pools: [{
      id: "shared", host_id: "pool:shared", label: "共有池", exclusive: false,
      gpus: 4, free_gpus: 0, sched_free_gpus: 0, max_free_gpus: 0, online: 1, total: 1, running: 4, queued: 200,
      hosts: [{id: "srv-a", label: "srv-a", online: true, gpus: 4, free_gpus: 0}],
      queue: {lists: 1, claims: {"srv-a": 1}, backlog: 200, items: waitItems, items_total: 200, items_truncated: true},
    }]};
    const C = accCtx(S, ADMIN_ME, "#/");
    run(C, `
      globalThis.__OCC_URLS = [];
      globalThis.etagFetch = async (url) => {
        globalThis.__OCC_URLS.push(url);
        const isSecond = url.includes("plan_from_h=36");
        return {
          notModified: false,
          body: isSecond ? {
            occ: {"srv-a": [{p: "proj-a", n: "pin_50h", t0: D.generated + 50 * 3600, t1: D.generated + 52 * 3600, g: [1], st: "plan"}]},
            generated: D.generated, plan_only: true, plan_from: D.generated + 36 * 3600, plan_until: D.generated + 84 * 3600,
            plan_more: false, plan_end: D.generated + 72 * 3600,
          } : {
            occ: {"srv-a": [
              {p: "proj-a", n: "pin_13h", t0: D.generated + 13 * 3600, t1: D.generated + 15 * 3600, g: [0], st: "plan"},
              {p: "proj-a", n: "mid_20h", t0: D.generated + 20 * 3600, t1: D.generated + 22 * 3600, g: [0], st: "plan"},
            ]},
            generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_until: D.generated + 36 * 3600,
            plan_more: true, plan_end: D.generated + 72 * 3600,
          },
        };
      };
      TL.v = null; TL.cfg.set("tl", "near"); TL.fw = 4 * 3600;
      TLH = {hs: D.hosts, showHost: true};
    `);
    const need1 = run(C, `occNeedPlanH({t0: D.generated - 3600, t1: D.generated + 3 * 3600})`);
    ok(need1 === 36, `13h pinned 保底应有界预取首段 36h，实际 ${need1}`);
    run(C, `ensureOverviewOcc({t0: D.generated - 3600, t1: D.generated + 3 * 3600})`);
    await run(C, `TIMELINE_STORE.inFlight.planProm || Promise.resolve()`);
    const after1 = run(C, `({
      urls: globalThis.__OCC_URLS.slice(),
      pin13: occOf("srv-a").filter(x => x.n === "pin_13h"),
      pin50: occOf("srv-a").filter(x => x.n === "pin_50h"),
      mid20: occOf("srv-a").filter(x => x.n === "mid_20h").length,
      covered: occCoveredPlanH(),
    })`);
    ok(after1.urls.length === 1 && after1.urls[0].includes("plan_only=1") && after1.urls[0].includes("plan_from_h=12") && after1.urls[0].includes("plan_until_h=36"),
      `近景应仅发起一次 [12, 36) 有界补拉：${JSON.stringify(after1.urls)}`);
    ok(after1.pin13.length === 1 && !after1.pin13[0].pinned, `首屏 pin_13h 与分段合并后须严格去重只显示 1 次：${JSON.stringify(after1.pin13)}`);
    ok(after1.mid20 === 1 && after1.pin50.length === 1 && after1.covered === 36, `应合并 mid_20h 并保留未覆盖的 pin_50h：${JSON.stringify(after1)}`);
    run(C, `ensureOverviewOcc({t0: D.generated - 3600, t1: D.generated + 3 * 3600})`);
    ok(run(C, `globalThis.__OCC_URLS.length`) === 1, "已覆盖首段后再次 draw 不得重复请求");
    await run(C, `loadOverviewOccPlan(84)`);
    const after2 = run(C, `({pin50: occOf("srv-a").filter(x => x.n === "pin_50h")})`);
    ok(after2.pin50.length === 1 && !after2.pin50[0].pinned, "后续拉取 [36, 84) 后 pin_50h 也应严格去重只显示 1 次");
    const html = page(C, "#/");
    has(html, "加载更多（已显示 120 / 共 200 条，再加载 80 条）");
    clean(el(C, "tlbox").innerHTML, "#1876 近景补拉后时间线");

    // 边界不触发：超远期 48h/72h、右边界恰好 36h、仅 12h 内正常块、仅池待领虚拟行、手动拖动窗口、occ_plan_more=false
    const noTrigger = [
      ["48h 超远期", mkSnap({"srv-a": [{p: "proj-a", n: "p48", t0: NOW + 48 * H, t1: NOW + 50 * H, g: [0], st: "plan", pinned: true}]})],
      ["72h 超远期", mkSnap({"srv-a": [{p: "proj-a", n: "p72", t0: NOW + 72 * H, t1: NOW + 74 * H, g: [0], st: "plan", pinned: true}]})],
      ["恰好 36h 右边界", mkSnap({"srv-a": [{p: "proj-a", n: "p36", t0: NOW + 36 * H, t1: NOW + 38 * H, g: [0], st: "plan", pinned: true}]})],
      ["已有窗内正常块", mkSnap({"srv-a": [
        {p: "proj-a", n: "n2", t0: NOW + 2 * H, t1: NOW + 3 * H, g: [0], st: "plan"},
        {p: "proj-a", n: "p13", t0: NOW + 13 * H, t1: NOW + 15 * H, g: [1], st: "plan", pinned: true},
      ]})],
      ["仅池待领虚拟行", mkSnap({"pool:shared": [{p: "proj-a", n: "pp", t0: NOW + 13 * H, t1: NOW + 15 * H, g: [], st: "plan", pool_plan: true, pinned: true}]})],
      ["occ_plan_more=false", mkSnap({"srv-a": [{p: "proj-a", n: "p13", t0: NOW + 13 * H, t1: NOW + 15 * H, g: [0], st: "plan", pinned: true}]}, {occ_plan_more: false})],
    ];
    for (const [label, snap] of noTrigger) {
      const X = accCtx(snap, ADMIN_ME, "#/");
      run(X, `TL.v = null; TL.cfg.set("tl", "near"); TL.fw = 4 * 3600; TLH = {hs: D.hosts, showHost: true};`);
      const want = run(X, `occNeedPlanH({t0: D.generated - 3600, t1: D.generated + 3 * 3600})`);
      const expected = snap.occ_plan_more ? 12 : Infinity;
      ok(want === expected, `${label} 不应触发补拉，预期 ${expected} 实际 ${want}`);
    }
    const Xdrag = accCtx(S, ADMIN_ME, "#/");
    run(Xdrag, `TL.v = {a: -3600, b: 3 * 3600}; TL.cfg.set("tl", "near"); TLH = {hs: D.hosts, showHost: true};`);
    ok(run(Xdrag, `occNeedPlanH({t0: D.generated - 3600, t1: D.generated + 3 * 3600})`) === 12, "手动拖动窗口时不得触发近景保底预取");
  });

  t("timeline", "#1876 近景保底补拉：乱序旧请求失效、账号切换不污染与跨代次无递归", async () => {
    const S = clone(OV);
    S.occ_days = 2;
    S.occ_plan_until = NOW + 12 * H;
    S.occ_plan_more = true;
    S.occ_plan_end = NOW + 72 * H;
    S.occ = {"srv-a": [{p: "proj-a", n: "pin_14h", t0: NOW + 14 * H, t1: NOW + 16 * H, g: [0], st: "plan", pinned: true}]};
    const C = accCtx(S, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    run(C, `
      globalThis.__DEFER = [];
      globalThis.etagFetch = (url) => new Promise(resolve => { globalThis.__DEFER.push({url, resolve}); });
      TL.v = null; TL.cfg.set("tl", "near"); TL.fw = 4 * 3600;
      TLH = {hs: D.hosts, showHost: true};
    `);
    // 1) 发起旧账号请求，切换到普通用户后旧响应迟到不得污染新视图
    const pOld = run(C, `loadOverviewOccPlan(36, {force: true})`);
    ok(run(C, `globalThis.__DEFER.length`) === 1, "应挂起首个近景补拉请求");
    run(C, `ME = {name: "amy", admin: false, account: true, write: true}; D.occ = {}; D.occ_plan_more = false; tlStoreSyncOwner();`);
    run(C, `globalThis.__DEFER[0].resolve({
      notModified: false,
      body: {occ: {"srv-a": [{p: "proj-a", n: "leaked_old", t0: D.generated + 14 * 3600, t1: D.generated + 16 * 3600, g: [0], st: "plan"}]},
        generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_until: D.generated + 36 * 3600, plan_more: false}
    })`);
    const oldOk = await pOld;
    ok(oldOk === false && run(C, `occOf("srv-a").length === 0 && TIMELINE_STORE.forecast.chunks.length === 0`),
      "切换账号后迟到的旧补拉响应必须丢弃且不得污染新视图");

    // 2) 跨代次推进（D.generated 前进）时，未拖动近景模式调用 occSource()/tlRange()/drawTimeline() 零递归并保留旧视图
    const C2 = accCtx(S, {...ADMIN_ME, name: "boss", account: true, write: true, ops: true});
    run(C2, `
      globalThis.__G = D.generated;
      globalThis.etagFetch = async () => ({
        notModified: false,
        body: {
          occ: {"srv-a": [{p: "proj-a", n: "fresh_" + globalThis.__G, t0: globalThis.__G + 14 * 3600, t1: globalThis.__G + 16 * 3600, g: [0], st: "plan"}]},
          generated: globalThis.__G, plan_only: true, plan_from: globalThis.__G + 12 * 3600, plan_until: globalThis.__G + 36 * 3600,
          plan_more: true, plan_end: globalThis.__G + 72 * 3600,
        },
      });
      TL.v = null; TL.cfg.set("tl", "near"); TL.fw = 4 * 3600;
      TLH = {hs: D.hosts, showHost: true};
    `);
    await run(C2, `loadOverviewOccPlan(36, {force: true})`);
    run(C2, `occSource();`);
    const genRes = run(C2, `(() => {
      D.generated += 60;
      D.occ_plan_until = D.generated + 12 * 3600;
      D.occ = {"srv-a": [{p: "proj-a", n: "pin_14h", t0: D.generated + 14 * 3600, t1: D.generated + 16 * 3600, g: [0], st: "plan", pinned: true}]};
      globalThis.__G = D.generated;
      const src = occSource();
      const rng = tlRange();
      drawTimeline();
      return {ok: !!src && rng.t1 > rng.t0, keptOld: occOf("srv-a").some(x => x.n === "fresh_" + (D.generated - 60))};
    })()`);
    ok(genRes.ok && genRes.keptOld, `跨代次近景保底不得递归且切换期间须保留旧视图：${JSON.stringify(genRes)}`);
    await run(C2, `TIMELINE_STORE.inFlight.planProm || Promise.resolve()`);
    ok(run(C2, `occOf("srv-a").filter(x => x.n === "fresh_" + D.generated).length === 1 && occOf("srv-a").filter(x => x.n === "pin_14h").length === 0`),
      "新代次补拉完成后应原子替换并去重旧 pinned 保底块");
  });

  t("timeline", "#1877 plan_state 失效与合法空态清除旧预测不回填、reused 静默、旧快照兼容与网络失败保底", async () => {
    const mkSnap = (meta, occ, extra = {}) => ({
      ...clone(OV),
      generated: NOW,
      occ_days: 2,
      occ_plan_until: NOW + 12 * H,
      occ_plan_more: true,
      occ_plan_end: NOW + 72 * H,
      occ_meta: meta,
      occ,
      ...extra,
    });
    const runRow = (n = "run_keep") => ({p: "proj-a", n, t0: NOW - 1800, t1: NOW + 1800, g: [0], st: "run"});
    const farBody = (ver, n = "far_v1", metaExtra = {}) => ({
      occ: {"srv-a": [{p: "proj-a", n, t0: NOW + 14 * H, t1: NOW + 16 * H, g: [0], st: "plan"}]},
      occ_meta: {plan_version: ver, "srv-a": {plan_t: NOW - 60, plan_state: "ready", ...metaExtra}},
      generated: NOW, plan_only: true, plan_from: NOW + 12 * H, plan_until: NOW + 36 * H,
      plan_more: true, plan_end: NOW + 72 * H,
    });

    // a) + d) 同代次有效 -> plan_version 变化 + invalid（conflict / job_policy）：立刻清除旧预测与 lastView，保留运行行
    const C = accCtx(mkSnap(
      {plan_version: "a".repeat(24), "srv-a": {plan_t: NOW - 60, plan_state: "ready", gap: {kind: "par_limited", t0: NOW + 1800, t1: NOW + 5400, par: 1, cards: 2, idle: 1}}},
      {"srv-a": [runRow(), {p: "proj-a", n: "near_v1", t0: NOW + 3600, t1: NOW + 7200, g: [0], st: "plan"}]},
    ), ADMIN_ME, "#/");
    run(C, `
      globalThis.__PLAN_CALLS = 0;
      globalThis.etagFetch = async () => { globalThis.__PLAN_CALLS++; return {notModified: false, body: ${JSON.stringify(farBody("a".repeat(24)))}}; };
      TL.cfg.set("tl", "day"); TL.v = null; TLH = {hs: [D.hosts.find(h => h.id === "srv-a")], showHost: true};
    `);
    await run(C, `loadOverviewOccPlan(36, {force: true})`);
    const readyRes = run(C, `({
      names: occOf("srv-a").map(x => x.n),
      hasLv: !!TIMELINE_STORE.forecast.lastView,
      hint: occStatusHint(),
    })`);
    ok(readyRes.hasLv && readyRes.names.includes("far_v1") && readyRes.hint === "",
      `有效态应缓存 lastView 并保持 #tlctl 静默：${JSON.stringify(readyRes)}`);

    // 同一原始版本因 conflict 被拒（plan_version 变化 + invalid，即使仍带旧 plan 块与 gap）
    run(C, `
      globalThis.__PLAN_CALLS = 0;
      D = {...D, occ_meta: {plan_version: "${"b".repeat(24)}", "srv-a": {plan_t: D.generated - 60, plan_state: "invalid", reason: "conflict", gap: {kind: "par_limited", t0: D.generated + 1800, t1: D.generated + 5400, par: 1, cards: 2, idle: 1}}},
        occ: {"srv-a": [D.occ["srv-a"][0], D.occ["srv-a"][1]]}};
      ensureOverviewOcc();
      drawTimeline();
    `);
    const invRes = run(C, `({
      names: occOf("srv-a").map(x => x.n),
      hasLv: !!TIMELINE_STORE.forecast.lastView,
      chunks: TIMELINE_STORE.forecast.chunks.length,
      gen: occDisplayedGen(),
      hint: occStatusHint(),
      enHint: (() => { setLangPref("en"); const h = occStatusHint(); setLangPref("zh-CN"); return h; })(),
      meta: document.getElementById("tlmeta")?.innerHTML || "",
      calls: globalThis.__PLAN_CALLS,
    })`);
    ok(invRes.names.includes("run_keep") && !invRes.names.includes("near_v1") && !invRes.names.includes("far_v1"),
      `invalid 须保留运行行并清除旧预测：${JSON.stringify(invRes)}`);
    ok(!invRes.hasLv && invRes.chunks === 0 && invRes.gen === NOW && invRes.calls === 0,
      `invalid 须立即清空 lastView/chunks 且不再盲目补拉：${JSON.stringify(invRes)}`);
    has(invRes.hint, "排期校验未通过，等待重算", "conflict 提示应简洁克制：" + invRes.hint);
    has(invRes.enHint, "Forecast validation failed", "英文 conflict 提示应同步配齐：" + invRes.enHint);
    ok(!invRes.meta.includes("par_limited") && !invRes.meta.includes("空卡受限"), "invalid 不得展示旧 gap 摘要：" + invRes.meta);

    // 紧接网络失败仍不得回填被 invalid 清掉的旧 lastView
    run(C, `TIMELINE_STORE.error.plan = "offline"; TIMELINE_STORE.error.planGen = D.generated;`);
    ok(!run(C, `occOf("srv-a").some(x => x.n === "far_v1")`), "invalid 后即便网络失败也绝不回填旧 lastView");

    // reason = job_policy 文案区分
    run(C, `D = {...D, occ_meta: {plan_version: "${"c".repeat(24)}", "srv-a": {plan_state: "invalid", reason: "job_policy"}}};`);
    has(run(C, `occStatusHint()`), "排期规则已变，等待重算", "job_policy 应显示规则已变提示");
    has(run(C, `(() => { setLangPref("en"); const h = occStatusHint(); setLangPref("zh-CN"); return h; })()`),
      "Forecast policy changed", "英文 job_policy 提示应同步配齐");

    // 恢复为有效新版本时恢复预测且提示清空；随后模拟 fullOcc(planComplete) 遇到 invalid 亦不得回填旧预测
    run(C, `D = {...D, occ_meta: {plan_version: "${"d".repeat(24)}", "srv-a": {plan_state: "ready"}}, occ: {"srv-a": [${JSON.stringify(runRow())}, {p: "proj-a", n: "near_recovered", t0: D.generated + 3600, t1: D.generated + 7200, g: [0], st: "plan"}]}}; TIMELINE_STORE.error.plan = null;`);
    ok(run(C, `occOf("srv-a").some(x => x.n === "near_recovered") && occStatusHint() === ""`),
      "从 invalid 恢复为 ready 后应正常展示新预测且清空提示");
    run(C, `
      TIMELINE_STORE.fullOcc = {"srv-a": [${JSON.stringify(runRow())}, {p: "proj-a", n: "full_old_plan", t0: D.generated + 18 * 3600, t1: D.generated + 20 * 3600, g: [0], st: "plan"}]};
      TIMELINE_STORE.fullMeta = {plan_version: "${"d".repeat(24)}", "srv-a": {plan_state: "ready"}};
      TIMELINE_STORE.history.days = 7;
      TIMELINE_STORE.history.dataGen = D.generated;
      TIMELINE_STORE.forecast.planComplete = true;
      D = {...D, generated: D.generated + 60, occ_meta: {plan_version: "${"9".repeat(24)}", "srv-a": {plan_state: "invalid", reason: "conflict"}}, occ: {"srv-a": [${JSON.stringify(runRow())}]}};
    `);
    ok(run(C, `occOf("srv-a").some(x => x.n === "run_keep") && !occOf("srv-a").some(x => x.n === "full_old_plan") && !TIMELINE_STORE.forecast.planComplete`),
      "已缓存 fullOcc(planComplete) 遇 invalid 亦不得回填旧预测");

    // plan_only 响应返回同代次 invalid（即使 D.occ_meta 仍为 ready）也立即清除旧预测与 lastView
    const CP = accCtx(mkSnap(
      {plan_version: "a".repeat(24), "srv-a": {plan_state: "ready"}},
      {"srv-a": [runRow()]},
    ), ADMIN_ME, "#/");
    run(CP, `
      globalThis.__STEP = 1;
      globalThis.etagFetch = async () => ({
        notModified: false,
        body: globalThis.__STEP === 1
          ? ${JSON.stringify(farBody("a".repeat(24), "far_ok"))}
          : {occ: {}, occ_meta: {plan_version: "${"e".repeat(24)}", "srv-a": {plan_state: "invalid", reason: "conflict"}}, generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_until: D.generated + 36 * 3600, plan_more: false},
      });
      TL.cfg.set("tl", "day"); TL.v = null; TLH = {hs: [D.hosts.find(h => h.id === "srv-a")], showHost: true};
    `);
    await run(CP, `loadOverviewOccPlan(36, {force: true})`);
    ok(run(CP, `occOf("srv-a").some(x => x.n === "far_ok") && !!TIMELINE_STORE.forecast.lastView`), "首个分段应正常缓存");
    run(CP, `globalThis.__STEP = 2;`);
    await run(CP, `loadOverviewOccPlan(84, {force: true})`);
    const rejRes = run(CP, `({names: occOf("srv-a").map(x => x.n), hasLv: !!TIMELINE_STORE.forecast.lastView, hint: occStatusHint()})`);
    ok(rejRes.names.includes("run_keep") && !rejRes.names.includes("far_ok") && !rejRes.hasLv && rejRes.hint.includes("排期校验未通过"),
      `plan_only 返回 invalid 须立即清旧预测/lastView 并提示：${JSON.stringify(rejRes)}`);

    // 另一台不可见主机的 invalid 不得污染当前单机可见范围，且排除 plan_version 元字段
    const CS = accCtx(mkSnap(
      {plan_version: "f".repeat(24), "srv-a": {plan_state: "ready"}, "srv-hidden": {plan_state: "invalid", reason: "conflict"}},
      {"srv-a": [runRow(), {p: "proj-a", n: "near_vis", t0: NOW + 3600, t1: NOW + 7200, g: [0], st: "plan"}]},
    ), ADMIN_ME, "#/");
    run(CS, `TLH = {hs: [D.hosts.find(h => h.id === "srv-a")], showHost: true};`);
    ok(run(CS, `occOf("srv-a").some(x => x.n === "near_vis") && occStatusHint() === "" && occProjectionState().hasInvalid === false`),
      "不可见主机的 invalid 不应影响当前可见主机");

    // b) 全量可见主机合法 empty：立刻清除旧预测不回填 lastView，且无错误提示；多机部分 empty 不误清
    const CE = accCtx(mkSnap(
      {plan_version: "1".repeat(24), "srv-a": {plan_state: "ready"}},
      {"srv-a": [runRow()]},
    ), ADMIN_ME, "#/");
    run(CE, `
      globalThis.etagFetch = async () => ({notModified: false, body: ${JSON.stringify(farBody("1".repeat(24), "far_before_empty"))}});
      TL.cfg.set("tl", "day"); TL.v = null; TLH = {hs: [D.hosts.find(h => h.id === "srv-a")], showHost: true};
    `);
    await run(CE, `loadOverviewOccPlan(36, {force: true})`);
    ok(run(CE, `occOf("srv-a").some(x => x.n === "far_before_empty") && !!TIMELINE_STORE.forecast.lastView`),
      "切到 empty 前应先缓存有效 lastView");
    run(CE, `
      D = {...D, generated: D.generated + 60, occ_plan_more: false, occ_meta: {plan_version: "${"2".repeat(24)}", "srv-a": {plan_state: "empty"}},
        occ: {"srv-a": [${JSON.stringify(runRow())}]}};
      TIMELINE_STORE.error.plan = "offline";
      TIMELINE_STORE.error.planGen = D.generated;
    `);
    const empRes = run(CE, `({
      names: occOf("srv-a").map(x => x.n),
      hasLv: !!TIMELINE_STORE.forecast.lastView,
      hint: occStatusHint(),
      allEmpty: occProjectionState().allEmpty,
    })`);
    ok(empRes.allEmpty && empRes.names.includes("run_keep") && !empRes.names.includes("far_before_empty") && !empRes.hasLv && empRes.hint === "",
      `合法 empty 须清除旧预测/lastView 且不弹错误提示：${JSON.stringify(empRes)}`);

    // 多机：srv-a empty + srv-b 缺 occ_meta 但带 plan 行，不应误判 allEmpty
    const CM = accCtx(mkSnap(
      {"srv-a": {plan_state: "empty"}},
      {"srv-a": [runRow()], "srv-b": [{p: "proj-a", n: "other_plan", t0: NOW + 3600, t1: NOW + 7200, g: [0], st: "plan"}]},
    ), ADMIN_ME, "#/");
    run(CM, `TLH = {hs: [{id: "srv-a"}, {id: "srv-b"}], showHost: true};`);
    ok(run(CM, `occProjectionState().allEmpty === false && occOf("srv-b").some(x => x.n === "other_plan")`),
      "部分主机 empty 且另一可见主机有未带元数据 plan 时不得误判 allEmpty");

    // c) reused（hit / soft_throttled）：正常保留预测且 occStatusHint() 为空（严守 #1867）
    for (const reason of ["hit", "soft_throttled"]) {
      const CR = accCtx(mkSnap(
        {plan_version: "3".repeat(24), "srv-a": {plan_state: "reused", reason}},
        {"srv-a": [runRow(), {p: "proj-a", n: `plan_${reason}`, t0: NOW + 3600, t1: NOW + 7200, g: [0], st: "plan"}]},
      ), ADMIN_ME, "#/");
      run(CR, `TLH = {hs: [D.hosts.find(h => h.id === "srv-a")], showHost: true}; drawTimeline();`);
      const rr = run(CR, `({
        hasPlan: occOf("srv-a").some(x => x.n === "plan_${reason}"),
        hint: occStatusHint(),
        enHint: (() => { setLangPref("en"); const h = occStatusHint(); setLangPref("zh-CN"); return h; })(),
        ctl: document.getElementById("tlctl")?.innerHTML || "",
      })`);
      ok(rr.hasPlan && rr.hint === "" && rr.enHint === "" && !rr.ctl.includes("重算") && !rr.ctl.includes("校验"),
        `reused (${reason}) 须保留预测且不闪现故障提示：${JSON.stringify(rr)}`);
    }

    // e) 兼容无 plan_state、无 plan_t 旧快照不报错；网络失败且无 invalid/empty 时保留同范围 lastView
    const CL = accCtx(mkSnap(
      {"srv-a": {}},
      {"srv-a": [runRow(), {p: "proj-a", n: "legacy_plan", t0: NOW + 3600, t1: NOW + 7200, g: [0], st: "plan"}]},
    ), ADMIN_ME, "#/");
    run(CL, `
      globalThis.__FAIL_NET = false;
      globalThis.etagFetch = async () => {
        if (globalThis.__FAIL_NET) throw new Error("net");
        return {notModified: false, body: {occ: {"srv-a": [{p: "proj-a", n: "legacy_far", t0: D.generated + 14 * 3600, t1: D.generated + 16 * 3600, g: [0], st: "plan"}]}, occ_meta: {"srv-a": {}}, generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_until: D.generated + 36 * 3600, plan_more: true}};
      };
      TL.cfg.set("tl", "day"); TL.v = null; TLH = {hs: [D.hosts.find(h => h.id === "srv-a")], showHost: true};
    `);
    await run(CL, `loadOverviewOccPlan(36, {force: true})`);
    run(CL, `occSource(); globalThis.__FAIL_NET = true; D = {...D, generated: D.generated + 60, occ_meta: {"srv-a": {}}, occ: {"srv-a": [${JSON.stringify(runRow())}]}};`);
    await run(CL, `loadOverviewOccPlan(36, {force: true})`);
    const netRes = run(CL, `({
      names: occOf("srv-a").map(x => x.n),
      hasLv: !!TIMELINE_STORE.forecast.lastView,
      hint: occStatusHint(),
      proj: occProjectionState(),
    })`);
    ok(netRes.proj.state === "unknown" && netRes.hasLv && netRes.names.includes("legacy_far") && netRes.hint.includes("未来排队取不到"),
      `无 plan_state/plan_t 旧快照应兼容且网络失败保留同范围 lastView：${JSON.stringify(netRes)}`);
  });

  t("timeline", "#1877 R1 局部 invalid 不误清健康分量，池待领虚拟行/待加载分段不误判 allEmpty", async () => {
    const mkTwoSnap = (meta, occ, extra = {}) => ({
      ...clone(OV),
      generated: NOW,
      occ_days: 2,
      occ_plan_until: NOW + 12 * H,
      occ_plan_more: true,
      occ_plan_end: NOW + 72 * H,
      hosts: [
        {...clone(OV.hosts[0]), id: "host-a", label: "host-a", pool_id: "pool-a", status: {info: {gpus: [{i: 0}]}, running: [], waiting: []}},
        {...clone(OV.hosts[0]), id: "host-b", label: "host-b", pool_id: "", status: {info: {gpus: [{i: 0}]}, running: [], waiting: []}},
      ],
      pool: {pools: [{id: "pool-a", host_id: "pool:pool-a", label: "Pool A"}]},
      occ_meta: meta,
      occ,
      ...extra,
    });
    const runA = {p: "proj-a", n: "run_a", t0: NOW - 1800, t1: NOW + 1800, g: [0], st: "run"};
    const planA = {p: "proj-a", n: "plan_a_bad", t0: NOW + 3600, t1: NOW + 7200, g: [0], st: "plan"};
    const farA = {p: "proj-a", n: "far_a_old", t0: NOW + 14 * H, t1: NOW + 16 * H, g: [0], st: "plan"};
    const planB = {p: "proj-a", n: "plan_b_ok", t0: NOW + 3600, t1: NOW + 7200, g: [0], st: "plan"};
    const farB1 = {p: "proj-a", n: "far_b_v1", t0: NOW + 14 * H, t1: NOW + 16 * H, g: [0], st: "plan"};
    const farB2 = {p: "proj-a", n: "far_b_v2", t0: NOW + 14 * H, t1: NOW + 16 * H, g: [0], st: "plan"};
    const poolPlanA = {p: "proj-a", n: "pool_a_bad", t0: NOW + 4000, t1: NOW + 7600, g: [], st: "plan", pool_plan: true};

    // 1) host-a(pool-a) 为 invalid/conflict、host-b(独立机) 为 ready：
    //    先缓存两机 lastView，再让 host-a 失效：只剥离 host-a 与 pool:pool-a 的 plan（保留 run_a），
    //    过渡期保留 host-b 旧远期预测、且允许继续补拉 host-b 新远期分段，#tlctl 仍提示校验未通过
    const CP = accCtx(mkTwoSnap(
      {plan_version: "1".repeat(24), "host-a": {plan_state: "ready"}, "host-b": {plan_state: "ready"}},
      {"host-a": [runA, planA], "host-b": [planB], "pool:pool-a": [poolPlanA]},
    ), ADMIN_ME, "#/");
    run(CP, `
      globalThis.__ROUND = 1;
      globalThis.__CALLS = 0;
      globalThis.__DEFER = null;
      globalThis.etagFetch = () => {
        globalThis.__CALLS++;
        if (globalThis.__ROUND === 1) {
          return Promise.resolve({
            notModified: false,
            body: {
              occ: {"host-a": [${JSON.stringify(farA)}], "host-b": [${JSON.stringify(farB1)}]},
              occ_meta: {plan_version: "${"1".repeat(24)}", "host-a": {plan_state: "ready"}, "host-b": {plan_state: "ready"}},
              generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_until: D.generated + 36 * 3600, plan_more: true, plan_end: D.generated + 72 * 3600,
            },
          });
        }
        return new Promise(resolve => { globalThis.__DEFER = resolve; });
      };
      TL.cfg.set("tl", "day"); TL.v = null; TLH = {hs: D.hosts, showHost: true};
    `);
    await run(CP, `loadOverviewOccPlan(36, {force: true})`);
    ok(run(CP, `occOf("host-a").some(x => x.n === "far_a_old") && occOf("host-b").some(x => x.n === "far_b_v1") && !!TIMELINE_STORE.forecast.lastView`),
      "初始有效态应同时缓存两台主机远期预测");

    run(CP, `
      globalThis.__ROUND = 2;
      globalThis.__CALLS = 0;
      const nextGen = D.generated + 60;
      D = {...D, generated: nextGen, occ_plan_until: nextGen + 12 * 3600, occ_plan_end: nextGen + 72 * 3600,
        occ_meta: {plan_version: "${"2".repeat(24)}", "host-a": {plan_state: "invalid", reason: "conflict"}, "host-b": {plan_state: "ready"}},
        occ: {"host-a": [${JSON.stringify(runA)}, ${JSON.stringify(planA)}], "host-b": [${JSON.stringify(planB)}], "pool:pool-a": [${JSON.stringify(poolPlanA)}]}};
      ensureOverviewOcc();
    `);
    const mid = run(CP, `({
      a: occOf("host-a").map(x => x.n),
      pA: occOf("pool:pool-a").map(x => x.n),
      b: occOf("host-b").map(x => x.n),
      proj: occProjectionState(),
      hint: occStatusHint(),
      calls: globalThis.__CALLS,
    })`);
    ok(mid.proj.hasInvalid && !mid.proj.allInvalid && mid.proj.hasHealthy, `应识别为局部 invalid 且存在健康分量：${JSON.stringify(mid.proj)}`);
    ok(mid.a.includes("run_a") && !mid.a.includes("plan_a_bad") && !mid.a.includes("far_a_old") && mid.pA.length === 0,
      `过渡期必须立即剥离失效主机 host-a 与其所属池 pool:pool-a 的旧 plan 并保留 run_a：${JSON.stringify(mid)}`);
    ok(mid.b.includes("far_b_v1") && mid.calls === 1,
      `局部失效期间须保留健康主机 host-b 预测并允许补拉：${JSON.stringify(mid)}`);
    has(mid.hint, "排期校验未通过，等待重算", "局部 invalid 仍应显示克制静态提示");

    run(CP, `globalThis.__DEFER({
      notModified: false,
      body: {
        occ: {"host-a": [${JSON.stringify(farA)}], "host-b": [${JSON.stringify(farB2)}], "pool:pool-a": [${JSON.stringify(poolPlanA)}]},
        occ_meta: {plan_version: "${"2".repeat(24)}", "host-a": {plan_state: "invalid", reason: "conflict"}, "host-b": {plan_state: "ready"}},
        generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_until: D.generated + 36 * 3600, plan_more: false, plan_end: D.generated + 72 * 3600,
      },
    });`);
    await run(CP, `TIMELINE_STORE.inFlight.planProm || Promise.resolve()`);
    const end = run(CP, `({a: occOf("host-a").map(x => x.n), pA: occOf("pool:pool-a").map(x => x.n), b: occOf("host-b").map(x => x.n), hint: occStatusHint()})`);
    ok(end.a.includes("run_a") && !end.a.includes("far_a_old") && end.pA.length === 0 && end.b.includes("plan_b_ok") && end.b.includes("far_b_v2"),
      `新分段落盘后必须继续过滤失效主机及所属池，同时完整呈现健康主机 far_b_v2：${JSON.stringify(end)}`);
    has(end.hint, "排期校验未通过，等待重算", "失效主机未恢复前提示应保持");

    // 2) 物理机 occ_meta 全为 empty，但可见池待领虚拟行含有效 plan（及 occ_plan_more=true 场景）：均不得误判 allEmpty
    const poolWait = {p: "proj-a", n: "pool_wait_1", t0: NOW + 3600, t1: NOW + 7200, g: [], st: "plan", pool_plan: true};
    const CPW = accCtx(mkTwoSnap(
      {plan_version: "3".repeat(24), "host-a": {plan_state: "empty"}, "host-b": {plan_state: "empty"}},
      {"host-a": [runA], "host-b": [], "pool:pool-a": [poolWait]},
      {occ_plan_more: false},
    ), ADMIN_ME, "#/");
    run(CPW, `TLH = {hs: D.hosts, showHost: true};`);
    const pw = run(CPW, `({allEmpty: occProjectionState().allEmpty, poolRows: occOf("pool:pool-a").map(x => x.n), hint: occStatusHint()})`);
    ok(!pw.allEmpty && pw.poolRows.includes("pool_wait_1") && pw.hint === "",
      `存在可见池待领预测时不得判 allEmpty 或清空池预测：${JSON.stringify(pw)}`);

    const CPM = accCtx(mkTwoSnap(
      {plan_version: "4".repeat(24), "host-a": {plan_state: "empty"}, "host-b": {plan_state: "empty"}},
      {"host-a": [runA], "host-b": []},
      {occ_plan_more: true},
    ), ADMIN_ME, "#/");
    run(CPM, `
      globalThis.__MORE_CALLS = 0;
      globalThis.etagFetch = async () => { globalThis.__MORE_CALLS++; return {notModified: false, body: {occ: {"pool:pool-a": [{p: "proj-a", n: "pool_far", t0: D.generated + 14 * 3600, t1: D.generated + 16 * 3600, g: [], st: "plan", pool_plan: true}]}, occ_meta: {plan_version: "${"4".repeat(24)}", "host-a": {plan_state: "empty"}, "host-b": {plan_state: "empty"}}, generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_until: D.generated + 36 * 3600, plan_more: false}}; };
      TL.cfg.set("tl", "day"); TL.v = null; TLH = {hs: D.hosts, showHost: true};
      ensureOverviewOcc();
    `);
    await run(CPM, `TIMELINE_STORE.inFlight.planProm || Promise.resolve()`);
    const pm = run(CPM, `({allEmpty: occProjectionState().allEmpty, calls: globalThis.__MORE_CALLS, poolRows: occOf("pool:pool-a").map(x => x.n)})`);
    ok(!pm.allEmpty && pm.calls === 1 && pm.poolRows.includes("pool_far"),
      `可见池存在且 occ_plan_more=true 时不得判 allEmpty 或阻断远期池待领补拉：${JSON.stringify(pm)}`);

    // 3) 首段（sameGen=false）返回过期 plan_version 时须走整窗重拉且设置 error.plan，不得引发无限重拉风暴
    const CSB = accCtx(mkTwoSnap(
      {plan_version: "5".repeat(24), "host-a": {plan_state: "ready"}, "host-b": {plan_state: "ready"}},
      {"host-a": [runA], "host-b": [planB]},
    ), ADMIN_ME, "#/");
    run(CSB, `
      globalThis.__STORM_CALLS = 0;
      globalThis.etagFetch = async url => {
        globalThis.__STORM_CALLS++;
        if (url.includes("plan_only=1")) {
          return {notModified: false, body: {occ: {}, occ_meta: {plan_version: "${"0".repeat(24)}"}, generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_until: D.generated + 36 * 3600, plan_more: true}};
        }
        throw new Error("boom");
      };
      TL.cfg.set("tl", "day"); TL.v = null; TLH = {hs: D.hosts, showHost: true};
    `);
    await run(CSB, `loadOverviewOccPlan(36, {force: true})`);
    run(CSB, `ensureOverviewOcc();`);
    const sb = run(CSB, `({calls: globalThis.__STORM_CALLS, errPlan: TIMELINE_STORE.error.plan, errGen: TIMELINE_STORE.error.planGen, gen: D.generated})`);
    ok(sb.calls === 2 && !!sb.errPlan && sb.errGen === sb.gen,
      `首段返回过期 plan_version 须重拉全量并止损，绝不得无限重拉：${JSON.stringify(sb)}`);
  });
  ta("timeline", "#2207 共享来源主位、逐机预取与切窗撤销", async () => {
    const {view, first, tail, me} = J("far_preview.json")[0];
    const C = accCtx(view, me), pending = [];
    C.hold = url => new Promise(resolve => pending.push({url, resolve}));
    run(C, `tlStoreResetPlan(); etagFetch = hold; TLH = {hs: D.hosts, showHost:true}; TL.v = null;
      const meta = D.occ_meta, a = meta["srv-a"], b = meta["srv-b"], other = meta["srv-c"];
      const near = D.occ["srv-a"][0], direct = D.occ["srv-e"].find(occIsFar);
      const pin = () => occNearPinPrefetchH(D.generated, 12);
      const shared = id => occOf(id).filter(x => x.farSlot === "pool:pool-b");
      const sum = () => tlFarCountSum(Object.values(occSource()).flat());
    `);
    ok(run(C, "pin() === 36"), "已有直投桶仍须预取其他主机的共享桶");
    ok(run(C, `(() => {
      const raw = D.occ;
      TLH.hs = D.hosts.slice(0, 1);
      D.occ = {"srv-a":[near], "pool:pool-a":[direct]};
      const loaded = pin();
      D.occ = {"srv-a":[near,direct]};
      const missing = pin();
      delete a.far_slots;
      const behind = pin();
      a.far_slots = ["pool:pool-a"];
      D.occ = raw; TLH.hs = D.hosts;
      return loaded === 12 && missing === 36 && behind === 12 && tlFarCountSum([{st:"far"},{st:"far",count:0}]) === 0;
    })()`), "预取须扫描普通 plan 后的桶，缺计数的引用不得补 1");
    run(C, 'other.far_slots.push("pool:pool-a")');
    first.occ_meta = tail.occ_meta = run(C, "D.occ_meta");
    const load = run(C, "loadOverviewOccPlan(36)");
    pending.shift().resolve({body: first});
    await load;
    ok(run(C, `shared("srv-b").every(x => x.farPrimary) && shared("srv-c").every(x => !x.farPrimary)
      && tlFarCountSum(shared("srv-b")) === 0 && tlFarCountSum(shared("srv-c")) === 0`));
    const before = run(C, "sum()");
    ok(run(C, `D.hosts.reverse(); b.far_join = D.generated + 24*3600;
      shared("srv-c")[0].farPrimary && !shared("srv-b").some(x => x.farSource.t1 <= b.far_join)`),
      "首位已被近景覆盖时应让仍有区间的主机展示数字");
    ok(run(C, `b.far_join = D.generated + 20*3600;
      TL_POOL = "pool-b"; occOf("srv-c").some(x => x.farSlot === "pool:pool-a" && x.farPrimary)`));
    ok(run(C, `TL_POOL = ""; TLH.hs = D.hosts.filter(h => h.id === "srv-c");
      shared("srv-c").every(x => x.farPrimary) && sum()`) === before, "筛选重选不能改变全局完成数");
    run(C, `TLH.hs = D.hosts; TL.cfg.set("tl","week");`);
    const older = run(C, "loadOverviewOccPlan(84)"), newer = run(C, 'TL.cfg.set("tl","month"); loadOverviewOccPlan(occNeedPlanH())');
    ok(run(C, 'shared("srv-c").length === 3'), "切窗等待期间不能清空已到分片");
    ok(pending.length === 2 && pending.every(p => p.url.includes("plan_from_h=36")), JSON.stringify(pending));
    pending.pop().resolve({body: tail});
    await newer;
    pending.pop().resolve({body: {...tail, occ: {}}});
    ok(!await older && run(C, 'shared("srv-c").length === 4 && occOf("srv-a").some(x => x.t1 === D.occ_plan_end)'));
    ok(run(C, `D.generated += 60; D.occ_plan_until += 60; shared("srv-c").length === 4`), "同授权换代应保留旧条");
    const inflight = run(C, "loadOverviewOccPlan(36, {force:true})");
    ok(run(C, `delete other.far_slots; !shared("srv-c").length && !TIMELINE_STORE.forecast.lastView`), "撤权后禁复用旧引用");
    pending.pop().resolve({body: first});
    ok(!await inflight && run(C, '!shared("srv-c").length'), "迟到的分片不能恢复已撤授权");
    ok(run(C, `tlPresetWindow("week", 0, 24*3600) === TL_WIN.week && tlPresetWindow("month",0,null) === TL_WIN.month
      && tlPresetWindow("week", 0, 999*3600)[0] === -6 && tlPresetWindow("month", 0, 999*3600)[0] === -6`));
  });
};
