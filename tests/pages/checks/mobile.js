// 移动端防溢出与首屏优先级布局回归（#354）检查。
"use strict";

module.exports = function register(ctx) {
  const {ok, t, text, clean, has, clone, pgSrc, ovHtml, pgHtml, lgHtml, OV, OVE, OVS, PJ, PJE, RR, RRE, EVN, EVE, NOW, mkCtx, run, ovCtx, pjCtx, el, app, drw, page, O, P} = ctx;

  /* ---------- 移动端防溢出与首屏优先级布局回归（#354） ---------- */
  // 检查一段渲染出的 HTML 里所有 <table 均位于 .scroll 容器内，防止裸表格在窄屏下撑爆视口
  function assertAllTablesInScroll(html, label) {
    let pos = 0, n = 0;
    while (true) {
      const i = html.indexOf("<table", pos);
      if (i < 0) break;
      n++;
      const before = html.slice(Math.max(0, i - 160), i);
      ok(/class="[^"]*\bscroll\b[^"]*"[^>]*>\s*$/.test(before), `${label} 第 ${n} 个 <table> 未包裹在 .scroll 容器内：${before.slice(-80)}`);
      pos = i + 6;
    }
    return n;
  }

  t("mobile", "#354 全局防整页横向滚动、.rchip 截断、抽屉/浮层触控与变量修复", () => {
    has(ovHtml, "overflow-x: clip;", "overview.html 须用 overflow-x: clip 防整页横滑");
    has(pgHtml, "overflow-x: clip;", "page.html 须用 overflow-x: clip 防整页横滑");
    has(lgHtml, "overflow-x: clip;", "login.html 须用 overflow-x: clip 防整页横滑");
    ok(/\.rchip\s*\{[^}]*max-width:\s*100%[^}]*text-overflow:\s*ellipsis/.test(ovHtml), ".rchip 须限制最大宽度并省略，防长名撑爆记录与抽屉");
    ok(!ovHtml.includes("var(--border)"), "overview.html 不应引用未定义变量 var(--border)");
    ok(/\.db\s*\{[^}]*overflow-x:\s*hidden/.test(ovHtml), "抽屉正文 .db 须禁用横向溢出");
    ok(/#drw \.pane\s*\{[^}]*max-width:\s*100vw/.test(ovHtml), "窄屏抽屉须限制 max-width: 100vw");
    ok(/\.pop-b \.btn\s*\{[^}]*min-height:\s*36px/.test(ovHtml), "窄屏浮窗按钮触控高度应 ≥ 36px");
    ok(/\.dft \.btn\s*\{[^}]*min-height:\s*36px/.test(ovHtml), "窄屏抽屉底栏按钮触控高度应 ≥ 36px");
    ok(/#tlbar\s*\{[^}]*flex-wrap:\s*wrap/.test(ovHtml), "overview.html #tlbar 须支持折行");
    ok(/#tlbar\s*\{[^}]*flex-wrap:\s*wrap/.test(pgHtml), "page.html #tlbar 须支持折行");
    ok(/input:not\(\[type=checkbox\]\):not\(\[type=radio\]\),\s*select,\s*textarea\s*\{\s*font-size:\s*16px/.test(ovHtml), "窄屏表单输入控件应统一为 16px 防 iOS 放大");
    ok(/@media\s*\(pointer:\s*coarse\)[\s\S]*\.btn\.mini-btn[\s\S]*min-height:\s*32px/.test(ovHtml), "触屏下 .btn.mini-btn 应保证 ≥32px 触控热区");
    ok(/@media\s*\(pointer:\s*coarse\)[\s\S]*\.htip-btn[\s\S]*min-width:\s*32px/.test(ovHtml), "触屏下 .htip-btn 应保证 ≥32px 触控热区");
    ok(/@media\s*\(max-width:\s*600px\)[\s\S]*input\s*\{\s*font-size:\s*16px/.test(lgHtml), "登录页窄屏输入框应为 16px");
  });

  t("mobile", "#354 & #404 & #789 核心表格窄屏免横滑卡片化、总览紧凑主机条与移动端防按压错误底纹", () => {
    for (const cls of [".schtbl", ".jobtbl", ".waittbl", ".donetbl", ".ovrtbl"]) {
      has(ovHtml, cls, `overview.html 缺少响应式表格样式 ${cls}`);
    }
    ok(!ovHtml.includes(".projtbl") && !ovHtml.includes(".pooltbl"), "overview.html 应已清理废弃的 .projtbl / .pooltbl 死样式（#789）");
    has(ovHtml, ".hwall", "overview.html 缺少总览主机卡片墙 .hwall");
    has(ovHtml, ".hrows", "overview.html 缺少总览紧凑主机列表 .hrows");
    has(ovHtml, ".prows", "overview.html 缺少总览项目与调度融合列表 .prows");
    has(ovHtml, ".hc {", "overview.html 缺少总览主机卡片 .hc");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.hc:has\(\.hc-main\[data-go\]:hover\)/.test(ovHtml), ".hc 悬停高亮须限定在 @media (hover: hover) and (pointer: fine) 防止触屏粘滞高亮");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.prow:hover,\s*\.hrow-main:hover/.test(ovHtml), ".prow / .hrow-main 悬停须限定在精确指针媒体查询内");
    ok(!/\n\.hc:hover\b/.test(ovHtml), ".hc:hover 不得暴露在无媒体查询保护的顶层");
    ok(/@media\s*\(max-width:\s*860px\)[\s\S]*?\.hc-acts\s*>\s*\.btn[^}]*width:\s*auto/.test(ovHtml), "窄屏主机卡独立操作区按钮须固定 width: auto，不得拉成整行防误触");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{\s*tr\.link:hover td/.test(ovHtml), "tr.link:hover td 须限定在 @media (hover: hover) and (pointer: fine) 防止手机端按压拼图底纹");
    ok(!/\ntr\.link:hover td/.test(ovHtml), "tr.link:hover td 不得暴露在无媒体查询保护的顶层");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{\s*\.fc:hover/.test(ovHtml), ".fc:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.btn:hover:not\(:disabled\)/.test(ovHtml), ".btn:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{\s*\.rtab:hover/.test(ovHtml), ".rtab:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/a,\s*button,\s*summary,[^}]*-webkit-tap-highlight-color:\s*transparent/.test(ovHtml), "全站可交互元素须统一设置 -webkit-tap-highlight-color: transparent");
    ok(!ovHtml.includes(".phstbl") && !ovHtml.includes(".plistbl"), "overview.html 应已清理旧 .phstbl / .plistbl 表格死样式");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.prc\[data-go\]:hover/.test(ovHtml), ".prc[data-go]:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(/@media\s*\(hover:\s*hover\)\s*and\s*\(pointer:\s*fine\)\s*\{[\s\S]*?\.pslot:hover/.test(ovHtml), ".pslot:hover 须限定在 @media (hover: hover) and (pointer: fine)");
    ok(!/\n\.prc\[data-go\]:hover\b/.test(ovHtml) && !/\n\.pslot:hover\b/.test(ovHtml), ".prc / .pslot 的 :hover 不得暴露在顶层");
    ok(/\.hc\s*\{[^}]*-webkit-tap-highlight-color:\s*transparent/.test(ovHtml), ".hc 须设置 -webkit-tap-highlight-color: transparent");
    ok(/tr\.link\s*\{[^}]*-webkit-tap-highlight-color:\s*transparent/.test(ovHtml), "tr.link 须设置 -webkit-tap-highlight-color: transparent");
    ok(/\.dku\.wdt tr\s*\{\s*grid-template-columns:\s*repeat\(3,\s*minmax\(0,\s*1fr\)\)/.test(ovHtml), "独立主机工作盘表应匹配 3 列网格");
    has(pgHtml, ".jdet", "page.html 缺少任务明细窄屏响应式类 .jdet");
    ok(!pgHtml.includes('style="max-width:260px"'), "page.html 产物路径不应写死内联 max-width:260px");

    // 正常与恶意快照：所有渲染出的表格均包裹在 .scroll 内，且总览主机紧凑条与主机页卡片墙区分正常与异常 worker
    const OE = ovCtx(OVE, RRE);
    const OS = ovCtx(OVS, RR);
    for (const [label, ctx, routes] of [
      ["normal", O, ["#/", "#/hosts", "#/hosts/scm", "#/hosts/custom", "#/hosts/colab", "#/host/srv-a", "#/pool", "#/disk", "#/people"]],
      ["evil", OE, ["#/", "#/hosts", "#/hosts/scm", "#/hosts/custom", "#/hosts/colab", "#/host/srv-a", "#/pool", "#/disk", "#/people"]],
      ["sparse", OS, ["#/", "#/hosts", "#/hosts/custom", "#/host/srv-old", "#/host/srv-c"]],
    ]) {
      for (const r of routes) {
        const h = page(ctx, r);
        clean(h, `mobile ${label} ${r}`);
        assertAllTablesInScroll(h, `${label} ${r}`);
      }
    }
    const hNorm = page(O, "#/");
    has(hNorm, '<div class="hrows">', "首页主机区默认应渲染高密度紧凑列表 .hrows");
    has(hNorm, 'class="hrow"', "首页主机默认应渲染 .hrow 紧凑行");
    has(hNorm, 'class="hrow-main"', "紧凑主机行点击区应为独立 .hrow-main");
    has(hNorm, 'class="bar xs hrow-bar"', "总览主机紧凑行应使用 4px 极细水平显存微条");
    has(hNorm, '<div class="prows">', "首页项目与调度融合卡应渲染 .prows");
    const hHosts = page(O, "#/hosts");
    has(hHosts, '<div class="hwall">', "全部主机页应渲染响应式卡片墙 .hwall");
    has(hHosts, 'class="hc"', "全部主机页应渲染 .hc 卡片");
    has(hHosts, 'class="hc-main"', "统一主机卡点击区应为独立 .hc-main");
    ok(!hHosts.includes('class="hc-mk"'), "主机资源尾行应采用纯等宽数字行，不再堆叠多余进度条");
    const hSparse = page(OS, "#/");
    has(hSparse, 'class="hrow off"', "离线或异常 worker 主机在紧凑模式下应标记 .hrow.off");
    has(hSparse, ">掉线</span>", "离线或异常 worker 主机应显示统一状态词「掉线」");
    has(hSparse, "worker 不在", "异常 worker 主机应保留具体原因说明");
    const hSparseHosts = page(OS, "#/hosts");
    has(hSparseHosts, 'class="hc off"', "离线或异常 worker 主机在全部主机页应标记 .hc.off");
    const hHost = page(O, "#/host/srv-a");
    has(hHost, 'class="jobtbl no-host"', "主机页运行中任务表应带 no-host");
    has(hHost, 'class="waittbl no-host"', "主机页等待表应带 no-host");

    // 独立主机工作盘明细表应带 dku wdt 与 /<wbr>
    const wdHtml = run(O, `workDiskBlock({root:"/work",total:1e12,free:5e11,work_b:2e11,warn_gb:50,stop_gb:20,dirs:[{u:"projects/alpha/run1",b:1e10,d24:0,m:${NOW - 60}}]}, {id:"ext-1",standalone:true,worker_up:true,status:{}})`);
    has(wdHtml, '<table class="dku wdt">', "独立主机工作盘表应带 dku wdt");
    has(wdHtml, "projects/<wbr>alpha/<wbr>run1", "独立主机工作盘路径应支持 /<wbr> 断行");
    assertAllTablesInScroll(wdHtml, "workDiskBlock");

    // 项目页正常与恶意快照：任务明细表均在 .scroll 内且带 .jdet
    for (const [label, snap, ev] of [["project", PJ, EVN], ["project_evil", PJE, EVE]]) {
      const P = mkCtx(pgSrc, snap, {filename: "page.js"});
      run(P, `EV = ${JSON.stringify(ev)}; SS.set("jobsOpen", true); render();`);
      const ph = el(P, "app").innerHTML;
      clean(ph, `mobile ${label}`);
      has(ph, '<table class="jdet">', `${label} 任务明细表应带 .jdet`);
      assertAllTablesInScroll(ph, label);
    }
  });

  t("mobile", "#448/#775/#1121 手机端按角色精简底栏（管理员 4+更多、普通用户 3+更多）、项目浮层与可编辑底栏持久化及越权过滤", () => {
    const {ovSrc, OV, OVU, OVUP, ADMIN_ME, OWNER_ME, accCtx} = ctx;
    has(ovHtml, ".tb.tb-more", "overview.html 须为稍窄「更多」定义 .tb.tb-more");
    has(ovHtml, 'id="projpop"', "overview.html 须包含底栏多项目浮层容器 #projpop");

    // 1. 管理员默认 4 主 + 1 窄更多：总览 / 项目 / 主机 / 算力池 + 更多（#1121 去掉「我的」）
    const A = accCtx(OV, ADMIN_ME, "#/");
    page(A, "#/");
    const aBar = el(A, "tabbar").innerHTML;
    clean(aBar, "#448/#775/#1121 管理员手机底栏");
    for (const lbl of ["<span>总览</span>", "<span>项目</span>", "<span>主机</span>", "<span>算力池</span>", "<span>更多</span>"]) {
      has(aBar, lbl, `管理员默认底栏应包含 ${lbl}`);
    }
    ok(!aBar.includes("<span>我的</span>") && !aBar.includes("<span>共享盘</span>"), "管理员默认底栏不应包含「我的」或「共享盘」");
    has(aBar, 'class="tb tb-more"', "最右「更多」应使用稍窄样式 .tb-more");
    ok((aBar.match(/class="tb\b/g) || []).length === 5, "管理员默认底栏应为 4 主 + 1 更多共 5 格");

    // 2. 普通用户默认 3 主 + 1 窄更多：有池为 总览 / 项目 / 算力池 + 更多（去掉共享盘与我的），无池回退 总览 / 项目 / 主机 + 更多
    const UP = accCtx(OVUP, {...OWNER_ME, pools: ["pool"], pool_member: true}, "#/");
    page(UP, "#/");
    const upBar = el(UP, "tabbar").innerHTML;
    clean(upBar, "#1121 普通用户有池手机底栏");
    for (const lbl of ["<span>总览</span>", "<span>项目</span>", "<span>算力池</span>", "<span>更多</span>"]) {
      has(upBar, lbl, `普通用户有池默认底栏应包含 ${lbl}`);
    }
    ok(!upBar.includes("<span>共享盘</span>") && !upBar.includes("<span>我的</span>") && !upBar.includes("<span>主机</span>"),
      "普通用户有池默认底栏应仅 3+更多且去掉共享盘、我的与主机");
    ok((upBar.match(/class="tb\b/g) || []).length === 4, "普通用户有池默认底栏应为 3 主 + 1 更多共 4 格");
    const upMore = run(UP, "morePanel(route())");
    has(upMore, 'href="#/disk"', "普通用户「更多」快捷格应直达共享盘");
    has(upMore, 'href="#/me"', "普通用户「更多」底部账号行应直达我的账号");
    has(upMore, 'href="#/hosts"', "普通用户「更多」快捷格应直达主机");

    const U = accCtx(OVU, OWNER_ME, "#/");
    page(U, "#/");
    const uBar = el(U, "tabbar").innerHTML;
    clean(uBar, "#448/#775/#1121 普通用户无池手机底栏");
    for (const lbl of ["<span>总览</span>", "<span>项目</span>", "<span>主机</span>", "<span>更多</span>"]) {
      has(uBar, lbl, `普通用户无池默认底栏应回退包含 ${lbl}`);
    }
    ok(!uBar.includes("<span>共享盘</span>") && !uBar.includes("<span>我的</span>") && !uBar.includes("人员"),
      "普通用户无池默认底栏不得出现共享盘、我的与人员");
    ok((uBar.match(/class="tb\b/g) || []).length === 4, "普通用户无池默认底栏应为 3 主 + 1 更多共 4 格");

    // 3. 「项目」多项目浮层（管理员有 2 个项目，含底部 + 新项目）与单项目直达（普通用户有 1 个项目）
    run(A, `PROJ_POP = true; drawNav();`);
    const pp = el(A, "projpop").innerHTML;
    clean(pp, "#448 多项目浮层");
    has(pp, "选择项目"); has(pp, 'href="#/p/proj-a"'); has(pp, 'href="#/p/proj-b"'); has(pp, 'href="#/project/new"');
    ok(run(U, `tabbarCatalog(route()).find(x => x.id === "projects").href`) === "#/p/proj-a", "单可见项目时「项目」槽位应直达该项目");

    // 4. 编辑底栏：进入编辑态、增删（保留用户自定义换上共享盘）、满 4 提示、普通用户允许保持 3 项或增至 4 项、调序、持久化、恢复默认
    run(A, `tabbarEditAct("edit")`);
    const ed0 = el(A, "morep").innerHTML;
    clean(ed0, "#448 底栏编辑态");
    has(ed0, "编辑底栏"); has(ed0, "恢复默认"); has(ed0, "完成"); has(ed0, "固定");
    // 满 4 个时再加入应提示
    run(A, `tabbarEditAct("toggle", "disk")`);
    has(el(A, "morep").innerHTML, "底栏最多放 4 项");
    // 移出 pool，加入共享盘（disk），左移 disk 调序
    run(A, `tabbarEditAct("rm", "pool")`);
    run(A, `tabbarEditAct("toggle", "disk")`);
    run(A, `tabbarEditAct("left", "disk")`);
    const saved = run(A, `ST.get(tabbarKey(), null)`);
    ok(saved && saved.v === 2 && JSON.stringify(saved.ids) === JSON.stringify(["home", "projects", "disk", "hosts"]),
      "调序与增删结果应按 v:2 持久化进 ST：" + JSON.stringify(saved));
    has(el(A, "tabbar").innerHTML, "<span>存储</span>");
    // 恢复默认
    run(A, `tabbarEditAct("reset")`);
    ok(run(A, `ST.get(tabbarKey(), null)`) === null, "恢复默认应清除自定义槽位键");
    has(el(A, "tabbar").innerHTML, "<span>算力池</span>");
    // 普通用户默认 3 项时可直接加第 4 项，也可恢复默认回 3 项（不硬逼凑满 4 项）
    run(UP, `tabbarEditAct("edit"); tabbarEditAct("toggle", "disk")`);
    ok(JSON.stringify(run(UP, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "pool", "disk"]),
      "普通用户自定义器应支持从 3 项增至 4 项");
    run(UP, `tabbarEditAct("reset")`);
    ok(JSON.stringify(run(UP, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "pool"]),
      "普通用户恢复默认应还原 3 项 home/projects/pool");

    // 5. 存量旧版底栏（旧裸数组含共享盘与我的 / 旧 v:1 包装）一次性自动切至新默认并清除旧 key，随后用户再次自定义按 v:2 持久化
    run(UP, `ST.set(tabbarKey(), ["home", "projects", "disk", "me"])`);
    const upMigrated = run(UP, `tabbarSlots(route()).ids`);
    ok(JSON.stringify(upMigrated) === JSON.stringify(["home", "projects", "pool"]) && run(UP, `ST.get(tabbarKey(), null) === null`),
      "普通用户旧版 4 项含共享盘底栏应自动切回 3+更多新默认并清除旧 key：" + JSON.stringify(upMigrated));
    run(A, `ST.set(tabbarKey(), ["home", "projects", "hosts", "me"])`);
    const aMigrated = run(A, `tabbarSlots(route()).ids`);
    ok(JSON.stringify(aMigrated) === JSON.stringify(["home", "projects", "hosts", "pool"]) && run(A, `ST.get(tabbarKey(), null) === null`),
      "管理员旧版底栏应自动切回 4+更多新默认并清除旧 key：" + JSON.stringify(aMigrated));
    run(UP, `ST.set(tabbarKey(), {v: 1, ids: ["home", "disk"]})`);
    ok(JSON.stringify(run(UP, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "pool"]) && run(UP, `ST.get(tabbarKey(), null) === null`),
      "旧 v:1 底栏配置应自动切回新默认并清除旧 key");
    run(UP, `tabbarEditAct("toggle", "disk")`);
    ok(run(UP, `ST.get(tabbarKey(), null)?.v === 2`) && JSON.stringify(run(UP, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "pool", "disk"]),
      "切默认后用户再次自定义底栏应按 v:2 正常持久化");
    run(UP, `tabbarEditAct("reset")`);

    // 6. 越权/失效槽位自动过滤：普通用户若本地存了 people 与已删除项目，渲染时自动剔除；全失效则回退默认
    run(UP, `ST.set(tabbarKey(), {v: TABBAR_VER, ids: ["people", "p:deleted-proj", "host:gone"]})`);
    const uFallback = run(UP, `tabbarSlots(route()).ids`);
    ok(JSON.stringify(uFallback) === JSON.stringify(["home", "projects", "pool"]), "失效或越权槽位应自动过滤并回退角色默认：" + JSON.stringify(uFallback));

    // 6. #1377 回归：侧栏与底栏目录已移除具体主机展开列表，顶层 hosts 入口复用 navModel 状态
    const SLan = JSON.parse(JSON.stringify(OV));
    SLan.hosts[0].lan_off = true;
    SLan.hosts[0].worker_up = true;
    const ALan = accCtx(SLan, ADMIN_ME, "#/");
    ok(!run(ALan, `navModel(route()).secs.some(g => g.id === "host")`), "navModel.secs 不再包含具体主机分组");
    ok(!run(ALan, `tabbarCatalog(route()).some(x => x.id.startsWith("host:"))`), "tabbarCatalog 不再展开具体主机列表");
    const hostsTop = run(ALan, `navModel(route()).top.find(x => x.k === "hosts")`);
    const hostsCat = run(ALan, `tabbarCatalog(route()).find(x => x.id === "hosts")`);
    ok(hostsCat && hostsCat.sub === hostsTop.sub, `tabbarCatalog 顶层主机项应与 navModel 唯一一致`);

    // 7. Codex P2 回归：点击 #projpop 中项目链接后虽先重画清掉浮层，但仍须保留 fromBar=true 传给 nav(href, true)
    const {fire} = ctx;
    const AP = accCtx(OV, ADMIN_ME, "#/");
    page(AP, "#/");
    run(AP, `
      globalThis.__navCalls = [];
      const __origNav = nav;
      nav = (href, bar) => { globalThis.__navCalls.push([href, !!bar]); return __origNav(href, bar); };
      globalThis.__mkProjLink = href => {
        let detached = false;
        const a = {
          getAttribute: k => k === "href" ? href : null,
          closest: sel => {
            if (sel === "#projpop a") return detached ? null : a;
            if (sel === 'a[href^="#/"]') return a;
            if (sel.includes("#projpop")) return detached ? null : a;
            return null;
          },
        };
        const origDraw = drawNav;
        drawNav = (...args) => { detached = true; drawNav = origDraw; return origDraw(...args); };
        return a;
      };
      PROJ_POP = true;
    `);
    fire(AP, "click", run(AP, `__mkProjLink("#/p/proj-a")`));
    run(AP, `PROJ_POP = true;`);
    fire(AP, "click", run(AP, `__mkProjLink("#/p/proj-b")`));
    const navCalls = run(AP, `globalThis.__navCalls`);
    ok(JSON.stringify(navCalls) === JSON.stringify([["#/p/proj-a", true], ["#/p/proj-b", true]]), "点击 #projpop 链接须以 bar=true 调用 nav：" + JSON.stringify(navCalls));
  });
  /* ---------- 窄屏整页只有窗口一个竖向滚动容器（#660） ---------- */
  // 窄屏 CSS 里 #main 不限高（overflow 为 visible），滚的是窗口：换页滚回顶上、返回恢复位置都要作用在窗口上，不能写 #main.scrollTop
  t("mobile", "#660 窄屏换页滚回顶上作用在窗口上，宽屏仍是 #main", () => {
    const N = ovCtx(OV, RR, "#/");
    run(N, `getComputedStyle = () => ({overflowY: "visible"}); document.scrollingElement = document.createElement("html");
      document.scrollingElement.scrollTop = 1200; document.getElementById("main").scrollTop = 77;`);
    ok(run(N, `pageScroller() === document.scrollingElement`), "窄屏 pageScroller 应是窗口（document.scrollingElement）");
    run(N, `location.hash = "#/hosts/scm"; render(true)`);
    ok(run(N, `document.scrollingElement.scrollTop`) === 0, "窄屏换页后窗口应滚回顶上：" + run(N, `document.scrollingElement.scrollTop`));
    ok(run(N, `document.getElementById("main").scrollTop`) === 77, "窄屏换页不应去改 #main.scrollTop");
    const W = ovCtx(OV, RR, "#/");
    run(W, `document.scrollingElement = document.createElement("html"); document.scrollingElement.scrollTop = 300; document.getElementById("main").scrollTop = 900;`);
    ok(run(W, `pageScroller() === document.getElementById("main")`), "宽屏 pageScroller 应是 #main");
    run(W, `location.hash = "#/hosts/scm"; render(true)`);
    ok(run(W, `document.getElementById("main").scrollTop`) === 0 && run(W, `document.scrollingElement.scrollTop`) === 300, "宽屏换页只滚回 #main 的顶上");
    has(ovHtml, "pageScroller().scrollTop = y", "返回时滚回离开时的位置须经 pageScroller");
    ok(!/getElementById\("main"\)\.scrollTop/.test(ovHtml), "不应再直接读写 #main.scrollTop");
  });

  // 窄屏项目页的 iframe 跟内容一样高（iframe 自己的 ResizeObserver 量 body），宽屏或离开项目页时撤掉、交还 CSS 定高
  t("mobile", "#660 窄屏项目页 iframe 跟内容一样高，宽屏与离开项目页时复原", () => {
    const C = ovCtx(OV, RR, "#/p/proj-b");
    run(C, `
      globalThis.__ro = []; globalThis.__narrow = true;
      getComputedStyle = () => ({overflowY: __narrow ? "visible" : "auto"});
      document.scrollingElement = document.createElement("html");
      const mkFrame = (p, h) => ({dataset: {p}, style: {height: ""}, hidden: false,
        contentWindow: {location: {href: "http://127.0.0.1:8765/p/" + p + "/"},
          ResizeObserver: class { constructor(cb) { this.cb = cb; this.on = false; __ro.push(this); } observe(b) { this.on = true; this.b = b; } disconnect() { this.on = false; } }},
        contentDocument: {body: {h, getBoundingClientRect() { return {height: this.h}; }}}});
      globalThis.__fa = mkFrame("proj-b", 1234.2); globalThis.__fb = mkFrame("proj-a", 800);
      const qsa = document.querySelectorAll;
      document.querySelectorAll = sel => sel === "#frames iframe" ? [__fa, __fb] : qsa(sel);
      FRAME = "proj-b"; frameFit();`);
    ok(run(C, `__fa.style.height`) === "1235px", "窄屏 iframe 高度应等于内容高度（向上取整）：" + run(C, `__fa.style.height`));
    run(C, `__fa.contentDocument.body.h = 2000; __ro[0].cb()`);
    ok(run(C, `__fa.style.height`) === "2000px", "内容变高后 iframe 跟着变高");
    run(C, `frameFit()`);
    ok(run(C, `__ro.length`) === 1, "同一个 iframe、同一份 document 重复调用不重复挂观察者");
    run(C, `FRAME = "proj-a"; frameFit()`);
    ok(run(C, `__fa.style.height`) === "" && run(C, `__ro[0].on`) === false, "换到别的项目：原来的 iframe 撤掉观察者、交还 CSS 定高");
    ok(run(C, `__fb.style.height`) === "800px", "新显示的项目 iframe 跟内容一样高");
    run(C, `__fb.contentDocument = {body: {h: 900, getBoundingClientRect() { return {height: this.h}; }}}; frameFit()`);
    ok(run(C, `__fb.style.height`) === "900px" && run(C, `__ro[1].on`) === false, "iframe 重新载入换了 document：改挂到新的 body 上");
    run(C, `__narrow = false; frameFit()`);
    ok(run(C, `__fb.style.height`) === "", "宽屏（#main 自己滚）iframe 不定高");
    run(C, `__narrow = true; frameFit(); FRAME = null; frameFit()`);
    ok(run(C, `__fb.style.height`) === "", "离开项目页：iframe 交还 CSS 定高");
    run(C, `__fa.contentWindow.location.href = "about:blank"; FRAME = "proj-b"; frameFit()`);
    ok(run(C, `__fa.style.height`) === "", "iframe 还没载入（about:blank）不量，等 load");
  });

  t("mobile", "项目帧新建与重载先同步主题并量高，再显示，异常也能恢复", () => {
    const C = ovCtx(OV, RR);
    let timeout, hide;
    C.setTimeout = (fn, ms) => { if (ms === 2500) timeout = fn; };
    run(C, 'location.hash = "#/p/proj-b"; render(true)');
    const f = el(C, "frames").children[0], loading = () => f.classList.contains("frame-loading");
    ok(loading(), "新帧须先遮挡");
    has(ovHtml, "#frames iframe.frame-loading { opacity: 0; pointer-events: none;", "加载中须隐藏且禁用点击");
    const order = [];
    f.contentWindow = {
      themeSync() { order.push("主题" + loading()); },
      addEventListener(type, fn) { if (type === "pagehide") hide = fn; },
    };
    C.frameFit = () => order.push("量高" + loading());
    f.on.load[0]();
    ok(order.join() === "主题true,量高true" && !loading(), "加载时须先同步、量高再显示");
    hide({persisted: true});
    ok(!loading(), "恢复前进后退缓存时不能等一个不会触发的 load");
    f.hidden = true;
    C.cachedFrame = f;
    run(C, "syncFrameActive(cachedFrame)");
    ok(!f.hidden && !loading() && order[2] === "主题false", "切回已加载项目须同步主题且不遮挡");
    hide({persisted: false});
    ok(loading(), "子文档重载须再次遮挡");
    f.on.error[0]();
    ok(!loading(), "出错须解除遮挡");
    f.on.load[0]();
    hide({persisted: false});
    timeout();
    ok(!loading(), "超时须解除遮挡");
  });

  t("mobile", "#1734 Safari 非 100% 缩放：#frames 与隐藏 iframe 保活布局树隐藏", () => {
    has(ovHtml, '<div id="frames" hidden inert aria-hidden="true"></div>', "初始 #frames 须带 hidden、inert 与 aria-hidden");
    const mainM = ovHtml.match(/(?:^|[\n}])\s*#main\s*\{([^}]*)\}/);
    ok(mainM && /position:\s*relative/.test(mainM[1]) && !/isolation:\s*isolate/.test(mainM[1]), "#main 须设 position: relative 且不得创建 stacking context");
    const framesM = ovHtml.match(/#frames\s*\{([^}]*)\}/);
    ok(framesM && /position:\s*relative/.test(framesM[1]) && /isolation:\s*isolate/.test(framesM[1]), "#frames 须设 position: relative 与 isolation: isolate");
    const viewHidM = ovHtml.match(/#view\[hidden\]\s*\{([^}]*)\}/);
    ok(viewHidM && /display:\s*none/.test(viewHidM[1]), "#view[hidden] 须保持 display: none");
    const fhM = ovHtml.match(/#frames\[hidden\]\s*\{([^}]*)\}/);
    ok(fhM && !/display:\s*none/.test(fhM[1]) && /visibility:\s*hidden/.test(fhM[1]) && /pointer-events:\s*none/.test(fhM[1]) && /z-index:\s*-1/.test(fhM[1]) && /overflow:\s*hidden/.test(fhM[1]),
      "宽屏 #frames[hidden] 须保活布局树隐藏且禁用交互与溢出");
    const mobBlock = (ovHtml.match(/@media\s*\(max-width:\s*860px\)\s*\{[\s\S]*?#frames\[hidden\]\s*\{([^}]*)\}/) || [])[1] || "";
    ok(/position:\s*fixed/.test(mobBlock) && /visibility:\s*hidden/.test(mobBlock) && /pointer-events:\s*none/.test(mobBlock) && /z-index:\s*-1/.test(mobBlock) && /overflow:\s*hidden/.test(mobBlock),
      "窄屏 #frames[hidden] 须 fixed 脱离文档流并保活布局树隐藏");
    const ifHidM = ovHtml.match(/#frames iframe\[hidden\]\s*\{([^}]*)\}/);
    ok(ifHidM && !/display:\s*none/.test(ifHidM[1]) && /display:\s*block/.test(ifHidM[1]) && /position:\s*absolute/.test(ifHidM[1]) && /min-height:\s*0/.test(ifHidM[1]) && /margin-bottom:\s*0/.test(ifHidM[1]) && /visibility:\s*hidden/.test(ifHidM[1]) && /pointer-events:\s*none/.test(ifHidM[1]) && /z-index:\s*-1/.test(ifHidM[1]),
      "#frames iframe[hidden] 须脱离 flex 并保活布局树隐藏且清除 margin-bottom");
  });

  t("mobile", "#1734 新建 iframe 挂载前 #frames 已显现，且显隐同步 inert/aria-hidden/tabindex 与布局读取", () => {
    const C = ovCtx(OV, RR, "#/");
    run(C, `
      __appendLog = []; __layoutReads = 0;
      const framesEl = document.getElementById("frames");
      const origAppend = framesEl.append.bind(framesEl);
      framesEl.append = (...xs) => {
        __appendLog.push({hidden: !!framesEl.hidden, inert: !!framesEl.inert, ariaHidden: framesEl.getAttribute("aria-hidden")});
        return origAppend(...xs);
      };
      const origCE = document.createElement.bind(document);
      document.createElement = tag => {
        const el = origCE(tag);
        if (tag === "iframe") {
          let reads = 0;
          Object.defineProperty(el, "offsetHeight", {get() { __layoutReads++; reads++; return 400 + reads; }});
        }
        return el;
      };
      const origQsa = document.querySelectorAll.bind(document);
      document.querySelectorAll = s => s === "#frames iframe" ? [...framesEl.children] : origQsa(s);
    `);
    run(C, 'location.hash = "#/p/proj-b"; render(true)');
    const ap = run(C, "__appendLog[0]");
    ok(ap && ap.hidden === false && ap.inert === false && ap.ariaHidden === null, "新建 iframe 挂入 #frames 前容器须已显现并解除 inert：" + JSON.stringify(ap));
    ok(run(C, 'document.getElementById("frames").hidden === false && document.getElementById("frames").inert === false && document.getElementById("frames").getAttribute("aria-hidden") === null'),
      "切入项目页后 #frames 须可见且可交互");
    run(C, 'frameEl("proj-b").on.load[0]()');
    const readsAfterLoad = run(C, "__layoutReads");
    ok(readsAfterLoad >= 1, "load 完成显现帧时须触发同步布局读取");
    run(C, 'location.hash = "#/p/proj-a"; render(true)');
    ok(run(C, 'frameEl("proj-b").hidden === true && frameEl("proj-b").inert === true && frameEl("proj-b").getAttribute("aria-hidden") === "true" && frameEl("proj-b").tabIndex === -1'),
      "切走后非活跃 iframe 须隔离焦点与读屏");
    ok(run(C, 'frameEl("proj-a").hidden === false && frameEl("proj-a").inert === false && frameEl("proj-a").getAttribute("aria-hidden") === null && frameEl("proj-a").getAttribute("tabindex") === null'),
      "新激活 iframe 须解除焦点与读屏隔离");
    run(C, 'location.hash = "#/p/proj-b"; render(true)');
    ok(run(C, "__layoutReads") > readsAfterLoad, "切回缓存帧显现时须触发同步布局读取");
    run(C, 'location.hash = "#/"; render(true)');
    ok(run(C, 'document.getElementById("frames").hidden === true && document.getElementById("frames").inert === true && document.getElementById("frames").getAttribute("aria-hidden") === "true"'),
      "切离项目页后 #frames 须隐藏并隔离焦点与读屏");
    ok(run(C, 'frameEl("proj-b").hidden === true && frameEl("proj-b").inert === true && frameEl("proj-b").tabIndex === -1 && frameEl("proj-a").inert === true && frameEl("proj-a").tabIndex === -1'),
      "切离项目页后所有缓存 iframe 须隔离焦点与读屏");
  });

  // 嵌在窄屏工作台里的项目页：悬停提示按外层窗口里露出来的那段放，不放到屏幕外
  t("mobile", "#660 嵌着的项目页提示限在外层可见范围内", () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P, `window.frameElement = {getBoundingClientRect: () => ({top: -1000})}; window.parent = {innerHeight: 800}; innerHeight = 3000;`);
    ok(JSON.stringify(run(P, `viewBand()`)) === "[1000,1800]", "iframe 视口里露出来的是 [1000, 1800]：" + JSON.stringify(run(P, `viewBand()`)));
    const Q = mkCtx(pgSrc, PJ, {filename: "page.js"});
    ok(JSON.stringify(run(Q, `viewBand()`)) === "[0,800]", "不在 iframe 里就是整个视口");
  });

  // 窄屏项目页 iframe 跟内容变高、手机工具栏收起只改高度：时间线不当成改宽去每帧重画；拖着时只画外层看得见的那段
  t("mobile", "#660 只改高度不触发时间线改宽重画，拖着时按外层可见范围画", () => {
    const P = pjCtx(clone(PJ), EVN);
    run(P, `innerWidth = 375; tlResize(); TL.rz = 0`);
    run(P, `innerHeight = 4000; tlResize()`);
    ok(run(P, `TL.rz`) === 0, "宽度没变不应算改宽");
    run(P, `innerWidth = 700; tlResize()`);
    ok(run(P, `TL.rz`) === 1, "宽度变了照常每帧跟着画");
    run(P, `window.frameElement = {getBoundingClientRect: () => ({top: -1000})}; window.parent = {innerHeight: 800}; innerHeight = 3000;`);
    const band = run(P, `JSON.stringify(tlBand({getBoundingClientRect: () => ({top: 600})}))`);
    ok(band === "[280,1320]", "拖着时画的是外层露出来的那段上下各多 120：" + band);
  });

  t("mobile", "#766/#775 统一共享盘与主机顶层入口、桌面侧栏定案、手机底栏固定 4 格、「更多」第一排直达共享盘与主机折叠、项目浮层 + 新项目", () => {
    const {OVU, OVUM, OVUP, ADMIN_ME, OWNER_ME, accCtx, side, clickOn} = ctx;

    // 1. 桌面侧栏顶层核心区（总览 / 主机 / 算力池 / 共享盘）：管理员与普通用户共享盘入口完全一致（#775）
    const A = accCtx(OV, ADMIN_ME, "#/hosts");
    page(A, "#/hosts");
    const aSide = side(A);
    const top1Match = aSide.match(/<div class="top1">([\s\S]*?)<\/div>/);
    ok(top1Match, "桌面侧栏应存在顶层核心区 .top1");
    has(top1Match[1], 'href="#/"');
    has(top1Match[1], 'href="#/hosts"');
    has(top1Match[1], 'href="#/pool"');
    has(top1Match[1], 'href="#/disk"', "管理员侧栏顶层应统一展示独立共享盘入口 #/disk");
    ok(!top1Match[1].includes('href="#/log"'), "「记录」应位于底部管理区而非顶层 .top1");
    ok(!aSide.includes('data-sec="host"'), "侧栏不再展开具体主机列表（#1377）");
    has(aSide, 'href="#/project/new"', "侧栏折叠「项目」组末尾应含轻量 + 新项目");
    has(aSide, 'data-sec="manage"');
    ok(/data-sec="manage"[^>]*>[\s\S]*?<span class="ct"><\/span>/.test(aSide), "底部管理区分组标题旁计数应为空");
    has(aSide, 'href="#/people"');
    has(aSide, 'href="#/log"');
    ok(!aSide.includes("#/fleet"), "侧栏不得残留任何旧 #/fleet 路由");
    const logItem = run(A, `navModel(route()).secs.find(g => g.id === "manage").items.find(x => x.k === "log")`);
    ok(logItem && logItem.sub === "系统事件", "「记录」应位于管理区且副说明为「系统事件」");
    has(aSide, 'class="sfoot"'); has(aSide, 'help-nav'); has(aSide, 'href="#/help"'); has(aSide, "使用说明");

    // 2. 普通用户与管理员顶层共享盘入口完全一致，且进入 #/disk 无冗余 ftabs
    const uWithSrv = clone(OVUM);
    uWithSrv.disk = clone(OVU.disk);
    const UM = accCtx(uWithSrv, {...OWNER_ME, fleet_person: "张三"}, "#/hosts");
    page(UM, "#/hosts");
    const umSide = side(UM);
    const umTop1 = umSide.match(/<div class="top1">([\s\S]*?)<\/div>/);
    ok(umTop1 && umTop1[1].includes('href="#/hosts"') && umTop1[1].includes('href="#/disk"'), "普通用户顶层应与管理员一致展示主机与共享盘");
    ok(!umSide.includes('href="#/people"'), "普通用户侧栏不应显示人员与账号");
    page(UM, "#/disk");
    ok(!el(UM, "top").innerHTML.includes("ftabs"), "共享盘页顶栏不应挂 ftabs");
    const umMore = run(UM, `morePanel(route())`);
    ok((umMore.match(/href="#\/disk"/g) || []).length === 1, "普通用户「更多」菜单共享盘应恰好出现 1 次");
    ok(run(UM, `tabbarCatalog(route()).filter(x => x.id === "disk").length`) === 1, "普通用户底栏候选 disk 应恰好出现 1 次");
    const aMore0 = run(A, `morePanel(route())`);
    ok((aMore0.match(/href="#\/disk"/g) || []).length === 1, "管理员「更多」菜单共享盘也应恰好出现 1 次");
    ok(run(A, `tabbarCatalog(route()).filter(x => x.id === "disk").length`) === 1, "管理员底栏候选 disk 应恰好出现 1 次");
    // 右下「更多」顶部 .mquick 第一排首位直达共享盘
    const mqMatch = aMore0.match(/<div class="mquick[^"]*">([\s\S]*?)<\/div>/);
    ok(mqMatch && mqMatch[1].indexOf('href="#/disk"') >= 0 && mqMatch[1].indexOf('href="#/disk"') < mqMatch[1].indexOf('href="#/help"'),
      "右下「更多」第一排应首位直达共享盘");

    // 3. 手机默认底栏按角色精简（#1121）：管理员 4 格（总览·项目·主机·算力池），普通用户 3 格（有池：总览·项目·算力池；无池：总览·项目·主机）
    const ANoPool = accCtx(OVS, ADMIN_ME, "#/");
    ok(JSON.stringify(run(ANoPool, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "hosts", "pool"]), "管理员无池默认底栏仍为 4 格 home/projects/hosts/pool");
    const uColabSnap = clone(OVU);
    uColabSnap.my_colab = {balance: 42.5, updated: NOW};
    const UColab = accCtx(uColabSnap, OWNER_ME, "#/");
    ok(JSON.stringify(run(UColab, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "hosts"]), "普通用户有 Colab 无池默认底栏为 3 格 home/projects/hosts");
    const UPool = accCtx(OVUP, {...OWNER_ME, pools: ["pool"], pool_member: true}, "#/");
    ok(JSON.stringify(run(UPool, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "pool"]), "普通用户有池默认底栏为 3 格 home/projects/pool");
    const uMinSnap = clone(OVU);
    uMinSnap.disk = null;
    const UMin = accCtx(uMinSnap, OWNER_ME, "#/");
    ok(JSON.stringify(run(UMin, `tabbarSlots(route()).ids`)) === JSON.stringify(["home", "projects", "hosts"]), "普通用户无共享盘无池默认底栏为 3 格 home/projects/hosts");

    // 4. 手机「更多」菜单顶部紧凑横栏 + 主机超过 4 台折叠与原地展开/收起（末尾保留 + 接入主机）
    const multiSnap = clone(OV);
    const baseH = multiSnap.hosts[0];
    multiSnap.hosts = Array.from({length: 6}, (_, i) => ({...clone(baseH), id: `srv-m${i + 1}`, label: `主机 M${i + 1}`}));
    const AM = accCtx(multiSnap, ADMIN_ME, "#/");
    page(AM, "#/");
    run(AM, `MORE = true; drawNav();`);
    const m0 = el(AM, "morep").innerHTML;
    clean(m0, "#766/#775/#1121 手机更多面板（折叠态）");
    has(m0, 'class="mquick"', "「更多」菜单顶部应渲染紧凑横栏 .mquick");
    has(m0, 'href="#/disk"');
    has(m0, 'href="#/me"', "管理员默认底栏去掉「我的」后应在「更多」底部账号行直达");
    has(m0, 'href="#/people"', "不在底栏的「人员与账号」应直达顶部快捷网格");
    has(m0, 'href="#/log"', "不在底栏的「记录」应直达顶部快捷网格");
    has(m0, 'href="#/help"');
    ok(!m0.includes('class="mgrp">工作台<'), "默认底栏已放总览/主机/算力池且共享盘进快捷网格时「更多」面板应自动省略「工作台」分组");
    ok(!m0.includes('href="#/pool"'), "默认底栏已放「算力池」时「更多」面板不应重复占位");
    ok((m0.match(/href="#\/help"/g) || []).length === 1, "「使用说明」在「更多」面板中不应底部重复");
    // 自定义移出底栏的入口应自动回填至「更多」顶部快捷网格
    run(AM, 'tabbarEditAct("rm", "pool"); MORE = true; drawNav();');
    has(el(AM, "morep").innerHTML, 'href="#/pool"', "将「算力池」移出底栏后应自动出现在「更多」顶部快捷网格");
    run(AM, 'tabbarEditAct("reset"); MORE = true; drawNav();');
    ok(!m0.includes("主机 M1") && !m0.includes("主机 M5"), "「更多」面板不再展开冗长具体主机列表（#1377）");
    ok(!m0.includes('data-mhosts='), "「更多」面板不再渲染主机折叠开关");

    // 5. 手机底栏「项目」弹出浮层：0 个项目也能弹出含「暂无项目 + 新项目」；只读用户不显示新项目
    const zeroSnap = clone(OVU);
    zeroSnap.projects = [];
    const UZ = accCtx(zeroSnap, OWNER_ME, "#/");
    page(UZ, "#/");
    clickOn(UZ, "[data-tbproj]", {tbproj: "tap"});
    ok(run(UZ, `PROJ_POP`) === true, "0 个项目点击底栏「项目」应弹出浮层");
    const zp = el(UZ, "projpop").innerHTML;
    clean(zp, "#766 0 项目浮层（有写权限）");
    has(zp, "暂无项目");
    has(zp, 'href="#/project/new"');
    has(zp, "新项目");
    const UZR = accCtx(zeroSnap, {...OWNER_ME, write: false, scopes: ["read"]}, "#/");
    page(UZR, "#/");
    clickOn(UZR, "[data-tbproj]", {tbproj: "tap"});
    const zrp = el(UZR, "projpop").innerHTML;
    has(zrp, "暂无项目");
    ok(!zrp.includes('href="#/project/new"'), "只读用户 0 项目浮层不应显示新项目入口");
  });

  t("mobile", "#768 手机端共享盘/Drive 明细表防重叠、Colab 页美化与 Drive 回收站快捷清理入口", () => {
    const {OV, OVU, ADMIN_ME, OWNER_ME, accCtx} = ctx;
    const css = ovHtml.replace(/\s+/g, " ");
    const narrow = css.slice(css.lastIndexOf("@media (max-width: 600px)"));

    // 1. CSS 窄屏防重叠规则与 Colab 页美化规则
    has(narrow, ".dku.storage-bktbl tr:not(:first-child) { display: grid; grid-template-columns: minmax(0, 1fr) auto;", "Drive 分布表窄屏首列全宽、次行两列");
    has(narrow, ".dku.storage-bktbl td:first-child { grid-column: 1 / -1; }", "Drive 分布表首列应全宽");
    has(narrow, ".dku.storage-bktbl td.dkb { min-width: 0; }", "Drive 分布表窄屏须清除 min-width: 140px");
    has(narrow, ".dku:not(.lwt):not(.wdt):not(.storage-bktbl) tr:not(:first-child) { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));", "共享盘目录表窄屏 3 列带标签网格");
    has(narrow, ".dkp tr.link { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));", "共享盘按人表窄屏 3 列带标签网格");
    has(narrow, "[data-storage-card] .kpi .v { font-size: 15px; white-space: normal;", "存储总览卡 KPI 数值窄屏应允许换行防截断");
    has(narrow, ".fsum.usum { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));", "统一顶部指标摘要条窄屏 2 列卡片网格（#775）");
    has(narrow, ".colab-stat-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));", "Colab 额度指标窄屏 2 列网格");
    has(narrow, ".colab-exp-form { width: 100%; flex-direction: column;", "到期日表单窄屏垂直整齐排布");
    has(narrow, ".colab-lbl-dsk { display: none; }", "30 天柱状图中间标签窄屏应抽稀防重叠");

    // 2. Drive 回收站快捷清理入口（有回收站告警、非高优有回收站、trash 为 0 隐藏）
    const mkOwnerPool = drive => ({pool_id: "colab:boss", owner: "boss", label: "Boss 池", is_owner: true, drive});
    const dAlert = run(O, `driveOwnerCard(${JSON.stringify(mkOwnerPool({
      total_gb: 200, used_gb: 175, free_gb: 25, live_gb: 168.8, trash_gb: 6.2, remote: "gdrive", at: NOW - 120,
      history: [[NOW - 86400 * 10, 150], [NOW - 120, 175]].map(([t, u]) => ({t, used_gb: u})),
      scan: {scope: "full", at: NOW - 600, projects: {"proj-a": 80}, shared: {datasets: 20}, other_drive_gb: 68.8, trashed_gb: 6.2},
    }))})`);
    clean(dAlert, "#768 Drive 回收站告警 + 分布表");
    has(dAlert, 'class="drive-trash-acts"');
    has(dAlert, 'href="https://drive.google.com/drive/trash"', "应提供直达 Drive 回收站官方链接");
    has(dAlert, 'target="_blank" rel="noopener"');
    has(dAlert, "打开 Drive 回收站 ↗");
    has(dAlert, 'data-copy="labmon colab drive-cleanup"', "应复用本机纯 Python Drive v3 清空命令");
    has(dAlert, "复制清空命令");
    assertAllTablesInScroll(dAlert, "#768 driveOwnerCard");

    const dNoRemote = run(O, `driveOwnerCard(${JSON.stringify(mkOwnerPool({total_gb: 100, used_gb: 30, free_gb: 70, trash_gb: 0.2, at: NOW - 60}))})`);
    clean(dNoRemote, "#768 Drive 未达告警线但有回收站");
    has(dNoRemote, 'class="drive-trash-acts"', "未达告警线但回收站 > 0 时也应显示快捷按钮");
    has(dNoRemote, 'data-copy="labmon colab drive-cleanup"', "应复制无参本机清理命令");
    ok(!dNoRemote.includes("drive-remote"), "彻底取消旧远端参数提示");

    const dZero = run(O, `driveOwnerCard(${JSON.stringify(mkOwnerPool({total_gb: 100, used_gb: 30, free_gb: 70, trash_gb: 0, remote: "gdrive", at: NOW - 60}))})`);
    ok(!dZero.includes("drive-trash-acts"), "回收站为 0 时不渲染清理入口");

    // 3. Colab 一级页结构（#1173 复刻 .card.pool-card）与表格 .scroll 包裹
    const snap = clone(OV);
    const colabData = {
      balance: 82.5, rate: 1.96, active: 1, updated: NOW - 180, expire_at: "2026-12-20", pre_open: true,
      drive: {
        total_gb: 200, used_gb: 175, free_gb: 25, live_gb: 168.8, trash_gb: 6.2, remote: "gdrive", at: NOW - 180,
        history: [{t: NOW - 86400 * 7, used_gb: 160}, {t: NOW - 180, used_gb: 175}],
        scan: {scope: "full", at: NOW - 600, projects: {"proj-a": 80, "proj-b": 40}, shared: {datasets: 15}, other_drive_gb: 33.8, trashed_gb: 6.2},
      },
    };
    snap.my_colab = colabData;
    const A = accCtx(snap, {...ADMIN_ME, colab: colabData}, "#/colab");
    const colabPage = page(A, "#/colab");
    clean(colabPage, "#768/#1173 Colab 一级页");
    has(colabPage, 'class="card pool-card colab-pool-card"', "Colab 一级页应复用 .card.pool-card");
    has(colabPage, 'class="pool-ws-grid"', "Colab 一级页应复用 54:46 双栏 .pool-ws-grid");
    assertAllTablesInScroll(colabPage, "#768/#1173 colabPage");

    // 4. 管理员共享盘页（默认联动与宽表视图）与普通用户共享盘页：表格均在 .scroll 内且零异常泄漏
    const admDisk = page(A, "#/disk");
    clean(admDisk, "#768 管理员共享盘页");
    has(admDisk, 'data-stg-tree-pane="1"');
    assertAllTablesInScroll(admDisk, "#768 admDisk");
    run(A, 'STG_TM_VIEW = "table";');
    const admDiskTbl = page(A, "#/disk");
    clean(admDiskTbl, "#768 管理员共享盘宽表");
    has(admDiskTbl, '<table class="dkp">');
    assertAllTablesInScroll(admDiskTbl, "#768 admDiskTbl");
    run(A, 'STG_TM_VIEW = "split";');
    const U = accCtx(OVU, OWNER_ME, "#/disk");
    const usrDisk = page(U, "#/disk");
    clean(usrDisk, "#768 普通用户共享盘页");
    assertAllTablesInScroll(usrDisk, "#768 usrDisk");
  });

  t("mobile", "#789/#790 375px 手机端首屏优化：告警前 3 条折叠、时间线默认保留展开并支持按端折叠记忆、超 4 台主机按异常/快到期/在跑优先级露前 4 台", () => {
    const {ovSrc, ADMIN_ME, accCtx, clickOn} = ctx;
    const S = clone(OV);
    S.projects[0].alert_msgs = ["告警 A", "告警 B", "告警 C", "告警 D"];
    const base = clone(OV.hosts[0]);
    const mk = (id, label, mut) => {
      const h = clone(base);
      h.id = id; h.label = label; h.error = null; h.worker_up = true; h.lease_end = NOW + 10 * 86400;
      h.status.running = []; h.status.waiting = []; h.status.external = []; h.status.throttle = null;
      if (mut) mut(h);
      return h;
    };
    // 6 台主机：2 台空闲排在最前，后面依次是 在跑、快到期、掉线异常、再 1 台空闲
    S.hosts = [
      mk("h-idle-1", "空闲1"),
      mk("h-idle-2", "空闲2"),
      mk("h-run", "在跑机", h => { h.status.running = [clone(base.status.running[0])]; }),
      mk("h-due", "快到期机", h => { h.lease_end = NOW + 3 * 3600; }),
      mk("h-down", "掉线机", h => { h.worker_up = false; h.error = "ssh timeout"; h.health = {state: "down", since: NOW - 600, why: "连不上"}; }),
      mk("h-idle-3", "空闲3"),
    ];
    const M = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js", me: ADMIN_ME});
    M.innerWidth = 375;
    run(M, "render(true)");
    const mh = el(M, "view").innerHTML;
    clean(mh, "#789 375px 手机端总览");

    // 1. 告警框：4~5 条时通过 .al-dsk + .mob-only 在窄屏默认先露前 3 条 + 展开按钮
    has(mh, 'class="al-it al-dsk"', "第 4–5 条告警应标 .al-dsk 供窄屏默认折叠");
    has(mh, "展开其余 ", "窄屏超过 3 条告警应提供展开按钮");
    has(ovHtml, ".alerts:not(.al-open) .al-dsk { display: none; }", "窄屏 CSS 应默认折叠第 4 条起的告警");

    // 2. 手机端默认折叠横屏时间线、先展任务列表（#1121），经「显示 ▾」菜单一键展开/折叠并按手机端 m 独立记忆，不污染桌面端
    has(mh, 'data-popmenu="home-tasks-disp"', "任务卡顶栏应提供轻量「显示 ▾」菜单");
    const dispMenuHtml = () => run(M, '(() => { const old = POP; POP = {k: "menu:home-tasks-disp", id: ""}; const s = home(); POP = old; return s; })()');
    has(dispMenuHtml(), 'class="pm-item" role="menuitem" data-hact="tl-toggle"', "375px 手机端空 localStorage 默认应折叠时间线");
    has(dispMenuHtml(), 'class="pm-item on" role="menuitem" data-hact="tasklist-toggle"', "375px 手机端默认应展开任务列表");
    ok(run(M, "!TLH") && !mh.includes('id="tlbox"'), "手机端默认折叠时间线不应构建 TLH 或渲染时间线绘图区");
    clickOn(M, "[data-hact]", {hact: "tl-toggle"});
    has(dispMenuHtml(), 'class="pm-item on" role="menuitem" data-hact="tl-toggle"', "点击展开后手机端应切换为展开态");
    ok(run(M, "!!TLH") && el(M, "view").innerHTML.includes('id="tlbox"'), "展开后应构建 TLH 并渲染时间线绘图区");
    ok(run(M, 'ST.get(homePrefsKey("m")).tlOpen === true && ST.get(homePrefsKey("d"), null) === null'), "手机端时间线展开态应记在 homePrefsKey(m)，不污染桌面端");
    clickOn(M, "[data-hact]", {hact: "tl-toggle"});
    has(dispMenuHtml(), 'class="pm-item" role="menuitem" data-hact="tl-toggle"', "再次点击应重新折叠时间线");
    ok(run(M, "!TLH") && run(M, 'ST.get(homePrefsKey("m")).tlOpen === false'), "再次点击折叠后手机端应记住 tlOpen=false");

    // 3. 超过 4 台主机时默认露前 4 台，且优先展示：掉线异常 > 快到期 > 在跑 > 空闲1；空闲2/空闲3 折起
    const shownIds = [...el(M, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(shownIds) === JSON.stringify(["h-down", "h-due", "h-run", "h-idle-1"]),
      "手机端超 4 台主机优先级排序不符：" + JSON.stringify(shownIds));
    has(el(M, "view").innerHTML, "展开其余 2 台主机", "折叠态应提示剩余台数");
    has(el(M, "view").innerHTML, 'href="#/hosts">全部主机 →</a>', "应附全部主机直达链接");
    // 点击展开其余主机
    clickOn(M, "[data-hact]", {hact: "hosts-more"});
    const allIds = [...el(M, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].map(m => m[1]);
    ok(allIds.length === 6 && allIds.includes("h-idle-3"), "点击展开后应显示全部 6 台主机：" + JSON.stringify(allIds));
    has(el(M, "view").innerHTML, "收起为精简 4 台");
    clickOn(M, "[data-hact]", {hact: "hosts-more"});
    ok([...el(M, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].length === 4, "再次点击应收回精简 4 台");

    // 4. 回归：同时临期且有其他异常告警（如不可回收内存 ≥ 90%）的主机须保留 3 分，不被前面 4 台仅临期主机（2 分）挤出前 4
    const hDueOnly = idx => mk(`h-due-${idx}`, `仅临期${idx}`, h => { h.lease_end = NOW + 3 * 3600; });
    const hDueAndOom = mk("h-due-oom", "临期且内存爆", h => {
      h.lease_end = NOW + 3 * 3600;
      h.status.info.mem = {used: 120, anon: 118, limit: 128};
    });
    const hIdleExtra = mk("h-idle-extra", "空闲补充");
    M.__hMix = [hDueOnly(1), hDueOnly(2), hDueOnly(3), hDueOnly(4), hDueAndOom, hIdleExtra];
    const mixRes = run(M, `({
      scOom: hostPriorityScore(__hMix[4], D.generated),
      scDue: hostPriorityScore(__hMix[0], D.generated),
      picked: pickMobileHosts(__hMix, D.generated, 4).map(h => h.id),
    })`);
    ok(mixRes.scOom === 3 && mixRes.scDue === 2, `临期+内存异常应为 3 分、仅临期应为 2 分，实际 ${JSON.stringify(mixRes)}`);
    ok(mixRes.picked[0] === "h-due-oom" && mixRes.picked.length === 4,
      "同时临期且有其他异常的主机须排在仅临期主机之前，不得被挤出前 4：" + JSON.stringify(mixRes.picked));
  });

  t("mobile", "#790/#1121 375px 手机端置顶主机始终优先露出（含超 4 台置顶）、PC/手机独立布局与触屏防粘滞悬停", () => {
    const {ovSrc, ADMIN_ME} = ctx;
    // 1. 悬停高亮全部限定在精确指针媒体查询内，防止移动端粘滞高亮；废弃的 .hcust-pre / .hcust-dens 已删净
    for (const sel of [".pin-btn:hover", ".hcust-hd[data-hsort]:hover", ".hcust-x:hover"]) {
      ok(new RegExp(`@media\\s*\\(hover:\\s*hover\\)\\s*and\\s*\\(pointer:\\s*fine\\)\\s*\\{[\\s\\S]*?${sel.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`).test(ovHtml),
        `${sel} 须限定在 @media (hover: hover) and (pointer: fine) 内`);
    }
    ok(!ovHtml.includes(".hcust-presets") && !ovHtml.includes(".hcust-pre") && !ovHtml.includes(".hcust-dens"),
      "已彻底删除场景预设与独立展示密度补丁 CSS");

    const S = clone(OV);
    const base = clone(OV.hosts[0]);
    const mk = (id, label, mut) => {
      const h = clone(base);
      h.id = id; h.label = label; h.error = null; h.worker_up = true; h.lease_end = NOW + 10 * 86400;
      h.status.running = []; h.status.waiting = []; h.status.external = []; h.status.throttle = null;
      if (mut) mut(h);
      return h;
    };
    S.hosts = [
      mk("h-idle-1", "空闲1"),
      mk("h-idle-2", "空闲2"),
      mk("h-run", "在跑机", h => { h.status.running = [clone(base.status.running[0])]; }),
      mk("h-due", "快到期机", h => { h.lease_end = NOW + 3 * 3600; }),
      mk("h-down", "掉线机", h => { h.worker_up = false; h.error = "ssh timeout"; h.health = {state: "down", since: NOW - 600, why: "连不上"}; }),
      mk("h-idle-3", "空闲3"),
    ];
    const M = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js", me: ADMIN_ME});
    M.innerWidth = 375;
    run(M, "render(true)");

    // 2. 置顶原本被折叠的空闲3：折叠态前 4 台首位必须是 h-idle-3，紧随掉线/快到期/在跑
    run(M, 'toggleHomePin("host", "h-idle-3")');
    const p1 = [...el(M, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(p1) === JSON.stringify(["h-idle-3", "h-down", "h-due", "h-run"]),
      "置顶 1 台空闲主机时，折叠态应排首位且按优先级补足 4 台：" + JSON.stringify(p1));

    // 3. 置顶 5 台主机（超过默认 4 台限制）：全部 5 台置顶主机必须始终露出，仅剩余 1 台折叠
    run(M, 'saveHomePins({projects: [], hosts: ["h-idle-1", "h-idle-2", "h-idle-3", "h-run", "h-due"]}); render("keep")');
    const p5 = [...el(M, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].map(m => m[1]);
    ok(p5.length === 5 && ["h-idle-1", "h-idle-2", "h-idle-3", "h-run", "h-due"].every(id => p5.includes(id)),
      "置顶 5 台主机时折叠态须全部露出这 5 台：" + JSON.stringify(p5));
    has(el(M, "view").innerHTML, "展开其余 1 台主机");

    // 4. 手机端隐藏 hosts 只影响 m 端，切回桌面 1200px 仍保持桌面 d 端独立默认布局
    run(M, 'homeCustomAct("vis", {id: "hosts", on: false})');
    ok(!el(M, "view").innerHTML.includes('id="hmod-hosts"'), "手机端隐藏 hosts 后应生效");
    M.innerWidth = 1200;
    run(M, 'render(false)');
    has(el(M, "view").innerHTML, 'id="hmod-hosts"', "切回桌面端仍应保持桌面端独立布局（hosts 可见）");
    ok(run(M, 'homeTlOpen("d") === true && homeTlOpen("m") === false'), "桌面与手机端偏好应完全独立");
  });

  t("mobile", "600px 主机抽屉与人员抽屉内宽表（doneTable/ovr/queues/deps/usgtbl/dku）免横滑卡片化及 .rtab 防溢出", () => {
    // 1. 桌面 1440px 下打开 600px 抽屉不会命中 @media (max-width: 860px)，#drw 规则必须位于顶层（@media 之前）
    const topCss = ovHtml.slice(0, ovHtml.indexOf("@media (max-width: 860px)"));
    for (const sel of [
      "#drw :is(.jobtbl, .waittbl, .donetbl, .ovrtbl, .qtbl, .deptbl, .usgtbl)",
      "#drw .donetbl tr:not(.m-hd):not(.m-empty)",
      "#drw .donetbl.no-host tr:not(.m-hd):not(.m-empty) > td:nth-child(9)[data-label]::before",
      "#drw .ovrtbl tr:not(.m-hd):not(.m-empty)",
      "#drw .qtbl tr:not(.m-hd):not(.m-empty)",
      "#drw .deptbl tr:not(.m-hd):not(.m-empty)",
      "#drw .usgtbl tr:not(.m-hd):not(.m-empty)",
      "#drw .dku.lwt tr, #drw .dku.wdt tr",
      "#drw .rtab .mut",
    ]) {
      has(topCss, sel, `顶层 CSS（@media 之前）缺少抽屉表格卡片化规则 ${sel}`);
    }
    for (const idx of [1, 4, 6, 7, 8, 9]) {
      ok(topCss.includes(`#drw .donetbl.no-host tr:not(.m-hd):not(.m-empty) > td:nth-child(${idx})[data-label]::before { content: attr(data-label);`), `#drw .donetbl 第 ${idx} 列应使用 attr(data-label)`);
    }
    const dtCheck = run(ovCtx(OV, RR), "doneTable(D.hosts[0].done, false)");
    for (const lbl of ["结束", "用时", "同卡 / 同机", "显存峰值", "内存峰值", "平均核"]) {
      ok(dtCheck.includes(`data-label="${lbl}"`), `#drw .donetbl 卡片化应完整标出指标「${lbl}」`);
    }
    ok(/\.rtab\s*\{[^}]*max-width:\s*100%[^}]*min-width:\s*0/.test(topCss), ".rtab 须限制最大宽度防长 note 撑出卡片");
    ok(/\.rtab \.mut\s*\{[^}]*text-overflow:\s*ellipsis/.test(topCss), ".rtab .mut 须省略过长摘要");
    ok(/\.dw b,\s*\.dw \.sm\s*\{[^}]*overflow-wrap:\s*anywhere/.test(topCss), "抽屉在跑/排队卡片任务名须支持任意处折行");

    // 2. 展开主机抽屉「记录」各选项卡（最近跑完 / 临时指令 / 队列 / 本地依赖），验证语义表格类与 .scroll 包裹
    const C = ovCtx(OV, RR);
    page(C, "#/hosts");
    run(C, 'ST.set("cardOpen", {"rec:host-drw": true});');
    for (const [tab, cls, mustHave] of [
      ["done", 'class="donetbl no-host"', ["显存峰值", "内存峰值", "平均核", "同卡 / 同机"]],
      ["ovr", 'class="ovrtbl no-host"', ["到期", "撤销"]],
      ["queues", 'class="qtbl"', []],
      ["deps", 'class="deptbl"', ["续租后"]],
    ]) {
      run(C, `ST.set("recTab", {"host-drw": "${tab}"}); nav("#/host-drw/srv-a");`);
      const h = el(C, "drwp").innerHTML;
      clean(h, `hostDrawer rec:${tab}`);
      assertAllTablesInScroll(h, `hostDrawer rec:${tab}`);
      if (h.includes("<table")) has(h, cls, `hostDrawer 记录「${tab}」应带类名 ${cls}`);
      for (const s of mustHave) if (h.includes("<table")) has(h, s, `hostDrawer 记录「${tab}」应包含关键列 ${s}`);
    }
    // 3. 人员抽屉近 30 天按服务器统计表带 usgtbl + m-hd
    const ph = run(C, `perHist({d: {name: "ME", days: [{t: ${NOW - 86400}, h: {job: 12}, util_job: 85}], total: {n: 12, hours: 12, frac: {job: 1}, h: {job: 12}, util_job: 85}, servers: [{id: "srv-a", first: ${NOW - 86400}, last: ${NOW}, hours: 12, frac: {job: 0.8, keepalive: 0.1}, util_job: 85}]}})`);
    has(ph, '<table class="usgtbl"><tr class="m-hd">', "人员抽屉服务器统计表应带 .usgtbl 与 .m-hd");
    assertAllTablesInScroll(ph, "perHist");
  });

  t("mobile", "#889 PR3 多卡新样式（.hc-gstrip / .hc-card-row / .prc-wide / .pslots.c8 / .vram-dist）375px 窄屏与无横溢防线", () => {
    const {OVMG, accCtx, ADMIN_ME} = ctx;
    for (const sel of [".hc-gstrip", ".hc-card-row", ".vram-dist", ".prc.prc-wide", ".pslot.hold", ".ps-mg", ".pslot.grp-hi"]) {
      has(ovHtml, sel, `overview.html 缺少多卡样式 ${sel}`);
    }
    has(pgHtml, ".vram-dist", "page.html 缺少 .vram-dist 样式");
    has(pgHtml, ".vram-pill.hi", "page.html 缺少 .vram-pill.hi 样式");
    const mobCss = ovHtml.slice(ovHtml.indexOf("@media (max-width: 860px)"));
    has(ovHtml, "@media (min-width: 960px)", ".prc.prc-wide 跨两列断点应为 ≥960px 避免 861-900px 单列溢出");
    ok(!/@media \(min-width: 680px\)\s*\{\s*\.prc\.prc-wide/.test(ovHtml), ".prc.prc-wide 不得在 680px 过早跨两列");
    has(mobCss, ".prc.prc-wide", "窄屏 CSS 应将 .prc.prc-wide 退回单列");
    has(mobCss, ".pslots.c8", "窄屏 CSS 应将 8 卡 .pslots.c8 收敛为 2 列防压字");
    has(mobCss, ".hc-card-row { grid-template-columns: 2em auto auto minmax(0, 1fr) auto;", "窄屏 .hc-card-row 应保留 5 列对齐异构卡型末列防折行错位");
    // 375px 窄屏下完整渲染总览、算力池、8 卡主机页及异构 4 卡主机抽屉，验证所有表格包在 .scroll 且零脏值
    const M = accCtx(OVMG, ADMIN_ME, "#/");
    M.innerWidth = 375;
    for (const [h, name] of [["#/", "375px 多卡总览"], ["#/pool", "375px 多卡算力池"], ["#/host/gpu8-d", "375px 8卡主机页"], ["#/host-drw/gpu4-a", "375px 异构4卡主机抽屉"]]) {
      const out = page(M, h);
      clean(out, name);
      assertAllTablesInScroll(out, name);
    }
  });

  t("mobile", "#1111 批 C：PWA 壳层、安全区、按人排序、Colab 横幅合并、星标阈值、单池精简、开机直达与细节打磨", () => {
    const {OV, OVS, ADMIN_ME, accCtx, USERS, clickOn, fire} = ctx;
    const css = ovHtml.replace(/\s+/g, " ");
    // 1. PWA 头标签、安全区与顶栏健康态窄屏隐藏、侧栏说明中性样式、帮助抽屉单行底栏
    for (const kw of ['apple-mobile-web-app-capable', 'apple-mobile-web-app-title', 'prefers-color-scheme: light',
                      'prefers-color-scheme: dark', 'href="manifest.webmanifest"', 'href="apple-touch-icon.png"']) {
      has(ovHtml, kw, `overview.html 缺少 PWA 标签 ${kw}`);
    }
    has(css, "padding: calc(7px + env(safe-area-inset-top)) 12px 7px;", "窄屏顶栏应适配刘海屏顶部安全区");
    has(css, ".bar-top .psess.psess-ok { display: none; }", "窄屏总览正常在线态应隐藏平台登录胶囊防折行");
    ok(!css.includes(".sfoot .nav.help-nav {"), "侧栏底部「使用说明」应改为中性样式，不再保留高亮蓝框");
    has(css, ".pin-btn:not(.on) { opacity: 0; }", "桌面端未置顶星标应悬停显现");

    // 2. 帮助抽屉底部将完整图文指南与上一节/下一节收进同一 .help-foot 行
    const A = accCtx(OV, ADMIN_ME, "#/help/overview");
    const hlp = drw(A, "#/help/overview");
    clean(hlp, "#1111 帮助抽屉底栏");
    const footM = hlp.match(/<div class="help-foot">([\s\S]*?)<\/div><\/div>$/);
    ok(footM && footM[1].includes("help-deep-foot") && footM[1].includes("help-pager"), "完整图文指南与翻页按钮应收在同一个 .help-foot 中");

    // 3. 共享盘排序（联动树表排序条与宽表表头排序）与长说明收进 helpTip
    const dk0 = page(A, "#/disk");
    clean(dk0, "#1111 共享盘排序前");
    has(dk0, 'data-help="disk_overview"', "空间分布标题应复用 helpTip(disk_overview)");
    ok(!dk0.includes("共享盘根下的一级目录按名字归人（不分大小写）"), "不应再残留 95 字长说明");
    run(A, 'DK_SORT = {col: "d24", dir: -1}');
    const dkD24Split = page(A, "#/disk");
    has(dkD24Split, 'class="stg-sort-btn on" data-dksort="d24"', "默认联动树表按 24h 排序应高亮按钮");
    run(A, 'STG_TM_VIEW = "table"');
    const dkD24 = page(A, "#/disk");
    has(dkD24, 'class="dk-sort on r" aria-sort="descending"><button type="button" class="dk-th-btn" data-dksort="d24"', "宽表按 24 小时降序应标箭头与 aria-sort");
    run(A, 'STG_TM_VIEW = "split"; DK_SORT = {col: "b", dir: -1}');

    // 4. Colab Drive 横幅分级：非高优提示用紧凑灰底 .storage-note，高优超过 85% 用彩色告警横幅
    const mkOwn = drive => ({pool_id: "colab:boss", owner: "boss", label: "Boss 池", is_owner: true, drive});
    const dLow = run(A, `driveOwnerCard(${JSON.stringify(mkOwn({total_gb: 100, used_gb: 30, free_gb: 70, trash_gb: 0.2, at: NOW - 60, scan: {scope: "labmon_only", at: NOW - 600, projects: {"proj-a": 10}, shared: {}, other_drive_gb: 10, trashed_gb: 0.2}}))})`);
    clean(dLow, "#1111 Colab Drive 非高优合并注记");
    ok(!dLow.includes('class="storage-banner'), "非高优场景不应展示醒目彩色横幅");
    ok((dLow.match(/class="storage-note /g) || []).length === 1, "非高优回收站提示使用紧凑灰底注记");
    const dHigh = run(A, `driveOwnerCard(${JSON.stringify(mkOwn({total_gb: 100, used_gb: 90, free_gb: 10, trash_gb: 0, at: NOW - 60}))})`);
    has(dHigh, 'class="storage-banner sb-warn', "超过 85% 预警线应保留醒目告警横幅");

    // 5. 星标阈值：项目 <3 且无置顶、主机 ≤4 且无置顶时隐藏无意义常驻 ☆
    const smallSnap = clone(OVS);
    smallSnap.projects = smallSnap.projects.slice(0, 2);
    smallSnap.hosts = smallSnap.hosts.slice(0, 2);
    const AS = accCtx(smallSnap, ADMIN_ME, "#/");
    const hSmall = page(AS, "#/");
    ok(!hSmall.includes('data-hpin="project"'), "项目 <3 且无置顶时应隐藏置顶星标");
    ok(!hSmall.includes('data-hpin="host"'), "主机 ≤4 且无置顶时应隐藏置顶星标");
    const bigSnap = clone(OVS);
    bigSnap.projects = Array.from({length: 3}, (_, i) => ({...clone(OVS.projects[0]), id: `p${i}`, title: `项目${i}`}));
    bigSnap.hosts = Array.from({length: 5}, (_, i) => ({...clone(OVS.hosts[0]), id: `h${i}`, label: `主机${i}`}));
    const AB = accCtx(bigSnap, ADMIN_ME, "#/");
    const hBig = page(AB, "#/");
    has(hBig, 'data-hpin="project"', "项目 ≥3 时应渲染置顶星标");
    has(hBig, 'data-hpin="host"', "主机 >4 时应渲染置顶星标");

    // 6. 算力池页：仅 1 个池时省略顶部 4 张汇总 KPI 卡，且池卡头不重复 poolQueueText
    const onePoolSnap = clone(OV);
    onePoolSnap.pool = {pools: [clone(OV.pool.pools[0])]};
    const AP1 = accCtx(onePoolSnap, ADMIN_ME, "#/pool");
    const pp1 = page(AP1, "#/pool");
    clean(pp1, "#1111 单池算力池页");
    ok(!pp1.includes('<div class="kpis">'), "仅 1 个算力池时应省略顶部重复的 4 张汇总 KPI 卡");
    ok((pp1.match(/共享清单 \d+ 条/g) || []).length <= 1, "单池卡头部与排队区不应重复显示 poolQueueText");

    // 7. 人员抽屉「账号与权限」：已归档项目默认折叠、接入指引压缩 1 句且复制按钮在标题右侧
    const LArch = {...USERS, users: USERS.users.map(u => u.name === "amy" ? {...u, archived: [{id: "old-p", title: "旧课题", revision: "1"}]} : u)};
    run(A, `ACC.at.users = 1; ACC.users = ${JSON.stringify(LArch)}`);
    const accH = page(A, "#/admin/users/amy");
    clean(accH, "#1111 账号抽屉折叠归档与精简指引");
    has(accH, 'class="dfold acc-arch-fold"><summary class="sm mut">已归档项目（1）</summary>', "已归档项目应默认收进折叠区");
    has(accH, 'data-acc="prestore" data-n="amy" data-p="old-p"', "折叠区内应保留恢复按钮");
    has(accH, 'data-acc="pdel" data-n="amy" data-p="old-p"', "折叠区内应保留永久删除按钮");
    ok(/<b>接入指引<\/b><span class="sp"><\/span><button[^>]*>复制接入指引<\/button>/.test(accH), "复制接入指引按钮应位于卡片标题右侧");

    // 8. newDrawer：直达 #/hosts/scm/new/<pool> 可开且无在途操作时自动初始化 FWIZ 直接展示向导，关闭按钮/Esc/切抽屉均在渲染背景前清理 FWIZ 不残留「开机向导开着」
    const AN = accCtx(OV, ADMIN_ME, "#/hosts/scm");
    run(AN, 'FWIZ = null; wizPreview = () => {}');
    const nd = drw(AN, "#/hosts/scm/new/pool-private");
    clean(nd, "#1111 newDrawer 自动进入向导");
    ok(run(AN, 'FWIZ && FWIZ.kind === "open" && FWIZ.pool === "pool-private"'), "直达可开池的 newDrawer 应自动初始化 FWIZ");
    has(nd, 'id="fpanel"', "应直接展示向导面板，省掉多余「选人」空壳");
    run(AN, 'fopAct("wizcancel")');
    ok(run(AN, 'FWIZ === null && !route().drw'), "在 newDrawer 点取消应清空 FWIZ 并关闭抽屉");
    // 8a. 点关闭按钮关闭 newDrawer：背景 #view 不残留「开机向导开着」
    run(AN, 'nav("#/hosts/scm/new/pool-private")');
    ok(run(AN, '!!FWIZ && DKEY === "new:pool-private"'), "重新打开 newDrawer 应再次初始化 FWIZ");
    clickOn(AN, "[data-dclose]", {dclose: ""});
    ok(run(AN, 'FWIZ === null && !route().drw'), "点关闭按钮应清理 FWIZ 并关抽屉");
    ok(!el(AN, "view").innerHTML.includes("开机向导开着"), "关闭按钮关掉 newDrawer 后背景页不得残留「开机向导开着」");
    // 8b. 按 Esc 关闭 newDrawer：背景 #view 不残留「开机向导开着」
    run(AN, 'nav("#/hosts/scm/new/pool-private")');
    fire(AN, "keydown", {dataset: {}, closest: () => null, matches: () => false}, {key: "Escape"});
    ok(run(AN, 'FWIZ === null && !route().drw'), "按 Esc 应清理 FWIZ 并关抽屉");
    ok(!el(AN, "view").innerHTML.includes("开机向导开着"), "按 Esc 关掉 newDrawer 后背景页不得残留「开机向导开着」");
    // 8c. 从 newDrawer 直接切换到其他抽屉（如 #/hosts/scm/auto）：背景 #view 不残留「开机向导开着」
    run(AN, 'nav("#/hosts/scm/new/pool-private")');
    run(AN, 'nav("#/hosts/scm/auto")');
    ok(run(AN, 'FWIZ === null && route().drw?.k === "auto"'), "从 newDrawer 切去其他抽屉应清理 FWIZ");
    ok(!el(AN, "view").innerHTML.includes("开机向导开着"), "从 newDrawer 切去其他抽屉后背景页不得残留「开机向导开着」");

    // 9. P2-2 回归：diskOwner 根文件 "." 与未拆分一级目录共存时不重复计入根目录占用
    const rootSnap = clone(OV);
    const g = 1024 ** 3;
    rootSnap.disk.owners = [
      {name: "ROOTTEST", person: true, public: false, b: 12 * g, d24: 0, d7: 0, cold: 0, n: 2, m: NOW, t0: NOW, pending: 0,
       dirs: [".", "alpha"], units: [{u: ".", b: 2 * g, d24: 0, cold: 0, m: NOW, t: NOW}, {u: "alpha", b: 10 * g, d24: 0, cold: 0, m: NOW, t: NOW}]},
    ];
    const AR = accCtx(rootSnap, ADMIN_ME, "#/disk");
    const rootHtml = run(AR, 'FDK = {}; diskOwner("ROOTTEST", true)');
    has(rootHtml, "（根目录下的文件）</code> <span class=\"mut num\">2.0 GiB</span>", "根目录仅汇总 . 与空路径，不得把未拆分一级目录 alpha 重复算入");
    has(rootHtml, "alpha/</code> <span class=\"mut num\">10.0 GiB</span>", "未拆分一级目录 alpha 应独立显示 10.0 GiB");

    // 10. P2-3 / #1162 回归：记录页单层筛选浮层走 POP 单例，Esc 关闭并回焦触发按钮 #fm-lg_cat
    const AL = accCtx(OV, ADMIN_ME, "#/log");
    run(AL, 'LOG = {key: "", rows: [], cats: {}, views: {key: 0, all: 0}, gen: D.generated}; render(true);');
    const fmBtn = {id: "fm-lg_cat", dataset: {fmenu: "lg:cat"}, disabled: false, tagName: "BUTTON", closest: q => (q === "[data-fmenu]" || q === ".popw") ? fmBtn : null};
    fire(AL, "click", fmBtn);
    ok(run(AL, 'POP && POP.k === "menu:fm:lg:cat" && POP.trigger === "fm-lg_cat"'), "点击分类筛选按钮应走 POP 单例并记录 trigger");
    has(el(AL, "view").innerHTML, 'id="fm-lg_cat-panel"', "展开态应一步渲染单层选项浮层");
    run(AL, 'FOC_LOG = null; const btn = {focus() { FOC_LOG = "fm-lg_cat"; }}; const _origGet = document.getElementById; document.getElementById = id => id === "fm-lg_cat" ? btn : _origGet.call(document, id);');
    fire(AL, "keydown", {dataset: {}, closest: () => null, matches: () => false}, {key: "Escape"});
    ok(run(AL, 'POP === null'), "按 Esc 应关闭记录筛选 POP");
    ok(run(AL, 'FOC_LOG === "fm-lg_cat"'), "按 Esc 关闭记录筛选后应回焦至 #fm-lg_cat，实际：" + run(AL, 'FOC_LOG'));
  });

  t("mobile", "#1437 窄屏与抽屉内 .waittbl / .ovrtbl / .qtbl 等分两列防挤压成竖排", () => {
    const m860Start = ovHtml.indexOf("@media (max-width: 860px)");
    const topCss = ovHtml.slice(0, m860Start);
    const mobCss = ovHtml.slice(m860Start, ovHtml.indexOf("@media (max-width: 720px)", m860Start));
    for (const [scope, css, pfx] of [["#drw 顶层", topCss, "#drw "], ["@media (max-width: 860px)", mobCss, ""]]) {
      for (const tbl of [".waittbl", ".ovrtbl", ".qtbl"]) {
        const re = new RegExp(`${pfx.replace("#", "\\#")}${tbl.replace(".", "\\.")}\\s+tr:not\\(\\.m-hd\\):not\\(\\.m-empty\\)\\s*\\{[^}]*grid-template-columns:\\s*repeat\\(2,\\s*minmax\\(0,\\s*1fr\\)\\)`);
        ok(re.test(css), `${scope} ${tbl} 须采用 repeat(2, minmax(0, 1fr)) 等分两列，避免右列长文案将左列挤成竖排`);
        const bad = new RegExp(`${pfx.replace("#", "\\#")}${tbl.replace(".", "\\.")}\\s+tr:not\\(\\.m-hd\\):not\\(\\.m-empty\\)\\s*\\{[^}]*grid-template-columns:\\s*minmax\\(0,\\s*1fr\\)\\s+auto`);
        ok(!bad.test(css), `${scope} ${tbl} 不得再使用 minmax(0, 1fr) auto`);
      }
      has(css, `${pfx}.waittbl td > .nw, ${pfx}.waittbl td.colab-eta-cell { white-space: normal; }`, `${scope} .waittbl 须允许双徽章与 Colab 预计开跑列在右半列自然换行`);
      has(css, `${pfx}.waittbl .colab-deadline { max-width: 100%; justify-items: end; }`, `${scope} .colab-deadline 须限制宽度并右对齐`);
      has(css, `${pfx}.ovrtbl.no-host tr:not(.m-hd):not(.m-empty) > td:nth-child(2) { grid-column: 1 / -1; justify-self: start; text-align: left; }`, `${scope} .ovrtbl.no-host 到期列应全宽左对齐`);
    }
    // 375px 窄屏下渲染含长让位说明与 Colab 长预计开跑文案的等待任务表（6 列与 no-host 5 列），确保结构完整且包在 .scroll 内
    const C = ovCtx(OV, RR);
    C.innerWidth = 375;
    const wLong = [
      {project: "alpha", queue: "jobs/train", name: "exp-long-wait", h: {id: "srv-a", label: "srv-a"}, pool_id: "pool-a", pool_rank: 1,
       wait_s: 8100, start: NOW + 7200, pos: {n: 1, behind: "beta", behind_until: NOW + 3600}, why: "让位：beta 正在收尾"},
      {project: "alpha", queue: "jobs/colab", name: "colab-long-eta", colab_wait: true, pool_id: "cp-1", fair_rank: 2, rank_reason: "fair",
       wait_s: 900, eta_state: "estimated", est_start_ts: NOW + 3600, est_end_ts: NOW + 10800, eta_rough: true, est_accel: "T4",
       est_cu: 12.5, available_cu: 3.2, budget_ddl: true, why: "按热卡顺延"},
    ];
    for (const [showHost, cls] of [[true, 'class="waittbl"'], [false, 'class="waittbl no-host"']]) {
      const html = run(C, `waitingTable(${JSON.stringify(wLong)}, ${showHost}, {flat: true, poolRank: true})`);
      clean(html, `#1437 waitingTable showHost=${showHost}`);
      has(html, cls, `waitingTable showHost=${showHost} 应带 ${cls}`);
      has(html, "2.3 小时", "应渲染小时级等待时长");
      has(html, "15 分钟", "应渲染分钟级等待时长");
      has(html, "colab-eta-cell", "应渲染 Colab 预计开跑单元格");
      assertAllTablesInScroll(html, `#1437 waitingTable showHost=${showHost}`);
    }
  });

  t("mobile", "#1451 手机端 KPI 抽屉可滑动且避开父页面 #tabbar Dock 与安全区", () => {
    // 1. CSS 契约：祖先 .kpop-bg 禁 touch-action: none，.kpop-bd 补 min-height: 0 与安全区留白，overview 抽屉 .db:last-child 留安全区
    const kpopBgRule = pgHtml.match(/\.kpop-bg\s*\{([^}]*)\}/)?.[1] || "";
    const kpopBdRule = pgHtml.match(/\.kpop-bd\s*\{([^}]*)\}/)?.[1] || "";
    ok(kpopBgRule && !/touch-action\s*:\s*none/.test(kpopBgRule), ".kpop-bg 不得设置 touch-action: none 以免锁死后代 .kpop-bd 触摸滚动");
    ok(/overscroll-behavior\s*:\s*contain/.test(kpopBgRule), ".kpop-bg 应设置 overscroll-behavior: contain");
    ok(/min-height\s*:\s*0/.test(kpopBdRule) && /overflow-y\s*:\s*auto/.test(kpopBdRule) && /overflow-x\s*:\s*hidden/.test(kpopBdRule)
      && /touch-action\s*:\s*pan-y/.test(kpopBdRule) && /overscroll-behavior\s*:\s*contain/.test(kpopBdRule),
      ".kpop-bd 应具备 min-height: 0 / overflow-y: auto / overflow-x: hidden / touch-action: pan-y / overscroll-behavior: contain");
    ok(/@media\s*\(max-width:\s*760px\)[\s\S]*?\.kpop-bd\s*\{[^}]*env\(safe-area-inset-bottom\)/.test(pgHtml), "窄屏 .kpop-bd 底部留白应含 safe-area-inset-bottom");
    ok(/@media\s*\(max-width:\s*860px\)[\s\S]*?\.db:last-child\s*\{[^}]*env\(safe-area-inset-bottom\)/.test(ovHtml), "总览页窄屏无 .dft 抽屉的 .db:last-child 应含 safe-area-inset-bottom");
    ok(/function placeTip[\s\S]{0,120}isPin \? visualViewBand\(\) : viewBand\(\)/.test(pgHtml), "placeTip 钉住态应使用 visualViewBand()");
    ok(/function helpTipPlace\(\)[\s\S]{0,400}visualViewBand\(\)/.test(pgHtml) && /function themePopPlace\(\)[\s\S]{0,700}visualViewBand\(\)/.test(pgHtml), "helpTipPlace / themePopPlace 应使用 visualViewBand()");

    // 2. 375×812 嵌入父页面（含 #top 底边 50px + #tabbar 顶边 744px）：打开「累计用量」及其他 KPI 抽屉不越过 Dock 顶边
    const S = {...clone(PJ), totals: {gpu_h: 240, cpu_h: 120, jobs: 18, gpu_since: NOW - 86400, cpu_since: NOW - 86400,
      by_gpu: Array.from({length: 12}, (_, i) => ({gpu: `GPU-${i + 1}`, gpu_h: 20}))}};
    const C = pjCtx(S, EVN);
    run(C, `(() => {
      innerWidth = 375;
      window.innerHeight = 2400;
      const bg = document.getElementById("kpi-modal"), bd = document.getElementById("kpi-modal-bd");
      bd.focus = () => { document.activeElement = bd; };
      globalThis.__kpop = {style: {}};
      globalThis.__mListeners = {};
      globalThis.__pListeners = {};
      globalThis.__vvListeners = {};
      globalThis.__frameTop = 50;
      globalThis.__pvvH = 812;
      bg.querySelector = s => s === ".kpop" ? globalThis.__kpop : null;
      bg.addEventListener = (type, fn) => { (globalThis.__mListeners[type] ||= []).push(fn); };
      bg.removeEventListener = (type, fn) => { globalThis.__mListeners[type] = (globalThis.__mListeners[type] || []).filter(x => x !== fn); };
      window.frameElement = {getBoundingClientRect: () => ({top: globalThis.__frameTop})};
      const mkDoc = () => ({
        documentElement: {style: {overflow: ""}},
        body: {style: {overflow: ""}},
        getElementById: id => id === "top" ? {getBoundingClientRect: () => ({top: 0, bottom: 50, width: 375, height: 50})}
          : id === "tabbar" ? {getBoundingClientRect: () => ({top: 744, bottom: 804, width: 375, height: 60})} : null,
      });
      parent = {
        innerHeight: 812,
        document: mkDoc(),
        visualViewport: {offsetTop: 0, get height() { return globalThis.__pvvH; },
          addEventListener(type, fn) { (globalThis.__vvListeners[type] ||= []).push(fn); },
          removeEventListener(type, fn) { globalThis.__vvListeners[type] = (globalThis.__vvListeners[type] || []).filter(x => x !== fn); }},
        getComputedStyle: () => ({display: "flex", visibility: "visible", position: "fixed"}),
        addEventListener(type, fn) { (globalThis.__pListeners[type] ||= []).push(fn); },
        removeEventListener(type, fn) { globalThis.__pListeners[type] = (globalThis.__pListeners[type] || []).filter(x => x !== fn); },
        frameChanged() {},
      };
    })()`);
    app(C);
    for (const id of ["usage", "done", "gpu", "mem", "cpu", "jobs", "disk"]) {
      run(C, `if (KPI_OPEN) closeKpi(); openKpi(${JSON.stringify(id)});`);
      ok(run(C, `KPI_OPEN === ${JSON.stringify(id)}`), `应成功打开 ${id} KPI 抽屉`);
      const topPx = parseInt(run(C, 'document.getElementById("kpi-modal").style.top'), 10);
      const hPx = parseInt(run(C, 'document.getElementById("kpi-modal").style.height'), 10);
      const maxHPx = parseInt(run(C, 'globalThis.__kpop.style.maxHeight'), 10);
      ok(topPx === 0 && hPx === 694 && topPx + hPx <= 744 - 50, `375×812 ${id} 抽屉应严格停在 #tabbar 顶边之上，实得 top=${topPx} height=${hPx}`);
      ok(maxHPx === 569 && maxHPx <= hPx, `窄屏 ${id} 抽屉 maxHeight 应按 Dock 上方可用区 82% 计算，实得 ${maxHPx}`);
    }
    run(C, `openKpi("usage")`);
    has(el(C, "kpi-modal-bd").innerHTML, "GPU-12", "累计用量抽屉应完整渲染全部 12 种卡型");

    // touchmove 在 .kpop-bd 内不拦，在遮罩/标题栏上拦截防穿透；极矮视口 maxHeight 不超可用区
    let bdPrev = false, bgPrev = false;
    run(C, `globalThis.__mListeners.touchmove.forEach(fn => fn({cancelable: true, target: {closest: s => s === ".kpop-bd" ? {} : null}, preventDefault() { globalThis.__bdPrev = true; }}));`);
    run(C, `globalThis.__mListeners.touchmove.forEach(fn => fn({cancelable: true, target: {closest: () => null}, preventDefault() { globalThis.__bgPrev = true; }}));`);
    bdPrev = run(C, "!!globalThis.__bdPrev"); bgPrev = run(C, "!!globalThis.__bgPrev");
    ok(!bdPrev && bgPrev, `touchmove 应放行 .kpop-bd 原生滚动并仅拦截遮罩/标题栏拖拽（bdPrev=${bdPrev}, bgPrev=${bgPrev}）`);
    run(C, `globalThis.__pvvH = 230; globalThis.__vvListeners.resize.forEach(fn => fn());`);
    const shortH = parseInt(run(C, 'document.getElementById("kpi-modal").style.height'), 10);
    const shortMax = parseInt(run(C, 'globalThis.__kpop.style.maxHeight'), 10);
    ok(shortH === 180 && shortMax === 180, `极矮视口下 maxHeight 不得突破可用高度，实得 h=${shortH} maxH=${shortMax}`);
    run(C, `closeKpi()`);
    ok(run(C, '(globalThis.__mListeners.touchmove || []).length === 0 && (globalThis.__vvListeners.resize || []).length === 0 && (globalThis.__pListeners.scroll || []).length === 0'),
      "关闭抽屉后应清理 touchmove 与视口/visualViewport 监听");
  });
};
