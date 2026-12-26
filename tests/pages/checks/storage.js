// 存储工作台（#/disk）、Squarified Treemap、独立存储抽屉解耦与 Colab 公共资源协作行为检查。
"use strict";
const {ADMIN_ME, mkCtx, run, fire} = require("./helpers.js").__dom || require("../dom.js");

module.exports = function registerStorageChecks(ctx) {
  const {t, ta, ok, has, clean, clone, ovSrc, OV, OVU, RR, NOW, ovCtx, accCtx, page, drw, el, J} = ctx;

  t("overview", "存储页 v2：顶层入口、多存储域切换与三板块顺序（零原生 select）", () => {
    const O = ovCtx(OV, RR, "#/disk");
    const sd = el(O, "side").innerHTML;
    has(sd, 'href="#/disk"');
    has(sd, ">存储<");
    ok(!sd.includes(">共享盘<"), "侧栏不应再显示旧名「共享盘」");

    const h = page(O, "#/disk");
    clean(h, "存储页 v2");
    ok(!/<select\b/i.test(h), "存储页严禁出现原生 <select>");
    has(h, 'data-stg-domain="@shared"');
    has(h, 'data-stg-domain="bay"');
    has(h, 'data-stg-domain="local:gpu-ext"');
    has(el(O, "top").innerHTML, ">存储<");

    // 三板块自上而下顺序：顶部紧凑容量带 → 公共资源分区画廊 → 空间分布与明细工作区
    const iOverview = h.indexOf('class="card stg-ov-strip"');
    const iPub = h.indexOf('data-stg-pub="1"');
    const iWs = h.indexOf('data-stg-tm="1"');
    ok(iOverview >= 0 && iPub > iOverview && iWs > iPub,
      `存储页 3 板块顺序应为 紧凑总览带→公共资源→空间分布与明细，实际位置：${iOverview}, ${iPub}, ${iWs}`);
    ok(!h.includes('class="kpis"'), "顶部紧凑容量带不应再堆叠 4 张大块 KPI 卡");
    ok(!h.includes('class="tm-list'), "空间分布下方不应再渲染重复的 .tm-list 卡片网格");
    ok(!h.includes('data-fold="diskMisc"'), "页底不应再保留独立的系统杂项折叠条");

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
    clean(h6, "存储页 v2 多存储域 filterMenu");
    has(h6, 'data-fmenu="stg:domain"');
    ok(!/<select\b/i.test(h6), ">5 个存储域也不得出现原生 <select>");
  });

  // 辅助：用 OV.disk 中服务端唯一构树产出的 tree / public_resources 模拟 /api/disk/*（含 depth=1..3 descendants 与 category_counts）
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
        const depth = Math.max(1, Math.min(3, Number(qs.get("depth") || 1)));
        const childLim = Math.max(1, Math.min(50, Number(qs.get("child_limit") || 20)));
        const tree = snap.disk.tree;
        if (domId !== (snap.disk.domain_id || "@shared") || !tree) {
          return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({domain_id: domId, node: {name: "全盘", kind: "root", b: 0}, children: [], descendants: {}, total: 0, offset: 0, remaining_count: 0})});
        }
        const nid = qs.get("node_id") || tree.root;
        const ch = (tree.children[nid] || []).slice().sort((a, b) => (b.b || 0) - (a.b || 0));
        const descendants = {};
        let lvl = ch;
        for (let d = 1; d < depth; d++) {
          const next = [];
          for (const p of lvl) {
            const kids = (tree.children[p.node_id] || []).slice().sort((a, b) => (b.b || 0) - (a.b || 0));
            if (kids.length) {
              const batch = kids.slice(0, childLim);
              descendants[p.node_id] = {children: batch, total: kids.length, remaining_count: Math.max(0, kids.length - batch.length)};
              next.push(...batch);
            }
          }
          lvl = next;
        }
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({domain_id: domId, node: tree.nodes[nid], children: ch, ...(depth > 1 ? {descendants} : {}), total: ch.length, offset: 0, remaining_count: 0})});
      }
      if (u.includes("api/disk/public")) {
        const qs = new URL(u, "http://127.0.0.1/").searchParams;
        const domId = qs.get("domain") || snap.disk.domain_id || "@shared";
        const rs = domId === (snap.disk.domain_id || "@shared") ? (snap.disk.public_resources || []) : [];
        const cc = {datasets: 0, weights: 0, envs: 0};
        for (const r of rs) if (r.category in cc) cc[r.category]++;
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({rc: 0, data: {domains: snap.disk.domains || [], policy: "协作读写、直接新建不覆写", coverage_note: "仅统计近 90 天已登记任务的显式引用，不含代码硬编码与 SSH 直接读取。", partial: false, category_counts: cc, resources: rs, total: rs.length, offset: 0, remaining_count: 0}})});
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

  ta("overview", "存储页 v2 公共资源分区画廊（1A）：数据集/权重独立卡片网格、环境微卡、待清理置顶与超 8 项折叠（无复制按钮）", async () => {
    const {C, flush} = mkDiskCtx(OV, {fetch: mkDiskFetch(OV)});
    page(C, "#/disk");
    await flush();
    const h = page(C, "#/disk");
    clean(h, "存储页 v2 公共资源画廊");
    const pubStart = h.indexOf('data-stg-pub="1"');
    const tmStart = h.indexOf('data-stg-tm="1"');
    ok(pubStart >= 0 && tmStart > pubStart, "应渲染独立公共资源分区画廊");
    const pubHtml = h.slice(pubStart, tmStart);

    // 严禁「复制引用」按钮与混排旧表格
    ok(!/复制引用|data-copy=/.test(pubHtml), "公共资源画廊严禁出现一键复制引用按钮");
    ok(!pubHtml.includes("stg-pub-tbl"), "公共资源应改用分区卡片画廊，不再渲染旧混排表");
    ok(!pubHtml.includes(".vscode-server") && !pubHtml.includes("labmon/hosts"), "系统杂项不得混入公共资源画廊");
    // 数据集、模型权重、公共环境三区顺序独立展示
    const iDs = pubHtml.indexOf('data-stg-pub-sec="datasets"');
    const iWt = pubHtml.indexOf('data-stg-pub-sec="weights"');
    const iEnv = pubHtml.indexOf('data-stg-pub-sec="envs"');
    ok(iDs >= 0 && iWt > iDs && iEnv > iWt, "公共资源应按 数据集 → 模型权重 → 公共环境 独立分区");
    has(pubHtml, 'class="stg-pub-grid"');
    has(pubHtml, 'class="stg-env-flow"');
    has(pubHtml, 'data-stg-pfilter="all"');
    has(pubHtml, 'data-stg-pfilter="cleanup"');
    has(pubHtml, 'data-stg-pfilter="active"');
    has(pubHtml, "不含代码硬编码与 SSH 直接读取");
    has(pubHtml, "待清理 · 剩 12 天");
    has(pubHtml, "活跃 2 · 90天 5");
    // 卡片内不再重复贴分类徽章，管理员操作收进轻量 ⋯ 按钮
    ok(!pubHtml.includes('class="badge b-pub tag-sm">数据集</span>'), "独立分区卡片内不应重复贴分类徽章");
    has(pubHtml, 'class="stg-act-btn');

    // 切到待清理筛选仅保留待清理项
    run(C, 'STG_PUB_FILTER = "cleanup";');
    const hCl = page(C, "#/disk");
    const pubCl = hCl.slice(hCl.indexOf('data-stg-pub="1"'), hCl.indexOf('data-stg-tm="1"'));
    has(pubCl, "imagenet");
    ok(!pubCl.includes("llama-8b") && !pubCl.includes("pt24"), "切到待清理筛选后不应显示未标记资源");
    run(C, 'STG_PUB_FILTER = "all";');

    // 超 8 项折叠展开 + 搜索命中自动展开 + 待清理置顶
    const S12 = clone(OV);
    S12.disk.public_resources = Array.from({length: 11}, (_, i) => ({
      node_id: `w_${i}`, name: `model-${i}`, kind: "resource", category: "weights", relative_path: `weights/model-${i}`,
      path: `$LABMON_PUBLIC/weights/model-${i}`, domain_id: "@shared", b: (20 - i) * 1e9, n: 10, m: NOW - 3600,
      t: NOW - 60, cold: 0, d24: 0, d7: 0, pending: 0, has_children: false, coverage: "complete",
      active_refs: i === 0 ? 1 : 0, recent_refs: i === 0 ? 2 : 0, last_ref_at: NOW - 300, ref_projects: [], ref_users: [],
      coverage_note: "仅统计显式引用",
      cleanup: i === 10 ? {reason: "已废弃", retain_until: NOW + 5 * 86400, remaining_days: 5} : null,
    }));
    const {C: C12, flush: fl12} = mkDiskCtx(S12, {fetch: mkDiskFetch(S12)});
    page(C12, "#/disk");
    await fl12();
    const h12 = page(C12, "#/disk");
    has(h12, "展开其余 3 个模型权重 ↓");
    ok(h12.indexOf("model-10") >= 0 && h12.indexOf("model-10") < h12.indexOf("model-0"), "待清理项应排在分区最前面防折叠隐藏");
    ok(!h12.includes("model-9"), "默认最多显示 8 项，第 10 项应被折叠");
    run(C12, 'STG_PUB_Q = "model-9";');
    has(page(C12, "#/disk"), "model-9", "搜索关键词应自动展开命中项");
    run(C12, 'STG_PUB_Q = ""; STG_PUB_EXP.weights = true;');
    has(page(C12, "#/disk"), "收起 ↑");

    // 管理员打开待清理标记弹窗：.seg 天数（7/14/21/30，默认 14）、零原生 <select>、明确不自动删文件
    run(C, 'STG_CLEAN_DRAFT = {key: "@shared:weights/llama-8b", dom: "@shared", rel: "weights/llama-8b", marked: false, reason: "", days: 14, replacement: "", busy: false, err: null};');
    const hPop = page(C, "#/disk");
    clean(hPop, "存储页 v2 待清理缓冲弹窗");
    has(hPop, 'data-stg-clean-pop="1"');
    has(hPop, 'data-stg-clean="days" data-v="7"');
    has(hPop, 'data-stg-clean="days" data-v="14"');
    has(hPop, 'data-stg-clean="days" data-v="21"');
    has(hPop, 'data-stg-clean="days" data-v="30"');
    has(hPop, "看板不自动删除任何文件");
    ok(!/<select\b/i.test(hPop), "待清理弹窗严禁使用原生 <select>");
  });

  ta("overview", "存储页 v2 SpaceSniffer 嵌套树图与左右联动工作区（2A + 3A）：点击保留原结构、原地展开、双击放大、宽表切换与柔和样式", async () => {
    const calls = [];
    const {C, flush} = mkDiskCtx(OV, {fetch: mkDiskFetch(OV, {onCall: u => calls.push(u)})});
    // 唯一事实源：前端绝不保留第二套构树或旧独立杂项折叠
    ok(run(C, 'typeof diskLocalTreeFallback === "undefined" && typeof diskCoverageStats === "undefined" && typeof diskMiscFold === "undefined"'),
      "前端不得保留 diskLocalTreeFallback、diskCoverageStats 或已废弃的 diskMiscFold");
    // 字节守恒 + 无 NaN/Infinity + 小块合并
    const layoutRes = run(C, `(() => {
      const items = Array.from({length: 25}, (_, i) => ({node_id: "n" + i, name: "dir-" + i, b: i < 4 ? (100 - i * 10) * GIB : 0.2 * GIB}));
      const res = squarifyTreemap(items, 0, 0, 740, 420, {maxItems: 10, minFrac: 0.015});
      const sumBytes = res.rects.reduce((a, r) => a + r.b, 0);
      const sumArea = res.rects.reduce((a, r) => a + r.w * r.h, 0);
      const finite = res.rects.every(r => [r.x, r.y, r.w, r.h].every(v => Number.isFinite(v) && v >= -1e-6));
      const hasMore = res.rects.some(r => r.is_more && /^其余 \\d+ 项$/.test(r.name));
      return {sumBytes, total: res.total, sumArea, expectedArea: 740 * 420, finite, hasMore, count: res.rects.length};
    })()`);
    ok(Math.abs(layoutRes.sumBytes - layoutRes.total) < 1, "Treemap 字节守恒失败：" + JSON.stringify(layoutRes));
    ok(Math.abs(layoutRes.sumArea - layoutRes.expectedArea) < 1, "Treemap 面积守恒失败：" + JSON.stringify(layoutRes));
    ok(layoutRes.finite, "Treemap 存在 NaN/Infinity/负坐标");
    ok(layoutRes.hasMore, "大量小块应自动合并为「其余 N 项」");

    page(C, "#/disk");
    await flush();
    ok(calls.some(u => u.includes("api/disk/tree") && u.includes("depth=2")), "默认应向 /api/disk/tree 请求 depth=2");
    const h = page(C, "#/disk");
    clean(h, "存储页 v2 SpaceSniffer 工作区");
    has(h, 'class="stg-ws-grid"');
    has(h, 'class="tm-svg tm-svg-dsk"');
    has(h, 'class="tm-svg tm-svg-mob"');
    has(h, 'class="tm-box tm-l1-box', "默认 depth=2 应渲染带标题头的 L1 嵌套外框");
    has(h, 'class="tm-box-hd"', "L1 嵌套外框应带顶部标题条");
    has(h, 'class="tm-cell tm-l2', "L1 外框内部应直接嵌套渲染 L2 子目录块");
    ok(!h.includes('preserveAspectRatio="none"'), "Treemap SVG 禁止 stretch");
    has(h, 'data-stg-tdepth="1"');
    has(h, 'data-stg-tdepth="2"');
    has(h, 'data-stg-tdepth="3"');
    has(h, 'data-stg-tmode="owner"');
    has(h, 'data-stg-tmode="cold"');
    has(h, 'data-stg-tmode="d7"');
    has(h, 'data-stg-tview="split"');
    has(h, 'data-stg-tview="map"');
    has(h, 'data-stg-tview="table"');
    has(h, 'data-stg-tree-pane="1"');
    has(h, 'data-tm-hl="owner:OWNER"');

    // 单击外框 OWNER：保留全盘所有外框原结构不跳全屏，高对比聚焦并在右表原地展开子目录
    const rootKids = OV.disk.tree.children[OV.disk.tree.root] || [];
    const ownerNode = rootKids.find(c => c.name === "OWNER");
    const miscNode = rootKids.find(c => c.kind === "misc");
    ok(!!ownerNode && !!miscNode, "OWNER 与 misc 节点应存在于服务端目录树中");
    run(C, `diskSelectTreeNode(${JSON.stringify(ownerNode.node_id)}, "@shared", {hasSub: true});`);
    const hSel = page(C, "#/disk");
    clean(hSel, "存储页 v2 单击聚焦保留原结构");
    ok(run(C, "STG_TM_ZOOM.length === 0"), "单击外框严禁整画布跳全屏局部放大");
    has(hSel, 'class="tm-svg tm-svg-dsk has-sel"');
    has(hSel, 'is-sel"');
    has(hSel, 'is-dim"');
    has(hSel, `data-tm-zoom="${ownerNode.node_id}"`, "选中外框标题栏应浮现局部放大按钮 ⤢");
    has(hSel, "ME", "单击 OWNER 后全盘其他外框（如 ME）仍保留原结构");
    has(hSel, "stg-tr-sub", "右侧树表应原地展开 OWNER 的子目录行");

    // 方案 3A：系统与未归属（misc）收归空间分布外框与树表末行，原地展开可见 .vscode-server
    run(C, `diskToggleTreeNode(${JSON.stringify(miscNode.node_id)}, "@shared");`);
    await flush();
    const hMisc = page(C, "#/disk");
    has(hMisc, "系统与未归属");
    has(hMisc, ".vscode-server");

    // 主动局部放大（双击或点 ⤢）才进入局部特写并出现「← 回到全盘」面包屑
    run(C, `diskZoomToNode(${JSON.stringify(ownerNode.node_id)}, "OWNER", "person", "@shared");`);
    await flush();
    const hZoom = page(C, "#/disk");
    clean(hZoom, "存储页 v2 局部放大");
    has(hZoom, "← 回到全盘");
    has(hZoom, 'data-tm-crumb="-1"');
    has(hZoom, ">OWNER</span>");
    run(C, "STG_TM_ZOOM = []; STG_TM_SEL = '';");

    // 深度 3 层、90天未改 / 7天增长 着色及 宽表 视图切换
    run(C, 'STG_TM_DEPTH = 3;');
    page(C, "#/disk");
    await flush();
    ok(calls.some(u => u.includes("api/disk/tree") && u.includes("depth=3")), "切到 3 层应请求 depth=3");
    run(C, 'STG_TM_MODE = "cold";');
    has(page(C, "#/disk"), "≥75% 90天未改");
    run(C, 'STG_TM_MODE = "d7";');
    has(page(C, "#/disk"), "≥200 GiB");
    run(C, 'STG_TM_VIEW = "table";');
    const hTbl = page(C, "#/disk");
    has(hTbl, '<table class="dkp">');
    has(hTbl, "近 30 天");

    // 视觉降噪与柔和双主题 CSS 契约：彻底删除 .tm-lbl 白字与 text-shadow，且窄屏响应用单列卡片 + 精简 1 层图
    const css = require("fs").readFileSync(require("path").join(process.cwd(), "labmon", "overview.css"), "utf8");
    const tmLblRule = css.slice(css.indexOf(".tm-lbl {"), css.indexOf(".tm-lbl {") + 140);
    ok(!tmLblRule.includes("#ffffff") && !tmLblRule.includes("text-shadow"), "Treemap 文字必须彻底删除纯白字与 text-shadow");
    has(css, "--res-ds:", "应定义公共资源数据集区分色");
    has(css, "--res-wt:", "应定义公共资源权重区分色");
    has(css, ".tm-svg-mob { display: block; }", "窄屏应切换精简 1 层移动端 Treemap SVG");
    has(css, ".stg-pub-grid { grid-template-columns: minmax(0, 1fr); }", "窄屏公共资源网格应为单列紧凑卡无横滑");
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
    ok(run(C2, 'STG_PUB_CACHE.get("@shared").data.resources.length === 120 && diskTreeCacheGet("@shared", "", STG_TM_DEPTH).data.children.length === 120'), "续载后应合并为 120 项");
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
    has(dHtml, 'data-ced="public-policy" data-v="auto_append"');
    has(dHtml, 'data-ced="public-policy" data-v="submit"');
    has(dHtml, 'data-ced="public-policy" data-v="owner_only"');
    const iAuto = dHtml.indexOf('data-v="auto_append"');
    const iSub = dHtml.indexOf('data-v="submit"');
    const iOwn = dHtml.indexOf('data-v="owner_only"');
    ok(iAuto >= 0 && iAuto < iSub && iSub < iOwn, "策略分段开关顺序应为 自动追加 / 审核发布 / 仅池主");
    has(dHtml, "datasets/orbit-v2");
    has(dHtml, "datasets/ready-v1");
    has(dHtml, "weights/halo-7b");
    has(dHtml, "待审核");
    has(dHtml, "已批准 · 待发");
    has(dHtml, "批准");
    has(dHtml, "拒绝");
    has(dHtml, "点「批准」后由在线供给端自动发布");
    ok(!dHtml.includes("labmon colab drive publish colab:boss"), "供给端在线且就绪时不应提示本机 publish 命令");
    const pubRowOf = (html, res) => (html.split('<div class="colab-pub-row" ').find(s => s.startsWith(`data-colab-pub-sub="${res}"`)) || "").split("</section>")[0];
    const readyRow = pubRowOf(dHtml, "datasets/ready-v1");
    ok(readyRow.includes('data-ced="pub-reject"') && !readyRow.includes('data-ced="pub-approve"'), "approved 条目应仅展示拒绝按钮");
    ok(!/<select\b/i.test(dHtml), "Colab 公共策略严禁使用原生 <select>");

    // 供给端离线或未就绪时才显示本机 publish 命令兜底；缺省策略回退为 auto_append
    run(C, '(() => { const p = D.colab_pools.find(x => x.pool_id === "colab:boss"); p.drive_public_ready = false; delete p.public_policy; })()');
    const offHtml = drw(C, "#/colab/edit/colab%3Aboss");
    has(offHtml, 'class="on" data-ced="public-policy" data-v="auto_append"');
    has(offHtml, "labmon colab drive publish colab:boss");
    run(C, '(() => { const p = D.colab_pools.find(x => x.pool_id === "colab:boss"); p.drive_public_ready = true; p.public_policy = "submit"; })()');

    // 一键批准发送 {action: "approve", user, resource}，同轮乐观变为已批准 · 待发，新快照抵达后清除覆盖
    await run(C, 'colabEditAct("pub-approve", {u: "amy", res: "datasets/orbit-v2"})');
    const apvReq = sent.find(r => r.url.endsWith("/public") && r.body?.action === "approve");
    ok(apvReq && JSON.stringify(apvReq.body) === JSON.stringify({action: "approve", user: "amy", resource: "datasets/orbit-v2"}),
      `一键批准请求体不符：${JSON.stringify(apvReq)}`);
    const afterApv = drw(C, "#/colab/edit/colab%3Aboss");
    const orbitRow = pubRowOf(afterApv, "datasets/orbit-v2");
    has(orbitRow, "已批准 · 待发");
    ok(!orbitRow.includes('data-ced="pub-approve"'), "乐观批准后应隐藏批准按钮");

    // 管理员（非池主，#1750 PR-1/PR-2）：无池管理权，不得切换公共策略、批准/拒绝或看到 publish 命令
    const admMe = {name: "admin1", role: "admin", admin: true, ops: true, write: true, account: true, own: [], hosts: [], scopes: ["read", "project", "admin"], entry: "lan"};
    const admCtx = mkCtx(ovSrc, SC, {hash: "#/colab", filename: "overview.js", me: admMe, fetch: fetchStub});
    run(admCtx, 'poll = () => {}; D.colab_pools.find(x => x.pool_id === "colab:boss").is_owner = false;');
    const admHtml = drw(admCtx, "#/colab/edit/colab%3Aboss");
    ok(!admHtml.includes('data-ced="public-policy"'), "管理员非池主不得看到公共策略写控件");
    ok(!admHtml.includes('data-ced="pub-approve"') && !admHtml.includes('data-ced="pub-reject"'), "管理员非池主不得看到批准/拒绝按钮");
    ok(!admHtml.includes("labmon colab drive publish"), "非池主不得看到本机 publish 命令提示");

    // 切换策略严格仅发送 {"public_policy": "auto_append"}，且轮询变化后自动清除乐观覆盖
    await run(C, 'colabEditAct("public-policy", {v: "auto_append"})');
    const polReq = sent.find(r => r.url.includes("/public-policy"));
    ok(polReq && JSON.stringify(polReq.body) === JSON.stringify({public_policy: "auto_append"}),
      `切换公共策略应仅发送 {public_policy}，实际：${JSON.stringify(polReq)}`);
    run(C, 'D.colab_pools.find(x => x.pool_id === "colab:boss").public_policy = "owner_only";');
    const ownOnlyHtml = drw(C, "#/colab/edit/colab%3Aboss");
    has(ownOnlyHtml, 'class="on" data-ced="public-policy" data-v="owner_only"');
    ok(!ownOnlyHtml.includes("labmon colab drive publish"), "owner_only 模式不展示发布命令提示");
    run(C, 'D.colab_pools.find(x => x.pool_id === "colab:boss").public_policy = "submit";');

    // 拒绝投放后：同签名快照临时隐藏，轮询返回新列表后自动解除 publicDrop 与 publicApprove 冻结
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
    ok(run(C, "CED.publicDrop === null && CED.publicApprove === null"), "轮询返回新列表后必须清除 publicDrop 与 publicApprove 防止永久冻结");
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

  ta("overview", "PR #1477 R1 P2 回归：展开截断节点优先采用独立完整缓存 + 嵌套树图（2/3层）保留未加载占位面积与真实占父比例", async () => {
    const G = 2 ** 30;
    const S = clone(OV);
    const l2Kids = Array.from({length: 40}, (_, i) => ({
      node_id: `l2_${i}`, name: `exp-${String(i).padStart(2, "0")}`, kind: "directory",
      b: 10 * G, n: 10, m: NOW - 600, t: NOW - 60, cold: 0, d24: 0, d7: 0, pending: 0,
      has_children: i === 0, coverage: "complete",
    }));
    const l3Kids = Array.from({length: 30}, (_, i) => ({
      node_id: `l3_${i}`, name: `sub-${String(i).padStart(2, "0")}`, kind: "directory",
      b: (10 / 30) * G, n: 2, m: NOW - 600, t: NOW - 60, cold: 0, d24: 0, d7: 0, pending: 0,
      has_children: false, coverage: "complete",
    }));
    const ownerId = "p_owner_40";
    const bigTree = {
      root: "root_40",
      nodes: {
        root_40: {node_id: "root_40", name: "全盘", kind: "root", b: 400 * G, has_children: true},
        [ownerId]: {node_id: ownerId, name: "OWNER", kind: "person", b: 400 * G, has_children: true},
        ...Object.fromEntries(l2Kids.map(c => [c.node_id, c])),
        ...Object.fromEntries(l3Kids.map(c => [c.node_id, c])),
      },
      children: {
        root_40: [{node_id: ownerId, name: "OWNER", kind: "person", b: 400 * G, has_children: true}],
        [ownerId]: l2Kids,
        l2_0: l3Kids,
      },
    };
    S.disk.tree = bigTree;
    const {C, flush} = mkDiskCtx(S, {fetch: mkDiskFetch(S)});
    page(C, "#/disk");
    await flush();

    // 1. 截断态（depth=2 仅返回前 20 项，remaining_count=20）：嵌套树图应保留「未加载 20 项」200 GiB 占位块，且子块占比按 400 GiB 计算为 2.5%（绝不虚高为 5.0%）
    const hTrunc = page(C, "#/disk");
    clean(hTrunc, "PR #1477 R1 截断态嵌套树图");
    has(hTrunc, "未加载 20 项", "截断子层应在嵌套树图中渲染未加载占位块保留剩余面积");
    has(hTrunc, "占比 2.5%", "40×10 GiB 父节点 400 GiB 截断为 20 项后，单个 10 GiB 子块占父比例应为 2.5%");
    ok(!hTrunc.includes("占比 5.0%"), "截断子层不得丢弃未加载字节导致可见子块占比虚高翻倍为 5.0%");

    // 2. 点击展开 OWNER：触发加载独立缓存拿到完整 40 项，树表与嵌套树图应优先消费独立完整缓存（展示完整 40 项，含 exp-39，且不再残留截断占位）
    run(C, `diskToggleTreeNode(${JSON.stringify(ownerId)}, "@shared");`);
    await flush();
    const hFull = page(C, "#/disk");
    clean(hFull, "PR #1477 R1 展开后完整缓存");
    const subRows = hFull.match(/data-tm-row="l2_\d+"/g) || [];
    ok(subRows.length === 40, `展开后应优先使用独立完整缓存展示全部 40 个子项，实际：${subRows.length}`);
    has(hFull, "exp-39", "独立完整缓存中的第 40 项 exp-39 应展示在树表中");
    ok(!hFull.includes("未加载 20 项"), "拿到完整 40 项缓存后嵌套树图不应再显示未加载 20 项占位");

    // 3. 切到 depth=3（第 3 层 l2_0 下有 30 项被 child_limit=20 截断为 20 项）：L3 同样保留未加载 10 项占位与真实占父比例（1/30 ≈ 3.3%，而非 1/20 = 5.0%）
    const S3 = clone(S);
    const {C: C3, flush: fl3} = mkDiskCtx(S3, {fetch: mkDiskFetch(S3)});
    run(C3, `STG_TM_DEPTH = 3; STG_TM_ZOOM = [{node_id: ${JSON.stringify(ownerId)}, name: "OWNER", kind: "person"}];`);
    page(C3, "#/disk");
    await fl3();
    const hL3 = page(C3, "#/disk");
    clean(hL3, "PR #1477 R1 L3 截断守恒");
    has(hL3, "未加载 10 项", "L3 截断子层同样应渲染未加载占位块");
    has(hL3, "占比 3.3%", "L3 子块占父比例应按真实父体积计算（1/30 ≈ 3.3%）");
    ok(!hL3.includes("占比 5.0%"), "L3 截断子层不得虚高为 5.0%");
  });
};
