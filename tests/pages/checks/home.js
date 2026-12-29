// 工作台总览、全路由与记录卡冒烟、调度卡、看板服务小卡、多主机、全站分段条及工作台恶意/缺省快照检查。
"use strict";

function checkHostRowCss(ok) {
  const ovCss = require("fs").readFileSync(require("path").join(__dirname, "../../../labmon/overview.css"), "utf8");
  ok(/\.hrow-main\s*\{[^}]*font-variant-numeric:\s*tabular-nums/.test(ovCss), ".hrow-main 须启用 tabular-nums 等宽数字对齐");
  const medCss = ovCss.match(/@media\s*\(max-width:\s*1120px\)\s*and\s*\(min-width:\s*861px\)\s*\{([\s\S]*?)\n\}/);
  ok(!!medCss && /grid-template-columns:\s*minmax\(120px,\s*1\.2fr\)\s+206px\s+minmax\(54px,\s*0\.45fr\)\s+138px/.test(medCss[1]), "861–1120px 中等桌面轨道最小总宽须适配 861px 侧栏展开净宽（≤ 567px）");
}

module.exports = function register(ctx) {
  const {R, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, ovSrc, pgSrc, ovHtml, pgHtml, OV, OVE, OVS, OVUP, PJ, RR, RRE, EVN, NOW, H, ROUTES, TABS, mkCtx, run, fire, leak, ADMIN_ME, USER_ME, OWNER_ME, ovCtx, pjCtx, el, app, side, drw, clickOn, page, defs, USERS, accCtx} = ctx;
  // 同日聚合与禁止合并的用例共用本地正午，避免午夜把相邻记录拆到两天。
  const noon = new Date(NOW * 1000).setHours(12, 0, 0, 0) / 1000;
  let O = null;

  t("overview", "正常快照装得起来，打开就是总览", () => { O = ctx.O = ovCtx(OV, RR); has(el(O, "view").innerHTML, "运行 / 排队", "总览"); });
  for (const r of ROUTES) t("overview", `路由 ${r} 渲染不报错、不漏 NaN/undefined`, () => clean(page(O, r), r));
  t("overview", "#581 算力池共享清单的积压只在积压推演机的推演里：全部跑完照算，按主机算（租期前跑不完）只算本机在跑的", () => {
    const h = {status: {plan: {lanes: [{shared: "a100", jobs: [{name: "s1", run: true, t1: NOW + H}, {name: "s2", t0: NOW + H, t1: NOW + 9 * H}]},
                                       {jobs: [{name: "q1", t0: NOW, t1: NOW + 2 * H}]}]}}};
    ok(run(O, `planEnd(${JSON.stringify(h)})`) === NOW + 9 * H, "全局与项目的全部跑完算上积压");
    ok(run(O, `planEnd(${JSON.stringify(h)}, true)`) === NOW + 2 * H, "按主机算只算本机在跑的与本机的清单");
    const D2 = clone(OV), a = D2.hosts.find(x => x.id === "srv-a");
    a.lease_end = NOW + 3 * H; a.status.plan = {t: NOW, lanes: [...(a.status.plan?.lanes || []).map(l => ({...l, jobs: l.jobs.filter(j => (j.t1 || 0) < NOW + 3 * H)})), h.status.plan.lanes[0]]};
    const X = ovCtx(D2, RR), hp = page(X, "#/host/srv-a"); clean(hp, "#581 主机页");
    ok(!hp.includes("（晚于租期）"), "积压不算这台租期前跑不完");
  });
  t("overview", "#603 /overview.json 的推演与 todo 只带汇总：总览（预计全部跑完、项目表、任务卡）与主机页和全量快照逐字一致，regLeft 读 n", () => {
    const OVL = ctx.J("overview_lite.json"), L = ovCtx(OVL, RR);
    ok(OVL.hosts.every(h => (h.status?.plan?.lanes || []).every(l => typeof l.end === "number" && l.jobs.every(j => j.run))), "lite 车道带 end、只留在跑的行");
    ok(OVL.hosts.some(h => (h.status?.plan?.lanes || []).some(l => l.end > Math.max(0, ...l.jobs.map(j => j.t1 || 0)))), "快照里得有排队行决定最晚结束的车道，否则比不出差别");
    for (const r of ["#/", "#/host/srv-a", "#/host/srv-b"]) ok(page(L, r) === page(O, r), `${r} 与全量快照渲染不一致`);
    for (const h of OV.hosts) ok(run(L, `planEnd(D.hosts.find(x => x.id === ${JSON.stringify(h.id)}), true)`) === run(O, `planEnd(D.hosts.find(x => x.id === ${JSON.stringify(h.id)}), true)`), `${h.id} 按主机的全部跑完`);
    const sh = {shared: "a100", end: NOW + 9 * H, jobs: [{name: "s1", run: true, t1: NOW + H}]};
    ok(run(L, `laneEnd(${JSON.stringify(sh)})`) === NOW + 9 * H && run(L, `laneEnd(${JSON.stringify(sh)}, true)`) === NOW + H, "共享清单：全局取 end、按主机只算在跑的");
    const args = JSON.stringify({host: "srv-a", state: "active"}) + ", " + JSON.stringify({root: "/r", jobs: "q.txt"}) + ", null";
    run(L, `D.hosts.find(x => x.id === "srv-a").status.todo = [{project: "proj-a", root: "/r", queue: "q.txt", n: 3}]`);
    run(O, `D.hosts.find(x => x.id === "srv-a").status.todo = [{project: "proj-a", root: "/r", queue: "q.txt", jobs: ["a", "b", "c"]}]`);
    ok(run(L, `regLeft(${args}).left`) === 3 && run(O, `regLeft(${args}).left`) === 3, "regLeft：lite 读 n、全量数 jobs");
    run(O, `delete D.hosts.find(x => x.id === "srv-a").status.todo`);
  });
  for (const tab of TABS) t("overview", `总览与主机页的记录卡：${tab}`, () => {
    O.RTAB = tab;
    for (const r of ["#/", "#/host/srv-a", "#/host/srv-b"]) {
      const h = r === "#/" ? run(O, 'home({hidden: []})') : page(O, r);
      clean(h, r + " " + tab);
      if (tab === "events") has(h, 'class="rl', r);
    }
    O.RTAB = "done";
  });
  t("overview", "GPU 利用率（#51）：首页、主机表、资源卡、组内卡片都由 utilText 出字，保活按 0、带此刻值与 24 小时平均", () => {
    const home = page(O, "#/");
    has(tips(home), "近 10 分钟平均 58%");                                                       // 完整双口径进悬停提示与抽屉
    has(drw(O, "#/kpi/compute"), "58%");                                                          // KPI 抽屉平均算力格保留 utilText 输出
    has(tips(home), "近 20 分钟 54%");                                                          // 近 1 小时进悬停：srv-b 不满 1 小时，按覆盖最短的写实际多久
    const a = page(O, "#/host/srv-a");
    has(a, '88%<span class="mut">此刻 95% · 4.8 小时 74%</span>'); has(a, "只有保活（顶到 99%）"); has(tips(a), "近 10 分钟平均 88%"); has(tips(a), "近 1 小时 72%");
    has(run(O, `SPKG["h:srv-a"].at(${NOW})`), "近 10 分钟利用率 0%");                                // 曲线悬停按 series 卡的第 4 项
    const m = run(O, "fUtil(D.fleet.mine[0])"); ok(m.span === "近 10 分钟" && m.big === "44%", "自用主机该取 worker 的近 10 分钟平均：" + JSON.stringify(m));
    const ka = run(O, "fUtil(D.fleet.servers.find(x => x.id === 'srv-d'))");
    ok(ka.big === "0%" && ka.span === "此刻" && ka.sub.includes("只有保活（顶到 82%）") && ka.tip.includes("实时采集的样本"), "组内服务器只有保活：" + JSON.stringify(ka));
    has(run(O, "fleetGpuTiles(D.fleet.mine[0].sample.gpus, 'job')"), "利用率 0%（近 10 分钟）· 显存");
  });
  t("overview", "总览：告警链到项目页 #/p/<id>，没有 /p/ 的绝对链接", () => {
    const h = page(O, "#/"); has(h, 'href="#/p/proj-a"', "总览"); ok(!/href="\/p\//.test(h), "有 href=\"/p/…\"");
  });
  t("overview", "总览的 KPI「运行 / 排队」预计跑完只取 worker 推演（不是项目看板按进度算的）", () => {
    const h = page(O, "#/"), want = run(O, `ts(${NOW + 8 * H})`), wantShort = run(O, `tsNear(${NOW + 8 * H})`);
    has(h, `预计 ${wantShort} 跑完`);
    ok(!h.includes(`预计 ${run(O, `tsNear(${NOW + 9 * H})`)} 跑完`), "取了 prog.eta_ts");
    const wd = drw(O, "#/kpi/work");
    has(wd, want, "运行/排队抽屉应展示推演完成时刻");
    ok(!wd.includes(run(O, `ts(${NOW + 9 * H})`)), "运行/排队抽屉不应取 prog.eta_ts");
    has(h, `预计 ${want} 全部跑完`, "任务卡标题");
  });
  t("overview", "总览：各项目的预计全部跑完、里程碑、最近跑完的时刻与时长格式", () => {
    const h = page(O, "#/"), hAll = run(O, 'home({hidden: []})');
    has(h, `预计 ${run(O, `ts(${NOW + 8 * H})`)}</span>`, "proj-a 预计全部跑完");
    has(h, `投稿截止 ${run(O, `tsMD(${NOW + 3 * 86400})`)} <span class="mut">（3.0 天后）</span>`, "里程碑");
    has(hAll, `${run(O, `ts(${NOW - 1.2 * H})`)} beta_eval_s6`, "最近跑完的注");
    has(hAll, `<td class="sm nw" data-label="结束">${run(O, `ts(${NOW - 1.2 * H})`)}</td>`, "doneTable 结束列");
    has(h, `<td class="r" data-label="已跑">${run(O, `dur(${2 * H})`)}</td>`, "jobsTable 已运行");
    has(h, "4<small> 跑</small> / 7<small> 等</small>", "运行 / 排队");   // srv-b 上多一条约定归还挡住的
    has(tips(h), "1 条队列受阻"); has(drw(O, "#/kpi/work"), "队列受阻"); has(h, `<span class="badge b-warn w-cap">独占</span>`, "等待表的独占");
  });
  t("overview", "总览的「看板服务」小卡（#166）：八格、成立的提醒那格染色并逐条列出原文，悬停写门槛与待装更新的标题；不是 WSL（快照没有 hostcheck）时整张卡不出现", () => {
    const h = page(O, "#/"), V = OV.hostcheck, tp = tips(h);
    has(h, "<b>看板服务</b>"); has(h, "DASHBOARD-HOST · Windows + WSL · 体检于"); has(h, '<span class="badge b-warn">3 项要处理</span>');
    ok((h.match(/class="svc-t/g) || []).length === 8, "不是八格");
    ok((h.match(/class="svc-t hit/g) || []).length === 3, "成立的不是三格（开机、待装更新、更新方式）");
    has(h, `<div class="v">2<small>个</small></div><div class="s">安全更新 1 个</div>`, "待装更新");
    has(h, `<div class="v">${run(O, `dur(${31.2 * 86400})`)}</div>`, "开机多久");
    has(h, `暂停到 ${run(O, `tsMD(${V.pause_until})`)}`, "暂停到期");
    has(h, `<div class="svc-t off"`, "隧道没装是灰的"); has(h, "<div class=\"v\">没装</div>");
    has(h, `<div class="v">74<small>MiB</small></div>`, "服务进程");
    for (const m of Object.values(V.warn)) has(h, `<div class="w">⚠ ${run(O, `esc(${JSON.stringify(m)})`)}</div>`, "提醒原文");
    has(tp, "[安全] 2026-11 Windows 11 累积更新（KB5050505）（已挂 4.0 天）"); has(tp, "开机超过 30 天提醒"); has(tp, "白天 9–22 点推");
    ok(!page(ovCtx(OVS, RR), "#/").includes("看板服务"), "sparse 出了卡");
  });
  t("overview", "「看板服务」小卡：体检停了、还没体检过、更新方式是自动装、隧道断开、读不了 Windows 各有说法", () => {
    const S = JSON.parse(JSON.stringify(OV));
    Object.assign(S.hostcheck, {t: NOW - 3600, au: {manual: false, text: "自动安装（Windows 缺省）"}, tunnel: {state: "down", since: NOW - 1800, unit: "u"}, err: {win: "拒绝访问"}, warn: {}});
    const h = page(ovCtx(S, RR), "#/");
    has(h, `体检停在 ${run(O, `tsNear(${NOW - 3600})`)}`); has(h, '<span class="badge b-ok">正常</span>');
    has(h, `<div class="svc-t cau subhit"`, "自动装标黄"); has(h, "<div class=\"v\">自动装</div>");
    has(h, `<div class="v">断开</div><div class="s">已断 ${run(O, `dur(1800)`)}</div>`); has(h, "读不了 Windows：拒绝访问");
    S.hostcheck = {t: null}; has(page(ovCtx(S, RR), "#/"), "还没体检过");
  });
  t("overview", "「看板服务」小卡：正常无维护默认折叠，有告警或计划维护自动展开（#165、#396），且不含内部字样", () => {
    const h0 = page(O, "#/");
    ok(!h0.includes("计划维护"), "没在维护也写了");
    ok(!h0.includes("#157") && !h0.includes("TX 的看门狗") && !h0.includes("到 TX 公网入口"), "不应包含内部字样 #157 或 TX");
    // OV 默认有 hostcheck 告警（warn 非空），应自动展开；清空 warn 与 err 后默认折叠
    has(h0, '<details class="dfold svc-fold" open>', "有告警时宿主机体检卡应自动展开");
    const S0 = JSON.parse(JSON.stringify(OV)); S0.hostcheck.warn = {}; S0.hostcheck.err = {}; S0.hostcheck.maint = null;
    const hc = page(ovCtx(S0, RR), "#/");
    has(hc, '<details class="dfold svc-fold">', "正常无告警无维护时应默认折叠");
    ok(!hc.includes('<details class="dfold svc-fold" open>'), "正常无告警无维护时不应默认展开");
    // 计划维护中自动展开，且不含 TX 与 labmon server maint off
    const S = JSON.parse(JSON.stringify(S0)); S.hostcheck.maint = NOW + 1800;
    const h = page(ovCtx(S, RR), "#/");
    has(h, '<details class="dfold svc-fold" open>', "计划维护中应自动展开");
    has(h, `<div class="svc-m sm">计划维护到 ${run(O, `tsNear(${NOW + 1800})`)}：期间暂停体检提醒与外部探活告警`);
    ok(!h.includes("labmon server maint off"), "维护提示不应暴露裸 CLI");
    S.hostcheck.maint = NOW - 60; ok(!page(ovCtx(S, RR), "#/").includes("计划维护"), "到期了还写");
  });
  t("overview", "备用（服务租约 #163）：各页顶上一条横幅，写 lease.text 给的那句；是主、没跑过租约都不出", () => {
    ok(!page(O, "#/").includes("<b>备用</b>"), "是主也出了横幅"); ok(!page(ovCtx(OVS, RR), "#/").includes("<b>备用</b>"), "没跑过租约也出了横幅");
    const S = JSON.parse(JSON.stringify(OV));
    S.server = {role: "standby", id: "mac-1", holder: "dashboard-host-1", say: "这台看板服务是备用：主是 dashboard-host-1"};
    for (const r of ["#/", "#/host/srv-a", "#/hosts/scm", "#/log"]) has(page(ovCtx(S, RR), r), '<div class="lanbar"><b>备用</b><span>这台看板服务是备用：主是 dashboard-host-1</span></div>', r);
    const e = page(ovCtx(OVE, RRE), "#/"); clean(e, "evil 横幅"); has(e, "<b>备用</b><span>主是 " + BADESC);
  });
  t("overview", "「看板服务」小卡：恶意字符串都转义", () => {
    const h = page(ovCtx(OVE, RRE), "#/"); clean(h, "evil #/"); has(h, "机" + BADESC); has(h, "隧道" + BADESC); has(h, "错" + BADESC);
    has(h, '<span class="badge b-mute">备用</span>');
  });
  t("overview", "顶栏：更新时刻 = tsMD + tsHM 两段（窄屏只留时分）", () => {
    const top = el(O, "top").innerHTML;
    has(top, `<span class="dsk">${run(O, `tsMD(${NOW})`)} </span>${run(O, `tsHM(${NOW})`)}<span class="dsk"> 更新</span>`);
  });
  t("overview", "等待表：排位、屏障、预计开始；排不上的写原因、被指令挡住的不推演", () => {
    const h = page(O, "#/");
    has(h, `#1 <span class="badge b-warn">屏障</span>`, "alpha_train_s2");
    has(h, `<td class="sm nw num" data-label="预计开跑" >${run(O, `ts(${NOW + 3 * H})`)}</td>`, "预计开跑");
    has(h, 'data-tip="排期超出推演窗：推演到 7 天后还没轮到"', "beta_eval_s1");
    has(h, 'data-tip="被临时指令挡住的不推演"', "beta_eval_s2");
    has(h, "被旧 gpu_queue 占着", "队列受阻");
    const w = run(O, `(() => { const h = D.hosts[0]; const ws = h.status.waiting.map(w => ({...w, h})); return [rankTip(ws[1], ws), rankTip(ws[2], ws), rankTip(ws[3], ws), rankTip({...ws[2], since: null}, ws), rankTip(ws[4], ws)]; })()`);
    has(w[0], "成了屏障，这个在它放行前跑不完，让它先", "alpha_train_s3 的排位解释"); has(w[0], "是同一项目、先来的");
    has(w[1], "排第 3"); has(w[2], "被临时指令挡住，不参与排队"); has(w[3], "已等 —"); has(w[4], "依赖还没满足，不参与排队");
    has(h, "等的 beta_prep 跑失败了", "等待表写依赖原因");
    ok(!leak(w.join("\n")), "rankTip 漏 NaN/undefined");
    // 非预约机不陪等、机主优先排位以及等待表动态文本 XSS 转义
    const sv = run(O, `(() => { const h = D.hosts[0];
      const w_nh = {project: "proj-a", name: "big_sh", h, since: D.generated - 5 * 3600, why: "显存不够；已由主机 srv-01 预约排空，本机不陪等",
        pos: {n: 1, puse: 12.0, focus: false, ratio: 12.0, barrier: false, hold_host: "srv-01"}};
      const w_own = {project: "proj-a", name: "own_j", h, since: D.generated - 60, why: "显存不够",
        pos: {n: 1, puse: 20.0, owner_prio: true, focus: false, ratio: 20.0, barrier: false}};
      const w_gst = {project: "proj-b", name: "gst_wait", h, since: D.generated - 5 * 3600, why: "显存不够",
        pos: {n: 2, puse: 1.0, focus: false, ratio: 1.0, barrier: false}};
      const w_xss = {project: "proj-b", name: "ram_xss", h, since: D.generated - 3600, code: "ram_est", state: "ram",
        why: ${JSON.stringify(BAD)}, pos: {n: 2, puse: 12.0, focus: false, ratio: 12.0, barrier: false, hold_host: ${JSON.stringify(BAD)}}};
      return [rankTip(w_nh, [w_nh]), rankTip(w_gst, [w_own, w_gst]), waitingTable([w_xss], false)]; })()`);
    has(sv[0], "已由主机 srv-01 预约排空，本机不陪等");
    ok(!sv[0].includes("成了屏障"), "非预约机不得误显示成了屏障");
    ok(!sv[0].includes("防饿死") && !sv[0].includes("排到最前"), "rankTip 不得残留防饿死文案");
    has(sv[1], "属于本机机主，个人共享机有空资源时机主优先放行");
    ok(!leak(sv[0] + sv[1]), "rankTip 漏 NaN/undefined");
    clean(sv[2], "waitingTable 动态字段 XSS 转义");
    has(sv[2], BADESC);
  });
  t("overview", "调度卡：规则一句话短，人行展独立平均等与竞争期衰减账面；权重、优先、暂停", () => {
    const hFold = run(O, "SCH_EXP.clear(); schedCard()"); clean(hFold, "调度卡（默认折叠）");
    ok(!hFold.includes("按份额轮流（") && !hFold.includes("按人轮流（"), "调度卡顶部不再铺放全员项目罗列");
    has(hFold, "优先："); has(hFold, "暂停中：");
    has(hFold, "竞争期 22.1 卡·时（24h 减半）", "#1151 人行应紧凑显示竞争期衰减账面");
    ok(!hFold.includes('colspan="2"'), "#1151 人行不应再用 colspan=2 吃掉平均等列");
    has(hFold, run(O, "dur(12.5 * 60)"), "#1151 折叠态人行应直接可见该成员加权平均等");
    has(hFold, 'data-help="sched"', "调度卡标题应保留 ? 问号微提示 helpTip(sched)");
    const hFoldChd = (hFold.match(/<div class="chd wrap">([\s\S]*?)<\/div>/) || [])[1] || "";
    ok(hFoldChd.includes("<b>公平份额与调度表</b>") && !hFoldChd.includes("data-tip="), "#1153/#1159 调度卡标题与副文不应再挂重复长悬停 data-tip");
    ok(!("how" in run(O, "schedRuleMeta(D.sched.projects)")), "#1159 schedRuleMeta 不应残留已废弃的 how 字段");
    has(hFold, 'aria-expanded="false" aria-label="展开 2 个项目">2 项<span', "#1120/#1134 管理员视角默认折叠且采用定宽展开按钮");
    const h = run(O, 'SCH_EXP.add("5a1c0e7d9b2f"); const out = schedCard(); SCH_EXP.clear(); out'); clean(h, "调度卡（展开）");
    has(h, `到 ${run(O, `tsNear(${NOW + 6 * H})`)}`, "优先到期");
    has(h, run(O, "dur(12.5 * 60)"), "平均等");
    // 权重（#143/#1151）：与管理抽屉同一个 schedW，调度表列头已有「权重」故传 compact 省略冗余前缀防挤出列宽；−、+ 在档间走，到头禁用
    has(h, '<td class="nw" data-label="权重"><span class="flag wcap wcap-c"', "调度卡的权重格该是紧凑胶囊"); has(h, 'data-sch="wd" data-p="proj-a"'); has(h, 'data-sch="wu" data-p="proj-b"');
    ok(!/data-sch="w"[ >]/.test(h), "调度卡的权重不该再是弹窗按钮");
    has(h, run(O, "schedW(D.sched.projects[0], {compact: true})"), "调度卡应复用同一个 schedW({compact: true})");
    ok(!/<td class="nw"[^>]*><span class="flag wcap wcap-c"[^>]*><span class="k">权重<\/span>/.test(h), "调度表权重格不应重复显示「权重」前缀");
    has(run(O, "schedW(D.sched.projects[0])"), ">权重</span>", "默认非紧凑态（抽屉/菜单）仍保留「权重」前缀");
    ok(run(O, "[wStep(2.5, -1), wStep(2.5, 1), wStep(1, -1), wStep(0.1, -1), wStep(1000, 1)].join()") === "2,3,0.75,,", run(O, "[wStep(2.5, -1), wStep(2.5, 1), wStep(1, -1)].join()"));
    const top = run(O, "schedW({id: 'x', w: 1000})"); ok(/data-sch="wu" data-p="x" aria-label="权重调高" disabled/.test(top) && !/data-sch="wd" data-p="x" aria-label="权重调低" disabled/.test(top), "到最高档时 + 该禁用、− 不禁用");
    run(O, `POP = null; SF = []; WTM = []; const _st = setTimeout; setTimeout = (f, ms) => { if (ms === W_DEBOUNCE_MS) { WTM.push(f); return WTM.length; } return _st(f, ms); };
      fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; schedAct("wd", "proj-b")`);
    ok(run(O, "POP") === null && run(O, "SF.length") === 0 && run(O, "WTM.length") === 1, "点 − 先防抖不立刻发请求");
    run(O, "WTM.pop()()");
    ok(run(O, "JSON.stringify(SF)") === JSON.stringify([["sched/weight", {project: "proj-b", weight: 1.5}]]), "防抖到期后发 POST：" + run(O, "JSON.stringify(SF)"));
    run(O, "SWB.clear(); WED = null");
  });
  t("overview", "#23 份额按人：几个人在用卡时调度卡按人分组、应得按人均分再按权重分，排位解释先比人；只有一人时照旧", () => {
    const r = run(O, `(() => { const S = D.sched, old = JSON.stringify(S.projects), h = D.hosts[0];
      Object.assign(S.projects[0], {person: "张三", pk: "k1", puse: 20.9}); Object.assign(S.projects[1], {person: null, pk: "k2", puse: 3.2});
      S.projects.push({id: "proj-c", person: "张三", pk: "k1", puse: 20.9, w: 1, use: 2.0, cards: 0, queued: 1, waiting: 0, wait_avg: null, wait_n: 0, focus: null, paused: null});
      const prev = {project: "proj-a", name: "a9", h, pos: {n: 1, puse: 0.5, focus: false, ratio: 1.0}, since: D.generated - 60, why: "放不下"};
      const x = {project: "proj-b", name: "b9", h, pos: {n: 2, puse: 1.0, focus: false, ratio: 0.5}, since: D.generated - 60, why: "放不下"};
      const out = [schedCard(), shareBar(S.projects[1]), shareBar(S.projects[0]), rankTip(x, [prev, x])];
      S.projects = JSON.parse(old); return out; })()`);
    clean(r[0], "按人的调度卡");
    ok(!r[0].includes("按人轮流（"), "调度卡顶部不再铺放按人轮流全员罗列");
    has(r[0], 'class="sch-pp"'); has(r[0], ">张三</b>"); has(r[0], ">其他人</b>", "普通用户看别人的项目没有主人名");
    has(r[0], "优先：", "优先状态保留极简提示");
    ok(r[0].indexOf(">其他人</b>") < r[0].indexOf(">张三</b>"), "人按近期用量合计从小到大排（与放行先后一致）");
    has(r[1], "—", "其他人名下仅 1 个活跃项目时 shareBar 应收起为 —");
    has(r[2], "/ 50%", "张三名下 2 个同权重活跃项目，proj-a 本人内应得 50%（1 ÷ 2）");
    has(tips(r[2]), "本人内应得 50%"); ok(tips(r[0]).includes("份额按人算"), "ⓘ 说明份额按人算");
    has(r[3], "先比人：其他人名下几个项目的竞争期用量合计 1.0 卡·时"); has(r[3], "这人近期用得更少（0.5 < 1.0 卡·时）");
    // #797/#832：人层竞争期份额（cuse_sum + 竞争期活跃分母）与小样本降噪、独用免记账、项目层本人内部分配
    const pb = run(O, `(() => { const S = D.sched, old = JSON.stringify(S);
      S.use_sum = 154.0; S.cuse_sum = 4.0; S.contended = true;
      S.projects = [
        {...S.projects[0], id: "proj-a", person: "张三", pk: "k1", puse: 2.0, pw: 1, w: 1, use: 102.0, cards: 1, queued: 0, waiting: 0},
        {...S.projects[1], id: "proj-b", person: "李四", pk: "k2", puse: 2.0, pw: 1, w: 1, use: 2.0, cards: 1, queued: 0, waiting: 0},
        {...S.projects[1], id: "proj-solo", person: "王五", pk: "k3", puse: 0.0, pw: 1, w: 1, use: 50.0, cards: 0, queued: 0, waiting: 0},
      ];
      const pA = personBar([S.projects[0]]), pSolo = personBar([S.projects[2]]);
      // 小样本（cuse_sum < 2 卡·时）降噪
      S.cuse_sum = 0.52; S.projects[0].puse = 0.5; S.projects[1].puse = 0.02;
      const pSmall = personBar([S.projects[0]]);
      // 无竞争（cuse_sum == 0, contended = false）显式提示独用免记账
      S.cuse_sum = 0; S.contended = false; S.projects[0].puse = 0; S.projects[1].puse = 0;
      const pZero = personBar([S.projects[0]]);
      Object.assign(S, JSON.parse(old)); return [pA, pSolo, pSmall, pZero]; })()`);
    has(pb[0], "50% ", "人层占比应按竞争期 cuse_sum=4.0 计算（2/4=50%），不被独用全量 104 压扁");
    has(pb[0], "/ 50%", "曾独用但无竞争期用量的王五不应稀释张三/李四的竞争期应得（仍为 50% 而非 33%）");
    has(tips(pb[0]), "竞争期用量合计 2.0 / 4.0 卡·时");
    has(pb[1], "未参与竞争（独用免记账）", "仅独用未参与竞争的人行不画空条");
    has(pb[2], "刚进入竞争 · 0.5 / 0.5 卡·时", "cuse_sum < 2 卡·时应降噪为中性文字而非夸张百分比条");
    ok(!pb[2].includes('class="due"'), "小样本降噪态不应画进度条");
    has(pb[3], "暂无竞争（独用免记账）", "cuse_sum == 0 时应显示暂无竞争（独用免记账）");
    ok(!pb[3].includes('class="due"'), "无竞争态不应画 0% / 50% 空条");
    ok(!leak(r.join("\n")), "按人的调度卡漏 NaN/undefined");
    const one = run(O, "SCH_EXP.clear(); schedCard()"); ok(!one.includes("按份额轮流（"), "调度卡顶部不铺放全员罗列"); has(one, "sch-pp", "#1120 管理员视角即使仅 1 人有归属项目也按人分组默认折叠");
    const oneUsr = run(accCtx(OV, {...ADMIN_ME, admin: false, own: ["proj-a", "proj-b"]}), "schedCard()");
    ok(!oneUsr.includes("sch-pp"), "普通用户只有自己 1 组时不分组");
    // #1159：调度卡仅保留 ? 问号微提示（data-help="sched"），不再在标题/副文上重复挂长悬停黑框
    const sc = run(O, "schedCard()");
    const scChd = (sc.match(/<div class="chd wrap">([\s\S]*?)<\/div>/) || [])[1] || "";
    has(scChd, 'data-help="sched"', "schedCard 应保留 data-help=sched");
    ok(scChd.includes("<b>公平份额与调度表</b>") && !scChd.includes("data-tip="), "schedCard 标题与 flagSummary 不应带 data-tip");
  });
  t("overview", "#645/#789 管理员总览「项目与调度」融合卡只列本人项目（与普通用户 #441 同口径），应得照旧按全站人数；算力池页的调度卡仍列全部、能改他人权重", () => {
    const snap = clone(OV);
    snap.sched.projects[0].person = "ME";
    snap.sched.projects[1].person = "ME";
    snap.sched.projects.push({id: "proj-x", person: "bob", pk: "kb", puse: 9.0, pw: 1, w: 3, use: 9.0, cards: 2, queued: 1, waiting: 1, wait_avg: null, wait_n: 0, focus: null, paused: null});
    snap.sched.use_sum += 9.0;
    const A = accCtx(snap, ADMIN_ME);
    const home = page(A, "#/"); clean(home, "管理员总览");
    const card = run(A, "projectsSchedCard()");
    has(card, 'href="#/p/proj-a"'); has(card, 'data-popmenu="proj-sched" data-id="proj-b"', "本人项目常态行收敛为调度菜单");
    const bMenu = run(A, '(() => { const old = POP; POP = {k: "menu:proj-sched", id: "proj-b"}; const s = projectsSchedCard(); POP = old; return s; })()');
    has(bMenu, 'data-sch="wpop" data-p="proj-b"', "调度菜单内保留改权重入口");
    has(card, "×2", "非默认权重保留为行徽标");
    ok(!card.includes("proj-x") && !card.includes("bob"), "管理员总览项目与调度融合卡不该出现他人项目或人名：" + card);
    ok(!home.includes('data-p="proj-x"') && !/<b>bob<\/b>/.test(home), "总览页面上不该有他人项目的调度行");
    has(card, 'href="#/pool">全部项目 →</a>', "藏了他人项目时给出去算力池页的入口");
    has(card, 'data-help="sched"', "#1159 projectsSchedCard 应保留 data-help=sched");
    ok(/<span class="sm mut prow-rule">/.test(card) && !/<span class="sm mut prow-rule"[^>]*data-tip=/.test(card), "#1159 projectsSchedCard 的 prow-rule 不应再带重复长悬停 data-tip");
    has(card, "我的竞争期份额", "多人活跃时管理员总览项目与调度融合卡顶部应紧凑露出我的竞争期份额");
    has(tips(run(A, "shareBar(D.sched.projects[0])")), "本人内应得 33%", "项目层 shareBar 应按本人名下多项目内部分配（1 ÷ 3）");
    has(tips(run(A, "personBar([D.sched.projects[0]])")), "竞争期活跃的 2 人各应得 50%", "人层 personBar 应按竞争期活跃两人算 50%");
    ok(run(A, "D.sched.projects.length") === 3, "快照里的调度数据不能被裁剪");
    const pool = run(A, "schedCard()"); clean(pool, "管理员全量调度表");
    has(pool, ">bob</b>", "sched.projects.person 已是展示名，绝不二次按登录账号映射");
    has(pool, 'aria-expanded="false" aria-label="展开 1 个项目">1 项<span', "管理员调度卡默认折叠各人名下子项目");
    ok(!pool.includes('data-sch="wu" data-p="proj-x"'), "未展开成员行前不应平铺子项目权重控制");
    run(A, 'schedGrpToggle("kb")');
    const poolExp = run(A, "schedCard()"); clean(poolExp, "展开 bob 子项目后");
    has(poolExp, 'data-sch="wu" data-p="proj-x"', "展开成员行后全量调度卡仍能改他人项目的权重");
    run(A, 'SCH_EXP.clear()');
    ok(!run(accCtx(OV, ADMIN_ME), "projectsSchedCard()").includes("全部项目 →</a>"), "没藏项目时不写入口");
    // #832：真实 /api/me 字段为 fleet_person（无 person）：管理员总览含排在前面的历史无主项目（归属另一默认管理员人员）时，
    // mySchedGroup 必须严格按 ME.fleet_person 匹配本人组，绝不冒用首组；无匹配本人项目时不渲染错误的「我的竞争期份额」
    const snapMix = clone(OV);
    snapMix.projects = [
      {...OV.projects[0], id: "proj-legacy", title: "历史无主", owner: null},
      {...OV.projects[1], id: "proj-mine", title: "管理员本人", owner: "boss"},
    ];
    snapMix.sched = {
      ...OV.sched, use_sum: 20.0, cuse_sum: 20.0, contended: true, people_n: 2, cpeople_n: 2, cpeople_w: 3.0,
      projects: [
        {...OV.sched.projects[0], id: "proj-legacy", person: "LEGACY_ADMIN", pk: "k-leg", puse: 16.0, pw: 1, w: 1, use: 16.0, cards: 1},
        {...OV.sched.projects[1], id: "proj-mine", person: "ME", pk: "k-me", puse: 4.0, pw: 2, w: 1, use: 4.0, cards: 1},
      ],
    };
    const A2 = accCtx(snapMix, ADMIN_ME);
    const cardMix = run(A2, "projectsSchedCard()");
    has(cardMix, "我的竞争期份额", "匹配到 ME.fleet_person 组时应展示本人竞争期份额");
    has(cardMix, "20% ", "应取 ME(4/20=20%) 而非首组 LEGACY_ADMIN(16/20=80%)");
    has(cardMix, "/ 67%", "应取 ME 权重 2/(1+2)=67% 而非首组 33%");
    ok(!cardMix.includes("80% "), "绝不能冒用排在前面的历史无主项目组份额");
    const snapNoMe = clone(snapMix);
    snapNoMe.projects = [snapMix.projects[0]];
    snapNoMe.sched.projects = [snapMix.sched.projects[0]];
    const A3 = accCtx(snapNoMe, ADMIN_ME);
    ok(!run(A3, "projectsSchedCard()").includes("我的竞争期份额"), "管理员名下无匹配 fleet_person 的项目时，不应冒用历史无主项目组展示我的竞争期份额");
  });
  t("overview", "#23 人的用量合计取看板按完整用量算的 puse（含已归档、卡上不列的项目），不只加卡上列着的几行", () => {
    const r = run(O, `(() => { const S = D.sched, old = JSON.stringify(S), save = JSON.stringify(S.projects);
      Object.assign(S.projects[0], {person: "张三", pk: "k1", puse: 22.1}); Object.assign(S.projects[1], {person: "李四", pk: "k2", puse: 33.2});   // 李四已归档的项目还有 30 卡·时
      S.use_sum = 52.1; S.cuse_sum = 52.1;
      const out = [schedCard(), personBar([S.projects[1]])]; S.projects = JSON.parse(save); Object.assign(D, {sched: JSON.parse(old)}); return out; })()`);
    clean(r[0], "按人的调度卡（含已归档用量）");
    ok(r[0].indexOf(">张三</b>") > 0 && r[0].indexOf(">张三</b>") < r[0].indexOf(">李四</b>"), "李四名下合计更多（含已归档的），排在张三后面，与 worker 放行先后一致");
    has(r[0], "竞争期 33.2 卡·时（24h 减半）", "人那一行写完整的竞争期衰减合计");
    has(r[1], "64% <span", "占比的分母是所有项目的用量和（use_sum）");
    ok(!leak(r.join("\n")), "漏 NaN/undefined");
  });
  t("overview", "#96 调度卡的暂停与恢复：项目级的（所有主机）按钮撤它，只在几台单独下的徽标写主机与带 --host 的撤销命令", () => {
    const h = run(O, 'POP = null; SCH_EXP.add("5a1c0e7d9b2f"); schedCard()'); clean(h, "调度卡");
    has(h, `data-sch="uf" data-p="proj-a"`, "proj-a 项目级优先：撤销优先"); has(h, `data-sch="p" data-p="proj-a"`, "proj-a 没暂停：暂停按钮");
    has(h, `data-sch="f" data-p="proj-b"`); has(h, `data-sch="p" data-p="proj-b"`, "只在 srv-a 单独暂停的：按钮仍是项目级的暂停");
    has(h, "暂停中（部分主机）"); has(tips(h), "主机页的「临时指令」撤销"); ok(!tips(h).includes("labmon resume"), "调度卡悬停不应暴露裸 CLI"); has(h, `（只在 ${run(O, "hostShort(D.hosts[0])")}）`, "规则一句写只在哪台");
    ok(!tips(h).includes("[sched."), "调度卡说明不应暴露 [sched.*] 配置节名");
    const g = run(O, "(() => { const p1 = D.sched.projects[1].paused; D.sched.projects[1].paused = {until: null, hosts: null}; const r = schedCard(); D.sched.projects[1].paused = p1; return r; })()");
    has(g, `data-sch="ur" data-p="proj-b"`, "项目级暂停：恢复按钮"); ok(!g.includes("部分主机"), "项目级的不该写部分主机"); has(tips(g), "无期限，所有主机（含之后加入的）");
    run(O, "SCH_EXP.clear()");
    run(O, `POP = null; schedAct("p", "proj-a")`); ok(run(O, "POP.k") === "sp" && run(O, "POP.until") === "" && run(O, "POP.wpreset") === 0, "暂停的弹窗默认简洁模式且无期限选中");
    const pp0 = run(O, "schedCard()"); has(pp0, 'data-wq="custom"', "暂停弹窗简洁模式提供自定义时刻入口"); ok(!pp0.includes(`id="schp"`), "未点自定义时刻时不展开原生日期控件"); ok(!pp0.includes("labmon pause"), "暂停弹窗不应再写裸 CLI"); clean(pp0, "暂停弹窗简洁模式");
    run(O, `whenTap({wq: "custom"})`);
    const pp = run(O, "schedCard()"); has(pp, `id="schp"`, "点自定义时刻后展开原生控件"); clean(pp, "暂停弹窗展开自定义");
    run(O, `SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; whenTap({wq: "clr"}); schedAct("pgo", "proj-a")`);
    ok(JSON.stringify(run(O, "SF")) === JSON.stringify([["sched/pause", {project: "proj-a", until: null}]]), JSON.stringify(run(O, "SF")));
    run(O, `POP = null; SF = []; schedAct("ur", "proj-b"); schedAct("urgo", "proj-b")`);
    ok(JSON.stringify(run(O, "SF")) === JSON.stringify([["sched/resume", {project: "proj-b"}]]), JSON.stringify(run(O, "SF")));
    run(O, "POP = null");
    // 临时指令表：项目级的主机写“全部”、引导到调度卡撤销；单机 pause/drain 对管理员给撤销按钮（#241、#396，不暴露裸 CLI）；总览各主机合起来时项目级的只列一次
    const ot = run(O, `ovrTable([{kind: "focus", target: "proj-a", global: true, h: D.hosts[0]}, {kind: "pause", target: "proj-b", h: D.hosts[0]}], true)`);
    has(ot, `<td class="nw" data-label="主机">全部</td>`); has(ot, "可在调度卡撤销"); ok(!ot.includes("labmon unfocus") && !ot.includes("labmon resume"), "临时指令表不应暴露裸 CLI"); has(ot, 'data-ovr="open" data-kind="pause" data-host="srv-a" data-target="proj-b"');
    const dt = run(O, `ovrTable([{kind: "drain", target: null, h: D.hosts[0]}], false)`);
    has(dt, 'data-ovr="open" data-kind="drain" data-host="srv-a" data-target=""', "drain 的撤销按钮"); ok(!dt.includes("labmon undrain"), "drain 撤销按钮悬停不应暴露裸 CLI");
    // 外租短租机自动租期截止（#421）：显示「租期截止」与「随主机租期自动生效」，不误显“取消预备”
    const lt = run(O, `ovrTable([{kind: "deadline", target: "lease", at: ${NOW + 3600}, until: null, h: D.hosts[0]}], true)`);
    has(lt, "租期截止", "外租机租期截止文案"); has(lt, "随主机租期自动生效", "外租机租期截止撤销列说明");
    has(lt, `截止 ${run(O, `tsNear(${NOW + 3600})`)}`, "外租机租期截止时刻"); ok(!lt.includes("取消预备"), "外租机租期截止不应显示取消预备");
    // 单机 focus 对管理员同样给出 GUI 撤销按钮（经 POST api/override/unfocus）
    const ft = run(O, `ovrTable([{kind: "focus", target: "proj-b", h: D.hosts[0]}], false)`);
    has(ft, 'data-ovr="open" data-kind="focus" data-host="srv-a" data-target="proj-b"', "单机 focus 应对管理员提供撤销按钮");
    run(O, `POP = null; SF = []; fetch = (u, o) => { SF.push([u, JSON.parse(o.body)]); return new Promise(() => {}); }; ovrUndoAct("open", {kind: "focus", host: "srv-a", target: "proj-b"}); ovrUndoAct("go", {kind: "focus", host: "srv-a", target: "proj-b"})`);
    ok(JSON.stringify(run(O, "SF")) === JSON.stringify([["api/override/unfocus", {target: "proj-b", hosts: ["srv-a"]}]]), "单机 focus 撤销应调用 api/override/unfocus：" + JSON.stringify(run(O, "SF")));
    run(O, "POP = null");
    has(run(O, `(() => { ST.set("cardOpen", {"rec:home": true}); ST.set("recTab", {home: "ovr"}); const r = home({hidden: []}); ST.set("cardOpen", {}); return r; })()`), `临时指令<span class="mut">4 条</span>`, "项目级的只列一次");
  });
  t("overview", "记录：按天分组只写时分，片段写月-日 时分；平台操作合成一事；同类合并 ×N", () => {
    const h = page(O, "#/log");
    const last = RR[0].t;                  // 最新一条在 NOW - 60：快照在 0 点后一分钟内生成时它是昨天的，标题不带“今天”
    has(h, `${new Date(last * 1000).toDateString() === new Date(NOW * 1000).toDateString() ? "今天 · " : ""}${run(O, `tsMD(${last})`)} 周`, "日期标题");
    ok(!/class="rr-tm">\d\d-\d\d /.test(h), "记录页的行写了月-日");
    has(h, `class="rr-tm">${run(O, `tsHM(${NOW - 60})`)}</span>`);
    has(h, "续租", "合成事"); has(h, `<span class="badge b-`, "合成事的结果");
    const frag = run(O, "recSlice({}, 20)"); has(frag, `class="rr-tm">${run(O, `ts(${NOW - 60})`)}</span>`, "片段");
    has(frag, 'href="#/log"', "链到记录页"); has(run(O, "recSlice({host: 'srv-a'}, 40)"), 'href="#/log?host=srv-a"');
    has(h, "worker 新加的事件", "未知种类照样列出");
  });
  // #605：总览任务卡的行数上限。srv-a 再加 12 条普通等待、40 个在跑；告警行（缺文件、依赖失败、因 CPU 被挡）与展开着的照列
  t("overview", "总览任务卡：等待表每台先列前 3 条、在跑超 30 行折起，告警行照列，展开不丢行，主机页不折（#605）", () => {
    const S = clone(OV), a = S.hosts.find(h => h.id === "srv-a"), w0 = a.status.waiting.find(w => w.name), r0 = a.status.running[0];
    a.status.waiting.push(...Array.from({length: 12}, (_, i) => ({...w0, name: `extra_w${i}`, miss: false, dep: null, cpu_wait: null, pos: {n: 20 + i}})));
    a.status.running.push(...Array.from({length: 40}, (_, i) => ({...r0, name: `extra_r${i}`, pid: 9000 + i, excl: null, use: {...r0.use, with_gpu: []}})));
    const named = h => (h.status.waiting || []).filter(w => w.name), pin = w => !!(w.miss || (w.dep && w.dep !== "wait") || w.cpu_wait);
    const C = ovCtx(S, RR, "#/");
    run(C, 'OPEN.clear(); CO = {}; const g0 = ST.get, s0 = ST.set; ST.get = (k, d) => k === "cardOpen" ? CO : g0(k, d); ST.set = (k, v) => k === "cardOpen" ? (CO = v) : s0(k, v)');   // ovCtx 把 cardOpen 钉死了：换成可写的
    const v = () => el(C, "view").innerHTML, rows = (h, id) => (h.match(new RegExp(`data-mk="w:${id}\\|`, "g")) || []).length;
    let h = page(C, "#/");
    for (const x of S.hosts) {
      const all = named(x), want = all.filter((w, i) => i < 3 || pin(w)).length, shown = rows(h, x.id);
      const fold = all.length - want >= 2;
      ok(shown === (fold ? want : all.length), `${x.id}：应列 ${fold ? want : all.length} 条，实列 ${shown}`);
      if (fold) has(h, `${run(C, `hostShort(D.hosts.find(h => h.id === "${x.id}"))`)} 还有 ${all.length - want} 条`, `${x.id} 的折叠行`);
    }
    for (const w of named(a).filter(pin)) has(h, w.name, "告警行照列");
    const jobsN = S.hosts.reduce((n, x) => n + (x.status.running || []).length + (x.status.external || []).length, 0);
    ok((h.match(/<tr class="link job/g) || []).length <= 30 + 3 && /在跑的还有 \d+ 条/.test(h), `在跑表应折到 30 行左右：${(h.match(/<tr class="link job/g) || []).length} / ${jobsN}`);
    ok(h.length < 300 * 1024, `总览 HTML 应在 300 KB 内：${Math.round(h.length / 1024)} KB`);
    clickOn(C, "[data-tkopen]", {tkopen: "w:srv-a"});
    ok(rows(v(), "srv-a") === named(a).length && /data-tkopen="w:srv-a"[^>]*>收起/.test(v()), `展开后 srv-a 的 ${named(a).length} 条应都在：${rows(v(), "srv-a")}`);
    clickOn(C, "[data-tkopen]", {tkopen: "run"});
    const mine = S.hosts.flatMap(x => [...(x.status.running || []), ...(x.status.external || [])]).filter(j => j.project && !j.other).length;
    ok((v().match(/<tr class="link job/g) || []).length === mine && !/在跑的还有/.test(v()), `展开在跑表后 ${mine} 行应都列出：${(v().match(/<tr class="link job/g) || []).length}`);
    clickOn(C, "[data-tkopen]", {tkopen: "w:srv-a"});
    ok(rows(v(), "srv-a") < named(a).length, "再点收起");
    const hp = page(C, "#/host/srv-a");
    ok(rows(hp, "srv-a") === named(a).length && !hp.includes("tkmore"), "主机页是完整明细，不折");
    // 原快照的 srv-a：折起来只能藏 1 条，不折；记着展开也不该出「收起」
    const C2 = ovCtx(clone(OV), RR, "#/"), a2 = OV.hosts.find(h => h.id === "srv-a");
    ok(named(a2).length > 4 && named(a2).length - named(a2).filter((w, i) => i < 3 || pin(w)).length < 2, "前提：原快照 srv-a 只多出 1 条");
    run(C2, 'ST.get = (k, d) => k === "cardOpen" ? {"tk:w:srv-a": true} : d');
    ok(!page(C2, "#/").includes('data-mk="tm:w:srv-a"'), "只多一条时展开着也不该有折叠行");
  });
  // #604：翻得深时每轮刷新不重拼整张表。DOM 桩里没有真 DOM：给 #lglist 一个只认按天块的假容器，morphHtml、template 换成计数的，看 logSync 动了哪些块
  t("overview", "记录页：来了新的一轮只动最前那天，加载更早只接末尾，别的刷新不动列表（#604）", () => {
    const L = ovCtx(clone(OV), RR, "#/log");
    const row = (k, msg) => ({t: noon - 120 - k * 400, kind: "queue", msg: msg || `第 ${k} 条`, host: k % 3 ? "srv-a" : "srv-b"});
    const rows = Array.from({length: 1000}, (_, k) => row(k)), days = rs => new Set(rs.map(e => new Date(e.t * 1000).toDateString())).size;
    const W = {morph: [], mk: 0, rm: 0, ins: 0, inner: 0}, reset = () => Object.assign(W, {morph: [], mk: 0, rm: 0, ins: 0, inner: 0});
    class Blk {
      constructor(mk) { this.mk = mk; this.parent = null; }
      getAttribute(k) { return k === "data-mk" ? this.mk : null; }
      get nextElementSibling() { const p = this.parent; return p ? p.kids[p.kids.indexOf(this) + 1] || null : null; }
      remove() { W.rm++; this.parent.kids.splice(this.parent.kids.indexOf(this), 1); this.parent = null; }
    }
    const parse = h => [...h.matchAll(/<section class="lgblk" data-mk="([^"]*)">/g)].map(m => new Blk(m[1]));
    const box = {kids: [], get children() { return this.kids; }, get firstElementChild() { return this.kids[0] || null; },
      set innerHTML(h) { W.inner++; this.kids = parse(h); this.kids.forEach(k => { k.parent = this; }); },
      insertBefore(n, ref) { W.ins++; if (n.parent) n.parent.kids.splice(n.parent.kids.indexOf(n), 1); n.parent = this; this.kids.splice(ref ? this.kids.indexOf(ref) : this.kids.length, 0, n); return n; }};
    Object.assign(L, {__box: box, __W: W, __parse: parse});
    run(L, `MORPH_OK = true; LOG = {key: "", rows: ${JSON.stringify(rows)}, cats: {queue: 1000}, gen: D.generated, more: true};
      const gid = document.getElementById; document.getElementById = id => id === "lglist" ? __box : gid(id);
      const ce = document.createElement; document.createElement = tag => tag === "template" ? {set innerHTML(h) { __W.mk++; this.content = {firstElementChild: __parse(h)[0]}; }} : ce(tag);
      morphHtml = (el, h) => { if (el.mk) __W.morph.push(el.mk); }`);
    run(L, "render(true)");
    const n0 = days(rows), first = [...box.kids];
    ok(W.inner === 1 && box.kids.length === n0 && n0 >= 4, `首屏应一次写进 ${n0} 天：写 ${W.inner} 次、${box.kids.length} 块`);
    reset(); run(L, "render(false); render('keep'); render(false)");
    ok(!W.morph.length && !W.mk && !W.ins && !W.rm && !W.inner, "数据没变的刷新不该动列表：" + JSON.stringify(W));
    reset(); run(L, `LOG.rows = [${JSON.stringify([-3, -2, -1].map(k => row(k / 10, "新来的 " + k)))}, ...LOG.rows].flat(); render(false)`);
    ok(W.morph.length === 1 && W.morph[0] === first[0].mk && !W.mk && !W.ins && !W.rm && !W.inner, "来了 3 条只该局部更新最前那天：" + JSON.stringify(W));
    ok(box.kids.every((b, i) => b === first[i]), "别的天应原样留着");
    const older = Array.from({length: 400}, (_, k) => row(1000 + k)), add = days([...rows, ...older]) - n0;
    reset(); run(L, `LOG.rows = [...LOG.rows, ...${JSON.stringify(older)}]; render(false)`);
    ok(W.morph.length <= 1 && W.mk === add && W.ins === add && !W.rm && !W.inner && add >= 1, `加载更早只接末尾 ${add} 天（最后那天可能续上）：` + JSON.stringify(W));
    ok(first.slice(0, -1).every((b, i) => box.kids[i] === b), "前面的天应原样留着");
    reset(); run(L, `REXP.add(rowKey(LOG.rows[600])); render("keep")`);
    ok(W.morph.length === 1 && W.morph[0] === run(L, `"d:" + new Date(LOG.rows[600].t * 1000).toDateString()`), "展开一条只该动它那天：" + JSON.stringify(W));
    reset(); run(L, `D.hosts[0].label = "改名了"; render(false)`);
    ok(W.morph.length === box.kids.length, "服务器改名后各天都该更新：" + JSON.stringify(W));
  });
  t("overview", "记录页：按天块的 content-visibility 包含不困住处置浮窗，开着浮窗的那天解除（#604 审查）", () => {
    // content-visibility: auto 带布局与绘制包含：浮窗（.pop，窄屏 position: fixed）会被这天裁掉、定位参照变成这块
    ok(/\.lgblk\s*\{[^}]*content-visibility:\s*auto/.test(ovHtml), "按天块应有 content-visibility: auto");
    ok(/\.lgblk:has\(\.pop\)\s*\{\s*content-visibility:\s*visible;?\s*\}/.test(ovHtml), "开着浮窗的那天应解除包含（.lgblk:has(.pop)）");
    const adm = ovCtx(OV, [{kind: "report", report_id: "R-x", reporter: "amy", host: "srv-a", t: NOW - 5, msg: "R-x · 现象"}], "#/log");
    run(adm, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}; LOG = {key: "", rows: [{kind: "report", report_id: "R-x", reporter: "amy", host: "srv-a", t: ' + (NOW - 5) + ', msg: "R-x · 现象"}], gen: D.generated}; popToggle("rtriage", "R-x", {draft: {status: "accepted"}}); render(false)');
    ok(/<section class="lgblk"[^>]*>(?:(?!<\/section>)[\s\S])*class="pop[ "]/.test(el(adm, "view").innerHTML), "处置浮窗应在它那天的块里（由上面的样式解除包含）");
  });
  t("overview", "问题报告可在记录页逐条查看，现象和多行证据转义，分类徽标、处置回执与管理员弹窗隔离正确", () => {
    const evidence = "<img src=x>\n第二行";
    const rows = [
      {kind: "report", report_id: "R-a", reporter: "amy", report_kind: "bug", host: "srv-a", project: "proj-a",
       t: noon, occurred: noon - H, msg: "R-a · reporter：<script>", detail: evidence,
       triage: {status: "accepted", issue: 379, note: "已采纳 <b>ok</b>", by: "boss", t: noon - 30}},
      {kind: "report", report_id: "R-b", reporter: "amy", host: "srv-a", project: "proj-a",
       t: noon - 1, occurred: noon - H, msg: "R-b · reporter：<script>", detail: evidence},
      {kind: "report", report_id: "R-c", reporter: "amy", report_kind: "idea", project: "proj-a",
       t: noon - 2, msg: "R-c · reporter：改进建议", detail: "建议内容",
       triage: {status: "need_info", note: "请补充日志", by: "boss", t: noon - 10}},
      {kind: "report", report_id: "R-d", reporter: "amy", project: "proj-a", t: noon - 3, msg: "R-d · reporter：已上线的修复",
       triage: {status: "deployed", issue: 380, note: "修复已随部署上线", by: "boss", t: noon - 5}},
      {kind: "report", report_id: "R-e", reporter: "amy", project: "proj-a", t: noon - 4, msg: "R-e · reporter：合并待上线",
       triage: {status: "fixed", issue: 381, by: "boss", t: noon - 6}},
      {kind: "report", report_id: "R-f", reporter: "amy", project: "proj-a", t: noon - 5, msg: "R-f · reporter：上线前的旧报告",
       triage: {status: "closed", by: "boss", t: noon - 7}},
    ];
    // 管理员视角：可见分类徽标、回执状态、单号、转义后说明、待处理，以及「处置 / 改处置」按钮与弹窗
    const adm = ovCtx(OV, rows);
    run(adm, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    const out = page(adm, "#/log?cat=report");
    has(out, "问题报告");
    has(out, "R-a · reporter：&lt;script&gt;");
    has(out, "R-b · reporter：&lt;script&gt;");
    has(out, "发生于 ");
    has(out, "&lt;img src=x&gt;\n第二行");
    ok(!out.includes(evidence), "证据必须转义");
    has(out, ">故障</span>", "bug 分类徽标");
    has(out, ">建议</span>", "idea 分类徽标");
    has(out, ">已采纳</span>", "accepted 回执徽标");
    has(out, "#379", "关联公开单号");
    has(out, "已采纳 &lt;b&gt;ok&lt;/b&gt;", "处置说明必须转义");
    ok(!out.includes("<b>ok</b>"), "处置说明未转义");
    has(out, ">待处理</span>", "历史无处置记录显示待处理");
    has(out, ">待补充</span>", "need_info 回执徽标");
    has(out, 'data-rtriage="open" data-rid="R-a">改处置</button>', "已处置显示改处置");
    has(out, 'data-rtriage="open" data-rid="R-b">处置</button>', "未处置显示处置");
    // 生命周期各状态（#657）：文字来自后端注入的唯一定义
    has(out, ">已部署</span>", "deployed 回执徽标");
    has(out, ">已修复</span>", "fixed 回执徽标");
    has(out, ">已完成</span>", "closed 回执徽标");
    has(out, "#380", "已部署的关联单号");
    run(adm, 'reportTriageAct("open", "R-a")');
    const popHtml = el(adm, "view").innerHTML;
    has(popHtml, "处置回执 · R-a", "管理员可打开处置弹窗");
    has(popHtml, 'data-rtriage="save" data-rid="R-a"', "弹窗含保存按钮");
    const rtOpts = [...popHtml.matchAll(/data-rtst="([a-z_]+)"/g)].map(m => m[1]).join(",");
    ok(rtOpts === "accepted,fixed,deployed,closed,duplicate,out_of_scope,wontfix,need_info", "处置状态按钮应按生命周期列全部 8 种：" + rtOpts);
    ok(!popHtml.includes('<select data-pop-field="status">'), "处置状态已改内联按钮组，不应残留原生 <select>");
    clickOn(adm, "[data-rtst]", {rtst: "wontfix"});
    ok(run(adm, 'POP?.draft?.status === "wontfix"'), "点击状态按钮应直接更新草稿状态");
    has(popHtml, "已修复、已部署随合并与部署自动推进", "弹窗说明自动推进的两种");
    // 全部记录中 report_triage 审计行与同 report_id 的原报告相邻时，不得合并为同一行导致分类/回执/改处置按钮丢失
    const mixed = [
      {kind: "report_triage", report_id: "R-a", reporter: "amy", status: "accepted", issue: 379, by: "boss",
       t: noon + 10, msg: "R-a · boss 标为已采纳（#379）"},
      rows[0],
    ];
    const admAll = ovCtx(OV, mixed);
    run(admAll, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    const allOut = page(admAll, "#/log");
    has(allOut, "R-a · boss 标为已采纳（#379）", "审计行照常显示");
    has(allOut, ">故障</span>", "原报告分类徽标未因相邻审计行被合并丢失");
    has(allOut, 'data-rtriage="open" data-rid="R-a">改处置</button>', "原报告改处置入口未因相邻审计行被合并丢失");
    // 普通用户视角：可见自己的报告分类与处置回执，但绝无「处置 / 改处置」入口
    const usr = ovCtx(OV, rows);
    run(usr, 'ME = {name: "amy", admin: false, write: true, ops: false, own: ["proj-a"], hosts: ["srv-a"], entry: "lan"}');
    const uout = page(usr, "#/log?cat=report");
    has(uout, ">故障</span>", "普通用户可见分类徽标");
    has(uout, ">已采纳</span>", "普通用户可见处置回执");
    has(uout, "#379", "普通用户可见关联单号");
    has(uout, ">待处理</span>", "普通用户可见待处理");
    ok(!uout.includes("data-rtriage="), "普通用户不得出现处置按钮");
  });
  t("overview", "#939 记录页默认关键动态、四主视图顶栏、分类/时间窗下拉与跨交错 wait 聚合", () => {
    const keyRows = [
      {t: NOW - 10, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"},
      {t: NOW - 20, kind: "dep", host: "srv-a", project: "proj-a", msg: "依赖死锁"},
    ];
    const ctx = ovCtx(OV, keyRows);
    run(ctx, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    const tabsHtml = run(ctx, 'LOG = {key: "", rows: ' + JSON.stringify(keyRows) + ', cats: {link: 1, queue: 1}, views: {key: 2, alerts: 2, ops: 0, report: 1, all: 52}, view: "key", gen: D.generated}; logTabs({})');
    has(tabsHtml, "关键动态", "顶栏含关键动态");
    has(tabsHtml, "异常与提醒", "顶栏含异常与提醒");
    has(tabsHtml, "运维与变更", "顶栏含运维与变更");
    has(tabsHtml, "问题报告", "顶栏含问题报告");
    has(tabsHtml, "全部原始", "顶栏含全部原始");
    ok((tabsHtml.match(/<a class="ftab/g) || []).length === 5, "顶栏包含 5 个一等主视图");
    const out = run(ctx, 'logPage({})');
    clean(out, "#939 默认关键动态");
    has(out, 'class="seg lgdays"', "工具栏应直接内联时间窗分段按钮");
    has(out, 'data-lg="days" data-v="1"', "时间窗分段含 24h");
    has(out, 'data-fmenu="lg:cat"', "工具栏直接展示单层分类筛选按钮");
    has(out, 'data-fmenu="lg:host"', "工具栏直接展示单层服务器筛选按钮");
    ok(!out.includes('id="lgfilt-panel"') && !out.includes("<select"), "记录页已取消二级筛选面板与原生 <select>");
    const outOpen = run(ctx, 'popToggle("menu:fm:lg:cat", "", {trigger: "fm-lg_cat"}); logPage({})');
    has(outOpen, 'data-fmpop="lg:cat"', "点击分类按钮一步展开单层选项浮层");
    has(outOpen, 'data-fmopt="lg:cat" data-fmval="link"', "浮层直接列可点击分类选项");
    run(ctx, 'popClose()');
    has(out, "已隐藏 50 条高频队列等待", "展示被过滤的高频等待数");
    has(out, 'data-lg="view" data-v="all"', "一键切换全部原始入口");
    const allOut = run(ctx, 'LOG.key = "view=all"; LOG.view = "all"; logPage({view: "all"})');
    has(allOut, 'data-lg="view" data-v="key"', "全部原始视图可一键回到关键动态");
    const grp = run(ctx, `recGroup([
      {t: ${noon - 10}, kind: "wait", host: "srv-a", project: "proj-a", msg: "等卡1"},
      {t: ${noon - 20}, kind: "wait", host: "srv-b", project: "proj-a", msg: "等卡2"},
      {t: ${noon - 30}, kind: "wait", host: "srv-a", project: "proj-a", msg: "等卡3"},
      {t: ${noon - 40}, kind: "dep", host: "srv-a", project: "proj-a", msg: "依赖死锁"},
    ])`);
    ok(grp.length === 3 && grp[0].rows.length === 2 && grp[1].rows.length === 1 && grp[2].rows[0].kind === "dep",
      "同日同主机同项目 wait 跨多机交错聚合且不打乱高价值事件：" + JSON.stringify(grp.map(g => g.rows.length)));
  });
  t("overview", "#1186/#1209 侧栏移除问题报告独立入口、总览轻提示、一等视图待处理切换、路由兼容与防裁断样式契约", () => {
    const adm = ovCtx({...OV, reports_summary: {pending: 2, total: 5}}, []);
    run(adm, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    const homeOut = page(adm, "#/");
    has(homeOut, 'id="home-report-notice"', "管理员有待处理报告时总览显示轻提示");
    has(homeOut, 'href="#/log?view=report&pending=1"', "总览轻提示直达待处理报告视图");
    has(homeOut, "有 <b>2</b> 份待处理问题报告", "总览轻提示展示待处理数");
    const sideAdm = el(adm, "side").innerHTML;
    ok(!sideAdm.includes("问题报告"), "侧栏管理区不应再出现独立问题报告入口");
    has(sideAdm, 'href="#/people"', "侧栏管理区保留人员与账号入口");
    has(sideAdm, 'href="#/log"', "侧栏管理区保留记录入口");
    const moreAdm = run(adm, 'MORE = true; morePanel(route())');
    ok(!moreAdm.includes("问题报告"), "移动端更多面板不应再出现独立问题报告入口");
    // 处于 #/log?view=report、pending=1、cat=report 与旧书签 #/records/reports 时均落到记录页问题报告视图，侧栏统一高亮「记录」
    for (const h of ["#/log?view=report", "#/log?view=report&pending=1", "#/log?cat=report", "#/records/reports", "#/records/reports?pending=1"]) {
      page(adm, h);
      const sd = el(adm, "side").innerHTML;
      ok(/class="nav on"[^>]*href="#\/log"/.test(sd), `${h} 时侧栏应高亮记录`);
      ok(!sd.includes("问题报告"), `${h} 时侧栏不应出现独立问题报告入口`);
      const tabs = run(adm, 'logTabs(route().f)');
      ok(/class="ftab on"[^>]*>问题报告/.test(tabs), `${h} 时记录页顶栏应高亮问题报告一等视图`);
    }
    ok(JSON.stringify(run(adm, 'route("#/records/reports?pending=1")')) === JSON.stringify({kind: "log", f: {pending: "1", view: "report"}}),
      "#/records/reports?pending=1 路由兼容应落到记录页待处理报告视图");
    const repOut = run(adm, 'LOG = {key: "view=report&pending=1", rows: [], views: {key: 5, alerts: 1, ops: 1, report: 5, all: 10}, view: "report", gen: D.generated}; logPage({view: "report", pending: "1"})');
    has(repOut, 'data-lg="pending" data-v="1" aria-pressed="true"', "问题报告视图含仅看待处理分段按钮");
    has(repOut, "暂无待处理问题报告", "空待处理态给出友好提示");
    has(repOut, "查看全部报告", "空待处理态支持一键切回全部报告");
    ok(!repOut.includes("<select"), "问题报告筛选不得使用原生 <select>");
    // 管理员待处理归 0：总览轻提示消失，侧栏仍无独立入口
    run(adm, 'D.reports_summary = {pending: 0, total: 5}');
    const homeZero = page(adm, "#/");
    ok(!homeZero.includes('id="home-report-notice"'), "待处理归 0 时总览轻提示应隐藏");
    ok(!el(adm, "side").innerHTML.includes("问题报告"), "待处理为 0 时侧栏亦无独立问题报告入口");
    // 普通用户视角：无论有无报告，侧栏与总览均无独立入口与管理员轻提示
    const u0 = ovCtx({...OV, reports_summary: {pending: 0, total: 0}}, []);
    run(u0, 'ME = {name: "carol", admin: false, write: true, ops: false, own: [], hosts: [], entry: "lan"}');
    const u0Home = page(u0, "#/");
    ok(!u0Home.includes('id="home-report-notice"'), "普通用户总览不得出现待处理轻提示");
    ok(!el(u0, "side").innerHTML.includes("问题报告"), "无可见报告的普通用户侧栏无问题报告入口");
    const u1 = ovCtx({...OV, reports_summary: {pending: 1, total: 2}}, []);
    run(u1, 'ME = {name: "amy", admin: false, write: true, ops: false, own: ["proj-a"], hosts: ["srv-a"], entry: "lan"}');
    const u1Home = page(u1, "#/");
    ok(!u1Home.includes('id="home-report-notice"'), "有报告的普通用户总览也不得出现管理员轻提示");
    ok(!el(u1, "side").innerHTML.includes("问题报告"), "有报告的普通用户侧栏亦不出现独立问题报告入口");
    ok(!run(u1, 'MORE = true; morePanel(route())').includes("问题报告"), "有报告的普通用户更多面板不出现独立问题报告入口");
    // 正文防裁断 CSS 契约（桌面与 375px 窄屏）
    ok(/\.rr-b\s*\{[^}]*min-width:\s*0/.test(ovHtml), ".rr-b 必须设置 min-width: 0");
    ok(/\.rr-m\s+\.nw[^{]*\{[^}]*white-space:\s*normal/.test(ovHtml), ".rr-m 内项目胶囊须允许折行防撞裁剪");
    ok(/\.rr-d\s*\{[^}]*overflow-wrap:\s*anywhere[^}]*word-break:\s*break-word/.test(ovHtml), ".rr-d 必须双保险折行防右侧裁断");
    ok(/\.card\.rlog\s*\{\s*padding-top:\s*0;?\s*\}/.test(ovHtml), "窄屏 .card.rlog 须保持顶部贴齐并与 .lgblk 内边距对齐");
  });
  ta("overview", "#1186 P2 回归：待处理报告刷新移除外部已处置行（分页不受影响）与报告视图无幽灵筛选", async () => {
    const ctx = ovCtx({...OV, reports_summary: {pending: 2, total: 2}}, []);
    run(ctx, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    const r1 = {t: NOW - 10, kind: "report", report_id: "R-1", reporter: "amy", host: "srv-a", msg: "R-1 · amy：待处理1"};
    const r2 = {t: NOW - 20, kind: "report", report_id: "R-2", reporter: "bob", host: "srv-b", msg: "R-2 · bob：待处理2"};
    const r3 = {t: NOW - 30, kind: "report", report_id: "R-3", reporter: "amy", host: "srv-a", msg: "R-3 · amy：更早待处理"};
    // 1. P2 #1：待处理报告刷新（mode="new"）全量替换，外部会话处置后返回子集/空列表时旧待处理行立即消失，more 同步更新
    run(ctx, `location.hash = "#/log?view=report&pending=1"; LOG = {key: "view=report&pending=1", rows: ${JSON.stringify([r1, r2])}, views: {report: 2, all: 2}, catsAt: Date.now(), more: true, gen: D.generated, repSig: JSON.stringify(D.reports_summary)};`);
    run(ctx, `etagFetch = async () => ({notModified: false, body: {rows: [${JSON.stringify(r2)}], more: false, view: "report", views: {report: 2, all: 2}}});`);
    await run(ctx, 'logLoad({view: "report", pending: "1"}, "new")');
    ok(JSON.stringify(run(ctx, "LOG.rows.map(r => r.report_id)")) === '["R-2"]' && run(ctx, "LOG.more") === false,
      "外部处置一条后刷新应移除已消失的 R-1 并更新 more");
    // 全部被外部处置：刷新返回空 rows，旧待处理行立即清空并展示友好空态
    run(ctx, `etagFetch = async () => ({notModified: false, body: {rows: [], more: false, view: "report", views: {report: 2, all: 2}}});`);
    await run(ctx, 'logLoad({view: "report", pending: "1"}, "new")');
    ok(run(ctx, "LOG.rows.length") === 0, "外部全部处置后刷新返回空 rows 时旧待处理行应立即清空");
    has(el(ctx, "view").innerHTML, "暂无待处理问题报告", "清空后应立即展示待处理空态提示");
    // 分页加载（mode="old"）不受影响，仍追加更早页面
    run(ctx, `LOG = {key: "view=report&pending=1", rows: [${JSON.stringify(r1)}], views: {report: 2, all: 2}, catsAt: Date.now(), more: true, gen: D.generated, repSig: JSON.stringify(D.reports_summary)};`);
    run(ctx, `etagFetch = async () => ({notModified: false, body: {rows: [${JSON.stringify(r3)}], more: false, view: "report"}});`);
    await run(ctx, 'logLoad({view: "report", pending: "1"}, "old")');
    ok(JSON.stringify(run(ctx, "LOG.rows.map(r => r.report_id)")) === '["R-1","R-3"]' && run(ctx, "LOG.more") === false,
      "待处理视图加载更早（old）应保留首屏并追加下一页");
    // 外部处置令 D.reports_summary 变化（D.generated 未变）时，logPage 自动触发刷新清空已消失项
    let fetched = 0;
    run(ctx, `D.reports_summary = {pending: 0, total: 2};`);
    ctx.etagFetch = async () => { fetched++; return {notModified: false, body: {rows: [], more: false, view: "report", views: {report: 2, all: 2}}}; };
    run(ctx, 'logPage({view: "report", pending: "1"})');
    await new Promise(r => setImmediate(r));
    ok(fetched === 1 && run(ctx, "LOG.rows.length") === 0, "reports_summary 变化但 generated 未变时也应触发待处理刷新清空旧行");

    // 2. P2 #2 + 同模式清盘：从普通记录带 who/host/days/q 切到问题报告 Tab，每个传给后端生效的参数均可见且可清除
    const fFrom = {who: "OWNER", host: "srv-a", days: "7", q: "oom", cat: "notify", to: "amy", ncat: "host_lease", nres: "failed", pending: "1"};
    const tabs = run(ctx, `logTabs(${JSON.stringify(fFrom)})`);
    const repHref = (tabs.match(/href="([^"]*view=report[^"]*)"/) || [])[1] || "";
    const repQs = repHref.replace(/&amp;/g, "&");
    ok(repQs.includes("who=OWNER") && repQs.includes("host=srv-a") && repQs.includes("days=7") && repQs.includes("q=oom"),
      "切入问题报告 Tab 保留共享筛选参数：" + repQs);
    ok(!repQs.includes("cat=") && !repQs.includes("to=") && !repQs.includes("ncat=") && !repQs.includes("nres=") && !repQs.includes("pending="),
      "切入问题报告 Tab 应清掉 cat/to/ncat/nres/pending：" + repQs);
    // 带 who 进报告视图：工具栏保留成员筛选按钮，激活条显示可移除的 who chip，空列表不误报「还没有问题报告」
    const repWhoF = {view: "report", who: "OWNER"};
    run(ctx, `location.hash = "#/log?view=report&who=OWNER"; LOG = {key: "view=report&who=OWNER", rows: [], views: {report: 0, all: 0}, view: "report", gen: D.generated};`);
    const repWhoHtml = run(ctx, `logPage(${JSON.stringify(repWhoF)})`);
    has(repWhoHtml, 'data-fmenu="lg:who"', "报告视图必须保留成员筛选下拉按钮");
    has(repWhoHtml, 'data-lg="rm" data-k="who"', "报告视图必须展示可一键清除的成员筛选 chip");
    has(repWhoHtml, "没有符合筛选的记录。", "带 who 筛选为空时不得误报「还没有问题报告」");
    ok(!repWhoHtml.includes("还没有问题报告"), "带 who 筛选为空时不应出现无筛选空态文案");
    // 点击清除成员 chip 后，地址移除 who 且报告视图不再有 who chip
    run(ctx, 'logSet({who: ""})');
    ok(!run(ctx, "location.hash").includes("who="), "清除 who chip 后地址应移除 who：" + run(ctx, "location.hash"));
    // 同模式深链兜底：手工 URL 带 since / pending / to / ncat / nres / host / who 在任意视图均可见可清，无幽灵过滤
    const deepF = {view: "report", since: String(NOW - 3600), who: "amy", to: "bob", ncat: "host_lease", nres: "failed"};
    run(ctx, `LOG = {key: new URLSearchParams(${JSON.stringify(deepF)}).toString(), rows: [], views: {report: 0, all: 0}, view: "report", gen: D.generated};`);
    const deepHtml = run(ctx, `logPage(${JSON.stringify(deepF)})`);
    for (const k of ["since", "who", "to", "ncat", "nres"]) {
      has(deepHtml, `data-lg="rm" data-k="${k}"`, `报告视图深链残留参数 ${k} 必须可见且可清除`);
    }
    const notifyDeepF = {cat: "notify", host: "srv-a", who: "amy", since: String(NOW - 3600), pending: "1"};
    run(ctx, `LOG = {key: new URLSearchParams(${JSON.stringify(notifyDeepF)}).toString(), rows: [], cats: {notify: 0}, gen: D.generated};`);
    const notifyDeepHtml = run(ctx, `logPage(${JSON.stringify(notifyDeepF)})`);
    for (const k of ["host", "who", "since", "pending"]) {
      has(notifyDeepHtml, `data-lg="rm" data-k="${k}"`, `推送视图深链残留参数 ${k} 必须可见且可清除`);
    }
  });
  ta("overview", "#939 切换细分分类保留有效主视图与时间窗增量刷新裁剪过期记录", async () => {
    const ctx = ovCtx(OV, []);
    run(ctx, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    // 1. 从默认关键动态（无显式 view）选队列分类，显式保留 view=key；清分类回到简洁 #/log
    run(ctx, 'location.hash = "#/log"; logSet({cat: "queue"})');
    let h1 = run(ctx, "location.hash");
    ok(h1.includes("cat=queue") && h1.includes("view=key"), "默认关键动态选细分分类应保留 view=key：" + h1);
    run(ctx, 'logSet({cat: ""})');
    ok(run(ctx, "location.hash") === "#/log", "清除分类后回到简洁 #/log：" + run(ctx, "location.hash"));
    // 2. 从旧链接 #/log?cat=queue 改主机筛选不强塞 view=key，保留旧链接 all 语义
    run(ctx, 'location.hash = "#/log?cat=queue"; logSet({host: "srv-a"})');
    let h2 = run(ctx, "location.hash");
    ok(h2.includes("cat=queue") && h2.includes("host=srv-a") && !h2.includes("view=key"), "旧 cat 链接加筛选应保留 all 语义：" + h2);
    // 3. 时间窗增量刷新（mode="new"）剔除已滑出窗口下界的旧行，同时保留仍在窗口内的更早分页行
    const winStart = NOW - 86400;
    run(ctx, `location.hash = "#/log?days=1"; LOG = {key: "days=1", rows: [
      {t: ${winStart + 600}, kind: "host_down", host: "srv-a", msg: "窗口内分页行"},
      {t: ${winStart - 120}, kind: "host_down", host: "srv-a", msg: "已滑出窗口旧行"},
    ], cats: {link: 2}, views: {key: 2, all: 2}, catsAt: Date.now(), more: true, gen: D.generated - 1};`);
    run(ctx, `etagFetch = async () => ({notModified: false, body: {
      rows: [{t: ${NOW - 10}, kind: "op_done", host: "srv-a", msg: "刚来的新行"}],
      since: ${winStart}, more: false, view: "key", cats: {link: 1, op: 1}, views: {key: 2, all: 2}
    }});`);
    await run(ctx, 'logLoad({days: "1"}, "new")');
    const msgs = run(ctx, "LOG.rows.map(r => r.msg)");
    ok(msgs.includes("刚来的新行") && msgs.includes("窗口内分页行") && !msgs.includes("已滑出窗口旧行"),
      "时间窗增量刷新应剔除过期行并保留窗口内分页行：" + JSON.stringify(msgs));
  });
  ta("overview", "#1577 记录页列表与 cats_only=1 解耦并发、防竞态覆盖、失败容错与查找缓存失效", async () => {
    const pend = [];
    const O = mkCtx(ovSrc, OV, {
      hash: "#/", filename: "overview.js",
      fetch: u => {
        if (!u.startsWith("records.json")) return new Promise(() => {});
        return new Promise((resolve, reject) => pend.push({u, resolve, reject}));
      },
    });
    const okResp = body => ({ok: true, status: 200, headers: {get: () => null}, json: async () => body});
    run(O, 'location.hash = "#/log"; render(true)');
    ok(pend.length === 2 && !pend[0].u.includes("cats=1") && pend[1].u.includes("cats_only=1"),
      "首开应并发发出无 cats 列表请求与 cats_only=1 请求");
    // 列表先返回立刻渲染，不等角标
    pend[0].resolve(okResp({rows: [{t: NOW - 10, kind: "host_down", host: "srv-a", msg: "列表先到"}], more: false, view: "key"}));
    await new Promise(r => setImmediate(r));
    ok(run(O, "LOG.rows.length") === 1 && !run(O, "LOG.busy") && !run(O, "LOG.stale"), "列表应不等 cats_only=1 先渲染");
    // 切到新筛选 B 后，A 的旧 cats_only=1 才晚到，不得覆盖 B
    run(O, 'location.hash = "#/log?cat=op"; render(true)');
    pend[1].resolve(okResp({view: "key", cats: {link: 99}, views: {key: 99, all: 99}}));
    await new Promise(r => setImmediate(r));
    ok(run(O, "LOG.cats") == null && run(O, "LOG.views") == null, "旧筛选晚到角标不得覆盖新筛选");
    // B 的列表先到、角标失败：不覆盖列表也不写入报错
    pend[2].resolve(okResp({rows: [{t: NOW - 5, kind: "op_done", host: "srv-a", msg: "B列表"}], more: false, view: "all"}));
    pend[3].reject(new Error("boom"));
    await new Promise(r => setImmediate(r));
    ok(run(O, "LOG.rows[0].msg") === "B列表" && run(O, "LOG.err") === null, "cats_only 失败不得阻塞或覆盖列表");
    // 同筛选内先发出的慢角标不得覆盖后发出的新角标
    run(O, 'void logLoadCats({cat: "op"}, LOG, true); void logLoadCats({cat: "op"}, LOG, true);');
    const cOld = pend[4], cNew = pend[5];
    cNew.resolve(okResp({view: "all", cats: {op: 2}, views: {all: 2}}));
    await new Promise(r => setImmediate(r));
    cOld.resolve(okResp({view: "all", cats: {op: 88}, views: {all: 88}}));
    await new Promise(r => setImmediate(r));
    ok(run(O, "LOG.cats.op") === 2 && run(O, "LOG.views.all") === 2, "同筛选旧序号角标不得覆盖新序号角标");
    // _recIdx / recName / recText / recDest 缓存与引用变更失效
    const t1 = run(O, 'recText({kind: "host_down", host: "srv-a", msg: "srv-a 掉线"})');
    ok(t1 === "掉线" && run(O, 'recName("srv-a")') === OV.hosts.find(h => h.id === "srv-a").label, "缓存后 recText/recName 正确");
    run(O, 'D.hosts = [{id: "srv-a", label: "新名"}, ...D.hosts.slice(1)];');
    ok(run(O, 'recName("srv-a")') === "新名" && run(O, 'recText({kind: "host_down", host: "srv-a", msg: "新名 掉线"})') === "掉线",
      "D.hosts 引用更新后缓存应自动失效");
  });
  t("overview", "#812 记录页独立「推送」分类色标、中文类别 tag 徽标、筛选栏与角色可见性", () => {
    const nRows = [
      {t: noon - 10, kind: "notify", category: "host_lease", channel: "bark", result: "sent", sent: true, suppressed: false, code: "ok",
       to: "boss", title: "srv-a 掉线", msg: "主机掉线与租期推送已发送（boss）", detail: "10:12 起连不上"},
      {t: noon - 20, kind: "notify", category: "host_lease", channel: "ntfy", result: "suppressed", sent: false, suppressed: true, code: "muted",
       reason: "已关闭「主机掉线与租期」推送类别", to: "amy", title: "srv-a 掉线", msg: "静音跳过", detail: "10:12 起连不上"},
      {t: noon - 30, kind: "session_notify", category: "session_action", channel: "ntfy", result: "suppressed", sent: false, suppressed: true, code: "cooldown",
       reason: "每项目 10 分钟最多 1 条", project: "proj-a", by: "amy", to: "amy", title: "需人工确认", msg: "限流拦截", detail: "等待拍板"},
      {t: noon - 40, kind: "notify", category: "project_alert", channel: "bark", result: "failed", sent: false, suppressed: false, code: "send_failed",
       error: "HTTP 502", to: "bob", title: "磁盘不足", msg: "发送失败", detail: "剩余 8 GiB"},
      {t: noon - 50, kind: "notify", category: "test", channel: "ntfy", result: "sent", sent: true, suppressed: false, code: "ok",
       to: "amy", title: "labmon 试推", msg: "试推已发送", detail: "手机推送已连通"},
    ];
    const admSnap = {...clone(OV), accounts: [{name: "boss", person: "boss"}, {name: "amy", person: "OWNER"}, {name: "bob", person: "PERSON3"}]};
    const adm = ovCtx(admSnap, nRows);
    run(adm, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    const aout = page(adm, "#/log?cat=notify");
    clean(aout, "#812 管理员推送记录页");
    has(aout, 'class="btn fm-btn on" data-fmenu="lg:cat"', "已选推送分类按钮应高亮 .on");
    has(aout, 'class="lgchip"', "已激活筛选应保留横向 .lgchip");
    has(aout, 'data-fmenu="lg:to"', "管理员直接见单层成员筛选按钮");
    has(aout, 'data-fmenu="lg:ncat"', "直接见单层推送类别筛选按钮");
    has(aout, 'class="seg lgdays lgnres"', "推送状态筛选改为 4 段 .seg 胶囊");
    for (const [v, lab] of [["", "全部"], ["sent", "已发送"], ["suppressed", "已拦截"], ["failed", "失败"]]) {
      has(aout, `data-lg="nres" data-v="${v}"`, `状态胶囊含 ${v || "all"}`);
      has(aout, `>${lab}</button>`, `状态胶囊文案含 ${lab}`);
    }
    ok(!aout.includes('data-fmenu="lg:nres"'), "推送状态不再使用下拉筛选菜单");
    ok(!aout.includes("已拦截/静音"), "缩短「已拦截/静音」文案为「已拦截」");
    ok(!aout.includes("<select"), "推送记录页不应包含原生 <select>");
    has(aout, "主机掉线与租期", "见中文类别 tag 徽标");
    has(aout, "实验会话请求操作", "见会话类别 tag 徽标");
    has(aout, "测试推送", "见测试推送类别 tag 徽标");
    has(aout, "rr ok", "成功行着色 ok");
    has(aout, "rr mute dim", "主动策略拦截（muted/dnd/info_muted）灰色淡显");
    has(aout, "rr warn", "限流/非预期拦截行着色 warn");
    has(aout, "rr bad", "失败行着色 bad");
    has(aout, "静音跳过", "区分静音跳过状态名");
    has(aout, "限流拦截", "区分限流拦截状态名");
    has(aout, 'data-rto="amy"', "管理员见目标成员快捷筛选小签");
    has(aout, "Bark", "见 Bark 通道");
    has(aout, "ntfy", "见 ntfy 通道");
    has(aout, "HTTP 502", "见失败原因");
    ok(!aout.includes("×2"), "相邻推送行不得被 recGroup 折叠合并");
    // 普通用户视角：无「成员」筛选按钮、无 data-rto 目标成员小签，保留类别与状态筛选
    const usr = ovCtx(clone(OV), nRows.filter(r => r.to === "amy"));
    run(usr, 'ME = {name: "amy", admin: false, write: true, ops: false, own: ["proj-a"], hosts: ["srv-a"], entry: "lan"}');
    const uout = page(usr, "#/log?cat=notify");
    clean(uout, "#812 普通用户推送记录页");
    ok(!uout.includes('data-fmenu="lg:to"'), "普通用户不应出现成员筛选按钮");
    ok(!uout.includes("data-rto="), "普通用户不应出现他人成员小签");
    has(uout, 'data-fmenu="lg:ncat"', "普通用户保留推送类别筛选");
    has(uout, 'class="seg lgdays lgnres"', "普通用户保留 4 段状态筛选");
    has(uout, "实验会话请求操作", "普通用户见类别徽标");
    // #1767：色阶降噪、严重度徽标、合并 N 条、长正文折叠/展开、dnd/info_muted 双语及普通用户脱敏安全枚举渲染
    const longDet = "第 1 行告警明细：srv-a 持续高负载\n第 2 行告警明细：共享盘写入延迟升高至 120 ms/次\n第 3 行告警明细：请检查正在运行的作业日志与临时文件占用情况";
    const rows1767 = [
      {t: NOW - 10, kind: "notify", nid: "u1", category: "host_lease", severity: "urgent", count: 2, channel: "bark", result: "sent", sent: true, code: "ok", to: "boss", title: "srv-a 掉线", detail: longDet},
      {t: NOW - 20, kind: "notify", nid: "i1", category: "fleet_ops", severity: "info", channel: "bark", result: "sent", sent: true, code: "ok", to: "boss", title: "维护完成", detail: "例行巡检完成"},
      {t: NOW - 30, kind: "notify", nid: "w1", category: "project_alert", severity: "warn", channel: "ntfy", result: "suppressed", suppressed: true, code: "dnd", reason_code: "dnd", reason: "当前处于免打扰时段", to: "amy"},
      {t: NOW - 40, kind: "notify", nid: "m1", category: "fleet_ops", severity: "info", channel: "bark", result: "suppressed", suppressed: true, code: "info_muted", reason_code: "info_muted", reason: "未开启例行回执", to: "boss"},
      {t: NOW - 50, kind: "notify", nid: "n1", category: "host_lease", result: "suppressed", suppressed: true, code: "no_push", reason_code: "no_push", reason: "未配置个人推送通道", to: "carol"},
    ];
    const c1767 = ovCtx(admSnap, rows1767);
    run(c1767, 'ME = {name: "boss", admin: true, write: true, ops: true, own: [], hosts: [], entry: "lan"}');
    const h1767 = page(c1767, "#/log?cat=notify");
    clean(h1767, "#1767 推送记录降噪与折叠");
    has(h1767, "rr ok rr-info", "sent 且 info 级轻淡展示");
    has(h1767, '<span class="badge b-bad tag-sm">紧急</span>', "urgent 贴红色紧急徽标");
    has(h1767, '<span class="badge b-mute tag-sm">常规</span>', "info 贴灰淡常规徽标");
    ok(!h1767.includes(">警告<") && !h1767.includes(">warn<"), "warn 不堆严重度标签");
    has(h1767, '<span class="rr-n rr-cnt">合并 2 条</span>', "count > 1 贴合并 N 条胶囊");
    has(h1767, "rr-d rr-d-clip", "超 2 行正文默认折叠截断");
    ok(!h1767.includes("第 3 行告警明细"), "折叠态不直接暴露第 3 行");
    const longKey = run(c1767, `rowKey(${JSON.stringify(rows1767[0])})`);
    run(c1767, `REXP.add(${JSON.stringify(longKey)}); render(false);`);
    has(el(c1767, "view").innerHTML, "第 3 行告警明细", "复用 REXP 展开完整 detail");
    // 普通用户接收 users.event_view 脱敏回执（无 code/reason/error/title/detail）
    const safeRows = [
      {t: NOW - 11, kind: "notify", to: "amy", category: "host_lease", result: "suppressed", reason_code: "cat_disabled", reason_cat: "host_lease", channel: "ntfy", severity: "warn", msg: "个人推送回执"},
      {t: NOW - 12, kind: "notify", to: "amy", category: "project_alert", result: "suppressed", reason_code: "dnd", channel: "ntfy", severity: "warn", msg: "个人推送回执"},
      {t: NOW - 13, kind: "notify", to: "amy", category: "host_lease", result: "suppressed", reason_code: "info_muted", channel: "ntfy", severity: "info", msg: "个人推送回执"},
      {t: NOW - 14, kind: "notify", to: "amy", category: "host_lease", result: "sent", channel: "ntfy", severity: "urgent", count: 2, msg: "个人推送回执"},
    ];
    const uSafe = ovCtx(clone(OV), safeRows);
    run(uSafe, 'ME = {name: "amy", admin: false, write: true, ops: false, own: ["proj-a"], hosts: ["srv-a"], entry: "lan"}');
    const hSafe = page(uSafe, "#/log?cat=notify");
    clean(hSafe, "#1767 普通用户脱敏推送回执");
    ok(!hSafe.includes("发送失败"), "脱敏回执不应误标红发送失败");
    has(hSafe, "已关闭「主机掉线与租期」推送类别", "安全枚举 cat_disabled 渲染中文原因");
    has(hSafe, "当前处于免打扰时段", "安全枚举 dnd 渲染中文原因");
    has(hSafe, "未开启常规回执", "安全枚举 info_muted 渲染中文原因");
    has(hSafe, "合并 2 条", "脱敏回执保留合并条数");
    has(hSafe, "rr mute dim", "脱敏策略拦截灰淡降噪");
    has(hSafe, "rr ok", "脱敏成功行着色 ok");
    // 回归（#812 Codex P2）：同秒、同标题、不同正文的两条推送（无论带 nid 还是历史无 nid）rowKey 必须互异且不因 logLoad 去重丢失
    const sameSec = [
      {t: NOW - 15, kind: "notify", category: "project_alert", channel: "ntfy", result: "sent", sent: true, code: "ok",
       to: "amy", title: "实验项目", msg: "项目异常与告警推送已发送（amy）：实验项目", detail: "任务 A 失败"},
      {t: NOW - 15, kind: "notify", category: "project_alert", channel: "ntfy", result: "sent", sent: true, code: "ok",
       to: "amy", title: "实验项目", msg: "项目异常与告警推送已发送（amy）：实验项目", detail: "任务 B 磁盘不足"},
      {t: NOW - 15, kind: "notify", nid: "n1", category: "project_alert", channel: "ntfy", result: "sent", sent: true, code: "ok",
       to: "amy", title: "实验项目", msg: "项目异常与告警推送已发送（amy）：实验项目", detail: "完全同文第 1 条"},
      {t: NOW - 15, kind: "notify", nid: "n2", category: "project_alert", channel: "ntfy", result: "sent", sent: true, code: "ok",
       to: "amy", title: "实验项目", msg: "项目异常与告警推送已发送（amy）：实验项目", detail: "完全同文第 1 条"},
    ];
    const dedupCtx = ovCtx(clone(OV), sameSec);
    run(dedupCtx, 'ME = {name: "amy", admin: false, write: true, ops: false, own: ["proj-a"], hosts: ["srv-a"], entry: "lan"}');
    const keys = sameSec.map((_, i) => run(dedupCtx, `rowKey(${JSON.stringify(sameSec[i])})`));
    ok(new Set(keys).size === 4, "同秒同标题不同正文或不同 nid 的 4 条推送必须生成 4 个唯一 rowKey：" + JSON.stringify(keys));
    const dout = page(dedupCtx, "#/log?cat=notify");
    has(dout, "任务 A 失败", "同秒同标题第 1 条保留");
    has(dout, "任务 B 磁盘不足", "同秒同标题第 2 条保留");
  });
  t("overview", "刷新不冲掉输入：焦点在输入框或正文里选着字时定时刷新只记 PENDING", () => {
    O.location.hash = "#/"; run(O, "render(true)");
    run(O, 'document.activeElement = {closest: s => s.includes("input") ? {} : null}; PENDING = false; render(false)');
    ok(run(O, "PENDING") === true && run(O, "selecting()") === true, "输入框里没有挡住重画");
    run(O, "document.activeElement = document.body; render(false)"); ok(run(O, "PENDING") === false);
    run(O, 'SEL_T = Date.now(); getSelection = () => ({isCollapsed: false, anchorNode: {}}); document.getElementById("main").contains = () => true; render(false)');
    ok(run(O, "PENDING") === true, "选着字没有挡住重画");
    // #66：选区放着超过 SEL_HOLD（复制完告警不取消选区）照常重画；勾选框、开关点过以后焦点留在上面不算正在操作
    run(O, "SEL_T = Date.now() - SEL_HOLD - 1; render(false)"); ok(run(O, "PENDING") === false, "选区放久了仍挡着重画，告警一直挂着（#66）");
    run(O, 'getSelection = () => ({isCollapsed: true, anchorNode: null}); document.getElementById("main").contains = () => false; render(false)');
    ok(run(O, "PENDING") === false);
    for (const ty of ["checkbox", "radio", "button"]) {
      run(O, `document.activeElement = {closest: s => s.includes("input") ? {type: "${ty}"} : null}; render(false)`);
      ok(run(O, "PENDING") === false, `焦点在 ${ty} 上挡住了重画（#66）`);
    }
    for (const ty of ["text", "number", "search", "select-one"]) {
      run(O, `document.activeElement = {closest: s => s.includes("input") ? {type: "${ty}"} : null}; render(false)`);
      ok(run(O, "PENDING") === true, `焦点在 ${ty} 上没挡住重画`);
    }
    run(O, "document.activeElement = document.body; render(false)");
  });
  t("overview", "嵌着项目页时更新时间、动作和反馈分开", () => {
    O.FR = {dataset: {p: "proj-a"}, hidden: false, attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); }, getAttribute(k) { return this.attrs[k] ?? null; }, removeAttribute(k) { delete this.attrs[k]; }, contentWindow: {embedState: () => ({now: NOW - 3, offline: null, cached: true}), drawTimeline() {}}};
    run(O, 'document.querySelectorAll = s => s.includes("iframe") ? [FR] : []');
    O.location.hash = "#/p/proj-a"; run(O, "render(true)"); run(O, "render(false)");
    const top = el(O, "top").innerHTML;
    has(top, "Alpha 实验");
    has(top, `<span class="dsk">${run(O, `tsMD(${NOW - 3})`)} </span>${run(O, `tsHM(${NOW - 3})`)}<span class="dsk"> 更新</span>`, "取嵌着的页面的时刻并与其它顶栏一致");
    ok(!top.includes("project-update"), "更新时间不应再用独占一行的 project-update");
    ok(!top.includes("刚采过"));
    const actions = html => html.match(/<div class="project-actions">([\s\S]*?)<\/div>/)?.[1];
    O.FR.contentWindow.embedState = () => ({now: NOW, offline: "ECONNREFUSED", busy: true}); run(O, "render(true)");
    const fail = el(O, "top").innerHTML;
    has(fail, ">ECONNREFUSED</span>");
    ok(actions(top) === actions(fail)?.replace("disabled", ""), "反馈挤进动作区或更改了按钮文字");
    O.FR.contentWindow.embedState = () => ({now: NOW, offline: null, busy: true}); run(O, "render(true)");
    has(el(O, "top").innerHTML, 'role="status"><span class="sm mut">采集中…');
    run(O, "document.querySelectorAll = () => []");
  });
  /* ---------- 工作台：恶意字符串 ---------- */
  t("escape", "恶意快照：各路由与记录卡都转义", () => {
    const E = ovCtx(OVE, RRE);
    for (const r of ROUTES) { const h = page(E, r); ok(!raw(h), r + " 没转义"); }
    for (const tab of TABS) { E.RTAB = tab; for (const r of ["#/", "#/host/srv-a", "#/host/srv-b"]) ok(!raw(page(E, r)), `${r} ${tab} 没转义`); }
    E.RTAB = "done";
    for (const [r, what] of [["#/", "总览"], ["#/host/srv-a", "主机页"], ["#/hosts/scm", "组内"], ["#/disk", "共享盘"], ["#/hosts/scm/srv/srv-d", "服务器抽屉"], ["#/hosts/scm/srv/srv-a", "自用主机抽屉"], ["#/people/NEWBIE", "人员抽屉"], ["#/log", "记录页"], ["#/hosts/scm/auto", "保活守护"], ["#/hosts/scm/renew", "批量续租抽屉"]])
      has(page(E, r), BADESC, what + " 没把恶意串转义后写出来：");
    E.RTAB = "log"; has(page(E, "#/host/srv-a"), BADESC, "worker 日志");
    E.RTAB = "ovr"; has(page(E, "#/host/srv-a"), "proj-b", "临时指令");
    run(E, 'ST.get = (k, d) => k === "open" ? d : k === "cardOpen" ? {} : d; OPEN.add(jobKey({h: D.hosts[0], ...D.hosts[0].status.running[0]}))');
    const h = page(E, "#/host/srv-a"); has(h, `<pre class="tail">行${BADESC}`, "展开的日志末尾"); ok(!raw(h));
    ok(!raw(run(E, "schedCard()")) && run(E, "schedCard()").includes(BADESC));
    ok(!raw(run(E, "diskOwner('人' + BAD)".replace("BAD", JSON.stringify(BAD)))), "diskOwner");
    const tl = run(E, 'TLH = {hs: D.hosts, showHost: true}; drawTimeline(); document.getElementById("tlbox").innerHTML'); ok(!raw(tl), "时间线");
    const w = run(E, `(() => { const h = D.hosts[0]; const ws = h.status.waiting.map(w => ({...w, h})); return waitingTable(ws, true); })()`); ok(!raw(w), "等待表"); has(w, "因" + BADESC, "排位提示里的原因");
    // 本地盘的路径（#149）：主机页选项卡、抽屉、续租与关机的确认、借用归还的确认（上面把 ST.get 换了，记录卡收着：另起一份）
    const E2 = ovCtx(OVE, RRE); E2.RTAB = "lw"; has(page(E2, "#/host/srv-a"), "/<wbr>root/<wbr>" + BADESC.replaceAll("/", "/<wbr>"), "本地盘选项卡");
    has(page(E2, "#/hosts/scm/srv/srv-d"), "/<wbr>root/<wbr>" + BADESC.replaceAll("/", "/<wbr>") + "（本层）", "抽屉的本地盘");
    for (const [js, what] of [['POP = {k: "renew", id: "srv-d", ack: false}; renewAsk(srvById("srv-d"))', "续租确认"], ['POP = {k: "off", id: "srv-d", ack: false}; offAsk(srvById("srv-d"))', "关机确认"],
      ['POP = {k: "bret", id: "srv-b"}; borrowBtns(srvById("srv-b"))', "归还确认"], ['POP = {k: "renew", id: "srv-a", ack: false}; renewAsk(srvById("srv-a"))', "自用主机续租确认"]]) {
      const h = run(E2, js); ok(!raw(h), what + " 没转义"); has(h, BADESC, what + " 没写出路径：");
    }
  });

  /* ---------- 工作台：字段大量缺省 ---------- */
  let S;
  t("sparse", "缺省快照装得起来", () => { S = ovCtx(OVS, RR); has(el(S, "view").innerHTML, "运行 / 排队"); });
  for (const r of ["#/", "#/host/srv-c", "#/host/srv-old", "#/host/srv-lan", "#/host/srv-bad", "#/host/srv-slow", "#/log"])
    t("sparse", `路由 ${r} 渲染不报错、不漏 NaN/undefined`, () => clean(page(S, r), r));
  t("sparse", "总览：不在内网、组内与共享盘读不了的错误都写出来；没有调度卡", () => {
    const h = page(S, "#/"); has(h, "组内服务器数据读不了：boom"); has(h, "共享盘数据读不了：boom"); has(h, "当前无在跑或排队"); ok(!h.includes("按份额轮流"));
    has(h, "暂时没实验"); has(h, "到期");
  });
  // overview.collect 读不了组内数据时给的兜底是 {error, servers: [], mine: []}：hostsScmTab 只写原因，抽屉不开（以前取 F.share.vram 报错、写 NaN）
  t("sparse", "平台服务器页在 fleet 兜底（只有 error）时渲染：写出原因，共享盘照看，抽屉不开", () => {
    for (const r of ["#/hosts/scm", "#/people", "#/disk", "#/hosts/scm/srv/x", "#/people/x", "#/hosts/scm/auto"]) clean(page(S, r), r);
    has(page(S, "#/hosts/scm"), "这一轮平台服务器的数据没读出来"); ok(!run(S, "DKEY"), "兜底时不该开抽屉");
  });
  t("overview", "前端 UI 打磨（#237）：分段按钮组、外部机抽屉重构、窄屏磁盘徽标、算力池标题与告警折叠等 10 项回归", () => {
    // P0-1 & P0-2：推送方式、开通账号角色、外部机平台/密钥分段按钮组；外部机抽屉固定底栏、高级选项默认折叠/非默认展开、独立危险区 popConfirm
    const A = accCtx(OV, ADMIN_ME, "#/me/push"); run(A, "ACC.at.me = 1; ACC.at.users = 1; ACC.users = " + JSON.stringify(USERS));
    ok(run(A, 'popIs("acc-push", ME.name)'), "未配推送进入 #/me/push 应默认展开推送配置表单");
    const pushH = page(A, "#/me/push");
    has(pushH, 'class="seg form-seg"', "推送方式应改用分段按钮组");
    has(pushH, 'data-pushkind="bark"'); has(pushH, 'data-pushkind="ntfy"');
    ok(!pushH.includes("<select"), "推送配置弹窗不应再包含 select");
    run(A, 'accAct("open-onboard", {n:"OWNER"})');
    const obH = run(A, 'onboardPop("OWNER")');
    has(obH, 'data-pop-seg="ur" data-val="user"'); has(obH, 'data-pop-seg="ur" data-val="admin"');
    ok(!obH.includes('<select class="ain" id="acur"'), "开通账号角色不应再是 select");
    // 外部主机新增抽屉：默认高级选项折叠、固定底栏、无 <select>、无英文 managed/system 选项
    const extNew = page(A, "#/ext/new");
    has(extNew, '<footer class="dft">', "外部机抽屉主操作应固定在底部 dft");
    has(extNew, 'class="aform ext-grid"', "外部机抽屉应使用 2 列栅格");
    has(extNew, '<details class="dfold" data-extadv>', "默认参数时高级选项应折叠");
    has(extNew, 'data-extseg="platform_kind"');
    ok(!extNew.includes("<select"), "外部机抽屉不应再包含 select");
    // 切到外部服务器（SSH）模式后展示 SSH 密钥分段且无英文 managed/system 选项
    run(A, 'extSegAct("ai_group", "server")');
    const extSrv = el(A, "drwp").innerHTML;
    has(extSrv, 'data-extseg="ssh_key"');
    ok(!extSrv.includes("（managed"), "SSH 密钥选项应去掉英文词");
    // 触发 /mnt/c 时高级选项自动展开
    run(A, 'EXT.form.data_root = "/mnt/c/work"; render(false)');
    has(el(A, "drwp").innerHTML, '<details class="dfold" data-extadv open>', "触发 9p 警告时高级选项应自动展开");
    // 编辑态抽屉：独立危险区 .card.dz + popConfirm 删除
    const S = JSON.parse(JSON.stringify(OV));
    const ext = JSON.parse(JSON.stringify(OV.hosts[0]));
    Object.assign(ext, {id: "ext-4090", label: "ext-4090", standalone: true, platform: null, platform_kind: "other", owner: ADMIN_ME.name,
      work_disk: {root: "/home/u/work", total: 500 * 2 ** 30, free: 8 * 2 ** 30, work_b: 120 * 2 ** 30, warn_gb: 20, stop_gb: 10, low: true,
        disk_gate: {on: true, why: "剩余不足"}, dirs: [], projects: {}, reclaimable: [{u: "projects/old"}]}});
    ext.caps = {...OV.hosts[0].caps, home: ["local", "ext-4090"], disk_scan: "work", claim: false, platform_ops: "none", keepalive: "none", pool: null};
    ext.status.disk_gate = ext.work_disk.disk_gate;
    S.hosts.push(ext);
    const C = accCtx(S, ADMIN_ME, "#/ext/ext-4090"); run(C, "ACC.at.me = 1");
    const extEd = page(C, "#/ext/ext-4090");
    has(extEd, '<section class="card dz">', "编辑态外部机抽屉应有独立危险区");
    run(C, 'extAct("delask")');
    has(el(C, "drwp").innerHTML, 'data-ext="delgo"', "点击删除应弹出 popConfirm 确认删除");
    // P1-5 / #396：本地工作盘徽标在 .v 中（不被窄屏隐藏），workDiskBlock 移除冗余 CLI 复制框、保留 GUI 预览清理缓存按钮
    const hp = page(C, "#/host/ext-4090");
    const wdb = run(C, '(() => { const h = D.hosts.find(x => x.id === "ext-4090"); return workDiskBlock(h.work_disk, h); })()');
    ok(!wdb.includes("labmon worker clean"), "workDiskBlock 不应再展示 labmon worker clean 复制框");
    has(wdb, "预览清理缓存", "workDiskBlock 应保留右侧 GUI 预览清理缓存按钮");
    const wdRes = run(C, 'resCard(D.hosts.find(x => x.id === "ext-4090"))');
    has(wdRes, '<span class="badge b-bad">已暂停放新任务</span></span><div class="spk"><span class="sm mut">仅这一台</span></div>', "本地工作盘告警徽标应位于 .v 数值列而非隐藏的 .spk");
    // P1-6 / #789：总览算力池并入「主机概况」顶部一行水位条；池页写共享队列的统计（#671 PR4a：池只用共享队列）
    const SP = JSON.parse(JSON.stringify(OV));
    SP.pool = {pools: [{id: "p1", label: "共有池", host_id: "pool:p1", exclusive: true, online: 1, total: 1, free_gpus: 1, gpus: 2, running: 1, queued: 0,
      queue: {lists: 1, claims: {}, backlog: 2}, members: ["*"], hosts: []}]};
    const CP = ovCtx(SP, RR);
    const homeP = page(CP, "#/");
    has(homeP, 'class="hpool-strip"', "总览算力池应以一行水位条并入主机概况");
    const hStrip = (homeP.match(/<div class="hpool-strip">[\s\S]*?<\/div><a/) || [""])[0];
    ok(!hStrip.includes('data-help="pool_mode"'), "总览算力池条旁不再错挂 pool_mode 问号");
    has(homeP, "空 <b>1</b>/2 卡", "总览算力池水位条应展示空闲/总卡数");
    has(tips(homeP), "共享清单积压 2 行", "单池积压行数收进负载灯提示");
    ok(!homeP.includes("积压 <b>2</b> 行"), "快捷条不重复展示积压数字");
    has(homeP, 'href="#/pool">算力池详情 →</a>', "总览算力池水位条应附详情入口");
    ok(!homeP.includes("未落机") && !homeP.includes("窃取") && !/class="hpool-strip"[\s\S]*?(?:落机|窃取)/.test(homeP), "总览算力池不该再写落机、窃取");
    const poolP = page(CP, "#/pool");
    ok(!poolP.includes('data-help="pool_mode"'), "算力池卡头不再冗余挂载 pool_mode 问号");
    has(poolP, "共享清单 1 条；积压 2 行", "池页写共享队列统计");
    // P1-8（已由 #357 项目抽屉「可用算力」取代）：项目抽屉上半区「可用算力」包含模式切换与借用机只读区
    const CA = accCtx(JSON.parse(JSON.stringify(OV)), ADMIN_ME, "#/p/proj-b/manage");
    const dCs = drw(CA, "#/p/proj-b/manage");
    has(dCs, '<div class="cs-box" id="csbox-proj-b">', "项目抽屉应包含可用算力配置区");
    has(dCs, "自动关联的借用主机（只读）", "项目抽屉应包含借用机只读展示区");
    // P2-10 / #789：总览告警宽屏默认前 5 条折叠（窄屏前 3 条）、可展开；storage.js 归属 select 补紧凑样式；project.js 归属表单包入 .aform
    const SAL = JSON.parse(JSON.stringify(OV));
    SAL.projects[0].alert_msgs = ["告警1", "告警2", "告警3", "告警4", "告警5", "告警6", "告警7"];
    const CAL = ovCtx(SAL, RR);
    const hFold = page(CAL, "#/");
    has(hFold, 'class="alerts" id="home-alerts"', "默认收起态告警框不应带 al-open");
    has(hFold, 'class="al-it al-more"', "超过 5 条的告警应标记 .al-more 默认收起");
    has(hFold, 'data-alexp aria-expanded="false"');
    run(CAL, "AL_EXP = true; render(false)");
    const hOpen = el(CAL, "view").innerHTML;
    has(hOpen, 'class="alerts al-open" id="home-alerts"', "展开态告警框应带 al-open");
    has(hOpen, 'data-alexp aria-expanded="true"');
    has(hOpen, "收起告警");
    // storage.js filterMenu 样式与 project.js 归属表单 .aform
    const dOwn = run(A, 'diskOwner("ME")');
    if (dOwn.includes("data-dkown")) has(dOwn, 'class="btn fm-btn fm-sm" data-fmenu="dkown:');
    page(A, "#/p/proj-a/manage"); run(A, 'pjAct("owner", "proj-a")');
    has(el(A, "drwp").innerHTML, '<div class="aform acc-pop-form"><label>归属给谁<select class="ain" data-owner', "归属表单应包入 .aform");
    // 总览时间线 GPU/CPU 分车道紧凑密度：单行高 15px、同主机行零间隙
    const OT = ovCtx(clone(OV), RR); page(OT, "#/");
    run(OT, `D.occ["srv-a"].push({p: "proj-a", n: "cpu_job", lane: "CPU", t0: ${NOW - 1800}, t1: ${NOW + 1800}, g: [], st: "run"}); drawTimeline()`);
    const tlH = Number((el(OT, "tlbox").innerHTML.match(/<svg[^>]*height="([^"]+)"/) || [])[1]);
    ok(run(OT, "OCC_CARD_LAY.base") === 15 && tlH > 0 && tlH < 120, `总览时间线应紧凑：base=${run(OT, "OCC_CARD_LAY.base")}, svgH=${tlH}`);
    // 账号表单 data-pop-field 的 change 事件：文本框失焦不触发重绘，radio 仅更新草稿不重绘
    const AT = accCtx(OV, ADMIN_ME, "#/me/tokens"); run(AT, "ACC.at.me = 1");
    page(AT, "#/me/tokens"); run(AT, 'accAct("open-tok")');
    run(AT, "RN = 0; ORIG_R = render; render = (...a) => { RN++; return ORIG_R(...a); }");
    fire(AT, "change", {type: "text", value: "新名称", dataset: {popField: "tokn"}, classList: {contains: () => false}});
    const rText = run(AT, "RN");
    fire(AT, "change", {type: "radio", value: "admin", dataset: {popField: "toks"}, classList: {contains: () => false}});
    const rRadio = run(AT, "RN"), toks = run(AT, "POP.draft.toks");
    run(AT, "render = ORIG_R");
    ok(rText === 0 && rRadio === 0 && toks === "admin", `data-pop-field change 不应重建表单且应更新 radio 草稿：rText=${rText}, rRadio=${rRadio}, toks=${toks}`);
  });
  t("overview", "#257 多主机（8 台+）：总览时间线隐藏空闲卡与按池筛选、主机表按池分组折叠与 >=4 卡紧凑列、侧边栏 >6 台按池二级折叠", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const base = JSON.parse(JSON.stringify(OV.hosts[0]));
    const mkGpu = (i, used) => ({i, uuid: `GPU-${i}`, name: "GPU-X", used, total: 24576, util: used > 1000 ? 60 : 0});
    const mkHost = (id, label, poolId, poolLabel, nGpu, up = true, err = null) => {
      const h = JSON.parse(JSON.stringify(base));
      h.id = id; h.label = label; h.pool_id = poolId || null; h.pool_label = poolLabel || null;
      h.worker_up = up; h.error = err;
      h.status.info.gpus = Array.from({length: nGpu}, (_, i) => mkGpu(i, i === 0 && id === "srv-p1" ? 12000 : 100));
      h.busy = h.status.info.gpus.map(g => ({i: g.i, now: g.util, m10: g.util, h1: g.util, cov: 3600}));
      h.status.running = []; h.status.waiting = []; h.status.external = [];
      return h;
    };
    // 构造 8 台主机：alpha 池 4 台（含 1 台 4 卡主机 srv-p1、1 台有告警的 srv-p4），beta 池 3 台，未入池 1 台
    S.hosts = [
      mkHost("srv-p1", "节点 P1", "alpha", "Alpha 池", 4, true),
      mkHost("srv-p2", "节点 P2", "alpha", "Alpha 池", 2, true),
      mkHost("srv-p3", "节点 P3", "alpha", "Alpha 池", 2, true),
      mkHost("srv-p4", "节点 P4", "alpha", "Alpha 池", 2, false, "ssh timeout"),
      mkHost("srv-b1", "节点 B1", "beta", "Beta 池", 2, true),
      mkHost("srv-b2", "节点 B2", "beta", "Beta 池", 2, true),
      mkHost("srv-b3", "节点 B3", "beta", "Beta 池", 2, true),
      mkHost("srv-u1", "独立节点 U1", null, null, 2, true),
    ];
    // 仅 srv-p1 的卡 0 与 srv-b1 的卡 0 有任务占用，其余 16 张卡在当前窗口空闲（总计 18 张卡 > 12）
    S.occ = {
      "srv-p1": [{p: "proj-a", n: "job_alpha", st: "run", g: [0], t0: NOW - 1800, t1: NOW + 3600}],
      "srv-b1": [{p: "proj-b", n: "job_beta", st: "plan", g: [0], t0: NOW + 600, t1: NOW + 4200}],
    };
    const C = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js"});
    const homeHtml = el(C, "view").innerHTML;
    clean(homeHtml, "#257 多主机总览");

    // 1. 总览主机概况（#257 + #404 + #415 + #789）：默认高密度紧凑行 .hrows，按算力池分组折叠头（带在线/卡数汇总）+ 4px 水平显存微条；一键切卡片模式复用 .hwall / .hc
    has(homeHtml, 'class="hrows"', "总览默认应渲染紧凑主机列表 .hrows");
    has(homeHtml, 'class="hrow"', "总览默认主机应渲染 .hrow 紧凑行");
    has(homeHtml, 'data-pfold="tbl:alpha"', "alpha 池分组头");
    has(homeHtml, "在线 3/4 台 · 10 卡", "alpha 池汇总");
    has(homeHtml, 'data-pfold="tbl:beta"', "beta 池分组头");
    has(homeHtml, 'class="bar xs hrow-bar"', "总览主机 GPU 行应使用 4px 极细水平显存微条");
    ok(!homeHtml.includes('class="gt'), "总览主机卡片不应再堆叠厚重 gpuTiles 竖柱阵");
    // 一键切换卡片模式，复用唯一 hostCard 墙
    clickOn(C, "[data-hact]", {hact: "host-mode", v: "card"});
    const cardHtml = el(C, "view").innerHTML;
    has(cardHtml, 'class="hwall"', "切到卡片模式应渲染主机卡片墙 .hwall");
    has(cardHtml, 'class="hc"', "切到卡片模式应渲染 .hc 卡片");
    clickOn(C, "[data-hact]", {hact: "host-mode", v: "compact"});
    // 补充 8 卡与无 GPU 形态检查：8 卡紧凑单行卡数+显存+细条，无 GPU 渲染紧凑提示
    const S8 = JSON.parse(JSON.stringify(S));
    S8.hosts = [
      mkHost("srv-8g", "八卡节点", null, null, 8, true),
      mkHost("srv-0g", "纯 CPU 节点", null, null, 0, true),
    ];
    const C8 = mkCtx(ovSrc, S8, {hash: "#/", filename: "overview.js"});
    const h8 = el(C8, "view").innerHTML;
    clean(h8, "#415 8 卡与无 GPU 主机卡片");
    has(h8, "8卡", "8 卡主机应紧凑展示卡数");
    has(h8, 'class="bar xs hrow-bar"', "8 卡主机应使用 4px 水平显存微条");
    has(h8, "无 GPU（仅 CPU）", "无 GPU 主机应显示紧凑无 GPU 提示");
    has(homeHtml, 'data-fscope="home" data-pfold="tbl:alpha"', "总览分组使用本页折叠状态");
    // 点击折叠 alpha 池
    clickOn(C, "[data-pfold]", {pfold: "tbl:alpha", fscope: "home"});
    const foldedHtml = el(C, "view").innerHTML;
    has(foldedHtml, "（已折叠）", "折叠后池头提示");
    ok(!foldedHtml.includes('data-go="#/host-drw/srv-p1"'), "折叠后 alpha 池主机行应隐藏");
    has(foldedHtml, 'data-go="#/host-drw/srv-b1"', "未折叠的 beta 池主机行仍在");
    const hostsHtml = page(C, "#/hosts");
    has(hostsHtml, 'data-fscope="hosts" data-pfold="tbl:alpha"', "主机分组使用本页折叠状态");
    has(hostsHtml, 'data-go="#/host-drw/srv-p1"', "总览折叠 alpha 后主机页仍展开");
    clickOn(C, "[data-pfold]", {pfold: "tbl:beta", fscope: "hosts"});
    ok(!el(C, "view").innerHTML.includes('data-go="#/host-drw/srv-b1"'), "主机页折叠 beta");
    const backHome = page(C, "#/");
    has(backHome, 'data-go="#/host-drw/srv-b1"', "主机页折叠 beta 后总览仍展开");
    ok(!backHome.includes('data-go="#/host-drw/srv-p1"'), "切回总览仍折叠 alpha");
    // 再次点击展开
    clickOn(C, "[data-pfold]", {pfold: "tbl:alpha", fscope: "home"});
    has(el(C, "view").innerHTML, 'data-go="#/host-drw/srv-p1"', "再次点击应重新展开");

    // 2. 总览任务时间线：> 12 行默认隐藏空闲卡（16 张空闲卡，开关收进顶栏「显示 ▾」菜单）+ 按算力池筛选
    const ctl1 = el(C, "tlctl").innerHTML, tl1 = el(C, "tlbox").innerHTML;
    has(ctl1, "已隐藏 16 张空闲卡（可在「显示 ▾」展开）", "默认隐藏空闲卡轻提示");
    const dispMenu1 = run(C, '(() => { const old = POP; POP = {k: "menu:home-tasks-disp", id: ""}; const s = home(); POP = old; return s; })()');
    has(dispMenu1, 'class="pm-item on" role="menuitem" data-tlidle', "「显示 ▾」菜单含隐藏空闲卡勾选项");
    has(ctl1, 'data-tlpool="alpha"', "按池筛选按钮 alpha");
    has(ctl1, 'data-tlpool="beta"', "按池筛选按钮 beta");
    has(tl1, "srv-p1 卡 0", "活跃卡保留");
    has(tl1, "srv-b1 卡 0", "活跃卡保留");
    ok(!tl1.includes("srv-p2 卡 0"), "空闲卡已隐藏");
    // 点击展开空闲卡 -> 18 行全部显示，且高度 > 400 触发双刻度轴
    clickOn(C, "[data-tlidle]", {});
    const ctl2 = el(C, "tlctl").innerHTML, tl2 = el(C, "tlbox").innerHTML;
    ok(!ctl2.includes("已隐藏 16 张空闲卡"), "展开后不再显示已隐藏提示");
    has(tl2, "srv-p2 卡 0", "展开后显示空闲卡");
    // 切回隐藏并按 beta 池筛选（beta 池仅 6 张卡 <= 12，菜单与时间线共用 tlVisibleState 均不再展示隐藏空闲卡开关）
    clickOn(C, "[data-tlidle]", {});
    clickOn(C, "[data-tlpool]", {tlpool: "beta"});
    const tlBeta = el(C, "tlbox").innerHTML;
    has(tlBeta, "srv-b1 卡 0", "beta 池主机保留");
    ok(!tlBeta.includes("srv-p1 卡 0"), "筛选 beta 池后不显示 alpha 主机");
    const dispBeta = run(C, '(() => { const old = POP; POP = {k: "menu:home-tasks-disp", id: ""}; const s = home(); POP = old; return s; })()');
    ok(!dispBeta.includes("data-tlidle"), "按 beta 池筛选后总卡行 ≤ 12，「显示 ▾」菜单必须同步隐藏「隐藏空闲卡」项");
    clickOn(C, "[data-tlpool]", {tlpool: ""});
    const dispAll = run(C, '(() => { const old = POP; POP = {k: "menu:home-tasks-disp", id: ""}; const s = home(); POP = old; return s; })()');
    has(dispAll, "data-tlidle", "切回全部池后「显示 ▾」菜单应同步恢复「隐藏空闲卡」项");

    // 3. 侧边栏（#1377）：移除具体主机展开列表，保留顶层统一「主机」入口（含状态红点）与下方「项目」列表
    const side1 = el(C, "side").innerHTML;
    clean(side1, "#257/#1377 侧边栏精简");
    ok(!side1.includes('data-sec="host"'), "侧边栏不再展开具体主机列表（#1377）");
    ok(!side1.includes('class="npool') && !side1.includes('data-pfold="side:'), "侧边栏不得再有二级池折叠 .npool / data-pfold=side");
    has(side1, 'href="#/hosts"', "侧边栏顶层保留统一「主机」入口");
    has(side1, 'data-sec="proj"', "侧边栏聚焦「项目」列表");
    // 无任何主机含 lease_end 时，总览隐藏「最早到期租期」KPI 卡，网格从 k4 切为 k3
    const SNoLease = JSON.parse(JSON.stringify(S));
    for (const h of SNoLease.hosts) delete h.lease_end;
    const CNoLease = mkCtx(ovSrc, SNoLease, {hash: "#/", filename: "overview.js"});
    const hNoLease = el(CNoLease, "view").innerHTML;
    clean(hNoLease, "#756/#1136 无租期主机 3 列 KPI");
    has(hNoLease, 'class="kpis k3"', "无租期主机时 KPI 应切为 k3");
    ok(!hNoLease.includes("最早到期租期"), "无租期主机时不应显示「最早到期租期」KPI 卡");

    // 4. 恶意池名转义
    const SE = JSON.parse(JSON.stringify(S));
    SE.hosts[0].pool_label = "池" + BAD;
    const CE = mkCtx(ovSrc, SE, {hash: "#/", filename: "overview.js"});
    clean(el(CE, "view").innerHTML, "#257 恶意池名总览");
    clean(el(CE, "side").innerHTML, "#257 恶意池名侧栏");
    clean(el(CE, "tlctl").innerHTML, "#257 恶意池名时间线筛选");
  });
  t("overview", "#1855 总览时间线与 groupHostsByPool 按算力池优先排序，未入池主机排在最后", () => {
    const S = JSON.parse(JSON.stringify(OV));
    const base = JSON.parse(JSON.stringify(OV.hosts[0]));
    const mkHost = (id, label, poolId, poolLabel) => {
      const h = JSON.parse(JSON.stringify(base));
      h.id = id; h.label = label; h.pool_id = poolId || null; h.pool_label = poolLabel || null;
      h.worker_up = true; h.error = null;
      h.status.info.gpus = [{i: 0, uuid: `GPU-${id}-0`, name: "GPU-X", used: 4000, total: 24576, util: 40}];
      h.busy = [{i: 0, now: 40, m10: 40, h1: 40, cov: 3600}];
      h.status.running = []; h.status.waiting = []; h.status.external = [];
      return h;
    };
    // 交错配置：池 A 主机1 -> 未入池主机 -> 池 B 主机 -> 池 A 主机2
    S.hosts = [
      mkHost("srv-a1", "节点 A1", "alpha", "Alpha 池"),
      mkHost("srv-u1", "独立 U1", null, null),
      mkHost("srv-b1", "节点 B1", "beta", "Beta 池"),
      mkHost("srv-a2", "节点 A2", "alpha", "Alpha 池"),
    ];
    S.pool = {
      pools: [
        {id: "alpha", label: "Alpha 池", host_id: "pool:alpha", total: 2, hosts: ["srv-a1", "srv-a2"], queue: {lists: 0, items: []}},
        {id: "beta", label: "Beta 池", host_id: "pool:beta", total: 1, hosts: ["srv-b1"], queue: {lists: 0, items: []}},
      ],
    };
    S.occ = {
      "srv-a1": [{p: "proj-a", n: "run_a1", st: "run", g: [0], t0: NOW - 600, t1: NOW + 1800}],
      "srv-a2": [{p: "proj-a", n: "run_a2", st: "run", g: [0], t0: NOW - 600, t1: NOW + 1800}],
      "srv-b1": [{p: "proj-b", n: "run_b1", st: "run", g: [0], t0: NOW - 600, t1: NOW + 1800}],
      "srv-u1": [{p: "proj-a", n: "run_u1", st: "run", g: [0], t0: NOW - 600, t1: NOW + 1800}],
      "pool:alpha": [{p: "proj-a", n: "wait_alpha", st: "plan", g: [], pool_plan: true, gpu_n: 1, t0: NOW + 600, t1: NOW + 2400}],
      "pool:beta": [{p: "proj-b", n: "wait_beta", st: "plan", g: [], pool_plan: true, gpu_n: 1, t0: NOW + 600, t1: NOW + 2400}],
    };
    const C = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js"});
    // 1. groupHostsByPool 顺序：[池 A, 池 B, 其他主机]，且各池内部保持首次出现顺序
    const grps = run(C, `groupHostsByPool(D.hosts).map(g => ({key: g.key, label: g.label, pool: g.pool, ids: g.hosts.map(h => h.id)}))`);
    ok(JSON.stringify(grps) === JSON.stringify([
      {key: "p:alpha", label: "Alpha 池", pool: true, ids: ["srv-a1", "srv-a2"]},
      {key: "p:beta", label: "Beta 池", pool: true, ids: ["srv-b1"]},
      {key: "", label: "其他主机", pool: false, ids: ["srv-u1"]},
    ]), `groupHostsByPool 输出顺序错误：${JSON.stringify(grps)}`);
    // 2. 总览时间线「全部」视图行顺序：池 A 主机 → Alpha 池待领 → 池 B 主机 → Beta 池待领 → 未入池主机
    const tl = el(C, "tlbox").innerHTML;
    const markers = ["srv-a1 卡 0", "srv-a2 卡 0", "Alpha 池 池待领", "srv-b1 卡 0", "Beta 池 池待领", "srv-u1 卡 0"];
    const pos = markers.map(m => tl.indexOf(m));
    ok(pos.every(i => i >= 0) && pos.every((i, idx) => idx === 0 || i > pos[idx - 1]),
      `总览时间线「全部」视图渲染顺序错误：${JSON.stringify(markers.map((m, idx) => [m, pos[idx]]))}`);
    // 3. 池筛选按钮顺序与总览/主机页分组头顺序一致
    const ctl = el(C, "tlctl").innerHTML;
    const btnPos = ['data-tlpool=""', 'data-tlpool="alpha"', 'data-tlpool="beta"', 'data-tlpool="__other__"'].map(m => ctl.indexOf(m));
    ok(btnPos.every(i => i >= 0) && btnPos.every((i, idx) => idx === 0 || i > btnPos[idx - 1]),
      `池筛选按钮顺序错误：${JSON.stringify(btnPos)}`);
    const homeHtml = el(C, "view").innerHTML;
    const hPos = ['data-pfold="tbl:alpha"', 'data-pfold="tbl:beta"', 'data-pfold="tbl:__other__"'].map(m => homeHtml.indexOf(m));
    ok(hPos.every(i => i >= 0) && hPos.every((i, idx) => idx === 0 || i > hPos[idx - 1]),
      `总览主机分组头顺序错误：${JSON.stringify(hPos)}`);
    const hostsHtml = page(C, "#/hosts");
    const hpPos = ['data-pfold="tbl:alpha"', 'data-pfold="tbl:beta"', 'data-pfold="tbl:__other__"'].map(m => hostsHtml.indexOf(m));
    ok(hpPos.every(i => i >= 0) && hpPos.every((i, idx) => idx === 0 || i > hpPos[idx - 1]),
      `主机页分组头顺序错误：${JSON.stringify(hpPos)}`);
    // 4. 抽屉切台顺序与单主机页 showHost=false 不受影响
    const hOrder = run(C, "hostOrder()");
    ok(JSON.stringify(hOrder) === JSON.stringify(["srv-a1", "srv-a2", "srv-b1", "srv-u1"]), `hostOrder 顺序错误：${JSON.stringify(hOrder)}`);
    const singleIds = run(C, "tlVisibleState(D.hosts, false).visHs.map(h => h.id)");
    ok(JSON.stringify(singleIds) === JSON.stringify(["srv-a1", "srv-u1", "srv-b1", "srv-a2"]), `单主机模式应保持原序：${JSON.stringify(singleIds)}`);
  });
  t("overview", "#367 全站分段条定宽 .bar-fill（无 gap/无 0% 细线/多段无溢出）与主机页实测条/记账竖标分离", () => {
    // 1. 唯一实现与 CSS 规范：segBar 在 common.js 只定义一次；.bar 与 .meter 去掉 gap: 2px，使用 .bar-fill 定宽 + inset 1px 分隔
    const ovDefs = defs(ovSrc, "segBar"), pgDefs = defs(pgSrc, "segBar");
    ok(ovDefs.length === 1 && pgDefs.length === 1 && ovDefs[0] === pgDefs[0], "segBar 应只在 common.js 定义一次并内联进两页");
    ok(!/\.bar\s*\{[^}]*gap:\s*2px/.test(ovHtml), "overview.html .bar 不应再有 gap: 2px");
    ok(!/\.meter\s*\{[^}]*gap:\s*2px/.test(pgHtml), "page.html .meter 不应再有 gap: 2px");
    has(ovHtml, ".bar-fill {", "overview.html 应定义 .bar-fill");
    has(ovHtml, ".bar > b.acct-mark", "overview.html 应定义记账竖标 .bar > b.acct-mark");
    has(pgHtml, ".meter .bar-fill", "page.html 应定义 .meter .bar-fill");

    // 2. segBar 单元契约：过滤 w <= 0 与非有限值、0% 不渲染 .bar-fill / <i>、总宽严格等于 Math.min(100, sumW)%、35 段总宽封顶不溢出
    const emptyBar = run(O, `segBar([{w: 0, bg: "red"}, {w: -5, bg: "blue"}, {w: NaN, bg: "green"}], {cls: "bar thin"})`);
    ok(!emptyBar.includes("bar-fill") && !emptyBar.includes("<i"), "全空/0% 段不应渲染 .bar-fill 或 <i>");
    const exactBar = run(O, `segBar([{w: 12.5, bg: "#111"}, {w: 0, bg: "#222"}, {w: 25.5, bg: "#333"}], {cls: "bar big"})`);
    has(exactBar, '<span class="bar-fill" style="width:38%">', "总宽应严格等于有效段之和 38%");
    has(exactBar, "flex:12.5 1 0", "子段应按 flex 权重分配而非 width:%");
    has(exactBar, "flex:25.5 1 0", "有效第二段应按 flex 权重分配");
    has(exactBar, "background-color:#111", "子段应只设 background-color，避免 background 简写覆盖 .ovr/.hatch/.resv 条纹背景图");
    ok(!exactBar.includes(";background:"), "子段不应使用 background 简写覆盖 background-image");
    ok((exactBar.match(/<i\b/g) || []).length === 2, "0% 空段应被过滤");
    const manyBar = run(O, `segBar(Array.from({length: 35}, (_, i) => ({w: 1, bg: "#444"})), {cls: "bar big"})`);
    has(manyBar, '<span class="bar-fill" style="width:35%">', "35 段各 1% 的总宽应严格为 35%，不因 gap/min-width 撑宽");
    const capBar = run(O, `segBar([{w: 70, bg: "#111"}, {w: 60, bg: "#222"}], {cls: "bar big"})`);
    has(capBar, '<span class="bar-fill" style="width:100%">', "段宽之和超过 100% 时 .bar-fill 总宽应封顶 100%");

    // 3. 主机页实测条与记账预留分离（方案 A）：
    // 构造合成快照：
    //   - GPU 0：48 GiB，两项目同名任务（alpha/run1 实测 10 GiB、记账 26 GiB；beta/run1 实测 2 GiB、记账 2 GiB）+ 外部 0.5 GiB；
    //     总实测 12.5 GiB（26.04%），记账 28.5 GiB（59.375%）
    //   - 内存：100 GiB，任务实测 15 GiB、记账 35 GiB（预留 20 GiB）；先测大页缓存场景（anon=20, used=50 → acctRam=40 <= used=50，不应画 acct-mark）；
    //     再测低页缓存场景（anon=25, used=30 → acctRam=45 > used=30，应在 45% 画 acct-mark）
    //   - CPU：16 核，任务实测 2 核、记账 6 核（预留 4 核），cpu_used=2 核（其他进程 0 核应过滤），记账位置 6/16=37.5%
    const OV367 = structuredClone(OV);
    const h = OV367.hosts.find(x => x.id === "srv-a");
    h.status.info.gpus = [{i: 0, uuid: "GPU-367-0", name: "RTX 4090", used: 12800, total: 49152, util: 50}];
    h.status.gpu_procs = [
      {hpid: 9001, pid: 1001, mb: 10240, uuid: "GPU-367-0", comm: "python", owner: "job", project: "alpha", job: "same_name"},
      {hpid: 9002, pid: 1002, mb: 2048, uuid: "GPU-367-0", comm: "python", owner: "job", project: "beta", job: "same_name"},
    ];
    h.status.running = [
      {project: "alpha", name: "same_name", root: "/r/a", queue: "q", src: "worker", t0: NOW - 120, pid: 1001, gpus: ["GPU-367-0"],
        use: {vram: 10240, vram_peak: 10240, ram: 15, ram_peak: 15, cores: 2.0, nproc: 1},
        acct: {vram: 26624, ram: 35, cpu: 6.0}, est: {vram: 26, ram: 35, cpus: 6, src: "历史峰值", ram_src: "历史峰值", cpu_src: "清单提示"}},
      {project: "beta", name: "same_name", root: "/r/b", queue: "q", src: "worker", t0: NOW - 120, pid: 1002, gpus: ["GPU-367-0"],
        use: {vram: 2048, vram_peak: 2048, ram: 0, ram_peak: 0, cores: 0, nproc: 1},
        acct: {vram: 2048, ram: 0, cpu: 0}, est: null},
    ];
    h.status.external = [];
    h.status.info.mem = {used: 50, anon: 20, limit: 100, src: "cgroup"};
    h.status.info.cpu_used = 2.0;
    h.status.info.cpu_quota = 16;
    h.status.storage = {local: {}};
    const O367 = ovCtx(OV367, RR);
    const hh = page(O367, "#/host/srv-a");
    clean(hh, "#367 host page high cache");

    // 资源卡图例更新：用竖标标记账位置，不再写「淡色：记账预留、单格临时」
    has(hh, "竖标：记账位置（含预留）", "主机页图例应改为说明记账竖标");
    ok(!hh.includes("淡色：记账预留"), "主机页图例不应再写淡色记账预留");

    // GPU 行：无 resv 淡色段；alpha 只算 10 GiB、beta 只算 2 GiB（项目名校验生效，不串算）；存在 acct-mark 在 59.375%
    const gpuRes = run(O367, `gpuSegs(D.hosts.find(x => x.id === "srv-a"), D.hosts.find(x => x.id === "srv-a").status.info.gpus[0])`);
    ok(!gpuRes.segs.some(s => s.cls === "resv"), "GPU 实测条不应串联 resv 记账预留段");
    const gpuSum = gpuRes.segs.reduce((a, s) => a + s.w, 0);
    ok(Math.abs(gpuSum - 100 * 12800 / 49152) < 0.05, `GPU 实测段总宽应精确等于实际占用占比，实际 ${gpuSum}`);
    has(gpuRes.mark, 'class="acct-mark"', "GPU 存在记账预留时应渲染 acct-mark 竖标");
    has(gpuRes.mark, `left:${100 * (12800 + 16384) / 49152}%`, "GPU 记账竖标应定位在 (used + resv) / total");
    has(gpuRes.mark, "same_name：记账还没占上的", "GPU 记账竖标悬停应含任务预留明细");

    // 内存行（大页缓存 anon=20, used=50, resv=20 → 放行口径 40 <= 实际 50）：不叠加页缓存，且 acctPct <= sumW 不画 acct-mark
    const memHigh = run(O367, `memSegs(D.hosts.find(x => x.id === "srv-a"))`);
    ok(!memHigh.segs.some(s => s.cls === "resv"), "内存实测条不应串联 resv 记账预留段");
    const memHighSum = memHigh.segs.reduce((a, s) => a + s.w, 0);
    ok(Math.abs(memHighSum - 50) < 0.05, `内存实测段总宽应精确等于 used/limit=50%，实际 ${memHighSum}`);
    ok(memHigh.mark === "", "内存放行口径 (anon+resv=40) 未超过实际 used(50) 时不应画 acct-mark");

    // 内存行（低页缓存 anon=25, used=30, resv=20 → 放行口径 45 > 实际 30）：在 45% 画 acct-mark（绝不是 used+resv=50%）
    run(O367, `D.hosts.find(x => x.id === "srv-a").status.info.mem = {used: 30, anon: 25, limit: 100, src: "cgroup"};`);
    const memLow = run(O367, `memSegs(D.hosts.find(x => x.id === "srv-a"))`);
    has(memLow.mark, 'class="acct-mark" style="left:45%"', "内存记账竖标应按放行口径 anon+resv=45% 定位（不叠加页缓存）");
    has(memLow.mark, "不含页缓存", "内存记账竖标提示应说明不含页缓存");

    // CPU 行：过滤 0 核“其他进程”空段，且在 37.5% 画 acct-mark
    const hhLow = page(O367, "#/host/srv-a");
    clean(hhLow, "#367 host page low cache");
    ok(!hhLow.includes("其他进程 0"), "CPU 行应过滤 0 核其他进程空段");
    has(hhLow, 'class="acct-mark" style="left:37.5%"', "CPU 记账竖标应定位在 (2+4)/16 = 37.5%");
    has(hhLow, "same_name：记账还没占上的 4.0 核", "CPU 记账竖标悬停应含预留核数明细");

    // 4. 全站其他分段条（fbar / useBar / tallyBar / page.html .meter）均使用 .bar-fill
    const fleetHtml = page(O, "#/hosts/scm/srv/srv-b");
    has(fleetHtml, 'class="bar-fill"', "组内服务器抽屉 fbar 应走 .bar-fill");
    const projHtml = page(O, "#/p/alpha");
    clean(projHtml, "#367 project overview");
    const P367 = mkCtx(pgSrc, PJ, {filename: "page.js"});
    run(P367, `EV = ${JSON.stringify(EVN)}; render();`);
    const pgOut = el(P367, "app").innerHTML;
    clean(pgOut, "#367 page.html");
    has(pgOut, '<div class="meter"', "项目页应渲染 .meter");
    has(pgOut, 'class="bar-fill"', "项目页 .meter 应走 .bar-fill");

    // 5. 恶意字符串在记账竖标 tip 中转义
    const OVE367 = structuredClone(OV367);
    OVE367.hosts.find(x => x.id === "srv-a").status.running[0].name = "job" + BAD;
    const OE367 = ovCtx(OVE367, RRE);
    clean(page(OE367, "#/host/srv-a"), "#367 evil job name in acct-mark");
  });

  ta("overview", "#474 总览与算力池主机卡片统一就地打开右侧详情抽屉及集群/算力池/借用机抽屉渲染", async () => {
    const {ovSrc, OV, OVE, OVS, RRE, ADMIN_ME, accCtx} = ctx;
    let hostMetaCalls = 0;
    const fx = async url => {
      if (String(url).includes("api/hosts")) { hostMetaCalls++; return {ok: true, status: 200, json: async () => ({hosts: []})}; }
      return {ok: true, status: 200, json: async () => ({})};
    };
    const S = structuredClone(OV);
    S.hosts[0].pool_id = "pool-a";
    S.hosts[0].pool_label = "公共池 A";
    S.hosts[0].pool_exclusive = true;
    const C = mkCtx(ovSrc, S, {hash: "#/", filename: "overview.js", me: ADMIN_ME, fetch: fx});

    // 1. 总览页主机卡片 .hc 与侧栏主机统一使用 #/host-drw/<id>（#780）
    const homeHtml = el(C, "view").innerHTML;
    clean(homeHtml, "#474 总览页");
    has(homeHtml, 'data-go="#/host-drw/srv-a"', "总览主机卡片应指向就地抽屉 #/host-drw/srv-a");
    ok(!el(C, "side").innerHTML.includes('data-sec="host"'), "侧边栏不再展开具体主机列表（#1377）");

    // 2. 总览页打开算力池集群机抽屉：底页保持 #/，不请求独立主机 api/hosts，复用 srvNowSec（.rs + 24h/7d）与 .dws/.dw 卡片，不含 SCM 平台按钮
    run(C, 'nav("#/host-drw/srv-a")');
    await new Promise(r => setTimeout(r, 15));
    ok(run(C, `route().kind === "home" && DKEY === "host:srv-a"`), "总览页打开主机抽屉应保持底页为 home");
    ok(el(C, "drw").classList.contains("on"), "总览页点击主机卡应滑出右侧抽屉");
    ok(hostMetaCalls === 0, `集群机/算力池机打开抽屉不应请求独立主机 api/hosts，实际 ${hostMetaCalls} 次`);
    const drwA = el(C, "drwp").innerHTML;
    clean(drwA, "#474 算力池集群机抽屉");
    const drwAMenu = run(C, '(() => { POP = {k: "menu:host-more", id: "srv-a"}; const s = hostDrawer("srv-a"); POP = null; return s; })()');
    has(drwAMenu, 'href="#/host/srv-a"', "抽屉「更多 ▾」菜单应含打开完整主机页链接");
    has(drwAMenu, "打开完整主机页");
    has(drwA, "公共池 A");
    has(drwA, "独占");
    has(drwA, 'class="rs"', "抽屉应复用 srvDrawer 的 .rs 资源条卡片");
    has(drwA, "在跑什么");
    has(drwA, 'class="dws"', "抽屉应复用 .dws / .dw 任务卡片样式");
    has(drwA, 'data-frange="24"', "有 SCM 记录的主机抽屉应复用 24小时/7天 切换");
    has(drwA, 'class="dfold host-details"', "统一主机抽屉应把底层细节折进「细节」折叠");
    has(drwA, "细节（接入方式、平台、上限与实例信息）", "统一主机抽屉细节折叠摘要应写明收纳内容");
    ok(!drwA.includes("防卡顿上限"), "集群机抽屉不应混入防卡顿上限");
    ok(!drwA.includes('data-fop="off"') && !drwA.includes('data-fop="kamark"'), "主机抽屉应省略 SCM 关机/标保活等专属平台操作");
    run(C, "closeDrw()");
    ok(C.location.hash === "#/", "从总览打开的主机抽屉关闭后应停留在 #/");

    // 3. 借用机抽屉渲染统一概况与借用说明，且不请求独立主机元数据
    run(C, 'nav("#/host-drw/srv-b")');
    await new Promise(r => setTimeout(r, 15));
    ok(hostMetaCalls === 0, "借用机打开抽屉不应请求独立主机 api/hosts");
    const drwB = el(C, "drwp").innerHTML;
    clean(drwB, "#474 借用机抽屉");
    has(drwB, "归属与共享"); has(drwB, "借 OWNER"); has(drwB, 'class="rs"');
    has(run(C, '(() => { POP = {k: "menu:host-more", id: "srv-b"}; const s = hostDrawer("srv-b"); POP = null; return s; })()'), 'href="#/host/srv-b"');
    run(C, "closeDrw()");

    // 4. 普通用户看共有池机抽屉：不触发 SCM 曲线与他人详情，走脱敏任务卡片
    const SU = structuredClone(S);
    SU.fleet = null;
    SU.hosts[0].status.running = [{id: "j-other", other: true, project: "", name: "", gpus: [0]}];
    const CU = mkCtx(ovSrc, SU, {hash: "#/", filename: "overview.js", me: {...ADMIN_ME, admin: false, name: "alice", own: []}});
    run(CU, 'nav("#/host-drw/srv-a")');
    const drwU = el(CU, "drwp").innerHTML;
    clean(drwU, "#474 普通用户池机抽屉");
    has(drwU, 'class="rs"'); has(drwU, 'class="dw"'); has(drwU, "他人占用");
    ok(!drwU.includes('data-frange="24"'), "无 SCM 记录的普通用户视角不应渲染 7 天曲线切换");
    run(CU, "closeDrw()");

    // 5. 算力池页打开主机抽屉：底页保持 #/pool，关闭回到 #/pool
    page(C, "#/pool");
    run(C, 'nav("#/host-drw/srv-a")');
    ok(run(C, `route().kind === "pool" && DKEY === "host:srv-a"`), "算力池页打开主机抽屉应保持底页为 pool");
    run(C, "closeDrw()");
    ok(C.location.hash === "#/pool", "从算力池页打开的主机抽屉关闭后应停留在 #/pool");

    // 6. 离线无采样主机：不误报「无 GPU（仅 CPU）」，展示错误原因
    const CS = ovCtx(OVS, RR);
    run(CS, 'nav("#/host-drw/srv-c")');
    const drwOff = el(CS, "drwp").innerHTML;
    clean(drwOff, "#474 离线主机抽屉");
    has(drwOff, "ssh: connect");
    ok(!drwOff.includes("无 GPU（仅 CPU）"), "离线无采样主机不应误报无 GPU");

    // 7. 恶意快照下抽屉渲染安全无未转义标签
    const CE = ovCtx(OVE, RRE);
    run(CE, 'nav("#/host-drw/srv-a")');
    clean(el(CE, "drwp").innerHTML, "#474 恶意快照主机抽屉");

    // 8. 直接访问 #/host-drw/<id>（无 BG）按主机类型回退底页（#780：非池机回退主机页）
    const DPool = accCtx(S, ADMIN_ME, "#/host-drw/srv-a");
    ok(run(DPool, `route().kind === "pool" && DKEY === "host:srv-a"`), "直达算力池机抽屉应回退到 pool 底页");
    const DHosts = accCtx(S, ADMIN_ME, "#/host-drw/srv-b");
    ok(run(DHosts, `route().kind === "hosts" && DKEY === "host:srv-b"`), "直达借用机/普通集群机抽屉应回退到 hosts 底页");

    // 9. Codex P1 回归：首次打开在线 srvDrawer 时，仅由共用组件 srvNowSec 调度 1 次七天曲线加载（不重复安排）
    const serSched = run(C, `(() => {
      delete SER["srv-a"];
      let n = 0;
      const orig = setTimeout;
      setTimeout = fn => { if (String(fn).includes("loadSer")) n++; return 0; };
      try { nav("#/hosts/scm/srv/srv-a"); } finally { setTimeout = orig; }
      return n;
    })()`);
    ok(serSched === 1, `首次打开 srvDrawer 应仅安排 1 次 loadSer，实际 ${serSched} 次`);
  });

  /* ---------- #528 总览轻量化与 hosts[].series / 7 天 occ / disk 明细按需 ETag 懒加载 ---------- */
  ta("overview", "#528 HTTP 轻量化视图按需 etagFetch 补绘、15s 刷新不闪回，离线模式全量零请求", async () => {
    const mkLite = srcSnap => {
      const s = clone(srcSnap);
      for (const h of s.hosts || []) {
        if (Array.isArray(h.series) && h.series.length) { delete h.series; h.series_omitted = true; }
      }
      const cut = s.generated - 48 * H;
      const occ = {};
      for (const [hid, xs] of Object.entries(s.occ || {})) {
        occ[hid] = (xs || []).filter(x => x.st === "run" || x.st === "plan" || x.t1 == null || x.t1 >= cut);
      }
      s.occ = occ;
      s.occ_days = 2;
      if (s.disk) {
        let om = false;
        if ("hist" in s.disk) { delete s.disk.hist; om = true; }
        if (Array.isArray(s.disk.owners)) {
          s.disk.owners = s.disk.owners.map(o => {
            if (!("units" in o)) return o;
            om = true;
            const c = {...o}; delete c.units; return c;
          });
        }
        if (om) s.disk.detail_omitted = true;
      }
      return s;
    };

    const fullOcc = clone(OV.occ || {});
    (fullOcc["srv-a"] ||= []).push({
      p: "proj-a", n: "occ_old_5d", lane: "车道 1",
      t0: NOW - 5 * 86400, t1: NOW - 4.7 * 86400, g: [0], st: "done",
    });
    const fullDisk = clone(OV.disk);
    const fullSerA = clone(OV.hosts.find(h => h.id === "srv-a").series);
    const LITE = mkLite(OV);

    const calls = [];
    const tags = {"api/overview/occ.json?days=7": '"occ-v1"', "api/host/srv-a/series.json": '"ser-v1"', "api/disk/detail.json": '"dk-v1"'};
    const mkFetch = (tagMap, onCall) => (url, opts) => {
      const inm = opts?.headers?.["If-None-Match"] || null;
      onCall.push([url, inm]);
      const tag = tagMap[url];
      if (tag && inm === tag) {
        return Promise.resolve({ok: false, status: 304, headers: {get: k => k.toLowerCase() === "etag" ? tag : null}, json: async () => { throw new Error("304"); }});
      }
      if (url === "api/overview/occ.json?days=7") {
        return Promise.resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? tag : null},
          json: async () => ({occ: fullOcc, days: 7, generated: LITE.generated})});
      }
      if (url === "api/host/srv-a/series.json") {
        return Promise.resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? tag : null},
          json: async () => ({id: "srv-a", series: fullSerA, generated: LITE.generated})});
      }
      if (url === "api/disk/detail.json") {
        return Promise.resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? tag : null},
          json: async () => ({disk: fullDisk, generated: LITE.generated})});
      }
      if (url === "api/users") {
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({users: [], people: [], hosts: []})});
      }
      if (url.startsWith("fleet/person/")) {
        return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({days: [], servers: [], tot: {}})});
      }
      return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({})});
    };

    // 1. 首屏 #/ 默认 near：零按需接口调用、无 NaN/undefined
    const timers = [];
    const C = mkCtx(ovSrc, LITE, {hash: "#/", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch(tags, calls)});
    C.setTimeout = fn => { timers.push(fn); return timers.length; };
    const flushTimers = async () => { while (timers.length) timers.shift()(); await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0)); };
    const homeHtml = page(C, "#/");
    await flushTimers();
    clean(homeHtml, "#528 轻量化首页");
    const lazyCalls = () => calls.filter(([u]) => u.startsWith("api/host/") || u.startsWith("api/overview/occ.json") || u.startsWith("api/disk/detail.json"));
    ok(lazyCalls().length === 0, "默认近景首页不应触发任何按需接口：" + JSON.stringify(lazyCalls()));

    // 2. 切到 7 天时间线：触发 1 次 api/overview/occ.json?days=7（合并在途），到达后局部补绘 5 天前历史条
    run(C, 'TL.cfg.set("tl", "week"); TL.v = null; drawTimeline(); drawTimeline();');
    await flushTimers();
    const occCalls1 = calls.filter(([u]) => u === "api/overview/occ.json?days=7");
    ok(occCalls1.length === 1, "连续两次 drawTimeline 应合并为 1 次 occ 懒加载，实际 " + occCalls1.length);
    has(el(C, "tlbox").innerHTML, "occ_old_5d", "7 天时间线应补绘 5 天前任务条");

    // 3. 模拟 15s 轮询推进 D.generated（D.occ 仍是 2 天裁剪版）：渲染瞬间绝不闪回 2 天，后台带 ETag 刷新命中 304 后停止重试
    const LITE2 = clone(LITE); LITE2.generated = NOW + 15;
    C._LITE2 = LITE2;
    run(C, "D = _LITE2; render(false)");
    has(el(C, "tlbox").innerHTML, "occ_old_5d", "15s 轮询新 2 天快照期间，7 天时间线绝不能闪回 2 天");
    await flushTimers();
    const occCalls2 = calls.filter(([u]) => u === "api/overview/occ.json?days=7");
    ok(occCalls2.length === 2 && occCalls2[1][1] === '"occ-v1"', "新 generated 应携 ETag 校验 7 天 occ：" + JSON.stringify(occCalls2));
    ok(run(C, "TIMELINE_STORE.history.gen === D.generated"), "304 后 TIMELINE_STORE.history.gen 应推进至最新 D.generated");
    run(C, "drawTimeline()");
    await flushTimers();
    ok(calls.filter(([u]) => u === "api/overview/occ.json?days=7").length === 2, "已同步的 generated 不应重复请求 occ");

    // 4. 单机页 #/host/srv-a：首帧显示加载占位，拉取 series + disk detail 后补绘曲线，切 6h/24h 不重发
    const hostFirst = page(C, "#/host/srv-a");
    clean(hostFirst, "#528 单机页加载中占位");
    has(hostFirst, "曲线加载中…", "series 到达前单机页应展示曲线加载占位");
    has(hostFirst, "7 天曲线加载中…", "disk.hist 到达前应展示 7 天共享盘曲线加载占位");
    await flushTimers();
    const hostReady = el(C, "view").innerHTML;
    clean(hostReady, "#528 单机页补绘完成");
    has(hostReady, 'class="spark"', "series 到达后应补绘单机小曲线");
    ok(!hostReady.includes("曲线加载中…"), "series 到达后加载占位应消失");
    const serCount1 = calls.filter(([u]) => u === "api/host/srv-a/series.json").length;
    ok(serCount1 === 1, "单机页应只拉 1 次 series.json，实际 " + serCount1);
    run(C, "RANGE = 6; render(false)");
    await flushTimers();
    ok(calls.filter(([u]) => u === "api/host/srv-a/series.json").length === 1, "切换 6 小时窗口应复用缓存不重发");

    // 5. 共享盘页 #/disk 与人员抽屉：首帧汇总表无 NaN、人员抽屉显加载占位，到达后自动补绘 units 目录表
    const dkCalls = [], dkTimers = [];
    const DK = mkCtx(ovSrc, LITE, {hash: "#/disk", filename: "overview.js", me: ADMIN_ME, fetch: mkFetch(tags, dkCalls)});
    DK.setTimeout = fn => { dkTimers.push(fn); return dkTimers.length; };
    const flushDk = async () => { while (dkTimers.length) dkTimers.shift()(); await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0)); };
    const dkFirst = page(DK, "#/disk");
    clean(dkFirst, "#528 共享盘页首帧");
    const firstOwner = fullDisk.owners.find(o => o.units?.length)?.name;
    ok(!!firstOwner, "测试快照应含带 units 的 owner");
    const pDrwBefore = drw(DK, "#/disk-drw/%40shared/" + encodeURIComponent(firstOwner));
    clean(pDrwBefore, "#528 人员抽屉加载占位");
    has(pDrwBefore, "目录明细加载中…", "units 到达前人员抽屉应显示目录明细加载占位");
    await flushDk();
    ok(dkCalls.filter(([u]) => u === "api/disk/detail.json").length === 1, "共享盘页与人员抽屉应合并拉取 1 次 api/disk/detail.json");
    const pDrwAfter = el(DK, "drwp").innerHTML;
    clean(pDrwAfter, "#528 人员抽屉目录明细补绘完成");
    ok(!pDrwAfter.includes("目录明细加载中…"), "目录明细到达后占位应消失");
    const firstUnit = fullDisk.owners.find(o => o.name === firstOwner).units[0];
    const firstUnitLabel = firstUnit.name || firstUnit.u.split("/").filter(Boolean).pop();
    has(pDrwAfter, firstUnitLabel, "人员抽屉应展示按需加载后的目录名");

    // 6. 离线 file:// 模式（完整内联快照）：全路由零 fetch 直接用内联数据渲染
    const offCalls = [];
    const OFF = mkCtx(ovSrc, {...OV, occ: fullOcc}, {hash: "#/", filename: "overview.js", protocol: "file:", me: ADMIN_ME, fetch: mkFetch(tags, offCalls)});
    OFF.setTimeout = fn => { fn(); return 0; };
    page(OFF, "#/");
    run(OFF, 'TL.cfg.set("tl", "week"); TL.v = null; drawTimeline();');
    has(el(OFF, "tlbox").innerHTML, "occ_old_5d", "离线模式应直接用内联 7 天 occ 绘制");
    const offHost = page(OFF, "#/host/srv-a");
    has(offHost, 'class="spark"', "离线模式应直接用内联 series 绘制单机曲线");
    const offDisk = page(OFF, "#/disk");
    clean(offDisk, "#528 离线共享盘页");
    ok(offCalls.length === 0, "离线 file:// 模式绝不应发出任何按需 HTTP 请求：" + JSON.stringify(offCalls));

    // 7. Codex P2 回归：纯 CPU 主机仅有 2~7 天前历史且近 48h 空闲时，保留时间线加载入口并可切 7 天或按预设自动拉取
    const CPU_LITE = clone(LITE);
    const cpuH = clone(CPU_LITE.hosts.find(h => h.id === "srv-a"));
    cpuH.id = "cpu-only"; cpuH.label = "纯 CPU 主机";
    cpuH.status.info.gpus = [];
    cpuH.status.running = []; cpuH.status.waiting = [];
    cpuH.occ_cpu_omitted = true;
    CPU_LITE.hosts = [cpuH];
    CPU_LITE.occ = {"cpu-only": []};
    const cpuFullOcc = {"cpu-only": [
      {p: "proj-a", n: "cpu_old_4d", lane: "CPU 车道", t0: NOW - 4 * 86400, t1: NOW - 3.8 * 86400, g: [], st: "done"},
    ]};
    const cpuCalls = [], cpuTimers = [];
    const cpuFetch = (url, opts) => {
      cpuCalls.push([url, opts?.headers?.["If-None-Match"] || null]);
      if (url === "api/overview/occ.json?days=7") {
        return Promise.resolve({ok: true, status: 200, headers: {get: k => k.toLowerCase() === "etag" ? '"cpu-occ"' : null},
          json: async () => ({occ: cpuFullOcc, days: 7, generated: CPU_LITE.generated})});
      }
      return Promise.resolve({ok: true, status: 200, headers: {get: () => null}, json: async () => ({})});
    };
    const CC = mkCtx(ovSrc, CPU_LITE, {hash: "#/host/cpu-only", filename: "overview.js", me: ADMIN_ME, fetch: cpuFetch});
    CC.setTimeout = fn => { cpuTimers.push(fn); return cpuTimers.length; };
    const flushCpu = async () => { while (cpuTimers.length) cpuTimers.shift()(); await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0)); };
    const cpuNear = page(CC, "#/host/cpu-only");
    clean(cpuNear, "#528 纯 CPU 主机近景保留时间线入口");
    ok(run(CC, "!!TLH"), "仅有较早 CPU 历史的主机不应隐藏 TLH");
    has(el(CC, "tlbar").innerHTML, "7 天", "纯 CPU 主机应保留「7 天」时间线切换按钮");
    has(el(CC, "tlbox").innerHTML, "近 48 小时无任务记录", "近景为空时应引导切换 7 天查看更早历史");
    // 切到 7 天 → 自动拉取 api/overview/occ.json?days=7 并画出 cpu_old_4d
    run(CC, 'TL.cfg.set("tl", "week"); TL.v = null; drawTimeline();');
    await flushCpu();
    ok(cpuCalls.some(([u]) => u === "api/overview/occ.json?days=7"), "纯 CPU 主机切 7 天应拉取 occ.json?days=7");
    has(el(CC, "tlbox").innerHTML, "cpu_old_4d", "纯 CPU 主机拉回 7 天历史后应渲染 CPU 任务条");
    // 预设已保存为「7 天」直接打开该纯 CPU 主机页：首帧即自动拉取并渲染 cpu_old_4d
    const cpuCalls2 = [], cpuTimers2 = [];
    const CC2 = mkCtx(ovSrc, CPU_LITE, {hash: "#/host/cpu-only", filename: "overview.js", me: ADMIN_ME, fetch: (u, o) => { cpuCalls2.push(u); return cpuFetch(u, o); }});
    CC2.setTimeout = fn => { cpuTimers2.push(fn); return cpuTimers2.length; };
    run(CC2, 'ST.set("ovtl", "week"); TL.v = null;');
    page(CC2, "#/host/cpu-only");
    while (cpuTimers2.length) cpuTimers2.shift()();
    await new Promise(r => setTimeout(r, 0)); await new Promise(r => setTimeout(r, 0));
    ok(cpuCalls2.includes("api/overview/occ.json?days=7"), "预设 7 天打开纯 CPU 主机页应立即自动拉取 occ.json?days=7");
    has(el(CC2, "tlbox").innerHTML, "cpu_old_4d", "预设 7 天首帧拉回后应直接画出 CPU 任务条");
  });
  t("overview", "主机在途平台操作期间连不上不报掉线告警，工作台卡片与抽屉展示温和操作徽标（#562）", () => {
    const S = clone(OV);
    S.hosts[0].error = "ssh: connect timeout";
    S.hosts[0].worker_up = false;
    S.hosts[0].status = null;
    S.hosts[0].op_kind = "renew";
    S.hosts[0].op_label = "续租中";
    S.hosts[0].health = {state: "renew", fails: 0, since: null, why: "正在续租"};
    const C = ovCtx(S, RR);
    const home = page(C, "#/");
    clean(home, "#562 工作台首页续租中");
    has(home, '<span class="badge b-warn"', "续租中应显示温和琥珀徽标");
    has(home, ">续租中</span>", "续租中徽标文案");
    has(home, "续租中，完成后自动恢复", "卡片正文应显示温和恢复提示");
    ok(!home.includes("连不上（ssh: connect timeout）"), "在途操作期间不应产生连不上告警");
    ok(!home.includes('<span class="badge b-bad">连不上</span>'), "在途操作期间不应显示红色连不上徽标");
    const als = run(C, "alertsOf(D.hosts[0])");
    ok(!als.some(a => a.msg.includes("连不上") || a.msg.includes("掉线")), "alertsOf 不应包含连不上/掉线告警：" + JSON.stringify(als));
    ok(run(C, "hostDot(D.hosts[0])") === "var(--warn)", "在途操作期间圆点应为温和琥珀色");
    const hp = page(C, "#/host/" + S.hosts[0].id);
    clean(hp, "#562 主机页续租中");
    has(hp, "续租中，平台操作期间暂时连不上，完成后自动恢复。");
  });

  t("overview", "#789 总览首屏信息层级重构：标准 7 模块顺序与接口、KPI 直达、登录胶囊解耦、项目调度融合（单项目收份额条）、时间线与主机密度记忆及池错误并入告警", () => {
    const S = clone(OV);
    S.my_colab = {balance: 66.0, rate: 1.96, active: 1, updated: NOW - 120, expire_at: "2026-12-20"};
    S.pool = {pools: [{id: "p1", label: "主池", host_id: "pool:p1", exclusive: false, online: 2, total: 2, free_gpus: 1, gpus: 4, running: 3, queued: 1,
      queue: {lists: 2, claims: {}, backlog: 5}, members: ["*"], hosts: ["srv-a", "srv-b"]}]};
    S.fleet.ops.session = {logged_in: true, at: NOW - 3600, until: NOW + 24 * 3600, state: "ok", probe_t: NOW - 300, probe_err: null, lost_at: null, lost_why: null};
    const C = accCtx(S, ADMIN_ME, "#/");
    const h = page(C, "#/");
    clean(h, "#789 重构总览（PC 宽屏）");

    // 1. 标准 6 模块 ID（#1173 Colab 收口入 .hpool-strip 与一级入口 #/colab）与桌面管理员默认首屏顺序
    const modOrder = [...h.matchAll(/data-hmod="([a-z]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(modOrder) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "svc"]),
      "桌面管理员默认总览模块顺序不符（默认 hosts->svc 并隐藏 rec）：" + JSON.stringify(modOrder));
    const hAll = run(C, 'home({hidden: []})');
    const allOrder = [...hAll.matchAll(/data-hmod="([a-z]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(allOrder) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "svc", "rec"]),
      "总览 6 个标准模块顺序不符：" + JSON.stringify(allOrder));
    ok(!h.includes('class="home-sbar"'), "不应再渲染独立整行 .home-sbar 状态微条");
    const idxKpi = hAll.indexOf('id="hmod-kpi"');
    const idxAl = hAll.indexOf('id="home-alerts"');
    const idxProj = hAll.indexOf('id="hmod-projects"');
    const idxTasks = hAll.indexOf('id="hmod-tasks"');
    const idxHosts = hAll.indexOf('id="hmod-hosts"');
    const idxSvc = hAll.indexOf('id="hmod-svc"');
    const idxRec = hAll.indexOf('id="hmod-rec"');
    ok(idxKpi >= 0 && idxKpi < idxAl && idxAl < idxProj && idxProj < idxTasks && idxTasks < idxHosts && idxHosts < idxSvc && idxSvc < idxRec,
      "桌面管理员总览模块位置顺序应严格满足 KPI < 告警 < 项目与调度 < 任务 < 主机概况 < 看板服务 < 记录");

    // 2. 管理员 homeSessionPill 嵌入总览顶栏标题右侧（不再单占一行）；隐藏 hosts 模块时胶囊仍在顶栏
    const topH = el(C, "top").innerHTML, viewH = el(C, "view").innerHTML;
    clean(topH, "#789 总览顶栏");
    ok(!viewH.includes('id="home-psess"'), "homeSessionPill 不应再落在 #view 内容区");
    const idxH1 = topH.indexOf("<h1>调度总览</h1>");
    const idxPsess = topH.indexOf('id="home-psess"');
    const idxSp = topH.indexOf('class="sp"');
    ok(idxH1 >= 0 && idxPsess > idxH1 && idxPsess < idxSp, "homeSessionPill 应嵌入顶栏 <h1>调度总览</h1> 右侧");
    has(ovHtml, ".bar-top:has(.pop) { z-index: 9; }", "顶栏展开浮窗时应抬升 z-index 防被下方卡片遮挡");
    ok(!ovHtml.includes(".home-sbar"), "不再残留旧 .home-sbar 样式规则");
    const hNoHosts = run(C, 'home({hidden: ["hosts", "kpi"]})');
    has(el(C, "top").innerHTML, 'id="home-psess"', "隐藏 hosts/kpi 模块后，顶栏中的平台登录胶囊仍保留");
    has(hNoHosts, 'id="home-alerts"', "隐藏 kpi 后，安全告警框必须始终置顶且不可隐藏");
    ok(hNoHosts.indexOf('id="home-alerts"') < hNoHosts.indexOf('id="hmod-projects"'), "隐藏 kpi 时告警框应置顶于所有模块最前");
    const hReorder = run(C, 'home({order: ["hosts", "projects", "tasks"]})');
    ok(hReorder.indexOf('id="hmod-hosts"') < hReorder.indexOf('id="hmod-projects"'), "home({order}) 应支持为 #790 按序编排模块");

    // 3. KPI 方案 A：全部卡片统一右上角「明细」并经 data-drw="#/kpi/<id>" 打开右侧明细抽屉
    has(h, 'class="kpis k4"', "管理员有租期主机应渲染 4 列 KPI");
    has(h, 'data-drw="#/kpi/compute"', "可用算力 KPI 应打开明细抽屉");
    has(h, 'data-drw="#/kpi/work"', "运行/排队 KPI 应打开明细抽屉");
    has(h, 'data-drw="#/kpi/lease"', "最早到期租期 KPI 应打开全部租期排期抽屉");
    has(h, 'data-drw="#/kpi/alerts"', "告警与健康 KPI 应打开告警明细抽屉");
    ok((h.match(/<span class="kh">明细<\/span>/g) || []).length === 4, "4 张 KPI 卡片右上角应统一带「明细」");

    // 4. 项目与调度融合卡：多项目时展开本人内部分配条；本人仅 1 个活跃项目时一律收起项目条（#832），不再画无意义的 100%/100%
    has(h, 'class="prow-share"', "本人多项目时应展示本人内部分配条");
    const S1 = clone(S);
    S1.projects = [S1.projects[0]];
    S1.sched.projects = [{...S1.sched.projects[0], w: 1, pk: "k1"}];
    S1.sched.people_n = 1; S1.sched.people_w = 1; S1.sched.cpeople_n = 1; S1.sched.cpeople_w = 1;
    C.__S1 = S1;
    const h1 = run(C, "(() => { const old = D; D = __S1; const r = home(); D = old; return r; })()");
    clean(h1, "#789/#832 单项目收起项目条");
    ok(!h1.includes('class="prow-share"'), "本人仅 1 个活跃项目时应自动收起项目份额对比条");
    ok(!h1.includes('class="my-cshare"'), "单人无竞争时不露出冗余的我的竞争期份额条");
    has(h1, 'data-popmenu="proj-sched" data-id="proj-a"', "收起份额条后仍保留「调度 ▾」入口（权重/优先/暂停）");
    S1.sched.projects[0].w = 2;
    const h1w = run(C, "(() => { const old = D; D = __S1; const r = home(); D = old; return r; })()");
    ok(!h1w.includes('class="prow-share"'), "本人仅 1 个活跃项目时即使权重 ×2 也无需内部分配条");
    has(h1w, "×2", "非默认权重仍作为行徽标显示");

    // 5. 任务卡时间线经「显示 ▾」一键折叠并按端形态记忆（宽屏默认展开）
    const dispOpen = () => run(C, '(() => { const old = POP; POP = {k: "menu:home-tasks-disp", id: ""}; const s = home(); POP = old; return s; })()');
    has(h, 'data-popmenu="home-tasks-disp"', "任务卡顶栏应提供轻量「显示 ▾」菜单");
    has(dispOpen(), 'class="pm-item on" role="menuitem" data-hact="tl-toggle"', "宽屏时间线应默认展开");
    ok(run(C, "!!TLH"), "宽屏展开态应构建 TLH");
    clickOn(C, "[data-hact]", {hact: "tl-toggle"});
    has(dispOpen(), 'class="pm-item" role="menuitem" data-hact="tl-toggle"', "点击收起时间线后应切换为折叠态");
    ok(run(C, "!TLH") && !el(C, "view").innerHTML.includes('id="tlbox"'), "折叠态不应渲染时间线 DOM 或构建 TLH");
    ok(run(C, 'ST.get(homePrefsKey("d")).tlOpen === false && ST.get("homeTlOpen", null) === null'), "宽屏时间线折叠态应持久化在唯一 homePrefsKey(d)，不写旧键");
    clickOn(C, "[data-hact]", {hact: "tl-toggle"});
    ok(run(C, "!!TLH") && run(C, 'ST.get(homePrefsKey("d")).tlOpen === true'), "再次点击应重新展开并记住");

    // 6. 主机概况：紧凑/卡片模式切换与按端形态记忆，池配置错误并入 #home-alerts 告警红框
    ok(run(C, 'homeHostMode() === "compact"'), "总览主机概况默认应为紧凑模式");
    clickOn(C, "[data-hact]", {hact: "host-mode", v: "card"});
    ok(run(C, 'ST.get(homePrefsKey("d")).hostMode === "card" && ST.get("homeHostMode", null) === null'), "卡片模式应按桌面端记入唯一 homePrefsKey(d)");
    has(el(C, "view").innerHTML, 'data-hcard="wall"', "切为卡片模式应渲染唯一 hostCard(wall)");
    const SErr = clone(S);
    SErr.pool = {error: "hosts.toml 中池配置冲突", pools: []};
    C.__SErr = SErr;
    const hErr = run(C, "(() => { const old = D; D = __SErr; const r = home(); D = old; return r; })()");
    has(hErr, "共有算力池配置错误：hosts.toml 中池配置冲突", "删除 poolSummaryCard 后池配置错误必须并入总览告警红框");

    // 7. 点击融合卡内的 input（权重内联编辑）不得触发 .prow[data-go] 跳转
    let jumped = false;
    run(C, 'globalThis.__j789 = 0; const _n789 = nav; nav = (...a) => { globalThis.__j789++; return _n789(...a); };');
    const fakeInput = {
      closest: sel => sel.includes("input") ? fakeInput : sel.includes(".prow[data-go]") ? {dataset: {go: "#/p/proj-a"}} : null,
    };
    fire(C, "click", fakeInput);
    jumped = run(C, "globalThis.__j789 > 0");
    ok(!jumped, "在项目融合卡权重输入框点击不得误触 .prow[data-go] 跳页");

    // 8. 唯一实现 hostGpuBlock 紧凑/卡片口径一致：MPS 与外部未归因显存/外部占卡共用同一悬停文案与标签
    const gUnacct = clone(S.hosts[0]);
    gUnacct.status.info.gpus = [{i: 0, uuid: "GPU-789", name: "RTX 4090", used: 12288, total: 24576, util: 35, unacct_mb: 2048, unacct_why: "桌面占用"}];
    gUnacct.status.room = {unacct: ["GPU-789"]};
    C.__g789 = gUnacct;
    const [cardG, compG] = run(C, "[hostGpuBlock(__g789, __g789.status.info.gpus), hostGpuBlock(__g789, __g789.status.info.gpus, {compact: true})]");
    const tipOf = html => (html.match(/data-tip="([^"]*)"/) || [])[1] || "";
    ok(tipOf(cardG) && tipOf(cardG) === tipOf(compG), "hostGpuBlock 卡片态与紧凑态逐卡悬停文案必须完全一致");
    has(compG, '<span class="badge b-warn">外部占卡</span>', "紧凑态须复用唯一外部占卡徽标");
    const gMps = clone(S.hosts[0]);
    gMps.status.info.gpus = [{i: 0, name: "Apple M3 Max", backend: "mps", used: 4096, total: 36864, util: 0}];
    C.__g789m = gMps;
    const [cardM, compM] = run(C, "[hostGpuBlock(__g789m, __g789m.status.info.gpus), hostGpuBlock(__g789m, __g789m.status.info.gpus, {compact: true})]");
    ok(tipOf(cardM) && tipOf(cardM) === tipOf(compM), "MPS 主机在卡片态与紧凑态悬停文案必须完全一致");
    has(compM, "MPS 1卡", "MPS 紧凑态须显示 MPS 卡数");
    has(compM, "统一内存", "MPS 紧凑态须显示统一内存文案");

    // 9. #833 紧凑主机行统一 Grid 固定列槽与精简胶囊：外部占卡分流至副指标列、无 GPU/离线行保留列槽、池分组去重、独立/Colab 限 1 标识
    const rowUnacct = run(C, "hostCompactRow(__g789, {inPoolGroup: false})");
    has(rowUnacct, 'class="hrow-vram"', "紧凑行须输出显存列槽 .hrow-vram");
    has(rowUnacct, 'class="hrow-bar-col"', "紧凑行须输出进度条列槽 .hrow-bar-col");
    has(rowUnacct, 'class="hrow-util"', "紧凑行须输出利用率列槽 .hrow-util");
    has(rowUnacct, '<div class="hrow-sub"><span class="badge b-warn">外部占卡</span>', "外部占卡徽标须分流至副指标列 .hrow-sub 而不撑歪 GPU 3 列");
    const gOff = clone(S.hosts[0]);
    gOff.status = null; gOff.worker_up = false; gOff.error = "SSH 超时";
    C.__g833off = gOff;
    const rowOff = run(C, "hostCompactRow(__g833off, {inPoolGroup: false})");
    has(rowOff, 'class="hrow-gpu hrow-off-gpu"', "离线行须保留 .hrow-gpu 列槽占位");
    has(rowOff, 'class="hrow-sub hrow-off-sub sm"', "离线行须将离线原因放入副指标列 .hrow-sub");
    const gPool = clone(S.hosts[0]);
    gPool.pool_id = "p1"; gPool.pool_label = "A6000 共有池";
    gPool.tags = [{k: "tenancy", text: "池·A6000 共有池", tip: "池"}, {k: "disk", text: "共享盘", tip: "共享"}];
    C.__g833pool = gPool;
    const rowInPool = run(C, "hostCompactRow(__g833pool, {inPoolGroup: true})");
    const rowOutPool = run(C, "hostCompactRow(__g833pool, {inPoolGroup: false})");
    ok(!rowInPool.includes("池·A6000 共有池"), "共有池分组下的紧凑行不应重复贴池胶囊");
    has(rowOutPool, "池·A6000 共有池", "非分组紧凑行应保留池主类标识");
    const gColab = clone(S.hosts[0]);
    gColab.caps = {...gColab.caps, source: "ephemeral", link: "push", home: ["ephemeral", ""], lifetime: "ttl", billing: "hourly", tenancy: "ephemeral"};
    gColab.tags = [
      {k: "tenancy", text: "临时实例", tip: "临时"},
      {k: "lifetime", text: "限时计费", tip: "计费"},
      {k: "disk", text: "临时盘", tip: "临时盘"},
      {k: "link", text: "推模式", tip: "推模式"},
    ];
    C.__g833colab = gColab;
    const rowColab = run(C, "hostCompactRow(__g833colab, {inPoolGroup: false})");
    has(rowColab, ">临时实例</span>", "Colab 紧凑行保留 1 个主类标识");
    ok(!rowColab.includes(">限时计费</span>") && !rowColab.includes(">临时盘</span>") && !rowColab.includes(">推模式</span>"), "Colab 紧凑行不得平铺 4 个能力胶囊");
    checkHostRowCss(ok);
  });

  t("overview", "#790/#1121 总览自定义精简与端×角色默认布局：删场景预设与独立密度区、行内嵌子控件、安全硬保护、排序、置顶与兼容", () => {
    const S = clone(OV);
    S.my_colab = {balance: 66.0, rate: 1.96, active: 1, updated: NOW - 120, expire_at: "2026-12-20"};
    const C = accCtx(S, ADMIN_ME, "#/");
    page(C, "#/");

    // 1. 总览顶栏右侧「自定义」入口与抽屉实时渲染（无场景预设、无独立展示密度区，子开关直接内嵌 tasks/hosts 行内）
    const topHtml = el(C, "top").innerHTML;
    has(topHtml, 'data-drw="#/home/custom"', "总览顶栏应包含自定义抽屉入口");
    has(topHtml, ">自定义</span>", "桌面端按钮应含「自定义」文案");
    const d0 = drw(C, "#/home/custom");
    clean(d0, "#790/#1121 自定义总览抽屉");
    has(d0, "自定义总览");
    has(d0, "PC 与手机端布局独立保存");
    has(d0, "恢复本端默认");
    for (const dead of ["当前编辑", "实时预览，关闭即生效", "场景预设", "实验聚焦", "全局运维", "极简盯屏", "展示密度", 'data-hcm="preset"']) {
      ok(!d0.includes(dead), `自定义抽屉不应再包含已删除元素：${dead}`);
    }
    ok(run(C, 'typeof HOME_PRESETS === "undefined" && typeof matchHomePreset === "undefined"'),
      "HOME_PRESETS 与 matchHomePreset 应同提交删净");
    has(d0, "告警与系统横幅", "抽屉应展示不可隐藏的固定横幅行");
    has(d0, "固定置顶 · 不可隐藏");
    ok(!d0.includes("安全保护"), "#1234 .hcust-lock 应去掉多余「安全保护」药丸");
    has(d0, 'data-help="home_custom"', "#1234 自定义总览抽屉应挂载 home_custom 问号指引");
    has(d0, 'data-hsort', "模块行应接入 sortBind 拖拽把手");
    const rowMods = [...d0.matchAll(/data-hmod-row="([a-z]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(rowMods) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "svc", "rec"]),
      "管理员抽屉默认模块顺序应与桌面管理员默认序一致：" + JSON.stringify(rowMods));
    ok(run(C, 'isDefaultHomePrefs(homePrefs())'), "初始状态应命中默认偏好");
    // tasks 行内嵌时间线与任务列表开关；hosts 行内嵌紧凑/卡片切换
    const tasksRow = d0.slice(d0.indexOf('data-hmod-row="tasks"'), d0.indexOf('data-hmod-row="hosts"'));
    has(tasksRow, 'data-hcm="tl"', "tasks 模块行内应直接内嵌占用时间线开关");
    has(tasksRow, 'data-hcm="task-list"', "tasks 模块行内应直接内嵌任务列表开关");
    const hostsRow = d0.slice(d0.indexOf('data-hmod-row="hosts"'), d0.indexOf('data-hmod-row="svc"'));
    has(hostsRow, 'data-hcm="host-mode" data-v="compact"', "hosts 模块行内应直接内嵌紧凑模式切换");
    has(hostsRow, 'data-hcm="host-mode" data-v="card"', "hosts 模块行内应直接内嵌卡片模式切换");

    // 2. 4 种「端形态 × 角色」默认顺序、显隐与实际渲染核对（桌面/手机 × 管理员/普通用户）
    const dAdm = run(C, 'defaultHomePrefs("d", true)');
    const dUsr = run(C, 'defaultHomePrefs("d", false)');
    const mAdm = run(C, 'defaultHomePrefs("m", true)');
    const mUsr = run(C, 'defaultHomePrefs("m", false)');
    ok(JSON.stringify(dAdm.order) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "svc", "rec"])
      && JSON.stringify(dAdm.hidden) === JSON.stringify(["rec"]) && dAdm.tlOpen === true && dAdm.taskListOpen === true && dAdm.hostMode === "compact",
      "桌面管理员默认布局不符：" + JSON.stringify(dAdm));
    ok(JSON.stringify(dUsr.order) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "rec"])
      && JSON.stringify(dUsr.hidden) === JSON.stringify(["rec"]) && dUsr.tlOpen === true && dUsr.taskListOpen === true && dUsr.hostMode === "compact",
      "桌面普通用户默认布局不符：" + JSON.stringify(dUsr));
    ok(JSON.stringify(mAdm.order) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "svc", "rec"])
      && JSON.stringify(mAdm.hidden) === JSON.stringify(["svc", "rec"]) && mAdm.tlOpen === false && mAdm.taskListOpen === true && mAdm.hostMode === "compact",
      "手机管理员默认布局不符：" + JSON.stringify(mAdm));
    ok(JSON.stringify(mUsr.order) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "rec"])
      && JSON.stringify(mUsr.hidden) === JSON.stringify(["hosts", "rec"]) && mUsr.tlOpen === false && mUsr.taskListOpen === true && mUsr.hostMode === "compact",
      "手机普通用户默认布局不符：" + JSON.stringify(mUsr));
    // 4 种端×角色实际渲染顺序校验（均含 my_colab 与 hostcheck 以便验证顺序与权限隔离）
    const modsOf = html => [...html.matchAll(/data-hmod="([a-z]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(modsOf(el(C, "view").innerHTML)) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "svc"]),
      "桌面管理员实际渲染顺序不符：" + JSON.stringify(modsOf(el(C, "view").innerHTML)));
    C.innerWidth = 375;
    run(C, 'render("keep")');
    ok(JSON.stringify(modsOf(el(C, "view").innerHTML)) === JSON.stringify(["kpi", "projects", "tasks", "hosts"]),
      "手机管理员实际渲染顺序应隐藏 svc/colab/rec：" + JSON.stringify(modsOf(el(C, "view").innerHTML)));
    C.innerWidth = 1200;
    run(C, 'render("keep")');

    // 普通用户带 my_colab 且即使旧快照仍残余 hostcheck（角色切换解耦回归）：桌面顺序为 kpi/projects/tasks/colab/hosts（绝不露出 svc 或隐藏 svc 告警条）
    const SU = clone(ctx.OVU);
    SU.my_colab = {balance: 38.0, rate: 1.96, active: 1, updated: NOW - 60, expire_at: "2026-12-20"};
    SU.hostcheck = clone(S.hostcheck);
    const U = accCtx(SU, ctx.OWNER_ME, "#/");
    page(U, "#/");
    const uDeskHtml = el(U, "view").innerHTML;
    ok(JSON.stringify(modsOf(uDeskHtml)) === JSON.stringify(["kpi", "projects", "tasks", "hosts"]),
      "桌面普通用户实际渲染顺序应不含 svc/rec：" + JSON.stringify(modsOf(uDeskHtml)));
    ok(!uDeskHtml.includes('id="hmod-svc"') && !uDeskHtml.includes('id="home-svc-alert"'),
      "普通用户即使旧快照残余 D.hostcheck 也不得渲染 svc 卡或隐藏服务提醒条");
    const uDeskDrw = drw(U, "#/home/custom");
    ok(!uDeskDrw.includes('data-hmod-row="svc"'), "普通用户自定义抽屉即使快照含 hostcheck 也不得露出纯管理员 svc 模块");
    const uDeskRows = [...uDeskDrw.matchAll(/data-hmod-row="([a-z]+)"/g)].map(m => m[1]);
    ok(JSON.stringify(uDeskRows) === JSON.stringify(["kpi", "projects", "tasks", "hosts", "rec"]),
      "普通用户抽屉默认顺序不符：" + JSON.stringify(uDeskRows));
    run(U, 'homeCustomAct("vis", {id: "svc", on: true})');
    ok(!el(U, "view").innerHTML.includes('id="hmod-svc"'), "普通用户调用 vis(svc, true) 必须被 homeModAllowed 拦截");
    U.innerWidth = 375;
    run(U, 'render("keep")');
    const uMobView = el(U, "view").innerHTML;
    ok(JSON.stringify(modsOf(uMobView)) === JSON.stringify(["kpi", "projects", "tasks"]),
      "手机普通用户默认只渲染 kpi/projects/tasks：" + JSON.stringify(modsOf(uMobView)));
    ok(!uMobView.includes('id="tlbox"') && !uMobView.includes('id="home-svc-alert"'),
      "手机普通用户默认折叠时间线且不露出管理员服务提醒条");
    const uMobDrw = drw(U, "#/home/custom");
    ok(!uMobDrw.includes('data-hcm="host-mode"'), "hosts 关闭时其行内视图切换应隐藏");
    // 存量旧版布局（v: 1 或无 v）一次性自动切回新默认并清除旧 key；切换后用户再次自定义（v: 2）正常持久化保留；恢复默认还原当前端形态×角色默认
    run(U, 'ST.set(homePrefsKey("m"), {v: 1, order: ["hosts", "projects", "kpi", "tasks", "colab", "rec"], hidden: [], hostMode: "card", tlOpen: true, taskListOpen: true}); render("keep")');
    ok(run(U, 'sameHomePrefs(homePrefs("m"), defaultHomePrefs("m", false))') && run(U, 'ST.get(homePrefsKey("m"), null) === null'),
      "旧版 v1 总览布局应一次性自动切至新默认并清除旧 key");
    run(U, 'ST.set(homePrefsKey("m"), {order: ["hosts", "projects"], hidden: [], hostMode: "card", tlOpen: true});');
    ok(run(U, 'sameHomePrefs(homePrefs("m"), defaultHomePrefs("m", false))') && run(U, 'ST.get(homePrefsKey("m"), null) === null'),
      "缺版本号的旧总览布局也应一次性切至新默认并清除旧 key");
    // 切换后用户手动自定义按 v: 2 持久化保留
    run(U, 'homeCustomAct("vis", {id: "hosts", on: true}); homeCustomAct("host-mode", {v: "card"}); homeCustomAct("up", {id: "hosts"});');
    ok(run(U, 'ST.get(homePrefsKey("m")).v === 2 && !homePrefs("m").hidden.includes("hosts") && homePrefs("m").hostMode === "card"'),
      "切换默认后用户再次自定义必须按 v:2 正常持久化保留");
    run(U, 'homeCustomAct("reset")');
    ok(run(U, 'sameHomePrefs(homePrefs("m"), defaultHomePrefs("m", false))'),
      "普通用户手机端点击恢复默认应还原手机普通用户默认布局");
    U.innerWidth = 1200;

    // 3. 隐藏低频与主机模块时：安全硬保护确保 #home-alerts 与隐藏 svc 异常提醒条自动露出，且隐藏模块时内嵌子设置隐藏
    run(C, 'homeCustomAct("vis", {id: "hosts", on: false}); homeCustomAct("vis", {id: "svc", on: false}); homeCustomAct("tl", {on: false})');
    const vMin = el(C, "view").innerHTML;
    ok(!vMin.includes('id="hmod-hosts"') && !vMin.includes('id="hmod-svc"') && !vMin.includes('id="hmod-rec"'),
      "隐藏 hosts/svc 后视图不应渲染这些模块");
    has(vMin, 'id="home-alerts"', "隐藏模块时仍必须保留安全告警红框");
    has(vMin, 'id="home-svc-alert"', "OV 默认含 hostcheck 异常提醒，隐藏 svc 后必须自动露出看板服务异常提醒条");
    has(vMin, 'data-hact="svc-show"', "看板服务异常提醒条应附「显示看板服务」恢复按钮");
    ok(run(C, "homeTlOpen() === false && !TLH"), "关闭时间线后 TLH 必须为空");
    ok(!el(C, "drwp").innerHTML.includes('data-hcm="host-mode"'), "关闭 hosts 模块时其内嵌紧凑/卡片切换应隐藏");

    // 点「显示看板服务」一键取消隐藏，恢复显示 svc 卡且隐藏提醒条消失
    clickOn(C, "[data-hact]", {hact: "svc-show"});
    has(el(C, "view").innerHTML, 'id="hmod-svc"', "点击显示看板服务后应恢复渲染 svc 模块");
    ok(!el(C, "view").innerHTML.includes('id="home-svc-alert"'), "svc 可见时不应重复渲染隐藏提醒条");

    // 正常无异常的 hostcheck 隐藏后不应误露提醒条；体检停更超时（old）或报错（err）时应露出
    run(C, 'homeCustomAct("vis", {id: "svc", on: false})');
    const svcClean = clone(S.hostcheck);
    svcClean.warn = {}; svcClean.err = {}; svcClean.maint = null;
    C.__svc0 = svcClean;
    ok(!run(C, '(() => { const old = D.hostcheck; D.hostcheck = __svc0; const h = home(); D.hostcheck = old; return h; })()').includes('id="home-svc-alert"'),
      "看板服务正常无异常时隐藏不应露出提醒条");
    const svcOld = {...clone(svcClean), t: NOW - 3600};
    C.__svcOld = svcOld;
    has(run(C, '(() => { const old = D.hostcheck; D.hostcheck = __svcOld; const h = home(); D.hostcheck = old; return h; })()'),
      "体检停在", "体检停更超时且隐藏 svc 时应露出提醒条");
    const svcErr = {...clone(svcClean), err: {wsl: "读状态失败"}};
    C.__svcErr = svcErr;
    has(run(C, '(() => { const old = D.hostcheck; D.hostcheck = __svcErr; const h = home(); D.hostcheck = old; return h; })()'),
      "读不了 WSL：读状态失败", "宿主机体检报错且隐藏 svc 时应露出提醒条");

    // 4. 全部 7 个模块都隐藏时：兜底空态防白屏，告警框与异常提醒条仍在
    run(C, 'saveHomePrefs({...homePrefs(), hidden: [...HOME_MOD_IDS]}); render("keep")');
    const vAllHid = el(C, "view").innerHTML;
    has(vAllHid, 'id="home-alerts"', "全部模块隐藏时告警框仍不可隐藏");
    has(vAllHid, 'class="card home-all-hidden"', "全部模块隐藏时应展示兜底引导卡防白屏");
    has(vAllHid, 'data-hact="reset-prefs"', "兜底卡应提供恢复本端默认按钮");

    // 5. 恢复本端默认 + 上下按钮调序 + sortBind 拖拽回调与跨宽窄屏断点防护
    run(C, 'homeCustomAct("reset")');
    ok(run(C, 'isDefaultHomePrefs(homePrefs()) && ST.get(homePrefsKey("d"), null) === null'), "恢复默认应清除桌面端自定义键");
    run(C, 'homeCustomAct("up", {id: "hosts"})');
    ok(JSON.stringify(run(C, "homePrefs().order.slice(0, 4)")) === JSON.stringify(["kpi", "projects", "hosts", "tasks"]),
      "上移 hosts 后顺序应为 kpi/projects/hosts/tasks");
    // 模拟同端 sortBind drop(row, from=2(hosts), to=0)
    run(C, 'SORTS.find(x => x.handle === ".hcust-hd[data-hsort]").drop({dataset: {hvp: "d"}}, 2, 0)');
    ok(run(C, "homePrefs().order[0] === 'hosts'"), "同端 sortBind 拖拽 drop 应立刻更新模块顺序并重绘");
    // 跨宽窄屏断点防护：桌面起拖（HOME_DRAG_VP = "d"），途中视口变窄至 375px 后再 drop，须放弃拖拽且绝不写脏手机偏好
    const beforeMob = JSON.stringify(run(C, 'homePrefs("m")'));
    const beforeDesk = JSON.stringify(run(C, 'homePrefs("d")'));
    run(C, 'HOME_DRAG_VP = "d"');
    C.innerWidth = 375;
    run(C, 'SORTS.find(x => x.handle === ".hcust-hd[data-hsort]").drop({dataset: {hvp: "d"}}, 0, 3)');
    ok(JSON.stringify(run(C, 'homePrefs("m")')) === beforeMob && run(C, 'ST.get(homePrefsKey("m"), null) === null'),
      "跨断点拖拽必须放弃，不得将桌面索引写脏手机端偏好");
    ok(JSON.stringify(run(C, 'homePrefs("d")')) === beforeDesk, "跨断点拖拽放弃时也不应改动桌面端偏好");
    C.innerWidth = 1200;

    // 6. 密度与内嵌子开关双向同步且与总览卡片共享同一份键
    run(C, 'homeCustomAct("host-mode", {v: "card"}); homeCustomAct("tl", {on: false})');
    ok(run(C, 'homeHostMode() === "card" && homeTlOpen() === false'), "抽屉修改内嵌控件应同步反映在 homeHostMode/homeTlOpen");
    clickOn(C, "[data-hact]", {hact: "tl-toggle"});
    ok(run(C, 'homePrefs().tlOpen === true') && el(C, "drwp").innerHTML.includes('data-hcm="tl" checked'),
      "点击任务卡按钮应与自定义抽屉内嵌开关实时双向同步");

    // 7. 关注置顶（星标）：项目与主机均排最前，点击星标不误触跳转，抽屉展示并可取消/清空；不区分桌面与手机端
    run(C, 'homeCustomAct("reset")');
    const beforeProj = [...el(C, "view").innerHTML.matchAll(/data-pid="([^"]+)"/g)].map(m => m[1]);
    ok(beforeProj[0] === "proj-a" && beforeProj[1] === "proj-b", "置顶前顺序应为 proj-a, proj-b：" + JSON.stringify(beforeProj));
    run(C, 'globalThis.__pinNav = 0; const _np = nav; nav = (...a) => { globalThis.__pinNav++; return _np(...a); };');
    const fakePin = {dataset: {hpin: "project", pinId: "proj-b"}, closest: sel => sel.includes("data-hpin") ? fakePin : sel.includes(".prow[data-go]") ? {dataset: {go: "#/p/proj-b"}} : null};
    fire(C, "click", fakePin);
    ok(run(C, "globalThis.__pinNav === 0"), "点击项目星标按钮不得误触 .prow[data-go] 跳页");
    const afterProj = [...el(C, "view").innerHTML.matchAll(/data-pid="([^"]+)"/g)].map(m => m[1]);
    ok(afterProj[0] === "proj-b" && afterProj[1] === "proj-a", "星标 proj-b 后应排在项目列表最前：" + JSON.stringify(afterProj));
    run(C, 'toggleHomePin("host", "srv-b")');
    const afterHost = [...el(C, "view").innerHTML.matchAll(/class="hrow[^"]*" data-hid="([^"]+)"/g)].map(m => m[1]);
    ok(afterHost[0] === "srv-b", "星标 srv-b 后应排在主机列表最前：" + JSON.stringify(afterHost));
    // 切到手机视口：星标置顶不区分端，仍然生效
    C.innerWidth = 375;
    run(C, 'render("keep")');
    ok(run(C, 'homePins().projects.includes("proj-b") && homePins().hosts.includes("srv-b")'), "星标置顶应跨桌面/手机端共享");
    const projBTitle = S.projects.find(p => p.id === "proj-b").title || "proj-b";
    has(el(C, "drwp").innerHTML, "关注置顶");
    has(el(C, "drwp").innerHTML, 'data-hcm="clear-pins"');
    has(el(C, "drwp").innerHTML, `项目：${projBTitle}`, "抽屉关注置顶区应列出已置顶项目");
    has(el(C, "drwp").innerHTML, "主机：", "抽屉关注置顶区应列出已置顶主机");
    // 越权/不存在的旧置顶 ID 不应出现在抽屉中
    run(C, 'saveHomePins({projects: ["proj-b", "secret-other-proj"], hosts: ["srv-b", "secret-host"]}); render("keep")');
    ok(!el(C, "drwp").innerHTML.includes("secret-other-proj") && !el(C, "drwp").innerHTML.includes("secret-host"),
      "抽屉不得渲染不可见或越权的置顶 ID");
    run(C, 'homeCustomAct("clear-pins")');
    ok(run(C, 'ST.get(homePinsKey(), null) === null'), "清空置顶应删除 homePins 存储键");
    ok(!/关注置顶|暂未置顶项目或主机|clear-pins/.test(el(C, "drwp").innerHTML), "清空后应隐藏整个置顶区");
    C.innerWidth = 1200;

    // 8. 清理历史 #789 临时单键（homeHostMode / homeTlOpen），升级 v2 后不覆写新默认
    const M = accCtx(S, ADMIN_ME, "#/");
    run(M, 'ST.set("homeHostMode", {d: "card", m: "compact"}); ST.set("homeTlOpen", {d: false, m: true});');
    const migD = run(M, 'homePrefs("d")'), migM = run(M, 'homePrefs("m")');
    ok(run(M, 'sameHomePrefs(homePrefs("d"), defaultHomePrefs("d", true))') && migD.v === 2, "桌面端清理旧单键后应直接切回新默认：" + JSON.stringify(migD));
    ok(run(M, 'sameHomePrefs(homePrefs("m"), defaultHomePrefs("m", true))') && migM.v === 2, "手机端清理旧单键后应直接切回新默认：" + JSON.stringify(migM));
    ok(run(M, 'ST.get("homeHostMode", null) === null && ST.get("homeTlOpen", null) === null'), "必须清除历史 #789 临时单键，杜绝残留垃圾");

    // 9. 账号隔离（管理员与普通用户键名独立）与恶意快照零 XSS
    ok(run(U, 'homePrefsKey("d")') !== run(C, 'homePrefsKey("d")'), "不同角色/账号偏好键必须隔离");
    const E = ovCtx(OVE, RRE, "#/");
    clean(drw(E, "#/home/custom"), "#790 恶意快照自定义抽屉");

    // 10. 隐藏 tasks / projects 时，通过 data-hjump（含抽屉内「定位任务区」按钮）应自动关闭抽屉、恢复模块并定位
    run(C, 'saveHomePrefs({...defaultHomePrefs("d"), hidden: ["tasks", "projects", "rec"]}); render("keep")');
    const vHidKpi = el(C, "view").innerHTML;
    ok(!vHidKpi.includes('id="hmod-tasks"') && !vHidKpi.includes('id="hmod-projects"'), "隐藏后不应渲染 tasks 与 projects");
    const wdHid = drw(C, "#/kpi/work");
    has(wdHid, 'data-hjump="hmod-tasks"', "运行/排队抽屉底部应提供「定位任务区」按钮");
    for (const mod of ["tasks", "projects"]) {
      const fakeBtn = {dataset: {hjump: `hmod-${mod}`}, tagName: "BUTTON", closest: sel => sel === "[data-hjump]" || sel === "a, button, input, .popw" ? fakeBtn : null, contains: () => false};
      fire(C, "click", fakeBtn);
      ok(!run(C, "homePrefs().hidden").includes(mod) && el(C, "view").innerHTML.includes(`id="hmod-${mod}"`),
        `点击定位隐藏模块 ${mod} 应自动关闭抽屉并恢复显示该模块`);
    }
    ok(!run(C, "route().drw"), "定位任务区后应自动关闭 KPI 抽屉");

    // 11. 可置顶重排列表项（.prow / .hrow / .hc / .hpool / .hcust-chip）均须带基于实体 ID 的稳定 data-mk，morphKids 重排保持节点与焦点实体一致
    run(C, 'homeCustomAct("reset"); toggleHomePin("project", "proj-b"); toggleHomePin("host", "srv-b");');
    const vMk = el(C, "view").innerHTML;
    has(vMk, 'data-pid="proj-b" data-mk="p:proj-b"', "项目行须带稳定 data-mk");
    has(vMk, 'data-hid="srv-b" data-mk="hr:srv-b"', "紧凑主机行须带稳定 data-mk");
    run(C, 'setHomeHostMode("card"); render("keep")');
    has(el(C, "view").innerHTML, 'data-hcard="wall" data-mk="hc:srv-b"', "卡片主机须带稳定 data-mk");
    const dMk = drw(C, "#/home/custom");
    has(dMk, 'class="hcust-chip" data-mk="pin:p:proj-b"', "置顶项目芯片须带稳定 data-mk");
    has(dMk, 'class="hcust-chip" data-mk="pin:h:srv-b"', "置顶主机芯片须带稳定 data-mk");
    // 用最小 DOM 树直接喂 morphKids 验证：置顶 proj-b 后，原聚焦在 proj-b 按钮上的节点随行挪到首位，data-pin-id 不被改写成 proj-a
    const movedOk = run(C, `(() => {
      class N {
        constructor(tag, a = {}, k = []) {
          this.nodeType = 1; this.nodeName = tag.toUpperCase(); this._a = new Map(Object.entries(a));
          this.parentNode = null; this.kids = [];
          for (const c of k) { c.parentNode = this; this.kids.push(c); }
        }
        get id() { return this._a.get("id") || ""; }
        get attributes() { return [...this._a].map(([name, value]) => ({name, value})); }
        hasAttribute(n) { return this._a.has(n); }
        getAttribute(n) { return this._a.has(n) ? this._a.get(n) : null; }
        setAttribute(n, v) { this._a.set(n, String(v)); }
        removeAttribute(n) { this._a.delete(n); }
        get firstChild() { return this.kids[0] || null; }
        get nextSibling() { const p = this.parentNode; return p ? p.kids[p.kids.indexOf(this) + 1] || null : null; }
        insertBefore(n, ref) {
          if (n.parentNode) n.parentNode.kids.splice(n.parentNode.kids.indexOf(n), 1);
          n.parentNode = this;
          this.kids.splice(ref ? this.kids.indexOf(ref) : this.kids.length, 0, n);
          return n;
        }
        removeChild(n) { this.kids.splice(this.kids.indexOf(n), 1); n.parentNode = null; return n; }
      }
      const mkRow = (id, on) => new N("div", {class: on ? "prow pinned" : "prow", "data-pid": id, "data-mk": "p:" + id},
        [new N("button", {class: on ? "pin-btn on" : "pin-btn", "data-hpin": "project", "data-pin-id": id})]);
      const from = new N("div", {class: "prows"}, [mkRow("proj-a", false), mkRow("proj-b", false)]);
      const focusedBtn = from.kids[1].kids[0];
      const to = new N("div", {class: "prows"}, [mkRow("proj-b", true), mkRow("proj-a", false)]);
      morphKids(from, to);
      return from.kids[0].kids[0] === focusedBtn && focusedBtn.getAttribute("data-pin-id") === "proj-b";
    })()`);
    ok(movedOk, "morphKids 置顶重排后，原焦点按钮节点必须随 proj-b 移动到首位且保持 data-pin-id=proj-b");
  });

  t("overview", "#836/#1121 总览「任务」模块：时间线与任务列表内嵌双开关（四组合、两关自动关模块、按端恢复、双向同步与主机页隔离）", () => {
    const S = clone(OV);
    const C = accCtx(S, ADMIN_ME, "#/");
    page(C, "#/");

    // 1. 组合一（桌面默认两开）：时间线与运行/等待任务列表同时渲染，卡头「显示 ▾」收纳双开关
    ok(run(C, "homeTlOpen() === true && homeTaskListOpen() === true"), "桌面默认偏好应同时开启 tlOpen 与 taskListOpen");
    const dispM = () => run(C, '(() => { const old = POP; POP = {k: "menu:home-tasks-disp", id: ""}; const s = home(); POP = old; return s; })()');
    const vBoth = el(C, "view").innerHTML;
    has(vBoth, 'id="hmod-tasks"', "两开态应渲染任务模块");
    has(vBoth, 'id="tlbox"', "两开态应渲染时间线绘图区");
    has(vBoth, 'data-popmenu="home-tasks-disp"', "两开态卡头应渲染「显示 ▾」菜单");
    has(dispM(), 'class="pm-item on" role="menuitem" data-hact="tl-toggle"', "两开态显示菜单应勾选时间线");
    has(dispM(), 'class="pm-item on" role="menuitem" data-hact="tasklist-toggle"', "两开态显示菜单应勾选列表");
    has(vBoth, 'data-job="', "两开态应渲染运行中任务表");
    has(vBoth, '<div class="sub">等待</div>', "两开态应渲染等待中任务表");
    ok(run(C, "!!TLH"), "两开态应构建 TLH");

    // 2. 组合二（仅开时间线、关闭任务列表）：不渲染运行/等待表，保留时间线与卡头「显示 ▾」菜单，且仅写入唯一 homePrefsKey
    clickOn(C, "[data-hact]", {hact: "tasklist-toggle"});
    const vTlOnly = el(C, "view").innerHTML;
    has(vTlOnly, 'id="hmod-tasks"', "仅时间线态应保留任务模块");
    has(vTlOnly, 'id="tlbox"', "仅时间线态应渲染时间线绘图区");
    ok(run(C, "!!TLH"), "仅时间线态应构建 TLH");
    has(dispM(), 'class="pm-item" role="menuitem" data-hact="tasklist-toggle"', "仅时间线态显示菜单应切为未勾选列表");
    ok(!vTlOnly.includes('data-job="') && !vTlOnly.includes('<div class="sub">等待</div>'),
      "关闭任务列表后不得渲染运行中或等待中任务表");
    ok(run(C, 'ST.get(homePrefsKey("d")).taskListOpen === false && ST.get(homePrefsKey("d")).tlOpen === true'),
      "仅时间线态应持久化在唯一 homePrefsKey(d)");

    // 3. 组合四（两项均关）：自动关闭 tasks 模块并隐藏其内嵌子开关，TLH 清空
    clickOn(C, "[data-hact]", {hact: "tl-toggle"});
    const vNone = el(C, "view").innerHTML;
    ok(!vNone.includes('id="hmod-tasks"') && !vNone.includes('id="tlbox"') && !vNone.includes('data-job="'),
      "时间线与列表均关闭时应自动隐藏任务卡防空框");
    ok(run(C, '!TLH && homeTlOpen() === false && homeTaskListOpen() === false && homePrefs().hidden.includes("tasks")'),
      "两关态 TLH 必须为空、偏好双 false 且自动把 tasks 加入 hidden");

    // 打开自定义抽屉：tasks 模块处于关闭态，不渲染其内嵌子开关
    const dNone = drw(C, "#/home/custom");
    clean(dNone, "#836/#1121 自定义总览抽屉两关态");
    ok(!dNone.includes('data-hcm="tl"') && !dNone.includes('data-hcm="task-list"'),
      "tasks 模块关闭时应隐藏其内嵌时间线/任务列表子开关");

    // 4. 组合三（仅开任务列表、关闭时间线）：开启 task-list 自动取消隐藏 tasks，仅渲染列表并跳过时间线 DOM/TLH
    run(C, 'homeCustomAct("task-list", {on: true})');
    const vListOnly = el(C, "view").innerHTML;
    has(vListOnly, 'id="hmod-tasks"', "仅列表态应渲染任务模块");
    ok(!vListOnly.includes('id="tlbox"') && run(C, "!TLH"), "仅列表态必须跳过时间线 DOM 与 TLH");
    has(vListOnly, 'data-job="', "仅列表态应渲染运行中任务表");
    has(vListOnly, '<div class="sub">等待</div>', "仅列表态应渲染等待中任务表");
    has(dispM(), 'class="pm-item" role="menuitem" data-hact="tl-toggle"', "仅列表态显示菜单应为未勾选时间线");
    has(dispM(), 'class="pm-item on" role="menuitem" data-hact="tasklist-toggle"', "仅列表态显示菜单应为勾选列表");
    has(el(C, "drwp").innerHTML, 'data-hcm="task-list" checked', "抽屉内嵌任务列表开关应同步为勾选");
    ok(!el(C, "drwp").innerHTML.includes('data-hcm="tl" checked'), "抽屉内嵌时间线开关应保持未勾选");

    // 5. KPI 点击恢复：在抽屉关掉最后一个子开关后自动关闭 tasks，再点运行/等待 KPI 经唯一 homeCustomAct("vis") 自动恢复
    run(C, 'homeCustomAct("task-list", {on: false})');
    ok(!el(C, "view").innerHTML.includes('id="hmod-tasks"') && run(C, 'homePrefs().hidden.includes("tasks")'),
      "在抽屉关闭最后一个子开关后应自动关闭 tasks 模块");
    run(C, 'globalThis.__hcmVis836 = []; const _hcmOrig = homeCustomAct; homeCustomAct = (a, d) => { globalThis.__hcmVis836.push([a, d]); return _hcmOrig(a, d); };');
    const fakeKpi = {dataset: {hjump: "hmod-tasks"}, closest: sel => sel === "[data-hjump]" ? fakeKpi : null};
    fire(C, "click", fakeKpi);
    const visCalls = run(C, 'const r = globalThis.__hcmVis836; homeCustomAct = _hcmOrig; r');
    ok(visCalls.length === 1 && visCalls[0][0] === "vis" && visCalls[0][1]?.id === "tasks" && visCalls[0][1]?.on === true,
      "KPI 恢复任务卡必须复用唯一 homeCustomAct(\"vis\", {id: \"tasks\", on: true})：" + JSON.stringify(visCalls));
    ok(run(C, "homeTlOpen() === true && homeTaskListOpen() === true") && el(C, "view").innerHTML.includes('id="hmod-tasks"'),
      "桌面端重新打开 tasks 时应自动恢复双开防空框");

    // 6. 手机端两关后重新打开 tasks 模块：仅恢复任务列表（tlOpen=false, taskListOpen=true），避免打开空卡也不误铺横屏时间线
    C.innerWidth = 375;
    run(C, 'homeCustomAct("task-list", {on: false})');
    ok(run(C, 'homePrefs("m").hidden.includes("tasks")'), "手机端关闭列表且时间线默认关闭时应自动关闭 tasks 模块");
    run(C, 'homeCustomAct("vis", {id: "tasks", on: true})');
    ok(run(C, '!homePrefs("m").hidden.includes("tasks") && homePrefs("m").tlOpen === false && homePrefs("m").taskListOpen === true'),
      "手机端重新打开 tasks 模块应恢复合理可用项（tlOpen=false, taskListOpen=true）");
    C.innerWidth = 1200;

    // 7. 恢复本端默认同步覆盖 taskListOpen 与 tlOpen
    run(C, 'homeCustomAct("task-list", {on: false})');
    ok(run(C, '!isDefaultHomePrefs(homePrefs())'), "关闭任务列表后不应再命中默认布局");
    run(C, 'homeCustomAct("reset")');
    ok(run(C, 'isDefaultHomePrefs(homePrefs()) && homePrefs().taskListOpen === true && homePrefs().tlOpen === true'),
      "恢复本端默认应同步恢复桌面默认 tlOpen=true 与 taskListOpen=true");

    // 8. 新版 v2 缺 taskListOpen 时回落为 true，且 PC/手机端按 860px 断点独立保存
    run(C, 'ST.set(homePrefsKey("d"), {v: HOME_PREFS_VER, order: [...HOME_MOD_IDS], hidden: [], hostMode: "compact", tlOpen: false});');
    ok(run(C, 'homePrefs("d").tlOpen === false && homePrefs("d").taskListOpen === true'),
      "v2 localStorage 缺 taskListOpen 时必须缺省回落为 true");
    C.innerWidth = 375;
    run(C, 'setHomeTaskListOpen(false); render("keep")');
    ok(run(C, 'homePrefs("m").taskListOpen === false && homePrefs("d").taskListOpen === true'),
      "手机端关闭任务列表不得污染桌面端偏好");
    C.innerWidth = 1200;

    // 9. 主机详情页（showHost=false）不受总览 taskListOpen/tlOpen 隐藏影响
    run(C, 'saveHomePrefs({...defaultHomePrefs("d"), tlOpen: false, taskListOpen: false});');
    const hostHtml = page(C, "#/host/srv-a");
    has(hostHtml, 'id="tlbox"', "主机详情页不受总览 tlOpen=false 影响，应始终展示时间线");
    has(hostHtml, 'data-job="', "主机详情页不受总览 taskListOpen=false 影响，应始终展示任务列表");
    ok(!hostHtml.includes('data-hact="tasklist-toggle"'), "主机详情页不应渲染总览专属收起列表按钮");
  });

  t("overview", "#1121 手机端总览「项目与调度」高密度排版：防断字、多徽标不压零项目名、密集次行收敛与压缩竞争期份额条", () => {
    const ovCss = require("fs").readFileSync(require("path").join(__dirname, "../../../labmon/overview.css"), "utf8");
    // 1. 「全部项目 →」加 .nw 与 .prow-rule a { white-space: nowrap } 杜绝断字
    ok(/\.prow-rule\s+a\s*\{[^}]*white-space:\s*nowrap/.test(ovCss), ".prow-rule a 须声明 white-space: nowrap 杜绝「全部项目 →」断字");
    const S = clone(OV);
    S.sched.projects.push({id: "other-p", person: "李四", pk: "k2", pw: 1, w: 1, use: 10, puse: 10, cards: 1, queued: 0, waiting: 0});
    // 给 proj-a 同时挂上告警 + 非默认权重 ×2 + 全局优先 + 长里程碑 + 平均等待，验证多徽标与密集数据场景
    S.projects[0].alerts = 2;
    S.projects[0].markers = [{label: "顶会终稿与全部消融实验截止日期", ts: NOW + 3 * 86400}];
    const spA = S.sched.projects.find(x => x.id === "proj-a");
    spA.w = 2;
    spA.focus = {all: true};
    spA.wait_avg = 102;
    spA.wait_n = 5;
    // 给 proj-b 设为暂时没实验 + 平均等待，验证非密集行仍保留平均等待
    S.projects[1].no_work_since = NOW - 3600;
    const spB = S.sched.projects.find(x => x.id === "proj-b");
    spB.wait_avg = 45;
    spB.wait_n = 3;
    const C = accCtx(S, ADMIN_ME, "#/");
    const card = run(C, "projectsSchedCard()");
    clean(card, "#1121 项目与调度融合卡");
    has(card, '<a class="nw" href="#/pool">全部项目 →</a>', "副标题「全部项目 →」链接须带 .nw 防止窄屏断字");

    // 2. 多徽标不压零项目名：.prow-hd 仅含星标/色点/项目名，告警/权重/优先徽标统一落在 .prow-meta 开头的 .prow-badges
    const rowA = card.slice(card.indexOf('data-pid="proj-a"'), card.indexOf('data-pid="proj-b"'));
    const topA = rowA.slice(rowA.indexOf('<div class="prow-top">'), rowA.indexOf('<div class="prow-bot">'));
    const botA = rowA.slice(rowA.indexOf('<div class="prow-bot">'));
    has(topA, '<div class="prow-hd">', "项目行首行应为 .prow-top 包裹标题与操作");
    has(topA, '</div><div class="prow-side"><div class="prow-ctl">', "调度菜单 .prow-side 须与标题同处 .prow-top 同行右对齐");
    ok(!topA.includes("2 条告警") && !topA.includes("×2") && !topA.includes(">优先<"),
      "多状态徽标不应留在 .prow-top 与项目名争抢首行宽度");
    has(botA, '<div class="prow-meta"><span class="prow-badges">', "状态徽标应挪至次行 .prow-meta 开头 .prow-badges");
    has(botA, "2 条告警"); has(botA, "×2"); has(botA, ">优先<");
    has(card, '<span class="sm mut nw dsk">名下份额</span>', "窄屏隐藏「名下份额」前缀标签以压缩高度，桌面保留并保留 tooltip");
    ok(!card.includes('class="prow-main"'), "旧 4 行竖排结构 .prow-main 应已清理");

    // 3. 密集数据收敛：含预计完成与份额条的密集行标 .prow-dense，空闲/暂时没实验行不标 .prow-dense
    // 4. 未挂会话温和灰标（#1146，P2-3）：总览与项目页双角色统一以 wait_gone_since 为唯一真源（不被 sp.paused 覆写），有告警隐藏灰标且告警区可见
    const S2 = clone(OV);
    S2.projects[1].wait_gone_since = NOW - 1800;
    S2.sched.projects.find(x => x.id === "proj-b").paused = {until: null, hosts: null};   // 仍有在跑任务时后端给 wait_gone_since，总览不得额外吞掉灰标
    S2.projects[0].wait_gone_since = NOW - 1800;
    const nwPage = "实验已跑完，但当前未挂 labmon wait，AI 会话未收到，请回会话查看或续跑";
    S2.projects[0].alerts = 1; S2.projects[0].alert_msgs = [nwPage];
    for (const meRole of [ADMIN_ME, {name: "amy", role: "user", admin: false, own: ["proj-a", "proj-b"], hosts: ["srv-a"]}]) {
      const C2 = accCtx(S2, meRole, "#/");
      const card2 = run(C2, "projectsSchedCard()");
      const row2A = card2.slice(card2.indexOf('data-pid="proj-a"'), card2.indexOf('data-pid="proj-b"'));
      const row2B = card2.slice(card2.indexOf('data-pid="proj-b"'));
      has(row2B, ">未挂会话</span>", `${meRole.role} 视图活跃无告警项目行应与项目页一致显示未挂会话灰标`);
      ok(!row2B.includes("条告警"), "未挂会话灰标不计入告警数");
      ok(!row2A.includes(">未挂会话</span>"), "已有告警项目行应隐藏冗余未挂会话灰标");
      has(page(C2, "#/"), nwPage, `${meRole.role} 视图总览告警区应展示升级后的 no_work 告警`);
    }
    const Qp = pjCtx({...PJ, alerts: [], wait_gone_since: NOW - 1800}, EVN);
    has(app(Qp), ">未挂会话</span>", "项目页与总览同快照均显示未挂会话灰标");
    const Qn = pjCtx({...PJ, alerts: [], wait_gone_since: null}, EVN);
    ok(!app(Qn).includes(">未挂会话</span>"), "wait_gone_since=null 时项目页不显示未挂会话灰标");
    ok(card.includes('class="prow prow-dense" data-pid="proj-a"'), "含运行预计与份额条的密集项目行须标 .prow-dense");
    ok(card.includes('class="prow" data-pid="proj-b"'), "无预计的暂时没实验项目不应标 .prow-dense，保留平均等待展示");

    // 4. CSS 规则守护：项目名 flex: 1 1 0 + min-width: 72px 绝不零宽；窄屏收起长里程碑与密集行平均等待且 .prow-meta > * 截断防溢出
    ok(/\.prow-title\s*\{[^}]*flex:\s*1\s+1\s+0[^}]*min-width:\s*72px/.test(ovCss), ".prow-title 须具备 flex: 1 1 0 与明确 min-width 保证绝不零宽");
    ok(/\.prow-mk\s*\{[^}]*max-width:\s*100%[^}]*text-overflow:\s*ellipsis/.test(ovCss), ".prow-mk 须限宽省略防长里程碑溢出");
    const mobCss = ovCss.slice(ovCss.indexOf("@media (max-width: 860px)"));
    ok(/\.prow-hd\s*\{[^}]*flex-wrap:\s*nowrap/.test(mobCss), "窄屏 .prow-hd 须 nowrap 防长名顶破首行");
    ok(/\.prow-side\s*\{[^}]*flex-shrink:\s*0/.test(mobCss), "窄屏 .prow-side 须 flex-shrink: 0 保持与标题同行右对齐");
    ok(/\.prow-meta\s*>\s*\*\s*\{[^}]*min-width:\s*0[^}]*text-overflow:\s*ellipsis/.test(mobCss), "窄屏 .prow-meta 子项须设 min-width: 0 与省略号防横向溢出");
    ok(/\.prow-mk,\s*\.prow-dense\s+\.prow-wt\s*\{\s*display:\s*none;\s*\}/.test(mobCss), "窄屏须次要收起长里程碑与密集行冗余平均等待以收敛至 2 行");
    ok(!/\.prow\s*\{\s*grid-template-columns:\s*minmax\(0,\s*1fr\)/.test(mobCss), "窄屏不得再将 .prow 改为单列网格让调度按钮独占整行");
    ok(/\.my-cshare\s*\{[^}]*padding:\s*5px\s+8px/.test(mobCss), "窄屏须收紧「我的竞争期份额」卡内边距");
  });

  ta("overview", "总览完工提醒「我知道了」按项目独立成行、权限显隐与双语（#1526）", async () => {
    const nwPage = "实验已跑完，但当前未挂 labmon wait，AI 会话未收到，请回会话查看或续跑";
    const S3 = clone(OV);
    S3.projects[0].alerts = 1; S3.projects[0].alert_msgs = [nwPage];
    S3.projects[0].alert_items = [{key: "no_work:100", msg: nwPage, wait_escalated: true}];
    S3.projects[1].alerts = 1; S3.projects[1].alert_msgs = [nwPage];
    S3.projects[1].alert_items = [{key: "no_work:200", msg: nwPage, wait_escalated: true}];
    const C = accCtx(S3, {...ADMIN_ME, lang: "zh-CN", resolved_lang: "zh-CN"}, "#/");
    const hZh = page(C, "#/");
    ok((hZh.match(/data-ack-nw="1"/g) || []).length === 2, "同文案两项目须各自独立成行显示「我知道了」");
    has(hZh, 'data-pid="proj-a" data-key="no_work:100">我知道了</button>');
    has(hZh, 'data-pid="proj-b" data-key="no_work:200">我知道了</button>');
    // 英文态渲染 Got it
    run(C, 'ME.lang = "en"; ME.resolved_lang = "en";');
    has(page(C, "#/"), 'data-pid="proj-a" data-key="no_work:100">Got it</button>');
    // 仅拥有 proj-a 的普通用户只见 proj-a 的按钮
    const Cown = accCtx(S3, {name: "amy", role: "user", admin: false, write: true, own: ["proj-a"], hosts: ["srv-a"], lang: "zh-CN", resolved_lang: "zh-CN"}, "#/");
    const hOwn = page(Cown, "#/");
    has(hOwn, 'data-pid="proj-a" data-key="no_work:100">我知道了</button>');
    ok(!hOwn.includes('data-pid="proj-b" data-key="no_work:200"'), "无写权限项目不渲染按钮");
    // 点击 proj-a 仅移除 proj-a，保留 proj-b
    run(C, 'ME.lang = "zh-CN"; ME.resolved_lang = "zh-CN"; ACK_CALLS = []; fetch = async (u, o) => { ACK_CALLS.push([u, o.method, JSON.parse(o.body)]); return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({ok: true, key: "no_work:100"})}; };');
    clickOn(C, "[data-ack-nw]", {ackNw: "1", pid: "proj-a", key: "no_work:100"}, "button");
    await new Promise(r => setTimeout(r, 10));
    const calls = run(C, "ACK_CALLS");
    ok(calls.length >= 1 && calls[0][0] === "api/project/proj-a/ack-no-work" && calls[0][1] === "POST" && calls[0][2].key === "no_work:100",
      "总览点击应调用 POST api/project/proj-a/ack-no-work：" + JSON.stringify(calls));
    const hAfter = page(C, "#/");
    ok(!hAfter.includes('data-key="no_work:100"'), "点击成功后移除 proj-a 告警");
    has(hAfter, 'data-key="no_work:200"', "保留 proj-b 告警不被误伤");
  });

  t("overview", "#859 算力池页与总览页统一 6 列排队表：池级去重、管理员/普通用户双视角、匿名他人排队零泄露、默认前 8 条折叠展开", () => {
    const mkPoolItems = (nExtra = 0) => [
      {kind: "queue", project: "proj-a", name: "pool_head_excl", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a",
       host: null, est_host: "srv-a", shared: "shared", backlog: false, gpu_n: 2, excl: "gpu",
       state: "excl", why: "独占：等卡 0 腾空", since: NOW - 40 * 60, start: NOW + 25 * 60,
       pos: {n: 1, ratio: 0.4, barrier: true}, pool_rank: 1},
      {kind: "queue", project: "proj-b", name: "pool_other_secret", root: "/data/bob/proj-b/ps", queue: "jobs/secret.txt", link: "proj-b",
       host: null, est_host: null, shared: "shared", backlog: false, gpu_n: 4, excl: "host",
       state: "vram", why: "显存不够：/data/bob/secret_ckpt", since: NOW - 20 * 60, start: NOW + H,
       pos: {n: 1, ratio: 0.8, barrier: false}, pool_rank: 2},
      // 回归 P1：未绑定主机（host: null）且尚无预计开跑时刻（start: null）、无 stuck 的正常积压项不得触发 stuckWhy TypeError
      {kind: "queue", project: "proj-a", name: "pool_unscheduled_bl", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a",
       host: null, est_host: null, shared: "shared", backlog: true, gpu_n: 1, excl: null,
       state: "backlog", why: "共享队列待认领", since: null, start: null, pos: null, pool_rank: 3},
      ...Array.from({length: nExtra}, (_, i) => ({
        kind: "queue", project: "proj-a", name: `pool_extra_${i}`, root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a",
        host: null, est_host: null, shared: "shared", backlog: true, gpu_n: 1, excl: null,
        state: "backlog", why: "共享队列待认领", since: null, start: NOW + (2 + i) * H, pos: null, pool_rank: 4 + i,
      })),
      {kind: "queue", project: "proj-a", name: "pool_dep_broken", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a",
       host: "srv-a", est_host: null, shared: null, backlog: false, gpu_n: 0, excl: null,
       dep: "failed", state: "dep_fail", why: "等 prep_x 跑成功，但它失败了", since: NOW - 10 * 60, start: null, pos: null, pool_rank: null},
    ];

    // 1. 管理员视角：算力池页展示「排队中（共 12）」+ 6 列排队表，默认折叠前 8 条（异常阻塞行 pool_dep_broken 自动钉住可见），支持展开/收起；
    //    总览页按池去重（含池外借来代领机 srv-aid 的共享等待项）且与池页顺位一致（#1/#2，不再因两台成员机 pos.n 同为 1 错显 #1/#1）
    const SA = clone(OV);
    const p0 = SA.pool.pools[0];
    p0.hosts = [
      {id: "srv-a", label: "主卡 1", online: true, returned: false, gpus: 2, free_gpus: 0, running: 2, queued: 3},
      {id: "srv-b", label: "借 OWNER", online: true, returned: false, gpus: 1, free_gpus: 0, running: 1, queued: 2},
    ];
    SA.hosts.forEach(h => { if (h.id === "srv-a" || h.id === "srv-b") { h.pool_id = p0.id; h.pool_label = p0.label; } });
    // 两台成员机 + 1 台池外代领借用机 srv-aid 都报告共享队头 pool_head_excl，外加 srv-aid 自己的非共享任务 aid_local_job
    const dupW = {kind: "queue", project: "proj-a", name: "pool_head_excl", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", shared: p0.id,
      gpu_n: 2, excl: "gpu", state: "excl", why: "独占：等卡 0 腾空", since: NOW - 40 * 60, start: NOW + 25 * 60, pos: {n: 1, barrier: true}};
    const aidHost = clone(SA.hosts[1]);
    aidHost.id = "srv-aid"; aidHost.label = "池外代领"; aidHost.pool_id = null; aidHost.pool_label = null;
    aidHost.status.running = [];
    aidHost.status.waiting = [
      {...dupW, code: "pool_hold_other", why: "由主机 srv-a 预约排空"},
      {kind: "queue", project: "proj-a", name: "aid_local_job", root: "/data/me/proj-a/local", queue: "jobs/local.txt",
       gpu_n: 1, state: "vram", why: "显存不够", since: NOW - 5 * 60, start: NOW + 30 * 60, pos: {n: 1, barrier: false}},
    ];
    SA.hosts.push(aidHost);
    SA.hosts[0].status.waiting = [dupW];
    SA.hosts[1].status.waiting = [dupW];
    p0.queue = {lists: 2, claims: {"srv-a": 2}, backlog: 10, items: mkPoolItems(8)};

    const CA = accCtx(SA, ADMIN_ME, "#/pool");
    run(CA, 'CO = {}; const g0 = ST.get, s0 = ST.set; ST.get = (k, d) => k === "cardOpen" ? CO : g0(k, d); ST.set = (k, v) => k === "cardOpen" ? (CO = v) : s0(k, v)');
    const poolAdm = page(CA, "#/pool");
    clean(poolAdm, "#859 管理员算力池页");
    has(poolAdm, '<div class="pq-sec">', "池卡应渲染排队面板");
    has(poolAdm, "排队中", "池卡排队标题");
    has(poolAdm, "共 12", "管理员池卡排队总数");
    has(poolAdm, "#1 <span class=\"badge b-warn\">屏障</span>", "排位与屏障");
    has(poolAdm, "pool_head_excl", "管理员可见任务名");
    has(poolAdm, "pool_other_secret", "管理员可见他人任务名");
    has(poolAdm, "pool_unscheduled_bl", "无预计时刻且未绑定主机的正常积压行应安全渲染不崩溃");
    has(poolAdm, '<span class="badge b-mute w-cap num">2卡</span>', "卡数胶囊");
    has(poolAdm, '<span class="badge b-warn w-cap">独占整机</span>', "独占整机胶囊");
    has(poolAdm, '<span class="badge b-mute w-cap">纯CPU</span>', "纯 CPU 胶囊");
    has(poolAdm, `<span class="mut">预计</span> ${run(CA, 'esc(hostShort(D.hosts.find(h => h.id === "srv-a")))')}`, "预计落机主机");
    has(poolAdm, '<td class="nw sm mut" data-label="落机">池内自动</td>', "池内自动落机");
    has(poolAdm, '<span class="badge b-warn">等独占排空</span>', "状态短标签");
    has(poolAdm, '<span class="badge b-bad">依赖失败</span>', "异常阻塞红标");
    has(poolAdm, "pool_dep_broken", "超过 8 条折叠时异常阻塞行应自动钉住可见");
    ok(!poolAdm.includes("pool_extra_7"), "超过 8 条时后排积压默认折叠");
    has(poolAdm, `data-tkopen="pq:${p0.id}"`, "一键展开按钮");
    clickOn(CA, "[data-tkopen]", {tkopen: `pq:${p0.id}`});
    has(el(CA, "view").innerHTML, "pool_extra_7", "展开后所有 12 条应全部可见");
    // 总览页按池去重（含池外代领机 srv-aid），同时保留 srv-aid 非共享本地等待任务 aid_local_job；
    // 且总览页里 pool_other_secret（pos.n=1, pool_rank=2）必须与池页一致显示 #2 而非重复 #1
    const homeAdm = page(CA, "#/");
    clean(homeAdm, "#859 管理员总览页");
    ok((homeAdm.match(/class="w-nm">pool_head_excl</g) || []).length === 1, "总览页共有池共享排队任务（含池外代领机）应去重只出现 1 行");
    has(homeAdm, "aid_local_job", "池外代领机自己的非共享等待任务应完整保留");
    has(homeAdm, "pool_unscheduled_bl", "总览页无预计时刻且未绑定主机的共享积压行应安全渲染");
    const mRank2 = homeAdm.match(/<tr data-mk="[^"]*pool_other_secret"><td[^>]*>#(\d+)/);
    ok(mRank2 && mRank2[1] === "2", `总览池级排队项应使用 pool_rank (#2) 而非本机 pos.n (#1)：${mRank2 && mRank2[0]}`);

    // 2. 普通用户视角：他人排队匿名显示「他人排队」+ 卡数/独占 + 安全短状态，绝不泄露他人明细且不误归为队列受阻、不误告警；
    //    池外代领机 srv-aid 上的匿名共享等待项（shared: p0.id）也须与池队列去重不双计
    const SU = clone(SA);
    SU.pool.pools[0].queue.items = [
      {other: true, kind: "queue", project: null, name: null, gpu_n: 2, excl: "gpu", state: "excl",
       why: "等待独占资源排空", since: NOW - 40 * 60, start: NOW + 25 * 60, pos: {n: 1, barrier: true}, shared: p0.id, est_host: "srv-a", pool_rank: 1},
      {kind: "queue", project: "proj-a", name: "my_pool_task", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a",
       host: null, est_host: null, shared: p0.id, backlog: false, gpu_n: 1, excl: null, state: "vram",
       why: "显存不够：要 24 GiB", since: NOW - 15 * 60, start: NOW + 50 * 60, pos: {n: 2, barrier: false, behind: [null, "他人任务"]}, pool_rank: 2},
      {other: true, kind: "queue", project: null, name: null, gpu_n: 4, excl: "host", state: "backlog",
       why: "共享队列待认领排队", since: null, start: null, pos: null, shared: p0.id, backlog: true, pool_rank: 3},
    ];
    SU.hosts[0].status.waiting = [
      {other: true, kind: "queue", project: null, name: null, gpu_n: 2, excl: "gpu", state: "excl", shared: p0.id,
       why: "等待独占资源排空", since: NOW - 40 * 60, start: NOW + 25 * 60, pos: {n: 1, barrier: true}},
      {kind: "queue", project: "proj-a", name: "my_pool_task", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", link: "proj-a", shared: p0.id,
       gpu_n: 1, excl: null, state: "vram", why: "显存不够：要 24 GiB", since: NOW - 15 * 60, start: NOW + 50 * 60, pos: {n: 2, barrier: false, behind: [null, "他人任务"]}},
    ];
    SU.hosts[1].status.waiting = [];
    SU.hosts[2].status.waiting = [
      {other: true, kind: "queue", project: null, name: null, gpu_n: 2, excl: "gpu", state: "excl", shared: p0.id,
       why: "等待独占资源排空", since: NOW - 40 * 60, start: NOW + 25 * 60, pos: {n: 1, barrier: true}},
      {kind: "queue", project: "proj-a", name: "aid_local_job", root: "/data/me/proj-a/local", queue: "jobs/local.txt",
       gpu_n: 1, state: "vram", why: "显存不够", since: NOW - 5 * 60, start: NOW + 30 * 60, pos: {n: 1, barrier: false}},
    ];
    const USER_ME = {name: "alice", role: "user", admin: false, ops: false, write: true, own: ["proj-a"], hosts: ["srv-a", "srv-b", "srv-aid"], pools: [p0.host_id], pool_member: true};
    const CU = accCtx(SU, USER_ME, "#/pool");
    const poolUser = page(CU, "#/pool");
    clean(poolUser, "#859 普通用户算力池页");
    has(poolUser, "共 3 · 本人 1 / 他人 2", "普通用户池卡排队标题应分本人与他人计数");
    has(poolUser, "他人排队", "普通用户应看到匿名他人排队占位");
    has(poolUser, "my_pool_task", "普通用户本人任务应完整展示");
    has(poolUser, "等待独占资源排空", "匿名行悬停仅含安全通用短文案");
    ok(!poolUser.includes("pool_other_secret") && !poolUser.includes("secret_ckpt"), "普通用户视图严禁泄露他人任务明细");
    const homeUser = page(CU, "#/");
    clean(homeUser, "#859 普通用户总览页");
    has(homeUser, "他人排队", "总览页应展示普通用户前方匿名占位行");
    has(homeUser, "aid_local_job", "普通用户总览应保留池外代领机非共享本地任务");
    ok((homeUser.match(/>他人排队</g) || []).length === 2, "普通用户总览池外代领机匿名共享等待项应去重不双计（仅保留池内 2 条匿名行）");
    ok(!homeUser.includes("队列受阻"), "匿名等待项（other:true, name:null）不得误归为队列受阻");
    const userAlerts = run(CU, "alertsOf(D.hosts[0])");
    ok(!userAlerts.some(a => /null|undefined|他人排队/.test(a.msg)), "匿名等待项不得误触发主机告警");

    // 3. 截断回归：单池排队超 POOL_QUEUE_ITEMS_MAX（items_total=3000, items_truncated=true）时，总览 KPI、tasksCard 标题与等待表均保留真实总数并展示截断提示；算力池页普通用户角标语义一致
    const ST = clone(SA);
    ST.pool.pools[0].queue = {lists: 2, claims: {"srv-a": 2}, backlog: 2998, items: mkPoolItems(8), items_total: 3000, items_truncated: true};
    const CT = accCtx(ST, ADMIN_ME, "#/");
    const homeTrunc = page(CT, "#/");
    clean(homeTrunc, "#859 管理员总览截断总数");
    has(homeTrunc, "/ 3001<small> 等</small>", "总览 KPI 应显示截断前池排队总数 3000 + 池外本地任务 1 = 3001（不得误显 13）");
    has(drw(CT, "#/kpi/work"), "明细显示前 13 条", "总览运行/排队抽屉应提示明细截断");
    has(homeTrunc, "等待 3001（仅显示前 13）", "总览 tasksCard 标题应显示截断前总数与明细条数");
    has(homeTrunc, 'data-pqmore="shared"', "在线模式下总览等待表底部应展示可点击的加载更多按钮");
    has(homeTrunc, "加载更多（已显示 12 / 共 3000 条，再加载 120 条）", "在线模式下总览等待表底部加载更多文案应含已显示、总数与下批条数");
    const CTOff = mkCtx(ovSrc, ST, {hash: "#/", filename: "overview.js", protocol: "file:", me: ADMIN_ME});
    const homeTruncOff = page(CTOff, "#/");
    has(homeTruncOff, "共 3000 条排队，当前列表仅显示前 12 条明细（另有 2988 条未载入）", "离线静态快照等待表底部应安全降级保留原静态说明文案");
    ok(!homeTruncOff.includes("data-pqmore"), "离线静态快照不得渲染不可点击的加载更多按钮");
    const STU = clone(SU);
    STU.pool.pools[0].queue.items_total = 3000;
    STU.pool.pools[0].queue.items_truncated = true;
    const poolUserTrunc = page(accCtx(STU, USER_ME, "#/pool"), "#/pool");
    clean(poolUserTrunc, "#859 普通用户池页截断总数");
    has(poolUserTrunc, "共 3000（仅显示前 3：本人 1 / 他人 2）", "普通用户截断态标题角标应明确前 N 条中的本人/他人构成");

    // 4. 开放池成员机 + 同盘池外机同时认领 domain 共享清单：总览保留且去重只出现 1 行（不被 managedByPool 静默吞掉，也不按 3 台重复刷）
    const SD = clone(SA);
    const domW = {kind: "queue", project: "proj-a", name: "dom_shared_job", root: "/data/me/proj-a/dom", queue: "jobs/dom.txt", shared: "domain",
      gpu_n: 1, state: "vram", why: "显存不够", since: NOW - 120, start: NOW + 600, pos: {n: 1, barrier: false}};
    SD.hosts[0].status.waiting.push(domW);
    SD.hosts[1].status.waiting.push(domW);
    SD.hosts[2].status.waiting.push(domW);
    const homeDom = page(accCtx(SD, ADMIN_ME, "#/"), "#/");
    clean(homeDom, "#859 开放池成员认领 domain 共享清单总览去重");
    ok((homeDom.match(/class="w-nm">dom_shared_job</g) || []).length === 1, "开放池成员与池外机同领 domain 共享任务时总览应保留且去重只出 1 行");

    // 5. 状态过期成员机（worker_up=false）直投等待标 stale=true：在算力池页与总览页均保留并标出「状态过期」
    const SS = clone(SA);
    SS.hosts[0].worker_up = false;
    SS.pool.pools[0].queue = {
      lists: 0, claims: {}, backlog: 0,
      items: [{kind: "queue", project: "proj-a", name: "stale_direct_only", root: "/data/me/proj-a/q", queue: "jobs/d.txt",
               link: "proj-a", host: "srv-a", est_host: null, shared: null, backlog: false, gpu_n: 1, excl: null,
               state: "vram", why: "显存不够", since: NOW - 3600, start: null, pos: {n: 1, barrier: false}, pool_rank: 1, stale: true}],
    };
    SS.hosts[2].status.waiting = [];
    const poolStale = page(accCtx(SS, ADMIN_ME, "#/pool"), "#/pool");
    const homeStale = page(accCtx(SS, ADMIN_ME, "#/"), "#/");
    has(poolStale, "stale_direct_only", "算力池页应保留状态过期成员机的最后已知直投等待");
    has(poolStale, "状态过期", "算力池页应标明过期等待项状态不新鲜");
    has(homeStale, "stale_direct_only", "总览页应保留状态过期成员机的最后已知直投等待");
    has(homeStale, "状态过期", "总览页应标明过期等待项状态不新鲜");

    // 6. 无排队态：保持单行轻量提示不占高度
    const SE = clone(SA);
    SE.pool.pools[0].queue = {lists: 1, claims: {"srv-a": 1}, backlog: 0, items: []};
    const poolEmpty = page(accCtx(SE, ADMIN_ME, "#/pool"), "#/pool");
    has(poolEmpty, "当前无排队任务 · 共享清单 1 条；认领中 srv-a 1 行", "有活跃共享清单但无排队时应展示单行轻量提示");
    ok(!poolEmpty.includes('<table class="waittbl'), "无排队时不应渲染空排队表");
  });

  t("overview", "#889 PR3 总览多卡主机紧凑微状态条、混合保活/排空留卡、混池规格摘要与多卡显存不均衡分布", () => {
    const {OVMG, OVMGU, accCtx, ADMIN_ME, OWNER_ME} = ctx;
    const A = accCtx(OVMG, ADMIN_ME, "#/");
    const hCompact = page(A, "#/");
    clean(hCompact, "#889 管理员多卡总览（紧凑模式）");
    has(hCompact, "4卡 · 空1", "4 卡异构机应展示 4卡 · 空1");
    has(hCompact, "8卡 · 空4", "8 卡单容器机（4忙2保活2空）应展示 8卡 · 空4");
    has(hCompact, 'class="hc-gstrip hrow-gstrip"', "多卡紧凑行应渲染逐卡微状态条 .hc-gstrip");
    has(hCompact, 'class="bar xs hrow-bar"', "多卡紧凑行仍保留 4px 水平显存微条");
    ok(!hCompact.includes('class="gt'), "多卡总览不得恢复厚重竖柱阵 .gt");
    has(hCompact, "2忙 1保活", "4 卡机 2 忙 1 保活 1 留卡应露出混合保活态");
    has(hCompact, "4忙 2保活", "8 卡机 4 忙 2 保活应露出混合保活态");
    has(hCompact, "留卡", "排空留卡主机应露出留卡徽标");
    has(hCompact, "单机最大空 1 卡", "混池摘要条应展示单机最大空卡");
    has(hCompact, "1×4卡 + 2×1卡", "混池摘要条应展示按卡数规格分布");
    has(hCompact, "GPU 0,1", "2 卡在跑任务应展示占用卡号 GPU 0,1");
    has(hCompact, "GPU 0,1,2,3", "4 卡在跑任务应展示占用卡号 GPU 0,1,2,3");
    has(hCompact, ">不均<", "22G/14G 不均衡 2 卡任务应在表格行标出不均徽标");
    // 展开显存不均衡任务详情：逐卡分布胶囊 + 最重卡高亮 + 单卡峰值
    const detHtml = run(A, `(() => { const h = D.hosts.find(x => x.id === "gpu4-a"); const j = h.status.running[0]; return jobDetail({...j, h}); })()`);
    clean(detHtml, "#889 多卡任务详情");
    has(detHtml, 'class="vram-dist"', "多卡任务详情应渲染逐卡显存分布 .vram-dist");
    has(detHtml, 'class="vram-pill num hi">#0 22.0G↑', "最重卡 GPU 0 应带 .hi 高亮与上箭头");
    has(detHtml, "显存不均衡", "不均衡任务详情应标出显存不均衡");
    has(detHtml, "单卡峰 <b>24.0</b> GiB", "多卡详情应展示单卡峰值 vram_card_peak");
    // 已完成多卡任务表（真实 usage_rec 结构：gpu 为字符串型号、gpus 为 4 UUID）展示 4卡 徽标与单卡峰值
    const doneHtml = run(A, `doneTable(D.hosts.find(x => x.id === "gpu4-a").done)`);
    has(doneHtml, '>4卡<', "真实 usage_rec 格式已完成 4 卡任务应展示 4卡 徽标");
    has(doneHtml, '>24.0<span class="mut"> 单卡</span>', "真实 usage_rec 格式已完成多卡任务显存列应展示单卡峰值");
    has(tips(doneHtml), "单卡峰值 24.0 GiB", "已完成多卡任务显存悬停应展示单卡峰值与合计峰值");
    // 切换卡片模式，验证同一 hostGpuBlock 输出一致微条与悬停口径
    clickOn(A, "[data-hact]", {hact: "host-mode", v: "card"});
    const hCard = el(A, "view").innerHTML;
    clean(hCard, "#889 管理员多卡总览（卡片模式）");
    has(hCard, 'class="hc-gstrip"', "卡片模式多卡主机应渲染 .hc-gstrip");
    has(tips(hCard), "2×A100 + 2×L40", "卡片模式悬停应含异构卡型 2×A100 + 2×L40");
    has(tips(hCard), "排空留卡", "卡片模式悬停应含排空留卡说明");
    // 普通用户视角总览隐私脱敏验证
    const U = accCtx(OVMGU, {...OWNER_ME, hosts: ["gpu4-a", "gpu1-b", "gpu1-c", "gpu8-d"], pools: ["pool:mix", "pool:maint"], pool_member: true}, "#/");
    const hUser = page(U, "#/");
    clean(hUser, "#889 普通用户多卡总览");
    has(hUser, "留卡", "普通用户应看到排空留卡状态标签");
    has(tips(hUser), "为 4 卡独占任务排空留卡", "普通用户悬停应显示脱敏后的留卡原因");
    ok(!hUser.includes("bob_mp4_excl") && !hUser.includes("sec_repo") && !hUser.includes("proj-b"),
      "普通用户总览页严禁泄露他人留卡任务名、项目名或路径");
    // 回归：纯 CPU 与单卡任务详情不渲染「多卡与显存」行；0 忙 + 1 留卡 + 3 保活主机不出现「0忙 3保活」
    const detCpu = run(A, `(() => { const h = D.hosts[0]; return jobDetail({project: "proj-a", name: "cpu_only", gpus: [], gpu_n: 0, use: {vram: 0, vram_peak: 0, vram_card_peak: 0}, h}); })()`);
    ok(!detCpu.includes("多卡与显存"), "纯 CPU 任务详情不应误渲染多卡与显存行");
    const detOne = run(A, `(() => { const h = D.hosts[0]; return jobDetail({project: "proj-a", name: "gpu_one", gpus: ["GPU-4a-0"], gpu_n: 1, use: {vram: 10240, vram_peak: 10240, vram_card_peak: 10240}, h}); })()`);
    ok(!detOne.includes("多卡与显存"), "普通单卡任务详情不应误渲染多卡与显存行");
    const holdKaHtml = run(A, `(() => {
      const h = {
        id: "h-hold-ka", status: {
          info: {gpus: [0, 1, 2, 3].map(i => ({i, uuid: "HK-" + i, name: "NVIDIA A100", used: i < 3 ? 500 : 0, total: 40960, util: 0}))},
          running: [], external: [],
          gpu_procs: [0, 1, 2].map(i => ({uuid: "HK-" + i, owner: "keepalive", ka: true, mb: 500})),
          gpu_busy: Object.fromEntries([0, 1, 2].map(i => ["HK-" + i, {now: 0, m10: 0, ka: 90}])),
          room: {gpus: {}, hold_summary: [{kind: "excl", cards: ["HK-3"], card_indices: [3], all_cards: false, until: null, gpu_n: 4, label: "为 4 卡独占任务排空留卡"}]},
        },
      };
      return hostGpuBlock(h, h.status.info.gpus, {compact: false});
    })()`);
    has(holdKaHtml, "3保活", "0 忙 + 1 留卡 + 3 保活主机应展示 3保活");
    ok(!holdKaHtml.includes("0忙"), "0 忙 + 留卡 + 保活主机绝不应出现「0忙」");
    // 终审回归（PR #911）：借用主机对方刚退处于 GUEST_QUIET_S 冷静期（gpu_procs 为空，仅 room.owner 含卡 0），总览不得把卡 0 计入空卡，主机页显「对方暂停放行」
    const ownerQuietRes = run(A, `(() => {
      const h = {
        id: "h-brw-quiet", label: "借 OWNER", worker_up: true,
        status: {
          info: {gpus: [
            {i: 0, uuid: "BQ-0", name: "NVIDIA A100", used: 0, total: 40960, util: 0},
            {i: 1, uuid: "BQ-1", name: "NVIDIA A100", used: 0, total: 40960, util: 0},
          ]},
          running: [], external: [], gpu_procs: [], gpu_busy: {},
          room: {gpus: {"BQ-0": 0, "BQ-1": 40960}, owner: ["BQ-0"], unacct: []},
        },
      };
      return {
        block: hostGpuBlock(h, h.status.info.gpus, {compact: false}),
        res: resCard(h),
      };
    })()`);
    has(ownerQuietRes.block, "2卡 · 空1", "room.owner 暂停放行的卡必须排除出总览空卡数");
    has(tips(ownerQuietRes.block), "暂停放行", "总览悬停应说明卡 0 暂停放行");
    has(ownerQuietRes.res, "对方暂停放行", "主机页资源卡应标注对方暂停放行");
    // 熔断清盘回归：4 卡机运行 1 卡 excl="host"（管理员与普通用户脱敏双视角）总览必须显示「4卡 · 空0」而非「空3」，主机页标「整机独占锁定」
    const xhostVis = run(A, `(() => {
      const h = {
        id: "h-xhost", label: "4卡独占机", worker_up: true,
        status: {
          info: {gpus: [0, 1, 2, 3].map(i => ({i, uuid: "HX-" + i, name: "NVIDIA A100", used: i === 0 ? 12000 : 0, total: 40960, util: i === 0 ? 75 : 0}))},
          running: [{project: "proj-a", name: "xhost_1g", gpus: ["HX-0"], excl: "host", hold: false}],
          external: [], gpu_procs: [], gpu_busy: {},
          room: {gpus: {"HX-0": 0, "HX-1": 40960, "HX-2": 40960, "HX-3": 40960}, owner: [], unacct: []},
        },
      };
      const hu = {
        ...h,
        status: {
          ...h.status,
          running: [{other: true, project: null, name: null, gpus: ["HX-0"], gpu_n: 1, excl: "host", hold: false}],
        },
      };
      return {
        admBlock: hostGpuBlock(h, h.status.info.gpus, {compact: false}),
        admRes: resCard(h),
        usrBlock: hostGpuBlock(hu, hu.status.info.gpus, {compact: false}),
        usrNow: hostNowSec(hu),
      };
    })()`);
    has(xhostVis.admBlock, "4卡 · 空0", "4 卡机跑 1 卡 excl=host 时总览必须显示 4卡 · 空0");
    ok(!xhostVis.admBlock.includes("空3"), "绝不可误显空 3");
    has(xhostVis.admRes, "整机独占锁定", "主机页未绑卡应标整机独占锁定");
    has(xhostVis.usrBlock, "4卡 · 空0", "普通用户脱敏视角下他人 excl=host 也必须显示 4卡 · 空0");
    has(xhostVis.usrNow, "他人整机独占锁定", "普通用户主机详情抽屉应显示他人整机独占锁定且零泄名");
    ok(!xhostVis.usrNow.includes("xhost_1g"), "普通用户抽屉不得泄露他人整机独占任务名");
  });

  t("overview", "#1110 批 B 瘦身契约：任务卡顶栏合并问号与移出缩放、项目与调度常态收敛菜单/紧急态外露、项目算力去空占位", () => {
    const S = clone(OV);
    S.sched.projects[0].person = "ME"; S.sched.projects[1].person = "ME";
    S.sched.projects[0].focus = {until: NOW + 3600, hosts: null};
    S.sched.projects[1].focus = null; S.sched.projects[1].paused = null; S.sched.projects[1].w = 2;
    const C = accCtx(S, ADMIN_ME, "#/");
    const h = page(C, "#/"); clean(h, "#1110 总览瘦身");
    // 1. tasksCard 顶栏无重复 ⓘ，缩放按钮不在 #tlbar 中而在 #tlkey 中
    const tCard = h.slice(h.indexOf('id="hmod-tasks"'), h.indexOf('id="hmod-hosts"'));
    ok(!tCard.includes('class="hi"'), "任务卡标题栏不应再出现重复 ⓘ 图标");
    has(tCard, 'data-help="home_tl"', "任务卡标题栏保留单一 ? 微提示");
    ok(!el(C, "tlbar").innerHTML.includes("data-tz="), "缩放按钮应撤出主顶栏 #tlbar");
    has(el(C, "tlkey").innerHTML, 'class="seg tl-zoom"', "缩放按钮应留在 #tlkey 下方次级区");
    // 2. projectsSchedCard：常态行收敛进调度菜单并显示非默认权重徽标；优先/暂停态外露 1 个紧急解除按钮
    const pCard = run(C, "projectsSchedCard()");
    ok(!pCard.includes('class="hi"'), "项目与调度标题栏不应再出现重复 ⓘ");
    has(pCard, 'data-sch="uf" data-p="proj-a"', "优先中项目行尾应外露一键撤销优先按钮");
    has(pCard, 'data-popmenu="proj-sched" data-id="proj-b"', "常态行应收敛为单一「调度 ▾」菜单");
    ok(!pCard.includes('data-sch="f" data-p="proj-b"') && !pCard.includes('data-sch="p" data-p="proj-b"'), "常态行不应平铺优先/暂停按钮");
    const wPop = run(C, '(() => { const old = POP; schedAct("wpop", "proj-b"); const s = projectsSchedCard(); POP = old; return s; })()');
    has(wPop, 'data-sch="wu" data-p="proj-b"', "调度菜单打开权重浮窗应复用唯一 schedW 控件");
    // 3. projComputeSec：无借用机且无在线临时实例时不输出两块空态长文字占位块
    const S0 = clone(OV);
    S0.hosts = S0.hosts.filter(x => !x.borrow && !x.ephemeral);
    const C0 = accCtx(S0, ADMIN_ME, "#/p/proj-a/manage");
    const comp0 = run(C0, "projComputeSec(D.projects[0])");
    ok(!comp0.includes("当前没有借用中的组内主机") && !comp0.includes("当前没有在线的临时实例"), "无借用机与临时实例时应移除占空间的空态占位块");
  });

  t("overview", "#1136 管理员 KPI 方案 A：4 卡/无租期 3 卡/无 GPU 回退、全 4 抽屉与 DSTACK 返回", () => {
    const SA = clone(OV);
    SA.hosts[0].lease_end = NOW + 5 * H;
    SA.hosts[1].lease_end = NOW + 2 * H;
    const CA = accCtx(SA, ADMIN_ME, "#/");
    const hA = page(CA, "#/");
    clean(hA, "#1136 管理员总览 4 卡");
    has(hA, 'class="kpis k4"', "管理员有租期应为 4 列");
    ok((hA.match(/<span class="kh">明细<\/span>/g) || []).length === 4, "4 张卡均带右上角「明细」");
    ok(!hA.includes('data-hjump="hmod-projects"') && !hA.includes('data-hjump="home-alerts"'), "KPI 卡不再保留分裂的页内跳转行为");
    has(hA, "可用算力"); has(hA, "最早到期租期"); has(hA, "告警与健康");

    const dComp = drw(CA, "#/kpi/compute");
    clean(dComp, "#1136/#1377 管理员 compute 抽屉");
    has(dComp, "其他可用主机"); has(dComp, 'href="#/hosts"'); has(dComp, 'data-drw="#/host-drw/srv-a"');
    has(dComp, 'class="dft kdrw-ft"', "抽屉底栏应使用带间距的 .kdrw-ft");
    has(el(CA, "view").innerHTML, 'class="kpi kpi-go on" tabindex="0" role="button" data-drw="#/kpi/compute"', "打开 compute 抽屉时对应 KPI 卡应高亮 .on");

    const dWork = drw(CA, "#/kpi/work");
    clean(dWork, "#1136 管理员 work 抽屉");
    has(dWork, "各项目在跑与排队"); has(dWork, 'data-hjump="hmod-tasks"'); has(dWork, 'class="dft kdrw-ft"');

    const dLease = drw(CA, "#/kpi/lease");
    clean(dLease, "#1136 管理员 lease 抽屉");
    has(dLease, "全部到期排期（按剩余时间升序）");
    ok(dLease.indexOf('data-drw="#/host-drw/srv-b"') < dLease.indexOf('data-drw="#/host-drw/srv-a"'), "租期排期抽屉必须按剩余时间升序排列");
    has(dLease, 'href="#/hosts/scm"');
    run(CA, 'nav(DH.host("srv-b"))');
    has(el(CA, "drwp").innerHTML, "返回租期排期", "从租期排期切主机详情应经 DSTACK 显示返回租期排期");

    const dAlerts = drw(CA, "#/kpi/alerts");
    clean(dAlerts, "#1136 管理员 alerts 抽屉");
    has(dAlerts, "全部告警"); has(dAlerts, 'href="#/hosts"');

    const SAOk = clone(OVS);
    SAOk.lan = {ok: true}; SAOk.fleet = null; SAOk.disk = null; SAOk.projects = [];
    SAOk.hosts = [{id: "cpu-only", label: "CPU 机", worker_up: true, status: {info: {gpus: [], mem: {used: 2, limit: 16}}, running: [], waiting: []}}];
    const CAOk = accCtx(SAOk, ADMIN_ME, "#/");
    const hCpu = page(CAOk, "#/");
    clean(hCpu, "#1136 无 GPU 且无告警管理员总览");
    has(hCpu, 'class="kpis k3"', "无租期主机管理员呈 3 卡");
    has(hCpu, "1<small> / 1 台在线</small>", "无 GPU 主机可用算力卡应回退显示主机在线数");
    has(hCpu, "1 / 1 台 worker 在线", "无告警副标应显示 worker 在线");
    has(drw(CAOk, "#/kpi/alerts"), "各主机 worker 在线状态");
  });

  t("overview", "#1136 普通用户有池 4 卡：脱敏、截断排队不归零、零 GPU 池同源与共享主机状态不矛盾", () => {
    const SU = clone(OV);
    SU.projects = [SU.projects[0]];
    SU.fleet = {scope: "all", servers: [{id: "adm-srv", holder: "SECRET_ADMIN", state: "down", down: "全组运维异常", since: NOW - 600}], mine: [], quota: {public: 99, public_max: 8}};
    SU.disk = {df: {total: 1000, free: 500}, alerts: []};
    SU.hosts = [{
      id: "pool-h1", label: "池机 1", pool_id: "gpu-pool", pool_label: "A100 池", worker_up: true, lease_end: NOW + 4 * H,
      status: {
        info: {gpus: [{i: 0, uuid: "g0", used: 10000, total: 40960, util: 60}, {i: 1, uuid: "g1", used: 0, total: 40960, util: 0}], mem: {used: 10, limit: 64}},
        running: [{other: true, project: null, name: null, gpus: ["g0"], t0: NOW - 300}],
        waiting: [{kind: "queue", other: true, project: null, name: null, shared: "gpu-pool", state: "vram", since: NOW - 120}],
        plan: {t: NOW, lanes: [{other: true, project: "SECRET_OTHER_PROJ", end: NOW + 20 * H, jobs: [{name: "secret_job", run: true, t1: NOW + 20 * H}]}]},
      },
    }];
    // 池排队超 120 条被截断：前 120 条均为匿名他人任务，本人第 121 条在 my_stat.queued=1 中
    SU.pool = {
      error: "ADMIN_POOL_CFG_ERR",
      pools: [{
        id: "gpu-pool", host_id: "pool:gpu-pool", label: "A100 池", exclusive: true,
        gpus: 8, free_gpus: 3, sched_free_gpus: 2, max_free_gpus: 2, online: 2, total: 2, running: 2, queued: 121,
        contended: true, active_w: 2,
        queue: {lists: 2, backlog: 121, items_total: 121, items_truncated: true, items: [
          {kind: "queue", other: true, project: null, name: null, shared: "gpu-pool", state: "vram", since: NOW - 120},
        ]},
        my_stat: {gpus: 0, running: 0, queued: 1, weight: 1, deserved_all: 2.5, deserved_active: 4},
        user_stats: [{self: true, user: "amy", name: "amy", gpus: 0, running: 0, queued: 1, weight: 1, deserved: 2.5}, {anon: true, gpus: 5, queued: 120}],
        hosts: [{id: "pool-h1", online: true, drain: false, returned: false, gpus: 2, free_gpus: 1}],
      }, {
        id: "beta-pool", host_id: "pool:beta-pool", label: "Beta 池", exclusive: false,
        gpus: 4, free_gpus: 1, sched_free_gpus: 1, max_free_gpus: 1, online: 1, total: 1, running: 1, queued: 0,
        queue: {lists: 0, backlog: 0, items_total: 0, items: []}, my_stat: null, hosts: [],
      }],
    };
    const UME = {...USER_ME, own: ["proj-a"], hosts: ["pool-h1"], pools: ["pool:gpu-pool", "pool:beta-pool"]};
    const CU = accCtx(SU, UME, "#/");
    const hU = page(CU, "#/");
    clean(hU, "#1136 普通用户有池 4 卡");
    has(hU, 'class="kpis k4"', "普通用户有算力池应呈 4 卡");
    has(hU, "可立跑 3<small> 卡</small>"); has(hU, "单机连空 2 卡 · 全池排队 121");
    has(hU, "0<small> 跑</small> / 1<small> 等</small>", "池队列截断时普通用户排队总数必须消费 my_stat.queued=1，不得误归零");
    has(hU, "含 1 池待刷新", "部分池缺 my_stat 时配额卡应明确标示待刷新池数");
    ok(!hU.includes("SECRET_ADMIN") && !hU.includes("ADMIN_POOL_CFG_ERR") && !hU.includes("SECRET_OTHER_PROJ") && !hU.includes("secret_job"),
      "普通用户总览不得泄露管理员运维或他人信息");
    for (const rid of ["compute", "work", "quota", "alerts"]) {
      const dh = drw(CU, `#/kpi/${rid}`);
      clean(dh, `#1136 普通用户 ${rid} 抽屉`);
      ok(!dh.includes("SECRET_ADMIN") && !dh.includes("ADMIN_POOL_CFG_ERR") && !dh.includes("SECRET_OTHER_PROJ") && !dh.includes("secret_job"));
    }
    has(drw(CU, "#/kpi/work"), "另有 1 条本人池排队在队列靠后位置未载入明细");
    has(drw(CU, "#/kpi/quota"), "另有 1 池待刷新");
    // P2-2: 共享主机上他人任务在跑，本人无任务，告警抽屉不得同时显示「在跑」和「空闲」
    const dAl = drw(CU, "#/kpi/alerts");
    has(dAl, "本人无任务", "他人占卡在跑时普通用户告警抽屉右侧应标「本人无任务」而非「空闲」");
    ok(!dAl.includes(">空闲<"), "整机在跑时不得误标「空闲」");

    // P2-1: 有池但池内 0 GPU 且本人另有在线 GPU 主机时，卡片与 compute 抽屉口径严格同源（均回退主机空卡）
    const SUZeroPool = clone(SU);
    SUZeroPool.pool.pools = [{...SU.pool.pools[0], gpus: 0, free_gpus: 0, sched_free_gpus: 0, max_free_gpus: 0, online: 0, total: 0, hosts: []}];
    SUZeroPool.hosts[0].pool_id = null; SUZeroPool.hosts[0].pool_label = null;
    const CZP = accCtx(SUZeroPool, UME, "#/");
    const hZP = page(CZP, "#/");
    has(hZP, "空 1<small> / 2 卡</small>", "零 GPU 池但本人有 GPU 主机时卡片回退主机空卡");
    const dZP = drw(CZP, "#/kpi/compute");
    has(dZP, "空闲 GPU", "零 GPU 池时 compute 抽屉顶部统计格必须与卡片同源回退，不得出现可立跑 0/0");
    ok(!dZP.includes("可立跑空卡"), "usePoolCompute=false 时抽屉不得展示可立跑空卡");

    // 可立跑为 0 时标黄
    const SU0 = clone(SU);
    SU0.pool.pools = [{...SU.pool.pools[0], sched_free_gpus: 0, free_gpus: 0, max_free_gpus: 0}];
    has(page(accCtx(SU0, UME, "#/"), "#/"), 'style="color:var(--warn)">可立跑 0<small> 卡</small>', "无可立跑卡时主值应标黄");
  });

  t("overview", "#1136 普通用户本人租期机判定与零 fops 泄露（排除他人共享独立机/借用机/撤权残留机）", () => {
    const baseHost = (id, extra) => ({
      id, label: id, worker_up: true, lease_end: NOW + 4 * H,
      status: {info: {gpus: [{i: 0, uuid: "g0", used: 0, total: 16384, util: 0}], mem: {used: 1, limit: 16}}, running: [], waiting: []},
      ...extra,
    });
    const S = clone(OV);
    S.projects = [S.projects[0]]; S.pool = null; S.disk = {df: {total: 100, free: 80}, alerts: []};
    // 注入带全局管理员 fops 策略的混合快照（测试普通用户严禁读取 fops）
    S.fleet = {
      scope: "all", servers: [], mine: [],
      ops: {auto_renew: {enabled: true, enabled_by_id: {"own-ext": true}, skip: {"own-ext": {lease_end: NOW + 4 * H, by: "ADMIN_SECRET"}}, blocked: {"own-ext": "ADMIN_BLOCK_REASON"}}},
    };
    S.hosts = [
      baseHost("other-shared", {standalone: true, host_kind: "owner_shared", owner: "bob"}),
      baseHost("borrowed-h", {borrow: {holder: "bob", until: NOW + 2 * H}}),
      baseHost("revoked-h", {}),  // 撤销授权后仅因历史车道留在 D.hosts，不在 ME.hosts 中
    ];
    const UME = {...USER_ME, name: "amy", own: ["proj-a"], hosts: ["other-shared", "borrowed-h"], pools: []};
    // 1) 仅有他人共享机/借用机/撤权残留机：均不计入本人租期机，呈 3 卡且无 quota
    const CNoOwn = accCtx(S, UME, "#/");
    const h3 = page(CNoOwn, "#/");
    clean(h3, "#1136 普通用户排除非本人租期机呈 3 卡");
    has(h3, 'class="kpis k3"', "他人共享独立机、借用机与撤权残留机不得计入本人租期机");
    ok(!h3.includes('data-hkpi="quota"'), "无池且无本人租期机时不得渲染 quota 卡");

    // 2) 新增本人独立外租机：仅纳入本人外租机呈 4 卡，且抽屉绝不泄露全局 fops 的 ADMIN_SECRET / ADMIN_BLOCK_REASON / 本期不续
    const SWithOwn = clone(S);
    SWithOwn.hosts.push(baseHost("own-ext", {standalone: true, host_kind: "personal", owner: "amy", platform_kind: "other"}));
    const COwn = accCtx(SWithOwn, {...UME, hosts: [...UME.hosts, "own-ext"]}, "#/");
    const h4 = page(COwn, "#/");
    has(h4, 'class="kpis k4"'); has(h4, "最早到期租期"); has(h4, "own-ext");
    const dQ = drw(COwn, "#/kpi/quota");
    clean(dQ, "#1136 本人外租机 quota 抽屉");
    has(dQ, "own-ext"); has(dQ, "外租需续租");
    ok(!dQ.includes("other-shared") && !dQ.includes("borrowed-h") && !dQ.includes("revoked-h"), "非本人租期机不得出现在本人租期排期中");
    ok(!dQ.includes("ADMIN_SECRET") && !dQ.includes("ADMIN_BLOCK_REASON") && !dQ.includes("本期不续") && !dQ.includes("自动续租"),
      "普通用户租期明细绝不得读取全局 fops() 管理员运维策略");
  });

  t("overview", "#1136 KPI 抽屉角色/可用性硬守卫：直达越权或失效抽屉自动归一化并清理 DSTACK", () => {
    // 1) 普通用户无租期无池直达 #/kpi/lease 或 #/kpi/quota -> 归一化回 #/ 且不打开抽屉
    const SU = clone(OV);
    SU.projects = [SU.projects[0]]; SU.pool = null; SU.fleet = null;
    SU.hosts = [{id: "h-u", label: "自用机", worker_up: true, status: {info: {gpus: [], mem: {used: 1, limit: 8}}, running: [], waiting: []}}];
    const CU = accCtx(SU, {...USER_ME, own: ["proj-a"], hosts: ["h-u"], pools: []}, "#/");
    for (const badHash of ["#/kpi/lease", "#/kpi/quota"]) {
      page(CU, badHash);
      ok(run(CU, "location.hash") === "#/" && !run(CU, "DKEY"), `普通用户直达无效 ${badHash} 应归一化回 #/ 且关闭抽屉`);
    }
    // 2) 管理员直达 #/kpi/quota -> 归一化回 #/
    const CA = accCtx(clone(OV), ADMIN_ME, "#/");
    page(CA, "#/kpi/quota");
    ok(run(CA, "location.hash") === "#/" && !run(CA, "DKEY"), "管理员直达 #/kpi/quota 应归一化回 #/");
    // 3) 管理员在 #/kpi/lease 切进主机抽屉后，租期主机消失 -> DSTACK 失效项被清理，不露出失效「返回租期排期」按钮
    page(CA, "#/kpi/lease");
    run(CA, 'nav(DH.host("srv-a"))');
    has(el(CA, "drwp").innerHTML, "返回租期排期");
    run(CA, 'for (const h of D.hosts) delete h.lease_end; render(false);');
    ok(!el(CA, "drwp").innerHTML.includes("返回租期排期"), "租期消失后 DSTACK 中失效的 #/kpi/lease 应自动清除");
  });

  t("overview", "#1136 KPI 边界与 XSS 回归：特殊字符里程碑转义、空账户保留安全告警与恶意快照 5 路由", () => {
    // 1) P2-3: 特殊字符项目标题里程碑进入 kpiSumGrid 必须完全转义
    const SBad = clone(OV);
    SBad.projects[0].title = "项目" + BAD;
    SBad.projects[0].markers = [{label: "截稿" + BAD, ts: NOW + 7200}];
    const CBad = accCtx(SBad, ADMIN_ME, "#/");
    const dWork = drw(CBad, "#/kpi/work");
    clean(dWork, "#1136 特殊字符项目标题里程碑 work 抽屉");
    has(dWork, BADESC, "特殊字符里程碑与项目标题应转义保留");

    // 2) P2-4: 空账户（无主机/无项目/无池）存在本人共享盘/服务器告警时，提前返回新手引导前必须保留 #home-alerts，且 work 抽屉隐藏无效定位按钮
    const SEmpty = clone(OVS);
    SEmpty.hosts = []; SEmpty.projects = []; SEmpty.pool = null; SEmpty.fleet = null;
    SEmpty.disk = {df: {total: 100, free: 5}, alerts: [{notify: true, msg: "个人目录超预警线"}]};
    const CEmp = accCtx(SEmpty, {...USER_ME, own: [], hosts: [], pools: []}, "#/");
    const hEmp = page(CEmp, "#/");
    clean(hEmp, "#1136 空账户告警与引导");
    has(hEmp, 'id="home-alerts"', "空账户存在告警时提前返回新手引导必须保留 #home-alerts 安全红框");
    has(hEmp, "个人目录超预警线");
    has(hEmp, "开始使用");
    const dEmpWork = drw(CEmp, "#/kpi/work");
    ok(!dEmpWork.includes('data-hjump="hmod-tasks"'), "无任务区模块的空账户 work 抽屉应隐藏无效的定位任务区按钮");

    // 3) 恶意快照下有效 KPI 抽屉路由零 XSS
    const CE = ovCtx(OVE, RRE, "#/");
    for (const rid of ["compute", "work", "lease", "alerts"]) clean(drw(CE, `#/kpi/${rid}`), `#1136 恶意快照 ${rid} 抽屉`);
  });

  t("overview", "#1187 协作透明度与真实 ETA 回归：他人 t1/prog_pct=0/无 t1、person、behind_person、池实名缺项不回退、共享盘 by_person", () => {
    const S = clone(OVUP);
    const h0 = S.hosts[0];
    // 1) 运行表：他人 t1 + prog_pct=38、prog_pct=0、无 t1（即使塞入 est_min 也绝不兜底防假超时）、无 person 回退与 XSS 转义
    h0.status.running = [
      {other: true, person: "Bob", project: null, name: null, kind: "queue", gpus: [h0.status.info.gpus[0].uuid], gpu_n: 1,
        t0: NOW - 1800, t1: NOW + 1800, prog_pct: 38, hold: false, use: {vram: 4096, ram: 8, cores: 4}},
      {other: true, person: "Carol", project: null, name: null, kind: "queue", gpus: [h0.status.info.gpus[0].uuid], gpu_n: 1,
        t0: NOW - 600, t1: NOW + 3600, prog_pct: 0, hold: false, use: {vram: 1024, ram: 4, cores: 2}},
      {other: true, person: "Dave", project: null, name: null, kind: "queue", gpus: [], gpu_n: 0,
        t0: NOW - 7200, est_min: 10, hold: false, use: {ram: 2, cores: 1}},
      {other: true, person: null, project: null, name: null, kind: "queue", gpus: [], gpu_n: 0,
        t0: NOW - 900, t1: NOW + 900, hold: false, use: {ram: 1, cores: 1}},
      {other: true, person: "X" + BAD, project: null, name: null, kind: "queue", gpus: [], gpu_n: 0,
        t0: NOW - 300, hold: false, use: {ram: 1, cores: 1}},
    ];
    // 2) 排队表：他人带 person 与无 person；本人带 pos.behind_person/behind_gpu_n/behind_until 与无 behind_person 回退
    const untilTs = NOW + 2400;
    h0.status.waiting = [
      {other: true, person: "Bob", project: null, name: null, gpu_n: 2, pos: {n: 1, barrier: true}, state: "vram", since: NOW - 2400},
      {other: true, person: null, project: null, name: null, gpu_n: 1, pos: {n: 2, barrier: false}, state: "vram", since: NOW - 600},
      {project: "proj-a", name: "my_wait_bob", link: "proj-a", gpu_n: 1, state: "fair", why: "等待公平份额轮次", since: NOW - 300,
        pos: {n: 3, barrier: false, behind: [null, "他人任务"], behind_person: "Bob", behind_gpu_n: 2, behind_until: untilTs}},
      {project: "proj-a", name: "my_wait_anon", link: "proj-a", gpu_n: 1, state: "fair", why: "等待公平份额轮次", since: NOW - 120,
        pos: {n: 4, barrier: false, behind: [null, "他人任务"], behind_person: null}},
    ];
    // 3) 时间线 occ：含 person 与无 t1 的在跑条目（不产生 NaN，画到快照时刻）
    S.occ[h0.id] = [
      {other: true, person: "Bob", p: null, n: "他人占用", lane: null, st: "run", g: [0], t0: NOW - 1800, t1: NOW + 1800},
      {other: true, person: "Dave", p: null, n: "他人占用", lane: null, st: "run", g: [], t0: NOW - 7200},
    ];
    // 4) 算力池实名缺 crank / puse 时绝不回退本人 crank / puse
    const p0 = S.pool.pools[0];
    p0.crank_n = 3;
    p0.user_stats = [
      {self: true, user: "amy", name: "OWNER", gpus: 1.0, running: 1, queued: 2, weight: 2, deserved: 1.5, active: true, puse: 12.0, crank: 2},
      {other: true, name: "Bob", gpus: 2.0, running: 1, queued: 1, weight: 1, deserved: 1.0, active: true},
      {other: true, name: "Eve", gpus: 0.0, running: 0, queued: 0, weight: 1, deserved: 0.5, active: false},
    ];
    p0.idle_other_count = 1;
    // 5) 共享盘 by_person 只读总额（含本人 OWNER 与他人 Bob / Carol）
    S.disk = {
      root: "/data", warn_gb: 200, soon_days: 7, person: "OWNER", pending: 0, units: 2, scanner: "srv-a", at: NOW - 300,
      df: {total: 1000 * 1073741824, used: 420 * 1073741824, free: 580 * 1073741824},
      colors: {OWNER: "#2563eb"},
      owners: [
        {name: "OWNER", person: true, b: 120 * 1073741824, d24: 0, d7: 0, cold: 10 * 1073741824, n: 100, m: NOW - 3600, t0: NOW - 600, dirs: ["owner_dir"], units: []},
        {name: "公共", public: true, b: 80 * 1073741824, d24: 0, d7: 0, cold: 0, n: 20, m: NOW - 3600, t0: NOW - 600, dirs: ["datasets"], units: []},
      ],
      by_person: [
        {name: "Bob", b: 200 * 1073741824},
        {name: "OWNER", b: 120 * 1073741824},
        {name: "Carol", b: 20 * 1073741824},
      ],
    };

    const U = accCtx(S, {...OWNER_ME, name: "amy", admin: false, pools: ["pool"], pool_member: true});
    // 验证 etaOf 对他人严格只认 t1、绝不拿 est_min 兜底
    const etaRes = run(U, `(() => { const h = D.hosts[0]; return h.status.running.map(j => etaOf({...j, h})); })()`);
    ok(etaRes[0] && etaRes[0].ts === NOW + 1800, "他人任务有 t1 时 etaOf 应精确返回 t1");
    ok(etaRes[2] === null, "他人任务无 t1 且带 est_min 时 etaOf 必须返回 null 杜绝假超时：" + JSON.stringify(etaRes[2]));

    // 验证主机页运行表与排队表
    const hostHtml = page(U, `#/host/${h0.id}`);
    clean(hostHtml, "#1187 普通用户主机页");
    has(hostHtml, "Bob · 运行中"); has(hostHtml, "38%");
    has(hostHtml, "Carol · 运行中"); has(hostHtml, ">0%</span>", "prog_pct=0 必须按 0% 渲染而非回退斜纹估");
    has(hostHtml, "Dave · 运行中");
    ok(!hostHtml.includes("超时"), "Dave 无 t1 不得因 est_min 假超时");
    has(hostHtml, "他人占用", "无 person 的他人任务回退他人占用");
    has(hostHtml, BADESC, "他人 person 必须 HTML 转义");
    ok(!hostHtml.includes('#/p/Bob') && !hostHtml.includes('data-job="'), "他人任务绝不得渲染项目链接或展开详情入口");
    has(hostHtml, "Bob · 排队"); has(hostHtml, "他人排队");
    const hmUntil = run(U, `tsHM(${untilTs})`);
    has(hostHtml, `让位：Bob 的 2 卡任务（预计 ${hmUntil} 放行）`, "排队表应展示阻挡者成员名、卡数与预计放行时刻");
    has(hostHtml, "让位：他人任务", "无 behind_person 时应优雅回退他人任务");
    const rtBob = run(U, `(() => { const h = D.hosts[0]; const ws = h.status.waiting.map(w => ({...w, h})); return rankTip(ws[2], ws); })()`);
    has(rtBob, `让位：Bob 的 2 卡任务（预计 ${hmUntil} 放行）`, "rankTip 应包含阻挡者摘要");

    // 验证时间线无 t1 不报 NaN 且显示成员名
    const tlHtml = el(U, "tlbox").innerHTML;
    clean(tlHtml, "#1187 时间线（含无 t1 与 person）");
    has(tlHtml, "Bob"); has(tlHtml, "Dave"); has(tlHtml, "暂无预计结束");

    // 验证算力池页他人缺 crank/puse 不回退本人 crank/puse
    const poolHtml = page(U, "#/pool");
    clean(poolHtml, "#1187 普通用户算力池实名缺项");
    const bobRow = (poolHtml.split('<div class="pm-row').find(x => x.includes(">Bob<")) || "").split("</div></div>")[0];
    const bobFair = poolHtml.split('<tr class="sch-pp"').slice(1).map(x => x.split("</tr>")[0]).find(x => x.includes(">Bob<"));
    ok(bobFair && !bobFair.includes("sch-rk") && !bobFair.includes("sch-cuse-sub") && !bobFair.includes("12.0"), "成员表缺少竞争账时不得回退本人");
    has(bobRow, ">Bob<");
    has(bobRow, 'pm-rk" data-tip="暂无本池竞争顺位">—</span>', "他人缺失 crank 时应显示 —，严禁回退本人顺位 #2：" + bobRow);
    ok(!bobRow.includes(">#2<") && !bobRow.includes("12.0"), "他人缺失 crank/puse 绝不得回退本人顺位或用量：" + bobRow);
    has(poolHtml, "其余 1 人未占用"); has(poolHtml, "Eve");
    ok(!poolHtml.includes("其余 1 位成员当前未占用"), "不得重复叠加 idle_other_count");

    // 验证共享盘页 by_person 只读按人总额
    const diskHtml = page(U, "#/disk");
    clean(diskHtml, "#1187 普通用户共享盘按人占用总额");
    has(diskHtml, 'data-disk-by-person="1"');
    has(diskHtml, "按人占用"); has(diskHtml, "Bob"); has(diskHtml, "200 GiB"); has(diskHtml, "Carol"); has(diskHtml, "20.0 GiB");
    const bpBlock = (diskHtml.split('data-disk-by-person="1"')[1] || "").split("</table>")[0];
    ok(!bpBlock.includes("data-drw=") && !bpBlock.includes('class="link"') && !bpBlock.includes("href="),
      "by_person 他人条目必须严格只读，绝不可点开目录抽屉或作为 owner 目录：" + bpBlock);
    has(diskHtml, "owner_dir", "本人目录明细仍按原样展示");
  });

  t("overview", "#1235 普通用户全站他人占用成员稳定配色与在跑明文进度 done/total", () => {
    const S = clone(OVUP);
    const h0 = S.hosts[0];
    const g0 = h0.status.info.gpus[0], g1 = h0.status.info.gpus[1] || {i: 1, uuid: "GPU-1235-1", name: "SimGPU-48G", used: 12000, total: 49152, util: 40};
    h0.status.info.gpus = [g0, g1];
    h0.status.running = [
      {other: true, person: "Bob", project: null, name: null, kind: "queue", gpus: [g0.uuid], gpu_n: 1,
        t0: NOW - 1800, t1: NOW + 1800, prog_steps: [150, 300], prog_pct: 50, hold: false,
        use: {vram: 10240, vram_by: {[g0.uuid]: 10240}, ram: 12, cores: 6}, acct: {ram: 16, cpu: 8, vram: 12288}},
      {other: true, person: "Carol", project: null, name: null, kind: "queue", gpus: [g1.uuid], gpu_n: 1,
        t0: NOW - 900, t1: NOW + 2700, prog_pct: 42, hold: false,
        use: {vram: 6144, vram_by: {[g1.uuid]: 6144}, ram: 8, cores: 4}, acct: {ram: 8, cpu: 4, vram: 6144}},
      {other: true, person: null, project: null, name: null, kind: "queue", gpus: [], gpu_n: 0,
        t0: NOW - 600, t1: NOW + 1200, hold: false, use: {ram: 2, cores: 1}},
    ];
    h0.status.gpu_procs = [
      {uuid: g0.uuid, mb: 10240, owner: "other_job", person: "Bob"},
      {uuid: g1.uuid, mb: 6144, owner: "other_job", person: "Carol"},
      {uuid: g0.uuid, mb: 2048, owner: "other"},
    ];
    h0.status.waiting = [
      {other: true, person: "Bob", project: null, name: null, gpu_n: 1, pos: {n: 1}, state: "vram", since: NOW - 300},
      {other: true, person: null, project: null, name: null, gpu_n: 1, pos: {n: 2}, state: "vram", since: NOW - 100},
    ];
    S.occ[h0.id] = [
      {other: true, person: "Bob", p: null, n: "他人占用", lane: null, st: "done", g: [0], t0: NOW - 5400, t1: NOW - 2400},
      {other: true, person: "Bob", p: null, n: "他人占用", lane: null, st: "run", g: [0], t0: NOW - 1800, t1: NOW + 1800},
      {other: true, person: "Carol", p: null, n: "他人占用", lane: null, st: "plan", g: [1], t0: NOW + 300, t1: NOW + 3600},
      {other: true, person: null, p: null, n: "他人占用", lane: null, st: "done", g: [1], t0: NOW - 3600, t1: NOW - 1800},
    ];
    const U = accCtx(S, {...OWNER_ME, name: "amy", admin: false, pools: ["pool"], pool_member: true});
    const bobCol = run(U, `personColor("Bob")`), carolCol = run(U, `personColor("Carol")`);
    ok(bobCol.startsWith("#") && carolCol.startsWith("#"), "personColor 应返回确定性色板色：" + bobCol + "," + carolCol);
    ok(run(U, `personColor("Bob") === poolMemColor("Bob")`), "personColor 与 poolMemColor 应为同一实现");

    // 1) 总览时间线、顶部图例与主机行小卡格
    const homeHtml = page(U, "#/");
    clean(homeHtml, "#1235 普通用户总览");
    const tlSvg = el(U, "tlbox").innerHTML;
    const tlLeg = el(U, "tllegend").innerHTML;
    has(tlSvg, `fill="${bobCol}"`, "时间线中 Bob 的历史与在跑条应按成员色实色绘制");
    has(tlSvg, `fill="${carolCol}"`, "时间线中 Carol 的排队条应按成员色绘制");
    has(tlSvg, 'fill="url(#hatch)"', "无 person 的真正匿名占用仍应保留灰斜纹");
    has(tlLeg, `background:${bobCol}`, "时间线图例应展示 Bob 成员色圆点");
    has(tlLeg, `background:${carolCol}`, "时间线图例应展示 Carol 成员色圆点");
    has(tlLeg, "tl-oth-leg", "存在无名匿名占用时图例仍展示灰斜纹他人占用");
    has(homeHtml, `st-other_proj" style="--sc:${bobCol}"`, "总览主机行小卡格应按 Bob 成员色着色");
    has(homeHtml, "[Bob]", "总览主机行逐卡提示应展示队友名而非写死他人占用");

    // 2) 运行中明文进度 150/300 + 成员色进度条 + 缺 prog_steps 回落 prog_pct% + 排队成员色点 + 窄屏卡片行 class="job job-anon"
    has(homeHtml, '<tr class="job job-anon">', "他人运行行应复用 tr.job 窄屏网格布局且标记 job-anon 不可展开");
    has(homeHtml, `style="background:${bobCol}"></span> <span>Bob</span>`, "projCell 应以成员色圆点渲染 Bob");
    has(homeHtml, ">150/300</span>", "运行中表他人带 prog_steps 时应直接展示明文 150/300");
    has(homeHtml, `background:${bobCol}`, "Bob 的在跑进度条应填充 Bob 成员色");
    has(homeHtml, ">42%</span>", "缺 prog_steps 时应回落 prog_pct% 展示");
    has(homeHtml, `style="background:${bobCol}"></span><span>Bob · 排队</span>`, "排队表应以成员色圆点渲染 Bob");

    // 3) 主机页显存 / 内存 / CPU 分段条与底部图例
    const hostHtml = page(U, `#/host/${h0.id}`);
    clean(hostHtml, "#1235 普通用户主机页资源条");
    const hostTips = tips(hostHtml);
    has(hostTips, "Bob · 10.0 GiB", "显存分段条悬停应写明 Bob · 用量");
    has(hostTips, "Carol · 6.0 GiB", "显存分段条悬停应写明 Carol · 用量");
    has(hostTips, "Bob · 12.0 GiB", "内存分段条悬停应写明 Bob · 用量");
    has(hostTips, "Bob · 6.0 核", "CPU 分段条悬停应写明 Bob · 核数");
    has(hostHtml, `<span><span class="dot" style="background:${bobCol}"></span>Bob</span>`, "资源卡图例应展示 Bob 成员色点");
    has(hostHtml, `<span><span class="dot" style="background:${carolCol}"></span>Carol</span>`, "资源卡图例应展示 Carol 成员色点");

    // 4) 主机抽屉 GPU 卡格与「在跑什么」明文进度
    const hDrw = drw(U, `#/host-drw/${h0.id}`);
    clean(hDrw, "#1235 主机详情抽屉");
    has(hDrw, `style="background:${bobCol}"></span> <span>Bob</span>`, "主机抽屉 GPU 卡格应展示队友名与成员色点");
    has(hDrw, "进度 150/300", "主机抽屉在跑什么应优先展示明文进度 150/300");
    has(hDrw, "进度 42%", "主机抽屉缺 prog_steps 时应回落进度 42%");

    // 5) 非 selfView KPI 明细中他人任务按队友名分项并着成员色
    const kpiExtra = run(U, `(() => { const k = homeKpiData(); return k.extraWorkRows; })()`);
    ok(Array.isArray(kpiExtra), "homeKpiData 应正常返回 extraWorkRows");
    const adminExtra = accCtx(S, {...OWNER_ME, name: "boss", admin: true});
    const extraRows = run(adminExtra, `homeKpiData().extraWorkRows`);
    ok(extraRows.some(r => r.lbl === "Bob" && r.bg === bobCol), "extraWorkRows 应按队友名分项并附成员色：" + JSON.stringify(extraRows));
    ok(extraRows.some(r => r.lbl === "他人占用" && r.bg === "var(--faint)"), "无 person 项仍归他人占用中性灰：" + JSON.stringify(extraRows));

    // 6) #1235 Codex R1 P2 回归：同卡具名进程 + 匿名进程不重复分摊（Bob 1G + 匿名 4G），且兼容全无 person 老快照分摊
    const S2 = clone(OVUP);
    const mh = S2.hosts[0];
    const mg0 = mh.status.info.gpus[0], mg1 = mh.status.info.gpus[1] || {i: 1, uuid: "GPU-1235-r1", name: "SimGPU-48G", used: 10240, total: 49152, util: 50};
    mg0.used = 5120; mg1.used = 10240;
    mh.status.info.gpus = [mg0, mg1];
    mh.status.running = [
      {other: true, person: "Bob", project: null, name: null, kind: "queue", gpus: [mg0.uuid], gpu_n: 1,
        t0: NOW - 1200, t1: NOW + 1200, hold: false, use: {vram: 1024, vram_by: {[mg0.uuid]: 1024}, ram: 4, cores: 2}},
      {other: true, person: null, project: null, name: null, kind: "queue", gpus: [mg0.uuid], gpu_n: 1,
        t0: NOW - 1200, t1: NOW + 1200, hold: false, use: {vram: 4096, vram_by: {[mg0.uuid]: 4096}, ram: 8, cores: 4}},
      {other: true, person: "Bob", project: null, name: null, kind: "queue", gpus: [mg1.uuid], gpu_n: 1,
        t0: NOW - 1200, t1: NOW + 1200, hold: false, use: {vram: 6144, vram_by: {[mg1.uuid]: 6144}, ram: 4, cores: 2}},
      {other: true, person: "Carol", project: null, name: null, kind: "queue", gpus: [mg1.uuid], gpu_n: 1,
        t0: NOW - 1200, t1: NOW + 1200, hold: false, use: {vram: 4096, vram_by: {[mg1.uuid]: 4096}, ram: 4, cores: 2}},
    ];
    mh.status.gpu_procs = [
      {uuid: mg0.uuid, mb: 1024, owner: "other_job", person: "Bob"},
      {uuid: mg0.uuid, mb: 4096, owner: "other_job"},
      {uuid: mg1.uuid, mb: 10240, owner: "other_job"},
    ];
    const U2 = accCtx(S2, {...OWNER_ME, name: "amy", admin: false, pools: ["pool"], pool_member: true});
    const h2Html = page(U2, `#/host/${mh.id}`);
    clean(h2Html, "#1235 Codex R1 P2 混合具名与匿名显存主机页");
    const h2Tips = tips(h2Html);
    has(h2Tips, "Bob · 1.0 GiB", "同卡已归属的 Bob 1 GiB 绝不得叠加匿名进程显存：" + h2Tips);
    has(h2Tips, "他人占用 · 4.0 GiB", "同卡匿名进程 4 GiB 应完整保留在他人占用段：" + h2Tips);
    ok(!h2Tips.includes("Bob · 1.8 GiB") && !h2Tips.includes("他人占用 · 3.2 GiB"), "绝不得将匿名显存错摊给已归属成员：" + h2Tips);
    has(h2Tips, "Bob · 6.0 GiB", "老快照全无 person 进程时仍应按任务显存权重分摊给 Bob：" + h2Tips);
    has(h2Tips, "Carol · 4.0 GiB", "老快照全无 person 进程时仍应按任务显存权重分摊给 Carol：" + h2Tips);
    // 孤儿匿名进程（无对应匿名 running 任务）仍保留他人占用段并露出灰色图例
    const orphanRes = run(U2, `(() => {
      const h = D.hosts[0];
      const g = h.status.info.gpus[0];
      const hOrph = {...h, status: {...h.status, running: [h.status.running[0]], gpu_procs: [
        {uuid: g.uuid, mb: 1024, owner: "other_job", person: "Bob"},
        {uuid: g.uuid, mb: 4096, owner: "other_job"},
      ]}};
      const bar = gpuSegs(hOrph, g);
      return {tips: bar.segs.map(s => s.tip), hasAnonOther: bar.hasAnonOther};
    })()`);
    ok(orphanRes.tips.includes("Bob · 1.0 GiB") && orphanRes.tips.includes("他人占用 · 4.0 GiB") && orphanRes.hasAnonOther,
      "孤儿匿名进程应完整保留为他人占用并触发图例：" + JSON.stringify(orphanRes));

    // 7) #1251 5 名短名队友消费后端 D.person_colors 零碰撞（时间线、图例、在跑进度条全覆盖）
    const S5 = clone(OVUP);
    const h5 = S5.hosts[0];
    const g5 = h5.status.info.gpus[0];
    const five = ["AA1", "BB2", "CC3", "DD4", "EE5"];
    S5.person_colors = {AA1: "#2E7DD1", BB2: "#E06D2B", CC3: "#7C5CE0", DD4: "#169C72", EE5: "#D44A86"};
    h5.status.running = five.map((p, i) => ({
      other: true, person: p, project: null, name: null, kind: "queue", gpus: [g5.uuid], gpu_n: 1,
      t0: NOW - 1800, t1: NOW + 1800, prog_pct: 30 + i * 10, hold: false,
      use: {vram: 4096, vram_by: {[g5.uuid]: 4096}, ram: 4, cores: 2},
    }));
    S5.occ[h5.id] = five.map((p, i) => ({
      other: true, person: p, p: null, n: "他人占用", lane: null, st: "run", g: [0], t0: NOW - 1800 + i * 60, t1: NOW + 1800,
    }));
    const U5 = accCtx(S5, {...OWNER_ME, name: "amy", admin: false, pools: ["pool"], pool_member: true});
    const h5Html = page(U5, "#/");
    const leg5 = el(U5, "tllegend").innerHTML;
    const svg5 = el(U5, "tlbox").innerHTML;
    for (const [nm, col] of Object.entries(S5.person_colors)) {
      has(leg5, `background:${col}`, `5 人图例应直接使用后端下发色 ${nm}:${col}`);
      has(svg5, `fill="${col}"`, `5 人时间线应直接使用后端下发色 ${nm}:${col}`);
      has(h5Html, `background:${col}`, `5 人在跑进度条与圆点应直接使用后端下发色 ${nm}:${col}`);
    }
  });

  t("overview", "#1238 普通用户「可用算力」四态副文案、悬停提示与明细抽屉三项指标（后端权威投影）", () => {
    const UME = {...USER_ME, own: ["proj-a"], hosts: ["ph-1"], pools: ["pool:gpu-pool"]};
    const mkSnap = ({schedFree, maxFree, queued = 5, gpus, running, lanes = [],
      nextFreeTs = null, maxCardFreeMb = null, shareableCards = 0, shareableMaxFreeMb = null,
      drainTs = null, drainPrep = false, omitAvail = false}) => {
      const S = clone(OV);
      S.projects = [S.projects[0]];
      S.fleet = null; S.disk = {df: {total: 1000, free: 500}, alerts: []};
      S.hosts = [{
        id: "ph-1", label: "池机 1", pool_id: "gpu-pool", pool_label: "A100 池", worker_up: true,
        status: {info: {gpus, mem: {used: 16, limit: 128}}, running, waiting: [], plan: {t: NOW, lanes}},
      }];
      S.pool = {
        pools: [{
          id: "gpu-pool", host_id: "pool:gpu-pool", label: "A100 池", exclusive: true,
          gpus: gpus.length, free_gpus: schedFree, sched_free_gpus: schedFree, max_free_gpus: maxFree,
          online: 1, total: 1, running: running.length, queued,
          next_free_ts: nextFreeTs,
          max_card_free_mb: maxCardFreeMb,
          ...(omitAvail ? {} : {
            shareable_cards: shareableCards,
            shareable_max_free_mb: shareableMaxFreeMb,
            drain_ts: drainTs,
            drain_prep: drainPrep,
          }),
          queue: {lists: 1, backlog: queued, items_total: queued, items: []},
          my_stat: {gpus: 0, running: 0, queued: 0, weight: 1, deserved_all: 1, deserved_active: 1},
          hosts: [{id: "ph-1", online: true, drain: false, returned: false, gpus: gpus.length, free_gpus: schedFree}],
        }],
      };
      return S;
    };
    const g2 = [
      {i: 0, uuid: "g0", used: 10240, total: 40960, util: 55},
      {i: 1, uuid: "g1", used: 12288, total: 40960, util: 45},
    ];
    // 1) 有整卡空闲：保持单机连空，tooltip 顺带补可拼卡余量，抽屉展示此刻有空与清队参考
    const sFree = mkSnap({
      schedFree: 1, maxFree: 1,
      gpus: [{i: 0, uuid: "g0", used: 12288, total: 40960, util: 50}, {i: 1, uuid: "g1", used: 0, total: 40960, util: 0}],
      maxCardFreeMb: 40960, shareableCards: 1, shareableMaxFreeMb: 28672, drainTs: NOW + 6 * H,
      running: [{other: true, person: "Bob", gpus: ["g0"], t0: NOW - 600, t1: NOW + 1800}],
    });
    const cFree = accCtx(sFree, UME, "#/");
    const hFree = page(cFree, "#/");
    clean(hFree, "#1238 有整卡空闲");
    has(hFree, "可立跑 1<small> 卡</small>");
    has(hFree, "单机连空 1 卡 · 全池排队 5");
    has(tips(hFree), "可拼卡余量：1 卡可拼，最高剩 28.0 GiB");
    const dFree = drw(cFree, "#/kpi/compute");
    clean(dFree, "#1238 有空卡抽屉");
    has(dFree, 'class="kpi-sum k3"');
    has(dFree, "此刻有空"); has(dFree, "全池推演清队参考"); has(dFree, "不代表需等清空才能开跑");

    // 2) 满卡有推演 + 可拼卡（含他人共享积压 6 小时清队参考，即使 host plan.lanes 仅剩 30 分钟）
    const sBoth = mkSnap({
      schedFree: 0, maxFree: 0, gpus: g2,
      nextFreeTs: NOW + 1800, maxCardFreeMb: 30720, shareableCards: 2, shareableMaxFreeMb: 30720,
      drainTs: NOW + 6 * H,
      running: [{other: true, person: "Bob", gpus: ["g0"], t0: NOW - 600, t1: NOW + 1800}],
      lanes: [{other: true, end: NOW + 1800, jobs: [{other: true, run: true, t1: NOW + 1800}]}],
    });
    const cBoth = accCtx(sBoth, UME, "#/");
    const hBoth = page(cBoth, "#/");
    clean(hBoth, "#1238 满卡有推演+可拼卡");
    has(hBoth, "最快约 30 分钟后空卡 · 2 卡可拼（最高剩 30G）");
    ok(!hBoth.includes("单机连空 0 卡"), "满卡卡片不得残留无信息的单机连空 0 卡");
    const tBoth = tips(hBoth);
    has(tBoth, `最快预计空卡：${run(cBoth, `ts(${NOW + 1800})`)}（约 30 分钟后）`);
    has(tBoth, "可拼卡余量：2 卡可拼，最高剩 30.0 GiB");
    const dBoth = drw(cBoth, "#/kpi/compute");
    clean(dBoth, "#1238 满卡有推演+可拼卡抽屉");
    has(dBoth, run(cBoth, `tsNear(${NOW + 1800})`), "抽屉应展示最快预计空卡时刻");
    has(dBoth, "约 30 分钟后腾卡");
    has(dBoth, "2<small> 卡</small>"); has(dBoth, "最高剩 30.0 GiB");
    has(dBoth, run(cBoth, `tsNear(${NOW + 6 * H})`), "抽屉应展示后端含他人共享积压的全池推演清队时刻");
    has(dBoth, "仅反映已推演队列最晚结束，不代表需等清空才能开跑");

    // 3) 满卡仅推演（无在跑可拼卡）
    const sNextOnly = mkSnap({
      schedFree: 0, maxFree: 0, nextFreeTs: NOW + 1800, maxCardFreeMb: 2960, shareableCards: 0, shareableMaxFreeMb: null,
      gpus: [{i: 0, uuid: "g0", used: 38000, total: 40960, util: 90}],
      running: [{other: true, person: "Bob", gpus: ["g0"], t0: NOW - 600, t1: NOW + 1800}],
    });
    const cNextOnly = accCtx(sNextOnly, UME, "#/");
    has(page(cNextOnly, "#/"), "最快约 30 分钟后空卡 · 全池排队 5");
    has(drw(cNextOnly, "#/kpi/compute"), "暂无可拼");

    // 4) 满卡仅可拼卡（后端显式 next_free_ts: null，含同卡同名任务绝不借用车道）与均无回退
    const sShareOnly = mkSnap({
      schedFree: 0, maxFree: 0, nextFreeTs: null, maxCardFreeMb: 20480, shareableCards: 1, shareableMaxFreeMb: 20480,
      gpus: [{i: 0, uuid: "g0", used: 20480, total: 40960, util: 40}],
      running: [
        {project: "proj-a", root: "/r1", queue: "q1.txt", name: "train", gpus: ["g0"], t0: NOW - 600},
        {project: "proj-a", root: "/r2", queue: "q2.txt", name: "train", gpus: ["g0"], t0: NOW - 300},
      ],
      lanes: [{project: "proj-a", root: "/r1", queue: "q1.txt", end: NOW + 1800, jobs: [{name: "train", run: true, t1: NOW + 1800}]}],
    });
    const cShareOnly = accCtx(sShareOnly, UME, "#/");
    const hShareOnly = page(cShareOnly, "#/");
    clean(hShareOnly, "#1238 满卡仅可拼卡且保留 next_free_ts null");
    ok(run(cShareOnly, "homeKpiData().poolAvail.nextFreeTs") === null, "后端显式 next_free_ts: null 必须严格保留未知");
    ok(!hShareOnly.includes("最快约 30 分钟后空卡"), "绝不得借用同名车道谎报最快约 30 分钟后空卡");
    has(hShareOnly, "1 卡可拼（最高剩 20G） · 全池排队 5");
    has(drw(cShareOnly, "#/kpi/compute"), "暂无推演");

    const sNone = mkSnap({
      schedFree: 0, maxFree: 0, nextFreeTs: null, maxCardFreeMb: null, shareableCards: 0, shareableMaxFreeMb: null,
      gpus: [{i: 0, uuid: "g0", used: 10240, total: 40960, util: 50}],
      running: [{other: true, person: "Bob", gpus: ["g0"], t0: NOW - 600}],
    });
    const hNone = page(accCtx(sNone, UME, "#/"), "#/");
    clean(hNone, "#1238 满卡无推演无可拼");
    has(hNone, `<div class="s">全池排队 5</div>`);

    // 5) 旧快照缺失 shareable_*/drain_* 字段时安全降级为 0/null，绝不前端按物理显存自造第二套口径
    const sLegacy = mkSnap({
      schedFree: 0, maxFree: 0, nextFreeTs: NOW + 1800, omitAvail: true,
      gpus: [{i: 0, uuid: "g0", used: 10240, total: 40960, util: 40}],
      running: [{other: true, person: "Bob", gpus: ["g0"], t0: NOW - 600, t1: NOW + 1800}],
    });
    const paLeg = run(accCtx(sLegacy, UME, "#/"), "homeKpiData().poolAvail");
    ok(paLeg.shareableCards === 0 && paLeg.maxFreeVramMb === null && paLeg.poolDrainTs === null,
      "旧快照缺后端投影字段时应安全降级为 0/null，不得前端自算：" + JSON.stringify(paLeg));
  });

  t("overview", "#1238 poolComputeAvailability 多池聚合：最小 next_free_ts、求和可拼卡、最大余量与最大清队参考", () => {
    const UME = {...USER_ME, own: ["proj-a"], hosts: [], pools: ["pool:p1", "pool:p2"]};
    const S = clone(OV);
    S.projects = [S.projects[0]];
    S.fleet = null; S.disk = {df: {total: 1000, free: 500}, alerts: []}; S.hosts = [];
    S.pool = {
      pools: [{
        id: "p1", host_id: "pool:p1", label: "P1", exclusive: true,
        gpus: 4, free_gpus: 0, sched_free_gpus: 0, max_free_gpus: 0, online: 1, total: 1, running: 4, queued: 3,
        next_free_ts: NOW + 1500, max_card_free_mb: 23000, shareable_cards: 2, shareable_max_free_mb: 23000,
        drain_ts: NOW + 4 * H, drain_prep: false,
        queue: {lists: 1, backlog: 3, items_total: 3, items: []},
        my_stat: {gpus: 0, running: 0, queued: 0, weight: 1, deserved_all: 2, deserved_active: 2},
        hosts: [],
      }, {
        id: "p2", host_id: "pool:p2", label: "P2", exclusive: false,
        gpus: 2, free_gpus: 0, sched_free_gpus: 0, max_free_gpus: 0, online: 1, total: 1, running: 2, queued: 1,
        next_free_ts: NOW + 900, max_card_free_mb: 12288, shareable_cards: 1, shareable_max_free_mb: 12288,
        drain_ts: NOW + 8 * H, drain_prep: true,
        queue: {lists: 1, backlog: 1, items_total: 1, items: []},
        my_stat: {gpus: 0, running: 0, queued: 0, weight: 1, deserved_all: 1, deserved_active: 1},
        hosts: [],
      }],
    };
    const C = accCtx(S, UME, "#/");
    const pa = run(C, "homeKpiData().poolAvail");
    ok(pa.nextFreeTs === NOW + 900, "多池最快空卡应取最小值：" + (pa.nextFreeTs - NOW));
    ok(pa.shareableCards === 3 && pa.maxFreeVramMb === 23000, "多池可拼卡应求和且最高余量取最大：" + JSON.stringify(pa));
    ok(pa.poolDrainTs === NOW + 8 * H && pa.poolDrainPrep === true, "多池清队参考应取最大并合并 prep：" + JSON.stringify(pa));
    has(page(C, "#/"), "最快约 15 分钟后空卡 · 3 卡可拼（最高剩 22G）");
    const dMulti = drw(C, "#/kpi/compute");
    clean(dMulti, "#1238 多池同时存在 drain_ts 与 drain_prep 的抽屉");
    has(dMulti, `剩 ${run(C, `dur(${8 * H})`)} · 另有待推演`, "poolDrainTs 与 poolDrainPrep 同时存在时须在副文案明示另有待推演");
  });

  t("overview", "跨周拖动按需加载未来推演", () => {
    const S = clone(OV);
    S.occ_plan_until = NOW + 12 * H;
    S.occ_plan_more = true;
    S.occ_plan_end = NOW + 721 * H;
    const C = accCtx(S, ADMIN_ME, "#/");
    for (const [hours, step] of [[169, 336], [337, 720]]) {
      const need = run(C, `occNeedPlanH({t0: D.generated + ${hours - 1} * 3600, t1: D.generated + ${hours} * 3600})`);
      ok(need === step, `拖至 ${hours} 小时应按 ${step} 小时拉取，实际为 ${need}`);
    }
  });

  t("overview", "#1253 总览时间线未来视窗流式加载与等待表按需分页加载更多", async () => {
    const S = clone(OV);
    S.occ_days = 2;
    S.occ_plan_until = NOW + 12 * H;
    S.occ_plan_more = true;
    S.occ_plan_end = NOW + 29 * H;
    S.occ = {
      "srv-a": [
        {p: "proj-a", n: "near_job", t0: NOW + 1800, t1: NOW + 3600, g: [0], st: "plan", pool_plan: true},
        {p: "proj-a", n: "vip_late_4gpu", t0: NOW + 15 * H, t1: NOW + 18 * H, g: [0, 1, 2, 3], st: "plan", pool_plan: true, pinned: true},
      ],
      "pool:shared": [],
    };
    const mkRow = i => ({
      kind: "queue", project: i % 2 ? "proj-b" : "proj-a", name: `q_job_${i}`,
      root: "/data/p", queue: "jobs/s.txt", host: null, est_host: "srv-a", shared: "shared",
      backlog: true, gpu_n: 1, state: "backlog", why: "排队中", start: NOW + 600 + i * 300, pool_rank: i + 1,
    });
    const all262 = Array.from({length: 262}, (_, i) => mkRow(i));
    S.pool = {
      pools: [{
        id: "shared", host_id: "pool:shared", label: "共有池", exclusive: false,
        gpus: 8, free_gpus: 0, sched_free_gpus: 0, max_free_gpus: 0, online: 2, total: 2, running: 8, queued: 262,
        hosts: [{id: "srv-a", label: "srv-a", online: true, gpus: 4, free_gpus: 0}],
        queue: {lists: 2, claims: {"srv-a": 1}, backlog: 262, items: all262.slice(0, 120), items_total: 262, items_truncated: true},
      }],
    };
    const C = accCtx(S, ADMIN_ME, "#/");
    const reqs = [];
    run(C, `etagFetch = async (url, key) => {
      globalThis.__REQS = globalThis.__REQS || [];
      globalThis.__REQS.push(url);
      if (url.startsWith("api/overview/occ.json")) {
        const isAll = !url.includes("plan_until_h=");
        return {
          notModified: false,
          body: {
            occ: {
              "srv-a": [
                {p: "proj-a", n: "vip_late_4gpu", t0: D.generated + 15 * 3600, t1: D.generated + 18 * 3600, g: [0, 1, 2, 3], st: "plan", pool_plan: true},
                {p: "proj-b", n: "far_short_job", t0: D.generated + 22 * 3600, t1: D.generated + 23 * 3600, g: [1], st: "plan", pool_plan: true},
              ],
              "pool:shared": isAll ? [{p: "proj-b", n: "pool_far_2gpu", t0: D.generated + 26 * 3600, t1: D.generated + 29 * 3600, g: [], st: "plan", pool_plan: true, gpu_n: 2}] : [],
            },
            generated: D.generated,
            plan_only: true,
            plan_from: D.generated + 12 * 3600,
            plan_until: isAll ? null : D.generated + 36 * 3600,
            plan_more: false,
            plan_end: D.generated + 29 * 3600,
          },
        };
      }
      if (url.startsWith("api/pool/shared/queue.json")) {
        const mOff = /offset=(\\d+)/.exec(url), mLim = /limit=(\\d+)/.exec(url);
        const off = mOff ? Number(mOff[1]) : 0, lim = mLim ? Number(mLim[1]) : 120;
        const page = [];
        for (let i = off; i < Math.min(262, off + lim); i++) {
          page.push({kind: "queue", project: i % 2 ? "proj-b" : "proj-a", name: "q_job_" + i,
            root: "/data/p", queue: "jobs/s.txt", host: null, est_host: "srv-a", shared: "shared",
            backlog: true, gpu_n: 1, state: "backlog", why: "排队中", start: D.generated + 600 + i * 300, pool_rank: i + 1});
        }
        return {notModified: false, body: {pool_id: "shared", items: page, total: 262, offset: off, limit: lim, has_more: off + page.length < 262, generated: D.generated}};
      }
      return {notModified: false, body: {}};
    };`);
    // 1) 时间线：切到 24 小时 / 全部流式拉取，保底 vip_late_4gpu 不重复，远期任务合并进 occSource 且引用稳定
    await run(C, `loadOverviewOccPlan(36)`);
    const occAfter = run(C, `({
      sameRef: occSource() === occSource(),
      names: occOf("srv-a").map(x => x.n),
      vipCount: occOf("srv-a").filter(x => x.n === "vip_late_4gpu").length,
      farPool: occOf("pool:shared").map(x => x.n),
    })`);
    ok(occAfter.sameRef, "occSource() 连续读取应命中合并引用缓存（保障 OCC_ROWS WeakMap 拖动零重排）");
    ok(occAfter.vipCount === 1, "流式拉取覆盖区间后，首屏 pinned 保底任务不得重复出现：" + occAfter.vipCount);
    ok(occAfter.names.includes("far_short_job"), "流式拉取后应合并远期推演任务");
    // 2) 等待表：连续分页加载更多翻到底（120 -> 240 -> 262），零重复且自动展开折叠、刷新不塌缩
    const h0 = page(C, "#/");
    has(h0, "加载更多（已显示 120 / 共 262 条，再加载 120 条）");
    await run(C, `loadPoolQueueMore("shared", {foldKey: "w:p:shared"})`);
    const st1 = run(C, `({v: poolQueueView(D.pool.pools[0]), open: !!ST.get("cardOpen", {})["tk:w:p:shared"]})`);
    ok(st1.v.items.length === 240 && st1.v.hasMore === true && st1.open === true, "首次加载更多应追加至 240 条并自动展开分组折叠");
    await run(C, `loadPoolQueueMore("shared", {foldKey: "w:p:shared"})`);
    const st2 = run(C, `(() => {
      const v = poolQueueView(D.pool.pools[0]);
      const uniq = new Set(v.items.map(x => x.name)).size;
      return {n: v.items.length, uniq, hasMore: v.hasMore, lastRank: v.items[v.items.length - 1]?.pool_rank};
    })()`);
    ok(st2.n === 262 && st2.uniq === 262 && !st2.hasMore && st2.lastRank === 262, "连续翻页到底应完整 262 条且零重复、rank 连续：" + JSON.stringify(st2));
    ok(!page(C, "#/").includes("data-pqmore"), "全部加载完毕后底部不应再显示加载更多按钮");
    // 快照刷新时保留已载入数量不塌缩回首屏 120 条，并标记 needSync
    const stRefresh = run(C, `(() => { D.generated += 60; return poolQueueView(D.pool.pools[0]); })()`);
    ok(stRefresh.items.length === 262 && stRefresh.needSync === true, "快照刷新瞬间应保留已载入条数不塌缩并触发后台同步");
    reqs.push(...run(C, `globalThis.__REQS || []`));
    ok(reqs.some(u => u.includes("api/overview/occ.json?plan_only=1")), "应通过扩展后的 api/overview/occ.json 流式拉取未来推演");
    ok(reqs.some(u => u.includes("api/pool/shared/queue.json?offset=120&limit=120")), "应通过 api/pool/<id>/queue.json 分页拉取等待表");
  });

  t("overview", "#1253 R1 回归：跨代次近景 occSource 零递归 & 分页跨代次不拼接不漏项", async () => {
    const S = clone(OV);
    S.occ_days = 2;
    S.occ_plan_until = NOW + 12 * H;
    S.occ_plan_more = true;
    S.occ_plan_end = NOW + 29 * H;
    S.occ = {
      "srv-a": [{p: "proj-a", n: "near_0", t0: NOW + 1800, t1: NOW + 16 * H, g: [0], st: "plan", pool_plan: true}],
      "pool:shared": [],
    };
    const mkRow = (i, r) => ({
      kind: "queue", project: "proj-a", name: `q_job_${i}`, root: "/data/p", queue: "jobs/s.txt",
      host: null, est_host: "srv-a", shared: "shared", backlog: true, gpu_n: 1,
      state: "backlog", why: "排队中", start: NOW + 600 + i * 300, pool_rank: r,
    });
    const initItems = Array.from({length: 120}, (_, i) => mkRow(i, i + 1));
    S.pool = {
      pools: [{
        id: "shared", host_id: "pool:shared", label: "共有池", exclusive: false,
        gpus: 8, free_gpus: 0, sched_free_gpus: 0, max_free_gpus: 0, online: 2, total: 2, running: 8, queued: 262,
        hosts: [{id: "srv-a", label: "srv-a", online: true, gpus: 4, free_gpus: 0}],
        queue: {lists: 1, claims: {"srv-a": 1}, backlog: 262, items: initItems, items_total: 262, items_truncated: true},
      }],
    };
    const C = accCtx(S, ADMIN_ME, "#/");
    run(C, `
      globalThis.__OCC_GEN = D.generated;
      globalThis.__Q_GEN = D.generated + 10;
      globalThis.__Q_CALLS = [];
      globalThis.__OCC_CALLS = [];
      etagFetch = async (url) => {
        if (url.startsWith("api/overview/occ.json")) {
          globalThis.__OCC_CALLS.push(url);
          const g = globalThis.__OCC_GEN;
          return {
            notModified: false,
            body: {
              occ: {"srv-a": [{p: "proj-a", n: "far_g_" + g, t0: g + 14 * 3600, t1: g + 16 * 3600, g: [0], st: "plan", pool_plan: true}]},
              generated: g, plan_only: true, plan_from: g + 12 * 3600, plan_until: g + 36 * 3600,
              plan_more: false, plan_end: g + 29 * 3600,
            },
          };
        }
        if (url.startsWith("api/pool/shared/queue.json")) {
          globalThis.__Q_CALLS.push(url);
          const mOff = /offset=(\\d+)/.exec(url), mLim = /limit=(\\d+)/.exec(url);
          const off = mOff ? Number(mOff[1]) : 0, lim = mLim ? Number(mLim[1]) : 120;
          // 服务端新代次：任务 0 已开跑离队，新队列为 q_job_1 .. q_job_261（共 261 条）
          const total = 261, page = [];
          for (let k = off; k < Math.min(total, off + lim); k++) {
            const jobId = k + 1;
            page.push({
              kind: "queue", project: "proj-a", name: "q_job_" + jobId, root: "/data/p", queue: "jobs/s.txt",
              host: null, est_host: "srv-a", shared: "shared", backlog: true, gpu_n: 1,
              state: "backlog", why: "排队中", start: globalThis.__Q_GEN + 600 + jobId * 300, pool_rank: k + 1,
            });
          }
          return {notModified: false, body: {pool_id: "shared", items: page, total, offset: off, limit: lim, has_more: off + page.length < total, generated: globalThis.__Q_GEN}};
        }
        return {notModified: false, body: {}};
      };
    `);
    // 1) P1 复现：已加载未来分段后轮询推进 D.generated，未拖动近景模式调用 occSource()/tlRange()/drawTimeline() 必须零递归且触发新代次刷新
    await run(C, `loadOverviewOccPlan(36)`);
    const p1Res = run(C, `(() => {
      TL.v = null;
      TL.cfg.set("tl", "near");
      D.generated += 60;
      D.occ_plan_until = D.generated + 12 * 3600;
      globalThis.__OCC_GEN = D.generated;
      TL.fw = 24 * 3600;
      const src = occSource();
      const rng = tlRange();
      drawTimeline();
      return {ok: !!src && rng.t1 > rng.t0, hasInflight: TIMELINE_STORE.inFlight.planH > 0 || TIMELINE_STORE.forecast.gen === D.generated};
    })()`);
    ok(p1Res.ok, "跨代次未拖动近景模式调用 occSource/tlRange/drawTimeline 绝不得发生 RangeError 栈溢出");
    await run(C, `TIMELINE_STORE.inFlight.planProm || Promise.resolve()`);
    const p1Fresh = run(C, `occOf("srv-a").some(x => x.n === "far_g_" + D.generated)`);
    ok(p1Fresh, "跨代次刷新后应异步拉回并替换最新代次的未来推演分段");

    // 2) P2 复现：首屏 D.generated 为旧代次 (0..119)，点击加载更多时服务端已推进 (1..261)，必须从 offset=0 重拉新代次且零漏项、零过期任务 0
    await run(C, `loadPoolQueueMore("shared", {foldKey: "w:p:shared"})`);
    const p2Mid = run(C, `(() => {
      const v = poolQueueView(D.pool.pools[0]);
      const names = v.items.map(x => x.name);
      return {
        n: names.length, total: v.total, hasMore: v.hasMore,
        hasZero: names.includes("q_job_0"), has120: names.includes("q_job_120"),
        first: names[0], last: names[names.length - 1], calls: [...globalThis.__Q_CALLS],
      };
    })()`);
    ok(p2Mid.n === 240 && p2Mid.total === 261 && p2Mid.hasMore === true, "代次漂移重建后应准确展示新代次前 240/261 条：" + JSON.stringify(p2Mid));
    ok(!p2Mid.hasZero && p2Mid.has120 && p2Mid.first === "q_job_1" && p2Mid.last === "q_job_240", "绝不得保留过期任务 0 或漏掉任务 120：" + JSON.stringify(p2Mid));
    ok(p2Mid.calls.some(u => u.includes("offset=0&limit=240")), "检测到跨代次偏移后应从 offset=0 拉齐最新快照：" + JSON.stringify(p2Mid.calls));

    // 继续加载最后一页（同新代次，直接追加 241..261）
    await run(C, `loadPoolQueueMore("shared", {foldKey: "w:p:shared"})`);
    const p2End = run(C, `(() => {
      const v = poolQueueView(D.pool.pools[0]);
      const names = v.items.map(x => x.name);
      return {n: names.length, uniq: new Set(names).size, hasMore: v.hasMore, first: names[0], last: names[names.length - 1], hasZero: names.includes("q_job_0"), has120: names.includes("q_job_120")};
    })()`);
    ok(p2End.n === 261 && p2End.uniq === 261 && !p2End.hasMore && !p2End.hasZero && p2End.has120 && p2End.first === "q_job_1" && p2End.last === "q_job_261",
      "连续翻到底应严格呈现新代次 1..261 完整无漏列表：" + JSON.stringify(p2End));
  });

  t("overview", "#1618 总览时间线禁跨 generated 代次拼接：防双份任务、防窗口缺口、切换保留旧视窗与失败展示旧计划年龄", async () => {
    const mkSnap = (gen, jobHost) => {
      const S = clone(OV);
      S.generated = gen;
      S.occ_days = 2;
      S.occ_plan_until = gen + 12 * H;
      S.occ_plan_more = true;
      S.occ_plan_end = gen + 48 * H;
      const g0 = [{i: 0, uuid: "GPU-a0", total: 24576, used: 0}];
      const g1 = [{i: 0, uuid: "GPU-b0", total: 24576, used: 0}];
      S.hosts = [
        {...clone(OV.hosts[0]), id: "host-a", label: "host-a", status: {info: {gpus: g0}, running: [], waiting: []}},
        {...clone(OV.hosts[0]), id: "host-b", label: "host-b", status: {info: {gpus: g1}, running: [], waiting: []}},
      ];
      S.pool = {pools: []};
      S.occ = {
        "host-a": jobHost === "host-a" ? [{p: "proj-a", n: "job_x", t0: gen + 10 * H, t1: gen + 11 * H, g: [0], st: "plan"}] : [],
        "host-b": jobHost === "host-b" ? [{p: "proj-a", n: "job_x", t0: gen + 13 * H, t1: gen + 14 * H, g: [0], st: "plan"}] : [],
      };
      return S;
    };
    const countJobX = C => run(C, `({
      a: occOf("host-a").filter(x => x.n === "job_x").length,
      b: occOf("host-b").filter(x => x.n === "job_x").length,
      cov: occCoveredPlanH(),
      hint: occStatusHint(),
      gen: occDisplayedGen(),
    })`);

    const resetOccMock = C => run(C, `tlStoreResetPlan({bumpReq: true}); TIMELINE_STORE.inFlight.fullReq++; TIMELINE_STORE.inFlight.fullDays = 0; TIMELINE_STORE.inFlight.fullProm = null;`);

    // 1) 首屏 generated=1000（job_x 在 host-a）+ 首段 plan_only 返回 generated=1015（job_x 在 host-b）：
    //    在整窗重拉返回前保留 1000 旧视窗且绝不双份，重拉成功后原子切至 1015（job_x 仅在 host-b）
    const C1 = accCtx(mkSnap(1000, "host-a"), ADMIN_ME, "#/");
    resetOccMock(C1);
    run(C1, `
      globalThis.__CALLS = [];
      globalThis.__RESOLVE_FULL = null;
      etagFetch = url => {
        globalThis.__CALLS.push(url);
        if (url.includes("plan_only=1")) {
          return Promise.resolve({
            notModified: false,
            body: {
              occ: {"host-b": [{p: "proj-a", n: "job_x", t0: 1015 + 13 * 3600, t1: 1015 + 14 * 3600, g: [0], st: "plan"}]},
              generated: 1015, plan_only: true, plan_from: 1015 + 12 * 3600, plan_until: 1015 + 36 * 3600,
              plan_more: false, plan_end: 1015 + 48 * 3600,
            },
          });
        }
        return new Promise(res => { globalThis.__RESOLVE_FULL = res; });
      };
      TL.cfg.set("tl", "day"); TL.v = null; render(true);
      globalThis.__P1 = TIMELINE_STORE.inFlight.planProm || loadOverviewOccPlan(36);
    `);
    await new Promise(r => setTimeout(r, 0));
    await new Promise(r => setTimeout(r, 0));
    const mid1 = countJobX(C1);
    ok(mid1.a === 1 && mid1.b === 0, "重拉未完成前须保留旧视窗 1000 且绝不出现两份 job_x：" + JSON.stringify(mid1));
    ok(mid1.cov === 12, "重拉未完成前覆盖范围不得提前推进：" + JSON.stringify(mid1));
    ok(mid1.hint === "", "代次切换同步中 #tlctl 不应渲染闪现提示：" + JSON.stringify(mid1.hint));
    run(C1, `drawTimeline();`);
    ok(!el(C1, "tlctl").innerHTML.includes("同步新快照") && !el(C1, "tlctl").innerHTML.includes("加载"),
      "同步新快照期间控制栏 #tlctl 不应闪现同步/加载文字：" + el(C1, "tlctl").innerHTML);
    ok(run(C1, `globalThis.__CALLS.some(u => u.includes("api/overview/occ.json?days=2"))`),
      "首次分段检测到代次变化后须整视窗重拉同代次全量快照：" + JSON.stringify(run(C1, "globalThis.__CALLS")));
    run(C1, `globalThis.__RESOLVE_FULL({
      notModified: false,
      body: {
        occ: {"host-a": [], "host-b": [{p: "proj-a", n: "job_x", t0: 1015 + 13 * 3600, t1: 1015 + 14 * 3600, g: [0], st: "plan"}]},
        days: 2, generated: 1015, plan_more: false, plan_end: 1015 + 48 * 3600,
      },
    })`);
    await run(C1, `globalThis.__P1`);
    const end1 = countJobX(C1);
    ok(end1.a === 0 && end1.b === 1 && end1.cov === Infinity && end1.gen === 1015,
      "重拉完成后须原子切换到 1015（job_x 仅在 host-b，覆盖全量无缺口）：" + JSON.stringify(end1));

    // 2) 切换重拉失败：保留完整旧视窗 1000、覆盖范围不推进、中英双语均展示旧计划年龄/时间
    const C2 = accCtx(mkSnap(1000, "host-a"), ADMIN_ME, "#/");
    resetOccMock(C2);
    run(C2, `
      etagFetch = async url => {
        if (url.includes("plan_only=1")) {
          return {
            notModified: false,
            body: {
              occ: {"host-b": [{p: "proj-a", n: "job_x", t0: 1015 + 13 * 3600, t1: 1015 + 14 * 3600, g: [0], st: "plan"}]},
              generated: 1015, plan_only: true, plan_from: 1015 + 12 * 3600, plan_until: 1015 + 36 * 3600,
              plan_more: false, plan_end: 1015 + 48 * 3600,
            },
          };
        }
        throw new Error("boom");
      };
      TL.cfg.set("tl", "day"); TL.v = null; render(true);
    `);
    await run(C2, `TIMELINE_STORE.inFlight.planProm || loadOverviewOccPlan(36, {force: true})`);
    const fail2 = countJobX(C2);
    ok(fail2.a === 1 && fail2.b === 0 && fail2.cov === 12,
      "重拉失败须完整保留旧视窗 1000 且不推进覆盖范围：" + JSON.stringify(fail2));
    has(fail2.hint, "未来排队取不到，沿用", "重拉失败须展示沿用旧计划提示：" + fail2.hint);
    const enHint2 = run(C2, `(() => { setLangPref("en"); const h = occStatusHint(); setLangPref("zh-CN"); return h; })()`);
    has(enHint2, "Failed to load forecast; showing plan from", "英文失败提示须标出旧计划：" + enHint2);

    // 3) 已有 1000 的 12..36 分段后轮询推进 D.generated=1060（job_x 迁至 host-b），拉取 1060 失败期间：
    //    绝不混拼 1060 D.occ 与 1000 chunks，保留完整 1000 旧视窗并标出 1 分钟前（en: 1m ago）
    const C3 = accCtx(mkSnap(1000, "host-a"), ADMIN_ME, "#/");
    resetOccMock(C3);
    run(C3, `
      globalThis.__FAIL = false;
      etagFetch = async url => {
        if (globalThis.__FAIL) throw new Error("offline");
        return {
          notModified: false,
          body: {
            occ: {"host-a": [{p: "proj-a", n: "far_1000", t0: 1000 + 20 * 3600, t1: 1000 + 22 * 3600, g: [0], st: "plan"}]},
            generated: 1000, plan_only: true, plan_from: 1000 + 12 * 3600, plan_until: 1000 + 36 * 3600,
            plan_more: true, plan_end: 1000 + 80 * 3600,
          },
        };
      };
      TL.cfg.set("tl", "day"); TL.v = null; render(true);
    `);
    await run(C3, `TIMELINE_STORE.inFlight.planProm || loadOverviewOccPlan(36, {force: true})`);
    run(C3, `occSource()`);
    run(C3, `globalThis.__FAIL = true; D = ${JSON.stringify(mkSnap(1060, "host-b"))};`);
    const trans3 = run(C3, `({hint: occStatusHint(), ctl: (() => { drawTimeline(); return document.getElementById("tlctl").innerHTML; })()})`);
    ok(trans3.hint === "" && !trans3.ctl.includes("沿用"),
      "新快照尚在过渡未报错时控制栏 #tlctl 不应闪现沿用旧计划文字：" + JSON.stringify(trans3));
    await run(C3, `loadOverviewOccPlan(36, {force: true})`);
    const stale3 = run(C3, `({
      a: occOf("host-a").map(x => x.n),
      b: occOf("host-b").map(x => x.n),
      cov: occCoveredPlanH(),
      hint: occStatusHint(),
      enHint: (() => { setLangPref("en"); const h = occStatusHint(); setLangPref("zh-CN"); return h; })(),
    })`);
    ok(stale3.a.includes("job_x") && stale3.a.includes("far_1000") && stale3.b.length === 0,
      "轮询推进后刷新失败须完整保留 1000 旧视窗（绝不混拼 1060）：" + JSON.stringify(stale3));
    ok(stale3.cov === 12, "新代次未就绪前覆盖范围应维持 12h：" + JSON.stringify(stale3));
    has(stale3.hint, "1 分钟前", "中文失败提示须标明旧计划年龄 1 分钟前：" + stale3.hint);
    has(stale3.enHint, "1m ago", "英文失败提示须标明旧计划年龄 1m ago：" + stale3.enHint);

    // 3b) 历史加载中与未来计划无缓存加载中均不在 #tlctl 闪现加载文案；历史失败时仍稳定显示错误提示
    const C3b = accCtx(mkSnap(1000, "host-a"), ADMIN_ME, "#/");
    resetOccMock(C3b);
    run(C3b, `
      etagFetch = () => new Promise(() => {});
      TL.cfg.set("tl", "week"); TL.v = null; render(true);
      TIMELINE_STORE.inFlight.fullDays = 7; TIMELINE_STORE.inFlight.planH = 0; drawTimeline();
    `);
    ok(run(C3b, `occStatusHint()`) === "" && !el(C3b, "tlctl").innerHTML.includes("加载"),
      "异步加载历史期间 #tlctl 不应渲染闪现文字：" + el(C3b, "tlctl").innerHTML);
    run(C3b, `TIMELINE_STORE.inFlight.fullDays = 0; TIMELINE_STORE.inFlight.planH = 36; TIMELINE_STORE.forecast.chunks = []; drawTimeline();`);
    ok(run(C3b, `occStatusHint()`) === "" && !el(C3b, "tlctl").innerHTML.includes("加载"),
      "异步加载未来计划期间 #tlctl 不应渲染闪现文字：" + el(C3b, "tlctl").innerHTML);
    run(C3b, `TIMELINE_STORE.inFlight.planH = 0; TIMELINE_STORE.error.full = "boom"; TIMELINE_STORE.error.fullDays = 7; drawTimeline();`);
    has(el(C3b, "tlctl").innerHTML, "7 天历史取不到", "历史加载失败时 #tlctl 应稳定显示错误提示：" + el(C3b, "tlctl").innerHTML);

    // 4) 续拉 appendMode 遇代次漂移（1000 -> 1015）、缺口 (>1s)、空 generated 与异常空 304 均不得跨代拼接或推进 untilH
    const C4 = accCtx(mkSnap(1000, "host-a"), ADMIN_ME, "#/");
    resetOccMock(C4);
    run(C4, `
      globalThis.__MODE = "ok1";
      globalThis.__CALLS = [];
      etagFetch = async url => {
        globalThis.__CALLS.push(url);
        if (globalThis.__MODE === "ok1") {
          return {notModified: false, body: {occ: {}, generated: 1000, plan_only: true, plan_from: 1000 + 12 * 3600, plan_until: 1000 + 36 * 3600, plan_more: true, plan_end: 1000 + 96 * 3600}};
        }
        if (globalThis.__MODE === "empty304") return {notModified: true, body: {}};
        if (globalThis.__MODE === "nogen") return {notModified: false, body: {occ: {}, plan_only: true, plan_from: 1000 + 36 * 3600, plan_until: 1000 + 84 * 3600, plan_more: true}};
        if (globalThis.__MODE === "drift") {
          if (url.includes("plan_only=1")) return {notModified: false, body: {occ: {"host-b": [{p: "proj-a", n: "job_x", t0: 1015 + 40 * 3600, t1: 1015 + 41 * 3600, g: [0], st: "plan"}]}, generated: 1015, plan_only: true, plan_from: 1015 + 36 * 3600, plan_until: 1015 + 84 * 3600, plan_more: false}};
          return {notModified: false, body: {occ: {"host-a": [], "host-b": [{p: "proj-a", n: "job_x", t0: 1015 + 40 * 3600, t1: 1015 + 41 * 3600, g: [0], st: "plan"}]}, days: 2, generated: 1015, plan_more: false}};
        }
        throw new Error("unexpected");
      };
      TL.cfg.set("tl", "day"); TL.v = null; render(true);
    `);
    await run(C4, `TIMELINE_STORE.inFlight.planProm || loadOverviewOccPlan(36, {force: true})`);
    run(C4, `globalThis.__MODE = "empty304"`);
    await run(C4, `loadOverviewOccPlan(84, {force: true})`);
    ok(run(C4, `TIMELINE_STORE.forecast.untilH === 36`), "异常空 304 不得提前推进 untilH");
    run(C4, `globalThis.__MODE = "nogen"`);
    await run(C4, `loadOverviewOccPlan(84, {force: true})`);
    ok(run(C4, `TIMELINE_STORE.forecast.untilH === 36 && TIMELINE_STORE.forecast.chunks.length === 1`), "缺 generated 的分段响应不得拼接或推进 untilH");
    run(C4, `globalThis.__MODE = "drift"`);
    await run(C4, `loadOverviewOccPlan(84, {force: true})`);
    const end4 = countJobX(C4);
    ok(end4.a === 0 && end4.b === 1 && end4.cov === Infinity && end4.gen === 1015,
      "续拉代次漂移须整窗重拉并原子切换至 1015：" + JSON.stringify(end4));
    // 缺口 >1s 与服务端回退代次防护
    const C5 = accCtx(mkSnap(1000, "host-a"), ADMIN_ME, "#/");
    resetOccMock(C5);
    run(C5, `
      globalThis.__CALLS = [];
      etagFetch = async url => {
        globalThis.__CALLS.push(url);
        if (url.includes("plan_only=1")) {
          return {notModified: false, body: {occ: {}, generated: 1000, plan_only: true, plan_from: 1000 + 12 * 3600 + 15, plan_until: 1000 + 36 * 3600, plan_more: false}};
        }
        return {notModified: false, body: {occ: {"host-a": [{p: "proj-a", n: "gap_fixed", t0: 1000 + 12 * 3600 + 5, t1: 1000 + 14 * 3600, g: [0], st: "plan"}]}, days: 2, generated: 1000, plan_more: false}};
      };
      TL.cfg.set("tl", "day"); TL.v = null; render(true);
    `);
    await run(C5, `TIMELINE_STORE.inFlight.planProm || loadOverviewOccPlan(36, {force: true})`);
    ok(run(C5, `globalThis.__CALLS.some(u => u.includes("days=2")) && occOf("host-a").some(x => x.n === "gap_fixed")`),
      "分段起点存在 15s 缺口时须整窗重拉填平缺口");
    run(C5, `etagFetch = async () => ({notModified: false, body: {occ: {"host-b": [{p: "proj-a", n: "old_bad", t0: 990 + 2 * 3600, t1: 990 + 3 * 3600, g: [0], st: "plan"}]}, days: 2, generated: 990, plan_more: false}});`);
    await run(C5, `loadOverviewOcc(2, {force: true})`);
    ok(run(C5, `TIMELINE_STORE.history.dataGen === 1000 && !occOf("host-b").some(x => x.n === "old_bad")`),
      "服务端回退至更老代次 990 时绝不得覆写已持有的 1000 快照");
  });

  t("overview", "#1259 未接个人本机轻量引导条：0 台个人机普通用户可见、暂不提醒持久化隐藏、拥有个人机/管理员/只读/离线不展示、零算力新用户首屏与空态不重复堆叠", () => {
    ok(defs(ovSrc, "personalHostHintBanner").length === 1 && defs(ovSrc, "hasOwnPersonalHost").length === 1,
      "personalHostHintBanner 与 hasOwnPersonalHost 应仅定义一次");
    // 1) 普通用户（有写权限、已有项目与公共主机、名下 0 台个人独立主机）在总览与主机页可见建议条，且不抢占高优先告警位
    const S = clone(OV);
    S.hosts = [clone(OV.hosts[0])];
    S.hosts[0].standalone = false;
    S.hosts[0].owner = null;
    S.hosts[0].host_kind = "public";
    S.projects = [clone(OV.projects[0])];
    const U0 = accCtx(S, OWNER_ME, "#/");
    const hHome = page(U0, "#/");
    clean(hHome, "#1259 总览未接本机引导条");
    has(hHome, 'data-personal-host-hint="home"', "0 台个人机普通用户总览应展示轻量建议条");
    has(hHome, "复制给 AI 自动接入本机", "应展示复制给 AI 自动接入本机主按钮");
    has(hHome, 'data-drw="#/ext/new"', "应提供直达接入主机抽屉链接");
    has(hHome, 'data-personal-hint-dismiss="home"', "应提供暂不提醒关闭按钮");
    has(hHome, "目标机器是我的自用日常机", "复制提示词应复用 aiOnboardPrompt personal 场景");
    const alIdx = hHome.indexOf('id="home-alerts"'), hintIdx = hHome.indexOf('data-personal-host-hint="home"');
    if (alIdx >= 0) ok(alIdx < hintIdx, "轻量建议条严禁抢占高优先告警位");

    const hHosts = page(U0, "#/hosts");
    clean(hHosts, "#1259 主机页未接本机引导条");
    has(hHosts, 'data-personal-host-hint="hosts"', "有非个人主机时主机页应展示轻量建议条");
    ok(!page(U0, "#/hosts/custom").includes('data-personal-host-hint='), "独立主机空态已有 + 接入主机引导，不得重复堆叠");

    // 2) 点击「暂不提醒」立即隐藏并写入本地 ST 持久化，刷新不重弹，不同账号互不干扰，禁用 localStorage 时内存兜底有效
    const disBtn = {
      dataset: {personalHintDismiss: "home"}, tagName: "BUTTON",
      closest: q => q === "[data-personal-hint-dismiss]" ? disBtn : null,
    };
    fire(U0, "click", disBtn);
    ok(!el(U0, "view").innerHTML.includes("data-personal-host-hint="), "点击暂不提醒后当前视图应立即隐藏");
    const savedVal = U0.localStorage.getItem("labmon:personalHostHintDismissed:amy");
    ok(savedVal === "1", "应按账号持久化到 ST，实际：" + String(savedVal));
    const U0Reload = accCtx(S, OWNER_ME, "#/");
    U0Reload.localStorage.setItem("labmon:personalHostHintDismissed:amy", savedVal);
    ok(!page(U0Reload, "#/").includes("data-personal-host-hint="), "刷新后总览应保持隐藏");
    ok(!page(U0Reload, "#/hosts").includes("data-personal-host-hint="), "刷新后主机页也应保持隐藏");
    const bobMe = {...OWNER_ME, name: "bob"};
    const UBob = accCtx(S, bobMe, "#/");
    UBob.localStorage.setItem("labmon:personalHostHintDismissed:amy", savedVal);
    has(page(UBob, "#/"), 'data-personal-host-hint="home"', "不同账号的暂不提醒状态应相互隔离");
    const UIncog = accCtx(S, OWNER_ME, "#/");
    UIncog.localStorage.setItem = () => { throw new Error("blocked"); };
    UIncog.localStorage.getItem = () => { throw new Error("blocked"); };
    has(page(UIncog, "#/"), 'data-personal-host-hint="home"', "禁用 storage 初次仍应可见");
    fire(UIncog, "click", disBtn);
    ok(!page(UIncog, "#/").includes("data-personal-host-hint="), "禁用 storage 时点击暂不提醒内存兜底也应保持隐藏");

    // 3) 仅被别人共享了个人独立机（isOtherPersonalStandalone）仍视作本人 0 台个人本机；接入本人个人机后自动永久消失
    const SOther = clone(S);
    SOther.hosts.push({
      ...clone(OV.hosts[0]), id: "peer-mac", label: "队友 Mac", standalone: true,
      owner: "bob", host_kind: "owner_shared",
      caps: {...(OV.hosts[0].caps || {}), source: "hosts", link: "agent", home: ["local", "peer-mac"], tenancy: "owner_shared"},
    });
    const UOther = accCtx(SOther, OWNER_ME, "#/");
    has(page(UOther, "#/"), 'data-personal-host-hint="home"', "仅有他人共享个人机时仍应提示接入自己的个人电脑");
    has(page(UOther, "#/hosts/custom"), 'data-personal-host-hint="custom"', "独立主机页仅有他人机时应展示轻量建议条");

    const SOwn = clone(S);
    SOwn.hosts.push({
      ...clone(OV.hosts[0]), id: "amy-mac", label: "我的 Mac", standalone: true,
      owner: "AMY", host_kind: "personal",
      caps: {...(OV.hosts[0].caps || {}), source: "hosts", link: "agent", home: ["local", "amy-mac"], tenancy: "personal"},
    });
    const UOwn = accCtx(SOwn, OWNER_ME, "#/");
    ok(!page(UOwn, "#/").includes("data-personal-host-hint="), "拥有个人独立主机后总览建议条应自动永久消失");
    ok(!page(UOwn, "#/hosts").includes("data-personal-host-hint="), "拥有个人独立主机后主机页建议条应自动永久消失");

    // 4) 管理员、只读普通用户、离线静态快照一律不展示
    ok(!page(accCtx(S, ADMIN_ME, "#/"), "#/").includes("data-personal-host-hint="), "管理员不展示个人本机建议条");
    ok(!page(accCtx(S, ADMIN_ME, "#/hosts"), "#/hosts").includes("data-personal-host-hint="), "管理员主机页不展示");
    ok(!page(accCtx(S, USER_ME, "#/"), "#/").includes("data-personal-host-hint="), "只读普通用户无接入权限，不展示");
    ok(!page(ovCtx(S, RR), "#/").includes("data-personal-host-hint="), "离线静态快照不展示");

    // 5) 零算力新用户首屏引导态（以及新手「开始使用」引导态）不重复堆叠
    const SZero = clone(OVE);
    SZero.hosts = []; SZero.projects = []; SZero.pool = {pools: []};
    const zeroMe = {...OWNER_ME, hosts: [], pools: [], own: []};
    const UZero = accCtx(SZero, zeroMe, "#/");
    const hZeroHome = page(UZero, "#/");
    has(hZeroHome, "开始使用", "零算力新用户首屏应展示开始使用引导卡");
    ok(!hZeroHome.includes("data-personal-host-hint="), "零算力新用户首屏不得重复堆叠个人本机建议条");
    ok(!page(UZero, "#/hosts").includes("data-personal-host-hint="), "零算力新用户主机页空态不得重复堆叠建议条");
    const SOnboard = clone(S);
    SOnboard.projects = [];
    const UOnboard = accCtx(SOnboard, {...OWNER_ME, own: []}, "#/");
    has(page(UOnboard, "#/"), "开始使用", "无项目新手总览应展示开始使用引导卡");
    ok(!page(UOnboard, "#/").includes("data-personal-host-hint="), "总览展示开始使用引导卡时不得重复堆叠个人本机建议条");
  });

  t("overview", "#1255 总览时间线本人任务结构强调、图例本人置顶标「我」与悬停/点击聚焦（双视角）", () => {
    // 1) 普通用户视角：本人多项目置顶标「我」、4 种正常态均渲染左侧 3px 实色竖杠（极窄条做宽度防溢出）、他人原样不淡化
    const SU = clone(ctx.J("overview_user.json"));
    SU.projects.push({...SU.projects[0], id: "proj-a2", title: "Alpha-2 副实验", owner: "amy"});
    SU.colors = {...SU.colors, "proj-a": "#2563EB", "proj-a2": "#0694B3"};
    SU.person_colors = {...(SU.person_colors || {}), PERSON3: "#E86A17", Carol: "#7C4DFF"};
    SU.occ = {
      "srv-a": [
        {p: null, other: true, person: "PERSON3", n: "他人占用", st: "done", g: [0], t0: NOW - 4 * H, t1: NOW - 2 * H},
        {p: null, other: true, person: "PERSON3", n: "他人占用", st: "plan", g: [0], t0: NOW + 1 * H, t1: NOW + 3 * H},
        {p: null, other: true, person: null, n: "他人占用", st: "done", g: [1], t0: NOW - 3 * H, t1: NOW - 1 * H},
        {p: "proj-a", n: "me_done", st: "done", g: [0], t0: NOW - 2 * H, t1: NOW - 1 * H},
        {p: "proj-a", n: "me_run", st: "run", g: [0], t0: NOW - 30 * 60, t1: NOW + 90 * 60},
        {p: "proj-a", n: "me_plan", st: "plan", g: [1], t0: NOW + 30 * 60, t1: NOW + 2 * H},
        {p: "proj-a2", n: "me_pool", st: "plan", pool_plan: true, g: [1], t0: NOW + 2 * H, t1: NOW + 4 * H},
      ],
    };
    const CU = accCtx(SU, {name: "amy", role: "user", admin: false, own: ["proj-a", "proj-a2"], hosts: ["srv-a"]}, "#/");
    run(CU, "render(true); drawTimeline()");
    const svgU = el(CU, "tlbox").innerHTML, legU = el(CU, "tllegend").innerHTML;
    ok(!el(CU, "tlbox").classList.contains("tl-focusing"), "默认非聚焦态不应开启 tl-focusing");
    ok(!svgU.includes("tl-dim"), "默认非聚焦态绝不对他人任务条施加 tl-dim 淡化");
    ok((svgU.match(/class="tl-self-bar"/g) || []).length === 4, "本人已跑/在跑/排队/池预计 4 条均应画左端实色竖杠");
    // 他人条本身不含 tl-self-bar
    const otherGrp = svgU.match(/<g class="tl-occ" data-tlk="__person__:PERSON3">[\s\S]*?<\/g>/g) || [];
    ok(otherGrp.length === 2 && otherGrp.every(g => !g.includes("tl-self-bar")), "他人任务条保持原样清晰且绝不加本人竖杠");
    // 极窄条宽保护：w=2 时 width="2" rx="1" 不溢出且不画间隙线
    const narrowSelf = run(CU, 'jobBar("queued", false, 10, 4, 2, 12, "#2563EB", 0, "", false, true)');
    has(narrowSelf, 'class="tl-self-bar" x="10" y="4" width="2" height="12" rx="1"', "极窄本人条竖杠应做 Math.min(3, w) 与圆角保护");
    ok(!narrowSelf.includes("tl-self-gap"), "极窄条不应画右侧分隔隙");
    // 图例：本人多项目全部置顶并标「我」，__other__ 置底，全部为 <button type="button" aria-pressed="false">
    const legKeys = [...legU.matchAll(/data-tlf="([^"]+)"/g)].map(m => m[1]);
    ok(legKeys[0] === "proj-a" && legKeys[1] === "proj-a2" && legKeys.at(-1) === "__other__", "本人多项目应固定置顶且无归属他人占用置底：" + JSON.stringify(legKeys));
    ok((legU.match(/class="tl-me-tag">我</g) || []).length === 2, "本人每个项目图例都应轻标「我」");
    ok(legU.includes('<button type="button" class="tl-leg-btn self" data-tlf="proj-a" aria-pressed="false"'), "图例项应使用可访问 button 与 aria-pressed");

    // 2) 悬停临时高亮 + 触屏忽略 + 移出恢复
    const lgEl = el(CU, "tllegend");
    const mkBtn = k => ({dataset: {tlf: k}, closest(s) { return s.includes("data-tlf") || s === "#tllegend" ? this : null; }});
    const bMe = mkBtn("proj-a"), bOther = mkBtn("__person__:PERSON3");
    for (const fn of lgEl.on.pointerover || []) fn({pointerType: "touch", target: bMe});
    ok(run(CU, "TL_FOCUS.hover === null"), "触屏 pointerover 不应误触发悬停高亮");
    for (const fn of lgEl.on.pointerover || []) fn({pointerType: "mouse", target: bMe});
    ok(run(CU, 'TL_FOCUS.hover === "proj-a"') && el(CU, "tlbox").classList.contains("tl-focusing"), "鼠标悬停图例项应临时进入聚焦态");
    has(el(CU, "tlbox").innerHTML, 'class="tl-occ tl-self tl-hit" data-tlk="proj-a"', "悬停目标本人条应标记 tl-hit");
    has(el(CU, "tlbox").innerHTML, 'class="tl-occ tl-dim" data-tlk="__person__:PERSON3"', "悬停时非目标他人条应标记 tl-dim 淡化");
    for (const fn of lgEl.on.pointerleave || []) fn({pointerType: "mouse"});
    ok(run(CU, "TL_FOCUS.hover === null") && !el(CU, "tlbox").classList.contains("tl-focusing") && !el(CU, "tlbox").innerHTML.includes("tl-dim"),
      "鼠标离开图例后应恢复默认无淡化态");

    // 3) 点击锁定、切换目标、重绘保持锁定、再点/点空白/Esc 取消、目标消失自动清除
    fire(CU, "click", bMe);
    ok(run(CU, 'TL_FOCUS.locked === "proj-a"') && el(CU, "tllegend").innerHTML.includes('data-tlf="proj-a" aria-pressed="true"'), "点击图例项应锁定聚焦并置 aria-pressed=true");
    // 切换点击另一项直接切换锁定目标
    fire(CU, "click", bOther);
    ok(run(CU, 'TL_FOCUS.locked === "__person__:PERSON3"'), "点击另一图例项应直接切换聚焦目标");
    has(el(CU, "tlbox").innerHTML, 'class="tl-occ tl-hit" data-tlk="__person__:PERSON3"', "切换聚焦到队友后队友条应高亮");
    has(el(CU, "tlbox").innerHTML, 'class="tl-occ tl-self tl-dim" data-tlk="proj-a"', "聚焦队友时本人非目标条也应淡化保留上下文");
    // 轮询/重绘/切窗时保持已锁定状态不丢失
    run(CU, "D.generated += 60; drawTimeline()");
    ok(run(CU, 'TL_FOCUS.locked === "__person__:PERSON3"') && el(CU, "tlbox").classList.contains("tl-focusing"), "重绘与轮询刷新应保持已锁定的聚焦态");
    // 再点同一项取消锁定
    fire(CU, "click", bOther);
    ok(run(CU, "TL_FOCUS.locked === null && TL_FOCUS.hover === null") && !el(CU, "tlbox").classList.contains("tl-focusing"), "再次点击同一图例项应取消锁定并立即恢复");
    // 点击空白处取消锁定
    fire(CU, "click", bMe);
    ok(run(CU, 'TL_FOCUS.locked === "proj-a"'));
    fire(CU, "click", {closest() { return null; }});
    ok(run(CU, "TL_FOCUS.locked === null") && !el(CU, "tlbox").classList.contains("tl-focusing"), "点击空白处应取消锁定聚焦");
    // 按 Escape 取消锁定
    fire(CU, "click", bMe);
    fire(CU, "keydown", {closest() { return null; }}, {key: "Escape"});
    ok(run(CU, "TL_FOCUS.locked === null"), "按 Escape 应取消锁定聚焦");
    // 锁定目标不再出现于当前时间窗图例时自动清除
    fire(CU, "click", bOther);
    run(CU, 'D.occ["srv-a"] = D.occ["srv-a"].filter(x => x.person !== "PERSON3"); drawTimeline()');
    ok(run(CU, "TL_FOCUS.locked === null") && !el(CU, "tlbox").classList.contains("tl-focusing"), "锁定目标消失于图例后重绘应自动清除锁定态");

    // 4) 管理员视角：仅本人项目（D.projects 中归本人/无主）标竖杠与「我」，公共/池主机他人项目（仅在 proj_meta）绝不误标
    const SA = clone(OV);
    SA.projects = [SA.projects.find(p => p.id === "proj-b")];
    SA.proj_meta = {"proj-a": {title: "Alpha 实验", person: "OWNER"}, "proj-b": {title: "Beta 实验", person: "BOSS"}};
    SA.occ = {
      "srv-a": [
        {p: "proj-a", n: "other_run", st: "run", g: [0], t0: NOW - H, t1: NOW + H},
        {p: "proj-b", n: "boss_plan", st: "plan", g: [1], t0: NOW + 30 * 60, t1: NOW + 2 * H},
      ],
    };
    const CA = accCtx(SA, ADMIN_ME, "#/");
    run(CA, "render(true); drawTimeline()");
    const svgA = el(CA, "tlbox").innerHTML, legA = el(CA, "tllegend").innerHTML;
    const admKeys = [...legA.matchAll(/data-tlf="([^"]+)"/g)].map(m => m[1]);
    ok(admKeys[0] === "proj-b" && admKeys[1] === "proj-a", "管理员视角本人项目应置顶于他人项目之前：" + JSON.stringify(admKeys));
    ok((legA.match(/class="tl-me-tag">我</g) || []).length === 1, "管理员视角仅本人项目标「我」，他人项目不标");
    has(svgA, 'class="tl-occ tl-self" data-tlk="proj-b"', "管理员本人项目条应标 tl-self 并画左端竖杠");
    ok((svgA.match(/class="tl-self-bar"/g) || []).length === 1, "管理员视角他人项目条绝不画本人左端竖杠");

    // 5) 离线只读静态快照（!LIVE, ME=null）：无登录身份，不误标本人
    const CO = mkCtx(ovSrc, SA, {hash: "#/", protocol: "file:", me: null});
    run(CO, "render(true); drawTimeline()");
    ok(!el(CO, "tlbox").innerHTML.includes("tl-self-bar") && !el(CO, "tllegend").innerHTML.includes("tl-me-tag"), "离线静态快照无登录身份，不应误标本人");

    // 6) 溢出聚合条（tl-occ-more）聚焦匹配：簇内含目标时 tl-hit，不含时 tl-dim
    const SM = clone(SU);
    SM.occ = {
      "srv-a": [
        ...Array.from({length: 7}, (_, i) => ({
          p: null, other: true, person: "PERSON3", n: `o_${i}`, st: "done", g: [0], t0: NOW - 3 * H, t1: NOW - H,
        })),
        {p: "proj-a", n: "me_ov", st: "done", g: [0], t0: NOW - 3 * H + 60, t1: NOW - H},
        ...Array.from({length: 7}, (_, i) => ({
          p: null, other: true, person: "Carol", n: `c_${i}`, st: "done", g: [1], t0: NOW - 3 * H, t1: NOW - H,
        })),
      ],
    };
    const CM = accCtx(SM, {name: "amy", role: "user", admin: false, own: ["proj-a"], hosts: ["srv-a"]}, "#/");
    run(CM, "render(true); drawTimeline()");
    has(el(CM, "tlbox").innerHTML, "tl-occ-more", "超上限重叠条应生成 tl-occ-more 聚合条");
    run(CM, 'tlToggleFocus("proj-a")');
    has(el(CM, "tlbox").innerHTML, 'class="tl-occ tl-occ-more tl-hit"', "含聚焦目标的聚合条应保持 tl-hit");
    has(el(CM, "tlbox").innerHTML, 'class="tl-occ tl-occ-more tl-dim"', "不含聚焦目标的聚合条应淡化为 tl-dim");
    run(CM, 'TL_FOCUS.locked = "__other__"; drawTimeline()');
    ok(run(CM, "TL_FOCUS.locked === null"), "不存在于图例的锁定目标应在重绘时被自动清除");

    // 7) 图例名称解析复用唯一 projName：覆盖普通项目、归档项目、proj_meta 回退、人员键与匿名占用，且均无尾部多余空格
    const SL = clone(SA);
    SL.archived = [{id: "proj-arch", title: "归档旧实验", owner: "admin", t: NOW - 86400}];
    SL.proj_meta = {
      ...SL.proj_meta,
      "proj-meta-only": {title: "协作实验"},
    };
    const CL = accCtx(SL, ADMIN_ME, "#/");
    const labels = run(CL, '({own: tlLegendLabel("proj-b"), arch: tlLegendLabel("proj-arch"), metaP: tlLegendLabel("proj-a"), metaOnly: tlLegendLabel("proj-meta-only"), fallback: tlLegendLabel("proj-ghost"), person: tlLegendLabel("__person__:PERSON3"), other: tlLegendLabel("__other__")})');
    ok(labels.own === (SL.projects[0].title || "proj-b") && labels.own === run(CL, 'projName("proj-b", {always: true, plain: true}).trim()'), "普通项目图例名应复用 projName：" + JSON.stringify(labels));
    ok(labels.arch === "归档旧实验" && run(CL, 'projName("proj-arch", {always: true, plain: true})') === "归档旧实验 ", "归档项目应由唯一 projName 命中 D.archived 并去尾空格：" + JSON.stringify(labels));
    ok(labels.metaP === "OWNER · Alpha 实验" && labels.metaOnly === "协作实验" && labels.fallback === "proj-ghost", "proj_meta 与未知 ID 回退应与 projName 一致：" + JSON.stringify(labels));
    ok(labels.person === "PERSON3" && labels.other === "他人占用", "人员键与匿名占用应走图例专用分支：" + JSON.stringify(labels));
    ok(Object.values(labels).every(v => v === v.trim()), "图例标签不得残留尾部多余空格：" + JSON.stringify(labels));
  });

  t("overview", "#1377 三类算力统一复制给 AI、总览全口径可用算力、侧边栏去主机列表与 Colab 卡头去重", () => {
    const S = clone(OV);
    // 构造同时拥有共有池、独立共享主机、Colab 池与其他主机的场景
    S.hosts[0].pool_id = "pool";
    S.hosts[0].pool_label = "公共算力池";
    S.pool = {
      pools: [{
        id: "pool", host_id: "pool:pool", label: "公共算力池", exclusive: true,
        online: 1, total: 1, gpus: 4, free_gpus: 2, sched_free_gpus: 2, running: 2,
        queue: {queued: 1, backlog: 1, lists: 1}, members: ["*"],
        hosts: [{id: S.hosts[0].id, online: true, gpus: 4, free_gpus: 2, sched_free_gpus: 2}],
        member_stats: [],
      }],
    };
    const sh = clone(S.hosts[1] || S.hosts[0]);
    sh.id = "srv-shared";
    sh.label = "共享 4090 机";
    sh.pool_id = null;
    sh.shared_board = {
      id: "srv-shared", label: "共享 4090 机", online: true, gpus: 2, free_gpus: 1, sched_free_gpus: 1,
      running: 1, queue: {queued: 0, backlog: 0, lists: 0}, all_users: true, members: ["*"],
      member_stats: [],
    };
    sh.caps = {...(sh.caps || {}), link: "ssh", home: ["local", ""], tenancy: "public", pool: false};
    delete sh.unsupported;
    const other = clone(S.hosts[1] || S.hosts[0]);
    other.id = "srv-other";
    other.label = "独立实验机";
    other.pool_id = null;
    other.shared_board = null;
    S.hosts.push(sh, other);
    S.colab_pools = [{
      pool_id: "colab:me", label: "我的 Colab 池", owner: "me", is_owner: true,
      provider_online: true, balance: 95.5, rate: 2.0, updated: NOW - 120,
      effective_expire_at: NOW + 45 * 86400, // 远期到期（ok）
      max_sessions: 2, effective_cap: 2, members: ["me"], warm_cards: [],
      drive_setup: {known: true, ready: true, auto_sync_ready: true, level: "ok", badge: "Drive 自动同步就绪", label: "就绪"},
    }, {
      pool_id: "colab:peer", label: "团队共享 Colab 池", owner: "peer", is_owner: false,
      provider_online: true, balance: 40.0, rate: 0, updated: NOW - 120,
      max_sessions: 2, effective_cap: 2, members: ["peer", "me"], warm_cards: [],
      drive_setup: {known: true, ready: true, auto_sync_ready: true, level: "ok", badge: "Drive 自动同步就绪", label: "就绪"},
    }];
    const C = accCtx(S, ADMIN_ME, "#/");

    // 1) 多卡共享主机硬件摘要不重复乘卡数；三类算力卡头移除泛用「复制给 AI」并改为点击 ID 复制（#1406）
    const multiGpuHw = run(C, 'computeHostHwSummary({status: {info: {gpus: [{name: "NVIDIA A100-SXM4-80GB", total: 81920}, {name: "NVIDIA A100-SXM4-80GB", total: 81920}, {name: "NVIDIA A100-SXM4-80GB", total: 81920}, {name: "NVIDIA A100-SXM4-80GB", total: 81920}]}}})');
    ok(multiGpuHw === "A100 ×4（80G）" && !multiGpuHw.includes("4×"), "多卡共享主机硬件摘要不应重复乘总卡数：" + multiGpuHw);
    const hPool = page(C, "#/pool");
    ok(!hPool.includes("data-compute-ai="), "共有池卡头不应再展示泛用「复制给 AI」按钮");
    has(hPool, 'class="copy-id sm" data-copy="pool:pool"', "共有池卡头应提供可点击复制的池 ID");
    const hShared = page(C, "#/pool/shared");
    ok(!hShared.includes("data-compute-ai="), "共享主机卡头不应再展示泛用「复制给 AI」按钮");
    has(hShared, 'class="copy-id sm" data-copy="srv-shared"', "共享主机卡头应提供可点击复制的主机 ID");
    const hColab = page(C, "#/colab");
    ok(!hColab.includes("data-compute-ai="), "Colab 池卡头不应再展示泛用「复制给 AI」按钮");
    has(hColab, 'class="copy-id sm" data-copy="colab:me"', "Colab 池卡头应提供可点击复制的池 ID");

    // 2) 总览全口径「可用算力」KPI 副标题与明细抽屉 4 分组顺序（同时含个人池+共享池时精准分流 #/colab/mine 与 #/colab/shared）
    const hHome = page(C, "#/");
    has(hHome, "共有池空 ", "总览可用算力副标题应展示共有池概况");
    has(hHome, "共享主机空 ", "总览可用算力副标题应展示共享主机概况");
    has(hHome, "Colab 2 池", "总览可用算力副标题应展示多 Colab 池概况");
    has(hHome, 'href="#/colab/mine/colab%3Ame"', "总览水位条个人池应直达 #/colab/mine/colab%3Ame");
    has(hHome, 'href="#/colab/shared/colab%3Apeer"', "总览水位条共享池应直达 #/colab/shared/colab%3Apeer");
    const dComp = drw(C, "#/kpi/compute");
    clean(dComp, "#1377/#1406 全口径可用算力抽屉");
    const iPool = dComp.indexOf(">共有池<"), iShared = dComp.indexOf(">共享主机<"), iColab = dComp.indexOf(">Colab 池<"), iOther = dComp.indexOf(">其他可用主机<");
    ok(iPool > 0 && iShared > iPool && iColab > iShared && iOther > iColab, `抽屉应按 共有池 → 共享主机 → Colab 池 → 其他可用主机 顺序分组：${[iPool, iShared, iColab, iOther]}`);
    has(dComp, 'href="#/colab/mine"', "算力抽屉个人 Colab 池应直达 #/colab/mine");
    has(dComp, 'href="#/colab/shared"', "算力抽屉共享 Colab 池应直达 #/colab/shared");
    ok(!dComp.includes("data-compute-ai=") && !dComp.includes("复制给 AI"), "可用算力抽屉不应再出现泛用「复制给 AI」按钮或旧底部文案");
    has(dComp, 'class="copy-id" data-copy="pool:pool"', "可用算力抽屉共有池条目应提供可点击复制的 ID");
    has(dComp, 'class="copy-id" data-copy="srv-shared"', "可用算力抽屉共享主机条目应提供可点击复制的 ID");
    has(dComp, 'class="copy-id" data-copy="colab:me"', "可用算力抽屉 Colab 池条目应提供可点击复制的 ID");
    has(dComp, 'class="copy-id" data-copy="srv-other"', "可用算力抽屉其他可用主机条目应提供可点击复制的 ID");
    has(dComp, "点击 ID 可复制，或进入对应页面查看");

    // 3) 侧边栏与移动端「更多」抽屉去除具体主机展开列表
    const sd = el(C, "side").innerHTML;
    ok(!sd.includes('data-sec="host"'), "侧边栏不应展开具体主机列表");
    has(sd, 'href="#/hosts"', "侧边栏顶层保留「主机」一级入口");
    has(sd, 'data-sec="proj"', "侧边栏聚焦「项目」列表");

    // 4) Colab 卡头去重：右侧不含 topRightStat，远期到期日不在卡头副行重复、只在 CU 摘要行展示
    const topRight = hColab.match(/<span class="pool-top-r">([\s\S]*?)<\/span>\s*<\/div>/)?.[1] || "";
    ok(!topRight.includes("剩 95.5 CU") && !topRight.includes("活跃 "), "Colab 卡头右侧不应重复渲染 topRightStat：" + topRight);
    const subRow = hColab.match(/<div class="pool-top-sub colab-pool-sub[^"]*">([\s\S]*?)<\/div>/)?.[1] || "";
    ok(!subRow.includes("天后到期") && !subRow.includes("到期"), "常规远期到期日不应在 Colab 卡头副行重复展示：" + subRow);
    has(hColab, "95.5 CU · 2.0/h", "CU 余额与速率应在卡内 CU 摘要行唯一展示");
  });

  t("overview", "#1397 纯 CPU 共享主机硬件摘要读取 cpu_quota/nproc/mem.limit，算力抽屉保留 custom 临时 Agent 并排除已归入 Colab 池的临时机", () => {
    const S = clone(OV);
    const cpuShared = clone(S.hosts[0]);
    cpuShared.id = "srv-cpu-shared";
    cpuShared.label = "纯 CPU 共享机";
    cpuShared.pool_id = null;
    cpuShared.worker_up = true;
    cpuShared.status = {
      ...(cpuShared.status || {}),
      info: {gpus: [], cpu_quota: 8, nproc: 16, mem: {limit: 31.6, used: 4.2}},
      running: [], waiting: [],
    };
    cpuShared.shared_board = {
      id: "srv-cpu-shared", label: "纯 CPU 共享机", online: true, gpus: 0, free_gpus: 0, sched_free_gpus: 0,
      running: 0, queue: {queued: 0, backlog: 0, lists: 0}, all_users: true, members: ["*"], member_stats: [],
    };
    cpuShared.caps = {...(cpuShared.caps || {}), link: "ssh", home: ["local", ""], tenancy: "public", pool: false};
    delete cpuShared.unsupported;

    const customEph = clone(S.hosts[0]);
    customEph.id = "eph-custom-1";
    customEph.label = "通用临时 Agent";
    customEph.pool_id = null;
    customEph.shared_board = null;
    customEph.kind = "custom";
    customEph.worker_up = true;
    customEph.caps = {...(customEph.caps || {}), source: "ephemeral", link: "agent", home: ["local", ""], pool: false};
    delete customEph.colab_pool;
    delete customEph.personal_pool;

    const colabEph = clone(customEph);
    colabEph.id = "eph-colab-1";
    colabEph.label = "Colab 池内实例";
    colabEph.kind = "colab";
    colabEph.colab_pool = "colab:me";

    S.hosts.push(cpuShared, customEph, colabEph);
    S.colab_pools = [{
      pool_id: "colab:me", label: "我的 Colab 池", owner: "me", is_owner: true,
      provider_online: true, balance: 80.0, rate: 1.5, updated: NOW - 60,
      max_sessions: 2, effective_cap: 2, members: ["me"],
      warm_cards: [{host_id: "eph-colab-1", state: "busy"}],
    }];

    const C = accCtx(S, ADMIN_ME, "#/");

    // 1) computeHostHwSummary 对纯 CPU 主机读取 host_info() 实际字段 cpu_quota / nproc / mem.limit
    ok(run(C, 'computeHostHwSummary(D.hosts.find(h => h.id === "srv-cpu-shared"))') === "8 核 CPU · 32G 内存",
      "纯 CPU 共享主机有 cpu_quota 时应优先取 cpu_quota 与 mem.limit");
    ok(run(C, 'computeHostHwSummary({status: {info: {gpus: [], cpu_quota: null, nproc: 16, mem: {limit: 64.0}}}})') === "16 核 CPU · 64G 内存",
      "无 cpu_quota 时应回退 nproc 与 mem.limit");
    ok(run(C, 'computeHostHwSummary({status: {info: {gpus: [], cpu_quota: 0, nproc: 12, mem: {limit: 24.4}}}})') === "12 核 CPU · 24G 内存",
      "cpu_quota=0 时应回退 nproc");
    ok(run(C, 'computeHostHwSummary({status: {info: {gpus: [], cpu_quota: 12.5, nproc: 16, mem: {limit: 48}}}})') === "12.5 核 CPU · 48G 内存",
      "小数 cpu_quota 应保留 1 位小数");

    // 2) kpiComputeDrawer 保留 kind=custom 通用临时 Agent 于「其他可用主机」，排除已归入 Colab 池分组的临时主机
    const dComp = drw(C, "#/kpi/compute");
    clean(dComp, "#1397 算力抽屉含 custom 临时 Agent");
    has(dComp, 'data-help="home_hosts"', "总览算力 KPI 抽屉统一挂载 home_hosts 问号");
    ok(!dComp.includes('data-help="pool_mode"'), "总览算力 KPI 抽屉不再错挂 pool_mode 问号");
    const iOther = dComp.indexOf(">其他可用主机<");
    ok(iOther > 0, "算力抽屉应展示「其他可用主机」分组");
    const otherSec = dComp.slice(iOther);
    has(otherSec, "通用临时 Agent", "kind=custom 通用临时 Agent 应在「其他可用主机」中展示");
    ok(!otherSec.includes("Colab 池内实例"), "已归入 Colab 池分组的临时主机不得重复出现在「其他可用主机」");
  });

  t("overview", "#1479 总览主页新手上手清单（3 步勾选 + 24h 收起）与侧边栏/移动端未配推送常驻红点", () => {
    const ttl = 86400000;
    const S = clone(OV);
    S.disk = null; S.colab_pools = []; S.colab_invitation_count = 0;
    S.pool = {pools: []};
    S.projects = (S.projects || []).map(p => ({...p, alerts: 0}));
    const meNoPushExpTok = {...ADMIN_ME, push_configured: false, push: {set: false}, tokens: [{id: "t0", name: "old", scopes: ["read"], until: Math.floor(Date.now() / 1000) - 60}]};
    const A = accCtx(S, meNoPushExpTok, "#/");
    const h = page(A, "#/");
    clean(h, "#1479 未配推送新手清单");
    has(h, 'data-home-checklist');
    has(h, "新手上手清单");
    has(h, "1 / 3");
    has(h, "推荐必配");
    has(h, 'href="#/me/push">去配置推送 →</a>');
    has(h, 'href="#/me/tokens">去生成令牌 →</a>');
    has(h, 'data-push-rec-dismiss="home_onboard_push"');
    has(h, `data-push-rec-ttl="${ttl}"`);
    has(h, ">今天先收起</button>");
    ok(!h.includes("不再提示"), "未配推送时严禁提供永久不再提示");
    // 桌面侧边栏、移动端底栏「更多」与「更多」内账号行均常驻红点提醒
    has(el(A, "side").innerHTML, 'class="nav-dot"', "侧边栏「我的账号」应显示红点");
    has(el(A, "tabbar").innerHTML, 'class="tbb dot"', "移动端底栏「更多」应显示红点");
    run(A, "MORE = true; drawNav();");
    has(el(A, "morep").innerHTML, "未配推送", "移动端「更多」内我的账号行应显示未配推送微标");
    // 点击「今天先收起」隐藏清单 24h，但侧边栏红点仍常驻；过期后清单恢复
    const btn = {
      dataset: {pushRecDismiss: "home_onboard_push", pushRecTtl: String(ttl)},
      getAttribute: k => k === "data-push-rec-dismiss" ? "home_onboard_push" : k === "data-push-rec-ttl" ? String(ttl) : null,
      closest: q => q === "[data-push-rec-dismiss]" ? btn : null,
    };
    fire(A, "click", btn);
    ok(!el(A, "view").innerHTML.includes("data-home-checklist"), "收起后 24h 内应隐藏清单");
    has(el(A, "side").innerHTML, 'class="nav-dot"', "收起清单后侧边栏红点仍应常驻");
    const AExp = accCtx(S, meNoPushExpTok, "#/");
    AExp.localStorage.setItem("labmon_push_dismiss_home_onboard_push", String(Date.now() - ttl - 1000));
    has(page(AExp, "#/"), "data-home-checklist", "超过 24h 后清单应自动恢复显示");
    // 配好推送但无有效令牌：红点立刻消失、推送行绿勾、右上角改为「完成收起」且允许永久收起
    const mePushOnly = {...ADMIN_ME, push_configured: true, push: {set: true, target: "Bark · abc…xyz"}, tokens: []};
    const AP = accCtx(S, mePushOnly, "#/");
    const hp = page(AP, "#/");
    has(hp, "2 / 3");
    has(hp, "已配置（Bark · abc…xyz）");
    has(hp, 'data-push-rec-dismiss="home_onboard_done"');
    has(hp, ">完成收起</button>");
    ok(!hp.includes("data-push-rec-ttl="), "配好推送后完成收起应为永久收起");
    ok(!el(AP, "side").innerHTML.includes('class="nav-dot"'), "配好推送后侧边栏红点应立即消失");
    ok(!el(AP, "tabbar").innerHTML.includes('class="tbb dot"'), "配好推送且无其他未在底栏告警时红点应消失");
    run(AP, "MORE = true; drawNav();");
    ok(!el(AP, "morep").innerHTML.includes("未配推送"), "配好推送后「更多」内不应再有未配推送微标");
    // 3 项全勾完自动消失；离线与非浏览器令牌会话零渲染
    const meAllDone = {...mePushOnly, tokens: [{id: "t1", name: "cli", scopes: ["project"], until: null}]};
    ok(!page(accCtx(S, meAllDone, "#/"), "#/").includes("data-home-checklist"), "3 项全完成后应自动消失");
    ok(!page(accCtx(S, {...meNoPushExpTok, account: false}, "#/"), "#/").includes("data-home-checklist"), "令牌会话不渲染新手清单");
    const Offline = mkCtx(ovSrc, S, {filename: "overview.js", protocol: "file:", me: null});
    ok(!page(Offline, "#/").includes("data-home-checklist"), "离线静态导出不渲染新手清单");
    ok(!el(Offline, "side").innerHTML.includes('class="nav-dot"'), "离线静态导出侧边栏无红点");
    // 无项目普通用户展示 4 步「开始使用」大卡时，不双卡堆叠「新手上手清单」
    const SU = clone(ctx.J("overview_user.json")); SU.projects = [];
    const hZero = page(accCtx(SU, {...ADMIN_ME, admin: false, role: "user", own: [], hosts: [], push_configured: false, push: {set: false}}, "#/"), "#/");
    has(hZero, "开始使用");
    ok(!hZero.includes("data-home-checklist"), "展示 4 步开始使用卡时不得重复叠加新手上手清单");
    // 只读普通用户（有项目）可见清单且正确显示已接入项目数
    const SRead = clone(ctx.J("overview_user.json"));
    const hRead = page(accCtx(SRead, {...ADMIN_ME, admin: false, role: "user", write: false, scopes: ["read"], own: ["proj-a"], push_configured: false, push: {set: false}, tokens: []}, "#/"), "#/");
    has(hRead, "data-home-checklist");
    has(hRead, "已接入 1 个项目");
  });

  t("overview", "#1902 总览新手清单可选第 4 行接入自有主机、总览横幅去重与 4 步大卡步骤 1 补入口", () => {
    const S = clone(OV);
    S.hosts = [clone(OV.hosts[0])];
    S.hosts[0].standalone = false; S.hosts[0].owner = null; S.hosts[0].host_kind = "public";
    S.projects = [clone(OV.projects[0])];
    S.disk = null; S.colab_pools = []; S.colab_invitation_count = 0; S.pool = {pools: []};
    const baseMe = {...OWNER_ME, push_configured: false, push: {set: false}, tokens: []};
    // 1) 普通可写用户（必填未全完、无自有个人主机）：展示第 4 行可选行 + 进度仍为 1/3 + 不重复渲染 personalHostHintBanner("home") + 无第二颗 btn pri
    const U1 = accCtx(S, baseMe, "#/");
    const h1 = page(U1, "#/");
    clean(h1, "#1902 清单第 4 行可选");
    has(h1, "data-home-checklist");
    has(h1, "1 / 3");
    has(h1, 'aria-valuemax="3"');
    has(h1, "接入自己的电脑 / 主机");
    has(h1, '<span class="badge b-mute ob-ck-opt">可选</span>');
    has(h1, 'data-personal-hint-copy="checklist"');
    has(h1, "目标机器是我的自用日常机");
    has(h1, 'data-drw="#/ext/new">+ 接入主机</button>');
    ok(!h1.includes('data-personal-host-hint="home"'), "展示新手上手清单时总览不得重复渲染个人主机横幅");
    const ckHtml = h1.match(/<section class="card ob-ck[\s\S]*?<\/section>/)?.[0] || "";
    ok((ckHtml.match(/btn pri/g) || []).length === 1, "新手上手清单内仅允许推送行保留 1 颗 btn pri 主按钮");
    const optRow = ckHtml.slice(ckHtml.indexOf("is-opt"));
    ok(optRow.includes("ob-ck-opt") && optRow.includes('data-personal-hint-copy="checklist"') && !optRow.includes("btn pri"), "可选第 4 行不得放 btn pri");
    // 主机页横幅不受影响
    has(page(U1, "#/hosts"), 'data-personal-host-hint="hosts"', "主机页个人主机提示条应保持原样");

    // 2) 已有自有个人主机：第 4 行显示已完成状态文案且无按钮，进度仍按 3 项必填计算（1 / 3）
    const SOwn = clone(S);
    SOwn.hosts.push({
      ...clone(OV.hosts[0]), id: "amy-mac", label: "我的 Mac", standalone: true,
      owner: "AMY", host_kind: "personal",
      caps: {...(OV.hosts[0].caps || {}), source: "hosts", link: "agent", home: ["local", "amy-mac"], tenancy: "personal"},
    });
    const hOwn = page(accCtx(SOwn, baseMe, "#/"), "#/");
    has(hOwn, "data-home-checklist");
    has(hOwn, "1 / 3");
    has(hOwn, "已接入自有主机");
    ok(!hOwn.includes('data-personal-hint-copy="checklist"'), "已接入自有主机时可选行不应再显示接入按钮");
    ok(!hOwn.includes('data-personal-host-hint="home"'), "已接入自有主机时不展示个人主机横幅");

    // 3) 3 项必填全部完成但未接入个人主机：清单自动收起（不卡在 3 / 4），总览仅露出单次轻量横条
    const meAllDone = {...OWNER_ME, push_configured: true, push: {set: true, target: "Bark · abc…xyz"}, tokens: [{id: "t1", name: "cli", scopes: ["project"], until: null}]};
    const hDone = page(accCtx(S, meAllDone, "#/"), "#/");
    ok(!hDone.includes("data-home-checklist"), "3 项必填完成时清单应自动收起，不因可选行未做而卡住");
    ok(!hDone.includes("3 / 4"), "进度分母不得变成 4");
    has(hDone, 'data-personal-host-hint="home"', "清单收起且仍未接个人主机时总览应保留单次横条");

    // 4) 管理员与只读普通用户不展示可选第 4 行
    const hAdm = page(accCtx(S, {...ADMIN_ME, push_configured: false, push: {set: false}, tokens: []}, "#/"), "#/");
    has(hAdm, "data-home-checklist");
    ok(!hAdm.includes("ob-ck-opt") && !hAdm.includes("接入自己的电脑 / 主机"), "管理员清单不应展示可选第 4 行");
    const hRo = page(accCtx(S, {...USER_ME, write: false, scopes: ["read"], own: ["proj-a"], push_configured: false, push: {set: false}, tokens: []}, "#/"), "#/");
    has(hRo, "data-home-checklist");
    ok(!hRo.includes("ob-ck-opt"), "只读普通用户无接入权限，清单不应展示可选第 4 行");

    // 5) 纯新手 4 步「开始使用」大卡：步骤 1 已分配算力且无自有个人主机时也露出「接入主机」，已有个人主机时不重复露出
    const SOb = clone(S); SOb.projects = [];
    const hObNoOwn = page(accCtx(SOb, {...baseMe, own: []}, "#/"), "#/");
    has(hObNoOwn, "开始使用");
    has(hObNoOwn, 'data-drw="#/ext/new">接入主机</button>');
    ok(!hObNoOwn.includes('data-personal-host-hint="home"'), "展示 4 步大卡时不重复渲染个人主机横幅");
    const SObOwn = clone(SOwn); SObOwn.projects = [];
    const hObOwn = page(accCtx(SObOwn, {...baseMe, own: []}, "#/"), "#/");
    has(hObOwn, "开始使用");
    ok(!hObOwn.includes('data-drw="#/ext/new">接入主机</button>'), "已有自有个人主机时步骤 1 无需再露出接入主机按钮");
  });

  t("overview", "#1619 总览时间线估时可信度、超时外推、计划年龄与 par 受限空卡提示", async () => {
    const T = clone(ctx.J("overview_timeline_trust.json"));
    const TNow = T.generated;
    const A = accCtx(T, ADMIN_ME, "#/");
    const ah = page(A, "#/");
    clean(ah, "#1619 管理员信任时间线");
    const atl = el(A, "tlbox").innerHTML;
    const ameta = el(A, "tlmeta").innerHTML;
    const akey = el(A, "tlkey").innerHTML;
    has(atl, 'data-est-kind="overrun"', "超时任务应绘制 overrun 边界");
    has(atl, 'data-est-kind="rough"', "历史粗估任务应绘制 rough 边界");
    has(tips(atl), "已超预计，结束时间不确定", "overrun 悬停应说明结束时间不确定");
    has(tips(atl), "暂按历史估计释放", "rough 悬停应说明暂按历史估计释放");
    has(atl, 'data-tl-gap="par_limited"', "par 受限主机应绘制未来淡色区间");
    has(atl, 'data-host="srv-a"', "par 受限区间应归属 srv-a");
    has(ameta, "推演超时，沿用旧计划", "reuse=budget 应展示沿用旧计划提示");
    has(ameta, "5 分钟前", "reuse=budget 应展示计划年龄");
    has(ameta, "par=1", "par 受限主机应在时间线提示条展示 par=1");
    has(ameta, "至少 1 张", "par 受限说明不得把全部空卡归因于 par");
    has(tips(ameta), "不代表全机上限", "悬停说明应明确 par 非全机上限");
    has(akey, "超预计", "图例应按需出现超预计样例");
    has(akey, "历史粗估", "图例应按需出现历史粗估样例");
    has(akey, "par 受限空卡", "图例应按需出现 par 受限空卡样例");
    // 英文模式切换验证
    run(A, 'ME = {...ME, lang: "en", resolved_lang: "en"}; drawTimeline();');
    const emeta = el(A, "tlmeta").innerHTML;
    has(emeta, "forecast timed out, reusing prior plan", "英文模式应展示 reuse=budget 英文文案");
    has(emeta, "par=1 limits ≥1 idle GPU", "英文模式应展示 par_limited 英文文案");
    has(tips(el(A, "tlbox").innerHTML), "Overrun — end time uncertain", "英文模式应展示 overrun 英文悬停");
    run(A, 'ME = {...ME, lang: "zh-CN", resolved_lang: "zh-CN"}; drawTimeline();');
    // 仅 plan_t 较旧（无 reuse=budget）只提示年龄，不误报超时沿用
    const TOld = clone(T);
    TOld.occ_meta = {"srv-b": {plan_t: TNow - 1800}};
    const AO = accCtx(TOld, ADMIN_ME, "#/");
    page(AO, "#/");
    const ometa = el(AO, "tlmeta").innerHTML;
    has(ometa, "计划已过", "计划较旧应提示计划年龄");
    ok(!ometa.includes("推演超时") && !ometa.includes("沿用旧计划"), "无 reuse=budget 不得凭年龄误报超时沿用");
    // 平移到过去视窗时 gap 提示按当前视窗与未来交集隐藏
    run(A, `TL.v = {a: -20 * 3600, b: -10 * 3600}; drawTimeline();`);
    ok(!el(A, "tlmeta").innerHTML.includes("par=1"), "完全移至过去视窗后应隐藏 par 受限提示");
    // 普通成员视角隔离 + 匿名行无 t1 与准备阶段 ph 边界
    const TU = clone(T);
    TU.hosts = [TU.hosts[0]];
    TU.occ = {"srv-a": [
      ...TU.occ["srv-a"],
      {other: true, person: "队友乙", p: null, n: "他人占用", t0: TNow - 600, g: [1], st: "run", est_kind: "overrun"},
      {other: true, person: "队友丙", p: null, n: "他人占用", t0: TNow - 300, g: [1], st: "run", est_kind: "rough"},
      {p: "proj-a", n: "prep_job", t0: TNow - 120, t1: TNow + 300, g: [1], st: "run", ph: "staging", est_kind: "overrun"},
    ]};
    TU.occ_meta = {"srv-a": T.occ_meta["srv-a"]};
    const UME = {...ADMIN_ME, name: "alice", admin: false, role: "user", own: ["proj-a"], hosts: ["srv-a"], pools: []};
    const U = accCtx(TU, UME, "#/");
    page(U, "#/");
    const utips = tips(el(U, "tlbox").innerHTML);
    has(utips, "在跑（暂无预计结束） · 已超预计，结束时间不确定", "匿名缺 t1 的 overrun 仍标明结束不确定且不补造 t1");
    ok(!utips.includes("在跑（暂无预计结束） · 暂按历史估计释放"), "匿名缺 t1 的 rough 不得暗示已有估计释放时刻");
    has(utips, "暂不推演结束，画到现在", "准备阶段应保留 ph 且不被 est_kind 覆盖");
    ok(!el(U, "tlmeta").innerHTML.includes("srv-b"), "普通成员视角不得泄露无权主机 srv-b 摘要");
    // TIMELINE_STORE fullMeta / planMeta 透传与切换快照/用户时清理旧摘要
    run(U, `TIMELINE_STORE.fullOcc = {"srv-a": []}; TIMELINE_STORE.fullMeta = {"srv-a": {plan_t: ${TNow - 2400}, reuse: "budget"}}; TIMELINE_STORE.history.dataGen = ${TNow}; TIMELINE_STORE.metaOwner = "u:alice"; drawTimeline();`);
    has(el(U, "tlmeta").innerHTML, "推演超时，沿用旧计划", "TIMELINE_STORE 同代次同用户应透传 occ_meta");
    run(U, `D = {...D, generated: ${TNow + 60}, occ_meta: undefined}; drawTimeline();`);
    ok(!el(U, "tlmeta").innerHTML.includes("推演超时"), "快照 generated 推进后不得沿用旧 occ_meta");
    run(U, `D = {...D, generated: ${TNow}}; ME = {...ME, name: "bob"}; drawTimeline();`);
    ok(!el(U, "tlmeta").innerHTML.includes("推演超时"), "切换用户后不得沿用前一用户的 occ_meta");
    // TIMELINE_STORE 流式拉取保留 occ_meta
    const TP = clone(T);
    TP.occ_days = 2; TP.occ_plan_more = true; TP.occ_plan_until = TNow + 12 * 3600; TP.occ_meta = undefined;
    const CP = accCtx(TP, ADMIN_ME, "#/");
    run(CP, `etagFetch = async () => ({notModified: false, body: {occ: {}, occ_meta: {"srv-b": {plan_t: ${TNow - 300}, reuse: "budget"}}, generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_until: D.generated + 36 * 3600, plan_more: false}});`);
    await run(CP, `loadOverviewOccPlan(36)`);
    page(CP, "#/");
    has(el(CP, "tlmeta").innerHTML, "推演超时，沿用旧计划", "TIMELINE_STORE 流式拉取应保留同代次 occ_meta");
    // 旧快照缺 est_kind / occ_meta 时零报错、零额外占位与图例
    const Old = clone(OV);
    delete Old.occ_meta;
    const C0 = accCtx(Old, ADMIN_ME, "#/");
    page(C0, "#/");
    ok(!el(C0, "tlmeta").innerHTML, "旧快照缺 occ_meta 时 #tlmeta 应为空");
    ok(!el(C0, "tlbox").innerHTML.includes("data-est-kind="), "旧快照不得误标 est_kind");
    ok(!el(C0, "tlbox").innerHTML.includes("data-tl-gap="), "旧快照不得误标 par_limited");
    ok(!el(C0, "tlkey").innerHTML.includes("超预计") && !el(C0, "tlkey").innerHTML.includes("历史粗估") && !el(C0, "tlkey").innerHTML.includes("par 受限空卡"), "旧快照不得多出信任图例");
  });
  t("home", "#1624 总览页 occRows/occPoolRows 统一输出 TimelineTask 并保持布局与 P0 标记无回归", () => {
    const D0 = clone(OV);
    D0.occ["srv-a"] = [
      {p: "proj-a", n: "run_over", t0: D0.generated - 1800, t1: D0.generated + 1800, g: [0], st: "run", est_kind: "overrun"},
      {p: "proj-b", n: "cpu_rough", t0: D0.generated - 600, t1: D0.generated + 2400, g: [], st: "run", est_kind: "rough"},
    ];
    D0.occ_meta = {"srv-a": {plan_t: D0.generated - 300, gap: {kind: "par_limited", t0: D0.generated + 1800, t1: D0.generated + 5400, par: 1, cards: 2, idle: 1}}};
    const A = accCtx(D0, ADMIN_ME, "#/");
    page(A, "#/");
    const info = run(A, `(() => {
      const r = occRows(occOf("srv-a"), "srv-a");
      const pr = occPoolRows([{p: "proj-a", n: "pw_1", t0: D.generated + 600, t1: D.generated + 1800, g: [], st: "plan", pool_plan: true}], "pool-x");
      return {card0: r.card(0).xs[0], cpu0: r.cpu[0], pool0: pr.xs[0]};
    })()`);
    ok(info.card0.source === "occ" && info.card0.host === "srv-a" && info.card0.estKind === "overrun" && info.card0.estimatedEnd === D0.generated + 1800 && info.card0.actualEnd === null, `卡行任务应为规范 TimelineTask：${JSON.stringify(info.card0)}`);
    ok(info.cpu0.source === "occ" && info.cpu0.host === "srv-a" && info.cpu0.estKind === "rough" && info.cpu0.key.startsWith("cpu:srv-a\0"), `CPU 行任务应含稳定行键：${JSON.stringify(info.cpu0)}`);
    ok(info.pool0.source === "occ" && info.pool0.state === "pool_plan" && info.pool0.plannedStart === D0.generated + 600 && info.pool0.plannedEnd === D0.generated + 1800, `池待领行应为规范 TimelineTask：${JSON.stringify(info.pool0)}`);
    const tl = el(A, "tlbox").innerHTML;
    clean(tl, "总览 P2.1 时间线");
    has(tl, 'data-est-kind="overrun"', "overrun 渲染应无回归");
    has(tl, 'data-est-kind="rough"', "rough 渲染应无回归");
    has(tl, 'data-tl-gap="par_limited"', "par_limited 渲染应无回归");
  });
  t("home", "#1625 TimelineStore 分层增量复用、plan_version 原子替换、单次 GPU 索引与远景 12h+ 分级聚合", async () => {
    // 1) TimelineStore：已完成历史按稳定键/uid 增量复用对象引用、运行态独立刷新、GPU 1 未变行复用缓存
    const S1 = clone(OV);
    const t0 = S1.generated;
    S1.occ_days = 2; S1.occ_plan_until = t0 + 12 * H; S1.occ_plan_more = true; S1.occ_meta = {plan_version: "pv-1"};
    S1.occ = {
      "srv-a": [
        {uid: "hist-1", p: "proj-a", n: "done_u1", lane: "l1", t0: t0 - 7200, t1: t0 - 3600, g: [0], st: "done"},
        {uid: "run-1", p: "proj-a", n: "run_g0", lane: "l1", t0: t0 - 1200, t1: t0 + 1800, g: [0], st: "run"},
        {uid: "run-2", p: "proj-b", n: "run_g1", lane: "l2", t0: t0 - 900, t1: t0 + 2400, g: [1], st: "run"},
      ],
    };
    const C = accCtx(S1, ADMIN_ME, "#/");
    page(C, "#/");
    const reuse = run(C, `(() => {
      const hRef1 = occOf("srv-a").find(x => x.uid === "hist-1");
      const r1 = occRows(occOf("srv-a"), "srv-a");
      const g1Arr1 = r1.card(1).xs;
      const rev1 = TIMELINE_STORE.revision;
      // 模拟轮询：返回全新数组和对象，hist-1 与 run-2 不变，仅 run-1 更新 ETA
      const next = {
        ...D,
        occ: {
          "srv-a": [
            {uid: "hist-1", p: "proj-a", n: "done_u1", lane: "l1", t0: D.generated - 7200, t1: D.generated - 3600, g: [0], st: "done"},
            {uid: "run-1", p: "proj-a", n: "run_g0", lane: "l1", t0: D.generated - 1200, t1: D.generated + 2100, g: [0], st: "run"},
            {uid: "run-2", p: "proj-b", n: "run_g1", lane: "l2", t0: D.generated - 900, t1: D.generated + 2400, g: [1], st: "run"},
          ],
        },
      };
      D = next;
      const hRef2 = occOf("srv-a").find(x => x.uid === "hist-1");
      const run1 = occOf("srv-a").find(x => x.uid === "run-1");
      const r2 = occRows(occOf("srv-a"), "srv-a");
      const g1Arr2 = r2.card(1).xs;
      const prevVis = TIMELINE_STORE.visibilityVersion;
      ME = {...ME, name: "bob", admin: false, own: []};
      tlStoreSyncOwner();
      return {
        sameHist: hRef1 === hRef2,
        runUpdated: run1.t1 === D.generated + 2100,
        sameG1Row: g1Arr1 === g1Arr2,
        revBumped: TIMELINE_STORE.revision > rev1,
        visBumped: TIMELINE_STORE.visibilityVersion > prevVis,
        cleared: TIMELINE_STORE.history.byKey.size === 0,
      };
    })()`);
    ok(reuse.sameHist, "相同 uid 已完成历史应增量复用对象引用");
    ok(reuse.runUpdated, "运行中任务应随实时快照刷新");
    ok(reuse.sameG1Row, "未变化的 GPU 1 行应直接复用行缓存对象");
    ok(reuse.revBumped && reuse.visBumped && reuse.cleared, `revision 与切换用户 visibilityVersion 清理异常：${JSON.stringify(reuse)}`);

    // 2) plan_version 漂移禁止跨版本拼接并触发全量原子替换
    const CV = accCtx(clone(S1), ADMIN_ME, "#/");
    run(CV, `
      globalThis.__VCALLS = [];
      etagFetch = async url => {
        globalThis.__VCALLS.push(url);
        if (url.includes("plan_only=1&plan_from_h=12")) {
          return {notModified: false, body: {occ: {"srv-a": [{p: "proj-a", n: "v1_far", t0: D.generated + 14 * 3600, t1: D.generated + 16 * 3600, g: [0], st: "plan"}]}, occ_meta: {plan_version: "pv-1"}, generated: D.generated, plan_only: true, plan_from: D.generated + 12 * 3600, plan_until: D.generated + 36 * 3600, plan_more: true}};
        }
        if (url.includes("plan_only=1&plan_from_h=36")) {
          return {notModified: false, body: {occ: {"srv-a": [{p: "proj-a", n: "v2_only", t0: D.generated + 40 * 3600, t1: D.generated + 42 * 3600, g: [0], st: "plan"}]}, occ_meta: {plan_version: "pv-2"}, generated: D.generated, plan_only: true, plan_from: D.generated + 36 * 3600, plan_until: D.generated + 84 * 3600, plan_more: false}};
        }
        return {notModified: false, body: {occ: {"srv-a": [{p: "proj-a", n: "v2_full", t0: D.generated + 14 * 3600, t1: D.generated + 16 * 3600, g: [0], st: "plan"}]}, occ_meta: {plan_version: "pv-2"}, days: 2, generated: D.generated, plan_more: false}};
      };
    `);
    await run(CV, `loadOverviewOccPlan(36)`);
    ok(run(CV, `TIMELINE_STORE.forecast.planVersion === "pv-1" && occOf("srv-a").some(x => x.n === "v1_far")`), "pv-1 分段应正常载入");
    await run(CV, `loadOverviewOccPlan(84)`);
    const vRes = run(CV, `({
      calls: globalThis.__VCALLS,
      names: occOf("srv-a").map(x => x.n),
      pVer: TIMELINE_STORE.forecast.planVersion,
    })`);
    ok(vRes.calls.some(u => u.includes("days=2")) && vRes.pVer === "pv-2" && vRes.names.includes("v2_full") && !vRes.names.includes("v1_far"),
      `plan_version 漂移须整窗原子替换且禁混拼 pv-1/pv-2：${JSON.stringify(vRes)}`);

    // 3) 远景 > 12h 默认聚合与一键展开明细（复用含远景任务的 overview_timeline_trust）
    const T = clone(ctx.J("overview_timeline_trust.json"));
    const CF = accCtx(T, ADMIN_ME, "#/");
    page(CF, "#/");
    run(CF, `TL.cfg.set("tl", "week"); TL.v = null; drawTimeline();`);
    const ctlAgg = el(CF, "tlctl").innerHTML;
    const svgAgg = el(CF, "tlbox").innerHTML;
    const keyAgg = el(CF, "tlkey").innerHTML;
    has(ctlAgg, 'class="seg tl-far-seg"', "存在 >12h 预测时 #tlctl 应展示远景聚合切换分段");
    has(ctlAgg, 'data-tl-far-mode="agg"', "切换控件应含远景聚合项");
    has(ctlAgg, 'data-tl-far-mode="detail"', "切换控件应含展开明细项");
    has(svgAgg, 'data-tl-far="1"', "默认应将 >12h 未来预测渲染为远景聚合占位块");
    ok(!svgAgg.includes("far_alpha_1"), "默认聚合态不应把远景任务画成单条具体落卡");
    has(svgAgg, "data-tlks=", "多项目远景聚合块应带 data-tlks 支持图例聚焦");
    has(tips(svgAgg), "仅供参考", "远景聚合块悬停应包含不确定性提示");
    has(keyAgg, "远景聚合", "视野含远景聚合块时图例应出现「远景聚合」");
    // 切换展开明细后恢复逐条预测条
    clickOn(CF, "[data-tl-far-mode]", {tlFarMode: "detail"});
    const svgDet = el(CF, "tlbox").innerHTML;
    has(svgDet, "far_alpha_1", "切到展开明细后应恢复具体远景预测条");
    ok(!svgDet.includes('data-tl-far="1"'), "展开明细态不应再渲染远景聚合占位块");
    // 英文模式文案验证并切回聚合
    run(CF, `ME = {...ME, lang: "en", resolved_lang: "en"}; TL_FAR = "agg"; drawTimeline();`);
    has(el(CF, "tlctl").innerHTML, "Far grouped", "英文模式应显示 Far grouped");
    has(el(CF, "tlctl").innerHTML, "Show jobs", "英文模式应显示 Show jobs");
    // 无 >12h 预测时隐藏远景切换控件
    const TNoFar = clone(OV);
    TNoFar.occ = {"srv-a": [{p: "proj-a", n: "near_only", t0: TNoFar.generated + 600, t1: TNoFar.generated + 3600, g: [0], st: "plan"}]};
    const CN = accCtx(TNoFar, ADMIN_ME, "#/");
    page(CN, "#/");
    ok(!el(CN, "tlctl").innerHTML.includes("data-tl-far-mode"), "无 >12h 未来预测时不应展示远景切换控件");

    // R1 回归：6 条近景在跑任务跨过 +12h 并与远景聚合块重叠（触发 6 轨封顶）时，
    // 远景块不得硬压末轨覆盖在跑任务，而须进入统一 tl-more 溢出聚合且悬停双含
    const TC = clone(OV);
    const tcNow = TC.generated;
    TC.occ = {
      "srv-a": [
        ...Array.from({length: 6}, (_, i) => ({
          p: "proj-a", n: `near_cap_${i}`, lane: "l" + i,
          t0: tcNow - 1800 + i * 10, t1: tcNow + 15 * H, g: [0], st: "run",
        })),
        {p: "proj-b", n: "far_cap_1", lane: "lf", t0: tcNow + 13 * H, t1: tcNow + 14 * H, g: [0], st: "plan"},
      ],
    };
    const CC = accCtx(TC, ADMIN_ME, "#/");
    page(CC, "#/");
    run(CC, `TL.cfg.set("tl", "week"); TL.v = null; drawTimeline();`);
    const capSvg = el(CC, "tlbox").innerHTML;
    const capTip = tips(capSvg);
    ok(!capSvg.includes('data-tl-far="1"'), `6 轨封顶冲突时远景块不得单独覆盖末轨在跑任务：${capSvg.slice(0, 600)}`);
    has(capSvg, 'class="tl-more"', "6 轨封顶冲突时应与末轨近景任务走统一 tl-more 溢出聚合");
    has(capTip, "near_cap_5", "统一溢出聚合悬停应保留末轨近景在跑任务");
    has(capTip, "1 项 · 约 60 分钟", "统一溢出聚合悬停应保留远景聚合摘要");
    has(el(CC, "tlkey").innerHTML, "远景聚合", "溢出聚合包含远景块时图例仍应显示远景聚合");

    // R2 回归 1：st === "unknown" 及非运行/非预测历史记录须保留在 history 层且保持 actualEnd=t1
    const TU = clone(OV);
    TU.generated = 2000;
    TU.occ = {
      "srv-a": [
        {uid: "unk-1", p: "proj-a", n: "unk_job", lane: "l1", t0: 1000, t1: 1400, g: [0], st: "unknown"},
        {uid: "misc-1", p: "proj-a", n: "legacy_job", lane: "l1", t0: 1400, t1: 1600, g: [0], st: "timeout"},
      ],
    };
    const CU = accCtx(TU, ADMIN_ME, "#/");
    page(CU, "#/");
    const unkRes = run(CU, `(() => {
      const u1 = occOf("srv-a").find(x => x.uid === "unk-1");
      const m1 = occOf("srv-a").find(x => x.uid === "misc-1");
      const inHist = (TIMELINE_STORE.history.byHost["srv-a"] || []).map(x => x.uid);
      const task = occToTimelineTask(u1, {rowKey: "card:srv-a:0", host: "srv-a", generatedAt: D.generated});
      D = {...D, occ: {"srv-a": [
        {uid: "unk-1", p: "proj-a", n: "unk_job", lane: "l1", t0: 1000, t1: 1400, g: [0], st: "unknown"},
        {uid: "misc-1", p: "proj-a", n: "legacy_job", lane: "l1", t0: 1400, t1: 1600, g: [0], st: "timeout"},
      ]}};
      const u2 = occOf("srv-a").find(x => x.uid === "unk-1");
      return {inHist, hasU1: !!u1, hasM1: !!m1, sameRef: u1 === u2, actualEnd: task.actualEnd};
    })()`);
    ok(unkRes.hasU1 && unkRes.hasM1 && unkRes.inHist.includes("unk-1") && unkRes.inHist.includes("misc-1")
      && unkRes.sameRef && unkRes.actualEnd === 1400,
    `unknown 与非运行/非预测历史记录须完整保留并复用且 actualEnd=t1：${JSON.stringify(unkRes)}`);

    // R2 回归 2：无 t1 的运行项随 now 从 1000→1100 增长时不得复用旧分道缓存，须携 prevTracks 重排为 2 轨
    const TO = clone(OV);
    TO.generated = 1000;
    TO.occ = {
      "srv-a": [
        {uid: "open-r", p: "proj-a", n: "open_r", lane: "l1", t0: 900, g: [0], st: "run"},
        {uid: "next-p", p: "proj-a", n: "next_p", lane: "l2", t0: 1050, t1: 1300, g: [0], st: "plan"},
      ],
    };
    const CO = accCtx(TO, ADMIN_ME, "#/");
    page(CO, "#/");
    const growRes = run(CO, `(() => {
      const r1 = occRows(occOf("srv-a"), "srv-a").card(0);
      const t1 = r1.xs.map(x => [x.id, x.k]);
      D = {...D, generated: 1100};
      const r2 = occRows(occOf("srv-a"), "srv-a").card(0);
      const t2 = r2.xs.map(x => [x.id, x.k]);
      return {n1: r1.lay.n, n2: r2.lay.n, t1, t2};
    })()`);
    ok(growRes.n1 === 1 && growRes.n2 === 2
      && growRes.t2.find(([id]) => id === "open_r")?.[1] === 0
      && growRes.t2.find(([id]) => id === "next_p")?.[1] === 1,
    `无 t1 运行项随 now 1000→1100 增长须携 prevTracks 重排为 2 轨：${JSON.stringify(growRes)}`);
  });
  t("home", "#1938 单轮 render 仅计算 1 次 homeKpiData 且快照/语言/ACC.me 变更立即失效", () => {
    const countOn = hash => {
      const O = accCtx(OV, ADMIN_ME, hash);
      run(O, "render(true)");
      return run(O, `(() => {
        let c = 0;
        const orig = homeKpiData;
        homeKpiData = () => { c++; return orig(); };
        render(false);
        const view = document.getElementById("view").innerHTML;
        const drwp = DKEY ? document.getElementById("drwp").innerHTML : "";
        homeKpiData = orig;
        const directDrw = route().drw?.k === "kpi" ? homeKpiDrawer(route().drw.id) : "";
        return {c, view, drwp, directDrw};
      })()`);
    };
    const homeR = countOn("#/");
    ok(homeR.c === 1, `#/ 单轮 render 应调 1 次 homeKpiData，实际 ${homeR.c}`);
    for (const h of ["#/kpi/compute", "#/kpi/work", "#/kpi/lease", "#/kpi/alerts"]) {
      const r = countOn(h);
      ok(r.c === 1, `${h} 单轮 render 应仅调 1 次 homeKpiData，实际 ${r.c}`);
      ok(r.drwp === r.directDrw, `${h} 复用缓存后抽屉 DOM 应与直调 homeKpiDrawer 100% 一致`);
    }
    const hostsR = countOn("#/hosts");
    ok(hostsR.c === 0, `#/hosts 无 KPI 抽屉时不应调 homeKpiData，实际 ${hostsR.c}`);

    // 校验缓存失效：快照、语言或 ACC.me 引用变化后必须重算，绝不残留脏缓存
    const M = accCtx(OV, ADMIN_ME, "#/kpi/compute");
    const inv = run(M, `(() => {
      let c = 0;
      const orig = homeKpiData;
      homeKpiData = () => { c++; return orig(); };
      const get = createHomeKpiMemo();
      const k1 = get();
      const k2 = get();
      D = {...D, generated: D.generated + 10};
      const k3 = get();
      const prevAcc = ACC.me;
      ACC.me = {...(ACC.me || {}), name: "other"};
      const k4 = get();
      ACC.me = prevAcc;
      const prevLang = typeof langResolved === "function" ? langResolved() : "";
      if (typeof setLangPref === "function") setLangPref(prevLang === "en" ? "zh-CN" : "en");
      const cBeforeLang = c;
      const k5 = get();
      const langRecomputed = c === cBeforeLang + 1;
      homeKpiData = orig;
      if (typeof setLangPref === "function") setLangPref(prevLang);
      return {cBeforeLang, langRecomputed, sameRef: k1 === k2, afterSnap: k3 !== k2, afterAcc: k4 !== k3, afterLang: k5 !== k4, nowDiff: k3.now === k1.now + 10};
    })()`);
    ok(inv.sameRef && inv.afterSnap && inv.afterAcc && inv.afterLang && inv.nowDiff && inv.langRecomputed && inv.cBeforeLang >= 3,
      `createHomeKpiMemo 必须同轮复用并在 D/ACC.me/语言变化时立即重算：${JSON.stringify(inv)}`);

    // 无效 KPI 抽屉重定向回首页：单轮链仅算 1 次
    const badR = countOn("#/kpi/not-exists");
    ok(badR.c === 1, `#/kpi/not-exists 重定向回首页应复用同轮结果，实际 ${badR.c}`);
  });
};
