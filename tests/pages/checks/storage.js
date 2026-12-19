// 存储工作台（#/disk）、Squarified Treemap、独立存储抽屉解耦与 Colab 公共资源协作行为检查。
"use strict";
const {ADMIN_ME, mkCtx, run, fire} = require("./helpers.js").__dom || require("../dom.js");

module.exports = function registerStorageChecks(ctx) {
  const {t, ta, ok, has, clean, clone, ovSrc, OV, OVU, RR, NOW, ovCtx, accCtx, page, drw, el, J} = ctx;

  t("overview", "PR7b 存储工作台：顶层入口改名、多存储域切换与四板块顺序（零原生 select）", () => {
    const O = ovCtx(OV, RR, "#/disk");
    const sd = el(O, "side").innerHTML;
    has(sd, 'href="#/disk"');
    has(sd, ">存储<");
    ok(!sd.includes(">共享盘<"), "侧栏不应再显示旧名「共享盘」");

    const h = page(O, "#/disk");
    clean(h, "PR7b 存储页");
    ok(!/<select\b/i.test(h), "存储页严禁出现原生 <select>");
    has(h, 'data-stg-domain="@shared"');
    has(h, 'data-stg-domain="bay"');
    has(h, 'data-stg-domain="local:gpu-ext"');
    has(el(O, "top").innerHTML, ">存储<");

    // 四板块清晰自上而下顺序
    const iOverview = h.indexOf(">容量总览<");
    const iPub = h.indexOf('data-stg-pub="1"');
    const iTm = h.indexOf('data-stg-tm="1"');
    const iPeople = h.indexOf(">按人<");
    ok(iOverview >= 0 && iPub > iOverview && iTm > iPub && iPeople > iTm,
      `存储页 4 板块顺序应为 总览→公共资源→空间分布→按人，实际位置：${iOverview}, ${iPub}, ${iTm}, ${iPeople}`);

    // >5 个存储域时自动切为 filterMenu（仍无原生 <select>）
    const S6 = clone(OV);
    S6.disk.domains = [
      {domain_id: "@shared", kind: "shared", df: S6.disk.df, at: NOW, pending: 0},
      {domain_id: "bay", kind: "shared", df: S6.disk.df, at: NOW, pending: 0},
      {domain_id: "ridge", kind: "shared", df: S6.disk.df, at: NOW, pending: 0},
      {domain_id: "local:n1", kind: "local", df: S6.disk.df, at: NOW, pending: 0},
      {domain_id: "local:n2", kind: "local", df: S6.disk.df, at: NOW, pending: 0},
      {domain_id: "local:n3", kind: "local", df: S6.disk.df, at: NOW, pending: 0},
    ];
    const h6 = page(ovCtx(S6, RR, "#/disk"), "#/disk");
    clean(h6, "PR7b 多存储域 filterMenu");
    has(h6, 'data-fmenu="stg:domain"');
    ok(!/<select\b/i.test(h6), ">5 个存储域也不得出现原生 <select>");
  });

  t("overview", "PR7b 公共资源独立板块：分类切换、显式引用盲区、待清理缓冲与杂项拆分（无复制引用按钮）", () => {
    const O = mkCtx(ovSrc, OV, {hash: "#/disk", filename: "overview.js", me: {...ADMIN_ME, scopes: ["read", "admin", "project", "deploy"]}});
    const h = page(O, "#/disk");
    clean(h, "PR7b 公共资源板块");
    const pubStart = h.indexOf('data-stg-pub="1"');
    const tmStart = h.indexOf('data-stg-tm="1"');
    ok(pubStart >= 0 && tmStart > pubStart, "应渲染独立公共资源板块");
    const pubHtml = h.slice(pubStart, tmStart);

    // 严禁「复制引用」按钮
    ok(!/复制引用|data-copy=/.test(pubHtml), "公共资源板块严禁出现一键复制引用按钮");
    // 系统杂项不混入公共资源列表
    ok(!pubHtml.includes(".vscode-server") && !pubHtml.includes("labmon/hosts"), "系统杂项不得混入公共资源列表");
    // 分类 .seg 与显式引用盲区说明
    has(pubHtml, 'data-stg-cat="all"');
    has(pubHtml, 'data-stg-cat="datasets"');
    has(pubHtml, 'data-stg-cat="weights"');
    has(pubHtml, 'data-stg-cat="envs"');
    has(pubHtml, "不含代码硬编码与 SSH 直接读取");
    has(pubHtml, "待清理 · 剩 12 天");
    has(pubHtml, "活跃 2 · 90天 5");

    // 独立折叠的系统与未归属杂项区
    has(h, 'data-fold="diskMisc"');
    has(h, ".vscode-server");

    // 切到 datasets 分类仅显示 datasets 项
    run(O, 'STG_CAT = "datasets";');
    const hDs = page(O, "#/disk");
    const pubDs = hDs.slice(hDs.indexOf('data-stg-pub="1"'), hDs.indexOf('data-stg-tm="1"'));
    has(pubDs, "imagenet");
    ok(!pubDs.includes("llama-8b") && !pubDs.includes("pt24"), "切到 datasets 后不应显示权重或环境");

    // 窄屏（375px）防回归：公共资源表与杂项表不复用 .dku（防误吃按人表 nth-child::before 错位标签），且待清理高亮行与普通行左内边距对齐
    ok(pubHtml.includes('<table class="stg-pub-tbl">') && !pubHtml.includes('class="dku stg-pub-tbl"'), "公共资源表不应挂 .dku 类以免误套按人表窄屏标签");
    ok(h.includes('<table class="stg-misc-tbl">') && !h.includes('class="dku stg-misc-tbl"'), "系统杂项表不应挂 .dku 类以免误套按人表窄屏标签");
    has(pubHtml, "stg-pub-sz");
    has(pubHtml, "stg-pub-mod");
    has(pubHtml, "stg-pub-ref");
    has(pubHtml, "stg-pub-act");
    const cssText = require("fs").readFileSync(require("path").join(process.cwd(), "labmon", "overview.css"), "utf8");
    const stgMob = cssText.slice(cssText.indexOf(".stg-pub-tbl tr.stg-pub-row"));
    has(stgMob, "padding: 9px 10px;", "公共资源表窄屏行应统一左右内边距 10px 防止待清理高亮条贴边");
    has(stgMob, ".stg-pub-tbl tr.stg-pub-row.is-cleanup { box-shadow: inset 3px 0 0 var(--warn); }", "窄屏待清理高亮竖线应移至卡片行外框");
    has(stgMob, ".stg-pub-tbl tr.stg-pub-row.is-cleanup > td:first-child { box-shadow: none; }", "窄屏待清理行首单元格不应重复绘高亮竖线压字");
    has(stgMob, '.stg-pub-tbl td.stg-pub-sz::before { content: "占用"; }');
    has(stgMob, '.stg-pub-tbl td.stg-pub-mod::before { content: "最近修改"; }');
    has(stgMob, '.stg-pub-tbl td.stg-pub-ref::before { content: "近 90 天显式引用"; }');
    ok(!stgMob.includes("stg-pub-act::before") && !stgMob.includes("24 小时") && !stgMob.includes("90 天没改"), "公共资源表与杂项表窄屏不得出现错位标签");

    // 管理员打开待清理标记弹窗：.seg 天数（7/14/21/30，默认 14）、零原生 <select>、明确不自动删文件
    run(O, 'STG_CAT = "all"; POP = {k: "dkclean", id: "@shared:weights/llama-8b", dom: "@shared", rel: "weights/llama-8b", reason: "", days: 14, replacement: "", busy: false, err: null};');
    const hPop = page(O, "#/disk");
    clean(hPop, "PR7b 待清理缓冲弹窗");
    has(hPop, 'data-stg-clean="days" data-v="7"');
    has(hPop, 'data-stg-clean="days" data-v="14"');
    has(hPop, 'data-stg-clean="days" data-v="21"');
    has(hPop, 'data-stg-clean="days" data-v="30"');
    has(hPop, "看板不自动删除任何文件");
    ok(!/<select\b/i.test(hPop), "待清理弹窗严禁使用原生 <select>");
  });

  t("overview", "PR7b 原生 SVG Squarified Treemap：字节守恒、小块合并、下钻面包屑与三档着色", () => {
    const O = ovCtx(OV, RR, "#/disk");
    // 字节守恒 + 无 NaN/Infinity + 小块合并
    const layoutRes = run(O, `(() => {
      const items = Array.from({length: 25}, (_, i) => ({node_id: "n" + i, name: "dir-" + i, b: i < 4 ? (100 - i * 10) * GIB : 0.2 * GIB}));
      const res = squarifyTreemap(items, 0, 0, 720, 280, {maxItems: 10, minFrac: 0.015});
      const sumBytes = res.rects.reduce((a, r) => a + r.b, 0);
      const sumArea = res.rects.reduce((a, r) => a + r.w * r.h, 0);
      const finite = res.rects.every(r => [r.x, r.y, r.w, r.h].every(v => Number.isFinite(v) && v >= -1e-6));
      const hasMore = res.rects.some(r => r.is_more && /^其余 \\d+ 项$/.test(r.name));
      return {sumBytes, total: res.total, sumArea, expectedArea: 720 * 280, finite, hasMore, count: res.rects.length};
    })()`);
    ok(Math.abs(layoutRes.sumBytes - layoutRes.total) < 1, "Treemap 字节守恒失败：" + JSON.stringify(layoutRes));
    ok(Math.abs(layoutRes.sumArea - layoutRes.expectedArea) < 1, "Treemap 面积守恒失败：" + JSON.stringify(layoutRes));
    ok(layoutRes.finite, "Treemap 存在 NaN/Infinity/负坐标");
    ok(layoutRes.hasMore, "大量小块应自动合并为「其余 N 项」");

    const h = page(O, "#/disk");
    clean(h, "PR7b Treemap 桌面+窄屏");
    has(h, 'class="tm-svg tm-svg-dsk"');
    has(h, 'class="tm-svg tm-svg-mob"');
    ok(!h.includes('preserveAspectRatio="none"'), "Treemap SVG 禁止 stretch");
    has(h, 'data-stg-tmode="owner"');
    has(h, 'data-stg-tmode="cold"');
    has(h, 'data-stg-tmode="d7"');
    has(h, 'data-stg-tview="map"');
    has(h, 'data-stg-tview="list"');
    // 双向高亮锚点同时出现在 Treemap 与按人表
    has(h, 'data-tm-hl="owner:OWNER"');

    // 下钻 OWNER → 面包屑回退
    const ownerNodeId = run(O, 'diskLocalTreeFallback(D.disk, "@shared").children[diskLocalTreeFallback(D.disk, "@shared").root].find(c => c.name === "OWNER")?.node_id || ""');
    ok(!!ownerNodeId, "OWNER 节点应存在于目录树中");
    run(O, `STG_TM_PATH = [{node_id: ${JSON.stringify(ownerNodeId)}, name: "OWNER", kind: "person"}];`);
    const hDrill = page(O, "#/disk");
    clean(hDrill, "PR7b Treemap 下钻");
    has(hDrill, 'data-tm-crumb="-1"');
    has(hDrill, ">OWNER</span>");
    has(hDrill, "查看明细 →");

    // 切换 90天未改 / 7天增长 着色及 list 视图
    run(O, 'STG_TM_MODE = "cold";');
    has(page(O, "#/disk"), "≥75% 90天未改");
    run(O, 'STG_TM_MODE = "d7";');
    has(page(O, "#/disk"), "≥200 GiB");
    run(O, 'STG_TM_VIEW = "list";');
    has(page(O, "#/disk"), 'class="tm-list is-full"');

    // 375px 窄屏响应规则存在
    const css = require("fs").readFileSync(require("path").join(process.cwd(), "labmon", "overview.css"), "utf8");
    has(css, ".tm-svg-mob { display: block; }", "窄屏应切换紧凑移动端 Treemap SVG");
    has(css, ".stg-pub-tbl tr.stg-pub-row { display: grid;", "窄屏公共资源表应网格堆叠无横滑");
  });

  ta("overview", "PR7b 存储抽屉彻底解耦：点击按人表零 /fleet/person/ 请求、无算力历史；人员抽屉瘦身", async () => {
    const calls = [];
    const fetchStub = (url, opts) => {
      calls.push([String(url), opts?.method || "GET"]);
      if (String(url).includes("api/users")) {
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({users: [], people: [], hosts: [], roles: {admin: "管理员", user: "普通用户"}})});
      }
      if (String(url).includes("api/disk/tree")) {
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({domain_id: "@shared", node: {name: "全盘", kind: "root"}, children: []})});
      }
      if (String(url).includes("api/disk/public")) {
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({rc: 0, data: {resources: OV.public_resources, policy: "协作读写", coverage_note: "仅覆盖近 90 天"}})});
      }
      return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({})});
    };
    const timers = [];
    const C = mkCtx(ovSrc, OV, {hash: "#/disk", filename: "overview.js", me: {...ADMIN_ME, scopes: ["read", "admin", "project", "deploy"]}, fetch: fetchStub});
    C.setTimeout = fn => { timers.push(fn); return timers.length; };
    const flush = async () => { while (timers.length) timers.shift()(); await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0)); };

    const dkHtml = page(C, "#/disk");
    await flush();
    // 按人表格行应指向独立存储抽屉 #/disk-drw/，不再指向 #/people/
    has(dkHtml, 'data-drw="#/disk-drw/%40shared/OWNER"');
    ok(!/class="link[^"]*"[^>]*data-drw="#\/people\/OWNER"/.test(dkHtml), "存储页按人行不应再打开人物抽屉");

    calls.length = 0;
    const dHtml = drw(C, "#/disk-drw/%40shared/OWNER");
    await flush();
    clean(dHtml, "PR7b 独立存储抽屉");
    has(dHtml, "OWNER 的存储");
    has(dHtml, "占用摘要");
    has(dHtml, "目录明细");
    // 严格断言：零 /fleet/person/ 请求，零近 30 天算力历史块
    const personCalls = calls.filter(([u]) => u.includes("fleet/person/"));
    ok(personCalls.length === 0, `打开存储抽屉严禁请求 /fleet/person/，实际请求：${JSON.stringify(personCalls)}`);
    ok(!dHtml.includes("近 30 天") && !dHtml.includes("dbars") && !dHtml.includes("usgtbl"), "存储抽屉严禁混入服务器近 30 天算力历史");

    // 人员抽屉已瘦身：仅保留简洁摘要 + 跳转独立存储抽屉按钮，无重复目录明细表
    const pHtml = drw(C, "#/people/OWNER");
    clean(pHtml, "PR7b 瘦身人员抽屉");
    has(pHtml, "去存储页看明细 →");
    has(pHtml, 'data-drw="#/disk-drw/%40shared/OWNER"');
    ok(!pHtml.includes('class="dku"'), "人员抽屉不应再重复渲染完整目录明细表");
  });

  ta("overview", "PR7b Colab 公共资源协作策略（三档 .seg）与待审投放列表", async () => {
    const sent = [];
    const SC = J("overview_colab.json");
    const fetchStub = (url, opts) => {
      sent.push({url: String(url), method: opts?.method || "GET", body: opts?.body ? JSON.parse(opts.body) : null});
      return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({ok: true})});
    };
    const bossMe = {name: "boss", role: "user", admin: false, ops: false, write: true, account: true, own: [], hosts: [], scopes: ["read", "project"], entry: "lan"};
    const C = mkCtx(ovSrc, SC, {hash: "#/colab", filename: "overview.js", me: bossMe, fetch: fetchStub});
    const dHtml = drw(C, "#/colab/edit/colab%3Aboss");
    clean(dHtml, "PR7b Colab 公共资源协作区");
    has(dHtml, 'data-colab-pub-sec="1"');
    has(dHtml, 'data-ced="public-policy" data-v="submit"');
    has(dHtml, 'data-ced="public-policy" data-v="auto_append"');
    has(dHtml, 'data-ced="public-policy" data-v="owner_only"');
    has(dHtml, "datasets/orbit-v2");
    has(dHtml, "weights/halo-7b");
    has(dHtml, "待审核");
    has(dHtml, "拒绝");
    ok(!/<select\b/i.test(dHtml), "Colab 公共策略严禁使用原生 <select>");

    // 切换策略严格仅发送 {"public_policy": "auto_append"}
    await run(C, 'colabEditAct("public-policy", {v: "auto_append"})');
    const polReq = sent.find(r => r.url.includes("/public-policy"));
    ok(polReq && JSON.stringify(polReq.body) === JSON.stringify({public_policy: "auto_append"}),
      `切换公共策略应仅发送 {public_policy}，实际：${JSON.stringify(polReq)}`);
  });
};
