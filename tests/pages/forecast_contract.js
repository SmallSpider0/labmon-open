// 两帧复用同一页面和时间线缓存。只替换传输，数据来自看板的内存 HTTP 路由。
const assert = require("node:assert/strict");
const {freezeClock, mkCtx, run, leak} = require("./dom");
const {script, frames} = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
freezeClock(frames[0].view.generated * 1000);

function checkDom(ctx, frame) {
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
  run(ctx, `etagFetch = async url => {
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
