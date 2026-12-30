// 部署后的页面冒烟检查（tools/deploy.py 调，Issue #75）：把一个“看板服务布局”的目录里的两种页面装进 dom.js 的桩，按路由渲染，
// 抛异常或文字里漏 NaN/undefined/Infinity 的记为不过。结果以 JSON 打到标准输出：[{w: 哪一页哪个路由, ok, d: 没过时的说明}]。
//   node smoke.js <目录>
// 目录布局照看板服务（tests/pages/preview.py 的 build 渲染出的也一样）：
//   index.html（在线轻壳或离线单文件）、me.json（在线轻壳必需）、overview.json、records.json（可缺）；p/<项目>/index.html、snapshot.json、events.json
// 断言只有这两条（不报错、不漏），页面细节的回归在 check.js。
"use strict";
const fs = require("fs"), path = require("path");
const {mkCtx, mkBootCtx, run, freezeClock, leak} = require("./dom.js");

const W = process.argv[2];
const rd = f => fs.readFileSync(path.join(W, f), "utf8");
const J = (f, d) => fs.existsSync(path.join(W, f)) ? JSON.parse(rd(f)) : d;
const R = [];
function t(w, fn) {
  try {
    const l = leak(fn());
    R.push(l ? {w, ok: false, d: "文字里有 " + JSON.stringify(l)} : {w, ok: true});
  } catch (e) { R.push({w, ok: false, d: String(e && e.stack || e).split("\n").slice(0, 3).join(" | ").slice(0, 400)}); }
}
async function ta(w, fn) {
  try {
    const l = leak(await fn());
    R.push(l ? {w, ok: false, d: "文字里有 " + JSON.stringify(l)} : {w, ok: true});
  } catch (e) { R.push({w, ok: false, d: String(e && e.stack || e).split("\n").slice(0, 3).join(" | ").slice(0, 400)}); }
}
function parsePage(f) {
  const html = rd(f), dir = path.dirname(path.resolve(W, f)), root = path.resolve(W);
  const syncParts = [], deferEntries = [];
  const readAsset = rel => {
    const p = path.resolve(dir, rel);
    if (p !== root && !p.startsWith(root + path.sep)) throw new Error(`${f} 的外链脚本越界：${rel}`);
    if (!fs.existsSync(p)) throw new Error(`${f} 缺少外链脚本：${rel}`);
    return fs.readFileSync(p, "utf8");
  };
  for (const m of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/g)) {
    const attrs = m[1] || "";
    if (/\btype="application\/json"/.test(attrs)) continue;
    const sm = /\bsrc="([^"]+)"/.exec(attrs);
    if (sm) {
      const code = readAsset(sm[1]);
      if (/\bdefer\b/.test(attrs)) deferEntries.push({src: sm[1], code});
      else syncParts.push(code);
    } else {
      syncParts.push(m[2]);
    }
  }
  const hasBoot = syncParts.some(p => /window\.__LABMON_BOOT_SCRIPTS__\s*=/.test(p));
  return {syncParts, deferEntries, readAsset, hasBoot};
}
function legacyScript(f) {
  const {syncParts, deferEntries, readAsset} = parsePage(f);
  const seen = new Set(deferEntries.map(x => x.src));
  const lazyParts = [];
  let hasLazyManifest = false;
  for (const part of syncParts) {
    const lm = /window\.__LABMON_LAZY_MODULES__\s*=\s*(\{[^;]*\});/.exec(part);
    if (!lm) continue;
    hasLazyManifest = true;
    for (const rel of Object.values(JSON.parse(lm[1]))) {
      if (!seen.has(rel)) { seen.add(rel); lazyParts.push(readAsset(rel)); }
    }
  }
  const clearLazy = hasLazyManifest ? ["delete window.__LABMON_LAZY_MODULES__;"] : [];
  const appIdx = deferEntries.findIndex(x => /\bov-app\./.test(x.src || ""));
  const deferParts = deferEntries.map(x => x.code);
  const ordered = appIdx >= 0
    ? [...deferParts.slice(0, appIdx), ...lazyParts, ...clearLazy, ...deferParts.slice(appIdx)]
    : [...deferParts, ...lazyParts, ...clearLazy];
  const parts = [...syncParts, ...ordered];
  if (!parts.length) throw new Error(`${f} 有 0 个 <script>，至少应有 1 个`);
  return parts.join("\n");
}
function mkSmokeFetch(me, overview, rec) {
  const resp = (status, body) => ({ok: status >= 200 && status < 300, status, json: async () => structuredClone(body)});
  return async rawUrl => {
    const u = String(rawUrl || "").split("?")[0];
    if (u === "api/me" || u === "/api/me") return me ? resp(200, me) : resp(404, {error: "missing me.json"});
    if (u === "overview.json" || u === "/overview.json") return resp(200, overview);
    if (u === "records.json" || u === "/records.json") return resp(200, rec);
    return resp(404, {error: "not found"});
  };
}
function mkProjectSmokeFetch(me, snap, ev) {
  const resp = (status, body) => ({ok: status >= 200 && status < 300, status, json: async () => structuredClone(body)});
  return async rawUrl => {
    const u = String(rawUrl || "").split("?")[0];
    if (u === "../../api/me" || u === "/api/me") return me ? resp(200, me) : resp(404, {error: "missing me.json"});
    if (u === "snapshot.json") return snap ? resp(200, snap) : resp(404, {error: "missing snapshot.json"});
    if (u === "events.json") return ev ? resp(200, ev) : resp(404, {error: "missing events.json"});
    return resp(404, {error: "not found"});
  };
}
function loadLazyInto(O, readAsset) {
  const map = O.__LABMON_LAZY_MODULES__;
  if (!map || typeof map !== "object") return;
  for (const rel of Object.values(map)) run(O, readAsset(rel));
  delete O.__LABMON_LAZY_MODULES__;
}

async function main() {
  const D = J("overview.json", null);
  if (!D) { process.stdout.write(JSON.stringify([{w: "overview.json", ok: false, d: "没有 overview.json"}])); process.exit(0); }
  freezeClock((D.generated || 0) * 1000);       // “现在”取快照的生成时刻，与 check.js 一样

  /* 工作台：各路由整页渲染（顶栏 + 正文 + 抽屉） */
  let O = null;
  await ta("工作台装载", async () => {
    const rec = J("records.json", {rows: [], more: false, cats: {}});
    const parsed = parsePage("index.html");
    if (parsed.hasBoot) {
      const me = J("me.json", null);
      if (!me) throw new Error("缺少 me.json");
      const booted = await mkBootCtx(parsed.syncParts, parsed.deferEntries, parsed.readAsset, {
        hash: "#/", fetch: mkSmokeFetch(me, D, rec),
      });
      if (booted.result.status !== "ok" || !booted.ctx.__LABMON_BOOT_READY__) {
        throw new Error(`工作台 JSON 启动失败：${booted.result.status}${booted.result.reason ? " (" + booted.result.reason + ")" : ""}`);
      }
      O = booted.ctx;
      loadLazyInto(O, parsed.readAsset);
    } else {
      O = mkCtx(legacyScript("index.html"), D, {hash: "#/", filename: "overview.js", me: null});
    }
    O.RR = rec;
    run(O, "recs = q => ({rows: RR.rows || [], gen: D.generated, more: !!RR.more});");
    return "";
  });
  if (O) {
    const F = D.fleet || {}, enc = encodeURIComponent;
    const routes = ["#/", "#/hosts", "#/hosts/custom", "#/hosts/colab", ...(D.hosts || []).map(h => "#/host/" + enc(h.id)), "#/log", "#/help"];
    if (D.colab_pools?.length) routes.push("#/colab");
    if (D.disk?.df) routes.push("#/disk");
    if (D.fleet) {
      routes.push("#/hosts/scm", "#/people", "#/hosts/scm/auto");
      for (const s of [...(F.servers || []), ...(F.mine || [])]) routes.push("#/hosts/scm/srv/" + enc(s.id));
    }
    for (const r of routes) t("工作台 " + r, () => {
      O.location.hash = r;
      run(O, "render(true)");
      const miss = run(O, "overviewMissingModules(overviewModulesForRoute(route())).length");
      if (miss) throw new Error(`${r} 仍有 ${miss} 个懒加载模块未就位`);
      const g = id => O.document.getElementById(id).innerHTML;
      const top = g("top"), view = g("view"), tabs = r === "#/log" ? g("v2-log-tabs") : r === "#/disk" ? g("v2-disk-tabs") : "", drw = run(O, 'DKEY ? document.getElementById("drwp").innerHTML : ""');
      if (r !== "#/") {
        if (/<div class="card empty">加载中[….]*(?:\s*<button[^>]*data-ov-retry=|<\/div>)/.test(view) || top.includes('<span class="sm mut">加载中…</span>')) {
          throw new Error(`${r} 仍渲染懒加载占位符`);
        }
        if (/<div class="card empty">加载中[….]*(?:\s*<button[^>]*data-ov-retry=|<\/div>)/.test(drw)) {
          throw new Error(`${r} 抽屉仍渲染懒加载占位符`);
        }
      }
      return [top, tabs, view, drw].join("\n");
    });
  }

  /* 项目页：各项目整页渲染 */
  const pd = path.join(W, "p");
  for (const id of fs.existsSync(pd) ? fs.readdirSync(pd).sort() : []) {
    const f = p => path.join("p", id, p);
    await ta("项目页 " + id, async () => {
      const parsed = parsePage(f("index.html"));
      const snap = J(f("snapshot.json"));
      const ev = J(f("events.json"), null);
      let P;
      if (parsed.hasBoot) {
        const me = J("me.json", null);
        if (!me) throw new Error("缺少 me.json");
        const booted = await mkBootCtx(parsed.syncParts, parsed.deferEntries, parsed.readAsset, {
          mode: "project", path: `/p/${encodeURIComponent(id)}/`, fetch: mkProjectSmokeFetch(me, snap, ev),
        });
        if (booted.result.status !== "ok" || !booted.ctx.__LABMON_BOOT_READY__) {
          throw new Error(`项目页 JSON 启动失败：${booted.result.status}${booted.result.reason ? " (" + booted.result.reason + ")" : ""}`);
        }
        P = booted.ctx;
      } else {
        P = mkCtx(legacyScript(f("index.html")), snap, {filename: "page.js"});
      }
      P.EVD = ev;
      run(P, "EV = EVD; render()");
      return P.document.getElementById("app").innerHTML;
    });
  }

  process.stdout.write(JSON.stringify(R));
}

main().catch(e => {
  process.stdout.write(JSON.stringify([{w: "smoke", ok: false, d: String(e && e.stack || e).slice(0, 400)}]));
});
