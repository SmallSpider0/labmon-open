// 项目页主视图（project）、大量并行紧凑视图（compact）、收起行小方块（gsq）及项目页恶意/缺省快照检查。
"use strict";

// 模块内共享的默认项目页渲染上下文（由 registerProjectOverview 首条用例初始化并挂到 ctx.P）
let P;
const depOf = html => [...html.matchAll(/<g class="dl([^"]*)" data-a="([^"]*)" data-b="([^"]*)"/g)].map(m => [m[2], m[3], m[1].trim().split(" ").filter(Boolean)]);
const cardOf = (h, hd) => h.split('<div class="card"').find(x => x.includes(`<span class="hd">${hd}</span>`)) || "";
const sqOf = h => { const f = cardOf(h, "计划项").split('<details class="gdone"')[1] || "", [sm, list] = f.split("</summary>");
  return {sm, list, ids: [...sm.matchAll(/data-gsq="([^"]*)"/g)].map(m => m[1]), rows: [...list.matchAll(/data-gid="([^"]*)"/g)].map(m => m[1])}; };
const finOf = (snap, g) => Math.max(0, ...snap.jobs.filter(j => j.group === g.id).map(j => j.end_ts || 0));

function registerProjectOverview(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "正常快照渲染不报错、不漏 NaN/undefined，各块都在", () => {
    P = ctx.P = pjCtx(PJ, EVN); const h = app(P); clean(h, "项目页");
    for (const s of ["全部完成", "车道 1", "车道 2", "借 OWNER", "任务明细（12）", "alpha_*", "评估", "投稿截止", "<svg"]) has(h, s);
    has(h, "车道 2 还有 2 个任务不会在这台放行");                          // collect 的 host_cut 告警照常列在告警栏
    // 告警给谁看（#142）：红框与条数只算给用户的（host_cut 两边都要，列给用户的那句）；失败、空转、调 par 提示只给实验会话，
    // 收在红框下面默认折叠的「给实验会话的提示」里，不算告警数
    const box = h.slice(h.indexOf('<div class="alerts">'), h.indexOf("</div></div>", h.indexOf('<div class="alerts">')));
    has(box, "由实验会话换到别的在用主机", "红框里是给用户的那句（late_say）"); ok(!box.includes("labmon worker add"), "红框里不该有给会话的命令：" + box);
    for (const s of ["alpha_probe_s9", "GPU 利用率已 15 分钟", "并行窗口已占满"]) ok(!box.includes(s), "只给实验会话的进了红框：" + s);
    has(h, "⚠ 1 条告警", "告警数不算只给实验会话的");
    const ag = h.slice(h.indexOf('<details class="agal'), h.indexOf("</details>", h.indexOf('<details class="agal')));
    has(ag, "给实验会话的提示 3 条"); ok(!/<details class="agal[^>]*\bopen\b/.test(ag), "给实验会话的提示该默认折叠");
    for (const s of ["labmon queue retry srv-a jobs.txt --project proj-a --job alpha_probe_s9", "GPU 利用率已 15 分钟",
                     "labmon queue par srv-a jobs.txt 4 --project proj-a --root /data/a"]) has(ag, s, "折叠里该有：" + s);   // 调 par 提示（#671 PR3）
    ok(!ag.includes("不会在这台放行"), "两边都要的不该再进折叠");
    run(P, 'SS.set("agal", true); render()'); ok(/<details class="agal[^>]*\bopen\b/.test(app(P)), "展开过的重画后照旧展开");
    run(P, 'SS.set("agal", false); render()');
    ok(!h.includes("⇄"), "挪法图标已删（#671 PR4b）");
  });
  t("project", "未挂会话温和灰标与升级告警（#1146）：正常在跑仅灰标不报红，跑完或异常未送达时进红框并隐藏灰标", () => {
    const Q0 = pjCtx({...PJ, alerts: PJ.alerts.filter(a => a.to === "agent"), wait_gone_since: NOW - 1800}, EVN), h0 = app(Q0); clean(h0, "项目页无告警灰标");
    has(h0, "✓ 无告警"); has(h0, '<span class="badge b-mute"'); has(h0, ">未挂会话</span>");
    has(tips(h0), "实验正常跑时不报警，若跑完或出异常会立即推送提醒");
    ok(!h0.includes('<div class="alerts">'), "正常在跑无异常不该出红框告警");
    const nwPage = "实验已跑完，但当前未挂 labmon wait，AI 会话未收到，请回会话查看或续跑";
    const Q1 = pjCtx({...PJ, wait_gone_since: NOW - 1800, alerts: [...PJ.alerts, {key: "no_work:1793600000", to: "both", msg: "项目跑空了", page: nwPage}]}, EVN), h1 = app(Q1); clean(h1, "项目页升级告警");
    const box = h1.slice(h1.indexOf('<div class="alerts">'), h1.indexOf("</div></div>", h1.indexOf('<div class="alerts">')));
    has(box, nwPage); has(h1, "⚠ 2 条告警"); ok(!h1.includes(">未挂会话</span>"), "已有红框告警时隐藏冗余未挂会话灰标");
    const ag = h1.slice(h1.indexOf('<details class="agal'), h1.indexOf("</details>", h1.indexOf('<details class="agal')));
    ok(!ag.includes("项目跑空了"), "升级为 both 的告警不该重复进给会话折叠");
  });
  ta("project", "完工提醒「我知道了」按钮双语、权限显隐与点击请求（#1526）", async () => {
    const nwPage = "实验已跑完，但当前未挂 labmon wait，AI 会话未收到，请回会话查看或续跑";
    const nwKey = "no_work:1793600000";
    const snap = {
      ...PJ,
      alerts: [
        {key: nwKey, to: "both", msg: "项目跑空了", page: nwPage, wait_escalated: true},
        {key: "no_work:1793500000", to: "both", msg: "旧跑空未升级", page: "未升级跑空"},
        {key: "disk:proj-a", to: "both", msg: "磁盘告警", page: "磁盘告警", wait_escalated: true},
      ],
    };
    const Qadm = mkCtx(pgSrc, snap, {filename: "page.js", path: "/p/proj-a/", me: {...ADMIN_ME, own: [], lang: "zh-CN", resolved_lang: "zh-CN"}});
    Qadm.EV0 = EVN; run(Qadm, "EV = EV0; render();");
    const hZh = app(Qadm);
    ok((hZh.match(/data-ack-nw="1"/g) || []).length === 1, "仅已升级 no_work:* 告警渲染「我知道了」按钮");
    has(hZh, `data-pid="proj-a" data-key="${nwKey}">我知道了</button>`);
    run(Qadm, 'ME.lang = "en"; ME.resolved_lang = "en"; rerender();');
    has(app(Qadm), `data-pid="proj-a" data-key="${nwKey}">Got it</button>`);
    run(Qadm, 'ME = {name: "bob", admin: false, write: true, own: ["proj-b"], lang: "zh-CN", resolved_lang: "zh-CN"}; rerender();');
    ok(!app(Qadm).includes("data-ack-nw"), "非项目主人隐藏「我知道了」按钮");
    const Qoff = mkCtx(pgSrc, snap, {filename: "page.js", protocol: "file:", path: "/p/proj-a/", me: {...ADMIN_ME, own: []}});
    Qoff.EV0 = EVN; run(Qoff, "EV = EV0; render();");
    ok(!app(Qoff).includes("data-ack-nw"), "离线预览隐藏「我知道了」按钮");
    run(Qadm, 'ME = {name: "amy", admin: false, write: true, own: ["proj-a"], lang: "zh-CN", resolved_lang: "zh-CN"}; ACK_CALLS = []; fetch = async (u, o) => { ACK_CALLS.push([u, o.method, o.headers, JSON.parse(o.body)]); return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({ok: true, key: "no_work:1793600000"})}; }; rerender();');
    const btn = {dataset: {ackNw: "1", pid: "proj-a", key: nwKey}, disabled: false, tagName: "BUTTON", matches: q => q === "[data-ack-nw]", closest: q => q.includes("[data-ack-nw]") ? btn : null};
    fire(Qadm, "click", btn);
    await new Promise(r => setTimeout(r, 10));
    const calls = run(Qadm, "ACK_CALLS");
    ok(calls.length >= 1 && calls[0][0] === "../../api/project/proj-a/ack-no-work" && calls[0][1] === "POST"
      && calls[0][2]["Content-Type"] === "application/json" && calls[0][3].key === nwKey, "点击应带 JSON key POST ../../api/project/proj-a/ack-no-work：" + JSON.stringify(calls));
    ok(!app(Qadm).includes(nwPage) && !app(Qadm).includes("data-ack-nw"), "成功后应乐观移除对应 no_work 告警");
    has(app(Qadm), "未升级跑空");
  });
  t("project", "GPU 利用率（#51/#259/#665）：大字是近 10 分钟的吃满程度（保活按 0），≥ 4 卡走多机摘要模式、≤ 3 卡逐卡显示；没有 worker 数据的卡退回探针此刻值", () => {
    const h = app(P), i0 = h.lastIndexOf('<div class="kpi"', h.indexOf("GPU 利用率 · ")), kpi = h.slice(i0, h.indexOf('<div class="kpi"', i0 + 1));
    has(kpi, "GPU 利用率 · 4 卡 · 整机"); has(kpi, '65<small>% 近 10 分钟 平均');               // (88.4 + 0 + 90 + 80) / 4：srv-b 没有 busy，按探针此刻值逐卡补进平均（#54 审查）
    has(kpi, 'class="ch-band"', "≥ 4 卡应画包络带");
    has(kpi, "高 借 OWNER 90% · 低 srv-a·1 0%"); has(kpi, "本项目近 24 小时 63%");
    const tt = tips(kpi); has(tt, "近 10 分钟平均 65%"); has(tt, "其中 1 张卡没有 worker 数据"); has(tt, "保活按 0 算"); has(tt, "14.5 卡·时，平均把所用的卡用到 63%"); has(tt, "点击查看完整明细");
    run(P, 'openKpi("gpu")');
    const gMod = el(P, "kpi-modal-bd").innerHTML;
    has(gMod, 'class="kpop-ov"'); has(gMod, 'style="height:56px"');
    has(gMod, "1 卡仅保活"); has(gMod, "本项目近 24 小时 63%"); has(gMod, "1 卡无 worker");
    has(gMod, "只有保活（顶到 99%）"); has(gMod, "GPU0"); has(gMod, "88%"); has(gMod, "近 10 分钟"); has(gMod, "90%"); has(gMod, "80%");
    has(tips(el(P, "kpi-modal-help").innerHTML), "保活按 0 算");
    run(P, "closeKpi()");
    // ≤ 3 卡保持逐卡展示
    const P3 = pjCtx({...PJ, hosts: PJ.hosts.filter(x => x.id !== "srv-h")}, EVN), h3 = app(P3);
    const k3 = h3.slice(h3.lastIndexOf('<div class="kpi"', h3.indexOf("GPU 利用率 · ")), h3.indexOf('<div class="kpi"', h3.lastIndexOf('<div class="kpi"', h3.indexOf("GPU 利用率 · ")) + 1));
    has(k3, "srv-a·0 88%"); has(k3, "srv-a·1 0%"); has(k3, "借 OWNER 90%"); ok(!k3.includes('class="ch-band"'), "≤ 3 卡不画包络带");
    has(h, '44%<span class="mut" style="font-weight:400"> 近 10 分钟</span>');                   // 主机小图
    // 大字是近 10 分钟（#665）；近 1 小时只进悬停，不满 1 小时写实际多久；worker 不满 10 分钟时大字写实际多久、悬停不另写 1 小时
    const u20 = run(P, "utilText({now: 0, m10: 0, h1: 4.2, cov: 1200, ka: 99})");
    ok(u20.span === "近 10 分钟" && u20.big === "0%" && u20.tip.includes("近 20 分钟 4%"), "起满 10 分钟：大字近 10 分钟，近 1 小时按实际多久进悬停：" + JSON.stringify(u20));
    has(u20.sub, "只有保活（顶到 99%）"); ok(!u20.sub.includes("4%"), "近 1 小时不进小字");
    const u5 = run(P, "utilText({now: 50, m10: 40, h1: 40, cov: 300})");
    ok(u5.span === "近 5 分钟" && u5.big === "40%" && !u5.tip.includes("近 5 分钟 40%\n近 5 分钟"), "worker 刚起不满 10 分钟该写实际多久：" + JSON.stringify(u5));
    const uh = run(P, "utilText({now: 50, m10: null, h1: 30, cov: 3600})");
    ok(uh.span === "近 1 小时" && uh.big === "30%", "近 10 分钟样本不够时退回近 1 小时：" + JSON.stringify(uh));
    const raw = run(P, "utilText(null, 55)"); ok(raw.span === "此刻" && raw.big === "55%" && raw.tip.includes("含保活"), "没有 worker 数据该退回探针此刻值并写明");
    // 多卡里有卡没有 worker 数据（#54 审查）：那张按探针此刻值算进平均，悬停写明，不把部分卡当整机
    const mix = run(P, "utilText(utilAvg([{now: 0, m10: 0, h1: 0, cov: 3600}, null], [0, 100]))");
    ok(mix.big === "50%" && mix.tip.includes("1 张卡没有 worker 数据"), "混合时该逐卡回退：" + JSON.stringify(mix));
    ok(run(P, "utilText(utilAvg([null], [40])).span") === "此刻", "全是探针值时按此刻写");
    ok(run(P, "utilText(utilAvg([{now: 30, m10: null, h1: null, cov: 20}]))").span === "此刻", "样本不够时不该冒充 10 分钟平均");
    ok(run(P, "utilText(null).big") === "—" && run(P, "utilMine(null)") === null, "没有数据该是空");
    // 本项目刚跑完、卡此刻空着（近 10 分钟平均还高）：不该说是别的项目在用（#54 审查：按此刻值判）
    const Q = pjCtx({...PJ, jobs: PJ.jobs.filter(j => j.status !== "running"), hosts: PJ.hosts.map(x => ({...x, gpus: (x.gpus || []).map(g => ({...g, util: 0})),
      busy: (x.busy || []).map(b => ({...b, now: 0, m10: 70, h1: 70}))}))}, EVN);
    ok(!app(Q).includes("是别的项目或进程在用"), "历史平均高、此刻空着也说别的项目在用");
    run(Q, "D.hosts[1].gpus[0].util = 60; render()"); has(app(Q), "是别的项目或进程在用");
    // 时间线主机行的浅底、利用率小图按 history 的 busy：前一半旧行没有 busy，不画
    ok(run(P, "HIST('srv-a').filter(r => r.busy).length") === 72, "history 的 busy 行数不对");
  });
  t("project", "单独打开的项目页顶栏有「管理」，链到工作台的管理抽屉；嵌在工作台里、file:// 打开时没有（#113）", () => {
    const top = app(P).split('class="project-feedback"')[0];
    has(top, `href="../../#/p/${PJ.id}/manage"`, "单独的项目页（看板服务上）");
    const E = mkCtx(pgSrc, PJ, {filename: "page.js", embed: true}); E.EVD = EVN; run(E, "EV = EVD; render()");
    ok(!app(E).includes("/manage"), "嵌在工作台里不该再有（工作台顶栏有）");
    const F = mkCtx(pgSrc, PJ, {filename: "page.js", protocol: "file:"}); F.EVD = EVN; run(F, "EV = EVD; render()");
    ok(!app(F).includes("/manage"), "file:// 打开的离线页不该有");
  });
  t("project", "顶栏“N 分钟未更新”按快照的 thresholds.stale_s 标红，与 labmon wait 的 collector_stale 同一门槛（#141）", () => {
    const top = ago => { const C = mkCtx(pgSrc, {...PJ, generated: NOW - ago}, {filename: "page.js"}); C.EVD = EVN; run(C, "EV = EVD; render()"); const h = app(C); return h.split('class="project-feedback"')[0]; };
    ok(PJ.thresholds.stale_s === 420, JSON.stringify(PJ.thresholds));
    ok(!top(6 * 60).includes("未更新"), "过了 stale_min（5 分钟）、没到实际门槛（7 分钟）不该标");
    has(top(8 * 60), "（8 分钟未更新）");
  });
  t("project", "容量一律 GiB（快照里挂载点的 *_gb 就是 GiB）；本机那一列去掉了（#164）", () => {
    const h = app(P), t2 = text(h);
    ok(!t2.includes("内存空闲"), "本机内存空闲还在");
    ok(!/\bGB\b/.test(t2), "正文里还有 GB：" + (/.{40}\bGB\b.{20}/.exec(t2) || [])[0]);
    ok(!t2.includes("内存空闲") && !t2.includes("交换 "), "项目页还有「本机」一栏");
    has(h, "余 787.6 GiB", "挂载点");
  });
  t("project", "KPI「全部完成」取快照的 all_done_ts，距里程碑的余量", () => {
    const h = app(P), end = run(P, `ts(${NOW + 7 * H})`);
    has(h, `<div class="v">${end}</div>`); has(h, `距投稿截止余 ${run(P, `dur(${3 * 86400 - 7 * H})`)}`);
    has(h, "1 条车道暂停，未计入");
  });
  t("project", "任务明细（全部）：预计时长、已用 / 实际、开始与结束按 tsNear", () => {
    run(P, 'SS.set("jobsOpen", true); LS.get = (k, d) => k === "filter" ? "all" : d; render()'); const h = app(P); clean(h, "任务明细");
    has(h, `<td class="r" data-label="已用/实际">${run(P, "dur(28.5 * 60)")}</td>`, "实际");
    has(h, `<td class="r hide-sm">${run(P, `tsNear(${NOW - 5 * H})`)}</td><td class="r" data-label="结束/预计">${run(P, `tsNear(${NOW - 4.5 * H})`)}</td>`, "开始 / 结束");
    has(h, `<td class="r" data-label="已用/实际">${run(P, "dur(120 * 60)")}</td>`, "已用"); has(h, `清单估时 ${run(P, "dur(300 * 60)")}，预计按同 tag alpha-train 近 11 个`, "估时提示");
    has(h, "被终止"); has(h, "暂停中");
    has(h, `<td class="r" data-label="预计">—</td>`, "没有估时");
  });
}

function registerProjectDetails(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "任务明细计划项筛选条：≤5 个使用 .gfilt 标签组保留色点，>5 个自动切换为单层自绘筛选菜单并带搜索/转义（#337/#1110/#1162）", () => {
    ok(/\.gfilt\s*\{[^}]*flex-wrap:\s*wrap[^}]*max-width:\s*100%/s.test(pgHtml), "page.html 应定义可换行的 .gfilt 样式");
    ok(/\.gfilt\s+button\s*\{[^}]*max-width:\s*100%[^}]*overflow-wrap:\s*anywhere/s.test(pgHtml), ".gfilt button 应限制最大宽度并允许超长词断行");
    // 1. ≤5 个计划项仍使用 .gfilt 标签按钮组与色点
    const S5 = JSON.parse(JSON.stringify(PJ));
    S5.groups = Array.from({length: 4}, (_, i) => ({
      id: `g_${i}_`, label: `计划项 ${i + 1}`, color: i % 2 ? "#2f6fdd" : "#1D9E75", total: 1, done: 0, running: 0, failed: 0, queued: 1, ratios: [],
    }));
    S5.jobs = S5.groups.map((g, i) => ({id: `j_${i}`, est_min: 10, status: "queued", lane: S5.lanes[0].id, hold: false, group: g.id, dur_min: 10}));
    const A5 = pjCtx(S5, EVN);
    run(A5, 'SS.set("jobsOpen", true); render()');
    const h5 = app(A5);
    has(h5, '<div class="gfilt">', "≤5 个计划项应使用 .gfilt 按钮组");
    has(h5, '<span class="dot" style="background:#2f6fdd"></span>', "按钮组应保留色点");
    // 点击 groupsCard 里的计划项行可直接筛选下方任务明细（#1110：含失败任务识别，且全已完成计划项临时展示不覆盖持久化「未完成」偏好）
    has(h5, 'data-gid="g_1_"', "各组进度行应支持点击筛选");
    const growEl = {dataset: {gid: "g_1_"}, matches: s => s.includes("[data-gid]"), closest(s) { return s.includes("[data-gid]") ? this : null; }};
    fire(A5, "click", growEl);
    ok(run(A5, 'LS.get("gfilter", "")') === "g_1_", "点击计划项行应写入 gfilter");
    has(el(A5, "jdet-body").innerHTML, 'id="job-j_1"', "点击计划项行应筛选出对应任务");
    ok(!el(A5, "jdet-body").innerHTML.includes('id="job-j_0"'), "其他计划项任务应被筛掉");
    // P2 回归：只有失败任务的计划项停留在「未完成」并列出失败任务；全已完成的计划项仅临时展开且取消筛选后自动恢复「未完成」偏好
    const SF = JSON.parse(JSON.stringify(S5));
    SF.groups[2] = {id: "g_fail_", label: "仅失败组", color: "#e5534b", total: 1, done: 0, running: 0, failed: 1, queued: 0, ratios: []};
    SF.groups[3] = {id: "g_done_", label: "全完成组", color: "#1D9E75", total: 1, done: 1, running: 0, failed: 0, queued: 0, ratios: []};
    SF.jobs[2] = {id: "j_fail", est_min: 10, status: "failed", lane: SF.lanes[0].id, hold: false, group: "g_fail_", dur_min: 10};
    SF.jobs[3] = {id: "j_done", est_min: 10, status: "done", lane: SF.lanes[0].id, hold: false, group: "g_done_", dur_min: 10};
    const AF = pjCtx(SF, EVN);
    run(AF, 'LS.set("filter", "open"); SS.set("jobsOpen", true); render()');
    fire(AF, "click", {dataset: {gid: "g_fail_"}, matches: s => s.includes("[data-gid]"), closest(s) { return s.includes("[data-gid]") ? this : null; }});
    ok(run(AF, 'LS.get("filter", "open") === "open" && GF_AUTO_ALL === false'), "仅有失败任务的计划项应留在未完成筛选");
    has(el(AF, "jdet-body").innerHTML, 'id="job-j_fail"', "未完成筛选下应展示失败任务");
    fire(AF, "click", {dataset: {gid: "g_done_"}, matches: s => s.includes("[data-gid]"), closest(s) { return s.includes("[data-gid]") ? this : null; }});
    ok(run(AF, 'LS.get("filter", "open") === "open" && GF_AUTO_ALL === true'), "全已完成计划项应仅临时放开展示，不永久覆写持久化偏好");
    has(el(AF, "jdet-body").innerHTML, 'id="job-j_done"', "全已完成计划项应临时列出已完成任务");
    fire(AF, "click", {dataset: {gid: "g_done_"}, matches: s => s.includes("[data-gid]"), closest(s) { return s.includes("[data-gid]") ? this : null; }});
    ok(run(AF, 'LS.get("gfilter", "") === "" && LS.get("filter", "open") === "open" && GF_AUTO_ALL === false'), "再次点击取消计划项筛选后应恢复未完成偏好");
    ok(!el(AF, "jdet-body").innerHTML.includes('id="job-j_done"'), "恢复未完成偏好后不再列出已完成任务");

    // 2. >5 个计划项自动改为单层自绘筛选菜单（无原生 <select>，>8 项带搜索框并转义标签）
    const M = JSON.parse(JSON.stringify(PJ));
    M.groups = Array.from({length: 24}, (_, i) => ({
      id: `plan_${i}_`, label: i === 23 ? `超长计划项<tag>&"${"x".repeat(40)}` : `计划项 ${i + 1}`,
      color: i % 2 ? "#2f6fdd" : "#1D9E75", total: 1, done: 0, running: 0, failed: 0, queued: 1, ratios: [],
    }));
    M.jobs = M.groups.map((g, i) => ({
      id: `job_${i}`, est_min: 10, status: "queued", lane: M.lanes[0].id, hold: false, group: g.id, dur_min: 10,
    }));
    const A = pjCtx(M, EVN);
    run(A, 'SS.set("jobsOpen", true); render()');
    const h = app(A); clean(h, "多计划项任务明细");
    has(h, 'data-fmenu="gfilt"', ">5 个计划项筛选条应自动切换为自绘筛选菜单");
    ok(!h.includes("<select"), "任务明细计划项筛选不应使用原生 <select>");
    // 展开菜单检查全部计划项、搜索框与转义
    const gBtn = {dataset: {fmenu: "gfilt"}, disabled: false, closest(s) { return s.includes("[data-fmenu]") || s === ".fmw" ? this : null; }};
    fire(A, "click", gBtn);
    const bar = el(A, "jdet-gfilt").innerHTML;
    clean(bar, "多计划项筛选展开");
    has(bar, 'data-fmq="gfilt"', ">8 个计划项应带即时搜索框");
    has(bar, 'aria-selected="true" data-fmopt="gfilt" data-fmval=""', "默认选中全部计划项");
    const opts = [...bar.matchAll(/data-fmopt="gfilt" data-fmval="([^"]*)"/g)].map(m => m[1]);
    ok(opts.length === 25, `应有 1 个全部 + 24 个计划项选项，实际 ${opts.length}`);
    has(bar, "超长计划项&lt;tag&gt;&amp;&quot;", "计划项标签应经 esc() 转义");
    ok(!bar.includes("<tag>"), "不能出现未转义标签");
    // 点击浮层选项筛选某个计划项（#519：走 patchJobDetails 局部刷新 #jdet-body，不整页 rerender）
    const opt5 = {dataset: {fmopt: "gfilt", fmval: "plan_5_"}, disabled: false, closest(s) { return s.includes("[data-fmopt]") || s === ".fmw" ? this : null; }};
    fire(A, "click", opt5);
    const body2 = el(A, "jdet-body").innerHTML; clean(body2, "筛选单计划项");
    ok(run(A, 'LS.get("gfilter", "")') === "plan_5_", "选择后应保存所选计划项筛选");
    has(body2, 'id="job-job_5"', "应保留所选计划项的任务");
    ok(!body2.includes('id="job-job_0"'), "其他计划项任务应被筛掉");
    // 切回全部计划项
    const optAll = {dataset: {fmopt: "gfilt", fmval: ""}, disabled: false, closest(s) { return s.includes("[data-fmopt]") || s === ".fmw" ? this : null; }};
    fire(A, "click", optAll);
    const body3 = el(A, "jdet-body").innerHTML;
    ok(run(A, 'LS.get("gfilter", "")') === "", "切回后应清空计划项筛选");
    has(body3, 'id="job-job_0"', "恢复后应显示全部计划项任务");
    // 独立页返回链接对齐为 ← 总览
    has(h, "← 总览", "独立项目页返回链接应统一为 ← 总览");
    ok(!h.includes("← 全局调度"), "不应再残留旧文案 ← 全局调度");
  });
  t("project", "已跑完的无编号车道（done_lane，#164）：KPI 标注已跑完数量、时间线默认折起可展开、任务明细折进 dlane-more", () => {
    const N = JSON.parse(JSON.stringify(PJ));
    N.lanes.push({id: "done/jobs/d.txt", label: "已跑完", host: "srv-a", type: "gpu_queue", stale: false, root: "/data/me/proj-a/done",
      queue: "jobs/d.txt", alive: false, managed: true, total: 2, done: 2, failed: 0, unfinished: 0, done_lane: true});
    N.jobs.push({id: "done_j1", est_min: 10, status: "done", start_ts: NOW - 2 * H, end_ts: NOW - 1.5 * H, lane: "done/jobs/d.txt", hold: false, group: "alpha_", dur_min: 10, actual_min: 30},
      {id: "done_j2", est_min: 10, status: "done", start_ts: NOW - 1.5 * H, end_ts: NOW - H, lane: "done/jobs/d.txt", hold: false, group: "alpha_", dur_min: 10, actual_min: 30});
    const A = pjCtx(N, EVN);
    run(A, 'SS.set("jobsOpen", true); LS.set("filter", "all"); render()');
    const h = app(A);
    has(h, "· 1 已跑完", "KPI 标出已跑完车道数");
    has(h, 'class="dlane-more"', "任务明细折起已跑完车道");
    has(h, "另有 1 条已跑完的车道（2 个任务）", "明细折叠汇总");
    run(A, "drawTimeline()");
    const tl1 = el(A, "tlbox").innerHTML;
    ok(!tl1.includes("done_j1"), "有未完成车道时时间线默认折起 done_lane");
    has(tl1, "另有 1 条已跑完的车道，显示", "时间线展开提示");
    run(A, 'LS.set("tlall", true); drawTimeline()');
    const tl2 = el(A, "tlbox").innerHTML;
    has(tl2, "done_j1", "点展开后显示已跑完车道");
    has(tl2, "收起已跑完与这段时间没有任务的车道", "展开后收起文案");
    // 第四轮主审意见 #2：点击时间线里的已跑完任务条时，必须同时展开外层 details.dlane-more，不能让目标行仍藏在折叠里
    run(A, 'LS.set("filter", "open"); render()');
    const jrect = {dataset: {id: "done_j1"}, matches: s => s.includes("rect.j"), closest(s) { return s.includes("rect.j") ? this : null; }};
    fire(A, "click", jrect);
    has(app(A), '<details class="dlane-more" open', "点击已跑完任务条应展开外层 dlane-more");
  });
  // 时间线上的依赖连线（depLines）：[[等的, 等它的, 类名]]
}

function registerProjectDepLines(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "依赖：时间线从本项目等的任务结束连一条线到它开始，悬停写等谁（别的项目的只写在悬停里），图例有依赖", () => {
    const A = pjCtx(PJ, EVN); app(A); run(A, "drawTimeline()");
    const tl = el(A, "tlbox").innerHTML, ds = depOf(tl);
    ok(ds.length === 1 && ds[0][0] === "alpha_train_s1" && ds[0][1] === "alpha_train_s3", `依赖连线应只有 1 条（alpha_train_s1 → alpha_train_s3），实际 ${JSON.stringify(ds)}`);
    ok(!ds[0][2].includes("k"), "同一车道上的依赖平时不该画（清单顺序已说明先后）");
    ok(tl.indexOf('<g class="dl') < tl.indexOf('class="j"'), "连线要压在任务条下面");
    has(tips(tl), "等 alpha_train_s1、proj-b 的 beta_eval_s7 跑完才开始", "任务条悬停");
    has(el(A, "tlkey").innerHTML, "依赖（after=）", "图例");
    // 前置都已满足（worker 不带 wait，#587）：连线照画，悬停与任务明细不写“等”
    const M = JSON.parse(JSON.stringify(PJ)); M.jobs.forEach(j => { delete j.wait; delete j.after; });
    const C = pjCtx(M, EVN); app(C); run(C, "drawTimeline()");
    const tc = el(C, "tlbox").innerHTML;
    ok(depOf(tc).length === 1, "前置满足后依赖连线照画");
    ok(!tips(tc).includes("跑完才开始"), "前置都满足了悬停不该再写等谁"); has(tips(tc), "依赖 alpha_train_s1、proj-b 的 beta_eval_s7", "悬停改写依赖谁");
    const jd = run(C, `jobOutCell(D.jobs.find(j => j.id === "alpha_train_s3")).txt`);
    ok(!String(jd).startsWith("等 "), "前置都满足了任务明细不该写等 X：" + jd);
    const N = JSON.parse(JSON.stringify(PJ)); N.jobs.forEach(j => delete j.deps);
    const B = pjCtx(N, EVN); app(B); run(B, "drawTimeline()");
    ok(!el(B, "tlbox").innerHTML.includes('class="dl') && !el(B, "tlkey").innerHTML.includes("依赖（after=）"), "没写依赖时不画连线、不列图例");
  });
  t("project", "依赖多、跨两台主机（#111）：平时只画跨车道、不能经别的依赖推出来的；悬停一格只高亮它的上下游", () => {
    const A = pjCtx(J("project_deps.json"), EVN); clean(app(A), "依赖多");
    run(A, `TL.v = {a: ${-10 * H}, b: ${8 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML, ds = depOf(tl), cls = (a, b) => (ds.find(x => x[0] === a && x[1] === b) || [, , null])[2];
    clean(tl, "依赖多的时间线");
    ok(ds.length === 39, `39 条 after= 都该进图（平时藏起来的高亮时用），实际 ${ds.length}`);
    const tr = [1, 2, 3, 4, 5, 6, 7];
    const key = [...tr.map(i => `dp_prep2>dp_tr${i}`), ...tr.map(i => `dp_ev${i}>dp_merge`), "dp_merge>dp_report", "dp_side_a>dp_side_b"].sort();
    const got = ds.filter(x => x[2].includes("k")).map(x => x[0] + ">" + x[1]).sort();
    ok(JSON.stringify(got) === JSON.stringify(key), `平时画的应是跨车道的关键边，实际 ${got.join(" ")}`);
    ok(!cls("dp_prep", "dp_prep2").includes("k"), "同一车道前后相连的不该画");
    for (const i of tr) {
      ok(!cls(`dp_tr${i}`, `dp_ev${i}`).includes("k"), "同一车道的不该画");
      ok(!cls("dp_prep", `dp_tr${i}`).includes("k") && cls("dp_prep", `dp_tr${i}`).includes("t"), "传递边（prep → prep2 → tr）不该画");
      ok(!cls("dp_prep2", `dp_ev${i}`).includes("k"), "经跨车道的依赖再加车道顺序推得出来的不该画");
    }
    ok(!tl.includes(' on"') && !el(A, "tlbox").classList.contains("dh"), "没悬停时不该有高亮");
    ok(run(A, "depChain('dp_prep')") !== null && run(A, "depChain('alpha_train_s0')") === null, "没有上下游的格不高亮");
    run(A, "DEPH.id = 'dp_tr3'; drawTimeline()");
    const hl = el(A, "tlbox").innerHTML, hs = depOf(hl);
    ok(el(A, "tlbox").classList.contains("dh"), "悬停后 #tlbox 该加 dh");
    const onJ = [...hl.matchAll(/<g class="jg on" data-j="([^"]*)"/g)].map(m => m[1]).sort();
    const chain = ["dp_ev3", "dp_merge", "dp_prep", "dp_prep2", "dp_report", "dp_tr3"];
    ok(JSON.stringify(onJ) === JSON.stringify(chain), `高亮的格应是 dp_tr3 的上下游，实际 ${onJ.join(" ")}`);
    const onE = hs.filter(x => x[2].includes("on")).map(x => x[0] + ">" + x[1]).sort();
    const want = ["dp_ev3>dp_merge", "dp_merge>dp_report", "dp_prep2>dp_tr3", "dp_prep>dp_prep2", "dp_tr3>dp_ev3"].sort();
    ok(JSON.stringify(onE) === JSON.stringify(want), `高亮的线应只是这条链上的（传递边不算），实际 ${onE.join(" ")}`);
    ok(hl.includes('<g class="jg" data-j="dp_tr4"') && hl.includes('<g class="jg" data-j="dp_side_a"'), "链外的格不该高亮");
    run(A, "DEPH.id = null; drawTimeline()");
    ok(!el(A, "tlbox").classList.contains("dh"), "移开后取消高亮");
  });
  t("project", "时间线悬停提示自适应避让依赖线与视口边界（#362）", () => {
    const A = pjCtx(J("project_deps.json"), EVN); app(A);
    run(A, `TL.v = {a: ${-10 * H}, b: ${8 * H}}; drawTimeline()`);
    // 1) 项目页依赖链：dp_prep2 的下游与高亮折线分布在右下方，悬停时应自适应避开默认右下象限且不越界
    const res = run(A, `(() => {
      const prevW = innerWidth, prevH = innerHeight, prevQs = document.querySelector;
      innerWidth = 1200; innerHeight = 800;
      TIP.offsetWidth = 220; TIP.offsetHeight = 80;
      document.querySelector = s => s === "#tlbox svg" ? {getBoundingClientRect: () => ({left: 0, top: 260})} : prevQs.call(document, s);
      try {
        DEPH.id = "dp_prep2"; DEPH.ch = depChain("dp_prep2");
        const p = DEPH.pos.dp_prep2, e = {clientX: Math.round(p.x1), clientY: Math.round(260 + p.y)};
        const el = {closest: s => s === "#tlbox [data-j]" ? {dataset: {j: "dp_prep2"}} : null};
        const av = depAvoid(e, el);
        showTip(e, "dp_prep2", el);
        const x = parseFloat(TIP.style.left), y = parseFloat(TIP.style.top);
        // 精确象限避让：右下被占选右上，右下+右上都被占选左上，无避让贴边不越界
        const prevAv = TIPS.avoid;
        TIPS.avoid = () => [{x0: 410, y0: 310, x1: 660, y1: 420, w: 2}];
        showTip({clientX: 400, clientY: 300}, "t1", null);
        const r1 = [parseFloat(TIP.style.left), parseFloat(TIP.style.top)];
        TIPS.avoid = () => [{x0: 410, y0: 190, x1: 660, y1: 420, w: 2}];
        showTip({clientX: 400, clientY: 300}, "t2", null);
        const r2 = [parseFloat(TIP.style.left), parseFloat(TIP.style.top)];
        TIPS.avoid = null;
        showTip({clientX: 1180, clientY: 780}, "t3", null);
        const r3 = [parseFloat(TIP.style.left), parseFloat(TIP.style.top)];
        TIPS.avoid = prevAv;
        return {avN: av ? av.length : 0, e, x, y, r1, r2, r3};
      } finally {
        innerWidth = prevW; innerHeight = prevH; document.querySelector = prevQs;
      }
    })()`);
    ok(res.avN > 0, "有依赖链时 depAvoid 应返回高亮折线与关联块避让矩形");
    ok(res.x >= 4 && res.x + 220 <= 1196 && res.y >= 4 && res.y + 80 <= 796, `提示框越界：${JSON.stringify(res)}`);
    ok(res.y !== res.e.clientY + 14 || res.x !== res.e.clientX + 12, `右下有依赖线时不应仍停在默认右下角：${JSON.stringify(res)}`);
    ok(res.r1[0] > 400 && res.r1[1] < 300, `右下被挡应切到右上，实际 ${JSON.stringify(res.r1)}`);
    ok(res.r2[0] < 400 && res.r2[1] < 300, `右侧上下都被挡应切到左上，实际 ${JSON.stringify(res.r2)}`);
    ok(res.r3[0] >= 4 && res.r3[0] + 220 <= 1196 && res.r3[1] >= 4 && res.r3[1] + 80 <= 796, `贴边时应不越界，实际 ${JSON.stringify(res.r3)}`);
  });
  t("project", "#1624 depLines 同车道跨子轨、跨车道子轨及聚合簇真实矩形精确锚定", () => {
    const D1 = clone(PJ);
    const l0 = D1.lanes[0], l1 = D1.lanes[1];
    l0.par = 4; l1.par = 4;
    D1.jobs = [
      // l0 前段 4 道并发：sub_0(道0) .. sub_3(道3)
      {id: "sub_0", lane: l0.id, group: "alpha_", status: "done", hold: false, start_ts: NOW - 4 * H, end_ts: NOW - 3 * H},
      {id: "sub_1", lane: l0.id, group: "alpha_", status: "done", hold: false, start_ts: NOW - 4 * H + 60, end_ts: NOW - 2.5 * H},
      {id: "sub_2", lane: l0.id, group: "alpha_", status: "done", hold: false, start_ts: NOW - 4 * H + 120, end_ts: NOW - 2.5 * H},
      {id: "sub_3", lane: l0.id, group: "alpha_", status: "done", hold: false, start_ts: NOW - 4 * H + 180, end_ts: NOW - 2.5 * H},
      // l0 后段 4 道并发：t_0(道0) 依赖 sub_3(道3)，t_3(道3) 依赖 sub_0(道0)（同车道跨子轨上下行）
      {id: "t_0", lane: l0.id, group: "alpha_", status: "running", hold: false, start_ts: NOW - 2 * H, eta_ts: NOW + H, deps: [[D1.id, "sub_3"]]},
      {id: "t_1", lane: l0.id, group: "alpha_", status: "running", hold: false, start_ts: NOW - 2 * H + 60, eta_ts: NOW + H},
      {id: "t_2", lane: l0.id, group: "alpha_", status: "running", hold: false, start_ts: NOW - 2 * H + 120, eta_ts: NOW + H},
      {id: "t_3", lane: l0.id, group: "alpha_", status: "running", hold: false, start_ts: NOW - 2 * H + 180, eta_ts: NOW + H, deps: [[D1.id, "sub_0"]]},
      // l1 3 道并发：c_2(道2) 依赖 l0 的 sub_0(道0)（跨逻辑行指向第 2 道）
      {id: "c_0", lane: l1.id, group: "alpha_", status: "queued", hold: false, plan_start_ts: NOW - H, eta_ts: NOW + H},
      {id: "c_1", lane: l1.id, group: "alpha_", status: "queued", hold: false, plan_start_ts: NOW - H + 60, eta_ts: NOW + H},
      {id: "c_2", lane: l1.id, group: "alpha_", status: "queued", hold: false, plan_start_ts: NOW - H + 120, eta_ts: NOW + H, deps: [[D1.id, "sub_0"]]},
    ];
    const A = pjCtx(D1, EVN);
    run(A, `TL.v = {a: ${-5 * H}, b: ${2 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML;
    clean(tl, "跨子轨依赖连线");
    const rectOf = id => {
      const m = tl.match(new RegExp(`data-j="${id}">[\\s\\S]*?<rect x="([^"]+)" y="([^"]+)" width="([^"]+)" height="([^"]+)"[^>]*class="j"`));
      ok(m, "缺少任务条 " + id);
      return {x: +m[1], y: +m[2], w: +m[3], h: +m[4], cy: +m[2] + +m[4] / 2};
    };
    const edgeOf = (a, b) => {
      const m = tl.match(new RegExp(`<g class="dl([^"]*)" data-a="${a}" data-b="${b}"><path d="([^"]+)"/><path class="ar" d="([^"]+)"/></g>`));
      ok(m, `缺少依赖连线 ${a} -> ${b}`);
      const sy = Number((m[2].match(/^M[^,]+,([^HV]+)/) || [])[1]);
      const ey = Number((m[2].match(/V([^V]+)$/) || [])[1]);
      return {cls: m[1].trim().split(" "), sy, ey};
    };
    const rSub0 = rectOf("sub_0"), rSub3 = rectOf("sub_3"), rT0 = rectOf("t_0"), rT3 = rectOf("t_3"), rC2 = rectOf("c_2");
    const posT3 = run(A, "DEPH.pos.t_3");
    ok(rT3.y > rSub0.y + 20 && rT0.y < rSub3.y - 20 && rC2.y > run(A, "DEPH.pos.c_0.yt") + 20, "用例应确实分布在多子轨上");
    const eDown = edgeOf("sub_0", "t_3");
    const eUp = edgeOf("sub_3", "t_0");
    const eCross = edgeOf("sub_0", "c_2");
    ok(eDown.cls.includes("k") && eUp.cls.includes("k") && eCross.cls.includes("k"), "同车道跨子轨与跨车道依赖应标为关键边 k");
    ok(Math.abs(eDown.sy - rSub0.cy) < 0.05 && Math.abs(eDown.ey - rT3.y) < 0.05, `下行跨子轨箭头应精准命中 t_3 顶边：edge=${JSON.stringify(eDown)} target=${JSON.stringify(rT3)}`);
    ok(Math.abs(eUp.sy - rSub3.cy) < 0.05 && Math.abs(eUp.ey - (rT0.y + rT0.h)) < 0.05, `上行跨子轨箭头应精准命中 t_0 底边：edge=${JSON.stringify(eUp)} target=${JSON.stringify(rT0)}`);
    ok(Math.abs(eCross.sy - rSub0.cy) < 0.05 && Math.abs(eCross.ey - rC2.y) < 0.05, `跨行箭头应精准命中 c_2 第 2 子轨顶边：edge=${JSON.stringify(eCross)} target=${JSON.stringify(rC2)}`);
    ok(Math.abs(eDown.ey - posT3.rowYt) > 10 && Math.abs(eDown.ey - (posT3.rowYt + posT3.rowYb) / 2) > 10, "终点不得退化到整行默认顶边或中线");
    // 像素碰撞聚合：不同簇间连线锚定簇矩形；同簇内不画自指箭头但保留逻辑依赖链
    const D2 = clone(PJ);
    const al0 = D2.lanes[0], al1 = D2.lanes[1];
    D2.jobs = [
      {id: "cl_a0", lane: al0.id, group: "alpha_", status: "done", hold: false, start_ts: NOW - 10 * H, end_ts: NOW - 10 * H + 120},
      {id: "cl_a1", lane: al0.id, group: "alpha_", status: "done", hold: false, start_ts: NOW - 10 * H + 150, end_ts: NOW - 10 * H + 270, deps: [[D2.id, "cl_a0"]]},
      {id: "cl_b0", lane: al1.id, group: "alpha_", status: "done", hold: false, start_ts: NOW - 2 * H, end_ts: NOW - 2 * H + 120, deps: [[D2.id, "cl_a0"]]},
      {id: "cl_b1", lane: al1.id, group: "alpha_", status: "done", hold: false, start_ts: NOW - 2 * H + 150, end_ts: NOW - 2 * H + 270},
    ];
    const A2 = pjCtx(D2, EVN);
    run(A2, `TL.v = {a: ${-85 * H}, b: ${85 * H}}; drawTimeline()`);
    const tl2 = el(A2, "tlbox").innerHTML;
    clean(tl2, "聚合簇依赖连线");
    ok(!tl2.includes('data-a="cl_a0" data-b="cl_a1"'), "同一聚合簇内不应绘制自指箭头");
    ok(run(A2, "depChain('cl_a0').has('cl_a1')"), "同簇内逻辑依赖链仍应保留");
    const posA0 = run(A2, "DEPH.pos.cl_a0"), posA1 = run(A2, "DEPH.pos.cl_a1"), posB0 = run(A2, "DEPH.pos.cl_b0");
    ok(posA0.cluster && posA1.cluster && posA0.barKey === posA1.barKey && posB0.cluster && posA0.barKey !== posB0.barKey, "两端应分别聚合成独立簇");
    const eCl = tl2.match(/<g class="dl[^"]*" data-a="cl_a0" data-b="cl_b0"><path d="([^"]+)"/);
    ok(eCl, "跨不同聚合簇的依赖边应保留");
    const [, sxC, syC] = eCl[1].match(/^M([^,]+),([^HV]+)/);
    ok(Math.abs(+sxC - posA0.x1) < 0.05 && Math.abs(+syC - posA0.y) < 0.05, "跨簇连线起点应锚定所属簇矩形右沿中心");
  });
}

function registerProjectDepTips(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "时间线依赖悬停在移出文档/窗口失焦时清除，且平移后 depAvoid 含 TL.dx 偏移（#752）", () => {
    const A = pjCtx(J("project_deps.json"), EVN); app(A);
    run(A, `TL.v = {a: ${-10 * H}, b: ${8 * H}}; drawTimeline()`);
    // 1) mouseleave 清除 depHover
    run(A, 'depHover("dp_prep2")');
    ok(run(A, "DEPH.id") === "dp_prep2" && el(A, "tlbox").classList.contains("dh"), "悬停依赖任务应点亮 .dh");
    run(A, "(document.documentElement.on.mouseleave || []).forEach(fn => fn())");
    ok(run(A, "DEPH.id") === null && !el(A, "tlbox").classList.contains("dh"), "documentElement mouseleave 应清除依赖高亮");
    // 2) window blur 清除 depHover
    run(A, 'depHover("dp_prep2")');
    ok(el(A, "tlbox").classList.contains("dh"), "再次悬停应点亮 .dh");
    run(A, "(winOn.blur || []).forEach(fn => fn())");
    ok(run(A, "DEPH.id") === null && !el(A, "tlbox").classList.contains("dh"), "window blur 应清除依赖高亮");
    // 3) 平移 TL.dx 后，depAvoid 返回的所有避让矩形 x0/x1 均加上 TL.dx 偏移
    const diff = run(A, `(() => {
      const prevQs = document.querySelector, prevDx = TL.dx;
      document.querySelector = s => s === "#tlbox svg" ? {getBoundingClientRect: () => ({left: 10, top: 200})} : prevQs.call(document, s);
      try {
        const el = {closest: s => s === "#tlbox [data-j]" ? {dataset: {j: "dp_prep2"}} : null};
        TL.dx = 0; const a0 = depAvoid({}, el);
        TL.dx = -125; const a1 = depAvoid({}, el);
        return {n0: a0.length, n1: a1.length, ok: a0.every((r, i) => Math.abs((a1[i].x0 - r.x0) - (-125)) < 1e-6 && Math.abs((a1[i].x1 - r.x1) - (-125)) < 1e-6)};
      } finally {
        TL.dx = prevDx; document.querySelector = prevQs;
      }
    })()`);
    ok(diff.n0 > 0 && diff.n0 === diff.n1 && diff.ok, `平移后 depAvoid 坐标应带 TL.dx 偏移：${JSON.stringify(diff)}`);
  });
  t("project", "时间线长等待与多前置依赖提示去重截断且不撑满屏（#362）", () => {
    const N = JSON.parse(JSON.stringify(PJ));
    const lane = N.lanes[0];
    const j0 = N.jobs.find(j => j.lane === lane.id && j.status === "done");
    const j1 = N.jobs.find(j => j.lane === lane.id && j.status === "running");
    // 构造明确空档：j0 结束后隔 2 小时 j1 才开始
    j0.start_ts = NOW - 5 * H; j0.end_ts = NOW - 4 * H;
    j1.start_ts = NOW - 2 * H; j1.eta_ts = NOW + H;
    // 给排队任务设置 6 个前置依赖（含 1 个重复）
    const jq = N.jobs.find(j => j.status === "queued");
    jq.deps = jq.wait = ["job_a", "job_b", "job_c", "job_d", "job_e", "job_f", "job_a"].map(n => [N.id, n]);
    const ev = JSON.parse(JSON.stringify(EVN));
    ev.events = {[lane.host]: []};
    // 8 条重复的长前置等待事件（同一任务、同一原因，不同时间戳）+ 7 条不同的等待事件
    for (let i = 0; i < 8; i++) {
      ev.events[lane.host].push({t: NOW - 3.9 * H + i * 300, kind: "wait", root: lane.root, queue: lane.queue, name: "train_s9",
        why: "等 dep_1、dep_2、dep_3、dep_4、dep_5、dep_6 跑完（预计 12-01 18:00）"});
    }
    for (let i = 0; i < 7; i++) {
      ev.events[lane.host].push({t: NOW - 3.5 * H + i * 200, kind: "wait", root: lane.root, queue: lane.queue, name: `other_${i}`,
        why: `等显存空出（轮次 ${i}）`});
    }
    const A = pjCtx(N, ev); app(A);
    run(A, `TL.v = {a: ${-6 * H}, b: ${4 * H}}; drawTimeline()`);
    const tp = tips(el(A, "tlbox").innerHTML);
    has(tp, "等 job_a、job_b、job_c 等 6 个前置 跑完才开始", "任务条多前置依赖应去重并截断");
    ok(!tp.includes("job_d"), "被截断的前置任务名不应完整展开");
    has(tp, "等 dep_1、dep_2、dep_3 等 6 个前置 跑完", "空档等待原因中的长前置列表应截断");
    ok(!tp.includes("dep_4"), "空档等待原因中被截断的前置不应展开");
    has(tp, "（共 8 次）", "同原因重复等待事件应去重合并并标次数");
    has(tp, "其余 3 条已略", "超过 5 条的空档等待列表应折叠并注明剩余条数");
    for (const [html, what] of [[pgHtml, "项目页"], [ovHtml, "工作台"]]) {
      ok(/#tip\s*\{[^}]*max-height:\s*min\(72vh,\s*520px\)/.test(html) && /#tip\s*\{[^}]*overflow-y:\s*auto/.test(html), what + " #tip 缺少放宽高度与纵向滚动样式");
      ok(/#tip\.pin\s*\{[^}]*pointer-events:\s*auto/.test(html), what + " 缺少 #tip.pin 交互可滚动样式");
    }
  });
}

function registerProjectTimelineLayout(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "占位任务写了 after=：卡片写预计放行、提示写等谁，时间线与 KPI 不再说按估时猜；没写的照旧", () => {
    const A = pjCtx(PJ, EVN), h = app(A), tp = tips(h), who = "等 alpha_train_s1、proj-b 的 beta_eval_s7 跑完";
    has(h, `已等 <b>${run(A, "dur(30 * 60)")}</b> · 预计 ${run(A, `tsNear(${NOW + H})`)} 放行`, "运行中卡片");
    has(tp, `预计 ${run(A, `ts(${NOW + H})`)} 放行（${who}；放不放仍看它自己的条件）`, "卡片提示");
    run(A, "drawTimeline()"); const tl = tips(el(A, "tlbox").innerHTML);
    has(tl, `（${who}）`, "时间线"); has(tp, "含暂停任务，按它等的任务预计结束算", "KPI"); ok(!(tp + tl).includes("按估时猜"), "还写着按估时猜");
    const N = JSON.parse(JSON.stringify(PJ)), j = N.jobs.find(x => x.id === "hold_until_data");
    Object.assign(j, {deps: undefined, dur_min: null, dur_src: null, eta_source: "暂停（等条件放行，时长按估时猜）", eta_ts: NOW, remaining_min: 0});
    const B = pjCtx(N, EVN), hb = app(B), tb = tips(hb); clean(hb, "没写 after=");
    run(B, "drawTimeline()"); has(tb, "含暂停任务，没写 after= 的时长按估时猜", "KPI"); has(tips(el(B, "tlbox").innerHTML), "（时长按估时猜）", "时间线"); ok(!hb.includes(" 放行</span>"), "没写 after= 的不该写预计放行");
  });
  t("project", "运行中的条上百分比是现在线在条上的位置，不是当前这段的步数（Issue #33）", () => {
    const N = JSON.parse(JSON.stringify(PJ)), j = N.jobs.find(x => x.id === "alpha_train_s1");
    // 真数据里的多段任务：当前这段 500/7820（6%），预计结束按估时 − 已用，已用 138 分钟、还剩 119 分钟，现在线在条上 54% 处
    Object.assign(j, {progress: [500, 7820], start_ts: NOW - 138 * 60, elapsed_min: 138, dur_min: 257, remaining_min: 119, eta_ts: NOW + 119 * 60,
      eta_source: "估时（多段任务，进度只算当前这段）"});
    const A = pjCtx(N, EVN); run(A, "drawTimeline()"); const tl = el(A, "tlbox").innerHTML;
    has(tl, ">train_s1 · 54%<", "条上百分比"); ok(!tl.includes(">train_s1 · 6%<"), "条上还写着这一段的步数比例");
    has(tips(tl), "进度 500/7820\n预计 4.3 小时\n预计结束依据：估时（多段任务，进度只算当前这段）", "悬停写步数与依据，依据不紧挨着估时");
    // 没有进度行也没有估时：预计结束就是现在，不能写成 100%；进度到头的照写 100%
    Object.assign(j, {progress: null, dur_min: null, start_ts: NOW - 5 * 3600, eta_ts: NOW, remaining_min: 0, eta_source: "无估时"});
    const B = pjCtx(N, EVN); run(B, "drawTimeline()"); const tb = el(B, "tlbox").innerHTML;
    has(tb, ">train_s1 · 无估时<", "无估时"); ok(!tb.includes("· 100%"), "无估时写成了 100%");
    Object.assign(j, {progress: [100, 100], dur_min: 257, eta_source: "近期速度"});
    const C = pjCtx(N, EVN); run(C, "drawTimeline()"); has(el(C, "tlbox").innerHTML, ">train_s1 · 100%<", "进度到头");
    ok(!tips(app(C)).includes("ETA 依据"), "运行中卡片还写着 ETA 依据");
  });
  t("project", "时间线按主机分组：主机一行表头（利用率、事件都在里面），车道单行缩进，条上去掉自动分组的前缀", () => {
    const A = pjCtx(PJ, EVN); run(A, `TL.v = {a: ${-3 * H}, b: ${12 * H}}; drawTimeline()`);     // 固定 15 小时的视图：条宽与下面省略的写法对得上
    const tl = el(A, "tlbox").innerHTML, labs = [...tl.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    ok(JSON.stringify(labs) === JSON.stringify(["srv-a", "车道 1 · q1", "车道 2 · q2", "借 OWNER", "车道 1 · b2", "srv-h", "车道 1 · h"]), JSON.stringify(labs));   // 算力池不是主机，不画一行（#89）
    ok(!tl.includes("GPU 利用率") && !tl.includes(" 事件<") && !tl.includes("同机别的项目<"), "还有单独的利用率、事件行或主机前缀");
    ok((tl.match(/stroke-opacity="\.4"/g) || []).length === 2, "三组之间该各有一条分隔线");
    has(tl, ">train_s1 · 44%<", "条上去掉 alpha_"); has(tl, ">⏸ unt…ata<", "占位任务"); has(tips(tl), "alpha_train_s1", "悬停是全名");
    ok(!tl.includes('r="2.5"'), "图上只有一个计划项时不该画计划项圆点");
    run(A, 'TL.v = null; LS.set("tl", "week"); drawTimeline()');
    ok((el(A, "tlbox").innerHTML.match(/r="2.5"/g) || []).length === 3, "7 天里 srv-a 车道 1 跑了 probe、alpha，借 OWNER 车道 1 跑了 eval");
  });
  t("project", "#147 并行清单：车道名后标「并行 k/N」，同时在跑与排队的重叠格分道画（一行变高），串行车道照旧一道", () => {
    const N = JSON.parse(JSON.stringify(PJ)), ld = "sw/jobs/sweep.txt", base = N.lanes[0];
    N.lanes.push({...base, id: ld, label: "车道 3", root: "/data/me/proj-a/sw", queue: "jobs/sweep.txt", alive: true, paused: null, held: null, waiting: null, stuck: null,
      par: 3, running_n: 2, total: 4, done: 0, failed: 0, unfinished: 4, eta_ts: NOW + 600});
    const job = (i, st, kw) => ({id: `sweep_s${i}`, est_min: 8, status: st, lane: ld, hold: false, group: null, dur_min: 8, dur_src: "清单估时", ...kw});
    N.jobs.push(job(1, "running", {start_ts: NOW - 360, elapsed_min: 6, speed: [], eta_source: "清单估时", remaining_min: 2, eta_ts: NOW + 120}),
                job(2, "running", {start_ts: NOW - 180, elapsed_min: 3, speed: [], eta_source: "清单估时", remaining_min: 5, eta_ts: NOW + 300}),
                job(3, "queued", {plan_start_ts: NOW + 120, eta_ts: NOW + 600}), job(4, "queued", {plan_start_ts: NOW + 300, eta_ts: NOW + 780}));
    const A = pjCtx(N, EVN); run(A, `TL.v = {a: ${-1 * H}, b: ${1 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML; clean(tl, "时间线");
    const labs = [...tl.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    ok(labs.includes("车道 3 · sweep"), JSON.stringify(labs));                     // 分了两道：「并行 2/3」写在车道名下面一行
    has(tl, ">并行 2/3</text>", "车道名下面的并行 k/N");
    N.jobs = N.jobs.filter(j => j.id !== "sweep_s2" && j.id !== "sweep_s4"); N.lanes[N.lanes.length - 1].running_n = 1;
    const B = pjCtx(N, EVN); run(B, `TL.v = {a: ${-1 * H}, b: ${1 * H}}; drawTimeline()`);
    const lb = [...el(B, "tlbox").innerHTML.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    ok(lb.includes("车道 3 · sweep（并行 1/3）"), "只有一道时接在车道名后面：" + JSON.stringify(lb));
    has(tips(tl), "并行清单：同时最多 3 行，此刻在跑 2 行", "行名的悬停");
    const P2 = run(A, `(() => { const l = D.lanes.find(x => x.id === ${JSON.stringify(ld)}); const p = parPack(l, rowJobs(l, l.host)); return [p.n, ...["sweep_s1", "sweep_s2", "sweep_s3", "sweep_s4"].map(i => p.k.get(parKey({lane: l.id, id: i})))]; })()`);
    ok(JSON.stringify(P2) === JSON.stringify([2, 0, 1, 0, 1]), "两格同时在跑分两道、后面的接在先空出的那道：" + JSON.stringify(P2));
    ok(run(A, `parPack(D.lanes[0], rowJobs(D.lanes[0], D.lanes[0].host)).n`) === 1, "串行车道该只有一道");
  });
  t("project", "#100 清单搬走后原主机在跑完的那一格：画在原主机下另起一行（只画那一格），登记所在主机那行不画它；运行中与明细标「在 X 上跑完」", () => {
    const A = pjCtx(J("project_moved.json"), EVN); run(A, `TL.v = {a: ${-3 * H}, b: ${12 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML, labs = [...tl.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    ok(JSON.stringify(labs) === JSON.stringify(["srv-a", "车道 1 · q1", "车道 2 · q2", "车道 1 · b2（在这台跑完）", "借 OWNER", "车道 1 · b2", "srv-h", "车道 1 · h",
      "srv-z", "车道 1 · b2（在这台跑完）"]), JSON.stringify(labs));
    clean(tl, "时间线");
    const rows = tl.split('stroke-opacity=".4"'), at = id => rows.findIndex(r => r.includes(`data-id="${id}"`));
    ok(at("alpha_eval_s5") === 0 && at("alpha_train_s1") === 0, "alpha_eval_s5 该画在 srv-a 那组：" + at("alpha_eval_s5"));
    ok(at("alpha_eval_s4") === rows.length - 1, "主机表里没有的 srv-z 另起一组：" + at("alpha_eval_s4"));
    ok((tl.match(/data-id="alpha_eval_s5"/g) || []).length === 1, "这一格只该画一次（登记所在的 srv-b 那行不画）");
    has(tips(tl), "在 srv-a 上跑完（清单已搬到 借 OWNER）", "条的悬停");
    has(tips(tl), "这一格是登记搬走前 srv-a（A6000） 放行的，在这台跑完", "行名的悬停");
    const h = app(A); clean(h, "项目页");
    has(h, "借 OWNER 车道 1 · b2（在 srv-a 上跑完）", "运行中卡片");
    run(A, 'SS.set("jobsOpen", true); render()'); has(app(A), '<span class="sm mut nw">在 srv-a 上跑完</span>', "任务明细"); has(app(A), "在 srv-z 上跑完", "任务明细");
  });
  t("project", "#108 车道名的清单名长、计划项多：左栏按行名放宽，放不下时留住「车道 N」与清单名末段，圆点收成个数，悬停是全名", () => {
    const A = pjCtx(J("project_longq.json"), EVN), labs = () => [...el(A, "tlbox").innerHTML.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    for (const w of [1200, 375, 330]) {
      el(A, "tlbox").clientWidth = w; run(A, 'TL.v = null; LS.set("tl", "week"); drawTimeline()');
      const tl = el(A, "tlbox").innerHTML, L = run(A, "TL.g.L"), ls = labs(), a = ls.find(x => x.startsWith("车道 1")), b = ls.find(x => x.startsWith("车道 2"));
      ok(L > (w < 600 ? 82 : 116) && L <= (w < 600 ? 128 : 200), w + " 宽左栏该放宽到上限之内：" + L);
      const e = w > 340 ? "part0" : "0";     // 手机宽（330）最窄：至少留住序号
      ok(a && a.endsWith(e + "7") && b && b.endsWith(e + "8") && a.startsWith("车道 1") && b.startsWith("车道 2"), w + " 宽车道名该留住「车道 N」与清单名的末段：" + JSON.stringify(ls));
      if (w > 600) ok(a.startsWith("车道 1 · gpu") && b.startsWith("车道 2 · cpu"), "宽屏车道名该留住「车道 N · 」与 gpu/cpu：" + JSON.stringify(ls));
      ok(ls.every(x => run(A, `textW(${JSON.stringify(x)})`) <= L - 18), w + " 宽车道名超出了左栏：" + JSON.stringify(ls));
      has(tl, '<text x="', "圆点收成个数"); ok(/fill:var\(--muted\)">4<\/text>/.test(tl), w + " 宽车道 1 跑了四个计划项，该收成一个点加 4");
      has(tips(tl), "车道 1 · gpu_srvx_sweep_part07", "悬停是全名");
    }
    el(A, "tlbox").clientWidth = 900; run(A, 'drawTimeline()');
    ok(run(A, 'laneFit({label: "车道 2", queue: "q.txt"}, 200)') === "车道 2 · q", "放得下照原样");
  });
  t("project", "fit：缺省从尾部截，mid 省略中间，字符串是原样留着的前缀", () => {
    ok(run(P, 'fit("p1_cifar_vit_wu_nz_exampleb_s42_memfix", 120)') === "p1_cifar_vit_wu_nz…");
    ok(run(P, 'fit("p1_cifar_vit_wu_nz_exampleb_s42_memfix", 120, true)') === "p1_cifar_…42_memfix");
    ok(run(P, 'fit("短", 120, true)') === "短" && run(P, 'fit("abc", 100, "proj-b ")') === "proj-b abc");
    ok(run(P, 'fit("beta_eval_s8_long_name", 60, "proj-b ")') === "proj-b b…e");
  });
}

function registerProjectHostBands(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "hostBands：换容器只按带 started 的事件画，掉线区间、drain 与约定归还的区间", () => {
    const a = run(P, 'hostBands("srv-a")'), b = run(P, 'hostBands("srv-b")');
    const rs = a.ticks.filter(x => x.k === "restart"); ok(rs.length === 1 && rs[0].t === NOW - 9.45 * H, JSON.stringify(rs));
    ok(a.iv.some(x => x.k === "down" && x.t0 === NOW - 10 * H && x.t1 === NOW - 9.5 * H), JSON.stringify(a.iv));
    ok(a.iv.some(x => x.k === "drain" && x.t0 === NOW - 5 * H && x.t1 === NOW - 4 * H), JSON.stringify(a.iv));
    ok(a.ticks.filter(x => x.k === "renew").length === 4, "续租、重新拉起、作废、中断各一个刻度：" + JSON.stringify(a.ticks.map(x => x.short)));
    ok(!b.iv.some(x => x.k === "deadline"), "约定归还在到点之前不该画成区间：" + JSON.stringify(b.iv));
    ok(!leak(JSON.stringify([a, b])));
  });
  t("project", "#103 借来的主机过了约定时间：约定归还与到点自动下的 drain 并成一条「约定归还 → 跑完就还」，画到在跑的预计跑完，标签不叠", () => {
    const A = pjCtx(J("project_overdue.json"), J("events_overdue.json")), cut = NOW - 30 * 60;
    const b = run(A, 'hostBands("srv-b")').iv.filter(x => x.k !== "nospan");
    ok(b.length === 1 && b[0].k === "ret" && b[0].t0 === cut && b[0].t1 === NOW + 15 * 60, JSON.stringify(b));
    ok(b[0].short === "约定归还 → 跑完就还", b[0].short);
    has(b[0].text, `约定 ${run(A, `ts(${cut})`)} 还给 OWNER：到点不再放新任务`, "悬停写约定");
    has(b[0].text, "到了约定时间：不再放新任务，正在跑的跑完就还给 OWNER", "悬停写跑完就还"); has(b[0].text, `预计 ${run(A, `ts(${NOW + 15 * 60})`)} 跑完归还`);
    // 用户先点了「跑完就还」、后到约定时间：仍是一条，先写跑完就还
    const r = run(A, `(() => { const E0 = EV; EV = {...EV, events: {...EV.events, "srv-b": [...EV.events["srv-b"].slice(0, 2),
        {t: ${NOW - 2 * H + 30}, kind: "override", msg: "临时指令：drain 主机", act: "add", okind: "drain", target: null, until: null, at: ${NOW - 2 * H + 30}},
        {t: ${NOW - 2 * H + 31}, kind: "borrow", act: "return", now: false, host: "srv-b", msg: "要还"}]}};
      const b = hostBands("srv-b").iv.filter(x => x.k !== "nospan"); EV = E0; return b.map(x => [x.k, x.t0, x.short]); })()`);
    ok(JSON.stringify(r) === JSON.stringify([["ret", NOW - 2 * H + 30, "跑完就还 · 约定 " + run(A, `tsHM(${cut})`)]]), JSON.stringify(r));
    // 主机行底边：两条带起点重叠时只写一个标签（别的指令同理）
    for (const w of [1200, 375]) {
      el(A, "tlbox").clientWidth = w; run(A, `TL.v = {a: ${-3 * H}, b: ${H}}; EV.events["srv-b"].push({t: ${cut + 100}, kind: "override", msg: "x", act: "add", okind: "pause", target: "proj-a", until: null, at: ${cut + 100}}); drawTimeline()`);
      const tl = el(A, "tlbox").innerHTML, xs = [...tl.matchAll(/<text x="([\d.]+)" y="[\d.]+" style="font-size:9.5px[^>]*>(.*?)<\/text>/g)].map(m => [+m[1], m[2]]);
      ok(xs.some(([, t]) => t.startsWith("约定归")), w + " 宽缺约定归还的标签：" + JSON.stringify(xs));
      ok(!xs.some(([, t]) => t === "drain"), w + " 宽不该再有单独的 drain 标签：" + JSON.stringify(xs));
      const sorted = xs.sort((a, b) => a[0] - b[0]);
      ok(sorted.every(([x, t], i) => !i || x >= sorted[i - 1][0] + run(A, `textW(${JSON.stringify(sorted[i - 1][1])})`)), w + " 宽标签叠在一起：" + JSON.stringify(xs));
      run(A, 'EV.events["srv-b"].pop()');
    }
  });
  t("project", "#96 hostBands：项目级的暂停（glob）与这台单独下的各自配对，撤一个不关另一个的区间（Codex P2）", () => {
    const r = run(P, `(() => { const E0 = EV; EV = {...EV, events: {...EV.events, "srv-a": [
        {t: ${NOW - 3 * H}, kind: "override", msg: "全局暂停", act: "add", okind: "pause", target: "proj-a", glob: true},
        {t: ${NOW - 2 * H}, kind: "override", msg: "单台暂停", act: "add", okind: "pause", target: "proj-a"},
        {t: ${NOW - H}, kind: "override", msg: "撤单台", act: "rm", okind: "pause", target: "proj-a"},
        {t: ${NOW - 0.5 * H}, kind: "borrow_return", msg: "还了"}]}};
      const b = hostBands("srv-a"); EV = E0; return b.iv.filter(x => x.k === "pause").map(x => [x.t0, x.t1, !!x.open]); })()`);
    // 归还只关这台的指令（finish 删的是这台的文件），项目级的照旧开着（Codex 审查）
    ok(JSON.stringify(r) === JSON.stringify([[NOW - 2 * H, NOW - H, false], [NOW - 3 * H, NOW, true]]), JSON.stringify(r));
  });
  t("project", "等待区间按闭区间裁剪，跨小时索引能找到末端在窗口外的样本", () => {
    const hits = run(P, `(() => {
      const e = {first_t: 10, t: 110, n: 11};
      return [waitHitsIn(e, 0, 120), waitHitsIn(e, 30, 60), waitHitsIn(e, 110, 110),
              waitHitsIn(e, 0, 9), waitHitsIn(e, 111, 120), waitHitsIn({t: 100, dt: [0, 50, 90]}, 20, 90)];
    })()`);
    ok(JSON.stringify(hits) === JSON.stringify([[11,110,10],[4,60,30],[1,110,110],null,null,[1,50,50]]), JSON.stringify(hits));
    const why = run(P, `(() => {
      const old = EV, ln = D.lanes.find(l => l.host === "srv-a");
      EV = {...EV, events: {"srv-a": [{kind: "wait", root: ln.root, queue: ln.queue,
        t: ${NOW}, first_t: ${NOW - 4 * H}, n: 241, sample_name: "sample_a", why: "等资源"}]}};
      const w = gapWhy(ln, ${NOW - 3 * H}, ${NOW - 2 * H}, hostBands("srv-a"));
      EV = old;
      return w.find(x => x.text.includes("sample_a"));
    })()`);
    ok(why && why.t === NOW - 2 * H && why.text.includes("≈"), JSON.stringify(why));
  });
  t("project", "#1589 evs/gapWhy：合并顶层 global_events、按 dt 精确裁剪空档并兼容旧 wait.n", () => {
    const b0 = Math.floor((NOW - 5 * H) / 600) * 600;
    const r = run(P, `(() => { const E0 = EV;
      EV = {...EV, global_events: [{t: ${NOW - 3 * H}, kind: "override", msg: "全局暂停", act: "add", okind: "pause", target: "proj-a", glob: true}],
        events: {...EV.events, "srv-a": [
          {t: ${NOW - 2 * H}, kind: "override", msg: "单台暂停", act: "add", okind: "pause", target: "proj-a"},
          {t: ${NOW - H}, kind: "override", msg: "撤单台", act: "rm", okind: "pause", target: "proj-a"},
          {t: ${b0 + 540}, kind: "wait", root: "/data/me/proj-a/q1", queue: "jobs/q1.txt", name: "alpha_j", why: "显存不够", dt: [0, 240, 300, 360, 420, 480]},
          {t: ${NOW - 2.5 * H}, kind: "wait", root: "/data/me/proj-a/q1", queue: "jobs/q1.txt", name: "beta_j", why: "等资源", n: 4}
        ]}};
      const hb = hostBands("srv-a"), ln = D.lanes.find(l => l.host === "srv-a");
      const pb = hb.iv.filter(x => x.k === "pause").map(x => [x.t0, x.t1, !!x.open]);
      const wLeft = gapWhy(ln, ${b0 + 420}, ${b0 + 1100}, hb).find(x => (x.short || "").includes("等待"));
      const wRight = gapWhy(ln, ${b0}, ${b0 + 320}, hb).find(x => (x.short || "").includes("等待"));
      const wLeg = gapWhy(ln, ${NOW - 2.6 * H}, ${NOW - 2.4 * H}, hb).find(x => (x.short || "").includes("等待"));
      EV = E0;
      return {pb, left: wLeft && [wLeft.t, wLeft.text], right: wRight && [wRight.t, wRight.text], leg: wLeg && wLeg.text}; })()`);
    ok(JSON.stringify(r.pb) === JSON.stringify([[NOW - 2 * H, NOW - H, false], [NOW - 3 * H, NOW, true]]), JSON.stringify(r.pb));
    ok(r.left && r.left[0] === b0 + 540 && r.left[1].includes("共 2 次"), "左半桶 [420,1100] 应精确 2 次且 t=+540：" + JSON.stringify(r.left));
    ok(r.right && r.right[0] === b0 + 300 && r.right[1].includes("共 5 次"), "右半桶 [0,320] 应精确 5 次且 t=+300：" + JSON.stringify(r.right));
    ok(r.leg && r.leg.includes("共 4 次"), "旧 wait.n 兼容应显示共 4 次：" + r.leg);
  });
  t("project", "#421 hostBands：外租短租机租期截止（target=lease）到点前不画、过点起画、续租更新关闭旧区间、撤销关闭区间", () => {
    const r = run(P, `(() => { const E0 = EV;
      const runCase = evs => { EV = {...EV, events: {...EV.events, "srv-a": evs}}; const b = hostBands("srv-a"); return b.iv.filter(x => x.k === "deadline").map(x => [x.t0, x.t1, x.short, !!x.open]); };
      // 1) 到点前不画区间
      const before = runCase([{t: ${NOW - 2 * H}, kind: "override", msg: "租期截止", act: "add", okind: "deadline", target: "lease", until: null, at: ${NOW + H}}]);
      // 2) 过点后画 [at, NOW] 区间
      const active = runCase([{t: ${NOW - 2 * H}, kind: "override", msg: "租期截止", act: "add", okind: "deadline", target: "lease", until: null, at: ${NOW - 1800}}]);
      // 3) 续租更新为更晚 at：旧区间在续租事件时刻关闭，新区间未到点不画
      const renewed = runCase([
        {t: ${NOW - 2 * H}, kind: "override", msg: "租期截止", act: "add", okind: "deadline", target: "lease", until: null, at: ${NOW - 1800}},
        {t: ${NOW - 600}, kind: "override", msg: "租期截止更新", act: "add", okind: "deadline", target: "lease", until: null, at: ${NOW + 2 * H}}
      ]);
      // 4) 撤销（rm）：旧区间在撤销时刻关闭
      const removed = runCase([
        {t: ${NOW - 2 * H}, kind: "override", msg: "租期截止", act: "add", okind: "deadline", target: "lease", until: null, at: ${NOW - 1800}},
        {t: ${NOW - 300}, kind: "override", msg: "租期截止撤销", act: "rm", okind: "deadline", target: "lease", until: null, at: ${NOW - 1800}}
      ]);
      EV = E0; return {before, active, renewed, removed}; })()`);
    ok(JSON.stringify(r.before) === "[]", "到点前不画租期截止区间：" + JSON.stringify(r.before));
    ok(JSON.stringify(r.active) === JSON.stringify([[NOW - 1800, NOW, "租期截止", true]]), "过点后画租期截止区间：" + JSON.stringify(r.active));
    ok(JSON.stringify(r.renewed) === JSON.stringify([[NOW - 1800, NOW - 600, "租期截止", false]]), "续租更新应关闭旧区间：" + JSON.stringify(r.renewed));
    ok(JSON.stringify(r.removed) === JSON.stringify([[NOW - 1800, NOW - 300, "租期截止", false]]), "撤销应关闭区间：" + JSON.stringify(r.removed));
  });
  t("project", "ovrOf：读事件带的字段，只有文字的不认", () => {
    const r = run(P, `[ovrOf({t: 1, kind: "override", msg: "x", act: "add", okind: "drain", target: null, until: 5, at: 4}),
      ovrOf({t: 1, kind: "override", msg: "撤销临时指令：pause p0", act: "rm", okind: "pause", target: "p0"}), ovrOf({t: 1, kind: "override", msg: "临时指令：暂停 p0"})]`);
    ok(r[0].act === "add" && r[0].until === 5 && r[0].at === 4, JSON.stringify(r[0]));
    ok(r[1].act === "rm" && r[1].okind === "pause" && r[1].target === "p0", JSON.stringify(r[1]));
    ok(r[2] === null, JSON.stringify(r[2]));
  });
  t("project", "项目页顶栏反馈和嵌入状态", () => {
    ok(run(P, "embedState().now") === NOW);
    run(P, "BUSY = true; render()"); has(app(P), 'role="status"><span class="sm mut">采集中…');
    ok(run(P, "embedState().busy"));
    run(P, 'BUSY = false; OFFLINE = "ECONNREFUSED"; render()');
    has(app(P), `显示的是 ${run(P, `tsNear(${NOW})`)} 的数据`); run(P, "OFFLINE = null");
  });
  t("project", "刷新不冲掉输入：正文里选着字时 redraw 只记 PENDING", () => {
    run(P, 'SEL_T = Date.now(); getSelection = () => ({isCollapsed: false, anchorNode: {}}); document.getElementById("app").contains = () => true; lastDraw = 0; redraw()');
    ok(run(P, "PENDING") === true && run(P, "lastDraw") === 0);
    run(P, "SEL_T = Date.now() - SEL_HOLD - 1; lastDraw = 0; redraw()"); ok(run(P, "PENDING") === false && run(P, "lastDraw") > 0, "选区放久了仍挡着重画（#66）");
    run(P, "SEL_T = Date.now(); lastDraw = 0; redraw()"); ok(run(P, "PENDING") === true);
    run(P, 'getSelection = () => ({isCollapsed: true, anchorNode: null}); document.getElementById("app").contains = () => false; redraw()');
    ok(run(P, "PENDING") === false && run(P, "lastDraw") > 0);
    run(P, 'document.activeElement = {closest: s => s.includes("select") ? {} : null}; lastDraw = 0; redraw()'); ok(run(P, "PENDING") === true);
    run(P, "document.activeElement = document.body; redraw()"); ok(run(P, "PENDING") === false);
  });
  t("project", "时间线：全部视图没有任务时范围照样有限", () => {
    run(P, 'LS.set("tl", "all"); TL.v = null'); const r = run(P, "tlRange()"); ok(Number.isFinite(r.t0) && r.t1 > r.t0);
    ok(run(P, "TL.cfg.all()").every(Number.isFinite));
    run(P, "D.jobs = []; D.attempts = []"); ok(run(P, "TL.cfg.all()").every(x => x === null));
    const r2 = run(P, "tlRange()"); ok(Number.isFinite(r2.t0) && r2.t1 > r2.t0, JSON.stringify(r2));
    run(P, "render()"); clean(app(P), "没有任务时");
  });
}

function registerProjectCompact(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  const PJM = J("project_many.json");
  t("compact", "计划项多：完成的全收进一行（项数、任务数、配色小方块），只列未完成的", () => {
    const A = pjCtx(PJM, EVN), h = app(A); clean(h, "大量并行");
    const g = cardOf(h, "计划项"), [top, fold] = g.split('<details class="gdone"');
    ok((top.match(/class="grow"/g) || []).length === 4, "外面应只列 4 个没完成的计划项");
    has(fold, "已完成 26 项 · 286 个任务<span class=\"sqs\">", "收起那一行"); ok(!fold.includes("一天前就跑完的"), "多的时候不该再写一天前");
    ok((fold.split("</summary>")[0].match(/class="gsq"/g) || []).length === 26, "每项一个小方块");
    has(tips(fold), "计划项多于 8 个，完成的都收在这里", "悬停");
    const B = pjCtx(PJ, EVN), gb = cardOf(app(B), "计划项");          // 正常快照 4 个计划项：照旧只收一天前的（old_ 没有任务，算一天前）
    has(gb, "已完成 1 项 · 3 个任务（一天前就跑完的）");
  });
  /* ---------- 收起行的小方块（#115）：每格自己的悬停、按跑完时刻排、点一格定位 ---------- */
  t("gsq", "每格一个悬停（名字、完成数、几点跑完）；整行只一句话；配色重复也认得出", () => {
    const A = pjCtx(PJM, EVN), {sm} = sqOf(app(A));
    const sqTips = [...sm.matchAll(/class="gsq"[^>]*data-tip="([^"]*)"/g)].map(m => m[1]);
    ok(sqTips.length === 26 && new Set(sqTips).size === 26, "每格的悬停应各不相同：" + sqTips.length);
    const g = PJM.groups.find(x => x.id === "p1_v03_");
    has(sqTips.join("\n"), `p1_v03_*\n完成 11/11 · ${run(A, `ts(${finOf(PJM, g)})`)} 跑完\n点一下定位到下面那一行`, "一格的悬停");
    const colors = new Set([...sm.matchAll(/class="gsq"[^>]*style="background:([^"]*)"/g)].map(m => m[1]));
    ok(colors.size < 26, "快照应有重复的配色：" + colors.size);
    const sumTip = /<summary [^>]*data-tip="([^"]*)"/.exec(sm)[1];
    ok(!sumTip.includes("\n") && sumTip.includes("移到小方块上看那一项"), "整行悬停应缩成一句话：" + sumTip);
    ok(!sumTip.includes("p1_v"), "整行悬停不再列各项");
  });
  t("gsq", "按跑完时刻从早到晚排，展开后的列表同一顺序", () => {
    const A = pjCtx(PJM, EVN), folded = sqOf(app(A));
    ok(folded.rows.length === 0, "折叠态 .gdl 应懒渲染为空");
    run(A, 'SS.set("gdone", true); render()');
    const {ids, rows} = sqOf(app(A));
    const want = PJM.groups.filter(g => g.status === "完成").sort((a, b) => finOf(PJM, a) - finOf(PJM, b)).map(g => g.id);
    ok(JSON.stringify(ids) === JSON.stringify(want), "方块顺序：" + ids.slice(0, 5).join(","));
    ok(JSON.stringify(rows) === JSON.stringify(want), "列表顺序：" + rows.slice(0, 5).join(","));
    ok(JSON.stringify(ids) !== JSON.stringify([...ids].sort()), "快照里跑完的先后应与编号错开");
  });
  t("gsq", "多于上限只画最近跑完的那些，最前面一个“…”写着更早的几项", () => {
    const A = pjCtx(PJM, EVN); run(A, 'COMPACT.sq = 10; SS.set("gdone", true); render()');
    const {sm, ids, rows} = sqOf(app(A));
    ok(ids.length === 10 && JSON.stringify(ids) === JSON.stringify(rows.slice(-10)), "应是最后 10 个：" + ids.join(","));
    ok(rows.length === 26, "展开列表照样列全"); has(tips(sm), "更早跑完的还有 16 项，点开看");
    ok(sm.indexOf("…") < sm.indexOf("data-gsq"), "“…”在最前面");
  });
  t("gsq", "点一格：展开列表、滚到那一行并闪一下；触屏第一次点只看悬停，再点同一格才定位", () => {
    const A = pjCtx(PJM, EVN);
    run(A, `var ROW = {cls: new Set(), sc: 0, scrollIntoView() { this.sc++; }}; ROW.classList = {add: c => ROW.cls.add(c), remove: c => ROW.cls.delete(c)};
      var DET = {open: false, q: null, querySelector(s) { this.q = s; return ROW; }};
      document.querySelector = s => s === "details.gdone" ? DET : null;`);
    ok(run(A, 'gsqClick("p1_v03_")') === true, "鼠标：点一下就定位");
    ok(run(A, "DET.open") === true && run(A, 'SS.get("gdone", false)') === true, "应展开并记住");
    ok(run(A, "DET.q") === '[data-gid="p1_v03_"]' && run(A, "ROW.sc") === 1 && run(A, 'ROW.cls.has("hl")'), "应滚到那一行并闪");
    run(A, 'matchMedia = () => ({matches: true}); DET.open = false; ROW.sc = 0; render()');
    has(tips(sqOf(app(A)).sm), "再点一下定位到下面那一行", "触屏的悬停文字");
    ok(run(A, 'gsqClick("p1_v03_")') === false && run(A, "DET.open") === false && run(A, "ROW.sc") === 0, "触屏第一次只显示悬停");
    ok(run(A, 'gsqClick("p1_v04_")') === false, "换一格又是第一次");
    ok(run(A, 'gsqClick("p1_v04_")') === true && run(A, "DET.open") === true, "再点同一格才定位");
    run(A, 'document.querySelector = () => null'); ok(run(A, 'gsqClick("p1_v04_") || gsqClick("p1_v04_")') === false, "没有收起行时什么都不做");
  });
  t("compact", "在跑的多：运行中按计划项分组、一个任务一行，不画速度小图；没在跑的车道合成一行", () => {
    const A = pjCtx(PJM, EVN), r = cardOf(app(A), "运行中");
    has(r, 'data-rv="compact" class="on"', "缺省紧凑"); has(r, "11 个", "卡头写在跑数");
    ok((r.match(/class="jr"/g) || []).length === 11, "每个在跑任务一行");
    ok(!r.includes('class="mini"') && !r.includes("速度 · 近"), "紧凑视图不该画速度小图");
    const heads = [...r.matchAll(/<summary [^>]*>[\s\S]*?<b class="ell">(.*?)<\/b>/g)].map(m => m[1]);
    ok(JSON.stringify(heads) === JSON.stringify(["p1_v26_*", "p1_v27_*", "未分组"]), "组按最早结束排：" + JSON.stringify(heads));
    has(r, `6 个在跑 · 最早 ${run(A, `tsNear(${NOW + 4 * 60})`)} 结束`, "组头");
    has(r, '<span class="mono ell">s0</span>', "任务名去掉计划项前缀"); has(r, "超估时 +6 分钟"); has(r, "⏸ 已等 20 分钟", "占位任务");
    has(tips(r), "速度 现在 1.5 · 近 4 分钟 均 1.4 步/分", "速度放悬停");
    has(r, "另有 2 条车道没在跑：等待 1 · 暂停 1"); has(tips(r), "车道 13 · m12：已暂停：临时指令 pause", "悬停逐条列车道状态");
  });
  t("compact", "没在跑那一行的车道类别与悬停同一个判断（laneKind）：队列进程在、又在等资源的算排队（#86）", () => {
    const A = pjCtx(PJM, EVN);
    run(A, 'Object.assign(D.lanes.find(l => l.waiting && l.unfinished && !D.jobs.some(j => j.lane === l.id && j.status === "running")), {alive: true, pid: 4321}); render()');
    const r = cardOf(app(A), "运行中");
    has(r, "另有 2 条车道没在跑：排队 1 · 暂停 1", "计数与悬停应同序：alive 在 waiting 前"); has(tips(r), "队列在跑（PID 4321）");
  });
  t("compact", "「未分组」组头的最早结束不算占位任务；占位任务紧凑行的悬停与详细视图同一句（#86）", () => {
    const A = pjCtx(PJM, EVN), r = cardOf(app(A), "运行中");
    const un = r.slice(r.indexOf('data-rg=""'));
    has(un, '<b class="ell">未分组</b><span class="sm mut nw">1 个在跑</span>', "只有占位任务的组头不该写最早几点结束");
    ok(!tips(un).includes("结束"), "组头悬停也不该把占位任务的放行当结束");
    has(tips(r), "hold_merge（"); has(tips(r), `估时 ${run(A, "dur(3600)")}（等条件放行，实际可长可短）`, "没写依赖的占位任务悬停写估时");
  });
  t("compact", "手动切回「详细」存本机，回到原来的样子；组头收起的存这一次浏览", () => {
    const A = pjCtx(PJM, EVN);
    run(A, 'LS.set("runview", "full"); render()'); const r = cardOf(app(A), "运行中");
    has(r, 'data-rv="full" class="on"'); ok(!r.includes('class="jr"'), "详细视图不该有紧凑行"); has(r, "速度 · 近", "详细视图有速度小图");
    run(A, 'LS.set("runview", "compact"); SS.set("rclosed", ["p1_v26_"]); render()');
    const r2 = cardOf(app(A), "运行中"); has(r2, '<details class="rgrp" data-rg="p1_v26_" >', "收起的组"); has(r2, '<details class="rgrp" data-rg="p1_v27_" open>', "别的组照开");
  });
  t("compact", "不到阈值（正常快照）：没有切换，照旧详细；恶意字符串强制紧凑时都转义", () => {
    const A = pjCtx(PJ, EVN), r = cardOf(app(A), "运行中");
    ok(!r.includes("data-rv") && !r.includes('class="jr"'), "正常快照不该触发紧凑视图"); has(r, "进度 · 速度");
    const E = pjCtx(PJE, EVE); run(E, "COMPACT.run = 0; COMPACT.groups = 0; render()"); const h = app(E);
    clean(h, "恶意快照的紧凑视图"); ok(h.includes('class="jr"') && h.includes("gdone"), "应走紧凑视图");
  });
  t("project", "计划项与运行中布局防不等高留白与全宽多任务排布（#758）", () => {
    // 1) CSS 规则：.cols 顶对齐不拉长；.cols.stack 全宽单列；全宽下紧凑 .rjobs 与详细 .rfull 自适应多列、窄屏回单列
    ok(/\.cols\s*\{[^}]*align-items:\s*start/s.test(pgHtml), ".cols 应设置 align-items: start 避免短卡片拉长留白");
    ok(/\.cols\.stack\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/s.test(pgHtml), "应定义 .cols.stack 全宽单列样式");
    ok(/\.cols\.stack\s+\.rjobs\s*\{[^}]*repeat\(auto-fill,\s*minmax\(/s.test(pgHtml), "全宽紧凑模式组内任务容器 .rjobs 应采用自适应多列网格");
    ok(/\.cols\.stack\s+\.rfull\s*\{[^}]*repeat\(auto-fill,\s*minmax\(/s.test(pgHtml), "全宽详细模式任务容器 .rfull 应采用自适应多列网格");
    const mob = pgHtml.slice(pgHtml.indexOf("@media (max-width: 760px)"));
    ok(/\.cols\.stack\s+\.rjobs\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/s.test(mob), "窄屏下 .cols.stack .rjobs 应退回单列");
    ok(/\.cols\.stack\s+\.rfull\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/s.test(mob), "窄屏下 .cols.stack .rfull 应退回单列");
    // 2) 正常快照（双侧体量接近）：保持并排 .cols，不加 stack
    const N0 = pjCtx(PJ, EVN), h0 = app(N0);
    has(h0, '<div class="cols">', "正常快照双侧接近时应保持并排 .cols");
    ok(!h0.includes('class="cols stack"'), "正常快照不应触发 .cols.stack");
    // 3) 少计划项（≤ 2）+ 多在跑任务（4 个）：自动加 .cols.stack 全宽上下排布，且详细模式包在 .rfull 里
    const mkRun = i => ({id: `run_${i}`, est_min: 30, status: "running", start_ts: NOW - 600, elapsed_min: 10, remaining_min: 20, eta_ts: NOW + 1200,
      eta_source: "清单估时", dur_min: 30, lane: PJ.lanes[0].id, hold: false, group: "g1_", speed: []});
    const S1 = JSON.parse(JSON.stringify(PJ));
    S1.groups = [{id: "g1_", label: "g1_*", color: "#2f6fdd", status: "运行中", total: 4, done: 0, running: 4, failed: 0, queued: 0, eta_ts: NOW + 1200, ratios: []}];
    S1.jobs = [1, 2, 3, 4].map(mkRun);
    const A1 = pjCtx(S1, EVN), h1 = app(A1); clean(h1, "少计划项多在跑");
    has(h1, '<div class="cols stack">', "可见计划项 ≤ 2 且在跑 ≥ 4 时应自动切 .cols.stack");
    has(h1, '<div class="rfull">', "详细模式任务列表应包裹在 .rfull 中以便全宽多列铺开");
    // 4) 双侧接近（3 个可见计划项 + 4 个在跑任务）：保持并排 .cols
    const S2 = JSON.parse(JSON.stringify(S1));
    S2.groups.push(
      {id: "g2_", label: "g2_*", color: "#1D9E75", status: "排队中", total: 2, done: 0, running: 0, failed: 0, queued: 2, eta_ts: NOW + 2400, ratios: []},
      {id: "g3_", label: "g3_*", color: "#a86400", status: "排队中", total: 2, done: 0, running: 0, failed: 0, queued: 2, eta_ts: NOW + 3600, ratios: []},
    );
    const A2 = pjCtx(S2, EVN), h2 = app(A2);
    has(h2, '<div class="cols">', "可见计划项 3 行且在跑 4 个时双侧接近，应保持并排 .cols");
    ok(!h2.includes('class="cols stack"'), "3 计划项 + 4 在跑不应切 stack");
    // 5) 高并发快照（PJM，11 个在跑 ≥ 8）：自动加 .cols.stack，紧凑模式包 .rjobs，切详细模式包 .rfull
    const AM = pjCtx(PJM, EVN), hm = app(AM); clean(hm, "高并发全宽紧凑");
    has(hm, '<div class="cols stack">', "在跑 ≥ 8 时应自动切 .cols.stack");
    has(hm, '<div class="rjobs">', "紧凑模式组内任务应包裹在 .rjobs 容器中");
    run(AM, 'LS.set("runview", "full"); render()');
    const hmFull = app(AM); clean(hmFull, "高并发全宽详细");
    has(hmFull, '<div class="cols stack">', "切回详细视图仍保持 .cols.stack");
    has(hmFull, '<div class="rfull">', "高并发详细视图应包裹在 .rfull 中");
    // 6) 仅单侧卡片存在（无计划项或无车道）：自动加 .cols.stack 全宽展开
    const NoG = pjCtx({...PJ, groups: []}, EVN);
    has(app(NoG), '<div class="cols stack">', "无计划项仅运行中时应全宽 .cols.stack");
    const NoL = pjCtx({...PJ, lanes: [], jobs: []}, EVN);
    has(app(NoL), '<div class="cols stack">', "无车道仅计划项时应全宽 .cols.stack");
  });
}

function registerProjectStorageAndPools(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("escape", "恶意项目快照与事件：转义", () => {
    const E = pjCtx(PJE, EVE); run(E, 'LS.get = (k, d) => k === "filter" ? "all" : d; render()');
    const h = app(E); ok(!raw(h), "项目页没转义"); has(h, BADESC);
    for (const s of ["题", "任务", "行", "组", "主机", "检", "盘", "道", "告警", "碑"]) has(h, s + BADESC, s);
    for (const s of ["目录", "写", "顶"]) has(tips(h), s + BADESC, "本项目占用的悬停：" + s);
    const hb = run(E, 'hostBands("srv-a")'); ok(hb.iv.some(x => x.text.includes("事" + BAD)), "hostBands 的提示是纯文字，经 tip() 再转义");
    run(E, 'LS.set("tl", "all"); TL.v = null; render()'); ok(!raw(app(E)), "全部视图");
  });
  t("project", "本项目占用（#53）：项目快照的 storage，按项目根下的一级目录列占用与增量、删掉的、写得多的任务；涨得快标色；没有 storage 不画", () => {
    const A = pjCtx(PJ, EVN), h = app(A), tp = tips(h);
    has(h, "本项目占用 53.1 GiB · 24 小时 +32.6 · 本地 15.8 GiB");
    has(h, 'style="color:var(--warn);font-weight:600">本项目占用', "burst 时标色");
    has(tp, "本项目在共享盘上（/data/share/me/proj-a；");
    has(tp, "cache  39.1 GiB · 24 小时 +30.7 · 7 天 +36.3");
    has(tp, "项目根下的文件  0.9 GiB · 24 小时 0 · 7 天 0");
    has(tp, "tmp_old（已删）  7 天 −4.7"); has(tp, "还有 1 个目录没扫到");
    has(tp, "alpha_train_s0  +6.9 GiB（cache +6.4）"); has(tp, "alpha_probe_s9  +0.2 GiB（out +0.2） · 还在等重扫");
    has(tp, "共享盘剩 205 GiB，按近 24 小时约 6.3 天满");
    ok((h.match(/本项目占用/g) || []).length === 1, "共享盘只在第一台主机写一次");
    const B = pjCtx({...PJ, storage: undefined}, EVN), hb = app(B); clean(hb, "旧快照没有 storage"); ok(!hb.includes("本项目占用"), "没有 storage 也画了占用");
  });
  t("sparse", "项目缺省快照：探针失败、已归还、缺清单、没有任务、暂时没实验", () => {
    const Q = pjCtx(PJS, {colors: {}, events: {}, occ: {}}); const h = app(Q); clean(h, "项目页");
    has(h, "已归还"); has(h, run(Q, "noWorkLabel()")); has(h, "采集超时"); has(h, "没跑完");
    has(h, `<div class="v">—</div>`, "全部完成没有预计");
    const Q2 = pjCtx(PJS, {}); clean(app(Q2), "events 为空对象");
  });
  t("sparse", "车道都收起了（#117：清单都跑完一天以上，快照里一条车道、一个任务也没有，主机还在）：照常画、标暂时没实验", () => {
    const Q = pjCtx({...PJS, lanes: [], jobs: [], alerts: []}, {colors: {}, events: {}, occ: {}}); const h = app(Q); clean(h, "项目页");
    has(h, run(Q, "noWorkLabel()")); has(h, "采集超时", "主机照列");
    run(Q, 'LS.get = (k, d) => k === "filter" ? "all" : d; render()'); clean(app(Q), "任务明细筛全部");
  });
  t("project", "项目页的算力池（#24、#671）：池里没有这个项目的共享清单时顶栏不列它，不画进时间线，资源小图不画它", () => {
    const C = pjCtx(PJ, EVN), h = app(C);
    ok(!h.includes("等迁进共享队列"), "部署那次的迁移删了：顶栏不再写等迁移");
    const pl = '{id: "pq/jobs/p.txt", host: "pool", pool: true, label: "车道 1", queue: "jobs/p.txt", root: "/data/me/proj-a/pq"}';
    ok(run(C, `laneName(${pl}, D.hosts)`) === "算力池 车道 1 · p", "池车道名前写算力池");
    ok(run(C, `laneName(${pl}, [{id: "srv-a"}, {id: "pool", pool: true, label: "算力池"}])`) === "算力池 车道 1 · p", "只有一台真主机时池车道也写算力池");
    ok(run(C, 'laneName(D.lanes.find(l => l.host === "srv-a"), [{id: "srv-a"}, {id: "pool", pool: true, label: "算力池"}])') === "车道 1 · q1", "算力池不算进几台主机");
    ok(!h.includes("共享清单 0 条"), "没有共享清单时不写“共享清单 0 条”");
    run(C, "drawTimeline()"); const tl = el(C, "tlbox").innerHTML;
    ok(![...tl.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].some(m => m[1].includes("算力池") || m[1] === "车道 1 · p"), "时间线不该有算力池行（#89）");
    ok(!tl.includes("不在图上"), "时间线下不再写池里待放");
    const rc = run(C, "resourcesCard()");
    ok(!rc.includes("</span> 算力池</b>"), "资源小图不该画算力池"); has(rc, "srv-h", "项目主机照常画");
    ok(run(C, 'hostShort(D.hosts.find(h => h.pool))') === "算力池", "短名");
  });
  t("project", "项目页共有算力池主机统一标签（#251、#690 U3a）：顶栏、资源卡经 hostTags 一处生成池标签，时间线表头复用 poolBadgeSvg，非池主机不受影响且转义恶意字符", () => {
    const C = pjCtx(PJ, EVN), h = app(C);
    const top = run(C, "topline()"), rc = run(C, "resourcesCard()");
    has(top, 'class="badge b-pool tag-sm" data-tag-k="tenancy" data-tip="所属共有算力池：A6000 共有池">池·A6000 共有池</span>', "顶栏入池主机应经 hostTags 展示统一池标签且悬停含池名");
    ok((top.match(/class="badge b-pool\b/g) || []).length === 1, "顶栏只有入池主机 srv-h 出池标签");
    has(rc, 'class="badge b-pool" data-tag-k="tenancy" data-tip="所属共有算力池：A6000 共有池">池·A6000 共有池</span>', "资源卡标题处应经 hostTags 展示统一池标签且悬停含池名");
    ok((rc.match(/class="badge b-pool\b/g) || []).length === 1, "资源卡只有入池主机 srv-h 出池标签");
    run(C, "drawTimeline()");
    const tl = el(C, "tlbox").innerHTML;
    has(tl, '<g class="pbadge-svg" data-tip="所属共有算力池：A6000 共有池">', "时间线入池主机表头应展示紧凑池角标且悬停含池名");
    ok((tl.match(/class="pbadge-svg"/g) || []).length === 1, "时间线只有入池主机 srv-h 出池角标");
    has(tips(tl), "srv-h\n所属共有算力池：A6000 共有池", "时间线主机表头悬停应写明所属共有池名称");
    ok(!tips(tl).includes("srv-a（A6000）\n所属共有算力池"), "未入池主机 srv-a 不应带共有池提示");
    // 时间线折线悬停读数（srv-h 补一个采样以触发 TLH 命中）
    const H2 = pjCtx({...PJ, history: [...PJ.history, {t: NOW - 600, host: "srv-h", ok: true, util: [80], busy: [80], cpu_pct: 3.0}, {t: NOW - 300, host: "srv-h", ok: true, util: [80], busy: [80], cpu_pct: 3.0}]}, EVN);
    run(H2, "drawTimeline()");
    const hov = run(H2, '(() => { const b = document.getElementById("tlbox"); b.getBoundingClientRect = () => ({left: 0, width: 800}); return tlHostHover({dataset: {thost: "srv-h"}}, {clientX: TL.g.L + TL.g.PW * 0.5}); })()');
    has(hov, "srv-h（共有算力池：A6000 共有池）", "时间线折线悬停应带所属共有池名称");
    // 恶意字符串转义
    const E = pjCtx(PJE, EVE), eh = app(E);
    clean(eh, "evil 共有池小角标");
    has(eh, `data-tip="所属共有算力池：池${BADESC}"`, "evil 共有池名称在悬停提示中应正确转义");
    run(E, "drawTimeline()");
    const etl = el(E, "tlbox").innerHTML;
    clean(etl, "evil 时间线共有池小角标");
    has(etl, `class="pbadge-svg" data-tip="所属共有算力池：池${BADESC}"`, "evil 时间线池角标应正确转义");
    // 工作台首页：紧凑模式在共有池分组下不重复贴「池·xxx」胶囊（#833），卡片模式复用同一套 hostTags 完整展示
    const ovSnap = JSON.parse(JSON.stringify(OV));
    ovSnap.hosts[0].pool_id = "shared"; ovSnap.hosts[0].pool_label = "A6000 共有池"; ovSnap.hosts[0].pool_exclusive = true;
    delete ovSnap.hosts[0].tags;
    const ovC = accCtx(ovSnap, ADMIN_ME);
    const ovHome = run(ovC, 'homeHostsCard({hostMode: "compact"})');
    ok(!ovHome.includes('class="badge b-pool'), "工作台首页紧凑模式在共有池分组下不应重复贴池胶囊");
    const ovCard = run(ovC, 'homeHostsCard({hostMode: "card"})');
    has(ovCard, 'class="badge b-pool" data-tag-k="tenancy" data-tip="所属共有算力池：A6000 共有池（独占，请经池入口提交）">池·A6000 共有池</span>', "工作台首页主机卡片模式应复用 hostTags 并在悬停说明独占/开放");
    ok((ovCard.match(/class="badge b-pool\b/g) || []).length === 1, "工作台首页主机卡片模式只有入池主机出池标签");
  });
  t("project", "项目页 CPU 占用监控（#208）：顶部 CPU 卡片展示核数/配额与限流，时间线主机行同轴叠画不同颜色 CPU 折线与图例、悬停读数，兼容旧快照", () => {
    const C = pjCtx(PJ, EVN), h = app(C);
    has(h, "CPU 占用", "顶部指标区应有 CPU 占用卡片");
    has(h, "12.4/17 核（73%）", "有配额主机应展示 核数/配额（百分比）");
    has(h, "限流 29%", "限流主机应给出限流提示");
    has(h, "1.1 核（7%）", "无配额主机应展示核数与按可用核数换算的百分比");
    has(h, "配额 8 核（3%）", "缺失 cpu 字段的旧快照主机应向后兼容");
    run(C, "drawTimeline()");
    const tl = el(C, "tlbox").innerHTML, tk = el(C, "tlkey").innerHTML;
    has(tl, 'stroke="var(--accent)"', "时间线应保留蓝色 GPU 折线");
    has(tl, 'stroke="var(--cpu)"', "时间线主机行应同轴叠画青绿色 CPU 折线");
    has(tl, 'class="tl-h" data-thost="srv-a"', "时间线主机行应有折线悬停命中层");
    has(tk, "GPU 利用率", "图例应精简为短词 GPU 利用率");
    has(tk, "整机 GPU 利用率（蓝底蓝线", "图例悬停应含 GPU 折线颜色说明");
    has(tk, "CPU 占用（青绿线）", "图例应写明 CPU 折线为青绿线");
    has(tk, "整机 CPU 占用率（青绿线", "图例悬停应写明 CPU 折线详细说明");
    // 悬停主机表头折线区域应返回 GPU + CPU 读数
    const hov = run(C, '(() => { const b = document.getElementById("tlbox"); b.getBoundingClientRect = () => ({left: 0, width: 800}); return tlHostHover({dataset: {thost: "srv-a"}}, {clientX: TL.g.L + TL.g.PW * 0.25}); })()');
    has(hov, "GPU 利用率", "悬停应含 GPU 读数"); has(hov, "CPU 占用", "悬停应含 CPU 读数"); has(hov, "此刻 CPU 12.4/17 核（73%）", "悬停应含此刻 CPU 读数");
    // 长窗口（7 天）应使用 cpu_hourly 正常画出 CPU 折线；悬停在无采样断档区时不得用视窗跨度误填数小时前的旧值
    run(C, 'LS.set("tl", "week"); drawTimeline()');
    has(el(C, "tlbox").innerHTML, 'stroke="var(--cpu)"', "7 天视图应由 cpu_hourly 画出 CPU 折线");
    const gapSnap = {...PJ, history: [], util_hourly: {"srv-a": [[NOW - 24 * H, 80.0], [NOW - 12 * H, 70.0]]}, cpu_hourly: {"srv-a": [[NOW - 24 * H, 50.0], [NOW - 12 * H, 60.0]]}};
    const G = pjCtx(gapSnap, EVN); run(G, 'LS.set("tl", "week"); drawTimeline()');
    const gapHov = run(G, `(() => { const b = document.getElementById("tlbox"); b.getBoundingClientRect = () => ({left: 0, width: 800}); const t = ${NOW - 18 * H}; const x = TL.g.L + (t - TL.g.t0) / (TL.g.t1 - TL.g.t0) * TL.g.PW; return tlHostHover({dataset: {thost: "srv-a"}}, {clientX: x}); })()`);
    has(gapHov, "该时刻无 GPU / CPU 采样", "7 天视图断档空白区悬停不应误填数小时前旧值：" + gapHov);
    ok(!gapHov.includes("GPU 利用率") && !gapHov.includes("CPU 占用"), "断档空白区悬停混入了旧采样：" + gapHov);
    // 兼容旧快照：删掉 hosts[].cpu 与 cpu_hourly 不报错、不漏 NaN/undefined
    const oldSnap = {...PJ, cpu_hourly: undefined, hosts: PJ.hosts.map(x => { const y = {...x}; delete y.cpu; return y; })};
    const O2 = pjCtx(oldSnap, EVN); clean(app(O2), "旧快照项目页");
  });
}

function registerProjectMultiHost259(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "多主机（8 台/16 卡）承载力优化（#259）：摘要模式、异常前置、悬停收敛、顶栏按池聚合、时间线筛选、HIST_MAP 与资源卡折叠", () => {
    // 构造 8 台虚拟双卡主机（16 卡）：前 6 台属 pool-alpha（其中 node-1 正常、node-2..6 正常，node-7 限流告警、node-8 高占用；另加 1 台同池离线、1 台同池借用）
    const mkHost = (i, extra = {}) => ({
      id: `node-${i}`, label: `node-${i}`, ok: true, pool_label: "pool-alpha",
      gpus: [
        {index: 0, name: "SimGPU-80G", util: 10 + i * 8, mem_used: i <= 2 ? 78000 : i <= 5 ? 36000 : 2000, mem_total: 81920, temp: 55 + i, power: 180, power_limit: 350},
        {index: 1, name: "SimGPU-80G", util: 15 + i * 7, mem_used: i === 1 ? 76000 : i <= 4 ? 32000 : 1500, mem_total: 81920, temp: 52 + i, power: 160, power_limit: 350},
      ],
      busy: [
        {now: 10 + i * 8, m10: 10 + i * 8, h1: 10 + i * 8, cov: 3600},
        {now: 15 + i * 7, m10: 15 + i * 7, h1: 15 + i * 7, cov: 3600},
      ],
      cpu: {used: 4 + i, quota: 16, pct: 25 + i * 5, thr: 0, throttled: false, throttle_alert: false},
      gpu_procs: [{pid: 1000 + i, mem: (10 + i) * 1024, cmd: `python train.py --node ${i}`}, {pid: 2000 + i, mem: (5 + i) * 1024, cmd: `python eval.py --node ${i}`}],
      mounts: [{label: "数据盘", path: "/data", avail_gb: 500, total_gb: 1000, used_pct: 50, min_gb: 50}],
      ...extra,
    });
    const hosts = [];
    for (let i = 1; i <= 8; i++) {
      const extra = i === 7 ? {cpu: {used: 15.2, quota: 16, pct: 95, thr: 42, throttled: true, throttle_alert: true, throttle_for: 720}}
        : i === 8 ? {cpu: {used: 14.4, quota: 16, pct: 90, thr: 0, throttled: false, throttle_alert: false}}
        : {};
      hosts.push(mkHost(i, extra));
    }
    // 再加 1 台同池离线机、1 台同池借用机，验证异常/借用单独前置不进聚合胶囊
    hosts.push({id: "node-off", label: "node-off", ok: false, error: "SSH 超时", pool_label: "pool-alpha", gpus: [], mounts: []});
    hosts.push(mkHost(9, {id: "node-brw", label: "node-brw", borrow: {holder: "PEER", until: NOW + 3600}, pool_label: "pool-alpha", gpus: [], gpu_procs: [], cpu: {used: 2, quota: 16, pct: 12}}));

    const history = [];
    for (let k = 12; k >= 1; k--) {
      const t = NOW - k * 600;
      for (let i = 1; i <= 8; i++) {
        history.push({t, host: `node-${i}`, ok: true, busy: [10 + i * 8, 15 + i * 7], cpu_pct: i === 7 ? 95 : i === 8 ? 90 : 25 + i * 5});
      }
      history.push({t, host: "node-1", ok: false, busy: [0, 0], cpu_pct: 0}); // ok:false 应被 HIST_MAP 跳过
    }
    const lanes = [], jobs = [];
    for (let i = 1; i <= 8; i++) {
      const lid = `lane-${i}`;
      const running = i <= 3;
      lanes.push({id: lid, label: `车道 ${i}`, host: `node-${i}`, type: "gpu_queue", alive: running, pid: running ? 3000 + i : null, managed: true, total: 2, done: running ? 0 : 2, failed: 0, unfinished: running ? 1 : 0});
      jobs.push({
        id: `job_${i}`, lane: lid, group: "g1", hold: false,
        status: running ? "running" : "done",
        start_ts: NOW - 3600, end_ts: running ? null : NOW - 1200, eta_ts: running ? NOW + 3600 : NOW - 1200,
        est_min: 120, dur_min: 120, dur_src: "清单估时", elapsed_min: 60, remaining_min: 60, eta_source: "清单估时",
      });
    }
    const S8 = {
      id: "proj-scale", title: "多机压测项目", generated: NOW, interval: 120, refresh: 60,
      thresholds: {stale_s: 420}, alerts: [], markers: [],
      groups: [{id: "g1", label: "实验组 A", color: "#2f6fdd", status: "运行中", total: 8, done: 5, running: 3, queued: 0, failed: 0, ratios: []}],
      gpu_mine: {util: 71.2, card_s: 117000, n: 12},
      hosts, lanes, jobs, history, attempts: [],
    };
    const A = pjCtx(S8, {events: {}, occ: {}, colors: {}});
    const h = app(A);
    clean(h, "8 台 16 卡项目页");

    // 1. 顶栏按池聚合：pool-alpha 有 7 台正常在线（node-1..6 + node-8，node-7 因 throttle_alert 前置），离线/借用/限流告警前置单列
    const top = h.split('<div class="kpis">')[0];
    has(top, 'class="badge b-pool tag-sm"', "聚合摘要应复用 hostTags 池标签");
    has(top, "池·pool-alpha</span> · 7台", "同池 >= 2 台正常在线应按池聚合为紧凑药丸");
    has(tips(top), "共有算力池：pool-alpha（7 台在线）", "聚合悬停含池摘要");
    has(tips(top), "node-1：在线", "聚合悬停含完整主机清单");
    has(tips(top), "node-6：在线", "聚合悬停含完整主机清单");
    const idxOff = top.indexOf("node-off"), idxBrw = top.indexOf("借 PEER"), idxThr = top.indexOf("node-7"), idxAgg = top.indexOf("池·pool-alpha</span> · 7台");
    ok(idxOff > 0 && idxBrw > 0 && idxThr > 0 && idxAgg > 0, "离线、借用、限流告警与聚合胶囊都应出现");
    ok(idxOff < idxAgg && idxBrw < idxAgg && idxThr < idxAgg, "离线、借用与限流告警主机应排在聚合胶囊之前");

    // 2. 顶部三张资源卡：多机摘要模式
    const kpiHtml = h.slice(h.indexOf('<div class="kpis">'), h.indexOf('<div class="card" style="margin-top:10px">'));
    const cards = kpiHtml.split('<div class="kpi"').slice(1).map(s => '<div class="kpi"' + s);
    const gpuCard = cards.find(c => c.includes("GPU 利用率 · 16 卡"));
    const memCard = cards.find(c => c.includes("显存 · 16 卡"));
    const cpuCard = cards.find(c => c.includes("CPU 占用 · 9 台"));
    ok(gpuCard && memCard && cpuCard, "三张多机资源卡都应存在");

    // GPU 卡：包络带 + 极值摘要 + 24h 本项目利用率保底；悬停为精简摘要，点击弹层完整展示全部 16 卡无截断（#733）
    has(gpuCard, 'class="ch-band"', "GPU 卡 16 卡应画包络带");
    has(gpuCard, "高 node-8·0 74% · 低 node-1·0 18%", "GPU 卡应给精简极值摘要");
    has(gpuCard, "本项目近 24 小时 71%", "GPU 卡必须保底保留本项目近 24 小时利用率");
    has(tips(gpuCard), "点击查看完整明细", "GPU 卡悬停应提示点击查看完整明细");
    ok(!tips(gpuCard).includes("… 另 4 卡"), "GPU 卡悬停不再堆砌并截断逐卡列表");

    // GPU 卡无本项目任务在跑时：保底保留「本项目没有任务在跑」提示
    const S8Idle = {...S8, jobs: S8.jobs.map(j => ({...j, status: "done", end_ts: NOW - 600}))};
    const AI = pjCtx(S8Idle, {events: {}, occ: {}, colors: {}});
    const hIdle = app(AI);
    has(hIdle, "本项目没有任务在跑：是别的项目或进程在用", "多机摘要模式下必须保底保留非本项目在跑提示");
    has(hIdle, "本项目近 24 小时 71%", "多机摘要模式下非本项目在跑与 24h 利用率共存于 2 行内");

    // 显存卡：16 卡（> 4 卡）用总进度条 .meter 而非 .segs，且展示紧凑分桶摘要与紧/宽余量；悬停为精简摘要，点击弹层展示全部 16 卡与 16 进程无截断（#733）
    ok(!memCard.includes('class="segs"') && memCard.includes('class="meter"'), "> 4 卡显存卡应切换总进度条而非逐卡分段条");
    has(memCard, "满 3", "显存卡应统计满载(>90%)卡数");
    has(memCard, "用 6 · 闲 7", "显存卡应统计在用与空闲卡数");
    has(memCard, "紧 ", "显存卡应显示余量最紧");
    has(tips(memCard), "满载(&gt;90%) 3 · 在用 6 · 空闲 7", "显存卡悬停应写明分桶完整口径");
    has(tips(memCard), "点击查看完整明细", "显存卡悬停应提示点击查看完整明细");
    ok(!tips(memCard).includes("… 另 4 卡") && !tips(memCard).includes("… 另 4 个进程"), "显存卡悬停不再堆砌并截断列表");

    // CPU 卡：限流/高占用主机强制前置，绝不被前 6 台正常主机挤出 2 行，且叠画异常折线
    has(cpuCard, 'class="ch-band"', "CPU 卡 ≥ 4 台应画包络带");
    has(cpuCard, 'stroke="var(--bad)"', "CPU 限流告警主机应叠画红色异常线");
    has(cpuCard, 'stroke="var(--warn)"', "CPU 高占用主机应叠画橙色异常线");
    has(cpuCard, "1 台限流（node-7）", "限流主机必须前置显示");
    has(cpuCard, "1 台高占用（node-8）", "高占用主机必须前置显示");
    has(cpuCard, "高 node-7 95% · 低 借 PEER 12%", "CPU 卡第二行应给精简极值摘要");

    // 3. chartHover 悬停收敛：16 卡超 12 行截断 + 平均/最小/最大摘要行
    const svgId = /svg class="ch" id="(ch\d+)"/.exec(gpuCard)[1];
    const hov = run(A, `chartHover({id: "${svgId}", getBoundingClientRect: () => ({left: 0, width: 300}), querySelector: () => ({setAttribute() {}})}, {clientX: 250})`);
    has(hov, "平均 ", "包络图悬停首行应含平均摘要");
    has(hov, "… 另 4 项，其余见下方资源区", "chartHover 超 12 项应截断并提示见下方资源区");

    // 4. 少机模式（2 台）同台主机三卡同色（唯一常量 CC）
    const S2 = {...S8, hosts: S8.hosts.slice(0, 2).map(x => ({...x, gpus: x.gpus.slice(0, 1), busy: x.busy.slice(0, 1)})), lanes: S8.lanes.slice(0, 2), jobs: S8.jobs.slice(0, 2)};
    const A2 = pjCtx(S2, {events: {}, occ: {}, colors: {}});
    const h2 = app(A2);
    const k2 = h2.slice(h2.indexOf('<div class="kpis">'), h2.indexOf('<div class="card" style="margin-top:10px">')).split('<div class="kpi"').slice(1);
    const g2 = k2.find(c => c.includes("GPU 利用率")), c2 = k2.find(c => c.includes("CPU 占用"));
    has(g2, 'background:var(--accent)"></span> node-1', "2 台模式 GPU 卡 node-1 用 CC[0]");
    has(c2, 'background:var(--accent)"></span> node-1', "2 台模式 CPU 卡 node-1 与 GPU 卡同色");
    has(g2, 'background:#E86A17"></span> node-2', "2 台模式 GPU 卡 node-2 用 CC[1]");
    has(c2, 'background:#E86A17"></span> node-2', "2 台模式 CPU 卡 node-2 与 GPU 卡同色");

    // 5. 时间线轻量主机筛选（#259/#1162：≤2 台不显示；3–5 台直接内联胶囊；≥6 台切单层自绘单选弹出面板，无原生 <select>）
    run(A, "drawTimeline()");
    const bar0 = el(A, "tlbar").innerHTML;
    has(bar0, 'data-fmenu="tlhost"', "≥ 6 台时间线应提供单层主机筛选弹出按钮");
    ok(!bar0.includes("<select"), "≥ 6 台时间线不应使用原生 <select>");
    ok(!bar0.includes('data-tlhf='), "≥ 6 台不应在弹出按钮旁重复平铺内联胶囊");
    const tlBtn = {dataset: {fmenu: "tlhost"}, disabled: false, closest(s) { return s.includes("[data-fmenu]") || s === ".fmw" ? this : null; }};
    fire(A, "click", tlBtn);
    const barOpen = el(A, "tlbar").innerHTML;
    has(barOpen, 'data-fmq="tlhost"', "8 台主机（10 选项 > 8）展开后应自动带搜索框");
    has(barOpen, 'data-fmopt="tlhost" data-fmval="all"', "展开态应含全部主机选项");
    has(barOpen, 'data-fmopt="tlhost" data-fmval="run"', "展开态应含仅运行中选项");
    has(barOpen, "仅运行中 (3)", "展开态应含仅运行中计数");
    fire(A, "click", {dataset: {fmopt: "tlhost", fmval: "run"}, disabled: false, closest(s) { return s.includes("[data-fmopt]") || s === ".fmw" ? this : null; }});
    const tlRun = el(A, "tlbox").innerHTML;
    has(tlRun, 'data-thost="node-1"', "仅运行中应保留运行中主机");
    ok(!tlRun.includes('data-thost="node-5"'), "仅运行中应过滤掉无运行任务的空闲主机");
    run(A, 'LS.set("tlhost", "h:node-6"); drawTimeline()');
    const tlOne = el(A, "tlbox").innerHTML;
    has(tlOne, 'data-thost="node-6"', "单台筛选应仅保留选中主机");
    ok(!tlOne.includes('data-thost="node-1"'), "单台筛选应隐藏其他主机");
    // 无运行中任务时选「仅运行中」给出可一键恢复的空态提示
    run(AI, 'LS.set("tlhost", "run"); drawTimeline()');
    has(el(AI, "tlbox").innerHTML, 'data-tlhf="all"', "无运行中主机时应给出切回全部的提示");
    // 3–5 台（S4）显示直接内联胶囊按钮（全部 / 仅运行中 / 各主机）
    const S4 = {...S8, hosts: S8.hosts.slice(0, 4), lanes: S8.lanes.slice(0, 4), jobs: S8.jobs.slice(0, 4)};
    const A4 = pjCtx(S4, {events: {}, occ: {}, colors: {}});
    run(A4, "drawTimeline()");
    const bar4 = el(A4, "tlbar").innerHTML;
    has(bar4, 'class="gfilt tl-hfilt"', "3–5 台时间线应使用直接内联胶囊筛选");
    has(bar4, 'data-tlhf="all"', "内联胶囊应含全部选项");
    has(bar4, 'data-tlhf="run"', "内联胶囊应含仅运行中选项");
    has(bar4, 'data-tlhf="h:node-1"', "内联胶囊应含单机选项");
    ok(!bar4.includes('data-fmenu="tlhost"'), "3–5 台不应切弹出菜单");
    // ≤ 2 台（S2）不显示主机筛选
    run(A2, "drawTimeline()");
    ok(!el(A2, "tlbar").innerHTML.includes("data-fmenu=") && !el(A2, "tlbar").innerHTML.includes("data-tlhf="), "≤ 2 台不显示时间线主机筛选");

    // 6. HIST_MAP 预索引与 setData 重建
    ok(run(A, 'HIST("node-1").length === 12 && HIST("node-1") === HIST_MAP.get("node-1")'), "初始化应预建 HIST_MAP 并跳过 ok:false");
    run(A, 'setData({...D, history: [{t: NOW - 60, host: "node-1", ok: true, busy: [50, 50], cpu_pct: 40}]})');
    ok(run(A, 'HIST("node-1").length === 1 && HIST("node-2").length === 0'), "setData 应重建 HIST_MAP");

    // 7. 独立项目页 ≥ 4 台主机时底部资源卡默认折叠并提示告警主机；< 4 台保持展开
    has(h, '<details class="res" data-lazy="res"><summary>资源 · 10 台主机', "独立页 ≥ 4 台主机资源卡应默认折叠且懒渲染");
    has(h, "3 台有告警（node-7、node-8、node-off）", "折叠摘要应标出告警台数与主机名");
    ok(!h2.includes('<details class="res"'), "独立页 < 4 台主机资源卡保持默认展开");
  });
}

function registerProjectScaleAndDetails(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "项目页可用算力收口与范围外活跃主机标记（#417）：范围外活跃主机展示「范围外」徽章且不随池折叠、移除旧「已还 N 台」尾巴、空范围显示友好空态", () => {
    const oosHost = {...PJ.hosts[0], id: "srv-oos", label: "srv-oos（范围外）", out_of_scope: true, pool_id: "shared", pool_label: "A6000 共有池"};
    const deadRet = {id: "srv-dead", label: "srv-dead", ok: false, returned: NOW - 86400, error: "已归还"};
    const mkPool = i => ({...PJ.hosts[0], id: `p-${i}`, label: `p-${i}`, pool_id: "shared", pool_label: "A6000 共有池", borrow: null, tags: undefined});
    const S = {...PJ, hosts: [oosHost, deadRet, ...[1, 2, 3, 4, 5].map(mkPool)]};
    const C = pjCtx(S, EVN);
    const top = run(C, "topline()"), rc = run(C, 'SS.set("resOpen", true); resourcesCard()');
    clean(top, "范围外顶栏"); clean(rc, "范围外资源卡");
    has(top, '<span class="badge b-warn"', "顶栏范围外活跃主机应有警告徽章");
    has(top, ">范围外</span>", "顶栏范围外活跃主机应标「范围外」");
    has(top, "池·A6000 共有池</span> · 5台", "正常池主机 >= 2 台照常聚合，范围外主机不计入正常池聚合");
    ok(!top.includes("已还 1 台"), "顶栏不再展示旧的「已还 N 台」僵尸尾巴");
    has(rc, "srv-oos（范围外）", "资源卡展示范围外活跃主机");
    has(rc, ">范围外</span>", "资源卡范围外活跃主机同样复用「范围外」徽章");
    // 空可用算力范围：顶栏与资源区均显示清晰空态，不出现空串或 NaN
    const SE = pjCtx({...PJ, hosts: [], lanes: [], jobs: [], alerts: []}, {events: {}, occ: {}, colors: {}});
    const topE = run(SE, "topline()"), rcE = run(SE, "resourcesCard()");
    clean(topE, "空范围顶栏"); clean(rcE, "空范围资源卡");
    has(topE, "暂无可用主机", "空范围顶栏应显示「暂无可用主机」");
    has(rcE, "当前可用算力范围内暂无活跃主机。", "空范围资源卡应显示空态提示");
    // 范围外主机已从 D.hosts 移除，但其已完成的历史车道仍保留在 D.lanes 且任务无显式 host：时间线应通过 lane.host 保留入口，点「全部」可见
    const SH = pjCtx({
      ...PJ,
      hosts: [PJ.hosts[0]],
      lanes: [{id: "old/jobs.txt", label: "车道 1", host: "srv-removed", type: "gpu_queue", total: 1, done: 1, failed: 0, unfinished: 0}],
      jobs: [{id: "done_job", lane: "old/jobs.txt", status: "done", start_ts: NOW - 1800, end_ts: NOW - 600}],
    }, {events: {}, occ: {}, colors: {}});
    run(SH, 'LS.set("tlall", true); drawTimeline()');
    const tlRemoved = el(SH, "tlbox").innerHTML;
    has(tlRemoved, ">srv-removed</text>", "已从 D.hosts 移除但保留历史车道的主机应在时间线中可见");
    has(tlRemoved, "done_job", "历史车道已完成任务应在时间线中可见");
  });
  t("project", "项目页时间线 othersRow 兼容普通用户脱敏 occ（#442/#1187/#1235）：成员稳定配色、无 null/undefined，支持 person 与无 t1", () => {
    const anonEv = {
      events: {},
      occ: {
        "srv-a": [
          {p: null, n: "他人占用", person: "Bob", lane: null, t0: NOW - 5400, t1: NOW - 2400, g: [0], st: "done", other: true},
          {p: null, n: "他人占用", person: "Bob", lane: null, t0: NOW - 1800, t1: NOW + 900, g: [0], st: "run", other: true},
          {p: null, n: "他人占用", person: "Dave", lane: null, t0: NOW - 1200, g: [1], st: "run", other: true},
          {p: null, n: "他人占用", lane: null, t0: NOW + 900, t1: NOW + 2400, g: [], st: "plan", other: true},
        ],
      },
      colors: {"proj-a": "#378ADD"},
      person_colors: {Bob: "#E06D2B", Dave: "#7C5CE0"},
    };
    const C = pjCtx(PJ, anonEv);
    run(C, "drawTimeline()");
    const tl = el(C, "tlbox").innerHTML;
    clean(tl, "项目页脱敏 othersRow 时间线");
    const bobCol = run(C, `personColor("Bob")`), daveCol = run(C, `personColor("Dave")`);
    ok(bobCol === "#E06D2B" && daveCol === "#7C5CE0", "项目页应优先消费 EV.person_colors：" + bobCol + "," + daveCol);
    has(tl, `fill="${bobCol}"`, "项目页 othersRow 有 person 的历史与在跑条应按成员稳定色渲染");
    has(tl, `fill="${daveCol}"`, "项目页 othersRow 中 Dave 应按其成员稳定色渲染");
    has(tl, 'fill="url(#hatch)"', "项目页 othersRow 无 person 的匿名条仍保留中性灰斜纹");
    const pjLeg = el(C, "tllegend").innerHTML;
    has(pjLeg, `background:${bobCol}`, "项目页时间线顶部图例应展示 Bob 成员色圆点");
    has(pjLeg, `background:${daveCol}`, "项目页时间线顶部图例应展示 Dave 成员色圆点");
    has(pjLeg, "tl-oth-leg", "项目页时间线顶部图例存在无名占用时应展示灰斜纹他人占用");
    has(tl, "他人占用", "项目页 othersRow 无 person 时应回退「他人占用」");
    has(tl, "Bob", "项目页 othersRow 有 person 时应展示成员名");
    const tipStr = tips(tl);
    has(tipStr, "他人占用", "项目页 othersRow 提示应含他人占用");
    has(tipStr, "Bob", "项目页 othersRow 提示应含成员名 Bob");
    has(tipStr, "Dave", "项目页 othersRow 提示应含无 t1 的成员名 Dave");
    has(tipStr, "暂无预计结束", "项目页 othersRow 无 t1 应显示暂无预计结束");
    ok(!tipStr.includes("null ·") && !tipStr.includes("null [CPU]") && !tipStr.includes("null 他人占用") && !tipStr.includes("情况：null"), "项目页脱敏 othersRow 提示不得拼出 null：" + tipStr);
    ok(!tl.includes("null ·") && !tl.includes("null [CPU]") && !tl.includes("null 他人占用"), "项目页脱敏 othersRow 标签不得拼出 null");
  });
  t("project", "项目页多机顶栏同池 >= 2 折叠、单机短名与 KPI 显存 > 4 卡摘要（#473）", () => {
    const mkG = (i, used, tot = 49152) => ({index: i, name: "SimGPU-48G", util: 20 + i * 10, mem_used: used, mem_total: tot, temp: 55, power: 180, power_limit: 300});
    const hosts = [
      {id: "win-34", label: "34（RTX 3090 原生 Win）", ok: true, gpus: [mkG(0, 45000)], busy: [{i: 0, now: 61, m10: 61, h1: 61, cov: 3600}], cpu: {used: 4, quota: 16, pct: 25}, mounts: []},
      {id: "pool-1", label: "pool-1（A100 节点）", ok: true, pool_label: "共有池A", gpus: [mkG(0, 20000), mkG(1, 2000)], busy: [{i: 0, now: 40, m10: 40, h1: 40, cov: 3600}, {i: 1, now: 10, m10: 10, h1: 10, cov: 3600}], cpu: {used: 6, quota: 16, pct: 38}, mounts: []},
      {id: "pool-2", label: "pool-2（A100 节点）", ok: true, pool_label: "共有池A", gpus: [mkG(0, 20000), mkG(1, 1000)], busy: [{i: 0, now: 30, m10: 30, h1: 30, cov: 3600}, {i: 1, now: 0, m10: 0, h1: 0, cov: 3600}], cpu: {used: 5, quota: 16, pct: 31}, mounts: []},
      {id: "pool-3", label: "pool-3（A100 节点）", ok: false, error: "SSH 断线", pool_label: "共有池A", gpus: [], mounts: []},
      {id: "brw-1", label: "brw-1（借自 PEER）", ok: true, borrow: {holder: "PEER", until: NOW + 3600}, pool_label: "共有池A", gpus: [], cpu: {used: 1, quota: 8, pct: 12}, mounts: []},
    ];
    const S = {
      id: "proj-473", title: "多机精简测试", generated: NOW, interval: 120, refresh: 60,
      thresholds: {stale_s: 420}, alerts: [], markers: [], groups: [], hosts,
      lanes: [{id: "l1", label: "车道 1", host: "win-34", type: "gpu_queue", alive: true, pid: 2345, managed: true, total: 1, done: 0, failed: 0, unfinished: 1}],
      jobs: [{id: "j1", lane: "l1", status: "running", hold: false, start_ts: NOW - 600, eta_ts: NOW + 1800, est_min: 40, dur_min: 40, elapsed_min: 10, remaining_min: 30, eta_source: "清单估时"}],
      history: [], attempts: [],
    };
    const C = pjCtx(S, {events: {}, occ: {}, colors: {}});
    const h = app(C); clean(h, "#473 顶栏与 KPI");
    const top = h.split('<div class="kpis">')[0];
    // 1. 同池仅 2 台正常在线即折叠为紧凑药丸；离线与借用仍前置单列
    has(top, 'data-pool-jump="共有池A"', "同池 2 台正常在线即应折叠为可点击药丸");
    has(top, "池·共有池A</span> · 2台", "折叠药丸文案应为紧凑格式");
    has(tips(top), "共有算力池：共有池A（2 台在线）", "折叠药丸悬停应含逐台在线摘要");
    has(tips(top), "pool-1（A100 节点）：在线", "折叠药丸悬停应含完整主机名");
    ok(!top.includes("pool-1（A100 节点）</span>"), "折叠后的同池正常主机不应再单列在顶栏");
    ok(top.indexOf("pool-3") < top.indexOf("池·共有池A</span> · 2台") && top.indexOf("借 PEER") < top.indexOf("池·共有池A</span> · 2台"), "离线与借用主机应前置在折叠药丸之前，且借用主机顶栏统一用 hostShort 的「借 PEER」");
    has(tips(top), "brw-1（借自 PEER）", "借用主机完整 h.label 仍保留在悬停 tip 中");
    // 2. 顶栏单机用短名去掉括号备注，完整 h.label 放 tip，资源卡仍显示完整 h.label
    has(top, "> 34</span>", "顶栏单机应去掉括号内长备注");
    ok(!top.includes("RTX 3090 原生 Win</span>"), "顶栏正文不应出现括号备注");
    has(tips(top), "34（RTX 3090 原生 Win）", "完整 h.label 应保留在顶栏悬停 tip 中");
    has(run(C, 'SS.set("resOpen", true); resourcesCard()'), "34（RTX 3090 原生 Win）", "下方资源区展开后仍保留完整主机名");
    // 3. 点击聚合药丸自动展开 details.res 并定位
    let scrolled = false;
    run(C, 'document.querySelector = s => s === "details.res" ? {open: false} : null; document.querySelectorAll = () => [{dataset: {pool: "共有池A"}, scrollIntoView() { globalThis._sc473 = true; }}];');
    const jumpBtn = {dataset: {poolJump: "共有池A"}, matches: s => s.includes("[data-pool-jump]"), closest(s) { return s.includes("[data-pool-jump]") ? this : null; }};
    fire(C, "click", jumpBtn);
    ok(run(C, 'SS.get("resOpen", false) === true && globalThis._sc473 === true'), "点击聚合药丸应展开资源区并滚动定位");
    // 4. 5 卡（> 4 卡）显存 KPI 切换为总进度条 + 紧凑分桶摘要 + 紧/宽极值
    const kpiHtml = h.slice(h.indexOf('<div class="kpis">'), h.indexOf('<details class="res"'));
    const memCard = kpiHtml.split('<div class="kpi"').slice(1).map(s => '<div class="kpi"' + s).find(c => c.includes("显存 · 5 卡"));
    ok(memCard && !memCard.includes('class="segs"') && memCard.includes('class="meter"'), "5 卡（> 4 卡）显存卡应切换为总进度条");
    has(memCard, "满 1", "5 卡显存卡应展示紧凑分桶摘要");
    has(memCard, "用 2 · 闲 2", "5 卡显存卡应展示在用与空闲数");
    has(memCard, "紧 win-34 4G · 宽 pool-2·1 47G", "显存极值副标题应精简为「紧/宽」");
    const gpuCard = kpiHtml.split('<div class="kpi"').slice(1).map(s => '<div class="kpi"' + s).find(c => c.includes("GPU 利用率 · 5 卡"));
    has(gpuCard, "高 win-34 61% · 低 pool-2·1 0%", "GPU 极值副标题应精简为「高/低」");
  });
}

function registerProjectJobTable473(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "项目页任务明细优化（#473）：空车道隐藏、状态计数与关键词搜索、排障信息、分批展开/收起", () => {
    const lanes = [
      {id: "lane-a", label: "车道 A", host: "srv-a", type: "gpu_queue", alive: true, pid: 1234, managed: true, total: 68, done: 64, failed: 2, unfinished: 4},
      {id: "lane-b", label: "车道 B", host: "srv-a", type: "gpu_queue", alive: false, managed: true, total: 2, done: 2, failed: 0, unfinished: 0},
    ];
    const jobs = [
      {id: "train_run_1", lane: "lane-a", group: "g1", status: "running", progress: [120, 500], start_ts: NOW - 600, eta_ts: NOW + 1800, est_min: 40, dur_min: 40, elapsed_min: 10, remaining_min: 30, eta_source: "清单估时", artifact_dir: "out/run1", last_line: "step 120 loss=0.31"},
      {id: "train_fail_reason", lane: "lane-a", group: "g1", status: "failed", end_ts: NOW - 300, est_min: 20, dur_min: 20, fail_reason: "CUDA OOM at batch 8", last_line: "RuntimeError: out of memory"},
      {id: "train_fail_rc", lane: "lane-a", group: "g1", status: "failed", end_ts: NOW - 200, est_min: 20, dur_min: 20, rc: 137, last_line: "Killed"},
      {id: "train_wait_dep", lane: "lane-a", group: "g1", status: "queued", plan_start_ts: NOW + 1800, eta_ts: NOW + 3600, est_min: 30, dur_min: 30, after: [["proj-det", "train_run_1"], ["other-p", "prep_data"]]},
      ...Array.from({length: 64}, (_, i) => ({id: `hist_done_${String(i + 1).padStart(2, "0")}`, lane: "lane-a", group: "g1", status: "done", start_ts: NOW - (i + 2) * 600, end_ts: NOW - (i + 1) * 600, est_min: 10, dur_min: 10, actual_min: 10, artifact_dir: i === 55 ? "out/needle_dir" : ""})),
      {id: "b_done_1", lane: "lane-b", group: "g1", status: "done", start_ts: NOW - 3600, end_ts: NOW - 3000, est_min: 10, dur_min: 10, actual_min: 10},
      {id: "b_done_2", lane: "lane-b", group: "g1", status: "done", start_ts: NOW - 3000, end_ts: NOW - 2400, est_min: 10, dur_min: 10, actual_min: 10},
    ];
    const S = {
      id: "proj-det", title: "任务明细测试", generated: NOW, interval: 120, refresh: 60,
      thresholds: {stale_s: 420}, alerts: [], markers: [],
      groups: [{id: "g1", label: "主实验", color: "#2f6fdd", status: "运行中", total: 70, done: 66, running: 1, queued: 1, failed: 2, ratios: []}],
      hosts: [PJ.hosts[0]], lanes, jobs, history: [], attempts: [],
    };
    const C = pjCtx(S, {events: {}, occ: {}, colors: {}});
    ok(!app(C).includes('id="jdet-body"'), "默认折叠态不应构建任务明细重型 DOM");
    run(C, 'SS.set("jobsOpen", true); render()');
    const h0 = app(C); clean(h0, "任务明细默认未完成视图");
    // 1. 状态按钮补计数 + 隐藏 0 匹配车道（lane-b 全是 done，在 open 视图下应隐藏）
    has(h0, 'data-f="open" class="on">未完成 (4)<', "未完成按钮应带计数");
    has(h0, 'data-f="all" class="">全部 (70)<', "全部按钮应带计数");
    has(h0, 'data-f="failed" class="">失败 (2)<', "失败按钮应带计数");
    has(h0, 'data-lane="lane-a"', "有匹配任务的车道应渲染");
    ok(!h0.includes('data-lane="lane-b"'), "0 匹配车道应被隐藏，不空表刷屏");
    has(h0, "另有 1 条车道无匹配", "应展示隐藏车道数提示");
    // 2. 现有列内补齐排障信息：progress、fail_reason、退出码、after 依赖
    has(h0, "120/500", "运行中有 progress 应在状态旁展示 step/total");
    has(h0, "CUDA OOM at batch 8", "失败行应优先展示 fail_reason");
    has(h0, "退出码 137 · Killed", "无 fail_reason 的失败行应展示退出码");
    has(h0, "等 train_run_1、other-p 的 prep_data", "排队带 after 依赖的行应展示「等 <依赖>」");
    // 3. 关键词搜索（按产物目录匹配）+ 局部刷新 + 0 匹配统一空态
    run(C, 'SS.set("jq", "needle_dir"); LS.set("filter", "all"); render()');
    const hSearch = app(C);
    has(hSearch, 'data-f="all" class="on">全部 (1)<', "关键词搜索应同步更新状态按钮计数");
    has(hSearch, 'id="job-hist_done_56"', "关键词搜索应匹配产物目录");
    ok(!hSearch.includes('id="job-train_run_1"'), "不匹配关键词的任务应被过滤");
    run(C, 'SS.set("jq", "no_such_keyword_xyz"); render()');
    const hEmpty = app(C);
    has(hEmpty, "没有符合条件的任务（可切换状态或清空搜索）", "全无匹配时应展示统一空态");
    ok(!hEmpty.includes("另有 "), "全无匹配时不应再拼隐藏车道尾巴");
    // 搜索框聚焦时受 editing("app") 保护，15 秒轮询 redraw() 暂缓重绘
    run(C, 'document.activeElement = {tagName: "INPUT", type: "search", closest(s) { return s.includes("input") ? this : null; }}; PENDING = false; redraw();');
    ok(run(C, 'PENDING === true'), "搜索框聚焦时 redraw 应被 editing 拦住并记 PENDING");
    run(C, 'document.activeElement = null;');
    // 4. 分批展开（默认 12，每次 +50）与收起
    run(C, 'SS.set("jq", ""); LS.set("filter", "all"); render()');
    const hAll1 = app(C);
    has(hAll1, 'data-more="lane-a">再显示 50 个（剩余 56）<', "默认 12 条，68 条任务应提示再显示 50 个（剩余 56）");
    ok(!hAll1.includes('data-less="lane-a"'), "未展开时不应显示收起按钮");
    const moreBtn = {dataset: {more: "lane-a"}, matches: s => s.includes("[data-more]"), closest(s) { return s.includes("[data-more]") ? this : null; }};
    let rrCount = 0;
    run(C, 'const _rr519 = rerender; globalThis._rr519Cnt = 0; rerender = () => { globalThis._rr519Cnt++; return _rr519(); };');
    fire(C, "click", moreBtn);
    const hAll2 = el(C, "jdet-body").innerHTML;
    has(hAll2, 'data-more="lane-a">再显示 6 个（剩余 6）<', "点击一次 +50 后应局部刷新 #jdet-body 显示 62 条，剩余 6 条");
    has(hAll2, 'data-less="lane-a">收起<', "展开后应提供收起按钮");
    ok(run(C, "globalThis._rr519Cnt === 0"), "分页按钮应走 patchJobDetails 局部刷新，不触发整页 rerender");
    fire(C, "click", moreBtn);
    const hAll3 = el(C, "jdet-body").innerHTML;
    ok(!hAll3.includes('data-more="lane-a"'), "全部展开后不再显示再显示按钮");
    has(hAll3, 'data-less="lane-a">收起<', "全部展开后仍保留收起按钮");
    const lessBtn = {dataset: {less: "lane-a"}, matches: s => s.includes("[data-less]"), closest(s) { return s.includes("[data-less]") ? this : null; }};
    fire(C, "click", lessBtn);
    has(el(C, "jdet-body").innerHTML, 'data-more="lane-a">再显示 50 个（剩余 56）<', "点击收起后应还原为默认 12 条");
    ok(run(C, "globalThis._rr519Cnt === 0"), "收起按钮同样不触发整页 rerender");
    // 5. #519：JOBS_BY_LANE 索引、CH 清理、折叠区 toggle 展开补渲染与搜索按帧刷新（#650）
    ok(run(C, 'JOBS_BY_LANE instanceof Map && jobsOf("lane-a").length === 68'), "setData/初始化应预建 JOBS_BY_LANE 索引");
    run(C, 'CH.staleKey = {dummy: true}; render();');
    ok(run(C, '!("staleKey" in CH)'), "render() 应清空旧 CH 引用");
    run(C, `
      globalThis._jqTimers = []; globalThis._jqFrames = [];
      setTimeout = (fn, ms) => { globalThis._jqTimers.push({fn, ms}); return globalThis._jqTimers.length; };
      clearTimeout = () => {};
      requestAnimationFrame = fn => { globalThis._jqFrames.push(fn); return globalThis._jqFrames.length; };
    `);
    const inp = {value: "needle_dir", closest: s => s.includes("[data-jq]") ? inp : null};
    fire(C, "input", inp); fire(C, "input", inp);
    // #650：不等停手，下一帧就筛；同一帧里连敲的合成一次
    ok(run(C, 'globalThis._jqTimers.length === 0 && globalThis._jqFrames.length === 1'), "搜索框 input 应排到下一帧、不走定时器防抖，同一帧连敲只排一次");
    run(C, 'globalThis._jqFrames[0]()');
    has(el(C, "jdet-body").innerHTML, 'id="job-hist_done_56"', "下一帧应局部刷新匹配结果");
    // 折叠区展开补渲染（hydrateLazy）
    const lazyJobs = {open: true, dataset: {lazy: "jobs"}, removed: false, body: {innerHTML: ""}, matches: s => s === "details",
      removeAttribute(k) { if (k === "data-lazy") { delete this.dataset.lazy; this.removed = true; } },
      querySelector(s) { return s.includes(".lazy-body") ? this.body : null; }};
    fire(C, "toggle", lazyJobs);
    ok(lazyJobs.removed && lazyJobs.body.innerHTML.includes('id="jdet-body"'), "details.jobs 首次展开 toggle 应按需补渲染内部 DOM");
  });

}

function registerProjectHistoryAndOps(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "降采样快照带 history_step 时，chart/summaryChart/hostSeries 按 history_step 计算断档门槛不误断且真实掉线仍断开（#504）", () => {
    const t0 = NOW - 3600;
    // interval=30 但 history_step=240：相邻点间隔 240s（远大于 30*3.5=105s，但小于 240*3.5=840s）应连续不断；间隔 1000s 应断开
    const hist = [
      {t: t0, host: "srv-a", ok: true, util: [80], busy: [80], cpu_pct: 40},
      {t: t0 + 240, host: "srv-a", ok: true, util: [82], busy: [82], cpu_pct: 42},
      {t: t0 + 480, host: "srv-a", ok: true, util: [84], busy: [84], cpu_pct: 44},
      {t: t0 + 1480, host: "srv-a", ok: true, util: [60], busy: [60], cpu_pct: 30},
      {t: t0 + 1720, host: "srv-a", ok: true, util: [62], busy: [62], cpu_pct: 32},
    ];
    const DS = {...PJ, interval: 30, history_step: 240, history: hist};
    const A = pjCtx(DS, EVN);
    ok(run(A, "histStep()") === 240, "histStep 应取 max(interval, history_step)");
    const svg = run(A, `chart({series: [{name: "g", color: "#2f6fdd", pts: HIST("srv-a").map(p => [p.t, p.busy[0]])}], t0: ${t0}, t1: ${NOW}, ymax: 100, area: false})`);
    const m = svg.match(/<path d="([^"]+)" fill="none"/);
    ok(m && (m[1].match(/M/g) || []).length === 2, `应恰有 2 段折线（前 3 点连续、1000s 后真实断档另起一段），实际：${m?.[1]}`);
    const hs = run(A, `hostSeries(HIST("srv-a"), [], p => p.busy[0], {t0: ${t0}, t1: ${NOW}}, false)`);
    ok(hs.segs.length === 2 && hs.segs[0].length === 3 && hs.segs[1].length === 2, `hostSeries 分段不对：${JSON.stringify(hs.segs.map(s => s.length))}`);
    const sumSvg = run(A, `summaryChart([{name: "srv-a", pts: HIST("srv-a").map(p => [p.t, p.busy[0]])}], {t0: ${t0}, t1: ${NOW}})`);
    clean(sumSvg, "降采样 summaryChart");
    has(sumSvg, "<path", "降采样 summaryChart 应正常产出路径");
  });

  ta("project", "首屏同步渲染不等待 events.json，按时间线窗口按需拉取 ?days=N 且切窗口清 ETag（#509）", async () => {
    const P = mkCtx(pgSrc, PJ, {filename: "page.js"});
    // 1. 启动时立即同步渲染（即使 events.json 尚未 resolve）
    ok(P.document.getElementById("app").innerHTML.includes("时间线"), "LIVE 模式下首屏应同步完成渲染，不应等待 events.json");
    // 2. 验证默认近景窗口拉取 events.json?days=2，切 7 天补拉 days=7，切回近景不重发，切全部补拉 days=30
    run(P, `
      CALLS = []; TL_DRAWS = 0;
      const _draw0 = drawTimeline;
      drawTimeline = () => { TL_DRAWS++; return _draw0(); };
      EVOK = false; EV_DAYS = 0; EV_INFLIGHT = 0; etagClear();
      fetch = (u, o) => {
        if (String(u).includes("api/overview/occ.json")) {
          return Promise.resolve({
            ok: true, status: 200,
            headers: {get: k => k.toLowerCase() === "etag" ? '"occ-empty"' : null},
            json: async () => ({project: "proj-a", occ: {}, days: 30, generated: D.generated}),
          });
        }
        CALLS.push([u, o?.headers?.["If-None-Match"] || null]);
        if (u === "events.json?days=2" && o?.headers?.["If-None-Match"] === '"e2"') {
          return Promise.resolve({ok: false, status: 304, headers: {get: () => '"e2"'}, json: async () => { throw new Error("304"); }});
        }
        const tag = u.includes("days=2") ? '"e2"' : u.includes("days=7") ? '"e7"' : '"e30"';
        return Promise.resolve({
          ok: true, status: 200,
          headers: {get: k => k.toLowerCase() === "etag" ? tag : null},
          json: async () => (${JSON.stringify(EVN)}),
        });
      };
    `);
    await run(P, "loadEvents()");
    ok(run(P, "CALLS.length === 1 && CALLS[0][0] === 'events.json?days=2' && EV_DAYS === 2 && EVOK"), "默认窗口应只拉 events.json?days=2：" + run(P, "JSON.stringify(CALLS)"));
    // 同窗口再次 loadEvents 应携带 If-None-Match 并命中 304
    const changed304 = await run(P, "loadEvents()");
    ok(!changed304 && run(P, "CALLS.length === 2 && CALLS[1][1] === '\"e2\"'"), "同窗口应带 ETag 并命中 304：" + run(P, "JSON.stringify(CALLS)"));
    // 切换到 7 天：自动触发 events.json?days=7 且不带旧 ETag，到达后局部刷新时间线
    run(P, `TL_DRAWS = 0; tlClick({dataset: {tl: "week"}})`);
    for (let i = 0; i < 20; i++) await Promise.resolve();
    ok(run(P, "CALLS.length === 3 && CALLS[2][0] === 'events.json?days=7' && CALLS[2][1] === null && EV_DAYS === 7"), "切 7 天应补拉 events.json?days=7 且清旧 ETag：" + run(P, "JSON.stringify(CALLS)"));
    ok(run(P, "TL_DRAWS >= 2"), "补拉完成后应局部重绘时间线");
    // 切回近景：已加载 7 天覆盖 2 天，不应重发请求
    run(P, `tlClick({dataset: {tl: "near"}})`);
    for (let i = 0; i < 10; i++) await Promise.resolve();
    ok(run(P, "CALLS.length === 3"), "切回更短窗口不应重复发请求：" + run(P, "JSON.stringify(CALLS)"));
    // 切换到全部（或拖动到 15 天前）：按需补拉 events.json?days=30
    run(P, `TL.v = {a: -20 * 86400, b: 3600}; drawTimeline()`);
    for (let i = 0; i < 20; i++) await Promise.resolve();
    ok(run(P, "CALLS.length === 4 && CALLS[3][0] === 'events.json?days=30' && CALLS[3][1] === null && EV_DAYS === 30"), "拖到 20 天前应补拉 events.json?days=30：" + run(P, "JSON.stringify(CALLS)"));
    // 3. 慢响应合并同窗口在途请求：首次 loadEvents 尚未完成时 poll() 复用在途 Promise，不递增 EV_REQ 作废它
    run(P, `
      TL.v = null; LS.set("tl", "near");
      EVOK = false; EV_DAYS = 0; EV_INFLIGHT = 0; EV_PROM = null; etagClear();
      SLOW_EV_CALLS = 0; SLOW_RESOLVE = null;
      fetch = u => {
        if (u.startsWith("snapshot.json")) {
          return Promise.resolve({ok: false, status: 304, headers: {get: () => null}, json: async () => ({})});
        }
        SLOW_EV_CALLS++;
        return new Promise(res => { SLOW_RESOLVE = () => res({ok: true, status: 200, headers: {get: () => '"e2s"'}, json: async () => (${JSON.stringify(EVN)})}); });
      };
      P1 = loadEvents();
      P2 = poll();
    `);
    for (let i = 0; i < 10; i++) await Promise.resolve();
    ok(run(P, "SLOW_EV_CALLS === 1"), "同窗口在途请求期间 poll() 应复用在途 Promise 而非重发：" + run(P, "SLOW_EV_CALLS"));
    run(P, "SLOW_RESOLVE()");
    await run(P, "Promise.all([P1, P2])");
    ok(run(P, "EVOK === true && EV_DAYS === 2 && EV_PROM === null"), "慢响应完成后应正常置位 EVOK 与 EV_DAYS");
  });
  t("project", "项目页存储 tooltip 按角色区分我的服务器 / 组内服务器（#549）", () => {
    const PUser = pjCtx(PJ, EVN);
    run(PUser, 'ME = {name: "pooluser", role: "user", admin: false, write: true}; render();');
    const hUser = app(PUser);
    clean(hUser, "#549 普通用户项目页");
    has(hUser, "按人看在我的服务器的「共享盘」");
    ok(!hUser.includes("按人看在组内服务器的「共享盘」"), "普通用户项目页存储提示不应写组内服务器");
    const PAdmin = pjCtx(PJ, EVN);
    run(PAdmin, 'ME = {name: "boss", role: "admin", admin: true, write: true}; render();');
    const hAdmin = app(PAdmin);
    clean(hAdmin, "#549 管理员项目页");
    has(hAdmin, "按人看在组内服务器的「共享盘」");
  });
  t("project", "项目页主机在途平台操作期间连不上展示温和操作徽标，不标红报错（#562）", () => {
    const M = JSON.parse(JSON.stringify(PJ));
    const h0 = M.hosts.find(x => !x.pool && !x.ephemeral && !x.returned);
    h0.ok = false;
    h0.stale = true;
    h0.last_ok = NOW - 120;
    h0.error = "ssh timeout";
    h0.op_kind = "maint";
    h0.op_label = "维护中";
    const Q = pjCtx(M, EVN);
    run(Q, 'SS.set("resOpen", true); render();');
    const h = app(Q);
    clean(h, "#562 项目页维护中");
    has(h, '<span class="badge b-warn', "项目页顶栏与资源卡应显示温和琥珀状态徽标");
    has(h, ">准备中</span>", "在途平台操作应归入全站统一 5 状态词「准备中」");
    has(tips(h), "维护中", "具体原因「维护中」应保留在悬停提示中");
    ok(!h.includes('style="color:var(--bad)">（显示 '), "操作中旧数据提示不应标红");
  });
}

function registerProjectSharedPool(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "#581 算力池共享清单：一条稳定的逻辑车道画在池那一组下，在跑的行写认领它的那台，失联的标冻结，待核验的不排", () => {
    const A = pjCtx(J("project_shared.json"), EVN), h = app(A); clean(h, "项目页");
    has(h, "算力池共享清单 1 条"); has(tips(h), "合计同时最多 2 行"); ok(!h.includes("等迁进"), "顶栏只写共享清单");
    ok(run(A, "awayText(D.jobs.find(j => j.id === 'sh_1'))") === "由 srv-a 认领", "在跑的行写认领它的那台");
    has(run(A, "awayText(D.jobs.find(j => j.id === 'sh_2'))"), "所有权冻结", "失联主机认领的行标冻结");
    ok(run(A, "stOf(D.jobs.find(j => j.id === 'sh_v'))[0]") === "待核验" && run(A, "stOf(D.jobs.find(j => j.id === 'sh_2'))[0]") === "冻结", "状态徽标");
    run(A, 'SS.set("jobsOpen", true); render()'); const hj = app(A); clean(hj, "任务明细"); has(hj, "待核验"); has(hj, "由 srv-a 认领");
    run(A, `TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);
    const tl = el(A, "tlbox").innerHTML; clean(tl, "时间线");
    const labs = [...tl.matchAll(/<text class="lab"[^>]*>(.*?)<\/text>/g)].map(m => m[1]);
    ok(labs.filter(x => x.includes("车道 1 · s")).length === 1, "共享清单只画一条车道：" + JSON.stringify(labs));
    for (const id of ["sh_1", "sh_2", "sh_3"]) ok((tl.match(new RegExp(`data-id="${id}"`, "g")) || []).length === 1, id + " 该画一次");
    ok(!tl.includes('data-id="sh_v"'), "待核验的没有预计时刻、不画");
    has(tips(tl), "算力池共享清单：池内各台逐行认领，全池同时最多 2 行", "行名悬停");
    has(tips(tl), "由 srv-a 认领（算力池共享清单，池内各台逐行认领）", "条的悬停");
    // #671 B4 同盘域 domain：顶栏、车道与条的悬停都写同盘，不写算力池、池内各台
    has(h, "同盘共享清单 1 条", "顶栏另列同盘共享清单"); ok(!h.includes("算力池共享清单 2 条"), "域的清单不算进算力池");
    has(tips(h), "同盘共享清单：同一共享盘上这个项目能用的几台逐行认领，par 是各台合计同时跑几行", "顶栏悬停写同盘");
    ok(labs.filter(x => x.includes("车道 1 · d")).length === 1, "域的共享清单也只画一条车道：" + JSON.stringify(labs));
    has(tips(tl), "同盘共享清单：同一共享盘上这个项目能用的几台逐行认领，各台合计同时最多 3 行", "域车道的行名悬停");
    has(tips(tl), "由 srv-a 认领（同盘共享清单，同一共享盘上这个项目能用的几台逐行认领）", "域任务条的悬停");
    has(tips(tl), "同盘共享清单\n同盘共享清单：同一共享盘上这个项目能用的几台逐行认领，不是一台主机", "域那一组的表头悬停");
    has(tips(tl), "算力池\n算力池共享清单：池内各台逐行认领，不是一台主机", "池那一组的表头悬停");
    ok(!tips(tl).includes("同盘共享清单\n蓝底蓝线") && !tips(tl).includes("算力池\n蓝底蓝线"), "伪主机的表头不写整机 GPU 与 CPU");
  });
  t("project", "#649 共享清单的失败尝试画在池那条逻辑车道上，不在认领它的成员下另起一行", () => {
    const d = J("project_shared.json"), sl = "ps/jobs/s.txt";
    // srv-m：池成员，本项目在它上面没有自己的车道；srv-b：本项目另有车道的成员。两台都有共享清单的失败尝试
    d.hosts.push({...d.hosts[0], id: "srv-m", label: "srv-m（池成员）", pool_id: "shared", pool_label: "共有算力池"});
    d.attempts = [...d.attempts, {name: "sh_x", lane: sl, t0: NOW - 2.5 * H, t1: NOW - 2.5 * H + 90, host: "srv-m"},
      {name: "sh_y", lane: sl, t0: NOW - 1.5 * H, t1: NOW - 1.5 * H + 60, host: "srv-b"}];
    const A = pjCtx(d, EVN), rows = [];
    run(A, "const __ts = tlShow; tlShow = (b, rs, o) => { __rows = rs.map(r => r.key); return __ts(b, rs, o); }");
    for (const all of [false, true]) {
      run(A, `LS.set("tlall", ${all}); TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);
      const keys = run(A, "__rows"), tl = el(A, "tlbox").innerHTML;
      clean(tl, "时间线");
      ok(!keys.includes("host:srv-m"), `池成员只因共享清单的尝试不该单列一组（显示全部=${all}）：` + JSON.stringify(keys));
      ok(keys.filter(k => k.endsWith(":" + sl)).length === 1 && keys.includes("lane:pool:" + sl), `共享清单只画池那一条（显示全部=${all}）：` + JSON.stringify(keys));
      rows.push(tl);
    }
    const tp = tips(rows[1]);
    // 尝试只有起止（collect._attempts），时长按 t1 - t0 算，不再写成「—」
    const dx = run(A, "dur(90)"), dy = run(A, "dur(60)");
    has(tp, `sh_x（${dx} · srv-m）`, "尝试画在池那条车道上，悬停写是哪台");
    has(tp, `sh_y（${dy} · ${run(A, "hostShort(hostOf(\"srv-b\"))")}）`, "在别的成员上的尝试同样画在池那条车道上：" + (tp.match(/.{0,80}sh_y.{0,40}/) || [""])[0]);
    ok(run(A, `rowAtt(D.lanes.find(l => l.id === "${sl}"), "srv-b").length`) === 0 && run(A, `rowAtt(D.lanes.find(l => l.id === "${sl}"), "pool").length`) === 2, "rowAtt 按 onRow 归到池那一行");
  });
  t("project", "Colab 池热卡在两种时间线视图中均只显示逻辑车道", () => {
    const d = J("project_shared.json"), id = "colab:demo", vm = "labmon-pool-demo", lid = id + ":jobs.txt";
    d.hosts.push({id, pool: true, label: "示例 Colab 池"}, {id: vm, ephemeral: true, ok: true, colab_pool: id});
    d.lanes.push({id: lid, host: id, type: "colab_pool", shared: id, pool: true, unfinished: 1});
    d.jobs.push({id: "trial", lane: lid, host: vm, status: "running", start_ts: NOW - 60});
    const c = pjCtx(d, EVN);
    for (const mode of ["lane", "host"]) {
      const rows = run(c, `(() => {
        LS.set("tlmode", "${mode}");
        return timelineShownHosts(NOW - 100, NOW + 100, {mode: tlMode(), showAll: true}).allShown
          .filter(([, ls]) => ls.some(l => l.id === "${lid}")).map(([h]) => h.id);
      })()`);
      ok(rows.length === 1 && rows[0] === id, "Colab 池车道归属错误 " + JSON.stringify(rows));
    }
  });
  t("project", "#732 项目页时间线「按车道 / 按主机」视图切换、池外借用机展开与共享清单表头提示", () => {
    // 1. 无共享清单的项目页：不出现「按车道 / 按主机」切换控件
    const Plain = pjCtx(PJ, EVN);
    run(Plain, "drawTimeline()");
    ok(!el(Plain, "tlbar").innerHTML.includes("data-tlmode"), "无共享清单时不显示视图切换控件");

    // 2. 共享清单 + 池成员 + 池外借用机 + 排队未认领 + 失败尝试 + 跨任务依赖
    const d = J("project_shared.json"), sl = "ps/jobs/s.txt";
    // 给池成员 srv-a / srv-b 补齐 caps.pool 与历史采样；新增池外借用机 srv-ext（带 borrow 与 lease_end、历史曲线）
    for (const h of d.hosts) {
      if (h.id === "srv-a" || h.id === "srv-b") {
        h.pool_id = "shared";
        h.pool_label = "共有算力池";
        h.caps = {source: "hosts", link: "ssh", ops: [], runner: "worker", home: ["shared", ""], disk_scan: "shared", claim: true, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none", tenancy: "public", keepalive: "none", pool: "shared"};
      }
    }
    d.hosts.push({
      id: "srv-ext", label: "srv-ext（池外借用）", ok: true,
      gpus: [{index: 0, name: "RTX", util: 65, mem_used: 8192, mem_total: 24576, temp: 60, power: 200, power_limit: 350}],
      cpu: {used: 4, quota: 16, cpus: 16, pct: 25},
      borrow: {holder: "组员乙", until: NOW + 2 * H},
      lease_end: NOW + 3 * H,
      caps: {source: "hosts", link: "ssh", ops: [], runner: "worker", home: ["shared", ""], disk_scan: "shared", claim: true, lifetime: "borrowed", deadline: true, billing: "none", platform_ops: "none", tenancy: "borrowed", keepalive: "none", pool: null},
    });
    d.history = [
      ...(d.history || []),
      {t: NOW - 3 * H, host: "srv-a", ok: true, busy: [80], cpu_pct: 40},
      {t: NOW - 1 * H, host: "srv-a", ok: true, busy: [90], cpu_pct: 55},
      {t: NOW - 3 * H, host: "srv-ext", ok: true, busy: [50], cpu_pct: 20},
      {t: NOW - 1 * H, host: "srv-ext", ok: true, busy: [70], cpu_pct: 35},
    ];
    // 增加池外借用机认领的已完成任务与失败尝试，以及跨机依赖 sh_1 -> sh_3
    d.jobs.push({
      id: "sh_ext_done", lane: sl, group: d.groups[0]?.id || "g1", status: "done",
      start_ts: NOW - 2.5 * H, end_ts: NOW - 1.5 * H, est_min: 60, actual_min: 60, host: "srv-ext",
    });
    const sh3 = d.jobs.find(j => j.id === "sh_3");
    if (sh3) sh3.deps = [[d.id, "sh_1"]];
    d.attempts = [...(d.attempts || []), {name: "sh_ext_fail", lane: sl, t0: NOW - 2.8 * H, t1: NOW - 2.7 * H, host: "srv-ext"}];

    const A = pjCtx(d, EVN);
    run(A, "const __ts = tlShow; tlShow = (b, rs, o) => { __rows = rs.map(r => r.key); return __ts(b, rs, o); }");
    run(A, `TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);

    // 2a. 默认「按车道」视图
    const barLane = el(A, "tlbar").innerHTML;
    has(barLane, 'data-tlmode="lane" class="on"', "默认选中按车道");
    has(barLane, 'data-tlmode="host"', "提供按主机切换按钮");
    const tlLane = el(A, "tlbox").innerHTML;
    clean(tlLane, "#732 按车道时间线");
    has(tlLane, "算力池 +借 组员乙", "按车道表头提示池外借用机短名");
    const tipLane = tips(tlLane);
    ok(!tipLane.includes("卡与 CPU 看那台的表头"), "不应再包含过时的卡与 CPU 文案");
    has(tipLane, "切到时间线右上「按主机」视图", "按车道悬停引导切换到按主机视图");
    has(tipLane, "借 组员乙（池外借用）：完成 1", "按车道悬停列出池外借用机认领统计");
    has(tipLane, "srv-a：在跑 1", "按车道悬停列出池成员认领统计");
    ok(!run(A, "__rows").includes("host:srv-ext"), "按车道下池外借用机不单列物理机行");
    for (const id of ["sh_1", "sh_2", "sh_3", "sh_ext_done"]) {
      ok((tlLane.match(new RegExp(`data-id="${id}"`, "g")) || []).length === 1, "按车道下 " + id + " 恰画一次");
    }

    // 2b. 切换到「按主机」视图
    run(A, 'LS.set("tlmode", "host"); drawTimeline()');
    const barHost = el(A, "tlbar").innerHTML;
    has(barHost, 'data-tlmode="host" class="on"', "切到按主机后按钮高亮");
    const rowsHost = run(A, "__rows"), tlHost = el(A, "tlbox").innerHTML;
    clean(tlHost, "#732 按主机时间线");
    ok(rowsHost.includes("host:srv-a") && rowsHost.includes("host:srv-ext"), "按主机下展开池成员与池外借用机物理机行：" + JSON.stringify(rowsHost));
    ok(rowsHost.includes("lane:srv-ext:" + sl), "池外借用机行下挂载共享清单认领行：" + JSON.stringify(rowsHost));
    ok(rowsHost.includes("host:pool") && rowsHost.includes("lane:pool:" + sl), "存在未认领排队任务 sh_3 时保留共享池待认领行");
    has(tlHost, "算力池 · 待认领", "按主机下伪主机表头标注待认领");
    ok(!tlHost.includes("（共享）"), "物理机下的共享认领行不再重复标注（共享），把左栏宽度还给清单名");
    ok(!tlHost.includes("在这台跑完"), "共享认领行不应误写「在这台跑完」");
    has(tlHost, 'class="tl-expiry"', "池外借用机行复用 U3a expiryLine 绘制到期截止线");
    ok(run(A, "!!TLH['srv-a'] && !!TLH['srv-ext']"), "展开后的池成员与池外借用机均渲染 GPU/CPU 曲线并填充 TLH");
    const tipHost = tips(tlHost);
    has(tipHost, "由 srv-ext（池外借用） 认领", "物理机下共享认领行悬停写明认领关系");
    has(tipHost, "sh_ext_fail", "失败尝试按 x.host 归入池外借用机行");
    has(tlHost, 'data-a="sh_1" data-b="sh_3"', "按主机下跨物理机与待认领行的依赖连线正常绘制");
    // 严格分区：每个任务恰好画一次，无丢失无重复
    for (const id of ["sh_1", "sh_2", "sh_3", "sh_ext_done"]) {
      ok((tlHost.match(new RegExp(`data-id="${id}"`, "g")) || []).length === 1, "按主机下 " + id + " 恰画一次");
    }

    // 2c. 所有共享任务均已认领（无未认领排队）时，按主机视图自动收起空的伪主机待认领行
    run(A, `D.jobs.find(j => j.id === "sh_3").host = "srv-b"; D.jobs = D.jobs.filter(j => j.id !== "sh_v"); indexJobs(D); drawTimeline()`);
    ok(!run(A, "__rows").includes("host:pool"), "无未认领任务时按主机视图不显示空伪主机行：" + JSON.stringify(run(A, "__rows")));

    // 2d. 多个现役池外主机认领时，按车道表头紧凑显示 +2外部
    run(A, `D.hosts.push({id: "srv-ext2", label: "srv-ext2", ok: true, gpus: [], caps: {source: "hosts", link: "ssh", ops: [], runner: "worker", home: ["shared", ""], disk_scan: "shared", claim: true, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none", tenancy: "public", keepalive: "none", pool: null}}); D.jobs.push({id: "sh_ext2", lane: "${sl}", group: D.groups[0]?.id || "g1", status: "done", start_ts: NOW - ${2 * H}, end_ts: NOW - ${H}, host: "srv-ext2"}); indexJobs(D); LS.set("tlmode", "lane"); drawTimeline()`);
    has(el(A, "tlbox").innerHTML, "算力池 +2外部", "多台池外主机认领时表头紧凑显示 +N外部");
  });
}

function registerProjectSharedPool906(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "#906 共享池表头与弹窗区分现役池外机与已归还/已下线历史主机，不误计入 +N外部", () => {
    const d = J("project_shared.json"), sl = "ps/jobs/s.txt";
    const mkCaps = (pool, extras = {}) => ({
      source: "hosts", link: "ssh", ops: [], runner: "worker", home: ["shared", ""], disk_scan: "shared",
      claim: true, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none",
      tenancy: "public", keepalive: "none", pool, ...extras,
    });
    // 构造重建池场景：1 台当前池内新机 + 3 台已归还/不在 D.hosts 历史完成机（含仅失败尝试）+ 1 台现役池外借用机 + 1 台曾借用已还机 + 1 台已关闭临时机
    const poolHost = d.hosts.find(h => h.id === "pool");
    d.hosts = [
      poolHost,
      {id: "srv-new", label: "srv-new（4 卡新机）", ok: true, gpus: [], pool_id: "shared", pool_label: "共有算力池", caps: mkCaps("shared")},
      // 模拟 collect._hosts 对已归还主机产出的 rhd（pool_map={}，不含 pool_id 与 caps.pool）
      {id: "srv-old-ret", label: "srv-old-ret", ok: false, returned: NOW - 2 * H, error: "已归还", caps: mkCaps(null)},
      // 现役池外借用机
      {id: "srv-ext", label: "srv-ext（池外借用）", ok: true, gpus: [], borrow: {holder: "组员乙", until: NOW + 2 * H}, caps: mkCaps(null, {lifetime: "borrowed", deadline: true, tenancy: "borrowed"})},
      // 曾借用已归还机
      {id: "srv-old-borrow", label: "srv-old-borrow（借 组员丙）", ok: false, returned: NOW - H, borrow: {holder: "组员丙", returned: NOW - H}, error: "已归还", caps: mkCaps(null, {lifetime: "borrowed", tenancy: "borrowed"})},
      // 已关闭临时机
      {id: "eph-closed", label: "临时 L4", ok: false, worker_up: false, ephemeral: true, spec: "L4", caps: mkCaps(null, {source: "ephemeral", link: "agent", runner: "ephemeral", home: ["local", ""], disk_scan: "local", lifetime: "ephemeral"})},
    ];
    d.jobs = [
      {id: "n_run", lane: sl, group: "g1", status: "running", start_ts: NOW - H, eta_ts: NOW + H, est_min: 120, dur_min: 120, host: "srv-new"},
      {id: "n_d1", lane: sl, group: "g1", status: "done", start_ts: NOW - 3 * H, end_ts: NOW - 2 * H, est_min: 60, actual_min: 60, host: "srv-new"},
      {id: "r_d1", lane: sl, group: "g1", status: "done", start_ts: NOW - 6 * H, end_ts: NOW - 5 * H, est_min: 60, actual_min: 60, host: "srv-old-ret"},
      {id: "r_d2", lane: sl, group: "g1", status: "done", start_ts: NOW - 5 * H, end_ts: NOW - 4 * H, est_min: 60, actual_min: 60, host: "srv-old-ret"},
      {id: "r_d3", lane: sl, group: "g1", status: "done", start_ts: NOW - 4 * H, end_ts: NOW - 3 * H, est_min: 60, actual_min: 60, host: "srv-old-ret"},
      {id: "g1_d1", lane: sl, group: "g1", status: "done", start_ts: NOW - 7 * H, end_ts: NOW - 6 * H, est_min: 60, actual_min: 60, host: "srv-old-gone1"},
      {id: "g1_d2", lane: sl, group: "g1", status: "done", start_ts: NOW - 6 * H, end_ts: NOW - 5 * H, est_min: 60, actual_min: 60, host: "srv-old-gone1"},
      {id: "ext_d1", lane: sl, group: "g1", status: "done", start_ts: NOW - 2 * H, end_ts: NOW - H, est_min: 60, actual_min: 60, host: "srv-ext"},
      {id: "ob_d1", lane: sl, group: "g1", status: "done", start_ts: NOW - 4 * H, end_ts: NOW - 3 * H, est_min: 60, actual_min: 60, host: "srv-old-borrow"},
      {id: "ep_d1", lane: sl, group: "g1", status: "done", start_ts: NOW - 5 * H, end_ts: NOW - 4 * H, est_min: 60, actual_min: 60, host: "eph-closed"},
      // 不在 D.hosts 且含特殊字符的历史主机，验证 esc() 防 XSS
      {id: "xss_d1", lane: sl, group: "g1", status: "done", start_ts: NOW - 5 * H, end_ts: NOW - 4.5 * H, est_min: 30, actual_min: 30, host: "old<img onerror=1>"},
    ];
    d.attempts = [
      {name: "gone_fail", lane: sl, t0: NOW - 3.5 * H, t1: NOW - 3.4 * H, host: "srv-old-gone2"},
    ];
    const A = pjCtx(d, EVN);
    run(A, `TL.v = {a: ${-8 * H}, b: ${2 * H}}; drawTimeline()`);
    const tl1 = el(A, "tlbox").innerHTML, tip1 = tips(tl1);
    clean(tl1, "#906 共享池重建时间线");
    ok(!tl1.includes("<img onerror=1>"), "含特殊字符的历史主机名不能未经转义进入 SVG");
    // 1. 表头仅计现役池外借用机，绝不把已归还/不在 D.hosts 的历史机计入 +N外部
    has(tl1, "算力池 +借 组员乙", "表头仅显示现役借用机短名");
    ok(!/\+\d+外部/.test(tl1), "已归还与历史主机不应计入 +N外部：" + tl1.slice(0, 600));
    // 2. 弹窗精准区分五类标签且不误标（池外）
    has(tip1, "srv-new：在跑 1 · 完成 1", "当前池成员无外部或历史标签");
    has(tip1, "借 组员乙（池外借用）：完成 1", "现役借用机标池外借用");
    has(tip1, "借 组员丙（曾借用·已还）：完成 1", "曾借用已还机标曾借用·已还");
    has(tip1, "srv-old-ret（已归还）：完成 3", "已归还旧池成员标已归还");
    has(tip1, "srv-old-gone1（历史主机）：完成 2", "不在 D.hosts 的旧池成员标历史主机");
    has(tip1, "srv-old-gone2（历史主机）：仅失败尝试", "仅失败尝试的历史主机标历史主机");
    has(tip1, "临时 eph-closed（历史主机）：完成 1", "已关闭临时机标历史主机");
    has(tip1, "old&lt;img onerror=1&gt;（历史主机）：完成 1", "含特殊字符的历史主机名在 data-tip 中经 esc() 转义");
    for (const s of ["srv-old-ret（池外", "srv-old-gone1（池外", "srv-old-gone2（池外", "借 组员丙（池外", "临时 eph-closed（池外"]) {
      ok(!tip1.includes(s), "已归还/历史主机绝不能误标为池外：" + s);
    }
    // 3. 排序：现役认领机排在已归还/历史主机之前（即使历史机完成数更多）
    const clOrder = run(A, "sharedClaimers(hostOf('pool')).map(x => x.hid)");
    ok(clOrder.indexOf("srv-new") < clOrder.indexOf("srv-old-ret") && clOrder.indexOf("srv-ext") < clOrder.indexOf("srv-old-ret"),
      "现役认领机应排在历史主机之前：" + JSON.stringify(clOrder));

    // 4. 加入 1 台现役他池非借用机：表头变为 +2外部，弹窗标（池外）
    run(A, `D.hosts.push({id: "srv-other", label: "srv-other", ok: true, gpus: [], pool_id: "pool-b", pool_label: "另一池", caps: ${JSON.stringify(mkCaps("pool-b"))}});
      D.jobs.push({id: "oth_d1", lane: "${sl}", group: "g1", status: "done", start_ts: NOW - ${2 * H}, end_ts: NOW - ${H}, est_min: 60, actual_min: 60, host: "srv-other"});
      indexJobs(D); drawTimeline()`);
    const tl2 = el(A, "tlbox").innerHTML, tip2 = tips(tl2);
    has(tl2, "算力池 +2外部", "仅 2 台现役池外主机计入 +2外部");
    has(tip2, "srv-other（池外）：完成 1", "现役他池非借用机标池外");

    // 5. 异常收尾态（running > 0）：已归还机与不在 D.hosts 的在跑机不隐藏，计入表头外部数，且已归还机保留（已归还）、未知活跃机标（池外）
    run(A, `D.jobs.push(
        {id: "ret_run", lane: "${sl}", group: "g1", status: "running", start_ts: NOW - ${0.5 * H}, eta_ts: NOW + ${0.5 * H}, est_min: 60, dur_min: 60, host: "srv-old-ret"},
        {id: "ghost_run", lane: "${sl}", group: "g1", status: "running", start_ts: NOW - ${0.5 * H}, eta_ts: NOW + ${0.5 * H}, est_min: 60, dur_min: 60, host: "srv-ghost-run"}
      ); indexJobs(D); drawTimeline()`);
    const tl3 = el(A, "tlbox").innerHTML, tip3 = tips(tl3);
    has(tl3, "算力池 +4外部", "异常收尾态在跑的非池成员机不隐藏，计入 +4外部");
    has(tip3, "srv-old-ret（已归还）：在跑 1 · 完成 3", "已归还机异常在跑时保留（已归还）标签");
    has(tip3, "srv-ghost-run（池外）：在跑 1", "不在 D.hosts 的异常在跑机标（池外）");

    // 6. 同盘域（domain）场景：无池外概念，已归还/不在 D.hosts 历史机仍正常标（已归还）/（历史主机）且不计 +N外部
    const domD = JSON.parse(JSON.stringify(d));
    domD.hosts[0] = {id: "domain", label: "同盘共享", pool: true, ok: true};
    domD.lanes = [{...domD.lanes.find(l => l.id === sl), host: "domain", shared: "domain"}];
    const B = pjCtx(domD, EVN);
    run(B, `TL.v = {a: ${-8 * H}, b: ${2 * H}}; drawTimeline()`);
    const tlDom = el(B, "tlbox").innerHTML, tipDom = tips(tlDom);
    ok(!/\+/.test(run(B, "poolHeadText(hostOf('domain'))")), "同盘域表头不加 +外部：" + run(B, "poolHeadText(hostOf('domain'))"));
    has(tipDom, "srv-old-ret（已归还）：完成 3", "同盘域弹窗区分已归还机");
    has(tipDom, "srv-old-gone1（历史主机）：完成 2", "同盘域弹窗区分不在 D.hosts 的历史机");
    ok(!tipDom.includes("（池外"), "同盘域弹窗不出现池外标签");
  });
}

function registerProjectSharedPool760(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "#760 项目页时间线按车道/按主机 5 项细节：满载绿灯、按主机折起已跑完、尾注保护与待认领副标签、按车道分摊台数", () => {
    // 1. laneFit 保护尾注不被截断：只截正文、完整保留 tail
    const P0 = pjCtx(PJ, EVN);
    const lf1 = run(P0, 'laneFit({label: "车道 1", queue: "very_long_shared_sweep_queue_part07.txt"}, 160, "（待认领 150）")');
    ok(lf1.endsWith("（待认领 150）"), "laneFit 应完整保留尾注不被切碎：" + lf1);
    ok(run(P0, `textW(${JSON.stringify(lf1)})`) <= 160 + 0.1, "laneFit 保留尾注后总宽不超限：" + lf1);
    const lf2 = run(P0, 'laneFit({label: "车道 1", queue: "very_long_shared_sweep_queue_part07.txt"}, 110, "（待认领 150）")');
    ok(lf2.endsWith("（待认领 150）"), "极窄宽下仍完整保留尾注：" + lf2);

    // 2. 构造高并发共享清单场景：活跃共享清单（2 台物理机同时在跑 + 多条未认领排队 + 满载 waiting）+ 1 条已跑完共享清单（曾在 2 台物理机跑过）
    const d = J("project_shared.json"), sl = "ps/jobs/s.txt", slDone = "ps/jobs/done_old.txt";
    const activeLane = d.lanes.find(l => l.id === sl);
    activeLane.par = 4;
    activeLane.running_n = 4;
    activeLane.waiting = "并行上限已满（4/4）";
    activeLane.paused = null;
    activeLane.holding = false;
    activeLane.unfinished = true;
    activeLane.done_lane = false;
    // 增加多台物理机在跑任务（srv-a 2 个、srv-b 2 个）+ 3 条重叠未认领排队任务（触发 pk.n > 1）
    d.jobs = [
      {id: "sh_r1", lane: sl, group: "g1", status: "running", start_ts: NOW - H, eta_ts: NOW + H, est_min: 120, dur_min: 120, host: "srv-a"},
      {id: "sh_r2", lane: sl, group: "g1", status: "running", start_ts: NOW - 0.8 * H, eta_ts: NOW + 1.2 * H, est_min: 120, dur_min: 120, host: "srv-a"},
      {id: "sh_r3", lane: sl, group: "g1", status: "running", start_ts: NOW - 0.6 * H, eta_ts: NOW + 1.4 * H, est_min: 120, dur_min: 120, host: "srv-b"},
      {id: "sh_r4", lane: sl, group: "g1", status: "running", start_ts: NOW - 0.5 * H, eta_ts: NOW + 1.5 * H, est_min: 120, dur_min: 120, host: "srv-b"},
      {id: "sh_q1", lane: sl, group: "g1", status: "queued", plan_start_ts: NOW + 1.2 * H, eta_ts: NOW + 2.5 * H, est_min: 78, dur_min: 78},
      {id: "sh_q2", lane: sl, group: "g1", status: "queued", plan_start_ts: NOW + 1.2 * H, eta_ts: NOW + 2.6 * H, est_min: 84, dur_min: 84},
      {id: "sh_q3", lane: sl, group: "g1", status: "queued", plan_start_ts: NOW + 1.3 * H, eta_ts: NOW + 2.7 * H, est_min: 84, dur_min: 84},
      // 已跑完共享清单在 srv-a 与 srv-b 各跑过 1 条
      {id: "old_1", lane: slDone, group: "g1", status: "done", start_ts: NOW - 3 * H, end_ts: NOW - 2 * H, est_min: 60, actual_min: 60, host: "srv-a"},
      {id: "old_2", lane: slDone, group: "g1", status: "done", start_ts: NOW - 2.5 * H, end_ts: NOW - 1.5 * H, est_min: 60, actual_min: 60, host: "srv-b"},
    ];
    d.lanes = [
      activeLane,
      {
        id: slDone, host: "pool", label: "车道 2", queue: "done_old.txt", shared: "shared", pool: true,
        par: 4, running_n: 0, done: 2, total: 2, failed: 0, unfinished: false, done_lane: true, alive: true, managed: true,
      },
    ];
    const A = pjCtx(d, EVN);
    run(A, "const __ts = tlShow; tlShow = (b, rs, o) => { __rows = rs.map(r => r.key); return __ts(b, rs, o); }");
    run(A, `TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);

    // 2a. 「按车道」：满载运行亮绿灯 + 副标签显示分摊台数 + 悬停列出在跑分布
    const tlLane = el(A, "tlbox").innerHTML;
    clean(tlLane, "#760 按车道时间线");
    has(tlLane, 'r="3.5" fill="var(--ok)"', "满载运行中的并行车道状态灯应亮绿灯");
    ok(!tlLane.includes('r="3.5" fill="var(--warn)"'), "仅满载 waiting 且正在跑任务时不应亮橙灯");
    has(tlLane, ">并行 4/4 · 2 台</text>", "按车道共享车道副标签应显示当前分摊物理机台数");
    const tipLane = tips(tlLane);
    ok(
      tipLane.includes("在跑分布：srv-a 2、借 OWNER 2") || tipLane.includes("在跑分布：借 OWNER 2、srv-a 2"),
      "按车道共享车道悬停应列出各物理机在跑任务数：" + tipLane
    );

    // 2b. 状态灯边界：手动暂停亮橙、holding 亮橙、无在跑且 waiting 亮橙
    run(A, `D.lanes.find(l => l.id === "${sl}").paused = "手动暂停"; drawTimeline()`);
    has(el(A, "tlbox").innerHTML, 'r="3.5" fill="var(--warn)"', "手动暂停时仍应亮橙灯");
    run(A, `(() => { const ln = D.lanes.find(l => l.id === "${sl}"); ln.paused = null; ln.holding = true; drawTimeline(); })()`);
    has(el(A, "tlbox").innerHTML, 'r="3.5" fill="var(--warn)"', "暂停占位 holding 时仍应亮橙灯");
    run(A, `(() => { const ln = D.lanes.find(l => l.id === "${sl}"); ln.holding = false; ln.running_n = 0; D.jobs.forEach(j => { if (j.status === "running") j.status = "queued"; }); drawTimeline(); })()`);
    has(el(A, "tlbox").innerHTML, 'r="3.5" fill="var(--warn)"', "无在跑任务且 waiting 时应亮橙灯");
    // 恢复正常满载运行态
    run(A, `(() => { const ln = D.lanes.find(l => l.id === "${sl}"); ln.running_n = 4; for (const id of ["sh_r1","sh_r2","sh_r3","sh_r4"]) D.jobs.find(j => j.id === id).status = "running"; })()`);

    // 2c. 「按主机」：已跑完共享认领行遵守 foldDone 折起，底部按车道去重计为 1 条；点显示后一并展开
    run(A, 'LS.set("tlmode", "host"); LS.set("tlall", false); drawTimeline()');
    const rowsFold = run(A, "__rows"), tlHost = el(A, "tlbox").innerHTML;
    clean(tlHost, "#760 按主机折起");
    ok(!rowsFold.includes("lane:srv-a:" + slDone) && !rowsFold.includes("lane:srv-b:" + slDone), "按主机默认应折起已跑完的共享认领行：" + JSON.stringify(rowsFold));
    has(tlHost, "另有 1 条已跑完的车道，显示", "多台物理机跑过的同一条已跑完共享车道应去重计为 1 条");
    // 多行待认领时「待认领 3」落在第二行灰字副标签
    has(tlHost, ">待认领 3</text>", "按主机待认领行多道时应将待认领数放到第二行副标签");
    ok(!tlHost.includes("（待认领 3）"), "多道时行名尾部不再重复写（待认领 3）");
    // 展开所有车道后两台物理机下的已跑完共享认领行一并显示
    run(A, 'LS.set("tlall", true); drawTimeline()');
    const rowsAll = run(A, "__rows");
    ok(rowsAll.includes("lane:srv-a:" + slDone) && rowsAll.includes("lane:srv-b:" + slDone), "点击显示后应展开已跑完的共享认领行：" + JSON.stringify(rowsAll));

    // 2d. 单行待认领（pk.n === 1）时，尾注完整显示（待认领 1）
    run(A, `D.jobs = D.jobs.filter(j => j.id !== "sh_q2" && j.id !== "sh_q3"); indexJobs(D); LS.set("tlall", false); drawTimeline()`);
    const tlSingle = el(A, "tlbox").innerHTML;
    has(tlSingle, "（待认领 1）", "单行窄高待认领时应完整保留尾注（待认领 1）");
  });
}

function registerProjectKpiDrawer(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "顶部 KPI 卡片点击打开完整可滚动详情弹层：6 类卡片超 12 项零截断、关闭重开、嵌入视口定位与刷新选区保护（#733）", () => {
    const longCmd = "python -m train.runner --config configs/very_long_experiment_name_for_copy_verification_0123456789.yaml --seed 42";
    const mkHost = i => ({
      id: `n-${i}`, label: `主机 ${i}`, ok: true, stale: false,
      gpus: [0, 1].map(g => ({index: g, name: "H100", util: 10 + i * 5 + g, temp: 50 + i, power: 180 + i * 5, power_limit: 350,
        mem_used: (i === 1 && g === 0 ? 76 : 20 + i * 2) * 1024, mem_total: 80 * 1024})),
      busy: [0, 1].map(g => ({i: g, now: 10 + i * 5 + g, m10: 10 + i * 5 + g, h1: 15 + i * 4, d1: 18 + i * 3, cov: 3600, d1cov: 86400})),
      gpu_procs: [0, 1].map(g => ({pid: 10000 + i * 10 + g, mem: (10 + i) * 1024, cmd: `${longCmd} --host n-${i} --gpu ${g}`})),
      cpu: {used: 8 + i, quota: 16, nproc: 16, pct: Math.min(99, 45 + i * 6), thr: i === 7 ? 32.5 : 0, throttled: i === 7, throttle_alert: i === 7, throttle_for: i === 7 ? 900 : 0},
      loadavg: [4.2, 3.8, 3.5],
      mounts: [
        {label: "/workspace", avail_gb: i === 1 ? 8 : 50 + i * 10, total_gb: 200, used_pct: i === 1 ? 96 : 60, min_gb: 20},
        {label: "/tmp", avail_gb: 40 + i * 5, total_gb: 100, used_pct: 55, min_gb: 10},
      ],
    });
    const hosts = Array.from({length: 8}, (_, idx) => mkHost(idx + 1));
    const lanes = [
      ...Array.from({length: 13}, (_, idx) => ({
        id: `L${idx + 1}`, label: `车道 ${idx + 1}`, host: `n-${(idx % 8) + 1}`, root: `/w/l${idx + 1}`, queue: "jobs.txt",
        alive: true, pid: 2000 + idx, unfinished: 2, done: 3, total: 5, eta_ts: NOW + (idx + 1) * 1800, overrun: idx === 0,
      })),
      {id: "Lp", label: "暂停车道 P", host: "n-1", root: "/w/lp", queue: "p.txt", paused: "手动暂停", unfinished: 1, done: 0, total: 1},
      {id: "Ld", label: "已跑完车道 D", host: "n-2", root: "/w/ld", queue: "d.txt", done_lane: true, unfinished: 0, done: 4, total: 4},
    ];
    const jobs = [
      {id: "j_run", lane: "L1", status: "running", start_ts: NOW - 600, eta_ts: NOW + 1200, elapsed_min: 10, remaining_min: 20, eta_source: "估时"},
      {id: "j_q", lane: "L2", status: "queued", eta_ts: NOW + 3600},
      {id: "j_done", lane: "Ld", status: "done", start_ts: NOW - 3600, end_ts: NOW - 1800},
    ];
    const S = {...PJ, hosts, lanes, jobs, all_done_ts: NOW + 13 * 1800, history: [], storage: {total: 1000 * 2 ** 30, free: 180 * 2 ** 30, warn_gb: 200}};
    const C = pjCtx(S, {events: {}, occ: {}, colors: {}});
    const h = app(C); clean(h, "#733 KPI 卡片");

    // 7 张卡片均具备 data-kpi 与轻提示（含 #1131 累计用量并列卡片）
    for (const id of ["done", "gpu", "mem", "cpu", "jobs", "disk", "usage"]) {
      has(h, `data-kpi="${id}"`, `缺少 ${id} KPI 卡片`);
    }

    // 嵌入模式视口定位与父窗口滚动锁/同步：模拟窄屏 iframe 滚到中间（frame top=-420，父窗口高 760 -> viewBand=[420, 1180]）
    const kpopEl = {style: {}};
    const closeBtnEl = {focus() { C.document.activeElement = this; }};
    const trigEl = {dataset: {kpi: "done"}, isConnected: true, focus() { C.document.activeElement = this; }};
    run(C, `(() => {
      const bg = document.getElementById("kpi-modal"), bd = document.getElementById("kpi-modal-bd");
      bd.focus = () => { document.activeElement = bd; };
      bg.querySelector = s => s === ".kpop" ? globalThis.__kpop : s === "[data-kpi-close]" ? globalThis.__closeBtn : null;
      globalThis.__frameTop = -420;
      globalThis.__pListeners = {scroll: [], resize: []};
      window.frameElement = {getBoundingClientRect: () => ({top: globalThis.__frameTop})};
      parent = {
        innerHeight: 760,
        document: {documentElement: {style: {overflow: ""}}, body: {style: {overflow: ""}}},
        addEventListener(type, fn) { (globalThis.__pListeners[type] ||= []).push(fn); },
        removeEventListener(type, fn) { globalThis.__pListeners[type] = (globalThis.__pListeners[type] || []).filter(x => x !== fn); },
        frameChanged() {},
      };
      window.innerHeight = 2400;
    })()`);
    C.__kpop = kpopEl;
    C.__closeBtn = closeBtnEl;

    // 抽屉样式契约：宽屏右侧抽屉、窄屏底部抽屉，#tip 浮于抽屉之上且具备 ? 问号与紧凑概览网格样式
    ok(/\.kpop-bg\s*\{[^}]*justify-content:\s*flex-end/.test(pgHtml), "宽屏 KPI 详情应采用右侧抽屉布局");
    ok(/@media\s*\(max-width:\s*760px\)[\s\S]*\.kpop-bg\s*\{[^}]*align-items:\s*flex-end/.test(pgHtml), "窄屏 KPI 详情应采用底部抽屉布局");
    ok(/#tip\s*\{[^}]*z-index:\s*50\b/.test(pgHtml) && /#tip\.pin\s*\{[^}]*z-index:\s*60\b/.test(pgHtml), "#tip 必须压在 .kpop-bg(z-index:40) 之上");
    ok(/\.kpop-help\s*\{/.test(pgHtml) && /\.kpop-ov\s*\{/.test(pgHtml) && /\.kpop-stats\.c4\s*\{/.test(pgHtml), "page.css 应定义 .kpop-help 与 .kpop-ov/.kpop-stats 样式");
    ok(/@media\s*\(max-width:\s*760px\)[\s\S]*\.kpop-stats\.c4\s*\{[^}]*repeat\(2,/.test(pgHtml), "手机窄屏下 4 列概览网格应自动切为 2 列");

    // 逐个打开 6 类抽屉，断言全部项完整呈现、零截断
    const clickKpi = id => fire(C, "click", {closest: s => s === "[data-kpi]" ? (id === "done" ? trigEl : {dataset: {kpi: id}, isConnected: true, focus() {}}) : null});

    clickKpi("done");
    ok(run(C, 'KPI_OPEN === "done" && !document.getElementById("kpi-modal").hidden'), "点击全部完成卡应打开抽屉");
    ok(run(C, 'document.getElementById("kpi-modal").style.top === "420px" && document.getElementById("kpi-modal").style.height === "760px"'), "嵌入模式抽屉遮罩应按 viewBand 定位到可见区");
    ok(run(C, 'document.body.style.overflow === "hidden" && parent.document.documentElement.style.overflow === "hidden" && parent.document.body.style.overflow === "hidden"'), "嵌入模式打开抽屉应锁住本页与父窗口滚动");
    run(C, 'globalThis.__frameTop = -680; globalThis.__pListeners.scroll.forEach(fn => fn());');
    ok(run(C, 'document.getElementById("kpi-modal").style.top === "680px"'), "父窗口滚动时抽屉应实时同步校正位置：" + run(C, 'document.getElementById("kpi-modal").style.top'));
    run(C, 'globalThis.__frameTop = -420; globalThis.__pListeners.resize.forEach(fn => fn());');
    ok(kpopEl.style.maxHeight === "100%", "宽屏右侧抽屉 maxHeight 应为 100%：" + kpopEl.style.maxHeight);
    ok(run(C, 'document.getElementById("app").inert === true && document.getElementById("app").getAttribute("aria-hidden") === "true"'), "打开抽屉时背景 #app 应设为 inert");
    ok(run(C, 'document.activeElement === document.getElementById("kpi-modal-bd")'), "打开抽屉时焦点应移入可滚动内容区");

    // 键盘焦点陷阱：Tab 与 Shift+Tab 在关闭按钮和内容区之间循环
    fire(C, "keydown", {}, {key: "Tab"});
    ok(C.document.activeElement === closeBtnEl, "Tab 应从内容区切到关闭按钮");
    fire(C, "keydown", {}, {key: "Tab"});
    ok(run(C, 'document.activeElement === document.getElementById("kpi-modal-bd")'), "再按 Tab 应循环回内容区，不逃逸到背景");
    fire(C, "keydown", {}, {key: "Tab", shiftKey: true});
    ok(C.document.activeElement === closeBtnEl, "Shift+Tab 应反向切回关闭按钮");

    // 窄屏底部抽屉高度限制（82% 可见视口）
    run(C, "innerWidth = 375; placeKpiModal();");
    ok(kpopEl.style.maxHeight === "623px", "窄屏底部抽屉 maxHeight 应按 82% 可见视口限制：" + kpopEl.style.maxHeight);
    run(C, "innerWidth = 1200; placeKpiModal();");

    // 关闭后解除背景 inert、恢复本页与父窗口滚动并移除父窗口监听、恢复焦点到原触发卡片
    fire(C, "keydown", {}, {key: "Escape"});
    ok(run(C, 'KPI_OPEN === null && document.getElementById("app").inert === false && document.getElementById("app").getAttribute("aria-hidden") === null'), "关闭抽屉应解除 #app inert");
    ok(run(C, 'document.body.style.overflow === "" && parent.document.documentElement.style.overflow === "" && parent.document.body.style.overflow === ""'), "关闭抽屉应恢复本页与父窗口滚动");
    ok(run(C, 'globalThis.__pListeners.scroll.length === 0 && globalThis.__pListeners.resize.length === 0'), "关闭抽屉应移除父窗口滚动与尺寸监听");
    ok(C.document.activeElement === trigEl, "关闭抽屉应将焦点恢复到原触发 KPI 卡片");

    // 切走工作台项目页（setActive(false) 缓存隐藏 iframe）时应关闭抽屉并释放父窗口滚动锁
    clickKpi("gpu");
    ok(run(C, 'KPI_OPEN === "gpu" && parent.document.body.style.overflow === "hidden"'), "重开抽屉应再次锁住父窗口滚动");
    run(C, "window.setActive(false)");
    ok(run(C, 'KPI_OPEN === null && document.getElementById("kpi-modal").hidden && document.getElementById("app").inert === false'), "setActive(false) 应关闭抽屉并解除 inert");
    ok(run(C, 'document.body.style.overflow === "" && parent.document.documentElement.style.overflow === "" && parent.document.body.style.overflow === "" && globalThis.__pListeners.scroll.length === 0'), "setActive(false) 应释放本页与父窗口滚动锁及监听");
    run(C, "window.setActive(true)");

    clickKpi("done");
    let bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 done 抽屉");
    has(bd, 'class="kpop-ov"', "done 抽屉顶部应为紧凑概览区");
    ok(!bd.includes('class="kpop-note"'), "done 抽屉不应再堆砌顶部 .kpop-note 文本墙");
    ok(!el(C, "kpi-modal-help").innerHTML.includes("kpop-help"), "无保守区间且无暂停占位时 done 抽屉不显示 ? 口径按钮");
    for (let i = 1; i <= 13; i++) has(bd, `车道 ${i}`, `全部完成弹层漏了车道 ${i}`);
    has(bd, "暂停车道 P", "全部完成弹层应列出暂停车道");
    ok(!bd.includes("其余见下方资源区") && !bd.includes("… 另"), "全部完成弹层不应截断");

    clickKpi("gpu");
    bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 gpu 弹层");
    has(bd, 'class="kpop-ov"', "gpu 抽屉顶部应为紧凑概览区");
    has(bd, 'style="height:56px"', "gpu 抽屉应含 H:56 放大版近 6 小时曲线");
    has(bd, "此刻"); has(bd, "近 10 分"); has(bd, "近 1 时"); has(bd, "近 24 时");
    ok(!bd.includes('class="kpop-note"'), "gpu 抽屉不应再堆砌顶部 .kpop-note 文本墙");
    has(el(C, "kpi-modal-help").innerHTML, 'class="kpop-help"', "gpu 抽屉标题栏应渲染 ? 口径按钮");
    has(tips(el(C, "kpi-modal-help").innerHTML), "保活按 0 算", "gpu ? 口径应说明保活按 0 算");
    // 点击标题栏 ? 按钮应钉住 #tip，再点收起，关闭抽屉也同步收起 #tip
    const helpBtnEl = {dataset: {tip: "整台主机的 GPU 利用率"}, closest: s => s.includes("kpop-help") ? helpBtnEl : null};
    fire(C, "click", helpBtnEl, {clientX: 200, clientY: 60});
    ok(run(C, 'TIPS.pin === true && TIP.style.display === "block" && TIP.textContent.includes("GPU 利用率")'), "点击 ? 按钮应钉住 #tip");
    fire(C, "click", helpBtnEl, {clientX: 200, clientY: 60});
    ok(run(C, 'TIPS.pin === false && TIP.style.display === "none"'), "再次点击 ? 按钮应收起 #tip");
    fire(C, "click", helpBtnEl, {clientX: 200, clientY: 60});
    ok(run(C, 'TIPS.pin === true'), "重新钉住 #tip 以验证关闭抽屉联动收起");
    run(C, "closeKpi()");
    ok(run(C, 'TIPS.pin === false && TIP.style.display === "none"'), "关闭抽屉应同步收起 #tip");
    clickKpi("gpu");
    bd = el(C, "kpi-modal-bd").innerHTML;
    for (let i = 1; i <= 8; i++) { has(bd, `主机 ${i} · GPU0`); has(bd, `主机 ${i} · GPU1`); }
    ok(!bd.includes("其余见下方资源区") && !bd.includes("… 另"), "GPU 弹层 16 卡不应截断");

    clickKpi("mem");
    bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 mem 弹层");
    has(bd, 'class="kpop-ov"', "mem 抽屉顶部应为紧凑概览区");
    has(bd, "总已用"); has(bd, "总剩余"); has(bd, "GPU 进程");
    has(el(C, "kpi-modal-help").innerHTML, 'class="kpop-help"', "mem 抽屉标题栏应渲染 ? 口径按钮");
    ok(!bd.includes('class="kpop-note"'), "有 GPU 进程时 mem 抽屉不应含 .kpop-note");
    for (let i = 1; i <= 8; i++) {
      has(bd, `主机 ${i} · GPU0`); has(bd, `主机 ${i} · GPU1`);
      has(bd, `PID ${10000 + i * 10}`); has(bd, `--host n-${i} --gpu 1`);
    }
    has(bd, "very_long_experiment_name_for_copy_verification_0123456789.yaml", "GPU 进程完整命令不应按 60 字符截断");
    ok(!bd.includes("其余见下方资源区") && !bd.includes("… 另"), "显存弹层 16 卡与 16 进程不应截断");

    clickKpi("cpu");
    bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 cpu 弹层");
    has(bd, 'class="kpop-ov"', "cpu 抽屉顶部应为紧凑概览区");
    has(bd, 'style="height:56px"', "cpu 抽屉应含 H:56 放大版近 6 小时曲线");
    has(bd, "主机数"); has(bd, "平均占用"); has(bd, "限流"); has(bd, "高占用");
    has(el(C, "kpi-modal-help").innerHTML, 'class="kpop-help"', "cpu 抽屉标题栏应渲染 ? 口径按钮");
    ok(!bd.includes('class="kpop-note"'), "cpu 抽屉不应含 .kpop-note 文本墙");
    for (let i = 1; i <= 8; i++) has(bd, `主机 ${i}`);
    has(bd, "近 1 分钟被配额限流 32.5%", "CPU 弹层应展示限流明细");
    has(bd, 'class="kpop-item bad"', "CPU 限流告警主机应标红");

    clickKpi("jobs");
    bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 jobs 弹层");
    has(bd, 'class="kpop-ov"', "jobs 抽屉顶部应为紧凑概览区");
    has(bd, "完成"); has(bd, "运行"); has(bd, "排队"); has(bd, "失败");
    ok(!el(C, "kpi-modal-help").innerHTML.includes("kpop-help"), "jobs 抽屉无需 ? 口径按钮");
    ok(!bd.includes('class="kpop-note"'), "jobs 抽屉不应含 .kpop-note 文本墙");
    for (let i = 1; i <= 13; i++) has(bd, `车道 ${i}`);
    has(bd, "已跑完车道 D", "任务弹层应列出已跑完车道");

    clickKpi("disk");
    bd = el(C, "kpi-modal-bd").innerHTML; clean(bd, "#733 disk 弹层");
    has(bd, 'class="kpop-ov"', "disk 抽屉顶部应为紧凑概览区");
    has(bd, "最紧余量"); has(bd, "挂载点"); has(bd, "低于告警线");
    has(el(C, "kpi-modal-help").innerHTML, 'class="kpop-help"', "disk 抽屉标题栏应渲染 ? 口径按钮");
    has(tips(el(C, "kpi-modal-help").innerHTML), "GB 换算 GiB", "disk ? 口径应说明 GB 换算 GiB 与共享盘口径");
    ok(!bd.includes('class="kpop-note"'), "disk 抽屉不应含 .kpop-note 文本墙");
    for (let i = 1; i <= 8; i++) { has(bd, `主机 ${i} /workspace`); has(bd, `主机 ${i} /tmp`); }
    has(bd, "共享盘", "磁盘弹层应包含共享盘");
    has(bd, "低于告警线", "磁盘弹层应高亮低于告警线的挂载点");

    // 定时刷新保留打开态与滚动位置；选字时暂停重画
    run(C, 'document.getElementById("kpi-modal-bd").scrollTop = 180; render();');
    ok(run(C, 'KPI_OPEN === "disk" && !document.getElementById("kpi-modal").hidden && document.getElementById("kpi-modal-bd").scrollTop === 180'), "刷新后应保持弹层打开与滚动位置");
    run(C, `(() => {
      const m = document.getElementById("kpi-modal");
      m.contains = x => x === globalThis.__selNode;
      globalThis.__selNode = {};
      getSelection = () => ({isCollapsed: false, anchorNode: globalThis.__selNode});
      SEL_T = Date.now();
    })()`);
    ok(run(C, 'editing("app", "kpi-modal") === true'), "在 KPI 弹层选字时 editing 应为真，暂缓定时刷新");

    // 关闭方式：再点原卡、点关闭按钮、点遮罩、按 Esc
    clickKpi("disk");
    ok(run(C, 'KPI_OPEN === null && document.getElementById("kpi-modal").hidden'), "再点原卡片应关闭弹层");
    clickKpi("gpu");
    fire(C, "click", {closest: s => s.includes("data-kpi-close") ? {} : null});
    ok(run(C, 'KPI_OPEN === null && document.getElementById("kpi-modal").hidden'), "点关闭按钮应关闭弹层");
    clickKpi("mem");
    fire(C, "click", {id: "kpi-modal", closest: () => null});
    ok(run(C, 'KPI_OPEN === null && document.getElementById("kpi-modal").hidden'), "点遮罩空白应关闭弹层");
    clickKpi("cpu");
    fire(C, "keydown", {}, {key: "Escape"});
    ok(run(C, 'KPI_OPEN === null && document.getElementById("kpi-modal").hidden'), "按 Esc 应关闭弹层");
  });

}

function registerProjectPoolGap875(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "#875 算力池共享车道时间线空档归因：聚合去重成员机 qend/wait、整池停摆交集与 rowAtt 口径", () => {
    const d = J("project_shared.json"), sl = "ps/jobs/s.txt", dl = "pd/jobs/d.txt";
    // 给 srv-a / srv-b 标注共有算力池归属，验证池成员与认领主机解析
    for (const h of d.hosts) {
      if (h.id === "srv-a" || h.id === "srv-b") {
        h.pool_id = "shared";
        h.pool_label = "共有算力池";
        h.caps = {source: "hosts", link: "ssh", ops: [], runner: "worker", home: ["shared", ""], disk_scan: "shared", claim: true, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none", tenancy: "public", keepalive: "none", pool: "shared"};
      }
    }
    const ev = clone(EVN);
    // 1. 多台消费机先后写出 qend：应聚合去重只展示 1 条「队列空」而非「原因未记录」
    const A = pjCtx(d, ev);
    run(A, `TL.v = {a: ${-4 * H}, b: ${2 * H}}; drawTimeline()`);
    const tlQ = el(A, "tlbox").innerHTML;
    clean(tlQ, "#875 共享车道 qend 时间线");
    has(tlQ, "队列空", "共享车道 >10 分钟空档存在成员机 qend 时应显示「队列空」");
    const qWhy = run(A, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    const qEnds = qWhy.filter(x => x.short === "队列空");
    ok(qEnds.length === 1, "多台消费机先后写 qend 应聚合去重为 1 条，实际：" + JSON.stringify(qEnds));
    ok(qEnds[0].text.includes("srv-a") && qEnds[0].text.includes("确认"), "队列空悬停应标注确认主机：" + qEnds[0].text);

    // 2. 成员机上报 wait 事件（含多机重复与跨机去重）：应展示「等待：…」并标注来源主机与次数
    const evW = clone(EVN);
    evW.events["srv-a"] = [
      ...(evW.events["srv-a"] || []),
      {t: NOW - 1.6 * H, kind: "wait", host: "srv-a", project: "proj-a", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", name: "sh_2", why: "显存不够"},
    ];
    evW.events["srv-b"] = [
      ...(evW.events["srv-b"] || []),
      {t: NOW - 1.5 * H, kind: "wait", host: "srv-b", project: "proj-a", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", name: "sh_2", why: "显存不够"},
    ];
    const AW = pjCtx(d, evW);
    run(AW, `TL.v = {a: ${-4 * H}, b: ${2 * H}}; drawTimeline()`);
    const tlW = el(AW, "tlbox").innerHTML;
    clean(tlW, "#875 共享车道 wait 时间线");
    has(tlW, "等待：显存不够", "共享车道存在成员机 wait 时时间线应展示等待原因而非原因未记录");
    const wWhy = run(AW, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(wWhy[0] && wWhy[0].short === "等待：显存不够", "wait 优先级高于 qend：" + JSON.stringify(wWhy[0]));
    ok(wWhy[0].text.includes("共 2 次") && wWhy[0].text.includes("srv-a"), "wait 悬停应去重并标注来源主机与次数：" + wWhy[0].text);

    // 3. 单台成员机掉线不误标整池停摆；全池消费机重叠掉线才归因「全池掉线」；不同原因重叠归因「全池停摆」
    const evOneDown = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.2 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-b": [],
    }};
    const A1 = pjCtx(d, evOneDown);
    const whyOne = run(A1, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(!whyOne.some(x => /全池|掉线/.test(x.short || "")), "单台成员机掉线不应误标成整池停摆：" + JSON.stringify(whyOne));

    const evAllDown = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.2 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-b": [{t: NOW - 1.6 * H, kind: "host_down", host: "srv-b", msg: "srv-b 掉线"}, {t: NOW - 1.0 * H, kind: "host_up", host: "srv-b", msg: "srv-b 恢复"}],
    }};
    const A2 = pjCtx(d, evAllDown);
    const whyAll = run(A2, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyAll.length === 1 && whyAll[0].short === "全池掉线", "全池成员机同时掉线应按交集归因为全池掉线：" + JSON.stringify(whyAll));
    ok(whyAll[0].t0 === NOW - 1.6 * H && whyAll[0].t1 === NOW - 1.2 * H, "交集起止时刻应准确：" + JSON.stringify(whyAll[0]));

    const evMix = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.2 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-b": [{t: NOW - 1.7 * H, kind: "override", host: "srv-b", msg: "临时指令：drain 主机", act: "add", okind: "drain", target: null, until: NOW - 1.1 * H, at: NOW - 1.7 * H}],
    }};
    const A3 = pjCtx(d, evMix);
    const whyMix = run(A3, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyMix.length === 1 && whyMix[0].short === "全池停摆" && whyMix[0].text.includes("2 台消费机均不可用"), "不同停摆原因重叠应归因全池停摆：" + JSON.stringify(whyMix));

    // 4. 同盘共享域 domain 车道与按主机模式下的 rowAtt 失败尝试口径一致
    const dAtt = clone(d);
    dAtt.attempts = [...(dAtt.attempts || []), {name: "sh_retry", lane: sl, t0: NOW - 1.5 * H, t1: NOW - 1.5 * H + 60, host: "srv-a"}];
    const evDom = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.4 * H, kind: "wait", host: "srv-a", project: "proj-a", root: "/data/me/proj-a/pd", queue: "jobs/d.txt", name: "dm_1", why: "等卡"}],
    }};
    const AD = pjCtx(dAtt, evDom);
    run(AD, 'LS.set("tlmode", "host")');
    const whyHostMode = run(AD, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyHostMode.some(x => x.short === "1 次失败"), "tlMode=host 下 gapWhy 仍应按逻辑车道计入成员机失败尝试：" + JSON.stringify(whyHostMode));
    const whyDom = run(AD, `gapWhy(D.lanes.find(l => l.id === "${dl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("domain"))`);
    ok(whyDom.some(x => x.short === "等待：等卡"), "domain 共享车道应能聚合消费机 wait 事件：" + JSON.stringify(whyDom));

    // 5. 单机车道原行为不变（仍只查 evs(l.host)，文案不含额外主机标注）
    const singleWhy = run(A, `gapWhy(D.lanes.find(l => l.host === "srv-a"), ${NOW - 6 * H}, ${NOW - 4 * H}, hostBands("srv-a"))`);
    ok(singleWhy.some(x => x.short === "等待：显存不够" && !x.text.includes("srv-a")), "单机车道 wait 文案应保持原行为：" + JSON.stringify(singleWhy));
    ok(singleWhy.some(x => x.short === "队列空" && x.text.includes("队列跑完，清单里没有待办（之后新加的任务才接着跑）")), "单机车道 qend 文案应保持原行为：" + JSON.stringify(singleWhy));

    // 6. Codex P1：后端下发 lane.consumers 含尚未认领过任务的同盘借用机 srv-ext，池成员 srv-a 掉线时不误标全池掉线且能归因 srv-ext 的 wait
    const dBrw = clone(d);
    dBrw.hosts.push({id: "srv-ext", label: "srv-ext（同盘借用）", ok: true, borrow: {holder: "组员丙", until: NOW + 2 * H}});
    const brwLane = dBrw.lanes.find(l => l.id === sl);
    brwLane.consumers = ["srv-a", "srv-ext"];
    dBrw.jobs = dBrw.jobs.filter(j => !(j.lane === sl && j.host === "srv-b"));
    const evBrw = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.2 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-ext": [{t: NOW - 1.5 * H, kind: "wait", host: "srv-ext", project: "proj-a", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", name: "sh_2", why: "借用机等卡"}],
    }};
    const AB = pjCtx(dBrw, evBrw);
    const whyBrw = run(AB, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(!whyBrw.some(x => /全池|掉线/.test(x.short || "")), "在线借用机在 lane.consumers 中时不应误标全池掉线：" + JSON.stringify(whyBrw));
    ok(whyBrw.some(x => x.short === "等待：借用机等卡"), "应聚合尚未认领过任务的借用机 wait 原因：" + JSON.stringify(whyBrw));

    // 7. Codex P2-1：按 returned 时刻保留历史空档中的消费机，归还前的历史空档不因单机掉线误标整池停摆；归还后仅剩 srv-a 时显示主机名（#1613）
    const dRet = clone(d);
    dRet.hosts.find(h => h.id === "srv-b").returned = NOW - 1.3 * H;
    const evRet = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.9 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.0 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-b": [],
    }};
    const AR = pjCtx(dRet, evRet);
    const whyRet = run(AR, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyRet.length === 1 && whyRet[0].short === "srv-a 掉线" && whyRet[0].t0 === NOW - 1.3 * H && whyRet[0].t1 === NOW - 1.0 * H,
      "srv-b 归还前在线，仅归还后的 [NOW-1.3H, NOW-1.0H] 单消费机应标 srv-a 掉线：" + JSON.stringify(whyRet));
    const dRetAfter = clone(d);
    dRetAfter.hosts.find(h => h.id === "srv-b").returned = NOW - 10 * 60;
    const AR2 = pjCtx(dRetAfter, evRet);
    const whyRetAfter = run(AR2, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(!whyRetAfter.some(x => /全池|掉线/.test(x.short || "")), "srv-b 在整段历史空档之后才归还时，不应误标全池掉线：" + JSON.stringify(whyRetAfter));

    // 8. Codex P2-2：消费机停摆原因交替变化时保留边界分段，不把从未同时掉线的两段合并误标为「全池掉线」
    const evAlt = {colors: ev.colors, occ: {}, events: {
      "srv-a": [
        {t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"},
        {t: NOW - 1.5 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"},
        {t: NOW - 1.5 * H, kind: "override", host: "srv-a", msg: "临时指令：暂停 proj-a", act: "add", okind: "pause", target: "proj-a", until: NOW - 1.2 * H, at: NOW - 1.5 * H},
      ],
      "srv-b": [
        {t: NOW - 1.8 * H, kind: "override", host: "srv-b", msg: "临时指令：暂停 proj-a", act: "add", okind: "pause", target: "proj-a", until: NOW - 1.5 * H, at: NOW - 1.8 * H},
        {t: NOW - 1.5 * H, kind: "host_down", host: "srv-b", msg: "srv-b 掉线"},
        {t: NOW - 1.2 * H, kind: "host_up", host: "srv-b", msg: "srv-b 恢复"},
      ],
    }};
    const AA = pjCtx(d, evAlt);
    const whyAlt = run(AA, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyAlt.length === 2 && whyAlt.every(x => x.short === "全池停摆"), "原因交替变化的两段均应标为全池停摆而非全池掉线：" + JSON.stringify(whyAlt));
    ok(whyAlt.every(x => x.text.includes("暂停") && x.text.includes("掉线")), "悬停应同时保留暂停与掉线原因：" + JSON.stringify(whyAlt));

    // 9. Codex 第2轮 P2-1：曾认领过任务的已出池旧机不在 lane.consumers 也不在 D.hosts 时，仅参与事件查找，不阻塞当前消费机全掉线的「全池掉线」归因
    const dEx = clone(d);
    const exLane = dEx.lanes.find(l => l.id === sl);
    exLane.consumers = ["srv-a", "srv-b"];
    dEx.jobs.push({id: "sh_old_ex", lane: sl, group: null, status: "done", host: "srv-exited", start_ts: NOW - 4 * H, end_ts: NOW - 3.5 * H, est_min: 30, actual_min: 30});
    const AEx = pjCtx(dEx, evAllDown);
    const whyEx = run(AEx, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyEx.length === 1 && whyEx[0].short === "全池掉线", "已出池历史认领机不应阻塞有效消费机全掉线的归因：" + JSON.stringify(whyEx));

    // 10. Codex 第2轮 P2-2：按 borrow.since 裁剪借用机参与区间；仅剩 srv-a 时显示主机名（#1613）
    const dJoinAfter = clone(dBrw);
    dJoinAfter.hosts.find(h => h.id === "srv-ext").borrow = {holder: "组员丙", since: NOW - 30 * 60, until: NOW + 2 * H};
    const evOnlyADown = {colors: ev.colors, occ: {}, events: {
      "srv-a": [{t: NOW - 1.8 * H, kind: "host_down", host: "srv-a", msg: "srv-a 掉线"}, {t: NOW - 1.2 * H, kind: "host_up", host: "srv-a", msg: "srv-a 恢复"}],
      "srv-ext": [],
    }};
    const AJA = pjCtx(dJoinAfter, evOnlyADown);
    const whyJA = run(AJA, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyJA.length === 1 && whyJA[0].short === "srv-a 掉线" && whyJA[0].t0 === NOW - 1.8 * H && whyJA[0].t1 === NOW - 1.2 * H,
      "空档结束后才借入的借用机不应抹掉历史 srv-a 掉线：" + JSON.stringify(whyJA));

    const dJoinMid = clone(dBrw);
    dJoinMid.hosts.find(h => h.id === "srv-ext").borrow = {holder: "组员丙", since: NOW - 1.5 * H, until: NOW + 2 * H};
    const AJM = pjCtx(dJoinMid, evOnlyADown);
    const whyJM = run(AJM, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whyJM.length === 1 && whyJM[0].short === "srv-a 掉线" && whyJM[0].t0 === NOW - 1.8 * H && whyJM[0].t1 === NOW - 1.5 * H,
      "空档中段借入的借用机仅应保留借入前的 srv-a 掉线区间：" + JSON.stringify(whyJM));

    const dAllFuture = clone(dBrw);
    dAllFuture.lanes.find(l => l.id === sl).consumers = ["srv-ext"];
    dAllFuture.hosts.find(h => h.id === "srv-ext").borrow = {holder: "组员丙", since: NOW - 30 * 60, until: NOW + 2 * H};
    const AAF = pjCtx(dAllFuture, evOnlyADown);
    const whyAF = run(AAF, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(!whyAF.some(x => /全池|掉线/.test(x.short || "")), "空活跃护栏：时段内无已借入消费机时绝不误标掉线：" + JSON.stringify(whyAF));

    // 11. 独立兜底审查 P2-1：已归还借用机不在 D.hosts 时，通过后端下发的 lane.consumer_spans 仍能精确按 [since, returned) 裁剪历史空档；归还后单机显示主机名（#1613）
    const dSpan = clone(d);
    const spLane = dSpan.lanes.find(l => l.id === sl);
    spLane.consumers = ["srv-a", "srv-ret-ghost"];
    spLane.consumer_spans = {"srv-ret-ghost": [NOW - 5 * H, NOW - 1.3 * H]};
    const ASp = pjCtx(dSpan, evRet);
    const whySp = run(ASp, `gapWhy(D.lanes.find(l => l.id === "${sl}"), ${NOW - 2 * H}, ${NOW - 50 * 60}, hostBands("pool"))`);
    ok(whySp.length === 1 && whySp[0].short === "srv-a 掉线" && whySp[0].t0 === NOW - 1.3 * H && whySp[0].t1 === NOW - 1.0 * H,
      "不在 D.hosts 中的已归还借用机经 consumer_spans 应精准在归还前不误标、归还后标 srv-a 掉线：" + JSON.stringify(whySp));
  });

  t("project", "#1613 尾部空档优先后端阻塞态、软截止不计停摆、单机显示主机名与历史空档分段归因", () => {
    const mkShared = (consumers, jobs, lanePatch, events, hostsExtra = []) => {
      const d = J("project_shared.json"), sl = "ps/jobs/s.txt";
      d.hosts = d.hosts.filter(h => h.id === "pool" || consumers.includes(h.id) || hostsExtra.some(x => x.id === h.id));
      for (const h of d.hosts) {
        if (h.id === "srv-a" || h.id === "srv-b") {
          delete h.borrow;
          h.pool_id = "shared";
          h.pool_label = "共有算力池";
          h.caps = {source: "hosts", link: "ssh", ops: [], runner: "worker", home: ["shared", ""], disk_scan: "shared", claim: true, lifetime: "owned", deadline: false, billing: "none", platform_ops: "none", tenancy: "public", keepalive: "none", pool: "shared"};
        }
      }
      d.hosts.push(...hostsExtra);
      const ln = d.lanes.find(l => l.id === sl);
      Object.assign(ln, {consumers, unfinished: 1, dep: null, paused: null, waiting: null, stuck: null, bad: {}, head: null, managed: true}, lanePatch);
      d.jobs = jobs;
      d.attempts = [];
      return {ctx: pjCtx(d, {colors: EVN.colors, occ: {}, events}), sl};
    };

    // 1. 20 小时前 60 秒即撤销的无目标截止 + 当前 lane.dep='failed' 尾部空档 → 主标签必须显示前置任务失败
    const {ctx: A1, sl: sl1} = mkShared(
      ["srv-a"],
      [
        {id: "pilot_job", lane: "ps/jobs/s.txt", group: null, status: "failed", host: "srv-a", start_ts: NOW - 21 * H, end_ts: NOW - 20 * H, est_min: 60},
        {id: "eval_job", lane: "ps/jobs/s.txt", group: null, status: "queued", deps: [["proj-a", "pilot_job"]], wait: [["proj-a", "pilot_job"]]},
      ],
      {dep: "failed", head: "eval_job", bad: {eval_job: "failed"}, waiting: "等的 pilot_job 跑失败了，不会放行"},
      {"srv-a": [
        {t: NOW - 20 * H, kind: "override", host: "srv-a", msg: "临时指令：截止", act: "add", okind: "deadline", target: null, until: NOW - 8 * H},
        {t: NOW - 20 * H + 60, kind: "override", host: "srv-a", msg: "撤销临时指令：deadline", act: "rm", okind: "deadline", target: null},
      ]}
    );
    run(A1, `TL.v = {a: ${-22 * H}, b: ${H}}; drawTimeline()`);
    const g1 = run(A1, `laneGaps(D.lanes.find(l => l.id === "${sl1}"), jobsOf("${sl1}"), hostBands("pool"))`).find(g => g.now);
    ok(g1 && g1.why[0].short === "前置任务 pilot_job 失败", "当前尾部空档应优先显示前置任务失败：" + JSON.stringify(g1));
    ok(g1.why.some(x => x.k === "deadline_soft" && x.noAt && x.text.includes("不计入整池停摆")), "无 at 的历史截止应仅作为参考留在悬停详情中：" + JSON.stringify(g1.why));
    const tl1 = el(A1, "tlbox").innerHTML;
    has(tl1, "前置任务 pilot_job 失败", "时间线 SVG 主标签应显示前置任务失败");
    ok(!tl1.includes("全池截止"), "时间线不应再误显全池截止");
    clean(tl1, "#1613 尾部死依赖时间线");

    // 2. 当前尾部空档优先级：暂停 > waiting/stuck > 全员停止放行 > 等待调度；历史短截止不劫持
    const {ctx: A2, sl: sl2} = mkShared(
      ["srv-a"],
      [
        {id: "j_done", lane: "ps/jobs/s.txt", group: null, status: "done", host: "srv-a", start_ts: NOW - 4 * H, end_ts: NOW - 3 * H, est_min: 60},
        {id: "j_q", lane: "ps/jobs/s.txt", group: null, status: "queued"},
      ],
      {paused: "人工暂停检查"},
      {"srv-a": [
        {t: NOW - 2 * H, kind: "override", host: "srv-a", msg: "临时指令：续租截止", act: "add", okind: "deadline", target: null, until: NOW + H, at: NOW - 1.5 * H},
        {t: NOW - 2 * H + 60, kind: "override", host: "srv-a", msg: "撤销临时指令：deadline", act: "rm", okind: "deadline", target: null},
      ]}
    );
    const g2 = run(A2, `laneGaps(D.lanes.find(l => l.id === "${sl2}"), jobsOf("${sl2}"), hostBands("pool"))`).find(g => g.now);
    ok(g2.why[0].short === "已暂停：人工暂停检查", "暂停应压过历史截止：" + JSON.stringify(g2.why));
    run(A2, `Object.assign(D.lanes.find(l => l.id === "${sl2}"), {paused: null, waiting: "显存不够", stuck: "预计超 7 天"})`);
    const g2w = run(A2, `laneGaps(D.lanes.find(l => l.id === "${sl2}"), jobsOf("${sl2}"), hostBands("pool"))`).find(g => g.now);
    ok(g2w.why[0].short === "等待：显存不够", "waiting 应压过历史截止：" + JSON.stringify(g2w.why));
    run(A2, `Object.assign(D.lanes.find(l => l.id === "${sl2}"), {waiting: null, stuck: null})`);
    const g2u = run(A2, `laneGaps(D.lanes.find(l => l.id === "${sl2}"), jobsOf("${sl2}"), hostBands("pool"))`).find(g => g.now);
    ok(g2u.why[0].short === "等待调度", "无明确阻塞且非当前停机时应回退为等待调度而非历史截止：" + JSON.stringify(g2u.why));

    // 3. 未到 o.at 的自动续租/维护截止不计入 POOL_OUTAGE_K 整池停摆集；单机分别显示主机名；双机到点后才显示全池暂停放行
    const {ctx: A3, sl: sl3} = mkShared(
      ["srv-a"],
      [
        {id: "j_done", lane: "ps/jobs/s.txt", group: null, status: "done", host: "srv-a", start_ts: NOW - 4 * H, end_ts: NOW - 3 * H, est_min: 60},
        {id: "j_q", lane: "ps/jobs/s.txt", group: null, status: "queued"},
      ],
      {},
      {"srv-a": [{t: NOW - 2 * H, kind: "override", host: "srv-a", msg: "临时指令：续租截止", act: "add", okind: "deadline", target: null, until: NOW + 12 * H, at: NOW + 2 * H}]}
    );
    const hbSoft = run(A3, 'hostBands("srv-a")');
    ok(!hbSoft.iv.some(x => x.k === "deadline") && hbSoft.iv.some(x => x.k === "deadline_soft" && x.short === "续租限制"),
      "未到 o.at 的自动续租截止应画 deadline_soft（续租限制）而非 hard deadline：" + JSON.stringify(hbSoft.iv));
    ok(run(A3, `sharedPoolOutages(["srv-a"], ${NOW - 3 * H}, ${NOW}, D.lanes.find(l => l.id === "${sl3}"))`).length === 0,
      "未到 o.at 的软截止绝不计入 POOL_OUTAGE_K");
    const softRes = run(A3, `sharedSoftLimits(["srv-a"], ${NOW - 3 * H}, ${NOW}, D.lanes.find(l => l.id === "${sl3}"))`);
    ok(softRes.length === 1 && softRes[0].short === "srv-a 续租限制", "单消费机软限流应显示主机名：" + JSON.stringify(softRes));
    const g3 = run(A3, `laneGaps(D.lanes.find(l => l.id === "${sl3}"), jobsOf("${sl3}"), hostBands("pool"))`).find(g => g.now);
    ok(g3.why[0].short === "等待调度", "未到 o.at 时尾部空档不应误标停止放行：" + JSON.stringify(g3.why));

    // 到点后：单消费机显示「srv-a 已停止放行」；borrow 显示「srv-a 已到归还时间」；双消费机均到点才显示「全池暂停放行」
    run(A3, `EV.events["srv-a"] = [{t: ${NOW - 2 * H}, kind: "override", host: "srv-a", msg: "临时指令：续租截止", act: "add", okind: "deadline", target: null, until: ${NOW + 12 * H}, at: ${NOW - H}}]`);
    const g3h = run(A3, `laneGaps(D.lanes.find(l => l.id === "${sl3}"), jobsOf("${sl3}"), hostBands("pool"))`).find(g => g.now);
    ok(g3h.why[0].short === "srv-a 已停止放行", "单消费机到点后应显示 srv-a 已停止放行：" + JSON.stringify(g3h.why));
    run(A3, `EV.events["srv-a"] = [{t: ${NOW - 2 * H}, kind: "override", host: "srv-a", msg: "临时指令：约定归还", act: "add", okind: "deadline", target: "borrow", until: ${NOW + 12 * H}, at: ${NOW - H}}]`);
    const g3b = run(A3, `laneGaps(D.lanes.find(l => l.id === "${sl3}"), jobsOf("${sl3}"), hostBands("pool"))`).find(g => g.now);
    ok(g3b.why[0].short === "srv-a 已到归还时间", "单消费机到归还点应显示 srv-a 已到归还时间：" + JSON.stringify(g3b.why));

    const {ctx: A3m, sl: sl3m} = mkShared(
      ["srv-a", "srv-b"],
      [
        {id: "j_done", lane: "ps/jobs/s.txt", group: null, status: "done", host: "srv-a", start_ts: NOW - 4 * H, end_ts: NOW - 3 * H, est_min: 60},
        {id: "j_q", lane: "ps/jobs/s.txt", group: null, status: "queued"},
      ],
      {},
      {
        "srv-a": [{t: NOW - 2 * H, kind: "override", host: "srv-a", msg: "临时指令：续租截止", act: "add", okind: "deadline", target: null, until: NOW + 12 * H, at: NOW - H}],
        "srv-b": [{t: NOW - 2 * H, kind: "override", host: "srv-b", msg: "临时指令：续租截止", act: "add", okind: "deadline", target: null, until: NOW + 12 * H, at: NOW - 0.5 * H}],
      }
    );
    const outM = run(A3m, `sharedPoolOutages(["srv-a", "srv-b"], ${NOW - 3 * H}, ${NOW}, D.lanes.find(l => l.id === "${sl3m}"))`);
    ok(outM.length === 1 && outM[0].short === "全池暂停放行" && outM[0].t0 === NOW - 0.5 * H && outM[0].t1 === NOW,
      "双消费机均到点后才显示全池暂停放行且边界精确：" + JSON.stringify(outM));

    // 4. 历史空档分段归因：20 小时历史空档内仅 60 秒短事件 → 空间不足只留小标与悬停，其余时段标原因未记录
    const {ctx: A4} = mkShared(
      ["srv-a", "srv-b"],
      [
        {id: "j1", lane: "ps/jobs/s.txt", group: null, status: "done", host: "srv-a", start_ts: NOW - 22 * H, end_ts: NOW - 21 * H, est_min: 60},
        {id: "j2", lane: "ps/jobs/s.txt", group: null, status: "done", host: "srv-a", start_ts: NOW - H, end_ts: NOW - 0.5 * H, est_min: 30},
      ],
      {unfinished: 0},
      {
        "srv-a": [{t: NOW - 20 * H, kind: "override", host: "srv-a", msg: "临时指令：drain 主机", act: "add", okind: "drain", target: null, until: NOW - 20 * H + 60}],
        "srv-b": [{t: NOW - 20 * H, kind: "override", host: "srv-b", msg: "临时指令：drain 主机", act: "add", okind: "drain", target: null, until: NOW - 20 * H + 60}],
      }
    );
    run(A4, `TL.v = {a: ${-23 * H}, b: ${H}}; drawTimeline()`);
    const tl4 = el(A4, "tlbox").innerHTML;
    has(tl4, 'class="gap-mk"', "短时历史事件空间不足时应留轻量标记");
    has(tl4, "原因未记录", "其余未覆盖的历史空档应标原因未记录而不被短事件代表");
    ok(!tl4.includes(">全池drain<"), "60 秒历史事件不应撑出覆盖 20 小时的标签");
    has(tips(tl4), "全池drain", "短时历史事件悬停详情仍应保留");
    clean(tl4, "#1613 历史空档分段归因");

    // 5. 维护截止软/硬分段 + missing/cycle/win_deadlock 死依赖标签 + 宽历史空档多段独立标签
    const {ctx: A5} = mkShared(
      ["srv-a"],
      [
        {id: "j1", lane: "ps/jobs/s.txt", group: null, status: "done", host: "srv-a", start_ts: NOW - 6 * H, end_ts: NOW - 5 * H, est_min: 60},
        {id: "j2", lane: "ps/jobs/s.txt", group: null, status: "done", host: "srv-a", start_ts: NOW - H, end_ts: NOW - 0.5 * H, est_min: 30},
      ],
      {unfinished: 0},
      {"srv-a": [
        {t: NOW - 5 * H, kind: "override", host: "srv-a", msg: "维护截止", act: "add", okind: "deadline", target: "maint-1", until: NOW - H, at: NOW - 3 * H},
      ]}
    );
    run(A5, `TL.v = {a: ${-6 * H}, b: ${H}}; drawTimeline()`);
    const tl5 = el(A5, "tlbox").innerHTML;
    has(tl5, "srv-a 维护限制", "到点前时段应单独显示维护限制");
    has(tl5, "srv-a 已到维护截止", "到点后时段应单独显示维护截止");
    const ddMiss = run(A5, `deadDepWhy({id: "ps/jobs/s.txt", dep: "missing", waiting: "找不到等的 ghost_job（清单未登记）"}).short`);
    ok(ddMiss === "前置任务 ghost_job 缺失", "missing 死依赖标签不对：" + ddMiss);
    const ddCyc = run(A5, `deadDepWhy({id: "ps/jobs/s.txt", dep: "cycle", cycles: ["job_a", "job_b"]}).short`);
    ok(ddCyc === "依赖成环：job_a、job_b", "cycle 死依赖标签不对：" + ddCyc);
    const ddWin = run(A5, `deadDepWhy({id: "ps/jobs/s.txt", dep: "cycle", win_deadlock: true}).short`);
    ok(ddWin === "并行窗口依赖死锁", "win_deadlock 标签不对：" + ddWin);

    // 6. R1 P2 回归：历史空档完全落在 deadline_soft 内且存在更高优先级 wait（如显存不够）时，主标签保留具体等待原因，段级悬停同时含等待与软限流说明；硬停摆仍压过 wait
    const {ctx: A6} = mkShared(
      ["srv-a"],
      [
        {id: "j1", lane: "ps/jobs/s.txt", group: null, status: "done", host: "srv-a", start_ts: NOW - 6 * H, end_ts: NOW - 5 * H, est_min: 60},
        {id: "j2", lane: "ps/jobs/s.txt", group: null, status: "done", host: "srv-a", start_ts: NOW - 2 * H, end_ts: NOW - H, est_min: 60},
      ],
      {unfinished: 0},
      {"srv-a": [
        {t: NOW - 6 * H, kind: "override", host: "srv-a", msg: "临时指令：续租截止", act: "add", okind: "deadline", target: null, until: NOW + 4 * H, at: NOW - H},
        {t: NOW - 3.5 * H, kind: "wait", host: "srv-a", project: "proj-a", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", name: "j2", why: "显存不够"},
      ]}
    );
    run(A6, `TL.v = {a: ${-6 * H}, b: ${H}}; drawTimeline()`);
    const tl6 = el(A6, "tlbox").innerHTML;
    has(tl6, ">等待：显存不够<", "软限流区间内存在具体 wait 时主标签应保留等待原因而非续租限制：" + tl6);
    ok(!tl6.includes(">srv-a 续租限制<"), "具体 wait 应压过软限流标签：" + tl6);
    has(tips(tl6), "显存不够", "段级悬停应含具体 wait 原因");
    has(tips(tl6), "srv-a 续租限制", "段级悬停应同时保留软限流说明");
    // 硬停摆（drain，p=4）仍应压过同段 wait（p=5）
    run(A6, `EV.events["srv-a"] = [
      {t: ${NOW - 5 * H}, kind: "override", host: "srv-a", msg: "临时指令：drain 主机", act: "add", okind: "drain", target: null, until: ${NOW - 2 * H}},
      {t: ${NOW - 3.5 * H}, kind: "wait", host: "srv-a", project: "proj-a", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", name: "j2", why: "显存不够"},
    ]; drawTimeline()`);
    const tl6h = el(A6, "tlbox").innerHTML;
    has(tl6h, ">srv-a 已停止放行<", "硬停摆区间仍应压过 wait 事件：" + tl6h);
    ok(!tl6h.includes(">等待：显存不够<"), "硬停摆区间不应被 wait 事件替换标签：" + tl6h);
    // 软限流段（[NOW-5H, NOW-3H]）与未覆盖段（[NOW-3H, NOW-2H]）：wait 仅发生在未覆盖段时，软限流段仍保留「维护限制」且未覆盖段显示 wait
    run(A6, `EV.events["srv-a"] = [
      {t: ${NOW - 5 * H}, kind: "override", host: "srv-a", msg: "维护截止", act: "add", okind: "deadline", target: "maint-1", until: ${NOW - 3 * H}, at: ${NOW - 2.5 * H}},
      {t: ${NOW - 2.5 * H}, kind: "wait", host: "srv-a", project: "proj-a", root: "/data/me/proj-a/ps", queue: "jobs/s.txt", name: "j2", why: "等卡"},
    ]; TL.v = {a: ${-6 * H}, b: ${H}}; drawTimeline()`);
    const tl6s = el(A6, "tlbox").innerHTML;
    has(tl6s, "srv-a 维护限制", "wait 不在软限流段内时软限流段应保留自身标签：" + tl6s);
    has(tl6s, "等待：等卡", "未覆盖段仍应显示落在该段的 wait 原因：" + tl6s);
    clean(tl6s, "#1613 R1 P2 软限流与 wait 优先级分段");
  });

}

function registerProjectMultiGpuAndDepBtn(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "#889 PR3 项目页多卡显存分布、单卡峰值、8卡标题芯片折叠、非零物理卡号 busy 下标回归与 XSS 转义", () => {
    const {PJMG} = ctx;
    const A = pjCtx(PJMG, EVN);
    const html = app(A);
    clean(html, "#889 多卡项目页");
    has(html, "GPU 0,1", "运行中 2 卡任务应展示占用卡号 GPU 0,1");
    has(html, "GPU 0,1,2,3", "运行中 4 卡任务应展示占用卡号 GPU 0,1,2,3");
    has(html, 'class="vram-dist"', "多卡运行中任务应展示逐卡显存分布 .vram-dist");
    has(html, 'class="vram-pill num hi">#0 22.0G↑', "不均衡任务应高亮最重卡 #0 22.0G↑");
    has(html, "显存不均衡", "不均衡任务应标出显存不均衡徽标");
    has(html, "单卡峰 <b>24.0</b> GiB", "多卡任务应展示单卡峰值 vram_card_peak");
    // 8 卡主机标题栏 .hhd .chips 应折叠为单枚汇总芯片而非平铺 8 枚 GPU 芯片
    const resHtml = run(A, "resourcesCard()");
    const h8Pos = resHtml.indexOf("gpu8-d（8卡 A100）");
    ok(h8Pos >= 0, "项目页资源卡应渲染 8 卡主机");
    const h8Hd = resHtml.slice(h8Pos, resHtml.indexOf('<div class="minis">', h8Pos));
    has(h8Hd, "A100 ×8 · 温", "8 卡主机 .hhd .chips 应折叠为紧凑汇总芯片");
    has(h8Hd, "· 功", "8 卡主机汇总芯片应含功耗范围");
    ok((h8Hd.match(/class="chip\b/g) || []).length === 1, "8 卡主机标题行应只渲染 1 枚汇总芯片防撑爆标题行");
    has(tips(h8Hd), "GPU7", "8 卡汇总芯片悬停应完整保留 GPU7 明细");
    // 展开任务明细并切全部，验证已完成多卡任务单卡峰值
    run(A, 'SS.set("jobsOpen", true); LS.set("filter", "all"); render()');
    const htmlAll = app(A);
    clean(htmlAll, "#889 多卡项目页（全部任务明细）");
    has(htmlAll, "单卡峰 24.0G", "已完成多卡任务明细应展示单卡峰值");
    // 回归：非零物理 g.index（如 GPU 2、3）按位置 g._gi 读 r.busy[g._gi]，不得越界取 r.busy[g.index]
    const SIdx = clone(PJMG);
    SIdx.hosts = [{
      id: "gpu-offset", label: "gpu-offset（非零卡号）", ok: true, stale: false, last_ok: NOW - 5,
      gpus: [
        {index: 2, name: "NVIDIA A100-SXM4-40GB", util: 88, mem_used: 20480, mem_total: 40960, temp: 68, power: 230, power_limit: 400},
        {index: 3, name: "NVIDIA A100-SXM4-40GB", util: 12, mem_used: 4096, mem_total: 40960, temp: 45, power: 90, power_limit: 400},
      ],
      busy: [{i: 2, now: 88, m10: 88, h1: 84, cov: 1800}, {i: 3, now: 12, m10: 12, h1: 15, cov: 1800}],
      cpu: {used: 4, quota: 16, cpus: 16, pct: 25}, mounts: [], checks: [],
    }];
    SIdx.history = [
      {t: NOW - 300, host: "gpu-offset", ok: true, util: [88, 12], busy: [88, 12], mem: [20480, 4096], cpu_pct: 25, ram: 10, disk: {}},
      {t: NOW - 60, host: "gpu-offset", ok: true, util: [86, 14], busy: [86, 14], mem: [20480, 4096], cpu_pct: 24, ram: 10, disk: {}},
    ];
    SIdx.lanes = []; SIdx.jobs = []; SIdx.groups = [];
    const AIdx = pjCtx(SIdx, {colors: {}, events: {}, occ: {}});
    const hIdx = app(AIdx);
    clean(hIdx, "#889 非零物理卡号 busy 下标回归");
    has(hIdx, "GPU2", "非零物理卡号应展示 GPU2");
    has(hIdx, "GPU3", "非零物理卡号应展示 GPU3");
    has(hIdx, "<path ", "非零物理卡号经 r.busy[g._gi] 应正确绘制 GPU 利用率折线而非越界空图");
    // 回归：纯 CPU 与普通单卡任务在 runItem 中不渲染 .j-mg-row
    const cpuItemHtml = run(A, `runItem({id: "cpu_r", lane: D.lanes[0].id, status: "running", gpus: [], gpu_n: 0, vram: 0, vram_peak: 0, vram_card_peak: 0, start_ts: NOW - 60, elapsed_min: 1, remaining_min: 10, dur_min: 11, eta_ts: NOW + 600, eta_source: "估时"}, D.lanes[0])`);
    ok(!cpuItemHtml.includes("j-mg-row"), "纯 CPU 任务运行项不应渲染多卡显存分布行 .j-mg-row");
    const oneItemHtml = run(A, `runItem({id: "one_r", lane: D.lanes[0].id, status: "running", gpus: [0], gpu_n: 1, vram: 10240, vram_peak: 10240, vram_card_peak: 10240, start_ts: NOW - 60, elapsed_min: 1, remaining_min: 10, dur_min: 11, eta_ts: NOW + 600, eta_source: "估时"}, D.lanes[0])`);
    ok(!oneItemHtml.includes("j-mg-row"), "普通单卡任务运行项不应渲染多卡显存分布行 .j-mg-row");
    // XSS 转义
    const SE = clone(PJMG);
    SE.jobs[0].id = "mp_" + BAD;
    SE.hosts.find(h => h.gpus?.length).gpus[0].name = "A100 " + BAD;
    clean(app(pjCtx(SE, EVN)), "#889 多卡项目页 XSS 转义");
  });
  t("project", "#905 项目页「依赖线」按钮按同项目依赖稳定常驻，拖动过画缓冲不污染图例", () => {
    const S = clone(PJ);
    const l0 = S.lanes[0].id, l1 = (S.lanes[1] || S.lanes[0]).id;
    S.hosts[0].lease_end = NOW + 3.5 * H;
    S.jobs = [
      {id: "dep_up", lane: l0, group: "alpha_", status: "done", start_ts: NOW - 3.5 * H, end_ts: NOW - 2.5 * H, dur_min: 60},
      {id: "dep_fail_buf", lane: l0, group: "alpha_", status: "failed", start_ts: NOW - 3.2 * H, end_ts: NOW - 2.7 * H, dur_min: 30},
      {id: "dep_dn", lane: l1, group: "alpha_", status: "running", start_ts: NOW - H, eta_ts: NOW + H, elapsed_min: 60, remaining_min: 60, dur_min: 120, deps: [[S.id, "dep_up"]]},
    ];
    S.attempts = [{lane: l0, name: "dep_fail_buf", t0: NOW - 3.4 * H, t1: NOW - 3.3 * H}];
    const ev = clone(EVN);
    ev.events = {
      [S.hosts[0].id]: [
        {t: NOW - 3.8 * H, kind: "override", okind: "drain", act: "add", msg: "缓冲区 drain"},
        {t: NOW - 2.5 * H, kind: "override", okind: "drain", act: "del", msg: "撤销 drain"},
        {t: NOW - 3 * H, kind: "renew", msg: "缓冲区续租"},
        {t: NOW - 1.5 * H, kind: "host_down", msg: "可视窗口掉线"},
        {t: NOW - H, kind: "host_up", msg: "恢复"},
      ],
    };
    ev.occ = {
      [S.hosts[0].id]: [
        {p: "proj-b", n: "buf_fail", lane: "车道 1", t0: NOW - 3.5 * H, t1: NOW - 2.5 * H, g: [0], st: "failed"},
        {p: "proj-b", n: "vis_run", lane: "车道 1", t0: NOW - H, t1: NOW + H, g: [0], st: "run"},
      ],
    };
    S.history = [
      {t: NOW - 3.5 * H, host: S.hosts[0].id, ok: true, util: [80], busy: [80], cpu_pct: 50},
      {t: NOW - 3 * H, host: S.hosts[0].id, ok: true, util: [82], busy: [82], cpu_pct: 55},
    ];
    S.util_hourly = {}; S.cpu_hourly = {};
    const A = pjCtx(S, ev); app(A);
    run(A, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    ok(run(A, "TL.pb.k") === 0, "静止帧应无过画缓冲");
    const bar0 = el(A, "tlbar").innerHTML, key0 = el(A, "tlkey").innerHTML;
    has(bar0, 'data-tldep aria-pressed="true"', "存在同项目依赖时即使一端在窗口外也应稳定显示「依赖线」按钮");
    has(key0, "连不上", "静止帧可视窗口内事件带应正常进图例");
    for (const label of ["依赖（after=）", ">失败<", "重开/重排", "暂停/drain/续租", "到期截止", "他项失败", "失败尝试", "GPU 利用率", "CPU 占用"]) {
      ok(!key0.includes(label), `静止帧窗口外缓冲元素不应进图例：${label}`);
    }
    // 开启拖动过画缓冲（B.k = 0.5，左/右各多画 2H，覆盖 [NOW - 4H, NOW + 4H]）
    run(A, "TL.d = {x: 0, r: tlRange(), moved: true}; tlLock(); drawTimeline()");
    ok(run(A, "TL.pb.k") === 0.5, "拖动平移应启用过画缓冲 B.k=0.5");
    const svg1 = el(A, "tlbox").innerHTML, bar1 = el(A, "tlbar").innerHTML, key1 = el(A, "tlkey").innerHTML;
    has(svg1, 'data-a="dep_up" data-b="dep_dn"', "拖动过画缓冲应照常绘制缓冲区内依赖边供平移层露出");
    has(svg1, "buf_fail", "拖动过画缓冲应照常绘制缓冲区内他项占用条");
    has(svg1, "缓冲区续租", "拖动过画缓冲应照常绘制缓冲区内主机竖线");
    has(svg1, "缓冲区 drain", "拖动过画缓冲应照常绘制缓冲区内事件色带");
    has(bar1, 'data-tldep aria-pressed="true"', "拖动过画态「依赖线」按钮应保持存在");
    ok(key1 === key0, `拖动过画态图例不应闪现窗口外条目：\n静止=${key0}\n拖动=${key1}`);
    // 松手恢复静止帧（B.k = 0）
    run(A, "TL.d = null; TL.lk = null; drawTimeline()");
    ok(run(A, "TL.pb.k") === 0, "松手后应回到无过画缓冲");
    const bar2 = el(A, "tlbar").innerHTML, key2 = el(A, "tlkey").innerHTML;
    has(bar2, 'data-tldep aria-pressed="true"', "松手后「依赖线」按钮不得消失");
    ok(key2 === key0, "松手后图例应与静止/拖动帧完全一致");
    // 拉宽视窗使依赖边两端均可见时，图例正常列出依赖
    run(A, `TL.v = {a: ${-6 * H}, b: ${2 * H}}; drawTimeline()`);
    has(el(A, "tlkey").innerHTML, "依赖（after=）", "依赖边两端均在可视窗口内时图例应显示依赖");
    // 仅跨项目依赖或无依赖项目：静止与拖动过画态均不显示「依赖线」按钮
    const Sx = clone(S);
    Sx.jobs.forEach(j => { j.deps = j.id === "dep_dn" ? [["other-proj", "ext_job"]] : undefined; });
    const Ax = pjCtx(Sx, ev); app(Ax);
    run(Ax, `TL.v = {a: ${-2 * H}, b: ${2 * H}}; drawTimeline()`);
    ok(!el(Ax, "tlbar").innerHTML.includes("data-tldep"), "仅跨项目依赖时静止态不应显示「依赖线」按钮");
    run(Ax, "TL.d = {x: 0, r: tlRange(), moved: true}; tlLock(); drawTimeline()");
    ok(!el(Ax, "tlbar").innerHTML.includes("data-tldep"), "仅跨项目依赖时拖动过画态也不应显示「依赖线」按钮");
  });
}

function registerProjectBottleneck920(ctx) {
  const {path, J, ok, t, ta, BAD, BADESC, raw, text, tips, clean, has, clone, pgSrc, ovHtml, pgHtml, OV, PJ, PJE, PJS, EVN, EVE, NOW, H, mkCtx, run, fire, leak, ADMIN_ME, pjCtx, el, app, page, accCtx} = ctx;
  t("project", "推演 Top 瓶颈归因（#920）：全部完成悬停/明细弹窗与车道提示清晰展示，异常输入不漏 XSS/NaN", () => {
    const h = app(P);
    clean(h, "项目页归因");
    const tt = tips(h);
    has(tt, "主要影响因素", "全部完成与车道提示应展示主要影响因素");
    has(tt, "未知时长在跑任务，推演按统计寿命估时释放", "悬停应含 unknown_run 文案");
    has(tt, "临期/借用主机将于", "悬停应含 host_cut 退场时刻");
    has(tt, "内存记账空间偏紧", "悬停应含 static_cap(ram) 文案");
    run(P, 'openKpi("done")');
    const mod = el(P, "kpi-modal-bd").innerHTML;
    clean(mod, "全部完成弹窗");
    has(mod, "主要影响因素", "弹窗应有主要影响因素小节");
    has(mod, "未知时长在跑", "弹窗应展示短标签");
    has(mod, "临期主机退场", "弹窗应展示临期退场短标签");
    has(mod, "内存受限", "弹窗应展示资源受限短标签");
    run(P, "closeKpi()");
    // 恶意非白名单、原型链键、布尔/数组穿透、越界时间戳与未知首项必须安全处理，不触发 XSS、不崩溃且不漏 undefined/NaN
    const X = clone(PJ);
    X.eta_reasons = [
      {k: "ext_busy", n: 2},
      {k: "fair_share", n: "NaN"},
      {k: "static_cap", sub: BAD, n: 1},
      {k: "static_cap", sub: "toString", n: 1},
      {k: "static_cap", sub: "constructor", n: 1},
      {k: "ext_busy", n: true},
      {k: "host_cut", n: true, at: true},
      {k: "host_cut", n: 1, at: 1e15},
      {k: BAD, n: 1, text: BAD},
    ];
    // 车道首项为未知枚举，次项为合法 ext_busy：「各车道预计完成」副标题应跳过未知首项显示「外部占卡」
    X.lanes[0].eta_reasons = [{k: "future_unknown", n: 1}, {k: "ext_busy", n: 2}];
    const Q = pjCtx(X, EVN), hq = app(Q);
    clean(hq, "恶意归因快照");
    ok(!leak(hq), "恶意 eta_reasons 字段不得发生 XSS 泄露");
    ok(!hq.includes("native code") && !hq.includes("function toString"), "原型链键不得污染渲染");
    const doneCardQ = hq.match(/data-kpi="done"[^>]*data-tip="([^"]*)"/);
    const doneTipQ = doneCardQ ? doneCardQ[1] : "";
    const doneBodyQ = run(Q, "KPI_MAP.done.body");
    ok(doneCardQ && doneBodyQ, "恶意归因快照应渲染全部完成 KPI 悬停与明细");
    has(doneTipQ, "外部进程/预留占用 2 张卡");
    has(doneTipQ, "公平份额分流");
    has(doneTipQ, "主机资源容量限制并发");
    has(doneTipQ, "临期/借用主机退场，后半程算力减少");
    ok(!doneTipQ.includes("占用 1 张卡") && !doneTipQ.includes("主机将于"), "布尔 n/at 或越界 at 不得穿透为 1 或退场时间");
    ok(!doneBodyQ.includes("占用 1 张卡") && !doneBodyQ.includes("主机将于"), "全部完成明细布尔 n/at 或越界 at 不得穿透为 1 或退场时间");
    const extBool = run(Q, 'etaReasonText({k: "ext_busy", n: true})');
    const cutBool = run(Q, 'etaReasonText({k: "host_cut", n: true, at: true})');
    const cutHuge = run(Q, 'etaReasonText({k: "host_cut", n: 1, at: 1e15})');
    ok(!extBool.includes("占用 1 张卡") && !extBool.includes("1"), "ext_busy 布尔 n 不得穿透为 1：" + extBool);
    ok(!cutBool.includes("1") && !cutBool.includes("将于") && !/\d{2}-\d{2}/.test(cutBool), "host_cut 布尔 n/at 不得穿透为 1 或日期：" + cutBool);
    ok(!cutHuge.includes("将于") && !/\d{2}-\d{2}/.test(cutHuge), "host_cut 越界 at 不得穿透为日期：" + cutHuge);
    run(Q, 'openKpi("done")');
    const modQ = el(Q, "kpi-modal-bd").innerHTML;
    clean(modQ, "恶意归因弹窗");
    ok(!modQ.includes("占用 1 张卡") && !modQ.includes("主机将于"), "弹窗布尔 n/at 或越界 at 不得穿透为 1 或退场时间");
    has(modQ, "外部占卡", "车道首项为未知枚举时副标题应跳过并取后续合法归因");
    run(Q, "closeKpi()");
    // D.eta_reasons 缺失且 busy[0].eta_reasons 为非数组真值：整页 render 不崩溃
    const NonArr = clone(PJ);
    delete NonArr.eta_reasons;
    NonArr.lanes[0].eta_reasons = {k: "ext_busy", n: 1};
    const NA = pjCtx(NonArr, EVN), hna = app(NA);
    clean(hna, "非数组 busy[0].eta_reasons 不崩溃");
    // prepping 态（临时主机准备中，lane.prep=true 且 all_done_ts=null）即使 lane 残留归因也不在「全部完成」KPI 悬停与弹窗展示主要影响因素
    const Prep = clone(PJ);
    delete Prep.eta_reasons;
    Prep.all_done_ts = null;
    Prep.lanes[0].prep = true;
    Prep.lanes[0].eta_reasons = [{k: "ext_busy", n: 2}];
    const PR = pjCtx(Prep, EVN), hpr = app(PR);
    clean(hpr, "prepping 态屏蔽归因");
    const doneTipPrep = run(PR, `KPI_MAP.done.body`);
    ok(!doneTipPrep.includes("主要影响因素"), "prepping 态全部完成明细不应展示主要影响因素");
    const doneCardMatch = hpr.match(/data-kpi="done"[^>]*data-tip="([^"]*)"/);
    ok(doneCardMatch && !doneCardMatch[1].includes("主要影响因素"), "prepping 态全部完成 KPI 悬停不应展示主要影响因素");
    run(PR, 'openKpi("done")');
    ok(!el(PR, "kpi-modal-bd").innerHTML.includes("主要影响因素"), "prepping 态弹窗不应展示主要影响因素");
    run(PR, "closeKpi()");
    // 无未完成任务态（!end && !busy.length）即使残留 D.eta_reasons 也不在「全部完成」KPI 展示主要影响因素
    const Idle = clone(PJ);
    Idle.all_done_ts = null;
    Idle.lanes.forEach(l => { l.unfinished = 0; l.eta_ts = null; });
    Idle.eta_reasons = [{k: "ext_busy", n: 2}];
    const ID = pjCtx(Idle, EVN), hid = app(ID);
    clean(hid, "无未完成态屏蔽归因");
    const idleCardMatch = hid.match(/data-kpi="done"[^>]*data-tip="([^"]*)"/);
    ok(idleCardMatch && !idleCardMatch[1].includes("主要影响因素"), "无未完成态全部完成 KPI 悬停不应展示主要影响因素");
    run(ID, 'openKpi("done")');
    ok(!el(ID, "kpi-modal-bd").innerHTML.includes("主要影响因素"), "无未完成态弹窗不应展示主要影响因素");
    run(ID, "closeKpi()");
    // P2a：完成时间区间（eta_hi）渲染、无 eta_hi 单值等价、XSS 注入防护与 prepping 屏蔽
    const nhCard = h.match(/data-kpi="done"[\s\S]*?<\/div><\/div>/);
    ok(nhCard && !nhCard[0].includes(" ~ "), "默认无 eta_hi 快照全部完成 KPI 应保持原单值");
    const WithHi = clone(PJ);
    WithHi.eta_hi = Math.round(NOW + 9 * H);
    WithHi.lanes[0].eta_hi = Math.round(NOW + 9 * H);
    const WH = pjCtx(WithHi, EVN), hwh = app(WH);
    clean(hwh, "含 eta_hi 区间快照");
    has(hwh, " ~ ", "含 eta_hi 的项目快照「全部完成」KPI 应展示基准 ~ 保守区间");
    has(tips(hwh), "保守估计", "「全部完成」悬停应说明区间右端保守口径");
    run(WH, 'openKpi("done")');
    const modRange = el(WH, "kpi-modal-bd").innerHTML;
    clean(modRange, "含 eta_hi 全部完成弹窗");
    has(modRange, " ~ ", "「全部完成」明细弹窗各车道应展示基准 ~ 保守区间");
    has(el(WH, "kpi-modal-help").innerHTML, 'class="kpop-help"', "含保守区间时「全部完成」标题栏应显示 ? 口径按钮");
    has(tips(el(WH, "kpi-modal-help").innerHTML), "保守估计", "「全部完成」? 口径应说明保守区间");
    run(WH, "closeKpi()");
    run(WH, "drawTimeline()");
    has(tips(el(WH, "tlbox").innerHTML), " ~ ", "时间线车道行悬停应展示基准 ~ 保守区间");
    const BadHi = clone(PJ);
    BadHi.eta_hi = BAD;
    BadHi.lanes[0].eta_hi = BAD;
    const BH = pjCtx(BadHi, EVN), hbh = app(BH);
    clean(hbh, "恶意 eta_hi 防 XSS");
    ok(!leak(hbh), "恶意 eta_hi 字符串不得引发 XSS 泄露");
    const bhCard = hbh.match(/data-kpi="done"[\s\S]*?<\/div><\/div>/);
    ok(bhCard && !bhCard[0].includes(" ~ "), "恶意 eta_hi 应被过滤并退回单值");
    // 越界 all_done_ts=1e15 不得渲染 NaN-NaN；prepping=true 与 paused 车道残留脏 eta_hi 均彻底屏蔽
    const BigEnd = clone(PJ);
    BigEnd.all_done_ts = 1e15;
    const hbe = app(pjCtx(BigEnd, EVN));
    clean(hbe, "越界 all_done_ts 防 NaN");
    ok(!hbe.includes("NaN-NaN"), "越界 all_done_ts 不得吐出 NaN-NaN");
    const PrepHi = clone(WithHi);
    PrepHi.lanes[0].prep = true;
    const PH = pjCtx(PrepHi, EVN), hph = app(PH);
    clean(hph, "prepping 屏蔽 eta_hi");
    const phCard = hph.match(/data-kpi="done"[\s\S]*?<\/div><\/div>/);
    ok(phCard && !phCard[0].includes(" ~ ") && !phCard[0].includes("保守估计"), "prepping 态 KPI 卡片与悬停均应屏蔽 eta_hi");
    run(PH, 'openKpi("done")');
    ok(!el(PH, "kpi-modal-bd").innerHTML.includes(" ~ "), "prepping 态弹窗各车道应屏蔽 eta_hi");
    run(PH, "closeKpi()");
    run(PH, "drawTimeline()");
    ok(!tips(el(PH, "tlbox").innerHTML).includes(" ~ "), "prepping 态时间线车道悬停应屏蔽 eta_hi");
    const PausedHi = clone(PJ);
    PausedHi.lanes[1].eta_ts = Math.round(NOW + 6 * H);
    PausedHi.lanes[1].eta_hi = Math.round(NOW + 12 * H);
    const PSH = pjCtx(PausedHi, EVN), hpsh = app(PSH);
    clean(hpsh, "暂停车道脏 eta_hi 屏蔽");
    const pshCard = hpsh.match(/data-kpi="done"[\s\S]*?<\/div><\/div>/);
    ok(pshCard && !pshCard[0].includes(" ~ "), "暂停车道残留 eta_hi 不得污染回退聚合 endHi");
    ok(/\.kpi\s+\.v\s+\.kpi-eta\s*\{[^}]*flex-wrap:\s*wrap/.test(pgHtml), "项目页缺少 .kpi-eta 防破框换行样式");
  });
  t("project", "#1780 all_done_ts 为空但仍有未完成任务时，KPI 卡片/悬停/弹窗不误报没有未完成的任务", () => {
    const doneCardOf = html => (html.match(/<div class="kpi[^"]*" data-kpi="done"[\s\S]*?<\/div><\/div>/) || [""])[0];
    // 1) 全超 7 天推演窗口
    const Hz = clone(PJ);
    Hz.all_done_ts = null;
    Hz.no_work_since = null;
    Hz.lanes = [{id: "L_hz", label: "超窗车道", host: "srv-a", queue: "jobs/hz.txt", alive: true, managed: true, total: 130, done: 6, failed: 0, unfinished: 124, eta_ts: null, stuck: "推演到 7 天后还没轮到"}];
    const HZ = pjCtx(Hz, EVN), hhz = app(HZ), chz = doneCardOf(hhz);
    clean(hhz, "全超 7 天 KPI");
    has(chz, "超 7 天", "全超 7 天主值应显示超 7 天");
    has(chz, "124 项未完成 · 超出 7 天推演窗口");
    for (const s of ["没有未完成的任务", "当前没有未完成的任务"]) ok(!chz.includes(s) && !tips(chz).includes(s), `超 7 天不应出现「${s}」`);
    run(HZ, 'openKpi("done")');
    const modHz = el(HZ, "kpi-modal-bd").innerHTML;
    clean(modHz, "全超 7 天弹窗");
    has(modHz, "超 7 天"); has(modHz, "超出 7 天推演窗口"); has(modHz, "超窗车道"); has(modHz, "124 项未完成"); has(modHz, "推演到 7 天后还没轮到");
    ok(!modHz.includes("没有未完成的任务") && !modHz.includes(">全部完成<"), "超 7 天弹窗不应显示全部完成或没有未完成的任务");
    run(HZ, "closeKpi()");
    // 2) 混合：超 7 天 + 依赖失败
    const Mix = clone(Hz);
    Mix.lanes.push({id: "L_dep", label: "依赖卡住", host: "srv-a", queue: "jobs/dep.txt", managed: true, total: 5, done: 1, failed: 0, unfinished: 4, eta_ts: null, stuck: "依赖失败：前置任务失败"});
    const MX = pjCtx(Mix, EVN), hmx = app(MX), cmx = doneCardOf(hmx);
    clean(hmx, "混合无 ETA KPI");
    has(cmx, "待定"); has(cmx, "128 项未完成 · 暂无法推演");
    ok(!cmx.includes("没有未完成的任务") && !tips(cmx).includes("没有未完成的任务"), "混合无 ETA 不应误报无任务");
    run(MX, 'openKpi("done")');
    const modMx = el(MX, "kpi-modal-bd").innerHTML;
    clean(modMx, "混合无 ETA 弹窗");
    has(modMx, "暂无法推演"); has(modMx, "暂无法推演的车道"); has(modMx, "超窗车道"); has(modMx, "依赖卡住"); has(modMx, "依赖失败：前置任务失败");
    has(modMx, 'kpop-item warn', "依赖失败车道应标 warn");
    ok(!modMx.includes("没有未完成的任务") && !modMx.includes(">全部完成<"), "混合无 ETA 弹窗不应显示全部完成或无任务");
    run(MX, "closeKpi()");
    // 3) 全暂停车道
    const Pz = clone(PJ);
    Pz.all_done_ts = null;
    Pz.no_work_since = null;
    Pz.lanes = [{id: "L_pz", label: "暂停车道", host: "srv-a", queue: "jobs/pz.txt", managed: true, paused: "手动暂停", total: 5, done: 2, failed: 0, unfinished: 3, eta_ts: null}];
    const PZ = pjCtx(Pz, EVN), hpz = app(PZ), cpz = doneCardOf(hpz);
    clean(hpz, "全暂停 KPI");
    has(cpz, "已暂停"); has(cpz, "3 项未完成 · 1 条车道暂停");
    ok(!cpz.includes("没有未完成的任务") && !cpz.includes("未计入"), "全暂停不应误报无任务或重复拼暂停提示");
    ok(!tips(cpz).includes("没有未完成的任务"), "全暂停悬停不应误报无任务");
    run(PZ, 'openKpi("done")');
    const modPz = el(PZ, "kpi-modal-bd").innerHTML;
    clean(modPz, "全暂停弹窗");
    has(modPz, "已暂停"); has(modPz, "3 项未完成，所在车道均已暂停");
    ok(!modPz.includes("没有未完成的任务") && !modPz.includes(">全部完成<"), "全暂停弹窗不应显示全部完成或无任务");
    run(PZ, "closeKpi()");
    // 4) 部分有 ETA + 另有 noEta 车道（保留 end 同时提示并在弹窗列出；PJ 自带 lc 这 1 条超窗 noEta 车道）
    const Part = clone(PJ);
    Part.lanes.push({id: "L_noeta", label: "无推演车道", host: "srv-a", queue: "jobs/n.txt", managed: true, total: 4, done: 0, failed: 0, unfinished: 4, eta_ts: null, stuck: "依赖失败：缺前置"});
    const PT = pjCtx(Part, EVN), hpt = app(PT), cpt = doneCardOf(hpt);
    clean(hpt, "部分有 ETA KPI");
    has(cpt, run(PT, `ts(${Part.all_done_ts})`), "有 ETA 时应保留预计完成时刻");
    has(cpt, "另有 2 条暂无法推演");
    has(tips(cpt), "另有 2 条车道（5 项未完成）暂无法推演，未计入预计时刻");
    run(PT, 'openKpi("done")');
    const modPt = el(PT, "kpi-modal-bd").innerHTML;
    has(modPt, "无推演车道"); has(modPt, "2 条无预计时刻"); has(modPt, "依赖失败：缺前置");
    run(PT, "closeKpi()");
    const PartHz = clone(PJ);
    PartHz.lanes.push({id: "L_hz2", label: "超窗补充", host: "srv-a", queue: "jobs/h2.txt", managed: true, total: 4, done: 0, failed: 0, unfinished: 4, eta_ts: null, stuck: "推演到 7 天后还没轮到"});
    const PHZ = pjCtx(PartHz, EVN), hphz = app(PHZ), cphz = doneCardOf(hphz);
    has(cphz, "另有 2 条超 7 天");
    has(tips(cphz), "另有 2 条车道（5 项未完成）超 7 天推演窗口，未计入预计时刻");
    // 5) 真无未完成任务仍保持原有文案且不展示主要影响因素
    const TrulyIdle = clone(PJ);
    TrulyIdle.all_done_ts = null;
    TrulyIdle.no_work_since = null;
    TrulyIdle.lanes.forEach(l => { l.unfinished = 0; l.eta_ts = null; l.paused = null; });
    TrulyIdle.eta_reasons = [{k: "ext_busy", n: 2}];
    const TI = pjCtx(TrulyIdle, EVN), hti = app(TI), cti = doneCardOf(hti);
    has(cti, "没有未完成的任务");
    ok(!tips(cti).includes("主要影响因素"), "真无任务不应展示主要影响因素");
    run(TI, 'openKpi("done")');
    const modTi = el(TI, "kpi-modal-bd").innerHTML;
    has(modTi, "没有未完成的任务"); ok(!modTi.includes("主要影响因素"), "真无任务弹窗不应展示主要影响因素");
    run(TI, "closeKpi()");
    // 6) 动态推演视界天数（30 天）不写死 7 天
    const Hz30 = clone(Hz);
    Hz30.lanes[0].stuck = "推演到 30 天后还没轮到";
    const H30 = pjCtx(Hz30, EVN), h30 = app(H30), c30 = doneCardOf(h30);
    has(c30, "超 30 天"); has(c30, "124 项未完成 · 超出 30 天推演窗口");
    ok(!c30.includes("超 7 天"), "30 天视界不应硬编码 7 天");
    run(H30, 'openKpi("done")');
    has(el(H30, "kpi-modal-bd").innerHTML, "超出 30 天推演窗口");
    run(H30, "closeKpi()");
    // 英文动态天数
    run(H30, 'ME.lang = "en"; ME.resolved_lang = "en"; rerender();');
    has(doneCardOf(app(H30)), "&gt; 30d");
  });
}

function registerProjectPlanCols(ctx) {
  const {ok, t, clean, has, tips, raw, PJ, EVN, pjCtx, app, fire, el} = ctx;
  t("project", "计划项大任务数与运行中大步数：自适应 --gcnt-w 且防折行不写死窄列（#937）", () => {
    const big = JSON.parse(JSON.stringify(PJ));
    const etaCrossDay = big.now + 3 * 86400;
    big.groups = [
      {id: "g_small", label: "小任务", color: "#2f6fdd", done: 12, total: 20, running: 2, queued: 6, failed: 0, status: "运行中", eta_ts: etaCrossDay, ratios: []},
      {id: "g_4d", label: "四位任务", color: "#1a7f4b", done: 1927, total: 2785, running: 4, queued: 854, failed: 0, status: "运行中", eta_ts: etaCrossDay, ratios: []},
      {id: "g_5d", label: "五位任务", color: "#a86400", done: 10000, total: 20000, running: 8, queued: 9992, failed: 0, status: "运行中", eta_ts: etaCrossDay, ratios: []},
      {id: "g_done", label: "已完成项", color: "#6b7280", done: 5000, total: 5000, running: 0, queued: 0, failed: 0, status: "完成", eta_ts: null, ratios: []},
    ];
    if (big.jobs.some(j => j.status === "running")) {
      big.jobs.find(j => j.status === "running").progress = [120000, 250000];
    }
    const A = pjCtx(big, EVN), h = app(A); clean(h, "大任务数项目页");
    const gc = cardOf(h, "计划项");
    has(gc, "--gcnt-w:max(46px, calc(11ch + 4px))", "应按最大完成数 10000/20000（11 字符）设置 --gcnt-w");
    has(gc, '<span class="mono num nw" style="text-align:right">10000/20000</span><span class="nw" style="text-align:right">', "第 3/4 列应带 .nw 防折行");
    has(gc, '<span class="mono num nw" style="text-align:right">1927/2785</span><span class="nw" style="text-align:right">', "四位数行应带 .nw");
    const rc = cardOf(h, "运行中");
    ok(!rc.includes('style="width:92px;'), "运行中进度文本不应再写死 width:92px");
    has(rc, "min-width:92px;flex:none;text-align:right", "运行中进度文本应使用 min-width:92px;flex:none 自适应大步数");
  });
  t("project", "项目页累计用量并列 KPI 卡片（#1131）：移出顶栏胶囊、多卡型分段条、单卡/纯CPU/实测0核/无记录态与点击详情抽屉", () => {
    const pMulti = structuredClone(PJ);
    pMulti.totals = {
      gpu_h: 142.5, cpu_h: 680.0, jobs: 12, gpu_since: 1790000000, cpu_since: 1790000000,
      by_gpu: [
        {gpu: 'A100<i id=x><script>alert(1)</script>', gpu_h: 100.5},
        {gpu: "RTX A6000", gpu_h: 42.0},
        {gpu: {toString: 0}, gpu_h: 9.0},
      ],
    };
    const A = pjCtx(pMulti, EVN), h = app(A); clean(h, "多卡型累计用量项目页");
    ok(!h.includes("proj-tot"), "项目页顶栏不再渲染 proj-tot 胶囊");
    const iDisk = h.indexOf('data-kpi="disk"'), iUsage = h.indexOf('data-kpi="usage"');
    ok(iDisk > 0 && iUsage > iDisk, "累计用量 KPI 卡片应并列在磁盘余量卡片之后");
    const uCard = h.slice(iUsage);
    has(uCard, "累计用量"); has(uCard, "142.5<small> 卡·时</small>");
    has(uCard, 'class="meter"', "多卡型应渲染彩色分段条");
    has(uCard, "CPU 680 核·时 · 12 个任务");
    const tt = tips(h);
    ok(!raw(tt), "累计用量悬停中的卡型名必须转义");
    ok(tt.includes("共 12 次任务") && tt.includes("同步累计") && tt.includes("拼卡按显存与算力主瓶颈"), "悬停应展示任务数、统计起点与口径");
    // 点击弹出详情抽屉（#1135：口径收进标题栏 ?，顶部改放 .kpop-ov 概览格 + 多卡型占比条，去除顶部 projTotalsTip 文本墙与底部重复汇总指标）
    fire(A, "click", {closest: s => s === "[data-kpi]" ? {dataset: {kpi: "usage"}, isConnected: true, focus() {}} : null});
    const bd = el(A, "kpi-modal-bd").innerHTML; clean(bd, "累计用量详情抽屉");
    has(bd, 'class="kpop-ov"'); has(bd, 'class="kpop-viz"'); has(bd, 'class="kpop-foot"');
    has(bd, "按卡型累计"); has(bd, "142.5<small> 卡·时</small>"); has(bd, "680<small> 核·时</small>"); has(bd, "12<small> 个</small>");
    has(bd, "100.5 卡·时"); has(bd, "42 卡·时");
    ok(!bd.includes("汇总指标"), "累计用量抽屉不应再重复底部「汇总指标」节");
    ok(!bd.includes("口径：永久累计") && !bd.includes('class="kpop-note"'), "累计用量抽屉顶部不再复读整段 projTotalsTip 文本墙");
    has(el(A, "kpi-modal-help").innerHTML, 'class="kpop-help"', "累计用量抽屉标题栏应渲染 ? 口径按钮");
    const uHelp = tips(el(A, "kpi-modal-help").innerHTML);
    ok(uHelp.includes("永久累计") && uHelp.includes("显存与算力主瓶颈") && uHelp.includes("满载无外部占用合计记一份") && uHelp.includes("等分") && uHelp.includes("每卡合计最多一份") && uHelp.includes("不按峰值伪造"), "累计用量 ? 口径应涵盖永久累计、DRF 主瓶颈占比、满载守恒与不伪造 CPU");
    ok(!bd.includes("9 卡·时"), "非法非字符串 gpu 键应被安全忽略且不抛异常");
    ok(!raw(bd), "详情抽屉中的卡型名必须转义");

    // 单卡型 + 1 GPU + 9 纯 CPU 混合（P2-3）：卡型明细不把总 jobs=10 伪造为 GPU 任务数；无 cpu_since 时抽屉概览格显示「待累计」而非 0
    const pOne = structuredClone(PJ);
    pOne.totals = {gpu_h: 36.2, cpu_h: 0, jobs: 10, gpu_since: 1790000000, by_gpu: [{gpu: "RTX 4090", gpu_h: 36.2}]};
    const AOne = pjCtx(pOne, EVN), hOne = app(AOne); clean(hOne, "单卡型累计用量项目页");
    const cOne = hOne.slice(hOne.indexOf('data-kpi="usage"'), hOne.indexOf('</div><div class="cols"'));
    has(cOne, "36.2<small> 卡·时</small>"); has(cOne, "CPU 核·时暂缺 · 10 个任务"); has(cOne, "RTX 4090");
    ok(!cOne.includes('class="meter"'), "单卡型不画多卡型分段条");
    fire(AOne, "click", {closest: s => s === "[data-kpi]" ? {dataset: {kpi: "usage"}, isConnected: true, focus() {}} : null});
    const bdOne = el(AOne, "kpi-modal-bd").innerHTML;
    has(bdOne, "待累计", "未采到实测 CPU 时概览格应显示「待累计」而非 0");
    ok(!bdOne.includes("0<small> 核·时</small>"), "未采到实测 CPU 时不应显示 0 核·时");
    const gpuSecOne = bdOne.slice(bdOne.indexOf("按卡型累计"));
    has(gpuSecOne, "占比 100%");
    ok(!gpuSecOne.includes("计入 10 个任务") && !gpuSecOne.includes("自 "), "卡型明细不得伪造任务数或拼入项目级起算日");

    // P2-4：实测 CPU 为 0（cpu_since 有值）时不误标「CPU 核·时暂缺」或「待累计」
    const pZeroCpu = structuredClone(PJ);
    pZeroCpu.totals = {gpu_h: 12.0, cpu_h: 0, jobs: 2, gpu_since: 1790000000, cpu_since: 1790000000, by_gpu: [{gpu: "A100", gpu_h: 12.0}]};
    const AZeroCpu = pjCtx(pZeroCpu, EVN), hZeroCpu = app(AZeroCpu); clean(hZeroCpu, "实测 0 核时项目页");
    has(hZeroCpu, "CPU 0 核·时 · 2 个任务");
    ok(!hZeroCpu.includes("CPU 核·时暂缺"), "已有 cpu_since 时不应误标 CPU 核·时暂缺");
    fire(AZeroCpu, "click", {closest: s => s === "[data-kpi]" ? {dataset: {kpi: "usage"}, isConnected: true, focus() {}} : null});
    has(el(AZeroCpu, "kpi-modal-bd").innerHTML, "0<small> 核·时</small>", "已有 cpu_since 时抽屉应显示实测 0 核·时");
    ok(!el(AZeroCpu, "kpi-modal-bd").innerHTML.includes("待累计"), "已有 cpu_since 时不应显示待累计");

    // P2-4：gpu_h=0 且 cpu_h>0 时，无 GPU 记录标「无 GPU 记录」，有 gpu_since 时不硬贴「纯 CPU」
    const pCpu = structuredClone(PJ);
    pCpu.totals = {gpu_h: 0, cpu_h: 48.5, jobs: 6, cpu_since: 1790000000};
    const hCpu = app(pjCtx(pCpu, EVN)); clean(hCpu, "无 GPU 记录项目页");
    has(hCpu, "48.5<small> 核·时</small>"); has(hCpu, "6 个任务 · 无 GPU 记录");
    const pTinyGpu = structuredClone(PJ);
    pTinyGpu.totals = {gpu_h: 0, cpu_h: 48.5, jobs: 6, gpu_since: 1790000000, cpu_since: 1790000000};
    const hTinyGpu = app(pjCtx(pTinyGpu, EVN));
    ok(!hTinyGpu.includes("纯 CPU") && !hTinyGpu.includes("无 GPU 记录"), "存在 gpu_since 时不应硬贴纯 CPU 或无 GPU 记录");

    // 零记录项目：仍稳定渲染卡片并可打开抽屉查看单行空态提示与标题栏 ? 口径
    const p0 = structuredClone(PJ);
    p0.totals = {gpu_h: 0, cpu_h: 0, jobs: 0};
    const A0 = pjCtx(p0, EVN), h0 = app(A0); clean(h0, "零记录项目页");
    ok(!h0.includes("proj-tot"), "零记录项目页顶栏无 proj-tot 胶囊");
    has(h0, 'data-kpi="usage"'); has(h0, "暂无已完成或在跑记录");
    fire(A0, "click", {closest: s => s === "[data-kpi]" ? {dataset: {kpi: "usage"}, isConnected: true, focus() {}} : null});
    has(el(A0, "kpi-modal-bd").innerHTML, "暂无已完成或在跑记录");
    has(tips(el(A0, "kpi-modal-help").innerHTML), "永久累计");
  });
}

function registerProjectPushBanner1479(ctx) {
  const {ok, t, clean, has, pgSrc, PJ, EVN, mkCtx, run, fire, ADMIN_ME, app} = ctx;
  t("project", "#1479 本人项目页未配手机推送顶部轻引导条（24h 收起、跨 iframe _top、他人项目与离线静默）", () => {
    const ttl = 86400000;
    const ownerNoPush = {...ADMIN_ME, name: "amy", role: "user", role_name: "普通用户", admin: false, ops: false, own: [PJ.id], push_configured: false, push: {set: false}};
    // 1. 独立打开本人项目页：显示引导条、../../#/me/push、今天先不提示 + 24h TTL
    const C1 = mkCtx(pgSrc, PJ, {filename: "page.js", me: ownerNoPush});
    C1.EVD = EVN; run(C1, "EV = EVD; render()");
    const h1 = app(C1); clean(h1, "#1479 本人项目页推送引导");
    has(h1, 'data-push-rec="project_push"');
    has(h1, 'href="../../#/me/push"');
    has(h1, `data-push-rec-ttl="${ttl}"`);
    has(h1, ">今天先不提示</button>");
    ok(!h1.includes('target="_top"'), "独立项目页无需 target=_top");
    // 点击「今天先不提示」写入时间戳并立刻收起
    const btn = {
      dataset: {pushRecDismiss: "project_push", pushRecTtl: String(ttl)},
      getAttribute: k => k === "data-push-rec-dismiss" ? "project_push" : k === "data-push-rec-ttl" ? String(ttl) : null,
      closest: q => q === "[data-push-rec-dismiss]" ? btn : null,
    };
    fire(C1, "click", btn);
    ok(!app(C1).includes('data-push-rec="project_push"'), "点击今天先不提示后项目页引导条应消失");
    const tsSaved = Number(C1.localStorage.getItem("labmon_push_dismiss_project_push"));
    ok(Number.isFinite(tsSaved) && tsSaved > 1e11, "项目页暂隐应存毫秒时间戳");
    // 2. 嵌入 iframe 时跳回工作台链接带 target="_top"，防 iframe 嵌套工作台
    const CE = mkCtx(pgSrc, PJ, {filename: "page.js", embed: true, me: ownerNoPush});
    CE.EVD = EVN; run(CE, "EV = EVD; render()");
    has(app(CE), 'target="_top"', "嵌入 iframe 的项目页跳转 #/me/push 应带 target=_top");
    // 3. D.owner 大小写无关匹配
    const COwn = mkCtx(pgSrc, {...PJ, owner: "AMY"}, {filename: "page.js", me: {...ownerNoPush, own: undefined}});
    COwn.EVD = EVN; run(COwn, "EV = EVD; render()");
    has(app(COwn), 'data-push-rec="project_push"', "D.owner 与 ME.name 大小写无关匹配应展示引导条");
    // 4. 配好推送 / 他人项目 / D.owner 不匹配 / 管理员巡检无 owner 快照 / 令牌会话 / 离线静态页均静默
    const cases = [
      ["已配推送", PJ, {...ownerNoPush, push_configured: true, push: {set: true}}, "http:"],
      ["他人项目", PJ, {...ownerNoPush, own: ["other-proj"]}, "http:"],
      ["owner不匹配", {...PJ, owner: "bob"}, {...ownerNoPush, own: [PJ.id]}, "http:"],
      ["管理员巡检无owner", PJ, {...ADMIN_ME, push_configured: false, push: {set: false}}, "http:"],
      ["令牌会话", PJ, {...ownerNoPush, account: false}, "http:"],
      ["离线静态页", PJ, null, "file:"],
    ];
    for (const [label, snap, me, protocol] of cases) {
      const CX = mkCtx(pgSrc, snap, {filename: "page.js", me, protocol});
      CX.EVD = EVN; run(CX, "EV = EVD; render()");
      ok(!app(CX).includes('data-push-rec="project_push"'), `${label}不应展示项目页推送引导条`);
    }
  });
}

function registerProjectP22Attribution1625(ctx) {
  const {ok, t, has, clone, H, PJ, EVN, pjCtx, run, el, pgSrc} = ctx;
  t("project", "#1625 三层事件归因纯函数、buildGapVisualPlan、两层缓存与粘性 parPack", () => {
    const base = clone(PJ);
    const now = base.generated;
    const A = pjCtx(base, EVN);
    const pureRes = run(A, `(() => {
      const t0 = ${now - 7200}, tMid = ${now - 3600}, t1 = ${now};
      // ① 主机事件区间纯函数：软截止与硬停摆分离
      const hb = buildHostEventBands({
        events: [{t: t0, kind: "override", act: "add", okind: "deadline", target: "maint-1", at: tMid, until: t1, msg: "维护截止"}],
        host: {id: "h1", label: "h1"},
        spans: [[t0 - 100, t1 + 100]],
        now: t1,
      });
      // ② 消费机可用性纯函数：参与窗口与单机主机名语义
      const hbMap = new Map([["h1", hb]]);
      const hMap = new Map([["h1", {id: "h1", label: "node-1"}]]);
      const avSoft = computeConsumerAvailability({
        lane: {shared: "p1", consumer_spans: {h1: [t0, t1]}},
        hosts: ["h1"],
        getHostBands: id => hbMap.get(id),
        a: t0, b: t1, hostById: hMap, kindSet: SOFT_LIMIT_K, soft: true,
      });
      const avHard = computeConsumerAvailability({
        lane: {shared: "p1", consumer_spans: {h1: [t0, t1]}},
        hosts: ["h1"],
        getHostBands: id => hbMap.get(id),
        a: t0, b: t1, hostById: hMap, kindSet: POOL_OUTAGE_K, soft: false,
      });
      // ③ 车道阻塞解释 + 分段计划：g.now 后端权威优先 & 软截止段内等待事件优先
      const curWhy = explainLaneGap({
        lane: {id: "l1", host: "h1", waiting: "等显存", managed: true},
        a: t0, b: t1, nowFlag: true, hostBands: hb, histOutages: avHard.segments,
      });
      const gapObj = {
        a: t0, b: t1, now: false,
        why: [
          {k: "deadline_soft", p: 5.2, soft: true, t0, t1: tMid, short: "维护软截止", text: "软截止"},
          {k: "deadline", p: 4, t0: tMid, t1, short: "维护截止", text: "硬截止"},
          {p: 5, t: t0 + 600, first: t0 + 300, short: "等待：显存不够", text: "显存不够"},
        ],
      };
      const plan = buildGapVisualPlan(gapObj);
      return {
        softIv: hb.iv.filter(x => x.k === "deadline_soft").length,
        hardIv: hb.iv.filter(x => x.k === "deadline").length,
        avSoft: avSoft.segments.length,
        avHard: avHard.segments.length,
        avHardShort: avHard.segments[0]?.short || "",
        curTop: curWhy[0]?.k,
        segLabels: plan.segments.filter(s => s.item).map(s => s.label),
      };
    })()`);
    ok(pureRes.softIv === 1 && pureRes.hardIv === 1, `① 软硬截止须分离：${JSON.stringify(pureRes)}`);
    ok(pureRes.avSoft === 1 && pureRes.avHard === 1 && pureRes.avHardShort.includes("h1"), `② 单消费机可用性语义错误：${JSON.stringify(pureRes)}`);
    ok(pureRes.curTop === "cur_wait", `③ g.now 应优先后端权威 waiting：${JSON.stringify(pureRes)}`);
    ok(pureRes.segLabels[0] === "等待：显存不够" && pureRes.segLabels[1] === "维护截止",
      `③ 软截止段内应优先非区间等待事件、硬停摆段保持硬截止：${JSON.stringify(pureRes)}`);

    // 两层缓存验证：单次 drawTimeline 仅执行 1 次签名校验；平移缩放仅重算视口层（vpRev 增、dataRev 不变）；改 EV 或换 D 才增 dataRev
    run(A, "drawTimeline()");
    const s0 = run(A, "tlGetCacheStats()");
    run(A, `TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);
    const s1 = run(A, "tlGetCacheStats()");
    ok(s1.dataRev === s0.dataRev && s1.dataHits === s0.dataHits + 1 && s1.sigChecks === s0.sigChecks + 1, `平移缩放不得重算数据层且仅校验 1 次签名：s0=${JSON.stringify(s0)} s1=${JSON.stringify(s1)}`);
    ok(s1.vpRev > s0.vpRev, `平移缩放应重算视口层：s0=${JSON.stringify(s0)} s1=${JSON.stringify(s1)}`);
    run(A, "drawTimeline()");
    const s2 = run(A, "tlGetCacheStats()");
    ok(s2.dataRev === s1.dataRev && s2.vpRev === s1.vpRev && s2.dataHits === s1.dataHits + 1 && s2.vpHits > s1.vpHits && s2.sigChecks === s1.sigChecks + 1, `相同数据与视口应双层命中且仅校验 1 次签名：s1=${JSON.stringify(s1)} s2=${JSON.stringify(s2)}`);
    run(A, `EV.events["${base.hosts[0].id}"] = [...(EV.events["${base.hosts[0].id}"] || []), {t: ${now - 600}, kind: "override", act: "add", okind: "drain", msg: "x"}]; drawTimeline()`);
    const s3 = run(A, "tlGetCacheStats()");
    ok(s3.dataRev === s2.dataRev + 1 && s3.sigChecks === s2.sigChecks + 1, `EV 变更必须失效数据层且仅校验 1 次签名：s2=${JSON.stringify(s2)} s3=${JSON.stringify(s3)}`);

    // parPack 跨刷新粘性：新增早到任务不得挤走已有任务轨道
    const stickyRes = run(A, `(() => {
      const l = {id: "sticky_l", host: "${base.hosts[0].id}"};
      const j1 = {id: "j1", lane: "sticky_l", host: l.host, status: "running", start_ts: ${now - 1000}, eta_ts: ${now + 1000}};
      const p1 = parPack(l, [j1]);
      D = {...D, generated: ${now + 1}};
      const jEarly = {id: "j0", lane: "sticky_l", host: l.host, status: "done", start_ts: ${now - 2000}, end_ts: ${now - 500}};
      const p2 = parPack(l, [jEarly, j1]);
      return {k1: p1.k.get("sticky_l\\0j1"), k2: p2.k.get("sticky_l\\0j1"), kEarly: p2.k.get("sticky_l\\0j0")};
    })()`);
    ok(stickyRes.k1 === 0 && stickyRes.k2 === 0 && stickyRes.kEarly === 1, `parPack 跨刷新应保留 j1 原分道 0：${JSON.stringify(stickyRes)}`);

    // R1 回归：历史空档被掉线区间切分后，放大查看非全局最长未覆盖片段时，仍须按当前视口宽度显示等待原因标签
    const Z = clone(PJ);
    const z0 = now - 10000;
    const zl = Z.lanes.find(x => !x.shared && !x.away && !x.eph_spec) || Z.lanes[0];
    Z.jobs = [
      {id: "z_prev", lane: zl.id, host: zl.host, group: null, status: "done", start_ts: z0 - 600, end_ts: z0},
      {id: "z_next", lane: zl.id, host: zl.host, group: null, status: "done", start_ts: now, end_ts: now + 600},
    ];
    Z.attempts = [];
    const ZEV = {
      events: {
        [zl.host]: [
          {t: z0 + 2000, kind: "host_down", msg: "掉线"},
          {t: z0 + 4000, kind: "host_up", msg: "恢复"},
          {t: z0 + 1000, kind: "wait", root: zl.root, queue: zl.queue, name: "z_next", why: "显存不够"},
        ],
      },
      occ: {}, colors: {}, person_colors: {},
    };
    const AZ = pjCtx(Z, ZEV);
    run(AZ, `TL.v = {a: ${-10000}, b: ${-8200}}; drawTimeline();`);
    const zSvg = el(AZ, "tlbox").innerHTML;
    has(zSvg, "等待：显存不够", `放大查看较短未覆盖片段 [0,1800] 时仍应显示等待原因标签：${zSvg.slice(0, 800)}`);

    // R2 回归：ensurePgDataCache() 直接复用唯一实现 depEdges()，不重复提取依赖边
    const depReuse = run(A, `(() => {
      const prevD = D;
      D = {...D, jobs: [
        {id: "j_a", lane: "l1", status: "done", deps: []},
        {id: "j_b", lane: "l1", status: "queued", deps: [[D.id, "j_a"], ["other-proj", "ext_1"]]},
      ]};
      const dc = ensurePgDataCache();
      const direct = depEdges();
      const out = {dcEdges: dc.edges, direct};
      D = prevD;
      return out;
    })()`);
    ok(JSON.stringify(depReuse.dcEdges) === JSON.stringify([["j_a", "j_b"]])
      && JSON.stringify(depReuse.dcEdges) === JSON.stringify(depReuse.direct),
    `ensurePgDataCache().edges 应与 depEdges() 完全一致：${JSON.stringify(depReuse)}`);
    const dcBody = pgSrc.match(/function ensurePgDataCache\(\)\s*\{[\s\S]*?\n\}/)?.[0] || "";
    has(dcBody, "depEdges(D)", "ensurePgDataCache() 必须直接调用 depEdges(D)");
    ok(!dcBody.includes(".deps || []"), "ensurePgDataCache() 不得重复编写 j.deps 提取逻辑");
  });
}

function registerProjectEmptyTimeline1653(ctx) {
  const {t, ok, has, clean, pjCtx, mkCtx, pgSrc, PJ, EVN, NOW, H, el, app, run} = ctx;
  t("project", "#1653 项目页无任务/无历史常驻时间线（24h 空态画布、刻度与 now 红线、可拖动复位及中英零裸中文）", () => {
    const emptySnap = {...PJ, hosts: [], lanes: [], jobs: [], attempts: [], groups: [], markers: [], alerts: []};
    const A = pjCtx(emptySnap, {events: {}, occ: {}, colors: {}, person_colors: {}});
    const L = {};
    const box = el(A, "tlbox");
    const origAdd = box.addEventListener;
    box.addEventListener = (k, fn, o) => { (L[k] ||= []).push(fn); return origAdd?.call(box, k, fn, o); };
    box.getBoundingClientRect = () => ({left: 0, top: 0, width: box.clientWidth});
    box.setPointerCapture = () => {};
    box.releasePointerCapture = () => {};
    box._tl = 0;
    const html = app(A);
    run(A, "drawTimeline()");
    clean(html, "#1653 空项目页");
    has(html, 'id="tlbox"', "空项目也必须常驻渲染时间线画布 #tlbox");
    has(html, 'id="tlbar"', "空项目也必须常驻渲染时间线工具栏 #tlbar");
    has(html, 'id="tlkey"', "空项目也必须常驻渲染时间线图例 #tlkey");
    const tl = box.innerHTML;
    clean(tl, "#1653 空项目时间线");
    has(tl, 'class="tl-stage"', "空态画布应使用共享 .tl-stage 容器");
    has(tl, 'class="tl-empty sm mut" data-tl-empty="1"', "空态画布应使用共享 .tl-empty 浮层");
    has(tl, "暂无实验记录，可拖动查看其他时段", "完全无历史项目应提示暂无实验记录");
    has(tl, 'stroke="var(--bad)"', "空态画布必须保留 now 红竖线");
    has(tl, 'class="tl-tick', "空态画布必须保留时间刻度");
    const hMatch = tl.match(/<svg[^>]*height="([\d.]+)"/);
    ok(hMatch && Number(hMatch[1]) === 68, `空态画布应与单行高度对齐（14+36+18=68）：height=${hMatch && hMatch[1]}`);
    const r0 = run(A, "tlRange()");
    ok(Math.abs((r0.t1 - r0.t0) - 24 * H) < 1 && Math.abs((NOW - r0.t0) / (r0.t1 - r0.t0) - 1 / 3) < 1e-6, `空项目默认窗口应为 24h 且 now 在 1/3：${JSON.stringify(r0)}`);
    ok(!el(A, "tlbar").innerHTML.includes('data-tz="now"'), "未拖动前不应显示回到现在按钮");
    // 在空画布上拖拽平移，验证 TL.v 更新与「回到现在」出现并可复位
    const tgt = {closest: () => null};
    L.pointerdown[0]({button: 0, pointerType: "mouse", pointerId: 7, clientX: 400, clientY: 50, target: tgt, preventDefault() {}});
    L.pointermove[0]({pointerId: 7, clientX: 480, clientY: 50, target: tgt});
    L.pointerup[0]({pointerId: 7});
    run(A, "drawTimeline()");
    const r1 = run(A, "tlRange()");
    ok(r1.t0 < r0.t0 - 1000, `空画布向右拖动应向左平移视口：${r0.t0} -> ${r1.t0}`);
    has(el(A, "tlbar").innerHTML, 'data-tz="now"', "空画布拖动后应显示回到现在按钮");
    run(A, 'tlClick({dataset: {tz: "now"}})');
    ok(run(A, "TL.v === null"), "点击回到现在应清空空画布偏移");

    // 有历史但当前窗口无可见行：提示「当前窗口暂无记录，可拖动查看其他时段」
    const W = pjCtx({...PJ, jobs: PJ.jobs.filter(j => j.status === "done").map(j => ({...j, start_ts: NOW - 10 * 86400, end_ts: NOW - 10 * 86400 + 3600})), lanes: PJ.lanes.map(l => ({...l, unfinished: 0}))}, EVN);
    run(W, `TL.v = {a: ${-4 * H}, b: ${4 * H}}; drawTimeline()`);
    const wt = el(W, "tlbox").innerHTML;
    clean(wt, "#1653 窗口无可见行");
    has(wt, 'data-tl-empty="1"', "有历史但当前窗口无行时仍应渲染空态画布");
    has(wt, "当前窗口暂无记录，可拖动查看其他时段", "窗口无行应区分文案提示当前窗口暂无记录");

    // 英文模式零裸中文、零 NaN/undefined
    const E = mkCtx(pgSrc, emptySnap, {filename: "page.js", path: "/p/proj-a/", me: {name: "u", role: "user", admin: false, write: false, own: [], lang: "en", resolved_lang: "en"}});
    run(E, "EV = {events: {}, occ: {}, colors: {}, person_colors: {}}; render();");
    const eTl = el(E, "tlbox").innerHTML + el(E, "tlbar").innerHTML + el(E, "tlkey").innerHTML;
    clean(eTl, "#1653 英文空时间线");
    ok(!/[\u4e00-\u9fff]/.test(eTl.replace(/<[^>]+>/g, "")), `英文空项目时间线不应含裸中文：${eTl}`);
    has(eTl, "No experiment records yet. Drag to pan.");
  });
}

function registerProjectStateAtomicity1664(ctx) {
  const {t, ta, ok, has, pjCtx, mkCtx, pgSrc, PJ, NOW, H, run} = ctx;
  ta("project", "#1664 快照乱序返回不倒退 D/NOW 与 ETag，同 generated 正文变化照样重绘，ackNoWorkClick 防在途旧快照回滚", async () => {
    const P = pjCtx(PJ, {events: {}, occ: {}, colors: {}, person_colors: {}});
    run(P, `
      RENDERS = 0; _origRr = rerender; rerender = () => { RENDERS++; return _origRr(); };
      POLL_Q = [];
      fetch = (u, o) => new Promise((resolve, reject) => { POLL_Q.push({u, o, resolve, reject}); });
      mkResp = (status, body, etag) => ({
        ok: status >= 200 && status < 300,
        status,
        headers: {get: k => String(k).toLowerCase() === "etag" ? etag : null},
        json: async () => body,
      });
      loadEvents = () => Promise.resolve(false);
    `);
    const p1 = run(P, "poll()");
    const p2 = run(P, "poll()");
    // 后发出的 p2 先回来：应用 NOW+60 与 snap-2
    run(P, `POLL_Q[1].resolve(mkResp(200, {...D, generated: ${NOW + 60}, title: "新标题"}, "snap-2"))`);
    await p2;
    ok(run(P, `NOW === ${NOW + 60} && D.title === "新标题" && ETAGS["snapshot.json"] === "snap-2"`), "新快照应提交 NOW/D/ETag");
    const rAfter2 = run(P, "RENDERS");
    // 先发出的 p1 晚到：不得倒退 NOW/D/ETag，也不得多重绘
    run(P, `POLL_Q[0].resolve(mkResp(200, {...D, generated: ${NOW}, title: "旧标题"}, "snap-1"))`);
    await p1;
    ok(run(P, `NOW === ${NOW + 60} && D.title === "新标题" && ETAGS["snapshot.json"] === "snap-2" && RENDERS === ${rAfter2}`),
      "旧快照晚到不得倒退 D/NOW/ETag 或触发重绘");

    // 同 generated 但投影变化（如车道等待说明变化）返回 200 时仍应重绘
    const p3 = run(P, "poll()");
    run(P, `POLL_Q[2].resolve(mkResp(200, {...D, lanes: D.lanes.map((l, i) => i === 0 ? {...l, waiting: "同秒投影更新"} : l)}, "snap-3"))`);
    await p3;
    ok(run(P, `D.lanes[0].waiting === "同秒投影更新" && ETAGS["snapshot.json"] === "snap-3" && RENDERS === ${rAfter2 + 1}`),
      "同 generated 下正文变化应刷新 D 与重绘");

    // ackNoWorkClick 乐观移除告警后，在途旧 poll 回包不得刷回告警或倒退 ETag
    run(P, `D.alerts = [{key: "nw:1", msg: "空闲", audience: "user", can_ack_nowork: true}]; SNAP_SIG = JSON.stringify(D);`);
    const pOld = run(P, "poll()");
    run(P, `ACK_PROM = ackNoWorkClick({dataset: {pid: D.id, key: "nw:1"}, disabled: false});`);
    const ackReqIdx = run(P, `POLL_Q.findIndex(x => String(x.u).includes("ack") || String(x.u).includes("nowork"))`);
    ok(ackReqIdx >= 0, "ackNoWorkClick 应发出确认请求");
    run(P, `POLL_Q[${ackReqIdx}].resolve(mkResp(200, {ok: true}, ""))`);
    await run(P, "ACK_PROM");
    // 确认后发出的新 poll 若尚未回包，旧 pOld 先晚到也不得覆写
    run(P, `POLL_Q[3].resolve(mkResp(200, {...D, alerts: [{key: "nw:1", msg: "空闲", audience: "user", can_ack_nowork: true}]}, "snap-stale"))`);
    await pOld;
    ok(run(P, `D.alerts.length === 0 && ETAGS["snapshot.json"] !== "snap-stale"`), "在途旧快照不得刷回已确认告警或写入旧 ETag");
  });

  ta("project", "#1664 并发事件请求旧响应被拒时不推进 ETag（后续请求不会卡 304），旧 304 不倒退 EV_DAYS", async () => {
    const P = pjCtx(PJ, {events: {}, occ: {}, colors: {}, person_colors: {}});
    run(P, `
      EVOK = false; EV_DAYS = 0; EV_INFLIGHT = 0; EV_REQ = 0; EV_PROM = null;
      etagClear("events.json");
      EV_Q = [];
      fetch = (u, o) => new Promise((resolve, reject) => { EV_Q.push({u, h: o?.headers || {}, resolve, reject}); });
      mkResp = (status, body, etag) => ({
        ok: status >= 200 && status < 300,
        status,
        headers: {get: k => String(k).toLowerCase() === "etag" ? etag : null},
        json: async () => body,
      });
    `);
    // 场景 A：seq=1 先发出（2天），seq=2 后发出（7天）；seq=1 先回 200 仍无提交资格，绝不能把 ETag 推进成 e1-stale
    const p1 = run(P, "loadEvents(2, {force: true})");
    const p2 = run(P, "loadEvents(7, {force: true})");
    run(P, `EV_Q[0].resolve(mkResp(200, {events: {"srv-a": [{t: ${NOW - 60}, kind: "boot", msg: "stale"}]}, occ: {}}, "e1-stale"))`);
    const ch1 = await p1;
    ok(ch1 === false && run(P, `ETAGS["events.json"] === undefined && EV_DAYS === 0`),
      "失去提交资格的旧事件响应绝不得推进 ETag 或 EV_DAYS");
    run(P, `EV_Q[1].resolve(mkResp(200, {events: {"srv-a": [{t: ${NOW - 60}, kind: "boot", msg: "fresh-7"}]}, occ: {}}, "e2-fresh"))`);
    const ch2 = await p2;
    ok(ch2 === true && run(P, `ETAGS["events.json"] === "e2-fresh" && EV_DAYS === 7 && EV.events["srv-a"][0].msg === "fresh-7"`),
      "最新事件响应应原子提交 EV/EV_DAYS/ETag");

    // 场景 B：seq=4 先回 e4，seq=3 晚回 e3；随后 seq=5 应带 e4 而非 e3
    const p3 = run(P, "loadEvents(7, {force: true})");
    const p4 = run(P, "loadEvents(7, {force: true})");
    run(P, `EV_Q[3].resolve(mkResp(200, {events: {"srv-a": [{t: ${NOW - 30}, kind: "boot", msg: "v4"}]}, occ: {}}, "e4"))`);
    await p4;
    run(P, `EV_Q[2].resolve(mkResp(200, {events: {"srv-a": [{t: ${NOW - 30}, kind: "boot", msg: "v3-old"}]}, occ: {}}, "e3"))`);
    await p3;
    ok(run(P, `ETAGS["events.json"] === "e4" && EV.events["srv-a"][0].msg === "v4"`), "晚到的旧事件响应不得覆盖 ETag 或 EV");
    const p5 = run(P, "loadEvents(7, {force: true})");
    ok(run(P, `EV_Q[4].h["If-None-Match"] === "e4"`), "后续事件请求必须携带 e4 而非旧 ETag");
    run(P, `EV_Q[4].resolve(mkResp(304, null, "e4"))`);
    await p5;

    // 场景 C：days=2 晚到 304 不得把已提交的 EV_DAYS=7 倒退成 2
    const p6 = run(P, "loadEvents(2, {force: true})");
    const p7 = run(P, "loadEvents(7, {force: true})");
    run(P, `EV_Q[6].resolve(mkResp(200, {events: {"srv-a": [{t: ${NOW - 10}, kind: "boot", msg: "v7"}]}, occ: {}}, "e7"))`);
    await p7;
    run(P, `EV_Q[5].resolve(mkResp(304, null, "e2"))`);
    const ch6 = await p6;
    ok(ch6 === false && run(P, `EV_DAYS === 7 && ETAGS["events.json"] === "e7"`), "晚到旧 304 不得倒退 EV_DAYS");
  });

  t("project", "#1664 EV.occ 到达与变更后已展开任务明细同步更新「推演待更新」文案", () => {
    const baseLane = PJ.lanes[0];
    const snap = {
      ...PJ,
      jobs: [
        {id: "q_wait_occ", lane: baseLane.id, group: PJ.groups[0].id, status: "queued", plan_start_ts: NOW + 600, eta_ts: NOW + 1800, dur_min: 20, est_min: 20, after: [["other-p", "other-run"]]},
      ],
    };
    const P = pjCtx(snap, {events: {}, occ: {}, colors: {}, person_colors: {}});
    run(P, `
      SS.set("jobsOpen", true);
      SS.set("open", [${JSON.stringify(baseLane.id)}]);
      PATCH_CNT = 0; _origPj = patchJobDetails; patchJobDetails = () => { PATCH_CNT++; return _origPj(); };
      render();
    `);
    const bodyEl = () => run(P, `document.getElementById("jdet-body").innerHTML`);
    ok(!bodyEl().includes("推演待更新"), "EV.occ 尚未到达时任务明细不应含推演待更新");

    // 仅非运行 occ 变化不触发额外 patchJobDetails
    run(P, `EV = {events: {}, occ: {"srv-a": [{p: "other-p", n: "other-done", st: "done", t0: ${NOW - 500}, t1: ${NOW - 100}}]}}; onEventsLoaded(true);`);
    ok(run(P, "PATCH_CNT === 0"), "非运行 occ 变更不应多余刷新任务明细");

    // 在跑 occ 的 t1 晚于 plan_start_ts：应同步刷新 #jdet-body 出现「推演待更新」
    run(P, `EV = {events: {}, occ: {"srv-a": [{p: "other-p", n: "other-run", st: "run", t0: ${NOW - 100}, t1: ${NOW + 1800}}]}}; onEventsLoaded(true);`);
    ok(run(P, "PATCH_CNT === 1"), "在跑 occ 到达应触发 1 次 patchJobDetails");
    has(bodyEl(), "推演待更新", "任务明细应同步显示推演待更新");

    // ETA 收回不晚于 plan_start_ts：应同步撤掉「推演待更新」
    run(P, `EV = {events: {}, occ: {"srv-a": [{p: "other-p", n: "other-run", st: "run", t0: ${NOW - 100}, t1: ${NOW + 300}}]}}; onEventsLoaded(true);`);
    ok(run(P, "PATCH_CNT === 2"), "在跑 occ 收回 ETA 应再次刷新任务明细");
    ok(!bodyEl().includes("推演待更新"), "任务明细应同步撤回推演待更新");
  });

  t("project", "#1664 同名项目本地偏好键按稳定 ID 与查看者隔离，且支持旧标题键一次性回退迁移", () => {
    const mkMem = () => {
      const m = new Map();
      return {getItem: k => m.has(k) ? m.get(k) : null, setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k), clear: () => m.clear()};
    };
    const sharedLS = mkMem();
    const sharedSS = mkMem();
    const mkSame = (id, viewer, usePath = false) => {
      const snap = {...PJ, id: usePath ? "" : id, title: "同名项目"};
      const C = mkCtx(pgSrc, snap, {filename: "page.js", path: `/p/${id}/`, me: {name: viewer, role: "user", admin: false, write: false, own: [id], account: true}});
      C.sharedLS = sharedLS;
      C.sharedSS = sharedSS;
      run(C, `globalThis._testLS = mkProjectStore(KEY, LEGACY_KEY, sharedLS); globalThis._testSS = mkProjectStore(KEY, LEGACY_KEY, sharedSS);`);
      return C;
    };
    // 1. 先写入旧标题键，验证首次读取温和迁移到新键且保留旧键
    sharedLS.setItem("labmon:同名项目filter", '"all"');
    const A1 = mkSame("proj-same-1", "alice");
    const A1Key = run(A1, "KEY");
    ok(A1Key === "labmon:p:proj-same-1:u:alice:", "新键应含稳定项目 ID 与查看者：" + A1Key);
    ok(run(A1, '_testLS.get("filter", "open")') === "all", "新键缺失时应一次性回退读旧标题键");
    ok(sharedLS.getItem(A1Key + "filter") === '"all"', "回退读后应一次性迁入新键");
    ok(sharedLS.getItem("labmon:同名项目filter") === '"all"', "迁入新键不得删除旧键");
    run(A1, '_testLS.set("filter", "failed")');
    ok(sharedLS.getItem("labmon:同名项目filter") === '"all"', "写入新键不得改动旧键");

    // 2. 清掉旧键后验证同名不同项目 ID 与同项目不同账号互不串偏好
    sharedLS.clear();
    const P1 = mkSame("proj-same-1", "alice");
    const P2 = mkSame("proj-same-2", "alice");
    const B1 = mkSame("proj-same-1", "bob");
    const P2Url = mkSame("proj-same-2", "alice", true);
    run(P1, '_testLS.set("filter", "all")');
    ok(run(P2, '_testLS.get("filter", "open")') === "open", "同名不同 ID 项目偏好不得冲突");
    ok(run(B1, '_testLS.get("filter", "open")') === "open", "同浏览器不同账号偏好不得串态");
    ok(run(P2Url, "KEY") === "labmon:p:proj-same-2:u:alice:", "缺 D.id 时应从 URL /p/<id>/ 取稳定项目 ID");
  });
}

function registerProjectLiteP1B2(ctx) {
  const {t, ta, ok, has, clone, J, mkCtx, pgSrc, EVN, NOW, run, fire, el, app, clean} = ctx;
  const mkResp = (status, body, etag = "") => ({
    ok: status >= 200 && status < 300,
    status,
    headers: {get: k => String(k).toLowerCase() === "etag" ? etag : null},
    json: async () => { if (status === 304) throw new Error("304 不应调用 json()"); return body; },
  });
  const mkLiteCtx = (snap, opts = {}) => {
    const C = mkCtx(pgSrc, snap, {filename: "page.js", ...opts});
    C.EV0 = EVN;
    run(C, "EV = EV0;");
    return C;
  };

  t("project", "#1681 lite 首屏 KPI 精确采用 kpi_jobs，100 组已完成按 fin_ts 全量排序且 dep_ref 不污染明细与告警", () => {
    for (const [file, expTotal, expGroups] of [["project_scale_lite.json", 1942, null], ["project_legacy_done_lite.json", 5000, 100]]) {
      const snap = J(file);
      ok(snap.lite === true && snap.lite_meta.jobs_total === expTotal, `${file} 应为真实 lite 投影`);
      const C = mkLiteCtx(snap);
      run(C, `window.__finBuilds = 0; const _origB = buildGroupFinMap; buildGroupFinMap = js => { window.__finBuilds++; return _origB(js); }; render();`);
      const h = app(C);
      clean(h, file + " 首屏渲染");
      const km = snap.lite_meta.kpi_jobs;
      has(h, `${km.done}<small> / ${km.total} `, `${file} KPI 应精确等于 kpi_jobs`);
      has(h, `任务明细（${snap.lite_meta.jobs_total}）`, `${file} 折叠明细标题应显示精确 jobs_total`);
      ok(run(C, "window.__finBuilds") === 0, `${file} 有 fin_ts 时不应再扫描 D.jobs 计算组结束时间`);
      if (expGroups) {
        const doneN = run(C, "groupsDoneList().done.length");
        ok(doneN === expGroups, `${file} 已完成计划项应完整保留 ${expGroups} 组，实际 ${doneN}`);
        ok(snap.lite_meta.jobs_omitted > 4000 && snap.jobs.every(j => j.status !== "done" || j.end_ts >= snap.generated - 48 * 3600),
          "legacy_done lite 应裁剪全部 48h 窗外老完成任务");
      }
      // 校验 lane_job_counts 优先于 l.done / l.total
      const lid = snap.lanes[0].id;
      const custom = clone(snap);
      custom.lite_meta.lane_job_counts[lid] = {total: 777, done: 555, active: 222};
      custom.lanes[0].total = 1;
      custom.lanes[0].done = 0;
      const C2 = mkLiteCtx(custom);
      run(C2, "render();");
      has(run(C2, "KPI_MAP.jobs.body"), "555 / 777", "KPI 抽屉车道计数应优先使用 lane_job_counts");
    }

    // dep_ref 隔离：不进明细/运行/KPI/日志按钮，但 deadDepJobs 仍识别其存在（不误报 missing）
    const base = clone(J("project_scale_lite.json"));
    const laneId = base.lanes[0].id;
    base.jobs = [
      {id: "old_dep", lane: laneId, host: base.hosts[0].id, group: base.groups[0].id, hold: false, status: "done", start_ts: NOW - 300000, end_ts: NOW - 290000, dep_ref: true},
      {id: "waiter", lane: laneId, host: base.hosts[0].id, group: base.groups[0].id, hold: false, status: "queued", deps: [[base.id, "old_dep"]], wait: [[base.id, "old_dep"]]},
    ];
    base.lanes[0].bad = {waiter: "missing"};
    base.lanes[0].head = "waiter";
    base.alerts = [{key: "failed:old_dep", to: "user", msg: "old_dep"}];
    const C = mkLiteCtx(base);
    run(C, "render();");
    ok(run(C, 'jobsOf(D.lanes[0].id).every(j => !j.dep_ref && j.id === "waiter")'), "JOBS_BY_LANE 应排除 dep_ref");
    ok(run(C, 'deadDepJobs(D.lanes[0], "missing").length === 0'), "deadDepJobs 应能看到 D.jobs 中的 dep_ref 而不误报 missing");
    ok(run(C, "pageAlertLogTailBtn(D.alerts[0])") === "", "dep_ref 不得挂接日志按钮");
    const offlineRef = mkCtx(pgSrc, {...base, lite: false, lite_meta: undefined}, {protocol: "file:", filename: "page.js"});
    ok(!run(offlineRef, 'jobDetailsBody("all", "", "")').includes('id="job-old_dep"'), "离线明细表亦不得混入 dep_ref");
  });

  ta("project", "#1681 jobs.json 分页、筛选（含 unknown）、跨车道同名定位、rev_mismatch 恢复、乱序与跨项目拦截及静默刷新", async () => {
    const snap = clone(J("project_scale_lite.json"));
    snap.revisions = {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"};
    snap.content_rev = "c1";
    const mkLane = i => ({id: `lane-${i}`, label: `车道-${i}`, host: snap.hosts[0].id, total: 10, done: 5, unfinished: 5, alive: true, managed: true});
    snap.lanes = [mkLane(1), mkLane(2)];
    const allJobs = [];
    for (let i = 0; i < 25; i++) {
      allJobs.push({
        id: i === 20 ? "dup-job" : `job-${i}`,
        lane: i % 2 === 0 ? "lane-1" : "lane-2",
        host: snap.hosts[0].id,
        group: snap.groups[i % snap.groups.length].id,
        status: i === 1 ? "unknown" : i < 3 ? "running" : i < 15 ? "queued" : "done",
        hold: false,
        end_ts: NOW - (30 - i) * 60,
        last_line: i === 19 ? "needle-out" : "",
      });
    }
    // 另一条车道也有同名 dup-job
    allJobs.push({id: "dup-job", lane: "lane-2", host: snap.hosts[0].id, group: snap.groups[0].id, status: "done", hold: false, end_ts: NOW - 5000});
    snap.jobs = allJobs.filter(j => j.status !== "done");
    snap.lite_meta.jobs_total = allJobs.length;
    snap.lite_meta.jobs_included = snap.jobs.length;
    snap.lite_meta.jobs_omitted = allJobs.length - snap.jobs.length;

    const reqs = [];
    const pending = [];
    let forceMismatchOnce = false;
    let curJobsRev = "j1";
    let wrongProjOnce = false;
    let shrinkTotal = false;

    const serveJobs = (u) => {
      const qs = new URLSearchParams(u.split("?")[1] || "");
      const lane = qs.get("lane") || "", group = qs.get("group") || "", status = qs.get("status") || "all";
      const q = (qs.get("q") || "").toLowerCase();
      let off = Number(qs.get("offset") || 0), lim = Number(qs.get("limit") || 12);
      const fl = qs.get("focus_lane"), fid = qs.get("focus_id");
      const reqRev = qs.get("rev");
      const list = (shrinkTotal ? allJobs.slice(0, 3) : allJobs).filter(j => {
        if (lane && j.lane !== lane) return false;
        if (group && j.group !== group) return false;
        if (status === "active" && j.status === "done") return false;
        if (status !== "all" && status !== "active" && j.status !== status) return false;
        if (q && !`${j.id}\n${j.last_line || ""}`.toLowerCase().includes(q)) return false;
        return true;
      });
      const ord = {running: 0, failed: 1, queued: 2, unknown: 3, done: 4};
      list.sort((a, b) => (ord[a.status] - ord[b.status]) || (a.status === "done" ? (b.end_ts || 0) - (a.end_ts || 0) : 0));
      let focusIdx = null;
      if (fl && fid) {
        const idx = list.findIndex(j => j.lane === fl && j.id === fid);
        focusIdx = idx >= 0 ? idx : null;
        if (focusIdx != null) off = Math.floor(focusIdx / lim) * lim;
      }
      const mismatch = forceMismatchOnce || (reqRev && reqRev !== curJobsRev);
      if (forceMismatchOnce) { forceMismatchOnce = false; curJobsRev = "j2"; }
      const body = {
        id: wrongProjOnce ? "other-proj" : snap.id,
        generated: snap.generated,
        content_rev: snap.content_rev,
        jobs_rev: curJobsRev,
        total: list.length,
        offset: off,
        limit: lim,
        has_more: off + lim < list.length,
        items: list.slice(off, off + lim),
        focus_index: focusIdx,
        rev_mismatch: !!mismatch,
      };
      if (wrongProjOnce) wrongProjOnce = false;
      return mkResp(200, body, `"jobs-${curJobsRev}-${off}-${status}-${lane}-${group}-${q}-${fl || ""}-${fid || ""}"`);
    };

    const P = mkLiteCtx(snap, {
      fetch: (u, o) => {
        reqs.push({u: String(u), inm: o?.headers?.["If-None-Match"] || null});
        if (String(u).startsWith("jobs.json")) return Promise.resolve(serveJobs(String(u)));
        if (String(u).startsWith("snapshot.json")) return Promise.resolve(mkResp(200, {...snap, revisions: {...snap.revisions, jobs: curJobsRev}}, `"snap-${curJobsRev}"`));
        if (String(u).startsWith("resources.json")) return Promise.resolve(mkResp(200, {id: snap.id, resources_rev: "r1", history: [], util_hourly: {}, cpu_hourly: {}}, 'W/"r1"'));
        return new Promise(() => {});
      },
    });
    // 禁用 setTimeout 防抖干扰直接测试，但记录 hl 清理定时器
    run(P, `setTimeout = fn => { fn(); return 1; }; clearTimeout = () => {}; LS.set("filter", "all"); JDET_NET.status = "all"; SS.set("jobsOpen", true); render();`);
    await run(P, "loadJobsPage()");
    let bodyHtml = el(P, "jdet-body").innerHTML;
    clean(bodyHtml, "jobs.json 第 1 页");
    has(bodyHtml, "第 1–12 / 共 26 项", "应展示服务端精确 total 与当前页范围");

    // 翻到下一页（第 15 条为 unknown）
    fire(P, "click", {dataset: {jpage: "next"}, disabled: false, closest: q => q.includes("[data-jpage]") ? {dataset: {jpage: "next"}, disabled: false, matches: s => s === "[data-jpage]"} : null});
    await new Promise(r => setImmediate(r));
    bodyHtml = el(P, "jdet-body").innerHTML;
    has(bodyHtml, "第 13–24 / 共 26 项", "翻页后范围应更新");
    has(bodyHtml, "未知", "unknown 状态应安全渲染不抛错");

    // 筛选 unknown
    const stBtn = {dataset: {jstatus: "unknown"}, matches: s => s === "[data-jstatus]", closest: q => q.includes("[data-jstatus]") ? stBtn : null};
    fire(P, "click", stBtn);
    await new Promise(r => setImmediate(r));
    bodyHtml = el(P, "jdet-body").innerHTML;
    has(bodyHtml, "第 1–1 / 共 1 项", "按 unknown 筛选应只命中 1 条");
    has(bodyHtml, "job-1", "unknown 行应为 job-1");

    // 筛选 lane-2 + 关键词 needle-out
    const lnBtn = {dataset: {jlane: "lane-2"}, matches: s => s === "[data-jlane]", closest: q => q.includes("[data-jlane]") ? lnBtn : null};
    fire(P, "click", lnBtn);
    await new Promise(r => setImmediate(r));
    const stAll = {dataset: {jstatus: "all"}, matches: s => s === "[data-jstatus]", closest: q => q.includes("[data-jstatus]") ? stAll : null};
    fire(P, "click", stAll);
    await new Promise(r => setImmediate(r));
    fire(P, "input", {value: "needle-out", dataset: {}, closest: q => q === "[data-jq]" ? {value: "needle-out"} : null});
    await new Promise(r => setImmediate(r));
    has(el(P, "jdet-body").innerHTML, "job-19", "关键词筛选应命中 job-19");

    // 跨车道同名任务定位（当前筛在 lane-2 + needle-out，应自动放宽筛选并精准定位 lane-1 的 dup-job）
    await run(P, `focusJobDetail("lane-1", "dup-job");`);
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    bodyHtml = el(P, "jdet-body").innerHTML;
    has(bodyHtml, "已自动切换为全部任务定位", "当前筛选未命中时应提示已自动放宽筛选");
    has(bodyHtml, 'data-job-lane="lane-1" data-job-id="dup-job"', "应精准定位 lane-1 的 dup-job 而非 lane-2");
    ok(run(P, "JDET_NET.focusIdx != null && JDET_NET.focusIdx >= JDET_NET.offset"), "focus_index 应落入返回页");

    // 不存在的任务定位：清晰未命中提示
    await run(P, `focusJobDetail("lane-2", "nope-job");`);
    await new Promise(r => setImmediate(r));
    has(el(P, "jdet-body").innerHTML, "未找到任务 nope-job", "彻底未命中时应显示清晰提示");

    // rev_mismatch 自动丢弃旧页缓存并按最新 jobs_rev 重拉
    forceMismatchOnce = true;
    const beforeMm = reqs.filter(r => r.u.startsWith("jobs.json")).length;
    await run(P, "loadJobsPage()");
    await new Promise(r => setImmediate(r));
    const afterMm = reqs.filter(r => r.u.startsWith("jobs.json"));
    ok(afterMm.length >= beforeMm + 2, "收到 rev_mismatch 后应立即按最新 jobs_rev 重拉：" + JSON.stringify(afterMm.slice(beforeMm)));
    ok(afterMm.at(-1).u.includes("rev=j2") && run(P, "JDET_NET.jobsRev") === "j2", "重试应携带最新 jobs_rev=j2");

    // 跨项目响应拦截
    wrongProjOnce = true;
    const prevItemsJson = run(P, "JSON.stringify(JDET_NET.items)");
    ok(await run(P, "loadJobsPage()") === false, "跨项目响应应被拒绝");
    ok(run(P, "JSON.stringify(JDET_NET.items)") === prevItemsJson, "跨项目响应不得污染当前页");

    // 乱序响应拦截：先发的旧请求晚到不得覆盖新页
    const P2 = mkLiteCtx(snap, {
      fetch: (u) => String(u).startsWith("jobs.json") ? new Promise(res => pending.push({u: String(u), res})) : new Promise(() => {}),
    });
    run(P2, 'JDET_NET.status = "all"; SS.set("jobsOpen", true); render();');
    const rOld = run(P2, "loadJobsPage()");
    run(P2, "JDET_NET.offset = 12;");
    const rNew = run(P2, "loadJobsPage()");
    pending[1].res(mkResp(200, {id: snap.id, jobs_rev: "j1", total: 26, offset: 12, limit: 12, has_more: true, items: [{id: "NEW_ROW", lane: "lane-1", status: "queued"}], focus_index: null, rev_mismatch: false}, '"n"'));
    await rNew;
    pending[0].res(mkResp(200, {id: snap.id, jobs_rev: "j1", total: 26, offset: 0, limit: 12, has_more: true, items: [{id: "OLD_ROW", lane: "lane-1", status: "queued"}], focus_index: null, rev_mismatch: false}, '"o"'));
    await rOld;
    ok(run(P2, 'JDET_NET.items[0]?.id === "NEW_ROW" && JDET_NET.offset === 12'), "乱序旧响应不得覆盖新页");

    // poll() 发现 jobs_rev 变化时静默刷新当前页（保留筛选条件与 offset）；若结果收缩则自动钳回有效尾页
    curJobsRev = "j3";
    shrinkTotal = true;
    const beforePollJobs = reqs.filter(r => r.u.startsWith("jobs.json")).length;
    await run(P, `JDET_NET.offset = 12; JDET_NET.status = "all"; poll();`);
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    ok(reqs.filter(r => r.u.startsWith("jobs.json")).length > beforePollJobs, "jobs_rev 变化应自动静默刷新任务明细页");
    ok(run(P, "JDET_NET.offset === 0 && JDET_NET.total === 3"), "总条数收缩低于当前偏移时应自动钳回有效页");
  });

  ta("project", "#1681 resources.json 按需拉取（IO/折叠/降级）、304 复用、revisions.resources 未变不重复拉取与滑窗更新不丢曲线", async () => {
    const snap = clone(J("project_scale_lite.json"));
    snap.hosts = snap.hosts.slice(0, 2); // < 4 台主机，#res-sec 直接展开
    snap.lanes = snap.lanes.slice(0, 2);
    snap.revisions = {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"};
    snap.content_rev = "c1";
    snap.lite_meta.history_omitted = true;

    let resCalls = 0, resStatus = 200, resRev = "r1", ioCb = null;
    const resBody = () => ({
      id: snap.id,
      generated: snap.generated,
      content_rev: snap.content_rev,
      resources_rev: resRev,
      history: [{t: NOW - 300, host: snap.hosts[0].id, ok: true, busy: [55], util: [55], mem: [4096], cpu_pct: 40}],
      history_step: 240,
      util_hourly: {[snap.hosts[0].id]: [[NOW - 7200, 62]]},
      cpu_hourly: {[snap.hosts[0].id]: [[NOW - 7200, 35]]},
      hosts: snap.hosts.map(h => ({id: h.id, label: h.label})),
    });

    const P = mkLiteCtx(snap, {
      fetch: (u, o) => {
        const s = String(u);
        if (s.startsWith("resources.json")) {
          resCalls++;
          if (resStatus === 304) return Promise.resolve(mkResp(304, null, 'W/"res-r1"'));
          if (resStatus >= 400) return Promise.resolve(mkResp(resStatus, {error: "boom"}, ""));
          return Promise.resolve(mkResp(200, resBody(), `W/"res-${resRev}"`));
        }
        if (s.startsWith("snapshot.json")) {
          return Promise.resolve(mkResp(200, {
            ...snap,
            generated: snap.generated + 10,
            jobs: [], // 模拟滑窗移出老任务但 content_rev 不变
            lite_meta: {...snap.lite_meta, timeline_since: snap.lite_meta.timeline_since + 10, jobs_included: 0},
            revisions: {...snap.revisions, resources: resRev},
          }, `"snap-${resRev}"`));
        }
        if (s.startsWith("events.json")) return Promise.resolve(mkResp(200, EVN, '"ev"'));
        return new Promise(() => {});
      },
    });
    P.IntersectionObserver = class {
      constructor(cb) { ioCb = cb; }
      observe() {}
      disconnect() {}
    };
    run(P, "render();");
    ok(resCalls === 0, "进入视口前不得提前拉取 resources.json");
    has(app(P), "曲线加载中…", "首屏应展示紧凑加载占位");
    ioCb([{isIntersecting: true}]);
    await new Promise(r => setImmediate(r));
    ok(resCalls === 1 && run(P, "RES_STATE.loaded && RES_STATE.history.length === 1 && RES_STATE.history_step === 240"), "进入视口应拉取并注入资源曲线");
    clean(app(P), "resources.json 注入后页面");

    // 滑窗推进（200，content_rev 不变，revisions.resources 不变）：更新 generated/jobs/lite_meta，不丢曲线，不重拉 resources.json
    await run(P, "poll()");
    ok(resCalls === 1, "revisions.resources 未变化时轮询不得重复拉取 resources.json");
    ok(run(P, `NOW === ${snap.generated + 10} && D.jobs.length === 0 && RES_STATE.history.length === 1 && HIST(D.hosts[0].id).length === 1`),
      "滑窗更新后应同步 NOW/D.jobs/lite_meta 且保留已缓存曲线");

    // revisions.resources 变化且返回 304：复用原曲线不重绘不重建 HIST
    resRev = "r2";
    resStatus = 304;
    run(P, "window.__rh = 0; const _origRh = rebuildHist; rebuildHist = d => { window.__rh++; return _origRh(d); };");
    await run(P, "poll()");
    await new Promise(r => setImmediate(r));
    ok(resCalls === 2 && run(P, "window.__rh === 0 && RES_STATE.history.length === 1 && RES_STATE.rev === 'r2'"),
      "resources.json 304 应复用已缓存曲线且不重绘");

    // 无 IntersectionObserver 时回退立即拉取（仅在未折叠时）
    resCalls = 0;
    const PNoIo = mkLiteCtx(snap, {
      fetch: u => String(u).startsWith("resources.json") ? (resCalls++, Promise.resolve(mkResp(200, resBody(), 'W/"r1"'))) : new Promise(() => {}),
    });
    run(PNoIo, "render();");
    await new Promise(r => setImmediate(r));
    ok(resCalls === 1, "无 IntersectionObserver 时未折叠资源区应回退立即拉取");

    // 折叠态（>= 4 台主机）不自动拉取，展开后再拉取；失败后展示重试且不死循环
    const snap4 = clone(J("project_scale_lite.json"));
    snap4.hosts.push({...clone(snap4.hosts.find(h => !h.pool && !h.returned)), id: "h-extra-4", label: "额外主机"});
    snap4.revisions = {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"};
    snap4.lite_meta.history_omitted = true;
    let calls4 = 0, fail4 = true;
    const P4 = mkLiteCtx(snap4, {
      fetch: u => {
        if (String(u).startsWith("resources.json")) {
          calls4++;
          return Promise.resolve(fail4 ? mkResp(500, {error: "err"}) : mkResp(200, resBody(), 'W/"r1"'));
        }
        return new Promise(() => {});
      },
    });
    run(P4, "render();");
    await new Promise(r => setImmediate(r));
    ok(calls4 === 0, "折叠资源区时不得提前拉取 resources.json");
    run(P4, 'SS.set("resOpen", true); hydrateLazy({dataset: {lazy: "res"}, removeAttribute(){}, querySelector: () => ({innerHTML: ""}), closest: () => null});');
    await new Promise(r => setImmediate(r));
    ok(calls4 === 1 && run(P4, '!!RES_STATE.err'), "展开资源区失败后应记录错误");
    run(P4, "maybeLoadResources()");
    await new Promise(r => setImmediate(r));
    ok(calls4 === 1, "同版本失败后不得无限自动重试");
    fail4 = false;
    fire(P4, "click", {dataset: {resRetry: ""}, matches: s => s === "[data-res-retry]", closest: q => q.includes("[data-res-retry]") ? {dataset: {resRetry: ""}, matches: s => s === "[data-res-retry]"} : null});
    await new Promise(r => setImmediate(r));
    ok(calls4 === 2 && run(P4, "RES_STATE.loaded && !RES_STATE.err"), "点击重试应恢复加载曲线");
  });

  ta("project", "#1681 离线单文件（无 lite）零网络请求完整渲染", async () => {
    const full = clone(J("project_scale.json"));
    let fetched = 0;
    const C = mkCtx(pgSrc, full, {
      protocol: "file:",
      filename: "page.js",
      fetch: () => { fetched++; throw new Error("离线单文件禁止发网络请求"); },
    });
    run(C, 'SS.set("jobsOpen", true); SS.set("resOpen", true); render();');
    await run(C, "poll(); loadJobsPage(); loadResources({force: true});");
    ok(fetched === 0, `离线单文件不应发任何请求，实际 ${fetched}`);
    clean(app(C), "离线单文件 project_scale");
    has(app(C), `任务明细（${full.jobs.length}）`, "离线单文件应完整显示全部本地任务");
  });

  ta("project", "#1687 P2-1 展开任务明细与资源区时校验版本号（含 hydrateLazy、在途版本变化、键盘开抽屉与失败不死循环）", async () => {
    const snap = clone(J("project_scale_lite.json"));
    snap.revisions = {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"};
    snap.content_rev = "c1";
    snap.lite_meta.history_omitted = true;
    // 确保 >= 4 台非池活跃主机，让资源区默认折叠
    while (snap.hosts.filter(h => !h.pool && !h.returned).length < 4) {
      snap.hosts.push({...clone(snap.hosts.find(h => !h.pool && !h.returned)), id: `h-p21-${snap.hosts.length}`, label: `主机-${snap.hosts.length}`});
    }
    let curJobsRev = "j1", curResRev = "r1", resFail = false;
    const jobReqs = [], resReqs = [], pendingJobs = [];
    let holdJobs = false;
    const P = mkLiteCtx(snap, {
      fetch: u => {
        const s = String(u);
        if (s.startsWith("jobs.json")) {
          jobReqs.push(s);
          const qs = new URLSearchParams(s.split("?")[1] || "");
          const r = qs.get("rev") || curJobsRev;
          if (holdJobs) return new Promise(res => pendingJobs.push({r, res}));
          return Promise.resolve(mkResp(200, {
            id: snap.id, generated: snap.generated, content_rev: snap.content_rev,
            jobs_rev: r, total: 1, offset: 0, limit: 12, has_more: false,
            items: [{id: `job-${r}`, lane: snap.lanes[0].id, status: "running"}],
            focus_index: null, rev_mismatch: false,
          }, `"jr-${r}"`));
        }
        if (s.startsWith("resources.json")) {
          resReqs.push(s);
          if (resFail) return Promise.resolve(mkResp(500, {error: "fail"}));
          return Promise.resolve(mkResp(200, {
            id: snap.id, generated: snap.generated, content_rev: snap.content_rev,
            resources_rev: curResRev, history: [{t: NOW - 300, host: snap.hosts[0].id, ok: true, busy: [40]}],
            history_step: 240, util_hourly: {}, cpu_hourly: {},
          }, `W/"rr-${curResRev}"`));
        }
        if (s.startsWith("snapshot.json?lite=1")) {
          return Promise.resolve(mkResp(200, {
            ...snap, generated: snap.generated + 5,
            revisions: {...snap.revisions, jobs: curJobsRev, resources: curResRev},
          }, `"sn-${curJobsRev}-${curResRev}"`));
        }
        if (s.startsWith("events.json")) return Promise.resolve(mkResp(304, null, '"ev"'));
        return new Promise(() => {});
      },
    });
    run(P, "render();");
    // 1. 首次展开任务明细加载 j1
    const jobsDet = {open: true, dataset: {}, matches: s => s === "details" || s === "details.jobs", removeAttribute() {}, querySelector: () => null, closest: () => null};
    fire(P, "toggle", jobsDet);
    await new Promise(r => setImmediate(r));
    ok(jobReqs.length === 1 && run(P, 'JDET_NET.loaded && JDET_NET.jobsRev === "j1"'), "首次展开应加载 j1");
    // 2. 折叠期间 poll 更新 jobs_rev 到 j2（不得提前拉取 jobs.json）
    jobsDet.open = false;
    run(P, 'SS.set("jobsOpen", false);');
    curJobsRev = "j2";
    await run(P, "poll()");
    await new Promise(r => setImmediate(r));
    ok(jobReqs.length === 1, "折叠期间不得拉取 jobs.json");
    // 3a. 无 data-lazy 直接再展开（toggle 路径）应按新版本 j2 补拉
    jobsDet.open = true;
    fire(P, "toggle", jobsDet);
    await new Promise(r => setImmediate(r));
    ok(jobReqs.length === 2 && jobReqs[1].includes("rev=j2") && run(P, 'JDET_NET.jobsRev === "j2" && JDET_NET.items[0]?.id === "job-j2"'),
      "再展开（toggle 路径）应检测到 jobsRev 过期并补拉 j2");
    // 3b. 折叠后经重绘带 data-lazy="jobs" 再展开（hydrateLazy 路径）同样应补拉 j3
    jobsDet.open = false;
    run(P, 'SS.set("jobsOpen", false);');
    curJobsRev = "j3";
    await run(P, "poll()");
    await new Promise(r => setImmediate(r));
    ok(jobReqs.length === 2, "折叠期更新 j3 不得提前拉取");
    const lazyJobsDet = {open: true, dataset: {lazy: "jobs"}, matches: s => s === "details" || s === "details.jobs", removeAttribute() { delete this.dataset.lazy; }, querySelector: () => ({innerHTML: ""}), closest: () => null};
    fire(P, "toggle", lazyJobsDet);
    await new Promise(r => setImmediate(r));
    ok(jobReqs.length === 3 && jobReqs[2].includes("rev=j3") && run(P, 'JDET_NET.jobsRev === "j3"'),
      "再展开（hydrateLazy 路径）应检测到 jobsRev 过期并补拉 j3");
    // 3c. j3 已完成但 j4 请求尚在途期间更新为 j5，再展开应重发 j5 并丢弃旧 j4
    holdJobs = true;
    curJobsRev = "j4";
    await run(P, "poll()");
    const inflightJ4 = run(P, "loadJobsPage()");
    curJobsRev = "j5";
    run(P, "D.revisions.jobs = 'j5';");
    jobsDet.open = true;
    fire(P, "toggle", jobsDet);
    ok(pendingJobs.length === 2 && pendingJobs[1].r === "j5", "在途旧版本请求不得挡住新版本展开补拉");
    pendingJobs[1].res(mkResp(200, {id: snap.id, jobs_rev: "j5", total: 1, offset: 0, limit: 12, has_more: false, items: [{id: "job-j5", lane: snap.lanes[0].id, status: "running"}]}, '"jr-j5"'));
    await new Promise(r => setImmediate(r));
    pendingJobs[0].res(mkResp(200, {id: snap.id, jobs_rev: "j4", total: 1, offset: 0, limit: 12, has_more: false, items: [{id: "job-j4", lane: snap.lanes[0].id, status: "running"}]}, '"jr-j4"'));
    await inflightJ4;
    ok(run(P, 'JDET_NET.jobsRev === "j5" && JDET_NET.items[0]?.id === "job-j5"'), "乱序晚到的 j4 不得覆盖 j5");
    // 4. RES_STATE 折叠期 revisions.resources 变化：展开补拉、键盘开 GPU 抽屉补拉、同版本失败不死循环
    const resDet = {open: true, dataset: {}, matches: s => s === "details" || s === "details.res", removeAttribute() {}, querySelector: () => null, closest: () => null};
    const origQs = P.document.querySelector.bind(P.document);
    P.document.querySelector = s => s === "details.res" ? resDet : origQs(s);
    fire(P, "toggle", resDet);
    await new Promise(r => setImmediate(r));
    ok(resReqs.length === 1 && run(P, 'RES_STATE.fetchedForRev === "r1"'), "展开资源区应拉取 r1");
    resDet.open = false;
    run(P, 'SS.set("resOpen", false);');
    curResRev = "r2";
    await run(P, "poll()");
    await new Promise(r => setImmediate(r));
    ok(resReqs.length === 1, "资源区折叠期不得提前拉取 r2");
    resDet.open = true;
    fire(P, "toggle", resDet);
    await new Promise(r => setImmediate(r));
    ok(resReqs.length === 2 && run(P, 'RES_STATE.fetchedForRev === "r2"'), "资源区再展开应补拉 r2");
    resDet.open = false;
    run(P, 'SS.set("resOpen", false);');
    curResRev = "r3";
    await run(P, "poll()");
    await new Promise(r => setImmediate(r));
    ok(resReqs.length === 2, "资源区折叠期不得提前拉取 r3");
    // 键盘 Enter 打开 GPU KPI 抽屉应触发补拉 r3
    run(P, 'KPI_MAP.gpu = KPI_MAP.gpu || {title: "GPU", body: ""}; KPI_OPEN = null;');
    fire(P, "keydown", {dataset: {kpi: "gpu"}, matches: s => s === "[data-kpi]"}, {key: "Enter"});
    await new Promise(r => setImmediate(r));
    ok(resReqs.length === 3 && run(P, 'RES_STATE.fetchedForRev === "r3"'), "键盘打开 GPU 抽屉应补拉 r3");
    run(P, "closeKpi();");
    // r4 拉取失败后同版本再展开不得死循环
    curResRev = "r4";
    resFail = true;
    await run(P, "poll()");
    resDet.open = true;
    fire(P, "toggle", resDet);
    await new Promise(r => setImmediate(r));
    ok(resReqs.length === 4 && run(P, 'RES_STATE.errRev === "r4"'), "r4 失败应记录 errRev");
    fire(P, "toggle", resDet);
    await new Promise(r => setImmediate(r));
    ok(resReqs.length === 4, "同版本 r4 失败后再次展开不得无限自动重试");
  });

  ta("project", "#1687 P2-2 超出轻投影 48h 窗口时按需补拉完整 snapshot.json，滑窗不丢、不污染 dep_ref/JDET_NET、隔离切项目与离线零请求", async () => {
    const base = clone(J("project_scale_lite.json"));
    const lid = base.lanes[0].id, hid = base.hosts[0].id, gid = base.groups[0].id;
    const oldEnd = base.generated - 60 * 3600;
    const oldStart = oldEnd - 3600;
    const oldPre = {id: "old_pre", lane: lid, host: hid, group: gid, hold: false, status: "done", start_ts: oldStart - 7200, end_ts: oldStart - 3600};
    const oldJob = {id: "old_hist", lane: lid, host: hid, group: gid, hold: false, status: "done", start_ts: oldStart, end_ts: oldEnd, deps: [[base.id, "old_pre"]]};
    const recentJob = {id: "recent_run", lane: lid, host: hid, group: gid, hold: false, status: "running", start_ts: base.generated - 1800, eta_ts: base.generated + 1800};
    const liteSnap = {
      ...base,
      revisions: {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"},
      content_rev: "c1",
      jobs: [
        {id: "old_hist", lane: lid, host: hid, group: gid, hold: false, status: "done", start_ts: oldStart, end_ts: oldEnd, dep_ref: true},
        recentJob,
      ],
      lite_meta: {...base.lite_meta, jobs_total: 3, jobs_included: 2, jobs_omitted: 1, timeline_since: base.generated - 48 * 3600},
    };
    const fullSnap = {...base, lite: false, lite_meta: undefined, revisions: {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"}, jobs: [oldPre, oldJob, recentJob]};
    let fullCalls = 0, fullStatus = 200, fullRev = "j1", wrongProj = false;
    const fullInms = [];
    let liteVer = 0;
    const P = mkLiteCtx(liteSnap, {
      fetch: (u, o) => {
        const s = String(u);
        if (s === "snapshot.json") {
          fullCalls++;
          fullInms.push(o?.headers?.["If-None-Match"] || null);
          if (fullStatus === 304) return Promise.resolve(mkResp(304, null, `"full-${fullRev}"`));
          return Promise.resolve(mkResp(200, {...fullSnap, id: wrongProj ? "other-p" : fullSnap.id, revisions: {...fullSnap.revisions, jobs: fullRev}}, `"full-${fullRev}"`));
        }
        if (s.startsWith("snapshot.json?lite=1")) {
          liteVer++;
          return Promise.resolve(mkResp(200, {
            ...liteSnap, generated: liteSnap.generated + liteVer * 10,
            jobs: [recentJob], // 滑窗推进后移出 old_hist dep_ref
            revisions: {...liteSnap.revisions, jobs: fullRev},
          }, `"lite-${liteVer}"`));
        }
        if (s.startsWith("events.json")) return Promise.resolve(mkResp(304, null, '"ev"'));
        return new Promise(() => {});
      },
    });
    // 近景与 24h 零额外完整快照请求
    run(P, 'LS.set("tl", "near"); render();');
    await new Promise(r => setImmediate(r));
    run(P, 'LS.set("tl", "24h"); drawTimeline();');
    await new Promise(r => setImmediate(r));
    ok(fullCalls === 0, "近景/24h 不得提前拉取完整 snapshot.json");
    // 切换 week（7 天）触发一次完整 snapshot.json 拉取，并合入时间线且不修改 D.jobs / 不污染 JDET_NET
    run(P, 'LS.set("tl", "week"); drawTimeline();');
    await new Promise(r => setImmediate(r));
    ok(fullCalls === 1 && run(P, "TL_FULL_HIST.loaded"), "切 week 应按需拉取完整 snapshot.json");
    ok(run(P, 'jobsOf(D.lanes[0].id).some(j => j.id === "old_pre") && jobsOf(D.lanes[0].id).some(j => j.id === "old_hist" && !j.dep_ref)'), "历史已完成任务应并入时间线");
    ok(run(P, 'depEdges(D).some(([a, b]) => a === "old_pre" && b === "old_hist")'), "历史任务间依赖连线应完整保留");
    ok(run(P, 'D.jobs.length === 2 && D.jobs.some(j => j.id === "old_hist" && j.dep_ref) && !JDET_NET.loaded'), "不得篡改 D.jobs、dep_ref 隔离或污染 JDET_NET");
    // 后续 lite poll 滑窗推进（revisions.jobs 不变）不丢失已拉取的历史任务且不重发 snapshot.json
    await run(P, "poll()");
    await new Promise(r => setImmediate(r));
    ok(fullCalls === 1 && run(P, 'jobsOf(D.lanes[0].id).some(j => j.id === "old_pre") && jobsOf(D.lanes[0].id).some(j => j.id === "old_hist")'),
      "lite 滑窗更新后不得丢掉已按需拉取的 >48h 历史任务");
    // 切 all 时时间线跨度覆盖 >48h 历史
    run(P, 'LS.set("tl", "all"); TL.v = null;');
    ok(run(P, `tlRange().t0 <= ${oldPre.start_ts}`), "all 模式应覆盖 >48h 历史任务");
    // revisions.jobs 变化且仍在远景视图时条件刷新（带 ETag，304 复用）
    fullRev = "j2";
    fullStatus = 304;
    await run(P, "poll()");
    await new Promise(r => setImmediate(r));
    ok(fullCalls === 2 && fullInms[1] === '"full-j1"' && run(P, 'TL_FULL_HIST.forRev === "j2"'), "jobs_rev 变化时应带 ETag 条件刷新并推进 forRev");
    // 拖拽越过 46h 边界触发按需拉取（新上下文验证）
    let dragCalls = 0;
    const PD = mkLiteCtx(liteSnap, {
      fetch: u => {
        if (String(u) === "snapshot.json") { dragCalls++; return Promise.resolve(mkResp(200, fullSnap, '"f1"')); }
        return Promise.resolve(mkResp(304, null, '"ev"'));
      },
    });
    run(PD, `LS.set("tl", "24h"); TL.v = {a: -47 * 3600, b: -30 * 3600}; drawTimeline();`);
    await new Promise(r => setImmediate(r));
    ok(dragCalls === 1, "拖拽左边界越过 46h 应按需拉取完整 snapshot.json");
    // 切项目清空历史缓存；跨项目响应被拒绝
    wrongProj = true;
    fullStatus = 200;
    fullRev = "j3";
    run(P, 'D.revisions.jobs = "j3"; TL_FULL_HIST.loaded = false; TL_FULL_HIST.forRev = null;');
    await run(P, "loadTlFullHist();");
    ok(run(P, 'TL_FULL_HIST.jobs.every(j => j.id === "old_pre" || j.id === "old_hist") && TL_FULL_HIST.errRev === "j3"'), "跨项目响应不得污染历史缓存");
    run(P, 'setData({...D, id: "proj-other"});');
    ok(run(P, 'TL_FULL_HIST.jobs.length === 0 && !TL_FULL_HIST.loaded && ETAGS["snapshot_full.json"] === undefined'), "切项目应清空历史缓存与 ETag");
    // jobs_omitted === 0 与离线模式均零请求
    let noReq = 0;
    const PO = mkCtx(pgSrc, {...liteSnap, lite_meta: {...liteSnap.lite_meta, jobs_omitted: 0}}, {
      filename: "page.js",
      fetch: u => { if (String(u) === "snapshot.json") noReq++; return Promise.resolve(mkResp(200, fullSnap)); },
    });
    run(PO, 'LS.set("tl", "all"); drawTimeline();');
    const POff = mkCtx(pgSrc, liteSnap, {
      protocol: "file:", filename: "page.js",
      fetch: () => { noReq++; throw new Error("离线禁止请求"); },
    });
    run(POff, 'LS.set("tl", "all"); drawTimeline();');
    await new Promise(r => setImmediate(r));
    ok(noReq === 0, "jobs_omitted===0 或离线模式下不得请求完整 snapshot.json");
  });

  ta("project", "#1687 P2-3 poll() 在 content_rev 不变及快照 304 时仍独立条件轮询 events.json（304 不重绘、occ 变更局部重绘）", async () => {
    const snap = clone(J("project_scale_lite.json"));
    snap.revisions = {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"};
    snap.content_rev = "c1";
    let step = 0, evDraws = 0;
    const evReqs = [];
    const P = mkLiteCtx(snap, {
      fetch: (u, o) => {
        const s = String(u);
        const inm = o?.headers?.["If-None-Match"] || null;
        if (s.startsWith("snapshot.json?lite=1")) {
          if (step === 1) return Promise.resolve(mkResp(304, null, '"snap-c1"'));
          return Promise.resolve(mkResp(200, {...snap, generated: snap.generated + step * 10}, `"snap-c1-${step}"`));
        }
        if (s.startsWith("events.json")) {
          evReqs.push({u: s, inm});
          if (step === 0) return Promise.resolve(mkResp(200, {...EVN, occ: {}}, '"ev-1"'));
          if (step === 1) return Promise.resolve(mkResp(304, null, '"ev-1"'));
          return Promise.resolve(mkResp(200, {...EVN, occ: {[snap.hosts[0].id]: [{p: "other-proj", n: "busy-job", t0: NOW - 600, t1: NOW + 600, st: "run"}]}}, '"ev-2"'));
        }
        return new Promise(() => {});
      },
    });
    run(P, "const _origDt = drawTimeline; drawTimeline = () => { window.__dtCnt = (window.__dtCnt || 0) + 1; return _origDt(); }; window.__dtCnt = 0;");
    // 冲掉首屏启动自动触发的 loadEvents()，从干净状态开始验证 poll() 独立轮询行为
    await new Promise(r => setImmediate(r));
    evReqs.length = 0;
    run(P, 'etagClear("events.json"); EVOK = false; EV_DAYS = 0;');
    // 第 0 轮：建立 EVOK 与 ETag "ev-1"
    step = 0;
    await run(P, "poll()");
    await new Promise(r => setImmediate(r));
    ok(evReqs.length === 1 && run(P, 'EVOK && ETAGS["events.json"] === \'"ev-1"\''), "首轮应拉取 events.json 并记录 ETag");
    evDraws = run(P, "window.__dtCnt");
    // 第 1 轮：快照 304 且 events.json 304 → 仍独立发条件请求，但不重绘时间线
    step = 1;
    await run(P, "poll()");
    await new Promise(r => setImmediate(r));
    ok(evReqs.length === 2 && evReqs[1].inm === '"ev-1"', "快照 304 时仍应带 ETag 独立轮询 events.json");
    ok(run(P, "window.__dtCnt") === evDraws, "events.json 返回 304 时不得重绘时间线");
    // 第 2 轮：快照仅心跳推进（content_rev 仍为 c1），events.json 因 occ 变更返回 200 → 更新 EV 并局部重绘
    step = 2;
    await run(P, "poll()");
    await new Promise(r => setImmediate(r));
    ok(evReqs.length === 3 && evReqs[2].inm === '"ev-1"', "content_rev 未变时仍应独立轮询 events.json");
    ok(run(P, `EV.occ["${snap.hosts[0].id}"]?.[0]?.p === "other-proj" && ETAGS["events.json"] === '"ev-2"'`), "同机占用变更应刷新 EV 与 ETag");
    ok(run(P, "window.__dtCnt") > evDraws, "events.json 200 变更应局部重绘时间线");
  });
}

function registerProjectIframeP1C(ctx) {
  const {ok, has, el, t, ta, ovSrc, pgSrc, OV, RR, J, mkCtx, ovCtx, run, fire} = ctx;
  const clone = x => JSON.parse(JSON.stringify(x));
  const mkResp = (status, body, etag = "") => ({
    ok: status >= 200 && status < 300,
    status,
    headers: {get: k => k.toLowerCase() === "etag" ? etag : null},
    json: async () => body,
  });

  t("project", "#1689 工作台有界项目 iframe LRU<=2、淘汰保存/恢复视图与归档/撤权/切账号/登出立即驱逐", () => {
    const ov = clone(OV);
    ov.projects = ["proj-a", "proj-b", "proj-c", "proj-d"].map((id, i) => ({...clone(OV.projects[0]), id, title: `项目 ${id}`, order: i}));
    const O = ovCtx(ov, RR, "#/");
    run(O, `
      EVENTS = []; FRAMES_CREATED = [];
      const origCreate = document.createElement.bind(document);
      const framesEl = document.getElementById("frames");
      document.createElement = tag => {
        const el = origCreate(tag);
        if (tag === "iframe") {
          const rec = {p: "", calls: [], removed: false};
          FRAMES_CREATED.push(rec);
          el.contentWindow = {
            addEventListener() {},
            projectFrame(msg) {
              const pid = el.dataset.p;
              if (!rec.p) rec.p = pid;
              rec.calls.push(msg);
              EVENTS.push([pid, msg.type, msg.reason || "", msg.state?.scrollY ?? null]);
              if (msg.type === "destroy" && msg.reason === "evict") return {scrollY: 420, tlMode: "24h"};
              if (msg.type === "state") return {now: D.generated, offline: null, busy: false};
              return true;
            },
          };
          const origRm = el.remove.bind(el);
          el.remove = () => { rec.removed = true; origRm(); };
        }
        return el;
      };
      const origQsa = document.querySelectorAll.bind(document);
      document.querySelectorAll = s => s === "#frames iframe" ? [...framesEl.children] : origQsa(s);
    `);
    const go = id => run(O, `location.hash = "#/p/${id}"; render(true); framesElIds = [...document.getElementById("frames").children].map(x => x.dataset.p);`);
    const ids = () => run(O, '[...document.getElementById("frames").children].map(x => x.dataset.p)');
    go("proj-a"); go("proj-b");
    ok(JSON.stringify(ids()) === '["proj-a","proj-b"]', "前两个项目均应保留：" + JSON.stringify(ids()));
    go("proj-c");
    ok(JSON.stringify(ids()) === '["proj-b","proj-c"]', "切第 3 个应淘汰最久未用的 proj-a：" + JSON.stringify(ids()));
    ok(run(O, 'FRAME_VIEW.get("proj-a")?.scrollY === 420'), "淘汰前应保存轻量视图状态");
    go("proj-d");
    ok(JSON.stringify(ids()) === '["proj-c","proj-d"]', "切第 4 个应淘汰 proj-b：" + JSON.stringify(ids()));
    go("proj-c");
    ok(JSON.stringify(ids()) === '["proj-c","proj-d"]', "命中热复用不应淘汰：" + JSON.stringify(ids()));
    go("proj-a");
    ok(JSON.stringify(ids()) === '["proj-c","proj-a"]', "回开 proj-a 应淘汰较旧的 proj-d：" + JSON.stringify(ids()));
    run(O, 'const fa = frameEl("proj-a"); fa.on.load[0]();');
    ok(run(O, 'EVENTS.some(e => e[0] === "proj-a" && e[1] === "restore" && e[3] === 420)'), "重开被淘汰项目应在 load 后恢复视图状态");
    // 归档与不可见立即驱逐
    run(O, 'D.archived = [{id: "proj-a", title: "已归档"}]; D.projects = D.projects.filter(p => p.id !== "proj-a"); pruneProjectFrames();');
    ok(JSON.stringify(ids()) === '["proj-c"]' && run(O, '!FRAME_VIEW.has("proj-a")'), "项目归档应立即驱逐并清视图缓存");
    run(O, 'D.projects = D.projects.filter(p => p.id !== "proj-c"); pruneProjectFrames();');
    ok(ids().length === 0, "项目从快照消失应立即驱逐");
    // 切账号与登出立即销毁全部
    run(O, 'D.projects = [{id: "proj-b", title: "B"}, {id: "proj-d", title: "D"}];');
    go("proj-b");
    run(O, 'ME = {...ME, name: "other-user"}; syncFrameOwner();');
    ok(ids().length === 0 && run(O, "FRAME_LRU.length === 0"), "切换账号应立即销毁全部项目 iframe");
    go("proj-d");
    run(O, 'accAct("out");');
    ok(ids().length === 0 && run(O, "FRAME_VIEW.size === 0"), "退出登录应立即销毁全部项目 iframe");
  });

  ta("project", "#1689 项目 iframe 挂起暂停轮询与延迟同步（含 storage），激活一次同步并淘汰彻底销毁清理", async () => {
    const snap = clone(J("project_scale_lite.json"));
    snap.revisions = {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"};
    const P = mkCtx(pgSrc, snap, {filename: "page.js", embed: true});
    run(P, `
      __ivs = new Map(); __tms = new Map(); __nid = 0; __aborted = []; __fetches = 0; __ioDisc = 0; __rmEv = 0; __rer = 0; __secClr = 0;
      setInterval = (fn, ms) => { const id = ++__nid; __ivs.set(id, {fn, ms}); return id; };
      clearInterval = id => { __ivs.delete(id); };
      setTimeout = (fn, ms) => { const id = ++__nid; __tms.set(id, {fn, ms}); return id; };
      clearTimeout = id => { __tms.delete(id); };
      document.removeEventListener = () => { __rmEv++; };
      window.removeEventListener = () => { __rmEv++; };
      const _origSecClr = sections.clear.bind(sections);
      sections.clear = () => { __secClr++; return _origSecClr(); };
      const _origRer = rerender;
      rerender = () => { __rer++; return _origRer(); };
      fetch = (u, o) => {
        __fetches++;
        if (o?.signal) o.signal.addEventListener("abort", () => __aborted.push(String(u)));
        return new Promise(() => {});
      };
      POLL_CTL = visPoll(poll, 15000, frameVisible);
      RES_STATE.io = {disconnect() { __ioDisc++; }};
      __pgt = pgTimeout(() => {}, 1000);
      loadEvents(2, {force: true});
    `);
    ok(run(P, "__ivs.size") === 1, "激活态应开启周期轮询");
    run(P, 'projectFrame({type: "suspend"});');
    ok(run(P, "__ivs.size") === 0 && run(P, "__ioDisc === 1"), "挂起态应暂停轮询并断开资源观察器");
    const rerBefore = run(P, "__rer"), secBefore = run(P, "__secClr");
    run(P, 'projectFrame({type: "sync", lang: {pref: "en", eff: "en"}, theme: true});');
    run(P, 'localStorage.setItem("labmon_lang", "en"); for (const fn of winOn.storage || []) fn({key: "labmon_lang"});');
    ok(run(P, "__rer") === rerBefore && run(P, "__secClr") === secBefore, "挂起态语言/主题切换与 storage 事件不得触发重绘");
    run(P, 'lastPollOk = Date.now(); projectFrame({type: "activate", lang: {pref: "en", eff: "en"}, theme: true});');
    ok(run(P, "__secClr") === secBefore + 1 && run(P, "__ivs.size") === 1 && run(P, 'document.documentElement.getAttribute("lang") === "en"'),
      "重新激活应统一执行一次语言同步并恢复轮询");
    run(P, "scrollY = 310;");
    const saved = run(P, 'projectFrame({type: "destroy", reason: "evict"});');
    ok(saved?.scrollY === 310, "淘汰应返回轻量视图状态");
    ok(run(P, "__aborted.length >= 1"), "淘汰销毁应中断在途 AbortController 请求");
    ok(run(P, "__ivs.size === 0 && PG_TIMERS.size === 0 && __rmEv >= 5"), "淘汰销毁应清理定时器与监听");
    ok(run(P, "D === null && HIST_MAP.size === 0 && sections.size === 0 && Object.keys(ETAGS).length === 0"), "淘汰销毁应清空内存缓存");
    const fAfter = run(P, "__fetches");
    await run(P, "poll(); render();");
    ok(run(P, "__fetches") === fAfter, "销毁后不得再发起请求");
  });

  ta("project", "#1689 R1 P2 挂起清拖拽视图后过 20s 激活且快照与事件均返回 304 时仍独立重绘复位时间线", async () => {
    const snap = clone(J("project_scale_lite.json"));
    snap.revisions = {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"};
    let snapCalls = 0, evCalls = 0;
    const P = mkCtx(pgSrc, snap, {
      filename: "page.js", embed: true,
      fetch: u => {
        const s = String(u);
        if (s.startsWith("snapshot.json")) { snapCalls++; return Promise.resolve(mkResp(304, null, '"s1"')); }
        if (s.startsWith("events.json")) {
          evCalls++;
          return Promise.resolve(evCalls === 1 ? mkResp(200, {events: {}, occ: {}, colors: {}, person_colors: {}}, '"ev1"') : mkResp(304, null, '"ev1"'));
        }
        return new Promise(() => {});
      },
    });
    await new Promise(r => setImmediate(r));
    run(P, `
      __dt = 0; __rer = 0;
      const _origDt = drawTimeline; drawTimeline = () => { __dt++; return _origDt(); };
      const _origRer = rerender; rerender = () => { __rer++; return _origRer(); };
      TL.v = {a: -36000, b: 3600}; TL.dx = -48; drawTimeline();
    `);
    ok(run(P, 'document.getElementById("tlbar").innerHTML.includes("data-tz=\\"now\\"")'), "拖拽后时间线应显示自定义视图控件");
    run(P, 'projectFrame({type: "suspend"});');
    ok(run(P, "TL.v === null && TL.dx === 0"), "挂起后 tlResetView 应清空内部拖拽视图");
    ok(run(P, 'document.getElementById("tlbar").innerHTML.includes("data-tz=\\"now\\"")'), "挂起态不重绘，DOM 仍保留切走前画面");
    run(P, '__dt = 0; __rer = 0; lastPollOk = Date.now() - 20000; lastDraw = Date.now(); projectFrame({type: "activate", needDraw: true});');
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    ok(snapCalls === 1 && evCalls === 2, `激活应补拉快照与事件且均回 304：snap=${snapCalls}, ev=${evCalls}`);
    ok(run(P, "__dt === 1 && __rer === 0"), "快照与事件均 304 时应在激活时独立重绘时间线且不整页重排");
    ok(!run(P, 'document.getElementById("tlbar").innerHTML.includes("data-tz=\\"now\\"")'), "时间线应已复位并移除自定义视图控件");
    // 语言同步已整页重绘时，不额外重复调用 drawTimeline
    run(P, '__dt = 0; __rer = 0; projectFrame({type: "suspend"}); lastPollOk = Date.now() - 20000; lastDraw = Date.now(); projectFrame({type: "activate", lang: {pref: "en", eff: "en"}, needDraw: true});');
    await new Promise(r => setImmediate(r));
    ok(run(P, "__rer === 1 && __dt === 1"), "语言变更已触发 render 内重绘时间线时不应再额外重复 drawTimeline");
    // PENDING 被 editing 拦住未能整页重绘时，仍须独立补画时间线
    run(P, `
      TL.v = {a: -36000, b: 3600}; drawTimeline();
      projectFrame({type: "suspend"});
      PENDING = true; editing = () => true; __dt = 0; __rer = 0;
      lastPollOk = Date.now() - 20000; lastDraw = Date.now();
      projectFrame({type: "activate", needDraw: true});
    `);
    await new Promise(r => setImmediate(r));
    ok(run(P, "PENDING === true && __rer === 0 && __dt === 1"), "PENDING 被编辑态拦住未重排时仍应独立补画时间线");
    ok(!run(P, 'document.getElementById("tlbar").innerHTML.includes("data-tz=\\"now\\"")'), "编辑态拦截 PENDING 时时间线 DOM 仍应已复位");
  });

  ta("project", "#1687 R2 P2-1 内嵌/多机资源区折叠时激活态时间线可见按需补拉 resources.json，隐藏态不提前拉取", async () => {
    const snap = clone(J("project_scale_lite.json"));
    snap.revisions = {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"};
    snap.lite_meta.history_omitted = true;
    const resBody = () => ({
      id: snap.id, resources_rev: "r1", history_step: 240,
      history: [{t: snap.generated - 300, host: snap.hosts[0].id, ok: true, busy: [66], cpu_pct: 42}],
      util_hourly: {[snap.hosts[0].id]: [[snap.generated - 7200, 58]]},
      cpu_hourly: {[snap.hosts[0].id]: [[snap.generated - 7200, 31]]},
    });
    let resCalls = 0, ioCb = null, observed = null;
    const P = mkCtx(pgSrc, snap, {
      filename: "page.js", embed: true,
      fetch: u => String(u).startsWith("resources.json") ? (resCalls++, Promise.resolve(mkResp(200, resBody(), 'W/"r1"'))) : new Promise(() => {}),
    });
    P.IntersectionObserver = class {
      constructor(cb) { ioCb = cb; }
      observe(el) { observed = el; }
      disconnect() {}
    };
    run(P, 'FRAME_ACTIVE = false; render();');
    await new Promise(r => setImmediate(r));
    ok(resCalls === 0 && observed === null, "隐藏态 iframe 不得观察或提前拉取 resources.json");
    run(P, 'window.projectFrame({type: "activate"});');
    ok(observed && observed.id === "tlbox" && resCalls === 0, "激活后折叠态应观察 #tlbox 且未入视口前不拉取");
    run(P, 'window.__rdCnt = 0; window.__dtCnt = 0; const _r = redraw; redraw = () => { window.__rdCnt++; return _r(); }; const _d = drawTimeline; drawTimeline = () => { window.__dtCnt++; return _d(); };');
    ioCb([{isIntersecting: true, target: observed}]);
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    ok(resCalls === 1 && run(P, "RES_STATE.loaded && HIST(D.hosts[0].id).length === 1"), "时间线可见后应在空闲帧/微任务拉取 resources.json");
    ok(run(P, "window.__dtCnt >= 1 && window.__rdCnt === 0"), "仅补齐时间线曲线时应局部重绘时间线而非整页重排");
    // >= 4 机独立页折叠态在 #tlbox 进入视口后也按需补拉
    const snap4 = clone(snap);
    while (snap4.hosts.filter(h => !h.pool && !h.returned).length < 4) {
      snap4.hosts.push({...clone(snap4.hosts.find(h => !h.pool && !h.returned)), id: `h-p21f-${snap4.hosts.length}`, label: `主机-${snap4.hosts.length}`});
    }
    let resCalls4 = 0, ioCb4 = null, obs4 = null;
    const P4 = mkCtx(pgSrc, snap4, {
      filename: "page.js",
      fetch: u => String(u).startsWith("resources.json") ? (resCalls4++, Promise.resolve(mkResp(200, resBody(), 'W/"r1"'))) : new Promise(() => {}),
    });
    P4.IntersectionObserver = class {
      constructor(cb) { ioCb4 = cb; }
      observe(el) { obs4 = el; }
      disconnect() {}
    };
    run(P4, "render();");
    ok(obs4 && obs4.id === "tlbox" && resCalls4 === 0, ">=4 机折叠态应观察 #tlbox");
    ioCb4([{isIntersecting: true, target: obs4}]);
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    ok(resCalls4 === 1 && run(P4, "RES_STATE.loaded"), ">=4 机折叠态时间线可见应按需补拉 resources.json");
  });

  ta("project", "#1687 R2 P2-2 & P2-3 TL_FULL_HIST 失败同版本可重试与切换计划项恢复筛选", async () => {
    const base = clone(J("project_scale_lite.json"));
    const oldStart = base.generated - 62 * 3600;
    const liteSnap = {
      ...base, revisions: {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"},
      lite_meta: {...base.lite_meta, jobs_omitted: 1},
      groups: [
        {id: "g-done-a", label: "完成组A", total: 2, done: 2, running: 0, queued: 0, failed: 0, unknown: 0, status: "完成", color: "#3b82f6", ratios: []},
        {id: "g-done-c", label: "完成组C", total: 1, done: 1, running: 0, queued: 0, failed: 0, unknown: 0, status: "完成", color: "#10b981", ratios: []},
        {id: "g-run-b", label: "运行组B", total: 2, done: 1, running: 1, queued: 0, failed: 0, unknown: 0, status: "运行中", color: "#f59e0b", ratios: []},
      ],
    };
    let fullCalls = 0, failFull = true;
    const P = mkCtx(pgSrc, liteSnap, {
      filename: "page.js",
      fetch: u => {
        const s = String(u);
        if (s === "snapshot.json") {
          fullCalls++;
          if (failFull) return Promise.resolve(mkResp(500, {error: "tmp"}));
          return Promise.resolve(mkResp(200, {...liteSnap, lite: false, jobs: [{id: "old_j", lane: base.lanes[0].id, host: base.hosts[0].id, status: "done", start_ts: oldStart, end_ts: oldStart + 3600}]}, '"f1"'));
        }
        if (s.startsWith("jobs.json")) return Promise.resolve(mkResp(200, {id: base.id, jobs_rev: "j1", total: 1, offset: 0, limit: 12, has_more: false, items: [], rev_mismatch: false}, '"j"'));
        return new Promise(() => {});
      },
    });
    // P2-2: 失败后短期内不死循环；显式切 week 可立即重试；退避满 30s 自动可重试
    run(P, 'LS.set("tl", "week"); drawTimeline();');
    await new Promise(r => setImmediate(r));
    ok(fullCalls === 1 && run(P, 'TL_FULL_HIST.errRev === "j1" && TL_FULL_HIST.errAt > 0'), "首次失败应记录 errRev 与 errAt");
    run(P, "drawTimeline();");
    await new Promise(r => setImmediate(r));
    ok(fullCalls === 1, "退避期内自动重绘不得死循环重试");
    failFull = false;
    fire(P, "click", {dataset: {tl: "week"}, matches: s => s.includes("[data-tl]"), closest: q => q.includes("[data-tl]") ? {dataset: {tl: "week"}, matches: s => s.includes("[data-tl]")} : null});
    await new Promise(r => setImmediate(r));
    ok(fullCalls === 2 && run(P, "TL_FULL_HIST.loaded && !TL_FULL_HIST.errRev"), "显式切 week 应清除 errRev 并成功重试");
    // 退避满 30s 自动重试
    failFull = true;
    run(P, 'TL_FULL_HIST.loaded = false; TL_FULL_HIST.errRev = "j1"; TL_FULL_HIST.errAt = Date.now() - 31000;');
    failFull = false;
    run(P, "ensureTlFullHist();");
    await new Promise(r => setImmediate(r));
    ok(fullCalls === 3 && run(P, "TL_FULL_HIST.loaded"), "超过 30s 退避期后应自动允许重试");
    // P2-3: 已完成 A -> 运行中 B -> 取消，以及已完成 A -> 已完成 C -> 取消，及手动 all 不被覆盖
    run(P, 'JDET_NET.status = "active"; JDET_NET.loaded = true; GF_AUTO_ALL = false; LS.set("gfilter", "");');
    run(P, 'selectGroupFilter("g-done-a");');
    ok(run(P, 'GF_AUTO_ALL === true && JDET_NET.status === "all"'), "点全已完成项应临时放宽为 all");
    run(P, 'selectGroupFilter("g-run-b");');
    ok(run(P, 'GF_AUTO_ALL === false && JDET_NET.status === "active"'), "直接切到运行中计划项应恢复 active");
    run(P, 'selectGroupFilter("g-run-b");');
    ok(run(P, 'JDET_NET.status === "active"'), "取消筛选应保持 active");
    run(P, 'selectGroupFilter("g-done-a"); selectGroupFilter("g-done-c");');
    ok(run(P, 'GF_AUTO_ALL === true && JDET_NET.status === "all"'), "连续切换两个已完成项仍保持临时放宽");
    run(P, 'selectGroupFilter("g-done-c");');
    ok(run(P, 'GF_AUTO_ALL === false && JDET_NET.status === "active"'), "取消后应恢复回 active");
    run(P, 'JDET_NET.status = "all"; selectGroupFilter("g-done-a"); selectGroupFilter("g-run-b");');
    ok(run(P, 'GF_AUTO_ALL === false && JDET_NET.status === "all"'), "手动切 all 后切换计划项不得被改回 active");
  });

  t("project", "#1741 lite 轻投影不跨 timeline_since 伪造历史空档、保留 48h 内与当前尾部空档、补拉后恢复及 week 键名修正", () => {
    const base = clone(J("project_scale_lite.json"));
    const lid = base.lanes[0].id, hid = base.hosts[0].id, gid = base.groups[0].id;
    const nowTs = base.generated, since = nowTs - 48 * 3600;
    const oldFailEnd = nowTs - 72 * 3600;
    const oldAttEnd = nowTs - 60 * 3600;
    const r1Start = nowTs - 10 * 3600, r1End = nowTs - 9 * 3600;
    const r2Start = nowTs - 6 * 3600, r2End = nowTs - 5 * 3600;
    const snap = {
      ...base,
      lite: true,
      revisions: {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"},
      content_rev: "c1",
      lanes: [{...base.lanes[0], unfinished: 1}],
      jobs: [
        {id: "old_fail", lane: lid, host: hid, group: gid, status: "failed", start_ts: oldFailEnd - 3600, end_ts: oldFailEnd},
        {id: "recent_1", lane: lid, host: hid, group: gid, status: "done", start_ts: r1Start, end_ts: r1End},
        {id: "recent_2", lane: lid, host: hid, group: gid, status: "done", start_ts: r2Start, end_ts: r2End},
        {id: "waiting_q", lane: lid, host: hid, group: gid, status: "queued"},
      ],
      attempts: [
        {id: "old_fail", name: "old_fail", lane: lid, host: hid, t0: oldAttEnd - 1800, t1: oldAttEnd},
      ],
      lite_meta: {...base.lite_meta, jobs_total: 9, jobs_included: 4, jobs_omitted: 5, timeline_since: since},
    };
    const P = mkCtx(pgSrc, snap, {filename: "page.js"});
    run(P, "EV = {events: {}, occ: {}, colors: {}, person_colors: {}}; render();");
    // 1) tlWantsFullHist 识别实际周视图键名 "week"（传入 NaN 范围以单独命中预设分支），不再误认 "7d"
    run(P, 'TL.v = null; LS.set("tl", "week");');
    ok(run(P, "tlWantsFullHist({t0: NaN})") === true, "tlWantsFullHist 对预设 week 应返回 true");
    run(P, 'LS.set("tl", "7d");');
    ok(run(P, "tlWantsFullHist({t0: NaN})") === false, "tlWantsFullHist 不再识别错误键名 7d");
    // 2) 截断态：不生成跨 timeline_since 的虚假空档，但保留 48h 内真实空档与当前尾部空档
    ok(run(P, "tlHistTruncatedSince(D)") === since, "未补拉全量历史时应返回 timeline_since");
    const gsLite = run(P, `laneGaps(D.lanes[0], jobsOf("${lid}"), hostBands("${hid}"))`);
    ok(!gsLite.some(g => !g.now && !g.future && g.a < since), `轻投影不得生成跨截断边界的虚假历史空档: ${JSON.stringify(gsLite.map(g => [g.a, g.b, g.now]))}`);
    const inner = gsLite.find(g => !g.now && !g.future && g.a === r1End && g.b === r2Start);
    ok(!!inner && inner._explained, "48h 内真实历史空档应保留并完成归因");
    const tail = gsLite.find(g => g.now);
    ok(!!tail && tail.a === r2End && tail.b === nowTs, "有未完成任务且无在跑任务时当前尾部空档应保留");
    // 渲染检查：视口覆盖 72h..now 时不应出现跨越旧失败任务的“原因未记录”
    run(P, `TL.v = {a: ${oldFailEnd - 3600 - nowTs}, b: ${r1Start - nowTs}}; drawTimeline();`);
    ok(!el(P, "tlbox").innerHTML.includes("原因未记录"), "轻投影跨截断边界视口不得画出原因未记录");
    // 3) forRev 不匹配时仍视为未覆盖（防过期历史缓存提前放开截断）
    run(P, `TL_FULL_HIST.projectId = D.id; TL_FULL_HIST.loaded = true; TL_FULL_HIST.forRev = "j0"; TL_FULL_HIST.ver += 1;`);
    ok(run(P, "tlHistTruncatedSince(D)") === since, "TL_FULL_HIST.forRev 与当前 jobs_rev 不一致时仍视为截断态");
    // 4) 全量历史补拉完成（forRev 匹配）后，若中间确实无任务，跨边界历史空档恢复显示
    run(P, `TL_FULL_HIST.forRev = "j1"; TL_FULL_HIST.ver += 1; drawTimeline();`);
    ok(run(P, "tlHistTruncatedSince(D)") === null, "全量历史覆盖当前快照后 tlHistTruncatedSince 应为 null");
    const gsFull = run(P, `laneGaps(D.lanes[0], jobsOf("${lid}"), hostBands("${hid}"))`);
    ok(gsFull.some(g => !g.now && !g.future && g.a === oldFailEnd && g.b === oldAttEnd - 1800)
      && gsFull.some(g => !g.now && !g.future && g.a === oldAttEnd && g.b === r1Start),
      "补拉全量历史后真实跨边界历史空档应完整恢复");
    has(el(P, "tlbox").innerHTML, "原因未记录", "补拉全量历史后真实跨边界空档应重新渲染原因未记录");
    // 5) 非 lite 全量快照到达后也恢复
    const PFull = mkCtx(pgSrc, {...snap, lite: false, lite_meta: undefined}, {filename: "page.js"});
    run(PFull, "EV = {events: {}, occ: {}, colors: {}, person_colors: {}};");
    ok(run(PFull, "tlHistTruncatedSince(D)") === null, "非 lite 快照 tlHistTruncatedSince 应为 null");
    ok(run(PFull, `laneGaps(D.lanes[0], jobsOf("${lid}"), hostBands("${hid}"))`).some(g => !g.now && g.a === oldAttEnd && g.b === r1Start),
      "非 lite 全量快照应完整展示历史空档");
  });

  ta("project", "#1741 TL_FULL_HIST 304 确认覆盖后推进 ver 并恢复历史空档", async () => {
    const base = clone(J("project_scale_lite.json"));
    const lid = base.lanes[0].id, hid = base.hosts[0].id, gid = base.groups[0].id;
    const nowTs = base.generated, since = nowTs - 48 * 3600;
    const oldFailEnd = nowTs - 72 * 3600, r1Start = nowTs - 10 * 3600;
    const liteSnap = {
      ...base,
      lite: true,
      revisions: {summary: "s1", jobs: "j2", timeline: "t1", resources: "r1"},
      content_rev: "c1",
      jobs: [
        {id: "old_fail", lane: lid, host: hid, group: gid, status: "failed", start_ts: oldFailEnd - 3600, end_ts: oldFailEnd},
        {id: "recent_1", lane: lid, host: hid, group: gid, status: "done", start_ts: r1Start, end_ts: r1Start + 3600},
      ],
      attempts: [],
      lite_meta: {...base.lite_meta, jobs_total: 3, jobs_included: 2, jobs_omitted: 1, timeline_since: since},
    };
    const P = mkCtx(pgSrc, liteSnap, {
      filename: "page.js",
      fetch: u => String(u) === "snapshot.json"
        ? Promise.resolve(mkResp(304, null, '"full-j1"'))
        : Promise.resolve(mkResp(304, null, '"ev"')),
    });
    run(P, "EV = {events: {}, occ: {}, colors: {}, person_colors: {}};");
    run(P, `
      ETAGS["snapshot_full.json"] = {etag: '"full-j1"', body: {id: D.id, jobs: []}};
      TL_FULL_HIST.projectId = D.id;
      TL_FULL_HIST.loaded = true;
      TL_FULL_HIST.forRev = "j1";
      TL.v = null;
      LS.set("tl", "week");
    `);
    const v0 = run(P, "TL_FULL_HIST.ver");
    ok(run(P, "tlHistTruncatedSince(D)") === since, "304 前 forRev=j1 未覆盖 j2");
    await run(P, "loadTlFullHist();");
    ok(run(P, "TL_FULL_HIST.ver") === v0 + 1 && run(P, 'TL_FULL_HIST.forRev === "j2" && tlHistTruncatedSince(D) === null'),
      "304 确认覆盖后应推进 ver 并解除截断态");
    ok(run(P, `laneGaps(D.lanes[0], jobsOf("${lid}"), hostBands("${hid}"))`).some(g => !g.now && g.a === oldFailEnd && g.b === r1Start),
      "304 解除截断态后历史空档应恢复");
  });

  t("project", "#1727 P2-09 工作台连续切 5 个项目零重建热复用 iframe、命中 FRAME_SNAP 0ms 渲染且切账号/登出清空缓存", () => {
    const ov = clone(OV);
    const pids = ["proj-a", "proj-b", "proj-c", "proj-d", "proj-e"];
    ov.projects = pids.map((id, i) => ({...clone(OV.projects[0]), id, title: `项目 ${id}`, order: i}));
    const O = ovCtx(ov, RR, "#/");
    run(O, `
      HOT_LOG = []; FRAMES_CREATED = [];
      const origCreate = document.createElement.bind(document);
      const framesEl = document.getElementById("frames");
      document.createElement = tag => {
        const el = origCreate(tag);
        if (tag === "iframe") {
          const rec = {idx: FRAMES_CREATED.length, initSrc: "", curPid: "", snap: null, view: null, removed: false};
          FRAMES_CREATED.push(rec);
          const origRm = el.remove.bind(el);
          el.remove = () => { rec.removed = true; origRm(); };
          el.contentWindow = {
            addEventListener() {},
            projectFrame(msg) {
              if (!rec.curPid) {
                rec.curPid = el.dataset.p;
                rec.initSrc = el.src;
                rec.snap = {id: rec.curPid, title: "快照-" + rec.curPid, generated: D.generated};
                rec.view = {scrollY: 120 + rec.idx * 50, tlMode: "24h"};
              }
              if (msg.type === "capabilities") return {hotSwitch: true};
              if (msg.type === "exportSnapshot") return rec.snap ? {...rec.snap} : null;
              if (msg.type === "switch") {
                const prevView = rec.view, prevSnap = rec.snap;
                HOT_LOG.push({
                  frame: rec.idx,
                  from: rec.curPid,
                  to: msg.projectId,
                  baseUrl: msg.baseUrl,
                  hitSnap: !!(msg.snap && msg.snap.id === msg.projectId),
                  viewY: msg.view?.scrollY ?? null,
                });
                rec.curPid = msg.projectId;
                rec.snap = msg.snap ? {...msg.snap} : {id: msg.projectId, title: "新拉-" + msg.projectId, generated: D.generated};
                rec.view = msg.view ? {...msg.view} : {scrollY: 200, tlMode: "near"};
                return {ok: true, prevView, prevSnap};
              }
              if (msg.type === "state") return {now: rec.snap?.generated || D.generated, offline: null, busy: false};
              if (msg.type === "destroy") return rec.view;
              return true;
            },
          };
        }
        return el;
      };
      const origQsa = document.querySelectorAll.bind(document);
      document.querySelectorAll = s => s === "#frames iframe" ? [...framesEl.children] : origQsa(s);
    `);
    const go = id => run(O, `location.hash = "#/p/${id}"; render(true);`);
    const ids = () => run(O, '[...document.getElementById("frames").children].map(x => x.dataset.p)');
    go("proj-a"); run(O, 'frameEl("proj-a").on.load[0]();');
    go("proj-b"); run(O, 'frameEl("proj-b").on.load[0]();');
    ok(run(O, "FRAMES_CREATED.length === 2") && JSON.stringify(ids()) === '["proj-a","proj-b"]', "前两项各建 1 帧");
    go("proj-c");
    ok(run(O, "FRAMES_CREATED.length === 2") && JSON.stringify(ids()) === '["proj-c","proj-b"]', "切第 3 项应原地热切最久未用的 proj-a 而不重建 DOM");
    ok(run(O, 'FRAME_SNAP.has("proj-a") && FRAME_SNAP.get("proj-a").snap.id === "proj-a" && FRAME_VIEW.get("proj-a").scrollY === 120'), "切出 proj-a 时应缓存其快照与视口");
    go("proj-d");
    go("proj-e");
    ok(run(O, "FRAMES_CREATED.length === 2") && run(O, "frameNodes().length <= MAX_PROJ_FRAMES"), "连续切到第 5 项仍应只存在 2 个 iframe 且零重建");
    // 回切已缓存项目：命中 FRAME_SNAP 0ms 渲染且不修改 iframe.src
    go("proj-a");
    const lastSw = run(O, "HOT_LOG[HOT_LOG.length - 1]");
    ok(lastSw.to === "proj-a" && lastSw.hitSnap === true && lastSw.viewY === 120 && lastSw.baseUrl.endsWith("/p/proj-a/"),
      "回切 proj-a 应命中 FRAME_SNAP 与 FRAME_VIEW：" + JSON.stringify(lastSw));
    ok(run(O, "FRAMES_CREATED.length === 2 && FRAMES_CREATED.every(r => !r.removed)"), "全程 5 项目反复切换不得销毁或重建 iframe");
    ok(run(O, `frameEl("proj-a").src === FRAMES_CREATED[${lastSw.frame}].initSrc`), "热切绝不得改写 iframe.src 触发重载");
    // 有界 LRU 容量不超过 MAX_FRAME_SNAP_CACHE (16)
    run(O, `
      const extraP = Array.from({length: 20}, (_, i) => ({...D.projects[0], id: "lru-" + i, title: "LRU " + i}));
      D.projects = [...D.projects, ...extraP];
      for (let i = 0; i < 20; i++) saveFrameSnapshot("lru-" + i, {id: "lru-" + i, generated: D.generated});
    `);
    ok(run(O, 'FRAME_SNAP.size === MAX_FRAME_SNAP_CACHE && !FRAME_SNAP.has("lru-0") && FRAME_SNAP.has("lru-19")'), "FRAME_SNAP 必须按有界 LRU 淘汰最老条目");
    // 归档项目同步清除 FRAME_SNAP
    run(O, 'D.archived = [{id: "proj-b", title: "B"}]; D.projects = D.projects.filter(p => p.id !== "proj-b"); pruneProjectFrames();');
    ok(run(O, '!FRAME_SNAP.has("proj-b")'), "归档项目应立即清除对应 FRAME_SNAP");
    // 切换账号同步清空 FRAME_SNAP
    run(O, 'ME = {...ME, name: "other-user"}; syncFrameOwner();');
    ok(run(O, "FRAME_SNAP.size === 0 && FRAME_VIEW.size === 0 && frameNodes().length === 0"), "切换账号应清空全部热 iframe、视图缓存与快照缓存");
    // 退出登录同步清空 FRAME_SNAP
    run(O, 'saveFrameSnapshot("proj-a", {id: "proj-a", generated: D.generated}); accAct("out");');
    ok(run(O, "FRAME_SNAP.size === 0"), "退出登录应清空 FRAME_SNAP");
  });

  t("project", "#1727 P2-09 切回排在 DOM 前面的缓存帧时 activate 时刻仅目标帧可见", () => {
    const ov = clone(OV);
    ov.projects = ["proj-b", "proj-a"].map((id, i) => ({...clone(OV.projects[0]), id, title: `项目 ${id}`, order: i}));
    const O = ovCtx(ov, RR, "#/");
    run(O, `
      ACT_SNAPS = [];
      const framesEl = document.getElementById("frames");
      const origQsa = document.querySelectorAll.bind(document);
      document.querySelectorAll = s => s === "#frames iframe" ? [...framesEl.children] : origQsa(s);
      const mkFrame = (pid, hidden) => {
        const f = {
          tagName: "IFRAME",
          dataset: {p: pid},
          hidden,
          _loaded: true,
          style: {},
          attrs: {},
          setAttribute(k, v) { this.attrs[k] = String(v); },
          getAttribute(k) { return this.attrs[k] ?? null; },
          removeAttribute(k) { delete this.attrs[k]; },
          classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
          addEventListener() {},
          remove() {},
          contentWindow: {
            addEventListener() {},
            projectFrame(msg) {
              if (msg.type === "activate") {
                ACT_SNAPS.push({
                  pid,
                  needDraw: !!msg.needDraw,
                  states: [...framesEl.children].map(x => [x.dataset.p, !!x.hidden]),
                });
              }
              if (msg.type === "exportSnapshot") return {id: pid, title: "快照-" + pid, generated: D.generated};
              return true;
            },
          },
        };
        return f;
      };
      // DOM 顺序固定为 [proj-b, proj-a]，当前活跃为排在后面的 proj-a
      framesEl.children.push(mkFrame("proj-b", true), mkFrame("proj-a", false));
      FRAME = "proj-a";
      FRAME_LRU.push("proj-b", "proj-a");
      location.hash = "#/p/proj-b";
      render(true);
    `);
    const snaps = run(O, "ACT_SNAPS");
    ok(snaps.length === 1 && snaps[0].pid === "proj-b" && snaps[0].needDraw === true,
      "切回 proj-b 应触发带 needDraw 的 activate：" + JSON.stringify(snaps));
    const st = Object.fromEntries(snaps[0].states);
    const vis = snaps[0].states.filter(([, h]) => !h).map(([p]) => p);
    ok(st["proj-a"] === true && JSON.stringify(vis) === '["proj-b"]',
      "proj-b 执行 activate 时 proj-a 必须已隐藏且仅 proj-b 可见：" + JSON.stringify(snaps[0].states));
  });

  ta("project", "#1727 P2-09 真实项目页热切零串项目、防历史栈污染、按项目隔离存储且冷切紧凑加载", async () => {
    const base = clone(J("project_scale_lite.json"));
    const snapA = {...clone(base), id: "proj-a", title: "甲项目", revisions: {summary: "sa1", jobs: "ja1", timeline: "ta1", resources: "ra1"}, content_rev: "ca1"};
    const snapB = {...clone(base), id: "proj-b", title: "乙项目", revisions: {summary: "sb1", jobs: "jb1", timeline: "tb1", resources: "rb1"}, content_rev: "cb1"};
    const snapC = {...clone(base), id: "proj-c", title: "丙项目", revisions: {summary: "sc1", jobs: "jc1", timeline: "tc1", resources: "rc1"}, content_rev: "cc1"};
    const urls = [];
    const deferred = {};
    const mkDefer = key => new Promise((resolve, reject) => { deferred[key] = {resolve, reject}; });
    const P = mkCtx(pgSrc, snapA, {
      filename: "page.js",
      embed: true,
      fetch: (u, o) => {
        const s = String(u);
        urls.push({u: s, method: o?.method || "GET", signal: o?.signal});
        if (s === "snapshot.json?lite=1" || s.startsWith("/p/proj-a/snapshot.json")) return mkDefer("snapA");
        if (s === "events.json?days=2" || s.startsWith("/p/proj-a/events.json")) return mkDefer("evA");
        if (s === "/p/proj-b/snapshot.json?lite=1") return Promise.resolve(mkResp(200, {...snapB, generated: snapB.generated + 15}, '"sb2"'));
        if (s.startsWith("/p/proj-b/events.json")) return Promise.resolve(mkResp(200, {events: {}, occ: {}, colors: {}, person_colors: {}}, '"evb1"'));
        if (s.startsWith("/p/proj-b/collect?async=1")) return Promise.resolve(mkResp(200, {state: "done"}));
        if (s === "/p/proj-c/snapshot.json?lite=1") return mkDefer("snapC");
        if (s.startsWith("/p/proj-c/events.json")) return Promise.resolve(mkResp(200, {events: {}, occ: {}, colors: {}, person_colors: {}}, '"evc1"'));
        return Promise.resolve(mkResp(200, {}));
      },
    });
    run(P, `
      __histCalls = 0;
      history.replaceState = () => { __histCalls++; };
      history.pushState = () => { __histCalls++; };
      scrollTo = (x, y) => { scrollY = y; };
      LS.set("tl", "7d");
      scrollY = 240;
      openKpi("done");
      FMENU = "tlhost";
    `);
    // 发起 proj-a 在途 poll，随后立刻热切至 proj-b（命中缓存快照 snapB）
    const pOldPoll = run(P, "poll()");
    P.__snapB = snapB;
    const sw1 = run(P, 'projectFrame({type: "switch", projectId: "proj-b", baseUrl: "/p/proj-b/", snap: __snapB, view: {scrollY: 160}, lang: {pref: "zh-CN", eff: "zh-CN"}, theme: true})');
    ok(sw1?.ok === true && sw1.prevSnap?.id === "proj-a" && sw1.prevView?.scrollY === 240, "热切应成功并返回旧项目快照与视口：" + JSON.stringify(sw1));
    ok(run(P, "__histCalls === 0"), "热切绝不得调用 history.replaceState/pushState 污染历史栈");
    ok(run(P, 'D.id === "proj-b" && document.title.includes("乙项目") && scrollY === 160'), "命中缓存快照应 0ms 同步渲染新项目并恢复滚轴");
    ok(run(P, "KPI_OPEN === null && FMENU === null"), "热切应彻底清理旧项目弹窗与筛选浮层");
    ok(run(P, 'LS.get("tl", "near") === "near"'), "热切后 LS 应切换到新项目作用域，不得串读 proj-a 的 7d");
    // 即使故意在未 abort 情况下放行旧项目 proj-a 的延迟响应，也必须被 FRAME_GEN 与 body.id 双重拦截
    deferred.snapA?.resolve(mkResp(200, {...snapA, title: "串项目污染"}, '"sa-late"'));
    deferred.evA?.resolve(mkResp(200, {events: {"late-host": [{t: 1, kind: "host_down", msg: "旧事件"}]}, occ: {}, colors: {}, person_colors: {}}, '"eva-late"'));
    await pOldPoll;
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    ok(run(P, 'D.id === "proj-b" && D.title === "乙项目" && !EV.events["late-host"]'), "旧项目延迟响应必须被代次丢弃，绝不串写进新项目");
    ok(urls.some(x => x.u === "/p/proj-b/snapshot.json?lite=1") && urls.some(x => x.u.startsWith("/p/proj-b/events.json")), "后台刷新应使用新项目 /p/proj-b/ 路径基准");
    // 立即采集也必须走新项目路径前缀 /p/proj-b/collect?async=1
    await run(P, "collectNow(true)");
    ok(urls.some(x => x.u.startsWith("/p/proj-b/collect?async=1")), "热切后立即采集必须发往新项目路径前缀");
    // 首次冷切无缓存快照 -> 紧凑加载态 -> 响应回来后自动渲染完整页面并恢复滚轴
    const sw2 = run(P, 'projectFrame({type: "switch", projectId: "proj-c", baseUrl: "/p/proj-c/", title: "丙项目", snap: null, view: {scrollY: 95}, lang: {pref: "zh-CN", eff: "zh-CN"}, theme: true})');
    ok(sw2?.ok === true && run(P, 'D === null && SWITCH_LOADING === true && document.getElementById("app").innerHTML.includes("pg-loading") && !document.getElementById("app").innerHTML.includes("没有数据")'),
      "无缓存冷切应显示轻量紧凑加载态而非白屏或没有数据");
    deferred.snapC.resolve(mkResp(200, snapC, '"sc1"'));
    await new Promise(r => setImmediate(r));
    await new Promise(r => setImmediate(r));
    ok(run(P, 'D?.id === "proj-c" && SWITCH_LOADING === false && document.title.includes("丙项目") && scrollY === 95'), "冷切快照返回后应渲染新项目并恢复滚轴");
    // 再切回 proj-a：模拟真实父页两阶段热切（hidden=true 下 switch(active:false) -> hidden=false 后 activate(switched:true)）
    P.__snapA = snapA;
    const sw3 = run(P, `
      window.frameElement = {hidden: true};
      const r = projectFrame({type: "switch", projectId: "proj-a", baseUrl: "/p/proj-a/", snap: __snapA, view: {scrollY: 240}, lang: {pref: "zh-CN", eff: "zh-CN"}, theme: true, active: false});
      const hiddenScroll = PENDING_RESTORE_SCROLL;
      window.frameElement.hidden = false;
      projectFrame({type: "activate", switched: true});
      ({ok: r?.ok, hiddenScroll, scrollY, tl: LS.get("tl", "near"), histCalls: __histCalls, active: FRAME_ACTIVE});
    `);
    ok(sw3.ok === true && sw3.hiddenScroll === 240 && sw3.scrollY === 240 && sw3.tl === "7d" && sw3.histCalls === 0 && sw3.active === true,
      "隐藏态两阶段热切应延后恢复滚轴至可见激活后，并保留 proj-a 独立偏好且零 history 调用：" + JSON.stringify(sw3));
  });
}

function registerProjectEscalations1774(ctx) {
  const {t, ta, ok, has, clean, mkCtx, pgSrc, PJ, EVN, NOW, ADMIN_ME, app, run, fire} = ctx;
  t("project", "#1774 项目页人工介入待办条渲染、XSS 转义、缺省兜底与收起/权限", () => {
    const P1 = mkCtx(pgSrc, PJ, {filename: "page.js", path: "/p/proj-a/", me: {...ADMIN_ME, own: []}});
    P1.EV0 = EVN; run(P1, "EV = EV0; render();");
    const h = app(P1);
    clean(h, "#1774 项目页合成待办");
    has(h, "等待人工处理（1 条）");
    has(h, "停摆等待");
    has(h, "等待决策");
    has(h, "评估范围待定");
    has(h, "是否加入对照组？");
    has(h, "5 分钟前");
    has(h, 'data-esc-resolve="1"');
    // partial + XSS 注入字段必须纯文本转义
    const xss = '<img src=x onerror=alert(1)>';
    const snap2 = {...PJ, escalations: [
      {...PJ.escalations[0], key: "p:1", holding: "partial", severity: "info", reason: "stalled", summary: "停滞" + xss, ask: "问" + xss, updated_at: NOW - 7200},
      {...PJ.escalations[0], key: "closed:1", status: "resolved", summary: "已关旧单"},
    ]};
    const P2 = mkCtx(pgSrc, snap2, {filename: "page.js", path: "/p/proj-a/", me: {name: "viewer", admin: false, write: false, own: []}});
    P2.EV0 = EVN; run(P2, "EV = EV0; render();");
    const h2 = app(P2);
    clean(h2, "#1774 partial XSS & readonly");
    has(h2, "等待人工处理（1 条）"); has(h2, "部分暂停"); has(h2, "进展停滞"); has(h2, "2 小时前");
    ok(!h2.includes("已关旧单"), "非 open 待办不应展示");
    ok(!h2.includes("data-esc-resolve"), "只读访客不显示标记已处理按钮");
    // 缺省 escalations 按空数组处理
    const noEsc = {...PJ}; delete noEsc.escalations;
    const P0 = mkCtx(pgSrc, noEsc, {filename: "page.js", path: "/p/proj-a/", me: {...ADMIN_ME, own: []}});
    P0.EV0 = EVN; run(P0, "EV = EV0; render();");
    ok(!app(P0).includes("esc-box"), "缺省 escalations 不渲染待办条");
    // 英文切换与收起/展开交互
    run(P1, 'ME.lang = "en"; ME.resolved_lang = "en"; rerender();');
    const hEn = app(P1);
    has(hEn, "Needs attention (1)"); has(hEn, "Blocked"); has(hEn, "Decision needed"); has(hEn, "Mark resolved");
    run(P1, "toggleEscalationsFold();");
    const hFold = app(P1);
    has(hFold, "is-folded"); ok(!hFold.includes("评估范围待定"), "收起后隐藏明细保留标题栏");
    run(P1, "toggleEscalationsFold();");
    has(app(P1), "评估范围待定");
  });
  ta("project", "#1774 标记已处理请求、防连点、乐观移除与失败恢复", async () => {
    const P1 = mkCtx(pgSrc, PJ, {filename: "page.js", path: "/p/proj-a/", me: {name: "amy", admin: false, write: true, own: ["proj-a"]}});
    P1.EV0 = EVN;
    run(P1, 'EV = EV0; ESC_CALLS = []; fetch = async (u, o) => { if (o?.method === "POST") { ESC_CALLS.push([u, o.method, o.headers, JSON.parse(o.body)]); return {ok: true, status: 200, headers: {get: () => null}, json: async () => ({ok: true, key: "eval:scope", status: "resolved", already_resolved: false})}; } return {ok: true, status: 304, headers: {get: () => null}, json: async () => ({})}; }; render();');
    const btn = {dataset: {escResolve: "1", pid: "proj-a", key: "eval:scope"}, disabled: false, tagName: "BUTTON", matches: q => q === "[data-esc-resolve]", closest: q => q.includes("[data-esc-resolve]") ? btn : null};
    fire(P1, "click", btn);
    fire(P1, "click", btn);
    await new Promise(r => setTimeout(r, 10));
    const calls = run(P1, "ESC_CALLS");
    ok(calls.length === 1 && calls[0][0] === "../../api/projects/proj-a/escalations/resolve"
      && calls[0][1] === "POST" && calls[0][3].key === "eval:scope", "应防连点并 POST 正确路径：" + JSON.stringify(calls));
    ok(!app(P1).includes("评估范围待定"), "成功后应移除对应待办");
    has(app(P1), "已标记处理");
    // 失败时保留待办、恢复按钮可点并显示错误
    const P2 = mkCtx(pgSrc, PJ, {filename: "page.js", path: "/p/proj-a/", me: {name: "amy", admin: false, write: true, own: ["proj-a"]}});
    P2.EV0 = EVN;
    run(P2, 'EV = EV0; fetch = async () => ({ok: false, status: 500, headers: {get: () => null}, json: async () => ({error: "处理失败"})}); render();');
    const b2 = {dataset: {escResolve: "1", pid: "proj-a", key: "eval:scope"}, disabled: false, tagName: "BUTTON", matches: q => q === "[data-esc-resolve]", closest: q => q.includes("[data-esc-resolve]") ? b2 : null};
    fire(P2, "click", b2);
    await new Promise(r => setTimeout(r, 10));
    has(app(P2), "评估范围待定");
    has(app(P2), "处理失败");
    ok(!/data-esc-resolve="1"[^>]*disabled/.test(app(P2)), "失败后按钮应恢复可点");
  });
  t("project", "#1774 待办折叠签名按实例 id 区分且空列表清除旧签名", () => {
    const baseItem = {...PJ.escalations[0], key: "k1", id: "id1", summary: "同 key 旧待办"};
    const P1 = mkCtx(pgSrc, {...PJ, escalations: [baseItem]}, {filename: "page.js", path: "/p/proj-a/", me: {...ADMIN_ME, own: []}});
    P1.EV0 = EVN; run(P1, "EV = EV0; render();");
    run(P1, "toggleEscalationsFold();");
    has(app(P1), "is-folded");
    ok(run(P1, 'SS.get("escFoldSig", "")') === "id1", "折叠签名应记录待办实例 id");
    // 列表变空后清除签名，重新出现同 key/id 时自动展开
    run(P1, "D.escalations = []; render();");
    ok(run(P1, 'SS.get("escFoldSig", "")') === "", "空列表应清除已保存的 escFoldSig");
    run(P1, `D.escalations = [${JSON.stringify(baseItem)}]; render();`);
    ok(!app(P1).includes("is-folded"), "清空后重现的待办不应继承旧折叠态");
    has(app(P1), "同 key 旧待办");
    // 直接换成同 key 新实例 id2（其余字段保持相同）也应失效缓存并自动展开
    run(P1, "toggleEscalationsFold();");
    has(app(P1), "is-folded");
    run(P1, `D.escalations = [${JSON.stringify({...baseItem, id: "id2"})}]; render();`);
    ok(!app(P1).includes("is-folded"), "同 key 换成新实例 id2 后应自动展开");
    has(app(P1), "同 key 旧待办");
  });
}

function registerProjectLangReload1908({ta, J, ok, has, app, el, run, mkCtx, ovSrc, pgSrc, ADMIN_ME, PJ, EVN, clone}) {
  const mkResp = (status, body, etag = null) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: {get: k => String(k).toLowerCase() === "etag" ? etag : null},
    json: async () => body,
  });
  const flush = () => new Promise(r => setImmediate(r)).then(() => new Promise(r => setImmediate(r))).then(() => new Promise(r => setImmediate(r)));

  ta("project", "#1908 总览页切语言在 POST 成功后清 ETag 并重拉英文告警，连点防竞态且支持跨标签页同步", async () => {
    const base = clone(J("overview_auth_scope.json"));
    const p0 = base.projects[0];
    base.projects = [{...p0, alerts: 1, alert_msgs: ["任务 j1 失败"], alert_items: [{key: "fail:1", msg: "任务 j1 失败"}]}];
    const enSnap = {...clone(base), projects: [{...p0, alerts: 1, alert_msgs: ["Job j1 failed."], alert_items: [{key: "fail:1", msg: "Job j1 failed."}]}]};

    const reqs = [];
    const postQueue = [];
    let frameMsgs = [];
    const C = mkCtx(ovSrc, base, {
      hash: "#/",
      filename: "overview.js",
      me: {...ADMIN_ME, via: "session", lang: "zh-CN", resolved_lang: "zh-CN"},
      fetch: (u, opt) => {
        const url = String(u);
        const hdr = opt?.headers?.["If-None-Match"] || null;
        reqs.push({url, method: opt?.method || "GET", ifNoneMatch: hdr});
        if (url === "api/me/lang") {
          return new Promise(resolve => postQueue.push({body: JSON.parse(opt.body), resolve}));
        }
        if (url.startsWith("overview.json")) return Promise.resolve(mkResp(200, enSnap, '"ov-en-1"'));
        return Promise.resolve(mkResp(200, {rows: [], more: false}, '"r1"'));
      },
    });
    run(C, 'AL_EXP = true; ETAGS["overview.json"] = \'"ov-zh-1"\'; ETAGS["overview:default"] = \'"ov-zh-d"\'; ETAGS["overview:all"] = \'"ov-zh-a"\'; ETAGS["log:a"] = \'"l1"\'; ETAGS["logc:a"] = \'"lc1"\'; if (typeof RECS !== "undefined") { RECS["k1"] = {rows: []}; ETAGS["recs:k1"] = \'"rk1"\'; }');
    C.__fmsgs = frameMsgs;
    run(C, 'frameNodes = () => [{dataset: {p: "proj-a"}, setAttribute() {}, removeAttribute() {}, contentWindow: {projectFrame: m => { __fmsgs.push(m); return true; }}}];');

    // POST 返回前只切 UI，不抢发旧语言 overview.json GET
    run(C, 'setLangPref("en");');
    await flush();
    ok(postQueue.length === 1 && postQueue[0].body.lang === "en", "应先发出 POST /api/me/lang");
    ok(!reqs.some(r => r.url.startsWith("overview.json")), "POST 完成前不得提前重拉 overview.json");
    const syncBefore = frameMsgs.filter(m => m.type === "sync");
    ok(syncBefore.length === 1 && !syncBefore[0].reload, "POST 前子 frame 只做静态同步不抢拉：" + JSON.stringify(frameMsgs));

    // POST 成功后清 ETag、重拉 overview.json（无 If-None-Match）并通知子 frame reload
    postQueue[0].resolve(mkResp(200, {lang: "en", resolved_lang: "en"}));
    await flush();
    const ovReqs = reqs.filter(r => r.url.startsWith("overview.json"));
    ok(ovReqs.length === 1 && !ovReqs[0].ifNoneMatch, "POST 成功后应不带旧 ETag 重拉 overview.json：" + JSON.stringify(ovReqs));
    ok(run(C, '!ETAGS["log:a"] && !ETAGS["logc:a"] && (typeof RECS === "undefined" || !RECS["k1"])'), "应清空 records/log 相关语言缓存");
    ok(frameMsgs.some(m => m.type === "sync" && m.reload === true && m.lang?.eff === "en"), "应通知子 frame 重拉新语言数据");
    const ovView = el(C, "view").innerHTML;
    has(ovView, "Job j1 failed.", "总览页应立即展示英文告警");
    ok(!ovView.includes("任务 j1 失败"), "总览页不应残留旧中文告警");

    // 连点竞态：en → zh-CN，先返回 zh-CN，晚到的 en 回包不得覆写状态也不得触发重拉
    reqs.length = 0; postQueue.length = 0;
    run(C, 'setLangPref("en"); setLangPref("zh-CN");');
    await flush();
    ok(postQueue.length === 2, "连点应先后发出两次 POST");
    postQueue[1].resolve(mkResp(200, {lang: "zh-CN", resolved_lang: "zh-CN"}));
    await flush();
    const afterZh = reqs.filter(r => r.url.startsWith("overview.json")).length;
    ok(afterZh === 1 && run(C, 'ME.lang === "zh-CN" && ME.resolved_lang === "zh-CN"'), "最新 zh-CN 回包应生效");
    postQueue[0].resolve(mkResp(200, {lang: "en", resolved_lang: "en"}));
    await flush();
    ok(reqs.filter(r => r.url.startsWith("overview.json")).length === afterZh, "陈旧 en 回包不得再触发 overview.json 重拉");
    ok(run(C, 'ME.lang === "zh-CN" && ME.resolved_lang === "zh-CN"'), "陈旧 en 回包不得覆盖 ME.lang");

    // 跨标签页 storage 同步：清 ETag 并重拉 overview.json
    reqs.length = 0;
    run(C, 'ETAGS["overview.json"] = \'"ov-stale"\'; LANG_STO.set(LANG_STORAGE_KEY, "en"); for (const fn of winOn.storage || []) fn({type: "storage", key: "labmon_lang"});');
    await flush();
    const stReqs = reqs.filter(r => r.url.startsWith("overview.json"));
    ok(stReqs.length === 1 && !stReqs[0].ifNoneMatch, "跨标签页同步后应清 ETag 并重拉 overview.json：" + JSON.stringify(stReqs));
  });

  ta("project", "#1908 项目页切语言在同结构 content_rev 下仍更新英文告警，隐藏 iframe 激活时单次重拉", async () => {
    const zhSnap = clone(PJ);
    zhSnap.content_rev = "rev-same";
    zhSnap.revisions = {summary: "s1", jobs: "j1", timeline: "t1", resources: "r1"};
    zhSnap.alerts = [{to: "user", level: "bad", page: "任务 j1 失败", msg: "任务 j1 失败"}];
    const enSnap = clone(zhSnap);
    enSnap.alerts = [{to: "user", level: "bad", page: "Job j1 failed.", msg: "Job j1 failed."}];

    const reqs = [];
    const postQueue = [];
    const P1 = mkCtx(pgSrc, zhSnap, {
      filename: "page.js",
      path: "/p/proj-a/",
      me: {...ADMIN_ME, via: "session", lang: "zh-CN", resolved_lang: "zh-CN"},
      fetch: (u, opt) => {
        const url = String(u);
        const hdr = opt?.headers?.["If-None-Match"] || null;
        reqs.push({url, method: opt?.method || "GET", ifNoneMatch: hdr});
        if (url.endsWith("api/me/lang")) return new Promise(resolve => postQueue.push({resolve}));
        if (url.includes("snapshot.json")) return Promise.resolve(mkResp(200, enSnap, '"pg-en-1"'));
        if (url.includes("events.json")) return Promise.resolve(mkResp(200, EVN, '"ev-en-1"'));
        return Promise.resolve(mkResp(200, {}, '"x"'));
      },
    });
    P1.EV0 = EVN;
    run(P1, 'EV = EV0; ETAGS["snapshot.json"] = \'"pg-zh-1"\'; ETAGS["events.json"] = \'"ev-zh-1"\'; render();');
    has(app(P1), "任务 j1 失败", "初始应显示中文告警");

    run(P1, 'setLangPref("en");');
    await flush();
    ok(!reqs.some(r => r.url.includes("snapshot.json")), "POST 完成前不得提前重拉 snapshot.json");
    postQueue[0].resolve(mkResp(200, {lang: "en", resolved_lang: "en"}));
    await flush();
    const sReqs = reqs.filter(r => r.url.includes("snapshot.json"));
    const eReqs = reqs.filter(r => r.url.includes("events.json"));
    ok(sReqs.length === 1 && !sReqs[0].ifNoneMatch, "应清 ETag 并重拉 snapshot.json：" + JSON.stringify(sReqs));
    ok(eReqs.length >= 1 && !eReqs[0].ifNoneMatch, "应清 ETag 并重拉 events.json：" + JSON.stringify(eReqs));
    has(app(P1), "Job j1 failed.", "同结构键下仍应替换并渲染英文告警");
    ok(!app(P1).includes("任务 j1 失败"), "不应残留中文告警");

    // 隐藏 iframe：收到 reload: true 暂不拉取，activate 时仅发 1 次 snapshot.json 重拉
    const hReqs = [];
    const P2 = mkCtx(pgSrc, zhSnap, {
      filename: "page.js",
      embed: true,
      path: "/p/proj-a/",
      me: {...ADMIN_ME, via: "session", lang: "zh-CN", resolved_lang: "zh-CN"},
      fetch: (u, opt) => {
        const url = String(u);
        hReqs.push({url, ifNoneMatch: opt?.headers?.["If-None-Match"] || null});
        if (url.includes("snapshot.json")) return Promise.resolve(mkResp(200, enSnap, '"pg-en-2"'));
        if (url.includes("events.json")) return Promise.resolve(mkResp(200, EVN, '"ev-en-2"'));
        return Promise.resolve(mkResp(200, {}, '"x"'));
      },
    });
    P2.EV0 = EVN;
    run(P2, 'EV = EV0; ETAGS["snapshot.json"] = \'"pg-zh-2"\'; render(); lastPollOk = 0; window.projectFrame({type: "suspend"});');
    hReqs.length = 0;
    run(P2, 'window.projectFrame({type: "sync", lang: {pref: "en", eff: "en"}, reload: true});');
    await flush();
    ok(!hReqs.some(r => r.url.includes("snapshot.json")), "隐藏 iframe 收到 sync 时不应立即发请求");
    run(P2, 'window.projectFrame({type: "activate"});');
    await flush();
    const hsReqs = hReqs.filter(r => r.url.includes("snapshot.json"));
    ok(hsReqs.length === 1 && !hsReqs[0].ifNoneMatch, "激活时应清 ETag 且只发 1 次 snapshot.json 重拉：" + JSON.stringify(hsReqs));
    has(app(P2), "Job j1 failed.", "激活后应展示英文告警");
  });
}

module.exports = function register(ctx) {
  P = undefined;
  registerProjectOverview(ctx);
  registerProjectDetails(ctx);
  registerProjectDepLines(ctx);
  registerProjectDepTips(ctx);
  registerProjectTimelineLayout(ctx);
  registerProjectHostBands(ctx);
  registerProjectCompact(ctx);
  registerProjectPlanCols(ctx);
  registerProjectStorageAndPools(ctx);
  registerProjectMultiHost259(ctx);
  registerProjectScaleAndDetails(ctx);
  registerProjectJobTable473(ctx);
  registerProjectHistoryAndOps(ctx);
  registerProjectSharedPool(ctx);
  registerProjectSharedPool906(ctx);
  registerProjectSharedPool760(ctx);
  registerProjectKpiDrawer(ctx);
  registerProjectPoolGap875(ctx);
  registerProjectMultiGpuAndDepBtn(ctx);
  registerProjectBottleneck920(ctx);
  registerProjectPushBanner1479(ctx);
  registerProjectP22Attribution1625(ctx);
  registerProjectEmptyTimeline1653(ctx);
  registerProjectStateAtomicity1664(ctx);
  registerProjectLiteP1B2(ctx);
  registerProjectIframeP1C(ctx);
  registerProjectEscalations1774(ctx);
  registerProjectLangReload1908(ctx);
};
