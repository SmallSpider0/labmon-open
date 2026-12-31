// 两帧复用同一页面和时间线缓存。只替换传输，数据来自看板的内存 HTTP 路由。
const assert = require("node:assert/strict");
const {freezeClock, mkCtx, run, leak} = require("./dom");
const {script, frames} = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
freezeClock(frames[0].view.generated * 1000);

function checkProjection(ctx, frame) {
  const {occ, occ_meta: meta} = frame.full;
  const {t0, t1} = run(ctx, "tlRange()");
  const owners = new Map();
  for (const {id} of frame.view.hosts) {
    const slots = meta[id]?.far_slots || [];
    const rows = ctx.farRows.filter(r => r.key === "far:" + id);
    const targets = slots.flatMap(slot => (occ[slot] || []).filter(x => x.st === "far"));
    if (!targets.length) continue;
    assert.equal(rows.length, 1, id + " 需要唯一物理机远景行");
    const join = meta[id].far_join ?? -Infinity;
    if (targets.some(x => Math.max(join, x.t0, t0) < Math.min(t1, x.t1))) {
      assert.ok(ctx.farSvg[id]?.includes('data-tl-far-src="backend"'), id + " 窗内缺少共享远景条");
    }
    for (const agg of ctx.farBlocks[id]) {
      assert.equal(agg.count, agg.sources.reduce((n, x) => n + (x.primary ? x.raw.count : 0), 0));
      for (const src of agg.sources) {
        if (!src.slot) continue;
        assert.ok(slots.includes(src.slot), "投影越过授权范围");
        if (!src.primary) continue;
        assert.ok(!owners.has(src.raw), "同一池桶重复显示数字");
        owners.set(src.raw, src.count);
      }
    }
  }
  const slots = new Set(frame.view.hosts.flatMap(h => meta[h.id]?.far_slots || []));
  for (const slot of slots) for (const x of occ[slot] || []) {
    if (x.st === "far") assert.equal(owners.get(x), x.count, slot + " 完成数缺失");
  }
  assert.ok(!ctx.farRows.some(r => /pool-wait|^far:pool:/.test(r.key)));
}

function checkDom(ctx, frame) {
  checkProjection(ctx, frame);
  const doc = ctx.document;
  const svg = doc.getElementById("tlbox").innerHTML;
  const now = Number(svg.split("</defs>").pop().match(/<line x1="([^"]+)"[^>]*stroke="var\(--bad\)"/)?.[1]);
  assert.ok(Number.isFinite(now), "时间线缺少当前时刻红线");
  const future = rect => Number(rect.match(/\bx="([^"]+)"/)?.[1]) >= now
    && Number(rect.match(/\bwidth="([^"]+)"/)?.[1]) > 0;
  assert.ok(!svg.includes("pool-wait") && !svg.includes("池待领"), "总览时间线不应再渲染池待领单独行");
  const hostHasFar = Object.entries(frame.full.occ).some(([hid, rows]) => !hid.startsWith("pool:") && (rows || []).some(r => r.st === "far"));
  const far = [...svg.matchAll(/<g [^>]*data-tl-far-src="backend"[^>]*>\s*(<rect\b[^>]*>)/g)];
  if (hostHasFar) assert.ok(far.some(m => future(m[1])), "红线右侧没有物理机后端远景条");
  const poolFar = Object.entries(frame.full.occ).filter(([hid]) => hid.startsWith("pool:")).flatMap(([, rows]) => rows || []).filter(r => r.st === "far");
  if (poolFar.length) {
    assert.ok(run(ctx, "Object.keys(occSource()).some(k => k.startsWith('pool:') && occOf(k).some(x => x.st === 'far'))"), "后端池远景数据应保留在 occSource 中");
  }
  const own = Object.values(frame.full.occ).flat().filter(x => x.st === "plan" && x.p);
  assert.ok(own.length);
  // 窄条可能合并在同一个矩形中，悬浮提示仍须列全可见任务。
  const bars = (svg.match(/<rect\b[^>]*>/g) || []).filter(future);
  for (const row of own) {
    assert.ok(bars.some(bar => bar.includes(row.n)), "没有精确任务条 " + row.n);
  }
  for (const el of [doc.body, doc.documentElement, ...doc.trackedElements()]) {
    const html = [el.innerHTML, el.textContent, el.title, ...Object.values(el.attrs)].join("\n");
    assert.equal(leak(html), null, el.id);
    if (frame.me.name === "alice") assert.ok(!/private-red|private-blue/.test(html), el.id);
  }
}

async function render() {
  const ctx = mkCtx(script, frames[0].view, {me: frames[0].me, filename: "overview.js"});
  run(ctx, `const showRows = tlShow, drawFar = hostFarRow;
  tlShow = (box, rows, opts) => {
    globalThis.farRows = rows;
    globalThis.farSvg = {};
    globalThis.farBlocks = {};
    return showRows(box, rows, opts);
  };
  hostFarRow = (h, view, ...args) => {
    farBlocks[h.id] = view.aggs;
    return farSvg[h.id] = drawFar(h, view, ...args);
  };
  etagFetch = async url => {
    if (url.startsWith("api/overview/occ.json")) return {body: frame.full};
    if (url.startsWith("overview.json")) return {body: frame.view};
    throw Error("未知接口 " + url);
  }`);
  for (const frame of frames) {
    ctx.frame = frame;
    if (frame !== frames[0]) await run(ctx, "poll()");
    assert.equal(run(ctx, "D.occ_meta.plan_version"), frame.view.occ_meta.plan_version);
    run(ctx, "render(true)");
    assert.ok(await run(ctx, "loadOverviewOcc(7, {force: true})"));
    assert.equal(run(ctx, "TIMELINE_STORE.error.full"), null);
    run(ctx, 'TL.v = {a: -300, b: 4500}; drawTimeline()');
    checkDom(ctx, frame);
  }
}

render().then(() => console.log("完成"));
