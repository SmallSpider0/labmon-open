// 全站公告（Issue #1291）：双页唯一顶栏横幅、多条折叠、三档色与不可关系统横幅、按账号关闭提位、安全链接防 XSS、管理员发布/编辑/撤下抽屉与普通用户零入口泄露。
"use strict";

module.exports = function registerAnnouncementChecks(ctx) {
  const {
    ok, t, ta, clean, has, raw, clone, once,
    ovSrc, pgSrc, OV, OVU, PJ, EVN, NOW, H, BAD, BADESC,
    mkCtx, run, fire, freezeClock, el, app, side, drw, page, accCtx,
    ADMIN_ME, PUB_ME, USER_ME, OWNER_ME,
  } = ctx;

  freezeClock(NOW * 1000);

  function mkBtn(sel, attrs = {}, dataset = {}) {
    const b = {
      tagName: "BUTTON",
      type: "button",
      disabled: false,
      dataset,
      attrs,
      getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
      closest(q) { return q.split(",").map(s => s.trim()).includes(sel) ? b : null; },
    };
    return b;
  }

  function jsonResp(status, body, etag = null) {
    return Promise.resolve({
      ok: status >= 200 && status < 300,
      status,
      headers: {get(k) { return etag && String(k).toLowerCase() === "etag" ? etag : null; }},
      json: async () => body,
    });
  }

  t("announcements", "双页唯一实现：横幅渲染、过滤、账号隔离存储与链接白名单仅在 common.js 定义一次", () => {
    for (const fn of [
      "announceLevelMeta", "safeAnnounceLink", "resolveAnnounceHref", "announceScopeLabel",
      "announceIsDismissible", "announceDismissKey", "announceDismissedSet",
      "dismissAnnouncement", "visibleAnnouncements", "announceBannerHtml", "announceBind",
    ]) {
      once(fn);
    }
    const ovCss = ctx.fs.readFileSync(ctx.path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    const pgCss = ctx.fs.readFileSync(ctx.path.join(__dirname, "../../../labmon/page.css"), "utf8");
    for (const [name, css] of [["overview.css", ovCss], ["page.css", pgCss]]) {
      for (const cls of [".ann-wrap", ".ann-bar", ".ann-urgent", ".ann-warn", ".ann-info", ":root[data-theme=\"dark\"]"]) {
        has(css, cls, name + " 主题样式：");
      }
    }
  });

  t("announcements", "窄屏公告横幅两行布局：双页 CSS 同步 640px 断点与空操作区隐藏且桌面端无回归", () => {
    const ovCss = ctx.fs.readFileSync(ctx.path.join(__dirname, "../../../labmon/overview.css"), "utf8");
    const pgCss = ctx.fs.readFileSync(ctx.path.join(__dirname, "../../../labmon/page.css"), "utf8");
    for (const [name, css] of [["overview.css", ovCss], ["page.css", pgCss]]) {
      has(css, ".ann-main { flex: 1 1 220px;", name + " 桌面端保持单行自适应主区：");
      has(css, ".ann-acts:empty { display: none; }", name + " 无操作按钮时隐藏空 .ann-acts：");
      const blocks = [...css.matchAll(/@media\s*\(max-width:\s*640px\)\s*\{([\s\S]*?)\n\}/g)].map(m => m[1]);
      const annBlock = blocks.find(b => b.includes(".ann-bar .ann-main"));
      ok(!!annBlock, name + " 应包含 @media (max-width: 640px) 公告横幅规则块");
      has(annBlock, ".ann-bar .ann-main { order: 10; flex: 1 0 100%;", name + " 窄屏正文通栏独占第二行：");
      has(annBlock, ".ann-bar .ann-btn {", name + " 窄屏紧凑按钮样式：");
      has(annBlock, ".ann-bar .ann-x {", name + " 窄屏紧凑关闭按钮：");
      has(annBlock, ".ann-bar .ann-tag {", name + " 窄屏标签防挤省略：");
      has(annBlock, ".ann-bar .ann-acts {", name + " 窄屏操作区紧凑间距：");
    }
    const ov860 = ovCss.lastIndexOf("@media (max-width: 860px)");
    const ov640 = ovCss.lastIndexOf("@media (max-width: 640px)");
    ok(ov860 >= 0 && ov640 > ov860, "overview.css 640px 公告窄屏块应位于 860px 块之后以保证级联生效");

    // 展开多条公告时，第 2 条不可关系统横幅的 .ann-acts 为空（由 :empty 隐藏），第 3 条可关公告仅含 ✕
    const snap = clone(OV);
    snap.announcements = [
      {id: "m1", source: "manual", level: "info", title: "首条", body: "主公告正文", starts_at: NOW - 60, ends_at: null, scope: "all", link: "", created_at: NOW - 60, dismissible: true},
      {id: "maint:all:1", source: "maint", level: "warn", title: "维护", body: "系统维护说明", starts_at: null, ends_at: NOW + H, scope: "all", link: "", created_at: 0, dismissible: false},
      {id: "m2", source: "manual", level: "warn", title: "次条", body: "可关公告正文", starts_at: NOW - 30, ends_at: null, scope: "host:srv-a", link: "", created_at: NOW - 30, dismissible: true},
    ];
    const O = accCtx(snap, ADMIN_ME);
    fire(O, "click", mkBtn("[data-ann-toggle]"));
    const top = el(O, "top").innerHTML;
    clean(top, "多条公告展开态结构");
    has(top, "data-ann-id=\"maint:all:1\"", "展开后包含第 2 条系统公告");
    has(top, "<span class=\"ann-acts\"></span>", "无按钮的展开行 .ann-acts 为空以命中 :empty 隐藏");
    has(top, "<span class=\"ann-acts\"><button type=\"button\" class=\"ann-x\" data-ann-dismiss=\"m2\"", "可关展开行 .ann-acts 仅含关闭按钮");
  });

  t("announcements", "旧快照无 announcements 字段或为空列表：两页顶栏零横幅且无泄漏", () => {
    const snapOv = clone(OV);
    delete snapOv.announcements;
    delete snapOv.announcements_all;
    const O = accCtx(snapOv, ADMIN_ME);
    const topHtml = el(O, "top").innerHTML;
    clean(topHtml, "工作台无公告顶栏");
    ok(!topHtml.includes("id=\"ann-banner\""), "无公告时不应渲染 #ann-banner");

    const snapPj = clone(PJ);
    delete snapPj.announcements;
    const P = mkCtx(pgSrc, snapPj, {filename: "page.js"});
    run(P, "EV = " + JSON.stringify(EVN) + "; render();");
    clean(app(P), "项目页无公告");
    ok(!app(P).includes("id=\"ann-banner\""), "项目页无公告时不应渲染 #ann-banner");
  });

  t("announcements", "顶栏单条与多条折叠、三档色与系统横幅不可关", () => {
    const snap1 = clone(OV);
    snap1.announcements = [
      {id: "a-info", source: "manual", level: "info", title: "常规通知", body: "单条显示不出现展开按钮", starts_at: NOW - 60, ends_at: null, scope: "all", link: "#/help", created_at: NOW - 60, dismissible: true},
    ];
    const O1 = accCtx(snap1, USER_ME);
    const top1 = el(O1, "top").innerHTML;
    clean(top1, "单条公告顶栏");
    has(top1, "ann-info", "info 蓝色样式");
    has(top1, "通知", "info 文字表达");
    has(top1, "<svg class=\"ann-ico\"", "SVG 图标同时表达级别");
    ok(!top1.includes("data-ann-toggle"), "仅 1 条时不应渲染展开按钮");
    has(top1, "data-ann-dismiss=\"a-info\"", "手工可关 info 应有关闭按钮");
    ok(!top1.includes("至 —"), "ends_at 为空时不显示占位横杠");
    snap1.announcements = [{...snap1.announcements[0], source: "maint", level: "warn", title: "看板计划维护",
      body: "宿主机维护重启中", link: "", dismissible: false}];
    const autoTop = el(accCtx(snap1, USER_ME), "top").innerHTML;
    has(autoTop, "宿主机维护重启中", "展示自动维护公告");
    ok(!autoTop.includes("ann-time"), "自动维护不显示截止时刻");

    const snap4 = clone(OV);
    snap4.announcements = [
      {id: "u1", source: "manual", level: "urgent", title: "断电检修", body: "请立即保存 checkpoint", starts_at: NOW - 60, ends_at: NOW + 2 * H, scope: "all", link: "", created_at: NOW - 60, dismissible: FalseVal()},
      {id: "maint:all:1", source: "maint", level: "warn", title: "看板计划维护", body: "维护期间短暂不可用", starts_at: null, ends_at: NOW + H, scope: "all", link: "", created_at: 0, dismissible: false},
      {id: "tp:pool:pool:none", source: "target_pause", level: "warn", title: "算力池暂停", body: "pool 已暂停放行", starts_at: null, ends_at: null, scope: "pool:pool", link: "", created_at: 0, dismissible: false},
      {id: "w1", source: "manual", level: "warn", title: "共享盘清理", body: "今晚清理临时目录", starts_at: NOW - 120, ends_at: NOW + 6 * H, scope: "host:srv-a", link: "#/disk", created_at: NOW - 120, dismissible: true},
    ];
    function FalseVal() { return false; }
    const O4 = accCtx(snap4, USER_ME);
    let top4 = el(O4, "top").innerHTML;
    clean(top4, "多条折叠态");
    has(top4, "ann-urgent", "首条 urgent 红色");
    has(top4, "role=\"alert\"", "urgent 无障碍角色");
    has(top4, "还有 3 条 ▾", "折叠按钮计数");
    ok(!top4.includes("看板计划维护"), "未展开时不显示第 2 条");
    ok(!top4.includes("data-ann-dismiss=\"u1\""), "urgent 严禁渲染关闭按钮");

    // 伪造点击关闭不可关的 urgent 或系统公告：必须被拦截
    fire(O4, "click", mkBtn("[data-ann-dismiss]", {"data-ann-dismiss": "u1"}));
    fire(O4, "click", mkBtn("[data-ann-dismiss]", {"data-ann-dismiss": "maint:all:1"}));
    top4 = el(O4, "top").innerHTML;
    has(top4, "断电检修", "urgent 不可被伪造关闭");
    has(top4, "还有 3 条 ▾", "系统公告不可被伪造关闭");

    // 点击展开全部 4 条
    fire(O4, "click", mkBtn("[data-ann-toggle]", {"data-ann-toggle": ""}));
    top4 = el(O4, "top").innerHTML;
    clean(top4, "多条展开态");
    has(top4, "收起 (3) ▴", "展开后收起文案");
    has(top4, "系统维护", "maint 系统标签");
    has(top4, "系统暂停", "target_pause 系统标签");
    has(top4, "主机 · srv-a（A6000）", "host 作用域可读标签");
    ok(!top4.includes("data-ann-dismiss=\"maint:all:1\""), "maint 系统横幅无关闭按钮");
    ok(!top4.includes("data-ann-dismiss=\"tp:pool:pool:none\""), "target_pause 系统横幅无关闭按钮");
    has(top4, "data-ann-dismiss=\"w1\"", "手工 warn 有关闭按钮");

    // 再次点击收起
    fire(O4, "click", mkBtn("[data-ann-toggle]", {"data-ann-toggle": ""}));
    top4 = el(O4, "top").innerHTML;
    ok(!top4.includes("看板计划维护"), "收起后隐藏其余条目");
  });

  t("announcements", "关闭后自动提位与跨账号本地隐藏严格隔离", () => {
    const snap = clone(OVU);
    snap.announcements = [
      {id: "ann-top", source: "manual", level: "warn", title: "首条提醒", body: "第一条内容", starts_at: NOW - 60, ends_at: NOW + 4 * H, scope: "all", link: "", created_at: NOW - 60, dismissible: true},
      {id: "ann-second", source: "manual", level: "info", title: "次条通知", body: "第二条提位内容", starts_at: NOW - 120, ends_at: null, scope: "all", link: "", created_at: NOW - 120, dismissible: true},
    ];
    const amyCtx = accCtx(snap, USER_ME);
    let amyTop = el(amyCtx, "top").innerHTML;
    has(amyTop, "首条提醒", "amy 初始显示首条");
    has(amyTop, "还有 1 条 ▾", "初始 2 条有展开按钮");

    // amy 关闭首条 -> 次条自动提位，且剩 1 条时展开按钮消失
    fire(amyCtx, "click", mkBtn("[data-ann-dismiss]", {"data-ann-dismiss": "ann-top"}));
    amyTop = el(amyCtx, "top").innerHTML;
    ok(!amyTop.includes("首条提醒"), "amy 关闭后首条隐藏");
    has(amyTop, "次条通知", "次条自动提位到顶栏");
    ok(!amyTop.includes("data-ann-toggle"), "仅剩 1 条后隐藏展开按钮");

    // 同一浏览器 localStorage 切换到 bob 账号：bob 未关闭过 ann-top，互不串号
    const bobMe = {...USER_ME, name: "bob", fleet_person: "PERSON3"};
    const bobCtx = accCtx(snap, bobMe);
    bobCtx.localStorage = amyCtx.localStorage;
    run(bobCtx, "setTop(topbar(route()))");
    const bobTop = el(bobCtx, "top").innerHTML;
    has(bobTop, "首条提醒", "切换账号 bob 后不应受 amy 隐藏记录影响");
    has(bobTop, "还有 1 条 ▾", "bob 仍可见全部 2 条");

    // 切回 amy 共享同一 localStorage：ann-top 依然保持已关闭
    const amyAgain = accCtx(snap, USER_ME);
    amyAgain.localStorage = amyCtx.localStorage;
    run(amyAgain, "setTop(topbar(route()))");
    const amyAgainTop = el(amyAgain, "top").innerHTML;
    ok(!amyAgainTop.includes("首条提醒"), "切回 amy 后隐藏记录持久化生效");
    has(amyAgainTop, "次条通知", "amy 仍展示次条");
  });

  t("announcements", "防 XSS 红线：标题正文纯文本转义、恶意链接拦截、外链 opener 隔离与反代相对路径", () => {
    const snap = clone(OV);
    snap.announcements = [
      {id: "xss-1", source: "manual", level: "warn", title: "题" + BAD, body: "文" + BAD, starts_at: NOW - 10, ends_at: NOW + H, scope: "all", link: "javascript:alert(1)", created_at: NOW - 10, dismissible: true},
      {id: "xss-2", source: "manual", level: "info", title: "外链公告", body: "查看外部状态页", starts_at: NOW - 20, ends_at: null, scope: "all", link: "https://status.example.com/incident?a=1&b=2", created_at: NOW - 20, dismissible: true},
      {id: "xss-3", source: "manual", level: "info", title: "站内路径", body: "跳项目页", starts_at: NOW - 30, ends_at: null, scope: "all", link: "/p/proj-a/", created_at: NOW - 30, dismissible: true},
    ];
    const O = accCtx(snap, USER_ME, "#/", {path: "/pfx/"});
    // 校验各种非法链接全部被 safeAnnounceLink 拒绝
    for (const badLink of [
      "javascript:alert(1)", "JAVASCRIPT:evil()", "data:text/html,<script>alert(1)</script>",
      "vbscript:msgbox(1)", "//evil.example.com/phish", "https://user:pw@example.com/",
      "https://user@example.com/", "http://exa mple.com", "https://example.com/a\\b", "ftp://example.com/file",
    ]) {
      ok(run(O, `safeAnnounceLink(${JSON.stringify(badLink)})`) === null, `应拦截不安全链接：${badLink}`);
    }
    fire(O, "click", mkBtn("[data-ann-toggle]", {"data-ann-toggle": ""}));
    const topHtml = el(O, "top").innerHTML;
    clean(topHtml, "恶意公告横幅");
    has(topHtml, "题" + BADESC, "标题 HTML 转义");
    has(topHtml, "文" + BADESC, "正文 HTML 转义");
    ok(!topHtml.includes("javascript:"), "恶意 javascript: 链接不渲染");
    has(topHtml, "href=\"https://status.example.com/incident?a=1&amp;b=2\" target=\"_blank\" rel=\"noopener noreferrer\"", "外链安全属性与 opener 隔离");
    has(topHtml, "href=\"p/proj-a/\"", "站内 /p/proj-a/ 转为兼容反代前缀的相对路径");
  });

  ta("announcements", "独立项目页同步渲染、内嵌 iframe 去重与跨生效/到期边界轮询刷新", async () => {
    const pjSnap = clone(PJ);
    pjSnap.announcements = [
      {id: "p-ann-1", source: "manual", level: "warn", title: "存储维护", body: "共享盘短时限流", starts_at: NOW - 60, ends_at: NOW + H, scope: "pool:pool", link: "#/disk", created_at: NOW - 60, dismissible: true},
      {id: "p-ann-2", source: "manual", level: "info", title: "新文档", body: "见帮助页", starts_at: NOW - 90, ends_at: null, scope: "all", link: "/p/proj-b/", created_at: NOW - 90, dismissible: true},
    ];
    // 1. 独立打开项目页（embed: false）：渲染横幅且 #/... 与 /... 自动回到看板根相对路径
    let nextPjBody = clone(pjSnap);
    const P = mkCtx(pgSrc, pjSnap, {
      filename: "page.js",
      embed: false,
      me: OWNER_ME,
      path: "/pfx/p/proj-a/",
      fetch: url => {
        if (String(url).startsWith("snapshot.json")) return jsonResp(200, nextPjBody, "\"etag-ann-2\"");
        if (String(url).startsWith("events.json")) return jsonResp(200, EVN, "\"etag-ev\"");
        return new Promise(() => {});
      },
    });
    has(app(P), "id=\"ann-banner\"", "独立项目页渲染公告横幅");
    has(app(P), "存储维护", "独立项目页展示首条标题");
    ok(!app(P).includes("算力池 · 算力池"), "项目页伪主机 label='算力池' 时严禁重复拼出「算力池 · 算力池」");
    has(app(P), "<span class=\"ann-tag\">算力池</span>", "默认池 label='算力池' 去重后仅显示一次「算力池」且不串用其他命名池名");
    ok(run(P, "announceScopeLabel('pool:a6000', D)") === "算力池 · A6000 共有池", "项目页命名池精确复用成员机 pool_label");
    ok(run(P, "announceScopeLabel('host:h1', {hosts: [{id: 'h1', label: '主机'}]})") === "主机", "主机标签与前缀同名时去重只显示一次「主机」");
    has(app(P), "href=\"../../#/disk\"", "独立项目页 #/ 链接自动回跳工作台根");
    fire(P, "click", mkBtn("[data-ann-toggle]", {"data-ann-toggle": ""}));
    has(app(P), "href=\"../../p/proj-b/\"", "独立项目页站内路径自动相对根转换");

    // 跨过到期边界：snapshot.json 的 generated 未变（仍为 NOW），但服务端动态投影的 announcements 已清空
    nextPjBody = {...clone(pjSnap), announcements: []};
    await P.poll();
    ok(!app(P).includes("id=\"ann-banner\""), "跨到期边界轮询后（即使 generated 未变）项目页立即移除已到期横幅");

    // 2. 工作台内嵌项目页（embed: true）：iframe 内不重复渲染顶栏横幅，由工作台 #/p/proj-a 顶栏唯一展示
    const Pemb = mkCtx(pgSrc, pjSnap, {filename: "page.js", embed: true, me: OWNER_ME, path: "/p/proj-a/"});
    ok(!app(Pemb).includes("id=\"ann-banner\""), "内嵌项目页避免重复顶栏横幅");
    const ovWithAnn = {...clone(OVU), announcements: pjSnap.announcements};
    const Oparent = accCtx(ovWithAnn, OWNER_ME, "#/p/proj-a");
    page(Oparent, "#/p/proj-a");
    has(el(Oparent, "top").innerHTML, "存储维护", "工作台在 #/p/proj-a 路由顶栏唯一展示公告横幅");
  });

  t("announcements", "权限边界：普通用户零管理入口泄露，公网与备用节点管理员只读展示", () => {
    const ovUser = {...clone(OVU), announcements: [
      {id: "u-see", source: "manual", level: "info", title: "普通通知", body: "大家都看得到", starts_at: NOW - 60, ends_at: null, scope: "all", link: "", created_at: NOW - 60, dismissible: true},
    ]};
    for (const [label, me] of [["只读普通用户", USER_ME], ["有项目写权限普通用户", OWNER_ME]]) {
      const U = accCtx(ovUser, me);
      const allHtml = [el(U, "top").innerHTML, side(U), el(U, "tabbar").innerHTML, run(U, "morePanel(route())")].join("\n");
      ok(!allHtml.includes("#/announcements"), `${label}不应暴露任何 #/announcements 链接`);
      ok(!allHtml.includes("公告管理"), `${label}顶栏横幅不应出现公告管理按钮`);
      const dHtml = drw(U, "#/announcements");
      ok(!dHtml && run(U, "DKEY") === null, `${label}直达 #/announcements 严禁打开管理抽屉`);
    }

    // 公网管理员：可打开抽屉查看三态列表，但所有写控件 disabled 并提示仅内网可写
    const ovAdm = clone(OV);
    ovAdm.announcements_all = [
      {id: "m1", by: "boss", created_at: NOW - 100, starts_at: NOW - 100, ends_at: NOW + H, level: "warn", title: "生效项", body: "内容", link: "", scope: "all", dismissible: true},
    ];
    const Opub = accCtx(ovAdm, PUB_ME, "#/announcements");
    const pubDrw = drw(Opub, "#/announcements");
    clean(pubDrw, "公网管理员公告抽屉");
    has(pubDrw, "仅内网管理员入口可发布、编辑或撤下公告", "公网只读原因提示");
    ok(!pubDrw.includes("id=\"ann-submit\""), "公网管理员不显示发布提交按钮");
    ok(!pubDrw.includes("data-ann-act=\"remove\""), "公网管理员不显示撤下按钮");

    // 备用节点内网管理员：同样只读拦截
    const ovStandby = {...clone(ovAdm), server: {role: "standby", say: "主节点是 primary-a"}};
    const Ostb = accCtx(ovStandby, ADMIN_ME, "#/announcements");
    const stbDrw = drw(Ostb, "#/announcements");
    has(stbDrw, "当前为备用看板（只读）", "备用节点只读原因提示");
    ok(!stbDrw.includes("id=\"ann-submit\""), "备用节点不显示发布提交按钮");
  });

  ta("announcements", "管理员抽屉：4 快捷模板、urgent 24h 硬联动、三态区分、发布/编辑/撤下闭环、错误保留与编辑期防轮询覆盖", async () => {
    freezeClock(NOW * 1000);
    const calls = [];
    let failNextPost = null;
    const serverItems = [
      {id: "act-1", by: "boss", created_at: NOW - 200, starts_at: NOW - 200, ends_at: NOW + 4 * H, level: "warn", title: "现行清理", body: "正在生效的手工公告", link: "#/disk", scope: "pool:pool", dismissible: true},
      {id: "sch-1", by: "boss", created_at: NOW - 100, starts_at: NOW + 2 * H, ends_at: NOW + 6 * H, level: "info", title: "明日预告", body: "定时待生效的公告", link: "", scope: "host:srv-a", dismissible: true},
      {id: "exp-1", by: "boss", created_at: NOW - 9 * H, starts_at: NOW - 8 * H, ends_at: NOW - 2 * H, level: "info", title: "历史通知", body: "已经到期的手工公告", link: "", scope: "all", dismissible: true},
    ];
    const sysBanner = {id: "maint:all:99", source: "maint", level: "warn", title: "看板计划维护", body: "系统合成维护横幅", starts_at: null, ends_at: NOW + H, scope: "all", link: "", created_at: 0, dismissible: false};
    const activeFromServer = () => [
      sysBanner,
      ...serverItems.filter(r => r.starts_at <= NOW && (r.ends_at == null || NOW < r.ends_at)).map(r => ({...r, source: "manual"})),
    ];

    const ovAdm = clone(OV);
    ovAdm.announcements = activeFromServer();
    ovAdm.announcements_all = clone(serverItems);

    const O = mkCtx(ovSrc, ovAdm, {
      hash: "#/announcements",
      filename: "overview.js",
      me: ADMIN_ME,
      fetch: (url, opt = {}) => {
        const u = String(url);
        const method = (opt.method || "GET").toUpperCase();
        const body = opt.body ? JSON.parse(opt.body) : null;
        calls.push({url: u, method, body});
        if (u === "api/announcements" && method === "GET") {
          return jsonResp(200, {announcements: activeFromServer(), all: clone(serverItems)});
        }
        if (u === "overview.json") {
          return jsonResp(200, {...clone(ovAdm), generated: NOW + 15, announcements: activeFromServer(), announcements_all: clone(serverItems)}, "\"etag-ov-next\"");
        }
        if (failNextPost && method === "POST") {
          const errResp = failNextPost;
          failNextPost = null;
          return jsonResp(errResp.status, {error: errResp.error});
        }
        if (u === "api/announcements" && method === "POST") {
          const id = body.body === "即时公告" ? "immediate" : "new-ann-1";
          serverItems.unshift({
            id, by: "boss", created_at: NOW,
            starts_at: body.starts_at ?? NOW,
            ends_at: body.ends_at ?? null,
            level: body.level || "info",
            title: body.title || "",
            body: body.body || "",
            link: body.link || "",
            scope: body.scope || "all",
            dismissible: body.dismissible !== false,
          });
          return jsonResp(200, {ok: true, id});
        }
        if (u === "api/announcements/update" && method === "POST") {
          const hit = serverItems.find(x => x.id === body.id);
          if (hit) Object.assign(hit, body);
          return jsonResp(200, {ok: true, id: body.id});
        }
        if (u === "api/announcements/remove" && method === "POST") {
          const idx = serverItems.findIndex(x => x.id === body.id);
          if (idx >= 0) serverItems.splice(idx, 1);
          return jsonResp(200, {ok: true, id: body.id});
        }
        return jsonResp(200, {});
      },
    });

    // 侧边栏与顶栏横幅均提供管理员入口
    has(side(O), "href=\"#/announcements\"", "管理员侧边栏包含全站公告入口");
    has(el(O, "top").innerHTML, "data-drw=\"#/announcements\"", "管理员顶栏横幅包含公告管理按钮");

    let pane = el(O, "drwp").innerHTML;
    clean(pane, "管理员公告管理抽屉首屏");
    // 三态手工公告与系统自动联动只读提示清晰区分
    has(pane, "data-ann-row=\"act-1\" data-ann-state=\"active\"", "生效中状态");
    has(pane, "data-ann-row=\"sch-1\" data-ann-state=\"scheduled\"", "定时待生效状态");
    has(pane, "data-ann-row=\"exp-1\" data-ann-state=\"expired\"", "已到期状态");
    has(pane, "系统联动 · 计划维护", "系统横幅标明系统联动");
    ok(!pane.includes("data-id=\"maint:all:99\""), "系统横幅严禁提供编辑或撤下按钮");

    // 作用域选择器：≤4 项用紧凑单选胶囊一键切换，>4 项自动切换复用 filterMenu（#1384）
    ok(!pane.includes('<select class="ain" id="ann-scope"'), "可见范围 ≤4 项时不得使用原生下拉框");
    has(pane, 'id="ann-scope" role="radiogroup" aria-label="可见范围"', "≤4 项使用紧凑单选胶囊组");
    has(pane, 'data-ann-act="scope" data-v="pool:pool"', "包含既有算力池胶囊");
    has(pane, 'data-ann-act="scope" data-v="host:srv-a"', "包含既有主机胶囊");

    const drawer = () => el(O, "drwp").innerHTML;
    const advanced = () => drawer().match(/<details class="dfold pl-adv" id="ann-adv"[^>]*>[\s\S]*?<\/details>/)?.[0] || "";
    const expanded = () => advanced().startsWith('<details class="dfold pl-adv" id="ann-adv" open>');
    has(advanced(), "全员 · 立即生效 · 24 小时", "默认摘要按实际有效期显示");
    ok(!expanded() && pane.indexOf('id="ann-body"') < pane.indexOf('id="ann-submit"')
      && pane.indexOf('id="ann-submit"') < pane.indexOf(advanced()), "正文后可直接提交，默认收起高级选项");
    for (const key of ["title", "dismissible", "link", "notify"]) {
      has(advanced(), `data-annf="${key}"`, "低频字段收进高级选项");
    }
    has(advanced(), 'id="ann-scope"', "可见范围收进高级选项");
    // 动态选项 >4 个时自动切换复用全站 filterMenu
    run(O, 'D.hosts.push({id:"srv-b",label:"B机"},{id:"srv-c",label:"C机"}); render("keep")');
    const manyPane = drawer();
    ok(!manyPane.includes('<select class="ain" id="ann-scope"'), ">4 项时仍不得回退原生 select");
    has(manyPane, 'id="ann-scope" class="btn fm-btn on fm-form" data-fmenu="ann:scope"', ">4 项自动切换复用 filterMenu");
    run(O, 'D.hosts = D.hosts.filter(h => h.id === "srv-a"); render("keep")');
    const input = (annf, value) => fire(O, "input", {dataset: {annf}, type: "text", value});
    input("body", "即时公告");
    ok(!expanded() && !el(O, "ann-submit").disabled, "只填正文即可提交");
    await O.announceAct("save");
    const immediate = calls.find(c => c.method === "POST")?.body;
    ok(immediate?.body === "即时公告" && immediate.scope === "all" && !("starts_at" in immediate)
      && immediate.notify === false, "默认全员即时发布，不推送");
    input("title", "维护");
    has(el(O, "ann-adv-summary").textContent, "维护", "标题逐字更新摘要");
    await O.announceAct("durMode", {v: "4h"});
    ok(expanded(), "切换有效期后展开");
    has(advanced(), "4 小时", "预设实时更新摘要");
    fire(O, "change", {dataset: {annf: "notify"}, type: "checkbox", checked: true});
    has(advanced().split("</summary>")[0], "同步手机推送", "开关实时更新摘要");
    input("body", "测试链接");
    input("link", "javascript:void(0)");
    fire(O, "toggle", {id: "ann-adv", open: false, dataset: {}, matches: () => false});
    ok(el(O, "ann-verr").getAttribute("data-advanced") !== null, "输入错误即时高亮");
    const query = O.document.querySelector;
    let focused = "";
    O.document.querySelector = sel => sel === '[data-annf="link"]' ? {focus() { focused = sel; }} : query(sel);
    const beforeInvalid = calls.length;
    await O.announceAct("save");
    O.document.querySelector = query;
    ok(!!focused, "提交校验定位到链接输入框");
    ok(expanded() && calls.length === beforeInvalid, "无效链接自动展开且阻止请求");
    has(drawer(), "链接仅支持", "显示链接错误");
    await O.announceAct("reset");
    ok(!expanded(), "清空草稿后折叠");

    // 4 个快捷模板仅填充草稿，不发请求；「算力池调整」自动选中既有池，「新功能通知」设 3d，切 urgent 自动降为 4h 且禁用 3d/长期/可关闭
    const beforeCalls = calls.length;
    for (const tplId of ["maint", "pool", "disk", "feature"]) {
      fire(O, "click", mkBtn("[data-ann-tpl]", {}, {annTpl: tplId}));
    }
    ok(calls.length === beforeCalls, "点击快捷模板不应发送任何请求");
    ok(run(O, "ANN_DRW.form.durMode === '3d' && ANN_DRW.form.level === 'info' && ANN_DRW.form.notify === false"), "新功能通知模板填充 info + 3d + notify 默认不勾选");
    fire(O, "click", mkBtn("[data-ann-tpl]", {}, {annTpl: "pool"}));
    ok(run(O, "ANN_DRW.form.scope === 'pool:pool' && ANN_DRW.form.durMode === '1h'"), "算力池调整模板自动关联可见池与 1h");

    // 切回 3d 再切 urgent：验证强制收敛到 <=24h 且关闭可隐藏开关
    fire(O, "click", mkBtn("[data-ann-act]", {}, {annAct: "durMode", v: "3d"}));
    fire(O, "click", mkBtn("[data-ann-act]", {}, {annAct: "level", v: "urgent"}));
    ok(run(O, "ANN_DRW.form.durMode === '4h' && ANN_DRW.form.dismissible === false"), "切到 urgent 自动重置 3d 为 4h 并强制关闭 dismissible");
    pane = el(O, "drwp").innerHTML;
    has(pane, "data-ann-act=\"durMode\" data-v=\"3d\" disabled", "urgent 禁用 3 天选项");
    has(pane, "data-ann-act=\"durMode\" data-v=\"none\" disabled", "urgent 禁用长期有效选项");
    has(pane, "data-annf=\"dismissible\" disabled", "urgent 禁用可关闭复选框");

    // 模拟提交失败（429 推送冷却）：保留表单草稿并显示服务端 error
    fire(O, "click", mkBtn("[data-ann-tpl]", {}, {annTpl: "disk"}));
    fire(O, "input", {dataset: {annf: "body"}, type: "textarea", value: "今晚 23:00 清理共享盘临时缓存，请勿删错目录。"});
    failNextPost = {status: 429, error: "公告推送间隔至少一分钟，请稍后再发"};
    await O.announceAct("save");
    pane = el(O, "drwp").innerHTML;
    has(pane, "公告推送间隔至少一分钟，请稍后再发", "失败时展示服务端 error");
    ok(run(O, "ANN_DRW.form.body.includes('今晚 23:00 清理共享盘临时缓存')"), "失败时完整保留用户草稿");

    // 编辑期轮询防冲毁：轮询返回新 overview.json 后，正在输入的草稿丝毫未丢
    await O.poll();
    ok(run(O, "ANN_DRW.form.body.includes('今晚 23:00 清理共享盘临时缓存')"), "后台轮询绝不冲掉抽屉内未提交的用户草稿");

    ok(expanded(), "模板草稿提交失败和轮询后保持展开");
    // 再次点保存成功：立即刷新顶栏与列表，清空草稿回新建态
    await O.announceAct("save");
    const addCall = calls.find(c => c.url === "api/announcements" && c.method === "POST" && c.body.body.includes("今晚 23:00"));
    ok(!!addCall && addCall.body.notify === false, "发布请求字段正确且 notify 默认 false");
    pane = el(O, "drwp").innerHTML;
    has(pane, "data-ann-row=\"new-ann-1\"", "保存成功后列表立即刷新出现新公告");

    // 编辑已有公告 act-1：回填后修改正文并提交 update，严禁回传 by / created_at / source / notify
    await O.announceAct("edit", {id: "act-1"});
    ok(expanded(), "编辑带非默认参数的公告自动展开");
    ok(run(O, "ANN_DRW.mode === 'edit' && ANN_DRW.editId === 'act-1'"), "进入编辑模式");
    fire(O, "input", {dataset: {annf: "body"}, type: "textarea", value: "修改后的共享盘清理说明"});
    await O.poll();
    ok(run(O, "ANN_DRW.mode === 'edit' && ANN_DRW.form.body === '修改后的共享盘清理说明'"), "编辑已有公告期间轮询不冲掉输入");
    await O.announceAct("save");
    const updCall = calls.find(c => c.url === "api/announcements/update" && c.method === "POST");
    ok(!!updCall && updCall.body.id === "act-1" && updCall.body.body === "修改后的共享盘清理说明", "编辑提交命中 /api/announcements/update");
    for (const forbidden of ["by", "created_at", "source", "notify"]) {
      ok(!(forbidden in updCall.body), `编辑请求严禁回传 ${forbidden}`);
    }

    // 一键提前撤下：只传 {id}，撤下后立即从列表与生效横幅消失
    await O.announceAct("remove", {id: "new-ann-1"});
    const rmCall = calls.find(c => c.url === "api/announcements/remove" && c.method === "POST");
    ok(!!rmCall && JSON.stringify(rmCall.body) === JSON.stringify({id: "new-ann-1"}), "撤下请求仅传 {id}");
    pane = el(O, "drwp").innerHTML;
    ok(!pane.includes("data-ann-row=\"new-ann-1\""), "撤下后列表立即移除该公告");
  });
};
