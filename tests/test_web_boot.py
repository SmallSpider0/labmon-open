"""总览共享壳 JSON 并发启动器（web_boot.js）与最小 TS Client 的端到端隔离回归。"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from labmon import collect as C
from tests import fixtures
from tests.pages import snapshots as S
from tests.sizes import LargeTest, SmallTest, scale_timeout

ROOT = Path(__file__).resolve().parent.parent

_BOOT_PROBE = r"""
"use strict";
const fs = require("fs");
const vm = require("vm");
const {mkBaseCtx, run} = require(process.argv[1]);
const req = JSON.parse(fs.readFileSync(0, "utf8"));

function mkResp(status, body, ok = status >= 200 && status < 300) {
  return {status, ok, json: async () => { if (body === "__BAD_JSON__") throw new SyntaxError("bad"); return structuredClone(body); }};
}

function loadBoot(opts = {}) {
  const ctx = mkBaseCtx({
    hash: opts.hash || "#/",
    path: opts.path || "/",
    fetch: opts.fetch,
    i18n: req.i18n,
  });
  ctx.__LABMON_MANUAL_BOOT__ = true;
  ctx.__LABMON_BOOT_MODE__ = opts.mode || "overview";
  ctx.__LABMON_BOOT_LANG__ = opts.lang || "zh-CN";
  ctx.__LABMON_I18N_ASSETS__ = opts.i18nAssets || (opts.mode === "project" ? {
    "zh-CN": "../../assets/i18n-page-zh-CN.000000000000.js",
    en: "../../assets/i18n-page-en.000000000000.js",
  } : {
    "zh-CN": "assets/i18n-overview-zh-CN.000000000000.js",
    en: "assets/i18n-overview-en.000000000000.js",
  });
  ctx.__LABMON_BOOT_SCRIPTS__ = opts.scripts || (opts.mode === "project"
    ? ["../../assets/common.js", "../../assets/pg-core.js", "../../assets/pg-app.js"]
    : ["assets/common.js", "assets/ov-core.js", "assets/ov-home.js", "assets/ov-app.js"]);
  new vm.Script(req.bootSrc, {filename: "web_boot.js"}).runInContext(ctx);
  return ctx;
}

async function main() {
  if (req.mode === "login_401") {
    const calls = [];
    const redirects = [];
    const loaded = [];
    const ctx = loadBoot({
      hash: "#/log?view=report",
      path: "/sub/",
      fetch: async u => { calls.push(u); return mkResp(401, {error: "unauth"}); },
    });
    const res = await ctx.loadOverviewBootstrap({
      onLogin: () => { redirects.push(1); ctx.labmonToLogin(); },
      loadScript: async s => { loaded.push(s); },
    });
    console.log(JSON.stringify({res, calls, redirects: redirects.length, loaded, href: ctx.location.href, hasMe: "ME" in ctx, hasD: "D" in ctx}));
    return;
  }
  if (req.mode === "waiting_503") {
    let n = 0, timerDelay = 0;
    const timers = [];
    const loaded = [];
    const ctx = loadBoot({
      fetch: async u => {
        n++;
        if (n <= 2) return u === "api/me" ? mkResp(200, req.adminMe) : mkResp(503, {error: "init"});
        return u === "api/me" ? mkResp(200, req.adminMe) : mkResp(200, req.adminSnap);
      },
    });
    const r1 = await ctx.loadOverviewBootstrap({
      retryDelayMs: 5000,
      setTimeout: (fn, ms) => { timerDelay = ms; timers.push(fn); return timers.length; },
      clearTimeout: () => {},
      loadScript: async s => { loaded.push(s); },
    });
    const waitingHtml = ctx.document.getElementById("view").innerHTML;
    const beforeLoaded = [...loaded];
    const r2 = await ctx.loadOverviewBootstrap({retry: true, loadScript: async s => { loaded.push(s); }});
    console.log(JSON.stringify({r1, r2, timerDelay, waitingHtml, beforeLoaded, loaded, ready: !!ctx.__LABMON_BOOT_READY__, me: ctx.ME?.name}));
    return;
  }
  if (req.mode === "mismatch") {
    const out = {};
    for (const persistent of [false, true]) {
      let pair = 0;
      const loaded = [];
      const ctx = loadBoot({
        fetch: async u => {
          const cur = u === "api/me" ? ++pair : pair;
          if (cur === 1 || persistent) {
            return u === "api/me" ? mkResp(200, req.adminMe) : mkResp(200, req.userSnap);
          }
          return u === "api/me" ? mkResp(200, req.adminMe) : mkResp(200, req.adminSnap);
        },
      });
      const res = await ctx.loadOverviewBootstrap({loadScript: async s => { loaded.push(s); }});
      out[persistent ? "persistent" : "recovered"] = {res, pair, loaded, hasMe: "ME" in ctx, hasD: "D" in ctx, view: ctx.document.getElementById("view").innerHTML};
    }
    console.log(JSON.stringify(out));
    return;
  }
  if (req.mode === "lang_and_order") {
    const loaded = [];
    const ctx = loadBoot({
      lang: "zh-CN",
      fetch: async u => u === "api/me" ? mkResp(200, {...req.adminMe, resolved_lang: "en"}) : mkResp(200, req.adminSnap),
    });
    const res = await ctx.loadOverviewBootstrap({
      loadScript: async s => {
        if (s.endsWith("common.js") && (!ctx.ME || !ctx.D)) throw new Error("ME/D missing before common.js");
        loaded.push(s);
      },
    });
    console.log(JSON.stringify({res, loaded, ready: !!ctx.__LABMON_BOOT_READY__}));
    return;
  }
  if (req.mode === "offline_zero_fetch") {
    let fetched = 0;
    const ctx = mkBaseCtx({protocol: "file:", hash: "#/log", fetch: async () => { fetched++; throw new Error("offline fetch"); }});
    const dm = req.offlineHtml.match(/<script id="labmon-offline-data" type="application\/json">([\s\S]*?)<\/script>/);
    const sm = req.offlineHtml.match(/<script>([\s\S]*?)<\/script>/);
    ctx.document.getElementById("labmon-offline-data").textContent = dm[1];
    new vm.Script(sm[1], {filename: "offline.js"}).runInContext(ctx);
    run(ctx, "render(true)");
    console.log(JSON.stringify({fetched, me: run(ctx, "ME"), hasD: run(ctx, "!!D"), view: ctx.document.getElementById("view").innerHTML}));
    return;
  }
  if (req.mode === "log_cats_nonblocking") {
    const ctx = mkBaseCtx({protocol: "http:", hash: "#/log"});
    new vm.Script(req.runtimeJs, {filename: "v2-runtime.js"}).runInContext(ctx);
    new vm.Script(req.islandJs, {filename: "v2-log.js"}).runInContext(ctx);
    let listCalls = 0, catsCalls = 0;
    let rejectCats;
    const fetchFn = async url => {
      const s = String(url);
      if (s.includes("cats_only=1")) {
        catsCalls++;
        return new Promise((_, rej) => { rejectCats = () => rej(new TypeError("cats failed")); });
      }
      listCalls++;
      return mkResp(200, {view: "key", rows: [{t: req.adminSnap.generated, kind: "done", msg: "CATS_INDEP_ROW"}], more: false, cats: null, views: null});
    };
    const el = ctx.document.getElementById("v2-mount");
    const h = ctx.__LABMON_V2__.mountLog(el, {
      t: k => k,
      lang: () => "zh-CN",
      nav: () => {},
      apiClient: {
        getRecords: async (params) => {
          const qs = new URLSearchParams(Object.entries(params || {}).filter(([, v]) => v !== undefined && v !== "").map(([k, v]) => [k, String(v)])).toString();
          try {
            const r = await fetchFn("records.json" + (qs ? "?" + qs : ""));
            return {ok: true, status: 200, data: await r.json()};
          } catch (e) {
            return {ok: false, status: 0, error: String(e && e.message || e), network: true};
          }
        },
        postReportTriage: async () => ({ok: false, status: 500, error: "unused"}),
      },
    }, {
      lang: "zh-CN",
      filter: {},
      context: {
        live: true, isAdmin: true, canFullScope: true, generated: req.adminSnap.generated, currentHash: "#/log", reportsSummary: null,
        hosts: [], hostIds: [], serverIds: [], hostLabels: {}, hostHolders: {}, eventCats: [], projects: [], visibleProjectIds: [],
        projectColors: {}, accounts: [], people: [], opNames: {},
      },
    });
    for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
    const viewAfterList = el.innerHTML;
    rejectCats();
    for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
    const viewAfterFail = el.innerHTML;
    h.unmount();
    console.log(JSON.stringify({listCalls, catsCalls, hasBefore: viewAfterList.includes("CATS_INDEP_ROW"), hasAfter: viewAfterFail.includes("CATS_INDEP_ROW")}));
    return;
  }
  if (req.mode === "project_ok") {
    const calls = [], loaded = [];
    const ctx = loadBoot({
      mode: "project",
      path: "/prefix/p/proj-a/",
      lang: req.lang || "zh-CN",
      fetch: async u => {
        calls.push(u);
        return u === "../../api/me" ? mkResp(200, req.me || req.adminMe) : mkResp(200, req.projSnap);
      },
    });
    const res = await ctx.loadProjectBootstrap({
      loadScript: async s => {
        if (s.endsWith("common.js") && (!ctx.ME || !ctx.D)) throw new Error("ME/D missing before common.js");
        loaded.push(s);
      },
    });
    console.log(JSON.stringify({res, calls, loaded, title: ctx.document.title, ready: !!ctx.__LABMON_BOOT_READY__, me: ctx.ME?.name, ro: !!ctx.D?.readonly}));
    return;
  }
  if (req.mode === "project_status") {
    const out = {};
    for (const st of [401, 403, 404, 503]) {
      const calls = [], loaded = [], redirects = [];
      const ctx = loadBoot({
        mode: "project",
        path: "/prefix/p/proj-a/",
        hash: "#sec",
        fetch: async u => {
          calls.push(u);
          return u === "../../api/me" ? mkResp(200, req.userMe) : mkResp(st, {error: "err_" + st});
        },
      });
      const res = await ctx.loadProjectBootstrap({
        retryDelayMs: 5000,
        setTimeout: () => 1,
        clearTimeout: () => {},
        onLogin: () => { redirects.push(1); ctx.labmonToLogin(); },
        loadScript: async s => { loaded.push(s); },
      });
      out[String(st)] = {res, calls, loaded, redirects: redirects.length, href: ctx.location.href, html: ctx.document.getElementById("app").innerHTML};
    }
    console.log(JSON.stringify(out));
    return;
  }
  if (req.mode === "project_abort") {
    const releases = [];
    const loaded = [];
    const ctx = loadBoot({
      mode: "project",
      path: "/p/proj-a/",
      fetch: u => new Promise(resolve => {
        releases.push(() => resolve(mkResp(200, u === "../../api/me" ? req.userMe : req.projSnap)));
      }),
    });
    const p = ctx.loadProjectBootstrap({loadScript: async s => { loaded.push(s); }});
    ctx.__LABMON_BOOT_ABORT__();
    releases.forEach(fn => fn());
    const res = await p;
    console.log(JSON.stringify({res, loaded, hasMe: "ME" in ctx, hasD: "D" in ctx, ready: !!ctx.__LABMON_BOOT_READY__}));
    return;
  }
  if (req.mode === "project_offline_zero_fetch") {
    let fetched = 0;
    const ctx = mkBaseCtx({protocol: "file:", path: "/x/index.html", hash: "", fetch: async () => { fetched++; throw new Error("offline fetch"); }});
    const dm = req.offlineHtml.match(/<script id="labmon-offline-data" type="application\/json">([\s\S]*?)<\/script>/);
    const sm = req.offlineHtml.match(/<script>([\s\S]*?)<\/script>/);
    ctx.document.getElementById("labmon-offline-data").textContent = dm[1];
    new vm.Script(sm[1], {filename: "project-offline.js"}).runInContext(ctx);
    console.log(JSON.stringify({fetched, me: run(ctx, "ME"), id: run(ctx, "D && D.id"), hasBoot: Array.isArray(ctx.__LABMON_BOOT_SCRIPTS__), hasApp: ctx.document.getElementById("app").innerHTML.length > 0}));
    return;
  }
  if (req.mode === "net_retry") {
    const out = {};
    // 1) 网络异常退避后成功恢复
    let netCalls = 0;
    const netDelays = [], netLoaded = [];
    const ctxNet = loadBoot({
      fetch: async u => {
        netCalls++;
        if (netCalls <= 4) throw new TypeError("net down");
        return u === "api/me" ? mkResp(200, req.adminMe) : mkResp(200, req.adminSnap);
      },
    });
    const timers1 = [];
    const r1 = await ctxNet.loadOverviewBootstrap({
      netRetryDelays: [10, 20, 40],
      setTimeout: (fn, ms) => { netDelays.push(ms); timers1.push(fn); return timers1.length; },
      clearTimeout: () => {},
      loadScript: async s => { netLoaded.push(s); },
    });
    const retryHtml = ctxNet.document.getElementById("view").innerHTML;
    timers1.shift()();
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    const r2 = await ctxNet.__LABMON_BOOT_PROMISE__;
    timers1.shift()();
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    const r3 = await ctxNet.__LABMON_BOOT_PROMISE__;
    out.netRecovered = {r1, r2, r3, netDelays, retryHtml, ready: !!ctxNet.__LABMON_BOOT_READY__, loaded: netLoaded.length};

    // 2) 502/504 退避耗尽回退错误页，403/404/500 不自动重试
    const gwDelays = [];
    const ctxGw = loadBoot({fetch: async () => mkResp(502, {error: "bad gw"})});
    const gwTimers = [];
    const gw1 = await ctxGw.loadOverviewBootstrap({
      netRetryDelays: [5, 10],
      setTimeout: (fn, ms) => { gwDelays.push(ms); gwTimers.push(fn); return gwTimers.length; },
      clearTimeout: () => {},
      loadScript: async () => {},
    });
    gwTimers.shift()();
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    const gw2 = await ctxGw.__LABMON_BOOT_PROMISE__;
    gwTimers.shift()();
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    const gw3 = await ctxGw.__LABMON_BOOT_PROMISE__;
    out.gwExhausted = {gw1, gw2, gw3, gwDelays, html: ctxGw.document.getElementById("view").innerHTML};

    const nonRetry = {};
    for (const st of [403, 404, 500]) {
      let scheduled = 0;
      const c = loadBoot({mode: "project", path: "/p/proj-a/", fetch: async u => u === "../../api/me" ? mkResp(200, req.userMe) : mkResp(st, {error: "e"})});
      const r = await c.loadProjectBootstrap({netRetryDelays: [5, 10], setTimeout: () => { scheduled++; return 1; }, clearTimeout: () => {}, loadScript: async () => {}});
      nonRetry[String(st)] = {r, scheduled};
    }
    out.nonRetry = nonRetry;

    // 3) 页面离开取消待发重试
    let cleared = 0, fired = 0;
    const ctxAb = loadBoot({fetch: async () => { throw new TypeError("net down"); }});
    const abR = await ctxAb.loadOverviewBootstrap({
      netRetryDelays: [50],
      setTimeout: fn => { ctxAb.__abFn = fn; return 77; },
      clearTimeout: id => { if (id === 77) cleared++; },
      loadScript: async () => {},
    });
    ctxAb.__LABMON_BOOT_ABORT__();
    if (ctxAb.__abFn) { ctxAb.__abFn(); fired++; }
    out.aborted = {abR, cleared, fired};
    console.log(JSON.stringify(out));
    return;
  }
  throw new Error("unknown mode: " + req.mode);
}
main().catch(e => { console.error(e.stack || e); process.exit(1); });
"""


class WebBootTest(LargeTest):
    REQUIRES = frozenset({"node"})

    def setUp(self):
        fixtures.isolated(self, primary=True)

    def _run_probe(self, mode: str, extra: dict | None = None) -> dict:
        payload = {
            "mode": mode,
            "bootSrc": (ROOT / "labmon" / "web_boot.js").read_text(encoding="utf-8"),
            "i18n": {"zh-CN": {"common": json.loads((ROOT / "labmon" / "locales" / "zh-CN" / "common.json").read_text(encoding="utf-8"))},
                     "en": {"common": json.loads((ROOT / "labmon" / "locales" / "en" / "common.json").read_text(encoding="utf-8"))}},
            "adminMe": {"name": "boss", "role": "admin", "admin": True, "resolved_lang": "zh-CN"},
            "userMe": {"name": "alice", "role": "user", "admin": False, "resolved_lang": "zh-CN"},
            "adminSnap": {"generated": 1795140000, "hosts": [], "projects": [], "reports_summary": {"pending": 0, "total": 0}},
            "userSnap": {"generated": 1795140000, "hosts": [], "projects": [], "reports_summary": {"pending": 0, "total": 0}, "access": {"own": [], "hosts": [], "pools": []}},
            "projSnap": {"id": "proj-a", "title": "Alpha", "owner": "alice", "can_manage": True, "readonly": False, "lite": True, "generated": 1795140000, "hosts": [], "lanes": [], "jobs": []},
        }
        if extra:
            payload.update(extra)
        proc = subprocess.run(
            ["node", "-e", _BOOT_PROBE, str(ROOT / "tests" / "pages" / "dom.js")],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", timeout=scale_timeout(30),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        return json.loads(proc.stdout)

    def test_first_load_401_redirects_once_preserving_hash(self):
        got = self._run_probe("login_401")
        self.assertEqual(got["res"], {"status": "login"})
        self.assertEqual(got["calls"], ["api/me", "overview.json"])
        self.assertEqual(got["redirects"], 1)
        self.assertEqual(got["loaded"], [])
        self.assertFalse(got["hasMe"] or got["hasD"])
        self.assertEqual(got["href"], "http://127.0.0.1:8765/sub/login?next=#/log?view=report")

    def test_cold_start_503_shows_waiting_and_recovers(self):
        got = self._run_probe("waiting_503")
        self.assertEqual(got["r1"], {"status": "waiting", "httpStatus": 503})
        self.assertEqual(got["timerDelay"], 5000)
        self.assertIn("第一次采集还没完成", got["waitingHtml"])
        self.assertEqual(got["beforeLoaded"], [])
        self.assertEqual(got["r2"]["status"], "ok")
        self.assertTrue(got["ready"])
        self.assertEqual(got["me"], "boss")
        self.assertEqual(len(got["loaded"]), 4)

    def test_transient_network_and_gateway_errors_retry_with_backoff(self):
        got = self._run_probe("net_retry")
        net = got["netRecovered"]
        self.assertEqual(net["r1"], {"status": "retrying", "reason": "network", "httpStatus": 0, "attempt": 1, "nextRetryMs": 10})
        self.assertEqual(net["r2"]["attempt"], 2)
        self.assertEqual(net["r3"]["status"], "ok")
        self.assertEqual(net["netDelays"], [10, 20])
        self.assertIn("自动重试（1/3）", net["retryHtml"])
        self.assertTrue(net["ready"])
        self.assertEqual(net["loaded"], 4)
        gw = got["gwExhausted"]
        self.assertEqual(gw["gwDelays"], [5, 10])
        self.assertEqual(gw["gw3"], {"status": "error", "reason": "http", "httpStatus": 502})
        self.assertIn("HTTP 502", gw["html"])
        for st in ("403", "404", "500"):
            self.assertEqual(got["nonRetry"][st]["scheduled"], 0, st)
        self.assertEqual(got["aborted"]["abR"]["status"], "retrying")
        self.assertEqual(got["aborted"]["cleared"], 1)

    def test_identity_mismatch_retries_once_then_blocks(self):
        got = self._run_probe("mismatch")
        rec = got["recovered"]
        self.assertEqual(rec["res"]["status"], "ok")
        self.assertEqual(rec["pair"], 2)
        self.assertEqual(len(rec["loaded"]), 4)
        bad = got["persistent"]
        self.assertEqual(bad["res"], {"status": "error", "reason": "identity_mismatch"})
        self.assertEqual(bad["pair"], 2)
        self.assertEqual(bad["loaded"], [])
        self.assertFalse(bad["hasMe"] or bad["hasD"])
        self.assertIn("不一致", bad["view"])

    def test_language_sync_and_ordered_script_execution(self):
        got = self._run_probe("lang_and_order")
        self.assertEqual(got["res"]["status"], "ok")
        self.assertTrue(got["ready"])
        self.assertEqual(got["loaded"], [
            "assets/i18n-overview-en.000000000000.js",
            "assets/common.js", "assets/ov-core.js", "assets/ov-home.js", "assets/ov-app.js",
        ])

    def test_offline_single_file_zero_fetch_and_records_hint(self):
        offline = C.render_offline("overview.html", S.overview())
        got = self._run_probe("offline_zero_fetch", {"offlineHtml": offline})
        self.assertEqual(got["fetched"], 0)
        self.assertIsNone(got["me"])
        self.assertTrue(got["hasD"])
        self.assertIn("labmon serve", got["view"])

    def test_log_cats_slow_or_failed_does_not_block_rows(self):
        runtime_js = (ROOT / "labmon" / "web_dist" / "v2-runtime.js").read_text(encoding="utf-8")
        island_js = (ROOT / "labmon" / "web_dist" / "v2-log.js").read_text(encoding="utf-8")
        got = self._run_probe("log_cats_nonblocking", {"runtimeJs": runtime_js, "islandJs": island_js})
        self.assertEqual((got["listCalls"], got["catsCalls"]), (1, 1))
        self.assertTrue(got["hasBefore"])
        self.assertTrue(got["hasAfter"])

    def test_project_boot_proxy_title_and_lang_sync(self):
        got = self._run_probe("project_ok", {"me": {"name": "boss", "role": "admin", "admin": True, "resolved_lang": "en"}})
        self.assertEqual(got["res"]["status"], "ok")
        self.assertEqual(got["calls"], ["../../api/me", "snapshot.json?lite=1"])
        self.assertEqual(got["title"], "Alpha · labmon")
        self.assertTrue(got["ready"])
        self.assertEqual(got["me"], "boss")
        self.assertEqual(got["loaded"], [
            "../../assets/i18n-page-en.000000000000.js",
            "../../assets/common.js", "../../assets/pg-core.js", "../../assets/pg-app.js",
        ])

    def test_project_boot_auth_and_error_statuses(self):
        got = self._run_probe("project_status")
        self.assertEqual(got["401"]["res"], {"status": "login"})
        self.assertEqual(got["401"]["redirects"], 1)
        self.assertEqual(got["401"]["href"], "http://127.0.0.1:8765/prefix/login?next=p%2Fproj-a%2F#sec")
        self.assertEqual(got["403"]["res"], {"status": "forbidden", "httpStatus": 403})
        self.assertIn("没有权限", got["403"]["html"])
        self.assertIn('href="../../"', got["403"]["html"])
        self.assertEqual(got["404"]["res"], {"status": "not_found", "httpStatus": 404})
        self.assertIn("找不到", got["404"]["html"])
        self.assertIn('href="../../"', got["404"]["html"])
        self.assertEqual(got["503"]["res"], {"status": "waiting", "httpStatus": 503})
        self.assertIn("第一次采集还没完成", got["503"]["html"])
        for st in ("401", "403", "404", "503"):
            self.assertEqual(got[st]["loaded"], [], st)

    def test_project_boot_abort_stops_script_load(self):
        got = self._run_probe("project_abort")
        self.assertEqual(got["res"], {"status": "aborted"})
        self.assertEqual(got["loaded"], [])
        self.assertFalse(got["hasMe"] or got["hasD"] or got["ready"])

    def test_project_offline_single_file_zero_fetch(self):
        snap = S.project()
        offline = C.render_offline("page.html", snap, title="OfflineProj")
        self.assertIn("<title>OfflineProj</title>", offline)
        got = self._run_probe("project_offline_zero_fetch", {"offlineHtml": offline})
        self.assertEqual(got["fetched"], 0)
        self.assertIsNone(got["me"])
        self.assertEqual(got["id"], snap["id"])
        self.assertFalse(got["hasBoot"])
        self.assertTrue(got["hasApp"])


    def test_tsc_strict_when_available(self):
        tsc = shutil.which("tsc")
        if not tsc:
            self.skipTest("环境未安装 tsc，交由 CI 复核")
        proc = subprocess.run(
            [tsc, "-p", str(ROOT / "web" / "tsconfig.api.json"), "--noEmit", "--pretty", "false"],
            capture_output=True, text=True, encoding="utf-8", timeout=scale_timeout(60),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_v2_island_mounts_and_unmounts_in_bare_dom_stub(self):
        """零 node_modules 裸 Node + dom.js 下可按序加载共享 runtime 与预构建 Vue 3 岛，响应式更新、切语与卸载均无泄露。"""
        script = (
            'const fs=require("fs"),vm=require("vm"),assert=require("node:assert/strict");'
            'const {mkBaseCtx,leak}=require(process.argv[1]);'
            'const ctx=mkBaseCtx({hash:"#/log"});'
            'new vm.Script(fs.readFileSync(process.argv[2],"utf8"),{filename:"v2-runtime.js"}).runInContext(ctx);'
            'new vm.Script(fs.readFileSync(process.argv[3],"utf8"),{filename:"v2-log.js"}).runInContext(ctx);'
            'new vm.Script(fs.readFileSync(process.argv[4],"utf8"),{filename:"v2-people.js"}).runInContext(ctx);'
            'new vm.Script(fs.readFileSync(process.argv[5],"utf8"),{filename:"v2-disk.js"}).runInContext(ctx);'
            'new vm.Script(fs.readFileSync(process.argv[6],"utf8"),{filename:"v2-overview.js"}).runInContext(ctx);'
            'new vm.Script(fs.readFileSync(process.argv[7],"utf8"),{filename:"v2-project.js"}).runInContext(ctx);'
            'new vm.Script(fs.readFileSync(process.argv[8],"utf8"),{filename:"v2-ops.js"}).runInContext(ctx);'
            'new vm.Script(fs.readFileSync(process.argv[9],"utf8"),{filename:"v2-colab.js"}).runInContext(ctx);'
            'assert.equal(ctx.__LABMON_V2__.version,1);'
            'assert.equal(typeof ctx.__LABMON_V2__.mountLog,"function");'
            'assert.equal(typeof ctx.__LABMON_V2__.mountPeople,"function");'
            'assert.equal(typeof ctx.__LABMON_V2__.mountDisk,"function");'
            'assert.equal(typeof ctx.__LABMON_V2__.mountOverview,"function");'
            'assert.equal(typeof ctx.__LABMON_V2__.mountProject,"function");'
            'assert.equal(typeof ctx.__LABMON_V2__.mountHosts,"function");'
            'assert.equal(typeof ctx.__LABMON_V2__.mountHost,"function");'
            'assert.equal(typeof ctx.__LABMON_V2__.mountPool,"function");'
            'assert.equal(typeof ctx.__LABMON_V2__.mountMe,"function");'
            'assert.equal(typeof ctx.__LABMON_V2__.mountColab,"function");'
            'for(const p of process.argv.slice(3)){const src=fs.readFileSync(p,"utf8");const m=/function\\([^,]+,\\s*([^)]+)\\)/.exec(src);if(m){const rx=new RegExp("\\\\b"+m[1].trim()+"\\\\.([A-Za-z_$][\\\\w$]*)","g");for(const x of src.matchAll(rx))assert.equal(typeof ctx.__LABMON_VUE__[x[1]]!=="undefined",true,p+" missing "+x[1]);}}'
            'const el=ctx.document.getElementById("v2-mount");'
            'let lang="zh-CN";const dict={"zh-CN":{"member.home_log_need_serve":"需在线服务"},en:{"member.home_log_need_serve":"Requires server"}};'
            'const baseCtx={live:false,isAdmin:false,canFullScope:false,generated:0,currentHash:"#/log",reportsSummary:null,'
            'hosts:[],hostIds:[],serverIds:[],hostLabels:{},hostHolders:{},eventCats:[],projects:[],visibleProjectIds:[],'
            'projectColors:{},accounts:[],people:[],opNames:{}};'
            'const h=ctx.__LABMON_V2__.mountLog(el,{t:k=>dict[lang][k]||k,lang:()=>lang,nav:()=>{}},{lang,filter:{},context:baseCtx});'
            'const h1=el.innerHTML;assert.equal(leak(h1),null);assert.ok(h1.includes("需在线服务"));'
            '(async()=>{lang="en";h.onLangChange("en",false);await Promise.resolve();'
            'const h2=el.innerHTML;assert.equal(leak(h2),null);assert.ok(h2.includes("Requires server"));'
            'h.unmount();assert.equal(el.innerHTML,"");})().catch(e=>{console.error(e);process.exit(1);});'
        )
        proc = subprocess.run(
            [
                "node", "-e", script,
                str(ROOT / "tests" / "pages" / "dom.js"),
                str(ROOT / "labmon" / "web_dist" / "v2-runtime.js"),
                str(ROOT / "labmon" / "web_dist" / "v2-log.js"),
                str(ROOT / "labmon" / "web_dist" / "v2-people.js"),
                str(ROOT / "labmon" / "web_dist" / "v2-disk.js"),
                str(ROOT / "labmon" / "web_dist" / "v2-overview.js"),
                str(ROOT / "labmon" / "web_dist" / "v2-project.js"),
                str(ROOT / "labmon" / "web_dist" / "v2-ops.js"),
                str(ROOT / "labmon" / "web_dist" / "v2-colab.js"),
            ],
            capture_output=True, text=True, encoding="utf-8", timeout=scale_timeout(30),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])


class TsClientContractTest(SmallTest):
    def test_client_source_hygiene_and_tsconfig(self):
        client = (ROOT / "web" / "src" / "api" / "client.ts").read_text(encoding="utf-8")
        tsconfig = json.loads((ROOT / "web" / "tsconfig.api.json").read_text(encoding="utf-8"))
        self.assertNotRegex(client, r"\bany\b")
        self.assertIn("labmon/types/api.generated", client)
        self.assertTrue(tsconfig["compilerOptions"]["strict"])
        self.assertIn("../labmon/types/api.generated.d.ts", tsconfig["include"])
        self.assertFalse(any(p.suffix == ".ts" and not p.name.endswith(".d.ts") for p in (ROOT / "labmon").rglob("*")))
