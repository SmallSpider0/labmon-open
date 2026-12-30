// 脚本语法、common.js 唯一实现、postJSON / 断连重试与通用交互检查。
"use strict";

module.exports = function register(ctx) {
  const {vm, W, J, R, ok, t, ta, has, ovSrc, pgSrc, ovHtml, pgHtml, OV, OVU, PJ, RR, NOW, clone, mkCtx, pjCtx, run, fire, ADMIN_ME, USER_ME, ovCtx, accCtx, el, app, drw, focusText, clickOn, page, once, O, P} = ctx;

  t("common", "暂存预算区分两类等待，未声明时不显示", () => {
    const C = ovCtx(OV, RR);
    ok(run(C, 'hintText({scratch: 0}) === "" && hintText({scratch: 1.5}) === "scratch=1.5"'));
    for (const [lang, retry, nofit] of [["zh-CN", "等暂存空间", "暂存空间不足"], ["en", "Waiting for scratch", "Insufficient scratch"]]) {
      run(C, `ME.lang = "${lang}"`);
      ok(run(C, 'waitStateMeta({state:"scratch"}).label') === retry);
      ok(run(C, 'waitStateMeta({state:"nofit_scratch"}).label') === nofit);
      if (lang === "en") has(run(C, 'waitRawWhyText({state:"scratch", why:"等暂存空间"}, waitStateMeta({state:"scratch"}))'), "scratch");
    }
  });

  /* ---------- 语法：与 node --check 同一件事（vm.Script 只编译不执行） ---------- */
  t("syntax", "overview.html 的脚本能编译", () => new vm.Script(ovSrc, {filename: "overview.js"}));
  t("syntax", "page.html 的脚本能编译", () => new vm.Script(pgSrc, {filename: "page.js"}));
  t("syntax", "渲染出的页面各只有 1 个防闪白 <script id=\"theme-init\"> 与 1 个主 <script>（数据里的 </script> 已转义）", () => {
    for (const [name, html] of [["overview.html", ovHtml], ["page.html", pgHtml], ["login.html", ctx.lgHtml]]) {
      const want = name === "overview.html" ? 3 : 2;
      ok((html.match(/<script\b/g) || []).length === want, `${name} 应恰有 ${want} 个 <script>`);
      if (name === "overview.html") {
        const dm = html.match(/<script id="labmon-offline-data" type="application\/json">([\s\S]*?)<\/script>/);
        ok(!!dm && !dm[1].includes("<"), "overview.html 缺少安全转义的 #labmon-offline-data");
        JSON.parse(dm[1]);
      }
      const m = html.match(/<script id="theme-init">([\s\S]*?)<\/script>/);
      ok(!!m, `${name} 缺少 <script id="theme-init">`);
      has(ovHtml, m[0], name + " 须与工作台共用一致的首屏脚本");
      ok(/html, body \{[^}]*background: var\(--bg\)/.test(html), name + " 根节点与正文须使用主题底色");
      new vm.Script(m[1], {filename: `${name}:theme-init`});
      ok(html.indexOf('<script id="theme-init">') < html.indexOf("<style>"), `${name} 防闪白脚本必须位于 <style> 之前`);
    }
  });
  t("syntax", "总览双视角指标网格样式（k3/k4 与窄屏 2×2 / k3 末卡跨两列及 .kh 明细）", () => {
    ok(/\.kpis\.k3 \{ grid-template-columns: repeat\(3, minmax\(0, 1fr\)\); \}/.test(ovHtml), "缺 .kpis.k3");
    ok(/\.kpis\.k4 \{ grid-template-columns: repeat\(4, minmax\(0, 1fr\)\); \}/.test(ovHtml), "缺 .kpis.k4");
    ok(/\.kpis\.k3 > :last-child \{ grid-column: span 2;/.test(ovHtml), "缺窄屏 k3 末卡跨两列");
    ok(/\.kpi-go \.k \.kh \{/.test(ovHtml), "缺 .kpi-go .k .kh 明细样式");
    ok(/\.kdrw-ft \{[^}]*justify-content:\s*space-between;[^}]*gap:\s*8px 12px;/.test(ovHtml), "缺 .kdrw-ft 抽屉底栏 flex 间距样式");
  });
  t("syntax", "dom.js 预编译脚本缓存在不同 mkCtx 间状态隔离且报错行号不偏移", () => {
    const mini = "let ME = /*__ME__*/null;\nlet D = /*__DATA__*/null;\nlet N = 0;\n";
    const snap = {xs: [1]};
    const c1 = mkCtx(mini, snap, {filename: "mini.js"});
    run(c1, 'D.xs.push(2); ME.name = "mutated"; N = 99;');
    const c2 = mkCtx(mini, snap, {filename: "mini.js"});
    ok(snap.xs.length === 1 && ADMIN_ME.name === "boss", "mkCtx 污染了外部传入的快照或 ADMIN_ME");
    ok(run(c2, 'D.xs.length === 1 && D.xs instanceof Array && ME.name === "boss" && N === 0 && !("__takeInit" in window)'), "预编译缓存跨上下文串状态或残留临时属性");
    const filled = 'let ME = {"name":"preset"};        // 已填好\nlet D = null;\n';
    const cf1 = mkCtx(filled, {ok: 1}, {filename: "filled.js"});
    const cf2 = mkCtx(filled, {ok: 1}, {filename: "filled.js", me: {name: "override"}});
    ok(run(cf1, 'ME.name === "preset"') && run(cf2, 'ME.name === "override"'), "已填 ME 的保留/覆盖语义不对");
    let stack = "";
    try { mkCtx('let ME = null;\nlet D = null;\nthrow new Error("boom");\n', {}, {filename: "linecheck.js"}); }
    catch (e) { stack = String(e && e.stack || e); }
    ok(/linecheck\.js:3\b/.test(stack), "预编译脚本报错行号偏移：" + stack);
  });
  t("overview", "Safari 点按钮、勾选框不挪焦点：common.js 的点击处理先让输入框失焦，点完当场重画（#129、#131）", () => {
    // 项目配置：焦点在表单的输入框里点下移、保存，抽屉不经整页渲染就重画
    const C = ovCtx(OV, RR, "#/p/proj-a/manage"); let f;
    drw(C, "#/p/proj-a/manage"); run(C, `CFE = Object.create(null); cfgInput({dataset: {cf: "title", p: "proj-a"}, value: "Alpha 2"}, "input"); render(false)`);
    focusText(C, `dataset: {cf: "title", p: "proj-a"},`); clickOn(C, "[data-cfb]", {cfb: "down:0", p: "proj-a"});
    ok(run(C, "BL === 1 && document.activeElement === document.body && PENDING === false"), "点上移下移后焦点还在输入框里、重画被挡住");
    f = run(C, 'document.getElementById("drwp").innerHTML'); ok(f.indexOf('value="消融 B"') < f.indexOf('value="E1 主实验"'), "下移后抽屉没重画");
    run(C, `fetch = () => new Promise(() => {})`);
    focusText(C, `dataset: {cf: "title", p: "proj-a"},`); clickOn(C, "[data-cfb]", {cfb: "save", p: "proj-a"});
    ok(run(C, "BL === 1 && PENDING === false"), "保存后焦点还在输入框里、重画被挡住");
    has(run(C, 'document.getElementById("drwp").innerHTML'), "正在保存…", "保存时抽屉没重画");
    // 暂停的弹窗：焦点在到期的输入框里点「暂停」，弹窗当场换成「正在保存…」
    run(C, `CFE = Object.create(null); location.hash = "#/"; render(true); schedAct("p", "proj-a"); whenTap({wq: "custom"}); whenTap({add: "2"}); render(false)`); has(el(C, "view").innerHTML, `id="schp"`, "暂停弹窗展开自定义时刻");
    focusText(C, `id: "schp",`); clickOn(C, "[data-sch]", {sch: "pgo", p: "proj-a"});
    ok(run(C, "BL === 1 && PENDING === false"), "点暂停的确认后焦点还在输入框里、重画被挡住"); has(el(C, "view").innerHTML, "正在保存…", "点确认后弹窗没重画");
    // 勾选框（保活守护的开关）：点它的 click 先于 change，change 里的 render(false) 不被挡
    run(C, `POP = null; location.hash = "#/hosts/scm/auto"; render(true)`);
    focusText(C, `id: "gdidle",`);
    const cb = {dataset: {gd: "srv-d"}, type: "checkbox", checked: true, closest(q) { return /input/.test(q) ? this : null; }};
    fire(C, "click", cb); ok(run(C, "BL === 1"), "点勾选框没让输入框失焦"); fire(C, "change", cb); ok(run(C, "PENDING === false"), "勾选框的 change 重画被挡住");
    // 点的就是能打字的控件（焦点所在的那个、另一个输入框、指向输入框的 label）：不动，浏览器自己给焦点
    focusText(C); fire(C, "click", run(C, "document.activeElement")); ok(run(C, "BL === 0"), "点输入框自己也失焦了");
    fire(C, "click", {type: "number", closest(q) { return /input/.test(q) ? this : null; }}); ok(run(C, "BL === 0"), "点另一个输入框时先失焦了");
    const lab = {type: "", closest(q) { return q === "label" ? lab : null; }, control: {type: "date", closest(q) { return /input/.test(q) ? this : null; }}};
    fire(C, "click", lab); ok(run(C, "BL === 0"), "点时刻控件的 label 时先失焦了");
    lab.control = {type: "checkbox", closest(q) { return /input/.test(q) ? this : null; }};
    fire(C, "click", lab); ok(run(C, "BL === 1"), "点勾选框的 label 没让输入框失焦");
    run(C, "document.activeElement = document.body");
  });
  /* ---------- 第 4 批：两页的平行实现收进 common.js（源码上只定义一次且两页同一行；行为上各一条） ---------- */
  // name 在 src 里的顶层定义行（function / const / let）；common.js 内联进两页，所以两页里的定义行必须一样且只有一行
  t("common", "悬停提示的外壳只在 common.js：showTip / pinTip / hideTip / flashTip / tipCheck / tipBind，两页不再各自定义，tipGuards、TOUCH、TIPEL 已删", () => {
    for (const n of ["placeTip", "showTip", "pinTip", "hideTip", "flashTip", "tipCheck", "tipBind", "TIP", "TIPS", "clipNames"]) once(n);
    for (const [src, what] of [[ovSrc, "工作台"], [pgSrc, "项目页"]]) {
      ok(!/tipGuards|\bTIPEL\b|\bTOUCH\b|\btipT\b/.test(src), what + " 还有旧外壳的名字");
      ok((src.match(/addEventListener\("mousemove"/g) || []).length === 1, what + " mousemove 绑了不止一次");
      ok((src.match(/addEventListener\("mouseout"/g) || []).length === 1, what + " mouseout 绑了不止一次");
    }
    // 行为：显示记下元素，元素不在页面上了 tipCheck 收起；flashTip 也显示
    const r = run(O, `(() => { const el = {isConnected: true}; showTip({clientX: 10, clientY: 10}, "文字", el); const a = [TIP.style.display, TIP.textContent, TIPS.el === el];
      tipCheck(); a.push(TIP.style.display); el.isConnected = false; tipCheck(); a.push(TIP.style.display, TIPS.el);
      flashTip({clientX: 10, clientY: 10}, "闪", null); a.push(TIP.style.display); hideTip(); a.push(TIP.style.display); return a; })()`);
    ok(JSON.stringify(r) === JSON.stringify(["block", "文字", true, "block", "none", null, "block", "none"]), JSON.stringify(r));
    ok(run(P, 'showTip({clientX: 1, clientY: 1}, "p"); TIP.style.display') === "block");
  });
  t("common", "触屏（hover: none）下按钮不弹悬停提示、忽略兼容 mousemove，抽屉关闭立即 hideTip 且触屏不渲染 Esc 键盘提示（#411）", () => {
    const C = ovCtx(OV, RR, "#/");
    run(C, `matchMedia = () => ({matches: false})`);
    const deskHead = run(C, 'dHead("", "测试", "")');
    const deskNav = run(C, 'dNav(["a", "b"], "a")');
    ok(deskHead.includes('data-tip="关闭（Esc）"'), "桌面端抽屉关闭按钮应保留 Esc 提示");
    ok(deskNav.includes('data-tip="上一个（←）"') && deskNav.includes('data-tip="下一个（→）"'), "桌面端抽屉翻页按钮应保留方向键提示");

    run(C, `matchMedia = q => ({matches: q === "(hover: none)"}); hideTip()`);
    const touchHead = run(C, 'dHead("", "测试", "")');
    const touchNav = run(C, 'dNav(["a", "b"], "a")');
    ok(!touchHead.includes("关闭（Esc）") && !touchHead.includes("data-tip="), "触屏端抽屉关闭按钮不应渲染 data-tip：" + touchHead);
    ok(!touchNav.includes("（←）") && !touchNav.includes("（→）"), "触屏端抽屉翻页按钮不应渲染方向键提示：" + touchNav);

    const btn = {dataset: {tip: "关闭（Esc）"}, closest(s) { return s.includes("data-tip") || s.includes("button") ? this : null; }};
    const badge = {dataset: {tip: "状态说明"}, closest(s) { return s.includes("data-tip") ? this : null; }};
    fire(C, "mousemove", btn, {clientX: 20, clientY: 20});
    ok(run(C, "TIP.style.display") === "none", "触屏兼容 mousemove 不应显示 #tip");

    fire(C, "click", badge, {clientX: 20, clientY: 20});
    ok(run(C, 'TIP.style.display === "block" && TIP.textContent === "状态说明" && TIP.classList.contains("pin") && TIPS.pin === true && TIPS.t === 0'), "触屏点非按钮 [data-tip] 应 pinTip 固定可滚动且不设 3 秒自动关闭");
    ok(run(C, 'TIP.style.maxHeight.endsWith("px")'), "placeTip 应按 viewBand 设置 maxHeight");

    // 固定态下点 #tip 内部或在其内滚动不应关闭；再点同一元素或按 Esc 关闭
    const tipInner = {closest() { return null; }};
    run(C, "TIP.contains = x => x === globalThis.__ti");
    C.__ti = tipInner;
    fire(C, "click", tipInner, {clientX: 25, clientY: 25});
    ok(run(C, 'TIP.style.display === "block" && TIPS.pin === true'), "固定态点 #tip 内部不应关闭");
    fire(C, "scroll", tipInner);
    ok(run(C, 'TIP.style.display === "block" && TIPS.pin === true'), "固定态在 #tip 内部滚动不应关闭");
    fire(C, "click", badge, {clientX: 20, clientY: 20});
    ok(run(C, 'TIP.style.display === "none" && TIPS.pin === false && !TIP.classList.contains("pin")'), "触屏再点同一 [data-tip] 应关闭 #tip");

    // 再次打开后按 Esc 关闭；点 [data-kpi] 卡片不弹 #tip
    fire(C, "click", badge, {clientX: 20, clientY: 20});
    ok(run(C, 'TIP.style.display === "block" && TIPS.pin === true'), "重开固定态失败");
    fire(C, "keydown", badge, {key: "Escape"});
    ok(run(C, 'TIP.style.display === "none" && TIPS.pin === false'), "按 Esc 应关闭 #tip");

    const kpiCard = {dataset: {kpi: "gpu", tip: "摘要"}, closest(s) { return s.includes("data-kpi") || s.includes("data-tip") ? this : null; }};
    fire(C, "click", kpiCard, {clientX: 20, clientY: 20});
    ok(run(C, 'TIP.style.display === "none" && TIPS.el === null'), "触屏点 KPI 卡片不应弹 #tip");

    fire(C, "click", badge, {clientX: 20, clientY: 20});
    fire(C, "click", btn, {clientX: 20, clientY: 20});
    ok(run(C, 'TIP.style.display === "none" && TIPS.el === null && TIPS.t === 0'), "触屏点按钮应隐藏 #tip 且清理定时器");

    // 打开抽屉后显示 #tip，再 closeDrw()：即使 320ms 尚未清空 DOM，#tip 也必须立即隐藏
    run(C, `history.replaceState = (s, t, h) => { location.hash = h; }; nav("#/colab/edit/colab:boss"); flashTip({clientX: 10, clientY: 10}, "残留检查", {isConnected: true})`);
    ok(run(C, 'document.getElementById("drw").classList.contains("on") && TIP.style.display === "block"'), "打开抽屉并显示提示前置失败");
    run(C, "closeDrw()");
    ok(run(C, 'TIP.style.display === "none" && TIPS.el === null && TIPS.t === 0 && !document.getElementById("drw").classList.contains("on")'), "关闭抽屉应立即隐藏 #tip");
    ok(/#drw\s*\{[^}]*overflow:\s*hidden[^}]*visibility:\s*hidden/.test(ovHtml), "#drw 关闭态应有 overflow: hidden 与 visibility: hidden");
    ok(/#drw\.on\s*\{[^}]*visibility:\s*visible/.test(ovHtml), "#drw.on 应切回 visibility: visible");
  });
  t("common", "全站右侧抽屉在当前页就地叠加不跳转背景页、保留滚动位置、关闭回原页，直达书签优雅回退默认底页（#446）", () => {
    const installHist = C => run(C, `(() => {
      const st0 = history.state;
      const stack = [{h: location.hash, s: st0}];
      let idx = 0;
      Object.defineProperty(history, "state", {get: () => stack[idx].s, configurable: true});
      history.replaceState = (s, t, h) => { stack[idx] = {h: h ?? stack[idx].h, s}; if (h != null) location.hash = h; };
      history.pushState = (s, t, h) => { stack.splice(idx + 1); stack.push({h, s}); idx = stack.length - 1; location.hash = h; };
      globalThis.__histBack = () => { if (idx > 0) { idx--; location.hash = stack[idx].h; firePop(); } };
      globalThis.__histFwd = () => { if (idx + 1 < stack.length) { idx++; location.hash = stack[idx].h; firePop(); } };
      globalThis.__stack = stack;
    })()`);
    // 1) 在主机页 #/host/srv-a（含滚动位置）打开多类抽屉：背景始终为主机页、不丢滚动、关闭回 #/host/srv-a
    const C = accCtx(OV, ADMIN_ME, "#/host/srv-a");
    installHist(C);
    run(C, `document.getElementById("main").scrollTop = 260`);
    for (const [href, dk] of [["#/ext/srv-a", "ext:srv-a"], ["#/ext/edit/srv-a", "ext:srv-a"], ["#/colab/edit/colab:boss", "colabedit:colab:boss"], ["#/colab/edit/colab:boss/members", "colabedit:colab:boss:members"], ["#/hosts/scm/auto", "auto:"], ["#/archived", "arch:"], ["#/pool/new", "pool:"]]) {
      run(C, `nav(${JSON.stringify(href)})`);
      ok(run(C, `route().kind === "host" && route().id === "srv-a"`), `${href} 不应跳走主机底页`);
      ok(run(C, `DKEY === ${JSON.stringify(dk)} && document.getElementById("drw").classList.contains("on")`), `${href} 未打开抽屉 ${dk}`);
      ok(run(C, `document.getElementById("main").scrollTop === 260`), `${href} 打开时丢失滚动位置`);
      ok(run(C, `history.state?.bg === "#/host/srv-a"`), `${href} 未在 history.state 记底页`);
      run(C, "closeDrw()");
      ok(run(C, `location.hash === "#/host/srv-a" && !DKEY && !document.getElementById("drw").classList.contains("on")`), `${href} 关闭后未停回原主机页`);
      ok(run(C, `document.getElementById("main").scrollTop === 260`), `${href} 关闭后丢失滚动位置`);
    }
    const CColab = accCtx({...OV, colab_pools: J("overview_colab.json").colab_pools}, ADMIN_ME, "#/host/srv-a");
    installHist(CColab);
    run(CColab, `document.getElementById("main").scrollTop = 260`);
    for (const [href, dk] of [["#/colab/cu/colab:boss", "colabcu:colab:boss"], ["#/colab/events/colab:boss", "colabevents:colab:boss"]]) {
      run(CColab, `nav(${JSON.stringify(href)})`);
      ok(run(CColab, `route().kind === "host" && route().id === "srv-a"`), `${href} 不应跳走主机底页`);
      ok(run(CColab, `DKEY === ${JSON.stringify(dk)} && document.getElementById("drw").classList.contains("on")`), `${href} 未打开抽屉 ${dk}`);
      ok(run(CColab, `document.getElementById("main").scrollTop === 260`), `${href} 打开时丢失滚动位置`);
      run(CColab, "closeDrw()");
      ok(run(CColab, `location.hash === "#/host/srv-a" && !DKEY && !document.getElementById("drw").classList.contains("on")`), `${href} 关闭后未停回原主机页`);
    }
    // 2) 在 #/me/security 打开 #/ext/new 与 #/hosts/scm/srv/srv-a：背景保持 #/me/security，关闭回 #/me/security（#756：#/me/tokens 已归并进 security）
    run(C, `nav("#/me/security"); nav("#/ext/new")`);
    ok(run(C, `route().kind === "me" && route().tab === "security" && DKEY === "ext:"`), "我的账号页打开外部机抽屉不应跳走");
    run(C, "closeDrw()");
    ok(run(C, `location.hash === "#/me/security" && !DKEY`), "关闭外部机抽屉应回到 #/me/security");
    run(C, `nav("#/hosts/scm/srv/srv-a")`);
    ok(run(C, `route().kind === "me" && route().tab === "security" && DKEY === "srv:srv-a"`), "我的账号页打开服务器详情抽屉不应跳走");
    run(C, "closeDrw()");
    ok(run(C, `location.hash === "#/me/security" && !DKEY`), "关闭服务器详情抽屉应回到 #/me/security");
    // 3) 在总览 #/ 打开 #/pool/new：背景保持总览，关闭回 #/
    run(C, `nav("#/"); nav("#/pool/new")`);
    ok(run(C, `route().kind === "home" && DKEY === "pool:"`), "总览页新建算力池不应跳到 #/pool");
    run(C, "closeDrw()");
    ok(run(C, `location.hash === "#/" && !DKEY`), "总览页关闭算力池抽屉应回到 #/");
    // 4) 在 #/people 打开 #/hosts/scm/auto：背景保持人员页，关闭回 #/people
    run(C, `nav("#/people"); nav("#/hosts/scm/auto")`);
    ok(run(C, `route().kind === "people" && DKEY === "auto:"`), "人员页打开自动运维不应切回主机页");
    run(C, "closeDrw()");
    ok(run(C, `location.hash === "#/people" && !DKEY`), "关闭自动运维抽屉应回到 #/people");
    // 5) 在项目页 #/p/proj-a 打开 #/archived：背景保持项目页 iframe，关闭回 #/p/proj-a
    run(C, `nav("#/p/proj-a"); nav("#/archived")`);
    ok(run(C, `route().kind === "p" && route().id === "proj-a" && FRAME === "proj-a" && DKEY === "arch:"`), "项目页打开已归档抽屉不应跳走");
    run(C, "closeDrw()");
    ok(run(C, `location.hash === "#/p/proj-a" && FRAME === "proj-a" && !DKEY`), "关闭已归档抽屉应留在项目页");
    // 6) 直达抽屉书签（无底页 BG===null）：回退各自默认底页，不白屏，关闭停在默认底页
    for (const [href, kind, tab, back] of [
      ["#/ext/srv-a", "home", undefined, "#/"],
      ["#/colab/edit/colab%3Aboss", "colab", undefined, "#/colab"],
      ["#/colab/edit/colab%3Aboss/members", "colab", undefined, "#/colab"],
      ["#/colab/cu/colab%3Aboss", "colab", undefined, "#/colab"],
      ["#/colab/events/colab%3Aboss", "colab", undefined, "#/colab"],
      ["#/hosts/scm/auto", "hosts", "scm", "#/hosts/scm"],
      ["#/pool/new", "pool", undefined, "#/pool"],
      ["#/people/OWNER", "people", undefined, "#/people"],
    ]) {
      const baseSnap = /^#\/colab\/(cu|events)\//.test(href) ? {...OV, colab_pools: J("overview_colab.json").colab_pools} : OV;
      const D0 = accCtx(baseSnap, ADMIN_ME, href);
      installHist(D0);
      ok(run(D0, `route().kind === ${JSON.stringify(kind)} && route().tab === ${JSON.stringify(tab)} && !!DKEY`), `直达 ${href} 应回退默认底页 ${kind}`);
      run(D0, "closeDrw()");
      ok(run(D0, `location.hash === ${JSON.stringify(back)} && !DKEY`), `直达 ${href} 关闭后应停在 ${back}`);
    }
    // 7) 权限按抽屉类型校验，不因底页是 home 而绕过
    const U = accCtx(OVU, USER_ME, "#/");
    installHist(U);
    run(U, `nav("#/pool/new")`);
    ok(run(U, `!DKEY && !document.getElementById("drw").classList.contains("on")`), "普通用户在总览打开 #/pool/new 不应绕过管理员校验");
    run(U, `nav("#/hosts/scm/auto")`);
    ok(run(U, `!DKEY && !document.getElementById("drw").classList.contains("on")`), "普通用户在总览打开 #/hosts/scm/auto 不应绕过管理员校验");
    // 8) 在非 fleet 底页打开人员账号抽屉时，accLeave 同样按抽屉类型追踪并清理一次性设置码原文
    const P1 = accCtx(OV, ADMIN_ME, "#/host/srv-a");
    installHist(P1);
    run(P1, `nav("#/people/OWNER/account"); ACC.show = {page: "users", k: "code", where: "list", name: "amy", v: "host-bg-secret"}; const v0 = ACC.visit; closeDrw(); globalThis.__v1 = ACC.visit; nav("#/people/OWNER/account"); globalThis.__v2 = ACC.visit; globalThis.__v0 = v0;`);
    ok(run(P1, `ACC.show === null && __v1 > __v0 && __v2 > __v1`), "非 fleet 底页关闭人员账号抽屉应清理 ACC.show 并推进 ACC.visit");
  });
  t("common", "租期：「一天内到期」只由 leaseSoon 判，带配色的只由 leaseHtml 出；页面上别处不再算 lease_end - now", () => {
    ok(!/lease_end\s*-\s*(now|D\.generated)\b/.test(ovSrc), "还有自己算租期剩余的：" + (/.{0,60}lease_end\s*-\s*(now|D\.generated).{0,40}/.exec(ovSrc) || [])[0]);
    ok((ovSrc.match(/< 86400/g) || []).length === 1, "「< 86400」出现在 leaseSoon 之外");
    const tinted = ovSrc.split("\n").filter(l => /lease/i.test(l) && l.includes("color:var(--bad)"));
    ok(tinted.length === 1 && tinted[0].startsWith("const leaseHtml"), "租期的红色配色不只在 leaseHtml：\n" + tinted.map(l => l.slice(0, 120)).join("\n"));
    const r = run(O, `[leaseSoon(D.generated + 3600), leaseSoon(D.generated + 3 * 86400), leaseSoon(D.generated - 5), leaseSoon(null), leaseSoon(undefined),
      leaseHtml(D.generated + 3600), leaseHtml(D.generated + 3 * 86400, "租期"), leaseHtml(D.generated - 5, "租期"), leaseRem(D.generated + 3600), leaseText({lease_end: null}), leaseLeft(D.generated + 7)]`);
    ok(r[0] === true && r[1] === false && r[2] === true && r[3] === false && r[4] === false, "leaseSoon：" + JSON.stringify(r.slice(0, 5)));
    ok(r[5] === `剩 <b style="color:var(--bad)">${run(O, "dur(3600)")}</b>`, r[5]);
    ok(r[6] === `租期剩 <b style="">${run(O, "dur(3 * 86400)")}</b>`, r[6]);
    ok(r[7] === `<b style="color:var(--bad)">租期已过</b>` && r[8] === `剩 ${run(O, "dur(3600)")}` && r[9] === "" && r[10] === 7, JSON.stringify(r.slice(7)));
    // 总览 KPI、主机表、组内指标与卡片都经 leaseHtml
    const h = page(O, "#/"); has(h, `<div class="k"><span class="kt">最早到期租期</span><span class="kh">明细</span></div><div class="v">${run(O, "leaseHtml(D.hosts.filter(h => h.lease_end).sort((a, b) => a.lease_end - b.lease_end)[0].lease_end)")}</div>`, "KPI");
    has(h, run(O, 'leaseHtml(D.hosts[0].lease_end, "租期")'), "主机表");
    const f = page(O, "#/hosts/scm"); ok(f.includes("租期剩 <b"), "组内卡片的租期不经 leaseHtml");
    ok(/(下一个到期|最早到期)<\/span><b style="">(剩 <b style="[^"]*">[^<]+<\/b> · |<b style="color:var\(--bad\)">已过<\/b> · |—)/.test(f), "组内指标「下一个到期」不经 leaseHtml");
  });
  t("common", "主机名只有三种：短名 hostShort（表格的主机列、时间线、KPI 的注）、全名 h.label、组内 fName；表格里借来的主机写「借 EVA」", () => {
    once("hostShort");
    // srv-a 的任务、等待、已跑完与临时指令都挂到借来的 srv-b 上：主机列该写「借 OWNER」
    const r = run(O, `(() => { const [a, b] = D.hosts; const jb = {...a.status.running[0], h: b}; const ws = a.status.waiting.map(w => ({...w, h: b}));
      return [jobsTable([jb], true), waitingTable(ws, true), doneTable([{...a.done[0], h: b}], true), rankTip(ws[1], ws), ovrTable([{...a.status.overrides[0], h: b}], true)]; })()`);
    has(r[0], `>${run(O, "hostShort(D.hosts[1])")}</a>`, "jobsTable 主机列"); ok(!r[0].includes(">srv-b</a>"), "jobsTable 还写 id");
    has(r[1], `<td class="nw">借 OWNER</td>`, "waitingTable 主机列"); has(r[2], `<td class="nw">借 OWNER</td>`, "doneTable 主机列"); has(r[3], "借 OWNER 上在等的", "rankTip");
    has(r[4], `<td class="nw" data-label="主机">借 OWNER</td>`, "ovrTable 主机列");
    has(page(O, "#/"), `${run(O, "esc(hostShort(D.hosts.filter(h => h.lease_end).sort((a, b) => a.lease_end - b.lease_end)[0]))")} · `, "KPI 的注");
  });
  t("common", "车道名只有 common.js 的 laneName(车道, 主机表)：几台主机时加主机短名、后面接清单名（laneLabel）；工作台的车道标签取快照里 projects[].lanes 的 label", () => {
    once("laneName"); once("laneLabel");
    ok(!/\blname\b/.test(ovSrc) && !/const laneName = l =>/.test(pgSrc), "旧的 lname / 单参数 laneName 还在");
    ok(!/\blaneName\((?![^)]*D\.hosts\))/.test(pgSrc.replace(/^const laneName = .*$/m, "")), "项目页有没带主机表的 laneName 调用：" + (/laneName\([^)]*\)/.exec(pgSrc.replace(/^const laneName = .*$/m, "")) || [])[0]);
    ok(run(O, 'laneName({host: "srv-b", label: "车道 1"}, D.hosts)') === "借 OWNER 车道 1");
    ok(run(O, 'laneName({host: "srv-a", label: "车道 1"}, D.hosts)') === "srv-a 车道 1");
    ok(run(O, 'laneName({host: "srv-a", label: "车道 1"}, [D.hosts[0]])') === "车道 1", "只有一台主机还加了前缀");
    ok(run(O, 'laneName({host: "没有的", label: "车道 9"}, D.hosts)') === "没有的 车道 9", "主机表里没有的按 id");
    // 车道名后面接清单名（清单文件名去掉扩展名，#47）；没有清单路径的（对不上快照的、自动发现还没读到的）只写 label
    ok(run(O, 'laneName({host: "srv-a", label: "车道 2 训练", queue: "jobs/a6000.txt"}, D.hosts)') === "srv-a 车道 2 训练 · a6000");
    ok(run(O, 'laneLabel({host: "srv-a", label: "车道 2", queue: "q.v2.txt"})') === "车道 2 · q.v2", "laneLabel 不带主机、只去最后一个扩展名");
    // 任务卡头部「推演里排不上」的提示：车道按快照的 label 加清单名写（proj-b 在 srv-a 的车道 2）
    const h = page(O, "#/"); has(h, "srv-a 车道 2 · b：推演到 7 天后还没轮到", "stuck 文字");
    has(page(O, "#/host/srv-a"), "车道 2 · b：推演到 7 天后还没轮到", "主机页只有一台：不加主机名");
    ok(run(P, "D.lanes.map(l => laneName(l, D.hosts) === (D.hosts.length > 1 ? hostShort(D.hosts.find(h => h.id === l.host) || {id: l.host}) + ' ' : '') + laneLabel(l)).every(Boolean)"));
    has(app(P), run(P, "esc(laneName(D.lanes[0], D.hosts))"), "项目页车道名");
  });
  t("common", "普通主机配置 short 后 hostShort 与总览/项目页统一优先显示 short，借用机/算力池/临时机与未配 short 不变", () => {
    ok(run(O, 'hostShort({id: "node-long-id", label: "长名（A6000）", short: " n08 "})') === "n08", "普通短名去空白");
    ok(run(O, 'hostShort({id: "node-long-id", label: "长名（A6000）", short: "n08"}, {top: true})') === "n08", "top:true 同样优先 short");
    ok(run(O, 'hostShort({id: "node-long-id", label: "长名（A6000）", short: "   "})') === "node-long-id", "空白 short 回退 id");
    ok(run(O, 'hostShort({id: "node-long-id", label: "长名（A6000）", short: "   "}, {top: true})') === "长名", "空白 short top 回退去括号 label");
    ok(run(O, 'hostShort({id: "srv-b", label: "节点（借 OWNER）", short: "n08", borrow: {holder: "OWNER"}})') === "借 OWNER", "借用机忽略 short");
    ok(run(O, 'hostShort({id: "pool:a", label: "A 池", short: "n08", pool: true})') === "A 池", "算力池忽略 short");
    ok(run(O, 'hostShort({id: "colab-t4-01", label: "Colab T4（临时）", short: "n08", caps: {source: "ephemeral", link: "push"}})') === "临时 colab-t4-01", "临时机忽略 short");
    ok(run(O, 'hostShort({id: "ret-2", label: "旧节点（A6000）", short: "   "}, {fallbackLabel: true})') === "旧节点（A6000）", "fallbackLabel 空白 short 回退 label");
    ok(run(O, 'hostShort({id: "ret-2", label: "旧节点（A6000）", short: " r02 "}, {fallbackLabel: true})') === "r02", "fallbackLabel 优先 short");
    ok(run(O, 'hostShort({id: "pool:x", label: "共享池X", short: "ignored", pool: true}, {fallbackLabel: true})') === "共享池X", "fallbackLabel 池项忽略 short");
    const OS = ovCtx(OV, RR);
    const r = run(OS, `(() => {
      const a = {...D.hosts[0], short: "n08"};
      const origA = D.hosts[0];
      const origRegs = D.regs;
      D.hosts[0] = a;
      D.regs = [
        {host: "ret-1", label: "旧节点（A6000）", short: "r01", state: "returned", queues: []},
        {host: "ret-2", label: "旧节点二", state: "returned", queues: []},
        {host: "pool:x", label: "共享池X", short: "ignored", state: "pool", queues: []},
        ...(D.regs || []),
      ];
      const out = [
        jobsTable([{...a.status.running[0], h: a}], true),
        waitingTable([{...a.status.waiting[0], h: a}], true),
        cardLab(a, a.status.info.gpus[0], 0, 20, {L: 120}, true),
        regHost("ret-1"),
        regHost("ret-2"),
        regHost("pool:x"),
        laneName({host: a.id, label: "车道 1"}, D.hosts),
      ];
      D.hosts[0] = origA;
      D.regs = origRegs;
      return out;
    })()`);
    has(r[0], ">n08</a>", "jobsTable 优先 short");
    has(r[1], ">n08</td>", "waitingTable 优先 short");
    has(r[2], ">n08<", "总览时间线左栏 cardLab 优先 short");
    ok(r[3] === "r01", "regHost 回退 regs[].short");
    ok(r[4] === "旧节点二", "regHost 无 short 时回退 label");
    ok(r[5] === "共享池X", "regHost 池项忽略 short");
    ok(r[6] === "n08 车道 1", "laneName 优先 short");
    const top = run(P, `(() => {
      const orig = D.hosts[0];
      D.hosts[0] = {...orig, short: "n08"};
      const html = topline();
      D.hosts[0] = orig;
      return html;
    })()`);
    has(top, "n08", "项目页顶栏优先 short");
  });
  t("common", "本机存的设置只有 common.js 的 mkStore；工作台键名不变（labmon:…），项目页按稳定 ID + 查看者隔离，sessionStorage 与 localStorage 分开", () => {
    once("mkStore");
    for (const [src, what] of [[ovSrc, "工作台"], [pgSrc, "项目页"]]) ok(!/(localStorage|sessionStorage)\.(getItem|setItem)\(/.test(src), what + " 还直接读写 Storage");
    ok(!/\bstore\.(l?get|l?set)\b/.test(pgSrc), "项目页还有旧的 store.*");
    const a = run(O, '(() => { const s = mkStore("t:"); s.set("k", [1]); return [localStorage.getItem("t:k"), s.get("k")[0], s.get("z", 9)]; })()');
    ok(JSON.stringify(a) === '["[1]",1,9]', JSON.stringify(a));
    run(O, 'ST.set("fold", {home: true})'); ok(O.localStorage.getItem("labmon:fold") === '{"home":true}', "工作台的键名变了");
    run(P, 'LS.set("filter", "all"); SS.set("scroll", 5)');
    const key = run(P, "KEY");
    const wantKey = "labmon:p:" + encodeURIComponent(PJ.id) + ":u:boss:";
    ok(key === wantKey, `预期 ${wantKey}，实际 ${key}`);
    ok(P.localStorage.getItem(key + "filter") === '"all"' && P.localStorage.getItem(key + "scroll") == null, "项目页 localStorage 的键名或分工变了");
    ok(P.sessionStorage.getItem(key + "scroll") === "5" && P.sessionStorage.getItem(key + "filter") == null, "项目页 sessionStorage 的键名或分工变了");
    ok(run(P, 'SS.get("scroll", 0)') === 5 && run(P, 'LS.get("nope", 7)') === 7);
  });
  t("common", "#1213 全站唯一「未配手机推送」引导组件 pushRecommendBanner / isPushConfigured 只在 common.js 一份，带 XSS 与无痕存储兜底", () => {
    once("isPushConfigured");
    once("pushRecommendBanner");
    const C = mkCtx(ovSrc, OV, {filename: "overview.js", me: {...ADMIN_ME, push_configured: false, push: {set: false}}});
    ok(run(C, "isPushConfigured()") === false, "未配推送应返回 false");
    ok(run(C, "isPushConfigured({push_configured: true})") === true, "仅 push_configured=true 应返回 true");
    ok(run(C, "isPushConfigured({push: {set: true}})") === true, "push.set=true 应返回 true");
    const h = run(C, `pushRecommendBanner({scene: "demo_xss", reason: "提醒" + ${JSON.stringify(ctx.BAD)}, href: "javascript:alert(1)"})`);
    ctx.clean(h, "pushRecommendBanner XSS 转义");
    has(h, 'href="#/me/push"', "非法 href 必须安全回落至 #/me/push");
    has(h, 'data-push-rec="demo_xss"');
    has(h, 'data-push-rec-dismiss="demo_xss"');
    // 禁用/抛错 localStorage 兜底：不抛错且当前会话点击暂不提示后仍收起
    const B = mkCtx(ovSrc, OV, {filename: "overview.js", me: {...ADMIN_ME, push_configured: false}});
    run(B, 'localStorage.getItem = () => { throw new Error("blocked"); }; localStorage.setItem = () => { throw new Error("blocked"); };');
    has(run(B, 'pushRecommendBanner({scene: "incog", reason: "测试无痕兜底"})'), 'data-push-rec="incog"');
    run(B, 'dismissPushRecommend("incog")');
    ok(run(B, 'pushRecommendBanner({scene: "incog", reason: "测试无痕兜底"})') === "", "禁用 storage 时内存兜底也应保持已收起");
    // 离线 file:// 与未登录静默
    const F = mkCtx(ovSrc, OV, {filename: "overview.js", protocol: "file:", me: null});
    ok(run(F, 'pushRecommendBanner({scene: "offline", reason: "离线不展示"})') === "", "离线 file:// 必须静默");
  });
  t("common", "#1479 pushRecommendBanner / dismissPushRecommend 支持 ttlMs 限时暂隐与 target=_top 白名单", () => {
    const C = mkCtx(ovSrc, OV, {filename: "overview.js", me: {...ADMIN_ME, push_configured: false, push: {set: false}}});
    const ttl = 86400000;
    const h = run(C, `pushRecommendBanner({scene: "ttl_demo", reason: "提醒", href: "../../#/me/push", target: "_top", ttlMs: ${ttl}, dismissLabel: "今天先不提示"})`);
    has(h, 'href="../../#/me/push"');
    has(h, 'target="_top"');
    has(h, `data-push-rec-ttl="${ttl}"`);
    has(h, ">今天先不提示</button>");
    const hBadTgt = run(C, `pushRecommendBanner({scene: "ttl_bad", reason: "提醒", target: "_blank"})`);
    ok(!hBadTgt.includes('target='), "非 _top target 应忽略");
    // 点击限时收起按钮写入毫秒时间戳，到期后自动恢复，旧永久标记 1 不拦自动恢复
    const savedBtn = {
      dataset: {pushRecDismiss: "ttl_demo", pushRecTtl: String(ttl)},
      getAttribute: k => k === "data-push-rec-dismiss" ? "ttl_demo" : k === "data-push-rec-ttl" ? String(ttl) : null,
      closest: q => q === "[data-push-rec-dismiss]" ? savedBtn : null,
    };
    fire(C, "click", savedBtn);
    const rawTs = Number(C.localStorage.getItem("labmon_push_dismiss_ttl_demo"));
    ok(Number.isFinite(rawTs) && rawTs > 1e11, "ttlMs 模式应存毫秒时间戳，实际：" + rawTs);
    ok(run(C, `pushRecommendDismissed("ttl_demo", ${ttl})`) === true, "TTL 未过期应处于已收起态");
    const CExp = mkCtx(ovSrc, OV, {filename: "overview.js", me: {...ADMIN_ME, push_configured: false}});
    CExp.localStorage.setItem("labmon_push_dismiss_ttl_demo", String(Date.now() - ttl - 1000));
    ok(run(CExp, `pushRecommendDismissed("ttl_demo", ${ttl})`) === false, "超过 TTL 后应自动恢复显示");
    CExp.localStorage.setItem("labmon_push_dismiss_ttl_old", "1");
    ok(run(CExp, `pushRecommendDismissed("ttl_old", ${ttl})`) === false, "带 ttlMs 时旧永久标记 1 不应阻断恢复");
    ok(run(CExp, `pushRecommendDismissed("ttl_old")`) === true, "不传 ttlMs 时维持原有永久标记兼容");
    // dismissible: false 忽略暂隐状态且不渲染关闭按钮
    run(CExp, 'dismissPushRecommend("perm_demo")');
    const hPerm = run(CExp, `pushRecommendBanner({scene: "perm_demo", reason: "常驻引导", ttlMs: ${ttl}, dismissible: false})`);
    has(hPerm, 'data-push-rec="perm_demo"', "dismissible=false 即使已暂隐仍应展示");
    ok(!hPerm.includes("data-push-rec-dismiss"), "dismissible=false 不得渲染关闭按钮");
    ok(!hPerm.includes("data-push-rec-ttl"), "dismissible=false 不得附带 ttl 属性");
  });
  t("common", "#1251/#1266 全站 24 色高对比色板、活跃优先占前 12 主色、person_colors 优先消费与离线/旧快照无碰撞兜底", () => {
    once("personColor");
    once("buildPersonColorFallback");
    // 1) MEMBER_PALETTE 为 24 色高对比无重复纯彩（前 12 黄金主色 + 12 扩展区分色）
    const pal = run(O, "MEMBER_PALETTE");
    ok(Array.isArray(pal) && pal.length === 24 && new Set(pal.map(c => c.toUpperCase())).size === 24, "MEMBER_PALETTE 应为 24 个互异纯彩色：" + JSON.stringify(pal));
    // 2) 优先消费 D.person_colors / TIMELINE_STORE.person_colors / EV.person_colors
    const S1 = clone(OVU);
    S1.person_colors = {AA1: "#2E7DD1", BB2: "#E06D2B", CC3: "#7C5CE0", DD4: "#169C72", EE5: "#D44A86"};
    const C1 = mkCtx(ovSrc, S1, {filename: "overview.js", me: USER_ME});
    ok(run(C1, `personColor("AA1") === "#2E7DD1" && personColor("EE5") === "#D44A86"`), "personColor 应优先消费 D.person_colors");
    run(C1, `TIMELINE_STORE.fullColors = {Hist9: "#C78A16"};`);
    ok(run(C1, `personColor("Hist9") === "#C78A16"`), "personColor 应消费按需 TIMELINE_STORE.fullColors");
    const P1 = pjCtx(PJ, {events: {}, occ: {}, colors: {}, person_colors: {Bob: "#B84A39", Dave: "#0C8FA8"}});
    ok(run(P1, `personColor("Bob") === "#B84A39" && personColor("Dave") === "#0C8FA8"`), "项目页 personColor 应优先消费 EV.person_colors");
    // 3) 无 person_colors 旧快照下：多组 5 名短名成员零撞色（含快照收集与单点动态探测两种路径）
    for (const group of [
      ["AA1", "BB2", "CC3", "DD4", "EE5"],
      ["LX1", "MY2", "NZ3", "OA4", "PB5"],
      ["Z01", "Z02", "Z03", "Z04", "Z05", "Z06", "Z07", "Z08"],
    ]) {
      const S2 = clone(OVU);
      delete S2.person_colors;
      S2.disk = null;
      S2.occ = {[S2.hosts[0].id]: group.map((p, i) => ({other: true, person: p, p: null, n: "他人占用", g: [i % 2], st: "done", t0: NOW - 3600, t1: NOW - 1800}))};
      const C2 = mkCtx(ovSrc, S2, {filename: "overview.js", me: USER_ME});
      const cols = run(C2, `${JSON.stringify(group)}.map(n => personColor(n))`);
      ok(new Set(cols).size === group.length, `无 person_colors 快照下 ${group.join(",")} 不得撞同色：` + JSON.stringify(cols));
      // 单点空快照探测同样零碰撞且重复调用稳定
      const C3 = mkCtx(ovSrc, {...S2, occ: {}, hosts: [], pool: null, sched: null}, {filename: "overview.js", me: USER_ME});
      const dynCols1 = run(C3, `${JSON.stringify(group)}.map(n => personColor(n))`);
      const dynCols2 = run(C3, `${JSON.stringify(group)}.map(n => personColor(n))`);
      ok(new Set(dynCols1).size === group.length && JSON.stringify(dynCols1) === JSON.stringify(dynCols2),
        `空快照动态兜底 ${group.join(",")} 应零撞色且稳定：` + JSON.stringify(dynCols1));
    }
    // 4) buildPersonColorFallback 冲突迁移、旧色板迁移与旧灰排除 + 18/24/30 人活跃优先与休眠复用
    const fb = run(O, `buildPersonColorFallback(["M1", "M2", "M3", "M4"], {M1: "#1D9E75", M2: "#139C6E", M3: "#888780", M4: "#D85A30"})`);
    ok(fb.M1 === "#139C6E" && fb.M2 !== "#139C6E" && fb.M3 !== "#888780" && fb.M4 === "#E86A17" && new Set([fb.M1, fb.M2, fb.M3, fb.M4]).size === 4,
      "buildPersonColorFallback 应将旧色迁入新 24 色、修复同色冲突并迁出旧灰：" + JSON.stringify(fb));
    const prioRes = run(O, `(() => {
      const dorm12 = Array.from({length: 12}, (_, i) => "A_D" + String(i + 1).padStart(2, "0"));
      const act6 = Array.from({length: 6}, (_, i) => "Z_A" + String(i + 1).padStart(2, "0"));
      const ex12 = Object.fromEntries(dorm12.map((n, i) => [n, MEMBER_PALETTE[i]]));
      const r18 = buildPersonColorFallback([...dorm12, ...act6], ex12, [], act6);
      const p24 = Array.from({length: 24}, (_, i) => "M" + String(i + 1).padStart(2, "0"));
      const r24 = buildPersonColorFallback(p24, null, [], p24.slice(18));
      const dorm18 = Array.from({length: 18}, (_, i) => "A_D" + String(i + 1).padStart(2, "0"));
      const act12 = Array.from({length: 12}, (_, i) => "Z_A" + String(i + 1).padStart(2, "0"));
      const r30 = buildPersonColorFallback([...dorm18, ...act12], null, [], act12);
      const prim = new Set(MEMBER_PALETTE.slice(0, 12));
      return {
        u18: new Set(Object.values(r18)).size,
        act6Prim: act6.every(n => prim.has(r18[n])) && new Set(act6.map(n => r18[n])).size === 6,
        u24: new Set(Object.values(r24)).size,
        act12U: new Set(act12.map(n => r30[n])).size,
        dormNoActHit: dorm18.every(n => !prim.has(r30[n])),
      };
    })()`);
    ok(prioRes.u18 === 18 && prioRes.act6Prim && prioRes.u24 === 24 && prioRes.act12U === 12 && prioRes.dormNoActHit,
      "24 色离线兜底应满足 18 人 6 活跃占前 12 主色、24 人 0 碰撞、30 人超容仅休眠复用：" + JSON.stringify(prioRes));
    // 5) 管理员算力池实时资源水位条（显存/CPU/内存）与顶部成员条统一走所属人主色，不与项目色分裂
    const PA = clone(OV);
    PA.person_colors = {OWNER: "#139C6E", PERSON3: "#E86A17"};
    PA.colors = {"proj-a": "#7C4DFF", "proj-member": "#D83A84"};
    PA.proj_meta = {"proj-a": {title: "Alpha", person: "OWNER"}};
    const CA = accCtx(PA, ADMIN_ME, "#/pool");
    const poolHtml = page(CA, "#/pool");
    const ownerCol = run(CA, `poolMemColor("OWNER")`);
    has(poolHtml, `background-color:${ownerCol}`, "管理员算力池页实时显存/CPU/内存水位条应与顶部 OWNER 人色严格一致");
    ok(!poolHtml.includes("background-color:#7C4DFF"), "管理员算力池水位条不得回退与人色脱节的项目色");
    // 6) 普通用户算力池：顶部「我的在用」条与图例、成员实时用量 .pm-row.is-self 高亮/进度条、机架卡槽均统一消费本人主色（绝不混入蓝色 var(--accent)）
    const PU = clone(OVU);
    PU.person_colors = {OWNER: "#139C6E", PERSON3: "#D83A84", Carol: "#E86A17"};
    PU.colors = {"proj-a": "#139C6E"};
    PU.pool = {
      pools: [{
        id: "shared", host_id: "pool", label: "共有算力池", exclusive: false, gpus: 2, free_gpus: 0, sched_free_gpus: 0, online: 1, total: 1, running: 2, queued: 1,
        hosts: [{id: PU.hosts[0].id, label: PU.hosts[0].label, online: true, gpus: 2, free_gpus: 0, running: 2, queued: 1}],
        my_stat: {gpus: 1, running: 1, queued: 0, weight: 1, deserved_all: 0.7, active: true},
        user_stats: [
          {self: true, user: "amy", name: "OWNER", gpus: 1.0, running: 1, queued: 0, weight: 1, deserved: 0.7, active: true},
          {other: true, name: "PERSON3", gpus: 1.0, running: 1, queued: 1, weight: 1, deserved: 0.7, active: true},
        ],
      }],
    };
    const CU = accCtx(PU, {...USER_ME, name: "amy", fleet_person: "OWNER", pools: ["pool"], pool_member: true}, "#/pool");
    const uPoolHtml = page(CU, "#/pool");
    has(uPoolHtml, `style="background:#139C6E"></i>我的在用`, "普通用户算力池顶部图例「我的在用」应使用本人主色");
    has(uPoolHtml, `class="pm-row is-self" style="--pc:#139C6E"`, "普通用户成员实时用量本人行左侧高亮应使用本人主色");
    ok(!uPoolHtml.includes("background-color:var(--accent)") && !uPoolHtml.includes("background:var(--accent)"),
      "普通用户算力池有本人主色时不得回退写死的 var(--accent)");
  });

  ta("overview", "权重胶囊（#143、#280）：连点不锁按钮并 350ms 防抖合并、立即联动应得份额、不强制整页 collect、旧回包不覆盖新值、失败优雅回滚、支持内联输入自定义权重", async () => {
    const O = ovCtx(OV, RR);
    run(O, `SF = []; REQS = []; WTM = new Map(); WID = 0;
      setTimeout = (f, ms) => { if (ms === W_DEBOUNCE_MS) { const id = ++WID; WTM.set(id, f); return id; } return 0; };
      clearTimeout = id => { WTM.delete(id); };
      fetch = (u, o) => {
        const body = o?.body ? JSON.parse(o.body) : null;
        SF.push([u, body]);
        return new Promise(res => REQS.push({u, body, res}));
      };`);
    const wVal = () => run(O, `swVal(D.sched.projects.find(p => p.id === "proj-a"))`);
    const due = id => run(O, `(/\\/ (\\d+)%/.exec(shareBar(D.sched.projects.find(p => p.id === "${id}"))) || [])[1]`);
    const drain = () => new Promise(r => setImmediate(r));
    // 1) 连点 + 三次（1 -> 1.5 -> 2 -> 3）：不锁按钮、份额立即联动（3 ÷ (3+2) = 60%），防抖只保留最后一次
    run(O, `schedAct("wu", "proj-a"); schedAct("wu", "proj-a"); schedAct("wu", "proj-a")`);
    ok(wVal() === 3, "连点 3 次应立即乐观更新到 3：" + wVal());
    ok(due("proj-a") === "60" && due("proj-b") === "40", `份额未即时联动：a=${due("proj-a")}% b=${due("proj-b")}%`);
    ok(run(O, "SF.length") === 0 && run(O, "WTM.size") === 1, "防抖合并后应只剩 1 个待发定时");
    // 防抖触发：只发一次 weight=3
    run(O, `[...WTM.values()].forEach(f => f()); WTM.clear()`);
    ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["sched/weight", {project: "proj-a", weight: 3}]]), "防抖后应只发最后目标值：" + run(O, "JSON.stringify(SF)"));
    // 2) 请求在途期间继续点 + 到 4：按钮不锁、乐观值立即变成 4；此时旧请求(3)失败回包绝不覆盖新值(4)
    run(O, `schedAct("wu", "proj-a")`);
    ok(wVal() === 4, "在途期间继续点击应立即升到 4：" + wVal());
    run(O, `REQS.shift().res({ok: false, json: () => Promise.resolve({error: "旧请求超时"})})`);
    await drain();
    ok(wVal() === 4 && run(O, "SMSG") === null, "旧请求失败回包覆盖了新值或提示");
    // 防抖触发发 weight=4 并成功：不触发 collectNow(true)
    run(O, `[...WTM.values()].forEach(f => f()); WTM.clear()`);
    run(O, `REQS.shift().res({ok: true, json: () => Promise.resolve({msg: "把 proj-a 的调度权重改成 4：worker 约 1 分钟内生效"})})`);
    await drain();
    ok(!run(O, "SF.some(x => x[0].startsWith('collect'))"), "写回成功后不应强制调用 collectNow(true)");
    ok(wVal() === 4 && /改成 4/.test(run(O, "SMSG")), "成功回执异常：" + run(O, "SMSG"));
    // 3) 再点 + 到 5 但后端失败：优雅回滚到上一次已确认权重 4，份额同步回滚
    run(O, `schedAct("wu", "proj-a"); [...WTM.values()].forEach(f => f()); WTM.clear()`);
    run(O, `REQS.shift().res({ok: false, json: () => Promise.resolve({error: "写不了"})})`);
    await drain();
    ok(wVal() === 4 && /改权重没成：写不了/.test(run(O, "SMSG")), "失败未回滚到上一次确认值 4：" + wVal() + " / " + run(O, "SMSG"));
    ok(due("proj-a") === "67", "回滚后应得份额应恢复 4 ÷ 6 ≈ 67%：" + due("proj-a"));
    // 4) 快照同步到 4 后 swCur 自动清理 SWB
    run(O, `D.sched.projects.find(p => p.id === "proj-a").w = 4`);
    ok(wVal() === 4 && !run(O, 'SWB.has("proj-a")'), "快照确认后应自动收掉 SWB");
    // 5) 内联输入自定义权重：点击数值渲染输入框、Esc 取消、非法值拦截、合法值生效
    run(O, `schedAct("we", "proj-a")`);
    has(run(O, `schedW(D.sched.projects.find(p => p.id === "proj-a"))`), 'data-win="proj-a"', "点击权重数值应出现内联输入框");
    run(O, `schedWCancel()`);
    ok(run(O, "WED") === null && wVal() === 4, "Esc 取消应退出编辑且不改值");
    run(O, `schedAct("we", "proj-a"); schedWCommit("proj-a", "0")`);
    ok(wVal() === 4 && /0 到 1000/.test(run(O, "SMSG")), "非法权重 0 应拦截并提示");
    run(O, `schedAct("we", "proj-a"); schedWCommit("proj-a", "×2.5")`);
    ok(wVal() === 2.5, "内联输入 2.5 应立即乐观生效：" + wVal());
    run(O, `[...WTM.values()].forEach(f => f()); WTM.clear()`);
    ok(run(O, "SF.at(-1)[1].weight") === 2.5, "内联输入防抖后应提交 2.5");
  });

  registerPostAndNetworkRetries(ctx);

  registerOverviewPolling(ctx);

  ta("project", "项目页 ETag/304 跳过解析与重绘、visibilitychange 后台暂停与切回前台补拉（#460）", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P, `
      CALLS = []; REDRAWS = 0; EVOK = true; lastDraw = Date.now();
      const _rd0 = redraw;
      redraw = () => { REDRAWS++; return _rd0(); };
      fetch = (u, o) => {
        CALLS.push([u, o?.headers?.["If-None-Match"] || null]);
        if (CALLS.length === 1) {
          return Promise.resolve({
            ok: true, status: 200,
            headers: {get: k => k.toLowerCase() === "etag" ? '"pg-v1"' : null},
            json: async () => ({...JSON.parse(JSON.stringify(D)), generated: D.generated + 5}),
          });
        }
        return Promise.resolve({
          ok: false, status: 304,
          headers: {get: k => k.toLowerCase() === "etag" ? '"pg-v1"' : null},
          json: async () => { throw new Error("304 不应调用 json()"); },
        });
      };
    `);
    await run(P, "poll()");
    ok(run(P, "REDRAWS") === 1 && run(P, 'ETAGS["snapshot.json"]') === '"pg-v1"', "项目页首次 200 应记录 ETag 并重画");
    await run(P, "poll()");
    ok(run(P, "REDRAWS") === 1 && run(P, "CALLS.filter(c => c[0].startsWith('snapshot.json')).at(-1)[1]") === '"pg-v1"', "项目页 304 应带 If-None-Match 并跳过重画");
    run(P, `
      IVS = new Map(); NID = 0; CALLS = [];
      setInterval = (fn, ms) => { const id = ++NID; IVS.set(id, {fn, ms}); return id; };
      clearInterval = id => { IVS.delete(id); };
      document.hidden = true;
    `);
    fire(P, "visibilitychange", P.document);
    ok(run(P, "IVS.size") === 0, "项目页切后台应暂停轮询");
    run(P, "document.hidden = false");
    fire(P, "visibilitychange", P.document);
    await new Promise(r => setImmediate(r));
    ok(run(P, "CALLS.length") >= 1 && run(P, "CALLS[0][0]") === "snapshot.json?lite=1" && run(P, "CALLS[0][1]") === '"pg-v1"',
      "项目页切回前台应立即带 If-None-Match 补拉：" + run(P, "JSON.stringify(CALLS)"));
    ok(run(P, "IVS.size") === 1, "项目页切回前台应恢复轮询");
    run(P, "document.hidden = true");
    fire(P, "visibilitychange", P.document);
    ok(run(P, "IVS.size") === 0, "项目页再次切后台应暂停轮询");
  });

  registerProjectFramePolling(ctx);

  ta("overview", "#519 折叠记录卡不偷跑 /records.json、记录页 etagFetch 304 跳过重绘与顶栏/侧栏 diff 防回流", async () => {
    const reqs = [];
    const O = mkCtx(ovSrc, OV, {
      hash: "#/", filename: "overview.js",
      fetch: (u, o) => {
        reqs.push([u, o?.headers?.["If-None-Match"] || null]);
        if (u.startsWith("records.json")) {
          if (o?.headers?.["If-None-Match"] === '"log-v1"') {
            return Promise.resolve({ok: false, status: 304, headers: {get: () => '"log-v1"'}, json: async () => { throw new Error("304"); }});
          }
          return Promise.resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? '"log-v1"' : null},
            json: async () => ({rows: RR.rows || [], more: false, cats: RR.cats || {}})});
        }
        return new Promise(() => {});
      },
    });
    ok(!reqs.some(([u]) => u.startsWith("records.json")), "首页记录卡默认折叠时不应发 /records.json：" + JSON.stringify(reqs));
    // 切到记录页：首次拉取列表与 cats_only=1 解耦并发，定时刷新（mode="new"）60s 内不发 cats_only=1，超 60s 定期刷新 cats_only=1；换筛选 A→B→A 清除旧 ETag 不因 304 错留 B 的数据
    run(O, 'location.hash = "#/log"; render(true)');
    await new Promise(r => setImmediate(r));
    const initReqs = reqs.filter(([u]) => u.startsWith("records.json"));
    const firstList = initReqs.find(([u]) => !u.includes("cats_only=1"));
    const firstCats = initReqs.find(([u]) => u.includes("cats_only=1"));
    ok(firstList && !firstList[0].includes("cats=1"), "首次进记录页列表请求不应带 cats=1：" + JSON.stringify(initReqs));
    ok(!!firstCats, "首次进记录页应并发单独拉取 cats_only=1：" + JSON.stringify(initReqs));
    const nBeforeNew = reqs.length;
    run(O, 'D.generated += 15; render(false)');
    await new Promise(r => setImmediate(r));
    const newReqs = reqs.slice(nBeforeNew).filter(([u]) => u.startsWith("records.json"));
    ok(newReqs.length === 1 && !newReqs[0][0].includes("cats=1") && !newReqs[0][0].includes("cats_only=1"),
      "记录页 60s 内定时增量刷新不应重复拉取角标：" + JSON.stringify(newReqs));
    const nBeforeTtl = reqs.length;
    run(O, 'LOG.catsAt -= LOG_CATS_TTL_MS + 1000; D.generated += 15; render(false)');
    await new Promise(r => setImmediate(r));
    const ttlReqs = reqs.slice(nBeforeTtl).filter(([u]) => u.startsWith("records.json"));
    ok(ttlReqs.some(([u]) => !u.includes("cats=1") && !u.includes("cats_only=1")) && ttlReqs.some(([u]) => u.includes("cats_only=1")),
      "超过 60s 后定时刷新应并发补刷 cats_only=1 且列表不带 cats=1：" + JSON.stringify(ttlReqs));
    run(O, 'location.hash = "#/log?cat=op"; render(true)');
    await new Promise(r => setImmediate(r));
    const nBeforeBack = reqs.length;
    run(O, 'location.hash = "#/log"; render(true)');
    await new Promise(r => setImmediate(r));
    const backReqs = reqs.slice(nBeforeBack).filter(([u]) => u.startsWith("records.json"));
    const backList = backReqs.find(([u]) => !u.includes("cats_only=1"));
    const backCats = backReqs.find(([u]) => u.includes("cats_only=1"));
    ok(backList && backList[1] === null && backCats && backCats[1] === null,
      "A→B→A 切回原筛选应清除列表与角标旧 ETag 重新拉取，避免 304 误显旧数据：" + JSON.stringify(backReqs));
    // 重复渲染同一路由时不重复读取 #top.offsetHeight
    let reads = 0;
    const topEl = el(O, "top");
    Object.defineProperty(topEl, "offsetHeight", {get() { reads++; return 48; }, configurable: true});
    run(O, "render(false); render(false);");
    ok(reads === 0, "顶栏内容未变化时不应重复读 offsetHeight 触发强制回流：" + reads);
  });

  ta("common", "#559/#823 前端版本指纹自动刷新：绕缓存导航、防重绘吞点击、防死循环与 pageshow bfcache 核对", async () => {
    const mkResp = (status, ver, body = {}) => ({
      ok: status >= 200 && status < 300,
      status,
      headers: {get: k => k.toLowerCase() === "x-labmon-ui-version" ? ver : null},
      json: async () => body,
    });
    const hookNav = C => {
      const rec = {replaces: [], reloads: 0};
      C.location.replace = u => { rec.replaces.push(u); C.location.href = u; };
      C.location.reload = () => { rec.reloads++; };
      return rec;
    };

    // 1. 页面空闲时，304 响应头版本变化立即经 location.replace 带 _ui=<target> 绕缓存刷新（保留 query 与 hash），并写入 sessionStorage 防循环标记
    let ver = "111111111111";
    const O = mkCtx(ovSrc, OV, {
      hash: "#/host/srv-a", search: "?foo=1", filename: "overview.js",
      fetch: () => Promise.resolve(mkResp(304, ver)),
    });
    const n1 = hookNav(O);
    await run(O, 'etagFetch("overview.json")');
    ok(n1.replaces.length === 0 && n1.reloads === 0 && run(O, "UI_VER") === "111111111111", "首次响应建立版本基准，不误刷");
    ver = "222222222222";
    await run(O, 'etagFetch("overview.json")');
    ok(n1.replaces.length === 1, "页面空闲且 304 响应头版本变化应立即触发绕缓存刷新：" + JSON.stringify(n1));
    const u1 = new URL(n1.replaces[0]);
    ok(u1.searchParams.get("_ui") === "222222222222" && u1.searchParams.get("foo") === "1" && u1.hash === "#/host/srv-a",
      "自动刷新 URL 应带 _ui=<target> 并保留原 query 与 hash：" + n1.replaces[0]);
    ok(run(O, "uiReloadStored()") === "222222222222", "自动刷新前应写入 sessionStorage 目标版本");

    // 2. sessionStorage 防死循环：刷新回来仍是旧版且目标版本相同，不再自动刷新，显示手动提示条；重复调用 uiReloadBar 不重建按钮 DOM；点「立即刷新」强制带时间戳绕缓存刷新并清标记
    const O2 = mkCtx(ovSrc, OV, {
      hash: "#/hosts/scm", filename: "overview.js",
      fetch: () => Promise.resolve(mkResp(200, ver, OV)),
    });
    const n2 = hookNav(O2);
    run(O2, 'UI_VER = "111111111111"; uiReloadStore("222222222222");');
    await run(O2, 'api("overview.json")');
    ok(n2.replaces.length === 0 && n2.reloads === 0, "命中同目标防循环标记不得再次自动刷新");
    const bar2 = run(O2, "UI_BAR");
    ok(bar2 && !bar2.hidden && bar2.innerHTML.includes("立即刷新"), "熔断后应展示温和提示条与立即刷新按钮");
    // 模拟轮询再次到达：不应重设 innerHTML 销毁正在按下的按钮
    let htmlWrites = 0;
    const html0 = bar2.innerHTML;
    Object.defineProperty(bar2, "innerHTML", {get: () => html0, set: () => { htmlWrites++; }, configurable: true});
    run(O2, "uiReloadBar()");
    ok(htmlWrites === 0, "提示条文案未变时不得覆写 UI_BAR.innerHTML 导致按钮被销毁：" + htmlWrites);
    // 直接触发 UI_BAR 自身 click 监听，验证不冒泡且携带 _ui=<target>-<ts> 绕缓存
    let stopped = false;
    const btnTarget = {closest: s => s === "[data-ui-reload]" ? {} : null};
    for (const fn of bar2.on.click || []) fn({target: btnTarget, preventDefault() {}, stopPropagation() { stopped = true; }});
    ok(stopped === true, "点击立即刷新应 stopPropagation 避免触发全局无关点击处理");
    ok(n2.replaces.length === 1 && run(O2, "uiReloadStored()") === null, "点击立即刷新应清防循环标记并执行绕缓存刷新");
    const u2 = new URL(n2.replaces[0]);
    ok(/^222222222222-[0-9a-z]+$/.test(u2.searchParams.get("_ui") || "") && u2.hash === "#/hosts/scm",
      "手动刷新 URL 应带 _ui=<target>-<ts> 并保留 hash：" + n2.replaces[0]);
    // 连续重复点击应防重入
    fire(O2, "click", btnTarget);
    ok(n2.replaces.length === 1, "刷新进行中再次点击不应重复触发导航");

    // 2b. 页面初始化时自动清理地址栏中的 _ui 参数，保留其它 query 与 hash；无 location.replace 时降级回 location.reload
    const OC = mkCtx(ovSrc, OV, {
      hash: "#/pool", search: "?_ui=222222222222-xyz&tab=1", filename: "overview.js",
    });
    ok(OC.location.search === "?tab=1" && OC.location.hash === "#/pool",
      "初始化应清理 _ui 参数并保留其余 query 与 hash：" + OC.location.href);
    const OFB = mkCtx(ovSrc, OV, {
      hash: "#/", filename: "overview.js",
      fetch: () => Promise.resolve(mkResp(304, "888888888888")),
    });
    let fbReloads = 0;
    OFB.location.replace = null;
    OFB.location.reload = () => { fbReloads++; };
    run(OFB, 'UI_VER = "111111111111";');
    await run(OFB, 'etagFetch("overview.json")');
    ok(fbReloads === 1, "无 location.replace 时应降级调用 location.reload()");

    // 3. 用户正在操作（打开弹窗 / 抽屉 / 焦点在 INPUT/TEXTAREA/SELECT/contentEditable）时不打断，展示提示条；结束操作后自动刷新
    let timers = [];
    const O3 = mkCtx(ovSrc, OV, {
      hash: "#/", filename: "overview.js",
      fetch: () => Promise.resolve(mkResp(304, "333333333333")),
    });
    const n3 = hookNav(O3);
    O3.setTimeout = (fn) => { timers.push(fn); return timers.length; };
    run(O3, 'UI_VER = "111111111111"; POP = {k: "test", id: "h1"};');
    await run(O3, 'etagFetch("overview.json")');
    ok(n3.replaces.length === 0 && n3.reloads === 0, "弹窗打开时不得打断刷新");
    const bar3 = run(O3, "UI_BAR");
    ok(bar3 && !bar3.hidden && bar3.innerHTML.includes("关闭弹窗或结束编辑后将自动刷新"), "操作中应显示顶部温和提示条");
    // 关闭弹窗但焦点仍在 INPUT 上：仍不刷新
    O3.document.activeElement = {tagName: "INPUT", isContentEditable: false, closest: () => null};
    run(O3, "POP = null;");
    ok(run(O3, "uiReloadBusy()") === true && run(O3, "uiReloadTry()") === false && n3.replaces.length === 0, "焦点在 INPUT 上不得自动刷新");
    // 同样覆盖 TEXTAREA、SELECT 与 contentEditable
    for (const ae of [
      {tagName: "TEXTAREA", isContentEditable: false, closest: () => null},
      {tagName: "SELECT", isContentEditable: false, closest: () => null},
      {tagName: "DIV", isContentEditable: true, closest: () => null},
    ]) {
      O3.document.activeElement = ae;
      ok(run(O3, "uiReloadBusy()") === true, `${ae.tagName}/contentEditable 聚焦时应判忙`);
    }
    // 失焦后触发 focusout 调度，应自动刷新
    O3.document.activeElement = O3.document.body;
    timers = [];
    fire(O3, "focusout", O3.document.body);
    ok(timers.length >= 1, "失焦应触发延后刷新检查");
    for (const fn of timers) fn();
    ok(n3.replaces.length === 1, "弹窗关闭且失焦后应自动执行绕缓存刷新");

    // 4. 嵌在工作台 iframe 里的项目页发现新版本时，交给 window.top.uiVerSeen 统一处理
    let topSeen = null;
    const PE = mkCtx(pgSrc, PJ, {
      path: "/p/proj-a/", filename: "page.js", embed: true,
      fetch: () => Promise.resolve(mkResp(304, "444444444444")),
    });
    PE.top.uiVerSeen = v => { topSeen = v; return true; };
    run(PE, 'UI_VER = "111111111111";');
    await run(PE, 'etagFetch("snapshot.json")');
    ok(topSeen === "444444444444", "嵌入工作台的项目页应把新版本上报给 window.top.uiVerSeen：" + topSeen);

    // 5. pageshow (event.persisted=true) bfcache 恢复触发轻量 HEAD api/me 核对版本
    const probeUrls = [];
    const PP = mkCtx(pgSrc, PJ, {
      path: "/p/proj-a/", filename: "page.js",
      fetch: (u, o) => { probeUrls.push([u, o?.method]); return Promise.resolve(mkResp(200, "555555555555")); },
    });
    const np = hookNav(PP);
    run(PP, 'UI_VER = "111111111111";');
    probeUrls.length = 0;
    for (const fn of PP.winOn.pageshow || []) fn({persisted: false});
    ok(probeUrls.length === 0, "非 bfcache pageshow 不应发额外探测");
    for (const fn of PP.winOn.pageshow || []) fn({persisted: true});
    await new Promise(r => setImmediate(r));
    ok(probeUrls.length === 1 && probeUrls[0][0] === "../../api/me" && probeUrls[0][1] === "HEAD",
      "项目页 bfcache 恢复应发 HEAD ../../api/me：" + JSON.stringify(probeUrls));
    ok(np.replaces.length === 1, "bfcache 恢复探测到新版本后应自动刷新");

    // 6. 离线 file:// 打开时不激活版本检测与刷新
    const OF = mkCtx(ovSrc, OV, {protocol: "file:", filename: "overview.js"});
    const nof = hookNav(OF);
    ok(run(OF, 'uiVerSeen("666666666666")') === false && nof.replaces.length === 0 && nof.reloads === 0, "file:// 离线打开不应触发自动刷新");

    // 7. 待提交防抖写入（SWB）与在途写请求（UI_WRITES）阻塞刷新；结束后自动触发刷新；收到同版本时清除待刷新与提示条
    let timers7 = [], resolvePost = null;
    const O7 = mkCtx(ovSrc, OV, {
      hash: "#/", filename: "overview.js",
      fetch: (u, o) => {
        if (o?.method === "POST") return new Promise(res => { resolvePost = () => res(mkResp(200, "777777777777", {ok: true})); });
        return Promise.resolve(mkResp(304, "777777777777"));
      },
    });
    const n7 = hookNav(O7);
    O7.setTimeout = (fn) => { timers7.push(fn); return timers7.length; };
    run(O7, 'UI_VER = "111111111111"; SWB.set("proj-a", {w: 2, base: 1, timer: 99, seq: 1, post: false, t: Date.now()});');
    await run(O7, 'etagFetch("overview.json")');
    ok(n7.replaces.length === 0 && run(O7, "uiReloadBusy()") === true && run(O7, "UI_PENDING") === "777777777777",
      "SWB 有待提交防抖写入时不得刷新");
    // 收到与当前 UI_VER 一致的版本时应清除待刷新状态并隐藏提示条
    run(O7, 'uiVerSeen("111111111111")');
    ok(run(O7, "UI_PENDING") === null && run(O7, "UI_BAR?.hidden") === true,
      "收到与当前 UI_VER 一致的版本应清除待刷新状态与提示条");
    // 在途 POST 写请求阻塞自动刷新，写请求结束后触发延后刷新检查
    run(O7, "SWB.clear();");
    const postP = run(O7, 'postJSON("sched/weight", {project: "proj-a", weight: 2})');
    ok(run(O7, "UI_WRITES") === 1 && run(O7, "uiReloadBusy()") === true, "在途写请求期间 UI_WRITES 应判忙");
    run(O7, 'uiVerSeen("777777777777")');
    ok(n7.replaces.length === 0 && run(O7, "UI_PENDING") === "777777777777", "在途写请求期间不得打断刷新");
    timers7 = [];
    resolvePost();
    await postP;
    ok(run(O7, "UI_WRITES") === 0 && timers7.length >= 1, "写请求完成后应归零并调度延后刷新检查");
    for (const fn of timers7) fn();
    ok(n7.replaces.length === 1, "写请求完成后空闲应自动执行绕缓存刷新");
  });

  t("common", "hostCaps(h) 为唯一前端能力读取入口且全档案快照契约完整可渲染（#690 U2 + S5 + C4 + #1169）", () => {
    once("DEFAULT_HOST_CAPS");
    once("hostCaps");
    const OVP = J("overview_profiles.json");
    ok(Array.isArray(OVP.hosts) && OVP.hosts.length === 15, `全档案快照应含 15 台主机，实际 ${OVP.hosts?.length}`);
    for (const id of ["rocm-linux", "rocm-windows", "rocm-partial"]) {
      const st = OVP.hosts.find(h => h.id === id)?.status;
      const card = st?.info.gpus[0];
      ok(card?.backend === "rocm" && card.util === null, `${id} 应保留未知利用率`);
      ok(st.gpu_procs_ok === (id !== "rocm-partial"), `${id} 进程采样状态不符`);
    }
    const KEYS = ["source", "link", "ops", "runner", "home", "disk_scan", "claim", "lifetime", "deadline", "billing", "platform_ops", "tenancy", "keepalive", "pool"];
    const C = ovCtx(OVP, RR, "#/");
    // 缺省/空值安全回退到冻结默认能力对象
    ok(run(C, 'Object.isFrozen(DEFAULT_HOST_CAPS) && hostCaps(null) === DEFAULT_HOST_CAPS && hostCaps(undefined) === DEFAULT_HOST_CAPS && hostCaps({}) === DEFAULT_HOST_CAPS && hostCaps({caps: null}) === DEFAULT_HOST_CAPS'),
      "hostCaps 缺省回退异常");
    for (const h of OVP.hosts) {
      ok(h.caps && typeof h.caps === "object", `${h.id} 缺少 caps`);
      for (const k of KEYS) ok(k in h.caps, `${h.id}.caps 缺少键 ${k}`);
      ok(Array.isArray(h.caps.ops) && Array.isArray(h.caps.home) && h.caps.home.length === 2, `${h.id}.caps 结构非法`);
      ok(Array.isArray(h.tags) && h.tags.length <= 4, `${h.id}.tags 应为长度 ≤ 4 的数组`);
      ok(run(C, `(() => { const h = D.hosts.find(x => x.id === ${JSON.stringify(h.id)}); return hostCaps(h) === h.caps; })()`),
        `hostCaps(${h.id}) 应直接返回 h.caps`);
    }
    // 离线渲染首页与全部主机详情页零报错
    run(C, 'location.hash = "#/"; render(true)');
    ok(el(C, "view").innerHTML.length > 0, "全档案快照首页渲染为空");
    for (const h of OVP.hosts) {
      run(C, `location.hash = ${JSON.stringify("#/host/" + h.id)}; render(true)`);
      ok(el(C, "view").innerHTML.includes(h.id), `全档案主机详情 ${h.id} 渲染缺失`);
    }
  });

  t("common", "U3a 核心契约（#690 / #723）：唯一展示原语、删旧实现、三处统一主机卡物理防误触、统一抽屉、侧栏接入与管理、账户算力表及 S1/S2/S9/Q13", () => {
    // 1. 唯一展示原语只在 common.js 有一份
    for (const fn of ["isEphemeralHost", "isLocalDiskHost", "isAgentHost", "isMemberHost", "hostTagList", "hostTags", "hostStateWords", "hostState", "hostStateBadge", "expiryOf", "expiryHtml", "expiryLine", "expiryLegend", "diskLine", "poolBadgeSvg"]) {
      once(fn);
    }
    // 2. 旧平行实现已彻底删除，不留兼容层
    for (const dead of ["borrowBadge", "poolBadge", "isColabHost", "ephemeralState", "ephemeralBadge", "ephemeralTtlLine", "ephemeralTtlLegend", "standaloneKindInfo", "standaloneBadge", "workerBadge", "standaloneTab", "standaloneKv", "hostStrip", "myServersSec"]) {
      ok(run(O, `typeof ${dead} === "undefined"`), `工作台不应再残留已删旧实现 ${dead}`);
    }
    for (const dead of ["borrowBadge", "poolBadge", "isColabHost", "ephemeralState", "ephemeralBadge", "ephemeralTtlLine", "ephemeralTtlLegend"]) {
      ok(run(P, `typeof ${dead} === "undefined"`), `项目页不应再残留已删旧实现 ${dead}`);
    }

    // 3. 10 类全档案：5 个唯一状态词、至多 4 个标签、默认共享盘常驻机 0 标签、统一主机抽屉与全部路由零报错
    const OVP = J("overview_profiles.json");
    const C = accCtx(OVP, ADMIN_ME, "#/");
    const WORDS = new Set(run(C, "hostStateWords()"));
    ok(JSON.stringify([...WORDS]) === JSON.stringify(["在跑", "空闲", "准备中", "暂停接新", "掉线"]), "全站状态词必须严格为 5 个：" + JSON.stringify([...WORDS]));
    for (const h of OVP.hosts) {
      const st = run(C, `hostState(D.hosts.find(x => x.id === ${JSON.stringify(h.id)}), D.generated)`);
      ok(WORDS.has(st.label), `${h.id} 状态词「${st.label}」不在 5 词表内`);
      const tgs = run(C, `hostTagList(D.hosts.find(x => x.id === ${JSON.stringify(h.id)}))`);
      ok(tgs.length <= 4, `${h.id} 标签超过 4 个：${tgs.length}`);
      const dHtml = drw(C, `#/host-drw/${encodeURIComponent(h.id)}`);
      has(dHtml, "<span>状态</span>", `${h.id} 抽屉应含概况「状态」`);
      has(dHtml, "<span>标签</span>", `${h.id} 抽屉应含概况「标签」`);
      has(dHtml, "<span>到期</span>", `${h.id} 抽屉应含概况「到期」`);
      has(dHtml, "<span>盘</span>", `${h.id} 抽屉应含概况「盘」`);
      has(dHtml, "<span>归属与共享</span>", `${h.id} 抽屉应含概况「归属与共享」`);
      has(dHtml, 'class="dfold host-details"', `${h.id} 抽屉应把底层细节折进「细节」`);
    }
    ok(run(C, 'hostTagList(D.hosts.find(x => x.id === "srv-self")).length === 0'), "常见默认共享盘常驻自用机应 0 个冗余标签");

    // 4. 三处统一主机卡（总览、主机页、我的 Colab）与物理防误触断言：危险按钮严禁落入 data-go / data-drw 点击区内
    const assertNoDangerInClickArea = (html, where) => {
      const mains = [...html.matchAll(/<div class="hc-main"[\s\S]*?(?=<div class="hc-acts"|<div class="hc-fb"|<\/article>)/g)].map(m => m[0]);
      ok(mains.length >= 1, `${where} 应渲染 .hc-main 点击区`);
      for (const m of mains) {
        for (const bad of ['data-ephstop="open"', 'data-swk="open-stop"', 'data-fop="bret"', 'data-fop="bstop"', "停止实例", "现在停", "停止 worker"]) {
          ok(!m.includes(bad), `${where} 危险操作「${bad}」不得落入 .hc-main 点击区`);
        }
      }
    };
    const homeH = page(C, "#/");
    has(homeH, 'class="hrows"', "总览默认应使用高密度紧凑主机条 .hrows");
    has(homeH, 'class="hrow-main"', "紧凑主机条点击区应为独立 .hrow-main");
    // 总览切换为卡片模式时，复用唯一主机卡 hostCard(wall) 并物理隔离危险操作
    clickOn(C, "[data-hact]", {hact: "host-mode", v: "card"});
    const homeCardH = el(C, "view").innerHTML;
    has(homeCardH, 'data-hcard="wall"', "总览切到卡片模式应使用唯一主机卡 hostCard(wall)");
    assertNoDangerInClickArea(homeCardH, "总览主机墙（卡片模式）");
    clickOn(C, "[data-hact]", {hact: "host-mode", v: "compact"});
    const colabHostH = page(C, "#/host/colab-l4-1");
    has(colabHostH, 'data-hcard="page"', "主机页顶部应复用唯一主机卡 hostCard(page)");
    assertNoDangerInClickArea(colabHostH, "主机页 colab-l4-1");
    const colabPageH = page(C, "#/colab");
    has(colabPageH, 'class="card pool-card colab-pool-card"', "Colab 独立页应复用最新版 .card.pool-card");
    has(colabPageH, 'class="pool-ws-grid"', "Colab 独立页应复用 54:46 双栏 .pool-ws-grid");
    ok(!colabPageH.includes('class="urow"'), "Colab 独立页在线实例不应再手写旧 .urow 行");

    // 5. S1（总览卡借用徽标）、顶层统一「主机」与底部「管理」（#775/#1377：侧栏去掉具体主机列表，聚焦项目与管理）
    const sideAdm = el(C, "side").innerHTML;
    has(sideAdm, 'href="#/hosts"', "侧栏顶层应提供统一「主机」入口");
    ok(!sideAdm.includes('data-sec="host"'), "侧栏不再展开具体主机列表（#1377）");
    has(sideAdm, 'data-sec="manage"', "侧栏底部应保留「管理」分组");
    has(sideAdm, 'href="#/people"', "管理员侧栏底部应提供「人员与账号」入口");
    has(homeH, "借自 ", "S1：总览借用主机卡应显示借用徽标");
    ok(!homeH.includes('data-drw="#/ext/new">接入主机</button>'), "总览主机卡顶栏不再重复平铺「接入主机」按钮（统一走侧栏与 #/hosts）");
    has(homeH, 'href="#/hosts">全部主机 →</a>', "总览主机卡顶栏保留全部主机入口");
    ok(!homeH.includes("添加外部主机") && !sideAdm.includes("#/fleet"), "旧文案与旧 #/fleet 路由应彻底清除");

    // 6. S9 + Q13：项目「可用算力」列本项目在线临时实例只读行且注明不计入组内份额
    const S9 = JSON.parse(JSON.stringify(OVP));
    const colabH = S9.hosts.find(h => h.id === "colab-l4-1");
    if (colabH) colabH.project = "proj-a";
    const CS9 = accCtx(S9, ADMIN_ME, "#/p/proj-a/manage");
    const mg9 = drw(CS9, "#/p/proj-a/manage");
    has(mg9, "本项目的临时实例", "S9：项目可用算力应列本项目在线临时实例只读行");
    has(mg9, "个人付费算力，不计入组内份额", "Q13：项目可用算力应注明 Colab 个人付费不计入组内份额");
    has(mg9, "colab-l4-1", "S9：应列出本项目在线临时实例");

    // 7. 账户页瘦身（#756）：删重复「我的算力」大表，保留 3 个 Tab、页头紧凑摘要与命令行卡片；普通用户隐藏「从…来」徽章，管理员保留
    for (const [label, snap, me, isAdm] of [
      ["管理员", OVP, ADMIN_ME, true],
      ["普通用户", OVU, USER_ME, false],
      ["公网管理员", OVP, {...ADMIN_ME, entry: "public", entry_name: "公网", ops: false}, true],
    ]) {
      const X = accCtx(snap, me, "#/me");
      run(X, "ACC.at.me = 1");
      const mh = page(X, "#/me");
      ok(!mh.includes("<b>我的算力</b>") && !mh.includes('class="mycomp-tbl"'), `${label} 账户页不应再渲染重复的「我的算力」表`);
      has(mh, 'class="sm mut acc-summary"', `${label} 账户页页头应保留紧凑数字摘要`);
      has(mh, "发给 AI 自动装", `${label} 账户页应展示两块清晰的命令行安装`);
      const topH = el(X, "top").innerHTML;
      has(topH, "账号与安装"); has(topH, "通知推送"); has(topH, "安全与令牌");
      ok(!topH.includes('href="#/me/tokens"'), `${label} 账户页不应再留单独的「令牌」Tab`);
      if (isAdm) has(mh, `从${me.entry_name}来`, `${label} 页头应保留入口徽章`);
      else ok(!mh.includes(`从${me.entry_name}来`), `${label} 页头应隐藏入口徽章`);
    }

    // 8. 平台卡借用徽标收口到 hostTags 唯一实现（#723 Codex P1）：详版、警示标红、机主借出态与 fleet.js 源码静态防回退
    const nowT = OVP.generated;
    const bNormal = run(C, `hostTags({id: "f1", caps: {tenancy: "borrowed"}, borrow: {holder: "EVA", since: ${nowT - 3600}, cutoff: ${nowT + 7200}, for: ["proj-a"]}}, {only: ["tenancy"], now: ${nowT}, borrowDetail: true})`);
    has(bNormal, "b-warn", "常规借用详版徽标应为警告色"); has(bNormal, "借用中 · 到 ", "常规借用详版应含截止时刻"); has(bNormal, "proj-a", "常规借用详版应含借用项目");
    const bBack = run(C, `hostTags({id: "f2", caps: {tenancy: "borrowed"}, borrow: {holder: "EVA", since: ${nowT - 3600}, back: ["python train.py"]}}, {only: ["tenancy"], now: ${nowT}, borrowDetail: true})`);
    has(bBack, "b-bad", "对方在用时详版借用徽标应标红"); has(bBack, "借用中 · EVA 在用");
    const bOver = run(C, `hostTags({id: "f3", caps: {tenancy: "borrowed"}, borrow: {holder: "EVA", since: ${nowT - 7200}, overdue: true}}, {only: ["tenancy"], now: ${nowT}, borrowDetail: true})`);
    has(bOver, "b-bad", "超期时详版借用徽标应标红"); has(bOver, "过了约定时间");
    const bSelf = run(C, `hostTags({id: "f4", caps: {tenancy: "borrowed"}, borrow: {holder: "EVA", by: "boss", since: ${nowT - 3600}, until: ${nowT + 3600}, returning: true}}, {only: ["tenancy"], now: ${nowT}, borrowSelf: true})`);
    has(bSelf, "b-warn"); has(bSelf, "借给 boss · 跑完就还");
    const fcMatch = ovSrc.match(/function fleetCard\(x\) \{[\s\S]*?\n\}/);
    ok(!!fcMatch && fcMatch[0].includes("hostTags(") && !fcMatch[0].includes("过了约定时间"), "fleetCard 必须调用唯一 hostTags() 生成借用徽标，严禁内联第二套借用判定逻辑");

    // 9. 租期与到期唯一格式化（#723 Codex P1）：leaseLeft/leaseSoon/leaseRem/leaseText/leaseHtml 收口在 common.js，expiryOf/expiryHtml 复用它们且无第二套配色逻辑
    const expMatch = ovSrc.match(/function expiryOf\(h, now\) \{[\s\S]*?\n\}/);
    const expHMatch = ovSrc.match(/function expiryHtml\(h, now,[\s\S]*?\n\}/);
    ok(!!expMatch && expMatch[0].includes("leaseHtml(") && expMatch[0].includes("leaseRem(") && !expMatch[0].includes("color:var(--bad)"),
      "expiryOf 必须复用唯一 leaseHtml/leaseRem，不得保留第二套租期配色实现");
    ok(!!expHMatch && expHMatch[0].includes("leaseHtml(") && !expHMatch[0].includes("color:var(--bad)"),
      "expiryHtml 必须复用唯一 leaseHtml，不得保留第二套租期配色实现");
    ok(run(C, `expiryOf({id: "x", lease_end: ${nowT + 3600}}, ${nowT}).html === leaseHtml(${nowT + 3600}, "租期", {now: ${nowT}})`),
      "普通租期 expiryOf().html 必须与 leaseHtml() 字节一致");
    ok(run(C, `expiryOf({id: "x", lease_end: ${nowT - 60}}, ${nowT}).html === leaseHtml(${nowT - 60}, "租期", {now: ${nowT}})`),
      "已过租期 expiryOf().html 必须与 leaseHtml() 字节一致");

    // 10. #690 U4：hostSupports / hostFeatures 单源读取与 hostDrawer「这台能做什么」块
    once("hostSupports"); once("hostFeatures");
    ok(run(C, "Array.isArray(FEATURE_META) && FEATURE_META.length >= 20"), "FEATURE_META 应来自生成的静态元数据");
    const drwSelf = run(C, "hostDrawer(D.hosts[0].id)");
    has(drwSelf, "这台能做什么", "hostDrawer 应渲染「这台能做什么」能力区块");
    has(drwSelf, 'id="host-caps"', "hostDrawer 能力区块应带 host-caps 标识");
    const noFeat = run(C, `hostFeatures(D.hosts[0]).find(x => !x.ok)`);
    if (noFeat) has(drwSelf, run(C, `esc(${JSON.stringify(noFeat.why)})`), "hostDrawer 应展示单源生成的不支持中文原因");
  });

  t("common", "#889 PR3 多卡共用纯函数唯一实现收口在 common.js，旧平行实现已删，卡型/借用/nofit/显存分布口径一致", () => {
    for (const n of ["finiteNum", "jobGpuCount", "gpuShortName", "gpuModelSummary", "holdSummaryText", "hostHoldSummary", "gpuIndexList", "gpuIndexText", "hostGpuCards", "vramDistInfo", "vramDistHtml"]) {
      once(n);
    }
    ok(!ovSrc.includes("function poolGpuShort"), "sched.js 旧 poolGpuShort 应已删除并统一复用 common.js gpuShortName");
    ok(!pgSrc.includes("r.busy[g.index]"), "page.html 不得再以物理 g.index 作 r.busy 数组下标");
    const C = ovCtx(OV, RR);
    // finiteNum 与 jobGpuCount：真实 usage_rec 的 gpu 是字符串卡型名，卡数应取 gpus.length / ngpu / g.length / gpu_n
    ok(run(C, `jobGpuCount({gpu: "NVIDIA A100-SXM4-40GB", gpus: ["G0", "G1", "G2", "G3"]}) === 4`), "真实 usage_rec 4卡应返回 4");
    ok(run(C, `jobGpuCount({gpu: "NVIDIA A100", ngpu: 2}) === 2`), "SQLite usage ngpu=2 应返回 2");
    ok(run(C, `jobGpuCount({gpu: "NVIDIA A100", gpus: []}) === 0`), "纯 CPU 任务 gpus=[] 应返回 0");
    ok(run(C, `finiteNum(null) === null && finiteNum(undefined) === null && finiteNum("") === null && finiteNum(false) === null && finiteNum(0) === 0 && finiteNum("12.5") === 12.5`), "finiteNum 应严格区分空值与 0");
    ok(run(C, `vramDistInfo({use: {vram: null, vram_peak: null, vram_card_peak: null, vram_by: {"0": null}}}) === null`), "全 null 显存不得误算出 0 GiB 分布");
    ok(run(C, `vramDistHtml({gpus: [], gpu_n: 0, use: {vram: 0, vram_peak: 0, vram_card_peak: 0}}) === ""`), "纯 CPU 任务不应渲染多卡显存分布");
    ok(run(C, `vramDistHtml({gpus: ["G0"], gpu_n: 1, use: {vram: 10240, vram_peak: 10240, vram_card_peak: 10240}}) === ""`), "普通单卡任务不应渲染多卡显存分布");
    ok(run(C, `hostHoldSummary({status: {info: {gpus: [{i: 0, uuid: "G0"}]}, room: {holds: {k: {cards: ["G0"], until: null}}}}})[0].until === null`), "hostHoldSummary 兜底 until:null 不得误转为 0");
    ok(!run(C, `keepText({vram: null, ram: 16, cpu: 4}, false, 4)`).includes("0 GiB"), "keepText vram=null 不得误算为 0 GiB");
    ok(run(C, `gpuModelSummary([{name: "NVIDIA A100-SXM4-40GB"}, {name: "NVIDIA A100-SXM4-40GB"}, {name: "NVIDIA A100-SXM4-40GB"}, {name: "NVIDIA A100-SXM4-40GB"}])`) === "A100 ×4", "同构 4 卡应归并为 A100 ×4");
    ok(run(C, `gpuModelSummary([{name: "NVIDIA A100-SXM4-40GB"}, {name: "NVIDIA A100-SXM4-40GB"}, {name: "NVIDIA L40"}, {name: "NVIDIA L40"}])`) === "2×A100 + 2×L40", "异构 4 卡应归并为 2×A100 + 2×L40");
    // keepText：单卡向后兼容，多卡明确区分每卡预留与 N 卡合计
    const k1 = run(C, `keepText({vram: 6, ram: 16, cpu: 4}, false, 1)`);
    const k4 = run(C, `keepText({vram: 6, ram: 16, cpu: 4}, false, 4)`);
    const k4s = run(C, `keepText({vram: 6, ram: 16, cpu: 4}, true, 4)`);
    has(k1, "显存 6 GiB", "单卡 keepText 应保持向后兼容");
    ok(!k1.includes("至多") && !k1.includes("每卡"), "单卡 keepText 不应赘述每卡或至多合计");
    has(k4, "给对方留每卡显存 6 GiB（0 号卡与对方在用卡预留，至多 4 卡共 24 GiB）", "多卡 keepText 应按 keep_left 口径标清每卡预留与至多全卡合计");
    has(k4, "整机内存 16 GiB", "多卡 keepText 应标清整机内存");
    has(k4s, "每卡显存 6 GiB（0 号卡与对方在用卡预留，至多 4 卡共 24 GiB）", "多卡 short keepText 应标清每卡预留与至多合计");
    // waitStateMeta：细化 nofit_reason
    ok(run(C, `waitStateMeta({state: "nofit", nofit_reason: "no_host"}).label`) === "无匹配规格");
    ok(run(C, `waitStateMeta({state: "nofit", nofit_reason: "drain"}).label`) === "匹配机维护");
    ok(run(C, `waitStateMeta({state: "nofit", nofit_reason: "offline"}).label`) === "匹配机离线");
    // vramDistInfo：显存明显不均衡判定与最重卡高亮
    const dUnbal = run(C, `vramDistInfo({vram: 36864, vram_by: {"0": 22528, "1": 14336}, vram_card_peak: 23552})`);
    ok(dUnbal && dUnbal.unbalanced === true && dUnbal.maxCard.idx === 0 && dUnbal.cardPeakMb === 23552, "22G vs 14G 应判定显存不均衡并标出最重卡 #0");
    const dBal = run(C, `vramDistInfo({vram: 28672, vram_by: {"0": 14336, "1": 14336}})`);
    ok(dBal && dBal.unbalanced === false, "14G vs 14G 不应误报不均衡");
    // 终审回归（PR #911）：room.owner（借用冷静期对方刚退暂停放行）与 keepalive.stuck 卡均必须排除出 summary.avail，不得误算为空闲可调度
    const staleRes = run(C, `hostGpuCards({status: {info: {gpus_stale: true,
      gpus: [{i: 0, uuid: "G0", total: 40960, used: 0, util: null}]}}})`);
    ok(staleRes.summary.total === 1 && staleRes.summary.avail === 0, "采样失败保留卡槽，旧卡不能计入空闲");
    const ownerRes = run(C, `hostGpuCards({
      id: "brw-quiet",
      status: {
        info: {gpus: [
          {i: 0, uuid: "G0", name: "NVIDIA A100", used: 0, total: 40960, util: 0},
          {i: 1, uuid: "G1", name: "NVIDIA A100", used: 500, total: 40960, util: 0},
          {i: 2, uuid: "G2", name: "NVIDIA A100", used: 0, total: 40960, util: 0},
        ]},
        running: [], external: [],
        gpu_procs: [{uuid: "G1", owner: "keepalive", ka: true, mb: 500}],
        keepalive: {stuck: {t0: 1700000000, n: 3, why: "停保活超时", gpus: [1]}},
        room: {owner: ["G0"], unacct: []},
      },
    })`);
    ok(ownerRes && ownerRes.summary.avail === 1 && ownerRes.summary.busy === 2 && ownerRes.summary.ownerPaused === 1,
      "room.owner 与 keepalive.stuck 暂停放行卡必须排除出 avail：" + JSON.stringify(ownerRes?.summary));
    ok(ownerRes.cards[0].state === "ext" && ownerRes.cards[0].ownerPaused === true && ownerRes.cards[0].label === "暂停放行",
      "room.owner 卡应归为暂停放行非空闲态：" + JSON.stringify(ownerRes.cards[0]));
    has(ownerRes.cards[0].tip, "暂停放行", "room.owner 悬停应说明对方刚退/暂停放行");
    ok(ownerRes.cards[1].state === "ext" && ownerRes.cards[1].kaStuck === true,
      "keepalive.stuck 卡不应算作可回收空闲保活：" + JSON.stringify(ownerRes.cards[1]));
    ok(ownerRes.cards[2].state === "free", "未受阻的卡 2 应保持 free");
    // 熔断清盘回归（PR #911 comment 4852030922）：excl="host" 整机独占（1 卡绑定、0 卡绑定、普通用户脱敏 other:true）均必须锁死全机其余卡，summary.avail === 0
    const xh1 = run(C, `hostGpuCards({
      id: "xh-4g",
      status: {
        info: {gpus: [0, 1, 2, 3].map(i => ({i, uuid: "XH-" + i, name: "NVIDIA A100", used: i === 0 ? 12000 : 0, total: 40960, util: i === 0 ? 80 : 0}))},
        running: [{project: "proj-a", name: "xhost_1g", gpus: ["XH-0"], excl: "host", hold: false}],
        external: [], gpu_procs: [{uuid: "XH-2", owner: "keepalive", ka: true, mb: 500}],
        room: {owner: [], unacct: []},
      },
    })`);
    ok(xh1 && xh1.summary.avail === 0 && xh1.summary.hostExcl === true && xh1.summary.busy === 4,
      "4 卡机运行 1 卡 excl=host 任务时 summary.avail 必须为 0：" + JSON.stringify(xh1?.summary));
    ok(xh1.cards[0].state === "run" && !xh1.cards[0].hostExclLocked, "已绑定的 GPU 0 应保持在跑态");
    ok([1, 2, 3].every(i => xh1.cards[i].state === "run" && xh1.cards[i].hostExclLocked === true && xh1.cards[i].label.includes("整机独占")),
      "未绑定的 GPU 1..3 应标整机独占锁定且不计入空闲：" + JSON.stringify(xh1.cards.slice(1)));
    const xh0 = run(C, `hostGpuCards({
      id: "xh-0g",
      status: {
        info: {gpus: [0, 1].map(i => ({i, uuid: "X0-" + i, name: "NVIDIA A100", used: 0, total: 40960, util: 0}))},
        running: [{project: "proj-a", name: "xhost_cpu", gpus: [], excl: "host", hold: false}],
        external: [], gpu_procs: [], room: {},
      },
    })`);
    ok(xh0 && xh0.summary.avail === 0 && xh0.cards.every(c => c.hostExclLocked === true),
      "0 卡 excl=host 整机独占同样必须将全机 avail 置 0：" + JSON.stringify(xh0?.summary));
    const xhUser = run(C, `hostGpuCards({
      id: "xh-other",
      status: {
        info: {gpus: [0, 1, 2, 3].map(i => ({i, uuid: "XO-" + i, name: "NVIDIA A100", used: 0, total: 40960, util: 0}))},
        running: [{other: true, project: null, name: null, gpus: ["XO-0"], gpu_n: 1, excl: "host", hold: false}],
        external: [], gpu_procs: [], room: {},
      },
    })`);
    ok(xhUser && xhUser.summary.avail === 0 && xhUser.summary.hostExcl === true,
      "普通用户视角下他人脱敏 excl=host 任务也必须将 summary.avail 置 0：" + JSON.stringify(xhUser?.summary));
    ok([1, 2, 3].every(i => xhUser.cards[i].state === "other_proj" && xhUser.cards[i].label === "他人整机独占" && xhUser.cards[i].hostExclLocked === true),
      "普通用户视角未绑卡应标他人整机独占且零泄名：" + JSON.stringify(xhUser.cards.slice(1)));
    // room.unacct 与 g.unacct_paused 同步排除出 avail；project.js:freeCards 复用唯一 hostGpuCards.summary.avail
    const unRes = run(C, `hostGpuCards({
      id: "un-4g",
      status: {
        info: {gpus: [
          {i: 0, uuid: "UN-0", name: "NVIDIA A100", used: 4000, total: 40960, util: 0},
          {i: 1, uuid: "UN-1", name: "NVIDIA A100", used: 4000, total: 40960, util: 0, unacct_paused: true},
          {i: 2, uuid: "UN-2", name: "NVIDIA A100", used: 0, total: 40960, util: 0},
          {i: 3, uuid: "UN-3", name: "NVIDIA A100", used: 0, total: 40960, util: 0},
        ]},
        running: [], external: [], gpu_procs: [],
        room: {unacct: ["UN-0"]},
      },
    })`);
    ok(unRes && unRes.summary.avail === 2 && unRes.cards[0].state === "ext" && unRes.cards[1].state === "ext",
      "room.unacct 与 unacct_paused 卡均必须排除出 avail：" + JSON.stringify(unRes?.summary));
    const fcXh = run(C, `freeCards({
      id: "xh-4g",
      status: {
        info: {gpus: [0, 1, 2, 3].map(i => ({i, uuid: "XH-" + i, name: "NVIDIA A100", used: 0, total: 40960, util: 0}))},
        running: [{project: "proj-a", name: "xhost_1g", gpus: ["XH-0"], excl: "host", hold: false}],
        external: [], gpu_procs: [], room: {},
      },
    })`);
    ok(fcXh === "空 0/4 张卡", "project.js freeCards 必须复用 hostGpuCards 口径返回 空 0/4 张卡，实得：" + fcXh);
    // 复审回归（PR #911 comment 4852507458）：前端严禁复制后端 HOLD_RE 占位正则，hostGpuCards 只消费后端规范化布尔 hold
    ok(!ovSrc.includes("(?:hold|pause)"), "common.js 不得复制后端 HOLD_RE 占位正则（唯一实现在 worker.pure.is_hold）");
    const holdFalseRes = run(C, `hostGpuCards({
      id: "hf-1g",
      status: {
        info: {gpus: [{i: 0, uuid: "HF-0", name: "NVIDIA A100", used: 8000, total: 40960, util: 50}]},
        running: [{project: "proj-a", name: "hold_gpu", gpus: ["HF-0"], hold: false}],
        external: [], gpu_procs: [], room: {},
      },
    })`);
    ok(holdFalseRes && holdFalseRes.summary.avail === 0 && holdFalseRes.cards[0].state === "run",
      "任务名含 hold_gpu 但后端明确 hold:false 时不得当成占位忽略：" + JSON.stringify(holdFalseRes?.summary));
    const holdTrueRes = run(C, `hostGpuCards({
      id: "ht-1g",
      status: {
        info: {gpus: [{i: 0, uuid: "HT-0", name: "NVIDIA A100", used: 0, total: 40960, util: 0}]},
        running: [{project: "proj-a", name: "hold_gpu", gpus: ["HT-0"], hold: true}],
        external: [], gpu_procs: [], room: {},
      },
    })`);
    ok(holdTrueRes && holdTrueRes.summary.avail === 1 && holdTrueRes.cards[0].state === "free",
      "后端规范化 hold:true 时才按占位任务忽略：" + JSON.stringify(holdTrueRes?.summary));
    has(run(C, `borrowText({holder: "OWNER", keep: {vram: 6, ram: 16, cpu: 4}}, D.generated, 4)`),
      "给对方留每卡显存 6 GiB（0 号卡与对方在用卡预留，至多 4 卡共 24 GiB）", "borrowText 多卡应同步标清每卡预留与至多全卡合计");
    // 复审回归（PR #911 comment 4853023450）：原始 gholds（1 卡或 0 卡 excl="host"）、holds excl="host" 与 hold_summary excl="host"
    // 均必须判定全卡留卡（all_cards=true），hostGpuCards 全卡归 hold 且 summary.avail === 0
    for (const [tag, roomObj] of [
      ["gholds 1卡 excl=host", {gholds: {g1: {gang: ["p", "g"], name: "m1", until: 1795120600, job: {gpus: ["GH-0"], ngpu: 1, excl: "host", hold: false}}}}],
      ["gholds 0卡 excl=host", {gholds: {g0: {gang: ["p", "g"], name: "m0", until: 1795120600, job: {gpus: [], ngpu: 0, excl: "host", hold: false}}}}],
      ["holds excl=host", {holds: {k1: {cards: ["GH-0"], excl: "host", until: 1795120600}}}],
      ["hold_summary excl=host", {hold_summary: [{kind: "gang", cards: ["GH-0"], card_indices: [0], all_cards: false, excl: "host", label: "为独占整机成组任务排空留卡"}]}],
    ]) {
      const ghRes = run(C, `hostGpuCards({
        id: "gh-xh-4g",
        status: {
          info: {gpus: [0, 1, 2, 3].map(i => ({i, uuid: "GH-" + i, name: "NVIDIA A100", used: 0, total: 40960, util: 0}))},
          running: [], external: [], gpu_procs: [], room: ${JSON.stringify(roomObj)},
        },
      })`);
      ok(ghRes && ghRes.summary.avail === 0 && ghRes.summary.hold === 4 && ghRes.cards.every(c => c.state === "hold"),
        `${tag} 必须将 4 卡机全部标为 hold 且 avail === 0：` + JSON.stringify(ghRes?.summary));
    }
    const ghRawSum = run(C, `hostHoldSummary({
      status: {
        info: {gpus: [0, 1, 2, 3].map(i => ({i, uuid: "GH-" + i, name: "NVIDIA A100"}))},
        room: {gholds: {g1: {gang: ["p", "g"], name: "m1", until: 1795120600, job: {gpus: ["GH-0"], ngpu: 1, excl: "host", hold: false}}}},
      },
    })`);
    ok(ghRawSum.length === 1 && ghRawSum[0].all_cards === true && ghRawSum[0].label === "为独占整机成组任务排空留卡",
      "hostHoldSummary 兜底 gholds excl=host 应归为 all_cards=true：" + JSON.stringify(ghRawSum));
  });
  t("common", "推演归因唯一实现与输入边界（#920）：etaReasonText/etaReasonShort/finiteNum 仅定义一次，拦截原型链污染、布尔/数组穿透与越界时间戳 NaN", () => {
    once("finiteNum");
    once("etaReasonText");
    once("etaReasonShort");
    for (const expr of ["null", "undefined", '""', '"   "', "true", "false", "[1]", "[2]", "{}", "NaN", "Infinity", "-Infinity"]) {
      ok(run(P, `finiteNum(${expr})`) === null, `finiteNum 应拒绝 ${expr}`);
    }
    ok(run(P, `finiteNum(3.5) === 3.5 && finiteNum("42") === 42`), "finiteNum 应接受有限数字与数字字符串");
    for (const protoKey of ["toString", "constructor", "valueOf", "__proto__"]) {
      const txt = run(P, `etaReasonText({k: "static_cap", sub: ${JSON.stringify(protoKey)}, n: 1})`);
      const sh = run(P, `etaReasonShort({k: "static_cap", sub: ${JSON.stringify(protoKey)}, n: 1})`);
      ok(txt === "主机资源容量限制并发" && sh === "资源封顶", `原型链键 ${protoKey} 发生污染：${txt} / ${sh}`);
    }
    const boolExt = run(P, `etaReasonText({k: "ext_busy", n: true})`);
    const arrExt = run(P, `etaReasonText({k: "ext_busy", n: [2]})`);
    const boolCut = run(P, `etaReasonText({k: "host_cut", n: true, at: true})`);
    const bigCut = run(P, `etaReasonText({k: "host_cut", n: 1, at: 1e15})`);
    ok(boolExt === "存在外部占卡，可用算力减少" && arrExt === "存在外部占卡，可用算力减少", `布尔/数组 n 不得穿透：${boolExt} / ${arrExt}`);
    ok(boolCut === "临期/借用主机退场，后半程算力减少", `布尔 n/at 不得穿透：${boolCut}`);
    ok(bigCut === "有 1 台临期/借用主机退场，后半程算力减少" && !bigCut.includes("NaN"), `越界 at 不得吐出 NaN：${bigCut}`);
    // P2a 完成时间区间唯一格式化（etaHiValid / etaRangeParts / etaRangeText / etaDurRangeText）
    once("etaHiValid");
    once("etaRangeParts");
    once("etaRangeText");
    once("etaDurRangeText");
    const tBase = 1793800000;
    const sameDay = run(P, `etaRangeText(${tBase}, ${tBase + 3600})`);
    const crossDay = run(P, `etaRangeText(${tBase}, ${tBase + 30 * 3600})`);
    const crossYear = run(P, `etaRangeText(${tBase}, ${tBase + 365 * 86400 + 3600})`);
    const single = run(P, `etaRangeText(${tBase}, null)`);
    const sameMin = run(P, `etaRangeText(${tBase}, ${tBase + 10})`);
    const inverted = run(P, `etaRangeText(${tBase}, ${tBase - 600})`);
    const badHi = run(P, `etaRangeText(${tBase}, "bad")`);
    const bigHi = run(P, `etaRangeText(${tBase}, 1e15)`);
    ok(sameDay.includes(" ~ ") && sameDay.split(" ~ ")[1].length === 5, `同日区间应省略月日：${sameDay}`);
    ok(crossDay.includes(" ~ ") && crossDay.split(" ~ ")[1].length > 5, `跨日区间应保留月日：${crossDay}`);
    ok(crossYear.includes(" ~ ") && crossYear.split(" ~ ")[1].length > 5, `跨年同月日应保留月日：${crossYear}`);
    ok(!single.includes(" ~ ") && sameMin === single && inverted === single && badHi === single && bigHi === single, `同分钟/无效/倒挂/越界 eta_hi 应退回单值：${sameMin} / ${inverted} / ${badHi} / ${bigHi}`);
    const dRange = run(P, `etaDurRangeText(${tBase + 3600}, ${tBase + 10800}, ${tBase})`);
    const dSingle = run(P, `etaDurRangeText(${tBase + 3600}, null, ${tBase})`);
    const dLag = run(P, `etaDurRangeText(${tBase - 120}, ${tBase - 30}, ${tBase})`);
    const dSameDur = run(P, `etaDurRangeText(${tBase + 3540}, ${tBase + 3550}, ${tBase})`);
    const dBig = run(P, `etaDurRangeText(1e15, null, ${tBase})`);
    const dNeg = run(P, `etaDurRangeText(-10, null, ${tBase})`);
    ok(dRange.includes("剩余约 ") && dRange.includes(" ~ ") && !dSingle.includes(" ~ "), `时长区间格式化异常：${dRange} / ${dSingle}`);
    ok(dLag === "即将完成" && !dLag.includes("0 秒"), `滞后快照不应吐出即将完成 ~ 0 秒：${dLag}`);
    ok(!dSameDur.includes(" ~ "), `同精度时长不应重复输出 ~：${dSameDur}`);
    ok(dBig === "" && dNeg === "" && run(P, `etaRangeText(1e15, null)`) === "—", `越界/负值与 etaRangeText 应一致过滤：${dBig} / ${dNeg}`);
  });
  registerSvgAndFilterMenu(ctx);
};

function registerPostAndNetworkRetries(ctx) {
  const {ok, t, ta, has, pgSrc, OV, PJ, RR, EVN, mkCtx, run, ovCtx, el} = ctx;
  t("overview", "写请求经 postJSON：带 JSON 类型与 JSON 请求体，看板只认 application/json 的 POST（#158）；原来没带类型的立即采集（两页）、续租预备、探测也经它", () => {
    const O2 = ovCtx(OV, RR), P2 = mkCtx(pgSrc, PJ, {filename: "page.js"});
    const spy = `SF = []; fetch = (u, o) => { SF.push([u, o.method, o.headers?.["Content-Type"], o.body]); return new Promise(() => {}); };`;
    run(O2, spy + `collectNow(); collectNow(true); renewAct("reserve", "srv-a"); probeNow("srv-a")`);
    run(P2, spy + `collectNow()`);
    const got = C => run(C, "JSON.stringify(SF)");
    ok(got(O2) === JSON.stringify([["collect?async=1", "POST", "application/json", "{}"], ["collect?async=1&fresh=1", "POST", "application/json", "{}"],
      ["renew/srv-a/reserve", "POST", "application/json", "{}"], ["fleet/probe/srv-a", "POST", "application/json", "{}"]]), "工作台：" + got(O2));
    ok(got(P2) === JSON.stringify([["collect?async=1", "POST", "application/json", "{}"]]), "项目页：" + got(P2));
  });

  // 看板服务重启的那几秒（#177）：fetch 抛 TypeError（Safari「Load failed」）。页面上不露原始报错，说人话；
  // 定时取数只在顶栏标连不上、提早再试，连上自动恢复；立即采集与读数据自动重试；会改状态的写请求只发一次、提示再点
  const NETFAIL = `fetch = (u, o) => { SF.push(u); return Promise.reject(new TypeError("Load failed")); }`;
  const NETTIMERS = `T = []; setTimeout = (f, ms) => { T.push(ms); if (ms < 15000 && !NOT) Promise.resolve().then(f); return 0; }; NOT = false;`;
  checkAsyncCollect(ctx, NETTIMERS);
  ta("overview", "立即探测读响应体时断开，提示等待页面刷新；收到响应后不重发", async () => {
    const O = ovCtx(OV, RR);
    run(O, `N = 0; ${NETTIMERS}
      fetch = () => {
        if (++N === 1) return Promise.reject(new TypeError("Load failed"));
        return Promise.resolve({ok: true, json: async () => D.fleet});
      };`);
    await run(O, 'probeNow("srv-a")');
    ok(run(O, 'N === 2 && !PERR["srv-a"] && !PROBING'), "收响应前断开后没有自动恢复");
    run(O, `N = 0; R = 0; fetch = u => {
      if (u === "overview.json") { R++; return Promise.resolve({ok: true, json: async () => D}); }
      N++; return Promise.resolve({ok: true, json: async () => { throw new TypeError("Load failed"); }});
    };`);
    await run(O, 'probeNow("srv-a")');
    ok(run(O, 'N === 1 && R === 1 && PERR["srv-a"] === "探测失败：" + netText("write")'), "读响应体断开后没有刷新概览，重发了探测或露出原始错误");
    run(O, `N = 0; fetch = () => { N++; return Promise.resolve({ok: false, status: 409, json: async () => ({error: "回到内网再操作"})}); };`);
    await run(O, 'probeNow("srv-a")');
    ok(run(O, 'N === 1 && PERR["srv-a"] === "探测失败：回到内网再操作"'), "HTTP 拒绝应直接显示服务端原因");
  });
  ta("overview", "看板服务连不上（#177、#1915）：前 2 次静默宽限、第 3 次温和重连、超阈值升级错误、连上恢复；立即采集与读数自动重试；写请求不重发", async () => {
    const O = ovCtx(OV, RR);
    run(O, `SF = []; NOT = true; ${NETTIMERS.replace("NOT = false;", "")} ${NETFAIL}`);
    await run(O, "poll()");
    ok(run(O, "OFFLINE") === null && run(O, "NET_STATE") === "grace", "第 1 次断连应静默宽限：" + run(O, "OFFLINE"));
    ok(run(O, "T.some(ms => ms < 15000)"), "连不上时没有提早再取：" + run(O, "JSON.stringify(T)"));
    await run(O, "poll()");
    ok(run(O, "OFFLINE") === null && run(O, "NET_STATE") === "grace", "第 2 次断连仍应静默宽限");
    await run(O, "poll()");
    const soft = run(O, "OFFLINE");
    ok(soft === "正在重新连接，稍后自动恢复" && run(O, "NET_STATE") === "soft", "第 3 次断连应显示温和提示：" + soft);
    run(O, "render(true)"); const softTop = el(O, "top").innerHTML;
    has(softTop, "正在重新连接，稍后自动恢复", "温和提示顶栏");
    has(softTop, 'data-net-soft="1"', "温和提示样式");
    ok(!/var\(--bad\)/.test(softTop), "温和提示不应标红：" + softTop);
    for (let i = 0; i < 3; i++) await run(O, "poll()");
    const off = run(O, "OFFLINE");
    ok(off === run(O, 'netText("poll")') && !/Load failed/.test(off), "超阈值后应升级原有断连提示：" + off);
    run(O, "render(true)"); const top = el(O, "top").innerHTML;
    has(top, run(O, 'netText("poll")'), "顶栏"); ok(!/Load failed/.test(top), "顶栏露了浏览器的原始报错");
    run(O, `fetch = u => { SF.push(u); return Promise.resolve({ok: true, json: () => Promise.resolve(JSON.parse(JSON.stringify(D)))}); }`);
    await run(O, "poll()"); ok(run(O, "OFFLINE") === null && run(O, "NET_STATE") === "" && run(O, "NETN") === 0, "连上了还标着连不上或未清零计数");
    // 立即采集：连不上两次后连上，自动重试到成
    run(O, `SF = []; NOT = false; N = 0; fetch = u => { SF.push(u); return ++N <= 2 ? Promise.reject(new TypeError("Load failed")) : Promise.resolve({ok: true, json: async () => u.startsWith("collect") ? {state: "done"} : structuredClone(D)}); }`);
    await run(O, "collectNow()");
    ok(run(O, "SF.filter(u => u === 'collect?async=1').length") === 3 && run(O, "OFFLINE") === null && !run(O, "BUSY"), "立即采集没自动重试到成：" + run(O, "JSON.stringify([SF, OFFLINE])"));
    // 一直连不上：重试完说一句，不露原始报错
    run(O, `SF = []; ${NETFAIL}`); await run(O, "collectNow()");
    ok(run(O, "SF.length") === run(O, "NET_WAIT.length") + 1, "立即采集重试次数：" + run(O, "SF.length"));
    ok(run(O, "OFFLINE") === "立即采集失败：" + run(O, 'netText("gave")'), "重试完的说法：" + run(O, "OFFLINE"));
    // 读数据（记录）：连不上一次后连上
    run(O, `SF = []; N = 0; fetch = u => { SF.push(u); return ++N <= 1 ? Promise.reject(new TypeError("Load failed")) : Promise.resolve({ok: true, json: () => Promise.resolve({rows: [], more: false})}); }`);
    await run(O, `loadRecs("host=srv-a")`); ok(run(O, "SF.length") === 2 && !run(O, 'RECS["host=srv-a"].err'), "读记录没自动重试：" + run(O, "JSON.stringify(RECS)"));
    // 会改状态的写请求：只发一次，说法是 netText("write")
    const W = run(O, 'netText("write")');
    run(O, `SF = []; POP = null; ${NETFAIL}`);
    await run(O, `schedAct("wu", "proj-a")`);
    await new Promise(r => setImmediate(r));
    ok(run(O, "SF.filter(u => u.startsWith('sched/')).length") === 1, "改权重连不上时重发了：" + run(O, "JSON.stringify(SF)"));
    ok(run(O, "SMSG") === "改权重没成：" + W, "改权重的提示：" + run(O, "SMSG"));
    await run(O, `renewAct("reserve", "srv-a")`);
    ok(run(O, "SF.filter(u => u.startsWith('renew/')).length") === 1, "预备续租连不上时重发了");
    ok(run(O, 'RERR["srv-a"]') === W, "预备续租的提示：" + run(O, 'RERR["srv-a"]'));
    let err = null; try { await run(O, `regPost("rm", {items: []})`); } catch (e) { err = e; }
    ok(err && err.message === W && run(O, "SF.filter(u => u.startsWith('reg/')).length") === 1, "移除登记连不上时重发了或说法不对");
    err = null; try { await run(O, `fleetPost("renew", {})`); } catch (e) { err = e; }
    ok(err && err.message === W && run(O, "SF.filter(u => u.startsWith('fleet/op/')).length") === 1, "平台操作连不上时重发了或说法不对");
  });
  ta("project", "项目页：看板服务连不上（#177、#1915）前 2 次静默、第 3 次温和重连、超阈值升级错误；立即采集自动重试", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P, `SF = []; NOT = true; ${NETTIMERS.replace("NOT = false;", "")} ${NETFAIL}`);
    await run(P, "poll()");
    await run(P, "poll()");
    ok(run(P, "OFFLINE") === null && run(P, "NET_STATE") === "grace", "项目页前 2 次断连应静默：" + run(P, "OFFLINE"));
    ok(run(P, "T.some(ms => ms < 15000)"), "项目页连不上时没有提早再取");
    await run(P, "poll()");
    ok(run(P, "OFFLINE") === "正在重新连接，稍后自动恢复" && run(P, "NET_STATE") === "soft", "项目页第 3 次断连应显示温和提示：" + run(P, "OFFLINE"));
    run(P, "render()"); const softApp = P.document.getElementById("app").innerHTML;
    has(softApp, 'data-net-soft="1"', "项目页温和提示样式");
    ok(!softApp.includes("var(--bad)") || !softApp.includes(run(P, 'netText("poll")')), "项目页温和态不应显示断连红字");
    for (let i = 0; i < 3; i++) await run(P, "poll()");
    ok(run(P, "OFFLINE") === run(P, 'netText("poll")'), "项目页超阈值后应升级断连提示：" + run(P, "OFFLINE"));
    run(P, "render()"); const app = P.document.getElementById("app").innerHTML;
    has(app, run(P, 'netText("poll")'), "项目页顶栏"); ok(!/Load failed/.test(app), "项目页露了浏览器的原始报错");
    run(P, `SF = []; NOT = false; N = 0; fetch = u => { SF.push(u); return ++N <= 2 ? Promise.reject(new TypeError("Load failed"))
      : Promise.resolve({ok: true, json: () => Promise.resolve(u.startsWith("collect") ? {state: "done"} : JSON.parse(JSON.stringify(D)))}); }`);
    await run(P, "collectNow()");
    ok(run(P, "SF.filter(u => u === 'collect?async=1').length") === 3 && run(P, "OFFLINE") === null, "项目页立即采集没自动重试到成：" + run(P, "JSON.stringify([SF, OFFLINE])"));
  });
  ta("overview", "#1915 轮询瞬时错误分类：502/504/重启 503 静默宽限与温和升级、304 复位、时间超阈值升级、401/403 与非重启 503 及写请求即时报错", async () => {
    const O = ovCtx(OV, RR);
    run(O, `
      T = [];
      setTimeout = (f, ms) => { T.push(ms); return T.length; };
      clearTimeout = () => {};
      mkResp = (status, body) => Promise.resolve({
        ok: status >= 200 && status < 300,
        status,
        headers: {get: () => null},
        json: async () => body,
      });
    `);
    // a) 已有快照时连续 2 次 HTTP 502 静默重试，第 3 次返回 304 立即清零且页面不标红
    run(O, `fetch = () => mkResp(502, null);`);
    await run(O, "poll()");
    await run(O, "poll()");
    ok(run(O, "OFFLINE") === null && run(O, "NET_STATE") === "grace" && run(O, "NETN") === 2, "连续 2 次 502 应静默宽限");
    ok(run(O, "JSON.stringify(T)") === "[1000,2000]", "退避间隔应按 NET_WAIT：" + run(O, "JSON.stringify(T)"));
    run(O, `fetch = () => mkResp(304, null);`);
    await run(O, "poll()");
    ok(run(O, "OFFLINE") === null && run(O, "NETN") === 0 && run(O, "NET_SINCE") === 0 && run(O, "NET_STATE") === "", "304 应立即清零失败计数");
    // b) 重启标记 503（shutting_down: true）：第 3 次显示温和更新提示，持续超 18s 升级原有断连提示
    run(O, `T = []; fetch = () => mkResp(503, {error: "重启中", shutting_down: true});`);
    await run(O, "poll()");
    await run(O, "poll()");
    await run(O, "poll()");
    ok(run(O, "OFFLINE") === "服务正在更新，稍后自动恢复" && run(O, "NET_STATE") === "soft", "重启 503 第 3 次应显示更新提示：" + run(O, "OFFLINE"));
    run(O, "render(true)");
    has(el(O, "top").innerHTML, 'data-net-soft="1"', "重启 503 顶栏应为温和样式");
    ok(!/var\(--bad\)/.test(el(O, "top").innerHTML), "重启 503 温和态不应标红");
    // 504 同样计入瞬时失败，持续超过 18s 立即升级原有断连错误提示
    run(O, `NET_SINCE = Date.now() - 19000; fetch = () => mkResp(504, null);`);
    await run(O, "poll()");
    ok(run(O, "OFFLINE") === run(O, 'netText("poll")') && run(O, "NET_STATE") === "err", "超过 18s 后应升级原有断连提示：" + run(O, "OFFLINE"));
    run(O, "render(true)");
    has(el(O, "top").innerHTML, "var(--bad)", "超阈值后顶栏应恢复红错样式");
    // d) 401/403 与非重启 503 必须即时报错、不静默、不安排自动重试；POST 写请求遇 502 不重试
    for (const st of [401, 403, 503]) {
      run(O, `pollNetReset(); T = []; fetch = () => mkResp(${st}, {error: "denied"});`);
      await run(O, "poll()");
      ok(run(O, "NET_STATE") === "err" && run(O, "T.length") === 0, `HTTP ${st} 不应静默或重试`);
      has(run(O, "OFFLINE"), "HTTP " + st, `HTTP ${st} 报错文案`);
    }
    run(O, `SF = []; fetch = u => { SF.push(u); return mkResp(502, {error: "bad gateway"}); };`);
    const postRes = await run(O, `postJSON("api/test", {a: 1})`);
    ok(postRes.status === 502 && run(O, "SF.length") === 1, "POST 写请求遇 502 不得自动重试");
  });
  ta("project", "#1915 首次加载无旧数据遇 502 保留温和重连加载态并有限退避，超阈值后切错误态，401 即时报错", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P, `
      D = null; NOW = 0; SWITCH_LOADING = true; SWITCH_TITLE = "Proj A"; SWITCH_ERR = ""; SWITCH_MSG = "";
      T = [];
      setTimeout = (f, ms) => { T.push(ms); return T.length; };
      clearTimeout = () => {};
      mkResp = (status, body) => Promise.resolve({
        ok: status >= 200 && status < 300, status,
        headers: {get: () => null}, json: async () => body,
      });
      fetch = () => mkResp(502, null);
    `);
    await run(P, "poll()");
    ok(run(P, "SWITCH_ERR") === "" && run(P, "SWITCH_MSG") === "正在重新连接，稍后自动恢复" && run(P, "NET_STATE") === "soft", "首次加载 502 应保留温和重连态");
    const html1 = P.document.getElementById("app").innerHTML;
    has(html1, 'role="status"', "首次加载温和态 role");
    has(html1, "正在重新连接，稍后自动恢复", "首次加载温和文案");
    ok(!html1.includes('role="alert"'), "首次加载 502 不应立即弹红错");
    // 有限退避 5 次后第 6 次超过阈值：转为错误态并停止继续排自动重试定时器
    for (let i = 0; i < 4; i++) await run(P, "poll()");
    ok(run(P, "T.length") === 5, "有限退避应恰好排 5 次：" + run(P, "T.length"));
    await run(P, "poll()");
    ok(run(P, "NET_STATE") === "err" && run(P, "SWITCH_ERR") === run(P, 'netText("poll")') && run(P, "T.length") === 5, "超阈值后应切错误态且不再自动重试");
    has(P.document.getElementById("app").innerHTML, 'role="alert"', "超阈值后应显示错误 alert");
    // 首次加载遇 401 即时报错，不静默不重试
    run(P, `pollNetReset(); SWITCH_ERR = ""; SWITCH_MSG = ""; T = []; fetch = () => mkResp(401, null);`);
    await run(P, "poll()");
    ok(run(P, "NET_STATE") === "err" && run(P, "T.length") === 0 && run(P, "SWITCH_ERR").includes("HTTP 401"), "首次加载 401 必须即时报错");
  });
  ta("project", "项目页打开时 events.json 连不上（#177，Codex 审查 #179）：不等重试，先用页面里的快照画出来；取不到的事件交给下一轮定时取数补", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});      // 桩里的 setTimeout 不触发：要是等重试，loadEvents 永远不回来
    run(P, `SF = []; EV_PROM = null; EV_INFLIGHT = 0; ${NETFAIL}; DONE = false; loadEvents().then(() => { DONE = true; })`);
    for (let i = 0; i < 20; i++) await Promise.resolve();
    ok(run(P, "DONE"), "events.json 连不上时 loadEvents 在等重试，首次渲染被挡住");
    run(P, `SF = []; EVJ = ${JSON.stringify(JSON.stringify(EVN))}; fetch = u => { SF.push(u); return Promise.resolve({ok: true, json: () => Promise.resolve(u.startsWith("events") ? JSON.parse(EVJ) : JSON.parse(JSON.stringify(D)))}); }`);
    await run(P, "poll()");
    await run(P, "EV_PROM");
    ok(run(P, "SF.some(u => u.startsWith('events.json?days='))") && run(P, "EVOK"), "快照没变时下一轮没补取事件：" + run(P, "JSON.stringify(SF)"));
  });
}

function registerOverviewPolling(ctx) {
  const {ok, t, ta, OV, RR, run, fire, ovCtx, once} = ctx;
  t("common", "etagFetch / etagClear / visPoll 只在 common.js 定义一次（#460）", () => {
    for (const fn of ["etagFetch", "etagClear", "visPoll"]) once(fn);
  });

  ta("overview", "工作台 ETag/304 跳过解析与重绘、collectNow 复用 ETag、visibilitychange 后台暂停与切回前台补拉（#460）", async () => {
    const O = ovCtx(OV, RR);
    run(O, `
      CALLS = []; RENDERS = 0;
      const _render0 = render;
      render = how => { RENDERS++; return _render0(how); };
      fetch = (u, o) => {
        CALLS.push([u, o?.headers?.["If-None-Match"] || null]);
        if (CALLS.length === 1) {
          return Promise.resolve({
            ok: true, status: 200,
            headers: {get: k => k.toLowerCase() === "etag" ? '"ov-v1"' : null},
            json: async () => ({...JSON.parse(JSON.stringify(D)), generated: D.generated + 10}),
          });
        }
        return Promise.resolve({
          ok: false, status: 304,
          headers: {get: k => k.toLowerCase() === "etag" ? '"ov-v1"' : null},
          json: async () => { throw new Error("304 不应调用 json()"); },
        });
      };
    `);
    await run(O, "poll()");
    ok(run(O, "RENDERS") === 1 && run(O, 'ETAGS["overview.json"]') === '"ov-v1"', "首次 200 应记录 ETag 并重画");
    await run(O, "poll()");
    ok(run(O, "RENDERS") === 1, "304 不应触发重绘：" + run(O, "RENDERS"));
    ok(run(O, "CALLS[1][1]") === '"ov-v1"', "第二次轮询应带 If-None-Match：" + run(O, "JSON.stringify(CALLS)"));
    // 离线后收到 304 应清除 OFFLINE 并重画一次
    run(O, 'OFFLINE = "暂时连不上"');
    await run(O, "poll()");
    ok(run(O, "OFFLINE") === null && run(O, "RENDERS") === 2, "离线恢复收到 304 应清除离线状态并重画");
    // visibilitychange 后台暂停与切回前台立即补拉（带当前 ETag）
    run(O, `
      IVS = new Map(); NID = 0; CLEARED = [];
      setInterval = (fn, ms) => { const id = ++NID; IVS.set(id, {fn, ms}); return id; };
      clearInterval = id => { CLEARED.push(id); IVS.delete(id); };
      CALLS = [];
      document.hidden = true;
    `);
    fire(O, "visibilitychange", O.document);
    ok(run(O, "IVS.size") === 0, "切后台不应存在活跃轮询定时器");
    run(O, "document.hidden = false");
    fire(O, "visibilitychange", O.document);
    await new Promise(r => setImmediate(r));
    ok(run(O, "CALLS.length") === 1 && run(O, "CALLS[0][0]") === "overview.json" && run(O, "CALLS[0][1]") === '"ov-v1"',
      "切回前台应立即带 If-None-Match 补拉一次：" + run(O, "JSON.stringify(CALLS)"));
    ok(run(O, "IVS.size") === 1 && [...O.IVS.values()][0].ms === 15000, "切回前台应恢复 15s 定时器");
    run(O, "document.hidden = true");
    fire(O, "visibilitychange", O.document);
    ok(run(O, "IVS.size") === 0 && run(O, "CLEARED.length") >= 1, "再次切后台应暂停轮询定时器");
    // 命中采集缓存也立刻带旧标记补拉，304 不解析响应体。
    run(O, `CALLS = []; fetch = async (u, o) => {
      CALLS.push([u, o?.headers?.["If-None-Match"] || null]);
      if (u.startsWith("collect")) return {ok: true, status: 202, json: async () => ({state: "done", cached: true})};
      return {status: 304};
    }`);
    await run(O, "collectNow()");
    ok(run(O, `CALLS[1][0] === "overview.json" && CALLS[1][1] === '"ov-v1"' && !OFFLINE`), "完成后未带原 ETag 刷新");
    // 响应体读取/解析失败时不得提前写入 ETag（Codex P2）
    run(O, `
      ETAGS["overview.json"] = '"ov-old"';
      fetch = () => Promise.resolve({
        ok: true, status: 200,
        headers: {get: k => k.toLowerCase() === "etag" ? '"ov-broken"' : null},
        json: async () => { throw new TypeError("Load failed"); },
      });
    `);
    await run(O, "poll()");
    ok(run(O, 'ETAGS["overview.json"]') === '"ov-old"', "响应体读取失败不应写入新 ETag：" + run(O, 'ETAGS["overview.json"]'));
    // 后台状态下在途请求断连失败时不得重新安排 pollNet 重试定时器（Codex P2）
    run(O, `
      RETRY_T = [];
      setTimeout = (fn, ms) => { RETRY_T.push(ms); return 1; };
      document.hidden = true;
      fetch = () => Promise.reject(new TypeError("Load failed"));
    `);
    await run(O, "poll()");
    ok(run(O, "RETRY_T.length") === 0, "隐藏页断连失败不应启动重试定时器：" + run(O, "JSON.stringify(RETRY_T)"));
  });
}

function registerProjectFramePolling(ctx) {
  const {ok, ta, pgSrc, PJ, mkCtx, run} = ctx;
  ta("project", "#519 隐藏项目 iframe 暂停 15s 轮询、切回超 15s 立即补拉、poll/collectNow 异步刷新 events 不阻塞 UI", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P, `
      IVS = new Map(); NID = 0; CALLS = []; REDRAWS = 0; EVOK = true;
      setInterval = (fn, ms) => { const id = ++NID; IVS.set(id, {fn, ms}); return id; };
      clearInterval = id => { IVS.delete(id); };
      const _rd0 = redraw; redraw = () => { REDRAWS++; return _rd0(); };
      let evResolve;
      globalThis._evPending = new Promise(r => { evResolve = r; });
      globalThis._evResolve = evResolve;
      fetch = (u, o) => {
        CALLS.push(u);
        if (u.startsWith("events.json")) return globalThis._evPending;
        if (u === "collect?async=1") return Promise.resolve({ok: true, status: 202, json: async () => ({state: "done"})});
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({...JSON.parse(JSON.stringify(D)), generated: D.generated + 10})});
      };
      POLL_CTL = visPoll(poll, 15000, frameVisible);
    `);
    ok(run(P, "IVS.size") === 1, "可见 iframe 应开启轮询");
    run(P, "window.setActive(false)");
    ok(run(P, "IVS.size") === 0, "隐藏 iframe 应暂停 15s 轮询");
    await run(P, "poll()");
    ok(run(P, "CALLS.length") === 0, "隐藏态直接调 poll() 不应发请求");
    run(P, "lastPollOk = Date.now() - 20000; window.setActive(true)");
    await new Promise(r => setImmediate(r));
    ok(run(P, "IVS.size") === 1 && run(P, "CALLS.includes('snapshot.json?lite=1')") && run(P, "REDRAWS >= 1"),
      "切回可见且超 15s 应立即补拉并完成 redraw（不死等挂起的 events.json）");
    // collectNow 拿到新快照后立即解除 BUSY，不死等 events.json
    await run(P, "collectNow()");
    ok(run(P, "BUSY === false"), "collectNow 收到快照后应立即解除 BUSY，不等待 events.json");
  });
  checkUiPlainLanguage(ctx);
}

function checkAsyncCollect(ctx, NETTIMERS) {
  const {ok, t, ta, has, once, ovSrc, pgSrc, OV, PJ, RR, mkCtx, run, app, ovCtx, el, fire} = ctx;
  t("collect", "采集提交、状态查询和清理各有一个实现", () => {
    once("triggerAsyncCollect");
    once("stopAsyncCollect");
  });
  const pending = {accepted: true, state: "collecting", target_run: 3, done_run: 2, generation: "abc"};
  ta("collect", "两页共用目标轮次、防连点、完成即刷新；离线页面不发请求", async () => {
    for (const [src, snap, key, pollUrl] of [[ovSrc, OV, "overview.json", "overview.json"], [pgSrc, PJ, "snapshot.json", "snapshot.json?lite=1"]]) {
      const c = mkCtx(src, snap);
      run(c, `${NETTIMERS} SF = []; fetch = async u => {
        SF.push(u);
        if (u.includes("async=1")) return {ok:true, status:202, json:async () => (${JSON.stringify(pending)})};
        if (u.startsWith("collect/")) return {ok:true, status:200, json:async () => ({state:"done", done_run:3})};
        return {status:304};
      }; TASK = collectNow(); collectNow();`);
      ok(run(c, "BUSY && SF.length === 1"), "连点触发重复采集");
      for (const width of [375, 1200]) {
        c.innerWidth = width;
        run(c, "render(true)");
        const top = key === "overview.json" ? el(c, "top").innerHTML : app(c);
        has(top, "采集中…");
        has(top, "data-now disabled");
        if (key === "overview.json") {
          has(top, 'aria-busy="true"');
          has(top, '<span class="dsk">采集中…</span>');
          has(top, 'type="rotate"');
        }
      }
      await run(c, "TASK");
      ok(run(c, "!OFFLINE && !BUSY"), "完成后未恢复按钮");
      ok(run(c, 'SF[1] === "collect/status.json?target_run=3&generation=abc"') && c.SF[2] === pollUrl, "请求顺序错误：" + c.SF);
      const f = mkCtx(src, snap, {protocol: "file:"});
      await run(f, "SF = []; fetch = u => SF.push(u); collectNow()");
      ok(run(f, "!BUSY && !SF.length"), "离线页面仍触发采集");
    }
  });
  ta("collect", "失败、项目撤权或移除、转备用均停止查询，顶栏提示", async () => {
    for (const [status, body, hint] of [[200, {state:"error", error:"采集出错"}, "采集出错"],
          [401, null, "登录已过期，请刷新重新登录"], [502, null, "HTTP 502"], [403, {error:"无权采集"}, "无权"], [404, {state:"removed"}, "项目已移除"], [409, {standby:true}, "备用"]]) {
      const c = mkCtx(pgSrc, PJ);
      run(c, `${NETTIMERS} N = 0; fetch = async u => ++N === 1
        ? {ok:true, status:202, json:async () => (${JSON.stringify(pending)})}
        : {ok:${status === 200}, status:${status}, json:async () => (${JSON.stringify(body)})};`);
      await run(c, "collectNow()");
      ok(run(c, "N === 2 && !BUSY"), "终态后继续查询或按钮未恢复");
      has(app(c), hint);
    }
  });
  ta("collect", "切工作台路由继续采集，两页隐藏标签暂停，回前台立即补查原轮次", async () => {
    for (const [src, snap] of [[ovSrc, OV], [pgSrc, PJ]]) {
      const c = mkCtx(src, snap);
      run(c, `TIMERS = new Map(); setTimeout = (fn, ms) => { TIMERS.set(ms, fn); return ms; };
        clearTimeout = ms => TIMERS.delete(ms);
        URLS = []; N = 0;
        fetch = async u => {
          URLS.push(u);
          if (!u.startsWith("collect")) return {status:304};
          return {ok:true, status:200, json:async () => ++N < 3 ? ${JSON.stringify(pending)} : {state:"done"}};
        };
        TASK = collectNow(); CTL = COLLECT_CTL;`);
      await new Promise(r => setImmediate(r));
      if (src === ovSrc) run(c, 'location.hash = "#/hosts"; onRoute()');
      ok(run(c, "BUSY && TIMERS.has(1500)"), "工作台切页中止采集");
      c.document.hidden = true;
      fire(c, "visibilitychange", c.document);
      ok(run(c, "BUSY && !CTL.signal.aborted && !TIMERS.has(1500) && !TIMERS.has(120000)"), "标签隐藏未暂停");
      c.document.hidden = false;
      fire(c, "visibilitychange", c.document);
      await new Promise(r => setImmediate(r));
      ok(run(c, "CTL === COLLECT_CTL && N === 2 && TIMERS.has(1500)"), "回前台未立即补查并继续等待");
      run(c, "TIMERS.get(1500)()");
      await run(c, "TASK");
      ok(run(c, '!BUSY && N === 3 && URLS.filter(u => u === "collect/status.json?target_run=3&generation=abc").length === 2'), "补查丢失目标轮次");
      ok(c.URLS.at(-1) === "overview.json" || c.URLS.at(-1).startsWith("events.json"), "完成未刷新");
    }
  });
  ta("collect", "反代返回非 JSON、嵌入项目已离开时，工作台仍能结束采集并提示", async () => {
    const c = ovCtx(OV, RR);
    run(c, `FRAME = "proj-a";
      document.querySelectorAll = s => s === "#frames iframe" ? [{dataset:{p:FRAME}, attrs:{}, setAttribute(k,v){this.attrs[k]=String(v);}, getAttribute(k){return this.attrs[k]??null;}, removeAttribute(k){delete this.attrs[k];}, contentWindow:{collectNow(){ throw new Error("已离开"); }}}] : [];
      fetch = async () => ({ok:false, status:504, json:async () => { throw new SyntaxError("模拟网页"); }});`);
    await run(c, "collectNow()");
    has(run(c, "OFFLINE"), "HTTP 504");
    ok(!run(c, "BUSY"), "未解除采集态");
  });
  ta("collect", "采集完成后快照未变也清除事件标记并重画时间线", async () => {
    const c = mkCtx(pgSrc, PJ);
    run(c, `EVOK = true; EV_DAYS = evNeedDays(); ETAGS["events.json"] = "旧标记";
      NEXT = []; UPDATED = false; drawTimeline = () => { if (EV === NEXT) UPDATED = true; }; HEADERS = [];
      fetch = async (u, o) => {
        if (u.startsWith("collect")) return {ok:true, status:202, json:async () => ({state:"done"})};
        if (u.startsWith("snapshot.json")) return {status:304};
        HEADERS.push(o.headers?.["If-None-Match"]);
        return {ok:true, status:200, json:async () => NEXT};
      };`);
    await run(c, "collectNow()");
    await new Promise(r => setImmediate(r));
    ok(run(c, "HEADERS.length === 1 && !HEADERS[0] && UPDATED"), "事件未无条件刷新一次");
  });
  ta("collect", "上一轮的中止回调晚到时保留新一轮状态", async () => {
    const c = mkCtx(pgSrc, PJ);
    run(c, `AbortController = class extends AbortController {
        abort() { Promise.resolve().then(() => super.abort()); }
      };
      fetch = async () => ({ok:true, status:202, json:async () => (${JSON.stringify(pending)})});
      OLD = collectNow();`);
    await new Promise(r => setImmediate(r));
    run(c, "NEXT = collectNow(true); CURRENT = COLLECT_CTL");
    await run(c, "OLD");
    ok(run(c, "BUSY && COLLECT_CTL === CURRENT && !CURRENT.signal.aborted"), "旧轮次误清了新轮次");
    run(c, "stopAsyncCollect()");
    await run(c, "NEXT");
    ok(run(c, "!BUSY && !COLLECT_CTL"), "新一轮无法清理");
  });
  ta("collect", "隐藏项目、离开页面或超时，取消等待和定时器", async () => {
    for (const action of ["setActive(false)", "winOn.pagehide.forEach(fn => fn())", "TIMERS.get(120000)()"]) {
      const c = mkCtx(pgSrc, PJ);
      run(c, `TIMERS = new Map(); setTimeout = (fn, ms) => { TIMERS.set(ms, fn); return ms; };
        clearTimeout = ms => TIMERS.delete(ms);
        N = 0; fetch = async () => { N++; return {ok:true, status:202, json:async () => (${JSON.stringify(pending)})}; };
        TASK = collectNow();`);
      await new Promise(r => setImmediate(r));
      ok(run(c, "BUSY && TIMERS.has(1500)"), "未开始等待");
      run(c, action);
      await run(c, "TASK");
      ok(run(c, "!BUSY && N === 1 && !TIMERS.has(1500) && !TIMERS.has(120000)"), action);
      if (action.includes("120000")) has(run(c, "OFFLINE"), "超时");
    }
  });
}

/* ---------- #1163 面向用户的禁内部术语防回归门禁（CI 阻断） ---------- */
function checkUiPlainLanguage(ctx) {
  const {J, ok, t, lgHtml, OV, OVU, OVUP, OVMG, PJ, PJMG, PJS, RR, EVN, ROUTES, USER_ME, ovCtx, pjCtx, accCtx, app, side, page, run} = ctx;
  t("common", "#1163 全站可见文案与帮助词典严禁回流内部工程黑话", () => {
    // 明确白名单：日常自然中文词汇（如「垃圾桶」）不在拦截之列；其余内部实现术语一律禁止出现在用户可见文本与悬停提示中
    const JARGON_RE = /采样桶|(?<!垃圾)桶|探针|硬熔断|熔断|退避|推模式|降级口径|自动降级|心跳超时|下次心跳|心跳|非占位|暂停占位|占位任务|占位占用|未知时长占位|占位保活|仅出站|出站\s*(?:HTTPS\s*)?Agent|入站\s*SSH|项目快照|快照仅保留|快照已过时|当前快照未确认|离线快照模式|回填|调整轮询|按序轮询|双向长轮询/;
    const decodeEnt = s => s.replace(/&quot;/g, '"').replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&").replace(/&#39;/g, "'");
    const visibleCopy = html => {
      const attrs = [...String(html || "").matchAll(/\b(?:data-tip|title|aria-label)="([^"]*)"/g)].map(m => decodeEnt(m[1]));
      const body = String(html || "")
        .replace(/<script\b[\s\S]*?<\/script>/gi, " ")
        .replace(/<style\b[\s\S]*?<\/style>/gi, " ")
        .replace(/<code\b[^>]*>[\s\S]*?<\/code>/gi, " ")
        .replace(/<[^>]+>/g, " ");
      return decodeEnt(body) + "\n" + attrs.join("\n");
    };
    const checkCopy = (where, html) => {
      const txt = visibleCopy(html);
      const m = JARGON_RE.exec(txt);
      if (m) {
        const i = m.index;
        const snippet = txt.slice(Math.max(0, i - 18), i + m[0].length + 18).replace(/\s+/g, " ");
        ok(false, `${where} 出现禁用的内部术语「${m[0]}」：…${snippet}…`);
      }
    };

    // 1. 管理员视角：遍历全部工作台路由 + 帮助抽屉 + 抢卡 + Colab + 账号页
    const OA = ovCtx(OV, RR, "#/");
    const adminRoutes = [...new Set([...ROUTES, "#/help", "#/help/scm", "#/help/pool", "#/hosts/scm/grab", "#/colab", "#/me"])];
    for (const r of adminRoutes) checkCopy(`工作台管理员 ${r}`, page(OA, r));
    checkCopy("工作台管理员侧栏", side(OA));

    // 2. 普通用户视角（单机与算力池成员）
    const OU = accCtx(OVU, USER_ME, "#/");
    for (const r of ["#/", "#/hosts", "#/hosts/custom", "#/hosts/colab", "#/disk", "#/log", "#/me", "#/help"]) {
      checkCopy(`工作台普通用户 ${r}`, page(OU, r));
    }
    const OP = accCtx(OVUP, USER_ME, "#/pool");
    checkCopy("工作台池成员 #/pool", page(OP, "#/pool"));

    // 3. 额外专项快照：临时实例、自动抢卡（含 tripped/needs_reconcile/cleanup_failed）、全主机档案、多卡
    for (const [file, routes] of [
      ["overview_ephemeral.json", ["#/", "#/hosts/colab", "#/colab", "#/host/colab-t4-01", "#/host/colab-l4-down"]],
      ["overview_colab.json", ["#/", "#/colab", "#/colab/edit/colab%3Aboss", "#/colab/edit/colab%3Aboss/members", "#/colab/grab/colab%3Aboss", "#/colab/cu/colab%3Aboss", "#/colab/events/colab%3Aboss"]],
      ["overview_colab_guard.json", ["#/colab", "#/colab/grab/colab%3Arescue", "#/colab/grab/colab%3Amemberoff"]],
      ["overview_colab_invite.json", ["#/", "#/colab", "#/colab/edit/colab%3Aboss", "#/me"]],
      ["overview_grab.json", ["#/hosts/scm", "#/hosts/scm/grab", "#/hosts/scm/grab/srv%3Asrv-g"]],
      ["overview_recover.json", ["#/hosts/scm", "#/hosts/scm/recover/srv-e", "#/hosts/scm/grab/task%3Ag_up10"]],
      ["overview_profiles.json", ["#/", "#/hosts", "#/hosts/custom"]],
    ]) {
      const C = ovCtx(J(file), RR, routes[0]);
      for (const r of routes) checkCopy(`快照 ${file} ${r}`, page(C, r));
    }
    checkCopy("工作台多卡 #/", page(ovCtx(OVMG, RR, "#/"), "#/"));

    // 4. 项目页快照（常规、多卡、临时实例、稀疏异常）与登录页
    for (const [name, snap] of [
      ["常规项目页", PJ],
      ["多卡项目页", PJMG],
      ["稀疏项目页", PJS],
      ["临时实例项目页", J("project_ephemeral.json")],
    ]) {
      const CP = pjCtx(snap, EVN);
      checkCopy(name, app(CP));
      const popKeys = run(CP, "Object.keys(KPI_MAP || {})");
      for (const k of popKeys) {
        const pop = run(CP, `KPI_MAP[${JSON.stringify(k)}]?.title + "\\n" + (KPI_MAP[${JSON.stringify(k)}]?.help || "") + "\\n" + (KPI_MAP[${JSON.stringify(k)}]?.body || "")`);
        checkCopy(`${name} KPI(${k})`, pop);
      }
    }
    checkCopy("登录页", lgHtml);

    // 5. 帮助章节与微提示全量词典（含离线静态页面提示）
    const helpDump = run(OA, `JSON.stringify({
      secs: HELP_SECTIONS.map(s => [s.title, s.short, s.intro, ...(s.blocks || []).flatMap(b => [b.h, ...(b.items || [])])]),
      tips: Object.values(HELP_TIPS).map(x => [x.title, x.def, ...(x.pts || [])]),
      deeps: Object.values(HELP_DEEP_SPECS).map(x => x.label),
    })`);
    checkCopy("帮助词典 HELP_SECTIONS/HELP_TIPS", helpDump);
  });
}

function registerSvgAndFilterMenu(ctx) {
  const {J, clone, ok, t, ta, has, findStretchedSvgIssues, checkNoStretchSvg, ovSrc, pgSrc, ovHtml, pgHtml, OV, OVE, OVS, OVU, OVUM, OVUP, OVMG, OVMGU, PJ, PJE, PJS, PJMG, RR, RRE, EVN, EVE, ROUTES, ADMIN_ME, USER_ME, mkCtx, ovCtx, pjCtx, accCtx, app, el, fire, vm, page, once, run} = ctx;
  t("common", "全局 SVG 防拉伸门禁（#1162）：反例自测 + 全路由全快照动态渲染零违例 + 存储走势末端圆点 HTML 定位", () => {
    // 1. 反例自测：必须精准拦截 <text>/<tspan>/<circle>/<ellipse> 与漏写 non-scaling-stroke 的描边元素
    const badCases = [
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><text x="10" y="10">x</text></svg>', "<text>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><tspan>x</tspan></svg>', "<tspan>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><circle cx="5" cy="5" r="2"/></svg>', "<circle>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><ellipse cx="5" cy="5" rx="2" ry="1"/></svg>', "<ellipse>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><path d="M0,0L10,10" stroke="var(--accent)"/></svg>', "<path>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><polyline points="0,0 10,10" stroke="#000"/></svg>', "<polyline>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><line x1="0" y1="0" x2="10" y2="10" stroke="red"/></svg>', "<line>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><rect width="10" height="10" stroke="#333"/></svg>', "<rect>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><polygon points="0,0 10,10 0,10" stroke="red"/></svg>', "<polygon>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><path d="M0,0L10,10" style="fill:none; stroke: #333; stroke-width: 2"/></svg>', "<path>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><g stroke="var(--accent)"><path d="M0,0L10,10"/></g></svg>', "<path>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none"><g style="stroke:none;stroke:red"><rect width="10" height="10"/></g></svg>', "<rect>"],
      ['<svg viewBox="0 0 100 50" preserveAspectRatio="none" stroke="#111"><rect width="10" height="10"/></svg>', "<rect>"],
    ];
    for (const [sample, expect] of badCases) {
      const errs = findStretchedSvgIssues(sample);
      ok(errs.length > 0 && errs.some(e => e.includes(expect)), `反例应拦截 ${expect}，实际：${JSON.stringify(errs)}`);
    }
    const okSample = '<svg viewBox="0 0 100 50" preserveAspectRatio="none"><polygon fill="red" points="0,0 10,10 0,10"/><path d="M0,0L10,10" fill="none" stroke="red" vector-effect="non-scaling-stroke"/><path d="M0,0L10,10" stroke="none"/><path d="M0,0L10,10" style="stroke-width:2" fill="red"/><g style="stroke:red;stroke:none"><rect width="10" height="10"/></g><g stroke="#111"><rect stroke="none"/><path d="M0,0L10,10" style="vector-effect: non-scaling-stroke"/></g></svg>';
    ok(findStretchedSvgIssues(okSample).length === 0, "合法 SVG 不应误报：" + JSON.stringify(findStretchedSvgIssues(okSample)));

    // 2. 存储走势折线图：末端圆点使用 HTML 百分比定位而非 SVG <circle>
    const trendCtx = ovCtx(OV, RR);
    const trendHtml = run(trendCtx, 'storageTrendSvg([[1000, 10], [2000, 25], [3000, 18]], {compact: false, label: "测试走势"})');
    checkNoStretchSvg(trendHtml, "storageTrendSvg");
    ok(!/<circle\b/i.test(trendHtml), "storageTrendSvg 不应包含 <circle>");
    has(trendHtml, 'class="storage-trend-plot"', "应使用相对定位容器包裹折线与圆点");
    has(trendHtml, 'class="storage-trend-dot"', "末端圆点应使用 HTML 元素定位");
    has(trendHtml, 'vector-effect="non-scaling-stroke"', "折线描边必须带 non-scaling-stroke");
    // 2b. #1153 算力池按需历史曲线与成员/本人占用分布 SVG 同样通过防拉伸门禁
    const phHtml = run(trendCtx, `(() => {
      const p = {id: "p1", label: "共享池", gpus: 4};
      const ser = {
        ts: [1000, 1600, 2200, 2800], bucket_s: 600, covered_buckets: 3,
        metrics: {gpu: [40, null, 75, 80], vram_pct: [30, null, 60, 70], cpu_used: [2, null, 5, 6], cpu_pct: [20, null, 50, 55], mem_pct: [25, null, 45, 50]},
        summary: {gpu: {avg_pct: 65, peak_pct: 80}},
        usage: {scope: "user", mine: {gpu: [1, 1, 2, 1], gpu_h: 2.5}, others: {gpu: [1, 0, 1, 2], gpu_h: 2.0}},
      };
      return poolHistLineSvg(p, ser, {tab: "gpu", range: "24h"}).svg
        + poolHistUsageSvg(p, ser, {tab: "usage", range: "24h", metric: "gpu"}, false).svg;
    })()`);
    ok((phHtml.match(/<svg class="ph-svg"/g) || []).length === 2, "应同时渲染 2 处算力池历史 SVG");
    checkNoStretchSvg(phHtml, "#1153 算力池历史曲线与占用分布");

    // 3. 扫描全部工作台快照与路由（含管理员、普通用户、多卡、稀疏、恶意快照）
    for (const [label, snap, rows, me] of [
      ["OV", OV, RR, ADMIN_ME],
      ["OVE", OVE, RRE, ADMIN_ME],
      ["OVS", OVS, [], ADMIN_ME],
      ["OVU", OVU, [], USER_ME],
      ["OVUM", OVUM, [], USER_ME],
      ["OVUP", OVUP, [], USER_ME],
      ["OVMG", OVMG, [], ADMIN_ME],
      ["OVMGU", OVMGU, [], USER_ME],
    ]) {
      const C = accCtx(snap, me);
      C.RR = rows;
      for (const rt of ROUTES) {
        checkNoStretchSvg(page(C, rt), `工作台 ${label} ${rt}`);
      }
    }
    // 4. 扫描全部项目快照（展开资源区与时间线）
    for (const [label, snap, ev] of [
      ["PJ", PJ, EVN], ["PJE", PJE, EVE], ["PJS", PJS, {events: {}, occ: {}, colors: {}}], ["PJMG", PJMG, EVN],
    ]) {
      const C = pjCtx(snap, ev);
      run(C, 'SS.set("resOpen", true); SS.set("jobsOpen", true); render(); drawTimeline();');
      checkNoStretchSvg(app(C), `项目页 ${label}`);
    }
    // 5. CSS 静态检查：绝无旧 .lgsel / .lgfilt-panel / .gfilt-sel 残留
    ok(!/\.lgsel\b|\.lgfilt-panel\b|\.lgfilt-btn\b/.test(ovHtml), "overview.html 不应残留废弃 .lgsel/.lgfilt CSS");
    ok(!/\.gfilt-sel\b/.test(pgHtml), "page.html 不应残留废弃 .gfilt-sel CSS");
  });

  t("common", "轻量单选筛选菜单 filterMenu 唯一定义、>8 自动搜索、就地过滤与键盘导航（#1162）", () => {
    once("filterMenu");
    once("filterMenuSearch");
    once("filterMenuKey");
    const C = ovCtx(OV, RR);
    const shortHtml = run(C, 'filterMenu({key: "k1", prefix: "状态", value: "", options: [{value: "", label: "全部"}, {value: "a", label: "甲"}], open: true})');
    ok(!shortHtml.includes("data-fmq="), "≤8 项默认不显示搜索框");
    ok(!shortHtml.includes("<select"), "filterMenu 不得包含原生 <select>");
    has(shortHtml, 'role="listbox"', "展开态应有 listbox 语义");
    has(shortHtml, 'aria-expanded="true"', "展开态触发按钮 aria-expanded 为 true");
    const longOpts = Array.from({length: 10}, (_, i) => ({value: `v${i}`, label: `服务器-${i}`, search: `srv-${i} 服务器-${i}`}));
    const longHtml = run(C, `filterMenu({key: "k2", prefix: "服务器", value: "v3", options: ${JSON.stringify(longOpts)}, open: true})`);
    has(longHtml, 'data-fmq="k2"', ">8 项应自动带搜索框");
    has(longHtml, 'class="btn fm-btn on"', "选中具体项应高亮 .on");
    has(longHtml, 'aria-selected="true" data-fmopt="k2" data-fmval="v3"', "当前项应标 aria-selected=true");
    // 就地搜索过滤与键盘导航（Esc 关闭、ArrowDown 移焦、Enter 选首项）
    const vis = run(C, `(() => {
      const opts = [
        {dataset: {fmsearch: "srv-1 节点一"}, hidden: false, disabled: false, focused: false, clicked: false, focus() { this.focused = true; }, click() { this.clicked = true; }},
        {dataset: {fmsearch: "srv-2 节点二"}, hidden: false, disabled: false, focused: false, clicked: false, focus() { this.focused = true; }, click() { this.clicked = true; }},
      ];
      const emp = {hidden: true};
      const panel = {
        querySelectorAll: s => s === "[data-fmopt]" ? opts : [],
        querySelector: s => s === ".fm-empty" ? emp : s === ".fm-q" ? inp : null,
      };
      const inp = {value: "节点二", closest: s => s === "[data-fmpop]" ? panel : null};
      const n1 = filterMenuSearch(inp);
      const hid = [opts[0].hidden, opts[1].hidden, emp.hidden];
      let closed = 0;
      filterMenuKey({key: "ArrowDown", target: inp, preventDefault() {}}, () => closed++);
      const f1 = opts[1].focused;
      filterMenuKey({key: "Enter", target: inp, isComposing: false, preventDefault() {}}, () => closed++);
      const c1 = opts[1].clicked;
      filterMenuKey({key: "Escape", target: inp, preventDefault() {}, stopPropagation() {}}, () => closed++);
      inp.value = "不存在";
      const n0 = filterMenuSearch(inp);
      return {n1, hid, f1, c1, closed, n0, empHidden: emp.hidden};
    })()`);
    ok(vis.n1 === 1 && vis.hid[0] === true && vis.hid[1] === false && vis.hid[2] === true, "搜索过滤异常：" + JSON.stringify(vis));
    ok(vis.f1 && vis.c1 && vis.closed === 1 && vis.n0 === 0 && vis.empHidden === false, "键盘导航或空态异常：" + JSON.stringify(vis));

    // 嵌入高 iframe 窄屏/宽屏定位回归（#1162 Codex P2）：必须复用 viewBand() 落在父可视交集内，且随父滚动重算并在关闭后解绑
    const P = pjCtx(PJ, EVN);
    const placed = run(P, `(() => {
      const origH = window.innerHeight, origParent = window.parent, origFrame = window.frameElement, origGCS = globalThis.getComputedStyle;
      let frameTop = -900, pAdded = 0, pRemoved = 0, scrollCb = null;
      const fakeParent = {
        innerHeight: 667,
        addEventListener(ev, fn) { pAdded++; if (ev === "scroll") scrollCb = fn; },
        removeEventListener(ev, fn) { pRemoved++; if (ev === "scroll" && scrollCb === fn) scrollCb = null; },
      };
      window.innerHeight = 2400;
      window.parent = fakeParent;
      globalThis.parent = fakeParent;
      window.frameElement = {getBoundingClientRect: () => ({top: frameTop})};
      let mode = "fixed";
      globalThis.getComputedStyle = () => ({position: mode});
      const fixedPanel = {
        style: {}, offsetHeight: 300,
        getBoundingClientRect: () => ({left: 10, right: 365, top: 0, bottom: 300, height: 300}),
      };
      filterMenuPlace(fixedPanel);
      const fixTop1 = parseInt(fixedPanel.style.top, 10);
      const fixBot1 = fixedPanel.style.bottom;
      const fixMax1 = parseInt(fixedPanel.style.maxHeight, 10);

      // 外层工作台继续向下滚 300px：菜单应同步跟进到新可视交集 [1200, 1867]
      frameTop = -1200;
      filterMenuPlace(fixedPanel);
      const fixTop2 = parseInt(fixedPanel.style.top, 10);

      // 宽屏 absolute：锚点位于父可视区底部附近，应向上翻折并限高
      mode = "absolute";
      const absPanel = {
        style: {}, offsetHeight: 280,
        parentElement: {getBoundingClientRect: () => ({top: 1800, bottom: 1830})},
        getBoundingClientRect: () => ({left: 20, right: 260, top: 1836, bottom: 2116, height: 280}),
      };
      filterMenuPlace(absPanel);
      const absTop = absPanel.style.top, absBot = absPanel.style.bottom, absMax = parseInt(absPanel.style.maxHeight, 10);

      // bindFilterMenuViewport 挂载与解绑 + 滚动回调实时更新 top
      const scrollPanel = {style: {}, offsetHeight: 240, getBoundingClientRect: () => ({left: 10, right: 365, top: 0, bottom: 240, height: 240})};
      const origGet = document.getElementById;
      document.getElementById = id => id === "fm-gfilt-panel" ? scrollPanel : origGet.call(document, id);
      mode = "fixed";
      FMENU = "gfilt";
      bindFilterMenuViewport(true);
      if (scrollCb) scrollCb();
      const scrollTop = parseInt(scrollPanel.style.top, 10);
      closeFilterMenu(false);
      document.getElementById = origGet;
      window.innerHeight = origH; window.parent = origParent; globalThis.parent = origParent; window.frameElement = origFrame; globalThis.getComputedStyle = origGCS;
      return {fixTop1, fixBot1, fixMax1, fixTop2, absTop, absBot, absMax, pAdded, pRemoved, scrollTop};
    })()`);
    ok(placed.fixBot1 === "auto" && placed.fixTop1 >= 910 && placed.fixTop1 <= 1557, "高 iframe 窄屏浮层 top 应落在父可视交集 [910, 1557]：" + JSON.stringify(placed));
    ok(placed.fixMax1 >= 160 && placed.fixMax1 <= 647, "高 iframe 窄屏浮层 maxHeight 应受父可视高约束：" + JSON.stringify(placed));
    ok(placed.fixTop2 === placed.fixTop1 + 300, "父窗口滚动 300px 后浮层应同步跟进：" + JSON.stringify(placed));
    ok(placed.absTop === "auto" && placed.absBot === "calc(100% + 6px)" && placed.absMax >= 140 && placed.absMax <= 600, "宽屏 iframe 靠近可视底边应向上翻折并限高：" + JSON.stringify(placed));
    ok(placed.pAdded === 2 && placed.pRemoved === 2 && placed.scrollTop === 1617, "嵌入项目页筛选浮层应监听父窗口滚动/缩放并更新 top，关闭后解绑：" + JSON.stringify(placed));

    // 软键盘 visualViewport 缩小场景（#1162 R2 熔断回归）：独立项目页 + 工作台 #/log 双端均不得掉进软键盘遮挡区，且 resize 自动重定位、关闭后解绑
    const kbPj = run(P, `(() => {
      const origH = window.innerHeight, origVV = window.visualViewport, origGCS = globalThis.getComputedStyle, origGet = document.getElementById;
      let vvAdded = 0, vvRemoved = 0, resizeCb = null;
      const vv = {
        offsetTop: 0, height: 400,
        addEventListener(ev, fn) { vvAdded++; if (ev === "resize") resizeCb = fn; },
        removeEventListener(ev, fn) { vvRemoved++; if (ev === "resize" && resizeCb === fn) resizeCb = null; },
      };
      const panel = {style: {}, offsetHeight: 300, getBoundingClientRect: () => ({left: 10, right: 365, top: 0, bottom: 300, height: 300})};
      window.innerHeight = 800;
      window.visualViewport = vv;
      globalThis.getComputedStyle = () => ({position: "fixed"});
      document.getElementById = id => id === "fm-gfilt-panel" ? panel : origGet.call(document, id);
      FMENU = "gfilt";
      bindFilterMenuViewport(true);
      placeOpenFilterMenu();
      const top1 = parseInt(panel.style.top, 10), max1 = parseInt(panel.style.maxHeight, 10), bot1 = panel.style.bottom;
      vv.height = 320;
      if (resizeCb) resizeCb();
      const top2 = parseInt(panel.style.top, 10), max2 = parseInt(panel.style.maxHeight, 10);
      vv.height = 800;
      if (resizeCb) resizeCb();
      const top3 = parseInt(panel.style.top, 10);
      closeFilterMenu(false);
      document.getElementById = origGet;
      window.innerHeight = origH; window.visualViewport = origVV; globalThis.getComputedStyle = origGCS;
      return {top1, max1, bot1, top2, max2, top3, vvAdded, vvRemoved, cbLeft: !!resizeCb};
    })()`);
    ok(kbPj.bot1 === "auto" && kbPj.top1 <= 90 && kbPj.top1 + Math.min(300, kbPj.max1) <= 390, "独立项目页软键盘下浮层应落于 top<=90 且底边<=390：" + JSON.stringify(kbPj));
    ok(kbPj.top2 === 10 && kbPj.max2 <= 300 && kbPj.top3 === 490, "独立项目页 visualViewport resize 后应自动重定位：" + JSON.stringify(kbPj));
    ok(kbPj.vvAdded === 2 && kbPj.vvRemoved === 2 && !kbPj.cbLeft, "独立项目页关闭菜单后应解绑 visualViewport 监听：" + JSON.stringify(kbPj));

    const W = ovCtx(OV, RR);
    const kbOv = run(W, `(() => {
      const origH = window.innerHeight, origVV = window.visualViewport, origGCS = globalThis.getComputedStyle, origQSA = document.querySelectorAll;
      let vvAdded = 0, vvRemoved = 0, resizeCb = null;
      const vv = {
        offsetTop: 0, height: 400,
        addEventListener(ev, fn) { vvAdded++; if (ev === "resize") resizeCb = fn; },
        removeEventListener(ev, fn) { vvRemoved++; if (ev === "resize" && resizeCb === fn) resizeCb = null; },
      };
      const panel = {
        style: {}, offsetHeight: 300,
        classList: {contains: c => c === "fm-pop"},
        getBoundingClientRect: () => ({left: 10, right: 365, top: 0, bottom: 300, height: 300}),
      };
      window.innerHeight = 800;
      window.visualViewport = vv;
      globalThis.getComputedStyle = () => ({position: "fixed"});
      document.querySelectorAll = s => s === ".pop" ? [panel] : origQSA.call(document, s);
      popToggle("menu:fm:lg:host", "", {trigger: "fm-lg_host"});
      fitPops();
      const top1 = parseInt(panel.style.top, 10), max1 = parseInt(panel.style.maxHeight, 10), bot1 = panel.style.bottom;
      vv.height = 340;
      if (resizeCb) resizeCb();
      const top2 = parseInt(panel.style.top, 10), max2 = parseInt(panel.style.maxHeight, 10);
      popClose();
      document.querySelectorAll = origQSA;
      window.innerHeight = origH; window.visualViewport = origVV; globalThis.getComputedStyle = origGCS;
      return {top1, max1, bot1, top2, max2, vvAdded, vvRemoved, cbLeft: !!resizeCb};
    })()`);
    ok(kbOv.bot1 === "auto" && kbOv.top1 <= 90 && kbOv.top1 + Math.min(300, kbOv.max1) <= 390, "工作台 #/log 软键盘下浮层应落于 top<=90 且底边<=390：" + JSON.stringify(kbOv));
    ok(kbOv.top2 === 30 && kbOv.top2 + Math.min(300, kbOv.max2) <= 330, "工作台 visualViewport resize 后应自动重定位：" + JSON.stringify(kbOv));
    ok(kbOv.vvAdded === 2 && kbOv.vvRemoved === 2 && !kbOv.cbLeft, "工作台关闭菜单后应解绑 visualViewport 监听：" + JSON.stringify(kbOv));

    // P2-1/2/3/6 红队回归：父 #tabbar/#top 避让、搜索清空重定位、极短视口硬上限、bfcache pagehide 完整关闭
    const edgePj = run(P, `(() => {
      const origH = window.innerHeight, origParent = window.parent, origFrame = window.frameElement, origVV = window.visualViewport, origGCS = globalThis.getComputedStyle;
      let pvvH = 667;
      const fakeParent = {
        innerHeight: 667,
        visualViewport: {offsetTop: 0, height: 667, addEventListener() {}, removeEventListener() {}},
        getComputedStyle: () => ({display: "flex", visibility: "visible", position: "fixed"}),
        document: {
          getElementById: id => id === "top" ? {getBoundingClientRect: () => ({top: 0, bottom: 50, width: 375, height: 50})}
            : id === "tabbar" ? {getBoundingClientRect: () => ({top: 610, bottom: 667, width: 375, height: 57})} : null,
        },
        addEventListener() {}, removeEventListener() {},
      };
      window.innerHeight = 2400; window.parent = fakeParent; globalThis.parent = fakeParent;
      window.frameElement = {getBoundingClientRect: () => ({top: -900})};
      window.visualViewport = null;
      // P2-1: 父 #top(bottom=50) 与 #tabbar(top=610) 映射到 iframe 坐标应为 [950, 1510]
      const b1 = visualViewBand();
      // 父软键盘缩至 380 盖过 #tabbar：底边应取更小值 1280
      fakeParent.visualViewport.height = pvvH = 380;
      const b2 = visualViewBand();

      // P2-2: filterMenuSearch 缩短再清空变长后自动重定位，底边不超 390
      window.parent = window; globalThis.parent = window; window.frameElement = null;
      window.innerHeight = 800;
      window.visualViewport = {offsetTop: 0, height: 400, addEventListener() {}, removeEventListener() {}};
      globalThis.getComputedStyle = () => ({position: "fixed"});
      const opts = [
        {dataset: {fmsearch: "a"}, hidden: false},
        {dataset: {fmsearch: "b"}, hidden: false},
      ];
      const emp = {hidden: true};
      const dynPanel = {
        style: {},
        get offsetHeight() { return opts.filter(x => !x.hidden).length * 150; },
        getBoundingClientRect() { return {left: 10, right: 365, top: 0, bottom: this.offsetHeight, height: this.offsetHeight}; },
        querySelectorAll: s => s === "[data-fmopt]" ? opts : [],
        querySelector: s => s === ".fm-empty" ? emp : null,
      };
      const inp = {value: "a", closest: s => s === "[data-fmpop]" ? dynPanel : null};
      filterMenuSearch(inp);
      const topShort = parseInt(dynPanel.style.top, 10);
      inp.value = "";
      filterMenuSearch(inp);
      const topFull = parseInt(dynPanel.style.top, 10);

      // P2-3: 极短视口硬上限（bandH=60 -> avail=40；absolute below=45 < 120 绝不撑破；上下均不足回退可视区）
      const tinyFixed = {style: {}, offsetHeight: 300, getBoundingClientRect: () => ({left: 10, right: 200, top: 0, bottom: 300, height: 300})};
      filterMenuPlace(tinyFixed, [0, 60]);
      const tinyMax = parseInt(tinyFixed.style.maxHeight, 10);
      globalThis.getComputedStyle = () => ({position: "absolute"});
      const shortAbs = {
        style: {}, offsetHeight: 200,
        parentElement: {getBoundingClientRect: () => ({top: 20, bottom: 40})},
        getBoundingClientRect: () => ({left: 10, right: 200, top: 46, bottom: 246, height: 200}),
      };
      filterMenuPlace(shortAbs, [0, 99]);
      const shortAbsMax = parseInt(shortAbs.style.maxHeight, 10);
      const tightAbs = {
        style: {}, offsetHeight: 200,
        parentElement: {getBoundingClientRect: () => ({top: 10, bottom: 90})},
        getBoundingClientRect: () => ({left: 10, right: 200, top: 96, bottom: 296, height: 200}),
      };
      filterMenuPlace(tightAbs, [0, 100]);
      const tightTop = parseInt(tightAbs.style.top, 10), tightMax = parseInt(tightAbs.style.maxHeight, 10);

      // P2-6: pagehide({persisted: true}) 必须完整关闭菜单并解绑监听
      let phAdd = 0, phRm = 0;
      window.visualViewport = {
        offsetTop: 0, height: 800,
        addEventListener() { phAdd++; },
        removeEventListener() { phRm++; },
      };
      FMENU = "gfilt";
      bindFilterMenuViewport(true);
      for (const fn of winOn.pagehide || []) fn({persisted: true});
      const afterPh = {fmenu: FMENU, vp: FMENU_VP, phAdd, phRm};

      window.innerHeight = origH; window.parent = origParent; globalThis.parent = origParent; window.frameElement = origFrame; window.visualViewport = origVV; globalThis.getComputedStyle = origGCS;
      return {b1, b2, topShort, topFull, tinyMax, shortAbsMax, tightTop, tightMax, afterPh};
    })()`);
    ok(edgePj.b1[0] === 950 && edgePj.b1[1] === 1510, "P2-1 应避开父 #top 与 #tabbar：" + JSON.stringify(edgePj.b1));
    ok(edgePj.b2[0] === 950 && edgePj.b2[1] === 1280, "P2-1 软键盘盖过底栏应取更小底边：" + JSON.stringify(edgePj.b2));
    ok(edgePj.topShort === 240 && edgePj.topFull === 90, "P2-2 搜索清空变长后应自动重定位不超软键盘：" + JSON.stringify(edgePj));
    ok(edgePj.tinyMax <= 40 && edgePj.shortAbsMax <= 45, "P2-3 短视口 maxHeight 绝不得反向突破实际可用高：" + JSON.stringify(edgePj));
    ok(edgePj.tightTop === -2 && edgePj.tightMax === 84, "P2-3 上下均不足时应回退到可视区内并按实际高限高：" + JSON.stringify(edgePj));
    ok(edgePj.afterPh.fmenu === null && edgePj.afterPh.vp === null && edgePj.afterPh.phAdd === 2 && edgePj.afterPh.phRm === 2, "P2-6 pagehide 应完整关闭菜单并解绑监听：" + JSON.stringify(edgePj.afterPh));

    // P2-4 红队回归：记录页点击当前已选项（location.hash 不变）必须关闭浮层 DOM 并回焦触发按钮
    const WSame = accCtx(OV, ADMIN_ME, "#/log?host=srv-a");
    run(WSame, 'LOG = {key: "host=srv-a", rows: [], cats: {}, views: {key: 0, all: 0}, gen: D.generated}; render(true);');
    run(WSame, 'popToggle("menu:fm:lg:host", "", {trigger: "fm-lg_host"}); render("keep");');
    has(WSame.document.getElementById("view").innerHTML, 'id="fm-lg_host-panel"', "P2-4 前置：浮层应已展开");
    run(WSame, 'SAME_FOC = null; const _og = document.getElementById; document.getElementById = id => id === "fm-lg_host" ? {focus() { SAME_FOC = id; }} : _og.call(document, id);');
    const sameOpt = {dataset: {fmopt: "lg:host", fmval: "srv-a"}, disabled: false, closest(s) { return s === "[data-fmopt]" || s === ".popw" ? this : null; }};
    ctx.fire(WSame, "click", sameOpt);
    ok(run(WSame, 'POP === null && SAME_FOC === "fm-lg_host"'), "P2-4 点击当前已选项应清 POP 并回焦触发按钮");
    ok(!WSame.document.getElementById("view").innerHTML.includes('id="fm-lg_host-panel"'), "P2-4 点击当前已选项后浮层 DOM 不得残留");

    // P2-5 红队回归：项目页主机数从 ≥6 降至 ≤5 时，drawTimeline 清空残留 FMENU、解绑监听且不再阻断 redraw()
    const S6 = JSON.parse(JSON.stringify(PJ));
    S6.hosts = Array.from({length: 6}, (_, i) => ({...PJ.hosts[0], id: `n-${i}`, label: `n-${i}`}));
    S6.lanes = S6.hosts.map((h, i) => ({...PJ.lanes[0], id: `l-${i}`, host: h.id, unfinished: 1}));
    S6.jobs = S6.lanes.map((l, i) => ({...PJ.jobs[0], id: `j-${i}`, lane: l.id, status: "running"}));
    const PDrop = pjCtx(S6, {events: {}, occ: {}, colors: {}});
    const dropRes = run(PDrop, `(() => {
      let added = 0, removed = 0;
      const origVV = window.visualViewport;
      window.visualViewport = {offsetTop: 0, height: 800, addEventListener() { added++; }, removeEventListener() { removed++; }};
      drawTimeline();
      FMENU = "tlhost";
      bindFilterMenuViewport(true);
      PENDING = true;
      D.hosts = D.hosts.slice(0, 4); D.lanes = D.lanes.slice(0, 4); D.jobs = D.jobs.slice(0, 4);
      drawTimeline();
      const afterDrop = {fmenu: FMENU, vp: FMENU_VP, added, removed};
      // 真实轮询路径（P2-5 补齐）：旧浮层 DOM 仍挂在页面上，但新快照 D.groups 从 6 降至 4（或可见主机数从 6 降至 4）时，redraw() 应自动清 FMENU、解绑监听并放行重绘
      FMENU = "gfilt";
      added = 0; removed = 0;
      bindFilterMenuViewport(true);
      D.groups = D.groups.slice(0, 4);
      let pollRedrawn1 = 0;
      const origRer = rerender;
      rerender = () => { pollRedrawn1++; };
      redraw();
      const afterPollGrp = {fmenu: FMENU, vp: FMENU_VP, pollRedrawn1, added, removed};

      FMENU = "tlhost";
      added = 0; removed = 0;
      bindFilterMenuViewport(true);
      let pollRedrawn2 = 0;
      rerender = () => { pollRedrawn2++; };
      redraw();
      const afterPollHost = {fmenu: FMENU, vp: FMENU_VP, pollRedrawn2, added, removed};

      // redraw 自检：若 FMENU 对应浮层 DOM 已不存在，不得阻断 redraw()
      FMENU = "gfilt";
      D.groups = Array.from({length: 6}, (_, i) => ({id: "g" + i + "_", label: "组" + i, color: "#2f6fdd"}));
      let redrawn = 0;
      const origGet = document.getElementById;
      document.getElementById = id => id === "fm-gfilt-panel" ? null : origGet.call(document, id);
      rerender = () => { redrawn++; };
      redraw();
      rerender = origRer;
      document.getElementById = origGet;
      window.visualViewport = origVV;
      return {afterDrop, afterPollGrp, afterPollHost, fmenu2: FMENU, redrawn};
    })()`);
    ok(dropRes.afterDrop.fmenu === null && dropRes.afterDrop.vp === null && dropRes.afterDrop.added === 2 && dropRes.afterDrop.removed === 2, "P2-5 主机数降至 ≤5 应清空 FMENU 并解绑监听：" + JSON.stringify(dropRes));
    ok(dropRes.afterPollGrp.fmenu === null && dropRes.afterPollGrp.vp === null && dropRes.afterPollGrp.pollRedrawn1 === 1 && dropRes.afterPollGrp.removed === 2, "P2-5 轮询使 groups 降至 4（旧浮层 DOM 仍在）应自动清 FMENU 并重绘：" + JSON.stringify(dropRes.afterPollGrp));
    ok(dropRes.afterPollHost.fmenu === null && dropRes.afterPollHost.vp === null && dropRes.afterPollHost.pollRedrawn2 === 1 && dropRes.afterPollHost.removed === 2, "P2-5 轮询使可见主机降至 4（旧浮层 DOM 仍在）应自动清 FMENU 并重绘：" + JSON.stringify(dropRes.afterPollHost));
    ok(dropRes.fmenu2 === null && dropRes.redrawn === 1, "P2-5 浮层 DOM 缺失时 redraw() 不应被残留 FMENU 阻断：" + JSON.stringify(dropRes));

    // R3 Codex P2 回归：8 主机项目打开 tlhost 并输入搜索词后，loadEvents 异步回调暂缓重绘不打断输入，即便显式 drawTimeline() 也经 filterMenuQuery 保留搜索词与过滤结果，关闭菜单后消化 PENDING
    const S8 = JSON.parse(JSON.stringify(PJ));
    S8.hosts = Array.from({length: 8}, (_, i) => ({...PJ.hosts[0], id: `gpu-${i}`, label: `gpu-${i}`}));
    S8.lanes = S8.hosts.map((h, i) => ({...PJ.lanes[0], id: `l-${i}`, host: h.id, unfinished: 1}));
    S8.jobs = S8.lanes.map((l, i) => ({...PJ.jobs[0], id: `j-${i}`, lane: l.id, status: "running"}));
    const P8 = pjCtx(S8, {events: {}, occ: {}, colors: {}});
    const keepRes = run(P8, `(() => {
      FMENU = "tlhost";
      PENDING = false;
      const origGet = document.getElementById;
      const fakeInp = {value: "gpu-7"};
      const fakePanel = {querySelector: s => s === ".fm-q" ? fakeInp : null};
      document.getElementById = id => id === "fm-tlhost-panel" ? fakePanel : origGet.call(document, id);
      // 1. 直接 drawTimeline()：filterMenu() 自动经 filterMenuQuery("tlhost") 保留输入值与隐藏不匹配选项
      drawTimeline();
      const barHtml = origGet.call(document, "tlbar").innerHTML;
      // 2. 模拟 loadEvents 异步到达：onEventsLoaded(true) 暂缓重绘置 PENDING = true，不触发 drawTimeline
      let tlCalls = 0, rerCalls = 0;
      const origDT = drawTimeline, origRer = rerender;
      drawTimeline = () => { tlCalls++; origDT(); };
      rerender = () => { rerCalls++; };
      onEventsLoaded(true);
      const afterEv = {pending: PENDING, tlCalls};
      // 3. 关闭菜单后自动消化 PENDING 触发 rerender
      closeFilterMenu(false);
      const afterClose = {fmenu: FMENU, pending: PENDING, rerCalls};
      drawTimeline = origDT; rerender = origRer; document.getElementById = origGet;
      return {barHtml, afterEv, afterClose};
    })()`);
    has(keepRes.barHtml, 'data-fmq="tlhost" value="gpu-7"', "局部 drawTimeline() 应通过 filterMenuQuery 保留搜索框输入值");
    ok(/data-fmopt="tlhost" data-fmval="h:gpu-0"[^>]*hidden/.test(keepRes.barHtml), "不匹配选项应保持 hidden");
    ok(!/data-fmopt="tlhost" data-fmval="h:gpu-7"[^>]*hidden/.test(keepRes.barHtml), "匹配选项 gpu-7 应保持可见");
    ok(keepRes.afterEv.pending === true && keepRes.afterEv.tlCalls === 0, "展开 tlhost 时 loadEvents 回调应置 PENDING 暂缓重绘：" + JSON.stringify(keepRes.afterEv));
    ok(keepRes.afterClose.fmenu === null && keepRes.afterClose.pending === false && keepRes.afterClose.rerCalls === 1, "关闭菜单后应消化 PENDING 补绘：" + JSON.stringify(keepRes.afterClose));
  });
  t("common", "#1254 全站唯一可拖动时间轴组件（single 单端点 + points 多节点 + 共用抢卡间隔工具）", () => {
    const C = ovCtx(OV, RR);
    const r = run(C, `(() => {
      const stops = GRAB_INTERVAL_STOPS;
      const pcts = stops.map(v => axisScaleToPct(v, stops));
      const back = pcts.map(p => Math.round(axisPctToScale(p, stops)));
      const mid45 = axisScaleToPct(45, stops);
      const back45 = Math.round(axisPctToScale(mid45, stops));
      const hSingle = renderGrabIntervalAxis({
        kind: "demo-s", id: "demo-s", val: 30, headerLeft: "固定巡检间隔",
      });
      const hPts = renderAxisSlider({
        kind: "demo-p", id: "demo-p", mode: "points", stops: [1000, 2000], nowVal: 1400, allowAdd: true,
        points: [
          {key: "0", val: 1100, label: "已过节点", sub: "11-01", gone: true, valText: "2026-11-01"},
          {key: "1", val: 1200, label: "相邻节点", sub: "11-03", gone: true, valText: "2026-11-03"},
          {key: "2", val: 1920, label: "11-10", autoLabel: true, sub: "11-10", gone: false, valText: "2026-11-10"},
        ],
      });
      return {
        pcts, back, mid45, back45, hSingle, hPts,
        fmt: [axisFmtSec(15), axisFmtSec(30), axisFmtSec(60), axisFmtSec(90), axisFmtSec(300)],
        norm: [
          grabIntervalNormSec({interval_s: 45}, 30),
          grabIntervalNormSec({min_s: 20}, 30),
          grabIntervalNormSec({min_min: 2}, 30),
          grabIntervalNormSec({min_s: 5}, 30),
          grabIntervalNormSec({}, 60),
        ],
        parse: [grabIntervalParseSec("15"), grabIntervalParseSec("3600"), Number.isNaN(grabIntervalParseSec("14")), Number.isNaN(grabIntervalParseSec("15.5"))],
      };
    })()`);
    ok(r.back.join(",") === "15,30,60,300,900,3600", "非线性刻度映射与反映射必须严格互逆：" + r.back.join(","));
    ok(Math.abs(r.pcts[1] - 20) < 0.01 && Math.abs(r.pcts[2] - 40) < 0.01, "主刻度应等距排布：" + JSON.stringify(r.pcts));
    ok(r.back45 === 45 && Math.abs(r.mid45 - 30) < 0.01, "段内线性插值 45 秒应精确互逆：" + r.mid45 + "/" + r.back45);
    ok(r.fmt.join("|") === "15 秒|30 秒|1 分钟|1 分 30 秒|5 分钟", "时长格式化应与后端同口径：" + r.fmt.join("|"));
    ok(r.norm.join(",") === "45,20,120,15,60", "历史兼容归一化与下限钳位应准确：" + r.norm.join(","));
    ok(r.parse.join(",") === "15,3600,true,true", "整数秒解析 15/3600 通过、14/小数拒收：" + r.parse.join(","));
    ctx.clean(r.hSingle, "#1254 single 时间轴渲染");
    ctx.clean(r.hPts, "#1254 points 时间轴渲染");
    has(r.hSingle, 'class="ax-ctl ax-single grab-axis"');
    has(r.hSingle, 'data-ax-thumb="val"');
    ok(!r.hSingle.includes('data-ax-thumb="lo"') && !r.hSingle.includes('data-ax-thumb="hi"'), "双端点 range 分支应已彻底清理");
    has(r.hSingle, 'role="slider"'); has(r.hSingle, 'aria-valuetext="30 秒"');
    has(r.hSingle, 'data-ax-fill');
    has(r.hPts, 'class="ax-ctl ax-points"');
    has(r.hPts, 'data-ax-now'); has(r.hPts, "is-gone"); has(r.hPts, "can-add");
    has(r.hPts, "has-hi", "近距离多节点应开启 2 级错层防叠字");
    has(r.hPts, "ax-pt-hi", "近距离次节点应错高到上层");
    has(r.hPts, "is-edge-l", "靠左边缘节点应右对齐防溢出");
    has(r.hPts, "is-edge-r", "靠右边缘节点应左对齐防溢出");
    has(r.hPts, 'data-ax-auto-lbl="1"', "未命名节点应标 data-ax-auto-lbl");
    has(ovHtml, ".ax-now span { position: absolute; top: 35px;", "「现在」标签应放轨道下方底带，与上方节点名称自然分离");
    has(ovHtml, ".ax-pt.ax-pt-hi .ax-pt-lbl { bottom: 34px;", "2 级错层上浮标样式应就位");
    has(ovHtml, ".rhy .ax { grid-column: 2; display: flex; justify-content: space-between; }", "原有 cfRhythm .rhy .ax 横向样式应保持完整");
    has(ovHtml, ".ax-ctl { display: flex; flex-direction: column;", "新时间轴样式应绑定专属 .ax-ctl 根类");
    ok(!/(?:^|\n)\.ax\s*(?:\{|\.is-)/.test(ovHtml), "绝不可存在全局裸 .ax 选择器覆盖 .rhy .ax");
  });
  t("common", "#1251 无 person_colors 的离线旧快照：D.disk.colors 经防碰撞兜底消解，personColor/knownPersonColor/DKC/pfav/diskByPersonCard 绝不迁撞", () => {
    const legacy = JSON.parse(JSON.stringify(OV));
    delete legacy.person_colors;
    legacy.disk = {
      ...(legacy.disk || {}),
      colors: {Alice: "#378ADD", Bob: "#2563EB"},
      person: "Bob",
      owners: [
        {name: "Alice", person: true, public: false, b: 10e9},
        {name: "Bob", person: true, public: false, b: 8e9},
        {name: "stray_dir", person: false, public: false, b: 1e9},
      ],
      by_person: [{name: "Alice", b: 10e9}, {name: "Bob", b: 8e9}],
      df: {total: 100e9, used: 20e9, free: 80e9},
    };
    const C = ovCtx(legacy, RR, "#/disk");
    const r = run(C, `(() => {
      const pa = personColor("Alice"), pb = personColor("Bob");
      const ka = knownPersonColor("Alice"), kb = knownPersonColor("Bob"), ks = knownPersonColor("stray_dir");
      const da = DKC("Alice"), db = DKC("Bob"), ds = DKC("stray_dir");
      const fa = pfav("Alice"), fb = pfav("Bob");
      const card = diskByPersonCard(D.disk, {name: "Bob", public: false});
      return {pa, pb, ka, kb, ks, da, db, ds, fa, fb, card};
    })()`);
    ok(r.pa && r.pb && r.pa !== r.pb, `旧共享盘 #378ADD 与 #2563EB 迁移后必须消解碰撞：Alice=${r.pa} Bob=${r.pb}`);
    ok(r.ka === r.pa && r.kb === r.pb && r.ks === null, `knownPersonColor 应返回消解后同源色且未认领目录返回 null：${JSON.stringify(r)}`);
    ok(r.da === r.pa && r.db === r.pb && r.ds === "var(--muted)", `DKC 应复用消解后颜色且未认领目录退回 var(--muted)：${JSON.stringify(r)}`);
    has(r.fa, `--pc:${r.pa}`, "pfav(Alice) 应使用消解后的 Alice 主色");
    has(r.fb, `--pc:${r.pb}`, "pfav(Bob) 应使用消解后的 Bob 主色");
    has(r.card, `background:${r.pb}`, "diskByPersonCard 本人行应使用消解后的 Bob 主色而非撞色");
  });
  ta("common", "#1271 尾日志单次超时解除 loading 恢复刷新按钮，服务端 504/502 透出具体中文原因且不泄漏定时器", async () => {
    const C = mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js", me: ADMIN_ME});
    C.RR = RR;
    const timers = new Map();
    let tid = 0, cleared = 0, aborts = 0, mode = "hang";
    C.setTimeout = (fn, ms) => { const id = ++tid; timers.set(id, {fn, ms}); return id; };
    C.clearTimeout = id => { if (timers.delete(id)) cleared++; };
    C.fetch = (_u, opt) => {
      if (mode === "hang") {
        return new Promise((_res, rej) => {
          opt?.signal?.addEventListener?.("abort", () => { aborts++; rej(Object.assign(new Error("aborted"), {name: "AbortError"})); });
        });
      }
      if (mode === "504") {
        return Promise.resolve({ok: false, status: 504, json: async () => ({error: "读取任务尾日志超时，已超过 20 秒总预算"})});
      }
      return Promise.resolve({ok: false, status: 502, json: async () => ({error: "同盘在线主机均不可达"})});
    };
    const q = {project: "proj-a", host: "h1", jobs: "jobs.txt", job: "exp1"};
    run(C, `WLT = {key: logTailKey(${JSON.stringify(q)}), q: ${JSON.stringify(q)}, loading: false, data: null, err: null, autoScroll: true, fetchedAt: null, reqId: 0, _ac: null};`);
    const p1 = run(C, "logTailRefreshWork()");
    const t25 = [...timers.values()].find(x => x.ms === 25000);
    ok(!!t25 && run(C, "WLT.loading === true"), "尾日志请求应设 25000ms 超时并进入 loading");
    has(run(C, "logTailRenderBody(WLT)"), 'data-lt-act="refresh" disabled', "loading 期间刷新按钮应禁用");
    t25.fn();
    await p1;
    ok(aborts === 1 && timers.size === 0 && cleared >= 1, `客户端超时应触发 abort 并清理定时器：aborts=${aborts} rem=${timers.size}`);
    ok(run(C, "WLT.loading === false && WLT._ac === null"), "超时后应解除 loading 并释放 _ac");
    const hTimeout = run(C, "logTailRenderBody(WLT)");
    has(hTimeout, "读取实时日志超时，请稍后点「刷新」重试", "应展示清晰中文超时提示");
    ok(!hTimeout.includes('data-lt-act="refresh" disabled'), "超时后应恢复「刷新」按钮可点击");
    mode = "504";
    await run(C, "logTailRefreshWork()");
    const h504 = run(C, "logTailRenderBody(WLT)");
    has(h504, "读取任务尾日志超时，已超过 20 秒总预算", "服务端 504 应透出具体中文原因");
    ok(!h504.includes('data-lt-act="refresh" disabled') && timers.size === 0, "504 后应恢复刷新按钮且无残留定时器");
    mode = "502";
    await run(C, "logTailRefreshWork()");
    has(run(C, "logTailRenderBody(WLT)"), "同盘在线主机均不可达", "服务端 502 应透出具体中文原因");
  });
  ta("common", "#1271 尾日志重刷、切换任务、关闭抽屉与项目页 closeKpi 立即 abort 取消旧请求并丢弃迟到响应", async () => {
    const C = mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js", me: ADMIN_ME});
    C.RR = RR;
    const timers = new Map(), resolvers = [];
    let tid = 0, aborts = 0;
    C.setTimeout = (fn, ms) => { const id = ++tid; timers.set(id, {fn, ms}); return id; };
    C.clearTimeout = id => { timers.delete(id); };
    C.fetch = (_u, opt) => new Promise(resolve => {
      opt?.signal?.addEventListener?.("abort", () => { aborts++; });
      resolvers.push(resolve);
    });
    const q1 = {project: "proj-a", host: "h1", jobs: "jobs.txt", job: "job1"};
    const q2 = {project: "proj-a", host: "h1", jobs: "jobs.txt", job: "job2"};
    run(C, `WLT = {key: logTailKey(${JSON.stringify(q1)}), q: ${JSON.stringify(q1)}, loading: false, data: null, err: null, autoScroll: true, fetchedAt: null, reqId: 0, _ac: null};`);
    const p1 = run(C, "logTailRefreshWork()");
    const p2 = run(C, "logTailRefreshWork()");
    ok(aborts === 1, "重刷应立即 abort 取消上一条在途请求");
    resolvers[0]({ok: true, status: 200, json: async () => ({text: "old-stale"})});
    await p1;
    ok(run(C, "WLT.loading === true && WLT.err === null && WLT.data === null"), "主动取消的迟到响应须静默丢弃");
    run(C, `logTailDrawer(${JSON.stringify(new URLSearchParams(q2).toString())})`);
    ok(aborts === 2, "切换不同任务应立即 abort 取消旧任务在途请求");
    resolvers[1]({ok: true, status: 200, json: async () => ({text: "job1-late"})});
    await p2;
    ok(run(C, 'WLT.q.job === "job2" && WLT.err === null && WLT.data === null'), "切换任务后旧任务迟到响应不得污染新任务");
    run(C, "logTailLeave()");
    ok(run(C, "WLT === null") && timers.size === 0, "关闭工作台抽屉应取消在途请求且不泄漏定时器");
    const PJ_C = mkCtx(pgSrc, PJ, {filename: "page.js", me: ADMIN_ME});
    let pgAborts = 0, pgTimers = new Map(), pgTid = 0;
    PJ_C.setTimeout = (fn, ms) => { const id = ++pgTid; pgTimers.set(id, {fn, ms}); return id; };
    PJ_C.clearTimeout = id => { pgTimers.delete(id); };
    PJ_C.fetch = (_u, opt) => new Promise(() => { opt?.signal?.addEventListener?.("abort", () => { pgAborts++; }); });
    run(PJ_C, `openPageLogTail(${JSON.stringify(q1)})`);
    ok(run(PJ_C, 'KPI_OPEN === "__logtail__" && PG_LT?.loading === true'), "项目页打开尾日志应发起请求");
    run(PJ_C, "closeKpi()");
    ok(pgAborts === 1 && run(PJ_C, "PG_LT === null") && pgTimers.size === 0, "项目页 closeKpi 应立即 abort 取消请求并清理定时器");
  });

  t("common", "#1293 唯一主题控制器：平台默认、4 档切换、跨午夜/非跨午夜定时、FOUC 脚本、无 JS 降级、双页共享与 help.js 联动", () => {
    // 1. 双页 CSS 统一由 :root[data-theme="dark"] 驱动，并保留无 JS 降级，零裸 @media :root {
    for (const [name, html] of [["overview.html", ovHtml], ["page.html", pgHtml]]) {
      has(html, ':root[data-theme="dark"]', `${name} 缺少 :root[data-theme="dark"]`);
      has(html, ':root:not([data-theme="light"])', `${name} 缺少无 JS 降级选择器`);
      ok(!/@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{/.test(html), `${name} 存在裸 prefers-color-scheme :root 规则`);
    }

    // 2. 平台开箱默认（macOS/iOS/Android -> system；Windows/Linux -> schedule）与 20:00/10:00 判定
    const C = mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js", me: ADMIN_ME});
    ok(run(C, 'themeDefaultMode("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)", "MacIntel") === "system"'), "macOS 应默认 system");
    ok(run(C, 'themeDefaultMode("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0)", "iPhone") === "system"'), "iOS 应默认 system");
    ok(run(C, 'themeDefaultMode("Mozilla/5.0 (Linux; Android 14)", "Linux armv8l") === "system"'), "Android 应默认 system");
    ok(run(C, 'themeDefaultMode("Mozilla/5.0 (Windows NT 10.0; Win64; x64)", "Win32") === "schedule"'), "Windows 应默认 schedule");
    ok(run(C, 'themeDefaultMode("Mozilla/5.0 (X11; Linux x86_64)", "Linux x86_64") === "schedule"'), "Linux 桌面应默认 schedule");
    // Windows 20:00 -> dark，10:00 -> light
    const winCfg = run(C, 'themeRead("Mozilla/5.0 (Windows NT 10.0)", "Win32")');
    ok(winCfg.mode === "schedule" && winCfg.explicit === false && winCfg.darkStart === 19 && winCfg.darkEnd === 7, "Windows 默认应为 19:00-07:00 未显式定时");
    ok(run(C, 'themeResolve({mode: "schedule", darkStart: 19, darkEnd: 7}, {now: new Date(2026, 5, 1, 20, 0)}) === "dark"'), "默认定时 20:00 应判 dark");
    ok(run(C, 'themeResolve({mode: "schedule", darkStart: 19, darkEnd: 7}, {now: new Date(2026, 5, 1, 10, 0)}) === "light"'), "默认定时 10:00 应判 light");
    ok(run(C, 'themeResolve({mode: "schedule", darkStart: 19, darkEnd: 7}, {now: new Date(2026, 5, 1, 6, 59)}) === "dark"'), "跨午夜 06:59 应判 dark");
    ok(run(C, 'themeResolve({mode: "schedule", darkStart: 19, darkEnd: 7}, {now: new Date(2026, 5, 1, 7, 0)}) === "light"'), "跨午夜 07:00 应判 light");
    // 自定义非跨午夜区间 1 -> 6
    ok(run(C, 'themeScheduleDark(3, 1, 6) === true && themeScheduleDark(1, 1, 6) === true && themeScheduleDark(0, 1, 6) === false && themeScheduleDark(6, 1, 6) === false && themeScheduleDark(20, 1, 6) === false'), "非跨午夜 1->6 区间判定有误");
    // 相等区间安全回退浅色
    ok(run(C, 'themeScheduleDark(12, 8, 8) === false'), "起止相同时应回退浅色");
    // macOS 跟随系统深浅
    ok(run(C, 'themeResolve({mode: "system"}, {prefersDark: true}) === "dark" && themeResolve({mode: "system"}, {prefersDark: false}) === "light"'), "system 模式应严格跟随系统深浅");

    // 3. 容错解析损坏 localStorage，未手选浮层标「默认」
    run(C, 'localStorage.setItem("labmon_theme", "{broken-json")');
    ok(run(C, 'themeRead("Mozilla/5.0 (Windows NT 10.0)", "Win32").explicit === false'), "损坏 JSON 不得抛错且应回退默认");
    run(C, 'localStorage.removeItem("labmon_theme"); themeApply();');
    const popDef = run(C, "themePopHtml()");
    has(popDef, '<span class="theme-def">默认</span>', "未手选时浮层应在默认项旁标注「默认」");
    has(popDef, 'data-theme-h="start"', "选中昼夜定时时应展开起止小时选择器");

    // 4. 手动切换 dark/light 覆盖生效、更新 data-theme / colorScheme / theme-color 并联动 help.js Shadow DOM
    const fakeMeta = {attrs: {name: "theme-color", content: "#f4f5f7"}, setAttribute(k, v) { this.attrs[k] = String(v); }};
    const fakeShadow = {isConnected: true, attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); }};
    C.document.querySelectorAll = sel => sel === 'meta[name="theme-color"]' ? [fakeMeta] : [];
    const shadows = run(C, "HELP_SHADOWS");
    shadows.clear();
    shadows.add(fakeShadow);
    run(C, 'themeSave({mode: "dark"})');
    ok(C.document.documentElement.dataset.theme === "dark" && C.document.documentElement.style.colorScheme === "dark", "切 dark 应设置 data-theme 与 colorScheme");
    ok(C.document.documentElement.style.backgroundColor === "#121519", "主题切换须同步根底色 #121519");
    ok(fakeMeta.attrs.content === "#121519", "切 dark 应同步更新 meta theme-color 为 #121519");
    ok(fakeShadow.attrs["data-theme"] === "dark", "切 dark 应联动同步 help.js 内嵌 Shadow DOM");
    run(C, 'themeSave({mode: "light"})');
    ok(C.document.documentElement.dataset.theme === "light" && C.document.documentElement.style.colorScheme === "light", "切 light 应覆盖为浅色");
    ok(C.document.documentElement.style.backgroundColor === "#f4f5f7", "主题切换须同步根底色 #f4f5f7");
    ok(fakeMeta.attrs.content === "#f4f5f7", "切 light 应同步更新 meta theme-color 为 #f4f5f7");
    ok(fakeShadow.attrs["data-theme"] === "light", "切 light 应联动同步 help.js 内嵌 Shadow DOM");
    ok(!run(C, "themePopHtml()").includes('class="theme-def"'), "手动选择后不应再标「默认」");
    ok(!run(C, "themePopHtml()").includes('data-theme-h="start"'), "非昼夜定时模式应收起小时选择器");

    // 5. 交互：打开浮层、选定小时、Esc 关闭与点击外部关闭
    const fakeBtn = {
      isConnected: true, attrs: {"data-theme-btn": "side"},
      getAttribute(k) { return this.attrs[k] ?? null; },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      classList: {toggle() {}, remove() {}},
      getBoundingClientRect() { return {left: 0, right: 200, top: 600, bottom: 636}; },
      focus() { this._focused = true; },
      closest(s) { return s === "[data-theme-btn]" ? this : null; },
    };
    ctx.fire(C, "click", fakeBtn);
    ok(run(C, "!!THEME_POP") && !C.document.getElementById("theme-pop").hidden, "点击主题按钮应弹出浮层");
    ctx.fire(C, "change", {getAttribute: k => k === "data-theme-h" ? "start" : null, value: "21"});
    ctx.fire(C, "change", {getAttribute: k => k === "data-theme-h" ? "end" : null, value: "6"});
    const saved = JSON.parse(C.localStorage.getItem("labmon_theme"));
    ok(saved.mode === "schedule" && saved.darkStart === 21 && saved.darkEnd === 6, "调整起止小时应立即持久化");
    ctx.fire(C, "keydown", C.document.body, {key: "Escape"});
    ok(run(C, "!THEME_POP") && C.document.getElementById("theme-pop").hidden && fakeBtn._focused === true, "按 Esc 应关闭浮层并归还焦点");
    // 点击浮层外部应关闭浮层
    ctx.fire(C, "click", fakeBtn);
    ok(run(C, "!!THEME_POP"), "再次点击应重新打开浮层");
    ctx.fire(C, "click", {closest: () => null});
    ok(run(C, "!THEME_POP") && C.document.getElementById("theme-pop").hidden, "点击外部应关闭浮层");

    // 模式不变时，系统偏好和定时边界也要同步更新图标和无障碍名称。
    const buttons = ["side", "more", "bar"].map(variant => ({...fakeBtn, attrs: {"data-theme-btn": variant}}));
    const queryAll = C.document.querySelectorAll;
    C.document.querySelectorAll = sel => sel === "[data-theme-btn]" ? buttons : queryAll(sel);
    for (const [mode, name] of [["system", "跟随系统"], ["schedule", "昼夜定时"]]) {
      run(C, `themeSave({mode: "${mode}"})`);
      for (const dark of [true, false]) {
        run(C, `themeApply({prefersDark: ${dark}, now: new Date(2026, 0, 1, ${dark ? 23 : 12})})`);
        const label = `外观：${name}（${dark ? "深色" : "浅色"}）`;
        for (const btn of buttons) {
          ok(btn.innerHTML === run(C, dark ? 'themeIcon("dark")' : 'themeIcon("light")'), "入口只显示实际生效的太阳或月亮");
          ok(btn.attrs.title === label && btn.attrs["aria-label"] === label, "入口提示应同步所选模式和实际明暗");
        }
      }
    }
    C.document.querySelectorAll = queryAll;

    // 6. 账号链接与主题按钮并列，点图标不会触发账号导航。
    const sideHtml = run(C, "side(route())");
    has(sideHtml, 'data-theme-btn="side"', "工作台侧栏底部应包含主题切换按钮");
    const moreHtml = run(C, "morePanel(route())");
    has(moreHtml, 'data-theme-btn="more"', "窄屏「更多」面板底部应包含主题切换按钮");
    for (const html of [sideHtml, moreHtml]) {
      ok(/class="account-row[^"]*"><a [^>]*href="#\/me"[^>]*>[\s\S]*?<\/a><span class="account-acts"><button [^>]*data-lang-btn=[\s\S]*?<\/button><button [^>]*data-theme-btn=/.test(html), "账号行内语言与主题图标按钮应并排独立于账号链接");
      ok(html.split('href="#/me"').length === 2 && html.split("data-lang-btn=").length === 2 && html.split("data-theme-btn=").length === 2, "账号、语言与主题入口各保留一个");
      ok(!html.includes("lang-seg") && !html.includes("lang-row") && !html.includes("lang-mcard"), "侧栏与更多面板不应再渲染占行的三段语言条");
      has(html, 'title="外观：昼夜定时（浅色）">' + run(C, 'themeIcon("light")') + '</button>', "初次渲染应只显示太阳");
    }
    const P1 = mkCtx(pgSrc, PJ, {filename: "page.js", me: ADMIN_ME});
    has(el(P1, "app").innerHTML, 'data-theme-btn="bar"', "独立项目页顶栏应包含主题切换按钮");
    const POff = mkCtx(pgSrc, PJ, {filename: "page.js", protocol: "file:", me: null});
    has(el(POff, "app").innerHTML, 'data-theme-btn="bar"', "离线静态项目页顶栏也应包含主题切换按钮");
    // 同浏览器 storage 事件跨页同步
    P1.localStorage.setItem("labmon_theme", JSON.stringify({mode: "dark", darkStart: 19, darkEnd: 7}));
    for (const fn of P1.winOn.storage || []) fn({key: "labmon_theme"});
    ok(P1.document.documentElement.dataset.theme === "dark", "storage 事件应实时同步项目页主题");

    // 7. FOUC Guard 内联脚本在 CSS 加载前正确落定 data-theme / colorScheme / theme-color
    const initCode = ovHtml.match(/<script id="theme-init">([\s\S]*?)<\/script>/)[1];
    const intro = require("fs").readFileSync(require("path").join(__dirname, "../../../docs/intro.html"), "utf8");
    has(intro.split("<style>")[0], initCode.replaceAll("#121519", "#11161c").replaceAll("#f4f5f7", "#f2f4f6"),
        "独立介绍页须在样式前按相同规则应用介绍页底色");
    const runInit = ({ua, platform, stored, hour, prefersDark, blocked}) => {
      const meta = {content: "#f4f5f7", setAttribute(k, v) { if (k === "content") this.content = v; }};
      const root = {dataset: {}, style: {}};
      const sto = new Map();
      if (stored != null) sto.set("labmon_theme", stored);
      const RealDate = Date;
      class FakeDate extends RealDate {
        constructor(...a) { if (a.length) super(...a); else super(2026, 5, 1, hour, 0, 0); }
      }
      const box = {
        document: {documentElement: root, querySelectorAll: () => [meta]},
        localStorage: {getItem: k => sto.has(k) ? sto.get(k) : null},
        navigator: {userAgent: ua, platform},
        matchMedia: () => ({matches: !!prefersDark}),
        Date: FakeDate,
      };
      box.window = box;
      if (blocked) box.localStorage.getItem = () => { throw new Error("存储不可用"); };
      vm.runInNewContext(initCode, box);
      ok(root.style.backgroundColor === meta.content, "首帧根底色须与地址栏颜色一致");
      return {theme: root.dataset.theme, scheme: root.style.colorScheme, meta: meta.content};
    };
    const rWinNight = runInit({ua: "Windows NT 10.0", platform: "Win32", stored: null, hour: 20, prefersDark: false});
    ok(rWinNight.theme === "dark" && rWinNight.scheme === "dark" && rWinNight.meta === "#121519", "FOUC 脚本：Windows 20:00 应首屏即深色");
    ok(runInit({platform: "Win32", hour: 20, blocked: true}).theme === "dark", "禁用存储仍须应用平台默认定时主题");
    const rWinDay = runInit({ua: "Windows NT 10.0", platform: "Win32", stored: null, hour: 10, prefersDark: true});
    ok(rWinDay.theme === "light" && rWinDay.scheme === "light" && rWinDay.meta === "#f4f5f7", "FOUC 脚本：Windows 10:00 应首屏即浅色");
    const rMacDark = runInit({ua: "Macintosh; Intel Mac OS X", platform: "MacIntel", stored: null, hour: 10, prefersDark: true});
    ok(rMacDark.theme === "dark" && rMacDark.meta === "#121519", "FOUC 脚本：macOS 深色系统应首屏即深色");
    const rExplicit = runInit({ua: "Macintosh", platform: "MacIntel", stored: JSON.stringify({mode: "light", darkStart: 19, darkEnd: 7}), hour: 22, prefersDark: true});
    ok(rExplicit.theme === "light" && rExplicit.meta === "#f4f5f7", "FOUC 脚本：手动 light 应覆盖系统深色");
    const rBroken = runInit({ua: "Windows NT 10.0", platform: "Win32", stored: "{bad", hour: 21, prefersDark: false});
    ok(rBroken.theme === "dark", "FOUC 脚本：损坏 JSON 应容错回退平台默认");

    // 8. 焦点保持回归（Codex R1 P2）：键盘调整深色时段 <select> 与 60s 定时复检期间仅原地更新，绝不重写 innerHTML 销毁已聚焦控件
    const F = mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js", me: ADMIN_ME});
    run(F, 'localStorage.setItem("labmon_theme", JSON.stringify({mode: "schedule", darkStart: 19, darkEnd: 7})); themeApply();');
    const mkNode = (attrs = {}) => ({
      attrs: {...attrs}, textContent: "", value: "", hidden: false, children: [],
      _cls: new Set(),
      classList: {
        toggle(c, on) { (on ?? !this._p._cls.has(c)) ? this._p._cls.add(c) : this._p._cls.delete(c); },
        contains(c) { return this._p._cls.has(c); },
      },
      getAttribute(k) { return this.attrs[k] ?? null; },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      appendChild(x) { this.children.push(x); x._parent = this; return x; },
      remove() { this._removed = true; if (this._parent) this._parent.children = this._parent.children.filter(c => c !== this); },
      querySelector() { return null; },
    });
    const bindCls = n => { n.classList._p = n; return n; };
    const stNode = bindCls(mkNode());
    const startSel = bindCls(mkNode({"data-theme-h": "start"})); startSel.value = "19";
    const endSel = bindCls(mkNode({"data-theme-h": "end"})); endSel.value = "7";
    const schedNode = bindCls(mkNode({"data-theme-sched": ""}));
    schedNode.querySelector = s => s === '[data-theme-h="start"]' ? startSel : (s === '[data-theme-h="end"]' ? endSel : null);
    const modeNodes = ["system", "schedule", "light", "dark"].map(m => {
      const opt = bindCls(mkNode({"data-theme-mode": m}));
      const ck = bindCls(mkNode({"data-theme-ck": ""}));
      const sub = bindCls(mkNode({"data-theme-sub": ""}));
      const hd = bindCls(mkNode());
      opt.querySelector = s => s === "[data-theme-ck]" ? ck : (s === "[data-theme-sub]" ? sub : (s === ".theme-opt-hd" ? hd : null));
      opt._ck = ck; opt._sub = sub; opt._hd = hd;
      return opt;
    });
    const optsWrap = bindCls(mkNode({"data-theme-opts": ""}));
    let popWrites = 0, rawPopHtml = "", hasSched = true;
    const popEl = F.document.getElementById("theme-pop");
    Object.defineProperty(popEl, "innerHTML", {
      get() { return rawPopHtml; },
      set(v) { popWrites++; rawPopHtml = String(v); },
      configurable: true,
    });
    popEl.querySelector = s => s === "[data-theme-opts]" ? (popWrites > 0 ? optsWrap : null)
      : s === "[data-theme-st]" ? stNode
      : s === "[data-theme-sched]" ? (hasSched && !schedNode._removed ? schedNode : null)
      : null;
    popEl.querySelectorAll = s => s === "[data-theme-mode]" ? modeNodes : [];
    const trigBtn = {
      isConnected: true, attrs: {"data-theme-btn": "side", "data-theme-cur": "light"},
      getAttribute(k) { return this.attrs[k] ?? null; },
      setAttribute(k, v) { this.attrs[k] = String(v); },
      classList: {toggle() {}, remove() {}},
      getBoundingClientRect() { return {left: 0, right: 200, top: 600, bottom: 636}; },
      closest(s) { return s === "[data-theme-btn]" ? this : null; },
    };
    ctx.fire(F, "click", trigBtn);
    ok(popWrites === 1, `首次打开浮层应只写 1 次 innerHTML，实际 ${popWrites}`);
    // 模拟键盘聚焦在开始小时 <select> 上并修改小时 + 触发定时复检
    F.document.activeElement = startSel;
    startSel.value = "21";
    ctx.fire(F, "change", startSel);
    run(F, "themeSync()");
    ok(popWrites === 1, `键盘调整 <select> 与 60s 定时复检绝不得重写 #theme-pop innerHTML，实际 ${popWrites}`);
    ok(F.document.activeElement === startSel && popEl.querySelector('[data-theme-sched]').querySelector('[data-theme-h="start"]') === startSel,
      "原地同步后聚焦中的 <select> 必须是同一 DOM 节点且焦点不丢");
    ok(modeNodes[1]._sub.textContent === "21:00–07:00 深色" && modeNodes[1].attrs["aria-checked"] === "true",
      "定时副文案与单选选中态应原地更新：" + modeNodes[1]._sub.textContent);
    // 另一标签页同步修改结束小时为 6，未销毁节点且原地更新 endSel.value
    F.localStorage.setItem("labmon_theme", JSON.stringify({mode: "schedule", darkStart: 21, darkEnd: 6}));
    for (const fn of F.winOn.storage || []) fn({key: "labmon_theme"});
    ok(popWrites === 1 && endSel.value === "6" && modeNodes[1]._sub.textContent === "21:00–06:00 深色",
      "跨标签页同步小时变更应原地更新 <select>.value 且不重写 innerHTML");
    // 切到 dark 模式应原地更新单选态并移除时段区，不重写 #theme-pop innerHTML
    run(F, 'themeSave({mode: "dark"})');
    ok(popWrites === 1 && modeNodes[3].attrs["aria-checked"] === "true" && modeNodes[1].attrs["aria-checked"] === "false" && schedNode._removed === true,
      "切模式应原地更新 aria-checked 并收起时段区而不重写 innerHTML");
  });

  t("common", "#1303 全站任务日志终端图标统一、去「尾日志」文案、项目页与工作台/主机抽屉高频直达入口与脱敏权限边界", () => {
    once("logTermIcon"); once("logTailBtn");
    // 1. 统一终端图标与双模式（紧凑图标模式 vs 文字模式）及无「尾日志」残留
    const C = mkCtx(ovSrc, clone(OV), {hash: "#/", filename: "overview.js", me: ADMIN_ME});
    C.RR = RR;
    const iconBtn = run(C, 'logTailBtn({project: "proj-a", host: "srv-a", jobs: "jobs.txt", job: "exp1"})');
    has(iconBtn, 'class="lt-ib logtail-btn"', "默认应渲染紧凑终端图标按钮 .lt-ib");
    has(iconBtn, 'viewBox="0 0 24 24"', "应内含 24x24 线性终端图标 SVG");
    has(iconBtn, 'data-tip="查看实时日志"', "悬停提示应统一为「查看实时日志」");
    has(iconBtn, 'aria-label="查看任务 exp1 实时日志"', "aria-label 应写清任务名");
    ok(!iconBtn.includes("尾日志") && !iconBtn.includes("<span>日志</span>"), "默认紧凑图标模式不应输出文字");
    const lblBtn = run(C, 'logTailBtn({project: "proj-a", host: "srv-a", jobs: "jobs.txt", job: "exp1"}, {withLabel: true})');
    has(lblBtn, 'class="btn mini-btn logtail-btn lt-lbl"', "文字模式应保持 mini-btn 齐平样式");
    has(lblBtn, 'viewBox="0 0 24 24"', "文字模式也应带终端图标 SVG");
    has(lblBtn, "<span>日志</span>", "文字模式应显示「日志」两字");
    ok(run(C, 'logTailBtn({project: "proj-a", host: "srv-a", jobs: "", job: "exp1"}) === ""'), "缺 jobs 字段不得渲染按钮");

    // 2. 抽屉/弹窗标题与状态标去「尾日志」（在线：实时 · 最近 1000 行；离线：结束快照）
    const bodyLive = run(C, 'logTailRenderBody({q: {project: "proj-a", host: "srv-a", jobs: "jobs.txt", job: "exp1"}, loading: false, data: {text: "step 1", online: true, live: true, offline: false, source: "live", lines: 1}, err: null, autoScroll: true})');
    has(bodyLive, "实时 · 最近 1000 行", "在线日志应显示「实时 · 最近 1000 行」状态标");
    ok(!bodyLive.includes("尾日志"), "在线日志正文不得残留「尾日志」");
    const bodySnap = run(C, 'logTailRenderBody({q: {project: "proj-a", host: "srv-a", jobs: "jobs.txt", job: "exp1"}, loading: false, data: {text: "done", online: false, live: false, offline: true, source: "sqlite_cache", lines: 1}, err: null, autoScroll: true})');
    has(bodySnap, "结束快照", "离线快照应显示「结束快照」状态标");
    ok(!bodySnap.includes("尾日志"), "离线快照正文不得残留「尾日志」");
    const bodyLoad = run(C, 'logTailRenderBody({q: {project: "proj-a", host: "srv-a", jobs: "jobs.txt", job: "exp1"}, loading: true, data: null, err: null})');
    has(bodyLoad, "正在读取任务日志…", "加载态应去「尾日志」");
    ok(run(C, 'dBackLabel("#/log-tail?project=proj-a") === "任务日志"'), "抽屉返回名称应为「任务日志」");

    // 3. 总览页运行中表（行内直达不展开行 + 展开底栏带文字 + 他人脱敏行/无权行不渲染）
    const hHome = page(C, "#/");
    has(hHome, 'class="lt-ib logtail-btn j-lt"', "总览运行中表行内应挂紧凑终端图标按钮");
    const rowHtml = run(C, '(() => { const h = D.hosts[0], j = {...h.status.running[0], h}; return jobsTable([j, {...j, other: true, project: "", name: "secret"}], true); })()');
    const [ownTr, anonTr] = rowHtml.split('<tr class="job job-anon">');
    has(ownTr, 'data-logtail="1"', "本人/管理员运行中行应有直达日志图标");
    ok(!anonTr.includes("data-logtail"), "他人脱敏行严禁渲染日志按钮");
    // 点击运行中行内图标按钮：阻止触发展开 OPEN，直接导航至 #/log-tail 抽屉
    const btnEl = {
      dataset: {logtail: "1", ltProject: "proj-a", ltHost: "srv-a", ltJobs: "a.txt", ltJob: "run_a"},
      closest(s) {
        if (s === "[data-logtail]") return this;
        if (s === "tr[data-job]") return {dataset: {job: "srv-a|/r|a.txt|run_a"}};
        return null;
      },
    };
    run(C, "OPEN.clear()");
    fire(C, "click", btnEl);
    ok(run(C, "OPEN.size === 0"), "点运行中行内终端图标不得触发展开/收起详情行");
    ok(C.location.hash.startsWith("#/log-tail?"), "点终端图标应直接打开 #/log-tail 抽屉，实际：" + C.location.hash);
    has(el(C, "drwp").innerHTML, "任务日志 · run_a", "工作台日志抽屉标题应为「任务日志 · <job>」");
    ok(!el(C, "drwp").innerHTML.includes("任务尾日志"), "抽屉标题不得残留「任务尾日志」");
    const detHtml = run(C, '(() => { const h = D.hosts[0]; return jobDetail({...h.status.running[0], h}); })()');
    has(detHtml, 'class="btn mini-btn logtail-btn lt-lbl"', "运行中展开详情底栏应渲染带图标与「日志」文字的按钮");
    // 普通用户无权项目行不渲染日志按钮
    const CU = mkCtx(ovSrc, clone(OV), {hash: "#/", filename: "overview.js", me: {...USER_ME, own: ["proj-only-me"]}});
    CU.RR = RR;
    const uRow = run(CU, '(() => { const h = D.hosts[0]; return jobsTable([{...h.status.running[0], h, project: "proj-other", link: "proj-other", other: false}], true); })()');
    ok(!uRow.includes("data-logtail"), "普通用户无权查看的其他项目行不得渲染日志按钮");

    // 4. 主机详情抽屉「在跑什么」行尾直达入口 + 抽屉切换返回体验
    run(C, 'closeDrw(); nav("#/host-drw/srv-a")');
    const hHostDrw = el(C, "drwp").innerHTML;
    has(hHostDrw, 'class="lt-ib logtail-btn dw-lt"', "主机详情抽屉「在跑什么」本人任务应有行尾终端图标按钮");
    const anonWork = run(C, 'hostWorkSec({...D.hosts[0], status: {...D.hosts[0].status, running: [{...D.hosts[0].status.running[0], other: true, project: ""}], waiting: []}})');
    ok(!anonWork.includes("data-logtail"), "主机抽屉他人脱敏在跑任务严禁渲染日志按钮");
    fire(C, "click", btnEl);
    ok(C.location.hash.startsWith("#/log-tail?") && run(C, 'DSTACK[DSTACK.length - 1] === "#/host-drw/srv-a"'),
      "从主机抽屉切到日志抽屉应自动把原主机抽屉压入 DSTACK");
    has(el(C, "drwp").innerHTML, "data-dback", "日志抽屉顶部应呈现返回原主机抽屉按钮");
    fire(C, "click", {closest: s => s === "[data-dback]" ? {} : null});
    ok(C.location.hash === "#/host-drw/srv-a" && run(C, "WLT === null"), "点返回应回到原主机抽屉并清理 WLT");

    // 5. 算力池 GPU 槽位（紧凑图标）与 Colab 在线实例底栏（图标 +「日志」）
    const snapColab = J("overview_colab.json");
    const CC = mkCtx(ovSrc, clone(snapColab), {hash: "#/colab", filename: "overview.js", me: ADMIN_ME});
    CC.RR = RR;
    const hColab = page(CC, "#/colab");
    has(hColab, 'class="btn mini-btn logtail-btn lt-lbl"', "Colab 在线实例底栏应显示终端图标 +「日志」文字按钮");
    const hPool = page(C, "#/pool");
    if (hPool.includes("ps-lt")) has(hPool, 'class="lt-ib logtail-btn ps-lt"', "算力池 GPU 槽位卡应使用紧凑终端图标按钮");

    // 6. 项目独立页：紧凑视图 .jr、详细视图 4 状态、顶部失败/无进度告警项、任务明细表与日志弹窗
    const pjSnap = clone(PJ);
    const runJ = pjSnap.jobs.find(j => j.status === "running");
    const failJ = pjSnap.jobs.find(j => j.status === "failed");
    pjSnap.alerts = [
      ...(pjSnap.alerts || []),
      ...(failJ ? [{key: `failed:${failJ.id}`, to: "user", msg: `任务失败：${failJ.id}`}] : []),
      ...(runJ ? [{key: `noprogress:${runJ.id}:${Math.floor(runJ.start_ts || 1700000000)}:1h`, to: "agent", msg: `任务 ${runJ.id} 无进度`}] : []),
      {key: "disk_low:srv-a", to: "user", msg: "共享盘空间不足"},
    ];
    const P1 = pjCtx(pjSnap, EVN);
    const pHtml = app(P1);
    has(pHtml, 'class="lt-ib logtail-btn al-lt"', "项目页顶部失败/无进度告警项应附直达日志图标按钮");
    ok(!pHtml.includes('共享盘空间不足 <button'), "非任务告警项不得误附日志按钮");
    has(pHtml, 'class="lt-ib logtail-btn ri-lt"', "项目页运行中详细视图标题行应有终端图标按钮");
    // 验证详细视图 4 种状态（普通、已挂起、暂停中、临时实例准备中）与紧凑视图 .jr
    const riAll = run(P1, `(() => {
      const j = D.jobs.find(x => x.status === "running");
      const l = D.lanes.find(x => x.id === j.lane);
      return [
        runItem(j, l),
        runItem({...j, suspended: true, log_mtime: NOW - 60}, l),
        runItem({...j, hold: true, elapsed_min: 10}, l),
        runItem({...j, phase: "staging"}, l),
        runCompact([j]),
      ];
    })()`);
    for (let i = 0; i < 4; i++) has(riAll[i], 'class="lt-ib logtail-btn ri-lt"', `runItem 分支 #${i} 应含终端图标按钮`);
    has(riAll[1], 'class="sm nw" style="color:var(--warn);font-weight:600">⏸ 已挂起</span>', "已挂起前缀标签应带 nw 防折行");
    has(riAll[2], 'class="sm nw" style="color:var(--warn);font-weight:600">⏸ 暂停中</span>', "暂停中前缀标签应带 nw 防折行");
    const waitHtml = run(C, '(() => { const h = D.hosts[0]; return waitingTable([{...h.status.waiting[0], ...h.status.running[0], h}], true); })()');
    has(waitHtml, '<div class="w-task"><div class="w-task-main">', "等待表应渲染任务单元格");
    ok(!waitHtml.includes("data-logtail"), "等待表即使有完整日志参数也不应显示日志按钮");
    has(riAll[4], 'class="lt-ib logtail-btn jr-lt"', "runCompact .jr 行最右侧应含紧凑终端图标按钮");
    ok(!riAll[4].includes("尾日志"), "项目页紧凑视图不得残留「尾日志」");
    // 点击项目页日志按钮打开弹窗且标题为「任务日志 · <job>」
    const pgBtn = {
      dataset: {logtail: "1", ltProject: pjSnap.id, ltHost: "srv-a", ltJobs: "a.txt", ltJob: runJ.id},
      closest: s => s === "[data-logtail]" ? pgBtn : null,
    };
    fire(P1, "click", pgBtn);
    ok(run(P1, 'KPI_OPEN === "__logtail__"'), "点击项目页终端图标应打开日志弹窗");
    ok(el(P1, "kpi-modal-t").textContent === `任务日志 · ${runJ.id}`, "项目页日志弹窗标题应为「任务日志 · <job>」");

    // 7. Codex R1 P2 回归：跨车道同名运行/静默/失败/核验告警按 start_ts、attempt_id、车道名精确消歧；有歧义时不盲选第一个
    const dupSnap = clone(PJ);
    dupSnap.hosts = [
      {id: "srv-a", label: "主卡机A", ok: true},
      {id: "srv-b", label: "主卡机B", ok: true},
    ];
    dupSnap.lanes = [
      {id: "lane-a", host: "srv-a", label: "车道A", queue: "qa.txt", root: "/r"},
      {id: "lane-b", host: "srv-b", label: "车道B", queue: "qb.txt", root: "/r"},
      {id: "pool:p1:lane-c", host: "srv-b", label: "共享车道C", queue: "qc.txt", root: "/r", shared: "pool:p1"},
    ];
    dupSnap.jobs = [
      {id: "same_run", lane: "lane-a", host: "srv-a", status: "running", start_ts: 1700001111.4, attempt_id: "att-a"},
      {id: "same_run", lane: "lane-b", host: "srv-b", status: "running", start_ts: 1700002222.8, attempt_id: "att-b"},
      {id: "tie_run", lane: "lane-a", host: "srv-a", status: "running", start_ts: 1700003333},
      {id: "tie_run", lane: "lane-b", host: "srv-b", status: "running", start_ts: 1700003333},
      {id: "same_fail", lane: "lane-a", host: "srv-a", status: "failed", start_ts: 1700004000},
      {id: "same_fail", lane: "lane-b", host: "srv-b", status: "failed", start_ts: 1700005000},
      {id: "ver_j", lane: "pool:p1:lane-c", host: "srv-b", status: "queued", verify: true},
    ];
    const PD = pjCtx(dupSnap, EVN);
    // log_silent 消息不含车道名，必须按 start_ts 精确指向 lane-b（srv-b / qb.txt），而非盲选第一个 lane-a
    const bSilent = run(PD, 'pageAlertLogTailBtn({key: "log_silent:same_run:1700002222:1h", to: "agent", msg: "任务 same_run 的日志已 60 分钟没更新"})');
    has(bSilent, 'data-lt-host="srv-b"', "log_silent 应按 start_ts 命中 lane-b 主机 srv-b");
    has(bSilent, 'data-lt-jobs="qb.txt"', "log_silent 应按 start_ts 命中 lane-b 清单 qb.txt");
    // 过时 start_ts 不得误连到另一条正在运行的同名任务
    ok(run(PD, 'pageAlertLogTailBtn({key: "noprogress:same_run:1700009999:1h", to: "agent", msg: "任务 same_run（主卡机A 车道A）无进度"}) === ""'),
      "不匹配的旧 start_ts 不得误连到其他运行实例");
    // 无 start_ts 且消息无车道名的 log_silent 存在多个候选：必须返回空串，绝不盲选第一个
    ok(run(PD, 'pageAlertLogTailBtn({key: "log_silent:same_run", to: "agent", msg: "任务 same_run 的日志已 30 分钟没更新"}) === ""'),
      "无 start_ts 且无法消歧的多候选 log_silent 不得盲选第一个");
    // 同秒开跑且消息无车道名：仍存在 2 个候选，不得盲选第一个
    ok(run(PD, 'pageAlertLogTailBtn({key: "log_silent:tie_run:1700003333", to: "agent", msg: "任务 tie_run 的日志已 30 分钟没更新"}) === ""'),
      "同秒开跑且无车道名消歧的多候选告警不得盲选第一个");
    // 同秒开跑但 noprogress 消息带了后端格式（主卡机B 车道B）→ 可唯一消歧到 lane-b
    const bTieMsg = run(PD, 'pageAlertLogTailBtn({key: "noprogress:tie_run:1700003333:2h", to: "agent", msg: "任务 tie_run（主卡机B 车道B）已跑 2h"})');
    has(bTieMsg, 'data-lt-host="srv-b"', "同秒开跑带消息车道名应唯一消歧到 srv-b");
    // 同名失败任务：带（主卡机B 车道B）或 retry 目标可唯一消歧；无消歧信息时不盲选第一个
    const bFailMsg = run(PD, 'pageAlertLogTailBtn({key: "failed:same_fail", to: "agent", msg: "任务失败：same_fail（主卡机B 车道B）；要重跑请执行 labmon queue retry srv-b qb.txt --project p --job same_fail"})');
    has(bFailMsg, 'data-lt-host="srv-b"', "同名失败告警应按消息车道名与 retry 目标唯一命中 srv-b");
    ok(run(PD, 'pageAlertLogTailBtn({key: "failed:same_fail", to: "agent", msg: "任务失败：same_fail"}) === ""'),
      "同名失败告警缺少车道消歧信息时不得盲选第一个");
    // 含冒号的 lane.id 的 verify 告警应准确拆出 lane.id 与 jobId 并指向逻辑池宿主
    const bVerify = run(PD, `pageAlertLogTailBtn({key: "verify:${dupSnap.id}:pool:p1:lane-c:ver_j", to: "agent", msg: "共享清单 qc.txt 的 ver_j 上次中断"})`);
    has(bVerify, 'data-lt-host="pool:p1"', "含冒号 lane.id 的 verify 告警应精确命中共享池车道");
    has(bVerify, 'data-lt-job="ver_j"', "verify 告警应保留正确任务名 ver_j");
  });

  t("common", "langSystemMatch / langDescText 与 intro sysLang 归一化及命中标签展示", () => {
    const fs = require("fs"), path = require("path"), vm = require("vm");
    const C = mkCtx(ovSrc, OV, {filename: "overview.js", me: ADMIN_ME});
    const probe = (langs, language, pref, eff) => {
      C.navigator.languages = langs;
      C.navigator.language = language;
      return run(C, `({m: langSystemMatch(), r: langSystemResolve(), d: langDescText(${JSON.stringify(pref)}, ${JSON.stringify(eff)})})`);
    };
    const enHk = probe(["en-HK", "zh-CN"], "zh-CN", "auto", "en");
    ok(enHk.m?.lang === "en" && enHk.m?.raw === "en-HK" && enHk.r === "en", "en-HK 应命中英文并保留原始标签");
    run(C, 'ME.lang = "auto"; ME.resolved_lang = "en";');
    ok(run(C, 'langDescText("auto", "en")') === "Language: System (en-HK → EN)", "英文跟随系统悬停提示应带命中标签");
    const enUs = probe(["fr-FR", "en_US"], "fr-FR", "auto", "en");
    ok(enUs.m?.lang === "en" && enUs.m?.raw === "en_US" && enUs.r === "en", "en_US 应经 _→- 归一化命中英文并保留原始标签");
    ok(enUs.d === "Language: System (en_US → EN)", "en_US 悬停提示应保留原始标签");
    const zhHk = probe(["zh_HK"], "zh_HK", "auto", "zh-CN");
    ok(zhHk.m?.lang === "zh-CN" && zhHk.m?.raw === "zh_HK" && zhHk.r === "zh-CN", "zh_HK 应经 _→- 归一化命中中文");
    run(C, 'ME.lang = "auto"; ME.resolved_lang = "zh-CN";');
    ok(run(C, 'langDescText("auto", "zh-CN")') === "语言：跟随系统（zh_HK → 中文）", "中文跟随系统悬停提示应带命中标签");
    const miss = probe(["fr-FR"], "de-DE", "auto", "zh-CN");
    ok(miss.m === null && miss.r === null && miss.d === "语言：跟随系统（中文）", "无命中时应保持原简短提示");
    const mismatch = probe(["en-HK"], "en-HK", "auto", "zh-CN");
    ok(mismatch.d === "语言：跟随系统（中文）", "命中结果与传入生效语言不一致时不应拼接矛盾标签");
    run(C, 'ME.lang = "en"; ME.resolved_lang = "en";');
    ok(run(C, 'langDescText("en", "en")') === "Language: EN", "显式选择语言不应拼接系统命中标签");

    const intro = fs.readFileSync(path.join(__dirname, "../../../docs/intro.html"), "utf8");
    const sysLine = intro.match(/function sysLang\(\)\{[^\n]+\}/);
    ok(!!sysLine, "docs/intro.html 应包含 sysLang 函数");
    const runIntroSys = (languages, language) => vm.runInNewContext(`${sysLine[0]}; sysLang();`, {navigator: {languages, language}});
    ok(runIntroSys(["en_HK"], "en_HK") === "en", "intro sysLang 应支持 en_HK 下划线归一化");
    ok(runIntroSys(["zh_HK"], "zh_HK") === "zh-CN", "intro sysLang 应支持 zh_HK 下划线归一化");
    ok(runIntroSys(["fr-FR"], "de-DE") === "zh-CN", "intro sysLang 无命中时应回退中文");
  });

  t("common", "#1749 PR-2 AMD 卡型简写、异常短码与 hostGpuCards/utilText 后端无关口径", () => {
    for (const n of ["gpuModelShortGb", "GPU_ERROR_CODES", "gpuErrorText", "hostGpuDiag"]) once(n);
    const C = ovCtx(OV, RR);
    const cases = [
      ["AMD Instinct MI300X", "MI300X"],
      ["AMD Instinct MI300A", "MI300A"],
      ["AMD Instinct MI250X", "MI250X"],
      ["AMD Radeon RX 7900 XTX", "RX 7900 XTX"],
      ["AMD Radeon RX 7900 XT", "RX 7900 XT"],
      ["AMD Radeon PRO W7900", "Radeon PRO W7900"],
      ["NVIDIA A100-SXM4-80GB", "A100"],
      ["Apple Silicon (MPS)", "Apple Silicon (MPS)"],
    ];
    for (const [raw, want] of cases) {
      ok(run(C, `gpuShortName(${JSON.stringify(raw)})`) === want, `gpuShortName(${raw}) 应为 ${want}`);
    }
    ok(run(C, `gpuModelSummary([{name: "AMD Instinct MI300X"}, {name: "AMD Instinct MI300X"}, {name: "AMD Instinct MI300X"}, {name: "AMD Instinct MI300X"}])`) === "MI300X ×4");
    ok(run(C, `gpuModelSummary([{name: "NVIDIA A100-SXM4-80GB"}, {name: "NVIDIA A100-SXM4-80GB"}, {name: "AMD Instinct MI300X"}, {name: "AMD Instinct MI300X"}])`) === "2×A100 + 2×MI300X");
    ok(run(C, `gpuModelSummary([{name: "AMD Instinct MI300A"}, {name: "AMD Instinct MI300X"}])`) === "1×MI300A + 1×MI300X");
    ok(run(C, `gpuModelSummary([{name: "AMD Radeon RX 7900 XT"}, {name: "AMD Radeon RX 7900 XTX"}])`) === "1×RX 7900 XT + 1×RX 7900 XTX");
    ok(run(C, `gpuModelShortGb("AMD Instinct MI300X", 196608, "rocm")`) === "MI300X 192G · ROCm");

    const errCodes = ["cli_missing", "timeout", "invalid", "process_unavailable", "identity_unverified", "mixed_backend", "borrow_unsupported"];
    for (const code of errCodes) {
      const txt = run(C, `gpuErrorText(${JSON.stringify(code)})`);
      ok(txt && !txt.includes("gpu_err_") && !txt.includes(code), `短码 ${code} 应映射为可读中文提示：${txt}`);
    }
    has(run(C, 'gpuErrorText("cli_missing", "rocm")'), "amd-smi");
    has(run(C, 'gpuErrorText("cli_missing", "cuda")'), "nvidia-smi");
    const cliNeutral = run(C, 'gpuErrorText("cli_missing", null)');
    has(cliNeutral, "GPU 监控工具");
    ok(!cliNeutral.includes("amd-smi") && !cliNeutral.includes("nvidia-smi"), `未知后端 cli_missing 应为中性提示：${cliNeutral}`);
    ok(run(C, 'gpuErrorText("cli_missing")') === cliNeutral, "缺省后端 cli_missing 应回退中性提示");
    ok(run(C, 'gpuErrorText("cli_missing", "mps")') === cliNeutral, "mps 后端 cli_missing 应回退中性提示");
    has(run(C, 'hostGpuDiag({status: {info: {gpu_backend: "rocm", gpu_error: "cli_missing", gpus_stale: true}}}).errorText'), "amd-smi");
    has(run(C, 'hostGpuDiag({status: {info: {gpu_backend: "cuda", gpu_error: "cli_missing", gpus_stale: true}}}).errorText'), "nvidia-smi");
    has(run(C, 'hostGpuDiag({status: {info: {gpu_error: "cli_missing", gpus: [{backend: "cuda"}]}}}).errorText'), "nvidia-smi");
    ok(run(C, 'hostGpuDiag({status: {info: {gpu_error: "cli_missing", gpus_stale: true}}}).errorText') === cliNeutral, "未确定后端 hostGpuDiag 应显示中性提示");
    const enCli = run(C, `(() => {
      setLangPref("en");
      try {
        return {
          rocm: gpuErrorText("cli_missing", "rocm"),
          cuda: gpuErrorText("cli_missing", "cuda"),
          none: gpuErrorText("cli_missing", null),
        };
      } finally {
        setLangPref("zh-CN");
      }
    })()`);
    has(enCli.rocm, "amd-smi");
    has(enCli.cuda, "nvidia-smi");
    has(enCli.none, "GPU CLI");
    ok(!enCli.none.includes("amd-smi") && !enCli.none.includes("nvidia-smi"), `英文未知后端 cli_missing 应为中性提示：${enCli.none}`);
    ok(run(C, 'gpuErrorText("unexpected_code")') === "GPU 采样异常，暂停放行");

    const rocmOk = run(C, `hostGpuCards({status: {gpu_procs_ok: true, info: {gpu_backend: "rocm", gpus: [{i: 1, uuid: "rocm-1", name: "AMD Instinct MI300X", backend: "rocm", total: 196608, used: 8192, util: null}]}}})`);
    ok(rocmOk.summary.avail === 1 && rocmOk.cards[0].util === "—", "util=null 时仍可展示且不得显示假 0%");
    has(rocmOk.cards[0].tip, "AMD Instinct MI300X · ROCm");

    const rocmNoProc = run(C, `hostGpuCards({status: {gpu_procs_ok: false, info: {gpu_backend: "rocm", gpus: [{i: 0, uuid: "rocm-0", name: "AMD Instinct MI300X", backend: "rocm", total: 196608, used: 0, util: 10}]}}})`);
    ok(rocmNoProc.summary.avail === 0 && rocmNoProc.cards[0].state === "ext", "gpu_procs_ok=false 时不得计入空闲");
    has(rocmNoProc.cards[0].tip, "无法读取 GPU 进程");

    const rocmStale = run(C, `hostGpuCards({status: {info: {gpu_backend: "rocm", gpus_stale: true, gpu_error: "timeout", gpus: [{i: 0, uuid: "rocm-0", name: "AMD Instinct MI300X", backend: "rocm", total: 196608, used: 0, util: null}]}}})`);
    ok(rocmStale.summary.avail === 0 && rocmStale.cards[0].label === "上次采样", "旧卡表应标上次采样且不计入空闲");
    has(rocmStale.cards[0].tip, "超时");

    const rocmNoMem = run(C, `hostGpuCards({status: {info: {gpu_backend: "rocm", gpus: [{i: 0, uuid: "rocm-0", name: "AMD Instinct MI300X", backend: "rocm", total: null, used: null, util: null}]}}})`);
    has(rocmNoMem.cards[0].tip, "— / — GiB");
    ok(!rocmNoMem.cards[0].tip.includes("0.0 / 0.0 GiB") && !rocmNoMem.cards[0].tip.includes("0%"), "显存或利用率未知不得补零");

    const zhUtilHow = run(C, 't("common.util_how")');
    const zhUtilNone = run(C, 't("common.util_none")');
    const enUtilHow = run(C, 't("common.util_how", {}, {lang: "en"})');
    const enUtilNone = run(C, 't("common.util_none", {}, {lang: "en"})');
    ok(!zhUtilHow.includes("nvidia-smi") && zhUtilHow.includes("GFX") && zhUtilNone === "利用率暂不可用", "中文利用率文案不得写死 nvidia-smi");
    ok(!enUtilHow.includes("nvidia-smi") && enUtilHow.includes("GFX") && enUtilNone === "Util unavailable", "英文利用率文案不得写死 nvidia-smi");
    ok(!run(C, 't("cli.gpus")').includes("nvidia-smi") && !run(C, 't("cli.gpus", {}, {lang: "en"})').includes("nvidia-smi"), "cli.gpus 中英均不得写死 nvidia-smi");
  });

  t("common", "Issue #1904：hostCpuDisplay、无卡 gpus_stale 语义、skipPersonalTag 与 placeTip 右缘夹紧", () => {
    const C = mkCtx(ovSrc, OV, {hash: "#/", filename: "overview.js"});
    // 1. CPU 口径：整机统计（cpu_ns == null）且 config 软配额 < nproc 按整机 nproc 展示并附配额说明；容器 cgroup（cpu_ns != null、cfs 或缺省）仍按 cpu_quota
    const soft = run(C, 'hostCpuDisplay({cpu_used: 3.7, cpu_quota: 2.0, cpu_quota_src: "config", cpu_ns: null, nproc: 4})');
    ok(soft.softQuota === true && soft.total === 4 && soft.totalText === "4" && soft.quotaNote === "配额 2 核", JSON.stringify(soft));
    has(soft.tip, "整机共 4 核"); has(soft.tip, "调度配额 2 核");
    const softEn = run(C, '(() => { setLangPref("en"); try { return hostCpuDisplay({cpu_used: 3.7, cpu_quota: 2.0, cpu_quota_src: "config", cpu_ns: null, nproc: 4}); } finally { setLangPref("zh-CN"); } })()');
    ok(softEn.quotaNote === "Quota 2 cores", JSON.stringify(softEn));
    const cgCfg = run(C, 'hostCpuDisplay({cpu_used: 4.0, cpu_quota: 4.0, cpu_quota_src: "config", cpu_ns: 123456789000, nproc: 32})');
    ok(cgCfg.softQuota === false && cgCfg.total === 4 && cgCfg.totalText === "4.0" && cgCfg.quotaNote === "", JSON.stringify(cgCfg));
    const cgCfgZero = run(C, 'hostCpuDisplay({cpu_used: 0.0, cpu_quota: 4.0, cpu_quota_src: "config", cpu_ns: 0, nproc: 32})');
    ok(cgCfgZero.softQuota === false && cgCfgZero.total === 4 && cgCfgZero.totalText === "4.0" && cgCfgZero.quotaNote === "", JSON.stringify(cgCfgZero));
    const cfs = run(C, 'hostCpuDisplay({cpu_used: 1.5, cpu_quota: 2.0, cpu_quota_src: "cfs", nproc: 32})');
    ok(cfs.softQuota === false && cfs.total === 2 && cfs.totalText === "2.0" && cfs.quotaNote === "", JSON.stringify(cfs));
    const legacy = run(C, 'hostCpuDisplay({cpu_used: 1.5, cpu_quota: 2.0, nproc: 32})');
    ok(legacy.softQuota === false && legacy.total === 2 && legacy.quotaNote === "", JSON.stringify(legacy));
    const eqCfg = run(C, 'hostCpuDisplay({cpu_used: 3.0, cpu_quota: 4.0, cpu_quota_src: "config", nproc: 4})');
    ok(eqCfg.softQuota === false && eqCfg.total === 4 && eqCfg.quotaNote === "", JSON.stringify(eqCfg));

    // 2. 无卡主机 gpus_stale：不标「上次采样」也不拼「显存沿用上次采样」；cli_missing 用中性 b-mute，真实故障保留 b-warn
    const noGpuCli = run(C, 'hostGpuDiag({status: {info: {gpus: [], gpus_stale: true, gpu_error: "cli_missing"}}})');
    ok(noGpuCli.hasIssue && !noGpuCli.stale && noGpuCli.badge === "GPU 不可用" && noGpuCli.badgeCls === "b-mute", JSON.stringify(noGpuCli));
    ok(!noGpuCli.tip.includes("上次采样") && !noGpuCli.tip.includes("显存沿用"), JSON.stringify(noGpuCli));
    has(noGpuCli.tip, "未检测到 GPU 监控工具，仅可跑 CPU 任务");
    const noGpuTimeout = run(C, 'hostGpuDiag({status: {info: {gpus: [], gpus_stale: true, gpu_error: "timeout"}}})');
    ok(noGpuTimeout.hasIssue && !noGpuTimeout.stale && noGpuTimeout.badge === "采样失败" && noGpuTimeout.badgeCls === "b-warn", JSON.stringify(noGpuTimeout));
    ok(!noGpuTimeout.tip.includes("上次采样") && !noGpuTimeout.tip.includes("显存沿用"), JSON.stringify(noGpuTimeout));
    has(noGpuTimeout.tip, "超时");
    const noGpuBare = run(C, 'hostGpuDiag({status: {info: {gpus: [], gpus_stale: true}}})');
    ok(noGpuBare.hasIssue && !noGpuBare.stale && noGpuBare.badge === "GPU 不可用" && noGpuBare.badgeCls === "b-mute", JSON.stringify(noGpuBare));
    ok(!noGpuBare.tip.includes("上次采样") && !noGpuBare.tip.includes("显存沿用"), JSON.stringify(noGpuBare));
    const hasGpuStale = run(C, 'hostGpuDiag({status: {info: {gpus: [{i: 0, uuid: "g0", total: 24576, used: 0}], gpus_stale: true}}})');
    ok(hasGpuStale.stale && hasGpuStale.badge === "上次采样" && hasGpuStale.badgeCls === "b-warn", JSON.stringify(hasGpuStale));
    has(hasGpuStale.tip, "显存沿用上次采样");

    // 3. skipPersonalTag 在 slice(0, max) 前过滤纯「个人」/「Personal」，保留「个人·共享」与其他标签
    const tSkip = run(C, 'hostTagList({tags: [{k: "tenancy", text: "个人"}, {k: "disk", text: "本机盘"}]}, {max: 1, skipPersonalTag: true})');
    ok(tSkip.length === 1 && tSkip[0].k === "disk", JSON.stringify(tSkip));
    const tShared = run(C, 'hostTagList({tags: [{k: "tenancy", text: "个人·共享"}, {k: "disk", text: "本机盘"}]}, {max: 1, skipPersonalTag: true})');
    ok(tShared.length === 1 && tShared[0].text === "个人·共享", JSON.stringify(tShared));

    // 4. placeTip 测量前归零 left/top、扣滚动条 clientWidth 并设 maxWidth、防右缘越界与改视口宽失效缓存
    const tipRes = run(C, `(() => {
      const prevW = innerWidth, prevH = innerHeight, prevCw = document.documentElement.clientWidth;
      innerWidth = 1280; innerHeight = 800; document.documentElement.clientWidth = 1265;
      const seenLeftOnMeasure = [];
      let curW = 380, curH = 60;
      Object.defineProperty(TIP, "offsetWidth", {configurable: true, get() { seenLeftOnMeasure.push(TIP.style.left); return curW; }});
      Object.defineProperty(TIP, "offsetHeight", {configurable: true, get() { return curH; }});
      try {
        TIP.style.left = "1150px";
        TIP.style.top = "700px";
        showTip({clientX: 1240, clientY: 120}, "右缘提示文本", null);
        const r1 = {left: parseFloat(TIP.style.left), w: TIPS.w, maxW: TIP.style.maxWidth, vw: TIPS.vw};
        // 窄屏宽度变更后即使文本相同也必须重新测量并收窄 maxWidth
        innerWidth = 375; document.documentElement.clientWidth = 360; curW = 336;
        showTip({clientX: 350, clientY: 120}, "右缘提示文本", null);
        const r2 = {left: parseFloat(TIP.style.left), w: TIPS.w, maxW: TIP.style.maxWidth, vw: TIPS.vw};
        hideTip();
        const afterHide = {left: TIP.style.left, maxW: TIP.style.maxWidth, vw: TIPS.vw};
        return {seenLeftOnMeasure, r1, r2, afterHide};
      } finally {
        innerWidth = prevW; innerHeight = prevH; document.documentElement.clientWidth = prevCw;
      }
    })()`);
    ok(tipRes.seenLeftOnMeasure[0] === "0px" && tipRes.seenLeftOnMeasure[1] === "0px", `测量前应归零 left：${JSON.stringify(tipRes)}`);
    ok(tipRes.r1.vw === 1265 && tipRes.r1.left >= 4 && tipRes.r1.left + tipRes.r1.w <= 1261 && tipRes.r1.maxW === "460px", `宽屏右缘应贴边夹紧且扣滚动条：${JSON.stringify(tipRes.r1)}`);
    ok(tipRes.r2.vw === 360 && tipRes.r2.left >= 4 && tipRes.r2.left + tipRes.r2.w <= 356 && tipRes.r2.maxW === "336px", `窄屏右缘应重测并限制 maxWidth：${JSON.stringify(tipRes.r2)}`);
    ok(tipRes.afterHide.left === "" && tipRes.afterHide.maxW === "" && tipRes.afterHide.vw === 0, `hideTip 应清理样式与宽度缓存：${JSON.stringify(tipRes.afterHide)}`);
  });
}
