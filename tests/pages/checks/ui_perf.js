// 项目页大项目回归。按实际绘制行数和节点身份断言，耗时只用于离线对照。
"use strict";

function largeProject(base) {
  const host = base.hosts[0], group = base.groups[0], now = base.generated;
  const lanes = Array.from({length: 120}, (_, i) => ({id: "l" + i, label: "车道 " + (i + 1), host: host.id,
    managed: true, total: i < 60 ? 13 : 12, done: 6, unfinished: i < 60 ? 7 : 6, eta_ts: now + 3900}));
  const jobs = lanes.flatMap((l, i) => Array.from({length: l.total}, (_, k) => {
    const start = now + (k - 6) * 600 - 240, end = start + 560;
    const j = {id: "j" + i + "_" + k, lane: l.id, group: group.id, dur_min: 10, est_min: 10};
    if (k < 6) return {...j, status: "done", start_ts: start, end_ts: end};
    if (k === 6) return {...j, status: "running", start_ts: start, eta_ts: end, progress: [10, 100], elapsed_min: 4, remaining_min: 6};
    // 400 条跨车道依赖，含向上、向下、两端在视口外和两端在同侧的边。
    if (k <= 9 || (k === 10 && i < 40)) j.deps = [[base.id, "j" + ((i + (k === 7 ? 60 : 5)) % 120) + "_6"]];
    return {...j, status: "queued", plan_start_ts: start, eta_ts: end};
  }));
  return {...base, lanes, jobs, hosts: base.hosts.slice(0, 4), groups: [{...group, total: jobs.length, running: 120, done: 720,
    queued: 660, failed: 0, status: "运行中"}], alerts: [], markers: [], attempts: [], all_done_ts: now + 3900};
}

function checkBand(ctx) {
  const {t, ok, pjCtx, PJ, run, fire, app, has} = ctx;
  t("timeline", "大项目依赖线按带绘制，穿过视口的线、箭头、高亮与整图完全一致", () => {
    const C = pjCtx(largeProject(PJ), {});
    run(C, `TL.v = {a: -4800, b: 4800}; depHover("j54_6");
      let capture; const show = tlShow; tlShow = (box, rows, opts) => { capture = {box, rows, opts}; return show(box, rows, opts); };
      drawTimeline(); const {box, rows, opts} = capture;
      const frameAt = (band, prev) => {
        const out = {}; tlSvg(box, rows, {...opts, band, prev, out});
        return {sig: out.sig, part: out.part, parts: Object.fromEntries(out.parts), pos: DEPH.pos};
      };`);
    const full = run(C, "const full = frameAt(); full");
    const cut = run(C, "const band = [full.pos.j50_6.yt, full.pos.j69_6.yb]; frameAt(band, full.sig)");
    const lines = s => [...s.matchAll(/<g class="dl[^"]*" data-a="([^"]*)" data-b="([^"]*)">.*?<\/g>/g)];
    const all = lines(full.parts.un);
    ok(all.length === 400 && Object.keys(cut.pos).length === 1500, "全量端点或依赖边数不符");
    ok(cut.part && Object.keys(cut.parts).filter(k => /^r\d/.test(k) && cut.parts[k] != null).length === 20, "只应绘制 20 条车道");
    ok(cut.parts.l1 === null && cut.parts.r1 === null, "视口外不应生成标签或条");
    ok(JSON.stringify(full.pos) === JSON.stringify(cut.pos), "带外端点和整图位置不一致");
    const expected = all.filter(([, a, b]) => Math.max(full.pos[a].y, full.pos[b].y) >= full.pos.j50_6.yt
      && Math.min(full.pos[a].y, full.pos[b].y) <= full.pos.j69_6.yb);
    ok(expected.length < 400 && lines(cut.parts.un).map(x => x[0]).join("") === expected.map(x => x[0]).join(""), "跨带路径或高亮有差异");
    has(cut.parts.un, 'data-a="j80_6" data-b="j20_7"', "纵穿");
    const edge = run(C, "frameAt([full.pos.j20_7.yt, full.pos.j20_7.y], full.sig)");
    has(edge.parts.un, all.find(([, a, b]) => a === "j80_6" && b === "j20_7")[0], "目标条中心贴着带边，箭头在带外");
    has(cut.parts.r55, 'class="jg on" data-j="j54_6"', "带内高亮");
    run(C, 'TL.rz = 1; const originalBand = tlBand; tlBand = () => band; drawTimeline()');
    ok(run(C, 'box._tlp.get("r1") === null && box._tlp.get("r55") != null'), "改宽时应经 tlShow 裁剪");
    run(C, 'LS.set("tldep", false); drawTimeline()');
    const off = run(C, "frameAt(band, full.sig)");
    ok(off.parts.un === cut.parts.un && !off.parts.r1, "隐藏常驻线仍可高亮，仍应裁剪");
    run(C, 'TL.rz = 0; tlBand = originalBand; drawTimeline()');
    ok(run(C, 'box._tlp.get("un") === full.parts.un && box._tlp.get("r1") === full.parts.r1'), "静止后应补齐整图");
    fire(C, "click", {dataset: {id: "j54_6"}, closest(s) { return s.includes("rect.j") ? this : null; }, matches: s => s === "rect.j"});
    has(app(C), 'id="job-j54_6"', "点条展开并定位明细");
  });
}

// dom.js 没有 template.content。只给分区根和时间线分块建桩，区内的逐层对齐另见 morph.js。
function sectionDom(C, el) {
  const app = el(C, "app"), box = el(C, "tlbox"), writes = [];
  const make = C.document.createElement;
  if (!Object.getOwnPropertyDescriptor(app, "firstChild")) {
    Object.defineProperty(app, "firstChild", {get: () => app.children[0] || null, configurable: true});
  }
  app.insertBefore = (node, ref) => {
    const oldIdx = app.children.indexOf(node);
    if (oldIdx >= 0) app.children.splice(oldIdx, 1);
    const refIdx = ref ? app.children.indexOf(ref) : -1;
    app.children.splice(refIdx >= 0 ? refIdx : app.children.length, 0, node);
    node.parentElement = app;
    Object.defineProperty(node, "nextSibling", {get: () => app.children[app.children.indexOf(node) + 1] || null, configurable: true});
  };
  C.document.createElement = tag => tag !== "template" ? make(tag) : {
    set innerHTML(html) {
      const root = html.match(/^<(\w+)[^>]*>/)?.[0], children = [];
      if (root) {
        const n = make(root.match(/^<(\w+)/)[1]);
        Object.assign(n, {nodeType: 1, nodeName: n.tagName, attributes: [], hasAttribute: () => false, open: /\bopen\b/.test(root)});
        children.push(n);
      }
      writes.push(html);
      this.content = {children, querySelectorAll: () => []};
    }
  };
  let svg;
  box._tlh = null;
  box.querySelector = q => q === "svg" ? (svg = make("svg")) : null;
  box.querySelectorAll = q => q === "[data-tp]" ? [...box.innerHTML.matchAll(/data-tp="([^"]+)"/g)].map(m => ({dataset: {tp: m[1]}})) : [];
  return {writes, svg: () => svg, section: k => app.children.find(n => n.dataset.sec === k)};
}

function checkSections(ctx) {
  const {t, ok, pjCtx, PJ, run, el, has} = ctx;
  t("project", "大项目连续刷新只改运行中、单条车道和对应 SVG 块，折叠区与图表仍可用", () => {
    const snap = largeProject(PJ);
    snap.hosts.push({...snap.hosts[0], id: "node-extra", label: "新节点"});
    const C = pjCtx(snap, {}), {section, svg, writes} = sectionDom(C, el);
    const body = el(C, "jdet-body"), tables = snap.lanes.map(l => ({dataset: {lane: l.id}, box: {}, querySelector() { return this.box; }}));
    body.querySelectorAll = () => tables;
    run(C, 'MORPH_OK = true; SS.set("jobsOpen", true); SS.set("resOpen", true); TL.v = {a:-4800, b:4800}; render()');
    const jobs = section("jobs"), res = section("res"), tl = section("tl"), root = svg(), box = el(C, "tlbox");
    ok(jobs.open && res.open && tl && root, "分区未正确挂载");
    jobs.scrollTop = 90;
    writes.length = 0;
    run(C, 'for (let i = 0; i < 20; i++) { D.jobs[6].progress[0]++; render(); }');
    ok(section("jobs") === jobs && section("res") === res && jobs.open && res.open && jobs.scrollTop === 90, "折叠区被替换或丢失展开态");
    ok(section("tl") === tl && svg() === root && box._tle.get("") === root, "时间线卡或 SVG 被重建");
    ok(writes.length === 40 && writes.filter(h => h.startsWith('<table class="jdet">')).length === 20, "每轮只应解析两栏和一张表：" + writes.length);
    has(tables[0].box._table, "30/100", "任务表进度");
    has(box._tlp.get("r1"), "进度 30/100", "任务条提示");
    const ids = run(C, 'Object.keys(CH).filter(id => id.startsWith("chres"))');
    ok(ids.length, "资源小图未注册");
    run(C, 'D.jobs[6].speed = [[NOW-60, 1], [NOW, 2]]; LS.set("runview", "full"); render()');
    ok(run(C, 'Object.keys(CH).some(id => id.startsWith("chrun"))'), "新速度小图未注册");
    C.chartId = ids[0];
    ok(run(C, '!!chartHover({id:chartId, getBoundingClientRect:()=>({left:0,width:300}), querySelector:()=>({setAttribute(){}})}, {clientX:150})'), "速度图增加后资源图悬停失效");
    run(C, `const speedFig = {id: "chrun0", isConnected: true, getBoundingClientRect: () => ({left:0,width:300}),
      querySelector: () => ({setAttribute(k, v) { speedFig[k] = v; }})};
      const point = {clientX:300, clientY:30}; showTip(point, chartHover(speedFig, point), speedFig);
      speedFig.visibility = "hidden"; D.jobs[6].speed[1][1] = 7; render();`);
    ok(run(C, 'speedFig.visibility === "visible" && TIPS.txt.includes("7.0 步/分")'), "刷新后十字线与悬停读数应同步");
    run(C, 'SS.set("resOpen", false); render()');
    ok(run(C, '!Object.keys(CH).some(id => id.startsWith("chres"))'), "折叠后未释放资源图");
    run(C, 'D = null; render()');
    ok(run(C, '!sections.size && !Object.keys(CH).length'), "空数据仍保留分区和图表");
  });
}

function checkLegacyDone(ctx) {
  const {t, ok, has, J, mkCtx, pgSrc, run, el, app} = ctx;
  t("project", "#1663 100 组/5,000 任务老项目收起态等价且单轮仅汇总一次结束时间", () => {
    const snap = J("project_legacy_done.json");
    ok(snap.groups.length === 100 && snap.jobs.length === 5000, "夹具规模应为 100 组/5,000 任务");
    const C = mkCtx(pgSrc, snap, {filename: "page.js"});
    const installSpies = () => run(C, `
      window.__perfCnt = {finBuilds: 0, doneCalls: 0, jobsFilter: 0};
      const _origBuild = buildGroupFinMap, _origDone = groupsDoneList;
      buildGroupFinMap = jobs => { window.__perfCnt.finBuilds++; return _origBuild(jobs); };
      groupsDoneList = () => { window.__perfCnt.doneCalls++; return _origDone(); };
      const _hookJobs = arr => {
        if (!arr || arr.__perfHooked) return;
        const _f = arr.filter;
        arr.filter = function(...args) { window.__perfCnt.jobsFilter++; return _f.apply(this, args); };
        arr.__perfHooked = true;
      };
      _hookJobs(D.jobs);
    `);
    installSpies();
    run(C, "render()");
    const c1 = run(C, "({...window.__perfCnt})");
    ok(c1.finBuilds === 0, `首次 render 应复用 indexJobs 预聚合，不应再全表汇总：${JSON.stringify(c1)}`);
    ok(c1.doneCalls === 1, `单轮 render 中 colsStack 与 groupsCard 应复用同一次 groupsDoneList：${JSON.stringify(c1)}`);
    // 仅允许常数次 D.jobs.filter（kpis 2 次、colsStack 1 次、runningCard 1 次），禁止按组扫描
    ok(c1.jobsFilter <= 4, `单轮 render 不得按组反复 filter D.jobs：${JSON.stringify(c1)}`);

    // 等价性核对：与原始 Math.max(0, ...D.jobs.filter(...).map(...)) 逐组一致
    const eq = run(C, `(() => {
      const refFin = g => Math.max(0, ...D.jobs.filter(j => j.group === g.id).map(j => j.end_ts || 0));
      const refMany = D.groups.length > COMPACT.groups;
      const refOld = g => g.status === "完成" && (refMany || refFin(g) < NOW - 86400);
      const refDone = D.groups.filter(refOld).sort((a, b) => refFin(a) - refFin(b));
      const got = groupsDoneList();
      const sameOrder = got.done.length === refDone.length && got.done.every((g, i) => g.id === refDone[i].id && got.fin(g) === refFin(g));
      const sameOld = D.groups.every(g => got.old(g) === refOld(g));
      return {sameOrder, sameOld, many: got.many === refMany, doneN: got.done.length, lastIds: got.done.slice(-COMPACT.sq).map(g => g.id)};
    })()`);
    ok(eq.sameOrder && eq.sameOld && eq.many && eq.doneN === 100, `groupsDoneList 结果须与原实现完全等价：${JSON.stringify(eq)}`);

    const h = app(C);
    has(h, '<details class="gdone" data-lazy="gdone">', "100 组已完成应默认收起且懒加载");
    has(h, "100", "收起汇总应含组数");
    has(h, "5000", "收起汇总应含任务数");
    const sqIds = [...h.matchAll(/data-gsq="([^"]+)"/g)].map(m => m[1]);
    ok(sqIds.length === 48 && JSON.stringify(sqIds) === JSON.stringify(eq.lastIds), "收起态色块顺序与最近 48 项须一致");

    // 模拟 setData(新快照) + render()：单轮全表汇总次数 === 1，groupsDoneList === 1
    C.NEXT_SNAP = JSON.parse(JSON.stringify(snap));
    const c2 = run(C, `
      window.__perfCnt.finBuilds = 0; window.__perfCnt.doneCalls = 0; window.__perfCnt.jobsFilter = 0;
      _hookJobs(NEXT_SNAP.jobs);
      setData(NEXT_SNAP);
      render();
      ({...window.__perfCnt});
    `);
    ok(c2.finBuilds === 1 && c2.doneCalls === 1 && c2.jobsFilter <= 4, `setData+render 应仅全表汇总 1 次且不按组 filter：${JSON.stringify(c2)}`);

    // 模拟直接替换 D.jobs（跳过 setData）+ render()：引用变更仍只懒汇总 1 次
    const c3 = run(C, `
      window.__perfCnt.finBuilds = 0; window.__perfCnt.doneCalls = 0; window.__perfCnt.jobsFilter = 0;
      const altJobs = [...D.jobs];
      _hookJobs(altJobs);
      D = {...D, jobs: altJobs};
      render();
      ({...window.__perfCnt});
    `);
    ok(c3.finBuilds === 1 && c3.doneCalls === 1 && c3.jobsFilter <= 4, `替换 D.jobs 后 render 应仅汇总 1 次：${JSON.stringify(c3)}`);

    // 展开收起列表复用已有缓存，不重扫 D.jobs
    const c4 = run(C, `
      window.__perfCnt.finBuilds = 0; window.__perfCnt.jobsFilter = 0;
      const rowsHtml = groupsDoneRowsHtml();
      ({finBuilds: window.__perfCnt.finBuilds, jobsFilter: window.__perfCnt.jobsFilter, rowCount: (rowsHtml.match(/data-gid="/g) || []).length});
    `);
    ok(c4.finBuilds === 0 && c4.jobsFilter === 0 && c4.rowCount === 100, `展开已完成列表不应重扫 D.jobs：${JSON.stringify(c4)}`);

    // 边界值等价：空组、null/0/-10/NaN、数字字符串 end_ts、空串 group id
    const edgeOk = run(C, `(() => {
      const m = buildGroupFinMap([
        {group: "", end_ts: 42},
        {group: "g_null", end_ts: null},
        {group: "g_neg", end_ts: -10},
        {group: "g_nan", end_ts: NaN},
        {group: "g_str", end_ts: "999"},
        {group: "g_str", end_ts: "1234"},
      ]);
      return m.get("") === 42 && !m.has("g_null") && !m.has("g_neg") && !m.has("g_nan") && m.get("g_str") === 1234 && !m.has("g_empty");
    })()`);
    ok(edgeOk, "buildGroupFinMap 边界值处理须与 Math.max(0, ...map(j => j.end_ts || 0)) 等价");
  });
}

function checkScaleSigChecks(ctx) {
  const {t, ok, J, EVN, H, mkCtx, pgSrc, run, el} = ctx;
  t("timeline", "#1663 project_scale 单次 drawTimeline 与 EV/模式/语言切换仅校验 1 次签名", () => {
    const snap = J("project_scale.json");
    ok(snap.lanes.length === 40 && snap.jobs.length === 1942, `project_scale 规模不符：lanes=${snap.lanes.length} jobs=${snap.jobs.length}`);
    const C = mkCtx(pgSrc, snap, {filename: "page.js"});
    C.EV_BACK = EVN;
    run(C, `
      window.__sigCnt = {lane: 0, ev: 0};
      const _origLaneSig = pgLaneSig, _origEvSig = pgEvSig;
      pgLaneSig = d => { window.__sigCnt.lane++; return _origLaneSig(d); };
      pgEvSig = ev => { window.__sigCnt.ev++; return _origEvSig(ev); };
      TL.v = {a: ${-24 * H}, b: ${6 * H}};
    `);
    const snapStep = expr => run(C, `(() => {
      const l0 = window.__sigCnt.lane, e0 = window.__sigCnt.ev, st0 = tlGetCacheStats();
      ${expr};
      const st1 = tlGetCacheStats();
      return {dLane: window.__sigCnt.lane - l0, dEv: window.__sigCnt.ev - e0, dChecks: st1.sigChecks - st0.sigChecks, dRev: st1.dataRev - st0.dataRev, dHits: st1.dataHits - st0.dataHits, dVpRev: st1.vpRev - st0.vpRev, dVpHits: st1.vpHits - st0.vpHits};
    })()`);

    const stInit = run(C, "tlGetCacheStats()");
    ok(stInit.sigChecks === 1 && stInit.dataRev === 1 && stInit.dataHits === 0, `加载首绘应仅校验 1 次签名：${JSON.stringify(stInit)}`);

    const s0 = snapStep("drawTimeline()");
    ok(s0.dLane === 1 && s0.dEv === 1 && s0.dChecks === 1 && s0.dRev === 0 && s0.dHits === 1 && s0.dVpRev >= 1, `同数据改视口重绘应命中数据层且仅校验 1 次签名：${JSON.stringify(s0)}`);
    ok(el(C, "tlbox").innerHTML.includes("车道 1"), "project_scale 首绘应渲染时间线车道");

    const s1 = snapStep("EV = EV_BACK; onEventsLoaded(true)");
    ok(s1.dLane === 1 && s1.dEv === 1 && s1.dChecks === 1 && s1.dRev === 1 && s1.dHits === 0, `EV 回填重绘应仅校验 1 次签名并重建数据层：${JSON.stringify(s1)}`);

    const s2 = snapStep(`TL.v = {a: ${-12 * H}, b: ${2 * H}}; drawTimeline()`);
    ok(s2.dLane === 1 && s2.dEv === 1 && s2.dChecks === 1 && s2.dRev === 0 && s2.dHits === 1 && s2.dVpRev >= 1, `缩放重绘应命中数据层且仅校验 1 次签名：${JSON.stringify(s2)}`);

    const s3 = snapStep("drawTimeline()");
    ok(s3.dLane === 1 && s3.dEv === 1 && s3.dChecks === 1 && s3.dRev === 0 && s3.dHits === 1 && s3.dVpRev === 0 && s3.dVpHits >= 1, `同数据同视口应双层命中且仅校验 1 次签名：${JSON.stringify(s3)}`);

    const s4 = snapStep('ME = {...ME, lang: "en", resolved_lang: "en"}; onPageLangChange()');
    ok(s4.dLane === 1 && s4.dEv === 1 && s4.dChecks === 1 && s4.dRev === 1 && s4.dHits === 0, `语言切换应失效数据层且仅校验 1 次签名：${JSON.stringify(s4)}`);

    // 模式切换失效语义验证（需含共享可拆车道）
    const shSnap = J("project_shared.json");
    const CS = mkCtx(pgSrc, shSnap, {filename: "page.js"});
    CS.EV0 = EVN;
    run(CS, `
      EV = EV0;
      window.__sigCnt = {lane: 0, ev: 0};
      const _origLaneSig = pgLaneSig, _origEvSig = pgEvSig;
      pgLaneSig = d => { window.__sigCnt.lane++; return _origLaneSig(d); };
      pgEvSig = ev => { window.__sigCnt.ev++; return _origEvSig(ev); };
      drawTimeline();
    `);
    const sm = run(CS, `(() => {
      const l0 = window.__sigCnt.lane, e0 = window.__sigCnt.ev, st0 = tlGetCacheStats();
      LS.set("tlmode", "host"); drawTimeline();
      const st1 = tlGetCacheStats();
      return {dLane: window.__sigCnt.lane - l0, dEv: window.__sigCnt.ev - e0, dChecks: st1.sigChecks - st0.sigChecks, dRev: st1.dataRev - st0.dataRev};
    })()`);
    ok(sm.dLane === 1 && sm.dEv === 1 && sm.dChecks === 1 && sm.dRev === 1, `模式切换应失效数据层且仅校验 1 次签名：${JSON.stringify(sm)}`);
  });
}

function checkDenseGaps(ctx) {
  const {t, ok, J, H, mkCtx, pgSrc, run} = ctx;
  t("timeline", "#1663 密集依赖与多空档合成夹具仅校验 1 次签名且 EV 变更正确失效", () => {
    const snap = J("project_dense_gaps.json");
    const ev = J("events_dense_gaps.json");
    const C = mkCtx(pgSrc, snap, {filename: "page.js"});
    C.EV0 = ev;
    const r0 = run(C, `(() => {
      const stInit = tlGetCacheStats();
      EV = EV0;
      let laneSig = 0, evSig = 0;
      const _ol = pgLaneSig, _oe = pgEvSig;
      pgLaneSig = d => { laneSig++; return _ol(d); };
      pgEvSig = e => { evSig++; return _oe(e); };
      TL.v = {a: ${-36 * H}, b: ${8 * H}};
      drawTimeline();
      const dc = PG_DATA_CACHE, st = tlGetCacheStats();
      const gaps = [...dc.gapsByLane.values()].flat();
      EV = {...EV, events: {...EV.events, "srv-a": [...(EV.events["srv-a"] || []), {t: NOW - 3600, kind: "override", act: "add", okind: "drain", msg: "合成排空"}]}};
      drawTimeline();
      const st2 = tlGetCacheStats();
      return {
        initChecks: stInit.sigChecks, initRev: stInit.dataRev,
        laneSig, evSig, dChecks: st.sigChecks - stInit.sigChecks, dRev: st.dataRev - stInit.dataRev,
        dChecks2: st2.sigChecks - st.sigChecks, dRev2: st2.dataRev - st.dataRev,
        edges: dc.edges.length, gapCount: gaps.length, whyCount: gaps.filter(g => g.why.length > 0).length,
      };
    })()`);
    ok(r0.initChecks === 1 && r0.initRev === 1, `加载首绘应仅校验 1 次签名：${JSON.stringify(r0)}`);
    ok(r0.dChecks === 1 && r0.dRev === 1 && r0.dChecks2 === 1 && r0.dRev2 === 1 && r0.laneSig === 2 && r0.evSig === 2, `EV 回填与变更均须失效数据层且各仅校验 1 次签名：${JSON.stringify(r0)}`);
    ok(r0.edges >= 100 && r0.gapCount >= 20 && r0.whyCount >= 1, `密集依赖多空档夹具应真实覆盖依赖与空档归因：${JSON.stringify(r0)}`);
  });
}

function checkDragFlush1664(ctx) {
  const {ta, ok, pjCtx, PJ, NOW, el, run} = ctx;
  ta("timeline", "#1664 拖动期间收到新快照记 PENDING，松手/pointercancel/blur/触屏纵滚/tlResetView 清空 TL.d 且最多补刷 1 次", async () => {
    const P = pjCtx(PJ, {events: {}, occ: {}, colors: {}, person_colors: {}});
    run(P, `
      L = {};
      const box = document.getElementById("tlbox");
      const origAdd = box.addEventListener;
      box.addEventListener = (k, fn, o) => { (L[k] ||= []).push(fn); return origAdd?.call(box, k, fn, o); };
      box.getBoundingClientRect = () => ({left: 0, top: 0, width: box.clientWidth});
      box.setPointerCapture = () => {};
      box.releasePointerCapture = () => {};
      box._tl = 0;
      render();
      RENDERS = 0; _origRr = rerender; rerender = () => { RENDERS++; return _origRr(); };
      loadEvents = () => Promise.resolve(false);
      mkResp = (status, body, etag) => ({
        ok: status >= 200 && status < 300,
        status,
        headers: {get: k => String(k).toLowerCase() === "etag" ? etag : null},
        json: async () => body,
      });
    `);
    // 1) 鼠标拖动期间 poll 返回新快照：不打断拖动（RENDERS === 0）且置 PENDING = true；松手后清空 TL.d 且恰补刷 1 次
    run(P, `
      L.pointerdown[0]({button: 0, pointerType: "mouse", pointerId: 1, clientX: 300, clientY: 50, target: {closest: () => null}, preventDefault() {}});
      L.pointermove[0]({pointerId: 1, clientX: 340, clientY: 50, target: {closest: () => null}});
      fetch = () => Promise.resolve(mkResp(200, {...D, generated: ${NOW + 60}}, "drag-1"));
    `);
    ok(run(P, "!!TL.d && TL.d.moved === true"), "拖动移动后 TL.d 应为真");
    await run(P, "poll()");
    ok(run(P, "RENDERS === 0 && PENDING === true"), "拖动期间收到新快照应暂缓重绘并记录 PENDING");
    run(P, `L.pointerup[0]({pointerId: 1});`);
    ok(run(P, `TL.d === null && PENDING === false && RENDERS === 1 && NOW === ${NOW + 60}`),
      "松手后应清空 TL.d 且恰补刷 1 次");
    run(P, "tlResetView();");
    ok(run(P, "RENDERS === 1"), "松手已补刷后再次 tlResetView 不得重复补刷");

    // 2) pointercancel 取消拖动：清空 TL.d 且恰补刷 1 次
    run(P, `
      L.pointerdown[0]({button: 0, pointerType: "mouse", pointerId: 2, clientX: 300, clientY: 50, target: {closest: () => null}, preventDefault() {}});
      L.pointermove[0]({pointerId: 2, clientX: 330, clientY: 50, target: {closest: () => null}});
      PENDING = true;
      L.pointercancel[0]({pointerId: 2});
    `);
    ok(run(P, "TL.d === null && PENDING === false && RENDERS === 2"), "pointercancel 后应清空 TL.d 且恰补刷 1 次");

    // 3) 窗口失焦 blur：清空 TL.d 与 TL.lk 且恰补刷 1 次
    run(P, `
      L.pointerdown[0]({button: 0, pointerType: "mouse", pointerId: 3, clientX: 300, clientY: 50, target: {closest: () => null}, preventDefault() {}});
      L.pointermove[0]({pointerId: 3, clientX: 330, clientY: 50, target: {closest: () => null}});
      PENDING = true;
      for (const fn of winOn.blur || []) fn();
    `);
    ok(run(P, "TL.d === null && TL.lk === null && PENDING === false && RENDERS === 3"), "窗口 blur 后应清空 TL.d/TL.lk 且恰补刷 1 次");

    // 4) 触屏纵向滚动让渡：不破坏 touchVerticalYield 且清空 TL.d 后补刷 1 次
    run(P, `
      L.pointerdown[0]({button: 0, pointerType: "touch", pointerId: 4, clientX: 300, clientY: 50, target: {closest: () => null}, preventDefault() {}});
      PENDING = true;
      L.pointermove[0]({pointerId: 4, clientX: 301, clientY: 72, target: {closest: () => null}});
    `);
    ok(run(P, "TL.d === null && PENDING === false && RENDERS === 4"), "触屏纵向滚动让渡后应清空 TL.d 且恰补刷 1 次");

    // 5) tlResetView() 显式清理外部模拟的 TL.d / TL.lk / TL.v 且最多补刷 1 次
    run(P, `
      TL.d = {x: 0, r: tlRange(), moved: true}; TL.lk = {rows: new Map(), lw: 0, flags: {}}; TL.v = {a: -3600, b: 3600}; PENDING = true;
      tlResetView();
      tlResetView();
    `);
    ok(run(P, "TL.d === null && TL.lk === null && TL.v === null && PENDING === false && RENDERS === 5"),
      "tlResetView 应彻底重置 TL.d/TL.lk/TL.v 且最多补刷 1 次");
  });
}

function checkGapEventIndexing1722(ctx) {
  const {t, ok, PJ, NOW, H, mkCtx, pgSrc, run} = ctx;
  t("timeline", "#1722 P2-04 密集空档先按视口裁剪再二分查事件、超长 wait 闭区间命中且同轨 mid 索引与暴力扫描等价", () => {
    const baseT = Math.floor(NOW / 60) * 60;
    const host = {...PJ.hosts[0], id: "srv-p2", label: "合成机 P2"};
    const lane = {id: "lp2", label: "密集车道", host: host.id, root: "/r", queue: "q", managed: true, total: 200, done: 200, unfinished: 0};
    const jobs = Array.from({length: 200}, (_, i) => {
      const start = baseT - (200 - i) * 1500;
      return {id: "gj" + i, lane: lane.id, group: PJ.groups[0].id, status: "done", start_ts: start, end_ts: start + 300, dur_min: 5, est_min: 5};
    });
    const events = [];
    for (let i = 0; i < 1500; i++) {
      const et = baseT - 300000 + i * 200;
      if (i % 15 === 0) events.push({t: et, kind: "qend", root: "/r", queue: "q", msg: "队列结束"});
      else events.push({t: et, kind: "wait", root: "/r", queue: "q", name: "gj" + (i % 200), why: "资源不足", dt: [0, 60]});
    }
    // 放入一条超长聚合桶 wait 事件，其最左命中时刻 t - maxDt 恰落在目标空档的右端点 lo 上（测试闭区间）
    const targetGapStart = jobs[80].end_ts, targetGapEnd = jobs[81].start_ts;
    const longEvtT = targetGapEnd + 7200;
    events.push({t: longEvtT, kind: "wait", root: "/r", queue: "q", name: "gj81", why: "超长等待闭区间", dt: [7200]});
    events.push({t: targetGapStart + 100, kind: "override", act: "add", okind: "drain", msg: "排空"});
    events.push({t: targetGapStart + 500, kind: "override", act: "del", okind: "drain", msg: "恢复"});
    const snap = {...PJ, generated: baseT, hosts: [host], lanes: [lane], jobs, attempts: [], markers: [], spans: [[baseT - 320000, baseT]]};
    const evData = {events: {[host.id]: events.reverse()}, occ: {}, colors: {}, person_colors: {}};
    const C = mkCtx(pgSrc, snap, {filename: "page.js"});
    C.EV_D = evData;
    const r = run(C, `(() => {
      EV = EV_D;
      pgResetPerfStats();
      TL.v = {a: ${-4 * H}, b: ${H}};
      drawTimeline();
      const s1 = pgGetPerfStats();
      const dc = PG_DATA_CACHE;
      const allGaps = [...dc.gapsByLane.values()].flat();
      const explained1 = allGaps.filter(g => g._explained).length;
      const unexp1 = allGaps.filter(g => !g._explained && g.why.length === 0).length;

      // 拖动到覆盖 jobs[80]..jobs[81] 的历史窗口：不重建 EV 索引，且补算新进入视口的空档（含超长 wait 闭区间端点与 drain）
      const shiftA = ${jobs[78].start_ts - baseT};
      const shiftB = ${jobs[85].end_ts - baseT};
      TL.v = {a: shiftA, b: shiftB};
      drawTimeline();
      const s2 = pgGetPerfStats();
      const target = allGaps.find(g => g.a === ${targetGapStart} && g.b === ${targetGapEnd});
      const hitLong = !!target?.why?.some(w => String(w.text || "").includes("超长等待闭区间"));
      const hitDrain = !!target?.why?.some(w => w.k === "drain");

      // 同轨 mid 邻位二分 + 三元游标索引与暴力线性扫描 100% 等价验证
      const seq = [
        [0, "A"], [10, "A"], [20, "B"], [30, "B"], [40, "A"], [50, "C"],
        [60, "B"], [70, "C"], [80, "D"], [80.0005, "E"], [90, "A"],
      ];
      const P = {};
      const xs = seq.map(([x0, bk], idx) => { const id = "t" + idx; P[id] = {x0, barKey: bk}; return [x0, id]; });
      const ti = buildTrackMidIndex(xs.slice(), P);
      let midMismatch = 0;
      for (let i = 0; i < seq.length; i++) {
        for (let j = i + 1; j < seq.length; j++) {
          const idA = "t" + i, idB = "t" + j;
          const A = P[idA], B = P[idB];
          const ref = xs.some(([x, id]) => id !== idA && id !== idB && P[id].barKey !== A.barKey && P[id].barKey !== B.barKey && x > A.x0 + 1e-3 && x < B.x0 - 1e-3);
          const got = hasMidBar(ti, A.x0, B.x0, A.barKey, B.barKey);
          if (ref !== got) midMismatch++;
        }
      }
      // depChain 复用预建 depFwd/depRev 与无缓存结果完全一致
      const testEdges = [["a", "b"], ["b", "c"], ["x", "b"], ["c", "d"]];
      const chCached = [...(depChain("b", testEdges, {edges: testEdges, depFwd: depNext(testEdges), depRev: depNext(testEdges.map(([u, v]) => [v, u]))}) || [])].sort();
      const chRaw = [...(depChain("b", testEdges, null) || [])].sort();
      return {
        totalGaps: allGaps.length, explained1, unexp1,
        evIdx1: s1.evIndexBuilds, evIdx2: s2.evIndexBuilds,
        visits1: s1.evGapVisits, visits2: s2.evGapVisits,
        scans1: s1.evGapScans,
        hitLong, hitDrain,
        midMismatch,
        chainEq: JSON.stringify(chCached) === JSON.stringify(chRaw) && chCached.length === 5,
      };
    })()`);
    ok(r.totalGaps === 199, `应生成 199 个历史空档：${JSON.stringify(r)}`);
    ok(r.evIdx1 === 1 && r.evIdx2 === 1, `EV 索引只应构建 1 次且拖动不重排：${JSON.stringify(r)}`);
    ok(r.explained1 > 0 && r.explained1 < 40 && r.unexp1 > 150, `视口外空档应跳过事件解释：${JSON.stringify(r)}`);
    ok(r.visits1 < 500 && r.visits2 < 5000, `空档事件扫描必须为局部二分而非平方级（199×1500=298500）：${JSON.stringify(r)}`);
    ok(r.hitLong && r.hitDrain, `拖入历史窗口后应补算 drain 与超长 wait 闭区间端点事件：${JSON.stringify(r)}`);
    ok(r.midMismatch === 0 && r.chainEq, `同轨 mid 二分索引与 depChain 缓存必须 100% 等价：${JSON.stringify(r)}`);
  });
}

function checkPreComputeInvalidation1722(ctx) {
  const {ta, ok, PJ, NOW, mkCtx, pgSrc, run, el} = ctx;
  ta("project", "#1722 P2-05 心跳仅推进 generated（content_rev 未变）时零重算，交互/EV/修订号/语言变更精准失效", async () => {
    const baseT = Math.floor(NOW / 60) * 60;
    const snap = largeProject({...PJ, generated: baseT});
    snap.hosts.push({...snap.hosts[0], id: "node-extra", label: "新节点"});
    snap.revisions = {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"};
    snap.content_rev = "c1";
    snap.spans = [[baseT - 7200, baseT]];
    const C = mkCtx(pgSrc, snap, {filename: "page.js"});
    sectionDom(C, el);
    el(C, "jdet-body");
    run(C, 'MORPH_OK = true; SS.set("jobsOpen", true); SS.set("resOpen", true); TL.v = {a: -4800, b: 4800}; render();');
    const rHb = run(C, `(() => {
      pgResetPerfStats();
      for (let i = 1; i <= 3; i++) {
        setData({...D, generated: ${baseT} + i * 10, spans: [[${baseT - 7200}, ${baseT} + i * 10]]});
        render();
      }
      const st = pgGetPerfStats();
      const chOk = Object.keys(CH).some(id => id.startsWith("chres"));
      return {now: NOW, st, chOk};
    })()`);
    ok(rHb.now === baseT + 30 && rHb.chOk, `心跳应推进 NOW 并保留缓存分区的资源曲线 CH 注册：${JSON.stringify(rHb)}`);
    ok(rHb.st.jobIndexBuilds === 0 && rHb.st.groupsBuilds === 0 && rHb.st.groupDoneSorts === 0
        && rHb.st.histBuilds === 0 && rHb.st.depEdgeBuilds === 0 && rHb.st.evIndexBuilds === 0,
      `纯心跳期间索引/分组排序/历史/依赖重建计数须全为 0：${JSON.stringify(rHb.st)}`);
    for (const sec of ["ann", "top", "push", "kpi", "tl", "cols", "res", "jobs", "foot"]) {
      ok((rHb.st.secBuilds[sec] || 0) === 0 && rHb.st.secHits[sec] === 3,
        `同分钟纯心跳下分区 ${sec} 应 0 次重建并命中 3 次：${JSON.stringify(rHb.st)}`);
    }

    // 跨分钟心跳：仅刷新时间敏感的 top/kpi/res（展开态），任务索引/分组/依赖/cols/jobs 仍为 0 次
    const rMin = run(C, `(() => {
      pgResetPerfStats();
      setData({...D, generated: ${baseT} + 120, spans: [[${baseT - 7200}, ${baseT} + 120]]});
      render();
      return pgGetPerfStats();
    })()`);
    ok(rMin.jobIndexBuilds === 0 && rMin.groupsBuilds === 0 && rMin.groupDoneSorts === 0 && rMin.depEdgeBuilds === 0
        && (rMin.secBuilds.cols || 0) === 0 && (rMin.secBuilds.jobs || 0) === 0 && (rMin.secBuilds.tl || 0) === 0
        && (rMin.secBuilds.top || 0) === 1 && (rMin.secBuilds.kpi || 0) === 1 && (rMin.secBuilds.res || 0) === 1,
      `跨分钟心跳仅应刷新时间敏感分区，不得重算任务/分组/依赖：${JSON.stringify(rMin)}`);

    // 交互状态变更精准失效：筛选 / 折叠
    const rUi = run(C, `(() => {
      pgResetPerfStats();
      LS.set("gfilter", D.groups[0].id);
      render();
      const sFilt = pgGetPerfStats();
      pgResetPerfStats();
      SS.set("jobsOpen", false);
      render();
      const sFoldJobs = pgGetPerfStats();
      pgResetPerfStats();
      SS.set("resOpen", false);
      render();
      const sFoldRes = pgGetPerfStats();
      return {sFilt, sFoldJobs, sFoldRes, hasResCh: Object.keys(CH).some(id => id.startsWith("chres"))};
    })()`);
    ok(rUi.sFilt.secBuilds.cols === 1 && rUi.sFilt.secBuilds.jobs === 1 && (rUi.sFilt.secBuilds.kpi || 0) === 0,
      `切换分组筛选只应失效 cols 与 jobs：${JSON.stringify(rUi.sFilt)}`);
    ok(rUi.sFoldJobs.secBuilds.jobs === 1 && (rUi.sFoldJobs.secBuilds.cols || 0) === 0,
      `折叠任务明细只应失效 jobs：${JSON.stringify(rUi.sFoldJobs)}`);
    ok(rUi.sFoldRes.secBuilds.res === 1 && !rUi.hasResCh,
      `折叠资源卡只应失效 res 并释放资源图：${JSON.stringify(rUi.sFoldRes)}`);

    // content_rev 变化精准失效：索引/分组/依赖/分区按新版本重建；语言切换刷新全部可见分区
    const rRev = run(C, `(() => {
      SS.set("jobsOpen", true); render();
      pgResetPerfStats();
      EV = {events: {}, occ: {[D.hosts[0].id]: [{p: "other-p", n: "busy-x", t0: NOW - 60, t1: NOW + 600, st: "run"}]}, colors: {}, person_colors: {}};
      onEventsLoaded(true);
      const sEv = pgGetPerfStats();
      pgResetPerfStats();
      setData({...D, generated: NOW + 10, revisions: {...D.revisions, jobs: "j2"}, content_rev: "c2"});
      render();
      const sCrev = pgGetPerfStats();
      pgResetPerfStats();
      ME = {...ME, lang: "en", resolved_lang: "en"};
      onPageLangChange();
      const sLang = pgGetPerfStats();
      return {sEv, sCrev, sLang, occRefreshed: JDET_OCC_SIG.includes("busy-x")};
    })()`);
    ok(rRev.occRefreshed && rRev.sEv.depEdgeBuilds === 1,
      `新 EV 回填应失效时间线数据层与受影响的任务明细 occ 签名：${JSON.stringify(rRev)}`);
    ok(rRev.sCrev.jobIndexBuilds === 1 && rRev.sCrev.groupsBuilds === 1 && rRev.sCrev.depEdgeBuilds === 1
        && rRev.sCrev.secBuilds.cols === 1 && rRev.sCrev.secBuilds.jobs === 1 && rRev.sCrev.secBuilds.kpi === 1,
      `content_rev 变更应精准重建索引、依赖与对应分区：${JSON.stringify(rRev.sCrev)}`);
    ok(rRev.sLang.secBuilds.top === 1 && rRev.sLang.secBuilds.cols === 1 && rRev.sLang.secBuilds.jobs === 1 && rRev.sLang.secBuilds.tl === 1,
      `语言切换应失效全部可见分区：${JSON.stringify(rRev.sLang)}`);
  });
}

function checkGapThreshold1726(ctx) {
  const {t, ok, PJ, NOW, mkCtx, pgSrc, run} = ctx;
  t("timeline", "#1726 laneGaps 尾部未满 600s 空闲车道在心跳跨过 600s 后准确失效并弹出当前空档", () => {
    const baseT = Math.floor(NOW / 60) * 60;
    const lastEnd = baseT - 590;
    const host = {...PJ.hosts[0], id: "srv-g1726", label: "合成机 1726"};
    const lane = {id: "l1726", label: "边界车道", host: host.id, root: "/r", queue: "q", managed: true, alive: true, total: 2, done: 1, unfinished: 1};
    const jobs = [
      {id: "j_done", lane: lane.id, group: PJ.groups[0].id, status: "done", start_ts: lastEnd - 300, end_ts: lastEnd, dur_min: 5, est_min: 5},
      {id: "j_queued", lane: lane.id, group: PJ.groups[0].id, status: "queued", dur_min: 5, est_min: 5},
    ];
    const snap = {
      ...PJ,
      generated: baseT,
      content_rev: "c1726",
      revisions: {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"},
      hosts: [host],
      lanes: [lane],
      jobs,
      attempts: [],
      markers: [],
      spans: [[baseT - 3600, baseT]],
    };
    const C = mkCtx(pgSrc, snap, {filename: "page.js"});
    const r = run(C, `(() => {
      const l = D.lanes[0];
      const g0 = laneGaps(l, jobsOf(l.id), hostBands(l.host));
      const meta0 = PG_DATA_CACHE.gapsMetaByLane.get(l.id + "\\0" + l.host);
      // 推进至结束后 595s（未跨 600s）：命中缓存，不失效
      setData({...D, generated: ${lastEnd + 595}, spans: [[${baseT - 3600}, ${lastEnd + 595}]]});
      const dc1 = ensurePgDataCache();
      const cachedAt595 = dc1.gapsByLane.has(l.id + "\\0" + l.host);
      const g1 = laneGaps(l, jobsOf(l.id), hostBands(l.host), dc1);
      // 推进至结束后 620s（跨过 600s）：准确失效并弹出 1 个当前空档
      setData({...D, generated: ${lastEnd + 620}, spans: [[${baseT - 3600}, ${lastEnd + 620}]]});
      const dc2 = ensurePgDataCache();
      const cachedAt620Before = dc2.gapsByLane.has(l.id + "\\0" + l.host);
      const g2 = laneGaps(l, jobsOf(l.id), hostBands(l.host), dc2);
      const nowGaps = g2.filter(g => g.now);
      return {
        n0: g0.filter(g => g.now).length,
        nextGapAt: meta0?.nextGapAt ?? null,
        cachedAt595,
        n1: g1.filter(g => g.now).length,
        cachedAt620Before,
        n2: nowGaps.length,
        gapA: nowGaps[0]?.a ?? null,
        gapB: nowGaps[0]?.b ?? null,
      };
    })()`);
    ok(r.n0 === 0 && r.nextGapAt === lastEnd + 600, `590s 时不应弹出空档并须记录 nextGapAt：${JSON.stringify(r)}`);
    ok(r.cachedAt595 === true && r.n1 === 0, `595s 未跨阈值应保持缓存命中：${JSON.stringify(r)}`);
    ok(r.cachedAt620Before === false && r.n2 === 1 && r.gapA === lastEnd && r.gapB === lastEnd + 620,
      `620s 跨过阈值应准确失效缓存并弹出 1 个当前空档：${JSON.stringify(r)}`);
  });
}

module.exports = function register(ctx) {
  checkBand(ctx);
  checkSections(ctx);
  checkLegacyDone(ctx);
  checkScaleSigChecks(ctx);
  checkDenseGaps(ctx);
  checkDragFlush1664(ctx);
  checkGapEventIndexing1722(ctx);
  checkPreComputeInvalidation1722(ctx);
  checkGapThreshold1726(ctx);
};
module.exports.largeProject = largeProject;
