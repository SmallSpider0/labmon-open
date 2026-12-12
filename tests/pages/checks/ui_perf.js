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
  app.insertBefore = (node, ref) => {
    app.children.splice(ref ? app.children.indexOf(ref) : app.children.length, 0, node);
    node.parentElement = app;
    Object.defineProperty(node, "nextSibling", {get: () => app.children[app.children.indexOf(node) + 1]});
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

module.exports = function register(ctx) {
  checkBand(ctx);
  checkSections(ctx);
};
module.exports.largeProject = largeProject;
