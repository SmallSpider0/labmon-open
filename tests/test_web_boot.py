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
  ctx.__LABMON_BOOT_LANG__ = opts.lang || "zh-CN";
  ctx.__LABMON_I18N_ASSETS__ = opts.i18nAssets || {
    "zh-CN": "assets/i18n-overview-zh-CN.000000000000.js",
    en: "assets/i18n-overview-en.000000000000.js",
  };
  ctx.__LABMON_BOOT_SCRIPTS__ = opts.scripts || ["assets/common.js", "assets/ov-core.js", "assets/ov-home.js", "assets/ov-app.js"];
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
    const ctx = mkBaseCtx({protocol: "http:", hash: "#/"});
    const dm = req.offlineHtml.match(/<script id="labmon-offline-data" type="application\/json">([\s\S]*?)<\/script>/);
    const sm = req.offlineHtml.match(/<script>([\s\S]*?)<\/script>/);
    ctx.document.getElementById("labmon-offline-data").textContent = dm[1];
    let listCalls = 0, catsCalls = 0;
    let rejectCats;
    ctx.fetch = async url => {
      const s = String(url);
      if (s.includes("cats_only=1")) {
        catsCalls++;
        return new Promise((_, rej) => { rejectCats = () => rej(new TypeError("cats failed")); });
      }
      listCalls++;
      return mkResp(200, {view: "key", rows: [{t: req.adminSnap.generated, kind: "done", msg: "CATS_INDEP_ROW"}], more: false, cats: null, views: null});
    };
    new vm.Script(sm[1], {filename: "log.js"}).runInContext(ctx);
    run(ctx, "ME = " + JSON.stringify(req.adminMe) + "; D = " + JSON.stringify(req.adminSnap) + "; location.hash = '#/log';");
    run(ctx, "LOG = {key: '', rows: [], cats: null, views: null, more: false}; void logLoad({}, '');");
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    const rowsAfterList = run(ctx, "LOG.rows.map(x => x.msg)");
    const viewAfterList = ctx.document.getElementById("view").innerHTML;
    rejectCats();
    await new Promise(r => setImmediate(r));
    const rowsAfterFail = run(ctx, "LOG.rows.map(x => x.msg)");
    console.log(JSON.stringify({listCalls, catsCalls, rowsAfterList, rowsAfterFail, hasRow: viewAfterList.includes("CATS_INDEP_ROW") || rowsAfterList.includes("CATS_INDEP_ROW")}));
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
            "adminSnap": {"generated": 1795140000, "hosts": [], "projects": [], "reports_summary": {"pending": 0, "total": 0}},
            "userSnap": {"generated": 1795140000, "hosts": [], "projects": [], "reports_summary": {"pending": 0, "total": 0}, "access": {"own": [], "hosts": [], "pools": []}},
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
        offline = C.render_page("overview.html", S.overview())
        got = self._run_probe("offline_zero_fetch", {"offlineHtml": offline})
        self.assertEqual(got["fetched"], 0)
        self.assertIsNone(got["me"])
        self.assertTrue(got["hasD"])
        self.assertIn("labmon serve", got["view"])

    def test_log_cats_slow_or_failed_does_not_block_rows(self):
        offline = C.render_page("overview.html", S.overview())
        got = self._run_probe("log_cats_nonblocking", {"offlineHtml": offline})
        self.assertEqual((got["listCalls"], got["catsCalls"]), (1, 1))
        self.assertEqual(got["rowsAfterList"], ["CATS_INDEP_ROW"])
        self.assertEqual(got["rowsAfterFail"], ["CATS_INDEP_ROW"])


    def test_tsc_strict_when_available(self):
        tsc = shutil.which("tsc")
        if not tsc:
            self.skipTest("环境未安装 tsc，交由 CI 复核")
        proc = subprocess.run(
            [tsc, "-p", str(ROOT / "web" / "tsconfig.json"), "--noEmit", "--pretty", "false"],
            capture_output=True, text=True, encoding="utf-8", timeout=scale_timeout(60),
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TsClientContractTest(SmallTest):
    def test_client_source_hygiene_and_tsconfig(self):
        client = (ROOT / "web" / "src" / "api" / "client.ts").read_text(encoding="utf-8")
        tsconfig = json.loads((ROOT / "web" / "tsconfig.json").read_text(encoding="utf-8"))
        self.assertNotRegex(client, r"\bany\b")
        self.assertIn("labmon/types/api.generated", client)
        self.assertTrue(tsconfig["compilerOptions"]["strict"])
        self.assertIn("../labmon/types/api.generated.d.ts", tsconfig["include"])
        self.assertFalse(any(p.suffix == ".ts" and not p.name.endswith(".d.ts") for p in (ROOT / "labmon").rglob("*")))
