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

  // 辅助：用 OV.disk 中服务端唯一构树产出的 tree / public_resources 模拟 /api/disk/* 接口
  function mkDiskFetch(snap, {extra, onCall} = {}) {
    return (url, opts) => {
      const u = String(url);
      if (onCall) onCall(u, opts);
      if (extra) {
        const hit = extra(u, opts);
        if (hit) return hit;
      }
      if (u.includes("api/users")) {
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({users: [], people: [], hosts: [], roles: {admin: "管理员", user: "普通用户"}})});
      }
      if (u.includes("api/disk/tree")) {
        const qs = new URL(u, "http://127.0.0.1/").searchParams;
        const domId = qs.get("domain") || snap.disk.domain_id || "@shared";
        const tree = snap.disk.tree;
        if (domId !== (snap.disk.domain_id || "@shared") || !tree) {
          return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({domain_id: domId, node: {name: "全盘", kind: "root", b: 0}, children: [], total: 0, offset: 0, remaining_count: 0})});
        }
        const nid = qs.get("node_id") || tree.root;
        const ch = tree.children[nid] || [];
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({domain_id: domId, node: tree.nodes[nid], children: ch, total: ch.length, offset: 0, remaining_count: 0})});
      }
      if (u.includes("api/disk/public")) {
        const qs = new URL(u, "http://127.0.0.1/").searchParams;
        const domId = qs.get("domain") || snap.disk.domain_id || "@shared";
        const rs = domId === (snap.disk.domain_id || "@shared") ? (snap.disk.public_resources || []) : [];
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({rc: 0, data: {domains: snap.disk.domains || [], policy: "协作读写、直接新建不覆写", coverage_note: "仅统计近 90 天已登记任务的显式引用，不含代码硬编码与 SSH 直接读取。", partial: false, resources: rs, total: rs.length, offset: 0, remaining_count: 0}})});
      }
      return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({})});
    };
  }
  function mkDiskCtx(snap, opts = {}) {
    const timers = [];
    const C = mkCtx(ovSrc, snap, {hash: "#/disk", filename: "overview.js", me: {...ADMIN_ME, scopes: ["read", "admin", "project", "deploy"]}, ...opts});
    C.setTimeout = fn => { timers.push(fn); return timers.length; };
    const flush = async () => {
      for (let i = 0; i < 4; i++) {
        while (timers.length) timers.shift()();
        await new Promise(r => setTimeout(r, 0));
      }
    };
    return {C, flush};
  }

  ta("overview", "PR7b 公共资源独立板块：分类切换、显式引用盲区、待清理缓冲与杂项拆分（无复制引用按钮）", async () => {
    const {C, flush} = mkDiskCtx(OV, {fetch: mkDiskFetch(OV)});
    page(C, "#/disk");
    await flush();
    const h = page(C, "#/disk");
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

    // 独立折叠的系统与未归属杂项区（展开后经 /api/disk/tree 取杂项子项）
    has(h, 'data-fold="diskMisc"');
    run(C, 'ST.set("cardOpen", {diskMisc: true});');
    page(C, "#/disk");
    await flush();
    has(page(C, "#/disk"), ".vscode-server");

    // 切到 datasets 分类仅显示 datasets 项
    run(C, 'STG_CAT = "datasets";');
    const hDs = page(C, "#/disk");
    const pubDs = hDs.slice(hDs.indexOf('data-stg-pub="1"'), hDs.indexOf('data-stg-tm="1"'));
    has(pubDs, "imagenet");
    ok(!pubDs.includes("llama-8b") && !pubDs.includes("pt24"), "切到 datasets 后不应显示权重或环境");

    // 窄屏（375px）防回归：公共资源表与杂项表不复用 .dku（防误吃按人表 nth-child::before 错位标签），且待清理高亮行与普通行左内边距对齐
    ok(pubHtml.includes('<table class="stg-pub-tbl">') && !pubHtml.includes('class="dku stg-pub-tbl"'), "公共资源表不应挂 .dku 类以免误套按人表窄屏标签");
    ok(page(C, "#/disk").includes('<table class="stg-misc-tbl">') && !page(C, "#/disk").includes('class="dku stg-misc-tbl"'), "系统杂项表不应挂 .dku 类以免误套按人表窄屏标签");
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
    run(C, 'STG_CAT = "all"; STG_CLEAN_DRAFT = {key: "@shared:weights/llama-8b", dom: "@shared", rel: "weights/llama-8b", marked: false, reason: "", days: 14, replacement: "", busy: false, err: null};');
    const hPop = page(C, "#/disk");
    clean(hPop, "PR7b 待清理缓冲弹窗");
    has(hPop, 'data-stg-clean-pop="1"');
    has(hPop, 'data-stg-clean="days" data-v="7"');
    has(hPop, 'data-stg-clean="days" data-v="14"');
    has(hPop, 'data-stg-clean="days" data-v="21"');
    has(hPop, 'data-stg-clean="days" data-v="30"');
    has(hPop, "看板不自动删除任何文件");
    ok(!/<select\b/i.test(hPop), "待清理弹窗严禁使用原生 <select>");
  });

  ta("overview", "PR7b 原生 SVG Squarified Treemap：字节守恒、小块合并、下钻面包屑与三档着色", async () => {
    const {C, flush} = mkDiskCtx(OV, {fetch: mkDiskFetch(OV)});
    // R1-1：前端已删除第二套构树与覆盖度算法
    ok(run(C, 'typeof diskLocalTreeFallback === "undefined" && typeof diskCoverageStats === "undefined"'),
      "前端不得保留 diskLocalTreeFallback 或 diskCoverageStats");
    // 字节守恒 + 无 NaN/Infinity + 小块合并
    const layoutRes = run(C, `(() => {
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

    page(C, "#/disk");
    await flush();
    const h = page(C, "#/disk");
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

    // 下钻 OWNER → 经服务端树节点 → 面包屑回退
    const ownerNodeId = (OV.disk.tree.children[OV.disk.tree.root] || []).find(c => c.name === "OWNER")?.node_id || "";
    ok(!!ownerNodeId, "OWNER 节点应存在于服务端目录树中");
    run(C, `STG_TM_PATH = [{node_id: ${JSON.stringify(ownerNodeId)}, name: "OWNER", kind: "person"}];`);
    page(C, "#/disk");
    await flush();
    const hDrill = page(C, "#/disk");
    clean(hDrill, "PR7b Treemap 下钻");
    has(hDrill, 'data-tm-crumb="-1"');
    has(hDrill, ">OWNER</span>");
    has(hDrill, "查看明细 →");

    // 切换 90天未改 / 7天增长 着色及 list 视图
    run(C, 'STG_TM_MODE = "cold";');
    has(page(C, "#/disk"), "≥75% 90天未改");
    run(C, 'STG_TM_MODE = "d7";');
    has(page(C, "#/disk"), "≥200 GiB");
    run(C, 'STG_TM_VIEW = "list";');
    has(page(C, "#/disk"), 'class="tm-list is-full"');

    // 375px 窄屏响应规则存在
    const css = require("fs").readFileSync(require("path").join(process.cwd(), "labmon", "overview.css"), "utf8");
    has(css, ".tm-svg-mob { display: block; }", "窄屏应切换紧凑移动端 Treemap SVG");
    has(css, ".stg-pub-tbl tr.stg-pub-row { display: grid;", "窄屏公共资源表应网格堆叠无横滑");
  });

  ta("overview", "PR7b R1 回归：多域隔离不借默认域、待清理草稿与替代选单解耦、>100 分页字节守恒与 FDK 清草稿", async () => {
    // 1. 切到无缓存的非默认共享域 bay 与独立域 local:gpu-ext，绝不回退默认域 @shared 数据
    const {C: D1} = mkDiskCtx(OV, {fetch: () => new Promise(() => {})});
    run(D1, 'diskSelectDomain("bay");');
    ok(run(D1, 'diskDetailData("bay")') === null, "无缓存非默认共享域必须返回 null");
    const hBay = page(D1, "#/disk");
    ok(!hBay.includes("llama-8b") && !hBay.includes("imagenet") && !hBay.includes("<b>OWNER</b>"), "切到 bay 加载中不得混入 @shared 数据");
    run(D1, 'diskSelectDomain("local:gpu-ext");');
    ok(run(D1, 'diskDetailData("local:gpu-ext")') === null, "独立机域不得回退默认域 detail");
    const hLoc = page(D1, "#/disk");
    ok(!hLoc.includes("llama-8b") && !hLoc.includes("<b>OWNER</b>"), "切到独立机域不得混入 @shared 数据");

    // 2. 待清理表单填写原因 + 天数 → 打开并选中替代资源 filterMenu → 草稿不丢失且提交体齐全
    const sent = [];
    const {C: C1, flush: fl1} = mkDiskCtx(OV, {
      fetch: mkDiskFetch(OV, {
        extra: (u, opts) => {
          if (u.includes("api/disk/cleanup")) {
            sent.push(JSON.parse(opts.body));
            return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({ok: true})});
          }
          return null;
        },
      }),
    });
    page(C1, "#/disk");
    await fl1();
    run(C1, 'STG_CLEAN_DRAFT = {key: "@shared:weights/llama-8b", dom: "@shared", rel: "weights/llama-8b", marked: false, reason: "旧版本可下线", days: 21, replacement: "", busy: false, err: null}; POP = {k: "menu:fm:dkcleanrepl:@shared:weights/llama-8b", id: ""};');
    const optBtn = {dataset: {fmopt: "dkcleanrepl:@shared:weights/llama-8b", fmval: "datasets/imagenet"}, closest: s => s === "[data-fmopt]" ? optBtn : null};
    fire(C1, "click", optBtn);
    const drAfter = run(C1, "STG_CLEAN_DRAFT");
    ok(drAfter && drAfter.reason === "旧版本可下线" && drAfter.days === 21 && drAfter.replacement === "datasets/imagenet",
      `选替代资源后待清理草稿应完整保留，实际：${JSON.stringify(drAfter)}`);
    C1.document.getElementById("dkclean-reason").value = "旧版本可下线";
    await run(C1, 'diskCleanupAct("mark", {dom: "@shared", rel: "weights/llama-8b"})');
    ok(sent.length === 1 && sent[0].reason === "旧版本可下线" && sent[0].retain_days === 21 && sent[0].replacement === "datasets/imagenet",
      `待清理提交体缺少字段：${JSON.stringify(sent)}`);

    // 3. >100 项分页消费与 Treemap 未加载块字节守恒（120 项：首屏 100 + 续载 20）
    const totalN = 120;
    const allPub = Array.from({length: totalN}, (_, i) => ({
      node_id: `np_${i}`, name: `ds-${i}`, kind: "resource", category: "datasets", relative_path: `datasets/ds-${i}`,
      path: `$LABMON_PUBLIC/datasets/ds-${i}`, domain_id: "@shared", b: (totalN - i) * 1e9, n: 10, m: NOW - 3600,
      t: NOW - 60, cold: 0, d24: 0, d7: 0, pending: 0, has_children: false, coverage: "complete",
      active_refs: 0, recent_refs: 0, last_ref_at: null, ref_projects: [], ref_users: [], coverage_note: "仅统计显式引用", cleanup: null,
    }));
    const allKids = Array.from({length: totalN}, (_, i) => ({
      node_id: `nk_${i}`, name: `dir-${i}`, kind: "directory", b: (totalN - i) * 1e9, n: 10, m: NOW - 3600,
      t: NOW - 60, cold: 0, d24: 0, d7: 0, pending: 0, has_children: false, coverage: "complete",
    }));
    const totalNodeB = allKids.reduce((a, c) => a + c.b, 0);
    let failTree = false;
    const {C: C2, flush: fl2} = mkDiskCtx(OV, {
      fetch: (u) => {
        if (u.includes("api/users")) return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({users: [], people: [], hosts: [], roles: {}})});
        if (u.includes("api/disk/public")) {
          const qs = new URL(u, "http://127.0.0.1/").searchParams;
          const off = Number(qs.get("offset") || 0), lim = Number(qs.get("limit") || 100);
          const sl = allPub.slice(off, off + lim);
          return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({rc: 0, data: {domains: OV.disk.domains, policy: "协作读写", coverage_note: "仅统计显式引用", partial: false, resources: sl, total: totalN, offset: off, remaining_count: Math.max(0, totalN - off - sl.length)}})});
        }
        if (u.includes("api/disk/tree")) {
          if (failTree) return Promise.resolve({ok: false, status: 500, headers: {get: () => null}, json: async () => ({error: "boom"})});
          const qs = new URL(u, "http://127.0.0.1/").searchParams;
          const off = Number(qs.get("offset") || 0), lim = Number(qs.get("limit") || 100);
          const sl = allKids.slice(off, off + lim);
          return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({domain_id: "@shared", node: {node_id: "root", name: "全盘", kind: "root", b: totalNodeB}, children: sl, total: totalN, offset: off, remaining_count: Math.max(0, totalN - off - sl.length)})});
        }
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({})});
      },
    });
    page(C2, "#/disk");
    await fl2();
    const hP1 = page(C2, "#/disk");
    has(hP1, "120 项");
    has(hP1, "加载更多（还有 20 项）");
    has(hP1, "未加载 20 项");
    await run(C2, 'loadDiskPublic("@shared", {append: true})');
    await run(C2, 'loadDiskTree("@shared", "", {append: true})');
    const hP2 = page(C2, "#/disk");
    ok(run(C2, 'STG_PUB_CACHE.get("@shared").data.resources.length === 120 && STG_TREE_CACHE.get("@shared:").data.children.length === 120'), "续载后应合并为 120 项");
    ok(!hP2.includes("加载更多（还有 20 项）") && !hP2.includes("未加载 20 项"), "续载完成后应隐藏加载更多与未加载占位");
    failTree = true;
    await run(C2, 'loadDiskTree("@shared", "", {force: true})');
    has(page(C2, "#/disk"), 'data-stg-retry="tree"');

    // 4. 关闭 disk: 抽屉清空 FDK，避免跨人员提醒线串台
    drw(C1, "#/disk-drw/%40shared/OWNER");
    run(C1, 'FDK = {manage: true, limit: "999"};');
    page(C1, "#/disk");
    const fdkAfterClose = run(C1, "FDK");
    ok(Object.keys(fdkAfterClose).length === 0, `关闭 disk: 抽屉后应清空 FDK，实际：${JSON.stringify(fdkAfterClose)}`);
    const meDrw = drw(C1, "#/disk-drw/%40shared/ME");
    run(C1, "FDK.manage = true;");
    const meDrwEd = drw(C1, "#/disk-drw/%40shared/ME");
    has(meDrwEd, 'id="dklim" class="fld-in" style="width:80px" value="100"');
    ok(!meDrw.includes('value="999"') && !meDrwEd.includes('value="999"'), "打开 ME 存储抽屉不得残留 OWNER 的提醒线 999");
  });

  ta("overview", "PR7b 存储抽屉彻底解耦：点击按人表零 /fleet/person/ 请求、无算力历史；人员抽屉瘦身", async () => {
    const calls = [];
    const {C, flush} = mkDiskCtx(OV, {
      fetch: mkDiskFetch(OV, {onCall: (u, opts) => calls.push([u, opts?.method || "GET"])}),
    });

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
    run(C, "poll = () => {};");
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

    // 切换策略严格仅发送 {"public_policy": "auto_append"}，且轮询变化后自动清除乐观覆盖
    await run(C, 'colabEditAct("public-policy", {v: "auto_append"})');
    const polReq = sent.find(r => r.url.includes("/public-policy"));
    ok(polReq && JSON.stringify(polReq.body) === JSON.stringify({public_policy: "auto_append"}),
      `切换公共策略应仅发送 {public_policy}，实际：${JSON.stringify(polReq)}`);
    run(C, 'D.colab_pools.find(x => x.pool_id === "colab:boss").public_policy = "owner_only";');
    has(drw(C, "#/colab/edit/colab%3Aboss"), 'class="on" data-ced="public-policy" data-v="owner_only"');

    // 拒绝投放后：同签名快照临时隐藏，轮询返回新列表后自动解除 publicDrop 冻结
    const rejBtn = drw(C, "#/colab/edit/colab%3Aboss").match(/data-ced="pub-reject"\s+data-u="([^"]+)"\s+data-res="([^"]+)"/);
    ok(!!rejBtn, "应存在待审投放拒绝按钮");
    await run(C, `colabEditAct("pub-reject", {u: ${JSON.stringify(rejBtn[1])}, res: ${JSON.stringify(rejBtn[2])}})`);
    await run(C, `colabEditAct("pub-reject", {u: ${JSON.stringify(rejBtn[1])}, res: ${JSON.stringify(rejBtn[2])}, cpYes: "1"})`);
    const afterRej = drw(C, "#/colab/edit/colab%3Aboss");
    ok(!afterRej.includes(`data-colab-pub-sub="${rejBtn[2]}"`), "拒绝后在同轮快照下应临时隐藏");
    run(C, `(() => {
      const p = D.colab_pools.find(x => x.pool_id === "colab:boss");
      p.public_submissions = [...(p.public_submissions || []), {user: "bob", resource: "datasets/fresh-v3", state: "pending", updated_at: ${NOW + 5}}];
    })()`);
    const refreshed = drw(C, "#/colab/edit/colab%3Aboss");
    has(refreshed, "datasets/fresh-v3");
    has(refreshed, `data-colab-pub-sub="${rejBtn[2]}"`);
    ok(run(C, "CED.publicDrop === null"), "轮询返回新列表后必须清除 publicDrop 防止永久冻结");
  });

  ta("overview", "R2 后续修复：命名默认域 DH.disk、按域 diskHeat 与带 nodeId 抽屉直达主动拉取", async () => {
    // 1. 命名默认域 bay：DH.disk 不再硬编码 @shared，人员抽屉摘要/增长档/链接均透传对应域
    const G = 2 ** 30;
    const S = clone(OV);
    S.disk.domain_id = "bay";
    S.disk.domains = [
      {domain_id: "bay", kind: "shared", df: {total: 100 * G, free: 4 * G, used: 96 * G, t: NOW}, at: NOW, pending: 0},
      {domain_id: "ridge", kind: "shared", df: {total: 1000 * G, free: 900 * G, used: 100 * G, t: NOW}, at: NOW, pending: 0},
      {domain_id: "local:gpu-ext", kind: "local", df: {total: 100 * G, free: 50 * G, used: 50 * G, t: NOW}, at: NOW, pending: 0},
    ];
    S.disk.df = {total: 100 * G, free: 4 * G, used: 96 * G, t: NOW};
    S.disk.alerts = [];
    const own = S.disk.owners.find(o => o.name === "OWNER");
    own.d24 = 2 * G; own.d7 = 2 * G;
    if (own.units?.length) own.units[0].d24 = 2 * G;
    const ridgeDet = {
      ...clone(S.disk),
      domain_id: "ridge",
      root: "/data/ridge",
      df: {total: 1000 * G, free: 900 * G, used: 100 * G, t: NOW},
      alerts: [],
      owners: [{...clone(own), b: 10 * G, d24: 2 * G, d7: 2 * G, units: [{u: "owner/r", b: 10 * G, d24: 2 * G, d7: 2 * G, cold: 0, n: 5, m: NOW - 60, t: NOW - 60}]}],
    };
    delete ridgeDet.tree;
    delete ridgeDet.public_resources;
    const {C, flush} = mkDiskCtx(S, {
      fetch: mkDiskFetch(S, {
        extra: u => {
          if (u.includes("fleet/person/")) {
            return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({name: "OWNER", days: [], servers: [], totals: {}})});
          }
          if (u.includes("api/disk/detail.json") && u.includes("domain=ridge")) {
            return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({disk: ridgeDet})});
          }
          return null;
        },
      }),
    });
    ok(run(C, 'DH.disk("OWNER")') === "#/disk-drw/bay/OWNER", "命名默认域下 DH.disk 应指向 bay 而非 @shared");
    const pBay = drw(C, "#/people/OWNER");
    has(pBay, 'data-drw="#/disk-drw/bay/OWNER"');
    has(pBay, "⇈暴涨</span>", "bay 仅剩 4 GiB 且日增 2 GiB 应标暴涨");
    has(drw(C, "#/disk-drw/bay/OWNER"), "⇈暴涨</span>", "存储抽屉目录行与头行应按 bay 域 free 标暴涨");
    has(page(C, "#/people"), "⇈暴涨</span> · 共享盘");

    // 切到剩余空间充裕的 ridge 域：同一日增 2 GiB 不再误报暴涨，人员抽屉链接指向 ridge
    run(C, 'diskSelectDomain("ridge");');
    await flush();
    const pRidge = drw(C, "#/people/OWNER");
    has(pRidge, 'data-drw="#/disk-drw/ridge/OWNER"');
    ok(!pRidge.includes("⇈暴涨"), "ridge 剩余 900 GiB，日增 2 GiB 不得误报暴涨");
    const dRidge = drw(C, "#/disk-drw/ridge/OWNER");
    ok(!dRidge.includes("⇈暴涨"), "ridge 存储抽屉目录行与头行不得按默认域 free 误报暴涨");
    const hRidge = page(C, "#/disk");
    ok(!hRidge.includes("⇈暴涨"), "ridge 按人表不得按默认域 free 误报暴涨");

    // 切到独立机域时，人员抽屉跳转链接回退默认命名域 bay
    run(C, 'diskSelectDomain("local:gpu-ext");');
    has(drw(C, "#/people/OWNER"), 'data-drw="#/disk-drw/bay/OWNER"');

    // 2. 带 nodeId 叶子抽屉 URL 直达：无缓存时主动拉取 /api/disk/tree，不静默回退人员全量目录
    const calls = [];
    const {C: C2, flush: fl2} = mkDiskCtx(S, {
      fetch: mkDiskFetch(S, {
        onCall: u => calls.push(u),
        extra: u => {
          if (u.includes("api/disk/tree")) {
            const qs = new URL(u, "http://127.0.0.1/").searchParams;
            const dom = qs.get("domain"), nid = qs.get("node_id");
            if (dom === "ridge" && nid === "leaf_1") {
              return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({
                domain_id: "ridge", node: {node_id: "leaf_1", name: "proj-leaf", kind: "project", b: 12 * G, d24: G, d7: 3 * G, cold: 2 * G, n: 42, m: NOW - 120, t: NOW - 60, coverage: "complete"}, children: [], total: 0, offset: 0, remaining_count: 0,
              })});
            }
            if (dom === "local:gpu-ext" && nid === "loc_1") {
              return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({
                domain_id: "local:gpu-ext", node: {node_id: "loc_1", name: "proj-local", kind: "project", b: 5 * G, d24: 0, d7: 0, cold: 0, n: 8, m: NOW - 60, t: NOW - 30, coverage: "complete"}, children: [], total: 0, offset: 0, remaining_count: 0,
              })});
            }
            if (dom === "bay" && nid === "missing_1") {
              return Promise.resolve({ok: false, status: 404, headers: {get: () => null}, json: async () => ({error: "存储项不可见或不存在"})});
            }
          }
          return null;
        },
      }),
    });
    const loadHtml = drw(C2, "#/disk-drw/ridge/OWNER/leaf_1");
    has(loadHtml, "节点明细加载中…");
    ok(!loadHtml.includes("目录明细"), "节点加载中不得静默回退渲染所属人员全部目录");
    await fl2();
    ok(calls.some(u => u.includes("api/disk/tree") && u.includes("domain=ridge") && u.includes("node_id=leaf_1")), "应主动请求目标域与 node_id");
    const hitHtml = drw(C2, "#/disk-drw/ridge/OWNER/leaf_1");
    has(hitHtml, "proj-leaf");
    has(hitHtml, "42");

    const locLoad = drw(C2, "#/disk-drw/local%3Agpu-ext/项目/loc_1");
    has(locLoad, "节点明细加载中…");
    await fl2();
    const locHit = drw(C2, "#/disk-drw/local%3Agpu-ext/项目/loc_1");
    has(locHit, "proj-local");

    drw(C2, "#/disk-drw/bay/OWNER/missing_1");
    await fl2();
    const errHtml = drw(C2, "#/disk-drw/bay/OWNER/missing_1");
    has(errHtml, "节点明细加载失败");
    has(errHtml, 'data-stg-retry="tree"');
    ok(!errHtml.includes("目录明细"), "节点 404 错误时不得静默回退渲染所属人员全部目录");
  });
};
